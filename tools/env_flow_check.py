"""选择 / 新建 Python 环境流程的手动检查脚本。

不涉及登录、平台或 license 写入，只验证 MCP 工具的环境选择状态机。
默认使用临时状态文件，不会改动真实的 ``~/.kaiwu/license-mcp.json``。

用法（在项目根目录下）：

    <python> tools/env_flow_check.py
    <python> tools/env_flow_check.py --create
    <python> tools/env_flow_check.py --target <目标环境>/python.exe

``--create`` 会在临时目录里真实创建一个 venv（数秒），并验证重复路径 / 非法
method 的失败分支。

脚本只打印工具返回的状态字段，不读取、不解码 license 文件内容。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _server_env(state_file: Path) -> dict[str, str]:
    env = os.environ.copy()
    # 这三个变量会让服务跳过环境选择或污染探测结果。
    for key in ("KAIWU_PYTHON", "KAIWU_PYTHONPATH"):
        env.pop(key, None)
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    env["KAIWU_MCP_STATE"] = str(state_file)
    env["KAIWU_NO_BROWSER"] = "1"
    return env


async def _call(session: ClientSession, name: str, arguments: dict | None = None) -> dict:
    result = await session.call_tool(name, arguments or {})
    text = result.content[0].text if result.content else ""
    if result.is_error:
        return {"status": "error", "message": text}
    return json.loads(text)


def _run_session(env: dict[str, str], scenario):
    async def _inner():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "kaiwu_license_mcp.server"],
            env=env,
            cwd=str(PROJECT_ROOT),
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return await scenario(session)

    return asyncio.run(_inner())


class Checks:
    def __init__(self) -> None:
        self.failures = 0
        self.total = 0

    def __call__(self, name: str, ok: bool, detail=None) -> None:
        self.total += 1
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {name}")
        if not ok:
            self.failures += 1
            if detail is not None:
                print("         " + json.dumps(detail, ensure_ascii=False)[:600])


async def _phase_select(session: ClientSession, target: str, check: Checks) -> dict:
    status = await _call(session, "auth_status")
    check(
        "1. 未选择环境：auth_status → environment_required",
        status.get("status") == "environment_required",
        status,
    )
    envs = status.get("environments") or []
    check(
        "   environments 非空且字段完整",
        bool(envs) and all({"env_root", "python", "sdk_installed"} <= set(e) for e in envs),
        envs[:2],
    )
    check(
        "   can_create.methods == [venv, conda, uv]",
        (status.get("can_create") or {}).get("methods") == ["venv", "conda", "uv"],
        status.get("can_create"),
    )

    listed = await _call(session, "list_python_environments")
    check(
        "2. list_python_environments 只读且 selected 为空",
        listed.get("status") == "ok" and listed.get("selected") is None,
        listed.get("selected"),
    )

    bad = await _call(
        session, "select_python_environment", {"path": r"D:\definitely-not-a-python"}
    )
    check("3. 选择不存在的路径 → error", bad.get("status") == "error", bad)

    selected = await _call(session, "select_python_environment", {"path": target})
    check(
        "4. 选择已有环境成功并保存",
        bool(selected.get("selected_environment"))
        and selected.get("status") in {"sdk_not_installed", "auth_required", "ok"},
        selected,
    )

    after = await _call(session, "auth_status")
    check(
        "5. 再次 auth_status 不再要求选择环境",
        after.get("status") != "environment_required"
        and os.path.normcase(os.path.abspath(after["environment"]["python"]))
        == os.path.normcase(os.path.abspath(selected["environment"]["python"])),
        after,
    )
    return selected


async def _phase_persist(session: ClientSession, selected: dict, check: Checks) -> None:
    status = await _call(session, "auth_status")
    check(
        "6. 重启服务后选择仍然有效",
        status.get("status") != "environment_required"
        and os.path.normcase(os.path.abspath(status["environment"]["python"]))
        == os.path.normcase(os.path.abspath(selected["environment"]["python"])),
        status,
    )

    by_root = await _call(
        session, "select_python_environment", {"path": selected["selected_environment"]}
    )
    check(
        "7. 用环境根目录选择与 python.exe 等价",
        by_root.get("status") != "error"
        and os.path.normcase(os.path.abspath(by_root["environment"]["python"]))
        == os.path.normcase(os.path.abspath(selected["environment"]["python"])),
        by_root,
    )


async def _phase_create(session: ClientSession, root: Path, check: Checks) -> None:
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    target = root / "created-env"

    created = await _call(
        session,
        "create_python_environment",
        {
            "path": str(target),
            "method": "venv",
            "python_version": version,
            "install_sdk": False,
        },
    )
    python = (created.get("environment") or {}).get("python") or ""
    check(
        "8. 新建 venv 成功并自动选择",
        created.get("created") is True
        and Path(python).is_file()
        and created.get("status") == "sdk_not_installed",
        created,
    )

    again = await _call(
        session,
        "create_python_environment",
        {"path": str(target), "method": "venv", "python_version": version},
    )
    check(
        "9. 非空目录再创建 → error",
        again.get("status") == "error"
        and "已存在" in (again.get("message") or ""),
        again,
    )

    bogus = await _call(
        session, "create_python_environment", {"method": "bogus", "python_version": version}
    )
    check(
        "10. 非法 method → error",
        bogus.get("status") == "error" and "venv" in (bogus.get("message") or ""),
        bogus,
    )

    final = await _call(session, "auth_status")
    check(
        "11. 创建后 auth_status 使用新环境",
        final.get("status") != "environment_required"
        and os.path.normcase(os.path.abspath(final["environment"]["python"]))
        == os.path.normcase(os.path.abspath(python)),
        final,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Kaiwu 环境选择流程检查")
    parser.add_argument(
        "--target",
        default=sys.executable,
        help="用于 select_python_environment 的已存在环境（默认当前解释器）",
    )
    parser.add_argument(
        "--create",
        action="store_true",
        help="同时在临时目录创建一个 venv 验证创建流程",
    )
    args = parser.parse_args()

    check = Checks()
    with tempfile.TemporaryDirectory(prefix="kaiwu-env-flow-") as temp:
        root = Path(temp)
        env = _server_env(root / "state.json")
        print(f"state file: {root / 'state.json'}")
        print(f"target    : {args.target}")

        selected = _run_session(env, lambda s: _phase_select(s, args.target, check))
        _run_session(env, lambda s: _phase_persist(s, selected, check))
        if args.create:
            _run_session(env, lambda s: _phase_create(s, root, check))

        state = json.loads((root / "state.json").read_text(encoding="utf-8"))
        print(f"       state.selected_environment = {state.get('selected_environment')}")

    print(f"\n{check.total - check.failures}/{check.total} checks passed")
    return 1 if check.failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
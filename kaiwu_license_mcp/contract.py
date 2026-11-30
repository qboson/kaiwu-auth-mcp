"""skill 与 MCP 共用的状态码与返回载荷。

状态码只在这里定义一次；skill 侧按 ``next`` 与 ``status`` 决定下一步动作。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

MAX_CHOICES = 4

STATUS_OK = "ok"
STATUS_ENVIRONMENT_REQUIRED = "environment_required"
STATUS_AUTH_REQUIRED = "auth_required"
STATUS_AUTH_PENDING = "auth_pending"
STATUS_AUTHORIZED = "authorized"
STATUS_SDK_MISSING = "sdk_not_installed"
STATUS_LOGIN_TIMEOUT = "login_timeout"
STATUS_LOGIN_FAILED = "login_failed"
STATUS_ERROR = "error"

NEXT_SELECT_ENVIRONMENT = (
    "优先使用载荷里的 choice.options（最多 4 个）调用客户端的选项选择功能"
    "（如 Claude Code 的 AskUserQuestion），让用户点选，不要只打印 JSON；"
    "用户选定后调用 select_python_environment(path=choice.options[i].path)。"
    "choice.more=true 时说明还有其余环境，需要时可让用户手动输入路径。"
    "客户端没有选项能力时，再退化为编号列表。"
    "或按用户意愿调用 create_python_environment(...) 新建环境；完成后重新调用 auth_status。"
)


def _short_name(env_root: str) -> str:
    name = Path(env_root.rstrip("\\/")).name
    return name or env_root


def choice_payload(environments: list[dict[str, Any]]) -> dict[str, Any] | None:
    """把环境列表压成 agent 可直接喂给选择器的选项（最多 MAX_CHOICES 个）。"""
    if not environments:
        return None

    def rank(item: dict[str, Any]) -> tuple[int, int, int, str]:
        license_info = item.get("license") or {}
        return (
            0 if item.get("sdk_installed") else 1,
            0 if license_info.get("present") else 1,
            0 if item.get("source") in {"selected", "configured"} else 1,
            item.get("env_root") or "",
        )

    options: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in sorted(environments, key=rank)[:MAX_CHOICES]:
        root = item.get("env_root") or item.get("python") or ""
        version = item.get("python_version") or "?"
        label = f"{_short_name(root)} (Python {version})"
        if label in seen:
            label = f"{label} #{len(seen) + 1}"
        seen.add(label)
        sdk = (
            f"kaiwu {item.get('kaiwu_version') or '已安装'}"
            if item.get("sdk_installed")
            else "未安装 kaiwu"
        )
        options.append(
            {
                "label": label,
                "description": f"{root} | {sdk}",
                "path": root,
            }
        )

    return {
        "question": "选择要授权的 Python 环境",
        "options": options,
        "max_options": MAX_CHOICES,
        "total": len(environments),
        "more": len(environments) > MAX_CHOICES,
    }

NEXT_INSTALL_SDK = (
    "目标环境中没有 kaiwu。请先在该环境安装 Kaiwu SDK（Enterprise 使用目标环境的 "
    "python -m pip install kaiwu）；也可以调用 create_python_environment(install_sdk=true) "
    "新建带 SDK 的环境，或 select_python_environment 选择另一个已安装 SDK 的环境。"
)

NEXT_AUTHENTICATE = (
    "调用 authenticate 发起浏览器登录，把返回的 auth.url 给用户；"
    "随后立即调用 auth_status(wait_seconds=60) 等待结果，不要要求用户确认，也不要重复 authenticate。"
)


def environment_payload(env: Any, *, selected: bool = False) -> dict[str, Any]:
    """EnvironmentInfo -> 可序列化载荷。"""
    payload = env.to_dict()
    payload["selected"] = selected
    return payload


def environment_required(
    environments: list[dict[str, Any]],
    *,
    selected: str | None = None,
    can_create: dict[str, Any] | None = None,
    warning: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": STATUS_ENVIRONMENT_REQUIRED,
        "reason": "no_environment_selected",
        "selected": selected,
        "environments": environments,
        "can_create": can_create or {},
        "next": NEXT_SELECT_ENVIRONMENT,
    }
    choice = choice_payload(environments)
    if choice is not None:
        payload["choice"] = choice
    if warning:
        payload["warning"] = warning
    return payload


def sdk_missing(environment: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": STATUS_SDK_MISSING,
        "environment": environment,
        "message": "目标 Python 环境没有安装 kaiwu，无法确定 license 写入位置。",
        "next": NEXT_INSTALL_SDK,
    }


def auth_required(
    environment: dict[str, Any],
    *,
    reason: str,
    message: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": STATUS_AUTH_REQUIRED,
        "reason": reason,
        "environment": environment,
        "next": NEXT_AUTHENTICATE,
    }
    if message:
        payload["message"] = message
    return payload


def error(message: str, *, environment: dict[str, Any] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"status": STATUS_ERROR, "message": message}
    if environment is not None:
        payload["environment"] = environment
    return payload
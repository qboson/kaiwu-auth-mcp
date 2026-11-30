"""Kaiwu SDK license MCP 服务。

只处理 license：检查授权、选择或新建 Python 环境、浏览器登录、下载 license
并写入所选环境的 ``site-packages/kaiwu/license.lic``。不执行求解。
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
import webbrowser
from dataclasses import dataclass, field
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from pydantic import Field, create_model

from . import contract, environments, license_store, login_flow, state
from .config import Settings
from .environments import EnvironmentInfo
from .login_flow import Credentials, LoginConfig

INSTRUCTIONS = (
    "Kaiwu SDK license 授权服务，只处理 license，不执行求解。"
    "运行需要 license 的 SDK 求解前先调用 auth_status。"
    "不要在代码里手写 license.lic 或直接调用 kaiwu.license.init 绕过本服务；"
    "授权必须走 auth_status / authenticate。"
    "没有选择 Python 环境时返回 environment_required，载荷里有 choice.options（最多 4 个）。"
    "必须用客户端的选择器（如 Claude Code 的 AskUserQuestion）把 choice.options 展示给用户点选，"
    "不要只打印 JSON 或文本列表；choice.more=true 时说明还有其余环境。"
    "用户选定后调用 select_python_environment(path=<所选 option 的 path>)，"
    "也可以按用户意愿调用 create_python_environment 新建。"
    "返回 auth_required 时调用 authenticate，把 auth.url 给用户；"
    "随后立即调用 auth_status(wait_seconds=60) 等待结果。"
    "禁止要求用户回复「完成」或「说一声」，写入会在回调到达后自动完成；"
    "返回 auth_pending 时可再次调用，返回 authorized 表示 license 已写入所选环境。"
    "每次返回都应核对 environment.python 与运行求解的解释器一致。"
)

server = MCPServer(
    name="kaiwu",
    version="0.2.0",
    instructions=INSTRUCTIONS,
)


@dataclass
class _Pending:
    flow: login_flow.PendingLogin
    env: EnvironmentInfo
    result: dict[str, Any] | None = None
    done: threading.Event = field(default_factory=threading.Event)


# MCP 服务是常驻进程，待完成的登录可以跨工具调用保存。
_pending: _Pending | None = None


# ---------------------------------------------------------------------------
# 通用
# ---------------------------------------------------------------------------


def _settings() -> Settings:
    return Settings.from_env()


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _same_env(left: EnvironmentInfo | str, right: EnvironmentInfo | str) -> bool:
    left_path = left.python if isinstance(left, EnvironmentInfo) else left
    right_path = right.python if isinstance(right, EnvironmentInfo) else right
    return _norm(left_path) == _norm(right_path)


def _schedule_close(flow: login_flow.PendingLogin) -> None:
    """延迟关闭回调服务，让浏览器等待页取到最终状态。"""
    timer = threading.Timer(10.0, flow.close)
    timer.daemon = True
    timer.start()


def _consume_pending(pending: _Pending) -> None:
    global _pending
    if _pending is pending:
        _pending = None


def _auth_pending_payload(pending: _Pending) -> dict[str, Any]:
    return _with_env_fields(
        {
            "status": contract.STATUS_AUTH_PENDING,
            "auth": {"url": pending.flow.url},
            "browser_opened": pending.flow.browser_opened,
            "environment": contract.environment_payload(pending.env),
            "retry": True,
            "next": "登录仍在进行。继续调用 auth_status(wait_seconds=60)，不要重新 authenticate。",
        },
        pending.env,
    )


def _activate_when_ready(settings: Settings, pending: _Pending) -> None:
    """回调到达后自动换取凭据并写入 license，不依赖 agent 轮询。"""
    flow = pending.flow
    result: dict[str, Any] | None = None
    while not flow.expired:
        try:
            credentials = flow.poll()
        except login_flow.LoginTimeout as exc:
            result = _with_env_fields(
                {
                    "status": contract.STATUS_LOGIN_TIMEOUT,
                    "retry": True,
                    "message": str(exc),
                },
                pending.env,
            )
            break
        except login_flow.LoginError as exc:
            result = _with_env_fields(
                {
                    "status": contract.STATUS_LOGIN_FAILED,
                    "retry": True,
                    "message": str(exc),
                    "environment": contract.environment_payload(pending.env),
                },
                pending.env,
            )
            break
        if credentials is not None:
            result = _activate(settings, pending.env, credentials)
            break
        time.sleep(0.25)

    if result is None:
        result = _with_env_fields(
            {
                "status": contract.STATUS_LOGIN_TIMEOUT,
                "retry": True,
                "message": "登录请求已过期，需要重新调用 authenticate。",
            },
            pending.env,
        )
    pending.result = result
    ok = result.get("status") == contract.STATUS_AUTHORIZED
    flow.mark_result(ok, str(result.get("message") or ""))
    pending.done.set()
    _schedule_close(flow)


def _login_config(settings: Settings) -> LoginConfig:
    return LoginConfig(
        platform_url=settings.platform_url,
        authorize_url=settings.login_url,
        user_id_field=settings.user_id_field,
        sdk_code_field=settings.sdk_code_field,
        code_field=settings.code_field,
        code_exchange_url=settings.code_exchange_url,
        code_exchange_method=settings.code_exchange_method,
        code_exchange_format=settings.code_exchange_format,
        success_url=settings.success_url,
        timeout=settings.login_timeout,
        callback_port=settings.callback_port,
    )


def _save_selection(settings: Settings, env: EnvironmentInfo) -> str | None:
    try:
        state.save_selected(settings, env.env_root, env.python)
    except OSError as exc:
        return f"无法保存环境选择（{settings.state_file}）：{exc}"
    return None


def _resolve(
    settings: Settings, explicit: str | None
) -> tuple[EnvironmentInfo | None, dict[str, Any] | None, str | None]:
    """返回 (环境, 错误载荷, 警告)。"""
    selected = state.load_selected(settings)
    target = explicit or settings.python_override or selected
    if not target:
        return None, None, None

    source = "requested" if explicit else ("configured" if settings.python_override else "selected")
    try:
        info = environments.probe_environment(target, settings, source=source)
    except environments.EnvironmentLookupError as exc:
        if explicit:
            return None, contract.error(f"无法使用该 Python 环境：{exc}"), None
        return None, None, f"已保存的环境不可用（{target}）：{exc}；请重新选择。"
    return info, None, None


def _with_env_fields(result: dict[str, Any], env: EnvironmentInfo) -> dict[str, Any]:
    """顶层带上 interpreter / kaiwu_version，兼容已有 skill 契约。"""
    result.setdefault("interpreter", env.python)
    result.setdefault("kaiwu_version", env.kaiwu_version)
    return result


def _status_for_env(env: EnvironmentInfo) -> dict[str, Any]:
    payload = contract.environment_payload(env)
    if not env.sdk_installed:
        return _with_env_fields(contract.sdk_missing(payload), env)
    if env.license_valid:
        return _with_env_fields(
            {
                "status": contract.STATUS_OK,
                "environment": payload,
                "next": "license 可用，可以运行 SDK 求解代码；确认求解脚本使用 environment.python。",
            },
            env,
        )
    reason = "license_invalid" if env.license_present else "license_missing"
    return _with_env_fields(
        contract.auth_required(
            payload,
            reason=reason,
            message="license 不可用，需要重新授权。" if env.license_present else None,
        ),
        env,
    )


def _environment_options(
    settings: Settings,
) -> tuple[str | None, list[EnvironmentInfo], list[dict[str, Any]]]:
    selected = state.load_selected(settings)
    envs = environments.list_environments(settings, selected)
    selected_norm = _norm(selected) if selected else None
    payloads = [
        contract.environment_payload(
            env, selected=bool(selected_norm and _norm(env.env_root) == selected_norm)
        )
        for env in envs
    ]
    return selected, envs, payloads


def _can_create_payload() -> dict[str, Any]:
    return {
        "methods": ["venv", "conda", "uv"],
        "default_path": str(environments.default_environment_path("3.10")),
        "python_version": "3.10",
        "install_sdk_option": True,
    }


def _elicitation_available(ctx: Context | None) -> bool:
    """客户端是否声明了 form 模式 elicitation。"""
    capabilities = getattr(ctx, "client_capabilities", None) if ctx is not None else None
    elicitation = getattr(capabilities, "elicitation", None) if capabilities is not None else None
    return bool(
        elicitation is not None
        and (elicitation.form is not None or elicitation.url is None)
    )


def _client_agent_name(ctx: Context | None) -> str:
    """当前 MCP 客户端自报的名字（initialize 的 clientInfo）；取不到返回空串。"""
    try:
        session = getattr(ctx, "session", None) if ctx is not None else None
        params = getattr(session, "client_params", None)
        info = getattr(params, "client_info", None)
        name = getattr(info, "name", None)
    except Exception:  # noqa: BLE001 - 客户端信息只用于识别，不能影响登录
        return ""
    return name.strip() if isinstance(name, str) else ""


def _choice_labels(envs: list[EnvironmentInfo]) -> dict[str, EnvironmentInfo]:
    labels: dict[str, EnvironmentInfo] = {}
    for index, env in enumerate(envs, 1):
        version = env.python_version or "未知版本"
        sdk = f"kaiwu {env.kaiwu_version or '已安装'}" if env.sdk_installed else "未安装 kaiwu"
        label = f"{index}. {env.env_root} | Python {version} | {sdk}"
        while label in labels:
            label += " "
        labels[label] = env
    return labels


async def _environment_required_with_choice(
    ctx: Context | None, settings: Settings, warning: str | None = None
) -> dict[str, Any]:
    """返回 environment_required；客户端支持 elicitation 时直接让用户选择。"""
    selected, envs, payloads = _environment_options(settings)
    payload = contract.environment_required(
        payloads, selected=selected, can_create=_can_create_payload(), warning=warning
    )
    if not envs or not _elicitation_available(ctx):
        return payload

    labels = _choice_labels(envs)
    schema = create_model(
        "EnvironmentChoice",
        env_root=(
            str,
            Field(
                description="选择要授权的 Python 环境",
                json_schema_extra={"enum": list(labels)},
            ),
        ),
    )
    assert ctx is not None
    try:
        result = await ctx.elicit("请选择要授权的 Python 环境（取消后可手动新建）", schema)
    except Exception:  # noqa: BLE001 - elicitation 失败时退回普通载荷
        return payload

    action = getattr(result, "action", "unknown")
    if action != "accept":
        payload["elicitation"] = action
        return payload

    chosen = labels.get(result.data.env_root)
    if chosen is None:
        payload["warning"] = "没有匹配到所选环境，请重新选择。"
        return payload

    chosen.source = "selected"
    save_warning = _save_selection(settings, chosen)
    choice_result = _status_for_env(chosen)
    choice_result["selected_environment"] = chosen.env_root
    choice_result["selected_by"] = "elicitation"
    if save_warning:
        choice_result["warning"] = save_warning
    return choice_result


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


@server.tool()
def list_python_environments() -> dict:
    """Kaiwu SDK：列出本机可用的 Python 环境及其 kaiwu / license 状态。

    auth_status 返回 environment_required 时用它把候选环境展示给用户。
    只读，不改变当前选择；不要用脚本自行扫描环境或改写 license。
    """
    settings = _settings()
    selected = state.load_selected(settings)
    envs = environments.list_environments(settings, selected)
    selected_norm = _norm(selected) if selected else None
    return {
        "status": contract.STATUS_OK,
        "selected": selected,
        "environments": [
            contract.environment_payload(
                env, selected=bool(selected_norm and _norm(env.env_root) == selected_norm)
            )
            for env in envs
        ],
        "next": "让用户选择已有环境并调用 select_python_environment(path=...)，"
        "或调用 create_python_environment(...) 新建；也可以直接调用带 environment 参数的 auth_status。",
    }


@server.tool()
def select_python_environment(path: str) -> dict:
    """Kaiwu SDK：选择要授权的 Python 环境（环境根目录或 python 可执行文件）。

    auth_status 返回 environment_required、用户选定某个环境后调用。
    选择会保存到状态文件；随后 auth_status 会用该环境检查/写入 license。
    不要用代码自行查找环境或绕过本工具写 license。
    """
    settings = _settings()
    try:
        env = environments.probe_environment(path, settings, source="selected")
    except environments.EnvironmentLookupError as exc:
        return contract.error(f"无法使用该 Python 环境：{exc}")

    warning = _save_selection(settings, env)
    result = _status_for_env(env)
    result["selected_environment"] = env.env_root
    if warning:
        result["warning"] = warning
    return result


@server.tool()
def create_python_environment(
    path: str | None = None,
    method: str = "venv",
    python_version: str = "3.10",
    install_sdk: bool = False,
) -> dict:
    """Kaiwu SDK：新建 Python 环境并设为当前选择。

    用户明确要求新建、或已有环境都不可用时调用。
    method 支持 venv（默认，最快）、conda、uv。Kaiwu Enterprise 需要 Python 3.10。
    install_sdk=True 时创建后执行 ``python -m pip install kaiwu``（耗时较长）。
    不要用临时脚本手工建环境后绕过本工具。
    """
    settings = _settings()
    try:
        env = environments.create_environment(
            settings,
            path=path,
            method=method,
            python_version=python_version,
            install_sdk=install_sdk,
        )
    except environments.EnvironmentSetupError as exc:
        return contract.error(f"创建环境失败：{exc}")

    warning = _save_selection(settings, env)
    result = _status_for_env(env)
    result["created"] = True
    result["selected_environment"] = env.env_root
    if warning:
        result["warning"] = warning
    return result


@server.tool()
async def auth_status(
    ctx: Context,
    environment: str | None = None,
    wait_seconds: int = 0,
) -> dict:
    """Kaiwu SDK license 状态检查；运行 Kaiwu SDK 求解前必须先调用。

    凡是要 import kaiwu / 运行 Kaiwu 求解，第一步调用本工具；返回 ok 才可运行，
    其他状态按返回的 next 处理。有待完成的登录时顺手轮询一次。
    wait_seconds > 0 且有待完成登录时，在服务端等待最多这么多秒（上限 120），
    拿到结果立即返回，避免 agent 让用户手动确认。
    没有选择环境时返回 environment_required；客户端支持 elicitation 时
    直接弹出环境选项让用户选择。
    environment 参数可临时指定环境（不改变已保存的选择）。
    不要自己写代码检查 license 或生成 license.lic。
    """
    settings = _settings()

    pending = _pending
    if pending is not None:
        if environment and not _same_env(pending.env, environment):
            return _with_env_fields(
                contract.error(
                    f"当前登录绑定到 {pending.env.python}，与请求的 {environment} 不一致；"
                    "请完成当前登录，或等待超时后重新 authenticate。",
                    environment=contract.environment_payload(pending.env),
                ),
                pending.env,
            )
        deadline = time.monotonic() + max(
            0, min(int(wait_seconds or 0), MAX_WAIT_SECONDS)
        )
        while not pending.done.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.25)
        if pending.done.is_set() and pending.result is not None:
            _consume_pending(pending)
            return pending.result
        return _auth_pending_payload(pending)

    info, error, warning = _resolve(settings, environment)
    if error is not None:
        return error
    if info is None:
        return await _environment_required_with_choice(ctx, settings, warning)
    return _status_for_env(info)


@server.tool()
async def authenticate(ctx: Context, environment: str | None = None) -> dict:
    """Kaiwu SDK 浏览器授权；license 不可用时调用，不要自己写代码初始化 license。

    发起授权并立即返回 auth.url；用户完成后调用 auth_status(wait_seconds=60) 轮询，
    不要重复调用本工具，也不要要求用户回复「完成」。
    禁止用代码手写 license.lic 或直接调用 kaiwu.license.init 绕过本流程。
    没有选择环境时返回 environment_required；客户端支持 elicitation 时
    直接弹出环境选项让用户选择。
    登录页只接收 ``redirect_url``、``state``；目标环境信息
    留在本地，不发送给平台。凭据不会出现在返回值或日志中。
    """
    settings = _settings()

    global _pending
    if _pending is not None:
        existing = _pending
        if not existing.done.is_set() and not existing.flow.expired:
            if environment and not _same_env(existing.env, environment):
                return _with_env_fields(
                    contract.error(
                        f"已有登录绑定到 {existing.env.python}；请先完成该登录或等待超时后再切换环境。",
                        environment=contract.environment_payload(existing.env),
                    ),
                    existing.env,
                )
            return _with_env_fields(
                {
                    "status": contract.STATUS_AUTH_PENDING,
                    "reason": "login_already_started",
                    "auth": {"url": existing.flow.url},
                    "browser_opened": existing.flow.browser_opened,
                    "environment": contract.environment_payload(existing.env),
                    "retry": True,
                    "next": "登录已经发起。可在同一轮调用 auth_status(wait_seconds=60) 等待结果；"
                    "写入会在回调到达后自动完成。",
                },
                existing.env,
            )

        _consume_pending(existing)
        if not existing.done.is_set():
            existing.flow.mark_result(False, "登录请求已过期，请重新发起授权。")
            _schedule_close(existing.flow)

    info, error, warning = _resolve(settings, environment)
    if error is not None:
        return error
    if info is None:
        return await _environment_required_with_choice(ctx, settings, warning)
    if not info.sdk_installed:
        return _with_env_fields(
            contract.sdk_missing(contract.environment_payload(info)), info
        )
    if info.license_valid:
        result = _status_for_env(info)
        result["reason"] = "license_already_valid"
        return result

    user_id = os.getenv("KAIWU_USER_ID", "").strip()
    sdk_code = os.getenv("KAIWU_SDK_CODE", "").strip()
    if user_id and sdk_code:
        return _activate(
            settings,
            info,
            Credentials(user_id=user_id, sdk_code=sdk_code),
        )

    try:
        flow = login_flow.start_login(
            _login_config(settings),
            open_browser=(lambda url: False) if not settings.open_browser else webbrowser.open,
            agent_name=_client_agent_name(ctx),
        )
    except login_flow.LoginError as exc:
        return _with_env_fields(
            {
                "status": contract.STATUS_LOGIN_FAILED,
                "retry": True,
                "message": str(exc),
                "environment": contract.environment_payload(info),
            },
            info,
        )

    _pending = _Pending(flow=flow, env=info)
    threading.Thread(
        target=_activate_when_ready,
        args=(settings, _pending),
        daemon=True,
    ).start()
    return _with_env_fields(
        {
            "status": contract.STATUS_AUTH_REQUIRED,
            "reason": "login_started",
            "auth": {"url": flow.url},
            "browser_opened": flow.browser_opened,
            "environment": contract.environment_payload(info),
            "next": "让用户完成登录（浏览器通常已打开；没有就打开 auth.url）。"
            "写入会在回调到达后自动完成；可调用 auth_status(wait_seconds=60) 等待结果，"
            "不需要让用户再确认。",
        },
        info,
    )


# ---------------------------------------------------------------------------
# 登录轮询与写入
# ---------------------------------------------------------------------------


MAX_WAIT_SECONDS = 120


def _activate(
    settings: Settings, env: EnvironmentInfo, credentials: Credentials
) -> dict[str, Any]:
    payload = contract.environment_payload(env)
    try:
        result = license_store.activate(
            settings,
            env,
            user_id=credentials.user_id,
            sdk_code=credentials.sdk_code,
            dry_run=settings.auth_dry_run,
        )
    except license_store.LicenseRejected as exc:
        return _with_env_fields(
            {
                "status": contract.STATUS_LOGIN_FAILED,
                "retry": True,
                "message": str(exc),
                "environment": payload,
            },
            env,
        )
    except license_store.LicenseWriteError:
        return _with_env_fields(
            contract.error("license 写入或校验失败。", environment=payload), env
        )
    except license_store.LicenseError:
        return _with_env_fields(
            contract.error("license 处理失败。", environment=payload), env
        )

    try:
        checked = environments.probe_environment(env.python, settings, source="target")
    except environments.EnvironmentLookupError:
        checked = env

    license_result: dict[str, Any] = {"verified": bool(result.get("verified"))}
    if result.get("dry_run"):
        license_result["dry_run"] = True

    return _with_env_fields(
        {
            "status": contract.STATUS_AUTHORIZED,
            "environment": contract.environment_payload(checked),
            "license": license_result,
            "next": "license 已写入目标环境，可以运行 SDK 求解代码；"
            "确认求解脚本使用 environment.python。",
        },
        checked,
    )


def main() -> None:
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
"""浏览器登录与本地回调。

两段式设计，客户端只需能调用普通工具：

    pending = start_login(config)                         # 立即返回登录地址
    pending.poll()                                        # 每次查一次，None 表示未完成

登录页收到 ``redirect_url``、``state`` 与 ``union_id``（本机固定 ID，可用
``union_id_field`` 改名或置空关闭）；``state`` 在能取到客户端名时会带上
``.<base64url(名字)>`` 后缀。用户授权后按
``/callback/<code>/<state>`` 跳回本机回调，MCP 用 code 换取
``user_id`` / ``sdk_code``。
"""

from __future__ import annotations

import base64
import json
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from . import union_id as union_id_store
from .config import (
    DEFAULT_CODE_EXCHANGE_FORMAT,
    DEFAULT_CODE_EXCHANGE_METHOD,
    DEFAULT_LOGIN_TIMEOUT,
    PLATFORM_URL,
)

CALLBACK_PATH = "/callback"

# state 里携带的 agent 名字：先截断再 base64url 编码，用 "." 与随机部分拼接。
# 随机部分（token_urlsafe）不会产生 "."，所以分隔符不会歧义；"." 在 URL 路径里也安全。
AGENT_NAME_MAX = 48
STATE_AGENT_SEPARATOR = "."


class LoginError(Exception):
    """登录流程失败。"""


class LoginTimeout(LoginError):
    """等待用户登录超时。"""


@dataclass(frozen=True)
class Credentials:
    user_id: str
    sdk_code: str


@dataclass(frozen=True)
class LoginConfig:
    platform_url: str = PLATFORM_URL
    authorize_url: str = ""
    user_id_field: str = "user_id"
    sdk_code_field: str = "sdk_code"
    code_field: str = "code"
    code_exchange_url: str = ""
    code_exchange_method: str = DEFAULT_CODE_EXCHANGE_METHOD
    code_exchange_format: str = DEFAULT_CODE_EXCHANGE_FORMAT
    success_url: str = ""
    timeout: int = DEFAULT_LOGIN_TIMEOUT
    callback_port: int = 0
    # 登录地址里携带本机固定 ID 的参数名；置空则不携带。
    union_id_field: str = "union_id"

    @property
    def callback_enabled(self) -> bool:
        return bool(self.code_exchange_url)


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def _display_url(url: str) -> str:
    """错误信息里只显示 scheme/host/path，避免把授权码或 token 写进日志。"""
    parsed = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def _read_json(request: urllib.request.Request, timeout: int = 15) -> dict[str, Any]:
    display = _display_url(request.full_url)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        raise LoginError(f"{display} 返回 HTTP {exc.code}") from exc
    except Exception as exc:  # noqa: BLE001 - 网络与解析错误统一为登录失败
        raise LoginError(f"请求 {display} 失败: {exc}") from exc
    if not isinstance(payload, dict):
        raise LoginError(f"{display} 返回的内容不是 JSON 对象")
    return payload


def _get_json(url: str) -> dict[str, Any]:
    return _read_json(urllib.request.Request(url, method="GET"))


def _post_json(url: str, form: dict[str, str]) -> dict[str, Any]:
    body = urllib.parse.urlencode(form).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    return _read_json(request)


def _post_json_body(url: str, payload: dict[str, str]) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    return _read_json(request)


def _exchange_code(config: "LoginConfig", code: str) -> "Credentials":
    """用回调里的临时授权码换取 user_id / sdk_code。"""
    if not config.code_exchange_url:
        raise LoginError("收到临时授权码，但没有配置换取接口")
    field = config.code_field or "code"
    method = (config.code_exchange_method or "POST").upper()
    if method == "GET":
        payload = _get_json(
            _append_params(config.code_exchange_url, {field: code})
        )
    elif (config.code_exchange_format or "json").lower() == "form":
        payload = _post_json(config.code_exchange_url, {field: code})
    else:
        payload = _post_json_body(config.code_exchange_url, {field: code})
    return _extract_credentials(payload, config)


def _first(data: dict[str, Any], keys: list[str]) -> str:
    for key in keys:
        value = data.get(key)
        if isinstance(value, (str, int)) and str(value).strip():
            return str(value).strip()
    return ""


def _extract_credentials(
    payload: dict[str, Any],
    config: LoginConfig,
) -> Credentials:
    source = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    user_id = _first(source, [config.user_id_field, "user_id"])
    sdk_code = _first(source, [config.sdk_code_field, "sdk_code"])
    if not user_id:
        raise LoginError(f"换取响应缺少 {config.user_id_field}")
    if not sdk_code:
        raise LoginError(f"换取响应缺少 {config.sdk_code_field}")
    return Credentials(user_id=user_id, sdk_code=sdk_code)


# ---------------------------------------------------------------------------
# 待完成的登录
# ---------------------------------------------------------------------------


class PendingLogin:
    """一次已经发起、等待用户完成的登录。``poll()`` 可以在任意工具调用里重复调用。"""

    def __init__(
        self,
        *,
        url: str,
        expires_at: float,
        browser_opened: bool,
        config: LoginConfig,
        result: "_Result | None" = None,
        server: ThreadingHTTPServer | None = None,
        thread: threading.Thread | None = None,
        state: str = "",
    ) -> None:
        self.url = url
        self.expires_at = expires_at
        self.browser_opened = browser_opened
        self._config = config
        self._result = result
        self._server = server
        self._thread = thread
        self._state = state
        self._cached: Credentials | None = None
        self._closed = False

    @property
    def expired(self) -> bool:
        return time.time() >= self.expires_at

    def poll(self) -> Credentials | None:
        """返回凭据表示完成；``None`` 表示用户还没登录完。"""
        if self._cached is not None:
            return self._cached
        if self.expired:
            raise LoginTimeout("登录请求已过期")

        assert self._result is not None
        if not self._result.done.is_set():
            return None

        values = self._result.values
        if values.get("state") != self._state:
            raise LoginError("回调 state 不匹配，已拒绝本次授权")

        code = _first(values, [self._config.code_field, "code"])
        if not code:
            raise LoginError("回调缺少临时授权码")
        self._cached = _exchange_code(self._config, code)
        return self._cached

    def mark_result(self, ok: bool, message: str = "") -> None:
        """license 写入完成后标记结果，供本地回调页轮询。"""
        assert self._result is not None
        self._result.phase = "authorized" if ok else "failed"
        self._result.message = message

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            if self._thread is not None:
                self._thread.join(timeout=2)
            self._server = None


# ---------------------------------------------------------------------------
# 发起登录
# ---------------------------------------------------------------------------


class _Result:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.values: dict[str, str] = {}
        self.phase = "pending"
        self.message = ""


def _is_http_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _callback_path_values(path: str) -> dict[str, list[str]] | None:
    """只接受 /callback/<code>/<state>（与 kaiwu_auth.issue_code 一致）。"""
    prefix = CALLBACK_PATH + "/"
    if not path.startswith(prefix):
        return None
    segments = [
        urllib.parse.unquote(segment)
        for segment in path[len(prefix):].split("/")
        if segment
    ]
    if len(segments) != 2:
        return None
    return {"code": [segments[0]], "state": [segments[1]]}


WAITING_CALLBACK_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>Kaiwu 授权</title></head>
<body style="font-family:system-ui;max-width:560px;margin:80px auto;line-height:1.6">
<h2 id="title">正在写入 license…</h2>
<p id="status">请稍候，完成后会自动跳转。</p>
<script>
(function () {
  var tries = 0;
  function tick() {
    fetch("/callback/status", {cache: "no-store"})
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (d.status === "authorized") {
          if (d.redirect) { location.replace(d.redirect); return; }
          document.getElementById("title").textContent = "授权成功";
          document.getElementById("status").textContent = "可以关闭此页面，回到编辑器继续。";
          return;
        }
        if (d.status === "failed") {
          document.getElementById("title").textContent = "授权失败";
          document.getElementById("status").textContent = d.message || "请回到编辑器查看 auth_status。";
          return;
        }
        tries += 1;
        if (tries > 120) {
          document.getElementById("title").textContent = "仍在处理";
          document.getElementById("status").textContent = "请回到编辑器查看 auth_status。";
          return;
        }
        setTimeout(tick, 500);
      })
      .catch(function () { setTimeout(tick, 1000); });
  }
  tick();
})();
</script>
</body></html>
"""


def _make_handler(result: _Result, success_url: str = ""):
    if success_url and not _is_http_url(success_url):
        success_url = ""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:  # noqa: A003 - 不打印访问日志
            pass

        def _send_html(self, body: str, status: int = 200) -> None:
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _send_json(self, payload: dict[str, Any]) -> None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            path = urllib.parse.urlparse(self.path).path
            if path.rstrip("/") == CALLBACK_PATH + "/status":
                self._send_json(
                    {
                        "status": result.phase,
                        "message": result.message,
                        "redirect": success_url if result.phase == "authorized" else "",
                    }
                )
                return
            values = _callback_path_values(path)
            if values is None:
                self.send_error(404)
                return
            result.values = {key: items[0] for key, items in values.items()}
            result.done.set()
            self._send_html(WAITING_CALLBACK_PAGE)

    return Handler


def _append_params(url: str, params: dict[str, str]) -> str:
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}{urllib.parse.urlencode(params)}"


def _open(open_browser: Callable[[str], bool], url: str) -> bool:
    try:
        return bool(open_browser(url))
    except Exception:  # noqa: BLE001 - 打不开浏览器不影响返回 URL
        return False


def _union_id_value() -> str:
    """本机固定 union_id；取不到时返回空串，不能影响登录流程。"""
    try:
        return union_id_store.union_id()
    except Exception:  # noqa: BLE001 - union_id 只用于识别，失败时省略该参数
        return ""


def _agent_token(name: str) -> str:
    """把 agent 名字编码成 state 里安全的片段。

    截断到 ``AGENT_NAME_MAX`` 个字符后做 base64url 编码并去掉 ``=`` 填充，
    结果只含 ``[A-Za-z0-9_-]``，不含 ``/``、空白或 ``.``。
    """
    value = (name or "").strip()[:AGENT_NAME_MAX]
    if not value:
        return ""
    raw = value.encode("utf-8", errors="replace")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _build_state(agent_name: str = "") -> str:
    """随机 state；能拿到 agent 名字时编码后附在 ``.`` 之后，随机部分始终在前。"""
    state = secrets.token_urlsafe(16)
    token = _agent_token(agent_name)
    if token:
        return f"{state}{STATE_AGENT_SEPARATOR}{token}"
    return state


def start_login(
    config: LoginConfig,
    *,
    open_browser: Callable[[str], bool] = webbrowser.open,
    agent_name: str = "",
) -> PendingLogin:
    """发起登录并立即返回；用户完成后调用 ``poll()``。"""
    expires_at = time.time() + config.timeout

    if not config.callback_enabled:
        raise LoginError(
            "未配置登录回调：换取接口为空。"
            "登录页与接口地址写死在代码里。"
        )

    result = _Result()
    try:
        server = ThreadingHTTPServer(
            ("127.0.0.1", config.callback_port),
            _make_handler(result, config.success_url),
        )
    except OSError as exc:
        raise LoginError(
            f"无法监听 127.0.0.1:{config.callback_port}：{exc}"
        ) from exc
    server.daemon_threads = True
    port = server.server_address[1]
    callback_url = f"http://127.0.0.1:{port}{CALLBACK_PATH}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    state = _build_state(agent_name)
    login_url = config.authorize_url or config.platform_url
    params = {
        "redirect_url": callback_url,
        "state": state,
    }
    union_field = (config.union_id_field or "").strip()
    if union_field:
        union_value = _union_id_value()
        if union_value:
            params[union_field] = union_value
    target = _append_params(login_url, params)
    opened = _open(open_browser, target)

    return PendingLogin(
        url=target,
        expires_at=expires_at,
        browser_opened=opened,
        config=config,
        result=result,
        server=server,
        thread=thread,
        state=state,
    )
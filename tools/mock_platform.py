"""本地 mock 平台，用于在真实平台未支持回调时验证整条授权链路。

实现与真实平台相同的协议：

- ``GET /?redirect_url=...&state=...``  登录页
- ``POST /login``  登录后 302 回 ``redirect_url/<code>/<state>``
- ``GET /authorizationSuccess``（兼容 ``/auth/success``）静态授权成功页
- ``GET|POST /sso/api/exchange_code``（兼容 ``/api/exchange_code``）用临时授权码换 user_id / sdk_code
- ``POST /kdev/sdk-code/license``（user_id + sdk_code）返回 license

运行：

    python tools/mock_platform.py --port 8765

然后给 MCP 配置::

    KAIWU_AUTH_DRY_RUN=1

并把 ``kaiwu_license_mcp/config.py`` 的 ``LOGIN_URL`` / ``PLATFORM_URL``
临时指向 http://127.0.0.1:8765。
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

MOCK_AUTH_CODE = "mock-auth-code"
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _b64url(data: dict[str, Any]) -> str:
    raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def make_mock_license(user_id: str, sdk_code: str, qubits: int = 30) -> str:
    header = _b64url({"alg": "RS256", "typ": "JWT"})
    exp = int(time.time()) + 180 * 24 * 3600
    payload = _b64url(
        {
            "user_id": user_id,
            "user_level": 1,
            "qubits": qubits,
            "exp": exp,
            "is_statistics": False,
        }
    )
    signature = _b64url({"mock": True, "sdk_code": sdk_code})
    return f"{header}.{payload}.{signature}"


def _success_page() -> str:
    return """<!doctype html><html lang="zh"><meta charset="utf-8">
<title>授权成功</title>
<body style="font-family:system-ui;max-width:560px;margin:80px auto;line-height:1.6">
<h2>授权成功</h2>
<p>登录与授权已完成，可以关闭此页面，回到编辑器继续。</p>
</body></html>"""


def _login_page(redirect_url: str, state: str) -> str:
    return f"""<!doctype html><html lang="zh"><meta charset="utf-8">
<title>Mock 授权平台</title>
<body style="font-family:system-ui;max-width:560px;margin:60px auto;line-height:1.6">
<h2>Mock 授权平台</h2>
<p>这是本地测试用登录页，不会访问真实平台。</p>
<form method="post" action="/login">
  <input type="hidden" name="redirect_url" value="{html.escape(redirect_url)}">
  <input type="hidden" name="state" value="{html.escape(state)}">
  <button type="submit" style="padding:10px 22px;font-size:16px">登录并授权</button>
</form>
</body></html>"""


def _safe_redirect(redirect_url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(redirect_url)
    except ValueError:
        return False
    return (
        parsed.scheme == "http"
        and (parsed.hostname or "").lower() in ALLOWED_HOSTS
        and bool(parsed.port)
        and parsed.path == "/callback"
    )


class MockPlatform:
    def __init__(
        self,
        *,
        user_id: str = "10001",
        sdk_code: str = "MOCK-SDK-CODE",
        qubits: int = 30,
    ) -> None:
        self.user_id = user_id
        self.sdk_code = sdk_code
        self.qubits = qubits
        self.auth_code = MOCK_AUTH_CODE
        self.last_license_request: dict[str, Any] | None = None
        self.last_code_exchange: dict[str, Any] | None = None

    def handler(self):
        platform = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:  # noqa: A003
                pass

            def _send(self, status: int, body: bytes, content_type: str) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _json(self, status: int, payload: dict[str, Any]) -> None:
                self._send(
                    status,
                    json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8",
                )

            def _exchange(self, code: str) -> None:
                platform.last_code_exchange = {"code": code}
                if code != platform.auth_code:
                    self._json(200, {"code": "1001", "msg": "invalid code"})
                    return
                self._json(
                    200,
                    {
                        "user_id": platform.user_id,
                        "sdk_code": platform.sdk_code,
                    },
                )

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path == "/":
                    query = urllib.parse.parse_qs(parsed.query)
                    redirect_url = (query.get("redirect_url") or [""])[0]
                    state = (query.get("state") or [""])[0]
                    self._send(
                        200,
                        _login_page(redirect_url, state).encode("utf-8"),
                        "text/html; charset=utf-8",
                    )
                    return
                if parsed.path in {"/api/exchange_code", "/sso/api/exchange_code"}:
                    query = urllib.parse.parse_qs(parsed.query)
                    self._exchange((query.get("code") or [""])[0])
                    return
                if parsed.path in {"/auth/success", "/authorizationSuccess"}:
                    self._send(
                        200,
                        _success_page().encode("utf-8"),
                        "text/html; charset=utf-8",
                    )
                    return
                self._json(404, {"error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)

                if parsed.path == "/login":
                    form = urllib.parse.parse_qs(body.decode("utf-8"))
                    redirect_url = (form.get("redirect_url") or [""])[0]
                    state = (form.get("state") or [""])[0]
                    if not _safe_redirect(redirect_url):
                        self._json(400, {"error": "invalid_redirect_url"})
                        return
                    location = (
                        redirect_url.rstrip("/")
                        + "/"
                        + urllib.parse.quote(platform.auth_code, safe="")
                        + "/"
                        + urllib.parse.quote(state, safe="")
                    )
                    self.send_response(302)
                    self.send_header("Location", location)
                    self.send_header("Content-Length", "0")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    return

                if parsed.path in {"/api/exchange_code", "/sso/api/exchange_code"}:
                    code = ""
                    try:
                        payload = json.loads(body or b"{}")
                    except json.JSONDecodeError:
                        form = urllib.parse.parse_qs(body.decode("utf-8", "replace"))
                        code = (form.get("code") or [""])[0]
                    else:
                        if isinstance(payload, dict):
                            code = str(payload.get("code") or "")
                    self._exchange(code)
                    return

                if parsed.path == "/kdev/sdk-code/license":
                    try:
                        payload = json.loads(body or b"{}")
                    except json.JSONDecodeError:
                        self._json(400, {"code": "400", "msg": "invalid json"})
                        return
                    platform.last_license_request = {
                        "user_id": payload.get("user_id"),
                        "sdk_code": payload.get("sdk_code"),
                    }
                    if (
                        payload.get("user_id") != platform.user_id
                        or payload.get("sdk_code") != platform.sdk_code
                    ):
                        self._json(200, {"code": "1001", "msg": "sdk code invalid"})
                        return
                    self._json(
                        200,
                        {
                            "code": "0",
                            "data": make_mock_license(
                                platform.user_id, platform.sdk_code, platform.qubits
                            ),
                        },
                    )
                    return

                self._json(404, {"error": "not_found"})

        return Handler


def create_server(
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    user_id: str = "10001",
    sdk_code: str = "MOCK-SDK-CODE",
    qubits: int = 30,
) -> tuple[ThreadingHTTPServer, MockPlatform]:
    platform = MockPlatform(
        user_id=user_id, sdk_code=sdk_code, qubits=qubits
    )
    server = ThreadingHTTPServer((host, port), platform.handler())
    server.daemon_threads = True
    return server, platform


def main() -> None:
    parser = argparse.ArgumentParser(description="Kaiwu license 授权 mock 平台")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--user-id", default="10001")
    parser.add_argument("--sdk-code", default="MOCK-SDK-CODE")
    parser.add_argument("--qubits", type=int, default=30)
    args = parser.parse_args()

    server, platform = create_server(
        host=args.host,
        port=args.port,
        user_id=args.user_id,
        sdk_code=args.sdk_code,
        qubits=args.qubits,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://{args.host}:{args.port}"
    print(f"mock platform: {base}/")
    print(f"exchange:      {base}/api/exchange_code")
    print(f"success:       {base}/authorizationSuccess")
    print(f"license:       {base}/kdev/sdk-code/license")
    print(f"user_id={platform.user_id} sdk_code={platform.sdk_code}")
    print("Ctrl+C 退出")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
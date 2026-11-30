"""服务配置。

地址写死在代码里，不通过环境变量配置：

- ``LOGIN_URL``：登录页地址，原样打开；
- ``PLATFORM_URL``：接口基地址，各接口路径写死，运行时拼接。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

PLATFORM_URL = "https://openapi.qboson.com"
LOGIN_URL = "https://platform.qboson.com/login"

DEFAULT_LICENSE_MODE = "sdk"
DEFAULT_LOGIN_TIMEOUT = 180
DEFAULT_CODE_EXCHANGE_METHOD = "POST"
DEFAULT_CODE_EXCHANGE_FORMAT = "json"
CODE_EXCHANGE_PATH = "/sso/api/exchange_code"
SUCCESS_PATH = "/authorizationSuccess"
LICENSE_PATH = "/kdev/sdk-code/license"


def _text(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _flag(name: str, default: bool = False) -> bool:
    value = _text(name).lower()
    if not value:
        return default
    return value not in {"0", "false", "no", "off"}


def _state_file() -> Path:
    override = _text("KAIWU_MCP_STATE")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".kaiwu" / "license-mcp.json"


def _origin(url: str) -> str:
    """取 scheme://host[:port]，用于把成功页挂在登录页同一域名下。"""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, "", "", ""))


@dataclass(frozen=True)
class Settings:
    """一次工具调用使用的配置快照。"""

    platform_url: str = PLATFORM_URL
    login_url: str = LOGIN_URL
    license_url: str = ""
    license_mode: str = DEFAULT_LICENSE_MODE

    user_id_field: str = "user_id"
    sdk_code_field: str = "sdk_code"
    license_field: str = "license"
    code_field: str = "code"
    code_exchange_url: str = ""
    code_exchange_method: str = DEFAULT_CODE_EXCHANGE_METHOD
    code_exchange_format: str = DEFAULT_CODE_EXCHANGE_FORMAT
    success_url: str = ""

    login_timeout: int = DEFAULT_LOGIN_TIMEOUT
    callback_port: int = 0

    state_file: Path = Path.home() / ".kaiwu" / "license-mcp.json"
    python_override: str = ""
    probe_pythonpath: str = ""
    base_python: str = ""
    conda_exe: str = ""
    uv_exe: str = ""
    extra_envs: tuple[str, ...] = ()
    auth_dry_run: bool = False
    open_browser: bool = True
    sdk_package: str = "kaiwu"
    pip_index_url: str = ""

    @classmethod
    def from_env(cls) -> "Settings":
        platform_url = PLATFORM_URL
        login_url = LOGIN_URL
        mode = (_text("KAIWU_LICENSE_MODE", DEFAULT_LICENSE_MODE) or DEFAULT_LICENSE_MODE).lower()
        if mode not in {"api", "sdk"}:
            raise ValueError("KAIWU_LICENSE_MODE 只能是 api 或 sdk")

        user_id_field = _text("KAIWU_USER_ID_FIELD", "user_id") or "user_id"
        sdk_code_field = _text("KAIWU_SDK_CODE_FIELD", "sdk_code") or "sdk_code"
        license_field = _text("KAIWU_LICENSE_FIELD", "license") or "license"
        code_field = _text("KAIWU_CODE_FIELD", "code") or "code"
        code_method = (
            _text("KAIWU_CODE_EXCHANGE_METHOD", DEFAULT_CODE_EXCHANGE_METHOD)
            or DEFAULT_CODE_EXCHANGE_METHOD
        ).upper()
        if code_method not in {"GET", "POST"}:
            raise ValueError("KAIWU_CODE_EXCHANGE_METHOD 只能是 GET 或 POST")
        code_format = (
            _text("KAIWU_CODE_EXCHANGE_FORMAT", DEFAULT_CODE_EXCHANGE_FORMAT)
            or DEFAULT_CODE_EXCHANGE_FORMAT
        ).lower()
        if code_format not in {"json", "form"}:
            raise ValueError("KAIWU_CODE_EXCHANGE_FORMAT 只能是 json 或 form")

        extra = tuple(
            item.strip()
            for item in _text("KAIWU_EXTRA_ENVS").split(os.pathsep)
            if item.strip()
        )

        return cls(
            platform_url=platform_url,
            login_url=login_url,
            license_url="" if mode == "sdk" else platform_url + LICENSE_PATH,
            license_mode=mode,
            user_id_field=user_id_field,
            sdk_code_field=sdk_code_field,
            license_field=license_field,
            code_field=code_field,
            code_exchange_url=platform_url + CODE_EXCHANGE_PATH,
            code_exchange_method=code_method,
            code_exchange_format=code_format,
            success_url=_origin(login_url) + SUCCESS_PATH,
            login_timeout=int(_text("KAIWU_LOGIN_TIMEOUT", str(DEFAULT_LOGIN_TIMEOUT))),
            callback_port=int(_text("KAIWU_CALLBACK_PORT", "0")),
            state_file=_state_file(),
            python_override=_text("KAIWU_PYTHON"),
            probe_pythonpath=_text("KAIWU_PYTHONPATH"),
            base_python=_text("KAIWU_BASE_PYTHON"),
            conda_exe=_text("KAIWU_CONDA_EXE"),
            uv_exe=_text("KAIWU_UV_EXE"),
            extra_envs=extra,
            auth_dry_run=_flag("KAIWU_AUTH_DRY_RUN"),
            open_browser=not _flag("KAIWU_NO_BROWSER"),
            sdk_package=_text("KAIWU_SDK_PACKAGE", "kaiwu") or "kaiwu",
            pip_index_url=_text("KAIWU_PIP_INDEX_URL"),
        )
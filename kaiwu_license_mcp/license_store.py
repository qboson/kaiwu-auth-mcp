"""license 下载与写入。

两种模式：

- ``api``（默认）：MCP 用授权码请求平台 license 接口，拿到 license 字符串后写入目标环境。
- ``sdk``：在目标解释器里调用 ``kaiwu.license.init(user_id, sdk_code)``，由 SDK 自己下载并写入。

两种模式都以目标环境的 ``<site-packages>/kaiwu/license.lic`` 为落点，写入后立即校验；
校验失败会恢复原文件，避免把坏 license 留在环境里。
"""

from __future__ import annotations

import json
import os
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import environments
from .config import Settings
from .environments import EnvironmentInfo

LICENSE_FILENAME = "license.lic"
LICENSE_SEPARATOR = "_sdkCode_"


class LicenseError(Exception):
    """license 获取或写入失败。"""


class LicenseRejected(LicenseError):
    """平台拒绝授权码，或登录凭据不完整。"""


class LicenseWriteError(LicenseError):
    """license 无法写入目标环境或写入后校验失败。"""


@dataclass
class LicenseInfo:
    license: str


def _first(data: dict[str, Any], keys: list[str]) -> str:
    for key in keys:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def download(settings: Settings, user_id: str, sdk_code: str) -> LicenseInfo:
    """通过授权码向平台请求 license。"""
    if not settings.license_url:
        raise LicenseRejected("当前 license 模式不下载 license 文件（KAIWU_LICENSE_MODE=sdk）")
    if not user_id or not sdk_code:
        raise LicenseRejected("缺少 user_id 或 sdk_code，无法下载 license")

    body = json.dumps({"user_id": user_id, "sdk_code": sdk_code}).encode("utf-8")
    request = urllib.request.Request(
        settings.license_url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        raise LicenseRejected(
            f"license 接口返回 HTTP {exc.code}，请确认授权码与平台地址。"
        ) from exc
    except Exception as exc:  # noqa: BLE001 - 网络/解析错误统一上报
        raise LicenseRejected(f"请求 license 接口失败: {exc}") from exc

    if not isinstance(payload, dict):
        raise LicenseRejected("license 接口返回的内容不是 JSON 对象")

    code = payload.get("code", payload.get("status"))
    if code is not None and code is not True:
        normalized = str(code).strip().lower()
        if normalized not in {"0", "200", "ok", "success"}:
            message = _first(payload, ["msg", "message", "detail", "error"])
            raise LicenseRejected(f"平台拒绝了授权码：{message or code}")

    data = payload.get("data", payload)
    if isinstance(data, dict):
        license_text = _first(
            data, [settings.license_field, "license", "license_str", "token"]
        )
        nested = data.get("data")
        if not license_text and isinstance(nested, dict):
            license_text = _first(
                nested, [settings.license_field, "license", "license_str", "token"]
            )
    else:
        license_text = data.strip() if isinstance(data, str) else ""

    if not license_text:
        raise LicenseRejected("license 接口响应里没有 license 字符串")

    return LicenseInfo(license=license_text)


def license_target(env: EnvironmentInfo) -> Path:
    if not env.kaiwu_dir:
        raise LicenseWriteError("目标环境没有 kaiwu 包目录，无法定位 license 路径")
    if env.license_path:
        return Path(env.license_path)
    return Path(env.kaiwu_dir) / LICENSE_FILENAME


def write_license(env: EnvironmentInfo, license_text: str, sdk_code: str) -> Path:
    """原子写入 ``<license>_sdkCode_<sdk_code>``。"""
    license_text = (license_text or "").strip()
    sdk_code = (sdk_code or "").strip()
    if not license_text:
        raise LicenseWriteError("license 内容为空")
    if not sdk_code:
        raise LicenseWriteError("缺少 sdk_code，无法生成 SDK 可读取的 license 文件")
    if LICENSE_SEPARATOR in license_text:
        license_text = license_text.split(LICENSE_SEPARATOR)[0].strip()
        if not license_text:
            raise LicenseWriteError("license 内容为空")

    target = license_target(env)
    if not target.parent.is_dir():
        raise LicenseWriteError(f"license 目录不存在：{target.parent}")

    try:
        handle = tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=target.parent,
            prefix=".license-",
            suffix=".tmp",
            delete=False,
        )
    except OSError as exc:
        raise LicenseWriteError(f"无法在 {target.parent} 创建临时文件: {exc}") from exc
    temp_path = Path(handle.name)
    try:
        with handle:
            handle.write(f"{license_text}{LICENSE_SEPARATOR}{sdk_code}")
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            os.chmod(temp_path, 0o600)
        os.replace(temp_path, target)
    except OSError as exc:
        try:
            temp_path.unlink()
        except OSError:
            pass
        raise LicenseWriteError(f"无法写入 {target}: {exc}") from exc
    return target


def _init_via_sdk(
    settings: Settings, python_exe: str, user_id: str, sdk_code: str
) -> None:
    code = (
        "import json, os, sys\n"
        "sys.path = [p for p in sys.path if p not in ('', os.getcwd())]\n"
        "import kaiwu.license as _license\n"
        "data = json.load(sys.stdin)\n"
        "_license.init(data['user_id'], data['sdk_code'])\n"
        "print('OK')\n"
    )
    extra_env = (
        {"PYTHONPATH": settings.probe_pythonpath}
        if settings.probe_pythonpath
        else None
    )
    try:
        proc = environments.run_python(
            python_exe,
            code,
            timeout=120,
            input_text=json.dumps({"user_id": user_id, "sdk_code": sdk_code}),
            extra_env=extra_env,
            clean_pythonpath=True,
        )
    except Exception as exc:  # noqa: BLE001 - 子进程启动失败
        raise LicenseWriteError(f"调用目标环境 SDK 失败: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise LicenseRejected(
            "目标环境 SDK 下载 license 失败："
            + (detail[-1][:500] if detail else f"退出码 {proc.returncode}")
        )


def _restore(target: Path, backup: bytes | None) -> None:
    try:
        if backup is None:
            target.unlink(missing_ok=True)
        else:
            target.write_bytes(backup)
    except OSError:
        pass


def activate(
    settings: Settings,
    env: EnvironmentInfo,
    *,
    user_id: str,
    sdk_code: str,
    license_text: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """把 license 写入目标环境并校验；失败时恢复原文件。"""
    if not env.sdk_installed or not env.kaiwu_dir:
        raise LicenseWriteError("目标环境没有安装 kaiwu，license 无处可写")

    target = license_target(env)
    if dry_run:
        return {
            "dry_run": True,
            "license_path": str(target),
            "message": "KAIWU_AUTH_DRY_RUN=1，未真实写入 license。",
        }

    backup: bytes | None = None
    if target.is_file():
        try:
            backup = target.read_bytes()
        except OSError as exc:
            raise LicenseWriteError(f"无法读取现有 license: {exc}") from exc

    try:
        if settings.license_mode == "sdk":
            if not user_id or not sdk_code:
                raise LicenseRejected("SDK 模式需要 user_id 和 sdk_code")
            _init_via_sdk(settings, env.python, user_id, sdk_code)
        elif license_text:
            write_license(env, license_text, sdk_code)
        else:
            info = download(settings, user_id, sdk_code)
            write_license(env, info.license, sdk_code)

        try:
            checked = environments.probe_environment(env.python, settings, source="target")
        except environments.EnvironmentLookupError as exc:
            raise LicenseWriteError(f"license 写入后无法校验: {exc}") from exc

        if not checked.license_valid:
            raise LicenseWriteError(
                "license 写入后校验失败："
                + (checked.license_error or "目标环境 SDK 拒绝了该 license")
            )

        return {
            "license_path": str(target),
            "expires_at": checked.license_expires_at,
            "verified": True,
        }
    except BaseException:
        _restore(target, backup)
        raise
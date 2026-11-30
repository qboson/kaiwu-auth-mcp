"""Python 环境发现、license 探测与环境创建。

目标环境由“环境根目录”或“python 可执行文件”指定。所有检查都通过目标解释器
的子进程完成，避免本服务与目标环境耦合，也不要求本服务自身安装 kaiwu。
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .config import Settings

IS_WINDOWS = os.name == "nt"
CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0
MAX_ENVIRONMENTS = 30
MAX_PROBE_WORKERS = 8


class EnvironmentLookupError(Exception):
    """找不到或无法运行指定的 Python 环境。"""


class EnvironmentSetupError(Exception):
    """创建环境或安装 SDK 失败。"""


# ---------------------------------------------------------------------------
# 子进程
# ---------------------------------------------------------------------------


def _run(
    argv: list[str],
    *,
    timeout: float,
    extra_env: dict[str, str] | None = None,
    input_text: str | None = None,
    clean_pythonpath: bool = False,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if clean_pythonpath:
        env.pop("PYTHONPATH", None)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    if extra_env:
        env.update(extra_env)

    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "env": env,
    }
    if IS_WINDOWS:
        kwargs["creationflags"] = CREATE_NO_WINDOW
    if input_text is None:
        kwargs["stdin"] = subprocess.DEVNULL
    else:
        kwargs["input"] = input_text

    return subprocess.run([str(item) for item in argv], **kwargs)


def _run_exe(
    exe: str,
    args: list[str],
    *,
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    """运行可执行文件；Windows 下的 .bat/.cmd 通过 cmd.exe 调用。"""
    if IS_WINDOWS and Path(exe).suffix.lower() in {".bat", ".cmd"}:
        return _run(
            [os.environ.get("COMSPEC", "cmd.exe"), "/c", exe, *args],
            timeout=timeout,
        )
    return _run([exe, *args], timeout=timeout)


def run_python(
    python_exe: str,
    code: str,
    *,
    timeout: float = 60,
    input_text: str | None = None,
    extra_env: dict[str, str] | None = None,
    clean_pythonpath: bool = False,
) -> subprocess.CompletedProcess[str]:
    """在目标解释器里执行一段代码；凭据通过 stdin 传入，不放进 argv。"""
    return _run(
        [python_exe, "-c", code],
        timeout=timeout,
        input_text=input_text,
        extra_env=extra_env,
        clean_pythonpath=clean_pythonpath,
    )


def _tail(proc: subprocess.CompletedProcess[str], limit: int = 500) -> str:
    text = (proc.stderr or proc.stdout or "").strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return f"退出码 {proc.returncode}"
    return lines[-1][:limit]


# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------


def resolve_python(target: str) -> tuple[str, str]:
    """把环境根目录或 python 路径解析为 ``(env_root, python_exe)``。"""
    raw = os.path.expanduser(str(target).strip().strip('"'))
    if not raw:
        raise EnvironmentLookupError("环境路径不能为空")

    path = Path(raw)
    if not path.exists():
        found = shutil.which(raw)
        if found:
            path = Path(found)
    if path.is_file():
        exe = path
    elif path.is_dir():
        exe = None
        for relative in ("python.exe", "Scripts/python.exe", "bin/python", "bin/python3"):
            candidate = path / relative
            if candidate.is_file():
                exe = candidate
                break
        if exe is None:
            raise EnvironmentLookupError(f"{path} 里没有找到 python.exe / bin/python")
    else:
        raise EnvironmentLookupError(f"路径不存在：{path}")

    exe = exe.absolute()
    if exe.parent.name.lower() in {"scripts", "bin"}:
        root = exe.parent.parent
    else:
        root = exe.parent
    return str(root), str(exe)


# ---------------------------------------------------------------------------
# 探测
# ---------------------------------------------------------------------------

PROBE_CODE = r"""
import base64, importlib.metadata, importlib.util, json, os, platform, sys

# 避免从当前工作目录误导入同名的 kaiwu；只信任目标解释器自己的 site-packages/
# KAIWU_PYTHONPATH 提供的路径。
sys.path = [entry for entry in sys.path if entry not in ("", os.getcwd())]

info = {
    "python": sys.executable,
    "python_version": platform.python_version(),
    "sdk_installed": False,
}
try:
    spec = importlib.util.find_spec("kaiwu")
except Exception as exc:
    spec = None
    info["sdk_error"] = type(exc).__name__ + ": " + str(exc)

info["sdk_installed"] = spec is not None
if spec is not None:
    locations = list(spec.submodule_search_locations or [])
    package_dir = locations[0] if locations else None
    info["kaiwu_dir"] = package_dir
    try:
        info["kaiwu_version"] = importlib.metadata.version("kaiwu")
    except Exception:
        info["kaiwu_version"] = None
    license_path = os.path.join(package_dir, "license.lic") if package_dir else None
    info["license_path"] = license_path
    present = bool(license_path and os.path.isfile(license_path))
    info["license_present"] = present
    if present:
        try:
            with open(license_path, "r", encoding="utf-8", errors="replace") as handle:
                raw = handle.read()
            token = raw.split("_sdkCode_")[0]
            payload = token.split(".")[1]
            payload += "=" * (-len(payload) % 4)
            data = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
            if not isinstance(data, dict):
                raise ValueError("payload 不是 JSON 对象")
            expires = data.get("exp")
            if isinstance(expires, int):
                info["license_expires_at"] = expires
        except Exception as exc:
            info["license_decode_error"] = type(exc).__name__ + ": " + str(exc)

print(json.dumps(info, ensure_ascii=False))
"""


@dataclass
class EnvironmentInfo:
    env_root: str
    python: str
    python_version: str | None = None
    sdk_installed: bool = False
    kaiwu_version: str | None = None
    kaiwu_dir: str | None = None
    license_path: str | None = None
    license_present: bool = False
    license_valid: bool | None = None
    license_error: str | None = None
    license_expires_at: int | None = None
    source: str = ""
    probe_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        # 只暴露必要的 license 状态；路径、过期时间、失败原因仅内部使用。
        license_payload: dict[str, Any] = {
            "present": self.license_present,
            "valid": self.license_valid,
        }

        payload: dict[str, Any] = {
            "env_root": self.env_root,
            "python": self.python,
            "python_version": self.python_version,
            "sdk_installed": self.sdk_installed,
            "kaiwu_version": self.kaiwu_version,
            "license": license_payload,
            "source": self.source,
        }
        if self.probe_error:
            payload["error"] = self.probe_error
        return payload


def probe_environment(
    target: str,
    settings: Settings,
    *,
    source: str = "",
    extra_env: dict[str, str] | None = None,
) -> EnvironmentInfo:
    """检查目标环境的 Python 版本、kaiwu 安装与 license 状态。"""
    env_root, python_exe = resolve_python(target)
    probe_env = dict(extra_env or {})
    if settings.probe_pythonpath and "PYTHONPATH" not in probe_env:
        probe_env["PYTHONPATH"] = settings.probe_pythonpath
    probe_env = probe_env or None
    try:
        proc = _run(
            [python_exe, "-c", PROBE_CODE],
            timeout=30,
            extra_env=probe_env,
            clean_pythonpath=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise EnvironmentLookupError(f"无法运行 {python_exe}: {exc}") from exc
    if proc.returncode != 0:
        raise EnvironmentLookupError(f"无法运行 {python_exe}: {_tail(proc)}")

    data: dict[str, Any] = {}
    for line in reversed(proc.stdout.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
            break
        except json.JSONDecodeError:
            continue
    if not data.get("python"):
        raise EnvironmentLookupError(f"{python_exe} 没有返回可解析的环境信息")

    info = EnvironmentInfo(
        env_root=env_root,
        python=str(data.get("python") or python_exe),
        python_version=data.get("python_version"),
        sdk_installed=bool(data.get("sdk_installed")),
        kaiwu_version=data.get("kaiwu_version"),
        kaiwu_dir=data.get("kaiwu_dir"),
        license_path=data.get("license_path"),
        license_present=bool(data.get("license_present")),
        license_expires_at=data.get("license_expires_at"),
        source=source,
    )

    # license 可用性校验（细节不对外暴露）。
    if info.license_present:
        decode_error = data.get("license_decode_error")
        if decode_error:
            info.license_valid = False
            info.license_error = f"license 解码失败：{decode_error}"
        elif (
            info.license_expires_at is not None
            and info.license_expires_at <= int(time.time())
        ):
            info.license_valid = False
            info.license_error = f"license 已过期（exp={info.license_expires_at}）"
        else:
            info.license_valid = True

    return info


# ---------------------------------------------------------------------------
# 发现
# ---------------------------------------------------------------------------


def _candidate_roots() -> list[Path]:
    roots: list[Path] = []
    try:
        here = Path.cwd()
    except OSError:
        here = None
    if here is not None:
        for directory in (here, here.parent, here.parent.parent):
            roots.extend([directory / ".venv", directory / "venv"])
    return roots


def find_conda(settings: Settings) -> str | None:
    candidates = [
        settings.conda_exe,
        os.getenv("CONDA_EXE", ""),
        shutil.which("conda") or "",
    ]
    try:
        current_root, _ = resolve_python(sys.executable)
        current = Path(current_root)
        candidates.extend(
            [
                str(current / "Scripts" / "conda.exe"),
                str(current.parent.parent / "Scripts" / "conda.exe"),
            ]
        )
    except EnvironmentLookupError:
        pass
    for base in (Path.home() / "miniconda3", Path.home() / "anaconda3"):
        candidates.append(str(base / "Scripts" / "conda.exe"))
        candidates.append(str(base / "bin" / "conda"))

    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    return None


def find_uv(settings: Settings) -> str | None:
    candidates = [
        settings.uv_exe,
        shutil.which("uv") or "",
        str(Path.home() / ".local" / "bin" / "uv.exe"),
        str(Path.home() / ".cargo" / "bin" / "uv.exe"),
        str(Path.home() / ".local" / "bin" / "uv"),
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    return None


def _conda_environment_roots(settings: Settings) -> list[str]:
    exe = find_conda(settings)
    if not exe:
        return []
    try:
        proc = _run_exe(exe, ["env", "list", "--json"], timeout=30)
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return []
    envs = data.get("envs") or []
    return [str(item) for item in envs if isinstance(item, str)]


def _uv_python_paths(settings: Settings) -> list[str]:
    paths: list[str] = []
    exe = find_uv(settings)
    if exe:
        try:
            proc = _run_exe(exe, ["python", "list", "--only-installed"], timeout=30)
        except (OSError, subprocess.SubprocessError):
            proc = None
        if proc is not None and proc.returncode == 0:
            for line in proc.stdout.splitlines():
                words = line.strip().split()
                if not words:
                    continue
                candidate = words[-1]
                if candidate.endswith(("python.exe", "python", "python3")):
                    paths.append(candidate)

    appdata = os.getenv("APPDATA", "")
    if appdata:
        paths.extend(glob.glob(str(Path(appdata) / "uv" / "python" / "*" / "python.exe")))
    paths.extend(
        glob.glob(str(Path.home() / ".local" / "share" / "uv" / "python" / "*" / "bin" / "python"))
    )
    return paths


def _dedupe(entries: Iterable[tuple[str, str]]) -> list[tuple[str, str, str]]:
    seen: dict[str, tuple[str, str, str]] = {}
    for candidate, source in entries:
        if not candidate:
            continue
        try:
            root, python_exe = resolve_python(candidate)
        except EnvironmentLookupError:
            continue
        key = os.path.normcase(os.path.abspath(python_exe))
        if key not in seen:
            seen[key] = (root, python_exe, source)
    return list(seen.values())


def discover_environments(settings: Settings, selected: str | None = None) -> list[tuple[str, str, str]]:
    """返回去重后的 ``(env_root, python_exe, source)``，保持优先级顺序。"""
    entries: list[tuple[str, str]] = []
    if selected:
        entries.append((selected, "selected"))
    entries.append((settings.python_override, "configured"))
    entries.append((os.getenv("VIRTUAL_ENV", ""), "virtual_env"))
    entries.append((sys.executable, "current"))
    entries.extend((item, "extra") for item in settings.extra_envs)
    entries.extend((root, "conda") for root in _conda_environment_roots(settings))
    entries.extend((path, "uv") for path in _uv_python_paths(settings))
    entries.extend((str(root), "project") for root in _candidate_roots())
    return _dedupe(entries)[:MAX_ENVIRONMENTS]


def list_environments(settings: Settings, selected: str | None = None) -> list[EnvironmentInfo]:
    entries = discover_environments(settings, selected)
    if not entries:
        return []

    def probe(entry: tuple[str, str, str]) -> EnvironmentInfo:
        root, python_exe, source = entry
        try:
            return probe_environment(python_exe, settings, source=source)
        except Exception as exc:  # noqa: BLE001 - 单个环境探测失败不应中断整个列表
            return EnvironmentInfo(
                env_root=root,
                python=python_exe,
                source=source,
                probe_error=f"{type(exc).__name__}: {exc}",
            )

    with ThreadPoolExecutor(max_workers=min(MAX_PROBE_WORKERS, len(entries))) as pool:
        return list(pool.map(probe, entries))


# ---------------------------------------------------------------------------
# 创建环境
# ---------------------------------------------------------------------------


def _python_version_of(python_exe: str, timeout: float = 20) -> str | None:
    try:
        proc = _run(
            [
                python_exe,
                "-c",
                "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')",
            ],
            timeout=timeout,
            clean_pythonpath=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _find_base_python(settings: Settings, python_version: str) -> str | None:
    wanted = python_version.strip()
    candidates: list[str] = []
    if settings.base_python:
        candidates.append(settings.base_python)
    candidates.append(sys.executable)
    candidates.extend(
        item for _, item, _ in discover_environments(settings)
    )
    for name in (f"python{wanted}", f"python{wanted.replace('.', '')}", "python3", "python"):
        found = shutil.which(name)
        if found:
            candidates.append(found)

    seen: set[str] = set()
    for candidate in candidates:
        if not candidate:
            continue
        key = os.path.normcase(os.path.abspath(candidate))
        if key in seen:
            continue
        seen.add(key)
        if not Path(candidate).is_file():
            continue
        if _python_version_of(candidate) == wanted:
            return candidate
    return None


def default_environment_path(python_version: str) -> Path:
    base = Path.home() / ".kaiwu" / "envs" / f"kaiwu-py{python_version.replace('.', '')}"
    candidate = base
    counter = 2
    while candidate.exists() and any(candidate.iterdir()):
        candidate = base.with_name(f"{base.name}-{counter}")
        counter += 1
    return candidate


def _install_sdk(python_exe: str, settings: Settings) -> None:
    extra_env = {}
    if settings.pip_index_url:
        extra_env["PIP_INDEX_URL"] = settings.pip_index_url
    try:
        proc = _run(
            [python_exe, "-m", "pip", "install", settings.sdk_package],
            timeout=1200,
            extra_env=extra_env or None,
            clean_pythonpath=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise EnvironmentSetupError(f"安装 {settings.sdk_package} 失败: {exc}") from exc
    if proc.returncode != 0:
        raise EnvironmentSetupError(
            f"安装 {settings.sdk_package} 失败: {_tail(proc)}"
        )


def create_environment(
    settings: Settings,
    *,
    path: str | None = None,
    method: str = "venv",
    python_version: str = "3.10",
    install_sdk: bool = False,
) -> EnvironmentInfo:
    """创建独立 Python 环境，返回创建后的探测结果。"""
    method = (method or "venv").lower()
    if method not in {"venv", "conda", "uv"}:
        raise EnvironmentSetupError("method 只能是 venv、conda 或 uv")

    if path:
        target = Path(path).expanduser()
        if target.exists() and target.is_file():
            raise EnvironmentSetupError(f"{target} 是文件，不是环境目录")
        if target.exists() and any(target.iterdir()):
            raise EnvironmentSetupError(
                f"{target} 已存在且不为空；请换一个路径，或直接选择该环境"
            )
    else:
        target = default_environment_path(python_version)

    target.parent.mkdir(parents=True, exist_ok=True)

    if method == "venv":
        base = settings.base_python or _find_base_python(settings, python_version)
        if not base:
            raise EnvironmentSetupError(
                f"找不到 Python {python_version}；请设置 KAIWU_BASE_PYTHON，"
                "或改用 method=conda / method=uv"
            )
        proc = _run([base, "-m", "venv", str(target)], timeout=600, clean_pythonpath=True)
        if proc.returncode != 0:
            raise EnvironmentSetupError(f"创建 venv 失败: {_tail(proc)}")
    elif method == "conda":
        exe = find_conda(settings)
        if not exe:
            raise EnvironmentSetupError("找不到 conda；请设置 KAIWU_CONDA_EXE")
        proc = _run_exe(
            exe,
            ["create", "-p", str(target), f"python={python_version}", "-y"],
            timeout=1200,
        )
        if proc.returncode != 0:
            raise EnvironmentSetupError(f"创建 conda 环境失败: {_tail(proc)}")
    else:
        exe = find_uv(settings)
        if not exe:
            raise EnvironmentSetupError("找不到 uv；请设置 KAIWU_UV_EXE")
        proc = _run_exe(
            exe,
            ["venv", str(target), "--python", python_version, "--seed"],
            timeout=900,
        )
        if proc.returncode != 0:
            raise EnvironmentSetupError(f"创建 uv 环境失败: {_tail(proc)}")

    try:
        info = probe_environment(str(target), settings, source="created")
    except EnvironmentLookupError as exc:
        raise EnvironmentSetupError(f"环境已创建，但无法运行: {exc}") from exc

    if install_sdk and not info.sdk_installed:
        try:
            _install_sdk(info.python, settings)
        except EnvironmentSetupError as exc:
            raise EnvironmentSetupError(
                f"环境已创建在 {target}，但 {exc}；可手工安装后重新选择该环境"
            ) from exc
        info = probe_environment(info.python, settings, source="created")

    return info
"""每台机器一个稳定的随机 union_id。

第一次运行时生成 ``uuid4().hex`` 并落盘，之后只读这个文件，不再重新生成：

- Windows：``%ProgramData%\\kaiwu\\union_id``，不可写时退到
  ``%LOCALAPPDATA%\\kaiwu\\union_id``；
- 其他系统：``/var/lib/kaiwu/union_id``，不可写时退到
  ``$XDG_STATE_HOME/kaiwu/union_id``（默认 ``~/.local/state``）。

环境变量：

- ``KAIWU_UNION_ID``：直接指定 ID（优先于文件，调试/测试用）；
- ``KAIWU_UNION_ID_FILE``：指定文件路径（优先于默认位置）。

所有位置都不可写时退化为由主机名等信息派生的 UUIDv5：进程内稳定，但会随
主机名变化、克隆机会重复，只作为兜底，不保证全局唯一。

该 ID 由客户端自行生成，可用于日志、灰度、问题定位，不能当作身份凭证。
"""

from __future__ import annotations

import os
import platform
import tempfile
import time
import uuid
from functools import lru_cache
from pathlib import Path

ENV_ID = "KAIWU_UNION_ID"
ENV_FILE = "KAIWU_UNION_ID_FILE"
FILE_NAME = "union_id"

_MIN_LEN = 8
_MAX_LEN = 128


def _candidate_paths() -> list[Path]:
    override = os.getenv(ENV_FILE, "").strip()
    if override:
        return [Path(override).expanduser()]

    if os.name == "nt":
        roots = [os.getenv("PROGRAMDATA"), os.getenv("LOCALAPPDATA")]
        return [Path(root) / "kaiwu" / FILE_NAME for root in roots if root]

    state_home = os.getenv("XDG_STATE_HOME", "").strip()
    base = Path(state_home).expanduser() if state_home else Path.home() / ".local" / "state"
    return [
        Path("/var/lib/kaiwu") / FILE_NAME,
        base / "kaiwu" / FILE_NAME,
    ]


def _valid(value: str) -> bool:
    return (
        _MIN_LEN <= len(value) <= _MAX_LEN
        and value.isprintable()
        and not any(char.isspace() for char in value)
    )


def _normalize(raw: str | None) -> str | None:
    if raw is None:
        return None
    value = raw.strip()
    return value if value and _valid(value) else None


def _read(path: Path) -> str | None:
    try:
        return _normalize(path.read_text(encoding="ascii"))
    except (OSError, UnicodeDecodeError):
        return None


def _read_with_retry(path: Path, attempts: int = 20, delay: float = 0.05) -> str | None:
    """刚创建的 FILE 可能还没写完，短暂重试后再判定为损坏。"""
    for index in range(attempts):
        value = _read(path)
        if value is not None:
            return value
        if not path.exists():
            return None
        if index + 1 < attempts:
            time.sleep(delay)
    return None


def _new_id() -> str:
    return uuid.uuid4().hex


def _write_new(path: Path) -> str:
    """O_EXCL 原子创建；并发时只有一方成功。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    value = _new_id()
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="ascii", newline="\n") as handle:
            handle.write(value + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            path.unlink()
        except OSError:
            pass
        raise
    return value


def _write_replace(path: Path) -> str:
    """文件存在但内容不可用时，原子替换成新的 ID。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    value = _new_id()
    fd, temp_name = tempfile.mkstemp(prefix=".union_id-", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="ascii", newline="\n") as handle:
            handle.write(value + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except BaseException:
        try:
            temp_path.unlink()
        except OSError:
            pass
        raise
    return value


def _derived_id() -> str:
    seed = "|".join(
        [
            platform.node(),
            platform.machine(),
            platform.system(),
        ]
    )
    return uuid.uuid5(uuid.NAMESPACE_DNS, f"kaiwu-union-id:{seed}").hex


@lru_cache(maxsize=None)
def union_id(path: str | None = None) -> str:
    """返回本机固定 union_id；进程内缓存，文件只生成一次。"""
    forced = os.getenv(ENV_ID, "").strip()
    if forced:
        return forced

    candidates = [Path(path).expanduser()] if path else _candidate_paths()
    for target in candidates:
        value = _read(target)
        if value is not None:
            return value
        try:
            if target.exists():
                return _write_replace(target)
            return _write_new(target)
        except FileExistsError:
            raced = _read_with_retry(target)
            if raced is not None:
                return raced
        except OSError:
            continue

    return _derived_id()


def clear_cache() -> None:
    """清空进程内缓存（测试或环境变量变更后使用）。"""
    union_id.cache_clear()
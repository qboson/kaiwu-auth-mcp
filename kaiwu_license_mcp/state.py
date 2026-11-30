"""记住用户选择的 Python 环境。

状态文件默认 ``~/.kaiwu/license-mcp.json``，可用 ``KAIWU_MCP_STATE`` 覆盖。
写入失败不影响本次授权，只在返回值里提示。
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

from .config import Settings


def load_selected(settings: Settings) -> str | None:
    try:
        data = json.loads(Path(settings.state_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("selected_environment")
    return value.strip() if isinstance(value, str) and value.strip() else None


def save_selected(settings: Settings, env_root: str, python_exe: str) -> None:
    path = Path(settings.state_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "selected_environment": env_root,
        "python": python_exe,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    handle = tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=path.parent,
        prefix=".license-mcp-",
        suffix=".json",
        delete=False,
    )
    temp_path = Path(handle.name)
    try:
        with handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except BaseException:
        try:
            temp_path.unlink()
        except OSError:
            pass
        raise
"""从任意工作目录启动 MCP 服务，无需先 pip install。

MCP 客户端配置：
    "command": "<python.exe>",
    "args": ["<项目根目录>/run_server.py"]
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from kaiwu_license_mcp.server import main  # noqa: E402

if __name__ == "__main__":
    main()
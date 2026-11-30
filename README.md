# kaiwu-license-mcp

Kaiwu SDK 的 **license 授权 MCP 服务**。它只处理授权，不执行求解：

- 检查指定 Python 环境里的 Kaiwu SDK 与 license 状态；
- 没有选择环境时，列出候选环境，支持选择已有环境或新建环境；
- 通过浏览器完成登录授权，并把 license 写入目标环境；
- 授权完成后返回目标环境的解释器，供后续求解使用。

## 功能

- **环境管理**：列出本机 Python 环境并检查 Kaiwu SDK / license 状态；支持新建 venv、conda、uv 环境。
- **授权检查**：运行 Kaiwu SDK 求解前检查 license 是否可用。
- **浏览器授权**：打开登录页，用户完成登录后自动写入 license。
- **通用 MCP 客户端**：不要求客户端实现授权协议或回调，任何支持 MCP 的客户端都可以使用。

## 环境要求

- Python 3.10+（Kaiwu Enterprise 需要 Python 3.10）
- 一个支持 MCP 的客户端
- 目标 Python 环境需要安装 Kaiwu SDK（也可以用工具新建并安装）
- 一个可用的 Kaiwu 平台账号；首次授权需要浏览器

## 安装

在项目根目录执行：

```powershell
<python> -m pip install -e .
```

MCP 客户端配置：

```json
{
  "mcpServers": {
    "kaiwu": {
      "command": "<python>",
      "args": ["-m", "kaiwu_license_mcp.server"]
    }
  }
}
```

不安装也可以直接用项目根目录的启动脚本：

```json
"args": ["<项目根目录>/run_server.py"]
```

配置键 `kaiwu` 决定工具名前缀：客户端里就是 `mcp__kaiwu__auth_status`、`mcp__kaiwu__authenticate`。

## 提供的工具

| 工具 | 参数 | 作用 |
|---|---|---|
| `auth_status` | `environment?`, `wait_seconds?` | 检查 license；有待完成登录时最多等待 `wait_seconds` 秒（上限 120） |
| `authenticate` | `environment?` | 发起浏览器登录，立即返回登录地址 |
| `list_python_environments` | — | 列出候选环境及 SDK / license 状态 |
| `select_python_environment` | `path` | 选择已有环境并保存 |
| `create_python_environment` | `path?`, `method`, `python_version`, `install_sdk` | 新建 venv / conda / uv 环境并选择 |

`environment` 参数接受环境根目录或 python 可执行文件，可临时覆盖已保存的选择。

## 使用流程

在运行需要 license 的 Kaiwu SDK 求解前：

1. 调用 `auth_status` 检查 license。
2. 如果还没有选择 Python 环境，把候选环境展示给用户，让用户选择或新建，然后调用 `select_python_environment` 或 `create_python_environment`。
3. 如果 license 不可用，调用 `authenticate`，把返回的登录地址给用户。
4. 用户完成登录后，立即调用 `auth_status(wait_seconds=60)` 等待结果；不要要求用户手动确认，也不要重复调用 `authenticate`。
5. 确认 license 可用后，使用返回的 `environment.python` 运行 SDK 求解代码。
6. 如果目标环境没有 Kaiwu SDK，先安装 SDK，不要反复授权。

所有返回都带 `environment`，其中 `environment.python` 应与运行求解的解释器一致。

## 授权方式

调用 `authenticate` 后打开登录页；用户完成登录后，服务会自动把 license 写入目标环境。

## 安全说明

- 本地回调只监听回环地址；
- 授权请求带一次性校验，临时授权码短时效、单次使用；
- 不记录授权码、`sdk_code` 和 license 原文；
- license 写入失败时恢复原文件。

## 说明

- 服务只处理 license 授权，不执行求解。
- 运行需要 license 的求解前先调用 `auth_status`；不要手写 license 文件绕过授权。
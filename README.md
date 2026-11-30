# Cat — Remote Software Engineering Workspace MCP Server

**Cat** 是一个远程软件工程工作空间 MCP 服务器。它授权 AI 编码助手通过
Model Context Protocol (MCP) 对远程服务器上的工程进行确定性的读写访问。

Cat 不运行 AI 模型，不替代 IDE 或版本控制工具，也不执行任意 shell 命令。
它是一个专注于实际 AI 辅助软件工程工作流的文件系统服务。

> ⚠️ **Alpha 阶段**：核心功能已就绪，公共 API 可能在正式版前调整。

---

## 功能特性

| 类别 | 功能 |
|------|------|
| 📂 **目录浏览** | 分层列表、稳定分页、Glob 过滤、敏感文件跳过 |
| 📄 **文件读取** | 分段文本/二进制读取、行范围、字节范围 |
| ✏️ **文件编辑** | 精确文本匹配替换、行范围替换、统一差异补丁 |
| 📝 **文件写入** | 创建新文件、替换已有文件、原子写入与崩溃恢复 |
| 📋 **目录操作** | 安全创建子目录（含递归模式） |
| 🔄 **移动/复制** | 文件和目录安全移动/重命名、文件复制（不覆盖） |
| 🗑️ **软删除** | 移入 `.cat_trash` 回收区，支持恢复 |
| 🔒 **安全访问** | OAuth2/JWT 认证、4 级 ACL（主体→工程→路径→动作） |
| 🚫 **敏感保护** | 可配置敏感文件/路径拒绝列表 |
| 🔐 **路径安全** | fd-relative 解析、符号链接验证、路径遍历防护 |
| 🔎 **全文搜索** | 集成 ripgrep（可选）、有界搜索、敏感过滤 |
| 🔍 **Git 只读** | 仓库状态查询（porcelain v2）和差异对比 |
| 📜 **变更历史** | 操作记录查询、文件版本差异对比 |
| 📤 **分块传输** | 超大文件分块上传（哈希校验、原子提交）和下载 |
| 📋 **工程概览** | 构建文件发现、语言/技术栈自动识别 |
| 📊 **审计日志** | 完整操作审计、失败/拒绝事件记录 |
| 🔄 **幂等操作** | 请求 ID 幂等、断线重连安全恢复 |
| 🚦 **配额控制** | 并发限制、响应大小限制、超时控制 |

---

## 快速开始

### 前提条件

- Python 3.12+
- Git（可选，用于 Git 工具）

### 安装

```bash
# 克隆仓库
git clone https://github.com/username/cat.git
cd cat

# 方式一：使用 pip
pip install -e .

# 方式二：使用 uv（推荐）
uv sync

# 验证安装
cat-mcp --help
```

### 原生安装（Linux/macOS）

提供安装、升级、回滚和卸载脚本：

```bash
# 安装到 /opt/cat-mcp
sudo ./install

# 或指定安装路径
./install --prefix=$HOME/.local/opt/cat-mcp

# 升级
./upgrade

# 回滚
./rollback --backup /opt/cat-mcp/backups/pre-YYYYMMDDHHMMSS

# 卸载（保留工程数据）
./uninstall

# 完全清除
./uninstall --purge
```

各脚本用法见 `./install --help`。

### Docker 部署

```bash
# 1. 准备配置（容器内 [server].listen 须为 "0.0.0.0:8765"，root 写容器内路径）
cp config.example.toml config.toml

# 2. 在 docker-compose.yml 中取消注释并调整工程目录挂载；修改 Caddyfile 域名

# 3. 构建并启动
docker compose up -d

# 查看日志 / 停止
docker compose logs -f
docker compose down
```

后端不发布宿主机端口，仅在 `internal` 网络内由 Caddy 通过 `cat-mcp:8765` 访问。

---

## 配置

Cat 使用 TOML 配置文件，示例见 [`config.example.toml`](config.example.toml)
（复制为 `config.toml` 后修改；也可用 `cat-mcp --config 路径` 指定）。
代码不读取 `CAT_*` 环境变量，所有设置均来自该文件：

```toml
[server]
listen = "127.0.0.1:8765"          # 监听地址；容器内须改为 "0.0.0.0:8765"
public_url = "https://cat.example.com/mcp"

[auth]
issuer = "https://identity.example.com"
audience = "cat"
require_auth = true                # 公网部署必须为 true

[[projects]]
id = "demo-app"
root = "/srv/cat/projects/demo-app"
access = ["read", "write"]

[[projects]]
id = "demo-lib"
root = "/srv/cat/projects/demo-lib"
access = ["read"]

[limits]
directory_depth = 8
page_entries = 200
max_tool_response_bytes = 65536
max_inline_write_bytes = 262144
max_search_seconds = 10
max_search_results = 100
workspace_idle_seconds = 7200
max_concurrent_per_subject = 4
backup_retention_days = 7

[security]
allow_shell = false
follow_symlinks = false
allow_recursive_delete = false
deny_sensitive_files = true
```

认证采用 OAuth2/JWT Bearer 令牌（由 `[auth].issuer` 签发方校验）；
访问范围由每个 `[[projects]]` 的 `access` 与 ACL 决定。
完整配置项说明详见 `config.example.toml`。

### 授权语义

- `[[projects]]` 的 `access`（如 `["read", "write"]`）对**所有已认证主体**生效，动作之间用列表给出；
  未列出的动作（如 `delete`）一律拒绝。需要按主体/目录细分时，另行为主体创建 grant。
- 授权路径前缀（grant 的 `allowed_prefixes`，逗号分隔）：`"/"` 或空 = 整个工程；
  `"."` = **仅工程根本身**（不含任何子路径）；`"src"` = `src` 目录及其子路径（按路径段匹配，不匹配 `src-evil`）。
  `"//"`、`"/."`、`"./"` 这类折叠后等同根的退化写法，以及含 `..` 的前缀，创建 grant 时直接拒绝。
- `audit` 动作：拥有该工程任一含 `audit` 的授权即可调用 `cat_query_audit`；
  返回的审计行按调用者可见路径过滤（无 `read` 权的路径行不返回）。
- 整个 `.git` 目录（含 `.git` 本身）对文件类工具（读/写/删/列/搜索）一律拒绝；
  `cat_git_*` 只读工具走独立内部路径，不受影响。

---

## MCP 工具清单

以下为 `server.py` 及各模块实际注册的 `cat_*` 工具（共 31 个）。

### 只读工具

| 工具名 | 描述 |
|--------|------|
| `cat_get_capabilities` | 服务器协议版本、已注册工具与限额 |
| `cat_list_projects` | 当前主体可见的工程列表 |
| `cat_get_operation` | 按请求 ID 查询变更操作状态/结果 |
| `cat_get_workspace` | 查询工作空间状态（cwd、版本、过期时间） |
| `cat_list_directory` | 分层目录浏览与稳定分页 |
| `cat_stat` | 文件/目录元数据（大小、版本、编码、MIME） |
| `cat_read_file` | 文件分段读取（偏移/行范围） |
| `cat_read_chunk` | 大文件分块下载 |
| `cat_find_files` | 按名称/模式查找文件 |
| `cat_search_text` | 有界全文搜索 |
| `cat_project_info` | 工程概要与构建清单发现 |
| `cat_git_status` | Git 仓库状态（只读，porcelain v2） |
| `cat_git_diff` | Git 差异对比（白名单 target） |
| `cat_list_changes` | 变更历史查询 |
| `cat_diff_file` | 文件版本差异对比 |
| `cat_query_audit` | 审计日志查询 |

### 写入工具

| 工具名 | 描述 |
|--------|------|
| `cat_write_file` | 创建/替换文件 |
| `cat_edit_file` | 精确局部编辑 |
| `cat_apply_patch` | 单文件统一差异补丁 |
| `cat_create_directory` | 创建子目录 |
| `cat_move_path` | 文件/目录移动与重命名 |
| `cat_copy_file` | 文件复制（不覆盖） |
| `cat_trash_path` | 软删除（移入回收区） |
| `cat_restore_file` | 从历史版本/回收区恢复单个文件 |
| `cat_begin_upload` | 开始分块上传 |
| `cat_upload_chunk` | 上传数据块 |
| `cat_finish_upload` | 完成上传并原子提交 |
| `cat_abort_upload` | 中止上传 |

### 工作空间管理工具

| 工具名 | 描述 |
|--------|------|
| `cat_open_workspace` | 在指定工程上打开工作空间 |
| `cat_set_cwd` | 切换工作目录 |
| `cat_close_workspace` | 关闭工作空间 |

---

## 客户端接入

Cat 使用 MCP Streamable HTTP 传输。客户端需配置：服务地址（`public_url`，如
`https://cat.example.com/mcp`）与 `Authorization: Bearer <令牌>` 请求头。例如：

```bash
claude mcp add --transport http cat https://cat.example.com/mcp \
  --header "Authorization: Bearer <令牌>"
```

典型调用顺序：`cat_list_projects` → `cat_open_workspace`（得到 `workspace_id`）→
读写类工具 → `cat_close_workspace`。仅当 `require_auth = false` 且请求来自回环地址时
才免令牌（仅限本地开发）。无需鉴权的 `GET /health` 仅返回 `ok`，用于存活探测。

## 错误码

工具失败时返回统一结构，`code` 为下列机器可读字符串（定义见 `src/cat_mcp/errors.py`）：

| 类别 | 错误码 |
|------|--------|
| 认证授权 | `UNAUTHORIZED` `FORBIDDEN` `TOKEN_EXPIRED` `INVALID_TOKEN` |
| 工程/工作空间 | `PROJECT_NOT_FOUND` `WORKSPACE_NOT_FOUND` `WORKSPACE_EXPIRED` `CWD_CONFLICT` |
| 文件与路径 | `FILE_NOT_FOUND` `FILE_ALREADY_EXISTS` `FILE_TOO_LARGE` `RESPONSE_TOO_LARGE` `PATH_OUT_OF_BOUNDS` `VERSION_CONFLICT` `INVALID_PATH` `UNSAFE_PATH` `IS_DIRECTORY` `NOT_DIRECTORY` |
| 参数 | `INVALID_ARGUMENT` `MISSING_ARGUMENT` `UNSUPPORTED_ENCODING` |
| 操作 | `OPERATION_FAILED` `OPERATION_TIMEOUT` `CONCURRENT_MODIFICATION` `REQUEST_ID_CONFLICT` `SEARCH_TIMEOUT` `LIMIT_EXCEEDED` `CURSOR_EXPIRED` |
| 上传 | `UPLOAD_NOT_FOUND` `UPLOAD_EXPIRED` `UPLOAD_INVALID_STATE` `CHUNK_HASH_MISMATCH` |
| 服务端 | `INTERNAL_ERROR` `NOT_IMPLEMENTED` `SERVICE_UNAVAILABLE` |

遇到 `VERSION_CONFLICT` 应重新读取文件取得最新版本后再写；`CWD_CONFLICT` 同理需刷新工作空间状态。

## 共享工作树风险

Cat 的工作空间只是「每个会话独立的相对工作目录」，**不是**工程的隔离副本：所有写入都直接落在
工程目录上，与人工编辑、IDE、其他 Git 操作及其他 AI 会话共享同一份文件。Cat 提供版本条件写入
（`VERSION_CONFLICT`）、写入锁与原子提交来避免单文件的覆盖冲突，但**不提供跨文件事务**，
也不会阻止外部进程同时修改。建议：让 AI 在专用分支或独立的 Git worktree 上工作；
不希望被改动的工程在配置中只给 `access = ["read"]`，并以只读方式挂载；重要工程保留外部备份。

---

## 安全特性

### 多层安全模型

```
客户端认证 (JWT/OAuth2)
  → 工程授权 (ACL)
    → 工作空间隔离
      → 路径解析 (fd-relative, 符号链接校验)
        → 敏感文件过滤 (全局拒绝列表)
          → 写入锁 (版本条件、并发控制)
            → 原子写入 (崩溃安全、回滚)
              → 操作审计 (全量记录)
```

### 安全约束

- **路径遍历防护**：所有路径通过 `SecurePathResolver` 解析，禁止逃逸项目根
- **敏感文件保护**：`.env`、`*.key`、`*.pem`、`.git` 内部等自动拒绝
- **命令执行保护**：Git 命令使用固定 argv 白名单，禁用外部 diff/pager
- **写入原子性**：所有写入操作使用 AtomicWriter 模式，崩溃后安全恢复
- **操作幂等性**：同一 `request_id` 重复请求安全处理，不会重复写入

---

## 架构

```
┌──────────────────────┐
│   AI 编码客户端       │  MCP 协议 (Streamable HTTP)
└─────────┬────────────┘
          │
┌─────────▼────────────┐
│   Caddy 反向代理      │  TLS 终止, 安全头（不做鉴权）
└─────────┬────────────┘
          │
┌─────────▼────────────┐
│   Cat MCP Server      │  Starlette + MCPServer
│                        │
│  ┌──────────────────┐ │
│  │  ACL 授权         │ │  主体→工程→路径→动作
│  ├──────────────────┤ │
│  │  安全路径解析     │ │  fd-relative, O_NOFOLLOW
│  ├──────────────────┤ │
│  │  写入协调         │ │  锁→原子→幂等→审计
│  ├──────────────────┤ │
│  │  文件系统操作     │ │  读/写/编/移/删/搜索
│  ├──────────────────┤ │
│  │  Git 只读         │ │  status/diff（安全隔离）
│  ├──────────────────┤ │
│  │  持久化状态       │ │  SQLite (WAL 模式)
│  └──────────────────┘ │
└────────────────────────┘
```

---

## 开发

### 设置开发环境

```bash
# 安装开发依赖
pip install -e ".[dev]"

# 安装 pre-commit（可选）
pip install pre-commit
```

### 检查代码质量

```bash
# 语法检查
ruff check src/

# 类型检查
mypy src/

# 运行测试
pytest

# 性能基准测试
./benchmark --quick
```

### 代码结构

```
src/
├── cat_mcp/
│   ├── __init__.py          # 包元数据
│   ├── __main__.py          # CLI 入口
│   ├── config.py            # 配置加载
│   ├── errors.py            # 统一错误码
│   ├── server.py            # MCP 服务器（应用工厂）
│   ├── state.py             # SQLite 持久化
│   ├── acl.py               # 访问控制
│   ├── auth.py              # 认证
│   ├── workspace.py         # 工作空间管理
│   ├── projects.py          # 工程注册
│   └── fs/
│       ├── atomic.py        # 原子写入
│       ├── audit.py         # 审计日志
│       ├── chunked_io.py    # 分块上传/下载
│       ├── copier.py        # 文件复制
│       ├── directory.py     # 目录浏览
│       ├── directory_ops.py # 目录创建
│       ├── editor.py        # 文件编辑
│       ├── finder.py        # 文件搜索
│       ├── git_tools.py     # Git 只读工具
│       ├── history.py       # 变更历史
│       ├── idempotency.py   # 幂等检查
│       ├── lock.py          # 写入锁
│       ├── mover.py         # 移动/重命名
│       ├── patcher.py       # 差异补丁
│       ├── paths.py         # 安全路径解析
│       ├── project_scanner.py # 工程扫描
│       ├── quota.py         # 配额管理
│       ├── reader.py        # 文件读取
│       ├── searcher.py      # 全文搜索
│       ├── sensitive.py     # 敏感文件过滤
│       ├── trash.py         # 软删除
│       └── writer.py        # 文件写入
├── Dockerfile
├── docker-compose.yml
├── Caddyfile
├── install                  # 安装脚本
├── upgrade                  # 升级脚本
├── rollback                 # 回滚脚本
├── uninstall                # 卸载脚本
├── benchmark                # 性能基准
├── cat-mcp.service          # systemd 服务
└── pyproject.toml
```

---

## 许可

本项目采用 MIT 许可证 — 详见 [LICENSE](LICENSE) 文件。

### 第三方许可

依赖与参考项目的许可证信息见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)，
版本变更见 [`CHANGELOG.md`](CHANGELOG.md)。

---

> 注意：本文及 `pyproject.toml`、`cat-mcp.service` 中的 `https://github.com/username/cat`
> 为占位地址，**正式发布前请替换为真实仓库地址**。

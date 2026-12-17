# IMA Copilot MCP 服务器

现役线：fix/ima-sse-parser-20260805（部署/日常工作在此线；main 为受保护集成线，只经 PR+CI 合入）。

基于 FastMCP v2 框架的腾讯 IMA Copilot MCP (Model Context Protocol) 服务器，**使用环境变量配置**，简化项目结构，专注于 MCP 协议实现。

## ✨ 主要特性

- 🚀 **极简配置**: 仅需两个必需参数即可启动，开箱即用
- 🤖 **MCP 协议支持**: 完整实现 Model Context Protocol 规范 (基于 FastMCP 2.14.1)
- 🔧 **环境变量配置**: 通过 `.env` 文件管理所有配置
- 📡 **HTTP 传输**: 支持 HTTP 传输协议，便于 MCP Inspector 连接
- 🛠️ **增强型 MCP 工具**: 提供腾讯 IMA 知识库问答功能，返回结果包含回答文本和结构化参考资料
- 🔄 **Token 自动刷新**: 智能管理认证 token，自动刷新保持会话有效
- 💪 **Tenacity-powered Retries**: 集成 tenacity 库，优化重试机制，支持指数退避和针对性错误重试
- 🧯 **Code=3 自愈**: 对高并发瞬时 `Code=3` 错误执行退避重试并自动恢复
- 🚦 **并发限流**: 默认串行问答（并发=1），降低请求突发导致的系统错误
- 📝 **Loguru-enhanced Logging**: 采用 Loguru 提升日志体验，提供更清晰、结构化的日志输出
- ⏱️ **超时保护**: 单次问答共用一个总预算，默认 300 秒，MCP 调用方可按请求缩短
- 🎯 **一键启动**: 简化的启动流程，自动环境检查和配置验证
- 🐳 **Docker 支持**: 提供官方 Docker 镜像，开箱即用

## 🚀 最新进展 (2025-12-21)

- ✅ **服务器成功运行**: 已验证基于 FastMCP 2.14.1 的 HTTP 传输模式正常工作。
- ✅ **修复启动报错**: 解决了 `AttributeError: 'FastMCP' object has no attribute 'on_shutdown'` 问题（不注册该钩子；已移除停用的旧实现注释）。
- ✅ **全流程验证**: 验证了从 Token 刷新、会话初始化到 SSE 流式响应解析的完整链路，支持长回复（35秒+响应已验证）。

## 快速开始

### 方式一：使用 Docker（本仓库源码构建）

Docker Run 和 Compose 均以 `127.0.0.1:8081:8081` 发布宿主端口，仅允许本机访问；容器内保持监听 `0.0.0.0:8081`，供端口转发使用。当前 MCP 端点没有调用方认证，需要跨主机使用时须另行设计认证与访问边界，不要直接改回全接口发布。

Docker 从仓库根目录构建。构建阶段先复制 `pyproject.toml`、打包元数据引用的 `README.md`、声明的四个 Python 模块和 `src/` 包，再用 `pip install --user .` 安装项目及其运行依赖。这些文件均包含在 `.dockerignore` 筛选后的构建上下文中。

#### 1. 使用 Docker Run

```bash
# 在本仓库根目录构建，确保镜像中的 writer 与这里的路径配置一致
docker build -t ima-copilot-mcp:local .

# 运行容器（需要替换以下三个必需的环境变量）
docker run -d \
  --name ima-copilot-mcp \
  -p 127.0.0.1:8081:8081 \
  -e IMA_X_IMA_COOKIE="your_x_ima_cookie_here" \
  -e IMA_X_IMA_BKN="your_x_ima_bkn_here" \
  -e IMA_KNOWLEDGE_BASE_ID="your_knowledge_base_id" \
  -e IMA_RUNTIME_DIR=/app/runtime \
  -v "$HOME/.claude/ima/container-runtime:/app/runtime" \
  --restart unless-stopped \
  ima-copilot-mcp:local

# 查看日志
docker logs -f ima-copilot-mcp
```

#### 2. 使用 Docker Compose（更便捷）

在 `docker-compose.yml` 所在目录创建 `.env` 文件（或在 shell 中导出以下三个变量）。仓库自带的 Compose 配置通过 `IMA_KNOWLEDGE_BASE_ID` 传入知识库 ID。

```bash
# .env 文件
IMA_X_IMA_COOKIE="your_x_ima_cookie_here"
IMA_X_IMA_BKN="your_x_ima_bkn_here"
IMA_KNOWLEDGE_BASE_ID="your_knowledge_base_id"
```

启动服务：

```bash
# 启动服务
docker-compose up -d --build

# 查看日志
docker-compose logs -f
```

### 方式二：本地安装

#### 1. 安装依赖

本地和 Docker 的运行依赖统一在 `pyproject.toml` 的 `[project].dependencies` 维护。从仓库根目录运行 `python -m pip install -r requirements.txt` 也可安装项目及运行依赖，该文件通过 `-e .` 引用项目。开发环境用以下命令同时安装 `dev` 依赖。

```bash
python -m pip install -e '.[dev]'
```

#### 2. 配置环境变量

```bash
# 私密配置默认放在代码仓库外
mkdir -p ~/.claude/ima
cp .env.example ~/.claude/ima/.env

# 编辑 .env 文件，填入从浏览器获取的 IMA 认证信息
nano ~/.claude/ima/.env  # 或使用其他编辑器
chmod 600 ~/.claude/ima/.env
```

#### 必需配置项

以下环境变量必须正确配置才能使用服务：

- **`IMA_X_IMA_COOKIE`**: X-Ima-Cookie 请求头值（包含平台信息、token 等）
- **`IMA_X_IMA_BKN`**: X-Ima-Bkn 请求头值（业务密钥）

#### 3. 获取 IMA 认证信息

#### 步骤 1: 访问 IMA Copilot

1. 访问 [https://ima.qq.com](https://ima.qq.com) 并登录
2. 按 F12 打开开发者工具
3. 切换到 **Network** (网络) 标签页

#### 步骤 2: 获取认证头信息

1. 在 IMA 中发送一条消息
2. 找到向 `/cgi-bin/assistant/qa` 的 POST 请求
3. 查看 **Request Headers**，复制以下字段：
   - `x-ima-cookie` → `IMA_X_IMA_COOKIE`
   - `x-ima-bkn` → `IMA_X_IMA_BKN`

#### 4. 启动服务器

##### 方式一：使用启动脚本（推荐）

```bash
# macOS / Linux
./start-mcp.sh

# 安装后也可以直接运行
IMA_ENV_FILE="$HOME/.claude/ima/.env" ima-mcp
```

##### 方式二：使用 fastmcp 命令

```bash
fastmcp run ima_server_simple.py:mcp --transport http --host 127.0.0.1 --port 8081
```

#### 5. 使用 MCP Inspector

```bash
# 安装 MCP Inspector
npx @modelcontextprotocol/inspector

# 连接到服务器
# 在 Inspector 中输入: http://127.0.0.1:8081/mcp
```

### 服务端点

- **MCP 协议端点**: `http://127.0.0.1:8081/mcp`（用于 MCP Inspector 或其他 MCP 客户端）
- 本地 `ima-query`/`query_ima.py` 会对 loopback MCP 地址绕过系统代理，避免 macOS 代理设置截获本机连接。
- **私人运行目录**: `IMA_RUNTIME_DIR`，默认 `~/.claude/ima/`；日志不写入项目源码目录。
- **日志文件**: `<IMA_RUNTIME_DIR>/logs/debug/ima_server_YYYYMMDD_HHMMSS.log`（Loguru 自动生成和管理）
- **SSE 传输统计**: `<IMA_RUNTIME_DIR>/logs/debug/raw/sse_*.log`（需显式启用。检测到 SSE 解析异常时在服务日志记录安全诊断摘要）

## 自动生成文件的归属

| 用途 | 现役路径 | 说明 |
| --- | --- | --- |
| 私人认证配置 | `${IMA_ENV_FILE:-~/.claude/ima/.env}` | 登录态助手更新此文件，权限 `0600`；不是交付物 |
| MCP 日志 | `${IMA_RUNTIME_DIR:-~/.claude/ima}/logs/debug/` | 时间批次日志与轮转由 Loguru 管理 |
| SSE 传输统计 | `<IMA_RUNTIME_DIR>/logs/debug/raw/` | 启用 `IMA_ENABLE_RAW_LOGGING` 后按需写入计数、耗时和错误类型 |
| 登录态接收器日志 | `<IMA_RUNTIME_DIR>/logs/ima_auth_receiver.log` | 接收器自己的运行日志 |
| 测试、覆盖率与开发环境 | `.pytest_cache/`、`.coverage`、`htmlcov/`、`.venv/` | 工具管理并忽略，不当作业务交付物 |

容器沿用相同职责：容器内 `IMA_RUNTIME_DIR=/app/runtime`，日志写到其 `logs/`；Docker Run 与 Compose 将它持久化到宿主机 `~/.claude/ima/container-runtime/`，与本机服务日志和认证配置分开。需要调整宿主目录时同时修改 volume 的宿主端，保持容器端与 `IMA_RUNTIME_DIR` 一致。此 fork 没有发布自己的容器镜像，以上 Docker Run 和 Compose 从本仓库源码构建；上游预构建镜像的行为不能替代本仓库核实。本轮只核实本仓库 writer 与声明，未构建、运行或认证真实容器。

`IMA_ENV_FILE` 指定认证文件；`IMA_RUNTIME_DIR` 指定日志根，两者独立。
启动脚本默认使用上表私人路径；直接运行 `ima-mcp` 时仍按[启动示例](#4-启动服务器)显式提供 `IMA_ENV_FILE`，兼容配置读取器也支持工作目录的 `.env`，但不自动创建它。自定义路径按其用途保持私人边界，不因改变工作目录把运行日志落进源码。新增一次性导出放项目 `artifacts/<任务>/`，按需建立 outputs/sources/tmp/backups；不移动或删除现役运行数据。`tests/test_storage_paths.py` 使用假认证与临时 home 验证实际 writer 的默认及覆盖路径，不联系真实 IMA。

登录态助手原子更新 `IMA_ENV_FILE`。路径为符号链接时，原子替换作用于目标文件，目标权限为 `0600`。收到知识库 ID 时，接收器会更新 `IMA_KNOWLEDGE_BASE_ID`，并在已有的 `IMA_KNOWLEDGE_BASE_IDS` 或 `knowledgeBaseIds` 列表末尾追加该 ID，保留原值、引号和注释，已存在的 ID 只保留原记录。

书签和接收器从请求的知识库字段或 URL 识别 ID，问答正文中的编号不会用于更新配置。Chrome 扩展按同一页面捕获凭证的顺序等待本机接收器确认，后续请求可重试提交失败的凭证。可用 `node --test tests/test_auth_listener.cjs` 离线验证书签与扩展行为。

## 可用的 MCP 工具

### 已配置知识库发现

调用 MCP 工具 `ima_list_kbs` 可查看服务已加载的知识库配置，无需参数。CLI 可直接读取本地配置，无需启动服务。

```bash
python query_ima.py --list-kbs
# 安装后也可使用 ima-query --list-kbs
```

两者返回相同结构，例如 `{"knowledge_bases":[{"id":"kb-example","name":"kb-example"}]}`。
目前没有名称配置，`name` 与 `id` 相同。非空的多 ID 配置优先，去掉空项和重复项并保留原有顺序。
未配置时返回 `{"knowledge_bases":[]}`。结果只包含配置中的 ID 和名称，不输出凭证、不访问网络，
也不校验 ID 在腾讯 IMA 中是否存在或可访问。

CLI 默认读取 `~/.claude/ima/.env`，可用 `IMA_ENV_FILE` 指定其他文件，环境变量覆盖文件同名配置。
配置文件无法读取或解析时，CLI 返回错误并以状态码 `1` 退出。空列表为正常结果，退出码为 `0`。

### 本地知识库配置自检（无需启动服务）

```bash
python query_ima.py --check-config
python query_ima.py --check-config --kb kb-example
# 指定认证文件，也可使用安装后的 ima-query --check-config
IMA_ENV_FILE="$HOME/.claude/ima/.env" python query_ima.py --check-config
```

自检仅检查本地输入：认证文件是否存在、可读且为有效 UTF-8 dotenv 文件，
`IMA_X_IMA_COOKIE`、`IMA_X_IMA_BKN` 是否非空，是否配置知识库，以及指定的
`--kb` 是否可解析到生效列表。环境变量覆盖文件同名配置，多知识库列表优先于单知识库。
未指定 `--kb` 时仍检查别名映射配置，无需从多个知识库中选择一个。

默认读取 `~/.claude/ima/.env`，不自动读取工作目录 `.env`；如需检查其他文件须显式
设置 `IMA_ENV_FILE`。默认文件缺失时允许仅使用完整环境变量；显式指定的文件缺失、
不可读或格式错误均报错。输出为 JSON，保留 `ok`、`check_config` 和 `errors`，并新增以下字段。

| 字段 | 含义 |
| --- | --- |
| `env_file` | `exists` 表示路径指向的对象是否存在，`is_symlink` 表示配置路径本身是否为符号链接。断开的链接报告 `exists: false`、`is_symlink: true`。未知状态为 `null`。`mode` 是普通文件的四位 POSIX 八进制权限字符串（如 `"0600"`），符号链接取目标文件的权限，无法取得时为 `null`。 |
| `runtime_dir.status` | 检查进程环境中的 `IMA_RUNTIME_DIR`，默认 `~/.claude/ima`。目录具备读取、写入和遍历权限时为 `accessible`，其余状态为 `missing`、`not_directory` 或 `inaccessible`。 |
| `warnings` | 提示符号链接、权限偏离 `0600` 或运行目录异常。`0644` 等比 `0600` 多授予权限的模式会标为「权限过宽」。 |

为兼容现有部署，权限过宽、符号链接和运行目录异常只触发警告。运行目录也可能由服务启动时创建。
`ok` 和退出码仅由原有配置校验决定，通过为 `0`，报错为 `1`。
新增审计只检查文件和目录元数据，无需打开认证文件或试写运行目录。原有 dotenv 校验照常进行。
自检不输出凭证原文、实际路径或异常原文，不创建目录或文件，不修改认证配置，不初始化 MCP 客户端，
也不发起 HTTP 请求。该检查不能验证登录态有效性、知识库远端权限或服务连通性。
正常问答须提供 `question`，可用 `python query_ima.py "问题" [--kb ID或别名] [--timeout 秒]`。

离线覆盖见 `tests/test_check_config.py`：使用假凭证和隔离 home，拦截客户端及网络调用，
覆盖 `0600`、`0644`、文件缺失、符号链接与运行目录异常，并检查退出码、输出脱敏及配置是否保持原样。
执行 `python -m pytest -q`。

### CLI 知识库 ID 别名

通过环境变量 `IMA_KB_ALIASES` 配置逗号分隔的 `alias=id` 映射，也可以写入 CLI 读取的
dotenv 文件。环境变量覆盖文件中的同名值。每项需要一个 `=`，两边去除首尾空白后均须非空。
别名区分大小写，整个配置留空表示未配置别名。

```bash
export IMA_KNOWLEDGE_BASE_IDS='kb-a,kb-b'
export IMA_KB_ALIASES='handbook=kb-a,常见问题=kb-b'
ima-query --check-config --kb handbook
ima-query "怎么提交报销？" --kb handbook
```

CLI 优先匹配已配置的原始 ID，再查别名。所有映射目标都必须属于生效的知识库 ID 列表。
未知 `--kb`、未配置的映射目标、重名别名或非法格式都会报错。问答在连接 MCP 前返回
`error_category: "validation"` 并以状态码 `2` 退出，自检在 JSON `errors` 中说明原因并以状态码 `1` 退出。
别名仅供 CLI 的 `--kb` 使用。MCP 工具和 `--compare-kbs` 继续接收原始 ID。

### MCP 本地连通性自检（服务已运行时）

```bash
python query_ima.py --check-server
# 安装后也可使用 ima-query --check-server。服务使用其他端口时，例如 8082
IMA_MCP_URL=http://127.0.0.1:8082/mcp ima-query --check-server
```

默认探测 `http://127.0.0.1:8081/mcp`。`IMA_MCP_URL` 仅接受无认证信息的 HTTP(S) 回环地址
（`127.0.0.1`、`localhost`、`::1`），绕过系统代理且不跟随重定向。MCP 初始化和
`tools/list` 共用 3 秒探测预算，工具列表须同时包含 `ask` 和 `ask_with_kb`。
自检不读取 IMA 认证配置、不调用问答工具、不访问腾讯 IMA。

结果为 JSON。成功退出码为 `0`，`message` 为「MCP 服务正常，IMA 上游认证及问答能力未验证」。
地址错误、连接失败、超时或缺少工具时，退出码为 `1`，`error` 给出原因。
`--check-server` 单独使用。需要检查本地认证字段和知识库 ID 时，运行 `--check-config`。

### 统一诊断

CLI 的 Markdown 导出失败和顶层问答异常仅输出错误分类及可用的 HTTP 状态码，省略异常原文。顶层问答异常的 JSON 提供 `error_category`、安全摘要 `error`，有 HTTP 状态码时另提供 `http_status`。本地文件异常通常只有异常类型。

```bash
python query_ima.py --doctor
ima-query --doctor --kb handbook
```

`--doctor` 依次运行本地配置和 MCP 回环连通性检查，两项均会执行。可用 `--kb` 检查指定知识库 ID 或别名。
该选项与 `--check-config`、`--check-server` 互斥，无需传入问题。
标准输出为一份 JSON，`check_config.ok` 和 `check_server.ok` 分别表示各项结果，顶层 `ok` 为综合结论。
两项均通过时退出码为 `0`，任一项失败时沿用单项检查的退出码 `1`。
配置检查沿用只读校验，汇总仅包含状态。MCP 探测只初始化本地会话并列出工具，无法验证上游登录态或问答能力。

### 离线内置自检

```bash
python query_ima.py --self-test
ima-query --self-test
```

`--self-test` 单独使用。它用固定合成数据检查正常与异常 SSE、跨块 UTF-8、`AnswerResult` 三态、
引用去重和缺失字段、错误分类与恢复建议、MCP `structuredContent` 与 `isError`、CLI JSON 与问答退出码。
标准输出逐项显示 `PASS` 或 `FAIL` 并汇总。全部通过退出 `0`，任一检查失败退出 `1`。

运行时无需认证变量或配置文件。自检不读取本地认证或 dotenv 配置，不连接 MCP 服务，也不发起 HTTP 请求。
自检用于验证本地代码契约。服务连通性和配置字段可分别用 `--check-server` 和 `--check-config` 检查。

### 1. `ask`

向腾讯 IMA 知识库询问任何问题

**参数:**
- `question` (必需): 要询问的问题
- `timeout` (可选): 本次问答总预算，单位为秒，支持小数，默认 `300`

**示例:**
```
问题: "什么是机器学习？"
问题: "如何制作番茄炒蛋？"
```

**特性:**
- 自动使用服务端返回的会话 ID
- 智能 token 刷新，确保认证有效
- 内置并发和排队限流（默认同时执行 1 条，最多等待 8 条）
- 检测到 `Code=3` 且无文本时自动指数退避重试（最多 2 次）
- 排队与问答处理共用同一超时预算
- MCP `content` 保留原有 **`TextContent` 列表**，包含**回答文本**和格式化后的**参考资料**；`structuredContent` 明确标识完整性与错误（见下方契约）。

> 注意：当配置了多个知识库 ID 时，`ask` 会直接报错并提示改用 `ask_with_kb`。

### 2. `ask_with_kb`

向指定知识库询问问题（多知识库模式）

**参数:**
- `question` (必需): 要询问的问题
- `knowledge_base_id` (必需): 目标知识库 ID（必须在配置列表中）
- `timeout` (可选): 本次问答总预算，单位为秒，支持小数，默认 `300`

**示例:**
```
问题: "总结这个知识库的核心内容"
knowledge_base_id: "7305806844290061"
```

### 问答结果与流消费契约

- 两个 MCP 问答工具都接受 `0 < timeout <= 300` 的数字。例如，调用 `ask` 时传入 `{"question": "什么是机器学习？", "timeout": 30}`，为这次请求指定 30 秒预算。超出范围会在 MCP 参数校验时被拒绝。直接调用 `ask_question_complete()` 也默认使用 300 秒并校验同一范围。
- `ask` 和 `ask_with_kb` 共用等待队列。执行配额和等待名额都用完时，新请求立即返回 `{"ok": false, "status": "failed", "error_category": "busy", "error_stage": "queue", "truncated": false, "retryable": true, "recovery_action": "retry_later"}`，MCP 同时设置 `isError=true`。该请求不会进入队列或调用 IMA。
- 总预算从等待问答并发配额前开始，排队、认证刷新、会话初始化、流读取和重试退避都使用同一截止时间。预算耗尽会终止当前等待，且不会再发起重试。排队超时返回 `failed` 和 `error_category=timeout`。本地 `ima-query` / `query_ima.py` 的 FastMCP 客户端等待上限为 180 秒，可能先于默认的服务端预算结束。
- 当取消传到 `ask_question_complete()` 的本地任务时，排队、流读取和 `Code=3` 退避会停止，取消以 `CancelledError` 传回调用方，不触发重试。若已打开 HTTP 响应或取得并发配额，退出时会关闭响应、归还配额，供后续问答使用。配额交接时仍会传递取消。网络断开是否触发 MCP 服务端任务取消取决于传输层和框架。
- 直接调用 `IMAAPIClient.ask_question(question, session_id=...)` 复用会话时，如果正常读完的 SSE 或 JSON 问答响应没有回答文本，且返回已有的会话失效信号（`41`、`110031`、`token session expired`、`会话已过期`），客户端用现有 `init_session()` 按配置的默认知识库重建一次，用新会话重试同一问题一次。同一个客户端内重叠复用同一旧会话的请求共享重建结果，调用结束后释放这份内存状态。已经收到回答文本、认证失败、传输失败及其他错误均不触发重建。省略 `session_id` 的调用和 `ask_question_complete()` 沿用各自的新会话流程。
- 一个 HTTP 响应按 `Content-Type` 只选择一次 JSON 或 SSE 解析。SSE 增量消费，支持旧文本格式、引用、跨块 UTF-8 及无末尾换行；不再按 chunk 数重放整段响应。坏帧局部跳过后仍解析后续帧，但最终显式标为解析异常，不能报完整成功。
- `ask_question_complete()` 返回 `AnswerResult`（原先为消息列表）：`status` 为 `complete` / `partial` / `failed`，另含 `messages`、`references`、`truncated`、`error_category`、`error_stage`、`error`。旧文本/参考资料提取函数继续接收 `result.messages`；需要可追溯来源时读取 `result.references`。
- `references` 是规范化引用列表，每项含 `title`（标题）、`source_id`（原始 media ID）、`url`（原始 `jump_url`，SSE 也支持 `jumpUrl`）、`order`（从 1 开始的首次出现顺序）。缺失或空白字段为 `null`，无来源字段的空条目不输出；不生成标题、标识或链接。按非空 ID 优先、否则链接、再否则标题去重，保留首次条目的字段，不合并不同 ID 的同名来源；顺序与上游 `index` 无关。三种状态均保留已解析引用，包括只有引用的失败及无文本重试前的引用；重试后的回答不拼接先前回答。旧 `messages` 及格式化参考资料不去重、不改写。
- 每条回答的 `AnswerResult` 和 MCP `structuredContent` 都提供 `reference_count` 和 `reference_status`。计数为最终规范化 `references` 的长度，有引用为 `present`，空列表为 `absent`（计数为 `0`）。引用状态与 `complete` / `partial` / `failed` 独立，只有引用而无有效正文的结果仍为 `failed`。引用数量不能用于判断回答可信度。`absent` 仅表示本次结果未返回可用引用，不能据此推断知识库没有相关资料或回答错误。
- `AnswerResult`、MCP `structuredContent` 和 CLI 问答 JSON 均提供 `reference_quality` 和 `missing_reference_fields`。最终规范化的引用中，`title`、`source_id`、`url` 都非空时为 `complete`。任一条在这些字段中含缺失值、空字符串或纯空白时为 `incomplete`，缺失字段按上述顺序汇总，每个字段最多出现一次。无引用时为 `absent`，与 `complete` 一样返回空缺失清单。`order` 是本地生成的顺序号。完整性仅反映字段是否齐全，不验证来源、链接可访问性或回答可信度。旧服务缺少审计字段时，CLI 从收到的 `references` 计算，有无结构化问答状态仍按原规则判断。
- `complete` 表示正常读到 EOF、收到有效回答文本且无 API 错误码；完整回答与参考资料的格式保持不变。当前兼容协议不强制要求 `[DONE]`，所以无法识别未报告传输错误的服务端提前 EOF。
- 超时、载荷错误、网络断开、坏帧等发生后，已有文本返回 `partial`，`truncated=true`，文本明确附加“截断”提示并保留错误类别；没有可用文本则为 `failed`。部分回答不自动重发或拼接另一请求的回答。
- SSE 解析异常按单条 HTTP 响应生成 `diagnostics`，写入服务日志。由该异常结束的问答也在 `AnswerResult`、MCP `structuredContent` 和已有诊断字段的 CLI JSON（如 `--references-first`）中提供摘要。`frames_total` 是已尝试解析的数据帧数，包含有效但不产生文本的帧，排除空行、注释、控制字段、空 `data:` 和 `[DONE]`。`frames_invalid` 是其中解析失败的帧数。`last_event` 是最近一次解析异常的固定分类，取值为 `invalid_json`、`invalid_frame` 或 `invalid_utf8`。
- `diagnostics.invalid_frames` 按出现顺序最多记录前 10 条异常数据帧，每条只包含从 1 开始、与 `frames_total` 同口径的 `frame_index` 和固定分类 `reason`（`invalid_json` 或 `invalid_frame`）。超过 10 条时，`frames_invalid` 和 `last_event` 仍持续更新。UTF-8 解码失败时无法可靠定位数据帧，只更新 `last_event`。诊断摘要不包含问题、回答、原始帧、Cookie、认证头或异常原文。完整问答的 MCP 结果省略 `diagnostics`。
- 刷新 Token 的网络异常继续抛给 Tenacity 重试，不转换为认证失败；明确认证失败不按网络错误重试。在预算内，未收到文本的瞬态问答故障继续重试，`Code=3` 重试耗尽返回失败。
- MCP 的 `structuredContent` 含 `ok`、`status`、`truncated`、`error_category`、`error_stage`、`error`、`references`、`reference_count`、`reference_status`；部分或失败结果同时设置协议 `isError=true`。类别包括 `busy`、`timeout`、`payload`、`network`、`parse`、`authentication`、`api`、`response`，参数/初始化错误使用 `validation` / `configuration`。
- `query_ima.py` / `ima-query` 从结构化状态及 MCP 错误标志判断 `ok`，不再猜测 `[ERROR]` 文本前缀；缺少结果契约时不报成功。JSON 输出保留 `question`、`answer`、`status`、`truncated`、`error_category` 等旧字段，新增 `references`（旧服务未提供时为 `[]`）；部分/失败时 `ok=false`，退出码为 2；调用异常退出码为 1。更新消费方时需配套更新 MCP 服务端，旧服务的无结构化结果不视为完整成功。

#### 可选的引用优先精简输出

两个 MCP 问答工具都接受 `output_mode`，取值为 `full`（默认）或 `references_first`。CLI 可用 `--references-first`，例如 `ima-query "总结知识库内容" --kb kb-example --references-first`。

- `full` 沿用现有文本、结构化字段及 CLI JSON 格式。
- `references_first` 保留与 `full` 完全相同的结构化 `references`（数量、字段和顺序均一致）。MCP 的 `content` 只返回预览文本块，CLI 的 `answer` 也只包含该预览。预览最多 **500 个 Unicode 字符**（`ANSWER_PREVIEW_MAX_CHARS`，含省略号及适用时的原有「截断」提示）。失败时文本块显示错误提示，同样受此上限约束，结构化 `error` 保留完整内容。
- `output_limited` 仅在精简模式的问答结果中提供。仅当输出文本因长度上限被缩短时为 `true`。`truncated` 继续表示上游回答未完整接收，两者可同时为 `true`。展示长度限制不影响 `status`、协议 `isError` 或 CLI 退出码。精简模式保留问答状态、错误和恢复建议，CLI 也透传服务端提供的引用计数、引用状态和解析诊断。

#### CLI 从标准输入读取问题

```bash
printf '总结处理流程。\n列出审批步骤。\n' | python query_ima.py - --kb kb-example --timeout 30
```

用 `-` 代替问题位置参数，读取标准输入直到 EOF。所有文本作为同一条问题提交，保留空行和末尾换行。
空输入、仅有空白、无法读取或解码的输入，以及额外的问题位置参数都会以状态码 `2` 拒绝。`ima-query -` 用法相同，
可继续搭配 `--kb`、`--timeout` 和原有的输出选项。

#### CLI 纯正文输出

```bash
ima-query "总结知识库内容" --kb kb-example --answer-only
# 也可使用 python query_ima.py "总结知识库内容" --answer-only
```

`--answer-only` 适用于单次问答，可搭配 `--kb` 和 `--timeout`。此模式与 `--references-first`、`--references-only`、`--compare-kbs`、`--save-md` 及配置检查、服务检查、知识库列表选项互斥。默认问答继续输出原有 JSON。

| 结果 | stdout | stderr | 退出码 |
| --- | --- | --- | --- |
| 完整成功 | 回答正文和末尾换行 | 空 | `0` |
| 部分回答或标记为截断 | 空 | 回答不完整的警告 | `2` |
| 问答失败（含知识库参数校验失败） | 空 | 错误说明 | `2` |
| 调用异常 | 空 | 异常说明 | `1` |
| 命令行参数无效 | 空 | 用法和参数错误 | `2` |

正文输出省略 JSON 信封、状态字段、单独的参考资料块和结构化 `references`。回答正文内原有的引用标记随正文保留。

#### CLI 纯引用输出

```bash
ima-query "总结知识库内容" --kb kb-example --references-only
# 也可使用 python query_ima.py "总结知识库内容" --references-only
```

JSON 保留 `status`、`truncated`、`reference_count`、`reference_status`、`reference_quality` 和 `missing_reference_fields` 等状态字段，省略 `answer` 和预览字段 `output_limited`。引用沿用 `--references-first` 的结构、去重和顺序，空列表明确标记 `reference_status: "absent"`、`reference_count: 0`。退出码仍取决于问答结果，有无引用不改变退出码。

此模式适用于单次问答，可搭配 `--kb`、`--timeout` 或从标准输入读取问题。与 `--answer-only`、`--references-first`、`--save-md`、`--compare-kbs`、`--check-config`、`--check-server`、`--doctor` 或 `--list-kbs` 同用时以退出码 `2` 拒绝。MCP 工具不支持纯引用模式，CLI 使用现有的 `references_first` 获取结构化引用。

#### CLI 多知识库对照查询

```bash
python query_ima.py "总结处理流程" --timeout 30 --compare-kbs kb-a kb-b
python query_ima.py "总结处理流程" --timeout 30 --compare-total-timeout 45 --compare-kbs kb-a kb-b kb-c
# 安装后也可使用 ima-query，可加 --references-first
```

问题放在知识库列表前。CLI 按传入顺序逐个调用现有的 `ask_with_kb`，各 ID 由 MCP 服务端核对。
`--compare-kbs` 与 `--kb` 互斥。单问答与对照查询均支持 `--timeout`，单位为秒，支持小数，
范围为 `0 < timeout <= 300`。默认使用服务端的 300 秒预算。对照查询为每个知识库单独计算预算，
沿用服务端的并发配额和 CLI 的 180 秒客户端等待上限。

`--compare-total-timeout` 仅与 `--compare-kbs` 搭配，接受以秒为单位的有限正数，支持小数。
省略时，各库仍依次查询，各自使用单库预算。指定后，整组查询共用一个从首库连接前开始计算的截止时间，
各库的 `--timeout` 仍原样传给服务端。整组预算耗尽时，CLI 保留已完成的结果，取消正在等待的查询，
将该库标为 `failed`（`error_category: "timeout"`），后续未启动的库按原顺序标为 `not_started`。
`not_started` 仅出现在 CLI 的对照结果中。取消是否传到 MCP 服务端取决于传输层和框架。

JSON 顶层包含 `ok`、`question` 和按查询顺序排列的 `results`。每项由 `knowledge_base_id`
和单问答 JSON 字段组成，包括各自的 `request_id`、`status`、`answer`、`references` 及适用的错误信息。
如果某个知识库失败或 MCP 调用异常，CLI 记录该项，并在预算允许时继续查询后续知识库。所有结果完整时
`ok=true`、退出码为 `0`。有部分回答、失败或未启动项时，`ok=false`、退出码为 `2`。
MCP 调用抛出异常时，该库的 `error` 只包含错误分类及适用的 HTTP 状态码，例如 `http_status (HTTP 503)`。
`tests/test_qa_replay.py` 离线验证对照输出、单库失败隔离、单库超时及整组超时后的取消和未启动状态。

#### CLI 本地 Markdown 导出

```bash
python query_ima.py "总结处理流程" --save-md ./处理流程.md
# 安装后也可用 ima-query "总结处理流程" --save-md ./处理流程.md
```

仅在显式传入 `--save-md PATH` 时保存。目标父目录须已存在，文件以 UTF-8 写入同目录临时文件，再原子替换目标路径。CLI 仍在标准输出返回查询 JSON。

Markdown 包含问题、状态、CLI 收到的回答及结构化引用来源（如有）。使用 `--references-first` 时，导出沿用 CLI 收到的文本，长度受限时注明仅含预览。使用 `--compare-kbs` 时按查询顺序分库呈现，有正文的结果与各库状态保存在同一文件。

部分回答在文件开头标记「截断」及错误类别，仍沿用退出码 `2`。失败时无正文可保存，单次问答或整组对照均无可保存正文时跳过写入，已有文件保持原样，并沿用查询退出码。导出写入失败时在标准错误报告，退出码为 `1`。

#### 查询请求 ID

每次问答生成一个随机的 24 位小写十六进制 `request_id`，内部重试沿用同一 ID。
`AnswerResult`、MCP `structuredContent` 和 CLI 问答 JSON 使用同一个值。对照查询为每个知识库
单独生成 ID。CLI 从未提供该字段的响应读取结果，或在拿到 MCP 结果前发生错误时，输出 `request_id: null`。

在服务日志和已启用的 SSE 传输统计中搜索该 ID，可关联同一次问答的会话初始化、流处理、
重试和终态记录。直接调用流式 `ask_question()` 时，日志也使用同一个 ID 关联该次问答和会话重建后的重试。
ID 的生成与问题、回答和凭证无关。

#### 查询阶段耗时与重试明细

进入 `ask_question_complete()` 的查询返回 `complete`、`partial` 或 `failed` 时，`AnswerResult`、两个 MCP 问答工具的 `structuredContent` 和 CLI 问答 JSON 都提供 `metrics`。三个耗时从等待问答配额前开始，用 `time.monotonic()` 测量并取整到毫秒。

| 字段 | 含义 |
| --- | --- |
| `queue_ms` | 等到获得问答配额或排队超时的耗时 |
| `total_ms` | 到生成问答结果的总耗时，含排队、会话准备、流读取及实际发生的退避 |
| `first_text_ms` | 到收到第一段非空白回答正文的耗时，含排队和此前重试。引用、状态帧和空白不计作正文，无正文时为 `null` |
| `retry_count` | 首次尝试后实际启动的完整问答尝试数，包括瞬态故障重试、`Code=3` 重试和认证恢复后的再次尝试。每次尝试从会话初始化开始计，刷新 Token 或会话初始化自身的内部重试不单列，退避超时而未再次尝试时也不计 |

`AnswerResult`、MCP `structuredContent` 和 CLI 问答 JSON 都提供按实际启动顺序排列的 `retry_events`，本服务返回 `metrics` 时，`metrics.retry_count` 等于该列表长度。每条事件只包含以下三项，省略异常原文、请求头和 SSE 载荷。

| 字段 | 含义 |
| --- | --- |
| `attempt` | 本次问答的尝试序号，首次尝试为 1，第一条重试事件为 2 |
| `error_category` | 触发这次重试的错误分类，如 `network`、`payload` 或 `timeout`。`Code=3` 使用 `api`，认证恢复后的重新尝试使用 `authentication` |
| `delay_ms` | 为这次重试设置的退避时间，四舍五入到毫秒。认证刷新后立即重试时为 0 |

未实际发起重试时返回 `[]`，例如首次尝试即因认证失败而终止、第一次退避期间预算耗尽，或请求在进入问答前被拒绝。任务取消仍传播 `CancelledError`，取消时尚未开始的重试不会记入。旧服务未提供 `retry_events` 或 CLI 未取得问答结果时，CLI 输出 `[]`。

现有服务日志以 INFO 级别为每个问答终态写入一条「问答耗时与重试统计」，统计对象仅包含上述四个数字或 `null`，无问题正文、回答内容、Cookie 或 BKN。统计默认写入服务日志。进入问答前即被拒绝的请求没有 `metrics`，CLI 遇到缺少该字段的响应时输出 `metrics: null`。

#### 查询阶段错误定位

`AnswerResult`、两个问答工具的 `structuredContent` 和 CLI 问答 JSON（含对照查询各项）都提供 `error_stage`。该字段标记本次失败所在的代码阶段，`error_category` 继续描述错误类型，`recovery_action` 和 `suggested_action` 仍按结果状态与错误类别给出建议。

| `error_stage` | 失败位置 |
| --- | --- |
| `queue` | 等待问答并发配额，或队列满时拒绝请求 |
| `auth_refresh` | 检查或刷新 Token，包括认证恢复时发起的刷新 |
| `init` | 创建 IMA 会话，包括解码会话初始化响应 |
| `stream` | 发起问答请求、读取响应载荷，或收到 IMA 问答错误码 |
| `parse` | 解码或解析问答响应，或校验回答是否含有效正文 |
| `retry` | 等待内部重试退避，例如退避期间耗尽本次问答预算 |

重试实际发起后，失败阶段按新一次操作标注。例如，退避时超时为 `retry` / `timeout`，再次读取时超时为 `stream` / `timeout`。连续收到 `Code=3` 直至重试额度用完时，最终结果为 `stream` / `api`。完整成功、进入问答流程前的校验或配置错误，以及 CLI 无法取得阶段信息时，`error_stage` 为 `null`。

问答诊断只记录阶段、错误类型、计数等信息。启用 `IMA_ENABLE_RAW_LOGGING` 时，沿用原目录保存 SSE 传输统计。服务日志和统计文件均不写入问题正文、回答内容或凭证。

#### 错误恢复建议

`AnswerResult`、两个问答工具的 `structuredContent` 和 CLI 问答结果 JSON 都提供 `retryable`（布尔值）、`recovery_action`（固定动作标识或 `null`）与 `suggested_action`（说明或 `null`）。建议由问答终态和错误类别决定，说明使用固定文案，不带凭证或异常原文。现有内部重试与认证流程照常运行，生成建议本身不会发起请求或更新认证。旧服务和框架在工具执行前拒绝的参数错误可能缺少这些字段，CLI 按 `false` / `null` / `null` 处理。

| 结果 | `retryable` | `recovery_action` | 建议 |
| --- | --- | --- | --- |
| `complete` | `false` | `null` | 无 |
| `partial`（任意类别） | `false` | `review_partial` | 保留并核对已有回答和引用 |
| `failed` / `authentication` | `false` | `reauthenticate_manually` | 由操作者重新登录 IMA 并检查本地认证配置 |
| `failed` / `busy` | `true` | `retry_later` | 等待队列腾出名额后重试 |
| `failed` / `timeout` | `true` | `retry_once_after_backoff` | 退避后最多再试一次，原预算偏短时可调高至 300 秒 |
| `failed` / `payload` | `true` | `retry_once_after_backoff` | 退避后最多再试一次，仍收到不完整载荷则检查连接和服务状态 |
| `failed` / `network` | `true` | `retry_once_after_backoff` | 检查网络连通性，恢复后退避并最多再试一次 |
| `failed` / `parse` | `false` | `inspect_parse_diagnostics` | 检查响应格式和可用的 SSE 解析诊断 |
| `failed` / `response` | `false` | `inspect_response` | 检查服务状态和未返回有效正文的原因 |
| `failed` / `api` | `false` | `inspect_api_error` | 根据 IMA 错误码和服务状态排查，含内部重试耗尽后返回的 `Code=3` |
| `failed` / `validation` | `false` | `correct_request` | 核对问题、知识库 ID 和调用参数，修正请求 |
| `failed` / `configuration` | `false` | `check_configuration` | 在服务所在环境运行 `ima-query --check-config` |
| `failed` / 未知或缺少类别 | `false` | `inspect_error` | 检查服务日志中的失败原因 |

调用方若采纳 `retry_once_after_backoff`，同一原始请求在现有内部重试之外最多补发一次。补发结果即使再次返回该标识，也不能重置这一次的额度。

合成回归位于 `tests/test_stream_results.py` 和 `tests/test_mcp_results.py`，覆盖单次消费、完整性、重试及内存 MCP→CLI 契约。`tests/test_stream_results.py` 也覆盖排队、配额交接、流读取和 `Code=3` 退避期间的任务取消，并验证取消后的下一条查询可正常完成。`tests/test_qa_replay.py` 补充一条端到端离线回放：只替换 aiohttp HTTP 请求边界，运行真实的凭证刷新、会话初始化、两次 Code=3 退避及问答流程，最终通过内存 FastMCP 客户端检查回答、来源和结构化结果契约，并核对请求顺序、知识库与会话传递。测试使用隔离环境和假凭证，在 DNS/socket 层阻断网络；注入等待函数记录退避时间，不真实等待，也不重复流解析或结果映射的分支用例。回放响应是合成样本，通过不代表真实 IMA 接入验证。以上测试均不联系真实 IMA、不启动服务。开发验证：

```bash
python -m pytest -q
python -m py_compile ima_server_simple.py query_ima.py src/*.py
git diff --check
```

## 可用的 MCP 资源

### 1. `ima://config`

查看服务已加载的知识库、超时和重试配置。离线校验本地配置可运行 `ima-query --check-config`。

### 2. `ima://help`

获取帮助信息

## 配置选项

### 必需的环境变量

| 变量名 | 说明 | 获取方式 |
|--------|------|---------|
| `IMA_X_IMA_COOKIE` | X-Ima-Cookie 请求头 | 从浏览器开发者工具 Network 标签中复制 |
| `IMA_X_IMA_BKN` | X-Ima-Bkn 请求头 | 从浏览器开发者工具 Network 标签中复制 |

### 可选的环境变量

| 变量名 | 说明 | 默认值 |
|--------|------|--------|
| `IMA_KNOWLEDGE_BASE_ID` / `knowledgeBaseId` | 单知识库 ID（两者等价） | 无（必须显式配置） |
| `IMA_KNOWLEDGE_BASE_IDS` / `knowledgeBaseIds` | 多知识库 ID 列表（逗号分隔） | 无 |
| `IMA_RUNTIME_DIR` | 私人日志根目录 | `~/.claude/ima/` |
| `IMA_ENV_FILE` | 认证配置路径（启动脚本默认） | `~/.claude/ima/.env` |
| `IMA_MCP_HOST` | MCP 服务器地址 | `127.0.0.1` |
| `IMA_MCP_PORT` | MCP 服务器端口 | `8081` |
| `IMA_MCP_LOG_LEVEL` | 日志级别 (支持 `DEBUG`, `INFO`, `WARNING`, `ERROR`) | `INFO` |
| `IMA_REQUEST_TIMEOUT` | IMA API 请求超时时间（秒） | `30` |
| `IMA_RETRY_COUNT` | 网络/超时类异常重试次数 | `3` |
| `IMA_ASK_CONCURRENCY_LIMIT` | 问答并发上限（建议 1-2） | `1` |
| `IMA_ASK_QUEUE_LIMIT` | 每个 IMA API 客户端允许等待的问答数，执行中的问答另计。接受非负整数，`0` 表示有执行配额才接收，非法值会在加载配置时报错 | `8` |
| `IMA_ROBOT_TYPE` | 机器人类型 | `5` |
| `IMA_SCENE_TYPE` | 场景类型 | `1` |
| `IMA_MODEL_TYPE` | 模型类型 | `4` |

### 知识库配置模式

- 单知识库模式（兼容旧逻辑）：配置 `IMA_KNOWLEDGE_BASE_ID`（或 `knowledgeBaseId`），使用 `ask` 或 `ask_with_kb` 均可。
- 多知识库模式：配置 `IMA_KNOWLEDGE_BASE_IDS`（或 `knowledgeBaseIds`，逗号分隔），必须使用 `ask_with_kb`。
- 同时配置两者时：优先使用非空的 `IMA_KNOWLEDGE_BASE_IDS` 列表（与配置读取器实际行为一致）；单值字段内逗号分隔的多个 ID 也按多知识库模式处理。
- 启动强校验：若 `IMA_KNOWLEDGE_BASE_ID` 与 `IMA_KNOWLEDGE_BASE_IDS` 都未配置，服务将直接退出。

### 从旧版本迁移

- 只用一个知识库：保持原有 `IMA_KNOWLEDGE_BASE_ID=<id>` 即可，无需改调用方式。
- 需要多个知识库：新增 `IMA_KNOWLEDGE_BASE_IDS=id1,id2,...`，并把调用从 `ask(question)` 改为 `ask_with_kb(question, knowledge_base_id)`。

## 故障排除

### 常见问题

**Q: 认证失败（Token 验证失败）怎么办？**

A:
1. 检查 `${IMA_ENV_FILE:-~/.claude/ima/.env}` 中的 `IMA_X_IMA_COOKIE` 和 `IMA_X_IMA_BKN` 是否正确
2. 确认 `IMA_X_IMA_COOKIE` 中包含 `IMA-REFRESH-TOKEN` 字段
3. 重新从浏览器获取最新的认证信息

**Q: 如何连接特定的知识库？**

A:
在私密 env 文件中设置 `IMA_KNOWLEDGE_BASE_ID`（或 `knowledgeBaseId`）即可。获取方法：
1. 在 IMA 网页选择知识库
2. 找到 `init_session` 请求
3. 查看 Payload 中的 `knowledge_base_id`

**Q: 多知识库怎么配置和调用？**

A:
1. 在私密 env 文件中设置 `IMA_KNOWLEDGE_BASE_IDS=id1,id2,id3`
2. 调用工具时使用 `ask_with_kb(question, knowledge_base_id)`
3. 若调用 `ask`，会提示错误并给出可用 `knowledge_base_id` 列表

**Q: 偶发出现 `Code=3` 且无文本怎么办？**

A:
1. 先保持默认并发（`IMA_ASK_CONCURRENCY_LIMIT=1`）
2. 避免同一知识库短时间突发并发请求
3. 服务已内置 `Code=3` 退避重试；若仍频繁出现，可适当增加请求间隔

## 许可证

MIT License

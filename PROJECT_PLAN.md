# PROJECT_PLAN.md — mini-browser-agent 项目整体规划

> 版本：v1.0 | 创建日期：2026-11-30 | 状态：规划完成，待确认后进入开发
> 依据：PROJECT.md v1.0 + browser-use v1.0.10 源码实测 + GitHub 开源调研

---

## 1. 项目概述

### 1.1 项目定位

从零独立复现 browser-use 1.0 的核心执行管线——一个让 LLM 在持久化 Python REPL 中写代码、通过裸 CDP 协议驱动真实浏览器的 Agent 引擎。

### 1.2 核心目标

1. **能跑的服务**：部署在个人 Linux 服务器上，可提交任务、获取结果
2. **可写进简历的项目**：每一行代码都是自己的，经得起面试追问
3. **体系化的学习成果**：吃透 browser-use 的架构取舍

### 1.3 复现路线

**方案 C — 完全从零开发，以 browser-use v1.0.10 源码为架构参考**

否决方案 A（直接复现）：违背"代码全部自写"目标。
否决方案 B（二次开发）：browser-use 深度依赖 pydantic-ai 和 browser-harness，裁剪等于重写。

### 1.4 非目标

- ❌ 多智能体协作、任务编排
- ❌ RAG / 向量库 / 长期记忆
- ❌ 云浏览器 / 反爬指纹 / 代理池
- ❌ 多租户 / 鉴权体系 / 计费系统
- ❌ 兼容 browser-use 0.x API

---

## 2. 系统架构

### 2.1 部署形态

```
                互联网
                  │
                  ▼
┌── 个人服务器（Linux，Docker 单容器）─────────────────────────┐
│                                                          │
│  FastAPI 服务层（uvicorn，非 root 用户）                    │
│   ├─ RunManager：并发限制、任务超时预算、SQLite 运行记录      │
│   └─ AgentLoop（Agent 主循环）                             │
│        ├─ LLMClient ──► OpenAI 兼容 API（DeepSeek/GLM…）  │
│        └─ Repl（父进程侧：cell 超时 → kill 进程树 → 重启）   │
│             └─► REPL worker 子进程（持久命名空间）           │
│                  └─ CDP 客户端（websockets）               │
│                       │ ws://127.0.0.1:9222               │
│                       ▼                                   │
│              Headless Chromium（容器内，每任务一个标签页）     │
│                                                          │
│  数据：workspace 文件（每个任务一个目录）+ SQLite            │
└──────────────────────────────────────────────────────────┘
```

### 2.2 核心模块职责

| 模块 | 文件 | 职责 | 复现来源 |
|---|---|---|---|
| LLM 客户端 | `llm.py` | OpenAI 兼容 chat-completions 协议；瞬时错误重试；FakeLLM 测试双胞胎 | `browser_use/llm/__init__.py` |
| CDP 驱动 | `cdp.py` | 启动无头 Chromium；CDP 请求/响应配对；页面 helpers | `browser_use/browser/` + harness 思想 |
| REPL 引擎 | `repl.py` | 父进程 + worker：loopback TCP + token、cell 超时 kill 树 + 重启、stdout 落盘、checkpoint | `browser_use/repl/session.py` + `worker.py` |
| Agent 主循环 | `agent.py` | 系统提示词、python/finish 工具、交付保障、上下文工程、Result 模型 | `browser_use/agent/loop.py` |
| 服务层 | `server.py` | FastAPI：POST /runs、GET /runs/{id}、并发信号量、SQLite 记录 | 自设计 |
| 测试 | `tests/` | FakeLLM 脚本测试 + 真实 Chromium 集成测试，零付费 API | `tests/ci/conftest.py` 思想 |

### 2.3 两个贯穿全程的设计原则

1. **"状态在浏览器和文件里，不在 Python 进程里"**：worker 随时可以被 kill 重启——页面、文件、checkpoint 全部存活，只有 Python 变量丢失。这是超时恢复能成立的根本。
2. **"护栏而非沙箱"**：模型写的代码会真实执行，超时隔离防的是"挂死"，不是"恶意"。安全边界靠部署层（容器）解决。

### 2.4 数据流

```
POST /runs {task, max_steps, timeout}
  → RunManager 获取并发额度、创建 workspace、启动 Chromium 标签页
  → AgentLoop：system prompt + 历史 → LLM
      → 返回 python(code) → Repl.call(code, cell_timeout)
          → worker：exec cell（helpers 经 CDP 操作浏览器）→ 文本 + 截图（≤4 张/cell）
      → …循环… → finish(result, success) → 校验（占位检测/结构化 schema）
  → Result {status, output, success, steps, duration_s, usage, cost, partial, error}
  → 落库 SQLite、workspace 保留 → GET /runs/{id} 返回
```

---

## 3. 技术选型

### 3.1 技术栈

| 领域 | 选择 | 版本 | 理由 |
|---|---|---|---|
| 语言/运行时 | Python | 3.12 | 与复现对象同栈，3.12 性能优于 3.11 |
| 包管理 | uv | 0.9.x | 本机已有，browser-use 同栈 |
| HTTP 客户端 | httpx | latest | 轻量、asyncio 原生、可控 |
| WebSocket | websockets | latest | CDP 协议通信 |
| 图片处理 | Pillow | latest | 截图校验 + 降采样 |
| 数据校验 | pydantic | 2.x | finish 结果 schema 校验 |
| Web 框架 | FastAPI + uvicorn | latest | 軻量、asyncio 原生、自动文档 |
| 数据库 | aiosqlite | latest | 全异步一致性，单文件 |
| 环境配置 | python-dotenv | latest | .env 加载 |
| 测试 | pytest + pytest-asyncio | latest | 确定性测试 |
| 代码风格 | ruff | latest | browser-use 同栈 |
| 容器 | Docker + docker-compose | latest | 环境可复现 |
| 浏览器 | Chromium headless | apt 安装 | CDP 完整支持 |

**生产运行时依赖：8 个**（httpx、websockets、Pillow、pydantic、fastapi、uvicorn、aiosqlite、python-dotenv），符合 ≤ 8 约束。

### 3.2 与 browser-use 的关键差异

| browser-use 依赖 | 本项目决策 | 理由 |
|---|---|---|
| pydantic-ai-slim | ❌ 不用，自写 Agent 主循环 | agent 循环是核心复现点，不能黑盒 |
| browser-harness | ❌ 不用，自写轻量 CDP 客户端 | daemon 核心价值是连接共享，单人服务直接连接更轻 |
| google-genai | ❌ 不用 | 用 httpx + OpenAI 兼容协议统一处理 |
| genai-prices | ❌ 不用 | 成本按各供应商定价表自行计算 |
| mcp | ❌ 不用 | 不需要 MCP CLI |
| Pillow | ✅ 保留 | 截图降采样必需 |
| pydantic | ✅ 保留 | 结构化校验必需 |
| python-dotenv | ✅ 保留 | .env 加载 |

### 3.3 模型选择（按成本排序）

| 模型 | 端点 | 视觉 | 成本量级 | 用途 |
|---|---|---|---|---|
| GLM-4-Flash | 智谱 OpenAI 兼容 | ❌ | 免费额度 | 开发期主力 |
| DeepSeek | `https://api.deepseek.com/v1` | ❌ | ¥1-2/百万 token | 正式期文本任务 |
| Qwen-VL | 阿里 DashScope compatible-mode | ✅ | 量级参考 | 需要截图输入时 |
| Ollama 本地 | `http://localhost:11434/v1` | 取决于模型 | ¥0 API | 服务器 ≥16G 内存时 |

> `vision` 开关做成运行参数：关掉时截图仅落盘不发给模型。

---

## 4. 工程目录结构

```
mini-browser-agent/
├── pyproject.toml              # 依赖声明 + 工具配置
├── uv.lock                     # 依赖锁定
├── README.md                   # 项目说明 + 架构图 + 安全声明
├── Dockerfile                  # 单容器构建
├── docker-compose.yml          # 部署编排
├── .env.example                # 环境变量模板
├── .dockerignore
├── .gitignore
│
├── src/
│   └── mini_browser_agent/
│       ├── __init__.py
│       ├── llm.py             # LLM 客户端
│       ├── cdp.py             # CDP 驱动
│       ├── repl.py            # REPL 引擎
│       ├── agent.py           # Agent 主循环
│       ├── prompt.py          # 系统提示词
│       ├── server.py          # FastAPI 服务层
│       ├── models.py          # 数据模型
│       ├── config.py          # 配置
│       └── static/            # 前端静态文件（FastAPI StaticFiles 托管）
│           ├── index.html     # 单页：任务提交表单 + 结果展示
│           ├── style.css      # 简洁响应式样式
│           └── app.js         # fetch API 轮询逻辑
│
├── tests/
│   ├── conftest.py            # fixtures: FakeLLM, 环境隔离
│   ├── test_llm.py            # LLM 单元 + 重试测试
│   ├── test_cdp.py            # CDP 集成测试 (data: URL)
│   ├── test_repl.py           # REPL 回归测试
│   ├── test_agent.py          # Agent 全分支测试
│   ├── test_server.py         # API 测试
│   └── test_context.py        # 上下文工程单测
│
├── scripts/
│   ├── cleanup.py             # 过期 workspace 清理
│   └── smoke.py               # 真实任务冒烟
│
└── docs/
    └── architecture.md         # 架构决策记录 (可选)
```

---

## 5. 里程碑规划

| 里程碑 | 时长 | 累计 | 出口标准 |
|---|---|---|---|
| M0 项目骨架 | 1-2 天 | 第 1 周 | pytest 绿 + 首次提交 |
| M1 REPL 引擎 | 4-5 天 | 第 1-2 周 | 超时恢复双平台测试绿 |
| M2 CDP 驱动 | 3-4 天 | 第 2 周 | data: URL 集成测试绿 |
| M3 Agent 主循环 | 4-5 天 | 第 2-3 周 | FakeLLM 全分支绿 |
| M4 上下文工程 | 3-4 天 | 第 3-4 周 | 裁剪/压缩/回滚单测绿 |
| M5 服务化部署 | 4-5 天 | 第 4-5 周 | 服务器真实任务跑通 |
| M5b 前端 Web UI | 1-2 天 | 第 5 周 | 网页可提交任务并展示结果 |
| M6 打磨评测（可选） | 1-2 周 | 第 5-6 周 | 评测数据 + README 定稿 |

预计 **5-6 周**（业余节奏）达到"服务器上跑通真实任务 + 前端可交互"的完整闭环。

---

## 6. 部署方案

### 6.1 服务器选型

| 配置 | 说明 |
|---|---|
| 最低 2C4G（推荐 4C8G） | 无头 Chromium 每标签页约 300-500MB；2 并发任务需 4G 起 |
| 系统盘 40G | Docker 镜像 + Chromium + workspace |
| 国内轻量云 | 单容器部署，无需公网带宽冗余 |

### 6.2 Docker 要点

- 基础镜像 `python:3.12-slim`，`apt` 安装 chromium + 依赖库
- 容器内非 root 用户运行服务；Chromium `--no-sandbox`
- `shm_size: 1g`（Chromium 共享内存硬需求）
- 资源限制：`--memory`、`--pids-limit 512`、日志 rotate
- 端口只暴露 FastAPI 8000；CDP 端口仅容器内 127.0.0.1
- 密钥经 `.env` 传入，不进镜像、不进 git

### 6.3 安全分层

| 层 | 措施 |
|---|---|
| 容器层 | 非 root、内存/pid 限制、定期重建镜像 |
| 运行层 | 每任务独立 workspace、步数/时间双预算、cell 超时 kill 进程树 |
| 密钥层 | API key 只进服务进程环境变量，worker 环境白名单 |
| 网络层 | 默认允许出网；二期可选域名白名单 |
| 数据层 | 服务器无敏感文件；workspace 7 天自动清理 |

### 6.4 运维

- uvicorn `restart: unless-stopped`
- 日志：服务日志 + SQLite 双层；错误必含 run_id
- 健康检查：`/health` 附带 Chromium 存活探测
- 维护脚本：`scripts/cleanup.py`、`scripts/smoke.py`

---

## 7. 成本估算

| 项目 | 量级 |
|---|---|
| 服务器 | 轻量云 2C4G 约 ¥30-100/月 |
| LLM API | 开发期免费额度；正式期单任务约几分钱 |
| 本地模型（可选） | Ollama 免 API 费，但服务器需 ≥16G 内存 |
| **总计** | **常规使用 ¥50 以内/月** |

---

## 8. Definition of Done

项目宣称"完成"时，以下各项全部为真：

1. `pytest` 全绿（FakeLLM + 真实 Chromium，零付费 API 调用）
2. 服务器上 1 个真实任务端到端跑通，steps/usage/cost 有记录
3. REPL 超时恢复在 Windows 与 Linux 双平台通过
4. Docker 单容器可一键重建，重启服务历史记录不丢
5. README 写明：架构参考 browser-use（MIT）、实现差异表、安全边界声明
6. PROJECT.md 每个里程碑的验收结果已回填

---

## 9. browser-use 源码阅读地图

> 复现期间对照阅读，行号基于 v1.0.10 checkout（本机 `C:\Users\weiyi\PycharmProjects\browser-use`）

| 主题 | 文件与行号 | 对应里程碑 |
|---|---|---|
| 整体架构与规约 | `CLAUDE.md`（全文） | M0 |
| REPL 父进程 | `browser_use/repl/session.py`：Repl :304、_kill_tree :222、_job_for :261、call :470 | M1 |
| REPL worker | `browser_use/repl/worker.py`：_install :495、checkpoint :743、_pump :1104、main :1223 | M1 |
| Agent 循环 | `browser_use/agent/loop.py`：Session :128、python :176、delivery_at :158、BrowserLoop :427 | M3 |
| 交付保障 | `browser_use/agent/loop.py`：check_delivery :253、check_split_delivery :227 | M3 |
| 图像裁剪 | `browser_use/agent/loop.py`：PRUNE_IMAGES_AT :87、_prune_images :1056 | M4 |
| 客户端压缩 | `browser_use/agent/loop.py`：Compaction :773、_compact :977、_projected :837 | M4 |
| 系统提示词 | `browser_use/agent/prompt.py`（全文 84 行） | M3 |
| 模型层 | `browser_use/llm/__init__.py`：ChatOpenAI :285、compatible_profile :123、preflight :474 | M3 |
| 测试体系 | `tests/ci/conftest.py`：script() :130、环境隔离 :19-40 | M0 起 |

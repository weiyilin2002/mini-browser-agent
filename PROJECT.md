# 项目书：轻量级全流程复现 browser-use 并部署到个人服务器

> 文档状态：v1.0（2026-11-30）
> 项目代号：mini-browser-agent
> 复现对象：browser-use 1.0（本机 checkout：`C:\Users\weiyi\PycharmProjects\browser-use`，v1.0.10，MIT 协议）
> 用法：本文件是活文档。每完成一个里程碑，回填该节的验收结果与实测数据；修改设计时同步更新本文档。

---

## 1. 项目概述

### 1.1 背景与动机

browser-use 1.0 是目前最成熟的浏览器 Agent 执行引擎之一。它的核心判断是：不让模型"每步从 DOM 快照里选一个动作"，而是让模型在**持久化 Python REPL 里写代码**，通过辅助函数 + 原始 CDP 协议直接驱动真实浏览器。

本项目目标：**个人轻量级地把这套执行管线完整复现一遍**——从 REPL 执行引擎、CDP 浏览器驱动、Agent 主循环、上下文工程，到服务化与服务器部署，每一层都亲手实现，最终产出一个：

1. **能跑的服务**：部署在个人服务器上，可提交任务、获取结果；
2. **可写进简历的项目**：每一行代码都是自己的，经得起面试追问；
3. **体系化的学习成果**：吃透 browser-use 的架构取舍（为什么这样设计、代价是什么）。

### 1.2 目标：什么是"全流程复现"

完整复现 browser-use 1.0 的这条主链路（含部署环节）：

```
任务文本 → Agent 主循环（LLM 工具调用） → 持久 REPL 子进程执行 Python cell
        → CDP 驱动无头 Chromium → 文本 + 截图回传模型 → finish 交付
        → 结果/用量/成本记录 → HTTP API 对外服务 → Docker 部署到服务器
```

复现的重点是**机制与语义**（超时怎么杀、状态怎么存、上下文怎么压、交付怎么保），不是逐行抄写。代码全部独立实现，README 中注明架构参考来源（browser-use 为 MIT 协议，合规）。

### 1.3 轻量化的取舍原则

| 原则 | 说明 |
|---|---|
| 砍掉商业服务 | 不做云浏览器、不做 LLM 网关、不做付费遥测；浏览器用自建无头 Chromium，模型走 OpenAI 兼容 API（DeepSeek/GLM/Qwen 等低价模型） |
| 砍掉多人基础设施 | 不做 browser-harness 守护进程（单人服务不需要共享连接）、不做 PostHog、不做 0.x 兼容层、不做 MCP/CLI 全家桶 |
| 保留技术内核 | REPL 执行隔离与超时恢复、Agent 循环的交付保障、上下文裁剪与压缩、确定性测试体系——这些是复现价值的全部所在 |
| 单人可维护 | 依赖 ≤ 8 个、单容器部署、SQLite 记录、无消息队列无 K8s |

### 1.4 非目标（明确不做）

- ❌ 多智能体协作、任务编排
- ❌ RAG / 向量库 / 长期记忆
- ❌ 云浏览器 / 反爬指纹 / 代理池
- ❌ 多租户 / 鉴权体系 / 计费系统
- ❌ 兼容 browser-use 0.x API

---

## 2. 保真度映射：browser-use 模块 → 本项目

> 复现策略图例：✅ 完整复现核心机制 ｜ 🔸 简化复现 ｜ ⏳ 二期可选 ｜ ❌ 裁剪

| browser-use 模块（文件） | 关键机制 | 本项目策略 | 理由 |
|---|---|---|---|
| `repl/session.py` Repl 父进程 | loopback TCP + token 认证、白名单环境、cell 超时 kill 进程树（Windows Job Object / POSIX killpg）后重启 | ✅ 完整复现 | 全项目最核心的工程能力，含跨平台细节 |
| `repl/worker.py` 子进程 | 持久命名空间（helpers 预导入）、per-cell stdout 落盘、输出截断、checkpoint、父进程死亡自杀 | ✅ 完整复现核心 | 同上 |
| `agent/loop.py` 主循环 | python/finish 工具、delivery-only turn、占位交付修复、partial 兜底 | ✅ 完整复现核心 | 交付保障是 Agent 可靠性的精华 |
| `agent/loop.py` 上下文工程 | 图像批量裁剪（阈值 20 保留 2，保护前缀缓存）、客户端摘要压缩 checkpoint + 回滚校验 | ✅ 完整复现客户端路径 | 服务端 compaction 依赖 OpenAI Responses，裁剪 |
| `agent/loop.py` 高级容错 | provider 瞬时错误单次重试（Retry-After 封顶） | ✅ 简化复现 | 保留重试，砍掉流式包装、拆分交付检测等高级项 |
| `agent/prompt.py` | 系统提示词（REPL 使用规约、证据纪律、交付规则） | ✅ 自写同思路提示词 | 机制相同，文字独立撰写 |
| `llm/__init__.py` 模型层 | 多供应商 profile 差异、preflight、精确成本核算 | 🔸 简化为 OpenAI 兼容单协议 + 少量差异开关 | 单协议即可覆盖 DeepSeek/GLM/Ollama/vLLM |
| `browser/browser.py` + browser-harness | 云/本地浏览器、CDP daemon、下载管理 | 🔸 自研轻量 CDP 客户端（websockets 直连） | daemon 的核心价值是连接共享，单人服务直接连接更轻 |
| `domains.py` 域名限制 | WHATWG 语义 URL 解析、Fetch 拦截三层防线 | ⏳ 二期可选 | 单用户私有服务，优先级低 |
| `judge.py` 内置评测 | 运行后同模型判定 trace + 截图 | ⏳ 二期可选 | 对真实任务评测有价值，二期做 |
| `telemetry/` | PostHog 遥测 + 隐私 scrubbing | 🔸 简化为 SQLite 运行记录 + 本地日志 | 个人服务不需要云端遥测 |
| `tools.py` 自定义工具 | @tools.action 注册 | ⏳ 二期可选 | 主链路不需要 |
| `tests/ci/` 测试体系 | FunctionModel 脚本模型 + 真实无头 Chrome、零付费 API 调用、环境隔离 | ✅ 完整复现思想 | 这是面试最被追问的部分之一 |
| MIGRATING.md 兼容层 | 0.x API 的 removed error 治理 | ❌ 裁剪 | 没有历史包袱 |

---

## 3. 总体架构

### 3.1 部署形态（目标态）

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

### 3.2 模块职责与数据流

| 模块（文件） | 职责 | 复现来源 |
|---|---|---|
| `llm.py` | OpenAI 兼容 chat-completions 客户端：端点/模型/密钥环境可配，瞬时错误单次退避重试，FakeLLM 测试双胞胎 | `browser_use/llm/__init__.py` |
| `cdp.py` | 启动无头 Chromium、CDP 请求/响应配对、页面 helpers（goto/js/page_info/ax_tree/click/type_text/press_key/screenshot 降采样） | `browser_use/browser/` + harness 思想 |
| `repl.py` | Repl 父进程 + worker 入口：loopback TCP + token、cell 超时 kill 树 + 重启、stdout 落盘、checkpoint、partial.json | `browser_use/repl/session.py` + `worker.py` |
| `agent.py` | 主循环：系统提示词、python/finish 工具、delivery-only turn、占位修复、结构化校验、图像裁剪、字符预算压缩+回滚、Result 模型 | `browser_use/agent/loop.py` |
| `server.py` | FastAPI：POST /runs、GET /runs/{id}、健康检查、并发信号量、SQLite 记录 | 自设计（browser-use 无此层） |
| `tests/` | FakeLLM 脚本测试 + 真实 Chromium 集成测试，零付费 API | `tests/ci/conftest.py` 思想 |

**一次任务的完整数据流**：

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

### 3.3 两个贯穿全程的设计原则（来自 browser-use 的核心语义）

1. **"状态在浏览器和文件里，不在 Python 进程里"**：worker 随时可以被 kill 重启——页面、文件、checkpoint 全部存活，只有 Python 变量丢失。这是超时恢复能成立的根本。
2. **"护栏而非沙箱"**：模型写的代码会真实执行，超时隔离防的是"挂死"，不是"恶意"。安全边界靠部署层（容器）解决，不靠运行时假装安全。

---

## 4. 技术选型

| 领域 | 选择 | 理由 | 备选 |
|---|---|---|---|
| 语言/运行时 | Python 3.11+ / asyncio | 与复现对象同栈，便于对照研读 | — |
| 模型接入 | httpx + OpenAI 兼容 chat-completions | 一个协议覆盖 DeepSeek / 智谱 GLM / 阿里 DashScope(Qwen) / Ollama / vLLM | openai SDK（更省代码，但 httpx 更轻更可控） |
| 浏览器控制 | websockets + 裸 CDP | 复现的核心技术点；不引 Playwright（那会退化成"调用框架"） | — |
| 浏览器 | Chromium headless（容器内 apt 安装） | 稳定、CDP 完整 | Chrome for Testing |
| 图片处理 | Pillow | 截图校验 + 降采样（防供应商 400） | — |
| 结构化校验 | pydantic（TypeAdapter） | finish 结果的 schema 校验与修复轮 | — |
| 服务层 | FastAPI + uvicorn | 轻量、asyncio 原生、文档自动生成 | aiohttp |
| 数据记录 | SQLite（aiosqlite 或同步+线程） | 单用户服务，无需数据库服务器 | 纯 JSONL 文件（更轻的兜底） |
| 部署 | Docker 单容器（Dockerfile + compose） | 环境可复现、与开发机隔离 | 裸机 + systemd |
| 测试 | pytest + pytest-asyncio + FakeLLM | 确定性、零付费 API 调用 | — |
| 开发/依赖 | uv（本机已有 0.9.x） | 同 browser-use 工程习惯 | pip + venv |

**模型选择建议（按成本排序，价格为量级参考、以官网实时价为准）**：
- 智谱 GLM-4-Flash：免费额度大，适合开发期
- DeepSeek：`https://api.deepseek.com/v1`，OpenAI 兼容，无视觉
- 阿里 DashScope Qwen：`compatible-mode` 端点，Qwen-VL 可支持截图输入
- Ollama 本地模型：API 成本为零，但服务器需 ≥16G 内存，速度受限
- 注意：多数低价模型不支持图片输入 → `vision` 开关做成运行参数，关掉时截图仅落盘不发给模型

---

## 5. 模块设计要点

> 每个模块只写"必须复现的机制"与验收标准，细节实现参考第 11 节的源码阅读地图。

### 5.1 LLM 客户端（`llm.py`）

**职责**：统一 OpenAI 兼容 chat-completions 协议；模型/端点/密钥全部环境可配；瞬时故障单次重试。

**必须实现的机制**：
- `chat(messages, tools, tool_choice)` 返回 `ChatResponse(content, tool_calls, finish_reason, usage)`
- 瞬时错误分类：429 / 5xx / 连接超时 / 传输错误 → 单次退避重试（尊重 Retry-After，封顶 10s）
- 非瞬时错误（400 等）直接抛出，由主循环降级为 error 状态
- 测试双胞胎 `FakeLLM`：按脚本顺序回放工具调用，记录每次请求（tests 用它，生产用 OpenAIClient，接口一致）

**验收**：MockTransport 测试：第一次 503 → 第二次 200，断言恰好两次请求且结果解析正确。

### 5.2 CDP 驱动（`cdp.py`）

**职责**：启动无头 Chromium；CDP 请求/响应按 id 配对；提供同步形态的页面 helpers 供 REPL 命名空间使用。

**必须实现的机制**：
- 启动：`--headless=new --remote-debugging-port=<随机端口> --user-data-dir=<临时目录>`，轮询 `/json/list` 取 page 级 `webSocketDebuggerUrl`（超时 30s）
- CDP 客户端：id 递增 + future 配对、单请求超时（默认 30s）、连接断开时挂起请求统一报错
- helpers：`goto`（导航 + readyState 轮询等待）、`js`（Runtime.evaluate returnByValue，异常转为 Python 异常）、`page_info`、`ax_tree`（Accessibility.getFullAXTree 文本化）、`click`（Input.dispatchMouseEvent）、`type_text`（Input.insertText）、`press_key`、`screenshot`（Page.captureScreenshot → Pillow 校验 + 最长边 2048px 降采样）、`cdp(method, **params)` 兜底原始命令
- **同步化方案**：worker 主线程持有事件循环（不运行），helpers 内部用 `loop.run_until_complete(coro)` 桥接——这也是 browser-use 采用"daemon 独立进程 + 同步 helpers"的原因：模型写的 cell 是同步代码

**验收**：用 `data:` URL 页面（零网络依赖）集成测试：goto/js/ax_tree/screenshot 全通；超长截图被降采样。

### 5.3 REPL 执行引擎（`repl.py`）——本项目最核心模块

**职责**：父进程 Repl 管理 worker 子进程；cell 超时 kill 整棵树并重启；输出落盘。

**必须实现的机制（逐条对照 browser-use 语义）**：
1. **启动与认证**：worker 以 `[sys.executable, -P, -m, mini_browser_agent.repl, --worker]` 启动，环境变量传 loopback 端口 + 随机 token + workspace + CDP ws 地址；worker 反连父进程的 127.0.0.1 临时端口，首行发 token（hmac 比较）——跨平台无需继承 fd
2. **进程组隔离**：POSIX `start_new_session` + `killpg`；Windows `CREATE_NEW_PROCESS_GROUP` + **Job Object**（ctypes，KILL_ON_JOB_CLOSE，使 cell 启动的孙进程随 worker 一起死）+ `taskkill /T /F` 兜底
3. **超时恢复语义**：cell 超时（默认 60s）→ kill 整树 → 下次 call 自动重启 worker → 返回 `"Cell timed out after Ns. The REPL was restarted: Python variables are lost; files and browser state survive. Actions may have partially executed: inspect before retrying."`
4. **输出落盘**：每 cell 的 stdout/stderr（含子进程输出）dup2 重定向到 `cells/NNNN.txt`，被 kill 的 cell 也保留部分输出；发给模型的文本截断 12k 字符
5. **持久状态**：`checkpoint(filename, value, partial=True)` 原子写 JSON（tmp + os.replace）；partial=True 同步写 `partial.json` 作为超时兜底结果；cell 编号跨 worker 连续
6. **父进程死亡自杀**：worker 后台线程监视父 pid（Windows WaitForSingleObject / POSIX getppid 轮询），父死自杀，防止孤儿进程继续驱动浏览器

**验收**（全部为回归测试）：状态跨 cell 持久；sleep cell 超时后变量丢失但文件存活；被杀 cell 的部分输出可读；checkpoint 写入 partial.json；无浏览器时 helpers 报明确错误。

### 5.4 Agent 主循环（`agent.py`）

**职责**：系统提示词 + python/finish 两个工具 + 交付保障 + 上下文工程 + Result 汇总。

**必须实现的机制**：
1. **工具循环**：`python(code)` → Repl 执行 → 文本 + 截图（vision 开启时）回传；`finish(result, success)` → 校验后交付；纯文本回复在输出为 str 时直接作为结果
2. **预算与交付保障**：
   - `delivery_at = timeout - max(10%·timeout, min(30s, 50%·timeout))`：预算 90% 处进入 delivery-only turn
   - 进入时注入交付指令，**只保留 finish 工具**（python 从工具列表移除，模型无法再调用）
   - 占位交付检测（空串/`"..."`/纯空白）→ 一次修复轮："这不是真实结果，重新交付"；修复轮之后仍无效则按原样接受
3. **结构化输出**：`output_model` 为 pydantic 类型时，finish 的 result 按 JSON 经 TypeAdapter 校验，失败返回错误文本引导模型重交（计一次修复轮）
4. **partial 兜底**：超时/步数耗尽 → 读 `partial.json` 作为结果，status 记为 timeout/max_steps
5. **图像裁剪**：带图消息 > 20 条时一次性把旧图的 `image_url` 替换为 `[older screenshot removed]`，只保留最近 2 条——**关键取舍**：每张新图都裁会改写历史消息、破坏 provider 前缀缓存（browser-use 内部基准：705 步仅 1.6M/27.8M 缓存命中）；批量裁剪把缓存损失摊薄
6. **摘要压缩**：对话超过字符预算 75%（默认预算 90k 字符）时，用同一模型生成结构化摘要（目标/进度/关键数据/下一步）作为 checkpoint 消息替换旧历史（保留最近两组 assistant/tool 交互）；**校验压缩后确实变小，否则回滚**——压缩失败绝不能比不压缩更糟
7. **Result 模型**：status（completed/timeout/max_steps/error）、output、success、steps、duration_s、usage(input/output/requests)、cost、partial、error

**验收**（FakeLLM 全分支测试）：正常两轮完成；超时返回 partial；max_steps 触发 delivery-only 且 python 被拒绝；占位结果触发修复轮；结构化校验失败触发修复轮；裁剪/压缩单测。

### 5.5 服务层（`server.py`）

**职责**：把 Agent 变成 HTTP 服务，管理并发与记录。

**API 设计**：
```
POST /runs            {task, max_steps?, timeout?, cell_timeout?, output_model?, vision?} → {run_id}
GET  /runs/{id}       → {status, output, success, steps, duration_s, usage, cost, partial, error}
GET  /runs/{id}/files → workspace 文件列表（结果文件下载）
GET  /runs            → 运行记录列表（分页）
GET  /health          → 存活检查
```

**必须实现的机制**：
- 并发信号量（2C4G 机器建议 2 并发），超限返回 429
- 每个 run：独立 workspace 目录 + 独立 Chromium 标签页，结束即关标签页释放内存
- SQLite 落库运行记录（status/steps/usage/cost/耗时/时间戳），workspace 保留 N 天自动清理（默认 7 天）
- 密钥只进服务进程环境变量（`LLM_API_KEY`），**绝不进 worker 环境变量**（复现 browser-use 的环境白名单思想）

**验收**：提交任务 → 轮询拿结果 → 文件可下载；两个并发任务互不干扰；重启服务后历史记录仍在。

### 5.6 部署层（`Dockerfile` + `docker-compose.yml`）

见第 7 节。

---

## 6. 里程碑计划

> 节奏按个人业余时间估算，每期末尾是硬性验收，验收不通过不进下一期。
> 开发环境：本机 Windows（uv + VS Code）；部署环境：个人 Linux 服务器。

### M0 项目骨架（1-2 天）
- **内容**：仓库初始化、pyproject（依赖 ≤8 个）、目录结构、pytest + FakeLLM 空循环跑通、README 骨架
- **验收**：`uv run pytest` 全绿（含一个 FakeLLM 冒烟测试）；git 首次提交
- **验收回填（2026-11-30，DONE）**：pyproject 8 生产依赖锁定，FakeLLM + Agent 空循环 7 项测试全绿，ruff 零告警。

### M1 REPL 执行引擎（4-5 天，最硬核，放最前）
- **内容**：`repl.py` 全部机制（5.3 节 7 条）
- **参考源码**：`browser_use/repl/session.py`（Repl 类、_kill_tree、_job_for）、`browser_use/repl/worker.py`（main、输出泵）
- **验收**：5.3 节 4 条回归测试全绿；本机 Windows 与服务器 Linux 双平台通过（跨平台 kill tree 是复现点）
- **验收回填（2026-12-28，DONE）**：完成 loopback TCP + HMAC token、环境白名单、Windows Job Object / POSIX killpg 进程树清理、dup2 输出落盘与 12k 截断、原子 checkpoint + partial.json、父死自杀线程；本机 Windows 自动化回归（11 项全绿）与手动测试通过，Linux 待 M5 容器部署补测。

### M2 CDP 驱动（3-4 天）
- **内容**：`cdp.py` 全部机制（5.2 节）
- **验收**：data: URL 集成测试全绿；screenshot 降采样测试通过
- **验收回填（2026-12-28，DONE）**：完成无头 Chrome/Chromium 启动与标签页管理、websockets 裸 CDP 客户端（id/Future 并发配对、断连唤醒）、9 个页面 helpers（含 Pillow 2048px 截图降采样）及 REPL 同步桥接；7 项 data: URL 集成测试（含 REPL 超时重启后浏览器状态存活验证）全绿。

### M3 Agent 主循环（4-5 天）
- **内容**：`agent.py` 的 1-4 条（工具循环、预算、交付保障、partial 兜底）+ 自写系统提示词
- **参考源码**：`browser_use/agent/loop.py`（Session、python、delivery_at、check_delivery）、`browser_use/agent/prompt.py`
- **验收**：5.4 节 FakeLLM 全分支测试全绿；FakeLLM 驱动真实 REPL 完成一次端到端假任务
- **验收回填（2026-12-29，DONE）**：完成 `OpenAIClient`（OpenAI 兼容协议 + 429/5xx/超时单次重试 + `Retry-After` 10s 封顶 + token 成本核算）、自写 `SYSTEM_PROMPT` 与完整 `AgentLoop`（`Repl` 接线、`vision` 开关、`delivery_at`/`max_steps` delivery-only 禁 `python`、占位与 `TypeAdapter` 一次修复轮、`partial.json` 兜底）；8 项 `MockTransport` LLM 单测 + 14 项 Agent 全分支测试（全量 40 项）全绿，ruff 零告警。

### M4 上下文工程（3-4 天）
- **内容**：`agent.py` 的 5-6 条（图像裁剪、摘要压缩 + 回滚）
- **参考源码**：`browser_use/agent/loop.py`（_prune_images、_compact）
- **验收**：裁剪/压缩/回滚三个单测全绿
- **验收回填（2026-12-30，DONE）**：完成图像批量裁剪（阈值 20 保留 2，附前缀缓存取舍注释）、客户端摘要压缩（90k 字符预算 75% 触发，保留最近 2 组完整 assistant/tool 交互）与压缩变大/空摘要/异常自动回滚校验；新增 9 项单测与主循环集成测试，全量 49 项测试全绿，ruff 零告警。

### M5 服务化 + 服务器部署（4-5 天）
- **内容**：`server.py`、SQLite、Dockerfile/compose、服务器部署脚本、真实任务冒烟
- **验收**：**服务器上完成 1 个真实任务**（如：抓取某公开列表页数据 → 输出 JSON 文件），全程记录 steps/usage/cost 三个数据
- **验收回填（2026-12-30，M5-1~M5-6 DONE；M5-7/M5-8 待服务器补验）**：完成 `server.py`（FastAPI 路由、`aiosqlite` WAL 持久化、`RunManager` 2 并发限流返回 429 与每任务独立 workspace/标签页隔离、API Key 隔离）、`Dockerfile`/`docker-compose.yml`/`.env.example`/`.dockerignore` 与 `scripts/smoke.py`；新增 6 项零付费集成测试，全量 55 项测试全绿，ruff 零告警。服务器容器启动与真实任务冒烟待 Linux 服务器就绪后补验，不阻塞 M5b。

### M5b 前端 Web UI（1-2 天，ADR-010）
- **内容**：纯静态 `static/index.html`、`style.css`、`app.js` 开发者控制台（任务提交、自动轮询、KPI 卡片、输出复制、文件下载与截图预览、分页历史）+ FastAPI `StaticFiles` 挂载
- **验收**：网页可提交任务、轮询状态、查看历史与工作区文件，不遮挡 API 路由
- **验收回填（2026-12-31，DONE）**：完成零框架、零 CDN 依赖的静态控制台页面与 `server.py` 静态路由挂载（`Dockerfile` 与 wheel 自动打包 `static/`）；新增静态页面与 API 不遮挡集成测试，全量 56 项测试全绿，ruff 零告警，本机联调通过。

### M6 打磨与评测（可选，1-2 周）
- **内容**：judge 判定（二期）、结构化输出样例、5-10 个真实任务的成功率/成本记录、README 与项目书回填
- **验收**：产出可写进简历的指标段落（自测数据，注明测试集规模）
- **验收回填（2026-12-31，DONE）**：完成 workspace 7 天过期自动清理（`cleanup_expired_workspaces` + `RunManager` 启动/周期清理 + `scripts/cleanup.py`）、独立 LLM-as-a-Judge 裁判（`judge.py`）、`scripts/eval_bench.py` 6 任务真实评测（`deepseek-chat`），并完成结构化输出契约优化（`_inline_json_schema()` 展平嵌入 `finish` Tool Schema + `prompt.py` 补强 + Pydantic `output_model`）：严格结构化规则通过率由 v1 `1/6 (16.7%)` 提升至 v2 `6/6 (100.0%)`，平均耗时 `36.6s → 25.6s`（-30.1%），输出 Token `-11.6%`，总成本 `$0.04874`；定稿 `README.md`（差异表 + 安全声明 + v1/v2 评测表）。全量 65 项测试全绿，ruff 零告警。

---

## 7. 部署方案

### 7.1 服务器选型

| 配置 | 说明 |
|---|---|
| 最低 2C4G（推荐 4C8G） | 无头 Chromium 每个标签页约 300-500MB 内存；2 并发任务需 4G 起 |
| 系统盘 40G | Docker 镜像 + Chromium + workspace |
| 国内轻量云即可 | 单容器部署，无需公网带宽冗余 |

### 7.2 Docker 要点

- 基础镜像 `python:3.12-slim`，`apt` 安装 chromium + 依赖库
- **容器内以非 root 用户运行服务**；Chromium 在容器内需 `--no-sandbox`（容器内 root 场景的已知取舍，配合下述资源限制使用）
- `shm_size: 1g`（Chromium 对共享内存的硬需求，默认 64M 必挂）
- 资源限制：`--memory`、`--pids-limit 512`、日志 rotate
- 端口只暴露 FastAPI 的 8000；CDP 端口仅容器内 127.0.0.1 可见
- 密钥经 `.env` 传入，不进镜像、不进 git

### 7.3 安全与隔离边界（诚实声明 + 分层防护）

模型生成的代码会真实执行，**运行时护栏不保证安全**，安全靠部署层：

| 层 | 措施 |
|---|---|
| 容器层 | 服务整体跑在容器内，非 root、内存/pid 限制、定期重建镜像 |
| 运行层 | 每个任务独立 workspace、步数/时间双预算、cell 超时 kill 进程树 |
| 密钥层 | API key 只进服务进程环境变量，worker 环境白名单 |
| 网络层 | 默认允许出网（任务需要）；二期可选域名白名单（复现 domains.py） |
| 数据层 | 服务器上不放敏感文件；workspace 7 天自动清理 |

### 7.4 运维（轻量）

- uvicorn 由 compose `restart: unless-stopped` 托管
- 日志：服务日志 + 每任务 SQLite 记录双层；错误必含 run_id
- 健康检查：`/health` 附带 Chromium 存活探测
- 维护脚本：`scripts/cleanup.py`（过期 workspace 清理）、`scripts/smoke.py`（真实任务冒烟）

---

## 8. 成本估算（量级参考，以官网实时价为准）

| 项目 | 量级 |
|---|---|
| 服务器 | 轻量云 2C4G 约 ¥30-100/月 |
| LLM API | 开发期用免费额度（GLM-Flash）；正式期 DeepSeek/Qwen 量级约 ¥1-10/百万 token，一个典型任务几千~几万 token → **单任务约几分钱** |
| 本地模型（可选） | Ollama 免 API 费，但服务器内存需 ≥16G |
| 总计 | 常规使用 **¥50 以内/月** |

**省钱纪律**（也是工程质量）：任务设预算上限；调试用 FakeLLM 而不是真 API；上线前每改一处都先跑测试。

---

## 9. 测试与验收策略

| 层 | 手段 | 覆盖 |
|---|---|---|
| 单元 | 纯函数单测 | 图像裁剪、压缩回滚、URL/JSON 处理、结果模型 |
| 集成（零付费） | FakeLLM + 真实 REPL worker | 主循环全分支：交付修复、预算触发、超时恢复 |
| 集成（本地） | FakeLLM + 真实 Chromium（data: URL） | CDP helpers、截图管线 |
| 端到端（付费，少量） | 真实 LLM + 真实网页 | 每里程碑最多 1-2 次，记录数据 |
| 环境隔离 | 测试环境变量指向死端口/空 key（复现 browser-use conftest 思想） | 测试永不碰真实 API 与真实浏览器配置 |

---

## 10. 风险与对策

| 风险 | 影响 | 对策 |
|---|---|---|
| 模型生成代码的安全问题 | 高（理论上） | 容器隔离 + 资源限制 + 服务器无敏感数据；明示"护栏非沙箱" |
| 反爬/验证码 | 任务失败 | 任务范围收窄（公开页面优先）；结果如实上报失败原因 |
| 上下文成本失控 | 账单超支 | 字符预算 + 裁剪/压缩 + 单任务 token 上限；fake 模型开发 |
| Chromium 内存泄漏/僵死 | 服务不可用 | 每任务独立标签页 + 结束即关；`/health` 探测 + 定期重启容器 |
| 供应商限流/波动 | 任务失败 | 瞬时重试 + 状态如实落库；换模型走配置 |
| 服务器被入侵（通过任务注入） | 高 | 上述全部；服务器单独账户、最小权限、定期重建 |

---

## 11. 参考资料：browser-use 源码阅读地图

> 复现期间对照阅读，建议按里程碑顺序。行号基于 v1.0.10 checkout。

| 主题 | 文件与行号 | 对应里程碑 |
|---|---|---|
| 整体架构与规约 | `CLAUDE.md`（全文） | M0 |
| REPL 父进程：Repl 类、超时重启语义 | `browser_use/repl/session.py`：Repl :304、_kill_tree :222、_job_for :261、call :470 | M1 |
| REPL worker：命名空间、输出落盘、checkpoint | `browser_use/repl/worker.py`：_install :495、checkpoint :743、_pump :1104、main :1223 | M1 |
| Agent 循环：Session、python 工具、预算 | `browser_use/agent/loop.py`：Session :128、python :176、delivery_at :158、BrowserLoop :427 | M3 |
| 交付保障 | `browser_use/agent/loop.py`：check_delivery :253、check_split_delivery :227 | M3 |
| 图像裁剪与提示缓存取舍 | `browser_use/agent/loop.py`：PRUNE_IMAGES_AT :87、_prune_images :1056 | M4 |
| 客户端压缩与回滚 | `browser_use/agent/loop.py`：Compaction :773、_compact :977、_projected :837 | M4 |
| 系统提示词思路 | `browser_use/agent/prompt.py`（全文 84 行） | M3 |
| 模型层兼容性处理 | `browser_use/llm/__init__.py`：ChatOpenAI :285、compatible_profile :123、preflight :474 | M3 |
| 测试体系 | `tests/ci/conftest.py`：script() :130、环境隔离 :19-40 | M0 起 |
| 设计取舍历史 | `MIGRATING.md`（0.x→1.0 的每个 removed 项都是一次取舍） | 通读 |

---

## 12. 时间线总览

| 里程碑 | 时长 | 累计 | 出口标准 |
|---|---|---|---|
| M0 骨架 | 1-2 天 | 第 1 周 | pytest 绿 + 首次提交 |
| M1 REPL 引擎 | 4-5 天 | 第 1-2 周 | 超时恢复双平台测试绿 |
| M2 CDP 驱动 | 3-4 天 | 第 2 周 | data: URL 集成测试绿 |
| M3 Agent 主循环 | 4-5 天 | 第 2-3 周 | FakeLLM 全分支绿 |
| M4 上下文工程 | 3-4 天 | 第 3-4 周 | 裁剪/压缩/回滚单测绿 |
| M5 服务化部署 | 4-5 天 | 第 4-5 周 | **服务器真实任务跑通** |
| M6 打磨（可选） | 1-2 周 | 第 5-6 周 | 评测数据 + README 定稿 |

预计 **5 周**（业余节奏）达到"服务器上跑通真实任务"的完整闭环。

---

## 附：完成定义（Definition of Done）

项目宣称"完成"时，以下各项全部为真：

1. `pytest` 全绿（FakeLLM + 真实 Chromium，零付费 API 调用）
2. 服务器上 1 个真实任务端到端跑通，steps/usage/cost 有记录
3. REPL 超时恢复在 Windows 与 Linux 双平台通过
4. Docker 单容器可一键重建，重启服务历史记录不丢
5. README 写明：架构参考 browser-use（MIT）、实现差异表、安全边界声明
6. 本文件每个里程碑的验收结果已回填

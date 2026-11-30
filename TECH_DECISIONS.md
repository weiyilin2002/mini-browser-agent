# TECH_DECISIONS.md — 技术选型、技术决策与变更记录

> 版本：v1.0 | 创建日期：2026-11-30 | 更新日期：2026-11-30
> 每条决策记录采用 ADR (Architecture Decision Record) 格式

---

## ADR-001：复现路线 — 完全从零开发

**日期**：2026-11-30 | **状态**：已决定 | **决策者**：AI Architect

### 背景

需要从 browser-use 1.0 复现核心执行管线，有三种路线可选：
- A. 基于 browser-use 直接复现（pip install）
- B. 基于 browser-use fork 后二次开发（裁剪）
- C. 完全从零开发（以源码为架构参考）

### 决策

采用 **方案 C — 完全从零开发**。

### 理由

1. 项目核心目标："每一行代码都是自己的，经得起面试追问" → 方案 A 直接否决
2. browser-use 深度依赖 pydantic-ai（agent 循环引擎）和 browser-harness（CDP daemon），这两个包是骨架 → 裁剪它们等于重写，不裁剪则违背轻量化原则 → 方案 B 否决
3. 方案 C 学习价值最高（⭐⭐⭐⭐⭐），技术可控性最高，依赖最少
4. 本机有 browser-use v1.0.10 源码可用作架构参考（非复制来源，而是对照验证基准）

### 影响

- 开发周期较长（~5 周业余节奏）
- 需要自写 CDP 客户端、REPL 引擎、Agent 循环等核心模块
- 依赖控制在 8 个以内，镜像小，部署成本低

---

## ADR-002：浏览器控制 — 裸 CDP（websockets 直连）

**日期**：2026-11-30 | **状态**：已决定

### 背景

浏览器控制可选 Playwright 封装或裸 CDP 协议。

### 决策

采用 **裸 CDP（websockets + CDP JSON 协议）**，不引 Playwright。

### 理由

1. PROJECT.md 明确要求："不引 Playwright（那会退化成'调用框架'）"
2. 裸 CDP 是 browser-use 的核心技术点，复现价值所在
3. websockets 库 + CDP JSON 协议是成熟方案，browser-use 本身也这么做
4. 避免 Playwright 的重型依赖（Node.js 运行时、浏览器驱动下载）

### 影响

- 需要自行实现 CDP 命令发送/接收配对、页面 helpers
- 代码量增加但技术深度提升
- 依赖减少（不需要 playwright 包）

---

## ADR-003：模型接入 — httpx + OpenAI 兼容单协议

**日期**：2026-11-30 | **状态**：已决定

### 背景

browser-use 使用 pydantic-ai-slim[openai,anthropic,google] + google-genai + genai-prices，支持多供应商但有复杂 profile 差异处理。

### 决策

采用 **httpx + OpenAI 兼容 chat-completions 单协议**，通过环境变量切换端点/模型/密钥。

### 理由

1. DeepSeek、智谱 GLM、阿里 DashScope(Qwen)、Ollama、vLLM 均提供 OpenAI 兼容端点
2. 单协议即可覆盖所有目标供应商，无需多 SDK
3. httpx 比 openai SDK 更轻更可控，避免 SDK 版本耦合
4. 成本自行按各供应商定价表计算，不依赖 genai-prices 包

### 影响

- 供应商差异通过少量开关处理（如 vision 支持差异）
- 瞬时错误重试逻辑需自写（但只需单次退避，不复杂）
- 减少依赖：不需要 pydantic-ai、google-genai、genai-prices

---

## ADR-004：Agent 循环 — 自写主循环，不用 pydantic-ai

**日期**：2026-11-30 | **状态**：已决定

### 背景

browser-use 的 Agent 循环基于 pydantic-ai 框架（Session、工具调度、交付检测等）。

### 决策

**自写 Agent 主循环**，不复用 pydantic-ai。

### 理由

1. Agent 主循环是核心复现点（工具调度、交付保障、上下文工程），不能黑盒
2. browser-use 的循环逻辑约 1391 行（loop.py），自写轻量版预计 500-800 行
3. 面试时需要能解释循环的每一步决策，依赖框架无法做到
4. pydantic-ai 引入大量传递依赖，违背 ≤8 依赖约束

### 影响

- 需要自行实现：工具循环、delivery-only turn、占位修复、partial 兜底、图像裁剪、摘要压缩
- FakeLLM 测试双胞胎需要与自写循环接口一致
- 代码可控性最高，但开发量增加

---

## ADR-005：CDP daemon — 不用 browser-harness，自研轻量客户端

**日期**：2026-11-30 | **状态**：已决定

### 背景

browser-use 使用 browser-harness 包（CDP daemon、浏览器 helpers、连接共享、下载管理）。

### 决策

**不用 browser-harness，自研轻量 CDP 客户端**（websockets 直连）。

### 理由

1. browser-harness 的核心价值是连接共享（多任务复用一个浏览器连接），单人服务不需要
2. 单人服务直接连接更轻，减少一层进程间通信
3. browser-harness 引入 cdp-use、fetch-use 等传递依赖
4. 自研 CDP 客户端只需实现：启动 Chromium、WS 连接、id 配对、~8 个 helpers

### 影响

- 失去 daemon 的连接共享能力（单人服务不需要）
- 需要自行管理 Chromium 生命周期（启动/关闭标签页）
- 代码更直接，调试更容易

---

## ADR-006：数据库 — aiosqlite

**日期**：2026-11-30 | **状态**：已决定

### 背景

PROJECT.md 提到 "SQLite（aiosqlite 或同步+线程）"，未明确选择。

### 决策

采用 **aiosqlite**（全异步）。

### 理由

1. FastAPI 是 asyncio 原生，全异步保持一致性
2. 避免同步 sqlite3 + run_in_executor 的线程池复杂性
3. aiosqlite 是轻量包，不引入额外运行时依赖
4. 单用户服务并发低（2 并发），aiosqlite 性能足够

### 影响

- 需要熟悉 aiosqlite 的连接管理（每次操作需 async with）
- WAL 模式可提升并发读性能

---

## ADR-007：测试策略 — FakeLLM 脚本回放，零付费 API

**日期**：2026-11-30 | **状态**：已决定

### 背景

browser-use 的测试体系核心是 FunctionModel 脚本模型 + 真实无头 Chrome，零付费 API 调用。

### 决策

采用 **FakeLLM 脚本回放 + 真实 Chromium（data: URL）** 的测试策略。

### 理由

1. 零付费 API 是开发期省钱纪律，也是确定性测试的基础
2. FakeLLM 按脚本顺序回放 tool_calls，可以精确测试 Agent 循环的每个分支
3. data: URL 页面零网络依赖，CDP helpers 测试不依赖外部网站
4. 环境隔离：测试环境变量指向死端口/空 key，永不碰真实 API

### 影响

- FakeLLM 需要与 LLMClient 接口完全一致（测试双胞胎）
- 端到端测试需少量真实 LLM 调用（每里程碑最多 1-2 次）
- 测试覆盖率高，CI 成本为零

---

## ADR-008：Docker 基础镜像 — python:3.12-slim

**日期**：2026-11-30 | **状态**：已决定

### 背景

PROJECT.md 指定 `python:3.12-slim`，但 pyproject 要求 `>=3.11`。

### 决策

采用 **python:3.12-slim** 作为 Docker 基础镜像，pyproject 收窄为 `>=3.12`。

### 理由

1. Python 3.12 性能优于 3.11（CPython 优化）
2. slim 变体镜像更小，构建更快
3. 统一版本避免开发/部署环境差异

### 影响

- 需在 Dockerfile 中 `apt-get install -y chromium` + 相关 lib 依赖
- 容器内 Chromium 需 `--no-sandbox`（非 root + 容器隔离下的已知取舍）
- `shm_size: 1g` 是 Chromium 共享内存硬需求

---

## ADR-009：vision 支持 — 运行时开关

**日期**：2026-11-30 | **状态**：已决定

### 背景

多数低价模型（DeepSeek、GLM-Flash）不支持图片输入，但 Qwen-VL 等支持。

### 决策

将 **vision 做成运行时参数**（POST /runs 的 vision 字段），关掉时截图仅落盘不发给模型。

### 理由

1. 灵活适配不同模型能力
2. 关闭 vision 时 token 消耗显著降低（截图占大量 token）
3. 开发期用不支持 vision 的低价模型，降低成本

### 影响

- Agent 循环需根据 vision 开关决定是否将截图放入消息
- 截图始终落盘（workspace），无论是否发给模型

---

## ADR-010：前端 Web UI — 最小静态页面

**日期**：2026-11-30 | **状态**：已决定（用户确认）

### 背景

用户最终目标提到"提供可以公开访问的 Web Demo 或 API 接口"。PROJECT.md 非目标中未提前端。

### 决策

采用 **方案 B — 增加最小前端页面**（纯静态 HTML/CSS/JS，不需要前端框架）。

### 实现方案

- 纯静态单页：`index.html` + `style.css` + `app.js`，由 FastAPI 静态文件服务
- 功能：任务提交表单（task 文本框 + max_steps/timeout/vision 参数）→ 轮询结果 → 展示 Result
- 历史记录列表（GET /runs 分页）
- 无需前端框架（React/Vue 等），vanilla JS + fetch API 即可
- 可选引入 Alpine.js（~15KB CDN）增加轻量响应式

### 理由

1. 用户明确确认需要前端
2. 对面试展示更友好——面试官打开网页即可体验
3. 纯静态文件由 FastAPI 托管，无需额外服务、无需 Node.js 构建工具链
4. 不增加生产依赖（静态文件不打包不编译）

### 影响

- 新增里程碑 M5b（1-2 天），位于 M5（API 可用）和 M6（打磨）之间
- FastAPI 增加静态文件路由（`StaticFiles`）
- 工程目录新增 `src/mini_browser_agent/static/` 目录
- 不增加任何 pip 依赖

---

## 技术栈总览

| 领域 | 选择 | ADR |
|---|---|---|
| 语言 | Python 3.12 | ADR-008 |
| 包管理 | uv 0.9.x | — |
| HTTP 客户端 | httpx | ADR-003 |
| WebSocket | websockets | ADR-002 |
| 图片处理 | Pillow | — |
| 数据校验 | pydantic 2.x | — |
| Web 框架 | FastAPI + uvicorn | — |
| 数据库 | aiosqlite | ADR-006 |
| 环境配置 | python-dotenv | — |
| 测试 | pytest + pytest-asyncio | ADR-007 |
| 代码风格 | ruff | — |
| 容器 | Docker + docker-compose | ADR-008 |
| 浏览器 | Chromium headless (apt) | ADR-002 |
| 前端 | 纯静态 HTML/CSS/JS（无框架） | ADR-010 |
| Agent 循环 | 自写 | ADR-004 |
| CDP 客户端 | 自研轻量 | ADR-005 |
| 模型接入 | httpx + OpenAI 兼容 | ADR-003 |

**生产依赖：8 个**（httpx、websockets、Pillow、pydantic、fastapi、uvicorn、aiosqlite、python-dotenv）

---

## 变更记录

| 日期 | 变更内容 | 关联 ADR |
|---|---|---|
| 2026-11-30 | 初始化 TECH_DECISIONS.md，记录 10 条技术决策 | ADR-001 ~ ADR-010 |
| 2026-11-30 | ADR-010 状态更新：用户确认需要前端 Web UI，改为方案 B（最小静态页面） | ADR-010 |
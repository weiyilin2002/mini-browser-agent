# mini-browser-agent

> 独立从零轻量复现 [browser-use](https://github.com/browser-use/browser-use) 1.0 核心执行管线：持久 Python REPL + 裸 CDP 驱动无头 Chromium + Agent 主循环与上下文工程 + FastAPI 服务化 + 纯静态控制台 + Docker 单容器部署。  
> 代码与提示词 100% 独立实现；架构参考来源：`browser-use` v1.0.10（MIT License）。

---

## 核心链路

```text
Task → AgentLoop (OpenAI 兼容 LLM 工具调用)
     → 持久 REPL 子进程 (loopback TCP + HMAC token + 进程树超时回收)
     → 裸 CDP WebSocket 直连无头 Chromium (9 个同步 helpers)
     → 文本 + 截图回传模型 (vision 运行时开关 / 批量裁剪 / 摘要压缩回滚)
     → finish() 交付校验 (占位/Schema 修复轮 + partial.json 兜底)
     → Judge 运行后复核 (可选 LLM-as-a-Judge)
     → FastAPI + aiosqlite (WAL) + 纯静态 Web UI → Docker 单容器部署
```

**两大设计原则**：
1. **状态在浏览器和文件里，不在 Python 进程里**：REPL worker 超时被 kill 重启后，浏览器标签页、workspace 文件、`checkpoint` 与 `partial.json` 全部存活。
2. **护栏而非沙箱**：模型生成的代码会真实执行，超时隔离只防“挂死”，安全隔离依赖容器部署层与密钥白名单。

---

## 模块总览

| 模块 | 文件 | 职责 |
|---|---|---|
| 数据模型 | `src/mini_browser_agent/models.py` | `Usage`、`ToolCall`、`ChatResponse`、`RunStatus`、`Result`、`CellResult` |
| 环境配置 | `src/mini_browser_agent/config.py` | `LLMConfig`（含 token 成本预设表）、`ServerConfig` |
| LLM 客户端 | `src/mini_browser_agent/llm.py` | `LLMClient` 接口 + `OpenAIClient`（`httpx` 单协议、429/5xx/超时单次重试 + `Retry-After` 10s 封顶） |
| CDP 驱动 | `src/mini_browser_agent/cdp.py` | `HeadlessBrowser`（标签页管理）、`CDPClient`（id/Future 配对）、`CDPPage`、9 个同步 REPL helpers、Pillow 2048px 降采样 |
| REPL 引擎 | `src/mini_browser_agent/repl.py` | loopback TCP + HMAC 认证、环境白名单、Windows Job Object / POSIX `killpg`、dup2 输出落盘（12k 截断）、原子 `checkpoint` + `partial.json`、父死自杀 |
| 系统提示词 | `src/mini_browser_agent/prompt.py` | REPL 规约、证据纪律、交付保障与摘要压缩提示词 |
| Agent 主循环 | `src/mini_browser_agent/agent.py` | `python`/`finish` 循环、`delivery_at` delivery-only turn、一次修复轮、`TypeAdapter` 结构化校验、批量图像裁剪、摘要压缩与回滚 |
| 运行后裁判 | `src/mini_browser_agent/judge.py` | 独立 LLM-as-a-Judge 审计（Pydantic `JudgeVerdict`，可选视觉截图复核） |
| 服务层 | `src/mini_browser_agent/server.py` | FastAPI + `aiosqlite` WAL 持久化、`RunManager`（并发限流 `429`、每任务独立 workspace 与标签页、自动过期清理）、文件下载防路径穿越、`/health` |
| 前端控制台 | `src/mini_browser_agent/static/` | 纯静态 `index.html` + `style.css` + `app.js`（零框架、零 CDN、防 XSS） |
| 运维与评测 | `scripts/` | `smoke.py`（端到端冒烟）、`cleanup.py`（过期 workspace 清理）、`eval_bench.py`（真实任务基准评测） |

生产依赖严格控制在 **8 个**：`httpx`、`websockets`、`Pillow`、`pydantic`、`fastapi`、`uvicorn`、`aiosqlite`、`python-dotenv`。

---

## 与 browser-use 1.0 实现差异表

| 维度 | browser-use v1.0.10 | mini-browser-agent | 取舍理由 |
|---|---|---|---|
| Agent 循环引擎 | `pydantic-ai` | 自写 `AgentLoop` | 核心控制流全部透明可控，零黑盒依赖 |
| 浏览器通信 | `browser-harness` 守护进程 | 自研 `websockets` 裸 CDP 直连 | 单人服务无需跨进程共享连接 daemon |
| 模型接入 | 多供应商 SDK + `genai-prices` | `httpx` + OpenAI 兼容单协议 + 预设价表 | 一套协议覆盖 DeepSeek / GLM / Qwen / Ollama / vLLM |
| 视觉输入 | 默认多模态 | 运行时 `vision` 开关 | 低价文本模型可关闭，截图仍落盘供下载/预览 |
| 上下文工程 | 批量图像裁剪 + 服务端/客户端压缩 | 批量图像裁剪（>20 留 2）+ 客户端摘要压缩（90k×75%）+ 回滚校验 | 复现前缀缓存取舍，不依赖 OpenAI Responses |
| 服务与前端 | 库/CLI 为主 | FastAPI + `aiosqlite` + 纯静态控制台 + Docker 单容器 | 面向个人部署与浏览器直访体验 |
| 域名白名单 / 遥测 | `domains.py` / PostHog | 裁剪 PostHog，保留本地 SQLite 记录 | 轻量化单人服务 |

---

## 快速开始

### 1. 本地开发与零付费测试

```bash
# 安装依赖（含 pytest / pytest-asyncio / ruff）
uv sync --extra dev

# 运行全量自动化测试（FakeLLM + MockTransport + ASGITransport + 本地无头 Chromium data: URL）
uv run pytest -v

# 代码风格检查
uv run ruff check .
```

### 2. 配置环境变量并启动 Web 服务

```bash
cp .env.example .env
# 编辑 .env，填入 OpenAI 兼容接口的 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL

# 启动 FastAPI 服务 + 静态 Web UI
uv run uvicorn mini_browser_agent.server:app --host 127.0.0.1 --port 8000
```

启动后访问：
- **Web 控制台**：`http://127.0.0.1:8000/`（任务提交、自动轮询、KPI 卡片、文件下载/截图预览、分页历史）
- **API 文档**：`http://127.0.0.1:8000/docs`
- **健康检查**：`http://127.0.0.1:8000/health`

### 3. Docker 单容器部署

```bash
cp .env.example .env   # 填入 LLM_API_KEY 等配置
docker compose up -d --build
```

`docker-compose.yml` 已配置非 root 用户运行、`shm_size: 1g`（Chromium 硬需求）、`mem_limit: 3g`、`pids_limit: 512`、日志轮转以及 `workspaces/` + `data/`（SQLite WAL 目录挂载）持久化。

### 4. 运维与评测脚本

```bash
# 对运行中服务提交冒烟任务并打印用量/成本/文件清单
uv run python scripts/smoke.py --base-url http://127.0.0.1:8000

# 清理过期 workspace（默认 7 天，支持 --dry-run）
uv run python scripts/cleanup.py --dry-run
uv run python scripts/cleanup.py

# 运行 6 个公开网页真实任务基准评测（含确定性规则校验 + LLM-as-a-Judge 复核）
uv run python scripts/eval_bench.py --out eval_results.json
```

---

## 真实任务评测结果（M6-3：v1 vs v2 契约化优化对比）

- **评测日期**：2026-12-31
- **模型**：`deepseek-chat`（`vision=False`，`max_steps=15`，`timeout=120s`）
- **任务集规模**：6 个公开沙盒网页任务（涵盖基础信息提取、列表抓取、翻页点击、Python 排序、分类跳转与段落统计）

### 优化前后对比

| 指标 | v1（未传 `output_model` / 无 Tool Schema） | v2（`_inline_json_schema` + Pydantic `output_model` + Prompt 补强） | 变化 |
|---|---:|---:|---|
| 自报成功率 | `6/6`（100.0%） | `6/6`（100.0%） | 持平 |
| **严格结构化规则通过率** | `1/6`（16.7%） | **`6/6`（100.0%）** | **+83.3%** |
| Judge 复核通过率 | `6/6`（100.0%，均分 `0.99`） | `5/6`（83.3%）\* | 见下方说明 |
| 平均步数 / 平均耗时 | `6.83` 步 / `36.6s` | `7.17` 步 / **`25.6s`** | 耗时 **-30.1%** |
| 总 Token（in / out） | `133,328`（`125,508` / `7,820`） | `159,274`（`152,358` / **`6,916`**） | 输出 **-11.6%** |
| 总预估成本 | `$0.04249` | `$0.04874` | `+$0.00625` |

### v2 单任务明细

| Task | Status | Self OK | Rule OK（严格结构化） | Judge | Score | Steps | Time (s) | Tokens | Cost ($) |
|---|---|---|---|---|---|---|---|---|---|
| `example_basic` | completed | PASS | PASS | FAIL\* | 0.25 | 7 | 7.9 | 23691 | 0.00718 |
| `quotes_top5` | completed | PASS | PASS | PASS | 1.00 | 4 | 6.9 | 14140 | 0.00450 |
| `quotes_page2` | completed | PASS | PASS | PASS | 1.00 | 12 | 68.0 | 45321 | 0.01365 |
| `books_top5_sorted` | completed | PASS | PASS | PASS | 1.00 | 6 | 35.8 | 19219 | 0.00623 |
| `books_mystery_cat` | completed | PASS | PASS | PASS | 1.00 | 11 | 30.1 | 49341 | 0.01473 |
| `httpbin_html` | completed | PASS | PASS | PASS | 1.00 | 3 | 4.9 | 7562 | 0.00246 |

**实测洞察**：
- **为何 v1 → v2 严格结构化通过率从 16.7% 升至 100%**：v1 未启用 `output_model` 且 `finish` 工具未嵌入 JSON Schema，模型在 4 个任务里把合法 JSON 包裹在解释性文字中；v2 升级为展平后的内联 Tool Schema（`_inline_json_schema()` 处理 Pydantic `#/$defs/$ref`）+ `TypeAdapter` 校验/修复轮 + 交付指令补强后，6/6 全部输出纯净强类型结构化对象，同时平均耗时下降 30%。
- **\* 关于 v2 `example_basic` 的 Judge 误判（False Negative）**：当前 `example.com` 页面已无 `<h1>`，Agent 交叉验证后如实返回 `"h1": null`（v1 中附带文字说明时 Judge 判 `0.95 PASS`）；v2 去掉解释文字后，离线文本 Judge 无法读取 `cells/` 观测证据或访问实时页面，误用训练记忆认为 `example.com` 必有 `<h1>` 而误判 `0.25 FAIL`。这提示后续可将精简的页面观测快照一并注入 Judge 上下文。

---

## 安全与隔离边界声明

模型生成的代码会在 REPL 子进程中真实执行。**运行时护栏不保证绝对安全，安全边界依赖部署层**：

| 层级 | 防护措施 |
|---|---|
| 容器层 | 非 root 用户运行、`shm_size: 1g`、`mem_limit`、`pids_limit: 512`、定期重建镜像 |
| 运行层 | 每任务独立 workspace 与 Chromium 标签页、步数/时间双预算、cell 超时 kill 整棵进程树 |
| 密钥层 | `LLM_API_KEY` 仅进父进程环境变量；`worker_env()` 白名单剥离凭证类变量 |
| 服务层 | 并发上限（默认 2，满额 `429`）；文件下载严格防御 `../`、URL 编码与绝对路径穿越 |
| 数据层 | 仅挂载所需数据目录；`workspace_retention_days`（默认 7 天）自动过期清理 |

请勿在无隔离的宿主机环境或存有敏感数据的机器上直接对公网开放本服务。

---

## 测试体系

- **零付费确定性测试**：`tests/` 共 **66 项**自动化测试（`filterwarnings = ["error"]`），覆盖：
  - `test_repl.py`（11）：状态持久、loopback token 认证、环境白名单、超时恢复、孙进程清理、输出截断、原子 checkpoint、父死自杀、`show_image` 降采样
  - `test_cdp.py`（7）：`data:` URL 真实无头 Chromium 集成测试与超时重启后浏览器状态存活
  - `test_llm.py`（8）：`MockTransport` 测试工具调用解析、视觉模型切换、429/5xx/超时重试与 `Retry-After` 封顶
  - `test_agent.py`（15）：主循环全分支（`delivery_at`、delivery-only 禁 `python`、占位/Schema 修复轮、内联 Tool Schema 展平、`partial.json` 兜底）
  - `test_context.py`（9）：批量图像裁剪（>20 留 2）、摘要压缩与变大/空摘要/异常回滚
  - `test_server.py`（8）：`ASGITransport` 并发隔离、`429`、SQLite 重启持久、分页、终态删除与运行中 `409`、路径穿越防护、API Key 隔离、静态 Web UI
  - `test_cleanup.py`（4）：过期清理、活跃保护、嵌套文件 mtime 判定、`RunManager` 启动触发
  - `test_judge.py`（4）：Judge JSON/围栏解析、workspace 证据摘要、vision 开关、异常降级

---

## 当前进度

- M0–M4、M5b 已完成归档；M5 本机部分（`M5-1`~`M5-6`）已完成，`M5-7`（服务器容器启动）与 `M5-8`（服务器真实任务冒烟 + M1 Linux 跨平台回归）待 Linux 服务器就绪后补验。详见 [TASK_TRACKER.md](TASK_TRACKER.md) 与 [CHANGELOG.md](CHANGELOG.md)。

## License

MIT — 架构设计参考 [browser-use](https://github.com/browser-use/browser-use)（MIT License）。

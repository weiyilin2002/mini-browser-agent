# CHANGELOG.md — 开发变更记录

> 本文件记录每个开发阶段的重要变化：新增功能、修复问题、架构调整、依赖变更。

---

## [M0] 项目骨架 — 2026-11-30

### 新增功能

- 初始化 `pyproject.toml`：声明 8 个生产依赖（httpx、websockets、Pillow、pydantic、fastapi、uvicorn、aiosqlite、python-dotenv）+ 3 个 dev 依赖（pytest、pytest-asyncio、ruff）
- 创建 `src/mini_browser_agent/` 包结构：
  - `__init__.py` — 包入口 + 版本号
  - `models.py` — 核心数据模型（Usage、ToolCall、ChatResponse、RunStatus、Result）
  - `llm.py` — LLMClient 抽象接口（生产实现 M3 补全）
  - `agent.py` — AgentLoop 最小骨架（可处理 finish / 纯文本，python() 待 M1 接线）
  - `prompt.py` — 系统提示词占位（M3 补全）
  - `config.py` — LLM/Server 配置（环境变量驱动）
- 创建 `tests/` 测试体系：
  - `conftest.py` — 环境隔离 fixture（死端口/空 key）+ FakeLLM 脚本回放测试双胞胎
  - `test_agent.py` — 6 个冒烟测试（finish、纯文本、usage、max_steps、python NotImplemented、消息构建）
- 创建 `README.md` 骨架、`.gitignore`

### 修复问题

- 修复 pytest-asyncio 1.5.0 的 `asyncio_default_fixture_loop_scope` 弃用警告被 `filterwarnings=error` 升级为错误的问题
- 修复 `tests/` 目录缺少 `__init__.py` 导致的相对导入失败
- 修复 ruff 告警：导入排序、未使用导入、`RunStatus(str, Enum)` → `StrEnum`

### 依赖变更

- 初始依赖锁定（`uv.lock`），共 30 个包，Python 3.14.2

### 测试结果

- `uv run pytest`：6 passed
- `uv run ruff check .`：All checks passed

### 独立验收修复（2026-11-30）

验收发现并修复 3 个问题：

1. **BUG（中高）**：`agent.py` 中 assistant 消息的 `tool_calls.function.arguments` 使用 `str(dict)` 而非 `json.dumps()`，产生 Python repr（单引号、`True`），非合法 JSON，回放给模型时会导致 API 400。已改为 `json.dumps(..., ensure_ascii=False)`，并新增回归测试 `test_assistant_tool_calls_serialized_as_json`。
2. **BUG（中）**：`FakeLLM.chat()` 保存 `messages` 的引用而非快照，AgentLoop 后续追加会污染请求记录，导致测试脆弱。已改为 `copy.deepcopy`。
3. **文档不一致（中）**：`README.md` 的 Quick Start 引用了尚未实现的 `server.py`。已标注为"M5 待实现"。

修复后：`uv run pytest` 7 passed；`uv run ruff check .` All checks passed。

---

## [M1] REPL 执行引擎 — 2026-12-28

### 新增功能

- `src/mini_browser_agent/models.py`：新增 `CellResult` 模型（`n`、`output`、`error`、`error_type`、`value`、`images`、`output_file`、`timed_out`、`restarted`、`truncated`），提供 `__getitem__` 与 `to_tool_text()`。
- `src/mini_browser_agent/repl.py`：独立实现持久 Python REPL 引擎（父进程 `Repl` + 子进程 `--worker`）：
  - 跨平台通信：loopback TCP（`127.0.0.1` 临时端口）+ HMAC 随机 token 校验，无 POSIX 专用 `pass_fds`/`socketpair`。
  - 环境白名单 `worker_env()`：剥离密钥/token 类环境变量及引导传输变量，防止泄漏进 worker `os.environ`。
  - 进程树隔离：Windows Job Object（`ctypes` 64 位安全签名 + `KILL_ON_JOB_CLOSE` + worker 自建嵌套 Job 覆盖 `.venv` 启动器场景）+ `taskkill /F /T` 兜底；POSIX `start_new_session` + `os.killpg`。
  - 超时恢复与取消清理：cell 超时或外部 `CancelledError` 时 kill 整棵进程树，下次 `call()` 自动重启 worker，并返回变量丢失但文件/浏览器存活的明确提示。
  - 输出落盘与截断：每 cell stdout/stderr（含子进程）通过 `os.dup2` + `O_APPEND | O_BINARY` 重定向至 `cells/NNNN.txt`，`line_buffering` + `write_through` 保障被杀前输出可读；发给模型的文本超过 12,000 字符自动截断并附文件路径。
  - 持久状态：`checkpoint(filename, value, partial=True)` 原子写 JSON（tmp + `os.replace`）并同步维护 `partial.json`；`cells/NNNN.txt` 编号跨 worker 重启与 `Repl` 实例连续；支持顶层 `await`、末尾表达式自动回显与 `op="eval"`。
  - 图像处理与浏览器占位：`show_image()` 基于 Pillow 校验、2048px 降采样 JPEG、单 cell 上限 4 张；预置 9 个浏览器 helper 占位并在无浏览器时抛出 `BrowserNotConnectedError`（预留 M2 `cdp.install_cdp_helpers` 挂载钩子）。
  - 父进程死亡自杀：worker 后台线程监视父进程 PID（Windows `WaitForSingleObject` / POSIX `getppid`），避免孤儿进程。
- `tests/test_repl.py`：新增 11 个回归测试，覆盖状态持久与 `-P` 防遮蔽、token 认证与无 `pass_fds` 校验、环境白名单、超时恢复与部分输出保留、孙进程清理、外部取消、子进程输出捕获与 12k 截断及连续编号、原子 `checkpoint` 与 `partial.json`、无浏览器 helper 报错、父进程异常退出自杀、`show_image` 降采样与数量上限。

### 测试结果

- `uv run pytest -v`：18 passed in 14.86s（7 个 M0 + 11 个 M1，零警告）
- `uv run ruff check .`：All checks passed!
- 用户手动测试通过（状态：`DONE`）

---

## [M2] CDP 驱动 — 2026-12-28

### 新增功能

- `src/mini_browser_agent/cdp.py`：独立实现裸 CDP 驱动与无头浏览器管理（无 Playwright / browser-harness，零新增依赖）：
  - `find_chromium_binary()`：支持 `CHROME_PATH`/`CHROMIUM_PATH`、`shutil.which` 及 Windows/macOS/Linux 常见路径自动探测。
  - `HeadlessBrowser`：`--headless=new --remote-debugging-port=<随机端口> --user-data-dir=<临时目录>` 启动无头 Chrome/Chromium，支持容器 `--no-sandbox` 自动判断、`trust_env=False` 轮询 `/json/list`、独立标签页 `new_tab`/`list_tabs`/`close_tab`、`close()` 杀进程树并清理临时目录。
  - `CDPClient`：基于 `websockets.asyncio.client.connect`（`max_size=64 MiB`），实现 `id` 递增 + `asyncio.Future` 并发配对、默认 30s 请求超时、协议错误转 `CDPError`、断连时统一唤醒所有挂起请求及可选事件监听。
  - `CDPPage`：实现 `goto`（`readyState` 轮询等待）、`js`（`returnByValue` + `awaitPromise` + 异常转 `JSExecutionError`）、`page_info`、`ax_tree`（跳过 `ignored`/噪声节点并保持子节点遍历）、`click`、`type_text`、`press_key`、`screenshot`（Pillow 校验 + 最长边 2048px 降采样 JPEG + 落盘 `screenshots/`）、`cdp` 原始命令兜底。
  - `install_cdp_helpers()`：对接 `repl.py` 预留钩子，通过 worker 主线程非运行态 `event_loop.run_until_complete()` 注入 9 个同步 browser helpers 及 `atexit` 清理。
- `tests/test_cdp.py`：新增 7 个 `data:` URL 集成测试（零外网、零付费 API），覆盖浏览器生命周期与标签页管理、CDP 并发配对/错误/断连唤醒、`goto`/`page_info`/`js`、`ax_tree` 过滤、`click`/`type_text`/`press_key`、超长页面截图降采样、以及 REPL+CDP 端到端超时重启后浏览器状态存活验证。

### 测试结果

- `uv run pytest -v`：25 passed in 19.94s（7 个 M0 + 11 个 M1 + 7 个 M2，零警告）
- `uv run ruff check .`：All checks passed!
- 阶段收尾归档完成（状态：`DONE`）

---

## [M3] Agent 主循环与 LLM 客户端 — 2026-12-29

### 新增功能

- `src/mini_browser_agent/config.py`：`LLMConfig` 新增可选单价配置（`LLM_INPUT_COST_PER_1M` / `LLM_OUTPUT_COST_PER_1M` + 常见模型预设价表）与 `estimate_cost(usage)`。
- `src/mini_browser_agent/llm.py`：实现 `OpenAIClient(LLMClient)` 与 `LLMError`：
  - 基于 `httpx.AsyncClient` 调用 OpenAI 兼容 `/chat/completions`，解析 `content`、`tool_calls`（含畸形 JSON 容错）、`finish_reason`、`usage`，并在消息含 `image_url` 时自动切换 `vision_model`。
  - 瞬时故障（`408` / `429` / `5xx` / 超时 / 传输错误）单次退避重试，尊重 `Retry-After` 并封顶 `10s`；非瞬时错误（`400`/`401` 等）立即抛出 `LLMError`。
- `src/mini_browser_agent/prompt.py`：独立编写完整 `SYSTEM_PROMPT`、`DELIVERY_ONLY_PROMPT`、`PLACEHOLDER_REPAIR_PROMPT`、`SCHEMA_REPAIR_PROMPT` 与 `build_system_prompt(output_schema)`。
- `src/mini_browser_agent/agent.py`：补全 `AgentLoop` 核心逻辑：
  - `python(code)` 接入持久 `Repl.call()`（按剩余时间预算裁剪单步超时），`vision=True` 附带 `image_url` 多模态观察消息，`vision=False` 仅回传文本提示。
  - 按 `delivery_at = timeout - max(10%·timeout, min(30s, 50%·timeout))` 或 `max_steps` 末轮触发 **delivery-only turn**（移除 `python` 工具并拒绝执行模型强行发出的 `python` 调用）。
  - 一次修复轮：占位结果检测（空串/`...`/空白/`N/A` 等）触发一次重交，二次仍无效原样接受；`output_model` 经 `pydantic.TypeAdapter` 校验失败触发一次修复轮。
  - 超时或步数耗尽时自动读取 `partial.json` 填充 `Result.partial` 与兜底 `Result.output`；`LLMError` 收敛为 `RunStatus.ERROR` 并完整汇总 `Result`（含 `cost`）。
- `tests/test_llm.py` & `tests/test_agent.py` & `tests/conftest.py`：新增 8 个 `MockTransport` LLM 单测与 8 个 `FakeLLM` Agent 全分支测试（含驱动真实 `Repl` 端到端任务）。

### 测试结果

- `uv run pytest -v`：40 passed in 23.99s（零警告）
- `uv run ruff check .`：All checks passed!
- 阶段归档完成（状态：`DONE`），等待指令启动 M4

---

## [M4] 上下文工程 — 2026-12-30

### 新增功能

- `src/mini_browser_agent/prompt.py`：新增 `COMPACTION_SYSTEM_PROMPT`、`COMPACTION_USER_TEMPLATE`、`CHECKPOINT_MESSAGE_TEMPLATE`，引导模型将旧交互压缩为 4 段结构化摘要（目标 / 已完成进度 / 关键数据与工作区文件 / 下一步）。
- `src/mini_browser_agent/agent.py`：新增上下文工程机制并接入 `AgentLoop.run()`：
  - **图像批量裁剪（`prune_images()`）**：带图消息数 `≤ 20` 时返回 `None` 不改写历史（保护 provider 前缀缓存）；超过 `20` 条时一次性将旧 `image_url` 替换为 `[older screenshot removed]`，仅保留最新 `2` 条。代码内已注释说明与 `browser-use` 基准（705 步仅 1.6M / 27.8M 缓存命中）的缓存取舍。
  - **字符预算估计（`estimate_messages_chars()`）**：文本与工具调用按实计算，活跃图片按固定权重 `_IMAGE_CHAR_ESTIMATE=1_500` 计入，避免 base64 体积误触发文本压缩。
  - **客户端摘要压缩（`compact_messages()`）**：对话超过 `context_char_budget`（默认 `90_000`）的 `75%` 时，按完整 `assistant/tool` 交互组切分（保留 `system` 消息与最近 `2` 组完整交互，不破坏 `tool_call_id` 配对），调用同一 `client.chat(..., tools=None)` 生成 checkpoint 替换旧历史并累加摘要 token 用量。
  - **压缩回滚校验**：若摘要为空、调用抛出 `LLMError`/`TimeoutError`，或压缩后字符数 `>=` 压缩前字符数，自动回滚保留原历史。
- `tests/test_context.py`：新增 9 项单测与 `AgentLoop` 端到端集成测试（零付费 API），覆盖阈值保护、批量裁剪保留最近 2 条、摘要压缩保留最近 2 组交互、低预算/少轮跳过、摘要变大回滚、空摘要/`LLMError` 回滚及主循环自动裁剪与压缩接线。

### 测试结果

- `uv run pytest -v`：49 passed in 26.18s（M0–M3: 40 + M4: 9，零警告）
- `uv run ruff check .`：All checks passed!
- 全量测试与验收通过，归档并推送远程（状态：`DONE`）

---

## [M5] 服务化与部署配置 — 2026-12-30

### 新增功能

- `src/mini_browser_agent/server.py`：实现 FastAPI 服务层（零新增生产依赖）：
  - `RunStore`：基于 `aiosqlite` 的异步 SQLite 持久化（WAL 模式、`busy_timeout=5000`、`runs` 表含 `created_at` 倒序索引），启动时自动将异常中断遗留的 `running` 记录标记为 `error`。
  - `RunManager`：同步检查并预留并发槽位（默认 `max_concurrency=2`，满额返回 `429`）、每任务独立 `workspace_root/<run_id>/` 与独立 Chromium 标签页（结束/异常/取消必 `close_tab()`）、密钥仅留服务进程（经 `repl.worker_env()` 隔离）、优雅关闭取消并等待活跃任务。
  - `create_app(...)` 工厂函数（支持测试注入 `ServerConfig` / `llm_client_factory` / `HeadlessBrowser`）与模块级 `app`，使用 `python-dotenv` 加载 `.env`。
  - HTTP 路由：`POST /runs`（`202` 异步提交）、`GET /runs`（`limit`/`offset` 倒序分页）、`GET /runs/{run_id}`（`404` 保护）、`GET /runs/{run_id}/files`、`GET /runs/{run_id}/files/{file_path:path}`（严格防 `../` / URL 编码 / 绝对路径穿越）、`GET /health`（附带 Chromium 存活探测）。
- 部署配置与冒烟脚本：
  - `Dockerfile`（`python:3.12-slim` + `chromium` + 非 root 用户 `appuser` + `CHROME_NO_SANDBOX=1` + `HEALTHCHECK`）
  - `docker-compose.yml`（`shm_size: "1g"`、`mem_limit: "3g"`、`pids_limit: 512`、目录挂载 `workspaces/` 与 `data/` 以保留 SQLite WAL 文件、日志轮转）
  - `.env.example`、`.dockerignore`，并在 `.gitignore` 补充 `data/`
  - `scripts/smoke.py`（提交 → 轮询 → 打印 `status`/`steps`/`usage`/`cost`/`output`/文件清单）
- `tests/test_server.py`：新增 6 项零付费集成测试（`httpx.ASGITransport` + `FakeLLM` + 本地无头 Chromium `data:` URL），覆盖 `/health` 正常与降级、提交/轮询/文件列表下载与路径穿越防护、2 并发隔离与第 3 并发 `429` 及标签页回收、重启后 SQLite 历史保留与分页、worker 环境不含 `LLM_API_KEY`、空白任务 `422` 与 `LLMError` 清理。

### 测试结果

- `uv run pytest -v`：55 passed（M0–M4: 49 + M5: 6，零警告）
- `uv run ruff check .`：All checks passed!
- 本机人工验收通过，`M5-1`~`M5-6` 归档为 `DONE` 并回填 `PROJECT.md`

### 待补验事项

- `M5-7`（服务器容器启动实测）与 `M5-8`（服务器真实任务冒烟 + M1 Linux 跨平台回归）因本机无 Docker 且 Linux 服务器暂未就绪，保持 `TODO`，待服务器就绪后补验，不阻塞后续 M5b。

---

## [M5b] 前端 Web UI — 2026-12-31

### 新增功能

- `src/mini_browser_agent/static/index.html`（`M5b-1`）：浅色现代开发者控制台单页布局，包含顶部 `/health` 存活与并发状态徽标及 `/docs` 入口、左侧任务提交表单（`task`、3 个快捷示例、`max_steps`/`timeout`/`cell_timeout`/`vision`、`429`/`422` 错误提示条）、右侧任务详情与结果面板（ID 复制、状态徽标、4 个 KPI 指标卡、`output` 复制、`error`/`partial` 展示、工作区文件清单与截图预览弹窗）以及底部分页运行历史表格。
- `src/mini_browser_agent/static/style.css`（`M5b-3`）：纯 CSS 响应式布局（宽屏双栏、窄屏单栏），无外部字体或 CDN 依赖，含 `running` 状态呼吸灯、各终态配色、表格横向滚动与弹窗样式。
- `src/mini_browser_agent/static/app.js`（`M5b-2`）：原生 `fetch` 实现 `/health` 自动/手动刷新、`POST /runs` 提交与 `429`/`422` 错误提示、`1.5s` 轮询 `GET /runs/{id}`（进入终态自动停止并刷新历史/文件/健康状态）、`GET /runs` 分页历史与点击切换详情、工作区文件安全路径编码下载与截图预览（全部动态文本通过 `textContent` 渲染防 XSS）。
- `src/mini_browser_agent/server.py`（`M5b-4`）：新增 `GET /` 返回 `index.html` 与 `app.mount("/static", StaticFiles(...))`，不遮挡 `/runs`、`/health`、`/docs`；`Dockerfile`（`COPY src ./src`）与 `pyproject.toml`（hatchling packages）已自动包含 `static/` 目录，零新增生产依赖。
- `tests/test_server.py`：新增 `test_static_web_ui_served_without_shadowing_api` 验证 `/`、`/static/style.css`、`/static/app.js` 及 API 路由未受遮挡。

### 测试结果

- `uv run pytest -v`：56 passed in 31.66s（零警告）
- `uv run ruff check .`：All checks passed!
- 人工验收通过，`M5b-1`~`M5b-4` 归档为 `DONE` 并回填 `PROJECT.md`（下一阶段起点：M6 打磨与评测，及服务器就绪后补验 `M5-7`/`M5-8`）

---

## [M6] 打磨与评测 — 2026-12-31

### 新增功能

- **`M6-1` workspace 过期自动清理**：
  - `src/mini_browser_agent/server.py`：新增 `cleanup_expired_workspaces()`（按子树最新 mtime 判断，跳过活跃 `active_run_ids`、符号链接与普通文件，支持 `dry_run`），并在 `RunManager.start()` 时自动清理一次且支持后台定时清理（`close()` 优雅取消）。
  - `scripts/cleanup.py`：独立运维清理脚本（支持 `--workspace-root`、`--retention-days`、`--dry-run`）。
  - `tests/test_cleanup.py`：新增 4 项单测与 `RunManager` 集成测试。
- **`M6-2` 运行后裁判（LLM-as-a-Judge）**：
  - `src/mini_browser_agent/judge.py`：新增 `JudgeVerdict` 与 `evaluate_run()`，独立评估任务结果与 workspace 证据（跳过 `cells/` 日志预览，开启 `vision` 时可附最近 2 张截图），支持围栏 JSON 提取与异常降级（不抛出异常）。
  - `tests/test_judge.py`：新增 4 项零付费单测。
- **`M6-3` 真实任务基准评测**：
  - `scripts/eval_bench.py`：内置 6 个公开沙盒网页任务（`example_basic`、`quotes_top5`、`quotes_page2`、`books_top5_sorted`、`books_mystery_cat`、`httpbin_html`），含确定性规则校验与 `evaluate_run()` 复核，输出 Markdown 汇总表。
  - 使用 `.env` 中 `deepseek-chat` 完成实跑：自报成功率 `6/6`（100%）、Judge 通过率 `6/6`（100%，均分 `0.99`）、首轮严格 JSON 规则通过率 `1/6`（原因：未传 `output_model` 时模型输出附带说明文字，`example.com` 现已无 `<h1>` 且 Agent 如实报告 `null`）、平均 `6.83` 步 / `36.6s`、总 Token `133,328`、总预估成本 `$0.04249`。实跑后升级 `eval_bench.py` 的 `_parse_json_if_str()` 支持提取内嵌 JSON 块。
- **`M6-4` README 定稿**：
  - 重写 `README.md`：更新过时 M5 注释，补全模块总览、与 `browser-use` v1.0.10 差异对比表、本地/Docker 快速启动、运维与评测脚本说明、真实任务评测数据（含 v1 vs v2 优化前后对比）与洞察、诚实安全边界声明及 65 项零付费测试体系说明。
- **结构化输出契约优化与 v2 基准复测（方案 A + 方案 B）**：
  - `src/mini_browser_agent/agent.py`：新增 `_inline_json_schema()` 展平 Pydantic `#/$defs/*` 引用（含递归自引用保护与根级 `$defs` 提升），并在 `_build_tools()` 将完整 Schema 嵌入 `finish.parameters.properties.result`。
  - `src/mini_browser_agent/prompt.py`：`SYSTEM_PROMPT` 与 `build_system_prompt()` 补强结构化交付指令（禁止前后缀解释文字与 Markdown 围栏）。
  - `scripts/eval_bench.py`：为全部 6 个基准任务声明 Pydantic `output_model`，`rule_check` 恢复为严格校验结构化对象本身（移除宽松文本抠取）。
  - `tests/test_agent.py`：新增 `test_structured_output_embeds_inlined_schema_in_finish_tool`。
  - v2 真实复跑（`deepseek-chat`）：严格结构化规则通过率 **`1/6 (16.7%) → 6/6 (100.0%)`**、平均耗时 **`36.6s → 25.6s`（-30.1%）**、输出 Token **`7,820 → 6,916`（-11.6%）**、总成本 `$0.04249 → $0.04874`；Judge 为 `5/6`（`example_basic` 因去除解释文字后离线 Judge 凭过时记忆误判无 `<h1>` 的真实页面，已记录为后续改进点）。

### 测试结果

- `uv run pytest -v`：65 passed in 30.73s（零警告）
- `uv run ruff check .`：All checks passed!
- 人工验收通过，`M6-1`~`M6-4` 归档为 `DONE`（累计 50/52 DONE）并回填 `PROJECT.md`，已提交推送远程

---

## [增强] 历史记录删除（DELETE /runs/{run_id}） — 2026-12-31

### 新增功能

- `src/mini_browser_agent/server.py`：新增 `DELETE /runs/{run_id}`（`DeleteRunResponse`、`RunActiveError`、`RunStore.delete_run()`、`RunManager.delete_run()`），运行中任务返回 `409 Conflict`，不存在返回 `404`，终态任务同步删除 SQLite 记录与对应 `workspaces/<run_id>/` 目录。
- `src/mini_browser_agent/static/`（`index.html`、`style.css`、`app.js`）：运行历史表格新增「操作」列与删除按钮（运行中禁用、`stopPropagation`、二次确认弹窗、删当前选中项自动清空右侧详情、删空末页自动回退上一页）。
- `tests/test_server.py`：新增 `test_delete_run_completed_running_conflict_and_missing`，并扩展静态页面断言。

### 测试结果

- `uv run pytest -v`：66 passed in 31.54s（零警告）
- `uv run ruff check .`：All checks passed!

---

## 约定

- 状态格式：TODO / IN_PROGRESS / TESTING / DONE / BLOCKED
- 每个 Milestone 结束需阶段性总结 + 验收
- 敏感信息（API Key、Token）不得提交到 Git

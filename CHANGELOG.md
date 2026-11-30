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

## 约定

- 状态格式：TODO / IN_PROGRESS / TESTING / DONE / BLOCKED
- 每个 Milestone 结束需阶段性总结 + 验收
- 敏感信息（API Key、Token）不得提交到 Git

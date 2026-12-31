# TASK_TRACKER.md — 开发任务、优先级、进度与验收状态

> 版本：v1.1 | 创建日期：2026-11-30 | 更新日期：2026-12-31
> 状态图例：TODO 未开始 | IN_PROGRESS 进行中 | TESTING 测试中 | DONE 已完成 | BLOCKED 阻塞

---

## 总览

| 里程碑 | 任务数 | 已完成 | 状态 | 预计时长 |
|---|---|---|---|---|
| M0 项目骨架 | 6 | 6 | DONE | 1-2 天 |
| M1 REPL 引擎 | 8 | 8 | DONE | 4-5 天 |
| M2 CDP 驱动 | 7 | 7 | DONE | 3-4 天 |
| M3 Agent 主循环 | 10 | 10 | DONE | 4-5 天 |
| M4 上下文工程 | 5 | 5 | DONE | 3-4 天 |
| M5 服务化部署 | 8 | 6 | IN_PROGRESS | 4-5 天 |
| M5b 前端 Web UI | 4 | 4 | DONE | 1-2 天 |
| M6 打磨评测 | 4 | 4 | DONE | 1-2 周 |
| **合计** | **52** | **50** | | **~5-6 周** |

---

## M0：项目骨架（1-2 天）

> 前置依赖：无 | 出口标准：`uv run pytest` 全绿；git 首次提交
> ✅ 已完成（2026-11-30）

| ID | 任务 | 优先级 | 状态 | 需创建的文件 | 验收标准 |
|---|---|---|---|---|---|
| M0-1 | 初始化 pyproject.toml，声明 8 个生产依赖 + dev 依赖 | P0 | DONE | `pyproject.toml` | `uv sync` 成功 |
| M0-2 | 创建 src/mini_browser_agent/ 包结构 + __init__.py | P0 | DONE | `src/mini_browser_agent/__init__.py` | 包可 import |
| M0-3 | 创建 tests/conftest.py（FakeLLM 基类 + 环境隔离 fixtures） | P0 | DONE | `tests/conftest.py` | 环境变量指向死端口/空 key |
| M0-4 | 实现 FakeLLM 最小可用版本（脚本回放 tool_calls，记录请求） | P0 | DONE | `tests/conftest.py` 内 | FakeLLM 按脚本返回 |
| M0-5 | 编写冒烟测试：FakeLLM 驱动空 Agent 循环跑 1 步 | P0 | DONE | `tests/test_agent.py` | `uv run pytest` 绿 |
| M0-6 | README 骨架 + .gitignore + git 首次提交 | P1 | DONE | `README.md`, `.gitignore` | git log 有首次 commit |

---

## M1：REPL 执行引擎（4-5 天，最硬核）

> 前置依赖：M0 | 出口标准：4 条回归测试全绿；Windows + Linux 双平台通过
> 参考：`browser_use/repl/session.py`（595行）、`worker.py`（1339行）
> ✅ 已完成（2026-12-28，Windows 验收通过；Linux 待 M5 容器部署补测）

| ID | 任务 | 优先级 | 状态 | 验收标准 |
|---|---|---|---|---|
| M1-1 | Repl 父进程：loopback TCP 服务器 + 随机 token 认证 | P0 | DONE | worker 反连成功，token 校验通过 |
| M1-2 | worker 子进程入口：反连父进程、首行发 token、接收并 exec cell | P0 | DONE | cell 执行结果正确返回 |
| M1-3 | 进程组隔离：POSIX killpg + Windows Job Object(ctypes) + taskkill 兜底 | P0 | DONE | 孙进程随 worker 一起死 |
| M1-4 | 超时恢复：cell 超时 → kill 整树 → 下次 call 自动重启 → 返回超时提示 | P0 | DONE | sleep 超时后变量丢失但文件存活 |
| M1-5 | 输出落盘：每 cell stdout/stderr → cells/NNNN.txt；截断 12k 字符 | P0 | DONE | 被杀 cell 的部分输出可读 |
| M1-6 | checkpoint：原子写 JSON(tmp+os.replace)；partial.json；cell 编号跨 worker 连续 | P0 | DONE | checkpoint 写入 partial.json |
| M1-7 | 父进程死亡自杀：worker 后台线程监视父 pid | P1 | DONE | 父退出后 worker 自动退出 |
| M1-8 | REPL 回归测试：状态持久、超时恢复、部分输出、checkpoint、无浏览器报错 | P0 | DONE | 5 条回归测试全绿 |

---

## M2：CDP 驱动（3-4 天）

> 前置依赖：M0（可与 M1 后期并行）| 出口标准：data: URL 集成测试全绿
> 参考：`browser_use/browser/browser.py`（1417行）、`local.py`（617行）
> ✅ 已完成（2026-12-28）

| ID | 任务 | 优先级 | 状态 | 验收标准 |
|---|---|---|---|---|
| M2-1 | Chromium 启动：--headless=new + 随机端口 + 轮询 /json/list 取 WS 地址 | P0 | DONE | Chromium 启动并获取 WS 地址 |
| M2-2 | CDP 客户端：websockets 连接、id 递增 + future 配对、单请求超时 30s | P0 | DONE | CDP 命令发送/接收配对正确 |
| M2-3 | helper: goto（导航 + readyState 轮询等待） | P0 | DONE | 导航到 data: URL 成功 |
| M2-4 | helper: js（Runtime.evaluate returnByValue，异常转 Python 异常） | P0 | DONE | JS 执行返回值正确 |
| M2-5 | helpers: page_info、ax_tree、click、type_text、press_key | P0 | DONE | 各 helper 功能正确 |
| M2-6 | helper: screenshot（Page.captureScreenshot → Pillow 校验 + 降采样 2048px） | P0 | DONE | 超长截图被降采样 |
| M2-7 | CDP 集成测试：data: URL 页面测试 goto/js/ax_tree/screenshot | P0 | DONE | 集成测试全绿 |

---

## M3：Agent 主循环（4-5 天）

> 前置依赖：M1 + M2 | 出口标准：FakeLLM 全分支测试全绿
> 参考：`loop.py`（1391行）、`prompt.py`（84行）、`llm/__init__.py`（632行）
> ✅ 已完成（2026-12-29）

| ID | 任务 | 优先级 | 状态 | 验收标准 |
|---|---|---|---|---|
| M3-1 | LLM 客户端：chat() → ChatResponse；httpx + OpenAI 兼容协议 | P0 | DONE | 请求/响应解析正确 |
| M3-2 | 瞬时错误重试：429/5xx/超时 → 单次退避；400 等直接抛出 | P0 | DONE | MockTransport: 503→200 恰好两次请求 |
| M3-3 | 完善 FakeLLM：脚本回放 + 记录请求，与 LLMClient 接口一致 | P0 | DONE | FakeLLM 可替换 LLMClient |
| M3-4 | 自写系统提示词：REPL 规约 + 证据纪律 + 交付规则 | P0 | DONE | 提示词含 python/finish 工具说明 |
| M3-5 | Agent 主循环核心：python(code)→Repl→文本+截图；finish→校验→交付 | P0 | DONE | FakeLLM 驱动两轮完成 |
| M3-6 | 预算与交付保障：delivery_at、delivery-only turn、占位修复轮 | P0 | DONE | max_steps 触发 delivery-only；占位触发修复 |
| M3-7 | partial 兜底：超时/步数耗尽 → 读 partial.json | P0 | DONE | 超时返回 partial |
| M3-8 | 结构化输出：pydantic TypeAdapter 校验 + 修复轮 | P1 | DONE | 校验失败触发修复轮 |
| M3-9 | Result 模型：status/output/success/steps/duration_s/usage/cost/partial/error | P0 | DONE | Result 字段完整 |
| M3-10 | Agent 全分支测试：正常/超时/max_steps/占位/结构化 | P0 | DONE | FakeLLM 全分支绿 |

---

## M4：上下文工程（3-4 天）

> 前置依赖：M3 | 出口标准：裁剪/压缩/回滚三个单测全绿
> ✅ 已完成（2026-12-30）

| ID | 任务 | 优先级 | 状态 | 验收标准 |
|---|---|---|---|---|
| M4-1 | 图像批量裁剪：>20 条时旧图替换为文本，保留最近 2 条 | P1 | DONE | 裁剪后旧图被替换、最近 2 条保留 |
| M4-2 | 摘要压缩：超过预算 75% 时用同模型生成摘要替换旧历史 | P1 | DONE | 压缩后消息数减少 |
| M4-3 | 压缩回滚校验：压缩后变大则回滚 | P1 | DONE | 压缩变大时回滚 |
| M4-4 | 上下文工程单测：裁剪、压缩、回滚 | P1 | DONE | 三个单测全绿 |
| M4-5 | 图像裁剪缓存命中率注释（复现 browser-use 基准） | P2 | DONE | 注释说明缓存取舍 |

---

## M5：服务化 + 服务器部署（4-5 天）

> 前置依赖：M3（M4 可后续补充）| 出口标准：服务器真实任务跑通
> ✅ 本机代码、集成测试、部署配置文件与冒烟脚本已验收通过（`M5-1`~`M5-6` 为 `DONE`）；`M5-7`（服务器容器启动）与 `M5-8`（服务器真实任务冒烟 + M1 Linux 跨平台回归）待 Linux 服务器就绪后补验，不阻塞后续 M5b。

| ID | 任务 | 优先级 | 状态 | 验收标准 |
|---|---|---|---|---|
| M5-1 | FastAPI：POST /runs、GET /runs/{id}、GET /health | P0 | DONE | API 可提交任务并查询结果 |
| M5-2 | RunManager：并发信号量(2)、超时预算、独立 workspace + Chromium 标签页 | P0 | DONE | 两个并发任务互不干扰 |
| M5-3 | SQLite 落库：status/steps/usage/cost/耗时/时间戳 | P0 | DONE | 重启后历史记录仍在 |
| M5-4 | GET /runs/{id}/files + GET /runs 分页 | P1 | DONE | 文件可列出 |
| M5-5 | 密钥隔离：API key 只进服务进程，worker 环境白名单 | P0 | DONE | worker 环境不含 API key |
| M5-6 | Dockerfile：python:3.12-slim + chromium + 非 root + shm_size 1g | P0 | DONE | `docker build` 成功 |
| M5-7 | docker-compose.yml + .env.example + 部署到服务器（配置文件已就绪，待服务器就绪补验容器启动） | P0 | TODO | 服务器容器启动 |
| M5-8 | 服务器真实任务冒烟：抓取公开列表页 → JSON，记录数据（`scripts/smoke.py` 已就绪，待服务器就绪补验及 M1 Linux 补测） | P0 | TODO | 真实任务端到端跑通 |

---

## M5b：前端 Web UI（1-2 天）

> 前置依赖：M5（API 可用）| 出口标准：网页可提交任务并展示结果
> 技术方案：纯静态 HTML/CSS/JS，FastAPI StaticFiles 托管，无前端框架
> ✅ 已完成（2026-12-31）

| ID | 任务 | 优先级 | 状态 | 验收标准 |
|---|---|---|---|---|
| M5b-1 | 编写 index.html：任务提交表单（task + max_steps/timeout/vision 参数） | P0 | DONE | 表单可填写并提交 |
| M5b-2 | 编写 app.js：fetch POST /runs → 轮询 GET /runs/{id} → 展示 Result | P0 | DONE | 提交后可看到任务状态和结果 |
| M5b-3 | 编写 style.css：简洁响应式布局 + 运行历史列表（GET /runs 分页） | P1 | DONE | 历史记录可查看 |
| M5b-4 | FastAPI 挂载 StaticFiles 路由，Dockerfile 包含 static/ 目录 | P0 | DONE | 服务器访问 / 可看到前端页面 |

---

## M6：打磨与评测（可选，1-2 周）

> 前置依赖：M5 | 出口标准：可写进简历的指标段落
> ✅ 已完成（2026-12-31）

| ID | 任务 | 优先级 | 状态 | 验收标准 |
|---|---|---|---|---|
| M6-1 | workspace 自动清理（7 天过期） | P2 | DONE | 过期 workspace 被清理 |
| M6-2 | judge 判定（二期可选） | P3 | DONE | judge 输出判定结果 |
| M6-3 | 跑 5-10 个真实任务，记录成功率/成本/步数 | P2 | DONE | 产出评测数据表 |
| M6-4 | README 定稿 + PROJECT.md 回填验收结果 | P1 | DONE | README 含差异表+安全声明+评测数据 |

---

## 任务依赖关系

```
M0 ──► M1 ──┐
             ├──► M3 ──► M4 ──┐
M0 ──► M2 ──┘                  ├──► M5 ──► M5b ──► M6
                               │
                        M3 ────┘ (M4 可后续补充)
```

- M1 和 M2 可以在 M0 完成后部分并行（M2 不依赖 M1）
- M3 必须等 M1 + M2 都完成
- M5 可以在 M3 完成后启动，M4 后续补充
- M5b（前端）依赖 M5 的 API 可用
- M6 是可选的打磨阶段

---

## 进度更新日志

| 日期 | 里程碑 | 更新内容 | 更新人 |
|---|---|---|---|
| 2026-11-30 | — | 创建 TASK_TRACKER.md，初始化全部 48 个任务 | AI Architect |
| 2026-11-30 | M5b | 用户确认需要前端，新增 M5b 里程碑（4 个任务），合计 52 个任务 | AI Architect |
| 2026-11-30 | M0 | 完成项目骨架：pyproject + 包结构 + FakeLLM + 冒烟测试（6 绿）+ 首次提交 | Coding Agent |
| 2026-12-28 | M1 | 完成 REPL 执行引擎最小 MVP（`CellResult` + `repl.py` + 11 条回归测试），待用户验收测试（Linux 平台双平台验证待部署期补测） | Coding Agent |
| 2026-12-28 | M1 | 用户手动测试通过，M1 状态更新为 DONE 并提交 Git | Coding Agent |
| 2026-12-28 | M2 | 完成 CDP 驱动最小 MVP（`cdp.py` + 7 项 `data:` URL 集成测试，含 REPL+CDP 端到端超时恢复验证），待用户验收测试 | Coding Agent |
| 2026-12-28 | M2 | 完成 M2 收尾归档，状态更新为 DONE 并提交 Git（暂停开发，下一阶段 M3） | Coding Agent |
| 2026-12-29 | M3 | 完成 LLM 客户端、系统提示词与 Agent 主循环最小 MVP（`llm.py` + `prompt.py` + `agent.py` + 16 项新增测试），待用户验收测试 | Coding Agent |
| 2026-12-29 | M3 | 完成 M3 归档，状态更新为 DONE 并提交 Git 暂存进度（下一阶段起点：M4 上下文工程） | Coding Agent |
| 2026-12-30 | M4 | 完成上下文工程最小 MVP（批量图像裁剪、摘要压缩与回滚校验、前缀缓存取舍注释及 9 项单测/集成测试），待用户验收测试 | Coding Agent |
| 2026-12-30 | M4 | 全量测试通过（49 passed），M4 归档为 DONE 并提交推送 | Coding Agent |
| 2026-12-30 | M5 | 完成 FastAPI 服务层、SQLite（aiosqlite WAL）持久化、并发与资源隔离、部署配置与冒烟脚本及 6 项零付费集成测试（`M5-1`~`M5-6` 标为 `TESTING`）；`M5-7`、`M5-8` 及 M1 Linux 补测待服务器就绪后补验，不阻塞 M5b | Coding Agent |
| 2026-12-30 | M5 | 本机验收通过（55 passed，ruff 零告警），M5-1~M5-6 归档为 DONE 并回填 PROJECT.md（M5-7/M5-8 待服务器补验），准备进入 M5b | Coding Agent |
| 2026-12-30 | M5b | 完成纯静态开发者控制台 Web UI（`static/index.html`、`style.css`、`app.js`）、`server.py` 挂载 `StaticFiles` 及静态资源测试（56 passed，ruff 零告警），标为 `TESTING` 待人工验收 | Coding Agent |
| 2026-12-31 | M5b | 前端 Web UI 验收通过，M5b-1~M5b-4 归档为 DONE（累计 46/52 DONE，56 passed）并回填 PROJECT.md，暂存进度待指令启动 M6 | Coding Agent |
| 2026-12-31 | M6 | 完成 workspace 自动清理（`cleanup_expired_workspaces` + `scripts/cleanup.py`）、`judge.py` 独立裁判、`scripts/eval_bench.py` 6 真实任务评测（`deepseek-chat`，Judge 6/6、成本 `$0.04249`）与 `README.md` 定稿（64 passed，ruff 零告警），标为 `TESTING` 待人工验收 | Coding Agent |
| 2026-12-31 | M6 | 落地结构化输出契约优化（`_inline_json_schema()` 展平嵌入 `finish` 工具 Schema + `prompt.py` 交付规则 + `eval_bench.py` 全任务 Pydantic `output_model`）并复跑 v2 基准：严格规则通过率 `1/6 (16.7%) → 6/6 (100.0%)`、平均耗时 `36.6s → 25.6s`、输出 Token `-11.6%`（65 passed，ruff 零告警，仍保持 `TESTING` 待指令归档） | Coding Agent |
| 2026-12-31 | M6 | M6-1~M6-4 验收归档为 DONE（累计 50/52 DONE，仅余 M5-7/M5-8 待服务器补验；65 passed，ruff 零告警），回填 PROJECT.md 并提交推送 | Coding Agent |

---

## 验收检查清单（Definition of Done）

- [x] `pytest` 全绿（FakeLLM + 真实 Chromium，零付费 API）—— M0~M6 共 65 项测试全绿（含 MockTransport、上下文裁剪/压缩/回滚、FastAPI 服务化、静态 Web UI、过期清理、Judge 裁判、内联 Tool Schema、真实 REPL 与无头 Chromium 集成测试）
- [ ] 服务器上 1 个真实任务端到端跑通，steps/usage/cost 有记录
- [ ] REPL 超时恢复在 Windows 与 Linux 双平台通过
- [ ] Docker 单容器可一键重建，重启服务历史记录不丢
- [x] README 写明架构参考 + 实现差异表 + 安全边界声明及 6 任务 v1/v2 真实评测数据
- [x] PROJECT.md 每个里程碑验收结果已回填（M0~M6 已全部回填，M5-7/M5-8 待服务器就绪补验）

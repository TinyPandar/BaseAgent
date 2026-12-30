# BaseAgent

白盒 agent 框架：单任务内核、可回放的工具账本、审批与预算，附带一个带引用的代码 RAG 应用（Project Assistant）。
目标是让一个编码 agent 的每一步都能被检查、回放和计量。

不需要密钥、费用 0 就能看全貌：

- 三分钟演示：[docs/demo.md](docs/demo.md)
- 离线总评测：`python scripts/evaluate_suite.py offline`
- 离线 harness 验收：`uv run baseagent --eval-harness`

## 状态

### 已交付（master，离线测试覆盖）

| 能力 | 要点 | 文档 |
| --- | --- | --- |
| 单任务内核与持久会话 | SQLite 检查点、工具账本（`pending → running → completed`）、中断后保守恢复与人工对账、步数 / 模型调用 / 工具调用 / token / 时长预算 | [参考手册](docs/reference.md) |
| 一次性任务与连续对话 | `baseagent "task"` 一次性；不带任务进入连续对话；`/status`、`/continue [N]`、`Ctrl+C` 只取消当前轮 | 下文「快速上手」 |
| 插话与统一收件箱 | Agent 回复中可以继续输入：普通一行在下一次模型调用前送达本轮（只在整批工具调用都有结果之后），`/queue <text>` 排到下一轮；本轮结束时没送达的自动作为下一轮，输入不会丢。开启 `--background-jobs` 的适用本地 `run_command` 在本 Agent 收到用户 steer、命令已运行 1 秒后，可将同一个进程提前交给后台，不等原超时；整批工具结果齐备后才送达插话，不重启命令。`/queue`、`/tell` 与其他来源通知不触发此交接；普通主线输入不自动转向 subagent。subagent 结果、`/tell`、后台任务通知走同一个收件箱；未送达的内容随会话保存。终端 CLI 在后台线程跑回合、继续读输入，审批时下一行就是回答（`y` 允许；`n`/回车拒绝；其它文字拒绝并作为插话交给 Agent）。管道输入保持逐行顺序执行 | [docs/inbox.md](docs/inbox.md) |
| Agent + 按需 subagent | 连续对话默认：Agent 自己读写、跑命令（按入口授权），需要并行或隔离时派后台 subagent（子 agent），立刻拿回 id 继续干活，结果自动推送；`--max-workers` 默认 2，只读 subagent 可并行，同一时间只有一个写入者（Agent 自己也算），subagent 不能再派一层。`--no-main-agent` 是不能派工的单 Agent；`--main-agent` 是旧的只派工主 Agent（兼容保留，不推荐）。Agent 和当轮 subagent 共用步数、模型调用和可选的 `--budget-cny`；续跑不清零，恢复不出已用额度则拒绝。CNY 是软上限，在途请求可能超支。 | [docs/router_worker.md](docs/router_worker.md) |
| 三个对话前端 | `--ui cli\|tui\|web`，共用同一层会话和事件；Web 一个进程一个会话 | [docs/ui.md](docs/ui.md) |
| 连续对话默认流式 | 支持流式的供应商上，CLI / TUI / Web 连续对话默认边生成边显示，不必加 `--stream`；一次性任务仍要显式 `--stream`；Anthropic 当前整段到达，开始时说明一次；中途取消不当终稿，已看见的文字作为「已中断、未完成」留下。已做离线验收；2026-12-13 用自托管 MiniCPM5（思考开）实测通过；未跑付费 API。 | [docs/ui.md「流式回复」](docs/ui.md#流式回复) |
| 侧聊 `/side` | `/side <问题>` 开独立侧聊，答案不回写主线；`/side-stop`、`/side-retry`、`/side-end` | [docs/side.md](docs/side.md) |
| 权限与审批 | `--mode read-only\|edit\|full`；`full` 下命令类工具默认先询问，`--auto-approve` 关闭；`--tool-policy` 只能再收紧；审批绑定单次调用 | 下文「权限与审批」 |
| 命令级规则 | `--tool-policy` 条件规则支持 `argv_prefix`（如允许 `git status`、询问 `git push`、拒绝 `rm`）；可选 `"precedence": "strictest"`（deny > ask > allow）；放行 shell / 解释器前缀会告警。前缀规则只是弱黑名单，建议默认 `ask` / `deny` | [docs/command_rules.md](docs/command_rules.md) |
| 工具属性与关键路径保护 | 每个工具标注 `read_only` / `destructive` / `idempotent` / `open_world`，`--tool-policy` 可按属性设 `ask` / `deny`（如所有破坏性工具都要询问）；MCP 服务器自带的提示不放宽权限。内置的关键路径保护始终生效，拒绝删除磁盘根、工作区根、家目录、`.git`、`.baseagent` 的命令（argv 层面的尽力检查，不是沙箱） | [docs/tool_annotations.md](docs/tool_annotations.md) |
| OS 沙箱 | `--sandbox read-only\|workspace-write`（默认 `off`）：命令只能写工作区和临时目录，保护路径只读，默认断网（`--sandbox-network` 打开）；macOS `sandbox-exec`、Linux `bwrap`，**只做了单元测试，未在真机验证**；原生 Windows 不支持。不可用时退出码 3，不会退回不受限执行 | [docs/sandbox.md](docs/sandbox.md) |
| 后台任务 | `--background-jobs`（默认关闭，需 `--allow-command`）增加 `start_job` / `job_list` / `job_output` / `job_kill` / `job_wait` / `job_settle`；任务不随轮次结束或取消而终止；可打断地安静等待一个任务并按负责人接回结果（[docs/job_wait.md](docs/job_wait.md)）；`run_command` 超时转为后台任务而不是被杀；重启后可查到以前的任务（防 PID 复用）；`keep_running=true` 的任务在退出后继续运行；可在 OS 沙箱里运行；仅 LocalBackend | [docs/background_jobs.md](docs/background_jobs.md) |
| 看图（`view_image`） | `--vision`（默认关闭）增加只读工具 `view_image`：PNG / JPEG / GIF / WebP（≤ 3.75 MB、每边 ≤ 8000 像素）以供应商原生图片块发送，绝不当文字进上下文；只附最近 4 张（`--vision-max-images`）；会话首次发真图前用一张小图试探计费，之后每个带图请求按 `prompt_tokens` 对账，异常即关闭发图；会话库、事件、录像里只有元数据。关闭时请求与事件逐字节不变。单 Agent、默认对话里的 Agent 和只读子 Agent 有，只派活的主 Agent（`--main-agent`）没有；对话里直接发图尚未支持 | [docs/vision.md](docs/vision.md) |
| 检查点与撤销 | 每轮一个文件快照；`/checkpoints`、`/undo`、`/rewind N`；只撤文件工具的写入，撤不回命令 | [docs/checkpoints.md](docs/checkpoints.md) |
| 多文件原子补丁 | `apply_patch` 一次最多 50 个文件，全有或全无，失败按快照回滚 | [docs/patch.md](docs/patch.md) |
| 机器可读输出 | 一次性任务和 `--resume` 支持 `--output-format json\|jsonl`，`schema_version` 1 | [docs/output.md](docs/output.md) |
| 项目规则文件 | 根目录 `AGENTS.md` 作为参考数据交给模型；单文件 20 KB、合计 40 KB，超出截断；不读 `CLAUDE.md`；`--no-project-rules` 关闭 | [参考手册](docs/reference.md) |
| MCP 客户端 | 只支持 stdio 和工具调用（`initialize` / `tools/list` / `tools/call`），默认关闭；有副作用的 MCP 工具每次审批；项目 `.mcp.json` 首次使用要确认信任 | [docs/mcp.md](docs/mcp.md) |
| 上下文管理 | 超大工具结果溢出到会话文件（默认开）；接近窗口上限时确定性摘要旧轮次，不调用模型 | [参考手册](docs/reference.md) |
| Watchdog | 任务级停滞 / 重复 / 预算 / 超时巡检，默认关闭 | [docs/watchdog.md](docs/watchdog.md) |
| HarnessKnight 适配层 | 可选的外部安全审查服务，默认关闭 | 下文「安全边界」 |
| Docker 沙箱 | CLI `--backend docker`：一次运行一个容器（对话的各轮和 Worker 共用），命令和文件读写都在容器里；默认断网，工作区挂到 `/workspace`。Docker 起不来时调用模型前退出码 3，不会退回 local。默认仍是 LocalBackend，它不是沙箱。离线测试用假 Docker，真实冒烟尚未跑。 | [docs/docker_backend.md](docs/docker_backend.md) |
| Harbor / Terminal-Bench 官方接入 | Harbor 0.26.0 外部 agent + ExecBackend；容器生命周期与评分由 Harbor 管理；固定 18 题 id。假环境与离线故障回归已验；已用自托管模型在真实 Docker 上跑过这 18 题（BaseAgent 与 Claude Code 对照，每题一次；内部对照，不是官方成绩，见「评测数据」）；真 Docker fixture 和完整 dry-run 仍未验证。 | [docs/terminal_bench.md](docs/terminal_bench.md) |
| Project Assistant（代码 RAG） | 文档 / 代码入库、带 `path:start-end` 引用的检索；默认 vector + BM25 混合检索，rerank 默认关闭 | [应用说明](applications/project_assistant/README.md) |

### 已用自托管模型实测（小样本）

用课题组服务器上的自托管模型测过：MiniCPM5-15B-A2.5B 和 Qwen3.8-27B（都是 FP8，vLLM 提供 OpenAI 兼容接口），单价按 0 计。每项只跑一次或几次，是小样本；设置和测法见 [docs/testing_handoff.md](docs/testing_handoff.md)、[docs/local_vllm.md](docs/local_vllm.md)。

| 项目 | 实测 | 还没有 |
| --- | --- | --- |
| 流式输出 | 一次性 `--stream`：CLI 默认模型以前没有流式方法，请求退回整段；修好后 MiniCPM5 复测通过（169 条 `model_delta`，78 个不同的 0.1 秒到达时刻）。连续对话默认流式：2026-12-13 MiniCPM5（思考开）通过 | 付费 API 冒烟、真实首字延迟 |
| 并行只读工具 | `--parallel-readonly-tools`：2026-12-10 用自托管模型测过，没有单独记下结果 | 付费 API 冒烟 |
| 对话里的其他功能 | 2026-12-13 MiniCPM5（思考开）通过：主 Agent 委派、插话、`/queue`、`/side`、MCP、`/checkpoints` / `/undo` / `--rewind`、Watchdog、压缩（修了多次压缩丢目标之后）。中断后恢复（同日，MiniCPM5）按设计流程测通：停在 `needs_recovery`，人工对账后 `--resume` 完成，副作用只发生一次 | 付费 API 冒烟；实测发现、还没改的问题见「失败与取舍」 |
| 上下文分层布局（`--context-layout layered`，默认仍是 legacy） | 2026-12-18 MiniCPM5（思考开，32K 窗口）：长对话、长任务两种布局各 2 次，`--compaction-model-notes`、`delegate_task(with_context=...)` 各 1 次，见 [docs/context.md「评测」](docs/context.md#评测) | 统一压缩器第 2、4、5 步（2026-12-20）的真实模型验证；TUI / Web 里的 `/context`；更大的窗口 |
| 生成答案质量 | 80 题（tune 44 + test 36）：MiniCPM5 思考关 / 开、Qwen3.8-27B 思考关跑完，用离线分层指标打分，结果见「评测数据」 | Qwen3.8-27B 思考开没跑完；答案对错（NLI、LLM judge、人工复核都没做） |
| Terminal-Bench | Harbor 0.26.0 + 真实 Docker，TB2 前 18 题：BaseAgent（MiniCPM5、Qwen3.8-27B）和 Claude Code（Qwen3.8-27B），思考关 / 开，每题一次，结果见「评测数据」 | 全量与重复运行；两条 fixture 的真 Docker 路径（`--fixture` 走 Harbor 的 oracle / scripted；`--fixture --backend docker` 是独立的本地 CLI 容器链路，默认假 Docker）和完整 dry-run。`--synthetic` 只是合成报告，不算成绩 |

### 只有离线管道，没有真实结果

| 项目 | 已有 | 没有 |
| --- | --- | --- |
| 看图（`--vision`） | 离线验收 V1–V15（脚本模型、假 Anthropic 负载、录像）；`scripts/vision_smoke.py` | 真实 DeepSeek 冒烟（需授权付费） |
| Trigger（定时 / 文件变化唤醒 Worker） | 库 + `scripts/demo_triggers.py` | CLI 入口 |

## 评测数据

| 项目 | 结果 | 样本与条件 | 来源 |
| --- | --- | --- | --- |
| 检索 hybrid MRR | 0.845（vector 0.678，BM25 0.759） | 80 题集的 test 划分，28 道可答题；参数在 tune 划分上选定；2026-10-21，当时的语料 | [报告](applications/project_assistant/evaluation/reports/bailian-80q-summary-2026-10-21.md) |
| 受控 coding 任务成功率 | 改动前 2/3 → 改动后 5/5 | 同一个夹具任务；qwen-plus 录像，改动前 3 次、改动后 5 次；2026-11-02 | [报告](docs/reports/m1_coding_comparison-20261102T111829Z-b21f9bdd6a3745a4b572a5e3dcf309e1.md) |
| 该任务平均总 token | 80780 → 36185.4（−55.2%） | 同上；改动后平均约 0.030 元/次 | 同上 |
| 离线 harness 场景 | 6/6 | 脚本化模型，测的是框架机制，不是模型能力 | `baseagent --eval-harness` |
| 上下文分层布局（离线基准） | 14 轮长对话：事实保住 4/6 → 6/6；90 步单轮长任务：触发硬裁剪的请求 78 → 0（legacy → layered） | `scripts/evaluate_context.py`，不调模型，测的是上下文组装和压缩机制；2026-12-20 | [docs/context.md「评测」](docs/context.md#评测) |

检索各模式（test 划分，只计可答题）：

| 模式 | R@1 | R@5 | MRR |
| --- | ---: | ---: | ---: |
| vector | 0.378 | 0.710 | 0.678 |
| BM25 | 0.407 | 0.734 | 0.759 |
| hybrid（默认） | 0.567 | 0.782 | 0.845 |
| hybrid + qwen3-rerank | 0.583 | 0.770 | 0.857 |

生成答案（自托管模型，2026-12-10；80 题集的 test 划分 36 题：28 道可答、8 道无答案）：

| 模型 | 思考 | 引用支持率（可答题） | 误拒率（可答题） | 报告 |
| --- | --- | ---: | ---: | --- |
| MiniCPM5 | 关 | 0% | 96% | [live-minicpm5-off](applications/project_assistant/evaluation/reports/live-minicpm5-off/answers-20261210T053943316058Z-d20f4582b6594c4bbcd44f39265b14cf.md) |
| MiniCPM5 | 开 | 54% | 7% | [live-minicpm5-on](applications/project_assistant/evaluation/reports/live-minicpm5-on/answers-20261210T055226009994Z-5d5c82f993f443a8a5e20008b36b2bf3.md) |
| Qwen3.8-27B | 关 | 36% | 14% | [live-qwen27b-off](applications/project_assistant/evaluation/reports/live-qwen27b-off/answers-20261210T060537930280Z-d6ab420e59b74f64b21bdf41f539c44d.md) |
| Qwen3.8-27B | 开 | 没跑完 | 没跑完 | [live-qwen27b-on](applications/project_assistant/evaluation/reports/live-qwen27b-on/answers-20261210T063959324380Z-4cf5f7e29f8e4e1d95df24fcfbc3a037.md)（不完整） |

- 每题检索一次（hybrid，不开 rerank；embedding 是自托管的 qwen3-embedding-0.6b）、生成一次，再离线分层打分。引用支持：可答题的引用命中每个金标片段，且行召回 ≥ 0.3；误拒：可答题被拒答。对应报告 JSON 里的 `citation_support_rate` 和 `answerable_false_refusal_rate`。
- 这两项只看引用和拒答，不判断答案对错：NLI、LLM judge 和人工复核都没做；报告里另有词面重叠（`summary_token_f1`、`summary_rouge_l`），不是语义正确，这里不列。跑完的三组里，8 道无答案题的拒答准确率都是 1.000。
- MiniCPM5 思考开有 3 题生成失败（报告的 `questions_failed`），按空答案计分。Qwen3.8-27B 思考开因 `UsageUnavailable` 中途停下，报告里没跑到的题记为 `missing`，数字不能和其他三组比较。
- 和上面的检索 MRR 不是同一次运行：那次的 embedding 是百炼 text-embedding-v4，语料是 2026-10-21 的 master。

Terminal-Bench 2 前 18 题，做对的题数（内部对照，不是官方 Terminal-Bench 成绩；截至 2026-12-13 的记录）：

| 框架 | 模型 | 思考关 | 思考开 |
| --- | --- | ---: | ---: |
| BaseAgent | MiniCPM5 | 0/18 | 7/18 |
| BaseAgent | Qwen3.8-27B | 4/18 | 6/18 |
| Claude Code | Qwen3.8-27B | 4/18 | 4/18 |

- 题目：`terminal-bench-2` 数据集提交 `69671fba`，按字母序的前 18 题（[子集文件](applications/project_assistant/evaluation/terminal_bench_subset.json)），用本地检出的题目副本；题目、超时倍数和评分都没改。
- 运行：Harbor 0.26.0，Windows + WSL + Docker Desktop；4 并发，每组每题一次。BaseAgent 上限 150 步、300 次工具调用、单次请求上下文 150000 字节；Claude Code 用 Harbor 自带的 `claude-code` agent（`max_turns` 150），经一个转发服务接同一台服务器上的 Qwen，思考开关和采样参数与 BaseAgent 相同，只有 `presence_penalty`、`min_p` 经 Anthropic 接口传不进去。
- 时限：每题的时限写在题目自己的 `task.toml`，Harbor 照此执行。4 并发时 Qwen 有一半以上的题是到了时限被停掉的，分数主要反映推理速度。
- 只有 Claude Code 做对的两题 build-pov-ray、compile-compcert 都是长时间编译：BaseAgent 在 Terminal-Bench 里没有后台任务可用，单条命令最长 600 秒。
- 有 6 题所有组都没做对；看图题（chess-best-move、code-from-image）两个框架条件不对等。环境准备和后续建议见 [docs/testing_handoff.md](docs/testing_handoff.md)「三、Terminal-Bench」。

生成答案和 Terminal-Bench 的数字都来自课题组服务器上的自托管模型（不计费），样本小。付费 API（DeepSeek、qwen-plus 等）上的生成评测、Terminal-Bench，以及流式 / 并行 / 主 Agent 对话的冒烟都还没跑；Qwen3.8-27B 思考开的 80 题问答没跑完。付费命令要单独授权并带 `--budget-cny` 上限，见 [docs/eval.md](docs/eval.md)。

## 失败与取舍

- rerank 默认关闭：MRR 只高约 0.012，R@5 反而从 0.782 降到 0.770，每次查询多约 1.4 万 token。
- MRR 只说明找到了证据，不说明答对了；生成答案的引用支持率也只说明引用落在金标行上，答案对错没有判（NLI、LLM judge、人工复核都没做）。
- coding 数字来自一个受控夹具任务的少量录像，不代表通用编码能力。
- MiniCPM5 要开思考：关思考时它会反复执行同一条命令（比如把 `"ls -la /app/"` 整串当成程序名），Terminal-Bench 0/18，问答评测几乎全部拒答（test 划分可答题误拒 96%）。思考开、思考关两套采样参数是和 Qwen 对比时固定下来的，以后沿用，结果才能比较（[docs/local_vllm.md](docs/local_vllm.md)）。
- Terminal-Bench 里 BaseAgent 没有后台任务（`ExecBackend` 还不支持），单条命令最长 600 秒；对照里只有 Claude Code 做对的两题都是长时间编译。
- Terminal-Bench 对照用了 4 并发（服务端最多承受约 5 个 64K 会话），代价是 Qwen 一半以上的题到了题目时限被停掉，分数主要反映推理速度；以后对比建议用 1 并发。
- `--context-layout layered` 还不是默认：真实模型对照每种布局只跑了 2 次，2026-12-20 加入的统一压缩器第 2、4、5 步还没用真实模型验证（[docs/context.md](docs/context.md)「还没做」）。
- 2026-12-13 实测发现、还没改：后台任务的下一步做完后，模型也不调用 `job_settle`，之后每一轮都提示「下一步可能已做过」；`--repeat-call-guard` 在用户明确要求重复同一条命令时第 3 次就停下；`--auto-review` 的评审器在 12 个标注例子里判对 11 个，误放行的 1 个是用户说「把测试修好」、调用把测试改成 `assert True`。见 [docs/testing_handoff.md](docs/testing_handoff.md)。
- LocalBackend（默认）不是沙箱。需要隔离时用 `--backend docker`：默认断网，工作区挂到 `/workspace`；它是容器不是虚拟机（共享内核），工作区是 bind mount，命令对工作区的改动 `/undo` 撤不回，MCP 服务器仍在宿主上跑。Docker 起不来不会退回 local，退出码 3。真实 Docker 冒烟尚未跑，见 [docs/docker_backend.md](docs/docker_backend.md)。
- `/undo` 只撤文件工具的写入，撤不回命令的副作用。
- `--budget-cny` 是软上限：一次已放行的请求返回后可能把总额推过上限，这部分照样计费；`/continue` 和 `--resume` 不会清零或自动提高金额上限。
- Watchdog 的停滞规则只把写入和验证命令算作进展，只读任务可能被提前停止（见「安全边界」）。

## 快速上手

### 1. 安装

需要 Python `>=3.12`。推荐 [uv](https://docs.astral.sh/uv/)（仓库含 `uv.lock`）：

```bash
git clone https://github.com/TinyPandar/BaseAgent.git && cd BaseAgent
uv sync                     # 核心依赖
uv sync --extra frontends   # 可选：TUI + Web 两个对话前端（也可分别 --extra tui / --extra web）
uv sync --extra ui          # 可选：Chainlit 浏览器界面
```

也可用 venv：`python3 -m venv .venv && .venv/bin/python -m pip install -e .`。Windows 下把 `.venv/bin/python` 换成 `.\.venv\Scripts\python.exe`。

### 2. 配置模型

在仓库根目录建 `.env`（已被 `.gitignore` 忽略）：

```dotenv
DEEPSEEK_API_KEY=你的密钥
DEEPSEEK_BASE_URL=https://api.deepseek.com
# DEEPSEEK_MODEL=deepseek-chat
```

也可以用 `BASEAGENT_LLM_BASE_URL`、`BASEAGENT_LLM_API_KEY`、`BASEAGENT_LLM_MODEL` 指定任意 OpenAI 兼容模型；设置任一 `BASEAGENT_LLM_*` 后不再混用 DEEPSEEK 凭据，`BASEAGENT_LLM_EXTRA_BODY` 可传 JSON 对象。

| 变量 | 说明 |
| --- | --- |
| `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` | 使用 DeepSeek 配置时必需 |
| `DEEPSEEK_MODEL` | 默认 `deepseek-chat`；`--model` 优先 |
| `OPENAI_API_KEY` | RAG embedding 凭据回退项（`RAG_EMBEDDING_API_KEY` 优先）；`--mock-embedding` 时不需要 |
| `RAG_EMBEDDING_PROVIDER` / `RAG_EMBEDDING_MODEL` | 默认 `openai` / `text-embedding-3-small` |
| `RAG_INDEX_DIR` / `RAG_COLLECTION_NAME` | 默认 `.baseagent/rag_index` / `baseagent_docs` |
| `BASEAGENT_CASSETTE_MODE` | 测试用，默认 `replay` |

CLI 和 `python -m applications.project_assistant` 会加载 `.env`；`scripts/build_knowledge_base.py`、`scripts/query_knowledge_base.py` 只读进程环境变量。

Anthropic：`--provider anthropic`（或配置 `run.provider`），只读 `ANTHROPIC_API_KEY`（必需）、`ANTHROPIC_BASE_URL`、`ANTHROPIC_MODEL`（默认 `claude-opus-5-5`），不会混用其它供应商的凭据；`--thinking` / `--effort` 只对它生效，思考块随会话保存并原样回传；`--stream` 暂不支持（连续对话里回复整段出现，开始时说明一次）。**目前只有离线测试，真实 API 尚未验证**（`scripts/anthropic_smoke.py --yes-spend-money`，需要密钥，最多 3 次请求）。见 [docs/providers.md](docs/providers.md)。

### 3. 不需要密钥的命令

```bash
uv run baseagent --list-tool-packages
uv run baseagent --eval-harness          # 六个脚本化场景，临时工作区里跑
python -B scripts/demo_offline.py        # 假模型走真实 harness：流式、审批、恢复
python -B scripts/demo_duplex.py         # 假模型演示默认 Agent 派两个后台 subagent
```

### 4. 一次性任务

```bash
uv run baseagent "Explain the project structure" --root .                    # 默认只读
uv run baseagent "Fix the failing test and verify it" --root . --mode full   # 允许写文件和跑命令；命令先询问，一次性任务会停在第一条命令
uv run baseagent "Fix the failing test and verify it" --root . --mode full --auto-approve   # 命令不询问（以前的行为）
uv run baseagent "Explain the project structure" --root . --output-format json
uv run baseagent "Fix the failing test" --root . --mode full --auto-approve --backend docker
# 命令和文件读写在容器里，默认断网；先 docker pull python:3.12-slim
# Docker 不在或缺镜像时退出码 3，不会退回 local
```

默认上限：8 步、8 次模型调用、32 次工具调用。撞上限后用 `baseagent --session ID --resume --max-steps 32 --max-model-calls 32` 接着做，已用计数不清零。会话默认存在 `.baseagent/sessions.sqlite3`（`--db` 可改）。

### 5. 连续对话

```bash
uv run baseagent --root . --mode edit                          # 终端逐行对话
uv run --extra tui baseagent --ui tui --root . --session demo  # 终端界面
uv run --extra web baseagent --ui web --root . --session demo  # http://127.0.0.1:8765/，非本机地址必须带 --token
```

- 默认上限放宽到 16 步、16 次模型调用，剩 2 步时提示模型收尾；显式参数或 `--config` 优先。
- 支持流式的供应商上，回复默认边生成边显示，不必加 `--stream`；`--no-stream` 关闭。中途停下时，已看见的文字作为「已中断、未完成」留下。细节见 [docs/ui.md「流式回复」](docs/ui.md#流式回复)。
- 撞上限时输入 `/continue [N]` 在对话里提高本轮步数和模型调用上限，已用计数不清零、已完成的工具调用不重做；`--budget-cny` 不会因此清零或提高。
- 常用命令：`/status`、`/wait`、`/cancel <id|all>`、`/tell <id> <text>`、`/checkpoints`、`/undo`、`/rewind N`、`/exit`；侧聊 `/side <问题>`、`/side-stop`、`/side-retry`、`/side-end`（见 [docs/side.md](docs/side.md)）。
- 默认是能干活的 Agent：它自己读文件、改代码、跑命令（按 `--mode` / `--allow-write` / `--allow-command` / `--tool-policy` 授权），需要并行或隔离时再派后台 subagent（子 agent），不等它结束就继续，结果自动推送回对话。subagent 默认只拿只读工具，明确需要修改时才允许写入；同一时间只有一个写入者（Agent 自己也算）。Agent 这一轮和它派出的 subagent 共用步数、模型调用和可选的 `--budget-cny`；续跑沿用已花金额。`--no-main-agent` 是不能派 subagent 的单 Agent；`--main-agent` 是旧的只派工主 Agent，仅为兼容保留。完整规则见 [参考手册](docs/reference.md#共享预算) 和 [Agent 与 subagent](docs/router_worker.md)。
- `--session` 可以在三个前端之间接着用；连续对话也可以加 `--backend docker`。

完整行为（Worker 推送、检查点、MCP 首次信任、`AGENTS.md`、模型重试、时间戳约定）见 [参考手册](docs/reference.md)。

### 6. Project Assistant 离线演示

```bash
.venv/bin/python -B scripts/demo_knowledge_search.py
.venv/bin/python -B scripts/build_knowledge_base.py --mock-embedding
.venv/bin/python -B scripts/query_knowledge_base.py "kernel architecture" --mock-embedding
```

mock embedding 只验证流程，不代表检索质量。

## 权限与审批

`--mode` 是现有权限标志的简写，用于一次性任务、`--resume` 和三个对话前端；不传时等同 `read-only`。

| `--mode` | 等价标志 | 模型能看到的写 / 命令工具 |
| --- | --- | --- |
| `read-only` | （默认） | 无；读、`grep` / `glob`、`git_diff`、`git_status`、计划和记忆工具照常可用 |
| `edit` | `--allow-write` | `write_file`、`edit_file`、`apply_patch` |
| `full` | `--allow-write --allow-command`，外加"命令先询问" | 再加 `run_command`、`verify_command`；**这些命令类工具（同时是 destructive 和 open_world 的工具，含 `start_job` 和非只读 MCP 工具）默认先询问**，文件工具、`job_kill` 仍自动执行；`--auto-approve` 恢复不询问。LocalBackend 下 stderr 警告命令不在沙箱里，`/undo` 撤不回命令造成的改动；`--backend docker` 下改为说明命令在容器里、网络是否开启 |

- 未开启的工具不出现在发给模型的工具列表里，硬调用也会返回 `permission_denied`。`publish_memory` / `withdraw_memory` 另由 `--allow-memory-publish` 控制。
- 显式的 `--allow-write` / `--no-allow-write` 等标志与 `--mode` 矛盾时报错（退出码 2）。
- **`--mode full` 的命令默认询问**（见上表），一次性任务停在审批时会打印可直接复制的批准命令，JSON 输出带 `approval_hint`；`--tool-policy` 里对某个命令工具显式 `allow`（或命中的 `argv_prefix` 允许规则）会免去询问，`deny` 始终生效。**注意：** 显式写 `--allow-write --allow-command` 而不用 `--mode full` 时**不会**默认询问。改动前开始、尚未完成的 full 模式回合续跑时会提示配置已变化：加 `--auto-approve` 照旧，或 `--accept-config-changes` 接受新规则。见 [docs/tool_annotations.md](docs/tool_annotations.md)。
- **CLI / TUI / Web 下写文件默认不审批。** 要逐次批准，用 `--tool-policy` 把对应工具设为 `ask`；策略按工具名精确匹配，要拦住全部写入必须同时列出 `write_file`、`edit_file`、`apply_patch`。`--tool-policy` 只能收紧，写 `allow` 打不开 `--mode` 没给的能力。`--backend docker` 下 `--mode` 和 `--tool-policy` 的含义不变，docker 不放宽任何权限，只是命令和文件操作在容器里执行，见 [docs/docker_backend.md](docs/docker_backend.md)。
- 审批绑定调用 ID、轮次、工具名和参数原文、策略指纹；批准不会授予工作区没开的能力。
- **例外：Chainlit 界面**（`uv run --extra ui baseagent-ui`，默认端口 8000）启动时自动生成策略，写入、编辑、`apply_patch` 和命令每次都要点「允许」。它每条消息跑一次性 CLI，没有主 Agent / Worker 和 `/continue`，也不能传 `--mode`、`--tool-policy`、`--watchdog`、`--harness-url`。

## 机器可读输出

一次性任务和 `--resume` 可用 `--output-format json`（结束时 stdout 只有一个对象：`status`、`final_answer`、`error`、`session_id`、`usage`、`exit_code`、`pending_approval`、`schema_version`）或 `jsonl`（每行一个元数据事件，最后一行 `type: "result"`）。日志、trace 和 Worker 输出都走 stderr。退出码：`0` 本轮完成，`1` 未完成或会话错误，`2` 参数错误，`130` 被中断，`3` 是 `--backend docker` 起不来（调用模型之前，不会退回 local）。`--backend docker` 时结果多一个 `backend` 对象（jsonl 另有一行 `backend_ready`），没有这个键就是 local。对话模式和其他运维操作带这个参数会报错。字段和版本规则见 [docs/output.md](docs/output.md)。

```bash
baseagent --root . --mode edit --output-format json "Rename the helper"
baseagent --session S --resume --output-format jsonl | jq -c 'select(.type == "result") | .data.status'
```

## 安全边界

- **LocalBackend（默认）不是沙箱**：开了 `--allow-command`，命令就有当前系统账户的全部文件和网络权限。只在可信的任务和工作区里开启。
- **`--backend docker`**：一次运行一个容器，默认断网，工作区挂到 `/workspace`。Docker 起不来时退出码 3，不会退回 local。容器与宿主共享内核；工作区是 bind mount，命令改动 `/undo` 撤不回；MCP 服务器仍在宿主上跑。真实冒烟尚未跑。见 [docs/docker_backend.md](docs/docker_backend.md)。

| 组件 | 管什么 | 时机 | 默认 |
| --- | --- | --- | --- |
| Watchdog（内置） | 跨步骤的停滞、重复、预算、超时 | 先给提示，超限后以 `aborted_by_watchdog` 结束 | 关闭；`--watchdog` 打开，阈值见 [docs/watchdog.md](docs/watchdog.md) |
| HarnessKnight（外部服务，可选） | 单次提示 / 工具调用的安全判定 ALLOW / REVIEW / BLOCK | 工具进入账本之前；REVIEW 转为逐次审批；提示被 BLOCK 时不发模型请求 | 关闭；`--harness-url URL` 打开，`--harness-fail-mode` 默认 `closed`（服务不可用即拦截），`--harness-timeout` 默认 3 秒；需要鉴权时设 `HARNESS_API_TOKEN` |

两者职责不同、互不依赖：Watchdog 只读取 HarnessKnight 留下的决策计数，没有 HarnessKnight 也能用。

作用范围：两者都作用于一次性任务、连续对话的 Agent（默认模式、`--no-main-agent` 或旧的 `--main-agent`）和它派出的每个 subagent（subagent 继承入口的中间件、审批策略和 Watchdog 设置）；这条路径目前没有专门测试。

- Watchdog 按会话计数：每个 Worker 的 `--watchdog-max-*` 单独计算，不是整轮总额。
- 停滞规则只把写入（`write_file` / `edit_file` / `apply_patch`）和 `verify_command` 算作进展；只读 subagent、旧主 Agent（`--main-agent`），以及连续只读不写的 Agent，连续 5 步没有这两类调用会被停止（默认 Agent 自己写入就照常算进展，规则本身没变）。只读任务请设 `--watchdog-stall-abort-steps 0`。
- HarnessKnight 对 Worker 的调用判 REVIEW 时，Worker 进入等待审批，在对话里逐条确认。

## 库接口

内核 `iter_agent(model, state, *, tools, ...)` 只依赖标准库和 `jsonschema`；`run_agent(...)` 在其上提供持久化、审批、预算和完成门槛。模型适配器有 `OpenAICompatModel` 和 `AnthropicModel`，`CassetteModel` 提供严格的录制 / 回放。

```python
from baseagent.agent import KernelState, iter_agent
from baseagent.kernel import ToolRegistry

class Model:
    def complete(self, messages, tools):
        return {"content": "done"}

state = KernelState(messages=[{"role": "user", "content": "Say done."}])
for event in iter_agent(Model(), state, tools=ToolRegistry()):
    print(event.type)
print(state.status, state.final_answer)
```

适配器、重试与限流、录制回放、子任务、事件日志、取消、完成门槛、会话记忆、工具策略规则和 `WorkspaceBackend` 协议见 [参考手册](docs/reference.md)；模块地图和路线见 [ARCHITECTURE.md](ARCHITECTURE.md)。

## 文档索引

| 主题 | 文档 |
| --- | --- |
| 完整行为契约、默认值与限制 | [docs/reference.md](docs/reference.md) |
| Agent 与 subagent（含旧主 Agent 模式） | [docs/router_worker.md](docs/router_worker.md) |
| TUI / Web 前端 | [docs/ui.md](docs/ui.md) |
| 可打断等待、接回后台任务 | [docs/job_wait.md](docs/job_wait.md) |
| 看工作区图片（`--vision`） | [docs/vision.md](docs/vision.md) |
| 检查点与撤销 | [docs/checkpoints.md](docs/checkpoints.md) |
| `apply_patch` | [docs/patch.md](docs/patch.md) |
| JSON / JSONL 输出 | [docs/output.md](docs/output.md) |
| MCP | [docs/mcp.md](docs/mcp.md) |
| 流式与并行 | [docs/async_react_streaming.md](docs/async_react_streaming.md) |
| Watchdog | [docs/watchdog.md](docs/watchdog.md) |
| Trigger | [docs/triggers.md](docs/triggers.md) |
| Docker 沙箱 / `--backend docker` | [docs/docker_backend.md](docs/docker_backend.md) |
| 评测入口 | [docs/eval.md](docs/eval.md) |
| Terminal-Bench | [docs/terminal_bench.md](docs/terminal_bench.md) |
| Project Assistant | [applications/project_assistant/README.md](applications/project_assistant/README.md) |
| 架构与路线 | [ARCHITECTURE.md](ARCHITECTURE.md) |

## 运行测试

测试不需要密钥，不联网。全量用 pytest（`uv sync` 默认装上 dev 依赖组里的 pytest）：有 9 个模块用了 pytest 的 fixture，`unittest` 加载不了它们；其余用 `unittest` 写的模块 pytest 也照常运行。

```bash
.venv/bin/python -B -m pytest tests -q                                     # 全量
.venv/bin/python -B -m unittest discover -s tests -p "test_kernel*.py" -v  # 内核
.venv/bin/python -B -m unittest discover -s tests -p "test_rag*.py" -v     # RAG
```

`unittest discover` 仍能跑用 `unittest` 写的模块，但会把那 9 个 pytest 模块报成导入失败，不能当全量。两种跑法都不会写真实的 MCP 信任库（`tests/config_isolation.py`）。

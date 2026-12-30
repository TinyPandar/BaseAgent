# ROADMAP

> **状态：** 规划入口，只放接下来做什么。2026-11-19 至 11-22 已完成消息类型、命令级规则、后台任务、OS 沙箱、统一收件箱与插话、Anthropic 接入 CLI（离线）、full 模式命令默认询问；2026-11-26 合入 `/side` 与可打断 `job_wait`；2026-12-01 合入连续对话默认流式。Project Assistant Phase 3（检索评测、CLI、受控 coding、git 历史）已在应用内交付。
> 架构现状见 [ARCHITECTURE.md](ARCHITECTURE.md)，历史证据见 [HARNESS_AUDIT.md](HARNESS_AUDIT.md)，
> Project Assistant 的详细计划见 [PHASE3_PLAN.md](PHASE3_PLAN.md)，对标框架对照见 [docs/reference-frameworks.md](docs/reference-frameworks.md)。本文件不替代它们，只做索引和排序。
> 每条后面的链接指向细节出处；更新状态时改这里，不要再往 ARCHITECTURE.md 追加流水账。

## 一、Project Assistant（Phase 3 已交付）

当前应用：面向个人开发者的知识与项目助理。Phase 1/2（RAG 基础设施、`knowledge_search` 工具包）以及 Phase 3 下列各项已交付，细节见 [应用说明](applications/project_assistant/README.md)。

| 优先级 | 事项 | 说明 | 出处 |
| --- | --- | --- | --- |
| P0 | 真实 embedding 检索评测 | ✅ 已完成：固定语料上的 Recall@k / MRR（含 80 题报告）；Mock 仅用于离线机制测试 | [应用说明](applications/project_assistant/README.md)、[evaluation](applications/project_assistant/evaluation/README.md) |
| P1 | Project Assistant CLI 入口 | ✅ 已完成：仓库内 `python -m applications.project_assistant` 提供 `index` / `status` / `ask` / `history`；不改变发行包或默认 `baseagent --tool-package` | 同上 |
| P1 | 受控 coding 验收场景 | ✅ 已完成：离线脚本模型与可回放 cassette | 同上 |
| P2 | git 历史进度恢复 | ✅ 已完成：只读 git 历史工具与 `history` 子命令 | 同上 |

应用侧还没做的是 chunk 预算和增量索引。生成回答质量的离线评分脚手架和 `--live` 路径已经有；2026-12-10 已用自托管模型跑过 80 题（MiniCPM5 思考关 / 开、Qwen3.8-27B 思考关；Qwen 思考开没跑完），用离线分层指标打分、没判答案对错，结果见 [README「评测数据」](README.md#评测数据)。付费 API 上的分数需另授权，不要当成「评测工具不存在」。

## 二、下一步（框架补强，建议近期做）

**总原则：先把单 Agent 做扎实，再决定要不要主 Agent / Worker 这一层。** 对话默认已改为"能干活的 Agent + 按需 subagent"（2026-12-02，分支 `plan/agent-subagent`，见下方"主 Agent / Worker 结构整理"）；旧的"只对话、只派工的主 Agent"只在 `--main-agent` 下保留。建议顺序：

| 顺序 | 事项 | 理由 |
| --- | --- | --- |
| 1 | 内部消息类型（含 tool_use/tool_result 不变式） | ✅ **已完成（2026-11-21）**：类型、模型请求前的配对检查、孤儿调用修复、加载/恢复时校验都已接入 |
| 2 | 统一 inbox + 单 Agent 可打断 + 插话的安全注入 | ✅ **已完成（2026-11-22）**：见 [docs/inbox.md](docs/inbox.md)。运行中输入不再被拒绝：普通一行注入本轮（下一次模型调用前、整批工具都有结果之后），`/queue` 排到下一轮，本轮结束时没送达的自动成为下一轮；Worker 结果、`/tell`、任务通知并入同一收件箱，未送达内容随会话保存；终端 CLI 后台跑回合、继续读输入。**剩余：** 默认对话的插话直接交给正在干活的 Agent（2026-12-02）；旧 `--main-agent` 形态下插话交给的主 Agent 不直接干活，对干活的 subagent 仍要 `/tell`；后台线程的 Ctrl+C 用异步异常实现，模型请求发出后要等它返回才生效 |
| 3 | `/side` 侧边对话 + 可被插话打断的 `job_wait` + 插话时命令转后台 + `/jobs`、`/kill` | **大部分已完成。** `/side`（2026-11-26，见 [docs/side.md](docs/side.md)）、可打断 `job_wait`（2026-11-26，见 [docs/job_wait.md](docs/job_wait.md)）、插话时命令同进程转后台（2026-11-25，见 [docs/background_jobs.md](docs/background_jobs.md#用户插话时-run_command-转后台)）已交付（离线验收）。<br>**已交付边界：** 开启 `--background-jobs`、本地适用 `run_command` 已跑满 1 秒且收到本 Agent 用户 steer 时提前接管同一进程，不重启、不等原超时；调用返回后仍须整批工具有结果才送达。主线输入不自动改变 Worker，queue/tell/任务通知不触发。禁用或拒绝接管时继续按原超时/取消规则；后台任务仍用现有工具查看/停止。<br>**未做：** 聊天命令 `/jobs`、`/kill <任务id>`（不经过模型显式查看/停止任务）；`job_input`（写 stdin）仍后置。不要据此认为第 3 组已经全部做完。 |
| 4 | 权限补强 | **命令级规则与 deny 审计（11-19），工具属性标签、关键路径保护、OS 沙箱（11-21），full 模式命令默认询问（11-22）已完成**；剩 LLM 分类器、沙箱真机验证与 Windows 实现、`--allow-write --allow-command` 是否也默认询问（待定） |
| 5 | Anthropic 接入 CLI / 真实验证 | ✅ **CLI 接入已完成（2026-11-22，离线测试）**：见 [docs/providers.md](docs/providers.md)。**剩余：** 真实 API 验证（需要密钥和少量费用，`scripts/anthropic_smoke.py --yes-spend-money`）：确认回传思考块在真实工具循环里被接受、思考 token 的用量字段名、拒绝时的返回格式、当前模型实际支持的思考参数；Anthropic 的 `--stream` |
| 6 | 对话默认改为能干活的 Agent，Worker 变为它按需派生的可选 subagent；再做 summary 模式、失败账本、worktree 并行写 | **第一步已完成（2026-12-02，离线验收，分支 `plan/agent-subagent`）**：默认 Agent 拥有入口工具并可派 subagent，`--no-main-agent` 单 Agent 不变，`--main-agent` 旧模式和旧会话保持原样，见 [docs/router_worker.md](docs/router_worker.md)。**未做：** summary 模式、失败账本、worktree 并行写、subagent 上下文继承 |

### 权限与安全（现状偏薄）

> 对标见 [docs/reference-frameworks.md](docs/reference-frameworks.md)。目标是**三层**：规则（deny 在任何模式都生效）→ OS 沙箱（不可用时 fail closed）→ 可选分类器（规则优先，分类器兜底；连续拦截退回人工；分类器失败即拒绝）。子 agent 继承父级实时权限，不能靠派生绕开。

现有：`--mode`（read-only / edit / full）、`ToolPolicy`（allow/deny/ask + 条件规则）、参数绑定的逐次审批、Docker 后端。缺口：

| 事项 | 说明 |
| --- | --- |
| ~~命令级规则~~ ✅ 2026-11-19 | 已加 `argv_prefix` 与可选 `"precedence": "strictest"`；放行 shell/解释器前缀会告警。见 [docs/command_rules.md](docs/command_rules.md)。剩余局限：前缀规则是弱黑名单（`/bin/rm`、`git clean` 绕得过），规则按工具名配置，新命令工具需单独列出。 |
| 本地后端 OS 沙箱 | ✅ 2026-11-21：`--sandbox off\|read-only\|workspace-write`（默认 off），macOS `sandbox-exec`、Linux `bwrap`，保护路径只读、默认断网（`--sandbox-network` 打开），不可用时退出码 3、不退回不受限执行；后台任务也走同一沙箱（`keep_running` 在沙箱下拒绝）。见 [docs/sandbox.md](docs/sandbox.md)。**剩余：** macOS/Linux 只做了单元测试、未在真机验证；原生 Windows 没有实现（报不可用）；不限制读取、继承环境变量（含密钥）；网络只能全开或全关，没有域名白名单；MCP 服务器、hooks、进程内文件工具不在沙箱里；沙箱下的 `keep_running` |
| 工具属性标签 | ✅ 2026-11-21：每个工具有 `read_only` / `destructive` / `idempotent` / `open_world`（MCP 语义，未标注取保守默认）；`--tool-policy` 可加 `"annotations": {"destructive": "ask"}`（只能 ask/deny，deny 绝对）；MCP 服务器自带的提示只作展示，不放宽权限。发给模型的 schema、能力契约和策略指纹在不用新功能时逐字节不变。见 [docs/tool_annotations.md](docs/tool_annotations.md) |
| 关键路径删除保护 | ✅ 2026-11-21：内置、始终生效（不受模式、策略、审批影响），直接拒绝删除磁盘根、工作区根、家目录、`.git`、`.baseagent` 的命令（`rm -r`、`rmdir /s`、`del /s`、`Remove-Item -Recurse`、无路径的 `git clean -fdx`、`find -delete`，含 `sudo`/`sh -c`/`cmd /c` 包装）。**局限：** 是 argv 层面的尽力检查，不是沙箱；变量、命令替换、`python -c`、`mv`、`rsync --delete` 等抓不到；偏严格，可能误拦 |
| `full` 模式默认更安全 | ✅ 2026-11-22：`--mode full` 下同时是 destructive 和 open_world 的工具（`run_command`、`verify_command`、`start_job`、非只读 MCP 工具）默认询问，文件工具（有 `/undo`）和 `job_kill` 仍自动；`--auto-approve` 恢复原行为（此时策略逐字节不变）；对某个命令工具显式 `allow` 或命中 `argv_prefix` 允许规则可免询问，deny 始终生效；一次性任务停在审批时打印可复制的批准命令。旧的未完成 full 回合续跑会提示配置变化。自动化脚本（本地 Docker 评测夹具、Docker 演示）已加 `--auto-approve`。**待定：** 显式 `--allow-write --allow-command` 不经 `--mode full` 时不询问，是否也要覆盖 |
| 内置 LLM 分类器（auto 模式） | 现仅有可选外部服务 HarnessKnight（默认关闭）。参照 Claude Code `auto`：规则 → 内置自动放行 → 分类器；默认拦 `curl \| bash`、force push、生产部署；连续 3 次/累计 20 次拦截退回人工；失败/无裁决即拒绝 |
| deny 规则全模式生效 | ✅ 2026-11-19 审计：`--mode full`、审批、Gateway、Intersection（Worker/子任务）、EditToolPolicy、HarnessKnight 均无法把 deny 变成 allow，已补测试（`tests/test_command_rules.py`）。关键路径保护见上（2026-11-21） |

### 内部消息类型与子 agent 并行

| 事项 | 说明 |
| --- | --- |
| 内部消息类型 | ✅ **已完成（2026-11-19 / 11-21）**：`kernel/messages.py`（仓库 3764 条夹具消息逐字节往返一致）；每次模型请求前检查工具调用配对，不合格不发请求、状态 `NEEDS_RECOVERY`；孤儿调用（后面跟了新消息）在新一轮开始或恢复时补一条"未执行"的错误结果，开始执行但没结束的不改动、交给恢复流程；加载会话时逐条校验、恢复补结果后再查配对；存储格式不变。顺带修复 Watchdog 提示插在工具调用和结果之间的问题。见 [docs/messages.md](docs/messages.md)。**剩余：** 内核内部仍用 dict，类型只用于校验；运行中途产生的孤儿调用只拒绝不修复；在历史中间补结果会让覆盖那段的历史摘要和按位置替换的大输出失效（退化，不报错）。**待决：** 以消息为主，还是像 dsh 那样以追加式事件日志为主、消息只是投影（压缩只改视图、保留原始事实）。 |
| 并行写 Worker（worktree 方案） | 每个写 Worker 一个 git worktree + 分支，单写者规则改为"每 worktree 单写"；结束产出分支，不自动合并。**依赖上面的权限补强。** |
| Worker 上下文模式 | 现在只有"新建"（只带任务字符串）。参照 Codex `fork_turns: none / N / all`，改成连续旋钮（默认 none，常用"带最近 N 轮"）；默认配自动"失败账本/死胡同"；`all` 后置——要便宜需与父 agent 共享相同系统提示和工具列表（缓存前缀），与"子 agent 工具更少"冲突，Claude Code 的 fork 即继承完全相同的工具池。 |
| 侧边对话 `/side`（fork 历史） | ✅ **已完成（2026-11-26）**：用户直接触发的独立侧聊，答案不回写主线，预算单独计。见 [docs/side.md](docs/side.md)。 |
| 插话/引导的安全注入 | ✅ **已完成（2026-11-22）**，见上方顺序表第 2 项与 [docs/inbox.md](docs/inbox.md)。原计划：**两种语义都支持**：注入当前轮（下一个思考步，参照 Codex Enter）与排队到下一轮（参照 Codex Tab / Claude Code 默认）；steering 与取消作为实时控制事件，与持久事实分开（参照 dsh）。插话先入队，只在安全边界注入（所有 tool_use 已有 tool_result、或回合结束、或新一轮开始前），与 tool_result 合并为同一条 user 消息，文本在后并标注来源；等审批/被中断时先补合成 tool_result。内核不变式（每个 `tool_use` 在下一次模型调用前必须有对应 `tool_result`）已于 2026-11-21 接入，插话注入可以依赖它兜底。 |
| 长任务与中断语义 | ✅ **①已完成（2026-11-19 / 11-21）**：`--background-jobs` 增加 `start_job`/`job_list`/`job_output`/`job_kill`，任务不随轮次结束或取消而终止；`run_command` 超时把同一个进程转为后台任务（`sleep`、取消、达到上限时仍杀掉）；任务信息写盘，重启后按 PID + 进程创建时间判断（防 PID 复用，身份不明的不允许 kill）；`keep_running=true` 的任务在 harness 退出后继续运行；完成通知只送达一次、带退出码和输出结尾；可在 OS 沙箱里运行。见 [docs/background_jobs.md](docs/background_jobs.md)。**剩余：** Docker 后端；沙箱下的 `keep_running`；`job_input`；超时前输出每个流只留 20 KB 且不交错；POSIX 路径只在 Windows 上测过；②③④。原计划：① 长命令（如模型训练）做成后台作业：`job_list` / `job_output` / `job_kill`（命名参照 dsh），进程生命周期与对话轮次解耦，用户插话不会杀进程；**命令超时转入后台而不是杀掉**（参照 Claude Code，`sleep` 除外）；完成通知可唤醒空闲 owner 或进入下一步 inbox。② 区分三种用户意图：补充信息（注入）、暂停/等待（不动进程）、终止（需明确指令，杀有副作用的进程前先确认）。③ 默认开启 Watchdog 的 stall/repeat 规则；给模型 `ask_user` / `give_up(reason)` 工具，遇阻塞主动停下问人。④ 同一命令连续失败后提示换思路（接失败账本）。 |
| 主 Agent / Worker 结构整理 | ✅ **默认入口已改（2026-12-02，离线验收，分支 `plan/agent-subagent`）**：新对话默认是能直接读写、跑命令、可随时打断的 Agent，同时可以派后台 subagent（复用现有 Worker：立刻返回 id、结果推送、深度 1、只读可并行、单写者——Agent 自己也算写入者、超出拒绝不排队）；Agent 自己的调用和当轮 subagent 共用一份预算。`--no-main-agent` 仍是不能派工的单 Agent；旧的只派工主 Agent 只在 `--main-agent` 下保留，已有会话按记录的模式打开。一次性 `baseagent "task"` 不受影响。见 [docs/router_worker.md](docs/router_worker.md)。**剩余：** Worker 只带任务字符串（上下文继承旋钮）、只能单写者（worktree 并行写）、失败账本；内部类型名和工具名（`WorkerManager`、`delegate_task`、`w1`）没有改名；`--main-agent` 何时删除待定。过程文案已对齐（2026-12-03）：CLI / TUI / Web 的状态栏、消息前缀、流式草稿、审批、退出、插话、撤销、`/continue` 和 `/status` 在默认与 `--no-main-agent` 下说 Agent / subagent，「主 Agent」「Worker」只在 `--main-agent` 下出现。 |

### 模型适配

| 事项 | 说明 | 出处 |
| --- | --- | --- |
| Anthropic 适配器接入 CLI / config | ✅ **已完成（2026-11-22，离线测试）**：CLI 读 `ANTHROPIC_API_KEY`（以及 `ANTHROPIC_BASE_URL`、`ANTHROPIC_MODEL`），见 [docs/providers.md](docs/providers.md)。剩余是真实 API 验证（需另授权） | [docs/providers.md](docs/providers.md) |
| Anthropic 真实 API 验证 | 现有测试用脚本模型，真实验证未补齐 | [HARNESS_AUDIT](HARNESS_AUDIT.md) |

### 框架验收收尾

| 事项 | 说明 | 出处 |
| --- | --- | --- |
| 内核独立性真实验证 | 仓库外最小包树 + 干净 venv 只装 jsonschema，验证导入来源 | [ARCHITECTURE](ARCHITECTURE.md) 路线表第 1 行 |
| 打包与新项目起手式 | 公共 API、工具/配置/测试模板，第二个真实 agent 迁移验证 | 路线表第 4 行 |
| 统一库级 `build_agent(config)` | 核对是否需要补齐；无实际需求不新增 YAML 依赖 | 路线表第 5 行 |

## 三、后置 / 候选（按需要再做，不是前置条件）

| 事项 | 说明 | 出处 |
| --- | --- | --- |
| 最薄常驻 runtime | SQLite TaskStore + 状态机 + 单 worker；submit/list/status/cancel | [ARCHITECTURE](ARCHITECTURE.md) 路线表第 6 行 |
| 模型最大在途并发控制 | 现在令牌桶只限速率，不限在途请求数 | [DEVELOPMENT_HANDOFF](DEVELOPMENT_HANDOFF.md) §5 |
| Redis / 消息队列 / 统一容器 / 分布式执行 | 均未实现 | 同上 |
| 检索优化 | 混合检索与可选重排已交付；还剩 chunk 预算、增量索引 | [应用说明](applications/project_assistant/README.md) |
| LLM Router、并行子任务、插件市场 | 按需要引入 | [ARCHITECTURE](ARCHITECTURE.md) 分层约束 |
| 看图阶段二：对话里直接发图 | `--vision` / `view_image`（工作区图片，离线验收，2026-12-18 合入 master）之后：`/image`、Web 上传；另有图片目录随会话删除的清理（与 `spill/` 一起）、真实 DeepSeek 冒烟（需授权） | [docs/vision.md](docs/vision.md) |

## 四、Personal Assistant 阶段（远期）

应用范围见 [ARCHITECTURE.md](ARCHITECTURE.md)「个人 assistant 的应用范围」：科研检索、多项目看板、日程提醒。CLI 优先，网页和消息入口后置。

### 记忆系统（决定：留到这一阶段再做，不在 kernel 里预埋）

- **前提：** 依赖常驻 runtime 和跨会话的真实长期数据。
- **现有地基：** 共享记忆（`publish_memory` / `withdraw_memory` / `search_shared_memory`，发布需 `--allow-memory-publish`）、会话库、上下文压缩与溢出。
- **实现位置：** 做成可插拔能力模块，经 `capabilities` 装配，不改 kernel。
- **要设计的内容：**
  1. 分层：工作记忆（当前上下文）、会话记忆、长期事实与偏好、情景记忆
  2. 写入策略：自动提取 + 用户确认；过期、合并、冲突处理
  3. 检索：混合检索 + 重排，控制注入上下文的预算；长程记忆优化
  4. 隐私与权限：哪些记忆可跨任务、跨 Worker 共享，沿用"显式发布"思路

## 维护约定

- 完成一项就从上表移走，并在 `docs/reports/` 或提交信息里留证据，不在本文件写流水账。
- 新增想法先放"后置 / 候选"，决定要做再提升优先级。
- 与其他文档冲突时，以本文件的状态为准，并回头修正那份文档。

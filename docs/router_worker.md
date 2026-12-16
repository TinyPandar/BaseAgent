# Agent + 按需派生的后台 subagent（全双工）

无参数连续对话（`baseagent`，以及不带问题的 `python -m applications.project_assistant ask`）默认是一个**能自己干活的 Agent**：它拥有入口已授权的全部工具（读、写、命令等按 `--mode` / `--allow-write` / `--allow-command` / `--tool-policy` 走），简单问题直接回答、直接读文件改代码跑命令；需要分头或隔离时，再派一个后台 subagent（子 agent），**不等它结束就继续工作和对话**，subagent 的结果之后自动推送回对话。一次性 `baseagent "task"` 仍是原来的单 Agent 路径，不挂派工。

文档和界面里说「subagent / 子 agent」；内部类型名和工具名仍叫 worker（`WorkerManager`、`delegate_task`、`message_worker`、id `w1`），本轮没有改名。

## 三种对话模式

| 模式 | 怎么进入 | Agent 自己的工具 | 能否派 subagent |
| --- | --- | --- | --- |
| `agent`（默认） | 新对话不写模式开关 | 入口已授权的全部工具，加 `delegate_task`、`message_worker` | 能 |
| `single-agent` | `--no-main-agent` | 入口已授权的全部工具 | 不能（没有 `delegate_task`） |
| `main-agent`（旧模式） | `--main-agent` | 只有 `delegate_task`、`message_worker` | 能，且只能靠派工干活 |

`--main-agent` 只为兼容旧会话和需要旧行为的测试而保留，不再推荐。

## 职责

| 角色 | 做什么 | 不做什么 |
| --- | --- | --- |
| Agent（默认） | 自己回答、读、改、跑命令；需要并行或隔离时调用 `delegate_task(task, allow_writes=false)`，立刻告诉用户派了谁，然后继续；下一步离不开某个结果时用 `wait=true` 同步等它；用 `message_worker(task_id, text)` 给运行中的 subagent 补要求；结果送回后接着做答应过的事（汇总、继续改） | 不为一个简单问题、一次读文件或一个小改动派 subagent；不编造 subagent 结果；subagent 成功后不重做同一件事；有可写 subagent 在跑时不自己写（见「并发规则」） |
| 主 Agent（`--main-agent`） | 闲聊和澄清直接回答；需要仓库时派工；转述推送回来的结果 | 没有 `read_file` / `grep` / `glob` / `edit_file` / `write_file` / `apply_patch` / `run_command` |
| subagent（Worker） | 用入口已授权的工具完成任务，最后写一段汇报 | 不直接对用户说话；不能再派生 subagent（深度 1）；不会多出入口没有的工具 |

subagent 没有类型，区别只在本次是否允许写入：

- `allow_writes=false`（默认）：只拿入口工具里的只读子集（`retry_safe` 的工具）。即使开了 `--allow-command`，只读 Worker 也拿不到 `run_command`。
- `allow_writes=true`：只在用户明确要求改文件或跑命令时使用。Worker 拿到入口工具全集；写入仍要过 `--allow-write` / `--allow-command` 和 `--tool-policy`，要审批的调用照常停下等审批。
- 文件检查点：Worker 派出时记下主 Agent 当前的轮次号（`main_turn`），它用 `write_file` / `edit_file` / `apply_patch`（含删除）写的文件记在主会话这一轮的检查点里，并标出 `worker_id`；哪怕它在后面几轮才真正写。`/undo` 按主轮次撤销；有可写 Worker 在运行或等待审批时拒绝撤销。见 [checkpoints.md](checkpoints.md)。

「什么时候派、什么时候自己做」由提示词约束模型（默认模式是入口系统提示后面加一段 `SUBAGENT_PROMPT`），这不是硬保证。硬保证在工具面和执行边界：只读 subagent 没有写入工具；subagent 没有派工工具；可写 subagent 活跃时 Agent 自己的破坏性工具被拒绝；旧主 Agent 只有 `delegate_task` 和 `message_worker`。

下文讲派工、推送、并发和预算时说的「主 Agent」，指派出 subagent 的那个 Agent：默认模式下就是能干活的 Agent，`--main-agent` 下是旧主 Agent，两者在这些规则上完全相同。

## 一次派生的时序

```text
用户            对话线程(Agent)                     WorkerManager              subagent 线程 (会话 <sid>-w1)
 │ "查一下 X" ─▶ │ run_agent(Agent 一轮)              │                          │
 │               │──delegate_task(task)────────────▶│ 检查上限/单写者/预算       │
 │               │◀─{task_id:"w1",status:"running"}─│──启动线程────────────────▶│ run_agent(worker 会话)
 │               │ 继续自己读文件/改代码（同一轮）    │                          │ 读文件、搜索……
 │◀─"已派出 w1…"─│ 本轮结束，回到提示符               │                          │ ……
 │ "你好" ──────▶│ Agent 正常回答（不被阻塞）         │                          │ ……
 │◀─"你好！"─────│                                   │◀─结束：摘要/引用/路径──────│
 │◀─"[w1 已完成] …"  Agent 已停下：推送作为系统附加消息交给它，接着做（同一轮，不是新一轮）
 │◀─"w1 查到了：…"─│                                  │                            
```

Agent 在同一轮里还在工作时 subagent 就结束了，推送在 Agent 下一次模型调用前直接送达这一轮（见下面第 4 点）。Agent 已经停下时，推送立即让它接着处理，规则见 [inbox.md「subagent 结果接着处理」](inbox.md#subagent-结果接着处理2026-12-16)。stdin 不是终端的顺序输入（管道、脚本）不自己接着处理，推送随下一行用户消息送达。

**同步派生：** `delegate_task(task, wait=true)` 在这次工具调用里等 subagent 结束，结果（推送里同样的字段，外加 `waited` 秒数）直接作为工具结果返回，不再作为推送送一遍。用户发来新的一行、回合被取消、时限到了或 subagent 停下等审批时，等待提前结束：工具结果是 `status: running` 加 `wait_ended`（`interrupted` / `cancelled` / `deadline` / `awaiting_approval`），subagent 继续跑，结果之后照异步规则送达。要并行就不加 `wait`，多个 subagent 各自派出。

1. 主 Agent 调用 `delegate_task`。`WorkerManager` 检查并发规则和预算，分配 id（`w1`、`w2`……），为 Worker 建一个普通会话 `<主会话 id>-w<n>`（同一个 SQLite 库），然后在后台线程里对它跑 `run_agent`。工具调用立刻返回 `{task_id, status: "running", allow_writes, limits}`。
2. Worker 会话有自己的 turn、账本、spill 和上下文窗口，沿用入口的系统提示（加 Worker 汇报要求）、中间件、spill/compaction/guard 配置和 `--tool-policy`。Worker 不流式输出（流式片段会从后台线程打进输入行）。
3. Worker 结束、失败、被取消或停在审批时，`WorkerManager` 生成一条推送：现有摘要字段加 worker id —— `task_id`、`status`、`summary`（最多 4000 字符）、`summary_truncated`、`citations`、`paths`、`call_ids`、`spill_refs`；失败/取消时多一个 `detail`（例如 `max_steps_exceeded`、`shared_max_model_calls`）。不带工具原文；完整输出留在 Worker 会话的账本和 spill 文件里。
4. 推送有两个去处：
   - **终端**：两次提示之间打印 `[w1 已完成] 摘要…`、`引用:`、`路径:`；失败和取消用中文说明原因和能否重试（stderr）。
   - **主 Agent 上下文**：推送进主 Agent 的收件箱（[inbox.md](inbox.md)）。主 Agent 正在回复时，在它下一次模型调用前送达（工具结果都齐了之后，和用户插话合成一条消息）；空闲时，终端 CLI、TUI、Web 立即用它让 Agent 接着处理（只有推送标题和 JSON，不算新一轮，见上）；顺序输入（管道）和用户取消的 subagent 则等下一条用户消息，发出时前面附上
     ```text
     [worker 推送：系统自动附加的结果，不是用户输入]
     {"task_id": "w1", "status": "completed", "summary": "...", "citations": [...], ...}
     [用户消息]
     <用户原文>
     ```
     它是这一轮用户消息的一部分，按现有上下文规则（spill、Layer 2 压缩、窗口裁剪）进入主 Agent 窗口，没有新的上下文通道，也不改压缩默认值。随用户消息送达的推送不触发额外的模型调用；让 Agent 接着处理的推送每次多一次模型调用，记在派出 subagent 那一轮的共享预算里，用户两条消息之间最多 8 次。

## 并发规则

- `--max-workers N`（连续对话默认 2）：同时「活跃」（运行中或等待审批）的 subagent 上限。
- 只读 subagent 可以并行；同一时间最多一个 `allow_writes=true` 的 subagent。
- **同一时间只有一个写入者，Agent 自己也算**（默认模式）：有可写 subagent 活跃时，Agent 自己的破坏性工具（注解 `destructive`：`write_file` / `edit_file` / `apply_patch` / `run_command` / `verify_command` / `start_job` / `job_kill` / 共享记忆的发布与撤回，以及没有注解的 MCP 工具）一律被拒绝，结果是失败，消息以 `rejected: single_writer (subagent w1 holds write tools)` 开头，`data` 里有 `{"status": "rejected", "reason": "single_writer", "writer": "w1"}`。读取和只改会话自身状态的工具（`update_plan`、笔记、`job_wait`、`job_settle` 等）照常可用；只读 subagent 不挡 Agent 写入。这个检查在调用真正执行的地方做（`SingleWriterMiddleware`），所以一个要先审批的调用（例如 `--mode full` 下的命令）会先问审批、批准后才被拒绝；不改权限策略本身。
- 超出时 **拒绝，不排队**：`delegate_task` 返回失败，消息以 `rejected: max_workers (2/2 active: w1, w2)` 或 `rejected: single_writer (w1 already holds write tools)` 开头，`data` 里有 `{"status": "rejected", "reason": ...}`。主 Agent 把原因告诉用户（等推送，或 `/cancel` 一个再问）。

**为什么拒绝而不排队**：排队意味着一个「已接受但没开始」的状态，要决定它何时用哪一轮的预算、退出时怎么处理、重启后要不要自动开跑、审批顺序如何——每一项都是新的隐式行为。拒绝只有一个结果，原因原样回到对话，用户和主 Agent 都看得见、能决定下一步。

## 预算共享

- **每一轮主 Agent 一份共享预算**（`TurnBudget`）：这一轮主 Agent 自己的调用，加上这一轮派出的所有 subagent，共用 `--max-model-calls`、`--max-steps` 和（可选）`--budget-cny` 的总额。连续对话默认 16 / 16，`--budget-cny` 默认不开。默认模式下 Agent 自己读写、跑命令的每一步和每次模型调用都从这份预算里扣，不是另一份不限额的预算：它自己先干得越多，留给这一轮 subagent 的就越少，用完时 `delegate_task` 直接失败（见下一条）。默认额度没有因为 Agent 能干活而调高，复杂任务更早用完时用 `/continue`。
- 计数在真正派发模型请求的边界（最内层中间件 `SharedBudgetMiddleware`）上原子加锁检查；并发下合计绝不超过上限。被节点自身上限拒绝、没有真正派发的调用会退还。
- 派出 Worker 时为主 Agent 的回复**预留 1 次**模型调用和步数：Worker 拿不到这一次，主 Agent 的下一次调用用掉预留。单个 Worker 的上限仍是 `min(12, 剩余 − 1)`，工具调用 `min(24, 主 Agent 本轮剩余工具额度)`；剩余不够时 `delegate_task` 直接失败，主 Agent 用已知信息回答。
- 下一条用户消息开新的一轮、新的一份预算；已经在跑的 Worker 继续用它出发那一轮的预算。
- **续跑不清零**：续跑一个没完成的轮次（再发一条消息、`/continue`、`--resume`）时，同一进程里沿用这一轮仍在用的那份预算；重启后按会话里已保存的用量重建——主 Agent 这一轮的计数和 token，加上这一轮派出的每个 Worker 会话的计数和 token。所以已花的 CNY、Worker 已用的步数和模型调用都照算，主 Agent 和 Worker 都不会因续跑多拿额度。之后用 `--resolve-usage` 补记的用量也算进去；这一轮里还有没报告用量的调用时，带 `--budget-cny` 的续跑一律拒绝。
- `/continue [N]` 只把这一轮共享的步数和模型调用在**已用总数**（主 Agent + Worker）之上再加 N，从不提高 CNY 上限。CNY 上限跟着这一轮走：续跑时不写 `--budget-cny` 就沿用原上限；要接着花钱，只能显式写更大的 `--budget-cny` 重新进入同一个 `--session`。
- 主会话的 `metadata.budget_turns` 记下每一轮的共享上限、CNY 上限和主 Agent 自己的用量：保留最近 50 轮，另外凡是还有没完成的 Worker（等审批、失败、取消，之后还可能续跑）的轮次一律不删。每个 Worker 会话自己也带着出发那一轮的 CNY 上限和共享上限（`metadata.turn_budget`），所以主会话的记录即使缺失，上限也不会丢、不会变成不限额。
- 同一轮的主 Agent 和 Worker 在一个进程里永远共用一份预算：每一轮的那份按轮次号登记在 `WorkerManager.turn_pool` 里，查找和重建都在同一把锁下进行。主 Agent 续跑这一轮、`/status`、重启后被批准的 Worker，谁先来谁重建，其余的等它建完直接用同一份；并发顺序不影响结果。新的一轮在创建时就按自己的轮次号登记，不会和上一轮混在一起。
- 直接续跑 Worker 会话（`--session <主会话>-w<n> --resume`，工具配置不同，需要 `--accept-config-changes`）也记在派出它的那一轮主 Agent 预算上：按主会话和这一轮所有 Worker 会话的用量重建，沿用这一轮的 CNY 上限和共享上限；只有显式写更大的 `--budget-cny` 才能接着花钱。Worker 会话里没有 `main_turn`（打标签之前的旧会话）时，到主会话的 Worker 登记表（`metadata.workers`）里按会话 id 找它属于哪一轮，找到了照上面算。
- **恢复不出来就不放行，不会变成不限额。** 两种情况算「恢复不出来」：Worker 会话和主会话登记表里都查不到它属于哪一轮（`worker_turn_unknown`），或者要续跑的是更早的一轮、而主会话没保存那一轮主 Agent 自己的花费（`main_turn_record_missing`，只会出现在有这份记录之前的旧会话里）。这时预算一次请求、一步都不放行，停在 `max_tokens_exceeded`，`shared_budget_exhausted.reason` 是 `budget_unknown`，提示写明原因和办法：显式写 `--budget-cny <上限>` 重新进入同一个会话。显式给了上限，就按还能查到的用量（这一轮各 Worker 会话自己的计数）记账，查不到的那部分不算——这是用户明确接受的取舍。
- 旧会话的兼容行为：当前这一轮总能从会话计数完整重建，照常续跑（`/continue`、再发一条消息、`--resume` 都一样）；有记录的更早轮次照常重建。只有上一条说的两种情况需要显式 `--budget-cny`。
- 预算只在一个进程内共享。同一轮的主 Agent 对话和直接续跑的 Worker 如果在两个进程里**同时**跑，两边各自按启动时已保存的用量计算，互相看不到对方正在花的钱；请不要这样并行续跑。
- `--budget-cny` 按模型报告的用量和 qwen-plus 价格（输入 0.8、输出 2 元/百万 token，与评测 metering 相同）累计，**每次派发前**（步数检查时就先查）检查是否已花完；花完后不再发起新的模型请求。
- **CNY 不是硬性封顶**：一次请求的费用要等它返回、报告用量后才知道，所以检查只能挡住下一次请求。最后一次被放行的请求（并行时每个 Worker 各一次）可能把总额推过上限，这部分已经发出去，照样计费，也不会退。花费按 qwen-plus 价格估算，不是 provider 账单；换了模型或价格，实际费用会不同。某次调用没报告用量时，后续调用一律拒绝。模型调用次数和步数是精确上限，CNY 不是。
- 共享额度用完的 Worker 记为 `failed`，`detail` 是 `shared_max_model_calls` / `shared_max_steps` / `shared_budget_cny`，中文说明会写清楚是「这一轮的共享额度」而不是 Worker 自己的上限。

## 对话命令

| 命令 | 作用 |
| --- | --- |
| `/status` | 对话模式（`Mode: agent — …`，TUI 状态栏和 Web 页头显示同一段文字），会话用量，最近一轮的共享预算，以及**所有** Worker：id、状态（`running` / `awaiting_approval` / `completed` / `failed` / `cancelled`，后接中文）、已用时间、模型调用/步数/工具调用的已用/上限、是否可写、任务开头 |
| `/wait` | 阻塞到没有运行中的 Worker（Ctrl+C 只停止等待，不停 Worker），然后打印推送 |
| `/cancel <id>` / `/cancel all` | 取消；状态记为 `cancelled`。`run_command` 起的子进程通过取消令牌被整组杀掉并回收，不留孤儿进程 |
| `/tell <id> <text>` | 给运行中（或等待审批）的 Worker 补要求：进那个 Worker 的收件箱（source `lead`），在它下一次模型调用前注入为 `[主 Agent 转达的补充要求]`。已结束的 Worker 返回明确错误 |
| `/queue <text>` | 主 Agent 正在回复时，把这行排到这一轮结束后作为新的一轮；不带 `/queue` 的普通行则插进正在进行的这一轮。见 [inbox.md](inbox.md) |

主 Agent 的 `message_worker(task_id, text)` 与 `/tell` 走同一条路径。

插话：用户在对话里打的普通一行，永远交给对话里的这个 Agent（默认模式下就是正在干活的 Agent），按 [inbox.md](inbox.md) 的规则在它下一次模型调用前送达；不会因为「有 subagent 在跑」被拒收，也不会自动转给某个 subagent。要给某个 subagent 补要求，用 `/tell <id> <text>`（或让 Agent 调 `message_worker`）。

取消的边界：Worker 在工具里（例如 `run_command`）会立即停；正在等一次模型 HTTP 响应时，要等这次调用返回后才停（适配器能感知取消的除外）。`/cancel` 最多等 10 秒，之后仍把状态记为 `cancelled`（`detail: cancel_requested`），线程收尾后不会再改回别的状态。

## 审批

- 任一 subagent 的待审批调用都显示在对话里：`Approval required: write_file`、`requested by: subagent w2 (session demo-w2)`、任务开头、参数预览、call id，提示符是 `Allow write_file for subagent w2? [y/N]`。旧 `--main-agent` 会话沿用 `worker w2` / `Worker w2` 的叫法。
- 多条待审批按到达顺序**逐条**问；`y` / `N` 只作用于当前显示的那条（它记住的是这条的 Worker 会话、call id 和请求摘要），后面还有几条会提示。
- 停在审批的 Worker 不占线程，其它 Worker 和对话都不被它阻塞；审批只在两次提示之间提问，回答后那个 Worker 在后台继续。
- 审批提示处输入结束（EOF）时，这条保持待定；用同一 `--session` 再进对话会重新逐条询问。

## 终端不乱序（选择和理由）

推送和 Worker 的工具跟踪行**只在两次提示之间打印**：Worker 在后台产生的输出先进队列，下一次显示提示符前统一打印。真实终端上还多一步：如果提示符正显示且输入行是空的（readline 的行缓冲为空），推送直接打印在提示符上方并重画提示符；只要用户已经敲了字，就照样排队。

选这个而不是 prompt_toolkit：不加新依赖；行为可以离线测试（测试断言用户正在输入的那一行不会被插入）；排队规则一句话能讲清楚。代价是用户一直不按回车时，排队的推送要等下一次提示才出现（空回车或 `/wait` 即可刷新）。

## 线程，而不是 asyncio

整个执行栈是同步的：`run_agent`、模型适配器的阻塞调用、`run_process` 的子进程轮询、SQLite 检查点。用 asyncio 需要把这些全部改成协程或塞进 `to_thread`，结果仍是线程。所以直接每个 Worker 一个守护线程：

- 对话线程是主 Agent 会话的唯一写入者（主 Agent 的轮次只在它上面跑）；Worker 线程只写自己的会话，跨线程的共享状态只有 `WorkerManager` 的登记表（一把锁）和 `TurnBudget`（一把锁）。
- 取消用现有的 `CancellationToken`；`run_command` 已经在轮询它并整组杀进程。
- Ctrl+C 只到主线程：对话中的 Ctrl+C 取消当前主 Agent 轮次，不碰 Worker。终端上主 Agent 的一轮在后台线程里跑、主线程继续读输入时，Ctrl+C 由主线程转成那个线程里的 `KeyboardInterrupt`，效果相同（[inbox.md](inbox.md)）。

## 持久化、退出和重启

- Worker 登记表（id、会话、任务、是否可写、状态、detail、起止时间、用量、摘要字段）写在主会话的 `metadata["workers"]`：每轮结束、每次打印推送后和退出时由对话线程保存。Worker 会话本身也在同一个库里，元数据记着 `session_mode: worker`、`main_session`、`worker_id`。
- `/exit` 时还有 Worker 在运行：先问「输入 c 取消它们并退出，输入 w 继续等待（留在对话里）」。选退出就逐个取消并记为 `cancelled`。在提示符处按 Ctrl+C 退出同样逐个取消并记录。
- 输入结束（EOF，例如管道输入）时：等运行中的 Worker 跑完、打印推送再退出；等待中按 Ctrl+C 则取消它们。
- 用同一 `--session` 再进入：`/status` 显示每个 Worker 的最终状态；已经推送过的结果不会再推一遍；停在审批的 Worker 重新逐条询问，批准后在后台继续。上次进程异常退出时仍是 `running` 的 Worker 记为 `cancelled`（`detail: process_exited`），不会自动重跑。
- `--resume` 一个主 Agent 会话的未完成轮次：没有对话可推送，所以续跑后等所有 Worker 结束、打印推送再退出。

## 模式开关

- 新的连续对话默认是 `agent` 模式（能干活的 Agent + 按需 subagent）。`--no-main-agent` 是不能派工的单 Agent；`--main-agent` 是旧的只派工主 Agent，只为兼容保留。
- 会话模式写在会话元数据 `metadata["session_mode"]`（`agent` / `main-agent` / `single-agent`；subagent 自己的会话是 `worker`），`session_mode()` 先看它；没有这个字段的旧会话回退到比对系统提示（当前主 Agent 提示和全双工之前的顺序版提示都算 `main-agent`，其它算 `single-agent`）。**已有会话保持创建时的模式**：默认值改了之后，记录为 `main-agent` 的会话和只能靠系统提示判断的旧主 Agent 会话恢复后仍是只派工的主 Agent，不会自动拿到读写工具；想要新行为就开新会话。`--main-agent` / `--no-main-agent` 对已有会话不生效并给出提示。一次性会话不写这个字段，行为不变。
- 兼容性的硬约束：`MAIN_AGENT_PROMPT`、`WORKER_PROMPT` 和旧模式下 `WorkerManager.contract()` 都记在会话的运行时契约里，一个字都没改；默认模式只在契约里多一个 `parent_tools: true`。所以旧主 Agent 会话续跑未完成的一轮不会报 `session runtime configuration changed`。
- **一次性 `baseagent "task" --session <有 subagent 的会话>` 被拒绝**（`agent` 和 `main-agent` 会话都一样），退出码 1，提示用 `baseagent --session <id>` 在对话里继续。理由：一次性路径是单 Agent，没有对话可以接收后台推送；如果按单 Agent 跑，会把会话混成另一种模式，下次对话的工具面和提示就对不上。拒绝最简单，也不改变一次性模式本身的行为。
- `--main-agent`、`--max-workers` 只用于连续对话；和一次性提示一起用会报参数错误。`--budget-cny` 也可以用于一次性提示和 `--no-main-agent` 单 Agent 对话：这时只查 CNY，步数和模型调用仍按单 Agent 自己的上限；`--resume` 同样沿用这一轮已花的金额和上限。`--main-agent` 和 `--subtasks-config` 互斥；带 `--subtasks-config` 的新对话是单 Agent。
- `--subtasks-config` / `run_subtask(name, prompt)` 和同步的 `WorkerRuntime` 仍是库接口和显式调试入口，不是对话的产品路径。

## 成本

默认模式下简单的读写和问答由 Agent 自己做，调用次数和单 Agent 一样，不再多出「分派 + 转述」。真正派 subagent 时，至少是「Agent 分派 1 次 + Agent 接着说一句 1 次 + subagent 若干次」；推送本身不调用模型。旧的 `--main-agent` 模式下，每个需要动手的请求都走这条路，比单 Agent 多 2 次左右付费调用。并行 subagent 各自付费，但这一轮的合计受共享预算约束。付费冒烟（qwen-plus/百炼）未跑，所有测试离线。

## 调试分类器

`route` 是白盒规则，只用于调试和演示，不参与对话决策。输出 `action`（`answer` / `delegate` / `clarify`）和 `writes`，不输出 Worker 类型：

```bash
python -m applications.project_assistant route "hi"                              # answer
python -m applications.project_assistant route "knowledge_search 怎么防越权"       # delegate, writes=false
python -m applications.project_assistant route "Fix sample.py and run the tests"   # delegate, writes=true
python -m applications.project_assistant route "能不能帮我处理一下这个文件"          # clarify
```

## 演示

```bash
python -B scripts/demo_duplex.py   # 全双工：并行两个只读问题、等待时聊天、/status、/cancel、推送
python -B scripts/demo_router.py   # 同步库接口 WorkerRuntime：子节点、只回摘要、写入停在审批
```

都离线，费用 0。面试演示脚本见 [demo.md](demo.md)。

## 实现位置

- `src/baseagent/agent/workers.py`：`WorkerManager`（`delegate_task` / `message_worker`、`parent_tools` 决定 Agent 是保留入口工具再加派工，还是只有派工；并发规则、线程、推送、取消、审批队列、登记表持久化）、`SingleWriterMiddleware`（可写 subagent 活跃时拒绝 Agent 自己的破坏性工具）、`TurnBudget` 和 `SharedBudgetMiddleware`（共享预算）、`InboxMiddleware`（补要求注入）。
- `src/baseagent/agent/router.py`：三种模式常量、`SUBAGENT_PROMPT`（默认模式追加在入口系统提示后）、`MAIN_AGENT_PROMPT`、`WORKER_PROMPT`、`worker_report`、`session_mode` / `is_main_agent_session` / `has_subagents`、同步库入口 `WorkerRuntime`、调试用 `route`。
- `src/baseagent/chat/session.py`、`src/baseagent/chat/text.py`：`ChatSession.mode`（三个前端共用），`/status` 的 `Mode:` 行和 `status()["mode_label"]`（`MODE_LABELS`）。
- `src/baseagent/cli_chat.py`：开场说明、提示符之间的推送打印（`PromptLine`）、`/status` `/wait` `/cancel` `/tell`、逐条审批、退出确认。
- `src/baseagent/main.py`：模式选择（默认 `agent`）、`--max-workers`、`--budget-cny`、Worker 的 `run_agent` 组装、每轮共享预算（Agent 自己和 subagent 共用）、会话模式元数据、一次性提示拒绝有 subagent 的会话。

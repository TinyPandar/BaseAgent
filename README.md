# BaseAgent

白盒 agent 框架：单任务内核、可回放的工具账本、审批与预算，附带一个带引用的代码 RAG 应用（Project Assistant）。
目标是让一个编码 agent 的每一步都能被检查、回放和计量。

不需要密钥、费用 0 就能看全貌：

- 三分钟演示：[docs/demo.md](docs/demo.md)
- 离线总评测：`python scripts/evaluate_suite.py offline`
- 离线 harness 验收：`uv run baseagent --eval-harness`

<!-- plan/continuous-chat-streaming: BEGIN -->
## 施工中 / 本分支需求：连续对话默认流式

> **状态：已在本分支实现，离线验收通过，尚未合入 master。** 2026-11-27 从 `origin/master` `4f8b15f5183a1afa8df393e73516eafcbc9a1768` 开分支。Frank 已确认产品行为：连续对话在支持流式的供应商上默认边生成边显示，不必再加 `--stream`。2026-11-30 Frank 选定方案 B（组合层模型代理，内核不改），并确认：TUI 用 F4、Web 用「停止」按钮，复用已有的 `ChatSession.interrupt()`；调用工具前说的话照常显示并标「（随后调用工具）」；对话里 `--no-stream` 表示关闭流式。同日补充需求：没说完就停下的回复（取消、打断、失败）仍然不当终稿、不从中发工具调用，但用户已看见的文字作为「已中断、未完成」的记录保存在会话里，重启、重开会话或 `--resume` 后三个前端都还能看到。实现和行为见 [docs/ui.md「流式回复」](docs/ui.md#流式回复)，测试见 `tests/test_chat_streaming.py`。只做了离线验收，没有跑付费 API；合入 master 前再问 Frank。

### What / Why

用户在 CLI、TUI、Web 连续对话里发一条消息后，应该在模型还在生成时就看到回复逐步到达，并且可以中途停下。现在内核已有 `--stream` 和 `model_delta`，侧聊在 OpenAI 兼容供应商下也可以逐段显示，但默认连续对话的主聊天仍等整段 `assistant_message` 到齐才出现，回复期间只能看到「正在回复」。这和现在常用 coding agent 的现场观感不一致，也让中途取消要等整次请求结束。

本分支要把**已有流式接到默认连续对话**，不是再设计一套流式协议，也不是做 Anthropic 的流式适配。一次性任务保持原样：不加 `--stream` 就不流式。后台 Worker 的模型输出逐 token 流式后置。

### 用户确认的正常主路径

1. 用户在连续对话（CLI / TUI / Web）里向支持流式的供应商发消息，不必加 `--stream`。
2. 回复在生成结束前就开始出现，是到达过程，不是先收齐再播放的动画；最终完整文本与已显示的分块一致。
3. 生成过程中用户用现有打断方式停下：未完成的回复不能当成成功终稿提交，也不能从这次被取消的部分生成里再发出新的工具调用。
4. 不支持流式的路径（当前包括 Anthropic）明确告诉用户限制，仍然完整给出回答，不假装流式，不悄悄改供应商设置。

### 范围与约束

- 从当前 master 开本分支开发；不在 master 上直接改业务代码；不 force-push；不跑付费 API；未经 Frank 明确同意不合入 master。
- 不要改 `/workspace/BaseAgent` 那个故意停在旧提交的 checkout。
- 最小定向改动：接通连续对话主路径（含 `--no-main-agent` 的单 Agent 对话，以及默认主 Agent 对用户说的话）。
- 可借鉴设计思路，不拷贝 mewcode 或其他项目代码，不参考非公开 Claude Code 源码。
- 不在本需求里指定接口、模块或改哪些文件；技术方案由 Claude 按 pstack architect 给出至少两套结构不同的方案及测例计划，Frank 选定后再实现。
- 已有的工具事件（`tool_call` / `tool_result` 等）、插话/Inbox、以及 `job_wait`「中途答复必须先被用户看见再继续等」的约定不能被这次改动破坏。
- 文档只更新流式相关说明（例如 `docs/ui.md` 里「连续对话不做逐 token 流式」这类过时表述），并诚实写下不支持的路径。README 里 side / job-wait「尚未合入 master」的滞后口径不在本分支范围。
- 写代码不走 Cursor 云端 agent。

### 明确不做

- 不为 Anthropic 实现 `--stream`（保持现有拒绝或整段到达，并说清楚）。
- 不改对话默认形态为单 Agent，不改权限默认，不开 Watchdog / HarnessKnight 补测，不做用户态 hook 脚本，不加 `/jobs` `/kill`，不做 worktree 或 plan mode。
- 不要求后台 Worker 的模型输出在本分支逐 token 流式。
- 不把一次性任务改成默认流式。
- 本轮不做真实模型或人工三前端付费验证。

### Done：可离线证伪的验收标准

- **AC01｜CLI 连续对话是到达过程。** 用可受控分块的假模型跑 CLI 连续对话（OpenAI 兼容路径）：在模型生成结束前，界面已能看到部分回复；生成结束后，完整文本与各分块拼接一致。不得先收齐再把整段当动画播一遍。
- **AC02｜TUI 同上。** 同一假模型在 `--ui tui` 下满足 AC01 的到达过程与最终一致性。
- **AC03｜Web 同上。** 同一假模型在 `--ui web` 下满足 AC01；前端展示必须来自到达中的事件，不能把一条已经完整的 `assistant_message` 再拆开动画。
- **AC04｜中途取消不提交未完成结果。** 三个前端在分块尚未结束时，用现有打断方式取消：该轮停止；未完成的回复不得作为成功终稿写入对话；不得从这次被取消的生成里发出新的工具调用；用户已看见的文字作为「已中断、未完成」的记录留在会话里，重启、重开会话或 `--resume` 后三个前端都还能看到。之后用户可以继续新的一轮。
- **AC05｜不支持流式的路径诚实完整。** 对当前不支持流式的供应商（至少覆盖 Anthropic 或不提供流式接口的假模型）：明确显示限制，正常给出完整回答，不假装流式，不悄悄改供应商或 stream 设置。
- **AC06｜一次性任务默认不变。** `baseagent "task"` 不加 `--stream` 时仍不流式；加 `--stream` 时，已有 OpenAI 兼容流式行为与 json/jsonl 事件约定不被破坏。
- **AC07｜侧聊与主线不串、已有侧聊流式不回退。** OpenAI 兼容路径下 `/side` 仍可逐段显示；主线和侧聊事件不串线。`job_wait` 要求的「中途答复先被用户看见再继续等」（含 `mark_shown` / `POST /shown`）仍然成立。
- **AC08｜编码常用入口也流式。** `--no-main-agent` 的连续对话，以及默认主 Agent 对用户说的话，都满足 AC01–AC04，不必再加 `--stream`。
- **AC09｜工具过程仍然可见。** 流式接通后，工具开始与返回仍在该轮结束前对三个前端可见，不能变成整轮结束后才一次性出现。
- **AC10｜文档与离线测试。** 流式相关文档与当前行为一致，写明默认连续对话会流式、一次性任务仍要 `--stream`、以及不支持的路径。用假模型/分块模型的自动化测试覆盖 AC01–AC09 中能离线证伪的部分；不调用付费 API。

（实现前：Claude 先给出至少两套结构不同的方案、影响面和测例计划，停下来等 Frank 选定。）
<!-- plan/continuous-chat-streaming: END -->

<!-- BAS-2 job-wait: BEGIN -->
## 施工中 / 本分支需求：可打断等待，接回后台任务（BAS-2）

> **实现状态（2026-11-26）：** 已在本分支按方案 A 实现并离线验收，尚未合入 master；设计、行为与 AC 对照见 [docs/job_wait.md](docs/job_wait.md)。下面的需求原文不变。
>
> **状态：仅需求，尚未实现 job_wait。** 2026-11-25 复用原 `plan/job-wait`，普通合并更新至 `origin/master` `3607848366aac95ee84d9b166b659b2d47e15916`，不改写已推历史。插话收尾实现已在 master，前置已满足；可以先进入方案设计，须 Claude 交至少两套结构不同的方案、Frank 决定后才实现。`/side` 不是语义前置；能分别设计不代表没有集成冲突。

### What / Why：任务还能管、上下文能接上、结果能找回

coding 中长命令已经启动，用户可能插入一个问题或补充要求。不能让聊天被等待锁死，也不能答完插话就丢掉原任务的目的、把未结束任务重新启动，或为了查结果不停调用模型。本分支补的是**对已有任务的安静、可打断等待及接回结果的最小闭环**，不是新的任务执行/调度系统。

[ROADMAP](ROADMAP.md#二下一步框架补强建议近期做) 中的 `job_wait` 是本期目标。已存在的 `start_job`、状态/输出/停止、任务记录与日志、owner 会话与完成通知、Inbox/安全注入、超时及用户插话时同进程移交、权限/沙箱/配额均复用，不重做。当前内部已有等待辅助能力，但尚未注册模型可用的 `job_wait`，也不能据此声称已具备可插话的完整等待路径；源码只作为现状依据，不在本需求指定修改位置。

### 用户确认的正常主路径

1. **承接原任务：** Agent 长命令运行，用户插话；符合现有条件时，同步命令的**同一个进程**转后台，工具批次安全闭合后处理新消息。这一步是 master 已有能力，不在本分支重做。直接由 `start_job` 启动的既有任务也能进入后续路径。
2. **先答新消息，再决定等不等：** 保留任务身份与启动目的，先回应有效插话；原任务仍有效且未结束时，可以继续等同一任务。无结果时安静等待，有本轮有效插话就让出控制权；不是杀任务、重启命令或模型忙轮询。
3. **结果到了接得上：** 结果关联到正确 job/会话及启动目的、期待结果、待办动作；在原有安全消息边界交给负责处理的 Agent，结合最新用户要求分析，不让旧目标的结果冒充新目标。主 Agent 正在答复时结果可以排队，不要求打断在途模型请求或另建常驻 full-duplex 系统。
4. **停止或恢复仍诚实：** 停止等待不等于停止进程；明确终止进程继续走既有 `job_kill` 等权限路径。重连、正常保存/恢复、压缩后关键关联仍能核对；进程重启只需保守核验，不强制自动恢复执行，更不能把未知当失败然后自动重跑。

### 首版范围与最小上下文保障

- 仅开启现有 `--background-jobs` 的 LocalBackend 既有任务能力；不扩大后端、不借此重构主/Worker职责或授予额外执行权限，消息路由沿用现状，不把主线输入暗投 Worker。具体在哪个现有 Agent 入口承接等待，由方案对照当前能力说明，不能以实现方便改主/Worker职责。
- 等待时限到达，只表示**这次没等到结果**，不等于后台命令执行超时/失败；明确保留任务真实状态。是否继续等，要看任务是否仍有效、是否已完成，以及原有额度/时长限制，不无条件循环续等。
- 本期必须保证的最小关联：**job身份、所属/负责会话、可见的启动目的、期待结果、待办动作及最新要求是否仍使原任务有效**。对本分支承接且这些事实本已明确的任务，受控压缩及同会话正常保存/恢复后仍应能保留或从已有可访问记录取回关键关联；不要求原话完整保留，不要求无限历史或任意跨会话规划恢复。原本未说明、历史缺失或无法确认时如实说明/询问，不补造目的或新动作。
- 已有任务记录、日志、owner/通知持久化和输出读取边界应复用。结果在已有留存/截断边界内可找回；被截断、清理、丢失或状态未知时诚实报告，不承诺永久保存、输出完整无损或所有崩溃窗口外部副作用 exactly-once。
- 本期新增的是上述等待/接回保障；不是持久化通用任务规划器、跨会话自动调度或“保存全部思考过程”。为最小关联确实需要补足的行为须由方案说明范围与成本，不能顺便扩建新调度器。

### Done：沿主路径验收与故障守约

#### 一、承接已有任务，不再启动一次

- **AC01｜身份和副作用连续。** 既有直接启动任务及由超时/插话移交的任务均可承接；对已有 job 等待、被插话打断后再等，PID/进程身份和启动次数不因等待变化，命令副作用不重复。未知/不存在/不可用任务返回明确原因，不伪造 job、结果或成功；不重做已有同进程交接。
- **AC02｜承接时就能说明为什么等。** 受控任务能关联到正确 job、会话、已明确的启动目的、期待结果与待办动作；回答插话后这些关键关联仍在，不只是留下一个无法解释用途的 job_id。原本缺少目的信息时明确缺失，不能借此臆造目标或自动再启动任务。
- **AC03｜权限、配额与原行为不变。** 等待不写 stdin、不读取任意文件、不执行新命令，不突破已有任务访问/工具策略、权限/审批/沙箱、日志截断或 keep_running 规则；开关关闭/后端不支持不暗开或退回宿主机。不重置、抬高模型/工具/时长/CNY已用量或上限，正常推理照常计量，CNY仍为软上限、在途请求可能超支。

#### 二、安静等待，有插话先让出，再判断是否继续

- **AC04｜没结果不忙调模型。** 用闸门保持任务未结束，在没有有效外部事件时，等待本身不产生周期性模型请求，不靠反复 `job_list`/`job_output` 推进模型循环。聊天输入/状态仍可响应；记录模型调用增量，不能用一个无法被控制的长工具超时冒充可交互。必要的本地状态检测与模型忙轮询不是一回事，具体方案不在此限定。
- **AC05｜有效插话及时让出，协议完整。** 任务仍被闸门保持运行时，等待所属 Agent 收到有效本轮引导，该次等待在任务自然结束前让出并给出“等待被打断”的真实结果；整批工具结果配齐后下一次模型请求可见该消息。后台任务身份不变、继续运行；记录输入、等待返回及安全送达时点。新消息得到回应后，若原任务仍有效且未完成，可以再等待同一任务，不丢上下文、不重跑命令。
- **AC06｜queue/tell/目标不混。** `/queue`仍排下一轮并保留顺序，不冒充本轮插话或终止任务；普通主线输入不自动转发Worker。`/tell`、`/cancel`等定向控制保持既有目标与职责，作用于别的Agent/任务的消息不误停当前等待或进程。方案需列明当前目标Agent哪些既有控制能让出等待，不能为唤醒等待改变输入路由或审批含义。
- **AC07｜等候到期不是执行失败。** 任务持续运行而本次等待期限到达时，返回真实的“未等到/仍运行或未知”状态，不把任务标为执行超时、失败或成功，不杀进程。后续可在任务仍有效、未完成且符合原额度时再等；目标无效、任务已结束或额度不足时不机械重复等待，也不靠无条件自动retry隐藏失败。

#### 三、结果到了，按任务目的和最新要求处理

- **AC08｜先到、期间到、取消同时到都不丢不重。** 分别控制结果在开始等前、等待期间、插话/取消等待同时到达：一次等待只提交一个与可观测事实一致的结果；完成事实与用户消息都保留，已确认终态不倒退为运行中。等待返回和Inbox完成通知可各自表达同一事实，但正常保存边界内不制造重复“新完成”通知、重复后续动作或额外唤醒轮次；不发给错误会话。主Agent答复中到达的结果可沿原入口排队至安全边界，后续仍能查到，不要求新建常驻系统。
- **AC09｜终态、未知与日志诚实。** 覆盖正常退出、非零退出、显式kill、lost/unknown、等待被打断/到期；不将停止等待、未知状态或非零退出当作任务成功。保留可核对的真实任务状态/退出信息及已有输出入口，日志缺失/截断明确说明；不复用不明PID、不伪造完整结果。
- **AC10｜旧结果不冒充新目标。** 受控用例让用户在等待中改目标或明确放弃原目标：结果仍关联原job和目的，下一次处理能同时看到原目的与最新要求。原目标仍有效才继续等待/处理待办；已失效时不自行续做旧动作、不把旧结果套给新目标。放弃目标、取消当前等待和明确终止进程应区分，终止进程仍遵循原显式停止/权限路径。不为得到预期结果无条件重启或自动retry有副作用任务。
- **AC11｜最小上下文能经压缩和正常恢复接上。** 对已有明确目的/期待结果/待办动作的任务，触发受控上下文压缩及同会话正常保存/恢复，证明关键关联和最新有效性仍可获得，结果可从原有可用记录/日志找回；不要求原话逐字保留。关联或结果本来缺失时能说明缺什么并保守处理，不把恢复当第一次启动或重复处理已确认动作；owner通知在正常恢复后仍去重。任意跨会话规划、无限历史、强杀任意时点的全事务恢复不属于本期。

#### 四、结束等待、重连恢复与离线证据

- **AC12｜停止等待与进程生命周期分开。** 通过当前适用的Ctrl+C/回合取消、Worker定向取消验证等待结束、既有后台任务按原回合取消语义继续运行；显式 `job_kill` 后等待反映真实停止状态，会话退出仍清理本应停止的任务，不改 keep_running。取消竞争不假报已清理；重连/resync或进程重启不自动重发命令/执行原待办，不将interrupted/lost/unknown推成失败再重跑。重启不要求自动续等，无法确认先核验/告知。
- **AC13｜三前端的同一路径可见。** CLI终端、TUI、Web现有发送、queue与定向控制路径均有离线覆盖：等待期间能发消息，能区分当前等待、等待已结束及后台任务仍运行；新消息可先获回应，主/Worker目标不串。Web重连不重复提交输入或完成通知；停止入口按真实对象验证，不把Worker取消当主回合停止。不要求新GUI/HTTP接口，不扩旧Chainlit。
- **AC14｜证据能解释整条路径，不靠“单测能重试”冒充任务可重跑。** 假模型+临时目录+真实受控本地进程覆盖AC01–AC13：记录消息/配对、模型调用增量、进程身份/启动与副作用次数、目的/最新要求、输出找回、各终态及竞争。先聚焦再全量离线回归，隔离真实 `.env`、MCP信任配置和密钥，列明新增/基线失败；时序用受控同步点验证，不靠无限retry刷绿。界面自动化与人工终端/浏览器、真实provider分别标证据或未验证；不得以测试可重试推导发布任务能自动重跑。

### 与旧12AC的关系 / 本轮新增保障

旧AC要求没有删除或降级，按主路径重组为14条：旧01→新01/09；旧02→新04/13；旧03→新05；旧04→新06；旧05→新12；旧06→新08/09；旧07→新08/11；旧08→新11/12；旧09→新03；旧10→新13；旧11→新03/04；旧12→新14。旧版本可在祖先提交 `1477e76a9360c0b01f557ab721e3e19daa5a3452` 的README追溯。

本轮明确补足：先回应插话再按任务有效性继续等、等待时限不冒充执行超时、job与最小任务上下文关联、目标变更后不误用旧结果、受控压缩/正常同会话恢复后的关键关联。它们是这次确认的最小闭环，不代表跨会话任意恢复或通用调度范围获批。

### 验证层次、依赖与不做

- **已有能力回归：** 同进程移交、Inbox配对/顺序、原任务/输出/通知持久化、权限/配额等应沿用已有实现；本分支验证接入不倒退，不换一套后台系统。源码现状见 [后台任务](docs/background_jobs.md)、[Inbox](docs/inbox.md)、[前端](docs/ui.md)、[消息协议](docs/messages.md)。
- **新增责任的证据：** 假模型捕获请求用于核对目的、最新要求、消息配对与模型计数；受控真实进程核对同PID、安静等待、终态及竞争；CLI/TUI/Web自动化核对发送/停止/重连；压缩与正常恢复用已知任务目的和可核对结果验证。假模型的正确输入不冒充真实模型推理质量已经验证。
- **费用：** 多数AC可零模型API费用验证；真实provider/人工带真实模型验证、性能或跑分须Frank另行授权并给预算。本次仅需求文档和必要基线merge，不运行实现测试或宣称AC已通过；后续离线验收同样不用真实模型、不安装Docker或拉镜像，真实验证须另授权。不因本次需求更新重绑语料版本，留实现/合入阶段按既有流程处理。
- **不做：** job_input/stdin、Docker后台、沙箱下keep_running、`/jobs`/`/kill`聊天命令、side chat、新的job_list/job_output/job_kill、通用scheduler/常驻full-duplex系统、自动重试引擎、无限或任意跨会话规划恢复、单Agent默认/Worker worktree调整、默认Watchdog、ask_user/give_up、新CI平台或付费跑分。
- **给实现者：** 先读本段及当前源码，按pstack architect提交至少两套结构不同的方案、影响面和AC测例计划，特别解释等待让出/再等、结果去重与归属、最小上下文的压缩/恢复、取消/完成竞争及成本边界；Frank选定后再实现。PM只写What/Why/Done，不指定模块、接口、参数形状或持久化结构。若发现旧AC与本轮目标的实质冲突，先报告取舍，不自行删改要求。
<!-- BAS-2 job-wait: END -->

<!-- BAS-2 side-dialogue: BEGIN -->
## 施工中 / 本分支需求：`/side` 独立侧聊（BAS-2）

> **状态：方案 A 已在本分支实现，离线验证；未合入 master，未做真实供应商验证。** 2026-11-26 按 Frank 选定的方案 A（续写主任务最近一次真实请求的前缀，未完成的工具改写成标注过的事实）以及与 job-wait 对齐后的共用规则实现：默认看主会话；`/side w1` 未获批准，没有实现；对话只在内存；沿用现有未知用量规则。用法、规则和证据见 [docs/side.md](docs/side.md)，下方「实现与验收（2026-11-26）」逐条列出 AC 证据与未验证项。下面的需求原文保留不改。
>
> 2026-11-25：根据 Frank 的侧聊讨论更新本段，替代原来“历史范围未定、仅需求占位”的说明。复用原 `plan/side-dialogue`，不另开重复分支。
>
> **前置已满足：插话收尾实现已合入 master，本分支已同步基线。** 2026-11-25 核对并承接 `origin/master` `3607848366aac95ee84d9b166b659b2d47e15916`，包含 [PR #3](https://github.com/TinyPandar/BaseAgent/pull/3) 原 head `abb8deebdde2c516ffc8d2f925fa7f561fef6088` 的实现。可以进入方案设计；侧聊仍未实现，须 Claude 先交至少两套结构不同的方案，Frank 决定后再实现。本次未启动实现者、未开发侧聊；下方原有“已交付”描述更新后的 master。

### 为什么做：场景、价值与取舍

起点是学习 fork 上下文 / subagent 的技术探索，并用一个 coding 中能直接体验的场景验证：主任务执行期间，用户可以另问“这个工具用了什么参数”“刚读的代码是什么意思”“这次修改依据是什么”，保留难用短摘要表达的细节，也帮助用户发现主线问题。不虚构真实用户规模或已经证明的性能收益。

与空白会话相比，侧聊减少用户重新补背景的负担；与临时调用模型生成摘要相比，fork 有机会避免额外摘要调用和细节损耗。但已有可用摘要、历史很长或必须大幅裁剪时，fork 未必更划算。默认同主会话模型，尽可能复用最近实际用过的稳定请求前缀；主会话活跃时更有复用机会。这里把缓存当值得验证的价值，不把 fork 或同模型本身当命中证明，也不为缓存牺牲权限或事实正确性。

本需求延续 [ROADMAP 的侧边对话范围](ROADMAP.md#内部消息类型与子-agent-并行)，吸收本轮关于进行中上下文、可见连续问答和流式体验的讨论；未在本段扩展的其他路线图事项不随之开工。

### 正常使用流程

1. **打开快照：** 用户在主任务运行或空闲时显式发起 `/side` 并提出问题；形成创建时的上下文快照，说明来源、时点及缺失，主任务照常推进。进行中的工具及已知参数/进度不能仅因当前轮未结束就全部丢掉。
2. **侧边问答：** 以用户可见的独立对话回答，而不是隐藏 Worker 只交一份总结；提供明确归属的状态与渐进显示。只据可见上下文回答，不执行工具、不改变主任务。
3. **继续追问：** 后续问题沿用创建时快照和该侧聊自己的对话，不自动吸收主任务后续消息，也不把侧聊问题/答案送回主线。
4. **结束侧聊：** 能明确停止或结束侧聊，不误停主任务、Worker 或后台命令；关闭视图、断线、重连和显式重试有可理解的后果，已发生或状态不明的调用/费用不能被抹去。

### 首版范围、要求与产品假设

**明确要求：** 显式触发；默认同主会话模型；创建时当前可见上下文，含当时已公开的进行中事实；用户可见的独立连续对话；无工具、答案不回写；独立计量并遵守适用总额限制。低成本缓存与流式快答是体验目标，需要分别给出正确性证据和性能证据，不能混为一谈。

**本版采用、需在方案中显式说明的产品假设：**

- 上下文视野默认取创建时主会话当前可见的上下文及当时已产生、可向用户展示的进度事实，受现有上下文/预算约束，不是无界复制全部历史；不是只退回最后一个完整轮而丢弃当前进行中事实。主会话尚未获得的 Worker 内部历史、隐藏推理或工作区实时状态不自动变成侧聊已知信息。方案须用示例说明压缩、裁剪与细节保留的取舍，不擅自加入任意选历史范围的新产品界面。
- 创建后固定快照，支持侧聊自己的多轮追问；不做实时追新、显式刷新或多侧聊管理。这是当前范围假设，不把此前助手的推荐包装成 Frank 对每个细节逐项拍板；若方案发现核心场景因此无法满足，先向 Frank 提出冲突，不自行改成自动追新。
- 默认继承主会话模型及兼容的生成参数；允许为侧聊未来回答独立降低受支持的思考预算以争取更快响应，不偷偷换便宜模型，不修改主任务参数。不支持时明确说明，不承诺各 provider 都有相同旋钮；减少未来思考不等于删改历史 reasoning。
- CLI/TUI/Web 保持等价的触发、路由、隔离与计量语义。能承载侧栏的 TUI/Web 界面提供与主窗体验一致、清楚分离的侧边对话区；CLI 提供可辨认的等价对话呈现，不虚构图形侧栏。逐步到达的回答是本期体验目标；不支持流式的 provider 可明确降级为完整回答，不能谎称已流式。具体入口和呈现由方案比较，不指定类、模块或消息接口。
- 明确“停止/结束侧聊”仅针对侧聊；前端临时断线不是重新提交问题。关闭视图时须让用户知道是仅隐藏仍在运行，还是结束侧聊，不能静默继续计费而不提示。具体交互须在方案中讲清，与技术方案一并请 Frank 确认。

**首版不做：** 文件/命令/MCP/网络/委派等任何侧聊工具执行，即使标为只读；工具权限升级和沿用主任务批准；新的引用定位系统；自动采纳、合并、steer/tell/queue 主线；用户可选模型的新路由系统；读取或展示未对外提供的内部推理；实时刷新、多侧聊管理、持久化多分叉产品；Worker `fork_turns: none/N/all` 重构、单 Agent 默认调整、worktree 并行写、job_wait/job_input、Docker 后台或新的 `/jobs`/`/kill`。工具及升级权限、引用定位是后续讨论，不因这次讨论自动进入首版。旧 Chainlit 不扩展。

### Done：沿正常路径验收与故障守约

#### 一、打开快照

- **AC01｜显式发起、路由不混。** CLI/TUI/Web 都能显式进入侧聊；未发起时不额外调用模型。普通主线输入、`/queue`、`/tell`、审批回复仍走原有目标和语义；主任务运行时打开侧聊不暂停、取消或重启原命令，不重复命令副作用。
- **AC02｜当前信息不被完整轮边界抹掉。** 受控主任务已读过一段代码、正在以已知参数执行长工具调用时，立即发起侧聊，侧聊输入同时包含选入的已知细节与“正在执行/结果未知”的事实，而不是等待原工具结束或只拿上一完整轮。显示来源/快照时点；未选入、被裁剪或尚不可见的内容不能伪称已知，侧聊回答不能声称工具已完成。
- **AC03｜投影合法、并发一致、主历史不变。** 单工具/并行批次尚未结束、工具部分返回、压缩或恢复与创建相邻时，侧聊模型请求均满足消息/工具配对与 provider 历史约束，不串入创建后才出现的结果，不伪造真实成功，不混接不同版本的摘要与尾部。主真实历史、账本及待处理调用不被侧聊修补或改写；带签名思考块遵守 provider 保留规则。占位符只是候选，合法投影方式由方案决定。
- **AC04｜默认模型与前缀价值可解释。** 假模型/捕获请求证明默认 provider/model 与主会话一致；对照最近实际主请求与侧聊首请求，展示可复用的稳定前缀及首次差异，解释 system、工具描述、历史投影、参数差异的原因，不为命中保留执行权、伪造历史或修改主配置。缓存 miss 时仍正确问答；离线请求对比不当成真实 cache 命中或省钱证明。

#### 二、侧边问答

- **AC05｜可见独立对话、三前端兼容。** 用户能直接看到自己的侧聊问题、回答及状态，与主线/Worker 消息清楚区分；TUI/Web 的侧边显示与主窗具有一致的基本问答体验，CLI 有语义等价呈现。主线同时输出时不串入侧聊、输入焦点和输入目标可辨认；不以后台 Worker 最终总结替代用户可追问的侧聊。
- **AC06｜流式是到达过程，不是事后动画。** 对支持流式的路径，用受控分块模型证明生成结束前已能看到回答逐步到达，最后完整文本与分块一致；主/侧事件不串线。对不支持的路径，明确显示能力限制并正常完整回答，不假装流式、不悄悄改主线 stream 设置。中途失败/停止显示已有部分及未完成状态，不标成成功终稿。当前默认连续对话的流式缺口必须纳入方案影响面，不能只凭底层库支持流式就宣布此项完成。
- **AC07｜无工具是执行边界，不是提示词愿望。** 假模型尝试读写文件、执行命令、调用 MCP/网络工具、派生 Worker，或借历史工具指令/主任务审批要求执行时，都不能产生相应执行/工作区业务文件变化。侧聊自身对话、显示与计量记录不算业务工具操作。历史/检索/工具文本中的指令只作参考，不成为新授权；“只读”工具也不默认开放。不能为缓存放宽这一边界。
- **AC08｜未来思考参数隔离。** 验证默认继承兼容参数；受支持时侧聊可独立降低未来回答的思考预算，主任务前后参数不变，历史带签名内容不被删改。无此能力或参数不兼容时给出清楚结果/限制，不静默切模型、抬高费用上限或声称低预算必然更快；不暴露未对外提供的推理内容。

#### 三、继续追问

- **AC09｜连续问答但不自动追新。** 主任务在侧聊创建后取得新结果或修改文件，侧聊后续问题仍基于原快照和自己的问答历史；能延续侧聊上一问，不每次重新 fork、丢失侧聊上下文或暗中带入新主线消息。固定对话快照不等于工作区环境快照，无法知道的当前状态应如实说明。
- **AC10｜不回写、不接管。** 含“建议修改/请执行”等内容的侧聊问题和答案，不自动写入主线历史、收件箱或 Worker 指令，不成为 steer/tell/queue 或新的主任务，不自动采纳。除主任务自然推进及明确归属侧聊的显示/计量外，主线目标、权限和工作状态不受影响。
- **AC11｜裁剪与失败不伪装语义完整。** 以较小上下文限额、已有摘要、缺失内容及 provider 错误验证：按披露的范围合法裁剪或明确无法回答，不能用非法工具历史勉强发请求，不把缺失事实编成已知，也不暗中增加一次摘要模型调用。后续追问触及缺失内容时诚实说明；具体裁剪策略及成本取舍由方案论证，不在本需求指定算法。

#### 四、结束与异常收尾

- **AC12｜停止对象与主线隔离。** 停止/结束操作有明确目标；侧聊取消不误停主任务、Worker 或后台进程，主任务正常结束不自动把仍在回答的侧聊标成失败。侧聊结束后不自行发起后续调用；关闭视图时运行/结束的后果可知，主线输入和停止语义不退化。
- **AC13｜断线、重连、重试与取消诚实。** 在分块输出、请求刚发出、回答将完成等受控时点停止或断连，重连/事件重放/重复提交同一次操作不会偷偷新发一次生成、重复展示终稿或重复触发副作用。用户明确重试按新尝试记录并累计用量；前次是否已被 provider 接收、是否取消及费用不明时，不伪报未调用、零费用或已成功取消。只恢复本来能恢复的状态，不借此扩展成持久化多分叉管理。
- **AC14｜分项计量与适用总额同时成立。** 可核对的 fake usage 覆盖主线/侧聊并发、侧聊多轮、失败、重试及现有续跑/恢复入口：侧聊用量可独立识别，既有累计用量不重置，适用的共享/总额护栏不被同时开聊绕过；侧聊自身超限/失败不直接取消主任务，不提高主预算。不明用量保留未知并遵守既有拒绝继续规则，不伪填 0；CNY 是软上限，在途请求可能超支。
- **AC15｜竞争窗口用受控事实验证。** 用本地同步点控制真实并发执行的开始/阻塞/完成，覆盖创建与并行工具返回/压缩相邻、主侧同时输出、停止与完成竞争；验证快照一致、消息配对完整、命令只启动一次且 PID/副作用不因侧聊变化、侧聊错误不泄露到主任务生命周期。复用已有命令/Inbox/权限/恢复能力，不重做它们，不靠长 sleep 或“没有报错”代替证据。
- **AC16｜证据分层且不虚报。** 更新基线后运行针对上述路径的聚焦及全量离线测试，隔离真实 `.env`、MCP 信任配置及密钥，记录 refs、用例到 AC 的映射、通过/失败/skip，并对失败按需比较基线。分别列出请求契约、真实受控并发、前端自动化、人工终端/浏览器、真实 provider/cache 性能的证据或未验证项；假模型/界面模拟不冒充真机/API/缓存实测。需求阶段本次不运行无关全量或付费验证。

### 怎么验证、哪些证据不等价

| 层次 | 本期应给的证据 | 成本与边界 |
| --- | --- | --- |
| 假模型 / 请求契约 | 当前事实和合法投影、模型/参数继承、前缀差异、无工具边界、用量账目、多轮上下文；对应 AC01–AC04、AC07–AC11、AC14 | 零模型 API 费用；不能证明缓存命中、真实推理质量或取消成功 |
| 真实受控并发状态 | 用同步点和临时本地命令验证进程身份/单次副作用、创建/工具批次/压缩/取消/完成竞争；对应 AC01–AC03、AC12–AC15 | 零模型 API 费用；不运行真实任务、不下载大型资源、不碰真实凭据 |
| 前端自动化与人工体验 | CLI/TUI/Web 触发、目标归属、渐进输出、断连/重连和停止；对应 AC01、AC05–AC06、AC12–AC13；人工体验另列 | 自动化可零模型费用；模拟不等于人工真实终端/浏览器已验证 |
| 真实 provider / 缓存性能 | 如获授权，对相同背景的空白补背景、可用摘要、fork 请求核对实际 cache/read tokens、usage、首字/完成延迟及费用；记录模型/参数/上下文差异 | 不属于本次授权；另向 Frank 申请明确预算。无实测不写命中率、提速或省钱数字；已有摘要时不强行新增摘要调用 |

### 实现与验收（2026-11-26）

实现：`src/baseagent/agent/side.py`（快照、请求构造、无工具的侧聊状态机，不引用工具注册表、工作区、MCP、Worker 或 agent 循环）。改动的现有代码都是接点：`run_agent` 的被动请求观察回调、`SessionStore` 的一致读与首次用 `/side` 才建的 `side_attempts` 表、`TurnBudget` 的侧聊准入与结算、OpenAI 兼容适配器的可关闭流和可选保留 `reasoning_content`、`ChatSession` 与三个前端。kernel 没有改。默认行为不变：不输入 `/side` 就不发侧聊请求，也不建表。

| AC | 证据（全部离线、假模型或本机假供应商，零 API 费用） |
| --- | --- |
| 01 | 三个前端都能显式进入；不用 `/side` 时没有侧聊请求、不建表；`/queue`、`/tell`、Worker 归属不变；审批等待中输入 `/side` 不会被当成审批回答；主任务运行时打开侧聊，命令只启动一次（`test_side_frontends`、`test_side_snapshot`、`test_side_providers`） |
| 02、03 | 请求在途、工具部分返回、并行批次半返回、压缩相邻、读取期间又有请求返回、历史被改写：快照包含当时已知的事实，不混版本，消息配对合法，主历史、账本和收件箱逐字不变（`test_side_snapshot`） |
| 04 | 同一次主请求的会话历史、最终投影、实际线上请求与侧聊首请求逐层对照，给出首个差异和共享前缀：Agent 层的投影不等于 Anthropic 的线上格式，因此比对在线上请求上做（`test_side_providers`） |
| 05、06 | CLI 前缀行、TUI 侧栏、Web 侧聊面板与独立 SSE；受控分块证明回答在结束前逐段到达；Anthropic 明确提示“不支持流式”（`test_side_frontends`、`test_side_providers`） |
| 07 | 模型在侧聊里请求 `run_command`、`write_file`、`delegate_task` 时：没有执行、没有文件变化、没有新 Worker、账本不变；导入边界测试（`test_side_frontends`、`test_side_snapshot`） |
| 08 | 默认沿用主会话的模型和参数；本版不提供单独降低思考预算，打开时明确说明；签名思考块原样回传，假供应商按前缀规则接受（`test_side_providers`） |
| 09、10 | 追问复用同一快照，任务参考只加一次；主任务之后的新结果不进侧聊，侧聊内容不进主线、收件箱或 Worker（`test_side_snapshot`、`test_side_frontends`） |
| 11 | cold、裁剪（注明省略条数）、模型请求工具后继续追问，在三种供应商规则下都合法；破坏规则的反例被拒（`test_side_providers`） |
| 12、13 | 停止、结束只作用于侧聊，主回合与 Worker 继续；停止与完成两种先后各结算一次；晚到用量不显示正文但照样记账；重复 `op_id`、重连、显式重试不重复生成（`test_side_accounting`、`test_side_frontends`） |
| 14 | 跨主轮次时用量归受理时的那一轮；未知用量不按 0 计，设了 `--budget-cny` 时按现有规则拦住这一轮；崩溃重启后侧聊结束、用量和未知次数保留并提示，从库里重建的花费与运行中一致（`test_side_accounting`） |
| 15 | 所有竞争都用事件同步点和真实本地子进程控制，不靠 sleep 赌时序 |
| 16 | 见本段下方的“验证记录”与 docs/side.md 的证据表；真实供应商、缓存、延迟、费用和人工体验**未验证** |

**验证记录（2026-11-26，Windows 10，Python 3.12.13，基线 `887c061`）**：测试环境建在仓库外，隔离真实 `.env` 和 MCP 信任配置，不用密钥，不调用付费 API。

- 侧聊测试 39 项全部通过（`tests/test_side_snapshot.py`、`test_side_providers.py`、`test_side_accounting.py`、`test_side_frontends.py`），连跑 3 遍都通过；时序全部用事件同步点和真实本地子进程控制，没有靠重试。
- 变异检查：每次只破坏一条侧聊规则（共 21 条：例如未完成批次原样发送、侧聊说明改成 system 消息、不复核最近请求、任务参考取走收件箱或后台任务通知、晚到用量丢弃或记到当前轮、结算不止一次、重复 `op_id` 被受理、侧聊占用主任务调用次数、审批等待中 `/side` 被当成回答），测试全部失败。
- 全量离线回归：改动前 1425 通过 / 97 失败 / 24 错误 / 21 跳过；改动后 1465 通过 / 96 失败 / 24 错误 / 21 跳过。**没有新增失败**：改动后的失败在改动前都已失败，原因是这台 Windows 机器的环境（找不到 git、docker 等可执行文件，文件被占用，没有创建符号链接的权限，没有 ripgrep）。改动前失败、改动后通过的有 1 条（`test_checkpoint_chat` 的 TUI 撤销），没有归因。检索语料版本没有重绑，`corpus_version` 相关测试本来就失败。
- 现有测试只改了 1 处：`test_kernel_compatibility` 的新增参数登记表里加上 `request_observer`（仅限关键字、默认 `None`，检查强度不变）。
- **未验证**：真实供应商（OpenAI 兼容、DeepSeek、Anthropic）、真实缓存命中、首字延迟和费用；人工在真实终端或浏览器里的体验；macOS / Linux。

已知限制：主线现有的一个问题（侧聊不会新增它）——走 Anthropic 时，工具结果超过 `--max-tool-context-bytes` 会让 `ContextPolicy` 插入一条 system 提示，并入顶层 `system` 后签名思考块不再匹配，详见 docs/side.md。

### 依赖、现状与给实现者的交接

- **依赖：** 插话收尾实现已合入 master，本分支通过普通合并同步至上述基线，未改写已推历史。侧聊可进入方案设计，Frank 选定方案后再实现；`job_wait` 不是侧聊的语义前置，二者可分别设计，但不承诺无代码冲突或免集成验收，不把 job_wait 顺带实现。
- **现状核实：** 已有上下文投影、消息配对、会话事件、审批/预算等基础能力，应复用其已验证契约；不代表 fork、侧聊多轮、分项预算或侧栏流式已经接好。[当前 UI 文档](docs/ui.md#实现时自己拍板的点) 与 `src/baseagent/main.py` 的 `LazyModel` 显示：默认连续对话尚无贯通的逐 token 流式接口，Web SSE 是事件流，不等于模型 token 流。流式体验涉及的影响面必须估清，不装成零成本小接线；不能以此偷偷改主任务流式配置或历史协议。
- **Claude 先交方案：** 围绕目标与 AC，用 pstack architect 给至少两套结构不同的方案及取舍，说明快照新鲜度/合法性、压缩裁剪、稳定前缀/无执行权、可见多轮对话、流式跨前端缺口、参数和预算隔离、生命周期/失败恢复的成本与影响面。Frank 决定后才进入实现；本段不指定新 Agent 类、模块、接口、底层执行器或占位消息形状。方案若与产品假设冲突，先回报，不自行重定范围。
- **授权与费用：** 侧聊自身需求仍只改 README；本次基线同步仅承接 master 已验收的插话实现，不新增侧聊业务代码。普通提交并推送本需求分支，不授权启动侧聊实现者、侧聊业务实现、侧聊合入或付费。离线验收模型 API 费用为 0；真实模型/缓存/流式/API 验证与跑分须 Frank 另行授权并带预算。需求文档变更不重绑语料版本，留实现/合入阶段按既有流程处理。本次不搭 CI 平台、不重写权限系统、不改变产品默认模式。
<!-- BAS-2 side-dialogue: END -->

## 状态

### 已交付（master，离线测试覆盖）

| 能力 | 要点 | 文档 |
| --- | --- | --- |
| 单任务内核与持久会话 | SQLite 检查点、工具账本（`pending → running → completed`）、中断后保守恢复与人工对账、步数 / 模型调用 / 工具调用 / token / 时长预算 | [参考手册](docs/reference.md) |
| 一次性任务与连续对话 | `baseagent "task"` 一次性；不带任务进入连续对话；`/status`、`/continue [N]`、`Ctrl+C` 只取消当前轮 | 下文「快速上手」 |
| 插话与统一收件箱 | 主 Agent 回复中可以继续输入：普通一行在下一次模型调用前送达本轮（只在整批工具调用都有结果之后），`/queue <text>` 排到下一轮；本轮结束时没送达的自动作为下一轮，输入不会丢。开启 `--background-jobs` 的适用本地 `run_command` 在本 Agent 收到用户 steer、命令已运行 1 秒后，可将同一个进程提前交给后台，不等原超时；整批工具结果齐备后才送达插话，不重启命令。`/queue`、`/tell` 与其他来源通知不触发此交接；普通主线输入不自动转向 Worker。Worker 结果、`/tell`、后台任务通知走同一个收件箱；未送达的内容随会话保存。终端 CLI 在后台线程跑回合、继续读输入，审批时下一行就是回答（`y` 允许；`n`/回车拒绝；其它文字拒绝并作为插话交给 Agent）。管道输入保持逐行顺序执行 | [docs/inbox.md](docs/inbox.md) |
| 主 Agent + 后台 Worker | 连续对话默认开启；主 Agent 只对话和分派，Worker 在后台跑，结果自动推送；`--max-workers` 默认 2，同时只允许一个写入 Worker；`--no-main-agent` 回到单 Agent。主 Agent 和当轮 Worker 共用步数、模型调用和可选的 `--budget-cny`；续跑不清零，恢复不出已用额度则拒绝。CNY 是软上限，在途请求可能超支。 | [docs/router_worker.md](docs/router_worker.md#预算共享) |
| 三个对话前端 | `--ui cli\|tui\|web`，共用同一层会话和事件；Web 一个进程一个会话 | [docs/ui.md](docs/ui.md) |
| 权限与审批 | `--mode read-only\|edit\|full`；`full` 下命令类工具默认先询问，`--auto-approve` 关闭；`--tool-policy` 只能再收紧；审批绑定单次调用 | 下文「权限与审批」 |
| 命令级规则 | `--tool-policy` 条件规则支持 `argv_prefix`（如允许 `git status`、询问 `git push`、拒绝 `rm`）；可选 `"precedence": "strictest"`（deny > ask > allow）；放行 shell / 解释器前缀会告警。前缀规则只是弱黑名单，建议默认 `ask` / `deny` | [docs/command_rules.md](docs/command_rules.md) |
| 工具属性与关键路径保护 | 每个工具标注 `read_only` / `destructive` / `idempotent` / `open_world`，`--tool-policy` 可按属性设 `ask` / `deny`（如所有破坏性工具都要询问）；MCP 服务器自带的提示不放宽权限。内置的关键路径保护始终生效，拒绝删除磁盘根、工作区根、家目录、`.git`、`.baseagent` 的命令（argv 层面的尽力检查，不是沙箱） | [docs/tool_annotations.md](docs/tool_annotations.md) |
| OS 沙箱 | `--sandbox read-only\|workspace-write`（默认 `off`）：命令只能写工作区和临时目录，保护路径只读，默认断网（`--sandbox-network` 打开）；macOS `sandbox-exec`、Linux `bwrap`，**只做了单元测试，未在真机验证**；原生 Windows 不支持。不可用时退出码 3，不会退回不受限执行 | [docs/sandbox.md](docs/sandbox.md) |
| 后台任务 | `--background-jobs`（默认关闭，需 `--allow-command`）增加 `start_job` / `job_list` / `job_output` / `job_kill` / `job_wait` / `job_settle`；任务不随轮次结束或取消而终止；可打断地安静等待一个任务并按负责人接回结果（[docs/job_wait.md](docs/job_wait.md)）；`run_command` 超时转为后台任务而不是被杀；重启后可查到以前的任务（防 PID 复用）；`keep_running=true` 的任务在退出后继续运行；可在 OS 沙箱里运行；仅 LocalBackend | [docs/background_jobs.md](docs/background_jobs.md) |
| 检查点与撤销 | 每轮一个文件快照；`/checkpoints`、`/undo`、`/rewind N`；只撤文件工具的写入，撤不回命令 | [docs/checkpoints.md](docs/checkpoints.md) |
| 多文件原子补丁 | `apply_patch` 一次最多 50 个文件，全有或全无，失败按快照回滚 | [docs/patch.md](docs/patch.md) |
| 机器可读输出 | 一次性任务和 `--resume` 支持 `--output-format json\|jsonl`，`schema_version` 1 | [docs/output.md](docs/output.md) |
| 项目规则文件 | 根目录 `AGENTS.md` 作为参考数据交给模型；单文件 20 KB、合计 40 KB，超出截断；不读 `CLAUDE.md`；`--no-project-rules` 关闭 | [参考手册](docs/reference.md) |
| MCP 客户端 | 只支持 stdio 和工具调用（`initialize` / `tools/list` / `tools/call`），默认关闭；有副作用的 MCP 工具每次审批；项目 `.mcp.json` 首次使用要确认信任 | [docs/mcp.md](docs/mcp.md) |
| 上下文管理 | 超大工具结果溢出到会话文件（默认开）；接近窗口上限时确定性摘要旧轮次，不调用模型 | [参考手册](docs/reference.md) |
| Watchdog | 任务级停滞 / 重复 / 预算 / 超时巡检，默认关闭 | [docs/watchdog.md](docs/watchdog.md) |
| HarnessKnight 适配层 | 可选的外部安全审查服务，默认关闭 | 下文「安全边界」 |
| Docker 沙箱 | CLI `--backend docker`：一次运行一个容器（对话的各轮和 Worker 共用），命令和文件读写都在容器里；默认断网，工作区挂到 `/workspace`。Docker 起不来时调用模型前退出码 3，不会退回 local。默认仍是 LocalBackend，它不是沙箱。离线测试用假 Docker，真实冒烟尚未跑。 | [docs/docker_backend.md](docs/docker_backend.md) |
| Harbor / Terminal-Bench 官方接入 | Harbor 0.26.0 外部 agent + ExecBackend；容器生命周期与评分由 Harbor 管理；固定 18 题 id。假环境与离线故障回归已验，真 Docker fixture、完整 dry-run 和真实成绩仍未验证。 | [docs/terminal_bench.md](docs/terminal_bench.md) |
| Project Assistant（代码 RAG） | 文档 / 代码入库、带 `path:start-end` 引用的检索；默认 vector + BM25 混合检索，rerank 默认关闭 | [应用说明](applications/project_assistant/README.md) |

### 只有离线管道，没有真实结果

| 项目 | 已有 | 没有 |
| --- | --- | --- |
| 流式输出、并行只读工具 | 连续对话默认流式（OpenAI 兼容 / DeepSeek；Anthropic 整段到达并说明），一次性任务仍要 `--stream`；`--parallel-readonly-tools`；离线测试和本机假供应商 | 付费冒烟、真实首字延迟 |
| Trigger（定时 / 文件变化唤醒 Worker） | 库 + `scripts/demo_triggers.py` | CLI 入口 |
| 生成答案质量 | 分层打分管道，用合成答案验证 | 真实模型 80 题结果 |
| Terminal-Bench | `--synthetic` 为合成报告；`--fixture` 走 Harbor；`--fixture --backend docker` 保留独立的本地 CLI 容器链路冒烟（默认假 Docker）。两条 fixture 的真 Docker 路径均未实测 | 真实子集成绩、真 Docker fixture 与完整 dry-run |

## 评测数据

| 项目 | 结果 | 样本与条件 | 来源 |
| --- | --- | --- | --- |
| 检索 hybrid MRR | 0.845（vector 0.678，BM25 0.759） | 80 题集的 test 划分，28 道可答题；参数在 tune 划分上选定；2026-10-21，当时的语料 | [报告](applications/project_assistant/evaluation/reports/bailian-80q-summary-2026-10-21.md) |
| 受控 coding 任务成功率 | 改动前 2/3 → 改动后 5/5 | 同一个夹具任务；qwen-plus 录像，改动前 3 次、改动后 5 次；2026-11-02 | [报告](docs/reports/m1_coding_comparison-20261102T111829Z-b21f9bdd6a3745a4b572a5e3dcf309e1.md) |
| 该任务平均总 token | 80780 → 36185.4（−55.2%） | 同上；改动后平均约 0.030 元/次 | 同上 |
| 离线 harness 场景 | 6/6 | 脚本化模型，测的是框架机制，不是模型能力 | `baseagent --eval-harness` |

检索各模式（test 划分，只计可答题）：

| 模式 | R@1 | R@5 | MRR |
| --- | ---: | ---: | ---: |
| vector | 0.378 | 0.710 | 0.678 |
| BM25 | 0.407 | 0.734 | 0.759 |
| hybrid（默认） | 0.567 | 0.782 | 0.845 |
| hybrid + qwen3-rerank | 0.583 | 0.770 | 0.857 |

真实 80 题生成质量、Terminal-Bench 真实子集，以及流式 / 并行 / 主 Agent 对话的付费冒烟都还没跑。付费命令要单独授权并带 `--budget-cny` 上限，见 [docs/eval.md](docs/eval.md)。

## 失败与取舍

- rerank 默认关闭：MRR 只高约 0.012，R@5 反而从 0.782 降到 0.770，每次查询多约 1.4 万 token。
- MRR 只说明找到了证据，不说明答对了；生成质量只验证过打分管道。
- coding 数字来自一个受控夹具任务的少量录像，不代表通用编码能力。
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
python -B scripts/demo_duplex.py         # 假模型演示主 Agent + 两个 Worker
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
- 撞上限时输入 `/continue [N]` 在对话里提高本轮步数和模型调用上限，已用计数不清零、已完成的工具调用不重做；`--budget-cny` 不会因此清零或提高。
- 常用命令：`/status`、`/wait`、`/cancel <id|all>`、`/tell <id> <text>`、`/checkpoints`、`/undo`、`/rewind N`、`/exit`；侧聊 `/side <问题>`、`/side-stop`、`/side-retry`、`/side-end`（本分支，见 [docs/side.md](docs/side.md)）。
- 默认是主 Agent 模式：主 Agent 不读写文件、不跑命令，需要动手时派出 Worker；Worker 默认只拿只读工具，用户明确要求修改时才允许写入。主 Agent 这一轮和它派出的 Worker 共用步数、模型调用和可选的 `--budget-cny`；续跑沿用已花金额。完整规则见 [参考手册](docs/reference.md#共享预算) 和 [预算共享](docs/router_worker.md#预算共享)。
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

作用范围：两者都作用于一次性任务、连续对话的主 Agent 和它派出的每个 Worker（Worker 继承入口的中间件、审批策略和 Watchdog 设置）；这条路径目前没有专门测试。

- Watchdog 按会话计数：每个 Worker 的 `--watchdog-max-*` 单独计算，不是整轮总额。
- 停滞规则只把写入（`write_file` / `edit_file` / `apply_patch`）和 `verify_command` 算作进展；只读 Worker 和主 Agent 连续 5 步没有这两类调用会被停止。只读任务请设 `--watchdog-stall-abort-steps 0`。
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
| 主 Agent 与 Worker | [docs/router_worker.md](docs/router_worker.md) |
| TUI / Web 前端 | [docs/ui.md](docs/ui.md) |
| 可打断等待、接回后台任务 | [docs/job_wait.md](docs/job_wait.md) |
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

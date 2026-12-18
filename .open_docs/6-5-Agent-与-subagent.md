# Agent 与 subagent

**导航**: [Wiki 目录](index.md) | 上一页: [多环境部署](6-4-多环境部署.md) | 下一页: [看图（--vision）](6-6-看图-vision.md)

<details>
<summary>相关源码文件</summary>

- `docs/router_worker.md`
- `docs/inbox.md`（「subagent 结果接着处理」）
- `docs/checkpoints.md`
- `src/baseagent/agent/workers.py`（`WorkerManager`、`SingleWriterMiddleware`、`TurnBudget`、`SharedBudgetMiddleware`）
- `src/baseagent/agent/router.py`（模式常量、`SUBAGENT_PROMPT`、`MAIN_AGENT_PROMPT`、`WORKER_PROMPT`）
- `src/baseagent/agent/inbox.py`
- `src/baseagent/chat/session.py`（`continue_with_results`、`wake_pending`）
- `src/baseagent/chat/text.py`（`MODE_LABELS`）
- `src/baseagent/main.py`

</details>

连续对话（不带任务运行 `baseagent`）默认是一个**能自己干活的 Agent**：它拥有入口授权的全部工具，简单问题直接回答、直接读文件改代码跑命令；需要并行或隔离时再派后台 subagent（子 agent），**不等它结束就继续工作和对话**，结果之后自动送回。一次性任务 `baseagent "task"` 仍是单 Agent，不能派 subagent。

文档和界面里叫「subagent」；内部类型名和工具名仍叫 worker（`WorkerManager`、`delegate_task`、`message_worker`、id `w1`、会话 `<主会话 id>-w1`）。

## 三种对话模式

| 模式 | 怎么进入 | Agent 自己的工具 | 能否派 subagent |
| --- | --- | --- | --- |
| `agent`（默认） | 新对话不写模式开关 | 入口授权的全部工具，加 `delegate_task`、`message_worker` | 能 |
| `single-agent` | `--no-main-agent` | 入口授权的全部工具 | 不能 |
| `main-agent`（旧模式） | `--main-agent` | 只有 `delegate_task`、`message_worker` | 能，且只能靠派工干活 |

- 模式写在会话元数据 `metadata["session_mode"]`，**已有会话保持创建时的模式**：默认值改变之前创建的主 Agent 会话恢复后仍是旧模式，界面上也仍叫「主 Agent」「Worker」。
- `--main-agent` 只为兼容旧会话和旧行为保留，不再推荐；旧模式的提示词和契约一字未改，续跑旧会话不会报配置变化。
- `--main-agent`、`--max-workers` 只用于连续对话，和一次性任务一起用是参数错误；`--subtasks-config` 与 `--main-agent` 互斥，带它的新对话是单 Agent。
- 用一次性任务续接一个能派 subagent 的会话（`baseagent "task" --session <id>`）会被拒绝（退出码 1），提示改用对话继续。
- `/status` 第二行是 `Mode: …`；TUI 状态栏和 Web 页头显示同一段说明（例如「Agent（自己干活，按需派 subagent）」）。

## 什么时候派 subagent

| 角色 | 做什么 | 不做什么 |
| --- | --- | --- |
| Agent（默认） | 自己回答、读、改、跑命令；需要并行或隔离时调用 `delegate_task(task, allow_writes=false)`，告诉用户派了谁，然后继续；下一步离不开结果时用 `wait=true` 同步等；用 `message_worker(task_id, text)` 补要求 | 不为一个简单问题或一次读文件派 subagent；不编造结果；subagent 成功后不重做同一件事 |
| 旧主 Agent（`--main-agent`） | 闲聊和澄清直接回答，需要仓库时派工，转述结果 | 没有读写、搜索和命令工具 |
| subagent | 用入口已授权的工具完成任务，最后写一段汇报 | 不直接对用户说话；不能再派一层（深度 1）；不会多出入口没有的工具 |

「什么时候派」由提示词引导（默认模式在入口系统提示后追加 `SUBAGENT_PROMPT`），不是硬保证。硬保证在工具面：只读 subagent 没有写入工具；subagent 没有派工工具；有可写 subagent 时 Agent 自己的破坏性工具被拒绝。

subagent 没有类型，只看这次是否允许写入：

- `allow_writes=false`（默认）：只拿入口工具里 `retry_safe` 的只读子集；即使开了 `--allow-command` 也没有 `run_command`。
- `allow_writes=true`：只在用户明确要求修改时使用，拿到入口工具全集；写入仍受 `--allow-write` / `--allow-command` / `--tool-policy` 约束，需要审批的调用照常停下。
- 文件检查点：subagent 写的文件记在**派出它的那一轮**的检查点里（标出 `worker_id`）；`/undo` 按 Agent 的轮次撤销，有可写 subagent 在运行或等审批时拒绝撤销。

## 一次派生的时序

```mermaid
sequenceDiagram
    participant U as 用户
    participant A as Agent（对话线程）
    participant WM as WorkerManager
    participant W as subagent（会话 <sid>-w1）

    U->>A: "查一下 X，顺便把 Y 改了"
    A->>WM: delegate_task(task)
    WM->>WM: 检查 --max-workers / 单写者 / 共享预算
    WM-->>A: {task_id: "w1", status: "running"}
    WM->>W: 后台线程 run_agent
    A->>A: 同一轮里继续自己改 Y
    A-->>U: "已派出 w1；Y 已改好"（本轮结束）
    U->>A: "你好"（不被阻塞）
    A-->>U: "你好！"
    W-->>WM: 结束：summary / citations / paths ...
    WM-->>A: 推送（Agent 已停下 → 立即接着处理）
    A-->>U: "w1 查到了：……"
```

- **推送内容**：`task_id`、`status`、`summary`（最多 4000 字符）、`summary_truncated`、`citations`、`paths`、`call_ids`、`spill_refs`；失败或取消时多一个 `detail`（如 `max_steps_exceeded`、`shared_max_model_calls`）。不带工具原文，完整输出留在 subagent 会话的账本和 spill 文件里。
- **Agent 还在干活时**：推送在它下一次模型调用前随收件箱送达（工具结果都齐了之后）。
- **Agent 已经停下时**（本轮正常结束、没有待答审批）：结果立即作为一条系统附加消息交给 Agent，让它接着做（`ChatSession.continue_with_results`）。这**不是新的一轮**：轮次号、文件检查点、`/undo` 和共享预算都算在派出 subagent 的那一轮里。
  - 用户优先：有没送达的插话或 `/queue` 时先处理用户消息。
  - 不唤醒 Agent 的情况：用户自己取消的 subagent、只是停下等审批的 subagent、Agent 这一轮没有正常结束（取消、审批、撞上限）。
  - 用户两条消息之间最多自动接着处理 8 次（`AUTO_CONTINUE_LIMIT`），之后的结果等下一条用户消息。
  - 只在后台线程跑回合的前端这样做（终端 CLI、TUI、Web）；管道等顺序输入仍随下一行送达。
  - 事件 `agent_continued`；终端打印「（w1 的结果已送达：Agent 接着处理。）」。
- **同步等待**：`delegate_task(task, wait=true)` 在这次工具调用里等 subagent 结束，结果（外加 `waited` 秒数）直接作为工具结果返回，不再推送一遍。用户发来新的一行、回合被取消、时限到了或 subagent 停下等审批时，等待提前结束：结果是 `status: running` 加 `wait_ended`（`interrupted` / `cancelled` / `deadline` / `awaiting_approval`），subagent 继续跑，结果之后按异步规则送达。

## 并发规则

| 规则 | 说明 |
| --- | --- |
| 数量上限 | `--max-workers N`（默认 2）：同时运行中或等审批的 subagent 上限 |
| 只读可并行 | 只读 subagent 可以同时跑多个 |
| 单写者 | 同一时间最多一个写入者，**Agent 自己也算**：有可写 subagent 时，Agent 自己的破坏性工具（`write_file`、`edit_file`、`apply_patch`、`run_command`、`verify_command`、`start_job`、`job_kill`、共享笔记发布/撤回、没有注解的 MCP 工具）被拒绝，消息以 `rejected: single_writer (subagent w1 holds write tools)` 开头；读取和 `update_plan`、`job_wait` 等照常可用 |
| 超限即拒绝 | `delegate_task` 返回失败，例如 `rejected: max_workers (2/2 active: w1, w2)`；不排队，原因原样回到对话 |

## 共享预算

- 每一轮一份共享预算（`TurnBudget`）：Agent 自己的调用和这一轮派出的所有 subagent，共用 `--max-steps`、`--max-model-calls` 和可选的 `--budget-cny`。连续对话默认 16 步 / 16 次模型调用。Agent 自己干得越多，留给 subagent 的越少。
- 计数在最内层中间件 `SharedBudgetMiddleware` 上加锁检查，并发下合计不超过上限；派出 subagent 时为 Agent 的下一次回复预留 1 次调用和 1 步。单个 subagent 上限为 `min(12, 剩余 − 1)` 步，工具调用 `min(24, Agent 本轮剩余工具额度)`。
- 续跑同一轮（再发一条消息、`/continue`、`--resume`）沿用已花的步数、模型调用和金额，重启后按会话里保存的用量（Agent 加这一轮所有 subagent）重建；恢复不出用量时一次请求都不放行（`budget_unknown`），不会变成不限额。
- `/continue [N]` 只增加步数和模型调用，从不提高 CNY 上限；要接着花钱只能显式给更大的 `--budget-cny`。
- `--budget-cny` 是软上限，默认按 qwen-plus 单价（输入 0.8、输出 2 元/百万 token）估算，可用 `--input-cny-per-million` / `--output-cny-per-million` 改单价（见 [自托管模型](6-7-自托管模型.md)）。
- 共享额度用完的 subagent 记为 `failed`，`detail` 为 `shared_max_model_calls` / `shared_max_steps` / `shared_budget_cny`。

## 对话命令与审批

| 命令 | 作用 |
| --- | --- |
| `/status` | 对话模式、会话用量、本轮共享预算，以及所有 subagent 的状态、用时、用量、是否可写 |
| `/wait` | 阻塞到没有运行中的 subagent（Ctrl+C 只停止等待） |
| `/cancel <id>` / `/cancel all` | 取消 subagent；`run_command` 起的子进程整组回收 |
| `/tell <id> <text>` | 给运行中或等审批的 subagent 补要求，在它下一次模型调用前注入；Agent 的 `message_worker` 走同一路径 |

- 普通一行永远交给对话里的 Agent，不会自动转给 subagent。
- subagent 的待审批调用显示在对话里（`Allow write_file for subagent w2? [y/N]`），按到达顺序逐条询问；停在审批的 subagent 不阻塞其它 subagent 和对话。
- `/exit` 时还有 subagent 在跑会先询问：`c` 取消并退出，`w` 继续等待。进程异常退出时仍在运行的 subagent 下次进入记为 `cancelled`（`detail: process_exited`），不会自动重跑。

## 成本

默认模式下简单的读写和问答由 Agent 自己完成，调用次数与单 Agent 相同。真正派 subagent 时至少多出「派工 1 次 + Agent 接着说 1 次 + subagent 若干次」；旧 `--main-agent` 模式下每个需要动手的请求都走这条路。付费冒烟尚未跑。

演示（离线、费用 0）：`python -B scripts/demo_duplex.py`。

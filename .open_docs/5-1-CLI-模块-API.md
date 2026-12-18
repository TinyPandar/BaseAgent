# CLI 模块 API

**导航**: [Wiki 目录](index.md) | 上一页: [参考](5-参考.md) | 下一页: [配置模块 API](5-2-配置模块-API.md)

<details>
<summary>相关源码文件</summary>

- `src/baseagent/main.py`
- `src/baseagent/agent/agent.py`
- `src/baseagent/kernel/agent.py`
- `src/baseagent/kernel/hooks.py`
- `src/baseagent/chat/session.py`
- `src/baseagent/cli_chat.py`
- `src/baseagent/output.py`
- `src/baseagent/session/store.py`
- `src/baseagent/evaluation.py`
- `docs/ui.md`、`docs/output.md`、`docs/reference.md`

</details>

## `baseagent.main.main`

```python
def main(argv=None, *, configure_parser=None, capability_factory=None,
         model_factory=None, system_prompt=SYSTEM_PROMPT, backend_factory=None, reviewer_factory=None) -> int
```

| 参数 | 说明 |
| --- | --- |
| `argv` | 参数列表，`None` 时读取 `sys.argv` |
| `configure_parser` | 回调，接收 `argparse.ArgumentParser`，供应用增加参数 |
| `capability_factory` | 替换/扩展能力装配（应用层使用） |
| `model_factory(args)` | 注入模型（测试与 Project Assistant 注入 `ScriptedModel`） |
| `system_prompt` | 默认 `SYSTEM_PROMPT`（编码助手指令） |
| `backend_factory(args, root, protected_paths)` | 替换 `--backend docker` 的 `DockerBackend` 构造 |
| `reviewer_factory(args)` | 替换 `--auto-review` 的评审模型 |

返回值为进程退出码（`0` / `1` / `2` / `3` / `130`）。

## `run_agent`（Harness）

```python
from baseagent.agent import run_agent

state = run_agent(
    model, user_input=None, *, tools,
    middleware=(), system_prompt="You are a helpful agent. Use tools to verify facts before answering.",
    max_steps=None, max_tool_calls=None, max_model_calls=None,
    store=None, session_id=None, workspace_root=None,
    compaction_max_chars=None, compaction_keep_turns=None, summarizer=None,
    max_context_bytes=None, max_tool_context_bytes=None,
    runtime_config=None, accept_config_changes=False,
    max_total_tokens=None, max_duration_seconds=None,
    tool_policy=None, cancellation=None, completion_policy=None,
    estimate_model=None, preauthorize_model=None, accept_request_bound_violation=False,
    subtasks=None, request_observer=None, auto_review=None,
)
```

- 带 `user_input` 开始新一轮；不带则恢复已持久化的未完成轮次，**不重置预算**。
- `store=None` 且提供 `subtasks` 时，自动使用进程内 `MemorySessionStore`；返回状态带 `metadata.execution_storage = {"durable": false, "resumable": false}` 与 `metadata.subtask_tree`。
- `runtime_config` 可携带 `spill`、`guards`、`stream`、`parallel`、`watchdog`、`compaction`、`vision` 等子配置；其摘要进入恢复指纹。`vision` 子配置开启看图请求处理（接图、试探、对账），不能与模型预授权或估算同用。
- `auto_review` 只决定原本会停下等人审批的调用，看不到已被策略允许或拒绝的调用。
- 库调用的步数/模型/工具上限必须是整数；布尔、小数、非有限值在派发前被拒绝。

## `iter_agent`（Kernel）

```python
def iter_agent(model, state: KernelState, *, tools: ToolRegistry,
               hooks: Iterable[AgentMiddleware] = (), cancellation: CancellationToken | None = None
               ) -> Iterator[AgentEvent]
```

推进一个已准备的任务并产出 `AgentEvent`；需要把迭代器消费完，结果写在传入的 `state` 上。`state.to_dict()` / `KernelState.from_dict(...)` 支持 JSON 检查点。模型对象只需实现 `complete(messages, tools)`；自定义适配器还可以实现 `complete_with_control(messages, tools, *, cancellation, timeout)`。

## 中间件协议（`AgentMiddleware`）

| 方法 | 时机 |
| --- | --- |
| `before_agent(state)` / `after_agent(state)` | 回合开始 / 结束 |
| `before_model(state)` / `after_model(state, message)` | 每次模型调用前 / 后 |
| `wrap_model_call(request: ModelRequest, handler)` | 包装模型调用，可重试或返回替代结果 |
| `before_tool(request: ToolCallRequest)` | 标记账本 `running` 之前的本地预检 |
| `wrap_tool_call(request, handler) -> ToolResult` | 包装工具执行 |
| `after_tool(request, result)` / `on_tool_failure(request, result)` | 工具完成后 / 失败时的收尾钩子 |

`MiddlewarePipeline` 组合这些钩子：before 按注册顺序，after 按逆序，第一个注册的包装器在最外层。

## `ChatSession`（对话层）

`baseagent.chat.ChatSession` 是 CLI / TUI / Web 共用的会话与事件层（`docs/ui.md`）：

| 方法 | 作用 |
| --- | --- |
| `turn(text, ask)` | 同步执行一轮（CLI） |
| `send(text)` | 在后台线程执行一轮并立即返回；回合进行中返回 `"queued"`（进入收件箱） |
| `interject(text, mode=STEER)`、`submit(text)` | 插话 / 提交 |
| `approve(call_id, digest, *, worker=ANY)` / `deny(...)` / `decide(...)` | 审批；不匹配抛 `ApprovalMismatch` |
| `continue_command(rest)` | `/continue [N]` |
| `cancel(target)` / `cancel_all(why)` / `cancel_turn()` / `interrupt()` | 取消 subagent / 本轮 |
| `tell(worker_id, text)` / `wait(timeout=None)` | 给 subagent 补要求 / 等待 subagent 结束 |
| `continue_with_results(text, ask)` / `wake_pending(ask)` | subagent 结果送达而 Agent 已停下时，让 Agent 接着处理（不算新一轮，算在派出它的那一轮）；`wake_pending` 供顺序输入的 CLI 使用 |
| `checkpoint_command(...)` / `checkpoints()` / `undo(target="last", *, force=False)` | 检查点与撤销 |
| `job_command(text)` / `list_jobs()` / `kill_job(target)` | 后台任务 |
| `status()` / `status_lines()` / `history(limit)` / `snapshot()` | 状态与历史；`status()` 含 `mode`（`agent` / `main-agent` / `single-agent`）、`mode_label`、`busy_text`、共享预算与各 subagent |
| `events_after(after_id)` | 从 `EventBuffer` 读取增量事件（TUI 50 ms 轮询，Web 转为 SSE） |
| `exit(*, force=False)` | 退出（有 subagent 在跑时先询问） |

事件格式：`{"id": n, "kind": "...", "ts": 秒, "data": {...}}`，`id` 在一个进程的一个会话内从 1 单调递增。

### Web HTTP 接口（`web/server.py`，摘自 `docs/ui.md`）

| 方法与路径 | 作用 |
| --- | --- |
| `POST /messages {"text"}` | 发送消息或斜杠命令 |
| `POST /approvals {"call_id","digest","decision","worker"?}` | 审批（不匹配 409） |
| `POST /interrupt` | 停止 Agent 这一轮（空闲时 409） |
| `POST /workers/{id}/cancel`、`POST /workers/{id}/tell {"text"}` | subagent 控制（路径沿用内部名 worker） |
| `GET /status` | 状态 |
| `POST /side/messages`、`/side/stop`、`/side/retry`、`/side/end`，`GET /side/events` | 侧聊 |

## `SessionStore`（会话存储）

```python
from baseagent.session import SessionStore, MemorySessionStore
store = SessionStore(".baseagent/sessions.sqlite3")
```

| 方法 | 作用 |
| --- | --- |
| `load(session_id)` / `save(state, calls, *, event=None)` | 读取 / 保存检查点 |
| `exclusive(session_id)` | 会话锁上下文 |
| `decide_tool(session_id, call_id, decision, expected_digest)` | 审批 |
| `resolve_call(session_id, call_id, result)` / `resolve_usage(session_id, usage, unknown_calls)` | 对账 |
| `request_cancellation(session_id, *, task_id=None)` / `clear_cancellation(session_id, request_id, *, task_id=None)` | 取消 |
| `task_tree` / `task_node` / `create_task` / `decide_task_tool` / `resolve_task_call` / `resolve_task_usage` / `acknowledge_task_bound` | 子任务节点 |
| `list_sessions` / `inspect_session` / `export_session` / `backup` / `delete_session` / `cleanup` | 维护 |
| `events` / `event_page` / `follow_events` / `prune_events` | 事件 |
| `checkpoints(session_id)` / `rewind(workspace, session_id, target="last", *, force=False)` | 文件检查点 |
| `publish_memory` / `search_shared_memory` / `withdraw_memory` | 工作区共享笔记 |

`MemorySessionStore` 提供相同的节点恢复 API，但关闭即销毁内容，不能跨进程恢复。

## 输出模块（`baseagent.output`）

| 名称 | 作用 |
| --- | --- |
| `exit_code(status)` | 由 `RunStatus` 得到退出码 |
| `usage(state, model_name=None)` | 生成 `usage` 字段（已知价目时含 `cny`） |
| `pending_approval(state, store=None)` | 待审批调用描述 |
| `patches(state, store)` | 本轮成功的 `apply_patch` 摘要 |
| `result(state=None, *, session_id=None, error=None, ...)` | 生成 `schema_version: 1` 结果对象 |
| `MachineOutput` | `json` / `jsonl` 输出器 |

## 离线评测（`baseagent.evaluation`）

```python
from baseagent.evaluation import evaluate
report = evaluate(cases=["approval", "recovery"], report_path=".baseagent/eval-report.json")
```

可选场景：`coding`、`approval`、`recovery`、`cancellation`、`memory`、`delegation`。

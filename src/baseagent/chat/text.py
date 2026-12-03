"""Chat text shared by every chat frontend: stop explanations, approval previews, /status lines.

Moved verbatim from ``cli_chat`` so the CLI, TUI and Web show the same words for
the same situation. ``cli_chat`` re-exports the public names.
"""

from __future__ import annotations

import json
import sqlite3

from baseagent.agent.router import AGENT_MODE, MAIN_AGENT_MODE, SINGLE_AGENT_MODE, has_subagents, session_mode
from baseagent.agent.state import RunStatus
from baseagent.agent.workers import ACTIVE, preview, worker_label as duplex_worker_label
from baseagent.timestamps import text_utc

# One wording for the chat mode in every frontend: CLI /status, TUI status bar, Web header (docs/router_worker.md).
MODE_LABELS = {
    AGENT_MODE: "Agent（自己干活，按需派 subagent）",
    MAIN_AGENT_MODE: "主 Agent（旧模式 --main-agent：只对话和派工）",
    SINGLE_AGENT_MODE: "单 Agent（不派 subagent）",
}


def mode_label(mode):
    return MODE_LABELS.get(mode, mode)


def agent_name(mode):
    """What process copy calls the chat's main participant.

    Only the legacy ``--main-agent`` chat still says 主 Agent; the default agent and the
    ``--no-main-agent`` single agent both say Agent, like their mode labels.
    """
    return "主 Agent" if mode == MAIN_AGENT_MODE else "Agent"


def busy_text(mode):
    """The status bar's "replying" note, in the same words as the mode label."""
    return f"{agent_name(mode)} 回复中…"


def _budget_parties(state):
    """Who shares a chat turn's budget, as named in stop explanations (None for a single agent)."""
    mode = session_mode(state)
    if mode == AGENT_MODE:
        return "agent + subagents"
    return "main agent + workers" if mode == MAIN_AGENT_MODE else None


def arguments_preview(store, state, call_id, limit=300):
    try:
        request = json.loads(store.call(state, call_id)["request_json"])
        arguments = request["function"]["arguments"]
    except (ValueError, KeyError, TypeError, sqlite3.Error):
        return ""
    return _preview(arguments, limit)


def patch_approval_text(workspace, request_json):
    """Pending apply_patch: header, file count and the whole-batch diff computed against the workspace now.

    None for any other tool. The diff is bounded by MAX_PATCH_DIFF_CHARS; the marker then points to
    --inspect-session for the full request. Nothing is written.
    """
    try:
        function = json.loads(request_json)["function"]
        if function.get("name") != "apply_patch" or workspace is None:
            return None
        operations = json.loads(function["arguments"])["operations"]
    except (ValueError, KeyError, TypeError):
        return None
    from baseagent.tools.patch import describe, preview_patch
    from baseagent.tools.result import ToolFailure
    try:
        return describe(preview_patch(workspace, operations), pending=True)
    except (ToolFailure, OSError) as exc:
        count = len(operations) if isinstance(operations, list) else 0
        return (f"apply_patch 待审批：{count} 个文件；现在无法预览 diff：{exc}。"
                "批准后执行前还会整批校验，同样会被拒绝。完整请求见 --inspect-session。")


def call_request_json(store, state, call_id, node=None):
    if node is not None:
        return next((record.get("request_json") for record in node.get("tool_calls", ())
                     if record.get("call_id") == call_id), None)
    try:
        return store.call(state, call_id)["request_json"]
    except (ValueError, KeyError, TypeError, sqlite3.Error):
        return None


def node_arguments_preview(node, call_id, limit=300):
    for record in node.get("tool_calls", ()):
        if record.get("call_id") == call_id:
            try:
                return _preview(json.loads(record["request_json"])["function"]["arguments"], limit)
            except (ValueError, KeyError, TypeError):
                return ""
    return ""


def worker_nodes(store, state):
    if store is None or not state.session_id or not state.turn_id:
        return []
    try:
        return store.task_tree(state.session_id, state.turn_id)["nodes"]
    except (ValueError, OSError, sqlite3.Error):
        return []


def pending_worker(store, state):
    for node in reversed(worker_nodes(store, state)):
        metadata = node["state"]["metadata"]
        if node["state"]["status"] == RunStatus.AWAITING_APPROVAL and metadata.get("approval_request"):
            return node
    return None


def _preview(value, limit):
    text = value if isinstance(value, str) else repr(value)
    text = text.replace("\r", "").replace("\n", "\\n")
    return text if len(text) <= limit else text[: limit - 3] + "..."


# Tool-side result caps: (argument name, default) used to explain truncation.
RESULT_LIMITS = {"glob": ("max_results", 200), "grep": ("max_matches", 100)}
PREVIEW_ITEMS = 10


def list_preview(name, arguments, data, limit, max_items=PREVIEW_ITEMS):
    """Describe list-shaped results by count; None when the result is not a list."""
    if isinstance(data, list):
        items, truncated = data, False
    elif isinstance(data, dict):
        lists = [value for value in data.values() if isinstance(value, list)]
        if len(lists) != 1:
            return None
        items, truncated = lists[0], data.get("truncated") is True
    else:
        return None
    try:
        values = json.loads(arguments or "{}")
    except ValueError:
        values = {}
    key, default = RESULT_LIMITS.get(name, (None, None))
    cap = values.get(key, default) if isinstance(values, dict) else default
    if type(cap) is not int:
        cap = default
    if truncated and cap is not None and len(items) >= cap:
        tool = f"tool stopped at {key}={cap}; more may exist"
    elif truncated and name == "grep":
        tool = "tool returned all matches; some long lines were clipped"
    elif truncated:
        tool = "tool reported its result as truncated"
    else:
        tool = "tool returned the complete result"
    shown = items[:max_items]
    omitted = len(items) - len(shown)
    lines = [f"tool result: {len(items)} item{'' if len(items) == 1 else 's'} ({tool}); "
             + (f"preview shows first {len(shown)}, {omitted} more not shown" if omitted else "preview shows all")]
    for item in shown:
        if isinstance(item, dict) and {"path", "line"} <= item.keys():
            item = f"{item['path']}:{item['line']}: {item.get('text', '')}"
        lines.append("  " + _preview(item, limit))
    return "\n".join(lines)


WORKER_STATUS = {
    RunStatus.RUNNING: "运行中",
    RunStatus.AWAITING_APPROVAL: "等待审批",
    RunStatus.COMPLETED: "已完成",
}

WORKER_REASONS = {
    RunStatus.MAX_STEPS_EXCEEDED: "用完了自己的步数上限",
    RunStatus.MAX_MODEL_CALLS_EXCEEDED: "用完了自己的模型调用上限",
    RunStatus.MAX_TOOL_CALLS_EXCEEDED: "用完了自己的工具调用上限",
    RunStatus.TOOL_LOOP_DETECTED: "连续重复同样的工具调用，被循环保护停下",
    RunStatus.CONTEXT_LIMIT_EXCEEDED: "上下文超出上限",
    RunStatus.FAILED: "模型或工具出错",
    RunStatus.CANCELLED: "被取消",
    RunStatus.INTERRUPTED: "被中断（Ctrl+C）",
    RunStatus.NEEDS_RECOVERY: "有结果不确定的工具调用，需要先核对",
    RunStatus.USAGE_UNAVAILABLE: "模型用量未知，无法核对 token 预算",
    RunStatus.MAX_TOKENS_EXCEEDED: "token 预算用完",
    RunStatus.DEADLINE_EXCEEDED: "超过本轮时长上限",
    RunStatus.WORKSPACE_CHANGED: "工作区文件在执行期间被改动",
}


def worker_label(status):
    status = RunStatus(status)
    return WORKER_STATUS.get(status, f"失败（{status.value}）")


def worker_explanation(node, *, paused, session_id=None, mode=None):
    """Explain in Chinese which subagent stopped, roughly why, and whether chat can retry."""
    child = node["state"]
    status = RunStatus(child["status"])
    reason = WORKER_REASONS.get(status, f"停在 {status.value}")
    detail = (child.get("error") or "").strip()
    lines = [f"执行 subagent（{node['task_id'][:8]}）没有完成：{reason}。"]
    if detail:
        lines.append(f"  详情：{_preview(detail, 300)}")
    if not paused:
        lines.append(f"  这个 subagent 已结束，{agent_name(mode)} 已收到失败结果。可以在对话里把任务说得更具体或拆小后再试。")
    elif status in (RunStatus.FAILED, RunStatus.CANCELLED, RunStatus.INTERRUPTED):
        lines.append("  可以在对话里重试：发送下一条消息时会先继续这个子 Agent，已完成的工具调用不会重做。")
    else:
        lines.append("  暂时不能在对话里直接重试：需要先处理这个子节点。用 /exit 退出后运行 "
                     f"baseagent --session {session_id or '<id>'} --task-tree 查看详情。")
    return "\n".join(lines)


# Turn limits: status -> (CLI option, used counter, limit field).
LIMITS = {
    RunStatus.MAX_STEPS_EXCEEDED: ("max-steps", "step", "max_steps"),
    RunStatus.MAX_MODEL_CALLS_EXCEEDED: ("max-model-calls", "model_calls", "max_model_calls"),
    RunStatus.MAX_TOOL_CALLS_EXCEEDED: ("max-tool-calls", "tool_calls", "max_tool_calls"),
}


def stop_explanation(state, *, interactive):
    """Explain why an unfinished turn stopped and how to continue it."""
    status = RunStatus(state.status)
    if status in LIMITS:
        return _limit_explanation(state, status, interactive)
    shared = state.metadata.get("shared_budget_exhausted")
    if shared and status == RunStatus.MAX_TOKENS_EXCEEDED and shared.get("reason") == "budget_unknown":
        sid = state.session_id or "<id>"
        if session_mode(state) == MAIN_AGENT_MODE:
            turn_word, party = "main-agent", "worker"
        else:
            turn_word, party = "agent", "subagent"
        what = (f"the {turn_word} turn this {party} belongs to is not recorded"
                if shared.get("unrecovered") == "worker_turn_unknown" else
                f"the {turn_word}'s spend in that earlier turn was not saved")
        return (f"The budget of the turn being resumed cannot be recovered ({what}; sessions from before budget "
                "records), so no model request is sent rather than running without a cap. To go on, set a cap "
                f"explicitly: baseagent --session {sid} --budget-cny <cap> (then /continue in chat, or add --resume "
                "for a one-shot session). That cap counts only the usage still known (the subagents' own sessions), "
                "not the unrecorded part.")
    if shared and status == RunStatus.MAX_TOKENS_EXCEEDED:
        parties = _budget_parties(state)
        who = f" ({parties})" if parties else ""
        sid = state.session_id or "<id>"
        return (f"--budget-cny exhausted for this turn{who}: CNY {shared.get('cost_cny')}/{shared.get('budget_cny')}, "
                "or a model call reported no usage so the spend cannot be checked. No further model request is sent. "
                "Resuming the turn (another message, /continue or --resume) keeps what it already spent, so it stops "
                f"again; to go on, raise the cap explicitly: baseagent --session {sid} --budget-cny <larger> (then "
                "/continue in chat, or add --resume for a one-shot session). Requests already sent before the cap was "
                "reached are billed even when they overshoot it.")
    detail = state.error or _usage_detail(state)
    text = _explain(status, detail)
    if status == RunStatus.USAGE_UNAVAILABLE:
        text += ("\nAutomatic model retries (--model-retries) stop here: a failed attempt (for example a "
                 "transport timeout) reported no usage, so the token budget cannot be checked before another "
                 "billed request. Verify provider usage, record it with --resolve-usage, then --resume.")
    return text


def _usage_detail(state):
    """Used/limit counters and how to continue, for stops that recorded no error text."""
    sid = state.session_id or "<id>"
    return (f"used steps {state.step}/{state.max_steps}, model calls {state.model_calls}/{state.max_model_calls}, "
            f"tool calls {state.tool_calls}/{state.max_tool_calls}. In chat, send another message to resume this turn "
            "or type /continue to also raise its limits; otherwise run: "
            f"baseagent --session {sid} --resume (raise --max-steps / --max-model-calls / "
            "--max-tool-calls above the used values if one of them is the reason).")


def _limit_explanation(state, status, interactive):
    option, used_field, limit_field = LIMITS[status]
    used, limit = getattr(state, used_field), getattr(state, limit_field)
    sid = state.session_id or "<id>"
    if status == RunStatus.MAX_TOOL_CALLS_EXCEEDED:
        raise_options = f"--max-tool-calls {max(used, limit) * 2}"
    else:
        # Steps and model calls advance together; raise both so the other
        # limit does not stop the resumed turn immediately.
        raise_options = (f"--max-steps {max(state.step, state.max_steps) * 2} "
                         f"--max-model-calls {max(state.model_calls, state.max_model_calls) * 2}")
    lines = [
        f"{_explain(status, '')}{option} {used}/{limit} used "
        f"(steps {state.step}/{state.max_steps}, model calls {state.model_calls}/{state.max_model_calls}, "
        f"tool calls {state.tool_calls}/{state.max_tool_calls}).",
        "The turn is unfinished. --resume continues this same turn and keeps the used counts, so raise "
        f"the limit above the used value: baseagent --session {sid} --resume {raise_options}",
    ]
    shared = state.metadata.get("shared_budget_exhausted")
    if shared:
        parties = "agent + subagents" if session_mode(state) == AGENT_MODE else "main agent + workers"
        lines.insert(1, f"The shared turn budget ran out first ({parties}): model calls "
                        f"{shared['model_calls']}/{shared['max_model_calls']}, steps {shared['steps']}/{shared['max_steps']}"
                        + (f", CNY {shared['cost_cny']}/{shared['budget_cny']}" if "budget_cny" in shared else "") + ".")
    if interactive:
        lines.append("To keep going here, type /continue: this turn gets one more per-turn allowance of steps and "
                     "model calls (/continue N gives N more), the used counts are kept and finished tool calls are not "
                     "repeated. A plain message does not raise the limits. /status shows the session ID and usage.")
    return "\n".join(lines)


def _explain(status, detail):
    prefixes = {
        RunStatus.FAILED: "Model or tool error: ",
        RunStatus.CANCELLED: "Turn cancelled: ",
        RunStatus.MAX_STEPS_EXCEEDED: "Step limit reached: ",
        RunStatus.MAX_MODEL_CALLS_EXCEEDED: "Model-call limit reached: ",
        RunStatus.MAX_TOOL_CALLS_EXCEEDED: "Tool-call limit reached: ",
        RunStatus.MAX_TOKENS_EXCEEDED: "Token budget exhausted: ",
        RunStatus.DEADLINE_EXCEEDED: "Turn deadline exceeded: ",
        RunStatus.USAGE_UNAVAILABLE: "Model usage is unknown, so the token budget cannot be verified: ",
        RunStatus.RESERVATION_UNAVAILABLE: "Model request reservation is unavailable: ",
        RunStatus.REQUEST_BOUND_VIOLATED: "Model request bound violated: ",
        RunStatus.CONTEXT_LIMIT_EXCEEDED: "Context limit exceeded: ",
        RunStatus.TOOL_LOOP_DETECTED: "Repeated tool loop stopped: ",
        RunStatus.WORKSPACE_CHANGED: "Workspace changed: ",
        RunStatus.NEEDS_RECOVERY: "Unresolved tool execution requires recovery: ",
        RunStatus.ABORTED_BY_WATCHDOG: "Watchdog stopped the turn: ",
    }
    return prefixes.get(status, f"Turn stopped ({status.value}): ") + detail



def backend_line(workspace):
    """``Backend: docker, image …`` for a container backend; None for the local backend (unchanged output)."""
    summary = getattr(getattr(workspace, "backend", None), "summary", None)
    return f"Backend: {summary()}" if callable(summary) else None


def status_lines(store, state, session_id, workspace, workers=None):
    """The /status block, one string per printed line."""
    out = _status_lines(store, state, session_id, workspace, workers)
    line = backend_line(workspace)
    if line is not None:
        index = next((i + 1 for i, text in enumerate(out) if "Workspace: " in text), len(out))
        out.insert(index, line)
    return out


def _status_lines(store, state, session_id, workspace, workers=None):
    out = []
    sid = state.session_id if state is not None else session_id
    if not sid:
        out.append(f"Session: not started\nWorkspace: {workspace.root}")
        out.extend(rules_lines(workspace))
        return out
    try:
        current = store.load(sid)
    except (OSError, sqlite3.Error) as exc:
        out.append(f"Session: {sid}\nCould not read session: {exc}")
        return out
    if current is None:
        out.append(f"Session: {sid} (not saved yet)\nWorkspace: {workspace.root}")
        return out
    out.append(f"Session: {current.session_id}")
    out.append(f"Status: {current.status.value}")
    out.append(f"Workspace: {current.workspace_root or workspace.root}")
    out.extend(rules_lines(workspace))
    out.append(f"Turn: {current.turn_id or '(none)'}")
    started = text_utc(current.turn_started_at)
    if started:
        out.append(f"Turn started: {started}")
    out.append(f"Tokens: {current.total_tokens} reported; {current.unknown_usage_calls} unknown usage calls")
    out.append(f"Attempts: steps {current.step}/{current.max_steps}, model {current.model_calls}/{current.max_model_calls}, "
               f"tools {current.tool_calls}/{current.max_tool_calls}")
    if current.max_total_tokens is not None:
        out.append(f"Token budget: {current.max_total_tokens}")
    if workers is not None:
        out.extend(worker_lines(workers, current))
        return out
    nodes = worker_nodes(store, current)
    if nodes:
        node = nodes[-1]
        child = node["state"]
        label = "已结束（失败）" if child["metadata"].get("closed_by_parent") else worker_label(child["status"])
        noun = "Worker" if session_mode(current) == MAIN_AGENT_MODE else "Subagent"
        out.append(f"{noun}: {node['task_id'][:8]} {label}; steps {child['step']}/{child['max_steps']}, "
                   f"model {child['model_calls']}/{child['max_model_calls']}, tools {child['tool_calls']}/{child['max_tool_calls']}"
                   + (f" ({len(nodes)} {noun.lower()}s this turn)" if len(nodes) > 1 else ""))
    elif has_subagents(current):
        out.append("Subagent: none in this turn")
    return out


WAIT_LABELS = {"showing_answer": "回答还没显示，等待尚未开始", "waiting": "正在等待它结束（可以继续输入）"}
DELIVERY_LABELS = {"finished": "已结束，结果未送达", "taken": "通知已取出，模型尚未收到", "received": "模型已收到，后续未确认处理",
                   "handled": "后续已处理", "reported": "结果已答复/汇报", "legacy": "旧记录"}


def job_label(job):
    """One background job for status displays: process state, wait state and delivery are separate facts."""
    parts = [job["job_id"], job["status"]]
    if job.get("exit_code") is not None:
        parts.append(f"退出码 {job['exit_code']}")
    if job.get("waiting"):
        parts.append(WAIT_LABELS.get(job["waiting"], job["waiting"]))
    if job["delivery"] in DELIVERY_LABELS:
        parts.append(DELIVERY_LABELS[job["delivery"]])
    if job["goal"] == "dropped":
        parts.append("目标已放弃")
    if job.get("purpose"):
        parts.append(job["purpose"][:60])
    return " · ".join(parts)


def job_lines(jobs):
    return ["Background jobs of this session:", *("  " + job_label(job) for job in jobs)] if jobs else []


JOB_STATUS_WORDS = {"running": "运行中", "exited": "已退出", "failed": "失败", "killed": "已停止", "lost": "进程已不在，退出码未知",
                    "unknown": "无法核对进程，/kill 不会停止它"}
JOB_COMMAND_PREVIEW = 120


def job_status_word(status):
    """``killed（已停止）``: the job_list status, with its meaning for people."""
    return f"{status}（{JOB_STATUS_WORDS[status]}）" if status in JOB_STATUS_WORDS else str(status)


def job_command_preview(argv):
    """The job's argv as one short line (arguments with spaces are quoted); not a shell command line."""
    words = [f'"{arg}"' if not arg or any(char.isspace() for char in arg) else arg for arg in map(str, argv or [])]
    return preview(" ".join(words), JOB_COMMAND_PREVIEW)


def job_row(job):
    """One /jobs line: id, status, pid while it runs, exit code, start (and end) time, command."""
    parts = [job["job_id"], job_status_word(job["status"])]
    if job["status"] in ("running", "unknown") and job.get("pid") is not None:
        parts.append(f"pid {job['pid']}")
    if job.get("exit_code") is not None:
        parts.append(f"退出码 {job['exit_code']}")
    parts.append(f"开始 {text_utc(job.get('started_at')) or '时间未知'}")
    if job.get("ended_at") is not None:
        parts.append(f"结束 {text_utc(job['ended_at'])}")
    if job.get("kind") == "run_command":
        parts.append("由 run_command 转入")
    if job.get("keep_running"):
        parts.append("keep_running：baseagent 退出后继续运行")
    if job.get("from_earlier_process"):
        parts.append("以前的进程启动")
    parts.append(job_command_preview(job.get("argv")))
    return " · ".join(parts)


def jobs_lines(listing):
    """The /jobs block for a JobManager.list() value (the same jobs job_list shows the model)."""
    jobs = listing.get("jobs") or []
    if not jobs:
        return ["后台任务：没有（本工作区没有运行中的任务，也没有尚未清理的已结束任务记录）。"]
    out = [f"后台任务：{len(jobs)} 个，运行中 {listing.get('running', 0)} 个"]
    out.extend("  " + job_row(job) for job in jobs)
    if listing.get("omitted"):
        out.append(f"  另有 {listing['omitted']} 个更早的已结束任务没有列出。")
    out.append("  /kill <任务id> 停止一个运行中的任务。")
    return out


def rules_lines(workspace):
    """The project rules line of /status: loaded or not, which file, size, truncated (never the text)."""
    if not hasattr(workspace, "get_instructions"):
        return []
    from baseagent.tools.instructions import describe_rules, rules_summary
    try:
        return [describe_rules(rules_summary(workspace, enabled=getattr(workspace, "project_rules", True)))]
    except OSError as exc:
        return [f"Project rules: could not be checked ({type(exc).__name__})"]


def worker_lines(workers, current=None):
    """AC9: every subagent with id, state, elapsed time and model calls used."""
    mode = session_mode(current)
    legacy = mode == MAIN_AGENT_MODE
    noun = "Worker" if legacy else "Subagent"
    out = []
    with workers._lock:
        records = list(workers.records.values())
    pool = workers.budget
    if pool is None and current is not None and current.status != RunStatus.COMPLETED:
        # After a restart: what the unfinished turn already spent, not an empty pool.
        try:
            pool = workers.budget_factory(resuming=True)
        except Exception:  # noqa: BLE001 -- display only.
            pool = None
    if pool is not None:
        budget = pool.snapshot()
        who = "main-agent turn + workers" if legacy else "agent turn + subagents"
        out.append(f"Turn budget (latest {who} it started): "
                   f"model {budget['model_calls']}/{budget['max_model_calls']}, "
                   f"steps {budget['steps']}/{budget['max_steps']}"
                   + (f", CNY {budget['cost_cny']}/{budget['budget_cny']}" if "budget_cny" in budget else ""))
    if not records:
        out.append(f"{noun}s: none in this session")
        return out
    active = sum(record.status in ACTIVE for record in records)
    out.append(f"{noun}s: {len(records)} ({active} active, at most {workers.max_workers}; one writer at a time)")
    for record in records:
        usage = workers.live_usage(record)
        out.append(f"  {record.id} {record.status} {duplex_worker_label(record)}; {record.elapsed():.1f}s; "
                   f"model {usage.get('model_calls', 0)}/{usage.get('max_model_calls', '?')}, "
                   f"steps {usage.get('steps', 0)}/{usage.get('max_steps', '?')}, "
                   f"tools {usage.get('tool_calls', 0)}/{usage.get('max_tool_calls', '?')}; "
                   f"{'writes' if record.allow_writes else 'read-only'}; {preview(record.task, 60)}")
    return out

"""Provider-independent agent loop with optional durable sessions."""

from __future__ import annotations

import json
import math
import time
from collections.abc import Iterable
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from baseagent.kernel import AgentEvent, iter_agent
from baseagent.kernel.agent import _as_dict as _as_dict  # noqa: PLC0414 -- Compatibility export.
from baseagent.kernel.agent import _pending_calls as _pending_calls  # noqa: PLC0414 -- Compatibility export.
from baseagent.kernel.agent import _tool_calls as _tool_calls  # noqa: PLC0414 -- Compatibility export.
from baseagent.kernel.context import input_bytes
from baseagent.kernel.errors import BadRequestError, ModelTimeoutError
from baseagent.kernel.hooks import LoopHooks, TaskStopped
from baseagent.kernel.model import Model
from baseagent.llm.estimation import TokenEstimate
from baseagent.llm.reservation import ReservationUnavailable, TokenReservation
from baseagent.llm.response import ModelResponse, TokenUsage
from baseagent.middleware import (
    AgentMiddleware,
    MiddlewarePipeline,
    ModelRequest,
    ToolCallRequest,
)
from baseagent.session.compatibility import check_contract, runtime_contract
from baseagent.tools.context import ToolContext
from baseagent.tools.memory import compaction_settings, project_history
from baseagent.tools.policy import ToolPolicy, request_digest
from baseagent.tools.registry import ToolRegistry
from baseagent.tools.result import ErrorCode, ToolResult

from .cancellation import CancellationToken, Cancelled
from .compaction import StructuredSummarizer, Summarizer, compact_history
from .context import ContextLimitExceeded, ContextPolicy
from .errors import BudgetExceeded, TaskPaused, WorkspaceChanged
from .events import event
from .gateway import RESTRICTIONS, GatewayPolicy, origin_fields
from .guards import prior_reads, repeat_result, successful_write_since
from .scope import ExecutionScope
from .state import RunStatus, State

if TYPE_CHECKING:
    from baseagent.session import SessionStore


def _set_limits(state: State, max_steps: int | None, max_model_calls: int | None, max_tool_calls: int | None) -> None:
    if max_steps is not None:
        state.max_steps = max_steps
    if max_model_calls is not None:
        state.max_model_calls = max_model_calls
    if max_tool_calls is not None:
        state.max_tool_calls = max_tool_calls
    if any(type(value) is not int or value < minimum for value, minimum in
           ((state.max_steps, 1), (state.max_model_calls, 1), (state.max_tool_calls, 0))):
        raise ValueError("step/model limits must be positive integers and tool limit a nonnegative integer")


def _spill_config(state):
    from .spill import DEFAULT_CONFIG
    metadata = state.metadata.get("spill_config", {})
    config = {**DEFAULT_CONFIG, **metadata}
    if "single_chars" not in metadata and metadata.get("threshold_tokens") is not None:
        # Legacy sessions persisted only the token threshold.
        config["single_chars"] = metadata["threshold_tokens"] * 4
    return config


def _bind_spill_read_root(tools, root):
    """Let an ordinary workspace read tool open this session's spill files."""
    seen = set()
    for _, handler, _ in getattr(tools, "_tools", {}).values():
        owner = getattr(handler, "__self__", None)
        allow = getattr(owner, "allow_read_root", None)
        if callable(allow) and id(owner) not in seen:
            allow(root)
            seen.add(id(owner))


def _guard_config(state):
    return {"wrapup_hint_steps": 0, "repeat_call_guard": False, "dedupe_reads": False,
            **state.metadata.get("guard_config", {})}


def _stream_config(state):
    return {"enabled": False, **state.metadata.get("stream_config", {})}


def _parallel_config(state):
    return {"readonly": False, **state.metadata.get("parallel_config", {})}


CONTEXT_DEFAULTS = {"layout": "legacy", "anchor_chars": 8000, "window_tokens": None, "events": False}


def _context_config(state):
    """Context assembly settings (docs/context.md); stored only when set, so default sessions stay unchanged."""
    return {**CONTEXT_DEFAULTS, **state.metadata.get("context_config", {})}


def _closes_interrupted(tools, record) -> bool:
    """A running ledger entry of a tool that declared how to close a cut-off call (ToolRegistry.register)."""
    try:
        return tools.closes_interrupted(json.loads(record["request_json"])["function"]["name"])
    except (KeyError, TypeError, ValueError):
        return False


_DEFERRED_HINTS = "deferred_watchdog_hints"


def _tool_batch_open(messages) -> bool:
    """True while the last assistant tool batch still has calls without a tool reply."""
    answered = set()
    for message in reversed(messages):
        role = message.get("role")
        if role == "tool":
            answered.add(message.get("tool_call_id"))
            continue
        if role == "assistant":
            return any(_as_dict(call).get("id") not in answered for call in message.get("tool_calls") or [])
        return False
    return False


def _flush_watchdog_hints(state) -> None:
    """Append hints deferred during a tool batch once every call of it has its reply."""
    pending = state.metadata.get(_DEFERRED_HINTS)
    if pending and not _tool_batch_open(state.messages):
        state.messages.extend({"role": "system", "content": text} for text in state.metadata.pop(_DEFERRED_HINTS))


def _apply_watchdog(state, checkpoint, *, raise_stop=True, **kwargs):
    from .watchdog import observe
    if kwargs.get("phase") == "before_model":
        _flush_watchdog_hints(state)
    decision = observe(state, **kwargs)
    if not decision:
        return
    checkpoint("watchdog_decision", rule=decision["rule"], step=decision["step"], action=decision["action"],
               evidence=decision["evidence"])
    if decision["action"] != "stop":
        text = decision["message"]
        pending = state.metadata.get(_DEFERRED_HINTS, [])
        if text in pending or any(message.get("role") == "system" and message.get("content") == text
                                  for message in state.messages):
            return
        if _tool_batch_open(state.messages):
            # A system message between an assistant tool call and its reply breaks tool call pairing
            # (the kernel would refuse the next request); deliver it after the batch instead.
            state.metadata[_DEFERRED_HINTS] = [*pending, text]
        else:
            state.messages.append({"role": "system", "content": text})
        return
    if not raise_stop:
        return
    state.status = RunStatus.ABORTED_BY_WATCHDOG
    state.error = decision["message"]
    raise TaskStopped()


def _new_turn(state: State, user_input: str, max_steps: int | None, max_model_calls: int | None, max_tool_calls: int | None) -> None:
    if not user_input.strip():
        raise ValueError("user input must not be blank")
    from baseagent.session.checkpoints import take_notices
    state.turn_start = len(state.messages)
    notice = take_notices(state)
    if notice:
        # Files of an undone turn are back to their originals; say so once before the next prompt.
        state.messages.append({"role": "system", "content": notice})
    state.messages.append({"role": "user", "content": user_input})
    state.turn_id = uuid4().hex
    state.step = state.model_calls = state.tool_calls = 0
    state.status = RunStatus.RUNNING
    state.final_answer = state.error = None
    state.blocked_tool_calls = []
    state.prompt_tokens = state.completion_tokens = state.total_tokens = state.unknown_usage_calls = 0
    state.turn_started_at = time.time()
    state.events = []
    state.unsafe_tool_calls = 0
    state.model_reservations = {}
    state.metadata.pop("estimated_reservations", None)
    state.metadata.pop("last_token_estimate", None)
    state.metadata.pop("request_bound_violation", None)
    state.metadata.pop("direct_usage", None)
    for key in ("observed_files", "root_instruction_digest", "workspace_drift", "duration_origin"):
        state.metadata.pop(key, None)
    state.metadata.pop("tool_approvals", None)
    state.metadata.pop("approval_request", None)
    state.metadata.pop(RESTRICTIONS, None)
    state.metadata.pop("completion_report", None)
    state.metadata.pop("edited_this_turn", None)
    state.metadata.pop("wrapup_hint_injected", None)
    state.metadata.pop("test_fix_feedback_count", None)
    state.metadata.pop("test_fix_failure", None)
    state.max_steps = 8 if max_steps is None else max_steps
    state.max_model_calls = state.max_steps if max_model_calls is None else max_model_calls
    state.max_tool_calls = 32 if max_tool_calls is None else max_tool_calls
    _set_limits(state, None, None, None)


def run_agent(
    model: Model,
    user_input: str | None = None,
    *,
    tools: ToolRegistry,
    middleware: Iterable[AgentMiddleware] = (),
    system_prompt: str = "You are a helpful agent. Use tools to verify facts before answering.",
    max_steps: int | None = None,
    max_tool_calls: int | None = None,
    max_model_calls: int | None = None,
    store: SessionStore | None = None,
    session_id: str | None = None,
    workspace_root: str | Path | None = None,
    compaction_max_chars: int | None = None,
    compaction_keep_turns: int | None = None,
    summarizer: Summarizer | None = None,
    max_context_bytes: int | None = None,
    max_tool_context_bytes: int | None = None,
    runtime_config: dict[str, Any] | None = None,
    accept_config_changes: bool = False,
    max_total_tokens: int | None = None,
    max_duration_seconds: float | None = None,
    tool_policy: ToolPolicy | None = None,
    cancellation: CancellationToken | None = None,
    completion_policy=None,
    estimate_model: bool | None = None,
    preauthorize_model: bool | None = None,
    accept_request_bound_violation: bool = False,
    subtasks=None,
    request_observer=None,
    auto_review=None,
) -> State:
    """A prompt starts a turn; no prompt resumes a persisted turn without resetting budgets.

    ``auto_review`` (agent/auto_review.py, off when None) decides calls that would otherwise stop for a
    person's approval; it never sees calls the policy chain already allowed or denied.
    """
    if store is None and subtasks is not None:
        if session_id is not None:
            raise ValueError("session_id requires a SessionStore")
        # Enter the identical orchestration path with a process-local ledger.
        # Capture arguments before any tool binding or contract transformation.
        arguments = dict(locals())
        from baseagent.session import MemorySessionStore
        with MemorySessionStore() as transient:
            arguments["store"] = transient
            state = run_agent(**arguments)
            state.metadata["execution_storage"] = {"durable": False, "resumable": False}
            state.metadata["subtask_tree"] = transient.task_tree(state.session_id, state.turn_id)["nodes"]
            return state
    root = str(Path(workspace_root).resolve()) if workspace_root is not None else None
    from .vision import settings_from
    vision = settings_from(runtime_config)   # None unless runtime_config["vision"] (--vision, docs/vision.md)
    from .spill import SpillStore, register_read_spill
    spill_store = SpillStore(store)
    spill_options = (runtime_config or {}).get("spill", {})
    guard_options = (runtime_config or {}).get("guards", {})
    stream_options = (runtime_config or {}).get("stream", {})
    parallel_options = (runtime_config or {}).get("parallel", {})
    context_options = (runtime_config or {}).get("context", {})
    watchdog_options = (runtime_config or {}).get("watchdog", {})
    compaction_options = (runtime_config or {}).get("compaction", {})
    spill_keys = ("enabled", "threshold_tokens", "single_chars", "total_chars", "max_age_turns",
                  "old_preview_chars", "preview_chars", "head_lines", "tail_lines", "host_paths",
                  "clear_high_chars", "clear_low_chars", "clear_keep_recent", "batch_fit")
    if subtasks is not None:
        tools = subtasks.bind_tools(tools)
    from baseagent.tools.edit_policy import bind_edit_policy
    # Gateway policy: outermost, transparent unless MCP tools or hook restrictions are present.
    policy = GatewayPolicy(bind_edit_policy(tool_policy or ToolPolicy(), tools), tools, root=root)
    # Preserve legacy contracts for the default permissive policy.
    config = ({key: value for key, value in runtime_config.items() if key not in {"spill", "compaction", "guards", "stream", "parallel", "watchdog"}}
              if isinstance(runtime_config, dict) else runtime_config)
    if subtasks is not None:
        config = {"runtime": config, "subtasks": subtasks.contract()}
    if policy.contract() != ToolPolicy().contract():
        config = {"runtime": config, "tool_policy": policy.contract()}
    if completion_policy is not None:
        config = {"runtime": config, "completion_policy": completion_policy.contract()}

    def prepare(existing: State | None) -> State:
        def configure(state: State) -> State:
            if state.model_reservations and ((estimate_model is not None and estimate_model != state.estimate_model) or (preauthorize_model is not None and preauthorize_model != state.preauthorize_model)):
                raise ValueError("resolve outstanding model usage before changing budget mode")
            if estimate_model is not None:
                if type(estimate_model) is not bool:
                    raise ValueError("estimate_model must be boolean")
                state.estimate_model = estimate_model
            if state.estimate_model and (preauthorize_model or (preauthorize_model is None and state.preauthorize_model)):
                raise ValueError("estimated and strict budgets cannot be combined")
            if preauthorize_model is not None:
                if type(preauthorize_model) is not bool:
                    raise ValueError("preauthorize_model must be boolean")
                state.preauthorize_model = preauthorize_model
            if max_total_tokens is not None:
                state.max_total_tokens = max_total_tokens
            if max_duration_seconds is not None:
                state.max_duration_seconds = max_duration_seconds
            if vision is not None:
                if state.preauthorize_model or state.estimate_model:
                    raise ValueError("vision cannot be combined with model preauthorization or estimation")
                state.metadata["vision_config"] = vision.contract()
            if state.max_total_tokens is not None and (type(state.max_total_tokens) is not int or state.max_total_tokens < 1):
                raise ValueError("token budget must be a positive integer")
            if (state.preauthorize_model or state.estimate_model) and state.max_total_tokens is None:
                raise ValueError("model preauthorization requires a total token budget")
            if accept_request_bound_violation and state.metadata.get("request_bound_violation"):
                state.metadata["acknowledged_request_bound_violation"] = state.metadata.pop("request_bound_violation")
            if state.max_duration_seconds is not None and (type(state.max_duration_seconds) not in (int, float) or not math.isfinite(state.max_duration_seconds) or state.max_duration_seconds <= 0):
                raise ValueError("duration budget must be a positive finite number")
            if state.turn_started_at is None:
                state.turn_started_at = time.time()
                state.metadata["duration_origin"] = "legacy_upgrade"
            if max_context_bytes is not None:
                state.max_context_bytes = max_context_bytes
            if max_tool_context_bytes is not None:
                state.max_tool_context_bytes = max_tool_context_bytes
            if compaction_max_chars is not None:
                # 0 is the explicit disable sentinel; None means pressure-triggered defaults.
                state.compaction_max_chars = compaction_max_chars
            if compaction_keep_turns is not None:
                state.compaction_keep_turns = compaction_keep_turns
            compaction_config = {
                "window_tokens": 24_000, "reserve_tokens": 2_000, "safety_tokens": 1_000,
                "tail_chars": 1_000, "min_tail_items": 2, "max_tail_items": 20,
                "min_prefix_chars": 500, "max_summary_input_chars": 60_000,
                **state.metadata.get("compaction_config", {})}
            compaction_config.update({key: value for key, value in compaction_options.items()
                                      if value is not None})
            if state.metadata.get("compaction_config") or compaction_options:
                state.metadata["compaction_config"] = compaction_config
            if (type(compaction_config["window_tokens"]) is not int
                    or type(compaction_config["reserve_tokens"]) is not int
                    or type(compaction_config["safety_tokens"]) is not int
                    or any(type(compaction_config[key]) is not int or compaction_config[key] < 0
                           for key in ("window_tokens", "reserve_tokens", "safety_tokens", "tail_chars",
                                       "min_prefix_chars", "max_summary_input_chars"))
                    or any(type(compaction_config[key]) is not int or compaction_config[key] < 1
                           for key in ("min_tail_items", "max_tail_items"))):
                raise ValueError("compaction window, reserve, margin and tail settings must be nonnegative integers")
            spill_config = _spill_config(state)
            for key in spill_keys:
                if key in spill_options and spill_options[key] is not None:
                    spill_config[key] = spill_options[key]
            if spill_options.get("single_chars") is None and spill_options.get("threshold_tokens") is not None:
                # Legacy token threshold: 0 disables only this single-result trigger.
                spill_config["single_chars"] = spill_options["threshold_tokens"] * 4
            if state.metadata.get("spill_config") or any(
                    key in spill_options and spill_options[key] is not None for key in spill_keys):
                state.metadata["spill_config"] = spill_config
            guard_config = _guard_config(state)
            for key, value in guard_options.items():
                if value is not None:
                    guard_config[key] = value
            if state.metadata.get("guard_config") or guard_options:
                state.metadata["guard_config"] = guard_config
            if type(guard_config["wrapup_hint_steps"]) is not int or guard_config["wrapup_hint_steps"] < 0 or any(type(guard_config[key]) is not bool for key in ("repeat_call_guard", "dedupe_reads")):
                raise ValueError("guard settings must be nonnegative/boolean")
            stream_config = _stream_config(state)
            if "enabled" in stream_options and stream_options["enabled"] is not None:
                stream_config["enabled"] = bool(stream_options["enabled"])
            if state.metadata.get("stream_config") or stream_options:
                state.metadata["stream_config"] = stream_config
            if type(stream_config["enabled"]) is not bool:
                raise ValueError("stream.enabled must be boolean")
            parallel_config = _parallel_config(state)
            if "readonly" in parallel_options and parallel_options["readonly"] is not None:
                parallel_config["readonly"] = bool(parallel_options["readonly"])
            if state.metadata.get("parallel_config") or parallel_options:
                state.metadata["parallel_config"] = parallel_config
            if type(parallel_config["readonly"]) is not bool:
                raise ValueError("parallel.readonly must be boolean")
            context_config = _context_config(state)
            context_config.update({key: value for key, value in context_options.items() if value is not None})
            # Only settings that differ from the defaults are stored: default sessions keep their metadata.
            changed = {key: value for key, value in context_config.items() if value != CONTEXT_DEFAULTS.get(key)}
            if changed:
                state.metadata["context_config"] = changed
            else:
                state.metadata.pop("context_config", None)
            from .assembly import LAYOUTS
            if context_config["layout"] not in LAYOUTS:
                raise ValueError(f"context.layout must be one of {', '.join(LAYOUTS)}")
            if type(context_config["anchor_chars"]) is not int or context_config["anchor_chars"] < 0:
                raise ValueError("context.anchor_chars must be a nonnegative integer")
            if context_config["window_tokens"] is not None and (type(context_config["window_tokens"]) is not int
                                                                or context_config["window_tokens"] < 1024):
                raise ValueError("context.window_tokens must be an integer >= 1024")
            if type(context_config["events"]) is not bool:
                raise ValueError("context.events must be boolean")
            if watchdog_options or state.metadata.get("watchdog_config"):
                watchdog_config = {"enabled": False, "stall_steps": 3, "stall_abort_steps": 5, "repeat_abort": 4,
                                   "max_steps": 0, "max_tokens": 0, "max_seconds": 0.0, "tool_timeout_seconds": 0.0,
                                   **state.metadata.get("watchdog_config", {})}
                watchdog_config.update({key: value for key, value in watchdog_options.items() if value is not None})
                if type(watchdog_config["enabled"]) is not bool or any(type(watchdog_config[key]) is not int or watchdog_config[key] < 0 for key in ("stall_steps", "stall_abort_steps", "repeat_abort", "max_steps", "max_tokens")) or any(type(watchdog_config[key]) not in (int, float) or watchdog_config[key] < 0 for key in ("max_seconds", "tool_timeout_seconds")):
                    raise ValueError("watchdog settings must be boolean or nonnegative")
                state.metadata["watchdog_config"] = watchdog_config
            if compaction_max_chars is not None and (type(compaction_max_chars) is not int or compaction_max_chars < 0):
                raise ValueError("compaction character budget must be a nonnegative integer (0 disables)")
            if type(state.compaction_keep_turns) is not int or state.compaction_keep_turns < 1:
                raise ValueError("compaction keep turns must be a positive integer")
            ContextPolicy(state.max_context_bytes, state.max_tool_context_bytes)
            if type(spill_config["enabled"]) is not bool:
                raise ValueError("spill.enabled must be boolean")
            if type(spill_config.get("host_paths", False)) is not bool:
                raise ValueError("spill.host_paths must be boolean")
            if type(spill_config.get("batch_fit", False)) is not bool:
                raise ValueError("spill.batch_fit must be boolean")
            if any(value is not None and (type(value) is not int or value < 0)
                   for key, value in spill_config.items() if key not in {"enabled", "host_paths", "batch_fit"}):
                raise ValueError("spill settings must be nonnegative integers")
            if spill_config["enabled"]:
                _bind_spill_read_root(tools, spill_store.root_path(state))
                if spill_config["threshold_tokens"] is not None:
                    # Legacy reader remains available when the old threshold is
                    # explicitly configured; ordinary read is the default path.
                    register_read_spill(tools, spill_store)
            state.metadata["runtime_contract"] = runtime_contract(tools, state.messages[0]["content"], config)
            return state

        if existing is None:
            if user_input is None:
                raise ValueError("new sessions require a prompt")
            state = State(messages=[{"role": "system", "content": system_prompt}], session_id=session_id, workspace_root=root)
            _new_turn(state, user_input, max_steps, max_model_calls, max_tool_calls)
            return configure(state)
        if root is not None and existing.workspace_root != root:
            raise ValueError("session belongs to a different workspace")
        if user_input is not None:
            if existing.status != RunStatus.COMPLETED:
                raise ValueError("finish or reconcile the current turn before appending a new prompt")
            _new_turn(existing, user_input, max_steps, max_model_calls, max_tool_calls)
        elif existing.status != RunStatus.COMPLETED:
            existing_spill = _spill_config(existing)
            if existing_spill["enabled"]:
                _bind_spill_read_root(tools, spill_store.root_path(existing))
                if existing_spill["threshold_tokens"] is not None:
                    register_read_spill(tools, spill_store)
            check_contract(existing.metadata.get("runtime_contract"), runtime_contract(tools, existing.messages[0]["content"], config), accept_changes=accept_config_changes)
            _set_limits(existing, max_steps, max_model_calls, max_tool_calls)
            existing.status = RunStatus.RUNNING
            existing.error = None
        return existing if user_input is None and existing.status == RunStatus.COMPLETED else configure(existing)

    if store is None:
        if session_id is not None:
            raise ValueError("session_id requires a SessionStore")
        return _run_loop(model, prepare(None), tools, middleware, None, policy, cancellation or CancellationToken(), completion_policy, subtasks=subtasks, accept_config_changes=accept_config_changes, summarizer=summarizer, spill_store=spill_store, request_observer=request_observer, auto_review=auto_review, vision=vision)
    session_id = session_id or uuid4().hex
    with store.exclusive(session_id):
        existing = store.load(session_id)
        if existing is not None:
            # A worker node closed by its parent already returned a failure
            # result to the parent ledger; it is final, not pending recovery.
            unfinished = [node for node in store.task_tree(session_id, existing.turn_id)["nodes"]
                          if node["state"]["status"] != RunStatus.COMPLETED and not node["state"]["metadata"].get("closed_by_parent")]
            if unfinished and subtasks is not None and existing.status == RunStatus.COMPLETED:
                raise ValueError("completed root has unfinished child tasks; inspect and reconcile the inconsistent execution tree")
            if unfinished and subtasks is None:
                # Until the delegation runtime is attached, ordinary root
                # recovery must not ignore an active descendant or reset it.
                existing.status = RunStatus.NEEDS_RECOVERY
                existing.error = "unfinished child tasks require task orchestration recovery before root execution"
                store.save(existing, event=event("task_recovery_blocked", task_count=len(unfinished)))
                return existing
        state = prepare(existing)
        if user_input is None and state.status == RunStatus.COMPLETED:
            return state
        store.save(state)
        supplied = cancellation
        token = CancellationToken(lambda: bool((supplied and supplied.cancelled()) or store.cancellation(state.session_id, state.turn_id)))
        return _run_loop(model, state, tools, middleware, store, policy, token, completion_policy, subtasks=subtasks, accept_config_changes=accept_config_changes, summarizer=summarizer, spill_store=spill_store, request_observer=request_observer, auto_review=auto_review, vision=vision)


def _observe(observer, hook, *args) -> None:
    """Report to a passive request observer (side chat, docs/side.md); it never affects the run."""
    method = getattr(observer, hook, None) if observer is not None else None
    if method is None:
        return
    try:
        method(*args)
    except Exception:  # noqa: BLE001 -- an observer failure must not change the task.
        pass


def _run_loop(model: Model, state: State, tools: ToolRegistry, middleware: Iterable[AgentMiddleware], store: SessionStore | None, policy: ToolPolicy, cancellation: CancellationToken, completion_policy, *, execution_scope=None, subtasks=None, accept_config_changes=False, summarizer=None, spill_store=None, request_observer=None, auto_review=None, vision=None) -> State:
    from .spill import SpillStore
    if spill_store is None:
        # Derived worker sessions (including node views) use the same
        # session-scoped rules and spill root as their parent.
        spill_store = SpillStore(store)
    if _spill_config(state)["enabled"]:
        _bind_spill_read_root(tools, spill_store.root_path(state))
    scope = execution_scope or ExecutionScope(state)
    if scope.state is not state:
        raise ValueError("execution scope must own the active state")
    if store is not None:
        expected = []
        parent = getattr(store, "parent", None)
        while parent is not None:
            expected.append(parent.state)
            parent = parent.parent
        if hasattr(store, "root_state"):
            expected.append(store.root_state)
        if len(expected) != len(scope.ancestors) or any(left is not right for left, right in zip(expected, scope.ancestors)):
            raise ValueError("persistent execution scope must match the node store's ancestor snapshots")
    supplied_cancellation = cancellation
    cancellation = CancellationToken(lambda: supplied_cancellation.cancelled() or scope.cancelled() or bool(scope.ancestors and store and store.cancellation(state.session_id, state.turn_id)))
    pipeline = MiddlewarePipeline(middleware)
    active_call_id: str | None = None
    tool_prep: dict[str, dict] = {}
    tool_lock = __import__("threading").Lock()

    def checkpoint(kind: str | None = None, **data) -> None:
        value = event(kind, **data) if kind else None
        if store:
            store.save(state, event=value)
        elif value:
            state.events.append(value)
            del state.events[:-100]

    def remaining_seconds() -> float | None:
        return scope.remaining_seconds()

    def check_budgets() -> None:
        cancellation.check()
        scope.check()

    def tool_context(call_id):
        return ToolContext(state, checkpoint, cancellation, store, remaining_seconds, call_id, scope, tools, policy, model, pipeline.layers, accept_config_changes, auto_review=auto_review)

    def review_call(request):
        """Built-in auto-review of a call the policy chain left at "ask" -> (action, note for a person).

        An allow or deny is written as this exact call's approval record, then the unchanged policy chain
        decides again from it, so the reviewer can never loosen a rule, only stand in for the person.
        """
        from .auto_review import approval_record
        verdict = auto_review.review(state, request.name, request.arguments)
        if verdict.decision in ("allow", "deny"):
            state.metadata.setdefault("tool_approvals", {})[request.call_id] = approval_record(
                state, request, policy, verdict, origin_fields(request))
        # Metadata only (agent/events.py): the reason may quote arguments, so it stays in the approval record.
        checkpoint("auto_review", call_id=request.call_id, name=request.name, decision=verdict.decision,
                   outcome=verdict.kind, **({"usage": verdict.usage} if verdict.usage else {}), **origin_fields(request))
        if verdict.decision == "ask":
            return "ask", verdict.reason
        return policy.action(state, request.call_id, request.name, request.arguments), None

    if store:
        state.blocked_tool_calls = [record["call_id"] for record in store.calls(state.session_id, state.turn_id) if record["status"] == "running" and not (subtasks and subtasks.managed(tool_context(record["call_id"]), record)) and not _closes_interrupted(tools, record)]
        if state.blocked_tool_calls:
            state.status = RunStatus.NEEDS_RECOVERY
            state.error = "tool outcome requires reconciliation: " + ", ".join(state.blocked_tool_calls)
            checkpoint("recovery_blocked", blocked_count=len(state.blocked_tool_calls))
            return state

    def prepare_images(messages, tools):
        """--vision (agent/vision.py): attach images to this request's copy, probe once, scrub and check."""
        from baseagent.tools.images import ImageStore
        from . import vision as images_module
        images = ImageStore(store)
        off = (state.metadata.get("vision") or {}).get("disabled")
        if not off and images_module._view_results(messages):
            key = vision.probe_key
            with images_module.key_lock(key):
                outcome = images_module.known_probe(state, key)
                if outcome is None:
                    outcome = run_probe(images_module)
                    images_module.record_probe(state, key, outcome)
                elif state.metadata.get("vision", {}).get("probes", {}).get(key) is None:
                    images_module.record_probe(state, key, outcome)   # learned from another session of this process
            if outcome["result"] != "passed":
                images_module.disable(state, outcome["result"], checkpoint)
            off = (state.metadata.get("vision") or {}).get("disabled")
        sent, count, _ = images_module.attach(messages, state, images, vision, enabled=not off, off_reason=off)
        sent, scrubbed = images_module.scrub(sent)
        try:
            text_bytes = images_module.check(sent, tools, state.max_context_bytes)
        except images_module.VisionRequestRejected as exc:
            checkpoint("vision_request_rejected", attempt=state.model_calls + 1)
            raise images_module.VisionRequestRejected(f"request not sent: {exc}") from None
        if count:
            checkpoint("images_attached", attempt=state.model_calls + 1, count=count,
                       estimated_tokens=count * vision.image_token_cap, text_bytes=text_bytes,
                       **({"scrubbed_texts": scrubbed} if scrubbed else {}))
        elif scrubbed:
            checkpoint("images_attached", attempt=state.model_calls + 1, count=0, estimated_tokens=0,
                       text_bytes=text_bytes, scrubbed_texts=scrubbed)
        return sent, count

    def run_probe(images_module):
        """One small generated image before a session's first real one; accounted like any model call."""
        messages = images_module.probe_messages(vision)
        text_bytes = input_bytes(images_module.text_only(messages), [])
        check_budgets()
        scope.admit_model()
        keys = scope.model_started(None)
        checkpoint("model_started", attempt=state.model_calls, input_bytes=text_bytes, reserved_tokens=None,
                   reservation_mode=None, purpose="vision_probe")
        started = time.monotonic()
        try:
            response = images_module.dispatch(model, messages, cancellation=cancellation, remaining=remaining_seconds())
        except BadRequestError:
            # A rejected request (HTTP 400) is not billed: record zero usage rather than an unknown attempt,
            # so a token budget does not stop the turn, which continues without images.
            scope.model_returned(TokenUsage(0, 0, 0), None, keys)
            checkpoint("model_failed", attempt=state.model_calls, error_type="BadRequestError",
                       duration_seconds=time.monotonic() - started, purpose="vision_probe")
            outcome = {"result": "unsupported", "prompt_tokens": None, "limit": None}
            checkpoint("vision_probe", **outcome, image_bytes=len(images_module.probe_image()))
            check_budgets()
            scope.admit_model()   # the probe used a call: the real request needs its own room
            return outcome
        except BaseException as exc:
            checkpoint("model_failed", attempt=state.model_calls, error_type=type(exc).__name__,
                       duration_seconds=time.monotonic() - started, purpose="vision_probe")
            raise
        usage = response.usage if isinstance(response, ModelResponse) else None
        scope.model_returned(usage, None, keys)
        checkpoint("model_returned", attempt=state.model_calls, usage_reported=usage is not None,
                   total_tokens=usage.total_tokens if usage else None, duration_seconds=time.monotonic() - started,
                   purpose="vision_probe")
        result, prompt_tokens, limit = images_module.judge_probe(usage, text_bytes)
        outcome = {"result": result, "prompt_tokens": prompt_tokens, "limit": limit}
        checkpoint("vision_probe", **outcome, image_bytes=len(images_module.probe_image()))
        check_budgets()
        scope.admit_model()   # the probe used a call: the real request needs its own room
        return outcome

    def reconcile_images(sent, tools, count, usage):
        from . import vision as images_module
        text_bytes = input_bytes(images_module.text_only(sent), tools)
        limit = images_module.reconcile_limit(text_bytes, count, sent, vision)
        if usage is None:
            images_module.disable(state, "reconcile_no_usage", checkpoint, limit=limit)
            raise images_module.VisionBillingError(
                f"供应商没有报告带图请求的用量，无法核对图片计费（上限 {limit}）；本会话已关闭发图")
        if usage.prompt_tokens > limit:
            images_module.disable(state, "reconcile_billed_as_text", checkpoint, prompt_tokens=usage.prompt_tokens,
                                  limit=limit)
            raise images_module.VisionBillingError(
                f"供应商把图片按文字计费：prompt_tokens {usage.prompt_tokens}，上限 {limit}；本会话已关闭发图")

    def execute_model(request: ModelRequest) -> Any:
        check_budgets()
        scope.admit_model()
        messages = request.messages
        guard_config = _guard_config(state)
        remaining_steps = max(0, state.max_steps - state.step)
        if guard_config["wrapup_hint_steps"] and remaining_steps <= guard_config["wrapup_hint_steps"] and not state.metadata.get("wrapup_hint_injected"):
            messages = deepcopy(messages)
            messages.insert(1, {"role": "system", "content": f"{remaining_steps} logical steps remain. Stop exploring; finish required edits and checks, then give the final answer. Do not repeat an answer that was already rejected; address the listed unmet requirements instead."})
            state.metadata["wrapup_hint_injected"] = True
            checkpoint("wrapup_hint_injected", remaining_steps=remaining_steps)
        if completion_policy is not None:
            messages = deepcopy(messages)
            messages.insert(1, {"role": "system", "content": json.dumps(completion_policy.instructions(), ensure_ascii=False)})
        context_config = _context_config(state)
        limit_bytes = state.max_context_bytes
        if vision is not None:
            # Room for the image labels: the text part must still fit the budget after attaching.
            from .vision import LABEL_RESERVE_BYTES
            limit_bytes -= min(vision.max_images * LABEL_RESERVE_BYTES, max(0, state.max_context_bytes - 256))
        policy = ContextPolicy(limit_bytes, state.max_tool_context_bytes)
        preserve = compaction_settings(state)["enabled"]
        layered = None
        if context_config["layout"] == "layered":
            from .assembly import assemble
            view, layered = assemble(state, messages, request.tools, policy, preserve_turns=preserve,
                                     anchor_chars=context_config["anchor_chars"])
        else:
            view = policy.build(messages, request.tools, preserve_turns=preserve)
        from .assembly import manifest, summary_of
        described = manifest(view.messages, request.tools, layout=context_config["layout"],
                             limit_bytes=state.max_context_bytes, session_id=state.session_id)
        if context_config["window_tokens"]:
            described["window_tokens"] = context_config["window_tokens"]
        state.metadata["context"] = {"input_bytes": view.input_bytes, "removed_messages": view.removed_messages,
                                     "clipped_tool_results": view.clipped_tool_results,
                                     "omitted_tool_results": view.omitted_tool_results,
                                     "manifest": summary_of(described)}
        if layered is not None or context_config["events"]:
            checkpoint("context_manifest", attempt=state.model_calls, layout=described["layout"],
                       bytes=described["bytes"], tokens=described["tokens"],
                       layers={name: layer["tokens"] for name, layer in described["layers"].items()},
                       prefix_reuse=described["prefix_reuse"], first_volatile=described["first_volatile"],
                       **(layered or {}))
        sent = view.messages
        attached = 0
        if vision is not None:
            sent, attached = prepare_images(view.messages, request.tools)
        check_budgets()
        reservation = None
        if scope.preauthorize_model or scope.estimate_model:
            try:
                if not hasattr(model, "complete_reserved") or (scope.preauthorize_model and not hasattr(model, "reserve_request")):
                    raise ReservationUnavailable("model adapter does not support trusted request bounds")
                if scope.estimate_model:
                    if not hasattr(model, "estimate_request"):
                        raise ReservationUnavailable("model adapter has no request estimator")
                    reservation = model.estimate_request(deepcopy(sent), deepcopy(request.tools))
                    if not isinstance(reservation, TokenEstimate):
                        raise ReservationUnavailable("estimation requires an explicitly estimated reservation")
                else:
                    reservation = model.reserve_request(deepcopy(sent), deepcopy(request.tools))
                    if isinstance(reservation, TokenEstimate):
                        raise ReservationUnavailable("an estimate cannot satisfy strict preauthorization")
                if not isinstance(reservation, TokenReservation):
                    raise ReservationUnavailable("adapter returned an invalid reservation")
                reservation.validate(sent, request.tools)
            except ReservationUnavailable as exc:
                state.error = str(exc)
                raise BudgetExceeded(RunStatus.RESERVATION_UNAVAILABLE) from exc
            scope.admit_model(reservation)
        # A provider counter is caller code and may take time or observe a
        # cancellation. Recheck before recording a dispatched/unknown attempt.
        check_budgets()
        reservation_keys = scope.model_started(reservation)
        checkpoint("model_started", attempt=state.model_calls, input_bytes=view.input_bytes,
                   reserved_tokens=reservation.total_tokens if reservation else None,
                   reservation_mode="estimated" if isinstance(reservation, TokenEstimate) else "strict" if reservation else None)
        # After the checkpoint: the saved state already covers everything this request was built from.
        _observe(request_observer, "sent", state, sent, request.tools)
        started = time.monotonic()
        try:
            remaining = remaining_seconds()
            if remaining is not None and remaining <= 0:
                raise BudgetExceeded(RunStatus.DEADLINE_EXCEEDED)
            stream_enabled = _stream_config(state)["enabled"]
            can_stream = stream_enabled and not reservation and (
                hasattr(model, "complete_stream_with_control") or hasattr(model, "complete_stream")
                or hasattr(model, "complete_stream_with_timeout")
            )
            if reservation:
                response = model.complete_reserved(sent, deepcopy(request.tools), reservation=reservation, cancellation=cancellation, timeout=remaining)
            elif can_stream:
                import sys

                from baseagent.llm.streaming import StreamDelta
                if hasattr(model, "complete_stream_with_control"):
                    generator = model.complete_stream_with_control(
                        sent, deepcopy(request.tools), cancellation=cancellation, timeout=remaining)
                elif hasattr(model, "complete_stream_with_timeout") and remaining is not None:
                    generator = model.complete_stream_with_timeout(
                        sent, deepcopy(request.tools), timeout=max(0.001, remaining))
                else:
                    generator = model.complete_stream(sent, deepcopy(request.tools))
                printed = False
                try:
                    while True:
                        check_budgets()
                        delta = next(generator)
                        payload = delta.to_dict() if isinstance(delta, StreamDelta) else dict(delta)
                        delta_kind = payload.pop("kind", None)
                        checkpoint("model_delta", attempt=state.model_calls, delta_kind=delta_kind, **payload)
                        if delta_kind == "content" and payload.get("delta"):
                            print(payload["delta"], end="", file=sys.stderr, flush=True)
                            printed = True
                except StopIteration as finished:
                    response = finished.value
                    if printed:
                        print(file=sys.stderr)
            elif hasattr(model, "complete_with_control"):
                response = model.complete_with_control(sent, deepcopy(request.tools), cancellation=cancellation, timeout=remaining)
            elif remaining is not None and hasattr(model, "complete_with_timeout"):
                response = model.complete_with_timeout(sent, deepcopy(request.tools), timeout=max(0.001, remaining))
            else:
                response = model.complete(sent, deepcopy(request.tools))
        except BaseException as exc:
            checkpoint("model_failed", attempt=state.model_calls, error_type=type(exc).__name__, duration_seconds=time.monotonic() - started)
            _observe(request_observer, "failed", state)
            raise
        _observe(request_observer, "returned", state)
        usage = response.usage if isinstance(response, ModelResponse) else None
        scope.model_returned(usage, reservation, reservation_keys)
        checkpoint("model_returned", attempt=state.model_calls, usage_reported=usage is not None,
                   total_tokens=usage.total_tokens if usage else None, duration_seconds=time.monotonic() - started)
        if attached:
            reconcile_images(sent, request.tools, attached, usage)
        return response.message if isinstance(response, ModelResponse) else response

    model_handler = pipeline.wrap_model(execute_model)

    def execute_tool(request: ToolCallRequest) -> ToolResult:
        check_budgets()
        if request.call_id != active_call_id and request.call_id not in tool_prep:
            raise ValueError("middleware cannot change the tool call ID")
        # Recheck actual dispatch after wrappers; redirected arguments never
        # inherit authorization for another request.
        if policy.action(state, request.call_id, request.name, request.arguments) != "allow":
            return ToolResult.failure(ErrorCode.PERMISSION_DENIED, "actual tool request is not authorized by tool policy")
        with tool_lock:
            scope.admit_tool()
            scope.tool_started(retry_safe=tools.retry_safe(request.name))
            if store:
                store.record_attempt(state, request.call_id, {"name": request.name, "arguments": request.arguments})
            else:
                checkpoint("tool_attempt", call_id=request.call_id, name=request.name, tool_calls=state.tool_calls)
        started = time.monotonic()
        try:
            def reject_constant(value: str):
                raise ValueError("non-finite numbers are not valid JSON")

            def unique_object(pairs):
                result = {}
                for key, value in pairs:
                    if key in result:
                        raise ValueError("duplicate object key")
                    result[key] = value
                return result

            arguments = json.loads(request.arguments or "{}", parse_constant=reject_constant, object_pairs_hook=unique_object)
            if not isinstance(arguments, dict):
                raise ValueError("tool arguments must be a JSON object")  # noqa: TRY004 -- ToolResult validation contract
            json.dumps(arguments, allow_nan=False)
        except (json.JSONDecodeError, ValueError, TypeError, RecursionError):
            result = ToolResult.failure(ErrorCode.INVALID_ARGUMENTS, "tool arguments must be a valid JSON object")
        else:
            result = tools.execute(request.name, arguments, context=tool_context(request.call_id))
        with tool_lock:
            if store:
                store.record_terminal_result(state, request.call_id, result, duration_seconds=time.monotonic() - started)
            else:
                checkpoint("tool_returned", call_id=request.call_id, ok=result.ok, error_code=result.error.code if result.error else None, duration_seconds=time.monotonic() - started)
        return result

    tool_handler = pipeline.wrap_tool(execute_tool)

    class _HarnessHooks(LoopHooks):
        """Keep existing harness boundaries around the kernel's shared loop."""

        def check_start(self):
            cancellation.check()

        def check(self):
            check_budgets()

        def started(self):
            checkpoint("run_started", model_calls=state.model_calls, tool_calls=state.tool_calls)
            return AgentEvent("run_started", data={"model_calls": state.model_calls, "tool_calls": state.tool_calls})

        def before_agent(self, current):
            pipeline.before_agent(current)

        def before_model(self, current):
            _apply_watchdog(state, checkpoint, phase="before_model")
            pipeline.before_model(current)
            layered = _context_config(state)["layout"] == "layered"
            chosen = summarizer if summarizer is not None else StructuredSummarizer(indexed=layered)
            if layered and _spill_config(state)["enabled"]:
                # One budget and one degradation ladder (agent/budget.py) instead of the separate spill budgets.
                from .budget import ContextBudgeter
                ContextBudgeter(spill_store).apply(
                    state, _spill_config(state), chosen, checkpoint,
                    lambda force: compact_history(state, chosen, checkpoint, force=force))
                return
            spill_store.apply(state, _spill_config(state), checkpoint)
            compact_history(state, chosen, checkpoint)

        def model_started(self):
            # Actual dispatch events are still recorded inside execute_model.
            return AgentEvent("model_started", data={"attempt": state.model_calls + 1})

        def model_returned(self, duration_seconds):
            return AgentEvent("model_returned", data={"attempt": state.model_calls})

        def model_failed(self, exc, duration_seconds):
            if isinstance(exc, (Exception, Cancelled, KeyboardInterrupt)):
                return AgentEvent("model_failed", data={"attempt": state.model_calls, "error_type": type(exc).__name__})

        def messages(self):
            return project_history(state)

        def model_result(self, request):
            try:
                return model_handler(replace(request, remaining_seconds=remaining_seconds))
            except ModelTimeoutError:
                # Preserve task deadline/budget statuses without another dispatch.
                check_budgets()
                raise

        def prepare_tool(self, request):
            nonlocal active_call_id
            active_call_id = request.call_id
            record = store.call(state, request.call_id) if store else None
            if record and record["status"] == "completed":
                tool_prep[request.call_id] = {"call_id": request.call_id, "record": record, "action": None}
                return ToolResult.from_dict(json.loads(record["result_json"]))
            if record and subtasks and subtasks.managed(tool_context(request.call_id), record):
                tool_prep[request.call_id] = {"call_id": request.call_id, "record": record, "action": None}
                return tools.normalize_result(subtasks.resume(tool_context(request.call_id), record))
            if record and record["status"] == "running" and _closes_interrupted(tools, record):
                # The call was cut off (Ctrl+C, process exit) before its result was committed. It is closed
                # with the result it had already returned, or with current facts; the tool does not run again.
                tool_prep[request.call_id] = {"call_id": request.call_id, "record": record, "action": None}
                if record.get("terminal_result_json"):
                    return ToolResult.from_dict(json.loads(record["terminal_result_json"]))
                try:
                    parsed = json.loads(request.arguments or "{}")
                except (ValueError, TypeError, RecursionError):
                    parsed = {}
                return tools.close_interrupted(request.name, parsed if isinstance(parsed, dict) else {},
                                               context=tool_context(request.call_id))
            scope.admit_tool()
            cancellation.check()
            pipeline.before_tool(request)
            cancellation.check()
            action = policy.action(state, request.call_id, request.name, request.arguments)
            review_note = None
            if action == "ask" and auto_review is not None:
                action, review_note = review_call(request)
            if action == "ask":
                state.metadata["approval_request"] = {"call_id": request.call_id, "turn_id": state.turn_id,
                    "name": request.name, "request_digest": request_digest(request.name, request.arguments),
                    "policy": policy.fingerprint, **origin_fields(request)}
                state.status = RunStatus.AWAITING_APPROVAL
                state.error = "tool requires an explicit approval or denial: " + request.call_id
                if review_note:
                    # Why auto-review handed this call to a person; chat approval views show it (chat/session.py).
                    state.metadata["approval_request"]["auto_review"] = review_note
                    state.error = review_note + "; " + state.error
                checkpoint("approval_requested", call_id=request.call_id, name=request.name, **origin_fields(request))
                raise TaskStopped()
            state.metadata.pop("approval_request", None)
            try:
                parsed = json.loads(request.arguments or "{}")
            except (ValueError, TypeError, RecursionError):
                parsed = {}
            _apply_watchdog(state, checkpoint, phase="before_tool", name=request.name,
                            arguments=parsed if isinstance(parsed, dict) else {}, call_id=request.call_id)
            if store:
                store.start_call(state, request.call_id)
            else:
                checkpoint("tool_started", call_id=request.call_id)
            checkpoint("tool_call_started", call_id=request.call_id, **origin_fields(request))
            tool_prep[request.call_id] = {"call_id": request.call_id, "record": record, "action": action}
            self.record = record
            self.action = action
            return None

        def tool_started(self, request):
            return AgentEvent("tool_started", data={"call_id": request.call_id})

        def tool_result(self, request):
            try:
                prep = tool_prep.get(request.call_id) or {}
                action = prep.get("action", getattr(self, "action", None))
                if action == "deny":
                    denial = getattr(policy, "denial_message", None)
                    from .auto_review import denial_text
                    reviewed = denial_text(state, request)   # the reviewer's reason goes back to the agent
                    result = ToolResult.failure(ErrorCode.PERMISSION_DENIED, reviewed or (
                        denial(request.name, request.arguments) if denial else "tool request denied by policy"))
                else:
                    try:
                        args = json.loads(request.arguments or "{}")
                    except (json.JSONDecodeError, ValueError, TypeError, RecursionError):
                        args = None
                    if not isinstance(args, dict):
                        result = tool_handler(replace(request, remaining_seconds=remaining_seconds))
                        args = None
                    guard_config = _guard_config(state)
                    repeat = repeat_result(state, request, args, checkpoint) if args is not None and guard_config["repeat_call_guard"] else None
                    if isinstance(repeat, ToolResult):
                        result = repeat
                    elif args is not None and request.name == "read_file" and guard_config["dedupe_reads"] and isinstance(args.get("path"), str):
                        previous = prior_reads(state, args)
                        workspace_handler = tools._tools.get("read_file", (None, None, None))[1]
                        workspace = getattr(workspace_handler, "__self__", None)
                        prior = next(((call_id, digest, index) for call_id, digest, index in reversed(previous)
                                      if not successful_write_since(state, args["path"], index)), None)
                        current = workspace.file_hash(args["path"]) if prior and workspace is not None else None
                        if prior and current == prior[1]:
                            checkpoint("read_deduplicated", path=args["path"], call_id=request.call_id, previous_call_id=prior[0])
                            result = ToolResult(data={"path": args["path"], "sha256": prior[1], "unchanged": True,
                                                      "note": f"unchanged since earlier read (call_id {prior[0]}); refer to that result"})
                        else:
                            result = tool_handler(replace(request, remaining_seconds=remaining_seconds))
                    elif args is not None:
                        result = tool_handler(replace(request, remaining_seconds=remaining_seconds))
                    if repeat == "warn":
                        data = result.data if isinstance(result.data, dict) else {"result": result.data}
                        result = ToolResult(data={**data, "guard_warning": "identical call repeated; result may be unchanged; change approach"})
                return result
            except ModelTimeoutError:
                check_budgets()
                raise

        def commit_tool(self, request, result):
            prep = tool_prep.get(request.call_id) or {}
            record = prep.get("record", getattr(self, "record", None))
            if store:
                if record and record["status"] == "completed":
                    checkpoint()
                else:
                    store.complete_call(state, request.call_id, result)
            else:
                checkpoint("tool_completed", call_id=request.call_id, ok=result.ok, error_code=result.error.code if result.error else None)
            checkpoint("tool_call_finished", call_id=request.call_id, ok=result.ok,
                       error_code=result.error.code if result.error else None, **origin_fields(request))
            try:
                parsed = json.loads(request.arguments or "{}")
            except (ValueError, TypeError, RecursionError):
                parsed = {}
            _apply_watchdog(state, checkpoint, phase="after_tool", name=request.name,
                            arguments=parsed if isinstance(parsed, dict) else {}, call_id=request.call_id, ok=result.ok,
                            raise_stop=False)
            tool_prep.pop(request.call_id, None)
            if not (record and record["status"] == "completed"):
                # Closing node hooks, once per committed call; a result replayed from the ledger was
                # already reported. Local and MCP tools end here alike.
                pipeline.finish_tool(request, result)

        def tool_returned(self, request, result, duration_seconds):
            return AgentEvent("tool_returned", data={"call_id": request.call_id, "ok": result.ok,
                                                   "error_code": result.error.code if result.error else None})

        def tool_completed(self, request, result):
            return AgentEvent("tool_completed", data={"call_id": request.call_id, "ok": result.ok,
                                                    "error_code": result.error.code if result.error else None})

        def accept_completion(self):
            if completion_policy is not None:
                check_budgets()
                accept_test_fix = getattr(completion_policy, "accept_test_fix", None)
                if accept_test_fix is not None and not accept_test_fix(tool_context(None)):
                    return False
                check_budgets()
                report = completion_policy.evaluate(state)
                state.metadata["completion_report"] = report
                checkpoint("completion_checked", passed=report["passed"], issue_count=len(report["issues"]))
                if not report["passed"]:
                    state.messages.append({"role": "system", "content": "Harness completion requirements are unmet. Continue the current task within remaining budgets. " + json.dumps(report["issues"], ensure_ascii=False)})
                    checkpoint("completion_rejected", issue_count=len(report["issues"]))
                    return False
            return True

        def commit_assistant(self, calls):
            if store:
                store.save(state, calls, event=event("assistant_checkpoint", step=state.step, tool_count=len(calls)))

        def after_model(self, current, message):
            pipeline.after_model(current, message)

        def step_completed(self, calls):
            return AgentEvent("assistant_checkpoint", data={"step": state.step, "tool_count": len(calls)})

        def handle_exception(self, exc):
            if isinstance(exc, TaskPaused):
                state.status = exc.status
                state.error = f"subtask {exc.task_id} paused; inspect its node and reconcile or approve before resuming"
            elif isinstance(exc, Cancelled):
                state.status = RunStatus.CANCELLED
                state.error = "execution cancelled; inspect completed and uncertain calls before resuming"
            elif isinstance(exc, BudgetExceeded):
                state.status = exc.status
                state.error = {RunStatus.USAGE_UNAVAILABLE: "model usage is unknown; verify provider records and reconcile usage before continuing with a token budget",
                               RunStatus.TOOL_LOOP_DETECTED: "three consecutive tool rounds returned identical requests and outcomes; change the approach before resuming",
                               RunStatus.REQUEST_BOUND_VIOLATED: "adapter request bound violated; verify usage and repair the counter before explicitly acknowledging this violation",
                               RunStatus.RESERVATION_UNAVAILABLE: state.error or "trusted model reservation unavailable",
                               RunStatus.MAX_TOKENS_EXCEEDED: "reported token budget exhausted; increase the absolute turn limit to continue",
                               RunStatus.DEADLINE_EXCEEDED: "turn deadline exceeded; increase the duration from the original turn start to continue"}.get(exc.status)
            elif isinstance(exc, ContextLimitExceeded):
                state.status = RunStatus.CONTEXT_LIMIT_EXCEEDED
                state.error = str(exc)
            elif isinstance(exc, WorkspaceChanged):
                state.status = RunStatus.WORKSPACE_CHANGED
                state.error = str(exc)
            elif isinstance(exc, KeyboardInterrupt):
                state.status = RunStatus.INTERRUPTED
                state.error = "execution interrupted; resume the session to inspect its checkpoint"
            elif isinstance(exc, Exception):
                state.status = RunStatus.FAILED
                state.error = f"{type(exc).__name__}: {exc}"
            else:
                return False
            return True

        def cleanup(self):
            try:
                pipeline.after_agent(state)
            except Cancelled:
                state.status = RunStatus.CANCELLED
                state.error = "execution cancelled during cleanup; inspect the saved session"
            except KeyboardInterrupt:
                state.status = RunStatus.INTERRUPTED
                state.error = "execution interrupted during cleanup; resume the saved session"
            except Exception as exc:  # noqa: BLE001 -- Persist cleanup failures as run status.
                state.status = RunStatus.FAILED
                state.error = f"{type(exc).__name__}: {exc}"

        def tool_call_started(self, request):
            return AgentEvent("tool_call_started", data={"call_id": request.call_id})

        def tool_call_finished(self, request, result):
            return AgentEvent("tool_call_finished", data={"call_id": request.call_id, "ok": result.ok,
                                                         "error_code": result.error.code if result.error else None})

        def parallel_readonly_enabled(self):
            return _parallel_config(state)["readonly"]

        def tool_calls_superseded(self, call_ids):
            # Persist the kernel's synthetic replies together with a metadata event.
            checkpoint("tool_calls_superseded", call_ids=list(call_ids))
            return AgentEvent("tool_calls_superseded", data={"call_ids": list(call_ids)})

        def turn_finished(self):
            checkpoint("turn_finished", status=state.status, model_calls=state.model_calls, tool_calls=state.tool_calls,
                       total_tokens=state.total_tokens)
            return AgentEvent("turn_finished", data={"status": state.status, "model_calls": state.model_calls,
                                                    "tool_calls": state.tool_calls, "total_tokens": state.total_tokens})

        def stopped(self):
            checkpoint("run_stopped", status=state.status, model_calls=state.model_calls, tool_calls=state.tool_calls,
                       total_tokens=state.total_tokens, unknown_usage_calls=state.unknown_usage_calls)
            return AgentEvent("run_stopped", data={"status": state.status, "model_calls": state.model_calls,
                                                  "tool_calls": state.tool_calls, "total_tokens": state.total_tokens,
                                                  "unknown_usage_calls": state.unknown_usage_calls})

    for _ in iter_agent(model, state, tools=tools, hooks=(_HarnessHooks(),), cancellation=cancellation):
        pass
    return state

"""Frontend-independent chat session: turns, worker pushes, approvals and chat commands.

``ChatSession`` owns the chat rules that used to live in ``cli_chat.run_chat``.
A frontend calls its commands and shows its events; it adds no rules of its
own. The same object drives the CLI (synchronously, with ``printer`` set so the
exact CLI lines are printed), the Textual TUI and the Web server (both
asynchronously: ``send`` runs the turn in a background thread).

Every external input goes through one ``Inbox`` (``baseagent.agent.inbox``, docs/inbox.md): a line
sent while a turn runs is *steered* into that turn (delivered before its next model call, at a safe
boundary) or, with ``/queue``, *queued* as the next turn; worker results wait there too. Lines left
over when a turn finishes start the next turn automatically, so typed text is never dropped.

The agent loop is not changed: a turn is still ``run_turn(text)`` from the CLI
composition in ``main.py``, approvals still go through ``SessionStore`` /
``WorkerManager.decide`` with the exact call id and request digest, and worker
limits, the single writer, the shared budget and persistence stay in
``WorkerManager``.
"""

from __future__ import annotations

import ctypes
import re
import sqlite3
import threading
import time
from uuid import uuid4

from baseagent.agent.inbox import METADATA_KEY as INBOX_KEY
from baseagent.agent.inbox import QUEUE, STEER, USER, Inbox, is_inbox_message, user_parts
from baseagent.agent.interim import InterimAnswers, answer_key, has_text
from baseagent.agent.router import AGENT_MODE, MAIN_AGENT_MODE, SINGLE_AGENT_MODE
from baseagent.agent.state import RunStatus
from baseagent.agent.workers import ACTIVE, AWAITING, INBOX_HEADER, PUSH_HEADER, USER_HEADER, preview
from baseagent.agent.workers import worker_label as duplex_worker_label
from baseagent.session import SessionBusy
from baseagent.session.checkpoints import CheckpointError, parse_target
from baseagent.session.checkpoints import describe as describe_checkpoints
from baseagent.session.checkpoints import summary as checkpoint_summary

from baseagent.timestamps import iso_utc
from baseagent.tools.jobs import RUNNING, TERMINAL
from baseagent.tools.result import ErrorCode, ToolFailure

from .events import SIDE_KINDS, EventBuffer
from .text import (agent_name, arguments_preview, busy_text, call_request_json, job_lines, job_status_word, jobs_lines,
                   mode_label, node_arguments_preview, patch_approval_text, pending_worker, status_lines,
                   stop_explanation, worker_explanation, worker_nodes)

ERRORS = (ValueError, SessionBusy, OSError, sqlite3.Error)
EXIT_COMMANDS = frozenset({"/exit", "/quit"})
CHECKPOINT_COMMANDS = frozenset({"/checkpoints", "/undo", "/rewind"})
CONTINUE_COMMAND = "/continue"
CONTEXT_COMMAND = "/context"
QUEUE_COMMAND = "/queue"
STEERED = "已加入本轮：Agent 下一次调用模型前会看到这条消息（这一轮若已在回复，就作为下一轮发送）。"
QUEUED = "已排队：这一轮结束后作为新的一轮发送（按输入顺序）。"
DELIVERED = "（你的补充消息已送达 Agent：它在这一步就会看到。）"
CANCELLING = ("正在取消 Agent 这一轮：这次回复不会作为正式回复，其中的工具调用也不会执行；"
              "已经显示的文字会作为「已中断、未完成」的记录留在会话里。")
INTERRUPTED_RECORD_HEADER = "（这一轮里一段已中断、未完成的回复：不是正式回复，没有执行其中的工具调用）"
# Defaults of /continue: the interactive per-turn step limit and the per-turn tool-call limit.
CONTINUE_STEPS = 16
CONTINUE_TOOL_CALLS = 32
MAX_CONTINUE = 1000
ANY = object()
STATUS_INTERVAL = 1.0
HISTORY_LIMIT = 200
# Side chat (docs/side.md): "/side <question>" opens one (or asks the open one); the others act on it only.
SIDE_COMMANDS = frozenset({"/side", "/side-stop", "/side-retry", "/side-end"})
SIDE_USAGE = ("侧聊：/side <问题> 打开或继续追问（看创建时的主会话上下文，不执行工具，答案不回到主任务）；"
              "/side-stop 停止正在回答的侧聊问题；/side-retry 重新发送已停止或失败的上一问（按新请求计费）；"
              "/side-end 结束侧聊。")
# Background job commands (docs/background_jobs.md "聊天命令"): the user's own view and stop of the workspace's
# jobs. Handled here, never sent to the model, in single-agent and main-agent chat alike.
JOB_COMMANDS = frozenset({"/jobs", "/kill"})
JOB_ID = re.compile(r"j[0-9a-f]{8}")
JOB_HELP = "后台任务：/jobs 列出本工作区的后台任务；/kill <任务id> 停止其中一个（写完整 id，如 j1a2b3c4d；不支持 /kill all）。"
JOBS_OFF = ("后台任务没有开启，/jobs、/kill 不可用：启动时加 --background-jobs（让 Agent 启动任务还需要 --allow-command），"
            "或在配置文件里设 run.background_jobs。这一行没有发给 Agent。")
KILL_USAGE = "Usage: /kill <任务id>  （完整 id，如 j1a2b3c4d；/jobs 查看现有任务）"
# A subagent result that arrives after the agent stopped continues the agent's turn (docs/inbox.md). This many
# continuations in a row without a user message, then results wait for the user's next message instead.
AUTO_CONTINUE_LIMIT = 8
CONTINUING = "（{ids} 的结果已送达：Agent 接着处理。）"
CONTINUE_STOPPED = ("已连续 {count} 次自动接着处理 subagent 结果，先停在这里；之后到达的结果会随你的下一条消息"
                    "送给 Agent。")


def is_side_command(text):
    return (text or "").strip().partition(" ")[0] in SIDE_COMMANDS


def is_job_command(text):
    return (text or "").strip().partition(" ")[0] in JOB_COMMANDS


class ApprovalMismatch(ValueError):
    """The call id / digest does not name a currently pending approval."""


def exit_question(running, mode=None):
    noun = "Worker" if mode == MAIN_AGENT_MODE else "subagent"
    return f"还有 {len(running)} 个 {noun} 在运行（{', '.join(record.id for record in running)}）。"


class ChatSession:
    """One chat session for one frontend process.

    ``run_turn(text)`` starts a turn (``None`` continues the current one) and
    returns the state. ``workers`` is the ``WorkerManager`` of a chat with
    subagents (None for single-agent chat). ``mode`` is the session's chat mode
    (agent, main-agent or single-agent); without it, it follows from
    ``workers`` and the legacy ``main_agent`` flag. ``printer(stream, text)``
    receives the lines the CLI prints ("out"/"err"); every such line is also an
    event.
    """

    def __init__(self, *, run_turn, store, workspace, session_id=None, workers=None, main_agent=False, mode=None,
                 events=None, printer=None, status_events=True, continue_steps=CONTINUE_STEPS,
                 continue_tool_calls=CONTINUE_TOOL_CALLS, inbox=None, interim=None, side_factory=None, jobs=None,
                 live=None, stream_note=None):
        self.run_turn = run_turn
        # Replies shown while they arrive (chat/live.py): None when this chat shows replies whole.
        self.live = live
        # Said once at start: why replies arrive whole (provider, --no-stream, reserved requests).
        self.stream_note = stream_note
        # The frontend prints streamed drafts itself (the CLI): a committed reply it already printed is not
        # printed again. TUI/Web render drafts from events and leave this False.
        self.prints_drafts = False
        if live is not None:
            live.notices.append(lambda text: self._say("err", text))
        # /continue: how much more the current turn gets by default (the chat's per-turn allowance).
        self.continue_steps, self.continue_tool_calls = continue_steps, continue_tool_calls
        self.store, self.workspace, self.workers = store, workspace, workers
        if mode is None:
            if workers is not None:
                mode = AGENT_MODE if getattr(workers, "parent_tools", False) else MAIN_AGENT_MODE
            else:
                mode = MAIN_AGENT_MODE if main_agent else SINGLE_AGENT_MODE
        # The same mode in every frontend (CLI, TUI, Web): status() and snapshot() report it.
        self.mode = mode
        # Legacy main agent: it only talks and dispatches (never works itself).
        self.main_agent = mode == MAIN_AGENT_MODE
        self.requested_session_id = session_id
        self.session_id = session_id
        self.events = events if events is not None else EventBuffer()
        self.printer = printer
        self.state = None
        self.closed = False
        self.started = False
        self.opened = False
        self._turn = threading.Lock()
        self._busy = False
        # Claiming the session for a background turn and deciding to stop chaining turns happen under this
        # lock, so a line sent at that moment is either steered into the running chain or starts a new turn.
        self._gate = threading.Lock()
        self._thread = None
        # The main agent's inbox (shared with WorkerManager and InboxMiddleware by main.py).
        if inbox is None:
            inbox = workers.inbox if workers is not None and getattr(workers, "inbox", None) is not None else Inbox()
        self.inbox = inbox
        if workers is not None:
            workers.inbox = inbox
        inbox.listeners.append(self._on_inbox)
        # Replies inside a turn (before a job_wait) and whether this session's frontend has shown them.
        self.interim = interim if interim is not None else InterimAnswers()
        self.interim.publish = self._publish_interim
        self.jobs = jobs if jobs is not None else getattr(workspace, "jobs", None)
        if self.jobs is not None:
            self.jobs.wait_observers.append(lambda: self.publish_status(force=True))
        self._status_at = 0.0
        # Compute and publish each status under one lock: a snapshot taken earlier is never published later.
        self._status_lock = threading.Lock()
        # Live status events feed the TUI/Web panels; the line-based CLI prints /status on demand instead.
        self.status_events = status_events
        if workers is not None:
            workers.observer = self._on_worker
        # Side chat: its own event buffer and cursor (never the main-line buffer); one open at a time.
        self.side_factory = side_factory
        self.side = None
        self.request_tap = None
        self.side_events = EventBuffer(kinds=SIDE_KINDS)
        self._side_lock = threading.Lock()
        self.process_id = uuid4().hex
        # Subagent results continue the agent's turn (continue_with_results). Frontends that run turns in the
        # background (threaded CLI, TUI, Web) start a continuation as soon as a result arrives while the agent
        # is idle; the sequential CLI sets this False and calls wake_pending() between lines instead.
        self.wake_on_results = True
        # How a continuation started from a worker thread answers the agent's approvals (the threaded CLI sets
        # its own; GUIs leave them pending).
        self.wake_ask = None
        self._auto_continues = 0
        self._continue_stopped = False

    # ----- output -----------------------------------------------------------------------
    def _say(self, stream, text, kind="notice", *, printed=False, **data):
        """One line the CLI prints; GUIs get it as an event. Blank lines are terminal layout only.

        ``printed``: the frontend already printed this text while it arrived (a streamed reply).
        """
        if text:
            if kind == "notice":
                self.events.publish("notice", stream=stream, text=text)
            elif kind == "error":
                self.events.publish("error", message=text)
            else:
                self.events.publish(kind, text=text, **data)
        if self.printer is not None and not printed:
            self.printer(stream, text)

    def _fail(self, text):
        self._say("err", text, kind="error")

    def _claim_draft(self, text, outcome):
        """The streamed draft that is exactly this committed reply, or None (no streaming / no match)."""
        if self.live is None:
            return None
        from .live import REPLY, TOOL_CALLS
        return self.live.claim(text, REPLY if outcome == "reply" else TOOL_CALLS)

    def _publish_interim(self, answer):
        """Show a mid-turn reply. A printed line is on screen; a GUI confirms with ``mark_shown``.

        Streamed, the text arrived as a draft first; this event still is the one a GUI confirms, so
        drafts alone never count as shown. The CLI printed the whole draft before the model call
        returned (and flushed it), so it is on screen without printing it again.
        """
        attempt = self._claim_draft(answer.text, "tool_calls")
        extra = {"attempt": attempt} if attempt is not None else {}
        item = self.events.publish("assistant_message", text=answer.text, status="running", interim=True,
                                   key=answer.key, **extra)
        if self.printer is not None:
            if not (attempt is not None and self.prints_drafts):
                self.printer("out", answer.text)
            return item.id, True
        return item.id, False

    def mark_shown(self, event_ids):
        """A GUI has these mid-turn replies on screen. Ids of other events change nothing; repeating is harmless."""
        self.interim.mark_shown(event_ids)

    # ----- lifecycle --------------------------------------------------------------------
    def start(self):
        """Load an existing session and its worker registry (parked approvals are queued again)."""
        state = None
        if self.session_id:
            try:
                state = self.store.load(self.session_id)
            except (OSError, sqlite3.Error):
                state = None
        self.state = state
        self.started = True
        if state is not None:
            # Undelivered lines and results from an earlier process go out with the next turn / model call.
            restored = self.inbox.restore(state.metadata.get(INBOX_KEY))
            if restored:
                self._say("err", f"有 {len(restored)} 条未送达的消息（上次退出时还在收件箱里），会随下一轮发送。")
            self._report_stale_side()
            if self.printer is not None:
                # The line CLI has no transcript to rebuild: show this turn's interrupted replies again
                # (TUI/Web get them in the resync history).
                for stream, text in self.interrupted_lines(state):
                    self.printer(stream, text)
        if self.stream_note:
            self._say("err", self.stream_note)
        if self.workers is not None:
            self.workers.restore(state)
        return state

    def open(self):
        """Start for the TUI/Web: load the session and show worker output only as events.

        The CLI prints worker pushes from a display queue between prompts; a GUI gets the same
        pushes as worker_* events, so the queue is not filled.
        """
        if not self.started:
            self.start()
        self.opened = True
        if self.workers is not None:
            self.workers.on_notice = _swallow
        self.publish_status(force=True)
        return self.state

    def resolve_pending(self, ask):
        """A session reopened at a root approval: ask it first (CLI start-up behaviour)."""
        state = self.state
        if state is not None and state.status == RunStatus.AWAITING_APPROVAL:
            state = self._approvals(state, ask)
            if state is not None:
                self.report(state)
            self.state = state
        return state

    def close(self):
        if self.closed:
            return
        self.end_side()
        self.closed = True
        if self.workers is not None:
            # Nobody drains the display queue of a TUI/Web session, so keep swallowing pushes
            # from workers that are still finishing; the CLI prints its queue before closing.
            self.workers.on_notice = _swallow if self.opened else None
            self.workers.observer = None
        self.persist()

    # ----- turns (shared by every frontend) ---------------------------------------------
    def turn(self, text, ask, *, announce=True):
        """One chat line. ``ask(view)`` answers a main-agent approval: (decision or None, stop).

        ``announce=False``: the line was already shown when it entered the inbox (steer/queue).
        """
        if announce:
            self.events.publish("user_message", text=text, mode="turn", queued=False, id=None)
        # A user message: subagent results may continue the agent's work again.
        self._auto_continues, self._continue_stopped = 0, False
        self.state = self._turn_from(self.state, text, ask)
        self.persist()
        return self.state

    # ----- subagent results continue the agent's turn -----------------------------------
    def _continuation_text(self):
        """The pending subagent results as one system-added message, when they may continue the agent now:
        its last turn finished normally, no user line is waiting, and the in-a-row limit is not reached.
        None otherwise (the results then wait for the next model call or the user's next message)."""
        workers = self.workers
        if workers is None or self.closed or not hasattr(workers, "take_continuation"):
            return None
        state = self.state
        if state is None or state.status != RunStatus.COMPLETED:
            return None     # no finished turn in this process (new chat, Ctrl+C, approval, limits)
        if self.inbox.pending(mode=STEER, source=USER) or self.inbox.pending(mode=QUEUE):
            return None
        if not workers.has_results():
            return None
        if self._auto_continues >= AUTO_CONTINUE_LIMIT:
            if not self._continue_stopped:
                self._continue_stopped = True
                self._say("err", CONTINUE_STOPPED.format(count=self._auto_continues))
            return None
        return workers.take_continuation()

    def continue_with_results(self, text, ask):
        """Continue the agent's turn with delivered subagent results (``text`` from take_continuation).

        Not a new user turn: the message carries only the push header and result lines, so turn numbering,
        file checkpoints and the shared budget count it as part of the turn that dispatched the subagents."""
        self._auto_continues += 1
        ids = ", ".join(sorted({line.split('"task_id": "', 1)[1].split('"', 1)[0]
                                for line in text.splitlines() if '"task_id": "' in line})) or "subagent"
        self._say("err", CONTINUING.format(ids=ids))
        self.events.publish("agent_continued", workers=ids.split(", "), count=self._auto_continues)
        state = self._invoke(text)
        if state is not None:
            state = self._approvals(state, ask)
            if state is not None:
                self.report(state)
        if state is not None:
            self.state = state
        self.persist()
        return self.state

    def wake_pending(self, ask):
        """Sequential CLI: continue with results that already arrived, until none is left or the limit holds.
        Returns how many continuations ran."""
        count = 0
        while (text := self._continuation_text()) is not None:
            self.continue_with_results(text, ask)
            count += 1
        return count

    def _maybe_wake(self):
        """A subagent ended: if the agent is idle, continue its turn with the result now (in the background)."""
        if not self.wake_on_results or self.closed or not self.started:
            return
        if not self._claim():
            return      # a turn is running: the result reaches it before its next model call, or right after it
        with self._gate:
            text = self._continuation_text()
        if text is None:
            self._release()
            return
        ask = self.wake_ask or self._defer
        self._background(lambda: self.continue_with_results(text, ask), ask)

    def _turn_from(self, state, text, ask):
        # The kernel only appends a prompt to a completed turn. If the previous
        # turn was interrupted/failed, resume it first so the conversation remains
        # usable after Ctrl+C instead of exiting the process.
        if state is not None and state.status != RunStatus.COMPLETED:
            resumed = self._invoke(None)
            if resumed is None:
                return state
            state = resumed
            if state.status == RunStatus.AWAITING_APPROVAL:
                state = self._approvals(state, ask)
                if state is None:
                    return None
            self.report(state)
            if state.status != RunStatus.COMPLETED:
                self._say("err", "The previous turn is still unfinished; your new message was not sent. Type "
                                 "/continue to give it more steps and finish it here, or inspect or resume it with "
                                 f"--session {state.session_id or '<id>'} --resume.")
                return state
        earlier = self.inbox.take(mode=STEER, source=USER)
        if earlier:
            # Lines steered into a turn that ended (or was cancelled) before its next model call.
            self.inbox.delivered(earlier, "new_turn")
            text = "\n\n".join([*(item.text for item in earlier), text])
        compose = self.workers.compose if self.workers is not None else None
        state = self._invoke(compose(text) if compose else text)
        if state is None:
            return None
        state = self._approvals(state, ask)
        if state is not None:
            self.report(state)
        return state

    def continue_turn(self, ask, limits=None):
        """Continue the current turn after a main-agent approval decision, or with raised ``limits`` (/continue)."""
        state = self._invoke(None, limits=limits)
        if state is not None:
            state = self._approvals(state, ask)
            if state is not None:
                self.report(state)
        self.state = state
        self.persist()
        return state

    def _invoke(self, user_input, limits=None):
        try:
            # Older run_turn callables take one argument; limits are passed only by /continue.
            state = self.run_turn(user_input, limits=limits) if limits is not None else self.run_turn(user_input)
        except KeyboardInterrupt:
            self._close_drafts()
            self._say("out", "")
            self._say("err", "Turn cancelled. Type another message to continue.")
            return None
        except ERRORS as exc:
            self._close_drafts("failed")
            self._fail(f"Session error: {exc}")
            return None
        # A reply still marked as arriving did not become part of the conversation.
        self._close_drafts()
        if state is not None and state.session_id:
            self.session_id = state.session_id
        return state

    def _approvals(self, state, ask):
        """Ask allow/deny for the exact pending main-agent call, then resume in-process."""
        while state is not None and state.status == RunStatus.AWAITING_APPROVAL:
            view = self.root_approval(state)
            if view is None:
                self._say("err", "Approval state is missing its exact request; inspect the session before continuing.")
                return state
            self._publish_approval(view)
            decision, stop = ask(view)
            if decision is None:
                return state
            try:
                self.decide(view["call_id"], view["digest"], decision, worker=None)
            except ERRORS as exc:
                self._fail(f"Could not record the approval decision: {exc}")
                return state
            if stop:
                return state
            state = self._invoke(None)
        return state

    def _close_drafts(self, outcome="cancelled"):
        if self.live is not None:
            self.live.close_open(outcome)

    def report(self, state):
        if state.final_answer:
            attempt = self._claim_draft(state.final_answer, "reply") if state.status == RunStatus.COMPLETED else None
            extra = {"attempt": attempt} if attempt is not None else {}
            self._say("out", state.final_answer, kind="assistant_message", status=str(state.status),
                      printed=attempt is not None and self.prints_drafts, **extra)
        if state.status == RunStatus.AWAITING_APPROVAL:
            return
        nodes = worker_nodes(self.store, state)
        if state.status == RunStatus.COMPLETED:
            for node in nodes:
                if node["state"]["metadata"].get("closed_by_parent"):
                    self._say("err", worker_explanation(node, paused=False, mode=self.mode))
            return
        active = state.metadata.get("active_subtask")
        node = next((node for node in nodes if node["task_id"] == active), None)
        if node is not None and node["state"]["status"] != RunStatus.COMPLETED:
            self._say("err", worker_explanation(node, paused=True, session_id=state.session_id, mode=self.mode))
            return
        if state.status == RunStatus.INTERRUPTED:
            self._say("err", "Turn cancelled. Type another message to continue.")
            return
        self._say("err", stop_explanation(state, interactive=True))
        if state.blocked_tool_calls:
            self._say("err", "Unresolved tool calls: " + ", ".join(state.blocked_tool_calls)
                      + ". Inspect with --inspect-session and resolve them before resuming.")

    # ----- approvals --------------------------------------------------------------------
    def root_approval(self, state, *, previews=True):
        """The pending main-agent (or legacy subtask node) call, or None when the request is incomplete."""
        approval = state.metadata.get("approval_request") or {}
        # A worker's pending call lives in its node; the root only records the pause.
        node = None if approval else pending_worker(self.store, state)
        if node is not None:
            approval = node["state"]["metadata"]["approval_request"]
        call_id, digest = approval.get("call_id"), approval.get("request_digest")
        if not call_id or not digest:
            return None
        arguments = (node_arguments_preview(node, call_id) if node is not None
                     else arguments_preview(self.store, state, call_id))
        view = {"worker": None, "node": node["task_id"] if node is not None else None, "call_id": call_id,
                "digest": digest, "name": approval.get("name", "tool"), "arguments": arguments,
                "session_id": state.session_id, "task": None, "who": self._requester(node=node["task_id"] if node is not None else None)}
        if approval.get("auto_review"):
            view["review"] = approval["auto_review"]       # why --auto-review handed this call to the user
        if not previews:
            return view
        return self._with_patch(view, call_request_json(self.store, state, call_id, node))

    def _with_patch(self, view, request_json):
        """apply_patch approvals also carry ``patch``: file count and whole-batch diff (other tools: unchanged)."""
        if view.get("name") == "apply_patch" and request_json:
            text = patch_approval_text(self.workspace, request_json)
            if text:
                view["patch"] = text
        return view

    def _publish_approval(self, view):
        prefix = f"[{view['worker']}] " if view.get("worker") else ""
        if view.get("review"):
            # TUI/Web render notices as text: why auto-review asks the user appears beside the approval.
            self.events.publish("notice", stream="out", text=prefix + view["review"])
        if view.get("patch"):
            # TUI/Web render notices as text: the diff appears beside the approval without a frontend branch.
            self.events.publish("notice", stream="out", text=prefix + view["patch"])
        self.events.publish("approval_requested", **view)

    def _subagent_noun(self, *, capitalized=False):
        """``subagent`` in the default and single-agent chats; ``worker`` only in legacy --main-agent chat."""
        noun = "worker" if self.main_agent else "subagent"
        return noun.capitalize() if capitalized else noun

    def _requester(self, worker_id=None, node=None, *, sentence=False):
        """Who a pending call belongs to, in the words of this chat's mode.

        Next to a call ("requested by: subagent w1") the word stays lowercase; starting a sentence
        ("Subagent w1 continues…") it is capitalised. The legacy chat says Worker either way.
        """
        noun = self._subagent_noun(capitalized=sentence)
        if worker_id:
            return f"{noun} {worker_id}"
        if node is not None:
            return f"{noun} {node}"
        return agent_name(self.mode)

    def approval_view(self, record, *, previews=True):
        """What the user must see before answering a worker's call (CLI prints exactly these fields)."""
        approval = record.approval or {}
        try:
            worker_state = self.store.load(record.session_id)
        except (OSError, sqlite3.Error):
            worker_state = None
        arguments = arguments_preview(self.store, worker_state, approval["call_id"]) if worker_state is not None else ""
        with self.workers._lock:
            waiting = sum(1 for other in self.workers.records.values() if other.status == AWAITING) - 1
        view = {"worker": record.id, "node": None, "call_id": approval.get("call_id"),
                "digest": approval.get("request_digest"), "name": approval.get("name", "tool"),
                "arguments": arguments, "session_id": record.session_id, "task": preview(record.task, 120),
                "pending": max(waiting, 0),
                # The requester as shown next to the call; only legacy main-agent chat says Worker.
                "who": self._requester(record.id)}
        request = (worker_state.metadata.get("approval_request") or {}) if worker_state is not None else {}
        if request.get("auto_review") and request.get("call_id") == view["call_id"]:
            view["review"] = request["auto_review"]        # why --auto-review handed this call to the user
        if previews and view["name"] == "apply_patch" and worker_state is not None:
            view = self._with_patch(view, call_request_json(self.store, worker_state, approval["call_id"]))
        return view

    def next_worker_approval(self):
        """The next parked worker approval in arrival order (view), or None."""
        if self.workers is None:
            return None
        record = self.workers.next_approval()
        return None if record is None else self.approval_view(record)

    def pending_approvals(self, *, previews=True):
        """Every pending approval, oldest first: parked workers, then the main agent's own call.

        ``previews=False`` skips the apply_patch diff preview (status counts only need the views).
        """
        views = []
        if self.workers is not None:
            with self.workers._lock:
                order = list(self.workers._approvals)
                records = [self.workers.records[worker_id] for worker_id in order if worker_id in self.workers.records]
                records += [record for record in self.workers.records.values()
                            if record.status == AWAITING and record.id not in order]
            views += [self.approval_view(record, previews=previews) for record in records
                      if record.status == AWAITING and record.approval]
        state = self._stored_state()
        if state is not None and state.status == RunStatus.AWAITING_APPROVAL:
            view = self.root_approval(state, previews=previews)
            if view is not None:
                views.append(view)
        return views

    def _find(self, call_id, digest, worker):
        """Match the exact pending call. A wrong call id or digest is refused, as in the CLI."""
        if self.workers is not None and worker is not None:
            with self.workers._lock:
                candidates = [record for record in self.workers.records.values()
                              if record.status == AWAITING and record.approval
                              and record.approval.get("call_id") == call_id
                              and (worker is ANY or record.id == worker)]
            if candidates:
                exact = [record for record in candidates if record.approval.get("request_digest") == digest]
                if not exact:
                    raise ApprovalMismatch(f"request digest does not match the pending call {call_id} "
                                           f"(worker {candidates[0].id})")
                return exact[0], None
        if worker is None or worker is ANY:
            state = self._stored_state()
            if state is not None and state.status == RunStatus.AWAITING_APPROVAL:
                view = self.root_approval(state, previews=False)
                if view is not None and view["call_id"] == call_id:
                    if view["digest"] != digest:
                        raise ApprovalMismatch(f"request digest does not match the pending call {call_id}")
                    return None, view
        raise ApprovalMismatch(f"no pending approval for call {call_id}")

    def decide(self, call_id, digest, decision, *, worker=ANY):
        """Record allow/deny for exactly one displayed call. Raises on a mismatch or store error.

        ``worker`` narrows the match: a worker id, None for the main agent, ANY for either.
        A worker resumes in the background; a main-agent call is resumed by the caller.
        """
        if decision not in {"allow", "deny"}:
            raise ValueError("decision must be allow or deny")
        record, view = self._find(call_id, digest, worker)
        word = "allowed" if decision == "allow" else "denied"
        if record is not None:
            self.workers.decide(record, decision)
            self._say("out", f"Tool call {word}. {self._requester(record.id, sentence=True)} "
                             "continues in the background.",
                      kind="approval_decided", worker=record.id, call_id=call_id, digest=digest, decision=decision)
        else:
            if view["node"] is not None:
                self.store.decide_task_tool(view["session_id"], view["node"], call_id, decision, digest)
            else:
                self.store.decide_tool(view["session_id"], call_id, decision, digest)
            self._say("out", f"Tool call {word}.", kind="approval_decided", worker=None, call_id=call_id,
                      digest=digest, decision=decision)
        self.publish_status(force=True)
        return record

    def skip(self, view):
        """Leave a worker's call pending (for example on EOF); it is asked again after a restart."""
        record = self.workers.get(view["worker"]) if self.workers is not None else None
        if record is not None:
            self.workers.skip_approval(record)

    # ----- commands ---------------------------------------------------------------------
    def command(self, text, *, blocking=True, ask=None, background=False):
        """/status, /checkpoints, /undo, /rewind, /continue, /jobs, /kill always; /wait, /cancel, /tell in
        main-agent chat.

        ``ask`` answers a main-agent approval reached while /continue runs (CLI); GUIs leave it pending.
        ``background``: /continue runs in the turn thread (the threaded CLI keeps reading lines meanwhile).

        False means: an ordinary chat line.
        """
        if is_side_command(text):
            self.side_command(text)
            return True
        if is_job_command(text):
            # Before any worker check: also in single-agent chat, and never a chat line when jobs are off.
            self.job_command(text)
            return True
        if text == "/status":
            self._say("out", "\n".join(self.status_lines()))
            self.publish_status(force=True)
            return True
        command, _, rest = text.partition(" ")
        rest = rest.strip()
        if command in CHECKPOINT_COMMANDS:
            self.checkpoint_command(command, rest)
            return True
        if command == CONTEXT_COMMAND and not rest:
            self.context_report()
            return True
        if command == CONTINUE_COMMAND:
            self.continue_command(rest, blocking=blocking, ask=ask, background=background)
            return True
        if self.workers is None:
            return False
        if command == "/wait":
            if not self.workers.running():
                self._say("out", f"No {self._subagent_noun()} is running.")
                return True
            if not blocking:
                self._say("out", f"{self._subagent_noun(capitalized=True)}s keep running in the background; "
                                 "their results appear here automatically.")
                return True
            self._say("out", f"Waiting for running {self._subagent_noun()}s (Ctrl+C stops waiting; "
                             f"{self._subagent_noun()}s keep running).")
            try:
                self.workers.wait()
            except KeyboardInterrupt:
                self._say("out", "")
                self._say("out", f"Stopped waiting; {self._subagent_noun()}s keep running.")
            return True
        if command == "/cancel":
            if not rest:
                self._fail("Usage: /cancel <id> or /cancel all")
            else:
                self.cancel(rest)
            return True
        if command == "/tell":
            worker_id, _, note = rest.partition(" ")
            if not worker_id or not note.strip():
                self._fail("Usage: /tell <id> <text>")
                return True
            self.tell(worker_id, note.strip())
            return True
        return False

    # ----- /continue: raise this turn's limits and keep going -----------------------------
    def continue_limits(self, state, extra=None):
        """(max_steps, max_model_calls, max_tool_calls) for /continue: N more steps and model calls, one more
        tool allowance. Used counts stay; a limit is never lowered."""
        steps = self.continue_steps if extra is None else extra
        return (max(state.max_steps, state.step + steps),
                max(state.max_model_calls, state.model_calls + steps),
                max(state.max_tool_calls, state.tool_calls + self.continue_tool_calls))

    def continue_command(self, rest, *, blocking=True, ask=None, background=False):
        """``/continue [N]``. Returns the new limits, or None when nothing was continued."""
        extra = None
        if rest:
            if not rest.isdigit() or not 1 <= int(rest) <= MAX_CONTINUE:
                self._fail(f"Usage: /continue [N]  (N = 1-{MAX_CONTINUE} more steps for the current turn; "
                           f"default {self.continue_steps})")
                return None
            extra = int(rest)
        state = self._stored_state()
        if state is None or state.status == RunStatus.COMPLETED:
            self._say("out", "Nothing to continue: the last turn finished. Type a message to start a new turn.")
            return None
        if state.status == RunStatus.AWAITING_APPROVAL:
            self._fail("The current turn is waiting for an approval; answer it first (/continue does not approve).")
            return None
        if state.blocked_tool_calls or state.status == RunStatus.NEEDS_RECOVERY:
            self._fail("The current turn has tool calls with unknown outcomes; raising limits does not resolve them. "
                       f"Inspect with baseagent --session {state.session_id} --inspect-session.")
            return None
        limits = self.continue_limits(state, extra)
        if not blocking or background:
            if not self._claim():
                self._fail("上一条消息还在处理中：等 Agent 回复后再 /continue。")
                return None
            self._announce_continue(state, limits)
            self._background(lambda: self.continue_turn(ask or self._defer, limits), ask)
            return limits
        self._announce_continue(state, limits)
        self.continue_turn(ask or self._defer, limits)
        return limits

    def _announce_continue(self, state, limits):
        self._say("out", f"Continuing this turn with raised limits: steps {state.step}/{limits[0]}, model calls "
                         f"{state.model_calls}/{limits[1]}, tool calls {state.tool_calls}/{limits[2]} (used counts kept; "
                         "finished tool calls are not repeated).")

    # ----- background jobs (/jobs, /kill) --------------------------------------------------
    def job_command(self, text):
        """``/jobs`` or ``/kill <job id>``: the user looks at or stops a job directly, without a model call.

        Returns the job listing (/jobs) or the job's final description (/kill), None when refused. Nothing
        is written to the conversation, the inbox or a worker.
        """
        command, _, rest = (text or "").strip().partition(" ")
        rest = rest.strip()
        if self.jobs is None:
            self._fail(JOBS_OFF)
            return None
        if command == "/jobs":
            if rest:
                self._fail("Usage: /jobs  （不带参数；停止任务用 /kill <任务id>）")
                return None
            return self.list_jobs()
        return self.kill_job(rest)

    def list_jobs(self):
        """/jobs: the workspace's jobs on record (running ones always, the newest finished ones), as job_list."""
        try:
            listing = self.jobs.list()
        except (ToolFailure, OSError) as exc:
            self._fail(f"无法读取后台任务：{exc}")
            return None
        self._say("out", "\n".join(jobs_lines(listing)))
        return listing

    def kill_job(self, target):
        """/kill <job id>: stop exactly that job (the effect of job_kill). An unknown, incomplete or "all"
        target, or several targets, stops nothing; a job that has already ended is reported, not killed again."""
        words = target.split()
        if not words:
            self._fail(KILL_USAGE)
            return None
        if words[0].lower() == "all":
            self._fail("不支持 /kill all：每次只停一个任务。用 /jobs 查看 id，再逐个 /kill <任务id>。没有停止任何任务。")
            return None
        if len(words) > 1:
            self._fail("/kill 一次只停一个任务：/kill <任务id>。没有停止任何任务。")
            return None
        job_id = words[0]
        if not JOB_ID.fullmatch(job_id):
            self._fail(f"“{job_id}” 不是完整的任务 id（形如 j1a2b3c4d，见 /jobs；不做前缀或模糊匹配）。没有停止任何任务。")
            return None
        try:
            before = self.jobs.describe(job_id)
        except ToolFailure as exc:
            if exc.code == ErrorCode.NOT_FOUND:
                self._fail(f"没有任务 {job_id}（/jobs 查看现有任务）。没有停止任何任务。")
            else:
                self._fail(f"无法读取任务 {job_id}：{exc}")
            return None
        if before["status"] in TERMINAL:
            self._say("out", _ended(before))
            return before
        try:
            value = self.jobs.kill(job_id)
        except ToolFailure as exc:
            self._fail(f"没有停止任务 {job_id}：{exc}")
            self.publish_status(force=True)
            return None
        if not value.get("killed") and value["status"] in TERMINAL:
            self._say("out", _ended(value))          # it ended on its own just before the stop
        elif value["status"] == RUNNING:
            self._fail(f"已请求停止任务 {job_id}（pid {value.get('pid')}），但它还没有退出；稍后用 /jobs 查看。")
        else:
            self._say("out", f"已停止任务 {job_id}（pid {value.get('pid')} 及其子进程）：{job_status_word(value['status'])}。")
        self.publish_status(force=True)
        return value

    # ----- /context: what the latest request was made of (docs/context.md) -------------------
    def context_report(self):
        from baseagent.agent.assembly import report_lines
        state = self._stored_state() if self.session_id else None
        manifest = ((state.metadata.get("context") or {}).get("manifest")) if state is not None else None
        self._say("out", "\n".join(report_lines(manifest)))

    # ----- checkpoints (/checkpoints, /undo, /rewind) -------------------------------------
    def checkpoint_command(self, command, rest):
        words = rest.split()
        force = "--force" in words
        words = [word for word in words if word != "--force"]
        if command == "/checkpoints":
            if words or force:
                self._fail("Usage: /checkpoints")
                return None
            return self.checkpoints()
        if command == "/undo":
            if words:
                self._fail("Usage: /undo [--force]")
                return None
            return self.undo(force=force)
        if len(words) != 1:
            self._fail("Usage: /rewind <N> [--force]")
            return None
        try:
            target = parse_target(words[0])
        except ValueError:
            self._fail("Usage: /rewind <N> [--force]（N 是 /checkpoints 里的轮次号）")
            return None
        return self.undo(target, force=force)

    def checkpoints(self):
        """List this session's file checkpoints (also the /checkpoints text)."""
        if not self.session_id or self._stored_state() is None:
            self._say("out", "还没有检查点：这个对话还没有开始第一轮。")
            return {"session_id": self.session_id, "checkpoints": []}
        try:
            listing = self.store.checkpoints(self.session_id)
        except ERRORS as exc:
            self._fail(f"Could not read checkpoints: {exc}")
            return None
        self._say("out", describe_checkpoints(listing, self.mode))
        return listing

    def undo_blockers(self):
        """Why an undo must wait now (None when it may run): a running turn or an active writer."""
        if self._busy:
            return f"撤销被拒绝：{agent_name(self.mode)} 还在回复这一轮；等这一轮结束后再撤销。"
        if self.workers is not None:
            with self.workers._lock:
                writers = [record for record in self.workers.records.values()
                           if record.allow_writes and record.status in ACTIVE]
            if writers:
                names = "、".join(f"{record.id}（{'等待审批' if record.status == AWAITING else '运行中'}）"
                                 for record in writers)
                return f"撤销被拒绝：可写的 {self._subagent_noun()} {names}还没结束。等它结束或 /cancel 后再撤销。"
        return None

    def undo(self, target="last", *, force=False):
        """/undo and /rewind: restore the files of one or more turns. Returns the result or None."""
        if not self.session_id or self._stored_state() is None:
            self._fail("没有可撤销的检查点：这个对话还没有开始第一轮。")
            return None
        reason = self.undo_blockers()
        if reason is not None:
            self._fail(reason)
            return None
        try:
            result = self.store.rewind(self.workspace, self.session_id, target, force=force)
        except ERRORS as exc:
            self._fail(str(exc) if isinstance(exc, CheckpointError) else f"Undo failed: {exc}")
            return None
        self.state = self._stored_state() or self.state
        self._say("out", checkpoint_summary(result))
        self.publish_status(force=True)
        return result

    def cancel(self, target):
        """Cancel one worker or "all". Returns [(ok, message)]."""
        if self.workers is None:
            self._fail("这个对话没有后台 subagent。")
            return [(False, "no subagents")]
        if target == "all":
            messages = self.workers.cancel_all()
            self._say("out", "\n".join(messages) if messages else "没有正在运行的 subagent。")
            results = [(True, message) for message in messages]
        else:
            ok, message = self.workers.cancel(target)
            if ok:
                self._say("out", message)
            else:
                self._fail(message)
            results = [(ok, message)]
        self.publish_status(force=True)
        return results

    def cancel_all(self, why):
        """Exit / Ctrl+C: every active worker is recorded as cancelled, nothing is lost silently."""
        if self.workers is None:
            return []
        messages = self.workers.cancel_all(reason=f"cancelled at {why}")
        for message in messages:
            self._say("out", message)
        return messages

    def tell(self, worker_id, text):
        if self.workers is None:
            self._fail("这个对话没有后台 subagent。")
            return False, "no subagents"
        ok, message = self.workers.message(worker_id, text)
        if ok:
            self._say("out", message)
        else:
            self._fail(message)
        return ok, message

    def running(self):
        return self.workers.running() if self.workers is not None else []

    def wait(self, timeout=None):
        return True if self.workers is None else self.workers.wait(timeout)

    def exit(self, *, force=False, why="exit"):
        """Leave the chat. Running workers need confirmation (force=True cancels them), as in the CLI."""
        running = self.running()
        if (running or self._busy) and not force:
            question = exit_question(running, self.mode) if running else ""
            if self._busy:
                question += f"{agent_name(self.mode)} 还在回复这一轮；现在退出，这一轮会在下次用同一 --session 进入时继续。"
            return {"exited": False, "running": [record.id for record in running], "busy": self._busy,
                    "question": question}
        if running:
            self.cancel_all(why)
        if self._busy:
            # The turn thread still holds the session; it is resumed next time like an interrupted turn.
            self.closed = True
            return {"exited": True, "running": []}
        self.close()
        return {"exited": True, "running": []}

    def take_display(self):
        return self.workers.take_display() if self.workers is not None else []

    def flush_display(self):
        """Print queued worker pushes and trace lines (terminal output only; GUIs got them as events)."""
        for stream, text in self.take_display():
            if self.printer is not None:
                self.printer(stream, text)

    def finish_workers(self):
        """No more input: wait for running workers, print their pushes, keep parked approvals for later."""
        workers = self.workers
        if workers is None:
            return
        if workers.running():
            self._say("err", f"输入已结束：等待运行中的 {self._subagent_noun()} 完成后退出（Ctrl+C 取消它们）。")
            try:
                workers.wait()
            except KeyboardInterrupt:
                self._say("out", "")
                for message in workers.cancel_all(reason="cancelled at Ctrl+C"):
                    self._say("out", message)
        self.flush_display()
        parked = [record.id for record in workers.records.values() if record.status == AWAITING]
        if parked:
            self._say("err", f"{', '.join(parked)} 仍在等待审批；用同一 --session 再进入对话会逐条询问。")
        self.persist()

    def persist(self):
        self._save_inbox()
        if self.workers is None:
            return
        try:
            self.workers.persist()
        except ERRORS as exc:
            self._fail(f"Could not save worker status: {exc}")

    def _save_inbox(self):
        """Write undelivered inbox items into the session between turns (a running turn saves them itself)."""
        if not self.session_id:
            return
        items = self.inbox.snapshot()
        try:
            with self.store.exclusive(self.session_id):
                state = self.store.load(self.session_id)
                if state is None or (state.metadata.get(INBOX_KEY) or []) == items:
                    return
                if items:
                    state.metadata[INBOX_KEY] = items
                else:
                    state.metadata.pop(INBOX_KEY, None)
                self.store.save(state)
        except ERRORS as exc:
            self._fail(f"Could not save undelivered messages: {exc}")

    # ----- non-blocking commands for the TUI and the Web server -------------------------
    @property
    def busy(self):
        """A turn runs, or its thread is still publishing the final status of that turn."""
        return self._busy or self._thread is not None

    def submit(self, text):
        """A typed line from a GUI: "exit", "command", "sent", "queued", "rejected" or "empty". May block on /cancel."""
        text = (text or "").strip()
        if not text:
            return "empty"
        if text in EXIT_COMMANDS:
            return "exit"
        if not _is_queue(text) and self.command(text, blocking=False):
            return "command"
        return self.send(text) or "rejected"

    def send(self, text, ask=None):
        """A chat line. Idle: start a turn in the background ("sent"). While a turn runs: put it into the
        inbox ("queued") as steer (delivered before the turn's next model call), or as queue with
        ``/queue <text>`` (the next turn after this one). False (and an error event) when refused.

        ``ask`` answers main-agent approvals of the started turn (the threaded CLI); GUIs leave them pending.
        """
        text = (text or "").strip()
        if not text:
            return False
        mode = STEER
        if _is_queue(text):
            text, mode = text[len(QUEUE_COMMAND):].strip(), QUEUE
            if not text:
                self._fail("Usage: /queue <text>  （这一轮结束后作为新的一轮发送）")
                return False
        if self.closed:
            self._fail("对话已结束，这条消息没有发送。")
            return False
        if self._claim():
            self._background(lambda: self.turn(text, ask or self._defer), ask)
            return "sent"
        self.interject(text, mode)
        return "queued"

    def interject(self, text, mode=STEER):
        """Put a user line into the inbox while a turn runs; shown at once, delivered later."""
        item = self.inbox.put(USER, text, mode)
        self.events.publish("user_message", text=text, mode=mode, queued=True, id=item.id)
        self._say("out", STEERED if mode == STEER else QUEUED)
        self.publish_status(force=True)
        return item

    def interrupt(self):
        """Ctrl+C for a turn running in the background thread: raise KeyboardInterrupt in it.

        The turn then stops exactly as a Ctrl+C in the foreground would (INTERRUPTED, resumable); it takes
        effect when that thread next runs Python code (a whole model request already on the wire finishes
        first). A streamed reply never keeps the thread in a socket read (chat/live.py reads it on a helper
        thread), so it stops at once even while the provider sends nothing; its connection is closed too.
        """
        thread = self._thread
        if not self._busy or thread is None or not thread.is_alive() or thread.ident is None:
            return False
        ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(thread.ident), ctypes.py_object(KeyboardInterrupt))
        if self.live is not None:
            self.live.abort()
        return True

    def cancel_turn(self):
        """The TUI's F4 / the Web page's stop button: the same as Ctrl+C in the threaded CLI.

        The reply that is arriving stops; the kernel never commits it, so it is no final answer and no tool
        call comes from it. What was already shown stays in the session as an interrupted record (chat/live.py).
        The turn is left interrupted and resumable.
        """
        if self.interrupt():
            self._say("err", CANCELLING)
            return True
        self._say("err", f"{agent_name(self.mode)} 现在没有在回复，没有可以取消的回合。")
        return False

    def _on_inbox(self, kind, items, **data):
        if kind != "delivered":
            return
        self.events.publish("inbox_delivered", ids=[item.id for item in items],
                            sources=[item.source for item in items], how=data.get("how"))
        if data.get("how") == "model_call" and any(item.source == USER for item in items) and self.printer is not None:
            self.printer("err", DELIVERED)

    def approve(self, call_id, digest, *, worker=ANY):
        return self._answer(call_id, digest, "allow", worker)

    def deny(self, call_id, digest, *, worker=ANY):
        return self._answer(call_id, digest, "deny", worker)

    def _answer(self, call_id, digest, decision, worker):
        """Non-blocking allow/deny. A main-agent call needs the turn slot to resume."""
        try:
            record, view = self._find(call_id, digest, worker)
        except ApprovalMismatch as exc:
            self._fail(f"Approval refused: {exc}")
            return {"ok": False, "message": str(exc)}
        if record is None and not self._claim():
            self._fail(f"上一条消息还在处理中：等 {agent_name(self.mode)} 回复后再审批。")
            return {"ok": False, "message": "busy"}
        try:
            self.decide(call_id, digest, decision, worker=record.id if record is not None else None)
        except ERRORS as exc:
            if record is None:
                self._release()
            who = f" for {record.id}" if record is not None else ""
            self._fail(f"Could not record the approval decision{who}: {exc}")
            return {"ok": False, "message": str(exc)}
        if record is None:
            self._background(lambda: self.continue_turn(self._defer))
        else:
            self.persist_idle()
        return {"ok": True, "message": f"{decision} recorded"}

    def persist_idle(self):
        """Save the worker registry unless a turn holds the session (that turn saves it when it ends)."""
        if self._turn.acquire(blocking=False):
            try:
                self.persist()
            finally:
                self._turn.release()

    @staticmethod
    def _defer(view):
        """GUIs answer approvals asynchronously: leave the call pending (its event is already out)."""
        return None, True

    def _claim(self):
        """Take the session for a background turn: False while one runs (or after exit)."""
        with self._gate:
            if self._busy or self.closed:
                return False
            self._busy = True
        self._turn.acquire()   # only brief holders (persist_idle) remain when not busy
        return True

    def _release(self):
        with self._gate:
            self._busy = False
            self._turn.release()

    def _followup(self, state, ask):
        """What runs next after a finished turn step, or None: leftover steer lines first, then one queued
        line (a new user turn), then subagent results that arrived meanwhile (a continuation of this turn).
        None when nothing is waiting or the turn did not finish (cancelled, paused, limits)."""
        if self.closed or state is None or state.status != RunStatus.COMPLETED:
            return None
        items = self.inbox.take(mode=STEER, source=USER) or self.inbox.take(mode=QUEUE, limit=1)
        if items:
            self.inbox.delivered(items, "new_turn")
            text = "\n\n".join(item.text for item in items)
            return lambda: self.turn(text, ask, announce=False)
        if not self.wake_on_results:
            return None
        results = self._continuation_text()
        if results is None:
            return None
        return lambda: self.continue_with_results(results, ask)

    def _background(self, work, ask=None):
        """Run one turn step in a thread; the caller already claimed the session (``_claim``).

        When it ends, lines that are still in the inbox start the next turn in the same thread, and subagent
        results that arrived meanwhile continue this one.
        """
        def run():
            self.publish_status(force=True)
            current, released = work, False
            try:
                while current is not None:
                    state = None
                    try:
                        state = current()
                    except KeyboardInterrupt:
                        self._close_drafts()
                        self._say("err", "Turn cancelled. Type another message to continue.")
                    except Exception as exc:  # noqa: BLE001 -- a turn failure must not kill the frontend.
                        self._fail(f"Session error: {type(exc).__name__}: {exc}")
                    with self._gate:
                        current = self._followup(state, ask or self._defer)
                        if current is None:
                            self._busy, released = False, True
                            self._turn.release()
            finally:
                if not released:
                    self._release()
                self.publish_status(force=True)
                with self._gate:
                    if self._thread is threading.current_thread():
                        self._thread = None

        thread = threading.Thread(target=run, name="chat-turn", daemon=True)
        self._thread = thread
        thread.start()
        return thread

    # ----- worker events ----------------------------------------------------------------
    def _on_worker(self, kind, record, **data):
        if kind == "worker_started":
            self.events.publish(kind, worker=record.id, task=preview(record.task, 200),
                                allow_writes=record.allow_writes, session_id=record.session_id)
        elif kind == "worker_progress":
            self.events.publish(kind, worker=record.id, line=data.get("line", ""))
            self.publish_status()
            return
        elif kind == "worker_done":
            report = record.report or {}
            self.events.publish(kind, worker=record.id, summary=preview(report.get("summary") or "", 600),
                                citations=list(report.get("citations") or [])[:10],
                                paths=list(report.get("paths") or [])[:10], text=data.get("text", ""))
        elif kind == "worker_failed":
            self.events.publish(kind, worker=record.id, detail=record.detail, error=record.error,
                                text=data.get("text", ""))
        elif kind == "worker_cancelled":
            self.events.publish(kind, worker=record.id, detail=record.detail, text=data.get("text", ""))
        elif kind == "approval_requested" and record.approval:
            self._publish_approval(self.approval_view(record))
        self.publish_status(force=True)
        if kind in ("worker_done", "worker_failed"):
            # A cancelled worker was stopped by the user (or the chat closing): it never wakes the agent.
            # Its push is already in the inbox (WorkerManager._announce puts it there first).
            self._maybe_wake()

    # ----- status and snapshots ---------------------------------------------------------
    def status_lines(self):
        """The CLI's /status block (same words in every frontend)."""
        lines = status_lines(self.store, self.state, self.requested_session_id, self.workspace, self.workers)
        lines.insert(1, f"Mode: {self.mode} — {mode_label(self.mode)}")
        return lines + (job_lines(self.jobs.overview()) + [JOB_HELP] if self.jobs is not None else [])

    def _stored_state(self):
        if not self.session_id:
            return None
        try:
            return self.store.load(self.session_id)
        except (OSError, sqlite3.Error):
            return None

    def status(self):
        """Structured status: session, busy flag, budget used/limit, tokens and every worker."""
        state = self._stored_state()
        budget = None
        if self.workers is not None:
            pool = self.workers.budget
            if pool is None:
                try:
                    # An unfinished turn (for example after a restart) shows what it already spent;
                    # otherwise the limits the next turn will get.
                    unfinished = state is not None and state.status != RunStatus.COMPLETED
                    pool = self.workers.budget_factory(resuming=True) if unfinished else self.workers.budget_factory()
                except Exception:  # noqa: BLE001 -- display only.
                    pool = None
            budget = pool.snapshot() if pool is not None else None
        elif state is not None:
            budget = {"model_calls": state.model_calls, "max_model_calls": state.max_model_calls,
                      "steps": state.step, "max_steps": state.max_steps}
        workers = []
        if self.workers is not None:
            with self.workers._lock:
                records = list(self.workers.records.values())
            for record in records:
                usage = self.workers.live_usage(record)
                workers.append({
                    "id": record.id, "status": record.status, "label": duplex_worker_label(record),
                    "elapsed": round(record.elapsed(), 1), "started_at": record.started_at,
                    "finished_at": record.finished_at, "started_at_utc": iso_utc(record.started_at),
                    "finished_at_utc": iso_utc(record.finished_at), "allow_writes": record.allow_writes,
                    "task": preview(record.task, 80), "session_id": record.session_id,
                    "model_calls": usage.get("model_calls", 0), "max_model_calls": usage.get("max_model_calls"),
                    "steps": usage.get("steps", 0), "max_steps": usage.get("max_steps"),
                    "tool_calls": usage.get("tool_calls", 0), "max_tool_calls": usage.get("max_tool_calls"),
                    "summary": preview((record.report or {}).get("summary") or "", 300)})
        value = {
            "session_id": self.session_id, "workspace": str(self.workspace.root),
            "mode": self.mode, "mode_label": mode_label(self.mode), "busy_text": busy_text(self.mode),
            "busy": self._busy,
            "turn_status": str(state.status) if state is not None else None,
            "turn_started_at_utc": iso_utc(state.turn_started_at) if state is not None else None,
            "tokens": state.total_tokens if state is not None else 0,
            "max_total_tokens": state.max_total_tokens if state is not None else None,
            "budget": budget, "workers": workers,
            "max_workers": self.workers.max_workers if self.workers is not None else 0,
            "pending_approvals": len(self.pending_approvals(previews=False)),
        }
        if self.jobs is not None:
            value["jobs"] = self.jobs.overview()    # --background-jobs only; absent otherwise
        side = self.side
        if side is not None:
            view = side.view()
            value["side"] = {"id": view["side"], "ended": view["ended"], "active": view["active"],
                             "attempts": len(view["attempts"]), "unknown": view["summary"]["unknown"]}
        describe = getattr(getattr(self.workspace, "backend", None), "describe", None)
        if callable(describe):
            value["backend"] = describe()       # --backend docker only; absent means local
        return value

    def publish_status(self, *, force=False):
        """Status event; progress lines refresh it at most once per second."""
        if not self.status_events:
            return None
        with self._status_lock:
            now = time.monotonic()
            if not force and now - self._status_at < STATUS_INTERVAL:
                return None
            self._status_at = now
            try:
                value = self.status()
            except Exception:  # noqa: BLE001 -- status display must not fail a worker or a turn.
                return None
            return self.events.publish("status", **value)

    def history(self, limit=HISTORY_LIMIT):
        """The stored conversation: user lines (without attached pushes) and main-agent replies.

        Replies that stopped unfinished (chat/live.py interrupted records) appear where they were shown,
        as ``interrupted: true`` items; they are not messages and never reached the model as replies.
        """
        state = self._stored_state()
        if state is None:
            return []
        from .live import placed_records
        stopped = {}
        for position, record in placed_records(state):
            stopped.setdefault(position, []).append(record)
        items = []

        def interrupted_at(position):
            for record in stopped.pop(position, ()):
                items.append({"role": "assistant", "text": record["text"], "interrupted": True,
                              "outcome": record.get("outcome") or "cancelled"})

        for index, message in enumerate(state.messages):
            interrupted_at(index)
            content = message.get("content")
            if not isinstance(content, str) or not content.strip():
                continue
            if message.get("role") == "user":
                if is_inbox_message(content):
                    # Delivered inside a turn: show only the user's own mid-turn words.
                    words = user_parts(content)
                    if words:
                        items.append({"role": "user", "text": words, "mode": STEER})
                    continue
                items.append({"role": "user", "text": strip_attachments(content)})
            elif message.get("role") == "assistant":
                item = {"role": "assistant", "text": content}
                if self.jobs is not None and index >= state.turn_start and has_text(message) and message.get("tool_calls"):
                    item["key"] = answer_key(state.turn_id, message)   # so a replayed event is not shown twice
                items.append(item)
        for position in sorted(stopped):
            interrupted_at(position)
        return items[-limit:]

    def interrupted_lines(self, state):
        """The CLI on reopening a session: what was shown of this turn's replies that stopped unfinished."""
        from .live import METADATA_KEY
        records = [record for record in (state.metadata.get(METADATA_KEY) or ())
                   if isinstance(record, dict) and record.get("turn_id") == state.turn_id and record.get("text")]
        lines = []
        for record in records:
            lines.append(("err", INTERRUPTED_RECORD_HEADER))
            lines.append(("out", record["text"]))
        return lines

    def snapshot(self):
        """Everything a frontend needs to rebuild its view; events after ``last_id`` follow."""
        last_id = self.events.last_id
        pending = [{"id": answer.event_id, "key": answer.key, "text": answer.text} for answer in self.interim.pending()]
        extra = {"interim": pending} if self.jobs is not None else {}
        if self.live is not None:
            extra["live"] = self.live.snapshot()   # replies still arriving: shown again as drafts
        return {"last_id": last_id, "session_id": self.session_id, "workspace": str(self.workspace.root),
                "mode": self.mode, "mode_label": mode_label(self.mode), "history": self.history(),
                "status": self.status(), "approvals": self.pending_approvals(),
                "inbox": [item.to_dict() for item in self.inbox.pending(source=USER)], **extra}

    def events_after(self, after_id):
        """Buffered events after an id, or one synthetic ``resync`` event carrying a snapshot."""
        items = self.events.after(after_id)
        if items is not None:
            return [item.to_dict() for item in items]
        snapshot = self.snapshot()
        return [{"id": snapshot["last_id"], "kind": "resync", "ts": time.time(), "data": {"snapshot": snapshot}}]


    # ----- side chat (docs/side.md) ------------------------------------------------------
    def side_command(self, text, *, op_id=None):
        """/side <question>, /side-stop, /side-retry, /side-end. Never touches the main turn, a worker, the
        inbox or a background job. ``op_id`` identifies one submission: the same id is never sent twice."""
        command, _, rest = (text or "").strip().partition(" ")
        rest = rest.strip()
        op_id = op_id or uuid4().hex
        if command == "/side":
            if not rest:
                side = self.side
                if side is None or side.ended:
                    return self._side_notice(SIDE_USAGE)
                summary = side.summary()
                return self._side_notice(f"侧聊 {side.id} 打开中：{summary['attempts']} 次请求，已知用量 "
                                         f"{summary['prompt_tokens'] + summary['completion_tokens']} tokens，"
                                         f"未知 {summary['unknown']} 次。{SIDE_USAGE}")
            return self.side_ask(rest, op_id=op_id)
        side = self.side
        if side is None or side.ended:
            return self._side_notice("现在没有打开的侧聊。" + SIDE_USAGE)
        if command == "/side-stop":
            result = side.stop()
            if result["result"] != "stopped":
                self._side_notice("侧聊没有正在回答的问题。")
            return result
        if command == "/side-retry":
            return side.retry(op_id)
        return self.end_side()

    def side_ask(self, text, *, op_id=None):
        """Ask the open side chat, opening one first (its snapshot is fixed now)."""
        op_id = op_id or uuid4().hex
        from baseagent.agent.side import SideUnavailable
        with self._side_lock:
            side = self.side
            if side is None or side.ended:
                if self.side_factory is None:
                    return self._side_notice("这个对话没有侧聊功能。")
                try:
                    side = self.side_factory(self)
                except SideUnavailable as exc:
                    return self._side_notice(str(exc))
                except ERRORS as exc:
                    return self._side_notice(f"侧聊没有打开：{exc}")
                self.side = side
                view = side.view()
                self.side_events.publish("side_opened", side=side.id, origin=view["origin"], mode=view["mode"],
                                         turn=view["turn"], taken_at=view["taken_at"], notes=view["notes"],
                                         streams=view["streams"])
        return side.ask(op_id, text)

    def end_side(self):
        side = self.side
        if side is None or side.ended:
            return None
        return side.end()

    def _side_notice(self, text):
        self.side_events.publish("side_notice", side=self.side.id if self.side is not None else None, text=text)
        return {"result": "refused", "reason": text}

    def side_snapshot(self):
        return {"last_id": self.side_events.last_id, "side": self.side.view() if self.side is not None else None}

    def side_events_after(self, after_id):
        """Side events after an id, or one ``resync`` with the side panel's state (display only)."""
        items = self.side_events.after(after_id)
        if items is not None:
            return [item.to_dict() for item in items]
        snapshot = self.side_snapshot()
        return [{"id": snapshot["last_id"], "kind": "resync", "ts": time.time(), "data": {"snapshot": snapshot}}]

    def task_reference(self):
        """Unfinished tasks as the main agent's owners hold them now, READ ONLY (the side chat freezes it).

        Nothing is taken from the inbox, no job notice is consumed or marked, no worker is touched.
        """
        reference = {"read_at": time.time(), "workers": [], "jobs": [], "approvals": [], "inbox": []}
        if self.workers is not None:
            with self.workers._lock:
                records = list(self.workers.records.values())
            finished = [record for record in records if record.status not in ACTIVE][-5:]
            for record in [*[record for record in records if record.status in ACTIVE], *finished]:
                reference["workers"].append({"id": record.id, "status": record.status, "task": record.task,
                                             "allow_writes": record.allow_writes, "legacy": self.main_agent,
                                             "summary": (record.report or {}).get("summary")})
                if record.status == AWAITING and record.approval:
                    noun = "Worker" if self.main_agent else "subagent"
                    reference["approvals"].append({"who": f"{noun} {record.id}",
                                                   "name": record.approval.get("name")})
        if self.jobs is not None:
            for job in self.jobs.peek():
                if job["status"] in ("running", "unknown") or not job.get("notified"):
                    reference["jobs"].append(job)
        reference["inbox"] = [{"source": item.source, "mode": item.mode, "text": item.text}
                              for item in self.inbox.pending()]
        return reference

    def _report_stale_side(self):
        """A side chat open when an earlier process ended is over now; its usage stays recorded."""
        if not self.session_id or not hasattr(self.store, "side_close_stale"):
            return
        try:
            rows = self.store.side_close_stale(self.session_id, self.process_id)
        except ERRORS:
            return
        if not rows:
            return
        interrupted = [row for row in rows if row["status"] == "interrupted"]
        unknown = [row for row in rows if row["usage"] == "unknown"]
        if not interrupted and not unknown:
            return
        known = sum((row["total_tokens"] or 0) for row in rows if row["usage"] == "reported")
        self._say("err", f"上次进程里的侧聊已随进程结束（侧聊内容不保存）：共 {len(rows)} 次侧聊请求，已记录用量 {known} "
                         f"tokens，{len(unknown)} 次用量未知。未知不按 0 计，设了 --budget-cny 的那一轮仍按未知用量处理。")


def _is_queue(text):
    return text == QUEUE_COMMAND or text.startswith(QUEUE_COMMAND + " ")


def _ended(job):
    """/kill of a job that is no longer running: say so, it is not an error and nothing is killed."""
    code = f"，退出码 {job['exit_code']}" if job.get("exit_code") is not None else ""
    return f"任务 {job['job_id']} 已经结束（{job_status_word(job['status'])}{code}），没有再次停止。"


def _swallow(stream, text):
    """on_notice hook of TUI/Web sessions: pushes arrive as worker_* events, never in the display queue."""
    return True


def strip_attachments(content):
    """Show what the user typed: drop worker pushes the chat attached to the message."""
    if content.startswith(PUSH_HEADER) and f"\n{USER_HEADER}\n" in content:
        return content.split(f"\n{USER_HEADER}\n", 1)[1]
    if content.startswith(INBOX_HEADER):
        return content[len(INBOX_HEADER):].lstrip("\n")
    return content


__all__ = ["ANY", "ApprovalMismatch", "ChatSession", "exit_question", "strip_attachments"]

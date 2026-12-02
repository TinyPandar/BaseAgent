"""Main-agent replies shown while they arrive in continuous chat (docs/ui.md "流式回复").

Two parts, both display only:

``LiveReplyModel`` wraps the model of the main (or single) agent's turns. The kernel sees an ordinary
non-streaming model (``complete_with_control``); inside that call the wrapper streams from the real
model when it can, hands each piece of reply text to ``LiveReplies`` as it arrives, and returns the
assembled response exactly as the non-streaming call would. The kernel, its checkpoints and the
one-shot ``--stream`` path are unchanged; background workers never get the wrapper, so they never stream.

``LiveReplies`` turns those pieces into chat events: ``assistant_delta`` (attempt, offset, text) at most
every ``interval`` seconds while text arrives, and ``assistant_draft_end`` (attempt, outcome, text) when
the request ends. A draft becomes a reply only when the kernel commits the model's message, which it
never does for a cancelled or failed request. The committed reply then arrives as ``assistant_message``
carrying the same ``attempt``, so a frontend turns the draft it already shows into the reply instead of
showing it twice.

``InterruptedReplyMiddleware`` keeps what the user already saw of a reply that stopped before it was
complete (cancelled, interrupted, failed): it is added to the session's metadata as an *interrupted
record* when that model call ends, and the kernel's own save at the end of the turn writes it. A record
is never a message: the model never receives it, it is no final answer, and no tool call comes from it.
Chat history shows it in place, marked as interrupted, after a restart too.
"""

from __future__ import annotations

import hashlib
import json
import queue
import threading
import time

from baseagent.kernel.cancellation import Cancelled
from baseagent.middleware import AgentMiddleware

# Methods the kernel would use to stream by itself (one-shot --stream): hidden, so the kernel always
# makes one ordinary call and this wrapper alone decides how the reply is shown.
STREAM_METHODS = frozenset({"complete_stream", "complete_stream_with_control", "complete_stream_with_timeout",
                            "open_stream"})
INTERVAL = 0.1            # at most ten assistant_delta events per second for one reply
KEEP = 50                 # ended drafts remembered for matching their committed reply

REPLY, TOOL_CALLS, CANCELLED, FAILED = "reply", "tool_calls", "cancelled", "failed"
STOPPED = (CANCELLED, FAILED)
METADATA_KEY = "interrupted_replies"   # session metadata: what was shown of replies that stopped unfinished
KEEP_RECORDS = 200
UNSUPPORTED = ("这个模型接口没有流式输出：主 Agent 的回复会在生成完后整段出现（不是逐段到达）。"
               "供应商和 --stream 设置都没有改动。")


def stream_source(model):
    """What streams ``model``'s replies, or None. ``LazyModel.stream_source()`` answers for the adapter it
    builds without giving ``LazyModel`` itself stream methods (that would change one-shot ``--stream``)."""
    get = getattr(model, "stream_source", None)
    if callable(get):
        return get()
    if any(hasattr(model, name) for name in ("complete_stream_with_control", "complete_stream_with_timeout",
                                             "complete_stream")):
        return model
    return None


class LiveReplyModel:
    """The main turn's model: streams into ``live`` when the wrapped model can, else one whole reply."""

    def __init__(self, inner, live):
        self.inner, self.live = inner, live
        self._source = None
        self._probed = False

    def __getattr__(self, name):
        # Reservations, estimates and model metadata pass through; reserved requests stay whole.
        if name in STREAM_METHODS or name.startswith("__"):
            raise AttributeError(name)
        return getattr(self.inner, name)

    def complete(self, messages, tools=None):
        return self._call(messages, tools, cancellation=None, timeout=None)

    def complete_with_timeout(self, messages, tools=None, *, timeout=None):
        return self._call(messages, tools, cancellation=None, timeout=timeout)

    def complete_with_control(self, messages, tools=None, *, cancellation, timeout=None):
        return self._call(messages, tools, cancellation=cancellation, timeout=timeout)

    def _stream_source(self):
        if not self._probed:
            self._source, self._probed = stream_source(self.inner), True
        return self._source

    def _call(self, messages, tools, *, cancellation, timeout):
        if self._stream_source() is None:
            self.live.unsupported(UNSUPPORTED)
            return self._whole(messages, tools, cancellation, timeout)
        attempt = self.live.begin()
        outcome = FAILED
        generator = None
        try:
            generator = self._open(messages, tools, cancellation, timeout)
            while True:
                if cancellation is not None:
                    cancellation.check()
                try:
                    delta = next(generator)
                except StopIteration as finished:
                    response = finished.value
                    break
                payload = delta.to_dict() if hasattr(delta, "to_dict") else dict(delta)
                if payload.get("kind") == "content" and payload.get("delta"):
                    self.live.delta(attempt, payload["delta"])
            message = getattr(response, "message", response)
            outcome = TOOL_CALLS if isinstance(message, dict) and message.get("tool_calls") else REPLY
            return response
        except (KeyboardInterrupt, Cancelled):
            outcome = CANCELLED
            raise
        finally:
            # Closes the provider stream at once: a cancelled reply stops arriving (and generating).
            try:
                if generator is not None:
                    generator.close()
            finally:
                self.live.end(attempt, outcome)

    def _open(self, messages, tools, cancellation, timeout):
        inner = self._stream_source()
        if hasattr(inner, "open_stream"):
            # The OpenAI-compatible adapter: the same request the side chat streams. It keeps DeepSeek's
            # reasoning_content (the follow-up of a thinking-mode tool call needs it, as in a whole reply).
            # It is read on a helper thread, so an interrupt never waits for the provider's next chunk.
            return _drain(inner.open_stream(messages, tools, timeout=timeout, keep_reasoning=True), self.live,
                          cancellation)
        if cancellation is not None and hasattr(inner, "complete_stream_with_control"):
            return inner.complete_stream_with_control(messages, tools, cancellation=cancellation, timeout=timeout)
        if timeout is not None and hasattr(inner, "complete_stream_with_timeout"):
            return inner.complete_stream_with_timeout(messages, tools, timeout=max(0.001, timeout))
        if hasattr(inner, "complete_stream"):
            return inner.complete_stream(messages, tools)
        return inner.complete_stream_with_control(messages, tools, cancellation=_NEVER, timeout=timeout)

    def _whole(self, messages, tools, cancellation, timeout):
        """The kernel's own choice of call when nothing streams (same order as agent.execute_model)."""
        inner = self.inner
        if cancellation is not None and hasattr(inner, "complete_with_control"):
            return inner.complete_with_control(messages, tools, cancellation=cancellation, timeout=timeout)
        if timeout is not None and hasattr(inner, "complete_with_timeout"):
            return inner.complete_with_timeout(messages, tools, timeout=max(0.001, timeout))
        return inner.complete(messages, tools)


WAIT_STEP = 0.05   # the turn thread's longest wait between two looks for an interrupt or a cancellation


def _drain(stream, live, cancellation=None):
    """A ``ModelStream`` as a generator: its deltas, then its response; the connection is always closed.

    The stream is read on a helper thread and handed over through a queue. The turn thread therefore
    never sits inside a socket read: it waits at most ``WAIT_STEP`` at a time in Python code, where an
    interrupt (``ChatSession.interrupt``: Ctrl+C, F4, the stop button) or a cancellation lands at once,
    even while the provider sends nothing. Closing the connection (here and in ``live.abort()``) stops
    the provider's generation as well, but stopping the turn never depends on that close waking the
    read: on Linux and macOS closing a socket from another thread generally does not.
    After a stop the helper thread is left to end by itself; whatever it still reads is discarded.
    """
    handed = queue.Queue()
    stopped = threading.Event()

    def read():
        try:
            for delta in stream:
                if stopped.is_set():
                    return
                handed.put(("delta", delta))
            if not stopped.is_set():
                handed.put(("done", stream.response()))
        except BaseException as exc:  # noqa: BLE001 -- handed to the turn thread, which raises it
            handed.put(("error", exc))

    live.attach(stream)
    reader = threading.Thread(target=read, name="live-reply-reader", daemon=True)
    try:
        reader.start()
        while True:
            try:
                kind, value = handed.get(timeout=WAIT_STEP)
            except queue.Empty:
                if cancellation is not None:
                    cancellation.check()
                continue
            if kind == "delta":
                yield value
            elif kind == "done":
                return value
            else:
                raise value
    finally:
        stopped.set()
        live.detach(stream)
        try:
            stream.close()
        except Exception:  # noqa: BLE001 -- closing a dropped connection must not raise
            pass


class _Never:
    def check(self):
        return None


_NEVER = _Never()


class Draft:
    def __init__(self, attempt):
        self.attempt = attempt
        self.text = ""
        self.published = 0          # characters already sent as assistant_delta
        self.outcome = None         # None while the reply is arriving
        self.claimed = False        # matched to its committed assistant_message
        self.timer = None


class LiveReplies:
    """Drafts of the replies that are arriving, published as chat events. Thread-safe; display only."""

    def __init__(self, events, *, interval=None, clock=time.monotonic):
        self.events = events
        self.interval = INTERVAL if interval is None else interval
        self.clock = clock
        self._lock = threading.RLock()
        self._drafts = {}
        self._next = 0
        self._last = None
        self.notices = []           # callables(text): the session says a limitation once
        self._told = False
        self._stream = None         # the reply stream that is open (closable from another thread)

    # ----- the turn thread --------------------------------------------------------------
    def begin(self):
        with self._lock:
            self._next += 1
            draft = Draft(self._next)
            self._drafts[draft.attempt] = draft
            for old in [key for key, value in self._drafts.items() if value.outcome is not None][:-KEEP]:
                del self._drafts[old]
            return draft.attempt

    def delta(self, attempt, text):
        with self._lock:
            draft = self._drafts.get(attempt)
            if draft is None or draft.outcome is not None:
                return
            draft.text += text
            now = self.clock()
            if self._last is None or now - self._last >= self.interval:
                self._flush(draft, now)
            elif draft.timer is None:
                draft.timer = threading.Timer(max(0.0, self.interval - (now - self._last)), self._flush_later,
                                              args=(attempt,))
                draft.timer.daemon = True
                draft.timer.start()

    def end(self, attempt, outcome):
        with self._lock:
            draft = self._drafts.get(attempt)
            if draft is None or draft.outcome is not None:
                return
            self._flush(draft, self.clock())
            draft.outcome = outcome
            self.events.publish("assistant_draft_end", attempt=attempt, outcome=outcome, text=draft.text)

    def close_open(self, outcome=CANCELLED):
        """A turn stopped while a reply was arriving (for example Ctrl+C landing outside the model call)."""
        with self._lock:
            for attempt in [key for key, value in self._drafts.items() if value.outcome is None]:
                self.end(attempt, outcome)

    def attach(self, stream):
        with self._lock:
            self._stream = stream

    def detach(self, stream):
        with self._lock:
            if self._stream is stream:
                self._stream = None

    def abort(self):
        """Close the reply stream that is open (from any thread). Used together with the turn interrupt:
        a provider that sends nothing for a while would otherwise keep the turn thread in its read."""
        with self._lock:
            stream = self._stream
        if stream is not None:
            try:
                stream.close()
            except Exception:  # noqa: BLE001 -- closing a dropped connection must not raise
                pass
            return True
        return False

    def unsupported(self, text):
        """Say once per session that replies arrive whole; nothing about the model changes. The first
        explanation wins (main.py records its more specific one at start-up)."""
        with self._lock:
            if self._told:
                return
            self._told = True
            notices = list(self.notices)
        for notice in notices:
            notice(text)

    # ----- the chat session -------------------------------------------------------------
    def claim(self, text, outcome=REPLY):
        """The attempt whose ended draft is exactly this committed reply (latest first), or None."""
        if not isinstance(text, str) or not text:
            return None
        with self._lock:
            for draft in reversed(list(self._drafts.values())):
                if not draft.claimed and draft.outcome == outcome and draft.text == text:
                    draft.claimed = True
                    return draft.attempt
                if draft.outcome == outcome and draft.claimed:
                    break
        return None

    def mark(self):
        """The last attempt begun so far; ``stopped_since(mark)`` lists the later ones that stopped."""
        with self._lock:
            return self._next

    def stopped_since(self, mark):
        """(attempt, outcome, text) of drafts begun after ``mark`` that ended unfinished with text shown.
        All of a draft's text is published when it ends, so ``text`` is exactly what was shown."""
        with self._lock:
            return [(draft.attempt, draft.outcome, draft.text) for draft in self._drafts.values()
                    if draft.attempt > mark and draft.outcome in STOPPED and draft.text]

    def snapshot(self):
        """Replies still arriving (for a resync): attempt and the text published so far."""
        with self._lock:
            return [{"attempt": draft.attempt, "text": draft.text[:draft.published]}
                    for draft in self._drafts.values() if draft.outcome is None]

    # ----- internals ---------------------------------------------------------------------
    def _flush_later(self, attempt):
        with self._lock:
            draft = self._drafts.get(attempt)
            if draft is not None:
                draft.timer = None
                if draft.outcome is None:
                    self._flush(draft, self.clock())

    def _flush(self, draft, now):
        if draft.timer is not None:
            draft.timer.cancel()
            draft.timer = None
        if draft.published >= len(draft.text):
            return
        text, offset = draft.text[draft.published:], draft.published
        draft.published = len(draft.text)
        self._last = now
        self.events.publish("assistant_delta", attempt=draft.attempt, offset=offset, text=text)


# ----- interrupted records: what the user saw of a reply that stopped unfinished ------------------------
class InterruptedReplyMiddleware(AgentMiddleware):
    """Outermost around the main turn's model call (outside retries). When the call ends, every draft of it
    that stopped unfinished becomes an interrupted record in ``state.metadata``. Nothing is written here:
    the kernel saves the state when the turn stops (``run_stopped``), as it does for every turn."""

    def __init__(self, live):
        self.live = live

    def wrap_model_call(self, request, handler):
        state = request.state
        position = len(state.messages)
        mark = self.live.mark()
        try:
            return handler(request)
        finally:
            stopped = self.live.stopped_since(mark)
            if stopped:
                record_stopped(state, position, stopped)


def _digest(message):
    data = json.dumps(message, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()[:16]


def record_stopped(state, position, stopped):
    """Add interrupted records at ``position`` (the index the reply would have had). ``anchor`` names the
    message before it, so the record keeps its place when compaction rewrites earlier history."""
    anchor = _digest(state.messages[position - 1]) if 0 < position <= len(state.messages) else None
    records = list(state.metadata.get(METADATA_KEY) or ())
    for attempt, outcome, text in stopped:
        records.append({"turn_id": state.turn_id, "position": position, "anchor": anchor, "text": text,
                        "outcome": outcome, "at": time.time()})
    state.metadata[METADATA_KEY] = records[-KEEP_RECORDS:]


def placed_records(state):
    """[(index, record)]: each interrupted record with the message index it goes before (len = at the end)."""
    records = [record for record in state.metadata.get(METADATA_KEY) or () if isinstance(record, dict)
               and isinstance(record.get("text"), str)]
    if not records:
        return []
    digests = None
    placed = []
    for record in records:
        position = record.get("position") if type(record.get("position")) is int else len(state.messages)
        position = max(0, min(position, len(state.messages)))
        anchor = record.get("anchor")
        if anchor and not (position > 0 and _digest(state.messages[position - 1]) == anchor):
            if digests is None:
                digests = [_digest(message) for message in state.messages]
            found = [index for index, value in enumerate(digests) if value == anchor]
            if found:
                position = found[-1] + 1
        placed.append((position, record))
    return placed


__all__ = ["CANCELLED", "FAILED", "InterruptedReplyMiddleware", "LiveReplies", "LiveReplyModel", "METADATA_KEY",
           "REPLY", "TOOL_CALLS", "UNSUPPORTED", "placed_records", "stream_source"]

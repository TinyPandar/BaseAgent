"""Continuous chat shows the main agent's replies while they arrive (README plan/continuous-chat-streaming, AC01-AC10).

Offline only: scripted fake models whose stream stops at a ``Hold`` until the test releases it, and the
loopback ``FakeProvider`` behind the REAL OpenAI-compatible and Anthropic adapters. "Arriving" is checked
while the model is provably still generating (held mid-stream), never by timing.
"""

import asyncio
import contextlib
import io
import json
import os
import threading
import time
import unittest
from unittest.mock import patch

from chat_helpers import HAS_TEXTUAL, HAS_WEB, NO_TEXTUAL, NO_WEB, ChatTestCase, wait_until
from test_main_agent import WAIT, Gate, delegation, feed, tool_call

from baseagent import cli_chat
from baseagent.agent.interim import InterimAnswer
from baseagent.agent.state import RunStatus
from baseagent.chat import ChatSession, EventBuffer
from baseagent.chat.events import SIDE_KINDS
from baseagent.chat.live import METADATA_KEY, UNSUPPORTED, LiveReplies, LiveReplyModel, placed_records, record_stopped
from baseagent.chat.session import CANCELLING, INTERRUPTED_RECORD_HEADER
from baseagent.cli_chat import DRAFT_CANCELLED, DRAFT_FAILED, PromptLine
from baseagent.kernel.errors import TransientError
from baseagent.llm.response import ModelResponse, TokenUsage
from baseagent.llm.streaming import StreamDelta
from baseagent.main import main
from side_fakes import FakeProvider, Reply

if HAS_WEB:
    from fastapi.testclient import TestClient

    from baseagent.web.server import create_app
    from test_web import LOCAL, parse_sse
if HAS_TEXTUAL:
    from textual.widgets import Input, Static

    from baseagent.tui.app import ChatApp
    from test_tui import SIZE, until

ANTHROPIC_NOTE = "Anthropic 供应商暂不支持流式"
MODES = {"main agent": [], "single agent": ["--no-main-agent"]}


class Hold:
    """A point inside a streamed reply: the stream stops here (the model is still generating) until released."""

    def __init__(self):
        self.reached = threading.Event()
        self.opened = threading.Event()

    def release(self):
        self.opened.set()


class Plan:
    """One streamed reply. Steps: str (text piece), Hold, callable (runs inline), a tool call dict (streamed as a
    tool_call delta and part of the final message), or an exception (raised mid-stream, e.g. Ctrl+C)."""

    def __init__(self, *steps):
        self.steps = steps


class ChunkModel:
    """Main-turn replies stream from ``plans``; whole calls (workers, one-shot runs, --no-stream) use ``whole``."""

    def __init__(self, plans=(), whole=()):
        self.plans, self.whole = list(plans), list(whole)
        self.lock = threading.Lock()
        self.streamed, self.whole_calls, self.closed = [], [], []

    def complete_stream_with_control(self, messages, tools=None, *, cancellation, timeout=None):
        with self.lock:
            plan = self.plans[len(self.streamed)]
            self.streamed.append([dict(message) for message in messages])
        return self._stream(Plan(plan) if isinstance(plan, str) else plan, cancellation)

    def _stream(self, plan, cancellation):
        text, calls, index = "", [], 0
        try:
            for step in plan.steps:
                if isinstance(step, Hold):
                    step.reached.set()
                    deadline = time.monotonic() + WAIT
                    while not step.opened.wait(0.01):
                        cancellation.check()
                        if time.monotonic() > deadline:
                            raise AssertionError("hold was never released")
                elif isinstance(step, BaseException):
                    raise step
                elif callable(step):
                    step()
                elif isinstance(step, dict):
                    calls.append(step)
                    yield StreamDelta(kind="tool_call", index=index, delta=step["function"]["arguments"],
                                      call_id=step["id"], tool_index=len(calls) - 1,
                                      tool_name=step["function"]["name"])
                    index += 1
                else:
                    text += step
                    yield StreamDelta(kind="content", index=index, delta=step)
                    index += 1
            message = {"role": "assistant", "content": text or None}
            if calls:
                message["tool_calls"] = calls
            return ModelResponse(message, TokenUsage(10, 5, 15))
        finally:
            self.closed.append(plan)

    def complete_with_control(self, messages, tools=None, *, cancellation=None, timeout=None):
        with self.lock:
            reply = self.whole[len(self.whole_calls)]
            self.whole_calls.append([dict(message) for message in messages])
        if isinstance(reply, Gate):
            reply = reply.wait(cancellation)
        return reply


class StuckStream:
    """A provider stream stuck before its next piece, whose ``close()`` does NOT wake the thread reading it:
    what a blocked socket read does on Linux/macOS when another thread closes the connection."""

    def __init__(self, first):
        self.first = first
        self.closed = threading.Event()
        self.release = threading.Event()

    def __iter__(self):
        yield StreamDelta(kind="content", index=0, delta=self.first)
        self.release.wait(WAIT)                   # a C-level wait: an interrupt cannot land in here
        raise TransientError("model stream ended before completion")

    def response(self):
        raise AssertionError("a stuck stream never completes")

    def close(self):
        self.closed.set()                         # returns, but the reader stays where it is


class StuckModel:
    """The adapter shape the chat streams through (``open_stream``), with a stream that gets stuck."""

    def __init__(self):
        self.streams = []

    def stream_source(self):
        return self

    def open_stream(self, messages, tools=None, *, timeout=None, keep_reasoning=False):
        stream = StuckStream("partial before the stall")
        self.streams.append(stream)
        return stream

    def complete_with_control(self, messages, tools=None, *, cancellation=None, timeout=None):
        raise AssertionError("the chat streams; it never makes a whole call here")


class WholeModel:
    """A model without any streaming interface (AC05)."""

    def __init__(self, replies):
        self.replies = iter(replies)

    def complete_with_control(self, messages, tools=None, *, cancellation=None, timeout=None):
        return next(self.replies)


def ask(view):
    return None, True


def joined(deltas):
    """Rebuild each attempt's text from assistant_delta events by offset (as the frontends do)."""
    texts = {}
    for data in deltas:
        text = texts.get(data["attempt"], "")
        if data["offset"] + len(data["text"]) > len(text):
            texts[data["attempt"]] = text + data["text"][max(0, len(text) - data["offset"]):]
    return texts


class StreamingCase(ChatTestCase):
    def stored(self):
        return self.store().load("demo")

    def assistant_texts(self, state):
        return [message.get("content") for message in state.messages if message.get("role") == "assistant"]


# ----- the pieces --------------------------------------------------------------------------------------
class LiveRepliesTests(unittest.TestCase):
    def test_pieces_are_coalesced_but_never_held_back_until_the_end(self):
        events, now = EventBuffer(), [100.0]
        live = LiveReplies(events, interval=0.2, clock=lambda: now[0])
        attempt = live.begin()
        live.delta(attempt, "a")                      # the first piece goes out at once
        live.delta(attempt, "b")
        live.delta(attempt, "c")                      # within the interval: one later event, from a timer
        wait_until(lambda: len([item for item in events.after(0) if item.kind == "assistant_delta"]) == 2,
                   message="buffered text was never flushed while the reply was still arriving")
        deltas = [item.data for item in events.after(0) if item.kind == "assistant_delta"]
        self.assertEqual([(item["offset"], item["text"]) for item in deltas], [(0, "a"), (1, "bc")])
        self.assertEqual(live.snapshot(), [{"attempt": attempt, "text": "abc"}])
        live.end(attempt, "reply")
        (end,) = [item.data for item in events.after(0) if item.kind == "assistant_draft_end"]
        self.assertEqual((end["outcome"], end["text"]), ("reply", "abc"))
        self.assertEqual(live.snapshot(), [])

    def test_a_reply_matches_only_its_own_ended_draft_once(self):
        live = LiveReplies(EventBuffer())
        first = live.begin()
        live.delta(first, "hello")
        self.assertIsNone(live.claim("hello"))        # still arriving: nothing committed yet
        live.end(first, "reply")
        self.assertIsNone(live.claim("hello", "tool_calls"))
        self.assertIsNone(live.claim("other"))
        self.assertEqual(live.claim("hello"), first)
        self.assertIsNone(live.claim("hello"))        # once
        second = live.begin()
        live.delta(second, "part")
        live.end(second, "cancelled")
        self.assertIsNone(live.claim("part"))         # a cancelled draft never becomes a reply

    def test_the_kernel_sees_no_stream_methods_and_reservations_pass_through(self):
        class Inner(ChunkModel):
            def complete_reserved(self, *args, **kwargs):
                return "reserved"

        wrapped = LiveReplyModel(Inner(), LiveReplies(EventBuffer()))
        for name in ("complete_stream", "complete_stream_with_control", "complete_stream_with_timeout", "open_stream"):
            self.assertFalse(hasattr(wrapped, name), name)
        self.assertEqual(wrapped.complete_reserved(), "reserved")

    def test_the_cli_does_not_print_a_streamed_mid_turn_reply_twice_but_it_counts_as_shown(self):
        printed, live = [], LiveReplies(EventBuffer())
        session = ChatSession(run_turn=None, store=None, workspace=None, live=live,
                              printer=lambda stream, text: printed.append(text))
        session.prints_drafts = True
        attempt = live.begin()
        live.delta(attempt, "正在跑第一步。")
        live.end(attempt, "tool_calls")
        event_id, shown = session._publish_interim(InterimAnswer("t:c1", "正在跑第一步。"))
        self.assertTrue(shown)
        self.assertEqual(printed, [])
        (message,) = [item.data for item in session.events.after(0) if item.kind == "assistant_message"]
        self.assertEqual((message["attempt"], message["interim"]), (attempt, True))
        # Not streamed (no matching draft): printed as before.
        _, shown = session._publish_interim(InterimAnswer("t:c2", "另一段"))
        self.assertEqual((shown, printed), (True, ["另一段"]))

    def test_the_terminal_prompt_steps_aside_while_a_reply_arrives(self):
        out = io.StringIO()
        line = PromptLine(out, live=True, line_buffer=lambda: "ty")
        line._prompt = "> "                           # input() is showing the prompt with "ty" typed
        line.stream("Hel")
        self.assertFalse(line.try_print("out", "a worker push"))   # queued for later, not mixed in
        line.emit(out, "a line from another thread")
        line.stream("lo")
        line.stream("\n")
        line.stream_done()
        self.assertEqual(out.getvalue(), "\r\x1b[KHel\na line from another thread\nlo\n> ty")


# ----- AC01 / AC08 / AC04: CLI --------------------------------------------------------------------------
class CliTests(StreamingCase):
    def cli(self, argv, model, inputs):
        out, err = io.StringIO(), io.StringIO()
        self.out = out
        with patch("builtins.input", side_effect=feed(inputs)), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = main(["--root", str(self.root), "--db", str(self.db), "--session", "demo", *argv],
                        model_factory=lambda args: model)
        self.assertEqual(code, 0)
        return out.getvalue(), err.getvalue()

    def test_ac01_ac08_the_reply_is_on_screen_before_the_model_finishes(self):
        for mode, argv in MODES.items():
            with self.subTest(mode):
                self.setUp()
                seen = []

                def peek():
                    # The model is still generating: wait for the first piece to reach the screen.
                    wait_until(lambda: "Hello " in self.out.getvalue(), message="first piece never printed")
                    seen.append(self.out.getvalue())

                model = ChunkModel([Plan("Hello ", peek, "wor", "ld")])
                stdout, _ = self.cli(argv, model, ["hi", "/exit"])
                self.assertIn("Hello ", seen[0])
                self.assertNotIn("world", seen[0])
                self.assertEqual(stdout.count("Hello world"), 1)            # arrived, never replayed whole
                self.assertIn("Hello world\n", stdout)
                state = self.stored()
                self.assertEqual((state.status, state.final_answer), (RunStatus.COMPLETED, "Hello world"))
                self.assertEqual(len(model.streamed), 1)
                self.assertIsNone(state.metadata.get("stream_config"))     # nothing about streaming saved
                self.assertIsNone(state.metadata.get(METADATA_KEY))         # a complete reply leaves no record

    def test_ac04_ctrl_c_mid_stream_keeps_an_interrupted_record_runs_no_tool_and_the_chat_goes_on(self):
        for mode, argv in MODES.items():
            with self.subTest(mode):
                self.setUp()
                planned = tool_call("x1", "delegate_task" if not argv else "read_file",
                                    {"task": "read"} if not argv else {"path": "README.md"})
                model = ChunkModel([Plan("part of an answer", planned, KeyboardInterrupt()),
                                    "the interrupted turn, resumed", "second answer"])
                stdout, stderr = self.cli(argv, model, ["first", "next", "/exit"])
                self.assertIn("part of an answer", stdout)
                self.assertIn(DRAFT_CANCELLED, stderr)
                self.assertIn("Turn cancelled", stderr)
                state = self.stored()
                self.assertEqual((state.status, state.final_answer), (RunStatus.COMPLETED, "second answer"))
                self.assertNotIn("part of an answer", self.assistant_texts(state))
                calls = [item["id"] for message in state.messages for item in message.get("tool_calls") or []]
                self.assertNotIn("x1", calls)                              # never committed, so never run
                self.assertEqual(model.whole_calls, [])                    # no worker was ever started
                self.assertEqual(len(model.closed), 3)                     # the cancelled stream was closed

    def test_ac04_threaded_terminal_ctrl_c_cancels_the_reply_that_is_arriving(self):
        hold = Hold()
        model = ChunkModel([Plan("partial", hold), "resumed", "after"])
        session = self.session(["--session", "demo", "--no-main-agent"], model)
        out, err = io.StringIO(), io.StringIO()

        def ctrl_c(prompt):
            wait_until(hold.reached.is_set, message="the reply never started")
            wait_until(lambda: "partial" in out.getvalue(), message="the partial reply was never printed")
            raise KeyboardInterrupt

        def after_cancel(prompt):
            wait_until(lambda: not session.busy, message="the turn did not stop")
            return "next"

        def done(prompt):
            wait_until(lambda: not session.busy, message="the next turn did not finish")
            return "/exit"

        with patch("builtins.input", side_effect=feed(["hi", ctrl_c, after_cancel, done])):
            cli_chat.run_chat(session=session, out=out, err=err, concurrent=True, live=False)
        self.assertIn("partial\n", out.getvalue())
        self.assertIn(DRAFT_CANCELLED, err.getvalue())
        ends = self.events(session, "assistant_draft_end")
        self.assertEqual(ends[0]["outcome"], "cancelled")
        self.assertFalse(hold.opened.is_set())                            # stopped while still generating
        state = self.stored()
        self.assertEqual((state.status, state.final_answer), (RunStatus.COMPLETED, "after"))
        self.assertNotIn("partial", self.assistant_texts(state))


# ----- AC02 / AC04 / AC09: TUI --------------------------------------------------------------------------
@unittest.skipUnless(HAS_TEXTUAL, NO_TEXTUAL)
class TuiTests(StreamingCase):
    def run_app(self, session, script):
        async def drive():
            app = ChatApp(session, poll=0.02)
            async with app.run_test(size=SIZE) as pilot:
                await script(app, pilot)
        asyncio.run(drive())

    def texts(self, app, kind=None):
        return [text for entry_kind, text in app.entries if kind is None or entry_kind == kind]

    async def type(self, app, pilot, text):
        field = app.query_one("#input", Input)
        field.focus()
        field.value = text
        await pilot.press("enter")

    def test_ac02_ac08_the_reply_arrives_in_the_live_area_then_joins_the_transcript_once(self):
        for mode, argv in MODES.items():
            with self.subTest(mode):
                self.setUp()
                hold = Hold()
                model = ChunkModel([Plan("Hel", hold, "lo there")])
                session = self.session(["--session", "demo", *argv], model, ui="tui")

                async def script(app, pilot):
                    await self.type(app, pilot, "hi")
                    await until(pilot, lambda: hold.reached.is_set() and "Hel" in "".join(app.live.values()))
                    self.assertIn("Hel", str(app.query_one("#live", Static).render()))
                    self.assertNotIn("Hello there", self.texts(app, "assistant"))
                    self.assertTrue(session.busy)
                    hold.release()
                    await until(pilot, lambda: "Hello there" in self.texts(app, "assistant"))
                    await until(pilot, lambda: not session.busy)
                    await pilot.pause(0.1)
                    self.assertEqual(self.texts(app, "assistant").count("Hello there"), 1)
                    self.assertEqual(app.live, {})

                self.run_app(session, script)
                self.assertEqual(self.stored().final_answer, "Hello there")

    def test_ac04_f4_stops_the_reply_it_is_kept_as_interrupted_and_the_next_message_works(self):
        hold = Hold()
        model = ChunkModel([Plan("half a reply", tool_call("x1", "read_file", {"path": "README.md"}), hold),
                            "resumed", "fine"])
        session = self.session(["--session", "demo", "--no-main-agent"], model, ui="tui")

        async def script(app, pilot):
            await self.type(app, pilot, "hi")
            await until(pilot, lambda: hold.reached.is_set() and app.live)
            await pilot.press("f4")
            await until(pilot, lambda: "half a reply（已中断，未完成）" in self.texts(app, "stopped"))
            await until(pilot, lambda: CANCELLING in self.texts(app, "warn"))
            self.assertFalse([text for text in self.texts(app) if "不会保存" in text])
            await until(pilot, lambda: not session.busy)
            self.assertEqual(self.stored().status, RunStatus.INTERRUPTED)
            self.assertNotIn("tool", [kind for kind, _ in app.entries])      # no tool call came from it
            await self.type(app, pilot, "again")
            await until(pilot, lambda: "fine" in self.texts(app, "assistant"))
            # The draft joins the transcript when it ends, a moment before the kernel saves the turn.
            await until(pilot, lambda: not session.busy)

        self.run_app(session, script)
        state = self.stored()
        self.assertEqual((state.status, state.final_answer), (RunStatus.COMPLETED, "fine"))
        self.assertNotIn("half a reply", self.assistant_texts(state))
        self.assertFalse(hold.opened.is_set())

    def test_the_interrupted_record_is_shown_marked_after_reopening(self):
        hold = Hold()
        session = self.session(["--session", "demo", "--no-main-agent"], ChunkModel([Plan("shown then stopped", hold)]),
                               ui="tui")
        session.open()
        session.send("hi")
        wait_until(lambda: hold.reached.is_set() and self.events(session, "assistant_delta"))
        session.cancel_turn()
        wait_until(lambda: not session.busy, message="the turn did not stop")
        reopened = self.session(["--session", "demo", "--no-main-agent"], ChunkModel(), ui="tui")

        async def script(app, pilot):
            await until(pilot, lambda: "shown then stopped（已中断，未完成）" in self.texts(app, "stopped"))
            self.assertNotIn("shown then stopped", self.texts(app, "assistant"))   # not shown as a reply

        self.run_app(reopened, script)

    def test_ac09_tool_calls_and_results_show_before_the_turn_ends(self):
        hold = Hold()
        model = ChunkModel([Plan("Let me read it.", tool_call("r1", "read_file", {"path": "README.md"})),
                            Plan("Read: ", hold, "done")])
        session = self.session(["--session", "demo", "--no-main-agent"], model, ui="tui")

        async def script(app, pilot):
            await self.type(app, pilot, "read README")
            await until(pilot, lambda: hold.reached.is_set() and app.live)
            tools = self.texts(app, "tool")
            self.assertTrue(any("→ read_file" in text for text in tools), tools)
            self.assertTrue(any("← read_file ok" in text for text in tools), tools)
            self.assertIn("Let me read it.（随后调用工具）", self.texts(app, "assistant"))
            self.assertTrue(session.busy)
            hold.release()
            await until(pilot, lambda: "Read: done" in self.texts(app, "assistant"))

        self.run_app(session, script)


# ----- AC03 / AC04 / AC08 / AC09 / AC07 (job_wait): Web ------------------------------------------------
@unittest.skipUnless(HAS_WEB, NO_WEB)
class WebTests(StreamingCase):
    def client(self, session):
        session.open()
        return TestClient(create_app(session), base_url=LOCAL)

    def stream(self, client, last=None):
        return parse_sse(client.get("/events", params={"wait": 0},
                                    headers={"Last-Event-ID": last} if last else {}).text)

    def test_ac03_ac08_the_page_gets_arriving_pieces_not_a_finished_reply_cut_up(self):
        for mode, argv in MODES.items():
            with self.subTest(mode):
                self.setUp()
                hold = Hold()
                model = ChunkModel([Plan("Hel", hold, "lo, ", "web")])
                session = self.session(["--session", "demo", *argv], model, ui="web")
                client = self.client(session)
                self.assertEqual(client.post("/messages", json={"text": "hi"}).json(), {"result": "sent"})
                wait_until(lambda: hold.reached.is_set() and self.events(session, "assistant_delta"))
                during = [event for _, event in self.stream(client, session.events.cursor(0))]
                kinds = [event["kind"] for event in during]
                self.assertIn("assistant_delta", kinds)
                self.assertNotIn("assistant_message", kinds)                # the reply is not finished yet
                self.assertEqual(joined(event["data"] for event in during if event["kind"] == "assistant_delta"),
                                 {1: "Hel"})
                # A page that connects now gets the arriving reply in its snapshot.
                (resync,) = [event for _, event in self.stream(client) if event["kind"] == "resync"]
                self.assertEqual(resync["data"]["snapshot"]["live"], [{"attempt": 1, "text": "Hel"}])
                hold.release()
                self.idle(session)
                events = [event for _, event in self.stream(client, session.events.cursor(0))]
                deltas = [event for event in events if event["kind"] == "assistant_delta"]
                (end,) = [event for event in events if event["kind"] == "assistant_draft_end"]
                (message,) = [event for event in events if event["kind"] == "assistant_message"]
                self.assertEqual(joined(event["data"] for event in deltas), {1: "Hello, web"})
                self.assertEqual((end["data"]["outcome"], end["data"]["text"]), ("reply", "Hello, web"))
                self.assertEqual((message["data"]["text"], message["data"]["attempt"]), ("Hello, web", 1))
                self.assertLess(deltas[0]["id"], end["id"])
                self.assertLess(end["id"], message["id"])
                self.assertEqual(self.stored().final_answer, "Hello, web")

    def test_ac04_the_stop_button_cancels_mid_stream_and_the_chat_continues(self):
        hold = Hold()
        model = ChunkModel([Plan("stopped mid-way", hold), "resumed", "carried on"])
        session = self.session(["--session", "demo"], model, ui="web")
        client = self.client(session)
        self.assertEqual(client.post("/interrupt", json={}).status_code, 409)     # nothing to stop yet
        client.post("/messages", json={"text": "hi"})
        wait_until(lambda: hold.reached.is_set())
        response = client.post("/interrupt", json={})
        self.assertEqual((response.status_code, response.json()), (200, {"result": "interrupting"}))
        wait_until(lambda: not session.busy, message="the turn did not stop")
        self.assertEqual(self.events(session, "assistant_draft_end")[0]["outcome"], "cancelled")
        self.assertFalse([item for item in self.events(session, "assistant_message") if item["text"] == "stopped mid-way"])
        # What the user is told: not a reply, no tool call, but what was shown stays (never "not saved").
        notices = [item["text"] for item in self.events(session, "notice")]
        self.assertIn(CANCELLING, notices)
        self.assertIn("已中断、未完成", CANCELLING)
        page = client.get("/").text
        self.assertFalse([text for text in notices if "不会保存" in text])
        self.assertNotIn("不会保存", page)
        self.assertIn("已中断、未完成", page)
        self.assertEqual(self.stored().status, RunStatus.INTERRUPTED)
        self.assertEqual(model.whole_calls, [])
        client.post("/messages", json={"text": "again"})
        self.idle(session)
        state = self.stored()
        self.assertEqual((state.status, state.final_answer), (RunStatus.COMPLETED, "carried on"))
        self.assertNotIn("stopped mid-way", self.assistant_texts(state))                # never a message or a reply
        self.assertTrue(all("stopped mid-way" not in json.dumps(seen, ensure_ascii=False) for seen in model.streamed))
        # A page of a new server process on this session gets it in place, marked as interrupted.
        reopened = self.client(self.session(["--session", "demo"], ChunkModel(), ui="web"))
        (resync,) = [event for _, event in self.stream(reopened) if event["kind"] == "resync"]
        history = [(item["role"], item["text"], item.get("interrupted", False))
                   for item in resync["data"]["snapshot"]["history"]]
        self.assertEqual(history, [("user", "hi", False), ("assistant", "stopped mid-way", True),
                                   ("assistant", "resumed", False), ("user", "again", False),
                                   ("assistant", "carried on", False)])

    def test_ac09_ac08_a_delegation_shows_its_tool_events_before_the_main_reply_ends(self):
        hold, gate = Hold(), Gate({"content": "worker report"})
        self.gates = [gate]
        model = ChunkModel([Plan("我派一个 worker 去看。", delegation("d1", "look")), Plan("已派出，", hold, "稍等。")],
                           whole=[gate])
        session = self.session(["--session", "demo"], model, ui="web")
        client = self.client(session)
        client.post("/messages", json={"text": "看看仓库"})
        wait_until(lambda: hold.reached.is_set())
        events = [event for _, event in self.stream(client, session.events.cursor(0))]
        (narration,) = [event for event in events if event["kind"] == "assistant_draft_end"]
        (call,) = [event for event in events if event["kind"] == "tool_call"]
        (result,) = [event for event in events if event["kind"] == "tool_result"]
        self.assertEqual((narration["data"]["outcome"], call["data"]["name"]), ("tool_calls", "delegate_task"))
        self.assertLess(narration["id"], call["id"])
        self.assertLess(call["id"], result["id"])
        self.assertTrue(session.busy)
        wait_until(gate.entered.is_set, message="the worker never started")
        self.assertEqual((len(model.streamed), len(model.whole_calls)), (2, 1))   # the worker's call was whole
        hold.release()
        gate.release()
        self.idle(session)
        self.assertEqual(self.stored().final_answer, "已派出，稍等。")

    def test_ac07_main_line_and_side_chat_events_never_mix(self):
        hold = Hold()
        model = ChunkModel([Plan("main ", hold, "reply")])
        session = self.session(["--session", "demo"], model, ui="web")
        client = self.client(session)
        client.post("/messages", json={"text": "hi"})
        wait_until(lambda: hold.reached.is_set() and self.events(session, "assistant_delta"))
        side = [event for _, event in parse_sse(client.get("/side/events", params={"wait": 0}).text)]
        self.assertEqual([event["kind"] for event in side], ["resync"])
        with self.assertRaises(ValueError):
            session.side_events.publish("assistant_delta", attempt=1, offset=0, text="x")
        hold.release()
        self.idle(session)
        main_kinds = {event["kind"] for _, event in self.stream(client, session.events.cursor(0))}
        self.assertFalse(main_kinds & set(SIDE_KINDS) - {"resync"})


# ----- AC07: job_wait's "shown before waiting again" with a streamed reply ------------------------------
if HAS_WEB:
    from test_job_wait_chat import ARGS, JobWaitChatCase

    class StreamedScript:
        """``Script`` replies, streamed in two pieces (the job_wait chat script, unchanged otherwise)."""

        def __init__(self, script):
            self.script, self.seen = script, script.seen

        def complete_stream_with_control(self, messages, tools=None, *, cancellation, timeout=None):
            reply = self.script.complete(messages, tools)
            return self._stream(dict(reply.message if isinstance(reply, ModelResponse) else reply))

        def _stream(self, reply):
            content = reply.get("content") or ""
            middle = len(content) // 2
            for index, piece in enumerate(item for item in (content[:middle], content[middle:]) if item):
                yield StreamDelta(kind="content", index=index, delta=piece)
            return ModelResponse({**reply, "role": "assistant"}, TokenUsage(1, 1, 2))

    class JobWaitStreamingTests(JobWaitChatCase):
        def test_ac07_streamed_pieces_do_not_count_as_shown_only_the_confirmed_reply_does(self):
            model = StreamedScript(self.single())
            session = self.live([*ARGS, "--no-main-agent"], model, "web")
            session.open()
            client = TestClient(create_app(session), base_url=LOCAL)
            client.post("/messages", json={"text": "跑起来"})
            wait_until(lambda: self.phase() == "waiting")
            self.assertEqual(client.post("/messages", json={"text": "到哪了？"}).json(), {"result": "queued"})
            wait_until(lambda: len(model.seen) == 3 and self.phase() == "showing_answer",
                       message="answer never published")
            events = parse_sse(client.get("/events", params={"wait": 0},
                                          headers={"Last-Event-ID": session.events.cursor(0)}).text)
            deltas = [event["data"] for _, event in events if event["kind"] == "assistant_delta"]
            (shown_id, interim), = [(sse, event) for sse, event in events
                                    if event["kind"] == "assistant_message" and event["data"].get("interim")]
            self.assertEqual(joined(deltas)[interim["data"]["attempt"]], "正在跑第一步。")
            time.sleep(0.4)
            self.assertEqual(self.phase(), "showing_answer")       # pieces on the wire are not "seen"
            client.post("/shown", json={"ids": [shown_id]})
            wait_until(lambda: self.phase() == "waiting", message="confirmation did not start the wait")
            self.process.open()
            self.idle(session)
            self.check_path(model, session, "到哪了？")


# ----- AC05: paths that do not stream -------------------------------------------------------------------
class UnsupportedTests(StreamingCase):
    def test_ac05_a_model_without_streaming_answers_whole_and_says_so_once(self):
        session = self.session(["--session", "demo"], WholeModel([{"content": "whole one"}, {"content": "whole two"}]))
        session.start()
        session.turn("hi", ask)
        session.turn("again", ask)
        notes = [item["text"] for item in self.events(session, "notice")]
        self.assertEqual(notes.count(UNSUPPORTED), 1)
        self.assertEqual(self.events(session, "assistant_delta"), [])
        self.assertEqual([item["text"] for item in self.events(session, "assistant_message")], ["whole one", "whole two"])
        self.assertIsNone(self.stored().metadata.get("stream_config"))

    def test_ac05_no_stream_turns_it_off_and_says_so(self):
        model = ChunkModel(whole=[{"content": "whole"}])
        session = self.session(["--session", "demo", "--no-stream"], model)
        session.start()
        session.turn("hi", ask)
        self.assertEqual(model.streamed, [])
        self.assertTrue(any("--no-stream" in item["text"] for item in self.events(session, "notice")))
        self.assertEqual(self.events(session, "assistant_message")[0]["text"], "whole")

    def test_ac05_stream_with_anthropic_is_still_refused(self):
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            main(["--root", str(self.root), "--db", str(self.db), "--provider", "anthropic", "--stream"],
                 model_factory=lambda args: ChunkModel())
        self.assertIn("--stream is not supported with --provider anthropic", err.getvalue())


# ----- follow-up: what was shown of an unfinished reply stays, marked as interrupted ---------------------
class InterruptedRecordTests(StreamingCase):
    """A reply that stopped unfinished (cancelled, interrupted, failed) keeps the text the user saw, saved in the
    session and marked as interrupted. It is never a final answer, never a message the model receives, and no
    tool call comes from it."""

    def cli(self, model, inputs, *argv):
        out, err = io.StringIO(), io.StringIO()
        with patch("builtins.input", side_effect=feed(inputs)), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = main(["--root", str(self.root), "--db", str(self.db), "--session", "demo", "--no-main-agent",
                         *argv], model_factory=lambda args: model)
        self.assertEqual(code, 0)
        return out.getvalue(), err.getvalue()

    def records(self):
        return [(record["text"], record["outcome"]) for record in self.stored().metadata.get(METADATA_KEY) or ()]

    def history(self):
        session = self.session(["--session", "demo", "--no-main-agent"], ChunkModel())
        return [(item["role"], item["text"], item.get("interrupted", False), item.get("outcome"))
                for item in session.history()]

    def never_sent(self, model, text):
        return all(text not in json.dumps(seen, ensure_ascii=False) for seen in model.streamed + model.whole_calls)

    def test_cancelled_text_is_kept_across_a_restart_and_is_never_a_reply_or_a_tool_call(self):
        planned = tool_call("x1", "read_file", {"path": "README.md"})
        first = ChunkModel([Plan("half of the answer", planned, KeyboardInterrupt())])
        stdout, stderr = self.cli(first, ["explain", "/exit"])
        self.assertIn("half of the answer", stdout)
        self.assertIn(DRAFT_CANCELLED, stderr)
        state = self.stored()
        self.assertEqual((state.status, state.final_answer), (RunStatus.INTERRUPTED, None))
        self.assertEqual(self.records(), [("half of the answer", "cancelled")])
        self.assertNotIn("half of the answer", self.assistant_texts(state))     # a record, not a message
        # Another process opens the same session: the CLI shows it again, marked.
        reopened = ChunkModel()
        stdout, stderr = self.cli(reopened, ["/exit"])
        self.assertIn("half of the answer", stdout)
        self.assertIn(INTERRUPTED_RECORD_HEADER, stderr)
        self.assertEqual(reopened.streamed, [])
        # Going on: the model never receives it, no tool call came from it, the record stays.
        later = ChunkModel(["the resumed answer", "next answer"])
        self.cli(later, ["go on", "/exit"])
        state = self.stored()
        self.assertEqual((state.status, state.final_answer), (RunStatus.COMPLETED, "next answer"))
        self.assertTrue(self.never_sent(later, "half of the answer"))
        self.assertNotIn("x1", [item["id"] for message in state.messages for item in message.get("tool_calls") or []])
        self.assertEqual(self.records(), [("half of the answer", "cancelled")])
        self.assertEqual(self.history(), [("user", "explain", False, None),
                                          ("assistant", "half of the answer", True, "cancelled"),
                                          ("assistant", "the resumed answer", False, None),
                                          ("user", "go on", False, None),
                                          ("assistant", "next answer", False, None)])

    def test_a_one_shot_resume_keeps_the_record_in_its_place(self):
        self.cli(ChunkModel([Plan("partial", KeyboardInterrupt())]), ["hi", "/exit"])
        resume = ChunkModel(whole=[{"content": "finished by --resume"}])
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = main(["--root", str(self.root), "--db", str(self.db), "--session", "demo", "--resume"],
                        model_factory=lambda args: resume)
        self.assertEqual(code, 0)
        self.assertEqual(resume.streamed, [])                                  # one-shot: still not streamed
        self.assertTrue(self.never_sent(resume, "partial"))
        self.assertEqual(self.stored().final_answer, "finished by --resume")
        self.assertEqual(self.history(), [("user", "hi", False, None), ("assistant", "partial", True, "cancelled"),
                                          ("assistant", "finished by --resume", False, None)])

    def test_a_stream_that_breaks_and_is_retried_keeps_the_broken_part_before_the_reply(self):
        model = ChunkModel([Plan("dropp", TransientError("connection dropped")), "complete answer"])
        stdout, stderr = self.cli(model, ["hi", "/exit"], "--model-retries", "1")
        self.assertIn("dropp\n", stdout)
        self.assertIn(DRAFT_FAILED, stderr)
        self.assertEqual(self.stored().final_answer, "complete answer")      # the success path is unchanged
        self.assertEqual(self.records(), [("dropp", "failed")])
        self.assertEqual(self.history(), [("user", "hi", False, None), ("assistant", "dropp", True, "failed"),
                                          ("assistant", "complete answer", False, None)])

    def test_a_record_keeps_its_place_when_earlier_history_is_rewritten(self):
        from types import SimpleNamespace
        state = SimpleNamespace(turn_id="t2", metadata={}, messages=[
            {"role": "system", "content": "s"}, {"role": "user", "content": "one"},
            {"role": "assistant", "content": "first"}, {"role": "user", "content": "two"}])
        record_stopped(state, 4, [(1, "cancelled", "part")])
        state.messages.append({"role": "assistant", "content": "second"})
        self.assertEqual([index for index, _ in placed_records(state)], [4])
        state.messages[1:3] = [{"role": "system", "content": "summary of one/first"}]   # compaction
        self.assertEqual([index for index, _ in placed_records(state)], [3])  # still right after "two"


# ----- AC01 / AC04 / AC05 through the real adapters and a loopback provider -----------------------------
class ProviderTests(StreamingCase):
    VARIABLES = ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL", "BASEAGENT_LLM_API_KEY",
                 "BASEAGENT_LLM_BASE_URL", "BASEAGENT_LLM_MODEL", "BASEAGENT_LLM_PROVIDER",
                 "BASEAGENT_LLM_EXTRA_BODY", "DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "DEEPSEEK_MODEL",
                 "OPENAI_API_KEY")

    def chat(self, kind, replies):
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for name in self.VARIABLES:
            os.environ.pop(name, None)
        provider = FakeProvider(kind, lambda number, body: replies[number - 1])
        self.addCleanup(provider.close)
        if kind == "anthropic":
            os.environ.update(ANTHROPIC_API_KEY="fake-anthropic-key", ANTHROPIC_BASE_URL=provider.url)
            flags = ["--provider", "anthropic"]
        else:
            os.environ.update(BASEAGENT_LLM_API_KEY="fake-key", BASEAGENT_LLM_BASE_URL=provider.url + "/v1",
                              BASEAGENT_LLM_MODEL="fake-model")
            flags = ["--provider", "openai-compatible"]
        captured = {}

        def capture(session, **options):
            captured["session"] = session
            return 0

        with patch("baseagent.cli_chat.run_chat", capture), contextlib.redirect_stdout(io.StringIO()):
            code = main(["--root", str(self.root), "--db", str(self.db), "--session", "demo", "--no-main-agent",
                         *flags])                                          # no model_factory: the real adapter
        self.assertEqual(code, 0)
        session = captured["session"]
        session.open()
        self.addCleanup(lambda: session.exit(force=True, why="test end"))
        return provider, session

    def test_ac01_the_openai_compatible_adapter_streams_the_chat_reply(self):
        piece = threading.Event()
        provider, session = self.chat("openai", [Reply(chunks=["Hel", piece, "lo"])])
        self.assertEqual(session.send("hi"), "sent")
        wait_until(lambda: joined(self.events(session, "assistant_delta")).get(1) == "Hel",
                   message="the first piece never arrived")
        self.assertTrue(session.busy)                                     # the provider is still sending
        self.assertEqual(self.events(session, "assistant_message"), [])
        piece.set()
        self.idle(session)
        (message,) = self.events(session, "assistant_message")
        self.assertEqual((message["text"], message["attempt"]), ("Hello", 1))
        self.assertTrue(provider.accepted[0]["stream"])

    def test_ac04_stopping_does_not_wait_for_the_providers_next_piece(self):
        never = threading.Event()
        self.addCleanup(never.set)
        provider, session = self.chat("openai", [Reply(chunks=["partial", never, "rest"]), Reply("after")])
        session.send("hi")
        wait_until(lambda: self.events(session, "assistant_delta"), message="nothing arrived")
        # Let the turn thread settle into its read of the next piece (blocked in the socket, not in Python code:
        # an interrupt alone would only land when that piece came, which here is never).
        time.sleep(0.5)
        self.assertTrue(session.cancel_turn())
        # The provider is still holding its next piece: the stream is closed rather than read to the end. Without
        # that the turn would only stop when the HTTP read times out (about 20 s here).
        wait_until(lambda: not session.busy, timeout=5, message="the turn waited for the provider")
        self.assertFalse(never.is_set())
        self.assertEqual(self.events(session, "assistant_draft_end")[0]["outcome"], "cancelled")
        state = self.stored()
        self.assertEqual(state.status, RunStatus.INTERRUPTED)
        self.assertNotIn("partial", self.assistant_texts(state))

    def test_ac04_stopping_does_not_depend_on_close_waking_the_blocked_read(self):
        """The same guarantee on every platform: the stop must not rely on closing the connection waking the
        thread that reads it (Windows does, Linux/macOS generally do not)."""
        model = StuckModel()
        session = self.session(["--session", "demo", "--no-main-agent"], model, ui="web")
        self.addCleanup(lambda: [stream.release.set() for stream in model.streams])
        session.open()
        self.assertEqual(session.send("hi"), "sent")
        wait_until(lambda: self.events(session, "assistant_delta"), message="nothing arrived")
        time.sleep(0.3)                                                    # the read is now stuck
        started = time.monotonic()
        self.assertTrue(session.cancel_turn())
        wait_until(lambda: not session.busy, timeout=2, message="the turn waited for the stuck read")
        self.assertLess(time.monotonic() - started, 2)
        self.assertFalse(model.streams[0].release.is_set())               # stopped while still stuck
        self.assertTrue(model.streams[0].closed.is_set())                 # and the connection was closed
        state = self.stored()
        self.assertEqual(state.status, RunStatus.INTERRUPTED)
        self.assertEqual([(record["text"], record["outcome"]) for record in state.metadata[METADATA_KEY]],
                         [("partial before the stall", "cancelled")])
        self.assertNotIn("partial before the stall", self.assistant_texts(state))

    def test_ac05_anthropic_answers_whole_and_says_why(self):
        provider, session = self.chat("anthropic", [Reply("a whole answer")])
        session.send("hi")
        self.idle(session)
        self.assertEqual([item["text"] for item in self.events(session, "assistant_message")], ["a whole answer"])
        self.assertEqual(self.events(session, "assistant_delta"), [])
        notes = [item["text"] for item in self.events(session, "notice")]
        self.assertEqual(len([text for text in notes if ANTHROPIC_NOTE in text]), 1)
        self.assertNotIn(UNSUPPORTED, notes)
        self.assertNotIn("stream", provider.accepted[0])
        self.assertIsNone(self.stored().metadata.get("stream_config"))


# ----- AC06: one-shot runs are unchanged --------------------------------------------------------------
class OneShotTests(StreamingCase):
    def run_once(self, *argv, model):
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = main(["--root", str(self.root), "--db", str(self.db), "--session", "once", *argv, "task"],
                        model_factory=lambda args: model)
        self.assertEqual(code, 0)
        return err.getvalue()

    def deltas(self):
        return [event for event in self.store().events("once") if event.get("type") == "model_delta"]

    def test_ac06_without_stream_a_one_shot_run_does_not_stream(self):
        model = ChunkModel(plans=["never used"], whole=[{"content": "whole answer"}])
        self.run_once(model=model)
        self.assertEqual(model.streamed, [])
        self.assertEqual(self.deltas(), [])
        self.assertEqual(self.store().load("once").final_answer, "whole answer")

    def test_ac06_with_stream_the_kernel_path_is_as_before(self):
        model = ChunkModel(plans=[Plan("one ", "two")])
        stderr = self.run_once("--stream", model=model)
        self.assertEqual(len(model.streamed), 1)
        self.assertEqual([event["data"]["delta"] for event in self.deltas()], ["one ", "two"])
        self.assertIn("one two", stderr)                                   # still printed live to stderr
        self.assertEqual(self.store().load("once").metadata["stream_config"], {"enabled": True})

    # The real CLI path: no model_factory, so main()'s deferred LazyModel builds the adapter.
    def run_cli(self, *argv, adapter):
        err = io.StringIO()
        with patch("baseagent.main.initialize_model", return_value=adapter), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = main(["--root", str(self.root), "--db", str(self.db), "--session", "once", *argv, "task"])
        self.assertEqual(code, 0)
        return err.getvalue()

    def test_with_stream_the_cli_model_streams_through_its_adapter(self):
        adapter = CliAdapter(plans=[Plan("one ", "two")])
        stderr = self.run_cli("--stream", adapter=adapter)
        self.assertEqual(len(adapter.streamed), 1)
        self.assertEqual(adapter.whole_calls, [])
        self.assertEqual([event["data"]["delta"] for event in self.deltas()], ["one ", "two"])
        self.assertIn("one two", stderr)
        self.assertEqual(self.store().load("once").final_answer, "one two")

    def test_without_stream_the_cli_model_makes_one_whole_call(self):
        adapter = CliAdapter(plans=["never used"], whole=[{"content": "whole answer"}])
        self.run_cli(adapter=adapter)
        self.assertEqual(adapter.streamed, [])
        self.assertEqual(self.deltas(), [])
        self.assertEqual(self.store().load("once").final_answer, "whole answer")

    def test_with_stream_an_adapter_that_cannot_stream_answers_whole(self):
        self.run_cli("--stream", adapter=WholeModel([{"content": "whole answer"}]))
        self.assertEqual(self.deltas(), [])
        self.assertEqual(self.store().load("once").final_answer, "whole answer")


class CliAdapter(ChunkModel):
    """ChunkModel with the plain calls a CLI adapter (llm.Model) also has."""

    def complete_with_timeout(self, messages, tools=None, *, timeout=None):
        return self.complete_with_control(messages, tools, timeout=timeout)

    def complete(self, messages, tools=None):
        return self.complete_with_control(messages, tools)


if __name__ == "__main__":
    unittest.main()

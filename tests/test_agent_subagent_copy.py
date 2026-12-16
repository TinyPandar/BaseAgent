"""User-visible process copy matches the new default entry (Agent / subagent, not 主 Agent / worker).

The default chat entry is an agent that works itself and starts subagents on demand, and its mode label
already says so. The status bar, transcript prefixes, streaming draft labels, approval prompts and the
shared session notices must use the same words. Only the legacy ``--main-agent`` chat may still say
主 Agent and Worker. No model provider is called: every model is a scripted fake.
"""

import asyncio
import re
import unittest

from baseagent.chat.session import CANCELLING, DELIVERED, STEERED, exit_question
from baseagent.chat.text import MODE_LABELS, busy_text
from chat_helpers import HAS_TEXTUAL, NO_TEXTUAL, ChatTestCase, require_frontend, wait_until
from test_main_agent import Duplex, Gate, delegate, tool_call


class CopyAssertions(ChatTestCase):
    def assert_no_legacy_words(self, text, where):
        # Whole words only: tool names such as message_worker are internal and stay as they are.
        for word in (r"主\s*Agent", r"\bworker\b", r"\bWorker\b"):
            self.assertIsNone(re.search(word, text), f"{where} still says {word}: {text!r}")


class SharedCopyTests(CopyAssertions):
    def test_busy_text_follows_the_mode_label(self):
        # What produced "Agent（自己干活，按需派 subagent） · 主 Agent 回复中…" before this fix.
        self.assertEqual(busy_text("agent"), "Agent 回复中…")
        self.assertEqual(busy_text("single-agent"), "Agent 回复中…")
        self.assertEqual(busy_text("main-agent"), "主 Agent 回复中…")
        for mode in ("agent", "single-agent"):
            self.assert_no_legacy_words(f"{MODE_LABELS[mode]} · {busy_text(mode)}", f"{mode} status bar")

    def test_shared_session_notices_use_the_default_words(self):
        for text in (STEERED, DELIVERED, CANCELLING):
            self.assert_no_legacy_words(text, "shared session notice")
        self.assertIn("Agent", STEERED)
        self.assertIn("Agent", DELIVERED)

    def test_exit_question_names_subagents_except_in_the_legacy_mode(self):
        running = [type("Record", (), {"id": "w1"})()]
        self.assertIn("1 个 subagent 在运行（w1）", exit_question(running, "agent"))
        self.assertIn("1 个 subagent 在运行（w1）", exit_question(running, "single-agent"))
        # --main-agent keeps its own wording; that mode is the only place 主 Agent / Worker may appear.
        self.assertIn("1 个 Worker 在运行（w1）", exit_question(running, "main-agent"))

    def test_status_lists_subagents_and_the_shared_agent_budget(self):
        model = Duplex(main=[delegate("d1", "Read README.md"), {"content": "ok"}],
                       worker=[{"content": "read it"}])
        session = self.session(["--session", "demo"], model)
        session.open()
        session.send("read")
        self.idle(session)
        text = "\n".join(session.status_lines())
        self.assert_no_legacy_words(text, "/status")
        self.assertIn("Subagents: 1 (", text)
        self.assertIn("Turn budget (latest agent turn + subagents it started)", text)
        self.assertEqual(session.status()["busy_text"], "Agent 回复中…")

    def test_single_agent_chat_says_agent(self):
        session = self.session(["--session", "single", "--no-main-agent"], Duplex(main=[{"content": "hi"}]))
        session.open()
        session.send("hi")
        self.idle(session)
        self.assertEqual(session.mode, "single-agent")
        self.assertEqual(session.status()["busy_text"], "Agent 回复中…")
        self.assert_no_legacy_words("\n".join(session.status_lines()), "single-agent /status")


class CliCopyTests(CopyAssertions):
    def test_default_approval_prompt_and_requester_name_the_subagent(self):
        def answer(prompt):
            self.assertFalse((self.root / "out.txt").exists())
            self.assertIn("Allow write_file for subagent w1? [y/N]", prompt)
            return "y"

        model = Duplex(main=[delegate("d1", "Create out.txt", allow_writes=True), {"content": "已派出 w1。"}],
                       worker=[{"tool_calls": [tool_call("w1c", "write_file", self.write_request())]},
                               {"content": "Created out.txt."}])
        code, stdout, _ = self.invoke(
            ["--session", "demo", "--allow-write", "--tool-policy", self.policy(["write_file"])], model,
            ["create out.txt", "/wait", "/wait", "/exit"], approvals=[answer])
        self.assertEqual(code, 0)
        self.assertIn("requested by: subagent w1 (session demo-w1)", stdout)
        self.assert_no_legacy_words(stdout, "default CLI output")
        self.assertIn("Tool call allowed. Subagent w1 continues in the background.", stdout)

    def test_default_denial_with_a_typed_line_names_the_agent(self):
        # Threaded CLI: text typed at the agent's own approval denies that call and is kept as a steer line.
        import io
        from unittest.mock import patch

        from baseagent import cli_chat

        model = Duplex(main=[{"tool_calls": [tool_call("m1", "message_worker", {"task_id": "w9", "text": "x"})]},
                             {"content": "ok, changed plan"}])
        session = self.session(["--session", "demo", "--tool-policy", self.policy(["message_worker"])], model)
        out, err = io.StringIO(), io.StringIO()

        def correct(prompt):
            wait_until(lambda: "Allow message_worker? [y/N]" in out.getvalue(), message="no approval question")
            return "check the tests first"

        def finish(prompt):
            wait_until(lambda: len(model.main_seen) == 2 and not session.busy, message="turn did not finish")
            raise EOFError()

        items = iter(["first", correct, finish])

        def read(prompt=""):
            item = next(items)
            if isinstance(item, BaseException):
                raise item
            return item(prompt) if callable(item) else item

        with patch("builtins.input", side_effect=read):
            cli_chat.run_chat(session=session, out=out, err=err, concurrent=True)
        self.assertEqual([item["decision"] for item in self.events(session, "approval_decided")], ["deny"])
        self.assertIn("已拒绝这次调用；你输入的这句话会作为补充消息交给 Agent。", err.getvalue())
        self.assert_no_legacy_words(out.getvalue() + err.getvalue(), "default threaded CLI output")

    def test_legacy_main_agent_keeps_its_words(self):
        # The legacy dispatcher is the one mode that still says 主 Agent / Worker.
        def answer(prompt):
            self.assertIn("for worker w1? [y/N]", prompt)
            return "y"

        model = Duplex(main=[delegate("d1", "Create out.txt", allow_writes=True), {"content": "已派出 w1。"}],
                       worker=[{"tool_calls": [tool_call("w1c", "write_file", self.write_request())]},
                               {"content": "Created out.txt."}])
        code, stdout, _ = self.invoke(
            ["--session", "legacy", "--main-agent", "--allow-write", "--tool-policy", self.policy(["write_file"])],
            model, ["create out.txt", "/wait", "/wait", "/exit"], approvals=[answer])
        self.assertEqual(code, 0)
        self.assertIn("requested by: worker w1 (session legacy-w1)", stdout)
        self.assertIn("Main agent (--main-agent, legacy)", stdout)


class WebCopyTests(CopyAssertions):
    def test_web_status_carries_the_default_busy_text(self):
        require_frontend(self, "web")

        session = self.session(["--session", "demo"], Duplex(main=[{"content": "hi"}]), ui="web")
        status = session.status()
        self.assertEqual((status["mode"], status["busy_text"]), ("agent", "Agent 回复中…"))
        header = f"{status['mode_label']} · {status['busy_text']}"
        self.assert_no_legacy_words(header, "Web header")

    def test_web_approval_view_names_the_requester_by_mode(self):
        require_frontend(self, "web")

        from baseagent.chat.session import ChatSession
        from test_main_agent import Workspace
        from baseagent.agent.workers import WorkerRecord

        for flags, expected in (([], "subagent w1"), (["--main-agent"], "worker w1")):
            with self.subTest(flags=flags):
                session = self.session(["--session", f"demo{len(flags)}", *flags], Duplex(), ui="web")
                record = WorkerRecord("w1", "demo-w1", "task", False)
                record.status = "awaiting_approval"
                record.approval = {"call_id": "c1", "request_digest": "d1", "name": "read_file"}
                record.task = "t"
                session.workers.records["w1"] = record
                view = session.approval_view(record, previews=False)
                self.assertEqual(view["who"], expected)
                self.assertEqual(session.pending_approvals()[0]["who"], expected)


if HAS_TEXTUAL:
    from textual.widgets import Static

    from baseagent.tui.app import ChatApp


@unittest.skipUnless(HAS_TEXTUAL, NO_TEXTUAL)
class TuiCopyTests(CopyAssertions):
    def run_app(self, session, script):
        async def drive():
            app = ChatApp(session, poll=0.02)
            async with app.run_test(size=(140, 40)) as pilot:
                await script(app, pilot)
        asyncio.run(drive())

    def texts(self, app, kind=None):
        return [text for entry_kind, text in app.entries if kind is None or entry_kind == kind]

    async def until(self, pilot, predicate, message="condition was never met"):
        import time
        deadline = time.monotonic() + 10
        while not predicate():
            if time.monotonic() > deadline:
                raise AssertionError(message)
            await pilot.pause(0.02)

    def test_tui_status_bar_prefixes_and_drafts_use_the_default_words(self):
        gate = Gate({"content": "done"})
        self.gates = [gate]
        model = Duplex(main=[delegate("d1", "slow"), {"content": "已派出 w1。"}], worker=[gate])
        session = self.session(["--session", "demo"], model, ui="tui")

        async def script(app, pilot):
            session.send("慢任务")
            await self.until(pilot, lambda: bool(self.texts(app, "assistant")))
            statusbar = str(app.query_one("#statusbar", Static).render())
            self.assertIn(MODE_LABELS["agent"], statusbar)
            if "回复中" in statusbar:
                self.assertIn("Agent 回复中…", statusbar)
            self.assert_no_legacy_words(statusbar, "TUI status bar")
            # The streaming draft label and the committed reply prefix are the same words.
            app.live["a1"] = "draft"
            app.render_live()
            self.assertEqual(str(app.query_one("#live", Static).render()), "Agent › draft")
            rendered = str(app.query_one("#log").render()) if hasattr(app.query_one("#log"), "render") else ""
            self.assert_no_legacy_words(rendered, "TUI transcript")
            self.assert_no_legacy_words(str(app.query_one("#live", Static).render()), "TUI live draft")
            gate.release()

        self.run_app(session, script)


if __name__ == "__main__":
    unittest.main()

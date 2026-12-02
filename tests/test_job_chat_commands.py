"""/jobs and /kill chat commands (docs/background_jobs.md "聊天命令") through the real ``baseagent.main``
composition: CLI (piped and threaded), TUI and Web, single-agent (--no-main-agent) and main-agent chat.

Fake models and real local processes only (a gated Python script that runs until the test opens its gate);
no provider calls. The TUI and Web parts are skipped with a reason when their optional extras are not
installed (``uv sync --extra frontends``).
"""

import asyncio
import io
import json
import re
import threading
import unittest
from unittest.mock import patch

from chat_helpers import HAS_TEXTUAL, HAS_WEB, MISSING_EXTRA, NO_TEXTUAL, NO_WEB, ChatTestCase, wait_until
from job_wait_helpers import Process, Script, tool_call
from test_jobs import alive
from test_main_agent import WAIT, Duplex

from baseagent import cli_chat
from baseagent.agent.inbox import USER
from baseagent.chat.session import JOB_HELP
from baseagent.tools.jobs import NOTICE_HEADER, JobManager

if HAS_WEB:
    from fastapi.testclient import TestClient

    from baseagent.web.server import create_app
    from test_web import LOCAL, parse_sse

ARGS = ["--session", "demo", "--allow-command", "--background-jobs"]
SINGLE = [*ARGS, "--no-main-agent"]
COMMANDS = ("/jobs", "/kill")


def typed_commands(messages):
    """User-message lines that are one of the commands as typed (a job notice's log path is not one)."""
    return [line for message in messages if message.get("role") == "user" and isinstance(message.get("content"), str)
            for line in message["content"].splitlines() if line.strip().startswith(COMMANDS)]


class JobCommandCase(ChatTestCase):
    def setUp(self):
        super().setUp()
        self.process = Process(self.root)
        self.addCleanup(self.process.open)

    def live(self, argv, model, ui="cli"):
        """The real session with its job manager kept open (the captured frontend returns at once, and
        main()'s finally would close the manager); it is closed at the end of the test."""
        managers = []
        with patch.object(JobManager, "close", lambda manager, **kwargs: managers.append(manager)):
            session = self.session(argv, model, ui)
        self.addCleanup(lambda: [manager.close() for manager in managers])
        self.jobs = session.jobs
        return session

    def start(self, session, process=None):
        """A long-running local process as a background job of this session (what start_job runs)."""
        process = process or self.process
        job = session.jobs.start(process.argv)
        process.started()
        return job["job_id"]

    def status(self, job_id):
        return self.jobs.describe(job_id)["status"]

    def notices(self, session, after=0):
        return [item["text"] for item in self.events(session, "notice", after)]

    def errors(self, session, after=0):
        return [item["message"] for item in self.events(session, "error", after)]

    def run_cli(self, session, script, concurrent=False):
        out, err = io.StringIO(), io.StringIO()
        items = iter(script)

        def read(prompt=""):
            item = next(items)
            item = item(out) if callable(item) else item
            if isinstance(item, BaseException):
                raise item
            return item
        with patch("builtins.input", side_effect=read):
            code = cli_chat.run_chat(session=session, out=out, err=err, concurrent=concurrent)
        self.assertEqual(code, 0)
        return out.getvalue(), err.getvalue()

    def assert_not_sent(self, session, seen=(), session_id="demo"):
        """No command line reached a model call, the stored conversation, the inbox or the user transcript."""
        for messages in seen:
            self.assertEqual(typed_commands(messages), [])
        state = self.store().load(session_id)
        self.assertEqual(typed_commands(state.messages if state is not None else []), [])
        self.assertEqual(session.inbox.pending(source=USER), [])
        self.assertFalse([item for item in self.events(session, "user_message") if item["text"].startswith(COMMANDS)])
        self.assertFalse([item for item in session.history() if item["text"].startswith(COMMANDS)])


class CliTests(JobCommandCase):
    def test_ac01_ac02_single_agent_lists_and_kills_a_running_job_without_the_model(self):
        model = Script([{"tool_calls": [tool_call("c1", "start_job", {"argv": self.process.argv})]},
                        {"content": "已启动。"}, {"content": "好的。"}])
        session = self.live(SINGLE, model)
        self.assertIsNone(session.workers)
        job = {}

        def list_after_start(out):
            job["pid"] = self.process.started()
            (record,) = self.jobs.list()["jobs"]
            job["id"], job["job_pid"] = record["job_id"], record["pid"]
            return "/jobs"

        def kill(out):
            return f"/kill {job['id']}"
        out, err = self.run_cli(session, ["跑起来", list_after_start, kill, "/jobs", kill, "还在吗？", "/exit"])
        jid = job["id"]
        self.assertIn(JOB_HELP, out)                                          # start-up help, jobs on
        listed = [text for text in self.notices(session) if text.startswith("后台任务：")]
        self.assertEqual(len(listed), 2)
        self.assertIn(f"{jid} · running（运行中） · pid {job['job_pid']} · 开始 ", listed[0])
        self.assertIn(f"{jid} · killed（已停止）", listed[1])
        self.assertIn(f"已停止任务 {jid}（pid {job['job_pid']} 及其子进程）", out)
        self.assertIn(f"任务 {jid} 已经结束（killed（已停止）", out)            # the second /kill: no crash, no kill
        self.assertEqual(self.errors(session), [])
        wait_until(lambda: not alive(job["pid"]), message="the job's process is still running")
        record = json.loads((self.root / ".baseagent" / "jobs" / f"{jid}.json").read_text(encoding="utf-8"))
        self.assertEqual((record["status"], record["kill_requested"]), ("killed", True))
        self.assertEqual(len(model.seen), 3)                                  # the commands made no model call
        users = [message["content"] for message in model.seen[2] if message["role"] == "user"]
        self.assertTrue({"跑起来", "还在吗？"} <= set(users), users)
        # Like job_kill: the job's owner is told it ended, as a job notice (not as the typed command). The
        # notice quotes what the user said since the job started: only the chat line, no command.
        (notice,) = [text for text in users if NOTICE_HEADER in text]
        self.assertIn(f"{jid} killed", notice)
        self.assertIn('["还在吗？"]', notice)
        self.assert_not_sent(session, model.seen)

    def test_ac04_without_background_jobs_the_commands_are_not_sent_and_say_how_to_enable(self):
        for main_agent in (False, True):
            with self.subTest(main_agent=main_agent):
                session_id = f"demo-{int(main_agent)}"
                model = Duplex() if main_agent else Script([])
                session = self.session(["--session", session_id] + ([] if main_agent else ["--no-main-agent"]), model)
                self.assertIsNone(session.jobs)
                self.assertEqual(session.workers is not None, main_agent)
                out, err = self.run_cli(session, ["/jobs", "/kill x", "/kill j1234abcd", "/exit"])
                self.assertEqual(err.count("--background-jobs"), 3)
                self.assertNotIn(JOB_HELP, out)
                self.assertNotIn("/jobs", "\n".join(session.status_lines()))
                self.assertEqual(model.main_seen if main_agent else model.seen, [])
                self.assert_not_sent(session, session_id=session_id)

    def test_job_command_during_a_pending_approval_leaves_the_approval_pending(self):
        model = Duplex(main=[{"tool_calls": [tool_call("m1", "message_worker", {"task_id": "w9", "text": "x"})]},
                             {"content": "after approval"}])
        session = self.live([*ARGS, "--tool-policy", self.policy(["message_worker"])], model)
        self.assertIsNotNone(session.workers)
        jid = self.start(session)

        def jobs_line(out):
            wait_until(lambda: "Allow message_worker?" in out.getvalue(), message="no approval question")
            return "/jobs"

        def kill(out):
            wait_until(lambda: f"{jid} · running" in out.getvalue(), message="no job listing")
            return f"/kill {jid}"

        def approve(out):
            wait_until(lambda: f"已停止任务 {jid}" in out.getvalue(), message="job not stopped")
            return "y"

        def finish(out):
            wait_until(lambda: len(model.main_seen) == 2 and not session.busy)
            return EOFError()
        out, _ = self.run_cli(session, ["go", jobs_line, kill, approve, finish], concurrent=True)
        self.assertEqual(out.count("（主 Agent 的审批仍在等待"), 2)
        self.assertEqual([item["decision"] for item in self.events(session, "approval_decided")], ["allow"])
        self.assertEqual(self.status(jid), "killed")
        self.assert_not_sent(session, model.main_seen)


class SessionTests(JobCommandCase):
    def test_ac03_incomplete_unknown_several_or_all_targets_stop_nothing(self):
        model = Script([])
        session = self.live(SINGLE, model)
        other = Process(self.root, "q")
        self.addCleanup(other.open)
        first, second = self.start(session), self.start(session, other)
        missing = next(job_id for job_id in ("jdeadbeef", "jfeedbeef") if job_id not in (first, second))
        cases = {"/kill": "Usage: /kill <任务id>", "/kill   ": "Usage: /kill <任务id>",
                 "/kill all": "不支持 /kill all", "/kill ALL": "不支持 /kill all",
                 f"/kill all {first}": "不支持 /kill all",
                 f"/kill {first} {second}": "一次只停一个任务",
                 f"/kill {first[:5]}": "不是完整的任务 id", f"/kill {first.upper()}": "不是完整的任务 id",
                 f"/kill {first}0": "不是完整的任务 id", "/kill j123": "不是完整的任务 id",
                 f"/kill {missing}": f"没有任务 {missing}"}
        for text, expected in cases.items():
            with self.subTest(text=text):
                before = session.events.last_id
                self.assertEqual(session.submit(text), "command")
                (error,) = self.errors(session, before)
                self.assertIn(expected, error)
                if not expected.startswith("Usage"):
                    self.assertIn("没有停止任何任务", error)
                self.assertEqual(self.notices(session, before), [])
        self.assertEqual((self.status(first), self.status(second)), ("running", "running"))
        self.assertTrue(self.process.alive() and other.alive())
        self.assertEqual(model.seen, [])
        self.assert_not_sent(session)

    def test_a_job_that_ended_by_itself_is_reported_as_ended_and_listed_with_its_exit_code(self):
        session = self.live(SINGLE, Script([]))
        jid = self.start(session)
        self.process.open(3)
        self.assertTrue(self.jobs._get(jid).done.wait(WAIT))
        self.assertEqual(session.command(f"/kill {jid}"), True)
        self.assertEqual(self.notices(session)[-1], f"任务 {jid} 已经结束（failed（失败），退出码 3），没有再次停止。")
        self.assertEqual(self.errors(session), [])
        listing = session.list_jobs()
        self.assertEqual([(job["job_id"], job["status"]) for job in listing["jobs"]], [(jid, "failed")])
        row = self.notices(session)[-1].splitlines()[1]
        self.assertRegex(row, rf"^  {jid} · failed（失败） · 退出码 3 · 开始 \d{{4}}-\d\d-\d\d \d\d:\d\d:\d\d UTC · "
                              rf"结束 \d{{4}}-\d\d-\d\d \d\d:\d\d:\d\d UTC · ")
        self.assertNotIn("pid", row)                                          # pid only while it runs

    def test_empty_state_and_usage(self):
        session = self.live(SINGLE, Script([]))
        self.assertTrue(session.command("/jobs"))
        self.assertEqual(self.notices(session), ["后台任务：没有（本工作区没有运行中的任务，也没有尚未清理的已结束任务记录）。"])
        self.assertEqual(self.errors(session), [])
        self.assertTrue(session.command("/jobs all"))
        self.assertIn("Usage: /jobs", self.errors(session)[-1])
        self.assertIn(JOB_HELP, session.status_lines())
        self.assertFalse(session.command("/jobsx"))                          # not a command: an ordinary line

    def test_ac05_main_agent_chat_lists_and_kills_without_a_model_call(self):
        model = Duplex()
        session = self.live(ARGS, model)
        self.assertIsNotNone(session.workers)
        jid = self.start(session)
        self.assertTrue(session.command("/jobs"))
        self.assertIn(f"{jid} · running（运行中）", self.notices(session)[-1])
        self.assertTrue(session.command(f"/kill {jid}"))
        self.assertTrue(self.notices(session)[-1].startswith(f"已停止任务 {jid}"))
        wait_until(lambda: not self.process.alive(), message="the job's process is still running")
        self.assertEqual((model.main_seen, model.worker_seen), ([], []))
        self.assert_not_sent(session)

    def test_commands_typed_while_a_turn_runs_are_handled_at_once_and_never_steered(self):
        entered, gate = threading.Event(), threading.Event()
        self.addCleanup(gate.set)

        def slow(messages):
            entered.set()
            gate.wait(WAIT)
            return {"content": "完成"}
        model = Script([slow])
        session = self.live(SINGLE, model, "web" if HAS_WEB else "cli")
        session.open()
        jid = self.start(session)
        self.assertEqual(session.submit("说点什么"), "sent")
        self.assertTrue(entered.wait(WAIT))
        self.assertTrue(session.busy)
        self.assertEqual(session.submit("/jobs"), "command")
        self.assertEqual(session.submit(f"/kill {jid}"), "command")
        self.assertTrue(self.notices(session)[-1].startswith(f"已停止任务 {jid}"))
        self.assertEqual(session.inbox.pending(source=USER), [])
        gate.set()
        self.idle(session)
        self.assertEqual(len(model.seen), 1)
        self.assertEqual([item["text"] for item in self.events(session, "user_message")], ["说点什么"])
        self.assert_not_sent(session, model.seen)

    def test_ac05_the_three_frontends_handle_the_commands_the_same_way(self):
        """Same scenario, real composition per --ui, own workspace each: identical words after normalising."""
        transcripts = {}
        for ui in ("cli", "tui", "web"):
            if MISSING_EXTRA[ui]:
                continue
            root = self.root / ui
            root.mkdir()
            process = Process(root)
            self.addCleanup(process.open)
            session = self.live(["--root", str(root), *SINGLE], Script([]), ui)
            if ui != "cli":
                session.open()
            jid = self.start(session, process)
            results = [session.submit(text) for text in ("/jobs", f"/kill {jid}", f"/kill {jid}", "/kill all", "/jobs")]
            self.assertEqual(results, ["command"] * 5)
            wait_until(lambda: not process.alive(), message=f"{ui}: the job's process is still running")
            lines = [(item["kind"], item["data"].get("text") or item["data"].get("message"))
                     for item in session.events_after(0) if item["kind"] in {"notice", "error"}]
            transcripts[ui] = [(kind, normalise(text, jid)) for kind, text in lines]
        self.assertIn("cli", transcripts)
        expected = transcripts["cli"]
        self.assertEqual([kind for kind, _ in expected], ["notice", "notice", "notice", "error", "notice"])
        for ui, transcript in transcripts.items():
            self.assertEqual(transcript, expected, ui)


def normalise(text, job_id):
    text = text.replace(job_id, "<id>")
    text = re.sub(r"pid \d+", "pid <pid>", text)
    text = re.sub(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC", "<time>", text)
    text = re.sub(r"退出码 -?\d+", "退出码 <code>", text)
    # The command summary names the workspace path, which differs per frontend here.
    return "\n".join(line.rsplit(" · ", 1)[0] if line.startswith("  <id>") else line for line in text.splitlines())


@unittest.skipUnless(HAS_TEXTUAL, NO_TEXTUAL)
class TuiTests(JobCommandCase):
    def test_tui_input_lists_kills_and_refuses_like_the_other_frontends(self):
        from textual.widgets import Input

        from baseagent.tui.app import ChatApp
        model = Script([])
        session = self.live(SINGLE, model, "tui")
        jid = self.start(session)

        async def until(pilot, predicate):
            deadline = asyncio.get_running_loop().time() + WAIT
            while not predicate():
                assert asyncio.get_running_loop().time() < deadline, "condition was never met"
                await pilot.pause(0.02)

        async def drive():
            app = ChatApp(session, poll=0.02)
            async with app.run_test(size=(160, 50)) as pilot:
                field = app.query_one("#input", Input)
                self.assertIn("/jobs、/kill <任务id>", field.placeholder)

                async def typed(text, predicate):
                    field.value = text
                    field.focus()
                    await pilot.press("enter")
                    await until(pilot, predicate)
                await typed("/jobs", lambda: any(kind == "system" and f"{jid} · running" in text
                                                 for kind, text in app.entries))
                await typed(f"/kill {jid}", lambda: any(kind == "system" and text.startswith(f"已停止任务 {jid}")
                                                        for kind, text in app.entries))
                await typed("/kill all", lambda: any(kind == "warn" and "不支持 /kill all" in text
                                                     for kind, text in app.entries))
                await typed("/status", lambda: any(JOB_HELP in text for _, text in app.entries))
                self.assertFalse([text for kind, text in app.entries if kind == "user"])
                # Leave only once every event is drawn: a status event still being applied while the app shuts
                # down hits the TUI's known teardown race (NoMatches '#statusbar', also seen in test_job_wait_chat).
                await until(pilot, lambda: app.cursor == session.events.last_id)

        asyncio.run(drive())
        self.assertEqual(self.status(jid), "killed")
        self.assertEqual(model.seen, [])
        self.assert_not_sent(session)


@unittest.skipUnless(HAS_WEB, NO_WEB)
class WebTests(JobCommandCase):
    def client(self, session):
        session.open()
        return TestClient(create_app(session), base_url=LOCAL)

    def stream(self, client, session):
        """Every buffered event since the page connected (a cursor, so not just the resync snapshot)."""
        cursor = {"Last-Event-ID": session.events.cursor(0)}
        return [event for _, event in parse_sse(client.get("/events", params={"wait": 0}, headers=cursor).text)]

    def test_web_messages_list_kill_and_refuse_without_a_turn(self):
        model = Script([])
        session = self.live(SINGLE, model, "web")
        client = self.client(session)
        jid = self.start(session)
        for text in ("/jobs", f"/kill {jid}", "/kill all", "/kill jdeadbee"):
            self.assertEqual(client.post("/messages", json={"text": text}).json(), {"result": "command"})
        events = self.stream(client, session)
        notices = [event["data"]["text"] for event in events if event["kind"] == "notice"]
        errors = [event["data"]["message"] for event in events if event["kind"] == "error"]
        self.assertTrue(any(f"{jid} · running（运行中）" in text for text in notices))
        self.assertTrue(any(text.startswith(f"已停止任务 {jid}") for text in notices))
        self.assertEqual(len(errors), 2)
        self.assertIn("不支持 /kill all", errors[0])
        self.assertIn("不是完整的任务 id", errors[1])
        self.assertFalse([event for event in events if event["kind"] == "user_message"])
        self.assertEqual(self.status(jid), "killed")
        self.assertEqual(client.get("/status").json()["jobs"][0]["status"], "killed")
        self.assertEqual(model.seen, [])
        self.assert_not_sent(session)

    def test_web_without_background_jobs_explains_and_sends_nothing(self):
        model = Script([])
        session = self.session(["--session", "demo", "--no-main-agent"], model, "web")
        client = self.client(session)
        self.assertEqual(client.post("/messages", json={"text": "/jobs"}).json(), {"result": "command"})
        self.assertEqual(client.post("/messages", json={"text": "/kill x"}).json(), {"result": "command"})
        errors = [event["data"]["message"] for event in self.stream(client, session) if event["kind"] == "error"]
        self.assertEqual(len(errors), 2)
        self.assertTrue(all("--background-jobs" in text for text in errors))
        self.assertEqual(model.seen, [])
        self.assert_not_sent(session)


if __name__ == "__main__":
    unittest.main()

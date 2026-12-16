"""Default chat entry: an agent that works itself and may start subagents. Fake models, no provider calls.

New chats (``baseagent`` without a prompt, ``project_assistant ask`` without a question) run in agent mode:
the agent keeps every tool the entry authorized and gains ``delegate_task`` / ``message_worker``. The
subagent runtime is the existing WorkerManager (background, depth 1, read-only parallel, one writer).
``--no-main-agent`` stays a single agent without delegation; ``--main-agent`` keeps the legacy dispatcher.
See docs/router_worker.md.
"""

import json
import unittest

from baseagent.agent.inbox import PUSH_HEADER, STEER_HEADER
from baseagent.agent.router import MAIN_AGENT_PROMPT, SEQUENTIAL_MAIN_AGENT_PROMPT, SUBAGENT_PROMPT
from baseagent.agent.state import RunStatus, State
from baseagent.agent.workers import WorkerManager
from baseagent.chat.text import MODE_LABELS
from baseagent.tools.registry import ToolRegistry
from chat_helpers import ChatTestCase, require_frontend, wait_until
from test_main_agent import MAIN_TOOLS, SECRET, WAIT, Duplex, Gate, delegate, tool_call

ENTRY_WORK_TOOLS = {"read_file", "grep", "glob", "write_file", "edit_file", "run_command"}
LEGACY_CONTRACT_KEYS = {"version", "kind", "max_depth", "worker_prompt", "worker_tools", "reply_reserve",
                        "summary_chars"}


class AgentModeTests(ChatTestCase):
    def test_default_agent_answers_and_reads_files_itself_with_delegation_available(self):
        # AC01: no mode option; the agent has the entry's read/write/command tools and delegation, and does
        # a read itself without a subagent.
        model = Duplex(main=[{"content": "hello!"},
                             {"tool_calls": [tool_call("r1", "read_file", {"path": "README.md"})]},
                             {"content": "README.md is one long marker line."}])
        code, stdout, _ = self.invoke(["--session", "demo", "--allow-write", "--allow-command"], model,
                                      ["hi", "读一下 README", "/exit"])
        self.assertEqual(code, 0)
        self.assertIn("hello!", stdout)
        self.assertIn("README.md is one long marker line.", stdout)
        self.assertIn("Agent: reads, edits and runs commands here itself", stdout)
        for names in model.main_tools:
            self.assertLessEqual(ENTRY_WORK_TOOLS | set(MAIN_TOOLS), set(names))
        prompt = model.main_seen[0][0]["content"]
        self.assertNotEqual(prompt, MAIN_AGENT_PROMPT)
        self.assertTrue(prompt.endswith(SUBAGENT_PROMPT))
        state = self.store().load("demo")
        self.assertEqual(state.metadata["session_mode"], "agent")
        self.assertEqual(self.root_calls(state), ["read_file"])
        result = self.tool_results(state)[0]
        self.assertTrue(result["ok"])
        self.assertIn(SECRET[:40], json.dumps(result))   # the agent read the file itself
        self.assertEqual(model.worker_seen, [])
        self.assertIsNone(self.worker())
        self.assertEqual(state.metadata.get("workers", {}), {})

    def test_agent_keeps_working_while_a_subagent_runs_and_gets_its_push(self):
        # AC02: delegate_task returns at once with the id; the agent keeps using its own tools in the same
        # turn; the subagent's result is pushed exactly as a worker push (inbox, before the next model call).
        worker_gate = Gate({"content": "Scanned: nothing unusual. README.md:1-1"})
        self.gates = [worker_gate]
        holder = {}

        def read_while_running(messages):
            result = json.loads(messages[-1]["content"])
            self.assertEqual((result["data"]["task_id"], result["data"]["status"]), ("w1", "running"))
            self.assertFalse(worker_gate.opened.is_set())
            return {"tool_calls": [tool_call("r1", "read_file", {"path": "README.md"})]}

        def release_and_wait(messages):
            self.assertTrue(json.loads(messages[-1]["content"])["ok"])
            self.assertEqual(holder["session"].workers.records["w1"].status, "running")
            worker_gate.release()
            wait_until(lambda: holder["session"].inbox.pending(source="worker"), message="no push")
            return {"tool_calls": [tool_call("g1", "glob", {"pattern": "*.md"})]}

        model = Duplex(main=[delegate("d1", "Scan the repository"), read_while_running, release_and_wait,
                             {"content": "w1 found nothing unusual; I read README myself."}],
                       worker=[worker_gate])
        session = self.session(["--session", "demo"], model)
        holder["session"] = session
        session.open()
        self.assertEqual(session.send("扫一下仓库，顺便读 README"), "sent")
        self.idle(session)
        pushed = model.main_seen[3][-1]["content"]
        self.assertTrue(pushed.startswith(PUSH_HEADER))
        payload = json.loads(pushed.splitlines()[1])
        self.assertEqual((payload["task_id"], payload["status"]), ("w1", "completed"))
        self.assertEqual(payload["citations"], ["README.md:1-1"])
        state = self.store().load("demo")
        self.assertEqual(self.root_calls(state), ["delegate_task", "read_file", "glob"])
        self.assertEqual(self.worker().metadata["session_mode"], "worker")
        self.assertIn("worker_done", self.kinds(session))

    def test_no_main_agent_works_itself_and_cannot_delegate(self):
        # AC03
        model = Duplex(worker=[{"tool_calls": [tool_call("r1", "read_file", {"path": "README.md"})]},
                               {"content": "read it myself"}])
        code, stdout, _ = self.invoke(["--session", "single", "--no-main-agent", "--allow-write"], model,
                                      ["读 README", "/exit"])
        self.assertEqual(code, 0)
        self.assertIn("read it myself", stdout)
        self.assertEqual(model.main_seen, [])
        self.assertFalse({"delegate_task", "message_worker"} & set(model.worker_tools[0]))
        self.assertLessEqual({"read_file", "write_file"}, set(model.worker_tools[0]))
        self.assertNotIn(SUBAGENT_PROMPT, model.worker_seen[0][0]["content"])
        state = self.store().load("single")
        self.assertEqual(state.metadata["session_mode"], "single-agent")
        self.assertEqual(self.root_calls(state), ["read_file"])
        self.assertIsNone(self.worker(session="single"))

    def test_interjection_reaches_the_running_agent_and_not_a_subagent(self):
        # AC06: a line sent while the agent's turn runs is steered into that turn (existing inbox rules); a
        # running subagent does not get it.
        worker_gate = Gate({"content": "done scanning"})
        main_gate = Gate({"tool_calls": [tool_call("g1", "glob", {"pattern": "*.md"})]})
        self.gates = [worker_gate, main_gate]
        model = Duplex(main=[delegate("d1", "Scan the repository"), main_gate, {"content": "noted, also checking docs"}],
                       worker=[worker_gate])
        session = self.session(["--session", "demo"], model)
        session.open()
        session.send("扫一下仓库")
        self.assertTrue(main_gate.entered.wait(WAIT))
        self.assertTrue(worker_gate.entered.wait(WAIT))
        self.assertEqual(session.submit("also check docs/"), "queued")
        main_gate.release()
        wait_until(lambda: not session.busy, message="the agent's turn did not finish")
        self.assertEqual(model.main_seen[2][-1]["content"], f"{STEER_HEADER}\nalso check docs/")
        (delivered,) = self.events(session, "inbox_delivered")
        self.assertEqual((delivered["sources"], delivered["how"]), (["user"], "model_call"))
        self.assertEqual(len(session.workers.records["w1"].inbox), 0)
        worker_gate.release()
        self.idle(session)
        self.assertNotIn("also check docs/", json.dumps(model.worker_seen, ensure_ascii=False))

    def test_agent_own_calls_draw_from_the_shared_turn_budget(self):
        # AC07: one pool per turn for the agent and its subagents; the agent's own work uses it up, so the
        # room left for a subagent shrinks, and with nothing left delegation is refused.
        cases = (("idle", [], 2), ("one read", ["r1"], 1), ("two reads", ["r1", "r2"], None))
        for name, reads, worker_limit in cases:
            with self.subTest(name):
                session_id = "s-" + name.replace(" ", "-")
                own = [{"tool_calls": [tool_call(call, "read_file", {"path": "README.md" if call == "r1" else "x.md"})]}
                       for call in reads]
                model = Duplex(main=[*own, delegate("d1", "Scan the repository"), {"content": "reply"}],
                               worker=[{"content": "scanned"}])
                (self.root / "x.md").write_text("x\n", encoding="utf-8")
                session = self.session(["--session", session_id, "--max-steps", "4", "--max-model-calls", "4"],
                                       model)
                # Only the agent's own calls are counted here; continuing with the result is covered in
                # test_subagent_results (it would depend on whether the subagent ends before the reply).
                session.wake_on_results = False
                session.open()
                session.send("scan")
                self.idle(session)
                state = self.store().load(session_id)
                delegated = self.tool_results(state)[-1]
                budget = session.status()["budget"]
                own_calls = len(reads) + 2
                self.assertEqual(state.metadata["budget_turns"]["1"]["main"]["model_calls"], own_calls)
                if worker_limit is None:
                    self.assertFalse(delegated["ok"])
                    self.assertIn("not enough model calls left in this turn", delegated["error"]["message"])
                    self.assertIsNone(self.worker(session=session_id))
                    self.assertEqual(budget["model_calls"], own_calls)
                else:
                    self.assertTrue(delegated["ok"])
                    self.assertEqual(delegated["data"]["limits"]["max_model_calls"], worker_limit)
                    self.assertEqual(budget["model_calls"], own_calls + 1)    # the agent's calls + the subagent's
                self.assertEqual(budget["max_model_calls"], 4)

    def test_agent_write_tools_wait_for_a_writing_subagent(self):
        # AC08 (one writer at a time, the agent included). A read-only subagent does not block the agent.
        writer_gate = Gate({"content": "edited"})
        self.gates = [writer_gate]

        def write_while_writer_runs(messages):
            self.assertTrue(json.loads(messages[-1]["content"])["ok"])
            return {"tool_calls": [tool_call("w-own", "write_file", self.write_request())]}

        def read_instead(messages):
            refused = json.loads(messages[-1]["content"])
            self.assertFalse(refused["ok"])
            self.assertTrue(refused["error"]["message"].startswith("rejected: single_writer (subagent w1"))
            self.assertEqual(refused["data"]["reason"], "single_writer")
            self.assertFalse((self.root / "out.txt").exists())
            return {"tool_calls": [tool_call("r1", "read_file", {"path": "README.md"})]}

        model = Duplex(main=[delegate("d1", "Edit app.py", allow_writes=True), write_while_writer_runs, read_instead,
                             {"content": "waiting for w1"},
                             {"tool_calls": [tool_call("w-own2", "write_file", self.write_request())]},
                             {"content": "wrote out.txt"}],
                       worker=[writer_gate])
        session = self.session(["--session", "demo", "--allow-write"], model)
        session.open()
        session.send("让 w1 改 app.py，你写 out.txt")
        wait_until(lambda: not session.busy, message="first turn did not finish")
        self.assertEqual(session.workers.records["w1"].status, "running")
        writer_gate.release()
        # w1's result continues the agent (no user message needed); with the writer finished, its write goes through.
        self.idle(session)
        self.assertTrue(model.main_seen[4][-1]["content"].startswith(PUSH_HEADER))
        self.assertEqual((self.root / "out.txt").read_text(encoding="utf-8"), "hello")
        results = self.tool_results(self.store().load("demo"))
        self.assertTrue(results[-1]["ok"])

    def test_read_only_subagent_does_not_block_the_agent_writing(self):
        reader_gate = Gate({"content": "looked"})
        self.gates = [reader_gate]
        model = Duplex(main=[delegate("d1", "Look around"),
                             {"tool_calls": [tool_call("w-own", "write_file", self.write_request())]},
                             {"content": "wrote it"}],
                       worker=[reader_gate])
        session = self.session(["--session", "demo", "--allow-write"], model)
        session.open()
        session.send("看看仓库，顺便写 out.txt")
        wait_until(lambda: not session.busy, message="turn did not finish")
        self.assertTrue((self.root / "out.txt").exists())
        reader_gate.release()
        self.idle(session)


class ModeCompatibilityTests(ChatTestCase):
    def test_main_agent_option_keeps_the_legacy_dispatcher(self):
        # AC04: --main-agent on a new chat, then the recorded session without (or with other) options.
        model = Duplex([{"content": "hi"}])
        self.invoke(["--session", "legacy", "--main-agent"], model, ["hi", "/exit"])
        for flags in ([], ["--no-main-agent"]):
            with self.subTest(flags=flags):
                again = Duplex([{"content": "still dispatching"}])
                code, _, stderr = self.invoke(["--session", "legacy", "--allow-write", *flags], again,
                                              ["hi again", "/exit"])
                self.assertEqual(code, 0)
                self.assertEqual(again.main_tools, [MAIN_TOOLS])
                self.assertEqual(again.main_seen[0][0]["content"], MAIN_AGENT_PROMPT)
                self.assertEqual("keeps that mode" in stderr, bool(flags))
        self.assertEqual(self.store().load("legacy").metadata["session_mode"], "main-agent")

    def test_legacy_sessions_without_a_recorded_mode_keep_the_dispatcher(self):
        # AC04: sessions from before the mode record fall back to their system prompt.
        for name, prompt in (("old-duplex", MAIN_AGENT_PROMPT), ("old-sequential", SEQUENTIAL_MAIN_AGENT_PROMPT)):
            with self.subTest(name):
                state = State(messages=[{"role": "system", "content": prompt}, {"role": "user", "content": "hi"},
                                        {"role": "assistant", "content": "hello"}],
                              session_id=name, workspace_root=str(self.root.resolve()), status=RunStatus.COMPLETED)
                self.store().save(state)
                model = Duplex([{"content": "still main"}])
                code, _, _ = self.invoke(["--session", name, "--allow-write"], model, ["hi again", "/exit"])
                self.assertEqual(code, 0)
                self.assertEqual(model.main_tools, [MAIN_TOOLS])

    def test_agent_session_keeps_agent_mode_under_other_options(self):
        self.invoke(["--session", "agent"], Duplex([{"content": "hi"}]), ["hi", "/exit"])
        model = Duplex([{"content": "still working myself"}])
        code, _, stderr = self.invoke(["--session", "agent", "--main-agent"], model, ["hi again", "/exit"])
        self.assertEqual(code, 0)
        self.assertIn("started in agent", stderr)
        self.assertIn("keeps that mode", stderr)
        self.assertIn("read_file", model.main_tools[0])
        self.assertEqual(model.main_tools[0][-2:], MAIN_TOOLS)

    def test_legacy_contract_and_tool_surface_are_unchanged(self):
        # Legacy main-agent sessions record WorkerManager.contract() in their runtime contract: it must not
        # change, or resuming one of their unfinished turns would report a configuration change.
        tools = ToolRegistry()
        tools.register("read_file", "read", {"type": "object", "properties": {}}, lambda: "x", retry_safe=True)
        legacy = WorkerManager(tools, system_prompt="p", store=None, runner=None)
        agent = WorkerManager(tools, system_prompt="p", store=None, runner=None, parent_tools=True)
        self.assertEqual(set(legacy.contract()), LEGACY_CONTRACT_KEYS)
        self.assertEqual(agent.contract(), {**legacy.contract(), "parent_tools": True})
        self.assertEqual(list(legacy.bind_tools(tools)._tools), MAIN_TOOLS)
        self.assertEqual(list(agent.bind_tools(tools)._tools), ["read_file", *MAIN_TOOLS])
        self.assertEqual(list(tools._tools), ["read_file"])    # the worker registry stays free of delegation


class FrontendModeTests(ChatTestCase):
    def test_every_frontend_reports_the_same_mode(self):
        # AC09: CLI, TUI and Web get the same ChatSession composition, so the same mode and label.
        for ui in ("cli", "tui", "web"):
            for flags, mode in (([], "agent"), (["--main-agent"], "main-agent"), (["--no-main-agent"], "single-agent")):
                with self.subTest(ui=ui, mode=mode):
                    require_frontend(self, ui)
                    session = self.session(["--session", f"{ui}-{mode}", *flags], Duplex(), ui=ui)
                    status = session.status()
                    self.assertEqual((status["mode"], status["mode_label"]), (mode, MODE_LABELS[mode]))
                    self.assertEqual(session.snapshot()["mode"], mode)
                    self.assertEqual(session.status_lines()[1], f"Mode: {mode} — {MODE_LABELS[mode]}")
                    self.assertEqual(session.workers is not None, mode != "single-agent")

    def test_cli_help_and_status_describe_the_default(self):
        code, stdout, _ = self.invoke(["--session", "demo"], Duplex(), ["/status", "/exit"])
        self.assertEqual(code, 0)
        self.assertIn("can start background subagents", stdout)
        self.assertIn(f"Mode: agent — {MODE_LABELS['agent']}", stdout)
        code, stdout, _ = self.invoke(["--session", "legacy", "--main-agent"], Duplex(), ["/exit"])
        self.assertIn("Main agent (--main-agent, legacy)", stdout)


if __name__ == "__main__":
    unittest.main()

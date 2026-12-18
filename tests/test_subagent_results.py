"""Subagent results continue the agent (docs/inbox.md "subagent 结果接着处理").

Async (default): a result that arrives after the agent stopped continues the agent's turn at once, in the
frontends that run turns in the background (threaded CLI, TUI, Web: ChatSession.send). Every result does
so; it is not a new user turn. Sync: delegate_task(wait=true) returns the result as the tool result.
Offline, fake models.
"""

import json
import unittest
from unittest.mock import patch

from baseagent.agent.inbox import PUSH_HEADER, is_inbox_message
from baseagent.chat import session as chat_session
from baseagent.session.checkpoints import turn_number
from chat_helpers import ChatTestCase, wait_until
from test_main_agent import WAIT, Duplex, Gate, delegate, tool_call


def delegate_wait(identifier, task):
    return {"tool_calls": [tool_call(identifier, "delegate_task", {"task": task, "wait": True})]}


def pushes(message):
    """task_id -> status of the push lines in one delivered message."""
    content = message["content"]
    assert content.startswith(PUSH_HEADER), content[:80]
    lines = [line for line in content.splitlines()[1:] if line.startswith("{")]
    return {json.loads(line)["task_id"]: json.loads(line)["status"] for line in lines}


class AsyncContinuationTests(ChatTestCase):
    def start(self, model, *argv):
        session = self.session(["--session", "demo", *argv], model)
        session.open()
        return session

    def test_a_result_after_the_agent_replied_continues_the_same_turn(self):
        gate = Gate({"content": "alpha.txt has 23 lines"})
        self.gates = [gate]
        model = Duplex(main=[delegate("d1", "Count alpha.txt"), {"content": "Started w1; I will report its count."},
                             {"content": "alpha.txt has 23 lines (from w1)."}],
                       worker=[gate])
        session = self.start(model)
        session.send("数一下 alpha.txt 的行数")
        wait_until(lambda: not session.busy, message="first reply did not finish")
        self.assertEqual(len(model.main_seen), 2)            # replied, w1 still running: nothing more yet
        gate.release()
        self.idle(session)
        # The result woke the agent without a user message, as a system-added message (not a user turn).
        self.assertEqual(len(model.main_seen), 3)
        delivered = model.main_seen[2][-1]
        self.assertEqual(pushes(delivered), {"w1": "completed"})
        self.assertTrue(is_inbox_message(delivered["content"]))
        state = self.store().load("demo")
        self.assertEqual(state.final_answer, "alpha.txt has 23 lines (from w1).")
        self.assertEqual(turn_number(state), 1)              # still the user's first turn
        self.assertEqual(set(session.workers.pools), {1})    # one shared budget pool for that turn
        # The continuation draws from that pool: 3 agent calls (delegate, reply, continuation) + 1 subagent call.
        self.assertEqual(session.status()["budget"]["model_calls"], 4)
        continued = self.events(session, "agent_continued")
        self.assertEqual([(item["workers"], item["count"]) for item in continued], [(["w1"], 1)])
        self.assertEqual(session.inbox.pending(), [])

    def test_every_result_continues_the_agent(self):
        first, second = Gate({"content": "a: 23"}), Gate({"content": "b: 41"})
        self.gates = [first, second]
        model = Duplex(main=[{"tool_calls": [tool_call("d1", "delegate_task", {"task": "count a"}),
                                             tool_call("d2", "delegate_task", {"task": "count b"})]},
                             {"content": "Started w1 and w2."},
                             {"content": "a has 23; still waiting for b."},
                             {"content": "a 23 + b 41 = 64."}],
                       by_task={"count a": [first], "count b": [second]})
        session = self.start(model)
        session.send("并行数 a 和 b，然后求和")
        wait_until(lambda: not session.busy, message="first reply did not finish")
        first.release()
        wait_until(lambda: len(model.main_seen) == 3 and not session.busy, message="w1 did not continue the agent")
        second.release()
        self.idle(session)
        self.assertEqual([pushes(seen[-1]) for seen in model.main_seen[2:]], [{"w1": "completed"}, {"w2": "completed"}])
        self.assertEqual(self.store().load("demo").final_answer, "a 23 + b 41 = 64.")
        self.assertEqual([item["count"] for item in self.events(session, "agent_continued")], [1, 2])
        self.assertEqual(turn_number(self.store().load("demo")), 1)

    def test_a_cancelled_subagent_does_not_wake_the_agent(self):
        gate = Gate({"content": "never"})
        self.gates = [gate]
        model = Duplex(main=[delegate("d1", "Long scan"), {"content": "Started w1."}], worker=[gate])
        session = self.start(model)
        session.send("扫一遍")
        wait_until(lambda: not session.busy, message="first reply did not finish")
        session.cancel("w1")
        self.idle(session)
        self.assertEqual(len(model.main_seen), 2)
        self.assertEqual(self.events(session, "agent_continued"), [])
        # The cancelled push waits for the user's next message instead.
        self.assertEqual(len(session.inbox.pending(source="worker")), 1)

    def test_a_user_line_goes_first_and_carries_the_result(self):
        gate = Gate({"content": "done"})
        self.gates = [gate]
        hold = Gate({"content": "Started w1."})
        model = Duplex(main=[delegate("d1", "Scan"), lambda messages: hold.wait(None),
                             {"content": "Answered both."}], worker=[gate])
        session = self.start(model)
        session.send("扫一遍")
        self.assertTrue(hold.entered.wait(WAIT))
        session.send("顺便说一下进度")                    # steered into the running turn
        gate.release()
        wait_until(lambda: session.inbox.pending(source="worker"), message="no push")
        hold.release()
        self.idle(session)
        # The line arrived while the agent gave its final reply, so it is the next user turn, and w1's result
        # goes with it in one message: the user's line wins, there is no separate continuation.
        self.assertEqual(len(model.main_seen), 3)
        last = model.main_seen[2][-1]["content"]
        self.assertTrue(last.startswith(PUSH_HEADER))
        self.assertIn("顺便说一下进度", last)
        self.assertFalse(is_inbox_message(last))           # a user turn, not a continuation
        self.assertEqual(self.events(session, "agent_continued"), [])
        self.assertEqual(turn_number(self.store().load("demo")), 2)

    def test_continuations_in_a_row_stop_at_the_limit(self):
        first, second = Gate({"content": "a"}), Gate({"content": "b"})
        self.gates = [first, second]
        model = Duplex(main=[{"tool_calls": [tool_call("d1", "delegate_task", {"task": "a"}),
                                             tool_call("d2", "delegate_task", {"task": "b"})]},
                             {"content": "Started."}, {"content": "Got a."}],
                       by_task={"a": [first], "b": [second]})
        with patch.object(chat_session, "AUTO_CONTINUE_LIMIT", 1):
            session = self.start(model)
            session.send("两个都跑")
            wait_until(lambda: not session.busy, message="first reply did not finish")
            first.release()
            wait_until(lambda: len(model.main_seen) == 3 and not session.busy, message="w1 did not continue")
            second.release()
            self.idle(session)
        self.assertEqual(len(model.main_seen), 3)               # w2's result waits for the user
        self.assertEqual(len(session.inbox.pending(source="worker")), 1)
        notices = [item["text"] for item in self.events(session, "notice")]
        self.assertTrue(any("先停在这里" in text for text in notices), notices)

    def test_piped_input_keeps_results_for_the_next_line(self):
        # The sequential CLI (scripted input) never continues on its own: the result goes with the next line.
        gate = Gate({"content": "done reading"})
        model = Duplex(main=[delegate("d1", "Read README.md"), {"content": "已派出 w1。"},
                             {"content": "w1 读完了。"}], worker=[gate])

        def release_then_wait(prompt):
            gate.release()
            return "/wait"

        code, stdout, _ = self.invoke(["--session", "demo"], model, ["读一下 README", release_then_wait, "怎么样了", "/exit"])
        self.assertEqual(code, 0)
        self.assertEqual(len(model.main_seen), 3)
        self.assertIn(PUSH_HEADER, model.main_seen[2][-1]["content"])
        self.assertIn("怎么样了", model.main_seen[2][-1]["content"])


class SyncDelegationTests(ChatTestCase):
    def test_wait_returns_the_result_in_the_tool_call_and_never_pushes_it(self):
        model = Duplex(main=[delegate_wait("d1", "Count alpha.txt"),
                             lambda messages: {"content": "alpha.txt: " + json.loads(messages[-1]["content"])["data"]["summary"]}],
                       worker=[{"content": "23 lines"}])
        session = self.session(["--session", "demo"], model)
        session.open()
        session.send("数 alpha.txt")
        self.idle(session)
        result = json.loads(model.main_seen[1][-1]["content"])
        self.assertTrue(result["ok"])
        self.assertEqual((result["data"]["task_id"], result["data"]["status"]), ("w1", "completed"))
        self.assertEqual(result["data"]["summary"], "23 lines")
        self.assertIn("waited", result["data"])
        self.assertEqual(self.store().load("demo").final_answer, "alpha.txt: 23 lines")
        # Delivered once, as the tool result: no push left, no continuation.
        self.assertEqual(session.inbox.pending(), [])
        self.assertEqual(len(model.main_seen), 2)
        self.assertEqual(self.events(session, "agent_continued"), [])

    def test_a_user_line_ends_the_wait_and_the_result_arrives_later(self):
        gate = Gate({"content": "finally done"})
        self.gates = [gate]

        def after_wait(messages):
            tool = next(message for message in reversed(messages) if message["role"] == "tool")
            data = json.loads(tool["content"])["data"]
            self.assertEqual((data["status"], data["wait_ended"]), ("running", "interrupted"))
            return {"content": "w1 is still running; answering your question."}

        model = Duplex(main=[delegate_wait("d1", "Slow scan"), after_wait, {"content": "w1 finished: finally done."}],
                       worker=[gate])
        session = self.session(["--session", "demo"], model)
        session.open()
        session.send("慢慢扫，等结果")
        self.assertTrue(gate.entered.wait(WAIT))
        wait_until(lambda: session.workers.records.get("w1") is not None, message="w1 never started")
        session.send("先回答我：现在几点？")             # ends the wait
        wait_until(lambda: len(model.main_seen) == 2 and not session.busy, message="the wait did not end")
        gate.release()
        self.idle(session)
        self.assertEqual(pushes(model.main_seen[2][-1]), {"w1": "completed"})
        self.assertEqual(self.store().load("demo").final_answer, "w1 finished: finally done.")


class InheritedContextTests(ChatTestCase):
    def test_with_context_brief_hands_the_users_words_to_the_subagent(self):
        from baseagent.agent.assembly import INHERITED_HEADER, TASK_HEADER
        model = Duplex(main=[{"tool_calls": [tool_call("d1", "delegate_task", {"task": "Check the API",
                                                                                 "with_context": "brief", "wait": True})]},
                             {"content": "checked"}],
                       worker=[{"content": "API is stable"}])
        session = self.session(["--session", "demo"], model)
        session.open()
        session.send("目标：保持公共 API 稳定。请派一个 subagent 检查")
        self.idle(session)
        first = next(m["content"] for m in model.worker_seen[0] if m["role"] == "user")
        self.assertTrue(first.startswith(INHERITED_HEADER))
        self.assertIn("目标：保持公共 API 稳定", first)
        self.assertTrue(first.rstrip().endswith(f"{TASK_HEADER}\nCheck the API"))
        result = json.loads(model.main_seen[1][-1]["content"])["data"]
        self.assertEqual(result["summary"], "API is stable")
        self.assertEqual(session.workers.records["w1"].task, "Check the API")      # shown as the task itself

    def test_an_invalid_mode_is_refused(self):
        model = Duplex(main=[{"tool_calls": [tool_call("d1", "delegate_task", {"task": "x", "with_context": "all"})]},
                             {"content": "refused"}])
        session = self.session(["--session", "demo"], model)
        session.open()
        session.send("派一个")
        self.idle(session)
        result = json.loads(model.main_seen[1][-1]["content"])
        self.assertFalse(result["ok"])


if __name__ == "__main__":
    unittest.main()

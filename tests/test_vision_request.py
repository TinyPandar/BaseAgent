"""Attaching view_image results to model requests (README plan/vision). Fake models, no provider calls.

V2 | Images never enter the context as text (the core constraint). A 2 MB PNG goes through the whole flow:
in every request, once the image blocks are removed, no text contains a data:image URL, a >= 4 KB base64
run or any fragment of the image's base64, and the text stays within the byte budget; the image data is
only in an image block; the session database, events, checkpoints, spill directory -- every file the run
left behind -- contain no base64 fragment of it.
"""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import config_isolation  # noqa: F401 -- no real .env or trust store, also under unittest
from vision_helpers import (VisionModel, base64_fragments, call, digest, files_containing, image_parts, png,
                            text_leaks, without_images)

from baseagent.agent import vision as vision_module
from baseagent.agent.state import State
from baseagent.agent.vision import VisionSettings, attach, scrub
from baseagent.kernel.context import input_bytes
from baseagent.kernel.errors import BadRequestError
from baseagent.main import main
from baseagent.session import SessionStore
from baseagent.tools.images import ImageStore

# 820 x 820 RGB noise: about 2 MB on disk, under the 3.75 MB file and 8000-pixel limits.
SHOT = png(820, 820, seed=2026)
CONTEXT_BYTES = 60_000


def new_process():
    """Forget what this process learned from earlier probes, as a fresh CLI process would."""
    vision_module._process_probes.clear()


class VisionCase(unittest.TestCase):
    def setUp(self):
        new_process()
        self.addCleanup(new_process)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / ".state" / "sessions.sqlite3"
        (self.root / "shot.png").write_bytes(SHOT)
        self.fragments = base64_fragments(SHOT)

    def invoke(self, argv, model, inputs=(), *, vision=True):
        lines = iter(inputs)
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("builtins.input", side_effect=lambda prompt="": next(lines)), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = main(["--root", str(self.root), "--db", str(self.db), "--session", "demo", "--no-stream",
                             *(["--vision"] if vision else []), "--max-context-bytes", str(CONTEXT_BYTES), *argv],
                            model_factory=lambda args: model)
            except SystemExit as exc:   # argparse: keep its message for the failure report
                code = exc.code
        return code, stdout.getvalue(), stderr.getvalue()

    def state(self, session="demo"):
        return SessionStore(self.db).load(session)

    def events(self, kind, session="demo"):
        return [event["data"] for event in SessionStore(self.db).events(session, limit=1000) if event["type"] == kind]

    def shots(self, request, image=SHOT):
        return [part for part in image_parts(request["messages"]) if digest(part[3]) == digest(image)]


class ImagesNeverTextTests(VisionCase):
    """V2."""

    # --- assertions shared by both flows ------------------------------------------------------------------

    def assertTextOnly(self, request, label):
        """The request's text part: no image data in any form, and within the byte budget."""
        text = without_images(request["messages"])
        self.assertEqual(text_leaks({"messages": text, "tools": request["tools"]}, self.fragments), [], label)
        self.assertLessEqual(input_bytes(text, request["tools"]), CONTEXT_BYTES, label)
        for index, role, media_type, data in image_parts(request["messages"]):
            # Image blocks are only in user messages (DeepSeek rejects them in assistant messages).
            self.assertEqual(role, "user", f"{label}: image block in a {role} message")
            self.assertIn(media_type, {"image/png", "image/jpeg", "image/gif", "image/webp"}, label)

    def assertShotAttachedOnce(self, request):
        shots = [part for part in image_parts(request["messages"]) if digest(part[3]) == digest(SHOT)]
        self.assertEqual(len(shots), 1, "the image must reach the model exactly once, as an image block")
        self.assertEqual(shots[0][2], "image/png")

    def assertNothingStored(self, sessions, stdout, stderr):
        # Every file the run left anywhere under the workspace: database (+ WAL/journal), spill files, the image
        # directory, checkpoints. Only the image's own bytes may be stored, never its base64.
        needles = [fragment.encode("ascii") for fragment in self.fragments]
        self.assertEqual(files_containing(self.root, needles), [])
        # The session database itself keeps metadata only: not even the raw bytes.
        raw = [SHOT[len(SHOT) // 3:len(SHOT) // 3 + 64], SHOT[2 * len(SHOT) // 3:2 * len(SHOT) // 3 + 64]]
        self.assertEqual(files_containing(self.root, raw, name_filter=lambda path: "sqlite" in path.name), [])
        store = SessionStore(self.db)
        for session_id in sessions:
            state = store.load(session_id)
            self.assertIsNotNone(state, session_id)
            ledger = {"messages": state.messages, "metadata": state.metadata,
                      "events": store.events(session_id, limit=1000),
                      "calls": store.calls(session_id, state.turn_id)}
            self.assertEqual(text_leaks(json.loads(json.dumps(ledger)), self.fragments), [], session_id)
        self.assertEqual(text_leaks([stdout, stderr], self.fragments), [])

    def view_result(self, state):
        results = [json.loads(message["content"]) for message in state.messages
                   if message.get("role") == "tool" and message.get("tool_call_id") == "v1"]
        self.assertEqual(len(results), 1)
        return results[0]

    # --- flows --------------------------------------------------------------------------------------------

    def test_one_shot_two_megabyte_png(self):
        self.assertGreater(len(SHOT), 2_000_000)
        model = VisionModel(images=[SHOT], agent=[
            {"content": None, "tool_calls": [call("v1", "view_image", {"path": "shot.png"})]},
            {"content": "Colourful noise."}])
        code, stdout, stderr = self.invoke(["describe shot.png"], model)
        self.assertEqual(code, 0, stderr)
        self.assertIn("Colourful noise.", stdout)

        requests = model.requests["agent"]
        self.assertEqual(len(requests), 2)
        self.assertIn("view_image", [tool["function"]["name"] for tool in requests[0]["tools"]])
        self.assertEqual(image_parts(requests[0]["messages"]), [])
        self.assertShotAttachedOnce(requests[1])
        for number, request in enumerate(model.all_requests()):
            self.assertTextOnly(request, f"request {number}")

        # The tool result -- in the session and in the request -- is metadata only.
        state = SessionStore(self.db).load("demo")
        self.assertEqual(state.status, "completed")
        result = self.view_result(state)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"], {"path": "shot.png", "sha256": digest(SHOT), "media_type": "image/png",
                                          "width": 820, "height": 820, "bytes": len(SHOT)})
        self.assertNothingStored(["demo"], stdout, stderr)

    def test_worker_image_never_reaches_the_main_agent(self):
        model = VisionModel(
            images=[SHOT],
            main=[{"content": None, "tool_calls": [call("d1", "delegate_task", {"task": "Describe shot.png"})]},
                  {"content": "已派出 w1。"}, {"content": "w1: colourful noise."}],
            agent=[{"content": None, "tool_calls": [call("v1", "view_image", {"path": "shot.png"})]},
                   {"content": "Colourful noise. shot.png"}])
        code, stdout, stderr = self.invoke(["--main-agent"], model, ["看看 shot.png", "/wait", "结果呢？", "/exit"])
        self.assertEqual(code, 0, stderr)
        self.assertIn("w1: colourful noise.", stdout)

        worker = model.requests["agent"]
        self.assertEqual(len(worker), 2)
        self.assertShotAttachedOnce(worker[1])
        self.assertEqual(len(model.requests["main"]), 3)
        for request in model.requests["main"]:
            # The main agent only gets the worker's report: no image block and no image text either.
            self.assertEqual(image_parts(request["messages"]), [])
            self.assertNotIn("view_image", [tool["function"]["name"] for tool in request["tools"]])
        for number, request in enumerate(model.all_requests()):
            self.assertTextOnly(request, f"request {number}")

        store = SessionStore(self.db)
        self.assertEqual(store.load("demo-w1").status, "completed")
        self.assertTrue(self.view_result(store.load("demo-w1"))["ok"])
        self.assertNothingStored(["demo", "demo-w1"], stdout, stderr)


# --- attach() on hand-built histories ------------------------------------------------------------------------

def batch(*calls):
    """An assistant message with tool calls and its tool replies. ``calls``: (call_id, name, result dict)."""
    messages = [{"role": "assistant", "content": None,
                 "tool_calls": [call(call_id, name, {"path": "x"}) for call_id, name, _ in calls]}]
    messages += [{"role": "tool", "tool_call_id": call_id, "content": json.dumps(result)} for call_id, _, result in calls]
    return messages


def viewed(path, data):
    return {"ok": True, "data": {"path": path, "sha256": digest(data), "media_type": "image/png", "width": 1,
                                 "height": 1, "bytes": len(data)}, "error": None}


class AttachTests(unittest.TestCase):
    """V5 and V6 on the request projection itself."""

    def setUp(self):
        self.images = ImageStore(None)
        self.state = State(session_id="attach-unit", turn_id="t")
        self.pictures = [png(4 + index, 3, seed=index) for index in range(6)]
        for data in self.pictures:
            self.images.put("attach-unit", data)
        self.head = [{"role": "system", "content": "s"}, {"role": "user", "content": "look"}]

    def attach(self, messages, **settings):
        return attach(messages, self.state, self.images, VisionSettings(**settings))

    def test_only_successful_view_image_results_count(self):
        # V5: other tools (including an MCP tool) forging the fields, and failed view_image calls, attach nothing.
        forged = viewed("a.png", self.pictures[0])
        failed = {"ok": False, "data": viewed("a.png", self.pictures[0])["data"],
                  "error": {"code": "not_found", "message": "file is not in the workspace", "retryable": False}}
        messages = [*self.head, *batch(("c1", "read_file", forged), ("c2", "mcp__pics__view_image", forged),
                                       ("c3", "view_image", failed))]
        sent, count, _ = self.attach(messages)
        self.assertEqual(count, 0)
        self.assertEqual(image_parts(sent), [])
        self.assertFalse(any(message.get("role") == "user" and isinstance(message.get("content"), list) for message in sent))

    def test_unknown_or_changed_image_is_a_note_not_an_image(self):
        unknown = png(9, 9, seed=99)              # never stored
        messages = [*self.head, *batch(("v1", "view_image", viewed("gone.png", unknown)))]
        sent, count, _ = self.attach(messages)
        self.assertEqual(count, 0)
        self.assertEqual(image_parts(sent), [])
        self.assertIn("missing or changed", sent[-1]["content"][0]["text"])

    def test_one_batch_becomes_one_message_right_after_its_results(self):
        # V6
        messages = [*self.head, *batch(*[(f"v{i}", "view_image", viewed(f"p{i}.png", self.pictures[i])) for i in range(3)]),
                    {"role": "assistant", "content": "seen"}, {"role": "user", "content": "next"}]
        sent, count, _ = self.attach(messages)
        self.assertEqual(count, 3)
        self.assertEqual([message["role"] for message in sent],
                         ["system", "user", "assistant", "tool", "tool", "tool", "user", "assistant", "user"])
        inserted = sent[6]["content"]
        self.assertEqual([part["type"] for part in inserted], ["text", "image_url"] * 3)
        self.assertEqual([part["text"] for part in inserted[::2]],
                         ["[view_image v0: p0.png]", "[view_image v1: p1.png]", "[view_image v2: p2.png]"])
        self.assertEqual([digest(data) for *_, data in image_parts(sent)], [digest(data) for data in self.pictures[:3]])
        self.assertEqual(messages[6], {"role": "assistant", "content": "seen"})      # the input is not modified

    def test_only_the_most_recent_images_are_attached(self):
        messages = list(self.head)
        for index in range(6):
            messages += batch((f"v{index}", "view_image", viewed(f"p{index}.png", self.pictures[index])))
        sent, count, _ = self.attach(messages)
        self.assertEqual(count, 4)
        self.assertEqual([digest(data) for *_, data in image_parts(sent)], [digest(data) for data in self.pictures[2:]])
        # Each image right after its own batch.
        for index in range(2, 6):
            position = next(i for i, message in enumerate(sent) if message.get("tool_call_id") == f"v{index}")
            self.assertEqual(digest(image_parts([sent[position + 1]])[0][3]), digest(self.pictures[index]))
        sent, count, _ = self.attach(messages, max_images=2)
        self.assertEqual([digest(data) for *_, data in image_parts(sent)], [digest(data) for data in self.pictures[4:]])

    def test_low_detail_and_disabled_notes(self):
        messages = [*self.head, *batch(("v1", "view_image", viewed("p.png", self.pictures[0])))]
        sent, _, _ = self.attach(messages, detail="low")
        self.assertEqual(sent[-1]["content"][1]["image_url"]["detail"], "low")
        sent, _, _ = self.attach(messages)
        self.assertNotIn("detail", sent[-1]["content"][1]["image_url"])
        sent, count, _ = attach(messages, self.state, self.images, VisionSettings(), enabled=False, off_reason="why")
        self.assertEqual((count, image_parts(sent)), (0, []))
        self.assertIn("turned off for this session (why)", sent[-1]["content"][0]["text"])

    def test_scrub_replaces_pasted_image_data_only(self):
        short = "QUJD" * 100                      # 400 characters of base64: left alone
        long_run = "QUJD" * 2600                  # 10.4 KB
        text = f"see data:image/png;base64,{'iVBO' * 50} and {long_run} and {short} and README.md"
        messages = [{"role": "user", "content": text},
                    {"role": "user", "content": [{"type": "text", "text": long_run},
                                                 {"type": "image_url", "image_url": {"url": "data:image/png;base64," + long_run}}]}]
        cleaned, changed = scrub(messages)
        self.assertEqual(changed, 2)
        self.assertEqual(cleaned[0]["content"], f"see [已省略 1 KB base64 数据] and [已省略 11 KB base64 数据] and {short} and README.md")
        self.assertEqual(cleaned[1]["content"][0]["text"], "[已省略 11 KB base64 数据]")
        self.assertEqual(cleaned[1]["content"][1], messages[1]["content"][1])   # image blocks are untouched


# --- end to end -----------------------------------------------------------------------------------------

def view(identifier, path="shot.png"):
    return {"content": None, "tool_calls": [call(identifier, "view_image", {"path": path})]}


def worker_step(messages):
    """A worker's script, from its own messages (two workers run at once): view the file named in the task,
    then answer."""
    task = next(message["content"] for message in messages if message["role"] == "user")
    if not any(message["role"] == "tool" for message in messages):
        path = task.split()[-1]
        return view("v-" + path.split(".")[0], path)
    return {"content": "seen " + task.split()[-1]}


class PlacementTests(VisionCase):
    def test_two_images_of_one_batch_in_one_message_after_the_results(self):
        # V6 through the CLI.
        other = png(50, 40, seed=5)
        (self.root / "other.png").write_bytes(other)
        model = VisionModel(images=[SHOT, other], agent=[
            {"content": None, "tool_calls": [call("v1", "view_image", {"path": "shot.png"}),
                                             call("v2", "view_image", {"path": "other.png"})]},
            {"content": "two pictures"}])
        code, _, stderr = self.invoke(["compare shot.png and other.png"], model)
        self.assertEqual(code, 0, stderr)
        messages = model.requests["agent"][1]["messages"]
        self.assertEqual([message["role"] for message in messages[-4:]], ["assistant", "tool", "tool", "user"])
        self.assertEqual([digest(part[3]) for part in image_parts(messages)], [digest(SHOT), digest(other)])
        self.assertEqual({part[0] for part in image_parts(messages)}, {len(messages) - 1})
        self.assertEqual(self.events("images_attached")[0]["count"], 2)

    def test_pasted_image_text_is_replaced_with_vision_on(self):
        # V7: on, a pasted data URL and a 10 KB base64 run never reach the model as text.
        pasted = "data:image/png;base64," + "iVBO" * 1500
        blob = "QUJD" * 2560
        model = VisionModel(agent=[{"content": "I see placeholders."}])
        code, _, stderr = self.invoke([f"what is this? {pasted} and {blob}"], model)
        self.assertEqual(code, 0, stderr)
        prompt = model.requests["agent"][0]["messages"][-1]["content"]
        self.assertEqual(prompt, "what is this? [已省略 6 KB base64 数据] and [已省略 10 KB base64 数据]")
        self.assertEqual(model.probes, [])
        self.assertEqual(self.events("images_attached")[0]["scrubbed_texts"], 1)
        # The session keeps what the user typed; only the request copy is scrubbed.
        self.assertIn(blob, self.state().messages[1]["content"])


class ProbeTests(VisionCase):
    """V8."""

    def test_passing_probe_runs_once_and_is_accounted(self):
        model = VisionModel(images=[SHOT], agent=[view("v1"), {"content": "noise"}])
        code, _, stderr = self.invoke(["look at shot.png"], model)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(model.probes), 1)
        probe = model.probes[0]
        self.assertEqual(probe["tools"], [])
        (part,) = image_parts(probe["messages"])
        self.assertEqual(part[1:3], ("user", "image/png"))
        self.assertLess(len(part[3]), 40_000)
        state = self.state()
        self.assertEqual(state.model_calls, 3)                                   # two requests and the probe
        self.assertEqual(state.total_tokens, 310 + 302 + 310)
        self.assertEqual([event["result"] for event in self.events("vision_probe")], ["passed"])
        self.assertEqual([event.get("purpose") for event in self.events("model_started")], [None, "vision_probe", None])
        self.assertNotIn("disabled", state.metadata.get("vision", {}))

        # A later turn of the same session in a new process: the recorded result is reused.
        new_process()
        other = png(30, 30, seed=3)
        (self.root / "other.png").write_bytes(other)
        again = VisionModel(images=[SHOT, other], agent=[view("v2", "other.png"), {"content": "another"}])
        code, _, stderr = self.invoke(["and other.png?"], again)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(again.probes, [])
        self.assertEqual(len(self.shots(again.requests["agent"][1], other)), 1)

    def test_workers_of_one_process_share_the_probe(self):
        other = png(30, 30, seed=3)
        (self.root / "other.png").write_bytes(other)
        model = VisionModel(
            images=[SHOT, other],
            main=[{"content": None, "tool_calls": [call("d1", "delegate_task", {"task": "Describe shot.png"}),
                                                   call("d2", "delegate_task", {"task": "Describe other.png"})]},
                  {"content": "两个都派出了。"}, {"content": "both done"}],
            agent=[worker_step] * 4)
        code, _, stderr = self.invoke(["--main-agent"], model, ["看两张图", "/wait", "结果？", "/exit"])
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(model.probes), 1)
        self.assertEqual(sum(len(self.shots(request)) + len(self.shots(request, other))
                             for request in model.requests["agent"]), 2)

    def assertTurnedOff(self, model, reason, stderr):
        self.assertTrue(all(self.shots(request) == [] for request in model.all_requests()),
                        "no real image may be sent after a failed probe")
        final = model.requests["agent"][1]["messages"][-1]
        self.assertEqual(final["role"], "user")
        self.assertIn("not attached: image sending is turned off", final["content"][0]["text"])
        state = self.state()
        self.assertEqual(state.status, "completed")
        self.assertTrue(state.metadata["vision"]["disabled"])
        self.assertEqual([event["reason"] for event in self.events("vision_disabled")], [reason])
        self.assertIn("image sending is turned off", stderr)
        return state

    def test_probe_billed_as_text_turns_vision_off_before_any_real_image(self):
        model = VisionModel(images=[SHOT], agent=[view("v1"), {"content": "cannot see it"}], probe_usage=(20_000, 2))
        code, _, stderr = self.invoke(["look at shot.png"], model)
        self.assertEqual(code, 0, stderr)
        state = self.assertTurnedOff(model, "billed_as_text", stderr)
        self.assertEqual(self.events("vision_probe")[0]["prompt_tokens"], 20_000)
        self.assertEqual(state.total_tokens, 310 + 20_002 + 310)                 # the probe is still charged
        # Later view_image calls fail with the reason.
        later = VisionModel(images=[SHOT], agent=[view("v2"), {"content": "ok"}])
        code, _, stderr = self.invoke(["again"], later)
        self.assertEqual(code, 0, stderr)
        result = json.loads(later.requests["agent"][1]["messages"][-1]["content"])
        self.assertEqual(result["error"]["code"], "permission_denied")
        self.assertIn("billed the probe image as text", result["error"]["message"])
        self.assertEqual(later.probes, [])

    def test_probe_rejected_with_400_means_unsupported(self):
        model = VisionModel(images=[SHOT], agent=[view("v1"), {"content": "no images here"}],
                            probe_error=BadRequestError("image input is not supported", status_code=400))
        code, _, stderr = self.invoke(["look at shot.png"], model)
        self.assertEqual(code, 0, stderr)
        self.assertTurnedOff(model, "unsupported", stderr)

    def test_probe_without_usage_does_not_pass(self):
        model = VisionModel(images=[SHOT], agent=[view("v1"), {"content": "no usage"}], probe_usage=None)
        code, _, stderr = self.invoke(["look at shot.png"], model)
        self.assertEqual(code, 0, stderr)
        self.assertTurnedOff(model, "no_usage", stderr)

    def test_probe_counts_against_the_model_call_limit(self):
        model = VisionModel(images=[SHOT], agent=[view("v1"), {"content": "never sent"}])
        code, _, _ = self.invoke(["--max-model-calls", "2", "look at shot.png"], model)
        self.assertNotEqual(code, 0)
        self.assertEqual(self.state().status, "max_model_calls_exceeded")
        self.assertEqual((len(model.requests["agent"]), len(model.probes)), (1, 1))
        self.assertEqual(self.state().model_calls, 2)

    def test_rejected_probe_is_not_unknown_usage_under_a_token_budget(self):
        model = VisionModel(images=[SHOT], agent=[view("v1"), {"content": "no images here"}],
                            probe_error=BadRequestError("image input is not supported", status_code=400))
        code, _, stderr = self.invoke(["--max-total-tokens", "100000", "look at shot.png"], model)
        self.assertEqual(code, 0, stderr)
        state = self.assertTurnedOff(model, "unsupported", stderr)
        self.assertEqual((state.unknown_usage_calls, state.model_calls, state.total_tokens), (0, 3, 620))


class ReconcileTests(VisionCase):
    """V9."""

    def test_inflated_prompt_tokens_fail_the_turn_and_turn_vision_off(self):
        model = VisionModel(images=[SHOT], agent=[view("v1"), {"content": "seen", "usage": (90_000, 5)}])
        code, _, stderr = self.invoke(["look at shot.png"], model)
        self.assertNotEqual(code, 0)
        self.assertEqual(len(self.shots(model.requests["agent"][1])), 1)       # the image was sent, then checked
        state = self.state()
        self.assertEqual(state.status, "failed")
        self.assertIn("供应商把图片按文字计费：prompt_tokens 90000，上限", state.error)
        limit = self.events("vision_disabled")[0]["limit"]
        self.assertIn(f"上限 {limit}", state.error)
        self.assertLess(limit, 90_000)
        self.assertTrue(state.metadata["vision"]["disabled"])
        self.assertEqual(state.total_tokens, 310 + 302 + 90_005)               # usage is still charged
        self.assertEqual(self.events("vision_disabled")[0]["reason"], "reconcile_billed_as_text")

    def test_normal_usage_passes(self):
        model = VisionModel(images=[SHOT], agent=[view("v1"), {"content": "seen", "usage": (1_500, 5)}])
        code, _, stderr = self.invoke(["look at shot.png"], model)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.events("vision_disabled"), [])


class ResumeTests(VisionCase):
    """V10."""

    def test_images_reattach_in_a_new_process(self):
        model = VisionModel(images=[SHOT], agent=[view("v1"), {"content": "noise"}])
        self.assertEqual(self.invoke(["look at shot.png"], model)[0], 0)
        new_process()
        later = VisionModel(images=[SHOT], agent=[{"content": "still noise"}])
        code, _, stderr = self.invoke(["describe it once more"], later)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(self.shots(later.requests["agent"][0])), 1)
        self.assertEqual(later.probes, [])

    def test_changed_stored_image_is_not_attached(self):
        model = VisionModel(images=[SHOT], agent=[view("v1"), {"content": "noise"}])
        self.assertEqual(self.invoke(["look at shot.png"], model)[0], 0)
        stored = self.db.parent / "images" / "demo" / digest(SHOT)
        self.assertEqual(stored.read_bytes(), SHOT)
        stored.write_bytes(png(820, 820, seed=1))
        later = VisionModel(images=[SHOT], agent=[{"content": "lost it"}])
        code, _, stderr = self.invoke(["describe it once more"], later)
        self.assertEqual(code, 0, stderr)
        request = later.requests["agent"][0]
        self.assertEqual(image_parts(request["messages"]), [])
        self.assertIn("missing or changed", json.dumps(request["messages"], ensure_ascii=False))

    def test_unfinished_vision_turn_needs_the_same_settings(self):
        model = VisionModel(images=[SHOT], agent=[view("v1"), BadRequestError("upstream broke", status_code=400)])
        code, _, _ = self.invoke(["--model-retries", "0", "look at shot.png"], model)
        self.assertNotEqual(code, 0)
        self.assertEqual(self.state().status, "failed")
        same = ["--resume", "--model-retries", "0"]            # retries are part of the runtime contract too
        code, _, stderr = self.invoke(same, VisionModel(), vision=False)
        self.assertNotEqual(code, 0)
        self.assertIn("configuration changed", stderr)
        code, _, stderr = self.invoke([*same, "--vision-max-images", "2"], VisionModel())
        self.assertNotEqual(code, 0)
        self.assertIn("configuration changed", stderr)
        resumed = VisionModel(images=[SHOT], agent=[{"content": "noise after all"}])
        code, stdout, stderr = self.invoke(same, resumed)
        self.assertEqual(code, 0, stderr)
        self.assertIn("noise after all", stdout)
        self.assertEqual(len(self.shots(resumed.requests["agent"][0])), 1)


if __name__ == "__main__":
    unittest.main()

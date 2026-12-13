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

from baseagent.kernel.context import input_bytes
from baseagent.main import main
from baseagent.session import SessionStore

# 820 x 820 RGB noise: about 2 MB on disk, under the 3.75 MB file and 8000-pixel limits.
SHOT = png(820, 820, seed=2026)
CONTEXT_BYTES = 60_000


class ImagesNeverTextTests(unittest.TestCase):
    """V2."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / ".state" / "sessions.sqlite3"
        (self.root / "shot.png").write_bytes(SHOT)
        self.fragments = base64_fragments(SHOT)

    def invoke(self, argv, model, inputs=()):
        lines = iter(inputs)
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("builtins.input", side_effect=lambda prompt="": next(lines)), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = main(["--root", str(self.root), "--db", str(self.db), "--session", "demo", "--no-stream",
                             "--vision", "--max-context-bytes", str(CONTEXT_BYTES), *argv],
                            model_factory=lambda args: model)
            except SystemExit as exc:   # argparse: keep its message for the failure report
                code = exc.code
        return code, stdout.getvalue(), stderr.getvalue()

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


if __name__ == "__main__":
    unittest.main()

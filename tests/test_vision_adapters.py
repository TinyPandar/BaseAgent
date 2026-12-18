"""Image blocks in the provider adapters, recordings and the side chat (README plan/vision). Offline only.

V11 | Anthropic: tool_result blocks first, then the image blocks, in one user message; correct media type;
      requests without images unchanged; any other content part is a BadRequestError.
V12 | OpenAI-compatible (DeepSeek included): image blocks pass through unchanged; --image-detail low reaches
      the blocks; streamed and whole requests carry the same messages.
V13 | Recordings keep sha256 placeholders instead of base64; replay matches strictly; existing cassettes
      still replay (tests/test_cassette.py and tests/test_real_cassettes.py run unchanged).
V14 | After a turn with an image, /side sends no image block and no base64 text.
"""

import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import config_isolation  # noqa: F401 -- no real .env or trust store, also under unittest
from vision_helpers import (VisionModel, base64_fragments, call, digest, image_parts, png, text_leaks)

from baseagent.agent import vision as vision_module
from baseagent.agent.side import RequestTap, _render
from baseagent.agent.state import State
from baseagent.kernel.errors import BadRequestError
from baseagent.llm.adapters import AnthropicModel, OpenAICompatModel
from baseagent.llm.response import ModelResponse, TokenUsage
from baseagent.testing import CassetteMismatch, CassetteModel

IMAGE = png(64, 48, seed=11)
URL = "data:image/png;base64," + base64.b64encode(IMAGE).decode("ascii")


def history(*, detail=None):
    """A history right after view_image, as agent/vision.py builds the request copy."""
    image = {"url": URL, **({"detail": detail} if detail else {})}
    return [{"role": "system", "content": "be brief"},
            {"role": "user", "content": "what is in a.png?"},
            {"role": "assistant", "content": None, "tool_calls": [call("v1", "view_image", {"path": "a.png"})]},
            {"role": "tool", "tool_call_id": "v1", "content": json.dumps({"ok": True, "data": {"path": "a.png"}, "error": None})},
            {"role": "user", "content": [{"type": "text", "text": "[view_image v1: a.png]"},
                                         {"type": "image_url", "image_url": image}]}]


TOOLS = [{"type": "function", "function": {"name": "view_image", "description": "view",
                                           "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}]


class AnthropicTests(unittest.TestCase):
    """V11."""

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"VISION_TEST_KEY": "test"}))
        self.model = AnthropicModel("claude-test", api_key_env="VISION_TEST_KEY")

    def test_tool_result_then_image_in_one_user_message(self):
        payload = self.model._payload(history(), TOOLS)
        self.assertEqual(payload["system"], [{"type": "text", "text": "be brief"}])
        self.assertEqual([turn["role"] for turn in payload["messages"]], ["user", "assistant", "user"])
        last = payload["messages"][-1]["content"]
        self.assertEqual([block["type"] for block in last], ["tool_result", "text", "image"])
        self.assertEqual(last[0]["tool_use_id"], "v1")
        self.assertEqual(last[1], {"type": "text", "text": "[view_image v1: a.png]"})
        self.assertEqual(last[2], {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                               "data": base64.b64encode(IMAGE).decode("ascii")}})
        # The image data is only in the image block.
        text = json.dumps([block for turn in payload["messages"] for block in turn["content"] if block["type"] != "image"])
        self.assertNotIn(base64_fragments(IMAGE, count=1)[0], text)

    def test_requests_without_images_are_unchanged(self):
        messages = [*history()[:4], {"role": "assistant", "content": "a small picture"},
                    {"role": "user", "content": "thanks"}]
        self.assertEqual(self.model._payload(messages, TOOLS), {
            "model": "claude-test", "max_tokens": 512,
            "system": [{"type": "text", "text": "be brief"}],
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "what is in a.png?"}]},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "v1", "name": "view_image",
                                                   "input": {"path": "a.png"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "v1",
                                              "content": messages[3]["content"]}]},
                {"role": "assistant", "content": [{"type": "text", "text": "a small picture"}]},
                {"role": "user", "content": [{"type": "text", "text": "thanks"}]}],
            "tools": [{"name": "view_image", "description": "view",
                       "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}}}]})

    def test_other_parts_are_rejected(self):
        bad_parts = [{"type": "input_audio", "input_audio": {"data": "AAAA", "format": "wav"}},
                     {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
                     {"type": "image_url", "image_url": {"url": "data:image/svg+xml;base64,PHN2Zz4="}},
                     {"type": "image_url", "image_url": {"url": "data:image/png;base64,"}},
                     "plain string part"]
        for part in bad_parts:
            with self.subTest(part=part), self.assertRaises(BadRequestError):
                self.model._payload([{"role": "user", "content": [part]}], [])
        with self.assertRaises(BadRequestError):
            self.model._payload([{"role": "assistant", "content": [{"type": "text", "text": "x"}]}], [])
        with self.assertRaises(BadRequestError):
            self.model._payload([{"role": "tool", "tool_call_id": "v1", "content": [{"type": "text", "text": "x"}]}], [])


class OpenAICompatibleTests(unittest.TestCase):
    """V12."""

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"VISION_TEST_KEY": "test"}))
        self.model = OpenAICompatModel("deepseek-flash", api_key_env="VISION_TEST_KEY",
                                       base_url="https://api.deepseek.com")

    def test_image_blocks_pass_through_for_whole_and_streamed_requests(self):
        for detail in (None, "low"):
            messages = history(detail=detail)
            whole = self.model.request_kwargs(messages, TOOLS)
            streamed = self.model.request_kwargs(messages, TOOLS, stream=True)
            self.assertEqual(whole["messages"], messages)
            self.assertEqual(streamed["messages"], whole["messages"])
            self.assertEqual(whole["messages"][-1]["content"][1]["image_url"].get("detail"), detail)

    def test_image_detail_low_reaches_every_image_block(self):
        vision_module._process_probes.clear()
        self.addCleanup(vision_module._process_probes.clear)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "a.png").write_bytes(IMAGE)
            model = VisionModel(images=[IMAGE], agent=[
                {"content": None, "tool_calls": [call("v1", "view_image", {"path": "a.png"})]}, {"content": "seen"}])
            import contextlib
            import io

            from baseagent.main import main
            stderr = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
                code = main(["--root", str(root), "--db", str(root / ".state" / "s.sqlite3"), "--session", "demo",
                             "--vision", "--image-detail", "low", "look at a.png"], model_factory=lambda args: model)
            self.assertEqual(code, 0, stderr.getvalue())
            blocks = [part for request in model.all_requests() for message in request["messages"]
                      if isinstance(message.get("content"), list) for part in message["content"]
                      if part.get("type") == "image_url"]
            self.assertEqual(len(blocks), 2)                     # the probe and the real image
            self.assertTrue(all(block["image_url"]["detail"] == "low" for block in blocks))


class FakeLive:
    model_name = "synthetic"
    generation_params = {"temperature": 0}
    max_completion_tokens = 16

    def __init__(self):
        self.seen = []

    def complete(self, messages, tools=None):
        self.seen.append(messages)
        return ModelResponse({"role": "assistant", "content": "a picture"}, TokenUsage(3, 2, 5))


class CassetteTests(unittest.TestCase):
    """V13."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "vision.jsonl"

    def test_recording_keeps_a_digest_and_replay_matches_strictly(self):
        live = FakeLive()
        with CassetteModel(self.path, live, mode="record") as model:
            self.assertEqual(model.complete(history(), TOOLS).message["content"], "a picture")
        self.assertEqual(image_parts(live.seen[0])[0][3], IMAGE)       # the live model got the real image
        recorded = self.path.read_text(encoding="utf-8")
        self.assertIn("sha256:" + digest(IMAGE), recorded)
        self.assertEqual(text_leaks(json.loads("[" + ",".join(recorded.splitlines()) + "]"),
                                    base64_fragments(IMAGE)), [])
        with CassetteModel(self.path, mode="replay") as model:
            self.assertEqual(model.complete(history(), TOOLS).message["content"], "a picture")
        other = history()
        other[-1]["content"][1]["image_url"]["url"] = "data:image/png;base64," + base64.b64encode(png(64, 48, seed=12)).decode()
        replay = CassetteModel(self.path, mode="replay")
        with self.assertRaises(CassetteMismatch) as raised:
            replay.complete(other, TOOLS)
        self.assertIn("operation 0", str(raised.exception))
        self.assertNotIn(base64_fragments(IMAGE, count=1)[0], str(raised.exception))

    def test_requests_without_images_hash_as_before(self):
        from baseagent.testing.cassette import _without_image_data
        plain = {"messages": history()[:4], "tools": TOOLS}
        self.assertEqual(_without_image_data(plain), plain)


class SideChatTests(unittest.TestCase):
    """V14."""

    def test_request_tap_keeps_notes_instead_of_images(self):
        tap = RequestTap()
        state = State(session_id="demo", turn_id="t1", messages=history()[:4])
        tap.sent(state, history(), TOOLS)
        kept = json.loads(tap.latest("demo").messages_json)
        self.assertEqual(image_parts(kept), [])
        self.assertEqual(kept[-1]["content"], [{"type": "text", "text": "[view_image v1: a.png]"},
                                               {"type": "text", "text": "[图片：a.png，侧聊不附图]"}])
        self.assertEqual(text_leaks(kept, base64_fragments(IMAGE)), [])

    def test_render_never_prints_image_data(self):
        lines = _render(history(), 4000)
        self.assertIn("用户：[view_image v1: a.png]\n[图片，侧聊不附图]", lines)
        self.assertEqual(text_leaks(lines, base64_fragments(IMAGE)), [])

    def test_side_question_after_an_image_turn(self):
        from chat_helpers import ChatTestCase  # noqa: F401 -- imported for its frontend helpers below
        from side_fakes import Reply, SideRouter
        from test_side_frontends import CliTests
        vision_module._process_probes.clear()
        self.addCleanup(vision_module._process_probes.clear)

        class Case(CliTests):
            def runTest(inner):  # noqa: N805 -- a nested TestCase run explicitly
                inner.setUp()
                try:
                    (inner.root / "a.png").write_bytes(IMAGE)
                    model = SideRouter(VisionModel(images=[IMAGE], agent=[
                        {"content": None, "tool_calls": [call("v1", "view_image", {"path": "a.png"})]},
                        {"content": "a noisy picture"}]), side=[Reply("it was noise")])
                    session = inner.session(["--session", "demo", "--no-main-agent", "--vision"], model)
                    out, _ = inner.run_cli(session, ["look at a.png", "/side what was in it?", "/side-end", "/exit"],
                                           concurrent=False)
                    self.assertIn("[侧聊] it was noise", out)
                    self.assertEqual(len(model.side_seen), 1)
                    messages, tools = model.side_seen[0]
                    self.assertEqual(image_parts(messages), [])
                    self.assertEqual(text_leaks([messages, tools], base64_fragments(IMAGE)), [])
                    self.assertIn("侧聊不附图", json.dumps(messages, ensure_ascii=False))
                    self.assertEqual(len(self.real_images(model.inner)), 1)   # the main turn did see it
                finally:
                    inner.doCleanups()

        result = unittest.TestResult()
        Case().run(result)
        self.assertEqual(result.errors + result.failures, [])

    @staticmethod
    def real_images(model):
        return [part for request in model.requests["agent"] for part in image_parts(request["messages"])
                if digest(part[3]) == digest(IMAGE)]


if __name__ == "__main__":
    unittest.main()

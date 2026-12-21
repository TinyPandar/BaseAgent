"""Byte-identity baseline for ``--vision`` off (README plan/vision, V1).

Each scenario drives the real CLI (``main``) with a recording fake model and captures everything the model
and the session ledger see: every request's messages and full tool specs, the inputs of the stored runtime
contract (tool specs, retry_safe/contextual sets, capability contract, runtime config) and the ordered
events. Only run-specific values are replaced: the temporary workspace path, timestamps, durations and
generated 32-hex ids. Anything else that changes shows up as a difference.

``fixtures/vision_off_baseline.json`` was written by this module from code WITHOUT the vision feature: first
from the plan/vision branch point (de970665a560be915c6137d9e90e6b86339da4b9), then, when plan/vision was merged,
re-recorded from master 0564760 (the merge's other parent, before the merge), because master had changed chat
and worker texts in between. When the context-engineering commits were rebased onto it, re-recorded once more from
63d0921 (those commits before the rebase, still without vision), because they add the /context chat line
and delegate_task's with_context parameter. It is the "现在" of V1: never regenerate it from code that contains vision to make
a vision change pass. Regenerate only from a checkout without the change under test, for a deliberate change
unrelated to vision, reviewed on its own::

    uv run python tests/vision_baseline.py --write
"""

import base64
import contextlib
import io
import json
import random
import re
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

import config_isolation  # noqa: F401 -- no real .env or trust store, also under unittest

import baseagent.agent.agent as agent_module
from baseagent.llm.response import ModelResponse, TokenUsage
from baseagent.main import main
from baseagent.session import SessionStore

FIXTURE = Path(__file__).with_name("fixtures") / "vision_off_baseline.json"
SOURCE = ("63d0921 (the context-engineering commits before their rebase onto the plan/vision merge), "
          "without any vision code; "
          "written by tests/vision_baseline.py")
SCENARIOS = ("one_shot", "one_shot_pasted", "chat", "worker")
README = "# Demo\n\nA small workspace for the vision baseline.\n"
SAMPLE = "def add(a, b):\n    return a + b\n"
original_contract = agent_module.runtime_contract


def pasted_base64(size, seed):
    return base64.b64encode(random.Random(seed).randbytes(size * 3 // 4)).decode("ascii")


# A user who pastes image data as text (V7, off path): with --vision off it must reach the model unchanged.
PASTED_PROMPT = ("What is in this screenshot? data:image/png;base64," + pasted_base64(6000, 1)
                 + "\nAnd this blob: " + pasted_base64(10240, 2))


def caller(tool_names):
    return "main" if "delegate_task" in set(tool_names) else "agent"


def call(identifier, name, arguments):
    return {"id": identifier, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


class Recorder:
    """Thread-safe scripted model that records every request (a JSON round-trip, so a deep copy).

    Requests offering ``delegate_task`` are the main agent's; the others are the single agent's or a
    worker's. They are kept per caller because the main agent and a worker run on different threads. Every
    response reports usage, so usage events are part of the baseline.
    """

    def __init__(self, main=(), agent=()):
        self.scripts = {"main": list(main), "agent": list(agent)}
        self.lock = threading.Lock()
        self.requests = {"main": [], "agent": []}

    def complete_with_control(self, messages, tools, *, cancellation=None, timeout=None):
        role = caller(tool["function"]["name"] for tool in tools)
        with self.lock:
            self.requests[role].append({"messages": json.loads(json.dumps(messages)),
                                        "tools": json.loads(json.dumps(tools))})
            step = self.scripts[role].pop(0)
        message = {"role": "assistant", "content": step.get("content")}
        if step.get("tool_calls"):
            message["tool_calls"] = step["tool_calls"]
        return ModelResponse(message, TokenUsage(120, 30, 150))


# Two read tools in one batch, then an answer: the tool results are part of the next request.
AGENT_STEPS = (
    {"content": None, "tool_calls": [call("c1", "read_file", {"path": "README.md"}),
                                     call("c2", "glob", {"pattern": "*.py"})]},
    {"content": "README describes a demo; sample.py defines add."},
)


def scenario(name):
    """-> (model scripts, extra argv, typed chat lines)."""
    if name == "one_shot":
        return {"agent": AGENT_STEPS}, ["summarize the workspace"], []
    if name == "one_shot_pasted":
        return {"agent": [{"content": "I can only see text here."}]}, [PASTED_PROMPT], []
    if name == "chat":
        # Plain continuous chat (single agent): two turns, the second one sees the first.
        return ({"agent": [*AGENT_STEPS, {"content": "Still the same two files."}]},
                ["--no-main-agent"], ["summarize the workspace", "anything else?", "/exit"])
    if name == "worker":
        # Main-agent chat: a read-only worker does the reading; its result is pushed into the next turn.
        return ({"main": [{"content": None, "tool_calls": [call("d1", "delegate_task",
                                                                 {"task": "Read README.md and sample.py"})]},
                          {"content": "已派出 w1。"}, {"content": "w1 says: a demo with add()."}],
                 "agent": AGENT_STEPS},
                ["--main-agent"], ["读一下工作区", "/wait", "结果呢？", "/exit"])
    raise ValueError(name)


def run(name, root, extra_argv=(), before=None):
    """Run one scenario in ``root`` and return the raw (not yet normalized) capture.

    ``extra_argv`` goes before the scenario's own arguments; ``before(root)`` may prepare more files.
    """
    root = Path(root)
    # Bytes, not write_text: Windows text mode would write CRLF and change the hashes in tool results.
    (root / "README.md").write_bytes(README.encode("utf-8"))
    (root / "sample.py").write_bytes(SAMPLE.encode("utf-8"))
    if before is not None:
        before(root)
    db = root / ".state" / "sessions.sqlite3"
    scripts, argv, inputs = scenario(name)
    model = Recorder(**scripts)
    lines = iter(inputs)
    contracts = {"main": [], "agent": []}
    lock = threading.Lock()

    def recording_contract(tools, system_prompt, runtime_config):
        # The stored contract only keeps digests, and the capability part holds absolute paths, so the
        # digests differ per temporary directory. Its inputs are recorded instead.
        role = caller(spec["function"]["name"] for spec in tools.specs())
        with lock:
            contracts[role].append({"tools": json.loads(json.dumps(tools.contract())), "system_prompt": system_prompt,
                                    "runtime": json.loads(json.dumps(runtime_config))})
        return original_contract(tools, system_prompt, runtime_config)

    stdout, stderr = io.StringIO(), io.StringIO()
    with patch("builtins.input", side_effect=lambda prompt="": next(lines)), \
            patch.object(agent_module, "runtime_contract", recording_contract), \
            contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        try:
            code = main(["--root", str(root), "--db", str(db), "--session", "demo", "--no-stream", *extra_argv,
                         *argv], model_factory=lambda args: model)
        except SystemExit as exc:   # an unknown option: keep it comparable instead of ending the test run
            code = exc.code
    events = {}
    if db.exists():
        store = SessionStore(db)
        for session_id in ("demo", "demo-w1"):
            if store.load(session_id) is not None:
                # Sequence numbers are global across sessions and a worker runs on its own thread, so their
                # interleaving is not deterministic. The per-session order is; the list keeps it.
                events[session_id] = [{key: value for key, value in event.items() if key != "sequence"}
                                      for event in store.events(session_id, limit=1000)]
    return {"exit_code": code, "requests": model.requests, "contracts": contracts, "events": events,
            "stdout": stdout.getvalue(), "stderr": stderr.getvalue()}


# --- normalization -------------------------------------------------------------------------------------

VOLATILE_KEYS = {"timestamp", "duration_seconds"}
# Facts about the environment, not about behavior: the digest of the harness source bytes (every code change,
# and a CRLF checkout, changes it by design: that is how resuming detects new code) and installed versions.
ENVIRONMENT_KEYS = {"harness_source", "openai_version", "jsonschema_version"}
ISO_TIME = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:?\d{2})?")
HEX_ID = re.compile(r"\b[0-9a-f]{32}\b")
ROOTED_PATH = re.compile(r"<ROOT>((?:(?:\\\\|\\|/)[^\\/\s\"]+)+)")


def normalize(value, root):
    root = Path(root)
    spellings = sorted({str(root), str(root.resolve()), root.as_posix(), root.resolve().as_posix()},
                       key=len, reverse=True)
    ids = {}

    def text(value):
        for spelling in spellings:
            value = value.replace(spelling, "<ROOT>").replace(json.dumps(spelling)[1:-1], "<ROOT>")
        # Paths under the workspace use the host separator (protected database paths in the capability
        # contract); "/" lets a fixture recorded on Windows match elsewhere.
        value = ROOTED_PATH.sub(lambda match: "<ROOT>" + re.sub(r"\\\\|\\", "/", match.group(1)), value)
        value = ISO_TIME.sub("<TIME>", value)
        return HEX_ID.sub(lambda match: ids.setdefault(match.group(0), f"<ID{len(ids) + 1}>"), value)

    def walk(value):
        if isinstance(value, dict):
            return {key: "<VOLATILE>" if key in VOLATILE_KEYS and item is not None
                    else "<ENVIRONMENT>" if key in ENVIRONMENT_KEYS and isinstance(item, str) else walk(item)
                    for key, item in value.items()}
        if isinstance(value, list):
            return [walk(item) for item in value]
        return text(value) if isinstance(value, str) else value

    return walk(value)


def capture(name, extra_argv=(), before=None):
    with tempfile.TemporaryDirectory() as temp:
        return normalize(run(name, temp, extra_argv, before), temp)


def first_difference(expected, actual, path="$"):
    """A short description of the first place two JSON values differ, or None."""
    if type(expected) is not type(actual):
        return f"{path}: expected {type(expected).__name__} {_short(expected)}, got {type(actual).__name__} {_short(actual)}"
    if isinstance(expected, dict):
        for key in sorted(set(expected) | set(actual)):
            if key not in actual:
                return f"{path}.{key}: missing (expected {_short(expected[key])})"
            if key not in expected:
                return f"{path}.{key}: unexpected {_short(actual[key])}"
            found = first_difference(expected[key], actual[key], f"{path}.{key}")
            if found:
                return found
        return None
    if isinstance(expected, list):
        for index, (left, right) in enumerate(zip(expected, actual)):
            found = first_difference(left, right, f"{path}[{index}]")
            if found:
                return found
        if len(expected) != len(actual):
            return f"{path}: expected {len(expected)} items, got {len(actual)}"
        return None
    if expected != actual:
        if isinstance(expected, str):
            index = next((i for i, (a, b) in enumerate(zip(expected, actual)) if a != b), min(len(expected), len(actual)))
            return (f"{path}: strings differ at {index}: expected {_short(expected[max(0, index - 40):index + 80])}, "
                    f"got {_short(actual[max(0, index - 40):index + 80])}")
        return f"{path}: expected {_short(expected)}, got {_short(actual)}"
    return None


def _short(value):
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= 300 else text[:300] + "..."


def load_fixture():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))["scenarios"]


def dumps(value):
    return json.dumps(value, ensure_ascii=False, indent=1, sort_keys=True) + "\n"


if __name__ == "__main__":
    if sys.argv[1:] != ["--write"]:
        raise SystemExit("usage: python tests/vision_baseline.py --write")
    FIXTURE.write_text(dumps({"source": SOURCE, "scenarios": {name: capture(name) for name in SCENARIOS}}),
                       encoding="utf-8", newline="\n")
    print("wrote", FIXTURE)

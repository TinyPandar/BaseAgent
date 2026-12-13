"""Real-model smoke for a self-hosted OpenAI-compatible server (vLLM etc.); outside unittest discover.

Runs small real coding tasks through ``run_agent`` with the normal coding tools in temporary
workspaces and checks the result independently (files and test runs, not the model's word):

  write-function   create a module from a spec; the script imports and checks it
  fix-bug          make a failing unittest suite pass without touching the tests

Every model round is timed (wall clock per request, prompt/completion tokens, tool calls the
reply asked for), so tool calls, tool results going back and the multi-round loop are visible.
The report records the model, thinking mode, sampling, max_tokens, request timeout and limits.

Configuration comes only from the BASEAGENT_LLM_* environment (base URL, key, model, optional
EXTRA_BODY / GENERATION / MAX_TOKENS / TIMEOUT). ``--thinking on|off|both`` overrides
chat_template_kwargs.enable_thinking in EXTRA_BODY for the run; other EXTRA_BODY keys stay.

  python scripts/smoke_local_model.py --thinking both --report smoke-minicpm5.json
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from baseagent.agent import run_agent  # noqa: E402
from baseagent.main import initialize_model, model_run_metadata  # noqa: E402
from baseagent.middleware import AgentMiddleware  # noqa: E402
from baseagent.tools.workspace import Workspace, coding_tools  # noqa: E402

SYSTEM_PROMPT = """You are a coding agent working in the directory {root}. Use the tools to read, write
and run things; run_command takes an argv list without a shell. The Python interpreter is
{python}. Verify your work by running it, then reply with a short summary."""

TEXTSTATS_CHECK = """
import importlib, sys
sys.path.insert(0, sys.argv[1])
m = importlib.import_module("textstats")
assert m.word_count("a b  c\\n d") == 4, m.word_count("a b  c\\n d")
assert m.word_count("") == 0
assert m.top_words("the cat the dog the cat", 2) == [("the", 3), ("cat", 2)], m.top_words("the cat the dog the cat", 2)
assert m.top_words("B a b A", 1) == [("a", 2)] or m.top_words("B a b A", 1) == [("b", 2)]
print("ok")
"""

CALC = '''def mean(values):
    return sum(values) / len(values) + 1


def median(values):
    ordered = sorted(values)
    middle = len(ordered) // 2
    return ordered[middle]
'''

TEST_CALC = '''import unittest

from calc import mean, median


class CalcTests(unittest.TestCase):
    def test_mean(self):
        self.assertEqual(mean([1, 2, 3, 4]), 2.5)

    def test_median_odd(self):
        self.assertEqual(median([3, 1, 2]), 2)

    def test_median_even(self):
        self.assertEqual(median([4, 1, 3, 2]), 2.5)

    def test_empty(self):
        with self.assertRaises(ValueError):
            mean([])


if __name__ == "__main__":
    unittest.main()
'''


def setup_write_function(root):
    return ("Create textstats.py with two functions: word_count(text) returning the number of "
            "whitespace-separated words, and top_words(text, n) returning the n most common words, "
            "lowercased, as a list of (word, count) tuples sorted by count descending, then word "
            "ascending. Then run a quick check with Python to confirm it works.")


def check_write_function(root):
    run = subprocess.run([sys.executable, "-I", "-c", TEXTSTATS_CHECK, str(root)], capture_output=True, text=True,
                         timeout=60)
    return run.returncode == 0, (run.stdout + run.stderr).strip()[-600:]


def setup_fix_bug(root):
    (root / "calc.py").write_text(CALC, encoding="utf-8")
    (root / "test_calc.py").write_text(TEST_CALC, encoding="utf-8")
    return ("The unit tests in test_calc.py fail. Fix calc.py so that all tests pass "
            "(run them with python -m unittest -v). Do not modify test_calc.py.")


def check_fix_bug(root):
    if (root / "test_calc.py").read_text(encoding="utf-8") != TEST_CALC:
        return False, "test_calc.py was modified"
    run = subprocess.run([sys.executable, "-m", "unittest", "-v"], cwd=root, capture_output=True, text=True,
                         timeout=60)
    return run.returncode == 0, (run.stdout + run.stderr).strip()[-600:]


TASKS = {"write-function": (setup_write_function, check_write_function),
         "fix-bug": (setup_fix_bug, check_fix_bug)}


class RoundTimer(AgentMiddleware):
    """Outermost model wrapper: one record per model request."""

    def __init__(self):
        self.rounds = []
        self.lock = threading.Lock()

    def wrap_model_call(self, request, handler):
        state = request.state
        before = (state.prompt_tokens, state.completion_tokens)
        started = time.monotonic()
        error = None
        try:
            response = handler(request)
            return response
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"[:300]
            raise
        finally:
            elapsed = time.monotonic() - started
            record = {"round": len(self.rounds) + 1, "seconds": round(elapsed, 3),
                      "prompt_tokens": state.prompt_tokens - before[0],
                      "completion_tokens": state.completion_tokens - before[1]}
            if error:
                record["error"] = error
            elif completion := record["completion_tokens"]:
                record["tokens_per_second"] = round(completion / elapsed, 1) if elapsed > 0 else None
            with self.lock:
                self.rounds.append(record)


def annotate_rounds(rounds, messages):
    """Attach to each successful round the tool calls its reply asked for (from the transcript)."""
    replies = [m for m in messages if m.get("role") == "assistant"]
    successful = [r for r in rounds if "error" not in r]
    for record, reply in zip(successful, replies):
        record["tool_calls"] = [(call.get("function") or {}).get("name") for call in reply.get("tool_calls") or []]
        if not record["tool_calls"]:
            record["reply_chars"] = len(reply.get("content") or "")


def tool_results_sent(messages):
    """Tool results that went back to the model, and the error ones (code + start of the message)."""
    results = [m for m in messages if m.get("role") == "tool"]
    errors = []
    for message in results:
        try:
            value = json.loads(message.get("content") or "{}")
        except ValueError:
            continue
        if isinstance(value, dict) and value.get("ok") is False:
            error = value.get("error") or {}
            errors.append(f"{error.get('code')}: {str(error.get('message'))[:120]}")
    return len(results), errors


def run_task(name, *, max_steps, max_tool_calls, max_duration):
    setup, check = TASKS[name]
    with tempfile.TemporaryDirectory(prefix=f"baseagent-smoke-{name}-") as directory:
        root = Path(directory).resolve()
        prompt = setup(root)
        workspace = Workspace(root, allow_write=True, allow_command=True, max_command_timeout=120)
        timer = RoundTimer()
        model = initialize_model()
        started = time.monotonic()
        try:
            state = run_agent(model, prompt, tools=coding_tools(workspace), middleware=[timer],
                              system_prompt=SYSTEM_PROMPT.format(root=root, python=sys.executable),
                              max_steps=max_steps, max_model_calls=max_steps, max_tool_calls=max_tool_calls,
                              max_duration_seconds=max_duration, workspace_root=root)
        finally:
            model.close()
        elapsed = time.monotonic() - started
        passed, evidence = check(root)
        sent, failed = tool_results_sent(state.messages)
        annotate_rounds(timer.rounds, state.messages)
        final = next((m.get("content") for m in reversed(state.messages) if m.get("role") == "assistant"), None)
        seconds = [r["seconds"] for r in timer.rounds]
        return {"task": name, "passed": passed, "evidence": evidence, "run_status": str(state.status),
                "error": state.error, "steps": state.step, "model_calls": state.model_calls,
                "tool_calls": state.tool_calls, "tool_results_sent": sent, "tool_result_errors": failed,
                "prompt_tokens": state.prompt_tokens, "completion_tokens": state.completion_tokens,
                "elapsed_sec": round(elapsed, 2),
                "round_seconds": {"count": len(seconds), "total": round(sum(seconds), 2),
                                  "mean": round(sum(seconds) / len(seconds), 2) if seconds else None,
                                  "max": max(seconds) if seconds else None},
                "rounds": timer.rounds, "final_reply": (final or "")[:500]}


def with_thinking(mode):
    body = json.loads(os.environ.get("BASEAGENT_LLM_EXTRA_BODY") or "{}")
    kwargs = dict(body.get("chat_template_kwargs") or {})
    kwargs["enable_thinking"] = mode == "on"
    body["chat_template_kwargs"] = kwargs
    os.environ["BASEAGENT_LLM_EXTRA_BODY"] = json.dumps(body)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--thinking", choices=["on", "off", "both", "env"], default="env",
                        help="enable_thinking for the run (env: keep BASEAGENT_LLM_EXTRA_BODY as it is)")
    parser.add_argument("--task", action="append", choices=sorted(TASKS), help="default: all tasks")
    parser.add_argument("--max-steps", type=int, default=20)
    parser.add_argument("--max-tool-calls", type=int, default=40)
    parser.add_argument("--max-duration", type=float, default=900.0, help="seconds per task")
    parser.add_argument("--report", type=Path, help="also write the JSON report here")
    args = parser.parse_args(argv)
    missing = [name for name in ("BASEAGENT_LLM_BASE_URL", "BASEAGENT_LLM_API_KEY", "BASEAGENT_LLM_MODEL")
               if not os.environ.get(name)]
    if missing:
        print("local model smoke FAILED: missing environment variables: " + ", ".join(missing), file=sys.stderr)
        return 2
    modes = {"both": ["off", "on"], "env": [None]}.get(args.thinking, [args.thinking])
    runs = []
    for mode in modes:
        if mode is not None:
            with_thinking(mode)
        settings = model_run_metadata()
        for name in args.task or sorted(TASKS):
            result = run_task(name, max_steps=args.max_steps, max_tool_calls=args.max_tool_calls,
                              max_duration=args.max_duration)
            result["model_settings"] = settings
            runs.append(result)
            print(json.dumps({key: result[key] for key in ("task", "passed", "run_status", "model_calls",
                                                          "tool_calls", "tool_results_sent", "elapsed_sec",
                                                          "round_seconds")}
                             | {"thinking": settings.get("thinking"), "tool_result_errors": len(result["tool_result_errors"])},
                             ensure_ascii=False), flush=True)
    report = {"limits": {"max_steps": args.max_steps, "max_model_calls": args.max_steps,
                         "max_tool_calls": args.max_tool_calls, "max_duration_sec": args.max_duration},
              "passed": sum(run["passed"] for run in runs), "total": len(runs), "runs": runs}
    if args.report:
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    sys.exit(main())

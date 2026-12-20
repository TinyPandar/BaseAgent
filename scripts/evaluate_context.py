"""Offline context benchmark: legacy vs layered request layout (docs/context.md). No provider calls.

A scripted model drives the real ``run_agent`` with the CLI's context middleware (execution guidance,
repository rules and plan) and real workspace tools over generated files. Every request is recorded and
measured; facts planted early are checked at the end of each scenario.

Scenarios
  long_dialogue   14 user turns: a goal with constraints, an early decision, large file reads, plan updates;
                  several compactions. The last request must still carry (or point to) the early facts.
  very_long_task  150 steps under a 40 KB limit: pointers alone outgrow it (in-turn summaries)
  long_task       one user turn of 90 steps over 40 files of 6-12 KB, an early failing call and an early
                  marker; the context limit is reached many times.
  subagent        what delegate_task(with_context=...) hands a subagent after long_dialogue.

Metrics (per layout)
  facts           planted facts present in the last request, findable by one search_history / read_history
                  call (retrievable), or lost
  tokens          estimated tokens per request (mean, max)
  prefix_reuse    mean share of each request equal to the previous one from the start (what a provider's
                  prefix cache can reuse), and how often it was under 50%
  cliffs          requests where the hard limit had to omit or drop history (ContextPolicy)

  python scripts/evaluate_context.py --report context-report.json
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from baseagent.agent import run_agent  # noqa: E402
from baseagent.agent.assembly import TokenCounter, classify, inherited_context, prefix_reuse  # noqa: E402
from baseagent.capabilities.assembly import HISTORY_SEARCH, assemble_capabilities  # noqa: E402
from baseagent.kernel.context import encoded  # noqa: E402
from baseagent.middleware.execution_guidance import ExecutionGuidanceMiddleware  # noqa: E402
from baseagent.middleware.repository import RepositoryMiddleware  # noqa: E402
from baseagent.session import SessionStore  # noqa: E402
from baseagent.tools.context import ToolContext  # noqa: E402
from baseagent.tools.memory import search_history  # noqa: E402
from baseagent.tools.workspace import Workspace  # noqa: E402

GOAL = "给 src/calc.py 增加 divide(a, b)"
CONSTRAINTS = ("绝对不能修改 tests/test_calc.py", "除数为 0 时抛 ValueError", "保持 Python 3.8 兼容")
DECISION = "决定采用方案 B：不加缓存层"
MARKER = "MARKER-7f3a-early-config"
EARLY_ERROR = "missing_config.toml"


def call(identifier, name, arguments):
    return {"id": identifier, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}


class Recorder:
    """request_observer: keeps every request exactly as it was sent."""

    def __init__(self):
        self.requests = []

    def sent(self, state, messages, tools):
        self.requests.append((json.loads(json.dumps(messages)), tools, dict(state.metadata.get("context") or {})))


class Script:
    """A scripted model: ``plan(messages)`` returns the next assistant message for the current turn."""

    def __init__(self, plan):
        self.plan = plan
        self.turn_calls = 0

    def complete(self, messages, tools):
        self.turn_calls += 1
        return self.plan(messages, self.turn_calls)


def workspace(root, layered):
    return Workspace(root, allow_write=True)


def capabilities(work, layered):
    return assemble_capabilities(work, extensions=(HISTORY_SEARCH,) if layered else ())


def files(root, count, size, prefix="lib/mod"):
    (root / Path(prefix).parent).mkdir(parents=True, exist_ok=True)
    for index in range(count):
        body = "\n".join(f"def helper_{index}_{line}(value):  # {'x' * 40}\n    return value * {line} + {index}"
                         for line in range(size // 90))
        (root / f"{prefix}{index}.py").write_text(body + "\n", encoding="utf-8")


def layers(layout):
    return {"context": {"layout": layout, "events": True}} if layout == "layered" else {"context": {"events": True}}


def middleware(work):
    return [ExecutionGuidanceMiddleware(work), RepositoryMiddleware(work)]


# ----- scenarios ------------------------------------------------------------------------------------------
def long_dialogue(directory, layout):
    root = directory / "dialogue"
    root.mkdir()
    (root / "AGENTS.md").write_text("Use tabs for indentation in generated code. Run the tests before answering.\n",
                                    encoding="utf-8")
    files(root, 12, 6000)
    (root / "config").mkdir()
    (root / "config" / "early.txt").write_text(f"setting = {MARKER}\n", encoding="utf-8")
    work = workspace(root, layout == "layered")
    tools = capabilities(work, layout == "layered")
    store = SessionStore(directory / "dialogue.sqlite3")
    recorder = Recorder()
    revision = {"value": 0}
    turns = [f"这次的目标：{GOAL}。约束：{'；'.join(CONSTRAINTS)}。先只回答“收到”。",
             "读 config/early.txt，告诉我里面的设置。",
             *[f"读 lib/mod{index}.py，告诉我里面最后一个函数叫什么。" for index in range(6)],
             f"我们讨论一下要不要加缓存。{DECISION}，记住这一点。",
             *[f"读 lib/mod{index}.py，告诉我里面最后一个函数叫什么。" for index in range(6, 10)],
             "更新一下计划：第一步写 divide，第二步补测试。",
             "不要看文件，直接回答：目标、三条约束、我们关于缓存的决定、early.txt 里的设置分别是什么？"]

    def plan(messages, calls):
        prompt = next(m["content"] for m in reversed(messages) if m["role"] == "user"
                      and not m["content"].startswith("[")) if any(m["role"] == "user" for m in messages) else ""
        if "读 config/early.txt" in prompt and calls == 1:
            return {"tool_calls": [call(f"e{len(recorder.requests)}", "read_file", {"path": "config/early.txt"})]}
        if "读 lib/mod" in prompt and calls == 1:
            path = prompt.split("读 ", 1)[1].split("，", 1)[0]
            return {"tool_calls": [call(f"r{len(recorder.requests)}", "read_file", {"path": path})]}
        if "更新一下计划" in prompt and calls == 1:
            return {"tool_calls": [call(f"p{len(recorder.requests)}", "update_plan", {"expected_revision": revision["value"], "steps": [
                {"id": "divide", "title": "写 divide", "status": "in_progress"},
                {"id": "tests", "title": "补测试", "status": "pending"}]})]}
        return {"content": "好的。"}

    model = Script(plan)
    for index, text in enumerate(turns):
        model.turn_calls = 0
        state = run_agent(model, text, tools=tools, store=store, session_id="dialogue", workspace_root=root,
                          middleware=middleware(work), request_observer=recorder, runtime_config=layers(layout),
                          max_context_bytes=40_000, max_tool_context_bytes=16_000,
                          compaction_max_chars=28_000, compaction_keep_turns=2)
        revision["value"] = state.plan_revision
    return state, recorder, [GOAL, *CONSTRAINTS, DECISION, MARKER]


def long_task(directory, layout):
    root = directory / "task"
    root.mkdir()
    files(root, 40, 9000)
    (root / "config").mkdir()
    (root / "config" / "early.txt").write_text(f"setting = {MARKER}\n", encoding="utf-8")
    work = workspace(root, layout == "layered")
    tools = capabilities(work, layout == "layered")
    store = SessionStore(directory / "task.sqlite3")
    recorder = Recorder()
    steps = [("read_file", {"path": "config/early.txt"}), ("read_file", {"path": EARLY_ERROR})]
    steps += [("read_file", {"path": f"lib/mod{index % 40}.py"}) for index in range(80)]
    steps += [("grep", {"pattern": f"helper_3_{index}\\b", "path": "lib"}) for index in range(6)]

    def plan(messages, calls):
        if calls <= len(steps):
            name, arguments = steps[calls - 1]
            return {"tool_calls": [call(f"t{calls}", name, arguments)]}
        return {"content": "全部读完。"}

    runtime = layers(layout)
    state = run_agent(Script(plan), "按顺序读完这些文件。", tools=tools, store=store, session_id="task",
                      workspace_root=root, middleware=middleware(work), request_observer=recorder,
                      runtime_config=runtime, max_context_bytes=100_000, max_tool_context_bytes=16_000,
                      max_steps=120, max_model_calls=120, max_tool_calls=120)
    return state, recorder, [MARKER, EARLY_ERROR]


def parallel_batch(directory, layout):
    """One step reads 10 files of about 9 KB in parallel under a 45 KB limit (a 32K window with 16K for output)."""
    root = directory / "batch"
    root.mkdir()
    files(root, 10, 9000)
    target = root / "lib" / "mod3.py"
    lines = target.read_text(encoding="utf-8").splitlines()
    lines.insert(100, f"# {MARKER}")                 # mid-file: in the read, past a short preview
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    work = workspace(root, layout == "layered")
    tools = capabilities(work, layout == "layered")
    store = SessionStore(directory / "batch.sqlite3")
    recorder = Recorder()

    def plan(messages, calls):
        if calls == 1:
            return {"tool_calls": [call(f"b{index}", "read_file", {"path": f"lib/mod{index}.py"}) for index in range(10)]}
        return {"content": "读完了。"}

    runtime = layers(layout)
    state = run_agent(Script(plan), "把 lib 下 10 个文件都读一遍。", tools=tools, store=store, session_id="batch",
                      workspace_root=root, middleware=middleware(work), request_observer=recorder,
                      runtime_config=runtime, max_context_bytes=45_000, max_tool_context_bytes=16_000)
    return state, recorder, [MARKER]


def very_long_task(directory, layout):
    """One user turn of 150 steps (files of about 4 KB) under a 40 KB limit: the pointers and calls alone
    outgrow the limit, so older exchanges of the turn have to be summarized (or, legacy, dropped)."""
    root = directory / "very_long"
    root.mkdir()
    files(root, 50, 4000)
    (root / "config").mkdir()
    (root / "config" / "early.txt").write_text(f"setting = {MARKER}\n", encoding="utf-8")
    work = workspace(root, layout == "layered")
    tools = capabilities(work, layout == "layered")
    store = SessionStore(directory / "very_long.sqlite3")
    recorder = Recorder()
    steps = [("read_file", {"path": "config/early.txt"}), ("read_file", {"path": EARLY_ERROR})]
    steps += [("read_file", {"path": f"lib/mod{index % 50}.py", "start_line": 1 + index // 50})
              for index in range(148)]

    def plan(messages, calls):
        if calls <= len(steps):
            name, arguments = steps[calls - 1]
            return {"tool_calls": [call(f"v{calls}", name, arguments)]}
        return {"content": "全部读完。"}

    state = run_agent(Script(plan), "按顺序读完这些文件。", tools=tools, store=store, session_id="very_long",
                      workspace_root=root, middleware=middleware(work), request_observer=recorder,
                      runtime_config=layers(layout), max_context_bytes=40_000, max_tool_context_bytes=8_000,
                      max_steps=200, max_model_calls=200, max_tool_calls=200)
    return state, recorder, [MARKER, EARLY_ERROR]


# ----- measurement ----------------------------------------------------------------------------------------
def facts(state, last_messages, wanted):
    text = json.dumps(last_messages, ensure_ascii=False)
    out = {}
    for fact in wanted:
        if fact in text:
            out[fact] = "present"
            continue
        hits = search_history(fact.split("：")[-1][:40], context=ToolContext(state=state, checkpoint=lambda *a, **k: None))["matches"]
        pointed = any(fact in Path(path).read_text(encoding="utf-8", errors="ignore")
                      for path in _pointer_paths(last_messages, state) if Path(path).exists())
        out[fact] = "retrievable" if (hits and "search_history" in text) or pointed else "lost"
    return out


def _pointer_paths(messages, state):
    """Files that cleared or spilled results in the last request point to (absolute, or relative to the workspace)."""
    paths = []
    for message in messages:
        if message.get("role") != "tool":
            continue
        try:
            data = json.loads(message["content"]).get("data")
        except (ValueError, AttributeError):
            continue
        if isinstance(data, dict) and data.get("path") and (data.get("cleared_result") or data.get("spill_ref")):
            path = Path(data["path"])
            paths.append(path if path.is_absolute() else Path(state.workspace_root) / path)
    return paths


def measure(recorder, session_id):
    counter = TokenCounter()
    tokens, reuse, cliffs, first_volatile = [], [], 0, []
    for messages, tools, context in recorder.requests:
        tokens.append(sum(counter.message(m) for m in messages) + counter.tools(tools))
        reuse.append(prefix_reuse(f"bench-{session_id}", messages, tools)["ratio"])
        if context.get("removed_messages") or context.get("omitted_tool_results"):
            cliffs += 1
        order = [classify(m, i)[1] for i, m in enumerate(messages)]
        volatile = next((i for i, s in enumerate(order) if s in {"plan", "state_block", "trim_notice", "loop_hint"}), None)
        if volatile is not None:
            first_volatile.append(volatile / max(1, len(order) - 1))
    later = reuse[1:]
    return {"requests": len(recorder.requests),
            "tokens_mean": round(sum(tokens) / len(tokens)) if tokens else 0, "tokens_max": max(tokens or [0]),
            "prefix_reuse_mean": round(sum(later) / len(later), 3) if later else 0.0,
            "prefix_reuse_under_50pct": sum(1 for value in later if value < 0.5),
            "cliff_requests": cliffs,
            "first_volatile_position_mean": round(sum(first_volatile) / len(first_volatile), 3) if first_volatile else None,
            "last_request_bytes": len(encoded(recorder.requests[-1][0])) if recorder.requests else 0}


def run(layout):
    with tempfile.TemporaryDirectory(prefix=f"ctx-{layout}-") as name:
        directory = Path(name)
        results = {}
        for scenario in (long_dialogue, long_task, parallel_batch, very_long_task):
            state, recorder, wanted = scenario(directory, layout)
            results[scenario.__name__] = {**measure(recorder, f"{layout}-{scenario.__name__}"),
                                          "facts": facts(state, recorder.requests[-1][0], wanted),
                                          "status": state.status if isinstance(state.status, str) else state.status.value}
            if scenario is long_dialogue:
                inherited = {mode: inherited_context(state, mode) or "" for mode in ("brief", "recent:2")}
                results["subagent"] = {mode: {"chars": len(text), "facts": {fact: fact in text for fact in wanted}}
                                       for mode, text in inherited.items()}
        return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args(argv)
    report = {"legacy": run("legacy"), "layered": run("layered")}
    for layout, scenarios in report.items():
        for name, value in scenarios.items():
            if name == "subagent":
                continue
            kept = sum(1 for verdict in value["facts"].values() if verdict != "lost")
            print(f"{layout:<8} {name:<14} facts {kept}/{len(value['facts'])}  tokens mean {value['tokens_mean']:>6} "
                  f"max {value['tokens_max']:>6}  prefix reuse {value['prefix_reuse_mean']:.2f} "
                  f"(<50%: {value['prefix_reuse_under_50pct']})  cliffs {value['cliff_requests']}  "
                  f"requests {value['requests']}  status {value['status']}")
    for mode, value in report["layered"]["subagent"].items():
        print(f"subagent {mode:<9} chars {value['chars']:>5}  facts {sum(value['facts'].values())}/{len(value['facts'])}")
    if args.report:
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""M2 live smoke against a real model (POSIX; uses SIGINT). Outside unittest discover.

Checks, each against evidence outside the model's own words:

  stream     --stream prints the reply in several pieces over time, and the turn completes
  parallel   --parallel-readonly-tools: both reads are issued in one model round and the turn completes
  resume     a turn makes one side effect (appends a line), is interrupted with SIGINT during a later
             long command, is recorded as interrupted, and --resume finishes without repeating the
             side effect (the file still has exactly one line)

Model configuration comes from BASEAGENT_LLM_*. Works on a temporary copy of README.md /
pyproject.toml, with its own session database.

  python scripts/smoke_m2_live.py --report m2-smoke.json
"""

import argparse
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLI = [sys.executable, "-m", "baseagent"]
ENV = {**os.environ, "PYTHONPATH": str(ROOT / "src") + os.pathsep + os.environ.get("PYTHONPATH", ""),
       "PYTHONUNBUFFERED": "1", "PYTHON_DOTENV_DISABLED": "1"}


def cli(args, *, timeout=600):
    started = time.monotonic()
    run = subprocess.run(CLI + args, capture_output=True, text=True, env=ENV, timeout=timeout)
    return run, round(time.monotonic() - started, 2)


def session_state(db, session):
    with sqlite3.connect(db) as connection:
        row = connection.execute("select state_json from sessions where id = ?", (session,)).fetchone()
    return json.loads(row[0]) if row else None


def stream_deltas(db, session):
    """(count, distinct 0.1 s arrival buckets) of model_delta events the streamed turn recorded."""
    with sqlite3.connect(db) as connection:
        rows = connection.execute("select event_json from events where session_id = ?", (session,)).fetchall()
    stamps = [event.get("timestamp") for event in (json.loads(row[0]) for row in rows)
              if event.get("type") == "model_delta"]
    return len(stamps), len({round(stamp, 1) for stamp in stamps if isinstance(stamp, (int, float))})


def check_stream(work, db):
    run, seconds = cli(["--stream", "--root", str(work), "--db", str(db), "--session", "m2-stream",
                        "--max-steps", "12", "--", "Summarize README.md in three sentences."])
    state = session_state(db, "m2-stream") or {}
    deltas, buckets = stream_deltas(db, "m2-stream")
    return {"check": "stream", "passed": run.returncode == 0 and state.get("status") == "completed" and buckets >= 3,
            "exit_code": run.returncode, "status": state.get("status"), "model_delta_events": deltas,
            "distinct_arrival_times_0.1s": buckets, "seconds": seconds, "output_tail": run.stdout[-200:]}


def check_parallel(work, db):
    run, seconds = cli(["--parallel-readonly-tools", "--root", str(work), "--db", str(db), "--session", "m2-par",
                        "--max-steps", "8", "--output-format", "json", "--",
                        "Read README.md and pyproject.toml (both in one step, as two parallel read_file calls), "
                        "then compare their titles in one sentence."])
    state = session_state(db, "m2-par") or {}
    rounds = [[call["function"]["name"] for call in m.get("tool_calls") or []]
              for m in state.get("messages", []) if m.get("role") == "assistant" and m.get("tool_calls")]
    parallel = any(len(names) >= 2 and all(name in ("read_file", "read_files") for name in names) for names in rounds)
    return {"check": "parallel", "passed": run.returncode == 0 and state.get("status") == "completed" and parallel,
            "exit_code": run.returncode, "status": state.get("status"), "tool_rounds": rounds, "seconds": seconds}


def check_resume(work, db):
    log = work / "side_effect.log"
    prompt = ("Do exactly these steps in order: "
              "1) run_command with argv [\"python3\", \"step.py\"] and timeout 60 (it appends one line to "
              "side_effect.log, then works for about 40 seconds); "
              "2) read side_effect.log and report how many lines it has. Never run step.py a second time, "
              "even if the command was interrupted.")
    # One command makes the side effect and then keeps running, so the interrupt lands inside it.
    (work / "step.py").write_text("import time\nwith open('side_effect.log', 'a') as f:\n"
                                  "    f.write('appended\\n')\ntime.sleep(40)\n")
    proc = subprocess.Popen(CLI + ["--root", str(work), "--db", str(db), "--session", "m2-resume", "--allow-command",
                                   "--max-steps", "10", "--output-format", "json", "--", prompt],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=ENV, text=True)
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline and not (log.exists() and log.read_text().strip()):
        time.sleep(0.5)
    appended = log.exists() and bool(log.read_text().strip())
    time.sleep(8)                                    # step.py is still running
    proc.send_signal(signal.SIGINT)
    try:
        out, _ = proc.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
    interrupted_state = (session_state(db, "m2-resume") or {}).get("status")
    lines_before = log.read_text().count("\n") if log.exists() else 0
    run, seconds = cli(["--root", str(work), "--db", str(db), "--session", "m2-resume", "--allow-command",
                        "--resume", "--output-format", "json"])
    final = session_state(db, "m2-resume") or {}
    lines_after = log.read_text().count("\n") if log.exists() else 0
    appends = sum(1 for m in final.get("messages", []) if m.get("role") == "assistant"
                  for c in m.get("tool_calls") or [] if "step.py" in c["function"]["arguments"])
    return {"check": "resume", "passed": (appended and proc.returncode == 130 and interrupted_state == "interrupted"
                                          and run.returncode == 0 and final.get("status") == "completed"
                                          and lines_before == 1 and lines_after == 1),
            "side_effect_before_interrupt": appended, "interrupt_exit_code": proc.returncode,
            "status_after_interrupt": interrupted_state, "lines_after_interrupt": lines_before,
            "resume_exit_code": run.returncode, "status_after_resume": final.get("status"),
            "lines_after_resume": lines_after, "step_calls_in_transcript": appends, "resume_seconds": seconds,
            "interrupt_output_tail": (out or "")[-200:]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args(argv)
    if os.name != "posix":
        print("smoke_m2_live.py needs POSIX signals (run it in Linux / WSL)", file=sys.stderr)
        return 2
    from baseagent.main import model_run_metadata
    results = []
    with tempfile.TemporaryDirectory(prefix="baseagent-m2-") as directory:
        work = Path(directory) / "work"
        work.mkdir()
        for name in ("README.md", "pyproject.toml"):
            shutil.copy(ROOT / name, work / name)
        db = Path(directory) / "sessions.sqlite3"
        for check in (check_stream, check_parallel, check_resume):
            try:
                result = check(work, db)
            except Exception as exc:  # noqa: BLE001 -- report and continue with the next check
                result = {"check": check.__name__.removeprefix("check_"), "passed": False,
                          "error": f"{type(exc).__name__}: {str(exc)[:300]}"}
            print(json.dumps(result, ensure_ascii=False), flush=True)
            results.append(result)
    report = {"model_settings": model_run_metadata(), "passed": sum(r["passed"] for r in results),
              "total": len(results), "results": results}
    if args.report:
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    sys.exit(main())

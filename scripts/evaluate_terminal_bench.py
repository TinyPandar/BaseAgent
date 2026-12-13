"""Terminal-Bench 2.0 through Harbor: plan the paid subset, grade the local fixture, import results.

  --plan       print the harbor run commands and job config for the 18-task subset; runs nothing
  --fixture --backend docker  retain the local Docker CLI smoke (fake by default, not Harbor)
  --fixture    grade the local fixture with Harbor (oracle, scripted correct, scripted wrong);
               needs harbor==0.26.0 and Docker, makes no provider calls
  --import     read Harbor result.json files (job directories) into the report
  --synthetic  report smoke over synthetic records; not a Terminal-Bench score
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from applications.project_assistant.evaluation.terminal_bench import (  # noqa: E402
    import_results, load_subset, plan_job, run_fixture, score_records,
)

SYNTHETIC_RECORDS = [
    {"id": "synthetic-passed", "outcome": "passed", "steps": 3, "tokens": 0, "cost_cny": 0},
    {"id": "synthetic-wrong", "outcome": "wrong_answer", "steps": 5, "tokens": 0, "cost_cny": 0},
    {"id": "synthetic-timeout", "outcome": "timeout", "steps": 9, "tokens": 0, "cost_cny": 0},
    {"id": "synthetic-steps", "outcome": "steps_exhausted", "steps": 60, "tokens": 0, "cost_cny": 0},
    {"id": "synthetic-permission", "outcome": "permission_blocked", "steps": 2, "tokens": 0, "cost_cny": 0},
    {"id": "synthetic-budget", "outcome": "budget_stopped", "steps": 4, "tokens": 0, "cost_cny": 0},
    {"id": "synthetic-infrastructure", "outcome": "infrastructure", "steps": 0, "tokens": 0, "cost_cny": 0},
]


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true", help="Print the legacy local Docker plan only; use --plan for Harbor")
    mode.add_argument("--plan", action="store_true", help="Print the paid subset job and stop")
    mode.add_argument("--fixture", action="store_true", help="Grade the local fixture with Harbor (needs Docker)")
    mode.add_argument("--import", dest="import_paths", nargs="+", type=Path, metavar="PATH",
                      help="Harbor job directories or result.json files")
    mode.add_argument("--synthetic", action="store_true", help="Report smoke over synthetic records")
    parser.add_argument("--budget-cny", default="15", help="--plan: total CNY soft limit for the subset")
    parser.add_argument("--model", default="deepseek-chat", help="--plan: model name passed to the agent")
    parser.add_argument("--max-command-timeout", type=int, default=600,
                        help="--plan: per-command cap in seconds; the task's remaining time always caps it too")
    parser.add_argument("--write-config", type=Path,
                        help="--plan: also write the job config JSON here, and the run record next to it (*.run.json)")
    parser.add_argument("--job-name", default="baseagent-tb2-subset18", help="--plan: Harbor job name")
    parser.add_argument("--n-concurrent", type=int, default=1, help="--plan: trials run at the same time (default 1)")
    parser.add_argument("--max-steps", type=int, default=60, help="--plan: agent step cap (keep equal across models)")
    parser.add_argument("--max-tool-calls", type=int, default=200, help="--plan: agent tool-call cap (keep equal across models)")
    parser.add_argument("--max-model-calls", type=int, help="--plan: model-call cap (default: --max-steps)")
    parser.add_argument("--max-context-bytes", type=int, help="--plan: model input bytes (default 96000)")
    parser.add_argument("--max-tool-context-bytes", type=int, help="--plan: per-tool-result excerpt bytes (default 4000)")
    parser.add_argument("--input-cny-per-million", help="--plan: prompt price (0 for a free self-hosted model)")
    parser.add_argument("--output-cny-per-million", help="--plan: completion price (0 for a free self-hosted model)")
    parser.add_argument("--dataset-path", help="--plan: local directory with the subset's task directories checked "
                                                "out at the subset's dataset_commit (instead of the GitHub registry)")
    parser.add_argument("--task", action="append", dest="tasks",
                        help="--plan: run only this subset task (repeatable), e.g. a trial run of light tasks")
    parser.add_argument("--jobs-root", default="jobs/terminal-bench", help="--plan: Harbor jobs_dir")
    parser.add_argument("--record-model-settings", action="store_true",
                        help="--plan: record the model, thinking mode, sampling, max_tokens and timeout from the "
                             "BASEAGENT_LLM_* environment in the run record (no credential is read into it)")
    parser.add_argument("--harbor", default="harbor", help="--fixture: harbor executable")
    parser.add_argument("--jobs-dir", type=Path, default=Path("jobs/terminal-bench-fixture"))
    parser.add_argument("--backend", choices=["docker"], help="--fixture: local Docker CLI smoke, not Harbor")
    parser.add_argument("--real-docker", action="store_true", help="Local Docker smoke only; requires an existing image")
    args = parser.parse_args(argv)
    if args.real_docker and not (args.fixture and args.backend == "docker"):
        parser.error("--real-docker needs --fixture --backend docker")
    if args.backend and not args.fixture:
        parser.error("--backend docker needs --fixture")
    if args.live:
        from applications.project_assistant.evaluation.local_docker_fixture import planned_local_docker
        print(json.dumps(planned_local_docker(args.budget_cny), ensure_ascii=False, indent=2))
        return 0
    if args.fixture and args.backend == "docker":
        from applications.project_assistant.evaluation.local_docker_fixture import run_local_docker_fixture
        report = run_local_docker_fixture(real=args.real_docker)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["success_rate"] == 1 else 1
    if args.plan:
        model_settings = None
        if args.record_model_settings:
            from baseagent.main import model_run_metadata
            model_settings = model_run_metadata(args.model)
        try:
            plan = plan_job(args.budget_cny, model=args.model, max_command_timeout_sec=args.max_command_timeout,
                            max_steps=args.max_steps, max_tool_calls=args.max_tool_calls,
                            max_model_calls=args.max_model_calls, n_concurrent_trials=args.n_concurrent,
                            job_name=args.job_name, model_settings=model_settings,
                            dataset_path=args.dataset_path, task_names=args.tasks, jobs_dir=args.jobs_root,
                            agent_kwargs={"max_context_bytes": args.max_context_bytes,
                                          "max_tool_context_bytes": args.max_tool_context_bytes,
                                          "input_cny_per_million": args.input_cny_per_million,
                                          "output_cny_per_million": args.output_cny_per_million})
        except ValueError as exc:
            parser.error(str(exc))
        if args.write_config:
            args.write_config.write_text(json.dumps(plan["job_config"], ensure_ascii=False, indent=2) + "\n",
                                         encoding="utf-8")
            plan["config_file"] = str(args.write_config)
            record = args.write_config.with_suffix(".run.json")
            record.write_text(json.dumps(plan["run_record"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            plan["run_record_file"] = str(record)
            plan["commands"] = {key: value.replace("terminal-bench-job.json", str(args.write_config))
                                for key, value in plan["commands"].items()}
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0
    if args.synthetic:
        report = score_records(SYNTHETIC_RECORDS)
        report.update(synthetic=True, subset_size=len(load_subset()["task_ids"]), provider_calls=0,
                      note="Synthetic records for report plumbing only. This is not a Terminal-Bench score.")
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if args.import_paths:
        report = import_results(*args.import_paths)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["tasks"] else 1
    result = run_fixture(args.harbor, args.jobs_dir)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not result["jobs"]:
        print(f"Fixture NOT verified: {result['reason']}", file=sys.stderr)
        return 2
    return 0 if result["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())

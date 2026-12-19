"""Command line composition root for the coding agent."""

import argparse
import json
import math
from decimal import Decimal
import os
import sqlite3
import sys
import threading
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from uuid import uuid4

from dotenv import load_dotenv

from baseagent.agent import run_agent
from baseagent.agent.completion import CompletionPolicy
from baseagent.agent.router import (AGENT_MODE, MAIN_AGENT_MODE, MAIN_AGENT_PROMPT, SINGLE_AGENT_MODE, SUBAGENT_MODES,
                                    SUBAGENT_PROMPT, WORKER_MODE, session_mode)
from baseagent.agent.vision import DETAILS as VISION_DETAILS
from baseagent.agent.workers import (SessionTagMiddleware, SharedBudgetMiddleware, SingleWriterMiddleware, TurnBudget,
                                     WorkerManager)
from baseagent.backends import LocalBackend
from baseagent.backends.docker import DEFAULT_IMAGE as DEFAULT_DOCKER_IMAGE
from baseagent.backends.docker import DockerError, DockerUnavailable
from baseagent.backends.sandbox import MODES as SANDBOX_MODES
from baseagent.backends.sandbox import SandboxPolicy, SandboxUnavailable
from baseagent.capabilities import SkillCatalog, SkillMiddleware, assemble_capabilities
from baseagent.config import load_harness_config
from baseagent.jsondata import read_json_object
from baseagent.llm import AnthropicModel, Model
from baseagent.llm.bounds import request_bound_profile
from baseagent.llm.estimation import TokenizerEstimator
from baseagent.llm.reservation import ReservationUnavailable
from baseagent.llm.response import TokenUsage
from baseagent.mcp.manager import McpStartupError
from baseagent.middleware import AgentMiddleware
from baseagent.middleware.execution_guidance import ExecutionGuidanceMiddleware
from baseagent.middleware.repository import RepositoryMiddleware
from baseagent.middleware.retry import RetryMiddleware
from baseagent.output import MachineOutput, result as machine_result
from baseagent.session import SessionBusy, SessionStore
from baseagent.session.compatibility import digest
from baseagent.tools.policy import COMMAND_FLOOR, ToolPolicy, with_command_floor
from baseagent.tools.result import ToolResult
from baseagent.tools.workspace import Workspace

SYSTEM_PROMPT = """You are a helpful assistant with optional coding tools inside a workspace.
Answer general questions directly. Only inspect files, plan coding work or create
documents when the user's request calls for it. Local file search is not web research.
If external research is needed, disclose that no web search tool is available.
Inspect relevant files before editing. Use tools to make changes, inspect git diff,
and run focused verification when commands are enabled. Report what changed,
what was verified, and any limitations. Never claim a tool action succeeded
unless its result confirms success. All paths are relative to the workspace.
Follow applicable AGENTS.md repository guidance within the user's task and capability
limits. Read existing files and their whole-file hash before edits. For new files,
get_instructions provides the instruction digest; use expected_sha256='missing'.
Use update_plan for substantial work and verify_command for actual checks. A plan
marked completed is not test evidence. Truncated file data is incomplete; request
smaller line ranges before editing. On conflicts, read the latest content again.
Answer greetings, small talk and general questions that do not depend on earlier
work directly, without calling get_task_state, recall_memory or read_history.
Use those tools only when the user refers to earlier tasks, plans, memory or
conversation, or to recover prior session decisions. Reference notes
and agent-authored summaries can be wrong; verify original sources and current
files. Never store credentials in memory. Summaries may cover completed old turns
only, and must preserve goals, constraints, decisions and remaining work.
Oversized tool results may be replaced by a preview with a spill path. Open that
path with read_file and search it with grep when you need the full result;
read_spill remains available for bounded line slices.
"""


PROVIDERS = ("openai-compatible", "deepseek", "anthropic")
ANTHROPIC_DEFAULT_MODEL = "claude-opus-5-5"
ANTHROPIC_DEFAULT_BASE_URL = "https://api.anthropic.com"
# Thinking models answer slowly; the harness deadline still bounds every request.
ANTHROPIC_TIMEOUT_SECONDS = 600.0


def anthropic_target(model_name=None):
    """Anthropic model ID and endpoint; reads only ANTHROPIC_* and never a credential."""
    return (model_name or os.getenv("ANTHROPIC_MODEL") or ANTHROPIC_DEFAULT_MODEL,
            os.getenv("ANTHROPIC_BASE_URL") or ANTHROPIC_DEFAULT_BASE_URL)


def anthropic_configuration(model_name=None):
    """AnthropicModel arguments; the key stays in ANTHROPIC_API_KEY and is read by the adapter."""
    if not os.getenv("ANTHROPIC_API_KEY"):
        raise ValueError("--provider anthropic requires ANTHROPIC_API_KEY (environment or .env); "
                         "BASEAGENT_LLM_* and DEEPSEEK_* credentials are never sent to Anthropic")
    name, url = anthropic_target(model_name)
    return {"provider": "anthropic", "model_name": name, "api_key_env": "ANTHROPIC_API_KEY", "base_url": url}


def model_configuration(model_name=None, *, generic_only=False, provider=None):
    """Resolve a complete provider configuration without mixing credentials.

    provider None keeps the original selection: BASEAGENT_LLM_* when any of them is
    set, otherwise DEEPSEEK_*. "openai-compatible" / "deepseek" force one namespace;
    "anthropic" reads only ANTHROPIC_*.
    """
    if provider == "anthropic":
        return anthropic_configuration(model_name)
    if provider not in (None, "openai-compatible", "deepseek"):
        raise ValueError("provider must be one of " + ", ".join(PROVIDERS))
    generic = generic_only or provider == "openai-compatible" or (provider is None and any(
        os.getenv("BASEAGENT_LLM_" + name) for name in ("BASE_URL", "API_KEY", "MODEL", "PROVIDER", "EXTRA_BODY")))
    prefix = "BASEAGENT_LLM_" if generic else "DEEPSEEK_"
    key, url = os.getenv(prefix + "API_KEY"), os.getenv(prefix + "BASE_URL")
    name = model_name or os.getenv(prefix + "MODEL") or (None if generic else "deepseek-chat")
    if not key or not url or not name:
        raise ValueError(prefix + "API_KEY, BASE_URL and MODEL configuration required")
    extra = os.getenv("BASEAGENT_LLM_EXTRA_BODY") if generic else None
    try:
        body = json.loads(extra, parse_constant=_invalid_json_constant) if extra else None
        if extra and not isinstance(body, dict):
            raise ValueError()
    except (ValueError, TypeError):
        raise ValueError("BASEAGENT_LLM_EXTRA_BODY must be a JSON object") from None
    return {"model_name": name, "api_key": key, "base_url": url,
            **({"extra_body": body} if body is not None else {}),
            **(_generic_request_settings() if generic else {})}


# Sampling parameters BASEAGENT_LLM_GENERATION may set (the OpenAI-compatible Model's own list).
# Server-specific ones (top_k, min_p, repetition_penalty, ...) go in BASEAGENT_LLM_EXTRA_BODY.
GENERATION_KEYS = ("temperature", "top_p", "stop", "seed", "frequency_penalty", "presence_penalty")


def _generic_request_settings():
    """Optional BASEAGENT_LLM_TIMEOUT / MAX_TOKENS / GENERATION; only keys that are set."""
    settings = {}
    timeout = os.getenv("BASEAGENT_LLM_TIMEOUT")
    if timeout:
        try:
            value = float(timeout)
            if not math.isfinite(value) or value <= 0:
                raise ValueError()
        except ValueError:
            raise ValueError("BASEAGENT_LLM_TIMEOUT must be a positive number of seconds") from None
        settings["timeout"] = value
    max_tokens = os.getenv("BASEAGENT_LLM_MAX_TOKENS")
    if max_tokens:
        try:
            value = int(max_tokens)
            if value < 1:
                raise ValueError()
        except ValueError:
            raise ValueError("BASEAGENT_LLM_MAX_TOKENS must be a positive integer") from None
        settings["max_tokens"] = value
    generation = os.getenv("BASEAGENT_LLM_GENERATION")
    if generation:
        try:
            value = json.loads(generation, parse_constant=_invalid_json_constant)
            if not isinstance(value, dict) or not set(value) <= set(GENERATION_KEYS):
                raise ValueError()
        except (ValueError, TypeError):
            raise ValueError("BASEAGENT_LLM_GENERATION must be a JSON object with keys from "
                             + ", ".join(GENERATION_KEYS)) from None
        settings["generation"] = value
    system = os.getenv("BASEAGENT_LLM_SYSTEM_MESSAGES")
    if system:
        if system not in ("keep", "merge"):
            raise ValueError("BASEAGENT_LLM_SYSTEM_MESSAGES must be keep or merge")
        settings["system_messages"] = system
    reasoning = os.getenv("BASEAGENT_LLM_REASONING")
    if reasoning:
        if reasoning not in ("keep", "drop"):
            raise ValueError("BASEAGENT_LLM_REASONING must be keep or drop")
        settings["reasoning"] = reasoning
    return settings


def _invalid_json_constant(value):
    raise ValueError("nonfinite JSON value")


def thinking_mode(extra_body):
    """"on" / "off" from chat_template_kwargs.enable_thinking (vLLM, Qwen, MiniCPM), else "default"."""
    kwargs = (extra_body or {}).get("chat_template_kwargs")
    flag = kwargs.get("enable_thinking") if isinstance(kwargs, dict) else None
    return "default" if type(flag) is not bool else ("on" if flag else "off")


def model_run_metadata(model_name=None, *, provider=None):
    """What a run sends to the model, for result records and model comparisons; never a credential.

    Sampling parameters that are not set are left to the server (``"sampling": "server_default"``).
    """
    from baseagent.llm._common import default_timeout
    configuration = model_configuration(model_name, provider=provider)
    if configuration.get("provider") == "anthropic":
        return {"provider": "anthropic", "model": configuration["model_name"], "endpoint": configuration["base_url"]}
    extra = configuration.get("extra_body") or {}
    sampling = {**configuration.get("generation", {}),
                **{key: value for key, value in extra.items() if key not in ("chat_template_kwargs",)}}
    return {"model": configuration["model_name"], "endpoint": configuration["base_url"],
            "thinking": thinking_mode(extra), "extra_body": extra or None,
            "sampling": sampling or "server_default",
            "max_tokens": configuration.get("max_tokens"),
            "request_timeout_sec": configuration.get("timeout", default_timeout(configuration["base_url"])),
            "system_messages": configuration.get("system_messages", "keep"),
            "reasoning_sent_back": configuration.get("reasoning", "keep") == "keep"}


def cny_rate(value):
    """A nonnegative finite CNY-per-million price (0 for a free self-hosted model)."""
    try:
        rate = Decimal(str(value).strip())
    except ArithmeticError:
        raise ValueError("price must be a number") from None
    if not rate.is_finite() or rate < 0:
        raise ValueError("price must be a nonnegative number")
    return rate


def budget_rates(args):
    """(input, output) CNY per million tokens for --budget-cny metering.

    The command line wins; then BASEAGENT_LLM_INPUT/OUTPUT_CNY_PER_MILLION when the run uses the
    BASEAGENT_LLM_* namespace (like every other BASEAGENT_LLM_* setting); then the qwen-plus defaults.
    """
    from baseagent.agent.workers import INPUT_CNY_PER_MILLION, OUTPUT_CNY_PER_MILLION
    provider = getattr(args, "provider", None)
    generic = provider == "openai-compatible" or (provider is None and any(
        os.getenv("BASEAGENT_LLM_" + name) for name in ("BASE_URL", "API_KEY", "MODEL", "PROVIDER", "EXTRA_BODY")))
    rates = []
    for side, default in (("input", INPUT_CNY_PER_MILLION), ("output", OUTPUT_CNY_PER_MILLION)):
        value = getattr(args, f"{side}_cny_per_million", None)
        name = f"BASEAGENT_LLM_{side.upper()}_CNY_PER_MILLION"
        if value is None and generic:
            value = os.getenv(name) or None
        try:
            rates.append(default if value is None else cny_rate(value))
        except ValueError:
            raise ValueError(f"{name} / --{side}-cny-per-million must be a nonnegative number") from None
    return tuple(rates)


def initialize_model(model_name=None, *, generic_only=False, provider=None, **kwargs):
    """Shared CLI/application/recorder model composition (OpenAI-compatible by default).

    Explicit keyword arguments win over the BASEAGENT_LLM_TIMEOUT / MAX_TOKENS / GENERATION settings."""
    configuration = model_configuration(model_name, generic_only=generic_only, provider=provider)
    if configuration.pop("provider", None) == "anthropic":
        return AnthropicModel(configuration.pop("model_name"), **configuration, **kwargs)
    return Model(**{**configuration, **kwargs})


def history_extensions(layered, packages):
    """search_history comes with the layered layout when the memory package is present (docs/context.md)."""
    if not layered or (packages is not None and "memory" not in packages):
        return ()
    from baseagent.capabilities.assembly import HISTORY_SEARCH
    return (HISTORY_SEARCH,)


BYTES_PER_TOKEN = 3.2          # conservative: measured 3.9-4.2 for code/JSON, about 5 for Chinese (docs/local_vllm.md)


def derive_context_budget(args):
    """--context-window-tokens: one window in tokens gives the byte, compaction and clearing limits that
    are not set explicitly (docs/context.md "统一预算"). Output room comes from BASEAGENT_LLM_MAX_TOKENS or
    --max-completion-tokens (default 4096)."""
    window = args.context_window_tokens
    if not window:
        return
    try:
        output = int(os.getenv("BASEAGENT_LLM_MAX_TOKENS") or 0) or args.max_completion_tokens or 4096
    except ValueError:
        output = args.max_completion_tokens or 4096
    margin = max(1024, window // 16)
    input_tokens = max(512, window - output - margin)
    if args.max_context_bytes is None:
        args.max_context_bytes = max(256, int(input_tokens * BYTES_PER_TOKEN))
    if args.max_tool_context_bytes is None:
        args.max_tool_context_bytes = max(256, min(16_000, args.max_context_bytes // 10))
    if args.compaction_window_tokens is None and args.compaction_max_chars is None:
        # Compaction triggers at 80% of the byte limit (about 4 characters per token for the trigger), before the
        # hard limit trims anything; it then keeps only the recent turns, which is the low-water mark.
        trigger_tokens = int(args.max_context_bytes * 0.8) // 4
        args.compaction_window_tokens = window
        if args.compaction_reserve_tokens is None:
            args.compaction_reserve_tokens = output
        if args.compaction_safety_tokens is None:
            args.compaction_safety_tokens = max(0, window - output - trigger_tokens)
    if args.spill_total_chars is None:
        args.spill_total_chars = max(1, args.max_context_bytes)


def thinking_value(text):
    """--thinking: adaptive, disabled, or a legacy budget_tokens integer (>= 1024)."""
    if text in ("adaptive", "disabled"):
        return text
    try:
        value = int(text)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("expected adaptive, disabled or a token budget >= 1024") from None
    if value < 1024:
        raise argparse.ArgumentTypeError("thinking token budget must be >= 1024")
    return value


def anthropic_generation(args):
    """Anthropic-only request parameters from --thinking / --effort (empty when unset)."""
    generation = {}
    if args.thinking is not None:
        generation["thinking"] = ({"type": "enabled", "budget_tokens": args.thinking} if type(args.thinking) is int
                                  else {"type": args.thinking})
    if args.effort is not None:
        generation["output_config"] = {"effort": args.effort}
    return generation


def _trace_preview(value, limit):
    text = value if isinstance(value, str) else repr(value)
    text = text.replace("\r", "").replace("\n", "\\n")
    return text if len(text) <= limit else text[: limit - 3] + "..."


DEFAULT_MODEL_RETRIES = 2
# --mode presets -> (--allow-write, --allow-command). read-only is the default without flags.
MODES = {"read-only": (False, False), "edit": (True, False), "full": (True, True)}
OUTPUT_FORMATS = ("text", "json", "jsonl")
FULL_MODE_WARNING = ("Warning: --mode full runs commands directly on this machine; LocalBackend is not a sandbox. "
                     "/undo restores files written by write_file/edit_file/apply_patch, not changes made by commands. "
                     "For isolation use --backend docker (docs/docker_backend.md).")
DOCKER_FULL_MODE_NOTE = ("Note: --mode full runs commands inside the Docker container ({network}). /undo restores files "
                         "written by write_file/edit_file/apply_patch, not changes made by commands.")
SANDBOX_FULL_MODE_NOTE = ("Note: --mode full runs commands on this machine inside the OS sandbox ({summary}). "
                          "File tools, MCP servers and hooks run outside it; /undo restores files written by "
                          "write_file/edit_file/apply_patch, not changes made by commands. See docs/sandbox.md.")
# --mode full without --auto-approve: tools that are both destructive and open-world ask (tools/policy.py COMMAND_FLOOR).
FULL_MODE_ASK_NOTE = ("Note: --mode full asks before each run_command, verify_command, start_job and non-read-only MCP tool "
                      "call (tools that are both destructive and open-world); file edits run without asking (/undo restores "
                      "them). Use --auto-approve (config: permissions.auto_approve) to run them without asking.")
FLOOR_RESUME_HINT = ("If this turn started before --mode full asked before commands (or with a different --auto-approve), "
                     "continue it as it started with --auto-approve, or accept the change with --accept-config-changes "
                     "(commands then ask)")
# --auto-review (agent/auto_review.py, docs/permission-classifier.md); printed only when it is on or ignored.
AUTO_REVIEW_NOTE = ("Note: --auto-review: tool calls that would ask you for approval are decided by a separate reviewer "
                    "model call (it sees only your messages, the tool name and its arguments). A denied call does not "
                    "run and the agent is told why. After 3 denials in a row or 20 in this session it asks you again.")
AUTO_REVIEW_HK_NOTE = ("Note: --auto-review is ignored because --harness-url is set: HarnessKnight reviews the tool calls "
                       "of this run, and the built-in reviewer does not decide them a second time.")


def floor_approval_hint(tools, session_id, pending):
    """Actionable text when a run without a human stops at a --mode full command approval, else None."""
    if not pending or not hasattr(tools, "annotations"):
        return None
    flags = tools.annotations(pending["name"])
    if not all(getattr(flags, key) for key in COMMAND_FLOOR.split("+")):
        return None
    task = f" --task-id {pending['task_id']}" if pending.get("task_id") else ""
    return (f"{pending['name']} needs approval: --mode full asks before commands and other destructive open-world tools. "
            f"Review and approve this call: baseagent --session {session_id}{task} --approve-tool {pending['call_id']} "
            f"--approval-digest {pending['digest']}; then continue with the same options and --resume "
            f"(baseagent --session {session_id} --mode full --resume). "
            "To run commands without asking, start with --auto-approve.")
# Exit code when --backend docker (or a confined --sandbox) cannot start (Docker missing, daemon down, image missing); see docs/output.md.
BACKEND_UNAVAILABLE_EXIT = 3
CHAT_MAX_STEPS = 16
CHAT_WRAPUP_HINT_STEPS = 2
CHAT_MAX_WORKERS = 2
# How a session's chat mode is named when an explicit mode option does not apply to it.
MODE_NAMES = {AGENT_MODE: "agent (works itself, may start subagents)",
              MAIN_AGENT_MODE: "main-agent (legacy: only talks and dispatches subagents)",
              SINGLE_AGENT_MODE: "single-agent (no subagents)", WORKER_MODE: "subagent"}

# glob/grep previews (count, shown, omitted, tool-side truncation) live in the shared chat text so the
# CLI trace, the TUI and the Web page say the same thing; re-exported here under the old names.
from baseagent.chat.text import PREVIEW_ITEMS, RESULT_LIMITS, list_preview as _list_preview  # noqa: E402,F401


class TraceMiddleware(AgentMiddleware):
    def __init__(self, *, preview_chars=0, steps=True, emit=None):
        self.preview_chars = preview_chars
        self.steps = steps
        # Workers emit into the chat's notice queue instead of the live terminal.
        self.emit = emit or (lambda line: print(line, file=sys.stderr))

    def before_model(self, state):
        if self.steps:
            self.emit(f"model step {state.step + 1}/{state.max_steps}")

    def wrap_tool_call(self, request, handler):
        self.emit(f"tool: {request.name}")
        if self.preview_chars:
            self.emit(f"tool args: {_trace_preview(request.arguments, self.preview_chars)}")
        result = handler(request)
        if not result.ok:
            if self.preview_chars:
                detail = f"{result.error.code}: {result.error.message}"
                self.emit(f"tool result: {_trace_preview(detail, self.preview_chars)}")
            else:
                self.emit(f"tool result: {result.error.code}")
        elif self.preview_chars:
            listing = _list_preview(request.name, request.arguments, result.data, self.preview_chars)
            self.emit(listing or f"tool result: {_trace_preview(result.data, self.preview_chars)}")
        else:
            self.emit("tool result: ok")
        return result


class BackendTagMiddleware(AgentMiddleware):
    """Record the execution backend of the current turn (docker only), so a resume can say which one to use."""

    def __init__(self, info):
        self.info = info

    def before_agent(self, state):
        if self.info is None:
            state.metadata.pop("execution_backend", None)
        else:
            state.metadata["execution_backend"] = dict(self.info)


class RunSettingsMiddleware(AgentMiddleware):
    """Readable record of what this turn asks of the model (session metadata ``run_settings``).

    The runtime contract keeps only hashes; this keeps model, thinking mode, sampling, max_tokens,
    request timeout, effective limits and prices, so runs of different models can be compared.
    Never holds a credential."""

    def __init__(self, settings):
        self.settings = settings

    def before_agent(self, state):
        state.metadata["run_settings"] = {
            **self.settings,
            "limits": {"max_steps": state.max_steps, "max_model_calls": state.max_model_calls,
                       "max_tool_calls": state.max_tool_calls, "max_context_bytes": state.max_context_bytes,
                       "max_tool_context_bytes": state.max_tool_context_bytes,
                       "max_duration_seconds": state.max_duration_seconds,
                       "compaction": state.metadata.get("compaction_config")}}


def _backend_mismatch(existing, info, session_id):
    """A clear refusal when an unfinished turn would continue on another execution backend."""
    saved = (existing.metadata or {}).get("execution_backend") or {"kind": "local"}
    current = info or {"kind": "local"}
    keys = ("kind", "image", "network")
    if all(saved.get(key) == current.get(key) for key in keys):
        return None

    def flags(value):
        if value.get("kind") != "docker":
            return "--backend local"
        return f"--backend docker --docker-image {value.get('image')} --docker-network {value.get('network')}"
    return (f"session {session_id} has an unfinished turn that ran with {flags(saved)}; continue it with the same "
            f"settings (this run uses {flags(current)}). Switching the execution backend mid-turn is refused by the "
            "runtime contract; --accept-config-changes overrides it.")


def _exit_on_signals():
    """SIGTERM/SIGHUP raise SystemExit(128 + signal) so cleanup runs; returns the previous handlers."""
    import signal
    import threading
    previous = {}
    if threading.current_thread() is not threading.main_thread():
        return previous

    def terminate(signum, frame):
        raise SystemExit(128 + signum)
    for name in ("SIGTERM", "SIGHUP"):
        number = getattr(signal, name, None)
        if number is not None:
            previous[number] = signal.signal(number, terminate)
    return previous


def _print_notes(exc):
    """Warnings attached to an error (e.g. a container that could not be removed after a failed start)."""
    for note in getattr(exc, "__notes__", ()):
        print(note, file=sys.stderr)


def _restore_signals(previous):
    import signal
    for number, handler in previous.items():
        signal.signal(number, handler)


def _make_backend(args, root, protected):
    from baseagent.backends import DockerBackend
    return DockerBackend(root, image=args.docker_image or DEFAULT_DOCKER_IMAGE, network=args.docker_network or "none",
                         protected_paths=protected)


def main(argv=None, *, configure_parser=None, capability_factory=None,
         model_factory=None, system_prompt=SYSTEM_PROMPT, backend_factory=None, reviewer_factory=None) -> int:
    """Run the shared CLI; applications may extend parsing and composition only.

    ``backend_factory(args, root, protected_paths)`` replaces the DockerBackend construction for
    ``--backend docker`` (tests and the Terminal-Bench fixture inject a fake Docker runner).
    ``reviewer_factory(args)`` replaces the --auto-review reviewer model (tests inject a scripted reviewer;
    without it an injected ``model_factory`` model serves both, as for the side chat).
    """
    parser = argparse.ArgumentParser(description="Workspace coding agent", allow_abbrev=False)
    parser.add_argument("--config", type=Path, help="Versioned JSON harness configuration; explicit CLI options override it")
    parser.add_argument("prompt", nargs="?", help="Task or next conversation turn")
    parser.add_argument("--root", type=Path, help="Workspace directory (saved root on resume)")
    parser.add_argument("--session", help="Session ID (generated when omitted)")
    parser.add_argument("--db", type=Path, default=Path.cwd() / ".baseagent" / "sessions.sqlite3")
    operations = parser.add_mutually_exclusive_group()
    operations.add_argument("--eval-harness", action="store_true", help="Run offline end-to-end harness scenarios in isolated temporary workspaces")
    operations.add_argument("--list-tool-packages", action="store_true", help="List available built-in tool modules without model or database access")
    operations.add_argument("--resume", action="store_true", help="Continue an unfinished turn")
    operations.add_argument("--inspect-session", action="store_true", help="Inspect checkpoint and current tool ledger")
    operations.add_argument("--task-tree", action="store_true", help="Inspect persisted child task snapshots and ledgers without model access")
    operations.add_argument("--acknowledge-task-bound", action="store_true", help="Acknowledge a verified adapter bound violation originating in --task-id")
    parser.add_argument("--task-id", help="Target a current-turn child node for approval, tool/usage reconciliation, bound acknowledgment or cancellation")
    operations.add_argument("--resolve-tool", metavar="CALL_ID", help="Record a manually verified tool outcome")
    operations.add_argument("--approve-tool", metavar="CALL_ID", help="Approve the exact currently pending tool request")
    operations.add_argument("--deny-tool", metavar="CALL_ID", help="Deny the exact currently pending tool request")
    operations.add_argument("--cancel-session", action="store_true", help="Request cancellation of the current turn, including a running executor")
    operations.add_argument("--clear-cancel", metavar="REQUEST_ID", help="Acknowledge a cancellation request before resuming")
    operations.add_argument("--events", action="store_true", help="Query ordered metadata events without model access")
    operations.add_argument("--follow-events", type=float, metavar="SECONDS", help="Stream event pages as flushed JSON lines for up to 60 seconds")
    operations.add_argument("--prune-events", type=int, metavar="THROUGH_SEQUENCE", help="Preview removal of an event prefix while keeping recent events")
    operations.add_argument("--shared-memory", action="store_true", help="Inspect published references for the session workspace without model access")
    operations.add_argument("--resolve-usage", type=Path, metavar="JSON_FILE", help="Record verified aggregate usage for unknown model attempts")
    operations.add_argument("--list-sessions", action="store_true", help="List session summaries")
    operations.add_argument("--export-session", type=Path, metavar="JSON_FILE", help="Archive a consistent session snapshot")
    operations.add_argument("--backup-db", type=Path, metavar="SQLITE_FILE", help="Create a consistent, non-overwriting SQLite backup")
    operations.add_argument("--delete-session", action="store_true", help="Delete the named completed session")
    operations.add_argument("--mcp-trust", action="store_true", help="Show the servers of the workspace .mcp.json and trust exactly this file (no model access); see docs/mcp.md")
    operations.add_argument("--mcp-untrust", action="store_true", help="Revoke trust in the workspace .mcp.json; its servers ask again before starting")
    operations.add_argument("--checkpoints", action="store_true", help="List per-turn file checkpoints of --session as JSON (no model access)")
    operations.add_argument("--context-report", action="store_true", help="Show what the latest model request of --session was made of, per layer and source (no model access)")
    operations.add_argument("--rewind", metavar="N|last", help="Restore files written by the agent in turn N and every later turn, or only the latest turn with 'last' (no model access)")
    parser.add_argument("--force", action="store_true", help="--rewind: restore even files that changed after the agent wrote them")
    operations.add_argument("--cleanup-days", type=float, help="Preview completed sessions older than this age")
    parser.add_argument("--apply-cleanup", action="store_true", help="Apply --cleanup-days instead of previewing")
    parser.add_argument("--discard-unfinished", action="store_true", help="Explicitly discard an unfinished session with --delete-session")
    parser.add_argument("--after-session", help="Session ID cursor for listing/cleanup")
    parser.add_argument("--session-limit", type=int, default=100, help="Session page size (1-1000)")
    parser.add_argument("--after-event", type=int, default=0, help="Event sequence cursor")
    parser.add_argument("--event-limit", type=int, default=100, help="Event page size (1-1000)")
    parser.add_argument("--event-page", action="store_true", help="Include retention/cursor metadata with --events")
    parser.add_argument("--keep-events", type=int, default=100, help="Minimum recent events to keep with --prune-events")
    parser.add_argument("--event-prune-digest", help="Apply the exact reviewed event retention preview digest")
    parser.add_argument("--memory-query", default="", help="Search text with --shared-memory")
    parser.add_argument("--after-memory-key", default="", help="Shared memory key cursor")
    parser.add_argument("--memory-limit", type=int, default=10, help="Shared memory page size (1-20)")
    parser.add_argument("--eval-report", type=Path, help="Save an atomic non-overwriting JSON evaluation report")
    parser.add_argument("--eval-case", action="append", choices=["coding", "approval", "recovery", "cancellation", "memory", "delegation"], help="Select an offline scenario (repeat for multiple cases)")
    parser.add_argument("--result-file", type=Path, help="Verified ToolResult JSON for --resolve-tool")
    parser.add_argument("--approval-digest", help="Reviewed request digest from --inspect-session")
    parser.add_argument("--tool-policy", type=Path, help="JSON tool/parameter policy with allow/deny/ask actions")
    parser.add_argument("--subtasks-config", type=Path, help="Debugging/library entry: named sequential subtasks from a JSON configuration (not used by chat subagents)")
    parser.add_argument("--main-agent", action=argparse.BooleanOptionalAction, default=None, help="Interactive chat mode. New chats default to an agent that works with its own tools and may start background subagents. --no-main-agent: a single agent that cannot start subagents. --main-agent (legacy, kept for compatibility): a main agent that only talks and dispatches subagents. Existing sessions keep their mode")
    parser.add_argument("--max-workers", type=int, help=f"Chat with subagents: subagents that may be active at once (default {CHAT_MAX_WORKERS}); extra delegations are rejected, and only one writer works at a time (the agent included)")
    parser.add_argument("--budget-cny", help="CNY per turn, charged from reported usage (default qwen-plus rates, input 0.8, output 2 CNY per million tokens; see --input-cny-per-million) and checked before every model request; in chat it is shared by the agent and the subagents it starts in that turn. Resuming a turn keeps what it already spent and its cap; give the option again to change the cap. Off by default")
    parser.add_argument("--input-cny-per-million", help="CNY per million prompt tokens for --budget-cny (default: BASEAGENT_LLM_INPUT_CNY_PER_MILLION, else 0.8). 0 for a free self-hosted model")
    parser.add_argument("--output-cny-per-million", help="CNY per million completion tokens for --budget-cny (default: BASEAGENT_LLM_OUTPUT_CNY_PER_MILLION, else 2). 0 for a free self-hosted model")
    parser.add_argument("--request-bound-profile", choices=["deepseek-context-v1"], help="Explicit conservative whole-context bound for official DeepSeek Flash/Pro; requires --preauthorize-model")
    parser.add_argument("--max-completion-tokens", type=int, default=None, help="Output cap for strict or estimated reservations, and max_tokens of every --provider anthropic request (default: 4096; anthropic: 16000)")
    parser.add_argument("--completion-policy", type=Path, help="JSON requirements: require_plan, exact command checks, and artifacts")
    parser.add_argument("--test-command", type=json.loads, help='Test-and-fix command as a JSON argv array; requires --allow-command')
    parser.add_argument("--test-fix-max-iterations", type=int, default=None, help="Maximum failure feedback messages (default: 3)")
    parser.add_argument("--test-fix-output-max-chars", type=int, default=None, help="Failure output character limit (default: 4000)")
    parser.add_argument("--accept-config-changes", action="store_true", help="Explicitly accept changed runtime/tools for an unfinished turn")
    parser.add_argument("--accept-workspace-changes", action="store_true", help="Acknowledge changed observed files/guidance; stale write hashes remain rejected")
    parser.add_argument("--model", default=None, help="Model name (default: BASEAGENT_LLM_MODEL or DEEPSEEK_MODEL; anthropic: ANTHROPIC_MODEL or claude-opus-5-5)")
    parser.add_argument("--provider", choices=list(PROVIDERS), default=None, help="Model provider: openai-compatible (BASEAGENT_LLM_*), deepseek (DEEPSEEK_*) or anthropic (ANTHROPIC_API_KEY, optional ANTHROPIC_BASE_URL / ANTHROPIC_MODEL). Default: BASEAGENT_LLM_* when any is set, else DEEPSEEK_*; credentials never mix; see docs/providers.md")
    parser.add_argument("--thinking", type=thinking_value, default=None, help="--provider anthropic: thinking config: adaptive, disabled, or a budget_tokens integer for older models (default: omitted, the model's own default)")
    parser.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"], default=None, help="--provider anthropic: output_config.effort (default: omitted)")
    parser.add_argument("--max-steps", type=int, help="Logical rounds (new turn: 8, interactive chat: 16; resume: preserve)")
    parser.add_argument("--max-model-calls", type=int, default=None, help="Actual model call attempts, including middleware retries and failed attempts (defaults to max-steps)")
    parser.add_argument("--max-tool-calls", type=int, help="Actual tool attempts (new turn: 32; resume: preserve)")
    parser.add_argument("--compaction-max-chars", type=int, help="Legacy explicit JSON character trigger for summaries (0 disables compaction; resume: preserve)")
    parser.add_argument("--compaction-keep-turns", type=int, help="Recent user turns to preserve including the active turn (default 2)")
    parser.add_argument("--compaction-window-tokens", type=int, help="Estimated model window tokens; triggers near window-reserve-margin (default 24000)")
    parser.add_argument("--compaction-reserve-tokens", type=int, help="Tokens reserved for the summary (default 2000)")
    parser.add_argument("--compaction-safety-tokens", type=int, help="Safety margin tokens before the window limit (default 1000)")
    parser.add_argument("--compaction-tail-chars", type=int, help="Minimum characters of recent raw tail to keep (default 1000)")
    parser.add_argument("--compaction-min-tail-items", type=int, help="Minimum message items in the raw tail (default 2)")
    parser.add_argument("--compaction-max-tail-items", type=int, help="Maximum message items in the raw tail (default 20)")
    parser.add_argument("--compaction-min-prefix-chars", type=int, help="Skip when the summarizable prefix is shorter than this (default 500)")
    parser.add_argument("--compaction-max-input-chars", type=int, help="Drop older turn-groups above this summarizer input size (default 60000)")
    parser.add_argument("--spill", dest="spill_enabled", action=argparse.BooleanOptionalAction, default=None, help="Spill oversized tool results to session files (default on; --no-spill disables all budgets)")
    parser.add_argument("--spill-threshold-tokens", type=int, help="Legacy single-result trigger in estimated tokens; 0 disables only that trigger")
    parser.add_argument("--spill-single-chars", type=int, help="Spill one result above this many characters (default 50000)")
    parser.add_argument("--spill-total-chars", type=int, help="Spill largest results until remaining full results fit this many characters (default 200000)")
    parser.add_argument("--spill-max-age-turns", type=int, help="Cut previews for results older than this many turns (default 10)")
    parser.add_argument("--spill-old-preview-chars", type=int, help="Preview characters for aged spill stubs (default 200)")
    parser.add_argument("--spill-preview-chars", type=int, help="Preview characters in a fresh spill stub (default 2048)")
    parser.add_argument("--spill-head-lines", type=int, help="Lines to include at the start of spill previews (default 20)")
    parser.add_argument("--spill-tail-lines", type=int, help="Lines to include at the end of spill previews (default 10)")
    parser.add_argument("--wrapup-hint-steps", type=int, help="Inject a wrap-up hint at or below this many remaining steps (0 disables; default: 2 in interactive chat, 0 otherwise)")
    parser.add_argument("--repeat-call-guard", action=argparse.BooleanOptionalAction, default=None, help="Warn on repeated identical calls and block the third (resume: preserve)")
    parser.add_argument("--dedupe-reads", action=argparse.BooleanOptionalAction, default=None, help="Return a short reference for unchanged repeated file reads (resume: preserve)")
    parser.add_argument("--stream", action=argparse.BooleanOptionalAction, default=None, help="One-shot runs: stream model tokens as model_delta events (resume: preserve). Interactive chat "
                             "shows replies while they arrive by default on providers that stream; --no-stream turns that off")
    parser.add_argument("--parallel-readonly-tools", action=argparse.BooleanOptionalAction, default=None, help="Run retry_safe tool batches in parallel (resume: preserve)")
    parser.add_argument("--max-context-bytes", type=int, help="Serialized model input UTF-8 bytes (default 96000; resume: preserve)")
    parser.add_argument("--max-tool-context-bytes", type=int, help="Per-tool data excerpt limit (default 4000; resume: preserve)")
    parser.add_argument("--context-layout", choices=["legacy", "layered"], help="Request layout (docs/context.md): legacy (default) sends what the middleware built; layered keeps a stable prefix, anchors the user's words of summarized turns, moves changing state to the end, clears older tool results in batches and adds search_history")
    parser.add_argument("--context-window-tokens", type=int, help="Model context window in tokens: derives --max-context-bytes, the compaction window and, with --context-layout layered, the tool-result clearing marks unless they are given explicitly (docs/context.md)")
    parser.add_argument("--context-anchor-chars", type=int, help="Layered layout: characters for the user's words of summarized turns (default 8000; 0 turns the anchor off)")
    parser.add_argument("--context-events", action=argparse.BooleanOptionalAction, default=None, help="Record a context_manifest event for every model request (always on with the layered layout)")
    parser.add_argument("--compaction-model-notes", action=argparse.BooleanOptionalAction, default=None, help="Compaction adds model-written notes (decisions, ruled-out approaches, next steps) to the deterministic summary; one extra model call per compaction; a failure keeps the plain summary")
    parser.add_argument("--compaction-notes-model", help="Model name for --compaction-model-notes (same provider settings; default: the run's model)")
    parser.add_argument("--max-total-tokens", type=int, help="Reported token budget per turn; unknown usage blocks execution")
    parser.add_argument("--estimate-model", action=argparse.BooleanOptionalAction, default=None, help="Estimate request tokens locally; actual usage can exceed budget")
    parser.add_argument("--tokenizer-file", help="Local tokenizer.json for estimated budgets; never executes remote tokenizer code")
    parser.add_argument("--estimate-margin-percent", type=int, default=20)
    parser.add_argument("--estimate-fixed-margin", type=int, default=256)
    parser.add_argument("--preauthorize-model", action=argparse.BooleanOptionalAction, default=None, help="Require trusted adapter request reservations; default CLI adapter has no prompt counter and refuses before dispatch")
    parser.add_argument("--accept-request-bound-violation", action="store_true", help="Acknowledge a verified request bound violation after repairing the adapter counter; usage/budgets remain")
    parser.add_argument("--max-duration-seconds", type=float, help="Wall duration from original turn start, including time between resumes")
    parser.add_argument("--model-retries", type=int, default=DEFAULT_MODEL_RETRIES, help="Retries after transport timeouts and transient model errors; each retry is a billed model attempt (0-4; default 2)")
    parser.add_argument("--tool-retries", type=int, default=0, help="Retries of explicitly safe, retryable tool failures (0-4)")
    parser.add_argument("--allow-write", action=argparse.BooleanOptionalAction, default=False, help="Allow file writes")
    parser.add_argument("--allow-command", action=argparse.BooleanOptionalAction, default=False, help="Allow subprocess commands")
    parser.add_argument("--background-jobs", action=argparse.BooleanOptionalAction, default=False, help="Add start_job/job_list/job_output/job_kill/job_wait/job_settle: long-running argv commands that outlive the turn (requires --allow-command to start or kill; local backend only; a timed-out run_command moves to a job; jobs end with this process unless started with keep_running); see docs/background_jobs.md")
    parser.add_argument("--vision", action=argparse.BooleanOptionalAction, default=False, help="Add view_image: the agent can look at PNG/JPEG/GIF/WebP files of the workspace, sent as native image blocks (never as text); a small first-use probe and a usage check after every request with images turn it off when the provider bills images as text; not with --preauthorize-model or --estimate-model; see docs/vision.md")
    parser.add_argument("--vision-max-images", type=int, help="--vision: images attached to one request, most recent first (1-20; default 4)")
    parser.add_argument("--image-detail", choices=list(VISION_DETAILS), help="--vision: auto (default) or low (provider downscales, e.g. DeepSeek to 512x512)")
    parser.add_argument("--image-token-cap", type=int, help="--vision: upper bound of prompt tokens per image for the usage check (default: 1024 for the official DeepSeek API, else 4096)")
    parser.add_argument("--allow-memory-publish", action=argparse.BooleanOptionalAction, default=False, help="Allow publishing/withdrawing workspace-shared reference notes")
    parser.add_argument("--mode", choices=list(MODES), help="Permission preset: read-only (default: no writes or commands), edit (= --allow-write), full (= --allow-write --allow-command); replaces permission settings from --config; --tool-policy can only restrict it further")
    parser.add_argument("--auto-approve", action=argparse.BooleanOptionalAction, default=False, help="--mode full: run commands (run_command, verify_command, start_job) and non-read-only MCP tools without asking, as before; by default --mode full asks before each of them. --tool-policy still applies. Only valid with --mode full (ignored when it comes from --config)")
    parser.add_argument("--output-format", choices=list(OUTPUT_FORMATS), default="text", help="One-shot prompt or --resume output: text (default, unchanged), json (one object on stdout) or jsonl (metadata events, then a result line); see docs/output.md")
    parser.add_argument("--backend", choices=["local", "docker"], default=None, help="Where commands and file tools run: local (default; the host, not a sandbox) or docker (one container per run, no network by default); see docs/docker_backend.md")
    parser.add_argument("--docker-image", help=f"--backend docker: image to run (default {DEFAULT_DOCKER_IMAGE}); it must already be pulled")
    parser.add_argument("--docker-network", choices=["none", "bridge"], help="--backend docker: none (default, no network access) or bridge (explicitly allow network access)")
    parser.add_argument("--sandbox", choices=list(SANDBOX_MODES), default=None, help="--backend local: OS sandbox for command processes: off (default, unconfined), read-only (writes only to a per-run temp dir) or workspace-write (also the workspace, except .git/.venv/.baseagent); no network unless --sandbox-network; exits with code 3 when this host cannot enforce it (native Windows); see docs/sandbox.md")
    parser.add_argument("--sandbox-network", action=argparse.BooleanOptionalAction, default=None, help="--sandbox read-only/workspace-write: allow network access for commands (default: denied)")
    parser.add_argument("--auto-review", action=argparse.BooleanOptionalAction, default=False, help="Built-in approval reviewer (default off): a tool call that would ask you for approval is decided by a separate model call that sees only your messages, the tool name and its arguments; a denied call does not run and the agent gets the reason; after 3 denials in a row or 20 in a session it asks you again. Ignored with --harness-url. See docs/permission-classifier.md")
    parser.add_argument("--auto-review-model", help="--auto-review: model name for the reviewer on the same provider (default: this run's model)")
    parser.add_argument("--harness-url", help="Enable optional HarnessKnight security evaluation")
    parser.add_argument("--harness-fail-mode", choices=["closed", "open"], default="closed")
    parser.add_argument("--harness-timeout", type=float, default=3.0)
    parser.add_argument("--project-rules", action=argparse.BooleanOptionalAction, default=None, help="Show the workspace AGENTS.md project rules to the model (default on; --no-project-rules hides the text, write digests still apply); see README 项目规则文件")
    parser.add_argument("--mcp-config", type=Path, help="MCP servers JSON (mcpServers: command/args/env per server, stdio only); default: .mcp.json in the workspace root; without either, MCP is off; see docs/mcp.md")
    parser.add_argument("--mcp-strict", action="store_true", help="Exit with code 2 when a configured MCP server or tool cannot be used (default: skip it with a warning on stderr)")
    parser.add_argument("--trace", action=argparse.BooleanOptionalAction, default=False, help="Show model steps and tool names on stderr")
    parser.add_argument("--tool-package", action="append", choices=["coding", "memory", "shared-memory"], help="Select built-in tool packages; repeat to combine (default: all)")
    parser.add_argument("--skills-dir", action="append", type=Path, help="Explicit local skill package directory; repeat to combine")
    parser.add_argument("--watchdog", action=argparse.BooleanOptionalAction, default=None, help="Enable task-level stall, repeat, budget and timeout inspection")
    parser.add_argument("--watchdog-stall-steps", type=int, help="Hint after this many steps without a write or verify (0 disables; suggested 3)")
    parser.add_argument("--watchdog-stall-abort-steps", type=int, help="Abort after this many stalled steps (0 disables; suggested 5)")
    parser.add_argument("--watchdog-repeat-abort", type=int, help="Abort after this many equivalent tool calls (0 disables; suggested 4)")
    parser.add_argument("--watchdog-max-steps", type=int, help="Task step budget enforced by Watchdog (0 disables)")
    parser.add_argument("--watchdog-max-tokens", type=int, help="Task token budget enforced by Watchdog (0 disables)")
    parser.add_argument("--watchdog-max-seconds", type=float, help="Task wall-clock budget enforced by Watchdog (0 disables)")
    parser.add_argument("--watchdog-tool-timeout", type=float, help="Single-tool timeout in seconds (0 disables)")
    parser.add_argument("--ui", choices=["cli", "tui", "web"], default="cli", help="Interactive chat frontend: cli (default, line-based), tui (Textual; extra 'tui') or web (local FastAPI + SSE page; extra 'web')")
    parser.add_argument("--host", help="--ui web: address to bind (default 127.0.0.1); any non-loopback address requires --token")
    parser.add_argument("--port", type=int, help="--ui web: port (default 8765)")
    parser.add_argument("--token", help="--ui web: access token required on every request (or BASEAGENT_WEB_TOKEN); mandatory off localhost")
    if configure_parser is not None:
        configure_parser(parser)
    bootstrap = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    bootstrap.add_argument("--config", type=Path)
    # Only explicit command-line permission flags count for --mode conflicts (not --config defaults).
    bootstrap.add_argument("--allow-write", action=argparse.BooleanOptionalAction, default=None)
    bootstrap.add_argument("--allow-command", action=argparse.BooleanOptionalAction, default=None)
    bootstrap.add_argument("--auto-approve", action=argparse.BooleanOptionalAction, default=None)
    initial, _ = bootstrap.parse_known_args(argv)
    defaults = {}
    if initial.config is not None:
        try:
            defaults = load_harness_config(initial.config)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
    # Append actions must replace configured arrays, rather than concatenate them.
    packages_default = defaults.pop("tool_package", None)
    skills_default = defaults.pop("skills_dir", [])
    parser.set_defaults(**defaults)
    args = parser.parse_args(argv)
    if not math.isfinite(args.harness_timeout) or args.harness_timeout <= 0:
        parser.error("--harness-timeout must be positive and finite")
    if args.max_completion_tokens is None:
        args.max_completion_tokens = 16000 if args.provider == "anthropic" else 4096
    if args.tool_package is None:
        args.tool_package = packages_default
    if args.skills_dir is None:
        args.skills_dir = skills_default
    if (args.max_steps is not None and args.max_steps < 1) or (args.max_model_calls is not None and args.max_model_calls < 1) or (args.max_tool_calls is not None and args.max_tool_calls < 0):
        parser.error("step/model limits must be positive and tool limit nonnegative")
    session_operation = args.resume or args.inspect_session or args.task_tree or args.acknowledge_task_bound or args.resolve_tool is not None or args.approve_tool is not None or args.deny_tool is not None or args.cancel_session or args.clear_cancel is not None or args.events or args.follow_events is not None or args.prune_events is not None or args.shared_memory or args.resolve_usage is not None or args.export_session is not None or args.delete_session or args.checkpoints or args.rewind is not None or args.context_report
    database_operation = args.list_sessions or args.backup_db is not None or args.cleanup_days is not None
    trust_operation = args.mcp_trust or args.mcp_untrust
    operation = session_operation or database_operation or args.eval_harness or args.list_tool_packages or trust_operation
    interactive = not operation and args.prompt is None
    if interactive:
        # Chat turns are open-ended; one-shot defaults stay unchanged for scripts.
        if args.max_steps is None:
            args.max_steps = CHAT_MAX_STEPS
            if args.max_model_calls is None:
                args.max_model_calls = CHAT_MAX_STEPS
        if args.wrapup_hint_steps is None:
            args.wrapup_hint_steps = CHAT_WRAPUP_HINT_STEPS
    if (args.eval_report or args.eval_case) and not args.eval_harness:
        parser.error("evaluation report/cases require --eval-harness")
    if args.main_agent and not interactive:
        parser.error("--main-agent applies to interactive chat; one-shot prompts stay single-agent")
    if args.main_agent and args.subtasks_config:
        parser.error("--subtasks-config is a named-subtask debugging entry; use it with --no-main-agent")
    if args.max_workers is not None and args.prompt is not None:
        parser.error("--max-workers applies to chat with subagents; one-shot prompts stay single-agent")
    if args.max_workers is not None and args.max_workers < 1:
        parser.error("--max-workers must be positive")
    if args.budget_cny is not None:
        try:
            if not Decimal(args.budget_cny) > 0:
                raise ValueError
        except (ArithmeticError, ValueError):
            parser.error("--budget-cny must be a positive number")
    for flag, value in (("--input-cny-per-million", args.input_cny_per_million),
                        ("--output-cny-per-million", args.output_cny_per_million)):
        if value is not None:
            try:
                cny_rate(value)
            except ValueError:
                parser.error(f"{flag} must be a nonnegative number")
    try:
        # Resolved again after .env is loaded; set here so every budget has rates.
        args.input_rate, args.output_rate = budget_rates(args)
    except ValueError as exc:
        parser.error(str(exc))
    if args.eval_harness and (args.prompt is not None or args.session or args.root):
        parser.error("evaluation uses isolated fixtures; omit prompt, session and root")
    if args.list_tool_packages and (args.prompt is not None or args.session):
        parser.error("package discovery requires no prompt or session")
    if trust_operation and (args.prompt is not None or args.session):
        parser.error("--mcp-trust/--mcp-untrust apply to the workspace .mcp.json (--root); omit prompt and session")
    if session_operation and (not args.session or args.prompt is not None):
        parser.error("resume/inspect/resolve require --session and no prompt")
    if database_operation and (args.session is not None or args.prompt is not None):
        parser.error("list/backup/cleanup operate on --db without --session or a prompt")
    if args.discard_unfinished and not args.delete_session:
        parser.error("--discard-unfinished requires --delete-session")
    if args.apply_cleanup and args.cleanup_days is None:
        parser.error("--apply-cleanup requires --cleanup-days")
    if args.cleanup_days is not None and (not math.isfinite(args.cleanup_days) or args.cleanup_days <= 0):
        parser.error("cleanup age must be positive and finite")
    if bool(args.resolve_tool) != bool(args.result_file):
        parser.error("--resolve-tool requires --result-file, and vice versa")
    if bool(args.approve_tool or args.deny_tool) != bool(args.approval_digest):
        parser.error("approve/deny requires --approval-digest, and vice versa")
    if args.task_id is not None and (not args.task_id.strip() or len(args.task_id) > 128):
        parser.error("--task-id must be 1-128 nonblank characters")
    if args.task_id and not (args.approve_tool or args.deny_tool or args.resolve_tool or args.resolve_usage or args.acknowledge_task_bound or args.cancel_session or args.clear_cancel):
        parser.error("--task-id requires approval, tool/usage reconciliation, bound acknowledgment or cancellation")
    if args.acknowledge_task_bound and not args.task_id:
        parser.error("--acknowledge-task-bound requires --task-id")
    if args.event_page and not args.events:
        parser.error("--event-page requires --events")
    if args.event_prune_digest and args.prune_events is None:
        parser.error("--event-prune-digest requires --prune-events")
    for value in (args.max_context_bytes, args.max_tool_context_bytes):
        if value is not None and value < 256:
            parser.error("context byte limits must be >= 256")
    if args.compaction_max_chars is not None and args.compaction_max_chars < 0:
        parser.error("compaction character budget must be nonnegative")
    if args.compaction_keep_turns is not None and args.compaction_keep_turns < 1:
        parser.error("compaction keep turns must be positive")
    for value in (args.compaction_window_tokens, args.compaction_reserve_tokens, args.compaction_safety_tokens,
                  args.compaction_tail_chars, args.compaction_min_prefix_chars, args.spill_threshold_tokens,
                  args.spill_single_chars, args.spill_total_chars, args.spill_max_age_turns,
                  args.spill_old_preview_chars, args.spill_preview_chars, args.spill_head_lines,
                  args.spill_tail_lines):
        if value is not None and value < 0:
            parser.error("compaction and spill budgets must be nonnegative")
    for value in (args.compaction_min_tail_items, args.compaction_max_tail_items,
                  args.compaction_max_input_chars):
        if value is not None and value < 1:
            parser.error("compaction counts and summarizer input limits must be positive")
    if args.max_total_tokens is not None and args.max_total_tokens < 1:
        parser.error("token budget must be positive")
    if args.max_duration_seconds is not None and (not math.isfinite(args.max_duration_seconds) or args.max_duration_seconds <= 0):
        parser.error("duration budget must be positive and finite")
    if not 0 <= args.model_retries <= 4 or not 0 <= args.tool_retries <= 4:
        parser.error("retry counts must be 0-4")
    if args.provider != "anthropic" and (args.thinking is not None or args.effort is not None):
        parser.error("--thinking and --effort apply to --provider anthropic")
    if args.provider == "anthropic":
        if args.stream:
            parser.error("--stream is not supported with --provider anthropic: streaming is implemented for "
                         "OpenAI-compatible chat completions only; run without --stream (replies arrive whole)")
        if args.request_bound_profile or args.preauthorize_model or args.estimate_model or args.tokenizer_file:
            parser.error("--provider anthropic has no request reservations: --preauthorize-model, "
                         "--request-bound-profile, --estimate-model and --tokenizer-file apply to OpenAI-compatible providers")
        if args.max_completion_tokens < 1:
            parser.error("--max-completion-tokens must be positive")
        if type(args.thinking) is int and args.thinking >= args.max_completion_tokens:
            parser.error("--thinking budget must be below --max-completion-tokens")
    if args.ui != "cli" and not interactive:
        parser.error("--ui tui/web applies to interactive chat; one-shot prompts and session operations stay on the CLI")
    if args.force and args.rewind is None:
        parser.error("--force applies to --rewind")
    if args.rewind is not None:
        from baseagent.session.checkpoints import parse_target
        try:
            rewind_target = parse_target(args.rewind)
        except ValueError as exc:
            parser.error(f"--rewind: {exc}")
    if args.mode is not None:
        if operation and not args.resume:
            parser.error("--mode applies to one-shot prompts, --resume and interactive chat")
        allow_write, allow_command = MODES[args.mode]
        for flag, explicit, wanted in (("allow-write", initial.allow_write, allow_write),
                                       ("allow-command", initial.allow_command, allow_command)):
            if explicit is not None and explicit != wanted:
                given = f"--{flag}" if explicit else f"--no-{flag}"
                parser.error(f"--mode {args.mode} conflicts with {given}: {args.mode} means "
                             f"{'--' if wanted else '--no-'}{flag}; drop one of them")
        # The preset replaces permission settings that came from --config.
        args.allow_write, args.allow_command = allow_write, allow_command
    if initial.auto_approve and args.mode != "full":
        # Nothing asks by default outside --mode full; a configured auto_approve is simply unused there.
        parser.error("--auto-approve applies to --mode full (read-only and edit modes run no commands; "
                     "--allow-command alone never asks by default)")
    # --mode full asks before destructive open-world tools unless --auto-approve (docs/tool_annotations.md).
    command_floor = args.mode == "full" and not args.auto_approve
    if not args.vision and (args.vision_max_images is not None or args.image_detail is not None
                            or args.image_token_cap is not None):
        parser.error("--vision-max-images, --image-detail and --image-token-cap apply to --vision")
    if args.vision_max_images is not None and not 1 <= args.vision_max_images <= 20:
        parser.error("--vision-max-images must be 1-20")
    if args.image_token_cap is not None and args.image_token_cap < 1:
        parser.error("--image-token-cap must be positive")
    if args.vision and (args.preauthorize_model or args.estimate_model):
        parser.error("--vision cannot be combined with --preauthorize-model or --estimate-model: the first-use image "
                     "probe has no reservation or estimate yet")
    if args.auto_review_model and not args.auto_review:
        parser.error("--auto-review-model applies to --auto-review")
    if args.auto_review and args.harness_url:
        # One reviewer per run: HarnessKnight keeps its own (fail-closed) review; the built-in one stays off.
        print(AUTO_REVIEW_HK_NOTE, file=sys.stderr)
        args.auto_review, args.auto_review_model = False, None
    if args.auto_review and (not operation or args.resume):
        budgets = [flag for flag, value in (("--preauthorize-model", args.preauthorize_model),
                                            ("--estimate-model", args.estimate_model),
                                            ("--max-total-tokens", args.max_total_tokens),
                                            ("--budget-cny", args.budget_cny)) if value]
        if budgets:
            parser.error(f"--auto-review cannot be combined with {', '.join(budgets)}: the reviewer's model calls are "
                         "not reserved or charged to turn budgets yet (docs/permission-classifier.md)")
    if args.compaction_model_notes and (not operation or args.resume):
        budgets = [flag for flag, value in (("--preauthorize-model", args.preauthorize_model),
                                            ("--estimate-model", args.estimate_model),
                                            ("--max-total-tokens", args.max_total_tokens),
                                            ("--budget-cny", args.budget_cny)) if value]
        if budgets:
            parser.error(f"--compaction-model-notes cannot be combined with {', '.join(budgets)}: the notes' model calls "
                         "are not reserved or charged to turn budgets yet (docs/context.md)")
    if args.context_window_tokens is not None and args.context_window_tokens < 1024:
        parser.error("--context-window-tokens must be at least 1024")
    if args.context_anchor_chars is not None and args.context_anchor_chars < 0:
        parser.error("--context-anchor-chars must be nonnegative")
    derive_context_budget(args)
    if (args.mcp_config is not None or args.mcp_strict) and operation and not args.resume:
        parser.error("--mcp-config and --mcp-strict apply to one-shot prompts, --resume and interactive chat")
    if args.output_format != "text":
        if interactive:
            parser.error(f"--output-format {args.output_format} applies to one-shot prompts and --resume; "
                         "interactive chat writes to a terminal or UI")
        if operation and not args.resume:
            parser.error(f"--output-format {args.output_format} applies to one-shot prompts and --resume; "
                         "session and database operations already print JSON or fixed text")
    if args.backend != "docker" and (args.docker_image is not None or args.docker_network is not None):
        given = "--docker-image" if args.docker_image is not None else "--docker-network"
        parser.error(f"{given} applies to --backend docker" + (" (not --backend local)" if args.backend == "local" else ""))
    if args.backend == "docker" and operation and not args.resume:
        parser.error("--backend docker applies to one-shot prompts, --resume and interactive chat; "
                     "--checkpoints and --rewind restore docker sessions on the host without a container")
    sandbox_mode = args.sandbox or "off"
    if args.sandbox_network is not None and sandbox_mode == "off":
        parser.error("--sandbox-network applies to --sandbox read-only or workspace-write")
    if args.backend == "docker" and sandbox_mode != "off":
        # Redundant and misleading: the container already confines commands (and runs the file tools).
        parser.error(f"--sandbox {sandbox_mode} applies to --backend local; --backend docker already isolates "
                     "commands in a container (use --docker-network for network access)")
    if args.ui != "web" and (args.host is not None or args.port is not None or args.token is not None):
        parser.error("--host, --port and --token apply to --ui web")
    if args.ui == "web":
        from baseagent.web.config import web_settings
        try:
            web = web_settings(args.host, args.port, args.token or os.getenv("BASEAGENT_WEB_TOKEN"))
        except ValueError as exc:
            print(f"--ui web: {exc}", file=sys.stderr)
            return 2
    if args.ui != "cli":
        missing = _missing_frontend(args.ui)
        if missing:
            print(missing, file=sys.stderr)
            return 2

    machine = MachineOutput(args.output_format)
    if machine.enabled and not args.session:
        # json/jsonl report the session id even when the run fails before the first checkpoint.
        args.session = uuid4().hex

    def build_adapter(model_name=None):
        """The provider adapter for this run's model settings. The side chat builds its own instance with
        exactly these settings (docs/side.md); nothing about the main model changes. ``model_name``
        (--auto-review-model) only renames the model for the --auto-review reviewer's own instance."""
        load_dotenv()
        name = model_name or args.model
        if args.provider == "anthropic":
            return initialize_model(name, provider="anthropic", timeout=ANTHROPIC_TIMEOUT_SECONDS,
                                    max_completion_tokens=args.max_completion_tokens,
                                    generation=anthropic_generation(args) or None)
        return initialize_model(name, provider=args.provider,
                                **({"request_bound": LazyModel().bound()} if args.request_bound_profile else {}),
                                **({"token_estimator": estimator, "max_completion_tokens": args.max_completion_tokens} if estimator else {}))

    # Defer provider configuration: inspection, reconciliation, and cached completion
    # need no model key and must not make an API call.
    class LazyModel:
        adapter = None

        def bound(self):
            configuration = model_configuration(args.model, provider=args.provider)
            return request_bound_profile(args.request_bound_profile, configuration["model_name"], configuration["base_url"], args.max_completion_tokens)

        def estimate_request(self, messages, tools):
            return estimator.reserve_request(messages, tools, args.max_completion_tokens)

        def reserve_request(self, messages, tools):
            if args.request_bound_profile:
                return self.bound().reserve_request(messages, tools)
            raise ReservationUnavailable("CLI adapter has no trusted prompt token counter; configure Model(token_counter=...) through the library before using preauthorization")

        def complete_reserved(self, messages, tools, **kwargs):
            self.initialize()
            return self.adapter.complete_reserved(messages, tools, **kwargs)

        def complete(self, messages, tools):
            return self.complete_with_timeout(messages, tools)

        def complete_with_timeout(self, messages, tools, *, timeout=None):
            self.initialize()
            if timeout is not None:
                return self.adapter.complete_with_timeout(messages, tools, timeout=timeout)
            return self.adapter.complete(messages, tools)

        def initialize(self):
            if self.adapter is None:
                self.adapter = build_adapter()

        # One-shot --stream: the kernel streams only through complete_stream* methods, so the deferred model
        # offers them (whether the adapter streams is known only once it is built). They are used only when
        # stream.enabled is set; chat wraps the main model in LiveReplyModel, which hides them, and workers
        # never receive the stream setting.
        def complete_stream_with_control(self, messages, tools=None, *, cancellation, timeout=None):
            self.initialize()
            if hasattr(self.adapter, "complete_stream_with_control"):
                return self.adapter.complete_stream_with_control(messages, tools, cancellation=cancellation,
                                                                 timeout=timeout)
            return self._whole_reply(messages, tools, cancellation=cancellation, timeout=timeout)

        def complete_stream_with_timeout(self, messages, tools=None, *, timeout=None):
            self.initialize()
            if hasattr(self.adapter, "complete_stream_with_timeout"):
                return self.adapter.complete_stream_with_timeout(messages, tools, timeout=timeout)
            return self._whole_reply(messages, tools, timeout=timeout)

        def _whole_reply(self, messages, tools, *, cancellation=None, timeout=None):
            """An adapter that cannot stream: a stream without deltas that returns the whole reply."""
            yield from ()
            if cancellation is not None and hasattr(self.adapter, "complete_with_control"):
                return self.adapter.complete_with_control(messages, tools, cancellation=cancellation, timeout=timeout)
            return self.complete_with_timeout(messages, tools, timeout=timeout)

        def stream_source(self):
            """Chat replies shown while they arrive (baseagent.chat.live): the adapter when it streams."""
            self.initialize()
            return self.adapter if hasattr(self.adapter, "complete_stream_with_control") else None

    mcp = None
    mcp_skipped = None
    final_rules = None
    backend = None
    backend_info = None
    sandboxed = None
    jobs = None
    signals = {}
    try:
        if args.list_tool_packages:
            from baseagent.capabilities.assembly import BUILTIN_PACKAGES
            print(json.dumps({name: list(tools) for name, tools in BUILTIN_PACKAGES.items()}, ensure_ascii=False, indent=2))
            return 0
        if trust_operation:
            from baseagent.mcp.trust import trust_command, untrust_command
            root = (args.root or Path.cwd()).resolve()
            return trust_command(root) if args.mcp_trust else untrust_command(root)
        if args.eval_harness:
            from baseagent.evaluation import evaluate
            report = evaluate(cases=args.eval_case, report_path=args.eval_report)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0 if report["passed"] else 1
        store = SessionStore(args.db)
        if args.list_sessions:
            print(json.dumps(store.list_sessions(after_id=args.after_session, limit=args.session_limit), ensure_ascii=False, indent=2))
            return 0
        if args.backup_db:
            print(store.backup(args.backup_db))
            return 0
        if args.cleanup_days is not None:
            print(json.dumps(store.cleanup(args.cleanup_days * 86400, dry_run=not args.apply_cleanup, after_id=args.after_session, limit=args.session_limit), ensure_ascii=False, indent=2))
            return 0
        existing = store.load(args.session) if args.session else None
        # Layered context layout (docs/context.md): given now, or kept by the session being continued.
        layered = (args.context_layout == "layered" or args.context_layout is None and existing is not None
                   and (existing.metadata.get("context_config") or {}).get("layout") == "layered")
        if session_operation and existing is None:
            parser.error("session does not exist")
        if args.export_session:
            print(store.export_session(args.session, args.export_session))
            return 0
        if args.delete_session:
            store.delete_session(args.session, discard_unfinished=args.discard_unfinished)
            print(f"Deleted session: {args.session}")
            return 0
        if args.events:
            values = store.event_page(args.session, after=args.after_event, limit=args.event_limit) if args.event_page else store.events(args.session, after=args.after_event, limit=args.event_limit)
            print(json.dumps(values, ensure_ascii=False, indent=2))
            return 0
        if args.follow_events is not None:
            for page in store.follow_events(args.session, after=args.after_event, limit=args.event_limit, duration=args.follow_events):
                print(json.dumps(page, ensure_ascii=False), flush=True)
            return 0
        if args.prune_events is not None:
            print(json.dumps(store.prune_events(args.session, through=args.prune_events, keep_latest=args.keep_events,
                                               expected_digest=args.event_prune_digest), ensure_ascii=False, indent=2))
            return 0
        if args.checkpoints:
            print(json.dumps(store.checkpoints(args.session), ensure_ascii=False, indent=2))
            return 0
        if args.context_report:
            from baseagent.agent.assembly import report_lines
            manifest = (existing.metadata.get("context") or {}).get("manifest")
            if args.output_format == "json":
                print(json.dumps(manifest, ensure_ascii=False, indent=2))
            else:
                print("\n".join(report_lines(manifest)))
            return 0
        if args.rewind is not None:
            if not existing.workspace_root:
                raise ValueError("session has no workspace binding")
            if args.root and args.root.resolve() != Path(existing.workspace_root).resolve():
                raise ValueError("session belongs to a different workspace")
            protected = [store.path, Path(str(store.path) + "-wal"), Path(str(store.path) + "-shm"),
                         Path(str(store.path) + "-journal"), store.lock_dir]
            # Writing back is the user's own restore, so it needs no --allow-write; paths stay inside
            # the workspace boundary and outside protected paths.
            target = Workspace(existing.workspace_root, protected_paths=protected)
            print(json.dumps(store.rewind(target, args.session, rewind_target, force=args.force), ensure_ascii=False, indent=2))
            return 0
        if args.shared_memory:
            if not existing.workspace_root:
                raise ValueError("session has no workspace binding")
            if args.root and args.root.resolve() != Path(existing.workspace_root).resolve():
                raise ValueError("session belongs to a different workspace")
            print(json.dumps(store.search_shared_memory(existing.workspace_root, query=args.memory_query,
                                                       after_key=args.after_memory_key, limit=args.memory_limit), ensure_ascii=False, indent=2))
            return 0
        if args.cancel_session:
            print("Cancellation request: " + store.request_cancellation(args.session, task_id=args.task_id))
            return 0
        if args.clear_cancel:
            store.clear_cancellation(args.session, args.clear_cancel, task_id=args.task_id)
            print("Cancellation acknowledged. Inspect the ledger before resuming.")
            return 0
        if args.approve_tool or args.deny_tool:
            if args.task_id:
                store.decide_task_tool(args.session, args.task_id, args.approve_tool or args.deny_tool,
                                       "allow" if args.approve_tool else "deny", args.approval_digest)
            else:
                store.decide_tool(args.session, args.approve_tool or args.deny_tool,
                                  "allow" if args.approve_tool else "deny", args.approval_digest)
            print("Recorded tool decision. Resume with the same policy and capability settings.")
            return 0
        if args.resolve_usage:
            values = read_json_object(args.resolve_usage, max_bytes=4096, label="usage reconciliation")
            if not isinstance(values, dict) or "unknown_calls" not in values:
                raise ValueError("usage reconciliation requires unknown_calls and token counts")
            unknown_calls = values.pop("unknown_calls")
            if args.task_id:
                store.resolve_task_usage(args.session, args.task_id, TokenUsage.from_dict(values), unknown_calls)
            else:
                store.resolve_usage(args.session, TokenUsage.from_dict(values), unknown_calls)
            print("Recorded verified node model usage." if args.task_id else "Recorded verified model usage. Resume the session to continue.")
            return 0
        if args.acknowledge_task_bound:
            store.acknowledge_task_bound(args.session, args.task_id)
            print("Node bound violation acknowledged. Charged usage and limits are preserved.")
            return 0
        if args.task_tree:
            from baseagent.timestamps import TIME_ZONE, iso_utc
            tree = store.task_tree(args.session)
            # Numbers stay Unix seconds; the *_utc strings mark the time zone for people reading the output.
            tree["time_zone"] = TIME_ZONE
            tree["current_root_turn_started_at_utc"] = iso_utc(tree["current_root_state"].get("turn_started_at"))
            for node in tree["nodes"]:
                node["turn_started_at_utc"] = iso_utc((node.get("state") or {}).get("turn_started_at"))
            print(json.dumps(tree, ensure_ascii=False, indent=2))
            return 0
        if args.inspect_session:
            from baseagent.timestamps import TIME_ZONE, iso_utc
            existing, ledger = store.inspect_session(args.session)
            print(json.dumps({"session_id": args.session, "status": existing.status, "workspace_root": existing.workspace_root,
                              "turn_id": existing.turn_id, "steps": existing.step, "model_calls": existing.model_calls,
                              "tool_calls": existing.tool_calls, "error": existing.error, "metadata": existing.metadata,
                              "max_context_bytes": existing.max_context_bytes, "max_tool_context_bytes": existing.max_tool_context_bytes,
                              "usage": {"prompt_tokens": existing.prompt_tokens, "completion_tokens": existing.completion_tokens,
                                        "total_tokens": existing.total_tokens, "unknown_calls": existing.unknown_usage_calls},
                              "max_total_tokens": existing.max_total_tokens, "max_duration_seconds": existing.max_duration_seconds,
                              "estimate_model": existing.estimate_model, "preauthorize_model": existing.preauthorize_model, "model_reservations": existing.model_reservations,
                              "turn_started_at": existing.turn_started_at,
                              "turn_started_at_utc": iso_utc(existing.turn_started_at), "time_zone": TIME_ZONE,
                              "plan": existing.plan, "plan_revision": existing.plan_revision, "verifications": existing.verifications,
                              "memory_revision": existing.memory_revision, "memory_notes": existing.memory_notes,
                              "history_summary": existing.history_summary,
                              "cancellation_request": store.cancellation(args.session, existing.turn_id),
                              "ledger": ledger}, ensure_ascii=False, indent=2))
            return 0
        if args.resolve_tool:
            result = ToolResult.from_dict(read_json_object(args.result_file, max_bytes=256_000, label="tool reconciliation"))
            if args.task_id:
                store.resolve_task_call(args.session, args.task_id, args.resolve_tool, result)
            else:
                store.resolve_call(args.session, args.resolve_tool, result)
            if args.task_id:
                print(f"Recorded verified node outcome for {args.resolve_tool}.")
            else:
                print(f"Recorded verified outcome for {args.resolve_tool}. Resume with --session {args.session} --resume.")
            return 0
        root = args.root or (Path(existing.workspace_root) if existing and existing.workspace_root else Path.cwd())
        protected = [store.path, Path(str(store.path) + "-wal"), Path(str(store.path) + "-shm"), Path(str(store.path) + "-journal"), store.lock_dir]
        project_rules = args.project_rules is not False
        # Only passed when on, so library defaults (and the default runtime contract) stay as they are.
        vision_options = ({"vision": True, "vision_max_images": args.vision_max_images or 4} if args.vision else {})
        if args.backend == "docker":
            if args.background_jobs:
                # Jobs would run on the host, not in the container: refuse instead of escaping the sandbox.
                raise ValueError("--background-jobs is not supported with --backend docker; jobs would run on the host, outside "
                                 "the container. Drop --background-jobs (long commands then run with run_command inside the "
                                 "container, bounded by its timeout) or drop --backend docker (jobs run unsandboxed on the host)")
            if not args.accept_config_changes and existing is not None and existing.status != "completed":
                planned = {"kind": "docker", "image": args.docker_image or DEFAULT_DOCKER_IMAGE,
                           "network": args.docker_network or "none"}
                mismatch = _backend_mismatch(existing, planned, args.session)
                if mismatch:
                    raise ValueError(mismatch)
            # A closed terminal (SIGHUP) or `kill` (SIGTERM) must still reach cleanup, also while the container
            # starts: DockerBackend.start removes a half-started container, `finally` removes a started one.
            signals = _exit_on_signals()
            try:
                # Starts the container before any model call; Docker problems end the run here (cost 0).
                backend = (backend_factory or _make_backend)(args, root, protected)
            except DockerUnavailable as exc:
                backend_info = {"kind": "docker", "image": args.docker_image or DEFAULT_DOCKER_IMAGE,
                                "network": args.docker_network or "none", "container": None, "unavailable": exc.kind}
                print(f"Docker error ({exc.kind}): {exc}", file=sys.stderr)
                _print_notes(exc)
                if machine.enabled:
                    machine.finish(machine_result(session_id=args.session, status="error", code=BACKEND_UNAVAILABLE_EXIT,
                                                  error=f"Docker error ({exc.kind}): {exc}", backend=backend_info))
                return BACKEND_UNAVAILABLE_EXIT
            except DockerError as exc:
                print(f"Docker error: {exc}", file=sys.stderr)
                _print_notes(exc)
                if machine.enabled:
                    machine.finish(machine_result(session_id=args.session, status="error", code=BACKEND_UNAVAILABLE_EXIT,
                                                  error=f"Docker error: {exc}"))
                return BACKEND_UNAVAILABLE_EXIT
            except ValueError as exc:
                print(f"--backend docker: {exc}", file=sys.stderr)
                return 2
            backend_info = backend.describe()
            for name in getattr(backend, "reaped", []):
                print(f"Removed leftover container {name} of an earlier run that did not exit cleanly.", file=sys.stderr)
            print(f"Backend: {backend.summary()}", file=sys.stderr)
            if args.mode == "full":
                network = "no network access" if backend.network == "none" else "network enabled"
                print(DOCKER_FULL_MODE_NOTE.format(network=network), file=sys.stderr)
            machine.backend(backend_info)
            workspace = Workspace(backend=backend, allow_write=args.allow_write, allow_command=args.allow_command,
                                  allow_memory_publish=args.allow_memory_publish, project_rules=project_rules,
                                  **vision_options)
        else:
            if (not args.accept_config_changes and existing is not None and existing.status != "completed"
                    and (existing.metadata or {}).get("execution_backend")):
                raise ValueError(_backend_mismatch(existing, None, args.session))
            local = None
            if sandbox_mode != "off":
                # Background jobs spawn through the same sandbox (tools/jobs.py); keep_running jobs are refused.
                sandbox_policy = SandboxPolicy(sandbox_mode, network=bool(args.sandbox_network))
                try:
                    # Detects and probes the OS sandbox before any model call; fail closed (cost 0).
                    local = LocalBackend(root, protected_paths=protected, sandbox=sandbox_policy)
                except SandboxUnavailable as exc:
                    backend_info = {"kind": "local", "sandbox": sandbox_mode,
                                    "network": "enabled" if sandbox_policy.network else "none", "unavailable": exc.code}
                    print(f"Sandbox error: {exc}", file=sys.stderr)
                    if machine.enabled:
                        machine.finish(machine_result(session_id=args.session, status="error", code=BACKEND_UNAVAILABLE_EXIT,
                                                      error=f"Sandbox error: {exc}", backend=backend_info))
                    return BACKEND_UNAVAILABLE_EXIT
                sandboxed = local
                backend_info = local.sandbox.describe()
                print(f"Backend: {local.sandbox.summary()}", file=sys.stderr)
                machine.backend(backend_info)
            workspace = Workspace(root if local is None else None, backend=local, allow_write=args.allow_write, allow_command=args.allow_command, allow_memory_publish=args.allow_memory_publish, protected_paths=protected,
                                  project_rules=project_rules, background_jobs=args.background_jobs, **vision_options)
            jobs = workspace.jobs
            if jobs is not None:
                jobs.owner = args.session   # completion notices go to the session that started the job
        from baseagent.tools.instructions import describe_rules, rules_summary
        rules = rules_summary(workspace, enabled=project_rules)
        if rules is not None and rules.get("truncated") and project_rules:
            print(describe_rules(rules), file=sys.stderr)
        if args.mode == "full" and isinstance(workspace.backend, LocalBackend):
            if sandboxed is not None:
                print(SANDBOX_FULL_MODE_NOTE.format(summary=sandboxed.sandbox.summary()), file=sys.stderr)
            else:
                print(FULL_MODE_WARNING, file=sys.stderr)
        policy = ToolPolicy()
        if args.tool_policy:
            policy = ToolPolicy.from_dict(read_json_object(args.tool_policy, max_bytes=20_000, label="tool policy"), workspace=workspace)
        if command_floor:
            # Part of the policy contract only while active: other modes and --auto-approve stay byte-identical.
            with_command_floor(policy)
            print(FULL_MODE_ASK_NOTE, file=sys.stderr)
        completion = None
        subtasks = None
        # Existing sessions keep the mode they started with (docs/router_worker.md "模式开关"). New chats default
        # to an agent that works itself and may start subagents; --no-main-agent: no subagents; --main-agent:
        # the legacy main agent that only dispatches. One-shot prompts and --subtasks-config stay single-agent.
        requested = None if args.main_agent is None else (MAIN_AGENT_MODE if args.main_agent else SINGLE_AGENT_MODE)
        if existing:
            mode = session_mode(existing)
        elif not interactive or args.subtasks_config:
            mode = SINGLE_AGENT_MODE
        else:
            mode = requested or AGENT_MODE
        main_agent = mode == MAIN_AGENT_MODE            # legacy: only talks and dispatches
        subagents = mode in SUBAGENT_MODES              # has a WorkerManager (background subagents)
        if interactive and existing and requested is not None and requested != mode:
            print(f"Note: this session was started in {MODE_NAMES.get(mode, mode)} mode and keeps that mode.",
                  file=sys.stderr)
        if subagents and args.subtasks_config:
            raise ValueError(f"--subtasks-config cannot be combined with a {mode} session")
        if subagents and args.prompt is not None:
            # Results of background subagents are pushed into a chat; a one-shot prompt has none.
            raise ValueError(f"session {args.session} is a {mode} chat session with subagents; a one-shot prompt runs a "
                             f"single agent and cannot continue it. Continue it in chat: baseagent --session {args.session}")
        if args.subtasks_config:
            from baseagent.agent.subtasks import SubtaskRuntime
            configuration = read_json_object(args.subtasks_config, max_bytes=32000, label="subtask configuration")
            subtasks = SubtaskRuntime.from_dict(configuration, workspace=workspace)
        requirements = (read_json_object(args.completion_policy, max_bytes=20_000, label="completion policy")
                        if args.completion_policy else {"require_plan": False, "checks": [], "artifacts": []})
        if args.test_command is not None:
            requirements["test_fix"] = {**requirements.get("test_fix", {}), "argv": args.test_command}
        for field, value in (("max_iterations", args.test_fix_max_iterations), ("output_max_chars", args.test_fix_output_max_chars)):
            if value is not None:
                if "test_fix" not in requirements:
                    raise ValueError("test-fix settings require --test-command or completion policy test_fix")
                requirements["test_fix"][field] = value
        if args.completion_policy or "test_fix" in requirements:
            completion = CompletionPolicy(workspace, requirements)
        load_dotenv()
        args.input_rate, args.output_rate = budget_rates(args)
        if args.request_bound_profile and not args.preauthorize_model:
            raise ValueError("request bound profile requires --preauthorize-model")
        if args.request_bound_profile and not 1 <= args.max_completion_tokens <= 393216:
            raise ValueError("request bound output cap must be 1-393216 tokens")
        estimating = args.estimate_model or bool(existing and existing.estimate_model)
        if estimating and (args.preauthorize_model or args.request_bound_profile):
            raise ValueError("estimated and strict budgets cannot be combined")
        cached = bool(existing and existing.status == "completed" and args.prompt is None and not interactive)
        if args.provider == "anthropic" and model_factory is None and not cached:
            anthropic_configuration(args.model)  # readable missing-key error before any model call
        if (estimating and not args.tokenizer_file and not cached) or (args.tokenizer_file and not estimating):
            raise ValueError("estimated budgets require --tokenizer-file; tokenizer-file requires estimated mode")
        if estimating and not 1 <= args.max_completion_tokens <= 393216:
            raise ValueError("estimated output cap must be 1-393216 tokens")
        estimator = TokenizerEstimator(args.tokenizer_file, margin_percent=args.estimate_margin_percent, fixed_margin=args.estimate_fixed_margin) if estimating and args.tokenizer_file else None
        source_root = Path(__file__).parent
        source_hashes = {str(path.relative_to(source_root)): sha256(path.read_bytes()).hexdigest() for path in sorted(source_root.rglob("*.py"))}
        config = {"harness_source": digest(source_hashes), "openai_version": version("openai"), "jsonschema_version": version("jsonschema"),
                  "model": args.model or os.getenv("BASEAGENT_LLM_MODEL") or os.getenv("DEEPSEEK_MODEL", "deepseek-chat"),
                  "endpoint": os.getenv("BASEAGENT_LLM_BASE_URL") or os.getenv("DEEPSEEK_BASE_URL"),
                  "context_policy_version": 1}
        # An explicit provider records only its own namespace; the default keeps the contract above.
        if args.provider == "anthropic":
            config["model"], config["endpoint"] = anthropic_target(args.model)
        elif args.provider == "deepseek":
            config["model"] = args.model or os.getenv("DEEPSEEK_MODEL", "deepseek-chat")
            config["endpoint"] = os.getenv("DEEPSEEK_BASE_URL")
        elif args.provider == "openai-compatible":
            config["model"] = args.model or os.getenv("BASEAGENT_LLM_MODEL")
            config["endpoint"] = os.getenv("BASEAGENT_LLM_BASE_URL")
        spill_settings = {
            "enabled": args.spill_enabled, "threshold_tokens": args.spill_threshold_tokens,
            "single_chars": args.spill_single_chars, "total_chars": args.spill_total_chars,
            "max_age_turns": args.spill_max_age_turns, "old_preview_chars": args.spill_old_preview_chars,
            "preview_chars": args.spill_preview_chars, "head_lines": args.spill_head_lines,
            "tail_lines": args.spill_tail_lines}
        if layered and (existing is None or not (existing.metadata.get("spill_config") or {}).get("clear_high_chars")):
            # Batched clearing of older tool results between a high and a low mark (agent/spill.py "clear").
            limit = args.max_context_bytes or 96_000
            spill_settings.update(clear_high_chars=limit // 2, clear_low_chars=limit * 3 // 10, clear_keep_recent=6,
                                  batch_fit=True)
        if any(value is not None for value in spill_settings.values()):
            config["spill"] = {key: value for key, value in spill_settings.items() if value is not None}
        context_settings = {"layout": args.context_layout, "window_tokens": args.context_window_tokens,
                            "anchor_chars": args.context_anchor_chars, "events": args.context_events}
        if any(value is not None for value in context_settings.values()):
            config["context"] = {key: value for key, value in context_settings.items() if value is not None}
        compaction_settings = {
            "window_tokens": args.compaction_window_tokens, "reserve_tokens": args.compaction_reserve_tokens,
            "safety_tokens": args.compaction_safety_tokens, "tail_chars": args.compaction_tail_chars,
            "min_tail_items": args.compaction_min_tail_items, "max_tail_items": args.compaction_max_tail_items,
            "min_prefix_chars": args.compaction_min_prefix_chars,
            "max_summary_input_chars": args.compaction_max_input_chars}
        if any(value is not None for value in compaction_settings.values()):
            config["compaction"] = {key: value for key, value in compaction_settings.items() if value is not None}
        guard_settings = {key: value for key, value in {"wrapup_hint_steps": args.wrapup_hint_steps, "repeat_call_guard": args.repeat_call_guard, "dedupe_reads": args.dedupe_reads}.items() if value is not None}
        if any(value is not None for value in guard_settings.values()):
            config["guards"] = guard_settings
        if args.stream is not None:
            config["stream"] = {"enabled": bool(args.stream)}
        if args.parallel_readonly_tools is not None:
            config["parallel"] = {"readonly": bool(args.parallel_readonly_tools)}
        watchdog_settings = {key: value for key, value in {
            "enabled": args.watchdog, "stall_steps": args.watchdog_stall_steps,
            "stall_abort_steps": args.watchdog_stall_abort_steps, "repeat_abort": args.watchdog_repeat_abort,
            "max_steps": args.watchdog_max_steps, "max_tokens": args.watchdog_max_tokens,
            "max_seconds": args.watchdog_max_seconds, "tool_timeout_seconds": args.watchdog_tool_timeout,
        }.items() if value is not None}
        if watchdog_settings:
            config["watchdog"] = watchdog_settings
        generic_namespace = args.provider not in ("anthropic", "deepseek")
        if args.provider == "anthropic":
            # Recorded so resuming with another provider is a runtime contract change, like a model change.
            config["provider"] = "anthropic"
            config["anthropic"] = {"max_tokens": args.max_completion_tokens, **anthropic_generation(args)}
        elif generic_namespace and os.getenv("BASEAGENT_LLM_PROVIDER"):
            config["provider"] = os.environ["BASEAGENT_LLM_PROVIDER"]
        if generic_namespace and os.getenv("BASEAGENT_LLM_EXTRA_BODY"):
            config["extra_body"] = model_configuration(args.model, provider=args.provider).get("extra_body")
        # Recorded only when set (they change what the model is asked), so existing sessions stay unchanged.
        if generic_namespace and (os.getenv("BASEAGENT_LLM_GENERATION") or os.getenv("BASEAGENT_LLM_MAX_TOKENS")):
            generic = model_configuration(args.model, provider=args.provider)
            config.update({key: generic[key] for key in ("generation", "max_tokens") if key in generic})
        config["retries"] = {"model": args.model_retries, "tool": args.tool_retries, "delay": 0.25}
        if not project_rules:
            # Recorded only when off, so the default runtime contract (and existing sessions) stay unchanged.
            config["project_rules"] = False
        if args.vision:
            # Only when on (docs/vision.md); part of the runtime contract, so resuming with other settings asks.
            from baseagent.agent.vision import default_image_token_cap, set_notice
            config["vision"] = {"max_images": args.vision_max_images or 4, "detail": args.image_detail or "auto",
                                "image_token_cap": args.image_token_cap or default_image_token_cap(config["endpoint"])}
            set_notice(lambda text: print(text, file=sys.stderr))
        if args.request_bound_profile:
            config["request_bound"] = request_bound_profile(args.request_bound_profile, config["model"], config["endpoint"], args.max_completion_tokens).contract()
        if estimator:
            config["token_estimate"] = {**estimator.contract(), "max_completion_tokens": args.max_completion_tokens, "tokenizers_version": version("tokenizers")}
        layers = [ExecutionGuidanceMiddleware(workspace), RepositoryMiddleware(workspace, accept_changes=args.accept_workspace_changes),
                  BackendTagMiddleware({key: backend_info[key] for key in ("kind", "image", "network")}
                                       if backend_info and backend_info.get("kind") == "docker" else None)]
        uses_generic = args.provider == "openai-compatible" or (args.provider is None and any(
            os.getenv("BASEAGENT_LLM_" + name) for name in ("BASE_URL", "API_KEY", "MODEL", "PROVIDER", "EXTRA_BODY")))
        if uses_generic:
            try:
                settings = model_run_metadata(args.model, provider=args.provider)
            except ValueError:
                settings = None   # incomplete configuration: the model call reports it
            if settings is not None:
                layers.append(RunSettingsMiddleware({
                    **settings, "model_retries": args.model_retries,
                    "pricing_cny_per_million": {"input": str(args.input_rate), "output": str(args.output_rate)},
                    "budget_cny": None if args.budget_cny is None else str(args.budget_cny)}))
        if args.harness_url:
            from baseagent.middleware.harnessknight import install_harnessknight
            policy, layers = install_harnessknight(policy, layers, url=args.harness_url,
                fail_mode=args.harness_fail_mode, timeout=args.harness_timeout, agent_version=version("baseagent"))
        auto_reviewer = None
        if args.auto_review:
            # After every permission layer, instead of asking a person (agent/auto_review.py). The policy and its
            # fingerprint stay as they are; only the runtime contract notes that a reviewer decides.
            from baseagent.agent.auto_review import VERSION as AUTO_REVIEW_VERSION, AutoReviewer

            def reviewer_model():
                if reviewer_factory is not None:
                    return reviewer_factory(args)
                if model_factory is not None:
                    return model          # an injected (test) model serves both, as for the side chat
                return build_adapter(args.auto_review_model)
            # In chat (CLI, TUI, Web) the approval itself shows why it asks (chat/session.py); a run without an
            # approval prompt says it on stderr when it happens, and again in its "Agent error" line.
            pause_note = None if interactive else (lambda text: print(f"Note: {text}.", file=sys.stderr))
            auto_reviewer = AutoReviewer(reviewer_model, store=store, on_pause=pause_note)
            config["auto_review"] = {"version": AUTO_REVIEW_VERSION, "model": args.auto_review_model}
            print(AUTO_REVIEW_NOTE, file=sys.stderr)
        notes_summarizer = None
        if args.compaction_model_notes:
            # Deterministic summary plus model-written notes (agent/compaction.py HybridSummarizer); the adapter is
            # built at the first compaction that needs it, like the auto-review reviewer.
            from baseagent.agent.compaction import HybridSummarizer

            class NotesModel:
                adapter = None

                def complete_with_timeout(self, messages, tools, *, timeout=None):
                    if self.adapter is None:
                        self.adapter = (model if model_factory is not None else build_adapter(args.compaction_notes_model))
                    if hasattr(self.adapter, "complete_with_timeout"):
                        return self.adapter.complete_with_timeout(messages, tools, timeout=timeout)
                    return self.adapter.complete(messages, tools)
            notes_summarizer = HybridSummarizer(NotesModel())
            config["compaction_notes"] = {"model": args.compaction_notes_model}
        skills = SkillCatalog(args.skills_dir) if args.skills_dir else None
        tools = (capability_factory(workspace, args, skills, policy) if capability_factory is not None
                 else assemble_capabilities(workspace, packages=args.tool_package, skills=skills,
                                            extensions=history_extensions(layered, args.tool_package)))
        if skills is not None:
            layers.append(SkillMiddleware(skills))
        if not cached:
            # MCP tools join the same registry, so policy, approval, ledger and hooks apply unchanged.
            from baseagent.mcp import McpManager
            mcp = McpManager.from_arguments(args.mcp_config, workspace.root, strict=args.mcp_strict,
                                            client_version=version("baseagent"))
            if mcp is not None and args.mcp_config is None:
                # The project's own .mcp.json starts nothing until the user trusted these exact bytes.
                from baseagent.mcp import trust
                decision = trust.gate(mcp.source, workspace.root,
                                      interactive=interactive and trust.stdin_is_terminal())
                if decision.trusted:
                    mcp.servers = decision.snapshot.servers  # exactly what was shown and hashed
                else:
                    mcp_skipped = decision.skipped()
                    if args.mcp_strict:
                        raise McpStartupError(f"{mcp.source} is not trusted ({decision.reason}); --mcp-strict stops here")
                    mcp = None
            if mcp is not None:
                if backend is not None:
                    print("Note: MCP servers run on the host, not inside the Docker container.", file=sys.stderr)
                mcp.start()
                mcp.register(tools, allow_write=workspace.allow_write)
        base_layers = list(layers)
        # One inbox for the chat's agent: mid-turn user lines, subagent results, job notices (docs/inbox.md).
        from baseagent.agent.inbox import Inbox, InboxMiddleware
        inbox = Inbox()
        if jobs is not None:
            from baseagent.agent.inbox import JobOwnerMiddleware
            layers.append(JobOwnerMiddleware(jobs))
        # A worker handles its own jobs; the chat's agent takes over those of a worker that has ended. Every
        # agent with the entry tools has job_settle (not the legacy main agent), so only there a stated next
        # step stays open after a completed turn.
        layers.append(InboxMiddleware(inbox, jobs=jobs, settles=not main_agent,
                                      active=lambda sid: workers is not None and workers.is_active(sid)))
        interim = None
        if jobs is not None:
            from baseagent.agent.interim import InterimAnswerMiddleware, InterimAnswers
            interim = InterimAnswers()   # the chat session connects it; one-shot text runs print to stderr
            if not interactive and not machine.enabled:
                def print_interim(answer):
                    print(answer.text, file=sys.stderr, flush=True)
                    return None, True
                interim.publish = print_interim
            layers.append(InterimAnswerMiddleware(interim))
        chat_events = None
        from baseagent.chat.middleware import PatchDisplayMiddleware
        if interactive:
            from baseagent.chat import EventBuffer, ToolEventMiddleware
            chat_events = EventBuffer()
            # Previews for chat frontends; observes only. The TUI/Web show these instead of stderr trace lines.
            layers.append(ToolEventMiddleware(chat_events))
            if args.ui == "cli":
                # Outside the trace layer, so the apply_patch diff prints under its "tool result" line.
                layers.append(PatchDisplayMiddleware(lambda text: print(text, file=sys.stderr)))
                layers.append(TraceMiddleware(preview_chars=200, steps=args.trace))
        else:
            if not machine.enabled:
                # Text mode shows the whole apply_patch diff on stderr; json/jsonl keep stderr unchanged.
                layers.append(PatchDisplayMiddleware(lambda text: print(text, file=sys.stderr)))
            if args.trace:
                layers.append(TraceMiddleware())
        retry_layers = []
        if args.model_retries or args.tool_retries:
            retry_layers.append(RetryMiddleware(model_retries=args.model_retries, tool_retries=args.tool_retries))
        layers.extend(retry_layers)
        model = model_factory(args) if model_factory is not None else LazyModel()
        # Continuous chat shows the main (or single) agent's replies while they arrive (docs/ui.md "流式回复").
        # Only the main turn's model is wrapped: workers, the side chat and one-shot runs keep ``model``.
        live = stream_note = None
        main_model = model
        live_layers = []
        if interactive:
            # Stream notes name the main participant as that mode's mode label does (主 Agent only for --main-agent).
            speaker = "主 Agent" if mode == MAIN_AGENT_MODE else "Agent"
            if args.stream is False:
                stream_note = f"已按 --no-stream 关闭流式：{speaker} 的回复会在生成完后整段出现。"
            else:
                from baseagent.chat.live import InterruptedReplyMiddleware, LiveReplies, LiveReplyModel
                live = LiveReplies(chat_events)
                main_model = LiveReplyModel(model, live)
                # Outermost, outside retries: what was shown of a reply that stopped unfinished is kept in the
                # session as an interrupted record (never a message, never a final answer).
                live_layers = [InterruptedReplyMiddleware(live)]
                if args.provider == "anthropic":
                    stream_note = (f"Anthropic 供应商暂不支持流式：{speaker} 的回复会在生成完后整段出现"
                                   "（不是逐段到达；供应商设置没有改动）。")
                elif args.preauthorize_model or args.estimate_model:
                    stream_note = ("--preauthorize-model / --estimate-model 的请求按预留额度整段发送，不支持流式："
                                   f"{speaker} 的回复会在生成完后整段出现。")
                if stream_note:
                    live.unsupported(stream_note)   # recorded as said: not repeated at the first reply
        session = {"id": args.session}
        # Side chat (docs/side.md): a passive copy of each main-agent request (never a worker's) and its own
        # adapter instance with this run's settings. Nothing here changes the main task's requests.
        tap = None
        if interactive:
            from baseagent.agent.side import RequestTap
            tap = RequestTap()
        side_adapter = {}
        side_lock = threading.Lock()

        def side_model():
            if model_factory is not None:
                return model          # an injected (test) model serves both
            with side_lock:
                if "adapter" not in side_adapter:
                    side_adapter["adapter"] = build_adapter()
                return side_adapter["adapter"]
        prompt = system_prompt
        workers = None
        # Chat sessions record their mode; one-shot sessions keep their original metadata.
        if interactive:
            layers.insert(0, SessionTagMiddleware(session_mode=mode))
        if subagents:
            # Workers (subagents) get exactly the entry's tools and prompt. In agent mode the agent keeps the
            # entry tools too and may delegate; the legacy main agent only dispatches.
            # Streaming deltas would print from worker threads into the prompt line, so workers never stream.
            worker_config = {key: value for key, value in config.items() if key != "stream"}

            def run_worker(user_input, *, session_id, tools, system_prompt, max_steps, max_model_calls, max_tool_calls,
                           middleware, cancellation, emit, metadata):
                return run_agent(
                    model, user_input, tools=tools,
                    middleware=[SessionTagMiddleware(**metadata), *base_layers,
                                PatchDisplayMiddleware(emit),
                                TraceMiddleware(preview_chars=200, steps=args.trace, emit=emit),
                                *([ToolEventMiddleware(chat_events, worker=metadata.get("worker_id"))] if chat_events else []),
                                *retry_layers, *middleware],
                    system_prompt=system_prompt, max_steps=max_steps,
                    max_model_calls=max_model_calls, max_tool_calls=max_tool_calls,
                    store=store, session_id=session_id, workspace_root=workspace.root,
                    compaction_max_chars=args.compaction_max_chars, compaction_keep_turns=args.compaction_keep_turns,
                    max_context_bytes=args.max_context_bytes, max_tool_context_bytes=args.max_tool_context_bytes,
                    runtime_config=worker_config, accept_config_changes=args.accept_config_changes,
                    max_total_tokens=args.max_total_tokens, max_duration_seconds=args.max_duration_seconds,
                    tool_policy=policy, cancellation=cancellation,
                    estimate_model=args.estimate_model, preauthorize_model=args.preauthorize_model,
                    auto_review=auto_reviewer,
                    summarizer=notes_summarizer,
                )

            workers = WorkerManager(tools, system_prompt=system_prompt, store=store, runner=run_worker,
                                    max_workers=args.max_workers or CHAT_MAX_WORKERS, inbox=inbox, jobs=jobs,
                                    parent_tools=not main_agent)
            subtasks = workers
            if main_agent:
                prompt = MAIN_AGENT_PROMPT
            else:
                prompt = system_prompt.rstrip() + "\n" + SUBAGENT_PROMPT
                # One writer at a time, the agent included: its destructive tools wait for a writing subagent.
                layers.append(SingleWriterMiddleware(workers))

        pools = {}  # a single agent's pools by turn; with workers, WorkerManager.turn_pool holds them

        pools_lock = threading.Lock()   # the side chat looks pools up from its own thread

        def cached(number, build, replace=False):
            if workers is not None:
                return workers.turn_pool(number, build, replace=replace)
            with pools_lock:
                if replace or number not in pools:
                    pools[number] = build()
                    pools[number].turn = number
                return pools[number]

        def unrecovered_pool(reason, known=()):
            """A turn whose earlier spend cannot be rebuilt (sessions from before budget records). Without an
            explicit --budget-cny it admits nothing; with one, that cap applies to the usage still known."""
            pool = TurnBudget(None, None, budget_cny=args.budget_cny, input_rate=args.input_rate, output_rate=args.output_rate)
            if args.budget_cny is None:
                pool.unrecovered = reason
            for state in known:
                pool.seed(model_calls=state.model_calls, steps=state.step, prompt_tokens=state.prompt_tokens,
                          completion_tokens=state.completion_tokens, unknown=state.unknown_usage_calls > 0)
            return pool

        def turn_budget(resuming=False, limits=None, turn=None, legacy=None):
            """The pool of one main-session turn: model calls and steps shared by the agent and the subagents it
            starts (chat with subagents only) and the --budget-cny cap. A new turn gets a fresh pool. Resuming a turn (another message,
            /continue, --resume) or a worker of an earlier turn reuses that turn's pool, or rebuilds it from
            the usage already saved in the sessions; it never starts again from zero. There is one pool per turn
            in the process: lookups and rebuilds happen under one lock, whichever path comes first.
            ``limits`` (/continue) adds that many steps and model calls on top of what the pool has used; the
            CNY cap is never raised by it. ``legacy`` is a worker record without its turn (old sessions)."""
            from baseagent.agent.workers import seed_turn_usage, spend_recoverable, turn_settings
            from baseagent.session.checkpoints import turn_number
            current = store.load(session["id"]) if session["id"] else None
            if legacy is not None:
                worker = store.load(legacy.session_id)
                return unrecovered_pool("worker_turn_unknown", [worker] if worker is not None else [])
            if current is None or not (resuming or turn is not None):
                steps = (args.max_steps or CHAT_MAX_STEPS) if subagents else None
                calls = (args.max_model_calls or steps) if subagents else None
                fresh = lambda: TurnBudget(calls, steps, budget_cny=args.budget_cny, input_rate=args.input_rate, output_rate=args.output_rate)
                if current is None and session["id"] is None:
                    return fresh()
                # The new turn's number, known now so a rebuild never opens a second pool for it.
                opened = current is not None and any(message.get("role") == "user" for message in current.messages)
                return cached(turn_number(current) + 1 if opened else 1, fresh, replace=True)
            present = turn_number(current)
            number = present if turn is None else turn

            def build():
                records = list(workers.records.values()) if workers is not None else []
                if not spend_recoverable(current, number):
                    # An earlier turn without its saved record: the main agent's share is unknown.
                    known = [state for state in (store.load(record.session_id) for record in records
                                                 if record.main_turn == number) if state is not None]
                    return unrecovered_pool("main_turn_record_missing", known)
                saved_cap, saved_calls, saved_steps = turn_settings(store, current, records, number)
                steps = calls = None
                if subagents:
                    # Limits raised earlier in this turn (for example by /continue) are kept; never lowered.
                    own = (current.max_steps, current.max_model_calls) if number == present else (0, 0)
                    steps = max(args.max_steps or 0, own[0], saved_steps or 0) or CHAT_MAX_STEPS
                    calls = max(args.max_model_calls or 0, own[1], saved_calls or 0) or steps
                # An explicit --budget-cny applies (also to raise the cap); otherwise the turn keeps the cap it had.
                cap = args.budget_cny if args.budget_cny is not None else saved_cap
                return seed_turn_usage(TurnBudget(calls, steps, budget_cny=cap, input_rate=args.input_rate, output_rate=args.output_rate), store, current, records, number)

            pool = cached(number, build)
            if limits is not None and number == present:
                pool.raise_limits(steps=limits[0] - current.step, model_calls=limits[1] - current.model_calls)
            return pool

        if workers is not None:
            workers.budget_factory = turn_budget

        def worker_turn_pool():
            """A worker session resumed on its own (``--session <main>-w<n> --resume``) is still charged to the
            pool of the main turn that dispatched it: rebuilt from the main session and every worker of that
            turn, with that turn's cap and shared limits. Without that it would bypass a spent main-turn cap.
            Its turn comes from the worker session, or else from the main session's worker registry (sessions
            from before the tag). When the turn or its spend cannot be recovered, the pool admits nothing
            unless --budget-cny is given explicitly; it never falls back to no cap."""
            from baseagent.agent.workers import (WorkerRecord, registered_turn, seed_turn_usage, spend_recoverable,
                                                 turn_settings)
            meta = existing.metadata
            main_state = store.load(meta["main_session"]) if meta.get("main_session") else None
            turn = meta.get("main_turn")
            if type(turn) is not int:
                turn = registered_turn(main_state, existing.session_id)
            if turn is None or not spend_recoverable(main_state, turn):
                known = [existing]
                if turn is not None and main_state is not None:
                    known = [state for state in (store.load(value.get("session_id")) for value in
                                                 (main_state.metadata.get("workers") or {}).values()
                                                 if isinstance(value, dict) and value.get("main_turn") == turn)
                             if state is not None] or [existing]
                return unrecovered_pool("worker_turn_unknown" if turn is None else "main_turn_record_missing", known)
            records = [WorkerRecord.from_dict(value) for value in (main_state.metadata.get("workers") or {}).values()]
            if not any(record.session_id == existing.session_id for record in records):
                records.append(WorkerRecord(str(meta.get("worker_id") or "w"), existing.session_id, "", False, main_turn=turn))
            saved_cap, calls, steps = turn_settings(store, main_state, records, turn)
            cap = args.budget_cny if args.budget_cny is not None else saved_cap
            return seed_turn_usage(TurnBudget(calls, steps, budget_cny=cap, input_rate=args.input_rate, output_rate=args.output_rate), store, main_state, records, turn)

        worker_session = existing is not None and existing.metadata.get("session_mode") == "worker"

        def turn_limits(user_input, limits):
            """Limits for this run_agent call. /continue passes raised ``limits`` for the current turn; any other
            chat resume keeps the stored limits when they are higher than the chat defaults."""
            if limits is not None:
                return limits
            values = (args.max_steps, args.max_model_calls, args.max_tool_calls)
            if user_input is None and interactive and session["id"]:
                current = store.load(session["id"])
                if current is not None and current.status != "completed":
                    values = tuple(None if value is None else max(value, stored) for value, stored in
                                   zip(values, (current.max_steps, current.max_model_calls, current.max_tool_calls)))
            return values

        def _run_turn(user_input, limits=None):
            extra = []
            max_steps, max_model_calls, max_tool_calls = turn_limits(user_input, limits)
            # One pool per chat turn: the agent and the subagents started in it draw from it. A resumed turn
            # continues the pool it had (live, or rebuilt from saved usage). A single agent gets a pool only
            # for a --budget-cny cap (given now or kept by the turn being resumed).
            if worker_session and user_input is None:
                pool = worker_turn_pool()
                if (pool.budget_cny is not None or pool.unrecovered or pool.max_model_calls is not None
                        or pool.max_steps is not None):
                    extra.append(SharedBudgetMiddleware(pool, worker=True))
                pool = None
            else:
                # Subagent results that continue the agent (ChatSession.continue_with_results) are an inbox
                # message, not a user turn: they draw from the pool of the turn that dispatched the subagents.
                from baseagent.agent.inbox import is_inbox_message
                continuing = user_input is not None and is_inbox_message(user_input)
                pool = turn_budget(resuming=user_input is None or continuing, limits=limits)
            if pool is not None and (subagents or pool.budget_cny is not None):
                if workers is not None:
                    workers.budget = pool
                extra.append(SharedBudgetMiddleware(pool, worker=False))
            state = run_agent(
                main_model, user_input, tools=tools,
                middleware=[*live_layers, *layers, *extra],
                system_prompt=prompt, max_steps=max_steps,
                max_model_calls=max_model_calls, max_tool_calls=max_tool_calls,
                store=store, session_id=session["id"], workspace_root=workspace.root,
                compaction_max_chars=args.compaction_max_chars, compaction_keep_turns=args.compaction_keep_turns,
                max_context_bytes=args.max_context_bytes, max_tool_context_bytes=args.max_tool_context_bytes,
                runtime_config=config, accept_config_changes=args.accept_config_changes,
                max_total_tokens=args.max_total_tokens, max_duration_seconds=args.max_duration_seconds,
                tool_policy=policy,
                completion_policy=completion,
                estimate_model=args.estimate_model, preauthorize_model=args.preauthorize_model, accept_request_bound_violation=args.accept_request_bound_violation,
                subtasks=subtasks, request_observer=tap, auto_review=auto_reviewer, summarizer=notes_summarizer,
            )
            session["id"] = state.session_id or session["id"]
            return state

        def run_turn(*args_, **kwargs):
            try:
                return _run_turn(*args_, **kwargs)
            except ValueError as exc:
                if args.mode == "full" and str(exc).startswith("session runtime configuration changed"):
                    # An unfinished turn that started before the --mode full default (or with --auto-approve).
                    raise ValueError(f"{exc}. {FLOOR_RESUME_HINT}") from exc
                raise

        def open_side(chat):
            from baseagent.agent.side import SideChat, SideUnavailable, port_for, provider_notes, take_snapshot
            from baseagent.session.checkpoints import turn_number
            if args.preauthorize_model or args.estimate_model:
                raise SideUnavailable("侧聊不支持 --preauthorize-model / --estimate-model：侧聊请求无法按同样的规则预留 "
                                      "token，所以不发送。")
            session_id = chat.session_id or session["id"]
            if not session_id:
                raise SideUnavailable("主会话还没有内容：先和 Agent 说一句话，再打开侧聊。")
            snapshot = take_snapshot(store=store, session_id=session_id, tap=tap, reference=chat.task_reference)
            adapter = side_model()
            streams = hasattr(adapter, "open_stream")

            def pool_for():
                """(main turn, its shared pool) at admission: side spend counts against that turn's cap."""
                current = store.load(session_id)
                try:
                    pool = turn_budget(resuming=True)
                except (ValueError, OSError, sqlite3.Error):
                    pool = unrecovered_pool("side_turn_unknown")
                turn = getattr(pool, "turn", None) or (turn_number(current) if current is not None else 1)
                return turn, pool

            return SideChat(snapshot, store=store, port_factory=lambda: port_for(adapter),
                            publish=chat.side_events.publish, pool_for=pool_for, process_id=chat.process_id,
                            notes=provider_notes(args.provider, streams), streams=streams,
                            max_calls=args.max_model_calls or CHAT_MAX_STEPS, max_total_tokens=args.max_total_tokens)

        if interactive:
            from baseagent.chat import ChatSession
            chat = ChatSession(run_turn=run_turn, store=store, workspace=workspace, session_id=args.session,
                               workers=workers, main_agent=main_agent, mode=mode, events=chat_events, inbox=inbox,
                               interim=interim,
                               continue_steps=args.max_steps or CHAT_MAX_STEPS,
                               continue_tool_calls=args.max_tool_calls or 32,
                               side_factory=lambda chat: open_side(chat), jobs=jobs,
                               live=live, stream_note=stream_note)
            chat.request_tap = tap    # read-only diagnostics: what the side chat's live snapshots start from
            if args.ui == "tui":
                from baseagent.tui.app import run_tui
                return run_tui(chat)
            if args.ui == "web":
                from baseagent.web.server import serve
                return serve(chat, **web)
            from baseagent.cli_chat import run_chat
            return run_chat(session=chat)
        if workers is not None:
            workers.restore(existing)
        if machine.enabled:
            machine.follow(store, args.session)
        state = run_turn(args.prompt)
        if workers is not None:
            # --resume of a turn of a chat with subagents: there is no chat to push into, so wait and print the
            # results.
            from baseagent.chat import ChatSession
            human = sys.stderr if machine.enabled else sys.stdout
            finishing = ChatSession(run_turn=run_turn, store=store, workspace=workspace, session_id=session["id"],
                                    workers=workers, main_agent=main_agent, mode=mode, status_events=False,
                                    printer=lambda stream, text: print(text, file=human if stream == "out" else sys.stderr))
            finishing.finish_workers()
        if machine.enabled:
            # Read before `finally` removes a Docker container: rule metadata comes through the backend.
            final_rules = rules_summary(workspace, enabled=project_rules)
    except KeyboardInterrupt as exc:
        _print_notes(exc)
        if machine.enabled:
            machine.finish(machine_result(session_id=args.session, status="interrupted", code=130,
                                          error="interrupted before the turn finished", backend=backend_info))
        return 130
    except McpStartupError as exc:
        print(f"MCP error: {exc}", file=sys.stderr)
        if machine.enabled:
            machine.finish(machine_result(session_id=args.session, status="error", code=2, error=f"MCP error: {exc}",
                                          backend=backend_info))
        return 2
    except (ValueError, SessionBusy, OSError, sqlite3.Error) as exc:
        print(f"Session error: {exc}", file=sys.stderr)
        if machine.enabled:
            machine.finish(machine_result(session_id=args.session, status="error", code=1, error=f"Session error: {exc}",
                                          backend=backend_info))
        return 1
    finally:
        machine.stop()
        if jobs is not None:
            # Session over (normal end, error, Ctrl+C at exit, /exit): background jobs end with it,
            # except start_job(keep_running=true) jobs, which outlive the harness by design.
            jobs.close()
        if mcp is not None:
            # Session or run over (normal end, error, Ctrl+C): stop every server process group.
            mcp.close()
        if sandboxed is not None:
            # Remove the sandbox's per-run temp directory.
            sandboxed.close()
        if backend is not None:
            # Normal end, Ctrl+C, uncaught exception, /exit, TUI/Web closed: remove this run's container.
            try:
                backend.close()
            except Exception as exc:  # noqa: BLE001 -- report; the next run reaps the leftover container.
                print(f"Docker warning: could not remove container {backend.name}: {exc}", file=sys.stderr)
        _restore_signals(signals)
    print(f"Session: {state.session_id}", file=sys.stderr)
    print(f"Reported tokens: {state.total_tokens}; unknown usage calls: {state.unknown_usage_calls}", file=sys.stderr)
    # json/jsonl: stdout carries only JSON; the human lines below move to stderr.
    human = sys.stderr if machine.enabled else sys.stdout
    if state.final_answer and not machine.enabled:
        print(state.final_answer)
    approval_hint = None
    if command_floor and state.status == "awaiting_approval":
        from baseagent.output import pending_approval
        approval_hint = floor_approval_hint(tools, state.session_id, pending_approval(state, store))
    # A --budget-cny stop is explained below; the kernel's generic token-budget text would name the wrong limit.
    shared = state.status != "completed" and state.metadata.get("shared_budget_exhausted")
    if state.error and not shared:
        print(f"Agent error: {state.error}", file=human)
    if state.status != "completed":
        print(f"Agent stopped: {state.status} (steps: {state.step}, model attempts: {state.model_calls}, tool attempts: {state.tool_calls})", file=human)
        from baseagent.cli_chat import LIMITS, stop_explanation
        if state.status in LIMITS or state.status == "usage_unavailable" or shared:
            print(stop_explanation(state, interactive=False), file=sys.stderr)
        if state.blocked_tool_calls:
            print("Inspect with --inspect-session; verify external effects before --resolve-tool.", file=sys.stderr)
        request = state.metadata.get("approval_request") or {}
        if state.status == "awaiting_approval" and request.get("name") == "apply_patch" and not machine.enabled:
            from baseagent.chat.text import call_request_json, patch_approval_text
            text = patch_approval_text(workspace, call_request_json(store, state, request.get("call_id")))
            if text:
                print(text, file=sys.stderr)
                print(f"Approve with --approve-tool {request.get('call_id')} --approval-digest "
                      f"{request.get('request_digest')} --session {state.session_id}", file=sys.stderr)
        if approval_hint:
            print(approval_hint, file=sys.stderr)
    if machine.enabled:
        value = machine_result(state, model_name=config["model"], store=store, include_patches=machine.format == "json",
                               backend=backend_info)
        if final_rules is not None and final_rules.get("path"):
            # Optional, metadata only (never the rules text); absent without a root AGENTS.md.
            value["project_rules"] = final_rules
        if approval_hint:
            # Optional: only when the --mode full command approval stopped the run (docs/output.md).
            value["approval_hint"] = approval_hint
        if mcp_skipped is not None:
            # Optional: the project's .mcp.json was not trusted, so no server started (names only).
            value["mcp"] = mcp_skipped
        machine.finish(value)
    if state.status != "completed":
        return 130 if state.status == "interrupted" else 1
    return 0


# --ui frontend -> (install extra, modules it needs). Core installs stay unchanged.
FRONTEND_EXTRAS = {"tui": ("tui", ("textual",)), "web": ("web", ("fastapi", "uvicorn"))}


def _missing_frontend(ui):
    """One-line install hint when the optional frontend dependencies are missing."""
    from importlib.util import find_spec
    extra, modules = FRONTEND_EXTRAS[ui]
    absent = [name for name in modules if find_spec(name) is None]
    if not absent:
        return None
    return (f"--ui {ui} needs the optional '{extra}' extra ({', '.join(absent)} not installed): "
            f"uv sync --extra {extra}  (or: pip install 'baseagent[{extra}]')")

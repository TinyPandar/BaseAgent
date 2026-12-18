"""Declarative host defaults. CLI overrides config; config never imports code."""

import math
from decimal import Decimal
from pathlib import Path

from baseagent.backends.sandbox import MODES as SANDBOX_MODES
from baseagent.capabilities.assembly import BUILTIN_PACKAGES
from baseagent.jsondata import read_json_object

SECTIONS = {
    "workspace": {"root", "db"},
    "capabilities": {"tool_packages", "skills_dirs"},
    # auto_approve: --mode full runs commands without asking (--auto-approve); unused in other modes.
    # auto_review: built-in approval reviewer (--auto-review, docs/permission-classifier.md); default off.
    "permissions": {"allow_write", "allow_command", "allow_memory_publish", "auto_approve", "auto_review"},
    "run": {"compaction_max_chars", "compaction_keep_turns", "compaction_window_tokens",
            "compaction_reserve_tokens", "compaction_safety_tokens", "compaction_tail_chars",
            "compaction_min_tail_items", "compaction_max_tail_items", "compaction_min_prefix_chars",
            "compaction_max_input_chars",
            "spill_enabled", "spill_threshold_tokens", "spill_single_chars", "spill_total_chars",
            "spill_max_age_turns", "spill_old_preview_chars", "spill_preview_chars",
            "spill_head_lines", "spill_tail_lines", "wrapup_hint_steps", "repeat_call_guard", "dedupe_reads", "model", "provider", "thinking", "effort", "max_steps", "max_model_calls", "max_tool_calls", "max_context_bytes",
            "max_tool_context_bytes", "max_total_tokens", "max_duration_seconds", "model_retries",
            "tool_retries", "trace", "estimate_model", "preauthorize_model", "max_completion_tokens",
            "tokenizer_file", "estimate_margin_percent", "estimate_fixed_margin", "request_bound_profile",
            "budget_cny", "input_cny_per_million", "output_cny_per_million",
            "project_rules", "background_jobs", "auto_review_model",
            "vision", "vision_max_images", "image_detail", "image_token_cap",
            # Context engineering (docs/context.md).
            "context_layout", "context_window_tokens", "context_anchor_chars", "context_events",
            "compaction_model_notes", "compaction_notes_model"},
    # Command sandbox (docs/sandbox.md): mode -> --sandbox, network -> --sandbox-network.
    "sandbox": {"mode", "network"},
    "policies": {"tool_policy", "completion_policy", "subtasks_config", "test_command", "test_fix_max_iterations", "test_fix_output_max_chars"},
}
PATH_FIELDS = {"root", "db", "tokenizer_file", "tool_policy", "completion_policy", "subtasks_config"}
# Section fields whose argparse destination differs from the field name.
RENAMED = {("sandbox", "mode"): "sandbox", ("sandbox", "network"): "sandbox_network"}
BOOL_FIELDS = SECTIONS["permissions"] | {"sandbox_network", "trace", "estimate_model", "preauthorize_model", "repeat_call_guard", "dedupe_reads", "spill_enabled", "project_rules", "background_jobs", "vision", "context_events", "compaction_model_notes"}
INT_MIN = {"compaction_max_chars": 0, "compaction_keep_turns": 1,
           "compaction_window_tokens": 0, "compaction_reserve_tokens": 0, "compaction_safety_tokens": 0,
           "compaction_tail_chars": 0, "compaction_min_tail_items": 1, "compaction_max_tail_items": 1,
           "compaction_min_prefix_chars": 0, "compaction_max_input_chars": 1,
           "spill_threshold_tokens": 0, "spill_single_chars": 0, "spill_total_chars": 0,
           "spill_max_age_turns": 0, "spill_old_preview_chars": 0, "spill_preview_chars": 0,
           "spill_head_lines": 0, "spill_tail_lines": 0, "wrapup_hint_steps": 0, "max_steps": 1, "max_model_calls": 1, "max_tool_calls": 0,
           "max_context_bytes": 256, "max_tool_context_bytes": 256, "max_total_tokens": 1,
           "model_retries": 0, "tool_retries": 0, "max_completion_tokens": 1,
           "estimate_margin_percent": 0, "estimate_fixed_margin": 0,
           "test_fix_max_iterations": 0, "test_fix_output_max_chars": 1,
           "vision_max_images": 1, "image_token_cap": 1,
           "context_window_tokens": 1024, "context_anchor_chars": 0}


def load_harness_config(path):
    """Return validated argparse defaults, resolving paths against the file."""
    path = Path(path).resolve()
    data = read_json_object(path, max_bytes=32_000, label="harness configuration")
    if type(data.get("version")) is not int or data["version"] != 1:
        raise ValueError("harness configuration requires version: 1")
    unknown = set(data) - {"version", *SECTIONS}
    if unknown:
        raise ValueError("unknown harness configuration sections: " + ", ".join(sorted(unknown)))
    values = {}
    for section, fields in SECTIONS.items():
        settings = data.get(section, {})
        if not isinstance(settings, dict) or set(settings) - fields:
            raise ValueError(f"invalid or unknown fields in configuration section {section}")
        values.update({RENAMED.get((section, key), key): value for key, value in settings.items()})
    for key, value in values.items():
        if key in BOOL_FIELDS:
            if type(value) is not bool:
                raise ValueError(f"{key} must be boolean")
        elif key in INT_MIN:
            if type(value) is not int or value < INT_MIN[key]:
                raise ValueError(f"{key} must be an integer >= {INT_MIN[key]}")
            if key in {"model_retries", "tool_retries"} and value > 4:
                raise ValueError(f"{key} must be 0-4")
        elif key == "max_duration_seconds":
            try:
                valid_duration = type(value) in {int, float} and math.isfinite(value) and value > 0
            except OverflowError:
                valid_duration = False
            if not valid_duration:
                raise ValueError("max_duration_seconds must be positive and finite")
        elif key == "thinking":
            # Anthropic only (docs/providers.md): adaptive, disabled or a legacy budget_tokens integer.
            if value not in ("adaptive", "disabled") and (type(value) is not int or value < 1024):
                raise ValueError("thinking must be adaptive, disabled or an integer >= 1024")
        elif key in {"budget_cny", "input_cny_per_million", "output_cny_per_million"}:
            # Decimal strings (or numbers); prices may be 0 for a free self-hosted model.
            try:
                if type(value) not in (int, float, str) or isinstance(value, bool):
                    raise ValueError()
                number = Decimal(str(value).strip())
                if not number.is_finite() or number < 0 or (key == "budget_cny" and not number > 0):
                    raise ValueError()
            except (ArithmeticError, ValueError):
                raise ValueError(f"{key} must be a {'positive' if key == 'budget_cny' else 'nonnegative'} number") from None
            values[key] = str(number)
            continue
        elif key == "test_command":
            if not isinstance(value, list) or not value or not all(isinstance(item, str) and item for item in value):
                raise ValueError("test_command must be a nonempty argv array")
        elif key in {"tool_packages", "skills_dirs"}:
            if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value) or len(set(value)) != len(value):
                raise ValueError(f"{key} must be a unique string array")
            if key == "tool_packages" and any(name not in BUILTIN_PACKAGES for name in value):
                raise ValueError("unknown tool package in configuration")
        elif not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} must be a nonempty string")
        if key == "sandbox" and value not in SANDBOX_MODES:
            raise ValueError("sandbox mode must be one of " + ", ".join(SANDBOX_MODES))
        if key == "provider" and value not in ("openai-compatible", "deepseek", "anthropic"):
            raise ValueError("provider must be openai-compatible, deepseek or anthropic")
        if key == "effort" and value not in ("low", "medium", "high", "xhigh", "max"):
            raise ValueError("effort must be low, medium, high, xhigh or max")
        if key == "image_detail" and value not in ("auto", "low"):
            raise ValueError("image_detail must be auto or low")
        if key == "vision_max_images" and value > 20:
            raise ValueError("vision_max_images must be 1-20")
        if key == "request_bound_profile" and value != "deepseek-context-v1":
            raise ValueError("unknown request_bound_profile")
        if key == "context_layout" and value not in ("legacy", "layered"):
            raise ValueError("context_layout must be legacy or layered")
    for key in PATH_FIELDS & values.keys():
        values[key] = (path.parent / values[key]).resolve()
    if "skills_dirs" in values:
        values["skills_dir"] = [(path.parent / directory).resolve() for directory in values.pop("skills_dirs")]
    if "tool_packages" in values:
        values["tool_package"] = values.pop("tool_packages")
    return values

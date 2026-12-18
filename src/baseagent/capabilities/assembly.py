"""Compose built-in and application tool packages without granting permissions."""

from dataclasses import dataclass
from typing import Callable

from baseagent.kernel import ToolRegistry
from baseagent.tools.workspace import coding_tools


BUILTIN_PACKAGES = {
    "coding": ("get_instructions", "read_file", "search_files", "grep", "glob", "write_file", "edit_file", "apply_patch", "run_command", "update_plan", "get_task_state", "verify_command", "git_diff", "git_status"),
    "memory": ("remember", "forget_memory", "recall_memory", "read_history", "set_history_summary"),
    "shared-memory": ("publish_memory", "search_shared_memory", "withdraw_memory"),
}


@dataclass(frozen=True)
class ToolPackage:
    name: str
    version: str
    install: Callable[[ToolRegistry], None]


def assemble_capabilities(workspace, *, packages=None, extensions=(), skills=None):
    selected = tuple(BUILTIN_PACKAGES if packages is None else packages)
    if len(set(selected)) != len(selected) or any(name not in BUILTIN_PACKAGES for name in selected):
        raise ValueError("unknown or duplicate built-in tool package")
    names = [tool for name in selected for tool in BUILTIN_PACKAGES[name]]
    if getattr(workspace, "background_jobs", False):
        # Opt-in job tools are not a package, so default package lists and contracts stay unchanged.
        from baseagent.tools.jobs import JOB_TOOLS
        names.extend(JOB_TOOLS)
    if getattr(workspace, "vision", False):
        names.append("view_image")   # opt-in, like the job tools (docs/vision.md)
    registry = coding_tools(workspace).subset(names)
    contract = {**registry.capability_contract, "tool_packages": list(selected), "extensions": []}
    seen = set(selected)
    for package in extensions:
        if not package.name or not package.version or package.name in seen:
            raise ValueError("tool packages require unique names and nonempty versions")
        seen.add(package.name)
        package.install(registry)
        contract["extensions"].append({"name": package.name, "version": package.version})
    if skills is not None:
        skills.install(registry)
        contract["skills"] = skills.contract()
    registry.capability_contract = contract
    return registry


def _install_history_search(registry):
    from baseagent.tools.annotations import READ
    from baseagent.tools.memory import search_history
    registry.register(
        "search_history", "Search the original conversation of this session (also turns replaced by a summary and "
        "older tool results that were cleared or spilled) by case-insensitive words, all of which must occur, or by "
        "a regular expression; returns message indices and short snippets to read with read_history",
        {"type": "object", "properties": {
            "query": {"type": "string", "minLength": 1, "maxLength": 300}, "regex": {"type": "boolean"},
            "roles": {"type": "array", "items": {"enum": ["user", "assistant", "tool"]}, "minItems": 1, "uniqueItems": True},
            "limit": {"type": "integer", "minimum": 1, "maximum": 20}},
         "required": ["query"], "additionalProperties": False},
        search_history, retry_safe=True, contextual=True, annotations=READ)


# Opt-in with the layered context layout (docs/context.md): an extension package, so the default packages,
# their tool lists and capability contracts stay as they are.
HISTORY_SEARCH = ToolPackage("history_search", "1", _install_history_search)

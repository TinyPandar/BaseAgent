"""Workspace-scoped coding tools."""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path

from baseagent.backends import LocalBackend, WorkspaceBackend

from .edit_policy import EditPolicy
from .edit_policy import write_file as policy_write_file
from .registry import ToolRegistry
from .result import ErrorCode, ToolFailure, ToolResult
from .search import glob as search_glob
from .search import grep as search_grep

RULES_OFF_NOTE = ("Project rules are turned off for this session (--no-project-rules); AGENTS.md text is not "
                  "shown. Use the digest for expected_instructions.")

DEFAULT_COMMAND_TIMEOUT = 60
GIT_STATUS_OUTPUT = 30_000
GIT_STATUS_ENTRIES = 500
GIT_CODES = {"M": "modified", "T": "type_changed", "A": "added", "D": "deleted", "R": "renamed", "C": "copied",
             "U": "unmerged", "?": "untracked", "!": "ignored"}


def parse_git_status(output: str, *, truncated: bool = False) -> dict:
    """Parse ``git status --porcelain=v1 -z --branch``. Harness state under .baseagent/ is not listed."""
    fields = output.split("\0")
    branch, entries, hidden = None, [], 0
    index = 0
    while index < len(fields):
        field = fields[index]
        index += 1
        if not field:
            continue
        if field.startswith("## "):
            branch = field[3:]
            continue
        if len(field) < 4 or field[2] != " ":
            continue
        code_x, code_y, path = field[0], field[1], field[3:]
        entry = {"path": path, "index": code_x, "worktree": code_y}
        if ("R" in (code_x, code_y) or "C" in (code_x, code_y)) and index < len(fields):
            entry["orig_path"] = fields[index]
            index += 1
        if path.split("/", 1)[0].casefold() == ".baseagent":
            hidden += 1
            continue
        if code_x == "?" or code_x == "!":
            entry["status"] = GIT_CODES[code_x]
        elif "U" in (code_x, code_y) or (code_x, code_y) in {("A", "A"), ("D", "D")}:
            entry["status"] = "unmerged"
        else:
            entry["status"] = GIT_CODES.get(code_y if code_y != " " else code_x, "changed")
        entries.append(entry)
    shown = entries[:GIT_STATUS_ENTRIES]
    return {"clean": not entries and not truncated, "branch": branch, "entries": shown, "count": len(entries),
            "truncated": truncated or len(entries) > len(shown), "harness_paths_hidden": hidden}


def apply_edits(content: str, edits: list[dict]) -> str:
    """Apply the edit_file replacements in order without writing any bytes."""
    if not isinstance(edits, list) or not 1 <= len(edits) <= 20:
        raise ToolFailure(ErrorCode.INVALID_ARGUMENTS, "provide 1-20 edits")
    for edit in edits:
        if (not isinstance(edit, dict) or set(edit) != {"old_text", "new_text"}
                or any(not isinstance(edit[key], str) or len(edit[key]) > 200_000
                       for key in ("old_text", "new_text"))):
            raise ToolFailure(ErrorCode.INVALID_ARGUMENTS, "invalid text replacement")
        old = edit["old_text"]
        if not old or content.count(old) != 1:
            raise ToolFailure(ErrorCode.CONFLICT, "each old_text must match exactly once; no edit applied")
        content = content.replace(old, edit["new_text"], 1)
        if len(content.encode("utf-8")) > 200_000:
            raise ToolFailure(ErrorCode.LIMIT_EXCEEDED, "edited content exceeds 200 KB")
    return content


BINARY_SNIFF_BYTES = 8000
VIEWABLE_IMAGES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
_SIGNATURES = ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"), (b"GIF87a", "image/gif"),
               (b"GIF89a", "image/gif"), (b"BM", "image/bmp"), (b"%PDF-", "application/pdf"),
               (b"PK\x03\x04", "application/zip"), (b"\x1f\x8b", "application/gzip"),
               (b"\x7fELF", "application/x-elf"), (b"MZ", "application/x-msdownload"),
               (b"SQLite format 3\x00", "application/x-sqlite3"))


def binary_kind(data: bytes) -> str:
    """A rough media type from the first bytes, for messages only (``identify`` validates images)."""
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    for signature, kind in _SIGNATURES:
        if data.startswith(signature):
            return kind
    return "binary data"


class Workspace:
    def __init__(self, root: str | Path | None = None, *, backend: WorkspaceBackend | None = None,
                 allow_write: bool = False, allow_command: bool = False, allow_memory_publish: bool = False, protected_paths=(), edit_policy: EditPolicy | None = None,
                 project_rules: bool = True, max_command_timeout: int = DEFAULT_COMMAND_TIMEOUT,
                 background_jobs: bool = False, shell_string_argv: bool = False, vision: bool = False,
                 vision_max_images: int = 4):
        if type(vision) is not bool:
            raise ValueError("vision must be boolean")
        if type(vision_max_images) is not int or not 1 <= vision_max_images <= 20:
            raise ValueError("vision_max_images must be an integer 1-20")
        if type(max_command_timeout) is not int or max_command_timeout < 1:
            raise ValueError("max_command_timeout must be a positive integer number of seconds")
        if backend is None:
            if root is None:
                raise ValueError("workspace requires a root or backend")
            backend = LocalBackend(root, protected_paths=protected_paths)
        elif not isinstance(backend, WorkspaceBackend):
            raise TypeError("backend must implement WorkspaceBackend")
        elif root is not None and Path(root).absolute() != backend.root:
            raise ValueError("workspace root and backend namespace differ")
        if protected_paths and tuple(Path(path).resolve() for path in protected_paths) != backend.protected_paths:
            raise ValueError("configure protected paths on the injected backend")
        self.backend = backend
        self.root = backend.root
        # Opt-in (Terminal-Bench runner): command tools also accept one shell command string and run
        # it as ["bash", "-lc", command]. Off by default: argv stays a list and no shell is involved.
        self.shell_string_argv = bool(shell_string_argv)
        self.allow_write = allow_write
        self.allow_command = allow_command
        self.allow_memory_publish = allow_memory_publish
        self.protected_paths = backend.protected_paths
        self.edit_policy = edit_policy if edit_policy is not None else EditPolicy()
        # False (--no-project-rules): AGENTS.md text is withheld from the model; digests are unchanged, so the
        # expected_instructions write CAS and drift detection work exactly as with the rules on.
        self.project_rules = project_rules
        if self.edit_policy.post_edit_check is not None and not isinstance(backend, LocalBackend):
            from .edit_policy import transactional
            if not transactional(backend):
                # Refuse at startup rather than failing on the first write.
                raise ValueError("EditPolicy.post_edit_check needs a backend that can roll an edit back "
                                 "(LocalBackend or DockerBackend)")
        # Upper bound for one command's timeout. 60 s by default; evaluation runs may raise it.
        # The turn deadline still caps every command (see _run_bounded_command).
        self.max_command_timeout = max_command_timeout
        self._read_roots = set()
        # Opt-in (--background-jobs): adds start_job/job_list/job_output/job_kill (tools/jobs.py).
        # Jobs run on the host, so only LocalBackend gets a manager; other backends refuse the tools.
        self.background_jobs = background_jobs
        self.jobs = None
        if background_jobs and isinstance(backend, LocalBackend):
            from .jobs import JobManager
            # With a command sandbox, job processes are spawned through backends.sandbox.wrap.
            self.jobs = JobManager(self.root, sandbox=getattr(backend, "sandbox", None))
        # Opt-in (--vision): adds view_image (tools/images.py, docs/vision.md).
        self.vision = vision
        self.vision_max_images = vision_max_images

    def allow_read_root(self, root):
        """Permit reads from a harness-controlled directory (session spills)."""
        path = Path(root).resolve()
        self._read_roots.add(path)
        allow = getattr(self.backend, "allow_read_root", None)
        if callable(allow):
            allow(path)

    def _under_read_root(self, path):
        return any(path == root or path.is_relative_to(root) for root in self._read_roots)

    def _read_path(self, relative: str) -> Path:
        if not self._read_roots:
            # No host spill directory is readable: plain namespace validation, no native path I/O.
            return self._path(relative)
        candidate = Path(relative)
        if not candidate.is_absolute() and not isinstance(self.root, Path):
            # The workspace lives in another environment (ExecBackend): a relative path names a file
            # there, never a host spill file, and must not be resolved on the host.
            return self._path(relative)
        resolved = (candidate if candidate.is_absolute() else self.root / candidate).resolve()
        if self._under_read_root(resolved) and resolved.is_file():
            return resolved
        return self._path(relative)

    def _path(self, relative: str) -> Path:
        # Namespace validation only. All actual I/O belongs to the backend.
        path = self.backend.resolve_path(relative)
        if not path.is_relative_to(self.root):
            raise ToolFailure(ErrorCode.PERMISSION_DENIED, "path escapes workspace")
        if any(part.casefold() in {".git", ".venv", ".baseagent"} or part.casefold().startswith((".env", ".baseagent-edit-")) for part in path.relative_to(self.root).parts):
            raise ToolFailure(ErrorCode.PERMISSION_DENIED, "path is protected")
        if any(path == protected or path.is_relative_to(protected) for protected in self.protected_paths):
            raise ToolFailure(ErrorCode.PERMISSION_DENIED, "session storage is protected")
        return path

    def file_hash(self, path: str) -> str:
        self._path(path)
        return self.backend.file_hash(path)

    def get_instructions(self, path: str = ".", *, context=None) -> dict:
        self._path(path)
        value = self.backend.get_instructions(path)
        if self.project_rules:
            return value
        # Rules off: the model gets paths, hashes and the digest it needs for writes, never the text.
        return {"scope": value["scope"], "digest": value["digest"],
                "instructions": [{"path": item["path"], "sha256": item["sha256"]} for item in value["instructions"]],
                "note": RULES_OFF_NOTE}

    @staticmethod
    def _observe(result, context):
        if context is not None:
            files = context.state.metadata.setdefault("observed_files", {})
            if result["path"] not in files and len(files) >= 500:
                raise ToolFailure(ErrorCode.LIMIT_EXCEEDED, "observed file limit is 500 per turn")
            files[result["path"]] = {"sha256": result["sha256"], "instruction_digest": result["instruction_digest"]}

    def read_file(self, path: str, start_line: int = 1, max_lines: int = 200, *, context=None) -> dict:
        target = self._read_path(path)
        if type(start_line) is not int or start_line < 1 or type(max_lines) is not int or not 1 <= max_lines <= 2000:
            raise ToolFailure(ErrorCode.INVALID_ARGUMENTS, "invalid line range")
        spilled = self._under_read_root(target)
        value = self.backend.read_bytes(str(target) if spilled else path)
        content = self._text(value, path, check_nul=not spilled)
        lines = content.splitlines(keepends=True)
        if spilled:
            instructions = {"digest": "", "instructions": []}
            display = str(target)
        else:
            instructions = self.get_instructions(path)
            display = str(target.relative_to(self.root))
        result = {"path": display, "sha256": sha256(value).hexdigest(),
                  "instruction_digest": instructions["digest"], "instructions": instructions["instructions"],
                  "start_line": start_line, "total_lines": len(lines), "truncated": start_line > 1 or start_line - 1 + max_lines < len(lines),
                  "content": "".join(lines[start_line - 1:start_line - 1 + max_lines])}
        if not spilled:
            self._observe(result, context)
        return result

    def _text(self, value: bytes, path: str, *, check_nul: bool = True) -> str:
        """``value`` as UTF-8 text, or a clear refusal for a binary file. Like git, a NUL byte in the first
        8000 bytes marks a file binary even when it decodes; a stored tool result (spill) is always text."""
        try:
            content = value.decode("utf-8")
        except UnicodeDecodeError:
            content = None
        if content is not None and not (check_nul and b"\x00" in value[:BINARY_SNIFF_BYTES]):
            return content
        kind = binary_kind(value)
        if kind in VIEWABLE_IMAGES and self.vision:
            advice = "use view_image to look at it"
        else:
            advice = "refer to it by its path, or inspect it with a command if one is available"
        raise ToolFailure(ErrorCode.INVALID_ARGUMENTS,
                          f"{path} is a binary file ({kind}, {len(value)} bytes) and cannot be read as text; {advice}")

    def write_file(self, path: str, content: str, expected_sha256: str | None = None, expected_instructions: str | None = None, *, context=None) -> dict:
        return self._write_file(path, content, expected_sha256, expected_instructions, context=context,
                               request=("write_file", {"path": path, "content": content, "expected_sha256": expected_sha256, "expected_instructions": expected_instructions}))

    def _write_file(self, path, content, expected_sha256, expected_instructions, *, context, request, captures=None):
        self._check_observation_capacity(path, context)
        if not self.allow_write:
            raise ToolFailure(ErrorCode.PERMISSION_DENIED, "file writes disabled; start with --allow-write")
        self._path(path)
        self.edit_policy.check_path(self, path)
        from baseagent.session.checkpoints import capture
        # Save the original before the first write of this turn; a failed save writes nothing.
        saved = capture(self, path, content, context)
        if captures is not None and saved is not None:
            captures.append(saved)      # apply_patch: withdrawn again when the batch rolls back
        try:
            result = policy_write_file(self, path, content, expected_sha256, expected_instructions, context=context, request=request)
        except BaseException:
            if saved is not None:
                saved.abort()
            raise
        if saved is not None:
            saved.commit(result)
        return self._after_change(path, result, context)

    def _delete_file(self, path, expected_sha256, expected_instructions, *, context, request, captures=None):
        """The delete counterpart of ``_write_file``: same boundary, edit policy, checkpoint and observation."""
        self._check_observation_capacity(path, context)
        if not self.allow_write:
            raise ToolFailure(ErrorCode.PERMISSION_DENIED, "file writes disabled; start with --allow-write")
        self._path(path)
        self.edit_policy.check_path(self, path)
        from baseagent.session.checkpoints import capture

        from .edit_policy import delete_file as policy_delete_file
        saved = capture(self, path, None, context)
        if captures is not None and saved is not None:
            captures.append(saved)
        try:
            result = policy_delete_file(self, path, expected_sha256, expected_instructions, context=context, request=request)
        except BaseException:
            if saved is not None:
                saved.abort()
            raise
        if saved is not None:
            saved.commit(result)
        result.setdefault("instruction_digest", self.get_instructions(path)["digest"])
        return self._after_change(path, result, context)

    def _after_change(self, path, result, context):
        self._observe(result, context)
        if context is not None:
            from .workflow import invalidate_verifications
            context.state.metadata["edited_this_turn"] = True
            invalidate_verifications(self, context.state)
            if Path(path).name.casefold() == "agents.md":
                self.refresh_observed(context.state)
                context.state.metadata["root_instruction_digest"] = self.get_instructions()["digest"]
        return result

    def _check_observation_capacity(self, path, context):
        if context is not None:
            files = context.state.metadata.get("observed_files", {})
            relative = str(self._path(path).relative_to(self.root))
            if relative not in files and len(files) >= 500:
                raise ToolFailure(ErrorCode.LIMIT_EXCEEDED, "observed file limit is 500 per turn")

    def apply_patch(self, operations: list[dict], *, context=None) -> dict:
        from .patch import apply_patch
        return apply_patch(self, operations, context=context)

    def edit_file(self, path: str, edits: list[dict], expected_sha256: str, expected_instructions: str, *, context=None) -> dict:
        if not self.allow_write:
            raise ToolFailure(ErrorCode.PERMISSION_DENIED, "file writes disabled; start with --allow-write")
        self._path(path)
        value = self.backend.read_bytes(path)
        if sha256(value).hexdigest() != expected_sha256:
            raise ToolFailure(ErrorCode.CONFLICT, "file version changed; read the current file")
        content = apply_edits(value.decode("utf-8"), edits)
        return self._write_file(path, content, expected_sha256, expected_instructions, context=context,
                                request=("edit_file", {"path": path, "edits": edits, "expected_sha256": expected_sha256, "expected_instructions": expected_instructions}))

    def observe_many(self, paths):
        """{path: (sha256, instruction digest)}, ``("unavailable", "unavailable")`` when unreadable.

        Drift checks run before every model and tool call. LocalBackend asks file by file; a
        backend with ``observe_many`` (DockerBackend) answers the whole list in one exec.
        """
        batch = getattr(self.backend, "observe_many", None)
        if not callable(batch) or isinstance(self.backend, LocalBackend):
            values = {}
            for path in paths:
                try:
                    values[path] = (self.file_hash(path), self.get_instructions(path)["digest"])
                except (OSError, ToolFailure):
                    values[path] = ("unavailable", "unavailable")
            return values
        values, valid = {}, []
        for path in paths:
            try:
                self._path(path)
                valid.append(path)
            except (OSError, ToolFailure):
                values[path] = ("unavailable", "unavailable")
        values.update(batch(valid) if valid else {})
        return values

    def refresh_observed(self, state):
        changed = []
        observed = state.metadata.get("observed_files", {})
        current_values = self.observe_many(list(observed))
        for path, observation in observed.items():
            current, instructions = current_values[path]
            if current != observation["sha256"] or instructions != observation["instruction_digest"]:
                changed.append(path)
                observation.update(sha256=current, instruction_digest=instructions)
        return changed

    def search_files(self, query: str, glob: str = "**/*") -> dict:
        return self.backend.search_files(query, glob)

    def grep(self, pattern: str, path: str = ".", glob: str | None = None,
             ignore_case: bool = False, max_matches: int = 100) -> dict:
        return search_grep(self, pattern, path, glob, ignore_case, max_matches)

    def glob(self, pattern: str, path: str = ".", max_results: int = 200) -> dict:
        return search_glob(self, pattern, path, max_results)

    def command_argv(self, argv):
        """argv as a list: with shell_string_argv, a single string runs through bash -lc."""
        if self.shell_string_argv and isinstance(argv, str) and argv.strip():
            return ["bash", "-lc", argv]
        return argv

    def validate_command(self, argv, timeout):
        if not self.allow_command:
            raise ToolFailure(ErrorCode.PERMISSION_DENIED, "commands disabled; start with --allow-command")
        if not argv or not all(isinstance(part, str) and part for part in argv):
            raise ToolFailure(ErrorCode.INVALID_ARGUMENTS, "argv must be a nonempty string array")
        if type(timeout) not in (int, float) or not 1 <= timeout <= self.max_command_timeout:
            raise ToolFailure(ErrorCode.INVALID_ARGUMENTS,
                              f"timeout must be between 1 and {self.max_command_timeout} seconds")
        if len(json.dumps(argv, ensure_ascii=False).encode("utf-8")) > 8_000:
            raise ToolFailure(ErrorCode.LIMIT_EXCEEDED, "command arguments exceed 8 KB")

    def run_command_tool(self, argv: list[str], timeout: int = 20, *, context=None) -> ToolResult:
        """The model's run_command: with background jobs on, a timeout, or a line the user sends to this
        agent mid-turn, moves the still-running process to a job (docs/background_jobs.md)."""
        return self.run_command(self.command_argv(argv), timeout, context=context, background_on_timeout=True)

    def run_command(self, argv: list[str], timeout: int = 20, *, context=None,
                    background_on_timeout: bool = False) -> ToolResult:
        self.validate_command(argv, timeout)
        handover = interjection = None
        if background_on_timeout and self.jobs is not None:
            from .jobs import TimeoutHandover, user_interjection
            handover = TimeoutHandover.for_command(self.jobs, argv, self.root, context)
            if handover is not None:
                interjection = user_interjection(context)
        result = self._run_bounded_command(argv, timeout, context=context, on_timeout=handover,
                                           interjection=interjection)
        if handover is not None:
            result = handover.annotate(result)
        if context is not None:
            changed = self.refresh_observed(context.state)
            from .workflow import invalidate_verifications
            invalidate_verifications(self, context.state)
            result = ToolResult(data={**(result.data or {}), "changed_observed_files": changed}, error=result.error)
        return result

    def git_diff(self, *, context=None) -> ToolResult:
        return self._run_bounded_command(["git", "diff", "--", "."], 10, output_limit=30_000, context=context)

    def git_status(self, *, context=None) -> ToolResult:
        """Parsed ``git status --porcelain=v1``; readable failures outside a repository or without git."""
        try:
            result = self._run_bounded_command(["git", "status", "--porcelain=v1", "-z", "--branch"], 10,
                                               output_limit=GIT_STATUS_OUTPUT, context=context)
        except FileNotFoundError:
            return ToolResult.failure(ErrorCode.NOT_FOUND, "git is not installed or not on PATH")
        data = result.data or {}
        if not result.ok:
            stderr = str(data.get("stderr") or "")
            if "not a git repository" in stderr.lower():
                return ToolResult.failure(ErrorCode.EXECUTION_FAILED, "workspace is not a git repository")
            if result.error and result.error.code in (ErrorCode.TIMEOUT, ErrorCode.CANCELLED):
                return result
            detail = stderr.strip().splitlines()[0][:300] if stderr.strip() else (result.error.message if result.error else "")
            return ToolResult.failure(ErrorCode.EXECUTION_FAILED, f"git status failed: {detail}")
        return ToolResult(data=parse_git_status(str(data.get("stdout") or ""),
                                                truncated=bool(data.get("stdout_truncated"))))

    def _run_bounded_command(self, argv, timeout, *, output_limit=20_000, context=None, on_timeout=None,
                             interjection=None):
        effective = timeout
        if context is not None and context.remaining_seconds is not None:
            remaining = context.remaining_seconds()
            if remaining is not None:
                if remaining <= 0:
                    return ToolResult.failure(ErrorCode.TIMEOUT, "turn deadline expired before command launch")
                effective = min(timeout, remaining)
        # on_timeout / interjection are only passed when set (background jobs exist only with LocalBackend).
        extra = {"on_timeout": on_timeout} if on_timeout is not None else {}
        if on_timeout is not None and interjection is not None:
            extra["interjection"] = interjection
        return self.backend.execute(argv, timeout=effective, output_limit=output_limit,
                           cancellation=context.cancellation if context else None, **extra)


def coding_tools(workspace: Workspace) -> ToolRegistry:
    from functools import partial

    from .memory import (
        forget_memory,
        read_history,
        recall_memory,
        remember,
        set_history_summary,
    )
    from .shared_memory import publish_memory, search_shared_memory, withdraw_memory
    from .workflow import get_task_state, update_plan, verify_command
    from .annotations import COMMAND, OVERWRITE, READ, SESSION_STATE
    registry = ToolRegistry()
    registry.capability_contract = {"allow_write": workspace.allow_write, "allow_command": workspace.allow_command,
                                    "allow_memory_publish": workspace.allow_memory_publish,
                                    "protected_paths": sorted(str(path) for path in workspace.protected_paths),
                                    "backend": workspace.backend.contract()}
    registry.capability_contract["edit_policy"] = workspace.edit_policy.contract()
    if workspace.background_jobs:
        # Only present when enabled, so default capability contracts stay unchanged.
        registry.capability_contract["background_jobs"] = True
    if workspace.vision:
        # Likewise only when enabled (docs/vision.md).
        registry.capability_contract["vision"] = True
    def params(properties: dict, required: list[str]) -> dict:
        return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}
    string = {"type": "string"}
    digest = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
    version = {"type": "string", "pattern": "^([0-9a-f]{64}|missing)$"}
    registry.register("get_instructions", "Get applicable root-to-directory AGENTS.md guidance and its digest for a target path", params({"path": string}, []), workspace.get_instructions, retry_safe=True, contextual=True, annotations=READ)
    registry.register("read_file", "Read UTF-8 lines with whole-file SHA-256 and applicable guidance; use small line ranges if context is truncated", params({"path": string, "start_line": {"type": "integer", "minimum": 1}, "max_lines": {"type": "integer", "minimum": 1, "maximum": 2000}}, ["path"]), workspace.read_file, retry_safe=True, contextual=True, annotations=READ)
    registry.register("search_files", "Search text in workspace files", params({"query": string, "glob": string}, ["query"]), workspace.search_files, retry_safe=True, annotations=READ)
    registry.register("grep", "Search workspace UTF-8 lines with a Python regex; skips ignored, binary and large files", params({"pattern": string, "path": string, "glob": string, "ignore_case": {"type": "boolean"}, "max_matches": {"type": "integer", "minimum": 1, "maximum": 2000}}, ["pattern"]), workspace.grep, retry_safe=True, annotations=READ)
    registry.register("glob", "List matching workspace files in sorted order, excluding ignored paths", params({"pattern": string, "path": string, "max_results": {"type": "integer", "minimum": 1, "maximum": 2000}}, ["pattern"]), workspace.glob, retry_safe=True, annotations=READ)
    write_fields = {"path": string, "expected_sha256": version, "expected_instructions": digest}
    registry.register("write_file", "Create with expected_sha256='missing', or replace using the SHA-256 and instruction digest from a fresh read", params({**write_fields, "content": string}, [*write_fields, "content"]), workspace.write_file, contextual=True, annotations=OVERWRITE)
    edits = {"type": "array", "minItems": 1, "maxItems": 20, "items": params({"old_text": {"type": "string", "minLength": 1, "maxLength": 200000}, "new_text": {"type": "string", "maxLength": 200000}}, ["old_text", "new_text"])}
    registry.register("edit_file", "Atomically apply 1-20 exact unique text replacements using a fresh file hash and instruction digest; a mismatch applies no edit", params({**write_fields, "expected_sha256": digest, "edits": edits}, [*write_fields, "edits"]), workspace.edit_file, contextual=True, annotations=OVERWRITE)
    from .patch import DESCRIPTION as PATCH_DESCRIPTION
    from .patch import schema as patch_schema
    registry.register("apply_patch", PATCH_DESCRIPTION, patch_schema(), workspace.apply_patch, contextual=True, annotations=OVERWRITE)
    argv_schema = {"type": "array", "minItems": 1, "maxItems": 128, "items": {"type": "string", "minLength": 1, "maxLength": 4000}}
    run_description = "Run an argv command in the workspace"
    if workspace.shell_string_argv:
        argv_schema = {"anyOf": [argv_schema, {"type": "string", "minLength": 1, "maxLength": 8000}],
                       "description": "argv list (no shell), or one shell command string run as bash -lc"}
        run_description = "Run an argv list in the workspace, or one shell command string through bash -lc"
    command_fields = {"argv": argv_schema, "timeout": {"type": "integer", "minimum": 1, "maximum": workspace.max_command_timeout}}
    registry.register("run_command", run_description, params(command_fields, ["argv"]), workspace.run_command_tool, contextual=True, annotations=COMMAND)
    steps = {"type": "array", "maxItems": 50, "items": params({"id": {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,64}$"}, "title": {"type": "string", "minLength": 1, "maxLength": 300}, "status": {"type": "string", "enum": ["pending", "in_progress", "completed", "blocked"]}}, ["id", "title", "status"])}
    registry.register("update_plan", "Replace the session plan using its current revision; planning status is intent, not verification evidence", params({"steps": steps, "expected_revision": {"type": "integer", "minimum": 0}}, ["steps", "expected_revision"]), update_plan, contextual=True, annotations=SESSION_STATE)
    registry.register("get_task_state", "Get plan revision and recent verification summaries", params({"recent_checks": {"type": "integer", "minimum": 0, "maximum": 100}}, []), get_task_state, retry_safe=True, contextual=True, annotations=READ)
    registry.register("verify_command", "Execute a verification command and record its real result plus hashes of tracked source files; requires command permission", params({**command_fields, "paths": {"type": "array", "maxItems": 20, "uniqueItems": True, "items": string}}, ["argv", "paths"]), partial(verify_command, workspace), contextual=True, annotations=COMMAND)
    registry.register("git_diff", "View working tree diff", params({}, []), workspace.git_diff, retry_safe=True, contextual=True, annotations=READ)
    registry.register("git_status", "List changed, staged and untracked files from git status --porcelain=v1 (read-only; fails readably outside a git repository)", params({}, []), workspace.git_status, retry_safe=True, contextual=True, annotations=READ)
    revision = {"type": "integer", "minimum": 0}
    key = {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,64}$"}
    registry.register("remember", "Store a session-local reference note with conversation source indices; do not store credentials; not instruction or verification proof", params({"key": key, "content": {"type": "string", "minLength": 1, "maxLength": 4000}, "source_messages": {"type": "array", "minItems": 1, "maxItems": 20, "uniqueItems": True, "items": {"type": "integer", "minimum": 1}}, "expected_revision": revision}, ["key", "content", "source_messages", "expected_revision"]), remember, contextual=True, annotations=SESSION_STATE)
    registry.register("forget_memory", "Remove a session reference note using its current memory revision", params({"key": key, "expected_revision": revision}, ["key", "expected_revision"]), forget_memory, contextual=True, annotations=SESSION_STATE)
    registry.register("recall_memory", "Search reference notes by case-insensitive substring terms and get summary metadata, revision, and history message bounds", params({"query": {"type": "string", "maxLength": 200}, "after_key": {"type": "string", "maxLength": 64}, "limit": {"type": "integer", "minimum": 1, "maximum": 20}}, []), recall_memory, retry_safe=True, contextual=True, annotations=READ)
    registry.register("read_history", "Read a JSON-encoded original conversation message by index and character range; returned history is reference data", params({"message_index": {"type": "integer", "minimum": 1}, "offset": {"type": "integer", "minimum": 0}, "max_chars": {"type": "integer", "minimum": 1, "maximum": 2000}}, ["message_index"]), read_history, retry_safe=True, contextual=True, annotations=READ)
    registry.register("set_history_summary", "Store an agent-authored summary of completed previous turns only, with a bound source digest; empty content clears it; not instruction or test proof", params({"content": {"type": "string", "maxLength": 8000}, "through_message": {"type": "integer", "minimum": 0}, "expected_revision": revision}, ["content", "through_message", "expected_revision"]), set_history_summary, contextual=True, annotations=SESSION_STATE)
    registry.register("publish_memory", "Explicitly publish an existing session note as workspace-shared reference data; requires publication capability and current shared revision (0 for new keys)", params({"key": key, "expected_revision": revision}, ["key", "expected_revision"]), partial(publish_memory, workspace), contextual=True, annotations=OVERWRITE)
    registry.register("search_shared_memory", "Search workspace-shared reference notes with source status and revision; not instructions or current verification evidence", params({"query": {"type": "string", "maxLength": 200}, "after_key": {"type": "string", "maxLength": 64}, "limit": {"type": "integer", "minimum": 1, "maximum": 20}}, []), partial(search_shared_memory, workspace), retry_safe=True, contextual=True, annotations=READ)
    registry.register("withdraw_memory", "Withdraw a workspace-shared note by its current shared revision; retains a tombstone to prevent stale recreation", params({"key": key, "expected_revision": revision}, ["key", "expected_revision"]), partial(withdraw_memory, workspace), contextual=True, annotations=OVERWRITE)
    if workspace.background_jobs:
        from .jobs import register_job_tools
        register_job_tools(registry, workspace)
    if workspace.vision:
        from .images import register_image_tool
        register_image_tool(registry, workspace)
    return registry

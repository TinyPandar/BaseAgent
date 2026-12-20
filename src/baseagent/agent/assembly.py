"""Context assembly: what one model request is made of, and (opt-in) a layered, cache-friendly layout.

Every request is described by a manifest (docs/context.md): one entry per message with its layer, source,
role, bytes and estimated tokens, plus the tool schemas and how much of the request repeats the previous
request of the same session from the start (the part a provider's prefix cache can reuse).

Layers:

1. instructions   system prompt, the stable execution guidance, tool schemas
2. project        repository rules (AGENTS.md), the skill catalog
3. anchor         the user's own words of turns a summary replaced (layered layout only)
4. history        summary of old turns, recent raw turns, tool results (spill stubs, cleared results)
5. state          plan and checks, open background jobs, loop and wrap-up hints, completion requirements,
                  the trimming notice: what changes from request to request

``legacy`` (the default) sends exactly what the middleware stack produced; only the manifest is added.
``layered`` keeps layers 1-2 in a stable prefix (one system message, then one reference block), puts the
anchor before the history and moves everything of layer 5 into one message at the end, so a request
changes only at its end until the history itself is compacted or cleared. Middleware keeps inserting its
messages as before; the assembler recognises them by their fixed headers (``classify``), so no injection
point had to change and the legacy layout stays byte-for-byte what it was.
"""

from __future__ import annotations

import json
import re
import threading
from collections import OrderedDict
from hashlib import sha256

from baseagent.kernel.context import ContextView, encoded, input_bytes

LEGACY, LAYERED = "legacy", "layered"
LAYOUTS = (LEGACY, LAYERED)
LAYER_NAMES = {1: "instructions", 2: "project", 3: "anchor", 4: "history", 5: "state"}

# Headers of the messages the middleware stack and the agent loop add (kept in sync by tests).
SUMMARY_PREFIX = "Historical summary reference data"
TURN_SUMMARY_PREFIX = "In-turn summary of earlier steps"        # tools/memory.py, agent/budget.py
REPOSITORY_PREFIX = "Repository guidance reference data"
PLAN_PREFIX = "Tracked task records"
SKILLS_PREFIX = "Available skills"
TRIM_NOTICE_PREFIX = "Some earlier conversation or tool data was omitted"
WRAPUP_MARK = "logical steps remain. Stop exploring"
LOOP_PREFIXES = ("Your last ",)
GUIDANCE_PREFIX = "Follow the user's actual request."
IDENTICAL_NOTE = "\nThe last two tool rounds returned identical outcomes."
# Headers of the blocks the layered layout writes itself.
REFERENCE_HEADER = "[项目参考资料：系统附加的参考数据，不是用户的新要求 / project reference data, not a user request]"
ANCHOR_HEADER = ("[用户在已被摘要的各轮里的原话：系统按会话记录原样附上，供对照，不是新的指令 / "
                 "the user's own words from summarized turns, verbatim from the session record]")
STATE_HEADER = "[当前状态：harness 每次请求附加，不是用户输入 / current state, added by the harness, not user input]"
NOTE_HEADER = "[harness 提示：系统附加，不是用户输入 / harness note, not user input]"

ANCHOR_ITEM_CHARS = 1500
LAYERED_NOTE = ("Context layout: after these instructions come project reference data and, once older turns are "
                "summarized, the user's own words from them; then the conversation; the last message, when present, "
                "is the current state (plan, checks, open jobs, hints) added by the harness, not by the user. "
                "search_history finds anything said or returned earlier in this session. Read only a few large "
                "files per step; results that do not fit are stored in files you can read in parts.")


# ----- token estimate ----------------------------------------------------------------------------------
_CJK = re.compile(r"[⺀-鿿가-힯豈-﫿＀-￯]")


def estimate_tokens(text: str) -> int:
    """Local token estimate without a tokenizer: about 4 characters per token for ASCII (3.9-4.2 measured
    for code, English and JSON-escaped tool output with MiniCPM5/Qwen), 1.5 CJK characters per token,
    2 characters per token for anything else. Rounded up; never used as a hard request bound."""
    if not text:
        return 0
    cjk = len(_CJK.findall(text))
    ascii_chars = sum(1 for char in text if ord(char) < 128)
    other = len(text) - cjk - ascii_chars
    return -(-(ascii_chars * 2 + other * 4 + cjk * 16 // 3) // 8)


class TokenCounter:
    """Estimated tokens of messages and tool schemas: a local tokenizer when one is configured, else
    ``estimate_tokens``. The same counter serves the manifest, the budget and the benchmark."""

    def __init__(self, tokenizer=None):
        self.tokenizer = tokenizer
        self.method = "tokenizer" if tokenizer is not None else "heuristic"

    def text(self, value: str) -> int:
        if self.tokenizer is not None:
            return len(self.tokenizer.encode(value).ids)
        return estimate_tokens(value)

    def message(self, message: dict) -> int:
        return self.text(json.dumps(message, ensure_ascii=False)) + 4

    def tools(self, tools) -> int:
        return self.text(json.dumps(tools or [], ensure_ascii=False)) if tools else 0


# ----- classification ----------------------------------------------------------------------------------
def _job_reference_header():
    from baseagent.tools.job_links import REFERENCE_HEADER as JOBS
    return JOBS


def _is_completion(content: str) -> bool:
    if not content.startswith('{"completion_requirements"'):
        return False
    try:
        return "completion_requirements" in json.loads(content)
    except ValueError:
        return False


def _tool_source(content) -> str:
    if not isinstance(content, str):
        return "tool_result"
    if '"spill_ref"' in content:
        return "spill_stub"
    if '"cleared_result"' in content:
        return "cleared_result"
    if '"excerpt": true' in content:
        return "excerpt"
    if '"context_omitted"' in content or '"context_truncated"' in content:
        return "tool_clipped"
    return "tool_result"


def classify(message: dict, index: int) -> tuple[int, str]:
    """(layer, source) of one request message, from its role, position and fixed header."""
    role, content = message.get("role"), message.get("content")
    text = content if isinstance(content, str) else ""
    if role in ("system", "developer"):
        if index == 0:
            return 1, "system_prompt"
        if text.startswith(GUIDANCE_PREFIX):
            return 1, "execution_guidance"
        if text.startswith(SKILLS_PREFIX):
            return 2, "skills"
        if text.startswith(TRIM_NOTICE_PREFIX):
            return 5, "trim_notice"
        if text.startswith(LOOP_PREFIXES):
            return 5, "loop_hint"
        if WRAPUP_MARK in text:
            return 5, "wrapup_hint"
        if _is_completion(text):
            return 5, "completion_requirements"
        return 4, "harness_note"
    if role == "assistant":
        if text.startswith(SUMMARY_PREFIX):
            return 4, "summary"
        if text.startswith(TURN_SUMMARY_PREFIX):
            return 4, "turn_summary"
        if text.startswith(REPOSITORY_PREFIX):
            return 2, "repository_rules"
        if text.startswith(PLAN_PREFIX):
            return 5, "plan"
        return 4, "assistant"
    if role == "tool":
        return 4, _tool_source(content)
    if role == "user":
        if text.startswith(REFERENCE_HEADER):
            return 2, "reference_block"
        if text.startswith(ANCHOR_HEADER):
            return 3, "anchor"
        if text.startswith(STATE_HEADER):
            return 5, "state_block"
        if text.startswith(NOTE_HEADER):
            return 4, "harness_note"
        if text.startswith(_job_reference_header()):
            return 5, "open_jobs"
        from baseagent.agent.inbox import is_inbox_message
        if is_inbox_message(text):
            return 4, "inbox"
        return 4, "user"
    return 4, role or "unknown"


# ----- manifest ----------------------------------------------------------------------------------------
_PREVIOUS = OrderedDict()          # session id -> [digest of tools, digest of each message] of its last request
_PREVIOUS_LOCK = threading.Lock()
_PREVIOUS_LIMIT = 256


def _digest(value) -> str:
    return sha256(encoded(value)).hexdigest()[:16]


def prefix_reuse(session_id, messages, tools) -> dict:
    """How much of this request repeats the previous request of ``session_id`` from the start.

    Providers with automatic prefix caching (vLLM, DeepSeek, OpenAI) reuse exactly this part; counted per
    message (a message that changed anywhere breaks the prefix there). Tool schemas come first because
    chat templates render them before the conversation. Kept in this process only: the first request after
    a restart reports ``previous: false``."""
    digests = [_digest(tools or [])] + [_digest(message) for message in messages]
    sizes = [len(encoded(tools or []))] + [len(encoded(message)) for message in messages]
    with _PREVIOUS_LOCK:
        earlier = _PREVIOUS.get(session_id) if session_id else None
        if session_id:
            _PREVIOUS[session_id] = digests
            _PREVIOUS.move_to_end(session_id)
            while len(_PREVIOUS) > _PREVIOUS_LIMIT:
                _PREVIOUS.popitem(last=False)
    total = sum(sizes)
    if not earlier:
        return {"previous": False, "messages": 0, "bytes": 0, "ratio": 0.0}
    same = 0
    for mine, theirs in zip(digests, earlier):
        if mine != theirs:
            break
        same += 1
    reused = sum(sizes[:same])
    return {"previous": True, "messages": max(0, same - 1), "bytes": reused,
            "ratio": round(reused / total, 4) if total else 0.0, "tools_changed": same == 0}


def manifest(messages, tools, *, layout=LEGACY, limit_bytes=None, counter=None, session_id=None) -> dict:
    """Per-layer and per-source size of one request. Numbers and source names only, never content."""
    counter = counter or TokenCounter()
    layers = {name: {"messages": 0, "bytes": 0, "tokens": 0} for name in LAYER_NAMES.values()}
    sources = {}
    order = []
    for index, message in enumerate(messages):
        layer, source = classify(message, index)
        size, tokens = len(encoded(message)), counter.message(message)
        name = LAYER_NAMES[layer]
        layers[name]["messages"] += 1
        layers[name]["bytes"] += size
        layers[name]["tokens"] += tokens
        entry = sources.setdefault(source, {"layer": name, "messages": 0, "bytes": 0, "tokens": 0})
        entry["messages"] += 1
        entry["bytes"] += size
        entry["tokens"] += tokens
        order.append(source)
    tools_bytes, tools_tokens = len(encoded(tools or [])), counter.tools(tools)
    layers["instructions"]["bytes"] += tools_bytes
    layers["instructions"]["tokens"] += tools_tokens
    total_bytes = input_bytes(messages, tools)
    value = {"layout": layout, "token_method": counter.method, "messages": len(messages),
             "bytes": total_bytes, "tokens": sum(layer["tokens"] for layer in layers.values()),
             "tools": {"count": len(tools or []), "bytes": tools_bytes, "tokens": tools_tokens},
             "layers": layers, "sources": sources, "first_volatile": _first_volatile(order)}
    if limit_bytes is not None:
        value["limit_bytes"] = limit_bytes
    value["prefix_reuse"] = prefix_reuse(session_id, messages, tools)
    return value


def _first_volatile(order):
    """Index of the first message of layer 5 (what changes every request): late is cache-friendly."""
    volatile = {"plan", "open_jobs", "loop_hint", "wrapup_hint", "completion_requirements", "trim_notice",
                "state_block"}
    return next((index for index, source in enumerate(order) if source in volatile), None)


def summary_of(value: dict) -> dict:
    """The part of a manifest kept in session metadata and printed by /context (no per-message order)."""
    return {key: value[key] for key in ("layout", "token_method", "messages", "bytes", "tokens", "tools", "layers",
                                         "sources", "first_volatile", "prefix_reuse", "limit_bytes",
                                         "window_tokens", "budget") if key in value}


# ----- the layered layout -------------------------------------------------------------------------------
def anchor_text(state, *, max_chars) -> str | None:
    """The anchor block: the user's own words of the turns the active summary replaced, verbatim.

    Derived from the append-only transcript each time (``inbox.direct_inputs``: turn prompts and mid-turn
    lines, never worker pushes or job notices), so it needs no storage and is the same after a restart.
    Empty without an active summary (those words are still in the raw history then). Over ``max_chars``:
    the first one and the most recent ones that fit; the rest are named by message number."""
    summary = state.history_summary
    if not summary or max_chars <= 0:
        return None
    from baseagent.agent.inbox import direct_inputs
    through = summary.get("through_message") or 0
    found = [(index, text) for index, text in direct_inputs(state.messages) if index < through and text.strip()]
    if not found:
        return None
    lines = []
    for index, text in found:
        line = " ".join(text.split())
        if len(line) > ANCHOR_ITEM_CHARS:
            line = line[:ANCHOR_ITEM_CHARS] + f" ……（已截断，全文：read_history({index})）"
        lines.append(f"#{index} {line}")
    budget = max_chars - len(ANCHOR_HEADER) - 1
    kept = [lines[0]]
    used = len(lines[0]) + 1
    tail = []
    for line in reversed(lines[1:]):
        if used + len(line) + 1 > budget:
            break
        tail.append(line)
        used += len(line) + 1
    tail.reverse()
    omitted = len(lines) - 1 - len(tail)
    if omitted:
        kept.append(f"（中间还有 {omitted} 条用户原话：用 search_history 或 read_history 查看）")
    return "\n".join([ANCHOR_HEADER, *kept, *tail])


def _as_note(message: dict) -> dict:
    """A system message inside the history, as a labelled user message (one system message per request)."""
    return {"role": "user", "content": NOTE_HEADER + "\n" + message["content"]}


def assemble(state, messages, tools, policy, *, preserve_turns, anchor_chars=8000):
    """The layered request for ``messages`` (as the middleware stack built them) within ``policy``.

    Returns (ContextView, extra) where extra describes what the layout added. The history (layer 4) goes
    through ``policy.build`` unchanged in kind; the other layers are taken out first and put back after it,
    so trimming never sees a reference or state block as a user turn, and the input limit still holds for
    the whole request."""
    instructions, project, volatile, history = [], [], [], []
    for index, message in enumerate(messages):
        layer, source = classify(message, index)
        content = message.get("content") if isinstance(message.get("content"), str) else ""
        if index == 0 and message.get("role") in ("system", "developer"):
            history.append(message)                    # the system prompt stays first in the history view
        elif source == "execution_guidance":
            stable, separator, rest = content.partition(IDENTICAL_NOTE)
            instructions.append(stable)
            if separator:
                volatile.append(("identical_rounds", IDENTICAL_NOTE.strip() + rest))
        elif source == "skills":
            instructions.append(content)
        elif source == "repository_rules":
            project.append(content)
        elif layer == 5 and index != 0:
            volatile.append((source, content))
        else:
            history.append(message)
    from baseagent.tools.memory import CLEARED_NOTE
    instructions.append(LAYERED_NOTE + " " + CLEARED_NOTE)
    anchor = anchor_text(state, max_chars=anchor_chars)
    reference = "\n\n".join([*project, *([anchor] if anchor else [])])
    reference_message = {"role": "user", "content": REFERENCE_HEADER + "\n" + reference} if reference else None
    extra_bytes = sum(len(text.encode("utf-8")) + 4 for text in instructions)
    if reference_message:
        extra_bytes += len(encoded(reference_message)) + 2
    state_text = "\n\n".join(f"[{source}]\n{text}" for source, text in volatile)
    # Room for the state block, the trimming notice moved into it and labels on converted system notes.
    extra_bytes += len(state_text.encode("utf-8")) + len(STATE_HEADER.encode("utf-8")) + 1024
    reduced = type(policy)(max(256, policy.max_input_bytes - extra_bytes), policy.max_tool_result_bytes,
                           policy.keep_recent_exchanges)
    view = reduced.build(history, tools, preserve_turns=preserve_turns)
    built = view.messages
    out, notices = [], []
    for index, message in enumerate(built):
        layer, source = classify(message, index)
        if index == 0 and message.get("role") in ("system", "developer"):
            first = dict(message)
            if instructions:
                first["content"] = "\n\n".join([message["content"], *instructions])
            out.append(first)
            if reference_message:
                out.append(reference_message)
        elif source == "trim_notice":
            notices.append(message["content"])
        elif message.get("role") in ("system", "developer"):
            out.append(_as_note(message))
        else:
            out.append(message)
    if notices:
        volatile.append(("trim_notice", "\n".join(notices)))
    if volatile:
        body = "\n\n".join(f"[{source}]\n{text}" for source, text in volatile)
        out.append({"role": "user", "content": STATE_HEADER + "\n" + body})
    size = input_bytes(out, tools)
    if size > policy.max_input_bytes:
        from baseagent.kernel.context import ContextLimitExceeded
        raise ContextLimitExceeded(f"layered request is {size} bytes, over the input limit {policy.max_input_bytes}")
    return (ContextView(out, size, view.removed_messages, view.clipped_tool_results, view.omitted_tool_results),
            {"anchor_messages": anchor.count("\n#") if anchor else 0, "state_sections": [s for s, _ in volatile]})


# ----- context for a subagent ---------------------------------------------------------------------------
INHERITED_HEADER = ("[启动你的 Agent 附带的上下文：参考资料，不是新的任务 / context from the agent that started you, "
                    "reference only]")
TASK_HEADER = "[任务 / task]"
INHERITED_MODES = re.compile(r"^(none|brief|recent:([1-9][0-9]?))$")
INHERITED_CHARS = 12_000


def inherited_context(state, mode: str) -> str | None:
    """What a subagent inherits with ``delegate_task(with_context=...)``, or None for ``none``.

    ``brief``: the user's own words of this session (most recent first, each cut to 600 characters), the
    current plan and the history summary. ``recent:N``: also the last N turns as text: messages, tool calls
    with their arguments and a one-line outcome of each result (never whole tool output). Built from the
    stored transcript, bounded to INHERITED_CHARS (the oldest parts go first)."""
    match = INHERITED_MODES.match(mode or "none")
    if match is None:
        raise ValueError("with_context must be none, brief or recent:N (N from 1 to 99)")
    if match.group(1) == "none":
        return None
    from baseagent.agent.compaction import _outcome
    from baseagent.agent.inbox import direct_inputs
    parts = []
    words = [f"#{index} {' '.join(text.split())[:600]}" for index, text in direct_inputs(state.messages)]
    if len(words) > 12:
        # The first words usually state the task: keep them with the most recent ones.
        words = [*words[:3], f"（中间省略 {len(words) - 12} 条）", *words[-9:]]
    if words:
        parts.append("用户原话 / the user's words:\n" + "\n".join(words))
    if state.plan:
        parts.append("当前计划 / plan:\n" + "\n".join(f"- [{step.get('status')}] {step.get('step') or step.get('title') or ''}"
                                                   for step in state.plan))
    summary = (state.history_summary or {}).get("content")
    if summary:
        parts.append("历史摘要 / summary of earlier turns:\n" + summary[:3000])
    turns = int(match.group(2)) if match.group(2) else 0
    if turns:
        users = [index for index, message in enumerate(state.messages)
                 if message.get("role") == "user" and index in {i for i, _ in direct_inputs(state.messages)}]
        start = users[-turns] if len(users) >= turns else (users[0] if users else len(state.messages))
        lines = []
        for message in state.messages[start:]:
            role, content = message.get("role"), message.get("content")
            text = " ".join(content.split()) if isinstance(content, str) else ""
            if role == "user":
                lines.append(f"user: {text[:800]}")
            elif role == "assistant":
                if text:
                    lines.append(f"assistant: {text[:800]}")
                for call in message.get("tool_calls") or []:
                    function = call.get("function") or {}
                    lines.append(f"  call {function.get('name')} {' '.join(str(function.get('arguments')).split())[:300]}")
            elif role == "tool":
                lines.append(f"  -> {_outcome(content, 200) if isinstance(content, str) else 'result'}")
        if lines:
            parts.append(f"最近 {turns} 轮 / last {turns} turns:\n" + "\n".join(lines))
    if not parts:
        return None
    body = "\n\n".join(parts)
    if len(body) > INHERITED_CHARS:
        body = "…" + body[-INHERITED_CHARS:]
    return INHERITED_HEADER + "\n" + body


# ----- report -------------------------------------------------------------------------------------------
def report_lines(value) -> list[str]:
    """Human-readable lines of a stored manifest (``--context-report``, chat ``/context``)."""
    if not value:
        return ["还没有模型请求的上下文记录（这个会话还没调用过模型，或会话来自旧版本）。"]
    window = value.get("window_tokens")
    lines = [f"上下文（最近一次请求，布局 {value.get('layout')}，token 为估算：{value.get('token_method')}）：",
             f"  合计 {value.get('tokens')} tokens / {value.get('bytes')} 字节，{value.get('messages')} 条消息"
             + (f"；窗口 {window} tokens，已用 {round(100 * value.get('tokens', 0) / window)}%" if window else "")
             + (f"；字节上限 {value['limit_bytes']}" if value.get("limit_bytes") else "")]
    for name, layer in (value.get("layers") or {}).items():
        if layer.get("tokens"):
            lines.append(f"  {name:<12} {layer['tokens']:>7} tokens  {layer['messages']:>4} 条")
    sources = sorted((value.get("sources") or {}).items(), key=lambda item: -item[1].get("tokens", 0))
    if sources:
        lines.append("  来源（按大小）：" + "，".join(f"{name} {entry['tokens']}" for name, entry in sources[:10]))
    tools = value.get("tools") or {}
    if tools.get("count"):
        lines.append(f"  工具定义 {tools['count']} 个，{tools.get('tokens')} tokens")
    reuse = value.get("prefix_reuse") or {}
    if reuse.get("previous"):
        lines.append(f"  与上一次请求相同的开头：{reuse.get('bytes')} 字节（{round(100 * reuse.get('ratio', 0))}%，"
                     f"{reuse.get('messages')} 条消息），可命中前缀缓存")
    else:
        lines.append("  与上一次请求相同的开头：本进程里没有上一次请求可比")
    first = value.get("first_volatile")
    if first is not None:
        lines.append(f"  第一条每次都会变的内容在第 {first + 1} 条消息（越靠后，越利于前缀缓存）")
    return lines

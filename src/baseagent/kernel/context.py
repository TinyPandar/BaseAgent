"""Bound the model's input without rewriting the durable conversation.

Budgets are serialized UTF-8 bytes, not a claim about a provider's tokenization.
When the input is over budget, the projection gives up detail in this order:

1. every oversized tool result is clipped to a marked excerpt;
2. older tool outputs are replaced by an explicit ``context_omitted`` marker,
   oldest first. The assistant's call stays, so the model still knows what it
   ran; the latest ``keep_recent_exchanges`` exchanges of the active turn keep
   their output;
3. whole completed turns are removed, oldest first, unless ``preserve_turns``
   (compaction owns completed turns, so they are not dropped silently);
4. whole exchanges of the active turn older than the recent ones are removed,
   oldest first. Compaction never summarizes the active turn, so this applies
   whether or not compaction is enabled;
5. the remaining excerpts are shortened, oldest first;
6. as a last resort the recent exchanges are removed too, always keeping the
   prompt and the most recent exchange, and excerpts shrink again.

Only if the prompt, tools and latest exchange still do not fit does the build fail.
"""

import json
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from .messages import check_tool_pairing


class ContextLimitExceeded(ValueError):
    pass


OMITTED_NOTE = ("Output of this older call was omitted to fit the input limit; the call itself ran. "
                "Run it again if you need the output.")


def encoded(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def input_bytes(messages: list[dict], tools: list[dict]) -> int:
    return len(encoded({"messages": messages, "tools": tools}))


def _exchanges(messages: list[dict]) -> list[list[dict]]:
    """Validate each assistant/tool exchange and keep it indivisible.

    Pairing rules are those of ``check_tool_pairing`` (ToolPairingError is a
    ValueError); once valid, every tool reply directly follows its batch.
    """
    check_tool_pairing(messages, allow_pending=False)
    groups = []
    for message in messages:
        if message["role"] == "tool":
            groups[-1].append(message)
        else:
            groups.append([message])
    return groups


def _result(message: dict) -> dict:
    from .result import ToolResult
    value = json.loads(message["content"])
    ToolResult.from_dict(value)
    return value


@dataclass(frozen=True)
class ContextView:
    messages: list[dict]
    input_bytes: int
    removed_messages: int
    clipped_tool_results: int
    omitted_tool_results: int = 0


@dataclass(frozen=True)
class ContextPolicy:
    max_input_bytes: int = 96_000
    max_tool_result_bytes: int = 4_000
    keep_recent_exchanges: int = 3

    def __post_init__(self):
        if type(self.max_input_bytes) is not int or self.max_input_bytes < 256:
            raise ValueError("context byte limit must be an integer >= 256")
        if type(self.max_tool_result_bytes) is not int or self.max_tool_result_bytes < 256:
            raise ValueError("tool context byte limit must be an integer >= 256")
        if type(self.keep_recent_exchanges) is not int or self.keep_recent_exchanges < 1:
            raise ValueError("recent exchange count must be a positive integer")

    def build(self, messages: list[dict], tools: list[dict], *, preserve_turns: bool = False) -> ContextView:
        projected = deepcopy(messages)
        groups = _exchanges(projected)
        original_count = len(projected)
        limit = self.max_input_bytes
        clipped_messages = set()
        omitted_messages = set()

        # Keep the stable error envelope. Only data is replaced by an explicitly
        # marked excerpt; the full original result stays in the checkpoint.
        for message in projected:
            if message["role"] != "tool":
                continue
            content = message["content"]
            if len(content.encode("utf-8")) <= self.max_tool_result_bytes:
                continue
            value = _result(message)
            data = encoded(value["data"])
            value["data"] = {"context_truncated": True, "original_data_bytes": len(data), "preview": ""}
            overhead = len(encoded(value))
            # JSON escaping of preview may expand bytes. Reduce until the actual
            # envelope fits, rather than assuming character count equals bytes.
            available = max(0, self.max_tool_result_bytes - overhead - 16)
            value["data"]["preview"] = data[:available].decode("utf-8", errors="ignore")
            while len(encoded(value)) > self.max_tool_result_bytes and value["data"]["preview"]:
                preview = value["data"]["preview"]
                value["data"]["preview"] = preview[:len(preview) // 2]
            if len(encoded(value)) > self.max_tool_result_bytes:
                # Keep error metadata even if it exceeds the excerpt target.
                # The global budget is enforced after removable history is gone.
                value["data"]["preview"] = ""
            message["content"] = encoded(value).decode("utf-8")
            clipped_messages.add(id(message))

        user_indices = [index for index, group in enumerate(groups) if group[0]["role"] == "user"]
        if not user_indices:
            raise ValueError("model context requires a user message")
        latest_user = user_indices[-1]
        prefix = groups[:user_indices[0]]
        previous = groups[user_indices[0]:latest_user]
        active = groups[latest_user:]
        # A notification is trusted instruction text, never a generated summary
        # made by promoting untrusted tool output into the system role.
        notice = {"role": "system", "content": "Some earlier conversation or tool data was omitted to fit the input limit. "
                  "Tool data marked context_truncated is incomplete; tool data marked context_omitted was left out "
                  "although the call ran. Use tools to verify any missing details."}

        def flatten():
            values = [message for group in prefix + previous + active for message in group]
            if len(values) < original_count or clipped_messages or omitted_messages:
                position = sum(len(group) for group in prefix)
                values.insert(position, notice)
            return values

        def replace_content(message, value, size):
            """Swap in a smaller result; return the new total size, or None if it would not shrink."""
            content = encoded(value).decode("utf-8")
            delta = len(encoded(content)) - len(encoded(message["content"]))
            if delta >= 0:
                return None
            message["content"] = content
            return size + delta

        view = flatten()
        size = input_bytes(view, tools)
        if size > limit:
            # Older tool outputs go first. The latest exchanges of the active turn are what
            # the model is acting on, so they keep their (clipped) output here.
            protected = {id(message) for group in active[max(1, len(active) - self.keep_recent_exchanges):]
                         for message in group}
            notice_cost = 0 if notice in view else len(encoded(notice)) + 1
            for message in (message for group in previous + active[1:] for message in group):
                if size + notice_cost <= limit:
                    break
                if message["role"] != "tool" or id(message) in protected:
                    continue
                value = _result(message)
                data = value["data"]
                if isinstance(data, dict) and (data.get("cleared_result") or data.get("excerpt")):
                    continue        # already a short pointer to the full output (layered layout, docs/context.md)
                original = (data["original_data_bytes"] if id(message) in clipped_messages
                            else len(encoded(data)))
                value["data"] = {"context_omitted": True, "original_data_bytes": original, "note": OMITTED_NOTE}
                shrunk = replace_content(message, value, size)
                if shrunk is None:
                    continue
                size = shrunk
                clipped_messages.discard(id(message))
                omitted_messages.add(id(message))
            view = flatten()
            size = input_bytes(view, tools)
        while size > limit and previous and not preserve_turns:
            # Remove an entire completed user turn, including all tool replies.
            end = next((index for index in range(1, len(previous)) if previous[index][0]["role"] == "user"), len(previous))
            del previous[:end]
            view = flatten()
            size = input_bytes(view, tools)
        def shrink_excerpts():
            # Tool outputs that are still present shrink oldest first, so the newest
            # result keeps the most detail. Pairs are never split.
            nonlocal view, size
            while size > limit:
                changed = False
                for message in view:
                    if size <= limit:
                        break
                    if message["role"] != "tool" or id(message) in omitted_messages:
                        continue
                    value = _result(message)
                    if isinstance(value.get("data"), dict) and (value["data"].get("cleared_result")
                                                                 or value["data"].get("excerpt")):
                        continue
                    if id(message) in clipped_messages:
                        preview = value["data"]["preview"]
                        if not preview:
                            continue
                        value["data"]["preview"] = preview[:len(preview) // 2]
                    else:
                        data = encoded(value["data"])
                        if len(data) < 256:
                            continue
                        value["data"] = {"context_truncated": True, "original_data_bytes": len(data),
                                         "preview": data[:len(data) // 4].decode("utf-8", errors="ignore")}
                    shrunk = replace_content(message, value, size)
                    if shrunk is None:
                        continue
                    size = shrunk
                    clipped_messages.add(id(message))
                    changed = True
                if not changed:
                    break
                view = flatten()
                size = input_bytes(view, tools)

        # Older exchanges of the active turn (outside the recent ones) go as whole units.
        while size > limit and len(active) - 1 > self.keep_recent_exchanges:
            del active[1]
            view = flatten()
            size = input_bytes(view, tools)
        shrink_excerpts()
        # Last resort: recent exchanges too, always keeping the prompt and the latest exchange.
        while size > limit and len(active) > 2:
            del active[1]
            view = flatten()
            size = input_bytes(view, tools)
            shrink_excerpts()
        if size > limit:
            raise ContextLimitExceeded(f"required prompt/tools/latest exchange need {size} bytes; limit is {limit}")
        retained = sum(len(group) for group in prefix + previous + active)
        return ContextView(view, size, original_count - retained,
                           sum(id(message) in clipped_messages for message in view),
                           sum(id(message) in omitted_messages for message in view))

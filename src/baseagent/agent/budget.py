"""The context budgeter of the layered layout: one budget and one degradation ladder (docs/context.md).

Before every model request it measures the history as it will be shown and, when that passes the high mark
of its budget, makes it smaller in one pass, cheapest and most recoverable first, down to the low mark:

  step  what                                        becomes                          found again with
  1     older tool results (not the latest step)    a pointer (~300 bytes)           read_file path, read_history
  2     results of the latest step, largest first   an excerpt (head + tail), then   read_file path (in parts)
                                                     a pointer
  3     completed earlier turns                     the cross-turn summary           read_history, search_history
                                                     (compaction, forced)
  4     older exchanges of the current turn         one in-turn summary block        read_history, search_history
        (all but the latest few)                    (one line per call)
  5     adjacent in-turn summary blocks             one shorter block (failures      search_history
                                                     and the latest lines)

Every decision is recorded in session metadata and never undone (spill records, ``history_summary``,
``turn_summaries``), so between two passes the request only grows at its end and a provider's prefix cache
keeps matching. Under the high mark nothing changes (compaction's own trigger still applies). The hard limit
(``ContextPolicy``) stays as the last check; when the ladder could not get under the budget the event says so
(``overflow``).

The budget is the byte limit minus what the other layers took in the previous request (its manifest:
instructions, tool schemas, project reference, anchor, state block), so one number governs the whole request.
"""

from __future__ import annotations

import json

from baseagent.tools.memory import history_digest, project_history

HIGH, LOW = 0.85, 0.6           # of the history budget
KEEP_GROUPS = 3                 # latest exchanges of the current turn that stay whole
MIN_CHARS = 1_200               # smaller results are not worth a pointer
POINTER_BYTES, EXCERPT_EXTRA = 450, 600
FIRST_REQUEST_OTHER = 14_000    # other layers before any manifest exists
SUMMARY_SHARE = 0.3             # in-turn summaries may take this share of the budget before step 5
TURN_SUMMARY_PREFIX = "In-turn summary of earlier steps"


def _bytes(message):
    return len(json.dumps(message, ensure_ascii=False).encode("utf-8"))


class ContextBudgeter:
    def __init__(self, spill_store):
        self.spill = spill_store

    # ----- measuring --------------------------------------------------------------------------------------
    def budget(self, state):
        """Bytes the history may take: the byte limit minus the other layers of the previous request."""
        manifest = (state.metadata.get("context") or {}).get("manifest") or {}
        layers = manifest.get("layers") or {}
        if manifest.get("bytes") and layers.get("history"):
            system = _bytes(state.messages[0]) if state.messages else 0
            other = manifest["bytes"] - layers["history"]["bytes"] - system
        else:
            other = FIRST_REQUEST_OTHER
        return max(2_000, state.max_context_bytes - max(0, other) - 1_024)

    def size(self, state):
        """The history as the next request will show it, without the system prompt (counted in layer 1)."""
        cap = state.max_tool_context_bytes
        total = 0
        for index, message in enumerate(project_history(state)):
            if index == 0 and message.get("role") in ("system", "developer"):
                continue
            length = _bytes(message)
            total += min(length, cap + 200) if message.get("role") == "tool" and cap else length
        return total

    def shown_sizes(self, state):
        """Raw transcript index -> bytes as shown, for the part of the projection that maps one to one."""
        projected = project_history(state)
        shift = len(state.messages) - len(projected)
        cap = state.max_tool_context_bytes
        sizes = {}
        for index, message in enumerate(projected):
            raw = index + shift
            if raw < 1 or raw >= len(state.messages) or state.messages[raw].get("role") != message.get("role"):
                continue
            length = _bytes(message)
            sizes[raw] = min(length, cap + 200) if message.get("role") == "tool" and cap else length
        return sizes

    # ----- the pass ---------------------------------------------------------------------------------------
    def apply(self, state, spill_config, summarizer, checkpoint, compact):
        """One pass before a model request. ``compact(force)`` runs cross-turn compaction."""
        compact(False)                                  # compaction's own trigger (explicit settings) first
        budget = self.budget(state)
        before = self.size(state)
        if before <= budget * HIGH:
            return
        target = int(budget * LOW)
        actions = {}
        size = before
        for name, step in (("pointer_older", self._older_results), ("latest_step", self._latest_step),
                           ("compact_turns", lambda s, c, t, k: self._compact(s, t, compact)),
                           ("summarize_turn", self._summarize_turn), ("merge_summaries", self._merge_summaries)):
            if size <= target:
                break
            changed = step(state, spill_config, target, checkpoint)
            if changed:
                actions[name] = changed
                size = self.size(state)
        checkpoint("context_budget", budget=budget, before=before, after=size, target=target, actions=actions,
                   overflow=size > budget)

    # step 1
    def _older_results(self, state, config, target, checkpoint):
        records = state.metadata.get("spill_replacements") or {}
        latest = self.spill._latest_batch(state)
        cap = state.max_tool_context_bytes or 10 ** 9
        size, count = self.size(state), 0
        for entry in self.spill._entries(state):                  # oldest first
            if size <= target:
                break
            key = str(entry["index"])
            if entry["index"] in latest or entry["chars"] < MIN_CHARS:
                continue
            previous = records.get(key)
            if previous is not None and previous.get("reason") in ("pointer", "clear", "batch"):
                continue
            shown = EXCERPT_EXTRA + config["preview_chars"] if previous else min(entry["chars"], cap)
            self.spill._record(state, entry, "pointer", config, records, checkpoint, aged=True)
            records = state.metadata["spill_replacements"]
            size -= max(0, shown - POINTER_BYTES)
            count += 1
        return count

    # step 2
    def _latest_step(self, state, config, target, checkpoint):
        latest = self.spill._latest_batch(state)
        if not latest:
            return 0
        cap = state.max_tool_context_bytes or 10 ** 9
        entries = sorted((entry for entry in self.spill._entries(state)
                          if entry["index"] in latest and entry["chars"] >= MIN_CHARS),
                         key=lambda item: (-item["chars"], item["index"]))
        size, count = self.size(state), 0
        for reason in ("excerpt", "pointer"):
            for entry in entries:
                if size <= target:
                    return count
                records = state.metadata.get("spill_replacements") or {}
                previous = records.get(str(entry["index"]))
                if previous is not None and (previous.get("reason") == reason or previous.get("reason") in ("pointer", "clear", "batch")):
                    continue
                shown = EXCERPT_EXTRA + config["preview_chars"] if previous else min(entry["chars"], cap)
                self.spill._record(state, entry, reason, config, records, checkpoint, aged=reason == "pointer")
                after = POINTER_BYTES if reason == "pointer" else EXCERPT_EXTRA + config["preview_chars"]
                size -= max(0, shown - after)
                count += 1
        return count

    # step 3
    @staticmethod
    def _compact(state, target, compact):
        summary = state.history_summary
        compact(True)
        return 1 if state.history_summary is not summary else 0

    # step 4
    def _summarize_turn(self, state, config, target, checkpoint):
        groups = self._groups(state)
        candidates = groups[:-KEEP_GROUPS] if len(groups) > KEEP_GROUPS else []
        covered = {index for block in self._blocks(state) for index in range(block["start"], block["end"] + 1)}
        shown = self.shown_sizes(state)
        size, made, run = self.size(state), 0, []

        def flush():
            nonlocal size, made, run
            if run:
                was = sum(shown.get(index, 0) for index in range(run[0][0], run[-1][1] + 1))
                size -= max(0, was - self._write_block(state, run, checkpoint))
                made, run = made + 1, []

        for start, end in candidates:
            if any(index in covered for index in range(start, end + 1)):
                flush()
                continue
            if run and start != run[-1][1] + 1:            # a user line in between: a separate block
                flush()
            if size <= target:
                break
            run.append((start, end))
            saved = sum(shown.get(index, 0) for index in range(run[0][0], run[-1][1] + 1)) - 150 * len(run)
            if size - saved <= target:
                break
        flush()
        return made

    # step 5
    def _merge_summaries(self, state, config, target, checkpoint):
        """Adjacent blocks become one, and a block past its share keeps only failures and its latest lines."""
        blocks = sorted(self._blocks(state), key=lambda block: block["start"])
        if not blocks:
            return 0
        share = int(self.budget(state) * SUMMARY_SHARE)
        runs, run = [], [blocks[0]]
        for block in blocks[1:]:
            if block["start"] == run[-1]["end"] + 1:
                run.append(block)
            else:
                runs.append(run)
                run = [block]
        runs.append(run)
        result, count = [], 0
        for run in runs:
            lines = [line for block in run for line in block["content"].splitlines()[1:]]
            if len(run) == 1 and len(run[0]["content"]) <= share:
                result.append(run[0])
                continue
            kept = lines
            if sum(len(line) + 1 for line in lines) > share:
                failures = [line for line in lines if " -> error " in line and "earlier steps not listed" not in line]
                tail, kept, used = [], [], 0
                for line in reversed([line for line in lines if "earlier steps not listed" not in line]):
                    if used + len(line) > share // 2:
                        break
                    tail.append(line)
                    used += len(line) + 1
                kept = list(dict.fromkeys([*failures[-8:], *reversed(tail)]))
            omitted = len([line for line in lines if "earlier steps not listed" not in line]) - len(kept)
            start, end = run[0]["start"], run[-1]["end"]
            content = "\n".join([self._header(start, end),
                                 *([f"- ({omitted} earlier steps not listed; search_history finds them)"] if omitted > 0 else []),
                                 *kept])
            result.append(self._block(state, start, end, content))
            count += 1
        if count:
            through = (state.history_summary or {}).get("through_message") or 0
            older = [block for block in state.metadata.get("turn_summaries") or [] if block["start"] < through]
            state.metadata["turn_summaries"] = [*older, *result]
            checkpoint("turn_summary_merged", blocks=len(blocks), after=len(result))
        return count

    # ----- in-turn summary blocks -------------------------------------------------------------------------
    @staticmethod
    def _blocks(state):
        """In-turn summary blocks still in force: they stay after their turn ends (that turn may be too recent for
        cross-turn compaction) until the cross-turn summary covers them."""
        through = (state.history_summary or {}).get("through_message") or 0
        return [block for block in state.metadata.get("turn_summaries") or [] if block["start"] >= through]

    @staticmethod
    def _groups(state):
        """(start, end) raw index ranges of whole exchanges of the current turn after its prompt: an assistant
        message with all its tool results, or an assistant text. User and system messages are never inside one."""
        messages, groups = state.messages, []
        index = state.turn_start + 1
        while index < len(messages):
            message = messages[index]
            if message.get("role") == "assistant":
                end = index
                if message.get("tool_calls"):
                    wanted = {call.get("id") for call in message["tool_calls"]}
                    while end + 1 < len(messages) and messages[end + 1].get("role") == "tool":
                        end += 1
                        wanted.discard(messages[end].get("tool_call_id"))
                    if wanted:                               # an open batch is never summarized
                        break
                groups.append((index, end))
                index = end + 1
            else:
                index += 1
        return groups

    @staticmethod
    def _header(start, end):
        return (f"{TURN_SUMMARY_PREFIX} #{start}-#{end} of this turn (written by the harness from the transcript; "
                "full messages: read_history(index), search_history):")

    def _block(self, state, start, end, content):
        return {"start": start, "end": end, "content": content, "turn_id": state.turn_id,
                "digest": history_digest(state.messages[start:end + 1])}

    def _write_block(self, state, run, checkpoint):
        from baseagent.agent.compaction import _one_line, _outcome
        start, end = run[0][0], run[-1][1]
        results = {message.get("tool_call_id"): (index, message.get("content"))
                   for index, message in enumerate(state.messages[start:end + 1], start) if message.get("role") == "tool"}
        lines = [self._header(start, end)]
        for index in range(start, end + 1):
            message = state.messages[index]
            if message.get("role") != "assistant":
                continue
            if isinstance(message.get("content"), str) and message["content"].strip():
                lines.append(f"- [#{index}] said: {_one_line(message['content'], 160)}")
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                where, content = results.get(call.get("id"), (index, None))
                outcome = _outcome(content, 120) if isinstance(content, str) else "no result"
                lines.append(f"- [#{where}] {function.get('name')} {_one_line(function.get('arguments') or '', 100)}"
                             f" -> {outcome}")
        content = "\n".join(lines)
        blocks = self._blocks(state)
        blocks.append(self._block(state, start, end, content))
        state.metadata["turn_summaries"] = blocks
        before = sum(_bytes(message) for message in state.messages[start:end + 1])
        checkpoint("turn_summarized", start=start, end=end, before_bytes=before, after_bytes=len(content))
        return len(content.encode("utf-8")) + 40          # bytes of the summary message as shown

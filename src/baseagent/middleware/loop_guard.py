"""Stop a tool loop that makes no progress, without blocking legitimate repeats.

Judged on consecutive completed tool rounds of the current turn:

* the same calls **and** the same results ``nudge_after`` times in a row: before the next
  model call a system note says that repeating will not show anything new;
* still identical after ``stop_after`` rounds: the run stops with ``tool_loop_detected``;
* the same calls with results that keep changing (polling a build, a log, a debugger whose
  addresses vary) ``nudge_calls_after`` times in a row: a softer note only, never a stop.

A repeat that follows a different round (rerunning tests after an edit) is never flagged.
Unlike ExecutionGuidanceMiddleware it adds no other instructions, so it can be used where the
prompt must stay task-only (Terminal-Bench).
"""

import json

from baseagent.agent.errors import BudgetExceeded
from baseagent.agent.state import RunStatus
from .middleware import AgentMiddleware


def _parse(text):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return text


def tool_rounds(state):
    """(calls, outcomes) of each completed tool round in this turn, as comparable strings."""
    rounds = []
    calls, results = None, {}
    for message in state.messages[state.turn_start:]:
        if message["role"] == "assistant":
            calls, results = message.get("tool_calls"), {}
        elif message["role"] == "tool" and calls:
            results[message["tool_call_id"]] = message["content"]
            if all(call["id"] in results for call in calls):
                keyed = sorted((json.dumps([call["function"]["name"], _parse(call["function"]["arguments"])],
                                           sort_keys=True, ensure_ascii=False), call["id"]) for call in calls)
                rounds.append((tuple(key for key, _ in keyed),
                               tuple(json.dumps(_parse(results[identifier]), sort_keys=True, ensure_ascii=False)
                                     for _, identifier in keyed)))
                calls = None
    return rounds


def repeated(rounds, *, with_results):
    """How many rounds at the end are identical to the last one."""
    if not rounds:
        return 0
    last = rounds[-1] if with_results else rounds[-1][0]
    count = 0
    for item in reversed(rounds):
        if (item if with_results else item[0]) != last:
            break
        count += 1
    return count


class LoopGuardMiddleware(AgentMiddleware):
    def __init__(self, *, nudge_after: int = 2, stop_after: int = 4, nudge_calls_after: int = 4):
        if any(type(value) is not int or value < 2 for value in (nudge_after, stop_after, nudge_calls_after)):
            raise ValueError("loop guard thresholds must be integers >= 2")
        if stop_after <= nudge_after:
            raise ValueError("stop_after must be greater than nudge_after")
        self.nudge_after, self.stop_after, self.nudge_calls_after = nudge_after, stop_after, nudge_calls_after
        self.stats = {"nudges": 0, "call_only_nudges": 0, "stopped": False, "max_identical_rounds": 0}

    def settings(self):
        return {"nudge_after": self.nudge_after, "stop_after": self.stop_after,
                "nudge_calls_after": self.nudge_calls_after}

    def before_model(self, state):
        identical = repeated(tool_rounds(state), with_results=True)
        self.stats["max_identical_rounds"] = max(self.stats["max_identical_rounds"], identical)
        if identical >= self.stop_after:
            self.stats["stopped"] = True
            raise BudgetExceeded(RunStatus.TOOL_LOOP_DETECTED)

    def wrap_model_call(self, request, handler):
        rounds = tool_rounds(request.state)
        identical = repeated(rounds, with_results=True)
        same_calls = repeated(rounds, with_results=False)
        note = None
        if identical >= self.nudge_after:
            self.stats["nudges"] += 1
            note = (f"Your last {identical} tool rounds made the same call and got exactly the same result. "
                    "Running it again will not show anything new. Change the command or approach, inspect "
                    "something different, or give your final answer if the task is done.")
        elif same_calls >= self.nudge_calls_after:
            self.stats["call_only_nudges"] += 1
            note = (f"Your last {same_calls} tool rounds made the same call. Unless you are waiting for "
                    "something to change, repeating it will not make progress: change the command or approach.")
        if note is None:
            return handler(request)
        messages = list(request.messages)
        messages.insert(1 if messages and messages[0]["role"] == "system" else 0, {"role": "system", "content": note})
        from dataclasses import replace
        return handler(replace(request, messages=messages))

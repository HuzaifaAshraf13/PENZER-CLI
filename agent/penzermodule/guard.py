"""Loop guard: stops the agent repeating itself.

Fingerprints every (tool, args, result). Identical repeats get escalating
feedback injected into the tool result the model reads; persistent repeats
stop the run so the user can steer. No extra LLM calls, no prompt changes.
"""

import hashlib
import json
from collections import deque
from dataclasses import dataclass
from typing import Any

NUDGE_AT = 3   # same call, same result, this many times -> tell the model
STOP_AT = 5    # ...and this many -> stop and ask the user
WINDOW = 12


@dataclass
class Verdict:
    note: str = ""
    stop: bool = False
    reason: str = ""


def _h(value: Any) -> str:
    try:
        text = json.dumps(value, sort_keys=True, default=str)
    except Exception:
        text = str(value)
    return hashlib.sha1(text.encode("utf-8", "ignore")).hexdigest()[:12]


class LoopGuard:
    def __init__(self) -> None:
        self._calls: deque[tuple[str, str]] = deque(maxlen=WINDOW)  # (call_hash, result_hash)
        self._labels: dict[str, str] = {}

    def reset(self) -> None:
        self._calls.clear()
        self._labels.clear()

    def observe(self, tool: str, args: dict, result: Any) -> Verdict:
        call_hash = _h([tool, args])
        self._labels[call_hash] = f"{tool} {json.dumps(args, default=str)[:120]}"
        self._calls.append((call_hash, _h(str(result)[:2000])))

        same = [r for c, r in self._calls if c == call_hash]
        identical = max((same.count(r) for r in set(same)), default=0)
        failed_in_row = 0
        for c, r in reversed(self._calls):
            if c != call_hash:
                break
            failed_in_row += 1

        n = max(identical, failed_in_row if identical > 1 else 0)
        label = self._labels[call_hash]
        if n >= STOP_AT:
            return Verdict(stop=True, reason=f"Stopped: repeated the same step {n} times with no change ({label}). Tell me how to proceed.")
        if n >= NUDGE_AT:
            return Verdict(note=(
                f"[loop-guard] You have run this exact call {n} times and the result did not change. "
                "Do not run it again. Pick a different approach (different tool, ref, query or arguments), "
                "or give your best answer with what you have."
            ))
        return Verdict()

"""Failure streaks, struggle patterns, and the frustration heuristic.

These are deterministic. They do not call a model and they do not decide that a
prompt edit should be merged.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .fingerprint import normalize

WORDS = (
    "ugh",
    "argh",
    "dang",
    "damn",
    "dammit",
    "ffs",
    "wtf",
    "bullshit",
    "shit",
    "fuck",
    "seriously",
)
PHRASES = (
    "bloody hell",
    "this is wrong",
    "that's wrong",
    "that is wrong",
    "still broken",
    "still failing",
    "still doesn't",
    "still does not",
    "doesn't work",
    "does not work",
    "not what i",
    "you didn't",
    "you did not",
    "i already said",
    "i told you",
    "wrong again",
    "try again",
    "for the nth time",
    "come on",
    "that's not it",
    "that is not it",
    "why did you",
    "why would you",
    "stop doing",
)
CORRECTIONS = ("no,", "nope,", "i said", "i meant", "again:")
UNDO = re.compile(
    r"(?:^|[;&|]\s*)(?:git\s+checkout\s+--\s+\S+|git\s+restore\b|git\s+stash\b|"
    r"git\s+reset\s+--hard\b|git\s+revert\b|git\s+clean\b|patch\s+-R\b)"
)
IMMEDIATE_OUTCOMES = {"timeout", "output_limit", "session_died", "spawn_error", "invalid_input"}


@dataclass(frozen=True)
class StreakState:
    next_id: int = 1
    open_id: int | None = None
    length: int = 0
    reported: bool = False


@dataclass(frozen=True)
class StreakUpdate:
    state: StreakState
    streak_id: int | None
    fire_backstop: bool


def update_streak(
    state: StreakState,
    *,
    is_error: bool,
    outcome: str,
    exit_code: int | None,
    backstop: bool = True,
    backstop_n: int = 3,
    immediate: bool = True,
) -> StreakUpdate:
    if outcome in {"denied", "trace"} or not is_error:
        if outcome in {"denied", "trace"}:
            return StreakUpdate(state, None, False)
        return StreakUpdate(
            StreakState(next_id=state.next_id, open_id=None, length=0, reported=False), None, False
        )
    streak_id = state.open_id
    length = state.length
    reported = state.reported
    next_id = state.next_id
    if streak_id is None:
        streak_id = next_id
        next_id += 1
        length = 0
        reported = False
    length += 1
    immediate_hit = outcome in IMMEDIATE_OUTCOMES or exit_code in {126, 127}
    fire = False
    if backstop and not reported:
        if immediate and immediate_hit:
            fire = True
        elif backstop_n > 0 and length >= backstop_n:
            fire = True
    return StreakUpdate(
        StreakState(next_id=next_id, open_id=streak_id, length=length, reported=reported or fire),
        streak_id,
        fire,
    )


def _tokens(text: str) -> set[str]:
    return set(normalize(text).split())


def jaccard(left: set[str], right: set[str]) -> float:
    if not left and not right:
        return 1.0
    union = left | right
    return len(left & right) / len(union) if union else 1.0


def retry_loop(calls: list[dict], retry_n: int = 3) -> bool:
    window = calls[-8:]
    if len(window) < retry_n:
        return False
    latest = _tokens(window[-1]["command"])
    similar = [call for call in window if jaccard(latest, _tokens(call["command"])) >= 0.8]
    if len(similar) < retry_n:
        return False
    errors = sum(1 for call in similar if call["is_error"])
    if errors == 0:
        # The same successful call with the same answer is a status check, not a retry.
        return False
    hashes = [call["output_hash"] for call in similar]
    repeated_output = any(hashes.count(item) >= 2 for item in set(hashes))
    return errors >= 2 or repeated_output


def no_progress(calls: list[dict], noprogress_n: int = 10) -> bool:
    if len(calls) < noprogress_n:
        return False
    seen: set[str] = set()
    novel = []
    for call in calls:
        is_novel = not call["is_error"] and call["output_hash"] not in seen
        if not call["is_error"]:
            seen.add(call["output_hash"])
        novel.append(is_novel)
    return not any(novel[-noprogress_n:])


def undo_edit(calls: list[dict], undo_n: int = 2) -> bool:
    return sum(1 for call in calls if UNDO.search(call["command"])) >= undo_n


def struggle_kind(
    calls: list[dict],
    *,
    fired: set[str],
    reported_streaks: set[int],
    retry_n: int = 3,
    noprogress_n: int = 10,
    undo_n: int = 2,
) -> str | None:
    failing = [call for call in calls[-8:] if call["is_error"]]
    covered = bool(failing) and all(call.get("streak_id") in reported_streaks for call in failing)
    if "retry_loop" not in fired and not covered and retry_loop(calls, retry_n):
        return "retry_loop"
    if "undo_edit" not in fired and undo_edit(calls, undo_n):
        return "undo_edit"
    if (
        "no_progress" not in fired
        and "retry_loop" not in fired
        and not covered
        and no_progress(calls, noprogress_n)
    ):
        return "no_progress"
    return None


def matches_frustration(line: str) -> bool:
    folded = line.casefold().replace("\u2019", "'")
    # "you didnt" and "thats wrong" are typed as often as the spelled-out forms.
    bare = folded.replace("'", "")
    if any(phrase in folded or phrase.replace("'", "") in bare for phrase in PHRASES):
        return True
    return any(re.search(rf"\b{re.escape(word)}\b", folded) for word in WORDS)


def _correction(line: str) -> bool:
    folded = line.casefold().strip()
    return len(folded) <= 200 and folded.startswith(CORRECTIONS)


def frustration(
    line: str,
    *,
    prior_tool_calls: int,
    previous_user_lines: list[str],
    last_interview_turn: int | None,
    turn_index: int,
) -> bool:
    if prior_tool_calls <= 0:
        return False
    if last_interview_turn is not None and turn_index == last_interview_turn + 1:
        return False
    if matches_frustration(line):
        return True
    previous = previous_user_lines[-2:]
    return (
        bool(previous)
        and _correction(line)
        and (matches_frustration(previous[-1]) or _correction(previous[-1]))
    )

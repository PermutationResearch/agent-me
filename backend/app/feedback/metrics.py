"""North-star metric: distinct failure streaks per 100 tool calls, by prompt version."""

from __future__ import annotations

import math

TRIGGER_NAMES = (
    "model",
    "harness_backstop",
    "harness_struggle",
    "user_bad",
    "user_frustration",
)


def wilson(successes: int, total: int, z: float = 1.96) -> tuple[float, float]:
    if total <= 0:
        return (0.0, 0.0)
    proportion = successes / total
    denominator = 1 + z**2 / total
    center = (proportion + z**2 / (2 * total)) / denominator
    margin = (
        z * math.sqrt((proportion * (1 - proportion) + z**2 / (4 * total)) / total) / denominator
    )
    return (max(0.0, center - margin), min(1.0, center + margin))


def _rate(numerator: int, denominator: int) -> dict:
    if denominator <= 0:
        return {"rate": None, "low": None, "high": None, "count": numerator, "calls": 0}
    rate = 100 * numerator / denominator
    if numerator > denominator:
        return {"rate": rate, "low": None, "high": None, "count": numerator, "calls": denominator}
    low, high = wilson(numerator, denominator)
    return {
        "rate": rate,
        "low": 100 * low,
        "high": 100 * high,
        "count": numerator,
        "calls": denominator,
    }


def summarize(calls: list[dict], events: list[dict]) -> list[dict]:
    versions = sorted(
        {row["prompt_version"] for row in calls} | {row["prompt_version"] for row in events}
    )
    rows = []
    for version in versions:
        version_calls = [row for row in calls if row["prompt_version"] == version]
        version_events = [row for row in events if row["prompt_version"] == version]
        total = len(version_calls)
        # Streak ids restart in every session, so a streak is identified by both.
        streaks = {
            (row.get("session_id"), row["streak_id"])
            for row in version_calls
            if row["streak_id"] is not None
        }
        streak_calls = [row for row in version_calls if row["streak_id"] is not None]
        errors = sum(1 for row in version_calls if row["is_error"])
        hard = sum(
            1
            for row in version_calls
            if row["outcome"] not in {"ok", "nonzero"} or row["exit_code"] in {126, 127}
        )
        struggles = sum(1 for row in version_events if row["trigger"] == "harness_struggle")
        frustration = sum(
            1 for row in version_events if row["trigger"] in {"user_bad", "user_frustration"}
        )
        interviews = [row for row in version_events if row.get("interview_status")]
        completed = sum(1 for row in interviews if row["interview_status"] == "complete")
        triggers = {
            name: sum(1 for row in version_events if row["trigger"] == name)
            for name in TRIGGER_NAMES
        }
        rows.append(
            {
                "prompt_version": version,
                "harness_version": version_calls[0]["harness_version"]
                if version_calls
                else version_events[0]["harness_version"],
                "calls": total,
                "streak_rate": _rate(len(streaks), total),
                "mean_streak_len": (len(streak_calls) / len(streaks)) if streaks else 0.0,
                "error_rate": _rate(errors, total),
                "hard_failure_rate": _rate(hard, total),
                "struggle_rate": _rate(struggles, total),
                "frustration_rate": _rate(frustration, total),
                "triggers": triggers,
                "interview_completion_rate": (completed / len(interviews)) if interviews else None,
            }
        )
    return rows

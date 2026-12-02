"""Group diagnosed failures and draft self-improvement records. Nothing is applied."""

from __future__ import annotations

import math

from .diagnose import NO_SENTENCE, valid_diagnosis


def _actionable(diagnosis: dict) -> bool:
    """False when the analyzer found nothing to change; such a proposal is only noise."""
    return (diagnosis.get("suggested_fix") or "").strip() not in {"", NO_SENTENCE}


def _weight(event: dict, fingerprint_count: int) -> float:
    status = event.get("interview_status")
    if event["trigger"] in {"user_bad", "user_frustration"} and status == "complete":
        base = 3
    elif status in {"complete", "partial"}:
        base = 2
    else:
        base = 1
    return base * math.log(1 + fingerprint_count)


def proposals(
    events: list[dict], fingerprints: dict[str, dict], *, min_count: int = 1, limit: int = 5
) -> dict:
    skipped = sum(1 for event in events if event["diagnosis_status"] != "ok")
    groups: dict[str, list[dict]] = {}
    for event in events:
        if event["diagnosis_status"] != "ok":
            continue
        key = event.get("primary_fingerprint") or ""
        groups.setdefault(key, []).append(event)
    ranked = []
    for key, grouped in groups.items():
        count = fingerprints.get(key, {}).get("count", len(grouped))
        if count < min_count:
            continue
        diagnosis = grouped[0].get("diagnosis") or {}
        if not _actionable(diagnosis):
            continue
        weight = sum(_weight(event, count) for event in grouped)
        fingerprint = fingerprints.get(key, {})
        ranked.append(
            {
                "fingerprint_id": key or None,
                "weight": weight,
                "events": len(grouped),
                "event_ids": [event["feedback_id"] for event in grouped],
                "prompt_version": grouped[0]["prompt_version"],
                "harness_version": grouped[0]["harness_version"],
                "root_cause": diagnosis.get("root_cause_hypothesis") or "Undiagnosed failure.",
                "proposed_edit": diagnosis.get("suggested_fix") or "No edit proposed.",
                "rationale": (
                    f"{grouped[0]['trigger']} evidence across {len(grouped)} event(s); "
                    f"fingerprint count {count}; category {diagnosis.get('category', 'other')}."
                ),
                "predicted_outcome": f"Fingerprint {key or 'none'} does not recur under the edited "
                "harness.",
                "regression": bool(
                    fingerprint.get("regression", fingerprint.get("status") == "resolved")
                ),
                "provenance": {
                    "analyzer": diagnosis.get("analyzer")
                    or grouped[0].get("analyzer")
                    or "offline",
                    "event_ids": [event["feedback_id"] for event in grouped],
                    "prompt_version": grouped[0]["prompt_version"],
                    "harness_version": grouped[0]["harness_version"],
                    "weight": weight,
                },
            }
        )
    ranked.sort(key=lambda item: item["weight"], reverse=True)
    return {"skipped_diagnoses": skipped, "groups": ranked[:limit]}


def recurring_groups(rows: list[dict], analyzer, *, covered: set, min_sessions: int = 2) -> list:
    """Draft a fix for each failure fingerprint seen in several sessions.

    A single failure per session never opens a streak diagnosis, so without this a mistake the
    agent repeats every day would never be proposed. `rows` carry the fingerprint's counts and
    the diagnosis context of its latest call.
    """
    groups = []
    for row in rows:
        if row["fingerprint_id"] in covered or row["sessions"] < min_sessions:
            continue
        diagnosis = analyzer.diagnose(row["context"])
        if not valid_diagnosis(diagnosis) or not _actionable(diagnosis):
            continue
        weight = math.log(1 + row["calls"]) * row["sessions"]
        groups.append(
            {
                "fingerprint_id": row["fingerprint_id"],
                "weight": weight,
                "events": 0,
                "event_ids": [],
                "prompt_version": row["prompt_version"],
                "harness_version": row["harness_version"],
                "root_cause": diagnosis["root_cause_hypothesis"],
                "proposed_edit": diagnosis["suggested_fix"],
                "rationale": (
                    f"Recurring failure: {row['calls']} call(s) across {row['sessions']} "
                    f"session(s); category {diagnosis['category']}."
                ),
                "predicted_outcome": f"Fingerprint {row['fingerprint_id']} does not recur under "
                "the edited harness.",
                "regression": False,
                "provenance": {
                    "analyzer": getattr(analyzer, "name", "offline"),
                    "event_ids": [],
                    "tool_call_ids": row["call_ids"],
                    "calls": row["calls"],
                    "sessions": row["sessions"],
                    "prompt_version": row["prompt_version"],
                    "harness_version": row["harness_version"],
                    "weight": weight,
                },
            }
        )
    return groups

"""Group diagnosed failures and draft self-improvement records. Nothing is applied."""

from __future__ import annotations

import math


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
        weight = sum(_weight(event, count) for event in grouped)
        diagnosis = grouped[0].get("diagnosis") or {}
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

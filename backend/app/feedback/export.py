"""JSONL, CSV, and fine-tuning preference exports. Every field is redacted again."""

from __future__ import annotations

import csv
import io
import json

from .redact import Redactor

FORMULA = set("=+-@\t\r'")
COLUMNS = (
    "feedback_id",
    "timestamp_utc",
    "session_id",
    "turn_start",
    "turn_end",
    "trigger",
    "frustration_source",
    "struggle_kind",
    "harness_version",
    "prompt_version",
    "model",
    "user_prompt",
    "frustration_quote",
    "agent_summary",
    "fingerprint_id",
    "fingerprint_count",
    "command_head",
    "exit_code",
    "outcome",
    "interview_problem_prefill",
    "interview_problem_user",
    "interview_desired_outcome",
    "interview_status",
    "diagnosis_category",
    "root_cause_hypothesis",
    "evidence",
    "fix_target",
    "suggested_fix",
    "confidence",
    "diagnosis_status",
    "redactions",
)


def guard(value: str) -> str:
    if value and value[0] in FORMULA:
        return "'" + value
    return value


def unguard(value: str) -> str:
    if len(value) > 1 and value[0] == "'" and value[1] in FORMULA:
        return value[1:]
    return value


def _text(redactor: Redactor, value) -> str:
    text, _ = redactor.redact("" if value is None else str(value))
    return text


def event_row(event: dict, redactor: Redactor) -> dict:
    diagnosis = event.get("diagnosis") or {}
    return {
        "feedback_id": event["feedback_id"],
        "timestamp_utc": event["ts"],
        "session_id": event["session_id"],
        "turn_start": event["turn_start"],
        "turn_end": event["turn_end"],
        "trigger": event["trigger"],
        "frustration_source": event.get("frustration_source") or "",
        "struggle_kind": event.get("struggle_kind") or "",
        "harness_version": event["harness_version"],
        "prompt_version": event["prompt_version"],
        "model": event.get("model") or "",
        "user_prompt": _text(redactor, event.get("user_prompt")),
        "frustration_quote": _text(redactor, event.get("frustration_quote")),
        "agent_summary": _text(redactor, event.get("agent_summary")),
        "fingerprint_id": event.get("primary_fingerprint") or "",
        "fingerprint_count": event.get("fingerprint_count") or 0,
        "command_head": event.get("command_head") or "",
        "exit_code": "" if event.get("exit_code") is None else event["exit_code"],
        "outcome": event.get("outcome") or "",
        "interview_problem_prefill": _text(redactor, event.get("problem_prefill")),
        "interview_problem_user": _text(redactor, event.get("problem_user")),
        "interview_desired_outcome": _text(redactor, event.get("desired_outcome")),
        "interview_status": event.get("interview_status") or "",
        "diagnosis_category": diagnosis.get("category", ""),
        "root_cause_hypothesis": _text(redactor, diagnosis.get("root_cause_hypothesis")),
        "evidence": _text(redactor, diagnosis.get("evidence")),
        "fix_target": diagnosis.get("fix_target", ""),
        "suggested_fix": _text(redactor, diagnosis.get("suggested_fix")),
        "confidence": diagnosis.get("confidence", ""),
        "diagnosis_status": event["diagnosis_status"],
        "redactions": event.get("redactions") or 0,
    }


def to_jsonl(events: list[dict], redactor: Redactor) -> str:
    lines = [
        json.dumps(event_row(event, redactor), ensure_ascii=False, sort_keys=True)
        for event in events
    ]
    return "\n".join(lines) + ("\n" if lines else "")


def to_csv(events: list[dict], redactor: Redactor) -> str:
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(
        buffer, fieldnames=COLUMNS, lineterminator="\r\n", extrasaction="ignore"
    )
    writer.writeheader()
    for event in events:
        row = event_row(event, redactor)
        writer.writerow({key: guard(str(row[key])) for key in COLUMNS})
    return buffer.getvalue()


def preference_pairs(events: list[dict], redactor: Redactor) -> str:
    lines = []
    for event in events:
        desired = (event.get("desired_outcome") or "").strip()
        if not desired:
            continue
        bad = (
            event.get("stderr_tail") or event.get("agent_summary") or event.get("user_prompt") or ""
        )
        bad_text, _ = redactor.redact(bad)
        desired_text, _ = redactor.redact(desired)
        if not desired_text.strip():
            continue
        lines.append(
            json.dumps(
                {
                    "feedback_id": event["feedback_id"],
                    "bad_output": bad_text,
                    "desired_outcome": desired_text,
                    "problem": _text(
                        redactor, event.get("problem_user") or event.get("problem_prefill")
                    ),
                    "prompt_version": event["prompt_version"],
                    "fingerprint_id": event.get("primary_fingerprint") or "",
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
    return "\n".join(lines) + ("\n" if lines else "")

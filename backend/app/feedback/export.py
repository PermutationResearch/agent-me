"""JSONL, CSV, and fine-tuning preference exports. Every field is redacted again."""

from __future__ import annotations

import csv
import io
import json
import re

from .fingerprint import normalize, program_words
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


# A non-shell call is recorded as "<tool> input:<digest>"; there is no command to learn from.
DIGEST_COMMAND = re.compile(r" input:[g-v]{12}$")
REPAIR_WINDOW = 6
# A fix is a variation of the failed command. Below this word overlap the two calls were
# usually different tasks that end with the same program, such as a closing `ls`.
REPAIR_SIMILARITY = 0.5


def _similarity(left: str, right: str) -> float:
    a = set(normalize(program_words(left)).split())
    b = set(normalize(program_words(right)).split())
    return len(a & b) / len(a | b) if a | b else 1.0


def repair_pairs(calls: list[dict], redactor: Redactor) -> list[dict]:
    """Pair each failed shell command with the agent's own fix later in the same session.

    `calls` are ordered by session, then sequence. The fix is the next successful call of the
    same program (same command head) within REPAIR_WINDOW calls, if its command differs: an
    identical retry that passes says nothing about what was wrong.
    """
    pairs = []
    for index, failed in enumerate(calls):
        if not failed["is_error"] or failed["outcome"] in {"interrupted", "denied", "trace"}:
            continue
        if DIGEST_COMMAND.search(failed["command"]):
            continue
        for fix in calls[index + 1 : index + 1 + REPAIR_WINDOW]:
            if fix["session_id"] != failed["session_id"]:
                break
            if fix["command_head"] != failed["command_head"]:
                continue
            if _similarity(failed["command"], fix["command"]) < REPAIR_SIMILARITY:
                continue
            if fix["is_error"] or fix["command"] == failed["command"]:
                break
            error = failed["stderr_tail"] or failed["stdout_tail"] or ""
            pairs.append(
                {
                    "tool": failed["tool"],
                    "failed_command": redactor.redact(failed["command"])[0],
                    "exit_code": failed["exit_code"],
                    "error": redactor.redact(error)[0],
                    "fixed_command": redactor.redact(fix["command"])[0],
                    "fingerprint_id": failed["fingerprint_id"] or "",
                    "prompt_version": failed["prompt_version"],
                }
            )
            break
    return pairs


CORRECTION_ERROR = 2000


def _correction_call(call: dict, redactor: Redactor) -> dict:
    return {
        "tool": call["tool"],
        "command": _text(redactor, call["command"]),
        "outcome": call["outcome"],
        "exit_code": call["exit_code"],
        "error": _text(redactor, (call["stderr_tail"] or "")[-CORRECTION_ERROR:]),
    }


def corrections(rows: list[dict], redactor: Redactor) -> list[dict]:
    """A complaint the person typed, with the agent's calls before and after it.

    `agent_before` is the turn the person objected to; `agent_after` is what the agent did in
    response. `accepted` is true when the person's next line was not another complaint, false
    when it was, and null when the session ended there. Assistant text is not recorded, so
    both sides are tool calls. Rows without any calls are left out.
    """
    out = []
    for row in rows:
        if not row["before"] and not row["after"]:
            continue
        out.append(
            {
                "feedback_id": row["feedback_id"],
                "person_said": _text(redactor, row["quote"]),
                "agent_before": [_correction_call(call, redactor) for call in row["before"]],
                "agent_after": [_correction_call(call, redactor) for call in row["after"]],
                "accepted": row["accepted"],
                "desired_outcome": _text(redactor, row["desired_outcome"]) or None,
                "prompt_version": row["prompt_version"],
            }
        )
    return out

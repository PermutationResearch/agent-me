"""Isolated diagnosis. The default analyzer is offline; a file or object can replace it."""

from __future__ import annotations

import re
from typing import Protocol

CATEGORIES = {
    "command_not_found",
    "missing_dependency",
    "permission_denied",
    "wrong_cwd_or_path",
    "quoting_or_syntax",
    "bad_flags_or_usage",
    "interactive_hang",
    "timeout",
    "network_failure",
    "environment_mismatch",
    "session_state_lost",
    "output_truncated_or_misread",
    "tool_description_gap",
    "model_misreasoning",
    "wrong_result_user_reported",
    "harness_bug",
    "other",
}
FIX_TARGETS = {
    "system_prompt",
    "bash_tool_description",
    "feedback_tool_description",
    "harness_executor",
    "environment_setup",
    "none",
}
ASSESSMENTS = {"consistent", "partly_wrong", "wrong", "no_claim"}
CONFIDENCE = {"low", "medium", "high"}
FIELDS = (
    "category",
    "root_cause_hypothesis",
    "evidence",
    "agent_claim_assessment",
    "fix_target",
    "suggested_fix",
    "confidence",
)


class Analyzer(Protocol):
    name: str

    def prefill(self, context: dict) -> str: ...

    def diagnose(self, context: dict) -> dict: ...


def valid_diagnosis(payload: dict) -> bool:
    return (
        isinstance(payload, dict)
        and set(payload) == set(FIELDS)
        and payload["category"] in CATEGORIES
        and payload["fix_target"] in FIX_TARGETS
        and payload["agent_claim_assessment"] in ASSESSMENTS
        and payload["confidence"] in CONFIDENCE
        and all(isinstance(payload[field], str) for field in FIELDS)
    )


def offline_prefill(context: dict) -> str:
    command = context.get("command") or ""
    if command:
        exit_code = context.get("exit_code")
        stderr = (context.get("stderr") or "").strip().splitlines()
        tail = stderr[-1] if stderr else "no stderr"
        text = f"The last failing command was {command} (exit {exit_code}): {tail}"
    else:
        text = (
            context.get("frustration_quote")
            or context.get("agent_summary")
            or "The previous result was unsatisfactory."
        )
    return text[:2048]


class OfflineAnalyzer:
    """Map measured exit class and stderr onto one diagnosis. No network."""

    name = "offline"

    def prefill(self, context: dict) -> str:
        return offline_prefill(context)

    def diagnose(self, context: dict) -> dict:
        stderr = context.get("stderr") or ""
        prefix = (context.get("error_class") or "other|").split("|", 1)[0]
        category, target = {
            "127": ("command_not_found", "system_prompt"),
            "126": ("permission_denied", "environment_setup"),
            "timeout": ("timeout", "bash_tool_description"),
            "output_limit": ("output_truncated_or_misread", "bash_tool_description"),
            "session_died": ("session_state_lost", "harness_executor"),
        }.get(prefix, ("other", "none"))
        if re.search(r"not found|no such file", stderr, re.I):
            category, target = "command_not_found", "system_prompt"
        elif re.search(r"permission denied", stderr, re.I):
            category, target = "permission_denied", "environment_setup"
        elif re.search(r"timeout|timed out", stderr, re.I):
            category, target = "timeout", "bash_tool_description"
        elif context.get("trigger") in {"user_bad", "user_frustration"} and category == "other":
            category, target = "wrong_result_user_reported", "system_prompt"
        head = context.get("command_head") or "the command"
        # command_head keeps a subcommand ("cargo build"); only the binary is looked up on PATH.
        binary = (context.get("command_head") or "").split(" ", 1)[0] or "the command"
        suggested = {
            "command_not_found": (
                f"Tell the harness to check that {binary} is on PATH, "
                "and to use the project environment before retrying."
            ),
            "permission_denied": (
                f"Tell the harness that {head} was denied permission, "
                "and not to retry the same command unchanged."
            ),
            "timeout": (
                f"Tell the harness to raise the timeout or narrow the work before rerunning {head}."
            ),
            "output_truncated_or_misread": (
                "Tell the harness to filter command output instead of reading a truncated stream."
            ),
            "session_state_lost": (
                "Tell the harness that the shell session restarted "
                "and its working directory was reset."
            ),
            "wrong_result_user_reported": (
                "Tell the harness to treat the confirmed problem "
                "and desired outcome as the success test."
            ),
        }.get(category, "No harness sentence is justified by the measured evidence.")
        claim = "no_claim" if not (context.get("agent_summary") or "").strip() else "partly_wrong"
        evidence = stderr.strip().splitlines()[-1] if stderr.strip() else "No stderr was recorded."
        return {
            "category": category,
            "root_cause_hypothesis": f"{category} while running {head}.",
            "evidence": evidence[:2048],
            "agent_claim_assessment": claim,
            "fix_target": target,
            "suggested_fix": suggested,
            "confidence": "low" if category == "other" else "medium",
        }


class FileAnalyzer:
    """Diagnosis produced outside this process, for example by a local model."""

    name = "file"

    def __init__(self, payload: dict):
        self.payload = payload

    def prefill(self, context: dict) -> str:
        prefill = self.payload.get("problem_prefill")
        return prefill if isinstance(prefill, str) and prefill.strip() else offline_prefill(context)

    def diagnose(self, context: dict) -> dict:
        return {field: self.payload.get(field) for field in FIELDS}

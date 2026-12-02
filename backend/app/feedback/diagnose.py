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
    "blocked_by_policy",
    "tool_protocol",
    "no_error_text",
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


# Error text checked in order. Each pattern was taken from failures in real agent sessions;
# the key picks the sentence in OfflineAnalyzer.sentence.
TEXT_RULES = (
    (r"PreToolUse:\S+ hook error|hook (?:error|blocked)", "blocked_by_policy", "hook"),
    (
        r"Permission to use .+ has been denied|blocked by a deny rule|"
        r"denied by (?:the )?Claude Code auto mode classifier|denied by a built-in .*safety check|"
        r"in a directory that is denied",
        "blocked_by_policy",
        "permission",
    ),
    (r"\[Tool call interrupted", "session_state_lost", "interrupted"),
    (r"has not been read yet", "tool_protocol", "read_first"),
    (
        r"InputValidationError|unexpected parameter|invalid (?:arguments|params)",
        "tool_protocol",
        "schema",
    ),
    (
        r"ModuleNotFoundError|No module named|Cannot find module|cannot find package",
        "missing_dependency",
        "module",
    ),
    (r"command not found", "command_not_found", "command"),
    (r"No such file or directory|does not exist|not a directory", "wrong_cwd_or_path", "path"),
    (r"permission denied|operation not permitted", "permission_denied", "permission_os"),
    (r"timeout|timed out", "timeout", "timeout"),
)
TARGETS = {
    "blocked_by_policy": "system_prompt",
    "tool_protocol": "system_prompt",
    "missing_dependency": "environment_setup",
    "command_not_found": "system_prompt",
    "wrong_cwd_or_path": "system_prompt",
    "permission_denied": "environment_setup",
    "timeout": "bash_tool_description",
    "output_truncated_or_misread": "bash_tool_description",
    "session_state_lost": "harness_executor",
    "wrong_result_user_reported": "system_prompt",
}
MODULE = re.compile(r"No module named '([^']+)'|Cannot find (?:module|package) '([^']+)'")
NO_SENTENCE = "No harness sentence is justified by the measured evidence."


class OfflineAnalyzer:
    """Map measured exit class and error text onto one diagnosis. No network."""

    name = "offline"

    def prefill(self, context: dict) -> str:
        return offline_prefill(context)

    def diagnose(self, context: dict) -> dict:
        # A command run with `2>&1` reports its error on stdout.
        stderr = context.get("stderr") or context.get("stdout") or ""
        prefix = (context.get("error_class") or "other|").split("|", 1)[0]
        category, key = {
            "127": ("command_not_found", "command"),
            "126": ("permission_denied", "permission_os"),
            "timeout": ("timeout", "timeout"),
            "output_limit": ("output_truncated_or_misread", "output"),
            "session_died": ("session_state_lost", "session"),
        }.get(prefix, ("other", None))
        evidence = stderr.strip().splitlines()[-1] if stderr.strip() else "No stderr was recorded."
        for pattern, rule_category, rule_key in TEXT_RULES:
            found = re.search(pattern, stderr, re.I)
            if found:
                category, key = rule_category, rule_key
                line_start = stderr.rfind("\n", 0, found.start()) + 1
                line_end = stderr.find("\n", found.end())
                evidence = stderr[line_start : line_end if line_end >= 0 else None].strip()
                break
        if category == "other":
            if context.get("trigger") in {"user_bad", "user_frustration"}:
                category, key = "wrong_result_user_reported", "user"
            elif not stderr.strip():
                category, key = "no_error_text", "silent"
        suggested = self.sentence(key, context, stderr)
        target = TARGETS.get(category, "none") if suggested != NO_SENTENCE else "none"
        head = context.get("command_head") or "the command"
        claim = "no_claim" if not (context.get("agent_summary") or "").strip() else "partly_wrong"
        return {
            "category": category,
            "root_cause_hypothesis": f"{category} while running {head}.",
            "evidence": evidence[:2048],
            "agent_claim_assessment": claim,
            "fix_target": target,
            "suggested_fix": suggested,
            "confidence": "medium" if target != "none" else "low",
        }

    @staticmethod
    def sentence(key: str | None, context: dict, stderr: str) -> str:
        head = context.get("command_head") or "the command"
        tool = context.get("tool") or ""
        what = f"{tool} ({head})" if tool and head and head != tool else (tool or head)
        # command_head keeps a subcommand ("cargo build"); only the binary is looked up on PATH.
        binary = (context.get("command_head") or "").split(" ", 1)[0] or "the command"
        module = MODULE.search(stderr)
        name = next((group for group in module.groups() if group), "") if module else ""
        return {
            "hook": (
                f"A hook rejected {what}. State that hook's rule in the instructions so the "
                "agent follows it before making the call."
            ),
            "permission": (
                f"The permission rules denied {what}. List the commands and paths the agent may "
                "not use, so it stops attempting them."
            ),
            "read_first": (
                f"Tell the agent to Read a file before it edits or writes it with {tool or head}."
            ),
            "schema": (
                f"Tell the agent to check {tool or head}'s parameter schema before calling it; "
                "the call was rejected as invalid input."
            ),
            "module": (
                f"Tell the agent which environment has {name or 'the missing module'} installed, "
                f"or to install it, before running {head}."
            ),
            "command": (
                f"Tell the harness to check that {binary} is on PATH, "
                "and to use the project environment before retrying."
            ),
            "path": (
                f"Tell the agent to check that a path exists (list or glob it) before {head} "
                "uses it, and which directory it works in."
            ),
            "permission_os": (
                f"Tell the harness that {head} was denied permission, "
                "and not to retry the same command unchanged."
            ),
            "timeout": (
                f"Tell the harness to raise the timeout or narrow the work before rerunning {head}."
            ),
            "output": (
                "Tell the harness to filter command output instead of reading a truncated stream."
            ),
            "session": (
                "Tell the harness that the shell session restarted "
                "and its working directory was reset."
            ),
            "user": (
                "Tell the harness to treat the confirmed problem "
                "and desired outcome as the success test."
            ),
        }.get(key or "", NO_SENTENCE)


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

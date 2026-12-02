"""Stable failure fingerprints. Paths, numbers, and quotes do not split one problem into many."""

from __future__ import annotations

import hashlib
import re
import shlex

ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")
PATH = re.compile(r"(?:~|/(?:[^\s/]+/)*[^\s/]+|[A-Za-z]:\\(?:[^\\\s]+\\)*[^\\\s]+)")
HEX = re.compile(r"\b[0-9a-f]{7,}\b", re.I)
NUMBER = re.compile(r"\b\d+\b")
KEY_LINE = re.compile(r"error|failed|not found|denied|no such|cannot|unable", re.I)
SUBCOMMANDS = {"git", "cargo", "nix", "docker", "npm", "gh"}


def normalize(text: str) -> str:
    value = text.lower().replace("$home", "~")
    value = QUOTED.sub("<str>", value)
    value = UUID.sub("<uuid>", value)
    value = PATH.sub("<path>", value)

    def hex_or_number(match: re.Match[str]) -> str:
        return "<hex>" if any(character in "abcdef" for character in match.group(0)) else "<n>"

    value = HEX.sub(hex_or_number, value)
    value = NUMBER.sub("<n>", value)
    value = re.sub(r"\s+", " ", value).strip()
    return value[:120]


def command_tokens(command: str) -> list[str]:
    try:
        return shlex.split(command, posix=True)
    except ValueError:
        return command.split()


def command_head(command: str, *, depth: int = 0) -> str:
    if depth > 4:
        return ""
    tokens = command_tokens(command)
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if ASSIGNMENT.match(token):
            index += 1
            continue
        if token in {"sudo", "time", "command"}:
            index += 1
            while index < len(tokens) and tokens[index].startswith("-"):
                index += 1
            continue
        if token == "env":
            index += 1
            while index < len(tokens) and (
                tokens[index].startswith("-") or ASSIGNMENT.match(tokens[index])
            ):
                index += 1
            continue
        if token == "cd" and index + 2 < len(tokens) and tokens[index + 2] == "&&":
            index += 3
            continue
        if tokens[index : index + 3] == ["devenv", "shell", "--"]:
            index += 3
            continue
        if tokens[index : index + 3] == ["nix", "develop", "-c"]:
            index += 3
            continue
        if token == "nix-shell" and index + 1 < len(tokens) and tokens[index + 1] == "--run":
            return command_head(
                tokens[index + 2] if index + 2 < len(tokens) else "", depth=depth + 1
            )
        break
    if index >= len(tokens):
        return ""
    head = tokens[index]
    if head in SUBCOMMANDS and index + 1 < len(tokens) and not tokens[index + 1].startswith("-"):
        return f"{head} {tokens[index + 1]}"
    return head


def error_class(outcome: str, exit_code: int | None, stderr: str) -> str:
    if outcome in {"timeout", "output_limit", "session_died"}:
        kind = outcome
    elif exit_code in {126, 127}:
        kind = str(exit_code)
    else:
        kind = "other"
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    key = next((line for line in lines if KEY_LINE.search(line)), lines[-1] if lines else "")
    return f"{kind}|{normalize(key)}"


def fingerprint_id(error_class_value: str, head: str) -> str:
    material = f"{error_class_value}|{head}".encode()
    return hashlib.sha256(material).hexdigest()[:16]

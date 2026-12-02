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


HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
SEPARATORS = {";", "&&", "||", "&", ";;"}
# Words that open or close a shell block rather than run a command.
OPENERS = {"do", "then", "else", "elif", "if", "while", "until", "!", "{", "(", "time"}
NOT_COMMANDS = {"done", "fi", "esac", "}", ")", "for", "case", "select", "in"}
# Pipeline stages that only reshape output; the command feeding them is the one that matters.
FILTERS = {
    "head",
    "tail",
    "cat",
    "less",
    "more",
    "sort",
    "uniq",
    "wc",
    "cut",
    "tr",
    "column",
    "tee",
}


def _without_heredocs(command: str) -> str:
    lines, end = [], None
    for line in command.replace("\\\n", " ").splitlines():
        if end is not None:
            if line.strip() == end:
                end = None
            continue
        lines.append(line)
        marker = HEREDOC.search(line)
        if marker:
            end = marker.group(2)
    return " ; ".join(lines)


def _lex(text: str) -> list[str]:
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        return list(lexer)
    except ValueError:
        return text.split()


def _split(tokens: list[str], separators: set[str]) -> list[list[str]]:
    parts: list[list[str]] = [[]]
    for token in tokens:
        if token in separators:
            parts.append([])
        else:
            parts[-1].append(token)
    return parts


def program_words(command: str) -> str:
    """The command with each statement's program reduced to its name (`~/bin/cargo` -> `cargo`)."""
    words = []
    for part in _split(_lex(_without_heredocs(command)), SEPARATORS | {"|", "|&"}):
        if part:
            words.append(" ".join([part[0].rstrip("/").rsplit("/", 1)[-1], *part[1:]]))
    return " ".join(words)


def command_tokens(command: str) -> list[str]:
    """Tokens of the statement whose status a compound command exits with.

    That is the last statement of the script, and within its pipeline the last stage that
    is not a pure output filter such as `| tail -5`.
    """
    statements = []
    for statement in _split(_lex(_without_heredocs(command)), SEPARATORS):
        while statement and statement[0] in OPENERS:
            statement = statement[1:]
        if statement and statement[0] not in NOT_COMMANDS:
            statements.append(statement)
    if not statements:
        return []
    stages = [stage for stage in _split(statements[-1], {"|", "|&"}) if stage]
    if not stages:
        return []
    deciding = [stage for stage in stages if stage[0] not in FILTERS]
    return (deciding or stages)[-1]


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
    # `~/.cargo/bin/cargo` and `cargo` are one program; the path is not part of the failure.
    head = tokens[index].rstrip("/").rsplit("/", 1)[-1] or tokens[index]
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

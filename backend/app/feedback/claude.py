"""Read a Claude Code session file (~/.claude/projects/*/*.jsonl) into user lines and tool calls.

Each tool result is matched to its call by `tool_use_id`, so parallel calls keep their own
command and outcome. Nothing is written here; FeedbackLog redacts and stores what this yields.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

# Text Claude Code or a harness injects into user rows; mirrors HARNESS in
# frontend/src/traceImport.ts so the two importers agree on what a person typed.
HARNESS = re.compile(
    r"^\s*(?:<(?:task-notification|system-reminder|local-command-stdout|local-command-stderr|"
    r"local-command-caveat|bash-stdout|bash-stderr|side-sessions-event|ci-monitor-event|"
    r"environment_context|user_instructions|external_codex_apps_open_page|turn_aborted|"
    r"guardian_tool_descriptions|recommended_plugins|codex_internal_context|"
    r"in-app-browser-context|subagent_notification|skill|codex_delegation)\b|"
    r"# AGENTS\.md instructions|# Files (?:mentioned|pasted)|\[Request interrupted by user|"
    r"Caveat: The messages below were generated)"
)
EXIT_CODE = re.compile(r"\AExit code (-?\d+)[ \t]*(?:\n|\Z)")
MAX_STREAM = 2_000_000
MAX_COMMAND = 100_000
INSTRUCTION_HEADER = re.compile(r"^Contents of (/\S+?\.md) \([^)\n]*\):[ \t]*$", re.M)
INSTRUCTION_FILES = {"CLAUDE.md", "CLAUDE.local.md", "AGENTS.md"}
DIGEST_LETTERS = str.maketrans("0123456789abcdef", "ghijklmnopqrstuv")
# Text the person pasted (a log, an email, another agent's report) is not what they said.
PASTED = re.compile(r"<pasted_content\b[^>]*>.*?</pasted_content\b[^>]*>", re.S)


@dataclass(frozen=True)
class UserLine:
    text: str
    # When the person sent it, from the session file; None if the file has no timestamp.
    at: datetime | None = None


@dataclass(frozen=True)
class ToolCall:
    tool: str
    command: str
    exit_code: int | None
    outcome: str
    stdout: str
    stderr: str
    duration_ms: int
    tool_use_id: str
    # When the result came back, from the session file.
    at: datetime | None = None


@dataclass(frozen=True)
class SessionInfo:
    session_id: str
    version: str
    model: str | None
    # CLAUDE.md / AGENTS.md text Claude Code loaded, as "# path" sections; None if not found.
    instructions: str | None = None
    # The first timestamp in the file: when the session started.
    started: datetime | None = None


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        ]
        return "\n".join(part for part in parts if part)
    return ""


def _time(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _command(tool: str, value) -> str:
    """A shell call's command; otherwise the tool name plus a digest of its input.

    The digest keeps different inputs to one tool apart (three different searches are not a
    retry) without copying file contents or message bodies into the log.
    """
    if isinstance(value, dict) and isinstance(value.get("command"), str):
        command = value["command"].strip()
        if command:
            return command[:MAX_COMMAND]
    encoded = json.dumps(value, sort_keys=True, default=str).encode()
    # Spelled with g-v, not 0-f: the fingerprint normalizer rewrites hex runs to "<hex>".
    digest = hashlib.sha256(encoded).hexdigest()[:12].translate(DIGEST_LETTERS)
    return f"{tool} input:{digest}"


def _rows(path: Path) -> Iterator[dict]:
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def _strings(value) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def instructions(text: str) -> str | None:
    """The instruction files in Claude Code's "Contents of <path> (...):" block.

    Only CLAUDE.md, CLAUDE.local.md and AGENTS.md count: auto-memory changes every session
    and would make every session its own version.
    """
    headers = list(INSTRUCTION_HEADER.finditer(text))
    sections = []
    for index, header in enumerate(headers):
        end = headers[index + 1].start() if index + 1 < len(headers) else len(text)
        body = text[header.end() : end].split("</system-reminder>", 1)[0].strip()
        path = header.group(1)
        if path.rsplit("/", 1)[-1] in INSTRUCTION_FILES:
            sections.append(f"# {path}\n{body}")
    return "\n\n".join(sorted(sections)) or None


def session_info(path: Path) -> SessionInfo:
    session_id, version, model, loaded, started = None, None, None, None, None
    for row in _rows(path):
        started = started or _time(row.get("timestamp"))
        session_id = session_id or (
            row.get("sessionId") if isinstance(row.get("sessionId"), str) else None
        )
        version = version or (row.get("version") if isinstance(row.get("version"), str) else None)
        message = row.get("message") if isinstance(row.get("message"), dict) else {}
        if row.get("type") == "assistant" and isinstance(message.get("model"), str):
            model = model or message["model"]
        if loaded is None:
            loaded = next(
                (
                    found
                    for text in _strings(row)
                    if "Contents of " in text
                    for found in [instructions(text)]
                    if found
                ),
                None,
            )
        if session_id and version and model and loaded and started:
            break
    return SessionInfo(session_id or path.stem, version or "unknown", model, loaded, started)


def read_session(path: Path) -> Iterator[UserLine | ToolCall]:
    """Yield what the person typed and each answered tool call, in file order."""
    calls: dict[str, tuple[str, str, datetime | None]] = {}
    for row in _rows(path):
        kind = row.get("type")
        message = row.get("message") if isinstance(row.get("message"), dict) else {}
        content = message.get("content")
        stamp = _time(row.get("timestamp"))
        if kind == "assistant" and isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    tool = str(block.get("name") or "tool")[:128]
                    calls[str(block.get("id"))] = (tool, _command(tool, block.get("input")), stamp)
            continue
        if kind != "user":
            continue
        typed = not (row.get("isMeta") or row.get("isCompactSummary") or row.get("isSidechain"))
        if isinstance(content, str):
            content = PASTED.sub("", content)
            if typed and content.strip() and not HARNESS.search(content):
                yield UserLine(content, stamp)
            continue
        if not isinstance(content, list):
            continue
        results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]
        if typed:
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    text = PASTED.sub("", block.get("text") or "")
                    if text.strip() and not HARNESS.search(text):
                        yield UserLine(text, stamp)
        detail = row.get("toolUseResult") if len(results) == 1 else None
        for block in results:
            use_id = str(block.get("tool_use_id"))
            if use_id not in calls:
                continue
            tool, command, started = calls.pop(use_id)
            yield _call(tool, command, started, stamp, use_id, block, detail)


def _call(tool, command, started, finished, use_id, block, detail) -> ToolCall:
    body = _text(block.get("content"))
    duration = 0
    if started and finished:
        duration = max(0, int((finished - started).total_seconds() * 1000))
    streams = isinstance(detail, dict) and all(
        isinstance(detail.get(name), str) for name in ("stdout", "stderr")
    )
    if isinstance(detail, dict) and detail.get("interrupted") is True:
        exit_code, outcome = None, "interrupted"
    elif block.get("is_error") is True and body.startswith("[Tool call interrupted"):
        exit_code, outcome = None, "interrupted"
    elif block.get("is_error") is True:
        match = EXIT_CODE.match(body)
        exit_code, outcome = (int(match.group(1)) if match else None), "nonzero"
        if match:
            body = body[match.end() :]
    else:
        exit_code, outcome = 0, "ok"
    if streams:
        stdout, stderr = detail["stdout"], detail["stderr"]
    elif outcome == "ok":
        stdout, stderr = body, ""
    else:
        stdout, stderr = "", body
    return ToolCall(
        tool=tool,
        command=command,
        exit_code=exit_code,
        outcome=outcome,
        stdout=stdout[:MAX_STREAM],
        stderr=stderr[:MAX_STREAM],
        duration_ms=duration,
        tool_use_id=use_id,
        at=finished or started,
    )

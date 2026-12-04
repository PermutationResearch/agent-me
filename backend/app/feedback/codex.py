"""Read a Codex rollout file (~/.codex/sessions/**/rollout-*.jsonl) into user lines and calls.

Results are matched to calls by `call_id`. A code-mode `exec` script can run several shell
commands; each becomes its own call when the commands in the script line up with the exit
codes in its output, and the script is one call otherwise. Nothing is written here.

Codex has no error flag on tool results, so a failure is read from the output: a non-zero
exit code, `Script failed`, an MCP result with `"isError": true`, or a `js` cell whose output
starts with an uncaught error or a kernel message saying the code did not run.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

from .claude import (
    HARNESS,
    MAX_COMMAND,
    MAX_STREAM,
    SessionInfo,
    ToolCall,
    UserLine,
    _command,
    _time,
)

SHELL_TOOLS = {"exec_command", "shell", "local_shell", "container.exec"}
# `cmd:"..."` in a code-mode script, with double, single or back quotes.
SCRIPT_COMMAND = re.compile(
    r"""["']?cmd["']?\s*:\s*("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|`(?:[^`\\]|\\.)*`)"""
)
PROCESS_EXIT = re.compile(r"(?:Process exited with code|Exit code:?)\s+(-?\d+)")
INSTRUCTIONS = re.compile(r"<INSTRUCTIONS>\s*(.*?)\s*</INSTRUCTIONS>", re.S)
# An MCP tool result marked as failed, as JSON or as JSON quoted inside a string.
MCP_ERROR = re.compile(r'\\?"isError\\?"\s*:\s*true')
# The `js` tool prints "Wall time: N seconds\nOutput:" and then what the cell produced. These
# openings are an uncaught exception or the kernel saying the cell did not run to completion.
JS_FAILURE = re.compile(
    r"(?:[A-Z]\w*)?Error: |\S+ is not defined$|js execution timed out|"
    r"transport closed before response|Kernel state was reset after inactivity",
    re.M,
)


def _rows(path: Path) -> Iterator[dict]:
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and isinstance(row.get("payload"), dict):
                yield row


def _text(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(
            block["text"]
            for block in value
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        )
    return ""


def _literal(quoted: str) -> str:
    if quoted.startswith('"'):
        try:
            return json.loads(quoted)
        except ValueError:
            pass
    return quoted[1:-1]


def _exit_records(output: str) -> list[dict]:
    """The `{"chunk_id": ..., "exit_code": N, "output": ...}` results in a script's output."""
    decoder = json.JSONDecoder()
    records = []
    for match in re.finditer(r'\{"chunk_id"', output):
        try:
            value, _ = decoder.raw_decode(output, match.start())
        except ValueError:
            continue
        if isinstance(value, dict) and isinstance(value.get("exit_code"), int):
            records.append(value)
    return records


def session_info(path: Path) -> SessionInfo:
    session_id, version, model, loaded, started = None, None, None, None, None
    for row in _rows(path):
        started = started or _time(row.get("timestamp"))
        payload = row["payload"]
        if row.get("type") == "session_meta":
            session_id = session_id or payload.get("id") or payload.get("session_id")
            version = version or payload.get("cli_version")
        elif row.get("type") == "turn_context":
            model = model or payload.get("model")
        elif payload.get("type") == "message" and payload.get("role") == "user" and not loaded:
            found = INSTRUCTIONS.search(_text(payload.get("content")))
            loaded = found.group(1).strip() if found else None
        if session_id and version and model and loaded and started:
            break
    return SessionInfo(
        str(session_id or path.stem), str(version or "unknown"), model, loaded or None, started
    )


def read_session(path: Path) -> Iterator[UserLine | ToolCall]:
    """Yield what the person typed and each answered tool call, in file order."""
    calls: dict[str, tuple[str, str, list[str]]] = {}
    subagent = False
    for row in _rows(path):
        payload = row["payload"]
        kind = payload.get("type")
        stamp = _time(row.get("timestamp"))
        if row.get("type") == "session_meta":
            subagent = bool(payload.get("parent_thread_id"))
        elif kind == "message" and payload.get("role") == "user" and not subagent:
            text = _text(payload.get("content"))
            if text.strip() and not HARNESS.search(text):
                yield UserLine(text, stamp)
        elif kind in {"function_call", "custom_tool_call"}:
            tool = str(payload.get("name") or "tool")[:128]
            raw = payload.get("arguments") if kind == "function_call" else payload.get("input")
            calls[str(payload.get("call_id"))] = (tool, *_call_command(tool, raw))
        elif kind in {"function_call_output", "custom_tool_call_output"}:
            use_id = str(payload.get("call_id"))
            if use_id in calls:
                tool, command, nested = calls.pop(use_id)
                output = _text(payload.get("output"))
                yield from _results(tool, command, nested, output, use_id, stamp)


def _call_command(tool: str, raw) -> tuple[str, list[str]]:
    """The command to record, and the shell commands a code-mode script runs."""
    if tool == "exec" and isinstance(raw, str):
        nested = [_literal(match.group(1)) for match in SCRIPT_COMMAND.finditer(raw)]
        return (nested[0] if len(nested) == 1 else f"exec script ({len(nested)} commands)"), nested
    try:
        arguments = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        arguments = None
    if tool in SHELL_TOOLS and isinstance(arguments, dict):
        command = arguments.get("cmd", arguments.get("command"))
        if isinstance(command, list) and all(isinstance(part, str) for part in command):
            command = " ".join(command)
        if isinstance(command, str) and command.strip():
            return command.strip()[:MAX_COMMAND], []
    return _command(tool, arguments if arguments is not None else raw), []


def _results(
    tool: str, command: str, nested: list[str], output: str, use_id: str, at: datetime | None
) -> Iterator[ToolCall]:
    records = _exit_records(output)
    if nested and len(records) == len(nested) and not output.startswith("Script failed"):
        for index, (each, record) in enumerate(zip(nested, records, strict=True)):
            yield _call(
                "exec_command",
                each,
                record["exit_code"],
                str(record.get("output", "")),
                f"{use_id}:{index}",
                at,
            )
        return
    codes = [record["exit_code"] for record in records]
    codes += [int(found) for found in PROCESS_EXIT.findall(output)]
    codes += _metadata_exit(output)
    failing = [code for code in codes if code != 0]
    failed = (
        bool(failing)
        or output.startswith("Script failed")
        or MCP_ERROR.search(output) is not None
        or (tool == "js" and JS_FAILURE.match(_js_output(output)) is not None)
    )
    exit_code = failing[-1] if failing else (None if failed else (0 if codes else None))
    if nested and failed and not failing:
        # The script failed after its shell commands passed (an apply_patch inside it, say):
        # name the script, not a command that succeeded.
        command = f"exec script ({len(nested)} commands)"
    yield _call(tool, command, exit_code, output, use_id, at, failed=failed)


def _metadata_exit(output: str) -> list[int]:
    """The older shell tool's `{"output": ..., "metadata": {"exit_code": N}}` result."""
    if not output.startswith("{"):
        return []
    try:
        value = json.loads(output)
    except ValueError:
        return []
    metadata = value.get("metadata") if isinstance(value, dict) else None
    code = metadata.get("exit_code") if isinstance(metadata, dict) else None
    return [code] if isinstance(code, int) and not isinstance(code, bool) else []


def _js_output(output: str) -> str:
    """What a `js` cell printed, after its "Wall time ... Output:" header."""
    header, found, body = output.partition("Output:\n")
    return body if found and header.startswith("Wall time") else output


def _call(
    tool: str,
    command: str,
    exit_code: int | None,
    output: str,
    use_id: str,
    at: datetime | None,
    *,
    failed=None,
) -> ToolCall:
    if failed is None:
        failed = exit_code not in (0, None)
    if not failed and exit_code is None:
        # No failure marker found: the call counts as a success.
        exit_code = 0
    return ToolCall(
        tool=tool,
        command=command[:MAX_COMMAND],
        exit_code=exit_code,
        outcome="nonzero" if failed else "ok",
        stdout="" if failed else output[:MAX_STREAM],
        stderr=output[:MAX_STREAM] if failed else "",
        duration_ms=0,
        tool_use_id=use_id,
        at=at,
    )

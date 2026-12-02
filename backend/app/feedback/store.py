"""SQLite feedback log and redacted JSONL transcripts.

The log is the only writer. Tool arguments that belong to personal notes are not
copied here; agency recording keeps the tool name and the result id.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
from collections import deque
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .analyze import proposals, recurring_groups
from .detect import StreakState, frustration, matches_frustration, struggle_kind, update_streak
from .diagnose import OfflineAnalyzer, valid_diagnosis
from .export import corrections, preference_pairs, repair_pairs, to_csv, to_jsonl
from .fingerprint import command_head, error_class, fingerprint_id, normalize
from .harness import AGENCY_HARNESS, DEFAULT_HARNESS, prompt_version
from .metrics import summarize
from .redact import Redactor
from .replay import gate, replay_report, validate_tasks

EXIT_LINE = re.compile(r"(?m)^exit_code:\s*(-?\d+)\s*$")
COMMAND_LINE = re.compile(r"(?m)^command:\s*(.+)\s*$")
STREAMS = re.compile(r"--- stdout ---\n(.*)\n--- stderr ---\n(.*)\Z", re.S)
# Claude Code tool results, as agent-me's importer writes them: an error is prefixed with
# "[tool error] ", and a failed shell command starts with "Exit code N".
CLAUDE_ERROR = "[tool error] "
CLAUDE_EXIT = re.compile(r"\AExit code (-?\d+)[ \t]*(?:\n|\Z)")
METRIC_KINDS = {"chat", "agency", "trace"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS prompt_versions (
    prompt_version TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    harness_version TEXT NOT NULL,
    texts_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    harness_version TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    model TEXT,
    transcript_path TEXT NOT NULL,
    transcript_purged_at TEXT,
    recording_degraded INTEGER NOT NULL DEFAULT 0,
    next_seq INTEGER NOT NULL DEFAULT 1,
    next_streak_id INTEGER NOT NULL DEFAULT 1,
    open_streak_id INTEGER,
    open_streak_len INTEGER NOT NULL DEFAULT 0,
    open_streak_reported INTEGER NOT NULL DEFAULT 0,
    turn_index INTEGER NOT NULL DEFAULT 0,
    current_user_prompt TEXT,
    pending_frustration TEXT,
    pending_event_id TEXT,
    last_interview_turn INTEGER,
    struggle_fired TEXT NOT NULL DEFAULT '[]',
    reported_streaks TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS tool_calls (
    tool_call_id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    turn_index INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    tool_use_id TEXT NOT NULL,
    tool TEXT NOT NULL,
    command_head TEXT,
    command TEXT,
    outcome TEXT NOT NULL,
    exit_code INTEGER,
    is_error INTEGER NOT NULL,
    duration_ms INTEGER NOT NULL,
    stdout_bytes INTEGER NOT NULL,
    stderr_bytes INTEGER NOT NULL,
    stdout_tail TEXT,
    stderr_tail TEXT,
    output_hash TEXT NOT NULL,
    fingerprint_id TEXT,
    streak_id INTEGER,
    ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fingerprints (
    fingerprint_id TEXT PRIMARY KEY,
    error_class TEXT NOT NULL,
    command_head TEXT NOT NULL,
    example_command TEXT,
    example_stderr TEXT,
    first_seen TEXT NOT NULL,
    status TEXT NOT NULL,
    note TEXT,
    status_changed_at TEXT
);
CREATE TABLE IF NOT EXISTS events (
    feedback_id TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    turn_start INTEGER NOT NULL,
    turn_end INTEGER NOT NULL,
    seq_start INTEGER NOT NULL,
    seq_end INTEGER NOT NULL,
    trigger TEXT NOT NULL,
    frustration_source TEXT,
    struggle_kind TEXT,
    user_prompt TEXT,
    frustration_quote TEXT,
    agent_summary TEXT,
    primary_fingerprint TEXT,
    diagnosis_status TEXT NOT NULL,
    diagnosis_json TEXT,
    redactions INTEGER NOT NULL DEFAULT 0,
    truncated INTEGER NOT NULL DEFAULT 0,
    unresolved_ids INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS event_tool_calls (
    feedback_id TEXT NOT NULL REFERENCES events(feedback_id),
    tool_call_id INTEGER NOT NULL REFERENCES tool_calls(tool_call_id),
    role TEXT NOT NULL,
    position INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS interviews (
    feedback_id TEXT PRIMARY KEY REFERENCES events(feedback_id),
    status TEXT NOT NULL,
    problem_prefill TEXT,
    problem_user TEXT,
    desired_outcome TEXT,
    answered_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS improvements (
    improvement_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL,
    fingerprint_id TEXT,
    root_cause TEXT NOT NULL,
    proposed_edit TEXT NOT NULL,
    rationale TEXT NOT NULL,
    predicted_outcome TEXT NOT NULL,
    observed_outcome TEXT,
    harness_version TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    provenance_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS replay_runs (
    run_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    ts TEXT NOT NULL,
    candidate_prompt_version TEXT NOT NULL,
    baseline_prompt_version TEXT,
    report_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS replay_results (
    result_id INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES replay_runs(run_id),
    case_ref TEXT NOT NULL,
    arm TEXT NOT NULL,
    recurred INTEGER NOT NULL,
    completed INTEGER NOT NULL,
    check_passed INTEGER,
    grader_verdict TEXT,
    sandbox_limited INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS tool_calls_session ON tool_calls(session_id, turn_index);
CREATE INDEX IF NOT EXISTS tool_calls_fingerprint ON tool_calls(fingerprint_id);
"""


def erase_feedback(directory) -> None:
    root = Path(directory) / "feedback"
    if root.is_symlink():
        raise ValueError("Feedback directory must not be a symbolic link")
    if root.exists():
        shutil.rmtree(root)


def record_agency_tool(directory, *, tool: str, ok: bool, duration_ms: int, result: dict) -> None:
    try:
        FeedbackLog(directory).record_agency(
            tool=tool, ok=ok, duration_ms=duration_ms, result=result
        )
    except Exception:
        return


def interview_status(*, problem: str | None, desired: str | None, aborted: bool) -> str:
    if aborted:
        return "aborted"
    answered = (bool(problem and problem.strip()), bool(desired and desired.strip()))
    if all(answered):
        return "complete"
    if any(answered):
        return "partial"
    return "skipped"


def clip_stream(text: str, limit: int = 30_000, head: int = 10_000, tail: int = 20_000) -> str:
    if len(text) <= limit:
        return text
    omitted = max(len(text) - head - tail, 0)
    return f"{text[:head]}\n[... {omitted} bytes truncated ...]\n{text[-tail:]}"


def bound(text: str, limit: int) -> tuple[str, bool]:
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text, False
    marker = f"…[truncated {len(raw) - limit} bytes]"
    keep = max(0, limit - len(marker.encode()))
    return raw[:keep].decode("utf-8", errors="ignore") + marker, True


def _new_id(prefix: str) -> str:
    return prefix + uuid4().hex[:16]


def _json_set(value: str) -> set:
    return set(json.loads(value or "[]"))


def called_command(content: str) -> str | None:
    """The shell command in a tool call's JSON input, if it has one."""
    try:
        value = json.loads(content)
    except ValueError:
        return None
    if not isinstance(value, dict):
        return None
    command = value.get("command", value.get("cmd"))
    if isinstance(command, list) and all(isinstance(part, str) for part in command):
        command = " ".join(command)
    if not isinstance(command, str):
        return None
    return command.strip() or None


def read_tool_result(content: str, *, claude: bool) -> tuple:
    """Return (command, exit_code, outcome, stdout, stderr) for one imported tool result."""
    exit_match = EXIT_LINE.search(content)
    if exit_match:
        command_match = COMMAND_LINE.search(content)
        streams = STREAMS.search(content)
        stdout, stderr = (streams.group(1), streams.group(2)) if streams else (content, "")
        exit_code = int(exit_match.group(1))
        command = command_match.group(1).strip() if command_match else None
        return command, exit_code, "ok" if exit_code == 0 else "nonzero", stdout, stderr
    if not claude:
        return None, None, "trace", content, ""
    # Claude Code marks every failed tool result, so an unmarked result succeeded.
    if not content.startswith(CLAUDE_ERROR):
        return None, 0, "ok", content, ""
    body = content[len(CLAUDE_ERROR) :]
    claude_exit = CLAUDE_EXIT.match(body)
    if claude_exit:
        return None, int(claude_exit.group(1)), "nonzero", "", body[claude_exit.end() :]
    return None, None, "nonzero", "", body


class FeedbackLog:
    def __init__(
        self,
        directory,
        *,
        analyzer=None,
        environ: dict[str, str] | None = None,
        clock=None,
        backstop: bool = True,
        backstop_n: int = 3,
        immediate: bool = True,
        struggle: bool = True,
        retry_n: int = 3,
        noprogress_n: int = 10,
        undo_n: int = 2,
    ):
        self.root = Path(directory) / "feedback"
        if self.root.is_symlink():
            raise ValueError("Feedback directory must not be a symbolic link")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root.chmod(0o700)
        sessions = self.root / "sessions"
        sessions.mkdir(exist_ok=True, mode=0o700)
        sessions.chmod(0o700)
        self.path = self.root / "feedback.sqlite3"
        if self.path.is_symlink():
            raise ValueError("Feedback database must not be a symbolic link")
        self.analyzer = analyzer or OfflineAnalyzer()
        self.redactor = Redactor(environ)
        self.clock = clock or (lambda: datetime.now(UTC))
        self.backstop = backstop
        self.backstop_n = backstop_n
        self.immediate = immediate
        self.struggle = struggle
        self.retry_n = retry_n
        self.noprogress_n = noprogress_n
        self.undo_n = undo_n
        # While an agent session file is imported, rows carry the time the file recorded.
        self._event_time: datetime | None = None
        self._migrate()

    def _now(self) -> str:
        moment = self._event_time or self.clock()
        if moment.tzinfo is None:
            raise ValueError("Feedback timestamps must be timezone-aware")
        return moment.astimezone(UTC).isoformat()

    def _migrate(self) -> None:
        with self._connect() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > 2:
                raise ValueError("Feedback database schema is newer than this application")
            if version < 1:
                db.executescript(SCHEMA)
                db.execute("PRAGMA user_version=1")
                version = 1
            if version < 2:
                # Imported sessions keep the session's own start time; retention counts from
                # the import instead.
                db.execute("ALTER TABLE sessions ADD COLUMN imported_at TEXT")
                db.execute("PRAGMA user_version=2")
        self._chmod_db()

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA secure_delete=ON")
        try:
            with db:
                yield db
        finally:
            db.close()
            self._chmod_db()

    def _chmod_db(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(self.path) + suffix)
            if path.exists() and not path.is_symlink():
                path.chmod(0o600)

    def _transcript(self, session_id: str) -> Path:
        path = self.root / "sessions" / f"{session_id}.jsonl"
        if path.is_symlink():
            raise ValueError("Transcript path must not be a symbolic link")
        return path

    def _append(self, session: sqlite3.Row, record: dict) -> int:
        seq = session["next_seq"]
        record = {"seq": seq, "ts": self._now(), **record}
        path = self._transcript(session["session_id"])
        data = (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode()
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        descriptor = os.open(path, flags, 0o600)
        try:
            os.write(descriptor, data)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        path.chmod(0o600)
        return seq

    def _touch_version(self, db, text: str, harness_version: str) -> str:
        version = prompt_version(text)
        db.execute(
            "INSERT INTO prompt_versions VALUES (?,?,?,?) ON CONFLICT(prompt_version) DO UPDATE "
            "SET created_at=excluded.created_at "
            "WHERE excluded.created_at < prompt_versions.created_at",
            (
                version,
                self._now(),
                harness_version,
                json.dumps({"prompt": text}, ensure_ascii=False),
            ),
        )
        return version

    def start_session(
        self,
        *,
        text: str | None = None,
        harness_version: str | None = None,
        model: str | None = None,
        kind: str = "chat",
        session_id: str | None = None,
        imported_at: str | None = None,
    ) -> dict:
        body = text if text is not None else DEFAULT_HARNESS
        version_name = harness_version or "agent-me"
        session_id = session_id or _new_id("ses_")
        with self._connect() as db:
            existing = db.execute(
                "SELECT * FROM sessions WHERE session_id=?", (session_id,)
            ).fetchone()
            if existing:
                return self._session_public(existing)
            version = self._touch_version(db, body, version_name)
            relative = f"sessions/{session_id}.jsonl"
            db.execute(
                "INSERT INTO sessions (session_id, kind, started_at, harness_version, "
                "prompt_version, model, transcript_path, imported_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    session_id,
                    kind,
                    self._now(),
                    version_name,
                    version,
                    model,
                    relative,
                    imported_at,
                ),
            )
            session = db.execute(
                "SELECT * FROM sessions WHERE session_id=?", (session_id,)
            ).fetchone()
            seq = self._append(
                session,
                {
                    "type": "session_start",
                    "session_id": session_id,
                    "kind": kind,
                    "harness_version": version_name,
                    "prompt_version": version,
                    "model": model,
                },
            )
            db.execute("UPDATE sessions SET next_seq=? WHERE session_id=?", (seq + 1, session_id))
        self.gc()
        return self.session(session_id)

    def end_session(self, session_id: str | None = None) -> dict:
        with self._connect() as db:
            session = self._locked(db, session_id)
            if session["ended_at"] is None:
                seq = self._append(session, {"type": "session_end", "reason": "end"})
                db.execute(
                    "UPDATE sessions SET ended_at=?, next_seq=? WHERE session_id=?",
                    (self._now(), seq + 1, session["session_id"]),
                )
        return self.session(session_id)

    def session(self, session_id: str | None = None) -> dict:
        with self._connect() as db:
            return self._session_public(self._locked(db, session_id, allow_ended=True))

    def _locked(self, db, session_id: str | None, *, allow_ended: bool = False):
        if session_id is None:
            rows = db.execute(
                "SELECT * FROM sessions WHERE ended_at IS NULL AND kind='chat' ORDER BY started_at "
                "DESC"
            ).fetchall()
            if not rows:
                raise ValueError("No open feedback session. Start one with feedback session start.")
            session = rows[0]
        else:
            session = db.execute(
                "SELECT * FROM sessions WHERE session_id=?", (session_id,)
            ).fetchone()
            if session is None:
                raise ValueError("Feedback session not found")
        if not allow_ended and session["ended_at"] is not None:
            raise ValueError("Feedback session is closed")
        return session

    @staticmethod
    def _session_public(session) -> dict:
        return {
            "session_id": session["session_id"],
            "kind": session["kind"],
            "started_at": session["started_at"],
            "ended_at": session["ended_at"],
            "harness_version": session["harness_version"],
            "prompt_version": session["prompt_version"],
            "model": session["model"],
            "transcript_path": session["transcript_path"],
            "transcript_purged_at": session["transcript_purged_at"],
            "turn": session["turn_index"],
            "pending_frustration": bool(session["pending_frustration"]),
            "pending_event_id": session["pending_event_id"],
        }

    def _clean(self, text: str, limit: int) -> tuple[str, int, bool]:
        redacted, count = self.redactor.redact(text)
        clipped, truncated = bound(redacted, limit)
        return clipped, count, truncated

    def note(self, text: str, session_id: str | None = None) -> dict:
        if len(text) > 100_000:
            raise ValueError("Note exceeds 100000 characters")
        with self._connect() as db:
            session = self._locked(db, session_id)
            cleaned, count, truncated = self._clean(text, 4096)
            turn = session["turn_index"] + 1
            prior = db.execute(
                "SELECT COUNT(*) FROM tool_calls WHERE session_id=?", (session["session_id"],)
            ).fetchone()[0]
            previous = []
            for line in self._transcript_lines(session["session_id"]):
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if record.get("type") == "user_line" and record.get("text"):
                    previous.append(record["text"])
            previous = previous[-2:]
            detected = frustration(
                cleaned,
                prior_tool_calls=prior,
                previous_user_lines=previous,
                last_interview_turn=session["last_interview_turn"],
                turn_index=turn,
            )
            seq = self._append(
                session, {"type": "user_line", "turn": turn, "text": cleaned, "redactions": count}
            )
            db.execute(
                "UPDATE sessions SET turn_index=?, next_seq=?, current_user_prompt=?, "
                "pending_frustration=? "
                "WHERE session_id=?",
                (
                    turn,
                    seq + 1,
                    cleaned,
                    cleaned if detected else None,
                    session["session_id"],
                ),
            )
        return {
            "session_id": session["session_id"],
            "turn": turn,
            "interview_required": detected,
            "redactions": count,
            "truncated": truncated,
        }

    def record_call(
        self,
        session_id: str | None = None,
        *,
        tool: str,
        command: str,
        exit_code: int | None = 0,
        stdout: str = "",
        stderr: str = "",
        duration_ms: int = 0,
        outcome: str | None = None,
        tool_use_id: str | None = None,
        analyzer=None,
    ) -> dict:
        if not 1 <= len(tool) <= 128:
            raise ValueError("Tool name must be 1 to 128 characters")
        if len(command) > 100_000 or len(stdout) > 2_000_000 or len(stderr) > 2_000_000:
            raise ValueError("Tool output exceeds the recording limit")
        if duration_ms < 0:
            raise ValueError("Duration must be zero or positive")
        if outcome is None:
            outcome = "ok" if exit_code == 0 else "nonzero"
        if outcome not in {
            "ok",
            "nonzero",
            "timeout",
            "output_limit",
            "session_died",
            "spawn_error",
            "invalid_input",
            "denied",
            "interrupted",
            "trace",
        }:
            raise ValueError("Unknown tool outcome")
        command_text, command_redactions, command_truncated = self._clean(command, 2048)
        stdout_text, stdout_count = self.redactor.redact(stdout)
        stderr_text, stderr_count = self.redactor.redact(stderr)
        redactions = command_redactions + stdout_count + stderr_count
        is_error = outcome not in {"ok", "denied", "trace"}
        head = command_head(command_text)
        fingerprint = None
        error_name = None
        if is_error:
            error_name = error_class(outcome, exit_code, stderr_text)
            fingerprint = fingerprint_id(error_name, head)
        output = hashlib.sha256(normalize(stdout_text + "\n" + stderr_text).encode()).hexdigest()[
            :16
        ]
        shown_stdout = clip_stream(stdout_text)
        shown_stderr = clip_stream(stderr_text)
        with self._connect() as db:
            session = self._locked(db, session_id)
            state = StreakState(
                next_id=session["next_streak_id"],
                open_id=session["open_streak_id"],
                length=session["open_streak_len"],
                reported=bool(session["open_streak_reported"]),
            )
            update = update_streak(
                state,
                is_error=is_error,
                outcome=outcome,
                exit_code=exit_code,
                backstop=self.backstop,
                backstop_n=self.backstop_n,
                immediate=self.immediate,
            )
            reported = _json_set(session["reported_streaks"])
            if update.fire_backstop and update.streak_id is not None:
                reported.add(update.streak_id)
            if fingerprint:
                db.execute(
                    "INSERT INTO fingerprints VALUES (?,?,?,?,?,?,?,?,?) ON "
                    "CONFLICT(fingerprint_id) DO NOTHING",
                    (
                        fingerprint,
                        error_name,
                        head,
                        command_text,
                        bound(stderr_text, 1024)[0],
                        self._now(),
                        "open",
                        None,
                        None,
                    ),
                )
            seq = session["next_seq"]
            cursor = db.execute(
                "INSERT INTO tool_calls (session_id, turn_index, seq, tool_use_id, tool, "
                "command_head, "
                "command, outcome, exit_code, is_error, duration_ms, stdout_bytes, stderr_bytes, "
                "stdout_tail, stderr_tail, output_hash, fingerprint_id, streak_id, ts) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    session["session_id"],
                    session["turn_index"],
                    seq,
                    tool_use_id or _new_id("tool_"),
                    tool,
                    head,
                    command_text,
                    outcome,
                    exit_code,
                    int(is_error),
                    duration_ms,
                    len(stdout_text.encode()),
                    len(stderr_text.encode()),
                    bound(stdout_text, 1024)[0] if is_error else None,
                    bound(stderr_text, 1024)[0] if is_error else None,
                    output,
                    fingerprint,
                    update.streak_id,
                    self._now(),
                ),
            )
            call_id = cursor.lastrowid
            written = self._append(
                session,
                {
                    "type": "tool_exec",
                    "turn": session["turn_index"],
                    "tool_use_id": tool_use_id,
                    "tool": tool,
                    "command": command_text,
                    "outcome": outcome,
                    "exit_code": exit_code,
                    "duration_ms": duration_ms,
                    "stdout": shown_stdout,
                    "stderr": shown_stderr,
                    "stdout_bytes": len(stdout_text.encode()),
                    "stderr_bytes": len(stderr_text.encode()),
                    "fingerprint_id": fingerprint,
                    "redactions": redactions,
                },
            )
            db.execute(
                "UPDATE sessions SET next_seq=?, next_streak_id=?, open_streak_id=?, "
                "open_streak_len=?, "
                "open_streak_reported=?, reported_streaks=? WHERE session_id=?",
                (
                    written + 1,
                    update.state.next_id,
                    update.state.open_id,
                    update.state.length,
                    int(update.state.reported),
                    json.dumps(sorted(reported)),
                    session["session_id"],
                ),
            )
            feedback_id = None
            if update.fire_backstop:
                feedback_id = self._open_event(
                    db,
                    session_id=session["session_id"],
                    trigger="harness_backstop",
                    fingerprint=fingerprint,
                    call_ids=[call_id],
                    redactions=redactions,
                    analyzer=analyzer or self.analyzer,
                    agent_summary="",
                )
            if self.struggle:
                calls = [
                    dict(row)
                    for row in db.execute(
                        "SELECT command, is_error, output_hash, streak_id FROM tool_calls "
                        "WHERE session_id=? AND turn_index=? ORDER BY tool_call_id",
                        (session["session_id"], session["turn_index"]),
                    )
                ]
                for row in calls:
                    row["is_error"] = bool(row["is_error"])
                fired = set(json.loads(session["struggle_fired"] or "[]"))
                kind = struggle_kind(
                    calls,
                    fired=fired,
                    reported_streaks=reported,
                    retry_n=self.retry_n,
                    noprogress_n=self.noprogress_n,
                    undo_n=self.undo_n,
                )
                if kind:
                    fired.add(kind)
                    db.execute(
                        "UPDATE sessions SET struggle_fired=? WHERE session_id=?",
                        (json.dumps(sorted(fired)), session["session_id"]),
                    )
                    feedback_id = self._open_event(
                        db,
                        session_id=session["session_id"],
                        trigger="harness_struggle",
                        struggle_kind=kind,
                        fingerprint=fingerprint,
                        call_ids=[
                            row["tool_call_id"]
                            for row in db.execute(
                                "SELECT tool_call_id FROM tool_calls WHERE session_id=? AND "
                                "turn_index=? "
                                "ORDER BY tool_call_id",
                                (session["session_id"], session["turn_index"]),
                            )
                        ],
                        redactions=redactions,
                        analyzer=analyzer or self.analyzer,
                        agent_summary="",
                    )
        return {
            "session_id": session["session_id"],
            "tool_call_id": call_id,
            "fingerprint_id": fingerprint,
            "streak_id": update.streak_id,
            "backstop": update.fire_backstop,
            "feedback_id": feedback_id,
            "redactions": redactions,
            "truncated": command_truncated,
            "is_error": is_error,
        }

    def record_agency(self, *, tool: str, ok: bool, duration_ms: int, result: dict) -> dict:
        safe = {key: result[key] for key in ("table", "id", "revision", "changed") if key in result}
        session = self.start_session(
            text=AGENCY_HARNESS,
            harness_version="agent-me-agency",
            kind="agency",
            session_id="local-agency",
        )
        return self.record_call(
            session["session_id"],
            tool=tool,
            command=tool,
            exit_code=0 if ok else 1,
            stdout=json.dumps(safe, sort_keys=True),
            stderr="" if ok else "tool_failure_rolled_back",
            duration_ms=duration_ms,
            outcome="ok" if ok else "nonzero",
        )

    def report(
        self,
        summary: str,
        session_id: str | None = None,
        *,
        failed_tool_use_ids: list[str] | None = None,
        analyzer=None,
    ) -> dict:
        cleaned, count, truncated = self._clean(summary, 2048)
        with self._connect() as db:
            session = self._locked(db, session_id)
            reported = _json_set(session["reported_streaks"])
            ids, unresolved = self._resolve_calls(
                db, session["session_id"], failed_tool_use_ids or []
            )
            streaks = (
                {
                    row["streak_id"]
                    for row in db.execute(
                        "SELECT streak_id FROM tool_calls "
                        f"WHERE tool_call_id IN ({','.join('?' * len(ids))})",
                        ids,
                    )
                    if row["streak_id"] is not None
                }
                if ids
                else set()
            )
            if not streaks and session["open_streak_id"] is not None:
                streaks = {session["open_streak_id"]}
            frustration_hit = bool(session["pending_frustration"]) or matches_frustration(cleaned)
            if not frustration_hit and streaks and streaks <= reported:
                return {
                    "recorded": False,
                    "reason": "already recorded for this streak",
                    "session_id": session["session_id"],
                    "feedback_id": session["pending_event_id"],
                }
            trigger = "user_frustration" if frustration_hit else "model"
            fingerprint = self._latest_fingerprint(db, session["session_id"])
            feedback_id = self._open_event(
                db,
                session_id=session["session_id"],
                trigger=trigger,
                frustration_source="model" if frustration_hit else None,
                fingerprint=fingerprint,
                call_ids=ids,
                redactions=count,
                analyzer=None if frustration_hit else (analyzer or self.analyzer),
                agent_summary=cleaned,
                unresolved=unresolved,
                quote=session["pending_frustration"],
            )
            reported.update(streaks)
            db.execute(
                "UPDATE sessions SET reported_streaks=?, pending_event_id=?, "
                "open_streak_reported=? "
                "WHERE session_id=?",
                (
                    json.dumps(sorted(item for item in reported if item is not None)),
                    feedback_id if frustration_hit else None,
                    1 if session["open_streak_id"] is not None else 0,
                    session["session_id"],
                ),
            )
        return {
            "recorded": True,
            "session_id": session["session_id"],
            "feedback_id": feedback_id,
            "trigger": trigger,
            "interview_required": frustration_hit,
            "truncated": truncated,
        }

    def bad(
        self,
        session_id: str | None = None,
        *,
        reason: str = "",
        problem: str | None = None,
        desired: str | None = None,
        skip_problem: bool = False,
        skip_desired: bool = False,
        aborted: bool = False,
        analyzer=None,
    ) -> dict:
        with self._connect() as db:
            session = self._locked(db, session_id)
            activity = db.execute(
                "SELECT COUNT(*) FROM tool_calls WHERE session_id=?", (session["session_id"],)
            ).fetchone()[0]
            if activity == 0 and session["turn_index"] == 0:
                raise ValueError("nothing to report yet")
            cleaned, count, _ = self._clean(reason, 2048) if reason else ("", 0, False)
            feedback_id = self._open_event(
                db,
                session_id=session["session_id"],
                trigger="user_bad",
                fingerprint=self._latest_fingerprint(db, session["session_id"]),
                call_ids=self._turn_call_ids(db, session),
                redactions=count,
                analyzer=None,
                agent_summary=cleaned,
            )
            self._write_interview(
                db,
                session,
                feedback_id,
                problem=None if skip_problem else problem,
                desired=None if skip_desired else desired,
                aborted=aborted,
                analyzer=analyzer or self.analyzer,
            )
        return self.event(feedback_id)

    def interview(
        self,
        session_id: str | None = None,
        *,
        problem: str | None = None,
        desired: str | None = None,
        skip_problem: bool = False,
        skip_desired: bool = False,
        aborted: bool = False,
        analyzer=None,
    ) -> dict:
        with self._connect() as db:
            session = self._locked(db, session_id)
            if session["pending_event_id"]:
                feedback_id = session["pending_event_id"]
            elif session["pending_frustration"]:
                feedback_id = self._open_event(
                    db,
                    session_id=session["session_id"],
                    trigger="user_frustration",
                    frustration_source="harness_heuristic",
                    fingerprint=self._latest_fingerprint(db, session["session_id"]),
                    call_ids=self._turn_call_ids(db, session),
                    redactions=0,
                    analyzer=None,
                    agent_summary="",
                    quote=session["pending_frustration"],
                )
            else:
                raise ValueError("No frustration interview is waiting")
            self._write_interview(
                db,
                session,
                feedback_id,
                problem=None if skip_problem else problem,
                desired=None if skip_desired else desired,
                aborted=aborted,
                analyzer=analyzer or self.analyzer,
            )
            db.execute(
                "UPDATE sessions SET pending_frustration=NULL, pending_event_id=NULL WHERE "
                "session_id=?",
                (session["session_id"],),
            )
        return self.event(feedback_id)

    def _write_interview(
        self, db, session, feedback_id: str, *, problem, desired, aborted, analyzer
    ) -> None:
        event = db.execute("SELECT * FROM events WHERE feedback_id=?", (feedback_id,)).fetchone()
        context = self._context(db, event)
        prefill, prefill_count, _ = self._clean(analyzer.prefill(context), 2048)
        problem_text, problem_count, problem_cut = self._clean(problem or "", 2048)
        desired_text, desired_count, desired_cut = self._clean(desired or "", 2048)
        status = interview_status(
            problem=None if problem is None else problem_text,
            desired=None if desired is None else desired_text,
            aborted=aborted,
        )
        db.execute(
            "INSERT INTO interviews VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(feedback_id) DO UPDATE SET status=excluded.status, "
            "problem_prefill=excluded.problem_prefill, "
            "problem_user=excluded.problem_user, desired_outcome=excluded.desired_outcome, "
            "answered_at=excluded.answered_at",
            (
                feedback_id,
                status,
                prefill,
                problem_text if problem is not None and problem_text else None,
                desired_text if desired is not None and desired_text else None,
                self._now(),
            ),
        )
        seq = self._append(
            db.execute(
                "SELECT * FROM sessions WHERE session_id=?", (session["session_id"],)
            ).fetchone(),
            {
                "type": "interview",
                "feedback_id": feedback_id,
                "status": status,
                "problem_prefill": prefill,
                "problem_user": problem_text if problem is not None else None,
                "desired_outcome": desired_text if desired is not None else None,
            },
        )
        db.execute(
            "UPDATE sessions SET next_seq=?, last_interview_turn=?, pending_frustration=NULL WHERE "
            "session_id=?",
            (seq + 1, session["turn_index"], session["session_id"]),
        )
        db.execute(
            "UPDATE events SET redactions=redactions+?, truncated=? WHERE feedback_id=?",
            (
                prefill_count + problem_count + desired_count,
                int(problem_cut or desired_cut),
                feedback_id,
            ),
        )
        self._diagnose_row(db, feedback_id, analyzer)

    def _open_event(
        self,
        db,
        *,
        session_id: str,
        trigger: str,
        fingerprint: str | None,
        call_ids: list[int],
        redactions: int,
        analyzer,
        agent_summary: str,
        frustration_source: str | None = None,
        struggle_kind: str | None = None,
        unresolved: int = 0,
        quote: str | None = None,
    ) -> str:
        session = db.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone()
        feedback_id = _new_id("fb_")
        seq = self._append(
            session,
            {
                "type": "feedback_event",
                "feedback_id": feedback_id,
                "trigger": trigger,
                "turn_start": session["turn_index"],
                "turn_end": session["turn_index"],
            },
        )
        db.execute(
            "INSERT INTO events (feedback_id, ts, session_id, turn_start, turn_end, seq_start, "
            "seq_end, "
            "trigger, frustration_source, struggle_kind, user_prompt, frustration_quote, "
            "agent_summary, "
            "primary_fingerprint, diagnosis_status, redactions, unresolved_ids) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                feedback_id,
                self._now(),
                session_id,
                session["turn_index"],
                session["turn_index"],
                max(seq - 1, 1),
                seq,
                trigger,
                frustration_source,
                struggle_kind,
                session["current_user_prompt"],
                quote,
                agent_summary,
                fingerprint,
                "pending",
                redactions,
                unresolved,
            ),
        )
        for position, call_id in enumerate(call_ids):
            failed = db.execute(
                "SELECT is_error FROM tool_calls WHERE tool_call_id=?", (call_id,)
            ).fetchone()
            role = "failing" if failed and failed["is_error"] else "preceding"
            db.execute(
                "INSERT INTO event_tool_calls VALUES (?,?,?,?)",
                (feedback_id, call_id, role, position),
            )
        db.execute("UPDATE sessions SET next_seq=? WHERE session_id=?", (seq + 1, session_id))
        if analyzer is not None:
            self._diagnose_row(db, feedback_id, analyzer)
        return feedback_id

    def _context(self, db, event) -> dict:
        call = db.execute(
            "SELECT * FROM tool_calls t JOIN event_tool_calls e ON e.tool_call_id=t.tool_call_id "
            "WHERE e.feedback_id=? ORDER BY e.position DESC LIMIT 1",
            (event["feedback_id"],),
        ).fetchone()
        fingerprint = None
        if event["primary_fingerprint"]:
            fingerprint = db.execute(
                "SELECT * FROM fingerprints WHERE fingerprint_id=?", (event["primary_fingerprint"],)
            ).fetchone()
        return {
            "trigger": event["trigger"],
            "command": call["command"] if call else "",
            "command_head": call["command_head"] if call else "",
            "tool": call["tool"] if call else "",
            "exit_code": call["exit_code"] if call else None,
            "stderr": call["stderr_tail"] if call else "",
            "stdout": call["stdout_tail"] if call else "",
            "error_class": fingerprint["error_class"] if fingerprint else "",
            "agent_summary": event["agent_summary"] or "",
            "frustration_quote": event["frustration_quote"] or "",
            "user_prompt": event["user_prompt"] or "",
        }

    def _diagnose_row(self, db, feedback_id: str, analyzer) -> None:
        event = db.execute("SELECT * FROM events WHERE feedback_id=?", (feedback_id,)).fetchone()
        try:
            payload = analyzer.diagnose(self._context(db, event))
        except Exception:
            db.execute(
                "UPDATE events SET diagnosis_status=? WHERE feedback_id=?",
                ("api_error", feedback_id),
            )
            return
        if not valid_diagnosis(payload):
            db.execute(
                "UPDATE events SET diagnosis_status=?, diagnosis_json=? WHERE feedback_id=?",
                ("schema_invalid", json.dumps(payload, ensure_ascii=False), feedback_id),
            )
            return
        stored = {**payload, "analyzer": analyzer.name}
        db.execute(
            "UPDATE events SET diagnosis_status=?, diagnosis_json=? WHERE feedback_id=?",
            ("ok", json.dumps(stored, ensure_ascii=False), feedback_id),
        )
        session = db.execute(
            "SELECT * FROM sessions WHERE session_id=?", (event["session_id"],)
        ).fetchone()
        seq = self._append(
            session, {"type": "diagnosis", "feedback_id": feedback_id, "diagnosis": stored}
        )
        db.execute(
            "UPDATE sessions SET next_seq=? WHERE session_id=?", (seq + 1, event["session_id"])
        )

    def diagnose(self, event_id: str | None = None, analyzer=None) -> list[dict]:
        analyzer = analyzer or self.analyzer
        with self._connect() as db:
            if event_id:
                ids = [event_id]
            else:
                ids = [
                    row["feedback_id"]
                    for row in db.execute(
                        "SELECT feedback_id FROM events WHERE diagnosis_status='pending'"
                    )
                ]
            for item in ids:
                if not db.execute("SELECT 1 FROM events WHERE feedback_id=?", (item,)).fetchone():
                    raise ValueError("Feedback event not found")
                self._diagnose_row(db, item, analyzer)
        return [self.event(item) for item in ids]

    def event(self, feedback_id: str) -> dict:
        rows = [row for row in self.export_events() if row["feedback_id"] == feedback_id]
        if not rows:
            raise ValueError("Feedback event not found")
        return rows[0]

    def events(self) -> list[dict]:
        return self.export_events()

    def calls(self, limit: int = 50) -> list[dict]:
        if not 1 <= limit <= 500:
            raise ValueError("Call limit must be between 1 and 500")
        with self._connect() as db:
            return [
                {
                    "tool_call_id": row["tool_call_id"],
                    "session_id": row["session_id"],
                    "tool": row["tool"],
                    "command_head": row["command_head"],
                    "outcome": row["outcome"],
                    "exit_code": row["exit_code"],
                    "is_error": bool(row["is_error"]),
                    "duration_ms": row["duration_ms"],
                    "fingerprint_id": row["fingerprint_id"],
                    "streak_id": row["streak_id"],
                    "ts": row["ts"],
                }
                for row in db.execute(
                    "SELECT * FROM tool_calls ORDER BY tool_call_id DESC LIMIT ?", (limit,)
                )
            ]

    def _resolve_calls(self, db, session_id: str, tool_use_ids: list[str]) -> tuple[list[int], int]:
        found = []
        unresolved = 0
        for tool_use_id in tool_use_ids:
            row = db.execute(
                "SELECT tool_call_id FROM tool_calls WHERE session_id=? AND tool_use_id=?",
                (session_id, tool_use_id),
            ).fetchone()
            if row:
                found.append(row["tool_call_id"])
            else:
                unresolved += 1
        return found, unresolved

    def _latest_fingerprint(self, db, session_id: str) -> str | None:
        row = db.execute(
            "SELECT fingerprint_id FROM tool_calls WHERE session_id=? AND fingerprint_id IS NOT "
            "NULL "
            "ORDER BY tool_call_id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return row["fingerprint_id"] if row else None

    def _turn_call_ids(self, db, session) -> list[int]:
        return [
            row["tool_call_id"]
            for row in db.execute(
                "SELECT tool_call_id FROM tool_calls WHERE session_id=? AND turn_index=? ORDER BY "
                "tool_call_id",
                (session["session_id"], session["turn_index"]),
            )
        ]

    def _transcript_lines(self, session_id: str) -> list[str]:
        path = self._transcript(session_id)
        if not path.exists():
            return []
        text = path.read_text(encoding="utf-8", errors="replace")
        if text and not text.endswith("\n"):
            text = text.rsplit("\n", 1)[0]
        return [line for line in text.splitlines() if line]

    def export_events(self, *, since: str | None = None) -> list[dict]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT e.*, s.harness_version, s.prompt_version, s.model, s.transcript_purged_at, "
                "i.status AS interview_status, i.problem_prefill, i.problem_user, "
                "i.desired_outcome "
                "FROM events e JOIN sessions s ON s.session_id=e.session_id "
                "LEFT JOIN interviews i ON i.feedback_id=e.feedback_id ORDER BY e.ts, e.feedback_id"
            ).fetchall()
            exported = []
            for row in rows:
                if since and row["ts"] < since:
                    continue
                call = db.execute(
                    "SELECT t.* FROM event_tool_calls link JOIN tool_calls t ON "
                    "t.tool_call_id=link.tool_call_id "
                    "WHERE link.feedback_id=? ORDER BY link.position DESC LIMIT 1",
                    (row["feedback_id"],),
                ).fetchone()
                count = 0
                if row["primary_fingerprint"]:
                    count = db.execute(
                        "SELECT COUNT(*) FROM tool_calls WHERE fingerprint_id=?",
                        (row["primary_fingerprint"],),
                    ).fetchone()[0]
                diagnosis = json.loads(row["diagnosis_json"]) if row["diagnosis_json"] else None
                exported.append(
                    {
                        **{key: row[key] for key in row.keys()},
                        "diagnosis": diagnosis,
                        "fingerprint_count": count,
                        "command_head": call["command_head"] if call else "",
                        "exit_code": call["exit_code"] if call else None,
                        "outcome": call["outcome"] if call else "",
                        "stderr_tail": call["stderr_tail"] if call else "",
                        "stdout_tail": call["stdout_tail"] if call else "",
                        "transcript_available": row["transcript_purged_at"] is None
                        and self._transcript(row["session_id"]).exists(),
                    }
                )
            return exported

    def metrics(self) -> list[dict]:
        with self._connect() as db:
            calls = [
                dict(row)
                for row in db.execute(
                    "SELECT s.prompt_version, s.harness_version, t.session_id, t.is_error, "
                    "t.outcome, t.exit_code, t.streak_id "
                    "FROM tool_calls t JOIN sessions s ON s.session_id=t.session_id "
                    "WHERE s.kind IN ('chat','agency','trace') AND t.outcome NOT IN "
                    "('denied','trace')"
                )
            ]
            events = [
                dict(row)
                for row in db.execute(
                    "SELECT s.prompt_version, s.harness_version, e.trigger, i.status AS "
                    "interview_status "
                    "FROM events e JOIN sessions s ON s.session_id=e.session_id "
                    "LEFT JOIN interviews i ON i.feedback_id=e.feedback_id "
                    "WHERE s.kind IN ('chat','agency','trace')"
                )
            ]
        for row in calls:
            row["is_error"] = bool(row["is_error"])
        return summarize(calls, events)

    def fingerprints(self, status: str | None = None) -> list[dict]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT f.*, COUNT(t.tool_call_id) AS count FROM fingerprints f "
                "LEFT JOIN tool_calls t ON t.fingerprint_id=f.fingerprint_id "
                "GROUP BY f.fingerprint_id ORDER BY count DESC, f.first_seen"
            ).fetchall()
        return [
            {**dict(row), "regression": self._regressed(row)}
            for row in rows
            if status in (None, "all", row["status"])
        ]

    def _regressed(self, row) -> bool:
        if row["status"] != "resolved" or not row["status_changed_at"]:
            return False
        with self._connect() as db:
            found = db.execute(
                "SELECT 1 FROM tool_calls WHERE fingerprint_id=? AND ts>?",
                (row["fingerprint_id"], row["status_changed_at"]),
            ).fetchone()
        return found is not None

    def set_fingerprint_status(
        self, fingerprint_id: str, status: str, note: str | None = None
    ) -> dict:
        if status not in {"open", "resolved", "ignored"}:
            raise ValueError("Fingerprint status must be open, resolved, or ignored")
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM fingerprints WHERE fingerprint_id=?", (fingerprint_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Fingerprint not found")
            db.execute(
                "UPDATE fingerprints SET status=?, note=?, status_changed_at=? WHERE "
                "fingerprint_id=?",
                (status, note, self._now(), fingerprint_id),
            )
        return next(
            item
            for item in self.fingerprints(status="all")
            if item["fingerprint_id"] == fingerprint_id
        )

    def analyze(self, *, min_count: int = 1, limit: int = 5) -> dict:
        index = {row["fingerprint_id"]: row for row in self.fingerprints(status="all")}
        events = self.export_events()
        draft = proposals(events, index, min_count=min_count, limit=limit)
        covered = {
            event.get("primary_fingerprint")
            for event in events
            if event["diagnosis_status"] == "ok"
        }
        recurring = recurring_groups(self._recurring_failures(), self.analyzer, covered=covered)
        groups = sorted(
            draft["groups"] + recurring, key=lambda group: group["weight"], reverse=True
        )
        saved = []
        with self._connect() as db:
            for group in groups[:limit]:
                existing = db.execute(
                    "SELECT * FROM improvements WHERE fingerprint_id IS ? AND prompt_version=? "
                    "AND status IN ('proposed','approved') ORDER BY created_at DESC LIMIT 1",
                    (group["fingerprint_id"], group["prompt_version"]),
                ).fetchone()
                if existing:
                    saved.append(self._improvement_public(existing))
                    continue
                improvement_id = _new_id("imp_")
                db.execute(
                    "INSERT INTO improvements VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        improvement_id,
                        self._now(),
                        "proposed",
                        group["fingerprint_id"],
                        group["root_cause"],
                        group["proposed_edit"],
                        group["rationale"],
                        group["predicted_outcome"],
                        None,
                        group["harness_version"],
                        group["prompt_version"],
                        json.dumps(group["provenance"], ensure_ascii=False),
                    ),
                )
                saved.append(
                    self._improvement_public(
                        db.execute(
                            "SELECT * FROM improvements WHERE improvement_id=?", (improvement_id,)
                        ).fetchone()
                    )
                )
        return {
            "skipped_diagnoses": draft["skipped_diagnoses"],
            "improvements": saved,
            "metrics": self.metrics(),
        }

    def _recurring_failures(self) -> list[dict]:
        """Open failure fingerprints with their call and session counts and latest call."""
        with self._connect() as db:
            counted = db.execute(
                "SELECT t.fingerprint_id, COUNT(*) AS calls, "
                "COUNT(DISTINCT t.session_id) AS sessions, "
                "GROUP_CONCAT(t.tool_call_id) AS call_ids, MAX(t.tool_call_id) AS latest "
                "FROM tool_calls t JOIN sessions s ON s.session_id=t.session_id "
                "JOIN fingerprints f ON f.fingerprint_id=t.fingerprint_id "
                "WHERE t.is_error=1 AND s.kind IN ('chat','agency','trace') "
                "AND f.status='open' GROUP BY t.fingerprint_id"
            ).fetchall()
            rows = []
            for row in counted:
                call = db.execute(
                    "SELECT t.*, s.prompt_version, s.harness_version, f.error_class "
                    "FROM tool_calls t JOIN sessions s ON s.session_id=t.session_id "
                    "JOIN fingerprints f ON f.fingerprint_id=t.fingerprint_id "
                    "WHERE t.tool_call_id=?",
                    (row["latest"],),
                ).fetchone()
                rows.append(
                    {
                        "fingerprint_id": row["fingerprint_id"],
                        "calls": row["calls"],
                        "sessions": row["sessions"],
                        "call_ids": [int(item) for item in row["call_ids"].split(",")][-20:],
                        "prompt_version": call["prompt_version"],
                        "harness_version": call["harness_version"],
                        "context": {
                            "trigger": "recurring",
                            "command": call["command"],
                            "command_head": call["command_head"],
                            "tool": call["tool"],
                            "exit_code": call["exit_code"],
                            "stderr": call["stderr_tail"],
                            "stdout": call["stdout_tail"],
                            "error_class": call["error_class"],
                            "agent_summary": "",
                        },
                    }
                )
        return rows

    def _observe(self, db, improvement_id: str, outcome: dict) -> None:
        row = db.execute(
            "SELECT * FROM improvements WHERE improvement_id=?", (improvement_id,)
        ).fetchone()
        if row is None:
            raise ValueError("Improvement not found")
        if row["status"] == "rejected":
            raise ValueError("A rejected improvement does not receive an observation")
        status = "observed" if row["status"] in {"approved", "observed"} else row["status"]
        db.execute(
            "UPDATE improvements SET observed_outcome=?, status=? WHERE improvement_id=?",
            (json.dumps(outcome, ensure_ascii=False), status, improvement_id),
        )

    def observe_improvement(self, improvement_id: str, outcome: dict) -> None:
        with self._connect() as db:
            self._observe(db, improvement_id, outcome)

    def improvement_fingerprint(self, improvement_id: str) -> str | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT fingerprint_id, status FROM improvements WHERE improvement_id=?",
                (improvement_id,),
            ).fetchone()
        if row is None:
            raise ValueError("Improvement not found")
        if row["status"] == "rejected":
            raise ValueError("A rejected improvement does not receive an observation")
        return row["fingerprint_id"]

    def trial_counts(self, session_ids: list[str], fingerprint: str | None) -> dict:
        """Calls, failures and failure streaks in trial sessions, and where a fingerprint recurs."""
        if not session_ids:
            return {"calls": 0, "errors": 0, "streaks": 0, "fingerprint_sessions": 0}
        marks = ",".join("?" for _ in session_ids)
        with self._connect() as db:
            row = db.execute(
                "SELECT COUNT(*) AS calls, COALESCE(SUM(is_error), 0) AS errors, "
                "COUNT(DISTINCT CASE WHEN streak_id IS NOT NULL "
                "THEN session_id || ':' || streak_id END) AS streaks, "
                "COUNT(DISTINCT CASE WHEN fingerprint_id IS ? AND fingerprint_id IS NOT NULL "
                "THEN session_id END) AS fingerprint_sessions "
                "FROM tool_calls WHERE outcome NOT IN ('denied','trace') "
                f"AND session_id IN ({marks})",
                (fingerprint, *session_ids),
            ).fetchone()
        return dict(row)

    def versions(self) -> list[dict]:
        """Each prompt version with its instruction files and how many sessions used it."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT p.prompt_version, p.harness_version, p.created_at, p.texts_json, "
                "COUNT(s.session_id) AS sessions FROM prompt_versions p "
                "LEFT JOIN sessions s ON s.prompt_version=p.prompt_version "
                "GROUP BY p.prompt_version ORDER BY p.created_at"
            ).fetchall()
        return [
            {
                "prompt_version": row["prompt_version"],
                "harness_version": row["harness_version"],
                # When agent-me first stored this version: the import date for imported sessions.
                "first_recorded": row["created_at"],
                "sessions": row["sessions"],
                "files": re.findall(r"(?m)^# (\S+\.md)$", json.loads(row["texts_json"])["prompt"]),
            }
            for row in rows
        ]

    def version_text(self, prompt_version: str) -> str:
        with self._connect() as db:
            row = db.execute(
                "SELECT texts_json FROM prompt_versions WHERE prompt_version=?", (prompt_version,)
            ).fetchone()
        if row is None:
            raise ValueError("Prompt version not found")
        return json.loads(row["texts_json"])["prompt"]

    def improvements(self) -> list[dict]:
        with self._connect() as db:
            return [
                self._improvement_public(row)
                for row in db.execute("SELECT * FROM improvements ORDER BY created_at DESC")
            ]

    def review_improvement(self, improvement_id: str, decision: str) -> dict:
        if decision not in {"approved", "rejected"}:
            raise ValueError("Review decision must be approved or rejected")
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM improvements WHERE improvement_id=?", (improvement_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Improvement not found")
            if row["status"] != "proposed":
                raise ValueError("Only a proposed improvement can be approved or rejected")
            db.execute(
                "UPDATE improvements SET status=? WHERE improvement_id=?",
                (decision, improvement_id),
            )
        return next(
            item for item in self.improvements() if item["improvement_id"] == improvement_id
        )

    @staticmethod
    def _improvement_public(row) -> dict:
        return {
            "improvement_id": row["improvement_id"],
            "created_at": row["created_at"],
            "status": row["status"],
            "fingerprint_id": row["fingerprint_id"],
            "root_cause": row["root_cause"],
            "proposed_edit": row["proposed_edit"],
            "rationale": row["rationale"],
            "predicted_outcome": row["predicted_outcome"],
            "observed_outcome": row["observed_outcome"],
            "harness_version": row["harness_version"],
            "prompt_version": row["prompt_version"],
            "provenance": json.loads(row["provenance_json"]),
        }

    def replay(
        self,
        candidate: dict,
        baseline: dict | None = None,
        *,
        cases: str = "desired-outcome",
        improvement_id: str | None = None,
    ) -> dict:
        selected = []
        for event in self.export_events():
            desired = (event.get("desired_outcome") or "").strip()
            if cases == "desired-outcome" and not desired:
                continue
            if cases not in {"desired-outcome", "all"}:
                raise ValueError("Cases must be desired-outcome or all")
            stdout, stderr, exit_code, is_error = self._case_output(event)
            selected.append(
                {
                    "feedback_id": event["feedback_id"],
                    "desired_outcome": desired,
                    "fingerprint_id": event.get("primary_fingerprint"),
                    "stdout": stdout,
                    "stderr": stderr,
                    "exit_code": exit_code,
                    "is_error": is_error,
                    "transcript_available": event["transcript_available"],
                    "prompt_version": event["prompt_version"],
                }
            )
        report = replay_report(selected, candidate, baseline)
        version = prompt_version(candidate.get("prompt") or "")
        base_version = prompt_version(baseline["prompt"]) if baseline else None
        with self._connect() as db:
            self._touch_version(db, candidate.get("prompt") or "", "replay-candidate")
            run_id = _new_id("run_")
            db.execute(
                "INSERT INTO replay_runs VALUES (?,?,?,?,?,?)",
                (
                    run_id,
                    "replay",
                    self._now(),
                    version,
                    base_version,
                    json.dumps(
                        {key: value for key, value in report.items() if key != "results"},
                        ensure_ascii=False,
                    ),
                ),
            )
            for row in report["results"]:
                db.execute(
                    "INSERT INTO replay_results (run_id, case_ref, arm, recurred, completed, "
                    "check_passed, "
                    "grader_verdict, sandbox_limited) VALUES (?,?,?,?,?,?,?,?)",
                    (
                        run_id,
                        row["case_ref"],
                        row["arm"],
                        row["recurred"],
                        row["completed"],
                        row["check_passed"],
                        row["grader_verdict"],
                        row["sandbox_limited"],
                    ),
                )
            if improvement_id:
                self._observe(db, improvement_id, report["summary"])
        report["run_id"] = run_id
        report["candidate_prompt_version"] = version
        return report

    def _case_output(self, event: dict) -> tuple[str, str, int | None, bool]:
        stdout = event.get("stdout_tail") or ""
        stderr = event.get("stderr_tail") or ""
        if event.get("transcript_available"):
            for line in self._transcript_lines(event["session_id"]):
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if record.get("type") == "tool_exec" and record.get("fingerprint_id") == event.get(
                    "primary_fingerprint"
                ):
                    stdout = record.get("stdout") or stdout
                    stderr = record.get("stderr") or stderr
        is_error = event.get("outcome") not in {"ok", "denied", "trace", ""}
        return stdout, stderr, event.get("exit_code"), is_error

    def write_export(self, fmt: str, path: str | None = None, *, since: str | None = None) -> dict:
        events = self.export_events(since=since)
        counts = {"events": len(events)}
        if fmt in {"repairs", "corrections"}:
            if fmt == "repairs":
                pairs = repair_pairs(self._ordered_calls(since=since), self.redactor)
            else:
                pairs = corrections(self._correction_rows(since=since), self.redactor)
            body = "".join(
                json.dumps(pair, ensure_ascii=False, sort_keys=True) + "\n" for pair in pairs
            )
            name = f"{fmt}.jsonl"
            counts = {"pairs": len(pairs)}
        elif fmt == "csv":
            body = to_csv(events, self.redactor)
            name = "feedback.csv"
        elif fmt == "pairs":
            body = preference_pairs(events, self.redactor)
            name = "pairs.jsonl"
        elif fmt == "jsonl":
            body = to_jsonl(events, self.redactor)
            name = "feedback.jsonl"
        else:
            raise ValueError("Export format must be jsonl, csv, pairs, repairs, or corrections")
        target = Path(path) if path else self.root / name
        if target.is_symlink():
            raise ValueError("Export path must not be a symbolic link")
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(descriptor, body.encode())
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        target.chmod(0o600)
        return {"format": fmt, "path": str(target), **counts}

    def _correction_rows(self, *, since: str | None = None) -> list[dict]:
        rows = []
        with self._connect() as db:
            complaints = db.execute(
                "SELECT e.feedback_id, e.session_id, e.turn_start, e.frustration_quote, "
                "s.prompt_version, s.turn_index AS last_turn, i.desired_outcome "
                "FROM events e JOIN sessions s ON s.session_id=e.session_id "
                "LEFT JOIN interviews i ON i.feedback_id=e.feedback_id "
                "WHERE e.trigger='user_frustration' AND e.frustration_quote IS NOT NULL "
                "AND s.kind IN ('chat','agency','trace') AND (? IS NULL OR e.ts>=?) "
                "ORDER BY e.ts, e.feedback_id",
                (since, since),
            ).fetchall()
            turns = {(row["session_id"], row["turn_start"]) for row in complaints}

            def calls(session_id: str, turn: int) -> list[dict]:
                return [
                    dict(call)
                    for call in db.execute(
                        "SELECT tool, command, outcome, exit_code, stderr_tail FROM tool_calls "
                        "WHERE session_id=? AND turn_index=? ORDER BY seq",
                        (session_id, turn),
                    )
                ]

            for row in complaints:
                session, turn = row["session_id"], row["turn_start"]
                accepted = None
                if turn < row["last_turn"]:
                    accepted = (session, turn + 1) not in turns
                rows.append(
                    {
                        "feedback_id": row["feedback_id"],
                        "quote": row["frustration_quote"],
                        "before": calls(session, turn - 1),
                        "after": calls(session, turn),
                        "accepted": accepted,
                        "desired_outcome": row["desired_outcome"],
                        "prompt_version": row["prompt_version"],
                    }
                )
        return rows

    def _ordered_calls(self, *, since: str | None = None) -> list[dict]:
        with self._connect() as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT t.session_id, t.seq, t.tool, t.command, t.command_head, t.is_error, "
                    "t.outcome, t.exit_code, t.stderr_tail, t.stdout_tail, t.fingerprint_id, "
                    "s.prompt_version FROM tool_calls t "
                    "JOIN sessions s ON s.session_id=t.session_id "
                    "WHERE s.kind IN ('chat','agency','trace') AND (? IS NULL OR t.ts>=?) "
                    "ORDER BY t.session_id, t.seq",
                    (since, since),
                )
            ]

    def gc(
        self, *, as_of: str | None = None, retention_days: int = 30, feedback_days: int = 365
    ) -> dict:
        moment = datetime.fromisoformat(as_of) if as_of else self.clock()
        if moment.tzinfo is None:
            raise ValueError("Retention time must be timezone-aware")
        moment = moment.astimezone(UTC)
        purged = []
        with self._connect() as db:
            for session in db.execute("SELECT * FROM sessions"):
                if session["transcript_purged_at"]:
                    continue
                started = datetime.fromisoformat(
                    session["imported_at"] or session["started_at"]
                ).astimezone(UTC)
                age = (moment - started).days
                cited = db.execute(
                    "SELECT 1 FROM events WHERE session_id=?", (session["session_id"],)
                ).fetchone()
                if session["kind"] in {"replay", "eval"} or not cited:
                    limit = retention_days
                else:
                    limit = feedback_days
                if age >= limit:
                    path = self._transcript(session["session_id"])
                    if path.exists() and not path.is_symlink():
                        path.unlink()
                    db.execute(
                        "UPDATE sessions SET transcript_purged_at=? WHERE session_id=?",
                        (moment.isoformat(), session["session_id"]),
                    )
                    purged.append(session["session_id"])
        return {"purged": purged}

    def ingest_trace(self, pack: dict) -> dict:
        from ..trace_pack import validate_pack

        pack = validate_pack(pack, 25 * 1024 * 1024, allow_personal=True)
        session_id = "tr_" + hashlib.sha256(pack["id"].encode()).hexdigest()[:16]
        with self._connect() as db:
            if db.execute("SELECT 1 FROM sessions WHERE session_id=?", (session_id,)).fetchone():
                return {"ingested": False, "session_id": session_id, "reason": "already imported"}
        self.start_session(
            kind="trace", session_id=session_id, model=pack["schema"], text=DEFAULT_HARNESS
        )
        calls = 0
        frustrations = 0
        # A tool call and its result arrive as two events; the call names the tool and holds
        # the command, the result holds the outcome. A v2 pack gives both the same call_id.
        # A v1 pack has none, so calls are paired first-in, first-out, which misattributes
        # results of parallel calls that come back out of order.
        pending: deque[tuple[str, str | None]] = deque()
        by_id: dict[str, tuple[str, str | None]] = {}
        for event in pack["events"]:
            content = event["content"]
            call_id = event.get("call_id")
            if event["role"] in {"user", "human"}:
                noted = self.note(content, session_id)
                frustrations += int(noted["interview_required"])
            elif event["kind"] == "tool_call":
                called = (event.get("tool_name") or "tool", called_command(content))
                if call_id:
                    by_id[call_id] = called
                else:
                    pending.append(called)
            elif event["role"] == "tool" or event.get("tool_name"):
                if call_id and call_id in by_id:
                    tool, called = by_id.pop(call_id)
                elif pending:
                    tool, called = pending.popleft()
                else:
                    tool, called = event.get("tool_name") or "tool", None
                command, exit_code, outcome, stdout, stderr = read_tool_result(
                    content, claude=event["source"] == "claude-code"
                )
                self.record_call(
                    session_id,
                    tool=tool,
                    command=command or called or tool,
                    exit_code=exit_code,
                    stdout=stdout,
                    stderr=stderr,
                    outcome=outcome,
                )
                calls += 1
        return {
            "ingested": True,
            "session_id": session_id,
            "calls": calls,
            "frustration_lines": frustrations,
        }

    def ingest_claude(self, path: Path, *, kind: str = "trace") -> dict:
        """Import one finished Claude Code session file. A session already imported is skipped."""
        from . import claude

        return self._ingest_session(path, claude, prefix="cc_", agent="claude-code", kind=kind)

    def ingest_codex(self, path: Path, *, kind: str = "trace") -> dict:
        """Import one finished Codex rollout file. A session already imported is skipped."""
        from . import codex

        return self._ingest_session(path, codex, prefix="cx_", agent="codex", kind=kind)

    def _ingest_session(
        self, path: Path, reader, *, prefix: str, agent: str, kind: str = "trace"
    ) -> dict:
        from .claude import ToolCall

        info = reader.session_info(path)
        session_id = prefix + hashlib.sha256(info.session_id.encode()).hexdigest()[:16]
        with self._connect() as db:
            if db.execute("SELECT 1 FROM sessions WHERE session_id=?", (session_id,)).fetchone():
                return {"ingested": False, "session_id": session_id, "reason": "already imported"}
        # The prompt version is the instruction files the agent loaded (CLAUDE.md, AGENTS.md),
        # redacted, so metrics compare your instruction edits. Without them, it falls back to
        # the agent's version.
        harness = f"{agent} {info.version}"
        text = self.redactor.redact(info.instructions)[0] if info.instructions else harness
        imported_at = self._now()
        calls = errors = complaints = inherited = 0
        try:
            # Rows carry the time the session file recorded, not the time of the import.
            self._event_time = info.started
            self.start_session(
                kind=kind,
                session_id=session_id,
                model=info.model,
                text=text,
                harness_version=harness,
                imported_at=imported_at,
            )
            # A resumed or forked session file starts with a copy of its parent's history.
            # Leading calls already imported from another session (Claude Code and Codex call
            # ids are unique) are skipped, with the lines the person typed before them, so
            # the copy is not counted twice.
            copied = self._imported_call_ids(prefix)
            in_copy = bool(copied)
            waiting: list[str] = []
            for item in reader.read_session(path):
                self._event_time = item.at or self._event_time
                if not isinstance(item, ToolCall):
                    waiting.append(item.text)
                    continue
                if in_copy and item.tool_use_id in copied:
                    inherited += 1
                    waiting.clear()
                    continue
                in_copy = False
                complaints += self._note_lines(session_id, waiting)
                recorded = self.record_call(
                    session_id,
                    tool=item.tool,
                    command=item.command,
                    exit_code=item.exit_code,
                    stdout=item.stdout,
                    stderr=item.stderr,
                    duration_ms=item.duration_ms,
                    outcome=item.outcome,
                    tool_use_id=item.tool_use_id,
                )
                calls += 1
                errors += int(recorded["is_error"])
            complaints += self._note_lines(session_id, waiting)
            self.end_session(session_id)
        finally:
            self._event_time = None
        return {
            "ingested": True,
            "session_id": session_id,
            "file": path.name,
            "calls": calls,
            "errors": errors,
            "frustration_lines": complaints,
            "inherited_calls": inherited,
        }

    def _imported_call_ids(self, prefix: str) -> set[str]:
        with self._connect() as db:
            return {
                row[0]
                for row in db.execute(
                    "SELECT tool_use_id FROM tool_calls WHERE substr(session_id, 1, ?)=?",
                    (len(prefix), prefix),
                )
            }

    def _note_lines(self, session_id: str, lines: list[str]) -> int:
        """Record the person's lines; return how many were complaints."""
        complaints = 0
        for text in lines:
            if self.note(text, session_id)["interview_required"]:
                self._record_complaint(session_id)
                complaints += 1
        lines.clear()
        return complaints

    def _record_complaint(self, session_id: str) -> None:
        """Keep a complaint typed in an imported session as a feedback event.

        Nobody can be interviewed about a finished session, so the event links the calls of
        the turn the person complained about; `export --format corrections` pairs them with
        what the agent did next.
        """
        with self._connect() as db:
            session = self._locked(db, session_id)
            previous = [
                row["tool_call_id"]
                for row in db.execute(
                    "SELECT tool_call_id FROM tool_calls WHERE session_id=? AND turn_index=? "
                    "ORDER BY tool_call_id",
                    (session_id, session["turn_index"] - 1),
                )
            ]
            self._open_event(
                db,
                session_id=session_id,
                trigger="user_frustration",
                frustration_source="imported",
                fingerprint=self._latest_fingerprint(db, session_id),
                call_ids=previous,
                redactions=0,
                analyzer=None,
                agent_summary="",
                quote=session["pending_frustration"],
            )
            db.execute(
                "UPDATE sessions SET pending_frustration=NULL WHERE session_id=?", (session_id,)
            )

    def validate(self) -> dict:
        return validate_tasks()

    def gate(self, harness: dict, *, baseline: str | None = None) -> dict:
        return gate(harness, baseline_path=Path(baseline) if baseline else None)

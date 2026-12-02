import hashlib
import json
import os
import stat
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.agency import Agency
from app.agency_models import PermissionInput, ToolInvocation
from app.agent_cli import main
from app.feedback.detect import StreakState, frustration, update_streak
from app.feedback.diagnose import FileAnalyzer, OfflineAnalyzer, valid_diagnosis
from app.feedback.export import guard, unguard
from app.feedback.fingerprint import command_head, error_class, fingerprint_id, normalize
from app.feedback.metrics import summarize
from app.feedback.redact import Redactor
from app.feedback.replay import load_tasks
from app.feedback.store import FeedbackLog
from app.feedback.trial import plan as trial_plan
from app.feedback.trial import run_trial
from app.memory import Store
from app.owner_control import OwnerControl
from app.owner_models import WorkspacePurge
from app.trace_pack import canonical


def secret(prefix, size):
    return prefix + ("a" * size)


def pem():
    begin = "-----BEGIN " + "RSA PRIVATE KEY-----"
    end = "-----END " + "RSA PRIVATE KEY-----"
    return f"{begin}\nQUJD\n{end}"


def log(tmp_path, **kwargs):
    kwargs.setdefault("environ", {})
    return FeedbackLog(tmp_path, **kwargs)


def test_redaction_is_idempotent_and_covers_literals_patterns_and_json():
    token = secret("sk-", 24)
    github = secret("ghp_", 36)
    redactor = Redactor({"API_TOKEN": "super-secret-value"})
    raw = " ".join(
        [
            "super-secret-value",
            token,
            github,
            pem(),
            "Bearer abcdefghijklmnop",
            "https://user:hunter2@example.test/db",
            "password=hunter2",
            "/Users/ada/project",
            "ada@example.test",
            json.dumps({"password": "nested-secret", "keep": "visible"}),
        ]
    )
    cleaned, count = redactor.redact(raw)
    assert count >= 8
    for hidden in (token, github, "super-secret-value", "hunter2", "nested-secret", "ada@", "QUJD"):
        assert hidden not in cleaned
    assert "visible" in cleaned
    assert "$HOME" in cleaned
    assert redactor.redact(cleaned) == (cleaned, 0)


def test_fingerprints_ignore_paths_numbers_and_wrappers():
    assert command_head("cd /tmp && sudo cargo build --release") == "cargo build"
    assert command_head("FOO=bar git push origin") == "git push"
    assert command_head('nix-shell --run "npm test"') == "npm test"
    left = error_class("nonzero", 126, "permission denied: /home/x/a.sh")
    right = error_class("nonzero", 126, "permission denied: /home/y/b.sh")
    assert left == right
    assert fingerprint_id(left, "bash script") == fingerprint_id(right, "bash script")
    assert normalize("Error 12 at /tmp/a") == normalize("Error 99 at /var/b")
    assert normalize(normalize("Error 12 at /tmp/a")) == normalize("Error 12 at /tmp/a")


def test_missing_command_hint_names_the_binary_not_the_subcommand():
    diagnosis = OfflineAnalyzer().diagnose(
        {
            "command_head": "cargo build",
            "error_class": "127|cargo: command not found",
            "stderr": "cargo: command not found",
        }
    )
    assert diagnosis["category"] == "command_not_found"
    assert "check that cargo is on PATH" in diagnosis["suggested_fix"], diagnosis["suggested_fix"]


def test_command_head_names_the_statement_that_set_the_exit_code():
    # Shapes taken from real agent sessions: a nonzero exit comes from the last statement,
    # and a trailing filter such as `| tail` only shows output from the command before it.
    heads = {
        "cd /repo && cargo test 2>&1 | tail -5": "cargo test",
        "cd /repo; ls -la target": "ls",
        "python3 - <<'EOF'\nimport json\nprint(1)\nEOF": "python3",
        "for f in a b; do grep -n x $f; done": "grep",
        "echo start && git branch --show-current": "git branch",
        "grep -rn foo src | head -5": "grep",
        "cd /repo && \\\n  npm test": "npm test",
        "~/.cargo/bin/cargo build --release": "cargo build",
    }
    for command, head in heads.items():
        assert command_head(command) == head, (command, command_head(command))


def test_offline_diagnosis_names_failures_seen_in_real_agent_sessions():
    analyzer = OfflineAnalyzer()
    cases = [
        (
            "Edit",
            "Edit",
            None,
            "<tool_use_error>File has not been read yet. Read it first "
            "before writing to it.</tool_use_error>",
            "tool_protocol",
            "Read",
        ),
        (
            "Bash",
            "cd",
            None,
            "<tool_use_error>InputValidationError: Bash failed due to the "
            "following issue: An unexpected parameter",
            "tool_protocol",
            "schema",
        ),
        (
            "Read",
            "Read",
            None,
            "File does not exist. Note: your current working directory is ~/repo.",
            "wrong_cwd_or_path",
            "exists",
        ),
        (
            "Bash",
            "cat",
            1,
            "cat: notes.txt: No such file or directory",
            "wrong_cwd_or_path",
            "exists",
        ),
        (
            "Bash",
            "ls",
            None,
            "Permission to use Bash with command ls node_modules has been denied.",
            "blocked_by_policy",
            "denied",
        ),
        (
            "Bash",
            "find",
            None,
            "find from '~/repo/.git' was blocked by a deny rule.",
            "blocked_by_policy",
            "denied",
        ),
        (
            "Bash",
            "rm",
            None,
            "Permission for this action was denied by the Claude Code auto mode classifier.",
            "blocked_by_policy",
            "denied",
        ),
        (
            "Read",
            "Read",
            None,
            "PreToolUse:Read hook error: MEMORY.md is already in context",
            "blocked_by_policy",
            "hook",
        ),
        (
            "Bash",
            "python3",
            1,
            "Traceback (most recent call last):\nModuleNotFoundError: No module named 'yaml'",
            "missing_dependency",
            "yaml",
        ),
        ("Bash", "grep", 1, "", "no_error_text", "No harness sentence"),
    ]
    merged = analyzer.diagnose(
        {
            "tool": "Bash",
            "command_head": "python3",
            "exit_code": 1,
            "stderr": "",
            "stdout": "ModuleNotFoundError: No module named 'yaml'",
            "error_class": "other|",
        }
    )
    assert merged["category"] == "missing_dependency", merged
    for tool, head, exit_code, stderr, category, phrase in cases:
        diagnosis = analyzer.diagnose(
            {
                "tool": tool,
                "command_head": head,
                "exit_code": exit_code,
                "stderr": stderr,
                "error_class": f"{exit_code if exit_code is not None else 'other'}|",
            }
        )
        assert valid_diagnosis({k: v for k, v in diagnosis.items()}), diagnosis
        assert diagnosis["category"] == category, (stderr, diagnosis)
        assert phrase in diagnosis["suggested_fix"], (stderr, diagnosis["suggested_fix"])


def test_streak_and_frustration_rules_are_deterministic():
    state = StreakState()
    fires = []
    for _ in range(4):
        update = update_streak(state, is_error=True, outcome="nonzero", exit_code=1)
        state = update.state
        fires.append(update.fire_backstop)
    assert fires == [False, False, True, False]
    immediate = update_streak(StreakState(), is_error=True, outcome="nonzero", exit_code=127)
    assert immediate.fire_backstop and immediate.state.length == 1
    denied = update_streak(StreakState(), is_error=False, outcome="denied", exit_code=None)
    assert denied.streak_id is None and denied.state.open_id is None
    assert not frustration(
        "ugh", prior_tool_calls=0, previous_user_lines=[], last_interview_turn=None, turn_index=1
    )
    assert frustration(
        "UGH this is wrong",
        prior_tool_calls=1,
        previous_user_lines=[],
        last_interview_turn=None,
        turn_index=2,
    )
    assert not frustration(
        "ugh", prior_tool_calls=1, previous_user_lines=[], last_interview_turn=2, turn_index=3
    )


def test_formula_guard_round_trips():
    for value in ("=cmd", "+1", "-n", "@sum", "\thello", "'=1", "plain"):
        assert unguard(guard(value)) == value


def test_metric_rates_stay_in_range_and_frustration_may_exceed_calls():
    calls = [
        {
            "prompt_version": "aaaa",
            "harness_version": "h",
            "is_error": True,
            "outcome": "nonzero",
            "exit_code": 127,
            "streak_id": 1,
        }
    ] + [
        {
            "prompt_version": "aaaa",
            "harness_version": "h",
            "is_error": False,
            "outcome": "ok",
            "exit_code": 0,
            "streak_id": None,
        }
        for _ in range(9)
    ]
    row = summarize(calls, [])[0]
    assert row["streak_rate"]["rate"] == 10
    assert (
        0
        <= row["streak_rate"]["low"]
        <= row["streak_rate"]["rate"]
        <= row["streak_rate"]["high"]
        <= 100
    )
    frustrated = summarize(
        calls[:1],
        [
            {
                "prompt_version": "aaaa",
                "harness_version": "h",
                "trigger": "user_bad",
                "interview_status": "complete",
            },
            {
                "prompt_version": "aaaa",
                "harness_version": "h",
                "trigger": "user_frustration",
                "interview_status": "partial",
            },
        ],
    )[0]
    assert frustrated["frustration_rate"]["rate"] == 200
    assert frustrated["frustration_rate"]["low"] is None


def test_failure_streaks_from_different_sessions_are_counted_separately(tmp_path):
    recorder = log(tmp_path)
    for _ in range(2):
        session = recorder.start_session()["session_id"]
        recorder.record_call(session, tool="bash", command="make test", exit_code=2)
    [row] = recorder.metrics()
    assert row["streak_rate"]["count"] == 2, row
    assert row["mean_streak_len"] == 1.0, row


def test_write_time_redaction_permissions_backstop_and_interview_export(tmp_path):
    recorder = log(tmp_path)
    session = recorder.start_session()["session_id"]
    planted = secret("sk-", 24)
    recorded = None
    for _ in range(3):
        recorded = recorder.record_call(
            session,
            tool="bash",
            command="cargo build",
            exit_code=1,
            stderr=f"error: failed {planted}",
            duration_ms=12,
        )
    assert recorded["backstop"] is True
    again = FeedbackLog(tmp_path, environ={})
    assert (
        again.record_call(
            session, tool="bash", command="cargo build", exit_code=1, stderr="error: failed"
        )["backstop"]
        is False
    )
    assert len([row for row in again.events() if row["trigger"] == "harness_backstop"]) == 1
    again.record_call(session, tool="bash", command="cargo build", exit_code=0)
    for _ in range(3):
        reset = again.record_call(
            session, tool="bash", command="cargo test", exit_code=1, stderr="error: failed"
        )
    assert reset["backstop"] is True
    again.record_call(session, tool="bash", command="true", exit_code=0)
    immediate = again.record_call(
        session, tool="bash", command="missing", exit_code=127, stderr="missing: command not found"
    )
    assert immediate["backstop"] is True
    report = again.report("same failure", session, failed_tool_use_ids=["missing-id"])
    assert report["recorded"] is False
    event = again.bad(
        session,
        reason="still broken",
        problem="cargo was missing",
        desired="the build finishes",
    )
    assert event["interview_status"] == "complete"
    assert event["desired_outcome"] == "the build finishes"
    database = (tmp_path / "feedback" / "feedback.sqlite3").read_bytes()
    transcript = next((tmp_path / "feedback" / "sessions").glob("*.jsonl")).read_text()
    assert planted.encode() not in database
    assert planted not in transcript
    if os.name == "posix":
        assert stat.S_IMODE((tmp_path / "feedback").stat().st_mode) == 0o700
        assert stat.S_IMODE((tmp_path / "feedback" / "feedback.sqlite3").stat().st_mode) == 0o600
        assert (
            stat.S_IMODE(next((tmp_path / "feedback" / "sessions").glob("*.jsonl")).stat().st_mode)
            == 0o600
        )
    exported = again.write_export("pairs")
    body = Path(exported["path"]).read_text(encoding="utf-8")
    assert "the build finishes" in body
    assert planted not in body
    assert "bad_output" in body
    csv_path = Path(again.write_export("csv")["path"])
    assert planted not in csv_path.read_text(encoding="utf-8")
    if os.name == "posix":
        assert stat.S_IMODE(csv_path.stat().st_mode) == 0o600


def test_struggle_detectors_fire_once_per_turn(tmp_path):
    undo = log(tmp_path, backstop=False, undo_n=2)
    session = undo.start_session()["session_id"]
    undo.record_call(session, tool="bash", command="git checkout -- file", exit_code=0)
    fired = undo.record_call(session, tool="bash", command="git restore file", exit_code=0)
    assert undo.event(fired["feedback_id"])["struggle_kind"] == "undo_edit"
    assert (
        undo.record_call(session, tool="bash", command="git clean -fd", exit_code=0)["feedback_id"]
        is None
    )
    retry = log(tmp_path / "retry", backstop=False, retry_n=3)
    session = retry.start_session()["session_id"]
    last = None
    for _ in range(3):
        last = retry.record_call(
            session, tool="bash", command="cargo test", exit_code=1, stderr="error: failed"
        )
    assert retry.event(last["feedback_id"])["struggle_kind"] == "retry_loop"
    assert (
        retry.record_call(
            session, tool="bash", command="cargo test", exit_code=1, stderr="error: failed"
        )["feedback_id"]
        is None
    )


def test_repeating_a_successful_call_is_not_a_retry_loop(tmp_path):
    # Status tools such as a plan update are called with the same input and give the same
    # answer many times in a healthy session; only repeated failures make a retry loop.
    recorder = log(tmp_path, backstop=False, retry_n=3)
    session = recorder.start_session()["session_id"]
    for _ in range(4):
        fired = recorder.record_call(
            session, tool="update_plan", command="update_plan", exit_code=0, stdout="Plan updated."
        )
        assert fired["feedback_id"] is None, fired


def test_frustration_interview_waits_until_a_tool_has_run_and_then_cools_down(tmp_path):
    recorder = log(tmp_path)
    session = recorder.start_session()["session_id"]
    assert recorder.note("ugh", session)["interview_required"] is False
    recorder.record_call(session, tool="bash", command="echo hi", exit_code=0)
    assert recorder.note("this is wrong", session)["interview_required"] is True
    done = recorder.interview(
        session, problem="the echo was not the build", desired="a finished binary"
    )
    assert done["interview_status"] == "complete"
    assert done["trigger"] == "user_frustration"
    assert recorder.note("ugh", session)["interview_required"] is False


def test_analyze_proposes_a_fix_for_a_failure_that_recurs_across_sessions(tmp_path):
    # One failure per session never opens a streak diagnosis, yet the same mistake in three
    # sessions is the clearest thing to fix in the instructions.
    recorder = log(tmp_path)
    for _ in range(3):
        session = recorder.start_session()["session_id"]
        recorder.record_call(session, tool="Read", command="Read", exit_code=0)
        recorder.record_call(
            session,
            tool="Edit",
            command="Edit input:ghijkl",
            exit_code=None,
            outcome="nonzero",
            stderr="File has not been read yet. Read it first before writing to it.",
        )
    for _ in range(2):
        # A search that finds nothing exits 1 with no message: nothing to change.
        session = recorder.start_session()["session_id"]
        recorder.record_call(session, tool="bash", command="grep -rn x src", exit_code=1)
    assert recorder.events() == []
    [proposal] = recorder.analyze()["improvements"]
    assert "Read a file before it edits" in proposal["proposed_edit"], proposal
    assert proposal["provenance"]["sessions"] == 3, proposal
    assert recorder.analyze()["improvements"] == [proposal]


def test_repairs_export_pairs_a_failed_command_with_the_agents_own_fix(tmp_path):
    recorder = log(tmp_path)
    session = recorder.start_session()["session_id"]
    call = recorder.record_call
    call(
        session,
        tool="Bash",
        command="cargo build",
        exit_code=127,
        stderr="cargo: command not found",
    )
    call(session, tool="Bash", command="ls", exit_code=0, stdout="Cargo.toml")
    call(session, tool="Bash", command="cd /repo && ~/.cargo/bin/cargo build", exit_code=0)
    # Same program, different task: not a fix.
    call(
        session,
        tool="Bash",
        command="python3 scripts/report.py --month 11",
        exit_code=1,
        stderr="KeyError: 'total'",
    )
    call(session, tool="Bash", command="python3 -c 'print(1)'", exit_code=0)
    # An identical retry that passes fixed nothing the agent did, so it is not a pair.
    call(session, tool="Bash", command="npm test", exit_code=1, stderr="1 failing")
    call(session, tool="Bash", command="npm test", exit_code=0)
    # Non-shell inputs are digests, not something to learn from.
    call(
        session,
        tool="Edit",
        command="Edit input:ghijklmnopqr",
        exit_code=None,
        outcome="nonzero",
        stderr="File has not been read yet.",
    )
    call(session, tool="Edit", command="Edit input:rqponmlkjihg", exit_code=0)
    other = recorder.start_session()["session_id"]
    call(session, tool="Bash", command="pytest tests/a.py", exit_code=1, stderr="E   assert 1 == 2")
    call(other, tool="Bash", command="pytest tests/a.py -x", exit_code=0)
    exported = recorder.write_export("repairs")
    rows = [json.loads(line) for line in Path(exported["path"]).read_text().splitlines()]
    assert exported["pairs"] == 1, exported
    [pair] = rows
    assert pair["failed_command"] == "cargo build", pair
    assert pair["error"] == "cargo: command not found", pair
    assert pair["fixed_command"] == "cd /repo && ~/.cargo/bin/cargo build", pair
    assert stat.S_IMODE(os.stat(exported["path"]).st_mode) == 0o600


def test_external_diagnosis_plugin_and_improvement_observation(tmp_path):
    payload = {
        "category": "harness_bug",
        "root_cause_hypothesis": "synthetic root cause",
        "evidence": "synthetic evidence",
        "agent_claim_assessment": "no_claim",
        "fix_target": "none",
        "suggested_fix": "Add one harness sentence.",
        "confidence": "low",
    }
    recorder = log(tmp_path, analyzer=FileAnalyzer(payload))
    session = recorder.start_session()["session_id"]
    recorded = recorder.record_call(
        session, tool="bash", command="make test", exit_code=127, stderr="make: command not found"
    )
    event = recorder.event(recorded["feedback_id"])
    assert event["diagnosis"]["category"] == "harness_bug"
    invalid = log(tmp_path / "invalid", analyzer=FileAnalyzer({"category": "nope"}))
    session = invalid.start_session()["session_id"]
    bad = invalid.record_call(session, tool="bash", command="make", exit_code=127, stderr="missing")
    assert invalid.event(bad["feedback_id"])["diagnosis_status"] == "schema_invalid"
    analyzed = recorder.analyze()
    improvement = analyzed["improvements"][0]
    assert improvement["status"] == "proposed"
    assert "synthetic root cause" in improvement["root_cause"]
    assert recorder.analyze()["improvements"][0]["improvement_id"] == improvement["improvement_id"]
    recorder.review_improvement(improvement["improvement_id"], "approved")
    fingerprint = event["primary_fingerprint"]
    report = recorder.replay(
        {
            "prompt": "Check the toolchain first.",
            "repairs": {fingerprint: {"stdout": "the build finishes", "exit_code": 0}},
        },
        cases="all",
        improvement_id=improvement["improvement_id"],
    )
    assert report["summary"]["candidate"]["cases"] >= 1
    observed = next(
        item
        for item in recorder.improvements()
        if item["improvement_id"] == improvement["improvement_id"]
    )
    assert observed["status"] == "observed"
    assert observed["observed_outcome"]


def test_replay_grades_desired_outcomes_and_drops_a_broken_control(tmp_path):
    recorder = log(tmp_path)
    session = recorder.start_session()["session_id"]
    recorded = recorder.record_call(
        session,
        tool="bash",
        command="cargo build",
        exit_code=127,
        stdout="",
        stderr="cargo: command not found",
    )
    event = recorder.bad(session, problem="cargo missing", desired="the build finishes")
    report = recorder.replay(
        {
            "prompt": "Use the project shell.",
            "repairs": {
                recorded["fingerprint_id"]: {"stdout": "the build finishes", "exit_code": 0}
            },
        }
    )
    assert report["summary"]["candidate"]["met"] == 1
    assert report["summary"]["baseline"]["not_met"] == 1
    assert report["regressions"] == []
    assert event["feedback_id"] not in report["dropped"]
    recorder.record_call(
        session,
        tool="bash",
        command="echo done",
        exit_code=1,
        stdout="the build finishes",
        stderr="no",
    )
    recorder.bad(session, problem="already there", desired="the build finishes")
    second = recorder.replay({"prompt": "unused", "repairs": {}})
    assert any(item["reason"].startswith("recorded output") for item in second["dropped"])


def test_eval_validation_and_gate(tmp_path):
    recorder = log(tmp_path)
    assert recorder.validate()["status"] == "ok"
    tasks = load_tasks()
    passing = {
        "prompt": "candidate",
        "tasks": {task["name"]: task["solution"] for task in tasks},
    }
    assert recorder.gate(passing)["status"] == "ok"
    one_miss = dict(passing)
    one_miss["tasks"] = dict(passing["tasks"])
    one_miss["tasks"][tasks[0]["name"]] = tasks[0]["failing"]
    assert recorder.gate(one_miss)["status"] == "ok"
    failing = {"prompt": "candidate", "tasks": {}}
    assert recorder.gate(failing)["status"] == "failed"


def test_retention_purges_transcripts_and_blocks_replay(tmp_path):
    moment = datetime(2020, 1, 1, tzinfo=UTC)
    recorder = log(tmp_path, clock=lambda: moment)
    session = recorder.start_session()["session_id"]
    path = tmp_path / "feedback" / "sessions" / f"{session}.jsonl"
    assert path.exists()
    assert recorder.gc(as_of=datetime(2020, 3, 15, tzinfo=UTC).isoformat())["purged"] == [session]
    assert not path.exists()
    cited = log(tmp_path / "cited", clock=lambda: moment)
    session = cited.start_session()["session_id"]
    cited.record_call(session, tool="bash", command="cargo build", exit_code=127, stderr="missing")
    cited.bad(session, problem="missing", desired="built")
    assert cited.gc(as_of=datetime(2020, 6, 1, tzinfo=UTC).isoformat())["purged"] == []
    assert cited.gc(as_of=datetime(2022, 1, 1, tzinfo=UTC).isoformat())["purged"] == [session]
    report = cited.replay({"prompt": "later", "repairs": {}})
    assert report["dropped"][0]["reason"] == "transcript purged"


def test_trace_ingest_redacts_and_is_idempotent(tmp_path):
    fixture = json.loads(Path(__file__).with_name("trace_pack_fixture.json").read_text())
    planted = secret("sk-", 24)
    content = (
        "command: curl https://example.test\nexit_code: 1\n"
        f"--- stdout ---\n\n--- stderr ---\n{planted}\n"
    )
    fixture["events"][0]["role"] = "tool"
    fixture["events"][0]["tool_name"] = "bash"
    fixture["events"][0]["content"] = content
    fixture["events"][0]["content_sha256"] = (
        __import__("hashlib").sha256(content.encode()).hexdigest()
    )
    fixture["integrity"]["sha256"] = (
        __import__("hashlib")
        .sha256(
            canonical({key: value for key, value in fixture.items() if key != "integrity"}).encode()
        )
        .hexdigest()
    )
    recorder = log(tmp_path)
    imported = recorder.ingest_trace(fixture)
    assert imported["ingested"] is True and imported["calls"] == 1
    assert planted.encode() not in (tmp_path / "feedback" / "feedback.sqlite3").read_bytes()
    assert recorder.ingest_trace(fixture)["ingested"] is False


def test_claude_code_trace_counts_each_command_once_with_its_exit_code(tmp_path):
    # Built by agent-me's own importer and pack builder from a fictional Claude Code session:
    # two `cargo build` runs that exit 127, one `ls` that succeeds, then a complaint.
    pack = json.loads(Path(__file__).with_name("trace_pack_claude_fixture.json").read_text())
    recorder = log(tmp_path)
    imported = recorder.ingest_trace(pack)
    assert imported["calls"] == 3, imported
    assert imported["frustration_lines"] == 1, imported
    [row] = recorder.metrics()
    assert row["calls"] == 3, row
    assert row["error_rate"]["count"] == 2, row
    [event] = recorder.events()
    assert event["command_head"] == "cargo build", event
    assert event["exit_code"] == 127, event
    assert event["diagnosis"]["category"] == "command_not_found", event


def test_claude_session_pairs_parallel_results_by_id_and_skips_injected_text(tmp_path):
    # Fictional session: `cargo build` and a Read run in parallel and their results come back
    # in reverse order; injected and subagent text must not count as the person speaking.
    session = Path(__file__).with_name("claude_session_fixture.jsonl")
    recorder = log(tmp_path)
    imported = recorder.ingest_claude(session)
    assert (imported["calls"], imported["errors"]) == (2, 1), imported
    assert imported["frustration_lines"] == 1, imported
    assert recorder.ingest_claude(session)["ingested"] is False
    events = {event["trigger"]: event for event in recorder.events()}
    assert sorted(events) == ["harness_backstop", "user_frustration"], events
    assert events["user_frustration"]["frustration_source"] == "imported", events
    event = events["harness_backstop"]
    assert (event["command_head"], event["exit_code"]) == ("cargo build", 127), event
    assert event["stderr_tail"] == "cargo: command not found", event
    [row] = recorder.metrics()
    assert row["harness_version"] == "claude-code 2.1.0", row
    assert row["streak_rate"]["count"] == 1, row


def test_claude_session_different_inputs_to_one_tool_are_not_a_retry_loop(tmp_path):
    rows = []
    for index, query in enumerate(("invoices", "contracts", "receipts")):
        use_id = f"s{index}"
        call = {"type": "tool_use", "id": use_id, "name": "search", "input": {"query": query}}
        result = {"type": "tool_result", "tool_use_id": use_id, "content": "No results."}
        rows.append({"type": "assistant", "message": {"content": [call]}})
        rows.append({"type": "user", "message": {"content": [result]}})
    session = tmp_path / "searches.jsonl"
    session.write_text("".join(json.dumps(row) + "\n" for row in rows))
    recorder = log(tmp_path / "data")
    assert recorder.ingest_claude(session)["calls"] == 3
    assert recorder.events() == []


def claude_session_with_instructions(path, session_id, claude_md, memory_md):
    reminder = (
        "<system-reminder>\n"
        "Contents of /home/me/repo/CLAUDE.md (project instructions, checked into the codebase):"
        "\n\n"
        f"{claude_md}\n\n"
        "Contents of /home/me/.claude/projects/repo/memory/MEMORY.md (user's auto-memory):\n\n"
        f"{memory_md}\n"
        "</system-reminder>"
    )
    rows = [
        {
            "type": "attachment",
            "sessionId": session_id,
            "version": "2.1.0",
            "rendered": [{"content": reminder}],
        },
        {
            "type": "assistant",
            "sessionId": session_id,
            "version": "2.1.0",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": f"t-{session_id}",
                        "name": "Bash",
                        "input": {"command": "make test"},
                    }
                ]
            },
        },
        {
            "type": "user",
            "sessionId": session_id,
            "version": "2.1.0",
            "message": {
                "content": [
                    {"type": "tool_result", "tool_use_id": f"t-{session_id}", "content": "ok"}
                ]
            },
        },
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return path


def test_claude_sessions_are_versioned_by_their_instruction_files(tmp_path):
    planted = secret("sk-", 24)
    first = f"Run make test before committing. Token {planted}"
    second = "Run make test and make lint before committing."
    recorder = log(tmp_path / "data")
    for name, claude_md, memory_md in (
        ("a", first, "remembered one"),
        ("b", second, "remembered two"),
        ("c", first, "remembered three"),
    ):
        recorder.ingest_claude(
            claude_session_with_instructions(tmp_path / f"{name}.jsonl", name, claude_md, memory_md)
        )
    rows = {row["prompt_version"]: row for row in recorder.metrics()}
    assert sorted(row["calls"] for row in rows.values()) == [1, 2], rows
    versions = {row["prompt_version"]: row for row in recorder.versions()}
    assert set(versions) == set(rows), versions
    assert sorted(row["sessions"] for row in versions.values()) == [1, 2], versions
    for row in versions.values():
        # The home directory is redacted to $HOME, as everywhere else in the log.
        assert row["files"] == ["$HOME/repo/CLAUDE.md"], row
        assert row["harness_version"] == "claude-code 2.1.0", row
    shown = recorder.version_text(next(v for v, r in versions.items() if r["sessions"] == 2))
    assert "Run make test before committing." in shown and planted not in shown, shown
    assert (
        planted.encode() not in (tmp_path / "data" / "feedback" / "feedback.sqlite3").read_bytes()
    )


def codex_rollout(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return path


def codex_item(payload):
    return {"type": "response_item", "payload": payload}


def codex_user(text):
    return codex_item(
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}
    )


def test_codex_session_records_each_shell_command_with_its_exit_code(tmp_path):
    chunk = '{{"chunk_id":"a1","wall_time_seconds":0.1,"exit_code":{code},"output":"{out}"}}'
    rows = [
        {"type": "session_meta", "payload": {"id": "cx-1", "cli_version": "0.163.0"}},
        {"type": "turn_context", "payload": {"model": "gpt-fixture"}},
        codex_user(
            "# AGENTS.md instructions for /home/me/repo\n\n<INSTRUCTIONS>\nRun the tests."
            "\n</INSTRUCTIONS>"
        ),
        codex_user("<environment_context>\n  <cwd>/home/me/repo</cwd>\n</environment_context>"),
        codex_user("list the build output"),
        # One code-mode script running two shell commands.
        codex_item(
            {
                "type": "custom_tool_call",
                "call_id": "c1",
                "name": "exec",
                "input": (
                    'text(await tools.exec_command({cmd:"pwd"}));\n'
                    'text(await tools.exec_command({cmd:"ls build"}));'
                ),
            }
        ),
        codex_item(
            {
                "type": "custom_tool_call_output",
                "call_id": "c1",
                "output": [
                    {"type": "input_text", "text": "Script completed\nOutput:\n"},
                    {
                        "type": "input_text",
                        "text": chunk.format(code=0, out="/home/me/repo")
                        + "\n"
                        + chunk.format(code=2, out="ls: build: No such file or directory"),
                    },
                ],
            }
        ),
        codex_user("ugh this is wrong"),
        # A script that threw before any command finished.
        codex_item(
            {
                "type": "custom_tool_call",
                "call_id": "c2",
                "name": "exec",
                "input": "throw new Error('bad')",
            }
        ),
        codex_item(
            {
                "type": "custom_tool_call_output",
                "call_id": "c2",
                "output": "Script failed\nError: bad",
            }
        ),
        # The older function-call shell tool.
        codex_item(
            {
                "type": "function_call",
                "call_id": "c3",
                "name": "exec_command",
                "arguments": json.dumps({"cmd": "cargo build"}),
            }
        ),
        codex_item(
            {
                "type": "function_call_output",
                "call_id": "c3",
                "output": "cargo: command not found\nProcess exited with code 127",
            }
        ),
    ]
    recorder = log(tmp_path / "data")
    imported = recorder.ingest_codex(codex_rollout(tmp_path / "rollout.jsonl", rows))
    assert (imported["calls"], imported["errors"]) == (4, 3), imported
    assert imported["frustration_lines"] == 1, imported
    calls = {call["command_head"]: call for call in recorder.calls()}
    assert calls["pwd"]["exit_code"] == 0, calls
    assert calls["ls"]["exit_code"] == 2, calls
    assert calls["cargo build"]["exit_code"] == 127, calls
    [row] = recorder.metrics()
    assert row["harness_version"] == "codex 0.163.0", row
    [version] = recorder.versions()
    assert "Run the tests." in recorder.version_text(version["prompt_version"]), version
    assert recorder.ingest_codex(tmp_path / "rollout.jsonl")["ingested"] is False


def fake_codex(codex_home, seen):
    """Stands in for `codex exec`: fails `cargo build` unless AGENTS.md mentions PATH."""

    def run(command, timeout, cwd):
        work = Path(command[command.index("-C") + 1])
        assert work == cwd, (work, cwd)
        seen.append(sorted(path.name for path in work.iterdir()))
        instructions = (work / "AGENTS.md").read_text()
        thread = f"thread-{len(seen)}"
        ok = "PATH" in instructions
        output = "Finished" if ok else "cargo: command not found\nProcess exited with code 127"
        rows = [
            {"type": "session_meta", "payload": {"id": thread, "cli_version": "0.1.0"}},
            codex_user(
                f"# AGENTS.md instructions for {work}\n\n<INSTRUCTIONS>\n"
                f"{instructions}\n</INSTRUCTIONS>"
            ),
            codex_item(
                {
                    "type": "function_call",
                    "call_id": f"c-{thread}",
                    "name": "exec_command",
                    "arguments": json.dumps({"cmd": "cargo build"}),
                }
            ),
            codex_item(
                {"type": "function_call_output", "call_id": f"c-{thread}", "output": output}
            ),
        ]
        folder = codex_home / "sessions" / "2026" / "12" / "02"
        folder.mkdir(parents=True, exist_ok=True)
        codex_rollout(folder / f"rollout-2026-12-02T00-00-00-{thread}.jsonl", rows)
        events = [
            {"type": "thread.started", "thread_id": thread},
            {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}},
        ]
        return 0, "".join(json.dumps(event) + "\n" for event in events)

    return run


def test_trial_reruns_the_agent_under_both_instruction_files_and_compares(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "Cargo.toml").write_text("[package]\n")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "init"], check=True)
    (repo / "secret.txt").write_text("not committed")
    recorder = log(tmp_path / "data")
    for _ in range(2):
        session = recorder.start_session()["session_id"]
        recorder.record_call(
            session,
            tool="Bash",
            command="cargo build",
            exit_code=127,
            stderr="cargo: command not found",
        )
    [improvement] = recorder.analyze()["improvements"]
    with pytest.raises(ValueError):
        trial_plan(repo=repo, tasks=["build it"], runs=0, agent="codex")
    seen = []
    report = run_trial(
        recorder,
        repo=repo,
        tasks=["build it"],
        runs=5,
        baseline="Build with cargo.",
        candidate="Check that cargo is on PATH first.",
        improvement_id=improvement["improvement_id"],
        runner=fake_codex(tmp_path / "codex", seen),
        agent_home=tmp_path / "codex",
    )
    assert len(seen) == 10 and all("secret.txt" not in names for names in seen), seen
    base, cand = report["arms"]["baseline"], report["arms"]["candidate"]
    assert (base["calls"], base["errors"], base["runs_with_fingerprint"]) == (5, 5, 5), base
    assert (cand["calls"], cand["errors"], cand["runs_with_fingerprint"]) == (5, 0, 0), cand
    assert base["usage"] == {"input_tokens": 50, "output_tokens": 10}, base
    assert report["verdict"].startswith("The candidate had fewer"), report
    [row] = recorder.metrics()
    assert row["calls"] == 2, row
    [observed] = recorder.improvements()
    assert "fewer" in json.loads(observed["observed_outcome"])["trial"], observed


def test_agency_execution_is_recorded_without_note_text_and_purge_deletes_it(tmp_path):
    database = Store(str(tmp_path))
    service = Agency(database)
    service.configure("notes.create", PermissionInput(enabled=True), 1)
    marker = "UniqueNoteBodyNotForFeedback"
    request = ToolInvocation(
        tool="notes.create",
        arguments={"title": "Synthetic", "content": marker},
        idempotency_key="note",
    )
    plan = service.plan(request)
    service.approve(plan["id"], plan["revision"], plan["digest"])
    completed = service.execute(plan["id"])
    assert completed["status"] == "completed"
    assert service.execute(plan["id"])["status"] == "completed"
    blob = (tmp_path / "feedback" / "feedback.sqlite3").read_bytes()
    transcript = (tmp_path / "feedback" / "sessions" / "local-agency.jsonl").read_bytes()
    assert marker.encode() not in blob
    assert marker.encode() not in transcript
    assert log(tmp_path).calls()[0]["tool"] == "notes.create"
    assert len(log(tmp_path).calls()) == 1

    def explode(_db, _item):
        raise RuntimeError("synthetic tool failure")

    service._apply_tool = explode
    failed_request = ToolInvocation(
        tool="notes.create",
        arguments={"title": "Other", "content": marker},
        idempotency_key="other",
    )
    failed_plan = service.plan(failed_request)
    service.approve(failed_plan["id"], failed_plan["revision"], failed_plan["digest"])
    assert service.execute(failed_plan["id"])["status"] == "failed"
    assert any(row["outcome"] == "nonzero" for row in log(tmp_path).calls())
    OwnerControl(database).purge(
        WorkspacePurge(expected_owner_id=database.owner_id, confirmation="erase-personal-workspace")
    )
    assert not (tmp_path / "feedback").exists()


def test_cli_session_bad_metrics_and_validate(tmp_path, capsys):
    directory = str(tmp_path / "workspace")

    def call(*args):
        status = main(["--data-dir", directory, *args])
        output = capsys.readouterr()
        return status, json.loads(output.out if status != 2 else output.err)

    assert call("feedback", "session", "start")[0] == 0
    status, recorded = call(
        "feedback",
        "record",
        "--tool",
        "bash",
        "--command",
        "cargo build",
        "--exit-code",
        "127",
        "--stderr",
        "cargo: command not found",
        "--duration-ms",
        "12",
    )
    assert status == 0 and recorded["backstop"] is True
    status, event = call(
        "feedback",
        "bad",
        "--reason",
        "still broken",
        "--problem",
        "cargo was missing",
        "--desired",
        "the build finishes",
    )
    assert status == 0 and event["interview_status"] == "complete"
    status, metrics = call("feedback", "metrics")
    assert status == 0 and metrics[0]["streak_rate"]["count"] == 1
    assert call("feedback", "eval", "validate")[1]["status"] == "ok"
    assert call("feedback", "bad")[0] == 0


def fake_claude(claude_home, commands):
    """Stands in for `claude -p`: fails `cargo build` unless CLAUDE.md mentions PATH."""

    def run(command, timeout, cwd):
        commands.append(command)
        session = command[command.index("--session-id") + 1]
        ok = "PATH" in (cwd / "CLAUDE.md").read_text()
        result = {"type": "tool_result", "tool_use_id": f"t-{session}", "content": "Finished"}
        if not ok:
            result.update(is_error=True, content="Exit code 127\ncargo: command not found")
        rows = [
            {
                "type": "assistant",
                "sessionId": session,
                "version": "2.1.334",
                "timestamp": "2026-12-02T00:00:00Z",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": f"t-{session}",
                            "name": "Bash",
                            "input": {"command": "cargo build"},
                        }
                    ]
                },
            },
            {"type": "user", "sessionId": session, "message": {"content": [result]}},
        ]
        folder = claude_home / "projects" / "-private-tmp-agent-me-trial-x-work"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{session}.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
        events = [
            {"type": "system", "subtype": "init", "session_id": session},
            {"type": "result", "session_id": session, "usage": {"input_tokens": 7}},
        ]
        return 0, "".join(json.dumps(event) + "\n" for event in events)

    return run


def test_trial_runs_claude_code_in_its_sandbox_under_each_claude_md(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "CLAUDE.md").write_text("committed instructions\n")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "init"], check=True)
    commands = []
    report = run_trial(
        log(tmp_path / "data"),
        repo=repo,
        tasks=["build it"],
        runs=4,
        agent="claude",
        baseline="Build with cargo.",
        candidate="Check that cargo is on PATH first.",
        runner=fake_claude(tmp_path / "claude", commands),
        agent_home=tmp_path / "claude",
    )
    base, cand = report["arms"]["baseline"], report["arms"]["candidate"]
    assert (base["runs_with_session"], base["errors"], cand["errors"]) == (4, 4, 0), report
    assert base["usage"] == {"input_tokens": 28}, base
    command = commands[0]
    settings = json.loads(command[command.index("--settings") + 1])
    assert settings["sandbox"]["enabled"] and not settings["sandbox"]["allowUnsandboxedCommands"]
    assert "--strict-mcp-config" in command and command[:2] == ["claude", "-p"], command
    assert report["plan"]["instructions_file"] == "CLAUDE.md", report["plan"]


def test_codex_failures_of_non_shell_tools_are_read_from_their_output(tmp_path):
    def call(call_id, name, kind="function_call"):
        field = "arguments" if kind == "function_call" else "input"
        return codex_item({"type": kind, "call_id": call_id, "name": name, field: "{}"})

    def output(call_id, value, kind="function_call_output"):
        return codex_item({"type": kind, "call_id": call_id, "output": value})

    def cell(text):
        header = {"type": "input_text", "text": "Wall time: 0.1 seconds\nOutput:"}
        return [header, {"type": "input_text", "text": text}]

    mcp = '{"content":[{"type":"text","text":"rate limited"}],"isError":true}'
    rows = [
        {"type": "session_meta", "payload": {"id": "cx-tools", "cli_version": "0.163.0"}},
        call("j1", "js"),
        output("j1", cell("Error: selector deadline exceeded")),
        call("j2", "js"),
        output("j2", cell("Browser tab: 4, Title: Error: page title")),
        call("j3", "js"),
        output("j3", cell("browser is not defined")),
        call("m1", "exec", "custom_tool_call"),
        output("m1", f"Script completed\nOutput:\n{mcp}", "custom_tool_call_output"),
        call("s1", "shell"),
        output("s1", json.dumps({"output": "boom", "metadata": {"exit_code": 2}})),
    ]
    recorder = log(tmp_path)
    recorder.ingest_codex(codex_rollout(tmp_path / "rollout.jsonl", rows))
    outcomes = [(row["tool"], row["outcome"], row["exit_code"]) for row in recorder.calls()]
    assert sorted(outcomes) == sorted(
        [
            ("js", "nonzero", None),
            ("js", "ok", 0),
            ("js", "nonzero", None),
            ("exec", "nonzero", None),
            ("shell", "nonzero", 2),
        ]
    ), outcomes


def claude_rows(session_id, stamp, lines):
    """A Claude Code session: each line is a person's text or a (command, exit code) call."""
    rows = []
    for index, line in enumerate(lines):
        base = {"sessionId": session_id, "version": "2.1.0", "timestamp": f"{stamp}:{index:02d}Z"}
        if isinstance(line, str):
            rows.append({**base, "type": "user", "message": {"content": line}})
            continue
        command, code = line
        use = {
            "type": "tool_use",
            "id": f"{session_id}-t{index}",
            "name": "Bash",
            "input": {"command": command},
        }
        result = {"type": "tool_result", "tool_use_id": f"{session_id}-t{index}", "content": "done"}
        if code:
            result.update(
                is_error=True, content=f"Exit code {code}\nmake: *** [build] Error {code}"
            )
        rows.append({**base, "type": "assistant", "message": {"content": [use]}})
        rows.append({**base, "type": "user", "message": {"content": [result]}})
    return "".join(json.dumps(row) + "\n" for row in rows)


def test_imported_sessions_keep_their_own_time_and_retention_counts_from_import(tmp_path):
    now = datetime(2026, 12, 2, tzinfo=UTC)
    recorder = log(tmp_path, clock=lambda: now)
    newer = tmp_path / "newer.jsonl"
    newer.write_text(claude_rows("s-new", "2026-11-20T10:00", ["build", ("make", 0)]))
    older = tmp_path / "older.jsonl"
    older.write_text(claude_rows("s-old", "2026-01-05T09:00", ["build", ("make", 2)]))
    recorder.ingest_claude(newer)
    imported = recorder.ingest_claude(older)
    session = recorder.session(imported["session_id"])
    assert session["started_at"].startswith("2026-01-05T09:00"), session
    assert session["ended_at"].startswith("2026-01-05T09:00"), session
    assert {row["ts"][:10] for row in recorder.calls()} == {"2026-01-05", "2026-11-20"}
    [version] = recorder.versions()
    assert version["first_recorded"].startswith("2026-01-05"), version
    assert recorder.gc()["purged"] == [], "an old session imported today is not purged today"
    later = (now + timedelta(days=30)).isoformat()
    assert imported["session_id"] in recorder.gc(as_of=later)["purged"]


def test_imported_complaint_is_exported_with_the_calls_before_and_after_it(tmp_path):
    session = tmp_path / "complaint.jsonl"
    session.write_text(
        claude_rows(
            "s-complaint",
            "2026-11-20T10:00",
            [
                "build the app",
                ("make", 2),
                "this is wrong, use the release target",
                ("make release", 0),
                "thanks",
            ],
        )
    )
    recorder = log(tmp_path)
    assert recorder.ingest_claude(session)["frustration_lines"] == 1
    written = recorder.write_export("corrections", str(tmp_path / "corrections.jsonl"))
    assert written["pairs"] == 1, written
    [row] = [json.loads(line) for line in Path(written["path"]).read_text().splitlines()]
    assert row["person_said"] == "this is wrong, use the release target", row
    assert [call["command"] for call in row["agent_before"]] == ["make"], row
    assert row["agent_before"][0]["exit_code"] == 2, row
    assert [call["command"] for call in row["agent_after"]] == ["make release"], row
    assert row["accepted"] is True, row


def test_v2_trace_pack_pairs_parallel_results_by_call_id(tmp_path):
    from app.trace_pack import canonical

    pack = json.loads(Path(__file__).with_name("trace_pack_claude_fixture.json").read_text())
    template = pack["events"][1]
    # Two calls run in parallel; their results come back in reverse order.
    rows = [
        ("tool_call", "assistant", "Bash", '{"command":"cargo build"}', "a"),
        ("tool_call", "assistant", "Bash", '{"command":"ls"}', "b"),
        ("tool_result", "tool", None, "Cargo.toml", "b"),
        ("tool_result", "tool", None, "[tool error] Exit code 127\ncargo: not found", "a"),
    ]
    events = []
    for index, (kind, role, tool, content, call_id) in enumerate(rows):
        event = dict(template, id=f"e{index}", kind=kind, role=role, tool_name=tool)
        event.update(content=content, call_id=call_id)
        event["content_sha256"] = hashlib.sha256(content.encode()).hexdigest()
        event["origin"] = dict(template["origin"], line=index + 1, item=0)
        events.append(event)
    pack.update(schema="agent-me.trace-pack.v2", id="pack-v2", events=events)
    pack["files"] = [dict(pack["files"][0], selected_events=len(events))]
    pack["selection"] = dict(
        pack["selection"], events=len(events), sources={template["source"]: len(events)}
    )
    body = {key: value for key, value in pack.items() if key != "integrity"}
    pack["integrity"] = {
        "algorithm": "sha256",
        "sha256": hashlib.sha256(canonical(body).encode()).hexdigest(),
    }
    recorder = log(tmp_path)
    assert recorder.ingest_trace(pack)["calls"] == 2
    outcomes = {row["command_head"]: row["exit_code"] for row in recorder.calls()}
    assert outcomes == {"cargo build": 127, "ls": 0}, outcomes


def test_a_forked_session_does_not_count_its_copied_history_again(tmp_path):
    parent = claude_rows(
        "s-parent", "2026-11-20T10:00", ["build it", ("make", 2), "ugh this is wrong"]
    )
    child = claude_rows("s-child", "2026-11-21T10:00", ["now test it", ("make test", 0)])
    (tmp_path / "parent.jsonl").write_text(parent)
    # A fork copies the parent's rows (same tool_use ids) under the new session id.
    (tmp_path / "child.jsonl").write_text(
        parent.replace('"sessionId": "s-parent"', '"sessionId": "s-child"') + child
    )
    recorder = log(tmp_path)
    assert recorder.ingest_claude(tmp_path / "parent.jsonl")["frustration_lines"] == 1
    imported = recorder.ingest_claude(tmp_path / "child.jsonl")
    assert (imported["calls"], imported["inherited_calls"]) == (1, 1), imported
    assert sorted(row["exit_code"] for row in recorder.calls()) == [0, 2], recorder.calls()


def test_complaints_typed_without_apostrophes_count_and_pasted_text_does_not(tmp_path):
    from app.feedback.detect import matches_frustration

    for line in (
        "you didnt run the tests",
        "thats wrong",
        "that\u2019s not it",
        "why did you skip it",
    ):
        assert matches_frustration(line), line
    assert not matches_frustration("run the tests")
    pasted = (
        'summarize this\n<pasted_content id="p1">\nugh this is wrong, said someone else\n'
        '</pasted_content id="p1">'
    )
    session = tmp_path / "pasted.jsonl"
    session.write_text(claude_rows("s-paste", "2026-11-20T10:00", ["build", ("make", 0), pasted]))
    recorder = log(tmp_path)
    assert recorder.ingest_claude(session)["frustration_lines"] == 0


def test_redaction_covers_common_tokens_and_spares_code(tmp_path):
    from app.feedback.redact import find_secrets

    redactor = Redactor({})
    begin = "-----BEGIN " + "ENCRYPTED PRIVATE KEY-----"
    leaks = {
        "stripe_key": secret("sk_" + "live_", 24),
        "npm_token": secret("npm_", 36),
        "huggingface_token": secret("hf_", 34),
        "sendgrid_key": "SG." + "a" * 22 + "." + "b" * 22,
        "google_oauth_token": secret("ya29.", 30),
        "grafana_token": secret("glsa_", 30),
        "slack_token": secret("xapp-", 20),
        "webhook_url": "https://hooks.slack.com/services/" + "T0/B0/" + "c" * 24,
        "private_key": begin + "\nMIIE" + "x" * 40,
    }
    for label, value in leaks.items():
        cleaned, _ = redactor.redact(f"output: {value} end")
        assert value not in cleaned and f"[redacted:{label}]" in cleaned, (label, cleaned)
        assert label in find_secrets(value), label
    for line, kept in (
        ("curl -u admin:" + "hunter2x https://x.test", "hunter2x"),
        ("Authorization: Digest " + "username=a", "username=a"),
        ("passphrase=" + "correcthorse", "correcthorse"),
    ):
        cleaned, _ = redactor.redact(line)
        assert kept not in cleaned, cleaned
    for code in (
        "const token = getToken();",
        "password: string;",
        "git clone git@github.com:foo/bar.git",
    ):
        assert redactor.redact(code)[0] == code, code
        assert find_secrets(code) == [], code
    assert redactor.redact("~/.claude/projects/-Users-alice-app")[0].endswith("-$HOME-app")

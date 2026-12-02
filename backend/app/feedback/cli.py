"""Owner CLI for the local feedback log. It never calls a model provider."""

from __future__ import annotations

import json
from pathlib import Path

from .diagnose import FileAnalyzer
from .replay import load_harness
from .store import FeedbackLog


def add_feedback_parser(commands) -> None:
    feedback = commands.add_parser(
        "feedback",
        help="Record tool failures, interview labels, metrics, and offline replay",
    )
    sub = feedback.add_subparsers(dest="feedback_command", required=True)
    session = sub.add_parser("session").add_subparsers(dest="feedback_action", required=True)
    start = session.add_parser("start")
    start.add_argument("--harness-file", type=Path)
    start.add_argument("--harness-text")
    start.add_argument("--harness-version")
    start.add_argument("--model")
    end = session.add_parser("end")
    end.add_argument("--session")
    note = sub.add_parser("note")
    note.add_argument("--text", required=True)
    note.add_argument("--session")
    record = sub.add_parser("record")
    record.add_argument("--session")
    record.add_argument("--tool", required=True)
    record.add_argument("--command", dest="command_text", required=True)
    record.add_argument("--exit-code", type=int, default=0)
    record.add_argument("--stdout", default="")
    record.add_argument("--stderr", default="")
    record.add_argument("--duration-ms", type=int, default=0)
    record.add_argument("--outcome")
    record.add_argument("--tool-use-id")
    report = sub.add_parser("report")
    report.add_argument("--session")
    report.add_argument("--summary", required=True)
    report.add_argument("--failed-call", action="append", default=[])
    bad = sub.add_parser("bad")
    _interview_flags(bad)
    bad.add_argument("--reason", default="")
    interview = sub.add_parser("interview")
    _interview_flags(interview)
    diagnose = sub.add_parser("diagnose")
    diagnose.add_argument("--event")
    diagnose.add_argument("--diagnosis-file", type=Path)
    sub.add_parser("metrics")
    versions = sub.add_parser("versions")
    versions.add_argument("--show", metavar="PROMPT_VERSION")
    sub.add_parser("events")
    calls = sub.add_parser("calls")
    calls.add_argument("--limit", type=int, default=50)
    fingerprints = sub.add_parser("fingerprints").add_subparsers(
        dest="feedback_action", required=True
    )
    listing = fingerprints.add_parser("list")
    listing.add_argument("--status", choices=("open", "resolved", "ignored", "all"), default="open")
    for action in ("resolve", "ignore"):
        child = fingerprints.add_parser(action)
        child.add_argument("id")
        child.add_argument("--note")
    analyze = sub.add_parser("analyze")
    analyze.add_argument("--min-count", type=int, default=1)
    improve = sub.add_parser("improve").add_subparsers(dest="feedback_action", required=True)
    improve.add_parser("list")
    for action in ("show", "approve", "reject"):
        improve.add_parser(action).add_argument("id")
    replay = sub.add_parser("replay")
    replay.add_argument("--harness", type=Path, required=True)
    replay.add_argument("--baseline", type=Path)
    replay.add_argument("--cases", choices=("desired-outcome", "all"), default="desired-outcome")
    replay.add_argument("--improvement")
    evaluation = sub.add_parser("eval").add_subparsers(dest="feedback_action", required=True)
    evaluation.add_parser("validate")
    gate = evaluation.add_parser("gate")
    gate.add_argument("--harness", type=Path, required=True)
    gate.add_argument("--baseline", type=Path)
    export = sub.add_parser("export")
    export.add_argument(
        "--format", choices=("jsonl", "csv", "pairs", "repairs", "corrections"), default="jsonl"
    )
    export.add_argument("--out", type=Path)
    export.add_argument("--since")
    collect = sub.add_parser("gc")
    collect.add_argument("--as-of")
    ingest = sub.add_parser("ingest-trace")
    ingest.add_argument("file", type=Path)
    claude = sub.add_parser("ingest-claude")
    claude.add_argument("paths", type=Path, nargs="+")
    codex = sub.add_parser("ingest-codex")
    codex.add_argument("paths", type=Path, nargs="+")
    trial = sub.add_parser("trial")
    trial.add_argument("--agent", choices=["codex", "claude"], default="codex")
    trial.add_argument("--repo", type=Path, required=True)
    trial.add_argument("--task", action="append", required=True)
    trial.add_argument("--baseline", type=Path, required=True, help="current instructions")
    trial.add_argument("--candidate", type=Path, required=True, help="edited instructions")
    trial.add_argument("--runs", type=int, default=3, help="runs per arm and task")
    trial.add_argument("--timeout", type=int, default=1200, help="seconds per agent run")
    trial.add_argument("--improvement")
    trial.add_argument("--confirm-spend", action="store_true")


def _interview_flags(parser) -> None:
    parser.add_argument("--session")
    parser.add_argument("--problem")
    parser.add_argument("--desired")
    parser.add_argument("--skip-problem", action="store_true")
    parser.add_argument("--skip-desired", action="store_true")
    parser.add_argument("--abort", action="store_true")
    parser.add_argument("--diagnosis-file", type=Path)


def _analyzer(path: Path | None):
    if path is None:
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("Diagnosis file must be UTF-8 JSON") from error
    if not isinstance(payload, dict):
        raise ValueError("Diagnosis file must be a JSON object")
    return FileAnalyzer(payload)


def _harness_text(args) -> str | None:
    if args.harness_file and args.harness_text:
        raise ValueError("Pass either a harness file or harness text")
    if args.harness_file:
        if args.harness_file.is_symlink():
            raise ValueError("Harness file must not be a symbolic link")
        return args.harness_file.read_text(encoding="utf-8")
    return args.harness_text


def dispatch(args):
    log = FeedbackLog(args.data_dir)
    command = args.feedback_command
    action = getattr(args, "feedback_action", None)
    if command == "session" and action == "start":
        return log.start_session(
            text=_harness_text(args),
            harness_version=args.harness_version,
            model=args.model,
        )
    if command == "session" and action == "end":
        return log.end_session(args.session)
    if command == "note":
        return log.note(args.text, args.session)
    if command == "record":
        return log.record_call(
            args.session,
            tool=args.tool,
            command=args.command_text,
            exit_code=args.exit_code,
            stdout=args.stdout,
            stderr=args.stderr,
            duration_ms=args.duration_ms,
            outcome=args.outcome,
            tool_use_id=args.tool_use_id,
        )
    if command == "report":
        return log.report(args.summary, args.session, failed_tool_use_ids=args.failed_call)
    if command == "bad":
        return log.bad(
            args.session,
            reason=args.reason,
            problem=args.problem,
            desired=args.desired,
            skip_problem=args.skip_problem,
            skip_desired=args.skip_desired,
            aborted=args.abort,
            analyzer=_analyzer(args.diagnosis_file),
        )
    if command == "interview":
        return log.interview(
            args.session,
            problem=args.problem,
            desired=args.desired,
            skip_problem=args.skip_problem,
            skip_desired=args.skip_desired,
            aborted=args.abort,
            analyzer=_analyzer(args.diagnosis_file),
        )
    if command == "diagnose":
        return log.diagnose(args.event, _analyzer(args.diagnosis_file))
    if command == "metrics":
        return log.metrics()
    if command == "events":
        return log.events()
    if command == "calls":
        return log.calls(args.limit)
    if command == "fingerprints" and action == "list":
        return log.fingerprints(args.status)
    if command == "fingerprints" and action in {"resolve", "ignore"}:
        status = "resolved" if action == "resolve" else "ignored"
        return log.set_fingerprint_status(args.id, status, args.note)
    if command == "analyze":
        return log.analyze(min_count=args.min_count)
    if command == "improve" and action == "list":
        return log.improvements()
    if command == "improve" and action == "show":
        found = [item for item in log.improvements() if item["improvement_id"] == args.id]
        if not found:
            raise ValueError("Improvement not found")
        return found[0]
    if command == "improve" and action in {"approve", "reject"}:
        decision = "approved" if action == "approve" else "rejected"
        return log.review_improvement(args.id, decision)
    if command == "replay":
        baseline = load_harness(args.baseline) if args.baseline else None
        return log.replay(
            load_harness(args.harness),
            baseline,
            cases=args.cases,
            improvement_id=args.improvement,
        )
    if command == "eval" and action == "validate":
        return log.validate()
    if command == "eval" and action == "gate":
        return log.gate(
            load_harness(args.harness),
            baseline=str(args.baseline) if args.baseline else None,
        )
    if command == "export":
        return log.write_export(args.format, str(args.out) if args.out else None, since=args.since)
    if command == "gc":
        return log.gc(as_of=args.as_of)
    if command == "ingest-trace":
        if args.file.is_symlink():
            raise ValueError("Trace pack must not be a symbolic link")
        return log.ingest_trace(json.loads(args.file.read_text(encoding="utf-8")))
    if command == "versions":
        return {"prompt": log.version_text(args.show)} if args.show else log.versions()
    if command == "ingest-claude":
        return [log.ingest_claude(path) for path in session_files(args.paths)]
    if command == "trial":
        from .trial import plan, run_trial

        if not args.confirm_spend:
            return plan(repo=args.repo, tasks=args.task, runs=args.runs, agent=args.agent)
        return run_trial(
            log,
            repo=args.repo,
            tasks=args.task,
            baseline=args.baseline.read_text(encoding="utf-8"),
            candidate=args.candidate.read_text(encoding="utf-8"),
            runs=args.runs,
            agent=args.agent,
            timeout=args.timeout,
            improvement_id=args.improvement,
        )
    if command == "ingest-codex":
        # Codex files rollouts under year/month/day folders.
        return [log.ingest_codex(path) for path in session_files(args.paths, recursive=True)]
    raise ValueError("Unknown feedback command")


def session_files(paths: list[Path], *, recursive: bool = False) -> list[Path]:
    """Expand each path: a .jsonl file as is, a directory to the .jsonl files in it."""
    files = []
    for path in paths:
        if path.is_symlink():
            raise ValueError(f"Session path must not be a symbolic link: {path}")
        if path.is_dir():
            found = path.rglob("*.jsonl") if recursive else path.glob("*.jsonl")
            files.extend(
                sorted(child for child in found if child.is_file() and not child.is_symlink())
            )
        elif path.is_file() and path.suffix == ".jsonl":
            files.append(path)
        else:
            raise ValueError(f"Not a session file or folder: {path}")
    return files

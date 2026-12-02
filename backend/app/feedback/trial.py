"""Rerun an agent on real tasks under two instruction files and compare its failure rates.

Each run works in a fresh `git clone` of the repository (committed files only), with the arm's
instructions written as the clone's AGENTS.md, inside Codex's workspace-write sandbox. The
session Codex records is imported as kind "trial", which the main metric leaves out, and the
two arms are compared on failure streaks per 100 tool calls with Wilson 95% intervals.

Runs spend model usage on the person's account, so nothing runs without `confirm_spend`.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

from .metrics import _rate

MAX_RUNS = 10
MAX_TASKS = 5
ARMS = ("baseline", "candidate")
Runner = Callable[[list[str], int], tuple[int, str]]


def run_command(command: list[str], timeout: int) -> tuple[int, str]:
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as expired:
        stdout = expired.stdout.decode() if isinstance(expired.stdout, bytes) else expired.stdout
        return 124, stdout or ""
    return done.returncode, done.stdout


def plan(*, repo: Path, tasks: list[str], runs: int, agent: str) -> dict:
    if agent != "codex":
        raise ValueError("Trials run Codex (`codex exec`); no other agent CLI is supported yet")
    if not 1 <= runs <= MAX_RUNS:
        raise ValueError(f"Runs per arm and task must be between 1 and {MAX_RUNS}")
    if not 1 <= len(tasks) <= MAX_TASKS or not all(task.strip() for task in tasks):
        raise ValueError(f"Give between 1 and {MAX_TASKS} non-empty tasks")
    probe = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        raise ValueError("The trial repository must be a git repository")
    return {
        "agent": agent,
        "repo": str(repo),
        "tasks": tasks,
        "runs_per_arm_and_task": runs,
        "agent_runs": 2 * runs * len(tasks),
        "spends_model_usage": True,
        "next_step": "Pass --confirm-spend to run. Each agent run uses your Codex account.",
    }


def _events(stdout: str) -> tuple[str | None, dict]:
    thread, usage = None, {}
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "thread.started":
            thread = event.get("thread_id")
        elif event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
            for key, value in event["usage"].items():
                if isinstance(value, int):
                    usage[key] = usage.get(key, 0) + value
    return thread, usage


def run_trial(
    log,
    *,
    repo: Path,
    tasks: list[str],
    baseline: str,
    candidate: str,
    runs: int = 3,
    agent: str = "codex",
    timeout: int = 1200,
    improvement_id: str | None = None,
    runner: Runner = run_command,
    codex_home: Path | None = None,
) -> dict:
    """Run every task `runs` times per arm, alternating arms, and compare the two."""
    planned = plan(repo=repo, tasks=tasks, runs=runs, agent=agent)
    fingerprint = log.improvement_fingerprint(improvement_id) if improvement_id else None
    home = codex_home or Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    instructions = {"baseline": baseline, "candidate": candidate}
    results: dict[str, list[dict]] = {arm: [] for arm in ARMS}
    for _ in range(runs):
        for task in tasks:
            for arm in ARMS:
                results[arm].append(
                    _one_run(log, repo, task, instructions[arm], timeout, runner, home, fingerprint)
                )
    arms = {arm: _summary(log, results[arm], fingerprint) for arm in ARMS}
    report = {"plan": planned, "arms": arms, "verdict": _verdict(arms)}
    if improvement_id:
        log.observe_improvement(improvement_id, {"trial": report["verdict"], "arms": arms})
    return report


def _one_run(log, repo, task, instructions, timeout, runner, home, fingerprint) -> dict:
    with tempfile.TemporaryDirectory(prefix="agent-me-trial-") as scratch:
        work = Path(scratch) / "work"
        subprocess.run(
            ["git", "clone", "--quiet", "--no-hardlinks", str(repo), str(work)],
            check=True,
            capture_output=True,
        )
        (work / "AGENTS.md").write_text(instructions, encoding="utf-8")
        command = ["codex", "exec", "--json", "--sandbox", "workspace-write", "-C", str(work), task]
        code, stdout = runner(command, timeout)
    thread, usage = _events(stdout)
    found = sorted((home / "sessions").rglob(f"rollout-*{thread}.jsonl")) if thread else []
    if not found:
        return {"exit_code": code, "session_id": None, "usage": usage}
    imported = log.ingest_codex(found[-1], kind="trial")
    return {"exit_code": code, "session_id": imported["session_id"], "usage": usage}


def _summary(log, runs: list[dict], fingerprint: str | None) -> dict:
    sessions = [run["session_id"] for run in runs if run["session_id"]]
    counts = log.trial_counts(sessions, fingerprint)
    usage: dict[str, int] = {}
    for run in runs:
        for key, value in run["usage"].items():
            usage[key] = usage.get(key, 0) + value
    return {
        "runs": len(runs),
        "runs_with_session": len(sessions),
        "calls": counts["calls"],
        "errors": counts["errors"],
        "streak_rate": _rate(counts["streaks"], counts["calls"]),
        "runs_with_fingerprint": counts["fingerprint_sessions"] if fingerprint else None,
        "usage": usage,
    }


def _verdict(arms: dict) -> str:
    base, cand = arms["baseline"]["streak_rate"], arms["candidate"]["streak_rate"]
    if base["rate"] is None or cand["rate"] is None:
        return "No tool calls were recorded in one arm; nothing to compare."
    if cand["high"] < base["low"]:
        return "The candidate had fewer failure streaks per 100 calls (95% intervals apart)."
    if cand["low"] > base["high"]:
        return "The candidate had more failure streaks per 100 calls (95% intervals apart)."
    return (
        "No clear difference at this sample size: the 95% intervals overlap. "
        "More runs or more tasks would narrow them."
    )

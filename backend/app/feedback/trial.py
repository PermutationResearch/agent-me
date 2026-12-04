"""Rerun an agent on real tasks under two instruction files and compare its failure rates.

Each run works in a fresh `git clone` of the repository (committed files only), with the arm's
instructions written as the file the agent reads (AGENTS.md for Codex, CLAUDE.md for Claude
Code), inside the agent's own sandbox. The session the agent records is imported as kind
"trial", which the main metric leaves out, and the two arms are compared on failure streaks
per 100 tool calls with Wilson 95% intervals.

Runs spend model usage on the person's account, so nothing runs without `confirm_spend`.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .metrics import _rate

MAX_RUNS = 10
MAX_TASKS = 5
ARMS = ("baseline", "candidate")
Runner = Callable[[list[str], int, Path], tuple[int, str]]
# Claude Code's built-in sandbox: Bash may write only inside the clone (and $TMPDIR), runs
# sandboxed commands without asking, never retries outside the sandbox, and refuses to start
# where the sandbox is unavailable.
CLAUDE_SETTINGS = {
    "sandbox": {
        "enabled": True,
        "autoAllowBashIfSandboxed": True,
        "allowUnsandboxedCommands": False,
        "failIfUnavailable": True,
    }
}


@dataclass(frozen=True)
class Agent:
    name: str
    instructions_file: str
    home_variable: str
    home_default: str


AGENTS = {
    "codex": Agent("codex", "AGENTS.md", "CODEX_HOME", ".codex"),
    "claude": Agent("claude", "CLAUDE.md", "CLAUDE_CONFIG_DIR", ".claude"),
}


def run_command(command: list[str], timeout: int, cwd: Path) -> tuple[int, str]:
    try:
        done = subprocess.run(
            command, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False
        )
    except FileNotFoundError as missing:
        raise ValueError(f"`{command[0]}` is not installed or not on PATH") from missing
    except subprocess.TimeoutExpired as expired:
        stdout = expired.stdout.decode() if isinstance(expired.stdout, bytes) else expired.stdout
        return 124, stdout or ""
    return done.returncode, done.stdout


def plan(*, repo: Path, tasks: list[str], runs: int, agent: str) -> dict:
    if agent not in AGENTS:
        raise ValueError(f"Trials run {' or '.join(sorted(AGENTS))}; {agent!r} is not supported")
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
        "instructions_file": AGENTS[agent].instructions_file,
        "repo": str(repo),
        "tasks": tasks,
        "runs_per_arm_and_task": runs,
        "agent_runs": 2 * runs * len(tasks),
        "spends_model_usage": True,
        "next_step": f"Pass --confirm-spend to run. Each agent run uses your {agent} account.",
    }


def _events(stdout: str) -> list[dict]:
    events = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _add_usage(total: dict, usage) -> None:
    if isinstance(usage, dict):
        for key, value in usage.items():
            if isinstance(value, int) and not isinstance(value, bool):
                total[key] = total.get(key, 0) + value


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
    agent_home: Path | None = None,
) -> dict:
    """Run every task `runs` times per arm, alternating arms, and compare the two."""
    planned = plan(repo=repo, tasks=tasks, runs=runs, agent=agent)
    spec = AGENTS[agent]
    fingerprint = log.improvement_fingerprint(improvement_id) if improvement_id else None
    home = agent_home or Path(os.environ.get(spec.home_variable) or Path.home() / spec.home_default)
    instructions = {"baseline": baseline, "candidate": candidate}
    results: dict[str, list[dict]] = {arm: [] for arm in ARMS}
    for _ in range(runs):
        for task in tasks:
            for arm in ARMS:
                results[arm].append(
                    _one_run(log, spec, repo, task, instructions[arm], timeout, runner, home)
                )
    arms = {arm: _summary(log, results[arm], fingerprint) for arm in ARMS}
    report = {"plan": planned, "arms": arms, "verdict": _verdict(arms)}
    if improvement_id:
        log.observe_improvement(improvement_id, {"trial": report["verdict"], "arms": arms})
    return report


def _one_run(log, spec: Agent, repo, task, instructions, timeout, runner, home) -> dict:
    with tempfile.TemporaryDirectory(prefix="agent-me-trial-") as scratch:
        work = Path(scratch) / "work"
        subprocess.run(
            ["git", "clone", "--quiet", "--no-hardlinks", str(repo), str(work)],
            check=True,
            capture_output=True,
        )
        (work / spec.instructions_file).write_text(instructions, encoding="utf-8")
        if spec.name == "codex":
            command = ["codex", "exec", "--json", "--sandbox", "workspace-write"]
            command += ["-C", str(work), task]
        else:
            session = str(uuid.uuid4())
            command = ["claude", "-p", task, "--output-format", "stream-json", "--verbose"]
            command += ["--session-id", session, "--permission-mode", "acceptEdits"]
            command += ["--settings", json.dumps(CLAUDE_SETTINGS)]
            # Leave the person's MCP servers out of both arms.
            command += ["--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}']
        code, stdout = runner(command, timeout, work)
    events = _events(stdout)
    usage: dict[str, int] = {}
    if spec.name == "codex":
        thread = next(
            (e.get("thread_id") for e in events if e.get("type") == "thread.started"), None
        )
        for event in events:
            if event.get("type") == "turn.completed":
                _add_usage(usage, event.get("usage"))
        pattern = f"sessions/**/rollout-*{thread}.jsonl" if thread else None
    else:
        for event in events:
            if event.get("type") == "result":
                _add_usage(usage, event.get("usage"))
        pattern = f"projects/*/{session}.jsonl"
    found = sorted(home.glob(pattern)) if pattern else []
    if not found:
        return {"exit_code": code, "session_id": None, "usage": usage}
    reader = log.ingest_codex if spec.name == "codex" else log.ingest_claude
    imported = reader(found[-1], kind="trial")
    return {"exit_code": code, "session_id": imported["session_id"], "usage": usage}


def _summary(log, runs: list[dict], fingerprint: str | None) -> dict:
    sessions = [run["session_id"] for run in runs if run["session_id"]]
    counts = log.trial_counts(sessions, fingerprint)
    usage: dict[str, int] = {}
    for run in runs:
        _add_usage(usage, run["usage"])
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

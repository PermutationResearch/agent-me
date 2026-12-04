"""Offline replay and the regression gate.

The runner does not execute a shell and does not call a model. A candidate harness
declares the repair it claims for a fingerprint, or the task result it claims for
an eval task. A human still approves any edit.
"""

from __future__ import annotations

import json
from pathlib import Path

LIMITS = (
    "Offline replay compares a declared repair with the recorded failure. It does not reproduce "
    "the original machine.",
    "No shell, sandbox, or model call runs. A repair that is not declared counts as the original "
    "failure recurring.",
    "Only the recorded turn is graded. Later corrections are not simulated.",
    "A desired outcome is met only when that text appears in the repaired stdout.",
    "The result is evidence for a person. It does not merge a prompt.",
)


def tasks_root() -> Path:
    candidate = Path(__file__).resolve().parents[2] / "evals" / "feedback"
    if candidate.is_dir():
        return candidate
    raise FileNotFoundError("Feedback eval tasks are missing from backend/evals/feedback")


def load_harness(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("Harness file must be UTF-8 JSON") from error
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("prompt"), str)
        or not payload["prompt"].strip()
    ):
        raise ValueError("Harness file must contain a non-empty prompt string")
    if not isinstance(payload.get("repairs", {}), dict) or not isinstance(
        payload.get("tasks", {}), dict
    ):
        raise ValueError("Harness repairs and tasks must be objects")
    payload.setdefault("repairs", {})
    payload.setdefault("tasks", {})
    return payload


def _satisfies(desired: str, stdout: str) -> bool:
    return bool(desired.strip()) and desired.casefold() in stdout.casefold()


def _check(result: dict, check: dict) -> bool:
    if "exit_code" in check and result.get("exit_code") != check["exit_code"]:
        return False
    if "stdout_contains" in check and check["stdout_contains"] not in (result.get("stdout") or ""):
        return False
    excluded = check.get("stderr_excludes")
    return not (excluded and excluded in (result.get("stderr") or ""))


def replay_report(cases: list[dict], candidate: dict, baseline: dict | None = None) -> dict:
    baseline = baseline or {"prompt": "", "repairs": {}}
    results = []
    dropped = []
    for case in cases:
        if not case.get("transcript_available"):
            dropped.append({"feedback_id": case["feedback_id"], "reason": "transcript purged"})
            continue
        desired = case.get("desired_outcome") or ""
        if desired and _satisfies(desired, case.get("stdout") or ""):
            dropped.append(
                {
                    "feedback_id": case["feedback_id"],
                    "reason": "recorded output already meets the desired outcome",
                }
            )
            continue
        for arm, harness in (("candidate", candidate), ("baseline", baseline)):
            repair = (harness.get("repairs") or {}).get(case.get("fingerprint_id") or "")
            if repair:
                stdout = str(repair.get("stdout") or "")
                exit_code = int(repair.get("exit_code", 0))
                recurred = 0
            else:
                stdout = case.get("stdout") or ""
                exit_code = case.get("exit_code")
                recurred = 1 if case.get("is_error") else 0
            if not desired:
                verdict = None
            elif recurred and not _satisfies(desired, stdout):
                verdict = "not_met"
            elif _satisfies(desired, stdout):
                verdict = "met"
            else:
                verdict = "partly"
            results.append(
                {
                    "case_ref": case["feedback_id"],
                    "arm": arm,
                    "recurred": recurred,
                    "completed": 1,
                    "check_passed": None,
                    "grader_verdict": verdict,
                    "sandbox_limited": 0,
                    "exit_code": exit_code,
                }
            )
    summary = {
        arm: {"met": 0, "partly": 0, "not_met": 0, "inconclusive": 0, "recurred": 0, "cases": 0}
        for arm in ("candidate", "baseline")
    }
    for row in results:
        bucket = summary[row["arm"]]
        bucket["cases"] += 1
        bucket["recurred"] += row["recurred"]
        if row["grader_verdict"] in bucket:
            bucket[row["grader_verdict"]] += 1
    regressions = []
    by_case: dict[str, dict] = {}
    for row in results:
        by_case.setdefault(row["case_ref"], {})[row["arm"]] = row["grader_verdict"]
    for case_ref, verdicts in by_case.items():
        if verdicts.get("baseline") == "met" and verdicts.get("candidate") != "met":
            regressions.append(case_ref)
    return {
        "results": results,
        "summary": summary,
        "regressions": regressions,
        "dropped": dropped,
        "limits": list(LIMITS),
    }


def load_tasks(root: Path | None = None) -> list[dict]:
    directory = (root or tasks_root()) / "tasks"
    tasks = []
    for path in sorted(directory.glob("*.json")):
        task = json.loads(path.read_text(encoding="utf-8"))
        task["name"] = task.get("name") or path.stem
        tasks.append(task)
    if not tasks:
        raise ValueError("No feedback eval tasks are checked in")
    return tasks


def validate_tasks(root: Path | None = None) -> dict:
    failures = []
    checked = []
    for task in load_tasks(root):
        failing_passes = _check(task["failing"], task["check"])
        solution_passes = _check(task["solution"], task["check"])
        ok = (not failing_passes) and solution_passes
        checked.append({"name": task["name"], "ok": ok, "flaky": bool(task.get("flaky"))})
        if not ok:
            failures.append(task["name"])
    return {"status": "failed" if failures else "ok", "tasks": checked, "failures": failures}


def gate(harness: dict, *, root: Path | None = None, baseline_path: Path | None = None) -> dict:
    root = root or tasks_root()
    baseline_file = baseline_path or (root / "baseline.json")
    baseline = json.loads(baseline_file.read_text(encoding="utf-8"))
    tasks = [task for task in load_tasks(root) if not task.get("flaky")]
    if not tasks:
        raise ValueError("The eval gate has no non-flaky tasks")
    results = []
    for task in tasks:
        produced = (harness.get("tasks") or {}).get(task["name"], task["failing"])
        results.append({"name": task["name"], "passed": _check(produced, task["check"])})
    passed = sum(1 for row in results if row["passed"])
    rate = passed / len(tasks)
    base_rows = baseline.get("tasks") or {}
    base_passed = 0
    for task in tasks:
        row = base_rows.get(task["name"])
        if not isinstance(row, dict) or row.get("passed") not in {0, 1}:
            raise ValueError(f"Baseline is missing a 0/1 result for {task['name']}")
        base_passed += int(row["passed"])
    base_rate = base_passed / len(tasks)
    tolerance = 1 / len(tasks)
    ok = rate + 1e-9 >= base_rate - tolerance
    return {
        "status": "ok" if ok else "failed",
        "passed": passed,
        "tasks": len(tasks),
        "rate": rate,
        "baseline_rate": base_rate,
        "tolerance": tolerance,
        "results": results,
        "limits": list(LIMITS),
    }

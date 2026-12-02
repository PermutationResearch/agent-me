# Feedback log

The feedback log records how the local agent used tools, which failures repeated, and what the owner said should have happened. It lives in the same private data directory as the memory database, in `feedback/`, and it is not part of personal memory.

Transcripts are redacted before they are written. The directory is mode `0700` and the database, transcripts, and exports are mode `0600` on POSIX. Redaction is best-effort: review exports before they leave the machine. Confirmed personal memories are unchanged; this log does not rewrite chat history.

Nothing here calls a model. Diagnosis is a deterministic reading of the exit class and stderr, or a JSON file you supply from your own analyzer. Replay compares a harness file you wrote with the recorded failure. It does not run a shell. Approving an improvement stores your decision. It does not edit a prompt file.

## Commands

From the repository root, after `make setup` or an existing `.venv`:

```bash
PYTHONPATH=backend .venv/bin/python -m app.agent_cli --data-dir private feedback session start
PYTHONPATH=backend .venv/bin/python -m app.agent_cli --data-dir private feedback note --text "Build the project"
PYTHONPATH=backend .venv/bin/python -m app.agent_cli --data-dir private feedback record \
  --tool bash --command "cargo build" --exit-code 127 --stderr "cargo: command not found" --duration-ms 12
PYTHONPATH=backend .venv/bin/python -m app.agent_cli --data-dir private feedback bad \
  --reason "still broken" --problem "cargo was not on PATH" --desired "the build finishes"
PYTHONPATH=backend .venv/bin/python -m app.agent_cli --data-dir private feedback metrics
PYTHONPATH=backend .venv/bin/python -m app.agent_cli --data-dir private feedback analyze
PYTHONPATH=backend .venv/bin/python -m app.agent_cli --data-dir private feedback export --format pairs
PYTHONPATH=backend .venv/bin/python -m app.agent_cli --data-dir private feedback eval validate
```

Use the same `--data-dir` you already pass to `agent_cli`. `private/` is the directory created by `python3 scripts/init_personal.py`. On a Mac that path is wherever you keep the checkout; the commands do not need a Linux sandbox.

`--problem` confirms or corrects the failure. `--desired` is the outcome you wanted. Either may be omitted or skipped with `--skip-problem` / `--skip-desired`. `--abort` stops the remaining questions. A line such as `ugh` or `this is wrong`, after at least one recorded tool call, returns `interview_required`; finish it with `feedback interview --problem ... --desired ...`.

`feedback report --summary "..."` is the model-style report. A repeated failure in the same streak returns `already recorded`. `/bad` and an interview always keep their own row.

Exit 127, exit 126, timeouts, and other harness faults open one automatic diagnosis on the first occurrence. Other non-zero exits open one diagnosis on the third failure in a streak. A success resets the streak. `git checkout --`, `git restore`, and the other explicit undo commands are recorded as struggle, separately from the exit-code streak.

## Metric

`feedback metrics` reports, per prompt version:

- failure streaks per 100 tool calls (the number to drive down);
- mean streak length, error rate, and hard-failure rate;
- struggle and frustration rates, with a Wilson 95% interval when the count does not exceed the number of calls.

Replay and eval sessions are excluded. Denied and unstructured trace rows are excluded. Local `tasks.create`, `tasks.complete`, and `notes.create` executions are included after they actually run. The stored result is the table, id, and revision, not the note body.

## Improvement records

`feedback analyze` groups diagnosed fingerprints and writes a proposed improvement: root cause, the suggested harness sentence, why it was proposed, the predicted outcome, and the event ids it came from. A second analyze does not duplicate an open proposal.

```bash
PYTHONPATH=backend .venv/bin/python -m app.agent_cli --data-dir private feedback improve approve IMPROVEMENT_ID
```

`reject` records the opposite decision. Neither command edits a file.

To supply your own analyzer, pass `--diagnosis-file` to `feedback diagnose` or `feedback bad`. The file is a JSON object with `category`, `root_cause_hypothesis`, `evidence`, `agent_claim_assessment`, `fix_target`, `suggested_fix`, and `confidence`. Invalid files are stored as `schema_invalid` and are left out of ranking.

## Replay and the eval gate

A candidate harness is JSON:

```json
{
  "prompt": "Check PATH before retrying a missing command.",
  "repairs": {
    "FINGERPRINT": {"exit_code": 0, "stdout": "the build finishes", "stderr": ""}
  },
  "tasks": {
    "command-not-found": {"exit_code": 0, "stdout": "Finished", "stderr": ""}
  }
}
```

`repairs` is used by replay. `tasks` is used by the gate. A fingerprint with no repair counts as the original failure.

```bash
PYTHONPATH=backend .venv/bin/python -m app.agent_cli --data-dir private feedback replay \
  --harness /tmp/candidate.json --improvement IMPROVEMENT_ID
PYTHONPATH=backend .venv/bin/python -m app.agent_cli --data-dir private feedback eval gate \
  --harness /tmp/candidate.json
```

Replay grades interviewed rows whose desired outcome is non-empty. The candidate meets it when that text appears in the repaired stdout. The baseline, unless you pass `--baseline`, has no repairs, so the failure recurs. If the recorded stdout already contains the desired outcome, the case is dropped. If the transcript has been purged, the case is not replayed.

`eval validate` checks the committed tasks in `backend/evals/feedback/tasks`: the failing fixture must fail the check, and the reference solution must pass. No API key is used. `eval gate` compares a candidate's task results with `baseline.json`. The pass rate may fall by at most one task.

Passing `--improvement` after you have approved a proposal stores the replay summary as the observed outcome.

## Export and retention

`feedback export --format jsonl`, `csv`, or `pairs` writes mode `0600` under the feedback directory unless you pass `--out`. Exports are redacted again. `pairs` keeps rows that have a desired outcome: `bad_output` and `desired_outcome`. That file is a training-example candidate, not a training run.

`feedback gc` deletes transcripts for sessions with no feedback event after 30 days, cited chat transcripts after 365 days, and replay/eval transcripts after 30 days. SQLite rows remain, so the metric history stays. A purged transcript cannot be replayed. `feedback session start` also runs this cleanup.

`owner purge` deletes the feedback directory as well as the memory database.

## Importing past sessions

`feedback ingest-claude PATH...` reads Claude Code session files directly. A path is a `.jsonl` file or a folder; a folder means the `.jsonl` files directly inside it, for example one project folder under `~/.claude/projects/`. Nothing leaves the machine, and the rows are redacted as they are written, like live recording.

```bash
PYTHONPATH=backend .venv/bin/python -m app.agent_cli --data-dir private feedback ingest-claude \
  ~/.claude/projects/-Users-me-my-project
```

- Each tool result is matched to its call by `tool_use_id`, so parallel calls keep their own command and outcome.
- A failed shell command keeps its exit code (`Exit code 127`) and Claude Code's separate stdout and stderr. Any other result Claude Code marks as an error counts as a failure with no exit code; an unmarked result counts as a success. An interrupted call counts as `interrupted`.
- A shell call's command is its command line. Any other tool is recorded as its name plus a digest of its input, so different inputs are different calls and file contents or message bodies are not copied into the log.
- Lines the person typed go through the same frustration check as `feedback note`. Text Claude Code or a harness injects (`<system-reminder>`, `isMeta`, compaction summaries) and subagent prompts are skipped. An imported complaint still needs `feedback interview` to become a training pair.
- The system prompt is not in the file. Sessions are versioned as `claude-code <version>`, so the metric compares Claude Code versions, not your own prompt edits.
- A session is imported once. Import finished sessions: calls added to a file after its import are not read.

`feedback ingest-trace PACK.json` reads a portable trace pack, redacts it again, and records tool rows. A second import of the same pack is a no-op. Tool text that contains `exit_code:` and `command:` is stored as a real execution. A Claude Code pack is read the same way as above, except that a pack has no `tool_use_id`: calls and results are paired in order, which misattributes results of parallel calls (in one test on real sessions, 620 of 731 pairs were right). Prefer `ingest-claude` for Claude Code. Tool text from other sources is kept as an unstructured trace and is left out of the failure rate.

## Checks

```bash
.venv/bin/pytest backend/tests/test_feedback.py
.venv/bin/ruff check backend/app/feedback backend/tests/test_feedback.py backend/app/agency.py backend/app/owner_control.py backend/app/agent_cli.py
.venv/bin/ruff format --check backend/app/feedback backend/tests/test_feedback.py
```

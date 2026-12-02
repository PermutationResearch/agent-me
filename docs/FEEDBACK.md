# Feedback log

The feedback log records how the local agent used tools, which failures repeated, and what the owner said should have happened. It lives in the same private data directory as the memory database, in `feedback/`, and it is not part of personal memory.

Transcripts are redacted before they are written. The directory is mode `0700` and the database, transcripts, and exports are mode `0600` on POSIX. Redaction is best-effort: review exports before they leave the machine. Confirmed personal memories are unchanged; this log does not rewrite chat history.

Nothing here calls a model except `feedback trial`, which reruns Codex and only when you pass `--confirm-spend`. Diagnosis is a deterministic reading of the exit class and error text, or a JSON file you supply from your own analyzer. Replay compares a harness file you wrote with the recorded failure; it does not run a shell. Approving an improvement stores your decision. It does not edit a prompt file.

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

Exit 127, exit 126, timeouts, and other harness faults open one automatic diagnosis on the first occurrence. Other non-zero exits open one diagnosis on the third failure in a streak. A success resets the streak. `git checkout --`, `git restore`, and the other explicit undo commands are recorded as struggle, separately from the exit-code streak. Calling the same command three times counts as a retry loop only when at least one of those calls failed: a status call repeated with the same answer is not a struggle.

A failure is grouped by its error class and the program that set the exit code. In a compound command that is the last statement, skipping heredoc bodies and trailing output filters such as `| tail -5`, and the program is named without its path: `cd /repo && ~/.cargo/bin/cargo build 2>&1 | tail` is `cargo build`.

The offline diagnosis recognises missing commands and modules, wrong paths, OS permission errors, timeouts, permission-rule and hook refusals, and tool protocol errors such as editing a file before reading it or sending invalid input. A command run with `2>&1` is diagnosed from stdout. A failure with no error text at all (a search that found nothing) gets no proposed sentence.

## Metric

`feedback metrics` reports, per prompt version:

- failure streaks per 100 tool calls (the number to drive down);
- mean streak length, error rate, and hard-failure rate;
- struggle and frustration rates, with a Wilson 95% interval when the count does not exceed the number of calls.

Replay and eval sessions are excluded. Denied and unstructured trace rows are excluded. Local `tasks.create`, `tasks.complete`, and `notes.create` executions are included after they actually run. The stored result is the table, id, and revision, not the note body.

## Improvement records

`feedback analyze` writes proposed improvements: root cause, the suggested harness sentence, why it was proposed, the predicted outcome, and where the evidence came from. It drafts one for each diagnosed fingerprint, and one for each open fingerprint seen in two or more sessions even if no diagnosis fired (an agent that makes the same mistake once a day never fails three times in a row). Drafts that propose no change are dropped. Proposals are ranked by weight, and a second analyze does not duplicate an open proposal.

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

Replay and the gate grade results that the candidate file states itself. They check consistency; they do not show that an instruction change helps. `feedback trial` does.

## Trials: rerunning the agent

`feedback trial` runs Codex on real tasks under your current instructions and under a candidate, and compares the failure rates. Without `--confirm-spend` it prints the plan and runs nothing.

```bash
PYTHONPATH=backend .venv/bin/python -m app.agent_cli --data-dir private feedback trial \
  --repo ~/my-project --task "Run the tests and fix the first failure" \
  --baseline AGENTS.md --candidate AGENTS.candidate.md --runs 3 --improvement IMPROVEMENT_ID
```

- Each run works in a fresh `git clone` of `--repo`: committed files only, so uncommitted and untracked files never reach the agent. The arm's file is written as the clone's `AGENTS.md`, and Codex runs with `--sandbox workspace-write`. The clone is deleted after the run.
- Runs alternate between the two arms. Each Codex session is imported as kind `trial`, which `feedback metrics` leaves out, and stays in Codex's own `~/.codex/sessions`.
- The report gives, per arm, calls, failures, failure streaks per 100 calls with a Wilson 95% interval, the runs in which the improvement's fingerprint recurred, and the token usage Codex reported. The verdict says the candidate is better or worse only when the two intervals do not overlap; otherwise it says the sample is too small.
- Every run spends model usage on your Codex account: `--runs` times two arms times the number of tasks. At most 10 runs and 5 tasks.
- Only Codex is supported. Your global Codex configuration (`~/.codex/AGENTS.md`, MCP servers) applies to both arms alike.

## Export and retention

`feedback export --format jsonl`, `csv`, `pairs`, or `repairs` writes mode `0600` under the feedback directory unless you pass `--out`. Exports are redacted again. These files are training-example candidates, not a training run; review them before use.

- `pairs` keeps rows that have a desired outcome from an interview: `bad_output` and `desired_outcome`.
- `repairs` needs no interview. It pairs a failed shell command with the agent's own fix later in the same session: `failed_command`, `error`, `fixed_command`. The fix runs the same program within six calls, differs from the failed command, and shares at least half its words with it; an identical retry that passes is not a fix. Non-shell calls are skipped.

`feedback gc` deletes transcripts for sessions with no feedback event after 30 days, cited chat transcripts after 365 days, and replay/eval transcripts after 30 days. SQLite rows remain, so the metric history stays. A purged transcript cannot be replayed. `feedback session start` also runs this cleanup.

`owner purge` deletes the feedback directory as well as the memory database.

## Importing past sessions

`feedback ingest-claude PATH...` reads Claude Code session files and `feedback ingest-codex PATH...` reads Codex rollout files. Both write the same rows as live recording.

For `ingest-claude`, a path is a `.jsonl` file or a folder; a folder means the `.jsonl` files directly inside it, for example one project folder under `~/.claude/projects/`. Nothing leaves the machine, and the rows are redacted as they are written, like live recording.

```bash
PYTHONPATH=backend .venv/bin/python -m app.agent_cli --data-dir private feedback ingest-claude \
  ~/.claude/projects/-Users-me-my-project
```

- Each tool result is matched to its call by `tool_use_id`, so parallel calls keep their own command and outcome.
- A failed shell command keeps its exit code (`Exit code 127`) and Claude Code's separate stdout and stderr. Any other result Claude Code marks as an error counts as a failure with no exit code; an unmarked result counts as a success. An interrupted call counts as `interrupted`.
- A shell call's command is its command line. Any other tool is recorded as its name plus a digest of its input, so different inputs are different calls and file contents or message bodies are not copied into the log.
- Lines the person typed go through the same frustration check as `feedback note`. Text Claude Code or a harness injects (`<system-reminder>`, `isMeta`, compaction summaries) and subagent prompts are skipped. An imported complaint still needs `feedback interview` to become a training pair.
- The prompt version is the instruction files Claude Code loaded and wrote into the session (`CLAUDE.md`, `CLAUDE.local.md`, `AGENTS.md`, not the auto-memory), redacted. Editing one of them starts a new version, so the metric compares your instruction edits. A session without that block is versioned by `claude-code <version>`. `feedback versions` lists each version with its files and session count, and `feedback versions --show ID` prints its text.
- A session is imported once. Import finished sessions: calls added to a file after its import are not read.

`feedback ingest-codex PATH...` reads Codex rollouts; a folder is searched recursively, so `~/.codex/sessions` works as is.

- Results are matched to calls by `call_id`.
- A code-mode `exec` script can run several shell commands. Each becomes its own call when the commands in the script line up with the `exit_code` results in its output; otherwise the script is one call. `Script failed` is a failure.
- The older shell tool reads `Process exited with code N`.
- Codex does not mark failed results of non-shell tools, so those count as successes.
- The AGENTS.md text Codex loaded (`<INSTRUCTIONS>`) sets the prompt version, labelled `codex <version>`. Subagent prompts are not treated as the person speaking.

`feedback ingest-trace PACK.json` reads a portable trace pack, redacts it again, and records tool rows. A second import of the same pack is a no-op. Tool text that contains `exit_code:` and `command:` is stored as a real execution. A Claude Code pack is read the same way as above, except that a pack has no `tool_use_id`: calls and results are paired in order, which misattributes results of parallel calls (in one test on real sessions, 620 of 731 pairs were right). Prefer `ingest-claude` for Claude Code. Tool text from other sources is kept as an unstructured trace and is left out of the failure rate.

## Checks

```bash
.venv/bin/pytest backend/tests/test_feedback.py
.venv/bin/ruff check backend/app/feedback backend/tests/test_feedback.py backend/app/agency.py backend/app/owner_control.py backend/app/agent_cli.py
.venv/bin/ruff format --check backend/app/feedback backend/tests/test_feedback.py
```

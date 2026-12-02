"""Default harness text for local tool recording and prompt-version hashes."""

import hashlib

DEFAULT_HARNESS = (
    "Agent-Me records local tool and command executions for the owner. "
    "A non-zero exit is a failure unless the command's normal result uses that status. "
    "Report repeated failures and frustrated corrections; do not apply prompt edits automatically."
)

AGENCY_HARNESS = (
    "Agent-Me local tools: tasks.create, tasks.complete, notes.create. "
    "Effects require a separate owner approval and are not shell commands."
)


def prompt_version(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]

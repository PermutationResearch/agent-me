"""Local failure log for the owner workspace.

Transcripts are redacted before they are written. Structured rows live in
``feedback/feedback.sqlite3`` beside the memory database, not inside it.
"""

from .store import FeedbackLog, erase_feedback

__all__ = ["FeedbackLog", "erase_feedback"]

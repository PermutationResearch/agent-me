"""Write-time redaction for feedback transcripts and exports.

Markers match the browser trace reviewer. A second pass is a no-op, and existing
markers are left untouched so secret values cannot be reconstructed from them.
"""

from __future__ import annotations

import json
import os
import re

MARKER = re.compile(r"\[redacted(?::[a-z0-9_]+)?\]")
SECRET_NAME = re.compile(
    r"(?i)(?:key|token|secret|passw(?:or)?d|credential|auth|cookie|session|private)"
)
SENSITIVE_KEYS = {
    "accesstoken",
    "apikey",
    "authorization",
    "bearertoken",
    "clientsecret",
    "cookie",
    "credential",
    "databasepassword",
    "idtoken",
    "oauthtoken",
    "password",
    "passwordhash",
    "passwd",
    "privatekey",
    "refreshtoken",
    "secret",
    "secretaccesskey",
    "sessionkey",
    "signingsecret",
    "webhooksecret",
}


def _assignment(match: re.Match[str]) -> str:
    prefix = match.group(1) + match.group(2) + match.group(3)
    value = match.group(4)
    if value[:1] in "\"'":
        return f"{prefix}{value[0]}[redacted]{value[0]}"
    return prefix + "[redacted]"


PATTERNS = (
    (
        re.compile(
            r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"
            r"[\s\S]*?-----END (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"
        ),
        "[redacted:private_key]",
    ),
    (
        re.compile(
            r"data:(?:image|audio|video)/[^\s\"'<>;,]+(?:;[^\s\"'<>;,]+)*;base64,[a-z0-9+/=_-]+",
            re.I,
        ),
        "[redacted:media]",
    ),
    (
        re.compile(r"\b(https?|postgres(?:ql)?|mysql|mongodb|redis)://[^\s/:@]+:[^\s/@]+@", re.I),
        r"\1://[redacted]@",
    ),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|secret(?:[_-]?access[_-]?)?key|token|secret|password|passwd)"
            r"(\"?)(\s*[:=]\s*)"
            r"("
            r"\"(?!\[redacted)[^\"]*\""
            r"|'(?!\[redacted)[^']*'"
            r"|(?!\[redacted)(?![\"'])\S+"
            r")"
        ),
        _assignment,
    ),
    (
        re.compile(r"(?i)\b(authorization\s*:\s*(?:bearer|basic|token)\s+)(?!\[redacted)\S+"),
        r"\1[redacted]",
    ),
    (
        re.compile(r"(?i)\b(bearer\s+)(?!\[redacted)[A-Za-z0-9._~+/-]{8,}={0,2}"),
        r"\1[redacted]",
    ),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_-]{8,}\b"), "[redacted:anthropic_key]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), "[redacted:openai_key]"),
    (
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
        "[redacted:github_token]",
    ),
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), "[redacted:aws_access_key]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "[redacted:slack_token]"),
    (re.compile(r"\bAIza[A-Za-z0-9_-]{30,}\b"), "[redacted:google_api_key]"),
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b"), "[redacted:gitlab_token]"),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
        "[redacted:jwt]",
    ),
    (re.compile(r"/(?:Users|home)/[^/\s\\\"']+"), "$HOME"),
    (re.compile(r"[A-Za-z]:\\Users\\[^\\\s\"']+", re.I), "$HOME"),
    (
        re.compile(r"\b[A-Z0-9._%+-]{1,64}@[A-Z0-9.-]{1,253}\.[A-Z]{2,63}\b", re.I),
        "[redacted:email]",
    ),
)


def _sensitive_key(key: str) -> bool:
    compact = re.sub(r"[^a-z0-9]", "", key.lower())
    return (
        compact in SENSITIVE_KEYS
        or compact.startswith("authorization")
        or compact.endswith(
            (
                "accesstoken",
                "refreshtoken",
                "bearertoken",
                "clientsecret",
                "privatekey",
                "secretkey",
            )
        )
    )


def _scrub_json(value, counts):
    if isinstance(value, list):
        return [_scrub_json(item, counts) for item in value]
    if isinstance(value, dict):
        cleaned = {}
        for key, child in value.items():
            if (
                _sensitive_key(str(key))
                and child not in (None, "")
                and not (isinstance(child, str) and MARKER.fullmatch(child))
            ):
                counts[0] += 1
                cleaned[key] = "[redacted]"
            else:
                cleaned[key] = _scrub_json(child, counts)
        return cleaned
    return value


def _map_unprotected(text: str, transform):
    count = 0
    parts = []
    position = 0
    for match in MARKER.finditer(text):
        updated, found = transform(text[position : match.start()])
        count += found
        parts.append(updated)
        parts.append(match.group(0))
        position = match.end()
    updated, found = transform(text[position:])
    count += found
    parts.append(updated)
    return "".join(parts), count


class Redactor:
    """Replace secret literals and known sensitive patterns before a write."""

    def __init__(self, environ: dict[str, str] | None = None):
        source = os.environ if environ is None else environ
        literals = []
        for name, value in source.items():
            if not SECRET_NAME.search(name) or len(value) < 6 or len(value) > 100_000:
                continue
            literals.append(value)
        literals.sort(key=len, reverse=True)
        self.literals = tuple(dict.fromkeys(literals))

    def redact(self, text: str) -> tuple[str, int]:
        if not text:
            return text, 0
        count = 0
        output = text
        if output.lstrip()[:1] in "[{":
            try:
                parsed = json.loads(output)
            except (json.JSONDecodeError, RecursionError, ValueError):
                parsed = None
            if parsed is not None:
                counts = [0]
                cleaned = _scrub_json(parsed, counts)
                if counts[0]:
                    output = json.dumps(cleaned, ensure_ascii=False)
                    count += counts[0]

        def apply_literals(chunk: str) -> tuple[str, int]:
            found = 0
            updated = chunk
            for secret in self.literals:
                pieces = []
                start = 0
                while True:
                    index = updated.find(secret, start)
                    if index < 0:
                        pieces.append(updated[start:])
                        break
                    pieces.append(updated[start:index])
                    pieces.append("[redacted:env]")
                    found += 1
                    start = index + len(secret)
                updated = "".join(pieces)
            return updated, found

        output, found = _map_unprotected(output, apply_literals)
        count += found

        def apply_patterns(chunk: str) -> tuple[str, int]:
            found = 0
            updated = chunk
            for pattern, replacement in PATTERNS:
                updated, number = pattern.subn(replacement, updated)
                found += number
            return updated, found

        output, found = _map_unprotected(output, apply_patterns)
        return output, count + found

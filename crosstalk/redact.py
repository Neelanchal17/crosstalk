"""Secret redaction applied to everything agents write, before it is stored.

Deliberately conservative: it targets formats that are unambiguously credentials
(well-known token prefixes, private key blocks, credentials embedded in URLs,
``password=...`` assignments) plus email addresses. There is no generic
"high-entropy string" rule, because learnings are full of git SHAs, UUIDs,
hashes and base64 that must survive intact.

Each match is replaced by ``[REDACTED:<kind>]``. Placeholders never match any
pattern, so redaction is idempotent.
"""

from __future__ import annotations

import os
import re

_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private-key", re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.S)),
    ("crosstalk-key", re.compile(r"\bct_[A-Za-z0-9_-]{20,}")),
    ("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("openai-key", re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{20,}")),
    ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}\b")),
    ("aws-secret", re.compile(r"(?i)(aws_secret_access_key\s*[=:]\s*)['\"]?[A-Za-z0-9/+=]{40}['\"]?")),
    ("github-token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{40,})")),
    ("gitlab-token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}")),
    ("slack-token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    ("slack-webhook", re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/_-]+")),
    ("stripe-key", re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    ("npm-token", re.compile(r"\bnpm_[A-Za-z0-9]{36}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    ("bearer-token", re.compile(r"(?i)(\bbearer\s+)(?!\[REDACTED)[A-Za-z0-9._~+/=-]{16,}")),
    # scheme://user:password@host  -> keep scheme/user/host, drop the password
    ("url-password", re.compile(r"(\b[a-z][a-z0-9+.-]*://[^\s:/@]+:)(?!\[REDACTED)[^\s@/]+(@)", re.I)),
    # password = "...", api_key: ..., client_secret=..., etc.
    ("assigned-secret", re.compile(
        r"(?i)(\b[\w.-]*(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|private[_-]?key)"
        r"[\w.-]*\s*[=:]\s*)(['\"]?)(?!\[REDACTED)([^\s'\",;]{4,})\2")),
]

# user@host addresses, but not git-over-ssh remotes like git@github.com:org/repo.git
_EMAIL = re.compile(r"(?<![\w.+-])(?!git@)[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?![\w:])")


def _redact_emails() -> bool:
    return os.environ.get("CROSSTALK_REDACT_EMAILS", "1").lower() not in ("0", "false", "no")


def redact(text: str) -> tuple[str, int]:
    """Return (redacted_text, number_of_redactions)."""
    if not text:
        return text, 0
    total = 0
    for kind, pat in _PATTERNS:
        tag = f"[REDACTED:{kind}]"

        def repl(m: re.Match[str], tag: str = tag, kind: str = kind) -> str:
            if kind in ("aws-secret", "bearer-token"):
                return m.group(1) + tag
            if kind == "url-password":
                return m.group(1) + tag + m.group(2)
            if kind == "assigned-secret":
                return m.group(1) + tag
            return tag

        text, n = pat.subn(repl, text)
        total += n
    if _redact_emails():
        text, n = _EMAIL.subn("[REDACTED:email]", text)
        total += n
    return text, total


def redact_fields(obj: dict, fields: list[str]) -> int:
    """Redact the named string fields of `obj` in place; return the total count."""
    total = 0
    for f in fields:
        v = obj.get(f)
        if isinstance(v, str):
            obj[f], n = redact(v)
            total += n
        elif isinstance(v, list):
            out = []
            for item in v:
                if isinstance(item, str):
                    item, n = redact(item)
                    total += n
                out.append(item)
            obj[f] = out
    return total

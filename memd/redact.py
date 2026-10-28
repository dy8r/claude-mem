"""Redaction at ingest. Runs once, before any text reaches an index; the transcript on disk is untouched.

The doc asks for the Workflow Market leak-scan regex set; that set is not in this repo, so this is a
local equivalent. Swap SECRET_PATTERNS for the team's list when you have it.
"""

import ipaddress
import os
import re

SECRET_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}"),
    re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"),
    re.compile(r"\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{16,}"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-~+/]{20,}=*"),
]
# key = value / "key": "value" for secret-sounding keys; keeps the key so search still finds it.
KEYED_SECRET = re.compile(
    r"""(?ix)
    \b([A-Z0-9_\-]*(?:api[_-]?key|secret|token|passw(?:or)?d|private[_-]?key|access[_-]?key|client[_-]?secret)[A-Z0-9_\-]*)
    (["']?\s*[:=]\s*["']?)
    ([^\s"'`,;}{()\[\]]{12,})
    """
)


def _keyed(m: re.Match) -> str:
    value = m.group(3)
    # Code like `token_count = compute_tokens` is not a secret; random-looking values are.
    looks_random = len(value) >= 20 or (any(c.isdigit() for c in value) and any(c.isalpha() for c in value))
    if not looks_random or "." in value and value.replace(".", "").replace("_", "").isalpha():
        return m.group(0)
    return f"{m.group(1)}{m.group(2)}<secret>"
EMAIL = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
TICKET = re.compile(r"\b([A-Z][A-Z0-9]{1,9})-(\d{1,6})\b")
# Uppercase-dash-number tokens that are standards or versions, not tickets.
NOT_TICKETS = {
    "UTF", "SHA", "ISO", "RFC", "GPT", "HTTP", "TLS", "SSL", "AES", "RSA", "ES", "ECMA", "IPV", "MD",
    "PEP", "CVE", "CWE", "OWASP", "X", "H", "PG", "PR", "TS", "V", "ARM", "AMD", "ID", "UUID", "COVID",
    "MP", "WCAG", "HL", "FHIR", "ICD", "SNOMED", "PHQ", "GAD", "EQ", "DSM", "PCI", "HIPAA", "SOC",
}
_SAFE_IPS = {"127.0.0.1", "0.0.0.0", "255.255.255.255"}


def _ip(match: re.Match) -> str:
    text = match.group(0)
    try:
        addr = ipaddress.IPv4Address(text)
    except ValueError:
        return text
    if text in _SAFE_IPS:
        return text
    return "<ip>" if not addr.is_loopback else text


class Redactor:
    def __init__(self, ticket_prefixes: set[str] | None = None, home: str | None = None):
        self.home = (home or os.path.expanduser("~")).rstrip("/")
        self.ticket_prefixes = {p.upper() for p in (ticket_prefixes or set())}

    def __call__(self, text: str) -> str:
        if not text:
            return text
        if self.home and self.home != "/":
            text = text.replace(self.home, "~")
        for pat in SECRET_PATTERNS:
            text = pat.sub("<secret>", text)
        text = KEYED_SECRET.sub(_keyed, text)
        text = EMAIL.sub("<email>", text)
        text = IPV4.sub(_ip, text)
        if self.ticket_prefixes:
            text = TICKET.sub(self._ticket, text)
        return text

    def _ticket(self, m: re.Match) -> str:
        prefix = m.group(1)
        if prefix in self.ticket_prefixes or prefix in NOT_TICKETS:
            return m.group(0)
        return "<ticket>"


BRANCH_PREFIX = re.compile(r"^([A-Za-z][A-Za-z0-9]{1,9})-\d+")


def branch_ticket_prefix(branch: str | None) -> str | None:
    """'HC-2142/assistant-resources' -> 'HC'; the project's own tracker is whatever its branches name."""
    if not branch:
        return None
    m = BRANCH_PREFIX.match(branch.split("/")[-1]) or BRANCH_PREFIX.match(branch)
    return m.group(1).upper() if m else None

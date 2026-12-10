"""WhatsApp number helpers for Escalation Routing.

One place that knows what a usable number looks like, so the admin API
(which refuses bad input), the stores (which keep raw text) and the senders
(which skip anything unusable) cannot drift apart. Golden cases live in
contracts/whatsapp_numbers.json and are read by both the backend and the
Chatwoot fork's tests.

``split_numbers`` deliberately does NOT normalise: the store keeps what the
operator typed so the admin page shows it back unchanged, and validation is a
separate, explicit step at the API boundary.
"""

from __future__ import annotations

import re

E164_RE = re.compile(r"^\+[1-9][0-9]{7,14}$")  # ASCII digits only: \d also matches Arabic-Indic etc.

_SPLIT_RE = re.compile(r"[,;\n]")
_DECORATION_RE = re.compile(r"[\s\-.()]")


def split_numbers(value: object) -> list[str]:
    """Raw entries from a string (split on , ; newline), list or tuple.

    Stripped, empties and exact duplicates dropped, order kept.
    """
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        items = [str(v) for v in value if v is not None]
    else:
        items = _SPLIT_RE.split(str(value))
    out: list[str] = []
    for item in items:
        cleaned = item.strip()
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return out


def normalize_e164(raw: str) -> str | None:
    """The E.164 form of *raw*, or None when it is not an international number."""
    text = str(raw).strip()
    if text.lower().startswith("whatsapp:"):
        text = text[len("whatsapp:") :]
    text = _DECORATION_RE.sub("", text)
    return text if E164_RE.match(text) else None


def invalid_numbers(values: list[str]) -> list[str]:
    """The raw entries that ``normalize_e164`` refuses."""
    return [v for v in values if normalize_e164(v) is None]


def valid_numbers(values: list[str]) -> list[str]:
    """Normalised, de-duplicated, order kept; invalid entries dropped."""
    out: list[str] = []
    for v in values:
        n = normalize_e164(v)
        if n is not None and n not in out:
            out.append(n)
    return out

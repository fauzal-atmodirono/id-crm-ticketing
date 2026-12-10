"""Who on a case has already been sent the escalation email. Pure, no I/O.

Why a record per target: an escalation is no longer one email to one PIC.
The Escalate dialog (and, later, a label added by hand) can name several
departments and dealers, and a second round on the same case must email only
the people the first round did not reach. So the conversation carries a
custom attribute, ``TARGETS_ATTR``, mapping each notified target to when it
was notified: ``{"dept:aftersales": "2026-12-10T01:12:00+00:00", ...}``.

Keys are the comparison unit across requests, so every way of naming a
target (``dept_Aftersales``, ``aftersales``) collapses to one key here; a key
that changed shape between two clicks would email the same person twice.

Reading is deliberately tolerant: the attribute lives in Chatwoot where an
operator can edit it, so a malformed value is dropped rather than raised.
A *valid* key whose timestamp is odd is kept, because dropping it would
re-send to someone already told. Writing the record (and doing so before the
labels, so the label echo finds it) is the caller's job; this module never
touches Chatwoot, so there is nothing here to race.
"""

from __future__ import annotations

from typing import Any, Literal

TARGETS_ATTR = "escalation_notified_targets"

_KINDS = ("dept", "dealer")
_LABEL_PREFIX = {"dept": "dept_", "dealer": "dealer_"}
_SUFFIX = {"dept": " PIC", "dealer": " dealer"}
# Department slugs whose title-cased form reads wrong.
_DEPT_NAMES = {"cs": "Customer Service", "pre_sales": "Pre-sales"}


def target_key(kind: Literal["dept", "dealer"], slug: str) -> str:
    """``target_key("dept", "aftersales") -> "dept:aftersales"``."""
    return f"{kind}:{slug}"


def _slug(raw: str, kind: str) -> str:
    return raw.strip().lower().removeprefix(_LABEL_PREFIX[kind]).strip()


def keys_for(departments: list[str], dealers: list[str]) -> list[str]:
    """Target keys for one request: departments first, then dealers, each in
    the order given. ``dept_``/``dealer_`` label prefixes are stripped, slugs
    lowercased, blanks dropped and duplicates kept once."""
    keys: list[str] = []
    for kind, names in (("dept", departments), ("dealer", dealers)):
        for raw in names:
            slug = _slug(str(raw), kind)
            key = f"{kind}:{slug}"
            if slug and key not in keys:
                keys.append(key)
    return keys


def _split(key: str) -> tuple[str, str]:
    kind, _, slug = key.partition(":")
    return kind, slug


def parse_targets(attrs: dict[Any, Any] | None) -> dict[str, str]:
    """Read a stored ``TARGETS_ATTR`` value. Anything that is not a mapping
    reads as "nobody notified yet"; keys that are not ``dept:``/``dealer:``
    plus a slug are dropped."""
    if not isinstance(attrs, dict):
        return {}
    out: dict[str, str] = {}
    for raw_key, raw_at in attrs.items():
        if not isinstance(raw_key, str):
            continue
        kind, slug = _split(raw_key.strip().lower())
        if kind not in _KINDS or not slug.strip():
            continue
        out[f"{kind}:{slug.strip()}"] = "" if raw_at is None else str(raw_at)
    return out


def split_new(requested: list[str], notified: dict[str, str]) -> tuple[list[str], list[str]]:
    """``(new, already)``: requested keys not yet notified, and those that
    were, each in request order."""
    new = [k for k in requested if k not in notified]
    already = [k for k in requested if k in notified]
    return new, already


def target_name(key: str) -> str:
    """The target as a person reads it: ``"dept:pre_sales" -> "Pre-sales"``,
    ``"dealer:petaling_jaya" -> "Petaling Jaya"``."""
    kind, slug = _split(key)
    if kind == "dept" and slug in _DEPT_NAMES:
        return _DEPT_NAMES[slug]
    words = (slug or key).replace("-", " ").replace("_", " ").split()
    return " ".join(w.capitalize() for w in words)


def display_name(key: str) -> str:
    """``target_name`` plus who is reached there: ``"Aftersales PIC"``,
    ``"Petaling Jaya dealer"``."""
    kind, _ = _split(key)
    return target_name(key) + _SUFFIX.get(kind, "")


def join_names(names: list[str]) -> str:
    """``["A", "B", "C"] -> "A, B and C"``; the round's "escalated to" line."""
    if len(names) <= 1:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"

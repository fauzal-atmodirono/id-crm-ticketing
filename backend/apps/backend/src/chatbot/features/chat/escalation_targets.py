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

The rules of one round -- who counts as sent, when the customer is
acknowledged, what the round writes back -- also live here, because two
callers run rounds (the Escalate dialog and the label path of
``/escalation/notify``) and a rule copied into both would drift: a failed leg
recorded as sent, or a second customer acknowledgement.

Not every escalation writes the record (ruling R29). A case escalated before
the record existed, by ``escalate`` added alone (the label path's legacy
branch) or by the AI (``EscalationNotifier.notify``) has none, so the record
alone would say "nobody told" and the dialog would offer, and re-email, the
same PIC or dealer. ``notified_targets`` therefore counts the ``dept_``/
``dealer_`` labels already on such a case as notified, but only when the case
says it WAS escalated: the stamp or the ``escalate`` label. A label on a case
with neither is a category, not a person who was told.
"""

from __future__ import annotations

from typing import Any, Literal

TARGETS_ATTR = "escalation_notified_targets"
# The once-per-escalation stamp. The agent service's label echo skips a case
# that carries it and no target record (agent/app/services/sync.py).
NOTIFIED_ATTR = "escalation_notified_at"
# When the customer was acknowledged. Separate from the stamp because a round
# can acknowledge the customer yet reach nobody (every leg failed); the retry
# must still email the targets but must not acknowledge twice (ruling R20).
ACK_ATTR = "escalation_customer_ack_at"
# The label that marks a case escalated: by an agent's hand, the AI
# (CHATWOOT_COMPLAINT_LABEL's default) or the dialog itself.
ESCALATE_LABEL = "escalate"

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


def _labels(labels: Any) -> list[str]:
    return [str(label).strip().lower() for label in labels or [] if str(label).strip()]


def label_keys(labels: Any) -> list[str]:
    """Target keys of the ``dept_``/``dealer_`` labels in ``labels``
    (departments first, as ``keys_for`` orders them); other labels are
    ignored."""
    names = _labels(labels)
    return keys_for(
        [n for n in names if n.startswith(_LABEL_PREFIX["dept"])],
        [n for n in names if n.startswith(_LABEL_PREFIX["dealer"])],
    )


def notified_targets(
    attrs: dict[str, Any], labels: Any, *, escalate_label_counts: bool = True
) -> dict[str, str]:
    """Who counts as notified on a case: the ``TARGETS_ATTR`` record when
    there is one. Without one (ruling R29, module docstring), the
    ``dept_``/``dealer_`` labels on the case when it carries the stamp or the
    ``escalate`` label, each at the stamp's time ("" without a stamp:
    ``round_update`` gives it the round's time when it seeds the record).

    ``escalate_label_counts=False`` is for the label path of
    ``/escalation/notify``: the agent calls it BECAUSE ``escalate`` is on the
    case, so there the label is no evidence of an earlier escalation (it
    would make every first escalation by label email nobody); the stamp
    still is."""
    record = parse_targets(attrs.get(TARGETS_ATTR))
    if record:
        return record
    stamp = attrs.get(NOTIFIED_ATTR)
    escalated = bool(stamp) or (escalate_label_counts and ESCALATE_LABEL in _labels(labels))
    if not escalated:
        return {}
    return dict.fromkeys(label_keys(labels), str(stamp) if stamp else "")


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


def target_slugs(keys: list[str], kind: Literal["dept", "dealer"]) -> list[str]:
    """The slugs of one kind, in key order, as ``notify_targets`` takes them:
    ``target_slugs(["dept:cs", "dealer:pj"], "dept") -> ["cs"]``."""
    return [slug for k, slug in (_split(key) for key in keys) if k == kind]


def is_first_escalation(
    attrs: dict[str, Any], notified: dict[str, str], *, labels: Any = None
) -> bool:
    """Whether a round is the case's first escalation, which is the only
    round that acknowledges the customer (ruling R20): nobody recorded, no
    once-per-escalation stamp and no acknowledgement stamp. The last matters
    when every leg of the first round failed: nobody was recorded, so the
    retry is still a first escalation for the targets, never for the
    customer.

    ``labels`` (the dialog passes the case's labels): an ``escalate`` label
    also means the case was already escalated (R29) -- by the AI or by hand
    -- so the customer was already told. The label path of
    ``/escalation/notify`` passes none: ``escalate`` is why it was called."""
    return (
        not notified
        and not attrs.get(NOTIFIED_ATTR)
        and not attrs.get(ACK_ATTR)
        and ESCALATE_LABEL not in _labels(labels)
    )


def acknowledges(ack_transport: str | None) -> bool:
    """Whether a round sent with this acknowledgement transport tells the
    customer, and so stamps ``ACK_ATTR``. None is no acknowledgement
    requested; ``"none"`` is a phone call, where the caller was already
    spoken to."""
    return ack_transport is not None and ack_transport != "none"


def split_sent(new: list[str], results: dict[str, bool]) -> tuple[list[str], list[str]]:
    """``(ok, failed)`` in request order. A leg is ok only when the notifier
    reported exactly True; anything else, including a key missing because
    the send raised, is failed -- and a failed leg is never recorded, so the
    next round retries exactly it."""
    ok = [key for key in new if results.get(key) is True]
    return ok, [key for key in new if key not in ok]


def round_update(
    attrs: dict[str, Any],
    notified: dict[str, str],
    ok: list[str],
    *,
    acked: bool,
    now: str,
) -> dict[str, Any]:
    """The ONE attribute write that records a round: the earlier targets
    plus the ones sent now, the stamp when the case has none, and the
    acknowledgement when the customer was told. One write, so no reader sees
    the targets without the acknowledgement or the other way round. Failed
    legs are never in ``ok``; with nothing sent and no acknowledgement the
    update is empty (nothing to write)."""
    update: dict[str, Any] = {}
    if ok:
        # A target known without a time (a label counted by R29 on a case
        # with no stamp) is recorded at this round's time.
        earlier = {key: at or now for key, at in notified.items()}
        update[TARGETS_ATTR] = {**earlier, **dict.fromkeys(ok, now)}
        if not attrs.get(NOTIFIED_ATTR):
            update[NOTIFIED_ATTR] = now
    if acked:
        update[ACK_ATTR] = now
    return update


def round_landed(stored_attrs: dict[str, Any], ok: list[str]) -> bool:
    """Whether a re-read conversation holds the round: every sent target in
    the record and the stamp. The Chatwoot merge writer swallows errors, so
    a caller that acts on "recorded" (the dialog labels, the label path tells
    the agent not to stamp) reads back first and checks this."""
    stored = parse_targets(stored_attrs.get(TARGETS_ATTR))
    return all(key in stored for key in ok) and bool(stored_attrs.get(NOTIFIED_ATTR))

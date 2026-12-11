"""Per-target reply stamps (Task 28 fix round 1, RFP 4.59).

`escalation_replied_at` is one case-level stamp: the first real reply from
anyone. The response ranking needs to know WHICH target answered, so every
real reply also records `escalation_replied_targets` -- but only when the
verified sender belongs to exactly one of the case's notified targets.
Fixtures are @proton.test addresses and fake departments; nothing is sent.
"""

import json

import httpx
import pytest
import respx

from app.clients.deps import get_proton_config_client
from app.config import get_settings
from app.services import escalation_replies

CHATWOOT = "http://chatwoot-rails:3000"
PROTON = "http://proton-backend:8080"
_CASE = f"{CHATWOOT}/api/v1/accounts/1/conversations/42"
_NOTIFIED = {"dealer:kl": "2026-12-07T01:00:00+00:00", "dept:fakedept": "2026-12-07T01:00:00+00:00"}


def _payload(sender, content="Sorted."):
    return {
        "event": "message_created",
        "id": 900,
        "message_type": "incoming",
        "content": content,
        "conversation": {"id": 777},
        "inbox": {"id": 4},
        "sender": {"email": sender, "name": "Someone"},
        "content_attributes": {"email": {"to": ["support+case42@proton.test"]}},
    }


def _enable(monkeypatch, *, team=False):
    s = get_settings()
    monkeypatch.setattr(s, "escalation_reply_linking_enabled", True)
    monkeypatch.setattr(s, "escalation_reply_draft_enabled", False)
    monkeypatch.setattr(s, "team_reply_enabled", team)
    monkeypatch.setattr(s, "proton_backend_url", PROTON)
    monkeypatch.setattr(s, "proton_backend_key", "k")
    get_proton_config_client.cache_clear()


def _stub(*, attrs, contacts):
    respx.get(f"{CHATWOOT}/api/v1/accounts/1/inboxes/4").mock(
        return_value=httpx.Response(200, json={"id": 4, "channel_type": "Channel::Email"})
    )
    respx.get(_CASE).mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 42,
                "custom_attributes": attrs,
                "meta": {"sender": {"email": "customer@proton.test"}},
            },
        )
    )
    written = respx.post(f"{_CASE}/custom_attributes").mock(
        return_value=httpx.Response(200, json={})
    )
    for conv in (42, 777):
        respx.get(f"{CHATWOOT}/api/v1/accounts/1/conversations/{conv}/labels").mock(
            return_value=httpx.Response(200, json={"payload": []})
        )
        respx.post(f"{CHATWOOT}/api/v1/accounts/1/conversations/{conv}/labels").mock(
            return_value=httpx.Response(200, json={})
        )
    respx.post(f"{_CASE}/messages").mock(return_value=httpx.Response(200, json={"id": 1}))
    respx.post(f"{CHATWOOT}/api/v1/accounts/1/conversations/777/toggle_status").mock(
        return_value=httpx.Response(200, json={})
    )
    respx.get(f"{PROTON}/escalation/contacts").mock(
        return_value=httpx.Response(200, json={"contacts": contacts})
    )
    return written


def _contact(email, kind, *targets):
    return {
        "email": email,
        "name": email,
        "kind": kind,
        "target": targets[0] if len(targets) == 1 else None,
        "targets": list(targets),
    }


_CONTACTS = [
    _contact("owner@proton.test", "dealer", "dealer:kl"),
    _contact("pic@proton.test", "pic", "dept:fakedept"),
    _contact("both@proton.test", "pic", "dealer:kl", "dept:fakedept"),
    _contact("staff@proton.test", "staff"),
    _contact("elsewhere@proton.test", "dealer", "dealer:penang"),  # never notified here
]


def _attr_writes(written):
    return [json.loads(c.request.read())["custom_attributes"] for c in written.calls]


def _replied_targets(written):
    stamps = [w["escalation_replied_targets"] for w in _attr_writes(written)
              if "escalation_replied_targets" in w]
    return stamps[-1] if stamps else None


@respx.mock
async def test_a_reply_from_the_dealer_stamps_only_the_dealer_target(monkeypatch):
    _enable(monkeypatch)
    written = _stub(attrs={"escalation_notified_targets": _NOTIFIED}, contacts=_CONTACTS)

    await escalation_replies.maybe_link_escalation_reply(_payload("owner@proton.test"))

    stamps = _replied_targets(written)
    assert list(stamps) == ["dealer:kl"]
    assert stamps["dealer:kl"]  # an ISO timestamp
    get_proton_config_client.cache_clear()


@respx.mock
async def test_a_staff_reply_stamps_no_target(monkeypatch):
    _enable(monkeypatch, team=True)
    written = _stub(attrs={"escalation_notified_targets": _NOTIFIED}, contacts=_CONTACTS)

    await escalation_replies.maybe_link_escalation_reply(_payload("staff@proton.test"))

    assert _replied_targets(written) == {}
    get_proton_config_client.cache_clear()


@respx.mock
async def test_an_ambiguous_sender_stamps_no_target(monkeypatch):
    _enable(monkeypatch)
    written = _stub(attrs={"escalation_notified_targets": _NOTIFIED}, contacts=_CONTACTS)

    await escalation_replies.maybe_link_escalation_reply(_payload("both@proton.test"))

    assert _replied_targets(written) == {}
    # the case-level behaviour is untouched
    assert any("escalation_replied_at" in w for w in _attr_writes(written))
    get_proton_config_client.cache_clear()


@respx.mock
async def test_a_sender_belonging_to_one_notified_target_is_not_ambiguous(monkeypatch):
    # `both` is in two directories but only the dealer was notified on this case.
    _enable(monkeypatch)
    written = _stub(
        attrs={"escalation_notified_targets": {"dealer:kl": "2026-12-07T01:00:00+00:00"}},
        contacts=_CONTACTS,
    )

    await escalation_replies.maybe_link_escalation_reply(_payload("both@proton.test"))

    assert list(_replied_targets(written)) == ["dealer:kl"]
    get_proton_config_client.cache_clear()


@respx.mock
async def test_a_second_targets_later_reply_is_stamped(monkeypatch):
    # The department already answered (case-level stamp set, dealer stamped);
    # the dealer's later reply must still be recorded, and with team reply off
    # no second note is posted.
    _enable(monkeypatch)
    written = _stub(
        attrs={
            "escalation_notified_targets": _NOTIFIED,
            "escalation_replied_at": "2026-12-07T01:10:00+00:00",
            "escalation_replied_targets": {"dept:fakedept": "2026-12-07T01:10:00+00:00"},
        },
        contacts=_CONTACTS,
    )

    await escalation_replies.maybe_link_escalation_reply(_payload("owner@proton.test"))

    stamps = _replied_targets(written)
    assert set(stamps) == {"dept:fakedept", "dealer:kl"}
    assert stamps["dept:fakedept"] == "2026-12-07T01:10:00+00:00"  # first write wins
    # the merge-set re-posts the stored case-level stamp; its value must not move
    assert {w["escalation_replied_at"] for w in _attr_writes(written)} == {
        "2026-12-07T01:10:00+00:00"
    }
    get_proton_config_client.cache_clear()


@respx.mock
async def test_the_first_write_wins_per_key(monkeypatch):
    _enable(monkeypatch)
    written = _stub(
        attrs={
            "escalation_notified_targets": _NOTIFIED,
            "escalation_replied_at": "2026-12-07T01:10:00+00:00",
            "escalation_replied_targets": {"dealer:kl": "2026-12-07T01:10:00+00:00"},
        },
        contacts=_CONTACTS,
    )

    await escalation_replies.maybe_link_escalation_reply(_payload("owner@proton.test"))

    assert _replied_targets(written) is None  # nothing new to write
    get_proton_config_client.cache_clear()


@respx.mock
async def test_the_case_level_stamp_is_unchanged(monkeypatch):
    _enable(monkeypatch)
    written = _stub(attrs={"escalation_notified_targets": _NOTIFIED}, contacts=_CONTACTS)

    await escalation_replies.maybe_link_escalation_reply(_payload("owner@proton.test"))

    case_level = [w for w in _attr_writes(written) if "escalation_replied_at" in w]
    assert len(case_level) == 1
    assert case_level[0]["escalation_replied_at"]
    get_proton_config_client.cache_clear()


@respx.mock
async def test_an_old_backend_without_targets_stamps_nothing_and_does_not_raise(monkeypatch):
    _enable(monkeypatch)
    old = [{"email": "owner@proton.test", "name": "o", "kind": "dealer"}]
    written = _stub(attrs={"escalation_notified_targets": _NOTIFIED}, contacts=old)

    await escalation_replies.maybe_link_escalation_reply(_payload("owner@proton.test"))

    assert _replied_targets(written) is None  # could not attribute: the case stays legacy
    assert any("escalation_replied_at" in w for w in _attr_writes(written))
    get_proton_config_client.cache_clear()


@respx.mock
async def test_an_unattributed_linked_reply_writes_an_empty_record(monkeypatch):
    # A contact of a target that was never notified on this case: linked, but
    # nobody is credited. The empty record marks the case as post-fix, so the
    # backend measures it by window instead of the legacy single-target rule.
    _enable(monkeypatch)
    written = _stub(attrs={"escalation_notified_targets": _NOTIFIED}, contacts=_CONTACTS)

    await escalation_replied_link("elsewhere@proton.test")

    assert _replied_targets(written) == {}
    get_proton_config_client.cache_clear()


async def escalation_replied_link(sender, content="Sorted."):
    await escalation_replies.maybe_link_escalation_reply(_payload(sender, content))


@respx.mock
async def test_an_existing_record_is_not_rewritten_by_an_unattributed_reply(monkeypatch):
    _enable(monkeypatch, team=True)
    written = _stub(
        attrs={
            "escalation_notified_targets": _NOTIFIED,
            "escalation_replied_at": "2026-12-07T01:10:00+00:00",
            "escalation_replied_targets": {"dealer:kl": "2026-12-07T01:10:00+00:00"},
        },
        contacts=_CONTACTS,
    )

    await escalation_replied_link("staff@proton.test")

    assert _replied_targets(written) is None  # nothing new: no write
    get_proton_config_client.cache_clear()


@respx.mock
async def test_a_pure_echo_of_the_forward_is_still_not_credited(monkeypatch):
    _enable(monkeypatch)
    written = _stub(attrs={"escalation_notified_targets": _NOTIFIED}, contacts=_CONTACTS)

    await escalation_replied_link("owner@proton.test", f"{escalation_replies.FORWARD_BANNER}\n\nhi")

    assert _replied_targets(written) == {}  # linked, but credited to nobody
    get_proton_config_client.cache_clear()


@respx.mock
async def test_a_follow_up_reply_on_a_case_with_no_record_writes_nothing(monkeypatch):
    # A pre-fix case: answered before per-target stamps existed (case-level
    # stamp, no escalation_replied_targets). A credited follow-up must not
    # convert it, or the dealer is measured against the follow-up and the other
    # targets turn into misses.
    _enable(monkeypatch)
    written = _stub(
        attrs={
            "escalation_notified_targets": _NOTIFIED,
            "escalation_replied_at": "2026-12-07T01:10:00+00:00",
        },
        contacts=_CONTACTS,
    )

    await escalation_replied_link("owner@proton.test")

    assert _attr_writes(written) == []
    get_proton_config_client.cache_clear()


@respx.mock
async def test_a_genuine_reply_quoting_a_forwarded_copy_is_credited(monkeypatch):
    _enable(monkeypatch)
    written = _stub(attrs={"escalation_notified_targets": _NOTIFIED}, contacts=_CONTACTS)
    body = (
        "Done, thanks.\n\nOn Thu, Support <s@proton.test> wrote:\n"
        f"> {escalation_replies.FORWARD_BANNER}\n> original text"
    )

    await escalation_replied_link("owner@proton.test", body)

    assert list(_replied_targets(written)) == ["dealer:kl"]
    get_proton_config_client.cache_clear()


@respx.mock
async def test_a_failure_after_the_case_stamp_still_leaves_the_marker(monkeypatch):
    _enable(monkeypatch)
    written = _stub(attrs={"escalation_notified_targets": _NOTIFIED}, contacts=_CONTACTS)
    # The label write raises: today's code stamps the case, fails, and never
    # reaches the (later) marker write, leaving the case legacy for good.
    respx.post(f"{CHATWOOT}/api/v1/accounts/1/conversations/42/labels").mock(
        return_value=httpx.Response(500, json={})
    )

    await escalation_replied_link("staff@proton.test")

    first = _attr_writes(written)[0]
    assert "escalation_replied_at" in first
    assert first.get("escalation_replied_targets") == {}  # one write, both or neither
    get_proton_config_client.cache_clear()


@respx.mock
async def test_a_failed_contacts_lookup_writes_no_marker(monkeypatch):
    _enable(monkeypatch)
    written = _stub(attrs={"escalation_notified_targets": _NOTIFIED}, contacts=_CONTACTS)
    # The allowlist check passes, then the attribution lookup fails.
    respx.get(f"{PROTON}/escalation/contacts").mock(
        side_effect=[
            httpx.Response(200, json={"contacts": _CONTACTS}),
            httpx.Response(500, json={}),
        ]
    )

    await escalation_replied_link("owner@proton.test")

    assert _replied_targets(written) is None
    assert any("escalation_replied_at" in w for w in _attr_writes(written))
    get_proton_config_client.cache_clear()


_NO_RECORD_SENDERS = [
    # a dealer contact: credited if a record existed
    pytest.param("owner@proton.test", "Sorted.", id="dealer"),
    pytest.param("staff@proton.test", "Sorted.", id="staff"),
    pytest.param(
        "owner@proton.test", f"{escalation_replies.FORWARD_BANNER}\n\nhi", id="forward-echo"
    ),
]


@pytest.mark.parametrize(("sender", "content"), _NO_RECORD_SENDERS)
@respx.mock
async def test_a_reply_on_a_case_with_no_targets_record_writes_no_marker(
    monkeypatch, sender, content
):
    # No escalation_notified_targets yet (the AI's EscalationNotifier writes
    # none). An empty marker would make the case read post-fix the moment a
    # dialog round seeds a record, and the target that really answered first
    # would then be ranked a miss. No marker: the case stays legacy.
    _enable(monkeypatch)
    written = _stub(
        attrs={"escalation_notified_at": "2026-12-07T10:00:00+00:00"}, contacts=_CONTACTS
    )

    await escalation_replied_link(sender, content)

    assert _replied_targets(written) is None
    assert any("escalation_replied_at" in w for w in _attr_writes(written))
    get_proton_config_client.cache_clear()


@pytest.mark.parametrize("team", [False, True])
@respx.mock
async def test_a_case_seeded_later_keeps_the_legacy_credit_for_its_first_replier(
    monkeypatch, team
):
    # Likely Proton flow (review N3): the AI escalates to the department PIC (no
    # record written), the PIC answers, then an agent adds the dealer through the
    # Escalate dialog, whose round seeds the department into the record at the
    # ORIGINAL time. The backend's legacy rule credits the department with the
    # case stamp only while escalation_replied_targets is ABSENT; neither the
    # first reply nor the dealer's later one may add it.
    _enable(monkeypatch, team=team)
    monkeypatch.setattr(get_settings(), "team_reply_forward_enabled", False)
    original = "2026-12-07T10:00:00+00:00"
    state = {"escalation_notified_at": original}
    written = _stub(attrs=state, contacts=_CONTACTS)

    def _conversation(request):
        return httpx.Response(
            200,
            json={
                "id": 42,
                "custom_attributes": dict(state),
                "meta": {"sender": {"email": "customer@proton.test"}},
            },
        )

    def _set_attrs(request):
        state.update(json.loads(request.read())["custom_attributes"])
        return httpx.Response(200, json={})

    respx.get(_CASE).mock(side_effect=_conversation)
    respx.post(f"{_CASE}/custom_attributes").mock(side_effect=_set_attrs)

    await escalation_replied_link("pic@proton.test")  # the department answers first
    assert state.get("escalation_replied_at")
    assert "escalation_replied_targets" not in state

    # The dialog round seeds the earlier department at the original time and
    # adds the dealer now.
    state["escalation_notified_targets"] = {
        "dept:fakedept": original,
        "dealer:kl": "2026-12-07T15:00:00+00:00",
    }
    await escalation_replied_link("owner@proton.test")  # the dealer's later reply

    assert _replied_targets(written) is None
    assert "escalation_replied_targets" not in state  # still legacy
    get_proton_config_client.cache_clear()


@respx.mock
async def test_a_reply_write_keeps_a_stamp_written_after_the_handler_started(monkeypatch):
    # The handler-start read has no escalation_replied_targets; every later read
    # carries the department's stamp (written by a concurrent reply). The dealer's
    # reply must write BOTH keys: built from the handler-start copy it would
    # post {dealer} alone and erase the department's.
    _enable(monkeypatch)
    start = {
        "escalation_notified_targets": _NOTIFIED,
        "escalation_replied_at": "2026-12-07T01:10:00+00:00",
    }
    later = {**start, "escalation_replied_targets": {"dept:fakedept": "2026-12-07T01:10:00+00:00"}}
    written = _stub(attrs=start, contacts=_CONTACTS)
    calls = {"n": 0}

    def _conversation(request):
        calls["n"] += 1
        return httpx.Response(
            200,
            json={
                "id": 42,
                "custom_attributes": start if calls["n"] == 1 else later,
                "meta": {"sender": {"email": "customer@proton.test"}},
            },
        )

    respx.get(_CASE).mock(side_effect=_conversation)

    await escalation_replied_link("owner@proton.test")

    stamps = _replied_targets(written)
    assert stamps is not None and set(stamps) == {"dept:fakedept", "dealer:kl"}
    get_proton_config_client.cache_clear()

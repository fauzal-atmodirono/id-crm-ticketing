"""Tests for `sync.maybe_escalate` (EM-7 email-channel escalation
notification) and `sync.maybe_stamp_dealer_escalation` (dealer-label
escalation timestamping for reporting).

Ticket-creation behavior was removed along with the external ticketing
backend; only the Chatwoot-native escalation paths remain.
"""

import json

import httpx
import pytest
import respx

from app.clients.deps import get_proton_config_client
from app.config import get_settings
from app.services import sync

CHATWOOT = "http://chatwoot-rails:3000"
PROTON = "http://proton-backend:8080"

MESSAGES_RESPONSE = {
    "payload": [
        {
            "id": 1,
            "content": "Hi, my invoice is wrong",
            "message_type": 0,
            "private": False,
            "created_at": 1_700_000_000,
            "sender": {"id": 55, "name": "Jane Doe", "email": "jane@example.com"},
        },
        {
            "id": 2,
            "content": "internal note, ignore",
            "message_type": 1,
            "private": True,
            "created_at": 1_700_000_100,
            "sender": {"id": 9, "name": "Agent Bob"},
        },
        {
            "id": 3,
            "content": "Looking into it now",
            "message_type": 1,
            "private": False,
            "created_at": 1_700_000_200,
            "sender": {"id": 9, "name": "Agent Bob"},
        },
    ]
}


@respx.mock
async def test_maybe_escalate_ignores_payload_without_escalate_label(monkeypatch):
    monkeypatch.setattr(get_settings(), "email_escalation_enabled", True)
    notify_route = respx.post(f"{PROTON}/escalation/notify")

    payload = {"event": "conversation_updated", "id": 43, "labels": ["billing"]}
    await sync.maybe_escalate(payload)

    assert not notify_route.called


@respx.mock
async def test_stamps_dealer_escalated_at_on_first_dealer_label():
    """The first time a `dealer_<slug>` label appears on a conversation,
    `maybe_stamp_dealer_escalation` stamps `dealer_escalated_at` so the BI
    turnaround-time view has a real escalation timestamp to diff against
    `resolved_at`."""
    get_conversation = respx.get(
        f"{CHATWOOT}/api/v1/accounts/1/conversations/10"
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 10,
                "custom_attributes": {"demo_seed": "batch-1", "case_category": "Sales"},
            },
        )
    )
    set_attrs = respx.post(
        f"{CHATWOOT}/api/v1/accounts/1/conversations/10/custom_attributes"
    ).mock(return_value=httpx.Response(200, json={}))

    payload = {"id": 10, "labels": ["division_sales", "dealer_kl_glenmarie"]}
    await sync.maybe_stamp_dealer_escalation(payload)

    # Two GETs: this handler's own "is it already stamped?" read, plus the
    # read `ChatwootClient.set_custom_attributes` does to merge rather than
    # replace (Chatwoot's endpoint assigns the whole object).
    assert get_conversation.call_count == 2
    assert set_attrs.call_count == 1
    body = json.loads(set_attrs.calls.last.request.content)
    assert "dealer_escalated_at" in body["custom_attributes"]
    # ...and the stamp must not have erased anything already on the row.
    assert body["custom_attributes"]["demo_seed"] == "batch-1"
    assert body["custom_attributes"]["case_category"] == "Sales"


@respx.mock
async def test_no_dealer_label_no_op():
    set_attrs = respx.post(
        f"{CHATWOOT}/api/v1/accounts/1/conversations/11/custom_attributes"
    ).mock(return_value=httpx.Response(200, json={}))

    payload = {"id": 11, "labels": ["division_sales"]}
    await sync.maybe_stamp_dealer_escalation(payload)

    assert not set_attrs.called


@respx.mock
async def test_already_stamped_never_overwritten():
    respx.get(f"{CHATWOOT}/api/v1/accounts/1/conversations/12").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 12,
                "custom_attributes": {
                    "dealer_escalated_at": "2026-07-01T00:00:00+00:00"
                },
            },
        )
    )
    set_attrs = respx.post(
        f"{CHATWOOT}/api/v1/accounts/1/conversations/12/custom_attributes"
    ).mock(return_value=httpx.Response(200, json={}))

    payload = {"id": 12, "labels": ["dealer_kl_glenmarie"]}
    await sync.maybe_stamp_dealer_escalation(payload)

    assert not set_attrs.called


@respx.mock
async def test_missing_conversation_id_no_op():
    set_attrs = respx.post(
        f"{CHATWOOT}/api/v1/accounts/1/conversations/13/custom_attributes"
    ).mock(return_value=httpx.Response(200, json={}))

    await sync.maybe_stamp_dealer_escalation({"labels": ["dealer_kl_glenmarie"]})

    assert not set_attrs.called


@respx.mock
async def test_maybe_escalate_notifies_email_channel_conversation(monkeypatch):
    """EM-7: an Email-channel conversation escalated fires the backend
    two-thread email notification with the `dept_`/`dealer_` labels parsed
    out."""
    monkeypatch.setattr(get_settings(), "email_escalation_enabled", True)
    monkeypatch.setattr(get_settings(), "proton_backend_url", "http://proton-backend:8080")
    monkeypatch.setattr(get_settings(), "proton_backend_key", "k")
    get_proton_config_client.cache_clear()

    respx.get(f"{CHATWOOT}/api/v1/accounts/1/conversations/9").mock(
        return_value=httpx.Response(200, json={"id": 9, "inbox_id": 5})
    )
    respx.get(f"{CHATWOOT}/api/v1/accounts/1/inboxes/5").mock(
        return_value=httpx.Response(200, json={"id": 5, "channel_type": "Channel::Email"})
    )
    respx.get(f"{CHATWOOT}/api/v1/accounts/1/conversations/9/messages").mock(
        return_value=httpx.Response(200, json=MESSAGES_RESPONSE)
    )
    notify_route = respx.post(f"{PROTON}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )

    await sync.maybe_escalate(
        {"id": 9, "labels": ["escalate", "dept_apps", "dealer_kl_pj"]}
    )

    assert notify_route.called
    sent = json.loads(notify_route.calls[0].request.content)
    assert sent["conversation_id"] == "9"
    assert sent["department"] == "apps"
    assert sent["dealer"] == "kl_pj"
    get_proton_config_client.cache_clear()


@respx.mock
async def test_maybe_escalate_sends_a_clean_customer_subject(monkeypatch):
    """The customer leg must not be sent the customer's own words back.

    `title` is the first ~100 characters of the customer's first message --
    right for the PIC/dealer inboxes, wrong for the customer, who on
    2026-08-19 received "Update on your case: Hi, I bought an e.MAS 7 ...
    The home charger" with the sentence cut mid-word.
    """
    monkeypatch.setattr(get_settings(), "email_escalation_enabled", True)
    monkeypatch.setattr(get_settings(), "proton_backend_url", "http://proton-backend:8080")
    monkeypatch.setattr(get_settings(), "proton_backend_key", "k")
    get_proton_config_client.cache_clear()

    respx.get(f"{CHATWOOT}/api/v1/accounts/1/conversations/9").mock(
        return_value=httpx.Response(200, json={"id": 9, "inbox_id": 5})
    )
    respx.get(f"{CHATWOOT}/api/v1/accounts/1/inboxes/5").mock(
        return_value=httpx.Response(200, json={"id": 5, "channel_type": "Channel::Email"})
    )
    respx.get(f"{CHATWOOT}/api/v1/accounts/1/conversations/9/messages").mock(
        return_value=httpx.Response(200, json=MESSAGES_RESPONSE)
    )
    notify_route = respx.post(f"{PROTON}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )
    respx.post(f"{CHATWOOT}/api/v1/accounts/1/conversations/9/custom_attributes").mock(
        return_value=httpx.Response(200, json={})
    )

    await sync.maybe_escalate({"id": 9, "labels": ["escalate", "dept_apps"]})

    sent = json.loads(notify_route.calls[0].request.content)
    assert sent["customer_subject"] == "Update on your case (#9)"
    # ...while the internal legs keep the descriptive title.
    assert sent["title"] == "Hi, my invoice is wrong"
    get_proton_config_client.cache_clear()


@respx.mock
async def test_maybe_escalate_notify_includes_real_case_content(monkeypatch):
    """EM-7 fix: the notify title/body must carry real case content from the
    conversation transcript, not the generic 'was escalated by an agent'
    placeholder."""
    monkeypatch.setattr(get_settings(), "email_escalation_enabled", True)
    monkeypatch.setattr(get_settings(), "proton_backend_url", "http://proton-backend:8080")
    monkeypatch.setattr(get_settings(), "proton_backend_key", "k")
    get_proton_config_client.cache_clear()

    respx.get(f"{CHATWOOT}/api/v1/accounts/1/conversations/9").mock(
        return_value=httpx.Response(200, json={"id": 9, "inbox_id": 5})
    )
    respx.get(f"{CHATWOOT}/api/v1/accounts/1/inboxes/5").mock(
        return_value=httpx.Response(200, json={"id": 5, "channel_type": "Channel::Email"})
    )
    respx.get(f"{CHATWOOT}/api/v1/accounts/1/conversations/9/messages").mock(
        return_value=httpx.Response(200, json=MESSAGES_RESPONSE)
    )
    notify_route = respx.post(f"{PROTON}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )

    await sync.maybe_escalate({"id": 9, "labels": ["escalate"]})

    assert notify_route.called
    sent = json.loads(notify_route.calls[0].request.content)
    assert sent["title"] == "Hi, my invoice is wrong"
    assert "Jane Doe: Hi, my invoice is wrong" in sent["body"]
    assert "Agent Bob: Looking into it now" in sent["body"]
    # the private internal note must never leak into the email body
    assert "internal note, ignore" not in sent["body"]
    get_proton_config_client.cache_clear()


@respx.mock
async def test_maybe_escalate_notify_title_is_single_line(monkeypatch):
    """The title becomes an email Subject header downstream, and
    `EmailMessage.__setitem__` raises ValueError on a value containing CR/LF
    ("values may not contain linefeed or carriage return characters").

    An Email-channel conversation's first incoming message IS the raw email
    body, which is virtually always multi-line -- so an unsanitised title made
    every real email escalation fail to send, with the exception escaping
    SmtpEmailSender.send() (message construction sits outside its try) and
    surfacing only as a swallowed `escalation_email_failed` warning.
    """
    monkeypatch.setattr(get_settings(), "email_escalation_enabled", True)
    monkeypatch.setattr(get_settings(), "proton_backend_url", "http://proton-backend:8080")
    monkeypatch.setattr(get_settings(), "proton_backend_key", "k")
    get_proton_config_client.cache_clear()

    multiline = {
        "payload": [
            {
                "id": 1,
                "content": "Test escalation TC-01 - my car will not start\r\n\r\nSent from my iPhone",
                "message_type": 0,
                "private": False,
                "created_at": 1_700_000_000,
                "sender": {"id": 55, "name": "Jane Doe", "email": "jane@example.com"},
            },
        ]
    }

    respx.get(f"{CHATWOOT}/api/v1/accounts/1/conversations/9").mock(
        return_value=httpx.Response(200, json={"id": 9, "inbox_id": 5})
    )
    respx.get(f"{CHATWOOT}/api/v1/accounts/1/inboxes/5").mock(
        return_value=httpx.Response(200, json={"id": 5, "channel_type": "Channel::Email"})
    )
    respx.get(f"{CHATWOOT}/api/v1/accounts/1/conversations/9/messages").mock(
        return_value=httpx.Response(200, json=multiline)
    )
    notify_route = respx.post(f"{PROTON}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )

    await sync.maybe_escalate({"id": 9, "labels": ["escalate"]})

    assert notify_route.called
    title = json.loads(notify_route.calls[0].request.content)["title"]
    assert "\n" not in title and "\r" not in title
    # the leading line still identifies the case
    assert title.startswith("Test escalation TC-01 - my car will not start")
    # the body keeps the full multi-line text -- only the header is constrained
    assert "Sent from my iPhone" in json.loads(notify_route.calls[0].request.content)["body"]
    get_proton_config_client.cache_clear()


@respx.mock
async def test_maybe_escalate_notify_falls_back_when_messages_fetch_fails(monkeypatch):
    """If the transcript fetch fails, the notification must still fire with
    the generic fallback title/body -- a failure to build a nice transcript
    must never silently drop the escalation email."""
    monkeypatch.setattr(get_settings(), "email_escalation_enabled", True)
    monkeypatch.setattr(get_settings(), "proton_backend_url", "http://proton-backend:8080")
    monkeypatch.setattr(get_settings(), "proton_backend_key", "k")
    get_proton_config_client.cache_clear()

    respx.get(f"{CHATWOOT}/api/v1/accounts/1/conversations/9").mock(
        return_value=httpx.Response(200, json={"id": 9, "inbox_id": 5})
    )
    respx.get(f"{CHATWOOT}/api/v1/accounts/1/inboxes/5").mock(
        return_value=httpx.Response(200, json={"id": 5, "channel_type": "Channel::Email"})
    )
    respx.get(f"{CHATWOOT}/api/v1/accounts/1/conversations/9/messages").mock(
        return_value=httpx.Response(500, json={"error": "boom"})
    )
    notify_route = respx.post(f"{PROTON}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )

    await sync.maybe_escalate({"id": 9, "labels": ["escalate"]})

    assert notify_route.called
    sent = json.loads(notify_route.calls[0].request.content)
    assert sent["title"] == "Escalated conversation #9"
    assert sent["body"] == "Conversation #9 was escalated by an agent."
    get_proton_config_client.cache_clear()


@respx.mock
async def test_maybe_escalate_skips_notify_for_non_email_channel(monkeypatch):
    """With ESCALATION_ALL_CHANNELS_ENABLED off, a non-Email conversation
    (e.g. SMS) must not trigger the EM-7 escalation -- the pre-P2 behaviour.

    The flag is pinned rather than left to its default: this test asserts one
    side of it, and an env var set in the shell would otherwise decide the
    answer for it. P2's own suite covers the on-side.
    """
    monkeypatch.setattr(get_settings(), "email_escalation_enabled", True)
    monkeypatch.setattr(get_settings(), "escalation_all_channels_enabled", False)
    monkeypatch.setattr(get_settings(), "proton_backend_url", "http://proton-backend:8080")
    monkeypatch.setattr(get_settings(), "proton_backend_key", "k")
    get_proton_config_client.cache_clear()

    respx.get(f"{CHATWOOT}/api/v1/accounts/1/conversations/9").mock(
        return_value=httpx.Response(200, json={"id": 9, "inbox_id": 3})
    )
    respx.get(f"{CHATWOOT}/api/v1/accounts/1/inboxes/3").mock(
        return_value=httpx.Response(200, json={"id": 3, "channel_type": "Channel::TwilioSms"})
    )
    notify_route = respx.post(f"{PROTON}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )

    await sync.maybe_escalate({"id": 9, "labels": ["escalate"]})

    assert not notify_route.called
    get_proton_config_client.cache_clear()


def _stateful_email_conversation(monkeypatch, conv_id=9, attrs=None):
    """Stand in for a real Chatwoot Email-channel conversation whose
    `custom_attributes` actually persist across calls, so the once-per-
    escalation guard can be exercised end to end (read → notify → stamp →
    read again) instead of being hand-fed a pre-stamped fixture.
    """
    monkeypatch.setattr(get_settings(), "email_escalation_enabled", True)
    monkeypatch.setattr(get_settings(), "proton_backend_url", "http://proton-backend:8080")
    monkeypatch.setattr(get_settings(), "proton_backend_key", "k")
    get_proton_config_client.cache_clear()

    state = {"custom_attributes": dict(attrs or {})}

    respx.get(f"{CHATWOOT}/api/v1/accounts/1/conversations/{conv_id}").mock(
        side_effect=lambda request: httpx.Response(
            200,
            json={
                "id": conv_id,
                "inbox_id": 5,
                "custom_attributes": dict(state["custom_attributes"]),
            },
        )
    )

    def _write_attrs(request):
        state["custom_attributes"] = json.loads(request.content)["custom_attributes"]
        return httpx.Response(200, json={})

    respx.post(
        f"{CHATWOOT}/api/v1/accounts/1/conversations/{conv_id}/custom_attributes"
    ).mock(side_effect=_write_attrs)
    respx.get(f"{CHATWOOT}/api/v1/accounts/1/inboxes/5").mock(
        return_value=httpx.Response(200, json={"id": 5, "channel_type": "Channel::Email"})
    )
    respx.get(f"{CHATWOOT}/api/v1/accounts/1/conversations/{conv_id}/messages").mock(
        return_value=httpx.Response(200, json=MESSAGES_RESPONSE)
    )
    return state


@respx.mock
async def test_maybe_escalate_notifies_once_per_escalation(monkeypatch):
    """A second `conversation_updated` on a still-escalated conversation must
    NOT re-fire the EM-7 fan-out.

    Without a guard, every write the reply linker makes to the escalated
    conversation (its `escalation_replied_at` stamp, its label, the reopen on
    the customer branch) fires `conversation_updated` while the `escalate`
    label is still present -- re-sending a real `Update on your case:` email
    to the end customer plus a duplicate PIC/dealer forward, automatically,
    on every reply.
    """
    state = _stateful_email_conversation(monkeypatch)
    notify_route = respx.post(f"{PROTON}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )

    payload = {"id": 9, "labels": ["escalate", "dept_apps"]}
    await sync.maybe_escalate(payload)
    await sync.maybe_escalate(payload)

    assert notify_route.call_count == 1
    assert state["custom_attributes"].get("escalation_notified_at")
    get_proton_config_client.cache_clear()


@respx.mock
async def test_maybe_escalate_stamps_only_after_the_notify_call(monkeypatch):
    """Stamp-after-notify, never before: the stamp write must come after the
    backend call in wire order, so a notify that never happens cannot leave a
    stamp behind that permanently suppresses the escalation."""
    _stateful_email_conversation(monkeypatch)
    respx.post(f"{PROTON}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )

    await sync.maybe_escalate({"id": 9, "labels": ["escalate"]})

    order = [
        (c.request.method, c.request.url.path)
        for c in respx.calls
        if c.request.url.path.endswith("/escalation/notify")
        or (
            c.request.method == "POST"
            and c.request.url.path.endswith("/conversations/9/custom_attributes")
        )
    ]
    assert [p for _, p in order] == [
        "/escalation/notify",
        "/api/v1/accounts/1/conversations/9/custom_attributes",
    ]
    get_proton_config_client.cache_clear()


@respx.mock
async def test_maybe_escalate_does_not_stamp_when_notify_fails(monkeypatch):
    """A failed send must leave the conversation un-stamped so the next
    `conversation_updated` still gets a chance to escalate -- silently losing
    a customer escalation is far worse than a duplicate email."""
    state = _stateful_email_conversation(monkeypatch)
    notify_route = respx.post(f"{PROTON}/escalation/notify").mock(
        return_value=httpx.Response(503)
    )

    await sync.maybe_escalate({"id": 9, "labels": ["escalate"]})

    assert notify_route.call_count == 1
    assert "escalation_notified_at" not in state["custom_attributes"]

    notify_route.mock(return_value=httpx.Response(200, json={"status": "ok"}))
    await sync.maybe_escalate({"id": 9, "labels": ["escalate"]})
    assert notify_route.call_count == 2
    assert state["custom_attributes"].get("escalation_notified_at")
    get_proton_config_client.cache_clear()


@respx.mock
async def test_maybe_escalate_rearms_when_the_escalate_label_is_removed(monkeypatch):
    """Removing `escalate` re-arms the guard, so a genuine later re-escalation
    of the same case still notifies (the guard is once per escalation, not
    once per conversation for all time)."""
    state = _stateful_email_conversation(monkeypatch)
    notify_route = respx.post(f"{PROTON}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )

    await sync.maybe_escalate({"id": 9, "labels": ["escalate"]})
    assert notify_route.call_count == 1
    assert state["custom_attributes"].get("escalation_notified_at")

    # The agent removes the label; Chatwoot echoes the conversation's current
    # custom_attributes back in the `conversation_updated` payload, so the
    # re-arm costs no extra read.
    await sync.maybe_escalate(
        {"id": 9, "labels": [], "custom_attributes": dict(state["custom_attributes"])}
    )
    assert not state["custom_attributes"].get("escalation_notified_at")

    # ...and weeks later the case is escalated again.
    await sync.maybe_escalate({"id": 9, "labels": ["escalate"]})
    assert notify_route.call_count == 2
    get_proton_config_client.cache_clear()


@respx.mock
async def test_maybe_escalate_rearm_is_free_when_there_is_nothing_to_clear(monkeypatch):
    """The overwhelming majority of `conversation_updated` events carry no
    `escalate` label and no stamp. Those must make zero Chatwoot calls --
    the re-arm reads the stamp off the webhook payload, never with a GET."""
    monkeypatch.setattr(get_settings(), "email_escalation_enabled", True)
    conv_route = respx.get(f"{CHATWOOT}/api/v1/accounts/1/conversations/9")
    attrs_route = respx.post(
        f"{CHATWOOT}/api/v1/accounts/1/conversations/9/custom_attributes"
    )

    await sync.maybe_escalate({"id": 9, "labels": ["billing"]})
    await sync.maybe_escalate(
        {"id": 9, "labels": ["billing"], "custom_attributes": {"case_category": "Sales"}}
    )

    assert not conv_route.called
    assert not attrs_route.called


@respx.mock
async def test_maybe_escalate_skips_notify_when_flag_off(monkeypatch):
    """`email_escalation_enabled` defaults False -- the helper must return
    before making any Chatwoot call (byte-identical no-op when unset)."""
    monkeypatch.setattr(get_settings(), "email_escalation_enabled", False)

    conv_route = respx.get(f"{CHATWOOT}/api/v1/accounts/1/conversations/9")

    await sync.maybe_escalate({"id": 9, "labels": ["escalate"]})

    assert not conv_route.called


@respx.mock
async def test_maybe_escalate_threads_the_ack_onto_the_customers_own_mail(monkeypatch):
    """Chatwoot keeps the inbound mail's RFC Message-ID on the message's
    `source_id` (verified against chatwoot_proton.messages: bare ids like
    `CAB5fbLT...@mail.gmail.com`). Passing it makes the acknowledgement land
    in the customer's thread instead of arriving as a new one."""
    monkeypatch.setattr(get_settings(), "email_escalation_enabled", True)
    monkeypatch.setattr(get_settings(), "proton_backend_url", "http://proton-backend:8080")
    monkeypatch.setattr(get_settings(), "proton_backend_key", "k")
    get_proton_config_client.cache_clear()

    respx.get(f"{CHATWOOT}/api/v1/accounts/1/conversations/9").mock(
        return_value=httpx.Response(200, json={"id": 9, "inbox_id": 5})
    )
    respx.get(f"{CHATWOOT}/api/v1/accounts/1/inboxes/5").mock(
        return_value=httpx.Response(200, json={"id": 5, "channel_type": "Channel::Email"})
    )
    threaded = {
        "payload": [
            {**MESSAGES_RESPONSE["payload"][0], "source_id": "CAB5fbLT@mail.gmail.com"},
            *MESSAGES_RESPONSE["payload"][1:],
        ]
    }
    respx.get(f"{CHATWOOT}/api/v1/accounts/1/conversations/9/messages").mock(
        return_value=httpx.Response(200, json=threaded)
    )
    notify_route = respx.post(f"{PROTON}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )
    respx.post(f"{CHATWOOT}/api/v1/accounts/1/conversations/9/custom_attributes").mock(
        return_value=httpx.Response(200, json={})
    )

    await sync.maybe_escalate({"id": 9, "labels": ["escalate", "dept_apps"]})

    sent = json.loads(notify_route.calls[0].request.content)
    assert sent["customer_in_reply_to"] == "CAB5fbLT@mail.gmail.com"
    get_proton_config_client.cache_clear()


@respx.mock
async def test_a_message_without_a_source_id_simply_is_not_threaded(monkeypatch):
    """A non-email inbox has no Message-ID. That means unthreaded mail, never
    a failed escalation."""
    monkeypatch.setattr(get_settings(), "email_escalation_enabled", True)
    monkeypatch.setattr(get_settings(), "proton_backend_url", "http://proton-backend:8080")
    monkeypatch.setattr(get_settings(), "proton_backend_key", "k")
    get_proton_config_client.cache_clear()

    respx.get(f"{CHATWOOT}/api/v1/accounts/1/conversations/9").mock(
        return_value=httpx.Response(200, json={"id": 9, "inbox_id": 5})
    )
    respx.get(f"{CHATWOOT}/api/v1/accounts/1/inboxes/5").mock(
        return_value=httpx.Response(200, json={"id": 5, "channel_type": "Channel::Email"})
    )
    respx.get(f"{CHATWOOT}/api/v1/accounts/1/conversations/9/messages").mock(
        return_value=httpx.Response(200, json=MESSAGES_RESPONSE)
    )
    notify_route = respx.post(f"{PROTON}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )
    respx.post(f"{CHATWOOT}/api/v1/accounts/1/conversations/9/custom_attributes").mock(
        return_value=httpx.Response(200, json={})
    )

    await sync.maybe_escalate({"id": 9, "labels": ["escalate", "dept_apps"]})

    sent = json.loads(notify_route.calls[0].request.content)
    assert sent["customer_in_reply_to"] is None
    get_proton_config_client.cache_clear()


# --- Task 8: a dept_/dealer_ label added later emails only that person ------
#
# The Escalate dialog (and the backend's label path) record who was emailed in
# `escalation_notified_targets`. With that record present the guard asks only
# "is some department or dealer label missing from it?", and the call carries
# every label so the backend can email just the missing ones.

_TARGETS = "escalation_notified_targets"
_STAMP = "escalation_notified_at"
_ACK = "escalation_customer_ack_at"
_AT = "2026-12-10T01:12:00+00:00"


def _attr_writes():
    return [
        json.loads(c.request.content)["custom_attributes"]
        for c in respx.calls
        if c.request.method == "POST"
        and c.request.url.path.endswith("/conversations/9/custom_attributes")
    ]


def _labels_change(previous, current):
    """Chatwoot's `changed_attributes` entry for a label edit (webhook_listener
    maps `previous_changes[:label_list]` to previous/current values)."""
    return [{"label_list": {"previous_value": previous, "current_value": current}}]


@respx.mock
async def test_new_dealer_label_after_escalation_calls_backend_with_lists(monkeypatch):
    attrs = {_TARGETS: {"dept:apps": _AT}, _STAMP: _AT}
    state = _stateful_email_conversation(monkeypatch, attrs=attrs)
    notify_route = respx.post(f"{PROTON}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )

    await sync.maybe_escalate(
        {
            "id": 9,
            "labels": ["escalate", "dept_apps", "dealer_kl_pj"],
            "custom_attributes": dict(attrs),
            "changed_attributes": _labels_change(
                ["escalate", "dept_apps"], ["escalate", "dept_apps", "dealer_kl_pj"]
            ),
        }
    )

    assert notify_route.call_count == 1
    sent = json.loads(notify_route.calls[0].request.content)
    # R27: on a recorded case only the label added in this event is sent.
    assert sent["departments"] == []
    assert sent["dealers"] == ["kl_pj"]
    # The single fields name the same person, so a backend with the flag
    # off (a rollback) emails the new dealer, not the department again.
    assert sent["department"] is None
    assert sent["dealer"] == "kl_pj"
    # The escalation's original stamp is kept, and nothing else is written:
    # the backend recorded the new target itself.
    assert _attr_writes() == []
    assert state["custom_attributes"][_STAMP] == _AT
    get_proton_config_client.cache_clear()


@respx.mock
async def test_label_echo_after_dialog_sends_nothing(monkeypatch):
    """The dialog writes the record, then adds the labels. Each label's
    `conversation_updated` finds every label already in the record."""
    attrs = {_TARGETS: {"dept:apps": _AT, "dealer:kl_pj": _AT}, _STAMP: _AT}
    _stateful_email_conversation(monkeypatch, attrs=attrs)
    notify_route = respx.post(f"{PROTON}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )

    await sync.maybe_escalate(
        {
            "id": 9,
            "labels": ["escalate", "dept_apps", "dealer_kl_pj"],
            "custom_attributes": dict(attrs),
        }
    )

    assert not notify_route.called
    assert _attr_writes() == []
    get_proton_config_client.cache_clear()


@respx.mock
async def test_legacy_stamp_without_targets_still_skips(monkeypatch):
    """An escalation from before the record existed: the stamp alone says
    "already escalated", so a new label sends nothing, exactly as today."""
    _stateful_email_conversation(monkeypatch, attrs={_STAMP: _AT})
    notify_route = respx.post(f"{PROTON}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )

    await sync.maybe_escalate(
        {"id": 9, "labels": ["escalate", "dept_apps", "dealer_kl_pj"]}
    )

    assert not notify_route.called
    get_proton_config_client.cache_clear()


@respx.mock
async def test_first_escalation_sends_every_label_as_lists(monkeypatch):
    state = _stateful_email_conversation(monkeypatch)
    notify_route = respx.post(f"{PROTON}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )

    await sync.maybe_escalate(
        {
            "id": 9,
            "labels": ["escalate", "dept_apps", "dealer_kl_pj", "dealer_shah_alam"],
        }
    )

    sent = json.loads(notify_route.calls[0].request.content)
    assert sent["departments"] == ["apps"]
    assert sent["dealers"] == ["kl_pj", "shah_alam"]
    assert sent["department"] == "apps"
    assert sent["dealer"] == "kl_pj"
    assert state["custom_attributes"].get(_STAMP)
    get_proton_config_client.cache_clear()


@respx.mock
async def test_bare_escalate_on_a_recorded_case_sends_nothing(monkeypatch):
    """`escalate` re-added with no department or dealer label: nobody is
    missing from the record, so nobody is emailed (and the customer is not
    acknowledged again)."""
    _stateful_email_conversation(monkeypatch, attrs={_TARGETS: {"dept:apps": _AT}})
    notify_route = respx.post(f"{PROTON}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )

    await sync.maybe_escalate({"id": 9, "labels": ["escalate"]})

    assert not notify_route.called
    get_proton_config_client.cache_clear()


@respx.mock
async def test_recorded_case_without_a_stamp_is_stamped_after_a_new_label(monkeypatch):
    state = _stateful_email_conversation(monkeypatch, attrs={_TARGETS: {"dept:apps": _AT}})
    notify_route = respx.post(f"{PROTON}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )

    await sync.maybe_escalate(
        {
            "id": 9,
            "labels": ["escalate", "dept_apps", "dealer_kl_pj"],
            "changed_attributes": _labels_change(
                ["escalate", "dept_apps"], ["escalate", "dept_apps", "dealer_kl_pj"]
            ),
        }
    )

    assert notify_route.call_count == 1
    assert state["custom_attributes"].get(_STAMP)
    assert state["custom_attributes"][_TARGETS] == {"dept:apps": _AT}
    get_proton_config_client.cache_clear()


@respx.mock
@pytest.mark.parametrize(
    "attrs",
    [{}, {_TARGETS: {"dept:apps": _AT}}],
    ids=["first-escalation", "recorded-case-without-a-stamp"],
)
async def test_a_round_the_backend_recorded_is_not_stamped_again(monkeypatch, attrs):
    """R30: the backend's label path recorded the round (targets and stamp,
    under its round lock) and says so. The agent's own stamp write reads
    every custom attribute and posts them all back outside that lock, which
    could put back a record a dialog round wrote in between -- so it writes
    nothing."""
    _stateful_email_conversation(monkeypatch, attrs=attrs)
    notify_route = respx.post(f"{PROTON}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok", "recorded": True})
    )

    await sync.maybe_escalate(
        {
            "id": 9,
            "labels": ["escalate", "dept_apps", "dealer_kl_pj"],
            "changed_attributes": _labels_change(
                ["escalate", "dept_apps"], ["escalate", "dept_apps", "dealer_kl_pj"]
            ),
        }
    )

    assert notify_route.call_count == 1
    assert _attr_writes() == []
    get_proton_config_client.cache_clear()


@respx.mock
async def test_rearm_clears_targets_and_ack_with_the_stamp(monkeypatch):
    """R24: removing `escalate` makes the next escalation a fresh one, so the
    record and the acknowledgement go with the stamp, in one write."""
    attrs = {_TARGETS: {"dept:apps": _AT}, _STAMP: _AT, _ACK: _AT, "case_category": "Sales"}
    state = _stateful_email_conversation(monkeypatch, attrs=attrs)

    await sync.maybe_escalate(
        {
            "id": 9,
            "labels": ["dept_apps"],
            "custom_attributes": dict(attrs),
            "changed_attributes": _labels_change(["escalate", "dept_apps"], ["dept_apps"]),
        }
    )

    [write] = _attr_writes()
    assert write[_STAMP] is None and write[_TARGETS] is None and write[_ACK] is None
    assert state["custom_attributes"]["case_category"] == "Sales"
    get_proton_config_client.cache_clear()


@respx.mock
async def test_rearm_without_a_record_keeps_todays_rule(monkeypatch):
    """No per-target record (every case with ESCALATE_DIALOG_ENABLED off):
    any event without `escalate` clears the stamp, as today, and the write is
    today's one key -- so a clear that failed earlier is retried here."""
    _stateful_email_conversation(monkeypatch, attrs={_STAMP: _AT})

    await sync.maybe_escalate(
        {
            "id": 9,
            "labels": ["billing"],
            "custom_attributes": {_STAMP: _AT},
            "changed_attributes": [
                {"status": {"previous_value": "open", "current_value": "pending"}}
            ],
        }
    )

    assert _attr_writes() == [{_STAMP: None}]
    get_proton_config_client.cache_clear()


@respx.mock
async def test_record_written_before_the_escalate_label_is_not_a_removal(monkeypatch):
    """The dialog writes the record BEFORE it adds `escalate`, so that write's
    own `conversation_updated` arrives with the stamp and no `escalate`. That
    is not a de-escalation: clearing here would wipe the round just recorded
    and let the `escalate` label's echo email everyone again."""
    attrs = {_TARGETS: {"dept:apps": _AT}, _STAMP: _AT, _ACK: _AT}
    _stateful_email_conversation(monkeypatch, attrs=attrs)

    await sync.maybe_escalate(
        {
            "id": 9,
            "labels": [],
            "custom_attributes": dict(attrs),
            "changed_attributes": [
                {"custom_attributes": {"previous_value": {}, "current_value": dict(attrs)}}
            ],
        }
    )
    await sync.maybe_escalate(
        {
            "id": 9,
            "labels": ["dept_apps"],
            "custom_attributes": dict(attrs),
            "changed_attributes": _labels_change([], ["dept_apps"]),
        }
    )

    assert _attr_writes() == []
    get_proton_config_client.cache_clear()


@respx.mock
async def test_dialog_first_round_echoes_email_nobody(monkeypatch):
    """End to end over the dialog's writes on a fresh case: record, then
    dept_ and dealer_ labels, then `escalate`. Four echoes, no email, and the
    record survives."""
    attrs = {_TARGETS: {"dept:apps": _AT, "dealer:kl_pj": _AT}, _STAMP: _AT, _ACK: _AT}
    state = _stateful_email_conversation(monkeypatch, attrs=attrs)
    notify_route = respx.post(f"{PROTON}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )

    record_written = [{"custom_attributes": {"previous_value": {}, "current_value": attrs}}]
    dept = ["dept_apps"]
    both = ["dept_apps", "dealer_kl_pj"]
    final = [*both, "escalate"]
    for labels, changed in (
        ([], record_written),
        (dept, _labels_change([], dept)),
        (both, _labels_change(dept, both)),
        (final, _labels_change(both, final)),
    ):
        await sync.maybe_escalate(
            {
                "id": 9,
                "labels": labels,
                "custom_attributes": dict(state["custom_attributes"]),
                "changed_attributes": changed,
            }
        )

    assert not notify_route.called
    assert _attr_writes() == []
    assert state["custom_attributes"] == attrs
    get_proton_config_client.cache_clear()


# --- fix round 1: SLA events (null changed_attributes) and older escalations --


@respx.mock
async def test_null_changed_attributes_does_not_rearm_a_recorded_case(monkeypatch):
    """I1: Chatwoot's applied SLA dispatches `conversation_updated` with no
    change set on every SLA status flip, so the webhook carries
    `"changed_attributes": null`. Landing between the dialog's record write
    and its `escalate` label, that must not wipe the round just recorded."""
    attrs = {_TARGETS: {"dept:apps": _AT}, _STAMP: _AT, _ACK: _AT}
    _stateful_email_conversation(monkeypatch, attrs=attrs)

    await sync.maybe_escalate(
        {
            "id": 9,
            "labels": ["dept_apps"],
            "custom_attributes": dict(attrs),
            "changed_attributes": None,
        }
    )

    assert _attr_writes() == []
    get_proton_config_client.cache_clear()


@respx.mock
async def test_sla_style_null_event_on_a_recorded_case_sends_nothing(monkeypatch):
    """R27: with no label change in the event there is nothing new to tell
    anyone, even if some label predates the record."""
    attrs = {_TARGETS: {"dept:apps": _AT}, _STAMP: _AT}
    _stateful_email_conversation(monkeypatch, attrs=attrs)
    notify_route = respx.post(f"{PROTON}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )

    await sync.maybe_escalate(
        {
            "id": 9,
            "labels": ["escalate", "dept_apps", "dealer_new"],
            "custom_attributes": dict(attrs),
            "changed_attributes": None,
        }
    )

    assert not notify_route.called
    get_proton_config_client.cache_clear()


@respx.mock
async def test_case_escalated_before_the_record_is_not_re_emailed_by_a_dialog_round(
    monkeypatch,
):
    """I3: a case escalated before the record existed (stamp, `escalate`,
    `dept_old`, no record). A dialog round to dealer X records only
    {dealer:x}. Neither the echo of that write nor the `dealer_x` label's
    echo may email dept_old's PIC a second time."""
    state = _stateful_email_conversation(monkeypatch, attrs={_STAMP: _AT})
    notify_route = respx.post(f"{PROTON}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )
    # The dialog's round: its one attribute write...
    state["custom_attributes"][_TARGETS] = {"dealer:x": _AT}
    before = ["escalate", "dept_old"]
    after = [*before, "dealer_x"]
    current = dict(state["custom_attributes"])

    await sync.maybe_escalate(
        {
            "id": 9,
            "labels": before,
            "custom_attributes": current,
            "changed_attributes": [
                {"custom_attributes": {"previous_value": {_STAMP: _AT}, "current_value": current}}
            ],
        }
    )
    # ...then its dealer_x label.
    await sync.maybe_escalate(
        {
            "id": 9,
            "labels": after,
            "custom_attributes": current,
            "changed_attributes": _labels_change(before, after),
        }
    )

    assert not notify_route.called
    assert _attr_writes() == []
    get_proton_config_client.cache_clear()


@respx.mock
async def test_hand_added_dealer_on_a_recorded_case_sends_only_that_dealer(monkeypatch):
    """R27: the candidates are the labels this event ADDED, minus the
    record. `dept_old` (from before the record) and `dept_apps` (recorded)
    are not sent; only `dealer_y` is."""
    attrs = {_TARGETS: {"dept:apps": _AT}, _STAMP: _AT}
    _stateful_email_conversation(monkeypatch, attrs=attrs)
    notify_route = respx.post(f"{PROTON}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )
    before = ["escalate", "dept_old", "dept_apps"]

    await sync.maybe_escalate(
        {
            "id": 9,
            "labels": [*before, "dealer_y"],
            "custom_attributes": dict(attrs),
            "changed_attributes": _labels_change(before, [*before, "dealer_y"]),
        }
    )

    sent = json.loads(notify_route.calls[0].request.content)
    assert sent["departments"] == []
    assert sent["dealers"] == ["y"]
    get_proton_config_client.cache_clear()


@respx.mock
async def test_label_change_given_as_comma_strings_is_read(monkeypatch):
    attrs = {_TARGETS: {"dept:apps": _AT}, _STAMP: _AT}
    _stateful_email_conversation(monkeypatch, attrs=attrs)
    notify_route = respx.post(f"{PROTON}/escalation/notify").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )

    await sync.maybe_escalate(
        {
            "id": 9,
            "labels": ["escalate", "dept_apps", "dealer_y"],
            "custom_attributes": dict(attrs),
            "changed_attributes": _labels_change(
                "escalate, dept_apps", "escalate, dept_apps, dealer_y"
            ),
        }
    )

    sent = json.loads(notify_route.calls[0].request.content)
    assert sent["departments"] == []
    assert sent["dealers"] == ["y"]
    get_proton_config_client.cache_clear()

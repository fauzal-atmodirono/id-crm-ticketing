"""media_notes.maybe_post_media_notes: private notes that transcribe voice notes
and read photos, videos and PDFs for the agent.

Key invariants: a note is never posted twice (the `media-note:<message_id>` key
is claimed BEFORE the backend call and stays claimed on failure), the task never
raises, and model text is posted as plain private-note text, trimmed.
"""

import json

import httpx
import respx

from app.clients.deps import get_proton_config_client
from app.config import get_settings
from app.services import media_notes

CHATWOOT = "http://chatwoot-rails:3000"
PROTON = "http://proton-backend:8080"
MSGS = f"{CHATWOOT}/api/v1/accounts/1/conversations/20/messages"


def _payload(message_id=501, message_type="incoming", attachments=None, private=False):
    return {
        "event": "message_created",
        "id": message_id,
        "content": "",
        "message_type": message_type,
        "private": private,
        "conversation": {"id": 20},
        "inbox": {"id": 7},
        "attachments": [{"file_type": "audio"}] if attachments is None else attachments,
    }


def _enable(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "media_agent_notes_enabled", True)
    monkeypatch.setattr(settings, "proton_backend_url", PROTON)
    monkeypatch.setattr(settings, "proton_backend_key", "k")
    get_proton_config_client.cache_clear()


def _inbox(channel="Channel::TwilioSms", medium="whatsapp"):
    respx.get(f"{CHATWOOT}/api/v1/accounts/1/inboxes/7").mock(
        return_value=httpx.Response(
            200, json={"id": 7, "channel_type": channel, "medium": medium}
        )
    )


def _describe(notes, status=200):
    return respx.post(f"{PROTON}/assist/describe-media").mock(
        return_value=httpx.Response(status, json=notes)
    )


def _posted(route):
    return [json.loads(c.request.content) for c in route.calls]


VOICE = {
    "kind": "voice_note",
    "language": "ms",
    "transcript": "Kereta saya tak boleh hidup",
    "english": "My car won't start",
}


@respx.mock
async def test_voice_note_posts_one_private_note(monkeypatch):
    _enable(monkeypatch)
    _inbox()
    _describe([VOICE])
    note_route = respx.post(MSGS).mock(return_value=httpx.Response(200, json={"id": 1}))

    await media_notes.maybe_post_media_notes(_payload())

    (body,) = _posted(note_route)
    assert body["private"] is True
    assert body["content"] == (
        "\U0001f399 Voice note (Bahasa Melayu): 'Kereta saya tak boleh hidup' "
        "/ In English: 'My car won't start'"
    )
    get_proton_config_client.cache_clear()


@respx.mock
async def test_photo_note_has_issue_and_questions(monkeypatch):
    _enable(monkeypatch)
    _inbox()
    _describe(
        [
            {
                "kind": "photo",
                "summary": "Dashboard with red battery light",
                "likely_issue": "Charging fault",
                "follow_ups": ["Does it start?", "When did the light come on?"],
            }
        ]
    )
    note_route = respx.post(MSGS).mock(return_value=httpx.Response(200, json={"id": 1}))

    await media_notes.maybe_post_media_notes(_payload(attachments=[{"file_type": "image"}]))

    (body,) = _posted(note_route)
    assert body["content"] == (
        "\U0001f4f7 Photo: Dashboard with red battery light Likely issue: Charging fault "
        "Ask: Does it start? / When did the light come on?"
    )
    get_proton_config_client.cache_clear()


@respx.mock
async def test_pdf_note_has_no_transcript(monkeypatch):
    _enable(monkeypatch)
    _inbox()
    _describe(
        [{"kind": "document", "summary": "Workshop invoice", "likely_issue": "Disputed charge"}]
    )
    note_route = respx.post(MSGS).mock(return_value=httpx.Response(200, json={"id": 1}))

    await media_notes.maybe_post_media_notes(_payload(attachments=[{"file_type": "file"}]))

    (body,) = _posted(note_route)
    assert body["content"] == "\U0001f4c4 Document: Workshop invoice Likely issue: Disputed charge"
    get_proton_config_client.cache_clear()


@respx.mock
async def test_too_large_posts_a_skip_note_but_unreadable_and_too_many_do_not(monkeypatch):
    _enable(monkeypatch)
    _inbox()
    _describe(
        [
            {"kind": "video", "skipped": "too_large"},
            {"kind": "photo", "skipped": "unreadable"},
            {"kind": "photo", "skipped": "too_many"},
        ]
    )
    note_route = respx.post(MSGS).mock(return_value=httpx.Response(200, json={"id": 1}))

    await media_notes.maybe_post_media_notes(_payload())

    (body,) = _posted(note_route)
    assert body["private"] is True
    assert "video" in body["content"].lower() and "too large" in body["content"].lower()
    get_proton_config_client.cache_clear()


@respx.mock
async def test_model_text_is_trimmed(monkeypatch):
    _enable(monkeypatch)
    _inbox()
    _describe([{**VOICE, "transcript": "x" * 5000, "english": "z" * 5000}])
    note_route = respx.post(MSGS).mock(return_value=httpx.Response(200, json={"id": 1}))

    await media_notes.maybe_post_media_notes(_payload())

    (body,) = _posted(note_route)
    assert body["content"].count("x") <= 1000
    assert body["content"].count("z") <= 1000
    get_proton_config_client.cache_clear()


@respx.mock
async def test_burst_posts_one_note_per_message(monkeypatch):
    _enable(monkeypatch)
    _inbox()
    describe = _describe([VOICE])
    note_route = respx.post(MSGS).mock(return_value=httpx.Response(200, json={"id": 1}))

    await media_notes.maybe_post_media_notes(_payload(message_id=1))
    await media_notes.maybe_post_media_notes(_payload(message_id=2))
    await media_notes.maybe_post_media_notes(_payload(message_id=3))

    assert note_route.call_count == 3
    ids = [json.loads(c.request.content)["message_id"] for c in describe.calls]
    assert ids == ["1", "2", "3"]
    get_proton_config_client.cache_clear()


@respx.mock
async def test_redelivery_posts_once(monkeypatch):
    _enable(monkeypatch)
    _inbox()
    describe = _describe([VOICE])
    note_route = respx.post(MSGS).mock(return_value=httpx.Response(200, json={"id": 1}))

    await media_notes.maybe_post_media_notes(_payload())
    await media_notes.maybe_post_media_notes(_payload())

    assert note_route.call_count == 1
    assert describe.call_count == 1
    get_proton_config_client.cache_clear()


@respx.mock
async def test_outgoing_and_text_only_messages_ignored(monkeypatch):
    _enable(monkeypatch)
    _inbox()
    describe = _describe([VOICE])
    note_route = respx.post(MSGS).mock(return_value=httpx.Response(200, json={"id": 1}))

    await media_notes.maybe_post_media_notes(_payload(message_type="outgoing"))
    await media_notes.maybe_post_media_notes(_payload(message_id=2, attachments=[]))
    await media_notes.maybe_post_media_notes(_payload(message_id=3, private=True))

    assert not describe.called
    assert not note_route.called
    get_proton_config_client.cache_clear()


@respx.mock
async def test_non_whatsapp_inbox_ignored(monkeypatch):
    _enable(monkeypatch)
    _inbox(channel="Channel::Email", medium=None)
    describe = _describe([VOICE])
    note_route = respx.post(MSGS).mock(return_value=httpx.Response(200, json={"id": 1}))

    await media_notes.maybe_post_media_notes(_payload())

    assert not describe.called
    assert not note_route.called
    get_proton_config_client.cache_clear()


@respx.mock
async def test_flag_off_does_nothing(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr(get_settings(), "media_agent_notes_enabled", False)
    inbox = respx.get(f"{CHATWOOT}/api/v1/accounts/1/inboxes/7")
    describe = _describe([VOICE])

    await media_notes.maybe_post_media_notes(_payload())

    assert not inbox.called
    assert not describe.called
    get_proton_config_client.cache_clear()


@respx.mock
async def test_backend_down_posts_nothing_and_does_not_raise(monkeypatch):
    _enable(monkeypatch)
    _inbox()
    respx.post(f"{PROTON}/assist/describe-media").mock(side_effect=httpx.ConnectError("down"))
    note_route = respx.post(MSGS).mock(return_value=httpx.Response(200, json={"id": 1}))

    await media_notes.maybe_post_media_notes(_payload())

    assert not note_route.called
    get_proton_config_client.cache_clear()


@respx.mock
async def test_backend_failure_leaves_key_claimed_so_retry_never_duplicates(monkeypatch):
    _enable(monkeypatch)
    _inbox()
    describe = respx.post(f"{PROTON}/assist/describe-media").mock(
        return_value=httpx.Response(500)
    )
    note_route = respx.post(MSGS).mock(return_value=httpx.Response(200, json={"id": 1}))

    await media_notes.maybe_post_media_notes(_payload())
    # Backend recovers; a redelivery must still post nothing.
    describe.mock(return_value=httpx.Response(200, json=[VOICE]))
    await media_notes.maybe_post_media_notes(_payload())

    assert not note_route.called
    get_proton_config_client.cache_clear()


@respx.mock
async def test_note_post_failure_does_not_raise(monkeypatch):
    _enable(monkeypatch)
    _inbox()
    _describe([VOICE])
    respx.post(MSGS).mock(return_value=httpx.Response(500))

    await media_notes.maybe_post_media_notes(_payload())
    get_proton_config_client.cache_clear()


def test_message_created_dispatches_to_media_notes(monkeypatch):
    import hashlib
    import hmac
    import time

    from fastapi.testclient import TestClient

    from app.main import create_app

    seen = []

    async def _fake(payload):
        seen.append(payload)

    monkeypatch.setattr("app.services.media_notes.maybe_post_media_notes", _fake)
    body = json.dumps({"event": "message_created", "id": 9}).encode()
    ts = str(int(time.time()))
    sig = hmac.new(
        get_settings().chatwoot_webhook_secret.encode(), f"{ts}.".encode() + body, hashlib.sha256
    ).hexdigest()
    headers = {
        "X-Chatwoot-Signature": f"sha256={sig}",
        "X-Chatwoot-Timestamp": ts,
        "X-Chatwoot-Delivery": f"media-{ts}",
        "Content-Type": "application/json",
    }
    with TestClient(create_app()) as client:
        res = client.post("/webhooks/chatwoot", content=body, headers=headers)
    assert res.status_code == 200
    assert seen and seen[0]["id"] == 9


def test_media_notes_task_runs_after_the_cheap_stamps(monkeypatch):
    """Final review M4: the slow media task is queued LAST on message_created,
    so the business-hours stamp, the customer-update stamp and the bounce
    handler are not held up behind Gemini calls."""
    import hashlib
    import hmac
    import time

    from fastapi.testclient import TestClient

    from app.main import create_app

    order = []

    def _recorder(name):
        async def _fake(payload):
            order.append(name)

        return _fake

    for target, name in (
        ("app.services.media_notes.maybe_post_media_notes", "media_notes"),
        ("app.services.sync.maybe_stamp_business_hours", "business_hours"),
        ("app.services.sync.maybe_stamp_customer_update", "customer_update"),
        ("app.services.bounce_handler.maybe_handle_bounce", "bounce"),
        ("app.services.escalation_replies.maybe_link_escalation_reply", "escalation_reply"),
        ("app.services.dept_suggestion.maybe_suggest_department", "dept_suggestion"),
    ):
        monkeypatch.setattr(target, _recorder(name))
    body = json.dumps({"event": "message_created", "id": 10}).encode()
    ts = str(int(time.time()))
    sig = hmac.new(
        get_settings().chatwoot_webhook_secret.encode(), f"{ts}.".encode() + body, hashlib.sha256
    ).hexdigest()
    headers = {
        "X-Chatwoot-Signature": f"sha256={sig}",
        "X-Chatwoot-Timestamp": ts,
        "X-Chatwoot-Delivery": f"media-order-{ts}",
        "Content-Type": "application/json",
    }
    with TestClient(create_app()) as client:
        res = client.post("/webhooks/chatwoot", content=body, headers=headers)
    assert res.status_code == 200
    assert order[-1] == "media_notes"
    assert {"business_hours", "customer_update", "bounce"} <= set(order[:-1])


def test_model_text_cannot_carry_markdown_links():
    """Final review M5: model text is untrusted; markdown link and image
    syntax is neutralised so neither renders as a link in the private note."""
    note = media_notes.format_note(
        {
            "kind": "photo",
            "summary": "Dashboard photo. [Click here](https://evil.test/x) for details",
            "likely_issue": "![warning light](https://evil.test/pixel.png) engine light",
            "follow_ups": ["See [a [nested] link](https://evil.test/n)?"],
        }
    )
    assert note is not None
    assert "](" not in note
    assert "Click here" in note and "warning light" in note
    assert "Dashboard photo." in note and "engine light" in note

    voice = media_notes.format_note(
        {"kind": "voice_note", "transcript": "call [me](tel:123)", "english": "[x](y)"}
    )
    assert voice is not None and "](" not in voice

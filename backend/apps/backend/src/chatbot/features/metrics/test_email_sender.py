from __future__ import annotations

from email.message import EmailMessage
from typing import Any
from unittest.mock import MagicMock

from chatbot.features.metrics.email_sender import SmtpEmailSender
from chatbot.platform.config import Settings


def _settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {
        "smtp_host": "smtp.example.com",
        "smtp_port": 587,
        "smtp_user": "user@example.com",
        "smtp_password": "secret",
        "smtp_from": "noreply@proton.my",
    }
    base.update(kw)
    return Settings(_env_file=None, **base)


def _capture_smtp() -> tuple[list[EmailMessage], MagicMock]:
    sent: list[EmailMessage] = []

    class _FakeSMTP:
        def __init__(self, host: str, port: int) -> None:
            pass
        def __enter__(self) -> _FakeSMTP:
            return self
        def __exit__(self, *_: Any) -> None:
            pass
        def starttls(self) -> None:
            pass
        def login(self, user: str, pw: str) -> None:
            pass
        def send_message(self, msg: EmailMessage) -> None:
            sent.append(msg)

    return sent, _FakeSMTP  # type: ignore[return-value]


def test_send_sets_from_to_and_subject() -> None:
    sent, factory = _capture_smtp()
    sender = SmtpEmailSender(_settings(), smtp_factory=factory)
    sender.send(
        to=["alice@proton.my"],
        cc=[],
        subject="Case #42 escalated",
        body="Please review.",
        attachments=[],
    )
    assert len(sent) == 1
    assert sent[0]["From"] == "noreply@proton.my"
    assert "alice@proton.my" in sent[0]["To"]
    assert sent[0]["Subject"] == "Case #42 escalated"


def test_send_adds_cc_header() -> None:
    sent, factory = _capture_smtp()
    sender = SmtpEmailSender(_settings(), smtp_factory=factory)
    sender.send(
        to=["alice@proton.my"],
        cc=["manager@proton.my"],
        subject="s",
        body="b",
        attachments=[],
    )
    assert "manager@proton.my" in sent[0]["Cc"]


def test_send_attaches_files() -> None:
    sent, factory = _capture_smtp()
    sender = SmtpEmailSender(_settings(), smtp_factory=factory)
    sender.send(
        to=["a@b.my"],
        cc=[],
        subject="s",
        body="b",
        attachments=[("report.pdf", b"%PDF", "application/pdf")],
    )
    payloads = list(sent[0].iter_attachments())
    assert len(payloads) == 1
    assert payloads[0].get_filename() == "report.pdf"


def test_send_no_op_when_to_is_empty() -> None:
    sent, factory = _capture_smtp()
    sender = SmtpEmailSender(_settings(), smtp_factory=factory)
    sender.send(to=[], cc=[], subject="s", body="b", attachments=[])
    assert sent == []


def test_send_no_op_when_smtp_host_is_empty() -> None:
    sent, factory = _capture_smtp()
    sender = SmtpEmailSender(_settings(smtp_host=""), smtp_factory=factory)
    sender.send(to=["a@b.my"], cc=[], subject="s", body="b", attachments=[])
    assert sent == []


def test_send_sets_reply_to_when_given() -> None:
    sent, factory = _capture_smtp()
    sender = SmtpEmailSender(_settings(), smtp_factory=factory)
    sender.send(
        to=["dealer@test"],
        cc=[],
        subject="[CASE-42] hello",
        body="body",
        attachments=[],
        reply_to="support+case42@test",
    )
    assert sent[0]["Reply-To"] == "support+case42@test"


def test_send_omits_reply_to_by_default() -> None:
    sent, factory = _capture_smtp()
    sender = SmtpEmailSender(_settings(), smtp_factory=factory)
    sender.send(to=["dealer@test"], cc=[], subject="hello", body="body", attachments=[])
    assert sent[0]["Reply-To"] is None


# ---------------------------------------------------------------------------
# Threading the customer acknowledgement onto their own mail (2026-08-19)
# ---------------------------------------------------------------------------


def test_in_reply_to_sets_both_threading_headers() -> None:
    """Gmail and Outlook thread on References; In-Reply-To alone is honoured
    inconsistently, so both go out."""
    sent, factory = _capture_smtp()
    sender = SmtpEmailSender(_settings(), smtp_factory=factory)

    sender.send(
        to=["alex@customer.example"],
        cc=[],
        subject="Update on your case (#42)",
        body="b",
        attachments=[],
        in_reply_to="<CAB5fbLT@mail.gmail.com>",
    )

    assert sent[0]["In-Reply-To"] == "<CAB5fbLT@mail.gmail.com>"
    assert sent[0]["References"] == "<CAB5fbLT@mail.gmail.com>"


def test_a_bare_message_id_gets_its_angle_brackets() -> None:
    """Chatwoot stores source_id bare, and an unbracketed msg-id is not a
    valid header -- so the sender adds them rather than every caller."""
    sent, factory = _capture_smtp()
    sender = SmtpEmailSender(_settings(), smtp_factory=factory)

    sender.send(
        to=["alex@customer.example"],
        cc=[],
        subject="s",
        body="b",
        attachments=[],
        in_reply_to="CAB5fbLT@mail.gmail.com",
    )

    assert sent[0]["In-Reply-To"] == "<CAB5fbLT@mail.gmail.com>"


def test_no_in_reply_to_sets_neither_header() -> None:
    """Every existing caller must keep producing byte-identical mail."""
    sent, factory = _capture_smtp()
    sender = SmtpEmailSender(_settings(), smtp_factory=factory)

    sender.send(to=["a@b.c"], cc=[], subject="s", body="b", attachments=[])

    assert sent[0]["In-Reply-To"] is None
    assert sent[0]["References"] is None


def test_html_part_is_added_as_alternative() -> None:
    sent, factory = _capture_smtp()
    sender = SmtpEmailSender(_settings(), smtp_factory=factory)
    sender.send(
        to=["alice@proton.my"],
        cc=[],
        subject="s",
        body="plain body",
        attachments=[("a.jpg", b"xx", "image/jpeg")],
        html="<p>html body</p>",
    )
    msg = sent[0]
    assert msg.get_content_type() == "multipart/mixed"
    types = [p.get_content_type() for p in msg.walk()]
    assert "text/plain" in types and "text/html" in types and "image/jpeg" in types
    assert "plain body" in msg.get_body(preferencelist=("plain",)).get_content()
    assert "html body" in msg.get_body(preferencelist=("html",)).get_content()


def test_send_returns_true_when_accepted() -> None:
    _, factory = _capture_smtp()
    sender = SmtpEmailSender(_settings(), smtp_factory=factory)
    assert sender.send(["a@proton.my"], [], "s", "b", []) is True


def test_send_returns_false_on_smtp_error() -> None:
    class _Boom:
        def __init__(self, host: str, port: int) -> None:
            pass

        def __enter__(self) -> _Boom:
            return self

        def __exit__(self, *_: Any) -> None:
            pass

        def starttls(self) -> None:
            pass

        def login(self, user: str, pw: str) -> None:
            pass

        def send_message(self, msg: EmailMessage) -> None:
            raise OSError("smtp down")

    sender = SmtpEmailSender(_settings(), smtp_factory=_Boom)  # type: ignore[arg-type]
    assert sender.send(["a@proton.my"], [], "s", "b", []) is False


def test_send_returns_false_when_no_recipients() -> None:
    _, factory = _capture_smtp()
    sender = SmtpEmailSender(_settings(), smtp_factory=factory)
    assert sender.send([], [], "s", "b", []) is False


def test_send_never_raises_on_header_with_newline() -> None:
    sent, factory = _capture_smtp()
    sender = SmtpEmailSender(_settings(), smtp_factory=factory)
    result = sender.send(["a@proton.my"], [], "line1\nBcc: x@evil.test", "b", [])
    assert result is False
    assert sent == []

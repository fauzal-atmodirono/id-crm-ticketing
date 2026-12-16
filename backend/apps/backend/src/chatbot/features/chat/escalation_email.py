"""Render the internal escalation email (plain text + HTML). Pure, no I/O.

Why a separate module: the notifier decides *who* to email and *what* to
attach; this module only turns already-gathered facts into a message, so it
can be tested without SMTP, Chatwoot or settings.

The HTML is deliberately old-school: table layout and inline styles only,
because Outlook and Gmail drop <style> blocks and ignore flexbox. No external
images or fonts (they are blocked by default and leak opens). Every
interpolated value goes through ``html.escape`` -- customer messages and the
agent's note are untrusted text, and the CRM link is escaped for its
attribute. The text part carries the same facts in the same order, so a
client that cannot show HTML loses nothing.

The CRM link and the transcript are internal: this email goes to staff and
dealers, never to the customer.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from html import escape
from typing import Literal


@dataclass(frozen=True)
class TranscriptLine:
    at: str  # "10 Dec, 09:02", tenant local time
    sender: str  # "Ahmad", "Proton", "Yuda"
    text: str


HistoryKind = Literal["customer", "agent", "dealer_reply", "team_message", "escalation_sent"]


@dataclass(frozen=True)
class HistoryEntry:
    """One row of the case history carried by the dealer & team email."""

    at: str  # "10 Dec, 09:02", tenant local time
    who: str  # "Ahmad", "Yuda", "Proton", "Komang"
    to: str | None  # agent reply: the customer; team_message/escalation_sent: recipients
    text: str  # quoted trail removed, at most 2000 characters
    kind: HistoryKind


@dataclass(frozen=True)
class EscalationContent:
    conv_id: str
    title: str  # first incoming message, one line, <=100 chars
    transcript: tuple[TranscriptLine, ...]  # oldest first, at most 10
    customer_name: str | None = None
    customer_phone: str | None = None
    customer_email: str | None = None
    vehicle: str | None = None  # "Proton X50 · DMO 1101"
    vehicle_model: str | None = None
    channel: str | None = None  # "WhatsApp", "Email", "Phone", "Facebook", ...
    priority: str | None = None
    agent_name: str | None = None
    agent_message: str | None = None
    escalated_at: str | None = None  # "10 Dec 2026, 09:12"
    customer_in_reply_to: str | None = None
    vehicle_plate: str | None = None  # "DMO 1101" alone, for lookups


@dataclass(frozen=True)
class RenderedEmail:
    subject: str
    text: str
    html: str


def _e(value: str) -> str:
    return escape(value, quote=True)


def _join(parts: list[str | None], sep: str = " · ") -> str:
    return sep.join(p for p in parts if p)


def _subject(c: EscalationContent, target_label: str) -> str:
    # Customer and model are dropped (with their separator) when unknown, so
    # the subject never shows an empty "·" slot.
    # Whitespace (CR/LF included) is collapsed in every part: names come from
    # contact data, and a newline in a header is an injection, not a subject.
    parts = [f"[CASE-{c.conv_id}] Escalation: {target_label}", c.customer_name, c.vehicle_model]
    return _join([" ".join(p.split()) if p else p for p in parts])


def _facts(c: EscalationContent, target_label: str) -> list[tuple[str, str]]:
    case = _join([f"#{c.conv_id}", c.channel, f"Priority {c.priority}" if c.priority else None])
    customer = _join([c.customer_name, c.customer_phone, c.customer_email])
    rows = [("Case", case), ("Customer", customer), ("Vehicle", c.vehicle or ""),
            ("Sent to", target_label)]
    return [(k, v) for k, v in rows if v]


def _who_when(c: EscalationContent, escalated_to: str) -> str:
    who = c.agent_name or "An agent"
    when = f" on {c.escalated_at}" if c.escalated_at else ""
    return f"{who} escalated this case to {escalated_to}{when}."


def _text(c: EscalationContent, target_label: str, escalated_to: str, crm_link: str | None,
          attachment_names: list[str], skipped: list[str], hint: str) -> str:
    lines = [f"Case #{c.conv_id} needs your action", _who_when(c, escalated_to), ""]
    if crm_link:
        lines += [f"Open case #{c.conv_id} in the CRM: {crm_link}", ""]
    if c.agent_message:
        lines += [f"Message from {c.agent_name or 'the agent'}:", c.agent_message, ""]
    lines += [f"{k}: {v}" for k, v in _facts(c, target_label)]
    if c.transcript:
        lines += ["", "What the customer said:"]
        lines += [f"[{t.at}] {t.sender}: {t.text}" for t in c.transcript]
    if attachment_names or skipped:
        lines += ["", "Attachments:"]
        lines += [f"- {n}" for n in attachment_names]
        lines += [f"- Not attached: {s}" for s in skipped]
    lines += ["", hint]
    return "\n".join(lines) + "\n"


_LABEL = "font-size:12px;font-weight:600;color:#52525b;text-transform:uppercase;letter-spacing:0.04em"
_FONT = "font-family:Arial,Helvetica,sans-serif"


def _html(c: EscalationContent, target_label: str, escalated_to: str, crm_link: str | None,
          attachment_names: list[str], skipped: list[str], hint: str) -> str:
    out: list[str] = []
    out.append(
        f'<h1 style="margin:0;font-size:22px;font-weight:700;color:#18181b">'
        f"Case #{_e(c.conv_id)} needs your action</h1>"
        f'<p style="margin:6px 0 0;font-size:14px;color:#52525b">{_e(_who_when(c, escalated_to))}</p>'
    )
    if crm_link:
        out.append(
            '<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin-top:18px">'
            f'<tr><td style="background:#c2410c;border-radius:8px">'
            f'<a href="{_e(crm_link)}" style="display:inline-block;padding:11px 18px;color:#ffffff;'
            f'text-decoration:none;font-weight:600;font-size:14px">Open case #{_e(c.conv_id)} in the CRM</a>'
            "</td></tr></table>"
        )
    if c.agent_message:
        out.append(
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
            'style="margin-top:18px"><tr><td style="background:#fff7ed;border:1px solid #fed7aa;'
            'border-radius:10px;padding:14px 16px">'
            '<div style="font-size:12px;font-weight:600;color:#9a3412;text-transform:uppercase;'
            f'letter-spacing:0.04em">Message from {_e(c.agent_name or "the agent")}</div>'
            # pre-wrap: HTML would collapse the agent's line breaks.
            '<p style="margin:6px 0 0;font-size:15px;color:#18181b;white-space:pre-wrap">'
            f"{_e(c.agent_message)}</p>"
            "</td></tr></table>"
        )
    rows = "".join(
        f'<tr><th scope="row" align="left" style="width:32%;font-weight:500;color:#71717a;'
        f'padding:9px 0;border-bottom:1px solid #f4f4f5">{_e(k)}</th>'
        f'<td style="padding:9px 0;border-bottom:1px solid #f4f4f5">{_e(v)}</td></tr>'
        for k, v in _facts(c, target_label)
    )
    out.append(
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'style="margin-top:18px;font-size:14px;color:#18181b">{rows}</table>'
    )
    if c.transcript:
        # pre-wrap: a customer's multi-line message keeps its line breaks.
        lines = "".join(
            '<tr><td valign="top" style="width:96px;padding:5px 12px 5px 0;color:#71717a">'
            f'{_e(t.at)}</td><td style="padding:5px 0;white-space:pre-wrap">'
            f"<strong>{_e(t.sender)}:</strong> {_e(t.text)}</td></tr>"
            for t in c.transcript
        )
        out.append(
            f'<div style="margin-top:18px;{_LABEL}">What the customer said</div>'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
            f'style="margin-top:6px;font-size:14px;color:#18181b">{lines}</table>'
        )
    if attachment_names or skipped:
        items = "".join(
            f'<tr><td style="padding:3px 0;font-weight:600">{_e(n)}</td></tr>' for n in attachment_names
        ) + "".join(
            f'<tr><td style="padding:3px 0;color:#52525b">Not attached: {_e(s)}</td></tr>' for s in skipped
        )
        out.append(
            f'<div style="margin-top:18px;{_LABEL}">Attachments</div>'
            '<table role="presentation" cellpadding="0" cellspacing="0" border="0" '
            f'style="margin-top:6px;font-size:14px;color:#18181b">{items}</table>'
        )
    out.append(
        '<p style="margin:18px 0 0;padding-top:14px;border-top:1px solid #e4e4e7;font-size:13px;'
        f'color:#52525b">{_e(hint)}</p>'
    )
    body = "".join(out)
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8"></head>'
        f'<body style="margin:0;padding:0;background:#f4f4f5;{_FONT}">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="background:#f4f4f5"><tr><td align="center" style="padding:24px 12px">'
        '<table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0" '
        'style="width:600px;max-width:100%;background:#ffffff;border:1px solid #e4e4e7;border-radius:12px">'
        '<tr><td style="background:#18181b;color:#ffffff;padding:12px 24px;font-size:13px;'
        'font-weight:600;letter-spacing:0.02em;border-radius:12px 12px 0 0">'
        "Proton Customer Care · Escalation</td></tr>"
        f'<tr><td style="padding:24px;{_FONT}">{body}</td></tr>'
        "</table></td></tr></table></body></html>"
    )


def render_internal(
    content: EscalationContent,
    *,
    target_label: str,
    escalated_to: str,
    crm_link: str | None,
    attachment_names: list[str],
    skipped: list[str],
) -> RenderedEmail:
    """Build subject, text and HTML for one department/dealer leg.

    ``target_label`` and ``escalated_to`` are supplied by the caller and
    rendered as given (escaped in the HTML).
    """
    hint = (
        f"Reply to this email to update the case. Your reply is added to case "
        f"#{content.conv_id} for the agent. Please keep [CASE-{content.conv_id}] in the subject."
    )
    args = (content, target_label, escalated_to, crm_link, attachment_names, skipped, hint)
    return RenderedEmail(
        subject=_subject(content, target_label),
        text=_text(*args),
        html=_html(*args),
    )


# --- the dealer & team email (reply modes) -----------------------------------

TEAM_REPLY_FOOTER = (
    "Reply all so everyone keeps the same history. Your reply is added to "
    "case #{conv_id} and is not sent to the customer."
)


def _team_subject(c: EscalationContent, target_label: str | None) -> str:
    head = (
        f"[CASE-{c.conv_id}] Re: Escalation: {target_label}"
        if target_label
        else f"[CASE-{c.conv_id}] Case update"
    )
    parts = [head, c.customer_name, c.vehicle_model]
    return _join([" ".join(p.split()) if p else p for p in parts])


def _history_who(h: HistoryEntry) -> str:
    return f"{h.who} \u2192 {h.to}" if h.to else h.who


def _team_text(c: EscalationContent, history: Sequence[HistoryEntry], message: str,
               agent_name: str | None, target_label: str | None, crm_link: str | None) -> str:
    lines = [f"Case #{c.conv_id} update from Proton Customer Care", ""]
    if crm_link:
        lines += [f"Open case #{c.conv_id} in the CRM: {crm_link}", ""]
    lines += [f"Message from {agent_name or 'the agent'}:", message, ""]
    lines += [f"{k}: {v}" for k, v in _facts(c, target_label or "") if k != "Sent to"]
    if history:
        lines += ["", "Case history (newest first):"]
        lines += [f"[{h.at}] {_history_who(h)}: {h.text}" for h in history]
    lines += ["", TEAM_REPLY_FOOTER.format(conv_id=c.conv_id)]
    return "\n".join(lines) + "\n"


def _team_html(c: EscalationContent, history: Sequence[HistoryEntry], message: str,
               agent_name: str | None, target_label: str | None, crm_link: str | None) -> str:
    out: list[str] = [
        f'<h1 style="margin:0;font-size:22px;font-weight:700;color:#18181b">'
        f"Case #{_e(c.conv_id)} update</h1>"
    ]
    if crm_link:
        out.append(
            '<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin-top:18px">'
            f'<tr><td style="background:#c2410c;border-radius:8px">'
            f'<a href="{_e(crm_link)}" style="display:inline-block;padding:11px 18px;color:#ffffff;'
            f'text-decoration:none;font-weight:600;font-size:14px">Open case #{_e(c.conv_id)} in the CRM</a>'
            "</td></tr></table>"
        )
    out.append(
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="margin-top:18px"><tr><td style="background:#fff7ed;border:1px solid #fed7aa;'
        'border-radius:10px;padding:14px 16px">'
        '<div style="font-size:12px;font-weight:600;color:#9a3412;text-transform:uppercase;'
        f'letter-spacing:0.04em">Message from {_e(agent_name or "the agent")}</div>'
        '<p style="margin:6px 0 0;font-size:15px;color:#18181b;white-space:pre-wrap">'
        f"{_e(message)}</p></td></tr></table>"
    )
    rows = "".join(
        f'<tr><th scope="row" align="left" style="width:32%;font-weight:500;color:#71717a;'
        f'padding:9px 0;border-bottom:1px solid #f4f4f5">{_e(k)}</th>'
        f'<td style="padding:9px 0;border-bottom:1px solid #f4f4f5">{_e(v)}</td></tr>'
        for k, v in _facts(c, target_label or "")
        if k != "Sent to"
    )
    out.append(
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'style="margin-top:18px;font-size:14px;color:#18181b">{rows}</table>'
    )
    if history:
        lines = "".join(
            '<tr><td valign="top" style="width:96px;padding:5px 12px 5px 0;color:#71717a">'
            f'{_e(h.at)}</td><td style="padding:5px 0;white-space:pre-wrap">'
            f"<strong>{_e(_history_who(h))}:</strong> {_e(h.text)}</td></tr>"
            for h in history
        )
        out.append(
            f'<div style="margin-top:18px;{_LABEL}">Case history (newest first)</div>'
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
            f'style="margin-top:6px;font-size:14px;color:#18181b">{lines}</table>'
        )
    out.append(
        '<p style="margin:18px 0 0;padding-top:14px;border-top:1px solid #e4e4e7;font-size:13px;'
        f'color:#52525b">{_e(TEAM_REPLY_FOOTER.format(conv_id=c.conv_id))}</p>'
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8"></head>'
        f'<body style="margin:0;padding:0;background:#f4f4f5;{_FONT}">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="background:#f4f4f5"><tr><td align="center" style="padding:24px 12px">'
        '<table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0" '
        'style="width:600px;max-width:100%;background:#ffffff;border:1px solid #e4e4e7;border-radius:12px">'
        '<tr><td style="background:#18181b;color:#ffffff;padding:12px 24px;font-size:13px;'
        'font-weight:600;letter-spacing:0.02em;border-radius:12px 12px 0 0">'
        "Proton Customer Care \u00b7 Dealer &amp; team</td></tr>"
        f'<tr><td style="padding:24px;{_FONT}">{"".join(out)}</td></tr>'
        "</table></td></tr></table></body></html>"
    )


def render_team_reply(
    content: EscalationContent,
    *,
    history: Sequence[HistoryEntry],
    message: str,
    agent_name: str | None,
    target_label: str | None,
    crm_link: str | None,
) -> RenderedEmail:
    """The dealer & team email: the agent's message, the case facts and the history.

    ``history`` is rendered in the order given (newest first). Internal: it goes
    to staff and dealers, never to the customer.
    """
    args = (content, history, message, agent_name, target_label, crm_link)
    return RenderedEmail(
        subject=_team_subject(content, target_label),
        text=_team_text(*args),
        html=_team_html(*args),
    )


# --- forwarding a reply to the people it left out ---------------------------

FORWARD_BANNER = "Forwarded by Proton CRM because the reply did not include you. Please reply all."
_CASE_TAG = re.compile(r"\[CASE-[^\]]*\]")


def render_forward(
    *,
    conv_id: str,
    reply_subject: str,
    sender: str,
    to: Sequence[str],
    cc: Sequence[str],
    text: str,
) -> RenderedEmail:
    """A dealer's reply, re-sent to the people it left out. Internal only.

    The banner leads both parts so a forward that comes back (a reply-all to
    it, an auto-responder) is recognised and never forwarded again."""
    bare = " ".join(_CASE_TAG.sub(" ", reply_subject or "").split())
    subject = " ".join(f"[CASE-{conv_id}] Fwd: {bare}".split())
    head = [f"From: {' '.join(sender.split())}"]
    head.append(f"To: {', '.join(to)}")
    if cc:
        head.append(f"Cc: {', '.join(cc)}")
    plain = "\n".join([FORWARD_BANNER, "", *head, "", text]) + "\n"
    lines = "".join(f'<div style="color:#52525b;font-size:13px">{_e(h)}</div>' for h in head)
    body = (
        f'<p style="margin:0;font-size:14px;font-weight:600;color:#9a3412">{_e(FORWARD_BANNER)}</p>'
        f'<div style="margin-top:12px">{lines}</div>'
        '<p style="margin:14px 0 0;font-size:15px;color:#18181b;white-space:pre-wrap">'
        f"{_e(text)}</p>"
    )
    html = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8"></head>'
        f'<body style="margin:0;padding:24px;background:#ffffff;{_FONT}">{body}</body></html>'
    )
    return RenderedEmail(subject=subject, text=plain, html=html)

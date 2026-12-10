from __future__ import annotations

import re

from chatbot.features.chat.escalation_email import (
    EscalationContent,
    TranscriptLine,
    render_internal,
)

MSG = "Engine light came on this morning. Please call Ahmad today to book a service slot at Petaling Jaya."


def _content(**kw) -> EscalationContent:
    base = dict(
        conv_id="335",
        title="Engine light came on",
        transcript=(
            TranscriptLine("10 Dec, 09:02", "Ahmad", "Hi, the engine light on my X50 came on."),
            TranscriptLine("10 Dec, 09:03", "Proton", "Thanks Ahmad, passing this to aftersales."),
        ),
        customer_name="Ahmad",
        customer_phone="+60000000101",
        vehicle="Proton X50 · DMO 1101",
        vehicle_model="Proton X50",
        channel="WhatsApp",
        priority="Medium",
        agent_name="Yuda",
        agent_message=MSG,
        escalated_at="10 Dec 2026, 09:12",
    )
    base.update(kw)
    return EscalationContent(**base)


def _render(c):
    return render_internal(c, target_label="Aftersales", escalated_to="Aftersales",
                           crm_link=None, attachment_names=[], skipped=[])


def test_subject_carries_case_tag_department_customer_and_model():
    r = render_internal(_content(), target_label="Aftersales", escalated_to="Aftersales and Petaling Jaya",
                        crm_link=None, attachment_names=[], skipped=[])
    assert r.subject == "[CASE-335] Escalation: Aftersales · Ahmad · Proton X50"


def test_subject_drops_missing_customer_and_model():
    assert _render(_content(customer_name=None)).subject == "[CASE-335] Escalation: Aftersales · Proton X50"
    assert _render(_content(vehicle_model=None)).subject == "[CASE-335] Escalation: Aftersales · Ahmad"
    assert _render(_content(customer_name=None, vehicle_model=None)).subject == "[CASE-335] Escalation: Aftersales"


def test_html_escapes_customer_and_agent_text():
    c = _content(agent_message="<b>call</b>", transcript=(TranscriptLine("10 Dec, 09:02", "Ahmad", "<img src=x onerror=alert(1)>"),))
    r = render_internal(c, target_label="Aftersales", escalated_to="Aftersales", crm_link=None, attachment_names=[], skipped=[])
    assert "<img src=x" not in r.html and "&lt;img src=x onerror=alert(1)&gt;" in r.html
    assert "&lt;b&gt;call&lt;/b&gt;" in r.html


def test_html_keeps_line_breaks_in_the_message_and_the_transcript():
    """HTML collapses newlines; the agent's message and a customer's
    multi-line message keep theirs (escaped, never turned into markup)."""
    c = _content(
        agent_message="Line one\nLine <two>",
        transcript=(TranscriptLine("10 Dec, 09:02", "Ahmad", "Hi\nthe light\nis on"),),
    )
    html = _render(c).html
    message = re.search(r"<p [^>]*>Line one\nLine &lt;two&gt;</p>", html)
    assert message and "white-space:pre-wrap" in message.group(0)
    cell = re.search(r"<td [^>]*><strong>Ahmad:</strong> Hi\nthe light\nis on</td>", html)
    assert cell and "white-space:pre-wrap" in cell.group(0)


def test_link_button_only_when_link_known():
    with_link = render_internal(_content(), target_label="Aftersales", escalated_to="Aftersales",
                                crm_link="https://crm.example/app/accounts/1/conversations/335", attachment_names=[], skipped=[])
    without = render_internal(_content(), target_label="Aftersales", escalated_to="Aftersales",
                              crm_link=None, attachment_names=[], skipped=[])
    assert 'href="https://crm.example/app/accounts/1/conversations/335"' in with_link.html
    assert "Open case #335 in the CRM" in with_link.text
    assert "Open case #335 in the CRM" not in without.html
    assert "Open case #335 in the CRM" not in without.text


def test_link_attribute_is_escaped():
    r = render_internal(_content(), target_label="A", escalated_to="A",
                        crm_link='https://x.example/?a="1"&b=2', attachment_names=[], skipped=[])
    assert 'href="https://x.example/?a=&quot;1&quot;&amp;b=2"' in r.html


def test_agent_message_block_only_when_message_given():
    with_msg = _render(_content(agent_message="Please call Ahmad today."))
    without = _render(_content(agent_message=None))
    assert "Message from Yuda" in with_msg.html and "Please call Ahmad today." in with_msg.text
    assert "Message from" not in without.html and "Message from" not in without.text


def test_attachments_and_skip_notes_listed():
    r = render_internal(_content(), target_label="Aftersales", escalated_to="Aftersales", crm_link=None,
                        attachment_names=["dashboard.jpg"], skipped=["video.mp4 (too large)"])
    assert "dashboard.jpg" in r.html and "dashboard.jpg" in r.text
    assert "video.mp4 (too large)" in r.html and "video.mp4 (too large)" in r.text


def test_reply_hint_names_the_case_tag():
    r = _render(_content())
    assert "Please keep [CASE-335] in the subject." in r.html
    assert "Please keep [CASE-335] in the subject." in r.text


def test_subject_is_single_line_even_with_newlines_in_names():
    r = _render(_content(customer_name="Ahmad\r\nBcc: x@evil.test", vehicle_model="Proton\nX50"))
    assert "\r" not in r.subject and "\n" not in r.subject
    assert r.subject == "[CASE-335] Escalation: Aftersales · Ahmad Bcc: x@evil.test · Proton X50"


# --- the dealer & team email (reply modes) -----------------------------------

from chatbot.features.chat.escalation_email import (  # noqa: E402
    TEAM_REPLY_FOOTER,
    HistoryEntry,
    render_team_reply,
)


def _hist(*texts: str) -> list[HistoryEntry]:
    return [HistoryEntry(f"10 Dec, 09:0{i}", "Ahmad", None, t, "customer")
            for i, t in enumerate(texts)]


def _team(c=None, **kw):
    args = dict(history=[], message="Please confirm the ETA.", agent_name="Yuda",
                target_label="Aftersales", crm_link=None)
    args.update(kw)
    return render_team_reply(c or _content(), **args)


def test_render_team_reply_escapes_message_and_history():
    r = _team(message="<img src=x onerror=alert(1)>", history=_hist("<script>x</script>"))
    assert "&lt;img" in r.html and "<img src=x" not in r.html
    assert "&lt;script&gt;" in r.html and "<script>" not in r.html


def test_render_team_reply_footer_exact():
    r = _team()
    footer = TEAM_REPLY_FOOTER.format(conv_id="335")
    assert footer in r.text and footer in r.html


def test_history_section_absent_when_empty():
    r = _team(history=[])
    assert "Case history" not in r.html and "Case history" not in r.text
    assert "Case history (newest first)" in _team(history=_hist("hi")).html


def test_history_rows_newest_first():
    r = _team(history=_hist("row-C", "row-B", "row-A"))
    assert r.html.index("row-C") < r.html.index("row-B") < r.html.index("row-A")
    assert r.text.index("row-C") < r.text.index("row-B") < r.text.index("row-A")


def test_history_row_shows_to_and_keeps_line_breaks():
    h = [HistoryEntry("10 Dec, 09:02", "Yuda", "Ahmad", "a\nb", "agent")]
    r = _team(history=h)
    assert "Yuda → Ahmad" in r.html and "Yuda → Ahmad" in r.text
    assert "white-space:pre-wrap" in r.html


def test_team_subject_without_targets():
    assert _team(target_label=None).subject == "[CASE-335] Case update · Ahmad · Proton X50"


def test_team_subject_with_target():
    assert _team().subject == "[CASE-335] Re: Escalation: Aftersales · Ahmad · Proton X50"


def test_team_subject_collapses_newlines():
    r = _team(_content(customer_name="Ah\r\nmad"), target_label="After\nsales")
    assert "\n" not in r.subject and "\r" not in r.subject
    assert r.subject == "[CASE-335] Re: Escalation: After sales · Ah mad · Proton X50"


def test_team_reply_banner_message_box_and_link():
    r = _team(crm_link="https://crm.example/c/335")
    assert "Proton Customer Care · Dealer &amp; team" in r.html
    assert "Message from Yuda" in r.html and "Message from Yuda" in r.text
    assert 'href="https://crm.example/c/335"' in r.html
    assert "Message from the agent" in _team(agent_name=None).text


def test_render_forward_subject_banner_and_escaping() -> None:
    from chatbot.features.chat.escalation_email import FORWARD_BANNER, render_forward

    assert (
        FORWARD_BANNER
        == "Forwarded by Proton CRM because the reply did not include you. Please reply all."
    )
    mail = render_forward(
        conv_id="335",
        reply_subject="Re: [CASE-335]   Re: Escalation: Aftersales",
        sender="pj@d.example",
        to=["support+case335@proton.example"],
        cc=["x@d.example"],
        text="<b>x</b>\nline two",
    )
    assert mail.subject == "[CASE-335] Fwd: Re: Re: Escalation: Aftersales"
    assert mail.text.startswith(FORWARD_BANNER)
    assert "From: pj@d.example" in mail.text
    assert "Cc: x@d.example" in mail.text
    assert mail.html.index(FORWARD_BANNER) < mail.html.index("&lt;b&gt;x&lt;/b&gt;")
    assert "<b>x</b>" not in mail.html
    assert "white-space:pre-wrap" in mail.html
    empty = render_forward(
        conv_id="9", reply_subject="", sender="s@x.test", to=[], cc=[], text="hi"
    )
    assert empty.subject == "[CASE-9] Fwd:"

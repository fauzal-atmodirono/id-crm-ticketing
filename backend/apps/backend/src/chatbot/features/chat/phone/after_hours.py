"""P11 Task 3 -- After-hours message and RSA 24/7 bypass.

Handles out-of-hours phone routing with bilingual greetings and voicemail options.
CRITICAL SAFETY INVARIANT: An out-of-hours RSA call MUST BYPASS voicemail and route
directly to RSA targets (PHONE_RSA_AFTER_HOURS_BYPASS defaults to True).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import structlog

from chatbot.features.chat.phone import ivr
from chatbot.features.chat.phone.ivr_prompts import (  # noqa: F401 -- re-exported
    AFTER_HOURS_EN,
    AFTER_HOURS_MS,
    VOICEMAIL_PROMPT,
)

if TYPE_CHECKING:
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

# Task 31: the wording lives in `ivr_prompts.py` (one module for every IVR
# prompt) and is re-exported here under the historical names; it is still
# verbatim the Studio flow's `after_hours_en` / `after_hours_ms` / `vm_prompt`,
# which `test_phone_after_hours.py` checks. The IVR (`ivr_router.py`) is this
# evaluator's caller; the AI phone path (menu off) uses
# `ai_path_after_hours_twiml` below, from the call queue's entry decision.
#
# History worth keeping: the first hand-written version told callers the wrong
# hours ("8 AM to 6 PM Monday through Friday", no weekend window).
AFTER_HOURS_PROMPT_EN = AFTER_HOURS_EN
AFTER_HOURS_PROMPT_MS = AFTER_HOURS_MS


def evaluate_after_hours_call(
    is_rsa: bool,
    is_within_business_hours: bool,
    settings: Settings,
) -> dict[str, Any]:
    """Evaluate whether an incoming call should go to after-hours voicemail or bypass."""
    if not settings.phone_after_hours_enabled:
        return {"action": "connect_in_hours", "reason": "after_hours_disabled"}

    # Business hours evaluation (fail open to in-hours on None/error)
    if is_within_business_hours:
        return {"action": "connect_in_hours", "reason": "within_business_hours"}

    # OUT OF HOURS BRANCH
    # Critical RSA bypass invariant: RSA callers 24/7 bypass after-hours message
    if is_rsa:
        if settings.phone_rsa_after_hours_bypass:
            _log.info("after_hours_rsa_bypass_activated", is_rsa=True)
            return {"action": "route_rsa_bypass", "reason": "rsa_24_7_bypass"}
        _log.warning("after_hours_rsa_bypass_disabled_by_config", is_rsa=True)

    # Standard out-of-hours call -> play prompt and offer voicemail
    return {
        "action": "play_after_hours_voicemail",
        "reason": "out_of_hours",
        "prompt_en": AFTER_HOURS_PROMPT_EN,
        "prompt_ms": AFTER_HOURS_PROMPT_MS,
    }


def ai_path_after_hours_twiml(settings: Settings, base: str, lang: str, urgent: bool) -> str | None:
    """Task 4 (RFP 3.1.4, B-IVR-03): the after-hours ending on the AI phone
    path (DTMF menu off), for a caller the call queue is about to take.

    The CALLER has already decided the call is out of hours -- it calls this
    only when its business-hours read came back closed. That read fails open
    (an unknown or failed lookup counts as within hours), so a lookup failure
    never reaches here and the caller keeps today's queue behaviour.

    Returns None -- the caller keeps today's behaviour -- when:
    - `phone_after_hours_enabled` or `phone_voicemail_ingest_enabled` is off
      (the message asks the caller to leave a voicemail, so the two only make
      sense together);
    - there is no public base to build the signed `<Record action>` from;
    - the call is urgent AND `phone_rsa_after_hours_bypass` is on: the normal
      ring and queue run (urgent calls queue at any hour; the queue's timeout
      dials the RSA line).

    An urgent call with the bypass OFF is treated exactly like a non-urgent
    one: the bypass flag is the only thing that sends an urgent call into the
    queue at night (logged, as in `evaluate_after_hours_call`).

    Otherwise: the bilingual after-hours message (caller's language first),
    then voicemail with `cat=unselected`, `reason=after_hours` -- the IVR's own
    `ivr.after_hours_twiml`, so the wording and `<Record>` are identical.
    """
    if not (settings.phone_after_hours_enabled and settings.phone_voicemail_ingest_enabled):
        return None
    if not base:
        _log.warning("after_hours_ai_path_no_base_url")
        return None
    if urgent:
        if settings.phone_rsa_after_hours_bypass:
            _log.info("after_hours_rsa_bypass_activated", is_rsa=True, path="ai")
            return None
        _log.warning("after_hours_rsa_bypass_disabled_by_config", is_rsa=True, path="ai")
    lang = lang if lang in ivr.LANGUAGES else "en"
    return ivr.after_hours_twiml(settings, base, lang, "unselected")

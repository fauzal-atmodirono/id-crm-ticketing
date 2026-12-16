"""Port-selection tests for PHONE_KB_MERGED_ENABLED (roadmap P4).

Default off: the phone bridge uses orchestrator._knowledge_port unchanged.
Enabled: uses the merged CRM FAQ + pgvector port (either injected directly or
attached to app.state.phone_knowledge_port by main.py).
"""

from __future__ import annotations

from types import SimpleNamespace

from chatbot.features.chat.router import ChatRouter
from chatbot.platform.config import Settings


def _orchestrator(base_port: object) -> SimpleNamespace:
    return SimpleNamespace(
        _knowledge_port=base_port,
        _conversation_log_port=None,
        _tts_port=None,
        _settings=Settings(_env_file=None),
    )


def test_flag_off_keeps_orchestrator_knowledge_port() -> None:
    base, merged = object(), object()
    router = ChatRouter(_orchestrator(base), phone_knowledge_port=merged)  # type: ignore[arg-type]
    settings = Settings(_env_file=None, phone_kb_merged_enabled=False)
    app = SimpleNamespace(state=SimpleNamespace(phone_knowledge_port=merged))
    assert router._phone_knowledge_port(settings, app) is base


def test_flag_on_uses_injected_merged_port() -> None:
    base, merged = object(), object()
    router = ChatRouter(_orchestrator(base), phone_knowledge_port=merged)  # type: ignore[arg-type]
    settings = Settings(_env_file=None, phone_kb_merged_enabled=True)
    assert router._phone_knowledge_port(settings) is merged


def test_flag_on_uses_app_state_merged_port() -> None:
    base, merged = object(), object()
    router = ChatRouter(_orchestrator(base))  # type: ignore[arg-type]
    settings = Settings(_env_file=None, phone_kb_merged_enabled=True)
    app = SimpleNamespace(state=SimpleNamespace(phone_knowledge_port=merged))
    assert router._phone_knowledge_port(settings, app) is merged


def test_flag_on_without_merged_port_falls_back_to_base() -> None:
    base = object()
    router = ChatRouter(_orchestrator(base))  # type: ignore[arg-type]
    settings = Settings(_env_file=None, phone_kb_merged_enabled=True)
    assert router._phone_knowledge_port(settings, SimpleNamespace(state=SimpleNamespace())) is base

"""Master and child cases reach the real app (main.py wiring).

The router's own tests build it by hand, so they would pass with main.py
never mounting it. Booting bootstrap_application() and getting the flag's
404 (not FastAPI's generic route-missing 404) proves the routes are there.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from chatbot.test_phone_caller_context_wiring import _boot, _clean_settings  # noqa: F401


def test_the_case_links_routes_are_mounted(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _boot(monkeypatch, MASTER_CHILD_CASES_ENABLED="false")
    with TestClient(app) as client:
        res = client.get("/case-links/1")
        master = client.delete("/case-links/1/master")
    assert res.status_code == 404
    assert master.status_code == 404
    assert "MASTER_CHILD_CASES_ENABLED" in master.json()["detail"]
    assert "MASTER_CHILD_CASES_ENABLED" in res.json()["detail"]

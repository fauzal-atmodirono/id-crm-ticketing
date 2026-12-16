"""Task 35 A -- `/admin/anomaly-thresholds` is mounted by the real app.

A router nobody mounts is the failure mode this run has hit repeatedly
(`test_p9_wiring.py`'s docstring), so the proof is a request against
`bootstrap_application()`: 401 without a key shows the route is there AND its
permission dependency ran; 404 with the flag off shows it is gated. The
Firestore edge is the only thing faked.
"""

from __future__ import annotations

from typing import Any, ClassVar

import pytest
from fastapi.testclient import TestClient

_API_KEY = "t35-wiring-key"


class _FakeSnapshot:
    def __init__(self, data: dict[str, Any] | None) -> None:
        self._data = data

    @property
    def exists(self) -> bool:
        return self._data is not None

    def to_dict(self) -> dict[str, Any] | None:
        return dict(self._data) if self._data is not None else None


class _FakeDoc:
    def __init__(self, store: dict[str, dict[str, Any]], doc_id: str) -> None:
        self._store, self._id = store, doc_id

    def get(self) -> _FakeSnapshot:
        return _FakeSnapshot(self._store.get(self._id))

    def set(self, data: dict[str, Any]) -> None:
        self._store[self._id] = dict(data)

    def delete(self) -> None:
        self._store.pop(self._id, None)


class _FakeCollection:
    def __init__(self, store: dict[str, dict[str, Any]]) -> None:
        self._store = store

    def document(self, doc_id: str) -> _FakeDoc:
        return _FakeDoc(self._store, doc_id)


class _FakeFirestore:
    """Class-level documents: the store builds a fresh client per call."""

    documents: ClassVar[dict[str, dict[str, Any]]] = {}

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def collection(self, _name: str) -> _FakeCollection:
        return _FakeCollection(_FakeFirestore.documents)


@pytest.fixture(autouse=True)
def _clean() -> Any:
    _FakeFirestore.documents = {}
    yield
    _FakeFirestore.documents = {}
    from chatbot.platform.config import get_settings  # noqa: PLC0415

    get_settings.cache_clear()


def _boot(monkeypatch: pytest.MonkeyPatch, **env: str) -> TestClient:
    for name in (
        "ANOMALY_THRESHOLDS_ADMIN_ENABLED",
        "ANOMALY_HOURLY_ENABLED",
        "ANOMALY_ZSCORE_K",
        "ANOMALY_MIN_BASELINE",
        "ANOMALY_HOURLY_ZSCORE_K",
        "ANOMALY_HOURLY_MIN_BASELINE",
        "DASHBOARD_FRESHNESS_ENABLED",
        "RBAC_ENABLED",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "us-central1")
    monkeypatch.setenv("PROTON_BACKEND_KEY", _API_KEY)
    monkeypatch.setenv("CHATWOOT_WEBHOOK_SECRET", "t35-wiring-secret")
    monkeypatch.setattr(
        "chatbot.features.metrics.anomaly_thresholds_store.firestore.Client", _FakeFirestore
    )
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    from chatbot.main import bootstrap_application  # noqa: PLC0415
    from chatbot.platform.config import get_settings  # noqa: PLC0415

    get_settings.cache_clear()
    return TestClient(bootstrap_application())


def test_the_thresholds_admin_is_mounted_and_permission_gated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _boot(monkeypatch, ANOMALY_THRESHOLDS_ADMIN_ENABLED="true")
    assert client.get("/admin/anomaly-thresholds").status_code == 401
    res = client.put(
        "/admin/anomaly-thresholds",
        json={"daily": {"zscore_k": 4, "min_baseline": 30}},
        headers={"x-api-key": _API_KEY},
    )
    assert res.status_code == 200, res.text
    # ...and the real daily anomaly endpoint applies it on the next read.
    body = client.get("/metrics/anomalies").json()
    assert (body["zscore_k"], body["min_baseline"], body["thresholds_source"]) == (
        4.0,
        30,
        "admin",
    )


def test_the_thresholds_admin_404s_with_the_flag_off(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _boot(monkeypatch)
    res = client.get("/admin/anomaly-thresholds", headers={"x-api-key": _API_KEY})
    assert res.status_code == 404
    assert "thresholds_source" not in client.get("/metrics/anomalies").json()

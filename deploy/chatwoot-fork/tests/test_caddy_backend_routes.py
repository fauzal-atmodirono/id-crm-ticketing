"""The CRM vhost must forward the fork's Escalate dialog calls to the backend.

adminRequest fetches `${backendUrl}/escalation/dialog/:id` on the CRM's own
origin (PROTON_BACKEND_PUBLIC_URL). Caddy forwards only the prefixes on the
`@proton_backend` matcher to the backend; everything else falls through to
Chatwoot Rails, whose HTML 404 the Escalate button (patch 0110, hidden on any
error) would swallow, so the feature would be silently invisible -- the
/alerts/* incident add-tenant.sh describes. Hence: every backend matcher, in
the tenant template and in the committed default vhost, lists
/escalation/dialog/*.

And ONLY that: the rest of /escalation/* (notify, contacts, acknowledge,
departments) is service-to-service behind the shared API key and must stay
unreachable from the public vhost, so no matcher may route a wider
/escalation prefix.
"""
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
ADD_TENANT = REPO / "deploy" / "scripts" / "add-tenant.sh"
DEFAULT_VHOST = REPO / "deploy" / "caddy" / "tenants" / "default.caddy"
# How many CRM vhosts (backend matchers) each file carries.
MATCHERS = {ADD_TENANT: 1, DEFAULT_VHOST: 2}
WARNING = "/escalation/dialog/* and /escalation/team-reply/* ONLY, never /escalation/*:"


def _matchers(path: Path) -> list[list[str]]:
    """The path list of every `@proton_backend path ...` line."""
    return [
        line.split()[2:]
        for line in path.read_text().splitlines()
        if line.strip().startswith("@proton_backend path ")
    ]


@pytest.mark.parametrize("path", list(MATCHERS), ids=lambda p: p.name)
def test_every_backend_matcher_routes_the_escalate_dialog(path):
    matchers = _matchers(path)
    assert len(matchers) == MATCHERS[path]
    for paths in matchers:
        assert "/escalation/dialog/*" in paths
        assert "/escalation/team-reply/*" in paths


@pytest.mark.parametrize("path", list(MATCHERS), ids=lambda p: p.name)
def test_no_matcher_exposes_the_rest_of_escalation(path):
    for paths in _matchers(path):
        escalation = [p for p in paths if p.startswith("/escalation")]
        assert escalation == ["/escalation/dialog/*", "/escalation/team-reply/*"], escalation


@pytest.mark.parametrize("path", list(MATCHERS), ids=lambda p: p.name)
def test_the_narrow_route_is_explained_next_to_each_matcher(path):
    lines = path.read_text().splitlines()
    for i, line in enumerate(lines):
        if line.strip().startswith("@proton_backend path "):
            comment = "\n".join(lines[max(0, i - 10) : i])
            assert WARNING in comment
            assert "service-to-service" in comment


@pytest.mark.parametrize("path", list(MATCHERS), ids=lambda p: p.name)
def test_forward_reply_is_never_public(path):
    """The forward route is service-to-service (agent -> backend, x-api-key)."""
    for paths in _matchers(path):
        assert not [p for p in paths if p.startswith("/escalation/forward-reply")]


@pytest.mark.parametrize("path", list(MATCHERS), ids=lambda p: p.name)
def test_the_comment_names_forward_reply_as_service_to_service(path):
    assert "forward-reply" in path.read_text()

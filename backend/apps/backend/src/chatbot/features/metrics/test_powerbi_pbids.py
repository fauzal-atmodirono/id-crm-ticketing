"""The committed Power BI connection file must point at Proton's dataset and
carry no credential.

Why a test: the .pbids is the one reviewable piece of the Power BI artefact (the
.pbix is a Desktop-only binary). Left on its REPLACE_WITH_ placeholders, Desktop
opens an empty Navigator and nobody notices until go-live. A credential in it
would be committed to git, so the service-account key must only ever be supplied
at sign-in time in Desktop.
"""

import json
import re
from pathlib import Path

PBIDS = Path(__file__).parent / "docs" / "proton-crm.pbids"


def _load() -> dict:
    return json.loads(PBIDS.read_text())


def test_pbids_names_proton_dataset_and_project():
    conn = _load()["connections"][0]
    assert conn["details"]["protocol"] == "google-bigquery"
    address = conn["details"]["address"]
    assert address["project"] == "lv-playground-genai"
    assert address["dataset"] == "proton_crm"


def test_pbids_has_no_placeholders_left():
    assert "REPLACE_WITH" not in PBIDS.read_text()


def test_pbids_contains_no_credentials():
    text = PBIDS.read_text()
    assert not re.search(r"BEGIN (RSA )?PRIVATE KEY", text)
    for field in ("private_key", "private_key_id", "client_secret", "access_token", "refresh_token", "password"):
        assert field not in text
    # No service-account json shape either.
    assert '"type": "service_account"' not in text
    assert "credentials" not in _load()["connections"][0]["details"]

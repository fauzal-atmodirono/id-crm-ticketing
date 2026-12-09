"""Unit tests for Chatwoot attribute-definition sync (P10 Task 3, FIX-76).

The sidebar cascade (fork patches 0036/0050/0109) filters options by PREFIX,
so these tests pin the exact strings: "Division", "Division: Category",
"Division: Category: Detail". The anchor test seeds the shipped Appendix A
defaults through the real seeder and compares the sync's output with what
`chatwoot-config/provision_case_taxonomy.py` provisioned from the same env --
the live definitions agents use today.
"""

from __future__ import annotations

import json
from typing import Any, ClassVar

import httpx
import pytest
import respx

from chatbot.features.taxonomy import chatwoot_sync
from chatbot.features.taxonomy.chatwoot_sync import (
    EmptyTaxonomyError,
    get_sync_state,
    picker_values,
    plan_taxonomy_sync,
    reset_sync_state,
    sync_taxonomy_to_chatwoot,
)
from chatbot.features.taxonomy.seed import DIVISIONS_ROOT_KEY, seed_taxonomy_from_env
from chatbot.features.taxonomy.store import TaxonomyNode, TaxonomyStore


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
        self._store = store
        self._id = doc_id

    def get(self) -> _FakeSnapshot:
        return _FakeSnapshot(self._store.get(self._id))

    def set(self, data: dict[str, Any]) -> None:
        self._store[self._id] = dict(data)


class _FakeCollection:
    def __init__(self, store: dict[str, dict[str, Any]]) -> None:
        self._store = store

    def document(self, doc_id: str) -> _FakeDoc:
        return _FakeDoc(self._store, doc_id)

    def get(self) -> list[_FakeSnapshot]:
        return [_FakeSnapshot(data) for data in self._store.values()]


class _FakeFirestore:
    documents: ClassVar[dict[str, dict[str, Any]]] = {}

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def collection(self, _name: str) -> _FakeCollection:
        return _FakeCollection(_FakeFirestore.documents)

    @staticmethod
    def reset() -> None:
        _FakeFirestore.documents = {}


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeFirestore.reset()
    reset_sync_state()
    monkeypatch.setattr("chatbot.features.taxonomy.store.firestore.Client", _FakeFirestore)


@pytest.fixture
def settings():
    from chatbot.platform.config import get_settings

    return get_settings()


@pytest.fixture
def store(settings) -> TaxonomyStore:
    return TaxonomyStore(settings)


def _node(level: int, key: str, label: str, parent: str | None = None, **kw: Any) -> TaxonomyNode:
    return TaxonomyNode(level=level, key=key, label=label, parent=parent, **kw)


def _small_tree() -> list[TaxonomyNode]:
    return [
        _node(1, "type_inquiry", "Inquiry", sort_order=0),
        _node(1, "type_complaint", "Complaint", sort_order=10),
        _node(1, DIVISIONS_ROOT_KEY, "Case divisions", sort_order=20),
        _node(2, "div_sales", "Sales", DIVISIONS_ROOT_KEY, sort_order=0),
        _node(2, "div_charging", "Charging", DIVISIONS_ROOT_KEY, sort_order=10),
        _node(3, "cat_sales_delivery", "Delivery", "div_sales", sort_order=0),
        _node(3, "cat_sales_refund", "Refund", "div_sales", sort_order=10),
        _node(3, "cat_charging_public", "Public Charging", "div_charging", sort_order=0),
        # Details numbered globally, like the seeder does from the env list.
        _node(4, "det_sales_delivery_delay", "Delay", "cat_sales_delivery", sort_order=0),
        _node(4, "det_charging_public_price", "Price", "cat_charging_public", sort_order=10),
        _node(4, "det_sales_refund_delay", "Delay", "cat_sales_refund", sort_order=20),
        _node(4, "det_sales_delivery_eta", "No ETA", "cat_sales_delivery", sort_order=30),
    ]


# --- picker_values: the exact strings agents see ---------------------------


def test_case_category_holds_the_division_labels_not_the_case_types() -> None:
    values = picker_values(_small_tree())
    assert values["case_category"] == ["Sales", "Charging"]


def test_case_subcategory_is_division_prefixed_in_tree_order() -> None:
    values = picker_values(_small_tree())
    assert values["case_subcategory"] == [
        "Sales: Delivery",
        "Sales: Refund",
        "Charging: Public Charging",
    ]


def test_case_detail_is_the_full_path_in_global_sort_order() -> None:
    values = picker_values(_small_tree())
    assert values["case_detail"] == [
        "Sales: Delivery: Delay",
        "Charging: Public Charging: Price",
        "Sales: Refund: Delay",
        "Sales: Delivery: No ETA",
    ]


def test_case_type_holds_the_types_without_the_neutral_divisions_root() -> None:
    values = picker_values(_small_tree())
    assert values["case_type"] == ["Inquiry", "Complaint"]


def test_every_child_value_is_prefixed_by_a_parent_value_the_cascade_can_match() -> None:
    values = picker_values(_small_tree())
    for parent_key, child_key in (
        ("case_category", "case_subcategory"),
        ("case_subcategory", "case_detail"),
    ):
        for child in values[child_key]:
            assert any(child.startswith(f"{p}: ") for p in values[parent_key]), child


def test_a_retired_node_is_no_longer_offered() -> None:
    nodes = _small_tree()
    next(n for n in nodes if n.key == "det_sales_refund_delay").active = False
    assert "Sales: Refund: Delay" not in picker_values(nodes)["case_detail"]


def test_retiring_a_division_withdraws_everything_under_it() -> None:
    nodes = _small_tree()
    next(n for n in nodes if n.key == "div_charging").active = False
    values = picker_values(nodes)
    assert values["case_category"] == ["Sales"]
    assert not any(v.startswith("Charging") for v in values["case_subcategory"])
    assert not any(v.startswith("Charging") for v in values["case_detail"])


def test_a_new_node_appears_and_a_rename_rewrites_its_descendants() -> None:
    nodes = _small_tree()
    nodes.append(_node(4, "det_sales_refund_new", "Partial", "cat_sales_refund", sort_order=25))
    next(n for n in nodes if n.key == "div_sales").label = "Sales & Booking"
    values = picker_values(nodes)
    assert values["case_category"][0] == "Sales & Booking"
    assert "Sales & Booking: Refund: Partial" in values["case_detail"]
    assert "Sales & Booking: Delivery" in values["case_subcategory"]


def test_a_node_hung_under_the_wrong_level_is_not_offered() -> None:
    nodes = _small_tree()
    nodes.append(_node(4, "det_bad", "Skips a level", "div_sales"))
    assert not any("Skips a level" in v for v in picker_values(nodes)["case_detail"])


def test_duplicate_strings_are_offered_once() -> None:
    nodes = _small_tree()
    nodes.append(
        _node(4, "det_sales_delivery_delay_2", "Delay", "cat_sales_delivery", sort_order=40)
    )
    assert picker_values(nodes)["case_detail"].count("Sales: Delivery: Delay") == 1


async def test_the_seeded_appendix_a_taxonomy_reproduces_the_provisioned_pickers(
    store: TaxonomyStore, settings
) -> None:
    """Byte-identical with what provision_case_taxonomy.py wrote on 2026-08-08.

    The one exception is the detail the store cannot hold: "Charging: Public
    Charging: others" and "...: Others" slugify to the same node key, so the
    store keeps the first spelling. That is the store's existing, documented
    behaviour (example.env, TAXONOMY_ADMIN_ENABLED), not the sync's choice.
    """
    await seed_taxonomy_from_env(store, settings)
    values = picker_values(await store.list_nodes(active_only=False))

    taxonomy = json.loads(settings.case_taxonomy_json)
    provisioned_categories = [v["label"] for v in taxonomy.values()]
    provisioned_subcategories = [
        f"{v['label']}: {sub}" for v in taxonomy.values() for sub in v["subcategories"]
    ]
    provisioned_details = json.loads(settings.case_detail_options_json)["options"]
    provisioned_types = json.loads(settings.case_type_options_json)["options"]

    collapsed = "Charging: Public Charging: Others"
    assert collapsed in provisioned_details
    assert values["case_category"] == provisioned_categories
    assert values["case_subcategory"] == provisioned_subcategories
    assert values["case_detail"] == [d for d in provisioned_details if d != collapsed]
    assert values["case_type"] == provisioned_types


# --- the HTTP side -----------------------------------------------------------

_BASE = "http://localhost:3000/api/v1/accounts/1"


def _definitions(**values: list[str]) -> list[dict[str, Any]]:
    ids = {"case_category": 1, "case_subcategory": 2, "case_detail": 3, "case_type": 4}
    return [
        {
            "id": ids[key],
            "attribute_key": key,
            "attribute_display_name": key.replace("_", " ").title(),
            "attribute_model": "conversation_attribute",
            "attribute_values": vals,
        }
        for key, vals in values.items()
    ]


def _seed_small_tree() -> None:
    for node in _small_tree():
        _FakeFirestore.documents[node.key] = {
            "level": node.level,
            "key": node.key,
            "label": node.label,
            "parent": node.parent,
            "active": node.active,
            "department": None,
            "sort_order": node.sort_order,
        }


@pytest.fixture
def chatwoot():
    with respx.mock(base_url=_BASE, assert_all_called=False) as mock:
        yield mock


async def test_the_sync_patches_by_definition_id_with_only_the_values(
    store: TaxonomyStore, settings, chatwoot
) -> None:
    _seed_small_tree()
    chatwoot.get("/custom_attribute_definitions").respond(
        json=_definitions(case_category=["Old"], case_subcategory=[], case_detail=[], case_type=[])
    )
    patches = {
        i: chatwoot.patch(f"/custom_attribute_definitions/{i}").respond(json={})
        for i in (1, 2, 3, 4)
    }

    assert await sync_taxonomy_to_chatwoot(store, settings) is True

    sent = json.loads(patches[1].calls.last.request.content)
    # No attribute_display_name: the old sync renamed "Case Category" to
    # "case_category" in every agent's sidebar.
    assert sent == {"attribute_values": ["Sales", "Charging"]}
    assert json.loads(patches[3].calls.last.request.content)["attribute_values"][0] == (
        "Sales: Delivery: Delay"
    )
    assert get_sync_state() == {"out_of_sync": False, "last_error": None}


async def test_an_attribute_that_already_matches_is_not_patched(
    store: TaxonomyStore, settings, chatwoot
) -> None:
    _seed_small_tree()
    current = picker_values(_small_tree())
    chatwoot.get("/custom_attribute_definitions").respond(json=_definitions(**current))
    patch_route = chatwoot.patch(url__regex=r".*/custom_attribute_definitions/\d+").respond(json={})

    assert await sync_taxonomy_to_chatwoot(store, settings) is True
    assert patch_route.call_count == 0


async def test_an_empty_store_read_never_wipes_the_pickers(
    store: TaxonomyStore, settings, chatwoot
) -> None:
    # list_nodes swallows Firestore errors and returns [] -- indistinguishable
    # from an empty store. Either way the pickers must be left alone.
    get_route = chatwoot.get("/custom_attribute_definitions").respond(json=[])
    patch_route = chatwoot.patch(url__regex=r".*/custom_attribute_definitions/\d+").respond(json={})

    assert await sync_taxonomy_to_chatwoot(store, settings) is False
    assert get_route.call_count == 0
    assert patch_route.call_count == 0
    state = get_sync_state()
    assert state["out_of_sync"] is True
    assert "refusing" in state["last_error"]


async def test_a_level_with_no_options_is_skipped_rather_than_cleared(
    store: TaxonomyStore, settings, chatwoot
) -> None:
    _seed_small_tree()
    for key in [k for k, d in _FakeFirestore.documents.items() if d["level"] == 4]:
        del _FakeFirestore.documents[key]
    chatwoot.get("/custom_attribute_definitions").respond(
        json=_definitions(
            case_category=["Old"], case_subcategory=[], case_detail=["Keep me"], case_type=[]
        )
    )
    detail_patch = chatwoot.patch("/custom_attribute_definitions/3").respond(json={})
    chatwoot.patch(url__regex=r".*/custom_attribute_definitions/[124]").respond(json={})

    assert await sync_taxonomy_to_chatwoot(store, settings) is True
    assert detail_patch.call_count == 0


async def test_a_missing_definition_fails_the_sync_but_the_rest_still_lands(
    store: TaxonomyStore, settings, chatwoot
) -> None:
    _seed_small_tree()
    defs = _definitions(case_category=[], case_subcategory=[], case_type=[])
    chatwoot.get("/custom_attribute_definitions").respond(json=defs)
    category_patch = chatwoot.patch("/custom_attribute_definitions/1").respond(json={})
    chatwoot.patch(url__regex=r".*/custom_attribute_definitions/[24]").respond(json={})

    assert await sync_taxonomy_to_chatwoot(store, settings) is False
    assert category_patch.call_count == 1
    assert "case_detail" in get_sync_state()["last_error"]


async def test_a_contact_attribute_sharing_the_key_is_never_written(
    store: TaxonomyStore, settings, chatwoot
) -> None:
    _seed_small_tree()
    defs = _definitions(case_subcategory=[], case_detail=[], case_type=[])
    defs.append(
        {
            "id": 99,
            "attribute_key": "case_category",
            "attribute_model": "contact_attribute",
            "attribute_values": [],
        }
    )
    chatwoot.get("/custom_attribute_definitions").respond(json=defs)
    contact_patch = chatwoot.patch("/custom_attribute_definitions/99").respond(json={})
    chatwoot.patch(url__regex=r".*/custom_attribute_definitions/[234]").respond(json={})

    assert await sync_taxonomy_to_chatwoot(store, settings) is False
    assert contact_patch.call_count == 0


async def test_a_failed_definitions_read_surfaces_out_of_sync(
    store: TaxonomyStore, settings, chatwoot
) -> None:
    _seed_small_tree()
    chatwoot.get("/custom_attribute_definitions").mock(side_effect=httpx.ConnectError("down"))

    assert await sync_taxonomy_to_chatwoot(store, settings) is False
    assert get_sync_state()["out_of_sync"] is True


async def test_a_failed_patch_surfaces_out_of_sync_and_a_retry_reconciles(
    store: TaxonomyStore, settings, chatwoot
) -> None:
    _seed_small_tree()
    chatwoot.get("/custom_attribute_definitions").respond(
        json=_definitions(case_category=[], case_subcategory=[], case_detail=[], case_type=[])
    )
    route = chatwoot.patch(url__regex=r".*/custom_attribute_definitions/\d+")
    route.respond(status_code=500)

    assert await sync_taxonomy_to_chatwoot(store, settings) is False
    assert get_sync_state()["out_of_sync"] is True

    route.respond(json={})
    assert await sync_taxonomy_to_chatwoot(store, settings) is True
    assert get_sync_state()["out_of_sync"] is False


async def test_a_sync_failure_leaves_the_store_updated(
    store: TaxonomyStore, settings, chatwoot
) -> None:
    await store.create_node(TaxonomyNode(level=1, key="type_inquiry", label="Inquiry"))
    chatwoot.get("/custom_attribute_definitions").mock(side_effect=httpx.ConnectError("down"))
    await sync_taxonomy_to_chatwoot(store, settings)
    assert (await store.get_node("type_inquiry")) is not None


async def test_the_plan_reports_what_would_change_without_writing(
    store: TaxonomyStore, settings, chatwoot
) -> None:
    _seed_small_tree()
    current = picker_values(_small_tree())
    current["case_detail"] = [*current["case_detail"][1:], "Sales: Refund: Gone"]
    current["case_subcategory"] = list(reversed(current["case_subcategory"]))
    chatwoot.get("/custom_attribute_definitions").respond(json=_definitions(**current))
    patch_route = chatwoot.patch(url__regex=r".*/custom_attribute_definitions/\d+").respond(json={})

    plans = {p.key: p for p in await plan_taxonomy_sync(store, settings)}

    assert patch_route.call_count == 0
    assert plans["case_category"].action == "unchanged"
    assert plans["case_subcategory"].reordered_only is True
    assert plans["case_detail"].added == ["Sales: Delivery: Delay"]
    assert plans["case_detail"].removed == ["Sales: Refund: Gone"]


async def test_the_plan_refuses_an_empty_store(store: TaxonomyStore, settings) -> None:
    with pytest.raises(EmptyTaxonomyError):
        await plan_taxonomy_sync(store, settings)


async def test_the_dry_run_cli_writes_nothing(chatwoot, capsys: pytest.CaptureFixture[str]) -> None:
    _seed_small_tree()
    chatwoot.get("/custom_attribute_definitions").respond(
        json=_definitions(case_category=["Old"], case_subcategory=[], case_detail=[], case_type=[])
    )
    patch_route = chatwoot.patch(url__regex=r".*/custom_attribute_definitions/\d+").respond(json={})

    assert await chatwoot_sync._main([]) == 0

    out = capsys.readouterr().out
    assert patch_route.call_count == 0
    assert "case_category: update  (chatwoot 1 -> store 2)" in out
    assert "  + Sales" in out
    assert "  - Old" in out
    assert "dry run: nothing written" in out


async def test_the_cli_apply_writes(chatwoot, capsys: pytest.CaptureFixture[str]) -> None:
    _seed_small_tree()
    chatwoot.get("/custom_attribute_definitions").respond(
        json=_definitions(case_category=["Old"], case_subcategory=[], case_detail=[], case_type=[])
    )
    patch_route = chatwoot.patch(url__regex=r".*/custom_attribute_definitions/\d+").respond(json={})

    assert await chatwoot_sync._main(["--apply"]) == 0
    assert patch_route.call_count == 4
    assert "applied" in capsys.readouterr().out

"""P10 Task 3 -- Chatwoot custom-attribute definition sync.

Pushes the store's ACTIVE taxonomy into the Chatwoot custom-attribute
definitions the agents' conversation sidebar reads (case_category,
case_subcategory, case_detail, case_type), so a node added, renamed or
retired on the Case Taxonomy admin page reaches the agent picker without a
re-provision or a restart.

THE FORMAT IS THE CONTRACT (FIX-76 / TAX-002). Fork patches 0036/0050 (and
0109's `helper/protonCaseCascade.js`) build the sidebar cascade by PREFIX:
case_subcategory options are filtered to `"<selected case_category>: "`,
case_detail options to `"<selected case_subcategory>: "`. The live
definitions were provisioned by `chatwoot-config/provision_case_taxonomy.py`
in exactly that shape, so this module writes the same thing from the store:

    case_category     "<Division>"                         level-2 labels
    case_subcategory  "<Division>: <Category>"             level-3 paths
    case_detail       "<Division>: <Category>: <Detail>"   level-4 paths
    case_type         "<Type>"                             level-1 labels,
                                                           minus the seed's
                                                           neutral divisions root

The previous version of this module was the reason TAXONOMY_CHATWOOT_SYNC_ENABLED
had to stay off: it wrote the level-1 case TYPES (plus the "Case divisions"
root) into case_category and BARE level-4 labels into case_detail -- neither
matches any prefix the cascade filters on -- renamed each attribute's display
name to its raw key, kept retired nodes on offer, and addressed the PATCH by
attribute KEY where Chatwoot's route takes the numeric id (so every call
404'd, which is the only reason it never actually broke production).

ORDER. Divisions and categories come out in tree order (a parent's children
by `(sort_order, key)`, parents in their own order), which is how the env
seed and the provisioning script both listed them. Details come out by
`(sort_order, key)` across the whole level, because the seed numbered them
in one global sequence from CASE_DETAIL_OPTIONS_JSON: inside any one
category (the list an agent actually sees once a category is chosen) that is
the same order as the tree's, and across the unfiltered list it reproduces
the provisioned order byte-for-byte.

ACTIVE ONLY, AND REACHABLE ONLY. A node is offered only when it and every
ancestor are active -- the same rule `TaxonomyStore.tree()` uses, so the
agent picker shows exactly what the admin page's tree shows. A retired value
is dropped from the options; conversations already carrying it keep it (the
stored value is just a string on the conversation) and fork patch 0109
keeps it displayed in that conversation's sidebar.

WHAT THIS NEVER DOES.
- It never writes an attribute whose computed option list is empty. In
  particular `TaxonomyStore.list_nodes` swallows every read error and returns
  `[]`; trusting that would PATCH every picker to nothing on one Firestore
  timeout. An empty case_category refuses the whole sync instead.
- It never creates a definition (display name, type and model are the
  provisioning script's job) and never sends anything but `attribute_values`,
  so the sidebar labels operators see are left alone.
- It never PATCHes an attribute whose values already match.

The store is authoritative; the Chatwoot sync is downstream. A sync failure
leaves the store updated and surfaces an out_of_sync state for retry, rather
than rolling back an operator's edit.

DRY RUN. `python -m chatbot.features.taxonomy.chatwoot_sync` (inside the
backend container) prints what the sync WOULD write against what Chatwoot
holds now, writing nothing; `--apply` performs a one-off sync.
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import structlog

from chatbot.features.taxonomy.seed import DIVISIONS_ROOT_KEY
from chatbot.features.taxonomy.store import build_taxonomy_store
from chatbot.platform.config import get_settings

if TYPE_CHECKING:
    from chatbot.features.taxonomy.store import TaxonomyNode, TaxonomyStore
    from chatbot.platform.config import Settings

_log = structlog.get_logger(__name__)

# Written in this order. case_category first: it is the attribute the empty-
# store guard keys on, and the root of the cascade.
PICKER_ATTRIBUTES: tuple[str, ...] = (
    "case_category",
    "case_subcategory",
    "case_detail",
    "case_type",
)

# Tracks in-memory out-of-sync status for retry/surfacing
_SYNC_STATE: dict[str, Any] = {"out_of_sync": False, "last_error": None}

# Two saves in quick succession must not interleave their read-then-PATCH
# runs: the later read could otherwise be overwritten by the earlier one's
# slower PATCH. One process, one lock.
_SYNC_LOCK = asyncio.Lock()


def get_sync_state() -> dict[str, Any]:
    return dict(_SYNC_STATE)


def reset_sync_state() -> None:
    _SYNC_STATE["out_of_sync"] = False
    _SYNC_STATE["last_error"] = None


def _mark_out_of_sync(error: str) -> None:
    _SYNC_STATE["out_of_sync"] = True
    _SYNC_STATE["last_error"] = error


class ChatwootAttributeSyncError(Exception):
    pass


class EmptyTaxonomyError(Exception):
    """The store produced no case_category options -- empty or unreadable."""


def picker_values(nodes: list[TaxonomyNode]) -> dict[str, list[str]]:
    """The option list each picker attribute should hold, from store nodes.

    Pure: no I/O, so the exact strings agents will see are unit-testable.
    Duplicate strings (two nodes with the same label under the same parent)
    are offered once, first occurrence wins.
    """
    active = {n.key: n for n in nodes if n.active}

    def order(n: TaxonomyNode) -> tuple[int, str]:
        return (n.sort_order, n.key)

    children: dict[str, list[TaxonomyNode]] = {}
    roots: list[TaxonomyNode] = []
    for n in active.values():
        if n.level == 1:
            roots.append(n)
        elif n.parent in active and active[n.parent].level == n.level - 1:
            children.setdefault(n.parent, []).append(n)
    roots.sort(key=order)
    for siblings in children.values():
        siblings.sort(key=order)

    case_type: list[str] = []
    categories: list[str] = []
    subcategories: list[str] = []
    details: list[tuple[tuple[int, str], str]] = []

    for root in roots:
        if root.key != DIVISIONS_ROOT_KEY:
            case_type.append(root.label)
        for division in children.get(root.key, []):
            categories.append(division.label)
            for category in children.get(division.key, []):
                sub_path = f"{division.label}: {category.label}"
                subcategories.append(sub_path)
                for detail in children.get(category.key, []):
                    details.append((order(detail), f"{sub_path}: {detail.label}"))

    details.sort(key=lambda item: item[0])

    def unique(values: list[str]) -> list[str]:
        return list(dict.fromkeys(values))

    return {
        "case_category": unique(categories),
        "case_subcategory": unique(subcategories),
        "case_detail": unique([path for _, path in details]),
        "case_type": unique(case_type),
    }


@dataclass
class AttributePlan:
    """What the sync would do to one attribute definition."""

    key: str
    definition_id: int | None
    current: list[str] | None
    desired: list[str]

    @property
    def action(self) -> str:
        if not self.desired:
            return "skip_empty"
        if self.definition_id is None:
            return "missing_definition"
        if self.current == self.desired:
            return "unchanged"
        return "update"

    @property
    def added(self) -> list[str]:
        have = set(self.current or [])
        return [v for v in self.desired if v not in have]

    @property
    def removed(self) -> list[str]:
        want = set(self.desired)
        return [v for v in (self.current or []) if v not in want]

    @property
    def reordered_only(self) -> bool:
        return self.action == "update" and not self.added and not self.removed


class ChatwootTaxonomySyncer:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def _base_url(self) -> str:
        return f"{self._settings.chatwoot_api_url.rstrip('/')}/api/v1/accounts/{self._settings.chatwoot_account_id}"

    async def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        import httpx  # deferred import

        token = self._settings.chatwoot_api_token
        headers = {
            "Content-Type": "application/json",
            "api_access_token": token,
            "Api-Access-Token": token,
        }
        url = f"{self._base_url()}{path}"
        try:
            async with httpx.AsyncClient() as client:
                res = await client.request(method, url, json=payload, headers=headers, timeout=10.0)
                res.raise_for_status()
                return res.json() if res.content else {}
        except Exception as e:
            _log.error("chatwoot_attribute_sync_failed", method=method, path=path, error=str(e))
            raise ChatwootAttributeSyncError(f"Chatwoot sync {method} {path} failed: {e}") from e

    async def fetch_definitions(self) -> dict[str, dict[str, Any]]:
        """Conversation-attribute definitions keyed by attribute_key."""
        data = await self._request(
            "GET", "/custom_attribute_definitions?attribute_model=conversation_attribute"
        )
        found: dict[str, dict[str, Any]] = {}
        for defn in data if isinstance(data, list) else []:
            key = defn.get("attribute_key")
            # Defensive: should the query filter ever be ignored, a contact or
            # company attribute that happens to share the key is never written.
            if (
                key
                and defn.get("attribute_model", "conversation_attribute")
                == "conversation_attribute"
            ):
                found[key] = defn
        return found

    async def sync_custom_attribute(
        self, definition_id: int, attribute_key: str, option_values: list[str]
    ) -> bool:
        """Replace one definition's option list. Only `attribute_values` is sent."""
        path = f"/custom_attribute_definitions/{definition_id}"
        try:
            await self._request("PATCH", path, {"attribute_values": option_values})
            return True
        except Exception as exc:
            _log.warning(
                "chatwoot_custom_attribute_patch_failed", key=attribute_key, error=str(exc)
            )
            _mark_out_of_sync(str(exc))
            return False


async def plan_taxonomy_sync(
    store: TaxonomyStore,
    settings: Settings,
    syncer: ChatwootTaxonomySyncer | None = None,
) -> list[AttributePlan]:
    """Compare what the store implies with what Chatwoot holds. Writes nothing.

    Raises EmptyTaxonomyError when the store yields no case_category options
    and ChatwootAttributeSyncError when the definitions cannot be read.
    """
    syncer = syncer or ChatwootTaxonomySyncer(settings)
    desired = picker_values(await store.list_nodes(active_only=False))
    if not desired["case_category"]:
        raise EmptyTaxonomyError(
            "the taxonomy store returned no active divisions (empty store or a "
            "failed Firestore read); refusing to overwrite the Chatwoot pickers"
        )
    definitions = await syncer.fetch_definitions()
    plans: list[AttributePlan] = []
    for key in PICKER_ATTRIBUTES:
        defn = definitions.get(key)
        current = defn.get("attribute_values") if defn else None
        plans.append(
            AttributePlan(
                key=key,
                definition_id=int(defn["id"]) if defn and defn.get("id") is not None else None,
                current=list(current) if isinstance(current, list) else None,
                desired=desired[key],
            )
        )
    return plans


async def sync_taxonomy_to_chatwoot(store: TaxonomyStore, settings: Settings) -> bool:
    """Write the store's active taxonomy into the Chatwoot picker definitions.

    Returns True when every picker now matches the store (including when
    nothing needed writing). Never raises.
    """
    async with _SYNC_LOCK:
        syncer = ChatwootTaxonomySyncer(settings)
        try:
            plans = await plan_taxonomy_sync(store, settings, syncer)
        except EmptyTaxonomyError as exc:
            _log.error("taxonomy_chatwoot_sync_refused", error=str(exc))
            _mark_out_of_sync(str(exc))
            return False
        except ChatwootAttributeSyncError as exc:
            _mark_out_of_sync(str(exc))
            return False

        success = True
        for plan in plans:
            action = plan.action
            if action == "update" and plan.definition_id is not None:
                ok = await syncer.sync_custom_attribute(plan.definition_id, plan.key, plan.desired)
                if ok:
                    _log.info(
                        "taxonomy_chatwoot_attribute_synced",
                        key=plan.key,
                        options=len(plan.desired),
                        added=len(plan.added),
                        removed=len(plan.removed),
                    )
                success = success and ok
            elif action == "missing_definition":
                message = (
                    f"Chatwoot has no conversation attribute {plan.key!r}; run "
                    "chatwoot-config/provision_case_taxonomy.py to create it"
                )
                _log.error("taxonomy_chatwoot_definition_missing", key=plan.key)
                _mark_out_of_sync(message)
                success = False
            elif action == "skip_empty":
                _log.info("taxonomy_chatwoot_attribute_skipped_empty", key=plan.key)

        if success:
            reset_sync_state()
        return success


def _format_plan(plans: list[AttributePlan], show: int) -> str:
    lines: list[str] = []
    for p in plans:
        current = "absent" if p.current is None else str(len(p.current))
        lines.append(f"{p.key}: {p.action}  (chatwoot {current} -> store {len(p.desired)})")
        if p.action != "update":
            continue
        if p.reordered_only:
            lines.append("  same values, different order")
        for label, values in (("+", p.added), ("-", p.removed)):
            for value in values[:show]:
                lines.append(f"  {label} {value}")
            if len(values) > show:
                lines.append(f"  {label} ... and {len(values) - show} more")
    return "\n".join(lines)


async def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m chatbot.features.taxonomy.chatwoot_sync",
        description=(
            "Show what the taxonomy -> Chatwoot picker sync would write "
            "(default, read-only), or perform it once with --apply."
        ),
    )
    parser.add_argument("--apply", action="store_true", help="write the changes")
    parser.add_argument("--show", type=int, default=50, help="max values listed per +/- side")
    args = parser.parse_args(argv)

    settings = get_settings()
    store = build_taxonomy_store(settings)
    try:
        plans = await plan_taxonomy_sync(store, settings)
    except (EmptyTaxonomyError, ChatwootAttributeSyncError) as exc:
        print(f"cannot plan: {exc}")
        return 2
    print(_format_plan(plans, args.show))
    if not args.apply:
        print("dry run: nothing written (pass --apply to write)")
        return 0
    ok = await sync_taxonomy_to_chatwoot(store, settings)
    print("applied" if ok else f"FAILED: {get_sync_state()['last_error']}")
    return 0 if ok else 1


if __name__ == "__main__":  # pragma: no cover -- operator entry point
    raise SystemExit(asyncio.run(_main()))

"""Chatwoot API clients.

`ChatwootClient` talks to the account-scoped Application API
(`/api/v1/accounts/{account_id}/...`), authenticated with an agent API
access token sent as the `api_access_token` header.

`ChatwootPlatformClient` talks to the super-admin-scoped Platform API
(`/platform/api/v1/...`), authenticated with the platform token, and is
used only for one-time setup (registering the agent bot).
"""

import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class ChatwootClient:
    def __init__(
        self,
        base_url: str,
        api_access_token: str,
        account_id: int,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.account_id = account_id
        self._client = client or httpx.AsyncClient(
            base_url=base_url,
            headers={"api_access_token": api_access_token},
            timeout=30.0,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    @staticmethod
    def _override_headers(token_override: str | None) -> dict[str, str] | None:
        if token_override is None:
            return None
        return {"api_access_token": token_override}

    async def get_conversation(self, conversation_id: int) -> Any:
        response = await self._client.get(
            f"/api/v1/accounts/{self.account_id}/conversations/{conversation_id}"
        )
        response.raise_for_status()
        return response.json()

    async def get_messages(self, conversation_id: int, before: int | None = None) -> Any:
        """Latest page of messages (Chatwoot pages by 20), or the page before
        message id `before` when paging back."""
        response = await self._client.get(
            f"/api/v1/accounts/{self.account_id}/conversations/{conversation_id}/messages",
            params={"before": before} if before is not None else None,
        )
        response.raise_for_status()
        return response.json()

    async def create_message(
        self,
        conversation_id: int,
        content: str,
        private: bool = True,
        token_override: str | None = None,
        content_attributes: dict | None = None,
        message_type: str | None = None,
    ) -> Any:
        """Post a message. `message_type` is normally left unset (Chatwoot
        infers "outgoing" from the API token). The escalation reply linker
        passes "incoming" so a customer's mailed reply reads as the
        customer's own message rather than an agent note -- which also
        reopens the conversation, exactly as a real inbound message would.
        """
        body: dict[str, Any] = {"content": content, "private": private}
        if content_attributes:
            body["content_attributes"] = content_attributes
        if message_type:
            body["message_type"] = message_type
        response = await self._client.post(
            f"/api/v1/accounts/{self.account_id}/conversations/{conversation_id}/messages",
            json=body,
            headers=self._override_headers(token_override),
        )
        response.raise_for_status()
        return response.json()

    async def toggle_status(self, conversation_id: int, status: str) -> Any:
        response = await self._client.post(
            f"/api/v1/accounts/{self.account_id}/conversations/{conversation_id}/toggle_status",
            json={"status": status},
        )
        response.raise_for_status()
        return response.json()

    async def get_contact(self, contact_id: int) -> Any:
        response = await self._client.get(
            f"/api/v1/accounts/{self.account_id}/contacts/{contact_id}"
        )
        response.raise_for_status()
        return response.json()

    async def update_contact(self, contact_id: int, payload: dict[str, Any]) -> Any:
        """Patch a contact. Used only by the demo persona-slug path.

        Chatwoot REPLACES `custom_attributes` on update rather than merging, so
        callers must send the full object they want the contact to end up with.
        The caller here builds it from a complete persona fixture, so there is
        nothing to merge -- but the constraint is worth stating at the boundary,
        because sending a subset silently deletes every other attribute.
        """
        response = await self._client.put(
            f"/api/v1/accounts/{self.account_id}/contacts/{contact_id}",
            json=payload,
        )
        response.raise_for_status()
        return response.json()

    async def merge_contact_attributes(
        self, contact_id: int, attributes: dict[str, str]
    ) -> bool:
        """Add `attributes` to a contact, keeping everything already there.

        `update_contact` REPLACES `custom_attributes`, so a caller writing a
        subset silently deletes the rest -- for a Bahana nasabah that is their
        whole portfolio. This reads the current object and merges over it.

        Returns True if a write happened. An empty `attributes` short-circuits
        before the GET: a capture that recognised nothing must not cost two API
        calls, and must not touch the contact at all.

        Not atomic, and deliberately not: Chatwoot has no compare-and-swap on
        contacts. A concurrent write between the GET and the PUT loses. The
        exposure is one contact's attributes during a single chat turn, and the
        alternative is a lock held across a network call.
        """
        if not attributes:
            return False
        contact = await self.get_contact(contact_id)
        body = contact.get("payload") if isinstance(contact, dict) else None
        body = body if isinstance(body, dict) else contact
        current = body.get("custom_attributes") if isinstance(body, dict) else None
        merged = dict(current) if isinstance(current, dict) else {}
        merged.update(attributes)
        await self.update_contact(contact_id, {"custom_attributes": merged})
        return True

    async def search_contacts(self, query: str) -> list[dict[str, Any]]:
        """`GET /contacts/search?q=` -- Chatwoot matches name, email, phone
        and identifier with ILIKE. First page only; callers re-check the
        exact field they care about, since the search is fuzzy."""
        response = await self._client.get(
            f"/api/v1/accounts/{self.account_id}/contacts/search", params={"q": query}
        )
        response.raise_for_status()
        payload = response.json().get("payload")
        return [c for c in (payload or []) if isinstance(c, dict)]

    async def filter_contacts(self, filters: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """`POST /contacts/filter` with Chatwoot's filter-row payload. First
        page only."""
        response = await self._client.post(
            f"/api/v1/accounts/{self.account_id}/contacts/filter", json={"payload": filters}
        )
        response.raise_for_status()
        payload = response.json().get("payload")
        return [c for c in (payload or []) if isinstance(c, dict)]

    async def filter_conversations(
        self, filters: list[dict[str, Any]], page: int | None = None
    ) -> list[dict[str, Any]]:
        """`POST /conversations/filter`. A filter on a custom attribute the
        account has no definition for is a 422 -- callers fail open.
        Chatwoot pages the result by 25; `page` is 1-based, omitted = first."""
        response = await self._client.post(
            f"/api/v1/accounts/{self.account_id}/conversations/filter",
            json={"payload": filters},
            params={"page": page} if page is not None else None,
        )
        response.raise_for_status()
        payload = response.json().get("payload")
        return [c for c in (payload or []) if isinstance(c, dict)]

    async def list_contact_conversations(self, contact_id: int) -> list[dict[str, Any]]:
        """Every conversation of one contact, any inbox and any status."""
        response = await self._client.get(
            f"/api/v1/accounts/{self.account_id}/contacts/{contact_id}/conversations"
        )
        response.raise_for_status()
        payload = response.json().get("payload")
        return [c for c in (payload or []) if isinstance(c, dict)]

    async def list_inbox_members(self, inbox_id: int) -> list[dict[str, Any]]:
        """Agents who are members of one inbox (`GET /inbox_members/{id}`)."""
        response = await self._client.get(
            f"/api/v1/accounts/{self.account_id}/inbox_members/{inbox_id}"
        )
        response.raise_for_status()
        payload = response.json().get("payload")
        return [a for a in (payload or []) if isinstance(a, dict)]

    async def get_agent_bot(self, agent_bot_id: int) -> Any:
        """Account-scoped agent bot lookup — used only by
        `scripts.register_bot` to read back the bot's `secret`, which the
        Platform API's create/show response doesn't include (see
        `crm/chatwoot/app/views/api/v1/models/_agent_bot.json.jbuilder`:
        `secret` is only serialized here, gated on the caller being an
        account administrator)."""
        response = await self._client.get(
            f"/api/v1/accounts/{self.account_id}/agent_bots/{agent_bot_id}"
        )
        response.raise_for_status()
        return response.json()

    async def set_agent_bot(self, inbox_id: int, agent_bot_id: int) -> Any:
        """Assign an agent bot to an inbox (`scripts.register_bot`'s last
        step) — see `crm/chatwoot/config/routes.rb:259`
        (`post :set_agent_bot, on: :member` under `resources :inboxes`)."""
        response = await self._client.post(
            f"/api/v1/accounts/{self.account_id}/inboxes/{inbox_id}/set_agent_bot",
            json={"agent_bot": agent_bot_id},
        )
        response.raise_for_status()
        return response.json() if response.content else None

    async def list_conversations(
        self,
        status: str | None = None,
        assignee_type: str | None = None,
        page: int | None = None,
    ) -> Any:
        """List account conversations. `status` is one of
        open/pending/resolved/snoozed; `assignee_type` one of me/unassigned/all.
        Chatwoot pages the result (25 per page, newest activity first); `page`
        is 1-based and omitted means the first page.
        Returns the raw JSON — the payload list is at `data.payload`."""
        params: dict[str, str] = {}
        if status is not None:
            params["status"] = status
        if assignee_type is not None:
            params["assignee_type"] = assignee_type
        if page is not None:
            params["page"] = str(page)
        response = await self._client.get(
            f"/api/v1/accounts/{self.account_id}/conversations", params=params
        )
        response.raise_for_status()
        return response.json()

    async def get_inbox(self, inbox_id: int) -> Any:
        """Fetch one inbox, including native `working_hours`, `timezone`,
        `working_hours_enabled`, and `channel_type`."""
        response = await self._client.get(
            f"/api/v1/accounts/{self.account_id}/inboxes/{inbox_id}"
        )
        response.raise_for_status()
        return response.json()

    async def set_custom_attributes(
        self, conversation_id: int, attributes: dict
    ) -> Any:
        """Merge-set conversation custom attributes without clobbering
        existing ones (used to mirror lifecycle_state into the Chatwoot
        right-panel for agent visibility, to write case_category /
        case_subcategory / case_type / vehicle_model, and to stamp
        dealer_escalated_at).

        Chatwoot's custom-attributes endpoint REPLACES the whole object —
        `ConversationsController#custom_attributes` does
        `@conversation.custom_attributes = params.permit(custom_attributes:
        {})[:custom_attributes]`, an assignment, not a merge. So we GET the
        conversation and POST the union, exactly as `add_labels` below does
        for the same reason on the labels endpoint. Without this, any caller
        writing one key silently erases every other key on the conversation:
        `lifecycle._mirror_state` writing `lifecycle_state` would drop a real
        customer's `case_category`/`vehicle_model`, and
        `sync.maybe_stamp_dealer_escalation` writing `dealer_escalated_at`
        would drop everything else on the row.

        `attributes` wins on conflict — the caller is asking for these values
        now, and every caller in this codebase already checks the existing
        value first when it wants to preserve one (see
        `categorize.maybe_categorize` and `maybe_stamp_dealer_escalation`).

        If the GET fails, we do NOT fall back to `add_labels`' fail-open
        posture of posting just `attributes`. Unlike the labels endpoint,
        this one assigns the whole object of record, so posting a partial
        `attributes` dict on a failed read would silently wipe every other
        key — the exact clobber this merge was written to prevent, just
        narrowed to the read-failure window. Losing this one write is
        recoverable (a later call re-establishes it); clearing a real
        conversation's `demo_seed`/`case_category`/`vehicle_model` is not.
        So: log and return without writing. The caller (a background task)
        must still never see an exception out of this.
        """
        try:
            resp = await self._client.get(
                f"/api/v1/accounts/{self.account_id}/conversations/{conversation_id}"
            )
            resp.raise_for_status()
            data = resp.json()
            existing = data.get("custom_attributes") if isinstance(data, dict) else None
            current = existing if isinstance(existing, dict) else {}
        except Exception:
            logger.warning(
                "set_custom_attributes: GET failed for conversation %s, skipping write "
                "to avoid clobbering existing custom_attributes (endpoint replaces, "
                "not merges)",
                conversation_id,
            )
            return None
        merged = {**current, **attributes}
        response = await self._client.post(
            f"/api/v1/accounts/{self.account_id}/conversations/{conversation_id}/custom_attributes",
            json={"custom_attributes": merged},
        )
        response.raise_for_status()
        return response.json() if response.content else None

    async def get_labels(self, conversation_id: int) -> Any:
        """Current label titles on a conversation: `{"payload": [...]}`.
        Raises on failure like `get_conversation`/`get_messages` -- callers
        that need a fail-open read (e.g. `dept_suggestion`) wrap this in
        their own try/except, matching every other background-task helper
        in this codebase."""
        response = await self._client.get(
            f"/api/v1/accounts/{self.account_id}/conversations/{conversation_id}/labels"
        )
        response.raise_for_status()
        return response.json()

    async def add_labels(self, conversation_id: int, labels: list[str]) -> Any:
        """Add labels without clobbering existing ones. Chatwoot's labels
        endpoint REPLACES the whole set, so we GET the current labels and POST
        the union. If the GET fails we fall back to posting just `labels`
        (adding at least the new ones rather than nothing)."""
        current: list[str] = []
        try:
            resp = await self._client.get(
                f"/api/v1/accounts/{self.account_id}/conversations/{conversation_id}/labels"
            )
            resp.raise_for_status()
            data = resp.json()
            payload = data.get("payload") if isinstance(data, dict) else None
            if isinstance(payload, list):
                current = [str(x) for x in payload]
        except Exception:
            current = []
        union = list(dict.fromkeys([*current, *labels]))  # preserve order, dedup
        response = await self._client.post(
            f"/api/v1/accounts/{self.account_id}/conversations/{conversation_id}/labels",
            json={"labels": union},
        )
        response.raise_for_status()
        return response.json() if response.content else None


class ChatwootPlatformClient:
    def __init__(
        self,
        base_url: str,
        platform_token: str,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._client = client or httpx.AsyncClient(
            base_url=base_url,
            headers={"api_access_token": platform_token},
            timeout=30.0,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def create_agent_bot(self, name: str, outgoing_url: str) -> Any:
        response = await self._client.post(
            "/platform/api/v1/agent_bots",
            json={"name": name, "outgoing_url": outgoing_url},
        )
        response.raise_for_status()
        return response.json()

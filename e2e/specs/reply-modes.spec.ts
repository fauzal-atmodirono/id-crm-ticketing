// Extra tests (no tracker rows yet): Phase 2 "Reply modes" (fork patches 0120
// composer mode "Reply to dealer & team" and 0121 purple marked notes; backend
// features/chat/team_reply_router.py, flag TEAM_REPLY_ENABLED; Caddy routes
// /escalation/team-reply/* only). Runs only after the reply-modes deploy
// (docs/runbooks/proton-reply-modes-deploy.md, step 7).
//
//   npm run e2e -- specs/reply-modes.spec.ts                            # looks, picks, 422s, route check: sends nothing
//   npm run e2e -- specs/reply-modes.spec.ts --allow-escalation-send    # and send one team message
//
// Who signs in: your own Devoteam admin login in the main profile (it needs
// cases.manage). NEVER one of the four Proton staff accounts; the suite never
// types a password (see README).
//
// Prod safety, on top of the suite's rules (lib/data.ts):
// - The case is a [TEST] conversation on the API inbox (1) with its own [TEST]
//   contact (example.com address = "the customer"), deleted at the end. To use
//   a case you already made instead, set E2E_REPLY_MODES_CONV=<id>: it must
//   belong to a [TEST] contact (else Blocked) and is never deleted or resolved.
//   Never point it at a real customer.
// - Everything before the send test is read-only or rejected by the API before
//   any email (422 checks).
// - The send test emails exactly ONE address: a recipient the API offers that
//   matches E2E_ESCALATION_TEST_MAILBOX (default /devotech29/i); Blocked when
//   none. It runs only with --allow-escalation-send (E2E_ALLOW_ESCALATION_SEND=1);
//   without it the message is typed, Send is checked enabled, and the panel is
//   left unsent.
// - The suite Skips cleanly (Blocked) when GET recipients answers 404 with the
//   disabled detail (TEAM_REPLY_ENABLED off) or Rails' HTML 404 (Caddy route
//   not deployed yet).
import type { Locator, Page } from '@playwright/test';
import { Api } from '../lib/api';
import { AUDIT_LABEL, type TestData } from '../lib/data';
import { FLAGS, INBOX, RUN_ID, TEST_PREFIX } from '../lib/env';
import { expect, test, type Evidence } from '../lib/fixtures';
import { openConversation } from '../lib/ui';

const TEST_MAILBOX = new RegExp(process.env.E2E_ESCALATION_TEST_MAILBOX ?? 'devotech29', 'i');
const STAFF_ROLE = process.env.E2E_STAFF_ROLE ?? 'proton_team';
const GIVEN_CONV = Number(process.env.E2E_REPLY_MODES_CONV ?? '') || null;
const MESSAGE = `${TEST_PREFIX} please ignore: e2e test of Reply to dealer & team`;
const OUTSIDER = `e2e-not-allowed.${RUN_ID}@example.org`;

interface Recipient {
  name: string;
  email: string;
  kind?: string;
}

interface Case {
  convId: number;
  contactId: number | null;
  customerEmail: string;
  created: boolean;
}

/** Fail unless the signed-in user is provably NOT a Proton staff account. */
async function assertNotStaff(api: Api, ev: Evidence): Promise<void> {
  const me = await api.me();
  const r = await api.be(`/authz/roles/${encodeURIComponent(STAFF_ROLE)}/users`);
  if (!r.ok) {
    throw new Error(`cannot read the ${STAFF_ROLE} role's members (HTTP ${r.status}): sign in with your own Devoteam admin login`);
  }
  const ids = ((r.data?.chatwoot_user_ids ?? []) as unknown[]).map(Number);
  if (ids.includes(me.id)) throw new Error(`signed in as a member of ${STAFF_ROLE} (a Proton staff account): this test never sends as Proton staff`);
  ev.add(`signed-in user ${me.id} is not in the ${STAFF_ROLE} role`);
}

/** GET /escalation/team-reply/:id/recipients through the CRM, as the composer does. Blocked when the feature is off. */
async function recipientsOf(api: Api, ev: Evidence, convId: number): Promise<any> {
  const r = await api.be(`/escalation/team-reply/${convId}/recipients`);
  if (typeof r.data === 'string' && r.data.trimStart().startsWith('<')) {
    ev.blocked(`GET recipients -> HTTP ${r.status} HTML: Rails answered, the Caddy route /escalation/team-reply/* is not deployed (flag off or step 3 pending)`);
  }
  if (r.status === 404 && /disabled/i.test(String(r.data?.detail ?? ''))) ev.blocked('TEAM_REPLY_ENABLED is off on this tenant (GET recipients -> 404)');
  if (r.status === 403) ev.blocked('this login lacks cases.manage, so the composer mode stays hidden for it');
  if (r.status === 409) ev.blocked(`GET recipients -> 409 ${JSON.stringify(r.data?.detail)}: ESCALATION_REPLY_TO_TEMPLATE is not set on this tenant`);
  return Api.must(r, `GET /escalation/team-reply/${convId}/recipients`);
}

/** The case under test: the env-given one (checked to be a [TEST] case) or a fresh [TEST] case. */
async function openCase(api: Api, data: TestData, ev: Evidence): Promise<Case> {
  if (GIVEN_CONV) {
    const conv = Api.must(await api.cw(`conversations/${GIVEN_CONV}`), `read conversation ${GIVEN_CONV}`);
    const sender = conv.meta?.sender ?? {};
    if (!String(sender.name ?? '').startsWith(TEST_PREFIX)) {
      ev.blocked(`E2E_REPLY_MODES_CONV=${GIVEN_CONV} is not a [TEST] case (contact "${sender.name}"): refusing to use it`);
    }
    ev.add(`using the given [TEST] case ${GIVEN_CONV}`);
    return { convId: GIVEN_CONV, contactId: null, customerEmail: String(sender.email ?? '').toLowerCase(), created: false };
  }
  const contact = await data.newContact('reply modes');
  let sourceId = contact.sourceId;
  if (!sourceId) {
    sourceId = Api.must(
      await api.cw(`contacts/${contact.id}/contact_inboxes`, { method: 'POST', body: { inbox_id: INBOX.api } }),
      'create contact inbox',
    ).source_id;
  }
  const conv = Api.must(
    await api.cw('conversations', { method: 'POST', body: { source_id: sourceId, inbox_id: INBOX.api, contact_id: contact.id, status: 'open' } }),
    'create [TEST] conversation',
  );
  const convId = Number(conv.id);
  data.createdConversations.add(convId);
  await data.incoming(convId, `${TEST_PREFIX} my part has not arrived yet`);
  Api.must(await api.cw(`conversations/${convId}/labels`, { method: 'POST', body: { labels: [AUDIT_LABEL] } }), 'label [TEST] conversation');
  ev.add(`[TEST] case ${convId} on the API inbox, customer address ${contact.email}`);
  return { convId, contactId: contact.id, customerEmail: contact.email.toLowerCase(), created: true };
}

/** Resolve the created case and delete its [TEST] contact (deletes the case). A given case is left alone. */
async function cleanup(api: Api, ev: Evidence, c: Case | null): Promise<void> {
  if (!c || !c.created || c.contactId === null) return;
  const problems: string[] = [];
  const step = async (what: string, fn: () => Promise<{ ok: boolean; status: number }>) => {
    try {
      const r = await fn();
      if (!r.ok && r.status !== 404) problems.push(`${what} -> HTTP ${r.status}`);
    } catch (e) {
      problems.push(`${what}: ${(e as Error).message.slice(0, 100)}`);
    }
  };
  await step('resolve', () => api.cw(`conversations/${c.convId}/toggle_status`, { method: 'POST', body: { status: 'resolved' } }));
  await step('delete contact', () => api.cw(`contacts/${c.contactId}`, { method: 'DELETE' }));
  if (problems.length) {
    console.log(
      `\n${'!'.repeat(78)}\n!! LEFTOVER (e2e run ${RUN_ID}): reply-modes case ${c.convId} / contact ${c.contactId}: ${problems.join('; ')}\n!! resolve it and delete the [TEST] contact by hand\n${'!'.repeat(78)}\n`,
    );
    throw new Error(`reply-modes case ${c.convId} not cleaned up: ${problems.join('; ')}`);
  }
  ev.add('cleanup: case resolved, [TEST] contact deleted');
}

async function messages(api: Api, convId: number): Promise<any[]> {
  return Api.must(await api.cw(`conversations/${convId}/messages`), 'list messages').payload ?? [];
}

const modeToggle = (page: Page): Locator => page.getByRole('group', { name: 'Reply mode' });
const teamButton = (page: Page): Locator => modeToggle(page).getByRole('button', { name: 'Reply to dealer & team', exact: true });

/** Whether a message is a marked team note (first_line or content_attributes mode). */
const isTeamNote = (m: any): boolean =>
  m.private === true &&
  (String(m.content ?? '').startsWith('[To dealer & team]') ||
    (m.content_attributes?.proton_kind ?? m.content_attributes?.protonKind) === 'team_message');

test.describe('Reply modes', () => {
  test('RM-X01 Reply modes: the composer offers "Reply to dealer & team" only when the backend answers', async ({ page, api, data, ev }) => {
    test.setTimeout(5 * 60_000);
    let c: Case | null = null;
    try {
      c = await openCase(api, data, ev);
      const state = await recipientsOf(api, ev, c.convId);
      expect(state.case_no, 'case number echoed').toBe(String(c.convId));
      expect(Array.isArray(state.allowed), 'allowed list').toBe(true);
      ev.add(`GET recipients answered by the backend: ${state.allowed.length} allowed, subject "${String(state.subject).slice(0, 80)}"`);

      await openConversation(page, c.convId);
      const toggle = modeToggle(page);
      await expect(toggle, 'Reply mode toggle shown').toBeVisible({ timeout: 30_000 });
      for (const label of ['Reply', 'Reply to dealer & team', 'Private note']) {
        await expect(toggle.getByRole('button', { name: label, exact: true }), `segment "${label}"`).toBeVisible();
      }
      await teamButton(page).click();
      await expect(teamButton(page), 'team mode pressed').toHaveAttribute('aria-pressed', 'true');
      await expect(page.getByRole('button', { name: 'Send to dealer & team' }), 'team panel shown').toBeVisible();
      await expect(page.getByText('Nothing here is sent to the customer.'), 'customer-safety line').toBeVisible();
      await ev.shot(page);
      await toggle.getByRole('button', { name: 'Reply', exact: true }).click();
      await expect(page.getByRole('button', { name: 'Send to dealer & team' }), 'team panel gone in Reply mode').toBeHidden();
      ev.add('toggle shows Reply / Reply to dealer & team / Private note; team mode opens its panel and Reply closes it');
    } finally {
      await cleanup(api, ev, c);
    }
  });

  test('RM-X02 Reply modes: the picker offers only allowed addresses, never the customer', async ({ page, api, data, ev }) => {
    test.setTimeout(5 * 60_000);
    let c: Case | null = null;
    try {
      c = await openCase(api, data, ev);
      const state = await recipientsOf(api, ev, c.convId);
      const allowed = (state.allowed as Recipient[]).map(r => r.email.toLowerCase());
      if (c.customerEmail) {
        expect(allowed, 'API: the customer address is not offered').not.toContain(c.customerEmail);
      }
      for (const r of [...(state.suggested_to ?? []), ...(state.suggested_cc ?? [])] as Recipient[]) {
        expect(allowed, `suggested ${r.email} is also allowed`).toContain(r.email.toLowerCase());
      }
      if (allowed.length === 0) ev.blocked('the API offers no recipient at all (no Escalation Routing contacts or staff): nothing to pick');

      await openConversation(page, c.convId);
      await teamButton(page).click();
      await page.getByRole('button', { name: '+ Add', exact: true }).first().click();
      const search = page.getByPlaceholder('Search dealers, PICs and colleagues');
      await expect(search, 'picker open').toBeVisible();
      const list = search.locator('xpath=following-sibling::div[1]');
      await expect(list.locator('button, p').first()).toBeVisible();
      const shown = (await list.locator('button span:nth-child(2)').allInnerTexts()).map(t => t.trim().toLowerCase()).filter(Boolean);
      for (const email of shown) expect(allowed, `picker offers ${email} only if the API allowed it`).toContain(email);
      if (c.customerEmail) expect(shown, 'picker never offers the customer address').not.toContain(c.customerEmail);
      // Scope to the picker list: patch 0113 keeps the Contact panel open by default, which shows the customer email.
      await expect(list.getByText(c.customerEmail || OUTSIDER, { exact: false }), 'customer address nowhere in the picker').toHaveCount(0);
      // Searching for the customer's address finds nothing.
      if (c.customerEmail) {
        await search.fill(c.customerEmail);
        await expect(page.getByText('No one else to add.'), 'searching the customer address finds no one').toBeVisible();
      }
      await ev.shot(page);
      ev.add(`picker lists ${shown.length} address(es), all in the API's allowed list (${allowed.length}); the customer's ${c.customerEmail || '(none)'} is absent`);
    } finally {
      await cleanup(api, ev, c);
    }
  });

  test('RM-X03 Reply modes: the API rejects a recipient that is not allowed with 422, and sends nothing', async ({ api, data, ev }) => {
    test.setTimeout(5 * 60_000);
    let c: Case | null = null;
    try {
      c = await openCase(api, data, ev);
      await recipientsOf(api, ev, c.convId);
      const before = (await messages(api, c.convId)).length;
      const url = `/escalation/team-reply/${c.convId}`;
      const attempts: Array<[string, { to: string[]; cc: string[]; message: string; include_history: boolean }]> = [
        ['a stranger in To', { to: [OUTSIDER], cc: [], message: MESSAGE, include_history: false }],
        ['a stranger in Cc', { to: [], cc: [OUTSIDER], message: MESSAGE, include_history: false }],
      ];
      if (c.customerEmail) attempts.push(['the customer in To', { to: [c.customerEmail], cc: [], message: MESSAGE, include_history: false }]);
      for (const [what, body] of attempts) {
        const r = await api.be(url, { method: 'POST', body });
        // An empty To is rejected by the schema (422) as well; both are 422.
        expect(r.status, `${what} -> 422 (got ${r.status} ${JSON.stringify(r.data).slice(0, 120)})`).toBe(422);
        if (body.to.length) expect(JSON.stringify(r.data), `${what}: names the refused address`).toMatch(/Not an Escalation Routing contact or CRM staff/);
      }
      const empty = await api.be(url, { method: 'POST', body: { to: [OUTSIDER], cc: [], message: '   ', include_history: false } });
      expect(empty.status, 'a blank message -> 422').toBe(422);
      const after = await messages(api, c.convId);
      expect(after.length, 'no note and no message was added by the rejected posts').toBe(before);
      expect(after.filter(isTeamNote), 'no team note recorded').toHaveLength(0);
      ev.add(`${attempts.length + 1} rejected posts all HTTP 422 (stranger, stranger in Cc, customer, blank message); the conversation gained no message`);
    } finally {
      await cleanup(api, ev, c);
    }
  });

  test('RM-X04 Reply modes: the forward route is not reachable on the public host', async ({ api, ev }) => {
    await api.ready();
    // From the CRM origin, with no credentials: the service-to-service route
    // must fall through to Rails' own 404 (HTML), never reach the backend.
    for (const method of ['POST', 'GET'] as const) {
      const r = await api.page.evaluate(
        async (m: string) => {
          const res = await fetch('/escalation/forward-reply/1', {
            method: m,
            headers: m === 'POST' ? { 'Content-Type': 'application/json' } : undefined,
            body: m === 'POST' ? JSON.stringify({ message_id: 1, sender: 'a@example.org', text: 'x' }) : undefined,
          });
          return { status: res.status, type: res.headers.get('content-type') ?? '' };
        },
        method,
      );
      expect(r.status, `${method} /escalation/forward-reply/1 on the CRM host -> 404`).toBe(404);
    }
    // Also through the backend URL the SPA is configured with.
    const viaBe = await api.be('/escalation/forward-reply/1', {
      method: 'POST',
      body: { message_id: 1, sender: 'a@example.org', text: 'x' },
    });
    if (viaBe.status === 404 && typeof viaBe.data === 'object' && viaBe.data && /disabled/i.test(String(viaBe.data.detail ?? ''))) {
      ev.add('through the backend URL the route answers the flag-off 404 (TEAM_REPLY_FORWARD_ENABLED off), as expected for a service route');
    } else {
      expect([404, 401, 403], 'the public backend URL never lets a CRM login forward').toContain(viaBe.status);
    }
    ev.add('POST and GET /escalation/forward-reply/1 on the CRM host both answer 404');
  });

  test('RM-X05 Reply modes: sending to dealer & team posts a purple team_message note and nothing to the customer', async ({ page, api, data, ev }) => {
    test.setTimeout(8 * 60_000);
    await assertNotStaff(api, ev);
    let c: Case | null = null;
    try {
      c = await openCase(api, data, ev);
      const state = await recipientsOf(api, ev, c.convId);
      const target = (state.allowed as Recipient[]).find(r => TEST_MAILBOX.test(r.email));
      if (!target) return ev.blocked(`no allowed recipient matches the test mailbox ${TEST_MAILBOX}: add dealer_testing or a test colleague, or set E2E_ESCALATION_TEST_MAILBOX`);
      ev.add(`the one recipient is ${target.email} (matches the test mailbox)`);
      const publicBefore = (await messages(api, c.convId)).filter(m => m.message_type === 1 && !m.private).length;

      await openConversation(page, c.convId);
      await teamButton(page).click();
      // Exactly one recipient: remove every suggestion, then add the test one.
      for (const r of [...(state.suggested_to ?? []), ...(state.suggested_cc ?? [])] as Recipient[]) {
        const remove = page.getByRole('button', { name: `Remove ${r.name}`, exact: true });
        if (await remove.count()) await remove.first().click();
      }
      await page.getByRole('button', { name: '+ Add', exact: true }).first().click();
      await page.getByPlaceholder('Search dealers, PICs and colleagues').fill(target.email);
      await page.getByRole('button', { name: new RegExp(target.email.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')) }).first().click();
      await page.getByPlaceholder(/Write to the dealer and your colleagues/).fill(MESSAGE);
      const send = page.getByRole('button', { name: 'Send to dealer & team' });
      await expect(send, 'Send enabled with one recipient and a message').toBeEnabled();
      await ev.shot(page);

      if (!FLAGS.allowEscalationSend) {
        ev.add('recipient picked and message typed, Send enabled; left unsent');
        ev.handOff('sending emails the test recipient; rerun with --allow-escalation-send, then check the test mailbox');
      }

      await data.assertSendable(c.convId);
      await send.click();
      await expect(page.getByText(/^Sent to dealer & team\. Added to case #\d+ as a note\.$/).first(), 'success alert').toBeVisible({ timeout: 60_000 });

      await expect
        .poll(async () => (await messages(api, c!.convId)).filter(isTeamNote).length, { timeout: 30_000 })
        .toBe(1);
      const all = await messages(api, c.convId);
      const note = all.find(isTeamNote);
      expect(String(note.content), 'note carries the message').toContain(MESSAGE);
      expect(String(note.content).toLowerCase(), 'note lists the recipient').toContain(target.email.toLowerCase());
      expect(note.private, 'the team message is a private note').toBe(true);
      const publicAfter = all.filter(m => m.message_type === 1 && !m.private).length;
      expect(publicAfter, 'no customer-visible outgoing message was created').toBe(publicBefore);

      await openConversation(page, c.convId);
      const bubble = page.locator('[data-bubble-name="proton-marked-note"]').filter({ hasText: MESSAGE });
      await expect(bubble, 'purple marked note in the thread').toBeVisible({ timeout: 30_000 });
      await expect(bubble, 'violet bubble').toHaveClass(/violet/);
      await expect(bubble.getByText(`To dealer & team · ${target.email.toLowerCase()}`), 'label with recipients').toBeVisible();
      await ev.shot(page);
      ev.add(`team_message note "${String(note.content).slice(0, 120)}" shown as a violet bubble; customer-visible outgoing messages unchanged (${publicAfter})`);
      ev.add('the email itself is checked by hand in the test mailbox (subject [CASE-n], history, CRM link); reply-all and reply-sender forwarding are runbook rehearsal');
    } finally {
      await cleanup(api, ev, c);
    }
  });
});

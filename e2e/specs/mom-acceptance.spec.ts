// Extra tests (no tracker rows): the PRONET MOM points as a Proton agent sees
// them. One test per point, titled "MOM-<nn> ..." so --grep MOM- runs them all.
// Source of the point numbers: docs/superpowers/plans/2026-12-11-mom-complete-replan.md,
// "Status of every MOM point".
//
//   npm run e2e -- specs/mom-acceptance.spec.ts
//   npm run e2e -- specs/mom-acceptance.spec.ts --agent-profile <dir>   # as a TRUE agent
//
// Who signs in: the person running the suite signs in by hand, as everywhere
// else in this suite (nothing here types a password). The tests run in the
// main window. MOM-01 needs a true agent: with --agent-profile it runs in that
// window; without it, and when the main login is not an agent (role
// "agent"), it hands off, because an administrator sees every case by design.
//
// Prod safety, on top of the suite's rules (lib/data.ts):
// - Read-only, or limited to records this run creates ([TEST] contacts and
//   cases on the API inbox, [TEST] FAQs; all swept or removed in a finally)
//   and to the [DEMO] master/child pair (MOM-33, unlinked again in a finally).
// - Nothing here presses Send, Escalate-confirm or Send to dealer & team, and
//   nothing emails or WhatsApps a person. The Escalate dialog is opened,
//   picked and closed with Cancel; the audit log is read to prove nothing went.
// - Departments cs, engineer and pre_sales route to real staff and are never
//   picked, not even to be cancelled.
// - A missing precondition (a flag off, no [DEMO] pair, no case near midnight)
//   is reported as Needs manual with the reason, never as Pass.
//
// In-CRM alerts: MOM-10 and MOM-11 create [TEST] cases (assigned to the signed-in
// user where the API allows) and can raise in-CRM alerts or mentions for agents
// whose alert rules cover inbox 1. Nothing is emailed or WhatsApped.
//
// Preconditions on proton: see the report that came with this file, and
// docs/superpowers/plans/2026-12-11-mom-complete-replan.md.
import type { Locator, Page } from '@playwright/test';
import { agentIdentity, agentProfileConfigured, withAgent, type AgentIdentity } from '../lib/agent';
import { Api } from '../lib/api';
import { AUDIT_LABEL, type TestData } from '../lib/data';
import { ACCOUNT_ID, INBOX, RUN_ID, TEST_PREFIX, appUrl } from '../lib/env';
import { expect, test, type Evidence } from '../lib/fixtures';
import { auditSince } from '../lib/roundtrip';
import { openApp, openConversation, settle } from '../lib/ui';

const KEEPALIVE = 'proton_last_activity_ms';
/** Departments that route to real staff: never picked, never even clicked. */
const REAL_STAFF_DEPARTMENTS = new Set(['cs', 'engineer', 'pre_sales']);
const KL = 'Asia/Kuala_Lumpur';

const reEscape = (s: string): string => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
const digits = (n: number): string => String(Math.floor(Math.random() * 10 ** n)).padStart(n, '0');

// ---- Shared helpers -----------------------------------------------------------

interface Actor {
  page: Page;
  api: Api;
  me: AgentIdentity;
}

/**
 * Run `fn` as the person under test: the second window of --agent-profile
 * when given (a true agent), else the main window.
 */
async function asActor<T>(page: Page, api: Api, fn: (a: Actor) => Promise<T>): Promise<T> {
  if (agentProfileConfigured()) return withAgent(agent => fn({ page: agent.page, api: agent.api, me: agent.me }));
  return fn({ page, api, me: await agentIdentity(api) });
}

interface Case {
  id: number;
  contactId: number;
  contactName: string;
  phone: string;
  plate: string;
}

/** A [TEST] contact (own phone, optional plate) with `n` open cases on the API inbox. */
async function makeCases(api: Api, data: TestData, label: string, n: number, opts: { plate?: boolean; assignTo?: number; message?: string } = {}): Promise<Case[]> {
  const contact = await data.newContact(label);
  const plate = opts.plate ? `E2E${digits(4)}` : '';
  if (plate) {
    Api.must(await api.cw(`contacts/${contact.id}`, { method: 'PUT', body: { custom_attributes: { vehicle_no: plate } } }), 'set [TEST] plate');
  }
  let sourceId = contact.sourceId;
  if (!sourceId) {
    sourceId = Api.must(
      await api.cw(`contacts/${contact.id}/contact_inboxes`, { method: 'POST', body: { inbox_id: INBOX.api } }),
      'create contact inbox',
    ).source_id;
  }
  const out: Case[] = [];
  for (let i = 0; i < n; i++) {
    const conv = Api.must(
      await api.cw('conversations', { method: 'POST', body: { source_id: sourceId, inbox_id: INBOX.api, contact_id: contact.id, status: 'open', ...(opts.assignTo !== undefined ? { assignee_id: opts.assignTo } : {}) } }),
      'create [TEST] conversation',
    );
    // assignee_id is in the create body; noteAutoAssignment has already ruled out auto-assignment overriding it.
    data.createdConversations.add(Number(conv.id));
    await data.incoming(Number(conv.id), opts.message ?? `${TEST_PREFIX} ${label} message ${i + 1}: my part has not arrived yet`);
    Api.must(await api.cw(`conversations/${conv.id}/labels`, { method: 'POST', body: { labels: [AUDIT_LABEL] } }), 'label [TEST] conversation');
    out.push({ id: Number(conv.id), contactId: contact.id, contactName: contact.name, phone: contact.phone, plate });
  }
  return out;
}

/** Resolve the cases and delete the [TEST] contact (which deletes them). Never throws: prints a banner. */
async function dispose(api: Api, cases: Case[]): Promise<void> {
  const problems: string[] = [];
  for (const c of cases) {
    const r = await api.cw(`conversations/${c.id}/toggle_status`, { method: 'POST', body: { status: 'resolved' } }).catch(() => null);
    if (r && !r.ok && r.status !== 404) problems.push(`resolve ${c.id} -> HTTP ${r.status}`);
  }
  for (const contactId of new Set(cases.map(c => c.contactId))) {
    const r = await api.cw(`contacts/${contactId}`, { method: 'DELETE' }).catch(() => null);
    if (r && !r.ok && r.status !== 404) problems.push(`delete contact ${contactId} -> HTTP ${r.status}`);
  }
  if (problems.length) {
    console.log(
      `\n${'!'.repeat(78)}\n!! LEFTOVER (e2e run ${RUN_ID}): MOM acceptance [TEST] cases ${cases.map(c => c.id).join(', ')}: ${problems.join('; ')}\n!! resolve them and delete the [TEST] contact by hand\n${'!'.repeat(78)}\n`,
    );
  }
}

/**
 * Before creating an assigned [TEST] case: Chatwoot still runs inbox auto-assignment at create when the
 * inbox has it on and the given assignee is NOT a member of the inbox, which could hand the case to a real
 * agent. So hand off unless auto-assignment is off or the signed-in user is a member of inbox 1.
 */
async function noteAutoAssignment(api: Api, ev: Evidence): Promise<void> {
  const r = await api.cw(`inboxes/${INBOX.api}`);
  if (!r.ok) ev.handOff(`cannot read inbox ${INBOX.api} (HTTP ${r.status}), so auto-assignment of the [TEST] case cannot be ruled out`);
  if (r.data?.enable_auto_assignment !== true) {
    ev.add(`inbox ${INBOX.api} auto-assignment is off`);
    return;
  }
  const me = await api.me();
  const m = await api.cw(`inbox_members/${INBOX.api}`);
  if (!m.ok) {
    ev.handOff(`inbox ${INBOX.api} has auto-assignment on and its members cannot be read (HTTP ${m.status}): make ${me.name} (user ${me.id}) a member of inbox ${INBOX.api}, or turn its auto-assignment off`);
  }
  const members = ((m.data?.payload ?? []) as any[]).map(x => Number(x.id));
  if (!members.includes(me.id)) {
    ev.handOff(`inbox ${INBOX.api} has auto-assignment on and ${me.name} (user ${me.id}) is not a member, so Chatwoot could assign the [TEST] case to a real agent: make ${me.name} a member of inbox ${INBOX.api}, or turn its auto-assignment off`);
  }
  ev.add(`inbox ${INBOX.api} auto-assignment is on, but the signed-in user is a member, so the case created assigned to them stays theirs`);
}

async function assigneeOf(api: Api, convId: number): Promise<number | null> {
  const c = Api.must(await api.cw(`conversations/${convId}`), `read case ${convId}`);
  return c.meta?.assignee?.id ?? null;
}

/** Case rows of the Cases table (each has a #id link). */
const caseRows = (page: Page): Locator => page.locator('table tbody tr').filter({ has: page.locator('td a') });

/** The case numbers listed now (first cell of every case row). */
async function listedIds(page: Page): Promise<number[]> {
  const cells = await caseRows(page).locator('td:first-child').allInnerTexts();
  return cells.map(t => Number((t.match(/#(\d+)/) ?? [])[1])).filter(n => Number.isFinite(n) && n > 0);
}

const caseLink = (page: Page, id: number): Locator =>
  page.locator('table tbody tr a').filter({ hasText: new RegExp(`^\\s*#${id}\\b`) }).first();

/** Wait for the Cases page to finish a server round trip ("Updating…" gone). */
async function casesIdle(page: Page): Promise<void> {
  await expect(page.getByText(/^\s*(Updating…|Sorting…)\s*$/)).toHaveCount(0, { timeout: 45_000 });
  await settle(page);
}

async function chooseShow(page: Page, value: 'me' | 'unassigned' | 'all'): Promise<void> {
  await page.locator('#proton-cases-show').selectOption(value);
  await casesIdle(page);
}

/** Open the Cases page showing one whose-cases view with every status. */
async function openCases(page: Page, show: 'me' | 'unassigned' | 'all', allStatuses = true): Promise<void> {
  await openApp(page, 'proton/cases');
  await expect(page.locator('#proton-cases-show'), 'Show control').toBeVisible({ timeout: 45_000 });
  if (show !== 'me') await chooseShow(page, show);
  if (allStatuses) await page.locator('[data-test="status-filter"]').selectOption('all');
  await casesIdle(page);
}

/** GET /escalation/dialog/:id; hands off when the dialog is switched off or not allowed. */
async function dialogState(api: Api, ev: Evidence, convId: number): Promise<any> {
  const r = await api.be(`/escalation/dialog/${convId}`);
  if (typeof r.data === 'string' && r.data.trimStart().startsWith('<')) {
    ev.handOff(`GET /escalation/dialog/${convId} answered by Rails (HTTP ${r.status}): the CRM vhost does not route /escalation/dialog/* to the backend`);
  }
  if (r.status === 404) ev.handOff('the Escalate dialog is off on this tenant (ESCALATE_DIALOG_ENABLED=false)');
  if (r.status === 403) ev.handOff('this login lacks cases.manage, so the Escalate button stays hidden for it');
  return Api.must(r, `GET /escalation/dialog/${convId}`);
}

interface Target {
  key: string;
  name: string;
}

const deptChip = (dialog: Locator, d: Target): Locator =>
  dialog.getByRole('button', { name: new RegExp(`^${reEscape(d.name)}( AI suggests)?( notified)?$`) });
const dealerRow = (dialog: Locator, d: Target): Locator =>
  dialog.getByRole('button', { name: new RegExp(`^${reEscape(d.name)}( Customer's dealer| Notified .*)?$`) });

async function setPressed(chip: Locator, on: boolean, what: string): Promise<void> {
  if ((await chip.getAttribute('aria-pressed')) !== String(on)) await chip.click();
  await expect(chip, what).toHaveAttribute('aria-pressed', String(on));
}

async function openEscalate(page: Page, convId: number, adding = false): Promise<Locator> {
  const button = page.getByRole('button', { name: adding ? 'Escalated' : 'Escalate', exact: true });
  await expect(button, `header button "${adding ? 'Escalated' : 'Escalate'}"`).toBeVisible({ timeout: 30_000 });
  await button.click();
  const title = adding ? `Add people to case #${convId}` : `Escalate case #${convId}`;
  const dialog = page.getByRole('dialog').filter({ hasText: title });
  await expect(dialog, `dialog "${title}" open`).toBeVisible();
  return dialog;
}

/**
 * Open the Escalate dialog on a fresh [TEST] case, pick one safe department and
 * one dealer, check Escalate is enabled, and close with Cancel. Proves nobody
 * was recorded and no escalation_notify audit row exists. Returns what it saw.
 */
async function dialogRound(
  a: Actor,
  data: TestData,
  ev: Evidence,
  label: string,
): Promise<{ caseId: number; state: any; dialog: Locator; dept: Target; dealer: Target; cleanup: () => Promise<void> }> {
  const [c] = await makeCases(a.api, data, label, 1);
  const cleanup = (): Promise<void> => dispose(a.api, [c]);
  try {
    const start = Date.now();
    const state = await dialogState(a.api, ev, c.id);
    expect(state.first_escalation, 'a new case is a first escalation').toBe(true);
    expect(state.notified, 'nobody notified yet').toEqual([]);
    const depts = ((state.departments ?? []) as Target[]).filter(d => !REAL_STAFF_DEPARTMENTS.has(d.key));
    const dept = depts[0];
    if (!dept) ev.handOff('the dialog offers no department other than cs, engineer and pre_sales, which route to real staff and are never picked');
    const dealers = (state.dealers ?? []) as Target[];
    const dealer = dealers.find(d => d.key === 'testing') ?? dealers[0];
    if (!dealer) ev.handOff('the dialog offers no dealer (no dealer with an email in Escalation Routing)');

    await openConversation(a.page, c.id);
    const dialog = await openEscalate(a.page, c.id);
    // A first escalation starts with the AI-suggested department and the customer's dealer picked. If the AI
    // suggested a real-staff department, this only un-picks it (aria-pressed-bounded: click only when pressed,
    // then assert it is off). It is a UI toggle on an open dialog and never a send.
    for (const d of (state.departments ?? []) as Target[]) {
      if (REAL_STAFF_DEPARTMENTS.has(d.key)) await setPressed(deptChip(dialog, d), false, `real-staff department ${d.key} not picked`);
    }
    await setPressed(deptChip(dialog, dept), true, `department ${dept.key} picked`);
    await dialog.getByLabel('Dealer', { exact: true }).fill(dealer.name);
    await setPressed(dealerRow(dialog, dealer), true, `dealer ${dealer.key} picked`);
    await expect(dialog.getByLabel('Message to the dealer and PIC'), 'message box').toBeVisible();
    await expect(dialog.getByRole('button', { name: 'Escalate', exact: true }), 'Escalate enabled with new targets (not pressed)').toBeEnabled();
    ev.add(`[TEST] case ${c.id}: dialog "Escalate case #${c.id}" opened, ${dept.key} and dealer ${dealer.key} picked (never sent)`);
    return {
      caseId: c.id,
      state,
      dialog,
      dept,
      dealer,
      cleanup: async () => {
        // Cancel, then prove nothing went out; dispose always runs.
        try {
          await dialog.getByRole('button', { name: 'Cancel', exact: true }).click();
          await expect(dialog, 'closed with Cancel').toBeHidden();
          const after = await dialogState(a.api, ev, c.id);
          expect(after.notified, 'Cancel recorded nobody').toEqual([]);
          expect(await auditSince(a.api, 'escalation_notify', `case:${c.id}`, start), 'Cancel sent nothing').toHaveLength(0);
          ev.add('closed with Cancel: nobody recorded, no escalation_notify audit row');
        } finally {
          await cleanup();
        }
      },
    };
  } catch (e) {
    await cleanup();
    throw e;
  }
}

/** The [DEMO] persona contacts' open cases (read-only search). */
async function demoCases(api: Api): Promise<{ id: number; contact: string }[]> {
  const found = Api.must(await api.cw('contacts/search?q=%5BDEMO%5D'), 'search [DEMO] contacts').payload as any[];
  const out: { id: number; contact: string }[] = [];
  for (const c of found.filter(x => /^\[DEMO\]/.test(String(x.name ?? '')))) {
    const convs = (Api.must(await api.cw(`contacts/${c.id}/conversations`), 'contact conversations').payload ?? []) as any[];
    for (const v of convs) if (v.status !== 'resolved') out.push({ id: Number(v.id), contact: String(c.name) });
  }
  return out;
}

// ---- The points ---------------------------------------------------------------

test.describe('MOM acceptance (as an agent)', () => {
  test.beforeEach(async ({ api }) => {
    await api.page
      .evaluate(k => {
        try {
          localStorage.setItem(k, String(Date.now()));
        } catch {
          /* storage blocked */
        }
      }, KEEPALIVE)
      .catch(() => {});
  });

  test('MOM-03 Sign-in lands on My cases (Cases is the main view)', async ({ page, ev }) => {
    // A signed-in visit to the CRM root takes the same route a fresh sign-in does (patch 0136).
    await page.goto(appUrl(''), { waitUntil: 'domcontentloaded' });
    await expect(page, 'lands on Cases, not Conversations').toHaveURL(new RegExp(`/app/accounts/${ACCOUNT_ID}/proton/cases`), { timeout: 45_000 });
    await expect(page.locator('aside').first(), 'sidebar').toBeVisible({ timeout: 45_000 });
    await settle(page);
    await expect(page.getByRole('heading', { name: 'My cases' }), 'heading says My cases').toBeVisible({ timeout: 30_000 });
    expect(await page.locator('#proton-cases-show').inputValue(), 'Show = My cases').toBe('me');
    ev.add(`CRM root -> ${new URL(page.url()).pathname}; heading "My cases", Show = My cases`);
    await ev.shot(page);
  });

  test('MOM-01 Cases lists only own and unassigned cases; an unassigned case outside My cases still opens', async ({ page, api, data, ev }) => {
    test.setTimeout(6 * 60_000);
    await asActor(page, api, async a => {
      if (a.me.role !== 'agent') {
        ev.handOff(`signed in as "${a.me.role}" (user ${a.me.id}), who sees every case by design; rerun with --agent-profile signed in as the test agent`);
      }
      const [c] = await makeCases(api, data, 'own and unassigned', 1);
      try {
        if ((await assigneeOf(api, c.id)) !== null) {
          Api.must(await api.cw(`conversations/${c.id}/assignments`, { method: 'POST', body: { assignee_id: null } }), 'unassign [TEST] case');
        }
        const owner = await assigneeOf(api, c.id);
        if (owner !== null) ev.handOff(`the [TEST] case was auto-assigned to user ${owner}, so it is not an unassigned case`);

        await openCases(a.page, 'me');
        await expect(a.page.getByRole('heading', { name: 'My cases' })).toBeVisible();
        for (const id of (await listedIds(a.page)).slice(0, 40)) {
          expect(await assigneeOf(a.api, id), `My cases #${id} is assigned to me`).toBe(a.me.id);
        }
        await expect(caseLink(a.page, c.id), 'the unassigned case is NOT in My cases').toHaveCount(0);
        ev.add('My cases: every listed case is assigned to the agent; the unassigned [TEST] case is not there');

        await chooseShow(a.page, 'all');
        const all = (await listedIds(a.page)).slice(0, 40);
        expect(all.length, 'All cases lists something').toBeGreaterThan(0);
        for (const id of all) {
          const who = await assigneeOf(a.api, id);
          expect(who === null || who === a.me.id, `All cases #${id}: assignee ${who} is me or nobody`).toBe(true);
        }
        ev.add(`All cases: ${all.length} listed, each assigned to the agent or to nobody`);

        await chooseShow(a.page, 'unassigned');
        await expect(caseLink(a.page, c.id), 'the unassigned [TEST] case is listed under Unassigned').toBeVisible({ timeout: 30_000 });
        await caseLink(a.page, c.id).click();
        await expect(a.page, 'opens the conversation').toHaveURL(new RegExp(`conversations/${c.id}`));
        await expect(a.page.locator('.ProseMirror, [contenteditable="true"]').first(), 'reply box (not blocked)').toBeVisible({ timeout: 45_000 });
        ev.add(`unassigned [TEST] case ${c.id} (outside My cases) opened from the list as the agent`);
        await ev.shot(a.page);
      } finally {
        await dispose(api, [c]);
      }
    });
  });

  test('MOM-04 One search box finds a case by plate, phone and name', async ({ page, api, data, ev }) => {
    const [c] = await makeCases(api, data, 'search', 1, { plate: true });
    try {
      await openCases(page, 'all');
      await expect(caseLink(page, c.id), 'the [TEST] case is listed before searching').toBeVisible({ timeout: 45_000 });
      const box = page.locator('#proton-cases-search');
      await expect(box).toBeVisible();
      const probes: [string, string][] = [
        ['plate', c.plate],
        ['plate in lower case', c.plate.toLowerCase()],
        ['phone', c.phone],
        ['phone without the +', c.phone.replace(/^\+/, '')],
        ['name', c.contactName],
      ];
      for (const [what, q] of probes) {
        // Reset to an empty result first, so a visible link cannot be the previous probe's.
        await box.fill(`zz${digits(8)}nomatch`);
        await expect(caseRows(page), `empty before searching by ${what}`).toHaveCount(0, { timeout: 15_000 });
        await box.fill(q);
        await settle(page);
        await expect(caseLink(page, c.id), `search by ${what} finds the case`).toBeVisible({ timeout: 15_000 });
        ev.add(`search by ${what}: the case is found`);
      }
      await box.fill(`zz${digits(8)}nomatch`);
      await settle(page);
      await expect(caseRows(page), 'a search with no match lists nothing').toHaveCount(0);
      await box.fill(c.plate);
      await settle(page);
      await ev.shot(page);
    } finally {
      await dispose(api, [c]);
    }
  });

  test('MOM-05 Date range search lists the right day, including a case created near midnight Kuala Lumpur time', async ({ page, api, ev }) => {
    test.setTimeout(6 * 60_000);
    const klParts = (sec: number): { date: string; hour: number } => {
      const p = Object.fromEntries(
        new Intl.DateTimeFormat('en-GB', { timeZone: KL, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', hourCycle: 'h23' })
          .formatToParts(new Date(sec * 1000))
          .map(x => [x.type, x.value]),
      );
      return { date: `${p.year}-${p.month}-${p.day}`, hour: Number(p.hour) };
    };
    // Find an existing case created 23:00-23:59 or 00:00-00:59 KL time (read-only).
    let found: { id: number; created: number } | null = null;
    for (let pg = 1; pg <= 12 && !found; pg++) {
      const r = await api.cw(`conversations?status=all&assignee_type=all&page=${pg}`);
      if (!r.ok) break;
      const list = (r.data?.data?.payload ?? []) as any[];
      if (!list.length) break;
      found = list.map(v => ({ id: Number(v.id), created: Number(v.created_at) })).find(v => [23, 0].includes(klParts(v.created).hour)) ?? null;
    }
    const near: { id: number; created: number } =
      found ?? ev.handOff('no recent case was created between 23:00 and 01:00 Kuala Lumpur time, so the midnight edge cannot be shown on live data');
    const day = klParts(near.created).date;
    const browserOffset = await page.evaluate(d => -new Date(`${d}T12:00:00`).getTimezoneOffset(), day);
    if (browserOffset !== 480) {
      ev.add(`the browser runs at UTC${browserOffset >= 0 ? '+' : ''}${browserOffset / 60}, not Kuala Lumpur time`);
      ev.handOff('the Cases date range uses the browser day, so the midnight check needs the browser (or machine) in Asia/Kuala_Lumpur');
    }
    await openCases(page, 'all');
    await page.getByRole('button', { name: /More filters/ }).click();
    await page.locator('#proton-cases-from').fill(day);
    await page.locator('#proton-cases-to').fill(day);
    await casesIdle(page);
    await expect(caseLink(page, near.id), `case #${near.id} (created ${klParts(near.created).hour}:xx KL time on ${day}) is inside ${day}`).toBeVisible({ timeout: 45_000 });
    const listed = (await listedIds(page)).slice(0, 40);
    for (const id of listed) {
      const created = Number(Api.must(await api.cw(`conversations/${id}`), `case ${id}`).created_at);
      expect(klParts(created).date, `case #${id} is from ${day} in Kuala Lumpur`).toBe(day);
    }
    ev.add(`From = To = ${day}: ${listed.length} cases, including #${near.id} created at hour ${klParts(near.created).hour} KL time; every listed case is from that KL day`);
    await ev.shot(page);
  });

  test('MOM-07 MOM-08 MOM-09 Customer summary card, latest cases and the contact panel open by default', async ({ page, api, ev }) => {
    test.setTimeout(5 * 60_000);
    const found = Api.must(await api.cw('search/contacts?q=60000000101'), 'find [DEMO] Ahmad').payload.contacts as any[];
    const ahmad = found.find(c => /^\[DEMO\]/.test(String(c.name ?? '')));
    if (!ahmad) ev.handOff('the [DEMO] Ahmad persona contact (60000000101) does not exist on this tenant');
    const convs = (Api.must(await api.cw(`contacts/${ahmad.id}/conversations`), 'Ahmad conversations').payload ?? []) as any[];
    if (!convs.length) ev.handOff('the [DEMO] Ahmad contact has no conversation to open');
    const conv = convs[0];

    // MOM-09: closed by the agent earlier is the agent's choice, so say so rather than fail it.
    const profile = Api.must(await api.cw('/api/v1/profile'), 'profile');
    if (profile.ui_settings?.is_contact_sidebar_open === false) {
      ev.handOff('this login has closed the contact panel on purpose (ui_settings.is_contact_sidebar_open=false); open it once, then rerun');
    }
    await openConversation(page, conv.id);
    await expect(page.getByText(/Conversation Actions/i).first(), 'MOM-09: contact panel open without a click').toBeVisible({ timeout: 20_000 });
    ev.add(`MOM-09: [DEMO] Ahmad case ${conv.id} opened with the contact panel already open`);

    // MOM-07: the summary card.
    const card = page.getByRole('button', { name: /Customer summary/ });
    const cardShown = await card.waitFor({ state: 'visible', timeout: 15_000 }).then(
      () => true,
      () => false,
    );
    if (!cardShown) {
      ev.handOff('the "Customer summary" card is hidden: CONTACT_SUMMARY_ENABLED is off or this login lacks the permission (the card hides itself on 404/403)');
    }
    await expect(page.getByText('Loading summary…'), 'summary finished loading').toHaveCount(0, { timeout: 60_000 });
    await expect(page.getByText('Summary unavailable'), 'summary did not fail').toHaveCount(0);
    const raw = Api.must(await api.be(`/assist/contact-summary?conversation_id=${conv.id}`), 'GET contact-summary');
    expect(String(raw.summary ?? '').trim().length, 'summary text from the backend').toBeGreaterThan(0);
    ev.add(`MOM-07: summary card shows ${raw.ai_generated ? 'an AI summary' : 'a text summary'} (${String(raw.summary).length} chars)`);

    // MOM-08: latest cases (up to 5) listed under the summary.
    const latest = (raw.latest_cases ?? []) as any[];
    expect(latest.length, 'latest cases from the backend (at most 5)').toBeLessThanOrEqual(5);
    if (!latest.length) ev.handOff('the backend returned no latest cases for the [DEMO] Ahmad case, so the list cannot be shown');
    const heading = page.getByText('Latest cases', { exact: true });
    await expect(heading, 'Latest cases heading').toBeVisible();
    const latestCard = heading.locator('xpath=..');
    await expect(latestCard.getByText(new RegExp(`#${latest[0].id}\\b`)).first(), `case #${latest[0].id} listed in the Latest cases card`).toBeVisible();
    ev.add(`MOM-08: Latest cases lists ${latest.length} case(s), the first #${latest[0].id}`);
    await ev.shot(page);
  });

  test('MOM-10 Alerts: the setup banner, the on-screen alert, then the sound', async ({ page, api, data, ev }) => {
    test.setTimeout(5 * 60_000);
    // Count every oscillator the page creates: that is what a beep is.
    await page.addInitScript(() => {
      const w = window as any;
      w.__beeps = 0;
      const Ctor = w.AudioContext || w.webkitAudioContext;
      if (!Ctor) return;
      const orig = Ctor.prototype.createOscillator;
      Ctor.prototype.createOscillator = function (...args: unknown[]) {
        w.__beeps += 1;
        return orig.apply(this, args);
      };
    });
    const rules = Api.must(await api.be('/alerts/rules/mine'), 'my alert rules').rules ?? {};
    const rule = rules.new_inbound;
    ev.add(`new_inbound rule: ${rule ? `${rule.enabled ? 'on' : 'off'}, ${(rule.modalities ?? []).join('+')}, scope ${rule.scope}` : 'not returned'}`);
    await openApp(page, 'proton/cases');
    const permission = await page.evaluate(() => (typeof Notification === 'undefined' ? 'unsupported' : Notification.permission));
    const wantsDesktop = Object.values(rules as Record<string, any>).some(r => r?.enabled && (r.modalities ?? []).includes('desktop'));
    const setup = page.getByText('Turn on sound and desktop alerts', { exact: true });
    if (permission === 'default' && wantsDesktop) {
      await expect(setup, 'setup banner offered (permission not asked yet)').toBeVisible({ timeout: 30_000 });
      ev.add('setup banner "Turn on sound and desktop alerts" is shown (not clicked)');
    } else {
      ev.add(`setup banner not expected: browser permission is "${permission}"${wantsDesktop ? '' : ', no enabled rule wants desktop'}`);
    }
    if (!rule?.enabled) ev.handOff('the new-message alert is off for this agent, so no alert is expected');
    // The rule must reach a case on inbox 1 that is not "mine" by assignment of a real agent; scope "mine" or others hand off.
    if (!['all', 'my_inbox'].includes(String(rule.scope))) {
      ev.handOff(`the new-message rule scope is "${rule.scope}", which does not cover a new case on the API inbox (1); use "all" or "my inbox" to see this alert`);
    }
    const myInboxes = ((await api.cw('inboxes')).data?.payload ?? []) as any[];
    if (rule.scope === 'my_inbox' && !myInboxes.some(i => Number(i.id) === INBOX.api)) {
      ev.handOff('inbox 1 (the API inbox the [TEST] case uses) is not one of this agent\'s inboxes, so their "my inbox" rule does not cover it');
    }
    // A click anywhere unlocks the page's audio (browser autoplay rule), as an agent's first click does.
    await page.locator('body').click({ position: { x: 5, y: 5 } });
    const me = await api.me();
    const baseline = await page.evaluate(() => (window as any).__beeps as number);
    await noteAutoAssignment(api, ev);
    const [c] = await makeCases(api, data, 'alert check', 1, { assignTo: me.id, message: `${TEST_PREFIX} alert check: a customer message arrives` });
    try {
      const who = await assigneeOf(api, c.id);
      if (who !== me.id) ev.handOff(`[TEST] case ${c.id} is assigned to user ${who}, not the signed-in user: the alert could reach a real agent`);
      const toasts = page.locator('#proton-alert-toasts');
      await expect(toasts, 'on-screen alert for THIS run\'s [TEST] message').toContainText(TEST_PREFIX, { timeout: 60_000 });
      ev.add(`on-screen alert shown for this run's case ${c.id}: "${(await toasts.innerText()).replace(/\s+/g, ' ').slice(0, 80)}"`);
      await ev.shot(page);
      if (!(rule.modalities ?? []).includes('sound')) {
        ev.handOff('sound is not part of this agent\'s new-message rule (toast only is the default); switch it on in Alert preferences to hear it');
      }
      await expect
        .poll(() => page.evaluate(() => (window as any).__beeps as number), { timeout: 15_000, message: 'the page played a beep after the message' })
        .toBeGreaterThan(baseline);
      ev.add('sound: the page created an audio oscillator after the message (a beep played)');
    } finally {
      await dispose(api, [c]);
    }
  });

  test('MOM-11 A second open case for the same customer gets the possible-duplicate note', async ({ page, api, data, ev }) => {
    test.setTimeout(6 * 60_000);
    const me = await api.me();
    await noteAutoAssignment(api, ev);
    const cases = await makeCases(api, data, 'duplicate', 2, { assignTo: me.id });
    try {
      const [first, second] = cases;
      for (const c of cases) {
        const who = await assigneeOf(api, c.id);
        if (who !== me.id) ev.handOff(`[TEST] case ${c.id} is assigned to user ${who}, not the signed-in user: the duplicate note would @mention a real agent`);
      }
      const note = (): Promise<any | undefined> =>
        api.cw(`conversations/${second.id}/messages`).then(r => ((r.data?.payload ?? []) as any[]).find(m => m.private && String(m.content ?? '').includes('Possible duplicate case')));
      const deadline = Date.now() + 120_000;
      let found: any;
      while (Date.now() < deadline && !(found = await note())) await page.waitForTimeout(5000);
      if (!found) {
        ev.handOff('no "Possible duplicate case" note appeared within 2 minutes: DUPLICATE_DETECTION_ENABLED is probably off for this tenant');
      }
      expect(String(found.content), 'the note names the earlier case').toContain(`#${first.id}`);
      const conv = Api.must(await api.cw(`conversations/${second.id}`), 'read case');
      expect(conv.labels, 'possible_duplicate label').toContain('possible_duplicate');
      await openConversation(page, second.id);
      await expect(page.getByText(/Possible duplicate case/).first(), 'the note is shown in the conversation').toBeVisible({ timeout: 30_000 });
      ev.add(`case ${second.id} got a private note naming #${first.id} and the possible_duplicate label; shown in the thread`);
      await ev.shot(page);
    } finally {
      await dispose(api, cases);
    }
  });

  test('MOM-16 Escalate dialog: opens with the case, message box and targets (the email itself is checked in the mailbox)', async ({ page, api, data, ev }) => {
    test.setTimeout(6 * 60_000);
    await asActor(page, api, async a => {
      const r = await dialogRound(a, data, ev, 'escalate email');
      try {
        await expect(r.dialog.getByText('Will be emailed now', { exact: false }), 'summary of who gets the email').toBeVisible();
        await ev.shot(a.page);
      } finally {
        await r.cleanup();
      }
      ev.handOff('whether the escalation email carries the link, the case number and the right format is only seen in the received email; rerun ESC-X01 with --allow-escalation-send and check the test mailbox');
    });
  });

  test('MOM-23 Label search and grouping in the label menu', async ({ page, api, data, ev }) => {
    test.setTimeout(5 * 60_000);
    const [c] = await makeCases(api, data, 'label search', 1);
    try {
      const me = await api.me();
      Api.must(await api.cw(`conversations/${c.id}/assignments`, { method: 'POST', body: { assignee_id: me.id } }), 'assign [TEST] case to me');
      const labels = (Api.must(await api.cw('labels'), 'labels').payload ?? []) as any[];
      const dealerLabel = labels.map(l => String(l.title)).find(t => t.startsWith('dealer_'));
      const deptLabel = labels.map(l => String(l.title)).find(t => t.startsWith('dept_'));
      if (!dealerLabel || !deptLabel) ev.handOff('the account has no dept_ and dealer_ labels, so the Departments and Dealers groups cannot be shown');
      const dealerTitle: string = dealerLabel as string;
      const deptTitle: string = deptLabel as string;
      await openApp(page, 'dashboard');
      const card = page.getByText(c.contactName, { exact: false }).first();
      await expect(card, 'the [TEST] case is in the conversation list (assigned to me)').toBeVisible({ timeout: 45_000 });
      await card.click({ button: 'right' });
      await page.getByText('Assign label', { exact: false }).first().hover();
      const search = page.getByPlaceholder('Search labels');
      await expect(search, 'search box in the label menu').toBeVisible({ timeout: 15_000 });
      const labelMenu = search.locator('xpath=../..');
      await expect(labelMenu.getByText('Departments', { exact: true }).first(), 'Departments group').toBeVisible();
      await expect(labelMenu.getByText('Dealers', { exact: true }).first(), 'Dealers group').toBeVisible();
      ev.add('label menu: search box, Departments and Dealers group headers');
      const word = dealerTitle.replace(/^dealer_/, '').split('_')[0];
      await search.fill(word);
      await expect(labelMenu.getByText(dealerTitle, { exact: true }).first(), `typing "${word}" finds ${dealerTitle}`).toBeVisible();
      await expect(labelMenu.getByText(deptTitle, { exact: true }), `${deptTitle} is filtered out`).toHaveCount(0);
      await search.fill(`zz${digits(8)}`);
      await expect(labelMenu.getByText('No label matches'), 'no-match line').toBeVisible();
      ev.add(`typing "${word}" narrows to ${dealerTitle}; gibberish shows "No label matches" (no label was assigned)`);
      await ev.shot(page);
      await page.keyboard.press('Escape');
    } finally {
      await dispose(api, [c]);
    }
  });

  test('MOM-24 Escalate once, add people later, message to the dealer', async ({ page, api, data, ev }) => {
    test.setTimeout(8 * 60_000);
    await asActor(page, api, async a => {
      const r = await dialogRound(a, data, ev, 'escalate once');
      try {
        await expect(r.dialog.getByText(/also gets a short update that the case was escalated\./), 'customer update line on a first escalation').toBeVisible();
        const box = r.dialog.getByLabel('Message to the dealer and PIC');
        await box.fill(`${TEST_PREFIX} please ignore: e2e check, never sent`);
        await expect(box, 'message to the dealer typed').not.toBeEmpty();
        ev.add('first round: message to the dealer typed, customer update line shown');
        await ev.shot(a.page);
      } finally {
        await r.cleanup();
      }

      // The "add people later" half: a case that was already escalated, [DEMO] or [TEST] only, opened read-only.
      const esc = (await a.api.cw('conversations?status=all&assignee_type=all&labels[]=escalate')).data?.data?.payload as any[] | undefined;
      const known = (esc ?? []).find(v => /^\[(DEMO|TEST)\]/.test(String(v.meta?.sender?.name ?? '')));
      if (!known) ev.handOff('no already-escalated [DEMO] or [TEST] case exists to open "Add people to case"; escalate one with --allow-escalation-send first');
      const state = await dialogState(a.api, ev, Number(known.id));
      if (!((state.notified ?? []) as unknown[]).length) {
        ev.handOff(`case ${known.id} carries the escalate label but nobody is recorded as notified, so "Add people" does not show`);
      }
      await openConversation(a.page, Number(known.id));
      const dialog = await openEscalate(a.page, Number(known.id), true);
      await expect(dialog.getByText(/Already notified, won.t be emailed again/i), 'earlier targets listed as already notified').toBeVisible();
      await expect(dialog.getByRole('button', { name: /^Send to \d+ new$/ }), 'nothing new yet: primary button disabled').toBeDisabled();
      ev.add(`case ${known.id}: header reads "Escalated", dialog "Add people to case #${known.id}", earlier targets under "Already notified"`);
      await ev.shot(a.page);
      await dialog.getByRole('button', { name: 'Cancel', exact: true }).click();
      await expect(dialog).toBeHidden();
    });
  });

  test('MOM-25 Reply modes are visible: Reply, Reply to dealer & team, Private note', async ({ page, api, data, ev }) => {
    test.setTimeout(5 * 60_000);
    const [c] = await makeCases(api, data, 'reply modes', 1);
    try {
      const r = await api.be(`/escalation/team-reply/${c.id}/recipients`);
      if (typeof r.data === 'string' && r.data.trimStart().startsWith('<')) ev.handOff('the CRM vhost does not route /escalation/team-reply/* to the backend');
      if (r.status === 404) ev.handOff('TEAM_REPLY_ENABLED is off on this tenant');
      if (r.status === 403) ev.handOff('this login lacks cases.manage, so the composer mode stays hidden');
      if (r.status === 409) ev.handOff('ESCALATION_REPLY_TO_TEMPLATE is not set on this tenant');
      Api.must(r, 'GET team-reply recipients');
      await openConversation(page, c.id);
      const toggle = page.getByRole('group', { name: 'Reply mode' });
      await expect(toggle, 'Reply mode toggle shown').toBeVisible({ timeout: 30_000 });
      for (const label of ['Reply', 'Reply to dealer & team', 'Private note']) {
        await expect(toggle.getByRole('button', { name: label, exact: true }), `segment "${label}"`).toBeVisible();
      }
      await toggle.getByRole('button', { name: 'Reply to dealer & team', exact: true }).click();
      await expect(page.getByText('Nothing here is sent to the customer.'), 'customer-safety line').toBeVisible();
      await ev.shot(page);
      await toggle.getByRole('button', { name: 'Reply', exact: true }).click();
      ev.add('the composer shows Reply / Reply to dealer & team / Private note; the team mode says nothing goes to the customer (nothing sent)');
    } finally {
      await dispose(api, [c]);
    }
  });

  test('MOM-37 FAQ status and expiry: the Valid until field and column', async ({ page, api, ev }) => {
    test.setTimeout(5 * 60_000);
    const mark = `E2E${RUN_ID}`.toUpperCase();
    const mk = async (suffix: string, validUntil: string): Promise<{ id: number; question: string }> => {
      const question = `${TEST_PREFIX} ${mark} expiry ${suffix} question?`;
      const f = Api.must(
        await api.be('/kb/faq', { method: 'POST', body: { question, answer: `${mark} expiry ${suffix} answer. Not real information.`, keywords: [mark.toLowerCase()], valid_until: validUntil } }),
        `create ${suffix} FAQ`,
      );
      ids.push(f.id);
      return { id: f.id, question };
    };
    const ids: number[] = [];
    const day = (offset: number): string => new Date(Date.now() + offset * 86_400_000).toISOString().slice(0, 10);
    try {
      const live = await mk('future', `${day(30)}T23:59:59Z`);
      const past = await mk('past', `${day(-2)}T23:59:59Z`);
      await openApp(page, 'proton/knowledge/faqs');
      await expect(page.locator('th').filter({ hasText: /^\s*Valid until\s*$/ }), '"Valid until" column').toBeVisible({ timeout: 30_000 });
      await page.getByPlaceholder(/Filter by question/).fill(RUN_ID);
      await expect(page.getByText(live.question), 'the future FAQ is listed').toBeVisible();
      await expect(page.locator('tr', { hasText: live.question }).getByText(day(30)), 'its expiry date is shown').toBeVisible();
      await expect(page.locator('tr', { hasText: past.question }).getByText(day(-2)), 'the past FAQ shows its expiry date').toBeVisible();
      await page.getByRole('button', { name: /New entry/ }).first().click();
      await expect(page.locator('#faq-valid-until'), 'the entry form has a Valid until date field').toBeVisible({ timeout: 15_000 });
      await expect(page.getByText(/Valid until/).first()).toBeVisible();
      await ev.shot(page);
      await page.keyboard.press('Escape'); // the form is never saved
      ev.add('FAQs page: "Valid until" column with the dates of two [TEST] FAQs, and the entry form has the Valid until field');

      // Expired entries stop being suggested; the control (not expired) must be, or the check proves nothing.
      const suggested = async (q: string, id: number): Promise<boolean> =>
        ((await api.be(`/kb/suggest?q=${encodeURIComponent(q)}&limit=5`)).data?.suggestions ?? []).some((s: any) => s.id === id);
      const deadline = Date.now() + 60_000;
      let control = false;
      while (Date.now() < deadline && !(control = await suggested(live.question, live.id))) await page.waitForTimeout(4000);
      if (!control) {
        ev.handOff('the unexpired [TEST] FAQ was not suggested within 60 s (indexing delay or suggestions off), so "expired is not suggested" cannot be shown');
      }
      expect(await suggested(past.question, past.id), 'the expired FAQ is not suggested').toBe(false);
      ev.add('the unexpired [TEST] FAQ is suggested, the expired one is not');
    } finally {
      for (const id of ids) await api.be(`/kb/faq/${id}`, { method: 'DELETE' }).catch(() => {});
    }
  });

  test('MOM-38 FAQ suggestions appear while the agent types a reply', async ({ page, api, data, ev }) => {
    test.setTimeout(5 * 60_000);
    const faqs = ((Api.must(await api.be('/kb/faq'), 'FAQ list').entries ?? []) as any[]).filter(
      f => f.active !== false && !f.question.startsWith('[TEST]') && String(f.question).length >= 20 && (!f.valid_until || new Date(f.valid_until) > new Date()),
    );
    const faq = faqs.find(f => /book|servic|warranty|price|hour/i.test(f.question)) ?? faqs[0];
    if (!faq) ev.handOff('there is no active FAQ to type a matching question for');
    // The customer message is nonsense, so patch 0056's latest-message strip (same Apply button) cannot show for it.
    const [c] = await makeCases(api, data, 'typing suggestions', 1, { message: `${TEST_PREFIX} zqxv ${digits(6)} wjkl ${digits(6)}` });
    try {
      await openConversation(page, c.id);
      const staticFeatures: string[] = await page.evaluate(() => (window as any).__PROTON_CONFIG__?.features ?? []);
      const cf = await api.be('/admin/custom-features');
      const switchboardFeatures: string[] = Array.isArray(cf.data?.features) ? cf.data.features : [];
      const features = new Set([...staticFeatures, ...switchboardFeatures]);
      for (const f of ['faq_suggestion_popup', 'faq_typing_suggestions']) {
        if (!features.has(f)) ev.handOff(`the custom feature "${f}" is off on this tenant (Settings > custom features)`);
      }
      const apply = page.getByRole('button', { name: 'Apply', exact: true });
      await page.waitForTimeout(4000); // let the customer-message strip, if any, come and go
      if ((await apply.count()) > 0) ev.handOff('a FAQ strip already shows for the nonsense customer message, so typing suggestions cannot be told apart from it');
      const top = ((await api.be(`/kb/suggest?q=${encodeURIComponent(String(faq.question))}&limit=3`)).data?.suggestions ?? [])[0];
      expect(top?.id, 'the backend suggests the FAQ that is typed').toBe(faq.id);
      const editor = page.locator('.ProseMirror').first();
      await editor.click();
      // Typed, never sent: no Enter, no Send.
      await page.keyboard.type(String(faq.question).slice(0, 120), { delay: 25 });
      await expect(apply, 'a FAQ suggestion appears while typing').toBeVisible({ timeout: 30_000 });
      // The strip's own text: climb from Apply, stop before any ancestor that holds the composer, so typed text is never read.
      const stripText = (
        await apply.evaluate((el: Element) => {
          const holdsEditor = (e: Element): boolean => e.matches('.ProseMirror, [contenteditable]') || !!e.querySelector('.ProseMirror, [contenteditable]');
          let n: Element | null = el.parentElement;
          while (n && !holdsEditor(n) && (n as HTMLElement).innerText.length < 60) n = n.parentElement;
          if (!n || holdsEditor(n)) return '';
          return (n as HTMLElement).innerText;
        })
      )
        .toLowerCase()
        .replace(/\s+/g, ' ');
      if (stripText.length < 60) ev.handOff('could not isolate the suggestion strip from the composer, so its text cannot be asserted');
      // The answer cannot come from our own typing, so it is the proof the strip shows this FAQ.
      const answerPrefix = String(faq.answer ?? '').toLowerCase().replace(/\s+/g, ' ').trim().slice(0, 20);
      if (answerPrefix.length < 8) ev.handOff(`FAQ ${faq.id} has too short an answer to prove the strip shows it`);
      expect(stripText.includes(answerPrefix), `the strip shows the answer of FAQ ${faq.id}`).toBe(true);
      ev.add(`typed the question of FAQ ${faq.id}: the strip with Apply appeared and shows that FAQ (not applied, nothing sent)`);
      await ev.shot(page);
      await editor.press('ControlOrMeta+A');
      await page.keyboard.press('Delete');
      await expect(apply, 'the strip goes when the draft is cleared').toBeHidden({ timeout: 15_000 });
      ev.add('clearing the draft removes the suggestion');
    } finally {
      await dispose(api, [c]);
    }
  });

  test('MOM-33 Master and child cases: link, banner and child list on two [DEMO] cases', async ({ page, api, ev }) => {
    test.setTimeout(8 * 60_000);
    const demo = await demoCases(api);
    let pair: { master: number; child: number } | null = null;
    for (const m of demo) {
      const ms = await api.be(`/case-links/${m.id}`);
      if (ms.status === 404) ev.handOff('master and child cases are off on this tenant (MASTER_CHILD_CASES_ENABLED=false)');
      if (ms.status === 403) ev.handOff('this login lacks cases.manage, so the link controls stay hidden');
      if (!ms.ok || ms.data?.master) continue;
      for (const k of demo) {
        if (k.id === m.id) continue;
        const ks = await api.be(`/case-links/${k.id}`);
        if (ks.ok && ks.data?.can_link && !ks.data?.master && !(ks.data?.children ?? []).length) {
          pair = { master: m.id, child: k.id };
          break;
        }
      }
      if (pair) break;
    }
    const { master, child } =
      pair ?? ev.handOff('there is no pair of open, unlinked [DEMO] cases (seed the Demo tab in the test console, or free two cases) to link as master and child');
    try {
      await openConversation(page, child);
      const linkButton = page.getByRole('button', { name: 'Link to master', exact: true });
      await expect(linkButton, 'header button "Link to master"').toBeVisible({ timeout: 30_000 });
      await linkButton.click();
      const dialog = page.getByRole('dialog').filter({ hasText: `Link case #${child} to a master case` });
      await expect(dialog).toBeVisible();
      await dialog.getByPlaceholder('e.g. 300').fill(String(master));
      await dialog.getByRole('button', { name: 'Link', exact: true }).click();
      await expect(dialog, 'dialog closes after linking').toBeHidden({ timeout: 30_000 });
      await expect(page.getByText(`Handled under master case #${master}`, { exact: true }), 'banner on the child').toBeVisible({ timeout: 30_000 });
      await expect(page.getByRole('button', { name: 'Unlink' }), 'Unlink offered on the child').toBeVisible();
      ev.add(`child #${child}: linked to master #${master} through the dialog; banner "Handled under master case #${master}" with Unlink`);
      await ev.shot(page);

      await openConversation(page, master);
      await expect(page.getByText(/^Child cases \(\d+\)$/), 'Child cases card on the master').toBeVisible({ timeout: 30_000 });
      await expect(page.getByRole('link', { name: `#${child}` }).first(), 'the child is listed').toBeVisible();
      ev.add(`master #${master}: sidebar card "Child cases (N)" lists #${child}`);
    } finally {
      const back = await api.be(`/case-links/${child}/master`, { method: 'DELETE' }).catch(() => null);
      const state = await api.be(`/case-links/${child}`).catch(() => null);
      if (state?.ok && state.data?.master) {
        console.log(`\n${'!'.repeat(78)}\n!! LEFTOVER (e2e run ${RUN_ID}): [DEMO] case #${child} is still linked under master #${master}${back ? ` (unlink HTTP ${back.status})` : ''}; unlink it by hand\n${'!'.repeat(78)}\n`);
        throw new Error(`[DEMO] case ${child} was not unlinked`);
      }
      ev.add('cleanup: the [DEMO] child is unlinked again');
    }
  });
});

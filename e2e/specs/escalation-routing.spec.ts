// Tracker tab: Escalation Routing. Read-only by default: the suite never saves
// a PIC, dealer, group, contact or ladder setting and never touches dry_run.
//
// Opt-in round trips (lib/roundtrip.ts):
// - `--allow-config-roundtrip`: ESC-002 adds a [TEST] member to a dealer,
//   ESC-003 creates and deletes a [TEST] dealer group, ESC-004 sets a [TEST]
//   Tier-2 manager address on one department. Each is proven on the API and on
//   the page after a reload, and the original is put back and read back.
// - `--allow-ladder-dry-run`: ESC-011 walks a [TEST] case to the 48 h rung of
//   the dealer ladder, ONLY while the ladder is in dry run, and always takes
//   it back out (resolved, labels and stamps removed, contact deleted).
//
// Since patch 0101 (rc23/rc24, 16 Nov 2026) the page is four tabs
// (role="tab": "Overview", "Departments <n>", "Dealers <n>", "Ladder"), lists
// are read-only tables, and editing happens in a side drawer
// (role="dialog") with Save / Cancel. The specs only ever open a drawer to
// read its fields and close it with Cancel; Save is never clicked (round trips
// write through the same API the drawer's Save calls).
import type { Locator, Page } from '@playwright/test';
import { expect, test } from '../lib/fixtures';
import { Api } from '../lib/api';
import { FLAGS, KEY_PREFIX, RUN_ID } from '../lib/env';
import {
  LADDER,
  auditSince,
  canon,
  cleanupLadderCase,
  createLadderCase,
  dealerEmailRoundTrip,
  getDealer,
  getPic,
  inFlight,
  ladderPolicy,
  listDealers,
  listPics,
  picBody,
  pickDealer,
  pickPic,
  putDealer,
  putPic,
  restoring,
  testEmail,
} from '../lib/roundtrip';
import { manual, trackerModule, type Ctx } from '../lib/tracker';
import { bodyText, columnHeader, expectNoError, openApp, settle } from '../lib/ui';

const PAGE = 'proton/escalation-routing';
const NO_SAVE = 'saving it is a live escalation-routing change the suite must not make on prod; edit, refresh and restore by hand';

// Tab labels carry a count badge ("Departments 12", "Dealers 1"). The dealer
// tab's label is the tenant's term (automotive profile: "Dealers").
const TAB = {
  overview: /^Overview$/,
  departments: /^Departments\b/,
  dealers: /^Dealers\b/,
  ladder: /^Ladder$/,
} as const;

/** Open the Escalation Routing page on one of its tabs, by clicking the tab. */
async function openTab(page: Page, which: keyof typeof TAB): Promise<void> {
  await openApp(page, PAGE);
  await expect(page.getByRole('heading', { name: 'Escalation Routing' })).toBeVisible();
  const tab = page.getByRole('tab', { name: TAB[which] });
  await tab.click();
  await expect(tab, `${which} tab selected`).toHaveAttribute('aria-selected', 'true');
}

/**
 * Open the first row's edit drawer on the current list tab, hand it to `read`,
 * then close it with Cancel (never Save). Returns what `read` returned.
 */
async function peekFirstDrawer<T>(page: Page, read: (drawer: Locator) => Promise<T>): Promise<T> {
  const panel = page.getByRole('tabpanel');
  await panel.getByRole('button', { name: 'Edit', exact: true }).first().click();
  const drawer = page.getByRole('dialog');
  await expect(drawer, 'edit drawer open').toBeVisible();
  try {
    return await read(drawer);
  } finally {
    await drawer.getByRole('button', { name: 'Cancel', exact: true }).click();
    await expect(drawer, 'drawer closed with Cancel (nothing saved)').toBeHidden();
  }
}

/**
 * Show a tab of the page as freshly loaded: navigate the first time, reload
 * the browser page afterwards (so the lists are re-read from the API).
 */
async function reloadTab(page: Page, which: keyof typeof TAB): Promise<void> {
  if (page.url().includes(PAGE)) {
    await page.reload({ waitUntil: 'domcontentloaded' });
    await expect(page.locator('aside').first(), 'CRM sidebar after reload').toBeVisible({ timeout: 45_000 });
    await settle(page);
  } else {
    await openApp(page, PAGE);
  }
  await expect(page.getByRole('heading', { name: 'Escalation Routing' })).toBeVisible();
  const tab = page.getByRole('tab', { name: TAB[which] });
  await tab.click();
  await expect(tab, `${which} tab selected`).toHaveAttribute('aria-selected', 'true');
}

/** Type into the current tab's search box (dealer/department, region or email). */
async function searchTab(page: Page, q: string): Promise<Locator> {
  const panel = page.getByRole('tabpanel');
  await panel.getByRole('searchbox').fill(q);
  return panel;
}

/** Open a row's drawer, run `read`, close it with Cancel (never Save). */
async function peekRowDrawer(page: Page, row: Locator, read: (drawer: Locator) => Promise<void>): Promise<void> {
  await row.getByRole('button', { name: 'Edit', exact: true }).click();
  const drawer = page.getByRole('dialog');
  await expect(drawer, 'edit drawer open').toBeVisible();
  try {
    await read(drawer);
  } finally {
    await drawer.getByRole('button', { name: 'Cancel', exact: true }).click();
    await expect(drawer, 'drawer closed with Cancel (nothing saved from the page)').toBeHidden();
  }
}

// ---- --allow-config-roundtrip ---------------------------------------------------

/** ESC-002: a [TEST] member on a real dealer (petaling_jaya), proven and put back. */
async function esc002RoundTrip({ page, api, ev }: Ctx): Promise<void> {
  const d = pickDealer(await listDealers(api));
  if (!d) ev.blocked('no dealer is configured to edit');
  const slug = String(d.dealer);
  await dealerEmailRoundTrip(api, ev, slug, 'esc002', async email => {
    await reloadTab(page, 'dealers');
    const panel = await searchTab(page, RUN_ID);
    const row = panel.locator('tbody tr', { hasText: slug }).first();
    await expect(row, 'dealer found by its [TEST] member after reload').toBeVisible();
    await peekRowDrawer(page, row, async drawer => {
      await expect(drawer.getByText(email).first(), '[TEST] member chip in the dealer drawer').toBeVisible();
      await ev.shot(page);
    });
    ev.add('after reload the Dealers tab finds the dealer by the [TEST] address and its drawer lists it as a member (closed with Cancel)');
  });
  await reloadTab(page, 'dealers');
  await searchTab(page, RUN_ID);
  await expect(page.getByText(/Nothing matches/).first(), 'no dealer carries the run id after the restore').toBeVisible();
  ev.add('after the restore and a reload, searching the run id finds no dealer');
}

/** ESC-003: a [TEST] dealer group with two members, listed, then deleted. */
async function esc003RoundTrip({ page, api, ev }: Ctx): Promise<void> {
  const slug = `${KEY_PREFIX}_group`;
  const members = [testEmail('grp-a'), testEmail('grp-b')];
  if (await getDealer(api, slug)) throw new Error(`dealer ${slug} already exists (an earlier run's leftover?)`);
  let created = false;
  try {
    await putDealer(api, slug, { emails: members, cc_emails: [], contacts: {}, region: '' });
    created = true;
    const back = await getDealer(api, slug);
    expect(back?.emails, 'API read-back: the two [TEST] members').toEqual(members);
    ev.add(`[TEST] group ${slug} saved with 2 members (API read-back)`);
    await reloadTab(page, 'dealers');
    const panel = await searchTab(page, RUN_ID);
    const row = panel.locator('tbody tr', { hasText: slug }).first();
    await expect(row, '[TEST] group listed after reload').toBeVisible();
    await expect(row, 'Members column').toContainText('2 emails');
    await peekRowDrawer(page, row, async drawer => {
      for (const m of members) await expect(drawer.getByText(m).first(), 'member chip').toBeVisible();
      await ev.shot(page);
    });
    ev.add('after reload the group is listed with "2 emails" and its drawer shows both members (closed with Cancel)');
  } finally {
    if (created || (await getDealer(api, slug))) {
      const r = await api.be(`/admin/escalation/dealers/${encodeURIComponent(slug)}`, { method: 'DELETE' });
      const left = await getDealer(api, slug);
      if (left || (!r.ok && r.status !== 404)) {
        console.log(`\n!! LEFTOVER (e2e run ${RUN_ID}): dealer group "${slug}" on Escalation Routing > Dealers; delete it by hand\n`);
        throw new Error(`[TEST] group ${slug} could not be deleted (HTTP ${r.status})`);
      }
      ev.add('group deleted; the API no longer lists it');
    }
  }
  await reloadTab(page, 'dealers');
  await searchTab(page, RUN_ID);
  await expect(page.getByText(/Nothing matches/).first(), 'group gone from the page').toBeVisible();
  ev.add('after a reload the page no longer lists it');
}

/** ESC-004: a [TEST] Tier-2 manager address on one department, proven and put back. */
async function esc004RoundTrip({ page, api, ev }: Ctx): Promise<void> {
  const p = pickPic(await listPics(api));
  if (!p) ev.blocked('no department PIC record that can be re-saved as it is (name, valid PIC and CC emails)');
  const dept = String(p.department);
  const original = picBody(p);
  const email = testEmail('tier2');
  await restoring(
    ev,
    `department ${dept} Tier-2 manager`,
    { original, read: async () => (await getPic(api, dept)) as ReturnType<typeof picBody>, write: v => putPic(api, dept, v) },
    async () => {
      await putPic(api, dept, { ...original, escalation_manager_email: email });
      const back = await getPic(api, dept);
      expect(back?.escalation_manager_email, 'API read-back').toBe(email);
      expect(canon({ ...back, escalation_manager_email: '' }), 'no other field changed').toBe(canon({ ...original, escalation_manager_email: '' }));
      ev.add(`department ${dept}: Tier-2 manager set to a [TEST] address, API read-back matches, other fields unchanged`);
      await reloadTab(page, 'departments');
      const panel = await searchTab(page, RUN_ID);
      const row = panel.locator('tbody tr', { hasText: dept }).first();
      await expect(row, 'department found by the [TEST] address after reload').toBeVisible();
      await expect(row.getByText(email).first(), 'Tier-2 manager column shows the [TEST] address').toBeVisible();
      await ev.shot(page);
      ev.add('after reload the Departments tab shows the [TEST] address in the Tier-2 manager column');
    },
  );
  await reloadTab(page, 'departments');
  await searchTab(page, RUN_ID);
  await expect(page.getByText(/No department matches/).first(), 'no department carries the run id after the restore').toBeVisible();
  ev.add('after the restore and a reload, searching the run id finds no department');
}

// ---- --allow-ladder-dry-run -----------------------------------------------------

const LADDER_DEALER = 'petaling_jaya';

/**
 * ESC-011 in dry run. The ladder (backend escalation_ladder.py) takes a case
 * that has the `escalate` label, a `dealer_<slug>` label and the
 * `escalation_notified_at` stamp (step 1), and climbs one rung per sweep on
 * working-hour timers counted from that stamp; step 6 is the 48 h unresolved
 * alert, which only resolving stops. In dry run a due rung is only LOGGED
 * ("escalation_ladder_dry_run", backend container log): no stamp, no audit
 * row, no email. So the test proves: the case is in the ladder with step 6
 * due now (in-flight API and Overview), and after a full sweep interval
 * nothing was stamped, audited or emailed for it. The log line itself is the
 * hand-off.
 */
async function esc011DryRun({ page, api, data, ev }: Ctx): Promise<void> {
  const pol = await ladderPolicy(api);
  if (!pol.dryRun) ev.blocked('ladder is live; this test only runs in dry run');
  if (!pol.enabled) ev.blocked('the ladder is off (no sweep runs); switch it on in DRY RUN to run this test');
  const dealer = (await listDealers(api)).find(d => d.dealer === LADDER_DEALER);
  if (!dealer) ev.blocked(`test dealer ${LADDER_DEALER} is not configured`);
  const waitMs = (pol.scanSeconds + 30) * 1000;
  test.setTimeout(waitMs + 8 * 60_000);

  await openTab(page, 'ladder');
  await expect(page.getByText(/Step 6 · 48 h unresolved alert/).first(), '48-hour unresolved step configured').toBeVisible();
  ev.add(`ladder on, in dry run (scan every ${pol.scanSeconds} s); Ladder tab shows "Step 6 · 48 h unresolved alert"`);

  const start = Date.now();
  let made: { convId: number; contactId: number } | null = null;
  try {
    try {
      made = await createLadderCase(api, data, LADDER_DEALER);
    } catch (e) {
      const x = e as { convId?: number; contactId?: number };
      if (x.convId && x.contactId) made = { convId: x.convId, contactId: x.contactId };
      throw e;
    }
    const convId = made.convId;
    ev.add(`[TEST] case ${convId} (API inbox): escalate + dealer_${LADDER_DEALER}, step 1 stamped 30 days ago, rung 5 stamped`);

    // Is the API inbox inside the ladder's scan scope (SLA_INBOX_IDS)? The
    // in-flight list reads Chatwoot live, so a case in scope shows at once.
    let row: any = null;
    for (let i = 0; i < 4 && !row; i += 1) {
      const fl = await inFlight(api);
      if (fl.error) throw new Error(`in-flight list unavailable: ${fl.error}`);
      row = fl.cases.find(c => String(c.conv_id) === String(convId)) ?? null;
      if (!row) await page.waitForTimeout(5000);
    }
    if (!row) {
      ev.blocked(
        'the ladder only scans the SLA inbox scope (SLA_INBOX_IDS), which does not include the API inbox, the only inbox the suite may create cases on; a [TEST] case cannot enter the ladder (it was removed again)',
      );
    }
    expect(row.dealer, 'in-flight dealer').toBe(LADDER_DEALER);
    expect(row.state, 'in-flight state').toBe('climbing');
    expect(row.next_step_no, 'next rung is the 48 h alert').toBe(6);
    expect(row.next_due_in_working_hours, 'step 6 is due now').toBe(0);
    ev.add(`in-flight: rung ${row.rung}, next step 6 (48H UNRESOLVED) due in 0 working hours, state climbing`);
    await openTab(page, 'overview');
    await expect(page.getByRole('tabpanel').locator('tr', { hasText: `#${convId}` }).first(), 'case listed under Escalations in flight').toBeVisible();
    await ev.shot(page, { fullPage: true });

    // At least one full sweep. In dry run the due rung is logged, not stamped.
    await page.waitForTimeout(waitMs);
    const ca = Api.must(await api.cw(`conversations/${convId}`), 'read [TEST] case').custom_attributes ?? {};
    expect(ca[LADDER.step6], 'no step-6 stamp (dry run sends nothing)').toBeFalsy();
    expect(Number(ca[LADDER.counter]), 'rung still 5').toBe(5);
    const steps = (await auditSince(api, 'ladder_step', `dealer:${LADDER_DEALER}`, start)).filter(r => String(r.ticket_id) === String(convId));
    expect(steps, 'no ladder_step audit row for the case').toHaveLength(0);
    const notified = await auditSince(api, 'escalation_notify', `case:${convId}`, start);
    expect(notified, 'no escalation email for the case (labelling it sent no step 1)').toHaveLength(0);
    const after = (await inFlight(api)).cases.find(c => String(c.conv_id) === String(convId));
    expect(after?.next_step_no, 'step 6 still pending after the sweep').toBe(6);
    ev.add(
      `after ${Math.round(waitMs / 1000)} s (one sweep interval + 30 s): no step-6 stamp, rung still 5, no ladder_step or escalation_notify audit row, step 6 still pending: the dry run sent nothing`,
    );
    ev.add(`step 6 goes To the dealer Owner, who is ${dealer.contacts?.owner ? 'configured' : 'NOT configured (the dry run logs the rung as skipped)'}`);
  } finally {
    if (made) await cleanupLadderCase(api, ev, made.convId, made.contactId);
  }
  ev.handOff(
    `in dry run the "would send" record is only the backend log line escalation_ladder_dry_run conv_id=${made?.convId} step_no=6 (docker logs of the tenant backend); a real send needs the ladder live`,
  );
}

trackerModule('Escalation Routing', {
  'ESC-001': async ({ page, api, ev }) => {
    await openTab(page, 'departments');
    for (const col of ['Department', 'PIC', 'CC']) {
      await expect(columnHeader(page, col), `Departments column ${col}`).toBeVisible();
    }
    await expectNoError(page);
    const pics = Api.must(await api.be('/admin/escalation/pics'), 'pics');
    const list = (pics.pics ?? pics) as any[];
    const missing = list.filter(p => !p.pic_email && !p.email).map(p => p.department);
    const tabName = (await page.getByRole('tab', { name: TAB.departments }).innerText()).replace(/\s+/g, ' ').trim();
    ev.add(`${list.length} department PICs (tab shows "${tabName}"); without a PIC email: ${missing.length ? missing.join(', ') : 'none'}`);
    await ev.shot(page);
    ev.handOff(NO_SAVE);
  },

  'ESC-002': FLAGS.allowConfigRoundtrip ? esc002RoundTrip : async ({ page, api, ev }) => {
    // The dealer -> email list is the "Dealers" tab since patch 0101.
    await openTab(page, 'dealers');
    await expect(columnHeader(page, 'Dealer'), 'Dealers column Dealer').toBeVisible();
    await expect(columnHeader(page, 'PRO-NET region'), 'Dealers column PRO-NET region').toBeVisible();
    const d = Api.must(await api.be('/admin/escalation/dealers'), 'dealers');
    const list = (d.dealers ?? d) as any[];
    ev.add(`${list.length} dealer(s): ${list.map(x => x.dealer ?? x.slug).join(', ')}`);
    await ev.shot(page);
    ev.handOff(NO_SAVE);
  },

  'ESC-003': FLAGS.allowConfigRoundtrip ? esc003RoundTrip : async ({ page, ev }) => {
    // A dealer is a group: every member email gets the escalation (shown as
    // "Members" on the list and in the dealer drawer).
    await openTab(page, 'dealers');
    await expect(columnHeader(page, 'Members'), 'Dealers column Members').toBeVisible();
    await peekFirstDrawer(page, async drawer => {
      await expect(drawer.getByText(/Members\s*—\s*all get the escalation email/).first()).toBeVisible();
      await ev.shot(page);
    });
    ev.add('Dealers tab lists Members per dealer group; the dealer drawer shows "Members — all get the escalation email" (closed with Cancel)');
    ev.handOff(`creating a [TEST] group: ${NO_SAVE}`);
  },

  'ESC-004': FLAGS.allowConfigRoundtrip ? esc004RoundTrip : async ({ page, ev }) => {
    await openTab(page, 'departments');
    await expect(columnHeader(page, 'Tier-2 manager'), 'Departments column Tier-2 manager').toBeVisible();
    await peekFirstDrawer(page, async drawer => {
      await expect(drawer.getByText('Tier-2 manager email').first()).toBeVisible();
      await ev.shot(page);
    });
    ev.add('escalation manager (Tier-2) shown as a Departments column and as the "Tier-2 manager email" field in the department drawer (closed with Cancel)');
    ev.handOff(NO_SAVE);
  },

  'ESC-005': async ({ page, ev }) => {
    await openTab(page, 'dealers');
    // Legend "Ladder contacts:" above the list, and a column of role tags.
    await expect(columnHeader(page, 'Ladder contacts'), 'Dealers column Ladder contacts').toBeVisible();
    const text = await peekFirstDrawer(page, async drawer => {
      await expect(drawer.getByText('Ladder contacts', { exact: true }).first()).toBeVisible();
      await ev.shot(page);
      return drawer.innerText();
    });
    for (const f of ['Dealer CRE', 'Sales / Aftersales Mgr', 'Dealer Principal', 'Dealer Owner', 'PRO-NET region']) {
      ev.add(`${f}: ${text.includes(f) ? 'shown' : 'not found'}`);
    }
    ev.handOff(NO_SAVE);
  },

  'ESC-006': async ({ page, api, ev }) => {
    // Overview: ladder status banner + the in-flight table.
    await openTab(page, 'overview');
    const banner = page.getByRole('region', { name: 'Ladder status' });
    await expect(banner, 'ladder status banner').toBeVisible();
    await expect(banner.getByRole('button', { name: 'Open ladder settings' })).toBeVisible();
    const bannerText = (await banner.innerText()).replace(/\s+/g, ' ').trim();
    const flight = page.getByRole('heading', { name: /^Escalations in flight \(\d+\)$/ });
    await expect(flight).toBeVisible();
    const inflight = Number((await flight.innerText()).match(/\((\d+)\)/)?.[1] ?? '0');
    if (inflight > 0) {
      for (const col of ['Case', 'Dealer', 'Where it is', 'Next', 'State']) {
        await expect(columnHeader(page, col), `in-flight column ${col}`).toBeVisible();
      }
    } else {
      await expect(page.getByText('No escalated cases right now.')).toBeVisible();
    }
    const fl = await api.be('/admin/escalation/ladder/in-flight');
    const apiCases = fl.ok ? ((fl.data?.cases ?? []) as any[]).length : '?';
    ev.add(`Overview: "${bannerText.slice(0, 120)}"; in-flight view lists ${inflight} open dealer case(s) (API ${apiCases}) with Case/Dealer/Where it is/Next/State`);
    await ev.shot(page, { fullPage: true });

    // Ladder tab: the mode (Off / Dry run / Live) and the step timers. Read only.
    const l = Api.must(await api.be('/admin/escalation/ladder'), 'ladder');
    const eff = l.effective ?? l;
    const stored = l.stored ?? {};
    await page.getByRole('button', { name: 'Open ladder settings' }).click();
    const ladderTab = page.getByRole('tab', { name: TAB.ladder });
    await expect(ladderTab, 'Open ladder settings goes to the Ladder tab').toHaveAttribute('aria-selected', 'true');
    await expect(page.getByText('How the ladder runs')).toBeVisible();
    const mode = page.getByRole('radiogroup', { name: 'Ladder mode' });
    await expect(mode).toBeVisible();
    const checked = (await mode.getByRole('radio', { checked: true }).first().locator('xpath=..').innerText().catch(() => '?')).trim();
    const hours: string[] = [];
    for (const n of [2, 3, 4, 5]) {
      const input = page.getByLabel(`Step ${n} hours`);
      await expect(input, `step ${n} hours field`).toBeVisible();
      // Blank = the deployment's value (stored null).
      const v = (await input.inputValue()) || 'deployment default';
      hours.push(`step${n}=${v} (API stored ${stored[`step${n}_hours`] ?? 'null'})`);
    }
    ev.add(`ladder mode "${checked}" (API enabled=${eff.enabled}, dry run ${eff.dry_run === undefined ? 'unknown' : eff.dry_run ? 'on' : 'off'}; left as is); step hours ${hours.join(', ')}`);
  },

  'ESC-007': manual('a login without escalation.manage (agent) to check the menu and the direct URL'),
  'ESC-008': manual('escalating a [TEST] email case and checking three test mailboxes'),
  'ESC-009': manual('a PIC WhatsApp alert received on a test handset'),
  'ESC-010': manual('a real case email with photos sent into inbox 5 and the forward checked in the PIC mailbox'),

  'ESC-011': FLAGS.allowLadderDryRun ? esc011DryRun : async ({ page, ev }) => {
    await openTab(page, 'ladder');
    // LadderTab step 6: "Step 6 · 48 h unresolved alert", fixed at 48 h.
    const step6 = page.getByText(/Step 6 · 48 h unresolved alert/).first();
    await expect(step6, '48-hour unresolved step configured').toBeVisible();
    await step6.scrollIntoViewIfNeeded();
    const text = await bodyText(page);
    ev.add(`ladder has "Step 6 · 48 h unresolved alert"${/only resolving the case stops it/.test(text) ? ' (fires even if the dealer replied; only resolving stops it)' : ''}`);
    await ev.shot(page);
    ev.handOff('the alert itself needs a [TEST] dealer case left open for 48 hours');
  },

  'ESC-012': async ({ page, api, ev }) => {
    const rows = Api.must(await api.be('/admin/audit?limit=200&event_type=escalation_notify'), 'escalation audit').audit as any[];
    // Step 1 of the row is "run the ESC escalation tests above" (ESC-008..010,
    // all manual). With none run on this tenant there is nothing to audit yet.
    if (!rows.length) ev.blocked('no escalation notification has been sent on this tenant yet (ESC-008..010 are manual and must run first; the ladder is in dry run)');
    const complete = rows.filter(r => (r.recipients?.length ?? 0) > 0 && r.at && r.actor);
    expect(complete.length, 'entries name recipient, actor and time').toBeGreaterThan(0);
    const transports = [...new Set(rows.map(r => r.transport).filter(Boolean))].join('/');
    ev.add(`${rows.length} escalation_notify entries, ${complete.length} with recipients, actor and time (transport ${transports || '?'}, ${rows.filter(r => r.sla_status).length} with SLA status)`);
    await openApp(page, 'proton/audit-log');
    const select = page.locator('select', { has: page.locator('option', { hasText: 'Escalation notified' }) }).first();
    await select.selectOption({ label: 'Escalation notified' });
    await page.getByRole('button', { name: 'Filter' }).click();
    await expect(page.locator('table tbody tr').first()).toBeVisible();
    await ev.shot(page);
  },

  // The on-duty check (backend escalation_notifier._pic_recipients, gated by
  // ESCALATION_PRESENCE_CHECK_ENABLED, off on proton) only WIDENS the PIC
  // email leg of a real escalation send with online colleagues; it never
  // assigns, never tells the sender anything, and the ladder dry run does not
  // consult it. Nothing a dry run or an API shows, so it stays manual.
  'ESC-013': FLAGS.allowLadderDryRun
    ? manual(
        'no dry-run or API-visible effect exists: the on-duty check (ESCALATION_PRESENCE_CHECK_ENABLED, off on proton) only adds online colleagues to the PIC email of a REAL escalation send; needs the flag on, every team agent Offline and a real escalation',
      )
    : manual('every agent of the target team set Offline, then an escalation (would change real agents’ status)'),
});

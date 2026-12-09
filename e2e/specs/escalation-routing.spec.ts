// Tracker tab: Escalation Routing. Strictly read-only: the suite never saves
// a PIC, dealer, group, contact or ladder setting and never touches dry_run.
//
// Since patch 0101 (rc23/rc24, 16 Nov 2026) the page is four tabs
// (role="tab": "Overview", "Departments <n>", "Dealers <n>", "Ladder"), lists
// are read-only tables, and editing happens in a side drawer
// (role="dialog") with Save / Cancel. The specs only ever open a drawer to
// read its fields and close it with Cancel; Save is never clicked.
import type { Locator, Page } from '@playwright/test';
import { expect } from '../lib/fixtures';
import { Api } from '../lib/api';
import { manual, trackerModule } from '../lib/tracker';
import { bodyText, columnHeader, expectNoError, openApp } from '../lib/ui';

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

  'ESC-002': async ({ page, api, ev }) => {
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

  'ESC-003': async ({ page, ev }) => {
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

  'ESC-004': async ({ page, ev }) => {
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

  'ESC-011': async ({ page, ev }) => {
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

  'ESC-013': manual('every agent of the target team set Offline, then an escalation (would change real agents’ status)'),
});

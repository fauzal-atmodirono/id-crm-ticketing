// Tracker tab: Workforce & My status. The only write is the signed-in
// person's OWN status, set to non-routable statuses (never Available, so no
// conversation is routed to them) and restored at the end of each test.
import type { Page } from '@playwright/test';
import { expect, test } from '../lib/fixtures';
import { Api } from '../lib/api';
import { agentIdentity, agentProfileConfigured, withAgent, type AgentSession } from '../lib/agent';
import { ACCOUNT_ID } from '../lib/env';
import type { Ctx } from '../lib/tracker';
import { manual, trackerModule } from '../lib/tracker';
import { bodyText, expectNoError, openApp, settle } from '../lib/ui';

const NAMED = ['Available', 'Busy', 'Lunch', 'Break', 'Coaching', 'Training', 'Toilet', 'Prayer'];

async function currentStatus(page: Page): Promise<string> {
  const t = await bodyText(page);
  return (t.match(/Currently:\s*([^\n—]+)/)?.[1] ?? '').trim();
}

async function choose(page: Page, label: RegExp): Promise<void> {
  await page.getByRole('button', { name: label }).first().click();
  await expect.poll(() => currentStatus(page), { timeout: 20_000 }).toMatch(label);
}

function statusButton(page: Page, label: string) {
  return page.getByRole('button', { name: new RegExp(`^\\s*${label.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}`) }).first();
}

/**
 * Before touching anything: the person's current status must be one the My
 * status page can set again, or the test would leave them changed. If not,
 * nothing is changed and the row is handed to a person.
 */
async function restorableOriginal(page: Page): Promise<string> {
  const original = await currentStatus(page);
  if (!original || !(await statusButton(page, original).isVisible().catch(() => false))) {
    test.skip(true, `Needs manual: your current status "${original || 'unknown'}" cannot be set back from My status, so the suite will not change it`);
  }
  return original;
}

/** Put the person's own status back; fail loudly if that did not work. */
async function restore(page: Page, original: string): Promise<void> {
  try {
    await statusButton(page, original).click();
    await expect.poll(() => currentStatus(page), { timeout: 20_000 }).toBe(original);
  } catch (e) {
    const msg = `YOUR STATUS WAS NOT RESTORED: set it back to "${original}" on My status by hand`;
    console.error(`\n${'!'.repeat(78)}\n!! ${msg}\n${'!'.repeat(78)}\n`);
    throw new Error(`${msg} (${(e as Error).message.split('\n')[0]})`);
  }
}

/** Put the TEST AGENT's starting status back; fail loudly if that did not work. */
async function restoreAgentStatus(agent: AgentSession, catalogue: any[], key: string | null, native: string): Promise<string> {
  try {
    const prev = catalogue.find(s => s.key === key);
    let how: string;
    if (native !== 'offline' && prev && !prev.system_managed && prev.native === native) {
      Api.must(await agent.api.be('/routing/presence/status', { method: 'POST', body: { key: prev.key } }), 'restore status');
      how = `status ${prev.key}`;
    } else {
      // Offline (and anything the picker cannot set) is Chatwoot's own control.
      Api.must(
        await agent.api.cw('/api/v1/profile/availability', { method: 'POST', body: { profile: { availability: native, account_id: ACCOUNT_ID } } }),
        'restore availability',
      );
      how = `Chatwoot availability ${native}`;
    }
    await expect.poll(async () => (await agentIdentity(agent.api)).availability, { timeout: 20_000 }).toBe(native);
    return how;
  } catch (e) {
    const msg = `TEST AGENT STATUS WAS NOT RESTORED: set ${agent.me.name}'s availability back to "${native}"${key ? ` (status ${key})` : ''} by hand`;
    console.error(`\n${'!'.repeat(78)}\n!! ${msg}\n${'!'.repeat(78)}\n`);
    throw new Error(`${msg} (${(e as Error).message.split('\n')[0]})`);
  }
}

/**
 * WF-002/003 with --agent-profile: the TEST AGENT picks their own status on My
 * status in their own window (two changes, each kept after a reload, in the
 * page and in GET /routing/presence/status) while the admin's Workforce
 * dashboard must show each within ~30 s. Only non-routable statuses whose
 * Chatwoot mirror is Busy are used: never Available/Online, which would route
 * conversations and ring the CRM softphone. The starting state is read first
 * and put back in a finally (Offline via Chatwoot's own availability call).
 */
async function agentStatusRoundTrip({ page, api, ev }: Pick<Ctx, 'page' | 'api' | 'ev'>, keyShot: 'dashboard' | 'agent'): Promise<void> {
  const esc = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  await withAgent(async agent => {
    const start = Api.must(await agent.api.be('/routing/presence/status'), 'agent current status');
    if (start.disabled) ev.blocked(`custom statuses are off on this tenant (${start.reason})`);
    const catalogue = Api.must(await agent.api.be('/routing/presence/statuses'), 'status catalogue').statuses as any[];
    const safe = catalogue.filter(s => !s.system_managed && !s.routable && s.native === 'busy');
    const keys = [...new Set(['busy', 'break', ...safe.map(s => s.key as string)])].filter(k => k !== start.key);
    const picks = keys.map(k => safe.find(s => s.key === k)).filter(Boolean).slice(0, 2) as any[];
    if (picks.length < 2) ev.blocked('the status catalogue has fewer than two non-routable Busy-type statuses to switch between');
    const native0 = agent.me.availability;
    ev.add(`test agent ${agent.me.id} (role agent) started as ${start.key ?? 'no status'}, Chatwoot availability ${native0}`);

    await openApp(page, 'proton/workforce');
    const row = page.locator('tr', { hasText: agent.me.name }).first();
    await expect(row, 'test agent listed on the Workforce dashboard').toBeVisible({ timeout: 30_000 });
    await openApp(agent.page, 'proton/my-status');
    try {
      for (const st of picks) {
        const label = new RegExp(`^\\s*${esc(st.label)}`);
        await choose(agent.page, label);
        const t0 = Date.now();
        await agent.page.reload();
        await settle(agent.page);
        await expect.poll(() => currentStatus(agent.page), { timeout: 20_000, message: 'kept after a reload' }).toMatch(label);
        expect(Api.must(await agent.api.be('/routing/presence/status'), 'agent status').key, 'GET /routing/presence/status').toBe(st.key);
        await expect.poll(async () => (await agentIdentity(agent.api)).availability, { timeout: 20_000, message: 'Chatwoot availability mirrors it' }).toBe(st.native);
        // The dashboard reads the presence log on every request but the page
        // only re-polls slowly, so a supervisor sees the change on refresh:
        // reload it every 10 s (counted in the evidence).
        let reloads = 0, lastReload = Date.now();
        await expect
          .poll(async () => {
            if ((await row.innerText().catch(() => '')).includes(st.label)) return true;
            if (Date.now() - lastReload > 10_000) { await page.reload(); await settle(page); reloads += 1; lastReload = Date.now(); }
            return (await row.innerText().catch(() => '')).includes(st.label);
          }, { timeout: 60_000, intervals: [2_000], message: `dashboard shows ${st.label} within a minute` })
          .toBeTruthy();
        const seen = `${((Date.now() - t0) / 1000).toFixed(0)} s${reloads ? ` (after ${reloads} page refresh${reloads > 1 ? 'es' : ''})` : ''}`;
        const wf = Api.must(await api.be('/admin/workforce'), 'workforce');
        const mine = (wf.agents as any[]).find(a => a.agent_id === agent.me.id);
        expect(mine?.current_status?.key, 'workforce API status').toBe(st.key);
        ev.add(`${st.label}: kept after reload (page, presence API, Chatwoot ${st.native}); admin dashboard showed it within ${seen}`);
      }
      if (keyShot === 'dashboard') await ev.shot(page);
      else {
        await agent.page.bringToFront();
        await ev.shot(agent.page);
      }
    } finally {
      ev.add(`restored: ${await restoreAgentStatus(agent, catalogue, start.key ?? null, native0)}`);
    }
  });
}

trackerModule('Workforce & My status', {
  'WF-001': async ({ page, api, ev }) => {
    await openApp(page, 'proton/workforce');
    await expect(page.getByRole('heading', { name: /Workforce dashboard/ })).toBeVisible();
    await expectNoError(page);
    for (const col of ['Current status', 'Cases closed today', 'Availability history']) {
      await expect(page.getByText(new RegExp(col.slice(0, 12))).first(), col).toBeVisible();
    }
    const wf = Api.must(await api.be('/admin/workforce'), 'workforce');
    const me = await api.me();
    const mine = (wf.agents as any[]).find(a => a.agent_id === me.id);
    expect(mine, 'signed-in agent listed').toBeTruthy();
    const open = Api.must(await api.cw('conversations?assignee_type=me&status=open'), 'my open').data.meta.mine_count;
    ev.add(`${wf.agents.length} agents listed; ${me.name}: status ${JSON.stringify(mine.current_status?.label ?? mine.current_status?.key ?? mine.current_status)}, open ${mine.open_case_count} (Conversations says ${open})`);
    if (mine.open_case_count !== null) expect(mine.open_case_count, 'open count matches Conversations').toBe(open);
    await ev.shot(page);
  },

  'WF-002': async ({ page, api, ev }) => {
    // With --agent-profile, window B is the test agent and the dashboard
    // watches THEIR status; key screen: the admin's dashboard.
    if (agentProfileConfigured()) return agentStatusRoundTrip({ page, api, ev }, 'dashboard');
    // Window A: workforce dashboard. Window B (same person): My status.
    const me = await api.me();
    await openApp(page, 'proton/workforce');
    const b = await page.context().newPage();
    try {
      await openApp(b, 'proton/my-status');
      const original = await restorableOriginal(b);
      try {
        const t0 = Date.now();
        await choose(b, /^\s*Busy/);
        const row = page.locator('tr', { hasText: me.name }).first();
        await expect.poll(async () => (await row.innerText().catch(() => '')).includes('Busy'), { timeout: 35_000, message: 'dashboard shows Busy within ~30 s' }).toBeTruthy();
        ev.add(`dashboard row showed Busy ${((Date.now() - t0) / 1000).toFixed(0)} s after the change (was ${original})`);
        await ev.shot(page);
      } finally {
        await restore(b, original);
      }
    } finally {
      await b.close();
    }
  },

  'WF-003': async ({ page, api, ev }) => {
    // With --agent-profile the test agent sets THEIR own status; key screen:
    // the agent's My status after the last reload.
    if (agentProfileConfigured()) return agentStatusRoundTrip({ page, api, ev }, 'agent');
    await openApp(page, 'proton/my-status');
    const original = await restorableOriginal(page);
    ev.add(`started as ${original}`);
    try {
      for (const label of [/^\s*Busy/, /^\s*Break/]) {
        await choose(page, label);
        ev.add(`picked ${label.source.replace(/\^\\s\*/, '')}: shown as current`);
      }
      await page.reload();
      await settle(page);
      expect(await currentStatus(page), 'kept after refresh').toMatch(/Break/);
      ev.add('last status kept after refresh (Available/Online skipped on purpose: it would route live conversations)');
      await ev.shot(page);
    } finally {
      await restore(page, original);
    }
  },

  'WF-004': manual('same as CONV-015: needs Busy test agents and new WhatsApp messages'),
  'WF-005': manual('a login without workforce.view (agent) to check the menu and the direct URL'),

  'WF-006': async ({ page, ev }) => {
    await openApp(page, 'proton/my-status');
    const buttons = (await page.locator('button').allInnerTexts()).map(s => s.replace(/\s+/g, ' ').trim());
    for (const n of NAMED) expect(buttons.some(b => b.startsWith(n)), `status ${n} listed`).toBeTruthy();
    ev.add(`statuses offered: ${buttons.filter(b => NAMED.some(n => b.startsWith(n))).join(', ')}`);
    await ev.shot(page);
    ev.handOff('picking each status while a test message arrives (only Available should get it) needs WhatsApp traffic');
  },

  'WF-007': manual('a test agent on Break for 10 minutes and both notifications checked'),
  'WF-008': manual('a test agent on Break with 2 open cases for 1 hour'),
  'WF-009': manual('follow-up reminders over 5 minutes plus 1 hour with sound and desktop alerts'),
  'WF-010': manual('every WhatsApp-priority agent Busy and a new WhatsApp message'),

  'WF-011': async ({ page, ev }) => {
    await openApp(page, 'proton/workforce');
    await expect(page.getByText(/Availability history/).first()).toBeVisible();
    ev.add('Availability history column shown');
    await ev.shot(page);
    ev.handOff('a test agent must log in and out twice in a second window');
  },
});

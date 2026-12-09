// Tracker tab: SLA Policies. Read-only by default: the suite never creates or
// edits an SLA policy on prod (that changes live timers and alerts).
//
// With `--allow-config-roundtrip`, SLA-001 creates and edits a policy on an
// ORPHAN scope only: an inbox id the backend still lists but Chatwoot has
// deleted (proton: 4), so no conversation can ever use it. The tenant default
// and real inboxes are never written. The original row is put back in a
// finally and read back (there is no delete endpoint; writing the original
// values, all-null when there was no row, is the clean undo: null fields
// inherit the tenant default).
import type { Page } from '@playwright/test';
import { expect } from '../lib/fixtures';
import { Api } from '../lib/api';
import { FLAGS } from '../lib/env';
import { canon, getSla, getSlaDefault, orphanInbox, putSla, restoring } from '../lib/roundtrip';
import { manual, trackerModule, type Ctx } from '../lib/tracker';
import { bodyText, expectNoError, openApp, settle } from '../lib/ui';

/** The number input under one of the form's labels. */
function field(page: Page, label: string) {
  return page.locator('label').filter({ hasText: new RegExp(`^\\s*${label.replace(/[()]/g, '\\$&')}\\s*$`) }).locator('xpath=following-sibling::input[1]');
}

async function sla001RoundTrip({ page, api, ev }: Ctx): Promise<void> {
  const orphan = await orphanInbox(api);
  if (!orphan) return ev.blocked('no unused SLA scope: every inbox the page lists is a live Chatwoot inbox, and the tenant default must not be changed');
  const id = Number(orphan.inbox_id);
  const defBefore = await getSlaDefault(api);
  const original = await getSla(api, id);
  ev.add(`scope: inbox ${id} (${orphan.source === 'scratch' || /scratch inbox/.test(orphan.name ?? '') ? 'a [TEST] scratch API inbox made for this run: no agents, no conversations, deleted by the run cleanup' : 'kept by the backend, deleted in Chatwoot: no conversation can use it'})`);
  await restoring(ev, `SLA policy inbox ${id}`, { original, read: () => getSla(api, id), write: v => putSla(api, id, v) }, async () => {
    await putSla(api, id, { ...original, response_hours: 0.25, resolution_hours: 4 });
    let back = await getSla(api, id);
    expect([back.response_hours, back.resolution_hours], 'created: API read-back').toEqual([0.25, 4]);
    ev.add('created: first response 15 min (0.25 h), resolution 4 h (API read-back)');
    await putSla(api, id, { ...original, response_hours: 0.25, resolution_hours: 8 });
    back = await getSla(api, id);
    expect([back.response_hours, back.resolution_hours], 'edited: API read-back').toEqual([0.25, 8]);
    ev.add('edited: resolution 8 h (API read-back)');
    await openApp(page, 'proton/sla-policies');
    await page.reload({ waitUntil: 'domcontentloaded' });
    await settle(page);
    await expect(page.getByRole('heading', { name: 'SLA Policies' })).toBeVisible();
    const scope = page.locator('select', { has: page.locator('option', { hasText: 'Tenant default' }) }).first();
    await scope.selectOption(String(id));
    await settle(page);
    await expect(field(page, 'Response window (hours)'), 'response window on the page').toHaveValue('0.25');
    await expect(field(page, 'Resolution window (hours)'), 'resolution window on the page').toHaveValue('8');
    await ev.shot(page);
    ev.add(`after reload the page shows 0.25 h / 8 h for scope ${id}`);
  });
  expect(canon(await getSlaDefault(api)), 'tenant default untouched').toBe(canon(defBefore));
  ev.add('tenant default policy unchanged');
}

trackerModule('SLA Policies', {
  'SLA-001': FLAGS.allowConfigRoundtrip ? sla001RoundTrip : async ({ page, api, ev }) => {
    await openApp(page, 'proton/sla-policies');
    await expect(page.getByRole('heading', { name: 'SLA Policies' })).toBeVisible();
    await expect(page.getByText('Response window (hours)').first()).toBeVisible();
    await expect(page.getByText('Resolution window (hours)').first()).toBeVisible();
    await expectNoError(page);
    const p = Api.must(await api.be('/admin/sla-policy/default'), 'default policy');
    ev.add(`tenant default: response ${p.response_hours ?? p.response_window_hours ?? '?'} h, resolution ${p.resolution_hours ?? p.resolution_window_hours ?? '?'} h`);
    await ev.shot(page);
    ev.handOff('creating and editing a [TEST] policy changes live SLA timers on prod; do it by hand and restore');
  },

  'SLA-002': async ({ page, ev }) => {
    await openApp(page, 'proton/sla-policies');
    await expect(page.getByText('Scope').first()).toBeVisible();
    const text = await bodyText(page);
    const scope = text.slice(text.indexOf('Scope'), text.indexOf('Scope') + 200).replace(/\s+/g, ' ');
    ev.add(`scope section: ${scope}`);
    await ev.shot(page);
    ev.handOff('needs a new message from the test handset to watch the SLA timer appear');
  },

  'SLA-003': manual('waiting until the warning threshold on an unanswered conversation'),
  'SLA-004': manual('waiting past the breach time and checking the PIC test mailbox'),
  'SLA-005': manual('waiting past the Tier-2 threshold and checking the Tier-2 test mailbox'),
  'SLA-006': manual('a login without sla.manage (agent) to check the menu and the direct URL'),
});

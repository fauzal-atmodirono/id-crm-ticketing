// Tracker tab: Audit Log. Read-only by default.
//
// With `--allow-config-roundtrip`, AUD-001 makes three small admin changes
// itself and puts each back (lib/roundtrip.ts), then checks the audit API and
// the Audit Log page show them with actor, time and before/after:
// - a role change: grant one non-Chatwoot permission to a role NOBODY holds,
//   then revoke it (a [TEST] role cannot be created and removed: the backend
//   has no role delete);
// - an SLA policy change on the orphan inbox scope (deleted in Chatwoot);
// - a dealer email change (a [TEST] member added to the test dealer).
// Audit snapshots mask email addresses (first letter + domain), so the dealer
// entries are matched by target and time, not by the address.
import { expect, test } from '../lib/fixtures';
import { Api } from '../lib/api';
import { FLAGS } from '../lib/env';
import {
  auditSince,
  dealerEmailRoundTrip,
  getSla,
  listDealers,
  memberlessRole,
  orphanInbox,
  pickDealer,
  putSla,
  restoring,
  rolePerms,
  type AuditRow,
} from '../lib/roundtrip';
import { manual, trackerModule, type Ctx } from '../lib/tracker';
import { expectNoError, openApp, settle } from '../lib/ui';

const esc = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

async function aud001RoundTrips({ page, api, ev }: Ctx): Promise<void> {
  test.setTimeout(8 * 60_000);
  const start = Date.now();
  const me = await api.me();
  const checks: { event: string; target: string; expectAfter?: (r: AuditRow) => boolean }[] = [];
  const notDone: string[] = [];

  // 1. Role: grant + revoke on a role without members.
  const role = await memberlessRole(api);
  if (role) {
    const setPerms = async (want: string[]) => {
      const now = await rolePerms(api, role.id);
      for (const k of now.filter(k => !want.includes(k))) {
        Api.must(await api.be(`/authz/roles/${encodeURIComponent(role.id)}/permissions/${encodeURIComponent(k)}`, { method: 'DELETE' }), `revoke ${k}`);
      }
      for (const k of want.filter(k => !now.includes(k))) {
        Api.must(await api.be(`/authz/roles/${encodeURIComponent(role.id)}/permissions`, { method: 'POST', body: { permission_key: k } }), `grant ${k}`);
      }
    };
    await restoring(ev, `role ${role.id} permissions`, { original: role.original, read: () => rolePerms(api, role.id), write: setPerms }, async () => {
      Api.must(await api.be(`/authz/roles/${encodeURIComponent(role.id)}/permissions`, { method: 'POST', body: { permission_key: role.perm } }), `grant ${role.perm}`);
      expect(await rolePerms(api, role.id), 'role permissions read-back').toContain(role.perm);
      ev.add(`role "${role.name}" (no members): granted ${role.perm} (read back)`);
    });
    checks.push({ event: 'role_change', target: `role:${role.id}`, expectAfter: r => JSON.stringify(r.after ?? {}).includes(role.perm) });
  } else {
    // No member-less role: assign the suite's own test agent (an agent-role
    // login used only by these tests, E2E_TEST_AGENT_NAME, default
    // "devotech") one extra role it lacks, then unassign it. Only roles with
    // no Chatwoot-role mirror are used, so the agent's Chatwoot role is untouched.
    const agentName = process.env.E2E_TEST_AGENT_NAME ?? 'devotech';
    const cwAgents = (Api.must(await api.cw('agents'), 'agents') as any[]) ?? [];
    const tester = cwAgents.find(a => a.name === agentName && a.role === 'agent');
    const roles = (Api.must(await api.be('/authz/roles'), 'roles').roles ?? []) as any[];
    const members = async (id: string) =>
      ((Api.must(await api.be(`/authz/roles/${encodeURIComponent(id)}/users`), `role ${id} users`).chatwoot_user_ids ?? []) as any[]).map(Number);
    let pick: any = null;
    if (tester) for (const r of roles) {
      if (['administrator', 'agent'].includes(r.id)) continue;
      if (!(await members(r.id)).includes(Number(tester.id))) { pick = r; break; }
    }
    if (tester && pick) {
      const assign = (method: 'POST' | 'DELETE') => api.be(`/authz/roles/${encodeURIComponent(pick.id)}/assign`, { method, body: { chatwoot_user_id: Number(tester.id) } });
      const nativeBefore = tester.role;
      try {
        Api.must(await assign('POST'), `assign ${pick.id}`);
        expect(await members(pick.id), 'role members read-back').toContain(Number(tester.id));
        ev.add(`role "${pick.name}": test agent ${tester.id} assigned (read back)`);
      } finally {
        Api.must(await assign('DELETE'), `unassign ${pick.id}`);
        expect(await members(pick.id), 'assignment removed').not.toContain(Number(tester.id));
        const after = ((Api.must(await api.cw('agents'), 'agents') as any[]) ?? []).find(a => a.id === tester.id);
        expect(after?.role, 'test agent Chatwoot role unchanged').toBe(nativeBefore);
        ev.add(`role "${pick.name}": assignment removed (read back); Chatwoot role still ${nativeBefore}`);
      }
      checks.push({ event: 'role_change', target: `role:${pick.id}`, expectAfter: r => JSON.stringify(r.after ?? {}).includes(String(tester.id)) || JSON.stringify(r.before ?? {}).includes(String(tester.id)) });
    } else {
      notDone.push('role change: no role without members, and no extra role the test agent could be given and removed');
    }
  }

  // 2. SLA policy: resolution window on the orphan scope.
  const orphan = await orphanInbox(api);
  if (orphan) {
    const id = Number(orphan.inbox_id);
    const original = await getSla(api, id);
    const value = original.resolution_hours === 8 ? 9 : 8;
    await restoring(ev, `SLA policy inbox ${id}`, { original, read: () => getSla(api, id), write: v => putSla(api, id, v) }, async () => {
      await putSla(api, id, { ...original, resolution_hours: value });
      expect((await getSla(api, id)).resolution_hours, 'SLA read-back').toBe(value);
      ev.add(`SLA policy on unused inbox ${id}: resolution ${original.resolution_hours ?? 'unset'} -> ${value} h (read back)`);
    });
    checks.push({ event: 'sla_policy_change', target: `sla:inbox:${id}`, expectAfter: r => r.after?.resolution_hours === value });
  } else {
    notDone.push('SLA policy change: no unused SLA scope (the tenant default and live inboxes are never changed)');
  }

  // 3. Dealer email: a [TEST] member on the test dealer.
  const dealer = pickDealer(await listDealers(api));
  if (dealer) {
    await dealerEmailRoundTrip(api, ev, String(dealer.dealer), 'aud001');
    checks.push({ event: 'escalation_routing_change', target: `dealer:${dealer.dealer}` });
  } else {
    notDone.push('dealer email change: no dealer configured');
  }

  // API: each change and its restore, with who/what/when/before/after.
  for (const c of checks) {
    let rows: AuditRow[] = [];
    await expect
      .poll(async () => (rows = await auditSince(api, c.event, c.target, start)).length, { timeout: 30_000, message: `${c.event} ${c.target} entries` })
      .toBeGreaterThanOrEqual(2);
    const full = rows.filter(r => r.actor && r.at && r.before != null && r.after != null);
    expect(full.length, `${c.target}: change and restore both carry actor, time, before and after`).toBeGreaterThanOrEqual(2);
    if (c.expectAfter) expect(rows.some(c.expectAfter), `${c.target}: the change's after value is the test value`).toBeTruthy();
    const byMe = rows.filter(r => r.actor_user_id === me.id).length;
    const who = byMe ? 'the signed-in user' : rows[0].actor_user_id == null ? `service actor "${rows[0].actor}"` : `user ${rows[0].actor_user_id}`;
    ev.add(`audit API: ${rows.length} ${c.event} entries for ${c.target} since the start (change + restore), actor ${who}, with time and before/after`);
  }

  // Page: the newest rows show the same entries.
  await openApp(page, 'proton/audit-log');
  await expect(page.getByRole('heading', { name: 'Audit Log' })).toBeVisible();
  await settle(page);
  for (const c of checks) {
    const row = page.locator('tr', { hasText: new RegExp(`${esc(c.event)}\\s*·\\s*${esc(c.target)}`) }).first();
    await expect(row, `Audit Log page lists ${c.event} · ${c.target}`).toBeVisible({ timeout: 30_000 });
  }
  await ev.shot(page);
  ev.add(`Audit Log page lists ${checks.map(c => `${c.event} · ${c.target}`).join(', ')}`);
  if (notDone.length) ev.handOff(notDone.join('; '));
}

trackerModule('Audit Log', {
  'AUD-001': FLAGS.allowConfigRoundtrip ? aud001RoundTrips : async ({ page, api, ev }) => {
    await openApp(page, 'proton/audit-log');
    await expect(page.getByRole('heading', { name: 'Audit Log' })).toBeVisible();
    for (const col of ['Actor', 'Changes']) await expect(page.getByText(col, { exact: true }).first()).toBeVisible();
    await expectNoError(page);
    const rows = Api.must(await api.be('/admin/audit?limit=200'), 'audit').audit as any[];
    const full = rows.filter(r => r.actor && r.at && r.before != null && r.after != null);
    ev.add(`${rows.length} recent entries, ${full.length} with actor and before/after values`);
    const types = [...new Set(rows.map(r => r.event_type).filter(Boolean))];
    ev.add(`event types present: ${types.join(', ')}`);
    expect(full.length, 'entries carry who/what/when/before/after').toBeGreaterThan(0);
    await ev.shot(page);
    ev.handOff('the three admin changes (role, SLA policy, dealer email) are live configuration changes the suite must not make on prod');
  },

  'AUD-002': async ({ page, api, ev }) => {
    const all = Api.must(await api.be('/admin/audit?limit=200'), 'audit').audit as any[];
    const actor = all.find(r => r.actor_user_id)?.actor_user_id;
    if (actor) {
      const mine = Api.must(await api.be(`/admin/audit?limit=200&actor_user_id=${actor}`), 'by actor').audit as any[];
      expect(mine.every(r => r.actor_user_id === actor), 'only that user’s entries').toBeTruthy();
      ev.add(`actor ${actor}: ${mine.length} entries, all theirs`);
    }
    const type = all.find(r => r.event_type)?.event_type;
    expect(type, 'entries with an event type').toBeTruthy();
    const byType = Api.must(await api.be(`/admin/audit?limit=200&event_type=${type}`), 'by type').audit as any[];
    expect(byType.every(r => r.event_type === type)).toBeTruthy();
    expect(byType.length).toBeLessThanOrEqual(all.length);
    ev.add(`event_type ${type}: ${byType.length} of ${all.length}`);
    const today = new Date().toISOString().slice(0, 10);
    const fromToday = Api.must(await api.be(`/admin/audit?limit=200&from_ts=${today}`), 'from today').audit as any[];
    ev.add(`from ${today}: ${fromToday.length} entries`);
    await openApp(page, 'proton/audit-log');
    const select = page.locator('select', { has: page.locator('option', { hasText: 'Status change' }) }).first();
    await select.selectOption({ index: 1 });
    await page.getByRole('button', { name: 'Filter' }).click();
    await settle(page);
    await ev.shot(page);
  },

  'AUD-003': async ({ page, api, ev }) => {
    await openApp(page, 'proton/audit-log');
    await expect(page.getByRole('heading', { name: 'Audit Log' })).toBeVisible();
    const table = page.locator('table').first();
    await expect(table.getByRole('button', { name: /edit|delete|remove/i })).toHaveCount(0);
    for (const method of ['PUT', 'DELETE']) {
      const r = await api.be('/admin/audit/1', { method, body: method === 'PUT' ? {} : undefined });
      expect([404, 405], `${method} /admin/audit/1`).toContain(r.status);
      ev.add(`${method} -> ${r.status}`);
    }
    ev.add('no edit/delete controls on the page');
    await ev.shot(page);
  },

  'AUD-004': manual('a login without audit.view (agent) to check the menu and the direct URL'),
});

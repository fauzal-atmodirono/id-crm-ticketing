// Tracker tab: Roles & Permissions. Read-only by default: the suite never
// creates, edits, assigns or deletes a role on prod.
//
// ROLE-001 under `--allow-config-roundtrip` is a full round trip since FIX-83
// (PATCH and DELETE /authz/roles/{id}): a [TEST] role with no members is
// created, shown with Rename/Delete in the Roles UI (fork patch 0108), renamed,
// deleted, and proven gone. The built-in administrator role must refuse both
// (409) without changing. The finally block deletes the [TEST] role whatever
// failed, so prod never keeps it.
import { expect } from '../lib/fixtures';
import { Api } from '../lib/api';
import { FLAGS, KEY_PREFIX, TEST_PREFIX } from '../lib/env';
import { manual, trackerModule } from '../lib/tracker';
import { expectNoError, openApp, sidebarItem } from '../lib/ui';
import type { Ctx } from '../lib/tracker';

trackerModule('Roles & Permissions', {
  'ROLE-001': FLAGS.allowConfigRoundtrip
    ? role001RoundTrip
    : manual('creating a [TEST] role is a role change; run with --allow-config-roundtrip'),
  'ROLE-002': manual('assigning a role and logging in as that test agent in a second window'),
  'ROLE-003': manual('editing a role’s permissions and checking from the test agent’s login'),

  'ROLE-004': async ({ page, api, ev }) => {
    await openApp(page, 'proton/roles-permissions');
    await expect(page.getByRole('heading', { name: 'Roles & Permissions' })).toBeVisible();
    await expectNoError(page);
    const list = Api.must(await api.be('/authz/roles'), 'roles').roles as any[];
    const withChatwoot: any[] = [];
    for (const r of list) {
      const perms = Api.must(await api.be(`/authz/roles/${r.id}/permissions`), `role ${r.name} permissions`);
      const names: string[] = (perms.permissions ?? perms).map((p: any) => (typeof p === 'string' ? p : p.name ?? p.key));
      if (names.some(n => String(n).startsWith('chatwoot.'))) withChatwoot.push(r);
    }
    ev.add(`${list.length} roles; ${withChatwoot.length} with a chatwoot.* (Chatwoot access) permission`);
    expect(withChatwoot.map(r => r.name), 'no role ticks Chatwoot access').toEqual([]);
    await expect(sidebarItem(page, 'Settings'), 'admin still sees Settings').toBeVisible();
    ev.add('signed-in admin still sees Settings in the sidebar');
    await ev.shot(page);
  },

  'ROLE-005': manual('deleting a role and logging in again as its test agent'),
});

async function role001RoundTrip({ page, api, ev }: Ctx): Promise<void> {
  const id = `${KEY_PREFIX}role`;
  const name = `${TEST_PREFIX} role`;
  const renamed = `${TEST_PREFIX} role renamed`;
  const roleNames = async () =>
    (Api.must(await api.be('/authz/roles'), 'roles').roles as any[]).map(r => ({ id: r.id, name: r.name }));
  let created = false;
  try {
    Api.must(await api.be('/authz/roles', { method: 'POST', body: { id, name, description: 'E2E round trip' } }), 'create [TEST] role');
    created = true;
    expect((await roleNames()).find(r => r.id === id)?.name, 'created role listed').toBe(name);
    ev.add(`created [TEST] role ${id} (no members)`);

    await openApp(page, 'proton/roles-permissions');
    await expectNoError(page);
    await page.getByRole('button', { name }).first().click();
    await expect(page.getByRole('button', { name: 'Rename', exact: true }), 'Rename shown for a custom role').toBeVisible();
    await expect(page.getByRole('button', { name: 'Delete role', exact: true }), 'Delete shown for a custom role').toBeVisible();
    ev.add('Roles UI shows Rename and Delete role for the [TEST] role');
    await ev.shot(page);

    const r = Api.must(await api.be(`/authz/roles/${id}`, { method: 'PATCH', body: { name: renamed } }), 'rename [TEST] role');
    expect(r.role?.name ?? (await roleNames()).find(x => x.id === id)?.name, 'renamed').toBe(renamed);
    ev.add('renamed via PATCH /authz/roles/{id}');

    for (const method of ['PATCH', 'DELETE'] as const) {
      const res = await api.be('/authz/roles/administrator', method === 'PATCH' ? { method, body: { name: 'x' } } : { method });
      expect(res.status, `${method} administrator refused`).toBe(409);
    }
    expect((await roleNames()).find(x => x.id === 'administrator')?.name, 'administrator unchanged').toBe('Administrator');
    ev.add('built-in administrator: rename and delete both refused (409), unchanged');

    Api.must(await api.be(`/authz/roles/${id}`, { method: 'DELETE' }), 'delete [TEST] role');
    created = false;
    expect((await roleNames()).some(x => x.id === id), 'deleted role gone').toBe(false);
    ev.add('deleted via DELETE /authz/roles/{id}; no longer listed');
  } finally {
    if (created) await api.be(`/authz/roles/${id}`, { method: 'DELETE' });
  }
}

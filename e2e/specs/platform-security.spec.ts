// Tracker tab: Platform & security. Credentials, GCP console checks and long
// idle waits are manual by design.
import { expect } from '../lib/fixtures';
import { manual, trackerModule } from '../lib/tracker';
import { bodyText, openApp } from '../lib/ui';
import { Api } from '../lib/api';
import { agentProfileConfigured, attachShot, withAgent } from '../lib/agent';
import { TEST_PREFIX } from '../lib/env';
import { openContactPanel, openConversation } from '../lib/ui';
import type { Ctx } from '../lib/tracker';

// Display masks, as the backend (features/privacy/pii.py) and the fork
// (patch 0085 useProtonPiiMask.js) both render them.
const MASK = '•';
const maskPhone = (raw: string) => {
  const d = raw.replace(/\D/g, '');
  return `${raw.trim().startsWith('+') ? '+' : ''}${d.slice(0, 2)}${MASK.repeat(d.length - 6)}${d.slice(-4)}`;
};
const maskEmail = (raw: string) => `${raw[0]}${MASK.repeat(3)}${raw.slice(raw.indexOf('@'))}`;
const maskTail = (raw: string) => `${MASK.repeat(raw.length - 4)}${raw.slice(-4)}`;

/**
 * PLAT-005 with --agent-profile. Masking (PII_MASKING_ENABLED, for a caller
 * without pii.view) applies to BACKEND responses (Customer 360, RSA
 * incidents + export, case fields, AI activity) and, on the client, to
 * Chatwoot's conversation contact panel, contact list and PII-named custom
 * attributes (patch 0085/0088). The test agent holds cases.view but not
 * customer360.view / sla.manage / AI activity, so the surfaces it can reach
 * are: the case fields (GET /cases/<id>/fields) and the contact panel. The
 * same [TEST] record (fake +60009… phone, example.com e-mail, a fake ZZTEST
 * chassis) is read by the agent (must be masked) and the admin (must not).
 */
async function piiMaskedForAgent({ page, api, data, ev }: Pick<Ctx, 'page' | 'api' | 'data' | 'ev'>): Promise<void> {
  const admin = Api.must(await api.be('/authz/me/pii'), 'admin PII policy');
  ev.add(`admin PII policy: masking_enabled ${admin.masking_enabled}, masked ${admin.masked}`);
  expect(admin.masking_enabled, 'PII_MASKING_ENABLED is on (backend)').toBe(true);
  expect(admin.masked, 'admin (pii.view) is not masked').toBe(false);

  const contact = await data.testContact();
  const conv = await data.conversation([`${TEST_PREFIX} masking check`]);
  const chassis = `ZZTEST${String(Date.now()).slice(-11)}`; // 17 chars, fake
  const detail = `${TEST_PREFIX} call back on ${contact.phone}`;
  const put = await api.be(`/cases/${conv.id}/fields`, { method: 'PATCH', body: { fields: { case_detail: detail, vehicle_chassis: chassis } } });
  const caseFields = put.status !== 404;
  let adminFields: Record<string, any> = {};
  if (caseFields) {
    Api.must(put, 'admin writes [TEST] case fields');
    const got = Api.must(await api.be(`/cases/${conv.id}/fields`), 'admin reads case fields');
    adminFields = Object.fromEntries((got.fields as any[]).map(f => [f.name, f.value]));
    expect(adminFields.vehicle_chassis, 'admin sees the full chassis').toBe(chassis);
    expect(String(adminFields.case_detail), 'admin sees the full phone in case detail').toContain(contact.phone);
    ev.add('admin: case fields unmasked (chassis and phone in case detail shown in full)');
  } else {
    ev.add('case fields are off on this tenant (404): that surface was not checked');
  }

  await openConversation(page, conv.id);
  await openContactPanel(page);
  await expect.soft(page.getByText(contact.phone).first(), 'admin contact panel shows the full phone').toBeVisible();
  await attachShot(page, 'PLAT-005-admin-contact-panel.png');

  await withAgent(async agent => {
    const pii = Api.must(await agent.api.be('/authz/me/pii'), 'agent PII policy');
    const perms: string[] = Api.must(await agent.api.be('/authz/permissions'), 'agent permissions').permissions ?? [];
    ev.add(`agent ${agent.me.id} (role agent, ${perms.includes('pii.view') ? 'HAS' : 'no'} pii.view): masked ${pii.masked}`);
    expect(perms, 'the test agent has no pii.view').not.toContain('pii.view');
    expect(pii, 'GET /authz/me/pii as the agent').toEqual({ masking_enabled: true, masked: true });

    if (caseFields) {
      const r = await agent.api.be(`/cases/${conv.id}/fields`);
      expect(r.status, 'agent can read the [TEST] case fields (cases.view)').toBe(200);
      const f = Object.fromEntries((r.data.fields as any[]).map(x => [x.name, x.value]));
      expect(f.vehicle_chassis, 'chassis masked for the agent').toBe(maskTail(chassis));
      expect(String(f.case_detail), 'phone in case detail masked for the agent').toContain(maskPhone(contact.phone));
      expect(String(f.case_detail), 'raw phone not in the agent’s case detail').not.toContain(contact.phone);
      ev.add('agent: case fields masked server-side (chassis •••…last 4, phone +60•••••last 4)');
    }

    const c360 = await agent.api.be(`/admin/customer360/search?q=${encodeURIComponent(contact.phone)}`);
    if (c360.ok) {
      expect(JSON.stringify(c360.data), 'Customer 360 result masked for the agent').not.toContain(contact.phone);
      ev.add('agent: Customer 360 reachable and masked');
    } else {
      ev.add(`agent: Customer 360 not reachable (HTTP ${c360.status}, no customer360.view)`);
    }

    const clientFlag = await agent.page.evaluate(() => (window as any).__PROTON_PII_MASKING__ ?? null);
    ev.add(`client masking flag (window.__PROTON_PII_MASKING__): ${clientFlag}`);
    expect.soft(clientFlag, 'Rails passes PII_MASKING_ENABLED to the SPA (patch 0088)').toBe(true);
    await openConversation(agent.page, conv.id);
    await openContactPanel(agent.page);
    await expect.soft(agent.page.getByText(maskPhone(contact.phone)).first(), 'agent contact panel shows the masked phone').toBeVisible({ timeout: 20_000 });
    await expect.soft(agent.page.getByText(maskEmail(contact.email)).first(), 'agent contact panel shows the masked e-mail').toBeVisible();
    const text = (await agent.page.locator('body').innerText().catch(() => '')) || '';
    expect.soft(text.includes(contact.phone), 'raw phone nowhere on the agent’s conversation page').toBe(false);
    expect.soft(text.includes(contact.email), 'raw e-mail nowhere on the agent’s conversation page').toBe(false);
    ev.add('agent conversation contact panel checked for masked phone and e-mail');
    await ev.shot(agent.page);
  });
}

trackerModule('Platform & security', {
  'PLAT-001': manual('logging out and in with a test user’s password and receiving the reset email (the suite never types credentials)'),

  'PLAT-002': async ({ page, ev }) => {
    await openApp(page, 'profile/settings');
    const text = await bodyText(page);
    const shown = /two.factor|2FA|authenticator|multi.factor/i.test(text);
    ev.add(`two-factor option on Profile settings: ${shown ? 'visible' : 'not visible'}`);
    await ev.shot(page, { fullPage: true });
    expect(shown, 'two-factor option is visible').toBeTruthy();
    ev.handOff('turning it on needs an authenticator app and a fresh login with the code');
  },

  'PLAT-003': manual('changing a password is a credential action, and expiry needs 3 months'),

  'PLAT-004': async ({ page, ev }) => {
    await openApp(page, 'dashboard');
    const minutes = await page.evaluate(() => (window as any).__PROTON_IDLE_TIMEOUT_MINUTES__ ?? null);
    ev.add(`client idle timeout configured: ${minutes ?? 'not set'} min`);
    expect(Number(minutes), 'an idle timeout is configured').toBeGreaterThan(0);
    await ev.shot(page);
    ev.handOff(`staying idle ${minutes} min would sign this run out; check it by hand at the end`);
  },

  'PLAT-005': async ({ page, api, data, ev }) => {
    if (agentProfileConfigured()) return piiMaskedForAgent({ page, api, data, ev });
    const pii = await api.be('/authz/me/pii');
    ev.add(`signed-in admin PII policy: ${JSON.stringify(pii.data).slice(0, 120)}`);
    await openApp(page, 'contacts');
    await ev.shot(page);
    ev.handOff('masking shows only for a role without pii.view, which needs that user’s login');
  },

  'PLAT-006': manual('a test role scoped to one team and that user’s login'),
  'PLAT-007': manual('retention settings are server config (env and purge jobs), checked on the VM'),
  'PLAT-008': manual('GCP snapshot schedule and a restore to a test instance'),
  'PLAT-009': manual('GCP uptime checks and alert policies in Cloud Monitoring'),
});

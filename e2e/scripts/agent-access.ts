// Read-only access check from a lower-role login (tracker RBAC-003/004,
// AUD-004, ESC-007, RSA-004, SLA-006, WF-005, ALRT-003, C360 role rows):
// what the signed-in user's sidebar shows, their effective permissions, and
// what happens when they paste each admin page's URL. Nothing is saved.
//
//   E2E_PROFILE_DIR=<profile signed in as the agent> \
//     node --experimental-strip-types scripts/agent-access.ts
import fs from 'node:fs';
import path from 'node:path';
import { chromium, type Page } from '@playwright/test';
import { ACCOUNT_ID, BASE_URL, LOGIN_WAIT_MS, PROFILE_DIR, RESULTS_DIR } from '../lib/env.ts';

const OUT = path.join(RESULTS_DIR, 'agent-access');
fs.mkdirSync(OUT, { recursive: true });

const PAGES: [string, string][] = [
  ['AUD-004', 'proton/audit-log'],
  ['ESC-007', 'proton/escalation-routing'],
  ['RSA-004', 'proton/rsa-incidents'],
  ['SLA-006', 'proton/sla-policies'],
  ['WF-005', 'proton/workforce'],
  ['RBAC-004', 'proton/roles-permissions'],
  ['RBAC-004', 'proton/integrations'],
  ['RBAC-004', 'proton/ai-activity'],
  ['RBAC-004', 'proton/taxonomy'],
  ['RBAC-004', 'settings/general'],
  ['RBAC-004', 'settings/agents/list'],
  ['RBAC-004', 'settings/inboxes/list'],
  ['RBAC-004', 'settings/automation/list'],
  ['RBAC-004', 'reports/overview'],
  ['C360', 'proton/customer360'],
  ['agent-ok', 'proton/my-status'],
  ['agent-ok', 'proton/cases'],
  ['ALRT-003', 'proton/alert-preferences'],
];

async function be(page: Page, p: string): Promise<{ status: number; data: any }> {
  return page.evaluate(async (p) => {
    const raw = document.cookie.split('; ').find(c => c.startsWith('cw_d_session_info='));
    const info = raw ? JSON.parse(decodeURIComponent(raw.slice('cw_d_session_info='.length))) : {};
    const cfg = (window as any).__PROTON_CONFIG__ || {};
    const headers: Record<string, string> = {};
    if (cfg.backendKey) headers['x-api-key'] = cfg.backendKey;
    if (info['access-token']) {
      headers['x-chatwoot-access-token'] = info['access-token'];
      headers['x-chatwoot-client'] = info.client;
      headers['x-chatwoot-uid'] = info.uid;
    }
    const r = await fetch(`${cfg.backendUrl || ''}${p}`, { headers });
    let data: any = null;
    try { data = await r.json(); } catch { /* empty */ }
    return { status: r.status, data };
  }, p);
}

async function main(): Promise<void> {
  const context = await chromium.launchPersistentContext(PROFILE_DIR, { headless: false, viewport: null, args: ['--window-size=1500,950'] });
  const page = context.pages()[0] ?? (await context.newPage());
  const out: Record<string, unknown> = {};
  try {
    const app = (p: string) => `${BASE_URL}/app/accounts/${ACCOUNT_ID}/${p}`;
    await page.goto(app('dashboard'), { waitUntil: 'domcontentloaded' });
    await page.waitForFunction(() => !!(window as any).__PROTON_CONFIG__ && !location.pathname.includes('/login'), null, { timeout: LOGIN_WAIT_MS });
    await page.waitForTimeout(4_000);
    const perms = await be(page, '/authz/permissions');
    out.permissions = perms.data?.permissions ?? `HTTP ${perms.status}`;
    const nav = await page.locator('aside, nav').first().innerText().catch(() => '');
    out.sidebar = nav.split('\n').map(s => s.trim()).filter(s => s && !/^\d+$/.test(s));
    await page.screenshot({ path: path.join(OUT, '0-sidebar.png') });
    const rows: any[] = [];
    for (const [row, p] of PAGES) {
      await page.goto(app(p), { waitUntil: 'domcontentloaded' });
      await page.waitForTimeout(4_500);
      const finalPath = new URL(page.url()).pathname.replace(`/app/accounts/${ACCOUNT_ID}/`, '');
      const main = (await page.locator('main, #app').first().innerText().catch(() => '')).replace(/\s+/g, ' ');
      const denied = /not (authori[sz]ed|allowed)|permission|access denied|forbidden|403|don.t have access|no access/i.exec(main)?.[0];
      const heading = (await page.locator('h1, h2').first().innerText().catch(() => '')).trim().slice(0, 50);
      const editable = await page.locator('main input:not([disabled]), main select:not([disabled]), main button:has-text("Save"):not([disabled])').count();
      rows.push({ row, page: p, landedOn: finalPath, redirected: finalPath !== p, deniedText: denied ?? null, heading, enabledControls: editable });
      await page.screenshot({ path: path.join(OUT, `${p.replace(/\//g, '_')}.png`) });
    }
    out.pages = rows;
  } catch (e) {
    out.error = String(e).split('\n')[0];
  } finally {
    fs.writeFileSync(path.join(OUT, 'result.json'), JSON.stringify(out, null, 2));
    console.log(JSON.stringify(out, null, 2));
    await context.close();
  }
}

main();

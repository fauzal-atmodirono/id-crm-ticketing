// Live softphone call with mute, hold/resume and a transfer to a second agent
// (tracker VOICE-004). Two browsers, both already signed in:
//   agent A  = E2E_AGENT_PROFILE (answers, mutes, holds, transfers); the test
//              console (the caller) also runs here, with a recorded voice as mic
//   agent B  = the suite's main profile (receives the transfer, hangs up)
// Both are set Available for the call and put back afterwards. Nothing is
// typed into a password prompt; evidence never prints customer details.
//
//   E2E_AGENT_PROFILE=~/.cache/proton-e2e-softphone-profile \
//     node --experimental-strip-types scripts/hold-transfer-call.ts <caller.wav>
import fs from 'node:fs';
import path from 'node:path';
import { chromium, type BrowserContext, type Page } from '@playwright/test';
import { ACCOUNT_ID, BASE_URL, CONSOLE_URL, CONSOLE_WAIT_MS, LOGIN_WAIT_MS, PROFILE_DIR, RESULTS_DIR } from '../lib/env.ts';

const wav = process.argv[2];
const AGENT_PROFILE = (process.env.E2E_AGENT_PROFILE ?? '').replace(/^~(?=\/)/, process.env.HOME ?? '~');
if (!wav || !fs.existsSync(wav) || !AGENT_PROFILE) throw new Error('usage: E2E_AGENT_PROFILE=<dir> hold-transfer-call.ts <caller.wav>');
const OUT = path.join(RESULTS_DIR, 'hold-transfer');
fs.mkdirSync(OUT, { recursive: true });
const t0 = Date.now();
const log = (m: string) => console.log(`[hold-transfer +${((Date.now() - t0) / 1000).toFixed(1)}s] ${m}`);
const shot = (p: Page, n: string) => p.screenshot({ path: path.join(OUT, `${n}.png`) }).catch(() => undefined);

async function call(page: Page, target: 'cw' | 'be', method: string, p: string, body?: unknown): Promise<{ status: number; data: any }> {
  return page.evaluate(async ({ target, method, p, body }) => {
    const raw = document.cookie.split('; ').find(c => c.startsWith('cw_d_session_info='));
    const i = raw ? JSON.parse(decodeURIComponent(raw.slice('cw_d_session_info='.length))) : {};
    const cfg = (window as any).__PROTON_CONFIG__ || {};
    const h: Record<string, string> = { 'Content-Type': 'application/json' };
    let url = p;
    if (target === 'cw') { for (const k of ['access-token', 'client', 'uid', 'token-type', 'expiry']) if (i[k]) h[k] = i[k]; }
    else {
      url = `${cfg.backendUrl || ''}${p}`;
      if (cfg.backendKey) h['x-api-key'] = cfg.backendKey;
      h['x-chatwoot-access-token'] = i['access-token']; h['x-chatwoot-client'] = i.client; h['x-chatwoot-uid'] = i.uid;
    }
    const r = await fetch(url, { method, headers: h, body: body ? JSON.stringify(body) : undefined });
    let data: any = null;
    try { data = await r.json(); } catch { /* empty */ }
    return { status: r.status, data };
  }, { target, method, p, body });
}

async function signedInCrm(ctx: BrowserContext, who: string): Promise<Page> {
  const page = ctx.pages()[0] ?? (await ctx.newPage());
  await page.goto(`${BASE_URL}/app/accounts/${ACCOUNT_ID}/dashboard`, { waitUntil: 'domcontentloaded' });
  if (page.url().includes('/login')) log(`Waiting for you to sign in as ${who}…`);
  await page.waitForFunction(() => !!(window as any).__PROTON_CONFIG__ && !location.pathname.includes('/login') && document.cookie.includes('cw_d_session_info'), null, { timeout: LOGIN_WAIT_MS });
  return page;
}

async function goAvailable(page: Page): Promise<{ id: number; name: string; previous: string }> {
  const me = await call(page, 'cw', 'GET', '/api/v1/profile');
  const acct = (me.data?.accounts ?? []).find((a: any) => a.id === ACCOUNT_ID);
  const previous = acct?.availability ?? acct?.availability_status ?? 'offline';
  const list = await call(page, 'be', 'GET', '/routing/presence/statuses');
  const statuses: any[] = Array.isArray(list.data) ? list.data : (list.data?.statuses ?? []);
  const key = statuses.find(s => s.native === 'online' && !s.system_managed)?.key;
  if (key) await call(page, 'be', 'POST', '/routing/presence/status', { key });
  else await call(page, 'cw', 'POST', '/api/v1/profile/availability', { profile: { availability: 'online', account_id: ACCOUNT_ID } });
  for (let i = 0; i < 20; i++) {
    const agents = await call(page, 'cw', 'GET', `/api/v1/accounts/${ACCOUNT_ID}/agents`);
    const rows: any[] = Array.isArray(agents.data) ? agents.data : (agents.data?.payload ?? []);
    if (rows.find((a: any) => a.id === me.data?.id)?.availability_status === 'online') break;
    await page.waitForTimeout(3_000);
  }
  return { id: me.data?.id, name: me.data?.name, previous };
}

const panel = (p: Page, text: string) => p.locator('div.fixed.z-50').filter({ hasText: text });

async function main(): Promise<void> {
  const ctxA = await chromium.launchPersistentContext(AGENT_PROFILE, {
    headless: false, viewport: null, permissions: ['microphone'],
    args: ['--window-size=1400,900', '--autoplay-policy=no-user-gesture-required', '--use-fake-ui-for-media-stream',
      '--use-fake-device-for-media-stream', `--use-file-for-fake-audio-capture=${path.resolve(wav)}%noloop`],
  });
  const ctxB = await chromium.launchPersistentContext(PROFILE_DIR, {
    headless: false, viewport: null, permissions: ['microphone'],
    args: ['--window-size=1400,900', '--autoplay-policy=no-user-gesture-required', '--use-fake-ui-for-media-stream', '--use-fake-device-for-media-stream'],
  });
  const result: Record<string, unknown> = {};
  let a: Page | undefined, b: Page | undefined;
  let who: Record<string, { id: number; name: string; previous: string }> = {};
  try {
    a = await signedInCrm(ctxA, 'the AGENT (devotech) in the agent window');
    b = await signedInCrm(ctxB, 'YOUR admin account in the main window');
    who = { a: await goAvailable(a), b: await goAvailable(b) };
    result.agentA = who.a.name; result.agentB = who.b.name;
    log(`${who.a.name} and ${who.b.name} set Available; softphones register…`);
    await a.reload(); await b.reload();
    await a.waitForTimeout(10_000);

    const con = await ctxA.newPage();
    // A cached console page loads without its basic-auth sign-in and every
    // backend call then fails 401; clear the cache so the sign-in is asked for.
    const cdp = await ctxA.newCDPSession(con);
    await cdp.send('Network.clearBrowserCache');
    // Open the console ONCE and leave the sign-in prompt alone while it is up
    // (the navigation stays pending until you sign in). Retry only after a
    // navigation has actually ended in failure or the page loaded unsigned.
    let navPending = false, navFailed = false;
    const open = () => {
      navPending = true; navFailed = false;
      con.goto(CONSOLE_URL, { waitUntil: 'load', timeout: CONSOLE_WAIT_MS })
        .then(() => { navPending = false; }, () => { navPending = false; navFailed = true; });
    };
    open();
    const deadline = Date.now() + CONSOLE_WAIT_MS;
    const healthFailed = async () => /Health check failed/i.test((await con.locator('body').innerText().catch(() => '')) || '');
    const ready = async () => !navPending
      && (await con.getByRole('tab', { name: 'Chat' }).isVisible().catch(() => false)) && !(await healthFailed());
    log('sign in to the test console in the AGENT window if it asks');
    while (!(await ready())) {
      if (Date.now() > deadline) throw new Error('timed out waiting for the test console sign-in');
      await con.waitForTimeout(3_000);
      if (navPending || (await ready())) continue;
      // Loaded but not signed in: give the health check time, then retry once.
      await con.waitForTimeout(10_000);
      if (await ready()) break;
      if (navFailed || (await healthFailed())) {
        log('test console still not signed in; reopening it for the sign-in prompt');
        await cdp.send('Network.clearBrowserCache').catch(() => undefined);
        open();
      }
    }
    log('test console signed in (health check OK)');
    const callBtn = con.getByRole('button', { name: /Call support|Try again/ });
    for (let i = 0; i < 15 && !(await callBtn.isVisible().catch(() => false)); i++) {
      await con.getByRole('tab', { name: 'Phone' }).click(); await con.waitForTimeout(1_000);
    }
    const select = con.locator('select.persona__select');
    for (let i = 0; i < 30; i++) {
      const opts = await select.locator('option').allInnerTexts();
      const lab = opts.find(o => /^Ahmad/.test(o));
      if (lab) { await select.selectOption({ label: lab }); break; }
      await con.waitForTimeout(1_000);
    }
    const tCall = Date.now();
    await callBtn.click();
    await con.getByRole('button', { name: 'Hang up' }).waitFor({ timeout: 45_000 });
    log('caller connected; waiting for the AI handoff to ring the agents');

    // The queue rings every available agent; whoever's window rings first
    // takes the call (holder) and transfers it to the other one (receiver).
    const ringOf = (p: Page) => panel(p, 'Incoming call');
    let holder = a, receiver = b, hk: 'a' | 'b' = 'a', rk: 'a' | 'b' = 'b';
    const first = await Promise.race([
      ringOf(a).waitFor({ timeout: 120_000 }).then(() => 'a' as const),
      ringOf(b).waitFor({ timeout: 120_000 }).then(() => 'b' as const),
    ]);
    if (first === 'b') { holder = b; receiver = a; hk = 'b'; rk = 'a'; }
    result.ringAfterSecs = (Date.now() - tCall) / 1000;
    result.answeredBy = who[hk].name;
    await holder.bringToFront();
    await ringOf(holder).getByRole('button', { name: 'Accept' }).click();
    const onA = panel(holder, 'On call');
    await onA.waitFor({ timeout: 20_000 });
    log(`${who[hk].name} accepted`);
    await holder.waitForTimeout(2_000);
    await onA.getByRole('button', { name: 'Mute' }).click();
    await onA.getByRole('button', { name: 'Unmute' }).click({ timeout: 5_000 });
    await onA.getByRole('button', { name: 'Mute' }).waitFor({ timeout: 5_000 });
    result.mute = 'Mute -> Unmute -> Mute toggled';

    await onA.getByRole('button', { name: 'Hold', exact: true }).click();
    await onA.getByRole('button', { name: 'Resume' }).waitFor({ timeout: 10_000 });
    result.hold = 'Hold pressed; panel shows Resume';
    await shot(holder, '1-on-hold');
    await holder.waitForTimeout(6_000);
    await onA.getByRole('button', { name: 'Resume' }).click();
    await onA.getByRole('button', { name: 'Hold', exact: true }).waitFor({ timeout: 10_000 });
    result.resume = 'Resume pressed; panel shows Hold again';
    log('hold and resume OK; transferring');

    await onA.getByRole('button', { name: /^Transfer/ }).click();
    const radio = onA.locator(`input[type=radio][value="agent:${who[rk].id}"]`);
    await radio.or(onA.locator('select')).first().waitFor({ timeout: 10_000 });
    if (await radio.count()) await radio.check();
    else await onA.locator('select').last().selectOption(String(who[rk].id));
    await shot(holder, '2-transfer-picker');
    await onA.getByRole('button', { name: /Ring agent/ }).click();
    const ringB = panel(receiver, 'Incoming call');
    await receiver.bringToFront();
    await ringB.waitFor({ timeout: 60_000 });
    result.transferRang = (await ringB.innerText()).replace(/\+?\d[\d\s-]{6,}/g, '[phone]').split('\n').filter(Boolean).slice(0, 4).join(' | ');
    await shot(receiver, '3-transfer-ringing');
    await ringB.getByRole('button', { name: 'Accept' }).click();
    const onB = panel(receiver, 'On call');
    await onB.waitFor({ timeout: 20_000 });
    result.transferAccepted = `${who[rk].name} on call`;
    await receiver.waitForTimeout(3_000);
    await shot(receiver, '4-transferred-on-call');
    result.holderAfterTransfer = (await holder.locator('div.fixed.z-50').first().innerText().catch(() => 'panel closed')).split('\n').slice(0, 2).join(' | ');
    log('transfer accepted; hanging up from the second agent');
    await onB.getByRole('button', { name: 'Hang up' }).click();
    await con.getByRole('button', { name: /Call support/ }).waitFor({ timeout: 20_000 });
    result.callerEnded = true;
    result.totalSecs = (Date.now() - tCall) / 1000;
  } catch (e) {
    result.error = String(e).split('\n')[0];
    log(`FAILED: ${result.error}`);
    for (const [n, c] of [['A', ctxA], ['B', ctxB]] as const) for (const [i, p] of c.pages().entries()) await shot(p, `fail-${n}${i}`);
  } finally {
    for (const [k, p] of [['a', a], ['b', b]] as const) {
      // E2E_RESTORE_AVAILABILITY overrides a 'previous' state left behind by an interrupted run.
      const prev = process.env.E2E_RESTORE_AVAILABILITY || who[k]?.previous;
      if (p && prev && prev !== 'online') {
        const r = await call(p, 'cw', 'POST', '/api/v1/profile/availability', { profile: { availability: prev, account_id: ACCOUNT_ID } }).catch(() => ({ status: 0 }));
        log(`${who[k].name}: availability back to ${prev} (HTTP ${r.status})`);
      }
    }
    fs.writeFileSync(path.join(OUT, 'result.json'), JSON.stringify(result, null, 2));
    console.log(JSON.stringify(result, null, 2));
    await ctxA.close(); await ctxB.close();
  }
}

main();

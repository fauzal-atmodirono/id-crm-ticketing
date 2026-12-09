// Live softphone call, end to end (tracker VOICE-003 / VOICE-006):
//   test console Phone tab (caller, "Call as" a demo persona)
//   -> AI phone agent greets the caller
//   -> the caller says "I want to talk to a person" (a recorded clip played
//      as the browser's microphone)
//   -> the CRM softphone rings -> Accept -> Mute / Unmute
//   -> the conversation has the pre-filled handoff note -> Hang up.
//
//   node --experimental-strip-types scripts/softphone-call.ts <caller.wav> [persona regex]
//
// Same rules as the suite: you sign in, the script never types or stores a
// password. It reuses the suite's browser profile (the CRM session usually
// carries over); the test console's password prompt has to be answered again.
// Your availability is set to Online for the call and put back afterwards.
// Evidence never prints customer details; screenshots stay local.
import fs from 'node:fs';
import path from 'node:path';
import { chromium, type Page } from '@playwright/test';
import { ACCOUNT_ID, BASE_URL, CONSOLE_URL, LOGIN_WAIT_MS, CONSOLE_WAIT_MS, PROFILE_DIR, RESULTS_DIR } from '../lib/env.ts';

const wav = process.argv[2];
const persona = new RegExp(process.argv[3] ?? '^Ahmad');
if (!wav || !fs.existsSync(wav)) throw new Error('usage: softphone-call.ts <caller.wav> [persona regex]');
const OUT = path.join(RESULTS_DIR, 'softphone');
fs.mkdirSync(OUT, { recursive: true });

const t0 = Date.now();
const log = (msg: string) => console.log(`[softphone +${((Date.now() - t0) / 1000).toFixed(1)}s] ${msg}`);
const shot = (page: Page, name: string) => page.screenshot({ path: path.join(OUT, `${name}.png`) });

// Chatwoot REST from inside the signed-in page, with the session's own headers.
async function cw(page: Page, method: string, p: string, body?: unknown): Promise<{ status: number; data: any }> {
  return page.evaluate(async ({ method, p, body }) => {
    const raw = document.cookie.split('; ').find(c => c.startsWith('cw_d_session_info='));
    const info = raw ? JSON.parse(decodeURIComponent(raw.split('=').slice(1).join('='))) : {};
    const headers: Record<string, string> = { 'Content-Type': 'application/json' };
    for (const k of ['access-token', 'client', 'uid', 'token-type', 'expiry']) if (info[k]) headers[k] = info[k];
    const r = await fetch(p, { method, headers, body: body ? JSON.stringify(body) : undefined });
    let data: any = null;
    try { data = await r.json(); } catch { /* empty body */ }
    return { status: r.status, data };
  }, { method, p, body });
}

// Proton backend from inside the page, authenticated as the CRM SPA does it
// (same headers as lib/api.ts; tokens never leave the browser).
async function be(page: Page, method: string, p: string, body?: unknown): Promise<{ status: number; data: any }> {
  return page.evaluate(async ({ method, p, body }) => {
    const raw = document.cookie.split('; ').find(c => c.startsWith('cw_d_session_info='));
    const info = raw ? JSON.parse(decodeURIComponent(raw.slice('cw_d_session_info='.length))) : {};
    const cfg = (window as any).__PROTON_CONFIG__ || {};
    const headers: Record<string, string> = { 'Content-Type': 'application/json' };
    if (cfg.backendKey) headers['x-api-key'] = cfg.backendKey;
    if (info['access-token']) {
      headers['x-chatwoot-access-token'] = info['access-token'];
      headers['x-chatwoot-client'] = info.client;
      headers['x-chatwoot-uid'] = info.uid;
    }
    const r = await fetch(`${cfg.backendUrl || ''}${p}`, { method, headers, body: body ? JSON.stringify(body) : undefined });
    let data: any = null;
    try { data = await r.json(); } catch { /* empty body */ }
    return { status: r.status, data };
  }, { method, p, body });
}

async function main(): Promise<void> {
  const context = await chromium.launchPersistentContext(PROFILE_DIR, {
    headless: false,
    viewport: null,
    permissions: ['microphone'],
    args: [
      '--window-size=1500,950',
      '--autoplay-policy=no-user-gesture-required',
      '--use-fake-ui-for-media-stream',
      '--use-fake-device-for-media-stream',
      `--use-file-for-fake-audio-capture=${path.resolve(wav)}%noloop`,
    ],
  });
  const result: Record<string, unknown> = { persona: String(persona) };
  let crm: Page | undefined;
  let previous: string | undefined;
  try {
    crm = context.pages()[0] ?? (await context.newPage());
    await crm.goto(`${BASE_URL}/app/accounts/${ACCOUNT_ID}/dashboard`, { waitUntil: 'domcontentloaded' });
    if (crm.url().includes('/login')) log('Waiting for you to log in to the CRM in the browser window…');
    await crm.waitForFunction(() => !!(window as any).__PROTON_CONFIG__ && !location.pathname.includes('/login'), null, { timeout: LOGIN_WAIT_MS });

    const me = await cw(crm, 'GET', '/api/v1/profile');
    const acct = (me.data?.accounts ?? []).find((a: any) => a.id === ACCOUNT_ID);
    previous = acct?.availability ?? acct?.availability_status;
    result.agent = me.data?.name;
    result.previousAvailability = previous;
    // Go online the way the CRM's own status picker does (the fork keeps its
    // own status list; Offline is Chatwoot's native control, the rest go
    // through /routing/presence/status, which also sets Chatwoot's native
    // availability). Then wait until Chatwoot itself reports "online", which
    // is what the call fan-out reads.
    const list = await be(crm, 'GET', '/routing/presence/statuses');
    const statuses: any[] = Array.isArray(list.data) ? list.data : (list.data?.statuses ?? []);
    const onlineKey = statuses.find(st => st.native === 'online' && !st.system_managed)?.key;
    if (onlineKey) {
      const set = await be(crm, 'POST', '/routing/presence/status', { key: onlineKey });
      log(`signed in as ${me.data?.name}; status ${previous} -> ${onlineKey} (HTTP ${set.status})`);
    } else {
      const set = await cw(crm, 'POST', '/api/v1/profile/availability', { profile: { availability: 'online', account_id: ACCOUNT_ID } });
      log(`signed in as ${me.data?.name}; no custom statuses (HTTP ${list.status}); availability -> online (HTTP ${set.status})`);
    }
    let seen = 'unknown';
    for (let i = 0; i < 20; i++) {
      const agents = await cw(crm, 'GET', `/api/v1/accounts/${ACCOUNT_ID}/agents`);
      seen = (Array.isArray(agents.data) ? agents.data : []).find((a: any) => a.id === me.data?.id)?.availability_status ?? 'not listed';
      if (seen === 'online') break;
      await crm.waitForTimeout(3_000);
    }
    result.chatwootAvailabilityBeforeCall = seen;
    if (seen !== 'online') throw new Error(`Chatwoot reports this agent as "${seen}", not online: the call would not ring`);
    log('Chatwoot reports the agent online; softphone registers with Twilio…');
    await crm.waitForTimeout(8_000);

    const consolePage = await context.newPage();
    consolePage.on('framenavigated', f => { if (f === consolePage.mainFrame()) log(`console navigated: ${f.url().replace(BASE_URL, '')}`); });
    log('Test console opened: answer its password prompt in the browser (up to 10 min)…');
    // As the suite's global setup does: the navigation stays pending while the
    // native basic-auth prompt is up, so never await it; poll for the console's
    // own UI, and offer the prompt again after a cancel or a wrong password.
    let navFailed = false;
    const openConsole = () => {
      navFailed = false;
      consolePage.goto(CONSOLE_URL, { waitUntil: 'commit', timeout: CONSOLE_WAIT_MS }).catch(() => { navFailed = true; });
    };
    openConsole();
    const deadline = Date.now() + CONSOLE_WAIT_MS;
    while (!(await consolePage.getByRole('tab', { name: 'Chat' }).isVisible().catch(() => false))) {
      if (Date.now() > deadline) throw new Error('timed out waiting for the test console sign-in');
      await consolePage.waitForTimeout(2_000);
      const body = (await consolePage.locator('body').innerText().catch(() => '')) || '';
      if (navFailed || /401|Unauthorized|Authorization Required/i.test(body)) {
        log('test console sign-in was not accepted: showing the prompt again…');
        await consolePage.waitForTimeout(1_500);
        openConsole();
        await consolePage.waitForTimeout(3_000);
      }
    }
    // The tab bar renders before the app is ready to switch: click until the
    // Phone view (its "Call support" button) is really there.
    const callBtn = consolePage.getByRole('button', { name: /Call support|Try again/ });
    for (let i = 0; i < 15 && !(await callBtn.isVisible().catch(() => false)); i++) {
      await consolePage.getByRole('tab', { name: 'Phone' }).click();
      await consolePage.waitForTimeout(1_000);
      log(`Phone tab clicked: selected=${await consolePage.getByRole('tab', { name: 'Phone' }).getAttribute('aria-selected')}`);
    }
    await callBtn.waitFor({ timeout: 10_000 });
    const select = consolePage.locator('select.persona__select');
    let options: string[] = [];
    for (let i = 0; i < 30 && !options.some(o => persona.test(o)); i++) {
      options = await select.locator('option').allInnerTexts();
      if (!options.some(o => persona.test(o))) await consolePage.waitForTimeout(1_000);
    }
    const label = options.find(o => persona.test(o));
    if (!label) throw new Error(`no "Call as" persona matching ${persona}: ${options.join(' | ')}`);
    await select.selectOption({ label });
    result.callAs = label.replace(/\+?\d[\d\s-]{6,}/g, '[phone]');

    const tCall = Date.now();
    await consolePage.getByRole('button', { name: /Call support|Try again/ }).click();
    await consolePage.getByRole('button', { name: 'Hang up' }).waitFor({ timeout: 45_000 });
    result.connectedSecs = (Date.now() - tCall) / 1000;
    log(`caller connected in ${result.connectedSecs}s; the clip asks for a person at ~15 s`);
    await shot(consolePage, '1-caller-in-call');

    await crm.bringToFront();
    const panel = crm.locator('div.fixed.z-50').filter({ hasText: 'Incoming call' });
    await panel.waitFor({ timeout: 120_000 });
    result.ringAfterSecs = (Date.now() - tCall) / 1000;
    const panelText = (await panel.innerText()).replace(/\+?\d[\d\s-]{6,}/g, '[phone]');
    result.ringPanel = panelText.split('\n').filter(Boolean).slice(0, 4).join(' | ');
    log(`softphone rang after ${result.ringAfterSecs}s: ${result.ringPanel}`);
    await shot(crm, '2-softphone-ringing');

    await panel.getByRole('button', { name: 'Accept' }).click();
    const onCall = crm.locator('div.fixed.z-50').filter({ hasText: 'On call' });
    await onCall.waitFor({ timeout: 20_000 });
    result.accepted = true;
    log('accepted: On call');
    await crm.waitForTimeout(3_000);
    await onCall.getByRole('button', { name: 'Mute' }).click();
    await onCall.getByRole('button', { name: 'Unmute' }).waitFor({ timeout: 5_000 });
    await onCall.getByRole('button', { name: 'Unmute' }).click();
    await onCall.getByRole('button', { name: 'Mute' }).waitFor({ timeout: 5_000 });
    result.muteToggle = 'ok';
    await shot(crm, '3-on-call');

    const openConv = onCall.getByRole('button', { name: 'Open conversation' });
    if (await openConv.count()) {
      await openConv.click();
      await crm.waitForTimeout(4_000);
      result.conversationUrl = crm.url().replace(BASE_URL, '');
      const body = await crm.locator('body').innerText();
      result.handoffNote = /\[Handoff to human agent\]/.test(body);
      result.handoffNoteFields = ['Reason:', 'Summary:', 'Who:', 'Vehicle:', 'Dealer:'].filter(f => body.includes(f));
      await shot(crm, '4-conversation-handoff-note');
    } else {
      result.handoffNote = 'no "Open conversation" link on the softphone panel';
    }

    await crm.locator('div.fixed.z-50').getByRole('button', { name: 'Hang up' }).click();
    await consolePage.getByRole('button', { name: /Call support/ }).waitFor({ timeout: 20_000 });
    result.callerSawHangup = true;
    result.totalSecs = (Date.now() - tCall) / 1000;
    log('hung up from the softphone; the caller side ended too');
    await shot(consolePage, '5-caller-ended');
  } catch (e) {
    result.error = String(e).split('\n')[0];
    log(`FAILED: ${result.error}`);
    for (const [i, p] of context.pages().entries()) await shot(p, `fail-page${i}`).catch(() => undefined);
  } finally {
    if (crm && previous && previous !== 'online') {
      const back = await cw(crm, 'POST', '/api/v1/profile/availability', { profile: { availability: previous, account_id: ACCOUNT_ID } }).catch(() => ({ status: 0 }));
      log(`availability restored to ${previous} (HTTP ${back.status})`);
    }
    fs.writeFileSync(path.join(OUT, 'result.json'), JSON.stringify(result, null, 2));
    console.log(JSON.stringify(result, null, 2));
    await context.close();
  }
}

main();

// A second person: the optional TRUE-agent browser profile (`--agent-profile`).
//
// Rows that need someone other than the signed-in admin (a mention, an
// assignment notification, a status seen by a supervisor, data masked for a
// role without pii.view) open this profile in its own headed Chromium window,
// do their part as that agent, and close it again. Same rules as the main
// browser: the person running the suite signs in by hand, the suite never
// types a password, and every API call runs inside the agent's own page with
// the agent's own session (lib/api.ts), so no token reaches Node.
//
// Only a true agent is accepted: a profile signed in as an administrator (or
// as the same user as the main window) would make every "the other person
// sees X" check meaningless, so it fails the row instead.
//
// Note: just opening the window makes the agent PRESENT to Chatwoot, so with
// a stored availability of Online the agent can be offered phone handoffs
// while the window is open. Rows keep the window short-lived for that reason.
import { chromium, type Page } from '@playwright/test';
import { Api } from './api';
import { AGENT_PROFILE_DIR, ACCOUNT_ID, LOGIN_WAIT_MS, appUrl } from './env';
import { test } from './fixtures';

export interface AgentIdentity {
  id: number;
  name: string;
  /** Account role in Chatwoot ("agent" / "administrator"). */
  role: string;
  /** Stored Chatwoot availability for the account: online / busy / offline. */
  availability: string;
}

export interface AgentSession {
  /** The visible tab: drive the UI and take screenshots here. */
  page: Page;
  /** In-browser API as the agent (a separate parked tab, so UI navigation never races a call). */
  api: Api;
  me: AgentIdentity;
}

/** True when the run was started with `--agent-profile <dir>`. */
export const agentProfileConfigured = (): boolean => AGENT_PROFILE_DIR !== '';

/** The agent's identity, read fresh (never cached: availability changes). */
export async function agentIdentity(api: Api): Promise<AgentIdentity> {
  const p = Api.must(await api.cw('/api/v1/profile'), 'agent profile');
  const acct = (p.accounts ?? []).find((a: any) => a.id === ACCOUNT_ID) ?? {};
  return {
    id: p.id,
    name: p.name,
    role: acct.role ?? p.role ?? 'unknown',
    availability: acct.availability ?? acct.availability_status ?? p.availability_status ?? 'unknown',
  };
}

/**
 * The agent's own notification of `type` (conversation_mention,
 * conversation_assignment, …) about conversation `convId` (display id), or
 * undefined. Chatwoot creates notifications in a background job, so callers
 * poll this. The conversation is the notification's primary actor; older
 * Chatwoot used the message, which carries conversation_id instead.
 */
export async function agentNotification(api: Api, type: string, convId: number): Promise<any | undefined> {
  // Chatwoot v4 hides read and snoozed notifications unless asked; opening
  // the conversation in the agent window marks them read.
  const r = Api.must(await api.cw('notifications?page=1&includes[]=read&includes[]=snoozed'), 'agent notifications');
  const list: any[] = r.data?.payload ?? r.payload ?? [];
  return list.find(
    n =>
      n.notification_type === type &&
      (n.primary_actor?.id === convId || n.primary_actor?.display_id === convId || n.primary_actor?.conversation_id === convId),
  );
}

/** Why a notification may be missing: the agent's own e-mail/push switches for it. */
export async function agentNotificationSettings(api: Api, type: string): Promise<string> {
  const r = await api.cw('notification_settings');
  if (!r.ok) return `notification settings unreadable (HTTP ${r.status})`;
  const s = r.data ?? {};
  const on = (flags: unknown) => (Array.isArray(flags) ? (flags.some(f => String(f).endsWith(type)) ? 'on' : 'off') : 'unknown');
  return `agent's ${type} switches: e-mail ${on(s.selected_email_flags)}, push ${on(s.selected_push_flags)} (Chatwoot creates no notification when both are off)`;
}

/**
 * A second screenshot for a row (its key screen stays ev.shot). Attached to
 * the HTML report only, never written to results/screenshots or published.
 */
export async function attachShot(page: Page, name: string): Promise<void> {
  const body = await page.screenshot().catch(() => null);
  if (body) await test.info().attach(name, { body, contentType: 'image/png' });
}

async function waitSignedIn(page: Page): Promise<void> {
  const signedIn = (timeout: number) =>
    page.waitForFunction(
      () => !!(window as any).__PROTON_CONFIG__ && !location.pathname.includes('/login') && !!document.querySelector('aside'),
      null,
      { timeout },
    );
  try {
    await signedIn(30_000);
    return;
  } catch {
    /* not signed in yet: ask the person */
  }
  // Give the person the full login wait on top of the row's own budget.
  test.info().setTimeout(test.info().timeout + LOGIN_WAIT_MS);
  console.log(`\n${'='.repeat(78)}\n== AGENT WINDOW: sign in as the test AGENT (not the admin) in the second\n== Chromium window, including 2FA if asked. Waiting up to ${LOGIN_WAIT_MS / 60_000} minutes…\n${'='.repeat(78)}\n`);
  await signedIn(LOGIN_WAIT_MS);
  console.log('[e2e] agent window signed in');
}

/**
 * Launch the agent profile (headed), wait until it is signed in, check it is a
 * true agent, run `fn`, and always close the window.
 *
 * Callers check `agentProfileConfigured()` first and keep their old
 * (manual / hand-off) behaviour when no profile was given.
 */
export async function withAgent<T>(fn: (agent: AgentSession) => Promise<T>): Promise<T> {
  if (!AGENT_PROFILE_DIR) throw new Error('withAgent: no agent profile; run with `npm run e2e -- --agent-profile <dir>`');
  const context = await chromium.launchPersistentContext(AGENT_PROFILE_DIR, {
    headless: false,
    viewport: null,
    args: ['--window-size=1400,900'],
  });
  try {
    const page = context.pages()[0] ?? (await context.newPage());
    await page.goto(appUrl('dashboard'), { waitUntil: 'domcontentloaded' });
    await waitSignedIn(page);
    const apiPage = await context.newPage();
    await apiPage.goto(appUrl('dashboard'), { waitUntil: 'domcontentloaded' });
    const api = new Api(apiPage);
    await api.ready();
    await page.bringToFront();
    const me = await agentIdentity(api);
    if (me.role !== 'agent') {
      throw new Error(`the agent profile is signed in as user ${me.id} with role "${me.role}", not a true agent: sign that window in as the test agent`);
    }
    return await fn({ page, api, me });
  } finally {
    await context.close().catch(() => {});
  }
}

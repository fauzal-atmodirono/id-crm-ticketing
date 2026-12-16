// Config round trips on the LIVE tenant, behind `--allow-config-roundtrip`
// (FLAGS.allowConfigRoundtrip) and `--allow-ladder-dry-run`
// (FLAGS.allowLadderDryRun). Without those flags nothing here is called.
//
// The rules every round trip follows (production, the night before a demo):
// 1. read the current value through the API first and keep it;
// 2. change ONLY to a clearly [TEST]-tagged value carrying the run id (an
//    email devotech29+test-<run id>-<tag>@gmail.com: the tenant's routing
//    already points at the devotech29 test mailboxes), or a scope nothing live
//    uses (an orphan inbox id: listed by the backend, deleted in Chatwoot);
// 3. prove the save twice: API read-back, and the admin page after a reload;
// 4. put the original back in a `finally` and read it back. If that fails the
//    test fails, a banner names what to restore, and the original is written
//    to results/restore-<run id>-<what>.json (local and gitignored) so a person
//    can put it back by hand.
//
// Writes go through the same backend endpoints the admin pages use, with the
// signed-in person's session (lib/api.ts), so the audit trail names them.
import fs from 'node:fs';
import path from 'node:path';
import { Api } from './api';
import { INBOX, RESULTS_DIR, RUN_ID, TEST_PREFIX } from './env';
import type { Evidence } from './fixtures';
import type { TestData } from './data';
import { AUDIT_LABEL } from './data';

/** A run-scoped test address on the Devoteam test mailbox. */
export function testEmail(tag: string): string {
  return `devotech29+test-${RUN_ID}-${tag}@gmail.com`;
}

/** Stable JSON (sorted keys) so read-backs compare by value, not key order. */
export function canon(v: unknown): string {
  const norm = (x: any): any => {
    if (Array.isArray(x)) return x.map(norm);
    if (x && typeof x === 'object') return Object.fromEntries(Object.keys(x).sort().map(k => [k, norm(x[k])]));
    return x === undefined ? null : x;
  };
  return JSON.stringify(norm(v));
}

function restoreBanner(what: string, original: unknown, err: Error): void {
  const slug = what.replace(/[^a-z0-9]+/gi, '-').toLowerCase();
  const file = path.join(RESULTS_DIR, `restore-${RUN_ID}-${slug}.json`);
  try {
    fs.mkdirSync(RESULTS_DIR, { recursive: true });
    fs.writeFileSync(file, JSON.stringify(original, null, 2));
  } catch {
    /* the banner still names what to fix */
  }
  const lines = [
    `RESTORE FAILED (e2e run ${RUN_ID}): ${what}`,
    `${err.message.slice(0, 160)}`,
    `Put the original back by hand. It was saved to ${file}`,
  ];
  console.log(`\n${'!'.repeat(78)}\n${lines.map(l => `!! ${l}`).join('\n')}\n${'!'.repeat(78)}\n`);
}

/**
 * Run `body` (which changes the live value), then ALWAYS write `original`
 * back and read it back. A failed restore fails the test (after a banner);
 * otherwise `body`'s own outcome (pass, error or skip) is rethrown unchanged.
 */
export async function restoring<T>(
  ev: Evidence,
  what: string,
  o: { original: T; read: () => Promise<T>; write: (v: T) => Promise<unknown> },
  body: () => Promise<void>,
): Promise<void> {
  let bodyErr: unknown = null;
  try {
    await body();
  } catch (e) {
    bodyErr = e;
  }
  try {
    await o.write(o.original);
    const back = await o.read();
    if (canon(back) !== canon(o.original)) throw new Error(`${what}: read-back after the restore differs from the original`);
    ev.add(`${what}: original put back and read back unchanged`);
  } catch (e) {
    const err = e as Error;
    restoreBanner(what, o.original, err);
    const also = bodyErr ? ` (the test itself had failed first: ${String((bodyErr as Error).message ?? bodyErr).slice(0, 160)})` : '';
    throw new Error(`RESTORE FAILED for ${what}: ${err.message}${also}`);
  }
  if (bodyErr) throw bodyErr;
}

// ---- Orphan inbox: listed by the backend, deleted in Chatwoot ----------------

export interface KbInboxRow {
  inbox_id: number;
  name: string;
  assistant_id: string;
  assistant_name?: string;
  mode: string;
  source: string;
}

/**
 * An inbox id the backend still has a stored row for but Chatwoot no longer
 * has (proton: 4, the deleted email inbox). No conversation can ever be on
 * it, so an SLA policy or assistant mapping there changes nothing live.
 * Prefers 4; null when there is none.
 */
export async function orphanInbox(api: Api): Promise<KbInboxRow | null> {
  const kb = (Api.must(await api.be('/kb/inboxes'), 'kb inboxes').inboxes ?? []) as KbInboxRow[];
  const cw = (Api.must(await api.cw('inboxes'), 'chatwoot inboxes').payload ?? []) as any[];
  const live = new Set(cw.map(i => Number(i.id)));
  const orphans = kb.filter(r => !live.has(Number(r.inbox_id)));
  return orphans.find(r => Number(r.inbox_id) === 4) ?? orphans[0] ?? (await scratchInbox(api));
}

/**
 * No orphan left: make a throwaway Chatwoot API-channel inbox named
 * "[TEST] E2E <run id> scratch inbox" -- no agents, no webhook, no
 * conversations, so an SLA policy or assistant mapping on it changes nothing
 * live. One per run (cached); the run's cleanup sweep deletes it, which turns
 * any backend row left on it into a harmless orphan like the old inbox 4.
 */
let scratch: Promise<KbInboxRow | null> | null = null;
export function scratchInbox(api: Api): Promise<KbInboxRow | null> {
  scratch ??= (async () => {
    const name = `${TEST_PREFIX} scratch inbox`;
    const made = await api.cw('inboxes', { method: 'POST', body: { name, channel: { type: 'api', webhook_url: '' } } });
    const id = Number(made.data?.id);
    if (!made.ok || !id) return null;
    for (let i = 0; i < 10; i++) {
      const row = await kbInboxRow(api, id);
      if (row) return row;
      await new Promise(r => setTimeout(r, 1_500));
    }
    return { inbox_id: id, name, assistant_id: '', mode: '', source: 'scratch' } as KbInboxRow;
  })();
  return scratch;
}

export async function kbInboxRow(api: Api, inboxId: number): Promise<KbInboxRow | null> {
  const kb = (Api.must(await api.be('/kb/inboxes'), 'kb inboxes').inboxes ?? []) as KbInboxRow[];
  return kb.find(r => Number(r.inbox_id) === inboxId) ?? null;
}

// ---- SLA policy (per-inbox row) ---------------------------------------------

export const SLA_FIELDS = [
  'response_hours',
  'resolution_hours',
  'tier2_hours',
  'reminder_warning_minutes',
  'ack_minutes_by_channel_json',
  'pic_whatsapp',
  'engine_enabled',
] as const;
export type SlaValues = Record<(typeof SLA_FIELDS)[number], any>;

function slaPick(d: any): SlaValues {
  return Object.fromEntries(SLA_FIELDS.map(f => [f, d?.[f] ?? null])) as SlaValues;
}

export async function getSla(api: Api, inboxId: number): Promise<SlaValues> {
  return slaPick(Api.must(await api.be(`/admin/sla-policy/inbox/${inboxId}`), `SLA policy inbox ${inboxId}`));
}

/** PUT writes every field (nulls included), so this is a full replace. */
export async function putSla(api: Api, inboxId: number, v: SlaValues): Promise<SlaValues> {
  return slaPick(Api.must(await api.be(`/admin/sla-policy/inbox/${inboxId}`, { method: 'PUT', body: slaPick(v) }), `save SLA policy inbox ${inboxId}`));
}

export async function getSlaDefault(api: Api): Promise<SlaValues> {
  return slaPick(Api.must(await api.be('/admin/sla-policy/default'), 'SLA tenant default'));
}

// ---- Escalation routing: dealers and department PICs -------------------------

export interface DealerBody {
  emails: string[];
  cc_emails: string[];
  contacts: Record<string, string>;
  region: string;
}

/** The full record as a PUT body: the store does a bare set (no merge), so
 *  every field must be sent or it is wiped. */
export function dealerBody(d: any): DealerBody {
  return {
    emails: [...(d?.emails ?? [])],
    cc_emails: [...(d?.cc_emails ?? [])],
    contacts: { ...(d?.contacts ?? {}) },
    region: String(d?.region ?? ''),
  };
}

export async function listDealers(api: Api): Promise<any[]> {
  const d = Api.must(await api.be('/admin/escalation/dealers'), 'dealers');
  return (d.dealers ?? d) as any[];
}

export async function getDealer(api: Api, slug: string): Promise<DealerBody | null> {
  const d = (await listDealers(api)).find(x => String(x.dealer).toLowerCase() === slug.toLowerCase());
  return d ? dealerBody(d) : null;
}

export async function putDealer(api: Api, slug: string, body: DealerBody): Promise<void> {
  Api.must(await api.be(`/admin/escalation/dealers/${encodeURIComponent(slug)}`, { method: 'PUT', body }), `save dealer ${slug}`);
}

/** The dealer a round trip may touch: petaling_jaya (the demo/test dealer) if present. */
export function pickDealer(list: any[]): any | null {
  return list.find(d => d.dealer === 'petaling_jaya') ?? list[0] ?? null;
}

/**
 * Add a [TEST] member to a real dealer, prove it on the API and the Dealers
 * tab (via `proveUi`), then put the original record back. The extra member is
 * a Devoteam test mailbox, and the run never escalates to this dealer.
 */
export async function dealerEmailRoundTrip(
  api: Api,
  ev: Evidence,
  slug: string,
  tag: string,
  proveUi?: (email: string) => Promise<void>,
): Promise<{ email: string }> {
  const original = await getDealer(api, slug);
  if (!original) throw new Error(`dealer ${slug} not found`);
  const email = testEmail(tag);
  await restoring(
    ev,
    `dealer ${slug}`,
    { original, read: async () => (await getDealer(api, slug)) as DealerBody, write: v => putDealer(api, slug, v) },
    async () => {
      await putDealer(api, slug, { ...original, emails: [...original.emails, email] });
      const back = await getDealer(api, slug);
      if (!back?.emails.includes(email)) throw new Error(`dealer ${slug}: the [TEST] member is not in the API read-back`);
      ev.add(`dealer ${slug}: [TEST] member added, API read-back has ${back.emails.length} member(s) incl. the test address`);
      if (proveUi) await proveUi(email);
    },
  );
  return { email };
}

export interface PicBody {
  pic_name: string;
  pic_email: string;
  pic_whatsapp: string;
  cc_emails: string[];
  escalation_manager_email: string;
  escalation_manager_whatsapp: string;
}

export function picBody(p: any): PicBody {
  return {
    pic_name: String(p?.pic_name ?? ''),
    pic_email: String(p?.pic_email ?? ''),
    pic_whatsapp: String(p?.pic_whatsapp ?? ''),
    cc_emails: Array.isArray(p?.cc_emails) ? [...p.cc_emails] : [],
    escalation_manager_email: String(p?.escalation_manager_email ?? ''),
    escalation_manager_whatsapp: String(p?.escalation_manager_whatsapp ?? ''),
  };
}

export async function listPics(api: Api): Promise<any[]> {
  const p = Api.must(await api.be('/admin/escalation/pics'), 'pics');
  return (p.pics ?? p) as any[];
}

export async function getPic(api: Api, department: string): Promise<PicBody | null> {
  const p = (await listPics(api)).find(x => x.department === department);
  return p ? picBody(p) : null;
}

export async function putPic(api: Api, department: string, body: PicBody): Promise<void> {
  Api.must(await api.be(`/admin/escalation/pics/${encodeURIComponent(department)}`, { method: 'PUT', body }), `save PIC ${department}`);
}

const looksLikeEmail = (s: unknown) => typeof s === 'string' && /^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$/.test(s.trim());

/**
 * A department whose stored record re-saves cleanly (name + valid PIC email,
 * valid CC list), preferring one already on the Devoteam test mailbox.
 */
export function pickPic(list: any[]): any | null {
  const ok = list.filter(
    p =>
      p.pic_name &&
      looksLikeEmail(p.pic_email) &&
      (!Array.isArray(p.cc_emails) || p.cc_emails.every(looksLikeEmail)) &&
      (!p.escalation_manager_email || looksLikeEmail(p.escalation_manager_email)),
  );
  return ok.find(p => /devotech29/i.test(p.pic_email)) ?? ok[0] ?? null;
}

// ---- Roles (AUD-001 only) ----------------------------------------------------

const SYSTEM_ROLES = new Set(['administrator', 'agent']);

/**
 * A role nobody holds (not administrator/agent) and a non-Chatwoot permission
 * it lacks: granting and revoking that changes what no user can do, and never
 * touches the Chatwoot role mirror. Null when there is no such role.
 */
export async function memberlessRole(api: Api): Promise<{ id: string; name: string; perm: string; original: string[] } | null> {
  const roles = (Api.must(await api.be('/authz/roles'), 'roles').roles ?? []) as any[];
  const registry = ((Api.must(await api.be('/authz/permission-registry'), 'permission registry').permissions ?? []) as any[]).map(p => String(p.key ?? p));
  for (const r of roles) {
    if (SYSTEM_ROLES.has(r.id)) continue;
    const users = Api.must(await api.be(`/authz/roles/${encodeURIComponent(r.id)}/users`), `role ${r.id} users`).chatwoot_user_ids ?? [];
    if (users.length) continue;
    const original = await rolePerms(api, r.id);
    const perm = ['customer360.view', ...registry].find(k => !k.startsWith('chatwoot.') && registry.includes(k) && !original.includes(k));
    if (perm) return { id: r.id, name: r.name, perm, original };
  }
  return null;
}

export async function rolePerms(api: Api, roleId: string): Promise<string[]> {
  const p = Api.must(await api.be(`/authz/roles/${encodeURIComponent(roleId)}/permissions`), `role ${roleId} permissions`);
  return ((p.permissions ?? p) as any[]).map(x => (typeof x === 'string' ? x : x.key ?? x.name)).sort();
}

// ---- Audit trail ---------------------------------------------------------------

export interface AuditRow {
  at: string;
  actor: string;
  actor_name?: string;
  actor_user_id?: number | null;
  event_type: string;
  target: string;
  ticket_id?: string;
  before: any;
  after: any;
  recipients?: string[] | null;
}

/** Audit rows for one event type + target since `sinceMs` (2 min clock margin). */
export async function auditSince(api: Api, eventType: string, target: string, sinceMs: number): Promise<AuditRow[]> {
  const from = new Date(sinceMs - 120_000).toISOString();
  const q = `event_type=${encodeURIComponent(eventType)}&target=${encodeURIComponent(target)}&from_ts=${encodeURIComponent(from)}&limit=50`;
  return (Api.must(await api.be(`/admin/audit?${q}`), `audit ${eventType} ${target}`).audit ?? []) as AuditRow[];
}

// ---- Dealer ladder (ESC-011, dry run only) -------------------------------------

export const LADDER = {
  escalateLabel: 'escalate',
  notified: 'escalation_notified_at',
  step5: 'escalation_step5_sent_at',
  step6: 'escalation_step6_sent_at',
  counter: 'escalation_step',
} as const;

export async function ladderPolicy(api: Api): Promise<{ enabled: boolean; dryRun: boolean; scanSeconds: number }> {
  const l = Api.must(await api.be('/admin/escalation/ladder'), 'ladder policy');
  const eff = l.effective ?? {};
  return { enabled: eff.enabled === true, dryRun: eff.dry_run === true, scanSeconds: Number(eff.scan_interval_seconds ?? 300) };
}

export async function inFlight(api: Api): Promise<{ cases: any[]; error?: string }> {
  const r = Api.must(await api.be('/admin/escalation/ladder/in-flight'), 'ladder in-flight');
  return { cases: (r.cases ?? []) as any[], error: r.error };
}

/**
 * A [TEST] case already at rung 5 with step 1 sent 30 days ago, so the 48 h
 * unresolved rung (step 6) is due. Its own contact (deleted in cleanup) on the
 * API inbox.
 *
 * Order matters. `escalation_notified_at` is set when the conversation is
 * CREATED, and `escalate` + the dealer label are added after, in ONE call:
 * the agent's EM-7 fan-out skips a conversation that already carries the
 * stamp, so labelling it can never send a real step-1 escalation. (A
 * conversation_updated without `escalate` would clear the stamp, which is why
 * nothing else is written in between.)
 */
export async function createLadderCase(api: Api, data: TestData, dealer: string): Promise<{ convId: number; contactId: number }> {
  const c = await data.newContact('ladder case');
  const day = 24 * 3600_000;
  const attrs = {
    [LADDER.notified]: new Date(Date.now() - 30 * day).toISOString(),
    [LADDER.step5]: new Date(Date.now() - 29 * day).toISOString(),
    [LADDER.counter]: 5,
  };
  const conv = Api.must(
    await api.cw('conversations', {
      method: 'POST',
      body: { source_id: c.sourceId, inbox_id: INBOX.api, contact_id: c.id, status: 'open', custom_attributes: attrs },
    }),
    'create [TEST] ladder conversation',
  );
  const convId = Number(conv.id);
  const ca = Api.must(await api.cw(`conversations/${convId}`), 'read [TEST] ladder conversation').custom_attributes ?? {};
  if (!ca[LADDER.notified] || !ca[LADDER.step5]) {
    // Without the stamp, adding `escalate` could fire a real step-1 email:
    // stop here (the caller's finally still deletes the contact).
    throw Object.assign(new Error('the ladder stamps were not saved at creation; refusing to add the escalate label'), { convId, contactId: c.id });
  }
  Api.must(
    await api.cw(`conversations/${convId}/labels`, { method: 'POST', body: { labels: [AUDIT_LABEL, LADDER.escalateLabel, `dealer_${dealer}`] } }),
    'label [TEST] ladder conversation',
  );
  data.createdConversations.add(convId);
  return { convId, contactId: c.id };
}

/**
 * Take the [TEST] case out of the ladder for good and PROVE it: resolved, no
 * `escalate` / `dealer_*` label, no ladder stamps, gone from the in-flight
 * list, contact deleted. Throws (after a banner) if any of that is not true:
 * the ladder goes live after the run, and a leftover case would email real
 * dealer recipients.
 */
export async function cleanupLadderCase(api: Api, ev: Evidence, convId: number, contactId: number): Promise<void> {
  const problems: string[] = [];
  const step = async (what: string, fn: () => Promise<{ ok: boolean; status: number }>) => {
    try {
      const r = await fn();
      if (!r.ok && r.status !== 404) problems.push(`${what} -> HTTP ${r.status}`);
    } catch (e) {
      problems.push(`${what}: ${(e as Error).message.slice(0, 100)}`);
    }
  };
  await step('remove labels', () => api.cw(`conversations/${convId}/labels`, { method: 'POST', body: { labels: [AUDIT_LABEL] } }));
  await step('resolve', () => api.cw(`conversations/${convId}/toggle_status`, { method: 'POST', body: { status: 'resolved' } }));
  await step('clear attributes', () => api.cw(`conversations/${convId}/custom_attributes`, { method: 'POST', body: { custom_attributes: {} } }));
  // The agent reacts to the label removal with its own attribute write; let
  // it land, then clear once more so a late write cannot bring a stamp back.
  await api.page.waitForTimeout(5000);
  await step('clear attributes again', () => api.cw(`conversations/${convId}/custom_attributes`, { method: 'POST', body: { custom_attributes: {} } }));

  const conv = await api.cw(`conversations/${convId}`);
  if (conv.ok) {
    const labels: string[] = conv.data?.labels ?? [];
    const ca = conv.data?.custom_attributes ?? {};
    if (conv.data?.status !== 'resolved') problems.push(`status is ${conv.data?.status}`);
    if (labels.some(l => l === LADDER.escalateLabel || l.startsWith('dealer_'))) problems.push(`labels still ${labels.join(',')}`);
    if (ca[LADDER.notified] || ca[LADDER.step5] || ca[LADDER.counter]) problems.push('ladder attributes still set');
  }
  let listed = true;
  for (let i = 0; i < 6 && listed; i += 1) {
    const fl = await inFlight(api).catch(() => null);
    // An unreachable list ("error") proves nothing, so it counts as listed.
    listed = !fl || !!fl.error || fl.cases.some(c => String(c.conv_id) === String(convId));
    if (listed) await api.page.waitForTimeout(5000);
  }
  if (listed) problems.push('still in the in-flight list');
  if (!problems.length) {
    ev.add(`cleanup: case ${convId} resolved, escalate/dealer labels and ladder attributes removed, gone from the in-flight list`);
  }
  // Deleting the contact deletes the conversation with it (and the worker
  // sweep would too); done last so the checks above saw the real state.
  await step('delete contact', () => api.cw(`contacts/${contactId}`, { method: 'DELETE' }));
  if (problems.length) {
    const err = new Error(`ladder case ${convId} NOT cleaned up: ${problems.join('; ')}`);
    restoreBanner(`ladder case conversation ${convId} (resolve it, remove escalate and dealer_* labels, clear escalation_* attributes)`, { conversation: convId, contact: contactId }, err);
    throw err;
  }
}

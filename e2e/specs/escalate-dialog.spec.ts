// Extra test (no tracker row yet): the conversation header's Escalate button
// and dialog (fork patch 0110; backend features/chat/escalate_dialog_router.py;
// flags ESCALATE_DIALOG_ENABLED + ESCALATION_HTML_EMAIL_ENABLED). Runs only
// after the escalate-dialog deploy (docs/runbooks/proton-escalate-dialog-deploy.md).
//
//   npm run e2e -- specs/escalate-dialog.spec.ts                            # open, pick, Cancel
//   npm run e2e -- specs/escalate-dialog.spec.ts --allow-escalation-send    # and send one round
//
// Who signs in: your own Devoteam admin login in the main profile (it needs
// cases.manage). NEVER one of the four Proton staff accounts: the test reads
// the staff role's members (E2E_STAFF_ROLE, default proton_team) and fails
// when you are one of them, or when it cannot tell.
//
// Prod safety, on top of the suite's rules (lib/data.ts):
// - The case is a [TEST] conversation on the API inbox (1) with its own
//   [TEST] contact, deleted at the end (which deletes the case with it).
// - Without --allow-escalation-send nothing is sent: the dialog is opened, the
//   two targets are picked, and it is closed with Cancel; the API then proves
//   nobody was recorded as notified and no escalation audit row exists.
// - With it, ONE round emails exactly two targets: the test dealer
//   (E2E_ESCALATE_DEALER, default `testing` = label dealer_testing) and one
//   department (E2E_ESCALATE_DEPARTMENT, default: the first offered department
//   whose PIC and CC addresses are all on the test mailbox). Before sending,
//   every address either target routes to must match E2E_ESCALATION_TEST_MAILBOX
//   (default /devotech29/i), else the row is Blocked. With
//   ESCALATION_PRESENCE_CHECK_ENABLED on, the PIC leg can also mail that PIC's
//   ONLINE colleagues: run it at a quiet hour with Proton staff Offline.
// - The customer acknowledgement of an API-inbox case is a public message in
//   the [TEST] conversation itself (no external channel); the test checks it
//   carries no CRM link.
// - Cleanup removes every label (which re-arms the agent's escalation guard),
//   resolves, clears the attributes and deletes the contact; a failure prints a
//   banner naming the case.
import type { Locator, Page } from '@playwright/test';
import { Api } from '../lib/api';
import { incomingMedia, media } from '../lib/customer';
import { AUDIT_LABEL, type TestData } from '../lib/data';
import { BASE_URL, FLAGS, INBOX, RUN_ID, TEST_PREFIX } from '../lib/env';
import { expect, test, type Evidence } from '../lib/fixtures';
import { auditSince, listDealers, listPics } from '../lib/roundtrip';
import { openConversation } from '../lib/ui';

const DEALER = (process.env.E2E_ESCALATE_DEALER ?? 'testing').trim().toLowerCase().replace(/^dealer_/, '');
const DEPARTMENT = (process.env.E2E_ESCALATE_DEPARTMENT ?? '').trim().toLowerCase().replace(/^dept_/, '');
const TEST_MAILBOX = new RegExp(process.env.E2E_ESCALATION_TEST_MAILBOX ?? 'devotech29', 'i');
const STAFF_ROLE = process.env.E2E_STAFF_ROLE ?? 'proton_team';
const DISABLED = 'Escalate dialog is disabled (ESCALATE_DIALOG_ENABLED=false)';
const MESSAGE = `${TEST_PREFIX} please ignore: e2e test of the Escalate dialog`;

interface Target {
  key: string;
  name: string;
}

const reEscape = (s: string): string => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

/** Fail unless the signed-in user is provably NOT a Proton staff account. */
async function assertNotStaff(api: Api, ev: Evidence): Promise<void> {
  const me = await api.me();
  const r = await api.be(`/authz/roles/${encodeURIComponent(STAFF_ROLE)}/users`);
  if (!r.ok) {
    throw new Error(
      `cannot read the ${STAFF_ROLE} role's members (HTTP ${r.status}), so this cannot be proven not to be a Proton staff login: sign in with your own Devoteam admin login`,
    );
  }
  const ids = ((r.data?.chatwoot_user_ids ?? []) as unknown[]).map(Number);
  if (ids.includes(me.id)) {
    throw new Error(`signed in as a member of ${STAFF_ROLE} (a Proton staff account): this test never escalates as Proton staff`);
  }
  ev.add(`signed-in user ${me.id} is not in the ${STAFF_ROLE} role`);
}

/** GET /escalation/dialog/:id through the CRM origin, as the button does. */
async function dialogState(api: Api, ev: Evidence, convId: number): Promise<any> {
  const r = await api.be(`/escalation/dialog/${convId}`);
  if (typeof r.data === 'string' && r.data.trimStart().startsWith('<')) {
    throw new Error(`GET /escalation/dialog/${convId} -> HTTP ${r.status} HTML: Rails answered, the CRM vhost does not route /escalation/dialog/* to the backend`);
  }
  if (r.status === 404 && r.data?.detail === DISABLED) ev.blocked('ESCALATE_DIALOG_ENABLED is off on this tenant');
  if (r.status === 403) ev.blocked('this login lacks cases.manage, so the Escalate button stays hidden for it');
  return Api.must(r, `GET /escalation/dialog/${convId}`);
}

/** Every address is present and on the test mailbox (an empty list is not). */
function allTest(addresses: unknown[]): boolean {
  const list = addresses.filter((a): a is string => typeof a === 'string' && a.trim() !== '');
  return list.length > 0 && list.every(a => TEST_MAILBOX.test(a));
}

/** The dealer and department to escalate to; Blocked unless both mail only the test mailbox. */
async function pickTargets(api: Api, ev: Evidence, state: any): Promise<{ dept: Target; dealer: Target }> {
  const candidates = process.env.E2E_ESCALATE_DEALER ? [DEALER] : [DEALER, 'testing_dealer'];
  const offeredDealers = (state.dealers ?? []) as Target[];
  const dealer = candidates.map(k => offeredDealers.find(d => d.key === k)).find((d): d is Target => !!d);
  if (!dealer) ev.blocked(`the test dealer "${DEALER}" is not offered by the dialog (no dealer_${DEALER} with an email in Escalation Routing)`);
  const dealerKey = dealer.key;
  const rec = (await listDealers(api)).find(d => String(d.dealer).toLowerCase() === dealerKey);
  if (!allTest([...(rec?.emails ?? []), ...(rec?.cc_emails ?? [])])) {
    ev.blocked(`dealer "${dealerKey}" routes to an address outside the test mailbox (${TEST_MAILBOX}); refusing to email it`);
  }
  const pics = await listPics(api);
  const picMail = (key: string): unknown[] => {
    const p = pics.find(x => String(x.department).toLowerCase() === key);
    return p ? [p.pic_email, ...(p.cc_emails ?? [])] : [];
  };
  const offered = (state.departments ?? []) as Target[];
  const dept = DEPARTMENT ? offered.find(d => d.key === DEPARTMENT) : offered.find(d => allTest(picMail(d.key)));
  if (!dept) {
    ev.blocked(
      DEPARTMENT
        ? `department "${DEPARTMENT}" is not offered by the dialog`
        : `no offered department routes only to the test mailbox (${TEST_MAILBOX}); set E2E_ESCALATE_DEPARTMENT or fix Escalation Routing`,
    );
  }
  if (!allTest(picMail(dept.key))) ev.blocked(`department "${dept.key}" routes to an address outside the test mailbox; refusing to email it`);
  ev.add(`targets: department ${dept.key} and dealer ${dealerKey}, every routed address on the test mailbox`);
  return { dept, dealer };
}

/** A [TEST] case on the API inbox: its own contact, a customer line and a photo. */
async function newCase(api: Api, data: TestData, contact: { id: number; sourceId: string }): Promise<number> {
  let sourceId = contact.sourceId;
  if (!sourceId) {
    sourceId = Api.must(
      await api.cw(`contacts/${contact.id}/contact_inboxes`, { method: 'POST', body: { inbox_id: INBOX.api } }),
      'create contact inbox',
    ).source_id;
  }
  const conv = Api.must(
    await api.cw('conversations', { method: 'POST', body: { source_id: sourceId, inbox_id: INBOX.api, contact_id: contact.id, status: 'open' } }),
    'create [TEST] conversation',
  );
  const convId = Number(conv.id);
  data.createdConversations.add(convId);
  await data.incoming(convId, `${TEST_PREFIX} my engine warning light stays on after the service`);
  await incomingMedia(api, data, convId, media('photo'), { content: `${TEST_PREFIX} photo of the dashboard` });
  Api.must(await api.cw(`conversations/${convId}/labels`, { method: 'POST', body: { labels: [AUDIT_LABEL] } }), 'label [TEST] conversation');
  return convId;
}

/**
 * Take the case out for good: labels back to audit_test only (removing
 * `escalate` re-arms the agent's guard, which clears the escalation record),
 * resolved, attributes cleared twice (the agent's own clear can land late),
 * contact deleted (Chatwoot deletes the case with it). Throws after a banner
 * when any step failed.
 */
async function cleanup(api: Api, ev: Evidence, convId: number | null, contactId: number): Promise<void> {
  const problems: string[] = [];
  const step = async (what: string, fn: () => Promise<{ ok: boolean; status: number }>) => {
    try {
      const r = await fn();
      if (!r.ok && r.status !== 404) problems.push(`${what} -> HTTP ${r.status}`);
    } catch (e) {
      problems.push(`${what}: ${(e as Error).message.slice(0, 100)}`);
    }
  };
  if (convId) {
    await step('remove labels', () => api.cw(`conversations/${convId}/labels`, { method: 'POST', body: { labels: [AUDIT_LABEL] } }));
    await step('resolve', () => api.cw(`conversations/${convId}/toggle_status`, { method: 'POST', body: { status: 'resolved' } }));
    await step('clear attributes', () => api.cw(`conversations/${convId}/custom_attributes`, { method: 'POST', body: { custom_attributes: {} } }));
    await api.page.waitForTimeout(5000);
    await step('clear attributes again', () => api.cw(`conversations/${convId}/custom_attributes`, { method: 'POST', body: { custom_attributes: {} } }));
  }
  await step('delete contact', () => api.cw(`contacts/${contactId}`, { method: 'DELETE' }));
  if (problems.length) {
    console.log(
      `\n${'!'.repeat(78)}\n!! LEFTOVER (e2e run ${RUN_ID}): Escalate-dialog case ${convId ?? '?'} / contact ${contactId}: ${problems.join('; ')}\n!! remove its labels, resolve it and delete the [TEST] contact by hand\n${'!'.repeat(78)}\n`,
    );
    throw new Error(`Escalate-dialog case ${convId} not cleaned up: ${problems.join('; ')}`);
  }
  ev.add('cleanup: labels removed, case resolved, attributes cleared, [TEST] contact deleted');
}

const deptChip = (dialog: Locator, d: Target): Locator =>
  dialog.getByRole('button', { name: new RegExp(`^${reEscape(d.name)}( AI suggests)?( notified)?$`) });
const dealerRow = (dialog: Locator, d: Target): Locator =>
  dialog.getByRole('button', { name: new RegExp(`^${reEscape(d.name)}( Customer's dealer| Notified .*)?$`) });

/** Click the header button and return the open dialog. */
async function openDialog(page: Page, convId: number, adding: boolean): Promise<Locator> {
  const button = page.getByRole('button', { name: adding ? 'Escalated' : 'Escalate', exact: true });
  await expect(button, `header button "${adding ? 'Escalated' : 'Escalate'}"`).toBeVisible();
  await button.click();
  const title = adding ? `Add people to case #${convId}` : `Escalate case #${convId}`;
  const dialog = page.getByRole('dialog').filter({ hasText: title });
  await expect(dialog, `dialog "${title}" open`).toBeVisible();
  return dialog;
}

/** Make `chip` pressed (on) or not, clicking only when it is not already so. */
async function setPressed(chip: Locator, on: boolean, what: string): Promise<void> {
  if ((await chip.getAttribute('aria-pressed')) !== String(on)) await chip.click();
  await expect(chip, what).toHaveAttribute('aria-pressed', String(on));
}

/** Pick exactly `dept` and `dealer` (undoing the dialog's own first-round picks) and prove the summary says so. */
async function pickExactly(dialog: Locator, state: any, dept: Target, dealer: Target): Promise<void> {
  const suggested = ((state.departments ?? []) as Target[]).find(d => d.key === state.suggested_department && d.key !== dept.key);
  if (suggested) await setPressed(deptChip(dialog, suggested), false, `AI-suggested ${suggested.key} unpicked`);
  const own = ((state.dealers ?? []) as Target[]).find(d => d.key === state.customer_dealer && d.key !== dealer.key);
  if (own) await setPressed(dealerRow(dialog, own), false, `customer's dealer ${own.key} unpicked`);
  await setPressed(deptChip(dialog, dept), true, `department ${dept.key} picked`);
  // Narrow the dealer list first (a hidden pick stays picked, so the
  // unpicks above must come before this).
  await dialog.getByLabel('Dealer', { exact: true }).fill(dealer.name);
  await setPressed(dealerRow(dialog, dealer), true, `dealer ${dealer.key} picked`);
  // "Will be emailed now": exactly one PIC row and one dealer row, ours.
  await expect(dialog.getByText('PIC in Escalation Routing', { exact: true }), 'one department to email').toHaveCount(1);
  await expect(dialog.getByText('Dealer contacts in Escalation Routing', { exact: true }), 'one dealer to email').toHaveCount(1);
  await expect(dialog.getByText(`${dept.name} PIC`, { exact: true })).toBeVisible();
  await expect(dialog.getByText(`${dealer.name} dealer`, { exact: true })).toBeVisible();
}

async function messages(api: Api, convId: number): Promise<any[]> {
  return Api.must(await api.cw(`conversations/${convId}/messages`), 'list messages').payload ?? [];
}

test.describe('Escalate dialog', () => {
  test('ESC-X01 Escalate dialog: pick a department and a dealer, send once, reopen shows them as already notified', async ({ page, api, data, ev }) => {
    test.setTimeout(8 * 60_000);
    await assertNotStaff(api, ev);
    const contact = await data.newContact('escalate dialog');
    let convId: number | null = null;
    try {
      convId = await newCase(api, data, contact);
      const start = Date.now();
      const state = await dialogState(api, ev, convId);
      expect(state.first_escalation, 'a new case is a first escalation').toBe(true);
      expect(state.notified, 'nobody notified yet').toEqual([]);
      const { dept, dealer } = await pickTargets(api, ev, state);
      const photo = (state.attachments ?? []).length > 0;
      ev.add(`[TEST] case ${convId} on the API inbox; GET /escalation/dialog answered by the backend (${(state.departments ?? []).length} departments, ${(state.dealers ?? []).length} dealers, ${photo ? 'the photo offered' : 'NO attachment offered: ESCALATION_ATTACHMENT_BUDGET_BYTES is 0?'})`);

      await openConversation(page, convId);
      let dialog = await openDialog(page, convId, false);
      await expect(dialog.getByText(/also gets a short update that the case was escalated\./), 'customer update line on a first escalation').toBeVisible();
      if (photo) {
        await expect(dialog.getByRole('checkbox', { name: /^Attach the customer's photo/ }), 'photo ticked on a first escalation').toBeChecked();
      }
      await pickExactly(dialog, state, dept, dealer);
      await dialog.getByLabel('Message to the dealer and PIC').fill(MESSAGE);
      const send = dialog.getByRole('button', { name: 'Escalate', exact: true });
      await expect(send, 'Escalate enabled with two new targets').toBeEnabled();
      await ev.shot(page);

      if (!FLAGS.allowEscalationSend) {
        await dialog.getByRole('button', { name: 'Cancel', exact: true }).click();
        await expect(dialog, 'closed with Cancel').toBeHidden();
        const after = await dialogState(api, ev, convId);
        expect(after.notified, 'Cancel recorded nobody').toEqual([]);
        expect(await auditSince(api, 'escalation_notify', `case:${convId}`, start), 'Cancel sent nothing').toHaveLength(0);
        ev.add('dialog opened, department and dealer picked, Escalate enabled, closed with Cancel: nobody recorded, no escalation_notify row');
        ev.handOff('sending emails the test dealer and a department PIC; rerun with --allow-escalation-send, then check the test mailbox (HTML, [CASE-n], link, photo)');
      }

      await data.assertSendable(convId);
      const sentAt = Math.floor(Date.now() / 1000) - 5;
      await send.click();
      const alert = page.getByText(/^Escalation sent to .+\.$/).first();
      await expect(alert, 'success alert').toBeVisible({ timeout: 60_000 });
      const alertText = (await alert.innerText()).trim();
      expect(alertText, 'alert names the department PIC').toContain(`${dept.name} PIC`);
      expect(alertText, 'alert names the dealer').toContain(`${dealer.name} dealer`);
      await expect(dialog, 'dialog closes after a clean round').toBeHidden();
      await expect(page.getByRole('button', { name: 'Escalated', exact: true }), 'header button now reads Escalated').toBeVisible();
      ev.add(`sent: "${alertText}"; the header button reads "Escalated"`);

      // The round's private note, on the API and on the page.
      const noteStart = `Escalation email sent for case #${convId} to `;
      await expect
        .poll(async () => (await messages(api, convId as number)).filter(m => m.private && String(m.content ?? '').startsWith(noteStart)).length, {
          timeout: 30_000,
        })
        .toBe(1);
      const note = (await messages(api, convId)).find(m => m.private && String(m.content ?? '').startsWith(noteStart));
      const noteText = String(note.content);
      for (const part of [`${dept.name} PIC`, `${dealer.name} dealer`, `Message: "${MESSAGE}".`]) {
        expect(noteText, `private note has ${part}`).toContain(part);
      }
      if (photo) expect(noteText, 'private note says the photo went').toContain('Photo attached.');
      await openConversation(page, convId);
      await expect(page.getByText(noteStart, { exact: false }).first(), 'private note shown in the conversation').toBeVisible();
      ev.add(`private note: "${noteText.slice(0, 160)}"`);

      // The record and the labels the round wrote.
      const conv = Api.must(await api.cw(`conversations/${convId}`), 'read [TEST] case');
      const record = conv.custom_attributes?.escalation_notified_targets ?? {};
      expect(Object.keys(record).sort(), 'escalation_notified_targets').toEqual([`dealer:${dealer.key}`, `dept:${dept.key}`]);
      for (const label of ['escalate', `dept_${dept.key}`, `dealer_${dealer.key}`]) expect(conv.labels, `label ${label}`).toContain(label);
      ev.add(`record ${Object.keys(record).join(', ')}; labels escalate, dept_${dept.key}, dealer_${dealer.key}`);

      // The customer's acknowledgement: at most one public message in the
      // thread (none when the operator emptied ESCALATION_ACK_CHAT_TEMPLATE),
      // never a CRM link; and no failed-leg note.
      const all = await messages(api, convId);
      const out = all.filter(m => m.message_type === 1 && !m.private && Number(m.created_at) >= sentAt);
      expect(out.length, 'at most one acknowledgement to the customer').toBeLessThanOrEqual(1);
      for (const m of out) {
        const text = String(m.content ?? '');
        expect(text.includes(BASE_URL) || /\/app\/accounts\//.test(text), 'no CRM link in the customer acknowledgement').toBe(false);
      }
      expect(all.filter(m => m.private && /could not be delivered/.test(String(m.content ?? ''))), 'no failed-leg note').toHaveLength(0);
      ev.add(`the customer got ${out.length} in-thread acknowledgement(s), without a CRM link; no failed-leg note`);

      // Reopen: both are "Already notified", nothing new to send.
      dialog = await openDialog(page, convId, true);
      await expect(dialog.getByText(/Already notified, won.t be emailed again/i)).toBeVisible();
      await expect(dialog.getByText(`${dept.name} PIC`, { exact: true }), 'department under Already notified').toBeVisible();
      await expect(dialog.getByText(`${dealer.name} dealer`, { exact: true }), 'dealer under Already notified').toBeVisible();
      await expect(deptChip(dialog, dept), 'department chip locked').toBeDisabled();
      await expect(dealerRow(dialog, dealer), 'dealer row locked').toBeDisabled();
      await expect(dialog.getByRole('button', { name: /^Send to \d+ new$/ }), 'primary button disabled with nothing new').toBeDisabled();
      await ev.shot(page);
      await dialog.getByRole('button', { name: 'Cancel', exact: true }).click();
      await expect(dialog).toBeHidden();
      ev.add('reopened as "Add people to case": both under "Already notified", chips locked, "Send to 0 new" disabled');

      // No second round from the label echoes (ruling R25): one audit row per target.
      await page.waitForTimeout(15_000);
      const rows = await auditSince(api, 'escalation_notify', `case:${convId}`, start);
      expect(rows, 'exactly one escalation_notify row per target (no echo re-send)').toHaveLength(2);
      ev.add(`${rows.length} escalation_notify rows after the label echoes settled (one per target)`);
      ev.add('the emails themselves are checked by hand in the test mailbox (runbook rehearsal: HTML, [CASE-n], link, message box, photo)');
    } finally {
      await cleanup(api, ev, convId, contact.id);
    }
  });
});

// Acting as the CUSTOMER of a [TEST] conversation on the API inbox (1).
//
// Rows that used to need the WhatsApp test handset (a CSAT rating, voice
// notes / photos / videos) are driven here through the two doors a customer
// has into Chatwoot without a real channel:
// - incoming media: the account messages API with message_type "incoming",
//   which Chatwoot only allows on an API inbox, posted as multipart
//   `attachments[]` exactly like the API channel's own integrations do;
// - the CSAT rating: Chatwoot's public survey page /survey/responses/<uuid>
//   (the link a WhatsApp/email customer gets), opened in a separate, signed-out
//   browser context so it is the customer's view, not the agent's.
//
// Prod safety: everything lands in a conversation data.conversation() created
// on the API inbox for the run's [TEST] contact (audit_test label), uploaded
// file names start with the run's key prefix and the CSAT feedback starts with
// TEST_PREFIX. Deleting the [TEST] contact (the run sweep) deletes its
// conversations, their attachments and CSAT responses with it. No secret
// leaves the browser: the multipart upload runs inside the CRM tab with the
// signed-in session, like lib/api.ts.
import fs from 'node:fs';
import path from 'node:path';
import { expect, test, type Locator, type Page } from '@playwright/test';
import { Api } from './api';
import type { TestData } from './data';
import { ACCOUNT_ID, BASE_URL, E2E_ROOT, INBOX, KEY_PREFIX, TEST_PREFIX } from './env';
import type { Evidence } from './fixtures';
import { openApp } from './ui';

// ---- media fixtures (e2e/fixtures, each a few KB) ----------------------------

/**
 * voice.wav: 1.5 s mono 8 kHz PCM tone. photo.png: 320x240 drawing of a car.
 * clip.webm: 1.6 s 160x120 VP8 (Playwright's Chromium has no H.264 decoder,
 *   so an MP4 never loads there even though real Chrome plays it).
 */
export const MEDIA = {
  voice: { file: 'voice.wav', mimeType: 'audio/wav' },
  photo: { file: 'photo.png', mimeType: 'image/png' },
  video: { file: 'clip.webm', mimeType: 'video/webm' },
} as const;

export interface MediaFile {
  name: string;
  mimeType: string;
  buffer: Buffer;
}

/** A media fixture, named "<run key prefix>-<file>" so the upload carries the run id. */
export function media(kind: keyof typeof MEDIA): MediaFile {
  const m = MEDIA[kind];
  return { name: `${KEY_PREFIX}-${m.file}`, mimeType: m.mimeType, buffer: fs.readFileSync(path.join(E2E_ROOT, 'fixtures', m.file)) };
}

/** Extra screenshot for the HTML report (the row's own <ID>.png stays ev.shot's). */
export async function extraShot(page: Page, name: string): Promise<void> {
  await test.info().attach(name, { body: await page.screenshot(), contentType: 'image/png' });
}

/**
 * A customer (incoming) message carrying one file, on a conversation this run
 * created on the API inbox. Returns the created message (with attachments).
 */
export async function incomingMedia(api: Api, data: TestData, conversationId: number, file: MediaFile, opts: { content?: string; voice?: boolean } = {}): Promise<any> {
  if (!data.createdConversations.has(conversationId)) throw new Error(`refusing to post media into conversation ${conversationId}: not created by this run`);
  await api.ready();
  const r = await api.page.evaluate(
    async a => {
      const raw = document.cookie.split('; ').find(c => c.startsWith('cw_d_session_info='));
      let auth: Record<string, string> = {};
      try {
        auth = raw ? JSON.parse(decodeURIComponent(raw.slice('cw_d_session_info='.length))) : {};
      } catch {
        auth = {};
      }
      const headers: Record<string, string> = {};
      if (auth['access-token']) {
        headers['access-token'] = auth['access-token'];
        headers.client = auth.client;
        headers.uid = auth.uid;
      }
      const bin = atob(a.b64);
      const bytes = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
      const fd = new FormData();
      fd.append('message_type', 'incoming');
      if (a.content) fd.append('content', a.content);
      if (a.voice) fd.append('is_voice_message', 'true');
      fd.append('attachments[]', new Blob([bytes], { type: a.mimeType }), a.name);
      const res = await fetch(a.url, { method: 'POST', headers, body: fd });
      const text = await res.text();
      let body: any = text;
      try {
        body = text ? JSON.parse(text) : null;
      } catch {
        body = text.slice(0, 2000);
      }
      return { status: res.status, ok: res.ok, ms: 0, data: body };
    },
    {
      url: `/api/v1/accounts/${ACCOUNT_ID}/conversations/${conversationId}/messages`,
      b64: file.buffer.toString('base64'),
      name: file.name,
      mimeType: file.mimeType,
      content: opts.content ?? '',
      voice: !!opts.voice,
    },
  );
  return Api.must(r, `post incoming ${file.name}`);
}

// ---- media rendering in the conversation view ---------------------------------

const messageEl = (page: Page, id: number): Locator => page.locator(`#message${id}`);

/**
 * The voice note's <audio> (Chatwoot keeps it hidden behind its own player
 * chip) has a source and a real duration once its metadata loads; pressing the
 * chip's play button then advances it. Returns the evidence line.
 */
export async function expectAudioPlays(page: Page, messageId: number): Promise<string> {
  const msg = messageEl(page, messageId);
  await msg.scrollIntoViewIfNeeded();
  const audio = msg.locator('[data-bubble-name] audio').first();
  await expect(audio, `voice note ${messageId} has an <audio> element`).toBeAttached({ timeout: 30_000 });
  const state = () =>
    audio.evaluate((a: HTMLAudioElement) => ({
      src: a.currentSrc || a.querySelector('source')?.src || a.src || '',
      duration: a.duration,
      currentTime: a.currentTime,
      ended: a.ended,
      error: a.error?.code ?? 0,
    }));
  await expect
    .poll(async () => (await state()).duration, { timeout: 30_000, message: `voice note ${messageId}: audio metadata (duration) loads` })
    .toBeGreaterThan(0);
  const loaded = await state();
  expect(loaded.src, 'audio has a source').toBeTruthy();
  expect(loaded.error, 'audio has no media error').toBe(0);
  // The chip's first button is play/pause; fall back to play() if the chip
  // markup changed. Paused again right after so nothing keeps playing.
  const play = msg.locator('[data-bubble-name] button').first();
  await play.click({ timeout: 5_000 }).catch(() => {});
  let played = await expect
    .poll(async () => {
      const s = await state();
      return s.currentTime > 0 || s.ended;
    }, { timeout: 8_000 })
    .toBeTruthy()
    .then(() => true, () => false);
  if (!played) {
    await audio.evaluate((a: HTMLAudioElement) => a.play().catch(() => {}));
    await page.waitForTimeout(1500);
    const s = await state();
    played = s.currentTime > 0 || s.ended;
  }
  const after = await state();
  await audio.evaluate((a: HTMLAudioElement) => a.pause());
  return `voice note ${messageId}: <audio> with a source, duration ${loaded.duration.toFixed(2)} s, ${played ? `played (to ${after.currentTime.toFixed(2)} s${after.ended ? ', ended' : ''})` : 'did not advance when played'}`;
}

/** The video bubble's <video> has a source and its metadata loads (readyState >= 1). */
export async function expectVideoLoads(page: Page, messageId: number): Promise<string> {
  const msg = messageEl(page, messageId);
  await msg.scrollIntoViewIfNeeded();
  const video = msg.locator('[data-bubble-name] video').first();
  await expect(video, `video ${messageId} has a <video> element`).toBeVisible({ timeout: 30_000 });
  const state = () =>
    video.evaluate((v: HTMLVideoElement) => ({
      src: v.currentSrc || v.src || '',
      readyState: v.readyState,
      duration: v.duration,
      width: v.videoWidth,
      error: v.error?.code ?? 0,
    }));
  await expect.poll(async () => (await state()).readyState, { timeout: 30_000, message: `video ${messageId}: metadata loads (readyState >= 1)` }).toBeGreaterThanOrEqual(1);
  const s = await state();
  expect(s.src, 'video has a source').toBeTruthy();
  expect(s.error, 'video has no media error').toBe(0);
  return `video ${messageId}: <video> with a source, readyState ${s.readyState}, ${Number.isFinite(s.duration) ? `${s.duration.toFixed(2)} s` : 'duration unknown'}, ${s.width} px wide`;
}

/**
 * The image in a message renders (naturalWidth > 0), and clicking it opens
 * Chatwoot's gallery with the same image loaded. The gallery is closed again
 * unless keepOpen (then the caller screenshots and closes it).
 */
export async function expectImageOpensInGallery(page: Page, messageId: number, opts: { keepOpen?: boolean } = {}): Promise<string> {
  const msg = messageEl(page, messageId);
  await msg.scrollIntoViewIfNeeded();
  // Inside the bubble: an outgoing message's avatar is an <img> too.
  const img = msg.locator('[data-bubble-name] img[src]').filter({ visible: true }).first();
  await expect(img, `image in message ${messageId} shown`).toBeVisible({ timeout: 30_000 });
  await expect
    .poll(() => img.evaluate((i: HTMLImageElement) => (i.complete ? i.naturalWidth : 0)), { timeout: 30_000, message: `image in message ${messageId} loaded` })
    .toBeGreaterThan(0);
  const { src, w, h } = await img.evaluate((i: HTMLImageElement) => ({ src: i.src, w: i.naturalWidth, h: i.naturalHeight }));
  await img.click();
  // The gallery is teleported to <body>: the same image, outside any message.
  const inGallery = () =>
    page.evaluate(
      s =>
        Array.from(document.querySelectorAll('img')).filter(
          i => i.src === s && !i.closest('[id^="message"]') && i.getClientRects().length > 0 && i.complete && i.naturalWidth > 0,
        ).length,
      src,
    );
  await expect.poll(inGallery, { timeout: 20_000, message: `message ${messageId}: the image opens in the gallery preview` }).toBeGreaterThan(0);
  if (!opts.keepOpen) await closeGallery(page);
  return `image ${messageId} renders (${w}x${h}) and opens in the gallery preview`;
}

/**
 * Close Chatwoot's image gallery if it is open. It is found by its header's
 * zoom buttons (only the image gallery has them), so nothing else on the page
 * (a label chip, a filter) is ever clicked by mistake.
 */
export async function closeGallery(page: Page): Promise<void> {
  const header = page.locator('header').filter({ has: page.locator('.i-lucide-zoom-in') }).filter({ visible: true });
  if (!(await header.count())) return;
  await page.keyboard.press('Escape');
  if (await expect(header).toHaveCount(0, { timeout: 3_000 }).then(() => true, () => false)) return;
  await header.first().locator('button:has(.i-lucide-x)').first().click();
  await expect(header, 'gallery closed').toHaveCount(0, { timeout: 5_000 });
}

// ---- CSAT as the customer ---------------------------------------------------------

export interface RatedConversation {
  conversationId: number;
  uuid: string;
  surveyMessageId: number;
  /** The [TEST] feedback text, or '' when the survey page offered no feedback box. */
  feedback: string;
  displayType: string;
  /** The csat_survey_responses record (API shape). */
  response: any;
}

const sleep = (ms: number) => new Promise(r => setTimeout(r, ms));

/**
 * The CSAT survey response of one conversation, from the account's
 * csat_survey_responses list (the API has no conversation filter, so the
 * inbox and the last few hours are listed newest first and matched here).
 */
export async function csatResponseFor(api: Api, conversationId: number): Promise<any | null> {
  const now = Math.floor(Date.now() / 1000);
  for (let p = 1; p <= 4; p++) {
    const q = `inbox_id=${INBOX.api}&since=${now - 6 * 3600}&until=${now + 3600}&sort=-created_at&page=${p}`;
    const list = Api.must(await api.cw(`csat_survey_responses?${q}`), 'list CSAT responses');
    const rows: any[] = Array.isArray(list) ? list : (list?.payload ?? []);
    const hit = rows.find(r => Number(r.conversation_id) === conversationId);
    if (hit) return hit;
    if (rows.length < 25) break;
  }
  return null;
}

/**
 * On the public survey page, as the customer: pick the given rating (emoji
 * or star display), then type the feedback and submit it if the feedback box
 * is offered. Each step is the page's own PUT to /public/api/v1/csat_survey.
 */
async function rateOnSurveyPage(p: Page, uuid: string, rating: number, feedback: string): Promise<{ displayType: string; feedbackGiven: boolean }> {
  const saved = () => p.waitForResponse(r => r.url().includes(`/public/api/v1/csat_survey/${uuid}`) && r.request().method() === 'PUT', { timeout: 30_000 });
  await p.goto(`${BASE_URL}/survey/responses/${uuid}`, { waitUntil: 'domcontentloaded' });
  const star = p.locator(`button[aria-label="Star ${rating}"]`);
  const emoji = p.locator('button.emoji-button');
  await expect(star.or(emoji.first()), 'survey page shows the rating buttons (not already rated, no error)').toBeVisible({ timeout: 30_000 });
  let displayType: string;
  let put = saved();
  if (await star.isVisible()) {
    displayType = 'star';
    await star.click();
  } else {
    displayType = 'emoji';
    await expect(emoji, 'five emoji rating buttons').toHaveCount(5);
    // Chatwoot's CSAT_RATINGS run 1..5 left to right; 5 is the 😍 "Excellent".
    const byEmoji = emoji.filter({ hasText: '😍' });
    await ((rating === 5 && (await byEmoji.count())) ? byEmoji.first() : emoji.nth(rating - 1)).click();
  }
  expect((await put).ok(), 'rating saved by the survey page').toBe(true);
  const box = p.locator('textarea').filter({ visible: true }).first();
  if (await box.isVisible({ timeout: 10_000 }).catch(() => false)) {
    await box.fill(feedback);
    put = saved();
    // The feedback form's only button follows its textarea ("Submit feedback",
    // localised by the inbox's locale).
    await box.locator('xpath=following::button[1]').click();
    expect((await put).ok(), 'feedback saved by the survey page').toBe(true);
    await expect(p.locator('textarea').filter({ visible: true }), 'feedback form closes after submit').toHaveCount(0, { timeout: 15_000 });
    return { displayType, feedbackGiven: true };
  }
  return { displayType, feedbackGiven: false };
}

/**
 * A fresh [TEST] conversation on the API inbox, resolved so Chatwoot posts its
 * CSAT survey, then rated 5 with "[TEST] E2E <run id> csat <id>" feedback by
 * the customer on the public survey page, in a signed-out browser context.
 * Proven through the API (the csat_survey_responses record). Self-contained,
 * so any row can call it regardless of test order.
 */
export async function ratedTestConversation(ctx: { page: Page; api: Api; data: TestData; ev: Evidence }): Promise<RatedConversation> {
  const { page, api, data, ev } = ctx;
  const inbox = Api.must(await api.cw(`inboxes/${INBOX.api}`), 'API inbox');
  if (!inbox.csat_survey_enabled) ev.blocked(`CSAT survey is not enabled on the API inbox (${INBOX.api}), so resolving posts no survey`);

  const conv = await data.conversation([`${TEST_PREFIX} thanks, all sorted`]);
  Api.must(await api.cw(`conversations/${conv.id}/toggle_status`, { method: 'POST', body: { status: 'resolved' } }), 'resolve');
  // Other automatic messages (the agent service's lifecycle) may arrive on
  // resolve too; only Chatwoot's input_csat survey matters here.
  let survey: any = null;
  await expect
    .poll(
      async () => {
        const list = Api.must(await api.cw(`conversations/${conv.id}/messages`), 'list messages').payload ?? [];
        survey = (list as any[]).find(m => m.content_type === 'input_csat') ?? null;
        return !!survey;
      },
      { timeout: 60_000, message: 'resolving posts the CSAT survey message' },
    )
    .toBeTruthy();
  const uuid = String(Api.must(await api.cw(`conversations/${conv.id}`), 'conversation').uuid ?? '');
  expect(uuid, 'conversation uuid (the survey link id)').toMatch(/^[0-9a-f-]{20,}$/i);

  const wanted = `${TEST_PREFIX} csat ${conv.id}`;
  // The customer has no CRM session: a separate browser context, if the
  // shared browser allows one, else a plain tab (the survey page is public
  // and does not use the agent session either way).
  const browser = page.context().browser();
  const own = browser ? await browser.newContext().catch(() => null) : null;
  const customer = own ? await own.newPage() : await page.context().newPage();
  let displayType: string;
  let feedback = '';
  try {
    const r = await rateOnSurveyPage(customer, uuid, 5, wanted);
    displayType = r.displayType;
    if (r.feedbackGiven) feedback = wanted;
    await extraShot(customer, `survey-page-${conv.id}.png`);
  } finally {
    await customer.close().catch(() => {});
    await own?.close().catch(() => {});
  }

  let response: any = null;
  for (let i = 0; i < 10 && !response; i++) {
    response = await csatResponseFor(api, conv.id);
    if (!response) await sleep(2000);
  }
  expect(response, `CSAT response for [TEST] conversation ${conv.id} listed by GET csat_survey_responses`).toBeTruthy();
  expect(Number(response.rating), 'rating stored').toBe(5);
  expect(String(response.feedback_message ?? ''), 'feedback stored').toBe(feedback);
  ev.add(
    `[TEST] conv ${conv.id} resolved -> survey message ${survey.id}; customer rated 5${feedback ? ' with feedback' : ' (no feedback box offered)'} on /survey/responses/<uuid> (${displayType} display, ${own ? 'signed-out context' : 'plain tab'}); csat_survey_responses #${response.id}: rating ${response.rating}, feedback "${response.feedback_message}"`,
  );
  return { conversationId: conv.id, uuid, surveyMessageId: survey.id, feedback, displayType, response };
}

/** Chatwoot's CSAT report (reports/csat, last 7 days, newest first) lists the rated conversation. */
export async function expectCsatInReport(page: Page, rated: RatedConversation): Promise<string> {
  await openApp(page, 'reports/csat');
  const row = page
    .locator('tr')
    .filter({ has: page.locator(`a[href$="/conversations/${rated.conversationId}"]`) })
    .first();
  await expect(row, `CSAT report lists conversation #${rated.conversationId}`).toBeVisible({ timeout: 45_000 });
  if (rated.feedback) await expect(row, 'row shows the [TEST] feedback').toContainText(rated.feedback);
  await row.scrollIntoViewIfNeeded();
  const text = (await row.innerText()).replace(/\s+/g, ' ').trim();
  const label = text.match(/Excellent|Good|Average|Fair|Poor/i)?.[0];
  return `CSAT report (reports/csat) lists #${rated.conversationId}${rated.feedback ? ' with the [TEST] feedback' : ''}${label ? ` and rating "${label}"` : ''}`;
}

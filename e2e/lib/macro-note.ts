// Where a macro's "add private note" step stands in a conversation's messages.
//
// Why this exists (FIX-81, SET-011): a macro runs in a Sidekiq job
// (MacrosExecutionJob) AFTER `POST macros/:id/execute` has already answered,
// and it applies its actions in order. On the 9 Dec run the label landed, the
// test saw it and read the messages once, 41 ms before the job committed the
// note (message 2704, private: true). The note was fine; the single read was
// too early. So SET-011 polls this until it is no longer 'missing', and fails
// outright on 'public' -- a macro note that went out as a reply would reach
// the customer.
//
// Pure (no Playwright, no network) so `npm run test:unit` covers it.

export type MacroNoteState = 'missing' | 'private' | 'public';

export function macroNoteState(messages: unknown, marker: string): MacroNoteState {
  const list = Array.isArray(messages) ? messages : [];
  const hits = list.filter(m => m && typeof m === 'object' && String((m as any).content ?? '').includes(marker));
  if (hits.length === 0) return 'missing';
  // Any non-private copy is a leak, even if a private one exists too.
  return hits.every(m => (m as any).private === true) ? 'private' : 'public';
}

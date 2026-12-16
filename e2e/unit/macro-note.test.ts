// Unit tests for the SET-011 macro-note check (no browser, no network).
//   npm run test:unit
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { macroNoteState } from '../lib/macro-note.ts';

const marker = 'macro ran r123abcde';

test('missing until the macro job has written the note (the 9 Dec race)', () => {
  // What the 9 Dec read returned: the label's activity message, no note yet.
  const early = [
    { id: 2700, content: '[TEST] macro check', private: false, message_type: 0 },
    { id: 2703, content: 'Yuda added category_x', private: false, message_type: 2 },
  ];
  assert.equal(macroNoteState(early, marker), 'missing');
});

test('private once the note is there as a private note', () => {
  const later = [{ id: 2704, content: `[TEST] ${marker}`, private: true, message_type: 1 }];
  assert.equal(macroNoteState(later, marker), 'private');
});

test('public when the note went out as a reply, even beside a private copy', () => {
  assert.equal(macroNoteState([{ content: `[TEST] ${marker}`, private: false }], marker), 'public');
  assert.equal(
    macroNoteState([{ content: `[TEST] ${marker}`, private: true }, { content: `[TEST] ${marker}`, private: false }], marker),
    'public',
  );
  // A missing flag is not proof of private.
  assert.equal(macroNoteState([{ content: `[TEST] ${marker}` }], marker), 'public');
});

test('tolerates a non-array payload', () => {
  assert.equal(macroNoteState(undefined, marker), 'missing');
  assert.equal(macroNoteState({ payload: [] }, marker), 'missing');
});

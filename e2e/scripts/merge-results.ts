// Merge several Playwright JSON reports, plus hand-proven evidence, into one
// report for `npm run publish`.
//
// Why: every `npm run e2e` rewrites results/results.json, and a full proof run
// is several partial runs (different flags, re-runs of fixed rows) plus rows
// proven outside the suite (live calls, a backup restore). run.mjs keeps a
// dated copy of each run in results/runs/; this script stitches them together.
//
//   node --experimental-strip-types scripts/merge-results.ts \
//     --out results/merged.json \
//     [--overrides data/overrides/2026-12-10.json] \
//     <base report.json> [<later report.json> ...]
//
// - The first report is the base: its rows and structure are kept.
// - Each later report replaces the base row of every tracker id it contains
//   (later wins). An id the base does not have is reported and skipped.
// - Overrides are applied last and win over every report. Each entry is
//   { "result": "Pass" | "Fail" | "Needs manual" | "Blocked", "evidence": "…" }.
//   Drop an entry from the file once the suite proves that row itself.
// - The merged report's start time (the sheet's run date) is the latest start
//   time among the inputs, or the overrides file's "startTime" if later.
//
// Then: npm run publish -- --report results/merged.json --label <rc> [--write]
import fs from 'node:fs';

type Result = 'Pass' | 'Fail' | 'Needs manual' | 'Blocked';
interface Override { result: Result; evidence: string }
interface OverridesFile { startTime?: string; rows: Record<string, Override> }

const args = process.argv.slice(2);
let out = '';
let overridesPath = '';
const reports: string[] = [];
for (let i = 0; i < args.length; i++) {
  if (args[i] === '--out') out = args[++i] ?? '';
  else if (args[i] === '--overrides') overridesPath = args[++i] ?? '';
  else reports.push(args[i]);
}
if (!out || reports.length === 0) {
  console.error('usage: merge-results.ts --out <file> [--overrides <file>] <base report> [<later report> ...]');
  process.exit(2);
}

const load = (p: string) => JSON.parse(fs.readFileSync(p, 'utf8'));

/** Tracker id -> spec object, for every spec in the report (by reference). */
function specsById(report: any): Map<string, any> {
  const m = new Map<string, any>();
  const walk = (s: any) => {
    for (const sp of s.specs ?? []) m.set(String(sp.title).split(' ')[0], sp);
    for (const c of s.suites ?? []) walk(c);
  };
  for (const s of report.suites ?? []) walk(s);
  return m;
}

const base = load(reports[0]);
const rows = specsById(base);
let start = base.stats?.startTime ?? '';

for (const p of reports.slice(1)) {
  const later = load(p);
  if ((later.stats?.startTime ?? '') > start) start = later.stats.startTime;
  const taken: string[] = [];
  for (const [id, sp] of specsById(later)) {
    const target = rows.get(id);
    if (!target) { console.warn(`[merge] ${p}: ${id} is not in the base report, skipped`); continue; }
    target.tests = structuredClone(sp.tests);
    taken.push(id);
  }
  console.log(`[merge] ${p}: ${taken.length} row(s) taken`);
}

function applyOverride(id: string, o: Override): void {
  const sp = rows.get(id);
  const t = sp?.tests?.[0];
  if (!t) { console.warn(`[merge] override ${id}: not in the base report, skipped`); return; }
  const kept = (t.annotations ?? []).filter((a: any) => a.type !== 'evidence' && a.type !== 'skip');
  const r = (t.results ??= [{}])[t.results.length - 1] ?? (t.results[0] = {});
  let status: string;
  const anns = [...kept];
  if (o.result === 'Pass') { status = 'passed'; anns.push({ type: 'evidence', description: o.evidence }); }
  else if (o.result === 'Fail') { status = 'failed'; }
  else { status = 'skipped'; anns.push({ type: 'skip', description: `${o.result}: ${o.evidence}` }); }
  t.annotations = anns;
  r.annotations = anns;
  r.status = status;
  if (o.result === 'Fail') { r.error = { message: o.evidence }; r.errors = [{ message: o.evidence }]; }
  else { delete r.error; r.errors = []; }
}

if (overridesPath) {
  const ov: OverridesFile = load(overridesPath);
  const valid: Result[] = ['Pass', 'Fail', 'Needs manual', 'Blocked'];
  let n = 0;
  for (const [id, o] of Object.entries(ov.rows ?? {})) {
    if (!valid.includes(o.result) || !o.evidence) { console.warn(`[merge] override ${id}: needs a result (${valid.join('/')}) and evidence, skipped`); continue; }
    applyOverride(id, o);
    n += 1;
  }
  if ((ov.startTime ?? '') > start) start = ov.startTime!;
  console.log(`[merge] ${overridesPath}: ${n} override(s) applied`);
}

base.stats = { ...(base.stats ?? {}), startTime: start };
fs.writeFileSync(out, JSON.stringify(base));
console.log(`[merge] wrote ${out} (run date from ${start})`);

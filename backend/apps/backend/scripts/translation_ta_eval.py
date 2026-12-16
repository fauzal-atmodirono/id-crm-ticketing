"""Run the Tamil reply evaluation set through the translate path (Task 10).

A Tamil-speaking Proton reviewer scores the machine Tamil this script
produces; only a good score (average >= 4.0, no row scored 1) justifies
switching `translation_outbound_tamil_enabled` on.

What it calls: `translate_text` from `chatbot.features.assist.translate_router`,
the very function POST /assist/translate uses (same prompt, same parser),
in-process. No running server is needed. It asks for target `ta` DIRECTLY and
therefore bypasses the router's `translation_outbound_tamil_enabled` gate on
purpose: this is an evaluation tool and that flag stays off until the
evaluation passes. Do not point it at customers; it posts nothing anywhere.

Credentials come only from the environment (GOOGLE_API_KEY, or the Vertex
settings when GOOGLE_GENAI_USE_VERTEXAI is set). No secret is read from a
file or printed.

Usage (from backend/apps/backend):
    uv run python scripts/translation_ta_eval.py --dry-run
    uv run python scripts/translation_ta_eval.py --out ~/ta_eval.csv

The CSV (default ./translation_ta_eval.csv in the current directory, never in
the repo unless you run it from there and say so) has columns
id, source, machine_ta, reviewer_score(1-5), reviewer_note; the last two are
left empty for the reviewer. `source` is the original EN/BM text.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import sys
from pathlib import Path

_SET = (
    Path(__file__).resolve().parents[1]
    / "src/chatbot/features/chat/fixtures/calibration_sets/translation_ta.json"
)
_COLUMNS = ["id", "source", "machine_ta", "reviewer_score(1-5)", "reviewer_note"]


def load_rows() -> list[dict]:
    return json.loads(_SET.read_text(encoding="utf-8"))["cases"]


async def _run(rows: list[dict], out: Path) -> int:
    from chatbot.features.assist.translate_router import translate_text
    from chatbot.platform.config import get_settings
    from chatbot.platform.metered_genai import _construct_raw_client

    settings = get_settings()
    client = _construct_raw_client(settings, fail_open=False)
    failures = 0
    with out.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(_COLUMNS)
        for row in rows:
            try:
                result = await translate_text(
                    client, settings.assist_gemini_model, row["text"], "ta"
                )
                machine = result["translation"]
            except Exception as exc:  # one bad row must not lose the others
                failures += 1
                machine = f"[ERROR {type(exc).__name__}]"
            writer.writerow([row["id"], row["text"], machine, "", ""])
            print(f"{row['id']}: {'ok' if not machine.startswith('[ERROR') else machine}")
    print(f"wrote {len(rows)} rows ({failures} failed) to {out}")
    return 1 if failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dry-run", action="store_true", help="print the rows, call nothing")
    parser.add_argument(
        "--out", type=Path, default=Path("translation_ta_eval.csv"), help="CSV path to write"
    )
    args = parser.parse_args()
    rows = load_rows()
    if args.dry_run:
        print(f"DRY RUN: {len(rows)} rows, target=ta, would write {args.out}")
        print("columns:", ", ".join(_COLUMNS))
        for row in rows:
            print(f"{row['id']} [{row['source_lang']}] {row['text']}")
        return 0
    return asyncio.run(_run(rows, args.out))


if __name__ == "__main__":
    sys.exit(main())

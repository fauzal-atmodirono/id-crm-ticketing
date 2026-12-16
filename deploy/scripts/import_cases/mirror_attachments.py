"""Mirror historical attachment URLs (e.g. legacy `img.carfix.my`) into a GCS bucket
and rewrite JSONL attachment links (Phase 2B, Action A22 / Q7).

Features:
- Content-addressed / deterministic object path:
    `<prefix>/<sha256[:16]>/<safe_filename>`
- Resumable JSON manifest (`--manifest`) so interrupted 30k-case runs never
  re-download or re-upload already mirrored files.
- Pluggable fetcher/uploader interfaces so unit tests run with pure fakes and
  `google-cloud-storage` is only imported during live GCS runs.

Usage:
    python3 deploy/scripts/import_cases/mirror_attachments.py \
        cases.jsonl -o cases.mirrored.jsonl \
        --bucket pronet-crm-historical \
        --prefix historical-attachments \
        --base-url https://storage.googleapis.com/pronet-crm-historical \
        --manifest mirror_manifest.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlparse


SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass
class MirrorStats:
    total_links: int = 0
    unique_urls: int = 0
    mirrored: int = 0
    reused_from_manifest: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)


def safe_filename_from_url(url: str) -> str:
    parsed = urlparse(url)
    raw_name = Path(unquote(parsed.path)).name or "attachment"
    cleaned = SAFE_NAME_RE.sub("_", raw_name).strip("._")
    return cleaned[:120] or "attachment"


def object_path_for_url(url: str, *, prefix: str = "historical-attachments") -> str:
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    fname = safe_filename_from_url(url)
    clean_prefix = prefix.strip("/")
    return f"{clean_prefix}/{digest}/{fname}" if clean_prefix else f"{digest}/{fname}"


def target_url_for_object(bucket: str, object_path: str, base_url: str | None = None) -> str:
    if base_url:
        return f"{base_url.rstrip('/')}/{object_path.lstrip('/')}"
    return f"https://storage.googleapis.com/{bucket}/{object_path.lstrip('/')}"


def _default_fetcher(url: str) -> tuple[bytes, str]:
    import httpx

    with httpx.Client(follow_redirects=True, timeout=30.0) as client:
        resp = client.get(url)
        resp.raise_for_status()
        content_type = resp.headers.get("content-type", "").split(";")[0].strip()
        if not content_type:
            content_type = mimetypes.guess_type(url)[0] or "application/octet-stream"
        return resp.content, content_type


class GcsUploader:
    """Thin `google-cloud-storage` uploader; skips objects that already exist."""

    def __init__(self, bucket_name: str):
        from google.cloud import storage

        self._client = storage.Client()
        self._bucket = self._client.bucket(bucket_name)

    def upload(self, object_path: str, data: bytes, content_type: str) -> None:
        blob = self._bucket.blob(object_path)
        if not blob.exists():
            blob.upload_from_string(data, content_type=content_type)


def load_manifest(path: Path | None) -> dict[str, str]:
    if path is None or not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}


def save_manifest(path: Path | None, mapping: dict[str, str]) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(mapping, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def mirror_records(
    records: list[dict[str, Any]],
    *,
    bucket: str,
    prefix: str = "historical-attachments",
    base_url: str | None = None,
    manifest: dict[str, str] | None = None,
    fetcher: Callable[[str], tuple[bytes, str]] = _default_fetcher,
    uploader: Any = None,
    dry_run: bool = False,
    keep_original_on_error: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, str], MirrorStats]:
    """Mirror every unique attachment URL in `records` to GCS and return
    `(rewritten_records, updated_manifest, stats)`."""
    mapping: dict[str, str] = dict(manifest or {})
    stats = MirrorStats()

    unique_urls: list[str] = []
    seen_urls: set[str] = set()
    for rec in records:
        for msg in rec.get("messages") or []:
            for url in msg.get("attachments") or []:
                stats.total_links += 1
                if url not in seen_urls:
                    seen_urls.add(url)
                    unique_urls.append(url)
    stats.unique_urls = len(unique_urls)

    for url in unique_urls:
        if url in mapping:
            stats.reused_from_manifest += 1
            continue
        obj_path = object_path_for_url(url, prefix=prefix)
        dest_url = target_url_for_object(bucket, obj_path, base_url=base_url)
        if dry_run:
            mapping[url] = dest_url
            stats.mirrored += 1
            continue
        try:
            data, content_type = fetcher(url)
            if uploader is None:
                uploader = GcsUploader(bucket)
            uploader.upload(obj_path, data, content_type)
            mapping[url] = dest_url
            stats.mirrored += 1
        except Exception as exc:
            stats.failed.append((url, str(exc)))
            if not keep_original_on_error:
                raise

    rewritten: list[dict[str, Any]] = []
    for rec in records:
        new_rec = dict(rec)
        new_msgs = []
        for msg in rec.get("messages") or []:
            new_msg = dict(msg)
            atts = msg.get("attachments") or []
            if atts:
                new_msg["attachments"] = [mapping.get(u, u) for u in atts]
            new_msgs.append(new_msg)
        new_rec["messages"] = new_msgs
        rewritten.append(new_rec)

    return rewritten, mapping, stats


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Mirror historical JSONL attachment URLs to GCS and rewrite links.")
    p.add_argument("input", type=Path, help="Input JSONL file")
    p.add_argument("-o", "--out", type=Path, required=True, help="Output JSONL file with rewritten attachment URLs")
    p.add_argument("--bucket", required=True, help="Target GCS bucket name")
    p.add_argument("--prefix", default="historical-attachments", help="Object prefix inside GCS bucket")
    p.add_argument(
        "--base-url",
        help="Optional public or authenticated proxy base URL (default: https://storage.googleapis.com/<bucket>)",
    )
    p.add_argument("--manifest", type=Path, help="Resumable JSON manifest mapping source_url -> mirrored_url")
    p.add_argument("--dry-run", action="store_true", help="Compute target URLs without downloading or uploading")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    lines = [l for l in args.input.read_text(encoding="utf-8").splitlines() if l.strip()]
    records = [json.loads(l) for l in lines]
    manifest = load_manifest(args.manifest)

    rewritten, updated, stats = mirror_records(
        records,
        bucket=args.bucket,
        prefix=args.prefix,
        base_url=args.base_url,
        manifest=manifest,
        dry_run=args.dry_run,
    )
    save_manifest(args.manifest, updated)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rewritten) + ("\n" if rewritten else ""),
        encoding="utf-8",
    )
    print(
        f"{'[DRY RUN] ' if args.dry_run else ''}Mirrored attachments for {len(rewritten)} case(s) -> {args.out}\n"
        f"  Total links : {stats.total_links} ({stats.unique_urls} unique)\n"
        f"  Mirrored now: {stats.mirrored}\n"
        f"  From cache  : {stats.reused_from_manifest}\n"
        f"  Failed      : {len(stats.failed)}"
    )
    for url, err in stats.failed[:10]:
        print(f"    FAIL {url}: {err}", file=sys.stderr)
    return 1 if stats.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

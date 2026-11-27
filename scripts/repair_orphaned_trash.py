"""
scripts/repair_orphaned_trash.py
─────────────────────────────────
One-off repair tool. NOT part of the running application.

WHAT WENT WRONG
  The nightly `check_trial_expiry` job was killed by Celery's 300 s hard time
  limit before it could commit. Each night it had already moved some users'
  files in Backblaze from  originals/<user>/<file>  to  trash/<user>/<file>
  (copy + delete), but the database changes were rolled back. Result: the DB
  still says those files are ACTIVE at their `originals/` key, while the
  object physically sits under `trash/` — so the file cannot be opened.

WHAT THIS SCRIPT DOES
  Lists everything under `trash/` in B2 and matches each object with the
  database:

    orphan              DB row is ACTIVE with b2_key = originals/…  → RESTORABLE
    legit_trash         DB row is TRASH  with b2_key = trash/…      → left alone
    db_row_other_state  a DB row exists but in some other state      → left alone
    no_db_row           no DB row at all                             → left alone
    unexpected_key      key does not look like trash/<user>/<file>   → left alone

  Only `orphan` objects are ever touched, and only with --apply. The database
  is NEVER modified: it already says "ACTIVE at originals/…", so restoring the
  object in B2 simply makes reality match the database again.

  Per orphan, with --apply, in this order (any failed step stops that file and
  leaves the trash copy in place):
    1. HEAD the trash object (must exist)
    2. HEAD the originals key — if something is already there, SKIP (never
       overwrite)
    3. copy trash/… → originals/…
    4. HEAD originals/… and verify the size matches the trash object
    5. only then delete the trash/… copy

  Safe to re-run: restored files are no longer under trash/, so a second run
  finds nothing left to do. Safe to stop with Ctrl-C at any time.

USAGE  (run on the server, from the project folder; no rebuild needed)
  1) Dry run — changes NOTHING, just reports:
       docker compose exec -T api python - < scripts/repair_orphaned_trash.py

  2) Restore a handful first, then check those files open in the app:
       docker compose exec -T api python - --apply --limit 5 < scripts/repair_orphaned_trash.py

  3) Restore everything that is left (keep a log):
       docker compose exec -T api python - --apply < scripts/repair_orphaned_trash.py | tee repair_log.txt
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Iterable, Iterator

from botocore.exceptions import ClientError

# ── Categories ────────────────────────────────────────────────────────────────
ORPHAN = "orphan"
LEGIT_TRASH = "legit_trash"
OTHER_STATE = "db_row_other_state"
NO_ROW = "no_db_row"
BAD_KEY = "unexpected_key"

# ── Restore results ───────────────────────────────────────────────────────────
RESTORED = "restored"
SKIP_ORIGINALS_EXISTS = "skipped_originals_already_exists"
SKIP_TRASH_GONE = "skipped_trash_object_gone"
FAILED = "failed"

_NOT_FOUND_CODES = ("404", "NoSuchKey", "NotFound")


# ═══════════════════════════════════════════════════════════════════════════════
# B2 helpers
# ═══════════════════════════════════════════════════════════════════════════════
def list_objects(b2, bucket: str, prefix: str) -> Iterator[tuple[str, int]]:
    """Yield (key, size) for every object under `prefix`."""
    paginator = b2.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            yield obj["Key"], obj["Size"]


def _head(b2, bucket: str, key: str):
    """HEAD an object. Returns the response, or None if it does not exist.
    Any other error is raised (never treated as 'missing')."""
    try:
        return b2.head_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in _NOT_FOUND_CODES:
            return None
        raise


# ═══════════════════════════════════════════════════════════════════════════════
# Step 1 — classify every object under trash/ against the database
# ═══════════════════════════════════════════════════════════════════════════════
def _chunks(seq: list, n: int) -> Iterable[list]:
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def classify(db, items: list[tuple[str, int]], *, trash_prefix: str,
             originals_prefix: str, chunk: int = 500) -> list[dict]:
    """
    Read-only. Returns one record per object under trash/:
      {trash_key, size, category, originals_key, file_id, owner_id}
    """
    from sqlalchemy import select
    from app.models import File, FileStatus

    tp, op = trash_prefix.rstrip("/") + "/", originals_prefix.rstrip("/") + "/"

    records: list[dict] = []
    parseable: list[dict] = []
    for key, size in items:
        rest = key[len(tp):] if key.startswith(tp) else ""
        parts = rest.split("/")
        rec = {"trash_key": key, "size": size, "category": None,
               "originals_key": op + rest, "file_id": None, "owner_id": None}
        if len(parts) != 2 or not parts[0] or not parts[1]:
            rec["category"] = BAD_KEY          # folder marker / unexpected layout
        else:
            parseable.append(rec)
        records.append(rec)

    for group in _chunks(parseable, chunk):
        o_keys = [r["originals_key"] for r in group]
        t_keys = [r["trash_key"] for r in group]
        by_originals = {f.b2_key: f for f in db.scalars(select(File).where(File.b2_key.in_(o_keys)))}
        by_trash     = {f.b2_key: f for f in db.scalars(select(File).where(File.b2_key.in_(t_keys)))}

        for rec in group:
            f_orig = by_originals.get(rec["originals_key"])
            f_trash = by_trash.get(rec["trash_key"])
            if f_orig is not None:
                rec["file_id"], rec["owner_id"] = f_orig.id, f_orig.owner_id
                rec["category"] = ORPHAN if f_orig.status == FileStatus.ACTIVE else OTHER_STATE
            elif f_trash is not None:
                rec["file_id"], rec["owner_id"] = f_trash.id, f_trash.owner_id
                rec["category"] = LEGIT_TRASH if f_trash.status == FileStatus.TRASH else OTHER_STATE
            else:
                rec["category"] = NO_ROW
    return records


# ═══════════════════════════════════════════════════════════════════════════════
# Step 2 — restore a single orphan (only with --apply)
# ═══════════════════════════════════════════════════════════════════════════════
def restore_one(b2, bucket: str, rec: dict) -> tuple[str, str]:
    """Move one orphan back to its originals/ key. Returns (result, detail)."""
    trash_key, originals_key = rec["trash_key"], rec["originals_key"]
    try:
        trash_obj = _head(b2, bucket, trash_key)
        if trash_obj is None:
            return SKIP_TRASH_GONE, "trash object no longer exists"

        if _head(b2, bucket, originals_key) is not None:
            return SKIP_ORIGINALS_EXISTS, "something already exists at the originals key; not overwriting"

        b2.copy_object(Bucket=bucket, CopySource={"Bucket": bucket, "Key": trash_key},
                       Key=originals_key)

        restored = _head(b2, bucket, originals_key)
        if restored is None or restored.get("ContentLength") != trash_obj.get("ContentLength"):
            return FAILED, "copy could not be verified (missing or size differs); trash copy kept"

        b2.delete_object(Bucket=bucket, Key=trash_key)
        return RESTORED, ""
    except Exception as exc:                       # never abort the whole run for one file
        return FAILED, f"{type(exc).__name__}: {exc}"


# ═══════════════════════════════════════════════════════════════════════════════
# Orchestration
# ═══════════════════════════════════════════════════════════════════════════════
def run(b2, db, *, bucket: str, trash_prefix: str = "trash",
        originals_prefix: str = "originals", apply: bool = False,
        limit: int | None = None, workers: int = 8, chunk: int = 500,
        out: Callable[[str], None] = print) -> dict:
    gb = lambda n: f"{n / 1024 ** 3:.2f} GB"

    out(f"Mode: {'APPLY (will restore files)' if apply else 'DRY RUN (nothing will be changed)'}")
    out(f"Bucket: {bucket}   Scanning prefix: {trash_prefix}/")

    items = list(list_objects(b2, bucket, trash_prefix.rstrip("/") + "/"))
    records = classify(db, items, trash_prefix=trash_prefix,
                       originals_prefix=originals_prefix, chunk=chunk)

    counts = Counter(r["category"] for r in records)
    sizes: Counter = Counter()
    for r in records:
        sizes[r["category"]] += r["size"]

    out("")
    out(f"Objects found under {trash_prefix}/: {len(records)}  ({gb(sum(sizes.values()))})")
    for cat in (ORPHAN, LEGIT_TRASH, OTHER_STATE, NO_ROW, BAD_KEY):
        out(f"  {cat:<20} {counts.get(cat, 0):>7}   {gb(sizes.get(cat, 0))}")

    orphans = sorted((r for r in records if r["category"] == ORPHAN), key=lambda r: r["trash_key"])
    users = {r["owner_id"] for r in orphans}
    out(f"\nRestorable orphans: {len(orphans)} files belonging to {len(users)} user(s)")

    for cat in (OTHER_STATE, NO_ROW, BAD_KEY):
        sample = [r["trash_key"] for r in records if r["category"] == cat][:5]
        if sample:
            out(f"\nSample of '{cat}' (left untouched):")
            for k in sample:
                out(f"  {k}")

    summary = {"counts": dict(counts), "orphans": len(orphans), "users": len(users),
               "results": {}, "apply": apply}

    if not apply:
        out("\nDRY RUN complete — nothing was changed.")
        return summary

    todo = orphans[:limit] if limit is not None else orphans
    out(f"\nRestoring {len(todo)} of {len(orphans)} orphan(s) with {workers} worker(s)…")

    results: Counter = Counter()
    done = 0
    interrupted = False
    pool = ThreadPoolExecutor(max_workers=max(1, workers))
    try:
        for rec, (result, detail) in zip(todo, pool.map(lambda r: restore_one(b2, bucket, r), todo)):
            results[result] += 1
            done += 1
            line = f"[{done}/{len(todo)}] {result}: {rec['trash_key']}"
            out(line + (f"  ({detail})" if detail else ""))
    except KeyboardInterrupt:
        # Ctrl-C: stop queuing new files; files already in flight finish cleanly
        # (each file's copy → verify → delete sequence completes or is skipped).
        interrupted = True
        out("\nInterrupted — cancelling the remaining files…")
    finally:
        pool.shutdown(wait=True, cancel_futures=True)

    summary["results"] = dict(results)
    summary["interrupted"] = interrupted
    out("\nStopped early (Ctrl-C). Counts below are what finished." if interrupted else "\nDone.")
    for res in (RESTORED, SKIP_ORIGINALS_EXISTS, SKIP_TRASH_GONE, FAILED):
        out(f"  {res:<34} {results.get(res, 0)}")
    out(f"  still to do (not attempted)        {len(orphans) - len(todo)}")
    if results.get(FAILED):
        out("\nSome files FAILED — their trash copies were kept. Re-run to retry.")
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Restore files stranded in B2 trash/ by the failed trial-expiry job.")
    parser.add_argument("--apply", action="store_true", help="actually restore files (default is a dry run)")
    parser.add_argument("--limit", type=int, default=None, help="restore at most N orphans (use 5 first)")
    parser.add_argument("--workers", type=int, default=8, help="parallel B2 workers (default 8)")
    args = parser.parse_args(argv)

    from app.config import settings
    from app.database import SyncSessionLocal
    from app.storage import get_b2_client

    with SyncSessionLocal() as db:
        run(get_b2_client(), db, bucket=settings.B2_BUCKET_NAME,
            trash_prefix=settings.B2_TRASH_PREFIX,
            originals_prefix=settings.B2_ORIGINALS_PREFIX,
            apply=args.apply, limit=args.limit, workers=args.workers)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

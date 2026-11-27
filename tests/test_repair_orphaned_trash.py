"""
tests/test_repair_orphaned_trash.py
────────────────────────────────────
Tests for scripts/repair_orphaned_trash.py — the one-off tool that restores
files stranded in B2 `trash/` by the failed trial-expiry job.

A fake in-memory B2 and an in-memory SQLite database are used; nothing real
is ever contacted.
"""
from __future__ import annotations

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import importlib.util
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from botocore.exceptions import ClientError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import conftest  # noqa: F401  (sets env vars before app imports)
from app.models import Base, File, FileStatus, User, UserStatus, UserTier

# ── Load the script by path (it lives outside any package) ────────────────────
_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "repair_orphaned_trash.py"
_spec = importlib.util.spec_from_file_location("repair_orphaned_trash", _SCRIPT)
repair = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(repair)

BUCKET = "test-bucket"


# ═══════════════════════════════════════════════════════════════════════════════
# Fakes
# ═══════════════════════════════════════════════════════════════════════════════
def _client_error(code: str, op: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, op)


class FakeB2:
    """Minimal in-memory stand-in for the boto3 S3 client."""

    def __init__(self, page_size: int = 2):
        self.objects: dict[str, int] = {}          # key -> size in bytes
        self.page_size = page_size
        self.fail_copy_for: set[str] = set()       # destination keys whose copy raises
        self.corrupt_copy_for: set[str] = set()    # destination keys copied with wrong size
        self.fail_head_for: set[str] = set()       # keys whose HEAD raises a non-404 error
        self.deleted: list[str] = []

    # listing ------------------------------------------------------------------
    def get_paginator(self, name):
        assert name == "list_objects_v2"
        outer = self

        class _P:
            def paginate(self, Bucket, Prefix):
                keys = sorted(k for k in outer.objects if k.startswith(Prefix))
                for i in range(0, max(len(keys), 1), outer.page_size):
                    chunk = keys[i:i + outer.page_size]
                    yield {"Contents": [{"Key": k, "Size": outer.objects[k]} for k in chunk]} if chunk else {}
        return _P()

    # object operations --------------------------------------------------------
    def head_object(self, Bucket, Key):
        if Key in self.fail_head_for:
            raise _client_error("500", "HeadObject")
        if Key not in self.objects:
            raise _client_error("404", "HeadObject")
        return {"ContentLength": self.objects[Key]}

    def copy_object(self, Bucket, CopySource, Key):
        if Key in self.fail_copy_for:
            raise _client_error("500", "CopyObject")
        src = CopySource["Key"]
        size = self.objects[src]
        self.objects[Key] = size + 1 if Key in self.corrupt_copy_for else size

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key, None)
        self.deleted.append(Key)


# ── In-memory database ────────────────────────────────────────────────────────
_engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
_Session = sessionmaker(bind=_engine, expire_on_commit=False)


@pytest.fixture
def db():
    Base.metadata.create_all(_engine)
    session = _Session()
    yield session
    session.close()
    Base.metadata.drop_all(_engine)


def _user(db) -> User:
    now = datetime.now(timezone.utc)
    u = User(email=f"{uuid.uuid4()}@gmail.com", google_uid=f"uid-{uuid.uuid4()}",
             full_name="T", tier=UserTier.FREE, status=UserStatus.ACTIVE,
             trial_started_at=now, trial_expires_at=now)
    db.add(u)
    db.flush()
    return u


def _file(db, owner, *, status, in_trash_key: bool = False, size: int = 100) -> File:
    name = f"{uuid.uuid4()}.jpg"
    prefix = "trash" if in_trash_key else "originals"
    f = File(owner_id=owner.id, original_filename="p.jpg", stored_filename=name,
             file_extension=".jpg", mime_type="image/jpeg", size_bytes=size,
             b2_key=f"{prefix}/{owner.id}/{name}", status=status, upload_confirmed=True)
    db.add(f)
    db.flush()
    return f


def _orphan(db, b2, owner, size=100) -> File:
    """DB says ACTIVE at originals/…, but the object physically sits in trash/…"""
    f = _file(db, owner, status=FileStatus.ACTIVE, size=size)
    b2.objects[f.b2_key.replace("originals/", "trash/", 1)] = size
    return f


def _run(b2, db, **kw):
    lines: list[str] = []
    summary = repair.run(b2, db, bucket=BUCKET, out=lines.append, **kw)
    return summary, "\n".join(lines)


# ═══════════════════════════════════════════════════════════════════════════════
# Dry run
# ═══════════════════════════════════════════════════════════════════════════════
def test_dry_run_classifies_everything_and_changes_nothing(db):
    b2, u = FakeB2(), _user(db)

    orphan = _orphan(db, b2, u)

    legit = _file(db, u, status=FileStatus.TRASH, in_trash_key=True)       # genuine trash
    b2.objects[legit.b2_key] = 100

    deleted = _file(db, u, status=FileStatus.DELETED)                      # other state
    b2.objects[deleted.b2_key.replace("originals/", "trash/", 1)] = 100

    b2.objects[f"trash/{uuid.uuid4()}/{uuid.uuid4()}.jpg"] = 100           # no DB row at all
    b2.objects["trash/"] = 0                                               # folder marker
    db.commit()
    before = dict(b2.objects)

    summary, text = _run(b2, db)

    assert summary["counts"] == {
        repair.ORPHAN: 1, repair.LEGIT_TRASH: 1, repair.OTHER_STATE: 1,
        repair.NO_ROW: 1, repair.BAD_KEY: 1,
    }
    assert summary["orphans"] == 1 and summary["users"] == 1
    assert "DRY RUN" in text
    assert b2.objects == before and b2.deleted == []          # nothing touched
    assert db.get(File, orphan.id).b2_key.startswith("originals/")


def test_dry_run_with_empty_trash(db):
    summary, text = _run(FakeB2(), db)
    assert summary["orphans"] == 0 and "DRY RUN complete" in text


# ═══════════════════════════════════════════════════════════════════════════════
# Apply
# ═══════════════════════════════════════════════════════════════════════════════
def test_apply_restores_orphans_and_only_orphans(db):
    b2, u = FakeB2(), _user(db)
    orphans = [_orphan(db, b2, u, size=100 + i) for i in range(5)]   # > page_size: exercises pagination
    legit = _file(db, u, status=FileStatus.TRASH, in_trash_key=True)
    b2.objects[legit.b2_key] = 100
    stray = f"trash/{uuid.uuid4()}/{uuid.uuid4()}.jpg"
    b2.objects[stray] = 100
    db.commit()

    summary, _ = _run(b2, db, apply=True)

    assert summary["results"] == {repair.RESTORED: 5}
    for f in orphans:
        trash_key = f.b2_key.replace("originals/", "trash/", 1)
        assert f.b2_key in b2.objects and trash_key not in b2.objects      # back in place
        assert b2.objects[f.b2_key] == f.size_bytes                         # same size
        assert db.get(File, f.id).b2_key == f.b2_key                        # DB untouched
        assert db.get(File, f.id).status == FileStatus.ACTIVE
    assert legit.b2_key in b2.objects and stray in b2.objects               # others untouched


def test_apply_is_idempotent(db):
    b2, u = FakeB2(), _user(db)
    _orphan(db, b2, u)
    db.commit()

    first, _ = _run(b2, db, apply=True)
    second, _ = _run(b2, db, apply=True)

    assert first["results"] == {repair.RESTORED: 1}
    assert second["orphans"] == 0 and second["results"] == {}


def test_limit_restores_only_that_many(db):
    b2, u = FakeB2(), _user(db)
    for _ in range(4):
        _orphan(db, b2, u)
    db.commit()

    summary, text = _run(b2, db, apply=True, limit=2)

    assert summary["results"] == {repair.RESTORED: 2}
    assert sum(1 for k in b2.objects if k.startswith("trash/")) == 2      # 2 still waiting
    assert "still to do (not attempted)        2" in text


# ═══════════════════════════════════════════════════════════════════════════════
# Safety — never lose or overwrite anything
# ═══════════════════════════════════════════════════════════════════════════════
def test_never_overwrites_an_existing_originals_object(db):
    b2, u = FakeB2(), _user(db)
    f = _orphan(db, b2, u, size=100)
    b2.objects[f.b2_key] = 777                      # something already lives at originals/…
    db.commit()

    summary, _ = _run(b2, db, apply=True)

    assert summary["results"] == {repair.SKIP_ORIGINALS_EXISTS: 1}
    assert b2.objects[f.b2_key] == 777              # not overwritten
    assert f.b2_key.replace("originals/", "trash/", 1) in b2.objects   # trash copy kept
    assert b2.deleted == []


def test_failed_copy_keeps_the_trash_copy(db):
    b2, u = FakeB2(), _user(db)
    f = _orphan(db, b2, u)
    b2.fail_copy_for.add(f.b2_key)
    db.commit()

    summary, text = _run(b2, db, apply=True)

    assert summary["results"] == {repair.FAILED: 1}
    assert f.b2_key.replace("originals/", "trash/", 1) in b2.objects
    assert b2.deleted == [] and "FAILED" in text


def test_unverifiable_copy_keeps_the_trash_copy(db):
    b2, u = FakeB2(), _user(db)
    f = _orphan(db, b2, u, size=100)
    b2.corrupt_copy_for.add(f.b2_key)               # copy lands with a different size
    db.commit()

    summary, _ = _run(b2, db, apply=True)

    assert summary["results"] == {repair.FAILED: 1}
    assert f.b2_key.replace("originals/", "trash/", 1) in b2.objects   # NOT deleted
    assert b2.deleted == []


def test_non_404_head_error_is_not_treated_as_missing(db):
    """A B2 outage / auth error on HEAD must never be read as 'file absent'."""
    b2, u = FakeB2(), _user(db)
    f = _orphan(db, b2, u)
    b2.fail_head_for.add(f.b2_key)                  # HEAD originals → 500, not 404
    db.commit()

    summary, _ = _run(b2, db, apply=True)

    assert summary["results"] == {repair.FAILED: 1}
    assert f.b2_key not in b2.objects               # nothing copied
    assert f.b2_key.replace("originals/", "trash/", 1) in b2.objects


def test_one_failure_does_not_stop_the_others(db):
    b2, u = FakeB2(), _user(db)
    bad = _orphan(db, b2, u)
    good = [_orphan(db, b2, u) for _ in range(3)]
    b2.fail_copy_for.add(bad.b2_key)
    db.commit()

    summary, _ = _run(b2, db, apply=True)

    assert summary["results"] == {repair.RESTORED: 3, repair.FAILED: 1}
    assert all(g.b2_key in b2.objects for g in good)


def test_classification_is_chunked_correctly(db):
    """More objects than one lookup chunk — every one must still be classified."""
    b2, u = FakeB2(page_size=3), _user(db)
    for _ in range(11):
        _orphan(db, b2, u)
    db.commit()

    summary, _ = _run(b2, db, chunk=4)

    assert summary["counts"] == {repair.ORPHAN: 11}

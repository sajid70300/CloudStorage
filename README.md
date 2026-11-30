# ☁️ CloudStorage

A backend API for a cloud file storage platform — users can upload, manage, and store files with tiered subscription plans.

---

## Tech Stack

| | |
|---|---|
| **API** | FastAPI + Uvicorn |
| **Database** | PostgreSQL + SQLAlchemy (async) |
| **Migrations** | Alembic |
| **File Storage** | Backblaze B2 (S3-compatible) |
| **Background Jobs** | Celery + Redis |
| **Push Notifications** | Firebase FCM |
| **Auth** | JWT + Google Sign-In |
| **Containerization** | Docker + Docker Compose |

---

## Project Structure

```
├── app/
│   ├── api/
│   │   ├── auth.py        # Auth routes (Google Sign-In, JWT refresh, device token)
│   │   ├── users.py       # Profile, storage stats breakdown, profile picture & account deletion
│   │   ├── upload.py      # Presigned upload & confirm
│   │   ├── files.py       # List & trash (both with ?category= filter), restore, delete
│   │   ├── contacts.py    # Contacts CRUD (bulk create, list, get, update, delete)
│   │   ├── payments.py    # Google Play subscription verification
│   │   └── admin.py       # Admin dashboard routes
│   ├── models.py          # DB models (User, File, Admin, DeviceToken, Contact)
│   ├── schemas.py         # Pydantic schemas
│   ├── config.py          # Settings from .env (incl. FREE_TRIAL_DAYS)
│   ├── database.py        # Async & sync DB engines
│   ├── storage.py         # Backblaze B2 operations
│   ├── auth.py            # JWT & Google auth logic
│   ├── notifications.py   # Firebase FCM helpers
│   └── exceptions.py      # Custom exceptions (incl. ContactNotFoundError)
├── alembic/
│   ├── 0001_initial.py
│   ├── 0002_add_subscription_fields.py
│   ├── 0003_add_contacts_table.py
│   └── 0004_add_profile_picture.py   # NEW — profile_picture_key column on users
├── static/admin.html      # Admin dashboard UI
├── tests/
│   ├── conftest.py        # Fixtures: _create_user, _create_file, _create_contact
│   ├── test_auth.py
│   ├── test_users.py      # Includes storage breakdown (contacts_count)
│   ├── test_upload.py
│   ├── test_files.py      # Includes ?category= filter tests
│   ├── test_contacts.py   # NEW — full CRUD test suite for contacts
│   ├── test_payments.py
│   ├── test_celery_tasks.py
│   └── test_admin.py
├── celery_app.py          # 5 scheduled background tasks
├── main.py                # App entry point
└── docker-compose.yml
```

---

## User Tiers

| Tier | Details |
|---|---|
| `free` | Trial period (default 30 days, configurable via `FREE_TRIAL_DAYS` in `.env`) · 25 GB storage · 1 GB per day · 1 GB per file · deleted files go to a 7-day trash · at trial expiry all files are trashed, deleted 8 days later |
| `basic` | Paid · 100 GB · Play products `plan_basic_monthly`, `plan_basic_yearly` |
| `classic` | Paid · 250 GB · `plan_classic_monthly`, `plan_classic_yearly` |
| `weekly` | Paid · 250 GB · billed weekly · `plan_weekly` |
| `essential` | Paid · 500 GB · `plan_essential_monthly`, `plan_essential_yearly` |
| `premium` | Paid · 1000 GB · `plan_premium_monthly`, `plan_premium_yearly` |
| `1tb` | Paid · 1024 GB · `plan_1tb_monthly`, `plan_1tb_yearly` |

Quotas come from `app/config.py` (each can be overridden by an env var such as `ESSENTIAL_STORAGE_BYTES`). When a paid subscription lapses — including `weekly` — the daily Celery check downgrades the user to `free` with the trial marked expired (uploads blocked) and sends a "Subscription Expired" push; files are not trashed or deleted by that step.

---

## Upload Flow

Files are **never proxied through the server**:

1. Client requests a **presigned PUT URL** → server creates a `PENDING` file record
2. Client uploads **directly to Backblaze B2**
3. Client calls `/upload/confirm` → server verifies in B2, marks file `ACTIVE`

---

## File Categories

`GET /api/v1/files` accepts an optional `?category=` query parameter:

| Value | Matches |
|---|---|
| `images` | `image/*` mime types |
| `videos` | `video/*` mime types |
| `audio` | `audio/*` mime types |
| `documents` | PDF, Word, Excel, PowerPoint, plain text |
| *(omitted)* | All files |

> The `apps` category (ZIP, APK, RAR, TAR, GZip, and other archives) has been
> removed. Files of those types are no longer a filterable category — they
> are only returned when `?category=` is omitted, and their bytes/count now
> roll up into `other_bytes` / `other_count` in the storage breakdown.

`GET /api/v1/files/trash` accepts the same `?category=` filter for its `files`/`total` fields, and additionally always returns a `category_counts` object — `images_count`/`images_bytes`, `videos_count`/`videos_bytes`, `audio_count`/`audio_bytes`, `documents_count`/`documents_bytes`, `other_count`/`other_bytes` — covering **every** trashed file regardless of that filter, so the Trash overview screen (5 category cards, each with a count and a size) can be built from a single call instead of one call per category.

**Contacts** are served separately via `/api/v1/contacts` — they are stored in PostgreSQL, not Backblaze B2, and do not consume storage quota. Phone numbers may be as short as 1 character (e.g. short/speed-dial codes), up to 32 characters. `POST /api/v1/contacts` accepts a **list** of contacts (1-500 per request) so multiple contacts can be saved in a single call; send a single-item list to save just one.

---

## Deleting files and the trash

`DELETE /api/v1/files/{id}` moves the file to trash for **7 days for every tier** (free users used to be deleted instantly), then the nightly cleanup deletes it for good. Restore with `POST /files/{id}/restore`, list with `GET /files/trash`.

- **A trashed file keeps counting toward the storage quota** until it is permanently deleted (same for free and paid) — otherwise a user could delete and re-upload to hold more than their plan in Backblaze. To free space immediately, use the permanent delete below.
- **Free users whose trial has expired** cannot browse, restore or permanently delete trash: the trial-expiry job moved *all* their files to trash and upgrading is the only way back (it restores everything).

## Permanent Delete From Trash

`DELETE /api/v1/files/{file_id}/permanent` deletes a single trashed file immediately and irreversibly, instead of waiting for the scheduled 7-day cleanup.

- **Paid users, and free users whose trial is still running.** A free user whose trial has **expired** gets `404` (same rule as `POST /files/{id}/restore`) — their only way back is to upgrade.
- The target file **must already be in trash** (`status == TRASH`). Calling this on an active file returns `404` — trash it first via `DELETE /files/{id}`.
- Effect is identical to the scheduled Celery cleanup job: the object is removed from B2's `/trash/` location, the DB record is marked `DELETED`, and `storage_used_bytes` is decremented. This endpoint just triggers that outcome immediately for one specific file.
- Cannot be undone — once called, the file cannot be restored.

```
DELETE /api/v1/files/{file_id}/permanent
Authorization: Bearer <access_token>

→ 200 OK
{
  "file_id": "…",
  "status": "deleted",
  "message": "File permanently deleted."
}
```

| Response | Meaning |
|---|---|
| `200` | File permanently deleted |
| `404` | File not found, not owned by you, not yet in trash, or you're a free user whose trial has expired |
| `403` | File belongs to another user |
| `401` | Missing/invalid auth token |

---

## Profile Picture

Same direct-to-B2 pattern as regular file uploads — the image is never proxied through the server:

1. `POST /api/v1/users/me/profile-picture/upload-url` → validates type (JPEG/PNG/WEBP) and size (≤ 5 MB), returns a presigned PUT URL and a `b2_key` under `avatars/<user_id>/`
2. Client uploads directly to Backblaze B2
3. `POST /api/v1/users/me/profile-picture/confirm` → server verifies the object on B2, sets it as the active picture, and deletes the previous one (if any) so old avatars don't pile up

`GET /api/v1/users/me/profile-picture` returns a freshly signed URL (or `null`). `DELETE /api/v1/users/me/profile-picture` removes it. `profile_picture_url` is also included automatically in `GET /api/v1/users/me`. Profile pictures do not count against storage quota, and are cleaned up from B2 automatically on account deletion.

---

## Background Tasks (Celery Beat)

| Task | Schedule |
|---|---|
| Trial expiry (warnings at Day 25/28, expire at Day 30, final warning a day before deletion) | Daily 02:00 UTC |
| Cleanup paid users' trash (after 7 days) | Daily 03:00 UTC |
| Cleanup free users' data (Day 38) | Daily 04:00 UTC |
| Reset daily upload counters | Daily 00:01 UTC |
| Subscription expiry check (asks Google Play, downgrades lapsed users) | Daily 01:00 UTC |
| Remove stale pending uploads | Every hour at :30 |
| System health check (heartbeat + invariant counts) | Every 10 min |

**Design rule — every job that touches many users or files** is a cheap *planner* that queues one
small task per user (`process_trial_user`, `process_subscription_user`, `delete_paid_user_trash`,
`delete_free_user_trash`). Each per-user task commits after every unit of work and stops after a time
budget, continuing in a fresh task, so no job depends on finishing a whole table inside Celery's
300 s time limit. Never write a job that loops over all users/files in one task.

Safety properties worth keeping: files are moved to trash in two steps (copy → save the DB row →
delete the original) so a crash can never leave a DB row pointing at a missing file; a push
notification flag is saved *before* the push is sent (no duplicates); a Google Play error never
downgrades a subscriber; past subscribers (`upgraded_at` set) are never touched by the trial job.

---

## Monitoring & alerts

A broken background job must never go unnoticed again. Two independent signals (`app/job_health.py`):

1. **Heartbeats** — every task records success/failure in Redis. A scheduled job that has not
   succeeded within its allowance (or whose latest run failed) is reported.
2. **Invariants** — every 10 minutes the system counts things that must never pile up (free users
   past their trial still active, subscriptions long past expiry, files overdue for deletion, …),
   whatever the cause.

Where to see it:

| | |
|---|---|
| `GET /health/jobs` | `200` when healthy, `503` with short problem codes otherwise. Point a free uptime monitor (UptimeRobot, Better Stack, …) at it to get email/SMS alerts. Set `HEALTH_CHECK_TOKEN` to require `?token=…`. |
| Admin dashboard → **System health** | Per-job status, last success, and every invariant count. |
| Sentry (optional) | Set `SENTRY_DSN`; the Celery worker then reports failing tasks and `[health] INVARIANT VIOLATED` log lines. |

Settings: `JOB_HEALTH_ENABLED` (default `true`), `HEALTH_CHECK_TOKEN` (default unset), `SENTRY_DSN` (default unset).

---

## Getting Started

### 1. Clone & configure

```bash
git clone <repo-url>
cd CloudStorage
cp .env.example .env
# Fill in your values in .env
```

### 2. Run with Docker

```bash
docker-compose up --build
```

This starts: **PostgreSQL**, **Redis**, runs **Alembic migrations**, then starts the **API**, **Celery worker**, and **Celery beat**.

API available at: `http://localhost:8000`

### 3. Run locally (without Docker)

```bash
pip install -r requirements.txt

# Apply migrations
alembic upgrade head

# Create an admin user
python create_admin.py

# Start API
uvicorn main:app --reload

# Start Celery worker (separate terminal)
celery -A celery_app.celery_app worker --loglevel=info

# Start Celery beat (separate terminal)
celery -A celery_app.celery_app beat --loglevel=info
```

---

## Environment Variables

Key variables required in `.env`:

```env
DATABASE_URL=postgresql+asyncpg://...
DATABASE_URL_SYNC=postgresql+psycopg2://...
REDIS_URL=redis://localhost:6379/0
SECRET_KEY=...
JWT_SECRET_KEY=...
ADMIN_SECRET_KEY=...
B2_APPLICATION_KEY_ID=...
B2_APPLICATION_KEY=...
B2_BUCKET_NAME=...
B2_ENDPOINT_URL=...
CDN_BASE_URL=...
FREE_TRIAL_DAYS=30     # Set to 1 during testing, 30 for production
```

See `.env.example` for the full list.

---

## Running Tests

```bash
pytest tests/ -v
```

Tests use an **in-memory SQLite** database — no external services required.

---

## API Docs

Interactive docs available at `http://localhost:8000/docs` when running in development mode.

Admin dashboard available at `http://localhost:8000/static/admin.html`.
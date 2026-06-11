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
│   │   ├── auth.py        # Auth routes
│   │   ├── users.py       # Profile & storage stats
│   │   ├── upload.py      # Presigned upload & confirm
│   │   ├── files.py       # List, trash, restore, delete
│   │   └── admin.py       # Admin dashboard routes
│   ├── models.py          # DB models (User, File, Admin, DeviceToken)
│   ├── schemas.py         # Pydantic schemas
│   ├── config.py          # Settings from .env
│   ├── database.py        # Async & sync DB engines
│   ├── storage.py         # Backblaze B2 operations
│   ├── auth.py            # JWT & Google auth logic
│   ├── notifications.py   # Firebase FCM helpers
│   └── exceptions.py      # Custom exceptions
├── alembic/               # DB migrations
├── static/admin.html      # Admin dashboard UI
├── tests/                 # pytest test suite
├── celery_app.py          # 5 scheduled background tasks
├── main.py                # App entry point
└── docker-compose.yml
```

---

## User Tiers

| Tier | Details |
|---|---|
| `free` | 30-day trial · daily upload limit · files trashed Day 30, deleted Day 38 |
| `classic` | Paid · increased storage quota |
| `essential` | Paid · mid-tier quota |
| `premium` | Paid · highest quota |

---

## Upload Flow

Files are **never proxied through the server**:

1. Client requests a **presigned PUT URL** → server creates a `PENDING` file record
2. Client uploads **directly to Backblaze B2**
3. Client calls `/upload/confirm` → server verifies in B2, marks file `ACTIVE`

---

## Background Tasks (Celery Beat)

| Task | Schedule |
|---|---|
| Trial expiry checker (Day 25/28/30/37 notifications) | Daily 02:00 UTC |
| Cleanup paid users' trash (after 7 days) | Daily 03:00 UTC |
| Cleanup free users' data (Day 38) | Daily 04:00 UTC |
| Reset daily upload counters | Daily 00:01 UTC |
| Remove stale pending uploads | Every 30 min |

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

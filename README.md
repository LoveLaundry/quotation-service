# quotation-service

FastAPI service for quotations and garment tags, with public/guest access for
shop customers. MongoDB or SQL (Postgres/SQLite) via `DB_TYPE`.

## Setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pip install -r requirements-dev.txt   # tests
```

## Environment

| Variable | Purpose |
| --- | --- |
| `DATABASE_URL` / `MONGODB_MAIN_URI` | Primary database connection |
| `DB_TYPE` | `mongodb` (default), `postgresql` or `sqlite` |
| `MONGODB_DB_NAME`, `MONGODB_COLLECTION` | Defaults `quotations_db` / `quotations` |
| `PUBLIC_LAUNDRY_ID` | Laundry that owns public guest quotations (default `lovelaundry`) |
| `MONGODB_ENTITY_DB` | Entity (hotel/shop) lookup database (default `users_db`) |
| `MONGODB_MAIN_URI/DB`, `MONGODB_SECONDARY_*`, `MONGODB_LOCAL_*` | Multi-role topology |
| `JWT_SECRET` | Token signing secret |
| `MASTER_KEY` | Field-level encryption KEK |
| `ALLOWED_ORIGINS` / `CORS_ORIGINS` | CORS allow-list (CSV) |
| `ENVIRONMENT` / `APP_ENV` | `production` default |
| `RATE_LIMIT_STORE` | `mongo` (default) or `memory` |
| `ALLOW_LEGACY_UNSTAMPED` | Allow unstamped documents; default off |
| `SYNC_ENABLED`, `SYNC_*` | Replication worker tuning |
| `SENTRY_DSN` | Optional error reporting |

## Run

```bash
uvicorn quotation_service.main:app --reload --port 8002
```

## Test

```bash
pytest
```

Fully offline — Mongo is mocked with `mongomock`.

## Deploy

Vercel Python serverless. Schema creation/migrations and the sync worker run
in the FastAPI `lifespan` handler; the worker is skipped when `VERCEL=1`.

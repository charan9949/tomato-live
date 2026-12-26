# Tomato Live Backend — Verification Report

## 27 December 2026 · Competition checks

### Backlog regression and recovery

Repeated Railway checks after the first deployment missed the nearest offer deadline. A fresh order remained READY for a minute despite valid GPS updates. Worker metrics subsequently showed over 120 overdue jobs. With bounded reordering, Railway completed the signed order flow including nearest offer at 4.48s, reassignment at 37.18s from READY, rejection of late acceptance, moving SSE, grounded offline classification, delivery and terminal GPS privacy. The delay motivated priority for expired offers and first attempts, batched capacity reads and staggered retries for old empty areas.

The updated code passed all 15 local tests. In an isolated Docker network with PostgreSQL 16 and Redis 7, the SSE smoke run changed ETA from 794s to 31s. With 200 additional unmatched READY orders, 100 riders delivered all 300 benchmark orders by 45.714s. The final audit completed at 49.96s with 573 pings, zero reported assignment or capacity violations, zero errors and zero due jobs. This measurement is local.

### Earlier baseline

These measurements use the repository simulator. The official evaluator may use different clients, locations and timing. Each run used fresh fixtures. Railway results below were measured before the GPS privacy, worker health and surge update.

| Check | Observed result |
|---|---|
| Railway health and docs | PostgreSQL query and Redis ping passed, evaluation enabled, Swagger accessible |
| Contract | Fresh actor shapes, ownership, invalid input, idempotent retry and conflict, unpaid and illegal transitions checked |
| Payments | Valid signed event accepted, forgery rejected with 401, replay rejected with 409 |
| Dispatch | Nearest offer observed at 0.27s, reassignment at 30.4s, late acceptance rejected, four concurrent retries agreed on rider |
| SSE and support | ETA fell from 596s to 30s. In-transit at 57s of silence, offline by 61s with no ETA. Delivered state confirmed |
| Railway 300 orders / 100 riders | 300 verified, last delivery 72.958s, full audit 77.18s, 1,117 pings, zero reported errors or assignment/capacity violations |
| Railway 200 orders / 100 riders | DNS failure, then an unsuccessful run with 109 confirmed creates and zero confirmed READY. After connectivity recovered, 24 concurrent requests delivered 200/200 in 90.763s, full audit 97s, 950 pings and zero errors or violations |
| Railway GPS limit | 120 successful requests and one HTTP 429 for a fresh rider |
| Updated local code | 12 integration tests passed including admin JWT, dispatch races, batching, surge priority, terminal GPS privacy and worker health. SQLite simulation verified 300/300, last delivery 72.074s, audit 83.76s |

Live admin login and external model routing were not tested. The simulator checks observed assignments and final order state. It does not capture every internal transaction. The repository was publicly visible via the GitHub API, created 2026-12-26T17:25:34Z. Brief unlock time remains unknown.

## Historical local report · 26 December 2026

The deployment and Git notes below describe the earlier workspace only.
**Environment:** Windows + Docker Desktop `29.10.2` (WSL 2) + Docker Compose `v5.8.1`  
**Stack verified:** FastAPI `0.168.5` (Python 3.12 container), PostgreSQL `16-alpine`, Redis `7-alpine` (plus earlier local SQLite fallback verification on Python 3.14.3)  
**Secrets notice:** No secret values (`JWT_SECRET`, `ADMIN_KEY`, `WEBHOOK_SECRET`) are stored in this report. `.env` is ignored by `.gitignore` and `.dockerignore`.

---

## 1. Docker Compose Stack Status

| Service | Image | Status | Role |
|---|---|---|---|
| `postgres` | `postgres:16-alpine` | Healthy | Primary transactional database (orders, offers, payments, dispatch_jobs) |
| `redis` | `redis:7-alpine` | Healthy | GEO spatial index, 60s heartbeat sorted set, rider locations with TTL, Lua atomic rate limiting |
| `api` | `tomato-live-api` (built from `Dockerfile`) | Up (`0.0.0.0:8000->8000`) | FastAPI HTTP API + embedded durable dispatch worker |

Live `/health` response:

```json
{"status":"ok","database":"postgresql","location_store":"redis","eval_enabled":true,"embedded_worker":true}
```

> `.env` preserves `DATABASE_URL=sqlite:///./tomato.db` for standalone local non-Docker runs (matching `.env.example`); `compose.yaml` automatically injects `DATABASE_URL=postgresql://...` and `REDIS_URL=redis://redis:6379/0` into the `api` container. `tomato.db` was preserved untouched.

---

## 2. Verified Test Results — PostgreSQL 16 + Redis 7 (Docker Compose)

| Suite / Check | Result | Details |
|---|---|---|
| Docker & Docker Compose verification | **PASS** | Docker `29.10.2`, Compose `v5.8.1`, Engine `29.10.2` |
| `docker compose up --build -d` | **PASS** | All 3 containers built/started; Postgres & Redis healthy; API ready |
| Integration suite inside container (`docker compose exec -T api python -m unittest discover -v`) | **8 / 8 PASS** | `5.724s` (Python 3.12, matching production Dockerfile) |
| Live API endpoint suite (`verify_endpoints.py` against Postgres + Redis) | **51 / 51 PASS** | Verified `/`, `/docs`, `/health`, `/api/health`, admin auth, actor seeding, order create/idempotency/conflict/aliases, ownership & roles, webhook HMAC/whitespace/replay/amount, state transitions, cancellations, offers, acceptance, SSE (`Authorization` & `?token=`), terminal SSE close, and grounded support |
| Redis Lua atomic rate limiter check | **PASS** | 122 GPS pings sent for 1 rider: `120 × 200`, `2 × 429` (`last3: [200, 429, 429]`) |
| 300-order / 100-rider load simulator (`scripts/simulate.py`) | **PASS** | `300/300` created, ready, accepted, and server-verified delivered in **80.05s** (target: 120s); `853` GPS pings; `0` violations; `0` errors |
| Live non-terminal SSE smoke test (`scripts/smoke_live.py`) | **PASS** | `{"status": "PICKED_UP", "before_eta_seconds": 794, "after_eta_seconds": 31, "location_updated": true}` |
| PostgreSQL invariant audit (post-300-order run) | **PASS** | `CANCELLED: 1`, `DELIVERED: 301`, `payments: 301`, `offers: 301 ACCEPTED`, `0` duplicate accepted/pending offers, `0` unpaid delivered, `0` amount mismatches, `0` riders over capacity, `0` leftover dispatch jobs, `0` rows in `local_locations` (proves 100% GPS routed to Redis) |
| Redis state check (post-300-order run) | **PASS** | `ZCARD tomato:geo = 102`, `ZCARD tomato:seen = 102`, `DBSIZE = 118` (2 Bengaluru test riders + 100 Hyderabad simulator riders); rate-limit keys auto-expired via TTL; Lua cleanup subsequently pruned aged entries (>300s) down to `2` (`tomato:geo = 2`, `tomato:seen = 2`) |
| Container API error log scan | **PASS** | `0` matches for `ERROR|Traceback|Exception|failed` |
| Browser verification | **PASS** | `http://127.0.0.1:8000/` (200), `/health` (200, confirms `postgresql` & `redis`), `/docs` (200, Swagger UI left open) |

### Raw Simulator Output (PostgreSQL 16 + Redis 7)

```json
{
  "pings": 853,
  "created": 300,
  "ready": 300,
  "accepted": 300,
  "verified_delivered": 300,
  "target_orders": 300,
  "riders": 100,
  "seconds": 80.05,
  "double_assignment_or_capacity_violations": [],
  "errors": [],
  "total_errors": 0
}
```

---

## 3. Earlier Local SQLite Fallback Results (Preserved)

| Suite / Check | Result | Details |
|---|---|---|
| Integration tests (pre-fix, Python 3.14) | **7 / 7 PASS** | `2.849s` |
| Integration tests (post-fix, Python 3.14) | **8 / 8 PASS** | `2.826s` |
| Live API endpoint checks (pre-fix) | **51 / 52 PASS** | Caught whitespace-in-`X-Signature` returning `401` |
| Live API endpoint checks (post-fix) | **51 / 51 PASS** | All checks passing |
| Live SSE smoke test | **PASS** | `before_eta_seconds: 794 → after_eta_seconds: 31` |
| 300-order / 100-rider simulator (pre-fix, SQLite) | **PASS** | `300/300` delivered in `31.03s`, `441` pings, `0` violations, `0` errors |
| 300-order / 100-rider simulator (post-fix, isolated SQLite) | **PASS** | `300/300` delivered in `27.55s`, `495` pings, `0` violations, `0` errors |

---

## 4. Code Changes Preserved (API Contract Unchanged)

No additional bugs were discovered during PostgreSQL + Redis testing. Previous fixes remain intact:

1. **`app/security.py`** — Normalized whitespace around keys/values in `X-Signature` parsing and lowercased `v1` hex digest before `hmac.compare_digest`.
2. **`app/service.py`** — Computed `DISPATCH_WAIT` from `order["ready_at"] or order["updated_at"]` and removed unused `elapsed` variable.
3. **`app/dispatch.py`** — Passed transaction snapshot `now` into `compatible_route(tx, rider, order, now)`.
4. **`app/main.py`** — Closed `locations.redis` cleanly in FastAPI lifespan shutdown.
5. **`tests/test_api.py`** — Added `test_webhook_header_whitespace_and_dispatch_wait`.

---

## 5. Pending / Skipped Tests

- [ ] **Optional OpenAI-compatible LLM support routing** — Not tested (`SUPPORT_MODEL` / `SUPPORT_API_KEY` not configured; deterministic grounded tool router verified).
- [ ] **Production Railway deployment verification** — Not yet deployed (needs GitHub repo push + Railway PostgreSQL/Redis services + HTTPS URL smoke & 300-order simulator).
- [ ] **Note on `tests/test_api.py` database:** The unit test suite intentionally creates an isolated temporary SQLite DB per test method. Real PostgreSQL 16 + Redis 7 behavior was verified via `verify_endpoints.py`, `scripts/simulate.py` (300 orders / 100 riders), `scripts/smoke_live.py`, the Redis Lua rate-limit test, and direct `psql` / `redis-cli` audits.

---

## 6. GitHub & Railway Readiness Check

- **Secrets hygiene:** Zero occurrences of `WEBHOOK_SECRET` value in any source, script, test, config, or markdown file.
- **Ignore files:** `.gitignore` excludes `.env`, `.env.*` (keeping `!.env.example`), `.venv/`, `__pycache__/`, `*.db`, `*.db-*`. `.dockerignore` excludes `.git`, `.env`, `.venv`, `*.db*`, `__pycache__`, `*.pyc`, `test-results*`.
- **Git status:** `git` is installed; repository is **not yet initialized** (`.git` absent), nothing committed or pushed.
- **Deployment configs ready:** `Dockerfile` (Python 3.12-slim, non-root `tomato` user, respects `$PORT`), `railway.toml` (`/health` readiness check), `compose.yaml` (Postgres 16 + Redis 7 + API), and `.github/workflows/verify.yml` (runs unit tests + Docker Compose + SSE smoke + 300-order load test).
- **Non-blocking warning:** `StarletteDeprecationWarning: Using httpx with starlette.testclient is deprecated; install httpx2 instead.` appears only during `unittest` runs.
- **Before deploying to Railway:** Set `PRODUCTION=true`, `EVAL_ENABLED=true`, `RUN_WORKER=true`, managed `DATABASE_URL` and `REDIS_URL`, the evaluator's `WEBHOOK_SECRET`, and fresh strong random values for `JWT_SECRET` (≥32 chars) and `ADMIN_KEY` in Railway service variables (never commit `.env`).

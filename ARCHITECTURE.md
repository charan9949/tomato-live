# Tomato Live architecture

## System overview

```mermaid
flowchart LR
  C[Customer] --> API[FastAPI JWT / validation]
  R[Restaurant] --> API
  D[Rider] --> API
  P[Mock payment provider] --> API
  API --> PG[(PostgreSQL: orders, offers, payments, jobs)]
  API --> GEO[(Redis GEO + heartbeat)]
  PG --> W[Async dispatch worker]
  W --> GEO
  W --> PG
  C --> SSE[SSE tracking gateway]
  SSE --> PG
  SSE --> GEO
  C --> S[Support tool router]
  S --> PG
  S --> GEO
```

The default deployable is one FastAPI container plus PostgreSQL and Redis. The API starts a dedicated background worker thread at process startup; there is no dispatch in an HTTP handler. For separate processes, set RUN_WORKER=false on the API and run `python -m app.worker` as a separate service with the same environment and databases. Both modes use a durable relational job queue; separate workers may coexist safely. Redis is the spatial index and ephemeral location store, not the source of truth for assignments.

## Modules

| Module | Responsibility |
|---|---|
| app/main.py | HTTP API, dependency injection, SSE, rate limit, lifespan |
| app/security.py | JWT, role/ownership helpers, webhook signatures |
| app/schemas.py | Pydantic validation and coordinate aliases |
| app/db.py | Schema, transaction boundaries, pooling, SQLite dev fallback |
| app/service.py | Order lifecycle, payment, actor fixtures, acceptance, tracking |
| app/dispatch.py | Durable dispatcher, retries, offer timeout and capacity |
| app/geo.py | Redis GEO/heartbeats and Haversine |
| app/support.py | Tool calls, delay reasons, optional model routing |
| app/worker.py | Standalone background worker |
| scripts/simulate.py | HTTP load simulator |
| tests/test_api.py | Local integration tests |

## Data model

```mermaid
erDiagram
  ACTORS ||--o| RESTAURANTS : profile
  ACTORS ||--o{ ORDERS : customer
  ACTORS ||--o{ ORDERS : rider
  RESTAURANTS ||--o{ ORDERS : restaurant
  ORDERS ||--o{ OFFERS : has
  ACTORS ||--o{ OFFERS : receives
  ORDERS ||--o| DISPATCH_JOBS : queued
  ORDERS ||--o{ PAYMENTS : payment_events
  ACTORS ||--o| LOCAL_LOCATIONS : dev_only
```

- actors: id (PK), role, capacity.
- restaurants: id (FK to actor), lat/lng.
- orders: id (PK), owner IDs, nullable rider, status, total_cents, paid, points, timestamps, unique(customer_id,idem_key), payload hash.
- offers: id (PK), order ID, rider ID, state, created_at, expires_at. PostgreSQL/SQLite support partial unique indexes for only one pending and only one accepted offer per order.
- dispatch_jobs: order_id (PK/FK), run_at, indexed due jobs.
- payments: unique event ID, order ID, amount, received timestamp; order paid flag prevents distinct-event double payment.
- Redis keys: tomato:geo spatial index, tomato:seen sorted-set heartbeat timestamps, tomato:loc:<rider> latest coordinates and seen_at with TTL. tomato:rate:<minute>:<actor>:<kind> holds per-actor fixed-window counts.
- SQLite local_locations table mirrors GPS for local development only.

## State machine

```mermaid
stateDiagram-v2
  [*] --> PLACED
  PLACED --> ACCEPTED: restaurant / paid only
  ACCEPTED --> READY: restaurant / queue job
  READY --> PICKED_UP: assigned rider
  PICKED_UP --> DELIVERED: assigned rider
  PLACED --> CANCELLED
  ACCEPTED --> CANCELLED
  READY --> CANCELLED
```

Customer and restaurant can cancel before pickup; admin can perform authorized transitions but cannot bypass payment/state invariants. Repeating the identical status is idempotent for that authorized role. Illegal skips, backwards changes, and cancellation after pickup are rejected. Cancellation clears pending jobs and offers, freeing reservation; delivered or cancelled orders no longer consume rider capacity. Refunds are outside the mock payment contract.

## Dispatch and concurrency

1. READY transaction changes order state and inserts (or updates) the queue job atomically.
2. Worker polls due jobs (every ~250ms when idle), in a database transaction. PostgreSQL uses transaction-scoped advisory lock 640027; SQLite development uses BEGIN IMMEDIATE. All state-changing and assignment transactions acquire this same lock before reading or writing invariants.
3. The worker confirms the order is READY and unassigned, expires stale offers and gets online riders in distance order. It skips recently tried riders and checks capacity in batches of 64. Active load includes assigned READY/PICKED_UP orders and unexpired reservations. A pending offer schedules its own expiry. Retries normally run after two seconds. Orders waiting at least a minute with no nearby riders retry every 12–18 seconds to avoid flooding the queue. A rider entering an empty area may therefore wait up to one retry interval before an old order appears. Recently tried riders enter a 120-second cooldown.
4. Acceptance obtains the same transaction lock, validates rider identity, offer ownership, deadline and state, order availability, rider freshness and the capacity counter (excluding the offer itself), then sets offer ACCEPTED and order.rider_id atomically; queue job is removed. A duplicate acceptance by the same rider is idempotent; acceptance after deadline is rejected even if the worker has not processed expiry.
5. Since no two write transactions can evaluate the invariant concurrently, one order cannot be assigned twice and no rider can exceed capacity. Partial unique indexes backstop the offer constraints. Failed transactions roll back; jobs survive restarts.

### Location and real-time

Each 5-second ping atomically updates Redis GEO, a heartbeat sorted set and an expiring coordinate hash. A Lua script reads nearby riders and filters stale heartbeats in one Redis operation. Pipelined hash reads confirm the latest distance and freshness. If no online GEO candidates appear, the worker checks recent heartbeats in batches of 256 and applies the same distance and freshness rules. This fallback can cost a scan of the active fleet in empty areas. The worker counts successful recoveries in the health response. A scheduled Lua cleanup prunes aged members. The normal GPS path for a rider JWT skips relational queries and stores only the latest location.

A failed dispatch transaction rolls back its changes. The worker defers the same job by five seconds only if its original queue timestamp still matches, so it cannot recreate cancelled jobs. Health reports seconds since a successful poll, the last decision and exception class, and failure counts without disclosing order data.

SSE subscribers receive a full 1-second snapshot. This is a pull-based server stream, so reconnects need no replay offset; status and ETA reflect current authoritative data. SSE does not keep a DB connection open between events. The approximate ETA uses straight-line distance, a road factor, a mean speed and the pickup leg when needed. It becomes null for offline/unassigned riders and zero after delivery.

### Payment

Verify HMAC over timestamp and original raw body before JSON parsing. Compare via constant-time comparison; reject stale timestamps, bad signatures, incorrect amount, cancelled order, repeated event IDs, and already-paid order. Inside the transaction, store event and mark order paid together. Store money as integer cents; order states are accepted only after successful payment. This is a mock provider; payment refund/reconciliation are future features.

### Support tools

`get_order_tracking` obtains current status/location/ETA after ownership checks.
`classify_delay_reason` maps real state, payment flag, assignment, en-route stage and stale pings to a reason code. It does not pretend to know traffic, a promised SLA or a hidden cause. A deterministic intent router selects "where" or "delay." Optional model function selection uses an allowlisted tool schema, no database records are sent to the model, and all rendered facts come from the tools, not model prose. The tool result trace is returned for audit.

## Trade-offs and limits

- The city-wide write lock is deliberately straightforward and correct for this exercise; it serializes assignments/status transitions and can be a bottleneck at higher throughput. Production growth: use per-order row locks, lock rider rows in a fixed order, advisory partitions by zone, a carefully indexed capacity ledger, and SKIP LOCKED job claiming. Prove invariants before removing the global lock.
- SQLite local tests validate behavior but are not a substitute for PostgreSQL/Redis deployment testing. PostgreSQL uses a connection pool to limit concurrent connections.
- Current queue polls instead of using Redis Streams/Kafka. The transactional outbox prevents state/job mismatch; notification-based wakeups would reduce polling.
- SSE uses one-second snapshots rather than Redis pub/sub fan-out; for many concurrent customers, replace per-client DB reads with a shared per-order fan-out gateway and reconnect replay.
- Offline detection is effective on candidate query and tracking; this design does not auto-reassign an already accepted rider if they subsequently disappear. Operational intervention can cancel before pickup. An expired offer is always requeued.
- Capacity counts orders. BATCH_ROUTE_KM optionally groups orders by pickup and delivery proximity. This heuristic does not calculate road routes.
- With fewer than 16 due jobs, dispatch uses queue order. During surges, expired offers and first attempts take priority. Every fourth turn serves the oldest due job. Among remaining retries the oldest due job goes first once a second overdue, otherwise the oldest READY timestamp in a 16-job window wins. The worker preserves nearest-rider ordering and capacity checks.
- DELIVERED and CANCELLED snapshots omit GPS values, including in support tool results. Health checks report embedded worker thread liveness. A live thread alone cannot prove jobs are progressing.
- Auth has JWT-based fixture identities and admin key, but production user onboarding/password reset/revocation are omitted. Eval fixture endpoint must remain enabled only for the contest. Public deployment should limit abuse and monitor cost.
- Rate limiter is per actor fixed-window: 120 GPS requests/min and 1200 other authenticated API requests/min. A Redis Lua operation is atomic; local fallback is process-local. Anonymous eval/webhook routes aren't rate-limited (webhook requires a valid signature); put an edge limit and access controls on them outside the contest.
- ETA uses no real-time road or traffic information. Support reasons are observed conditions, not verified causation.

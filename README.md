# Tomato Live

A backend for asynchronous food-order dispatch, payment gating, rider GPS pings, and live order tracking. Built for the Tomato Live Round 2 backend brief.

[Railway API docs](https://tomato-live-production-2ed206a7.up.railway.app/docs) · [Health](https://tomato-live-production-2ed206a7.up.railway.app/health) · [Test evidence](VERIFICATION_REPORT.md)

Run `python -m scripts.check_contract --url <base-url>` with the test provider's `WEBHOOK_SECRET` in the process environment. This creates new actors and a paid test order, waits for a real offer timeout and offline cutoff, and verifies tracking privacy after delivery. Allow at least 100 seconds. Keep other tests away from its coordinates. For load tests use `python -m scripts.simulate --url <base-url> --orders 300 --riders 100 --timeout 120 --center -29.7 124.8`. Choose a separate area for each run. Test records persist.

## Quick start (Windows / macOS / Linux)

### Option A — Docker: PostgreSQL + Redis (recommended)

1. Install Docker Desktop (or Docker Engine with Compose).
2. Extract the ZIP and open the terminal **inside** the `tomato-live` directory.
3. Copy `.env.example` to `.env`. PowerShell: `Copy-Item .env.example .env`; bash: `cp .env.example .env`.
4. Set `WEBHOOK_SECRET` in `.env` to your evaluator-provided mock secret. Replace `JWT_SECRET` and `ADMIN_KEY` with random values. Keep `EVAL_ENABLED=true` for testing. Do not commit this file.
5. Start:

```sh
docker compose up --build -d
docker compose logs -f api
```

Open http://localhost:8000/docs and http://localhost:8000/health. The health response should report PostgreSQL and Redis.

Stop with `docker compose down`. Add `-v` only if you deliberately want to erase local test data.

### Option B — fast local development (SQLite, no Redis server)

Python 3.12 recommended. SQLite is convenient for tests and small demos, **not the production stack**.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
# Edit .env and set WEBHOOK_SECRET before continuing
python -m uvicorn app.main:app --env-file .env --reload
```

On macOS/Linux use `source .venv/bin/activate` and `cp .env.example .env`.

Generate a strong random secret with `python -c "import secrets; print(secrets.token_urlsafe(48))"` (run twice for JWT and admin).

## Exact required API contract

All protected HTTP endpoints use `Authorization: Bearer <token>`. Use `/docs` to see validation and try requests. IDs are strings (UUIDs). Coordinates are decimal degrees. Money is expressed in ordinary currency units (e.g., 250.00), stored internally as integer cents. Successful create is 201, retry with the same payload and key is 200; reusing the key for a different payload returns 409.

| Method | Route | Actor | Purpose |
|---|---|---|---|
| POST | /api/eval/actors | none, env-gated | Create test riders, restaurants, customers |
| POST | /api/auth/admin | X-Admin-Key | Issue admin JWT |
| POST | /api/orders | customer/admin | Create an order, Idempotency-Key required |
| POST | /api/orders/{id}/status | owner by role/admin | Legal transitions |
| GET | /api/orders/{id} | order owner/admin | Read order |
| POST | /api/riders/{id}/location | same rider/admin | Fresh GPS ping |
| GET | /api/riders/{id}/offers | same rider/admin | Active offered orders |
| POST | /api/riders/{id}/offers/{offerId}/accept | same rider/admin | Claim offer |
| GET | /api/orders/{id}/track | order owner/admin | Server-sent events |
| POST | /api/payments/webhook | signed provider | Payment success |
| POST | /api/support/ask | order owner/admin | Tool-grounded status/reason |
| GET | /health | none | Dependency health |

### Test logins / actor fixtures

There are **no committed passwords**. Enable the evaluation hook with `EVAL_ENABLED=true` and POST:

```json
{"riders":2,"restaurants":1,"customers":1,"near":{"lat":17.44,"lng":78.39},"rider_capacity":2}
```

Response shape:

```json
{
  "riders":[{"id":"<rider-id>","token":"<JWT>","capacity":2}],
  "restaurants":[{"id":"<restaurant-id>","token":"<JWT>"}],
  "customers":[{"id":"<customer-id>","token":"<JWT>"}]
}
```

Use real values from the response, not the placeholders. Test riders are initially online at the supplied coordinates; they go offline after 60 seconds without pings. Locations can subsequently be updated. The evaluation hook is intentionally open only when enabled; for a normal public service disable it and implement controlled onboarding. JWT tokens expire in seven days and can be recreated via the fixture hook. Admin login: POST /api/auth/admin with `X-Admin-Key: <ADMIN_KEY>`; copy the returned token.

### Manual walkthrough in Swagger UI

1. Call `POST /api/eval/actors` with the example above; copy the customer, restaurant, and rider IDs and tokens.
2. Click **Authorize** and paste the customer token (Swagger applies Bearer automatically). POST /api/orders with a unique `Idempotency-Key` (e.g. demo-order-001) and:

```json
{"restaurant_id":"<restaurant-id>","pickup":{"lat":17.44,"lng":78.39},"delivery":{"lat":17.45,"lng":78.41},"total":250}
```

`pickup` may be omitted to use the restaurant coordinates. Delivery coordinates are required. Alternatively, supply total using `amount`, or line items with `price` and `quantity`; common flattened pickup/delivery lat/lng variants are accepted. Do not assume arbitrary unlisted payload fields are supported. Save the returned order ID.

3. Sign the payment webhook with the exact raw JSON bytes. The simulator handles signing automatically; for a single order run:

```powershell
$env:WEBHOOK_SECRET="YOUR_EVALUATOR_PROVIDED_TEST_VALUE"
python scripts/pay_order.py --url http://localhost:8000 --order-id YOUR_ORDER_ID --amount 250
```

For Linux/macOS use `export WEBHOOK_SECRET='YOUR_EVALUATOR_PROVIDED_TEST_VALUE'`. The mock provider's prescribed test secret belongs in deployment **environment variables**, never a source file. Signature is HMAC-SHA256(secret, `<unix timestamp>.<raw request body>`), sent as `X-Signature: t=<unix seconds>,v1=<hex>`. Timestamp must be within five minutes. Invalid signature => 401; duplicate event ID or already-paid order => 409; amount mismatch => 409. Replays do not produce additional payment effects.

4. Authorize the **restaurant** token and POST /api/orders/{id}/status with `{"status":"ACCEPTED"}`, then `{"status":"READY"}`. Before payment, ACCEPTED returns 409. READY queues a dispatch job, not a rider assignment.
5. Authorize a **rider** token, POST /api/riders/{id}/location every five seconds using `{"lat":17.44,"lng":78.39}`. GET /api/riders/{id}/offers returns `{"offers":[{"offer_id":"...","order_id":"..."}]}`. If rider A is not offered, find rider B's offer. Accept within 30 seconds using POST /api/riders/{id}/offers/{offerId}/accept (no body).
6. As the assigned rider, update the order to PICKED_UP, then DELIVERED.
7. As customer, GET the order to see `id`, `status`, `total`, rider assignment, and payment status.
8. As customer, POST /api/support/ask with:

```json
{"order_id":"<order-id>","question":"why is it late?"}
```

The response includes the factual status, delay reason, answer, ETA and tool calls. A second question can be "where is my order?".

Optional: set `SUPPORT_MODEL`, `SUPPORT_API_KEY`, and `SUPPORT_API_BASE` for an OpenAI-compatible function-calling model. Only the question (not database records or rider coordinates) is sent to this provider. The model selects an allowed tool/intent; the backend always executes both authorized data tools and renders the response from real results, never model prose. If the provider fails, the deterministic router continues working. Model configuration can incur costs and is not necessary for the demo.

### SSE tracking

Subscribe as the owning customer, restaurant, assigned rider or admin:

```sh
curl -N -H "Authorization: Bearer YOUR_CUSTOMER_JWT" http://localhost:8000/api/orders/YOUR_ORDER_ID/track
```

Every second the server sends a full JSON snapshot in an SSE `data:` message, including `order_id`, `status`, `rider_id`, `location` / `rider_location` (lat/lng/seen_at/online), `eta_seconds`, `eta_minutes`, timestamps. If no assigned rider or fresh GPS, ETA is null. An arrived order has ETA 0. Terminal states emit one final snapshot and close. A native EventSource may use `?token=JWT` if necessary, but the Authorization header is safer because URL tokens may appear in logs. Never share tracking links containing tokens.

ETA uses Haversine distance, a 1.25 road factor, configured 22 km/h average speed, and pickup leg if not picked up. It is an approximation, not traffic-aware.

### Error format

All application errors have the same envelope:

```json
{"error":{"code":"ILLEGAL_TRANSITION","message":"Cannot move PLACED to READY."}}
```

Validation failures add `details`. 401 invalid auth/signature, 403 ownership/role, 404 unknown resource, 409 conflict, 422 validation, 429 rate limit.

## Tests and simulator

Run integration tests (SQLite, no external service):

```sh
python -m unittest discover -v
```

They assert concurrent idempotent creation, payment gate, signature and event-ID replay checks, role checks, parallel dispatch worker races, no duplicate accepted offer, capacity reservations, expiry/reassignment, stale GPS, cancellation, terminal SSE, and grounded support.

Run the HTTP simulator against the running API with EVAL_ENABLED=true and the same mock webhook secret in the simulator environment. It creates actual test records and completes deliveries.

```sh
python scripts/simulate.py --url http://localhost:8000 --riders 100 --orders 200
python scripts/simulate.py --url http://localhost:8000 --riders 100 --orders 300 --timeout 120
```

Wait at least 61 seconds between separate fixture runs on the same deployment so previous riders stop being online. The simulator seeds actors, creates and pays orders concurrently, pings moving riders every five seconds, accepts offers, picks up and delivers, audits final server-side assignments, and reports errors/violations. Run only against your own test deployment. It is not an independent proof of every invariant; the transaction logic and integration tests provide another layer.

Run a non-terminal tracking smoke test with the same environment secret: `python -m scripts.smoke_live --url http://localhost:8000`. The included GitHub Actions workflow runs tests and both real-service checks on push.

## Deployment: Railway (Docker + persistent managed services)

See DEPLOYMENT.md for full steps. Use paid or otherwise reliably always-on hosting if necessary: the contest requires the public URL to stay alive through 31 January. Do not use an expiring database or sleeping/free plan unless you have checked the deadline and app availability.

## Feature status

| Requirement | Implemented | Verification status |
|---|---|---|
| M1 JWT roles, validation, error format | Yes | Local integration tests |
| M2 state machine, idempotency | Yes | Concurrent local test |
| M3 Redis GEO and 60-second heartbeat | Yes, SQLite fallback | Railway rider online at 57s and offline by 61s |
| M4 Durable queue worker, capacity, nearest rider, expiration | Yes | Local races and Railway simulator, see report |
| M5 SSE, GPS and ETA | Yes | Railway GPS movement changed ETA from 596 to 30 seconds |
| M6 HMAC payment, event ID replay and payment gate | Yes | Local tests |
| M7 grounded support via callable tools, ops reason code | Yes, deterministic router + optional model tool selection | Local data-grounding tests; no external LLM by default |
| G1 Integration tests | Yes | `python -m unittest discover -v` |
| G2 200-order/100-rider simulator | Yes | See TEST_RESULTS.md |
| Bonus Rate limit | Yes | Per actor, Redis fixed window; local fallback |
| Bonus Route proximity batching | Optional | Set BATCH_ROUTE_KM=2; proximity heuristic, not optimal routing |
| Bonus Surge-aware assignment | Prioritize expiring offers and fresh orders under load, reserve every fourth turn for oldest due job | Local backlog and regression tests |

## AI usage log

- Antigravity assisted during the earlier project work. Codex reviewed the official brief, ran isolated local and Railway tests, and updated dispatch prioritization, GPS privacy, worker health, tests and documentation.

- ChatGPT drafted the initial architecture, source code, tests, simulator and documentation from the supplied competition brief.
- ChatGPT ran the available local integration tests and a local load simulator; see TEST_RESULTS.md for actual results.
- The support endpoint uses deterministic intent classification and real application tool calls; it does not invent facts or require a third-party LLM key. Optional model tool selection is implemented but not tested against a real provider.
- Before submitting, personally review the implementation, run the commands, confirm the deployed API, and document any changes or further AI assistance. Do not claim independent authorship or understanding until that is accurate.

See [ARCHITECTURE.md](ARCHITECTURE.md) and [WALKTHROUGH.md](WALKTHROUGH.md).

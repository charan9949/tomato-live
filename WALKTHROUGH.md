# 20-minute AI walkthrough preparation

Read the actual code in order: main.py → schemas.py → security.py → db.py → service.py → dispatch.py → geo.py → support.py. Run a real order manually and explain every request. These are study prompts, not claims to memorize if you cannot explain them.

## 1. What did you build?

Tomato Live is a FastAPI backend for ordering, payment, asynchronous rider dispatch, real-time customer tracking and grounded order support. PostgreSQL stores permanent order and assignment state. Redis stores current GPS and heartbeat index. A queue worker consumes durable jobs separately from HTTP requests.

## 2. How do you prevent double assignment?

All order/offer/capacity mutations use a transaction with a PostgreSQL transaction-scoped advisory lock (one city). The accept function checks offer state, expiry, current order and rider capacity under the lock, updates both records in one transaction, and deletes the queue job. One accepted-offer partial unique index is an extra safeguard. The active load counts assigned READY/PICKED_UP orders plus outstanding unexpired reservations, excluding the currently accepted reservation. Two workers cannot make conflicting decisions simultaneously.

Follow-up: why not just check capacity in Python? A separate check and later write can race across processes. The database transaction makes this check-and-update atomic across application instances.

## 3. What happens when a rider accepts after timeout?

The API checks `expires_at <= now` inside its transaction, even if the polling worker has not changed the offer state yet. It rejects with 409 OFFER_EXPIRED. The worker marks the old offer expired and chooses the next online nearby rider who has capacity. The prior rider is excluded for a cooldown to avoid endless repeat offers. On a successful retry of the exact accepted offer by the same rider, the API returns the existing order without a second assignment.

## 4. How do GPS writes scale?

Each ping updates Redis GEO and sorted heartbeat index plus the rider's latest coordinates in an atomic pipeline. The valid rider JWT skips a relational lookup in the normal production GPS path. Nearby queries use the spatial index and age-filter candidates; a rider is offline after 60 seconds of silence. Redis stores one latest record per rider, not every ping. Old members are pruned safely. This avoids constant updates to the orders table.

## 5. Why an async dispatch worker?

The restaurant's READY request only changes order status and inserts a job in the same transaction. It doesn't search for the rider or wait. A dedicated worker thread/process polls the durable queue, offers the job and re-schedules it at expiry. If the worker crashes, committed jobs remain available; unfinished transactions roll back.

## 6. How is idempotency implemented?

Uniqueness of (customer_id, Idempotency-Key) in the database plus a canonical request hash. Same key and same payload gives the original order ID. Same key and different payload returns 409, preventing hidden duplicate orders. A test sends eight parallel requests and checks one ID.

## 7. How do payment signatures work?

The provider signs exact raw payload bytes prefixed by timestamp and a period, using HMAC-SHA256. I compare the expected hex digest using constant-time comparison. Timestamps outside five minutes are rejected. A unique event ID and the paid flag prevent repeated effects, while checking amount against total. Before payment, the order cannot go from PLACED to ACCEPTED.

## 8. How do roles work?

Each evaluation actor gets a signed JWT with subject, role, issue and expiration time. JWT signature is verified before a protected API operation. A customer cannot read another customer's order; a rider cannot accept another rider's offer; the restaurant can only update owned orders to ACCEPTED/READY; the assigned rider can perform pickup and delivery. Admin can manage resources but can't bypass state invariants.

## 9. Why SSE instead of WebSocket?

Tracking is one-way server-to-customer. SSE is naturally HTTP-compatible and easy to inspect in curl. It emits a full snapshot once per second, so reconnects don't need incremental replay. No client location is needed on the tracking connection; riders POST GPS independently. For larger scale, a Redis pub/sub gateway would reduce database reads and stream updates as soon as they occur.

## 10. How is ETA estimated?

Calculate Haversine straight-line distance; include pickup leg if order is assigned but not yet picked up. Multiply by 1.25 as a road length approximation, divide by configured average speed 22 km/h and convert to seconds. It's not traffic-aware. No reliable GPS means ETA is null; delivered means zero.

## 11. What is AI support?

The support router uses application tools to retrieve real order tracking and classify observed delay reasons. The answer is rendered from those authorized tool results. No missing status, ETA, traffic condition or delay cause is invented. The default routing is deterministic; optionally a configured OpenAI-compatible model chooses a function using the same allowlist. The final answer remains grounded even if the model fails.

## 12. What would you do next?

Replace the coarse write lock with order/rider row locks, a partitioned queue and an explicit capacity ledger. Implement automatic recovery for an assigned offline rider, traffic-aware routing, refunds/settlement reconciliation, production auth onboarding, and realtime fan-out. Add integration tests against PostgreSQL/Redis CI and monitor queue wait and assignment latency. Do not describe unimplemented features as completed.

## Practice checklist

- [ ] Show /docs and /health.
- [ ] Create actor tokens; use them in Swagger.
- [ ] Create same order twice with same idempotency key.
- [ ] Show unpaid acceptance fails, then sign payment and accept.
- [ ] READY queues a job; inspect get offers; accept within 30 seconds.
- [ ] Let a different offer expire and see reassignment.
- [ ] Demonstrate GPS and SSE ETA change.
- [ ] Ask “where is my order?” and “why is it late?”.
- [ ] Explain the exact transaction lock and active_load SQL.
- [ ] Run tests and load simulator.
- [ ] Explain each limitation without pretending that a local test is a deployed test.

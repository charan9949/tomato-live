# Verified local results — 26 December 2026

Executed using Python 3.12, FastAPI, Uvicorn and the SQLite development fallback. PostgreSQL/Redis, Docker and the external model provider were not available for execution in this workspace. Their code and deployment configuration are included; verify them before submission. Results below are from this implementation, not the official contest evaluation.

## Integration suite

Command: `python -m unittest discover -v`

Seven tests passed:
- test_dispatch_parallel_capacity_and_delivery
- test_idempotency_and_auth
- test_offer_timeout_moves_to_next_rider
- test_offline_and_cancellation
- test_payments_and_state_machine
- test_rate_limit_and_admin
- test_validation_and_grounded_support

Final suite run: 7 tests, 3.316 seconds, OK.

## Live HTTP simulation

Each run used its own fresh SQLite database and long-running FastAPI API with its dedicated dispatch worker; each used a real HTTP client, not method mocks.

| Metric | 200-order run | 300-order run |
|---|---:|---:|
| Simulated riders | 100 | 100 |
| Created orders | 200 | 300 |
| READY orders | 200 | 300 |
| Accepted orders | 200 | 300 |
| Server-verified DELIVERED orders | 200 | 300 |
| GPS pings | 395 | 540 |
| Elapsed time (sec) | 38.62 | 51.03 |
| Reported assignment/capacity violations | 0 | 0 |
| Reported errors | 0 | 0 |

The evaluator's 300-in-120-seconds target was met on the local simulated scenario, not yet on public hosted infrastructure. The simulator accelerates delivery to exercise dispatch throughput; it is not a real-world delivery time benchmark. Results depend on machine/network/load and should be reproduced with PostgreSQL/Redis using the included CI or Docker Compose.

## Live non-terminal SSE smoke

Command: `python -m scripts.smoke_live --url http://localhost:8767` (with local mock secret in environment).

Response: `{"status":"PICKED_UP","before_eta_seconds":794,"after_eta_seconds":31,"location_updated":true}`

Changed position reached the stream and lowered ETA. This verifies an actual HTTP stream with an in-flight GPS update on the local server.

## Remaining verification

- Deploy PostgreSQL + Redis with the supplied Dockerfile; run `/health`, full 300-order simulator, and live SSE smoke against deployed HTTPS.
- Confirm exact evaluator fixture configuration and webhook secret in deployment environment.
- Optional model routing and proximity-batching mode are implemented but not validated against external provider/production load.
- Run GitHub Actions (included), which uses Docker Compose to exercise actual Postgres/Redis.
- Confirm public GitHub repository and live URL work in incognito and will stay active through January 31.

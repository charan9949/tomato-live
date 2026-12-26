"""Integration tests exercise real HTTP routing and durable queue transactions."""
import concurrent.futures
from decimal import Decimal
import hashlib
import hmac
import json
import tempfile
import time
import unittest
import uuid
from dataclasses import replace
from fastapi.testclient import TestClient
from app.config import Settings
from app.main import create_app

SECRET = "integration-test-secret"
NEAR = {"lat": 17.44, "lng": 78.39}
DROP = {"lat": 17.45, "lng": 78.41}


class Integration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = replace(Settings(), database_url=f"sqlite:///{self.tmp.name}/test.db",
                         redis_url="", webhook_secret=SECRET, eval_enabled=True,
                         run_worker=False, rate_limit=False, offer_seconds=1, production=False)
        self.app = create_app(self.s)
        self.ctx = TestClient(self.app)
        self.client = self.ctx.__enter__()
        self.worker = self.app.state.dispatcher
        self.actors = self.client.post("/api/eval/actors", json={
            "riders": 2, "restaurants": 1, "customers": 2, "near": NEAR, "rider_capacity": 1
        }).json()
        self.riders = self.actors["riders"]
        self.rest = self.actors["restaurants"][0]
        self.cust = self.actors["customers"][0]
        # Rider 0 is unambiguously nearest.
        self.client.post(f"/api/riders/{self.riders[1]['id']}/location", headers=self.h(self.riders[1]),
                         json={"lat": 17.47, "lng": 78.42})

    def tearDown(self):
        self.ctx.__exit__(None, None, None)
        self.tmp.cleanup()

    def h(self, actor, **extra):
        return {"Authorization": "Bearer " + actor["token"], **extra}

    def create(self, key=None):
        return self.client.post("/api/orders", json={"restaurant_id": self.rest["id"],
            "delivery": DROP, "pickup": NEAR, "total": 250}, headers=self.h(
            self.cust, **{"Idempotency-Key": key or str(uuid.uuid4())}))

    def webhook(self, oid, event_id=None, secret=SECRET, timestamp=None, amount=250):
        raw = json.dumps({"id": event_id or str(uuid.uuid4()), "type": "payment.succeeded",
                          "data": {"order_id": oid, "amount": amount}}).encode()
        t = int(time.time()) if timestamp is None else timestamp
        sig = hmac.new(secret.encode(), str(t).encode()+b"."+raw, "sha256").hexdigest()
        return self.client.post("/api/payments/webhook", content=raw,
                                headers={"X-Signature": f"t={t},v1={sig}", "Content-Type": "application/json"})

    def status(self, oid, status, actor=None):
        return self.client.post(f"/api/orders/{oid}/status", headers=self.h(actor or self.rest), json={"status": status})

    def ready(self):
        r = self.create()
        self.assertEqual(r.status_code, 201, r.text)
        oid = r.json()["id"]
        self.assertEqual(self.webhook(oid).status_code, 200)
        self.assertEqual(self.status(oid, "ACCEPTED").status_code, 200)
        self.assertEqual(self.status(oid, "READY").status_code, 200)
        return oid

    def offers(self, rider):
        return self.client.get(f"/api/riders/{rider['id']}/offers", headers=self.h(rider)).json()["offers"]

    def accept(self, rider, offer):
        return self.client.post(f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept", headers=self.h(rider))

    def test_idempotency_and_auth(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.create("same-key"), range(8)))
        self.assertEqual({r.status_code for r in results}, {200, 201})
        self.assertEqual(len({r.json()["id"] for r in results}), 1)
        oid = results[0].json()["id"]
        bad = self.client.post("/api/orders", json={"restaurant_id": self.rest["id"], "delivery": DROP, "total": 251},
                               headers=self.h(self.cust, **{"Idempotency-Key": "same-key"}))
        self.assertEqual(bad.status_code, 409)
        self.assertEqual(self.client.get(f"/api/orders/{oid}").status_code, 401)
        other = self.actors["customers"][1]
        self.assertEqual(self.client.get(f"/api/orders/{oid}", headers=self.h(other)).status_code, 403)

    def test_payments_and_state_machine(self):
        oid = self.create().json()["id"]
        self.assertEqual(self.status(oid, "ACCEPTED").status_code, 409)
        self.assertEqual(self.status(oid, "READY").status_code, 409)
        self.assertEqual(self.webhook(oid, secret="wrong").status_code, 401)
        self.assertEqual(self.webhook(oid, timestamp=int(time.time())-900).status_code, 401)
        self.assertEqual(self.webhook(oid, amount=1).status_code, 409)
        self.assertEqual(self.webhook(oid, "evt-one").status_code, 200)
        self.assertEqual(self.webhook(oid, "evt-one").status_code, 409)
        self.assertEqual(self.status(oid, "ACCEPTED", self.cust).status_code, 403)
        self.assertEqual(self.status(oid, "ACCEPTED").status_code, 200)
        self.assertEqual(self.status(oid, "READY").status_code, 200)
        self.assertEqual(self.status(oid, "PICKED_UP").status_code, 403)

    def test_dispatch_parallel_capacity_and_delivery(self):
        orders = [self.ready() for _ in range(3)]
        # Ready endpoint never assigns or offers synchronously.
        self.assertEqual(self.offers(self.riders[0]), [])
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda _: self.worker.drain(), range(6)))
        first, second = self.offers(self.riders[0]), self.offers(self.riders[1])
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)
        self.assertNotEqual(first[0]["order_id"], second[0]["order_id"])
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.accept(self.riders[0], first[0]), range(8)))
        self.assertTrue(all(r.status_code == 200 for r in results))
        oid = first[0]["order_id"]
        self.assertEqual(self.status(oid, "PICKED_UP", self.riders[0]).status_code, 200)
        support = self.client.post("/api/support/ask", headers=self.h(self.cust),
                                   json={"order_id": oid, "question": "where is my order?"}).json()
        self.assertEqual(support["status"], "PICKED_UP")
        self.assertGreater(support["eta_seconds"], 0)
        self.assertEqual(self.status(oid, "CANCELLED", self.cust).status_code, 409)
        self.assertEqual(self.status(oid, "DELIVERED", self.riders[0]).status_code, 200)
        # Terminal SSE stream emits a complete snapshot and closes.
        track = self.client.get(f"/api/orders/{oid}/track", headers=self.h(self.cust))
        self.assertEqual(track.status_code, 200)
        result = json.loads(track.text.removeprefix("data: ").strip())
        self.assertEqual(result["status"], "DELIVERED")
        self.assertEqual(result["eta_seconds"], 0)
        self.assertIsNone(result["location"])
        self.assertIsNone(result["rider_location"])
        with self.app.state.db.tx() as tx:
            self.assertEqual(tx.one("SELECT COUNT(*) AS n FROM offers WHERE state='ACCEPTED'")["n"], 1)

    def test_cancelled_order_stops_sharing_gps(self):
        oid = self.ready()
        self.worker.step()
        rider = self.riders[0]
        self.assertEqual(self.accept(rider, self.offers(rider)[0]).status_code, 200)
        self.assertEqual(self.status(oid, "CANCELLED", self.cust).status_code, 200)
        reply = self.client.post("/api/support/ask", headers=self.h(self.cust),
                                 json={"order_id": oid, "question": "Where is my order?"})
        snapshot = reply.json()["tool_calls"][0]["result"]
        self.assertEqual(snapshot["status"], "CANCELLED")
        self.assertIsNone(snapshot["location"])
        self.assertIsNone(snapshot["rider_location"])

    def test_failed_job_does_not_block_next_order(self):
        from unittest.mock import patch
        first, second = self.ready(), self.ready()
        with self.app.state.db.tx(write=True) as tx:
            tx.execute("UPDATE dispatch_jobs SET run_at=0 WHERE order_id=?", (first,))
        with patch.object(self.worker.locations, "nearby", side_effect=TimeoutError()):
            with self.assertLogs("app.dispatch", level="ERROR"):
                self.worker.step()
        self.worker.step()
        self.assertEqual(self.offers(self.riders[0])[0]["order_id"], second)
        self.assertEqual(self.worker.last_failure, "TimeoutError")
        with self.app.state.db.tx() as tx:
            retry = tx.one("SELECT run_at FROM dispatch_jobs WHERE order_id=?", (first,))
            self.assertGreater(retry["run_at"], time.time())

    def test_missing_geo_index_checks_distance_and_heartbeat(self):
        from unittest.mock import MagicMock
        from app.geo import Locations
        locations = Locations(self.s, None)
        locations.redis = MagicMock()
        locations.redis.eval.return_value = []
        locations.redis.zrangebyscore.return_value = ["far", "second", "first", "stale", "missing"]
        pipe = locations.redis.pipeline.return_value.__enter__.return_value
        pipe.execute.return_value = [(5, 0, 99), (.01, 0, 99), (0, 0, 99),
                                     (0, 0, 40), (None, None, None)]
        found = locations.nearby(0, 0, 10, 100)
        self.assertEqual([r for r, _ in found], ["first", "second"])
        self.assertEqual(locations.geo_recoveries, 1)

    def test_worker_health(self):
        from unittest.mock import Mock
        with TestClient(create_app(replace(self.s, run_worker=True))) as client:
            self.assertTrue(client.get("/health").json()["worker_alive"])
            self.assertEqual(client.get("/health").json()["dispatch"]["due"], 0)
            client.app.state.worker_thread = Mock()
            client.app.state.worker_thread.is_alive.return_value = False
            self.assertEqual(client.get("/health").status_code, 503)

    def test_surge_prioritizes_longest_waiting_ready_order(self):
        oldest, newer = self.ready(), self.ready()
        with self.app.state.db.tx(write=True) as tx:
            tx.execute("UPDATE orders SET ready_at=? WHERE id=?", (time.time()-90, oldest))
            tx.execute("UPDATE dispatch_jobs SET run_at=? WHERE order_id=?", (time.time()-.2, newer))
            self.assertEqual(self.worker.next_job(tx, time.time())["order_id"], newer)
            self.worker.surge_threshold = 2
            self.assertEqual(self.worker.next_job(tx, time.time()+2)["order_id"], newer)
        self.worker.step()
        self.assertEqual(self.offers(self.riders[0])[0]["order_id"], oldest)

    def test_new_order_and_expiry_precede_empty_area_retries(self):
        self.worker.surge_threshold = 2
        old = [self.ready() for _ in range(2)]
        fresh = self.ready()
        now = time.time()
        with self.app.state.db.tx(write=True) as tx:
            for oid in old:
                tx.execute("UPDATE orders SET ready_at=?,pickup_lat=0 WHERE id=?", (now-120, oid))
                tx.execute("UPDATE dispatch_jobs SET run_at=? WHERE order_id=?", (now-10, oid))
        self.worker.step()
        self.assertEqual(self.offers(self.riders[0])[0]["order_id"], fresh)
        with self.app.state.db.tx(write=True) as tx:
            tx.execute("UPDATE offers SET expires_at=? WHERE order_id=?", (now-1, fresh))
            tx.execute("UPDATE dispatch_jobs SET run_at=? WHERE order_id=?", (now-1, fresh))
        self.worker.step()
        self.assertEqual(self.offers(self.riders[1])[0]["order_id"], fresh)
        self.worker.step()
        with self.app.state.db.tx() as tx:
            retry = tx.one("SELECT MAX(run_at) AS due FROM dispatch_jobs WHERE order_id<>?", (fresh,))
            self.assertGreaterEqual(retry["due"], now+12)
            self.assertLess(retry["due"], now+20)

    def test_route_batching_respects_distance_and_capacity(self):
        self.worker.settings = replace(self.s, batch_route_km=2, offer_seconds=30)
        with self.app.state.db.tx(write=True) as tx:
            tx.execute("UPDATE actors SET capacity=2 WHERE id=?", (self.riders[0]["id"],))
        first = self.ready()
        self.worker.step()
        far = self.ready()
        with self.app.state.db.tx(write=True) as tx:
            tx.execute("UPDATE orders SET drop_lat=18 WHERE id=?", (far,))
        self.worker.step()
        second = self.ready()
        self.worker.step()
        offers = self.offers(self.riders[0])
        self.assertEqual({o["order_id"] for o in offers}, {first, second})
        self.assertEqual(self.offers(self.riders[1])[0]["order_id"], far)
        for offer in offers:
            self.assertEqual(self.accept(self.riders[0], offer).status_code, 200)
        self.ready()
        self.worker.step()
        self.assertFalse(self.offers(self.riders[0]))

    def test_offer_timeout_moves_to_next_rider(self):
        oid = self.ready()
        self.worker.drain()
        expired = self.offers(self.riders[0])[0]
        time.sleep(1.1)
        self.assertEqual(self.accept(self.riders[0], expired).status_code, 409)
        self.worker.drain()
        offers = self.offers(self.riders[1])
        self.assertEqual(offers[0]["order_id"], oid)
        self.assertEqual(self.accept(self.riders[1], offers[0]).status_code, 200)
        self.assertEqual(self.accept(self.riders[0], expired).status_code, 409)

    def test_offline_and_cancellation(self):
        self.app.state.service.locations.ping(self.riders[0]["id"], NEAR["lat"], NEAR["lng"], time.time()-61)
        oid = self.ready()
        self.worker.drain()
        self.assertEqual(self.offers(self.riders[0]), [])
        offer = self.offers(self.riders[1])[0]
        self.assertEqual(self.status(oid, "CANCELLED", self.cust).status_code, 200)
        self.assertEqual(self.accept(self.riders[1], offer).status_code, 409)

    def test_rate_limit_and_admin(self):
        settings = replace(self.s, rate_limit=True, admin_key="unit-test-admin")
        with TestClient(create_app(settings)) as client:
            self.assertEqual(client.post("/api/auth/admin").status_code, 401)
            admin = client.post("/api/auth/admin", headers={"X-Admin-Key": "unit-test-admin"}).json()
            self.assertEqual(admin["role"], "admin")
            oid = self.create().json()["id"]
            self.assertEqual(client.get(f"/api/orders/{oid}", headers=self.h(admin)).status_code, 200)
            r = self.riders[0]
            from unittest.mock import patch
            with patch("app.main.time.time", return_value=time.time()):
                for _ in range(120):
                    response = client.post(f"/api/riders/{r['id']}/location", headers=self.h(r), json=NEAR)
                    self.assertEqual(response.status_code, 200)
                self.assertEqual(client.post(f"/api/riders/{r['id']}/location",
                                             headers=self.h(r), json=NEAR).status_code, 429)

    def test_validation_and_grounded_support(self):
        response = self.client.post(f"/api/riders/{self.riders[0]['id']}/location",
                                    headers=self.h(self.riders[0]), json={"lat": 91, "lng": 0})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"]["code"], "VALIDATION_ERROR")
        oid = self.create().json()["id"]
        r = self.client.post("/api/support/ask", headers=self.h(self.cust),
                             json={"order_id": oid, "question": "why is it late?"})
        self.assertEqual(r.json()["delay_reason"], "PAYMENT_PENDING")
        self.assertEqual(len(r.json()["tool_calls"]), 2)
        self.assertIsNone(r.json()["eta_seconds"])

    def test_webhook_header_whitespace_and_dispatch_wait(self):
        oid = self.create().json()["id"]
        raw = json.dumps({"id": "evt-ws-1", "type": "payment.succeeded",
                          "data": {"order_id": oid, "amount": 250}}).encode()
        t = int(time.time())
        sig = hmac.new(SECRET.encode(), str(t).encode()+b"."+raw, "sha256").hexdigest().upper()
        res = self.client.post("/api/payments/webhook", content=raw,
                               headers={"X-Signature": f"t={t}, v1={sig}", "Content-Type": "application/json"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.status(oid, "ACCEPTED").status_code, 200)
        self.assertEqual(self.status(oid, "READY").status_code, 200)
        # Force ready_at to >30s ago while keeping updated_at recent to confirm ready_at is used.
        with self.app.state.db.tx(write=True) as tx:
            tx.execute("UPDATE orders SET ready_at=?, updated_at=? WHERE id=?",
                       (time.time()-35, time.time(), oid))
        r = self.client.post("/api/support/ask", headers=self.h(self.cust),
                             json={"order_id": oid, "question": "why is it late?"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["delay_reason"], "DISPATCH_WAIT")


if __name__ == "__main__":
    unittest.main()

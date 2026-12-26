"""Durable asynchronous dispatch. Jobs and state changes commit together."""
import logging
import time
import uuid
from .geo import distance_km

log = logging.getLogger(__name__)


def queue(tx, order_id, run_at):
    tx.execute("""INSERT INTO dispatch_jobs(order_id,run_at) VALUES(?,?)
        ON CONFLICT(order_id) DO UPDATE SET run_at=excluded.run_at""", (order_id, run_at))


def clear_job(tx, order_id):
    tx.execute("DELETE FROM dispatch_jobs WHERE order_id=?", (order_id,))


def active_load(tx, rider_id, now, exclude_offer=None):
    assigned = tx.one("""SELECT COUNT(*) AS n FROM orders
        WHERE rider_id=? AND status IN ('READY','PICKED_UP')""", (rider_id,))["n"]
    reserved = tx.one("""SELECT COUNT(*) AS n FROM offers
        WHERE rider_id=? AND state='PENDING' AND expires_at>? AND id<>?""",
                      (rider_id, now, exclude_offer or ""))["n"]
    return assigned + reserved


class Dispatcher:
    # Bound the queue scan even when the city has a large backlog.
    surge_threshold = 16

    def next_job(self, tx, now):
        due = tx.all("""SELECT order_id,run_at FROM dispatch_jobs WHERE run_at<=?
                        ORDER BY run_at,order_id LIMIT ?""", (now, self.surge_threshold))
        if len(due) < self.surge_threshold:
            return due[0] if due else None
        # Reserve every fourth turn for the oldest due job. Otherwise serve
        # expiring reservations and first attempts ahead of empty-area retries.
        if self.jobs_processed % 4 == 3:
            return due[0]
        urgent = tx.one("""SELECT j.order_id,j.run_at FROM dispatch_jobs j
                           JOIN orders o ON o.id=j.order_id
                           LEFT JOIN offers f ON f.order_id=j.order_id AND f.state='PENDING'
                           WHERE j.run_at<=? AND (j.run_at=o.ready_at OR f.id IS NOT NULL)
                           ORDER BY CASE WHEN f.id IS NULL THEN 1 ELSE 0 END,
                                    j.run_at,j.order_id LIMIT 1""", (now,))
        if urgent:
            return urgent
        # Do not let older READY timestamps displace a due job indefinitely.
        if now - due[0]["run_at"] >= 1:
            return due[0]
        # During a surge give scarce slots to the longest waiting ready orders.
        # A retry keeps its original ready_at but cannot jump outside this window.
        params = tuple(row["order_id"] for row in due)
        placeholders = ",".join("?" for _ in params)
        oldest = tx.one(f"""SELECT id FROM orders WHERE id IN ({placeholders})
                            ORDER BY ready_at,id LIMIT 1""", params)
        return next((row for row in due if oldest and row["order_id"] == oldest["id"]), due[0])

    def __init__(self, settings, db, locations):
        self.settings, self.db, self.locations = settings, db, locations
        self.last_progress = time.monotonic()
        self.last_result = "starting"
        self.failures = 0
        self.last_failure = None
        self.jobs_processed = 0
        self.offers_created = 0

    def compatible_route(self, tx, rider, order, now):
        radius = self.settings.batch_route_km
        if not radius:
            return True
        for other in tx.all("""SELECT * FROM orders WHERE (rider_id=? AND status IN ('READY','PICKED_UP'))
                              OR id IN (SELECT order_id FROM offers
                              WHERE rider_id=? AND state='PENDING' AND expires_at>?)""", (rider, rider, now)):
            # If batching is enabled, group only nearby pickup and delivery points.
            if (distance_km(order["pickup_lat"], order["pickup_lng"], other["pickup_lat"], other["pickup_lng"]) > radius
                    or distance_km(order["drop_lat"], order["drop_lng"], other["drop_lat"], other["drop_lng"]) > radius):
                return False
        return True

    def step(self):
        selected = None
        try:
            with self.db.tx(write=True) as tx:
                now = time.time()
                selected = self.next_job(tx, now)
                if selected:
                    offered = self.process(tx, selected["order_id"], now)
            if selected:
                self.jobs_processed += 1
                if offered:
                    self.offers_created += 1
        except Exception as exc:
            self.failures += 1
            self.last_failure = type(exc).__name__
            if not selected:
                raise
            # After rollback, never overwrite a rescheduled job or recreate a
            # job removed by a concurrent cancellation or acceptance.
            with self.db.tx(write=True) as tx:
                tx.execute("UPDATE dispatch_jobs SET run_at=? WHERE order_id=? AND run_at=?",
                           (time.time()+5, selected["order_id"], selected["run_at"]))
            log.exception("Dispatch failed, deferring this job")
            return True
        self.last_progress = time.monotonic()
        return bool(selected)

    def process(self, tx, oid, now):
        order = tx.one("SELECT * FROM orders WHERE id=?", (oid,))
        if not order or order["status"] != "READY" or order["rider_id"]:
            clear_job(tx, oid)
            return
        tx.execute("UPDATE offers SET state='EXPIRED' WHERE order_id=? AND state='PENDING' AND expires_at<=?", (oid, now))
        pending = tx.one("SELECT * FROM offers WHERE order_id=? AND state='PENDING'", (oid,))
        if pending:
            queue(tx, oid, pending["expires_at"])
            return
        nearby = self.locations.nearby(order["pickup_lat"], order["pickup_lng"],
                                       self.settings.radius_km, now, tx)
        # Avoid immediately re-offering to riders who let the deadline pass.
        already_tried = {r["rider_id"] for r in tx.all(
            "SELECT rider_id FROM offers WHERE order_id=? AND created_at>?", (oid, now-120))}
        candidates = [r for r, _ in nearby if r not in already_tried]
        for rider in self.available(tx, candidates, now):
            if not self.compatible_route(tx, rider, order, now):
                continue
            offered_at = time.time()
            deadline = offered_at+self.settings.offer_seconds
            tx.execute("""INSERT INTO offers(id,order_id,rider_id,state,created_at,expires_at)
                          VALUES(?,?,?,'PENDING',?,?)""", (str(uuid.uuid4()), oid, rider, offered_at, deadline))
            queue(tx, oid, deadline)
            self.last_result = "offered"
            return True
        # Only back off old orders in empty areas. Stagger retries across
        # workers and preserve the original short interval when riders exist.
        delay = 2
        if not nearby and order["ready_at"] is not None and now-order["ready_at"] >= 60:
            delay = 12 + sum(oid.encode()) % 7
        queue(tx, oid, now+delay)
        self.last_result = "no_capacity" if nearby else "no_online_riders"

    def available(self, tx, candidates, now):
        # Batch reads under the assignment lock, retaining Redis distance order.
        for start in range(0, len(candidates), 64):
            batch = candidates[start:start+64]
            marks = ",".join("?" for _ in batch)
            rows = tx.all(f"""SELECT a.id FROM actors a
                WHERE a.role='rider' AND a.id IN ({marks}) AND a.capacity >
                  (SELECT COUNT(*) FROM orders o WHERE o.rider_id=a.id
                   AND o.status IN ('READY','PICKED_UP')) +
                  (SELECT COUNT(*) FROM offers f WHERE f.rider_id=a.id
                   AND f.state='PENDING' AND f.expires_at>?)""", (*batch, now))
            free = {row["id"] for row in rows}
            yield from (rider for rider in batch if rider in free)

    def drain(self, limit=64):
        for _ in range(limit):
            if not self.step():
                break

    def run_forever(self, stop):
        last_cleanup = 0
        while not stop.is_set():
            try:
                self.drain()
                if time.time()-last_cleanup > 30:
                    self.locations.cleanup()
                    last_cleanup = time.time()
                stop.wait(0.25)
            except Exception as exc:
                self.last_failure = type(exc).__name__
                log.exception("Dispatch iteration failed; transaction will be retried")
                stop.wait(1)

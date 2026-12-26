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
        due = tx.all("""SELECT order_id FROM dispatch_jobs WHERE run_at<=?
                        ORDER BY run_at,order_id LIMIT ?""", (now, self.surge_threshold))
        if len(due) < self.surge_threshold:
            return due[0] if due else None
        # During a surge give scarce slots to the longest waiting ready orders.
        # A retry keeps its original ready_at but cannot jump outside this window.
        params = tuple(row["order_id"] for row in due)
        placeholders = ",".join("?" for _ in params)
        return tx.one(f"""SELECT id AS order_id FROM orders WHERE id IN ({placeholders})
                          ORDER BY ready_at,id LIMIT 1""", params) or due[0]

    def __init__(self, settings, db, locations):
        self.settings, self.db, self.locations = settings, db, locations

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
        with self.db.tx(write=True) as tx:
            now = time.time()
            job = self.next_job(tx, now)
            if not job:
                return False
            oid = job["order_id"]
            order = tx.one("SELECT * FROM orders WHERE id=?", (oid,))
            if not order or order["status"] != "READY" or order["rider_id"]:
                clear_job(tx, oid)
                return True
            tx.execute("UPDATE offers SET state='EXPIRED' WHERE order_id=? AND state='PENDING' AND expires_at<=?", (oid, now))
            pending = tx.one("SELECT * FROM offers WHERE order_id=? AND state='PENDING'", (oid,))
            if pending:
                queue(tx, oid, pending["expires_at"])
                return True
            nearby = self.locations.nearby(order["pickup_lat"], order["pickup_lng"],
                                           self.settings.radius_km, now, tx)
            # Avoid immediately re-offering to riders who let the deadline pass.
            already_tried = {r["rider_id"] for r in tx.all(
                "SELECT rider_id FROM offers WHERE order_id=? AND created_at>?", (oid, now-120))}
            for rider, _ in nearby:
                if rider in already_tried:
                    continue
                actor = tx.one("SELECT * FROM actors WHERE id=? AND role='rider'", (rider,))
                if not actor or active_load(tx, rider, now) >= actor["capacity"]:
                    continue
                if not self.compatible_route(tx, rider, order, now):
                    continue
                offered_at = time.time()
                deadline = offered_at+self.settings.offer_seconds
                tx.execute("""INSERT INTO offers(id,order_id,rider_id,state,created_at,expires_at)
                              VALUES(?,?,?,'PENDING',?,?)""", (str(uuid.uuid4()), oid, rider, offered_at, deadline))
                queue(tx, oid, deadline)
                return True
            # No rider yet: retry later. A job is never lost on process restart.
            queue(tx, oid, now+2)
            return True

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
            except Exception:
                log.exception("Dispatch iteration failed; transaction will be retried")
                stop.wait(1)

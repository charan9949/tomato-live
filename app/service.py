import hashlib
import json
import time
import uuid
from decimal import Decimal, InvalidOperation
from .dispatch import queue, clear_job, active_load
from .security import fail, identity, role, sign_token
from .geo import distance_km


def new_id():
    return str(uuid.uuid4())


def money(value):
    try:
        d = Decimal(str(value))
        if not d.is_finite() or d <= 0 or d > 1000000 or d*100 != (d*100).to_integral_value():
            raise ValueError()
        return int(d*100)
    except (ValueError, InvalidOperation, TypeError):
        fail("INVALID_AMOUNT", "Amount must be positive with at most two decimal places.", 422)


def order_total(data):
    if data.total is not None:
        return money(data.total)
    try:
        total = Decimal(0)
        for item in data.items:
            price = Decimal(str(item.get("price", item.get("unit_price"))))
            quantity = Decimal(str(item.get("quantity", item.get("qty", 1))))
            if not price.is_finite() or not quantity.is_finite() or price <= 0 or quantity <= 0:
                raise ValueError("Invalid item")
            if quantity != quantity.to_integral_value() or quantity > 10000:
                raise ValueError("Invalid quantity")
            total += price * quantity
        return money(total)
    except (ValueError, TypeError, InvalidOperation):
        fail("INVALID_AMOUNT", "Provide total or items with price and quantity.", 422)


def get_order(tx, oid):
    row = tx.one("SELECT * FROM orders WHERE id=?", (oid,))
    if not row:
        fail("NOT_FOUND", "Order not found.", 404)
    return row


def authorize_order(actor, order):
    if actor["role"] == "admin":
        return
    field = {"customer": "customer_id", "restaurant": "restaurant_id", "rider": "rider_id"}.get(actor["role"])
    if not field or order[field] != actor["sub"]:
        fail("FORBIDDEN", "You cannot view this order.", 403)


def as_order(o):
    return {"id": o["id"], "status": o["status"], "total": o["total_cents"]/100,
            "customer_id": o["customer_id"], "restaurant_id": o["restaurant_id"], "rider_id": o["rider_id"],
            "payment_status": "PAID" if o["paid"] else "PENDING", "paid": bool(o["paid"]),
            "pickup": {"lat": o["pickup_lat"], "lng": o["pickup_lng"]},
            "delivery": {"lat": o["drop_lat"], "lng": o["drop_lng"]},
            "created_at": o["created_at"], "updated_at": o["updated_at"]}


class Service:
    def __init__(self, settings, db, locations):
        self.settings, self.db, self.locations = settings, db, locations

    def actors(self, data):
        result = {"riders": [], "restaurants": [], "customers": []}
        with self.db.tx(write=True) as tx:
            for plural, singular in (("riders", "rider"), ("restaurants", "restaurant"), ("customers", "customer")):
                for _ in range(getattr(data, plural)):
                    uid = new_id()
                    capacity = data.rider_capacity if singular == "rider" else 0
                    tx.execute("INSERT INTO actors(id,role,capacity) VALUES(?,?,?)", (uid, singular, capacity))
                    if singular == "restaurant":
                        tx.execute("INSERT INTO restaurants(id,lat,lng) VALUES(?,?,?)",
                                   (uid, data.near.lat, data.near.lng))
                    entry = {"id": uid, "token": sign_token(self.settings, uid, singular)}
                    if singular == "rider":
                        entry["capacity"] = capacity
                    result[plural].append(entry)
        for r in result["riders"]:
            self.locations.ping(r["id"], data.near.lat, data.near.lng)
        return result

    def create_order(self, actor, data, key):
        role(actor, "customer", "admin")
        customer = data.customer_id or actor["sub"]
        identity(actor, customer)
        total = order_total(data)
        if not key or not key.strip() or len(key) > 200:
            fail("IDEMPOTENCY_KEY_REQUIRED", "Provide an Idempotency-Key header (1–200 characters).", 422)
        canonical = data.model_dump(mode="json")
        # Canonicalize amounts and customer for semantically identical requests.
        canonical["total"] = total
        canonical["customer_id"] = customer
        digest = hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        with self.db.tx(write=True) as tx:
            previous = tx.one("SELECT * FROM orders WHERE customer_id=? AND idem_key=?", (customer, key))
            if previous:
                if previous["request_hash"] != digest:
                    fail("IDEMPOTENCY_CONFLICT", "Key already used for a different request.", 409)
                return as_order(previous), False
            restaurant = tx.one("SELECT * FROM restaurants WHERE id=?", (data.restaurant_id,))
            if not restaurant:
                fail("NOT_FOUND", "Restaurant not found.", 404)
            if not tx.one("SELECT id FROM actors WHERE id=? AND role='customer'", (customer,)):
                fail("NOT_FOUND", "Customer not found.", 404)
            pickup = data.pickup or restaurant
            plat, plng = (pickup.lat, pickup.lng) if data.pickup else (pickup["lat"], pickup["lng"])
            if not data.delivery:
                fail("DELIVERY_REQUIRED", "Provide delivery coordinates.", 422)
            oid, now = new_id(), time.time()
            tx.execute("""INSERT INTO orders(id,customer_id,restaurant_id,status,total_cents,
                pickup_lat,pickup_lng,drop_lat,drop_lng,created_at,updated_at,idem_key,request_hash)
                VALUES(?,?,?,'PLACED',?,?,?,?,?,?,?,?,?)""", (oid, customer, data.restaurant_id, total,
                plat, plng, data.delivery.lat, data.delivery.lng, now, now, key, digest))
            return as_order(get_order(tx, oid)), True

    def read(self, actor, oid):
        with self.db.tx() as tx:
            row = get_order(tx, oid)
            authorize_order(actor, row)
            return as_order(row)

    def status(self, actor, oid, target):
        with self.db.tx(write=True) as tx:
            order = get_order(tx, oid)
            authorize_order(actor, order)
            current = order["status"]
            if target in ("ACCEPTED", "READY"):
                role(actor, "restaurant", "admin")
            elif target in ("PICKED_UP", "DELIVERED"):
                role(actor, "rider", "admin")
            elif target == "CANCELLED":
                role(actor, "customer", "restaurant", "admin")
            else:
                fail("ILLEGAL_TRANSITION", "PLACED is only set during creation.", 409)
            if current == target:
                return as_order(order)
            nxt = {"PLACED": "ACCEPTED", "ACCEPTED": "READY", "READY": "PICKED_UP", "PICKED_UP": "DELIVERED"}
            if target == "CANCELLED":
                if current not in ("PLACED", "ACCEPTED", "READY"):
                    fail("ILLEGAL_TRANSITION", "Cannot cancel after pickup or delivery.", 409)
            elif nxt.get(current) != target:
                fail("ILLEGAL_TRANSITION", f"Cannot move {current} to {target}.", 409)
            if target == "ACCEPTED" and not order["paid"]:
                fail("PAYMENT_REQUIRED", "Payment must succeed before accepting.", 409)
            if target == "PICKED_UP" and not order["rider_id"]:
                fail("RIDER_REQUIRED", "An assigned rider must accept the offer first.", 409)
            now = time.time()
            tx.execute("UPDATE orders SET status=?,updated_at=? WHERE id=?", (target, now, oid))
            if target == "READY":
                tx.execute("UPDATE orders SET ready_at=? WHERE id=?", (now, oid))
                queue(tx, oid, now)
            elif target == "PICKED_UP":
                tx.execute("UPDATE orders SET picked_up_at=? WHERE id=?", (now, oid))
            elif target == "DELIVERED":
                tx.execute("UPDATE orders SET delivered_at=? WHERE id=?", (now, oid))
            elif target == "CANCELLED":
                tx.execute("UPDATE offers SET state='CANCELLED' WHERE order_id=? AND state='PENDING'", (oid,))
                clear_job(tx, oid)
            return as_order(get_order(tx, oid))

    def offers(self, actor, rider_id):
        role(actor, "rider", "admin")
        identity(actor, rider_id)
        with self.db.tx() as tx:
            rows = tx.all("""SELECT id,order_id,expires_at FROM offers
                WHERE rider_id=? AND state='PENDING' AND expires_at>? ORDER BY created_at""", (rider_id, time.time()))
            return {"offers": [{"offer_id": o["id"], "order_id": o["order_id"]} for o in rows]}

    def accept(self, actor, rider_id, offer_id):
        role(actor, "rider", "admin")
        identity(actor, rider_id)
        with self.db.tx(write=True) as tx:
            now = time.time()
            offer = tx.one("SELECT * FROM offers WHERE id=? AND rider_id=?", (offer_id, rider_id))
            if not offer:
                fail("NOT_FOUND", "Offer not found.", 404)
            order = get_order(tx, offer["order_id"])
            if offer["state"] == "ACCEPTED" and order["rider_id"] == rider_id:
                return as_order(order)
            if offer["state"] != "PENDING" or offer["expires_at"] <= now:
                fail("OFFER_EXPIRED", "Offer is no longer available.", 409)
            if order["status"] != "READY" or order["rider_id"]:
                fail("ORDER_UNAVAILABLE", "Order is already assigned or no longer ready.", 409)
            rider = tx.one("SELECT * FROM actors WHERE id=? AND role='rider'", (rider_id,))
            loc = self.locations.get(rider_id)
            if not rider or not loc or not loc["online"]:
                fail("RIDER_OFFLINE", "Rider must send a fresh location.", 409)
            if active_load(tx, rider_id, now, offer_id) >= rider["capacity"]:
                fail("CAPACITY_EXCEEDED", "Rider capacity is full.", 409)
            tx.execute("UPDATE offers SET state='ACCEPTED' WHERE id=?", (offer_id,))
            tx.execute("UPDATE orders SET rider_id=?,updated_at=? WHERE id=?", (rider_id, now, order["id"]))
            clear_job(tx, order["id"])
            return as_order(get_order(tx, order["id"]))

    def location(self, actor, rider_id, point):
        role(actor, "rider", "admin")
        identity(actor, rider_id)
        # A signed rider token is only issued for a registered rider. Normal
        # Redis GPS pings avoid relational queries entirely.
        if actor["role"] == "admin":
            with self.db.tx() as tx:
                if not tx.one("SELECT id FROM actors WHERE id=? AND role='rider'", (rider_id,)):
                    fail("NOT_FOUND", "Rider not found.", 404)
        return {"rider_id": rider_id, **self.locations.ping(rider_id, point.lat, point.lng)}

    def payment(self, event):
        amount = money(event.data.amount)
        with self.db.tx(write=True) as tx:
            if tx.one("SELECT event_id FROM payments WHERE event_id=?", (event.id,)):
                fail("REPLAYED_EVENT", "Webhook event was already processed.", 409)
            order = get_order(tx, event.data.order_id)
            if amount != order["total_cents"]:
                fail("AMOUNT_MISMATCH", "Payment amount does not match the order.", 409)
            if order["paid"]:
                fail("ALREADY_PAID", "Order payment already processed.", 409)
            if order["status"] == "CANCELLED":
                fail("ORDER_CANCELLED", "Order is cancelled.", 409)
            now = time.time()
            tx.execute("INSERT INTO payments(event_id,order_id,amount_cents,received_at) VALUES(?,?,?,?)",
                       (event.id, order["id"], amount, now))
            tx.execute("UPDATE orders SET paid=1,updated_at=? WHERE id=?", (now, order["id"]))
            return {"received": True, "order_id": order["id"], "payment_status": "PAID"}

    def tracking(self, actor, oid):
        with self.db.tx() as tx:
            row = get_order(tx, oid)
            authorize_order(actor, row)
            order = dict(row)
        eta = None
        now = time.time()
        status = order["status"]
        # A completed order must never reveal the rider's next trip.
        location = self.locations.get(order["rider_id"]) if status in ("READY", "PICKED_UP") else None
        if status == "DELIVERED":
            eta = 0
        elif status in ("READY", "PICKED_UP") and location and location["online"]:
            lat, lng = location["lat"], location["lng"]
            d = distance_km(lat, lng, order["drop_lat"], order["drop_lng"])
            if status == "READY":
                d = (distance_km(lat, lng, order["pickup_lat"], order["pickup_lng"])
                     +distance_km(order["pickup_lat"], order["pickup_lng"], order["drop_lat"], order["drop_lng"]))
            # Straight-line route with a road-distance factor; approximate, not live traffic.
            eta = max(30, round(d*1.25/self.settings.eta_speed_kmh*3600))
        return {"order_id": oid, "id": oid, "status": status, "rider_id": order["rider_id"],
                "location": location, "rider_location": location, "eta_seconds": eta,
                "eta_minutes": round(eta/60, 1) if eta is not None else None,
                "updated_at": order["updated_at"], "timestamp": now}

    def classify_delay_reason(self, oid, actor, snapshot=None):
        snap = snapshot or self.tracking(actor, oid)
        with self.db.tx() as tx:
            order = dict(get_order(tx, oid))
            authorize_order(actor, order)
        status = snap["status"]
        if status == "CANCELLED":
            return "CANCELLED"
        if status == "DELIVERED":
            return "DELIVERED"
        if status == "PLACED" and not order["paid"]:
            return "PAYMENT_PENDING"
        if status == "PLACED":
            return "AWAITING_RESTAURANT_ACCEPTANCE"
        if status == "ACCEPTED":
            return "RESTAURANT_PREPARATION"
        if status == "READY" and not snap["rider_id"]:
            wait_elapsed = time.time()-(order["ready_at"] or order["updated_at"])
            return "AWAITING_RIDER" if wait_elapsed < 30 else "DISPATCH_WAIT"
        if not snap["location"] or not snap["location"]["online"]:
            return "RIDER_OFFLINE"
        if status == "READY":
            return "RIDER_EN_ROUTE_TO_PICKUP"
        return "IN_TRANSIT"

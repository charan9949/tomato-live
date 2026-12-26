"""HTTP load simulator: default 200 orders / 100 moving riders.

Run against your own evaluation deployment only. Requires WEBHOOK_SECRET in env.
"""
import argparse
import asyncio
from collections import defaultdict
import hashlib
import hmac
import json
import math
import os
import random
import time
import uuid
import httpx

NEAR = {"lat": 17.44, "lng": 78.39}


def headers(actor, **extra):
    return {"Authorization": "Bearer " + actor["token"], **extra}


def signature(secret, body):
    t = int(time.time())
    sig = hmac.new(secret.encode(), str(t).encode()+b"."+body, hashlib.sha256).hexdigest()
    return {"X-Signature": f"t={t},v1={sig}", "Content-Type": "application/json"}


async def run(args):
    secret = os.getenv("WEBHOOK_SECRET")
    if not secret:
        raise SystemExit("Set WEBHOOK_SECRET to the same value as the server first.")
    random.seed(41)
    started = time.monotonic()
    counts = defaultdict(int)
    own_orders = set()
    assigned = {}
    delivered = set()
    violations = []
    errors = []
    done = asyncio.Event()
    semaphore = asyncio.Semaphore(args.concurrency)

    async with httpx.AsyncClient(base_url=args.url.rstrip("/"), timeout=20, trust_env=False,
                                 limits=httpx.Limits(max_connections=args.concurrency+10)) as client:
        async def call(method, path, **kw):
            async with semaphore:
                response = await client.request(method, path, **kw)
            return response

        async def required(method, path, **kw):
            response = await call(method, path, **kw)
            if response.is_error:
                raise RuntimeError(f"{method} {path}: {response.status_code}")
            return response.json()

        actors = await required("POST", "/api/eval/actors", json={"riders": args.riders,
                                "restaurants": min(args.orders, 10), "customers": min(args.orders, 40),
                                "near": NEAR, "rider_capacity": 2})
        riders, restaurants, customers = (actors[k] for k in ("riders", "restaurants", "customers"))

        async def rider_loop(rider, index):
            rid = rider["id"]
            last_ping = -100.0
            while not done.is_set():
                tick = time.monotonic()-started
                if tick-last_ping >= 5:
                    point = {"lat": NEAR["lat"]+0.007*math.sin(index+tick/30),
                             "lng": NEAR["lng"]+0.007*math.cos(index+tick/30)}
                    await required("POST", f"/api/riders/{rid}/location", headers=headers(rider), json=point)
                    counts["pings"] += 1
                    last_ping = tick
                offers = (await required("GET", f"/api/riders/{rid}/offers", headers=headers(rider)))["offers"]
                accepted = []
                for offer in offers:
                    oid = offer["order_id"]
                    if oid not in own_orders:
                        continue
                    response = await call("POST", f"/api/riders/{rid}/offers/{offer['offer_id']}/accept",
                                          headers=headers(rider))
                    if response.status_code == 409:
                        continue
                    if response.is_error:
                        raise RuntimeError(f"accept: {response.status_code}")
                    if oid in assigned and assigned[oid] != rid:
                        violations.append(f"double assignment: {oid}")
                    result = response.json()
                    if result["rider_id"] != rid:
                        violations.append(f"wrong rider in response: {oid}")
                    assigned[oid] = rid
                    accepted.append(oid)
                    counts["accepted"] += 1
                if len(accepted) > rider["capacity"]:
                    violations.append(f"capacity exceeded: {rid} accepted {len(accepted)}")
                for oid in accepted:
                    await required("POST", f"/api/orders/{oid}/status", headers=headers(rider), json={"status": "PICKED_UP"})
                if accepted:
                    await asyncio.sleep(args.delivery_seconds)
                for oid in accepted:
                    await required("POST", f"/api/orders/{oid}/status", headers=headers(rider), json={"status": "DELIVERED"})
                    delivered.add(oid)
                    counts["last_delivery_seconds"] = round(time.monotonic()-started, 3)
                await asyncio.sleep(0.65)

        async def guard(rider, i):
            try:
                await rider_loop(rider, i)
            except Exception as exc:
                errors.append(f"rider {i}: {type(exc).__name__} {exc}")

        tasks = [asyncio.create_task(guard(rider, i)) for i, rider in enumerate(riders)]

        async def create_order(i):
            rest = restaurants[i % len(restaurants)]
            cust = customers[i % len(customers)]
            drop = {"lat": NEAR["lat"]+random.uniform(-0.012, 0.012),
                    "lng": NEAR["lng"]+random.uniform(-0.012, 0.012)}
            order = await required("POST", "/api/orders", headers=headers(cust, **{"Idempotency-Key": str(uuid.uuid4())}),
                                   json={"restaurant_id": rest["id"], "pickup": NEAR, "delivery": drop, "total": 250})
            oid = order["id"]
            own_orders.add(oid)
            counts["created"] += 1
            body = json.dumps({"id": str(uuid.uuid4()), "type": "payment.succeeded",
                               "data": {"order_id": oid, "amount": 250}}, separators=(",", ":")).encode()
            await required("POST", "/api/payments/webhook", content=body, headers=signature(secret, body))
            await required("POST", f"/api/orders/{oid}/status", headers=headers(rest), json={"status": "ACCEPTED"})
            await required("POST", f"/api/orders/{oid}/status", headers=headers(rest), json={"status": "READY"})
            counts["ready"] += 1
            return oid, cust

        async def safe_create(i):
            try:
                return await create_order(i)
            except Exception as exc:
                errors.append(f"order {i}: {type(exc).__name__} {exc}")
                return None

        try:
            created = await asyncio.gather(*(safe_create(i) for i in range(args.orders)))
            while len(delivered) < counts["ready"] and time.monotonic()-started < args.timeout:
                await asyncio.sleep(1)
            # Audit the final server-side order status instead of trusting counters.
            async def audit(entry):
                if not entry:
                    return
                oid, customer = entry
                result = await required("GET", f"/api/orders/{oid}", headers=headers(customer))
                if result["status"] == "DELIVERED":
                    counts["verified_delivered"] += 1
                if oid in assigned and result["rider_id"] != assigned[oid]:
                    violations.append(f"server assignment mismatch: {oid}")
            await asyncio.gather(*(audit(entry) for entry in created))
        finally:
            done.set()
            await asyncio.gather(*tasks)

    report = {**dict(counts), "target_orders": args.orders, "riders": args.riders,
              "seconds": round(time.monotonic()-started, 2),
              "double_assignment_or_capacity_violations": violations, "errors": errors[:20],
              "total_errors": len(errors)}
    print(json.dumps(report, indent=2))
    if (violations or errors or counts["verified_delivered"] != args.orders
            or counts["last_delivery_seconds"] > args.timeout):
        raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument("--concurrency", type=int, default=32)
    parser.add_argument("--delivery-seconds", type=float, default=0.5)
    parser.add_argument("--center", nargs=2, type=float, metavar=("LAT", "LNG"),
                        help="Use a separate test area away from other riders")
    args = parser.parse_args()
    if args.center:
        NEAR = dict(zip(("lat", "lng"), args.center))
    if min(args.orders, args.riders, args.concurrency) < 1:
        parser.error("orders, riders and concurrency must be positive")
    asyncio.run(run(args))

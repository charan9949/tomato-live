"""Live contract checks. Creates fresh fixtures and one paid order. Run as a module."""
import argparse
import json
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx

from scripts.simulate import headers, signature


def check(url):
    secret = os.environ["WEBHOOK_SECRET"]
    with httpx.Client(base_url=url, timeout=15, trust_env=False) as client:
        def request(method, path, actor=None, expected=200, **kwargs):
            if actor:
                kwargs["headers"] = headers(actor, **kwargs.get("headers", {}))
            response = client.request(method, path, **kwargs)
            assert response.status_code == expected, (path, expected, response.status_code)
            data = response.json()
            if expected >= 400:
                assert data["error"]["code"] and data["error"]["message"]
            return data

        def post(*args, **kwargs):
            return request("POST", *args, **kwargs)

        health = request("GET", "/health")
        print({k: health[k] for k in ("status", "database", "location_store", "eval_enabled", "embedded_worker")})
        assert client.get("/docs").status_code == 200
        near = {"lat": -32.1, "lng": 122.4}
        drop = {"lat": -32.08, "lng": 122.42}
        actors = post("/api/eval/actors", json=dict(riders=2, restaurants=1, customers=2,
                                                   near=near, rider_capacity=1))
        assert set(actors) == {"riders", "restaurants", "customers"}
        for kind, group in actors.items():
            for actor in group:
                assert set(actor) == ({"id", "token", "capacity"} if kind == "riders" else {"id", "token"})
        first, rider = actors["riders"]
        assert first["capacity"] == rider["capacity"] == 1
        rest, cust = actors["restaurants"][0], actors["customers"][0]
        location = f"/api/riders/{rider['id']}/location"
        post(location, rider, json=drop)
        post(location, rider, json={"lat": 99, "lng": 0}, expected=422)
        post(location, cust, json=near, expected=403)
        body = dict(restaurant_id=rest["id"], pickup=near, delivery=drop, total=250)
        key = {"Idempotency-Key": str(uuid.uuid4())}
        post("/api/orders", json=body, expected=401)
        post("/api/orders", cust, json=body, expected=422)
        order = post("/api/orders", cust, json=body, headers=key, expected=201)
        oid = order["id"]
        assert order["status"] == "PLACED" and order["total"] == 250
        assert post("/api/orders", cust, json=body, headers=key)["id"] == oid
        post("/api/orders", cust, json=dict(body, total=251), headers=key, expected=409)
        path = f"/api/orders/{oid}"
        request("GET", path, actors["customers"][1], expected=403)
        def status(actor, value, expected=200):
            return post(path + "/status", actor, json={"status": value}, expected=expected)

        status(rest, "READY", 409)
        status(rest, "ACCEPTED", 409)
        print("Auth, validation, ownership, idempotency, state and payment gates OK")
        raw = json.dumps(dict(id=str(uuid.uuid4()), type="payment.succeeded",
                              data=dict(order_id=oid, amount=250))).encode()
        webhook = "/api/payments/webhook"
        post(webhook, content=raw, headers=signature("invalid", raw), expected=401)
        signed = signature(secret, raw)
        post(webhook, content=raw, headers=signed)
        post(webhook, content=raw, headers=signed, expected=409)
        print("Signed payment, forgery and replay OK")
        status(rest, "ACCEPTED")
        post(f"/api/riders/{first['id']}/location", first, json=near)
        status(rest, "READY")
        started = time.monotonic()

        def offer(actor, limit):
            prefix = f"/api/riders/{actor['id']}/offers"
            while time.monotonic() - started < limit:
                result = request("GET", prefix, actor)
                assert set(result) == {"offers"}
                for item in result["offers"]:
                    assert set(item) == {"offer_id", "order_id"}
                    if item["order_id"] == oid:
                        return prefix + "/" + item["offer_id"] + "/accept"
                time.sleep(.4)
            raise AssertionError("Offer deadline exceeded")

        old = offer(first, 8)
        print("Nearest offer after", round(time.monotonic() - started, 2), "s")
        time.sleep(max(0, 28 - (time.monotonic() - started)))
        assert any(o["order_id"] == oid for o in request("GET", old.split("/offers/")[0]+"/offers", first)["offers"])
        new = offer(rider, 40)
        print("Reassigned after", round(time.monotonic() - started, 2), "s")
        post(old, first, expected=409)
        with ThreadPoolExecutor(4) as pool:
            assert all(r["rider_id"] == rider["id"] for r in pool.map(lambda _: post(new, rider), range(4)))
        status(rider, "PICKED_UP")
        status(cust, "CANCELLED", 409)

        def support(question, reason):
            reply = post("/api/support/ask", cust, json=dict(order_id=oid, question=question))
            assert reply["status"] == "PICKED_UP" and reply["delay_reason"] == reason
            assert reply["tool_calls"][0]["result"]["order_id"] == oid
            assert reply["tool_calls"][1]["result"]["reason"] == reason
            return reply

        post(location, rider, json=near)
        support("Where is my order?", "IN_TRANSIT")
        with client.stream("GET", path+"/track", headers=headers(cust)) as stream:
            assert stream.headers["content-type"].startswith("text/event-stream")
            initial = None
            for line in stream.iter_lines():
                if not line.startswith("data: "):
                    continue
                event = json.loads(line[6:])
                assert event["status"] == "PICKED_UP"
                if initial is None:
                    initial = event["eta_seconds"]
                    post(location, rider, json=drop)
                    ping = time.monotonic()
                elif event["location"]["lat"] == drop["lat"]:
                    assert 0 < event["eta_seconds"] < initial
                    print("SSE ETA seconds", initial, "->", event["eta_seconds"])
                    break
                else:
                    assert time.monotonic() - ping < 10
            else:
                raise AssertionError("Stream ended early")
        time.sleep(max(0, 57 - (time.monotonic() - ping)))
        support("Why is it late?", "IN_TRANSIT")
        time.sleep(max(0, 61 - (time.monotonic() - ping)))
        assert support("Why is it late?", "RIDER_OFFLINE")["eta_seconds"] is None
        status(rider, "DELIVERED")
        assert request("GET", path, cust)["status"] == "DELIVERED"
        result = post("/api/support/ask", cust, json=dict(order_id=oid, question="Where is my order?"))
        terminal = result["tool_calls"][0]["result"]
        assert terminal["location"] is None and terminal["rider_location"] is None
        print("Offline cutoff, grounded support and delivery OK")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    check(parser.parse_args().url)

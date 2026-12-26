"""Verify live, non-terminal SSE changes through the running HTTP server."""
import argparse
import asyncio
import json
import os
import uuid
import httpx
from scripts.simulate import headers, signature

async def main(url):
    secret = os.environ["WEBHOOK_SECRET"]
    async with httpx.AsyncClient(base_url=url, timeout=15, trust_env=False) as client:
        async def post(path, actor=None, **kwargs):
            if actor:
                kwargs["headers"] = headers(actor, **kwargs.get("headers", {}))
            resp = await client.post(path, **kwargs)
            resp.raise_for_status()
            return resp.json()

        actors = await post("/api/eval/actors", json={"riders": 1, "restaurants": 1, "customers": 1,
            "near": {"lat": 17.44, "lng": 78.39}, "rider_capacity": 2})
        rider, rest, cust = (actors[k][0] for k in ("riders", "restaurants", "customers"))
        oid = (await post("/api/orders", cust, headers={"Idempotency-Key": str(uuid.uuid4())},
                          json={"restaurant_id": rest["id"], "total": 250,
                                "delivery": {"lat": 17.46, "lng": 78.42}}))["id"]
        raw = json.dumps({"id": str(uuid.uuid4()), "type": "payment.succeeded", "data": {"order_id": oid, "amount": 250}}).encode()
        await post("/api/payments/webhook", content=raw, headers=signature(secret, raw))
        for status in ("ACCEPTED", "READY"):
            await post(f"/api/orders/{oid}/status", rest, json={"status": status})
        for _ in range(40):
            r = await client.get(f"/api/riders/{rider['id']}/offers", headers=headers(rider))
            r.raise_for_status()
            offers = r.json()["offers"]
            if offers:
                break
            await asyncio.sleep(.25)
        assert offers, "No offer arrived"
        await post(f"/api/riders/{rider['id']}/offers/{offers[0]['offer_id']}/accept", rider)
        await post(f"/api/orders/{oid}/status", rider, json={"status": "PICKED_UP"})
        async with client.stream("GET", f"/api/orders/{oid}/track", headers=headers(cust)) as stream:
            stream.raise_for_status()
            assert stream.headers["content-type"].startswith("text/event-stream")
            initial = None
            changed = False
            events = 0
            async for line in stream.aiter_lines():
                if not line.startswith("data: "):
                    continue
                data = json.loads(line[6:])
                events += 1
                if events > 10:
                    raise AssertionError("Did not receive a changed tracking snapshot")
                if initial is None:
                    initial = data
                    assert initial["status"] == "PICKED_UP" and initial["eta_seconds"] > 0
                    await post(f"/api/riders/{rider['id']}/location", rider, json={"lat": 17.459, "lng": 78.419})
                elif data["location"]["lat"] != initial["location"]["lat"]:
                    assert data["eta_seconds"] < initial["eta_seconds"], (data, initial)
                    print(json.dumps({"status": data["status"], "before_eta_seconds": initial["eta_seconds"],
                                      "after_eta_seconds": data["eta_seconds"], "location_updated": True}))
                    changed = True
                    break
            assert changed, "Tracking stream did not update"
        await post(f"/api/orders/{oid}/status", rider, json={"status": "DELIVERED"})

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://localhost:8000")
    args = parser.parse_args()
    asyncio.run(main(args.url))

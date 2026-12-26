"""Send one signed mock payment for a real order."""
import argparse
from decimal import Decimal
import hashlib
import hmac
import json
import os
import time
import uuid
import httpx

p = argparse.ArgumentParser(description=__doc__)
p.add_argument("--url", default="http://localhost:8000")
p.add_argument("--order-id", required=True)
p.add_argument("--amount", type=Decimal, required=True)
args = p.parse_args()
secret = os.getenv("WEBHOOK_SECRET")
if not secret:
    p.error("Set WEBHOOK_SECRET in your shell.")
raw = json.dumps({"id": str(uuid.uuid4()), "type": "payment.succeeded",
                  "data": {"order_id": args.order_id, "amount": str(args.amount)}}, separators=(",", ":")).encode()
t = int(time.time())
digest = hmac.new(secret.encode(), str(t).encode()+b"."+raw, hashlib.sha256).hexdigest()
r = httpx.post(args.url.rstrip("/")+"/api/payments/webhook", content=raw,
               headers={"X-Signature":f"t={t},v1={digest}", "Content-Type":"application/json"},
               timeout=15, trust_env=False)
print(r.status_code, r.text)
r.raise_for_status()

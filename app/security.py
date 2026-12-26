import hmac
import time
import jwt
from fastapi import HTTPException


def fail(code, message, status=400):
    raise HTTPException(status_code=status, detail={"code": code, "message": message})


def sign_token(settings, actor, role):
    now = int(time.time())
    return jwt.encode({"sub": actor, "role": role, "iat": now, "exp": now+7*86400},
                      settings.jwt_secret, algorithm="HS256")


def decode_token(settings, token):
    try:
        data = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"],
                          options={"require": ["sub", "role", "iat", "exp"]})
        if data["role"] not in ("rider", "restaurant", "customer", "admin"):
            raise ValueError("role")
        return data
    except (jwt.PyJWTError, ValueError):
        fail("INVALID_TOKEN", "Invalid or expired bearer token.", 401)


def role(actor, *allowed):
    if actor["role"] not in allowed:
        fail("FORBIDDEN", "Role is not allowed for this action.", 403)


def identity(actor, actor_id):
    if actor["role"] != "admin" and actor["sub"] != actor_id:
        fail("FORBIDDEN", "Resource belongs to another actor.", 403)


def verify_signature(secret, signature, raw, now):
    if not secret:
        fail("PAYMENT_DISABLED", "Webhook secret is not configured.", 503)
    try:
        parts = {}
        for item in signature.split(","):
            key, val = item.split("=", 1)
            parts[key.strip()] = val.strip()
        timestamp = int(parts["t"])
        value = parts["v1"].lower()
    except (KeyError, ValueError):
        fail("INVALID_SIGNATURE", "Malformed signature.", 401)
    if abs(now - timestamp) > 300:
        fail("STALE_SIGNATURE", "Webhook signature is outside the five-minute window.", 401)
    expected = hmac.new(secret.encode(), str(timestamp).encode()+b"."+raw, "sha256").hexdigest()
    if not hmac.compare_digest(expected, value):
        fail("INVALID_SIGNATURE", "Webhook signature does not match.", 401)

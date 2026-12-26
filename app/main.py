from contextlib import asynccontextmanager
import asyncio
from collections import defaultdict
import hmac
import json
import logging
import threading
import time

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from .config import Settings
from .db import Database
from .dispatch import Dispatcher
from .geo import Locations
from .schemas import ActorRequest, Coordinates, OrderCreate, PaymentEvent, StatusUpdate, SupportRequest
from .security import decode_token, fail, sign_token, verify_signature
from .service import Service
from .support import ask

log = logging.getLogger(__name__)
bearer = HTTPBearer(auto_error=False)


class RateLimiter:
    def __init__(self, locations):
        self.redis = locations.redis
        self.local = defaultdict(int)
        self.lock = threading.Lock()
        self.minute = -1

    def check(self, actor, kind, limit):
        minute = int(time.time() // 60)
        key = f"tomato:rate:{minute}:{actor}:{kind}"
        if self.redis:
            # Lua ensures increment and TTL are atomic across API processes.
            count = self.redis.eval("""local n=redis.call('INCR',KEYS[1])
                if n==1 then redis.call('EXPIRE',KEYS[1],120) end; return n""", 1, key)
        else:
            with self.lock:
                if minute != self.minute:
                    self.local.clear()
                    self.minute = minute
                self.local[key] += 1
                count = self.local[key]
        if count > limit:
            fail("RATE_LIMITED", "Too many requests; retry next minute.", 429)


def create_app(settings=None):
    settings = settings or Settings()
    db = Database(settings.database_url)
    locations = Locations(settings, db)
    service = Service(settings, db, locations)
    worker = Dispatcher(settings, db, locations)
    limiter = RateLimiter(locations)

    @asynccontextmanager
    async def lifespan(app):
        settings.validate()
        db.initialize()
        if locations.redis:
            locations.redis.ping()
        stop = threading.Event()
        thread = None
        if settings.run_worker:
            thread = threading.Thread(target=worker.run_forever, args=(stop,), name="dispatch-worker", daemon=True)
            thread.start()
        app.state.worker_thread = thread
        try:
            yield
        finally:
            stop.set()
            if thread:
                await asyncio.to_thread(thread.join, 5)
            if locations.redis:
                locations.redis.close()
            db.close()

    app = FastAPI(title="Tomato Live", version="1.0.0", description="Asynchronous order dispatch and live delivery tracking", lifespan=lifespan)
    app.state.settings, app.state.db, app.state.service, app.state.dispatcher = settings, db, service, worker

    def error(code, message, status, details=None):
        body = {"code": code, "message": message}
        if details is not None:
            body["details"] = details
        return JSONResponse(status_code=status, content={"error": body})

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, exc):
        if isinstance(exc.detail, dict):
            return error(exc.detail.get("code", "HTTP_ERROR"), exc.detail.get("message", "Request failed."), exc.status_code)
        return error("HTTP_ERROR", str(exc.detail), exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def bad_input(request, exc):
        details = [{"field": ".".join(map(str, e["loc"])), "message": e["msg"]} for e in exc.errors()]
        return error("VALIDATION_ERROR", "Invalid request.", 422, details)

    @app.exception_handler(Exception)
    async def unexpected(request, exc):
        log.exception("Unhandled request error", exc_info=exc)
        return error("INTERNAL_ERROR", "Unexpected server error.", 500)

    def current_actor(request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(bearer)):
        token = credentials.credentials if credentials else None
        # Native EventSource cannot set headers; only tracking supports query token.
        if not token and request.url.path.endswith("/track"):
            token = request.query_params.get("token")
        if not token:
            fail("AUTH_REQUIRED", "Bearer token is required.", 401)
        actor = decode_token(settings, token)
        if settings.rate_limit:
            gps = request.url.path.endswith("/location")
            limiter.check(actor["sub"], "gps" if gps else "api", 120 if gps else 1200)
        return actor

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def home():
        return """<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
        <title>Tomato Live</title><style>body{font:17px system-ui,sans-serif;background:#f8f7f4;color:#182525;
        max-width:760px;margin:12vh auto;padding:24px}h1{font-size:48px;letter-spacing:-2px;color:#a33b30}
        a{display:inline-block;padding:12px 18px;background:#182525;color:#fff;border-radius:8px;text-decoration:none;margin:8px 8px 0 0}
        p{line-height:1.7}</style><main><h1>Tomato Live</h1><p>Order dispatch and live tracking backend. Create test actors, simulate paid orders, accept rider offers, and subscribe to real-time ETA updates using the API.</p><a href="/docs">Open API documentation</a><a href="/health">Service health</a></main></html>"""

    @app.get("/health")
    @app.get("/api/health")
    def health():
        worker_alive = app.state.worker_thread.is_alive() if settings.run_worker else None
        if settings.run_worker and not worker_alive:
            fail("UNAVAILABLE", "Dispatch worker stopped.", 503)
        try:
            with db.tx() as tx:
                queue_state = tx.one("""SELECT COUNT(*) AS due, MIN(run_at) AS first_due
                                        FROM dispatch_jobs WHERE run_at<=?""", (time.time(),))
            if locations.redis:
                locations.redis.ping()
        except Exception:
            fail("UNAVAILABLE", "Database or location store unavailable.", 503)
        return {"status": "ok", "database": "postgresql" if db.pg else "sqlite",
                "location_store": "redis" if locations.redis else "sqlite",
                "eval_enabled": settings.eval_enabled, "embedded_worker": settings.run_worker,
                "worker_alive": worker_alive,
                "dispatch": {"last_result": worker.last_result,
                             "due": queue_state["due"],
                             "lag_seconds": round(time.time()-queue_state["first_due"], 2)
                             if queue_state["first_due"] is not None else 0,
                             "jobs_processed": worker.jobs_processed,
                             "offers_created": worker.offers_created,
                             "last_lookup": locations.last_lookup,
                             "geo_recoveries": locations.geo_recoveries,
                             "seconds_since_poll": round(time.monotonic()-worker.last_progress, 2),
                             "failures": worker.failures, "last_failure": worker.last_failure}
                if worker_alive else None}

    @app.post("/api/eval/actors")
    def actors(data: ActorRequest):
        if not settings.eval_enabled:
            fail("NOT_FOUND", "Evaluation hook is disabled.", 404)
        return service.actors(data)

    @app.post("/api/auth/admin")
    def admin_login(x_admin_key: str = Header(default="")):
        if not settings.admin_key or not hmac.compare_digest(settings.admin_key, x_admin_key):
            fail("INVALID_CREDENTIALS", "Invalid admin credentials.", 401)
        return {"id": "admin", "token": sign_token(settings, "admin", "admin"), "role": "admin"}

    @app.post("/api/orders", status_code=201)
    def create_order(data: OrderCreate, response: Response, actor=Depends(current_actor),
                     idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        order, created = service.create_order(actor, data, idempotency_key)
        response.status_code = 201 if created else 200
        return order

    @app.get("/api/orders/{id}")
    def read_order(id: str, actor=Depends(current_actor)):
        return service.read(actor, id)

    @app.post("/api/orders/{id}/status")
    def update_status(id: str, data: StatusUpdate, actor=Depends(current_actor)):
        return service.status(actor, id, data.status)

    @app.post("/api/riders/{id}/location")
    def location(id: str, data: Coordinates, actor=Depends(current_actor)):
        return service.location(actor, id, data)

    @app.get("/api/riders/{id}/offers")
    def offers(id: str, actor=Depends(current_actor)):
        return service.offers(actor, id)

    @app.post("/api/riders/{id}/offers/{offerId}/accept")
    def accept(id: str, offerId: str, actor=Depends(current_actor)):
        return service.accept(actor, id, offerId)

    @app.post("/api/payments/webhook")
    async def webhook(request: Request, x_signature: str = Header(default="", alias="X-Signature")):
        raw = await request.body()
        if len(raw) > 65536:
            fail("BODY_TOO_LARGE", "Webhook payload too large.", 413)
        verify_signature(settings.webhook_secret, x_signature, raw, time.time())
        try:
            event = PaymentEvent.model_validate_json(raw)
        except ValidationError:
            fail("VALIDATION_ERROR", "Invalid payment event.", 422)
        return await asyncio.to_thread(service.payment, event)

    @app.get("/api/orders/{id}/track", responses={200: {"content": {"text/event-stream": {}}}})
    async def track(id: str, request: Request, actor=Depends(current_actor),
                    token: str | None = Query(default=None, description="Optional EventSource JWT; prefer Authorization header.")):
        initial = await asyncio.to_thread(service.tracking, actor, id)

        async def stream():
            snap = initial
            while not await request.is_disconnected():
                # Snapshot events carry full state, making reconnection simple.
                yield "data: " + json.dumps(snap, separators=(",", ":")) + "\n\n"
                if snap["status"] in ("DELIVERED", "CANCELLED"):
                    return
                await asyncio.sleep(1)
                snap = await asyncio.to_thread(service.tracking, actor, id)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})

    @app.post("/api/support/ask")
    def support(data: SupportRequest, actor=Depends(current_actor)):
        return ask(service, actor, data)

    return app


app = create_app()

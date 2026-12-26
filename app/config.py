import os
from dataclasses import dataclass


def truth(name, default="false"):
    return os.getenv(name, default).lower() in {"1", "true", "yes"}


@dataclass(frozen=True)
class Settings:
    database_url: str = os.getenv("DATABASE_URL", "sqlite:///./tomato.db")
    redis_url: str = os.getenv("REDIS_URL", "")
    jwt_secret: str = os.getenv("JWT_SECRET", "local-development-only-change-me")
    webhook_secret: str = os.getenv("WEBHOOK_SECRET", "")
    admin_key: str = os.getenv("ADMIN_KEY", "")
    eval_enabled: bool = truth("EVAL_ENABLED")
    run_worker: bool = truth("RUN_WORKER", "true")
    radius_km: float = float(os.getenv("DISPATCH_RADIUS_KM", "10"))
    offer_seconds: int = int(os.getenv("OFFER_SECONDS", "30"))
    offline_seconds: int = int(os.getenv("OFFLINE_SECONDS", "60"))
    eta_speed_kmh: float = float(os.getenv("ETA_SPEED_KMH", "22"))
    rate_limit: bool = truth("RATE_LIMIT_ENABLED", "true")
    batch_route_km: float = float(os.getenv("BATCH_ROUTE_KM", "0"))
    production: bool = truth("PRODUCTION")
    support_model: str = os.getenv("SUPPORT_MODEL", "")
    support_api_key: str = os.getenv("SUPPORT_API_KEY", "")
    support_api_base: str = os.getenv("SUPPORT_API_BASE", "https://api.openai.com/v1")

    def validate(self):
        if self.production:
            if not self.database_url.startswith(("postgresql://", "postgres://")) or not self.redis_url:
                raise RuntimeError("Production needs PostgreSQL and Redis.")
            if len(self.jwt_secret) < 32 or self.jwt_secret == "local-development-only-change-me" or self.jwt_secret.startswith("replace-"):
                raise RuntimeError("Set a strong JWT_SECRET in production.")
            if not self.webhook_secret:
                raise RuntimeError("Set WEBHOOK_SECRET.")
        if min(self.radius_km, self.offer_seconds, self.offline_seconds, self.eta_speed_kmh) <= 0:
            raise RuntimeError("Dispatch configuration must be positive.")

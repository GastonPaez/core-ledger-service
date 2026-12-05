"""Configuración por variables de entorno (12-factor)."""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "Core Ledger & Wallet Service"
    environment: str = "local"
    log_level: str = "INFO"

    # PostgreSQL
    database_url: str = "postgresql+asyncpg://ledger:ledger@localhost:5432/ledger"
    database_url_direct: str | None = None  # Alembic (en Neon: endpoint sin "-pooler")
    db_pool_size: int = 5
    db_max_overflow: int = 5
    db_pool_timeout: float = 30.0

    # Redis (opcional). Vacío = deshabilitado; PostgreSQL sigue garantizando la consistencia.
    redis_url: str | None = None

    # Control operativo
    rate_limit_per_minute: int = 120  # 0 = desactivado
    # Cuántos proxies de confianza agregan una IP al final de X-Forwarded-For.
    # 0 = ignorar el header (local). Cloud Run = 1. Detrás de un balanceador externo de GCP = 2.
    trusted_proxy_count: int = Field(default=0, ge=0)
    idempotency_lock_ttl_ms: int = 30_000
    idempotency_wait_timeout_s: float = 10.0
    idempotency_poll_interval_s: float = 0.05

    # Seguridad: si se define, /v1 exige el header X-API-Key.
    api_key: str | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()

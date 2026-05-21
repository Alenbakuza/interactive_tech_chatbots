import os
from datetime import timedelta


def _env_bool(key: str, default: bool = False) -> bool:
    value = os.getenv(key)
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


class BaseConfig:
    SECRET_KEY = os.getenv("FLASK_SECRET_KEY", "")
    DATABASE_URL = os.getenv("DATABASE_URL", "")
    DB_PATH = os.getenv("DB_PATH", os.path.join(BASE_DIR, "data.sqlite"))
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = True
    PERMANENT_SESSION_LIFETIME = timedelta(hours=8)
    ENV = "production"
    DEBUG = False
    SQL_EXPLORER_ENABLED = _env_bool("SQL_EXPLORER_ENABLED", False)


class ProdConfig(BaseConfig):
    pass


if not ProdConfig.SECRET_KEY:
    raise RuntimeError("FLASK_SECRET_KEY must be set")

if not ProdConfig.DATABASE_URL:
    raise RuntimeError("DATABASE_URL must be set")

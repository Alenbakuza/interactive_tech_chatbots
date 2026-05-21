import os

from dataclasses import dataclass

def _env_bool(key: str, default: bool = False) -> bool:

    v = os.getenv(key)

    if v is None:

        return default

    return str(v).strip().lower() in {"1", "true", "yes", "y", "on"}

def _env_int(key: str, default: int) -> int:

    try:

        return int(os.getenv(key, str(default)))

    except Exception:

        return default

@dataclass

class Settings:

    ENV: str = os.getenv("APP_ENV", os.getenv("FLASK_ENV", "production"))

    PORT: int = _env_int("PORT", 3000)

    BASE_URL: str = os.getenv("BASE_URL", "")

    VERIFY_TOKEN: str = os.getenv("VERIFY_TOKEN", "")

    WHATSAPP_TOKEN: str = os.getenv("WHATSAPP_TOKEN", "")

    PHONE_NUMBER_ID: str = os.getenv("PHONE_NUMBER_ID", "")

    APP_SECRET: str = os.getenv("APP_SECRET", "")
    BOT_KEY: str = os.getenv("BOT_KEY", "disaster_whatsapp")

    REQUIRE_APP_SECRET_VERIFY: bool = _env_bool("REQUIRE_APP_SECRET_VERIFY", False)

    SCHEDULER_ENABLED: bool = _env_bool("SCHEDULER_ENABLED", True)

    FOLLOWUP_DELAY_HOURS: int = _env_int("FOLLOWUP_DELAY_HOURS", 1)

    DATABASE_URL: str = os.getenv("DATABASE_URL", "")

    DB_PATH: str = os.getenv("DB_PATH", "./data.sqlite")                   

    MEDIA_DIR: str = os.getenv("MEDIA_DIR", "./media")

    GIS_GEOCODER_URL: str = os.getenv(

        "GIS_GEOCODER_URL",

        "https://locationapi.durban.gov.za/server/rest/services/Geocoders/eThekwiniGeocoder/GeocodeServer",

    )

    GIS_TIMEOUT: int = _env_int("GIS_TIMEOUT", 12)

    COUNCILLORS_URL: str = os.getenv(

        "COUNCILLORS_URL",

        "https://sites.durban.gov.za/eThekwiniMobileAppAPIsPublic/api/eThekwini/GetCouncillors",

    )

    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")

settings = Settings()

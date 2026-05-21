from typing import Optional

from ..utils import db

def _candidate_keys(bot_key: str, name: str) -> list[str]:
    keys = []
    if bot_key:
        keys.append(f"{bot_key}.{name}")
    keys.append(name)
    return keys

def get_scoped_setting(bot_key: str, name: str, default: Optional[str] = None) -> Optional[str]:
    keys = _candidate_keys(bot_key, name)
    placeholders = ",".join(["%s"] * len(keys))
    sql = f"SELECT key, value FROM settings WHERE key IN ({placeholders})"
    rows = db.fetchall(sql, keys)
    values = {str((row or {}).get("key")): (row or {}).get("value") for row in rows}
    for key in keys:
        value = values.get(key)
        if value not in (None, ""):
            return str(value)
    return default

def get_bot_runtime_status(bot_key: str, default: str = "online") -> str:
    value = get_scoped_setting(bot_key, "bot_status", default=default) or default
    value = str(value).strip().lower()
    return value if value in {"online", "maintenance", "disabled"} else default

def get_followup_delay_hours(bot_key: str, default_hours: int = 48) -> int:
    raw = get_scoped_setting(bot_key, "followup_hours", default=str(default_hours))
    try:
        return max(1, int(str(raw).strip()))
    except Exception:
        return max(1, int(default_hours))

def get_max_people_helped_per_incident(bot_key: str, default_value: int = 500) -> int:
    raw = get_scoped_setting(bot_key, "max_people_helped_per_incident", default=str(default_value))
    try:
        return max(1, min(5000, int(str(raw).strip())))
    except Exception:
        return max(1, int(default_value))

def get_default_incident_status(bot_key: str, default_value: str = "open") -> str:
    raw = get_scoped_setting(bot_key, "default_incident_status", default=default_value)
    value = str(raw or default_value).strip().lower()
    return value if value in {"open", "in_progress", "closed"} else default_value

from datetime import datetime, timedelta
import hashlib
import json
import time
from urllib.parse import urljoin, urlparse
import re
from functools import wraps
import os
import mimetypes
from typing import Any, Dict
import csv
from io import StringIO

import requests
from flask import (
    Blueprint,
    render_template,
    current_app,
    request,
    redirect,
    url_for,
    flash,
    jsonify,
    make_response,
    session,
    Response,
    abort,
)

from werkzeug.security import check_password_hash

from ..utils import db

bp = Blueprint("dashboard", __name__, template_folder="../templates", static_folder="../static")

GRAPH = "https://graph.facebook.com/v19.0"

RATING_SCORES = {
    "excellent": 5,
    "good": 4,
    "okay": 3,
    "ok": 3,
    "poor": 2,
    "not helpful": 1,
}

SP_GRAPH_BASE = "https://graph.microsoft.com/v1.0"
_SP_GRAPH_CACHE = {"token": None, "token_exp": 0, "site_id": None, "drive_id": None}

def _env_value(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()

def _normalise_whatsapp_to_number(value: Any) -> str:
    digits = re.sub(r"\D+", "", "" if value is None else str(value))
    if not digits:
        raise ValueError("No recipient number is available for this incident.")
    if len(digits) == 10 and digits.startswith("0"):
        return "27" + digits[1:]
    if len(digits) == 11 and digits.startswith("27"):
        return digits
    if len(digits) >= 8:
        return digits
    raise ValueError("The recipient number is not valid for WhatsApp delivery.")

def _send_dashboard_whatsapp_text(to_number: str, message: str) -> Dict[str, Any]:
    phone_number_id = _env_value("PHONE_NUMBER_ID")
    token = _env_value("WHATSAPP_TOKEN")
    if not phone_number_id or not token:
        raise RuntimeError("WhatsApp sending is not configured on this dashboard service.")
    payload = {
        "messaging_product": "whatsapp",
        "to": to_number,
        "type": "text",
        "text": {"preview_url": False, "body": message[:4096]},
    }
    response = requests.post(
        f"{GRAPH}/{phone_number_id}/messages",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        data=json.dumps(payload),
        timeout=15,
    )
    if response.status_code >= 400:
        detail = response.text[:500]
        raise RuntimeError(f"WhatsApp API rejected the message: {detail}")
    return response.json()

def _sharepoint_enabled() -> bool:
    required = ["SP_TENANT_ID", "SP_CLIENT_ID", "SP_CLIENT_SECRET", "SP_SITE_URL", "SP_LIBRARY_NAME"]
    return all(_env_value(name) for name in required)

def _safe_storage_name(value: Any, max_len: int = 120) -> str:
    raw = "" if value is None else str(value).strip()
    if not raw:
        return "unknown"
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_")
    cleaned = [ch if ch in allowed else "_" for ch in raw]
    result = "".join(cleaned).strip("_")
    return (result or "unknown")[:max_len]

def _get_sp_token() -> str:
    now = int(time.time())
    cached = _SP_GRAPH_CACHE.get("token")
    exp = int(_SP_GRAPH_CACHE.get("token_exp") or 0)
    if cached and now < exp - 60:
        return str(cached)

    tenant = _env_value("SP_TENANT_ID")
    client_id = _env_value("SP_CLIENT_ID")
    client_secret = _env_value("SP_CLIENT_SECRET")
    if not all([tenant, client_id, client_secret]):
        raise RuntimeError("SharePoint credentials are not configured for the dashboard service")

    resp = requests.post(
        f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "client_credentials",
            "scope": "https://graph.microsoft.com/.default",
        },
        timeout=20,
    )
    resp.raise_for_status()
    payload = resp.json() or {}
    token = payload.get("access_token")
    if not token:
        raise RuntimeError("SharePoint token response did not include access_token")
    _SP_GRAPH_CACHE["token"] = token
    _SP_GRAPH_CACHE["token_exp"] = now + int(payload.get("expires_in") or 3600)
    return str(token)

def _parse_site_url(site_url: str) -> tuple[str, str]:
    site_url = site_url.rstrip("/")
    parsed = urlparse(site_url)
    return parsed.netloc, parsed.path

def _get_sp_site_id(token: str) -> str:
    cached = _SP_GRAPH_CACHE.get("site_id")
    if cached:
        return str(cached)
    hostname, site_path = _parse_site_url(_env_value("SP_SITE_URL"))
    resp = requests.get(f"{SP_GRAPH_BASE}/sites/{hostname}:{site_path}", headers={"Authorization": f"Bearer {token}"}, timeout=20)
    resp.raise_for_status()
    site_id = (resp.json() or {}).get("id")
    if not site_id:
        raise RuntimeError("SharePoint site id could not be resolved")
    _SP_GRAPH_CACHE["site_id"] = site_id
    return str(site_id)

def _get_sp_drive_id(token: str, site_id: str) -> str:
    cached = _SP_GRAPH_CACHE.get("drive_id")
    if cached:
        return str(cached)
    library = _env_value("SP_LIBRARY_NAME")
    resp = requests.get(f"{SP_GRAPH_BASE}/sites/{site_id}/drives", headers={"Authorization": f"Bearer {token}"}, timeout=20)
    resp.raise_for_status()
    for drive in (resp.json() or {}).get("value", []):
        if drive.get("name") == library:
            drive_id = drive.get("id")
            if drive_id:
                _SP_GRAPH_CACHE["drive_id"] = drive_id
                return str(drive_id)
    raise RuntimeError(f"SharePoint library '{library}' could not be found")

def _sp_item_rel_path(item: dict) -> str | None:
    parent_path = str((item.get("parentReference") or {}).get("path") or "")
    name = item.get("name")
    if not name:
        return None
    marker = "/root:"
    if marker in parent_path:
        parent_path = parent_path.split(marker, 1)[1].lstrip("/")
    else:
        parent_path = ""
    if parent_path:
        return f"{parent_path}/{name}"
    return str(name)

def _sp_list_children(path: str) -> list[dict]:
    token = _get_sp_token()
    site_id = _get_sp_site_id(token)
    drive_id = _get_sp_drive_id(token, site_id)
    rel_path = str(path or "").lstrip("/")
    resp = requests.get(
        f"{SP_GRAPH_BASE}/drives/{drive_id}/root:/{rel_path}:/children?$top=200",
        headers={"Authorization": f"Bearer {token}"},
        timeout=20,
    )
    if resp.status_code == 404:
        return []
    resp.raise_for_status()
    return list((resp.json() or {}).get("value") or [])

def _choose_sharepoint_media_item(items: list[dict], media_id: str | None = None) -> dict | None:
    files = [item for item in (items or []) if item.get("file")]
    if not files:
        return None
    if media_id:
        for item in files:
            if media_id in str(item.get("name") or ""):
                return item
    files.sort(key=lambda item: str(item.get("lastModifiedDateTime") or ""), reverse=True)
    return files[0]

def _resolve_sharepoint_media_for_incident(incident_ref: str | None, media_id: str | None = None) -> dict | None:
    if not _sharepoint_enabled() or not incident_ref:
        return None

    base_folder = _env_value("SP_FOLDER", "disaster_Chatbot").strip("/")
    safe_ref = _safe_storage_name(incident_ref, 64)
    search_roots = [
        f"{base_folder}/{safe_ref}/media/image",
        f"{base_folder}/{safe_ref}/media",
    ]
    for root in search_roots:
        children = _sp_list_children(root)
        item = _choose_sharepoint_media_item(children, media_id=media_id)
        if item:
            return {
                "path": _sp_item_rel_path(item),
                "web_url": item.get("webUrl"),
                "mime_type": ((item.get("file") or {}).get("mimeType") or "application/octet-stream"),
            }
        for child in children:
            if child.get("folder"):
                nested = _sp_list_children(_sp_item_rel_path(child) or "")
                item = _choose_sharepoint_media_item(nested, media_id=media_id)
                if item:
                    return {
                        "path": _sp_item_rel_path(item),
                        "web_url": item.get("webUrl"),
                        "mime_type": ((item.get("file") or {}).get("mimeType") or "application/octet-stream"),
                    }
    return None

def _download_sharepoint_media(path: str) -> tuple[bytes, str]:
    token = _get_sp_token()
    site_id = _get_sp_site_id(token)
    drive_id = _get_sp_drive_id(token, site_id)
    rel_path = str(path or "").lstrip("/")
    resp = requests.get(
        f"{SP_GRAPH_BASE}/drives/{drive_id}/root:/{rel_path}:/content",
        headers={"Authorization": f"Bearer {token}"},
        timeout=60,
    )
    if resp.status_code == 404:
        raise FileNotFoundError(rel_path)
    resp.raise_for_status()
    return resp.content, resp.headers.get("Content-Type", "application/octet-stream")

def _media_cache_root() -> str:
    root = _env_value("MEDIA_CACHE_DIR") or os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "media_cache"))
    os.makedirs(root, exist_ok=True)
    return root

def _media_cache_paths(incident_id: int, incident_ref: str | None, media_id: str | None) -> tuple[str, str]:
    safe_ref = _safe_storage_name(incident_ref or f"incident-{incident_id}", 64)
    safe_media = _safe_storage_name(media_id or "media", 64)
    base = os.path.join(_media_cache_root(), f"{incident_id}__{safe_ref}__{safe_media}")
    return base + ".bin", base + ".json"

def _read_cached_media(incident_id: int, incident_ref: str | None, media_id: str | None) -> tuple[bytes, str, str] | None:
    content_path, meta_path = _media_cache_paths(incident_id, incident_ref, media_id)
    if not (os.path.exists(content_path) and os.path.exists(meta_path)):
        return None
    try:
        with open(meta_path, "r", encoding="utf-8") as fh:
            meta = json.load(fh)
        with open(content_path, "rb") as fh:
            payload = fh.read()
        etag = str(meta.get("etag") or hashlib.sha256(payload).hexdigest())
        return payload, str(meta.get("content_type") or "application/octet-stream"), etag
    except Exception:
        current_app.logger.exception("Failed to read cached media for incident %s", incident_id)
        return None

def _write_cached_media(incident_id: int, incident_ref: str | None, media_id: str | None, content: bytes, content_type: str, source: str, details: dict | None = None) -> str:
    content_path, meta_path = _media_cache_paths(incident_id, incident_ref, media_id)
    etag = hashlib.sha256(content).hexdigest()
    with open(content_path, "wb") as fh:
        fh.write(content)
    with open(meta_path, "w", encoding="utf-8") as fh:
        json.dump({
            "content_type": content_type,
            "etag": etag,
            "source": source,
            "details": details or {},
            "cached_at": datetime.utcnow().isoformat() + "Z",
        }, fh, indent=2)
    return etag

def _media_response(content: bytes, content_type: str, etag: str) -> Response:
    incoming = (request.headers.get("If-None-Match") or "").strip().strip('"')
    if incoming and incoming == etag:
        resp = Response(status=304)
    else:
        resp = make_response(content)
        resp.headers["Content-Type"] = content_type or "application/octet-stream"
        resp.headers["Content-Disposition"] = "inline"
    resp.headers["ETag"] = etag
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp

def _pagination_pages(total_pages: int, page: int) -> list[int | None]:
    if total_pages <= 7:
        return list(range(1, total_pages + 1))
    pages: list[int | None] = [1]
    window_start = max(2, page - 2)
    window_end = min(total_pages - 1, page + 2)
    if window_start > 2:
        pages.append(None)
    pages.extend(range(window_start, window_end + 1))
    if window_end < total_pages - 1:
        pages.append(None)
    pages.append(total_pages)
    return pages

def _build_pagination(total_items: int, page: int, per_page: int) -> dict:
    total_items = max(0, int(total_items or 0))
    per_page = max(1, int(per_page or 1))
    total_pages = max(1, (total_items + per_page - 1) // per_page)
    page = max(1, min(int(page or 1), total_pages))
    start_item = 0 if total_items == 0 else ((page - 1) * per_page) + 1
    end_item = min(page * per_page, total_items)
    return {
        "page": page,
        "per_page": per_page,
        "total_items": total_items,
        "total_pages": total_pages,
        "start_item": start_item,
        "end_item": end_item,
        "has_prev": page > 1,
        "has_next": page < total_pages,
        "prev_page": page - 1,
        "next_page": page + 1,
        "pages": _pagination_pages(total_pages, page),
    }

def _request_args_without(*keys: str) -> dict:
    excluded = set(keys)
    return {k: v for k, v in request.args.items() if k not in excluded and v not in (None, "")}

def _page_arg(default: int = 1) -> int:
    raw = request.args.get("page", str(default))
    try:
        value = int(raw)
    except Exception:
        return default
    return max(1, value)

def _safe_next_url(target: str | None) -> str | None:
    if not target:
        return None
    candidate_url = urlparse(urljoin(request.host_url, target))
    ref = urlparse(request.host_url)
    if candidate_url.scheme not in ("http", "https"):
        return None
    if candidate_url.netloc != ref.netloc:
        return None
    return candidate_url.path or None

def _sql_explorer_enabled() -> bool:
    return bool(current_app.config.get("SQL_EXPLORER_ENABLED"))

def _normalize_rating_score(value) -> int | None:
    if value is None:
        return None
    key = str(value).strip().lower()
    if not key:
        return None
    if key.isdigit():
        num = int(key)
        return num if 1 <= num <= 5 else None
    return RATING_SCORES.get(key)

def _is_truthy_response(value) -> bool:
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "y", "yebo"}

def _clean_label(value, default="Unspecified") -> str:
    if value is None:
        return default
    label = str(value).strip()
    if not label or label.lower() in {"null", "none", "nan", "unknown"}:
        return default
    return label

def _row_get(row, key, default=None):
    if row is None:
        return default
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except Exception:
        pass
    if hasattr(row, "get"):
        try:
            return row.get(key, default)
        except Exception:
            pass
    return default

def _normalize_rating_label(value, default="No rating recorded") -> str:
    score = _normalize_rating_score(value)
    if score == 5:
        return "Excellent"
    if score == 4:
        return "Good"
    if score == 3:
        return "Okay"
    if score == 2:
        return "Poor"
    if score == 1:
        return "Not helpful"
    raw = str(value or "").strip().lower()
    if raw in {"", "unspecified", "unknown", "null", "none", "nan"}:
        return default
    return _clean_label(value, default=default)

def _bounded_non_negative_int(value, upper: int | None = None) -> int:
    try:
        num = int(value or 0)
    except Exception:
        return 0
    if num < 0:
        num = 0
    if upper is not None and num > upper:
        num = upper
    return num

def _group_session_step(step: str | None) -> str:
    step = str(step or "").strip().upper()
    if not step or step == "CHOOSE_LANGUAGE":
        return "Session started"
    if step == "END":
        return "Completed report"
    if step.startswith("FOLLOWUP"):
        return "Follow-up workflow"
    if step.startswith("ASK_") or step.startswith("CHOOSE_") or step.startswith("IMPACT_") or step.startswith("CONFIRM") or step.startswith("AFTER_"):
        return "Incident reporting in progress"
    return step.replace("_", " ").title()

def _setting_candidate_keys(bot_key: str | None, name: str) -> list[str]:
    keys = []
    if bot_key:
        keys.append(f"{bot_key}.{name}")
    keys.append(name)
    return keys

def _aggregate_rating_rows(rows):
    merged = {}
    for row in rows or []:
        label = _normalize_rating_label(_row_get(row, "rating"))
        merged[label] = merged.get(label, 0) + int(_row_get(row, "count", 0) or 0)
    out = []
    for label, count in merged.items():
        out.append({"rating": label, "count": count, "score": _normalize_rating_score(label) or 0})
    out.sort(key=lambda item: (-int(item.get("score") or 0), str(item.get("rating") or "")))
    return out

def _session_window_metrics(bot_key: str, interval_sql: str):
    active_sessions = db.fetchone(
        "SELECT COUNT(*) AS c FROM conversation_sessions WHERE COALESCE(bot_key,%s)=%s AND ended_at IS NULL",
        (bot_key, bot_key),
    ).get("c", 0)

    sessions_by_lang = _dicts(db.fetchall(
        "SELECT COALESCE(NULLIF(language, ''), 'Unknown') AS language, COUNT(*) AS count FROM conversation_sessions WHERE COALESCE(bot_key,%s)=%s AND started_at >= (NOW() - (%s)::interval) GROUP BY COALESCE(NULLIF(language, ''), 'Unknown') ORDER BY count DESC",
        (bot_key, bot_key, interval_sql),
    ))

    raw_steps = _dicts(db.fetchall(
        "SELECT final_step AS step, COUNT(*) AS count FROM conversation_sessions WHERE COALESCE(bot_key,%s)=%s AND ended_at IS NULL GROUP BY final_step ORDER BY count DESC",
        (bot_key, bot_key),
    ))
    grouped_steps = {}
    for row in raw_steps:
        label = _group_session_step(row.get("step"))
        grouped_steps[label] = grouped_steps.get(label, 0) + int(row.get("count") or 0)
    sessions_by_step = [{"step": k, "count": v} for k, v in grouped_steps.items() if k != "Session started"]
    sessions_by_step.sort(key=lambda item: item["count"], reverse=True)

    started_sessions = db.fetchone(
        "SELECT COUNT(*) AS c FROM conversation_sessions WHERE COALESCE(bot_key,%s)=%s AND started_at >= (NOW() - (%s)::interval)",
        (bot_key, bot_key, interval_sql),
    ).get("c", 0)
    started_incident_sessions = db.fetchone(
        "SELECT COUNT(*) AS c FROM conversation_sessions WHERE COALESCE(bot_key,%s)=%s AND started_at >= (NOW() - (%s)::interval) AND COALESCE(session_kind,'incident') <> 'followup'",
        (bot_key, bot_key, interval_sql),
    ).get("c", 0)
    completed_sessions = db.fetchone(
        "SELECT COUNT(*) AS c FROM conversation_sessions WHERE COALESCE(bot_key,%s)=%s AND started_at >= (NOW() - (%s)::interval) AND ended_at IS NOT NULL AND COALESCE(session_kind,'incident') <> 'followup'",
        (bot_key, bot_key, interval_sql),
    ).get("c", 0)
    followup_sessions = db.fetchone(
        "SELECT COUNT(*) AS c FROM conversation_sessions WHERE COALESCE(bot_key,%s)=%s AND started_at >= (NOW() - (%s)::interval) AND COALESCE(session_kind,'incident') = 'followup'",
        (bot_key, bot_key, interval_sql),
    ).get("c", 0)
    in_progress_sessions = db.fetchone(
        "SELECT COUNT(*) AS c FROM conversation_sessions WHERE COALESCE(bot_key,%s)=%s AND started_at >= (NOW() - (%s)::interval) AND ended_at IS NULL AND COALESCE(session_kind,'incident') <> 'followup'",
        (bot_key, bot_key, interval_sql),
    ).get("c", 0)
    completion_rate = (100.0 * completed_sessions / started_incident_sessions) if started_incident_sessions else 0.0

    funnel = [
        {"stage": "Session started", "count": int(started_sessions or 0)},
        {"stage": "Incident reporting in progress", "count": int(in_progress_sessions or 0)},
        {"stage": "Follow-up workflow", "count": int(followup_sessions or 0)},
        {"stage": "Completed report", "count": int(completed_sessions or 0)},
    ]
    return {
        "active_sessions": int(active_sessions or 0),
        "sessions_by_lang": sessions_by_lang,
        "sessions_by_step": sessions_by_step,
        "completed_sessions": int(completed_sessions or 0),
        "completion_rate": completion_rate,
        "funnel": funnel,
    }

def _safe_event_slug(value: str | None) -> str:
    label = _clean_label(value, default="reporting-window").lower()
    label = re.sub(r"[^a-z0-9]+", "-", label).strip("-")
    return label or "reporting-window"

def _build_event_catalog(bot_key: str, date_from: str | None = None, date_to: str | None = None):
    params = [bot_key]
    sql = (
        "SELECT DATE(created_at) AS event_day, COALESCE(NULLIF(category, ''), 'Unspecified') AS category, "
        "COUNT(*) AS incident_count, "
        "SUM(CASE WHEN LOWER(status) = 'open' THEN 1 ELSE 0 END) AS open_count, "
        "MAX(created_at) AS last_seen "
        "FROM incidents WHERE COALESCE(bot_key, 'disaster_whatsapp') = %s"
    )
    if date_from:
        sql += " AND date(created_at) >= date(%s)"
        params.append(date_from)
    if date_to:
        sql += " AND date(created_at) <= date(%s)"
        params.append(date_to)
    sql += (
        " GROUP BY DATE(created_at), COALESCE(NULLIF(category, ''), 'Unspecified')"
        " ORDER BY event_day DESC, incident_count DESC LIMIT 40"
    )
    rows = _dicts(db.execute(sql, params))
    events = []
    for row in rows:
        category = _clean_label(row.get("category"))
        event_day = _day_str(row.get("event_day")) or "unknown-date"
        label = f"{event_day} · {category}"
        events.append({
            "slug": _safe_event_slug(label),
            "label": label,
            "event_day": event_day,
            "category": category,
            "incident_count": int(row.get("incident_count") or 0),
            "open_count": int(row.get("open_count") or 0),
            "last_seen": row.get("last_seen"),
        })
    return events

def _load_operational_settings(bot_key: str | None = None) -> dict:
    values = {
        "feedback_household_cap": "500",
        "max_people_helped_per_incident": "500",
        "default_incident_status": "open",
    }
    try:
        keys = []
        for name in values:
            keys.extend(_setting_candidate_keys(bot_key, name))
        placeholders = ",".join(["%s"] * len(keys))
        rows = _dicts(db.execute(f"SELECT key, value FROM settings WHERE key IN ({placeholders})", tuple(keys)))
        settings_map = {row.get("key"): row.get("value") for row in rows}
        for name, default in values.items():
            for key in _setting_candidate_keys(bot_key, name):
                value = settings_map.get(key)
                if value not in (None, ""):
                    values[name] = str(value)
                    break
    except Exception:
        pass
    return values

def _save_operational_settings(bot_key: str | None, values: dict):
    clean = {}
    if "feedback_household_cap" in values:
        clean["feedback_household_cap"] = str(_bounded_non_negative_int(values.get("feedback_household_cap"), upper=5000) or 500)
    if "max_people_helped_per_incident" in values:
        clean["max_people_helped_per_incident"] = str(_bounded_non_negative_int(values.get("max_people_helped_per_incident"), upper=5000) or 500)
    if "default_incident_status" in values:
        status = str(values.get("default_incident_status") or "open").strip().lower()
        if status not in {"open", "in_progress", "closed"}:
            status = "open"
        clean["default_incident_status"] = status
    if not clean:
        return
    scoped_values = {f"{bot_key}.{k}": v for k, v in clean.items()} if bot_key else dict(clean)
    pool = db.get_pool()
    with pool.connection() as conn:
        _save_settings_map(conn, scoped_values)
        if bot_key == "disaster_whatsapp":
            _save_settings_map(conn, clean)

def _build_feedback_filter(bot_key: str | None = None, date_from: str | None = None, date_to: str | None = None):
    clauses = ["1=1"]
    params: list = []
    if bot_key:
        clauses.append("COALESCE(f.bot_key, i.bot_key, 'disaster_whatsapp') = %s")
        params.append(bot_key)

    status = request.args.get("status", "").strip().lower()
    ward = request.args.get("ward", "").strip()
    category = request.args.get("category", "").strip()
    q = request.args.get("q", "").strip()

    if status in {"closed", "resolved"}:
        clauses.append("LOWER(COALESCE(i.status, '')) IN ('closed','resolved')")
    elif status:
        clauses.append("LOWER(COALESCE(i.status, '')) = LOWER(%s)")
        params.append(status)
    if ward:
        clauses.append("COALESCE(i.ward, '') = %s")
        params.append(ward)
    if category:
        clauses.append("COALESCE(i.category, '') = %s")
        params.append(category)
    if q:
        like = f"%{q}%"
        clauses.append("(COALESCE(i.ref,'') LIKE %s OR COALESCE(i.full_name,'') LIKE %s OR COALESCE(i.location_text,'') LIKE %s)")
        params.extend([like, like, like])
    if date_from:
        clauses.append("date(i.created_at) >= date(%s)")
        params.append(date_from)
    if date_to:
        clauses.append("date(i.created_at) <= date(%s)")
        params.append(date_to)
    join_sql = " FROM incident_feedback f LEFT JOIN incidents i ON i.ref = COALESCE(f.incident_ref, f.ref) "
    where_sql = " WHERE " + " AND ".join(clauses)
    return join_sql, where_sql, params

def _build_followup_filter(bot_key: str | None = None):
    clauses = ["1=1"]
    params: list = []
    if bot_key:
        clauses.append("COALESCE(f.bot_key, i.bot_key, 'disaster_whatsapp') = %s")
        params.append(bot_key)
    join_sql = " FROM followups f LEFT JOIN incidents i ON i.ref = f.ref "
    where_sql = " WHERE " + " AND ".join(clauses)
    return join_sql, where_sql, params

def _is_safe_readonly_sql(query: str):
    cleaned = (query or "").strip()
    if not cleaned:
        return False, "Enter a SQL query."
    stripped = cleaned.rstrip(";").strip()
    if ";" in stripped:
        return False, "Only a single SQL statement is allowed."
    if not re.match(r"^(select|with)\b", stripped, flags=re.IGNORECASE):
        return False, "Only read-only SELECT/CTE queries are allowed in this environment."
    if re.search(r"\b(insert|update|delete|alter|drop|truncate|grant|revoke|copy|create|comment|vacuum|analyze|call|do|refresh)\b", stripped, flags=re.IGNORECASE):
        return False, "Only read-only SELECT/CTE queries are allowed in this environment."
    return True, stripped

                                                  

def _current_user():
    username = session.get("username")
    if not username:
        return None
    row = db.fetchone("SELECT username, role FROM users WHERE username = %s", (username,)
    ).fetchone()
    return dict(row) if row else None

def login_required(role: str | None = None):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            user = _current_user()
            if not user:
                return redirect(url_for("dashboard.login", next=request.path))
            if role:
                allowed_roles = [r.strip() for r in role.split(",")]
                if user["role"] not in allowed_roles:
                    flash("You do not have permission to view that page.", "danger")
                    return redirect(url_for("dashboard.overview"))
            return fn(*args, **kwargs, user=user)

        return wrapper

    return decorator

                                                 

@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        row = db.fetchone("SELECT username, password_hash, role FROM users WHERE username = %s",
            (username,),
        ).fetchone()
        if row and check_password_hash(row["password_hash"], password):
            session["username"] = row["username"]
            flash("Welcome back.", "success")
            return redirect(_safe_next_url(request.args.get("next")) or url_for("dashboard.overview"))
        flash("Invalid username or password.", "danger")
    return render_template("dashboard/login.html")

@bp.route("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "info")
    return redirect(url_for("dashboard.login"))

                                             

def _get_bots():
    rows = db.fetchall("SELECT key, name FROM bots WHERE is_active = 1 ORDER BY name")
    return [dict(r) for r in rows]

def _get_selected_bot():
    bots = _get_bots()
    if bots:
        default_key = bots[0]["key"]
    else:
        default_key = "disaster_whatsapp"
    selected = request.args.get("bot") or session.get("bot_key") or default_key
    if bots and selected not in [b["key"] for b in bots]:
        selected = default_key
    session["bot_key"] = selected
    return selected, bots

def _load_settings_map(conn):
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT key, value FROM settings")
            rows = cur.fetchall() or []
    except Exception:
        return {}
    out = {}
    for r in rows:
        key = _row_get(r, "key", None)
        value = _row_get(r, "value", None)
        if key is None and isinstance(r, (tuple, list)) and len(r) >= 2:
            key, value = r[0], r[1]
        if key is None:
            continue
        out[str(key)] = value
    return out

def _save_settings_map(conn, values: dict):
    with conn.cursor() as cur:
        for k, v in values.items():
            cur.execute(
                "INSERT INTO settings(key, value) VALUES(%s, %s) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, str(v)),
            )
    conn.commit()

def _load_bot_settings(conn, bot_key: str):
    current = _load_settings_map(conn)
    defaults = {
        "followup_hours": current.get("followup_hours", "48"),
        "bot_status": current.get("bot_status", "online"),
    }
    scoped = {}
    for name, default in defaults.items():
        scoped[name] = current.get(f"{bot_key}.{name}", current.get(name, default))
    return scoped, current

def _save_bot_settings(conn, bot_key: str, values: dict):
    scoped_values = {f"{bot_key}.{k}": v for k, v in values.items()}
    _save_settings_map(conn, scoped_values)
    if bot_key == "disaster_whatsapp":
        _save_settings_map(conn, values)

def _dicts(rows):
    out = []
    for r in rows or []:
        if isinstance(r, dict):
            out.append(dict(r))
        else:
            try:
                out.append(dict(r))
            except Exception:
                continue
    return out

def _day_str(value):
    if value is None:
        return None
    return str(value)[:10]

def _normalize_series_rows(rows):
    out = []
    for row in rows or []:
        item = dict(row)
        if "day" in item:
            item["day"] = _day_str(item.get("day"))
        out.append(item)
    return out

def _zero_fill_daily(rows, days: int = 30):
    rows = _normalize_series_rows(rows)
    lookup = {str(r.get("day")): int(r.get("count") or 0) for r in rows if r.get("day")}
    end = datetime.utcnow().date()
    start = end - timedelta(days=max(0, days - 1))
    out = []
    day = start
    while day <= end:
        key = day.isoformat()
        out.append({"day": key, "count": lookup.get(key, 0)})
        day += timedelta(days=1)
    return out

def _sort_rating_rows(rows):
    ordered = []
    for row in rows or []:
        item = dict(row)
        item["rating"] = _clean_label(item.get("rating"))
        score = _normalize_rating_score(item.get("rating")) or 0
        item["score"] = score
        ordered.append(item)
    ordered.sort(key=lambda x: (-int(x.get("score") or 0), str(x.get("rating") or "")))
    return ordered

def _sensitive_column(name: str) -> bool:
    n = str(name or "").strip().lower()
    if not n:
        return False
    return any(token in n for token in ["password", "secret", "token"])

def _sanitize_sql_rows(rows):
    sanitized = []
    for row in rows or []:
        clean = {}
        for key, value in dict(row).items():
            clean[key] = "[redacted]" if _sensitive_column(key) else value
        sanitized.append(clean)
    return sanitized

def _apply_incident_filters(base_query: str, params: list, bot_key: str):
    wheres = ["1=1"]

    if bot_key:
        wheres.append("COALESCE(bot_key, 'disaster_whatsapp') = %s")
        params.append(bot_key)

    status = request.args.get("status", "").strip().lower()
    ward = request.args.get("ward", "").strip()
    category = request.args.get("category", "").strip()
    q = request.args.get("q", "").strip()
    date_from = request.args.get("date_from")
    date_to = request.args.get("date_to")

    if status in {"closed", "resolved"}:
        wheres.append("LOWER(status) IN ('closed','resolved')")
    elif status:
        wheres.append("LOWER(status) = LOWER(%s)")
        params.append(status)
    if ward:
        wheres.append("ward = %s")
        params.append(ward)
    if category:
        wheres.append("category = %s")
        params.append(category)
    if q:
        wheres.append("(ref LIKE %s OR full_name LIKE %s OR location_text LIKE %s)")
        like = f"%{q}%"
        params.extend([like, like, like])
    if date_from:
        wheres.append("date(created_at) >= date(%s)")
        params.append(date_from)
    if date_to:
        wheres.append("date(created_at) <= date(%s)")
        params.append(date_to)

    sql = f"""{base_query} WHERE {' AND '.join(wheres)}"""
    return sql, params

def _incident_live_state(bot_key: str) -> dict:
    params: list = []
    base = (
        "SELECT COUNT(*) AS total, "
        "MAX(GREATEST(COALESCE(updated_at, created_at), created_at)) AS latest, "
        "MAX(id) AS max_id FROM incidents"
    )
    sql, params = _apply_incident_filters(base, params, bot_key)
    row = db.execute(sql, params).fetchone() or {}
    latest = str(row.get("latest") or "")
    total = int(row.get("total") or 0)
    max_id = int(row.get("max_id") or 0)
    return {"signature": f"{total}:{latest}:{max_id}", "total": total, "latest": latest, "max_id": max_id}

def _media_live_state(bot_key: str) -> dict:
    explorer_params: list = [bot_key]
    sql = (
        "SELECT COUNT(*) AS total, MAX(created_at) AS latest, MAX(id) AS max_id "
        "FROM incidents WHERE COALESCE(photo_media_id, '') <> '' AND COALESCE(bot_key, 'disaster_whatsapp') = %s"
    )
    ward_filter = (request.args.get("ward_filter") or "").strip()
    category_filter = (request.args.get("category_filter") or "").strip()
    date_from = request.args.get("date_from") or None
    date_to = request.args.get("date_to") or None
    q = (request.args.get("q") or "").strip()
    if ward_filter:
        sql += " AND ward = %s"
        explorer_params.append(ward_filter)
    if category_filter:
        sql += " AND category = %s"
        explorer_params.append(category_filter)
    if date_from:
        sql += " AND date(created_at) >= date(%s)"
        explorer_params.append(date_from)
    if date_to:
        sql += " AND date(created_at) <= date(%s)"
        explorer_params.append(date_to)
    if q:
        like = f"%{q}%"
        sql += " AND (ref LIKE %s OR full_name LIKE %s OR location_text LIKE %s)"
        explorer_params.extend([like, like, like])
    row = db.execute(sql, explorer_params).fetchone() or {}
    latest = str(row.get("latest") or "")
    total = int(row.get("total") or 0)
    max_id = int(row.get("max_id") or 0)
    return {"signature": f"{total}:{latest}:{max_id}", "total": total, "latest": latest, "max_id": max_id}

def _followup_live_state(bot_key: str) -> dict:
    row = db.execute(
        "SELECT COUNT(*) AS total, MAX(GREATEST(COALESCE(updated_at, created_at), created_at)) AS latest, MAX(id) AS max_id FROM followups WHERE COALESCE(bot_key, 'disaster_whatsapp') = %s",
        (bot_key,),
    ).fetchone() or {}
    latest = str(row.get("latest") or "")
    total = int(row.get("total") or 0)
    max_id = int(row.get("max_id") or 0)
    return {"signature": f"{total}:{latest}:{max_id}", "total": total, "latest": latest, "max_id": max_id}

@bp.route("/live-state")
@login_required(role="admin,manager,analyst")
def live_state(user):
    bot_key, bots = _get_selected_bot()
    view = (request.args.get("view") or "").strip().lower()
    if view == "incidents":
        payload = _incident_live_state(bot_key)
    elif view == "media":
        payload = _media_live_state(bot_key)
    elif view == "followups":
        payload = _followup_live_state(bot_key)
    else:
        payload = {"signature": "", "total": 0, "latest": ""}
    payload["view"] = view
    payload["bot_key"] = bot_key
    return jsonify(payload)

                                              

@bp.route("/")
@login_required()
def overview(user):
    bot_key, bots = _get_selected_bot()

    totals_params: list = []
    totals_base = (
        "SELECT COUNT(*) AS total, "
        "SUM(CASE WHEN LOWER(status) = 'open' THEN 1 ELSE 0 END) AS open_count, "
        "SUM(CASE WHEN LOWER(status) IN ('closed','resolved') THEN 1 ELSE 0 END) AS closed_count "
        "FROM incidents"
    )
    totals_sql, totals_params = _apply_incident_filters(totals_base, totals_params, bot_key)
    totals = db.execute(totals_sql, totals_params).fetchone()

    recent_params: list = []
    recent_base = "SELECT COUNT(*) AS c FROM incidents"
    recent_sql, recent_params = _apply_incident_filters(recent_base, recent_params, bot_key)
    recent_sql += " AND created_at >= (NOW() - INTERVAL '1 day')"
    row = db.execute(recent_sql, recent_params).fetchone()
    recent_24h = (row or {}).get("c", 0)

    impact_params: list = []
    impact_base = (
        "SELECT "
        "SUM(COALESCE(impact_total_damage, 0)) AS total_damage, "
        "SUM(COALESCE(impact_partial_damage, 0)) AS partial_damage, "
        "SUM(COALESCE(impact_injuries, 0)) AS injuries, "
        "SUM(COALESCE(impact_fatalities, 0)) AS fatalities, "
        "SUM(COALESCE(impact_children_elderly_disabled, 0)) AS vulnerable_affected "
        "FROM incidents"
    )
    impact_sql, impact_params = _apply_incident_filters(impact_base, impact_params, bot_key)
    impact_totals = db.execute(impact_sql, impact_params).fetchone()

    cat_params: list = []
    cat_base = (
        "SELECT COALESCE(category, 'Unspecified') AS category, COUNT(*) AS count "
        "FROM incidents"
    )
    cat_sql, cat_params = _apply_incident_filters(cat_base, cat_params, bot_key)
    cat_sql += " GROUP BY COALESCE(category, 'Unspecified') ORDER BY count DESC"
    by_category = _dicts(db.execute(cat_sql, cat_params))

    daily_params: list = []
    daily_base = "SELECT DATE(created_at) AS day, COUNT(*) AS count FROM incidents"
    daily_sql, daily_params = _apply_incident_filters(daily_base, daily_params, bot_key)
    daily_sql += " AND created_at >= (NOW() - INTERVAL '30 days') GROUP BY DATE(created_at) ORDER BY day"
    daily = _zero_fill_daily(_dicts(db.execute(daily_sql, daily_params)), days=30)

    date_from = request.args.get("date_from")
    date_to = request.args.get("date_to")
    feedback_join_sql, feedback_where_sql, feedback_params = _build_feedback_filter(bot_key, date_from, date_to)
    ratings_sql = "SELECT COALESCE(NULLIF(TRIM(f.rating), ''), 'Unspecified') AS rating, COUNT(*) AS count " + feedback_join_sql + feedback_where_sql + " GROUP BY COALESCE(NULLIF(TRIM(f.rating), ''), 'Unspecified')"
    ratings = _aggregate_rating_rows(_dicts(db.execute(ratings_sql, feedback_params)))

    rr_params: list = []
    rr_base = "SELECT from_number, COUNT(*) AS cnt FROM incidents"
    rr_sql, rr_params = _apply_incident_filters(rr_base, rr_params, bot_key)
    rr_sql += " GROUP BY from_number HAVING COUNT(*) > 1"
    repeat_stats = db.execute(
        f"SELECT COUNT(*) AS reporter_count, COALESCE(SUM(cnt),0) AS incident_count FROM ({rr_sql}) sub",
        rr_params,
    ).fetchone() or {"reporter_count": 0, "incident_count": 0}

    map_params: list = []
    map_base = (
        "SELECT id, ref, ward, category, subcategory, status, created_at, "
        "location_text, location_lat, location_lng FROM incidents"
    )
    map_sql, map_params = _apply_incident_filters(map_base, map_params, bot_key)
    map_sql += " AND location_lat IS NOT NULL AND location_lng IS NOT NULL ORDER BY created_at DESC LIMIT 250"
    map_incidents = _dicts(db.execute(map_sql, map_params))

    return render_template(
        "dashboard/overview.html",
        user=user,
        bots=bots,
        selected_bot=bot_key,
        totals=totals,
        recent_24h=recent_24h,
        impact_totals=impact_totals,
        by_category=by_category,
        daily=daily,
        ratings=ratings,
        repeat_stats=repeat_stats,
        map_incidents=map_incidents,
    )

@bp.route("/executive-summary")
@login_required()
def executive_summary(user):
    bot_key, bots = _get_selected_bot()

    date_from = request.args.get("date_from")
    date_to = request.args.get("date_to")
    auto_print = request.args.get("auto_print")

    totals_params: list = []
    totals_base = (
        "SELECT COUNT(*) AS total, "
        "SUM(CASE WHEN LOWER(status) = 'open' THEN 1 ELSE 0 END) AS open_count, "
        "SUM(CASE WHEN LOWER(status) IN ('closed','resolved') THEN 1 ELSE 0 END) AS closed_count, "
        "SUM(CASE WHEN LOWER(status) = 'in_progress' THEN 1 ELSE 0 END) AS in_progress_count FROM incidents"
    )
    totals_sql, totals_params = _apply_incident_filters(totals_base, totals_params, bot_key)
    totals = db.execute(totals_sql, totals_params).fetchone()

    impact_params: list = []
    impact_base = (
        "SELECT SUM(COALESCE(impact_total_damage, 0)) AS total_damage, "
        "SUM(COALESCE(impact_partial_damage, 0)) AS partial_damage, "
        "SUM(COALESCE(impact_injuries, 0)) AS injuries, "
        "SUM(COALESCE(impact_fatalities, 0)) AS fatalities, "
        "SUM(COALESCE(impact_children_elderly_disabled, 0)) AS vulnerable_affected FROM incidents"
    )
    impact_sql, impact_params = _apply_incident_filters(impact_base, impact_params, bot_key)
    impact_totals = db.execute(impact_sql, impact_params).fetchone()

    top_categories_params: list = []
    top_categories_base = "SELECT COALESCE(NULLIF(category, ''), 'Unspecified') AS category, COUNT(*) AS count FROM incidents"
    top_categories_sql, top_categories_params = _apply_incident_filters(top_categories_base, top_categories_params, bot_key)
    top_categories_sql += " GROUP BY COALESCE(NULLIF(category, ''), 'Unspecified') ORDER BY count DESC LIMIT 6"
    top_categories = _dicts(db.execute(top_categories_sql, top_categories_params))

    top_wards_params: list = []
    top_wards_base = (
        "SELECT COALESCE(NULLIF(ward, ''), 'Unspecified') AS ward, COUNT(*) AS count, "
        "SUM(CASE WHEN LOWER(status) = 'open' THEN 1 ELSE 0 END) AS open_count FROM incidents"
    )
    top_wards_sql, top_wards_params = _apply_incident_filters(top_wards_base, top_wards_params, bot_key)
    top_wards_sql += " GROUP BY COALESCE(NULLIF(ward, ''), 'Unspecified') ORDER BY count DESC LIMIT 8"
    top_wards = _dicts(db.execute(top_wards_sql, top_wards_params))

    daily_incidents_params: list = []
    daily_incidents_base = "SELECT DATE(created_at) AS day, COUNT(*) AS count FROM incidents"
    daily_incidents_sql, daily_incidents_params = _apply_incident_filters(daily_incidents_base, daily_incidents_params, bot_key)
    daily_incidents_sql += " GROUP BY DATE(created_at) ORDER BY day"
    daily_incidents = _zero_fill_daily(_dicts(db.execute(daily_incidents_sql, daily_incidents_params)), days=30)

    settings_map = _load_operational_settings(bot_key)
    household_cap = _bounded_non_negative_int(settings_map.get("feedback_household_cap"), upper=5000) or 500

    feedback_join_sql, feedback_where_sql, feedback_params = _build_feedback_filter(bot_key, date_from, date_to)
    raw_rating_rows = _dicts(
        db.execute(
            "SELECT COALESCE(NULLIF(TRIM(f.rating), ''), 'Unspecified') AS rating, COUNT(*) AS count " + feedback_join_sql + feedback_where_sql + " GROUP BY COALESCE(NULLIF(TRIM(f.rating), ''), 'Unspecified')",
            feedback_params,
        )
    )
    rating_rows = _aggregate_rating_rows(raw_rating_rows)
    rating_total = 0
    rating_weighted_sum = 0
    for r in rating_rows:
        val = _normalize_rating_score(r.get("rating"))
        if val is None:
            continue
        c = _bounded_non_negative_int(r.get("count"))
        rating_total += c
        rating_weighted_sum += val * c
    avg_rating = (rating_weighted_sum / rating_total) if rating_total else None

    citizen_feedback = db.execute(
        "SELECT COUNT(*) AS total_feedback, "
        "AVG(CASE WHEN household_supported_count BETWEEN 0 AND %s THEN household_supported_count END) AS avg_households_supported, "
        "SUM(CASE WHEN LOWER(COALESCE(helped,'')) IN ('yes','only partially') THEN 1 ELSE 0 END) AS positive_helped "
        + feedback_join_sql + feedback_where_sql,
        [household_cap] + feedback_params,
    ).fetchone() or {}

    total_msgs = db.execute("SELECT COUNT(*) AS c FROM webhooks_seen WHERE COALESCE(bot_key, 'disaster_whatsapp') = %s", (bot_key,))["c"]
    last_7d_msgs = db.fetchone("SELECT COUNT(*) AS c FROM webhooks_seen WHERE COALESCE(bot_key, 'disaster_whatsapp') = %s AND received_at >= (NOW() - INTERVAL '7 days')", (bot_key,))["c"]

    conv_clauses = ["COALESCE(bot_key, 'disaster_whatsapp') = %s"]
    conv_params = [bot_key]
    if date_from:
        conv_clauses.append("date(started_at) >= date(%s)")
        conv_params.append(date_from)
    if date_to:
        conv_clauses.append("date(started_at) <= date(%s)")
        conv_params.append(date_to)
    conv_where = " WHERE " + " AND ".join(conv_clauses)

    active_sessions = db.fetchone("SELECT COUNT(*) AS c FROM conversation_sessions" + conv_where + " AND ended_at IS NULL", conv_params).get("c", 0)
    completed_sessions = db.fetchone("SELECT COUNT(*) AS c FROM conversation_sessions" + conv_where + " AND ended_at IS NOT NULL AND COALESCE(session_kind,'incident') <> 'followup'", conv_params).get("c", 0)
    started_sessions = db.fetchone("SELECT COUNT(*) AS c FROM conversation_sessions" + conv_where, conv_params).get("c", 0)
    started_incident_sessions = db.fetchone("SELECT COUNT(*) AS c FROM conversation_sessions" + conv_where + " AND COALESCE(session_kind,'incident') <> 'followup'", conv_params).get("c", 0)
    completion_rate = ((100.0 * completed_sessions / started_incident_sessions) if started_incident_sessions else 0.0)

    funnel_rows = _dicts(db.fetchall("SELECT final_step AS step, COUNT(*) AS count FROM conversation_sessions" + conv_where + " AND ended_at IS NULL GROUP BY final_step", conv_params))
    funnel_map = {}
    for row in funnel_rows:
        stage = _group_session_step(row.get("step"))
        funnel_map[stage] = funnel_map.get(stage, 0) + int(row.get("count") or 0)
    followup_count = db.fetchone("SELECT COUNT(*) AS c FROM conversation_sessions" + conv_where + " AND COALESCE(session_kind,'incident') = 'followup'", conv_params).get("c", 0)
    funnel = [
        {"stage": "Session started", "count": int(started_sessions or 0)},
        {"stage": "Incident reporting in progress", "count": int(funnel_map.get("Incident reporting in progress", 0))},
        {"stage": "Follow-up workflow", "count": int(followup_count or 0)},
        {"stage": "Completed report", "count": int(completed_sessions or 0)},
    ]

    return render_template(
        "dashboard/executive_summary.html",
        user=user, bots=bots, selected_bot=bot_key, totals=totals,
        impact_totals=impact_totals, top_categories=top_categories, top_wards=top_wards,
        rating_rows=rating_rows, avg_rating=avg_rating, total_msgs=total_msgs,
        last_7d_msgs=last_7d_msgs, active_sessions=active_sessions,
        completed_sessions=completed_sessions, completion_rate=completion_rate,
        funnel=funnel, daily_incidents=daily_incidents, date_from=date_from,
        date_to=date_to, auto_print=auto_print, citizen_feedback=citizen_feedback,
    )

@bp.route("/event-report")
@login_required()
def event_report(user):
    bot_key, bots = _get_selected_bot()

    date_from = request.args.get("date_from")
    date_to = request.args.get("date_to")
    event_slug = (request.args.get("event") or "").strip()
    auto_print = request.args.get("auto_print")

    event_catalog = _build_event_catalog(bot_key, date_from=date_from, date_to=date_to)
    active_event = None
    if event_catalog:
        active_event = next((e for e in event_catalog if e["slug"] == event_slug), event_catalog[0])
    event_name = active_event["label"] if active_event else ((request.args.get("event_name") or "").strip() or "Filtered reporting window")

    params: list = []
    base_query = (
        "SELECT id, ref, status, ward, category, subcategory, impact_household_scope, impact_total_damage, "
        "impact_partial_damage, impact_injuries, impact_fatalities, impact_children_elderly_disabled, "
        "impact_public_infra, impact_roads_access, created_at, updated_at, full_name, location_text FROM incidents"
    )
    sql, params = _apply_incident_filters(base_query, params, bot_key)
    if active_event:
        sql += " AND DATE(created_at) = DATE(%s) AND COALESCE(NULLIF(category, ''), 'Unspecified') = %s"
        params.extend([active_event["event_day"], active_event["category"]])
    sql += " ORDER BY created_at DESC"
    rows = _dicts(db.execute(sql, params))

    total_incidents = len(rows)
    open_count = sum(1 for r in rows if str(r.get("status") or "").lower() == "open")
    in_progress_count = sum(1 for r in rows if str(r.get("status") or "").lower() == "in_progress")
    closed_count = sum(1 for r in rows if str(r.get("status") or "").lower() in {"closed", "resolved"})

    household_scope_responses = sum(1 for r in rows if (r.get("impact_household_scope") or "").strip())
    roads_access_yes = sum(1 for r in rows if _is_truthy_response(r.get("impact_roads_access")))

    impact_totals = {
        "household_scope_responses": household_scope_responses,
        "total_damage": sum(_bounded_non_negative_int(r.get("impact_total_damage")) for r in rows),
        "partial_damage": sum(_bounded_non_negative_int(r.get("impact_partial_damage")) for r in rows),
        "injuries": sum(_bounded_non_negative_int(r.get("impact_injuries")) for r in rows),
        "fatalities": sum(_bounded_non_negative_int(r.get("impact_fatalities")) for r in rows),
        "vulnerable_affected": sum(_bounded_non_negative_int(r.get("impact_children_elderly_disabled")) for r in rows),
        "public_infra": sum(_bounded_non_negative_int(r.get("impact_public_infra")) for r in rows),
        "roads_access_yes": roads_access_yes,
    }

    top_categories = {}
    top_wards = {}
    for r in rows:
        cat = _clean_label(r.get("category"))
        ward = _clean_label(r.get("ward"))
        top_categories[cat] = top_categories.get(cat, 0) + 1
        top_wards[ward] = top_wards.get(ward, 0) + 1

    top_categories = [{"category": k, "count": v} for k, v in sorted(top_categories.items(), key=lambda item: item[1], reverse=True)[:10]]
    top_wards = [{"ward": k, "count": v} for k, v in sorted(top_wards.items(), key=lambda item: item[1], reverse=True)[:10]]

    return render_template(
        "dashboard/event_report.html",
        user=user, bots=bots, selected_bot=bot_key, event_name=event_name,
        date_from=date_from, date_to=date_to, auto_print=auto_print, rows=rows,
        total_incidents=total_incidents, open_count=open_count, closed_count=closed_count,
        impact_totals=impact_totals, top_categories=top_categories, top_wards=top_wards,
        event_catalog=event_catalog, active_event=active_event, in_progress_count=in_progress_count,
    )

@bp.route("/incident-lookup", methods=["GET", "POST"])
@login_required()
def incident_lookup(user):
    bot_key, bots = _get_selected_bot()

    ref = (request.values.get("ref") or "").strip()
    incident = None
    error = None

    if ref:
    
        row = db.execute(
            "SELECT * FROM incidents WHERE ref = %s AND COALESCE(bot_key, 'disaster_whatsapp') = %s", (ref, bot_key)
        ).fetchone()

        
        
        if not row:
            like = f"%{ref}%"
            row = db.execute(
                "SELECT * FROM incidents WHERE ref LIKE %s AND COALESCE(bot_key, 'disaster_whatsapp') = %s "
                "ORDER BY created_at DESC LIMIT 1",
                (like, bot_key),
            ).fetchone()

        if row:
            incident = dict(row)
        else:
            error = "No incident found for that reference. Try a broader search (e.g. only the numeric part)."

    return render_template(
        "dashboard/incident_lookup.html",
        user=user,
        bots=bots,
        selected_bot=bot_key,
        ref=ref,
        incident=incident,
        error=error,
    )

@bp.route("/incidents/by-ref/<ref>")
@login_required()
def incident_by_ref(user, ref):
    bot_key, bots = _get_selected_bot()

    row = db.execute(
        "SELECT id FROM incidents WHERE ref = %s AND COALESCE(bot_key, 'disaster_whatsapp') = %s", (ref, bot_key)
    ).fetchone()

    if not row:
        flash("Incident with reference %s was not found." % ref, "warning")
        return redirect(url_for("dashboard.incidents", q=ref))

    return redirect(url_for("dashboard.incident_detail", incident_id=row["id"]))

                                               

@bp.post("/incidents/<int:incident_id>/message")
@login_required(role="admin,manager,analyst")
def send_incident_message(user, incident_id: int):
    bot_key, bots = _get_selected_bot()
    row = db.execute(
        "SELECT id, ref, from_number, contact_number, full_name FROM incidents WHERE id = %s AND COALESCE(bot_key, 'disaster_whatsapp') = %s",
        (incident_id, bot_key),
    ).fetchone()
    if not row:
        flash("Incident not found.", "warning")
        return redirect(url_for("dashboard.incidents"))

    message = (request.form.get("message") or "").strip()
    target_choice = (request.form.get("target") or "from_number").strip()
    if not message:
        flash("Please enter a message before sending.", "warning")
        return redirect(url_for("dashboard.incident_detail", incident_id=incident_id))
    if len(message) > 1000:
        flash("Please keep dashboard messages under 1000 characters.", "warning")
        return redirect(url_for("dashboard.incident_detail", incident_id=incident_id))

    target_value = row.get("contact_number") if target_choice == "contact_number" else row.get("from_number")
    if not target_value:
        target_value = row.get("from_number") or row.get("contact_number")

    try:
        to_number = _normalise_whatsapp_to_number(target_value)
        _send_dashboard_whatsapp_text(to_number, message)
    except Exception as exc:
        current_app.logger.exception("Dashboard WhatsApp send failed for incident %s", row.get("ref"))
        flash(str(exc), "danger")
        return redirect(url_for("dashboard.incident_detail", incident_id=incident_id))

    flash(f"WhatsApp message sent for incident {row.get('ref')}.", "success")
    return redirect(url_for("dashboard.incident_detail", incident_id=incident_id))

@bp.post("/incidents/<int:incident_id>/status")
@login_required(role="admin,manager,analyst")
def update_incident_status(user, incident_id: int):
    bot_key, bots = _get_selected_bot()
    next_status = (request.form.get("status") or "").strip().lower()
    allowed = {"open", "in_progress", "closed", "resolved", "reopened"}
    if next_status not in allowed:
        flash("Invalid incident status.", "warning")
        return redirect(request.referrer or url_for("dashboard.incident_detail", incident_id=incident_id))
    stored_status = "open" if next_status == "reopened" else ("closed" if next_status == "resolved" else next_status)
    db.execute(
        "UPDATE incidents SET status = %s, updated_at = NOW(), last_update_by = %s WHERE id = %s AND COALESCE(bot_key, 'disaster_whatsapp') = %s",
        (stored_status, user["username"], incident_id, bot_key),
    )
    flash(f"Incident status updated to {stored_status.replace('_', ' ')}.", "success")
    return redirect(request.referrer or url_for("dashboard.incident_detail", incident_id=incident_id))

@bp.post("/followups/<int:followup_id>/status")
@login_required(role="admin,manager,analyst")
def update_followup_status(user, followup_id: int):
    bot_key, bots = _get_selected_bot()
    next_status = (request.form.get("status") or "").strip().lower()
    allowed = {"pending", "sent", "completed", "closed", "cancelled", "no_response"}
    if next_status not in allowed:
        flash("Invalid follow-up status.", "warning")
        return redirect(request.referrer or url_for("dashboard.followups"))
    db.execute("UPDATE followups SET status = %s, updated_at = NOW() WHERE id = %s AND COALESCE(bot_key, 'disaster_whatsapp') = %s", (next_status, followup_id, bot_key))
    flash(f"Follow-up updated to {next_status.replace('_', ' ')}.", "success")
    return redirect(request.referrer or url_for("dashboard.followups"))

@bp.route("/incidents")
@login_required()
def incidents(user):
    bot_key, bots = _get_selected_bot()

    page = _page_arg(1)
    per_page = 50

    count_params: list = []
    count_sql, count_params = _apply_incident_filters("SELECT COUNT(*) AS total FROM incidents", count_params, bot_key)
    total_rows = int((db.execute(count_sql, count_params).fetchone() or {}).get("total") or 0)
    pagination = _build_pagination(total_rows, page, per_page)

    params: list = []
    base_query = (
        "SELECT id, ref, status, created_at, ward, category, subcategory, "
        "location_text, full_name, photo_media_id "
        "FROM incidents"
    )
    sql, params = _apply_incident_filters(base_query, params, bot_key)
    sql += " ORDER BY created_at DESC LIMIT %s OFFSET %s"
    params.extend([pagination["per_page"], (pagination["page"] - 1) * pagination["per_page"]])
    rows = _dicts(db.execute(sql, params))

    wards = [
        r["ward"]
        for r in db.execute(
            "SELECT DISTINCT ward FROM incidents WHERE COALESCE(bot_key, 'disaster_whatsapp') = %s AND ward IS NOT NULL AND ward <> '' ORDER BY ward",
            (bot_key,),
        )
    ]
    categories = [
        r["category"]
        for r in db.execute(
            "SELECT DISTINCT category FROM incidents WHERE COALESCE(bot_key, 'disaster_whatsapp') = %s AND category IS NOT NULL AND category <> '' ORDER BY category",
            (bot_key,),
        )
    ]

    filters = {
        "status": request.args.get("status", ""),
        "ward": request.args.get("ward", ""),
        "category": request.args.get("category", ""),
        "q": request.args.get("q", ""),
        "date_from": request.args.get("date_from") or "",
        "date_to": request.args.get("date_to") or "",
    }

    return render_template(
        "dashboard/incidents.html",
        user=user,
        bots=bots,
        selected_bot=bot_key,
        rows=rows,
        wards=wards,
        categories=categories,
        filters=filters,
        pagination=pagination,
        page_args=_request_args_without("page"),
        live_view="incidents",
        live_state=_incident_live_state(bot_key),
    )

@bp.route("/incidents/<int:incident_id>")
@login_required()
def incident_detail(user, incident_id: int):
    bot_key, bots = _get_selected_bot()

    row = db.execute(
        "SELECT * FROM incidents WHERE id = %s AND COALESCE(bot_key, 'disaster_whatsapp') = %s", (incident_id, bot_key)
    ).fetchone()
    if not row:
        flash("Incident not found.", "warning")
        return redirect(url_for("dashboard.incidents"))

    incident = dict(row)
    incident["media_inline_url"] = url_for("dashboard.incident_media_stream", incident_id=incident_id)
    incident["media_view_url"] = url_for("dashboard.incident_media", incident_id=incident_id)

    feedback = _dicts(
        db.execute(
            "SELECT * FROM incident_feedback "
            "WHERE ref = %s AND COALESCE(bot_key, 'disaster_whatsapp') = %s "
            "ORDER BY created_at DESC "
            "LIMIT 10",
            (incident.get("ref"), bot_key),
        )
    )
    for fb in feedback:
        fb["rating"] = _normalize_rating_label(fb.get("rating"))

    followups = _dicts(
        db.execute(
            "SELECT f.*, fb.rating AS citizen_rating, fb.helped AS citizen_helped, fb.nearby_supported AS citizen_nearby_supported, fb.household_supported_count AS citizen_households_supported, fb.created_at AS citizen_feedback_at "
            "FROM followups f "
            "LEFT JOIN LATERAL ("
            "  SELECT rating, helped, nearby_supported, household_supported_count, created_at "
            "  FROM incident_feedback fb WHERE fb.ref = f.ref AND COALESCE(fb.bot_key, 'disaster_whatsapp') = %s ORDER BY created_at DESC LIMIT 1"
            ") fb ON TRUE "
            "WHERE f.ref = %s AND COALESCE(f.bot_key, 'disaster_whatsapp') = %s ORDER BY f.due_at ASC",
            (bot_key, incident.get("ref"), bot_key),
        )
    )

    for f in followups:
        if "from_number" not in f:
            f["from_number"] = f.get("to_number")
        if "message" not in f:
            f["message"] = ""
        f["citizen_rating"] = _normalize_rating_label(f.get("citizen_rating"), default="No feedback yet")
        f["citizen_helped"] = _clean_label(f.get("citizen_helped"), default="No feedback yet")

    return render_template(
        "dashboard/incident_detail.html",
        user=user,
        bots=bots,
        selected_bot=bot_key,
        incident=incident,
        followups=followups,
        feedback=feedback,
    )

                                                       

@bp.route("/followups")
@login_required(role="admin,manager,analyst")
def followups(user):
    bot_key, bots = _get_selected_bot()
    page = _page_arg(1)
    per_page = 50

    total = int((db.execute(
        "SELECT COUNT(*) AS total FROM followups WHERE COALESCE(bot_key, 'disaster_whatsapp') = %s",
        (bot_key,),
    ).fetchone() or {}).get("total") or 0)
    pagination = _build_pagination(total, page, per_page)

    rows = _dicts(db.execute(
        "SELECT f.*, i.status AS incident_status, "
        "fb.rating AS citizen_rating, fb.helped AS citizen_helped, fb.nearby_supported AS citizen_nearby_supported, "
        "fb.household_supported_count AS citizen_households_supported, fb.created_at AS citizen_feedback_at "
        "FROM followups f "
        "LEFT JOIN incidents i ON i.ref = f.ref "
        "LEFT JOIN LATERAL ("
        "  SELECT rating, helped, nearby_supported, household_supported_count, created_at "
        "  FROM incident_feedback fb WHERE fb.ref = f.ref AND COALESCE(fb.bot_key, 'disaster_whatsapp') = %s ORDER BY created_at DESC LIMIT 1"
        ") fb ON TRUE "
        "WHERE COALESCE(f.bot_key, i.bot_key, 'disaster_whatsapp') = %s "
        "ORDER BY f.due_at ASC NULLS LAST, f.created_at DESC LIMIT %s OFFSET %s",
        (bot_key, bot_key, pagination["per_page"], (pagination["page"] - 1) * pagination["per_page"])
    ))

    def _to_naive_dt(v):
        if v is None:
            return None
        if isinstance(v, datetime):
            return v.replace(tzinfo=None)
        s = str(v).strip()
        if not s:
            return None
        for fmt in ("%Y-%m-%d %H:%M:%S%z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(s, fmt).replace(tzinfo=None)
            except Exception:
                pass
        return None

    now = datetime.utcnow()
    sla_total_closed = 0
    sla_closed_on_time = 0
    sla_closed_late = 0
    for r in rows:
        due = _to_naive_dt(r.get("due_at"))
        updated = _to_naive_dt(r.get("updated_at"))
        status = str(r.get("status") or "").lower()
        r["is_overdue"] = bool(due and due < now and status in ("pending", "open", "sent"))
        if status in ("completed", "closed") and due is not None and updated is not None:
            sla_total_closed += 1
            if updated <= due:
                sla_closed_on_time += 1
            else:
                sla_closed_late += 1
        if "from_number" not in r:
            r["from_number"] = r.get("to_number")
        if "message" not in r:
            r["message"] = ""
        r["citizen_rating"] = _normalize_rating_label(r.get("citizen_rating"), default="No feedback yet")
        r["citizen_helped"] = _clean_label(r.get("citizen_helped"), default="No feedback yet")
        r["citizen_nearby_supported"] = _clean_label(r.get("citizen_nearby_supported"), default="No feedback yet")

    overdue_count = sum(1 for r in rows if r["is_overdue"])
    completed_count = sum(1 for r in rows if str(r.get("status") or "").lower() in ("completed", "closed"))
    sla_on_time_pct = (sla_closed_on_time * 100 / sla_total_closed) if sla_total_closed else 0.0

    return render_template(
        "dashboard/followups.html",
        user=user,
        bots=bots,
        selected_bot=bot_key,
        rows=rows,
        overdue_count=overdue_count,
        completed_count=completed_count,
        total=total,
        sla_total_closed=sla_total_closed,
        sla_closed_on_time=sla_closed_on_time,
        sla_closed_late=sla_closed_late,
        sla_on_time_pct=sla_on_time_pct,
        pagination=pagination,
        page_args=_request_args_without("page"),
        live_view="followups",
        live_state=_followup_live_state(bot_key),
    )

@bp.route("/feedback")
@login_required()
def feedback(user):
    bot_key, bots = _get_selected_bot()
    settings_map = _load_operational_settings(bot_key)
    household_cap = _bounded_non_negative_int(settings_map.get("feedback_household_cap"), upper=5000) or 500
    date_from = request.args.get("date_from")
    date_to = request.args.get("date_to")
    feedback_join_sql, feedback_where_sql, feedback_params = _build_feedback_filter(bot_key, date_from, date_to)

    rows = _dicts(db.execute("SELECT f.* " + feedback_join_sql + feedback_where_sql + " ORDER BY f.created_at DESC LIMIT 1000", feedback_params))
    for r in rows:
        r["rating"] = _normalize_rating_label(r.get("rating"))
        r["helped"] = _clean_label(r.get("helped"), default="Unknown")
        r["nearby_supported"] = _clean_label(r.get("nearby_supported"), default="Unknown")

    raw_rating_rows = _dicts(db.execute(
        "SELECT COALESCE(NULLIF(TRIM(f.rating), ''), 'Unspecified') AS rating, COUNT(*) AS count " + feedback_join_sql + feedback_where_sql + " GROUP BY COALESCE(NULLIF(TRIM(f.rating), ''), 'Unspecified')",
        feedback_params,
    ))
    ratings = _aggregate_rating_rows(raw_rating_rows)

    helped_rows = _dicts(db.execute(
        "SELECT COALESCE(NULLIF(TRIM(f.helped), ''), 'Unknown') AS label, COUNT(*) AS count " + feedback_join_sql + feedback_where_sql + " GROUP BY COALESCE(NULLIF(TRIM(f.helped), ''), 'Unknown')",
        feedback_params,
    ))
    helped_counts = { _clean_label(r.get("label"), default="Unknown"): int(r.get("count") or 0) for r in helped_rows }

    nearby_rows = _dicts(db.execute(
        "SELECT COALESCE(NULLIF(TRIM(f.nearby_supported), ''), 'Unknown') AS label, COUNT(*) AS count " + feedback_join_sql + feedback_where_sql + " GROUP BY COALESCE(NULLIF(TRIM(f.nearby_supported), ''), 'Unknown')",
        feedback_params,
    ))
    nearby_counts = { _clean_label(r.get("label"), default="Unknown"): int(r.get("count") or 0) for r in nearby_rows }

    metrics = db.execute(
        "SELECT COUNT(*) AS total_feedback, "
        "AVG(CASE WHEN f.household_supported_count BETWEEN 0 AND %s THEN f.household_supported_count END) AS avg_households_supported, "
        "SUM(CASE WHEN f.household_supported_count IS NOT NULL AND NOT (f.household_supported_count BETWEEN 0 AND %s) THEN 1 ELSE 0 END) AS excluded_outliers "
        + feedback_join_sql + feedback_where_sql,
        [household_cap, household_cap] + feedback_params,
    ).fetchone() or {}

    avg_households_supported = float(metrics.get("avg_households_supported") or 0.0)
    excluded_outliers = int(metrics.get("excluded_outliers") or 0)
    total_feedback = int(metrics.get("total_feedback") or 0)

    return render_template(
        "dashboard/feedback.html", user=user, bots=bots, selected_bot=bot_key,
        rows=rows, ratings=ratings, helped_counts=helped_counts, nearby_counts=nearby_counts,
        avg_households_supported=avg_households_supported, household_cap=household_cap,
        excluded_outliers=excluded_outliers, total_feedback=total_feedback,
    )

@bp.route("/followups/export")
@login_required(role="admin,manager,analyst")
def followups_export(user):
    bot_key, bots = _get_selected_bot()
    follow_join_sql, follow_where_sql, follow_params = _build_followup_filter(bot_key)
    rows = _dicts(db.execute("SELECT f.* " + follow_join_sql + follow_where_sql + " ORDER BY f.created_at DESC", follow_params))
    headers = list(rows[0].keys()) if rows else []
    si = StringIO()
    writer = csv.writer(si)
    if headers:
        writer.writerow(headers)
        for r in rows:
            writer.writerow([r.get(h, "") for h in headers])
    output = si.getvalue()
    resp = Response(output, mimetype="text/csv")
    resp.headers["Content-Disposition"] = "attachment; filename=followups_export.csv"
    return resp

@bp.route("/incidents/export")
@login_required(role="admin,manager,analyst")
def incidents_export(user):
    bot_key, bots = _get_selected_bot()

    params: list = []
    base_query = "SELECT * FROM incidents"
    sql, params = _apply_incident_filters(base_query, params, bot_key)
    sql += " ORDER BY created_at DESC"

    rows = _dicts(db.execute(sql, params))
    if rows:
        headers = list(rows[0].keys())
    else:
        headers = []

    si = StringIO()
    writer = csv.writer(si)
    if headers:
        writer.writerow(headers)
        for r in rows:
            writer.writerow([r.get(h, "") for h in headers])

    output = si.getvalue()
    filename = "incidents_export.csv"
    resp = Response(output, mimetype="text/csv")
    resp.headers["Content-Disposition"] = f"attachment; filename={filename}"
    return resp

@bp.route("/feedback/export")
@login_required(role="admin,manager,analyst")
def feedback_export(user):
    bot_key, bots = _get_selected_bot()
    feedback_join_sql, feedback_where_sql, feedback_params = _build_feedback_filter(bot_key)
    rows = _dicts(db.execute("SELECT f.* " + feedback_join_sql + feedback_where_sql + " ORDER BY f.created_at DESC", feedback_params))
    headers = list(rows[0].keys()) if rows else []
    si = StringIO()
    writer = csv.writer(si)
    if headers:
        writer.writerow(headers)
        for r in rows:
            writer.writerow([r.get(h, "") for h in headers])
    output = si.getvalue()
    filename = "feedback_export.csv"
    resp = Response(output, mimetype="text/csv")
    resp.headers["Content-Disposition"] = f"attachment; filename={filename}"
    return resp

@bp.route("/map")
@login_required()
def incident_map(user):
    bot_key, bots = _get_selected_bot()

    map_params: list = []
    map_base = (
        "SELECT id, ref, ward, category, subcategory, status, created_at, "
        "location_text, location_lat, location_lng "
        "FROM incidents"
    )
    map_sql, map_params = _apply_incident_filters(map_base, map_params, bot_key)
    map_sql += (
        " AND location_lat IS NOT NULL AND location_lng IS NOT NULL "
        "ORDER BY created_at DESC "
        "LIMIT 500"
    )
    rows = _dicts(db.execute(map_sql, map_params))

    center_lat = None
    center_lng = None
    if rows:
        for r in rows:
            lat = r.get("location_lat")
            lng = r.get("location_lng")
            if lat is not None and lng is not None:
                center_lat = lat
                center_lng = lng
                break

    if center_lat is None or center_lng is None:
        center_lat = -29.8587
        center_lng = 31.0218

    ward_rows = db.execute(
        "SELECT DISTINCT ward FROM incidents WHERE COALESCE(bot_key, 'disaster_whatsapp') = %s AND ward IS NOT NULL AND ward <> '' ORDER BY ward", (bot_key,))
    wards = [row["ward"] for row in ward_rows]

    cat_rows = db.fetchall("SELECT DISTINCT category FROM incidents WHERE COALESCE(bot_key, 'disaster_whatsapp') = %s AND category IS NOT NULL AND category <> '' ORDER BY category", (bot_key,))
    categories = [row["category"] for row in cat_rows]

    return render_template(
        "dashboard/map.html",
        user=user,
        bots=bots,
        selected_bot=bot_key,
        incidents=rows,
        center_lat=center_lat,
        center_lng=center_lng,
        wards=wards,
        categories=categories,
    )

                                                                    

@bp.route("/wards")
@login_required()
def wards_analytics(user):
    bot_key, bots = _get_selected_bot()

    summary_params: list = []
    summary_base = (
        "SELECT COALESCE(NULLIF(ward, ''), 'Unspecified') AS ward, "
        "COUNT(*) AS total_incidents, "
        "SUM(CASE WHEN LOWER(status) = 'open' THEN 1 ELSE 0 END) AS open_incidents, "
        "SUM(CASE WHEN LOWER(status) IN ('closed','resolved') THEN 1 ELSE 0 END) AS closed_incidents, "
        "SUM(CASE WHEN LOWER(status) = 'in_progress' THEN 1 ELSE 0 END) AS in_progress_incidents "
        "FROM incidents"
    )
    summary_sql, summary_params = _apply_incident_filters(summary_base, summary_params, bot_key)
    summary_sql += " GROUP BY COALESCE(NULLIF(ward, ''), 'Unspecified') ORDER BY total_incidents DESC"
    ward_rows = _dicts(db.fetchall(summary_sql, summary_params))

    total_wards = len(ward_rows)
    total_incidents_all = sum(r.get("total_incidents", 0) for r in ward_rows)
    top_ward = ward_rows[0]["ward"] if ward_rows else None
    top_ward_count = ward_rows[0]["total_incidents"] if ward_rows else 0
    highest_open_rate_ward = None
    highest_open_rate_pct = 0.0
    backlog_ward = None
    backlog_open_count = 0
    for r in ward_rows:
        total = r.get("total_incidents", 0) or 0
        open_c = r.get("open_incidents", 0) or 0
        if total > 0:
            rate = open_c / float(total)
            if rate > highest_open_rate_pct:
                highest_open_rate_pct = rate
                highest_open_rate_ward = r.get("ward")
        if open_c > backlog_open_count:
            backlog_open_count = open_c
            backlog_ward = r.get("ward")

    chart_wards = [r["ward"] for r in ward_rows[:12]]
    chart_totals = [r["total_incidents"] for r in ward_rows[:12]]
    chart_open = [r["open_incidents"] for r in ward_rows[:12]]
    chart_closed = [r["closed_incidents"] for r in ward_rows[:12]]
    chart_in_progress = [r.get("in_progress_incidents", 0) for r in ward_rows[:12]]

    daily_params: list = []
    daily_base = "SELECT COALESCE(NULLIF(ward, ''), 'Unspecified') AS ward, DATE(created_at) AS day, COUNT(*) AS count FROM incidents"
    daily_sql, daily_params = _apply_incident_filters(daily_base, daily_params, bot_key)
    daily_sql += " GROUP BY COALESCE(NULLIF(ward, ''), 'Unspecified'), DATE(created_at) ORDER BY day"
    daily_rows = _normalize_series_rows(_dicts(db.fetchall(daily_sql, daily_params)))

    days = sorted({row.get("day") for row in daily_rows if row.get("day")})
    ward_names = [row.get("ward") for row in ward_rows]
    if days:
        ward_daily_rows = []
        index = {(row.get("ward"), row.get("day")): int(row.get("count") or 0) for row in daily_rows}
        for ward_name in ward_names:
            for day in days:
                ward_daily_rows.append({"ward": ward_name, "day": day, "count": index.get((ward_name, day), 0)})
    else:
        ward_daily_rows = []

    default_ward_for_timeseries = request.args.get("ward") or (chart_wards[0] if chart_wards else (ward_rows[0]["ward"] if ward_rows else None))
    ward_timeseries_end = days[-1] if days else _day_str(datetime.utcnow().date())

    return render_template("dashboard/wards.html", user=user, bots=bots, selected_bot=bot_key, wards=ward_rows, total_wards=total_wards, total_incidents_all=total_incidents_all, top_ward=top_ward, top_ward_count=top_ward_count, highest_open_rate_ward=highest_open_rate_ward, highest_open_rate_pct=highest_open_rate_pct, backlog_ward=backlog_ward, backlog_open_count=backlog_open_count, chart_wards=chart_wards, chart_totals=chart_totals, chart_open=chart_open, chart_closed=chart_closed, chart_in_progress=chart_in_progress, ward_daily=ward_daily_rows, default_ward_for_timeseries=default_ward_for_timeseries, ward_timeseries_end=ward_timeseries_end)

@bp.route("/bot-analytics")
@login_required()
def bot_analytics(user):
    bot_key, bots = _get_selected_bot()
    days = _bounded_non_negative_int(request.args.get("days") or 30, upper=365) or 30
    interval_sql = f"{days} days"

    total_msgs = db.execute("SELECT COUNT(*) AS c FROM webhooks_seen WHERE COALESCE(bot_key, 'disaster_whatsapp') = %s", (bot_key,))["c"]
    period_msgs = db.fetchone("SELECT COUNT(*) AS c FROM webhooks_seen WHERE COALESCE(bot_key, 'disaster_whatsapp') = %s AND received_at >= (NOW() - (%s)::interval)", (bot_key, interval_sql))["c"]
    last_24h_msgs = db.fetchone("SELECT COUNT(*) AS c FROM webhooks_seen WHERE COALESCE(bot_key, 'disaster_whatsapp') = %s AND received_at >= (NOW() - INTERVAL '1 day')", (bot_key,))["c"]
    last_7d_msgs = db.fetchone("SELECT COUNT(*) AS c FROM webhooks_seen WHERE COALESCE(bot_key, 'disaster_whatsapp') = %s AND received_at >= (NOW() - INTERVAL '7 days')", (bot_key,))["c"]
    daily_msgs = _zero_fill_daily(_dicts(db.fetchall("SELECT DATE(received_at) AS day, COUNT(*) AS count FROM webhooks_seen WHERE COALESCE(bot_key, 'disaster_whatsapp') = %s AND received_at >= (NOW() - (%s)::interval) GROUP BY DATE(received_at) ORDER BY day", (bot_key, interval_sql))), days=days)

    session_metrics = _session_window_metrics(bot_key, interval_sql)

    return render_template("dashboard/bot_analytics.html", user=user, bots=bots, selected_bot=bot_key, total_msgs=total_msgs, period_msgs=period_msgs, period_days=days, last_24h_msgs=last_24h_msgs, last_7d_msgs=last_7d_msgs, daily_msgs=daily_msgs, active_sessions=session_metrics["active_sessions"], sessions_by_lang=session_metrics["sessions_by_lang"], sessions_by_step=session_metrics["sessions_by_step"], completed_sessions=session_metrics["completed_sessions"], completion_rate=session_metrics["completion_rate"], funnel=session_metrics["funnel"])

def _resolve_media_url(media_id: str, token: str) -> str:
    r = requests.get(
        f"{GRAPH}/{media_id}",
        headers={"Authorization": f"Bearer {token}"},
        timeout=20,
    )
    r.raise_for_status()
    data = r.json()
    return data["url"]

def _download_media(url: str, token: str):
    r = requests.get(
        url,
        headers={"Authorization": f"Bearer {token}"},
        timeout=60,
    )
    r.raise_for_status()
    return r.content, r.headers.get("Content-Type", "application/octet-stream")

def _incident_media_record(incident_ref: str | None, media_id: str | None, bot_key: str) -> dict | None:
    if not incident_ref:
        return None
    row = None
    if media_id:
        row = db.execute(
            "SELECT * FROM incident_media WHERE incident_ref = %s AND media_id = %s AND COALESCE(bot_key, 'disaster_whatsapp') = %s ORDER BY created_at DESC NULLS LAST LIMIT 1",
            (incident_ref, media_id, bot_key),
        ).fetchone()
    if row:
        return dict(row)
    row = db.execute(
        "SELECT * FROM incident_media WHERE incident_ref = %s AND COALESCE(bot_key, 'disaster_whatsapp') = %s ORDER BY created_at DESC NULLS LAST LIMIT 1",
        (incident_ref, bot_key),
    ).fetchone()
    return dict(row) if row else None

def _upsert_incident_media_row(incident_ref: str, media_id: str, bot_key: str, **values) -> None:
    db.execute(
        """
        INSERT INTO incident_media(
            incident_ref, media_id, media_type, source_provider, storage_provider,
            sharepoint_path, sharepoint_web_url, mime_type, created_at, bot_key
        )
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,NOW(),%s)
        ON CONFLICT (incident_ref, media_id, bot_key)
        DO UPDATE SET
            media_type = COALESCE(EXCLUDED.media_type, incident_media.media_type),
            source_provider = COALESCE(EXCLUDED.source_provider, incident_media.source_provider),
            storage_provider = COALESCE(EXCLUDED.storage_provider, incident_media.storage_provider),
            sharepoint_path = COALESCE(EXCLUDED.sharepoint_path, incident_media.sharepoint_path),
            sharepoint_web_url = COALESCE(EXCLUDED.sharepoint_web_url, incident_media.sharepoint_web_url),
            mime_type = COALESCE(EXCLUDED.mime_type, incident_media.mime_type)
        """,
        (
            incident_ref,
            media_id,
            values.get("media_type") or "image",
            values.get("source_provider") or "whatsapp",
            values.get("storage_provider") or "whatsapp",
            values.get("sharepoint_path"),
            values.get("sharepoint_web_url"),
            values.get("mime_type"),
            bot_key,
        ),
    )

def _load_incident_media_payload(incident_id: int, incident_ref: str | None, media_id: str | None, bot_key: str) -> tuple[bytes, str, str, str]:
    cached = _read_cached_media(incident_id, incident_ref, media_id)
    if cached:
        content, ctype, etag = cached
        return content, ctype, etag, "cache"

    media_row = _incident_media_record(incident_ref, media_id, bot_key)
    if media_row and media_row.get("sharepoint_path") and _sharepoint_enabled():
        try:
            content, ctype = _download_sharepoint_media(str(media_row.get("sharepoint_path")))
            etag = _write_cached_media(incident_id, incident_ref, media_id, content, ctype, "sharepoint", media_row)
            return content, ctype, etag, "sharepoint"
        except Exception:
            current_app.logger.exception("SharePoint path download failed for incident %s", incident_id)

    if _sharepoint_enabled() and incident_ref:
        try:
            resolved = _resolve_sharepoint_media_for_incident(incident_ref, media_id=media_id)
            if resolved and resolved.get("path"):
                content, ctype = _download_sharepoint_media(str(resolved.get("path")))
                _upsert_incident_media_row(
                    incident_ref,
                    media_id or str((media_row or {}).get("media_id") or f"ref-{incident_ref}"),
                    bot_key,
                    storage_provider="sharepoint",
                    sharepoint_path=resolved.get("path"),
                    sharepoint_web_url=resolved.get("web_url"),
                    mime_type=ctype or resolved.get("mime_type"),
                )
                etag = _write_cached_media(incident_id, incident_ref, media_id, content, ctype, "sharepoint", resolved)
                return content, ctype, etag, "sharepoint"
        except Exception:
            current_app.logger.exception("SharePoint discovery fallback failed for incident %s", incident_id)

    token = os.getenv("WHATSAPP_TOKEN", "")
    if token and media_id:
        url = _resolve_media_url(media_id, token)
        content, ctype = _download_media(url, token)
        if incident_ref:
            _upsert_incident_media_row(incident_ref, media_id, bot_key, storage_provider="whatsapp", mime_type=ctype)
        etag = _write_cached_media(incident_id, incident_ref, media_id, content, ctype, "whatsapp", {"media_id": media_id})
        return content, ctype, etag, "whatsapp"

    raise FileNotFoundError(f"No persistent media source is available for incident {incident_id}")

@bp.route("/incidents/<int:incident_id>/media")
@login_required(role="admin,manager,analyst")
def incident_media(user, incident_id: int):
    bot_key, bots = _get_selected_bot()
    row = db.execute(
        "SELECT id, ref, category, subcategory, created_at, status, location_text, photo_media_id FROM incidents WHERE id = %s AND COALESCE(bot_key, 'disaster_whatsapp') = %s", (incident_id, bot_key)
    ).fetchone()
    media_id = _row_get(row, "photo_media_id", None)
    if media_id is None and isinstance(row, (tuple, list)) and len(row) >= 8:
        media_id = row[7]
    if not row:
        flash("Incident not found.", "warning")
        return redirect(url_for("dashboard.incidents"))
    if not media_id:
        flash("No media is associated with this incident.", "warning")
        return redirect(url_for("dashboard.incident_detail", incident_id=incident_id))
    incident = dict(row) if isinstance(row, dict) else {
        "id": incident_id,
        "ref": _row_get(row, 1),
        "category": _row_get(row, 2),
        "subcategory": _row_get(row, 3),
        "created_at": _row_get(row, 4),
        "status": _row_get(row, 5),
        "location_text": _row_get(row, 6),
        "photo_media_id": media_id,
    }
    media_available = bool(media_id and (os.getenv("WHATSAPP_TOKEN", "") or _sharepoint_enabled() or _read_cached_media(incident_id, incident.get("ref"), media_id)))
    return render_template("dashboard/media_viewer.html", user=user, bots=bots, selected_bot=bot_key, incident=incident, media_available=media_available, media_stream_url=url_for("dashboard.incident_media_stream", incident_id=incident_id))

@bp.route("/incidents/<int:incident_id>/media/raw")
@login_required(role="admin,manager,analyst")
def incident_media_stream(user, incident_id: int):
    bot_key, bots = _get_selected_bot()
    row = db.execute(
        "SELECT id, ref, photo_media_id FROM incidents WHERE id = %s AND COALESCE(bot_key, 'disaster_whatsapp') = %s", (incident_id, bot_key)
    ).fetchone()
    if not row:
        return Response("Incident not found", status=404, mimetype="text/plain")
    incident_ref = _row_get(row, "ref") if isinstance(row, dict) else _row_get(row, 1)
    media_id = _row_get(row, "photo_media_id", None)
    if media_id is None and isinstance(row, (tuple, list)) and len(row) >= 3:
        media_id = row[2]
    if not media_id:
        return Response("No media is associated with this incident.", status=404, mimetype="text/plain")

    try:
        content, ctype, etag, source = _load_incident_media_payload(incident_id, incident_ref, media_id, bot_key)
        current_app.logger.info("Serving incident %s media via %s", incident_id, source)
        return _media_response(content, ctype, etag)
    except FileNotFoundError as exc:
        current_app.logger.warning("Persistent media not found for incident %s: %s", incident_id, exc)
        return Response("Media not found", status=404, mimetype="text/plain")
    except Exception:
        current_app.logger.exception("Failed to stream media for incident %s", incident_id)
        return Response("Failed to load media", status=502, mimetype="text/plain")

@bp.route("/media", methods=["GET", "POST"])
@login_required(role="admin,manager")
def media(user):
    bot_key, bots = _get_selected_bot()

    default_folder = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "media_downloads"))
    output_dir = default_folder

    token = os.getenv("WHATSAPP_TOKEN", "")
    last_result: Dict | None = None

    q = (request.values.get("q") or "").strip()
    ward_filter = (request.values.get("ward_filter") or "").strip()
    category_filter = (request.values.get("category_filter") or "").strip()
    date_from = request.values.get("date_from") or None
    date_to = request.values.get("date_to") or None

    if request.method == "POST":
        scope = request.form.get("scope", "all")
        ward = request.form.get("ward") or None
        params: list = [bot_key]
        base_query = "SELECT id, ref, photo_media_id, ward, created_at FROM incidents WHERE COALESCE(photo_media_id, '') <> '' AND COALESCE(bot_key, 'disaster_whatsapp') = %s"
        wheres: list[str] = []
        if scope == "recent":
            wheres.append("created_at >= (NOW() - INTERVAL '7 days')")
        if ward:
            wheres.append("ward = %s")
            params.append(ward)
        if wheres:
            base_query += " AND " + " AND ".join(wheres)
        rows = _dicts(db.execute(base_query, params))
        successes = []
        failures = []
        os.makedirs(output_dir, exist_ok=True)
        for r in rows:
            ref = str(r.get("ref") or "")
            media_id = r.get("photo_media_id")
            if not media_id:
                continue
            try:
                content, ctype, etag, source = _load_incident_media_payload(int(r.get("id") or 0), ref, media_id, bot_key)
                ext = mimetypes.guess_extension(ctype or "", strict=False) or ".bin"
                safe_ref = ref.replace("/", "_")
                out_path = os.path.join(output_dir, f"{safe_ref}{ext}")
                with open(out_path, "wb") as fh:
                    fh.write(content)
                successes.append({"ref": ref, "file": out_path, "content_type": ctype, "source": source})
            except Exception as exc:
                failures.append({"ref": ref, "error": str(exc)})
        if successes or failures:
            flash(f"Media export complete. {len(successes)} success, {len(failures)} failed.", "success")
        last_result = {"successes": successes, "failures": failures, "output_dir": output_dir, "total": len(rows)}

    ward_rows = db.execute("SELECT DISTINCT ward FROM incidents WHERE COALESCE(bot_key, 'disaster_whatsapp') = %s AND ward IS NOT NULL AND ward <> '' ORDER BY ward", (bot_key,))
    wards = [row["ward"] for row in ward_rows]
    cat_rows = db.fetchall("SELECT DISTINCT category FROM incidents WHERE COALESCE(bot_key, 'disaster_whatsapp') = %s AND category IS NOT NULL AND category <> '' ORDER BY category", (bot_key,))
    categories = [row["category"] for row in cat_rows]

    explorer_filters: list[str] = []
    explorer_params: list = [bot_key]
    if ward_filter:
        explorer_filters.append("ward = %s")
        explorer_params.append(ward_filter)
    if category_filter:
        explorer_filters.append("category = %s")
        explorer_params.append(category_filter)
    if date_from:
        explorer_filters.append("date(created_at) >= date(%s)")
        explorer_params.append(date_from)
    if date_to:
        explorer_filters.append("date(created_at) <= date(%s)")
        explorer_params.append(date_to)
    if q:
        like = f"%{q}%"
        explorer_filters.append("(ref LIKE %s OR full_name LIKE %s OR location_text LIKE %s)")
        explorer_params.extend([like, like, like])

    where_suffix = (" AND " + " AND ".join(explorer_filters)) if explorer_filters else ""

    count_row = db.execute(
        "SELECT COUNT(*) AS total FROM incidents WHERE COALESCE(photo_media_id, '') <> '' AND COALESCE(bot_key, 'disaster_whatsapp') = %s" + where_suffix,
        explorer_params,
    ).fetchone() or {}
    pagination = _build_pagination(int(count_row.get("total") or 0), _page_arg(1), 24)

    page_params = list(explorer_params) + [pagination["per_page"], (pagination["page"] - 1) * pagination["per_page"]]
    recent_media = _dicts(db.execute(
        "SELECT id, ref, ward, category, subcategory, status, created_at, location_text, photo_media_id "
        "FROM incidents WHERE COALESCE(photo_media_id, '') <> '' AND COALESCE(bot_key, 'disaster_whatsapp') = %s" + where_suffix +
        " ORDER BY created_at DESC LIMIT %s OFFSET %s",
        page_params,
    ))

    return render_template(
        "dashboard/media.html",
        user=user,
        bots=bots,
        selected_bot=bot_key,
        output_dir=output_dir,
        token_set=bool(token or _sharepoint_enabled()),
        result=last_result,
        recent_media=recent_media,
        wards=wards,
        categories=categories,
        pagination=pagination,
        page_args=_request_args_without("page"),
        live_view="media",
        live_state=_media_live_state(bot_key),
    )

                                                  

@bp.route("/sql", methods=["GET", "POST"])
@login_required(role="admin")
def sql_explorer(user):
    if not _sql_explorer_enabled():
        abort(404)

    bots = _get_bots()
    bot_key = session.get("bot_key")

    tables = [
        r["name"]
        for r in db.fetchall(
            """
            SELECT table_name AS name
            FROM information_schema.tables
            WHERE table_schema = current_schema()
              AND table_type = 'BASE TABLE'
            ORDER BY table_name
            """
        )
    ]
    views = [
        r["name"]
        for r in db.fetchall(
            """
            SELECT table_name AS name
            FROM information_schema.views
            WHERE table_schema = current_schema()
            ORDER BY table_name
            """
        )
    ]

    selected_table = request.args.get("table") or (tables[0] if tables else None)
    if selected_table and selected_table not in tables:
        selected_table = tables[0] if tables else None

    query = request.form.get(
        "query",
        "SELECT id, ref, status, created_at, ward, category FROM incidents ORDER BY created_at DESC LIMIT 100;",
    )

    result_rows: list[dict] | None = None
    error: str | None = None

    preview_rows: list[dict] | None = None
    if selected_table:
        try:
            cur = db.execute(f"SELECT * FROM {selected_table} LIMIT 50;")
            preview_rows = _sanitize_sql_rows(_dicts(cur.fetchall()))
        except Exception:
            preview_rows = None

    if request.method == "POST":
        is_safe, checked_query = _is_safe_readonly_sql(query)
        if not is_safe:
            error = checked_query
        else:
            try:
                with db.get_pool().connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute("SET LOCAL statement_timeout = %s", (5000,))
                        cur.execute(checked_query)
                        cols = [c.name for c in cur.description] if cur.description else []
                        result_rows = _sanitize_sql_rows([dict(zip(cols, row)) for row in cur.fetchall()]) if cols else []
                query = checked_query
            except Exception as e:
                current_app.logger.exception("SQL explorer query failed")
                error = "There was an error running that query. Please check your SQL and try again." if current_app.config.get("ENV") == "production" else str(e)

    return render_template("dashboard/sql.html", user=user, bots=bots, selected_bot=bot_key, tables=tables, views=views, selected_table=selected_table, preview_rows=preview_rows, query=query, result_rows=result_rows, error=error)

                                              

@bp.route("/settings", methods=["GET", "POST"])
@login_required(role="admin,manager")
def settings_page(user):
    bot_key, bots = _get_selected_bot()

    pool = db.get_pool()
    current = {}
    legacy = {}
    with pool.connection() as conn:
        current, legacy = _load_bot_settings(conn, bot_key)
    operational = _load_operational_settings(bot_key)

    if request.method == "POST":
        followup_hours = (
            request.form.get("followup_hours")
            or current.get("followup_hours", "48")
        )
        bot_status = (
            request.form.get("bot_status")
            or current.get("bot_status", "online")
        )

        try:
            int(followup_hours)
        except Exception:
            followup_hours = current.get("followup_hours", "48")

        if bot_status not in ("online", "maintenance", "disabled"):
            bot_status = "online"

        new_values = {
            "followup_hours": followup_hours,
            "bot_status": bot_status,
        }
        with pool.connection() as conn:
            _save_bot_settings(conn, bot_key, new_values)
        current.update(new_values)

        operational_updates = {
            "feedback_household_cap": request.form.get("feedback_household_cap") or operational.get("feedback_household_cap", "500"),
            "max_people_helped_per_incident": request.form.get("max_people_helped_per_incident") or operational.get("max_people_helped_per_incident", "500"),
            "default_incident_status": request.form.get("default_incident_status") or operational.get("default_incident_status", "open"),
        }
        _save_operational_settings(bot_key, operational_updates)
        operational.update({
            "feedback_household_cap": str(_bounded_non_negative_int(operational_updates.get("feedback_household_cap"), upper=5000) or 500),
            "max_people_helped_per_incident": str(_bounded_non_negative_int(operational_updates.get("max_people_helped_per_incident"), upper=5000) or 500),
            "default_incident_status": str(operational_updates.get("default_incident_status") or "open").strip().lower(),
        })
        flash("Settings updated successfully.", "success")

    return render_template(
        "dashboard/settings.html",
        user=user,
        bots=bots,
        selected_bot=bot_key,
        settings=current,
        operational_settings=operational,
        legacy_settings=legacy,
    )

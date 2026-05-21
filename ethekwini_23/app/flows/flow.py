import os

import re

import json

import random

from datetime import datetime, timedelta, timezone

from zoneinfo import ZoneInfo

from typing import Dict, Any, Optional

from ..utils import db

from ..config import settings

from ..locale import LANG

from .state import Step

from ..services.wa import send_text, send_list, send_buttons

from app.services.councillors import CouncillorDirectory, extract_fields_multi

from app.services.gis import GISClient

import threading

from ..services.sharepoint_uploader_simple import upload_whatsapp_media_to_sharepoint_best_effort
from ..services.runtime_settings import get_followup_delay_hours, get_max_people_helped_per_incident, get_default_incident_status
from ..utils.log import logger

_cdir = CouncillorDirectory()

_gis = GISClient()

SA_TZ = ZoneInfo("Africa/Johannesburg")
_NUMERIC_INCIDENT_REF_RE = re.compile(r"^\d{11}$")

def _looks_like_final_incident_ref(value: Any) -> bool:
    raw = "" if value is None else str(value).strip()
    return bool(_NUMERIC_INCIDENT_REF_RE.fullmatch(raw))

def _incident_ref_prefix() -> str:

    return datetime.now(SA_TZ).strftime("%Y%m%d")

def _next_incident_ref() -> str:

    d = datetime.now(SA_TZ).date()

    row = db.execute(

        """
        INSERT INTO incident_ref_counters(ref_date, last_seq)
        VALUES(%s, 1)
        ON CONFLICT(ref_date)
        DO UPDATE SET last_seq = incident_ref_counters.last_seq + 1
        RETURNING last_seq
        """,

        (d,),

    ).fetchone()

    seq = int((row or {}).get("last_seq") or 1)

    return f"{d.strftime('%Y%m%d')}{str(seq).zfill(3)}"

def _next_incident_ref_from_existing() -> str:

    prefix = _incident_ref_prefix()
    row = db.execute(
        """
        SELECT MAX(CAST(RIGHT(ref, 3) AS INTEGER)) AS max_seq
        FROM incidents
        WHERE ref LIKE %s
          AND LENGTH(ref) = 11
          AND ref ~ '^[0-9]{11}$'
        """,
        (f"{prefix}%",),
    ).fetchone()
    seq = int((row or {}).get("max_seq") or 0) + 1
    if seq > 999:
        raise RuntimeError(f"Daily incident reference capacity exhausted for {prefix}")
    return f"{prefix}{str(seq).zfill(3)}"

def _candidate_incident_ref_exists(value: str) -> bool:

    row = db.execute("SELECT 1 AS present FROM incidents WHERE ref=%s LIMIT 1", (value,)).fetchone()
    return bool((row or {}).get("present"))

def _placeholder_incident_ref(max_attempts: int = 10) -> str:

    prefix = _incident_ref_prefix()
    for _ in range(max_attempts):
        candidate = f"{prefix}{random.randint(1, 999):03d}"
        try:
            if not _candidate_incident_ref_exists(candidate):
                return candidate
        except Exception:
            return candidate
    raise RuntimeError("Unable to allocate a placeholder incident reference")

def _allocate_incident_ref_resilient(allow_placeholder: bool = True) -> tuple[str, str]:

    try:
        return _next_incident_ref(), "counter"
    except Exception:
        logger.exception("Primary incident reference allocation failed")

    try:
        return _next_incident_ref_from_existing(), "fallback_db"
    except Exception:
        logger.exception("Fallback incident reference allocation from incidents table failed")

    if allow_placeholder:
        return _placeholder_incident_ref(), "placeholder"

    raise RuntimeError("Unable to allocate numeric incident reference")

def ensure_incident_ref(s: dict) -> str:

    inc = s.setdefault("payload", {}).setdefault("incident", {})

    ref = inc.get("ref")

    if _looks_like_final_incident_ref(ref):

        return ref

    ref_temp = inc.get("ref_temp")

    if _looks_like_final_incident_ref(ref_temp):

        return ref_temp

    ref_value, source = _allocate_incident_ref_resilient(allow_placeholder=True)
    inc["ref"] = ref_value
    inc["ref_source"] = source
    inc.pop("ref_temp", None)
    return ref_value

def _is_greeting(text: str) -> bool:

    t = (text or "").strip().lower()

    simple = {

        "hi", "hello", "hey", "menu", "/start", "good morning", "good afternoon", "good evening",

        "gm", "ga", "ge", "sawubona", "sanibonani", "howzit", "yo"

    }

    if t in simple:

        return True

    return bool(

        re.search(r"^(hi|hello|hey|howzit|yo|morning|afternoon|evening|sawubona|sanibonani)\b", t)

        or re.search(r"^good\s+(morning|afternoon|evening)\b", t)

    )

def T(lang: str) -> Dict[str, Any]:

    return LANG.get(lang, LANG["en"])

_PHONE_DIGIT_RE = re.compile(r"\D+")
_VALID_LOCAL_MOBILE_PREFIXES = ("06", "07", "08")

def _normalize_mobile_number(value: Any) -> Optional[str]:

    raw = "" if value is None else str(value).strip()

    if not raw:

        return None

    digits = _PHONE_DIGIT_RE.sub("", raw)

    if len(digits) == 10 and digits.startswith(_VALID_LOCAL_MOBILE_PREFIXES):

        return digits

    if len(digits) == 11 and digits.startswith("27") and digits[2] in {"6", "7", "8"}:

        return digits

    return None

def _is_no_response(value: Any) -> bool:

    raw = "" if value is None else str(value)

    normalized = re.sub(r"[^A-Za-z]", "", raw).lower()

    return normalized in {"no", "n", "cha"}

def _is_thanks_response(value: Any) -> bool:

    normalized = re.sub(r"[^A-Za-z]", "", "" if value is None else str(value)).lower()

    return normalized in {"thanks", "thankyou", "thx", "ta", "ngiyabonga", "siyabonga"}

_IMPACT_FIELDS = [
    "impact_total_damage",
    "impact_partial_damage",
    "impact_injuries",
    "impact_fatalities",
]

def _set_impact_outcomes(s: Dict[str, Any], indexes: list[int]) -> None:

    inc = s.setdefault("payload", {}).setdefault("incident", {})

    for field in _IMPACT_FIELDS:

        inc[field] = False

    for idx in sorted(set(indexes)):

        if 0 <= idx < len(_IMPACT_FIELDS):

            inc[_IMPACT_FIELDS[idx]] = True

def _parse_impact_choice_text(body: Any, language: str) -> list[int]:

    raw = "" if body is None else str(body).strip()

    if not raw:

        return []

    selected = set()

    for token in re.findall(r"\b[1-4]\b", raw):

        selected.add(int(token) - 1)

    normalized = re.sub(r"[^a-z0-9]+", " ", raw.lower()).strip()

    if normalized in {"all", "everything", "konke"}:

        return list(range(len(_IMPACT_FIELDS)))

    option_labels = [str(x or "") for x in T(language).get("impact_options", [])]

    for idx, label in enumerate(option_labels):

        label_norm = re.sub(r"[^a-z0-9]+", " ", label.lower()).strip()

        if label_norm and label_norm in normalized:

            selected.add(idx)

    keyword_map = {
        0: ["total damage", "complete damage", "totally damaged", "ukulimala okuphelele"],
        1: ["partial damage", "minor damage", "ukulimala okuncane"],
        2: ["injury", "injuries", "injured", "abalimele"],
        3: ["fatality", "fatalities", "death", "deaths", "abashonile"],
    }

    for idx, words in keyword_map.items():

        if any(word in normalized for word in words):

            selected.add(idx)

    return sorted(idx for idx in selected if 0 <= idx < len(_IMPACT_FIELDS))

def _utc_iso() -> str:

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def _current_bot_key() -> str:

    return getattr(settings, "BOT_KEY", "disaster_whatsapp") or "disaster_whatsapp"

def _parse_ts(value) -> Optional[datetime]:

    if value in (None, ""):

        return None

    if isinstance(value, datetime):

        dt = value

    else:

        try:

            dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))

        except Exception:

            return None

    if getattr(dt, "tzinfo", None) is None:

        dt = dt.replace(tzinfo=timezone.utc)

    return dt.astimezone(timezone.utc)

def _session_kind_for_state(s: Dict[str, Any]) -> str:

    payload = (s.get("payload") or {}) if isinstance(s, dict) else {}

    meta = (payload.get("meta") or {}) if isinstance(payload, dict) else {}

    kind = str(meta.get("session_kind") or "").strip().lower()

    if kind in {"incident", "followup"}:

        return kind

    step = str(s.get("step") or "").upper()

    if step.startswith("FOLLOWUP") or (payload.get("followup") or {}).get("ref"):

        return "followup"

    return "incident"

def _session_refs(s: Dict[str, Any]) -> tuple[Optional[str], Optional[str]]:

    payload = (s.get("payload") or {}) if isinstance(s, dict) else {}

    incident = (payload.get("incident") or {}) if isinstance(payload, dict) else {}

    followup = (payload.get("followup") or {}) if isinstance(payload, dict) else {}

    incident_ref = incident.get("ref") or incident.get("ref_temp") or followup.get("ref")

    followup_ref = followup.get("ref")

    return incident_ref, followup_ref

def _touch_last_activity(s: Dict[str, Any]) -> None:

    meta = s.setdefault("payload", {}).setdefault("meta", {})

    meta["last_activity"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    meta.setdefault("session_kind", _session_kind_for_state(s))

def _get_session(frm: str) -> Dict[str, Any]:

    bot_key = _current_bot_key()

    row = db.fetchone(

        "SELECT step, language, payload, updated_at FROM sessions WHERE from_number=%s AND COALESCE(bot_key,%s)=%s ORDER BY updated_at DESC NULLS LAST LIMIT 1",

        (frm, bot_key, bot_key),

    ).fetchone()

    if not row:

        return {"step": Step.START.name, "language": "en", "payload": {}, "updated_at": None}

    payload = row.get("payload") or {}

    if isinstance(payload, str):

        payload = json.loads(payload or "{}")

    return {

        "step": row["step"],

        "language": row["language"] or "en",

        "payload": payload,

        "updated_at": row.get("updated_at"),

    }

def _sync_conversation_session(frm: str, s: Dict[str, Any]) -> None:

    if str(s.get("step") or "") == Step.END.name:

        return

    bot_key = _current_bot_key()

    now = datetime.now(timezone.utc)

    incident_ref, followup_ref = _session_refs(s)

    kind = _session_kind_for_state(s)

    language = s.get("language") or "en"

    step = str(s.get("step") or Step.START.name)

    activity = _parse_ts(((s.get("payload") or {}).get("meta") or {}).get("last_activity")) or now

    active = db.fetchone(

        "SELECT id FROM conversation_sessions WHERE from_number=%s AND bot_key=%s AND ended_at IS NULL ORDER BY started_at DESC LIMIT 1",

        (frm, bot_key),

    ).fetchone()

    if active:

        db.execute(

            "UPDATE conversation_sessions SET session_kind=%s, language=%s, last_activity_at=%s, final_step=%s, incident_ref=%s, followup_ref=%s WHERE id=%s",

            (kind, language, activity, step, incident_ref, followup_ref, active["id"]),

        )

        return

    db.execute(

        "INSERT INTO conversation_sessions(bot_key, from_number, session_kind, language, started_at, last_activity_at, final_step, incident_ref, followup_ref) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)",

        (bot_key, frm, kind, language, now, activity, step, incident_ref, followup_ref),

    )

def _close_conversation_session(frm: str, s: Dict[str, Any], end_reason: str) -> None:

    bot_key = _current_bot_key()

    now = datetime.now(timezone.utc)

    incident_ref, followup_ref = _session_refs(s or {})

    step = str((s or {}).get("step") or Step.END.name)

    language = (s or {}).get("language") or "en"

    kind = _session_kind_for_state(s or {"step": step, "language": language, "payload": {}})

    db.execute(

        "UPDATE conversation_sessions SET session_kind=%s, language=%s, last_activity_at=COALESCE(last_activity_at,%s), ended_at=%s, end_reason=%s, final_step=%s, incident_ref=COALESCE(incident_ref,%s), followup_ref=COALESCE(followup_ref,%s) WHERE from_number=%s AND bot_key=%s AND ended_at IS NULL",

        (kind, language, now, now, end_reason, step, incident_ref, followup_ref, frm, bot_key),

    )

def _save_session(frm: str, s: Dict[str, Any]) -> None:

    _touch_last_activity(s)

    bot_key = _current_bot_key()

    updated_at = datetime.now(timezone.utc)

    db.execute(

        "INSERT INTO sessions(from_number,step,language,payload,updated_at,bot_key) "

        "VALUES(%s,%s,%s,%s,%s,%s) "

        "ON CONFLICT(from_number,bot_key) DO UPDATE SET "

        "step=excluded.step, language=excluded.language, payload=excluded.payload, updated_at=excluded.updated_at, bot_key=excluded.bot_key",

        (frm, s["step"], s["language"], s.get("payload", {}), updated_at, bot_key),

    )

    if str(s.get("step") or "") != Step.END.name:

        _sync_conversation_session(frm, s)

def _end_session(frm: str, end_reason: str = "completed") -> None:

    current = _get_session(frm)

    language = current.get("language") or "en"

    bot_key = _current_bot_key()

    _close_conversation_session(frm, current, end_reason)

    db.execute(

        "INSERT INTO sessions(from_number,step,language,payload,updated_at,bot_key) VALUES(%s,%s,%s,%s,%s,%s) "

        "ON CONFLICT(from_number,bot_key) DO UPDATE SET step=excluded.step, language=excluded.language, payload=excluded.payload, updated_at=excluded.updated_at, bot_key=excluded.bot_key",

        (frm, Step.END.name, language, {}, datetime.now(timezone.utc), bot_key),

    )

def _mark_session_activity(frm: str, s: Dict[str, Any]) -> None:

    _touch_last_activity(s)

    _save_session(frm, s)

def _norm_ward(val) -> Optional[str]:

    if val is None:

        return None

    s = str(val).strip()

    s = s.replace("Ward", "").replace("ward", "").strip()

    digits = "".join(ch for ch in s if ch.isdigit())

    if not digits:

        return None

    try:

        n = int(digits)

        if 1 <= n <= 150:

            return str(n)

    except Exception:

        pass

    return None

def _resolve_councillor_info_for_ward(ward: Any) -> Dict[str, Any]:

    rows = _cdir.find_all_by_ward(str(ward)) if ward not in (None, "") else []

    if not rows:

        return {}

    return extract_fields_multi(rows)

def _merge_councillor_info(inc: Dict[str, Any], info: Dict[str, Any]) -> bool:

    if not inc or not info:

        return False

    changed = False

    ward = _norm_ward(info.get("ward"))

    if ward and ward != inc.get("ward"):

        inc["ward"] = ward

        changed = True

    councillors = [row for row in (info.get("councillors") or []) if row.get("councillor_name") or row.get("councillor_phone")]

    if councillors and councillors != (inc.get("councillors") or []):

        inc["councillors"] = councillors

        changed = True

    primary = councillors[0] if councillors else {}

    name = info.get("councillor_name") or primary.get("councillor_name")

    phone = info.get("councillor_phone") or primary.get("councillor_phone")

    if name and name != inc.get("councillor_name"):

        inc["councillor_name"] = name

        changed = True

    if phone and phone != inc.get("councillor_phone"):

        inc["councillor_phone"] = phone

        changed = True

    return changed

def _recent_photo_batch_active(s: Dict[str, Any], seconds: int = 12) -> bool:

    meta = s.setdefault("payload", {}).setdefault("meta", {})

    for key in ("photo_batch_started_at", "photo_received_at"):

        ts = _parse_ts(meta.get(key))

        if ts and (datetime.now(timezone.utc) - ts).total_seconds() <= seconds:

            return True

    return False

def _mark_photo_batch_started(s: Dict[str, Any]) -> None:

    meta = s.setdefault("payload", {}).setdefault("meta", {})

    stamp = _utc_iso()

    meta["photo_batch_started_at"] = stamp

    meta["photo_received_at"] = stamp

def _format_councillor_ack_lines(t, inc: Dict[str, Any]) -> str:

    councillors = [row for row in (inc.get("councillors") or []) if row.get("councillor_name") or row.get("councillor_phone")]

    if not councillors:

        if inc.get("councillor_name") or inc.get("councillor_phone"):

            return f"\n{t['ack_councillor']} {inc.get('councillor_name') or '-'} - {inc.get('councillor_phone') or '-'}"

        return ""

    label = t.get("ack_councillors") if len(councillors) > 1 else t.get("ack_councillor")

    rows = [f"\n{label}"]

    for row in councillors:

        rows.append(f"• {row.get('councillor_name') or '-'} - {row.get('councillor_phone') or '-'}")

    return "\n".join(rows)

def _fill_councillor_if_ward_known(s: Dict[str, Any]) -> None:

    try:

        inc = s.get("payload", {}).get("incident", {}) or {}

        ward = inc.get("ward")

        if not ward:

            return

        info = _resolve_councillor_info_for_ward(ward)

        if not info:

            return

        _merge_councillor_info(inc, info)

        s["payload"]["incident"] = inc

    except Exception:

        pass

def _try_councillor_enrich(s: Dict[str, Any], geocode_attrs: Optional[Dict[str, Any]] = None) -> None:

    try:

        inc = s.setdefault("payload", {}).setdefault("incident", {})

        

        if inc.get("ward") is not None:

            inc["ward"] = _norm_ward(inc.get("ward"))

        

        if inc.get("ward") and (not inc.get("councillors") or not inc.get("councillor_name") or not inc.get("councillor_phone")):

            info = _resolve_councillor_info_for_ward(inc["ward"])

            if info:

                _merge_councillor_info(inc, info)

                return

        

        txt_combo = f"{inc.get('location_text') or ''} {inc.get('description') or ''}"

        m = re.search(r"\bward\s*(\d{1,3})\b", txt_combo, flags=re.I)

        if m and not inc.get("ward"):

            wnorm = _norm_ward(m.group(1))

            if wnorm:

                inc["ward"] = wnorm

                info = _resolve_councillor_info_for_ward(wnorm)

                if info:

                    _merge_councillor_info(inc, info)

                    return

        

        if geocode_attrs and (not inc.get("councillor_name") or not inc.get("councillor_phone")):

            rec = _cdir.match_from_geocode_attrs(geocode_attrs)

            if rec:

                info = _resolve_councillor_info_for_ward(rec.get("ward")) or extract_fields_multi([rec])

                _merge_councillor_info(inc, info)

                return

        

        if (not inc.get("councillor_name")) and (not inc.get("councillor_phone")):

            text_blob = txt_combo.strip() or None

            if text_blob:

                rec = _cdir.match_from_free_text(text_blob)

                if rec:

                    info = _resolve_councillor_info_for_ward(rec.get("ward")) or extract_fields_multi([rec])

                    _merge_councillor_info(inc, info)

    except Exception:

        pass

def _dbg_inc(prefix: str, s: Dict[str, Any]) -> None:

    if os.getenv("LOG_LEVEL", "").upper() == "DEBUG":

        inc = s.get("payload", {}).get("incident", {}) or {}

        print(

            f"[FLOW] {prefix} => ward: {inc.get('ward')} councillor: {inc.get('councillor_name')} {inc.get('councillor_phone')}"

        )

def _send_language_menu(frm: str, language: str) -> None:

    t = T(language)

    sections = [{

        "title": t["ui_header_language"],

        "rows": [

            {"id": "lang_en", "title": "English"},

            {"id": "lang_zu", "title": "isiZulu"},

        ],

    }]

    send_list(frm, "", t["greet"], "", sections, button_label=t["ui_button_choose"])

def _session_timeout_minutes() -> int:

    try:

        return max(1, int(os.getenv("SESSION_TIMEOUT_MINUTES", "30")))

    except Exception:

        return 30

def _session_last_activity(s: Dict[str, Any]) -> Optional[datetime]:

    payload = (s.get("payload") or {}) if isinstance(s, dict) else {}

    meta = (payload.get("meta") or {}) if isinstance(payload, dict) else {}

    return _parse_ts(meta.get("last_activity")) or _parse_ts(s.get("updated_at"))

def _session_has_expired(s: Dict[str, Any]) -> bool:

    if not s or str(s.get("step") or "") in {Step.START.name, Step.END.name}:

        return False

    last_activity = _session_last_activity(s)

    if not last_activity:

        return False

    age = datetime.now(timezone.utc) - last_activity

    return age > timedelta(minutes=_session_timeout_minutes())

def _expire_stale_session_if_needed(frm: str, restart: bool = False) -> bool:

    s = _get_session(frm)

    if not _session_has_expired(s):

        return False

    language = s.get("language") or "en"

    t = T(language)

    _end_session(frm, end_reason="timeout")

    if restart:

        fresh = {"step": Step.CHOOSE_LANGUAGE.name, "language": language, "payload": {"meta": {"session_kind": "incident"}}}

        _save_session(frm, fresh)

        send_text(frm, t["session_expired"])

        _send_language_menu(frm, language)

    return True

def cleanup_stale_sessions(limit: int = 200) -> int:

    bot_key = _current_bot_key()

    timeout_expr = f"{_session_timeout_minutes()} minutes"

    rows = db.fetchall(

        "SELECT from_number FROM sessions WHERE step <> %s AND COALESCE(bot_key,%s)=%s AND COALESCE(CASE WHEN NULLIF(payload->'meta'->>'last_activity','') IS NOT NULL THEN (payload->'meta'->>'last_activity')::timestamptz ELSE NULL END, updated_at) < (NOW() - (%s)::interval) ORDER BY updated_at ASC NULLS FIRST LIMIT %s",

        (Step.END.name, bot_key, bot_key, timeout_expr, limit),

    )

    cleaned = 0

    for row in rows:

        frm = (row or {}).get("from_number")

        if not frm:

            continue

        try:

            _end_session(frm, end_reason="timeout_cleanup")

            cleaned += 1

        except Exception:

            logger.exception("Failed to close stale session for %s", frm)

    return cleaned

def handle_session_timeout(frm: str) -> bool:

    return _expire_stale_session_if_needed(frm, restart=True)

def start(frm: str):

    _end_session(frm, end_reason="restart")

    s = _get_session(frm)

    s["step"] = Step.CHOOSE_LANGUAGE.name

    s["payload"] = {"meta": {"session_kind": "incident"}}

    _save_session(frm, s)

    return _send_language_menu(frm, s["language"])

def on_interactive(frm: str, id_: str, title: str):

    s = _get_session(frm)

    _mark_session_activity(frm, s)

    t = T(s["language"])

    step = Step[s["step"]]

    

    if id_.startswith("fup_help_") and step == Step.FOLLOWUP_Q1:

        return _on_followup_q1(frm, id_)

    if id_ in {"fup_near_yes", "fup_near_no"} and step == Step.FOLLOWUP_Q3:

        return _on_followup_q3(frm, id_)

    if id_.startswith("fup_rate_") and step == Step.FOLLOWUP_Q4:

        return _on_followup_q4(frm, id_)

    

    if id_.startswith("ward_pick_"):

        ward_num = id_.split("_")[-1]

        inc = s.setdefault("payload", {}).setdefault("incident", {})

        inc["ward"] = _norm_ward(ward_num)

        s["payload"]["awaiting_ward"] = False

        _fill_councillor_if_ward_known(s)

        s["step"] = Step.CHOOSE_CATEGORY.name

        _save_session(frm, s)

        return ask_category(frm)

    

    if id_ in ("lang_en", "lang_zu"):

        s["language"] = "zu" if id_ == "lang_zu" else "en"

        s["step"] = Step.MAIN_MENU.name

        s["payload"] = {}

        

        s.pop("followup_mode", None)

        s.pop("followup_step", None)

        s.pop("followup", None)

        _save_session(frm, s)

        t = T(s["language"])

        sections = [{

            "title": t["ui_section_services"],

            "rows": [

                {"id": "mm_report", "title": t["mm_report_title"], "description": t["mm_report"]},

                {"id": "mm_status", "title": t["mm_status_title"], "description": t["mm_status"]},

            ],

        }]

        send_list(frm, "", t["main_menu_prompt"], "", sections, button_label=t["ui_button_choose"])

        return

    if step == Step.END:

        if id_.startswith("fup_"):

            ref = _latest_restartable_followup_ref(frm)

            if ref:

                q1_reply_id = id_ if id_ in {"fup_help_yes", "fup_help_no", "fup_help_part"} else None

                return _restart_expired_followup(frm, q1_reply_id=q1_reply_id)

            return send_text(frm, t.get("no_active_followup", "There is no active follow-up to continue right now. Reply Hi to return to the main menu."))

        return

    

    if step == Step.FOLLOWUP_Q1:

        return _on_followup_q1(frm, id_)

    if step == Step.FOLLOWUP_Q3:

        return _on_followup_q3(frm, id_)

    if step == Step.FOLLOWUP_Q4:

        return _on_followup_q4(frm, id_)

    if step == Step.MAIN_MENU:

        if id_ == "mm_report":

            s["step"] = Step.ASK_LOCATION.name

            s["payload"] = {"incident": {}}

            ensure_incident_ref(s)

            _save_session(frm, s)

            send_text(frm, t["ask_location"])

            return

        if id_ == "mm_status":

            s["step"] = Step.AFTER_STATUS.name

            _save_session(frm, s)

            send_text(frm, t["status_ask_ref"])

            return

    if step == Step.CHOOSE_CATEGORY:

        s["payload"].setdefault("incident", {})["category"] = id_.replace("cat_", "")

        s["step"] = Step.CHOOSE_SUBCATEGORY.name

        _save_session(frm, s)

        return ask_subcategory(frm)

    

    if step == Step.CHOOSE_SUBCATEGORY:

        

        PAGE_ITEMS = 9

        if id_ == "sub_more":

            inc = s.setdefault("payload", {}).setdefault("incident", {})

            offset = int(inc.get("_sub_offset", 0))

            inc["_sub_offset"] = offset + PAGE_ITEMS

            _save_session(frm, s)

            return ask_subcategory(frm)

        

        

        try:

            local_idx = int(id_.split("_")[1])

        except Exception:

            local_idx = 0

        inc = s.setdefault("payload", {}).setdefault("incident", {})

        options = inc.get("_sub_options", [])

        offset = int(inc.get("_sub_offset", 0))

        

        global_idx = offset + local_idx

        full_value = options[global_idx] if 0 <= global_idx < len(options) else title

        inc["subcategory"] = full_value

        

        inc.pop("_sub_options", None)

        inc.pop("_sub_offset", None)

        inc.pop("_sub_key", None)

        s["step"] = Step.ASK_STATUS.name

        _save_session(frm, s)

        return ask_status(frm)

    if step == Step.ASK_STATUS:

        if id_ == "status_current":

            s["payload"].setdefault("incident", {})["is_current"] = 1

            s["step"] = Step.END.name

            _save_session(frm, s)

            send_text(frm, t["call_emergency"])

            return

        else:

            s["payload"]["incident"]["is_current"] = 0

            s["step"] = Step.AWAIT_DESCRIPTION.name

            _save_session(frm, s)

            send_text(frm, t["ask_description"])

            return

    if step == Step.ASK_PHOTO:

        if id_ == "photo_yes":

            s["step"] = Step.UPLOAD_PHOTO.name

            _save_session(frm, s)

            return send_text(frm, t["ask_photo_upload"])

        else:

            s["step"] = Step.ASK_DWELLING.name

            _save_session(frm, s)

            return ask_dwelling(frm)

    if step == Step.ASK_DWELLING and id_.startswith("dw_"):

        idx = int(id_.split("_")[1])

        name = T(s["language"])["dwelling_options"][idx]

        s["payload"]["incident"]["dwelling_type"] = name

        s["step"] = Step.ASK_FULLNAME.name

        _save_session(frm, s)

        return send_text(frm, t["ask_fullname"])

    if step == Step.CONFIRM_PHONE:

        if id_ == "phone_yes":

            s["payload"]["incident"]["contact_number"] = _normalize_mobile_number(frm) or frm

            s["step"] = Step.ASK_ALT_PHONE.name

            _save_session(frm, s)

            return send_text(frm, t["ask_alt_phone"])

        else:

            s["step"] = Step.ASK_NEW_PHONE.name

            _save_session(frm, s)

            return send_text(frm, t["ask_new_phone"])

    if step == Step.IMPACT_WHAT:

        inc = s.setdefault("payload", {}).setdefault("incident", {})

        for field in _IMPACT_FIELDS:

            inc[field] = False

        if id_ == "impact_damage_total":

            inc["impact_total_damage"] = True

        elif id_ == "impact_damage_partial":

            inc["impact_partial_damage"] = True

        elif id_ in {"impact_damage_none", "impact_damage_unknown"}:

            pass

        elif id_.startswith("imp_"):

                                                                                    
            try:

                idx = int(id_.split("_")[1])

                _set_impact_outcomes(s, [idx])

                s["step"] = Step.IMPACT_SCOPE.name

                _save_session(frm, s)

                return ask_impact_scope(frm)

            except Exception:

                return ask_impact_what(frm)

        else:

            return ask_impact_what(frm)

        s["step"] = Step.IMPACT_INJURIES.name

        _save_session(frm, s)

        return ask_impact_injuries(frm)

    if step == Step.IMPACT_INJURIES:

        inc = s.setdefault("payload", {}).setdefault("incident", {})

        if id_ == "impact_injuries_yes":

            inc["impact_injuries"] = True

        elif id_ in {"impact_injuries_no", "impact_injuries_unknown"}:

            inc["impact_injuries"] = False

        else:

            return ask_impact_injuries(frm)

        s["step"] = Step.IMPACT_FATALITIES.name

        _save_session(frm, s)

        return ask_impact_fatalities(frm)

    if step == Step.IMPACT_FATALITIES:

        inc = s.setdefault("payload", {}).setdefault("incident", {})

        if id_ == "impact_fatalities_yes":

            inc["impact_fatalities"] = True

        elif id_ in {"impact_fatalities_no", "impact_fatalities_unknown"}:

            inc["impact_fatalities"] = False

        else:

            return ask_impact_fatalities(frm)

        s["step"] = Step.IMPACT_SCOPE.name

        _save_session(frm, s)

        return ask_impact_scope(frm)

    if step == Step.IMPACT_SCOPE and id_.startswith("scope_"):

        idx = int(id_.split("_")[1])

        s["payload"]["incident"]["impact_household_scope"] = T(s["language"])["impact_scope_opts"][idx]

        s["step"] = Step.IMPACT_CHILDREN.name

        _save_session(frm, s)

        return ask_impact_children(frm)

    if step == Step.IMPACT_CHILDREN:

        if id_ == "child_yes":

            s["payload"]["incident"]["impact_children_elderly_disabled"] = True

        elif id_ == "child_no":

            s["payload"]["incident"]["impact_children_elderly_disabled"] = False

        else:

            s["payload"]["incident"]["impact_children_elderly_disabled"] = None

        s["step"] = Step.IMPACT_PUBLIC.name

        _save_session(frm, s)

        return ask_impact_public(frm)

    if step == Step.IMPACT_PUBLIC:

        if id_ == "pub_yes":

            s["payload"]["incident"]["impact_public_infra"] = True

            s["step"] = Step.IMPACT_PUBLIC_DETAILS.name

            _save_session(frm, s)

            return send_text(frm, T(s["language"]).get("ask_public_infra_details", "Please specify the affected building/infrastructure."))

        elif id_ == "pub_no":

            s["payload"]["incident"]["impact_public_infra"] = False

            s["step"] = Step.IMPACT_ROADS.name

            _save_session(frm, s)

            return ask_impact_roads(frm)

        else:

            s["payload"]["incident"]["impact_public_infra"] = None

            s["step"] = Step.IMPACT_ROADS.name

            _save_session(frm, s)

            return ask_impact_roads(frm)

    if step == Step.IMPACT_ROADS and id_.startswith("roads_"):

        idx = int(id_.split("_")[1])

        choice = T(s["language"])["impact_roads_opts"][idx]

        s["payload"]["incident"]["impact_roads_access"] = choice

        if choice.strip().lower().startswith("y"):

            s["step"] = Step.IMPACT_ROADS_DETAILS.name

            _save_session(frm, s)

            return send_text(frm, T(s["language"]).get("ask_roads_details", "Please specify affected road(s)."))

        else:

            s["step"] = Step.IMPACT_CONTACTED.name

            _save_session(frm, s)

            return ask_contacted_services(frm)

    if step == Step.IMPACT_CONTACTED:

        if id_ == "svc_yes":

            s["payload"]["incident"]["contacted_other_services"] = True

            s["step"] = Step.WHICH_SERVICES.name

            _save_session(frm, s)

            return send_text(frm, t["impact_which_services"])

        else:

            s["payload"]["incident"]["contacted_other_services"] = False

            s["step"] = Step.COUNCILLOR_INFORMED.name

            _save_session(frm, s)

            return ask_councillor_informed(frm)

    if step == Step.COUNCILLOR_INFORMED:

        if id_ == "wc_yes":

            s["payload"]["incident"]["ward_councillor_informed"] = True

        elif id_ == "wc_no":

            s["payload"]["incident"]["ward_councillor_informed"] = False

        else:

            s["payload"]["incident"]["ward_councillor_informed"] = None

        _save_session(frm, s)

        return finalize(frm)

    if step == Step.AFTER_STATUS:

        if id_ == "after_menu" or id_ == "back_menu":

            s["step"] = Step.MAIN_MENU.name

            _save_session(frm, s)

            sections = [{

                "title": t["ui_section_services"],

                "rows": [

                    {"id": "mm_report", "title": t["mm_report_title"], "description": t["mm_report"]},

                    {"id": "mm_status", "title": t["mm_status_title"], "description": t["mm_status"]},

                ],

            }]

            return send_list(frm, "", t["main_menu_prompt"], "", sections, button_label=t["ui_button_choose"])

        if id_ == "after_report":

            s["step"] = Step.ASK_LOCATION.name

            s["payload"] = {"incident": {}}

            ensure_incident_ref(s)

            _save_session(frm, s)

            return send_text(frm, t["ask_location"])

        if id_ == "after_support":

            send_text(frm, t["support_contact_msg"])

            s["step"] = Step.END.name

            _save_session(frm, s)

            return

def on_text(frm: str, body: str):

    s = _get_session(frm)

    _mark_session_activity(frm, s)

    t = T(s["language"])

    step = Step[s["step"]]

    norm = body.strip().lower()

    if step == Step.IMPACT_PUBLIC_DETAILS:

        s.setdefault("payload", {}).setdefault("incident", {})["impact_public_details"] = (body or "").strip()

        s["step"] = Step.IMPACT_ROADS.name

        _save_session(frm, s)

        return ask_impact_roads(frm)

    if step == Step.IMPACT_ROADS_DETAILS:

        s.setdefault("payload", {}).setdefault("incident", {})["impact_roads_details"] = (body or "").strip()

        s["step"] = Step.IMPACT_CONTACTED.name

        _save_session(frm, s)

        return ask_contacted_services(frm)

    

    if s.get("payload", {}).get("awaiting_ward"):

        ward_val = _norm_ward(body)

        if ward_val:

            inc = s.setdefault("payload", {}).setdefault("incident", {})

            inc["ward"] = ward_val

            _fill_councillor_if_ward_known(s)

            s["payload"]["awaiting_ward"] = False

            s["step"] = Step.CHOOSE_CATEGORY.name

            _save_session(frm, s)

            return ask_category(frm)

        else:

            if norm in {"skip", "s", "yeqa"}:

                s["payload"]["awaiting_ward"] = False

                s["step"] = Step.CHOOSE_CATEGORY.name

                _save_session(frm, s)

                return ask_category(frm)

            send_text(frm, t["ask_ward_enter"])

            return

    if step == Step.END:

        if _is_greeting(norm):

            return start(frm)

        q1_text_map = {
            "yes": "fup_help_yes",
            "y": "fup_help_yes",
            "yebo": "fup_help_yes",
            "no": "fup_help_no",
            "n": "fup_help_no",
            "cha": "fup_help_no",
            "only partially": "fup_help_part",
            "partially": "fup_help_part",
            "partial": "fup_help_part",
            "xenye": "fup_help_part",
            "ingxenye": "fup_help_part",
        }
        ref = _latest_restartable_followup_ref(frm)
        if ref and norm in q1_text_map:

            return _restart_expired_followup(frm, q1_reply_id=q1_text_map.get(norm))

        if _is_thanks_response(body):

            return send_text(frm, t.get("post_submit_thanks_ack", "You're welcome. Please keep your reference number safe. Reply Hi to return to the main menu."))

        return send_text(frm, t.get("post_submit_ack", "Your report has already been submitted. Please keep your reference number safe. Reply Hi to return to the main menu."))

    if step == Step.FOLLOWUP_Q1:

        if norm in {"yes", "y", "yebo"}:

            return _on_followup_q1(frm, "fup_help_yes")

        if norm in {"no", "n", "cha"}:

            return _on_followup_q1(frm, "fup_help_no")

        if norm in {"only partially", "partially", "partial", "xenye", "ingxenye"}:

            return _on_followup_q1(frm, "fup_help_part")

        return _send_followup_q1_prompt(frm, s.get("language") or "en")

    if step == Step.FOLLOWUP_Q2:

        return _on_followup_q2(frm, body)

    if step == Step.FOLLOWUP_Q3:

        if norm in {"yes", "y", "yebo"}:

            return _on_followup_q3(frm, "fup_near_yes")

        if norm in {"no", "n", "cha"}:

            return _on_followup_q3(frm, "fup_near_no")

        return send_buttons(frm, T(s["language"]).get("followup_nearby_supported", "Did other nearby households receive support?"), [

            {"id": "fup_near_yes", "title": T(s["language"])["yes"][:20]},

            {"id": "fup_near_no", "title": T(s["language"])["no"][:20]},

        ])

    if step == Step.FOLLOWUP_Q4:

        rating_lookup = {

            "excellent": "fup_rate_5",

            "good": "fup_rate_4",

            "okay": "fup_rate_3",

            "ok": "fup_rate_3",

            "poor": "fup_rate_2",

            "not helpful": "fup_rate_1",

        }

        selected = rating_lookup.get(norm)

        if selected:

            return _on_followup_q4(frm, selected)

        return send_list(frm, "", T(s["language"]).get("followup_rate", "How would you rate the response?"), "", [{
            "title": T(s["language"]).get("followup_rate", "How would you rate the response?"),
            "rows": [
                {"id": "fup_rate_5", "title": T(s["language"]).get("rate_5", "Excellent")},
                {"id": "fup_rate_4", "title": T(s["language"]).get("rate_4", "Good")},
                {"id": "fup_rate_3", "title": T(s["language"]).get("rate_3", "Okay")},
                {"id": "fup_rate_2", "title": T(s["language"]).get("rate_2", "Poor")},
                {"id": "fup_rate_1", "title": T(s["language"]).get("rate_1", "Not helpful")},
            ],
        }], button_label=T(s["language"]).get("ui_button_choose", "Choose"))

    if step == Step.IMPACT_WHAT:

        selected = _parse_impact_choice_text(body, s.get("language") or "en")

        if selected == [0]:

                                                                     
            return on_interactive(frm, "impact_damage_total", t.get("impact_damage_total", "Total damage"))

        if selected == [1]:

                                                                     
            return on_interactive(frm, "impact_damage_partial", t.get("impact_damage_partial", "Partial damage"))

        if norm in {"no", "n", "none", "not sure", "unsure", "cha", "anginaso isiqiniseko", "angiqiniseki"}:

            return on_interactive(frm, "impact_damage_none", t.get("impact_damage_none", "No / Not sure"))

        if selected:

                                                                                      
                                                                                   
            _set_impact_outcomes(s, selected)

            s["step"] = Step.IMPACT_SCOPE.name

            _save_session(frm, s)

            return ask_impact_scope(frm)

                                                                                               
        return ask_impact_what(frm)

    if step == Step.IMPACT_INJURIES:

        if norm in {"yes", "y", "yebo"}:

            return on_interactive(frm, "impact_injuries_yes", t.get("yes", "Yes"))

        if norm in {"no", "n", "cha"}:

            return on_interactive(frm, "impact_injuries_no", t.get("no", "No"))

        if norm in {"not sure", "unsure", "anginaso isiqiniseko"}:

            return on_interactive(frm, "impact_injuries_unknown", t.get("not_sure", "Not sure"))

        return ask_impact_injuries(frm)

    if step == Step.IMPACT_FATALITIES:

        if norm in {"yes", "y", "yebo"}:

            return on_interactive(frm, "impact_fatalities_yes", t.get("yes", "Yes"))

        if norm in {"no", "n", "cha"}:

            return on_interactive(frm, "impact_fatalities_no", t.get("no", "No"))

        if norm in {"not sure", "unsure", "anginaso isiqiniseko"}:

            return on_interactive(frm, "impact_fatalities_unknown", t.get("not_sure", "Not sure"))

        return ask_impact_fatalities(frm)

    if _is_greeting(norm) or step == Step.START:

        return start(frm)

    if step == Step.ASK_LOCATION:

        if norm in {"skip", "s", "yeqa"}:

            s["payload"]["awaiting_ward"] = True

            _save_session(frm, s)

            send_text(frm, t["ask_ward_enter"])

            return

        s["payload"].setdefault("incident", {})["location_text"] = body

        try:

            cand = _gis.geocode_single_line(body)

            if cand and cand.get("location"):

                lat = cand["location"]["y"]

                lng = cand["location"]["x"]

                s["payload"]["incident"]["location_lat"] = lat

                s["payload"]["incident"]["location_lng"] = lng

                ward_guess = _gis.ward_by_point(lat, lng)

                if ward_guess:

                    s["payload"]["incident"]["ward"] = _norm_ward(ward_guess)

                rev = _gis.reverse_geocode(lat, lng) or {}

                attrs = (rev.get("address") or {}) or (cand.get("attributes") or {})

                

                try:

                    inc = s["payload"]["incident"]

                    if attrs and not inc.get("location_text"):

                        parts = []

                        for k in ("ShortLabel", "LongLabel"):

                            v = attrs.get(k)

                            if v:

                                parts.append(v)

                        if not parts:

                            basic = ", ".join([x for x in [attrs.get("Address"), attrs.get("Neighborhood"), attrs.get("City")] if x])

                            if basic:

                                parts.append(basic)

                        if not parts and inc.get("location_lat") and inc.get("location_lng"):

                            parts.append(f"{float(inc['location_lat']):.5f}, {float(inc['location_lng']):.5f}")

                        if parts:

                            inc["location_text"] = parts[0]

                except Exception:

                    pass

                _try_councillor_enrich(s, geocode_attrs=attrs)

            else:

                return send_text(frm, t["ask_location_invalid"])

        except Exception:

            return send_text(frm, t["ask_location_invalid"])

        _dbg_inc("after ASK_LOCATION enrich", s)

        if not s["payload"]["incident"].get("ward"):

            s["payload"]["awaiting_ward"] = True

            _save_session(frm, s)

            send_text(frm, t["ask_ward_enter"])

            return

        s["step"] = Step.CHOOSE_CATEGORY.name

        _save_session(frm, s)

        return ask_category(frm)

    if step == Step.AWAIT_DESCRIPTION:

        s["payload"]["incident"]["description"] = body

        _try_councillor_enrich(s, geocode_attrs=None)

        _dbg_inc("after DESCRIPTION enrich", s)

        s["step"] = Step.ASK_PHOTO.name

        _save_session(frm, s)

        return ask_photo(frm)

    if step == Step.ASK_DWELLING:

        opts = [n.lower() for n in T(s["language"])["dwelling_options"]]

        txt = body.strip().lower()

        chosen = None

        for i, name in enumerate(opts):

            if txt == name or txt in name or name in txt:

                chosen = T(s["language"])["dwelling_options"][i]

                break

        if chosen:

            s["payload"]["incident"]["dwelling_type"] = chosen

            s["step"] = Step.ASK_FULLNAME.name

            _save_session(frm, s)

            return send_text(frm, t["ask_fullname"])

        else:

            return ask_dwelling(frm)

    if step == Step.ASK_FULLNAME:

        s["payload"]["incident"]["full_name"] = body

        s["step"] = Step.CONFIRM_PHONE.name

        _save_session(frm, s)

        return ask_confirm_phone(frm)

    if step == Step.ASK_NEW_PHONE:

        normalized_phone = _normalize_mobile_number(body)

        if not normalized_phone:

            return send_text(frm, t.get("ask_new_phone_invalid", "Please enter a valid South African mobile number, for example 0821234567 or 27821234567."))

        s["payload"]["incident"]["contact_number"] = normalized_phone

        s["step"] = Step.ASK_ALT_PHONE.name

        _save_session(frm, s)

        return send_text(frm, t["ask_alt_phone"])

    if step == Step.ASK_ALT_PHONE:

        if _is_no_response(body):

            s["payload"]["incident"]["alt_contact"] = ""

        else:

            normalized_alt = _normalize_mobile_number(body)

            if not normalized_alt:

                return send_text(frm, t.get("ask_alt_phone_invalid", "Please enter a valid South African mobile number, or reply 'No'."))

            s["payload"]["incident"]["alt_contact"] = normalized_alt

        s["step"] = Step.IMPACT_WHAT.name

        _save_session(frm, s)

        return ask_impact_what(frm)

    if step == Step.WHICH_SERVICES:

        s["payload"]["incident"]["which_services"] = body

        s["step"] = Step.COUNCILLOR_INFORMED.name

        _save_session(frm, s)

        return ask_councillor_informed(frm)

    if step == Step.COUNCILLOR_INFORMED:

        yn = body.strip().lower()

        s["payload"]["incident"]["ward_councillor_informed"] = (yn in {"yes", "y", "true", "yebo"})

        _save_session(frm, s)

        return finalize(frm)

    if step == Step.AFTER_STATUS:

        txt2 = (body or "").strip()

        has_digits = any(ch.isdigit() for ch in txt2)

        if has_digits:

            return lookup_status(frm, txt2)

        return ask_after_status(frm)

    

    s["step"] = Step.MAIN_MENU.name

    _save_session(frm, s)

    sections = [{

        "title": t["ui_section_services"],

        "rows": [

            {"id": "mm_report", "title": t["mm_report_title"], "description": t["mm_report"]},

            {"id": "mm_status", "title": t["mm_status_title"], "description": t["mm_status"]},

        ],

    }]

    return send_list(frm, "", t["main_menu_prompt"], "", sections, button_label=t["ui_button_choose"])

def on_location(frm: str, lat: float, lng: float):

    s = _get_session(frm)

    _mark_session_activity(frm, s)

    t = T(s["language"])

    step = Step[s["step"]]

    if step != Step.ASK_LOCATION:

        return send_text(frm, t["location_not_expected"])

    s["payload"].setdefault("incident", {}).update({"location_lat": lat, "location_lng": lng})

    try:

        ward_guess = _gis.ward_by_point(float(lat), float(lng))

        if ward_guess:

            s["payload"]["incident"]["ward"] = _norm_ward(ward_guess)

        rev = _gis.reverse_geocode(float(lat), float(lng)) or {}

        attrs = (rev.get("address") or {})

        try:

            inc = s["payload"]["incident"]

            if attrs and not inc.get("location_text"):

                parts = []

                for k in ("ShortLabel", "LongLabel"):

                    v = attrs.get(k)

                    if v:

                        parts.append(v)

                if not parts:

                    basic = ", ".join(

                        [x for x in [attrs.get("Address"), attrs.get("Neighborhood"), attrs.get("City")] if x]

                    )

                    if basic:

                        parts.append(basic)

                if not parts:

                    parts.append(f"{float(lat):.5f}, {float(lng):.5f}")

                inc["location_text"] = parts[0]

        except Exception:

            pass

        _try_councillor_enrich(s, geocode_attrs=attrs)

    except Exception:

        pass

    _dbg_inc("after live-location enrich", s)

    if not s["payload"]["incident"].get("ward"):

        s["payload"]["awaiting_ward"] = True

        _save_session(frm, s)

        send_text(frm, t["ask_ward_enter"])

        return

    s["step"] = Step.CHOOSE_CATEGORY.name

    _save_session(frm, s)

    return ask_category(frm)

def _unsupported_media_message(t, step: Step, media_type: str, has_photo: bool = False) -> str:

    if step == Step.ASK_LOCATION:

        return t["location_step_requires_address_or_pin"]

    if step in (Step.ASK_PHOTO, Step.UPLOAD_PHOTO):

        if media_type == "image" and has_photo:

            return t["single_photo_only"]

        return t["photo_only_supported"]

    if media_type == "image" and has_photo:

        return t["single_photo_only"]

    return t["attachment_not_expected"]

def on_unsupported_message(frm: str, message_type: str):

    s = _get_session(frm)

    _mark_session_activity(frm, s)

    t = T(s["language"])

    step = Step[s["step"]]

    inc = s.setdefault("payload", {}).setdefault("incident", {})

    if message_type in {"location"}:

        return send_text(frm, t["location_not_expected"])

    if message_type in {"image", "document", "audio", "video", "sticker", "voice", "unknown", "unsupported"}:

        if inc.get("photo_media_id") and message_type in {"image", "document", "unknown", "unsupported"} and _recent_photo_batch_active(s):

            _save_session(frm, s)

            return

        if message_type in {"image", "document"}:

            return send_text(frm, _unsupported_media_message(t, step, message_type, has_photo=bool(inc.get("photo_media_id"))))

        if inc.get("photo_media_id") and message_type in {"unknown", "unsupported"}:

            should_reply = _should_send_media_notice(s, "extra_photo_notice_at")

            _save_session(frm, s)

            if should_reply:

                return send_text(frm, t["single_photo_only"])

            return

        if step in (Step.ASK_PHOTO, Step.UPLOAD_PHOTO):

            return send_text(frm, t["photo_only_supported"])

        if step == Step.ASK_LOCATION:

            return send_text(frm, t["location_step_requires_address_or_pin"])

        return send_text(frm, t["unsupported_message_type"])

    return send_text(frm, t["unsupported_message_type"])

def _latest_restartable_followup_ref(frm: str) -> Optional[str]:

    bot_key = _current_bot_key()

    row = db.fetchone(

        "SELECT ref FROM followups WHERE to_number=%s AND status IN ('sent','dispatching','open') AND COALESCE(bot_key,%s)=%s ORDER BY updated_at DESC NULLS LAST, created_at DESC NULLS LAST LIMIT 1",

        (frm, bot_key, bot_key),

    ).fetchone()

    return row.get("ref") if row else None

def _send_followup_q1_prompt(frm: str, language: str) -> None:

    t = T(language)

    send_buttons(

        frm,

        t.get("followup_intro", "Follow-up: Were you or your community helped?"),

        [

            {"id": "fup_help_yes", "title": t.get("yes", "Yes")[:20]},

            {"id": "fup_help_no", "title": t.get("no", "No")[:20]},

            {"id": "fup_help_part", "title": t.get("partially", "Only partially")[:20]},

        ],

    )

def _prepare_followup_session(to_number: str, ref: str):

    _end_session(to_number, end_reason="followup_restart")

    s = _get_session(to_number)

    lang = s.get("language") or "en"

    s["payload"] = {"meta": {"session_kind": "followup"}, "followup": {"ref": ref}}
    s.pop("followup_mode", None)
    s.pop("followup_step", None)

    s["language"] = lang

    s["step"] = Step.FOLLOWUP_Q1.name

    _save_session(to_number, s)

    try:

        db.execute("UPDATE followups SET status=%s, updated_at=NOW() WHERE ref=%s AND to_number=%s AND status=%s AND COALESCE(bot_key,%s)=%s", ("sent", ref, to_number, "pending", _current_bot_key(), _current_bot_key()))

    except Exception:

        pass

    return s

def _restart_expired_followup(frm: str, q1_reply_id: Optional[str] = None):

    s = _get_session(frm)

    t = T(s.get("language") or "en")

    ref = _latest_restartable_followup_ref(frm)

    if not ref:

        return send_text(frm, t.get("no_active_followup", "There is no active follow-up to continue right now. Reply Hi to return to the main menu."))

    s = _prepare_followup_session(frm, ref)

    send_text(frm, T(s["language"]).get("followup_session_restarted", t["followup_session_restarted"]))

    if q1_reply_id in {"fup_help_yes", "fup_help_no", "fup_help_part"}:

        return _on_followup_q1(frm, q1_reply_id)

    return _send_followup_q1_prompt(frm, s["language"])

def _should_send_media_notice(s: Dict[str, Any], notice_key: str, seconds: int = 8) -> bool:

    meta = s.setdefault("payload", {}).setdefault("meta", {})
    now = datetime.now(timezone.utc)
    last_seen = _parse_ts(meta.get(notice_key))
    if last_seen and (now - last_seen).total_seconds() < seconds:
        return False
    meta[notice_key] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    return True

def _upsert_incident_media_record(incident_ref: str, media_id: str, media_type: str, upload_result: Optional[Dict[str, Any]] = None) -> None:

    if not incident_ref or not media_id:
        return

    upload_result = upload_result or {}
    storage_provider = "sharepoint" if upload_result.get("path") else "whatsapp"
    db.execute(
        """
        INSERT INTO incident_media(
            incident_ref, media_id, media_type, source_provider, storage_provider,
            sharepoint_path, sharepoint_web_url, mime_type, created_at, bot_key
        )
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,NOW(),%s)
        ON CONFLICT (incident_ref, media_id, bot_key)
        DO UPDATE SET
            media_type = EXCLUDED.media_type,
            source_provider = EXCLUDED.source_provider,
            storage_provider = EXCLUDED.storage_provider,
            sharepoint_path = COALESCE(EXCLUDED.sharepoint_path, incident_media.sharepoint_path),
            sharepoint_web_url = COALESCE(EXCLUDED.sharepoint_web_url, incident_media.sharepoint_web_url),
            mime_type = COALESCE(EXCLUDED.mime_type, incident_media.mime_type)
        """,
        (
            incident_ref,
            media_id,
            media_type,
            "whatsapp",
            storage_provider,
            upload_result.get("path"),
            upload_result.get("webUrl"),
            upload_result.get("mime"),
            _current_bot_key(),
        ),
    )

def _upload_media_and_record_best_effort(
    *,
    frm: str,
    media_id: str,
    media_type: str,
    incident_ref: str,
    purpose: str,
    context: Optional[Dict[str, Any]] = None,
) -> None:

    result = upload_whatsapp_media_to_sharepoint_best_effort(
        frm=frm,
        media_id=media_id,
        media_type=media_type,
        incident_ref=incident_ref,
        purpose=purpose,
        context=context or {},
    )
    try:
        _upsert_incident_media_record(incident_ref, media_id, media_type, result)
    except Exception:
        logger.exception("Failed to persist incident_media row for %s", incident_ref)

def on_media(frm: str, media_id: str, media_type: str):

    s = _get_session(frm)

    _mark_session_activity(frm, s)

    t = T(s["language"])

    step = Step[s["step"]]

    inc = s.setdefault("payload", {}).setdefault("incident", {})

    if step in (Step.UPLOAD_PHOTO, Step.ASK_PHOTO):

        if media_type != "image":

            return send_text(frm, t["photo_only_supported"])

        if inc.get("photo_media_id"):

            if _recent_photo_batch_active(s):

                _save_session(frm, s)

                return

            should_reply = _should_send_media_notice(s, "extra_photo_notice_at")

            _save_session(frm, s)

            if should_reply:

                return send_text(frm, t["single_photo_only"])

            return

        inc["photo_media_id"] = media_id

        _mark_photo_batch_started(s)

        ref_for_media = ensure_incident_ref(s)

        try:

            _upsert_incident_media_record(ref_for_media, media_id, media_type)

        except Exception:

            logger.exception("Failed to create initial incident_media row for %s", ref_for_media)

        try:

            threading.Thread(

                target=_upload_media_and_record_best_effort,

                kwargs={

                    "frm": frm,

                    "media_id": media_id,

                    "media_type": media_type,

                    "incident_ref": ref_for_media,

                    "purpose": "damage_photo",

                    "context": {

                        "step": s.get("step"),

                        "language": s.get("language"),

                        "category": inc.get("category"),

                        "subcategory": inc.get("subcategory"),

                        "ward": inc.get("ward"),

                        "location_text": inc.get("location_text"),

                    },

                },

                daemon=True,

            ).start()

        except Exception:

            logger.exception("Failed to start SharePoint upload thread for %s", ref_for_media)

        s["step"] = Step.ASK_DWELLING.name

        _save_session(frm, s)

        return ask_dwelling(frm)

    should_reply = True

    if media_type == "image" and inc.get("photo_media_id") and _recent_photo_batch_active(s):

        _save_session(frm, s)

        return

    if media_type == "image" and inc.get("photo_media_id"):

        should_reply = _should_send_media_notice(s, "extra_photo_notice_at")

    _save_session(frm, s)

    if should_reply:

        return send_text(frm, _unsupported_media_message(t, step, media_type, has_photo=bool(inc.get("photo_media_id"))))

    return

def ask_category(frm: str):

    s = _get_session(frm)

    t = T(s["language"])

    cat_defs = [

        ("cat_fire", "cat_fire_title", "cat_fire_desc", "sub_fire_options"),

        ("cat_hydro", "cat_hydro_title", "cat_hydro_desc", "sub_hydro_options"),

        ("cat_health", "cat_health_title", "cat_health_desc", "sub_health_options"),

        ("cat_events", "cat_events_title", "cat_events_desc", "sub_events_options"),

        ("cat_other", "cat_other_title", "cat_other_desc", "sub_other_options"),

    ]

    rows = []

    for cid, title_key, desc_key, sub_key in cat_defs:

        subs = t.get(sub_key, []) or []

        preview = (", ".join(subs[:3]) + ("…" if len(subs) > 3 else "")) if subs else ""

        desc = t.get(desc_key, "")

        desc2 = desc

        rows.append({"id": cid, "title": t.get(title_key, "")[:24], "description": desc2})

    sections = [{"title": t["ui_header_categories"], "rows": rows}]

    send_list(frm, "", t["ask_category"], "", sections, button_label=t["ui_button_choose"])

def ask_subcategory(frm: str):

    s = _get_session(frm)

    t = T(s["language"])

    

    key = s["payload"]["incident"].get("category", "other").replace("cat_", "").replace("cat", "")

    key = key if key in {"fire", "hydro", "health", "events", "other"} else "other"

    

    subMap = {

        "fire": t["sub_fire_options"],

        "hydro": t["sub_hydro_options"],

        "health": t["sub_health_options"],

        "events": t["sub_events_options"],

        "other": t["sub_other_options"],

    }

    descMap = {

        "fire": t.get("sub_fire_descs", []),

        "hydro": t.get("sub_hydro_descs", []),

        "health": t.get("sub_health_descs", []),

        "events": t.get("sub_events_descs", []),

        "other": t.get("sub_other_descs", []),

    }

    options = list(subMap.get(key, subMap["other"]))

    descs = list(descMap.get(key, []))

    

    MAX_ROWS = 10        

    PAGE_ITEMS = 9       

    inc = s.setdefault("payload", {}).setdefault("incident", {})

    if inc.get("_sub_key") != key:

        inc["_sub_key"] = key

        inc["_sub_offset"] = 0

    offset = int(inc.get("_sub_offset", 0))

    remaining = max(0, len(options) - offset)

    has_more = remaining > MAX_ROWS

    

    

    take = PAGE_ITEMS if has_more else min(MAX_ROWS, remaining)

    page_items = options[offset: offset + take]

    

    inc["_sub_options"] = options

    _save_session(frm, s)

    rows = []

    for i, title in enumerate(page_items):

        global_idx = offset + i

        desc = descs[global_idx] if global_idx < len(descs) and descs[global_idx] else t.get('default_sub_desc', '')

        rows.append({"id": f"sub_{i}", "title": title[:24], "description": desc[:72]})

    if has_more:

        rows.append({

            "id": "sub_more",

            "title": t.get("ui_more_label", "More…")[:24],

            "description": t.get("ui_more_desc", "Show more options.")[:72]

        })

    sections = [{"title": t["ui_section_options"], "rows": rows}]

    return send_list(frm, "", t["ask_subcategory"], "", sections, button_label=t["ui_button_choose"])

def ask_status(frm: str):

    t = T(_get_session(frm)["language"])

    send_buttons(frm, t["ask_status"], [

        {"id": "status_current", "title": t["status_now"][:20]},

        {"id": "status_past", "title": t["status_past"][:20]},

    ])

def ask_photo(frm: str):

    t = T(_get_session(frm)["language"])

    send_buttons(frm, t["ask_photo"], [

        {"id": "photo_yes", "title": t["yes"][:20]},

        {"id": "photo_no", "title": t["no"][:20]},

    ])

def ask_dwelling(frm: str):

    t = T(_get_session(frm)["language"])

    sections = [{

        "title": t["ui_section_options"],

        "rows": [{"id": f"dw_{i}", "title": name[:24]} for i, name in enumerate(t["dwelling_options"])],

    }]

    send_list(frm, "", t["ask_dwelling"], "", sections, button_label=t["ui_button_choose"])

def ask_confirm_phone(frm: str):

    t = T(_get_session(frm)["language"])

    send_buttons(frm, t["confirm_phone"], [

        {"id": "phone_yes", "title": t["yes"][:20]},

        {"id": "phone_no", "title": t["no"][:20]},

    ])

def ask_impact_what(frm: str):

    lang = _get_session(frm)["language"]

    t = T(lang)

    send_buttons(frm, t.get("impact_damage_question", t["impact_what_happened"]), [

        {"id": "impact_damage_total", "title": t.get("impact_damage_total", "Total damage")[:20]},

        {"id": "impact_damage_partial", "title": t.get("impact_damage_partial", "Partial damage")[:20]},

        {"id": "impact_damage_none", "title": t.get("impact_damage_none", "No / Not sure")[:20]},

    ])

def ask_impact_injuries(frm: str):

    lang = _get_session(frm)["language"]

    t = T(lang)

    send_buttons(frm, t.get("impact_injuries_question", "Were there any injuries?"), [

        {"id": "impact_injuries_yes", "title": t.get("yes", "Yes")[:20]},

        {"id": "impact_injuries_no", "title": t.get("no", "No")[:20]},

        {"id": "impact_injuries_unknown", "title": t.get("not_sure", "Not sure")[:20]},

    ])

def ask_impact_fatalities(frm: str):

    lang = _get_session(frm)["language"]

    t = T(lang)

    send_buttons(frm, t.get("impact_fatalities_question", "Were there any fatalities?"), [

        {"id": "impact_fatalities_yes", "title": t.get("yes", "Yes")[:20]},

        {"id": "impact_fatalities_no", "title": t.get("no", "No")[:20]},

        {"id": "impact_fatalities_unknown", "title": t.get("not_sure", "Not sure")[:20]},

    ])

def ask_impact_scope(frm: str):

    lang = _get_session(frm)["language"]

    t = T(lang)

    titles = list(t["impact_scope_opts"])

    rows = []

    for i, title in enumerate(titles):

        if lang == "zu":

            rows.append({"id": f"scope_{i}", "title": title[:24], "description": ""})

        else:

            if i == 1:

                fixed_title = "Home + others nearby"

                rows.append({"id": f"scope_{i}", "title": fixed_title[:24], "description": ""})

            else:

                rows.append({"id": f"scope_{i}", "title": title[:24], "description": title[:72]})

    sections = [{"title": t["ui_section_options"], "rows": rows}]

    return send_list(frm, "", t["impact_household_scope"], "", sections, button_label=t["ui_button_choose"])

def ask_impact_children(frm: str):

    t = T(_get_session(frm)["language"])

    send_buttons(frm, t["impact_children"], [

        {"id": "child_yes", "title": t["yes"][:20]},

        {"id": "child_no", "title": t["no"][:20]},

 {"id": "child_ns", "title": t.get("not_sure", "Not sure")[:20]},

    ])

def ask_impact_public(frm: str):

    t = T(_get_session(frm)["language"])

    send_buttons(frm, t["impact_public"], [

        {"id": "pub_yes", "title": t["yes"][:20]},

        {"id": "pub_no", "title": t["no"][:20]},

 {"id": "pub_ns", "title": t.get("not_sure", "Not sure")[:20]},

    ])

def ask_impact_roads(frm: str):

    t = T(_get_session(frm)["language"])

    opts = t.get("impact_roads_opts", ["Yes", "No", "Not sure"])

    

    buttons = []

    for i, title in enumerate(opts[:3]):

        buttons.append({"id": f"roads_{i}", "title": title[:20]})

    return send_buttons(frm, t["impact_roads"], buttons)

def ask_contacted_services(frm: str):

    t = T(_get_session(frm)["language"])

    send_buttons(frm, t["impact_contacted"], [

        {"id": "svc_yes", "title": t["yes"][:20]},

        {"id": "svc_no", "title": t["no"][:20]},

    ])

def ask_councillor_informed(frm: str):

    t = T(_get_session(frm)["language"])

    send_buttons(frm, t["impact_councillor_informed"], [

        {"id": "wc_yes", "title": t["yes"][:20]},

        {"id": "wc_no", "title": t["no"][:20]},

 {"id": "wc_ns", "title": t.get("not_sure", "Not sure")[:20]},

    ])

def _persist_schema_aware(table: str, data: Dict[str, Any], pk_autoinc: bool = True, exclude=("id",)) -> None:

    cols_db = db.get_table_columns(table)

    if pk_autoinc:

        cols_db = [c for c in cols_db if c not in exclude]

    cols = [c for c in cols_db if c in data]

    if not cols:

        return

    placeholders = ",".join(["%s"] * len(cols))

    sql = f"INSERT INTO {table} ({','.join(cols)}) VALUES ({placeholders})"

    db.execute(sql, [data.get(c) for c in cols])

def _persist(frm: str, s: Dict[str, Any]) -> str:

    inc = s.get("payload", {}).get("incident", {}) or {}

    contact_number = _normalize_mobile_number(inc.get("contact_number")) or _normalize_mobile_number(frm) or inc.get("contact_number") or frm

    alt_raw = inc.get("alt_contact")

    alt_contact = _normalize_mobile_number(alt_raw) if alt_raw else alt_raw

    data = {

        "ref": None,

        "from_number": frm,

        "language": s.get("language", "en"),

        "status": get_default_incident_status(_current_bot_key(), default_value="open"),

        "created_at": datetime.now(timezone.utc),

        "updated_at": datetime.now(timezone.utc),

        "ward": inc.get("ward"),

        "councillor_name": inc.get("councillor_name"),

        "councillor_phone": inc.get("councillor_phone"),

        "councillors_json": inc.get("councillors") or None,

        "location_lat": inc.get("location_lat"),

        "location_lng": inc.get("location_lng"),

        "location_text": inc.get("location_text"),

        "category": inc.get("category"),

        "subcategory": inc.get("subcategory"),

        "is_current": 1 if inc.get("is_current") else 0,

        "description": inc.get("description"),

        "photo_media_id": inc.get("photo_media_id"),

        "dwelling_type": inc.get("dwelling_type"),

        "full_name": inc.get("full_name"),

        "contact_number": contact_number,

        "alt_contact": alt_contact,

        "impact_total_damage": 1 if inc.get("impact_total_damage") else 0,

        "impact_partial_damage": 1 if inc.get("impact_partial_damage") else 0,

        "impact_injuries": 1 if inc.get("impact_injuries") else 0,

        "impact_fatalities": 1 if inc.get("impact_fatalities") else 0,

        "impact_household_scope": inc.get("impact_household_scope"),

        "impact_children_elderly_disabled": 1 if inc.get("impact_children_elderly_disabled") else 0,

        "impact_public_infra": 1 if inc.get("impact_public_infra") else 0,

        "impact_roads_access": inc.get("impact_roads_access"),

        "contacted_other_services": 1 if inc.get("contacted_other_services") else 0,

        "which_services": inc.get("which_services"),

        "ward_councillor_informed": 1 if inc.get("ward_councillor_informed") else 0,

        "last_update_by": None,

        "bot_key": _current_bot_key(),

    }

    ref_value = inc.get("ref") or inc.get("ref_temp")
    ref_source = str(inc.get("ref_source") or "").strip().lower()
    if (not _looks_like_final_incident_ref(ref_value)) or ref_source in {"fallback_db", "placeholder"}:
        try:
            ref_value, ref_source = _allocate_incident_ref_resilient(allow_placeholder=False)
            inc["ref"] = ref_value
            inc["ref_source"] = ref_source
            inc.pop("ref_temp", None)
        except Exception:
            logger.exception("Failed to promote incident reference during persist")
            if not _looks_like_final_incident_ref(ref_value):
                ref_value = _placeholder_incident_ref()
                inc["ref"] = ref_value
                inc["ref_source"] = "placeholder"
                inc.pop("ref_temp", None)
    data["ref"] = ref_value

    _persist_schema_aware("incidents", data)

    inc["ref"] = data["ref"]

    s.setdefault("payload", {}).setdefault("incident", inc)

    return data["ref"]

def _fmt_dt_sa(value) -> str:

    if not value:

        return "-"

    try:

        if isinstance(value, str):

            v = value.strip().replace("Z", "+00:00")

            dt = datetime.fromisoformat(v)

        else:

            dt = value

        

        if getattr(dt, "tzinfo", None) is None:

            dt = dt.replace(tzinfo=timezone.utc)

        dt = dt.astimezone(SA_TZ)

        return dt.strftime("%Y-%m-%d %H:%M")

    except Exception:

        return str(value)

def _runtime_followup_delay_hours() -> int:

    try:
        return get_followup_delay_hours(
            getattr(settings, "BOT_KEY", "disaster_whatsapp"),
            default_hours=int(settings.FOLLOWUP_DELAY_HOURS),
        )
    except Exception:
        try:
            return max(1, int(settings.FOLLOWUP_DELAY_HOURS))
        except Exception:
            return 48

def _schedule_followup(ref: str, to_number: str) -> None:

    ex = db.fetchone(

        "SELECT id FROM followups WHERE ref=%s AND to_number=%s AND status IN ('pending','sent') AND COALESCE(bot_key,%s)=%s",

        (ref, to_number, _current_bot_key(), _current_bot_key()),

    ).fetchone()

    due = datetime.now(timezone.utc) + timedelta(hours=_runtime_followup_delay_hours())

    if ex:

        db.execute("UPDATE followups SET due_at=%s, updated_at=NOW() WHERE id=%s AND COALESCE(bot_key,%s)=%s", (due, ex["id"], _current_bot_key(), _current_bot_key()))

        return

    now = datetime.now(timezone.utc)

    row = {

        "ref": ref,

        "to_number": to_number,

        "due_at": due,

        "status": "pending",

        "created_at": now,

        "updated_at": now,

        "bot_key": _current_bot_key(),

    }

    _persist_schema_aware("followups", row)

def lookup_status(frm: str, ref: str):

    s = _get_session(frm)

    t = T(s["language"])

    raw = (ref or "").strip().upper()

    digits = "".join(ch for ch in raw if ch.isdigit())

                              

                                                        

                                                                                   

    candidates = [raw]

    if digits:

                          

        if len(digits) <= 8:

            candidates.append(f"DM-{digits}")

                                                                   

        if len(digits) >= 9:

            date_part = digits[:8]

            seq_part = digits[8:]

            if date_part.isdigit() and seq_part.isdigit() and len(seq_part) <= 6:

                candidates.append(f"{date_part}{seq_part.zfill(3)}")

                                    

    seen = set()

    candidates = [c for c in candidates if c and not (c in seen or seen.add(c))]

                                                      

    placeholders = " OR ".join(["ref=%s"] * len(candidates))

    bot_key = _current_bot_key()
    params = tuple(candidates) + (bot_key, bot_key)
    row = db.execute(f"SELECT * FROM incidents WHERE ({placeholders}) AND COALESCE(bot_key,%s)=%s", params).fetchone()

    if not row:

        return send_buttons(frm, t["status_invalid"], [

            {"id": "back_menu", "title": t["ui_return_menu"][:20]}

        ])

    lines = [

        f"*{t.get('report_status_title', 'Report Status')}*",

        f"*{t['reference_label']}*: *{row['ref']}*",

        f"{t['status_label']}: {row['status'] or '-'}",

        f"{t['date_reported_label']}: {_fmt_dt_sa(row['created_at'])}",

        f"{t['last_update_label']}: {_fmt_dt_sa(row['updated_at'] or row['created_at'])}",

        f"{t['location_label']}: {(row['location_text'] or '-')}",

        *( [f"{t['ward_number_label']}: {row['ward']}"] if row.get('ward') else [] ),

        *( [f"{t.get('category_label', 'Category')}: {row.get('category')}"] if row.get('category') else [] ),

        *( [f"{t.get('subcategory_label', 'Sub-category')}: {row.get('subcategory')}"] if row.get('subcategory') else [] ),

        f"{t['description_label']}: {row['description'] or '-'}",

    ]

    body_out = "\n".join(lines) + "\n\n" + t.get("status_keep_ref", "Please keep your reference number safe.")

                                                                                         
                                                                                   
                                
    send_text(frm, body_out)

    send_buttons(frm, t["next_actions_prompt"], [

        {"id": "after_menu", "title": t["next_actions_return"][:20]},

        {"id": "after_report", "title": t["next_actions_report"][:20]},

    ])

    s["step"] = Step.AFTER_STATUS.name

    _save_session(frm, s)

    return

def ask_after_status(frm: str):

    s = _get_session(frm)

    t = T(s["language"])

    send_buttons(frm, t["next_actions_prompt"], [

        {"id": "after_menu", "title": t["next_actions_return"][:20]},

        {"id": "after_report", "title": t["next_actions_report"][:20]},

    ])

def finalize(frm: str):

    s = _get_session(frm)

    t = T(s["language"])

    inc = s.setdefault("payload", {}).setdefault("incident", {})

    if inc.get("ward") is not None:

        inc["ward"] = _norm_ward(inc.get("ward"))

    if inc.get("ward"):

        info = _resolve_councillor_info_for_ward(str(inc.get("ward")))

        if info:

            _merge_councillor_info(inc, info)

    if not (inc.get("councillors") or (inc.get("councillor_name") and inc.get("councillor_phone"))):

        try:

            if inc.get("location_lat") and inc.get("location_lng"):

                ward_guess = _gis.ward_by_point(float(inc["location_lat"]), float(inc["location_lng"]))

                if ward_guess and not inc.get("ward"):

                    inc["ward"] = _norm_ward(ward_guess)

                rev = _gis.reverse_geocode(float(inc["location_lat"]), float(inc["location_lng"])) or {}

                attrs = (rev.get("address") or {})

                _try_councillor_enrich(s, geocode_attrs=attrs)

        except Exception:

            pass

    if not (inc.get("councillors") or (inc.get("councillor_name") and inc.get("councillor_phone"))):

        txt_blob = f"{inc.get('location_text') or ''} {inc.get('description') or ''}".strip()

        if txt_blob:

            rec = _cdir.match_from_free_text(txt_blob)

            if rec:

                info = _resolve_councillor_info_for_ward(rec.get("ward")) or extract_fields_multi([rec])

                _merge_councillor_info(inc, info)

    ref = _persist(frm, s)

    ward_line = _format_councillor_ack_lines(t, inc)

    send_text(

        frm,

        f"{t['ack_title']}\n*{t['ack_ref']}* *{ref}*\n{t['ack_share']}{ward_line}"

    )

    try:

        _schedule_followup(ref, frm)

    except Exception:

        pass

    _end_session(frm, end_reason="completed_report")

def can_start_followup(to_number: str) -> bool:

    _expire_stale_session_if_needed(to_number, restart=False)

    s = _get_session(to_number)

    try:

        step = Step[s.get("step") or "START"]

    except Exception:

        step = Step.START

    return step in {Step.START, Step.END}

def start_followup_flow(to_number: str, ref: str):

    s = _prepare_followup_session(to_number, ref)

    _send_followup_q1_prompt(to_number, s["language"])

def _record_followup_feedback(frm: str, s: Optional[Dict[str, Any]] = None):

    bot_key = _current_bot_key()
    s = s or _get_session(frm)
    f = (s.get("payload", {}).get("followup") or {}) if s else {}
    ref = f.get("ref")
    if not ref:
        row = db.fetchone(
            "SELECT ref FROM followups WHERE to_number=%s AND COALESCE(bot_key,%s)=%s ORDER BY updated_at DESC NULLS LAST, created_at DESC NULLS LAST LIMIT 1",
            (frm, bot_key, bot_key),
        ).fetchone()
        ref = row.get("ref") if row else None

    if not ref:
        logger.warning("Skipping follow-up feedback persistence because no follow-up ref could be resolved for %s", frm)
        return

    row = {
        "ref": ref,
        "incident_ref": ref,
        "from_number": frm,
        "helped": f.get("helped"),
        "household_supported_count": f.get("household_supported_count"),
        "nearby_supported": f.get("nearby_supported"),
        "rating": f.get("rating"),
        "created_at": datetime.now(timezone.utc),
        "bot_key": bot_key,
    }

    _persist_schema_aware("incident_feedback", row)
    db.execute(
        "UPDATE followups SET status=%s, updated_at=NOW() WHERE ref=%s AND to_number=%s AND status IN ('sent','dispatching','open') AND COALESCE(bot_key,%s)=%s",
        ("completed", ref, frm, bot_key, bot_key),
    )

def _on_followup_q1(frm: str, id_: str):

    s = _get_session(frm)

    t = T(s["language"])

    val = {"fup_help_yes": "Yes", "fup_help_no": "No", "fup_help_part": "Only partially"}.get(id_, "")

    if not val:

        return _send_followup_q1_prompt(frm, s.get("language") or "en")

    s["payload"].setdefault("followup", {})["helped"] = val

    if id_ == "fup_help_no":

        s["payload"].setdefault("followup", {})["household_supported_count"] = 0

        s["step"] = Step.FOLLOWUP_Q3.name

        _save_session(frm, s)

        send_buttons(frm, T(s["language"]).get("followup_nearby_supported", "Did other nearby households receive support?"), [

            {"id": "fup_near_yes", "title": T(s["language"])["yes"][:20]},

            {"id": "fup_near_no", "title": T(s["language"])["no"][:20]},

        ])

    else:

        s["step"] = Step.FOLLOWUP_Q2.name

        _save_session(frm, s)

        send_text(frm, t["ask_household_supported_count"])

def _on_followup_q2(frm: str, body: str):

    s = _get_session(frm)

    t = T(s["language"])

    raw = (body or "").strip()

    if not re.fullmatch(r"\d{1,3}", raw):

        send_text(frm, t.get("ask_household_supported_count_invalid", "Please enter a number (e.g., 0, 1, 2...)."))

        return

    count = int(raw)

    max_supported = get_max_people_helped_per_incident(getattr(settings, "BOT_KEY", "disaster_whatsapp"), default_value=500)

    if count < 0 or count > max_supported:

        send_text(frm, t.get("ask_household_supported_count_invalid", f"Please enter a realistic number between 0 and {max_supported}."))

        return

    s["payload"].setdefault("followup", {})["household_supported_count"] = count

    s["step"] = Step.FOLLOWUP_Q3.name

    _save_session(frm, s)

    send_buttons(frm, T(s["language"]).get("followup_nearby_supported", "Did other nearby households receive support?"), [

        {"id": "fup_near_yes", "title": T(s["language"])["yes"][:20]},

        {"id": "fup_near_no", "title": T(s["language"])["no"][:20]},

    ])

def _on_followup_q3(frm: str, id_: str):

    s = _get_session(frm)

    if id_ not in {"fup_near_yes", "fup_near_no"}:

        return send_buttons(frm, T(s["language"]).get("followup_nearby_supported", "Did other nearby households receive support?"), [

            {"id": "fup_near_yes", "title": T(s["language"])["yes"][:20]},

            {"id": "fup_near_no", "title": T(s["language"])["no"][:20]},

        ])

    s["payload"].setdefault("followup", {})["nearby_supported"] = "Yes" if id_ == "fup_near_yes" else "No"

    s["step"] = Step.FOLLOWUP_Q4.name

    _save_session(frm, s)

    send_list(frm, "", T(s["language"]).get("followup_rate", "How would you rate the response?"), "", [{
        "title": T(s["language"]).get("followup_rate", "How would you rate the response?"),
        "rows": [
            {"id": "fup_rate_5", "title": T(s["language"]).get("rate_5", "Excellent")},
            {"id": "fup_rate_4", "title": T(s["language"]).get("rate_4", "Good")},
            {"id": "fup_rate_3", "title": T(s["language"]).get("rate_3", "Okay")},
            {"id": "fup_rate_2", "title": T(s["language"]).get("rate_2", "Poor")},
            {"id": "fup_rate_1", "title": T(s["language"]).get("rate_1", "Not helpful")},
        ],
    }], button_label=T(s["language"]).get("ui_button_choose", "Choose"))

def _on_followup_q4(frm: str, id_: str):

    rating_map = {

        "fup_rate_5": "Excellent",

        "fup_rate_4": "Good",

        "fup_rate_3": "Okay",

        "fup_rate_2": "Poor",

        "fup_rate_1": "Not helpful",

    }

    s = _get_session(frm)

    if id_ not in rating_map:

        return send_list(frm, "", T(s["language"]).get("followup_rate", "How would you rate the response?"), "", [{
            "title": T(s["language"]).get("followup_rate", "How would you rate the response?"),
            "rows": [
                {"id": "fup_rate_5", "title": T(s["language"]).get("rate_5", "Excellent")},
                {"id": "fup_rate_4", "title": T(s["language"]).get("rate_4", "Good")},
                {"id": "fup_rate_3", "title": T(s["language"]).get("rate_3", "Okay")},
                {"id": "fup_rate_2", "title": T(s["language"]).get("rate_2", "Poor")},
                {"id": "fup_rate_1", "title": T(s["language"]).get("rate_1", "Not helpful")},
            ],
        }], button_label=T(s["language"]).get("ui_button_choose", "Choose"))

    rating = rating_map.get(id_, "Okay")

    f = s.setdefault("payload", {}).setdefault("followup", {})

    f["rating"] = rating

    _save_session(frm, s)

    _record_followup_feedback(frm, s)

    t = T(s["language"])

    send_text(frm, t["feedback_thanks"])

    _end_session(frm, end_reason="followup_completed")

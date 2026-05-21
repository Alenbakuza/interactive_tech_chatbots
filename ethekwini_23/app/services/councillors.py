from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Dict, List, Optional

import requests

from ..config import settings

DEFAULT_URL = "https://sites.durban.gov.za/eThekwiniMobileAppAPIsPublic/api/eThekwini/GetCouncillors"
COUNCILLORS_URL = getattr(settings, "COUNCILLORS_URL", None) or os.getenv("COUNCILLORS_URL") or DEFAULT_URL
CACHE_TTL_SEC = int(os.getenv("COUNCILLORS_CACHE_TTL_SEC", "21600"))
REQ_TIMEOUT = (6, 20)

_LOG_DEBUG = os.getenv("LOG_LEVEL", "").upper() == "DEBUG"

def _log(*args):
    if _LOG_DEBUG:
        print("[Cllr]", *args)

def _norm_ward(val: Any) -> Optional[str]:
    if val is None:
        return None
    if isinstance(val, int):
        n = int(val)
        return str(n) if 1 <= n <= 150 else None
    s = str(val).strip()
    if re.fullmatch(r"\d+(\.0+)?", s):
        try:
            n = int(float(s))
            return str(n) if 1 <= n <= 150 else None
        except Exception:
            return None
    s = s.replace("Ward", "").replace("ward", "").strip()
    if "." in s:
        left = s.split(".", 1)[0]
        if left.isdigit():
            n = int(left)
            return str(n) if 1 <= n <= 150 else None
    m = re.search(r"(\d+)", s)
    if not m:
        return None
    try:
        n = int(m.group(1))
        return str(n) if 1 <= n <= 150 else None
    except Exception:
        return None

_PHONE_RX = re.compile(r"\+?\d[\d\s\-()]{6,}")

def _clean_phone(*candidates: Any) -> Optional[str]:
    for c in candidates:
        if not c:
            continue
        txt = str(c)
        m = _PHONE_RX.search(txt)
        if not m:
            continue
        raw = m.group(0)
        cleaned = re.sub(r"[^\d+]", "", raw)
        if cleaned.startswith("+") or cleaned.startswith("0") or len(cleaned) >= 9:
            return cleaned
    return None

def _first_non_empty_ci(d: Dict[str, Any], *keys) -> Optional[str]:
    lower_map = {str(k).lower(): k for k in d.keys()}
    for k in keys:
        actual = lower_map.get(str(k).lower())
        if actual is None:
            continue
        value = d.get(actual)
        if value in (None, "", "null", "None"):
            continue
        if isinstance(value, (list, dict)):
            continue
        return str(value).strip()
    return None

_WARD_ATTR_KEYS = (
    "ward", "wardno", "ward_no", "wardnumber", "ward_number",
    "wardnr", "ward nr", "wardnum", "ward_num", "wardcode",
    "ward_name", "wardname",
)

def _extract_ward_from_mapping(values: Dict[str, Any]) -> Optional[str]:
    if not values:
        return None
    lower_map = {str(k).lower(): k for k in values.keys()}
    for key in _WARD_ATTR_KEYS:
        actual = lower_map.get(key.lower())
        if actual is None:
            continue
        ward = _norm_ward(values.get(actual))
        if ward:
            return ward
    text_candidate_keys = (
        "shortlabel", "longlabel", "match_addr", "matchaddress", "address",
        "fulladdress", "description",
    )
    for key in text_candidate_keys:
        actual = lower_map.get(key.lower())
        if actual is None:
            continue
        value = values.get(actual)
        if not isinstance(value, str):
            continue
        match = re.search(r"\bward\s*(\d{1,3})\b", value, flags=re.I)
        if match:
            ward = _norm_ward(match.group(1))
            if ward:
                return ward
    return None

class CouncillorDirectory:
    def __init__(self):
        self._cache: List[Dict[str, Any]] = []
        self._ts: float = 0.0

    def _ensure_cache(self):
        if self._cache and (time.time() - self._ts) < CACHE_TTL_SEC:
            return
        _log("refreshing councillor cache…")
        try:
            r = requests.get(COUNCILLORS_URL, timeout=REQ_TIMEOUT)
            r.raise_for_status()
            data = r.json()
            if isinstance(data, dict) and isinstance(data.get("data"), list):
                rows = data["data"]
            elif isinstance(data, list):
                rows = data
            else:
                rows = data.get("results") or data.get("value") or []
            normd = [self._normalize_row(row) for row in rows]
            self._cache = [row for row in normd if row.get("ward")]
            self._ts = time.time()
            _log("cache size:", len(self._cache))
        except Exception as e:
            _log("cache refresh failed:", e)

    def _normalize_row(self, row: Dict[str, Any]) -> Dict[str, Any]:
        ward_val = _extract_ward_from_mapping(row)
        ward = _norm_ward(ward_val)
        name = _first_non_empty_ci(
            row,
            "CouncillorName", "Councillor", "CllrName", "Cllr", "Name", "FullName", "Full_Name",
            "Councillor_Name", "councillorName", "councillor_name", "Surname", "LastName", "FirstName",
        )
        if not name:
            fn = _first_non_empty_ci(row, "FirstName", "First_Name", "GivenName")
            ln = _first_non_empty_ci(row, "Surname", "LastName", "Last_Name", "FamilyName")
            if fn or ln:
                name = " ".join([part for part in [fn, ln] if part])
        phone = _clean_phone(
            _first_non_empty_ci(
                row,
                "Cellphone", "CellNumber", "Cell", "Mobile", "MobileNumber", "Phone", "Tel", "Telephone",
                "ContactNumber", "Contact", "WorkPhone",
            )
        )
        if not phone:
            for value in row.values():
                if isinstance(value, str) and value.strip().startswith("{") and value.strip().endswith("}"):
                    try:
                        obj = json.loads(value)
                    except Exception:
                        continue
                    phone = _clean_phone(obj.get("Phone") or obj.get("Cell") or obj.get("Tel") or obj.get("Mobile"))
                    if phone:
                        break
        if _LOG_DEBUG:
            _log("row→norm", {"ward_src": ward_val, "ward": ward, "name": name, "phone": phone})
        return {
            "ward": ward,
            "councillor_name": name,
            "councillor_phone": phone,
            "raw": row,
        }

    @staticmethod
    def _is_mobile(phone: Optional[str]) -> bool:
        if not phone:
            return False
        return bool(re.match(r"^0(6|7|8)\d{8}$", phone)) or phone.startswith("+27(6") or phone.startswith("+27(7") or phone.startswith("+27(8")

    @classmethod
    def _score(cls, rec: Dict[str, Any]) -> tuple:
        name = (rec.get("councillor_name") or "").strip()
        phone = (rec.get("councillor_phone") or "").strip()
        return (
            1 if name and name.lower() != "vacant" else 0,
            1 if cls._is_mobile(phone) else 0,
            1 if phone else 0,
            len(name),
        )

    def _ward_candidates(self, ward: str | int) -> List[Dict[str, Any]]:
        self._ensure_cache()
        w = _norm_ward(ward)
        if not w:
            return []
        matches = [rec for rec in self._cache if rec.get("ward") == w]
        if matches:
            return matches
        matches = []
        for rec in self._cache:
            raw = rec.get("raw") or {}
            for value in raw.values():
                if _norm_ward(value) == w:
                    matches.append(rec)
                    break
        return matches

    def find_all_by_ward(self, ward: str | int) -> List[Dict[str, Any]]:
        candidates = self._ward_candidates(ward)
        if not candidates:
            return []
        best_by_key: Dict[tuple[str, str], Dict[str, Any]] = {}
        for rec in candidates:
            name = (rec.get("councillor_name") or "").strip()
            phone = (rec.get("councillor_phone") or "").strip()
            if not name and not phone:
                continue
            key = (name.lower(), phone)
            current = best_by_key.get(key)
            if current is None or self._score(rec) > self._score(current):
                best_by_key[key] = rec
        rows = list(best_by_key.values()) if best_by_key else candidates
        rows.sort(key=self._score, reverse=True)
        return rows

    def find_by_ward(self, ward: str | int) -> Optional[Dict[str, Any]]:
        rows = self.find_all_by_ward(ward)
        return rows[0] if rows else None

    def match_from_geocode_attrs(self, attrs: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        self._ensure_cache()
        if not attrs:
            return None
        ward = _extract_ward_from_mapping(attrs)
        if not ward:
            return None
        rec = self.find_by_ward(ward)
        if rec:
            _log(f"matched by ward number from attrs: {ward}")
            return rec
        return None

    def match_from_free_text(self, text: str) -> Optional[Dict[str, Any]]:
        self._ensure_cache()
        match = re.search(r"\bward\s*(\d{1,3})\b", text, flags=re.I)
        if match:
            ward = _norm_ward(match.group(1))
            if ward:
                _log("free-text extracted ward:", ward)
                return self.find_by_ward(ward)
        return None

def extract_fields(rec: Dict[str, Any]) -> Dict[str, Any]:
    if not rec:
        return {}
    return {
        "ward": rec.get("ward"),
        "councillor_name": rec.get("councillor_name"),
        "councillor_phone": rec.get("councillor_phone"),
    }

def extract_fields_multi(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not records:
        return {}
    ward = None
    councillors: List[Dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for rec in records:
        ward = ward or rec.get("ward")
        name = (rec.get("councillor_name") or "").strip()
        phone = (rec.get("councillor_phone") or "").strip()
        if not name and not phone:
            continue
        key = (name.lower(), phone)
        if key in seen:
            continue
        seen.add(key)
        councillors.append({
            "councillor_name": name or None,
            "councillor_phone": phone or None,
        })
    primary = councillors[0] if councillors else {}
    return {
        "ward": ward,
        "councillor_name": primary.get("councillor_name"),
        "councillor_phone": primary.get("councillor_phone"),
        "councillors": councillors,
    }

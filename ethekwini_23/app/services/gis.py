import os
import requests
from typing import Optional, Dict, Any, List, Tuple

DEFAULT_BASE = "https://locationapi.durban.gov.za/server/rest/services/Geocoders/eThekwiniGeocoder/GeocodeServer"

_DBG = os.getenv("GIS_MATCH_DEBUG", "0").lower() in {"1", "true", "yes"}

class GISClient:
    def __init__(self, base_url: Optional[str] = None, session: Optional[requests.Session] = None, timeout: int = 15):
        self.base_url = (base_url or os.getenv("ETHEKWINI_GEOCODER_URL") or DEFAULT_BASE).rstrip("/")
        self.session = session or requests.Session()
        self.timeout = timeout
        self.ward_layer_url = (os.getenv("ETHEKWINI_WARD_FEATURE_URL") or "").strip().rstrip("/")

    def _log(self, *args):
        if _DBG:
            print("[GIS]", *args)

    
    def geocode_single_line(self, single_line: str) -> Optional[Dict[str, Any]]:
        if not single_line or not single_line.strip():
            return None
        url = f"{self.base_url}/findAddressCandidates"
        params = {
            "SingleLine": single_line,
            "maxLocations": 1,
            "outFields": "*",
            "f": "json",
        }
        try:
            self._log("findAddressCandidates →", single_line)
            r = self.session.get(url, params=params, timeout=self.timeout)
            r.raise_for_status()
            data = r.json()
            cands: List[Dict[str, Any]] = data.get("candidates") or []
            if _DBG:
                self._log("status", r.status_code, "candidates", len(cands))
                if cands:
                    c0 = cands[0]
                    self._log("top score", c0.get("score"), "addr", str(c0.get("address"))[:80])
            if not cands:
                return None
            top = cands[0]
            if not top.get("location") or "x" not in top["location"] or "y" not in top["location"]:
                return None
            top.setdefault("attributes", {})
            return top
        except Exception as e:
            self._log("geocode error:", repr(e))
            return None

    
    def reverse_geocode(self, lat: float, lng: float) -> Optional[Dict[str, Any]]:
        url = f"{self.base_url}/reverseGeocode"
        params = {
            "location": f"{float(lng)},{float(lat)}",  
            "distance": 50,
            "f": "json",
        }
        try:
            self._log("reverseGeocode →", params["location"])
            r = self.session.get(url, params=params, timeout=self.timeout)
            r.raise_for_status()
            data = r.json()
            if _DBG:
                self._log("status", r.status_code, "keys", list(data.keys()))
                addr = data.get("address") or {}
                self._log("rev address sample", {k: str(addr.get(k))[:48] for k in list(addr)[:10]})
            return data
        except Exception as e:
            self._log("reverse error:", repr(e))
            return None

    
    def ward_by_point(self, lat: float, lng: float) -> Optional[str]:
        if not self.ward_layer_url:
            return None
        url = f"{self.ward_layer_url}/query"
        params = {
            "f": "json",
            "geometry": f'{{"x":{float(lng)},"y":{float(lat)},"spatialReference":{{"wkid":4326}}}}',
            "geometryType": "esriGeometryPoint",
            "inSR": "4326",
            "spatialRel": "esriSpatialRelIntersects",
            "outFields": "*",
            "returnGeometry": "false",
        }
        try:
            self._log("ward_by_point →", f"{lat},{lng}")
            r = self.session.get(url, params=params, timeout=self.timeout)
            r.raise_for_status()
            data = r.json()
            feats = data.get("features") or []
            if not feats:
                if _DBG: self._log("ward_by_point: no features")
                return None
            attrs = feats[0].get("attributes") or {}

            
            for key in ["WARD", "WARDNO", "WARD_NO", "WARD_NUM", "WARDNUMBER",
                        "WARD_NAME", "ward", "wardno", "ward_no", "ward_num",
                        "wardnumber", "wardname"]:
                if key in attrs and attrs[key] not in (None, ""):
                    digits = "".join(ch for ch in str(attrs[key]) if ch.isdigit())
                    if digits:
                        try:
                            n = int(digits)
                            if 1 <= n <= 150:
                                self._log("ward_by_point hit:", n)
                                return str(n)
                        except Exception:
                            pass

            
            import re
            for _, val in attrs.items():
                if isinstance(val, str):
                    m = re.search(r"\bward\s*(\d{1,3})\b", val, flags=re.I)
                    if m:
                        return m.group(1)
            return None
        except Exception as e:
            self._log("ward_by_point error:", repr(e))
            return None

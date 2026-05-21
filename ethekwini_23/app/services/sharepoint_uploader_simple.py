import os
import json
import time
import mimetypes
from datetime import datetime
from urllib.parse import urlparse
from typing import Any, Dict, Optional

import requests

from ..config import settings
from ..utils.log import logger

GRAPH_BASE = "https://graph.microsoft.com/v1.0"

                             
                  
                             

def _env(k: str, default: str = "") -> str:
    return (os.getenv(k) or default).strip()

def _enabled() -> bool:
    required = ["SP_TENANT_ID", "SP_CLIENT_ID", "SP_CLIENT_SECRET", "SP_SITE_URL", "SP_LIBRARY_NAME"]
    return all(_env(k) for k in required)

def _safe_name(s: str, max_len: int = 120) -> str:
    s = (s or "").strip()
    if not s:
        return "unknown"
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_")
    out = []
    for ch in s:
        out.append(ch if ch in allowed else "_")
    return "".join(out)[:max_len].strip("_") or "unknown"

def _json_default(o: Any):
                                                         
    try:
        return o.isoformat()
    except Exception:
        return str(o)

def _parse_site(site_url: str):
    site_url = site_url.rstrip("/")
    u = urlparse(site_url)
    return u.netloc, u.path

                             
                      
                             

_GRAPH = {
    "token": None,
    "token_exp": 0,
    "site_id": None,
    "drive_id": None,
}

def _get_graph_token() -> str:
    now = int(time.time())
    if _GRAPH["token"] and now < (_GRAPH["token_exp"] - 60):
        return _GRAPH["token"]

    tenant = _env("SP_TENANT_ID")
    client_id = _env("SP_CLIENT_ID")
    client_secret = _env("SP_CLIENT_SECRET")

    url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
    data = {
        "client_id": client_id,
        "client_secret": client_secret,
        "grant_type": "client_credentials",
        "scope": "https://graph.microsoft.com/.default",
    }

    r = requests.post(url, data=data, timeout=20)
    if r.status_code != 200:
        raise Exception(f"Token error: {r.status_code} - {r.text}")

    payload = r.json() or {}
    token = payload.get("access_token")
    expires_in = int(payload.get("expires_in") or 3600)

    if not token:
        raise Exception("access_token missing")

    _GRAPH["token"] = token
    _GRAPH["token_exp"] = int(time.time()) + expires_in
    return token

def _get_site_id(token: str) -> str:
    if _GRAPH["site_id"]:
        return _GRAPH["site_id"]

    site_url = _env("SP_SITE_URL")
    hostname, site_path = _parse_site(site_url)
    url = f"{GRAPH_BASE}/sites/{hostname}:{site_path}"

    r = requests.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=20)
    if r.status_code != 200:
        raise Exception(f"get_site_id failed: {r.status_code} - {r.text}")

    site_id = (r.json() or {}).get("id")
    if not site_id:
        raise Exception("site id missing")

    _GRAPH["site_id"] = site_id
    return site_id

def _get_drive_id(token: str, site_id: str) -> str:
    if _GRAPH["drive_id"]:
        return _GRAPH["drive_id"]

    library = _env("SP_LIBRARY_NAME")
    url = f"{GRAPH_BASE}/sites/{site_id}/drives"

    r = requests.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=20)
    if r.status_code != 200:
        raise Exception(f"get_drive_id failed: {r.status_code} - {r.text}")

    for d in (r.json() or {}).get("value", []):
        if d.get("name") == library:
            drive_id = d.get("id")
            if not drive_id:
                raise Exception("drive id missing")
            _GRAPH["drive_id"] = drive_id
            return drive_id

    raise Exception(f"drive/library '{library}' not found")

                             
                         
                             

def _wa_media_info(media_id: str) -> dict:
    url = f"https://graph.facebook.com/v19.0/{media_id}"
    r = requests.get(url, headers={"Authorization": f"Bearer {settings.WHATSAPP_TOKEN}"}, timeout=20)
    if r.status_code != 200:
        raise Exception(f"WA media info failed: {r.status_code} - {r.text}")
    return r.json() or {}

def _wa_download(media_url: str) -> bytes:
    r = requests.get(media_url, headers={"Authorization": f"Bearer {settings.WHATSAPP_TOKEN}"}, timeout=60)
    if r.status_code != 200:
        raise Exception(f"WA download failed: {r.status_code} - {r.text}")
    return r.content

                             
                         
                             

def _put_with_retry(url: str, headers: dict, data: bytes, timeout: int, tries: int = 4) -> requests.Response:
    last = None
    for i in range(tries):
        try:
            r = requests.put(url, headers=headers, data=data, timeout=timeout)
                                             
            if r.status_code in (429, 500, 502, 503, 504):
                last = r
                time.sleep(1.5 * (i + 1))
                continue
            return r
        except requests.RequestException as e:
            last = e
            time.sleep(1.5 * (i + 1))
    if isinstance(last, requests.Response):
        return last
    raise last                      

                             
            
                             

def upload_whatsapp_media_to_sharepoint_best_effort(
    *,
    frm: str,
    media_id: str,
    media_type: str = "image",
    incident_ref: Optional[str] = None,
    purpose: Optional[str] = None,
    context: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    if not _enabled():
        logger.info("SharePoint upload disabled (missing env vars).")
        return None

    try:
                                     
        info = _wa_media_info(media_id)
        media_url = info.get("url")
        mime = info.get("mime_type") or "application/octet-stream"
        if not media_url:
            raise Exception("WA media url missing")

        content = _wa_download(media_url)

                                                        
        ext = mimetypes.guess_extension(mime) or (".jpg" if media_type == "image" else ".bin")
        ts = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
        day = datetime.utcnow().strftime("%Y%m%d")

        safe_frm = _safe_name(frm, 32)
        safe_ref = _safe_name(incident_ref or "STAGING", 64)
        safe_purpose = _safe_name(purpose or "photo", 32)

                                            
        filename = f"{safe_ref}__from-{safe_frm}__purpose-{safe_purpose}__media-{media_id}__{ts}{ext}"

                                                            
        base_folder = _env("SP_FOLDER", "disaster_Chatbot").strip("/")

                                              
        if incident_ref:
                                        
            dest_path = f"{base_folder}/{safe_ref}/media/{_safe_name(media_type, 24)}/{filename}"
            meta_name = f"{safe_ref}__media-{media_id}__{ts}.json"
            meta_path = f"{base_folder}/{safe_ref}/metadata/{meta_name}"
        else:
                                                                   
            dest_path = f"{base_folder}/STAGING/{safe_frm}/{day}/{filename}"
            meta_name = f"STAGING__from-{safe_frm}__media-{media_id}__{ts}.json"
            meta_path = f"{base_folder}/STAGING/{safe_frm}/{day}/metadata/{meta_name}"

                                                    
        token = _get_graph_token()
        site_id = _get_site_id(token)
        drive_id = _get_drive_id(token, site_id)

                         
        put_url = f"{GRAPH_BASE}/drives/{drive_id}/root:/{dest_path}:/content"
        headers = {"Authorization": f"Bearer {token}", "Content-Type": mime}

        r = _put_with_retry(put_url, headers=headers, data=content, timeout=120)
        if r.status_code not in (200, 201):
            raise Exception(f"Upload failed: {r.status_code} - {r.text}")

        rsp = r.json() or {}
        web_url = rsp.get("webUrl")

        
        meta = {
            "incident_ref": incident_ref,
            "from_number": frm,
            "purpose": purpose,
            "media_type": media_type,
            "wa_media_id": media_id,
            "mime_type": mime,
            "uploaded_utc": datetime.utcnow().isoformat() + "Z",
            "sharepoint_path": dest_path,
            "sharepoint_web_url": web_url,
            "wa_media_info": info,
            "context": context or {},
        }

        meta_put_url = f"{GRAPH_BASE}/drives/{drive_id}/root:/{meta_path}:/content"

        meta_bytes = json.dumps(meta, indent=2, default=_json_default).encode("utf-8")
        mr = _put_with_retry(
            meta_put_url,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            data=meta_bytes,
            timeout=60,
        )
        if mr.status_code not in (200, 201):
            
            logger.warning("SharePoint metadata upload failed: %s - %s", mr.status_code, mr.text[:300])

        logger.info("SharePoint upload OK: %s", web_url or dest_path)

        return {"webUrl": web_url, "path": dest_path, "mime": mime, "bytes": len(content)}

    except Exception:
        logger.exception("SharePoint upload failed (best-effort).")
        return None

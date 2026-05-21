import requests, json
from tenacity import retry, stop_after_attempt, wait_fixed
from ..config import settings
from ..utils.log import logger
GRAPH_URL = "https://graph.facebook.com/v19.0"
class WAError(Exception): pass
def _headers():
    return {"Authorization": f"Bearer {settings.WHATSAPP_TOKEN}", "Content-Type": "application/json"}
@retry(stop=stop_after_attempt(3), wait=wait_fixed(1))
def _post_json(path: str, payload: dict):
    url = f"{GRAPH_URL}/{path}"
    r = requests.post(url, headers=_headers(), data=json.dumps(payload), timeout=15)
    if r.status_code >= 400:
        logger.error("WA send error: %s %s", r.status_code, r.text); raise WAError(r.text)
    return r.json()
def _send(frm, tpl):
    payload = {"messaging_product":"whatsapp","to":frm, **tpl}
    return _post_json(f"{settings.PHONE_NUMBER_ID}/messages", payload)
def send_text(frm, text):
    return _send(frm, {"type":"text","text":{"preview_url":False,"body":text[:4096]}})
def send_buttons(frm, body, buttons):
    btns = [{"type":"reply","reply":{"id":b["id"],"title":b["title"][:20]}} for b in buttons[:3]]
    return _send(frm, {"type":"interactive","interactive":{"type":"button","body":{"text":body[:1024]},"action":{"buttons":btns}}})
def send_list(frm, title, body, footer, sections, button_label=None):
    clean_sections = []
    for s in sections[:10]:
        rows = []
        for r in s.get("rows", [])[:10]:
            title_txt = (r["title"] or "")[:24]
            desc_txt = ((r.get("description") or "")[:72])
            if desc_txt.strip().lower() == title_txt.strip().lower():
                desc_txt = ""
            rows.append({"id": r["id"], "title": title_txt, "description": desc_txt})
        clean_sections.append({"title": s.get("title","Options")[:24], "rows": rows})
    interactive = {"type":"list", "body":{"text":body[:1024]},
                   "action":{"button": (button_label or "Choose"), "sections":clean_sections}}
    if title:
        interactive["header"] = {"type":"text","text":title[:60]}
    if footer:
        interactive["footer"] = {"text":footer[:60]}
    return _send(frm, {"type":"interactive","interactive": interactive})

from flask import Blueprint, request, jsonify, Response, render_template
import hashlib
import hmac

from ..config import settings
from ..utils import db
from ..utils.log import logger
from ..services.wa import send_text
from ..flows.flow import on_text, on_interactive, on_location, on_media, on_unsupported_message, handle_session_timeout
from ..services.runtime_settings import get_bot_runtime_status

bp = Blueprint("webhook", __name__)

def _safe_send_runtime_message(frm: str, message: str) -> None:
    try:
        send_text(frm, message)
    except Exception:
        logger.exception("Failed to send runtime status message")

def _is_valid_signature(raw_body: bytes, signature_header: str | None) -> bool:
    if not settings.REQUIRE_APP_SECRET_VERIFY:
        return True
    if not settings.APP_SECRET:
        logger.error("APP_SECRET verification is enabled but APP_SECRET is not configured")
        return False
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(settings.APP_SECRET.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header.strip())

def _current_bot_key() -> str:
    return getattr(settings, "BOT_KEY", "disaster_whatsapp") or "disaster_whatsapp"

def _runtime_bot_status() -> str:
    return get_bot_runtime_status(_current_bot_key(), default="online")

def _try_mark_webhook_seen(msg_id: str) -> bool:
    row = db.execute(
        "INSERT INTO webhooks_seen(msg_id, received_at, processed_at, bot_key) VALUES(%s, NOW(), NULL, %s) ON CONFLICT (msg_id) DO NOTHING RETURNING 1 AS inserted",
        (msg_id, _current_bot_key()),
    ).fetchone()
    return bool(row and row.get("inserted"))

def _mark_webhook_processed(msg_id: str) -> None:
    db.execute("UPDATE webhooks_seen SET processed_at = NOW() WHERE msg_id=%s", (msg_id,))

def _clear_webhook_seen(msg_id: str) -> None:
    try:
        db.execute("DELETE FROM webhooks_seen WHERE msg_id=%s", (msg_id,))
    except Exception:
        logger.exception("Failed to clear webhook dedupe marker for %s", msg_id)

def _process_message(msg: dict) -> str:
    msg_id = msg.get("id")
    frm = msg.get("from")
    if not msg_id or not frm:
        return "ignored"

    if not _try_mark_webhook_seen(msg_id):
        return "duplicate"
    try:
        status = _runtime_bot_status()
        if status == "disabled":
            _safe_send_runtime_message(frm, "The service is currently unavailable. Please try again later.")
            return "disabled"
        if status == "maintenance":
            _safe_send_runtime_message(frm, "The service is currently under maintenance. Please try again shortly.")
            return "maintenance"

        if handle_session_timeout(frm):
            return "session-timeout"

        mtype = msg.get("type")
        if mtype == "text":
            on_text(frm, msg.get("text", {}).get("body", ""))
        elif mtype == "interactive":
            inter = msg.get("interactive", {})
            if inter.get("type") == "button_reply":
                id_ = inter.get("button_reply", {}).get("id")
                title = inter.get("button_reply", {}).get("title", "")
            else:
                id_ = inter.get("list_reply", {}).get("id")
                title = inter.get("list_reply", {}).get("title", "")
            on_interactive(frm, id_, title)
        elif mtype == "location":
            loc = msg.get("location", {})
            on_location(frm, loc.get("latitude"), loc.get("longitude"))
        elif mtype in {"image", "document"}:
            media_id = msg.get(mtype, {}).get("id")
            logger.info("WEBHOOK MEDIA: type=%s media_id=%s", mtype, media_id)
            on_media(frm, media_id, mtype)
        elif mtype in {"audio", "video", "sticker"}:
            logger.info("WEBHOOK UNSUPPORTED: type=%s", mtype)
            on_unsupported_message(frm, mtype)
        else:
            logger.info("WEBHOOK UNSUPPORTED: type=%s", mtype)
            on_unsupported_message(frm, mtype or "unknown")
        _mark_webhook_processed(msg_id)
        return "ok"
    except Exception:
        _clear_webhook_seen(msg_id)
        raise

@bp.get("/")
def health():
    return "Disaster Support WhatsApp Bot (Python) is live"

@bp.get("/privacy-policy")
@bp.get("/privacy-policy/")
def privacy_policy():
    return render_template("privacy_policy.html")

@bp.get("/data-deletion")
@bp.get("/data-deletion/")
def data_deletion():
    return render_template("data_deletion.html")

@bp.get("/webhook")
def verify():
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")
    if mode == "subscribe" and token == settings.VERIFY_TOKEN and challenge:
        return Response(challenge, status=200, mimetype="text/plain")
    return Response("Forbidden", status=403, mimetype="text/plain")

@bp.post("/webhook")
def receive():
    raw_body = request.get_data(cache=True) or b""
    if not _is_valid_signature(raw_body, request.headers.get("X-Hub-Signature-256")):
        return jsonify(status="invalid-signature"), 403

    try:
        data = request.get_json(force=True, silent=True) or {}
        messages = []
        for entry in data.get("entry") or []:
            for change in entry.get("changes") or []:
                value = change.get("value", {}) or {}
                messages.extend(value.get("messages") or [])

        if not messages:
            return jsonify(status="no-message"), 200

        results = []
        for msg in messages:
            results.append(_process_message(msg))
        return jsonify(status="ok", processed=len(messages), results=results), 200
    except Exception:
        logger.exception("Webhook handler error")
        return jsonify(status="error"), 500

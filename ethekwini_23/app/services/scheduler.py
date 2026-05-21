from apscheduler.schedulers.background import BackgroundScheduler
from datetime import datetime, timezone

from ..utils import db
from ..flows.flow import start_followup_flow, can_start_followup, cleanup_stale_sessions
from ..services.runtime_settings import get_bot_runtime_status
from ..config import settings

_scheduler = None

def _current_bot_key() -> str:
    return getattr(settings, "BOT_KEY", "disaster_whatsapp") or "disaster_whatsapp"

def _bot_is_online() -> bool:
    try:
        return get_bot_runtime_status(_current_bot_key(), default="online") == "online"
    except Exception:
        return True

def _claim_due_followups(now_dt):
    bot_key = _current_bot_key()
    return db.fetchall(
        """
        WITH due AS (
            SELECT id
            FROM followups
            WHERE status=%s
              AND due_at <= %s
              AND COALESCE(bot_key,%s)=%s
            ORDER BY due_at ASC
            LIMIT 20
            FOR UPDATE SKIP LOCKED
        )
        UPDATE followups f
        SET status=%s, updated_at=NOW()
        FROM due
        WHERE f.id = due.id
        RETURNING f.id, f.ref, f.to_number
        """,
        ("pending", now_dt, bot_key, bot_key, "dispatching"),
    )

def _dispatch_due_followups():
    cleanup_stale_sessions(limit=500)
    if not _bot_is_online():
        return

    now_dt = datetime.now(timezone.utc)
    rows = _claim_due_followups(now_dt)
    for r in rows:
        try:
            to = r["to_number"]
            if can_start_followup(to):
                start_followup_flow(to, r["ref"])
                db.execute(
                    "UPDATE followups SET status=%s, updated_at=NOW() WHERE id=%s AND COALESCE(bot_key,%s)=%s",
                    ("sent", r["id"], _current_bot_key(), _current_bot_key()),
                )
            else:
                db.execute(
                    "UPDATE followups SET status=%s, due_at = due_at + INTERVAL '2 hours', updated_at=NOW() WHERE id=%s AND COALESCE(bot_key,%s)=%s",
                    ("pending", r["id"], _current_bot_key(), _current_bot_key()),
                )
        except Exception:
            db.execute(
                "UPDATE followups SET status=%s, updated_at=NOW() WHERE id=%s AND COALESCE(bot_key,%s)=%s",
                ("pending", r["id"], _current_bot_key(), _current_bot_key()),
            )

def start_scheduler(app=None):
    global _scheduler
    if _scheduler:
        return _scheduler
    _scheduler = BackgroundScheduler(timezone="UTC")
    _scheduler.add_job(
        _dispatch_due_followups,
        "interval",
        minutes=1,
        id="followups_tick",
        max_instances=1,
        coalesce=True,
    )
    _scheduler.start()
    return _scheduler

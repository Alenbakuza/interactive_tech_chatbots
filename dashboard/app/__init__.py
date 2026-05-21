import logging

import os

from logging.handlers import RotatingFileHandler

from datetime import datetime, timezone

from zoneinfo import ZoneInfo

from flask import Flask, render_template
from werkzeug.middleware.proxy_fix import ProxyFix

from .routes.dashboard import bp as dashboard_bp

from .config import ProdConfig

def create_app():

    app = Flask(__name__, static_folder="static", template_folder="templates")
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    app.config.from_object(ProdConfig)

    

    app.config.setdefault("DATABASE_URL", app.config.get("DATABASE_URL") or os.getenv("DATABASE_URL",""))

    

    app.secret_key = app.config["SECRET_KEY"]

    

    app.register_blueprint(dashboard_bp, url_prefix="/dashboard")

    SA_TZ = ZoneInfo("Africa/Johannesburg")

    def _fmt_dt(value):

        if not value:

            return ""

        try:

            if isinstance(value, str):

                v = value.strip().replace("Z", "+00:00")

                dt = datetime.fromisoformat(v)

            else:

                dt = value

            if getattr(dt, "tzinfo", None) is None:

                dt = dt.replace(tzinfo=timezone.utc)

            return dt.astimezone(SA_TZ).strftime("%Y-%m-%d %H:%M")

        except Exception:

            return str(value)

    app.add_template_filter(_fmt_dt, name="fmt_dt")

    

    @app.context_processor

    def inject_globals():

        

        return {

            "app_env": app.config.get("ENV", "production"),
            "sql_explorer_enabled": bool(app.config.get("SQL_EXPLORER_ENABLED")),

            "now": datetime.utcnow,

        }

    

    @app.errorhandler(404)

    def not_found(error):

        return render_template("errors/404.html"), 404

    @app.errorhandler(500)

    def internal_error(error):

        

        app.logger.exception("Server error: %s", error)

        return render_template("errors/500.html"), 500

    

    if not app.debug:

        log_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "logs")

        os.makedirs(log_dir, exist_ok=True)

        file_handler = RotatingFileHandler(

            os.path.join(log_dir, "dashboard.log"), maxBytes=10240, backupCount=10

        )

        file_handler.setFormatter(

            logging.Formatter(

                "%(asctime)s %(levelname)s: %(message)s [in %(pathname)s:%(lineno)d]"

            )

        )

        file_handler.setLevel(logging.INFO)

        app.logger.addHandler(file_handler)

        app.logger.setLevel(logging.INFO)

        app.logger.info("Dashboard service started")

    return app

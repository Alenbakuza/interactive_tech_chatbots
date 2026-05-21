from flask import Flask
from werkzeug.middleware.proxy_fix import ProxyFix

from .config import settings

from .routes.webhook import bp as webhook_bp

from .utils.log import logger

def create_app():

    app = Flask(__name__)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    app.register_blueprint(webhook_bp)

    logger.info(f"App created. Environment={settings.ENV}")

    if settings.SCHEDULER_ENABLED:

        from .services.scheduler import start_scheduler

        start_scheduler(app)

    return app

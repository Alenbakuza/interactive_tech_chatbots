from app import create_app
from app.utils.log import logger
from app.config import settings

def main():
    app = create_app()
    port = settings.PORT
    logger.info(f"Serving on http://0.0.0.0:{port}")
    try:
        from waitress import serve
        serve(app, host="0.0.0.0", port=port)
    except Exception:
        if str(settings.ENV).lower() == "production":
            raise
        app.run(host="0.0.0.0", port=port)

if __name__ == "__main__":
    main()

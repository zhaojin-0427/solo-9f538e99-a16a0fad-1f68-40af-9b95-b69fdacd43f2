import os

from flask import Flask

from .db import init_db


def create_app(db_path: str | None = None) -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret-change-me")
    app.config["DATABASE"] = db_path or os.environ.get(
        "DATABASE_PATH", os.path.join(os.getcwd(), "data", "judging.db")
    )

    init_db(app)

    from . import routes

    app.register_blueprint(routes.bp)

    @app.template_filter("role_cn")
    def role_cn(role: str) -> str:
        return {"reader": "读卡员", "referee": "裁判"}.get(role, role)

    return app

import os
import secrets
from pathlib import Path

from flask import Flask

from . import db, security, services


def _instance_secret(instance_path):
    """沒有設定 MAGIC_ERP_SECRET 時，產生一次隨機密鑰並保存在 instance/ 中。"""
    path = Path(instance_path) / "secret_key"
    if not path.exists():
        path.write_text(secrets.token_hex(32), encoding="utf-8")
    return path.read_text(encoding="utf-8").strip()


def create_app(test_config=None):
    # MAGIC_ERP_INSTANCE：資料夾位置（桌面版執行檔放在 .exe 旁的 data/）
    app = Flask(__name__, instance_relative_config=True, instance_path=os.environ.get("MAGIC_ERP_INSTANCE") or None)
    app.config.from_mapping(
        DATABASE=os.environ.get("MAGIC_ERP_DB", str(Path(app.instance_path) / "magic_erp.sqlite3")),
    )
    if test_config:
        app.config.update(test_config)
    Path(app.instance_path).mkdir(parents=True, exist_ok=True)
    if not app.config.get("SECRET_KEY"):
        app.config["SECRET_KEY"] = os.environ.get("MAGIC_ERP_SECRET") or _instance_secret(app.instance_path)

    with app.app_context():
        conn = db.connect(app.config["DATABASE"])
        db.init_schema(conn)
        conn.close()

    security.init_app(app)
    app.teardown_appcontext(db.close_db)
    app.jinja_env.filters["fmt"] = services.fmt
    app.jinja_env.globals.update(
        CATEGORIES=services.CATEGORIES,
        CATEGORY_TAG=services.CATEGORY_TAG,
        ROOM_CATEGORIES=services.ROOM_CATEGORIES,
        FIXED_CATEGORIES=services.FIXED_CATEGORIES,
        SEASONS=services.SEASONS,
        USAGE_LABELS=services.USAGE_LABELS,
        MOVE_LABELS=services.MOVE_LABELS,
        PLAN_STATUS=services.PLAN_STATUS,
        SHIPMENT_STATUS=services.SHIPMENT_STATUS,
        PROCESS_STATUS=services.PROCESS_STATUS,
        PO_STATUS=services.PO_STATUS,
        ROLE_LABELS=services.ROLE_LABELS,
        extra_unit=services.extra_unit,
    )
    app.config.setdefault("MAX_CONTENT_LENGTH", 64 * 1024 * 1024)

    from . import auth, views

    app.register_blueprint(auth.bp)
    app.register_blueprint(views.bp)
    app.cli.add_command(auth.create_user_command)
    from .seed import seed_command

    app.cli.add_command(seed_command)
    return app

import sqlite3
from pathlib import Path

from flask import current_app, g

SCHEMA = Path(__file__).with_name("schema.sql")
SCHEMA_VERSION = 5


# 舊資料庫升級時補上的欄位（新資料庫由 schema.sql 直接建立）
ADDED_COLUMNS = [
    ("users", "active", "INTEGER NOT NULL DEFAULT 1"),                # v3
    ("materials", "supplier", "TEXT NOT NULL DEFAULT ''"),            # v4
    ("plans", "purchase_lead", "INTEGER NOT NULL DEFAULT 14"),
    ("plans", "process_lead", "INTEGER NOT NULL DEFAULT 7"),
    ("plans", "ship_lead", "INTEGER NOT NULL DEFAULT 3"),
    ("plan_lessons", "class_date", "TEXT"),
    ("purchase_orders", "plan_id", "INTEGER REFERENCES plans(id)"),  # v5：採購單／加工單歸屬備料計畫
    ("process_orders", "plan_id", "INTEGER REFERENCES plans(id)"),
]


def connect(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def get_db():
    if "db" not in g:
        g.db = connect(current_app.config["DATABASE"])
    return g.db


def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_schema(conn):
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    has_tables = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'").fetchone()[0]
    if has_tables and version < 2:
        raise RuntimeError(
            "資料庫為舊版結構（第一版試作），與目前版本不相容。"
            "請刪除或改名資料庫檔案後重新啟動，再用「匯入 Excel」重新建立資料。"
        )
    if has_tables:
        for table, column, ddl in ADDED_COLUMNS:
            columns = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
            if columns and column not in columns:  # 資料表尚不存在時由 schema.sql 直接建立（含新欄位）
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
    conn.executescript(SCHEMA.read_text(encoding="utf-8"))
    # v5：取消「倉儲」角色，併入「行政」
    conn.execute("UPDATE users SET role = 'office' WHERE role = 'warehouse'")
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()

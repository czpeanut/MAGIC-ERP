"""範例資料：flask --app magic_erp seed

以程式產生一份「材料總表」格式的範例活頁簿，再透過匯入功能建立資料，
因此範例資料與實際匯入走同一條路徑。
"""

import io

import click
import openpyxl

from . import importer, services as svc
from .auth import create_user
from .db import get_db

USERS = [
    ("admin", "系統管理員", "admin"),
    ("designer", "課程設計", "designer"),
    ("warehouse", "倉儲人員", "warehouse"),
    ("site", "教室人員", "site"),
    ("office", "行政人員", "office"),
]

HEADER = ["實驗名稱", "材料項目", "材料分類", "幾人一組", "單組數量", "單班數量", "產物\n計數單位", "多備數量", "多備單位",
          "是否需加工", "原料名稱", "原料數量\n/每1單位產物", "原料\n計數單位", "加工標題", "加工方法", "備料標題",
          "課前備料", "課後處理", "備註", "採購備註"]

# 實驗, 品名, 分類, D, E, F, 單位, H, 加工, 原料, L, 原料單位, 加工標題, 加工方法
SAMPLE = {
    "1-1": [
        ("紙杯火箭", "紙杯_7oz", "課程_耗材", 1, 2, 0, "個", 10, "X"),
        ("紙杯火箭", "橡皮筋_18#", "課程_耗材", 1, 2, 0, "條", 20, "X"),
        ("紙杯火箭", "彩色貼紙（已裁切）", "課程_耗材", 1, 1, 0, "張", 10, "O", "彩色貼紙_A4", 1 / 8, "張", "裁切貼紙", "每張 A4 裁成 8 小張"),
        ("紙杯火箭", "剪刀", "教室_設備暨物品", 1, 1, 0, "把", 2, "X"),
        ("示範-紙杯火箭", "火箭示範組", "課程_非耗材", 0, 0, 1, "組", 0, "O", "紙杯_7oz", 2, "個", "製作火箭示範組", "組裝兩個紙杯與橡皮筋"),
        ("示範-紙杯火箭", "火箭示範組", "課程_非耗材", 0, 0, 1, "組", 0, "O", "橡皮筋_18#", 2, "條", "製作火箭示範組", "組裝兩個紙杯與橡皮筋"),
        ("禮物", "彈力球", "課程_耗材", 1, 1, 0, "顆", 5, "X"),
        ("學習單", "學習單_1-1", "課程_耗材", 1, 1, 0, "張", 5, "X"),
    ],
    "1-2": [
        ("色水實驗", "量杯_500mL", "教室_共用器材", 4, 1, 0, "個", 2, "X"),
        ("色水實驗", "色素水_藍色", "課程_耗材", 1, 20, 0, "毫升", 20, "O", "色素粉_藍色", 0.01, "公克", "調配藍色色素水", "每 1 公克色素粉加水 100 毫升"),
        ("示範-色水實驗", "色素水_藍色", "課程_耗材", 0, 0, 50, "毫升", 1, "O", "色素粉_藍色", 0.01, "公克", "調配藍色色素水", "每 1 公克色素粉加水 100 毫升"),
        ("色水實驗", "滴管", "課程_非耗材", 1, 1, 0, "支", 2, "X"),
        ("色水實驗", "剪刀", "教室_設備暨物品", 2, 1, 0, "把", 1, "X"),
        ("禮物-常態", "彈力球", "課程_耗材", 1, 1, 0, "顆", 5, "X"),
        ("禮物-營隊", "營隊徽章", "課程_耗材", 1, 1, 0, "個", 5, "X"),
    ],
}


def sample_workbook(code):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "總表 ver.2"
    ws["A2"], ws["A3"] = "站-堂（課號）", code
    for c, h in enumerate(HEADER, start=1):
        ws.cell(10, c, h)
    for r, row in enumerate(SAMPLE[code], start=11):
        exp, name, cat, d, e, f, unit, h, j, *proc = row
        values = [exp, name, cat, d, e, f, unit, h, None, j]
        if proc:
            raw, ratio, raw_unit, title, method = proc
            values += [raw, ratio, raw_unit, title, method]
        for c, v in enumerate(values, start=1):
            ws.cell(r, c, v)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


@click.command("seed")
def seed_command():
    """建立範例資料（僅在資料庫為空時）。"""
    conn = get_db()
    if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]:
        click.echo("資料庫已有資料，略過。")
        return
    seed(conn)
    conn.commit()
    click.echo("已建立範例資料，所有帳號密碼皆為 1234：" + ", ".join(u[0] for u in USERS))


def seed(conn):
    for username, name, role in USERS:
        create_user(conn, username, name, role, "1234")
    uid = {r["username"]: r["id"] for r in conn.execute("SELECT id, username FROM users")}
    for code in SAMPLE:
        importer.import_parsed(conn, importer.read_workbook(sample_workbook(code), f"材料總表_{code}.xlsx"), uid["designer"])

    room = conn.execute("INSERT INTO classrooms (name, location) VALUES ('台北教室', '台北')").lastrowid
    plan = conn.execute(
        """INSERT INTO plans (name, year, season, classroom_id, room_count, capacity, class_count, total_students,
           teacher_count, categories, status, created_by)
           VALUES ('2027 春季班 台北', 2027, '春季班', ?, 2, 20, 4, 72, 2, ?, 'active', ?)""",
        (room, ",".join(svc.CATEGORIES), uid["office"]),
    ).lastrowid
    for lesson in conn.execute("SELECT id FROM lessons ORDER BY code").fetchall():
        conn.execute("INSERT INTO plan_lessons (plan_id, lesson_id) VALUES (?, ?)", (plan, lesson["id"]))

    stock = {"紙杯_7oz": 100, "橡皮筋_18#": 300, "彩色貼紙_A4": 5, "剪刀": 30, "彈力球": 40,
             "量杯_500mL": 6, "色素粉_藍色": 50, "滴管": 20}
    for name, qty in stock.items():
        mid = conn.execute("SELECT id FROM materials WHERE name = ?", (name,)).fetchone()["id"]
        svc.record_move(conn, mid, qty, "adjust", note="期初庫存", user_id=uid["warehouse"])
    conn.execute("UPDATE materials SET safety_stock = 50 WHERE name = '橡皮筋_18#'")

    for name, qty in [("量杯_500mL", 10), ("剪刀", 20)]:
        mid = conn.execute("SELECT id FROM materials WHERE name = ?", (name,)).fetchone()["id"]
        conn.execute("INSERT INTO classroom_equipment (classroom_id, material_id, standard_qty) VALUES (?, ?, ?)",
                     (room, mid, qty))

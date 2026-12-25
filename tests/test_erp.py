import io
import re

import openpyxl
import pytest

from magic_erp import create_app, importer, services as svc
from magic_erp.db import get_db
from magic_erp.seed import HEADER, seed


@pytest.fixture
def app(tmp_path):
    app = create_app({"TESTING": True, "CSRF_ENABLED": False, "DATABASE": str(tmp_path / "test.sqlite3")})
    with app.app_context():
        seed(get_db())
        get_db().commit()
    return app


@pytest.fixture
def conn(app):
    with app.app_context():
        yield get_db()


def mid(conn, name):
    return conn.execute("SELECT id FROM materials WHERE name = ?", (name,)).fetchone()["id"]


def lid(conn, code):
    return conn.execute("SELECT id FROM lessons WHERE code = ?", (code,)).fetchone()["id"]


def plan(conn):
    return conn.execute("SELECT * FROM plans").fetchone()


def demand_map(conn, code):
    rows, errors = svc.lesson_demand(conn, plan(conn), lid(conn, code))
    assert not errors
    return {(r["name"], r["category"]): r["qty"] for r in rows}


def report_map(conn, pid=None):
    req = svc.plan_requirements(conn, pid or plan(conn)["id"])
    return {r["material"]["name"]: r for r in req["purchase"]}


def confirm_room(conn, shorts=None):
    """教室端全部打勾（或依 shorts 回報缺少）。"""
    p = plan(conn)
    shorts = shorts or {}
    keys = {(i["material_id"], i["category"]) for i in svc.room_needs(conn, p)}
    named = {(mid(conn, n), c): q for (n, c), q in shorts.items()}
    svc.save_room_check(conn, p, keys - set(named), named, {}, 1)


def workbook(code, rows, extra_sheets=None):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "總表 ver.2"
    ws["A3"] = code
    for c, h in enumerate(HEADER, start=1):
        ws.cell(10, c, h)
    for r, values in enumerate(rows, start=11):
        for c, v in enumerate(values, start=1):
            ws.cell(r, c, v)
    if extra_sheets:
        extra_sheets(wb)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def do_import(conn, buf, name="test.xlsm", **kw):
    return importer.import_parsed(conn, importer.read_workbook(buf, name), **kw)


# 公式（與 Excel 巨集相同）---------------------------------------------------

P = {"capacity": 20, "room_count": 2, "class_count": 4, "total_students": 72, "teacher_count": 2}


def line(cat, d, e, f, h):
    return {"category": cat, "group_size": d, "per_group": e, "per_class": f, "extra": h}


def test_line_qty_formulas():
    assert svc.line_qty(line("教室_設備暨物品", 2, 1, 0, 1), P) == (21, None)        # 1/2×20×2+1
    assert svc.line_qty(line("課程_非耗材", 0, 0, 3, 1), P) == (7, None)              # 3×2+1
    assert svc.line_qty(line("課程_耗材", 1, 2, 0, 10), P)[0] == pytest.approx(162.8)  # 2×(72+2)×1.1
    assert svc.line_qty(line("生鮮", 0, 0, 50, 1), P) == (350, None)                  # 50×(4+2+1)
    assert svc.line_qty(line("課程_耗材", 0, 1, 0, 0), P)[1]                          # 幾人一組=0 無法計算
    assert svc.ceil(0.1 * 30) == 3 and svc.ceil(2.00001) == 3 and svc.ceil(2.0000001) == 2  # 同 Excel 先 Round(x, 6)


def test_season_gift_filter():
    assert svc.usage_from_experiment("禮物-常態") == "gift_regular"
    assert svc.usage_from_experiment("示範-紙杯火箭") == "demo"
    assert svc.usage_included("gift_regular", "春季班") and not svc.usage_included("gift_regular", "夏令營")
    assert svc.usage_included("gift_camp", "冬令營") and not svc.usage_included("gift_camp", "秋季班")
    assert svc.usage_included("gift_camp", "") and svc.usage_included("gift", "夏令營")


def test_lesson_demand_matches_excel(conn):
    assert demand_map(conn, "1-1") == {
        ("紙杯_7oz", "課程_耗材"): 163, ("橡皮筋_18#", "課程_耗材"): 178, ("彩色貼紙（已裁切）", "課程_耗材"): 82,
        ("剪刀", "教室_設備暨物品"): 42, ("火箭示範組", "課程_非耗材"): 2, ("彈力球", "課程_耗材"): 78,
        ("學習單_1-1", "課程_耗材"): 78,
    }
    d = demand_map(conn, "1-2")
    # 同加工標題的上課用 1776 + 示範用 350 都要算（Excel 會因加工標題去重而漏掉示範用）
    assert d[("色素水_藍色", "課程_耗材")] == 2126
    assert d[("彈力球", "課程_耗材")] == 78           # 春季班納入禮物-常態
    assert ("營隊徽章", "課程_耗材") not in d          # 排除禮物-營隊


def test_purchase_report(conn):
    r = report_map(conn)
    assert "剪刀" not in r and "量杯_500mL" not in r                          # 教室端器材未經教室確認不列入
    assert r["彈力球"]["need"] == 156 and r["彈力球"]["to_buy"] == 156          # 預設不扣餘料（餘料 40 僅參考）
    assert r["彈力球"]["on_hand"] == 40
    assert r["色素粉_藍色"]["derived"] == 22 and r["色素粉_藍色"]["to_buy"] == 22   # 加工原料列入採購
    assert r["色素粉_藍色"]["derived_from"] == [{"name": "色素水_藍色", "qty": 22}]
    assert r["紙杯_7oz"]["direct"] == 163 and r["紙杯_7oz"]["derived"] == 4 and r["紙杯_7oz"]["to_buy"] == 167
    assert r["彩色貼紙_A4"]["derived"] == 11
    proc = {x["material"]["name"]: x for x in svc.plan_requirements(conn, plan(conn)["id"])["process"]}
    assert proc["色素水_藍色"]["qty"] == 2126 and proc["火箭示範組"]["to_create"] == 2
    # 教室確認：剪刀已備妥、量杯缺 3 → 只有量杯 3 進採購
    confirm_room(conn, {("量杯_500mL", "教室_共用器材"): 3})
    r = report_map(conn)
    assert "剪刀" not in r and r["量杯_500mL"]["to_buy"] == 3
    assert not svc.plan_requirements(conn, plan(conn)["id"])["errors"]


def test_plan_deductions(conn):
    pid = plan(conn)["id"]
    ball, water = mid(conn, "彈力球"), mid(conn, "色素水_藍色")
    svc.set_plan_deductions(conn, pid, {ball: 40, water: 126}, 1)
    r = report_map(conn)
    assert r["彈力球"]["deduct"] == 40 and r["彈力球"]["to_buy"] == 116
    assert svc.stock_on_hand(conn, ball) == 0                                 # 記一筆「備料取用」
    assert r["色素粉_藍色"]["derived"] == 20                                   # 加工品扣 126 → 2000 毫升 → 原料 20
    svc.set_plan_deductions(conn, pid, {ball: 10}, 1)                          # 改小：差額放回餘料
    assert svc.stock_on_hand(conn, ball) == 30 and report_map(conn)["彈力球"]["to_buy"] == 146
    moves = conn.execute("SELECT type, qty FROM stock_moves WHERE material_id = ? AND type = 'plan_use'", (ball,)).fetchall()
    assert [m["qty"] for m in moves] == [-40, 30]


def test_shipment_flow_and_reuse(conn):
    p = plan(conn)
    confirm_room(conn, {("剪刀", "教室_設備暨物品"): 5})
    s1 = svc.create_shipment(conn, p["id"], lid(conn, "1-1"))
    lines = {l["material_id"]: l for l in conn.execute("SELECT * FROM shipment_lines WHERE shipment_id = ?", (s1,))}
    assert lines[mid(conn, "剪刀")]["planned_qty"] == 5 and "教室回報缺少" in lines[mid(conn, "剪刀")]["remark"]
    before = svc.stock_on_hand(conn, mid(conn, "彈力球"))
    svc.ship_shipment(conn, s1)                                               # 不需要、也不扣餘料
    assert svc.stock_on_hand(conn, mid(conn, "彈力球")) == before
    svc.receive_shipment(conn, s1, [lines[mid(conn, "剪刀")]["id"]])
    assert conn.execute("SELECT status FROM shipments WHERE id = ?", (s1,)).fetchone()[0] == "received"
    # 教室缺少的剪刀只出一次；量杯已備妥不出
    s2 = svc.create_shipment(conn, p["id"], lid(conn, "1-2"))
    names = {r["name"] for r in conn.execute(
        "SELECT m.name FROM shipment_lines sl JOIN materials m ON m.id = sl.material_id WHERE shipment_id = ?", (s2,))}
    assert "剪刀" not in names and "量杯_500mL" not in names and "滴管" in names


def test_process_multi_raw_and_self_input(conn):
    pid = plan(conn)["id"]
    rid = conn.execute("SELECT id FROM recipes WHERE title = '製作火箭示範組'").fetchone()["id"]
    oid = svc.create_process_order(conn, rid, 2, plan_id=pid)
    proc = {x["material"]["name"]: x for x in svc.plan_requirements(conn, pid)["process"]}
    assert proc["火箭示範組"]["created"] == 2 and proc["火箭示範組"]["to_create"] == 0
    cups = svc.stock_on_hand(conn, mid(conn, "紙杯_7oz"))
    assert svc.complete_process(conn, [oid], 1) == 1
    assert svc.stock_on_hand(conn, mid(conn, "紙杯_7oz")) == cups            # 加工不動餘料
    assert conn.execute("SELECT status FROM process_orders WHERE id = ?", (oid,)).fetchone()[0] == "done"
    with pytest.raises(svc.BusinessError, match="都已完成"):                   # 重複完成不重算
        svc.complete_process(conn, [oid], 1)
    svc.reopen_process(conn, oid)
    assert conn.execute("SELECT status FROM process_orders WHERE id = ?", (oid,)).fetchone()[0] == "todo"

    rep = do_import(conn, workbook("9-1", [
        ("材料", "月相材料包", "課程_非耗材", 1, 1, 0, "組", 2, None, "O", "厚夾鏈袋", 1, "個", "檢查分裝", "檢查缺件"),
        ("材料", "月相材料包", "課程_非耗材", 1, 1, 0, "組", 2, None, "O", "月相材料包", 1, "組", "檢查分裝", "檢查缺件"),
    ]))
    assert any("採購後再加工" in w for w in rep["warnings"])
    rc = conn.execute("SELECT * FROM recipes WHERE title = '檢查分裝'").fetchone()
    assert rc["self_input"] == 1 and len(svc.recipe_inputs(conn, rc["id"])) == 1
    conn.execute("INSERT INTO plan_lessons (plan_id, lesson_id) VALUES (?, ?)", (pid, lid(conn, "9-1")))
    r = report_map(conn)
    assert r["月相材料包"]["to_buy"] > 0 and r["厚夾鏈袋"]["derived"] == r["月相材料包"]["need"]   # 分裝品也要採購


def test_bulk_complete_and_close_plan(conn):
    pid = plan(conn)["id"]
    ids = [svc.create_process_order(conn, rc["id"], 1, plan_id=pid)
           for rc in conn.execute("SELECT id FROM recipes ORDER BY id").fetchall()]
    assert svc.complete_process(conn, ids[:2], 1) == 2
    sid = svc.create_shipment(conn, pid, lid(conn, "1-1"))
    shipped = svc.create_shipment(conn, pid, lid(conn, "1-2"))
    svc.ship_shipment(conn, shipped)
    svc.close_plan(conn, pid)
    assert conn.execute("SELECT status FROM plans WHERE id = ?", (pid,)).fetchone()[0] == "closed"
    assert not conn.execute("SELECT 1 FROM shipments WHERE id = ?", (sid,)).fetchone()     # 未出貨的移除
    assert conn.execute("SELECT 1 FROM shipments WHERE id = ?", (shipped,)).fetchone()     # 已出貨保留紀錄
    assert {r[0] for r in conn.execute("SELECT status FROM process_orders")} == {"done"}


def test_import_rules(conn):
    rows = [
        ("實驗A", "色素水", "課程_耗材", 1, 0.1, 0, "毫升", 20, None, "O", "色素粉", 0.01, "公克", "調色", "加水"),
        ("實驗A", "色素水", "課程_耗材", 1, 0.1, 0, "毫升", 20, None, "O", "滴瓶", 0.02, "個", "調色", "加水"),
        ("示範-實驗A", "色素水", "課程_耗材", 0, 0, 1, "毫升", 1, None, "O", "色素粉", 0.01, "公克", "調色", "加水"),
        ("示範-實驗A", "色素水", "課程_耗材", 0, 0, 1, "毫升", 1, None, "O", "滴瓶", 0.02, "個", "調色", "加水"),
        ("實驗A", "剪刀", "教室_設備暨物品", 1, 1, 0, "支", 0, None, "X"),
        ("實驗A", "拍照用 LED燈", "教室_共用器材", 0, 0, 1, "個", 0, None, "X"),
        ("實驗A", "拍照用LED燈", "教室_共用器材", 0, 0, 1, "個", 0, None, "X"),
        ("實驗A", "神秘物品", "不明分類", 1, 1, 0, "個", 0, None, "X"),
        ("實驗A", "無法計算", "課程_耗材", 0, 1, 0, "個", 0, None, "X"),
    ]
    rep = do_import(conn, workbook("8-1", rows))
    assert rep["lines"] == 6  # 色素水 4 列 → 上課、示範 2 列（共用 1 個配方）
    rc = conn.execute("SELECT id FROM recipes WHERE title = '調色'").fetchone()["id"]
    assert {i["name"] for i in svc.recipe_inputs(conn, rc)} == {"色素粉", "滴瓶"}
    text = " ".join(rep["warnings"] + rep["errors"])
    assert "不是 6 種分類" in text and "疑似同物異名" in text and "無法計算" in text
    assert "單位為「支」" in text  # 剪刀主檔單位為「把」
    # 重新匯入會取代該站-堂的總表列
    rep = do_import(conn, workbook("8-1", rows[4:5]))
    assert conn.execute("SELECT COUNT(*) FROM bom_lines WHERE lesson_id = ?", (lid(conn, "8-1"),)).fetchone()[0] == 1


def test_import_missing_code_uses_filename(conn):
    rep = do_import(conn, workbook(None, [("x", "鉛筆", "課程_耗材", 1, 1, 0, "支", 0, None, "X")]), "材料總表_7-4_20261116.xlsm")
    assert rep["lesson"] == "7-4" and rep["warnings"]
    rep = do_import(conn, workbook(None, []), "random.xlsx")
    assert rep["errors"]


def test_import_params_and_stock(conn):
    def extra(wb):
        info = wb.create_sheet("教室備料資訊")
        for r, (k, v) in enumerate([("開設年度", 2027), ("開設季度", "夏令營"), ("開設教室", "新竹教室"),
                                    ("資料建檔日期", None), ("材料份數計算", None), ("開設教室總數", 1),
                                    ("單班容納人數", 16), ("開設班/梯數", 2), ("上課總人數", 30), ("備課講師人數", 1)], start=1):
            info.cell(r, 1, k)
            info.cell(r, 2, v)
        info["D6"], info["E6"] = True, "課程_耗材"
        info["D7"], info["E7"] = False, "生鮮"
        st = wb.create_sheet("一點_庫存表")
        st["A6"], st["B6"] = "鉛筆", 12
    rep = do_import(conn, workbook("6-1", [("x", "鉛筆", "課程_耗材", 1, 1, 0, "支", 0, None, "X")], extra), create_plan=True)
    p = conn.execute("SELECT * FROM plans WHERE id = ?", (rep["plan_id"],)).fetchone()
    assert p["season"] == "夏令營" and p["capacity"] == 16 and p["categories"] == "課程_耗材"
    st_id, _ = importer.stock_counts_to_stocktake(conn, [rep])
    svc.post_stocktake(conn, st_id)
    assert svc.stock_on_hand(conn, mid(conn, "鉛筆")) == 12


def test_stocktake_plan_scope_includes_raw(conn):
    ids = svc.lesson_materials(conn, [lid(conn, "1-1")])
    assert mid(conn, "彩色貼紙_A4") in ids and mid(conn, "色素粉_藍色") not in ids


def test_prep_sheet(conn):
    rows, errors = svc.prep_sheet(conn, lid(conn, "1-2"), 18, "春季班")
    got = {(r["name"], r["qty"]) for r in rows}
    assert ("色素水_藍色", 360) in got and ("色素水_藍色", 50) in got and ("量杯_500mL", 5) in got
    assert not any(r["name"] == "營隊徽章" for r in rows)


# 網頁 ---------------------------------------------------------------------

def login(client, username):
    client.post("/login", data={"username": username, "password": "1234"})


PAGES = ["/", "/import", "/lessons", "/lessons/1", "/lessons/1/prep?students=20", "/lessons/1/prep?students=20&print=1",
         "/lessons/1/export", "/recipes", "/recipes/1", "/materials", "/materials/1", "/plans", "/plans/1",
         "/plans/1?lesson=1", "/purchase", "/purchase?format=xlsx", "/purchase-orders", "/process", "/shipments",
         "/stock", "/stocktakes", "/classrooms", "/classrooms/1", "/room-checks", "/room-checks/1", "/prep", "/health"]
# 各角色可進入的頁面（管理員全部可用）
ROLE_PAGES = {
    "designer": ("/", "/import", "/lessons", "/recipes", "/materials", "/prep", "/health"),
    "office": ("/", "/materials", "/plans", "/purchase", "/process", "/shipments", "/stock", "/stocktakes",
               "/classrooms", "/room-checks", "/prep"),
    "site": ("/", "/shipments", "/classrooms", "/room-checks", "/prep"),
}


def allowed(user, page):
    if user == "admin":
        return True
    path = page.split("?")[0]
    if path.startswith("/lessons/1/prep"):
        return user in ("designer", "office", "site")
    return any(path == p or (p != "/" and path.startswith(p + "/")) or (p == "/purchase" and path.startswith("/purchase"))
               for p in ROLE_PAGES[user])


@pytest.mark.parametrize("user", ["admin", "designer", "office", "site"])
def test_pages_render(app, user):
    client = app.test_client()
    login(client, user)
    for page in PAGES:
        expected = 200 if allowed(user, page) else 403
        assert client.get(page).status_code == expected, page


def test_permissions(app):
    client = app.test_client()
    assert client.get("/stock").status_code == 302
    login(client, "site")
    assert client.post("/stock", data={"material_id": 1, "qty": 5}).status_code == 403
    assert client.get("/import").status_code == 403
    assert client.get("/users").status_code == 403
    assert client.get("/purchase").status_code == 403
    login(client, "office")
    assert client.post("/materials/1", data={"name": "x"}).status_code == 403       # 行政只能看材料
    assert client.post("/room-checks/1", data={}).status_code == 403              # 教室器材由教室端確認
    assert client.get("/lessons").status_code == 403
    login(client, "designer")
    assert client.get("/plans").status_code == 403
    page = client.get("/").get_data(as_text=True)
    assert "加工配方" in page and "備料計畫</a>" not in page


def test_web_import_dry_run_and_commit(app):
    client = app.test_client()
    login(client, "designer")
    data = lambda: {"files": (workbook("5-1", [("x", "新材料", "課程_耗材", 1, 1, 0, "個", 0, None, "X")]), "a.xlsm"),
                    "dry_run": "1"}
    page = client.post("/import", data=data(), content_type="multipart/form-data").get_data(as_text=True)
    assert "試匯入結果" in page
    with app.app_context():
        assert not get_db().execute("SELECT 1 FROM lessons WHERE code = '5-1'").fetchone()
    d = data()
    d.pop("dry_run")
    assert "匯入完成" in client.post("/import", data=d, content_type="multipart/form-data").get_data(as_text=True)
    with app.app_context():
        assert get_db().execute("SELECT 1 FROM lessons WHERE code = '5-1'").fetchone()


def test_export_roundtrip(app):
    client = app.test_client()
    login(client, "designer")
    with app.app_context():
        conn = get_db()
        before = demand_map(conn, "1-2")
        lesson_id = lid(conn, "1-2")
    data = client.get(f"/lessons/{lesson_id}/export").data
    with app.app_context():
        conn = get_db()
        conn.execute("DELETE FROM bom_lines WHERE lesson_id = ?", (lesson_id,))
        do_import(conn, io.BytesIO(data), "export.xlsx")
        assert demand_map(conn, "1-2") == before


def test_web_shipment_flow(app):
    client = app.test_client()
    login(client, "office")
    with app.app_context():
        conn = get_db()
        pid, lesson_id = plan(conn)["id"], lid(conn, "1-2")
    resp = client.post(f"/plans/{pid}/lessons/{lesson_id}/shipment")
    sid = int(resp.headers["Location"].rstrip("/").split("/")[-1])
    login(client, "site")
    assert client.get(f"/shipments/{sid}").status_code == 403                    # 教室看不到未出貨的
    login(client, "office")
    assert "清點完成，出貨" in client.get(f"/shipments/{sid}").get_data(as_text=True)
    client.post(f"/shipments/{sid}/ship", data={})
    login(client, "site")
    page = client.get(f"/shipments/{sid}").get_data(as_text=True)
    assert "確認簽收" in page and "主管簽核" not in page
    client.post(f"/shipments/{sid}/receive", data={})
    assert "教室已簽收" in client.get(f"/shipments/{sid}").get_data(as_text=True)
    assert client.get(f"/shipments/{sid}/print").status_code == 200


def test_web_room_check(app):
    client = app.test_client()
    login(client, "site")
    with app.app_context():
        conn = get_db()
        scissors, cup = mid(conn, "剪刀"), mid(conn, "量杯_500mL")
    assert "待確認" in client.get("/room-checks").get_data(as_text=True)
    client.post("/room-checks/1", data={f"ready_{scissors}_0": "1", f"short_{cup}_1": "2", f"note_{cup}_1": "破 2 個"})
    assert "已確認" in client.get("/room-checks/1").get_data(as_text=True)
    with app.app_context():
        r = report_map(get_db())
        assert r["量杯_500mL"]["to_buy"] == 2 and "剪刀" not in r


def test_material_merge(app):
    client = app.test_client()
    login(client, "designer")
    with app.app_context():
        conn = get_db()
        do_import(conn, workbook("4-1", [("x", "拍照用 LED燈", "教室_共用器材", 0, 0, 1, "個", 0, None, "X"),
                                          ("y", "拍照用LED燈", "教室_共用器材", 0, 0, 2, "個", 0, None, "X")]))
        conn.commit()
        a, b = mid(conn, "拍照用 LED燈"), mid(conn, "拍照用LED燈")
    client.post(f"/materials/{b}/merge", data={"target_id": a})
    with app.app_context():
        conn = get_db()
        assert not conn.execute("SELECT 1 FROM materials WHERE id = ?", (b,)).fetchone()
        assert conn.execute("SELECT COUNT(*) FROM bom_lines WHERE material_id = ?", (a,)).fetchone()[0] == 2


# 安全 ---------------------------------------------------------------------

def csrf_from(page):
    import re
    return re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)


def test_csrf_required(app):
    app.config["CSRF_ENABLED"] = True
    client = app.test_client()
    page = client.get("/login").get_data(as_text=True)
    assert client.post("/login", data={"username": "office", "password": "1234"}).status_code == 400
    token = csrf_from(page)
    assert client.post("/login", data={"username": "office", "password": "1234", "csrf_token": token}).status_code == 302
    assert client.post("/stock", data={"type": "return", "material_id": 1, "qty": 5}).status_code == 400
    token = csrf_from(client.get("/stock").get_data(as_text=True))
    resp = client.post("/stock", data={"type": "return", "material_id": 1, "qty": 5, "csrf_token": token})
    assert resp.status_code == 302
    assert client.get("/").headers["X-Frame-Options"] == "DENY"


def test_login_lockout_and_redirect(app):
    client = app.test_client()
    for _ in range(5):
        client.post("/login", data={"username": "office", "password": "wrong"})
    assert client.post("/login", data={"username": "office", "password": "1234"}).status_code == 429
    resp = client.post("/login?next=//evil.example", data={"username": "site", "password": "1234"})
    assert resp.headers["Location"] == "/"


def test_password_and_deactivate(app):
    client = app.test_client()
    login(client, "designer")
    client.post("/account/password", data={"old_password": "1234", "new_password": "12345678", "confirm_password": "12345678"})
    client.post("/account/password", data={"old_password": "1234", "new_password": "newpass99", "confirm_password": "newpass99"})
    client.get("/logout")
    assert client.post("/login", data={"username": "designer", "password": "newpass99"}).status_code == 302

    admin = app.test_client()
    login(admin, "admin")
    with app.app_context():
        uid = get_db().execute("SELECT id FROM users WHERE username = 'designer'").fetchone()["id"]
        me = get_db().execute("SELECT id FROM users WHERE username = 'admin'").fetchone()["id"]
    admin.post(f"/users/{uid}", data={"action": "save", "display_name": "x", "role": "designer", "active": "0"})
    assert client.get("/lessons").status_code == 302          # 已登入的工作階段立即失效
    assert client.post("/login", data={"username": "designer", "password": "newpass99"}).status_code == 200
    admin.post(f"/users/{me}", data={"action": "save", "display_name": "a", "role": "admin", "active": "0"})
    with app.app_context():
        assert get_db().execute("SELECT active FROM users WHERE id = ?", (me,)).fetchone()[0] == 1
    admin.post(f"/users/{uid}", data={"action": "reset", "password": "short"})
    admin.post(f"/users/{uid}", data={"action": "reset", "password": "resetpass1"})
    admin.post(f"/users/{uid}", data={"action": "save", "display_name": "x", "role": "designer", "active": "1"})
    assert client.post("/login", data={"username": "designer", "password": "resetpass1"}).status_code == 302


def test_migrates_v2_database(tmp_path):
    import sqlite3
    from magic_erp.db import SCHEMA
    path = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA.read_text(encoding="utf-8").replace(",\n    active        INTEGER NOT NULL DEFAULT 1", ""))
    # 模擬第二版：還沒有採購單、計畫扣除、教室確認等資料表，加工單也沒有 plan_id
    for table in ("purchase_order_lines", "purchase_orders", "plan_deductions", "room_check_lines", "room_checks"):
        conn.execute(f"DROP TABLE {table}")
    conn.execute("ALTER TABLE process_orders DROP COLUMN plan_id")
    conn.execute("INSERT INTO users (username, display_name, role, password_hash) VALUES ('a', 'a', 'admin', 'x')")
    conn.execute("INSERT INTO users (username, display_name, role, password_hash) VALUES ('w', 'w', 'warehouse', 'x')")
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    conn.close()
    create_app({"DATABASE": str(path)})
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT active FROM users").fetchone()[0] == 1
    assert conn.execute("SELECT role FROM users WHERE username = 'w'").fetchone()[0] == "office"   # 倉儲併入行政
    assert any(r[1] == "plan_id" for r in conn.execute("PRAGMA table_info(process_orders)"))
    assert any(r[1] == "plan_id" for r in conn.execute("PRAGMA table_info(purchase_orders)"))


# 輸入輔助（聯想、常用值、加工建議、試算、別名與單位換算）-------------------

def test_search_materials_fuzzy(conn):
    names = lambda q: [r["name"] for r in svc.search_materials(conn, q)]
    assert names("量杯")[0] == "量杯_500mL"
    assert names("紙杯 7OZ")[0] == "紙杯_7oz"          # 全半形、大小寫、空白、底線都忽略
    assert names(conn.execute("SELECT code FROM materials WHERE name = '剪刀'").fetchone()[0])[0] == "剪刀"   # 料號
    svc.add_alias(conn, "剪子", mid(conn, "剪刀"))
    hit = svc.search_materials(conn, "剪子")[0]
    assert hit["name"] == "剪刀" and hit["via"] == "剪子" and hit["exact"]
    assert svc.find_material(conn, "剪 子")["name"] == "剪刀"
    assert names("色素") and names("完全不相干的字") == []


def test_material_profile_and_process_suggestion(conn):
    p = svc.material_profile(conn, mid(conn, "剪刀"))
    assert p["top_category"] == "教室_設備暨物品" and p["lessons"] == ["1-1", "1-2"]
    assert p["typical"]["group_size"] in (1, 2)
    p = svc.material_profile(conn, mid(conn, "色素水_藍色"))
    assert p["recipes"][0]["title"] == "調配藍色色素水" and "色素粉_藍色" in p["recipes"][0]["inputs"]
    m, _ = svc.get_or_create_material(conn, "毛根_紅色（已裁切）", "段")
    svc.get_or_create_material(conn, "毛根 紅色", "支")
    sg = svc.process_suggestion(conn, m)
    assert sg["raw_name"] == "毛根 紅色" and sg["title"] == "裁切毛根 紅色" and sg["raw_unit"] == "支"
    m2, _ = svc.get_or_create_material(conn, "吸管（已打孔+剪裁）", "段")
    assert svc.process_suggestion(conn, m2)["title"] == "打孔剪裁吸管"
    assert svc.process_suggestion(conn, svc.find_material(conn, "彩色貼紙（已裁切）")) is None  # 已有配方


def test_explain_qty():
    qty, rounded, text, err = svc.explain_qty(line("教室_設備暨物品", 2, 1, 0, 1), P)
    assert (qty, rounded, err) == (21, 21, None) and "÷ 2" in text and "間" in text
    _, rounded, text, _ = svc.explain_qty(line("課程_耗材", 1, 2, 0, 10), P)
    assert rounded == 163 and "%" in text
    assert svc.explain_qty(line("生鮮", 0, 0, 0, 0), P)[3]


def test_assist_api(app):
    client = app.test_client()
    login(client, "designer")
    r = client.get("/api/materials?q=量杯").get_json()
    assert r[0]["name"] == "量杯_500mL" and "on_hand" in r[0]
    p = client.get(f"/api/materials/{r[0]['id']}").get_json()
    assert p["top_category"] == "教室_共用器材"
    assert client.get("/api/materials/check?name=剪刀").get_json()["status"] == "existing"
    chk = client.get("/api/materials/check?name=剪刀2").get_json()
    assert chk["status"] == "new" and chk["similar"][0]["name"] == "剪刀"
    pv = client.get("/api/preview?category=課程_耗材&group_size=1&per_group=2&per_class=0&extra=10&plan_id=1").get_json()
    assert pv["rounded"] == 163 and pv["formula"]
    assert client.get("/api/preview?category=課程_耗材&group_size=1&per_group=1").get_json()["rounded"] == 74  # 參考值 72+2

    app.config["CSRF_ENABLED"] = True
    with app.app_context():
        m, _ = svc.get_or_create_material(get_db(), "卡紙（已裁切）", "張")
        get_db().commit()
        product_id = m["id"]
    body = {"product_id": product_id, "title": "裁切卡紙", "raw_name": "卡紙_A4", "qty_per_unit": 0.125, "raw_unit": "張"}
    assert client.post("/api/recipes/quick", json=body).status_code == 400            # 沒帶 CSRF
    page = client.get("/lessons/1").get_data(as_text=True)
    token = re.search(r'name="csrf-token" content="([^"]+)"', page).group(1)
    r = client.post("/api/recipes/quick", json=body, headers={"X-CSRF-Token": token}).get_json()
    assert r["label"] == "卡紙（已裁切）：裁切卡紙"
    with app.app_context():
        ins = svc.recipe_inputs(get_db(), r["id"])
        assert [(i["name"], i["qty_per_unit"]) for i in ins] == [("卡紙_A4", 0.125)]


def test_line_save_by_name(app):
    client = app.test_client()
    login(client, "designer")
    base = {"experiment": "實驗", "category": "課程_耗材", "group_size": 1, "per_group": 1, "per_class": 0, "extra": 0}
    with app.app_context():
        svc.add_alias(get_db(), "剪子", mid(get_db(), "剪刀"))
        get_db().commit()
        lesson_id = lid(get_db(), "1-1")
    def count():
        with app.app_context():
            return get_db().execute("SELECT COUNT(*) FROM bom_lines WHERE lesson_id = ?", (lesson_id,)).fetchone()[0]

    n0 = count()
    client.post(f"/lessons/{lesson_id}/lines", data={**base, "material_name": "剪子"})           # 別名
    client.post(f"/lessons/{lesson_id}/lines", data={**base, "material_name": "全新材料"})        # 新材料沒單位 → 拒絕
    client.post(f"/lessons/{lesson_id}/lines", data={**base, "material_name": "剪刀 "})           # 既有
    client.post(f"/lessons/{lesson_id}/lines", data={**base, "material_name": "紙杯 7oz"})        # 與既有幾乎相同 → 拒絕
    client.post(f"/lessons/{lesson_id}/lines", data={**base, "material_name": "全新材料", "new_unit": "包"})
    client.post(f"/lessons/{lesson_id}/lines", data={**base, "material_name": "剪刀", "experiment": "禮物"})  # 禮物沒分季
    assert count() == n0 + 3
    with app.app_context():
        assert svc.find_material(get_db(), "全新材料")["unit"] == "包"
        assert svc.find_material(get_db(), "紙杯 7oz") is None


def test_import_alias_and_unit_conversion(conn):
    rows = [
        ("實驗", "膠帶", "教室_補充耗材", 0, 0, 2, "捲", 1, None, "X"),
        ("實驗", "膠帶", "課程_耗材", 1, 30, 0, "公分", 10, None, "X"),
        ("實驗", "彩帶（已裁切）", "課程_耗材", 1, 1, 0, "條", 0, None, "O", "膠帶", 15, "公分", "裁切彩帶", ""),
        ("實驗", "拍照用LED燈", "教室_共用器材", 0, 0, 1, "個", 0, None, "X"),
        ("禮物", "彈力球", "課程_耗材", 1, 1, 0, "顆", 0, None, "X"),
    ]
    do_import(conn, workbook("2-9", [("x", "拍照用 LED燈", "教室_共用器材", 0, 0, 1, "個", 0, None, "X")]))
    rep = do_import(conn, workbook("2-1", rows))
    kinds = {(s["type"], s.get("name"), s.get("unit")) for s in rep["suggestions"]}
    assert ("unit", "膠帶", "公分") in kinds and ("alias", "拍照用LED燈", None) in kinds
    assert any("只寫「禮物」" in w for w in rep["warnings"])

    # 處理建議：合併同物異名、設定 1 捲 = 1000 公分，再匯入一次
    svc.merge_material(conn, mid(conn, "拍照用LED燈"), mid(conn, "拍照用 LED燈"))
    svc.set_unit_factor(conn, mid(conn, "膠帶"), "公分", 0.001)
    rep = do_import(conn, workbook("2-1", rows))
    assert not rep["suggestions"] and "拍照用LED燈" in rep["aliased"] and rep["converted"]
    lines = {(r["name"], r["category"]): r for r in conn.execute(
        "SELECT b.*, m.name FROM bom_lines b JOIN materials m ON m.id = b.material_id WHERE lesson_id = ?", (lid(conn, "2-1"),))}
    tape = lines[("膠帶", "課程_耗材")]
    assert tape["per_group"] == pytest.approx(0.03) and tape["extra"] == 10      # 耗材多備是百分比，不換算
    assert lines[("拍照用 LED燈", "教室_共用器材")]
    rc = conn.execute("SELECT id FROM recipes WHERE title = '裁切彩帶'").fetchone()["id"]
    assert svc.recipe_inputs(conn, rc)[0]["qty_per_unit"] == pytest.approx(0.015)


def test_material_alias_endpoint_merges(app):
    client = app.test_client()
    login(client, "designer")
    with app.app_context():
        conn = get_db()
        do_import(conn, workbook("4-2", [("x", "量杯 500ml", "教室_共用器材", 4, 1, 0, "個", 0, None, "X")]))
        conn.commit()
        dup, target = mid(conn, "量杯 500ml"), mid(conn, "量杯_500mL")
    client.post("/materials/alias", data={"name": "量杯 500ml", "target_id": target, "back": "/import"})
    with app.app_context():
        conn = get_db()
        assert not conn.execute("SELECT 1 FROM materials WHERE id = ?", (dup,)).fetchone()
        assert svc.find_material(conn, "量杯 500ml")["id"] == target
    assert client.get(f"/materials/{target}").status_code == 200


# 第二批：資料健檢、時程、複製計畫、採購單 ---------------------------------

def test_health_checks(conn):
    titles = {c["title"]: c for c in svc.health_checks(conn)}
    assert "實驗名稱只寫「禮物」" in titles                       # 範例 1-1 的「禮物」
    conn.execute("UPDATE bom_lines SET group_size = 0, per_class = 0 WHERE id = (SELECT MIN(id) FROM bom_lines)")
    conn.execute("INSERT INTO recipes (product_id, title) VALUES (?, '空配方')", (mid(conn, "滴管"),))
    svc.get_or_create_material(conn, "滴_管", "支")
    svc.get_or_create_material(conn, "鐵片（已鑽孔）", "片")
    titles = {c["title"]: c for c in svc.health_checks(conn)}
    assert titles["無法計算數量的總表列"]["severity"] == "error"
    assert titles["加工配方沒有原料"]["items"][0]["title"] == "空配方"
    assert any("滴管" in i["name"] for i in titles["疑似同物異名"]["items"])
    assert titles["加工品名稱但沒有配方"]["items"][0]["name"] == "鐵片（已鑽孔）"
    assert "同一材料被填成不同分類" not in titles                  # 範例資料每種材料只有一種分類


def test_plan_schedule_and_tasks(conn):
    p = plan(conn)
    l1, l2 = lid(conn, "1-1"), lid(conn, "1-2")
    soon = svc.days_from_today(10)
    conn.execute("UPDATE plan_lessons SET class_date = ? WHERE lesson_id = ?", (soon, l1))
    conn.execute("UPDATE plan_lessons SET class_date = ? WHERE lesson_id = ?", (svc.days_from_today(60), l2))
    sched = {s["code"]: s for s in svc.plan_schedule(conn, p)}
    steps = {st["key"]: st for st in sched["1-1"]["steps"]}
    assert steps["purchase"]["date"] == svc.days_from_today(-4) and steps["purchase"]["overdue"]
    assert "待採購" in steps["purchase"]["detail"] and not steps["ship"]["done"]
    assert steps["ship"]["date"] == svc.days_from_today(7) and steps["ship"]["soon"]
    tasks = svc.upcoming_tasks(conn)
    assert tasks and {t["code"] for t in tasks} == {"1-1"} and tasks[0]["overdue"]
    # 出貨後里程碑完成
    for name in ("紙杯_7oz", "橡皮筋_18#", "彩色貼紙（已裁切）", "剪刀", "火箭示範組", "彈力球", "學習單_1-1"):
        svc.record_move(conn, mid(conn, name), 1000, "purchase")
    sid = svc.create_shipment(conn, p["id"], l1)
    svc.ship_shipment(conn, sid)
    steps = {st["key"]: st for st in {s["code"]: s for s in svc.plan_schedule(conn, p)}["1-1"]["steps"]}
    assert steps["purchase"]["done"] and steps["ship"]["done"] and not steps["receive"]["done"]


def test_copy_plan(conn):
    p = plan(conn)
    conn.execute("UPDATE plan_lessons SET class_date = '2027-03-01' WHERE plan_id = ?", (p["id"],))
    new = svc.copy_plan(conn, p["id"], "2027 夏令營", 2027, "夏令營", 120)
    np = conn.execute("SELECT * FROM plans WHERE id = ?", (new,)).fetchone()
    assert np["season"] == "夏令營" and np["status"] == "draft" and np["total_students"] == p["total_students"]
    dates = {r["class_date"] for r in conn.execute("SELECT class_date FROM plan_lessons WHERE plan_id = ?", (new,))}
    assert dates == {"2027-06-29"}
    new2 = svc.copy_plan(conn, p["id"], "不帶日期")
    assert {r[0] for r in conn.execute("SELECT class_date FROM plan_lessons WHERE plan_id = ?", (new2,))} == {None}


def test_purchase_orders(conn):
    pid = plan(conn)["id"]
    conn.execute("UPDATE materials SET supplier = '文具行' WHERE name IN ('彈力球', '紙杯_7oz')")
    assert report_map(conn)["彈力球"]["to_buy"] == 156
    ids = svc.create_purchase_orders(conn, {mid(conn, "彈力球"): 156, mid(conn, "紙杯_7oz"): 167, mid(conn, "學習單_1-1"): 78},
                                     plan_id=pid)
    assert len(ids) == 2                                                      # 文具行 ＋ 未指定廠商
    after = report_map(conn)
    assert after["彈力球"]["ordered"] == 156 and after["彈力球"]["to_buy"] == 0     # 不會重複建議
    po = conn.execute("SELECT * FROM purchase_orders WHERE supplier = '文具行'").fetchone()
    assert po["plan_id"] == pid
    lines = {r["material_id"]: r for r in conn.execute("SELECT * FROM purchase_order_lines WHERE po_id = ?", (po["id"],))}
    assert svc.receive_purchase_order(conn, po["id"], {lines[mid(conn, "彈力球")]["id"]: 100}) is False   # 部分到貨
    assert svc.stock_on_hand(conn, mid(conn, "彈力球")) == 40                # 到貨不加進餘料
    assert report_map(conn)["彈力球"]["received"] == 100
    assert svc.receive_purchase_order(conn, po["id"], {lines[mid(conn, "彈力球")]["id"]: 56,
                                                     lines[mid(conn, "紙杯_7oz")]["id"]: 167}) is True
    assert conn.execute("SELECT status FROM purchase_orders WHERE id = ?", (po["id"],)).fetchone()[0] == "received"
    with pytest.raises(svc.BusinessError):
        svc.receive_purchase_order(conn, po["id"], {lines[mid(conn, "彈力球")]["id"]: 1})
    with pytest.raises(svc.BusinessError):
        svc.create_purchase_orders(conn, {})
    # 另一個計畫的採購需求不受影響
    other = svc.copy_plan(conn, pid, "下一季")
    assert report_map(conn, other)["彈力球"]["to_buy"] == 156


def test_batch2_pages(app):
    client = app.test_client()
    login(client, "office")
    with app.app_context():
        conn = get_db()
        pid, l1 = plan(conn)["id"], lid(conn, "1-1")
        conn.execute("UPDATE materials SET supplier = '文具行' WHERE name = '彈力球'")
        conn.commit()
    client.post(f"/plans/{pid}", data={"action": "dates", f"class_date_{l1}": svc.days_from_today(5)})
    page = client.get(f"/plans/{pid}").get_data(as_text=True)
    assert "逾期" in page and "採購到貨" in page and "待教室確認" in page
    assert "本週待辦" in client.get("/").get_data(as_text=True)
    assert client.post(f"/plans/{pid}", data={"action": "dates", f"class_date_{l1}": "2027-13-40"}).status_code == 302
    resp = client.post(f"/plans/{pid}/copy", data={"name": "下一季", "year": "2027", "season": "秋季班", "shift_days": "7"})
    new_pid = int(resp.headers["Location"].rstrip("/").split("/")[-1])
    assert "下一季" in client.get(f"/plans/{new_pid}").get_data(as_text=True)
    client.post(f"/plans/{pid}/shipments")
    with app.app_context():
        assert get_db().execute("SELECT COUNT(*) FROM shipments WHERE plan_id = ?", (pid,)).fetchone()[0] == 2
        ball, dye = mid(get_db(), "彈力球"), mid(get_db(), "色素粉_藍色")
    # 採購需求：分計畫、可填扣除餘料、加工原料也在
    page = client.get(f"/purchase?plan={pid}").get_data(as_text=True)
    assert "建立採購單" in page and "下一季" in page and "色素粉_藍色" in page and "加工用" in page
    client.post("/purchase", data={"plan": pid, "action": "save", f"deduct_{ball}": "40"})
    with app.app_context():
        assert report_map(get_db(), pid)["彈力球"]["to_buy"] == 116
    resp = client.post("/purchase", data={"plan": pid, "action": "export", f"deduct_{ball}": "40"})
    wb = openpyxl.load_workbook(io.BytesIO(resp.data))
    assert any(r[0] == "彈力球" and r[9] == 116 for r in wb["採購需求"].iter_rows(values_only=True))
    client.post("/purchase", data={"plan": pid, "action": "order", "pick": [str(ball), str(dye)], f"deduct_{ball}": "40"})
    with app.app_context():
        conn = get_db()
        po = conn.execute("SELECT * FROM purchase_orders WHERE supplier = '文具行'").fetchone()
        line = conn.execute("SELECT * FROM purchase_order_lines WHERE po_id = ?", (po["id"],)).fetchone()
        assert po["plan_id"] == pid and line["qty"] == 116
        assert conn.execute("SELECT COUNT(*) FROM purchase_orders WHERE plan_id = ?", (pid,)).fetchone()[0] == 2
    page = client.get(f"/purchase-orders/{po['id']}").get_data(as_text=True)
    assert "文具行" in page and "登記到貨" in page and "2027 春季班 台北" in page
    assert client.get(f"/purchase-orders/{po['id']}?format=xlsx").status_code == 200
    client.post(f"/purchase-orders/{po['id']}", data={"action": "receive", f"rcv_{line['id']}": "116"})
    with app.app_context():
        assert svc.stock_on_hand(get_db(), ball) == 0                         # 扣 40 備料取用，到貨不入餘料
    assert "2027 春季班 台北" in client.get(f"/purchase-orders?status=all&plan={pid}").get_data(as_text=True)


def test_web_process_bulk(app):
    client = app.test_client()
    login(client, "office")
    with app.app_context():
        conn = get_db()
        pid = plan(conn)["id"]
        req = svc.plan_requirements(conn, pid)
        recipes = [r["recipe"]["id"] for r in req["process"]]
    page = client.get("/process").get_data(as_text=True)
    assert "2027 春季班 台北" in page and "建立加工單" in page
    client.post("/process", data={"plan": pid, **{f"qty_{r}": "1" for r in recipes}})
    with app.app_context():
        ids = [r[0] for r in get_db().execute("SELECT id FROM process_orders WHERE plan_id = ? ORDER BY id", (pid,))]
    assert len(ids) == 3
    assert "勾選的加工單全部完成" in client.get("/process").get_data(as_text=True)
    client.post("/process/complete", data={"plan": pid, "order": [str(i) for i in ids[:2]]})
    client.post("/process/complete", data={"plan": pid, "order": [str(ids[0])], "one": str(ids[2])})   # 單筆按鈕優先
    with app.app_context():
        status = [r[0] for r in get_db().execute("SELECT status FROM process_orders ORDER BY id")]
    assert status == ["done", "done", "done"]
    client.post(f"/process/{ids[0]}/reopen")
    client.post(f"/plans/{pid}", data={"action": "status", "status": "closed"})
    with app.app_context():
        conn = get_db()
        assert conn.execute("SELECT COUNT(*) FROM process_orders").fetchone()[0] == 2      # 未完成的移除
        assert conn.execute("SELECT status FROM plans WHERE id = ?", (pid,)).fetchone()[0] == "closed"
    assert client.post(f"/plans/{pid}/shipments").status_code == 302
    with app.app_context():
        assert get_db().execute("SELECT COUNT(*) FROM shipments").fetchone()[0] == 0     # 結案後不能產生出貨單


def test_desktop_login(app):
    client = app.test_client()
    assert client.get("/desktop-login/anything").status_code == 404          # 一般伺服器模式沒有這個入口
    app.config["DESKTOP_TOKEN"] = "secret-token"
    assert client.get("/desktop-login/wrong").status_code == 404
    resp = client.get("/desktop-login/secret-token")
    assert resp.status_code == 302
    assert "帳號" in client.get("/").get_data(as_text=True)                   # 以管理員登入（選單有帳號管理）

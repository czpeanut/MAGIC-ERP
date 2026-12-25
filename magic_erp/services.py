"""業務邏輯：所有數量計算集中在這裡，畫面層只負責輸入與顯示。

計算規則沿用「材料總表」Excel 巨集，並修正以下問題：
  1. 庫存集中管理：所有站-堂、所有計畫共用同一份庫存，不再各檔重複扣同一批庫存。
  2. 原料也有庫存：加工品缺口換算成原料後，會再扣除原料庫存才產生採購量。
  3. 不再用「加工標題」去重：同一加工品在上課與示範各自計算，用量不會被吃掉。
  4. 多原料加工品以「配方」記錄一次，不必在總表重複多列。
"""

import math
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import date, timedelta


class BusinessError(Exception):
    """可預期的操作錯誤（例如庫存不足），會直接顯示給使用者。"""


# 材料分類（總表 C 欄）：值直接使用 Excel 上的中文名稱
CATEGORIES = {
    "教室_設備暨物品": "由教室管理及維護，損壞/消耗教室自行購買",
    "教室_共用器材": "由教室管理及維護，損壞可自行處理或是向總部申請採購",
    "教室_補充耗材": "共用器材所需的消耗品，消耗由教室自行購買或向總部申請採購",
    "課程_非耗材": "首次出貨由供應鏈組提供，損壞可向總部申請採購",
    "課程_耗材": "由供應鏈組出貨",
    "生鮮": "因有時效性，教室自行安排採購時程",
}
# 依「單班容納人數 × 教室總數」計算、多備數量為固定個數的分類
FIXED_CATEGORIES = ("教室_設備暨物品", "教室_共用器材", "教室_補充耗材", "課程_非耗材")
# 教室端器材：由教室人員在「教室備料確認」勾選，缺少的才採購與出貨
ROOM_CATEGORIES = ("教室_設備暨物品", "教室_共用器材")
# 依「上課人數 + 講師數」計算、多備數量為百分比 / 班份的分類
CONSUMABLE_CATEGORIES = ("課程_耗材", "生鮮")
CATEGORY_TAG = {
    "教室_設備暨物品": "room", "教室_共用器材": "room", "教室_補充耗材": "room",
    "課程_非耗材": "reusable", "課程_耗材": "consumable", "生鮮": "fresh",
}

SEASONS = ("春季班", "秋季班", "夏令營", "冬令營")
USAGE_LABELS = {
    "normal": "一般",
    "demo": "示範",
    "gift": "禮物",
    "gift_regular": "禮物-常態",
    "gift_camp": "禮物-營隊",
}
MOVE_LABELS = {
    "purchase": "採購入庫",
    "adjust": "盤點調整",
    "process_out": "加工耗用",
    "process_in": "加工產出",
    "ship": "出貨",
    "return": "退回入庫",
    "equip_out": "撥補教室",
    "scrap": "報廢",
    "plan_use": "備料取用",
}
PLAN_STATUS = {"draft": "規劃中", "active": "執行中", "closed": "已結案"}
SHIPMENT_STATUS = {"draft": "待出貨", "shipped": "已出貨（待教室簽收）", "received": "教室已簽收"}
# doing / review 為舊版流程留下的狀態，一律視為待加工
PROCESS_STATUS = {"todo": "待加工", "doing": "待加工", "review": "待加工", "done": "已完成"}
ROLE_LABELS = {
    "admin": "管理員",
    "designer": "課程人員",
    "office": "行政",
    "site": "教室人員",
}

EPS = 1e-9


def ceil(value):
    """無條件進位，容許浮點誤差（0.1×30 不會變成 4）。"""
    return math.ceil(round(value, 6) - EPS) if value > 0 else 0


def fmt(value):
    if value is None:
        return ""
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.3f}".rstrip("0").rstrip(".")


def normalize_name(name):
    """比對疑似同物異名用：全半形、大小寫、空白與底線差異都視為相同。"""
    s = unicodedata.normalize("NFKC", str(name)).lower()
    return re.sub(r"[\s_\-－（）()]", "", s)


def usage_from_experiment(experiment):
    text = (experiment or "").strip()
    if text.startswith("禮物-常態"):
        return "gift_regular"
    if text.startswith("禮物-營隊"):
        return "gift_camp"
    if text.startswith("禮物"):
        return "gift"
    if text.startswith("示範"):
        return "demo"
    return "normal"


def usage_included(usage, season):
    """禮物-常態只用於春/秋季班，禮物-營隊只用於夏/冬令營；未選季度兩者都納入。"""
    if usage == "gift_regular":
        return season not in ("夏令營", "冬令營")
    if usage == "gift_camp":
        return season not in ("春季班", "秋季班")
    return True


def extra_unit(category, per_class, unit):
    """多備數量（H 欄）的單位，與 Excel I 欄公式相同。"""
    if category in FIXED_CATEGORIES:
        return unit if per_class else "組份（個數）"
    return "班份" if per_class else "%"


def line_qty(line, plan):
    """單一總表列在某個備料計畫下的出貨量（未進位）。回傳 (數量, 錯誤訊息)。"""
    d, e, f, h = line["group_size"], line["per_group"], line["per_class"], line["extra"]
    cat = line["category"]
    if cat in FIXED_CATEGORIES:
        if f == 0:
            if d == 0:
                return 0, "幾人一組與單班數量皆為 0，無法計算"
            return e / d * plan["capacity"] * plan["room_count"] + h, None
        return f * plan["room_count"] + h, None
    if cat in CONSUMABLE_CATEGORIES:
        if f == 0:
            if d == 0:
                return 0, "幾人一組與單班數量皆為 0，無法計算"
            return e / d * (plan["total_students"] + plan["teacher_count"]) * (1 + h / 100), None
        return f * (plan["class_count"] + plan["teacher_count"] + h), None
    return 0, f"材料分類「{cat}」不在 6 種已知分類中"


def prep_line_qty(line, students):
    """教室現場備料：單一教室依上課人數計算，不含多備。"""
    d, e, f = line["group_size"], line["per_group"], line["per_class"]
    if f:
        return f, None
    if d == 0:
        return 0, "幾人一組與單班數量皆為 0，無法計算"
    return e / d * students, None


# 主檔 ---------------------------------------------------------------------

def next_material_code(conn):
    row = conn.execute("SELECT code FROM materials WHERE code LIKE 'M%' ORDER BY code DESC LIMIT 1").fetchone()
    n = int(row["code"][1:]) + 1 if row and row["code"][1:].isdigit() else 1
    return f"M{n:05d}"


def get_or_create_material(conn, name, unit):
    """回傳 (material_row, created)。"""
    name = name.strip()
    row = conn.execute("SELECT * FROM materials WHERE name = ?", (name,)).fetchone()
    if row:
        return row, False
    conn.execute(
        "INSERT INTO materials (code, name, unit) VALUES (?, ?, ?)",
        (next_material_code(conn), name, (unit or "個").strip() or "個"),
    )
    return conn.execute("SELECT * FROM materials WHERE name = ?", (name,)).fetchone(), True


def similar_materials(conn, name, exclude_id=None):
    key = normalize_name(name)
    return [
        m for m in conn.execute("SELECT id, name FROM materials")
        if m["id"] != exclude_id and m["name"] != name and normalize_name(m["name"]) == key
    ]


def find_material(conn, name):
    """依品名或別名找材料，找不到回傳 None。"""
    name = (name or "").strip()
    row = conn.execute("SELECT * FROM materials WHERE name = ?", (name,)).fetchone()
    if row:
        return row
    return conn.execute(
        "SELECT m.* FROM material_aliases a JOIN materials m ON m.id = a.material_id WHERE a.alias_key = ?",
        (normalize_name(name),),
    ).fetchone()


def add_alias(conn, alias, material_id):
    alias = alias.strip()
    key = normalize_name(alias)
    target = conn.execute("SELECT name FROM materials WHERE id = ?", (material_id,)).fetchone()
    if not key or target is None:
        raise BusinessError("別名或材料不正確")
    if normalize_name(target["name"]) == key and target["name"] == alias:
        return
    other = conn.execute("SELECT id FROM materials WHERE name = ? AND id != ?", (alias, material_id)).fetchone()
    if other:
        raise BusinessError(f"「{alias}」已是另一筆材料的品名，請改用「合併」")
    conn.execute(
        "INSERT INTO material_aliases (alias, alias_key, material_id) VALUES (?, ?, ?)"
        " ON CONFLICT (alias_key) DO UPDATE SET alias = excluded.alias, material_id = excluded.material_id",
        (alias, key, material_id),
    )


def set_unit_factor(conn, material_id, unit, factor):
    unit = (unit or "").strip()
    if not unit or factor <= 0:
        raise BusinessError("單位與換算數量必須填寫且大於 0")
    m = conn.execute("SELECT unit FROM materials WHERE id = ?", (material_id,)).fetchone()
    if m and m["unit"] == unit:
        raise BusinessError("與主檔單位相同，不需要換算")
    conn.execute(
        "INSERT INTO material_units (material_id, unit, factor) VALUES (?, ?, ?)"
        " ON CONFLICT (material_id, unit) DO UPDATE SET factor = excluded.factor",
        (material_id, unit, factor),
    )


def unit_factor(conn, material, unit):
    """以 unit 填寫的數量要乘以多少才是主檔單位；None 表示單位不同且未設定換算。"""
    unit = (unit or "").strip()
    if not unit or unit == material["unit"]:
        return 1.0
    row = conn.execute("SELECT factor FROM material_units WHERE material_id = ? AND unit = ?",
                       (material["id"], unit)).fetchone()
    return row["factor"] if row else None


def _bigrams(text):
    return {text[i:i + 2] for i in range(len(text) - 1)} or {text}


def search_materials(conn, q, limit=12):
    """材料聯想：品名、別名、料號都可比對；忽略全半形、空白、底線差異，並容許部分字詞相符。"""
    key = normalize_name(q)
    if not key:
        return []
    aliases = defaultdict(list)
    for a in conn.execute("SELECT alias, material_id FROM material_aliases"):
        aliases[a["material_id"]].append(a["alias"])
    stats = {r["material_id"]: r for r in conn.execute(
        "SELECT material_id, COUNT(DISTINCT lesson_id) AS lessons FROM bom_lines GROUP BY material_id")}
    on_hand = stock_on_hand(conn)
    scored = []
    for m in conn.execute("SELECT * FROM materials WHERE active = 1"):
        best, via = 0, None
        for text in [m["name"], m["code"], *aliases[m["id"]]]:
            t = normalize_name(text)
            if t == key:
                score = 100
            elif t.startswith(key):
                score = 80
            elif key in t:
                score = 60
            else:
                overlap = len(_bigrams(key) & _bigrams(t)) / len(_bigrams(key))
                score = int(overlap * 50) if overlap >= 0.5 else 0
            if score > best:
                best, via = score, (text if text != m["name"] else None)
        if best:
            lessons = stats[m["id"]]["lessons"] if m["id"] in stats else 0
            scored.append((best, lessons, m, via))
    scored.sort(key=lambda x: (-x[0], -x[1], x[2]["name"]))
    return [
        {"id": m["id"], "name": m["name"], "unit": m["unit"], "lessons": lessons, "on_hand": on_hand[m["id"]],
         "via": via, "exact": score == 100, "score": score}
        for score, lessons, m, via in scored[:limit]
    ]


PROCESS_SUFFIX = re.compile(r"[（(]\s*(已[^）)]+)[）)]")


def process_suggestion(conn, material):
    """品名含「（已裁切）」這類標記、但尚無配方時，建議加工配方（標題與原料）。"""
    if conn.execute("SELECT 1 FROM recipes WHERE product_id = ?", (material["id"],)).fetchone():
        return None
    match = PROCESS_SUFFIX.search(material["name"])
    if not match:
        return None
    verb = re.sub(r"[+＋、/]", "", match.group(1)[1:])
    raw_name = (material["name"][:match.start()] + material["name"][match.end():]).strip(" _")
    raw = find_material(conn, raw_name)
    if raw is None:
        similar = [m for m in conn.execute("SELECT * FROM materials WHERE id != ?", (material["id"],))
                   if normalize_name(m["name"]) == normalize_name(raw_name)]
        raw = similar[0] if similar else None
    return {"title": f"{verb}{raw['name'] if raw else raw_name}", "raw_name": raw["name"] if raw else raw_name,
            "raw_id": raw["id"] if raw else None, "raw_unit": raw["unit"] if raw else material["unit"]}


def material_profile(conn, material_id):
    """某材料在其他站-堂通常怎麼填：分類、幾人一組、單組／單班數量、多備、配方。"""
    m = conn.execute("SELECT * FROM materials WHERE id = ?", (material_id,)).fetchone()
    if m is None:
        return None
    lines = conn.execute(
        """SELECT b.*, l.code FROM bom_lines b JOIN lessons l ON l.id = b.lesson_id WHERE b.material_id = ?
           ORDER BY l.code""", (material_id,)).fetchall()
    categories = Counter(line["category"] for line in lines)
    top = categories.most_common(1)[0][0] if categories else None
    same_cat = [line for line in lines if line["category"] == top]
    typical = None
    if same_cat:
        combo = Counter((line["group_size"], line["per_group"], line["per_class"], line["extra"]) for line in same_cat)
        d, e, f, h = combo.most_common(1)[0][0]
        typical = {"group_size": d, "per_group": e, "per_class": f, "extra": h}
    recipes = [
        {"id": r["id"], "title": r["title"],
         "inputs": "、".join(f"{i['name']} ×{fmt(i['qty_per_unit'])}{i['unit']}" for i in recipe_inputs(conn, r["id"]))}
        for r in conn.execute("SELECT * FROM recipes WHERE product_id = ? ORDER BY title", (material_id,))
    ]
    return {
        "id": m["id"], "name": m["name"], "unit": m["unit"], "categories": dict(categories), "top_category": top,
        "lessons": sorted({line["code"] for line in lines}), "typical": typical, "recipes": recipes,
        "process": process_suggestion(conn, m), "on_hand": stock_on_hand(conn, material_id),
    }


def explain_qty(line, plan):
    """出貨量與計算式說明（給即時試算用）。回傳 (數量, 進位後, 算式, 錯誤)。"""
    qty, err = line_qty(line, plan)
    if err:
        return 0, 0, "", err
    d, e, f, h = (fmt(line[k]) for k in ("group_size", "per_group", "per_class", "extra"))
    p = {k: fmt(plan[k]) for k in ("capacity", "room_count", "total_students", "teacher_count", "class_count")}
    if line["category"] in FIXED_CATEGORIES:
        text = (f"{e} ÷ {d} × {p['capacity']} 人 × {p['room_count']} 間 + {h}" if not line["per_class"]
                else f"{f} × {p['room_count']} 間 + {h}")
    elif not line["per_class"]:
        text = f"{e} ÷ {d} ×（{p['total_students']} 人 + {p['teacher_count']} 講師）×（1 + {h}%）"
    else:
        text = f"{f} ×（{p['class_count']} 班 + {p['teacher_count']} 講師 + {h} 班份）"
    return qty, ceil(qty), text, None


def merge_material(conn, src_id, target_id):
    """同物異名合併：所有引用改指向目標並刪除來源；來源品名與別名記為目標的別名，下次匯入自動對應。"""
    src = conn.execute("SELECT * FROM materials WHERE id = ?", (src_id,)).fetchone()
    target = conn.execute("SELECT * FROM materials WHERE id = ?", (target_id,)).fetchone()
    if src is None or target is None or src_id == target_id:
        raise BusinessError("請選擇另一筆材料")
    for table, col in [("bom_lines", "material_id"), ("stock_moves", "material_id"), ("recipes", "product_id"),
                       ("recipe_inputs", "raw_id"), ("shipment_lines", "material_id"),
                       ("stocktake_lines", "material_id"), ("classroom_equipment", "material_id"),
                       ("equipment_check_lines", "material_id"), ("material_aliases", "material_id")]:
        conn.execute(f"UPDATE OR IGNORE {table} SET {col} = ? WHERE {col} = ?", (target_id, src_id))
    leftovers = conn.execute(
        "SELECT (SELECT COUNT(*) FROM recipes WHERE product_id = :m) + (SELECT COUNT(*) FROM recipe_inputs WHERE raw_id = :m)"
        " + (SELECT COUNT(*) FROM shipment_lines WHERE material_id = :m) + (SELECT COUNT(*) FROM stocktake_lines WHERE material_id = :m)"
        " + (SELECT COUNT(*) FROM classroom_equipment WHERE material_id = :m)",
        {"m": src_id},
    ).fetchone()[0]
    if leftovers:
        raise BusinessError("兩筆材料在同一張配方、出貨單、盤點單或教室配置中同時出現，無法自動合併，請先手動調整")
    if src["unit"] != target["unit"]:
        conn.execute("INSERT OR IGNORE INTO material_units (material_id, unit, factor) VALUES (?, ?, 1)",
                     (target_id, src["unit"]))
    conn.execute("DELETE FROM materials WHERE id = ?", (src_id,))
    add_alias(conn, src["name"], target_id)
    return src, target


def get_or_create_recipe(conn, product_id, title, method=""):
    row = conn.execute("SELECT * FROM recipes WHERE product_id = ? AND title = ?", (product_id, title)).fetchone()
    if row:
        if method and not row["method"]:
            conn.execute("UPDATE recipes SET method = ? WHERE id = ?", (method, row["id"]))
        return row["id"], False
    cur = conn.execute("INSERT INTO recipes (product_id, title, method) VALUES (?, ?, ?)", (product_id, title, method))
    return cur.lastrowid, True


def recipe_inputs(conn, recipe_id):
    return conn.execute(
        """SELECT ri.*, m.name, m.unit FROM recipe_inputs ri JOIN materials m ON m.id = ri.raw_id
           WHERE ri.recipe_id = ? ORDER BY m.name""",
        (recipe_id,),
    ).fetchall()


# 庫存 --------------------------------------------------------------------

def stock_on_hand(conn, material_id=None):
    if material_id is not None:
        return conn.execute(
            "SELECT COALESCE(SUM(qty), 0) FROM stock_moves WHERE material_id = ?", (material_id,)
        ).fetchone()[0]
    rows = conn.execute("SELECT material_id, SUM(qty) FROM stock_moves GROUP BY material_id").fetchall()
    return defaultdict(float, {r[0]: r[1] for r in rows})


def record_move(conn, material_id, qty, type_, ref_type="", ref_id=None, note="", user_id=None):
    if qty == 0:
        return
    conn.execute(
        "INSERT INTO stock_moves (material_id, qty, type, ref_type, ref_id, note, user_id)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (material_id, qty, type_, ref_type, ref_id, note, user_id),
    )


def require_stock(conn, needs):
    """needs = {material_id: qty}；任一不足就整批拒絕。"""
    on_hand = stock_on_hand(conn)
    short = []
    for mid, qty in needs.items():
        if on_hand[mid] + EPS < qty:
            m = conn.execute("SELECT name, unit FROM materials WHERE id = ?", (mid,)).fetchone()
            short.append(f"「{m['name']}」需要 {fmt(qty)} {m['unit']}，現有 {fmt(on_hand[mid])}")
    if short:
        raise BusinessError("庫存不足：" + "；".join(short))


# 備料計畫（教室備料資訊）---------------------------------------------------

def plan_categories(plan):
    return [c for c in (plan["categories"] or "").split(",") if c in CATEGORIES]


def lesson_demand(conn, plan, lesson_id):
    """某計畫某站-堂的出貨量：依（材料, 分類）加總後無條件進位，與 Excel 出貨單相同。

    回傳 (rows, errors)，rows 依總表順序排列。
    """
    cats = set(plan_categories(plan))
    lines = conn.execute(
        """SELECT b.*, m.name, m.unit FROM bom_lines b JOIN materials m ON m.id = b.material_id
           WHERE b.lesson_id = ? ORDER BY b.seq, b.id""",
        (lesson_id,),
    ).fetchall()
    groups = {}
    errors = []
    for line in lines:
        if line["category"] not in cats or not usage_included(line["usage"], plan["season"]):
            continue
        qty, err = line_qty(line, plan)
        if err:
            errors.append(f"{line['name']}（{line['experiment']}）：{err}")
            continue
        key = (line["material_id"], line["category"])
        g = groups.setdefault(key, {
            "material_id": line["material_id"], "name": line["name"], "unit": line["unit"],
            "category": line["category"], "raw_qty": 0.0, "remarks": [], "recipes": defaultdict(float),
        })
        g["raw_qty"] += qty
        if line["remark"] and line["remark"] not in g["remarks"]:
            g["remarks"].append(line["remark"])
        if line["recipe_id"]:
            g["recipes"][line["recipe_id"]] += qty
    rows = []
    for g in groups.values():
        g["qty"] = ceil(g["raw_qty"])
        g["remark"] = "；".join(g["remarks"])
        rows.append(g)
    return rows, errors


def shipped_fixed(conn, plan_id, exclude_shipment_id=None):
    """本計畫已出貨（二點已清點）的教室類 / 課程_非耗材數量。"""
    marks = ",".join("?" * len(FIXED_CATEGORIES))
    rows = conn.execute(
        f"""SELECT sl.material_id, sl.category, SUM(sl.packed_qty) AS qty FROM shipment_lines sl
            JOIN shipments s ON s.id = sl.shipment_id
            WHERE s.plan_id = ? AND s.status != 'draft' AND s.id != ? AND sl.category IN ({marks})
            GROUP BY sl.material_id, sl.category""",
        (plan_id, exclude_shipment_id or 0, *FIXED_CATEGORIES),
    ).fetchall()
    return defaultdict(float, {(r["material_id"], r["category"]): r["qty"] or 0 for r in rows})


def plan_lessons(conn, plan_id):
    return conn.execute(
        """SELECT l.*, s.id AS shipment_id, s.status AS shipment_status
           FROM plan_lessons pl JOIN lessons l ON l.id = pl.lesson_id
           LEFT JOIN shipments s ON s.plan_id = pl.plan_id AND s.lesson_id = l.id
           WHERE pl.plan_id = ? ORDER BY l.code""",
        (plan_id,),
    ).fetchall()


def lesson_materials(conn, lesson_ids):
    """站-堂用到的所有材料（含加工原料，遞迴展開）。"""
    if not lesson_ids:
        return set()
    marks = ",".join("?" * len(lesson_ids))
    ids = {r[0] for r in conn.execute(f"SELECT material_id FROM bom_lines WHERE lesson_id IN ({marks})", lesson_ids)}
    recipe_ids = {r[0] for r in conn.execute(
        f"SELECT recipe_id FROM bom_lines WHERE lesson_id IN ({marks}) AND recipe_id IS NOT NULL", lesson_ids)}
    seen = set()
    while recipe_ids - seen:
        rid = (recipe_ids - seen).pop()
        seen.add(rid)
        for r in conn.execute("SELECT raw_id FROM recipe_inputs WHERE recipe_id = ?", (rid,)):
            ids.add(r[0])
            recipe_ids |= {x[0] for x in conn.execute("SELECT id FROM recipes WHERE product_id = ?", (r[0],))}
    return ids


# 採購 / 加工需求（採購_材料暨數量列表 + 二點_加工表）------------------------

def _ranks(conn):
    """加工品排在原料前面：rank = 到最底層原料的最長距離。"""
    inputs = defaultdict(set)
    for r in conn.execute("SELECT rc.product_id, ri.raw_id FROM recipes rc JOIN recipe_inputs ri ON ri.recipe_id = rc.id"):
        inputs[r[0]].add(r[1])
    memo = {}

    def rank(mid, stack=()):
        if mid in memo:
            return memo[mid]
        if mid in stack or not inputs.get(mid):
            return 0
        memo[mid] = 1 + max(rank(x, stack + (mid,)) for x in inputs[mid])
        return memo[mid]

    return rank


def plan_deductions(conn, plan_id):
    return defaultdict(float, {r[0]: r[1] for r in conn.execute(
        "SELECT material_id, qty FROM plan_deductions WHERE plan_id = ?", (plan_id,))})


def set_plan_deductions(conn, plan_id, values, user_id=None):
    """values = {material_id: 扣除數量}。與上次的差額記入餘料帳（備料取用 / 退回）。"""
    old = plan_deductions(conn, plan_id)
    plan = conn.execute("SELECT name FROM plans WHERE id = ?", (plan_id,)).fetchone()
    for mid, qty in values.items():
        if qty < 0:
            raise BusinessError("扣除餘料不可為負數")
        delta = qty - old[mid]
        if abs(delta) < EPS:
            continue
        conn.execute(
            """INSERT INTO plan_deductions (plan_id, material_id, qty) VALUES (?, ?, ?)
               ON CONFLICT (plan_id, material_id) DO UPDATE SET qty = excluded.qty""", (plan_id, mid, qty))
        record_move(conn, mid, -delta, "plan_use", "plan", plan_id, f"{plan['name']} 取用餘料", user_id)


def room_needs(conn, plan):
    """計畫內教室端器材的需要量：留在教室跨堂沿用時取各堂最大量，否則加總。"""
    needs = {}
    for lesson in plan_lessons(conn, plan["id"]):
        rows, _ = lesson_demand(conn, plan, lesson["id"])
        for r in rows:
            if r["category"] not in ROOM_CATEGORIES:
                continue
            key = (r["material_id"], r["category"])
            n = needs.setdefault(key, {"material_id": r["material_id"], "name": r["name"], "unit": r["unit"],
                                       "category": r["category"], "qty": 0, "lessons": []})
            n["qty"] = max(n["qty"], r["qty"]) if plan["reuse_fixed"] else n["qty"] + r["qty"]
            n["lessons"].append(lesson["code"])
    return sorted(needs.values(), key=lambda n: (n["category"], n["name"]))


def room_check(conn, plan):
    """教室備料確認的狀態：每項需要量、教室回報、是否需要重新確認。"""
    head = conn.execute("SELECT rc.*, u.display_name FROM room_checks rc LEFT JOIN users u ON u.id = rc.confirmed_by"
                        " WHERE rc.plan_id = ?", (plan["id"],)).fetchone()
    saved = {(r["material_id"], r["category"]): r for r in conn.execute(
        "SELECT * FROM room_check_lines WHERE plan_id = ?", (plan["id"],))}
    items = []
    for n in room_needs(conn, plan):
        line = saved.get((n["material_id"], n["category"]))
        items.append({**n, "line": line, "changed": bool(line) and abs(line["need_qty"] - n["qty"]) > EPS})
    pending = [i for i in items if i["line"] is None or i["changed"]]
    return {"head": head, "items": items, "pending": pending,
            "confirmed": bool(head and head["confirmed_at"]) and not pending}


def save_room_check(conn, plan, ready_keys, shorts, notes, user_id=None):
    """ready_keys：勾選已備妥的 (material_id, category)；shorts／notes：{key: 值}。未勾選且未填缺少量時視為全缺。"""
    for n in room_needs(conn, plan):
        key = (n["material_id"], n["category"])
        ready = key in ready_keys
        short = 0 if ready else (shorts.get(key) if shorts.get(key) is not None else n["qty"])
        if short < 0:
            raise BusinessError("缺少數量不可為負數")
        conn.execute(
            """INSERT INTO room_check_lines (plan_id, material_id, category, need_qty, ready, short_qty, note)
               VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (plan_id, material_id, category)
               DO UPDATE SET need_qty = excluded.need_qty, ready = excluded.ready, short_qty = excluded.short_qty,
                             note = excluded.note""",
            (plan["id"], key[0], key[1], n["qty"], int(ready), min(short, n["qty"]), notes.get(key, "")))
    conn.execute(
        """INSERT INTO room_checks (plan_id, confirmed_by, confirmed_at) VALUES (?, ?, datetime('now','localtime'))
           ON CONFLICT (plan_id) DO UPDATE SET confirmed_by = excluded.confirmed_by, confirmed_at = excluded.confirmed_at""",
        (plan["id"], user_id))


def plan_requirements(conn, plan_id):
    """單一備料計畫的採購與加工需求。

    每筆採購都屬於某個備料計畫，預設不扣餘料（餘料數量常不準）；
    「扣除餘料」由行政在採購需求頁自行填寫。

    需要量 = 各站-堂出貨量（教室端器材改用教室回報的缺少量）
    加工品：淨需要（需要 − 扣除）依配方展開成原料需要，原料列入採購並註明「加工用」。
    採購數量 = 需要 − 扣除餘料 − 本計畫已下單
    """
    plan = conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
    if plan is None:
        raise BusinessError("備料計畫不存在")
    need = defaultdict(float)        # 直接出貨需要
    recipe_share = defaultdict(lambda: defaultdict(float))
    sources = defaultdict(set)
    categories = defaultdict(set)
    errors = []
    fixed_peak = defaultdict(float)
    for lesson in plan_lessons(conn, plan_id):
        rows, errs = lesson_demand(conn, plan, lesson["id"])
        errors += [f"{lesson['code']}：{e}" for e in errs]
        for r in rows:
            if r["category"] in ROOM_CATEGORIES:
                continue
            key = (r["material_id"], r["category"])
            if plan["reuse_fixed"] and r["category"] in FIXED_CATEGORIES:
                fixed_peak[key] = max(fixed_peak[key], r["qty"])
            else:
                need[r["material_id"]] += r["qty"]
            sources[r["material_id"]].add(lesson["code"])
            categories[r["material_id"]].add(r["category"])
            for rid, q in r["recipes"].items():
                recipe_share[r["material_id"]][rid] += q
    for (mid, _cat), peak in fixed_peak.items():
        need[mid] += peak
    room = room_check(conn, plan)
    for item in room["items"]:
        line = item["line"]
        if line is not None and line["short_qty"] > 0:
            need[item["material_id"]] += line["short_qty"]
            sources[item["material_id"]].add("教室回報缺少")
            categories[item["material_id"]].add(item["category"])
    if room["pending"]:
        errors.append(f"教室端器材有 {len(room['pending'])} 項尚未由教室確認，確認前不列入採購")

    deductions = plan_deductions(conn, plan_id)
    on_hand = stock_on_hand(conn)
    ordered = defaultdict(float, {r[0]: r[1] for r in conn.execute(
        """SELECT pol.material_id, SUM(pol.qty) FROM purchase_order_lines pol JOIN purchase_orders po ON po.id = pol.po_id
           WHERE po.plan_id = ? AND po.status != 'cancelled' GROUP BY pol.material_id""", (plan_id,))})
    received = defaultdict(float, {r[0]: r[1] for r in conn.execute(
        """SELECT pol.material_id, SUM(pol.received_qty) FROM purchase_order_lines pol
           JOIN purchase_orders po ON po.id = pol.po_id WHERE po.plan_id = ? AND po.status != 'cancelled'
           GROUP BY pol.material_id""", (plan_id,))})
    processed = defaultdict(float)
    finished = defaultdict(float)
    for r in conn.execute("SELECT recipe_id, status, qty FROM process_orders WHERE plan_id = ?", (plan_id,)):
        processed[r["recipe_id"]] += r["qty"]
        if r["status"] == "done":
            finished[r["recipe_id"]] += r["qty"]

    materials = {m["id"]: m for m in conn.execute("SELECT * FROM materials")}
    recipes_by_product = defaultdict(list)
    for rc in conn.execute("SELECT * FROM recipes ORDER BY id"):
        recipes_by_product[rc["product_id"]].append(rc)
    candidates = set(need)
    frontier = list(candidates)
    while frontier:
        mid = frontier.pop()
        for rc in recipes_by_product.get(mid, []):
            for ri in recipe_inputs(conn, rc["id"]):
                if ri["raw_id"] not in candidates:
                    candidates.add(ri["raw_id"])
                    frontier.append(ri["raw_id"])
    rank = _ranks(conn)
    derived = defaultdict(float)
    derived_from = defaultdict(list)
    purchase, process = [], []
    for mid in sorted(candidates, key=lambda x: (-rank(x), materials[x]["name"])):
        m = materials[mid]
        total = need[mid] + derived[mid]
        if total <= EPS:
            continue
        net = max(0.0, total - deductions[mid])
        base = {"material": m, "need": total, "direct": need[mid], "derived": derived[mid],
                "derived_from": derived_from[mid], "on_hand": on_hand[mid], "deduct": deductions[mid], "net": net,
                "lessons": sorted(sources[mid]), "categories": sorted(categories[mid])}
        options = recipes_by_product.get(mid, [])
        if options:
            share = recipe_share.get(mid, {})
            recipe = max(options, key=lambda rc: share.get(rc["id"], 0))
            qty = ceil(net)
            process.append({**base, "recipe": recipe, "qty": qty, "created": processed[recipe["id"]],
                            "finished": finished[recipe["id"]], "to_create": max(0, qty - processed[recipe["id"]])})
            for ri in recipe_inputs(conn, recipe["id"]):
                if ri["raw_id"] == mid:
                    continue  # 原料含產物本身（檢查／分裝）：產物照常採購
                q = ceil(qty * ri["qty_per_unit"])
                derived[ri["raw_id"]] += q
                derived_from[ri["raw_id"]].append({"name": m["name"], "qty": q})
            if not recipe["self_input"]:
                continue
        buy = ceil(net)
        purchase.append({**base, "qty": buy, "ordered": ordered[mid], "received": received[mid],
                         "to_buy": max(0, buy - ordered[mid])})
    purchase.sort(key=lambda r: (r["material"]["supplier"] or "\uffff", r["material"]["name"]))
    return {"plan": plan, "purchase": purchase, "process": process, "errors": errors, "room": room}


# 加工單（二點_加工表）------------------------------------------------------

def create_process_order(conn, recipe_id, qty, due_date="", user_id=None, note="", plan_id=None):
    if qty <= 0:
        raise BusinessError("加工數量必須大於 0")
    if not conn.execute("SELECT 1 FROM recipe_inputs WHERE recipe_id = ?", (recipe_id,)).fetchone():
        raise BusinessError("此配方尚未設定原料")
    cur = conn.execute(
        "INSERT INTO process_orders (recipe_id, qty, due_date, created_by, note, plan_id) VALUES (?, ?, ?, ?, ?, ?)",
        (recipe_id, qty, due_date, user_id, note, plan_id),
    )
    return cur.lastrowid


def complete_process(conn, order_ids, user_id=None):
    """加工完成（可一次多張）。加工品直接隨備料計畫出貨，不另外入庫。"""
    order_ids = [int(x) for x in order_ids]
    if not order_ids:
        raise BusinessError("請先勾選要完成的加工單")
    done = 0
    for oid in order_ids:
        row = conn.execute("SELECT status FROM process_orders WHERE id = ?", (oid,)).fetchone()
        if row is None or row["status"] == "done":
            continue
        conn.execute("UPDATE process_orders SET status = 'done', good_qty = qty, confirmed_by = ? WHERE id = ?",
                     (user_id, oid))
        done += 1
    if not done:
        raise BusinessError("勾選的加工單都已完成")
    return done


def reopen_process(conn, order_id):
    conn.execute("UPDATE process_orders SET status = 'todo', good_qty = NULL, confirmed_by = NULL WHERE id = ?",
                 (order_id,))


# 出貨單（二點+三點_出貨單）-------------------------------------------------

def create_shipment(conn, plan_id, lesson_id, user_id=None):
    existing = conn.execute(
        "SELECT * FROM shipments WHERE plan_id = ? AND lesson_id = ?", (plan_id, lesson_id)
    ).fetchone()
    if existing and existing["status"] != "draft":
        return existing["id"]
    plan = conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
    if not plan_categories(plan):
        raise BusinessError("此計畫尚未勾選任何「所需採購分類」")
    rows, errors = lesson_demand(conn, plan, lesson_id)
    # 教室端器材不照總表出貨，只出教室回報缺少的部分（整個計畫只出一次）
    rows = [r for r in rows if r["category"] not in ROOM_CATEGORIES]
    marks = ",".join("?" * len(ROOM_CATEGORIES))
    room_sent = conn.execute(
        f"""SELECT 1 FROM shipment_lines sl JOIN shipments s ON s.id = sl.shipment_id
            WHERE s.plan_id = ? AND s.id != ? AND sl.category IN ({marks})""",
        (plan_id, existing["id"] if existing else 0, *ROOM_CATEGORIES)).fetchone()
    if not room_sent:
        for item in room_check(conn, plan)["items"]:
            line = item["line"]
            if line is not None and line["short_qty"] > 0:
                rows.append({"material_id": item["material_id"], "category": item["category"],
                             "qty": line["short_qty"], "remark": "教室回報缺少" + (f"：{line['note']}" if line["note"] else "")})
    if not rows:
        raise BusinessError("沒有可出貨的材料（請確認分類勾選與總表資料）" + ("：" + "；".join(errors) if errors else ""))
    if plan["reuse_fixed"]:
        shipped = shipped_fixed(conn, plan_id, existing["id"] if existing else None)
        for r in rows:
            if r["category"] in FIXED_CATEGORIES and r["category"] not in ROOM_CATEGORIES:
                already = shipped[(r["material_id"], r["category"])]
                if already:
                    r["remark"] = "；".join(x for x in (f"本計畫已出貨 {fmt(already)}，補差額", r["remark"]) if x)
                r["qty"] = max(0, r["qty"] - already)
        rows = [r for r in rows if r["qty"] > 0]
        if not rows:
            raise BusinessError("本堂所需材料皆已於本計畫先前出貨，不需再出貨")
    if existing:
        sid = existing["id"]
        conn.execute("DELETE FROM shipment_lines WHERE shipment_id = ?", (sid,))
    else:
        sid = conn.execute(
            "INSERT INTO shipments (plan_id, lesson_id, created_by) VALUES (?, ?, ?)", (plan_id, lesson_id, user_id)
        ).lastrowid
    for r in rows:
        conn.execute(
            "INSERT INTO shipment_lines (shipment_id, material_id, category, planned_qty, remark) VALUES (?, ?, ?, ?, ?)",
            (sid, r["material_id"], r["category"], r["qty"], r["remark"]),
        )
    return sid


def ship_shipment(conn, shipment_id, packed=None, user_id=None):
    """清點出貨：packed = {line_id: qty}，未填者以出貨量計。出貨品屬於本計畫，不扣餘料。"""
    s = conn.execute("SELECT * FROM shipments WHERE id = ?", (shipment_id,)).fetchone()
    if s["status"] != "draft":
        raise BusinessError("此出貨單已出貨")
    packed = packed or {}
    lines = conn.execute("SELECT * FROM shipment_lines WHERE shipment_id = ?", (shipment_id,)).fetchall()
    qtys = {line["id"]: packed.get(line["id"], line["planned_qty"]) for line in lines}
    for line in lines:
        if qtys[line["id"]] < 0:
            raise BusinessError("清點數量不可為負數")
    for line in lines:
        conn.execute("UPDATE shipment_lines SET packed_qty = ? WHERE id = ?", (qtys[line["id"]], line["id"]))
    conn.execute(
        "UPDATE shipments SET status = 'shipped', shipped_by = ?, shipped_at = datetime('now','localtime') WHERE id = ?",
        (user_id, shipment_id),
    )


def receive_shipment(conn, shipment_id, received_line_ids, user_id=None):
    """教室簽收：勾選實際收到的品項。"""
    s = conn.execute("SELECT * FROM shipments WHERE id = ?", (shipment_id,)).fetchone()
    if s["status"] != "shipped":
        raise BusinessError("只有「已出貨」的出貨單可以確認收貨")
    received_line_ids = set(received_line_ids)
    for line in conn.execute("SELECT id FROM shipment_lines WHERE shipment_id = ?", (shipment_id,)).fetchall():
        conn.execute("UPDATE shipment_lines SET received = ? WHERE id = ?", (int(line["id"] in received_line_ids), line["id"]))
    conn.execute(
        "UPDATE shipments SET status = 'received', received_by = ?, received_at = datetime('now','localtime') WHERE id = ?",
        (user_id, shipment_id),
    )


# 教室現場備料表 -------------------------------------------------------------

def prep_sheet(conn, lesson_id, students, season=""):
    """單一教室的備料表：材料+分類+用量設定相同的列合併，文字欄位串接。"""
    lines = conn.execute(
        """SELECT b.*, m.name, m.unit FROM bom_lines b JOIN materials m ON m.id = b.material_id
           WHERE b.lesson_id = ? ORDER BY b.seq, b.id""",
        (lesson_id,),
    ).fetchall()
    groups = {}
    errors = []
    for line in lines:
        if not usage_included(line["usage"], season):
            continue
        qty, err = prep_line_qty(line, students)
        if err:
            errors.append(f"{line['name']}（{line['experiment']}）：{err}")
            continue
        key = (line["material_id"], line["category"], line["group_size"], line["per_group"], line["per_class"])
        g = groups.setdefault(key, {
            "name": line["name"], "unit": line["unit"], "category": line["category"], "qty": qty,
            "prep_title": line["prep_title"], "experiment": [], "pre_class": [], "post_class": [], "remark": [],
        })
        for field in ("experiment", "pre_class", "post_class", "remark"):
            if line[field] and line[field] not in g[field]:
                g[field].append(line[field])
    rows = []
    for g in groups.values():
        for field in ("experiment", "pre_class", "post_class", "remark"):
            g[field] = "；".join(g[field])
        g["qty"] = ceil(g["qty"])
        rows.append(g)
    rows.sort(key=lambda g: (g["experiment"], g["prep_title"]))
    return rows, errors


# 盤點（一點_庫存表）--------------------------------------------------------

def create_stocktake(conn, stocktake_date, user_id=None, note="", material_ids=None, counted=None):
    cur = conn.execute("INSERT INTO stocktakes (date, user_id, note) VALUES (?, ?, ?)", (stocktake_date, user_id, note))
    st_id = cur.lastrowid
    on_hand = stock_on_hand(conn)
    counted = counted or {}
    rows = conn.execute("SELECT id FROM materials WHERE active = 1 ORDER BY location, name").fetchall()
    for m in rows:
        if material_ids is not None and m["id"] not in material_ids:
            continue
        conn.execute(
            "INSERT INTO stocktake_lines (stocktake_id, material_id, system_qty, counted_qty) VALUES (?, ?, ?, ?)",
            (st_id, m["id"], on_hand[m["id"]], counted.get(m["id"])),
        )
    return st_id


def post_stocktake(conn, stocktake_id, user_id=None):
    st = conn.execute("SELECT * FROM stocktakes WHERE id = ?", (stocktake_id,)).fetchone()
    if st["status"] != "draft":
        raise BusinessError("此盤點單已過帳")
    for line in conn.execute(
        "SELECT * FROM stocktake_lines WHERE stocktake_id = ? AND counted_qty IS NOT NULL", (stocktake_id,)
    ).fetchall():
        record_move(conn, line["material_id"], line["counted_qty"] - line["system_qty"], "adjust", "stocktake",
                    stocktake_id, f"盤點 {st['date']}", user_id)
    conn.execute("UPDATE stocktakes SET status = 'posted' WHERE id = ?", (stocktake_id,))


# 教室共用器材 ---------------------------------------------------------------

def create_equipment_check(conn, classroom_id, check_date, counts, user_id=None, note=""):
    """counts = {material_id: (good, damaged, missing, note)}"""
    check_id = conn.execute(
        "INSERT INTO equipment_checks (classroom_id, date, user_id, note) VALUES (?, ?, ?, ?)",
        (classroom_id, check_date, user_id, note),
    ).lastrowid
    for mid, (good, damaged, missing, line_note) in counts.items():
        conn.execute(
            """INSERT INTO equipment_check_lines (check_id, material_id, good_qty, damaged_qty, missing_qty, note)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (check_id, mid, good, damaged, missing, line_note),
        )
    return check_id


def equipment_status(conn, classroom_id=None):
    params, where = [], ""
    if classroom_id is not None:
        where, params = "WHERE ce.classroom_id = ?", [classroom_id]
    rows = conn.execute(
        f"""SELECT ce.classroom_id, c.name AS classroom, ce.material_id, m.code, m.name, m.unit, ce.standard_qty,
                   (SELECT MAX(id) FROM equipment_checks ec WHERE ec.classroom_id = ce.classroom_id) AS last_check
            FROM classroom_equipment ce JOIN classrooms c ON c.id = ce.classroom_id
            JOIN materials m ON m.id = ce.material_id {where} ORDER BY c.name, m.name""",
        params,
    ).fetchall()
    result = []
    for r in rows:
        line = check = None
        if r["last_check"]:
            check = conn.execute("SELECT * FROM equipment_checks WHERE id = ?", (r["last_check"],)).fetchone()
            line = conn.execute(
                "SELECT * FROM equipment_check_lines WHERE check_id = ? AND material_id = ?",
                (r["last_check"], r["material_id"]),
            ).fetchone()
        result.append({
            **dict(r),
            "check_date": check["date"] if check else None,
            "line_id": line["id"] if line else None,
            "good": line["good_qty"] if line else None,
            "damaged": line["damaged_qty"] if line else None,
            "missing": line["missing_qty"] if line else None,
            "line_note": line["note"] if line else "",
            "shortfall": max(0, r["standard_qty"] - line["good_qty"]) if line else 0,
            "replenished": bool(line["replenished"]) if line else False,
        })
    return result


def replenish_equipment(conn, line_id, user_id=None):
    line = conn.execute(
        """SELECT ecl.*, ec.classroom_id, c.name AS classroom FROM equipment_check_lines ecl
           JOIN equipment_checks ec ON ec.id = ecl.check_id JOIN classrooms c ON c.id = ec.classroom_id
           WHERE ecl.id = ?""",
        (line_id,),
    ).fetchone()
    if line["replenished"]:
        raise BusinessError("此項目已撥補")
    std = conn.execute(
        "SELECT standard_qty FROM classroom_equipment WHERE classroom_id = ? AND material_id = ?",
        (line["classroom_id"], line["material_id"]),
    ).fetchone()
    need = max(0, std["standard_qty"] - line["good_qty"])
    if need == 0:
        raise BusinessError("此項目不需撥補")
    record_move(conn, line["material_id"], -need, "equip_out", "equipment_check", line["check_id"],
                f"撥補 {line['classroom']}", user_id)
    conn.execute("UPDATE equipment_check_lines SET replenished = 1, good_qty = good_qty + ? WHERE id = ?", (need, line_id))


# 儀表板 -------------------------------------------------------------------

# 採購單 ------------------------------------------------------------------

PO_STATUS = {"ordered": "已下單", "received": "已到貨", "cancelled": "已取消"}


def create_purchase_orders(conn, items, user_id=None, note="", plan_id=None):
    """items = {material_id: qty}；依材料的廠商分成多張採購單，回傳採購單 id 清單。"""
    by_supplier = defaultdict(dict)
    for mid, qty in items.items():
        if qty <= 0:
            continue
        m = conn.execute("SELECT supplier FROM materials WHERE id = ?", (mid,)).fetchone()
        if m is None:
            raise BusinessError("材料不存在")
        by_supplier[m["supplier"].strip()][mid] = qty
    if not by_supplier:
        raise BusinessError("請至少勾選一項並填寫數量")
    ids = []
    for supplier in sorted(by_supplier):
        po = conn.execute("INSERT INTO purchase_orders (supplier, note, created_by, plan_id) VALUES (?, ?, ?, ?)",
                          (supplier, note, user_id, plan_id)).lastrowid
        for mid, qty in by_supplier[supplier].items():
            conn.execute("INSERT INTO purchase_order_lines (po_id, material_id, qty) VALUES (?, ?, ?)", (po, mid, qty))
        ids.append(po)
    return ids


def receive_purchase_order(conn, po_id, received, user_id=None):
    """received = {line_id: 本次到貨數量}；登記到貨，全部到齊時採購單完成。

    採購品屬於該備料計畫，直接用於備料與出貨，不計入餘料。"""
    po = conn.execute("SELECT * FROM purchase_orders WHERE id = ?", (po_id,)).fetchone()
    if po is None or po["status"] != "ordered":
        raise BusinessError("只有「已下單」的採購單可以登記到貨")
    lines = {r["id"]: r for r in conn.execute("SELECT * FROM purchase_order_lines WHERE po_id = ?", (po_id,))}
    total = 0
    for line_id, qty in received.items():
        line = lines.get(line_id)
        if line is None or qty <= 0:
            continue
        conn.execute("UPDATE purchase_order_lines SET received_qty = received_qty + ? WHERE id = ?", (qty, line_id))
        total += 1
    if not total:
        raise BusinessError("請填寫到貨數量")
    remaining = conn.execute(
        "SELECT COUNT(*) FROM purchase_order_lines WHERE po_id = ? AND received_qty < qty - ?", (po_id, EPS)
    ).fetchone()[0]
    if not remaining:
        conn.execute("UPDATE purchase_orders SET status = 'received', received_by = ?, received_at = datetime('now','localtime')"
                     " WHERE id = ?", (user_id, po_id))
    return not remaining


# 資料健檢 ----------------------------------------------------------------

def health_checks(conn):
    """總表與主檔的資料問題清單。每項：severity（error/warn/info）、title、hint、items。"""
    checks = []

    def add(severity, title, hint, items):
        if items:
            checks.append({"severity": severity, "title": title, "hint": hint, "items": items})

    line_sql = """SELECT b.id, b.lesson_id, l.code, b.experiment, m.name, m.id AS material_id, b.category
                  FROM bom_lines b JOIN lessons l ON l.id = b.lesson_id JOIN materials m ON m.id = b.material_id"""
    add("error", "無法計算數量的總表列", "「幾人一組」與「單班數量」都是 0，這列不會出貨也不會採購。",
        [dict(r) for r in conn.execute(line_sql + " WHERE b.group_size = 0 AND b.per_class = 0 ORDER BY l.code, b.seq")])
    add("error", "加工配方沒有原料", "加工時無法扣原料，採購需求也不會算到原料。",
        [dict(r) for r in conn.execute(
            """SELECT rc.id AS recipe_id, rc.title, m.name FROM recipes rc JOIN materials m ON m.id = rc.product_id
               WHERE rc.self_input = 0 AND NOT EXISTS (SELECT 1 FROM recipe_inputs ri WHERE ri.recipe_id = rc.id)
               ORDER BY m.name""")])
    add("warn", "實驗名稱只寫「禮物」", "不會依季度篩選；請改為「禮物-常態」（春／秋季班）或「禮物-營隊」（夏／冬令營）。",
        [dict(r) for r in conn.execute(line_sql + " WHERE b.usage = 'gift' ORDER BY l.code, b.seq")])
    multi = conn.execute(
        """SELECT m.id AS material_id, m.name, GROUP_CONCAT(DISTINCT b.category) AS cats,
                  GROUP_CONCAT(DISTINCT l.code) AS codes
           FROM bom_lines b JOIN materials m ON m.id = b.material_id JOIN lessons l ON l.id = b.lesson_id
           GROUP BY m.id HAVING COUNT(DISTINCT b.category) > 1 ORDER BY m.name""").fetchall()
    add("warn", "同一材料被填成不同分類", "分類決定數量公式（固定量或依人數），請確認是否刻意。",
        [dict(r) for r in multi])
    groups = defaultdict(list)
    for m in conn.execute("SELECT id, name FROM materials"):
        groups[normalize_name(m["name"])].append(m)
    add("warn", "疑似同物異名", "名稱只差空白、底線、全半形或括號；到材料頁「合併」，之後匯入會自動對應。",
        [{"material_id": g[0]["id"], "name": "、".join(m["name"] for m in g)} for g in groups.values() if len(g) > 1])
    add("warn", "加工品名稱但沒有配方", "品名含「（已○○）」卻沒有加工配方，採購時會被當成直接採購。",
        [{"material_id": m["id"], "name": m["name"]} for m in conn.execute(
            "SELECT * FROM materials m WHERE active = 1 AND NOT EXISTS (SELECT 1 FROM recipes WHERE product_id = m.id)")
         if PROCESS_SUFFIX.search(m["name"])])
    add("info", "沒有任何總表列的站-堂", "",
        [dict(r) for r in conn.execute(
            "SELECT id AS lesson_id, code AS name FROM lessons l WHERE NOT EXISTS (SELECT 1 FROM bom_lines WHERE lesson_id = l.id)")])
    unused = conn.execute(
        """SELECT id AS material_id, name FROM materials m WHERE active = 1
           AND NOT EXISTS (SELECT 1 FROM bom_lines WHERE material_id = m.id)
           AND NOT EXISTS (SELECT 1 FROM recipe_inputs WHERE raw_id = m.id)
           AND NOT EXISTS (SELECT 1 FROM classroom_equipment WHERE material_id = m.id)
           AND COALESCE((SELECT SUM(qty) FROM stock_moves WHERE material_id = m.id), 0) = 0 ORDER BY name""").fetchall()
    add("info", "沒有被使用的材料", "不在任何總表、配方或教室配置中，也沒有庫存；可考慮停用。", [dict(r) for r in unused])
    no_loc = conn.execute("SELECT COUNT(*) FROM materials WHERE active = 1 AND location = ''").fetchone()[0]
    no_sup = conn.execute("SELECT COUNT(*) FROM materials WHERE active = 1 AND supplier = ''").fetchone()[0]
    add("info", "主檔待補資料", "儲位方便盤點與撿貨；廠商用於自動分張採購單。",
        [{"name": f"{no_loc} 種材料未填儲位"}] * bool(no_loc) + [{"name": f"{no_sup} 種材料未填廠商"}] * bool(no_sup))
    return checks


# 時程 --------------------------------------------------------------------

def _shift(day, n):
    return (date.fromisoformat(day) + timedelta(days=n)).isoformat()


def plan_schedule(conn, plan, req=None):
    """各站-堂依上課日期倒推的里程碑與完成狀態。"""
    lessons = conn.execute(
        """SELECT l.id, l.code, l.title, pl.class_date, s.id AS shipment_id, s.status AS shipment_status
           FROM plan_lessons pl JOIN lessons l ON l.id = pl.lesson_id
           LEFT JOIN shipments s ON s.plan_id = pl.plan_id AND s.lesson_id = l.id
           WHERE pl.plan_id = ? ORDER BY pl.class_date IS NULL, pl.class_date, l.code""", (plan["id"],)).fetchall()
    if req is None:
        req = plan_requirements(conn, plan["id"])
    need_purchase = {r["material"]["id"] for r in req["purchase"] if r["to_buy"] > 0}
    need_process = {r["material"]["id"] for r in req["process"] if r["finished"] + EPS < r["qty"]}
    today_s = today()
    result = []
    for l in lessons:
        shipped = l["shipment_status"] in ("shipped", "received")
        mats = lesson_materials(conn, [l["id"]]) if not shipped else set()
        p_cnt, w_cnt = len(mats & need_purchase), len(mats & need_process)
        steps = []
        if l["class_date"]:
            d = l["class_date"]
            steps = [
                {"key": "purchase", "label": "採購到貨", "date": _shift(d, -plan["purchase_lead"]), "done": shipped or not p_cnt,
                 "detail": f"{p_cnt} 項待採購" if p_cnt and not shipped else ""},
                {"key": "process", "label": "加工完成", "date": _shift(d, -plan["process_lead"]), "done": shipped or not w_cnt,
                 "detail": f"{w_cnt} 項待加工" if w_cnt and not shipped else ""},
                {"key": "ship", "label": "出貨", "date": _shift(d, -plan["ship_lead"]), "done": shipped,
                 "detail": "" if shipped else ("出貨單草稿" if l["shipment_id"] else "未產生出貨單")},
                {"key": "receive", "label": "教室簽收", "date": d, "done": l["shipment_status"] == "received", "detail": ""},
            ]
            for st in steps:
                st["overdue"] = not st["done"] and st["date"] < today_s
                st["soon"] = not st["done"] and not st["overdue"] and st["date"] <= _shift(today_s, 7)
        result.append({**dict(l), "steps": steps})
    return result


def upcoming_tasks(conn, days=7):
    """所有未結案計畫中，已逾期或 days 天內到期、尚未完成的里程碑。"""
    tasks = []
    plans = conn.execute("SELECT * FROM plans WHERE status != 'closed'").fetchall()
    if not plans or not conn.execute(
            "SELECT 1 FROM plan_lessons pl JOIN plans p ON p.id = pl.plan_id WHERE p.status != 'closed'"
            " AND pl.class_date IS NOT NULL").fetchone():
        return tasks
    for plan in plans:
        for l in plan_schedule(conn, plan):
            for st in l["steps"]:
                if st["overdue"] or (not st["done"] and st["date"] <= _shift(today(), days)):
                    tasks.append({"plan_id": plan["id"], "plan": plan["name"], "lesson_id": l["id"], "code": l["code"],
                                  "shipment_id": l["shipment_id"], **st})
    return sorted(tasks, key=lambda t: t["date"])


def copy_plan(conn, plan_id, name, year=None, season=None, shift_days=None, user_id=None):
    """複製計畫的參數與站-堂；上課日期可整批平移（None 表示不帶日期）。"""
    src = conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
    if src is None:
        raise BusinessError("計畫不存在")
    cols = ["classroom_id", "room_count", "capacity", "class_count", "total_students", "teacher_count", "categories",
            "reuse_fixed", "purchase_lead", "process_lead", "ship_lead", "note"]
    values = [src[c] for c in cols]
    new_id = conn.execute(
        f"INSERT INTO plans (name, year, season, status, created_by, {', '.join(cols)}) VALUES (?, ?, ?, 'draft', ?, "
        f"{', '.join('?' * len(cols))})",
        [name, year if year is not None else src["year"], season if season is not None else src["season"], user_id, *values],
    ).lastrowid
    for pl in conn.execute("SELECT * FROM plan_lessons WHERE plan_id = ?", (plan_id,)).fetchall():
        d = _shift(pl["class_date"], shift_days) if pl["class_date"] and shift_days is not None else None
        conn.execute("INSERT INTO plan_lessons (plan_id, lesson_id, class_date) VALUES (?, ?, ?)", (new_id, pl["lesson_id"], d))
    return new_id


def close_plan(conn, plan_id):
    """結案：未出貨的出貨單一併刪除，未完成的加工單取消。"""
    conn.execute("DELETE FROM shipments WHERE plan_id = ? AND status = 'draft'", (plan_id,))
    conn.execute("DELETE FROM process_orders WHERE plan_id = ? AND status != 'done'", (plan_id,))
    conn.execute("UPDATE plans SET status = 'closed' WHERE id = ?", (plan_id,))


def dashboard(conn):
    open_plans = conn.execute("SELECT * FROM plans WHERE status != 'closed' ORDER BY id DESC").fetchall()
    plan_rows = []
    for plan in open_plans:
        req = plan_requirements(conn, plan["id"])
        plan_rows.append({
            "plan": plan,
            "to_purchase": sum(1 for r in req["purchase"] if r["to_buy"] > 0),
            "to_process": sum(1 for r in req["process"] if r["finished"] + EPS < r["qty"]),
            "room_confirmed": req["room"]["confirmed"], "room_items": len(req["room"]["items"]),
        })
    pending = conn.execute(
        """SELECT p.id AS plan_id, p.name AS plan, l.id AS lesson_id, l.code, s.id AS shipment_id, s.status
           FROM plans p JOIN plan_lessons pl ON pl.plan_id = p.id JOIN lessons l ON l.id = pl.lesson_id
           LEFT JOIN shipments s ON s.plan_id = p.id AND s.lesson_id = l.id
           WHERE p.status = 'active' AND (s.id IS NULL OR s.status != 'received')
           ORDER BY p.id, l.code"""
    ).fetchall()
    open_process = conn.execute(
        """SELECT po.*, m.name, m.unit, rc.title, p.name AS plan_name FROM process_orders po
           JOIN recipes rc ON rc.id = po.recipe_id JOIN materials m ON m.id = rc.product_id
           LEFT JOIN plans p ON p.id = po.plan_id WHERE po.status != 'done' ORDER BY po.due_date, po.id"""
    ).fetchall()
    to_sign = conn.execute(
        """SELECT s.id, p.name AS plan, l.code FROM shipments s JOIN plans p ON p.id = s.plan_id
           JOIN lessons l ON l.id = s.lesson_id WHERE s.status = 'shipped' AND p.status != 'closed' ORDER BY s.id"""
    ).fetchall()
    equipment = [e for e in equipment_status(conn) if e["shortfall"] > 0 and not e["replenished"]]
    return {
        "plans": plan_rows,
        "pending": pending,
        "open_process": open_process,
        "to_sign": to_sign,
        "room_pending": [r for r in plan_rows if r["room_items"] and not r["room_confirmed"]],
        "equipment": equipment,
        "tasks": upcoming_tasks(conn),
        "health": _health_counts(conn),
        "open_pos": conn.execute("SELECT COUNT(*) FROM purchase_orders WHERE status = 'ordered'").fetchone()[0],
    }


def _health_counts(conn):
    counts = defaultdict(int)
    for c in health_checks(conn):
        counts[c["severity"]] += len(c["items"])
    return dict(counts)


def today():
    return date.today().isoformat()


def days_from_today(n):
    return (date.today() + timedelta(days=n)).isoformat()

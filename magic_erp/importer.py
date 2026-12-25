"""匯入「材料總表」Excel（.xlsm / .xlsx）。

讀取：
  總表 ver.2       → 站-堂、材料主檔、總表列、加工配方（必要）
  教室備料資訊     → 若有填人數參數，可選擇一併建立備料計畫
  一點_庫存表      → 若有填庫存量，可選擇一併建立盤點單（草稿，確認後再過帳）

同一個站-堂重複匯入時，以新檔案的總表取代舊的總表列（材料主檔與配方保留並更新）。
"""

import re
from datetime import datetime

import openpyxl

from . import services as svc

HEADERS = {
    "實驗名稱": "experiment",
    "材料項目": "name",
    "材料分類": "category",
    "幾人一組": "group_size",
    "單組數量": "per_group",
    "單班數量": "per_class",
    "產物計數單位": "unit",
    "計數單位": "unit",
    "多備數量": "extra",
    "是否需加工": "needs_process",
    "原料名稱": "raw_name",
    "原料數量/每1單位產物": "raw_qty",
    "原料計數單位": "raw_unit",
    "加工標題": "process_title",
    "加工方法": "process_method",
    "備料標題": "prep_title",
    "課前備料": "pre_class",
    "課後處理": "post_class",
    "備註": "remark",
    "採購備註": "purchase_note",
}
NUMERIC = ("group_size", "per_group", "per_class", "extra")
TEXT_FIELDS = ("prep_title", "pre_class", "post_class", "remark", "purchase_note")


def _text(value):
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def _header_key(value):
    return re.sub(r"\s+", "", _text(value))


def _find_sheet(wb, prefix):
    for ws in wb.worksheets:
        if ws.title.replace(" ", "").startswith(prefix):
            return ws
    return None


def _header_row(ws):
    for r in range(1, 31):
        cols = {}
        for c in range(1, ws.max_column + 1):
            key = HEADERS.get(_header_key(ws.cell(r, c).value))
            if key and key not in cols:
                cols[key] = c
        if "name" in cols and "category" in cols:
            return r, cols
    return None, None


def read_workbook(fileobj, filename):
    """只讀檔、不寫資料庫，回傳解析結果與檔案層級的錯誤。"""
    result = {"filename": filename, "lesson_code": "", "rows": [], "errors": [], "warnings": [],
              "params": {}, "categories": [], "stock": {}}
    try:
        wb = openpyxl.load_workbook(fileobj, data_only=True)
    except Exception as exc:  # noqa: BLE001 - 任何解析錯誤都回報給使用者
        result["errors"].append(f"無法開啟檔案：{exc}")
        return result

    ws = _find_sheet(wb, "總表")
    if ws is None:
        result["errors"].append("找不到「總表 ver.2」工作表")
        return result
    code = _text(ws["A3"].value)
    if not re.fullmatch(r"\d+-\d+", code):
        m = re.search(r"(\d+-\d+)", filename)
        if m:
            result["warnings"].append(f"總表 A3 未填站-堂，改用檔名中的「{m.group(1)}」")
            code = m.group(1)
        else:
            result["errors"].append("總表 A3 沒有站-堂（課號），檔名中也找不到")
            return result
    result["lesson_code"] = code

    header, cols = _header_row(ws)
    if header is None:
        result["errors"].append("總表找不到表頭列（需要「材料項目」「材料分類」等欄位）")
        return result
    for r in range(header + 1, ws.max_row + 1):
        row = {k: ws.cell(r, c).value for k, c in cols.items()}
        if not _text(row.get("name")):
            continue
        row["row"] = r
        result["rows"].append(row)

    info = _find_sheet(wb, "教室備料資訊")
    if info is not None:
        for r in range(1, min(info.max_row, 40) + 1):
            label = _text(info.cell(r, 1).value)
            if label:
                result["params"][label] = info.cell(r, 2).value
            cat = _text(info.cell(r, 5).value)
            if cat in svc.CATEGORIES and info.cell(r, 4).value is True:
                result["categories"].append(cat)

    stock = _find_sheet(wb, "一點_庫存表")
    if stock is not None:
        for r in range(6, stock.max_row + 1):
            name, qty = _text(stock.cell(r, 1).value), stock.cell(r, 2).value
            if name and isinstance(qty, (int, float)) and not isinstance(qty, bool):
                result["stock"][name] = float(qty)
    return result


def _num(value, field, label):
    if value is None or _text(value) == "":
        return 0.0
    if isinstance(value, bool):
        raise ValueError(f"{label}「{field}」不是數字")
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label}「{field}」不是數字：{value!r}")


def import_parsed(conn, parsed, user_id=None, create_plan=False):
    """把 read_workbook() 的結果寫入資料庫。回傳報告 dict。"""
    report = {
        "filename": parsed["filename"], "lesson": parsed["lesson_code"], "rows": len(parsed["rows"]),
        "lines": 0, "materials_created": [], "recipes_created": [], "warnings": list(parsed["warnings"]),
        "errors": list(parsed["errors"]), "plan_id": None, "stock": parsed["stock"],
        "suggestions": [], "aliased": [], "converted": [],
    }
    if parsed["errors"]:
        return report

    lesson = conn.execute("SELECT * FROM lessons WHERE code = ?", (parsed["lesson_code"],)).fetchone()
    if lesson:
        lesson_id = lesson["id"]
        if conn.execute("SELECT 1 FROM shipments WHERE lesson_id = ? AND status = 'draft'", (lesson_id,)).fetchone():
            report["warnings"].append("此站-堂已有待出貨的出貨單，總表更新後請到出貨單按「重新計算」")
    else:
        lesson_id = conn.execute("INSERT INTO lessons (code) VALUES (?)", (parsed["lesson_code"],)).lastrowid
    conn.execute(
        "UPDATE lessons SET source_file = ?, imported_at = ? WHERE id = ?",
        (parsed["filename"], datetime.now().strftime("%Y-%m-%d %H:%M"), lesson_id),
    )

    seen_suggestions = set()

    def suggest(kind, **data):
        key = (kind, *data.values())
        if key not in seen_suggestions:
            seen_suggestions.add(key)
            report["suggestions"].append({"type": kind, **data})

    def material(name, unit, label):
        """回傳 (材料, 換算倍數)。依序比對品名、別名，找不到才新增。"""
        m = svc.find_material(conn, name)
        if m is None:
            m, _ = svc.get_or_create_material(conn, name, unit)
            report["materials_created"].append(name)
            for s in svc.similar_materials(conn, name, m["id"]):
                report["warnings"].append(f"{label}「{name}」與既有材料「{s['name']}」疑似同物異名，請確認是否需要合併")
                suggest("alias", name=name, target_id=s["id"], target_name=s["name"])
            return m, 1.0
        if m["name"] != name.strip() and name.strip() not in report["aliased"]:
            report["aliased"].append(name.strip())
        factor = svc.unit_factor(conn, m, unit)
        if factor is None:
            report["warnings"].append(f"{label}「{name}」單位為「{unit}」，與材料主檔「{m['unit']}」不同，沿用主檔單位（未換算）")
            suggest("unit", material_id=m["id"], name=m["name"], unit=unit.strip(), master_unit=m["unit"])
            return m, 1.0
        if factor != 1 and f"{m['name']}（{unit}）" not in report["converted"]:
            report["converted"].append(f"{m['name']}（{unit}）")
        return m, factor

    lines = {}
    touched_recipes = set()
    for row in parsed["rows"]:
        label = f"第 {row['row']} 列"
        name = _text(row.get("name"))
        category = _text(row.get("category"))
        if category not in svc.CATEGORIES:
            report["errors"].append(f"{label}「{name}」材料分類「{category}」不是 6 種分類之一，已略過")
            continue
        try:
            nums = {f: _num(row.get(f), f, label) for f in NUMERIC}
        except ValueError as exc:
            report["errors"].append(f"{exc}（{name}），已略過")
            continue
        if nums["group_size"] == 0 and nums["per_class"] == 0:
            report["warnings"].append(f"{label}「{name}」幾人一組與單班數量皆為 0，此列無法計算數量")
        product, pf = material(name, _text(row.get("unit")), label)
        if pf != 1:
            # 以其他單位填寫：數量換算成主檔單位；耗材類的多備是百分比或班份，不換算
            nums["per_group"] *= pf
            nums["per_class"] *= pf
            if category in svc.FIXED_CATEGORIES:
                nums["extra"] *= pf
        if row.get("purchase_note") and not product["purchase_note"]:
            conn.execute("UPDATE materials SET purchase_note = ? WHERE id = ?", (_text(row["purchase_note"]), product["id"]))

        recipe_id = None
        if _text(row.get("needs_process")).upper() == "O":
            raw_name = _text(row.get("raw_name"))
            title = _text(row.get("process_title")) or name
            recipe_id, created = svc.get_or_create_recipe(conn, product["id"], title, _text(row.get("process_method")))
            if created:
                report["recipes_created"].append(f"{name}（{title}）")
            if recipe_id not in touched_recipes:
                touched_recipes.add(recipe_id)
                old = {r["name"] for r in svc.recipe_inputs(conn, recipe_id)}
                conn.execute("DELETE FROM recipe_inputs WHERE recipe_id = ?", (recipe_id,))
                conn.execute("UPDATE recipes SET self_input = 0 WHERE id = ?", (recipe_id,))
                report.setdefault("_old_inputs", {})[recipe_id] = (title, name, old)
            try:
                raw_qty = _num(row.get("raw_qty"), "原料數量", label)
            except ValueError as exc:
                raw_qty = 0
                report["warnings"].append(str(exc))
            if not raw_name or raw_name == "-" or raw_qty <= 0:
                report["warnings"].append(f"{label}「{name}」標示需加工，但原料名稱或原料數量未填，配方缺少此原料")
            else:
                raw, rf = material(raw_name, _text(row.get("raw_unit")), f"{label} 原料")
                raw_qty = raw_qty * rf / pf
                if raw["id"] == product["id"]:
                    conn.execute("UPDATE recipes SET self_input = 1 WHERE id = ?", (recipe_id,))
                    report["warnings"].append(
                        f"{label}「{name}」原料為產物本身，視為「採購後再加工（檢查／分裝）」：產物照常採購，加工只耗用其他原料")
                else:
                    existing = conn.execute(
                        "SELECT qty_per_unit FROM recipe_inputs WHERE recipe_id = ? AND raw_id = ?", (recipe_id, raw["id"])
                    ).fetchone()
                    if existing and abs(existing["qty_per_unit"] - raw_qty) > svc.EPS:
                        report["warnings"].append(
                            f"{label}「{name}」配方「{title}」的原料「{raw_name}」用量不一致"
                            f"（{svc.fmt(existing['qty_per_unit'])} / {svc.fmt(raw_qty)}），採用第一個值")
                    elif not existing:
                        conn.execute(
                            "INSERT INTO recipe_inputs (recipe_id, raw_id, qty_per_unit) VALUES (?, ?, ?)",
                            (recipe_id, raw["id"], raw_qty),
                        )
        elif _text(row.get("raw_name")):
            report["warnings"].append(f"{label}「{name}」是否需加工不是 O，但有填原料，原料已忽略")

        experiment = _text(row.get("experiment"))
        if svc.usage_from_experiment(experiment) == "gift":
            report.setdefault("_plain_gift", []).append(name)
        # 只有加工品的多列（每列一種原料）會合併；其他重複列照 Excel 規則各自加總
        key = (experiment, product["id"], category, *nums.values(), recipe_id) if recipe_id else row["row"]
        if key in lines:
            continue
        lines[key] = {
            "experiment": experiment, "usage": svc.usage_from_experiment(experiment), "material_id": product["id"],
            "category": category, **nums, "recipe_id": recipe_id,
            **{f: _text(row.get(f)) for f in TEXT_FIELDS},
        }

    for recipe_id, (title, name, old) in report.pop("_old_inputs", {}).items():
        new = {r["name"] for r in svc.recipe_inputs(conn, recipe_id)}
        if old and old - new:
            report["warnings"].append(f"配方「{name}（{title}）」移除了原料：{'、'.join(sorted(old - new))}")

    if report.get("_plain_gift"):
        gifts = report.pop("_plain_gift")
        report["warnings"].append(
            f"{len(gifts)} 列實驗名稱只寫「禮物」（{'、'.join(gifts[:3])}{'…' if len(gifts) > 3 else ''}），"
            "不會依季度篩選；請改為「禮物-常態」或「禮物-營隊」")
    conn.execute("DELETE FROM bom_lines WHERE lesson_id = ?", (lesson_id,))
    for seq, line in enumerate(lines.values(), start=1):
        conn.execute(
            """INSERT INTO bom_lines (lesson_id, seq, experiment, usage, material_id, category, group_size, per_group,
               per_class, extra, recipe_id, prep_title, pre_class, post_class, remark, purchase_note)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (lesson_id, seq, line["experiment"], line["usage"], line["material_id"], line["category"],
             line["group_size"], line["per_group"], line["per_class"], line["extra"], line["recipe_id"],
             line["prep_title"], line["pre_class"], line["post_class"], line["remark"], line["purchase_note"]),
        )
    report["lines"] = len(lines)

    if create_plan:
        report["plan_id"] = _plan_from_params(conn, parsed, lesson_id, user_id, report)

    conn.execute(
        "INSERT INTO import_logs (filename, lesson, summary, user_id) VALUES (?, ?, ?, ?)",
        (parsed["filename"], parsed["lesson_code"],
         f"{report['lines']} 列、新增材料 {len(report['materials_created'])}、警告 {len(report['warnings'])}、錯誤 {len(report['errors'])}",
         user_id),
    )
    return report


PARAM_LABELS = {
    "開設教室總數": "room_count", "單班容納人數": "capacity", "開設班/梯數": "class_count",
    "上課總人數": "total_students", "備課講師人數": "teacher_count",
}


def _plan_from_params(conn, parsed, lesson_id, user_id, report):
    p = parsed["params"]
    values = {}
    for label, field in PARAM_LABELS.items():
        v = p.get(label)
        values[field] = float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0
    if not values["capacity"] and not values["total_students"]:
        report["warnings"].append("教室備料資訊未填人數參數，未建立備料計畫")
        return None
    season = _text(p.get("開設季度"))
    room = _text(p.get("開設教室"))
    classroom_id = None
    if room:
        row = conn.execute("SELECT id FROM classrooms WHERE name = ?", (room,)).fetchone()
        classroom_id = row["id"] if row else conn.execute("INSERT INTO classrooms (name) VALUES (?)", (room,)).lastrowid
    year = p.get("開設年度")
    plan_id = conn.execute(
        """INSERT INTO plans (name, year, season, classroom_id, room_count, capacity, class_count, total_students,
           teacher_count, categories, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (f"{_text(year)} {season} {room} {parsed['lesson_code']}".strip(), int(year) if isinstance(year, (int, float)) else None,
         season if season in svc.SEASONS else "", classroom_id, values["room_count"] or 1, values["capacity"],
         values["class_count"], values["total_students"], values["teacher_count"],
         ",".join(parsed["categories"]), user_id),
    ).lastrowid
    conn.execute("INSERT INTO plan_lessons (plan_id, lesson_id) VALUES (?, ?)", (plan_id, lesson_id))
    return plan_id


def stock_counts_to_stocktake(conn, reports, user_id=None):
    """把各檔「一點_庫存表」填的庫存量合併為一張盤點單草稿。回傳 (stocktake_id, 警告)。"""
    counted, warnings = {}, []
    for rep in reports:
        for name, qty in rep.get("stock", {}).items():
            m = conn.execute("SELECT id FROM materials WHERE name = ?", (name,)).fetchone()
            if not m:
                warnings.append(f"庫存表的「{name}」不在材料主檔，已略過")
                continue
            if m["id"] in counted and counted[m["id"]] != qty:
                warnings.append(f"「{name}」在不同檔案的庫存量不同（{svc.fmt(counted[m['id']])} / {svc.fmt(qty)}），採用後者")
            counted[m["id"]] = qty
    if not counted:
        return None, warnings
    st_id = svc.create_stocktake(conn, svc.today(), user_id, "由 Excel 一點_庫存表匯入", set(counted), counted)
    return st_id, warnings

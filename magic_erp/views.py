import csv
import io
from datetime import date

import openpyxl
from flask import (Blueprint, Response, abort, flash, g, jsonify, redirect, render_template, request, send_file,
                   url_for)

from . import importer, services as svc
from werkzeug.security import generate_password_hash

from .auth import can, check_password_policy, create_user, login_required, roles_required
from .db import get_db
from .services import ROLE_LABELS, BusinessError

bp = Blueprint("main", __name__)


def num(value, default=0.0):
    if value is None or str(value).strip() == "":
        return default
    try:
        return float(value)
    except ValueError:
        raise BusinessError(f"「{value}」不是有效的數字")


def opt_num(value):
    return None if value is None or str(value).strip() == "" else num(value)


@bp.errorhandler(BusinessError)
def business_error(exc):
    get_db().rollback()
    flash(str(exc), "error")
    return redirect(request.referrer or url_for("main.dashboard"))


def done(message, endpoint, **values):
    get_db().commit()
    flash(message, "ok")
    return redirect(url_for(endpoint, **values))


def one(sql, *params):
    row = get_db().execute(sql, params).fetchone()
    if row is None:
        abort(404)
    return row


def require(*roles):
    if not can(*roles):
        abort(403)


def csv_response(filename, header, rows):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(header)
    w.writerows(rows)
    return Response("\ufeff" + out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={filename}"})


# 儀表板 -------------------------------------------------------------------

@bp.route("/")
@login_required
def dashboard():
    return render_template("dashboard.html", d=svc.dashboard(get_db()))


# 匯入 ---------------------------------------------------------------------

@bp.route("/import", methods=["GET", "POST"])
@roles_required("designer")
def import_excel():
    conn = get_db()
    if request.method == "GET":
        logs = conn.execute(
            "SELECT il.*, u.display_name FROM import_logs il LEFT JOIN users u ON u.id = il.user_id ORDER BY il.id DESC LIMIT 30"
        ).fetchall()
        return render_template("import.html", logs=logs, reports=None)
    files = [f for f in request.files.getlist("files") if f and f.filename]
    if not files:
        raise BusinessError("請選擇要匯入的 Excel 檔案")
    dry_run = request.form.get("dry_run") == "1"
    reports = []
    for f in files:
        parsed = importer.read_workbook(io.BytesIO(f.read()), f.filename)
        reports.append(importer.import_parsed(conn, parsed, g.user["id"], create_plan=request.form.get("create_plan") == "1"))
    stocktake_id, stock_warnings = (None, [])
    if request.form.get("import_stock") == "1":
        stocktake_id, stock_warnings = importer.stock_counts_to_stocktake(conn, reports, g.user["id"])
    if dry_run:
        conn.rollback()
    else:
        conn.commit()
    return render_template("import.html", reports=reports, dry_run=dry_run, stocktake_id=stocktake_id,
                           stock_warnings=stock_warnings, logs=[])


# 材料主檔 -----------------------------------------------------------------

MATERIAL_FIELDS = ("name", "unit", "spec", "location", "supplier", "purchase_note", "note")


def _suppliers(conn):
    return [r[0] for r in conn.execute("SELECT DISTINCT supplier FROM materials WHERE supplier != '' ORDER BY supplier")]


def _material_values(form):
    v = {f: form.get(f, "").strip() for f in MATERIAL_FIELDS}
    if not v["name"] or not v["unit"]:
        raise BusinessError("品名與單位為必填")
    v["safety_stock"] = num(form.get("safety_stock"))
    v["active"] = 0 if form.get("active") == "0" else 1
    return v


@bp.route("/materials", methods=["GET", "POST"])
@roles_required("designer", "office")
def materials():
    conn = get_db()
    if request.method == "POST":
        require("designer")
        v = _material_values(request.form)
        if conn.execute("SELECT 1 FROM materials WHERE name = ?", (v["name"],)).fetchone():
            raise BusinessError(f"材料「{v['name']}」已存在")
        v["code"] = svc.next_material_code(conn)
        conn.execute(f"INSERT INTO materials ({', '.join(v)}) VALUES ({', '.join('?' * len(v))})", list(v.values()))
        return done(f"已新增材料 {v['name']}", "main.materials")
    q = request.args.get("q", "").strip()
    sql = """SELECT m.*,
               (SELECT COUNT(DISTINCT lesson_id) FROM bom_lines b WHERE b.material_id = m.id) AS lesson_count,
               (SELECT COUNT(*) FROM recipe_inputs ri WHERE ri.raw_id = m.id) AS raw_count,
               (SELECT COUNT(*) FROM recipes rc WHERE rc.product_id = m.id) AS recipe_count
             FROM materials m"""
    params = []
    if q:
        sql += " WHERE m.name LIKE ? OR m.code LIKE ? OR m.spec LIKE ?"
        params = [f"%{q}%"] * 3
    rows = conn.execute(sql + " ORDER BY m.active DESC, m.name", params).fetchall()
    groups = {}
    for m in rows:
        groups.setdefault(svc.normalize_name(m["name"]), []).append(m["name"])
    similar = [names for names in groups.values() if len(names) > 1]
    return render_template("materials.html", rows=rows, on_hand=svc.stock_on_hand(conn), q=q, similar=similar,
                           suppliers=_suppliers(conn))


@bp.route("/materials/<int:mid>", methods=["GET", "POST"])
@roles_required("designer", "office")
def material_edit(mid):
    conn = get_db()
    m = one("SELECT * FROM materials WHERE id = ?", mid)
    if request.method == "POST":
        require("designer")
        v = _material_values(request.form)
        clash = conn.execute("SELECT 1 FROM materials WHERE name = ? AND id != ?", (v["name"], mid)).fetchone()
        if clash:
            raise BusinessError(f"已有名為「{v['name']}」的材料，請改用「合併」")
        conn.execute(f"UPDATE materials SET {', '.join(f'{k} = ?' for k in v)} WHERE id = ?", [*v.values(), mid])
        return done("已更新材料", "main.material_edit", mid=mid)
    used_in = conn.execute(
        """SELECT l.id AS lesson_id, l.code, b.experiment, b.category, b.group_size, b.per_group, b.per_class, b.extra
           FROM bom_lines b JOIN lessons l ON l.id = b.lesson_id WHERE b.material_id = ? ORDER BY l.code, b.seq""",
        (mid,),
    ).fetchall()
    as_product = conn.execute("SELECT * FROM recipes WHERE product_id = ? ORDER BY title", (mid,)).fetchall()
    as_raw = conn.execute(
        """SELECT rc.id, rc.title, p.name AS product, ri.qty_per_unit FROM recipe_inputs ri
           JOIN recipes rc ON rc.id = ri.recipe_id JOIN materials p ON p.id = rc.product_id
           WHERE ri.raw_id = ? ORDER BY p.name""",
        (mid,),
    ).fetchall()
    moves = conn.execute(
        "SELECT sm.*, u.display_name FROM stock_moves sm LEFT JOIN users u ON u.id = sm.user_id"
        " WHERE material_id = ? ORDER BY sm.id DESC LIMIT 50",
        (mid,),
    ).fetchall()
    others = conn.execute("SELECT id, code, name, unit FROM materials WHERE id != ? ORDER BY name", (mid,)).fetchall()
    return render_template(
        "material_edit.html", m=m, suppliers=_suppliers(conn), used_in=used_in, as_product=as_product, as_raw=as_raw, moves=moves,
        aliases=conn.execute("SELECT * FROM material_aliases WHERE material_id = ? ORDER BY alias", (mid,)).fetchall(),
        units=conn.execute("SELECT * FROM material_units WHERE material_id = ? ORDER BY unit", (mid,)).fetchall(),
        others=others, similar=svc.similar_materials(conn, m["name"], mid), on_hand=svc.stock_on_hand(conn, mid),
    )


@bp.route("/materials/<int:mid>/merge", methods=["POST"])
@roles_required("designer")
def material_merge(mid):
    src, target = svc.merge_material(get_db(), mid, int(request.form["target_id"]))
    return done(f"已將「{src['name']}」合併到「{target['name']}」，之後匯入「{src['name']}」會自動對應", "main.material_edit",
                mid=target["id"])


@bp.route("/materials/alias", methods=["POST"])
@roles_required("designer")
def material_alias():
    """設定別名；若該名稱已是一筆材料（例如剛匯入建立的），則直接合併。"""
    conn = get_db()
    name, target_id = request.form["name"].strip(), int(request.form["target_id"])
    existing = conn.execute("SELECT id FROM materials WHERE name = ?", (name,)).fetchone()
    if existing and existing["id"] != target_id:
        svc.merge_material(conn, existing["id"], target_id)
    else:
        svc.add_alias(conn, name, target_id)
    target = one("SELECT name FROM materials WHERE id = ?", target_id)
    conn.commit()
    flash(f"「{name}」之後會自動對應到「{target['name']}」", "ok")
    return redirect(request.form.get("back") or url_for("main.material_edit", mid=target_id))


@bp.route("/materials/<int:mid>/unit", methods=["POST"])
@roles_required("designer")
def material_unit(mid):
    conn = get_db()
    m = one("SELECT * FROM materials WHERE id = ?", mid)
    unit = request.form["unit"].strip()
    svc.set_unit_factor(conn, mid, unit, num(request.form.get("factor")))
    conn.commit()
    flash(f"已設定 1 {unit} = {request.form.get('factor')} {m['unit']}", "ok")
    return redirect(request.form.get("back") or url_for("main.material_edit", mid=mid))


@bp.route("/materials/<int:mid>/alias/<int:aid>/delete", methods=["POST"])
@roles_required("designer")
def material_alias_delete(mid, aid):
    get_db().execute("DELETE FROM material_aliases WHERE id = ? AND material_id = ?", (aid, mid))
    return done("已刪除別名", "main.material_edit", mid=mid)


@bp.route("/materials/<int:mid>/unit/<int:uid>/delete", methods=["POST"])
@roles_required("designer")
def material_unit_delete(mid, uid):
    get_db().execute("DELETE FROM material_units WHERE id = ? AND material_id = ?", (uid, mid))
    return done("已刪除單位換算", "main.material_edit", mid=mid)


# 輸入輔助 API ------------------------------------------------------------

REFERENCE_PLAN = {"room_count": 1, "capacity": 24, "class_count": 3, "total_students": 72, "teacher_count": 2}


@bp.route("/api/materials")
@login_required
def api_materials():
    return jsonify(svc.search_materials(get_db(), request.args.get("q", "")))


@bp.route("/api/materials/<int:mid>")
@login_required
def api_material(mid):
    profile = svc.material_profile(get_db(), mid)
    if profile is None:
        abort(404)
    return jsonify(profile)


@bp.route("/api/materials/check")
@login_required
def api_material_check():
    """輸入的品名是既有材料、別名，還是新材料（附相似候選）。"""
    conn = get_db()
    name = request.args.get("name", "").strip()
    m = svc.find_material(conn, name) if name else None
    if m:
        return jsonify({"status": "existing", "id": m["id"], "name": m["name"], "unit": m["unit"]})
    similar = svc.search_materials(conn, name, 5) if name else []
    return jsonify({"status": "new", "similar": similar, "process": svc.process_suggestion(
        conn, {"id": 0, "name": name, "unit": ""}) if name else None})


@bp.route("/api/preview")
@login_required
def api_preview():
    conn = get_db()
    a = request.args
    line = {"category": a.get("category"), **{k: num(a.get(k)) for k in ("group_size", "per_group", "per_class", "extra")}}
    plan = None
    if a.get("plan_id"):
        plan = conn.execute("SELECT * FROM plans WHERE id = ?", (a["plan_id"],)).fetchone()
    plan = plan or REFERENCE_PLAN
    qty, rounded, text, err = svc.explain_qty(line, plan)
    return jsonify({"qty": svc.fmt(round(qty, 4)), "rounded": rounded, "formula": text, "error": err})


@bp.route("/api/recipes/quick", methods=["POST"])
@roles_required("designer")
def api_recipe_quick():
    """從總表表單直接建立加工配方（含一種原料）。"""
    conn = get_db()
    data = request.get_json(force=True)
    product = one("SELECT * FROM materials WHERE id = ?", int(data["product_id"]))
    title, raw_name = (data.get("title") or "").strip(), (data.get("raw_name") or "").strip()
    qty = num(data.get("qty_per_unit"))
    if not title or not raw_name or qty <= 0:
        return jsonify({"error": "請填寫加工標題、原料與每單位用量"}), 400
    raw = svc.find_material(conn, raw_name)
    if raw is None:
        raw, _ = svc.get_or_create_material(conn, raw_name, data.get("raw_unit") or product["unit"])
    if raw["id"] == product["id"]:
        return jsonify({"error": "原料不能是產物本身"}), 400
    rid, _ = svc.get_or_create_recipe(conn, product["id"], title, data.get("method", ""))
    conn.execute("INSERT OR REPLACE INTO recipe_inputs (recipe_id, raw_id, qty_per_unit) VALUES (?, ?, ?)",
                 (rid, raw["id"], qty))
    conn.commit()
    return jsonify({"id": rid, "label": f"{product['name']}：{title}"})


# 站-堂 / 總表 -------------------------------------------------------------

@bp.route("/lessons", methods=["GET", "POST"])
@roles_required("designer")
def lessons():
    conn = get_db()
    if request.method == "POST":
        require("designer")
        code = request.form["code"].strip()
        if not code:
            raise BusinessError("站-堂為必填")
        if conn.execute("SELECT 1 FROM lessons WHERE code = ?", (code,)).fetchone():
            raise BusinessError(f"站-堂 {code} 已存在")
        lid = conn.execute("INSERT INTO lessons (code, title) VALUES (?, ?)", (code, request.form.get("title", ""))).lastrowid
        return done(f"已建立站-堂 {code}", "main.lesson_detail", lid=lid)
    rows = conn.execute(
        """SELECT l.*, COUNT(b.id) AS line_count, COUNT(DISTINCT b.material_id) AS material_count,
                  SUM(b.recipe_id IS NOT NULL) AS process_count
           FROM lessons l LEFT JOIN bom_lines b ON b.lesson_id = l.id GROUP BY l.id ORDER BY l.code"""
    ).fetchall()
    return render_template("lessons.html", rows=rows)


LINE_TEXT = ("experiment", "prep_title", "pre_class", "post_class", "remark", "purchase_note")
LINE_NUM = ("group_size", "per_group", "per_class", "extra")


@bp.route("/lessons/<int:lid>", methods=["GET", "POST"])
@roles_required("designer")
def lesson_detail(lid):
    conn = get_db()
    lesson = one("SELECT * FROM lessons WHERE id = ?", lid)
    if request.method == "POST":
        require("designer")
        conn.execute("UPDATE lessons SET title = ? WHERE id = ?", (request.form.get("title", "").strip(), lid))
        return done("已更新", "main.lesson_detail", lid=lid)
    lines = conn.execute(
        """SELECT b.*, m.name, m.unit, rc.title AS recipe_title FROM bom_lines b
           JOIN materials m ON m.id = b.material_id LEFT JOIN recipes rc ON rc.id = b.recipe_id
           WHERE b.lesson_id = ? ORDER BY b.seq, b.id""",
        (lid,),
    ).fetchall()
    inputs = {}
    for line in lines:
        if line["recipe_id"] and line["recipe_id"] not in inputs:
            inputs[line["recipe_id"]] = svc.recipe_inputs(conn, line["recipe_id"])
    edit = None
    if request.args.get("edit"):
        edit = conn.execute("SELECT * FROM bom_lines WHERE id = ? AND lesson_id = ?", (request.args["edit"], lid)).fetchone()
    return render_template(
        "lesson_detail.html", lesson=lesson, lines=lines, inputs=inputs, edit=edit,
        edit_material=conn.execute("SELECT * FROM materials WHERE id = ?", (edit["material_id"],)).fetchone() if edit else None,
        experiments=sorted({line["experiment"] for line in lines if line["experiment"]}),
        plans=conn.execute("SELECT id, name FROM plans WHERE status != 'closed' ORDER BY id DESC").fetchall(),
        reference_plan=REFERENCE_PLAN,
        recipes=conn.execute(
            "SELECT rc.id, rc.title, m.name FROM recipes rc JOIN materials m ON m.id = rc.product_id ORDER BY m.name"
        ).fetchall(),
    )


def _line_material(conn, f):
    """總表表單的材料：可用選到的 id，或直接輸入品名（既有、別名或新材料）。"""
    name = (f.get("material_name") or "").strip()
    if f.get("material_id"):
        m = conn.execute("SELECT * FROM materials WHERE id = ?", (f["material_id"],)).fetchone()
        if m and (not name or name in (m["name"],) or svc.find_material(conn, name) == m):
            return m["id"]
    if not name:
        raise BusinessError("請輸入材料項目")
    m = svc.find_material(conn, name)
    if m:
        return m["id"]
    similar = svc.similar_materials(conn, name)
    if similar:
        raise BusinessError(f"「{name}」與既有材料「{similar[0]['name']}」幾乎相同，請直接選用既有材料")
    unit = (f.get("new_unit") or "").strip()
    if not unit:
        raise BusinessError(f"「{name}」是新材料，請填寫單位")
    m, _ = svc.get_or_create_material(conn, name, unit)
    flash(f"已新增材料「{name}」（{unit}）", "ok")
    return m["id"]


@bp.route("/lessons/<int:lid>/lines", methods=["POST"])
@roles_required("designer")
def lesson_line_save(lid):
    conn = get_db()
    one("SELECT id FROM lessons WHERE id = ?", lid)
    f = request.form
    category = f.get("category")
    if category not in svc.CATEGORIES:
        raise BusinessError("請選擇材料分類")
    values = {k: f.get(k, "").strip() for k in LINE_TEXT}
    values.update({k: num(f.get(k)) for k in LINE_NUM})
    if values["group_size"] == 0 and values["per_class"] == 0:
        raise BusinessError("「幾人一組」與「單班數量」至少要填一個")
    if svc.usage_from_experiment(values["experiment"]) == "gift":
        raise BusinessError("禮物請選擇「禮物-常態」（春季班／秋季班）或「禮物-營隊」（夏令營／冬令營），才會依季度篩選")
    material_id = _line_material(conn, f)
    recipe_id = int(f["recipe_id"]) if f.get("recipe_id") else None
    if recipe_id:
        rc = one("SELECT product_id FROM recipes WHERE id = ?", recipe_id)
        if rc["product_id"] != material_id:
            raise BusinessError("所選配方的產物與材料項目不同")
    values.update(material_id=material_id, recipe_id=recipe_id, category=category,
                  usage=svc.usage_from_experiment(values["experiment"]))
    if f.get("line_id"):
        conn.execute(f"UPDATE bom_lines SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ? AND lesson_id = ?",
                     [*values.values(), int(f["line_id"]), lid])
    else:
        values["seq"] = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM bom_lines WHERE lesson_id = ?", (lid,)).fetchone()[0]
        values["lesson_id"] = lid
        conn.execute(f"INSERT INTO bom_lines ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", list(values.values()))
    return done("已儲存總表列", "main.lesson_detail", lid=lid)


@bp.route("/lessons/<int:lid>/lines/<int:line_id>/delete", methods=["POST"])
@roles_required("designer")
def lesson_line_delete(lid, line_id):
    get_db().execute("DELETE FROM bom_lines WHERE id = ? AND lesson_id = ?", (line_id, lid))
    return done("已刪除", "main.lesson_detail", lid=lid)


EXPORT_HEADER = ["實驗名稱", "材料項目", "材料分類", "幾人一組", "單組數量", "單班數量", "產物\n計數單位", "多備數量",
                 "多備單位", "是否需加工", "原料名稱", "原料數量\n/每1單位產物", "原料\n計數單位", "加工標題", "加工方法",
                 "備料標題", "課前備料", "課後處理", "備註", "採購備註"]


@bp.route("/lessons/<int:lid>/export")
@roles_required("designer")
def lesson_export(lid):
    """匯出為「總表 ver.2」版面（可再匯入）。"""
    conn = get_db()
    lesson = one("SELECT * FROM lessons WHERE id = ?", lid)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "總表 ver.2"
    ws["A2"], ws["A3"] = "站-堂（課號）", lesson["code"]
    for c, h in enumerate(EXPORT_HEADER, start=1):
        ws.cell(10, c, h)
    r = 11
    for line in conn.execute(
        """SELECT b.*, m.name, m.unit, rc.title, rc.method FROM bom_lines b JOIN materials m ON m.id = b.material_id
           LEFT JOIN recipes rc ON rc.id = b.recipe_id WHERE b.lesson_id = ? ORDER BY b.seq, b.id""",
        (lid,),
    ):
        base = [line["experiment"], line["name"], line["category"], line["group_size"], line["per_group"],
                line["per_class"], line["unit"], line["extra"],
                svc.extra_unit(line["category"], line["per_class"], line["unit"])]
        tail = [line["prep_title"], line["pre_class"], line["post_class"], line["remark"], line["purchase_note"]]
        raws = svc.recipe_inputs(conn, line["recipe_id"]) if line["recipe_id"] else []
        for raw in raws or [None]:
            mid = ["O", raw["name"], raw["qty_per_unit"], raw["unit"], line["title"], line["method"]] if raw else \
                  (["O", line["name"], 1, line["unit"], line["title"], line["method"]] if line["recipe_id"] else ["X", None, None, None, None, None])
            for c, v in enumerate(base + mid + tail, start=1):
                ws.cell(r, c, v)
            r += 1
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f"材料總表_{lesson['code']}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@bp.route("/lessons/<int:lid>/prep")
@roles_required("site", "designer", "office")
def lesson_prep(lid):
    """教室現場_備料表。"""
    lesson = one("SELECT * FROM lessons WHERE id = ?", lid)
    students = num(request.args.get("students"), 0)
    season = request.args.get("season", "")
    rows, errors = svc.prep_sheet(get_db(), lid, students, season) if students else ([], [])
    template = "prep_print.html" if request.args.get("print") else "prep.html"
    return render_template(template, lesson=lesson, rows=rows, errors=errors, students=students, season=season)


# 加工配方 -----------------------------------------------------------------

@bp.route("/recipes")
@roles_required("designer")
def recipes():
    conn = get_db()
    rows = conn.execute(
        """SELECT rc.*, m.name, m.unit, (SELECT COUNT(*) FROM bom_lines b WHERE b.recipe_id = rc.id) AS used
           FROM recipes rc JOIN materials m ON m.id = rc.product_id ORDER BY m.name, rc.title"""
    ).fetchall()
    inputs = {rc["id"]: svc.recipe_inputs(conn, rc["id"]) for rc in rows}
    materials = conn.execute("SELECT id, name, unit FROM materials WHERE active = 1 ORDER BY name").fetchall()
    return render_template("recipes.html", rows=rows, inputs=inputs, materials=materials)


@bp.route("/recipes/new", methods=["POST"])
@roles_required("designer")
def recipe_create():
    title = request.form.get("title", "").strip()
    product_id = int(request.form["product_id"])
    if not title:
        raise BusinessError("加工標題為必填")
    rid, created = svc.get_or_create_recipe(get_db(), product_id, title, request.form.get("method", "").strip())
    if not created:
        raise BusinessError("此產物已有同名的加工配方")
    return done("已建立配方，請加入原料", "main.recipe_detail", rid=rid)


@bp.route("/recipes/<int:rid>", methods=["GET", "POST"])
@roles_required("designer")
def recipe_detail(rid):
    conn = get_db()
    rc = one("SELECT rc.*, m.name, m.unit FROM recipes rc JOIN materials m ON m.id = rc.product_id WHERE rc.id = ?", rid)
    if request.method == "POST":
        require("designer")
        action = request.form.get("action")
        if action == "input":
            raw_id = int(request.form["raw_id"])
            qty = num(request.form.get("qty_per_unit"))
            if raw_id == rc["product_id"]:
                conn.execute("UPDATE recipes SET self_input = ? WHERE id = ?", (1 if qty > 0 else 0, rid))
            elif qty <= 0:
                conn.execute("DELETE FROM recipe_inputs WHERE recipe_id = ? AND raw_id = ?", (rid, raw_id))
            else:
                conn.execute(
                    """INSERT INTO recipe_inputs (recipe_id, raw_id, qty_per_unit) VALUES (?, ?, ?)
                       ON CONFLICT (recipe_id, raw_id) DO UPDATE SET qty_per_unit = excluded.qty_per_unit""",
                    (rid, raw_id, qty),
                )
        else:
            conn.execute("UPDATE recipes SET title = ?, method = ? WHERE id = ?",
                         (request.form["title"].strip(), request.form.get("method", "").strip(), rid))
        return done("已更新配方", "main.recipe_detail", rid=rid)
    used = conn.execute(
        """SELECT DISTINCT l.id, l.code, b.experiment FROM bom_lines b JOIN lessons l ON l.id = b.lesson_id
           WHERE b.recipe_id = ? ORDER BY l.code""",
        (rid,),
    ).fetchall()
    return render_template(
        "recipe_detail.html", rc=rc, inputs=svc.recipe_inputs(conn, rid), used=used,
        materials=conn.execute("SELECT id, name, unit FROM materials WHERE active = 1 ORDER BY name").fetchall(),
    )


# 備料計畫（教室備料資訊）---------------------------------------------------

PLAN_NUM = ("room_count", "capacity", "class_count", "total_students", "teacher_count")


def _plan_values(form):
    name = form.get("name", "").strip()
    if not name:
        raise BusinessError("計畫名稱為必填")
    v = {"name": name, "season": form.get("season", ""), "note": form.get("note", "").strip(),
         "year": int(num(form.get("year"))) or None,
         "classroom_id": int(form["classroom_id"]) if form.get("classroom_id") else None,
         "categories": ",".join(c for c in form.getlist("categories") if c in svc.CATEGORIES),
         "reuse_fixed": 1 if form.get("reuse_fixed") == "1" else 0}
    v.update({k: num(form.get(k)) for k in PLAN_NUM})
    for k, default in (("purchase_lead", 14), ("process_lead", 7), ("ship_lead", 3)):
        v[k] = int(num(form.get(k))) if form.get(k, "").strip() else default
        if v[k] < 0:
            raise BusinessError("提前天數不可為負數")
    if v["season"] and v["season"] not in svc.SEASONS:
        raise BusinessError("開設季度錯誤")
    if v["room_count"] <= 0:
        raise BusinessError("開設教室總數必須大於 0")
    return v


@bp.route("/plans", methods=["GET", "POST"])
@roles_required("office")
def plans():
    conn = get_db()
    if request.method == "POST":
        require("office")
        v = _plan_values(request.form)
        v["created_by"] = g.user["id"]
        pid = conn.execute(f"INSERT INTO plans ({', '.join(v)}) VALUES ({', '.join('?' * len(v))})", list(v.values())).lastrowid
        for lid in request.form.getlist("lesson_ids"):
            conn.execute("INSERT INTO plan_lessons (plan_id, lesson_id) VALUES (?, ?)", (pid, int(lid)))
        return done("已建立備料計畫", "main.plan_detail", pid=pid)
    rows = conn.execute(
        """SELECT p.*, c.name AS classroom,
                  (SELECT GROUP_CONCAT(l.code, '、') FROM plan_lessons pl JOIN lessons l ON l.id = pl.lesson_id
                   WHERE pl.plan_id = p.id) AS lesson_codes
           FROM plans p LEFT JOIN classrooms c ON c.id = p.classroom_id ORDER BY p.status = 'closed', p.id DESC"""
    ).fetchall()
    return render_template("plans.html", rows=rows, **_plan_form_context(conn))


def _plan_form_context(conn):
    return {
        "lessons": conn.execute("SELECT * FROM lessons ORDER BY code").fetchall(),
        "rooms": conn.execute("SELECT * FROM classrooms ORDER BY name").fetchall(),
        "this_year": date.today().year,
    }


@bp.route("/plans/<int:pid>/copy", methods=["POST"])
@roles_required("office")
def plan_copy(pid):
    f = request.form
    name = f.get("name", "").strip()
    if not name:
        raise BusinessError("請輸入新計畫名稱")
    if f.get("season") and f["season"] not in svc.SEASONS:
        raise BusinessError("開設季度錯誤")
    shift = int(num(f.get("shift_days"))) if f.get("shift_days", "").strip() else None
    new_id = svc.copy_plan(get_db(), pid, name, int(num(f.get("year"))) or None, f.get("season") or None, shift, g.user["id"])
    return done("已複製計畫，請確認參數與上課日期", "main.plan_detail", pid=new_id)


@bp.route("/plans/<int:pid>/shipments", methods=["POST"])
@roles_required("office")
def plan_ship_all(pid):
    """一次產生計畫內所有尚未產生出貨單的站-堂（依上課日期先後）。"""
    conn = get_db()
    _require_open_plan(pid)
    created, skipped = 0, []
    for l in conn.execute(
        """SELECT l.id, l.code FROM plan_lessons pl JOIN lessons l ON l.id = pl.lesson_id WHERE pl.plan_id = ?
           AND NOT EXISTS (SELECT 1 FROM shipments s WHERE s.plan_id = pl.plan_id AND s.lesson_id = l.id)
           ORDER BY pl.class_date IS NULL, pl.class_date, l.code""", (pid,)).fetchall():
        try:
            svc.create_shipment(conn, pid, l["id"], g.user["id"])
            created += 1
        except BusinessError as exc:
            skipped.append(f"{l['code']}（{exc}）")
    if skipped:
        flash("未產生：" + "；".join(skipped), "error")
    return done(f"已產生 {created} 張出貨單草稿", "main.plan_detail", pid=pid)


@bp.route("/plans/<int:pid>", methods=["GET", "POST"])
@roles_required("office")
def plan_detail(pid):
    conn = get_db()
    plan = one("SELECT * FROM plans WHERE id = ?", pid)
    if request.method == "POST":
        require("office")
        if request.form.get("action") == "status":
            status = request.form["status"]
            if status not in svc.PLAN_STATUS:
                abort(400)
            if status == "closed":
                svc.close_plan(conn, pid)
                return done("計畫已結案：未出貨的出貨單與未完成的加工單已一併移除", "main.plan_detail", pid=pid)
            conn.execute("UPDATE plans SET status = ? WHERE id = ?", (status, pid))
            return done(f"計畫狀態改為「{svc.PLAN_STATUS[status]}」", "main.plan_detail", pid=pid)
        if request.form.get("action") == "dates":
            for key, value in request.form.items():
                if key.startswith("class_date_"):
                    value = value.strip() or None
                    if value:
                        try:
                            date.fromisoformat(value)
                        except ValueError:
                            raise BusinessError(f"日期格式錯誤：{value}")
                    conn.execute("UPDATE plan_lessons SET class_date = ? WHERE plan_id = ? AND lesson_id = ?",
                                 (value, pid, int(key[len("class_date_"):])))
            return done("已更新上課日期", "main.plan_detail", pid=pid)
        v = _plan_values(request.form)
        conn.execute(f"UPDATE plans SET {', '.join(f'{k} = ?' for k in v)} WHERE id = ?", [*v.values(), pid])
        wanted = {int(x) for x in request.form.getlist("lesson_ids")}
        current = {r[0] for r in conn.execute("SELECT lesson_id FROM plan_lessons WHERE plan_id = ?", (pid,))}
        locked = {r[0] for r in conn.execute("SELECT lesson_id FROM shipments WHERE plan_id = ? AND status != 'draft'", (pid,))}
        if (current - wanted) & locked:
            raise BusinessError("已出貨的站-堂不能從計畫移除")
        for lid in current - wanted:
            conn.execute("DELETE FROM plan_lessons WHERE plan_id = ? AND lesson_id = ?", (pid, lid))
            conn.execute("DELETE FROM shipments WHERE plan_id = ? AND lesson_id = ?", (pid, lid))
        for lid in wanted - current:
            conn.execute("INSERT INTO plan_lessons (plan_id, lesson_id) VALUES (?, ?)", (pid, lid))
        return done("已更新備料計畫", "main.plan_detail", pid=pid)
    lessons = svc.plan_lessons(conn, pid)
    preview = None
    if request.args.get("lesson"):
        lid = int(request.args["lesson"])
        rows, errors = svc.lesson_demand(conn, plan, lid)
        preview = {"lesson": one("SELECT * FROM lessons WHERE id = ?", lid), "rows": rows, "errors": errors}
    return render_template("plan_detail.html", plan=plan, plan_lessons=lessons, preview=preview,
                           schedule=svc.plan_schedule(conn, plan), today=svc.today(), room=svc.room_check(conn, plan),
                           selected=set(svc.plan_categories(plan)), **_plan_form_context(conn))


# 出貨單（行政清點出貨 → 教室簽收）--------------------------------------------

def _require_open_plan(pid):
    if one("SELECT status FROM plans WHERE id = ?", pid)["status"] == "closed":
        raise BusinessError("已結案的備料計畫不能再產生出貨單")

@bp.route("/plans/<int:pid>/lessons/<int:lid>/shipment", methods=["POST"])
@roles_required("office")
def shipment_create(pid, lid):
    one("SELECT 1 FROM plan_lessons WHERE plan_id = ? AND lesson_id = ?", pid, lid)
    _require_open_plan(pid)
    sid = svc.create_shipment(get_db(), pid, lid, g.user["id"])
    return done("已產生出貨單", "main.shipment_detail", sid=sid)


def _shipment_context(sid):
    conn = get_db()
    s = one(
        """SELECT s.*, p.name AS plan_name, p.year, p.season, p.class_count, p.total_students, p.teacher_count,
                  p.room_count, p.categories, l.code, c.name AS classroom,
                  p.status AS plan_status, u1.display_name AS shipper, u2.display_name AS receiver
           FROM shipments s JOIN plans p ON p.id = s.plan_id JOIN lessons l ON l.id = s.lesson_id
           LEFT JOIN classrooms c ON c.id = p.classroom_id
           LEFT JOIN users u1 ON u1.id = s.shipped_by LEFT JOIN users u2 ON u2.id = s.received_by WHERE s.id = ?""",
        sid,
    )
    lines = conn.execute(
        """SELECT sl.*, m.name, m.unit, m.location FROM shipment_lines sl JOIN materials m ON m.id = sl.material_id
           WHERE sl.shipment_id = ? ORDER BY sl.category, m.location, m.name""",
        (sid,),
    ).fetchall()
    if s["status"] == "draft" and not can("office"):
        abort(403)
    return {"s": s, "lines": lines}


@bp.route("/shipments")
@roles_required("office", "site")
def shipments():
    rows = get_db().execute(
        """SELECT s.*, p.name AS plan_name, l.code, c.name AS classroom,
                  (SELECT COUNT(*) FROM shipment_lines sl WHERE sl.shipment_id = s.id) AS line_count
           FROM shipments s JOIN plans p ON p.id = s.plan_id JOIN lessons l ON l.id = s.lesson_id
           LEFT JOIN classrooms c ON c.id = p.classroom_id
           WHERE p.status != 'closed'""" + ("" if can("office") else " AND s.status != 'draft'") + """
           ORDER BY s.status = 'received', s.id DESC LIMIT 200"""
    ).fetchall()
    return render_template("shipments.html", rows=rows)


@bp.route("/shipments/<int:sid>")
@roles_required("office", "site")
def shipment_detail(sid):
    return render_template("shipment_detail.html", **_shipment_context(sid))


@bp.route("/shipments/<int:sid>/print")
@roles_required("office", "site")
def shipment_print(sid):
    return render_template("shipment_print.html", **_shipment_context(sid))


@bp.route("/shipments/<int:sid>/<action>", methods=["POST"])
@roles_required("office", "site")
def shipment_action(sid, action):
    conn = get_db()
    s = one("SELECT * FROM shipments WHERE id = ?", sid)
    if action == "ship":
        require("office")
        packed = {int(k[7:]): num(v) for k, v in request.form.items() if k.startswith("packed_") and v.strip()}
        svc.ship_shipment(conn, sid, packed, g.user["id"])
        msg = "清點完成，已出貨"
    elif action == "receive":
        require("site")
        ids = [int(k[9:]) for k in request.form if k.startswith("received_")]
        svc.receive_shipment(conn, sid, ids, g.user["id"])
        msg = "已簽收"
    elif action == "regenerate":
        require("office")
        if s["status"] != "draft":
            raise BusinessError("已出貨的出貨單不能重新計算")
        svc.create_shipment(conn, s["plan_id"], s["lesson_id"], g.user["id"])
        msg = "已依最新總表與計畫參數重新計算"
    else:
        abort(404)
    return done(msg, "main.shipment_detail", sid=sid)


# 採購 / 加工需求 ------------------------------------------------------------

def _open_plans(conn):
    return conn.execute("SELECT * FROM plans WHERE status != 'closed' ORDER BY status = 'draft', id DESC").fetchall()


def _chosen_plan(conn, plans_):
    pid = request.values.get("plan", type=int)
    if pid and any(p["id"] == pid for p in plans_):
        return pid
    return plans_[0]["id"] if plans_ else None


def _purchase_xlsx(req):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "採購需求"
    ws.append([f"採購需求：{req['plan']['name']}", "", "", "", svc.today()])
    ws.append([])
    ws.append(["材料", "規格", "單位", "廠商", "需要數量", "其中加工用", "加工成", "扣除餘料", "已下單", "採購數量", "站-堂", "採購備註"])
    for r in req["purchase"]:
        m = r["material"]
        ws.append([m["name"], m["spec"], m["unit"], m["supplier"], r["need"], r["derived"] or None,
                   "、".join(f"{d['name']}×{svc.fmt(d['qty'])}" for d in r["derived_from"]), r["deduct"] or None,
                   r["ordered"] or None, r["to_buy"], "、".join(r["lessons"]), m["purchase_note"]])
    if req["process"]:
        ws2 = wb.create_sheet("加工需求")
        ws2.append(["加工品", "加工標題", "加工方法", "需要數量", "扣除餘料", "應加工", "已開加工單", "站-堂"])
        for r in req["process"]:
            ws2.append([r["material"]["name"], r["recipe"]["title"], r["recipe"]["method"], r["need"], r["deduct"] or None,
                        r["qty"], r["created"] or None, "、".join(r["lessons"])])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f"採購需求_{req['plan']['name']}_{svc.today()}.xlsx")


@bp.route("/purchase", methods=["GET", "POST"])
@roles_required("office")
def purchase():
    conn = get_db()
    plans_ = _open_plans(conn)
    pid = _chosen_plan(conn, plans_)
    if pid is None:
        return render_template("purchase.html", plans=plans_, req=None, pid=None)
    if request.method == "POST":
        values = {int(k[7:]): num(v) for k, v in request.form.items() if k.startswith("deduct_")}
        svc.set_plan_deductions(conn, pid, values, g.user["id"])
        action = request.form.get("action")
        if action == "order":
            req = svc.plan_requirements(conn, pid)
            picked = {int(x) for x in request.form.getlist("pick")}
            items = {r["material"]["id"]: r["to_buy"] for r in req["purchase"] if r["material"]["id"] in picked and r["to_buy"] > 0}
            ids = svc.create_purchase_orders(conn, items, g.user["id"], request.form.get("note", "").strip(), pid)
            conn.commit()
            flash(f"已建立 {len(ids)} 張採購單（依廠商分張）", "ok")
            return redirect(url_for("main.purchase_orders", plan=pid))
        conn.commit()
        if action == "export":
            return _purchase_xlsx(svc.plan_requirements(conn, pid))
        flash("已儲存扣除餘料", "ok")
        return redirect(url_for("main.purchase", plan=pid))
    req = svc.plan_requirements(conn, pid)
    if request.args.get("format") == "xlsx":
        return _purchase_xlsx(req)
    return render_template("purchase.html", plans=plans_, req=req, pid=pid,
                           open_pos=conn.execute("SELECT COUNT(*) FROM purchase_orders WHERE status = 'ordered' AND plan_id = ?",
                                                 (pid,)).fetchone()[0])


@bp.route("/purchase-orders")
@roles_required("office")
def purchase_orders():
    conn = get_db()
    status = request.args.get("status", "ordered")
    plan_id = request.args.get("plan", type=int)
    sql = """SELECT po.*, u.display_name, p.name AS plan_name, COUNT(pol.id) AS line_count,
                    SUM(pol.received_qty >= pol.qty - 1e-9) AS done_count
             FROM purchase_orders po LEFT JOIN users u ON u.id = po.created_by LEFT JOIN plans p ON p.id = po.plan_id
             LEFT JOIN purchase_order_lines pol ON pol.po_id = po.id WHERE 1 = 1"""
    params = []
    if status != "all":
        sql += " AND po.status = ?"
        params.append(status)
    if plan_id:
        sql += " AND po.plan_id = ?"
        params.append(plan_id)
    rows = conn.execute(sql + " GROUP BY po.id ORDER BY po.plan_id DESC, po.id DESC", params).fetchall()
    groups = {}
    for r in rows:
        groups.setdefault((r["plan_id"], r["plan_name"] or "未指定計畫"), []).append(r)
    return render_template("purchase_orders.html", groups=groups, status=status, plan_id=plan_id,
                           plans=conn.execute("SELECT id, name FROM plans ORDER BY id DESC").fetchall())


def _po(conn, po_id):
    po = one("""SELECT po.*, u.display_name AS creator, r.display_name AS receiver, p.name AS plan_name
                FROM purchase_orders po LEFT JOIN users u ON u.id = po.created_by
                LEFT JOIN users r ON r.id = po.received_by LEFT JOIN plans p ON p.id = po.plan_id
                WHERE po.id = ?""", po_id)
    lines = conn.execute(
        """SELECT pol.*, m.name, m.unit, m.spec, m.purchase_note FROM purchase_order_lines pol
           JOIN materials m ON m.id = pol.material_id WHERE pol.po_id = ? ORDER BY m.name""", (po_id,)).fetchall()
    return po, lines


@bp.route("/purchase-orders/<int:po_id>", methods=["GET", "POST"])
@roles_required("office")
def purchase_order_detail(po_id):
    conn = get_db()
    po, lines = _po(conn, po_id)
    if request.method == "POST":
        require("office")
        action = request.form.get("action")
        if action == "receive":
            received = {int(k[4:]): num(v) for k, v in request.form.items() if k.startswith("rcv_") and v.strip()}
            complete = svc.receive_purchase_order(conn, po_id, received, g.user["id"])
            return done("已登記到貨" + ("，採購單已全部到貨" if complete else "（部分到貨）"), "main.purchase_order_detail", po_id=po_id)
        if action == "cancel" and po["status"] == "ordered":
            conn.execute("UPDATE purchase_orders SET status = 'cancelled' WHERE id = ?", (po_id,))
            return done("已取消採購單", "main.purchase_order_detail", po_id=po_id)
        if action == "close" and po["status"] == "ordered":
            conn.execute("UPDATE purchase_orders SET status = 'received', received_by = ?, received_at = datetime('now','localtime')"
                         " WHERE id = ?", (g.user["id"], po_id))
            return done("已結案（未到貨的數量不再計入已訂購）", "main.purchase_order_detail", po_id=po_id)
        abort(400)
    if request.args.get("format") == "xlsx":
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "採購單"
        ws.append([f"採購單 #{po['id']}", po["supplier"] or "未指定廠商", po["created_at"]])
        ws.append([])
        ws.append(["品名", "規格", "數量", "單位", "採購備註"])
        for l in lines:
            ws.append([l["name"], l["spec"], l["qty"], l["unit"], l["purchase_note"]])
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return send_file(buf, as_attachment=True, download_name=f"採購單_{po['id']}_{po['supplier'] or '未指定廠商'}.xlsx")
    return render_template("purchase_order.html", po=po, lines=lines, print_mode=bool(request.args.get("print")))


# 資料健檢 ----------------------------------------------------------------

@bp.route("/health")
@roles_required("designer")
def health():
    return render_template("health.html", checks=svc.health_checks(get_db()))


# 加工單（二點_加工表）------------------------------------------------------

@bp.route("/process", methods=["GET", "POST"])
@roles_required("office")
def process():
    conn = get_db()
    plans_ = _open_plans(conn)
    if request.method == "POST":
        pid = request.form.get("plan", type=int)
        if pid:
            _require_open_plan(pid)
        created = 0
        for key, value in request.form.items():
            if key.startswith("qty_") and value.strip() and num(value) > 0:
                svc.create_process_order(conn, int(key[4:]), num(value), request.form.get("due_date", ""), g.user["id"],
                                         plan_id=pid)
                created += 1
        if not created:
            raise BusinessError("請至少填一個加工數量")
        return done(f"已建立 {created} 張加工單", "main.process", plan=pid)
    status = request.args.get("status", "open")
    sql = """SELECT po.*, rc.title, rc.method, rc.self_input, m.name, m.unit, u.display_name AS confirmer
             FROM process_orders po JOIN recipes rc ON rc.id = po.recipe_id JOIN materials m ON m.id = rc.product_id
             LEFT JOIN users u ON u.id = po.confirmed_by"""
    if status == "open":
        sql += " WHERE po.status != 'done'"
    orders = conn.execute(sql + " ORDER BY po.status = 'done', po.due_date = '', po.due_date, po.id").fetchall()
    by_plan = {}
    for o in orders:
        by_plan.setdefault(o["plan_id"], []).append(o)
    sections = []
    for p in plans_:
        req = svc.plan_requirements(conn, p["id"])
        suggestions = [r for r in req["process"] if r["to_create"] > 0]
        if suggestions or by_plan.get(p["id"]):
            sections.append({"plan": p, "suggestions": suggestions, "orders": by_plan.pop(p["id"], [])})
    others = [o for rows in by_plan.values() for o in rows]  # 已結案計畫或舊版未指定計畫的加工單
    inputs = {o["recipe_id"]: svc.recipe_inputs(conn, o["recipe_id"]) for o in orders}
    return render_template("process.html", sections=sections, others=others, inputs=inputs, status=status,
                           focus=request.args.get("plan", type=int))


@bp.route("/process/complete", methods=["POST"])
@roles_required("office")
def process_complete():
    # 單筆「完成」按鈕優先；否則完成所有勾選項目
    ids = [request.form["one"]] if request.form.get("one") else request.form.getlist("order")
    n = svc.complete_process(get_db(), ids, g.user["id"])
    return done(f"已完成 {n} 張加工單", "main.process", plan=request.form.get("plan", type=int))


@bp.route("/process/<int:oid>/reopen", methods=["POST"])
@roles_required("office")
def process_reopen(oid):
    svc.reopen_process(get_db(), oid)
    return done("已改回待加工", "main.process")


# 庫存 / 盤點 ---------------------------------------------------------------

@bp.route("/stock", methods=["GET", "POST"])
@roles_required("office")
def stock():
    conn = get_db()
    if request.method == "POST":
        require("office")
        mid, qty = int(request.form["material_id"]), num(request.form.get("qty"))
        if qty <= 0:
            raise BusinessError("數量必須大於 0")
        move_type = request.form.get("type", "return")
        if move_type not in ("scrap", "return"):
            abort(400)
        if move_type == "scrap":
            qty = -qty
        svc.record_move(conn, mid, qty, move_type, note=request.form.get("note", ""), user_id=g.user["id"])
        return done("已登錄餘料異動", "main.stock")
    q = request.args.get("q", "").strip()
    sql, params = "SELECT * FROM materials WHERE active = 1", []
    if q:
        sql += " AND name LIKE ?"
        params.append(f"%{q}%")
    materials = conn.execute(sql + " ORDER BY location, name", params).fetchall()
    moves = conn.execute(
        """SELECT sm.*, m.name, m.unit, u.display_name FROM stock_moves sm JOIN materials m ON m.id = sm.material_id
           LEFT JOIN users u ON u.id = sm.user_id ORDER BY sm.id DESC LIMIT 100"""
    ).fetchall()
    all_materials = conn.execute("SELECT id, name, unit FROM materials WHERE active = 1 ORDER BY name").fetchall()
    return render_template("stock.html", materials=materials, all_materials=all_materials,
                           on_hand=svc.stock_on_hand(conn), moves=moves, q=q)


@bp.route("/stocktakes", methods=["GET", "POST"])
@roles_required("office")
def stocktakes():
    conn = get_db()
    if request.method == "POST":
        require("office")
        material_ids = None
        if request.form.get("plan_id"):
            lesson_ids = [r[0] for r in conn.execute("SELECT lesson_id FROM plan_lessons WHERE plan_id = ?",
                                                     (int(request.form["plan_id"]),))]
            material_ids = svc.lesson_materials(conn, lesson_ids)
        st_id = svc.create_stocktake(conn, request.form.get("date") or svc.today(), g.user["id"],
                                     request.form.get("note", ""), material_ids)
        return done("已建立盤點單，請輸入實盤數量", "main.stocktake_detail", sid=st_id)
    rows = conn.execute(
        """SELECT st.*, u.display_name,
                  (SELECT COUNT(*) FROM stocktake_lines l WHERE l.stocktake_id = st.id AND l.counted_qty IS NOT NULL) AS counted,
                  (SELECT COUNT(*) FROM stocktake_lines l WHERE l.stocktake_id = st.id) AS total
           FROM stocktakes st LEFT JOIN users u ON u.id = st.user_id ORDER BY st.id DESC"""
    ).fetchall()
    plans_ = conn.execute("SELECT id, name FROM plans WHERE status != 'closed' ORDER BY id DESC").fetchall()
    return render_template("stocktakes.html", rows=rows, plans=plans_, today=svc.today())


@bp.route("/stocktakes/<int:sid>", methods=["GET", "POST"])
@roles_required("office")
def stocktake_detail(sid):
    conn = get_db()
    st = one("SELECT * FROM stocktakes WHERE id = ?", sid)
    if request.method == "POST":
        require("office")
        if st["status"] != "draft":
            raise BusinessError("此盤點單已過帳")
        for line in conn.execute("SELECT id FROM stocktake_lines WHERE stocktake_id = ?", (sid,)).fetchall():
            conn.execute("UPDATE stocktake_lines SET counted_qty = ? WHERE id = ?",
                         (opt_num(request.form.get(f"count_{line['id']}")), line["id"]))
        if request.form.get("action") == "post":
            svc.post_stocktake(conn, sid, g.user["id"])
            return done("盤點已過帳，差異已調整入餘料", "main.stocktake_detail", sid=sid)
        return done("已暫存盤點數量", "main.stocktake_detail", sid=sid)
    lines = conn.execute(
        """SELECT l.*, m.name, m.unit, m.location FROM stocktake_lines l JOIN materials m ON m.id = l.material_id
           WHERE l.stocktake_id = ? ORDER BY m.location, m.name""",
        (sid,),
    ).fetchall()
    return render_template("stocktake_detail.html", st=st, lines=lines)


# 教室 / 共用器材 -------------------------------------------------------------

@bp.route("/classrooms", methods=["GET", "POST"])
@roles_required("site", "office")
def classrooms():
    conn = get_db()
    if request.method == "POST":
        require("office")
        name = request.form["name"].strip()
        if not name:
            raise BusinessError("教室名稱為必填")
        if conn.execute("SELECT 1 FROM classrooms WHERE name = ?", (name,)).fetchone():
            raise BusinessError("教室已存在")
        conn.execute("INSERT INTO classrooms (name, location) VALUES (?, ?)", (name, request.form.get("location", "")))
        return done(f"已新增教室 {name}", "main.classrooms")
    summary = {}
    for e in svc.equipment_status(conn):
        s = summary.setdefault(e["classroom_id"], {"items": 0, "short": 0, "last": e["check_date"]})
        s["items"] += 1
        s["short"] += 1 if e["shortfall"] > 0 and not e["replenished"] else 0
    rows = conn.execute("SELECT * FROM classrooms ORDER BY name").fetchall()
    return render_template("classrooms.html", rows=rows, summary=summary)


@bp.route("/classrooms/<int:rid>")
@roles_required("site", "office")
def classroom_detail(rid):
    conn = get_db()
    room = one("SELECT * FROM classrooms WHERE id = ?", rid)
    checks = conn.execute(
        "SELECT ec.*, u.display_name FROM equipment_checks ec LEFT JOIN users u ON u.id = ec.user_id"
        " WHERE classroom_id = ? ORDER BY ec.id DESC LIMIT 10",
        (rid,),
    ).fetchall()
    # 教室類分類的材料優先列出
    candidates = conn.execute(
        """SELECT m.id, m.name, m.unit FROM materials m WHERE m.active = 1 AND EXISTS (
             SELECT 1 FROM bom_lines b WHERE b.material_id = m.id AND b.category IN ('教室_設備暨物品','教室_共用器材'))
           ORDER BY m.name"""
    ).fetchall() or conn.execute("SELECT id, name, unit FROM materials WHERE active = 1 ORDER BY name").fetchall()
    return render_template("classroom_detail.html", room=room, status=svc.equipment_status(conn, rid),
                           candidates=candidates, checks=checks, on_hand=svc.stock_on_hand(conn), today=svc.today())


@bp.route("/classrooms/<int:rid>/standard", methods=["POST"])
@roles_required("site", "office")
def classroom_standard(rid):
    one("SELECT id FROM classrooms WHERE id = ?", rid)
    conn = get_db()
    qty, mid = num(request.form.get("standard_qty")), int(request.form["material_id"])
    if qty <= 0:
        conn.execute("DELETE FROM classroom_equipment WHERE classroom_id = ? AND material_id = ?", (rid, mid))
    else:
        conn.execute(
            """INSERT INTO classroom_equipment (classroom_id, material_id, standard_qty) VALUES (?, ?, ?)
               ON CONFLICT (classroom_id, material_id) DO UPDATE SET standard_qty = excluded.standard_qty""",
            (rid, mid, qty),
        )
    return done("已更新標準配置", "main.classroom_detail", rid=rid)


@bp.route("/classrooms/<int:rid>/check", methods=["POST"])
@roles_required("site")
def classroom_check(rid):
    conn = get_db()
    one("SELECT id FROM classrooms WHERE id = ?", rid)
    counts = {}
    for e in conn.execute("SELECT material_id FROM classroom_equipment WHERE classroom_id = ?", (rid,)).fetchall():
        mid = e["material_id"]
        counts[mid] = (num(request.form.get(f"good_{mid}")), num(request.form.get(f"damaged_{mid}")),
                       num(request.form.get(f"missing_{mid}")), request.form.get(f"note_{mid}", "").strip())
    if not counts:
        raise BusinessError("此教室尚未設定標準配置")
    svc.create_equipment_check(conn, rid, request.form.get("date") or svc.today(), counts, g.user["id"],
                               request.form.get("note", ""))
    return done("已送出器材盤點", "main.classroom_detail", rid=rid)


@bp.route("/equipment/replenish/<int:line_id>", methods=["POST"])
@roles_required("office")
def equipment_replenish(line_id):
    svc.replenish_equipment(get_db(), line_id, g.user["id"])
    get_db().commit()
    flash("已從倉庫撥補", "ok")
    return redirect(request.referrer or url_for("main.classrooms"))


# 教室備料確認 ---------------------------------------------------------------

@bp.route("/room-checks")
@roles_required("site", "office")
def room_checks():
    conn = get_db()
    rows = []
    for p in _open_plans(conn):
        rc = svc.room_check(conn, p)
        if rc["items"]:
            room = conn.execute("SELECT name FROM classrooms WHERE id = ?", (p["classroom_id"],)).fetchone() if p["classroom_id"] else None
            rows.append({"plan": p, "classroom": room["name"] if room else "", "rc": rc,
                         "short": sum(1 for i in rc["items"] if i["line"] is not None and i["line"]["short_qty"] > 0)})
    return render_template("room_checks.html", rows=rows)


@bp.route("/room-checks/<int:pid>", methods=["GET", "POST"])
@roles_required("site", "office")
def room_check_detail(pid):
    conn = get_db()
    plan = one("SELECT * FROM plans WHERE id = ?", pid)
    if request.method == "POST":
        require("site")
        if plan["status"] == "closed":
            raise BusinessError("備料計畫已結案")
        ready, shorts, notes = set(), {}, {}
        for item in svc.room_needs(conn, plan):
            key = (item["material_id"], item["category"])
            tag = f"{item['material_id']}_{svc.ROOM_CATEGORIES.index(item['category'])}"
            if request.form.get(f"ready_{tag}"):
                ready.add(key)
            shorts[key] = opt_num(request.form.get(f"short_{tag}"))
            notes[key] = request.form.get(f"note_{tag}", "").strip()
        svc.save_room_check(conn, plan, ready, shorts, notes, g.user["id"])
        return done("已送出教室備料確認，缺少的器材會列入採購與出貨", "main.room_check_detail", pid=pid)
    room = conn.execute("SELECT name FROM classrooms WHERE id = ?", (plan["classroom_id"],)).fetchone() if plan["classroom_id"] else None
    return render_template("room_check.html", plan=plan, rc=svc.room_check(conn, plan), classroom=room["name"] if room else "")


# 教室備料表（教室端）-----------------------------------------------------------

@bp.route("/prep")
@roles_required("site", "designer", "office")
def prep_index():
    conn = get_db()
    rows = []
    for p in _open_plans(conn):
        for l in svc.plan_lessons(conn, p["id"]):
            rows.append({"plan": p, "lesson": l})
    return render_template("prep_index.html", rows=rows,
                           lessons=conn.execute("SELECT * FROM lessons ORDER BY code").fetchall())


# 使用者 -------------------------------------------------------------------

@bp.route("/users", methods=["GET", "POST"])
@roles_required()
def users():
    conn = get_db()
    if request.method == "POST":
        username = request.form["username"].strip()
        if not username:
            raise BusinessError("帳號為必填")
        if err := check_password_policy(request.form.get("password")):
            raise BusinessError(err)
        if request.form.get("role") not in ROLE_LABELS:
            raise BusinessError("角色不正確")
        if conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
            raise BusinessError("帳號已存在")
        create_user(conn, username, request.form.get("display_name") or username, request.form["role"],
                    request.form["password"])
        return done(f"已建立帳號 {username}", "main.users")
    return render_template("users.html", rows=conn.execute("SELECT * FROM users ORDER BY active DESC, role, username").fetchall())


@bp.route("/users/<int:uid>", methods=["POST"])
@roles_required()
def user_update(uid):
    conn = get_db()
    user = one("SELECT * FROM users WHERE id = ?", uid)
    action = request.form.get("action")
    if action == "reset":
        if err := check_password_policy(request.form.get("password")):
            raise BusinessError(err)
        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                     (generate_password_hash(request.form["password"]), uid))
        conn.execute("DELETE FROM login_failures WHERE username = ?", (user["username"],))
        return done(f"已重設 {user['username']} 的密碼", "main.users")
    if action == "save":
        role, active = request.form.get("role"), 1 if request.form.get("active") == "1" else 0
        if role not in ROLE_LABELS:
            raise BusinessError("角色不正確")
        if uid == g.user["id"] and (role != "admin" or not active):
            raise BusinessError("不能停用自己或移除自己的管理員權限")
        conn.execute("UPDATE users SET display_name = ?, role = ?, active = ? WHERE id = ?",
                     (request.form.get("display_name") or user["username"], role, active, uid))
        return done(f"已更新 {user['username']}", "main.users")
    abort(400)

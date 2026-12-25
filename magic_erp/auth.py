import functools
import hmac

import click
from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from .db import get_db
from .services import ROLE_LABELS

bp = Blueprint("auth", __name__)


MAX_FAILURES = 5          # 同一帳號在 LOCK_MINUTES 內最多失敗次數
MAX_IP_FAILURES = 30      # 同一來源 IP 在 LOCK_MINUTES 內最多失敗次數
LOCK_MINUTES = 15
MIN_PASSWORD = 8


@bp.before_app_request
def load_user():
    uid = session.get("user_id")
    g.user = None
    if uid:
        g.user = get_db().execute("SELECT * FROM users WHERE id = ? AND active = 1", (uid,)).fetchone()
        if g.user is None:
            session.clear()


def _client_ip():
    # 經 Cloudflare Tunnel 進來時，真實來源在 CF-Connecting-IP；本機直連則用 remote_addr
    if request.remote_addr in ("127.0.0.1", "::1"):
        return request.headers.get("CF-Connecting-IP") or request.remote_addr
    return request.remote_addr


def _locked(conn, username, ip):
    since = f"-{LOCK_MINUTES} minutes"
    by_user = conn.execute(
        "SELECT COUNT(*) FROM login_failures WHERE username = ? AND at > datetime('now', ?)", (username, since)
    ).fetchone()[0]
    by_ip = conn.execute(
        "SELECT COUNT(*) FROM login_failures WHERE ip = ? AND at > datetime('now', ?)", (ip, since)
    ).fetchone()[0]
    return by_user >= MAX_FAILURES or by_ip >= MAX_IP_FAILURES


def check_password_policy(password):
    if len(password or "") < MIN_PASSWORD:
        return f"密碼至少 {MIN_PASSWORD} 個字元"
    if password.isdigit():
        return "密碼不可以只有數字"
    return None


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        conn = get_db()
        username = request.form.get("username", "").strip()
        ip = _client_ip()
        if _locked(conn, username, ip):
            flash(f"登入失敗次數過多，請 {LOCK_MINUTES} 分鐘後再試", "error")
            return render_template("login.html"), 429
        user = conn.execute("SELECT * FROM users WHERE username = ? AND active = 1", (username,)).fetchone()
        if user and check_password_hash(user["password_hash"], request.form.get("password", "")):
            conn.execute("DELETE FROM login_failures WHERE username = ?", (username,))
            conn.commit()
            session.clear()
            session.permanent = True
            session["user_id"] = user["id"]
            nxt = request.args.get("next") or ""
            # 只允許站內相對路徑，避免被導到外部網站
            if not nxt.startswith("/") or nxt.startswith("//"):
                nxt = url_for("main.dashboard")
            return redirect(nxt)
        conn.execute("INSERT INTO login_failures (username, ip) VALUES (?, ?)", (username, ip))
        conn.execute("DELETE FROM login_failures WHERE at < datetime('now', '-1 day')")
        conn.commit()
        flash("帳號或密碼錯誤", "error")
    return render_template("login.html")


@bp.route("/desktop-login/<token>")
def desktop_login(token):
    """桌面版：視窗開啟時以啟動當下產生的一次性密鑰，自動以管理員登入（只有該視窗知道這個網址）。"""
    expected = current_app.config.get("DESKTOP_TOKEN")
    if not expected or not hmac.compare_digest(token, expected):
        abort(404)
    user = get_db().execute("SELECT * FROM users WHERE role = 'admin' AND active = 1 ORDER BY id").fetchone()
    if user is None:
        return redirect(url_for("auth.login"))
    session.clear()
    session.permanent = True
    session["user_id"] = user["id"]
    return redirect(url_for("main.dashboard"))


@bp.route("/logout", methods=["GET", "POST"])
def logout():
    session.clear()
    return redirect(url_for("auth.login"))


def login_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if g.user is None:
            return redirect(url_for("auth.login", next=request.path))
        return view(*args, **kwargs)

    return wrapped


@bp.route("/account/password", methods=["GET", "POST"])
@login_required
def change_password():
    if request.method == "POST":
        conn = get_db()
        new = request.form.get("new_password", "")
        if not check_password_hash(g.user["password_hash"], request.form.get("old_password", "")):
            flash("目前密碼不正確", "error")
        elif new != request.form.get("confirm_password"):
            flash("兩次輸入的新密碼不一致", "error")
        elif err := check_password_policy(new):
            flash(err, "error")
        else:
            conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (generate_password_hash(new), g.user["id"]))
            conn.commit()
            flash("密碼已更新", "ok")
            return redirect(url_for("main.dashboard"))
    return render_template("password.html")


def can(*roles):
    """目前使用者是否具備任一角色；admin 永遠可以。"""
    return g.user is not None and (g.user["role"] == "admin" or g.user["role"] in roles)


def roles_required(*roles):
    def decorator(view):
        @functools.wraps(view)
        @login_required
        def wrapped(*args, **kwargs):
            if not can(*roles):
                abort(403)
            return view(*args, **kwargs)

        return wrapped

    return decorator


@bp.app_context_processor
def inject_can():
    return {"can": can}


def create_user(conn, username, display_name, role, password):
    if role not in ROLE_LABELS:
        raise ValueError(f"未知角色：{role}")
    conn.execute(
        "INSERT INTO users (username, display_name, role, password_hash) VALUES (?, ?, ?, ?)",
        (username, display_name, role, generate_password_hash(password)),
    )


@click.command("create-user")
@click.argument("username")
@click.argument("role", type=click.Choice(list(ROLE_LABELS)))
@click.option("--name", default=None, help="顯示名稱")
@click.password_option()
def create_user_command(username, role, name, password):
    """建立使用者帳號。"""
    conn = get_db()
    create_user(conn, username, name or username, role, password)
    conn.commit()
    click.echo(f"已建立 {username}（{ROLE_LABELS[role]}）")

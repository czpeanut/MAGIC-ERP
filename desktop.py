"""MAGIC-ERP 桌面版：雙擊執行後直接開啟程式視窗，不需要另外開瀏覽器。

    MAGIC-ERP.exe            # 只在這台電腦使用（自動以管理員登入）
    MAGIC-ERP.exe --lan      # 同時開放同網路的其他電腦用瀏覽器連入（port 8000）
    MAGIC-ERP.exe --check    # 自我檢查：啟動後確認頁面正常即結束（打包驗證用）

資料放在執行檔旁的 data/ 資料夾（magic_erp.sqlite3）。要沿用既有資料，
把原本 instance/magic_erp.sqlite3 複製到 data/ 即可。
"""

import os
import secrets
import socket
import sys
import threading
import traceback
import urllib.request
from pathlib import Path

APP_NAME = "MAGIC-ERP"
LAN_PORT = 8000


def app_dir():
    if getattr(sys, "frozen", False):  # PyInstaller 打包後
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def data_dir():
    """優先使用執行檔旁的 data/；那裡不能寫入（例如放在 Program Files）時改用使用者資料夾。"""
    for path in (app_dir() / "data", Path(os.environ.get("LOCALAPPDATA") or Path.home()) / APP_NAME):
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe = path / ".write_test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return path
        except OSError:
            continue
    raise RuntimeError("找不到可以寫入資料的資料夾")


def message_box(text, title=APP_NAME):
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x40)
    else:
        print(f"{title}: {text}")


def lan_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.168.0.1", 80))  # 不會真的送出封包，只用來取得本機網卡位址
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def ensure_admin(app, data):
    """全新的資料庫沒有任何帳號時，建立 admin 並把密碼寫在 data/管理員密碼.txt（其他電腦連入時使用）。"""
    from magic_erp.auth import create_user
    from magic_erp.db import connect

    conn = connect(app.config["DATABASE"])
    try:
        if not conn.execute("SELECT 1 FROM users WHERE role = 'admin' AND active = 1").fetchone():
            password = secrets.token_urlsafe(9)
            username = "admin" if not conn.execute("SELECT 1 FROM users WHERE username = 'admin'").fetchone() else "admin2"
            create_user(conn, username, "管理員", "admin", password)
            conn.commit()
            (data / "管理員密碼.txt").write_text(
                f"帳號：{username}\n密碼：{password}\n\n本機開啟程式會自動登入；其他電腦連入時才需要輸入。"
                "登入後請到右上角「改密碼」更換，並刪除這個檔案。\n", encoding="utf-8")
    finally:
        conn.close()


def start_server(lan):
    data = data_dir()
    os.environ["MAGIC_ERP_INSTANCE"] = str(data)
    os.environ.setdefault("MAGIC_ERP_DB", str(data / "magic_erp.sqlite3"))

    from waitress.server import create_server

    from magic_erp import create_app

    app = create_app()
    app.config["DESKTOP_TOKEN"] = secrets.token_urlsafe(32)
    ensure_admin(app, data)
    server = create_server(app, host="0.0.0.0" if lan else "127.0.0.1", port=LAN_PORT if lan else 0, threads=8)
    threading.Thread(target=server.run, daemon=True).start()
    port = server.effective_port
    return app, f"http://127.0.0.1:{port}", port


def self_check():
    app, base, _ = start_server(lan=False)
    with urllib.request.urlopen(base + "/login", timeout=10) as resp:
        assert resp.status == 200 and "MAGIC" in resp.read().decode("utf-8")
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
    with opener.open(f"{base}/desktop-login/{app.config['DESKTOP_TOKEN']}", timeout=10) as resp:
        assert "待辦總覽" in resp.read().decode("utf-8")
    print("self-check OK:", app.config["DATABASE"])


def main():
    if "--check" in sys.argv:
        self_check()
        return
    lan = "--lan" in sys.argv
    try:
        app, base, port = start_server(lan)
    except OSError as exc:
        message_box(f"無法啟動（port {LAN_PORT} 可能已被使用，或程式已經開著）：\n{exc}")
        return
    url = f"{base}/desktop-login/{app.config['DESKTOP_TOKEN']}"
    title = APP_NAME + (f"　（其他電腦連入：http://{lan_ip()}:{port}）" if lan else "")
    try:
        import webview

        webview.settings["ALLOW_DOWNLOADS"] = True  # 匯出 Excel、下載採購單
        webview.create_window(title, url, width=1400, height=900, min_size=(1000, 650), text_select=True)
        webview.start()
    except Exception:  # 沒有 WebView2 等情況：改用預設瀏覽器開啟
        import webbrowser

        (data_dir() / "desktop_error.log").write_text(traceback.format_exc(), encoding="utf-8")
        webbrowser.open(url)
        message_box("無法開啟程式視窗，已改用瀏覽器開啟。\n\n按「確定」會關閉系統，請先存好資料。")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log = traceback.format_exc()
        try:
            (data_dir() / "desktop_error.log").write_text(log, encoding="utf-8")
        except Exception:
            pass
        if "--check" not in sys.argv:  # 自我檢查時不跳視窗，避免自動打包流程卡住
            message_box("啟動失敗：\n" + log[-800:])
        sys.exit(1)

"""在本機啟動 MAGIC-ERP，並讓同一個網路的其他電腦連入。

    python serve.py            # 預設 port 8000
    python serve.py 8080       # 指定 port
    python serve.py --local    # 只接受本機連線（搭配 Cloudflare Tunnel 時使用）
    python serve.py --https    # 外部經 HTTPS 進入時，登入 cookie 只走加密連線
"""

import os
import socket
import sys

from waitress import serve

from magic_erp import create_app


def lan_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.168.0.1", 80))  # 不會真的送出封包，只用來取得本機網卡位址
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    local_only = "--local" in sys.argv
    port = int(args[0]) if args else 8000
    if "--https" in sys.argv:
        os.environ["MAGIC_ERP_HTTPS"] = "1"
    app = create_app()
    print("MAGIC-ERP 已啟動")
    print(f"  本機：        http://127.0.0.1:{port}")
    if local_only:
        print("  僅限本機連線（外部請透過 Cloudflare Tunnel）")
    else:
        print(f"  其他電腦連入：http://{lan_ip()}:{port}")
    print(f"  資料庫：      {app.config['DATABASE']}")
    print("關閉這個視窗或按 Ctrl+C 停止。")
    serve(app, host="127.0.0.1" if local_only else "0.0.0.0", port=port, threads=8)

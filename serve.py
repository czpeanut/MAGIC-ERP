"""在本機啟動 MAGIC-ERP，並讓同一個網路的其他電腦連入。

    python serve.py            # 預設 port 8000
    python serve.py 8080       # 指定 port
"""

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
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    app = create_app()
    print("MAGIC-ERP 已啟動")
    print(f"  本機：        http://127.0.0.1:{port}")
    print(f"  其他電腦連入：http://{lan_ip()}:{port}")
    print(f"  資料庫：      {app.config['DATABASE']}")
    print("關閉這個視窗或按 Ctrl+C 停止。")
    serve(app, host="0.0.0.0", port=port, threads=8)

# PyInstaller 打包設定：pyinstaller magic-erp.spec → dist/MAGIC-ERP(.exe)
import sys

a = Analysis(
    ["desktop.py"],
    datas=[
        ("magic_erp/templates", "magic_erp/templates"),
        ("magic_erp/static", "magic_erp/static"),
        ("magic_erp/schema.sql", "magic_erp"),
    ],
    hiddenimports=["waitress"],
    excludes=["tkinter", "pytest"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    name="MAGIC-ERP",
    console=False,  # 不顯示黑色命令列視窗
    upx=False,      # 不壓縮，減少防毒軟體誤判
)

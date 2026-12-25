# MAGIC-ERP

實驗課程備料 ERP。取代目前以「材料總表（每個站-堂一份 .xlsm）」運作的 Excel 流程，
沿用總表的欄位與出貨量公式，並把採購、加工、出貨改為依備料計畫集中管理。

## 安裝與啟動

```bash
pip install -r requirements.txt
flask --app magic_erp seed      # 選用：建立範例資料，帳號 admin / designer / office / site，密碼皆 1234
flask --app magic_erp run
```

正式使用：

```bash
export MAGIC_ERP_SECRET='換成隨機字串'
export MAGIC_ERP_DB=/path/to/magic_erp.sqlite3
flask --app magic_erp create-user admin 管理員 admin
```

## 在自己的電腦上開給同網路的人一起用（測試）

1. 安裝 Python 3.10 以上（Windows 安裝時勾選「Add python.exe to PATH」）。
2. 下載本專案，把資料庫檔 `magic_erp.sqlite3` 放到專案裡的 `instance/` 資料夾。
3. 啟動：Windows 雙擊 `start-windows.bat`；Mac 雙擊 `start-mac.command`（第一次會自動安裝套件）。
4. 視窗會顯示「其他電腦連入：http://192.168.x.x:8000」，同一個 Wi-Fi／區網的電腦用瀏覽器開這個網址。
5. Windows 第一次啟動若跳出防火牆詢問，請勾選「私人網路」並允許。

要讓外部的人連進來，請看 [docs/對外連線.md](docs/對外連線.md)（Tailscale 或 Cloudflare Tunnel，**不要直接開通訊埠**）。

注意：這台電腦要保持開機、視窗不要關；資料都在 `instance/magic_erp.sqlite3`，請定期複製備份。

## 從 Excel 移轉

1. 以 designer 或 office 帳號登入 →「匯入」。
2. 一次選取所有站-堂的「材料總表_x-x.xlsm」，先勾「只檢查不寫入」看報告（單位不一致、疑似同物異名、無法計算的列）。
3. 取消勾選後正式匯入。可選擇：
   - 依「教室備料資訊」一併建立備料計畫；
   - 把「一點_庫存表」的數量轉成盤點單草稿（確認後過帳成為期初餘料）。
4. 到「材料」處理疑似同物異名（合併），到「加工配方」確認配方。

同一站-堂重新匯入會取代該站-堂的總表列；「總表」頁可把任一站-堂匯出回總表 ver.2 格式。

## 每期流程

匯入／維護總表 → 建立備料計畫 → 教室備料確認（教室端器材）→ 採購需求（可扣除餘料）→ 加工（可勾選批次完成）→ 清點出貨 → 教室簽收 → 結案

| 角色 | 可使用 |
|---|---|
| 管理員 | 全部，含帳號管理 |
| 課程人員 | 總表、加工配方、材料、匯入 |
| 行政 | 備料計畫、採購需求、加工、出貨、盤點、餘料（材料可檢視） |
| 教室人員 | 教室備料表、教室備料確認、教室器材清點、簽收出貨包 |

設計說明與 Excel 對照見 [docs/系統設計.md](docs/系統設計.md)。

## 測試

```bash
pip install pytest
python -m pytest -q
```

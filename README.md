# MAGIC-ERP

實驗課程備料 ERP。取代目前以「材料總表（每個站-堂一份 .xlsm）」運作的 Excel 流程，
沿用總表的欄位與出貨量公式，並把庫存、加工、出貨改為集中管理。

## 安裝與啟動

```bash
pip install -r requirements.txt
flask --app magic_erp seed      # 選用：建立範例資料，帳號 admin / designer / warehouse / site / office，密碼皆 1234
flask --app magic_erp run
```

正式使用：

```bash
export MAGIC_ERP_SECRET='換成隨機字串'
export MAGIC_ERP_DB=/path/to/magic_erp.sqlite3
flask --app magic_erp create-user admin 管理員 admin
```

## 從 Excel 移轉

1. 以 designer 或 office 帳號登入 →「匯入」。
2. 一次選取所有站-堂的「材料總表_x-x.xlsm」，先勾「只檢查不寫入」看報告（單位不一致、疑似同物異名、無法計算的列）。
3. 取消勾選後正式匯入。可選擇：
   - 依「教室備料資訊」一併建立備料計畫；
   - 把「一點_庫存表」的數量轉成盤點單草稿（確認後過帳成為期初庫存）。
4. 到「材料」處理疑似同物異名（合併），到「加工配方」確認配方。

同一站-堂重新匯入會取代該站-堂的總表列；「總表」頁可把任一站-堂匯出回總表 ver.2 格式。

## 每期流程

匯入／維護總表 → 建立備料計畫 → 一點盤點 → 採購需求（採購入庫）→ 二點加工 → 二點清點出貨 → 三點確認收貨 → 主管簽核

設計說明與 Excel 對照見 [docs/系統設計.md](docs/系統設計.md)。

## 測試

```bash
pip install pytest
python -m pytest -q
```

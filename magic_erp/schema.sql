-- MAGIC-ERP 資料庫結構（依「材料總表」Excel 流程設計）
--
-- Excel 對照：
--   總表 ver.2           → materials / lessons / bom_lines / recipes / recipe_inputs
--   教室備料資訊         → plans / plan_lessons
--   一點_庫存表          → stocktakes / stocktake_lines（庫存改由 stock_moves 自動累計）
--   採購_材料暨數量列表  → 由 services.plan_requirements() 依備料計畫即時計算
--   二點_加工表          → process_orders
--   二點+三點_出貨單     → shipments / shipment_lines
--   教室現場_備料表      → 由 services.prep_sheet() 即時計算
--   共用器材盤點         → classroom_equipment / equipment_checks

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY,
    username      TEXT NOT NULL UNIQUE,
    display_name  TEXT NOT NULL,
    role          TEXT NOT NULL CHECK (role IN ('admin','designer','warehouse','site','office')),
    password_hash TEXT NOT NULL,
    active        INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS login_failures (
    id       INTEGER PRIMARY KEY,
    username TEXT NOT NULL,
    ip       TEXT,
    at       TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_login_failures ON login_failures (username, at);

-- 材料主檔：同一個品名只有一筆，各站-堂共用（含加工原料）
CREATE TABLE IF NOT EXISTS materials (
    id            INTEGER PRIMARY KEY,
    code          TEXT NOT NULL UNIQUE,
    name          TEXT NOT NULL UNIQUE,
    unit          TEXT NOT NULL DEFAULT '個',
    spec          TEXT NOT NULL DEFAULT '',
    safety_stock  REAL NOT NULL DEFAULT 0,
    location      TEXT NOT NULL DEFAULT '',
    purchase_note TEXT NOT NULL DEFAULT '',
    note          TEXT NOT NULL DEFAULT '',
    active        INTEGER NOT NULL DEFAULT 1,
    supplier      TEXT NOT NULL DEFAULT ''
);

-- 站-堂（課號），例如 3-1
CREATE TABLE IF NOT EXISTS lessons (
    id          INTEGER PRIMARY KEY,
    code        TEXT NOT NULL UNIQUE,
    title       TEXT NOT NULL DEFAULT '',
    source_file TEXT NOT NULL DEFAULT '',
    imported_at TEXT
);

-- 加工配方：一個加工品（產物）+ 加工標題 = 一個配方，可有多種原料
CREATE TABLE IF NOT EXISTS recipes (
    id         INTEGER PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES materials(id),
    title      TEXT NOT NULL,
    method     TEXT NOT NULL DEFAULT '',
    -- 原料含產物本身（例如「檢查/分裝材料包」）：產物照樣採購，加工只耗用其他原料、不另產出庫存
    self_input INTEGER NOT NULL DEFAULT 0,
    UNIQUE (product_id, title)
);

-- qty_per_unit：每 1 單位產物需要多少原料（總表 L 欄）
CREATE TABLE IF NOT EXISTS recipe_inputs (
    id           INTEGER PRIMARY KEY,
    recipe_id    INTEGER NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
    raw_id       INTEGER NOT NULL REFERENCES materials(id),
    qty_per_unit REAL NOT NULL,
    UNIQUE (recipe_id, raw_id)
);

-- 總表 ver.2 的每一列（多原料加工品的多列合併為一列 + 配方）
-- usage: normal 一般 / demo 示範 / gift 禮物（一律納入）/ gift_regular 禮物-常態 / gift_camp 禮物-營隊
CREATE TABLE IF NOT EXISTS bom_lines (
    id            INTEGER PRIMARY KEY,
    lesson_id     INTEGER NOT NULL REFERENCES lessons(id) ON DELETE CASCADE,
    seq           INTEGER NOT NULL DEFAULT 0,
    experiment    TEXT NOT NULL DEFAULT '',
    usage         TEXT NOT NULL DEFAULT 'normal'
                  CHECK (usage IN ('normal','demo','gift','gift_regular','gift_camp')),
    material_id   INTEGER NOT NULL REFERENCES materials(id),
    category      TEXT NOT NULL,
    group_size    REAL NOT NULL DEFAULT 0,   -- D 幾人一組
    per_group     REAL NOT NULL DEFAULT 0,   -- E 單組數量
    per_class     REAL NOT NULL DEFAULT 0,   -- F 單班數量
    extra         REAL NOT NULL DEFAULT 0,   -- H 多備數量（單位依分類，見 services.extra_unit）
    recipe_id     INTEGER REFERENCES recipes(id),
    prep_title    TEXT NOT NULL DEFAULT '',  -- P 備料標題
    pre_class     TEXT NOT NULL DEFAULT '',  -- Q 課前備料
    post_class    TEXT NOT NULL DEFAULT '',  -- R 課後處理
    remark        TEXT NOT NULL DEFAULT '',  -- S 備註
    purchase_note TEXT NOT NULL DEFAULT ''   -- T 採購備註
);
CREATE INDEX IF NOT EXISTS idx_bom_lesson ON bom_lines(lesson_id);

-- 開設教室（據點）
CREATE TABLE IF NOT EXISTS classrooms (
    id       INTEGER PRIMARY KEY,
    name     TEXT NOT NULL UNIQUE,
    location TEXT NOT NULL DEFAULT ''
);

-- 備料計畫（教室備料資訊）：一個計畫可包含多個站-堂
-- categories：勾選的「所需採購分類」，以逗號分隔的分類代碼
-- status: draft 規劃中 / active 執行中 / closed 已結案
CREATE TABLE IF NOT EXISTS plans (
    id             INTEGER PRIMARY KEY,
    name           TEXT NOT NULL,
    year           INTEGER,
    season         TEXT NOT NULL DEFAULT '',
    classroom_id   INTEGER REFERENCES classrooms(id),
    room_count     REAL NOT NULL DEFAULT 1,  -- 開設教室總數
    capacity       REAL NOT NULL DEFAULT 0,  -- 單班容納人數
    class_count    REAL NOT NULL DEFAULT 0,  -- 開設班/梯數
    total_students REAL NOT NULL DEFAULT 0,  -- 上課總人數
    teacher_count  REAL NOT NULL DEFAULT 0,  -- 備課講師人數
    categories     TEXT NOT NULL DEFAULT '',
    -- 1：教室類與課程_非耗材留在教室跨堂沿用，計畫內取各堂最大量、後續堂次只補差額
    -- 0：與 Excel 相同，每堂各自計算出貨量
    reuse_fixed    INTEGER NOT NULL DEFAULT 1,
    -- 時程：上課日前幾天要完成採購到貨／加工／出貨
    purchase_lead  INTEGER NOT NULL DEFAULT 14,
    process_lead   INTEGER NOT NULL DEFAULT 7,
    ship_lead      INTEGER NOT NULL DEFAULT 3,
    status         TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','active','closed')),
    note           TEXT NOT NULL DEFAULT '',
    created_by     INTEGER REFERENCES users(id),
    created_at     TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS plan_lessons (
    plan_id   INTEGER NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    lesson_id INTEGER NOT NULL REFERENCES lessons(id),
    class_date TEXT,  -- 上課日期（第一天）
    PRIMARY KEY (plan_id, lesson_id)
);

-- 庫存異動帳：唯一的庫存事實來源（含原料）
-- type: purchase 採購入庫 / adjust 盤點調整 / process_out 加工耗用 / process_in 加工產出
--       ship 出貨 / return 退回 / equip_out 撥補教室 / scrap 報廢
CREATE TABLE IF NOT EXISTS stock_moves (
    id          INTEGER PRIMARY KEY,
    material_id INTEGER NOT NULL REFERENCES materials(id),
    qty         REAL NOT NULL,
    type        TEXT NOT NULL,
    ref_type    TEXT NOT NULL DEFAULT '',
    ref_id      INTEGER,
    note        TEXT NOT NULL DEFAULT '',
    user_id     INTEGER REFERENCES users(id),
    created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_moves_material ON stock_moves(material_id);

-- 盤點單（一點_庫存表）
CREATE TABLE IF NOT EXISTS stocktakes (
    id      INTEGER PRIMARY KEY,
    date    TEXT NOT NULL,
    status  TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','posted')),
    user_id INTEGER REFERENCES users(id),
    note    TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS stocktake_lines (
    id           INTEGER PRIMARY KEY,
    stocktake_id INTEGER NOT NULL REFERENCES stocktakes(id) ON DELETE CASCADE,
    material_id  INTEGER NOT NULL REFERENCES materials(id),
    system_qty   REAL NOT NULL,
    counted_qty  REAL,
    UNIQUE (stocktake_id, material_id)
);

-- 加工單（二點_加工表）
-- status: todo 待加工 / doing 加工中（已扣原料）/ review 待確認 / done 已入庫
CREATE TABLE IF NOT EXISTS process_orders (
    id           INTEGER PRIMARY KEY,
    recipe_id    INTEGER NOT NULL REFERENCES recipes(id),
    qty          REAL NOT NULL,
    due_date     TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'todo' CHECK (status IN ('todo','doing','review','done')),
    plan_id      INTEGER REFERENCES plans(id),
    good_qty     REAL,
    created_by   INTEGER REFERENCES users(id),
    confirmed_by INTEGER REFERENCES users(id),
    note         TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- 出貨單（二點+三點_出貨單）：每個計畫 × 站-堂一張
-- status: draft 待出貨 / shipped 二點已清點出貨 / received 三點已確認收貨
CREATE TABLE IF NOT EXISTS shipments (
    id          INTEGER PRIMARY KEY,
    plan_id     INTEGER NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    lesson_id   INTEGER NOT NULL REFERENCES lessons(id),
    status      TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','shipped','received')),
    created_by  INTEGER REFERENCES users(id),
    shipped_by  INTEGER REFERENCES users(id),
    shipped_at  TEXT,
    received_by INTEGER REFERENCES users(id),
    received_at TEXT,
    approved_by INTEGER REFERENCES users(id),
    approved_at TEXT,
    UNIQUE (plan_id, lesson_id)
);

CREATE TABLE IF NOT EXISTS shipment_lines (
    id          INTEGER PRIMARY KEY,
    shipment_id INTEGER NOT NULL REFERENCES shipments(id) ON DELETE CASCADE,
    material_id INTEGER NOT NULL REFERENCES materials(id),
    category    TEXT NOT NULL,
    planned_qty REAL NOT NULL,
    packed_qty  REAL,                       -- 二點填寫清點數量
    received    INTEGER NOT NULL DEFAULT 0, -- 三點清點確認
    remark      TEXT NOT NULL DEFAULT '',
    UNIQUE (shipment_id, material_id, category)
);

-- 教室共用器材：標準配置與現場盤點
CREATE TABLE IF NOT EXISTS classroom_equipment (
    id           INTEGER PRIMARY KEY,
    classroom_id INTEGER NOT NULL REFERENCES classrooms(id) ON DELETE CASCADE,
    material_id  INTEGER NOT NULL REFERENCES materials(id),
    standard_qty REAL NOT NULL,
    UNIQUE (classroom_id, material_id)
);

CREATE TABLE IF NOT EXISTS equipment_checks (
    id           INTEGER PRIMARY KEY,
    classroom_id INTEGER NOT NULL REFERENCES classrooms(id) ON DELETE CASCADE,
    date         TEXT NOT NULL,
    user_id      INTEGER REFERENCES users(id),
    note         TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS equipment_check_lines (
    id          INTEGER PRIMARY KEY,
    check_id    INTEGER NOT NULL REFERENCES equipment_checks(id) ON DELETE CASCADE,
    material_id INTEGER NOT NULL REFERENCES materials(id),
    good_qty    REAL NOT NULL DEFAULT 0,
    damaged_qty REAL NOT NULL DEFAULT 0,
    missing_qty REAL NOT NULL DEFAULT 0,
    replenished INTEGER NOT NULL DEFAULT 0,
    note        TEXT NOT NULL DEFAULT ''
);

-- 匯入紀錄
CREATE TABLE IF NOT EXISTS import_logs (
    id         INTEGER PRIMARY KEY,
    filename   TEXT NOT NULL,
    lesson     TEXT NOT NULL DEFAULT '',
    summary    TEXT NOT NULL DEFAULT '',
    user_id    INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- 別名：匯入或輸入時，別名自動對應到既有材料（同物異名合併後保留）
CREATE TABLE IF NOT EXISTS material_aliases (
    id          INTEGER PRIMARY KEY,
    alias       TEXT NOT NULL,
    alias_key   TEXT NOT NULL UNIQUE,
    material_id INTEGER NOT NULL REFERENCES materials(id) ON DELETE CASCADE
);

-- 單位換算：以其他單位填寫時，1 unit = factor 主檔單位
CREATE TABLE IF NOT EXISTS material_units (
    id          INTEGER PRIMARY KEY,
    material_id INTEGER NOT NULL REFERENCES materials(id) ON DELETE CASCADE,
    unit        TEXT NOT NULL,
    factor      REAL NOT NULL CHECK (factor > 0),
    UNIQUE (material_id, unit)
);

-- 採購單：依廠商分張；下單後計入「已訂購」，到貨入庫後完成
CREATE TABLE IF NOT EXISTS purchase_orders (
    id          INTEGER PRIMARY KEY,
    supplier    TEXT NOT NULL DEFAULT '',
    plan_id     INTEGER REFERENCES plans(id),
    status      TEXT NOT NULL DEFAULT 'ordered' CHECK (status IN ('ordered','received','cancelled')),
    note        TEXT NOT NULL DEFAULT '',
    created_by  INTEGER REFERENCES users(id),
    created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    received_by INTEGER REFERENCES users(id),
    received_at TEXT
);
CREATE TABLE IF NOT EXISTS purchase_order_lines (
    id           INTEGER PRIMARY KEY,
    po_id        INTEGER NOT NULL REFERENCES purchase_orders(id) ON DELETE CASCADE,
    material_id  INTEGER NOT NULL REFERENCES materials(id),
    qty          REAL NOT NULL CHECK (qty > 0),
    received_qty REAL NOT NULL DEFAULT 0,
    UNIQUE (po_id, material_id)
);

-- 採購需求「扣除餘料」：每個備料計畫自行填寫要從餘料取用多少（預設 0，不自動扣庫存）
CREATE TABLE IF NOT EXISTS plan_deductions (
    plan_id     INTEGER NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    material_id INTEGER NOT NULL REFERENCES materials(id),
    qty         REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (plan_id, material_id)
);

-- 教室備料確認：教室類器材由教室人員勾選是否已備妥，缺少的數量才列入採購與出貨
CREATE TABLE IF NOT EXISTS room_checks (
    plan_id      INTEGER PRIMARY KEY REFERENCES plans(id) ON DELETE CASCADE,
    confirmed_by INTEGER REFERENCES users(id),
    confirmed_at TEXT,
    note         TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS room_check_lines (
    plan_id     INTEGER NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    material_id INTEGER NOT NULL REFERENCES materials(id),
    category    TEXT NOT NULL,
    need_qty    REAL NOT NULL,
    ready       INTEGER NOT NULL DEFAULT 0,
    short_qty   REAL NOT NULL DEFAULT 0,
    note        TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (plan_id, material_id, category)
);

-- ============================================================
--  链上招投标 · 链下索引库（SQLite）
--  定位：链是业务主库，本库只是"事件索引 + 文件索引"，
--        任何时候都可以 drop 掉、从链上重放重建。
--  十张主表对应报告 3.3 的十类实体。
-- ============================================================

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- 1. 主体：招标方、投标方、监管方都在这张表
CREATE TABLE IF NOT EXISTS party (
    address           TEXT PRIMARY KEY,
    role              TEXT NOT NULL DEFAULT 'other',   -- tenderer / bidder / regulator / committee / other
    label             TEXT,
    -- 与 BidderRegistry.Status 同号：0 未申请 1 待审核 2 正常 3 暂停 4 注销
    -- 只有 2（Active）才允许投标，其余一律 isEligible=false
    registry_status   INTEGER,
    license_hash      TEXT,
    license_level     INTEGER,
    applied_at        INTEGER,                          -- 提交备案申请的时间
    reviewed_at       INTEGER,                          -- 最近一次审核动作的时间
    first_seen_block  INTEGER NOT NULL,
    first_seen_tx     TEXT,
    created_at        TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 2. 招标项目主表
CREATE TABLE IF NOT EXISTS tender (
    address            TEXT PRIMARY KEY,
    tenderer           TEXT NOT NULL,
    title              TEXT,
    budget             TEXT NOT NULL,                   -- wei 十进制字符串
    commit_deadline    INTEGER NOT NULL,
    reveal_deadline    INTEGER NOT NULL,
    delivery_deadline  INTEGER NOT NULL DEFAULT 0,
    bid_bond           TEXT NOT NULL DEFAULT '0',        -- 承诺时才知道，先占位
    milestone_count    INTEGER NOT NULL DEFAULT 0,
    escrow             TEXT,
    state              INTEGER NOT NULL DEFAULT 1,      -- 与合约枚举同号
    winner             TEXT,
    winning_price      TEXT,
    valid_reveals      INTEGER NOT NULL DEFAULT 0,
    released_amount    TEXT NOT NULL DEFAULT '0',
    doc_hash           TEXT,                            -- 招标文件哈希，发布时上链，事后不可改
    addenda_count      INTEGER NOT NULL DEFAULT 0,      -- 澄清补遗条数
    fund_deadline      INTEGER NOT NULL DEFAULT 0,      -- 定标后存入项目款的最后期限
    cancel_requested   INTEGER NOT NULL DEFAULT 0,      -- 揭示期撤销申请（1 = 已提交，待监管批准）
    aborted            INTEGER NOT NULL DEFAULT 0,      -- 招标方逾期未存项目款，已解约
    compensation_pool  TEXT NOT NULL DEFAULT '0',       -- 撤销补偿池余额（wei）
    created_block      INTEGER NOT NULL,
    created_tx         TEXT,
    created_at         TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_tender_tenderer ON tender(tenderer);
CREATE INDEX IF NOT EXISTS idx_tender_state    ON tender(state);

-- 3. 标段：本期一项目一标段，保留表结构以便扩展多标段
CREATE TABLE IF NOT EXISTS lot (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    tender    TEXT NOT NULL REFERENCES tender(address),
    lot_no    INTEGER NOT NULL DEFAULT 1,
    name      TEXT,
    budget    TEXT,
    UNIQUE(tender, lot_no)
);

-- 4. 承诺：只存哈希与盐的指纹，绝不存盐本身
CREATE TABLE IF NOT EXISTS commitment (
    tender            TEXT NOT NULL,
    bidder            TEXT NOT NULL,
    commitment_hash   TEXT NOT NULL,
    salt_fingerprint  TEXT,                             -- SHA-256(salt) 前 16 字节，用于核对凭证
    voucher_hash      TEXT,                             -- 承诺凭证文件的 SHA-256
    bond_amount       TEXT,
    block_number      INTEGER NOT NULL,
    log_index         INTEGER NOT NULL,
    tx_hash           TEXT NOT NULL,
    block_time        INTEGER,
    PRIMARY KEY (tender, bidder)
);
CREATE INDEX IF NOT EXISTS idx_commitment_bidder ON commitment(bidder);

-- 5. 揭示记录：一次揭示一行，失败也留痕（ok=0）
CREATE TABLE IF NOT EXISTS reveal (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    tender       TEXT NOT NULL,
    bidder       TEXT NOT NULL,
    price        TEXT,                                  -- 失败时为 NULL
    ok           INTEGER NOT NULL,
    order_no     INTEGER,                               -- 揭示序号，并列定标用
    fail_count   INTEGER NOT NULL DEFAULT 0,
    block_number INTEGER NOT NULL,
    log_index    INTEGER NOT NULL,
    tx_hash      TEXT NOT NULL,
    block_time   INTEGER,
    UNIQUE(tx_hash, log_index)
);
CREATE INDEX IF NOT EXISTS idx_reveal_tender ON reveal(tender, ok, price);

-- 6. 保证金：一条记录一个三态流转
--    locked → converted（中标转履约保证金）
--    locked → refunded （未中标/流标/撤销退还）
--    locked → slashed  （未揭示被罚没）
CREATE TABLE IF NOT EXISTS bond (
    tender         TEXT NOT NULL,
    bidder         TEXT NOT NULL,
    amount         TEXT NOT NULL,
    state          TEXT NOT NULL DEFAULT 'locked'
                   CHECK(state IN ('locked','converted','refunded','slashed')),
    updated_block  INTEGER NOT NULL,
    updated_tx     TEXT,
    withdrawable   TEXT NOT NULL DEFAULT '0',           -- 已转入可提取余额
    withdrawn      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (tender, bidder)
);
CREATE INDEX IF NOT EXISTS idx_bond_bidder ON bond(bidder);

-- 7. 里程碑：链上只存哈希与比例，金额由 winning_price × bps 推出
CREATE TABLE IF NOT EXISTS milestone (
    tender           TEXT NOT NULL,
    id               INTEGER NOT NULL,
    bps              INTEGER NOT NULL DEFAULT 0,
    file_hash        TEXT,
    submitted_block  INTEGER,
    submitted_tx     TEXT,
    submitted_at     INTEGER,                            -- 提交时的链时间，用于判断验收是否逾期
    released_block   INTEGER,
    released_tx      TEXT,
    amount           TEXT,
    status           TEXT NOT NULL DEFAULT 'pending'
                     CHECK(status IN ('pending','submitted','accepted')),
    PRIMARY KEY (tender, id)
);

-- 8. 验收单：一次验收一行，关联交付物哈希
CREATE TABLE IF NOT EXISTS acceptance (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    tender          TEXT NOT NULL,
    milestone_id    INTEGER NOT NULL,
    file_hash       TEXT NOT NULL,
    document_id     INTEGER,
    accepted_block  INTEGER,
    accepted_tx     TEXT,
    UNIQUE(tender, milestone_id)
);

-- 9. 放款与资金流水：里程碑放款、退款、罚没、提取都进这张表
CREATE TABLE IF NOT EXISTS payment (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    tender       TEXT NOT NULL,
    milestone_id INTEGER,
    payee        TEXT NOT NULL,
    amount       TEXT NOT NULL,
    kind         TEXT NOT NULL
                 CHECK(kind IN ('milestone','bond_refund','bond_slash','performance_slash',
                                'compensation','compensation_refund','withdraw')),
    block_number INTEGER NOT NULL,
    log_index    INTEGER NOT NULL,
    tx_hash      TEXT NOT NULL,
    block_time   INTEGER,
    UNIQUE(tx_hash, log_index)
);
CREATE INDEX IF NOT EXISTS idx_payment_tender ON payment(tender, block_number);
CREATE INDEX IF NOT EXISTS idx_payment_payee  ON payment(payee);

-- 10. 事件日志：与链上日志一一对应，按 (tx_hash, log_index) 去重
CREATE TABLE IF NOT EXISTS event_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    contract      TEXT NOT NULL,
    contract_kind TEXT NOT NULL,                        -- factory / tender / escrow / registry / dispute
    event         TEXT NOT NULL,
    block_number  INTEGER NOT NULL,
    log_index     INTEGER NOT NULL,
    tx_hash       TEXT NOT NULL,
    block_time    INTEGER,
    args_json     TEXT NOT NULL,
    UNIQUE(tx_hash, log_index)
);
CREATE INDEX IF NOT EXISTS idx_event_contract ON event_log(contract, block_number, log_index);
CREATE INDEX IF NOT EXISTS idx_event_name     ON event_log(event);

-- 11. 文件索引（十张表之外的辅助表）：只存哈希与路径，不存内容到库
CREATE TABLE IF NOT EXISTS document (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256      TEXT NOT NULL UNIQUE,
    file_name   TEXT NOT NULL,
    size_bytes  INTEGER NOT NULL,
    mime        TEXT,
    path        TEXT NOT NULL,
    kind        TEXT NOT NULL,                          -- tender_notice / bid_voucher / deliverable / acceptance / evidence
    tender      TEXT,
    uploader    TEXT,
    onchain_tx  TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_document_tender ON document(tender, kind);

-- 12. 同步游标（辅助表）：记录已处理到哪个块，重启从下一块继续
CREATE TABLE IF NOT EXISTS sync_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 13. 已知合约地址集合：工厂造出来的子合约要动态追加订阅
CREATE TABLE IF NOT EXISTS watched_contract (
    address TEXT PRIMARY KEY,
    kind    TEXT NOT NULL,
    added_block INTEGER NOT NULL
);

-- 14. 多签提案（辅助表）：管理员、仲裁者、撤销批准背后的每一个动作都留痕
--     单点权限换成"提案 + 若干 owner 确认 + 任何人可执行"，谁批的、什么时候批的都查得到
CREATE TABLE IF NOT EXISTS proposal (
    id            INTEGER NOT NULL,
    multisig      TEXT NOT NULL,
    proposer      TEXT NOT NULL,
    target        TEXT NOT NULL,                        -- 被调用的合约
    note          TEXT,                                 -- 提案人写的一句话说明
    confirmations INTEGER NOT NULL DEFAULT 0,
    threshold     INTEGER,
    executed      INTEGER NOT NULL DEFAULT 0,
    created_block INTEGER NOT NULL,
    created_tx    TEXT NOT NULL,
    created_at    INTEGER,
    executed_tx   TEXT,
    PRIMARY KEY (multisig, id)
);

-- 15. 多签确认明细：一个 owner 对一份提案最多一行
CREATE TABLE IF NOT EXISTS proposal_sign (
    multisig    TEXT NOT NULL,
    id          INTEGER NOT NULL,
    owner       TEXT NOT NULL,
    block_number INTEGER NOT NULL,
    tx_hash     TEXT NOT NULL,
    PRIMARY KEY (multisig, id, owner)
);
CREATE INDEX IF NOT EXISTS idx_proposal_sign_owner ON proposal_sign(owner);

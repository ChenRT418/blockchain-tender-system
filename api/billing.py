"""演示层计费与合规：把 gas 折算成"测试通证 TST"，并提供模拟充值。

为什么有这一层
--------------
EVM 规定账户余额为零就发不出交易，所以本地演示必须有一套"资源消耗"的
记账口径，否则演示不出"链上操作是有成本的、垃圾交易会被 gas 挡住"。
本模块只做三件事：

    1. 统计：逐块读回执，把每笔交易的 gasUsed × gasPrice 折算成手续费；
    2. 计价：按固定演示汇率折成测试通证 TST（1 TST = 1 元，1 ETH = 3,000 元）；
    3. 记账：模拟人民币充值 → 发放 TST，余额 = 预置额度 + 充值 - 已消耗。

边界（必须与页面文案一致）
--------------------------
* TST 只存在于本机 SQLite 的账本里，不是链上代币，不可转账、不可提现、不可兑换；
* 不存在"TST 换回人民币"的接口，也不存在任何价格与市场；
* 生产方案不使用任何代币：联盟链关闭 gas，资金全部走人民币通道。

对外接口
--------
    GET  /api/billing/overview        总览：费率、总量、账户余额、最近明细、合规口径
    GET  /api/billing/ledger          计费明细（范围随票据：本人 / 监管 / 匿名三档）
    POST /api/billing/recharge        模拟充值（需登录票据，只能给自己充）
    GET  /api/registry/{address}      企业资质上链状态（读 BidderRegistry）
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel

from indexer.config import load as _load

from .auth import verify
from .chain import ChainError, chain

router = APIRouter()
CFG = _load()

# ---------- 演示计费口径（三处口径，页面与报告引用同一组数） ----------

CNY_PER_ETH = Decimal("3000")      # 演示估价，不取行情
TST_PER_CNY = Decimal("1")         # 1 元 = 1 TST，演示汇率
GRANT_TST = Decimal("200")         # 每个演示账户的预置额度，系统发放
Q = Decimal("0.0001")              # 展示精度：4 位小数

CATEGORY_LABEL = {
    "factory": "招标发布",
    "tender": "投标与开标",
    "escrow": "履约与资金",
    "registry": "资质备案",
    "dispute": "争议处理",
    "deploy": "合约部署",
    "transfer": "转账",
    "other": "其他",
}

MODE = {
    "current": "demo",
    "title": "原型演示层（Anvil 本地私有链）",
    "production": {
        "title": "生产合规层（联盟链）",
        "chain": "联盟链，四方各持节点，CA 证书 + 实名准入",
        "gas": "关闭 gas，节点成本由联盟成员分摊、平台承担",
        "funds": "保证金、服务费、项目款全部走银行存管或持牌第三方支付",
        "onchain": "只存证：标书哈希、流程状态、事件日志、归档锚点",
    },
}

STATEMENTS = [
    "测试通证 TST 只用于演示 EVM 的 gas 机制，无价值、不可转账、不可提现、不可兑换。",
    "系统不提供任何反向兑换入口：人民币只能单向换成本地记账的 TST，TST 换不回人民币。",
    "生产方案不使用任何链上代币：联盟链关闭 gas，资金全部走人民币合规通道。",
]


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(CFG.db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS billing_entry ("
        "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "  address TEXT NOT NULL,"
        "  kind TEXT NOT NULL CHECK(kind IN ('grant','recharge')),"
        "  yuan TEXT NOT NULL DEFAULT '0',"
        "  tokens TEXT NOT NULL,"
        "  note TEXT,"
        "  created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))"
        ")"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_billing_addr ON billing_entry(address)")
    return conn


def _seed_grants(conn: sqlite3.Connection) -> None:
    """每个演示账户一次性发放预置额度，重复调用不会重复发。"""
    have = {
        r["address"].lower()
        for r in conn.execute("SELECT DISTINCT address FROM billing_entry WHERE kind='grant'")
    }
    for acc in chain.accounts:
        if acc["address"].lower() in have:
            continue
        conn.execute(
            "INSERT INTO billing_entry(address, kind, yuan, tokens, note) VALUES(?,?,?,?,?)",
            (acc["address"], "grant", "0", str(GRANT_TST), "系统预置演示额度"),
        )
    conn.commit()


# ---------- 链上手续费扫描（带进程内缓存） ----------

_receipts: dict[str, dict] = {}
_scanned_to = -1


def _h(value: Any) -> str:
    s = value.hex() if hasattr(value, "hex") else str(value)
    return s if s.startswith("0x") else "0x" + s


def _kind_map() -> dict[str, str]:
    """合约地址 → 业务类别。演示账户不在表里，落进"转账"。"""
    out: dict[str, str] = {}
    if CFG.factory:
        out[CFG.factory.lower()] = "factory"
    if CFG.registry:
        out[CFG.registry.lower()] = "registry"
    try:
        conn = sqlite3.connect(str(CFG.db_path))
        conn.row_factory = sqlite3.Row
        for row in conn.execute("SELECT address FROM tender"):
            out.setdefault(row["address"].lower(), "tender")
        for row in conn.execute("SELECT address, kind FROM watched_contract"):
            out.setdefault(row["address"].lower(), row["kind"])
        conn.close()
    except Exception:
        pass
    out.pop("", None)
    return out


def _scan() -> tuple[int, bool]:
    """把新区块的交易回执补进缓存。返回 (链高, 是否在线)。"""
    global _scanned_to
    if not chain.online():
        return _scanned_to, False
    w3 = chain.w3
    head = int(w3.eth.block_number)
    if head < _scanned_to:  # 链被重置过，缓存作废
        _receipts.clear()
        _scanned_to = -1
    for n in range(_scanned_to + 1, head + 1):
        block = w3.eth.get_block(n, full_transactions=True)
        for tx in block["transactions"]:
            h = _h(tx["hash"])
            if h in _receipts:
                continue
            try:
                rc = w3.eth.get_transaction_receipt(h)
            except Exception:
                continue
            price = int(getattr(rc, "effectiveGasPrice", 0) or tx.get("gasPrice") or 0)
            _receipts[h] = {
                "hash": h,
                "block": n,
                "time": int(block["timestamp"]),
                "from": (tx["from"] or "").lower(),
                "to": (tx["to"] or "").lower() if tx["to"] else None,
                "gas": int(rc.gasUsed),
                "price": price,
                "fee_wei": int(rc.gasUsed) * price,
                "status": int(getattr(rc, "status", 1)),
            }
    _scanned_to = head
    return head, True


def _tst(wei: Any) -> Decimal:
    eth = Decimal(int(wei or 0)) / Decimal(10**18)
    return (eth * CNY_PER_ETH * TST_PER_CNY).quantize(Q)


def _eth(wei: Any) -> Decimal:
    return (Decimal(int(wei or 0)) / Decimal(10**18)).quantize(Decimal("0.00000001"))


def _entries(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM billing_entry ORDER BY id DESC")]


def _aggregate(rows: list[dict]) -> dict[str, Any]:
    kinds = _kind_map()
    by_addr: dict[str, dict] = {}
    by_cat: dict[str, dict] = {}
    total_gas = total_fee = 0
    for r in rows:
        total_gas += r["gas"]
        total_fee += r["fee_wei"]
        a = by_addr.setdefault(r["from"], {"gas": 0, "fee_wei": 0, "tx": 0})
        a["gas"] += r["gas"]
        a["fee_wei"] += r["fee_wei"]
        a["tx"] += 1
        if r["to"] is None:
            key = "deploy"
        else:
            key = kinds.get(r["to"], "transfer")
        c = by_cat.setdefault(key, {"gas": 0, "fee_wei": 0, "tx": 0})
        c["gas"] += r["gas"]
        c["fee_wei"] += r["fee_wei"]
        c["tx"] += 1
    return {
        "total_gas": total_gas,
        "total_fee_wei": total_fee,
        "by_addr": by_addr,
        "by_cat": by_cat,
    }


def _recent(rows: list[dict], limit: int) -> list[dict]:
    kinds = _kind_map()
    out = []
    for r in sorted(rows, key=lambda x: (x["block"], x["hash"]), reverse=True)[:limit]:
        key = kinds.get(r["to"] or "", "transfer" if r["to"] else "deploy")
        out.append(
            {
                "hash": r["hash"],
                "block": r["block"],
                "time": r["time"],
                "from": r["from"],
                "to": r["to"],
                "category": key,
                "category_label": CATEGORY_LABEL.get(key, "其他"),
                "gas": r["gas"],
                "fee_eth": str(_eth(r["fee_wei"])),
                "fee_tst": str(_tst(r["fee_wei"])),
                "ok": r["status"] == 1,
            }
        )
    return out


# ---------- 计费数据的可见范围（权限边界，不是展示偏好） ----------

SUPERVISOR_ROLES = {"committee", "regulator"}

SCOPE_LABEL = {
    "anon": "未登录 · 只看费率",
    "self": "我的账单",
    "all": "全平台账单（监管视角）",
}

SCOPE_NOTE = {
    "anon": "计费明细只对本人与监管开放：登录后能看到自己发起的每一笔交易。",
    "self": "只统计你本人地址发起的链上交易；监管方看到的是全平台。",
    "all": "监管视角：全部账户与全平台的链上交易。",
}


def _viewer(authorization: str) -> dict | None:
    """票据 → 账户。没有票按匿名处理；票存在但无效直接 401，不静默降级。"""
    token = (authorization or "").removeprefix("Bearer ").strip()
    if not token:
        return None
    return verify(token)


def _scope_of(viewer: dict | None) -> str:
    if viewer is None:
        return "anon"
    return "all" if viewer.get("role") in SUPERVISOR_ROLES else "self"


def _viewer_public(viewer: dict | None) -> dict | None:
    if viewer is None:
        return None
    return {"address": viewer["address"], "name": viewer["name"], "role": viewer["role"]}


# ---------- 接口 ----------


@router.get("/api/billing/overview")
def overview(limit: int = Query(20, ge=5, le=100), authorization: str = Header("")):
    """计费总览。可见范围按票据分三档：

        匿名                    → 只给费率与口径，不给任何一笔账；
        招标方 / 投标方（本人） → 只给自己的交易、自己的余额；
        监管委员 / 监管方        → 全平台，用于对账。
    """
    viewer = _viewer(authorization)
    scope = _scope_of(viewer)

    conn = _db()
    try:
        _seed_grants(conn)
        entries = _entries(conn)
    finally:
        conn.close()

    head, online = _scan()
    all_rows = list(_receipts.values())
    if scope == "anon":
        rows = []
    elif scope == "self":
        rows = [r for r in all_rows if r["from"] == viewer["address"].lower()]
    else:
        rows = all_rows
    agg = _aggregate(rows)

    granted: dict[str, Decimal] = {}
    recharged: dict[str, Decimal] = {}
    for e in entries:
        addr = e["address"].lower()
        if e["kind"] == "grant":
            granted[addr] = granted.get(addr, Decimal(0)) + Decimal(e["tokens"])
        else:
            recharged[addr] = recharged.get(addr, Decimal(0)) + Decimal(e["tokens"])

    if scope == "all":
        visible = chain.accounts
    elif scope == "self":
        visible = [a for a in chain.accounts if a["address"].lower() == viewer["address"].lower()]
    else:
        visible = []

    accounts = []
    for acc in visible:
        addr = acc["address"].lower()
        spent = _tst(agg["by_addr"].get(addr, {}).get("fee_wei", 0))
        base = granted.get(addr, Decimal(0)) + recharged.get(addr, Decimal(0))
        accounts.append(
            {
                "address": acc["address"],
                "name": acc["name"],
                "role": acc["role"],
                "granted_tst": str(granted.get(addr, Decimal(0)).quantize(Q)),
                "recharged_yuan": str(recharged.get(addr, Decimal(0)).quantize(Q)),
                "spent_tst": str(spent),
                "balance_tst": str((base - spent).quantize(Q)),
                "tx_count": agg["by_addr"].get(addr, {}).get("tx", 0),
                "gas": agg["by_addr"].get(addr, {}).get("gas", 0),
            }
        )

    categories = [
        {
            "key": k,
            "label": CATEGORY_LABEL.get(k, "其他"),
            "tx": v["tx"],
            "gas": v["gas"],
            "fee_eth": str(_eth(v["fee_wei"])),
            "fee_tst": str(_tst(v["fee_wei"])),
        }
        for k, v in sorted(agg["by_cat"].items(), key=lambda kv: kv[1]["gas"], reverse=True)
    ]

    return {
        "online": online,
        "head": head,
        "mode": MODE,
        "scope": scope,
        "scope_label": SCOPE_LABEL[scope],
        "scope_note": SCOPE_NOTE[scope],
        "viewer": _viewer_public(viewer),
        "rate": {
            "cny_per_eth": str(CNY_PER_ETH),
            "tst_per_cny": str(TST_PER_CNY),
            "grant_tst": str(GRANT_TST),
            "note": "固定演示价，不取行情；TST 不流通",
        },
        "totals": {
            "tx_count": len(rows),
            "gas": agg["total_gas"],
            "fee_eth": str(_eth(agg["total_fee_wei"])),
            "fee_cny": str(_tst(agg["total_fee_wei"])),
            "fee_tst": str(_tst(agg["total_fee_wei"])),
        },
        "accounts": accounts,
        "categories": categories,
        "recent": _recent(rows, limit),
        "statements": STATEMENTS,
    }


@router.get("/api/billing/ledger")
def ledger(
    address: str = Query("", description="只统计某个地址发起的交易"),
    limit: int = Query(50, ge=1, le=200),
    authorization: str = Header(""),
):
    """逐笔计费明细。本人只能查自己，监管可查任意地址，匿名一律空表。"""
    viewer = _viewer(authorization)
    scope = _scope_of(viewer)

    if scope == "self" and address and address.lower() != viewer["address"].lower():
        raise HTTPException(403, "只能查自己的计费明细；查别人要监管身份")

    _scan()
    rows = list(_receipts.values())
    if scope == "anon":
        return {
            "count": 0,
            "items": [],
            "scope": scope,
            "scope_label": SCOPE_LABEL[scope],
            "scope_note": SCOPE_NOTE[scope],
            "viewer": None,
        }
    if scope == "self":
        rows = [r for r in rows if r["from"] == viewer["address"].lower()]
    elif address:
        rows = [r for r in rows if r["from"] == address.lower()]
    return {
        "count": len(rows),
        "items": _recent(rows, limit),
        "scope": scope,
        "scope_label": SCOPE_LABEL[scope],
        "scope_note": SCOPE_NOTE[scope],
        "viewer": _viewer_public(viewer),
    }


class RechargeIn(BaseModel):
    yuan: str | float
    note: str | None = None


@router.post("/api/billing/recharge")
def recharge(body: RechargeIn, authorization: str = Header("")):
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        raise HTTPException(401, "模拟充值需要登录：先登录控制台，再回到本页")
    acc = verify(token)

    try:
        yuan = Decimal(str(body.yuan))
    except Exception:
        raise HTTPException(400, "金额格式不对") from None
    if yuan <= 0 or yuan > 100000:
        raise HTTPException(400, "单次充值 0～100,000 元（演示上限）")
    tokens = (yuan * TST_PER_CNY).quantize(Q)

    conn = _db()
    try:
        _seed_grants(conn)
        conn.execute(
            "INSERT INTO billing_entry(address, kind, yuan, tokens, note) VALUES(?,?,?,?,?)",
            (acc["address"], "recharge", str(yuan), str(tokens), body.note or "模拟人民币充值"),
        )
        conn.commit()
        granted = Decimal("0")
        for r in conn.execute(
            "SELECT kind, tokens FROM billing_entry WHERE lower(address)=lower(?)",
            (acc["address"],),
        ):
            granted += Decimal(r["tokens"])
    finally:
        conn.close()

    _scan()
    spent = _tst(sum(r["fee_wei"] for r in _receipts.values() if r["from"] == acc["address"].lower()))
    return {
        "ok": True,
        "address": acc["address"],
        "recharged_yuan": str(yuan),
        "tokens": str(tokens),
        "balance_tst": str((granted - spent).quantize(Q)),
        "note": "演示记账：TST 不可转账、不可提现、不可兑换",
    }


# ---------- 企业资质上链（读） ----------


@router.get("/api/registry/{address}")
def registry_of(address: str):
    if not CFG.registry:
        raise HTTPException(503, "还没有部署资质合约")
    if not chain.online():
        raise HTTPException(503, "本地链没有启动：先双击 2-启动本地链.bat")
    try:
        reg = chain.contract("BidderRegistry", CFG.registry)
        license_hash, level, expires_at, status, applied_at, reviewed_at = chain.call(
            reg, "bidders", address
        )
    except ChainError as exc:
        raise HTTPException(400, str(exc)) from exc
    # 与 BidderRegistry.Status 同号：0 未申请 1 待审核 2 正常 3 暂停 4 注销
    label = {0: "未申请", 1: "待审核", 2: "正常", 3: "已暂停", 4: "已注销"}.get(int(status), "未知")
    raw = bytes(license_hash) if isinstance(license_hash, (bytes, bytearray)) else b""
    return {
        "address": address,
        "status": int(status),
        "status_label": label,
        "level": int(level),
        "license_hash": ("0x" + raw.hex()) if any(raw) else None,
        "expires_at": int(expires_at),
        "applied_at": int(applied_at),
        "reviewed_at": int(reviewed_at),
        # 只有 Active 才算备案成功；待审核、暂停、注销、过期一律不能投标
        "registered": int(status) == 2,
        "eligible": int(status) == 2 and (int(expires_at) == 0 or int(expires_at) > chain.now()),
    }

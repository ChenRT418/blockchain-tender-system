"""链浏览：把本地 anvil 摊开成一块只读看板。

Ganache 桌面版停更之后，Foundry 的 anvil 只有终端输出。这个模块用
eth_getBlock 把账户、出块、交易直接读出来，给页面做数据源。

    GET /api/chain/overview          账户余额 + 最近 N 个区块
    GET /api/chain/block/{number}    某个区块里的交易（带合约名称）

只读，不发交易；写操作仍然走 /api/tx/*。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from indexer.config import load as _load

from .chain import chain

router = APIRouter()
CFG = _load()

ROLE_LABEL = {"tenderer": "招标方", "bidder": "投标方", "regulator": "监管方"}
ROLE_CLASS = {"tenderer": "blue", "bidder": "violet", "regulator": "teal"}


def eth_str(wei: Any) -> str:
    v = int(wei or 0)
    whole, frac = divmod(v, 10**18)
    if frac == 0:
        return str(whole)
    return f"{whole}.{frac:018d}".rstrip("0").rstrip(".")


def _h(value: Any) -> str:
    s = value.hex() if hasattr(value, "hex") else str(value)
    return s if s.startswith("0x") else "0x" + s


def _require_chain() -> None:
    if not chain.online():
        raise HTTPException(
            status_code=503,
            detail="本地链没有启动：先双击 2-启动本地链.bat，再刷新这页",
        )


def _labels() -> dict[str, str]:
    """地址 → 可读名称：演示账户 + 工厂/登记合约 + 每个招标项目。"""
    out = {a["address"].lower(): a["name"] for a in chain.accounts}
    if CFG.factory:
        out.setdefault(CFG.factory.lower(), "TenderFactory 工厂")
    if CFG.registry:
        out.setdefault(CFG.registry.lower(), "BidderRegistry 资质登记")
    try:
        conn = sqlite3.connect(CFG.db_path)
        conn.row_factory = sqlite3.Row
        for row in conn.execute("SELECT address, title FROM tender"):
            out.setdefault(row["address"].lower(), f"项目：{row['title'] or '未命名'}")
        conn.close()
    except Exception:
        pass
    return out


def _name(labels: dict[str, str], addr: str | None) -> str | None:
    if not addr:
        return None
    return labels.get(addr.lower())


@router.get("/api/chain/overview")
def overview(blocks: int = Query(15, ge=1, le=60)):
    _require_chain()
    w3 = chain.w3
    head = int(w3.eth.block_number)

    accounts = []
    for acc in chain.accounts:
        addr = acc["address"]
        accounts.append(
            {
                "address": addr,
                "name": acc["name"],
                "role": acc["role"],
                "role_label": ROLE_LABEL.get(acc["role"], acc["role"]),
                "role_class": ROLE_CLASS.get(acc["role"], "gray"),
                "balance_eth": eth_str(chain.balance(addr)),
                "nonce": int(w3.eth.get_transaction_count(addr)),
            }
        )

    rows = []
    for n in range(head, max(-1, head - blocks), -1):
        b = w3.eth.get_block(n)
        rows.append(
            {
                "number": n,
                "hash": _h(b["hash"]),
                "timestamp": int(b["timestamp"]),
                "tx_count": len(b["transactions"]),
                "gas_used": int(b["gasUsed"]),
                "gas_limit": int(b["gasLimit"]),
            }
        )

    return {
        "online": True,
        "chain_id": chain.chain_id(),
        "head": head,
        "block_count": head + 1,
        "chain_time": chain.now(),
        "gas_price_gwei": round(int(w3.eth.gas_price) / 1e9, 4),
        "accounts": accounts,
        "blocks": rows,
    }


@router.get("/api/chain/block/{number}")
def block_detail(number: int):
    _require_chain()
    w3 = chain.w3
    head = int(w3.eth.block_number)
    if number < 0 or number > head:
        raise HTTPException(404, f"区块 {number} 不存在（当前高度 {head}）")

    labels = _labels()
    b = w3.eth.get_block(number, full_transactions=True)
    txs = []
    for t in b["transactions"]:
        txs.append(
            {
                "hash": _h(t["hash"]),
                "from": t["from"],
                "to": t["to"],
                "from_name": _name(labels, t["from"]),
                "to_name": _name(labels, t["to"]),
                "value_eth": eth_str(t["value"]),
                "nonce": int(t["nonce"]),
                "gas": int(t["gas"]),
                "input_bytes": len(t["input"]),
                "is_create": t["to"] is None,
            }
        )

    return {
        "number": number,
        "hash": _h(b["hash"]),
        "parent_hash": _h(b["parentHash"]),
        "timestamp": int(b["timestamp"]),
        "gas_used": int(b["gasUsed"]),
        "gas_limit": int(b["gasLimit"]),
        "tx_count": len(txs),
        "transactions": txs,
    }

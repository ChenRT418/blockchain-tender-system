"""查询接口：三个核心端点 + 文件存证。

    GET  /api/tender/{addr}/timeline     项目时间线（按区块顺序，七类业务事件）
    GET  /api/bidder/{addr}/history      投标方历史（参与了哪些项目、中没中标）
    GET  /api/tender/{addr}/result.csv   开标结果导出（可直接用 Excel 打开）

附带：项目列表、项目详情、健康检查、文件上传存证、首页。

启动：python -m api.server   或双击 5-启动查询接口.bat
文档：http://127.0.0.1:8000/docs
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from indexer import db
from indexer.config import ROOT, load

from .auth import current as current_account
from .auth import router as auth_router
from .billing import router as billing_router
from .chain import chain
from .explorer import router as explorer_router
from .labels import EVENT_LABEL, STATE_CLASS, STATE_LABEL, label_of
from .tx_api import router as tx_router

CFG = load()
WEB_DIR = ROOT / "api" / "web"

app = FastAPI(title="链上招投标 · 查询接口", version="1.0.0")
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]
)


@app.middleware("http")
async def no_cache_pages(request, call_next):
    """页面每次都重新校验，避免改了 JS 还拿旧缓存。"""
    resp = await call_next(request)
    if not request.url.path.startswith("/static"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


app.include_router(tx_router)
app.include_router(explorer_router)
app.include_router(auth_router)
app.include_router(billing_router)
app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


@app.get("/login", response_class=FileResponse)
def page_login():
    return FileResponse(WEB_DIR / "login.html")


@app.get("/chain", response_class=FileResponse)
def page_chain():
    return FileResponse(WEB_DIR / "chain.html")


@app.get("/billing", response_class=FileResponse)
def page_billing():
    return FileResponse(WEB_DIR / "billing.html")


@app.get("/tenderer", response_class=FileResponse)
def page_tenderer():
    return FileResponse(WEB_DIR / "tenderer.html")


@app.get("/bidder", response_class=FileResponse)
def page_bidder():
    return FileResponse(WEB_DIR / "bidder.html")


@app.get("/regulator", response_class=FileResponse)
def page_regulator():
    return FileResponse(WEB_DIR / "regulator.html")


@app.get("/multisig", response_class=FileResponse)
def page_multisig():
    return FileResponse(WEB_DIR / "multisig.html")


@app.get("/tx/{tx_hash}", response_class=FileResponse)
def page_tx(tx_hash: str):
    return FileResponse(WEB_DIR / "tx.html")


def get_db():
    conn = db.connect(CFG.db_path)
    db.init_schema(conn)  # 老库自动补列，别让缺字段把只读接口打 500
    try:
        yield conn
    finally:
        conn.close()


# ---------- 格式化 ----------

def eth(wei: Any) -> str:
    if wei in (None, ""):
        return "0"
    v = int(wei)
    whole, frac = divmod(v, 10**18)
    if frac == 0:
        return str(whole)
    return f"{whole}.{frac:018d}".rstrip("0").rstrip(".")


def ts(value: Any) -> str | None:
    if not value:
        return None
    return datetime.fromtimestamp(int(value)).strftime("%Y-%m-%d %H:%M:%S")


def short(addr: str | None) -> str:
    if not addr:
        return ""
    return f"{addr[:6]}…{addr[-4:]}"


def chain_now() -> int:
    """以链上时间为准。合约的判定用 block.timestamp，
    页面如果拿系统时间比，链被拨快/拨慢后就会显示成另一个状态。"""
    try:
        return chain.now()
    except Exception:
        return int(time.time())


def state_of(row: sqlite3.Row, now: int | None = None) -> int:
    """合约的状态是惰性推进的：过了承诺截止就算揭示中，库里不必改。"""
    s = int(row["state"])
    t = chain_now() if now is None else now
    if s == 1 and t >= int(row["commit_deadline"]):
        return 2
    return s


def rowdict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row else None


# ---------- 项目 ----------

@app.get("/api/health")
def health(conn: sqlite3.Connection = Depends(get_db)):
    cursor = db.get_meta(conn, "cursor_block")
    counts = db.table_counts(conn)
    head = None
    try:
        from web3 import Web3
        from web3.providers import HTTPProvider

        w3 = Web3(HTTPProvider(CFG.rpc_url, request_kwargs={"timeout": 3}))
        head = int(w3.eth.block_number)
    except Exception:
        pass
    lag = (head - int(cursor)) if (head is not None and cursor is not None) else None
    return {
        "ok": lag is not None and lag <= 5,
        "rpc": CFG.rpc_url,
        "chain_head": head,
        "indexed_block": int(cursor) if cursor is not None else None,
        "lag_blocks": lag,
        "tables": counts,
    }


@app.get("/api/tenders")
def list_tenders(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    conn: sqlite3.Connection = Depends(get_db),
):
    rows = conn.execute(
        "SELECT t.*, (SELECT COUNT(*) FROM commitment c WHERE c.tender = t.address) AS participant_count"
        " FROM tender t ORDER BY t.created_block DESC LIMIT ? OFFSET ?",
        (limit, offset),
    ).fetchall()
    total = conn.execute("SELECT COUNT(*) c FROM tender").fetchone()["c"]
    now = chain_now()
    items = []
    for r in rows:
        s = state_of(r, now)
        items.append(
            {
                "address": r["address"],
                "title": r["title"],
                "tenderer": r["tenderer"],
                "budget_eth": eth(r["budget"]),
                "bid_bond_eth": eth(r["bid_bond"]),
                "state": s,
                "state_label": label_of(s, bool(r["aborted"])),
                "state_class": STATE_CLASS.get(s, "gray"),
                "winner": r["winner"],
                "winning_price_eth": eth(r["winning_price"]) if r["winning_price"] else None,
                "commit_deadline": ts(r["commit_deadline"]),
                "reveal_deadline": ts(r["reveal_deadline"]),
                "commit_deadline_ts": int(r["commit_deadline"]),
                "reveal_deadline_ts": int(r["reveal_deadline"]),
                "milestone_count": r["milestone_count"],
                "participant_count": r["participant_count"],
                "valid_reveals": r["valid_reveals"],
                "created_at": r["created_at"],
            }
        )
    return {"total": total, "items": items}


@app.get("/api/tender/{address}")
def tender_detail(address: str, conn: sqlite3.Connection = Depends(get_db)):
    r = conn.execute("SELECT * FROM tender WHERE lower(address)=lower(?)", (address,)).fetchone()
    if not r:
        raise HTTPException(404, "项目不存在（索引可能还没追上，稍等几秒）")
    s = state_of(r, chain_now())
    milestones = [
        {
            "id": m["id"],
            "bps": m["bps"],
            "ratio": f"{m['bps'] / 100:.1f}%",
            "file_hash": m["file_hash"],
            "status": m["status"],
            "amount_eth": eth(m["amount"]) if m["amount"] else None,
            "submitted_at": ts(m["submitted_block"]),
            "released_at": ts(m["released_block"]),
        }
        for m in conn.execute(
            "SELECT * FROM milestone WHERE tender=? ORDER BY id", (r["address"],)
        )
    ]
    bonds = [
        {
            "bidder": b["bidder"],
            "amount_eth": eth(b["amount"]),
            "state": b["state"],
            "withdrawn": bool(b["withdrawn"]),
        }
        for b in conn.execute(
            "SELECT * FROM bond WHERE tender=? ORDER BY amount DESC", (r["address"],)
        )
    ]
    return {
        "address": r["address"],
        "title": r["title"],
        "tenderer": r["tenderer"],
        "escrow": r["escrow"],
        "budget_eth": eth(r["budget"]),
        "bid_bond_eth": eth(r["bid_bond"]),
        "state": s,
        "state_label": label_of(s, bool(r["aborted"])),
        "winner": r["winner"],
        "winning_price_eth": eth(r["winning_price"]) if r["winning_price"] else None,
        "released_eth": eth(r["released_amount"]),
        "valid_reveals": r["valid_reveals"],
        "commit_deadline": ts(r["commit_deadline"]),
        "reveal_deadline": ts(r["reveal_deadline"]),
        # 招标文件与补遗：发布时上链，事后不可改
        "doc_hash": r["doc_hash"],
        "addenda_count": int(r["addenda_count"] or 0),
        "fund_deadline": ts(r["fund_deadline"]) if r["fund_deadline"] else None,
        "cancel_requested": bool(r["cancel_requested"]),
        "compensation_pool_eth": eth(r["compensation_pool"]),
        "milestones": milestones,
        "bonds": bonds,
    }


@app.get("/api/tender/{address}/timeline")
def timeline(address: str, conn: sqlite3.Connection = Depends(get_db)):
    """按 block_number + log_index 顺序返回项目全程事件。"""
    r = conn.execute("SELECT * FROM tender WHERE lower(address)=lower(?)", (address,)).fetchone()
    if not r:
        raise HTTPException(404, "项目不存在")

    rows = conn.execute(
        "SELECT * FROM event_log"
        " WHERE ("
        "   lower(contract) = lower(?)"
        "   OR json_extract(args_json,'$.tender') = ?"
        "   OR lower(contract) = (SELECT lower(escrow) FROM tender WHERE address = ?)"
        " )"
        "   AND NOT (contract_kind='escrow' AND event IN ('MilestoneReleased','ProjectFunded'))"
        " ORDER BY block_number, log_index",
        (r["address"], r["address"], r["address"]),
    ).fetchall()

    items = []
    for i, e in enumerate(rows, 1):
        args = json.loads(e["args_json"])
        items.append(
            {
                "seq": i,
                "block": e["block_number"],
                "log_index": e["log_index"],
                "time": ts(e["block_time"]),
                "event": e["event"],
                "label": EVENT_LABEL.get(e["event"], e["event"]),
                "actor": _actor(e["event"], args),
                "detail": _detail(e["event"], args),
                "tx": e["tx_hash"],
            }
        )
    now = chain_now()
    st = state_of(r, now)
    return {
        "tender": r["address"],
        "title": r["title"],
        "state": st,
        "state_label": label_of(st, bool(r["aborted"])),
        "count": len(items),
        "items": items,
    }


@app.get("/api/tender/{address}/reveals")
def reveals(address: str, conn: sqlite3.Connection = Depends(get_db)):
    """开标结果比对：有效报价按价格升序，失败揭示单列。"""
    r = conn.execute("SELECT * FROM tender WHERE lower(address)=lower(?)", (address,)).fetchone()
    if not r:
        raise HTTPException(404, "项目不存在")
    rows = conn.execute(
        "SELECT * FROM reveal WHERE tender=?"
        " ORDER BY ok DESC, LENGTH(price) ASC, price ASC, order_no ASC",
        (r["address"],),
    ).fetchall()
    items = []
    rank = 0
    for x in rows:
        if x["ok"]:
            rank += 1
        won = bool(r["winner"]) and r["winner"].lower() == x["bidder"].lower()
        items.append(
            {
                "rank": rank if x["ok"] else None,
                "bidder": x["bidder"],
                "price_eth": eth(x["price"]) if x["ok"] else None,
                "ok": bool(x["ok"]),
                "order_no": x["order_no"],
                "won": won,
                "tx": x["tx_hash"],
            }
        )
    return {
        "tender": r["address"],
        "title": r["title"],
        "budget_eth": eth(r["budget"]),
        "winner": r["winner"],
        "winning_price_eth": eth(r["winning_price"]) if r["winning_price"] else None,
        "valid": int(r["valid_reveals"]),
        "items": items,
    }


def _actor(event: str, a: dict) -> str | None:
    for key in ("bidder", "winner", "tenderer", "uploader", "who", "to", "from", "party", "claimant"):
        if key in a and a[key]:
            return a[key]
    return None


def _detail(event: str, a: dict) -> str:
    if event == "TenderCreated":
        return f"预算 {eth(a['budget'])} ETH，承诺截止 {ts(a['commitDeadline'])}"
    if event == "Committed":
        return f"承诺哈希 {str(a.get('commitment', ''))[:18]}… 报价未公开"
    if event == "Revealed":
        if a.get("ok"):
            return f"报价 {eth(a['price'])} ETH，哈希校验通过"
        return "哈希不匹配，记一次失败"
    if event == "Finalized":
        if a.get("failed"):
            return f"流标：有效揭示 {a.get('validCount')} 家"
        return f"中标 {short(a.get('winner'))}，价 {eth(a['price'])} ETH，有效 {a.get('validCount')} 家"
    if event == "Funded":
        return f"存入 {eth(a['amount'])} ETH 至托管"
    if event == "MilestoneSubmitted":
        return f"第 {int(a['id']) + 1} 期，哈希 {str(a.get('fileHash', ''))[:18]}…"
    if event == "MilestoneReleased":
        return f"第 {int(a['id']) + 1} 期放款 {eth(a['amount'])} ETH"
    if event in ("BondSlashed", "PerformanceSlashed"):
        return f"罚没 {eth(a.get('amount'))} ETH"
    if event == "BondRefunded":
        return f"退还 {eth(a.get('amount'))} ETH 至可提余额"
    if event == "Withdrawn":
        return f"提取 {eth(a.get('amount'))} ETH"
    if event == "BidBondDeposited":
        return f"缴纳 {eth(a.get('amount'))} ETH"
    if event == "ConvertedToPerformanceBond":
        return f"{eth(a.get('amount'))} ETH 转为履约保证金"
    if event == "ProjectFunded":
        return f"项目款 {eth(a.get('amount'))} ETH 到账"
    if event == "Registered":
        return f"资质等级 {a.get('level')}"
    if event == "AddendumAdded":
        return f"第 {int(a['id']) + 1} 号补遗，哈希 {str(a.get('fileHash', ''))[:18]}…"
    if event == "CancelRequested":
        return f"已缴补偿金 {eth(a.get('pool'))} ETH（需 {eth(a.get('required'))} ETH），等监管批准"
    if event == "CancelApproved":
        return f"监管批准撤销，已发补偿 {eth(a.get('compensationPaid'))} ETH"
    if event == "CancelRejected":
        return f"监管驳回撤销，{eth(a.get('returnedToTenderer'))} ETH 补偿金退回招标方"
    if event == "Unfunded":
        return f"招标方逾期未存项目款，解约，{eth(a.get('bondReturned'))} ETH 履约保证金退回中标方"
    if event == "CompensationDeposited":
        return f"存入 {eth(a.get('amount'))} ETH，补偿池 {eth(a.get('pool'))} ETH"
    if event == "CompensationPaid":
        return f"发放补偿 {eth(a.get('amount'))} ETH"
    if event == "CompensationRefunded":
        return f"退回补偿金 {eth(a.get('amount'))} ETH"
    if event == "Applied":
        return f"资质等级 {a.get('level')}，执照哈希 {str(a.get('licenseHash', ''))[:18]}…，待审核"
    if event == "Approved":
        return f"审核通过，资质等级 {a.get('level')}"
    if event == "Rejected":
        return f"申请驳回：{a.get('reason') or '—'}"
    if event == "ProposalCreated":
        return f"多签提案 #{a.get('id')}：{a.get('note') or ''}"
    if event == "Confirmed":
        return f"提案 #{a.get('id')} 已确认 {a.get('confirmations')} 票"
    if event == "Executed":
        return f"提案 #{a.get('id')} 已执行"
    return ""


@app.get("/api/tender/{address}/result.csv")
def result_csv(address: str, conn: sqlite3.Connection = Depends(get_db)):
    r = conn.execute("SELECT * FROM tender WHERE lower(address)=lower(?)", (address,)).fetchone()
    if not r:
        raise HTTPException(404, "项目不存在")
    rows = conn.execute(
        "SELECT * FROM reveal WHERE tender=?"
        " ORDER BY ok DESC, LENGTH(price) ASC, price ASC, order_no ASC",
        (r["address"],),
    ).fetchall()
    bonds = {
        b["bidder"]: b["state"]
        for b in conn.execute("SELECT bidder, state FROM bond WHERE tender=?", (r["address"],))
    }
    bond_label = {"locked": "锁定中", "converted": "已转履约保证金", "refunded": "已退还", "slashed": "已罚没"}

    buf = io.StringIO()
    buf.write("\ufeff")  # BOM，Excel 打开中文不乱码
    writer = csv.writer(buf)
    writer.writerow(["排名", "投标人", "报价(ETH)", "是否有效", "揭示序号", "保证金状态", "交易哈希"])
    rank = 0
    for x in rows:
        if not x["ok"]:
            writer.writerow(["-", x["bidder"], "", "否（哈希不匹配）", "", bond_label.get(bonds.get(x["bidder"], ""), ""), x["tx_hash"]])
            continue
        rank += 1
        writer.writerow([
            rank, x["bidder"], eth(x["price"]), "是", x["order_no"],
            bond_label.get(bonds.get(x["bidder"], ""), ""), x["tx_hash"],
        ])
    writer.writerow([])
    writer.writerow(["项目", r["title"]])
    writer.writerow(["项目地址", r["address"]])
    writer.writerow(["预算(ETH)", eth(r["budget"])])
    writer.writerow(["中标人", r["winner"] or ""])
    writer.writerow(["中标价(ETH)", eth(r["winning_price"]) if r["winning_price"] else ""])
    writer.writerow(["导出时间", datetime.now().strftime("%Y-%m-%d %H:%M:%S")])

    name = f"开标结果-{(r['title'] or r['address'])[:20]}.csv"
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{_quote(name)}"},
    )


def _quote(s: str) -> str:
    from urllib.parse import quote

    return quote(s)


@app.get("/api/bidder/{address}/history")
def bidder_history(address: str, conn: sqlite3.Connection = Depends(get_db)):
    party = conn.execute("SELECT * FROM party WHERE lower(address)=lower(?)", (address,)).fetchone()
    rows = conn.execute(
        "SELECT t.address, t.title, t.state, t.winner, t.winning_price, t.budget,"
        "       c.commitment_hash, c.bond_amount,"
        "       (SELECT price FROM reveal WHERE tender=t.address AND bidder=? AND ok=1 LIMIT 1) AS my_price,"
        "       (SELECT COUNT(*) FROM reveal WHERE tender=t.address AND bidder=? AND ok=0) AS my_fails,"
        "       b.state AS bond_state"
        " FROM commitment c"
        " JOIN tender t ON t.address = c.tender"
        " LEFT JOIN bond b ON b.tender = c.tender AND b.bidder = c.bidder"
        " WHERE lower(c.bidder)=lower(?)"
        " ORDER BY t.created_block DESC",
        (address, address, address),
    ).fetchall()

    projects = []
    for r in rows:
        won = bool(r["winner"]) and r["winner"].lower() == address.lower()
        projects.append(
            {
                "tender": r["address"],
                "title": r["title"],
                "state": r["state"],
                "state_label": STATE_LABEL.get(int(r["state"]), "未知"),
                "my_price_eth": eth(r["my_price"]) if r["my_price"] else None,
                "won": won,
                "winning_price_eth": eth(r["winning_price"]) if won else None,
                "failed_reveals": r["my_fails"],
                "bond_state": r["bond_state"],
            }
        )
    return {
        "address": address,
        "role": party["role"] if party else "unknown",
        "registry": {
            "status": party["registry_status"] if party else None,
            "level": party["license_level"] if party else None,
            "license_hash": party["license_hash"] if party else None,
        },
        "summary": {
            "participated": len(projects),
            "won": sum(1 for p in projects if p["won"]),
            "total_won_eth": eth(
                sum(int(r["winning_price"]) for r in rows if r["winner"] and r["winner"].lower() == address.lower() and r["winning_price"])
            ),
        },
        "projects": projects,
    }


# ---------- 文件存证 ----------

MAX_UPLOAD = 32 * 1024 * 1024


@app.post("/api/document")
async def upload_document(
    file: UploadFile = File(...),
    kind: str = Form("other"),
    tender: str | None = Form(None),
    acc: dict = Depends(current_account),
    conn: sqlite3.Connection = Depends(get_db),
):
    """接收上传 → 算 SHA-256 → 落盘 → 登记。

    上传人一律取登录票据里的地址，表单里再传 uploader 也不采信——
    否则任何人都能把文件挂到别人名下。
    """
    data = await file.read()
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, "文件超过 32MB")
    sha = hashlib.sha256(data).hexdigest()
    uploader = acc["address"]
    ext = Path(file.filename or "").suffix[:10]
    dest_dir = CFG.storage_dir / sha[:2]
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{sha}{ext}"
    existed = dest.exists()
    if not existed:
        dest.write_bytes(data)

    rel = dest.relative_to(ROOT).as_posix()
    conn.execute(
        "INSERT INTO document(sha256, file_name, size_bytes, mime, path, kind, tender, uploader)"
        " VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(sha256) DO UPDATE SET"
        "   kind=excluded.kind, tender=COALESCE(excluded.tender, document.tender)",
        (sha, file.filename or "unnamed", len(data), file.content_type, rel, kind, tender, uploader),
    )
    return {
        "sha256": sha,
        "file": dest.name,
        "path": rel,
        "size": len(data),
        "kind": kind,
        "existed": existed,
    }


@app.get("/api/document/{sha256}")
def get_document(sha256: str, conn: sqlite3.Connection = Depends(get_db)):
    r = conn.execute("SELECT * FROM document WHERE sha256=?", (sha256.lower(),)).fetchone()
    if not r:
        raise HTTPException(404, "没有这个哈希的存证记录")
    return rowdict(r)


# ---------- 首页 ----------

@app.get("/", response_class=FileResponse)
def index() -> FileResponse:
    """总览页与其它页面共用同一套顶栏（app.css + common.js），项目卡由 /api/tenders 渲染。

    2026-12 之前这里是服务端拼出来的独立 HTML，没有 topbar：从导航点「总览」进来后，
    只剩「合规与计费」和「登录」两个按钮，等于进了死胡同。
    """
    return FileResponse(WEB_DIR / "home.html")


# ---------- 启动 ----------

def run() -> None:
    import uvicorn

    uvicorn.run(app, host=CFG.api_host, port=CFG.api_port, log_level="info")


if __name__ == "__main__":
    run()

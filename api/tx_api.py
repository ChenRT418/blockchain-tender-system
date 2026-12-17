"""写操作接口：三端界面的所有按钮最终都打到这里。

身份来自请求头 X-Account（页面顶部的下拉框），后端用 accounts.json 里
对应私钥签名。这样做的前提是本地 anvil 的私钥本来就是公开的测试密钥；
真实部署必须换成钱包签名或服务端托管密钥 + 权限校验。

约定：所有写接口都返回 {ok, hash, block, gas, ...}，
失败统一返回 {ok:false, error:"中文原因", code:"合约错误名"}。
"""

from __future__ import annotations

import hashlib
import sqlite3
import time
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field

from indexer import db
from indexer.config import load as _load

from .auth import current, need
from .chain import ChainError, chain
from .labels import BOND_LABEL, STATE_CLASS, STATE_LABEL, label_of

router = APIRouter()

CFG = _load()

# 与合约里的窗口期保持一致（Tender.FUND_WINDOW / Tender.ACCEPT_WINDOW）
FUND_WINDOW = 7 * 86400
ACCEPT_WINDOW = 7 * 86400


# ---------- 通用 ----------


def _conn() -> sqlite3.Connection:
    conn = db.connect(CFG.db_path)
    db.init_schema(conn)
    return conn


def get_db():
    """只读接口用的依赖：请求结束自动关连接。"""
    conn = _conn()
    try:
        yield conn
    finally:
        conn.close()


def _calldata(contract, fn_name: str, *args) -> bytes:
    """把一次合约调用编码成 calldata（bytes），交给多签转发。"""
    hexstr = contract.encode_abi(fn_name, args=list(args))
    return bytes.fromhex(hexstr.removeprefix("0x"))


def to_wei(value: Any) -> int:
    try:
        d = Decimal(str(value))
    except Exception:
        raise HTTPException(400, "金额格式不对")
    if d <= 0:
        raise HTTPException(400, "金额必须大于 0")
    wei = int(d * Decimal(10**18))
    if wei <= 0:
        raise HTTPException(400, "金额太小")
    return wei


def eth_str(wei: Any) -> str:
    if wei in (None, ""):
        return "0"
    v = int(wei)
    whole, frac = divmod(v, 10**18)
    if frac == 0:
        return str(whole)
    return f"{whole}.{frac:018d}".rstrip("0").rstrip(".")


def short(addr: str | None) -> str:
    return f"{addr[:6]}…{addr[-4:]}" if addr else ""


def state_of(row: sqlite3.Row, now: int) -> int:
    s = int(row["state"])
    if s == 1 and now >= int(row["commit_deadline"]):
        return 2
    return s


def _fail(exc: ChainError) -> HTTPException:
    return HTTPException(400, detail={"error": exc.message, "code": exc.code, "raw": exc.detail})


def _tender_row(conn: sqlite3.Connection, address: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM tender WHERE lower(address)=lower(?)", (address,)
    ).fetchone()
    if not row:
        raise HTTPException(404, "项目不存在（索引可能还没追上，等两秒再试）")
    return row


def _ok(result: dict, **extra) -> dict:
    return {"ok": True, **result, **extra}


# ---------- 账户与时钟 ----------


@router.get("/api/accounts")
def accounts():
    online = chain.online()
    out = []
    for a in chain.accounts:
        bal = 0
        if online:
            try:
                bal = chain.balance(a["address"])
            except Exception:
                pass
        out.append(
            {
                "address": a["address"],
                "name": a["name"],
                "role": a["role"],
                "balance_eth": eth_str(bal),
            }
        )
    return {"online": online, "chain_id": chain.chain_id() if online else None, "accounts": out}


@router.get("/api/chain/time")
def chain_time():
    if not chain.online():
        return {"online": False}
    now = chain.now()
    return {
        "online": True,
        "chain_time": now,
        "real_time": int(time.time()),
        "offset": now - int(time.time()),
        "dev": chain.chain_id() == 31337,
    }


class WarpBody(BaseModel):
    seconds: int = Field(..., description="正数前进，负数回拨")


@router.post("/api/dev/warp")
def dev_warp(body: WarpBody, acc: dict = Depends(current)):
    if not chain.online():
        raise HTTPException(503, "链没起来")
    try:
        return _ok(chain.warp(body.seconds), chain_time=chain.now())
    except ChainError as exc:
        raise _fail(exc) from exc


# ---------- S1 发布 ----------


class CreateTenderBody(BaseModel):
    title: str = Field(..., min_length=2, max_length=120)
    budget_eth: str | float
    commit_minutes: int = Field(10, ge=1, le=60 * 24 * 30)
    reveal_minutes: int = Field(10, ge=1, le=60 * 24 * 30)
    delivery_days: int = Field(30, ge=0, le=3650)
    bond_bps: int = Field(500, ge=1, le=5000)
    milestones: list[int] = Field(default_factory=lambda: [3000, 4000, 3000])
    require_registry: bool = False
    doc_hash: str = Field(
        ...,
        description="招标文件 SHA-256（先调 /api/document 上传拿到），0x + 64 位十六进制",
    )


def _hash32(value: str, what: str) -> bytes:
    raw = (value or "").strip().lower().removeprefix("0x")
    if len(raw) != 64:
        raise HTTPException(400, f"{what} 必须是 32 字节（64 位十六进制）")
    try:
        return bytes.fromhex(raw)
    except ValueError:
        raise HTTPException(400, f"{what} 不是合法的十六进制") from None


@router.post("/api/tx/tender")
def create_tender(body: CreateTenderBody, acc: dict = Depends(current)):
    need(acc, "tenderer")
    title = body.title.strip()
    if not title:
        raise HTTPException(400, "项目名称不能为空")
    if not 1 <= len(body.milestones) <= 10:
        raise HTTPException(400, "里程碑 1~10 期")
    if any(b <= 0 for b in body.milestones) or sum(body.milestones) != 10000:
        raise HTTPException(400, "各期比例之和必须等于 10000 基点（100%）")

    # 招标文件哈希随立项一起上链，之后不可改；澄清补遗走 addendum 逐条追加
    doc_hash = _hash32(body.doc_hash, "招标文件哈希")

    budget = to_wei(body.budget_eth)
    # 先把链时间对齐真实时间：链空闲太久或从旧 state 恢复时，块时间可能落后几十小时，
    # 直接拿它算截止时间会落到过去，交易一执行就 BadSchedule。
    # settle_clock 还会先空放一个块，把 anvil 攒着的拨表偏移冲掉，
    # 否则截止时间会比交易落块的 timestamp 还早，同样被 BadSchedule 打回。
    now = chain.settle_clock()
    commit_deadline = now + body.commit_minutes * 60
    reveal_deadline = commit_deadline + body.reveal_minutes * 60
    delivery_deadline = reveal_deadline + body.delivery_days * 86400 if body.delivery_days else 0

    cfg_tuple = (
        title,
        budget,
        commit_deadline,
        reveal_deadline,
        delivery_deadline,
        body.bond_bps,
        body.milestones,
        body.require_registry,
        doc_hash,
    )
    try:
        res = chain.send(chain.factory(), "createTender", cfg_tuple, account=acc, label="立项")
    except ChainError as exc:
        raise _fail(exc) from exc

    tender_addr = None
    for e in res["events"]:
        if e["event"] == "TenderCreated":
            tender_addr = e["args"].get("tender")
            break
    if not tender_addr:
        try:
            tender_addr = chain.call(chain.factory(), "lastTender")
        except Exception:
            tender_addr = None

    return _ok(
        res,
        tender=tender_addr,
        budget_eth=eth_str(budget),
        bond_eth=eth_str(budget * body.bond_bps // 10000),
        commit_deadline=commit_deadline,
        reveal_deadline=reveal_deadline,
        doc_hash="0x" + doc_hash.hex(),
    )


class AddendumBody(BaseModel):
    tender: str
    file_hash: str | None = None
    text: str | None = None
    file_name: str | None = None


@router.post("/api/tx/addendum")
def add_addendum(body: AddendumBody, acc: dict = Depends(current)):
    """澄清补遗：公告期内把每份补充文件哈希一条一条上链，只增不改。

    和招标文件本体一样，链上只留哈希；原文按哈希存在本地 storage 目录。
    """
    need(acc, "tenderer")
    conn0 = _conn()
    try:
        _tender_row(conn0, body.tender)
    finally:
        conn0.close()

    if body.file_hash:
        digest = _hash32(body.file_hash, "补遗文件哈希")
        h = digest.hex()
    elif body.text:
        h = hashlib.sha256(body.text.encode("utf-8")).hexdigest()
        digest = bytes.fromhex(h)
    else:
        raise HTTPException(400, "要么上传补遗文件，要么填一段说明")

    try:
        res = chain.send(
            chain.tender_at(body.tender), "addAddendum", digest, account=acc, label="澄清补遗上链"
        )
    except ChainError as exc:
        raise _fail(exc) from exc

    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO document(sha256, file_name, size_bytes, mime, path, kind, tender, uploader, onchain_tx)"
            " VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(sha256) DO UPDATE SET onchain_tx=excluded.onchain_tx",
            (
                h,
                body.file_name or "addendum.txt",
                0,
                "application/octet-stream",
                "",
                "tender_addendum",
                body.tender,
                acc["address"],
                res["hash"],
            ),
        )
    finally:
        conn.close()

    return _ok(res, file_hash="0x" + h)


# ---------- S3 承诺 ----------


class CommitBody(BaseModel):
    tender: str
    commit_hash: str = Field(..., description="浏览器本地算好的承诺哈希，0x + 64 位十六进制")


@router.post("/api/tx/commit")
def commit(body: CommitBody, acc: dict = Depends(current)):
    """只收哈希。报价与盐由投标人浏览器生成并保管，服务端见不到明文。

    commitment = keccak256(abi.encode(price, salt, bidder, chainId, tender))
    这段计算在页面里用 JS 做（common.js 的 App.keccak），后端只负责把哈希上链。
    """
    need(acc, "bidder")
    conn = _conn()
    try:
        _tender_row(conn, body.tender)
    finally:
        conn.close()

    raw = (body.commit_hash or "").strip().lower().removeprefix("0x")
    if len(raw) != 64:
        raise HTTPException(400, "承诺哈希必须是 32 字节（64 位十六进制）")
    try:
        digest = bytes.fromhex(raw)
    except ValueError:
        raise HTTPException(400, "承诺哈希不是合法的十六进制") from None

    contract = chain.tender_at(body.tender)
    try:
        bond = int(chain.call(contract, "bidBondAmount"))
        res = chain.send(contract, "commit", digest, account=acc, value=bond, label="密封承诺")
    except ChainError as exc:
        raise _fail(exc) from exc

    return _ok(
        res,
        tender=body.tender,
        bond_eth=eth_str(bond),
        commit_hash="0x" + raw,
        note="报价与盐只存在你自己的浏览器里；页面关掉前记得导出凭证，丢了就无法揭示。",
    )


# ---------- S4 揭示 ----------


class TenderBody(BaseModel):
    tender: str


class RevealBody(BaseModel):
    tender: str
    price_eth: str | float
    salt: str = Field(..., description="浏览器本地保管的 32 字节盐，0x + 64 位十六进制")


@router.post("/api/tx/reveal")
def reveal(body: RevealBody, acc: dict = Depends(current)):
    """揭示才第一次把报价与盐交给链。此时本来就要求公开，服务端只做格式校验后转发。"""
    need(acc, "bidder")
    raw = (body.salt or "").strip().lower().removeprefix("0x")
    if len(raw) != 64:
        raise HTTPException(400, "盐必须是 32 字节（64 位十六进制）。凭证丢了就无法揭示。")
    try:
        salt = bytes.fromhex(raw)
    except ValueError:
        raise HTTPException(400, "盐不是合法的十六进制") from None
    price = to_wei(body.price_eth)

    contract = chain.tender_at(body.tender)
    try:
        res = chain.send(contract, "reveal", price, salt, account=acc, label="开标揭示")
    except ChainError as exc:
        raise _fail(exc) from exc

    ok = None
    for e in res["events"]:
        if e["event"] == "Revealed":
            ok = bool(e["args"].get("ok"))
    return _ok(
        res,
        revealed=ok,
        price_eth=eth_str(price),
        note=None if ok else "哈希不匹配：报价或盐被改过，这次记一次失败，不 revert",
    )


# ---------- S5 定标 ----------


@router.post("/api/tx/finalize")
def finalize(body: TenderBody, acc: dict = Depends(current)):
    conn0 = _conn()
    try:
        _tender_row(conn0, body.tender)
    finally:
        conn0.close()
    contract = chain.tender_at(body.tender)
    try:
        res = chain.send(contract, "finalize", account=acc, label="开标定标")
        winner = chain.call(contract, "winner")
        price = int(chain.call(contract, "winningPrice"))
        state = int(chain.call(contract, "currentState"))
    except ChainError as exc:
        raise _fail(exc) from exc

    failed = state == 6
    return _ok(
        res,
        failed=failed,
        winner=None if failed else winner,
        winning_price_eth=eth_str(price) if price else None,
        note="有效投标不足 3 家或最低价超预算，已流标" if failed else None,
    )


# ---------- S6 履约 ----------


@router.post("/api/tx/fund")
def fund(body: TenderBody, acc: dict = Depends(current)):
    need(acc, "tenderer")
    conn = _conn()
    try:
        _tender_row(conn, body.tender)
    finally:
        conn.close()
    contract = chain.tender_at(body.tender)
    try:
        amount = int(chain.call(contract, "winningPrice"))
        res = chain.send(contract, "fund", account=acc, value=amount, label="存入项目款")
    except ChainError as exc:
        raise _fail(exc) from exc
    return _ok(res, amount_eth=eth_str(amount))


class MilestoneBody(BaseModel):
    tender: str
    id: int = Field(..., ge=0, le=9)
    file_hash: str | None = None
    text: str | None = None
    file_name: str | None = None


@router.post("/api/tx/submit_milestone")
def submit_milestone(body: MilestoneBody, acc: dict = Depends(current)):
    if body.file_hash:
        h = body.file_hash.lower().replace("0x", "")
        if len(h) != 64:
            raise HTTPException(400, "交付物哈希必须是 32 字节（64 位十六进制）")
    elif body.text:
        h = hashlib.sha256(body.text.encode("utf-8")).hexdigest()
    else:
        raise HTTPException(400, "要么上传文件，要么填一段说明")

    conn0 = _conn()
    try:
        _tender_row(conn0, body.tender)
    finally:
        conn0.close()

    contract = chain.tender_at(body.tender)
    try:
        res = chain.send(
            contract,
            "submitMilestone",
            body.id,
            bytes.fromhex(h),
            account=acc,
            label=f"提交第 {body.id + 1} 期交付物",
        )
    except ChainError as exc:
        raise _fail(exc) from exc

    # 顺手登记到文件索引，报告里"链上哈希 ↔ 本地文件"这条线才完整
    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO document(sha256, file_name, size_bytes, mime, path, kind, tender, uploader, onchain_tx)"
            " VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(sha256) DO UPDATE SET onchain_tx=excluded.onchain_tx",
            (
                h,
                body.file_name or f"milestone-{body.id + 1}.txt",
                0,
                "application/octet-stream",
                "",
                "deliverable",
                body.tender,
                acc["address"],
                res["hash"],
            ),
        )
    finally:
        conn.close()

    return _ok(res, file_hash="0x" + h, milestone=body.id)


class AcceptBody(BaseModel):
    tender: str
    id: int = Field(..., ge=0, le=9)


@router.post("/api/tx/accept_milestone")
def accept_milestone(body: AcceptBody, acc: dict = Depends(current)):
    need(acc, "tenderer")
    conn0 = _conn()
    try:
        _tender_row(conn0, body.tender)
    finally:
        conn0.close()
    contract = chain.tender_at(body.tender)
    try:
        price = int(chain.call(contract, "winningPrice"))
        bps = int(chain.call(contract, "milestones", body.id)[0])
        count = int(chain.call(contract, "milestoneCount"))
        released = int(chain.call(contract, "releasedAmount"))
        amount = price - released if body.id == count - 1 else price * bps // 10000
        res = chain.send(
            contract, "acceptMilestone", body.id, account=acc, label=f"验收第 {body.id + 1} 期"
        )
    except ChainError as exc:
        raise _fail(exc) from exc
    return _ok(res, amount_eth=eth_str(amount), milestone=body.id)


@router.post("/api/tx/withdraw")
def withdraw(body: TenderBody, acc: dict = Depends(current)):
    conn = _conn()
    try:
        row = _tender_row(conn, body.tender)
        escrow_addr = row["escrow"]
    finally:
        conn.close()

    escrow = chain.contract("Escrow", escrow_addr)
    try:
        amount = int(chain.call(escrow, "withdrawable", acc["address"]))
        res = chain.send(escrow, "withdraw", account=acc, label="提取余额")
    except ChainError as exc:
        raise _fail(exc) from exc
    return _ok(res, amount_eth=eth_str(amount))


@router.post("/api/tx/claim_overdue")
def claim_overdue(body: AcceptBody, acc: dict = Depends(current)):
    """招标方逾期不验收（超过 7 天）：视为通过，中标方自己把这一期的钱提走。

    这不是"抢钱"：合约里已经把 ACCEPT_WINDOW 写死，到期才算数，
    招标方在窗口内随时可以正常验收，两条路都走同一条放款逻辑。
    """
    need(acc, "bidder")
    conn0 = _conn()
    try:
        _tender_row(conn0, body.tender)
    finally:
        conn0.close()
    contract = chain.tender_at(body.tender)
    try:
        price = int(chain.call(contract, "winningPrice"))
        bps = int(chain.call(contract, "milestones", body.id)[0])
        count = int(chain.call(contract, "milestoneCount"))
        released = int(chain.call(contract, "releasedAmount"))
        amount = price - released if body.id == count - 1 else price * bps // 10000
        res = chain.send(
            contract,
            "claimOverdue",
            body.id,
            account=acc,
            label=f"逾期未验收，第 {body.id + 1} 期自行提款",
        )
    except ChainError as exc:
        raise _fail(exc) from exc
    return _ok(res, amount_eth=eth_str(amount), milestone=body.id)


@router.post("/api/tx/cancel")
def cancel(body: TenderBody, acc: dict = Depends(current)):
    """公告期内招标方单方撤销：全额退还所有已缴保证金。揭示开始后这条路就关了。"""
    need(acc, "tenderer")
    conn0 = _conn()
    try:
        _tender_row(conn0, body.tender)
    finally:
        conn0.close()
    try:
        res = chain.send(chain.tender_at(body.tender), "cancel", account=acc, label="撤销项目")
    except ChainError as exc:
        raise _fail(exc) from exc
    return _ok(res)


@router.post("/api/tx/request_cancel")
def request_cancel(body: TenderBody, acc: dict = Depends(current)):
    """揭示开始后要撤销：先交补偿金（每个已揭示的投标人一份保证金），再等监管多签批准。

    补偿金金额由合约算，服务端只负责补齐差额；招标方多交了会在批准时自动退回。
    """
    need(acc, "tenderer")
    conn0 = _conn()
    try:
        _tender_row(conn0, body.tender)
    finally:
        conn0.close()

    contract = chain.tender_at(body.tender)
    try:
        required = int(chain.call(contract, "requiredCompensation"))
        pool = int(chain.call(contract, "compensationPool"))
        need_value = max(0, required - pool)
        if need_value == 0 and pool < required:
            need_value = required
        res = chain.send(
            contract,
            "requestCancel",
            account=acc,
            value=need_value,
            label=f"撤销申请（附补偿金 {eth_str(need_value)} ETH）",
        )
    except ChainError as exc:
        raise _fail(exc) from exc

    return _ok(
        res,
        required_eth=eth_str(required),
        paid_eth=eth_str(need_value),
        note="补偿金已进托管。还差监管多签 2/3 确认才算正式撤销；被驳回时补偿金全额退回。",
    )


@router.post("/api/tx/slash_performance")
def slash_performance(body: TenderBody, acc: dict = Depends(current)):
    conn0 = _conn()
    try:
        _tender_row(conn0, body.tender)
    finally:
        conn0.close()
    try:
        res = chain.send(
            chain.tender_at(body.tender), "slashPerformance", account=acc, label="履约违约罚没"
        )
    except ChainError as exc:
        raise _fail(exc) from exc
    return _ok(res)


@router.post("/api/tx/abort_unfunded")
def abort_unfunded(body: TenderBody, acc: dict = Depends(current)):
    """定标后招标方逾期不存项目款：任何人可解约，履约保证金退回中标方（不是罚没）。

    这条是给中标方的兜底：等不到钱，至少保证金能拿回来，不会被一直吊着。
    """
    conn0 = _conn()
    try:
        _tender_row(conn0, body.tender)
    finally:
        conn0.close()
    contract = chain.tender_at(body.tender)
    try:
        bond = int(chain.call(chain.contract("Escrow", chain.call(contract, "escrow")), "performanceBond"))
        res = chain.send(contract, "abortUnfunded", account=acc, label="逾期未存项目款，解约")
    except ChainError as exc:
        raise _fail(exc) from exc
    return _ok(
        res,
        bond_returned_eth=eth_str(bond),
        note="履约保证金已退回中标方可提取余额。",
    )


# ---------- 企业资质上链（链下审核 + 链上状态机）----------


class RegisterBody(BaseModel):
    license_hash: str
    level: int = Field(3, ge=1, le=5, description="资质等级 1~5")
    expires_days: int = Field(365, ge=0, le=3650, description="有效期天数，0 表示长期")


@router.post("/api/tx/register")
def register_bidder(body: RegisterBody, acc: dict = Depends(current)):
    """企业提交备案申请：营业执照先算 SHA-256，再把哈希与等级写进 BidderRegistry。

    写完只是「待审核」，必须等监管多签批准后才变成 Active；
    在此之前 isEligible 一直是 false，要求资质备案的项目会直接拒收承诺。
    原文不上链，链上只留 32 字节哈希。
    """
    if acc["role"] != "bidder":
        raise HTTPException(403, "只有投标方账户可以做资质备案")
    digest = _hash32(body.license_hash, "执照哈希")
    if not CFG.registry:
        raise HTTPException(503, "还没有部署资质合约（先跑 Deploy 脚本）")

    expires_at = chain.now() + body.expires_days * 86400 if body.expires_days else 0
    registry = chain.contract("BidderRegistry", CFG.registry)
    try:
        res = chain.send(
            registry,
            "applyLicense",
            digest,
            int(body.level),
            int(expires_at),
            account=acc,
            label="提交资质申请",
        )
    except ChainError as exc:
        raise _fail(exc) from exc
    return _ok(
        res,
        license_hash="0x" + digest.hex(),
        level=int(body.level),
        expires_at=int(expires_at),
        status="待审核",
        note="申请已上链，等待监管多签 2/3 审核通过后才能投标。",
    )


# ---------- 多签：管理员 / 仲裁者 / 撤销批准 ----------

# 被管的三个合约都只认一个地址，那个地址就是这个多签。
MS_ACTIONS = {
    "license_approve": "资质审核通过",
    "license_reject": "资质申请驳回",
    "license_suspend": "暂停资质",
    "license_resume": "恢复资质",
    "license_revoke": "注销资质",
    "cancel_approve": "批准撤销项目",
    "cancel_reject": "驳回撤销申请",
    "dispute_rule": "争议裁决",
}


def _multisig():
    if not CFG.multisig:
        raise HTTPException(503, "还没有部署多签合约（先跑 Deploy 脚本）")
    return chain.contract("Multisig", CFG.multisig)


def _must_be_owner(acc: dict) -> None:
    ms = _multisig()
    try:
        if not bool(chain.call(ms, "isOwner", acc["address"])):
            raise HTTPException(403, "这个账户不是多签委员，不能提案或确认（用「监管委员」账户操作）")
    except ChainError as exc:
        raise _fail(exc) from exc


class ProposeBody(BaseModel):
    action: str = Field(..., description=" | ".join(MS_ACTIONS))
    bidder: str | None = Field(None, description="资质类动作用")
    reason: str | None = Field(None, description="驳回理由，会写进提案备注")
    tender: str | None = Field(None, description="撤销批准类动作用")
    case_id: int | None = Field(None, description="争议裁决用")
    ruling: int | None = Field(None, description="争议裁决用，1 支持申请方 / 2 支持被申请方")


@router.post("/api/tx/multisig/propose")
def multisig_propose(body: ProposeBody, acc: dict = Depends(current)):
    """委员提案：提交即算自己一票，还差一位委员确认才能执行。

    提案内容在这里被编码成对目标合约的调用，之后多签执行时原样转发，
    所以「谁批的、批的什么、什么时候批的」都在链上留着。
    """
    if acc["role"] not in ("committee", "regulator"):
        raise HTTPException(403, "只有监管委员账户可以发起提案")
    _must_be_owner(acc)

    action = (body.action or "").strip()
    if action not in MS_ACTIONS:
        raise HTTPException(400, f"不认识的动作，可选：{', '.join(MS_ACTIONS)}")

    target, data, note = _encode_action(action, body)
    ms = _multisig()
    try:
        res = chain.send(ms, "submit", target, 0, data, note, account=acc, label=f"多签提案：{MS_ACTIONS[action]}")
    except ChainError as exc:
        raise _fail(exc) from exc

    pid = None
    for e in res["events"]:
        if e["event"] == "ProposalCreated":
            pid = e["args"].get("id")
    return _ok(
        res,
        proposal_id=pid,
        action=action,
        note_text=note,
        hint="还差一位委员确认（2/3 阈值），确认后再点执行。",
    )


def _encode_action(action: str, body: ProposeBody) -> tuple[str, bytes, str]:
    """把动作翻译成（目标合约地址, calldata, 提案备注）。"""
    w3 = chain.w3
    if action.startswith("license_"):
        if not body.bidder:
            raise HTTPException(400, "资质类动作必须指定 bidder")
        if not CFG.registry:
            raise HTTPException(503, "还没有部署资质合约")
        registry = chain.contract("BidderRegistry", CFG.registry)
        bidder = w3.to_checksum_address(body.bidder)
        reason = (body.reason or "").strip()
        if action == "license_approve":
            data = _calldata(registry, "approve", bidder)
            note = f"批准资质：{short(bidder)}"
        elif action == "license_reject":
            if not reason:
                raise HTTPException(400, "驳回必须写明理由，理由会随提案留痕")
            data = _calldata(registry, "reject", bidder, reason)
            note = f"驳回资质：{short(bidder)}｜{reason}"
        elif action == "license_suspend":
            data = _calldata(registry, "suspend", bidder)
            note = f"暂停资质：{short(bidder)}"
        elif action == "license_resume":
            data = _calldata(registry, "resume", bidder)
            note = f"恢复资质：{short(bidder)}"
        else:
            data = _calldata(registry, "revoke", bidder)
            note = f"注销资质：{short(bidder)}"
        return w3.to_checksum_address(CFG.registry), data, note

    if action.startswith("cancel_"):
        if not body.tender:
            raise HTTPException(400, "撤销批准类动作必须指定 tender")
        conn0 = _conn()
        try:
            _tender_row(conn0, body.tender)
        finally:
            conn0.close()
        contract = chain.tender_at(body.tender)
        if action == "cancel_approve":
            data = _calldata(contract, "approveCancel")
            note = f"批准撤销：{body.tender}"
        else:
            data = _calldata(contract, "rejectCancel")
            note = f"驳回撤销：{body.tender}"
        return w3.to_checksum_address(body.tender), data, note

    # dispute_rule
    if body.case_id is None or body.ruling not in (1, 2):
        raise HTTPException(400, "裁决需要 case_id，且 ruling 只能是 1（支持申请方）或 2（支持被申请方）")
    if not CFG.dispute:
        raise HTTPException(503, "还没有部署争议合约")
    dispute = chain.contract("Dispute", CFG.dispute)
    data = _calldata(dispute, "rule", int(body.case_id), int(body.ruling))
    return w3.to_checksum_address(CFG.dispute), data, f"裁决案件 #{body.case_id} → {'支持申请方' if body.ruling == 1 else '支持被申请方'}"


class ProposalBody(BaseModel):
    id: int = Field(..., ge=1)


@router.post("/api/tx/multisig/confirm")
def multisig_confirm(body: ProposalBody, acc: dict = Depends(current)):
    """委员确认。同一个委员对同一份提案只能确认一次。"""
    if acc["role"] not in ("committee", "regulator"):
        raise HTTPException(403, "只有监管委员账户可以确认提案")
    _must_be_owner(acc)
    ms = _multisig()
    try:
        res = chain.send(ms, "confirm", body.id, account=acc, label=f"确认提案 #{body.id}")
        (_, _, _, confirmations, executed, _, _) = chain.call(ms, "proposalOf", body.id)
        threshold = int(chain.call(ms, "threshold"))
    except ChainError as exc:
        raise _fail(exc) from exc
    return _ok(
        res,
        proposal_id=body.id,
        confirmations=int(confirmations),
        threshold=threshold,
        ready=int(confirmations) >= threshold and not executed,
    )


@router.post("/api/tx/multisig/execute")
def multisig_execute(body: ProposalBody, acc: dict = Depends(current)):
    """票数够了就执行。谁点都没关系——链上只认票数，不认点击的人。"""
    ms = _multisig()
    try:
        res = chain.send(ms, "execute", body.id, account=acc, label=f"执行提案 #{body.id}")
    except ChainError as exc:
        raise _fail(exc) from exc
    return _ok(res, proposal_id=body.id)


@router.get("/api/multisig")
def multisig_state(
    acc: dict = Depends(current),
    conn: sqlite3.Connection = Depends(get_db),
):
    """多签现状：委员名单、阈值、提案与确认明细，还有一份「待审核资质」清单。

    这是监管内部视图：委员名单、谁审了谁、撤销申请都在里面，所以只对
    监管委员（提案人）与监管方开放，其余角色一律 403。执行仍由合约把关。
    """
    need(acc, "committee", "regulator")
    out: dict[str, Any] = {
        "address": CFG.multisig,
        "registry": CFG.registry,
        "dispute": CFG.dispute,
        "online": chain.online(),
        "owners": [],
        "threshold": None,
        "proposals": [],
        "pending_licenses": [],
        "cancel_requests": [],
    }
    if CFG.multisig and chain.online():
        ms = _multisig()
        try:
            threshold = int(chain.call(ms, "threshold"))
            n = int(chain.call(ms, "ownerCount"))
            owners = []
            for i in range(n):
                addr = chain.call(ms, "owners", i)
                owners.append(
                    {
                        "address": addr,
                        "name": _account_name(addr),
                        "is_owner": True,
                    }
                )
            out["threshold"] = threshold
            out["owners"] = owners
        except Exception as exc:
            out["error"] = f"读取多签失败：{exc}"

    rows = conn.execute(
        "SELECT * FROM proposal ORDER BY created_block DESC, id DESC LIMIT 50"
    ).fetchall()
    for p in rows:
        signs = [
            {"owner": s["owner"], "name": _account_name(s["owner"]), "tx": s["tx_hash"]}
            for s in conn.execute(
                "SELECT * FROM proposal_sign WHERE multisig=? AND id=? ORDER BY block_number",
                (p["multisig"], p["id"]),
            )
        ]
        out["proposals"].append(
            {
                "id": p["id"],
                "multisig": p["multisig"],
                "proposer": p["proposer"],
                "proposer_name": _account_name(p["proposer"]),
                "target": p["target"],
                "note": p["note"],
                "confirmations": p["confirmations"],
                "threshold": p["threshold"] or out["threshold"],
                "executed": bool(p["executed"]),
                "created_at": p["created_at"],
                "created_tx": p["created_tx"],
                "executed_tx": p["executed_tx"],
                "signers": signs,
                "ready": (p["threshold"] or out["threshold"] or 9) <= p["confirmations"]
                and not p["executed"],
            }
        )

    # 待审核资质：只有 Pending(1) 需要人处理
    for r in conn.execute(
        "SELECT * FROM party WHERE registry_status=1 ORDER BY applied_at"
    ):
        out["pending_licenses"].append(
            {
                "address": r["address"],
                "name": _account_name(r["address"]),
                "license_hash": r["license_hash"],
                "level": r["license_level"],
                "applied_at": r["applied_at"],
            }
        )

    for r in conn.execute(
        "SELECT address, title, compensation_pool FROM tender WHERE cancel_requested=1"
    ):
        out["cancel_requests"].append(
            {
                "tender": r["address"],
                "title": r["title"],
                "compensation_eth": eth_str(r["compensation_pool"]),
            }
        )

    return out


def _account_name(address: str) -> str:
    try:
        return chain.account(address)["name"]
    except Exception:
        return short(address)


# ---------- 交易详情 ----------


@router.get("/api/tx/{tx_hash}")
def tx_detail(tx_hash: str):
    h = tx_hash if tx_hash.startswith("0x") else "0x" + tx_hash
    if len(h) != 66:
        raise HTTPException(400, "不是合法的交易哈希")
    try:
        return chain.tx_detail(h)
    except ChainError as exc:
        raise HTTPException(404, exc.message) from exc


# ---------- 投标方视图 ----------


@router.get("/api/account/{address}/portfolio")
def portfolio(address: str):
    try:
        acc = chain.account(address)
    except ChainError:
        acc = {"address": address, "name": short(address), "role": "other"}
    now = chain.now() if chain.online() else int(time.time())

    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT c.tender, c.commitment_hash, c.block_number, t.title, t.state, t.budget,"
            "       t.commit_deadline, t.reveal_deadline, t.milestone_count, t.winner,"
            "       t.winning_price, t.escrow, t.released_amount, t.aborted,"
            "       b.amount AS bond_amount, b.state AS bond_state, b.withdrawable, b.withdrawn,"
            "       (SELECT price FROM reveal r WHERE r.tender=c.tender AND r.bidder=c.bidder AND r.ok=1 LIMIT 1) AS my_price,"
            "       (SELECT COUNT(*) FROM reveal r WHERE r.tender=c.tender AND r.bidder=c.bidder AND r.ok=0) AS my_fails"
            " FROM commitment c JOIN tender t ON t.address=c.tender"
            " LEFT JOIN bond b ON b.tender=c.tender AND b.bidder=c.bidder"
            " WHERE lower(c.bidder)=lower(?) ORDER BY t.created_block DESC",
            (acc["address"],),
        ).fetchall()

        items = []
        for r in rows:
            s = state_of(r, now)
            ms = conn.execute(
                "SELECT id, bps, status, submitted_at FROM milestone WHERE tender=? ORDER BY id",
                (r["tender"],),
            ).fetchall()
            accepted = sum(1 for m in ms if m["status"] == "accepted")
            next_ms = ms[accepted] if accepted < len(ms) else None
            is_winner = bool(r["winner"]) and r["winner"].lower() == acc["address"].lower()
            withdrawable = 0 if r["withdrawn"] else int(r["withdrawable"] or 0)
            # 招标方逾期不验收：提交满 ACCEPT_WINDOW 后中标方可以自己提这一期的钱
            overdue = (
                s == 4
                and is_winner
                and bool(next_ms)
                and next_ms["status"] == "submitted"
                and bool(next_ms["submitted_at"])
                and now > int(next_ms["submitted_at"]) + ACCEPT_WINDOW
            )

            items.append(
                {
                    "tender": r["tender"],
                    "title": r["title"],
                    "state": s,
                    "state_label": label_of(s, bool(r["aborted"])),
                    "state_class": STATE_CLASS.get(s, "gray"),
                    "budget_eth": eth_str(r["budget"]),
                    "commit_hash": r["commitment_hash"],
                    "bond_eth": eth_str(r["bond_amount"]),
                    "bond_state": r["bond_state"],
                    "bond_label": BOND_LABEL.get(r["bond_state"] or "", "—"),
                    "my_price_eth": eth_str(r["my_price"]) if r["my_price"] else None,
                    "my_fails": r["my_fails"],
                    "winner": r["winner"],
                    "is_winner": is_winner,
                    "winning_price_eth": eth_str(r["winning_price"]) if r["winning_price"] else None,
                    "released_eth": eth_str(r["released_amount"]),
                    "commit_deadline": int(r["commit_deadline"]),
                    "reveal_deadline": int(r["reveal_deadline"]),
                    "milestone_count": int(r["milestone_count"]),
                    "accepted": accepted,
                    "next_milestone": next_ms["id"] if next_ms else None,
                    "next_milestone_status": next_ms["status"] if next_ms else None,
                    "has_commitment": True,
                    "can_reveal": s == 2 and now <= int(r["reveal_deadline"]) and r["my_price"] is None,
                    "can_submit": s == 4 and is_winner and bool(next_ms) and next_ms["status"] == "pending",
                    "can_claim_overdue": overdue,
                    "can_withdraw": withdrawable > 0,
                    "withdrawable_eth": eth_str(withdrawable),
                    "escrow": r["escrow"],
                }
            )

        return {
            "address": acc["address"],
            "name": acc["name"],
            "role": acc["role"],
            "balance_eth": eth_str(chain.balance(acc["address"])) if chain.online() else "0",
            "chain_time": now,
            "items": items,
            "total_withdrawable_eth": eth_str(
                sum(
                    (0 if r["withdrawn"] else int(r["withdrawable"] or 0))
                    for r in rows
                )
            ),
            "total_won_eth": eth_str(
                sum(
                    int(r["winning_price"])
                    for r in rows
                    if r["winner"] and r["winner"].lower() == acc["address"].lower() and r["winning_price"]
                )
            ),
        }
    finally:
        conn.close()


# ---------- 招标方视图 ----------


@router.get("/api/account/{address}/projects")
def my_projects(address: str):
    try:
        acc = chain.account(address)
    except ChainError:
        acc = {"address": address, "name": short(address), "role": "other"}
    now = chain.now() if chain.online() else int(time.time())

    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT * FROM tender WHERE lower(tenderer)=lower(?) ORDER BY created_block DESC",
            (acc["address"],),
        ).fetchall()
        items = []
        for r in rows:
            s = state_of(r, now)
            ms = conn.execute(
                "SELECT id, bps, status, file_hash, amount, submitted_at FROM milestone WHERE tender=? ORDER BY id",
                (r["address"],),
            ).fetchall()
            accepted = sum(1 for m in ms if m["status"] == "accepted")
            next_ms = ms[accepted] if accepted < len(ms) else None
            participants = conn.execute(
                "SELECT COUNT(*) c FROM commitment WHERE tender=?", (r["address"],)
            ).fetchone()["c"]
            fund_deadline = int(r["fund_deadline"] or 0)
            cancel_requested = bool(r["cancel_requested"])
            items.append(
                {
                    "address": r["address"],
                    "title": r["title"],
                    "state": s,
                    "state_label": label_of(s, bool(r["aborted"])),
                    "state_class": STATE_CLASS.get(s, "gray"),
                    "budget_eth": eth_str(r["budget"]),
                    "bid_bond_eth": eth_str(r["bid_bond"]),
                    "winner": r["winner"],
                    "winning_price_eth": eth_str(r["winning_price"]) if r["winning_price"] else None,
                    "released_eth": eth_str(r["released_amount"]),
                    "commit_deadline": int(r["commit_deadline"]),
                    "reveal_deadline": int(r["reveal_deadline"]),
                    "delivery_deadline": int(r["delivery_deadline"]),
                    "participants": int(participants),
                    "valid_reveals": int(r["valid_reveals"]),
                    "milestone_count": int(r["milestone_count"]),
                    "accepted": accepted,
                    "next_milestone": next_ms["id"] if next_ms else None,
                    "next_milestone_status": next_ms["status"] if next_ms else None,
                    "milestones": [
                        {"id": m["id"], "bps": m["bps"], "status": m["status"]} for m in ms
                    ],
                    # 招标文件与补遗：哈希在发布时上链，事后改不了
                    "doc_hash": r["doc_hash"],
                    "addenda_count": int(r["addenda_count"] or 0),
                    "can_add_addendum": s == 1,
                    "can_finalize": s == 2 and now > int(r["reveal_deadline"]),
                    "can_fund": s == 3 and (fund_deadline == 0 or now <= fund_deadline),
                    "fund_deadline": fund_deadline,
                    # 定标后逾期不存项目款 → 任何人可解约；招标方自己也别指望能补
                    "fund_overdue": s == 3 and fund_deadline > 0 and now > fund_deadline,
                    "can_accept": s == 4 and bool(next_ms) and next_ms["status"] == "submitted",
                    # 公告期内可单方撤销；进入揭示期只能「交补偿金 + 等监管批」
                    "can_cancel": s == 1,
                    "cancel_requested": cancel_requested,
                    "can_request_cancel": s == 2 and not cancel_requested,
                    "compensation_pool_eth": eth_str(r["compensation_pool"]),
                    "compensation_required_eth": eth_str(
                        int(r["bid_bond"] or 0) * int(r["valid_reveals"] or 0)
                    ),
                    "can_slash": s == 4
                    and int(r["delivery_deadline"]) > 0
                    and now > int(r["delivery_deadline"]),
                    "fund_eth": eth_str(r["winning_price"]) if r["winning_price"] else None,
                }
            )
        return {
            "address": acc["address"],
            "name": acc["name"],
            "role": acc["role"],
            "balance_eth": eth_str(chain.balance(acc["address"])) if chain.online() else "0",
            "chain_time": now,
            "items": items,
        }
    finally:
        conn.close()


# ---------- S7 监管视图 ----------


@router.get("/api/overview")
def overview():
    now = chain.now() if chain.online() else int(time.time())
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT budget, winning_price, released_amount, valid_reveals FROM tender"
        ).fetchall()
        t = {
            "c": len(rows),
            # 金额是 18 位小数的 wei，SQLite 的 INTEGER 只有 64 位，SUM 会溢出；在 Python 里加
            "b": sum(int(r["budget"] or 0) for r in rows),
            "w": sum(int(r["winning_price"] or 0) for r in rows),
            "r": sum(int(r["released_amount"] or 0) for r in rows),
            "v": sum(int(r["valid_reveals"] or 0) for r in rows),
        }
        active = conn.execute(
            "SELECT COUNT(*) c FROM tender WHERE state IN (1,2,3,4)"
        ).fetchone()["c"]
        bidders = conn.execute("SELECT COUNT(DISTINCT bidder) c FROM commitment").fetchone()["c"]
        events = conn.execute("SELECT COUNT(*) c FROM event_log").fetchone()["c"]
        docs = conn.execute("SELECT COUNT(*) c FROM document").fetchone()["c"]
        cursor = db.get_meta(conn, "cursor_block")
        escrows = conn.execute(
            "SELECT address, escrow, title FROM tender WHERE escrow IS NOT NULL"
        ).fetchall()

        held = 0
        liabilities = 0
        for e in escrows:
            try:
                held += chain.balance(e["escrow"])
                liabilities += int(chain.call(chain.contract("Escrow", e["escrow"]), "totalLiabilities"))
            except Exception:
                continue

        head = chain.w3.eth.block_number if chain.online() else None
        pending_license = conn.execute(
            "SELECT COUNT(*) c FROM party WHERE registry_status=1"
        ).fetchone()["c"]
        proposals = conn.execute(
            "SELECT COUNT(*) c FROM proposal WHERE executed=0"
        ).fetchone()["c"]
        return {
            "chain_head": int(head) if head is not None else None,
            "indexed_block": int(cursor) if cursor is not None else None,
            "lag": (int(head) - int(cursor)) if (head is not None and cursor is not None) else None,
            "chain_time": now,
            "projects": int(t["c"]),
            "active": int(active),
            "budget_eth": eth_str(t["b"]),
            "awarded_eth": eth_str(t["w"]),
            "released_eth": eth_str(t["r"]),
            "valid_reveals": int(t["v"]),
            "bidders": int(bidders),
            "events": int(events),
            "documents": int(docs),
            "pending_licenses": int(pending_license),
            "open_proposals": int(proposals),
            "escrow_held_eth": eth_str(held),
            "escrow_liabilities_eth": eth_str(liabilities),
            "escrow_balanced": held == liabilities,
        }
    finally:
        conn.close()


@router.get("/api/alerts")
def alerts():
    now = chain.now() if chain.online() else int(time.time())
    conn = _conn()
    try:
        out: list[dict] = []

        for r in conn.execute(
            "SELECT address, title, reveal_deadline FROM tender WHERE state=2"
        ):
            if now > int(r["reveal_deadline"]):
                out.append(
                    {
                        "level": "warn",
                        "kind": "待定标",
                        "tender": r["address"],
                        "title": r["title"],
                        "detail": "已过揭示截止，招标方尚未执行定标",
                        "time": int(r["reveal_deadline"]),
                    }
                )

        for r in conn.execute(
            "SELECT t.address, t.title, c.bidder, t.state FROM commitment c"
            " JOIN tender t ON t.address=c.tender"
            " LEFT JOIN reveal r ON r.tender=c.tender AND r.bidder=c.bidder AND r.ok=1"
            " WHERE r.id IS NULL AND t.state IN (2,3,4,5,6)"
        ):
            out.append(
                {
                    "level": "high" if int(r["state"]) in (3, 4, 5) else "warn",
                    "kind": "未揭示",
                    "tender": r["address"],
                    "title": r["title"],
                    "detail": f"{short(r['bidder'])} 承诺后未揭示，保证金应被罚没",
                    "time": now,
                }
            )

        for r in conn.execute(
            "SELECT t.address, t.title, r.bidder, r.tx_hash, r.block_number FROM reveal r"
            " JOIN tender t ON t.address=r.tender WHERE r.ok=0"
        ):
            out.append(
                {
                    "level": "warn",
                    "kind": "揭示失败",
                    "tender": r["address"],
                    "title": r["title"],
                    "detail": f"{short(r['bidder'])} 哈希校验不通过（第 {r['block_number']} 块）",
                    "time": now,
                }
            )

        for r in conn.execute("SELECT address, title FROM tender WHERE state=6"):
            out.append(
                {
                    "level": "info",
                    "kind": "流标",
                    "tender": r["address"],
                    "title": r["title"],
                    "detail": "有效投标不足 3 家或最低价超预算，已全额退款",
                    "time": now,
                }
            )

        for r in conn.execute(
            "SELECT t.address, t.title, b.bidder, b.amount FROM bond b"
            " JOIN tender t ON t.address=b.tender WHERE b.state='slashed'"
        ):
            out.append(
                {
                    "level": "info",
                    "kind": "罚没",
                    "tender": r["address"],
                    "title": r["title"],
                    "detail": f"{short(r['bidder'])} 被罚没 {eth_str(r['amount'])} ETH",
                    "time": now,
                }
            )

        for r in conn.execute(
            "SELECT address, title, fund_deadline FROM tender WHERE state=3"
        ):
            fd = int(r["fund_deadline"] or 0)
            if fd and now > fd:
                out.append(
                    {
                        "level": "high",
                        "kind": "逾期未存项目款",
                        "tender": r["address"],
                        "title": r["title"],
                        "detail": "已过 7 天期限，任何人可执行解约，履约保证金退回中标方",
                        "time": fd,
                    }
                )

        for r in conn.execute(
            "SELECT address, title FROM tender WHERE cancel_requested=1"
        ):
            out.append(
                {
                    "level": "warn",
                    "kind": "撤销待批",
                    "tender": r["address"],
                    "title": r["title"],
                    "detail": "招标方已缴补偿金并申请撤销，等监管多签 2/3 批准",
                    "time": now,
                }
            )

        if chain.online():
            cursor = db.get_meta(conn, "cursor_block")
            lag = chain.w3.eth.block_number - int(cursor or 0)
            if lag > 30:
                out.append(
                    {
                        "level": "high",
                        "kind": "索引滞后",
                        "tender": None,
                        "title": "索引器落后",
                        "detail": f"落后 {lag} 个区块，页面数据可能不是最新",
                        "time": now,
                    }
                )

        order = {"high": 0, "warn": 1, "info": 2}
        out.sort(key=lambda x: (order.get(x["level"], 3), -int(x["time"] or 0)))
        return {"total": len(out), "items": out}
    finally:
        conn.close()

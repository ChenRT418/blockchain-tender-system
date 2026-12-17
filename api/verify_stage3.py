"""阶段 3 验收：不用打开页面，按三端界面按钮的调用顺序走一遍完整流程。

    python -m api.verify_stage3

主线：招标方立项（含招标文件哈希 + 澄清补遗）→ 三家资质申请 → 监管多签审核
→ 三家承诺（只发哈希）→ 拨快时钟 → 三家揭示（报价 + 盐）→ 定标 → 存项目款
→ 三期交付，两期正常验收 + 一期招标方逾期由中标方自行提款 → 提取保证金。

支线一（撤销）：揭示期招标方申请撤销并缴补偿金 → 监管驳回（补偿金退票）
→ 再申请 → 监管批准（退保证金 + 发补偿）。

支线二（解约）：定标后招标方逾期不存项目款 → 任何人可解约，履约保证金退回中标方。

跑完会留下几条演示数据：一条已完成的项目、一条已撤销的项目、
一条已解约的项目、一条还在公告中的项目。
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.request
from decimal import Decimal
from pathlib import Path

from eth_abi import encode as abi_encode
from eth_utils import keccak

ROOT = Path(__file__).resolve().parent.parent
# 接口地址不写死：默认读 config.json 的 api_host / api_port，
# 演示机改了端口也不用动脚本；临时调试可用 TENDER_API_BASE 覆盖。
_CFG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
BASE = (os.getenv("TENDER_API_BASE", "").rstrip("/")
        or f"http://{_CFG.get('api_host', '127.0.0.1')}:{_CFG.get('api_port', 8000)}")
PASSWORD = os.getenv("TENDER_DEMO_PASSWORD", "123456")

# 账户名单从 accounts.json 读，不写死地址：换一套演示账户也不用改脚本。
_ACCS = json.loads((ROOT / "accounts.json").read_text(encoding="utf-8"))["accounts"]
_TENDERERS = [a["address"] for a in _ACCS if a.get("role") == "tenderer"]
_BIDDER_ADDR = [a["address"] for a in _ACCS if a.get("role") == "bidder"]
_COMMITTEE = [a["address"] for a in _ACCS if a.get("role") == "committee"]
if not _TENDERERS or len(_BIDDER_ADDR) < 3 or len(_COMMITTEE) < 2:
    raise SystemExit(
        "accounts.json 里至少要有 1 个招标方、3 个投标方、2 个监管委员，才能跑这份验收"
    )

TENDERER = _TENDERERS[0]
# 报价是演示输入，不是配置；三家依次 96 / 93.5 / 91，最低价应中标
BIDDERS = [(addr, price) for addr, price in zip(_BIDDER_ADDR, ["96", "93.5", "91"])]

BOND = "5"  # 预算 100 × 5%

_TOKENS: dict[str, str] = {}


def log(msg: str = "") -> None:
    print(msg, flush=True)


def commit_hash_of(price_eth: str, salt_hex: str, bidder: str, chain_id: int, tender: str) -> str:
    """与合约 commitHashOf 同一口径：keccak256(abi.encode(price, salt, bidder, chainId, tender))。

    页面里由浏览器算；验收脚本自己算一份，等价于"投标人本地生成"。
    """
    price = int(Decimal(str(price_eth)) * Decimal(10**18))
    data = abi_encode(
        ["uint256", "bytes32", "address", "uint256", "address"],
        [price, bytes.fromhex(salt_hex[2:]), bidder, chain_id, tender],
    )
    return "0x" + keccak(data).hex()


def doc_hash_of(text: str) -> str:
    """招标文件 / 补遗的哈希：页面先上传拿到 SHA-256，这里直接算。"""
    return "0x" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _token(address: str) -> str:
    """验收脚本也是普通客户端：先登录换票据，再拿票据调写接口。"""
    if address not in _TOKENS:
        body = json.dumps({"address": address, "password": PASSWORD}).encode()
        req = urllib.request.Request(BASE + "/api/auth/login", data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                _TOKENS[address] = json.loads(r.read().decode("utf-8"))["token"]
        except urllib.error.HTTPError as e:
            raise SystemExit(f"❌ 登录失败（{address}）：HTTP {e.code}") from None
    return _TOKENS[address]


def _request(method: str, path: str, body: dict | None, account: str | None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if account:
        req.add_header("Authorization", "Bearer " + _token(account))
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        payload = e.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(payload)
        except Exception:
            parsed = {"detail": payload}
        return e.code, parsed


def call(method: str, path: str, body: dict | None = None, account: str | None = None):
    status, payload = _request(method, path, body, account)
    if status >= 400:
        raise SystemExit(f"❌ {method} {path} -> HTTP {status}\n   {payload.get('detail')}")
    return payload


def expect_error(
    method: str, path: str, body: dict | None, account: str | None, code: str | None, label: str
) -> None:
    """反向用例：这一步必须被拒绝。code 给定时还要拒在预期的那个合约错误上。"""
    status, payload = _request(method, path, body, account)
    detail = payload.get("detail")
    got = detail.get("code") if isinstance(detail, dict) else None
    if status < 400:
        raise SystemExit(f"❌ {label}：本该被拒绝，却成功了")
    if code and got != code:
        raise SystemExit(f"❌ {label}：期望错误 {code}，实际 HTTP {status} / {detail}")
    log(f"  ✅ {label}（{status}{' ' + got if got else ''}）")


def check(label: str, ok: bool, extra: str = "") -> None:
    if not ok:
        raise SystemExit(f"❌ {label} {extra}")
    log(f"  ✅ {label} {extra}".rstrip())


def wait_index(target_head: int | None = None, timeout: float = 30.0) -> None:
    """等索引器追平链头。lag 必须是 0——留 1 块的空档会让紧接着的读请求读到旧值。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        h = call("GET", "/api/health")
        if target_head is None:
            if h["lag_blocks"] is not None and h["lag_blocks"] <= 0:
                return
        elif h["indexed_block"] is not None and h["indexed_block"] >= target_head:
            return
        time.sleep(0.5)
    raise SystemExit("❌ 索引器 30 秒内没追上链")


def wait_value(path: str, field: str, want, timeout: float = 15.0) -> dict:
    """等某个读接口的字段变成期望值（索引追平与交易上链之间有毫秒级竞态）。"""
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = call("GET", path)
        if last.get(field) == want:
            return last
        time.sleep(0.4)
    raise SystemExit(f"❌ {path} 的 {field} 15 秒内没变成 {want}（当前 {last and last.get(field)}）")


def wait_tender(address: str, timeout: float = 30.0) -> dict:
    """等索引器把这个项目投影出来，避免刚发完交易就读 404。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            return call("GET", f"/api/tender/{address}")
        except SystemExit:
            time.sleep(0.4)
    raise SystemExit(f"❌ 索引器 30 秒内没索引到项目 {address}")


def warp(seconds: int) -> None:
    call("POST", "/api/dev/warp", {"seconds": seconds}, TENDERER)


def multisig(action: str, **extra) -> dict:
    """一份完整的多签动作：甲提案（自动投自己）→ 乙确认 → 执行。

    这正是页面上的三次点击：提案、确认、执行。一个人做不完，
    所以"批资质""批撤销""裁决"都不再是单点权限。
    """
    body = {"action": action, **extra}
    p = call("POST", "/api/tx/multisig/propose", body, _COMMITTEE[0])
    pid = p["proposal_id"]
    c = call("POST", "/api/tx/multisig/confirm", {"id": pid}, _COMMITTEE[1])
    if not c["ready"]:
        raise SystemExit(f"❌ 提案 {pid} 确认后仍未达阈值：{c}")
    e = call("POST", "/api/tx/multisig/execute", {"id": pid}, _COMMITTEE[0])
    return {"proposal": pid, "execute": e}


def portfolio_of(address: str) -> dict:
    return call("GET", f"/api/account/{address}/portfolio")


def project_of(address: str, tender: str) -> dict:
    p = portfolio_of(address)
    return next(x for x in p["items"] if x["tender"].lower() == tender.lower())


def main() -> int:
    log("=" * 62)
    log("阶段 3 验收：三端界面背后的完整业务流（含 2026 安全改造）")
    log("=" * 62)

    h = call("GET", "/api/health")
    if not h.get("ok"):
        raise SystemExit("❌ 本地链或索引器没起来，先双击 2 号、4 号 bat")
    log(f"\n[准备] 链高 {h['chain_head']} / 已索引 {h['indexed_block']} / 延迟 {h['lag_blocks']} 块")

    # 页面可达性
    for path, needle in [
        ("/tenderer", "招标方控制台"),
        ("/bidder", "投标方门户"),
        ("/regulator", "监管视图"),
        ("/multisig", "多签委员会"),
    ]:
        with urllib.request.urlopen(BASE + path, timeout=10) as r:
            html = r.read().decode("utf-8")
        check(f"页面 {path} 可打开", needle in html)

    # ---------- 安全：写接口必须带票据 ----------
    log("\n[安全] 没有登录票据的写请求")
    expect_error("POST", "/api/tx/tender", {"title": "越权立项", "budget_eth": "1", "doc_hash": doc_hash_of("x")},
                 None, None, "无票据立项被拒绝")

    # ---------- S1 发布 ----------
    log("\n[S1] 招标方发布项目（招标文件哈希随立项上链）")
    doc_hash = doc_hash_of("智慧园区安防系统集成-招标文件-正本.pdf")
    r = call(
        "POST",
        "/api/tx/tender",
        {
            "title": "智慧园区安防系统集成",
            "budget_eth": "100",
            "commit_minutes": 2,
            "reveal_minutes": 2,
            "delivery_days": 30,
            "bond_bps": 500,
            "milestones": [3000, 4000, 3000],
            "require_registry": True,
            "doc_hash": doc_hash,
        },
        TENDERER,
    )
    tender = r["tender"]
    check("项目已上链", bool(tender), tender)
    check("投标保证金 5 ETH", r["bond_eth"] == BOND, r["bond_eth"])
    check("招标文件哈希已写进合约", r["doc_hash"] == doc_hash, r["doc_hash"][:18] + "…")
    log(f"     交易 {r['hash']} · gas {r['gas']}")

    wait_index()
    d = wait_tender(tender)
    check("索引到项目且状态为公告中", d["state"] == 1, d["state_label"])
    check("里程碑 3 期", len(d["milestones"]) == 3)

    log("\n[S1] 追加澄清补遗（逐条上链，只增不改）")
    ad = call(
        "POST",
        "/api/tx/addendum",
        {"tender": tender, "file_hash": doc_hash_of("澄清第 1 号：投标人须具备安防施工二级资质")},
        TENDERER,
    )
    check("补遗哈希上链", bool(ad["file_hash"]), ad["file_hash"][:18] + "…")
    d = wait_value(f"/api/tender/{tender}", "addenda_count", 1)
    check("补遗条数为 1", d.get("addenda_count") == 1, d.get("addenda_count"))

    # ---------- 资质状态机 ----------
    log("\n[资质] 三家提交备案申请 → 待审核 ≠ 可投标")
    for addr, _ in BIDDERS:
        reg = call("GET", f"/api/registry/{addr}")
        if reg["status"] == 0:
            call(
                "POST",
                "/api/tx/register",
                {"license_hash": doc_hash_of(f"营业执照-{addr}"), "level": 3, "expires_days": 365},
                addr,
            )
        elif reg["status"] >= 2:
            log(f"   · {addr[:8]} 资质已生效，跳过申请")
    wait_index()

    pending = [a for a, _ in BIDDERS if call("GET", f"/api/registry/{a}")["status"] == 1]
    for addr, _ in BIDDERS:
        reg = call("GET", f"/api/registry/{addr}")
        check(
            f"{addr[:8]} 未生效（{reg['status_label']}）" if addr in pending else f"{addr[:8]} 已是正常",
            reg["eligible"] is False if addr in pending else reg["eligible"] is True,
            reg["status_label"],
        )

    chain_id = int(call("GET", "/api/accounts")["chain_id"] or 31337)
    salts = {addr: "0x" + secrets.token_bytes(32).hex() for addr, _ in BIDDERS}
    hashes = {addr: commit_hash_of(price, salts[addr], addr, chain_id, tender) for addr, price in BIDDERS}

    # 待审核状态下投标必须被合约拒绝
    if pending:
        expect_error(
            "POST",
            "/api/tx/commit",
            {"tender": tender, "commit_hash": hashes[pending[0]]},
            pending[0],
            "NotEligible",
            "待审核资质投标被拒绝",
        )

    log("\n[资质] 监管多签 2/3 逐个批准")
    for addr in pending:
        ms = multisig("license_approve", bidder=addr)
        log(f"   · 提案 #{ms['proposal']} 已执行：{addr[:8]} 资质通过")
    wait_index()
    for addr, _ in BIDDERS:
        reg = call("GET", f"/api/registry/{addr}")
        check(f"{addr[:8]} 状态=正常且可投标", reg["status"] == 2 and reg["eligible"] is True, reg["status_label"])

    ms_state = call("GET", "/api/multisig", None, _COMMITTEE[0])  # 多签视图只对监管开放
    check("多签提案都在账上", len(ms_state["proposals"]) >= 3, f"{len(ms_state['proposals'])} 份")
    check("阈值 2/3", ms_state["threshold"] == 2 and len(ms_state["owners"]) == 3)
    check("待审核队列已清空", len(ms_state["pending_licenses"]) == 0)

    # ---------- S3 承诺 ----------
    log("\n[S3] 三家投标方提交密封承诺（只发哈希，报价与盐留在本地）")
    for addr, price in BIDDERS:
        c = call("POST", "/api/tx/commit", {"tender": tender, "commit_hash": hashes[addr]}, addr)
        check(f"{addr[:8]} 承诺 {price} ETH", c["bond_eth"] == BOND, f"哈希 {c['commit_hash'][:14]}…")

    # 同一家再承诺一次必须被拒
    expect_error(
        "POST",
        "/api/tx/commit",
        {"tender": tender, "commit_hash": hashes[BIDDERS[0][0]]},
        BIDDERS[0][0],
        "AlreadyCommitted",
        "同一家重复承诺被拒绝",
    )

    wait_index()
    d = call("GET", f"/api/tender/{tender}")
    check("链上参与家数 3", d["bonds"] and len(d["bonds"]) == 3, f"共 {len(d['bonds'])} 条保证金")

    # ---------- 拨钟 ----------
    log("\n[时钟] 跳过承诺期（2 分钟）")
    warp(140)
    d = call("GET", f"/api/tender/{tender}")
    check("状态自动推进到揭示中", d["state"] == 2, d["state_label"])

    log("\n[安全] 揭示期开始后招标方不能单方撤销")
    expect_error("POST", "/api/tx/cancel", {"tender": tender}, TENDERER, "WrongState", "单方撤销被拒绝")

    # ---------- S4 揭示 ----------
    log("\n[S4] 三家揭示报价（这时才把报价与盐交给链）")
    for addr, price in BIDDERS:
        rv = call(
            "POST",
            "/api/tx/reveal",
            {"tender": tender, "price_eth": price, "salt": salts[addr]},
            addr,
        )
        check(f"{addr[:8]} 揭示 {price} ETH", rv["revealed"] is True, f"报价 {rv['price_eth']}")

    wait_index()
    rv = call("GET", f"/api/tender/{tender}/reveals")
    check("有效揭示 3 家", rv["valid"] == 3)
    check("最低价 91 ETH", rv["items"][0]["price_eth"] == "91" and rv["items"][0]["rank"] == 1)

    log("\n[时钟] 跳过揭示期（2 分钟）")
    warp(140)

    # ---------- S5 定标 ----------
    log("\n[S5] 招标方开标定标")
    f = call("POST", "/api/tx/finalize", {"tender": tender}, TENDERER)
    check("未流标", f["failed"] is False)
    winner = BIDDERS[2][0]
    check("中标人是最低价 91 ETH 那家", (f["winner"] or "").lower() == winner.lower(), f["winner"])
    check("中标价 91 ETH", f["winning_price_eth"] == "91", f["winning_price_eth"])

    # ---------- S6 履约 ----------
    log("\n[S6] 存入项目款 91 ETH")
    fu = call("POST", "/api/tx/fund", {"tender": tender}, TENDERER)
    check("项目款进托管", fu["amount_eth"] == "91", fu["amount_eth"])

    wait_index()
    d = call("GET", f"/api/tender/{tender}")
    check("状态履约中", d["state"] == 4, d["state_label"])

    log("\n[S6] 三期交付：两期正常验收，一期招标方逾期由中标方自行提款")
    for i in range(3):
        if i == 1:
            hh = hashlib.sha256(f"交付物-第{i+1}期-v1.pdf".encode()).hexdigest()
            s = call(
                "POST",
                "/api/tx/submit_milestone",
                {"tender": tender, "id": i, "file_hash": hh, "file_name": f"交付物-第{i+1}期.pdf"},
                winner,
            )
        else:
            s = call(
                "POST",
                "/api/tx/submit_milestone",
                {"tender": tender, "id": i, "text": f"第 {i+1} 期验收说明：功能清单与测试报告已齐备。"},
                winner,
            )
        log(f"   · 第 {i+1} 期交付物已提交 {s['file_hash'][:18]}…")
        wait_index()

        if i == 0:
            a = call("POST", "/api/tx/accept_milestone", {"tender": tender, "id": i}, TENDERER)
            check(f"第 {i+1} 期正常验收放款", float(a["amount_eth"]) > 0, f"{a['amount_eth']} ETH")
            continue

        if i == 1:
            # 演示上限：验收窗口是 7 天，这里直接把时钟拨过去，模拟招标方拖着不验收
            log("   · 招标方 7 天不验收，把时钟拨到窗口之外")
            warp(7 * 86400 + 60)
            wait_index()
            item = project_of(winner, tender)
            check("中标方看到「逾期自行提款」入口", item.get("can_claim_overdue") is True)
            a = call("POST", "/api/tx/claim_overdue", {"tender": tender, "id": i}, winner)
            check(f"第 {i+1} 期逾期自行提款", float(a["amount_eth"]) > 0, f"{a['amount_eth']} ETH")
            continue

        a = call("POST", "/api/tx/accept_milestone", {"tender": tender, "id": i}, TENDERER)
        check(f"第 {i+1} 期正常验收放款", float(a["amount_eth"]) > 0, f"{a['amount_eth']} ETH")

    wait_index()
    d = call("GET", f"/api/tender/{tender}")
    check("项目已完成", d["state"] == 5, d["state_label"])
    check("累计放款 91 ETH", float(d["released_eth"]) == 91, d["released_eth"])

    # ---------- 保证金提取 ----------
    log("\n[资金] 中标方提取履约保证金")
    item = project_of(winner, tender)
    check("履约保证金 5 ETH 可提取", item["withdrawable_eth"] == BOND, item["withdrawable_eth"])
    w = call("POST", "/api/tx/withdraw", {"tender": tender}, winner)
    check("提取成功", w["amount_eth"] == BOND, w["amount_eth"])

    log("\n[资金] 两家落选方退还保证金")
    for addr, _ in BIDDERS[:2]:
        w = call("POST", "/api/tx/withdraw", {"tender": tender}, addr)
        check(f"{addr[:8]} 取回 {BOND} ETH", w["amount_eth"] == BOND)

    # ---------- 监管 ----------
    log("\n[监管] 账实核对")
    wait_index()
    ov = call("GET", "/api/overview")
    check("托管余额等于应付负债", ov["escrow_balanced"] is True,
          f"余额 {ov['escrow_held_eth']} / 负债 {ov['escrow_liabilities_eth']}")
    al = call("GET", "/api/alerts")
    log(f"   · 告警 {al['total']} 条" + (f"（{al['items'][0]['kind']}）" if al["total"] else ""))

    tl = call("GET", f"/api/tender/{tender}/timeline")
    check("时间线事件齐全", tl["count"] >= 20, f"{tl['count']} 条")

    tx = call("GET", f"/api/tx/{f['hash']}")
    check("交易详情能解码函数", bool(tx["input"]) and tx["input"]["function"] == "finalize",
          str(tx["input"] and tx["input"]["function"]))
    check("交易事件可读", bool(tx["events"]), f"{len(tx['events'])} 条")

    # ---------- 支线一：揭示期撤销需监管批准 ----------
    log("\n[支线] 撤销：补偿金 + 监管批准")
    r2 = call(
        "POST",
        "/api/tx/tender",
        {
            "title": "政务大厅自助终端运维（含撤销演示）",
            "budget_eth": "40",
            "commit_minutes": 2,
            "reveal_minutes": 2,
            "delivery_days": 30,
            "bond_bps": 500,
            "milestones": [5000, 5000],
            "require_registry": False,
            "doc_hash": doc_hash_of("政务大厅自助终端运维-招标文件.pdf"),
        },
        TENDERER,
    )
    t2 = r2["tender"]
    wait_index()
    wait_tender(t2)
    log(f"   · {t2} 已发布，保证金 2 ETH / 家")

    salts2 = {addr: "0x" + secrets.token_bytes(32).hex() for addr, _ in BIDDERS}
    hashes2 = {addr: commit_hash_of(price, salts2[addr], addr, chain_id, t2) for addr, price in BIDDERS}
    for addr, _ in BIDDERS:
        call("POST", "/api/tx/commit", {"tender": t2, "commit_hash": hashes2[addr]}, addr)
    warp(140)
    for addr, price in BIDDERS:
        call("POST", "/api/tx/reveal", {"tender": t2, "price_eth": price, "salt": salts2[addr]}, addr)
    wait_index()

    # 补偿金由合约算 requiredCompensation()，接口只负责补齐差额；
    # 「交不够就不许撤销」这条由合约的 InsufficientCompensation 兜底（已由 forge test 覆盖）。
    rc = call("POST", "/api/tx/request_cancel", {"tender": t2}, TENDERER)
    check("撤销申请已提交并自动补齐补偿金", rc["paid_eth"] == "6" and rc["required_eth"] == "6",
          f"交 {rc['paid_eth']} / 应缴 {rc['required_eth']} ETH")

    log("\n[撤销] 监管驳回：补偿金原路退回")
    ms = multisig("cancel_reject", tender=t2)
    log(f"   · 提案 #{ms['proposal']} 已执行：驳回撤销")
    wait_index()
    d = call("GET", f"/api/tender/{t2}")
    check("项目仍在揭示中", d["state"] == 2, d["state_label"])
    owner_pf = call("GET", f"/api/account/{TENDERER}/projects")
    item2 = next(x for x in owner_pf["items"] if x["address"].lower() == t2.lower())
    check("补偿金已退回招标方", item2["compensation_pool_eth"] == "0", item2["compensation_pool_eth"])

    log("\n[撤销] 再申请 → 监管批准：退保证金 + 发补偿")
    rc = call("POST", "/api/tx/request_cancel", {"tender": t2}, TENDERER)
    check("第二次撤销申请缴费", rc["paid_eth"] == "6", f"{rc['paid_eth']} ETH")
    ms = multisig("cancel_approve", tender=t2)
    log(f"   · 提案 #{ms['proposal']} 已执行：批准撤销")
    wait_index()
    d = call("GET", f"/api/tender/{t2}")
    check("项目已撤销", d["state"] == 7, d["state_label"])
    for addr, _ in BIDDERS:
        item3 = project_of(addr, t2)
        # 保证金 2 ETH 退回 + 等额补偿 2 ETH
        check(f"{addr[:8]} 得保证金+补偿 4 ETH", item3["withdrawable_eth"] == "4", item3["withdrawable_eth"])
        call("POST", "/api/tx/withdraw", {"tender": t2}, addr)

    # ---------- 支线二：定标后逾期不存项目款 → 解约 ----------
    log("\n[支线] 逾期未存项目款 → 任何人可解约，履约保证金退回中标方")
    r3 = call(
        "POST",
        "/api/tx/tender",
        {
            "title": "地下管廊监测系统（含逾期解约演示）",
            "budget_eth": "100",
            "commit_minutes": 2,
            "reveal_minutes": 2,
            "delivery_days": 30,
            "bond_bps": 500,
            "milestones": [5000, 5000],
            "require_registry": False,
            "doc_hash": doc_hash_of("地下管廊监测系统-招标文件.pdf"),
        },
        TENDERER,
    )
    t3 = r3["tender"]
    wait_index()
    wait_tender(t3)
    salts3 = {addr: "0x" + secrets.token_bytes(32).hex() for addr, _ in BIDDERS}
    hashes3 = {addr: commit_hash_of(price, salts3[addr], addr, chain_id, t3) for addr, price in BIDDERS}
    for addr, _ in BIDDERS:
        call("POST", "/api/tx/commit", {"tender": t3, "commit_hash": hashes3[addr]}, addr)
    warp(140)
    for addr, price in BIDDERS:
        call("POST", "/api/tx/reveal", {"tender": t3, "price_eth": price, "salt": salts3[addr]}, addr)
    warp(140)
    f3 = call("POST", "/api/tx/finalize", {"tender": t3}, TENDERER)
    check("已定标，等待存入项目款", f3["failed"] is False, (f3["winning_price_eth"] or "") + " ETH")
    winner3 = f3["winner"]

    log("   · 招标方 7 天不存项目款，把时钟拨到窗口之外")
    warp(7 * 86400 + 60)
    ab = call("POST", "/api/tx/abort_unfunded", {"tender": t3}, BIDDERS[0][0])
    check("任何人可解约", ab["bond_returned_eth"] == "5", ab["bond_returned_eth"])
    wait_index()
    d = call("GET", f"/api/tender/{t3}")
    check("项目已终止", d["state"] == 6, d["state_label"])
    item4 = project_of(winner3, t3)
    check("履约保证金退回中标方", item4["withdrawable_eth"] == "5", item4["withdrawable_eth"])
    call("POST", "/api/tx/withdraw", {"tender": t3}, winner3)

    # ---------- 留一条可投项目 ----------
    log("\n[演示] 再发一条公告中的项目，留给页面手动投标")
    r4 = call(
        "POST",
        "/api/tx/tender",
        {
            "title": "城市感知节点设备采购（二期）",
            "budget_eth": "60",
            "commit_minutes": 60,
            "reveal_minutes": 30,
            "delivery_days": 45,
            "bond_bps": 400,
            "milestones": [5000, 5000],
            "require_registry": False,
            "doc_hash": doc_hash_of("城市感知节点设备采购（二期）-招标文件.pdf"),
        },
        TENDERER,
    )
    wait_index()
    log(f"   · {r4['tender']} 已发布，承诺期 60 分钟")
    wait_tender(r4["tender"])

    log("\n" + "=" * 62)
    log("✅ 阶段 3 验收通过：发布 → 资质审核（多签）→ 承诺 → 揭示 → 定标 → 履约 → 放款 → 提取")
    log("   并覆盖：撤销需监管批准、逾期不存项目款解约、逾期不验收自行提款")
    log("=" * 62)
    log(f"已完成项目 {tender}")
    log(f"已撤销项目 {t2}")
    log(f"已解约项目 {t3}")
    log(f"公告中项目 {r4['tender']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

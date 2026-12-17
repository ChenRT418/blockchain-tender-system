"""阶段 2 验收脚本：造数据 + 验索引 + 验幂等。

做完的事
--------
1. 在本地链上创建一个招标项目，走完 S1~S7（12 笔真实交易）
2. 启动索引器子进程，等它把事件写进 SQLite，记录耗时（要求 ≤30 秒）
3. 杀掉索引器，重新启动，确认既不重复插入、也不漏块
4. 逐条比对：链上日志条数 == event_log 条数

用法
----
    python -m indexer.verify_stage2          # 全流程
    python -m indexer.verify_stage2 --seed   # 只造数据，不验索引
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from eth_abi import encode as abi_encode
from eth_account import Account
from eth_utils import keccak, to_checksum_address
from web3 import Web3
from web3.providers import HTTPProvider

from . import abi, db
from .config import ROOT, load

# Local anvil demo keys are read from environment variables.
KEYS = [os.environ[f"ANVIL_KEY_{i}"] for i in range(4)]

ETH = 10**18


def log(msg: str = "") -> None:
    print(msg, flush=True)


class Chain:
    def __init__(self, rpc: str, factory: str):
        self.w3 = Web3(HTTPProvider(rpc, request_kwargs={"timeout": 20}))
        if not self.w3.is_connected():
            raise SystemExit(f"连不上 {rpc}，先双击 2-启动本地链.bat")
        self.factory = self.w3.eth.contract(
            address=to_checksum_address(factory), abi=abi.load_abi("TenderFactory")
        )
        self.accounts = [Account.from_key(k) for k in KEYS]
        self.chain_id = self.w3.eth.chain_id
        self.sent = 0

    def send(self, fn, key_index: int, value: int = 0, label: str = ""):
        acct = self.accounts[key_index]
        tx = fn.build_transaction(
            {
                "from": acct.address,
                "value": value,
                "nonce": self.w3.eth.get_transaction_count(acct.address),
                # 立项要顺带部署一个 Escrow，实测 3.5M 左右，给足余量
                "gas": 6_000_000,
                "gasPrice": self.w3.eth.gas_price,
                "chainId": self.chain_id,
            }
        )
        signed = acct.sign_transaction(tx)
        h = self.w3.eth.send_raw_transaction(signed.raw_transaction)
        rc = self.w3.eth.wait_for_transaction_receipt(h)
        self.sent += 1
        tag = f" {label}" if label else ""
        log(f"  [{self.sent:>2}] {rc.status}  {h.hex()[:18]}…{tag}")
        if rc.status != 1:
            raise SystemExit(f"交易失败：{h.hex()}")
        return rc

    def warp(self, seconds: int) -> None:
        self.w3.provider.make_request("evm_increaseTime", [seconds])
        self.w3.provider.make_request("evm_mine", [])
        log(f"  ⏩ 链上时间 +{seconds}s，当前块 {self.w3.eth.block_number}")


def seed(chain: Chain) -> dict:
    """造一个完整的项目：立项 → 3 家承诺 → 揭示 → 定标 → 存钱 → 三期放款。"""
    # anvil 被 evm_increaseTime 推过之后，链上时间比系统时间快一截；
    # 直接拿最新块时间当基准，空闲一段时间后新块的时间戳会超出它。
    # 这里按"系统时间 + 链上偏移"估算下一块的时间。
    latest_ts = int(chain.w3.eth.get_block("latest")["timestamp"])
    skew = max(0, latest_ts - int(time.time()))
    now = int(time.time()) + skew
    title = "市级政务云平台一期"
    budget = int(1.5 * ETH)
    bond_bps = 500                     # 5% → 每家 0.075 ETH
    bids = [int(0.90 * ETH), int(0.85 * ETH), int(0.95 * ETH)]
    salts = [keccak(text=f"salt-{i}-{title}") for i in range(3)]

    log("\n[S1] 立项")
    cfg = (
        title, budget,
        now + 120, now + 600, now + 30 * 86400,
        bond_bps, [3000, 4000, 3000], False,
        keccak(text="tender-doc-main"),
    )
    rc = chain.send(chain.factory.functions.createTender(cfg), 0, label="createTender")
    tender_addr = None
    for lg in rc["logs"]:
        try:
            ev = chain.factory.events.TenderCreated().process_log(lg)
            tender_addr = ev["args"]["tender"]
            break
        except Exception:
            continue
    if not tender_addr:
        raise SystemExit("没从回执里解析出 TenderCreated")
    tender = chain.w3.eth.contract(address=tender_addr, abi=abi.load_abi("Tender"))
    bond = tender.functions.bidBondAmount().call()
    log(f"  项目地址 {tender_addr}   保证金/家 {bond / ETH:.4f} ETH")

    log("\n[S3] 三家密封承诺（只上链哈希）")
    for i in range(3):
        bidder = chain.accounts[i + 1].address
        h = keccak(
            abi_encode(
                ["uint256", "bytes32", "address", "uint256", "address"],
                [bids[i], salts[i], bidder, chain.chain_id, tender_addr],
            )
        )
        chain.send(tender.functions.commit(h), i + 1, value=bond, label=f"commit#{i + 1}")

    chain.warp(130)

    log("\n[S4] 三家揭示明文")
    for i in range(3):
        chain.send(tender.functions.reveal(bids[i], salts[i]), i + 1, label=f"reveal#{i + 1}")

    log("\n[S5] 开标定标")
    chain.warp(500)  # 越过 revealDeadline，否则 finalize 会 TooEarly
    chain.send(tender.functions.finalize(), 0, label="finalize")
    winner = tender.functions.winner().call()
    price = tender.functions.winningPrice().call()
    log(f"  中标 {winner}  价 {price / ETH:.4f} ETH")

    log("\n[S6] 存入项目款 + 三期交付验收")
    chain.send(tender.functions.fund(), 0, value=price, label="fund")
    winner_idx = next(i for i in range(1, 4) if chain.accounts[i].address == winner)
    for m in range(3):
        doc = keccak(text=f"deliverable-{m}-{title}")
        chain.send(tender.functions.submitMilestone(m, doc), winner_idx, label=f"submit#{m}")
        chain.send(tender.functions.acceptMilestone(m), 0, label=f"accept#{m}")

    log("\n[S7] 中标方提取履约保证金")
    escrow_addr = tender.functions.escrow().call()
    escrow = chain.w3.eth.contract(address=escrow_addr, abi=abi.load_abi("Escrow"))
    chain.send(escrow.functions.withdraw(), winner_idx, label="withdraw")

    return {"tender": tender_addr, "winner": winner, "price": price}


def chain_log_keys(chain: Chain, db_path: Path) -> list[tuple[str, int]]:
    """拉全链日志，按 (block, log_index) 排好，作为"标准答案"。

    被监控合约地址从验收用的那个库里读——注意是临时库，不是生产库。
    """
    conn = db.connect(db_path)
    db.init_schema(conn)
    addrs = [r["address"] for r in conn.execute("SELECT address FROM watched_contract")]
    if not addrs:
        return []
    logs = chain.w3.eth.get_logs(
        {"fromBlock": 0, "toBlock": chain.w3.eth.block_number, "address": addrs}
    )
    logs.sort(key=lambda l: (int(l["blockNumber"]), int(l["logIndex"])))
    return [
        (l["transactionHash"].hex().lower().replace("0x", ""), int(l["logIndex"]))
        for l in logs
    ]


def wait_index(db_path: Path, target_block: int, timeout: float = 30.0) -> float:
    """轮询数据库，直到索引追到 target_block，返回耗时秒数。"""
    conn = db.connect(db_path)
    db.init_schema(conn)
    t0 = time.time()
    last = -1
    while time.time() - t0 < timeout:
        cur = db.get_meta(conn, "cursor_block")
        row = conn.execute("SELECT MAX(block_number) AS b, COUNT(*) AS c FROM event_log").fetchone()
        if row["b"] is not None and int(row["b"]) >= target_block and cur is not None:
            if int(cur) >= target_block:
                return time.time() - t0
        if row["c"] != last:
            last = row["c"]
        time.sleep(0.4)
    raise SystemExit(f"等待 {timeout}s 索引仍未追到块 {target_block}（游标 {db.get_meta(conn, 'cursor_block')}）")


def start_indexer(db_path: Path | None = None) -> subprocess.Popen:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONIOENCODING"] = "utf-8"
    if db_path is not None:
        # 验收用临时库：让子进程索引器写它，绝不碰 data/tender.db
        env["TENDER_DB"] = str(db_path)
    return subprocess.Popen(
        [sys.executable, "-m", "indexer", "--quiet"],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def stop_indexer(proc: subprocess.Popen) -> str:
    proc.terminate()
    try:
        out, _ = proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
    return out or ""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", action="store_true", help="只造数据")
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument(
        "--db",
        default="",
        help="验收使用的索引库；默认是 data/_verify/stage2.db 这个临时库，绝不碰生产库 data/tender.db",
    )
    args = ap.parse_args(argv)

    cfg = load()
    if not cfg.factory:
        raise SystemExit(f"没有工厂地址：先跑 forge script script/Deploy.s.sol --rpc-url {cfg.rpc_url} --broadcast")
    chain = Chain(cfg.rpc_url, cfg.factory)

    # 临时库：验收只证明"索引逻辑对"，不该拿生产库做实验。
    # 以前这里直接 unlink 生产库，跑一次验收历史数据就全没了。
    # 每次一个新文件，跑完保留，想清理直接删 data/_verify 整个目录即可。
    db_path = Path(args.db) if args.db else (
        ROOT / "data" / "_verify" / f"stage2-{time.strftime('%Y%m%d-%H%M%S')}.db"
    )
    if not db_path.is_absolute():
        db_path = ROOT / db_path

    log("=" * 62)
    log(" 阶段 2 验收：索引器 + SQLite + 文件存证")
    log("=" * 62)
    log(f"RPC      {cfg.rpc_url}")
    log(f"工厂     {cfg.factory}")
    log(f"生产库   {cfg.db_path}   ← 本次验收不会动它")
    log(f"验收库   {db_path}")

    info = seed(chain)
    log(f"\n共发出 {chain.sent} 笔交易，链头 {chain.w3.eth.block_number}")

    if args.seed:
        log("\n只造数据，索引稍后手动跑：python -m indexer --once")
        return 0

    # ---- 第一次启动索引器 ----
    log("\n[验收 1] 实时同步：启动索引器 -> 等事件落库")
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass  # 删不掉就换个新文件：ensure 唯一，别让旧数据搅局
                db_path = db_path.with_name(f"{db_path.stem}-{int(time.time())}{db_path.suffix}")
                break

    proc = start_indexer(db_path)
    elapsed = wait_index(db_path, chain.w3.eth.block_number, args.timeout)
    log(f"  ✅ {elapsed:.1f}s 内追平链头（要求 ≤{args.timeout:.0f}s）")
    stop_indexer(proc)

    conn = db.connect(db_path)
    db.init_schema(conn)
    counts = db.table_counts(conn)
    chain_keys = chain_log_keys(chain, db_path)
    saved = counts["event_log"]
    log(f"  链上日志 {len(chain_keys)} 条 / 库内 event_log {saved} 条")
    if saved != len(chain_keys):
        raise SystemExit(f"❌ 漏事件：库内 {saved}，链上 {len(chain_keys)}")
    log("  ✅ 事件条数一致，无漏")

    # ---- 重启验证幂等 ----
    log("\n[验收 2] 重启幂等：杀掉索引器再启动，条数不能变")
    proc = start_indexer(db_path)
    time.sleep(3)
    stop_indexer(proc)
    conn2 = db.connect(db_path)
    db.init_schema(conn2)
    counts2 = db.table_counts(conn2)
    if counts2 != counts:
        diff = {k: (counts[k], counts2[k]) for k in counts if counts[k] != counts2[k]}
        raise SystemExit(f"❌ 重启后条数变了（重复插入）：{diff}")
    log("  ✅ 十张表行数完全一致，未重复插入")

    # ---- 时间线与链上顺序逐条比对 ----
    log("\n[验收 3] 时间线：库内顺序与链上日志顺序逐条一致")
    db_keys = [
        (r["tx_hash"].lower().replace("0x", ""), int(r["log_index"]))
        for r in conn2.execute(
            "SELECT tx_hash, log_index FROM event_log ORDER BY block_number, log_index"
        )
    ]
    if db_keys != chain_keys:
        for i, (a, b) in enumerate(zip(db_keys, chain_keys)):
            if a != b:
                raise SystemExit(f"❌ 第 {i} 条不一致：库内 {a}，链上 {b}")
        raise SystemExit(f"❌ 条数不同：库内 {len(db_keys)}，链上 {len(chain_keys)}")
    log(f"  ✅ {len(db_keys)} 条事件与链上顺序完全一致")

    # ---- 业务表校验 ----
    log("\n[验收 4] 业务表投影")
    ta = info["tender"]
    t = conn2.execute("SELECT * FROM tender WHERE address=?", (ta,)).fetchone()
    q = lambda sql, *p: conn2.execute(sql, p).fetchone()["c"]  # noqa: E731
    bond_state = conn2.execute(
        "SELECT state FROM bond WHERE tender=? AND bidder=?", (ta, info["winner"])
    ).fetchone()
    checks = [
        ("项目状态 = 5 已完成", t["state"] == 5),
        ("中标人与链上一致", t["winner"].lower() == info["winner"].lower()),
        ("中标价与链上一致", int(t["winning_price"]) == info["price"]),
        ("承诺 3 家", q("SELECT COUNT(*) c FROM commitment WHERE tender=?", ta) == 3),
        ("揭示 3 条且全部成功", q("SELECT COUNT(*) c FROM reveal WHERE tender=? AND ok=1", ta) == 3),
        ("里程碑 3 期全部验收", q("SELECT COUNT(*) c FROM milestone WHERE tender=? AND status='accepted'", ta) == 3),
        ("放款流水 3 笔", q("SELECT COUNT(*) c FROM payment WHERE tender=? AND kind='milestone'", ta) == 3),
        ("履约保证金已退还", bond_state is not None and bond_state["state"] == "refunded"),
    ]
    for name, ok in checks:
        log(f"  {'✅' if ok else '❌'} {name}")
    if not all(ok for _, ok in checks):
        raise SystemExit("❌ 业务投影有误")

    log("\n" + "=" * 62)
    log(f" 全部通过：{saved} 条事件，{elapsed:.1f}s 追平，重启零重复")
    log(f" 验收库 {db_path}（生产库 data/tender.db 全程未动，验收库可随时手动删除）")
    log("=" * 62)
    return 0


if __name__ == "__main__":
    sys.exit(main())

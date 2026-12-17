"""事件索引器：把链上日志变成可查询的 SQLite 表。

设计三原则
----------
1. 幂等：event_log 以 (tx_hash, log_index) 唯一，重放同一条日志不会重复插入；
   业务表的写入都带 ON CONFLICT，重复执行结果一致。
2. 可恢复：游标存 sync_state 表，进程被杀掉后从上次位置继续，不丢块。
3. 可重建：本库只是链上数据的投影，删掉重跑能从创世块复原全部状态。

运行
----
    python -m indexer            # 常驻，每秒轮询一次
    python -m indexer --once     # 同步到链头就退出（验收脚本用这个）
    python -m indexer --status   # 看当前游标与各表行数
    python -m indexer --rebuild  # 删库重建（慎用，会清空本地索引）
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from eth_utils import to_checksum_address
from web3 import Web3
from web3.providers import HTTPProvider

from . import abi, db
from .config import Config, load

ABI_OF_KIND = {
    "factory": "TenderFactory",
    "tender": "Tender",
    "escrow": "Escrow",
    "registry": "BidderRegistry",
    "dispute": "Dispute",
    "multisig": "Multisig",
}

ZERO = "0x0000000000000000000000000000000000000000"


def hx(value) -> str:
    """HexBytes / str / bytes -> 0x 小写十六进制。"""
    if isinstance(value, str):
        s = value
    else:
        s = value.hex()
    s = s[2:] if s.startswith("0x") else s
    return "0x" + s.lower()


def addr(value: str) -> str:
    return to_checksum_address(value)


class Indexer:
    def __init__(self, cfg: Config, verbose: bool = True):
        self.cfg = cfg
        self.verbose = verbose
        self.w3 = Web3(HTTPProvider(cfg.rpc_url, request_kwargs={"timeout": 20}))
        if not self.w3.is_connected():
            raise SystemExit(
                f"连不上节点 {cfg.rpc_url}\n先双击 2-启动本地链.bat，再启动索引器。"
            )
        self.conn = db.connect(cfg.db_path)
        db.init_schema(self.conn)
        self.topics = abi.build_topic_table()
        self._contracts: dict[tuple[str, str], object] = {}
        self._escrow_to_tender: dict[str, str] = {}
        self._block_time: dict[int, int] = {}
        self._log(f"已连接 {cfg.rpc_url}  chainId={self.w3.eth.chain_id}")
        self._bootstrap()

    # ---------- 基础设施 ----------

    def _log(self, msg: str) -> None:
        if self.verbose:
            print(msg, flush=True)

    def contract(self, address: str, kind: str):
        key = (address.lower(), kind)
        if key not in self._contracts:
            self._contracts[key] = self.w3.eth.contract(
                address=addr(address), abi=abi.load_abi(ABI_OF_KIND[kind])
            )
        return self._contracts[key]

    def _bootstrap(self) -> None:
        """登记根合约地址；把库里已存在的子合约重新纳入订阅。"""
        rows = list(self.conn.execute("SELECT address, kind FROM watched_contract"))
        watched = {r["address"].lower(): r["kind"] for r in rows}

        for address, kind in (
            (self.cfg.factory, "factory"),
            (self.cfg.registry, "registry"),
            (self.cfg.dispute, "dispute"),
            (self.cfg.multisig, "multisig"),
        ):
            if not address:
                continue
            key = address.lower()
            if key not in watched:
                self.conn.execute(
                    "INSERT OR IGNORE INTO watched_contract(address, kind, added_block) VALUES(?,?,?)",
                    (addr(address), kind, 0),
                )
                watched[key] = kind

        for r in self.conn.execute(
            "SELECT address, escrow FROM tender WHERE escrow IS NOT NULL AND escrow <> ''"
        ):
            self._escrow_to_tender[r["escrow"].lower()] = r["address"]
            if r["escrow"].lower() not in watched:
                self.conn.execute(
                    "INSERT OR IGNORE INTO watched_contract(address, kind, added_block) VALUES(?,?,?)",
                    (addr(r["escrow"]), "escrow", 0),
                )
                watched[r["escrow"].lower()] = "escrow"

        if self.cfg.factory and len(watched) <= 1:
            self._log("[warn] 只看到工厂地址，说明还没建过项目（或 config.json 指错了）")

    def _watch(self, address: str, kind: str, block: int) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO watched_contract(address, kind, added_block) VALUES(?,?,?)",
            (addr(address), kind, block),
        )

    def _watched(self) -> list[str]:
        return [
            r["address"]
            for r in self.conn.execute("SELECT address FROM watched_contract ORDER BY address")
        ]

    def _time_of(self, block_number: int) -> int | None:
        if block_number in self._block_time:
            return self._block_time[block_number]
        try:
            blk = self.w3.eth.get_block(block_number)
            ts = int(blk["timestamp"])
        except Exception:
            ts = None
        self._block_time[block_number] = ts
        return ts

    # ---------- 主循环 ----------

    def cursor(self) -> int:
        raw = db.get_meta(self.conn, "cursor_block")
        # 首次运行从 start_block 前一块开始，保证 start_block 本身被扫到
        return int(raw) if raw is not None else int(self.cfg.start_block) - 1

    def set_cursor(self, block: int) -> None:
        db.set_meta(self.conn, "cursor_block", str(block))

    def sync_once(self) -> int:
        head = int(self.w3.eth.block_number)
        target = head - self.cfg.confirmations
        frm = self.cursor() + 1
        if frm > target:
            return 0

        processed = 0
        while frm <= target:
            to = min(frm + self.cfg.batch_size - 1, target)
            before = len(self._watched())
            processed += self._sync_range(frm, to)
            after = len(self._watched())
            if after != before:
                # 这一段里工厂造出了新合约，本段的 get_logs 只订阅了旧地址，
                # 新合约在同一个 chunk 里的日志会漏。把游标退回段首重扫一遍。
                # 重扫是安全的：event_log 有唯一键，业务写入全部幂等。
                self.set_cursor(frm - 1)
                continue
            self.set_cursor(to)
            frm = to + 1
        return processed

    def _sync_range(self, frm: int, to: int) -> int:
        addresses = self._watched()
        if not addresses:
            return 0
        logs = self.w3.eth.get_logs(
            {"fromBlock": frm, "toBlock": to, "address": addresses}
        )
        logs = sorted(logs, key=lambda x: (int(x["blockNumber"]), int(x["logIndex"])))
        ok = 0
        for log in logs:
            if self._handle(log):
                ok += 1
        return ok

    # ---------- 单条日志 ----------

    def _handle(self, log) -> bool:
        topics = log["topics"]
        if not topics:
            return False
        topic0 = hx(topics[0])
        meta = self.topics.get(topic0)
        if meta is None:
            return False

        abi_name, event_name, entry = meta
        address = addr(log["address"])
        kind = next(
            (k for k, v in ABI_OF_KIND.items() if v == abi_name), "unknown"
        )

        try:
            parsed = self.contract(address, kind).events[event_name]().process_log(log)
            args = {k: _plain(v) for k, v in dict(parsed["args"]).items()}
        except Exception as exc:
            self._log(f"[warn] 解码失败 {event_name} {hx(log['transactionHash'])}: {exc}")
            return False

        block_number = int(log["blockNumber"])
        log_index = int(log["logIndex"])
        tx_hash = hx(log["transactionHash"])
        block_time = self._time_of(block_number)

        self.conn.execute("BEGIN")
        try:
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO event_log"
                "(contract, contract_kind, event, block_number, log_index, tx_hash, block_time, args_json)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (
                    address, kind, event_name, block_number, log_index,
                    tx_hash, block_time, json.dumps(args, ensure_ascii=False, default=str),
                ),
            )
            if cur.rowcount == 0:
                self.conn.execute("COMMIT")
                return False  # 已经处理过，幂等跳过

            self._project(kind, event_name, args, address, block_number, log_index, tx_hash, block_time)
            self.conn.execute("COMMIT")
            return True
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    # ---------- 投影到业务表 ----------

    def _project(self, kind, event, a, address, block_number, log_index, tx_hash, block_time):
        handler = getattr(self, f"_p_{event}", None)
        if handler is not None:
            handler(a, address, block_number, log_index, tx_hash, block_time)

    # --- 工厂 ---

    def _p_TenderCreated(self, a, address, block_number, log_index, tx_hash, block_time):
        tender = addr(a["tender"])
        tenderer = addr(a["tenderer"])

        bid_bond = "0"
        milestone_count = 0
        escrow_addr = None
        doc_hash = None
        bps_list: list[int] = []
        delivery = 0
        try:
            c = self.contract(tender, "tender")
            bid_bond = str(c.functions.bidBondAmount().call())
            milestone_count = int(c.functions.milestoneCount().call())
            escrow_addr = addr(c.functions.escrow().call())
            delivery = int(c.functions.deliveryDeadline().call())
            doc_hash = hx(c.functions.docHash().call())
            for i in range(milestone_count):
                bps_list.append(int(c.functions.milestones(i).call()[0]))
        except Exception as exc:
            self._log(f"[warn] 读取项目 {tender} 参数失败：{exc}")

        self.conn.execute(
            "INSERT INTO tender(address, tenderer, title, budget, commit_deadline, reveal_deadline,"
            " delivery_deadline, bid_bond, milestone_count, escrow, state, doc_hash, created_block, created_tx)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,1,?,?,?)"
            " ON CONFLICT(address) DO UPDATE SET"
            "   title=excluded.title, budget=excluded.budget, bid_bond=excluded.bid_bond,"
            "   milestone_count=excluded.milestone_count, escrow=excluded.escrow,"
            "   doc_hash=excluded.doc_hash",
            (
                tender, tenderer, a.get("title"), str(a["budget"]),
                int(a["commitDeadline"]), int(a["revealDeadline"]), delivery,
                bid_bond, milestone_count, escrow_addr, doc_hash, block_number, tx_hash,
            ),
        )
        self._touch_party(tenderer, "tenderer", block_number, tx_hash)
        self._watch(tender, "tender", block_number)

        if escrow_addr:
            self.conn.execute("UPDATE tender SET escrow=? WHERE address=?", (escrow_addr, tender))
            self._watch(escrow_addr, "escrow", block_number)
            self._escrow_to_tender[escrow_addr.lower()] = tender

        self.conn.execute(
            "INSERT OR IGNORE INTO lot(tender, lot_no, name, budget) VALUES(?,1,?,?)",
            (tender, a.get("title"), str(a["budget"])),
        )
        for i in range(milestone_count):
            self.conn.execute(
                "INSERT OR IGNORE INTO milestone(tender, id, bps, status) VALUES(?,?,?,'pending')",
                (tender, i, bps_list[i] if i < len(bps_list) else 0),
            )

    # --- 承诺 ---

    def _p_Committed(self, a, address, block_number, log_index, tx_hash, block_time):
        tender = addr(a["tender"])
        bidder = addr(a["bidder"])
        row = self.conn.execute(
            "SELECT bid_bond FROM tender WHERE address=?", (tender,)
        ).fetchone()
        bond = row["bid_bond"] if row else "0"

        self.conn.execute(
            "INSERT INTO commitment(tender, bidder, commitment_hash, bond_amount,"
            " block_number, log_index, tx_hash, block_time) VALUES(?,?,?,?,?,?,?,?)"
            " ON CONFLICT(tender, bidder) DO UPDATE SET"
            "   commitment_hash=excluded.commitment_hash, bond_amount=excluded.bond_amount",
            (tender, bidder, hx(a["commitment"]), bond, block_number, log_index, tx_hash, block_time),
        )
        self._touch_party(bidder, "bidder", block_number, tx_hash)

    # --- 揭示 ---

    def _p_Revealed(self, a, address, block_number, log_index, tx_hash, block_time):
        tender = addr(a["tender"])
        bidder = addr(a["bidder"])
        ok = bool(a["ok"])
        price = int(a["price"]) if ok else None

        order_no = None
        fail_count = 0
        if ok:
            row = self.conn.execute(
                "SELECT valid_reveals FROM tender WHERE address=?", (tender,)
            ).fetchone()
            order_no = (int(row["valid_reveals"]) if row else 0) + 1
            self.conn.execute(
                "UPDATE tender SET valid_reveals=? WHERE address=?", (order_no, tender)
            )
        else:
            prev = self.conn.execute(
                "SELECT COUNT(*) AS c FROM reveal WHERE tender=? AND bidder=? AND ok=0",
                (tender, bidder),
            ).fetchone()
            fail_count = int(prev["c"]) + 1

        self.conn.execute(
            "INSERT INTO reveal(tender, bidder, price, ok, order_no, fail_count,"
            " block_number, log_index, tx_hash, block_time) VALUES(?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(tx_hash, log_index) DO NOTHING",
            (
                tender, bidder, str(price) if price is not None else None,
                1 if ok else 0, order_no, fail_count, block_number, log_index, tx_hash, block_time,
            ),
        )

    # --- 定标 ---

    def _p_Finalized(self, a, address, block_number, log_index, tx_hash, block_time):
        tender = addr(a["tender"])
        failed = bool(a["failed"])
        if failed:
            self.conn.execute(
                "UPDATE tender SET state=6, valid_reveals=?, winner=NULL, winning_price=NULL"
                " WHERE address=?",
                (int(a["validCount"]), tender),
            )
            return
        winner = addr(a["winner"])
        # fund 的最后期限不在事件里，直接问合约
        fund_deadline = 0
        try:
            fund_deadline = int(self.contract(tender, "tender").functions.fundDeadline().call())
        except Exception:
            pass
        self.conn.execute(
            "UPDATE tender SET state=3, winner=?, winning_price=?, valid_reveals=?, fund_deadline=?"
            " WHERE address=?",
            (winner, str(a["price"]), int(a["validCount"]), fund_deadline, tender),
        )
        self._touch_party(winner, "bidder", block_number, tx_hash)

    # --- 履约 ---

    def _p_Funded(self, a, address, block_number, log_index, tx_hash, block_time):
        tender = addr(a["tender"])
        self.conn.execute("UPDATE tender SET state=4 WHERE address=?", (tender,))

    def _p_MilestoneSubmitted(self, a, address, block_number, log_index, tx_hash, block_time):
        tender = addr(a["tender"])
        mid = int(a["id"])
        file_hash = hx(a["fileHash"])
        self.conn.execute(
            "INSERT INTO milestone(tender, id, file_hash, submitted_block, submitted_tx,"
            " submitted_at, status)"
            " VALUES(?,?,?,?,?,?,'submitted')"
            " ON CONFLICT(tender, id) DO UPDATE SET"
            "   file_hash=excluded.file_hash, submitted_block=excluded.submitted_block,"
            "   submitted_tx=excluded.submitted_tx, submitted_at=excluded.submitted_at,"
            "   status=CASE WHEN milestone.status='accepted' THEN 'accepted' ELSE 'submitted' END",
            (tender, mid, file_hash, block_number, tx_hash, block_time),
        )
        self.conn.execute(
            "INSERT INTO acceptance(tender, milestone_id, file_hash, accepted_block)"
            " VALUES(?,?,?,NULL) ON CONFLICT(tender, milestone_id) DO UPDATE SET"
            " file_hash=excluded.file_hash",
            (tender, mid, file_hash),
        )

    def _p_MilestoneReleased(self, a, address, block_number, log_index, tx_hash, block_time):
        # 只有 Tender 侧的事件带 id；Escrow 侧同名事件跳过，避免重复记账
        if "id" not in a:
            return
        tender = addr(a["tender"])
        mid = int(a["id"])
        amount = int(a["amount"])
        self.conn.execute(
            "UPDATE milestone SET status='accepted', released_block=?, released_tx=?, amount=?"
            " WHERE tender=? AND id=?",
            (block_number, tx_hash, str(amount), tender, mid),
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO payment(tender, milestone_id, payee, amount, kind,"
            " block_number, log_index, tx_hash, block_time) VALUES(?,?,?,?,'milestone',?,?,?,?)",
            (tender, mid, self._winner_of(tender), str(amount), block_number, log_index, tx_hash, block_time),
        )
        row = self.conn.execute(
            "SELECT released_amount FROM tender WHERE address=?", (tender,)
        ).fetchone()
        total = (int(row["released_amount"]) if row else 0) + amount
        self.conn.execute(
            "UPDATE tender SET released_amount=? WHERE address=?", (str(total), tender)
        )
        self.conn.execute(
            "UPDATE acceptance SET accepted_block=?, accepted_tx=? WHERE tender=? AND milestone_id=?",
            (block_number, tx_hash, tender, mid),
        )
        # 合约在最后一期验收后把 state 置为 COMPLETED，但没发事件（状态迁移不发日志），
        # 所以索引器要自己判断"这是不是最后一期"。
        row = self.conn.execute(
            "SELECT milestone_count FROM tender WHERE address=?", (tender,)
        ).fetchone()
        if row and mid == int(row["milestone_count"]) - 1:
            self.conn.execute("UPDATE tender SET state=5 WHERE address=?", (tender,))

    def _p_PerformanceSlashed(self, a, address, block_number, log_index, tx_hash, block_time):
        # 只改状态。资金流水由 Escrow 的 BondSlashed 事件写，避免同一笔罚没记两次
        tender = addr(a["tender"])
        self.conn.execute("UPDATE tender SET state=6 WHERE address=?", (tender,))

    def _p_Cancelled(self, a, address, block_number, log_index, tx_hash, block_time):
        tender = addr(a["tender"])
        self.conn.execute("UPDATE tender SET state=7 WHERE address=?", (tender,))

    # --- 招标文件存证与撤销 ---

    def _p_AddendumAdded(self, a, address, block_number, log_index, tx_hash, block_time):
        """澄清补遗：一条一条上链，只增不改。补遗条数按事件自带的序号直接对齐。"""
        tender = addr(a["tender"])
        self.conn.execute(
            "UPDATE tender SET addenda_count=? WHERE address=?", (int(a["id"]) + 1, tender)
        )

    def _p_CancelRequested(self, a, address, block_number, log_index, tx_hash, block_time):
        tender = addr(a["tender"])
        self.conn.execute(
            "UPDATE tender SET cancel_requested=1, compensation_pool=? WHERE address=?",
            (str(a["pool"]), tender),
        )

    def _p_CancelApproved(self, a, address, block_number, log_index, tx_hash, block_time):
        tender = addr(a["tender"])
        self.conn.execute(
            "UPDATE tender SET state=7, cancel_requested=0, compensation_pool='0' WHERE address=?",
            (tender,),
        )

    def _p_CancelRejected(self, a, address, block_number, log_index, tx_hash, block_time):
        tender = addr(a["tender"])
        self.conn.execute(
            "UPDATE tender SET cancel_requested=0, compensation_pool='0' WHERE address=?",
            (tender,),
        )

    def _p_Unfunded(self, a, address, block_number, log_index, tx_hash, block_time):
        """招标方逾期不存项目款 → 解约。合约里与「流标」共用 FAILED，
        但业务上是两回事（一个没选出中标人，一个选出来了却没给钱），
        所以额外记一个 aborted 标记，页面上显示成「已解约」。"""
        tender = addr(a["tender"])
        self.conn.execute("UPDATE tender SET state=6, aborted=1 WHERE address=?", (tender,))

    # --- 托管 ---

    def _p_BidBondDeposited(self, a, address, block_number, log_index, tx_hash, block_time):
        tender = self._escrow_to_tender.get(address.lower())
        if not tender:
            return
        bidder = addr(a["bidder"])
        self.conn.execute(
            "INSERT INTO bond(tender, bidder, amount, state, updated_block, updated_tx)"
            " VALUES(?,?,?,'locked',?,?)"
            " ON CONFLICT(tender, bidder) DO UPDATE SET amount=excluded.amount,"
            "   updated_block=excluded.updated_block, updated_tx=excluded.updated_tx",
            (tender, bidder, str(a["amount"]), block_number, tx_hash),
        )

    def _p_ConvertedToPerformanceBond(self, a, address, block_number, log_index, tx_hash, block_time):
        tender = self._escrow_to_tender.get(address.lower())
        if not tender:
            return
        self.conn.execute(
            "UPDATE bond SET state='converted', updated_block=?, updated_tx=? WHERE tender=? AND bidder=?",
            (block_number, tx_hash, tender, addr(a["bidder"])),
        )

    def _p_BondRefunded(self, a, address, block_number, log_index, tx_hash, block_time):
        tender = self._escrow_to_tender.get(address.lower())
        if not tender:
            return
        payee = addr(a["to"])
        amount = int(a["amount"])
        row = self.conn.execute(
            "SELECT withdrawable FROM bond WHERE tender=? AND bidder=?", (tender, payee)
        ).fetchone()
        newv = (int(row["withdrawable"]) if row else 0) + amount
        self.conn.execute(
            "UPDATE bond SET state='refunded', updated_block=?, updated_tx=?, withdrawable=?"
            " WHERE tender=? AND bidder=?",
            (block_number, tx_hash, str(newv), tender, payee),
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO payment(tender, milestone_id, payee, amount, kind,"
            " block_number, log_index, tx_hash, block_time) VALUES(?,NULL,?,?,'bond_refund',?,?,?,?)",
            (tender, payee, str(amount), block_number, log_index, tx_hash, block_time),
        )

    def _p_BondSlashed(self, a, address, block_number, log_index, tx_hash, block_time):
        tender = self._escrow_to_tender.get(address.lower())
        if not tender:
            return
        who = addr(a["from"])
        to = addr(a["to"])
        amount = int(a["amount"])
        row = self.conn.execute(
            "SELECT state, withdrawable FROM bond WHERE tender=? AND bidder=?", (tender, who)
        ).fetchone()
        kind = "performance_slash" if row and row["state"] == "converted" else "bond_slash"
        newv = (int(row["withdrawable"]) if row else 0) + amount
        self.conn.execute(
            "UPDATE bond SET state='slashed', updated_block=?, updated_tx=?, withdrawable=?"
            " WHERE tender=? AND bidder=?",
            (block_number, tx_hash, str(newv), tender, who),
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO payment(tender, milestone_id, payee, amount, kind,"
            " block_number, log_index, tx_hash, block_time) VALUES(?,NULL,?,?,?,?,?,?,?)",
            (tender, to, str(amount), kind, block_number, log_index, tx_hash, block_time),
        )

    def _p_Withdrawn(self, a, address, block_number, log_index, tx_hash, block_time):
        tender = self._escrow_to_tender.get(address.lower())
        if not tender:
            return
        payee = addr(a["to"])
        self.conn.execute(
            "UPDATE bond SET withdrawn=1 WHERE tender=? AND bidder=?", (tender, payee)
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO payment(tender, milestone_id, payee, amount, kind,"
            " block_number, log_index, tx_hash, block_time) VALUES(?,NULL,?,?,'withdraw',?,?,?,?)",
            (tender, payee, str(a["amount"]), block_number, log_index, tx_hash, block_time),
        )

    # --- 撤销补偿金（揭示期撤销专用）---

    def _comp_pool(self, tender: str, delta: int) -> None:
        row = self.conn.execute(
            "SELECT compensation_pool FROM tender WHERE address=?", (tender,)
        ).fetchone()
        pool = max(0, int(row["compensation_pool"] or 0) + delta) if row else max(0, delta)
        self.conn.execute(
            "UPDATE tender SET compensation_pool=? WHERE address=?", (str(pool), tender)
        )

    def _p_CompensationDeposited(self, a, address, block_number, log_index, tx_hash, block_time):
        tender = self._escrow_to_tender.get(address.lower())
        if not tender:
            return
        self._comp_pool(tender, int(a["amount"]))
        self.conn.execute(
            "INSERT OR IGNORE INTO payment(tender, milestone_id, payee, amount, kind,"
            " block_number, log_index, tx_hash, block_time) VALUES(?,NULL,?,?,'compensation',?,?,?,?)",
            (tender, self._tenderer_of(tender), str(a["amount"]), block_number, log_index, tx_hash, block_time),
        )

    def _p_CompensationPaid(self, a, address, block_number, log_index, tx_hash, block_time):
        """补偿金发给已揭示的投标人：进他的可提取余额，和保证金退款同一条流水口径。"""
        tender = self._escrow_to_tender.get(address.lower())
        if not tender:
            return
        to = addr(a["to"])
        amount = int(a["amount"])
        self._comp_pool(tender, -amount)
        self.conn.execute(
            "UPDATE bond SET withdrawable=CAST(CAST(withdrawable AS INTEGER) + ? AS TEXT)"
            " WHERE tender=? AND bidder=?",
            (amount, tender, to),
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO payment(tender, milestone_id, payee, amount, kind,"
            " block_number, log_index, tx_hash, block_time) VALUES(?,NULL,?,?,'compensation',?,?,?,?)",
            (tender, to, str(amount), block_number, log_index, tx_hash, block_time),
        )

    def _p_CompensationRefunded(self, a, address, block_number, log_index, tx_hash, block_time):
        """撤销被驳回或招标方多交：补偿池退回招标方可提取余额。"""
        tender = self._escrow_to_tender.get(address.lower())
        if not tender:
            return
        to = addr(a["to"])
        amount = int(a["amount"])
        self._comp_pool(tender, -amount)
        self.conn.execute(
            "INSERT OR IGNORE INTO payment(tender, milestone_id, payee, amount, kind,"
            " block_number, log_index, tx_hash, block_time) VALUES(?,NULL,?,?,'compensation_refund',?,?,?,?)",
            (tender, to, str(amount), block_number, log_index, tx_hash, block_time),
        )

    # --- 资质：链下审核 + 链上状态机 ---
    # 状态号与 BidderRegistry.Status 同号：0 未申请 1 待审核 2 正常 3 暂停 4 注销

    def _p_Applied(self, a, address, block_number, log_index, tx_hash, block_time):
        bidder = addr(a["bidder"])
        self._touch_party(bidder, "bidder", block_number, tx_hash)
        self.conn.execute(
            "UPDATE party SET registry_status=1, license_hash=?, license_level=?, applied_at=?"
            " WHERE address=?",
            (hx(a["licenseHash"]), int(a["level"]), block_time, bidder),
        )

    def _p_Approved(self, a, address, block_number, log_index, tx_hash, block_time):
        bidder = addr(a["bidder"])
        self._touch_party(bidder, "bidder", block_number, tx_hash)
        self.conn.execute(
            "UPDATE party SET registry_status=2, license_level=?, reviewed_at=? WHERE address=?",
            (int(a["level"]), block_time, bidder),
        )

    def _p_Rejected(self, a, address, block_number, log_index, tx_hash, block_time):
        """驳回后退回「未申请」，企业可以补材料重新申请，所以状态归 0 而不是注销。"""
        bidder = addr(a["bidder"])
        self._touch_party(bidder, "bidder", block_number, tx_hash)
        self.conn.execute(
            "UPDATE party SET registry_status=0, reviewed_at=? WHERE address=?",
            (block_time, bidder),
        )

    def _p_StatusChanged(self, a, address, block_number, log_index, tx_hash, block_time):
        bidder = addr(a["bidder"])
        self._touch_party(bidder, "bidder", block_number, tx_hash)
        self.conn.execute(
            "UPDATE party SET registry_status=?, reviewed_at=? WHERE address=?",
            (int(a["to"]), block_time, bidder),
        )

    # --- 多签：每一次「批准资质 / 批准撤销 / 裁决」背后的提案与确认 ---

    def _ms(self, address: str) -> str:
        return addr(address)

    def _p_ProposalCreated(self, a, address, block_number, log_index, tx_hash, block_time):
        ms = self._ms(address)
        pid = int(a["id"])
        threshold = None
        try:
            threshold = int(self.contract(ms, "multisig").functions.threshold().call())
        except Exception:
            pass
        self.conn.execute(
            "INSERT INTO proposal(multisig, id, proposer, target, note, confirmations,"
            " threshold, executed, created_block, created_tx, created_at)"
            " VALUES(?,?,?,?,?,1,?,0,?,?,?)"
            " ON CONFLICT(multisig, id) DO UPDATE SET"
            "   target=excluded.target, note=excluded.note, threshold=excluded.threshold",
            (ms, pid, addr(a["proposer"]), addr(a["to"]), a.get("note"),
             threshold, block_number, tx_hash, block_time),
        )
        # 提案人提交即自动投自己一票
        self.conn.execute(
            "INSERT OR IGNORE INTO proposal_sign(multisig, id, owner, block_number, tx_hash)"
            " VALUES(?,?,?,?,?)",
            (ms, pid, addr(a["proposer"]), block_number, tx_hash),
        )
        self._touch_party(addr(a["proposer"]), "committee", block_number, tx_hash)

    def _p_Confirmed(self, a, address, block_number, log_index, tx_hash, block_time):
        ms = self._ms(address)
        pid = int(a["id"])
        owner = addr(a["owner"])
        self.conn.execute(
            "UPDATE proposal SET confirmations=? WHERE multisig=? AND id=?",
            (int(a["confirmations"]), ms, pid),
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO proposal_sign(multisig, id, owner, block_number, tx_hash)"
            " VALUES(?,?,?,?,?)",
            (ms, pid, owner, block_number, tx_hash),
        )
        self._touch_party(owner, "committee", block_number, tx_hash)

    def _p_Executed(self, a, address, block_number, log_index, tx_hash, block_time):
        ms = self._ms(address)
        self.conn.execute(
            "UPDATE proposal SET executed=1, executed_tx=? WHERE multisig=? AND id=?",
            (tx_hash, ms, int(a["id"])),
        )

    # ---------- 小工具 ----------

    def _touch_party(self, address: str, role: str, block: int, tx: str) -> None:
        self.conn.execute(
            "INSERT INTO party(address, role, first_seen_block, first_seen_tx) VALUES(?,?,?,?)"
            " ON CONFLICT(address) DO UPDATE SET"
            "   role = CASE WHEN party.role IN ('other','bidder') AND excluded.role='tenderer'"
            "               THEN 'tenderer' ELSE party.role END",
            (address, role, block, tx),
        )

    def _winner_of(self, tender: str) -> str:
        row = self.conn.execute("SELECT winner FROM tender WHERE address=?", (tender,)).fetchone()
        return row["winner"] if row and row["winner"] else ZERO

    def _tenderer_of(self, tender: str) -> str:
        row = self.conn.execute("SELECT tenderer FROM tender WHERE address=?", (tender,)).fetchone()
        return row["tenderer"] if row else ZERO


def _plain(value):
    """把 web3 的 AttributeDict / HexBytes / tuple 变成可 JSON 序列化的普通类型。"""
    from eth_utils import to_checksum_address

    if isinstance(value, (bytes, bytearray)):
        return "0x" + bytes(value).hex()
    if isinstance(value, str):
        if value.startswith("0x") and len(value) == 42:
            try:
                return to_checksum_address(value)
            except Exception:
                return value
        return value
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if hasattr(value, "items"):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, bool) or isinstance(value, (int, float)):
        return value
    return str(value)


# ---------- 命令行 ----------

def cmd_run(cfg: Config, once: bool) -> None:
    idx = Indexer(cfg)
    if once:
        n = idx.sync_once()
        print(f"同步完成：处理 {n} 条新日志，游标 = {idx.cursor()}，链头 = {idx.w3.eth.block_number}")
        return
    print(f"索引器已启动，每 {cfg.poll_interval}s 轮询一次。Ctrl+C 停止。")
    while True:
        try:
            n = idx.sync_once()
            if n:
                print(f"[{time.strftime('%H:%M:%S')}] +{n} 条事件，游标 {idx.cursor()}", flush=True)
        except KeyboardInterrupt:
            print("\n已停止。")
            break
        except Exception as exc:
            print(f"[warn] 本轮同步失败，{cfg.poll_interval}s 后重试：{exc}", flush=True)
        time.sleep(cfg.poll_interval)


def cmd_status(cfg: Config) -> None:
    if not cfg.db_path.exists():
        print(f"索引库还不存在：{cfg.db_path}\n先跑一次 python -m indexer --once")
        return
    conn = db.connect(cfg.db_path)
    db.init_schema(conn)
    cur = db.get_meta(conn, "cursor_block", "-")
    print(f"索引库：{cfg.db_path}")
    print(f"已同步到块：{cur}")
    counts = db.table_counts(conn)
    for name, n in counts.items():
        print(f"  {name:<12} {n:>6}")
    rows = conn.execute(
        "SELECT address, title, state, winner FROM tender ORDER BY created_block DESC LIMIT 5"
    ).fetchall()
    if rows:
        print("\n最近项目：")
        for r in rows:
            print(f"  {r['address']}  {r['title']}  state={r['state']}  winner={r['winner']}")


def cmd_rebuild(cfg: Config) -> None:
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(cfg.db_path) + suffix)
        if p.exists():
            p.unlink()
    conn = db.connect(cfg.db_path)
    db.init_schema(conn)
    print(f"已清空并重建 {cfg.db_path}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="indexer", description="链上招投标事件索引器")
    parser.add_argument("--once", action="store_true", help="同步到链头后退出")
    parser.add_argument("--status", action="store_true", help="查看游标与行数")
    parser.add_argument("--rebuild", action="store_true", help="删库重建")
    parser.add_argument("--quiet", action="store_true", help="不打印连接信息")
    args = parser.parse_args(argv)

    cfg = load()
    if not cfg.factory:
        print("没有找到工厂地址。先跑一次部署：")
        print("  forge script script/Deploy.s.sol --rpc-url http://127.0.0.1:8545 --broadcast")
        print("或在 config.json 里手写 factory 字段。")
        return 2

    if args.rebuild:
        cmd_rebuild(cfg)
    if args.status:
        cmd_status(cfg)
        return 0
    cmd_run(cfg, once=args.once)
    return 0


if __name__ == "__main__":
    sys.exit(main())

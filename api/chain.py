"""链交互层：本地账户签名、合约调用、失败原因翻译。

三端界面不引钱包插件，身份由页面顶部下拉框指定，后端用 accounts.json 里
对应的私钥签名。这套做法只适用于本地 anvil（私钥是公开的测试密钥）。

设计要点：
1. 每笔交易先 `eth_call` 试跑，把自定义 error 翻译成中文，再真正广播；
2. 前端只拿到交易哈希，不接触私钥，也不会在浏览器里做浮点金额运算；
3. 金额一律用 wei 整数在里面走，出接口才转成 ETH 字符串。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from eth_abi import decode as abi_decode
from eth_utils import keccak, to_checksum_address
from web3 import Web3
from web3.exceptions import ContractLogicError
from web3.providers import HTTPProvider

from indexer import abi as abi_mod
from indexer.config import ROOT, load

CFG = load()

ACCOUNTS_FILE = ROOT / "accounts.json"

# 合约自定义 error → 给人看的话。没登记的走原名，不至于丢信息。
ERROR_ZH = {
    "WrongState": "当前状态不允许这个操作（可能时间没到，或已经做过了）",
    "TooEarly": "还没到可以操作的时间",
    "TooLate": "已经过了截止时间",
    "NotAuthorized": "当前身份没有权限做这件事",
    "NotWinner": "只有中标方可以提交交付物",
    "NotCommitted": "还没有提交过承诺",
    "AlreadyCommitted": "已经承诺过了，一家只能报一次",
    "AlreadyRevealed": "已经揭示过了",
    "Locked": "连续揭示失败 3 次，已被锁定",
    "BadBond": "保证金金额不对",
    "BadAmount": "金额不对",
    "BadSchedule": "时间安排不合法（截止时间必须在将来，且先后有序）",
    "BadMilestones": "里程碑比例不合法（必须 1~10 期且总和为 100%）",
    "BadMilestoneOrder": "必须按顺序处理里程碑，不能跳期",
    "NotSubmitted": "这一期还没提交交付物",
    "AlreadySubmitted": "这一期已经提交过了",
    "EmptyHash": "交付物哈希不能为空",
    "ZeroPrice": "报价不能为 0",
    "NotEligible": "资质未备案或已失效，不能参与",
    "NotTender": "只有项目合约可以调用托管合约",
    "ZeroAmount": "金额不能为 0",
    "InsufficientFund": "托管余额不足",
    "TransferFailed": "转账失败",
    "NoFunds": "没有可提取的余额",
    "NoTenders": "还没有任何项目",
    # ---- 撤销与期限（2026 改造）----
    "NotRegulator": "只有监管多签能批准或驳回撤销申请",
    "InsufficientCompensation": "撤销补偿金不够：每个已揭示的投标人各需一份投标保证金",
    "FundWindowOpen": "还没到解约期限（定标后 7 天内招标方仍可存入项目款）",
    "AcceptWindowOpen": "还没到自行提款的期限（提交后 7 天内招标方仍可验收）",
    # ---- 资质状态机 ----
    "AlreadyApplied": "已经提交过资质申请了，等审核结果即可",
    "NotPending": "这条申请不在待审核状态（可能已经批过或驳回过）",
    "BadLevel": "资质等级必须在 1~5 之间",
    "NotRegistered": "这个地址还没提交过资质申请",
    # ---- 多签 ----
    "NotOwner": "这个账户不是多签委员，不能提案或确认",
    "BadOwnerSet": "多签委员名单不合法（至少 2 人，阈值不能超过人数）",
    "NotFound": "找不到这份多签提案",
    "AlreadyExecuted": "这份提案已经执行过了",
    "AlreadyConfirmed": "你已经确认过这份提案了",
    "NotEnoughConfirmations": "确认人数还没到阈值（需要 2/3 委员确认）",
    "CallFailed": "提案执行失败：被调用的合约拒绝了这笔操作",
    "EmptyTarget": "提案目标地址不能为空",
}


def _build_error_selectors() -> dict[str, str]:
    out: dict[str, str] = {}
    for name in abi_mod.CONTRACTS:
        for entry in abi_mod.load_abi(name):
            if entry.get("type") != "error":
                continue
            sig = f"{entry['name']}({','.join(abi_mod._canonical(i) for i in entry['inputs'])})"
            out["0x" + keccak(text=sig)[:4].hex()] = entry["name"]
    return out


ERROR_SELECTORS = _build_error_selectors()


class ChainError(Exception):
    """业务上可解释的失败。message 直接展示给用户。"""

    def __init__(self, message: str, detail: str | None = None, code: str | None = None):
        super().__init__(message)
        self.message = message
        self.detail = detail
        self.code = code


def explain(exc: Exception) -> tuple[str, str | None]:
    """把 web3 的 revert 变成（中文说明, 原始错误名）。"""
    text = str(exc)
    m = re.search(r"custom error '([A-Za-z0-9_]+)", text)
    if m:
        name = m.group(1)
        return ERROR_ZH.get(name, name), name

    data = getattr(exc, "data", None)
    if isinstance(data, str) and data.startswith("0x") and len(data) >= 10:
        name = ERROR_SELECTORS.get(data[:10].lower())
        if name:
            return ERROR_ZH.get(name, name), name
        return f"链上拒绝了这笔交易（错误选择器 {data[:10]}）", None

    m2 = re.search(r"execution reverted:?\s*(.*)", text)
    if m2 and m2.group(1):
        return m2.group(1).strip()[:200], None
    return "交易没有通过，请检查输入或稍后重试", None


def load_accounts() -> list[dict]:
    raw = json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
    out = []
    for item in raw["accounts"]:
        out.append(
            {
                "address": to_checksum_address(item["address"]),
                "key": item["key"],
                "name": item.get("name") or item["address"][:8],
                "role": item.get("role") or "other",
            }
        )
    return out


def _hex(v: Any) -> Any:
    if isinstance(v, (bytes, bytearray)):
        return "0x" + bytes(v).hex()
    return v


def _hash_str(v: Any) -> str:
    """web3 不同版本 hex() 带不带 0x 不一致，统一成带前缀。"""
    s = v.hex() if hasattr(v, "hex") else str(v)
    return s if s.startswith("0x") else "0x" + s


class Chain:
    def __init__(self) -> None:
        self.w3 = Web3(HTTPProvider(CFG.rpc_url, request_kwargs={"timeout": 20}))
        self.accounts = load_accounts()
        self._by_addr = {a["address"].lower(): a for a in self.accounts}
        self._contracts: dict[tuple[str, str | None], Any] = {}
        self._topics: dict[str, tuple[str, str, dict]] | None = None

    # ---------- 基础 ----------

    def online(self) -> bool:
        try:
            return self.w3.is_connected()
        except Exception:
            return False

    def now(self) -> int:
        return int(self.w3.eth.get_block("latest")["timestamp"])

    def chain_id(self) -> int:
        return int(self.w3.eth.chain_id)

    def account(self, address: str) -> dict:
        acc = self._by_addr.get((address or "").lower())
        if not acc:
            raise ChainError("这个地址不在 accounts.json 的演示账户里")
        return acc

    def balance(self, address: str) -> int:
        return int(self.w3.eth.get_balance(to_checksum_address(address)))

    def contract(self, name: str, address: str | None = None):
        key = (name, address.lower() if address else None)
        if key not in self._contracts:
            abi = abi_mod.load_abi(name)
            self._contracts[key] = self.w3.eth.contract(
                address=to_checksum_address(address) if address else None, abi=abi
            )
        return self._contracts[key]

    def factory(self):
        if not CFG.factory:
            raise ChainError("config.json 里没有工厂地址，先跑一次部署脚本")
        return self.contract("TenderFactory", CFG.factory)

    def tender_at(self, address: str):
        return self.contract("Tender", address)

    # ---------- 读 ----------

    def call(self, contract, fn_name: str, *args, sender: str | None = None):
        fn = getattr(contract.functions, fn_name)(*args)
        params = {}
        if sender:
            params["from"] = to_checksum_address(sender)
        try:
            return fn.call(params)
        except ContractLogicError as exc:
            msg, code = explain(exc)
            raise ChainError(msg, str(exc), code) from exc

    # ---------- 写 ----------

    def send(
        self,
        contract,
        fn_name: str,
        *args,
        account: dict,
        value: int = 0,
        label: str = "",
    ) -> dict:
        """试跑 → 估价 → 签名 → 广播 → 等回执。返回哈希、区块、gas、解码后的事件。"""
        fn = getattr(contract.functions, fn_name)(*args)
        params: dict[str, Any] = {"from": account["address"]}
        if value:
            params["value"] = int(value)

        try:
            fn.call(params)
        except ContractLogicError as exc:
            msg, code = explain(exc)
            raise ChainError(msg, str(exc), code) from exc
        except Exception as exc:  # 网络、余额不足等
            raise ChainError(f"试运行失败：{exc}", str(exc)) from exc

        try:
            gas = int(fn.estimate_gas(params) * 1.25) + 5_000
            tx = fn.build_transaction(
                {
                    **params,
                    "nonce": self.w3.eth.get_transaction_count(account["address"], "pending"),
                    "gas": gas,
                    "gasPrice": int(self.w3.eth.gas_price),
                    "chainId": self.chain_id(),
                }
            )
        except Exception as exc:
            raise ChainError(f"构造交易失败：{exc}", str(exc)) from exc

        signed = self.w3.eth.account.sign_transaction(tx, account["key"])
        raw = getattr(signed, "raw_transaction", None) or getattr(signed, "rawTransaction")
        tx_hash = self.w3.eth.send_raw_transaction(raw)
        receipt = self.w3.eth.wait_for_transaction_receipt(tx_hash, timeout=90)

        if int(getattr(receipt, "status", 1)) != 1:
            raise ChainError("交易执行失败（已回滚）", _hash_str(tx_hash))

        return {
            "hash": _hash_str(tx_hash),
            "block": int(receipt.blockNumber),
            "gas": int(receipt.gasUsed),
            "label": label,
            "events": self.decode_logs(receipt.logs),
        }

    # ---------- 日志解码 ----------

    def topic_table(self) -> dict[str, tuple[str, str, dict]]:
        if self._topics is None:
            self._topics = abi_mod.build_topic_table()
        return self._topics

    def decode_logs(self, logs) -> list[dict]:
        table = self.topic_table()
        out = []
        for log in logs:
            topics = log.get("topics") or []
            if not topics:
                continue
            key = "0x" + bytes(topics[0]).hex()
            hit = table.get(key)
            if not hit:
                continue
            contract_name, event_name, entry = hit
            args: dict[str, Any] = {}
            idx = 1
            try:
                for inp in entry["inputs"]:
                    if inp.get("indexed"):
                        raw = topics[idx] if idx < len(topics) else b""
                        idx += 1
                        args[inp["name"]] = self._decode_topic(inp["type"], raw)
                    else:
                        pass
                plain = [i for i in entry["inputs"] if not i.get("indexed")]
                if plain:
                    values = abi_decode(
                        [i["type"] for i in plain], bytes(log.get("data") or b"")
                    )
                    for inp, val in zip(plain, values):
                        args[inp["name"]] = _hex(val)
            except Exception:
                continue
            out.append(
                {
                    "contract": contract_name,
                    "event": event_name,
                    "address": log.get("address"),
                    "args": args,
                }
            )
        return out

    @staticmethod
    def _decode_topic(type_: str, raw) -> Any:
        data = bytes(raw)
        if type_ == "address":
            return to_checksum_address("0x" + data[-20:].hex())
        if type_.startswith("uint") or type_.startswith("int"):
            return int.from_bytes(data, "big", signed=type_.startswith("int"))
        if type_ == "bool":
            return bool(int.from_bytes(data, "big"))
        return "0x" + data.hex()

    # ---------- 交易详情（给 /tx/{hash} 页面）----------

    def tx_detail(self, tx_hash: str) -> dict:
        tx_hash = _hash_str(tx_hash)
        try:
            tx = self.w3.eth.get_transaction(tx_hash)
            receipt = self.w3.eth.get_transaction_receipt(tx_hash)
        except Exception as exc:
            raise ChainError(f"链上找不到这笔交易：{exc}") from exc

        block = self.w3.eth.get_block(receipt.blockNumber)
        to_addr = tx["to"]
        decoded_input = None
        contract_name = None
        try:
            kind = self._kind_of(to_addr)
            if kind:
                contract_name = kind
                contract = self.contract(kind, to_addr)
                fn, params = contract.decode_function_input(tx["input"])
                decoded_input = {
                    "function": fn.fn_name,
                    "args": {k: _hex(v) for k, v in params.items()},
                }
        except Exception:
            decoded_input = None

        return {
            "hash": tx_hash,
            "status": int(receipt.status),
            "block": int(receipt.blockNumber),
            "block_time": int(block.timestamp),
            "from": to_checksum_address(tx["from"]),
            "to": to_checksum_address(to_addr) if to_addr else None,
            "contract": contract_name,
            "value_wei": str(tx["value"]),
            "gas_used": int(receipt.gasUsed),
            "gas_price": str(tx.get("gasPrice") or 0),
            "fee_wei": str(int(receipt.gasUsed) * int(tx.get("gasPrice") or 0)),
            "nonce": int(tx["nonce"]),
            "input": decoded_input,
            "raw_input": tx["input"].hex() if isinstance(tx["input"], (bytes, bytearray)) else str(tx["input"]),
            "events": self.decode_logs(receipt.logs),
        }

    def _kind_of(self, address: str | None) -> str | None:
        if not address:
            return None
        import sqlite3

        try:
            conn = sqlite3.connect(str(CFG.db_path))
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT kind FROM watched_contract WHERE lower(address)=lower(?)",
                (address,),
            ).fetchone()
            conn.close()
            kind = row["kind"] if row else None
            return {
                "factory": "TenderFactory",
                "tender": "Tender",
                "escrow": "Escrow",
                "registry": "BidderRegistry",
                "dispute": "Dispute",
                "multisig": "Multisig",
            }.get(kind)
        except Exception:
            return None

    # ---------- 演示时钟 ----------

    def sync_clock(self) -> int:
        """把链时间对齐到真实时间，只在链时间明显落后时动一次。

        anvil 空闲不产块，从旧 state.json 恢复后块时间可能落后真实时间几十小时。
        这时按块时间算截止时间会落在过去（交易一执行就 BadSchedule），
        而按真实时间算截止时间又让 evm_increaseTime 拨不到，演示时钟失效。
        对齐一次之后，链时间 ≥ 真实时间，warp 与截止时间就都在同一条时间线上。
        """
        now = self.now()
        real = int(time.time())
        if real - now > 60:
            self.w3.provider.make_request("evm_setNextBlockTimestamp", [real + 1])
            self.w3.provider.make_request("evm_mine", [])
            return self.now()
        return now

    def settle_clock(self) -> int:
        """先把待生效的时间偏移冲掉，再返回链时间。

        anvil 的 evm_increaseTime / evm_setNextBlockTimestamp 是记在「下一个块」上的：
        拨过表但没出块时，这笔偏移会攒着，等下一个块一次性加上去（实测一次性跳几十到几百秒）。
        如果立项时按「当前最新块时间 + 2 分钟」算截止时间，而交易落块时被这笔偏移顶到
        截止时间之后，合约构造函数就会 BadSchedule 打回。
        所以先空放一个块把偏移用掉，再取时间，保证「算时间」与「落块」在同一条线上。
        公链上（非 31337）不做这件事，直接读块时间。
        """
        now = self.sync_clock()
        if self.chain_id() != 31337:
            return now
        try:
            self.w3.provider.make_request("evm_mine", [])
        except Exception:
            pass
        return self.now()

    def warp(self, seconds: int) -> dict:
        if self.chain_id() != 31337:
            raise ChainError("只有本地 anvil（chainId 31337）允许拨动时间")
        if not -86400 * 365 < seconds < 86400 * 365:
            raise ChainError("一次拨动的时间跨度太大")
        self.w3.provider.make_request("evm_increaseTime", [int(seconds)])
        self.w3.provider.make_request("evm_mine", [])
        return {"chain_time": self.now(), "delta": int(seconds)}


chain = Chain()

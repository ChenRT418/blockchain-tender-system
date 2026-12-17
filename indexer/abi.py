"""ABI 装载与事件签名。ABI 直接从 Foundry 的 out/ 目录读，不手抄，
避免"改了合约忘了改索引器"这类低级错误。"""

from __future__ import annotations

import json
from pathlib import Path

from eth_utils import keccak

ROOT = Path(__file__).resolve().parent.parent

CONTRACTS = ["TenderFactory", "Tender", "Escrow", "BidderRegistry", "Dispute", "Multisig"]

_cache: dict[str, list] = {}


def load_abi(name: str) -> list:
    if name in _cache:
        return _cache[name]
    path = ROOT / "out" / f"{name}.sol" / f"{name}.json"
    if not path.exists():
        raise FileNotFoundError(
            f"找不到编译产物 {path}\n先跑一次 forge build（或双击 1-跑测试.bat）"
        )
    data = json.loads(path.read_text(encoding="utf-8"))
    abi = data["abi"]
    _cache[name] = abi
    return abi


def event_topic(entry: dict) -> str:
    """由事件 ABI 算 topic0。tuple 参数展开成 (t1,t2)。"""
    sig = f"{entry['name']}({','.join(_canonical(i) for i in entry['inputs'])})"
    return "0x" + keccak(text=sig).hex()


def _canonical(inp: dict) -> str:
    t = inp["type"]
    if t.startswith("tuple"):
        inner = ",".join(_canonical(c) for c in inp.get("components", []))
        return f"({inner}){t[len('tuple'):]}"
    return t


def build_topic_table() -> dict[str, tuple[str, str, dict]]:
    """topic0 -> (合约名, 事件名, ABI 条目)。"""
    table: dict[str, tuple[str, str, dict]] = {}
    for name in CONTRACTS:
        for entry in load_abi(name):
            if entry.get("type") != "event":
                continue
            table[event_topic(entry)] = (name, entry["name"], entry)
    return table


def all_events() -> list[tuple[str, str, dict]]:
    out = []
    for name in CONTRACTS:
        for entry in load_abi(name):
            if entry.get("type") == "event":
                out.append((name, entry["name"], entry))
    return out

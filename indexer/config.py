"""配置装载：优先 config.json，其次自动从 Foundry 的 broadcast 产物里发现部署地址。

这样重新部署之后不用手改配置——`forge script ... --broadcast` 会在
broadcast/Deploy.s.sol/31337/run-latest.json 里留下最新一次部署的地址与块高。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = ROOT / "config.json"
BROADCAST_DIR = ROOT / "broadcast"


@dataclass
class Config:
    rpc_url: str = "http://127.0.0.1:8545"
    chain_id: int = 31337
    factory: str = ""
    registry: str = ""
    dispute: str = ""
    multisig: str = ""
    start_block: int = 0
    confirmations: int = 0          # 本地链不需要等确认；公链建议 3~12
    poll_interval: float = 1.0
    batch_size: int = 500
    db_path: Path = field(default_factory=lambda: ROOT / "data" / "tender.db")
    storage_dir: Path = field(default_factory=lambda: ROOT / "storage" / "files")
    api_host: str = "127.0.0.1"
    api_port: int = 8000

    def resolved(self) -> "Config":
        self.db_path = Path(self.db_path)
        self.storage_dir = Path(self.storage_dir)
        if not self.db_path.is_absolute():
            self.db_path = ROOT / self.db_path
        if not self.storage_dir.is_absolute():
            self.storage_dir = ROOT / self.storage_dir
        return self


def _from_broadcast() -> dict:
    """从最近一次 Deploy 脚本的广播产物里捞地址。"""
    if not BROADCAST_DIR.exists():
        return {}
    runs = sorted(
        BROADCAST_DIR.glob("Deploy.s.sol/*/run-latest.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not runs:
        return {}
    try:
        data = json.loads(runs[0].read_text(encoding="utf-8"))
    except Exception:
        return {}

    found: dict = {}
    for tx in data.get("transactions", []):
        name = (tx.get("contractName") or "").strip()
        addr = tx.get("contractAddress")
        if not addr:
            continue
        if name == "TenderFactory" and "factory" not in found:
            found["factory"] = addr
        if name == "BidderRegistry" and "registry" not in found:
            found["registry"] = addr
        if name == "Dispute" and "dispute" not in found:
            found["dispute"] = addr
        if name == "Multisig" and "multisig" not in found:
            found["multisig"] = addr
        if "start_block" not in found:
            found["start_block"] = max(0, int(tx.get("blockNumber") or 0) - 5)
    if data.get("chain"):
        # 形如 "31337" 或 "anvil"
        chain = str(data["chain"])
        if chain.isdigit():
            found["chain_id"] = int(chain)
    return found


def load() -> Config:
    cfg = Config()
    merged = _from_broadcast()

    if CONFIG_FILE.exists():
        try:
            merged.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
        except Exception as exc:  # 配置写坏了就用默认值，别让索引器起不来
            print(f"[config] config.json 解析失败，改用默认值：{exc}")

    # 环境变量优先级最高，方便临时切换 RPC
    if os.getenv("TENDER_RPC"):
        merged["rpc_url"] = os.environ["TENDER_RPC"]
    if os.getenv("TENDER_FACTORY"):
        merged["factory"] = os.environ["TENDER_FACTORY"]
    # 验收脚本用它把索引器指到临时库，避免动生产库
    if os.getenv("TENDER_DB"):
        merged["db_path"] = os.environ["TENDER_DB"]

    fields = {f for f in Config.__dataclass_fields__}  # type: ignore[attr-defined]
    for k, v in merged.items():
        key = k.lower()
        # 空值不覆盖：config.json 里留空的 factory 不应该把自动发现的地址抹掉
        if key in fields and v not in (None, ""):
            setattr(cfg, key, v)
    return cfg.resolved()

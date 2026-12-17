"""文件存证：算哈希、落盘、登记，需要时把哈希回写链上。

为什么文件不进数据库
--------------------
链上只认 32 字节的哈希，不认文件。所以这里的做法是：
文件按 SHA-256 命名落盘（同样内容只存一份），库里只记哈希、路径、大小、类型。
校验时重新算一遍哈希，和链上/库里的比对——内容改一个字节就对不上。

三种用法
--------
1. 存证一份文件（只登记，不上链）
   python -m indexer.anchor --file 招标文件.pdf --kind tender_notice --tender 0x项目地址

2. 存证交付物并回写链上（会发一笔 submitMilestone 交易）
   python -m indexer.anchor --file 验收报告.pdf --kind deliverable \
          --tender 0x项目地址 --milestone 0 --key 0x中标人私钥

3. 导出承诺凭证（盐 + 报价 + 哈希，防止盐丢了无法揭示）
   python -m indexer.anchor --voucher --tender 0x项目地址 --price 0.85 \
          --salt 0x盐 --key 0x投标人私钥

另有 --verify 校验模式：只算哈希，不动链、不写库。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

from eth_utils import to_checksum_address
from web3 import Web3
from web3.providers import HTTPProvider

from . import abi, db
from .config import ROOT, load


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def store(src: Path, sha: str) -> Path:
    """按哈希前两位分桶，同样内容只落盘一次。"""
    cfg = load()
    dest_dir = cfg.storage_dir / sha[:2]
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{sha}{src.suffix[:10]}"
    if not dest.exists():
        shutil.copy2(src, dest)
    return dest


def register(conn, sha: str, src: Path, dest: Path, kind: str, tender: str | None, uploader: str | None) -> None:
    rel = dest.relative_to(ROOT).as_posix()
    conn.execute(
        "INSERT INTO document(sha256, file_name, size_bytes, mime, path, kind, tender, uploader)"
        " VALUES(?,?,?,?,?,?,?,?)"
        " ON CONFLICT(sha256) DO UPDATE SET kind=excluded.kind,"
        "   tender=COALESCE(excluded.tender, document.tender),"
        "   uploader=COALESCE(excluded.uploader, document.uploader)",
        (sha, src.name, src.stat().st_size, None, rel, kind, tender, uploader),
    )


def anchor_file(args) -> int:
    src = Path(args.file).expanduser().resolve()
    if not src.is_file():
        print(f"文件不存在：{src}")
        return 2

    cfg = load()
    conn = db.connect(cfg.db_path)
    db.init_schema(conn)

    sha = sha256_file(src)
    print(f"文件      {src.name}  ({src.stat().st_size:,} 字节)")
    print(f"SHA-256   {sha}")

    if args.verify:
        row = conn.execute("SELECT * FROM document WHERE sha256=?", (sha,)).fetchone()
        if row:
            print(f"✅ 已存证：{row['file_name']}  类型 {row['kind']}  登记于 {row['created_at']}")
            return 0
        print("❌ 库里没有这个哈希的记录")
        return 1

    dest = store(src, sha)
    register(conn, sha, src, dest, args.kind, args.tender, args.uploader)
    print(f"落盘      {dest.relative_to(ROOT).as_posix()}")
    print(f"登记      document.kind = {args.kind}")

    if args.milestone is None:
        print("\n只登记不上链。需要回写链上请加 --milestone N 与 --key。")
        return 0

    if not args.key:
        print("\n要回写链上必须给 --key（中标人私钥）")
        return 2

    w3 = Web3(HTTPProvider(cfg.rpc_url, request_kwargs={"timeout": 20}))
    acct = w3.eth.account.from_key(args.key)
    tender = w3.eth.contract(address=to_checksum_address(args.tender), abi=abi.load_abi("Tender"))
    file_hash = bytes.fromhex(sha)

    try:
        fn = tender.functions.submitMilestone(int(args.milestone), file_hash)
        tx = fn.build_transaction(
            {
                "from": acct.address,
                "nonce": w3.eth.get_transaction_count(acct.address),
                "chainId": w3.eth.chain_id,
                "gasPrice": w3.eth.gas_price,
            }
        )
        signed = acct.sign_transaction(tx)
        h = w3.eth.send_raw_transaction(signed.raw_transaction)
        rc = w3.eth.wait_for_transaction_receipt(h)
    except Exception as exc:
        print(f"\n❌ 回写失败：{exc}")
        print("   常见原因：不是中标人、期数不对、项目不在履约中、同一期已提交过")
        return 1

    if rc.status != 1:
        print("\n❌ 交易被回滚")
        return 1

    tx_hash = h.hex()
    conn.execute("UPDATE document SET onchain_tx=? WHERE sha256=?", (tx_hash, sha))
    conn.execute(
        "UPDATE milestone SET file_hash=?, submitted_tx=? WHERE tender=? AND id=?",
        ("0x" + sha, tx_hash, args.tender, int(args.milestone)),
    )
    print(f"\n✅ 已回写链上 tx {tx_hash}")
    print(f"   submitMilestone({args.milestone}, 0x{sha[:16]}…)")
    return 0


def make_voucher(args) -> int:
    if not (args.tender and args.price and args.salt and args.key):
        print("凭证模式需要 --tender --price --salt --key 四个参数")
        return 2

    cfg = load()
    conn = db.connect(cfg.db_path)
    db.init_schema(conn)

    w3 = Web3(HTTPProvider(cfg.rpc_url, request_kwargs={"timeout": 20}))
    acct = w3.eth.account.from_key(args.key)
    tender_addr = to_checksum_address(args.tender)
    price_wei = int(float(args.price) * 10**18) if "." in str(args.price) else int(args.price)
    salt_hex = args.salt[2:] if args.salt.startswith("0x") else args.salt
    salt = bytes.fromhex(salt_hex)
    if len(salt) != 32:
        print(f"盐必须是 32 字节，当前 {len(salt)} 字节")
        return 2

    tender = w3.eth.contract(address=tender_addr, abi=abi.load_abi("Tender"))
    onchain = tender.functions.commitHashOf(price_wei, salt, acct.address).call()

    row = conn.execute(
        "SELECT commitment_hash FROM commitment WHERE tender=? AND bidder=?",
        (tender_addr, acct.address),
    ).fetchone()
    match = bool(row) and row["commitment_hash"].lower() == "0x" + onchain.hex().lower()

    payload = {
        "kind": "bid_voucher",
        "tender": tender_addr,
        "bidder": acct.address,
        "price_wei": str(price_wei),
        "price_eth": f"{price_wei / 10**18:.6f}",
        "salt": "0x" + salt.hex(),
        "commit_hash": "0x" + onchain.hex(),
        "chain_id": w3.eth.chain_id,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "note": "凭此文件可在揭示期交出自己的报价。盐丢了报价就永远打不开，务必离线备份。",
    }
    out_dir = ROOT / "storage" / "vouchers"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"凭证-{tender_addr[:10]}-{acct.address[:8]}.json"
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    sha = sha256_file(out)
    dest = store(out, sha)
    register(conn, sha, out, dest, "bid_voucher", tender_addr, acct.address)
    conn.execute(
        "UPDATE commitment SET voucher_hash=? WHERE tender=? AND bidder=?",
        (sha, tender_addr, acct.address),
    )

    print(f"凭证文件  {out.relative_to(ROOT).as_posix()}")
    print(f"SHA-256   {sha}")
    print(f"链上校验  {'✅ 与承诺一致' if match else '⚠️ 与库里的承诺哈希不一致（价格/盐/账户有误？）'}")
    return 0 if match else 1


def list_docs(args) -> int:
    cfg = load()
    conn = db.connect(cfg.db_path)
    db.init_schema(conn)
    rows = conn.execute(
        "SELECT * FROM document ORDER BY id DESC LIMIT 30"
    ).fetchall()
    if not rows:
        print("还没有存证文件。")
        return 0
    print(f"{'类型':<14}{'大小':>10}  文件名 / 哈希")
    for r in rows:
        print(f"{r['kind']:<14}{r['size_bytes']:>10,}  {r['file_name']}")
        print(f"{'':<14}{'':>10}  {r['sha256']}  {r['onchain_tx'] or '(未上链)'}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="anchor", description="文件存证与承诺凭证")
    ap.add_argument("--file", help="要存证的文件")
    ap.add_argument("--kind", default="deliverable", help="tender_notice/deliverable/acceptance/evidence/other")
    ap.add_argument("--tender", help="项目合约地址")
    ap.add_argument("--milestone", type=int, help="回写第几期（从 0 开始）")
    ap.add_argument("--key", help="回写用的私钥（谨慎，仅本地演示）")
    ap.add_argument("--uploader", help="上传者地址（可选）")
    ap.add_argument("--verify", action="store_true", help="只校验哈希是否已存证")
    ap.add_argument("--voucher", action="store_true", help="生成承诺凭证")
    ap.add_argument("--price", help="报价（ETH，如 0.85）")
    ap.add_argument("--salt", help="32 字节盐，0x 开头")
    ap.add_argument("--list", action="store_true", help="列出已存证文件")
    args = ap.parse_args(argv)

    if args.list:
        return list_docs(args)
    if args.voucher:
        return make_voucher(args)
    if not args.file:
        ap.print_help()
        return 2
    return anchor_file(args)


if __name__ == "__main__":
    sys.exit(main())

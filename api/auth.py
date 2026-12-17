"""登录：把 accounts.json 里的演示账户包装成三端账号。

本地演示，密码统一 123456（可用环境变量 TENDER_DEMO_PASSWORD 覆盖）。
票据是无状态 HMAC 签名，服务重启后仍然有效，过期时间 8 小时。

    GET  /api/auth/accounts?role=tenderer   该角色可登录的演示账户（不含私钥）
    POST /api/auth/login                    地址 + 密码，换票据
    GET  /api/auth/me                       票据换身份（页面刷新时用）
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel

from .chain import chain

router = APIRouter()

PASSWORD = os.getenv("TENDER_DEMO_PASSWORD", "123456")
SECRET = os.getenv("TENDER_SECRET", "tender-local-demo-2026").encode()
TTL = 8 * 3600

ROLE_LABEL = {
    "tenderer": "招标方",
    "bidder": "投标方",
    "regulator": "监管方",
    "committee": "监管委员",
}
ROLES = [
    {"key": "tenderer", "label": "招标方"},
    {"key": "bidder", "label": "投标方"},
    {"key": "regulator", "label": "监管方"},
    {"key": "committee", "label": "监管委员"},
]


def _public(acc: dict) -> dict:
    """对外只暴露地址、名称、角色，私钥永远不出后端。"""
    return {
        "address": acc["address"],
        "name": acc["name"],
        "role": acc["role"],
        "role_label": ROLE_LABEL.get(acc["role"], acc["role"]),
    }


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(payload: str) -> str:
    return _b64(hmac.new(SECRET, payload.encode(), hashlib.sha256).digest())


def issue(acc: dict) -> str:
    payload = _b64(
        json.dumps(
            {"a": acc["address"], "r": acc["role"], "e": int(time.time()) + TTL},
            separators=(",", ":"),
        ).encode()
    )
    return f"{payload}.{_sign(payload)}"


def verify(token: str) -> dict:
    try:
        payload, sig = token.split(".", 1)
    except ValueError:
        raise HTTPException(401, "登录票据格式不对，请重新登录") from None
    if not hmac.compare_digest(sig, _sign(payload)):
        raise HTTPException(401, "登录票据校验失败，请重新登录")
    try:
        data = json.loads(_unb64(payload))
    except Exception:
        raise HTTPException(401, "登录票据解析失败，请重新登录") from None
    if int(data.get("e", 0)) < time.time():
        raise HTTPException(401, "登录已过期，请重新登录")
    acc = next((a for a in chain.accounts if a["address"].lower() == str(data.get("a", "")).lower()), None)
    if acc is None:
        raise HTTPException(401, "这个账户已不在演示名单里")
    return acc


def current(
    authorization: str = Header(""),
    x_account: str | None = Header(None),
) -> dict:
    """写接口的统一门卫。

    票据必须有效，票据里的地址**就是**这笔操作的发件人——后端拿它去签名，
    所以谁登录就以谁的名义上链。X-Account 只为兼容旧页面保留：带了但与票据
    不一致时直接拒绝，避免"用 A 的票据干 B 的事"这类越权。

    调用方在页面里看到的是按钮，绕不过这一层：没有票据的 POST 一律 401。
    """
    token = (authorization or "").removeprefix("Bearer ").strip()
    if not token:
        raise HTTPException(401, "这个操作需要登录：先到 /login 用演示账户登录，再回来点按钮")
    acc = verify(token)
    claimed = (x_account or "").strip()
    if claimed and claimed.lower() != acc["address"].lower():
        raise HTTPException(403, "请求头里的操作身份与登录账户不一致，已拒绝")
    return acc


def need(acc: dict, *roles: str) -> dict:
    """角色闸门。不传 roles 表示任何已登录账户都可以。"""
    if roles and acc.get("role") not in roles:
        want = "、".join(ROLE_LABEL.get(r, r) for r in roles)
        who = ROLE_LABEL.get(acc.get("role", ""), acc.get("role", ""))
        raise HTTPException(403, f"这个操作只有{want}账户能做，当前登录的是{who}")
    return acc


@router.get("/api/auth/accounts")
def list_accounts(role: str = ""):
    items = [a for a in chain.accounts if not role or a["role"] == role]
    if not items:
        raise HTTPException(400, f"没有角色为 {role} 的演示账户")
    return {
        "roles": ROLES,
        "accounts": [_public(a) for a in items],
    }


class LoginIn(BaseModel):
    address: str
    password: str


@router.post("/api/auth/login")
def login(body: LoginIn):
    acc = next(
        (a for a in chain.accounts if a["address"].lower() == (body.address or "").lower()),
        None,
    )
    if acc is None:
        raise HTTPException(401, "这个地址不在演示账户名单里")
    if body.password != PASSWORD:
        raise HTTPException(401, "密码不对。本地演示密码是 123456")
    return {"ok": True, "token": issue(acc), "account": _public(acc), "expires_in": TTL}


@router.get("/api/auth/me")
def me(authorization: str = Header("")):
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        raise HTTPException(401, "请求里没有带登录票据")
    return {"account": _public(verify(token))}

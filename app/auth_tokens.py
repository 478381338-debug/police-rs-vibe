"""认证安全增强模块：TOTP 双因素认证、JWT Access/Refresh 令牌轮换、防爆破锁定与 OIDC 配置。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import struct
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

from app import cache, config, crypto_gm, db

ACCESS_TTL_MIN = max(5, int(os.getenv("POLICE_JWT_ACCESS_MIN", "15")))
REFRESH_TTL_DAYS = max(1, int(os.getenv("POLICE_JWT_REFRESH_DAYS", "7")))
LOGIN_MAX_FAILS = max(3, int(os.getenv("POLICE_LOGIN_MAX_FAILS", "5")))
LOGIN_LOCK_SECONDS = max(60, int(os.getenv("POLICE_LOGIN_LOCK_SECONDS", "900")))


def _jwt_secret() -> bytes:
    env = os.getenv("POLICE_JWT_SECRET", "").strip()
    if env:
        return env.encode("utf-8")
    inst = Path_instance()
    path = inst / ".jwt_secret"
    if path.is_file():
        text = path.read_text(encoding="utf-8").strip()
        if text:
            return text.encode("utf-8")
    inst.mkdir(parents=True, exist_ok=True)
    val = secrets.token_hex(32)
    path.write_text(val, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return val.encode("utf-8")


def Path_instance():
    import sys
    from pathlib import Path

    cs = sys.modules.get("app.case_store")
    if cs is not None and getattr(cs, "INSTANCE", None) is not None:
        return Path(cs.INSTANCE)
    return Path(os.getenv("POLICE_INSTANCE_DIR", str(config.ROOT / "instance")))


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_dec(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + pad).encode("ascii"))


# ---------------------------------------------------------------------------
# TOTP (RFC 6238, SHA-1, 6 digits, 30s step)
# ---------------------------------------------------------------------------

def generate_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _hotp(secret: str, counter: int) -> str:
    pad = "=" * (-len(secret) % 8)
    key = base64.b32decode((secret.strip().upper() + pad).encode("ascii"))
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % 1_000_000
    return f"{code:06d}"


def current_totp(secret: str, now_ts: int | None = None) -> str:
    step = int((now_ts if now_ts is not None else time.time()) // 30)
    return _hotp(secret, step)


def verify_totp(secret: str, code: str, window: int = 1, now_ts: int | None = None) -> bool:
    code = (code or "").strip().replace(" ", "")
    if len(code) != 6 or not code.isdigit():
        return False
    step = int((now_ts if now_ts is not None else time.time()) // 30)
    for delta in range(-window, window + 1):
        if hmac.compare_digest(_hotp(secret, step + delta), code):
            return True
    return False


def totp_uri(secret: str, username: str, issuer: str = "生态警务遥感平台") -> str:
    label = quote(f"{issuer}:{username}")
    return f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer)}&algorithm=SHA1&digits=6&period=30"


def encrypt_totp_secret(secret: str, master_key: bytes) -> str:
    return crypto_gm.sm4_encrypt(master_key, secret.encode("utf-8"))


def decrypt_totp_secret(token: str, master_key: bytes) -> str:
    return crypto_gm.sm4_decrypt(master_key, token).decode("utf-8")


# ---------------------------------------------------------------------------
# 登录失败锁定（支持多 worker Redis 共享）
# ---------------------------------------------------------------------------

def login_lock_remaining(client_ip: str, username: str) -> int:
    key = f"login_fail:{client_ip}|{username.strip().lower()[:64]}"
    if cache.get_int(key) < LOGIN_MAX_FAILS:
        return 0
    return max(1, cache.ttl(key))


def note_login_failure(client_ip: str, username: str) -> int:
    key = f"login_fail:{client_ip}|{username.strip().lower()[:64]}"
    count = cache.incr(key, LOGIN_LOCK_SECONDS, refresh=True)
    if count >= LOGIN_MAX_FAILS:
        return max(1, cache.ttl(key))
    return 0


def clear_login_failures(client_ip: str, username: str) -> None:
    key = f"login_fail:{client_ip}|{username.strip().lower()[:64]}"
    cache.delete(key)


# ---------------------------------------------------------------------------
# JWT Access Token (HS256) + Refresh Token 轮换
# ---------------------------------------------------------------------------

def sign_jwt(claims: dict[str, Any], ttl_seconds: int) -> str:
    now = int(time.time())
    header = _b64u(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    payload_dict = dict(claims)
    payload_dict.setdefault("iat", now)
    payload_dict["exp"] = now + max(60, int(ttl_seconds))
    payload_dict.setdefault("jti", secrets.token_hex(12))
    payload = _b64u(json.dumps(payload_dict, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header}.{payload}".encode("ascii")
    sig = _b64u(hmac.new(_jwt_secret(), signing_input, hashlib.sha256).digest())
    return f"{header}.{payload}.{sig}"


def verify_jwt(token: str) -> dict[str, Any] | None:
    if not token or token.count(".") != 2:
        return None
    try:
        header_b64, payload_b64, sig_b64 = token.split(".")
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        expected = _b64u(hmac.new(_jwt_secret(), signing_input, hashlib.sha256).digest())
        if not hmac.compare_digest(sig_b64, expected):
            return None
        header = json.loads(_b64u_dec(header_b64))
        if header.get("alg") != "HS256":
            return None
        claims = json.loads(_b64u_dec(payload_b64))
        if int(claims.get("exp") or 0) < int(time.time()):
            return None
        jti = claims.get("jti")
        if jti and cache.get_int(f"jwt_revoked:{jti}") > 0:
            return None
        return claims
    except Exception:
        return None


def revoke_jwt(token: str) -> None:
    claims = verify_jwt(token)
    if not claims or not claims.get("jti"):
        return
    ttl = max(60, int(claims["exp"]) - int(time.time()))
    cache.incr(f"jwt_revoked:{claims['jti']}", ttl)


def _token_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def issue_token_pair(
    user: dict,
    user_agent: str | None = None,
    *,
    family_id: str | None = None,
) -> dict[str, Any]:
    access_ttl = ACCESS_TTL_MIN * 60
    access_token = sign_jwt(
        {
            "sub": str(user["id"]),
            "username": user["username"],
            "role": user["role"],
            "region_code": user.get("region_code") or "*",
            "department": user.get("department") or "",
            "mfa": bool(user.get("totp_enabled")),
        },
        access_ttl,
    )
    raw_refresh = "RT-" + secrets.token_urlsafe(36)
    fam = family_id or secrets.token_hex(12)
    now = datetime.now(timezone.utc)
    expires = now + timedelta(days=REFRESH_TTL_DAYS)
    now_s = now.isoformat(timespec="seconds")
    exp_s = expires.isoformat(timespec="seconds")
    with db.write_conn() as conn:
        conn.execute(
            "INSERT INTO refresh_tokens(token_hash, family_id, user_id, created_at, expires_at, revoked, user_agent) "
            "VALUES(?,?,?,?,?,0,?)",
            (_token_hash(raw_refresh), fam, int(user["id"]), now_s, exp_s, (user_agent or "")[:300]),
        )
        conn.execute("DELETE FROM refresh_tokens WHERE expires_at < ?", (now_s,))
    return {
        "token_type": "Bearer",
        "access_token": access_token,
        "expires_in": access_ttl,
        "refresh_token": raw_refresh,
        "refresh_expires_at": exp_s,
    }


def rotate_refresh_token(raw_refresh: str, user_agent: str | None = None) -> tuple[dict, dict]:
    """单次使用 Refresh Token 轮换；若检测到已吊销令牌被重放，则吊销整条家族链。"""
    th = _token_hash((raw_refresh or "").strip())
    if not raw_refresh or len(raw_refresh) < 20:
        raise PermissionError("Refresh Token 无效")
    now_s = datetime.now(timezone.utc).isoformat(timespec="seconds")
    replay_family: str | None = None
    with db.write_conn() as conn:
        row = conn.execute("SELECT * FROM refresh_tokens WHERE token_hash=?", (th,)).fetchone()
        if not row:
            raise PermissionError("Refresh Token 不存在")
        if row["revoked"]:
            # 检测到重放攻击：吊销同一 family_id 下所有未过期刷新令牌并确保事务提交
            replay_family = row["family_id"]
            conn.execute("UPDATE refresh_tokens SET revoked=1 WHERE family_id=?", (replay_family,))
        elif row["expires_at"] <= now_s:
            conn.execute("UPDATE refresh_tokens SET revoked=1 WHERE token_hash=?", (th,))
            replay_family = "__expired__"
        else:
            user_row = conn.execute(
                "SELECT * FROM users WHERE id=? AND active=1", (row["user_id"],)
            ).fetchone()
            if not user_row:
                raise PermissionError("用户已停用")
            conn.execute("UPDATE refresh_tokens SET revoked=1 WHERE token_hash=?", (th,))
            family_id = row["family_id"]
    if replay_family == "__expired__":
        raise PermissionError("Refresh Token 已过期，请重新登录")
    if replay_family is not None:
        raise PermissionError("检测到 Refresh Token 重复使用，已吊销全部关联会话")
    from app import case_store

    user = case_store.public_user(user_row)
    pair = issue_token_pair(user, user_agent, family_id=family_id)
    return user, pair


def oidc_status() -> dict[str, Any]:
    issuer = os.getenv("POLICE_OIDC_ISSUER", "").strip()
    client_id = os.getenv("POLICE_OIDC_CLIENT_ID", "").strip()
    redirect_uri = os.getenv("POLICE_OIDC_REDIRECT_URI", "").strip()
    configured = bool(issuer and client_id)
    return {
        "enabled": configured,
        "issuer": issuer or None,
        "client_id": client_id or None,
        "redirect_uri": redirect_uri or None,
        "auth_modes": ["password", "totp_mfa", "jwt_refresh_rotation"] + (["oidc_sso"] if configured else []),
    }

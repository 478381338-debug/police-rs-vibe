"""国密算法与可信时间戳模块：SM3 摘要、SM4 认证加密、SM2 签名验签及 RFC 3161 TSA 接口。

实现依据：
- SM3: OpenSSL / cryptography 原生 SM3（GM/T 0004-2012）
- SM4: OpenSSL / cryptography 原生 SM4-CBC + PKCS7 填充 + HMAC-SM3 认证加密（GM/T 0002-2012）
- SM2: GM/T 0003-2012 推荐 256 位素数域椭圆曲线签名与验签（含 ZA = SM3(ENTLA||IDA||a||b||xG||yG||xA||yA)）
- TSA: RFC 3161 DER 请求构造与远端 TSA 服务对接（未配置 POLICE_TSA_URL 时明确标注未配置，不伪造签章）
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import hashes, padding as sym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from app import config

# ---------------------------------------------------------------------------
# SM3 & HMAC-SM3
# ---------------------------------------------------------------------------

def sm3_digest(data: bytes) -> bytes:
    digest = hashes.Hash(hashes.SM3())
    digest.update(data)
    return digest.finalize()


def sm3_hex(data: bytes) -> str:
    return sm3_digest(data).hex()


def sm3_file(path: Path) -> str:
    digest = hashes.Hash(hashes.SM3())
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            digest.update(chunk)
    return digest.finalize().hex()


def hmac_sm3_digest(key: bytes, data: bytes) -> bytes:
    block_size = 64
    if len(key) > block_size:
        key = sm3_digest(key)
    key = key.ljust(block_size, b"\x00")
    o_pad = bytes(b ^ 0x5C for b in key)
    i_pad = bytes(b ^ 0x36 for b in key)
    return sm3_digest(o_pad + sm3_digest(i_pad + data))


def hmac_sm3_hex(key: bytes, data: bytes) -> str:
    return hmac_sm3_digest(key, data).hex()


# ---------------------------------------------------------------------------
# SM4-CBC + HMAC-SM3 认证加密
# ---------------------------------------------------------------------------

def _derive_sm4_keys(master_key: bytes) -> tuple[bytes, bytes]:
    enc_key = sm3_digest(b"SM4-ENC|" + master_key)[:16]
    mac_key = sm3_digest(b"SM4-MAC|" + master_key)
    return enc_key, mac_key


def sm4_encrypt(master_key: bytes, plaintext: bytes) -> str:
    enc_key, mac_key = _derive_sm4_keys(master_key)
    iv = secrets.token_bytes(16)
    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(plaintext) + padder.finalize()
    cipher = Cipher(algorithms.SM4(enc_key), modes.CBC(iv))
    encryptor = cipher.encryptor()
    ct = encryptor.update(padded) + encryptor.finalize()
    mac = hmac_sm3_digest(mac_key, b"sm4v1|" + iv + ct)
    blob = base64.urlsafe_b64encode(iv + ct + mac).decode("ascii")
    return f"sm4v1:{blob}"


def sm4_decrypt(master_key: bytes, token: str) -> bytes:
    if not token or not token.startswith("sm4v1:"):
        raise ValueError("密文格式错误")
    raw = base64.urlsafe_b64decode(token[6:].encode("ascii"))
    if len(raw) < 16 + 16 + 32:
        raise ValueError("密文长度不合法")
    iv, ct, mac = raw[:16], raw[16:-32], raw[-32:]
    enc_key, mac_key = _derive_sm4_keys(master_key)
    expected = hmac_sm3_digest(mac_key, b"sm4v1|" + iv + ct)
    if not hmac.compare_digest(mac, expected):
        raise ValueError("SM4 密文完整性校验失败")
    cipher = Cipher(algorithms.SM4(enc_key), modes.CBC(iv))
    decryptor = cipher.decryptor()
    padded = decryptor.update(ct) + decryptor.finalize()
    unpadder = sym_padding.PKCS7(128).unpadder()
    return unpadder.update(padded) + unpadder.finalize()


# ---------------------------------------------------------------------------
# SM2 椭圆曲线数字签名（GM/T 0003-2012 推荐曲线参数）
# ---------------------------------------------------------------------------

_SM2_P = 0xFFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF00000000FFFFFFFFFFFFFFFF
_SM2_A = 0xFFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF00000000FFFFFFFFFFFFFFFC
_SM2_B = 0x28E9FA9E9D9F5E344D5A9E4BCF6509A7F39789F515AB8F92DDBCBD414D940E93
_SM2_N = 0xFFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFF7203DF6B21C6052B53BBF40939D54123
_SM2_GX = 0x32C4AE2C1F1981195F9904466A39C9948FE30BBFF2660BE1715A4589334C74C7
_SM2_GY = 0xBC3736A2F4F6779C59BDCEE36B692153D0A9877CC62A474002DF32E52139F0A0
_DEFAULT_ID = b"1234567812345678"


def _pt_add(p1: tuple[int, int] | None, p2: tuple[int, int] | None) -> tuple[int, int] | None:
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2:
        if (y1 + y2) % _SM2_P == 0:
            return None
        lam = (3 * x1 * x1 + _SM2_A) * pow(2 * y1, -1, _SM2_P) % _SM2_P
    else:
        lam = (y2 - y1) * pow(x2 - x1, -1, _SM2_P) % _SM2_P
    x3 = (lam * lam - x1 - x2) % _SM2_P
    y3 = (lam * (x1 - x3) - y1) % _SM2_P
    return (x3, y3)


def _pt_mul(k: int, pt: tuple[int, int] = (_SM2_GX, _SM2_GY)) -> tuple[int, int] | None:
    k %= _SM2_N
    res: tuple[int, int] | None = None
    addend: tuple[int, int] | None = pt
    while k:
        if k & 1:
            res = _pt_add(res, addend)
        addend = _pt_add(addend, addend)
        k >>= 1
    return res


def _int_to_32(x: int) -> bytes:
    return int(x).to_bytes(32, "big")


def sm2_generate_keypair() -> tuple[str, str]:
    """返回 (private_hex_64, public_hex_130_uncompressed_04xy)。"""
    while True:
        d = int.from_bytes(secrets.token_bytes(32), "big")
        if 1 <= d < _SM2_N - 1:
            pub = _pt_mul(d)
            if pub is not None:
                px, py = pub
                return _int_to_32(d).hex(), ("04" + _int_to_32(px).hex() + _int_to_32(py).hex())


def sm2_public_from_private(priv_hex: str) -> str:
    d = int(priv_hex, 16)
    if not (1 <= d < _SM2_N - 1):
        raise ValueError("SM2 私钥超出合法范围")
    pub = _pt_mul(d)
    if pub is None:
        raise ValueError("无效 SM2 公钥")
    return "04" + _int_to_32(pub[0]).hex() + _int_to_32(pub[1]).hex()


def _sm2_za(pub_hex: str, user_id: bytes = _DEFAULT_ID) -> bytes:
    raw = bytes.fromhex(pub_hex)
    if len(raw) == 65 and raw[0] == 4:
        px, py = raw[1:33], raw[33:65]
    elif len(raw) == 64:
        px, py = raw[:32], raw[32:64]
    else:
        raise ValueError("SM2 公钥格式错误")
    entl = (len(user_id) * 8).to_bytes(2, "big")
    parts = (
        entl,
        user_id,
        _int_to_32(_SM2_A),
        _int_to_32(_SM2_B),
        _int_to_32(_SM2_GX),
        _int_to_32(_SM2_GY),
        px,
        py,
    )
    return sm3_digest(b"".join(parts))


def sm2_sign(priv_hex: str, message: bytes, user_id: bytes = _DEFAULT_ID) -> str:
    d = int(priv_hex, 16)
    pub_hex = sm2_public_from_private(priv_hex)
    za = _sm2_za(pub_hex, user_id)
    e = int.from_bytes(sm3_digest(za + message), "big")
    d1_inv = pow(1 + d, -1, _SM2_N)
    while True:
        k = int.from_bytes(secrets.token_bytes(32), "big")
        if not (1 <= k < _SM2_N):
            continue
        pt = _pt_mul(k)
        if pt is None:
            continue
        r = (e + pt[0]) % _SM2_N
        if r == 0 or r + k == _SM2_N:
            continue
        s = (d1_inv * (k - r * d)) % _SM2_N
        if s != 0:
            return _int_to_32(r).hex() + _int_to_32(s).hex()


def sm2_verify(pub_hex: str, message: bytes, sig_hex: str, user_id: bytes = _DEFAULT_ID) -> bool:
    try:
        sig = bytes.fromhex(sig_hex)
        if len(sig) != 64:
            return False
        r = int.from_bytes(sig[:32], "big")
        s = int.from_bytes(sig[32:], "big")
        if not (1 <= r < _SM2_N and 1 <= s < _SM2_N):
            return False
        raw = bytes.fromhex(pub_hex)
        if len(raw) == 65 and raw[0] == 4:
            px, py = int.from_bytes(raw[1:33], "big"), int.from_bytes(raw[33:65], "big")
        elif len(raw) == 64:
            px, py = int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")
        else:
            return False
        if (py * py - (px * px * px + _SM2_A * px + _SM2_B)) % _SM2_P != 0:
            return False
        za = _sm2_za(pub_hex, user_id)
        e = int.from_bytes(sm3_digest(za + message), "big")
        t = (r + s) % _SM2_N
        if t == 0:
            return False
        pt = _pt_add(_pt_mul(s), _pt_mul(t, (px, py)))
        if pt is None:
            return False
        return (e + pt[0]) % _SM2_N == r
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 服务端 SM2 密钥加载/落盘（与数据库分离存放）
# ---------------------------------------------------------------------------

def _instance_dir() -> Path:
    import sys

    cs = sys.modules.get("app.case_store")
    if cs is not None and getattr(cs, "INSTANCE", None) is not None:
        return Path(cs.INSTANCE)
    return Path(os.getenv("POLICE_INSTANCE_DIR", str(config.ROOT / "instance")))


def load_or_create_sm2_keys() -> tuple[str, str]:
    env_priv = os.getenv("POLICE_SM2_PRIVATE_KEY", "").strip()
    if env_priv:
        return env_priv, sm2_public_from_private(env_priv)
    key_path = _instance_dir() / ".sm2_key.json"
    if key_path.is_file():
        try:
            data = json.loads(key_path.read_text(encoding="utf-8"))
            priv = str(data.get("private_hex") or "")
            pub = str(data.get("public_hex") or "")
            if priv and pub:
                return priv, pub
        except (OSError, ValueError):
            pass
    key_path.parent.mkdir(parents=True, exist_ok=True)
    priv, pub = sm2_generate_keypair()
    key_path.write_text(
        json.dumps({"algorithm": "SM2-P256", "private_hex": priv, "public_hex": pub}, indent=2),
        encoding="utf-8",
    )
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass
    return priv, pub


# ---------------------------------------------------------------------------
# RFC 3161 可信时间戳请求构造与预留接口
# ---------------------------------------------------------------------------

def _der_len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def _der_tlv(tag: int, val: bytes) -> bytes:
    return bytes([tag]) + _der_len(len(val)) + val


def build_rfc3161_request(digest_hex: str) -> bytes:
    """构造标准 RFC 3161 TimeStampReq DER 报文（SHA-256 OID 2.16.840.1.101.3.4.2.1）。"""
    digest_bytes = bytes.fromhex(digest_hex)
    sha256_oid = bytes.fromhex("06096086480165030402010500")
    alg_id = _der_tlv(0x30, sha256_oid)
    msg_imprint = _der_tlv(0x30, alg_id + _der_tlv(0x04, digest_bytes))
    version = _der_tlv(0x02, b"\x01")
    nonce_bytes = secrets.token_bytes(8)
    nonce = _der_tlv(0x02, b"\x00" + nonce_bytes if nonce_bytes[0] & 0x80 else nonce_bytes)
    cert_req = _der_tlv(0x01, b"\xff")
    return _der_tlv(0x30, version + msg_imprint + nonce + cert_req)


def request_trusted_timestamp(digest_hex: str) -> dict[str, Any]:
    """向 POLICE_TSA_URL 发送 RFC 3161 请求；未配置时诚实返回未配置状态。"""
    tsa_url = os.getenv("POLICE_TSA_URL", "").strip()
    tsq = build_rfc3161_request(digest_hex)
    if not tsa_url:
        return {
            "configured": False,
            "status": "unconfigured",
            "rfc3161_request_sha256": hashlib.sha256(tsq).hexdigest(),
            "note": "未配置 POLICE_TSA_URL 可信时间戳服务器；已生成标准 RFC 3161 请求摘要，未冒充外部司法时间签章。",
        }
    import requests

    try:
        resp = requests.post(
            tsa_url,
            data=tsq,
            headers={"Content-Type": "application/timestamp-query"},
            timeout=10,
        )
        if resp.ok and resp.content:
            return {
                "configured": True,
                "status": "stamped",
                "tsa_url": tsa_url,
                "stamped_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "token_b64": base64.b64encode(resp.content).decode("ascii"),
                "token_sha256": hashlib.sha256(resp.content).hexdigest(),
            }
        return {
            "configured": True,
            "status": "tsa_error",
            "tsa_url": tsa_url,
            "http_status": resp.status_code,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "configured": True,
            "status": "tsa_unreachable",
            "tsa_url": tsa_url,
            "error": str(exc)[:200],
        }

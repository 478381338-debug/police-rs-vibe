"""方案四回归测试：国密 SM2/SM3/SM4、TOTP MFA、JWT/Refresh 轮换、ABAC 与 S3/STAC 入库。"""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app import auth_tokens, cache, case_store, crypto_gm, db, main, storage, warning_store, yantai_api
from scripts import stac_sync_pipeline


class Plan4SecurityGmProdTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="plan4-sec-"))
        cls.old_db = db.DB_PATH
        cls.old_inst = case_store.INSTANCE
        cls.old_ev = case_store.EVIDENCE_DIR
        cls.old_key = case_store.EVIDENCE_KEY_PATH
        cls.old_st_ev = storage.EVIDENCE_DIR
        cls.old_st_cache = storage.CACHE_DIR

        db.DB_PATH = cls.tmp / "police.db"
        case_store.INSTANCE = cls.tmp
        case_store.EVIDENCE_DIR = cls.tmp / "evidence"
        case_store.EVIDENCE_KEY_PATH = cls.tmp / ".evidence_key"
        storage.EVIDENCE_DIR = cls.tmp / "evidence"
        storage.CACHE_DIR = cls.tmp / "storage_cache"
        case_store.init_db()
        warning_store.sync_events(yantai_api._events("all"))

        cls.env = patch.dict(os.environ, {"POLICE_DEMO_MODE": "1"})
        cls.env.start()
        cls.client = TestClient(main.app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        cls.env.stop()
        db.DB_PATH = cls.old_db
        case_store.INSTANCE = cls.old_inst
        case_store.EVIDENCE_DIR = cls.old_ev
        case_store.EVIDENCE_KEY_PATH = cls.old_key
        storage.EVIDENCE_DIR = cls.old_st_ev
        storage.CACHE_DIR = cls.old_st_cache
        cache.delete("rate:testclient:login")
        cache.delete("rate:unknown:login")
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_sm3_standard_vector_sm4_and_sm2(self):
        # GM/T 0004-2012 标准测试向量: SM3("abc")
        self.assertEqual(
            crypto_gm.sm3_hex(b"abc"),
            "66c7f0f462eeedd9d1f2d46bdc10e4e24167c4875cf2f7a2297da02b8f4ba8e0",
        )
        # SM4-CBC + HMAC-SM3 认证加密与防篡改
        key = b"test-master-key-32-bytes-seed!!!"
        ct = crypto_gm.sm4_encrypt(key, b"sensitive-totp-secret")
        self.assertEqual(crypto_gm.sm4_decrypt(key, ct), b"sensitive-totp-secret")
        tampered = ct[:-2] + ("AA" if not ct.endswith("AA") else "BB")
        with self.assertRaises(ValueError):
            crypto_gm.sm4_decrypt(key, tampered)

        # SM2 签名与验签
        priv, pub = crypto_gm.sm2_generate_keypair()
        msg = b"police-evidence-chain-test"
        sig = crypto_gm.sm2_sign(priv, msg)
        self.assertTrue(crypto_gm.sm2_verify(pub, msg, sig))
        self.assertFalse(crypto_gm.sm2_verify(pub, msg + b"x", sig))

        # RFC 3161 请求构造（未配置外部 TSA 时诚实返回 unconfigured）
        tsa = crypto_gm.request_trusted_timestamp("0" * 64)
        self.assertFalse(tsa["configured"])
        self.assertEqual(tsa["status"], "unconfigured")

    def test_mfa_totp_jwt_refresh_rotation_and_lockout(self):
        user = case_store.create_user(
            "mfa_officer", "MFA测试员", "commander", "StrongPass@2026", region_code="370600"
        )
        # 1. 登录并获取 JWT + Refresh
        r = self.client.post("/api/auth/login", json={"username": "mfa_officer", "password": "StrongPass@2026"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        access1 = body["access_token"]
        refresh1 = body["refresh_token"]

        # 2. 用 Bearer JWT 访问并绑定 TOTP MFA
        enr = self.client.post("/api/auth/mfa/enroll", headers={"Authorization": f"Bearer {access1}"})
        self.assertEqual(enr.status_code, 200)
        secret = enr.json()["secret"]
        code = auth_tokens.current_totp(secret)
        conf = self.client.post(
            "/api/auth/mfa/confirm",
            json={"code": code},
            headers={"Authorization": f"Bearer {access1}"},
        )
        self.assertEqual(conf.status_code, 200)

        # 3. 启用 MFA 后无验证码登录被拒绝
        no_otp = self.client.post("/api/auth/login", json={"username": "mfa_officer", "password": "StrongPass@2026"})
        self.assertEqual(no_otp.status_code, 401)
        self.assertEqual(no_otp.headers.get("x-mfa-required"), "TOTP")

        # 4. 正确 TOTP 登录成功
        with_otp = self.client.post(
            "/api/auth/login",
            json={"username": "mfa_officer", "password": "StrongPass@2026", "totp_code": auth_tokens.current_totp(secret)},
        )
        self.assertEqual(with_otp.status_code, 200)

        # 5. Refresh Token 轮换 + 重放检测吊销整条家族链
        rot = self.client.post("/api/auth/refresh", json={"refresh_token": refresh1})
        self.assertEqual(rot.status_code, 200)
        refresh2 = rot.json()["refresh_token"]
        # 再次使用已吊销的 refresh1（重放攻击）
        replay = self.client.post("/api/auth/refresh", json={"refresh_token": refresh1})
        self.assertEqual(replay.status_code, 401)
        # 连带 refresh2 也应被家族吊销
        after_replay = self.client.post("/api/auth/refresh", json={"refresh_token": refresh2})
        self.assertEqual(after_replay.status_code, 401)

        # 6. 连续错误密码触发防爆破锁定 429
        for _ in range(auth_tokens.LOGIN_MAX_FAILS):
            fail = self.client.post("/api/auth/login", json={"username": "mfa_officer", "password": "WrongPassword!"})
        self.assertEqual(fail.status_code, 429)
        self.assertIn("retry-after", fail.headers)

    def test_abac_region_isolation_and_sm2_evidence_chain(self):
        cmd_laizhou = case_store.create_user(
            "cmd_laizhou", "莱州指挥员", "commander", "Laizhou@2026", region_code="370683"
        )
        cmd_zhaoyuan = case_store.create_user(
            "cmd_zhaoyuan", "招远指挥员", "commander", "Zhaoyuan@2026", region_code="370685"
        )
        admin = case_store.authenticate("admin", "Admin@12345")

        # 用 hotspots.geojson 第一个真实点建案，属于 370683 辖区
        import json
        hs = json.loads((Path(__file__).resolve().parents[1] / "data" / "hotspots.geojson").read_text(encoding="utf-8"))
        hid = hs["features"][0]["properties"]["id"]
        c_lz = case_store.create_case(cmd_laizhou, "hotspot", hid, "莱州辖区核查", None, None, None, region_code="370683")

        # 莱州指挥员可见，招远指挥员（同为 commander 角色但辖区不同）被 ABAC 拒绝，admin 可跨区可见
        self.assertTrue(case_store.can_view(cmd_laizhou, c_lz))
        self.assertFalse(case_store.can_view(cmd_zhaoyuan, c_lz))
        with self.assertRaises(PermissionError):
            case_store.get_case(c_lz["id"], cmd_zhaoyuan)
        self.assertEqual(case_store.get_case(c_lz["id"], admin)["id"], c_lz["id"])

        # 上传证据并验证 SHA-256 + SM3 + SM2 签名深度校验
        ev = case_store._add_bytes_evidence(
            cmd_laizhou, c_lz["id"], "field.txt", b"evidence-sm2-sm3-payload",
            "text/plain", "现场取证", 120.23, 37.14,
        )
        self.assertTrue(ev["sm3"])
        report = case_store.evidence_chain_report(c_lz["id"], cmd_laizhou, deep=True)
        self.assertTrue(report["valid"])
        self.assertTrue(report["chain"]["sm2_valid"])
        self.assertTrue(report["items"][0]["file_ok"])
        self.assertEqual(report["items"][0]["actual_sm3"], ev["sm3"])

    def test_s3_storage_driver_and_stac_ingest(self):
        # 1. S3/MinIO SigV4 存储驱动验证（Mock HTTP）
        old_b, old_bk, old_ep, old_ak, old_sk = (
            storage.BACKEND, storage.S3_BUCKET, storage.S3_ENDPOINT, storage.S3_AK, storage.S3_SK
        )
        storage.BACKEND = "s3"
        storage.S3_BUCKET = "police-evidence"
        storage.S3_ENDPOINT = "http://minio:9000"
        storage.S3_AK = "ak"
        storage.S3_SK = "sk"
        store_map: dict[str, bytes] = {}

        def fake_req(method, url, headers=None, data=None, timeout=30):
            resp = MagicMock()
            if method == "PUT":
                store_map[url] = data or b""
                resp.status_code = 200
            elif method == "HEAD":
                resp.status_code = 200 if url in store_map else 404
            elif method == "GET":
                resp.status_code = 200 if url in store_map else 404
                resp.content = store_map.get(url, b"")
            elif method == "DELETE":
                store_map.pop(url, None)
                resp.status_code = 204
            resp.text = ""
            return resp

        try:
            with patch("app.storage.requests.request", side_effect=fake_req):
                uri = storage.put_bytes("CASE-S3", "test.bin", b"minio-bytes")
                self.assertTrue(uri.startswith("s3://police-evidence/"))
                self.assertTrue(storage.exists(uri))
                mat = storage.materialize(uri)
                self.assertEqual(mat.read_bytes(), b"minio-bytes")
                storage.delete(uri)
                self.assertFalse(storage.exists(uri))
        finally:
            storage.BACKEND, storage.S3_BUCKET, storage.S3_ENDPOINT, storage.S3_AK, storage.S3_SK = (
                old_b, old_bk, old_ep, old_ak, old_sk
            )

        # 2. STAC 过滤后自动入库（幂等 + 仅入库未抑制候选）
        filtered_dir = Path(__file__).resolve().parents[1] / "data" / "yantai_rs" / "p07_runs" / "20261201_filtered"
        res1 = stac_sync_pipeline.ingest_filtered_patches(filtered_dir, max_ingest=2)
        self.assertEqual(res1["created_count"], 2)
        res2 = stac_sync_pipeline.ingest_filtered_patches(filtered_dir, max_ingest=2)
        self.assertEqual(res2["created_count"], 0)
        self.assertEqual(res2["skipped_duplicate_count"], 2)


if __name__ == "__main__":
    unittest.main()

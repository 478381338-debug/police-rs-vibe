import time
import unittest

from app import cache, security


class CacheTest(unittest.TestCase):
    def setUp(self):
        for key in ("test:counter", "test:json", "lock:test-lock", "rate:login:203.0.113.77"):
            cache.delete(key)
        cache.release_lock("test-lock", "stale")

    def test_counter_expires(self):
        self.assertEqual(cache.incr("test:counter", 1), 1)
        self.assertEqual(cache.incr("test:counter", 1), 2)
        time.sleep(1.05)
        self.assertEqual(cache.incr("test:counter", 1), 1)

    def test_json_roundtrip(self):
        cache.set_json("test:json", {"ok": True, "items": [1, 2]}, 30)
        self.assertEqual(cache.get_json("test:json"), {"ok": True, "items": [1, 2]})
        cache.delete("test:json")
        self.assertIsNone(cache.get_json("test:json"))

    def test_lock_is_exclusive(self):
        token = cache.acquire_lock("test-lock", 5)
        self.assertIsNotNone(token)
        self.assertIsNone(cache.acquire_lock("test-lock", 5))
        cache.release_lock("test-lock", "wrong-token")
        self.assertIsNone(cache.acquire_lock("test-lock", 5))
        cache.release_lock("test-lock", token)
        again = cache.acquire_lock("test-lock", 5)
        self.assertIsNotNone(again)
        cache.release_lock("test-lock", again)

    def test_rate_limit_uses_shared_counter(self):
        key = ("203.0.113.77", "login")
        for _ in range(10):
            allowed, _ = security._allow(key, 10, 60)
            self.assertTrue(allowed)
        allowed, retry = security._allow(key, 10, 60)
        self.assertFalse(allowed)
        self.assertGreaterEqual(retry, 1)


if __name__ == "__main__":
    unittest.main()
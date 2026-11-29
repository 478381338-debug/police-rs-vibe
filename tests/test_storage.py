import tempfile
import unittest
from pathlib import Path

from app import storage


class LocalStorageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_backend = storage.BACKEND
        self.old_evidence = storage.EVIDENCE_DIR
        self.old_cache = storage.CACHE_DIR
        storage.BACKEND = "local"
        storage.EVIDENCE_DIR = Path(self.tmp.name) / "evidence"
        storage.CACHE_DIR = Path(self.tmp.name) / "cache"

    def tearDown(self):
        storage.BACKEND = self.old_backend
        storage.EVIDENCE_DIR = self.old_evidence
        storage.CACHE_DIR = self.old_cache
        self.tmp.cleanup()

    def test_put_and_materialize(self):
        data = b"evidence-bytes"
        stored = storage.put_bytes("CASE-TEST", "a.txt", data)
        path = storage.materialize(stored)
        self.assertEqual(path.read_bytes(), data)
        self.assertTrue(storage.exists(stored))
        self.assertTrue(storage.health()["ok"])
        storage.delete(stored)
        self.assertFalse(storage.exists(stored))

    def test_rejects_path_outside_evidence_dir(self):
        with self.assertRaises(PermissionError):
            storage.materialize("../outside.txt")


if __name__ == "__main__":
    unittest.main()
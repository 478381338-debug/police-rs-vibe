import unittest

from app import cache
from app import main


class GateCacheTest(unittest.TestCase):
    KEY = "203.0.113.88|gate-test"

    def setUp(self):
        cache.delete(f"gate:{self.KEY}")

    def tearDown(self):
        cache.delete(f"gate:{self.KEY}")

    def test_failures_lock_and_clear(self):
        self.assertEqual(main._gate_lock_left(self.KEY), 0)
        for _ in range(main._GATE_MAX_FAILS):
            main._gate_note_failure(self.KEY)
        self.assertGreater(main._gate_lock_left(self.KEY), 0)
        main._gate_clear_failures(self.KEY)
        self.assertEqual(main._gate_lock_left(self.KEY), 0)


if __name__ == "__main__":
    unittest.main()
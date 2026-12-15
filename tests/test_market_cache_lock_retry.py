from __future__ import annotations

import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import duckdb

from app.services.market_cache_store import MarketCacheStore

# Another process opens the file read-write, says so, holds it for a while.
HOLDER = """
import sys, time, duckdb
connection = duckdb.connect(sys.argv[1])
print("held", flush=True)
time.sleep(float(sys.argv[2]))
connection.close()
"""


class LockRetryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "cache.duckdb"
        MarketCacheStore(self.path)  # writer creates the schema

    def tearDown(self):
        self.directory.cleanup()

    def hold(self, seconds: float) -> subprocess.Popen:
        process = subprocess.Popen(
            [sys.executable, "-c", HOLDER, str(self.path), str(seconds)], stdout=subprocess.PIPE, text=True,
        )
        self.assertEqual(process.stdout.readline().strip(), "held")
        self.addCleanup(process.wait)
        return process

    def test_a_brief_hold_by_the_other_instance_is_waited_out(self):
        reader = MarketCacheStore(self.path, read_only=True)
        self.hold(0.3)
        started = time.monotonic()
        self.assertEqual(reader.get_trading_calendar_dates(), [])
        self.assertGreater(time.monotonic() - started, 0.1)

    def test_a_long_hold_still_surfaces_as_an_error(self):
        reader = MarketCacheStore(self.path, read_only=True)
        self.hold(2.0)
        with patch.object(MarketCacheStore, "LOCK_RETRY_DELAYS", (0.01, 0.01)):
            with self.assertRaises(duckdb.IOException):
                reader.get_trading_calendar_dates()


if __name__ == "__main__":
    unittest.main()

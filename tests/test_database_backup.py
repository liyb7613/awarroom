import tempfile
import unittest
from pathlib import Path

import duckdb

from app.services.database_backup import DatabaseBackupManager


class DatabaseBackupManagerTests(unittest.TestCase):
    def test_create_and_restore_full_database_baseline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "project.duckdb"
            with duckdb.connect(str(database)) as connection:
                connection.execute("CREATE TABLE opening_positions(value INTEGER)")
                connection.execute("CREATE TABLE trade_executions(value INTEGER)")
                connection.execute("CREATE TABLE daily_operation_plans(value INTEGER)")
                connection.execute("INSERT INTO opening_positions VALUES (300)")
            manager = DatabaseBackupManager(database, root / "backups")
            status = manager.create_baseline()
            self.assertTrue(status["available"])
            with duckdb.connect(str(database)) as connection:
                connection.execute("UPDATE opening_positions SET value=800")
                connection.execute("INSERT INTO trade_executions VALUES (1)")
            recovery = manager.restore_baseline()
            self.assertTrue(recovery.exists())
            with duckdb.connect(str(database), read_only=True) as connection:
                self.assertEqual(connection.execute("SELECT value FROM opening_positions").fetchone()[0], 300)
                self.assertEqual(connection.execute("SELECT count(*) FROM trade_executions").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import os
import shutil
import threading
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb


SHANGHAI = ZoneInfo("Asia/Shanghai")


class DatabaseBackupManager:
    """Create and atomically restore a full project-database test baseline."""

    def __init__(self, database_path: Path, backup_dir: Path):
        self.database_path = database_path
        self.backup_dir = backup_dir
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self.baseline_path = self.backup_dir / "manual-test-baseline.duckdb"
        self._lock = threading.RLock()

    @staticmethod
    def _validate(path: Path) -> None:
        if not path.exists() or path.stat().st_size == 0:
            raise ValueError("备份文件不存在或为空")
        with duckdb.connect(str(path), read_only=True) as connection:
            tables = {row[0] for row in connection.execute("SHOW TABLES").fetchall()}
        required = {"opening_positions", "trade_executions", "daily_operation_plans"}
        missing = sorted(required - tables)
        if missing:
            raise ValueError(f"备份文件缺少必要数据表：{', '.join(missing)}")

    def _checkpoint(self) -> None:
        with duckdb.connect(str(self.database_path)) as connection:
            connection.execute("CHECKPOINT")

    def status(self) -> dict:
        if not self.baseline_path.exists():
            return {"available": False, "saved_at": None, "size_mb": 0.0, "filename": self.baseline_path.name}
        self._validate(self.baseline_path)
        modified = datetime.fromtimestamp(self.baseline_path.stat().st_mtime, tz=SHANGHAI)
        return {
            "available": True,
            "saved_at": modified.strftime("%Y-%m-%d %H:%M:%S"),
            "size_mb": round(self.baseline_path.stat().st_size / 1024 / 1024, 2),
            "filename": self.baseline_path.name,
        }

    def create_baseline(self) -> dict:
        with self._lock:
            self._checkpoint()
            temporary = self.backup_dir / ".manual-test-baseline.tmp"
            shutil.copy2(self.database_path, temporary)
            self._validate(temporary)
            os.replace(temporary, self.baseline_path)
            return self.status()

    def restore_baseline(self) -> Path:
        with self._lock:
            self._validate(self.baseline_path)
            self._checkpoint()
            timestamp = datetime.now(SHANGHAI).strftime("%Y%m%d-%H%M%S-%f")
            recovery_path = self.backup_dir / f"before-manual-restore-{timestamp}.duckdb"
            shutil.copy2(self.database_path, recovery_path)
            self._validate(recovery_path)
            temporary = self.database_path.with_suffix(".restore.tmp")
            shutil.copy2(self.baseline_path, temporary)
            self._validate(temporary)
            os.replace(temporary, self.database_path)
            return recovery_path

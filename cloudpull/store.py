"""任务模型与持久化存储（SQLite，标准库，无需额外依赖）。"""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

PENDING = "pending"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
SKIPPED = "skipped"
CANCELED = "canceled"

ACTIVE_STATES = {PENDING, RUNNING}
TERMINAL_STATES = {DONE, FAILED, SKIPPED, CANCELED}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    provider      TEXT NOT NULL,
    remote_path   TEXT NOT NULL,
    dest          TEXT NOT NULL,
    size          INTEGER NOT NULL DEFAULT 0,
    status        TEXT NOT NULL DEFAULT 'pending',
    attempts      INTEGER NOT NULL DEFAULT 0,
    downloaded    INTEGER NOT NULL DEFAULT 0,
    url           TEXT NOT NULL DEFAULT '',
    headers       TEXT NOT NULL DEFAULT '{}',
    hash_type     TEXT NOT NULL DEFAULT '',
    hash_value    TEXT NOT NULL DEFAULT '',
    sha256        TEXT NOT NULL DEFAULT '',
    error         TEXT NOT NULL DEFAULT '',
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE UNIQUE INDEX IF NOT EXISTS uq_tasks_provider_path_dest ON tasks(provider, remote_path, dest);
"""


@dataclass
class DownloadTask:
    id: int | None
    provider: str
    remote_path: str
    dest: str
    size: int = 0
    status: str = PENDING
    attempts: int = 0
    downloaded: int = 0
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    hash_type: str = ""
    hash_value: str = ""
    sha256: str = ""
    error: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class TaskStore:
    """SQLite 任务持久化，线程安全（每次操作独立连接 + 互斥锁）。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ write
    def add(self, task: DownloadTask) -> DownloadTask:
        now = time.time()
        task.created_at = task.created_at or now
        task.updated_at = now
        import json

        with self._lock:
            cur = self._conn.execute(
                """INSERT OR IGNORE INTO tasks
                   (provider, remote_path, dest, size, status, attempts, downloaded, url, headers,
                    hash_type, hash_value, sha256, error, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    task.provider, task.remote_path, task.dest, task.size, task.status, task.attempts,
                    task.downloaded, task.url, json.dumps(task.headers, ensure_ascii=False),
                    task.hash_type, task.hash_value, task.sha256, task.error, task.created_at, now,
                ),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                row = self._conn.execute(
                    "SELECT * FROM tasks WHERE provider=? AND remote_path=? AND dest=?",
                    (task.provider, task.remote_path, task.dest),
                ).fetchone()
                return _row_to_task(row)
            task.id = int(cur.lastrowid)
            return task

    def update(self, task_id: int, **fields: Any) -> None:
        import json

        if not fields:
            return
        if "headers" in fields:
            fields["headers"] = json.dumps(fields["headers"], ensure_ascii=False)
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        with self._lock:
            self._conn.execute(f"UPDATE tasks SET {cols} WHERE id=?", (*fields.values(), task_id))
            self._conn.commit()

    def set_status(self, task_id: int, status: str, *, error: str = "", downloaded: int | None = None,
                   bump_attempts: bool = False) -> None:
        fields: dict[str, Any] = {"status": status}
        if error:
            fields["error"] = error
        if downloaded is not None:
            fields["downloaded"] = downloaded
        if bump_attempts:
            with self._lock:
                row = self._conn.execute("SELECT attempts FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row:
                fields["attempts"] = int(row["attempts"]) + 1
        self.update(task_id, **fields)

    def requeue_running(self) -> int:
        """进程启动时把上次残留的 running 任务重置为 pending。"""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE tasks SET status=? , updated_at=? WHERE status=?", (PENDING, time.time(), RUNNING)
            )
            self._conn.commit()
            return cur.rowcount

    def reset_failed(self) -> int:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE tasks SET status=?, attempts=0, error='', updated_at=? WHERE status=?",
                (PENDING, time.time(), FAILED),
            )
            self._conn.commit()
            return cur.rowcount

    def clear(self, statuses: tuple[str, ...] | None = None) -> int:
        with self._lock:
            if statuses:
                marks = ",".join("?" for _ in statuses)
                cur = self._conn.execute(f"DELETE FROM tasks WHERE status IN ({marks})", statuses)
            else:
                cur = self._conn.execute("DELETE FROM tasks")
            self._conn.commit()
            return cur.rowcount

    # ------------------------------------------------------------------- read
    def get(self, task_id: int) -> DownloadTask | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return _row_to_task(row) if row else None

    def list(self, statuses: tuple[str, ...] | None = None, *, limit: int = 500) -> list[DownloadTask]:
        sql = "SELECT * FROM tasks"
        params: list[Any] = []
        if statuses:
            marks = ",".join("?" for _ in statuses)
            sql += f" WHERE status IN ({marks})"
            params.extend(statuses)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [_row_to_task(r) for r in rows]

    def counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute("SELECT status, COUNT(*) AS n FROM tasks GROUP BY status").fetchall()
        return {r["status"]: int(r["n"]) for r in rows}

    def unfinished(self) -> list[DownloadTask]:
        return self.list((PENDING, RUNNING), limit=100000)


def _row_to_task(row: sqlite3.Row) -> DownloadTask:
    import json

    data = dict(row)
    try:
        headers = json.loads(data.get("headers") or "{}")
    except json.JSONDecodeError:
        headers = {}
    data["headers"] = headers if isinstance(headers, dict) else {}
    return DownloadTask(**data)

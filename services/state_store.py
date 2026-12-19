import asyncio
import logging
import os
import sqlite3
import tempfile
import threading
from contextlib import closing
from pathlib import Path
from typing import Generic, List, Optional, Sequence, Type, TypeVar
from pydantic import BaseModel
import config

logger = logging.getLogger(__name__)

T = TypeVar('T', bound=BaseModel)

_db_locks: dict[str, threading.Lock] = {}
_db_locks_guard = threading.Lock()


def _get_db_lock(db_path: Path) -> threading.Lock:
    key = str(db_path.resolve())
    with _db_locks_guard:
        lock = _db_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _db_locks[key] = lock
        return lock


class TypedStateStore(Generic[T]):
    def __init__(self, model_cls: Type[T], subdir: str):
        self.model_cls = model_cls
        self.subdir = subdir

    def _get_dir(self) -> Path:
        p = Path(config.STATE_DIR) / self.subdir
        p.mkdir(parents=True, exist_ok=True)
        return p

    def _get_filename(self, key: str) -> str:
        return f"{key}.json" if not key.endswith(".json") else key

    def get(self, key: str) -> Optional[T]:
        file_path = self._get_dir() / self._get_filename(key)
        if not file_path.exists():
            return None
        try:
            return self.model_cls.model_validate_json(file_path.read_text(encoding="utf-8"))
        except Exception as e:
            logger.error(f"Failed to load state {key} from {self.subdir}: {e}")
            return None

    async def get_async(self, key: str) -> Optional[T]:
        return await asyncio.to_thread(self.get, key)

    def put(self, key: str, obj: T) -> None:
        target_dir = self._get_dir()
        file_path = target_dir / self._get_filename(key)
        payload = obj.model_dump_json(indent=2)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{file_path.name}.", suffix=".tmp", dir=str(target_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
            os.replace(tmp_name, file_path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    async def put_async(self, key: str, obj: T) -> None:
        await asyncio.to_thread(self.put, key, obj)

    def delete(self, key: str) -> None:
        file_path = self._get_dir() / self._get_filename(key)
        if file_path.exists():
            file_path.unlink()

    async def delete_async(self, key: str) -> None:
        await asyncio.to_thread(self.delete, key)

    def list_all(self) -> List[T]:
        items = []
        d = self._get_dir()
        if not d.exists():
            return items
        for file_path in d.glob("*.json"):
            if file_path.is_file():
                key = file_path.name[:-5]
                obj = self.get(key)
                if obj:
                    items.append(obj)
        return items

    async def list_all_async(self) -> List[T]:
        return await asyncio.to_thread(self.list_all)


class SQLiteStateStore(Generic[T]):
    """Indexed SQLite-backed store with transparent legacy JSON dir import."""

    def __init__(
        self,
        model_cls: Type[T],
        db_subpath: str,
        namespace: str,
        legacy_subdir: str | None = None,
    ):
        self.model_cls = model_cls
        self.db_subpath = db_subpath
        self.namespace = namespace
        self.legacy_subdir = legacy_subdir
        self._initialized_dbs: set[str] = set()

    def _db_path(self) -> Path:
        p = Path(config.STATE_DIR) / self.db_subpath
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def _connect(self, db_path: Path) -> sqlite3.Connection:
        conn = sqlite3.connect(str(db_path), timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _ensure_ready(self) -> Path:
        db_path = self._db_path()
        cache_key = f"{db_path}::{self.namespace}"
        if cache_key in self._initialized_dbs and db_path.exists():
            return db_path

        with _get_db_lock(db_path):
            with closing(self._connect(db_path)) as conn:
                with conn:
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS state_items (
                            namespace TEXT NOT NULL,
                            key TEXT NOT NULL,
                            data TEXT NOT NULL,
                            message_id INTEGER,
                            status TEXT,
                            PRIMARY KEY (namespace, key)
                        )
                        """
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_state_msg ON state_items(namespace, message_id)"
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_state_status ON state_items(namespace, status)"
                    )

                    if self.legacy_subdir:
                        row = conn.execute(
                            "SELECT 1 FROM state_items WHERE namespace = ? LIMIT 1",
                            (self.namespace,),
                        ).fetchone()
                        if row is None:
                            legacy_dir = Path(config.STATE_DIR) / self.legacy_subdir
                            if legacy_dir.exists():
                                batch_rows = []
                                for jp in sorted(legacy_dir.glob("*.json")):
                                    if jp.stem == "latest_paper":
                                        continue
                                    try:
                                        obj = self.model_cls.model_validate_json(jp.read_text(encoding="utf-8"))
                                        batch_rows.append((
                                            self.namespace,
                                            jp.stem,
                                            obj.model_dump_json(),
                                            getattr(obj, "message_id", None),
                                            getattr(obj, "status", None),
                                        ))
                                    except Exception as e:
                                        logger.warning(f"Skipping malformed legacy state {jp}: {e}")
                                if batch_rows:
                                    conn.executemany(
                                        """
                                        INSERT OR IGNORE INTO state_items (namespace, key, data, message_id, status)
                                        VALUES (?, ?, ?, ?, ?)
                                        """,
                                        batch_rows,
                                    )
                                    logger.info(
                                        f"Auto-imported {len(batch_rows)} legacy JSON records into {self.namespace}."
                                    )
            self._initialized_dbs.add(cache_key)
        return db_path

    def get(self, key: str) -> Optional[T]:
        db_path = self._ensure_ready()
        with closing(self._connect(db_path)) as conn:
            row = conn.execute(
                "SELECT data FROM state_items WHERE namespace = ? AND key = ?",
                (self.namespace, key),
            ).fetchone()
        if not row:
            return None
        try:
            return self.model_cls.model_validate_json(row[0])
        except Exception as e:
            logger.error(f"Failed to parse state {key} in {self.namespace}: {e}")
            return None

    async def get_async(self, key: str) -> Optional[T]:
        return await asyncio.to_thread(self.get, key)

    def get_by_message_id(self, message_id: int) -> Optional[T]:
        db_path = self._ensure_ready()
        with closing(self._connect(db_path)) as conn:
            row = conn.execute(
                "SELECT data FROM state_items WHERE namespace = ? AND message_id = ? LIMIT 1",
                (self.namespace, message_id),
            ).fetchone()
        if not row:
            return None
        try:
            return self.model_cls.model_validate_json(row[0])
        except Exception as e:
            logger.error(f"Failed to parse state for message_id={message_id} in {self.namespace}: {e}")
            return None

    async def get_by_message_id_async(self, message_id: int) -> Optional[T]:
        return await asyncio.to_thread(self.get_by_message_id, message_id)

    def put(self, key: str, obj: T) -> None:
        db_path = self._ensure_ready()
        payload = obj.model_dump_json()
        msg_id = getattr(obj, "message_id", None)
        status = getattr(obj, "status", None)
        with closing(self._connect(db_path)) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO state_items (namespace, key, data, message_id, status)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(namespace, key) DO UPDATE SET
                        data = excluded.data,
                        message_id = excluded.message_id,
                        status = excluded.status
                    """,
                    (self.namespace, key, payload, msg_id, status),
                )

    async def put_async(self, key: str, obj: T) -> None:
        await asyncio.to_thread(self.put, key, obj)

    def delete(self, key: str) -> None:
        db_path = self._ensure_ready()
        with closing(self._connect(db_path)) as conn:
            with conn:
                conn.execute(
                    "DELETE FROM state_items WHERE namespace = ? AND key = ?",
                    (self.namespace, key),
                )

    async def delete_async(self, key: str) -> None:
        await asyncio.to_thread(self.delete, key)

    def list_all(self) -> List[T]:
        db_path = self._ensure_ready()
        with closing(self._connect(db_path)) as conn:
            rows = conn.execute(
                "SELECT data FROM state_items WHERE namespace = ?",
                (self.namespace,),
            ).fetchall()
        items: List[T] = []
        for (raw,) in rows:
            try:
                items.append(self.model_cls.model_validate_json(raw))
            except Exception as e:
                logger.warning(f"Skipping corrupted row in {self.namespace}: {e}")
        return items

    async def list_all_async(self) -> List[T]:
        return await asyncio.to_thread(self.list_all)

    def list_by_status(self, statuses: Sequence[str]) -> List[T]:
        if not statuses:
            return []
        db_path = self._ensure_ready()
        placeholders = ",".join("?" for _ in statuses)
        sql = f"SELECT data FROM state_items WHERE namespace = ? AND status IN ({placeholders})"
        with closing(self._connect(db_path)) as conn:
            rows = conn.execute(sql, (self.namespace, *statuses)).fetchall()
        items: List[T] = []
        for (raw,) in rows:
            try:
                items.append(self.model_cls.model_validate_json(raw))
            except Exception as e:
                logger.warning(f"Skipping corrupted row in {self.namespace}: {e}")
        return items

    async def list_by_status_async(self, statuses: Sequence[str]) -> List[T]:
        return await asyncio.to_thread(self.list_by_status, list(statuses))

    def count(self) -> int:
        db_path = self._ensure_ready()
        with closing(self._connect(db_path)) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM state_items WHERE namespace = ?",
                (self.namespace,),
            ).fetchone()
        return int(row[0]) if row else 0

    async def count_async(self) -> int:
        return await asyncio.to_thread(self.count)

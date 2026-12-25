import os
import json
import logging
import tempfile
import threading
from contextlib import contextmanager
from models.library import LibraryEntry, TIER_RANKS
import config

logger = logging.getLogger(__name__)


class ContextLibrary:
    _instance = None
    _singleton_lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
        with cls._singleton_lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._initialized = False
                cls._instance._lock = threading.RLock()
            return cls._instance

    def __init__(self):
        with self._lock:
            expected = os.path.join(config.LIBRARY_BASE_DIR, "library.json")
            if self._initialized and self.filepath == expected:
                return

            self.filepath = expected
            self.entries: dict[str, LibraryEntry] = {}
            self._loaded_mtime_ns: int | None = None
            self._batch_depth: int = 0
            self._dirty: bool = False
            self._load()
            self._initialized = True

    def _current_mtime_ns(self) -> int | None:
        try:
            return os.stat(self.filepath).st_mtime_ns
        except FileNotFoundError:
            return None

    def _load(self):
        with self._lock:
            self.entries = {}
            if os.path.exists(self.filepath):
                try:
                    with open(self.filepath, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        for k, v in data.items():
                            try:
                                self.entries[k] = LibraryEntry(**v)
                            except Exception as e:
                                logger.warning(f"Dropped malformed library entry {k}: {e}")
                    self._loaded_mtime_ns = self._current_mtime_ns()
                except Exception as e:
                    logger.error(f"Error loading ContextLibrary: {e}")
            else:
                self._loaded_mtime_ns = None

    def _reload_if_changed(self):
        with self._lock:
            expected = os.path.join(config.LIBRARY_BASE_DIR, "library.json")
            if expected != self.filepath:
                self.filepath = expected
                self._load()
                return
            if self._batch_depth > 0:
                return
            disk_mtime = self._current_mtime_ns()
            if disk_mtime != self._loaded_mtime_ns:
                self._load()

    def _save(self):
        with self._lock:
            parent = os.path.dirname(self.filepath)
            os.makedirs(parent, exist_ok=True)
            payload = json.dumps(
                {k: v.model_dump(exclude_none=True) for k, v in self.entries.items()},
                indent=2,
            )
            fd, tmp_path = tempfile.mkstemp(prefix=".library.", suffix=".tmp", dir=parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(payload)
                os.replace(tmp_path, self.filepath)
                self._loaded_mtime_ns = self._current_mtime_ns()
                self._dirty = False
            except Exception:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
                raise

    @contextmanager
    def batch(self):
        with self._lock:
            self._reload_if_changed()
            self._batch_depth += 1
        try:
            yield self
        finally:
            with self._lock:
                self._batch_depth -= 1
                if self._batch_depth == 0 and self._dirty:
                    self._save()

    def get(self, entry_id: str) -> LibraryEntry | None:
        with self._lock:
            self._reload_if_changed()
            return self.entries.get(entry_id)

    def find_by_external_id(self, external_id: str) -> LibraryEntry | None:
        with self._lock:
            self._reload_if_changed()
            for entry in self.entries.values():
                if entry.external_id == external_id:
                    return entry
            return None

    def query(self, category_tags=None, source_type=None, since=None, max_tier=None):
        with self._lock:
            self._reload_if_changed()
            results = list(self.entries.values())
        if category_tags:
            results = [e for e in results if e.category_tag in category_tags]
        if source_type:
            results = [e for e in results if e.source_type == source_type]
        if since:
            results = [e for e in results if e.date >= since]
        if max_tier:
            max_rank = TIER_RANKS.get(max_tier, TIER_RANKS["ec"])
            results = [
                e for e in results
                if TIER_RANKS.get(e.audience_tier, TIER_RANKS["ec"]) <= max_rank
            ]
        return sorted(results, key=lambda x: x.date, reverse=True)

    def add_or_update(self, entry_id, **kwargs):
        with self._lock:
            self._reload_if_changed()
            src_candidate = kwargs.get("source_path")
            if src_candidate and kwargs.get("token_count") is None:
                try:
                    if os.path.isfile(src_candidate):
                        kwargs["token_count"] = max(1, os.path.getsize(src_candidate) // 4)
                except OSError:
                    pass
            if entry_id in self.entries:
                entry = self.entries[entry_id]
                for k, v in kwargs.items():
                    if hasattr(entry, k):
                        setattr(entry, k, v)
                if entry.token_count is None and entry.source_path:
                    try:
                        if os.path.isfile(entry.source_path):
                            entry.token_count = max(1, os.path.getsize(entry.source_path) // 4)
                    except OSError:
                        pass
                if "excluded" in kwargs and not kwargs["excluded"]:
                    entry.exclusion_reason = None
            else:
                kwargs["id"] = entry_id
                if "title" not in kwargs:
                    kwargs["title"] = "Untitled"
                if "date" not in kwargs:
                    kwargs["date"] = "1970-01-01"
                if "source_type" not in kwargs:
                    kwargs["source_type"] = "unknown"
                if "category_tag" not in kwargs:
                    kwargs["category_tag"] = "uncategorized"
                self.entries[entry_id] = LibraryEntry(**kwargs)

            if self._batch_depth > 0:
                self._dirty = True
            else:
                self._save()

    def delete(self, entry_id: str) -> bool:
        with self._lock:
            self._reload_if_changed()
            if entry_id not in self.entries:
                return False
            del self.entries[entry_id]
            if self._batch_depth > 0:
                self._dirty = True
            else:
                self._save()
            return True

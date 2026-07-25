"""
Storage for columnar BASE FILES — the durable half of the truth model.

The base file (Parquet) is truth, not a cache, so where it lives is a real
decision (durability + multi-device). This module hides that behind one
interface so the ingest/read paths never care:

    put(local_path, key) -> url          # publish a freshly built base file
    readable_path(url)   -> local path   # a path DuckDB can open

`LocalBaseFileStore` is the default and needs no external setup. A Supabase
Storage backend plugs in behind the same interface without touching callers —
see `SupabaseBaseFileStore` (not wired up until the bucket/credentials exist).

URLs are opaque to callers; only the store interprets them.
"""
from __future__ import annotations

import os
import shutil
from abc import ABC, abstractmethod

# Where local base files live. Overridable so deployments can point at a mounted
# volume rather than the repo working directory.
BASE_FILES_DIR = os.getenv("BASE_FILES_DIR", "base_files")

LOCAL_SCHEME = "local://"


class BaseFileStore(ABC):
    @abstractmethod
    def put(self, local_path: str, key: str) -> str:
        """Publish `local_path` under `key`. Returns the storage URL."""

    @abstractmethod
    def readable_path(self, url: str) -> str:
        """Return a local filesystem path DuckDB can read (downloading if remote)."""

    @abstractmethod
    def delete(self, url: str) -> None:
        """Best-effort removal. Must never raise for an already-missing file."""


class LocalBaseFileStore(BaseFileStore):
    """Base files on the server's own disk.

    Fine for single-server development. NOT durable and NOT multi-device — swap
    to an object-store backend before this holds anything a user cares about.
    """

    def __init__(self, root: str = BASE_FILES_DIR):
        self.root = root

    def _abs(self, key: str) -> str:
        return os.path.join(self.root, key)

    def put(self, local_path: str, key: str) -> str:
        dest = self._abs(key)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        # Same-filesystem move is atomic-ish and avoids copying a large file;
        # fall back to copy when src and dest are on different volumes.
        try:
            os.replace(local_path, dest)
        except OSError:
            shutil.copyfile(local_path, dest)
            try:
                os.remove(local_path)
            except OSError:
                pass
        return f"{LOCAL_SCHEME}{key}"

    def readable_path(self, url: str) -> str:
        if not url.startswith(LOCAL_SCHEME):
            raise ValueError(f"not a local base-file url: {url!r}")
        return self._abs(url[len(LOCAL_SCHEME):])

    def delete(self, url: str) -> None:
        try:
            os.remove(self.readable_path(url))
        except (OSError, ValueError):
            pass


class SupabaseBaseFileStore(BaseFileStore):
    """Base files in Supabase Storage — durable and multi-device.

    NOT wired up yet: needs a bucket plus service credentials. Reads download to
    a local cache because DuckDB reads the Parquet from a path. Left explicit
    rather than silently falling back to local, so the storage decision is made
    deliberately and never by accident.
    """

    def __init__(self, bucket: str, cache_dir: str = ".base_file_cache"):
        self.bucket = bucket
        self.cache_dir = cache_dir

    def put(self, local_path: str, key: str) -> str:  # pragma: no cover
        raise NotImplementedError("Supabase base-file storage not configured yet")

    def readable_path(self, url: str) -> str:  # pragma: no cover
        raise NotImplementedError("Supabase base-file storage not configured yet")

    def delete(self, url: str) -> None:  # pragma: no cover
        raise NotImplementedError("Supabase base-file storage not configured yet")


_store: BaseFileStore | None = None


def get_base_file_store() -> BaseFileStore:
    """Process-wide store. Selected by BASE_FILE_STORE env (local | supabase)."""
    global _store
    if _store is None:
        backend = os.getenv("BASE_FILE_STORE", "local").lower()
        if backend == "supabase":
            _store = SupabaseBaseFileStore(bucket=os.getenv("SUPABASE_BASE_BUCKET", "base-files"))
        else:
            _store = LocalBaseFileStore()
    return _store

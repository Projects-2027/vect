from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import tarfile
import threading
import tempfile
import zlib
import time
import zipfile
from pathlib import Path
from typing import Any

from .errors import NotFoundError, TooLargeError, ValidationError
from .storage import Store


class SnapshotManager:
    def __init__(self, store: Store, snapshot_dir: str, max_snapshot_bytes: int):
        self.store = store
        self.snapshot_dir = Path(snapshot_dir).expanduser().resolve()
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        self.max_snapshot_bytes = max_snapshot_bytes
        self._create_lock = threading.Lock()

    @staticmethod
    def _snapshot_format(path: Path) -> str:
        if zipfile.is_zipfile(path):
            return "vect"
        if tarfile.is_tarfile(path):
            return "qdrant"
        return "unknown"

    def list(self) -> list[dict[str, Any]]:
        result = []
        for path in sorted(self.snapshot_dir.glob("*.snapshot")):
            result.append({
                "name": path.name,
                "size_bytes": path.stat().st_size,
                "format": self._snapshot_format(path),
            })
        return result

    def create(self, name: str | None = None) -> dict[str, Any]:
        safe_name = name or f"snapshot-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}.snapshot"
        if not isinstance(safe_name, str) or Path(safe_name).name != safe_name or not safe_name.endswith(".snapshot"):
            raise ValidationError("Snapshot names must be plain file names ending in .snapshot.")
        target = self.snapshot_dir / safe_name
        with self._create_lock:
            if target.exists():
                raise ValidationError(f"Snapshot '{safe_name}' already exists.")
            with tempfile.TemporaryDirectory(dir=self.snapshot_dir) as temp_dir:
                database = Path(temp_dir) / "database.sqlite3"
                archive_tmp = Path(temp_dir) / "archive.snapshot"
                self.store.online_backup(database)
                self.store.checkpoint("PASSIVE")
                manifest = {
                    "format_version": 1,
                    "database": "database.sqlite3",
                    "sha256": self._file_hash(database),
                    "created_at": time.time(),
                }
                with zipfile.ZipFile(archive_tmp, "w", compression=zipfile.ZIP_STORED) as archive:
                    archive.write(database, "database.sqlite3")
                    archive.writestr("manifest.json", json.dumps(manifest, separators=(",", ":")))
                if archive_tmp.stat().st_size > self.max_snapshot_bytes:
                    raise TooLargeError("Snapshot exceeds the configured maximum snapshot size.")
                os.replace(archive_tmp, target)
                target.chmod(0o600)
        return {"name": safe_name, "size_bytes": target.stat().st_size, "sha256": self._file_hash(target)}

    @staticmethod
    def _file_hash(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
        return digest.hexdigest()

    def get_path(self, name: str) -> Path:
        if Path(name).name != name or not name.endswith(".snapshot"):
            raise ValidationError("Snapshot name must be a plain file name ending in .snapshot.")
        path = self.snapshot_dir / name
        if not path.is_file():
            raise NotFoundError(f"Snapshot '{name}' was not found.")
        return path

    def restore_bytes(self, data: bytes) -> dict[str, Any]:
        if len(data) > self.max_snapshot_bytes:
            raise TooLargeError("Snapshot exceeds the configured maximum snapshot size.")
        with tempfile.TemporaryDirectory(dir=self.store.data_dir) as temp_dir:
            upload = Path(temp_dir) / "upload.snapshot"
            upload.write_bytes(data)
            return self._restore_archive_file(upload)

    def restore_file(self, path: str) -> dict[str, Any]:
        source = Path(path).expanduser().resolve()
        if not source.is_file():
            raise NotFoundError(f"Snapshot file '{source}' does not exist.")
        if source.stat().st_size > self.max_snapshot_bytes:
            raise TooLargeError("Snapshot exceeds the configured maximum snapshot size.")
        return self._restore_archive_file(source)

    def _restore_archive_file(self, source: Path) -> dict[str, Any]:
        if not zipfile.is_zipfile(source) and tarfile.is_tarfile(source):
            raise ValidationError(
                "This file is a Qdrant collection snapshot, not a full vect database snapshot. "
                "Use 'vectordb import-qdrant-snapshot --file ... --collection ...' to import it."
            )
        with tempfile.TemporaryDirectory(dir=self.store.data_dir) as temp_dir:
            staged = Path(temp_dir) / "restored.sqlite3"
            try:
                with zipfile.ZipFile(source, "r") as archive:
                    infos = archive.infolist()
                    members = {info.filename: info for info in infos}
                    if len(infos) != 2 or set(members) != {"database.sqlite3", "manifest.json"}:
                        raise ValidationError("Snapshot archive must contain only database.sqlite3 and manifest.json.")
                    if members["manifest.json"].file_size > 64 * 1024:
                        raise ValidationError("Snapshot manifest is too large.")
                    if members["database.sqlite3"].file_size > self.max_snapshot_bytes:
                        raise TooLargeError("Snapshot database exceeds the configured size limit.")
                    manifest = json.loads(archive.read("manifest.json"))
                    if not isinstance(manifest, dict):
                        raise ValidationError("Snapshot manifest must be a JSON object.")
                    digest = hashlib.sha256()
                    written = 0
                    with archive.open("database.sqlite3", "r") as source_stream, staged.open("wb") as target_stream:
                        while chunk := source_stream.read(1024 * 1024):
                            written += len(chunk)
                            if written > self.max_snapshot_bytes:
                                raise TooLargeError("Snapshot database exceeds the configured size limit.")
                            digest.update(chunk)
                            target_stream.write(chunk)
                        target_stream.flush()
                        os.fsync(target_stream.fileno())
                    staged.chmod(0o600)
            except (
                zipfile.BadZipFile,
                KeyError,
                json.JSONDecodeError,
                UnicodeDecodeError,
                RecursionError,
                NotImplementedError,
                zlib.error,
            ) as exc:
                raise ValidationError("Snapshot archive is invalid or incomplete.") from exc
            if manifest.get("format_version") != 1 or manifest.get("database") != "database.sqlite3":
                raise ValidationError("Snapshot format version or database entry is unsupported.")
            actual_hash = digest.hexdigest()
            if not secrets.compare_digest(actual_hash, str(manifest.get("sha256", ""))):
                raise ValidationError("Snapshot SHA-256 verification failed.")
            check = sqlite3.connect(staged)
            try:
                result = check.execute("PRAGMA quick_check").fetchone()[0]
                if result != "ok":
                    raise ValidationError("Snapshot database failed SQLite integrity validation.")
                tables = {
                    row[0] for row in check.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                if not {"collections", "points", "api_tokens"}.issubset(tables):
                    raise ValidationError("Snapshot database schema is not compatible.")
            finally:
                check.close()
            self.store.replace_database(staged)
            return {"restored": True, "sha256": actual_hash}

from __future__ import annotations

import hashlib
import heapq
import json
import math
import os
import re
import secrets
import sqlite3
import struct
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .errors import ConflictError, NotFoundError, ValidationError
from .indexes import HNSWIndexManager

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_FIELD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DISTANCES = {"Cosine", "Dot", "Euclid"}
_ROLES = {"admin", "readwrite", "readonly"}
_MISSING = object()


def _json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _point_key(point_id: Any) -> tuple[str, str]:
    if isinstance(point_id, bool) or not isinstance(point_id, (int, str)):
        raise ValidationError("Point IDs must be integers or strings.")
    if isinstance(point_id, str) and not point_id:
        raise ValidationError("Point IDs cannot be empty.")
    encoded = _json(point_id)
    return encoded, encoded


def _decode_vector(blob: bytes, dimension: int) -> list[float]:
    if len(blob) != dimension * 4:
        raise ValidationError("Stored vector has an invalid byte length.")
    return list(struct.unpack(f"<{dimension}f", blob))


def _encode_vector(vector: Any, dimension: int, label: str) -> tuple[bytes, list[float]]:
    if not isinstance(vector, list) or len(vector) != dimension:
        raise ValidationError(f"{label} must contain exactly {dimension} values.")
    if any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in vector):
        raise ValidationError(f"{label} values must be finite numbers.")
    try:
        blob = struct.pack(f"<{dimension}f", *(float(value) for value in vector))
        normalized_values = list(struct.unpack(f"<{dimension}f", blob))
    except (OverflowError, TypeError, ValueError, struct.error) as exc:
        raise ValidationError(f"{label} values must be finite float32 numbers.") from exc
    if any(not math.isfinite(value) for value in normalized_values):
        raise ValidationError(f"{label} values must be finite float32 numbers.")
    return blob, normalized_values


def _extract_payload(payload: dict[str, Any], key: str) -> Any:
    value: Any = payload
    for segment in key.split("."):
        if not isinstance(value, dict) or segment not in value:
            return _MISSING
        value = value[segment]
    return value


class Store:
    def __init__(
        self,
        data_dir: str,
        wal_autocheckpoint_frames: int = 1000,
        max_dimension: int = 8192,
        hnsw_m: int = 16,
        hnsw_ef_construction: int = 100,
        hnsw_ef_search: int = 64,
        optimizer_min_new: int = 5000,
        optimizer_max_dead_ratio: float = 0.2,
        optimizer_batch_size: int = 256,
    ):
        if isinstance(wal_autocheckpoint_frames, bool) or not isinstance(wal_autocheckpoint_frames, int) or wal_autocheckpoint_frames <= 0:
            raise ValueError("WAL autocheckpoint frame limit must be a positive integer.")
        if isinstance(max_dimension, bool) or not isinstance(max_dimension, int) or max_dimension <= 0:
            raise ValueError("Maximum vector dimension must be a positive integer.")
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.wal_autocheckpoint_frames = wal_autocheckpoint_frames
        self.max_dimension = max_dimension
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "vectordb.sqlite3"
        self._lock = threading.RLock()
        self._initialize()
        self._indexes = HNSWIndexManager(
            self,
            self.data_dir / "indexes",
            hnsw_m,
            hnsw_ef_construction,
            hnsw_ef_search,
            optimizer_min_new,
            optimizer_max_dead_ratio,
            optimizer_batch_size,
        )

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA busy_timeout = 30000")
        db.execute("PRAGMA synchronous = NORMAL")
        db.execute(f"PRAGMA wal_autocheckpoint = {self.wal_autocheckpoint_frames}")
        return db

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            db = self._connect()
            try:
                with db:
                    yield db
            finally:
                db.close()

    def _initialize(self) -> None:
        with self._lock:
            db = sqlite3.connect(self.db_path, timeout=30)
            try:
                db.execute("PRAGMA journal_mode = WAL")
                db.execute("PRAGMA foreign_keys = ON")
                db.execute(f"PRAGMA wal_autocheckpoint = {self.wal_autocheckpoint_frames}")
                db.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS collections (
                        name TEXT PRIMARY KEY,
                        dimension INTEGER NOT NULL CHECK(dimension > 0),
                        distance TEXT NOT NULL CHECK(distance IN ('Cosine','Dot','Euclid')),
                        created_at REAL NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS points (
                        seq INTEGER PRIMARY KEY AUTOINCREMENT,
                        collection_name TEXT NOT NULL REFERENCES collections(name) ON UPDATE CASCADE ON DELETE CASCADE,
                        point_id TEXT NOT NULL,
                        id_json TEXT NOT NULL,
                        vector BLOB NOT NULL,
                        payload_json TEXT NOT NULL,
                        deleted INTEGER NOT NULL DEFAULT 0 CHECK(deleted IN (0,1))
                    );
                    CREATE INDEX IF NOT EXISTS ix_points_collection_live
                        ON points(collection_name, deleted, seq);
                    CREATE TABLE IF NOT EXISTS api_tokens (
                        token_hash TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        role TEXT NOT NULL CHECK(role IN ('admin','readwrite','readonly')),
                        created_at REAL NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS collection_aliases (
                        alias TEXT PRIMARY KEY,
                        collection_name TEXT NOT NULL REFERENCES collections(name) ON UPDATE CASCADE ON DELETE CASCADE
                    );
                    """
                )
                table_sql = db.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='points'"
                ).fetchone()[0]
                normalized_sql = re.sub(r"\s+", "", table_sql).lower()
                if "unique(collection_name,point_id)" in normalized_sql:
                    db.execute("DROP INDEX IF EXISTS ix_points_collection_live")
                    db.execute(
                        """
                        CREATE TABLE points_v2 (
                            seq INTEGER PRIMARY KEY AUTOINCREMENT,
                            collection_name TEXT NOT NULL REFERENCES collections(name)
                                ON UPDATE CASCADE ON DELETE CASCADE,
                            point_id TEXT NOT NULL,
                            id_json TEXT NOT NULL,
                            vector BLOB NOT NULL,
                            payload_json TEXT NOT NULL,
                            deleted INTEGER NOT NULL DEFAULT 0 CHECK(deleted IN (0,1))
                        )
                        """
                    )
                    db.execute(
                        "INSERT INTO points_v2 "
                        "SELECT seq, collection_name, point_id, id_json, vector, payload_json, deleted "
                        "FROM points"
                    )
                    db.execute("DROP TABLE points")
                    db.execute("ALTER TABLE points_v2 RENAME TO points")
                db.execute(
                    "CREATE INDEX IF NOT EXISTS ix_points_collection_live "
                    "ON points(collection_name, deleted, seq)"
                )
                db.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS ux_points_collection_live_id "
                    "ON points(collection_name, point_id) WHERE deleted=0"
                )
                db.commit()
            finally:
                db.close()
            self.db_path.chmod(0o600)

    @staticmethod
    def _validate_name(name: str, kind: str = "Collection") -> None:
        if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
            raise ValidationError(f"{kind} names must start with a letter or digit and contain only letters, digits, '.', '_' or '-'.")

    def create_collection(self, name: str, dimension: int, distance: str = "Cosine") -> dict[str, Any]:
        self._validate_name(name)
        if isinstance(dimension, bool) or not isinstance(dimension, int) or dimension <= 0:
            raise ValidationError("Collection dimension must be a positive integer.")
        if dimension > self.max_dimension:
            raise ValidationError(f"Collection dimension cannot exceed the configured limit of {self.max_dimension}.")
        if not isinstance(distance, str) or distance not in _DISTANCES:
            raise ValidationError("Distance must be one of: Cosine, Dot, Euclid.")
        try:
            with self._transaction() as db:
                if db.execute(
                    "SELECT 1 FROM collection_aliases WHERE alias = ?", (name,)
                ).fetchone():
                    raise ConflictError(f"Collection name '{name}' is already used by an alias.")
                db.execute(
                    "INSERT INTO collections(name, dimension, distance, created_at) VALUES(?,?,?,?)",
                    (name, dimension, distance, time.time()),
                )
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"Collection '{name}' already exists.") from exc
        return self.get_collection(name)

    def list_collections(self) -> list[dict[str, Any]]:
        with self._transaction() as db:
            rows = db.execute("SELECT name FROM collections ORDER BY name").fetchall()
        return [self.get_collection(row["name"]) for row in rows]

    def get_collection(self, name: str) -> dict[str, Any]:
        resolved = self.resolve_collection(name)
        with self._transaction() as db:
            row = db.execute(
                "SELECT name, dimension, distance, created_at FROM collections WHERE name = ?",
                (resolved,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"Collection '{name}' was not found.")
            count = db.execute(
                "SELECT COUNT(*) FROM points WHERE collection_name = ? AND deleted = 0",
                (resolved,),
            ).fetchone()[0]
        return {
            "name": row["name"],
            "vectors": {"size": row["dimension"], "distance": row["distance"]},
            "points_count": count,
            "created_at": row["created_at"],
        }

    def resolve_collection(self, name: str) -> str:
        with self._transaction() as db:
            row = db.execute("SELECT name FROM collections WHERE name = ?", (name,)).fetchone()
            if row is not None:
                return row["name"]
            alias = db.execute(
                "SELECT collection_name FROM collection_aliases WHERE alias = ?", (name,)
            ).fetchone()
            if alias is None:
                raise NotFoundError(f"Collection '{name}' was not found.")
            return alias["collection_name"]

    def rename_collection(self, name: str, new_name: str) -> dict[str, Any]:
        self._validate_name(new_name)
        old = self.resolve_collection(name)
        try:
            with self._transaction() as db:
                if db.execute(
                    "SELECT 1 FROM collection_aliases WHERE alias = ?", (new_name,)
                ).fetchone():
                    raise ConflictError(f"Collection name '{new_name}' is already used by an alias.")
                result = db.execute(
                    "UPDATE collections SET name = ? WHERE name = ?", (new_name, old)
                )
                if not result.rowcount:
                    raise NotFoundError(f"Collection '{name}' was not found.")
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"Collection '{new_name}' already exists.") from exc
        self._indexes.drop(old)
        return self.get_collection(new_name)

    def delete_collection(self, name: str) -> None:
        resolved = self.resolve_collection(name)
        with self._transaction() as db:
            db.execute("DELETE FROM collections WHERE name = ?", (resolved,))
        self._indexes.drop(resolved)

    def create_alias(self, alias: str, collection: str) -> dict[str, str]:
        self._validate_name(alias, "Alias")
        resolved = self.resolve_collection(collection)
        with self._transaction() as db:
            if db.execute("SELECT 1 FROM collections WHERE name = ?", (alias,)).fetchone():
                raise ConflictError(f"Alias '{alias}' conflicts with a collection name.")
            try:
                db.execute(
                    "INSERT INTO collection_aliases(alias, collection_name) VALUES(?,?)",
                    (alias, resolved),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(f"Alias '{alias}' already exists.") from exc
        return {"alias": alias, "collection_name": resolved}

    def list_aliases(self) -> list[dict[str, str]]:
        with self._transaction() as db:
            rows = db.execute(
                "SELECT alias, collection_name FROM collection_aliases ORDER BY alias"
            ).fetchall()
        return [{"alias": row["alias"], "collection_name": row["collection_name"]} for row in rows]

    def delete_alias(self, alias: str) -> None:
        with self._transaction() as db:
            result = db.execute("DELETE FROM collection_aliases WHERE alias = ?", (alias,))
            if not result.rowcount:
                raise NotFoundError(f"Alias '{alias}' was not found.")

    def upsert_points(self, collection: str, points: list[dict[str, Any]]) -> int:
        if not isinstance(points, list):
            raise ValidationError("'points' must be a list.")
        resolved = self.resolve_collection(collection)
        info = self.get_collection(resolved)
        dimension = info["vectors"]["size"]
        rows = []
        seen: set[str] = set()
        for point in points:
            if not isinstance(point, dict) or "id" not in point or "vector" not in point:
                raise ValidationError("Every point must contain 'id' and 'vector'.")
            point_key, id_json = _point_key(point["id"])
            if point_key in seen:
                raise ValidationError(f"Point ID '{point['id']}' occurs more than once in the batch.")
            seen.add(point_key)
            vector_blob, _ = _encode_vector(point["vector"], dimension, "Point vector")
            payload = point.get("payload", {})
            if not isinstance(payload, dict):
                raise ValidationError("Point payload must be a JSON object.")
            try:
                payload_json = _json(payload)
            except (RecursionError, TypeError, ValueError) as exc:
                raise ValidationError(
                    "Point contains a value that cannot be stored; payloads must be valid finite JSON."
                ) from exc
            rows.append((resolved, point_key, id_json, vector_blob, payload_json))
        with self._transaction() as db:
            db.executemany(
                "UPDATE points SET deleted=1 WHERE collection_name=? AND point_id=? AND deleted=0",
                [(row[0], row[1]) for row in rows],
            )
            db.executemany(
                """
                INSERT INTO points(collection_name, point_id, id_json, vector, payload_json, deleted)
                VALUES(?,?,?,?,?,0)
                """,
                rows,
            )
        return len(rows)

    @staticmethod
    def _compile_filter(where: Any) -> list[tuple[str, Any]]:
        if where is None:
            return []
        if not isinstance(where, dict):
            raise ValidationError("Filter must be a JSON object.")
        if "must" in where:
            conditions = where["must"]
            if not isinstance(conditions, list):
                raise ValidationError("Filter 'must' must be a list.")
            result = []
            for condition in conditions:
                if not isinstance(condition, dict) or not isinstance(condition.get("key"), str):
                    raise ValidationError("Each filter condition requires a string 'key'.")
                match = condition.get("match")
                if not isinstance(match, dict) or "value" not in match:
                    raise ValidationError("Each filter condition requires match.value.")
                result.append((condition["key"], match["value"]))
            return result
        if any(not isinstance(key, str) or not key for key in where):
            raise ValidationError("Filter keys must be non-empty strings.")
        return [(key, value) for key, value in where.items()]

    @staticmethod
    def _matches(payload: dict[str, Any], filters: list[tuple[str, Any]]) -> bool:
        for key, expected in filters:
            if not key or any(not part for part in key.split(".")):
                raise ValidationError("Filter keys must be non-empty payload paths.")
            actual = _extract_payload(payload, key)
            if actual is _MISSING:
                return False
            if actual != expected:
                return False
        return True

    def search(
        self,
        collection: str,
        vector: list[float],
        limit: int,
        where: Any = None,
        with_payload: bool = True,
        with_vector: bool = False,
        ef: int = 64,
    ) -> list[dict[str, Any]]:
        with self._lock:
            return self._search_locked(
                collection, vector, limit, where, with_payload, with_vector, ef
            )

    def _search_locked(
        self,
        collection: str,
        vector: list[float],
        limit: int,
        where: Any,
        with_payload: bool,
        with_vector: bool,
        ef: int,
    ) -> list[dict[str, Any]]:
        resolved = self.resolve_collection(collection)
        info = self.get_collection(resolved)
        dimension = info["vectors"]["size"]
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValidationError("Search limit must be a positive integer.")
        if isinstance(ef, bool) or not isinstance(ef, int) or ef < 1:
            raise ValidationError("Search ef must be a positive integer.")
        _, query = _encode_vector(vector, dimension, "Query vector")
        filters = self._compile_filter(where)
        distance = info["vectors"]["distance"]
        qnorm = math.sqrt(sum(x * x for x in query)) if distance == "Cosine" else 1.0
        indexed_candidates = (
            self._indexes.search_labels(resolved, query, limit, ef) if not filters else None
        )
        with self._transaction() as db:
            if indexed_candidates is None:
                rows = db.execute(
                    "SELECT seq, id_json, vector, payload_json FROM points "
                    "WHERE collection_name = ? AND deleted = 0 ORDER BY seq",
                    (resolved,),
                )
            else:
                labels, watermark = indexed_candidates

                def candidate_rows() -> Iterator[sqlite3.Row]:
                    for start in range(0, len(labels), 500):
                        part = labels[start:start + 500]
                        marks = ",".join("?" for _ in part)
                        yield from db.execute(
                            "SELECT seq, id_json, vector, payload_json FROM points "
                            f"WHERE collection_name=? AND deleted=0 AND seq IN ({marks})",
                            [resolved, *part],
                        )
                    yield from db.execute(
                        "SELECT seq, id_json, vector, payload_json FROM points "
                        "WHERE collection_name=? AND deleted=0 AND seq>? ORDER BY seq",
                        (resolved, watermark),
                    )

                rows = candidate_rows()
            hits: list[tuple[float, int, dict[str, Any]]] = []
            for row in rows:
                payload = json.loads(row["payload_json"])
                if not self._matches(payload, filters):
                    continue
                stored = _decode_vector(row["vector"], dimension)
                if distance == "Cosine":
                    vnorm = math.sqrt(sum(x * x for x in stored))
                    score = 0.0 if qnorm == 0.0 or vnorm == 0.0 else sum(
                        q * v for q, v in zip(query, stored)
                    ) / (qnorm * vnorm)
                    sort_key = -score
                elif distance == "Dot":
                    score = sum(q * v for q, v in zip(query, stored))
                    sort_key = -score
                else:
                    score = math.sqrt(sum((q - v) ** 2 for q, v in zip(query, stored)))
                    sort_key = score
                result = {"id": json.loads(row["id_json"]), "score": score}
                if with_payload:
                    result["payload"] = payload
                if with_vector:
                    result["vector"] = stored
                candidate = (-sort_key, -row["seq"], sort_key, row["seq"], result)
                if len(hits) < limit:
                    heapq.heappush(hits, candidate)
                elif candidate[:2] > hits[0][:2]:
                    heapq.heapreplace(hits, candidate)
        hits.sort(key=lambda hit: (hit[2], hit[3]))
        return [hit[4] for hit in hits]

    def get_point(self, collection: str, point_id: Any, with_vector: bool = True) -> dict[str, Any]:
        resolved = self.resolve_collection(collection)
        point_key, _ = _point_key(point_id)
        info = self.get_collection(resolved)
        with self._transaction() as db:
            row = db.execute(
                "SELECT id_json, vector, payload_json FROM points "
                "WHERE collection_name = ? AND point_id = ? AND deleted = 0",
                (resolved, point_key),
            ).fetchone()
        if row is None:
            raise NotFoundError(f"Point '{point_id}' was not found in collection '{collection}'.")
        result = {
            "id": json.loads(row["id_json"]),
            "payload": json.loads(row["payload_json"]),
        }
        if with_vector:
            result["vector"] = _decode_vector(row["vector"], info["vectors"]["size"])
        return result

    def list_points(self, collection: str, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        resolved = self.resolve_collection(collection)
        info = self.get_collection(resolved)
        with self._transaction() as db:
            rows = db.execute(
                "SELECT id_json, vector, payload_json FROM points "
                "WHERE collection_name = ? AND deleted = 0 ORDER BY seq LIMIT ? OFFSET ?",
                (resolved, limit, offset),
            ).fetchall()
        return [{
            "id": json.loads(row["id_json"]),
            "vector": _decode_vector(row["vector"], info["vectors"]["size"]),
            "payload": json.loads(row["payload_json"]),
        } for row in rows]

    def delete_points(self, collection: str, point_ids: list[Any]) -> int:
        resolved = self.resolve_collection(collection)
        keys = [_point_key(point_id)[0] for point_id in point_ids]
        with self._transaction() as db:
            total = 0
            for start in range(0, len(keys), 500):
                part = keys[start:start + 500]
                if not part:
                    continue
                marks = ",".join("?" for _ in part)
                total += db.execute(
                    f"UPDATE points SET deleted = 1 WHERE collection_name = ? "
                    f"AND deleted = 0 AND point_id IN ({marks})",
                    [resolved, *part],
                ).rowcount
        return total

    def count_points(self, collection: str) -> int:
        resolved = self.resolve_collection(collection)
        with self._transaction() as db:
            return db.execute(
                "SELECT COUNT(*) FROM points WHERE collection_name = ? AND deleted = 0",
                (resolved,),
            ).fetchone()[0]

    def compact_tombstones(self) -> int:
        with self._transaction() as db:
            result = db.execute("DELETE FROM points WHERE deleted = 1")
            return result.rowcount

    def create_payload_index(self, collection: str, field: str) -> str:
        resolved = self.resolve_collection(collection)
        if not isinstance(field, str) or not _FIELD_RE.fullmatch(field):
            raise ValidationError("Payload index field must be a simple identifier.")
        digest = hashlib.sha256(f"{resolved}:{field}".encode()).hexdigest()[:16]
        index_name = f"ix_payload_{digest}"
        with self._transaction() as db:
            db.execute(
                f"CREATE INDEX IF NOT EXISTS {index_name} ON points "
                f"(json_extract(payload_json, '$.{field}'))"
            )
        return index_name

    def checkpoint(self, mode: str = "PASSIVE") -> dict[str, int]:
        if mode not in {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}:
            raise ValidationError("Checkpoint mode must be PASSIVE, FULL, RESTART, or TRUNCATE.")
        with self._lock:
            db = self._connect()
            try:
                result = db.execute(f"PRAGMA wal_checkpoint({mode})").fetchone()
                return {"busy": result[0], "log_frames": result[1], "checkpointed_frames": result[2]}
            finally:
                db.close()

    def online_backup(self, destination: str | Path) -> None:
        with self._lock:
            source = self._connect()
            target = sqlite3.connect(destination)
            try:
                source.backup(target)
                target.commit()
            finally:
                target.close()
                source.close()

    def replace_database(self, staged_path: str | Path) -> None:
        staged = Path(staged_path)
        with self._lock:
            checkpoint = self.checkpoint("TRUNCATE")
            if checkpoint["busy"]:
                raise ConflictError("Cannot safely activate the snapshot while SQLite WAL readers are busy.")
            rollback = self.data_dir / f".rollback-{secrets.token_hex(8)}.sqlite3"
            for suffix in ("-wal", "-shm"):
                sidecar = Path(f"{self.db_path}{suffix}")
                if sidecar.exists():
                    sidecar.unlink()
            os.replace(self.db_path, rollback)
            try:
                os.replace(staged, self.db_path)
                check = sqlite3.connect(self.db_path)
                try:
                    result = check.execute("PRAGMA quick_check").fetchone()[0]
                    if result != "ok":
                        raise ValidationError("Restored database failed SQLite integrity validation.")
                finally:
                    check.close()
                self.db_path.chmod(0o600)
            except Exception:
                if self.db_path.exists():
                    self.db_path.unlink()
                os.replace(rollback, self.db_path)
                raise
            else:
                rollback.unlink(missing_ok=True)
                for suffix in ("-wal", "-shm"):
                    Path(f"{self.db_path}{suffix}").unlink(missing_ok=True)
                self._indexes.invalidate_all()

    def optimize_indexes(self) -> dict[str, Any]:
        return self._indexes.optimize_all()

    def index_status(self) -> list[dict[str, Any]]:
        return self._indexes.status()

    def start_optimizer(self, interval: int = 60) -> None:
        self._indexes.start(interval)

    def stop_optimizer(self) -> None:
        self._indexes.stop()

    def ready(self) -> bool:
        with self._transaction() as db:
            db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return True

    @staticmethod
    def _hash_token(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def create_token(self, name: str, role: str) -> dict[str, str]:
        if not isinstance(name, str) or not name.strip():
            raise ValidationError("Token name cannot be empty.")
        if not isinstance(role, str) or role not in _ROLES:
            raise ValidationError("Token role must be admin, readwrite, or readonly.")
        token = secrets.token_urlsafe(32)
        token_hash = self._hash_token(token)
        with self._transaction() as db:
            db.execute(
                "INSERT INTO api_tokens(token_hash, name, role, created_at) VALUES(?,?,?,?)",
                (token_hash, name.strip(), role, time.time()),
            )
        return {"id": token_hash, "name": name.strip(), "role": role, "token": token}

    def ensure_bootstrap_token(self, configured_token: str = "") -> str | None:
        with self._transaction() as db:
            count = db.execute("SELECT COUNT(*) FROM api_tokens").fetchone()[0]
        if count:
            return None
        if configured_token and len(configured_token) < 32:
            raise ValidationError("Configured bootstrap API keys must contain at least 32 characters.")
        token = configured_token or secrets.token_urlsafe(32)
        token_hash = self._hash_token(token)
        with self._transaction() as db:
            db.execute(
                "INSERT INTO api_tokens(token_hash, name, role, created_at) VALUES(?,?,?,?)",
                (token_hash, "bootstrap-admin", "admin", time.time()),
            )
        return token

    def list_tokens(self) -> list[dict[str, Any]]:
        with self._transaction() as db:
            rows = db.execute(
                "SELECT token_hash, name, role, created_at FROM api_tokens ORDER BY created_at"
            ).fetchall()
        return [{
            "id": row["token_hash"],
            "name": row["name"],
            "role": row["role"],
            "created_at": row["created_at"],
        } for row in rows]

    def revoke_token(self, token_id: str) -> None:
        with self._transaction() as db:
            result = db.execute("DELETE FROM api_tokens WHERE token_hash = ?", (token_id,))
            if not result.rowcount:
                raise NotFoundError("Token was not found.")

    def authenticate(self, token: str) -> str | None:
        token_hash = self._hash_token(token)
        with self._transaction() as db:
            row = db.execute(
                "SELECT role FROM api_tokens WHERE token_hash = ?", (token_hash,)
            ).fetchone()
        return row["role"] if row is not None else None

    def import_legacy(
        self,
        source_path: str,
        collection: str,
        dimension: int,
        distance: str = "Cosine",
        dry_run: bool = False,
        batch_size: int = 256,
    ) -> dict[str, Any]:
        self._validate_name(collection)
        if isinstance(dimension, bool) or not isinstance(dimension, int) or dimension <= 0:
            raise ValidationError("Legacy import dimension must be a positive integer.")
        if dimension > self.max_dimension:
            raise ValidationError(f"Import dimension cannot exceed the configured limit of {self.max_dimension}.")
        if not isinstance(distance, str) or distance not in _DISTANCES:
            raise ValidationError("Distance must be one of: Cosine, Dot, Euclid.")
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
            raise ValidationError("Import batch size must be a positive integer.")
        source = Path(source_path).expanduser().resolve()
        if source == self.db_path:
            raise ValidationError("Legacy source and target database must be different files.")
        if not source.is_file():
            raise ValidationError(f"Legacy SQLite database '{source}' does not exist.")
        legacy = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
        try:
            columns = {row[1] for row in legacy.execute("PRAGMA table_info(points)")}
            if not {"id", "vec", "payload"}.issubset(columns):
                raise ValidationError("Legacy database must contain points(id, vec, payload).")
            legacy.execute("BEGIN")

            def validate_rows() -> int:
                count = 0
                cursor = legacy.execute("SELECT id, vec, payload FROM points ORDER BY id")
                while rows := cursor.fetchmany(batch_size):
                    for point_id, blob, payload_json in rows:
                        if len(blob) != dimension * 4:
                            raise ValidationError(
                                f"Legacy point '{point_id}' has {len(blob)} vector bytes; expected {dimension * 4}."
                            )
                        vector = struct.unpack(f"<{dimension}f", blob)
                        if any(not math.isfinite(value) for value in vector):
                            raise ValidationError(f"Legacy point '{point_id}' contains a non-finite vector.")
                        try:
                            payload = json.loads(payload_json or "{}")
                        except (json.JSONDecodeError, RecursionError) as exc:
                            raise ValidationError(f"Legacy point '{point_id}' payload is invalid JSON.") from exc
                        if not isinstance(payload, dict):
                            raise ValidationError(f"Legacy point '{point_id}' payload is not a JSON object.")
                        try:
                            _json(payload)
                        except (RecursionError, TypeError, ValueError) as exc:
                            raise ValidationError(f"Legacy point '{point_id}' payload is not valid finite JSON.") from exc
                        count += 1
                return count

            count = validate_rows()
            report = {"collection": collection, "dimension": dimension, "points": count, "dry_run": dry_run}
            if dry_run:
                return report
            self.create_collection(collection, dimension, distance)
            cursor = legacy.execute("SELECT id, vec, payload FROM points ORDER BY id")
            try:
                while rows := cursor.fetchmany(batch_size):
                    points = []
                    for point_id, blob, payload_json in rows:
                        points.append({
                            "id": point_id,
                            "vector": list(struct.unpack(f"<{dimension}f", blob)),
                            "payload": json.loads(payload_json or "{}"),
                        })
                    self.upsert_points(collection, points)
            except Exception:
                self.delete_collection(collection)
                raise
            return report
        except sqlite3.DatabaseError as exc:
            raise ValidationError(f"Legacy SQLite import failed: {exc}") from exc
        finally:
            legacy.close()

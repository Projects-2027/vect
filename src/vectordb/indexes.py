from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .config import configure_cpu_threads

configure_cpu_threads()

import hnswlib
import numpy as np

if TYPE_CHECKING:
    from .storage import Store

LOG = logging.getLogger("vectordb.indexes")
_SPACE = {"Cosine": "cosine", "Dot": "ip", "Euclid": "l2"}


@dataclass
class _IndexState:
    index: Any
    watermark: int
    indexed_count: int
    query_lock: threading.Lock


class HNSWIndexManager:
    def __init__(
        self,
        store: Store,
        index_dir: Path,
        m: int = 16,
        ef_construction: int = 100,
        ef_search: int = 64,
        min_new: int = 5000,
        max_dead_ratio: float = 0.2,
        batch_size: int = 256,
    ):
        if not 2 <= m <= 128:
            raise ValueError("HNSW M must be between 2 and 128.")
        if ef_construction <= 0 or ef_search <= 0 or min_new <= 0 or batch_size <= 0:
            raise ValueError("HNSW and optimizer limits must be positive integers.")
        if not 0.0 <= max_dead_ratio < 1.0:
            raise ValueError("Optimizer maximum dead ratio must be at least 0 and less than 1.")
        self.store = store
        self.index_dir = index_dir
        self.index_dir.mkdir(parents=True, exist_ok=True)
        self.index_dir.chmod(0o700)
        self.m = m
        self.ef_construction = ef_construction
        self.ef_search = ef_search
        self.min_new = min_new
        self.max_dead_ratio = max_dead_ratio
        self.batch_size = batch_size
        self._states: dict[str, _IndexState] = {}
        self._lock = threading.RLock()
        self._generation = 0
        self._optimizer_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._load_existing()

    def _paths(self, collection: str) -> tuple[Path, Path]:
        name = hashlib.sha256(collection.encode("utf-8")).hexdigest()[:24]
        return self.index_dir / f"{name}.hnsw", self.index_dir / f"{name}.json"

    def _load_existing(self) -> None:
        for collection in self.store.list_collections():
            name = collection["name"]
            index_path, metadata_path = self._paths(name)
            if not index_path.exists() and not metadata_path.exists():
                continue
            try:
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                if (
                    metadata.get("collection") != name
                    or metadata.get("dimension") != collection["vectors"]["size"]
                    or metadata.get("distance") != collection["vectors"]["distance"]
                ):
                    raise ValueError("Index metadata does not match the collection.")
                index = hnswlib.Index(
                    space=_SPACE[collection["vectors"]["distance"]],
                    dim=collection["vectors"]["size"],
                )
                index.load_index(str(index_path))
                ids = index.get_ids_list()
                count = index.get_current_count()
                watermark = int(metadata["watermark"])
                if (
                    count != int(metadata["indexed_count"])
                    or count != len(ids)
                    or (ids and max(int(item) for item in ids) != int(metadata["max_label"]))
                    or int(metadata["max_label"]) > watermark
                ):
                    raise ValueError("Index files are incomplete or inconsistent.")
                index.set_ef(self.ef_search)
                with self._lock:
                    self._states[name] = _IndexState(index, watermark, count, threading.Lock())
            except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                LOG.exception(
                    "Could not load the HNSW index for collection '%s'; exact search remains available.",
                    name,
                )

    def search_labels(
        self, collection: str, vector: list[float], limit: int, ef: int
    ) -> tuple[list[int], int] | None:
        with self._lock:
            state = self._states.get(collection)
        if state is None:
            return None
        count = min(state.indexed_count, max(limit * 4, ef))
        if count <= 0:
            return [], state.watermark
        with state.query_lock:
            state.index.set_ef(max(self.ef_search, ef, count))
            labels, _ = state.index.knn_query(
                np.asarray(vector, dtype=np.float32).reshape(1, -1),
                k=count,
                num_threads=1,
            )
        return [int(label) for label in labels[0] if int(label) >= 0], state.watermark

    def optimize_all(self) -> dict[str, Any]:
        optimized = []
        skipped = []
        for collection in self.store.list_collections():
            name = collection["name"]
            if self.optimize_collection(name):
                optimized.append(name)
            else:
                skipped.append(name)
        return {"optimized": optimized, "skipped": skipped}

    def optimize_collection(self, collection: str) -> bool:
        if not self._optimizer_lock.acquire(blocking=False):
            return False
        try:
            with self._lock:
                generation = self._generation
                state = self._states.get(collection)
            info = self.store.get_collection(collection)
            dimension = info["vectors"]["size"]
            distance = info["vectors"]["distance"]

            with self.store._transaction() as db:
                db.execute("BEGIN")
                max_seq = int(
                    db.execute("SELECT COALESCE(MAX(seq), 0) FROM points").fetchone()[0]
                )
                live_count = int(
                    db.execute(
                        "SELECT COUNT(*) FROM points WHERE collection_name=? AND deleted=0",
                        (collection,),
                    ).fetchone()[0]
                )
                if state is not None:
                    indexed_alive = int(
                        db.execute(
                            "SELECT COUNT(*) FROM points WHERE collection_name=? "
                            "AND deleted=0 AND seq<=?",
                            (collection, state.watermark),
                        ).fetchone()[0]
                    )
                    new_count = int(
                        db.execute(
                            "SELECT COUNT(*) FROM points WHERE collection_name=? "
                            "AND deleted=0 AND seq>?",
                            (collection, state.watermark),
                        ).fetchone()[0]
                    )
                    dead_ratio = (
                        1.0 - indexed_alive / state.indexed_count
                        if state.indexed_count
                        else 0.0
                    )
                    if new_count < self.min_new and dead_ratio <= self.max_dead_ratio:
                        return False
                elif live_count == 0:
                    return False

                if live_count == 0:
                    new_index = None
                    indexed_count = 0
                else:
                    new_index = hnswlib.Index(space=_SPACE[distance], dim=dimension)
                    new_index.init_index(
                        max_elements=live_count,
                        ef_construction=self.ef_construction,
                        M=self.m,
                    )
                    cursor = db.execute(
                        "SELECT seq, vector FROM points WHERE collection_name=? "
                        "AND deleted=0 ORDER BY seq",
                        (collection,),
                    )
                    indexed_count = 0
                    max_label = 0
                    while rows := cursor.fetchmany(self.batch_size):
                        vectors = np.frombuffer(
                            b"".join(row["vector"] for row in rows), dtype=np.float32
                        ).reshape(-1, dimension).copy()
                        labels = np.asarray([row["seq"] for row in rows], dtype=np.int64)
                        new_index.add_items(vectors, labels, num_threads=1)
                        indexed_count += len(rows)
                        max_label = int(labels[-1])
                    new_index.set_ef(self.ef_search)
            if new_index is None:
                max_label = 0

            with self._lock:
                if generation != self._generation:
                    return False
                index_path, metadata_path = self._paths(collection)
                if new_index is None:
                    self._states.pop(collection, None)
                    index_path.unlink(missing_ok=True)
                    metadata_path.unlink(missing_ok=True)
                    return True

                suffix = uuid.uuid4().hex
                temporary_index = index_path.with_name(f".{index_path.name}.{suffix}.tmp")
                temporary_metadata = metadata_path.with_name(
                    f".{metadata_path.name}.{suffix}.tmp"
                )
                try:
                    new_index.save_index(str(temporary_index))
                    temporary_index.chmod(0o600)
                    metadata = {
                        "collection": collection,
                        "dimension": dimension,
                        "distance": distance,
                        "watermark": max_seq,
                        "max_label": max_label,
                        "indexed_count": indexed_count,
                    }
                    with temporary_metadata.open("w", encoding="utf-8") as stream:
                        json.dump(metadata, stream, separators=(",", ":"))
                        stream.flush()
                        os.fsync(stream.fileno())
                    temporary_metadata.chmod(0o600)
                    os.replace(temporary_index, index_path)
                    os.replace(temporary_metadata, metadata_path)
                finally:
                    temporary_index.unlink(missing_ok=True)
                    temporary_metadata.unlink(missing_ok=True)
                self._states[collection] = _IndexState(
                    new_index, max_seq, indexed_count, threading.Lock()
                )
            LOG.info(
                "Optimized collection '%s': indexed %d live vectors through sequence %d.",
                collection,
                indexed_count,
                max_seq,
            )
            return True
        finally:
            self._optimizer_lock.release()

    def status(self) -> list[dict[str, Any]]:
        result = []
        for collection in self.store.list_collections():
            name = collection["name"]
            with self._lock:
                state = self._states.get(name)
            if state is None:
                result.append({
                    "collection": name,
                    "indexed": False,
                    "indexed_vectors": 0,
                    "pending_vectors": self.store.count_points(name),
                    "tombstones_in_index": 0,
                })
                continue
            with self.store._transaction() as db:
                indexed_alive = int(
                    db.execute(
                        "SELECT COUNT(*) FROM points WHERE collection_name=? "
                        "AND deleted=0 AND seq<=?",
                        (name, state.watermark),
                    ).fetchone()[0]
                )
                pending = int(
                    db.execute(
                        "SELECT COUNT(*) FROM points WHERE collection_name=? "
                        "AND deleted=0 AND seq>?",
                        (name, state.watermark),
                    ).fetchone()[0]
                )
            result.append({
                "collection": name,
                "indexed": True,
                "indexed_vectors": state.indexed_count,
                "pending_vectors": pending,
                "tombstones_in_index": max(0, state.indexed_count - indexed_alive),
                "watermark": state.watermark,
            })
        return result

    def drop(self, collection: str) -> None:
        with self._lock:
            self._generation += 1
            self._states.pop(collection, None)
            for path in self._paths(collection):
                path.unlink(missing_ok=True)

    def invalidate_all(self) -> None:
        with self._lock:
            self._generation += 1
            self._states.clear()
            for pattern in ("*.hnsw", "*.json", ".*.tmp"):
                for path in self.index_dir.glob(pattern):
                    path.unlink(missing_ok=True)

    def start(self, interval: int) -> None:
        if isinstance(interval, bool) or not isinstance(interval, int) or interval < 1:
            raise ValueError("Optimizer interval must be a positive integer.")
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()

        def run() -> None:
            while not self._stop.is_set():
                try:
                    self.optimize_all()
                except Exception:
                    LOG.exception("Background HNSW optimization failed; it will retry.")
                if self._stop.wait(interval):
                    break

        self._thread = threading.Thread(target=run, name="vect-hnsw-optimizer", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

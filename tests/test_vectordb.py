from __future__ import annotations

import http.server
import io
import json
import os
import sqlite3
import struct
import tarfile
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest.mock import patch

from vectordb.api import make_server
from vectordb.cache import SearchCache
from vectordb.config import Settings, load_settings
from vectordb.errors import ValidationError
from vectordb.qdrant_import import (
    _collection_vector_config,
    _point_for_vect,
    import_qdrant_snapshot,
    inspect_qdrant_snapshot,
)
from vectordb.service import VectorService
from vectordb.snapshots import SnapshotManager
from vectordb.storage import Store


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_collection_point_search_and_tombstone(self) -> None:
        self.store.create_collection("docs", 2)
        self.store.upsert_points("docs", [
            {"id": 1, "vector": [1, 0], "payload": {"lang": "en"}},
            {"id": "two", "vector": [0, 1], "payload": {"lang": "fr"}},
        ])
        hits = self.store.search("docs", [1, 0], 5, where={"lang": "en"})
        self.assertEqual([hit["id"] for hit in hits], [1])
        self.store.delete_points("docs", [1])
        self.assertEqual(self.store.count_points("docs"), 1)
        self.assertEqual(self.store.compact_tombstones(), 1)
        with self.assertRaises(ValidationError):
            self.store.upsert_points("docs", [{"id": 3, "vector": [1], "payload": {}}])
        self.assertEqual(self.store.search("docs", [0, 1], 1)[0]["id"], "two")

    def test_hnsw_search_tracks_upserts_deletes_and_optimizer_rebuild(self) -> None:
        self.store.create_collection("ann", 2)
        self.store.upsert_points("ann", [
            {"id": 1, "vector": [1, 0]},
            {"id": 2, "vector": [0.8, 0.2]},
            {"id": 3, "vector": [0, 1]},
        ])
        self.store.create_collection("other", 2)
        self.store.upsert_points("other", [{"id": 1, "vector": [1, 0]}])
        self.assertEqual(self.store.optimize_indexes()["optimized"], ["ann", "other"])
        self.assertEqual(self.store.search("ann", [1, 0], 1, ef=8)[0]["id"], 1)
        reopened = Store(self.temp.name)
        self.assertTrue(reopened.index_status()[0]["indexed"])
        self.assertEqual(reopened.search("ann", [1, 0], 1, ef=8)[0]["id"], 1)

        self.store.upsert_points("ann", [{"id": 1, "vector": [0.3, 1]}])
        self.assertEqual(self.store.search("ann", [0.3, 1], 1, ef=8)[0]["id"], 1)
        self.store.delete_points("ann", [1])
        results = self.store.search("ann", [0, 1], 3, ef=8)
        self.assertNotIn(1, [result["id"] for result in results])
        self.assertEqual(self.store.optimize_indexes()["optimized"], ["ann"])
        self.assertEqual(self.store.index_status()[0]["tombstones_in_index"], 0)

    def test_hnsw_reranks_dot_and_euclidean_scores(self) -> None:
        self.store.create_collection("dot", 2, "Dot")
        self.store.upsert_points("dot", [
            {"id": 1, "vector": [2, 0]},
            {"id": 2, "vector": [1, 0]},
        ])
        self.store.create_collection("euclid", 2, "Euclid")
        self.store.upsert_points("euclid", [
            {"id": 1, "vector": [1, 0]},
            {"id": 2, "vector": [0, 2]},
        ])
        self.store.optimize_indexes()
        dot_hits = self.store.search("dot", [1, 0], 2)
        euclid_hits = self.store.search("euclid", [0, 0], 2)
        self.assertEqual([hit["id"] for hit in dot_hits], [1, 2])
        self.assertEqual([hit["score"] for hit in dot_hits], [2.0, 1.0])
        self.assertEqual([hit["id"] for hit in euclid_hits], [1, 2])
        self.assertEqual([hit["score"] for hit in euclid_hits], [1.0, 2.0])

    def test_existing_database_upsert_constraint_is_migrated(self) -> None:
        path = Path(self.temp.name) / "legacy-schema"
        path.mkdir()
        db = sqlite3.connect(path / "vectordb.sqlite3")
        db.executescript(
            """
            CREATE TABLE collections (
                name TEXT PRIMARY KEY, dimension INTEGER NOT NULL,
                distance TEXT NOT NULL, created_at REAL NOT NULL
            );
            CREATE TABLE points (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                collection_name TEXT NOT NULL REFERENCES collections(name)
                    ON UPDATE CASCADE ON DELETE CASCADE,
                point_id TEXT NOT NULL, id_json TEXT NOT NULL, vector BLOB NOT NULL,
                payload_json TEXT NOT NULL, deleted INTEGER NOT NULL DEFAULT 0,
                UNIQUE(collection_name, point_id)
            );
            INSERT INTO collections VALUES('docs', 2, 'Cosine', 0);
            """
        )
        db.close()
        migrated = Store(str(path))
        migrated.upsert_points("docs", [{"id": 1, "vector": [1, 0]}])
        migrated.upsert_points("docs", [{"id": 1, "vector": [0, 1]}])
        self.assertEqual(migrated.get_point("docs", 1)["vector"], [0.0, 1.0])
        with migrated._transaction() as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM points WHERE collection_name='docs' AND deleted=1"
                ).fetchone()[0],
                1,
            )

    def test_rename_alias_and_token_secret_storage(self) -> None:
        self.store.create_collection("docs", 2)
        self.store.create_alias("current", "docs")
        self.assertEqual(self.store.resolve_collection("current"), "docs")
        self.store.rename_collection("docs", "archive")
        self.assertEqual(self.store.resolve_collection("current"), "archive")
        key = self.store.create_token("client", "readonly")
        self.assertEqual(self.store.authenticate(key["token"]), "readonly")
        self.assertNotIn(key["token"], json.dumps(self.store.list_tokens()))

    def test_bootstrap_key_and_dimension_limits(self) -> None:
        with self.assertRaises(ValidationError):
            self.store.ensure_bootstrap_token("too-short")
        limited = Store(str(Path(self.temp.name) / "limited"), max_dimension=4)
        with self.assertRaises(ValidationError):
            limited.create_collection("too-wide", 5)

    def test_snapshot_restore_and_integrity_check(self) -> None:
        self.store.create_collection("docs", 2)
        self.store.upsert_points("docs", [{"id": 1, "vector": [1, 0]}])
        self.store.optimize_indexes()
        manager = SnapshotManager(self.store, str(Path(self.temp.name) / "snapshots"), 2_000_000)
        created = manager.create()
        self.store.delete_collection("docs")
        manager.restore_file(str(Path(self.temp.name) / "snapshots" / created["name"]))
        self.assertEqual(self.store.count_points("docs"), 1)
        self.assertEqual(self.store.index_status()[0]["indexed"], False)
        self.assertEqual(self.store.search("docs", [1, 0], 1)[0]["id"], 1)

    def test_snapshot_hash_failure_does_not_replace_database(self) -> None:
        self.store.create_collection("docs", 2)
        manager = SnapshotManager(self.store, str(Path(self.temp.name) / "snapshots"), 2_000_000)
        created = manager.create()
        original = Path(self.temp.name) / "snapshots" / created["name"]
        tampered = Path(self.temp.name) / "snapshots" / "tampered.snapshot"
        with zipfile.ZipFile(original) as source:
            database = source.read("database.sqlite3")
            manifest = json.loads(source.read("manifest.json"))
        manifest["sha256"] = "0" * 64
        with zipfile.ZipFile(tampered, "w", compression=zipfile.ZIP_STORED) as target:
            target.writestr("database.sqlite3", database)
            target.writestr("manifest.json", json.dumps(manifest))
        with self.assertRaises(ValidationError):
            manager.restore_file(str(tampered))
        self.assertEqual(self.store.get_collection("docs")["name"], "docs")

    def test_legacy_import_requires_and_checks_dimension(self) -> None:
        legacy_path = Path(self.temp.name) / "legacy.sqlite3"
        db = sqlite3.connect(legacy_path)
        db.execute("CREATE TABLE points (seq INTEGER PRIMARY KEY, id INTEGER, vec BLOB, payload TEXT)")
        db.execute(
            "INSERT INTO points(id, vec, payload) VALUES(?,?,?)",
            (7, struct.pack("<2f", 0.25, 0.75), '{"source":"legacy"}'),
        )
        db.commit()
        db.close()
        report = self.store.import_legacy(str(legacy_path), "imported", 2, dry_run=True)
        self.assertEqual(report["points"], 1)
        self.store.import_legacy(str(legacy_path), "imported", 2)
        self.assertEqual(self.store.get_point("imported", 7)["payload"]["source"], "legacy")
        with self.assertRaises(ValidationError):
            self.store.import_legacy(str(legacy_path), "invalid", 3, dry_run=True)

    def test_qdrant_snapshot_import_validates_file_and_collection_metadata(self) -> None:
        with self.assertRaisesRegex(ValidationError, "is a directory"):
            import_qdrant_snapshot(self.store, self.temp.name, "quran_tahlili")
        self.assertEqual(
            _collection_vector_config({
                "result": {
                    "config": {
                        "params": {
                            "vectors": {"size": 1024, "distance": "Cosine"}
                        }
                    }
                }
            }),
            (1024, "Cosine"),
        )
        point = _point_for_vect({
            "id": "00000000-0000-0000-0000-000000000001",
            "vector": [0.25, 0.75],
            "payload": {"source": "qdrant"},
        }, 2)
        self.assertEqual(point["id"], "00000000-0000-0000-0000-000000000001")
        self.assertEqual(point["payload"]["source"], "qdrant")
        with self.assertRaisesRegex(ValidationError, "multiple named vectors"):
            _point_for_vect({"id": 1, "vector": {"a": [1], "b": [2]}}, 1)

    @staticmethod
    def _write_fake_qdrant_snapshot(path: Path, dimension: int = 2, distance: str = "Cosine") -> None:
        with tarfile.open(path, "w") as archive:
            for name, content in (
                ("version.info", b"0.4.2"),
                (
                    "config.json",
                    json.dumps({
                        "params": {"vectors": {"size": dimension, "distance": distance}},
                    }).encode("utf-8"),
                ),
                (
                    "payload_index.json",
                    json.dumps({"schema": {"surah_id": "integer", "nested.field": "keyword"}}).encode("utf-8"),
                ),
            ):
                info = tarfile.TarInfo(name)
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))

    def test_qdrant_snapshot_inspect_dry_run_and_snapshot_manager_detection(self) -> None:
        snap_dir = Path(self.temp.name) / "snapshots"
        snap_dir.mkdir(exist_ok=True)
        qdrant_snap = snap_dir / "qdrant.snapshot"
        self._write_fake_qdrant_snapshot(qdrant_snap, dimension=4, distance="Dot")

        info = inspect_qdrant_snapshot(qdrant_snap)
        self.assertEqual(info["dimension"], 4)
        self.assertEqual(info["distance"], "Dot")
        self.assertEqual(info["format_version"], "0.4.2")
        self.assertEqual(info["payload_fields"], ["surah_id", "nested.field"])

        dry = import_qdrant_snapshot(self.store, str(qdrant_snap), "quran_tahlili", dry_run=True)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(self.store.list_collections(), [])

        manager = SnapshotManager(self.store, str(snap_dir), 2_000_000)
        listed = {item["name"]: item["format"] for item in manager.list()}
        self.assertEqual(listed.get("qdrant.snapshot"), "qdrant")
        with self.assertRaisesRegex(ValidationError, "Qdrant collection snapshot"):
            manager.restore_file(str(qdrant_snap))

    def test_qdrant_snapshot_import_via_qdrant_url(self) -> None:
        qdrant_snap = Path(self.temp.name) / "qdrant.snapshot"
        self._write_fake_qdrant_snapshot(qdrant_snap, dimension=2, distance="Cosine")
        deleted_collections: list[str] = []

        class MockQdrantHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass

            def _send(self, code: int, body: dict) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length else b""
                if "/snapshots/upload" in self.path:
                    self._send(200, {"result": True, "status": "ok"})
                    return
                if self.path.endswith("/points/scroll"):
                    req = json.loads(body.decode("utf-8"))
                    if req.get("offset") is None:
                        self._send(200, {
                            "result": {
                                "points": [{"id": 1, "vector": [1.0, 0.0], "payload": {"surah_id": 1}}],
                                "next_page_offset": 2,
                            }
                        })
                    else:
                        self._send(200, {
                            "result": {
                                "points": [{"id": "two", "vector": [0.0, 1.0], "payload": {"surah_id": 2}}],
                                "next_page_offset": None,
                            }
                        })
                    return
                self._send(404, {"error": "not found"})

            def do_GET(self) -> None:
                self._send(200, {
                    "result": {
                        "config": {"params": {"vectors": {"size": 2, "distance": "Cosine"}}},
                        "payload_schema": {"ayah": {"data_type": "integer"}},
                    }
                })

            def do_DELETE(self) -> None:
                deleted_collections.append(self.path)
                self._send(200, {"result": True})

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockQdrantHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            result = import_qdrant_snapshot(
                self.store,
                str(qdrant_snap),
                "quran_tahlili",
                qdrant_url=f"http://127.0.0.1:{port}",
                batch_size=1,
            )
        finally:
            server.shutdown()
            server.server_close()

        self.assertEqual(result["imported"], 2)
        self.assertEqual(result["payload_indexes"], ["surah_id", "ayah"])
        self.assertEqual(self.store.count_points("quran_tahlili"), 2)
        self.assertEqual(len(deleted_collections), 1)


class ConfigTests(unittest.TestCase):
    def test_default_port_is_project_specific(self) -> None:
        self.assertEqual(Settings().port, 7412)

    def test_precedence_toml_environment_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "config.toml"
            path.write_text("[server]\nport=7000\n", encoding="utf-8")
            old = os.environ.get("VECTORD_PORT")
            os.environ["VECTORD_PORT"] = "7001"
            try:
                configured = load_settings(str(path), {"port": 7002})
            finally:
                if old is None:
                    os.environ.pop("VECTORD_PORT", None)
                else:
                    os.environ["VECTORD_PORT"] = old
        self.assertEqual(configured.port, 7002)


class CacheTests(unittest.TestCase):
    def test_capacity_ttl_and_clear(self) -> None:
        cache = SearchCache(40, 1)
        cache.put("small", [{"id": 1}])
        self.assertEqual(cache.get("small"), [{"id": 1}])
        cache.put("too-large", [{"payload": "x" * 100}])
        self.assertIsNone(cache.get("too-large"))
        cache.clear()
        self.assertIsNone(cache.get("small"))

    def test_expired_entries_are_not_returned(self) -> None:
        cache = SearchCache(1024, 1)
        with patch("vectordb.cache.time.monotonic", side_effect=[100.0, 102.0]):
            cache.put("old", [1])
            self.assertIsNone(cache.get("old"))

    def test_invalidation_prevents_inflight_search_from_refilling_cache(self) -> None:
        started = threading.Event()
        release = threading.Event()

        class DelayedStore:
            calls = 0

            def search(self, collection: str, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    started.set()
                    release.wait(timeout=2)
                    return [{"id": "stale"}]
                return [{"id": "fresh"}]

        store = DelayedStore()
        service = VectorService(store, SearchCache(1024, 30))
        result: list[dict] = []
        worker = threading.Thread(
            target=lambda: result.extend(service.search("docs", vector=[1], limit=1))
        )
        worker.start()
        self.assertTrue(started.wait(timeout=2))
        service.invalidate()
        release.set()
        worker.join(timeout=2)
        self.assertEqual(result, [{"id": "stale"}])
        self.assertEqual(service.search("docs", vector=[1], limit=1), [{"id": "fresh"}])
        self.assertEqual(store.calls, 2)


class ApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        settings = Settings(
            host="127.0.0.1",
            port=0,
            data_dir=self.temp.name,
            snapshot_dir=str(Path(self.temp.name) / "snapshots"),
            max_request_bytes=1024 * 1024,
            max_snapshot_bytes=2 * 1024 * 1024,
        )
        self.store = Store(settings.data_dir)
        self.admin = self.store.ensure_bootstrap_token() or ""
        self.snapshots = SnapshotManager(self.store, settings.snapshot_dir, settings.max_snapshot_bytes)
        self.server = make_server(
            settings, self.store, VectorService(self.store, SearchCache(10, 30)), self.snapshots
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temp.cleanup()

    def request(self, method: str, path: str, body: object | None = None, key: str | None = None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if key:
            headers["api-key"] = key
        request = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        with urllib.request.urlopen(request) as response:
            return response.status, json.loads(response.read())

    def test_auth_limits_and_api_round_trip(self) -> None:
        self.request("GET", "/healthz")
        self.request("GET", "/readyz")
        with self.assertRaises(urllib.error.HTTPError) as unauthenticated:
            self.request("GET", "/api/v1/collections")
        self.assertEqual(unauthenticated.exception.code, 401)
        unauthenticated.exception.close()
        self.request("PUT", "/api/v1/collections/docs", {"dimension": 2}, self.admin)
        self.request(
            "PUT",
            "/api/v1/collections/docs/points",
            {"points": [{"id": 1, "vector": [1, 0], "payload": {}}]},
            self.admin,
        )
        _, result = self.request(
            "POST",
            "/api/v1/collections/docs/points/search",
            {"vector": [1, 0], "limit": 1},
            self.admin,
        )
        self.assertEqual(result["result"][0]["id"], 1)
        _, fetched = self.request("GET", "/api/v1/collections/docs/points/1", key=self.admin)
        self.assertEqual(fetched["id"], 1)
        with self.assertRaises(urllib.error.HTTPError) as invalid_limit:
            self.request(
                "POST",
                "/api/v1/collections/docs/points/search",
                {"vector": [1, 0], "limit": 1001},
                self.admin,
            )
        self.assertEqual(invalid_limit.exception.code, 400)
        invalid_limit.exception.close()
        readonly = self.store.create_token("readonly", "readonly")["token"]
        _, readonly_result = self.request(
            "POST",
            "/api/v1/collections/docs/points/search",
            {"vector": [1, 0], "limit": 1},
            readonly,
        )
        self.assertEqual(readonly_result["result"][0]["id"], 1)
        with self.assertRaises(urllib.error.HTTPError) as forbidden:
            self.request("POST", "/api/v1/%73napshots", {}, readonly)
        self.assertEqual(forbidden.exception.code, 403)
        forbidden.exception.close()

    def test_request_body_byte_limit(self) -> None:
        self.request("PUT", "/api/v1/collections/docs", {"dimension": 2}, self.admin)
        body = b" " * (1024 * 1024 + 1)
        request = urllib.request.Request(
            self.base + "/api/v1/collections/docs/points",
            data=body,
            headers={"api-key": self.admin, "Content-Type": "application/json"},
            method="PUT",
        )
        with self.assertRaises(urllib.error.HTTPError) as too_large:
            urllib.request.urlopen(request)
        self.assertEqual(too_large.exception.code, 413)
        too_large.exception.close()

    def test_snapshot_restore_api(self) -> None:
        self.request("PUT", "/api/v1/collections/docs", {"dimension": 2}, self.admin)
        self.request(
            "PUT",
            "/api/v1/collections/docs/points",
            {"points": [{"id": 1, "vector": [1, 0]}]},
            self.admin,
        )
        _, snapshot = self.request("POST", "/api/v1/snapshots", {}, self.admin)
        self.request("DELETE", "/api/v1/collections/docs", key=self.admin)
        snapshot_bytes = (Path(self.temp.name) / "snapshots" / snapshot["name"]).read_bytes()
        request = urllib.request.Request(
            self.base + "/api/v1/snapshots/restore",
            data=snapshot_bytes,
            headers={"api-key": self.admin, "Content-Type": "application/octet-stream"},
            method="POST",
        )
        with urllib.request.urlopen(request) as response:
            self.assertEqual(response.status, 200)
        self.assertEqual(self.store.count_points("docs"), 1)

    def test_hnsw_maintenance_api(self) -> None:
        self.request("PUT", "/api/v1/collections/docs", {"dimension": 2}, self.admin)
        self.request(
            "PUT",
            "/api/v1/collections/docs/points",
            {"points": [{"id": 1, "vector": [1, 0]}]},
            self.admin,
        )
        _, optimized = self.request("POST", "/api/v1/maintenance/optimize", {}, self.admin)
        self.assertEqual(optimized["optimized"], ["docs"])
        _, status = self.request("GET", "/api/v1/maintenance/indexes", key=self.admin)
        self.assertTrue(status["indexes"][0]["indexed"])


if __name__ == "__main__":
    unittest.main()

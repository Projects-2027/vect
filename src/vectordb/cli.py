from __future__ import annotations

import argparse
import http.client
import json
import logging
import os
import ssl
import sys
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .api import make_server
from .cache import SearchCache
from .config import Settings, load_settings
from .errors import VectorDBError
from .qdrant_import import import_qdrant_snapshot
from .service import VectorService
from .snapshots import SnapshotManager
from .storage import Store


def _json_argument(value: str, max_bytes: int) -> Any:
    if value.startswith("@"):
        path = Path(value[1:])
        try:
            if path.stat().st_size > max_bytes:
                raise ValueError(f"JSON input file exceeds the configured {max_bytes}-byte request limit.")
            return json.loads(path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise ValueError(f"Cannot read JSON input file '{value[1:]}': {exc}") from exc
    if len(value.encode("utf-8")) > max_bytes:
        raise ValueError(f"JSON argument exceeds the configured {max_bytes}-byte request limit.")
    try:
        return json.loads(value)
    except json.JSONDecodeError as exc:
        raise ValueError("Argument must be valid JSON or @path/to/file.json.") from exc


def _request(
    url: str,
    api_key: str,
    method: str = "GET",
    body: Any = None,
    raw: bytes | None = None,
) -> tuple[bytes, str]:
    headers = {"Accept": "application/json"}
    if api_key:
        headers["api-key"] = api_key
    data = raw
    if body is not None:
        data = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif raw is not None:
        headers["Content-Type"] = "application/octet-stream"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read(), response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        payload = exc.read()
        try:
            message = json.loads(payload).get("error", {}).get("message", payload.decode("utf-8", "replace"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            message = payload.decode("utf-8", "replace")
        raise RuntimeError(f"HTTP {exc.code}: {message}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not connect to {url}: {exc.reason}") from exc


def _client_credentials(args: argparse.Namespace, settings: Settings) -> tuple[str, str]:
    base = args.url or f"http://{settings.host}:{settings.port}"
    key = args.api_key or os.environ.get("VECTORD_API_KEY", "")
    return base.rstrip("/"), key


def _http_connection(url: str) -> http.client.HTTPConnection:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("API URL must use http:// or https:// and include a hostname.")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if parsed.scheme == "https":
        connection: http.client.HTTPConnection = http.client.HTTPSConnection(
            parsed.hostname, port, timeout=60, context=ssl.create_default_context()
        )
    else:
        connection = http.client.HTTPConnection(parsed.hostname, port, timeout=60)
    return connection


def _download_to_file(url: str, api_key: str, output: Path) -> int:
    connection = _http_connection(url)
    parsed = urllib.parse.urlsplit(url)
    request_path = parsed.path or "/"
    if parsed.query:
        request_path += f"?{parsed.query}"
    headers = {"Accept": "application/octet-stream"}
    if api_key:
        headers["api-key"] = api_key
    try:
        connection.request("GET", request_path, headers=headers)
        response = connection.getresponse()
        if response.status >= 400:
            message = response.read(64 * 1024).decode("utf-8", "replace")
            raise RuntimeError(f"HTTP {response.status}: {message}")
        output.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=f".{output.name}.", suffix=".download", dir=output.parent)
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as stream:
                total = 0
                while chunk := response.read(1024 * 1024):
                    stream.write(chunk)
                    total += len(chunk)
            os.replace(temp_path, output)
            return total
        finally:
            temp_path.unlink(missing_ok=True)
    except OSError as exc:
        raise RuntimeError(f"Snapshot download failed: {exc}") from exc
    finally:
        connection.close()


def _upload_file(url: str, api_key: str, source: Path) -> Any:
    connection = _http_connection(url)
    parsed = urllib.parse.urlsplit(url)
    request_path = parsed.path or "/"
    if parsed.query:
        request_path += f"?{parsed.query}"
    headers = {
        "Content-Type": "application/octet-stream",
        "Content-Length": str(source.stat().st_size),
        "Accept": "application/json",
    }
    if api_key:
        headers["api-key"] = api_key
    try:
        connection.putrequest("POST", request_path)
        for name, value in headers.items():
            connection.putheader(name, value)
        connection.endheaders()
        with source.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                connection.send(chunk)
        response = connection.getresponse()
        payload = response.read()
        if response.status >= 400:
            try:
                message = json.loads(payload).get("error", {}).get("message", payload.decode("utf-8", "replace"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                message = payload.decode("utf-8", "replace")
            raise RuntimeError(f"HTTP {response.status}: {message}")
        return json.loads(payload) if payload else {}
    except OSError as exc:
        raise RuntimeError(f"Snapshot upload failed: {exc}") from exc
    finally:
        connection.close()


def _api(args: argparse.Namespace, settings: Settings, method: str, path: str, body: Any = None, raw: bytes | None = None) -> Any:
    base = args.url or f"http://{settings.host}:{settings.port}"
    key = args.api_key or os.environ.get("VECTORD_API_KEY", "")
    if body is not None:
        encoded_body = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        if len(encoded_body) > settings.max_request_bytes:
            raise ValueError(f"JSON request exceeds the configured {settings.max_request_bytes}-byte limit.")
    result, content_type = _request(base.rstrip("/") + path, key, method, body, raw)
    if content_type.startswith("application/octet-stream"):
        return result
    return json.loads(result) if result else {}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vectordb", description="Manage the CPU-only vector database.")
    parser.add_argument("--config", help="Path to a TOML configuration file.")
    parser.add_argument("--url", help="Vector database HTTP(S) URL.")
    parser.add_argument("--api-key", help="API key; prefer VECTORD_API_KEY for scripts.")
    commands = parser.add_subparsers(dest="command", required=True)

    serve = commands.add_parser("serve", help="Run the HTTP API server.")
    serve.add_argument("--host")
    serve.add_argument("--port", type=int)
    serve.add_argument("--data-dir")
    serve.add_argument("--snapshot-dir")
    serve.add_argument("--wal-autocheckpoint-frames", type=int)
    serve.add_argument("--max-request-bytes", type=int)
    serve.add_argument("--max-snapshot-bytes", type=int)
    serve.add_argument("--max-batch-size", type=int)
    serve.add_argument("--max-dimension", type=int)
    serve.add_argument("--max-top-k", type=int)
    serve.add_argument("--max-ef", type=int)
    serve.add_argument("--hnsw-m", type=int)
    serve.add_argument("--hnsw-ef-construction", type=int)
    serve.add_argument("--hnsw-ef-search", type=int)
    serve.add_argument("--optimizer-interval-seconds", type=int)
    serve.add_argument("--optimizer-min-new", type=int)
    serve.add_argument("--optimizer-max-dead-ratio", type=float)
    serve.add_argument("--optimizer-batch-size", type=int)
    serve.add_argument("--cache-capacity", type=int)
    serve.add_argument("--cache-ttl-seconds", type=int)
    serve.add_argument("--bootstrap-token")
    serve.add_argument("--log-level")
    serve.add_argument("--tls-cert")
    serve.add_argument("--tls-key")

    collection = commands.add_parser("collection", help="Manage collections.")
    collection_sub = collection.add_subparsers(dest="action", required=True)
    create = collection_sub.add_parser("create")
    create.add_argument("name")
    create.add_argument("--dimension", type=int, required=True)
    create.add_argument("--distance", choices=("Cosine", "Dot", "Euclid"), default="Cosine")
    collection_sub.add_parser("list")
    get_collection = collection_sub.add_parser("get")
    get_collection.add_argument("name")
    rename = collection_sub.add_parser("rename")
    rename.add_argument("name")
    rename.add_argument("new_name")
    delete_collection = collection_sub.add_parser("delete")
    delete_collection.add_argument("name")

    aliases = commands.add_parser("alias", help="Manage collection aliases.")
    alias_sub = aliases.add_subparsers(dest="action", required=True)
    alias_create = alias_sub.add_parser("create")
    alias_create.add_argument("alias")
    alias_create.add_argument("collection")
    alias_sub.add_parser("list")
    alias_delete = alias_sub.add_parser("delete")
    alias_delete.add_argument("alias")

    points = commands.add_parser("points", help="Manage and search points.")
    point_sub = points.add_subparsers(dest="action", required=True)
    upsert = point_sub.add_parser("upsert")
    upsert.add_argument("collection")
    upsert.add_argument("--points", required=True, help="JSON array or @path to JSON file.")
    search = point_sub.add_parser("search")
    search.add_argument("collection")
    search.add_argument("--vector", required=True, help="JSON vector or @path to JSON file.")
    search.add_argument("--limit", type=int, default=10)
    search.add_argument("--filter", help="JSON filter object.")
    search.add_argument("--ef", type=int)
    search.add_argument("--with-payload", action="store_true")
    search.add_argument("--with-vector", action="store_true")
    get_point = point_sub.add_parser("get")
    get_point.add_argument("collection")
    get_point.add_argument("point_id", help="JSON integer/string ID, e.g. 12 or 'item-a'.")
    delete_point = point_sub.add_parser("delete")
    delete_point.add_argument("collection")
    delete_point.add_argument("--ids", required=True, help="JSON array of IDs.")
    count = point_sub.add_parser("count")
    count.add_argument("collection")
    scroll = point_sub.add_parser("list")
    scroll.add_argument("collection")
    scroll.add_argument("--limit", type=int, default=100)
    scroll.add_argument("--offset", type=int, default=0)

    tokens = commands.add_parser("token", help="Manage API keys (admin key required).")
    token_sub = tokens.add_subparsers(dest="action", required=True)
    token_create = token_sub.add_parser("create")
    token_create.add_argument("--name", required=True)
    token_create.add_argument("--role", choices=("admin", "readwrite", "readonly"), default="readwrite")
    token_sub.add_parser("list")
    token_revoke = token_sub.add_parser("revoke")
    token_revoke.add_argument("token_id")

    snapshots = commands.add_parser("snapshot", help="Create and restore database snapshots.")
    snapshot_sub = snapshots.add_subparsers(dest="action", required=True)
    snapshot_create = snapshot_sub.add_parser("create")
    snapshot_create.add_argument("--name")
    snapshot_sub.add_parser("list")
    snapshot_download = snapshot_sub.add_parser("download")
    snapshot_download.add_argument("name")
    snapshot_download.add_argument("--output", required=True)
    snapshot_restore = snapshot_sub.add_parser("restore")
    snapshot_restore.add_argument("path")

    legacy = commands.add_parser("import-legacy", help="Import points from the prototype SQLite database.")
    legacy.add_argument("--source", required=True)
    legacy.add_argument("--collection", required=True)
    legacy.add_argument("--dimension", type=int, required=True)
    legacy.add_argument("--distance", choices=("Cosine", "Dot", "Euclid"), default="Cosine")
    legacy.add_argument("--dry-run", action="store_true")

    qdrant_import = commands.add_parser(
        "import-qdrant-snapshot",
        help="Import a Qdrant collection snapshot using a temporary Docker container or running Qdrant server.",
    )
    qdrant_import.add_argument("--file", required=True, help="Path to a Qdrant .snapshot file.")
    qdrant_import.add_argument("--collection", required=True, help="Destination collection name in vect.")
    qdrant_import.add_argument(
        "--qdrant-image",
        default="qdrant/qdrant:latest",
        help="Qdrant Docker image to use; choose a version compatible with the snapshot.",
    )
    qdrant_import.add_argument(
        "--qdrant-url",
        help="URL of an already-running Qdrant server (e.g. http://127.0.0.1:6333) instead of Docker.",
    )
    qdrant_import.add_argument(
        "--qdrant-api-key",
        help="Optional API key for the running Qdrant server specified by --qdrant-url.",
    )
    qdrant_import.add_argument(
        "--batch-size",
        type=int,
        default=128,
        help="Number of points per import batch (1-256).",
    )
    qdrant_import.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect and validate the Qdrant snapshot without importing points.",
    )
    qdrant_import.add_argument(
        "--optimize",
        action="store_true",
        help="Build HNSW indexes immediately after importing points.",
    )

    smoke = commands.add_parser("smoke-test", help="Search an existing point to verify a collection.")
    smoke.add_argument("collection")

    checkpoint = commands.add_parser("checkpoint", help="Checkpoint the SQLite write-ahead log.")
    checkpoint.add_argument("--mode", choices=("PASSIVE", "FULL", "RESTART", "TRUNCATE"), default="PASSIVE")
    compact = commands.add_parser("compact", help="Remove deleted point tombstones.")
    payload_index = commands.add_parser("payload-index", help="Create a payload field index.")
    payload_index.add_argument("collection")
    payload_index.add_argument("field")
    index = commands.add_parser("index", help="Inspect or optimize HNSW indexes.")
    index_sub = index.add_subparsers(dest="action", required=True)
    index_sub.add_parser("status")
    index_sub.add_parser("optimize")

    return parser


def _print(value: Any) -> None:
    if isinstance(value, bytes):
        sys.stdout.buffer.write(value)
    else:
        print(json.dumps(value, indent=2, ensure_ascii=False))


def _serve(args: argparse.Namespace, settings: Settings) -> int:
    setting_names = (
        "host", "port", "data_dir", "snapshot_dir", "wal_autocheckpoint_frames",
        "max_request_bytes", "max_snapshot_bytes", "max_batch_size", "max_dimension", "max_top_k",
        "max_ef", "hnsw_m", "hnsw_ef_construction", "hnsw_ef_search",
        "optimizer_interval_seconds", "optimizer_min_new", "optimizer_max_dead_ratio",
        "optimizer_batch_size", "cache_capacity", "cache_ttl_seconds", "bootstrap_token", "log_level",
    )
    overrides = {name: getattr(args, name, None) for name in setting_names}
    settings = load_settings(args.config, overrides)
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper()),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    store = Store(
        settings.data_dir,
        settings.wal_autocheckpoint_frames,
        settings.max_dimension,
        settings.hnsw_m,
        settings.hnsw_ef_construction,
        settings.hnsw_ef_search,
        settings.optimizer_min_new,
        settings.optimizer_max_dead_ratio,
        settings.optimizer_batch_size,
    )
    bootstrap = store.ensure_bootstrap_token(settings.bootstrap_token)
    if bootstrap:
        print("Bootstrap admin API key (shown once; save it securely):", file=sys.stderr)
        print(bootstrap, file=sys.stderr)
    snapshots = SnapshotManager(store, settings.snapshot_dir, settings.max_snapshot_bytes)
    service = VectorService(store, SearchCache(settings.cache_capacity, settings.cache_ttl_seconds))
    server = make_server(settings, store, service, snapshots, args.tls_cert, args.tls_key)
    scheme = "https" if args.tls_cert else "http"
    print(f"Vector database listening on {scheme}://{settings.host}:{settings.port}", file=sys.stderr)
    store.start_optimizer(settings.optimizer_interval_seconds)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Shutting down.", file=sys.stderr)
    finally:
        server.server_close()
        store.stop_optimizer()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        settings = load_settings(args.config)
        if args.command == "serve":
            return _serve(args, settings)
        if args.command == "import-legacy":
            store = Store(settings.data_dir, settings.wal_autocheckpoint_frames, settings.max_dimension)
            _print(store.import_legacy(
                args.source,
                args.collection,
                args.dimension,
                args.distance,
                args.dry_run,
                settings.max_batch_size,
            ))
            return 0
        if args.command == "import-qdrant-snapshot":
            if not 1 <= args.batch_size <= min(256, settings.max_batch_size):
                raise ValueError(
                    f"Batch size must be from 1 through {min(256, settings.max_batch_size)}."
                )
            store = Store(
                settings.data_dir,
                settings.wal_autocheckpoint_frames,
                settings.max_dimension,
                settings.hnsw_m,
                settings.hnsw_ef_construction,
                settings.hnsw_ef_search,
                settings.optimizer_min_new,
                settings.optimizer_max_dead_ratio,
                settings.optimizer_batch_size,
            )
            _print(import_qdrant_snapshot(
                store,
                args.file,
                args.collection,
                args.qdrant_image,
                args.batch_size,
                qdrant_url=args.qdrant_url,
                qdrant_api_key=args.qdrant_api_key,
                dry_run=args.dry_run,
                optimize=args.optimize,
            ))
            return 0
        if args.command == "smoke-test":
            points = _api(args, settings, "GET", f"/api/v1/collections/{urllib.parse.quote(args.collection, safe='')}/points?limit=1")
            first = points.get("points", [])
            if not first:
                raise RuntimeError(f"Collection '{args.collection}' contains no points to test.")
            result = _api(
                args,
                settings,
                "POST",
                f"/api/v1/collections/{urllib.parse.quote(args.collection, safe='')}/points/search",
                {"vector": first[0]["vector"], "limit": 1},
            )
            if not result.get("result"):
                raise RuntimeError("Search smoke test returned no results.")
            _print({"status": "passed", "collection": args.collection, "result": result["result"][0]})
            return 0

        if args.command == "collection":
            name = urllib.parse.quote(getattr(args, "name", ""), safe="")
            if args.action == "list":
                result = _api(args, settings, "GET", "/api/v1/collections")
            elif args.action == "create":
                result = _api(args, settings, "PUT", f"/api/v1/collections/{urllib.parse.quote(args.name, safe='')}",
                              {"dimension": args.dimension, "distance": args.distance})
            elif args.action == "get":
                result = _api(args, settings, "GET", f"/api/v1/collections/{name}")
            elif args.action == "rename":
                result = _api(args, settings, "POST", f"/api/v1/collections/{name}/rename", {"new_name": args.new_name})
            else:
                result = _api(args, settings, "DELETE", f"/api/v1/collections/{name}")
            _print(result)
            return 0

        if args.command == "alias":
            if args.action == "list":
                result = _api(args, settings, "GET", "/api/v1/aliases")
            elif args.action == "create":
                result = _api(
                    args,
                    settings,
                    "POST",
                    "/api/v1/aliases",
                    {"alias": args.alias, "collection_name": args.collection},
                )
            else:
                result = _api(
                    args, settings, "DELETE", f"/api/v1/aliases/{urllib.parse.quote(args.alias, safe='')}"
                )
            _print(result)
            return 0

        if args.command == "points":
            collection = urllib.parse.quote(args.collection, safe="")
            if args.action == "upsert":
                result = _api(args, settings, "PUT", f"/api/v1/collections/{collection}/points",
                              {"points": _json_argument(args.points, settings.max_request_bytes)})
            elif args.action == "search":
                body = {
                    "vector": _json_argument(args.vector, settings.max_request_bytes),
                    "limit": args.limit,
                    "with_payload": args.with_payload,
                    "with_vector": args.with_vector,
                }
                if args.filter:
                    body["filter"] = _json_argument(args.filter, settings.max_request_bytes)
                if args.ef is not None:
                    body["ef"] = args.ef
                result = _api(args, settings, "POST", f"/api/v1/collections/{collection}/points/search", body)
            elif args.action == "get":
                point_id = _json_argument(args.point_id, settings.max_request_bytes)
                encoded_id = urllib.parse.quote(json.dumps(point_id, separators=(",", ":")), safe="")
                result = _api(args, settings, "GET", f"/api/v1/collections/{collection}/points/{encoded_id}")
            elif args.action == "delete":
                result = _api(args, settings, "POST", f"/api/v1/collections/{collection}/points/delete",
                              {"points": _json_argument(args.ids, settings.max_request_bytes)})
            elif args.action == "count":
                result = _api(args, settings, "GET", f"/api/v1/collections/{collection}/points/count")
            else:
                result = _api(args, settings, "GET",
                              f"/api/v1/collections/{collection}/points?limit={args.limit}&offset={args.offset}")
            _print(result)
            return 0

        if args.command == "token":
            if args.action == "create":
                result = _api(args, settings, "POST", "/api/v1/tokens", {"name": args.name, "role": args.role})
            elif args.action == "list":
                result = _api(args, settings, "GET", "/api/v1/tokens")
            else:
                result = _api(args, settings, "DELETE", f"/api/v1/tokens/{urllib.parse.quote(args.token_id, safe='')}")
            _print(result)
            return 0

        if args.command == "snapshot":
            if args.action == "create":
                result = _api(args, settings, "POST", "/api/v1/snapshots", {"name": args.name} if args.name else {})
            elif args.action == "list":
                result = _api(args, settings, "GET", "/api/v1/snapshots")
            elif args.action == "download":
                name = urllib.parse.quote(args.name, safe="")
                base, key = _client_credentials(args, settings)
                total = _download_to_file(
                    base + f"/api/v1/snapshots/{name}", key, Path(args.output)
                )
                result = {"downloaded": args.name, "output": args.output, "bytes": total}
            else:
                base, key = _client_credentials(args, settings)
                result = _upload_file(
                    base + "/api/v1/snapshots/restore", key, Path(args.path)
                )
            _print(result)
            return 0

        if args.command == "checkpoint":
            _print(_api(args, settings, "POST", "/api/v1/maintenance/checkpoint", {"mode": args.mode}))
            return 0
        if args.command == "compact":
            _print(_api(args, settings, "POST", "/api/v1/maintenance/compact", {}))
            return 0
        if args.command == "payload-index":
            collection = urllib.parse.quote(args.collection, safe="")
            _print(_api(args, settings, "POST", f"/api/v1/collections/{collection}/index", {"field": args.field}))
            return 0
        if args.command == "index":
            if args.action == "status":
                result = _api(args, settings, "GET", "/api/v1/maintenance/indexes")
            else:
                result = _api(args, settings, "POST", "/api/v1/maintenance/optimize", {})
            _print(result)
            return 0
        parser.error("Unsupported command.")
    except (
        ValueError,
        RuntimeError,
        OSError,
        subprocess.SubprocessError,
        http.client.HTTPException,
        VectorDBError,
    ) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

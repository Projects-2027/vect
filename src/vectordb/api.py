from __future__ import annotations

import json
import logging
import os
import ssl
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from .config import Settings
from .errors import (
    ForbiddenError,
    NotFoundError,
    ServiceUnavailableError,
    TooLargeError,
    UnauthorizedError,
    ValidationError,
    VectorDBError,
)
from .service import VectorService
from .snapshots import SnapshotManager
from .storage import Store

LOG = logging.getLogger("vectordb.api")


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON number: {value}.")


def make_server(
    settings: Settings,
    store: Store,
    service: VectorService,
    snapshots: SnapshotManager,
    tls_cert: str | None = None,
    tls_key: str | None = None,
) -> ThreadingHTTPServer:
    class LimitedThreadingHTTPServer(ThreadingHTTPServer):
        daemon_threads = True

        def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler]):
            self._worker_slots = threading.BoundedSemaphore(4)
            super().__init__(address, handler)

        def process_request(self, request: Any, client_address: Any) -> None:
            self._worker_slots.acquire()
            try:
                super().process_request(request, client_address)
            except Exception:
                self._worker_slots.release()
                raise

        def process_request_thread(self, request: Any, client_address: Any) -> None:
            try:
                super().process_request_thread(request, client_address)
            finally:
                self._worker_slots.release()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self) -> None:
            super().setup()
            self.request.settimeout(30)

        def log_message(self, fmt: str, *args: Any) -> None:
            LOG.info("%s - %s", self.client_address[0], fmt % args)

        def do_GET(self) -> None:
            self._handle()

        def do_PUT(self) -> None:
            self._handle()

        def do_POST(self) -> None:
            self._handle()

        def do_PATCH(self) -> None:
            self._handle()

        def do_DELETE(self) -> None:
            self._handle()

        def _send_json(self, status: int, value: Any) -> None:
            body = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _send_bytes(self, status: int, data: bytes, content_type: str, filename: str | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if filename:
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.end_headers()
            self.wfile.write(data)

        def _send_file(self, status: int, path: Path, content_type: str, filename: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(path.stat().st_size))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.end_headers()
            with path.open("rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    self.wfile.write(chunk)

        def _error(self, error: VectorDBError) -> None:
            self.close_connection = True
            self._send_json(error.status_code, {"error": {"code": error.code, "message": error.message}})

        def _read_body(self, snapshot: bool = False) -> bytes:
            length = self._body_length(snapshot)
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValidationError("Request body ended before Content-Length bytes were received.")
            return body

        def _body_length(self, snapshot: bool = False) -> int:
            length_value = self.headers.get("Content-Length")
            if length_value is None:
                raise ValidationError("Content-Length header is required.")
            try:
                length = int(length_value)
            except ValueError as exc:
                raise ValidationError("Content-Length must be an integer.") from exc
            if length < 0:
                raise ValidationError("Content-Length cannot be negative.")
            limit = settings.max_snapshot_bytes if snapshot else settings.max_request_bytes
            if length > limit:
                raise TooLargeError(f"Request body exceeds the configured {limit}-byte limit.")
            return length

        def _restore_upload(self) -> dict[str, Any]:
            length = self._body_length(snapshot=True)
            fd, temp_name = tempfile.mkstemp(prefix=".snapshot-upload-", dir=store.data_dir)
            try:
                remaining = length
                with os.fdopen(fd, "wb") as stream:
                    while remaining:
                        chunk = self.rfile.read(min(1024 * 1024, remaining))
                        if not chunk:
                            raise ValidationError("Snapshot upload ended before Content-Length bytes were received.")
                        stream.write(chunk)
                        remaining -= len(chunk)
                return snapshots.restore_file(temp_name)
            finally:
                Path(temp_name).unlink(missing_ok=True)

        def _json_body(self) -> dict[str, Any]:
            raw = self._read_body()
            try:
                value = json.loads(raw or b"{}", parse_constant=_reject_json_constant)
            except (RecursionError, UnicodeDecodeError, ValueError) as exc:
                raise ValidationError("Request body must contain valid JSON.") from exc
            if not isinstance(value, dict):
                raise ValidationError("Request body must be a JSON object.")
            return value

        def _role(self, path: str) -> str:
            token = self.headers.get("api-key")
            if token is None:
                authorization = self.headers.get("Authorization", "")
                if authorization.lower().startswith("bearer "):
                    token = authorization[7:].strip()
            if not token:
                raise UnauthorizedError("Provide an API key in the 'api-key' header or as a Bearer token.")
            role = store.authenticate(token)
            if role is None:
                raise UnauthorizedError("The supplied API key is invalid.")
            parts = [unquote(part) for part in path.split("/") if part]
            is_admin_path = (
                len(parts) >= 3 and parts[:2] == ["api", "v1"]
                and parts[2] in {"tokens", "snapshots", "maintenance"}
            )
            if is_admin_path and role != "admin":
                raise ForbiddenError("This operation requires an admin API key.")
            if "snapshots" in parts[2:] and role != "admin":
                raise ForbiddenError("Snapshot operations require an admin API key.")
            return role

        def _handle(self) -> None:
            try:
                parsed = urlsplit(self.path)
                path = parsed.path
                query = parse_qs(parsed.query)
                if path == "/healthz" and self.command == "GET":
                    self._send_json(200, {"status": "ok"})
                    return
                if path == "/readyz" and self.command == "GET":
                    try:
                        store.ready()
                    except Exception as exc:
                        LOG.exception("Readiness check failed.")
                        raise ServiceUnavailableError("Storage is not ready.") from exc
                    self._send_json(200, {"status": "ready"})
                    return
                if path.startswith("/api/v1/"):
                    role = self._role(path)
                    parts = [unquote(part) for part in path.split("/") if part]
                    route = parts[2:]
                    is_search = (
                        self.command == "POST"
                        and len(route) == 4
                        and route[0] == "collections"
                        and route[2:] == ["points", "search"]
                    )
                    if self.command not in {"GET", "HEAD"} and not is_search and role == "readonly":
                        raise ForbiddenError("This operation requires a readwrite or admin API key.")
                    self._dispatch(path, query)
                    return
                raise NotFoundError("Endpoint was not found.")
            except VectorDBError as exc:
                self._error(exc)
            except (BrokenPipeError, ConnectionResetError):
                LOG.info("Client disconnected while receiving a response.")
            except Exception:
                LOG.exception("Unhandled request failure.")
                self._error(VectorDBError("The server could not complete the request."))

        def _dispatch(self, path: str, query: dict[str, list[str]]) -> None:
            parts = [unquote(part) for part in path.split("/") if part]
            if parts[:2] != ["api", "v1"]:
                raise NotFoundError("Endpoint was not found.")
            route = parts[2:]
            method = self.command

            if route == ["collections"]:
                if method == "GET":
                    self._send_json(200, {"collections": store.list_collections()})
                    return
                raise NotFoundError("Endpoint was not found.")

            if route == ["aliases"]:
                if method == "GET":
                    self._send_json(200, {"aliases": store.list_aliases()})
                    return
                if method == "POST":
                    body = self._json_body()
                    result = store.create_alias(body.get("alias"), body.get("collection_name"))
                    service.invalidate()
                    self._send_json(201, result)
                    return
                raise NotFoundError("Endpoint was not found.")

            if len(route) == 2 and route[0] == "aliases" and method == "DELETE":
                store.delete_alias(route[1])
                service.invalidate()
                self._send_json(200, {"deleted": route[1]})
                return

            if len(route) >= 2 and route[0] == "collections":
                collection = route[1]
                tail = route[2:]
                if not tail:
                    if method == "PUT":
                        body = self._json_body()
                        vectors = body.get("vectors", {})
                        if isinstance(vectors, dict):
                            dimension = vectors.get("size", body.get("dimension"))
                            distance = vectors.get("distance", body.get("distance", "Cosine"))
                        else:
                            dimension = body.get("dimension")
                            distance = body.get("distance", "Cosine")
                        self._send_json(201, store.create_collection(collection, dimension, distance))
                        return
                    if method == "GET":
                        self._send_json(200, store.get_collection(collection))
                        return
                    if method == "DELETE":
                        store.delete_collection(collection)
                        service.invalidate()
                        self._send_json(200, {"deleted": collection})
                        return
                    raise NotFoundError("Endpoint was not found.")
                if tail == ["rename"] and method == "POST":
                    body = self._json_body()
                    result = store.rename_collection(collection, body.get("new_name"))
                    service.invalidate()
                    self._send_json(200, result)
                    return
                if tail == ["aliases"] and method == "POST":
                    body = self._json_body()
                    result = store.create_alias(body.get("alias"), collection)
                    service.invalidate()
                    self._send_json(201, result)
                    return
                if tail == ["points"] and method == "PUT":
                    body = self._json_body()
                    points = body.get("points")
                    if not isinstance(points, list):
                        raise ValidationError("Request must contain a 'points' list.")
                    if len(points) > settings.max_batch_size:
                        raise TooLargeError(f"Batch contains more than {settings.max_batch_size} points.")
                    count = store.upsert_points(collection, points)
                    service.invalidate()
                    self._send_json(200, {"upserted": count})
                    return
                if tail == ["points", "search"] and method == "POST":
                    body = self._json_body()
                    limit = body.get("limit", 10)
                    ef = body.get("ef", min(64, settings.max_ef))
                    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= settings.max_top_k:
                        raise ValidationError(f"'limit' must be an integer from 1 to {settings.max_top_k}.")
                    if isinstance(ef, bool) or not isinstance(ef, int) or not 1 <= ef <= settings.max_ef:
                        raise ValidationError(f"'ef' must be an integer from 1 to {settings.max_ef}.")
                    if "vector" not in body:
                        raise ValidationError("Search request must include 'vector'.")
                    with_payload = body.get("with_payload", False)
                    with_vector = body.get("with_vector", False)
                    if not isinstance(with_payload, bool) or not isinstance(with_vector, bool):
                        raise ValidationError("'with_payload' and 'with_vector' must be boolean values.")
                    result = service.search(
                        collection,
                        vector=body["vector"],
                        limit=limit,
                        where=body.get("filter", body.get("where")),
                        with_payload=with_payload,
                        with_vector=with_vector,
                        ef=ef,
                    )
                    self._send_json(200, {"result": result})
                    return
                if tail == ["points", "delete"] and method == "POST":
                    body = self._json_body()
                    ids = body.get("points")
                    if not isinstance(ids, list):
                        raise ValidationError("Delete request must include a 'points' list of IDs.")
                    if len(ids) > settings.max_batch_size:
                        raise TooLargeError(f"Batch contains more than {settings.max_batch_size} point IDs.")
                    deleted = store.delete_points(collection, ids)
                    service.invalidate()
                    self._send_json(200, {"deleted": deleted})
                    return
                if tail == ["points", "count"] and method == "GET":
                    self._send_json(200, {"count": store.count_points(collection)})
                    return
                if tail == ["points"] and method == "GET":
                    limit = self._query_int(query, "limit", 100, 1, settings.max_batch_size)
                    offset = self._query_int(query, "offset", 0, 0, 2**31 - 1)
                    self._send_json(200, {"points": store.list_points(collection, limit, offset)})
                    return
                if len(tail) == 2 and tail[0] == "points" and method == "GET":
                    with_vector = self._query_bool(query, "with_vector", True)
                    try:
                        point_id = json.loads(tail[1])
                    except json.JSONDecodeError:
                        point_id = tail[1]
                    self._send_json(200, store.get_point(collection, point_id, with_vector))
                    return
                if tail == ["index"] and method == "POST":
                    body = self._json_body()
                    index = store.create_payload_index(collection, body.get("field"))
                    self._send_json(201, {"index": index})
                    return
            if route == ["snapshots"]:
                if method == "GET":
                    self._send_json(200, {"snapshots": snapshots.list()})
                    return
                if method == "POST":
                    body = self._json_body()
                    self._send_json(201, snapshots.create(body.get("name")))
                    return
            if route == ["snapshots", "restore"] and method == "POST":
                result = self._restore_upload()
                service.invalidate()
                self._send_json(200, result)
                return
            if len(route) == 2 and route[0] == "snapshots" and method == "GET":
                path_to_snapshot = snapshots.get_path(route[1])
                self._send_file(200, path_to_snapshot, "application/octet-stream", path_to_snapshot.name)
                return

            if route == ["tokens"]:
                if method == "GET":
                    self._send_json(200, {"tokens": store.list_tokens()})
                    return
                if method == "POST":
                    body = self._json_body()
                    self._send_json(201, store.create_token(body.get("name"), body.get("role", "readwrite")))
                    return
            if len(route) == 2 and route[0] == "tokens" and method == "DELETE":
                store.revoke_token(route[1])
                self._send_json(200, {"revoked": route[1]})
                return

            if route == ["maintenance", "checkpoint"] and method == "POST":
                body = self._json_body()
                self._send_json(200, store.checkpoint(body.get("mode", "PASSIVE")))
                return
            if route == ["maintenance", "compact"] and method == "POST":
                removed = store.compact_tombstones()
                service.invalidate()
                self._send_json(200, {"tombstones_removed": removed})
                return
            if route == ["maintenance", "indexes"] and method == "GET":
                self._send_json(200, {"indexes": store.index_status()})
                return
            if route == ["maintenance", "optimize"] and method == "POST":
                self._send_json(200, store.optimize_indexes())
                return
            raise NotFoundError("Endpoint was not found.")

        @staticmethod
        def _query_int(query: dict[str, list[str]], name: str, default: int, minimum: int, maximum: int) -> int:
            values = query.get(name)
            if not values:
                return default
            try:
                value = int(values[0])
            except ValueError as exc:
                raise ValidationError(f"Query parameter '{name}' must be an integer.") from exc
            if not minimum <= value <= maximum:
                raise ValidationError(f"Query parameter '{name}' must be between {minimum} and {maximum}.")
            return value

        @staticmethod
        def _query_bool(query: dict[str, list[str]], name: str, default: bool) -> bool:
            values = query.get(name)
            if not values:
                return default
            if values[0].lower() not in {"true", "false"}:
                raise ValidationError(f"Query parameter '{name}' must be true or false.")
            return values[0].lower() == "true"

    server = LimitedThreadingHTTPServer((settings.host, settings.port), Handler)
    if bool(tls_cert) != bool(tls_key):
        server.server_close()
        raise ValueError("Both TLS certificate and key paths must be configured together.")
    if tls_cert and tls_key:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certfile=tls_cert, keyfile=tls_key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
    return server

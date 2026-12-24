from __future__ import annotations

import http.client
import json
import logging
import re
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import Any

from .errors import ConflictError, ValidationError
from .storage import Store

LOG = logging.getLogger("vectordb.qdrant_import")
_QDRANT_COLLECTION_DISTANCES = {
    "Cosine": "Cosine",
    "Dot": "Dot",
    "Euclid": "Euclid",
}
_SIMPLE_FIELD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _request_json(
    base_url: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    api_key: str | None = None,
    timeout: int = 120,
) -> dict[str, Any]:
    data = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json"}
    if api_key:
        headers["api-key"] = api_key
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        base_url + path,
        data=data,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            result = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        detail = exc.read(64 * 1024).decode("utf-8", "replace")
        raise RuntimeError(f"Qdrant returned HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not connect to Qdrant at {base_url}: {exc.reason}") from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise RuntimeError("Qdrant returned an invalid JSON response.") from exc
    if not isinstance(result, dict):
        raise RuntimeError("Qdrant returned an unexpected response.")
    return result


def _upload_snapshot_multipart(
    base_url: str,
    path: str,
    snapshot_file: Path,
    api_key: str | None = None,
    timeout: int = 600,
) -> dict[str, Any]:
    parsed = urllib.parse.urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValidationError("Qdrant URL must use http:// or https:// and include a hostname.")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    prefix = parsed.path.rstrip("/")
    request_path = f"{prefix}{path}"

    boundary = f"----vectQdrantSnapshot{uuid.uuid4().hex}"
    safe_name = snapshot_file.name.replace('"', "")
    preamble = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="snapshot"; filename="{safe_name}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode("utf-8")
    epilogue = f"\r\n--{boundary}--\r\n".encode("utf-8")
    content_length = len(preamble) + snapshot_file.stat().st_size + len(epilogue)

    headers = {
        "Accept": "application/json",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Content-Length": str(content_length),
    }
    if api_key:
        headers["api-key"] = api_key

    if parsed.scheme == "https":
        connection: http.client.HTTPConnection = http.client.HTTPSConnection(
            parsed.hostname, port, timeout=timeout, context=ssl.create_default_context()
        )
    else:
        connection = http.client.HTTPConnection(parsed.hostname, port, timeout=timeout)

    try:
        connection.putrequest("POST", request_path)
        for key, value in headers.items():
            connection.putheader(key, value)
        connection.endheaders()
        connection.send(preamble)
        with snapshot_file.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                connection.send(chunk)
        connection.send(epilogue)
        response = connection.getresponse()
        raw = response.read(64 * 1024)
        if response.status >= 400:
            detail = raw.decode("utf-8", "replace")
            raise RuntimeError(f"Qdrant snapshot upload returned HTTP {response.status}: {detail}")
        try:
            result = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise RuntimeError("Qdrant returned an invalid JSON response during snapshot upload.") from exc
        if not isinstance(result, dict):
            raise RuntimeError("Qdrant returned an unexpected response during snapshot upload.")
        return result
    except (OSError, http.client.HTTPException) as exc:
        raise RuntimeError(f"Could not upload snapshot to Qdrant at {base_url}: {exc}") from exc
    finally:
        connection.close()


def _parse_vectors_config(vectors: Any) -> tuple[int, str]:
    if isinstance(vectors, dict) and "size" in vectors:
        config = vectors
    elif isinstance(vectors, dict) and len(vectors) == 1:
        config = next(iter(vectors.values()))
    else:
        raise ValidationError(
            "Only collections with a single dense vector are supported; "
            "named or multi-vector collections must be exported separately."
        )
    if not isinstance(config, dict):
        raise ValidationError("Qdrant snapshot did not provide a supported vector configuration.")
    dimension = config.get("size")
    distance = config.get("distance")
    if isinstance(dimension, bool) or not isinstance(dimension, int) or dimension < 1:
        raise ValidationError("Qdrant collection has an invalid vector dimension.")
    if distance not in _QDRANT_COLLECTION_DISTANCES:
        raise ValidationError(
            f"Qdrant distance '{distance}' is not supported; vect supports Cosine, Dot, and Euclid."
        )
    return dimension, _QDRANT_COLLECTION_DISTANCES[distance]


def _collection_vector_config(response: dict[str, Any]) -> tuple[int, str]:
    try:
        vectors = response["result"]["config"]["params"]["vectors"]
    except (KeyError, TypeError) as exc:
        raise ValidationError("Qdrant snapshot did not provide a supported vector configuration.") from exc
    return _parse_vectors_config(vectors)


def _point_for_vect(point: Any, dimension: int) -> dict[str, Any]:
    if not isinstance(point, dict) or "id" not in point or "vector" not in point:
        raise ValidationError("Qdrant returned a point without an ID or vector.")
    point_id = point["id"]
    if isinstance(point_id, bool) or not isinstance(point_id, (int, str)):
        raise ValidationError(
            f"Qdrant point ID '{point_id}' is not a supported integer or string ID."
        )
    vector = point["vector"]
    if isinstance(vector, dict):
        if len(vector) != 1:
            raise ValidationError(
                f"Qdrant point '{point_id}' has multiple named vectors; vect accepts one vector per point."
            )
        vector = next(iter(vector.values()))
    if not isinstance(vector, list) or len(vector) != dimension:
        actual = len(vector) if isinstance(vector, list) else "non-list"
        raise ValidationError(
            f"Qdrant point '{point_id}' has vector dimension {actual}; expected {dimension}."
        )
    payload = point.get("payload") or {}
    if not isinstance(payload, dict):
        raise ValidationError(f"Qdrant point '{point_id}' payload is not a JSON object.")
    return {"id": point_id, "vector": vector, "payload": payload}


def inspect_qdrant_snapshot(snapshot_path: str | Path) -> dict[str, Any]:
    source = Path(snapshot_path).expanduser().resolve()
    if not source.is_file():
        if source.is_dir():
            raise ValidationError(
                f"'{source}' is a directory. Pass the full .snapshot file path with --file."
            )
        raise ValidationError(f"Qdrant snapshot file '{source}' does not exist.")
    if source.suffix != ".snapshot":
        raise ValidationError("Qdrant import expects a file ending in .snapshot.")
    if zipfile.is_zipfile(source):
        raise ValidationError(
            f"'{source}' is a vect database snapshot, not a Qdrant snapshot. "
            "Use 'vectordb snapshot restore' instead."
        )

    try:
        with tarfile.open(source, "r:*") as archive:
            members = {member.name.lstrip("./"): member for member in archive.getmembers() if member.isfile()}
            if "config.json" not in members:
                raise ValidationError(
                    "Qdrant snapshot archive is missing config.json."
                )
            config_raw = archive.extractfile(members["config.json"])
            if config_raw is None:
                raise ValidationError("Could not read config.json from Qdrant snapshot.")
            config = json.loads(config_raw.read().decode("utf-8"))
            if not isinstance(config, dict):
                raise ValidationError("Qdrant snapshot config.json must be a JSON object.")

            vectors = config.get("params", {}).get("vectors")
            dimension, distance = _parse_vectors_config(vectors)

            version = None
            if "version.info" in members:
                version_raw = archive.extractfile(members["version.info"])
                if version_raw is not None:
                    version = version_raw.read(128).decode("utf-8", "replace").strip()

            payload_fields: list[str] = []
            if "payload_index.json" in members:
                idx_raw = archive.extractfile(members["payload_index.json"])
                if idx_raw is not None:
                    idx_data = json.loads(idx_raw.read().decode("utf-8"))
                    schema = idx_data.get("schema") if isinstance(idx_data, dict) else None
                    if isinstance(schema, dict):
                        payload_fields = [str(key) for key in schema.keys()]
    except (tarfile.TarError, json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
        if isinstance(exc, ValidationError):
            raise
        raise ValidationError(f"Qdrant snapshot archive '{source}' is invalid or unreadable.") from exc

    return {
        "snapshot": str(source),
        "size_bytes": source.stat().st_size,
        "format_version": version,
        "dimension": dimension,
        "distance": distance,
        "payload_fields": payload_fields,
    }


def _scroll_and_import(
    store: Store,
    base_url: str,
    qdrant_collection: str,
    vect_collection: str,
    dimension: int,
    distance: str,
    batch_size: int,
    payload_fields: list[str],
    api_key: str | None = None,
) -> tuple[int, list[str]]:
    quoted_qdrant = urllib.parse.quote(qdrant_collection, safe="")
    info = _request_json(base_url, "GET", f"/collections/{quoted_qdrant}", api_key=api_key)
    live_dim, live_dist = _collection_vector_config(info)
    if live_dim != dimension or live_dist != distance:
        dimension, distance = live_dim, live_dist
    if dimension > store.max_dimension:
        raise ValidationError(
            f"Qdrant snapshot dimension {dimension} exceeds vect's configured "
            f"maximum of {store.max_dimension}."
        )

    schema = info.get("result", {}).get("payload_schema")
    merged_fields = list(dict.fromkeys([
        *payload_fields,
        *(list(schema.keys()) if isinstance(schema, dict) else []),
    ]))

    store.create_collection(vect_collection, dimension, distance)
    imported = 0
    created_indexes: list[str] = []
    offset: Any = None
    try:
        while True:
            request_body: dict[str, Any] = {
                "limit": min(batch_size, 256),
                "with_payload": True,
                "with_vector": True,
            }
            if offset is not None:
                request_body["offset"] = offset
            page_response = _request_json(
                base_url,
                "POST",
                f"/collections/{quoted_qdrant}/points/scroll",
                request_body,
                api_key=api_key,
                timeout=600,
            )
            try:
                page = page_response["result"]
                raw_points = page["points"]
            except (KeyError, TypeError) as exc:
                raise RuntimeError(
                    "Qdrant returned an invalid scroll response."
                ) from exc
            if not raw_points:
                break
            points = [_point_for_vect(point, dimension) for point in raw_points]
            imported += store.upsert_points(vect_collection, points)
            print(f"Imported {imported} points.", file=sys.stderr)
            next_offset = page.get("next_page_offset")
            if next_offset is None:
                break
            if next_offset == offset:
                raise RuntimeError("Qdrant scroll pagination did not advance.")
            offset = next_offset

        for field in merged_fields:
            if _SIMPLE_FIELD_RE.fullmatch(field):
                store.create_payload_index(vect_collection, field)
                created_indexes.append(field)
            else:
                LOG.warning(
                    "Skipping Qdrant payload index '%s': vect only indexes simple field identifiers.",
                    field,
                )
    except Exception:
        store.delete_collection(vect_collection)
        raise

    return imported, created_indexes


def import_qdrant_snapshot(
    store: Store,
    snapshot_path: str,
    collection: str,
    image: str = "qdrant/qdrant:latest",
    batch_size: int = 128,
    *,
    qdrant_url: str | None = None,
    qdrant_api_key: str | None = None,
    dry_run: bool = False,
    optimize: bool = False,
) -> dict[str, Any]:
    store._validate_name(collection)
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
        raise ValidationError("Qdrant import batch size must be a positive integer.")

    metadata = inspect_qdrant_snapshot(snapshot_path)
    source = Path(metadata["snapshot"])
    dimension = metadata["dimension"]
    distance = metadata["distance"]
    payload_fields = metadata["payload_fields"]

    if dimension > store.max_dimension:
        raise ValidationError(
            f"Qdrant snapshot dimension {dimension} exceeds vect's configured "
            f"maximum of {store.max_dimension}."
        )
    if any(item["name"] == collection for item in store.list_collections()):
        raise ConflictError(
            f"Collection '{collection}' already exists; choose a new destination collection name."
        )

    if dry_run:
        return {
            "dry_run": True,
            "collection": collection,
            **metadata,
        }

    if qdrant_url:
        base_url = qdrant_url.strip().rstrip("/")
        temp_collection = f"vect_import_{uuid.uuid4().hex[:12]}"
        quoted_temp = urllib.parse.quote(temp_collection, safe="")
        _upload_snapshot_multipart(
            base_url,
            f"/collections/{quoted_temp}/snapshots/upload?wait=true",
            source,
            api_key=qdrant_api_key,
            timeout=600,
        )
        try:
            imported, created_indexes = _scroll_and_import(
                store,
                base_url,
                temp_collection,
                collection,
                dimension,
                distance,
                batch_size,
                payload_fields,
                api_key=qdrant_api_key,
            )
        finally:
            try:
                _request_json(
                    base_url,
                    "DELETE",
                    f"/collections/{quoted_temp}",
                    api_key=qdrant_api_key,
                    timeout=60,
                )
            except Exception as exc:
                LOG.warning(
                    "Could not delete temporary Qdrant collection '%s' at %s: %s",
                    temp_collection,
                    base_url,
                    exc,
                )
        result: dict[str, Any] = {
            "imported": imported,
            "collection": collection,
            "dimension": dimension,
            "distance": distance,
            "payload_indexes": created_indexes,
            "snapshot": str(source),
            "qdrant_url": base_url,
        }
        if optimize:
            result["optimize"] = store.optimize_indexes()
        return result

    if not image or any(char.isspace() for char in image):
        raise ValidationError("Qdrant Docker image must be a non-empty image reference.")
    docker = shutil.which("docker")
    if docker is None:
        raise ValidationError(
            "Docker is required to read a Qdrant snapshot locally, or pass --qdrant-url "
            "to recover through an already-running Qdrant instance."
        )

    container_name = f"vect-qdrant-import-{uuid.uuid4().hex[:12]}"
    failed = True
    with tempfile.TemporaryDirectory(prefix="vect-qdrant-import-") as temporary_dir:
        root = Path(temporary_dir)
        qdrant_storage = root / "storage"
        qdrant_storage.mkdir(mode=0o700)
        try:
            started = subprocess.run(
                [
                    docker,
                    "run",
                    "--detach",
                    "--name",
                    container_name,
                    "--publish",
                    "127.0.0.1::6333",
                    "--mount",
                    f"type=bind,source={qdrant_storage},target=/qdrant/storage",
                    "--mount",
                    f"type=bind,source={source},target=/qdrant/snapshots/input.snapshot,readonly",
                    image,
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=900,
            )
            if started.returncode:
                details = started.stderr.strip() or started.stdout.strip()
                raise RuntimeError(f"Could not start temporary Qdrant container: {details}")

            published = subprocess.run(
                [docker, "port", container_name, "6333/tcp"],
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            if published.returncode:
                raise RuntimeError(
                    f"Could not determine temporary Qdrant port: {published.stderr.strip()}"
                )
            address = published.stdout.strip().splitlines()[0].strip()
            try:
                host, port_text = address.rsplit(":", 1)
                port = int(port_text)
            except (ValueError, IndexError) as exc:
                raise RuntimeError(
                    f"Docker returned an invalid temporary Qdrant address: '{address}'."
                ) from exc
            if host not in {"127.0.0.1", "localhost"} or not 1 <= port <= 65535:
                raise RuntimeError(
                    f"Temporary Qdrant was not bound to loopback: '{address}'."
                )
            base_url = f"http://127.0.0.1:{port}"

            ready = False
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                probe = subprocess.run(
                    [docker, "inspect", "--format", "{{.State.Running}}", container_name],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                if probe.returncode or probe.stdout.strip() != "true":
                    details = probe.stderr.strip() or probe.stdout.strip()
                    raise RuntimeError(
                        f"Temporary Qdrant container stopped during startup: {details}"
                    )
                try:
                    with urllib.request.urlopen(base_url + "/readyz", timeout=3):
                        ready = True
                        break
                except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError):
                    time.sleep(1)
            if not ready:
                raise RuntimeError("Temporary Qdrant did not become ready within 120 seconds.")

            quoted_collection = urllib.parse.quote(collection, safe="")
            _request_json(
                base_url,
                "PUT",
                f"/collections/{quoted_collection}/snapshots/recover?wait=true",
                {"location": "file:///qdrant/snapshots/input.snapshot"},
                timeout=600,
            )
            imported, created_indexes = _scroll_and_import(
                store,
                base_url,
                collection,
                collection,
                dimension,
                distance,
                batch_size,
                payload_fields,
            )
            failed = False
            result = {
                "imported": imported,
                "collection": collection,
                "dimension": dimension,
                "distance": distance,
                "payload_indexes": created_indexes,
                "snapshot": str(source),
                "qdrant_image": image,
            }
            if optimize:
                result["optimize"] = store.optimize_indexes()
            return result
        finally:
            removed = subprocess.run(
                [docker, "rm", "--force", container_name],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if removed.returncode and not failed:
                raise RuntimeError(
                    f"Import finished, but temporary Qdrant cleanup failed: {removed.stderr.strip()}"
                )
            if removed.returncode and failed:
                LOG.error(
                    "Could not remove temporary Qdrant container '%s': %s",
                    container_name,
                    removed.stderr.strip(),
                )

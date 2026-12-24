# vect

`vect` is a lightweight, self-hosted vector database for applications that need local control over vector storage and retrieval. It exposes a versioned HTTP API and a CLI, stores vectors and JSON payloads in SQLite, and uses HNSW approximate-nearest-neighbor indexes for CPU-based search. Embeddings are supplied by client applications; vect does not download or run models.

The project targets modest Linux hosts, including older virtual CPUs and CPU-only deployments. HNSW indexing runs with one numerical-library thread; SQLite remains the source of truth, and recent writes are searched exactly until the background optimizer incorporates them.

## Features

- Collection and point management with configurable vector dimensions
- Cosine, dot-product, and Euclidean distance
- HNSW approximate vector search with exact rescoring and equality payload filters
- HTTP API and CLI backed by the same service operations
- API keys with admin, read-write, and read-only roles
- Collection aliases, payload indexes, tombstone deletion, and maintenance commands
- Online SQLite backups, verified `.snapshot` archives, and staged restore with rollback
- TOML, environment-variable, and CLI configuration
- Configurable request, batch, dimension, search, cache, and snapshot limits
- Background and on-demand HNSW optimization with index status reporting
- SQLite WAL persistence and health/readiness endpoints

## Project status

This is an early, single-node implementation inspired by vector databases such as Qdrant; it is not wire-compatible with Qdrant. Advanced filter operators, quantization, distributed replication, multi-vector collections, and user accounts are not implemented. See [Data model and search](docs/data-model.md) for current behavior and limitations.

## Requirements

- Python 3.11 or newer
- Linux x86_64 is the primary target
- Runtime packages: `numpy` and `hnswlib` (installed by `requirements.txt`)

`requirements.txt` installs this checkout in editable mode and resolves the runtime dependencies declared in `pyproject.toml`. For a non-editable deployment install, use `python -m pip install .`.

## Install and run

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
vectordb serve
```

The default listener is `127.0.0.1:7412`. This port is specific to `vect` and does not use Qdrant's default port. On first startup, the service generates an admin API key and prints it once to standard error. Save it securely.

For production, configure a protected bootstrap secret or retrieve the generated key from the service startup output. Use TLS directly or place the service behind an HTTPS reverse proxy before allowing remote access.

## Quick example

Set the admin key captured at first startup:

```sh
export VECTORD_API_KEY='your-admin-key'
```

Create a collection, insert a point, and search:

```sh
vectordb --url http://127.0.0.1:7412 --api-key "$VECTORD_API_KEY" \
  collection create articles --dimension 3 --distance Cosine

vectordb --url http://127.0.0.1:7412 --api-key "$VECTORD_API_KEY" \
  points upsert articles \
  --points '[{"id":1,"vector":[0.1,0.2,0.3],"payload":{"lang":"en"}}]'

vectordb --url http://127.0.0.1:7412 --api-key "$VECTORD_API_KEY" \
  points search articles --vector '[0.1,0.2,0.3]' --limit 5 --with-payload
```

The HTTP API is available under `/api/v1`. `/healthz` and `/readyz` provide unauthenticated liveness and readiness checks.

## Documentation

The full operator and developer manual is in [`docs/`](docs/README.md):

- [Installation and first run](docs/installation.md)
- [Quickstart](docs/quickstart.md)
- [Configuration reference](docs/configuration.md)
- [Security guide](docs/security.md)
- [HTTP API reference](docs/api-reference.md)
- [CLI reference](docs/cli-reference.md)
- [Data model and search](docs/data-model.md)
- [Operations and recovery](docs/operations.md)
- [Legacy data migration](docs/migration.md)
- [Troubleshooting](docs/troubleshooting.md)

The example TOML file is [`config/vectordb.example.toml`](config/vectordb.example.toml). A least-privilege `systemd` unit is available at [`deploy/vectordb.service`](deploy/vectordb.service).

## Legacy prototype

The new service does not import or execute `basic.py`. If you have data created by the old prototype, the importer reads its `points.db` SQLite file directly; the old Python file is not required. See [Legacy data migration](docs/migration.md).

## Tests

```sh
PYTHONPATH=src python -m unittest discover -s tests -v
```

# vect Documentation

This documentation is the operator and developer manual for vect. It describes the implemented v0.1 service, not full Qdrant compatibility.

## Documentation map

| Guide | Audience | Covers |
| --- | --- | --- |
| [Installation and first run](installation.md) | Operators | Python support, install, bootstrap admin key, start/stop |
| [Quickstart](quickstart.md) | Application developers | Create a collection, write points, search, filters |
| [Configuration reference](configuration.md) | Operators | TOML, environment, CLI precedence, limits, TLS |
| [Security guide](security.md) | Security and platform teams | API keys, roles, HTTPS, secrets, data permissions |
| [HTTP API reference](api-reference.md) | API developers | Routes, request/response shapes, status codes |
| [CLI reference](cli-reference.md) | Operators and developers | Commands, flags, scripts, examples |
| [Data model and search](data-model.md) | Application developers | IDs, dimensions, metrics, filters, tombstones, limits |
| [Operations and recovery](operations.md) | Operators / SRE | WAL, snapshots, restore, systemd, health probes |
| [Legacy migration](migration.md) | Existing prototype users | `points.db` import and smoke-test workflow |
| [Troubleshooting](troubleshooting.md) | Operators and developers | Common failures and diagnostic steps |

## Product boundary

vect stores vectors and JSON payloads supplied by clients. It has no embedding model downloader, inference runtime, or model-management feature. SQLite in WAL mode is the source of truth; HNSW provides approximate search over optimized data, with exact search for new appendable points and filtered searches.

The application targets CPU-only Linux systems, including older one-vCPU virtual machines. It uses NumPy and hnswlib with numerical-library and HNSW operations limited to one thread; it does not require FAISS, GPU libraries, or CPU-specific vector instructions.

The service provides a Qdrant-inspired set of collection, point, search, token, alias, and snapshot operations. It is not wire-compatible with Qdrant. Advanced filter operators, quantization, named/multi-vectors, distributed replication, and a user-account system are not implemented in this release.

## Versioning and support expectations

- Python 3.11 or newer is required.
- The HTTP API is versioned under `/api/v1`.
- API and CLI error messages are English and use structured error responses where applicable.
- Resource defaults are conservative and configurable; raising limits increases memory, disk, or CPU requirements.
- Back up the data directory before upgrades or restore operations.

## Start here

For a new local installation follow [installation.md](installation.md), then complete [quickstart.md](quickstart.md). Before exposing a service to a network, review [security.md](security.md) and [operations.md](operations.md).

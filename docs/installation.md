# Installation and First Run

## Requirements

- Linux x86_64 is the primary target.
- Python 3.11 or newer.
- One or more CPU cores; the reference deployment is one vCPU.
- Disk space for the SQLite database, WAL, temporary restore files, and snapshots.
- Runtime packages `numpy` and `hnswlib`, installed from `pyproject.toml`.

The numerical and HNSW operations are configured for one thread. The implementation does not require FAISS, a GPU, or CPU-specific vector instructions. Verify that wheels or source builds are available for the target Python and operating system; see [data-model.md](data-model.md) for search behavior.

## Install from a source checkout

Use an isolated virtual environment rather than installing into a distribution-managed Python:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

For a non-editable install use `python -m pip install .`. No model or vector data is downloaded during installation.

## First local start

Bind to loopback for local development:

```sh
vectordb serve --host 127.0.0.1 --port 7412 --data-dir ./data --snapshot-dir ./snapshots
```

On first startup the service creates a random admin API key and writes it once to standard error. Capture it from the terminal or service journal and store it in a secrets manager. The database stores a SHA-256 hash, not the clear-text key. The server will not display the key again.

Alternatively, create the initial key before first startup:

```sh
export VECTORD_BOOTSTRAP_TOKEN='replace-with-a-random-secret-at-least-32-characters'
vectordb serve
```

Configured bootstrap keys shorter than 32 characters are rejected. Do not place a production secret directly in shell history or a process argument; use a protected environment file or secret manager.

## Verify the service

The liveness endpoint does not require a key:

```sh
curl --fail http://127.0.0.1:7412/healthz
curl --fail http://127.0.0.1:7412/readyz
```

`/healthz` confirms that the HTTP process responds. `/readyz` checks that the SQLite store can be accessed. These endpoints intentionally reveal only a minimal status.

All `/api/v1/*` data and administration routes require an API key. See [security.md](security.md).

## Running in production

Do not bind plain HTTP to an untrusted interface. Choose one of:

1. Enable built-in TLS with `--tls-cert /path/to/cert.pem --tls-key /path/to/key.pem`.
2. Bind VectorDB to a private interface or loopback and terminate TLS at a trusted reverse proxy.

The service defaults to `127.0.0.1:7412`. Change the host only when network policy, firewall rules, and TLS are configured. For a managed Linux service, review the least-privilege example in [operations.md](operations.md) and [`../deploy/vectordb.service`](../deploy/vectordb.service).

## Stop and restart

For foreground development, use Ctrl+C. The server closes its listening socket on shutdown. SQLite uses WAL and recovers committed transactions on restart. Do not copy only the main database file while the service is running; use the online snapshot operation described in [operations.md](operations.md).

## Installation validation

Run the test suite from the source checkout:

```sh
PYTHONPATH=src python -m unittest discover -s tests -v
```

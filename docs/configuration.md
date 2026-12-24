# Configuration Reference

## Precedence

For server settings, the effective value is selected in this order:

1. Application defaults
2. TOML file (`--config`)
3. Environment variable (`VECTORD_<SETTING>`)
4. CLI flag supplied to `serve`

The rightmost supplied value wins. CLI client options `--url` and `--api-key` are separate from server settings. A complete sample is available in [`../config/vectordb.example.toml`](../config/vectordb.example.toml).

## Server options

| Setting | Default | Description |
| --- | ---: | --- |
| `host` | `127.0.0.1` | Listen address. Loopback is the safe local default. |
| `port` | `7412` | TCP listen port. This deliberately differs from Qdrant's default port. |
| `data_dir` | `./data` | Directory containing `vectordb.sqlite3` and temporary restore staging files. |
| `snapshot_dir` | `./snapshots` | Directory for `.snapshot` archives. |
| `wal_autocheckpoint_frames` | `1000` | SQLite WAL auto-checkpoint threshold, in frames, per connection. |
| `bootstrap_token` | empty | Optional first admin key; must be at least 32 characters. Prefer environment injection. |
| `log_level` | `INFO` | One of `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`. |

TOML:

```toml
[server]
host = "127.0.0.1"
port = 7412

[storage]
data_dir = "./data"
snapshot_dir = "./snapshots"
wal_autocheckpoint_frames = 1000

[auth]
bootstrap_token = ""

[logging]
log_level = "INFO"
```

## Resource ceilings

| Setting | Default | Description |
| --- | ---: | --- |
| `max_request_bytes` | `2097152` | Maximum JSON request body, 2 MiB. |
| `max_snapshot_bytes` | `536870912` | Maximum uploaded/downloaded snapshot size, 512 MiB. |
| `max_batch_size` | `256` | Maximum points/IDs in one write batch and maximum point-list page. |
| `max_dimension` | `8192` | Maximum dimensions for any collection vector. |
| `max_top_k` | `1000` | Maximum search `limit`. |
| `max_ef` | `256` | Maximum accepted HNSW search `ef`. |
| `hnsw_m` | `16` | HNSW graph connectivity parameter; valid from 2 through 128. |
| `hnsw_ef_construction` | `100` | HNSW construction search width. Higher values use more optimization CPU and memory. |
| `hnsw_ef_search` | `64` | Default HNSW search width when `ef` is omitted by the caller. |
| `optimizer_interval_seconds` | `60` | Background optimizer check interval. |
| `optimizer_min_new` | `5000` | Minimum new live points before an existing index is rebuilt. |
| `optimizer_max_dead_ratio` | `0.2` | Rebuild when deleted indexed points exceed this fraction. |
| `optimizer_batch_size` | `256` | Vectors read per optimizer batch. |
| `cache_capacity` | `0` | Maximum serialized cache-result bytes. Zero disables caching. |
| `cache_ttl_seconds` | `60` | Cache entry time-to-live. |

Use TOML tables:

```toml
[limits]
max_request_bytes = 2097152
max_snapshot_bytes = 536870912
max_batch_size = 256
max_dimension = 8192
max_top_k = 1000
max_ef = 256

[hnsw]
m = 16
ef_construction = 100
ef_search = 64

[optimizer]
interval_seconds = 60
min_new = 5000
max_dead_ratio = 0.2
batch_size = 256

[cache]
cache_capacity = 0
cache_ttl_seconds = 60
```

Limits must be positive integers, except `cache_capacity` may be zero. Raising limits is an operator decision: it can increase memory use, CPU time, or disk consumption.

## Environment variables

Every setting has a `VECTORD_`-prefixed form:

| Setting | Environment variable |
| --- | --- |
| `host`, `port` | `VECTORD_HOST`, `VECTORD_PORT` |
| `data_dir`, `snapshot_dir` | `VECTORD_DATA_DIR`, `VECTORD_SNAPSHOT_DIR` |
| `wal_autocheckpoint_frames` | `VECTORD_WAL_AUTOCHECKPOINT_FRAMES` |
| `bootstrap_token` | `VECTORD_BOOTSTRAP_TOKEN` |
| Request/snapshot/batch/dimension/search ceilings | `VECTORD_MAX_REQUEST_BYTES`, `VECTORD_MAX_SNAPSHOT_BYTES`, `VECTORD_MAX_BATCH_SIZE`, `VECTORD_MAX_DIMENSION`, `VECTORD_MAX_TOP_K`, `VECTORD_MAX_EF` |
| HNSW and optimizer | `VECTORD_HNSW_M`, `VECTORD_HNSW_EF_CONSTRUCTION`, `VECTORD_HNSW_EF_SEARCH`, `VECTORD_OPTIMIZER_INTERVAL_SECONDS`, `VECTORD_OPTIMIZER_MIN_NEW`, `VECTORD_OPTIMIZER_MAX_DEAD_RATIO`, `VECTORD_OPTIMIZER_BATCH_SIZE` |
| Cache | `VECTORD_CACHE_CAPACITY`, `VECTORD_CACHE_TTL_SECONDS` |
| Logging | `VECTORD_LOG_LEVEL` |

The CLI also accepts `--host`, `--port`, `--data-dir`, `--snapshot-dir`, `--wal-autocheckpoint-frames`, all resource-limit, HNSW, optimizer, and cache options, `--bootstrap-token`, and `--log-level` after the `serve` subcommand. Avoid putting secrets in process arguments; prefer a protected environment file.

## CPU and concurrency

Before numerical libraries initialize, the application sets `OMP_NUM_THREADS`, `OPENBLAS_NUM_THREADS`, `MKL_NUM_THREADS`, `FAISS_NUM_THREADS`, and `HNSWLIB_NUM_THREADS` to `1`; HNSW build and query calls also explicitly request one thread. HTTP request handling is bounded to four worker threads; SQLite writes are serialized within one process.

These settings favor predictable load on a one-vCPU machine. Increasing API worker count is not exposed as a configuration option in this version.

## TLS and proxy settings

Direct TLS is enabled only when both server flags are provided:

```sh
vectordb serve --tls-cert /etc/vectordb/tls/fullchain.pem --tls-key /etc/vectordb/tls/private.key
```

Alternatively, bind to `127.0.0.1` or a private interface and terminate TLS at a reverse proxy. Ensure the proxy forwards `api-key` or `Authorization` headers, limits request sizes consistently, and does not expose the backend listener.

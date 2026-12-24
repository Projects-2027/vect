# Data Model and Search

## Collections

A collection is a named group of points with one vector dimension and one distance metric. Collection names start with an alphanumeric character and may contain letters, digits, `.`, `_`, and `-`; maximum name length is 128 characters.

The dimension is fixed when created. The default maximum is 8192 and can be lowered or raised with `max_dimension`. Changing dimension requires creating a new collection and re-inserting vectors; there is no in-place dimension migration.

Metrics:

| Metric | Ranking | Score semantics |
| --- | --- | --- |
| `Cosine` | Highest first | Cosine similarity in `[-1,1]`; zero vectors score `0`. |
| `Dot` | Highest first | Dot product. |
| `Euclid` | Lowest first | Euclidean distance. |

Vectors are persisted as little-endian float32 values. Input values must be finite and representable as float32. Values are not normalized on write; cosine normalization is performed during scoring.

## Point identifiers

IDs are integers or strings. Boolean IDs are rejected. Integer `42` and string `"42"` are distinct. IDs are unique among live points inside a collection. Upserting an existing ID replaces its vector and payload by tombstoning the prior row and appending a new sequence; this keeps existing HNSW labels immutable and lets SQLite remain authoritative.

## Payloads and filters

Payloads are JSON objects stored with the vector. A missing payload becomes `{}`. Filters currently implement exact equality only:

```json
{"tenant":"blue"}
```

or:

```json
{"must":[{"key":"tenant","match":{"value":"blue"}}]}
```

All predicates are combined with AND. Dot-separated keys traverse nested JSON objects. Arrays, range queries, `should`, `must_not`, geo filters, and full-text search are not implemented.

The payload index endpoint creates a SQLite JSON expression index for a single top-level field. It is persisted, but the current Python payload-filter path does not use it to accelerate filtering.

## HNSW search

The optimizer builds a persistent hnswlib index for each collection. Unfiltered searches retrieve HNSW candidates, add live points written after the index watermark, and rescore candidates against their original float32 vectors in SQLite. This preserves the public score semantics while allowing approximate candidate selection. `ef` controls HNSW search effort and recall/latency trade-offs.

Filtered searches use an exact scan so the current equality filters remain correct without HNSW filter integration. Collections without an index also use exact search until they have been optimized. The optimizer runs in the background while the service is running; use `vectordb index optimize` or the admin maintenance endpoint to request it immediately. `vectordb index status` reports indexed and pending points.

The database and WAL are the source of truth. HNSW files live under `data_dir/indexes`; startup loads a compatible index, and restore discards external indexes so search uses exact SQLite results until the optimizer rebuilds them. Atomic file replacement and metadata validation make incomplete index publication detectable; an index load failure is logged and falls back to exact search.

HNSW and numerical-library work is limited to one thread. HNSW indexing uses configurable `m`, `ef_construction`, and `ef_search`; `max_ef` caps API/client requests. Tune these limits with the target VPS's memory and workload in mind. Search is approximate and is not intended to provide Qdrant protocol compatibility or distributed-scale throughput.

Search results omit payloads and vectors by default. Set `with_payload: true` and/or `with_vector: true` only when needed to limit response size.

## Tombstones and compaction

Point deletion changes a `deleted` flag in SQLite. Deleted rows disappear immediately from get/list/count/search, including HNSW results. Upserting the same ID appends a live row while preserving the previous tombstone. Admins can compact tombstones through the CLI or maintenance API to reclaim database space. The optimizer rebuilds the HNSW index when the configured deleted-entry fraction is exceeded.

Compaction does not affect the logical index state; stale labels are ignored by SQLite until the optimizer rebuilds the index.

## Aliases

Aliases map alternate names to a collection. They do not duplicate data. Renaming a collection updates its database foreign-key references; aliases remain attached to the renamed collection. Deleting a collection also deletes aliases targeting it.

## Storage schema overview

The SQLite database contains:

- `collections`: name, dimension, distance, creation timestamp.
- `points`: monotonically assigned sequence, collection name, typed ID encoding, vector BLOB, payload JSON, tombstone flag.
- `api_tokens`: token SHA-256 hash, display name, role, creation timestamp.
- `collection_aliases`: alias and target collection.

SQLite WAL mode is used. Vector data and payloads are persisted locally; there is no remote storage or telemetry behavior.

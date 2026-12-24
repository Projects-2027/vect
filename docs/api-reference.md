# HTTP API Reference

## Conventions

- Base path: `/api/v1`
- Default listener: `http://127.0.0.1:7412`
- Content type for JSON requests/responses: `application/json`
- Authentication: `api-key: <key>` or `Authorization: Bearer <key>`
- IDs in the point URL are parsed as JSON numbers/strings when possible. Percent-encode string IDs; JSON-quote numeric-looking string IDs.
- JSON request bodies are capped by `max_request_bytes`; snapshot upload bodies use `max_snapshot_bytes`.

`/healthz` and `/readyz` are unauthenticated. Every API route below requires a key, with admin-only operations noted.

## Error response

Errors use:

```json
{
  "error": {
    "code": "invalid_request",
    "message": "Point vector must contain exactly 3 values."
  }
}
```

| HTTP status | Meaning |
| ---: | --- |
| `400` | Invalid JSON, dimensions, filters, IDs, options, or configuration value |
| `401` | Missing or invalid API key |
| `403` | Key role does not permit the operation |
| `404` | Unknown endpoint, collection, point, alias, token, or snapshot |
| `409` | Name conflict or unsafe database replacement condition |
| `413` | Request, batch, or snapshot exceeds configured size |
| `503` | Readiness/storage unavailable |
| `500` | Unexpected server failure; the server logs the exception and returns a generic message |

## Health

### `GET /healthz`

Returns `200 {"status":"ok"}` when the HTTP process responds. It does not prove that the database is ready.

### `GET /readyz`

Returns `200 {"status":"ready"}` when the storage connection is accessible; returns `503` on storage failure.

## Collections

### `GET /api/v1/collections`

Returns `{"collections":[...]}`. Each item includes its name, vector size/distance, live point count, and creation timestamp.

### `PUT /api/v1/collections/{name}`

Create a collection. `dimension` is required; `distance` defaults to `Cosine`.

```json
{"dimension":768,"distance":"Cosine"}
```

Qdrant-style vector configuration is also accepted:

```json
{"vectors":{"size":768,"distance":"Dot"}}
```

Supported distances: `Cosine`, `Dot`, `Euclid`. Names must start with an alphanumeric character and may contain alphanumerics, period, underscore, and hyphen. Dimensions are capped by `max_dimension`.

Returns `201` with collection metadata. Duplicate names return `409`.

### `GET /api/v1/collections/{name}`

Returns collection metadata. Aliases may be used in place of collection names.

### `DELETE /api/v1/collections/{name}`

Deletes the collection, its points, and aliases. Returns `{"deleted":"name"}`.

### `POST /api/v1/collections/{name}/rename`

Body: `{"new_name":"archive-2026"}`. Collection identity and associated points/aliases are updated transactionally. Returns updated metadata.

### Payload index

`POST /api/v1/collections/{name}/index`

Body: `{"field":"lang"}`. The field must be a simple identifier. This creates a SQLite JSON expression index. Exact search filtering currently scans candidate payloads and does not use this index to accelerate search.

## Aliases

### `GET /api/v1/aliases`

Returns `{"aliases":[{"alias":"active","collection_name":"documents"}]}`.

### `POST /api/v1/aliases`

Body: `{"alias":"active","collection_name":"documents"}`. Returns `201`. Collection and alias names cannot conflict.

### `DELETE /api/v1/aliases/{alias}`

Deletes an alias without deleting the target collection.

## Points

### `PUT /api/v1/collections/{name}/points`

Upserts a batch:

```json
{
  "points": [
    {"id":101,"vector":[0.1,0.2,0.3],"payload":{"lang":"en"}},
    {"id":"item-b","vector":[0.4,0.5,0.6]}
  ]
}
```

Each point needs an integer/string `id` and exactly `dimension` finite float32-compatible vector values. `payload` is optional and must be a JSON object. The batch limit is `max_batch_size`. Returns `{"upserted":2}`.

### `POST /api/v1/collections/{name}/points/search`

Body:

```json
{
  "vector":[0.1,0.2,0.3],
  "limit":10,
  "filter":{"lang":"en"},
  "with_payload":true,
  "with_vector":false,
  "ef":64
}
```

`vector` is required. `limit` defaults to `10` and must be from `1` through `max_top_k`. `ef` defaults to the lesser of `64` and `max_ef`, and controls HNSW search effort. `with_payload` and `with_vector` default to false. Unfiltered searches use HNSW candidates plus exact rescoring; filtered searches are exact.

Returns `{"result":[{"id":101,"score":1.0,"payload":{"lang":"en"}}]}`. Cosine and Dot scores sort descending; Euclidean distance sorts ascending. This endpoint is authorized for `readonly` keys.

Filters may be a simple equality map:

```json
{"lang":"en"}
```

Or a `must` list:

```json
{"must":[{"key":"lang","match":{"value":"en"}}]}
```

All conditions are ANDed. Nested payload paths use dot-separated keys. Other operators are not implemented.

### `GET /api/v1/collections/{name}/points/{id}`

Returns one live point with payload and vector. Query `?with_vector=false` omits the vector.

### `GET /api/v1/collections/{name}/points?limit=100&offset=0`

Returns an ordered page of live points. `limit` is capped by `max_batch_size`.

### `GET /api/v1/collections/{name}/points/count`

Returns `{"count":N}` for non-deleted points.

### `POST /api/v1/collections/{name}/points/delete`

Body: `{"points":[101,"item-b"]}`. Deletion marks points as tombstones; they are excluded from reads/search immediately. Returns the number changed to deleted.

## API tokens (admin only)

### `GET /api/v1/tokens`

Lists token metadata and IDs. Clear-text keys are never listed.

### `POST /api/v1/tokens`

Body: `{"name":"search-client","role":"readonly"}`. Roles: `admin`, `readwrite`, `readonly`. Returns `201` and the generated token once.

### `DELETE /api/v1/tokens/{id}`

Revokes the token identified by its hash ID.

## Snapshots (admin only)

### `GET /api/v1/snapshots`

Lists `.snapshot` file names and sizes.

### `POST /api/v1/snapshots`

Body may be `{}` or `{"name":"before-upgrade.snapshot"}`. Creates a full online backup, packages the SQLite database with a SHA-256 manifest, and returns metadata.

### `GET /api/v1/snapshots/{name}`

Downloads the archive as `application/octet-stream`.

### `POST /api/v1/snapshots/restore`

Upload the raw `.snapshot` bytes with `Content-Type: application/octet-stream` and a `Content-Length`. The archive is streamed to staging, verified, and atomically activated. This replaces the entire database and token set.

## Maintenance (admin only)

### `POST /api/v1/maintenance/checkpoint`

Body: `{"mode":"PASSIVE"}`. Allowed modes are `PASSIVE`, `FULL`, `RESTART`, and `TRUNCATE`. Returns `busy`, `log_frames`, and `checkpointed_frames`.

### `POST /api/v1/maintenance/compact`

Body: `{}`. Physically removes tombstoned point rows. Returns `{"tombstones_removed":N}`.

### `GET /api/v1/maintenance/indexes`

Returns per-collection HNSW status, including whether an index is loaded, indexed vector count, pending vector count, tombstones in the index, and its sequence watermark.

### `POST /api/v1/maintenance/optimize`

Body: `{}`. Runs the HNSW optimizer for all collections and returns the optimized and skipped collection names. Large collections may take time to rebuild.

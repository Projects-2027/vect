# Troubleshooting

## `Address already in use`

Another process is listening on the configured host/port. Check the process and either stop it or choose another `port`/`--port`. The default VectorDB port is `7412`, not Qdrant's `6333`.

## `401 Unauthorized`

Provide a valid key in `api-key` or Bearer authorization. A newly generated key is printed only once during first startup. If it is lost, use another admin key to create a replacement; if no admin key remains, restore a protected database/snapshot containing one or perform a controlled offline recovery. Do not expect token hashes to reveal the clear-text key.

## `403 Forbidden`

The key is valid but its role is insufficient. `readonly` can read/search; `readwrite` can modify collections and points; only `admin` can manage tokens, snapshots, and maintenance operations.

## `Collection ... was not found`

Check spelling and case, then use `collection list`. Aliases may point to a different target; use `alias list`.

## Vector dimension errors

The submitted vector length must exactly equal the collection's configured size. Inspect it with `collection get`. The legacy importer requires an explicit `--dimension`; the dimension must match every BLOB's byte length divided by four.

## `413 Request body exceeds ...`

Reduce the JSON body or split writes into smaller batches. Check `max_request_bytes`, `max_batch_size`, or `max_snapshot_bytes` in effective server configuration. Changing a client-side value does not change the server's ceiling.

## Search is slow

Check `index status` to see whether a collection has been indexed and how many points are pending. New collections use exact search until they are optimized; run `index optimize` or wait for the background optimizer. A higher `ef` can improve recall at additional CPU cost. Equality-filter searches intentionally remain exact.

If logs report that an HNSW index could not be loaded, the service uses exact search for that collection until its index can be rebuilt. Check free disk space, data-directory permissions, and installed `hnswlib`/NumPy versions, then run `index optimize`.

## `/healthz` works but `/readyz` fails

The HTTP process is alive but storage could not be accessed. Check service logs, filesystem permissions, data directory availability, and disk space. Do not delete the database or WAL files as a troubleshooting shortcut.

## Snapshot restore fails integrity/hash validation

The archive may be incomplete, altered, unsupported, or truncated. Re-download it and verify transfer integrity. The active database is not replaced until archive checks pass. Keep the original snapshot and inspect service logs.

## Snapshot restore succeeds but the old key returns 401

Restore replaces the whole database, including its token table. Use an admin key that existed when the restored snapshot was created. Snapshot creation records token hashes, not recoverable clear-text secrets.

## `sqlite3.OperationalError: database is locked` or checkpoint busy

The service serializes its own DB work, but external processes can still lock the SQLite file. Stop external writers/readers and retry. A nonzero checkpoint `busy` value indicates outstanding readers; do not delete `-wal` or `-shm` files manually while the service is running.

## CLI cannot connect

Verify the URL, listener host/port, TLS scheme, firewall, and service status. If TLS is enabled, use `https://`; do not turn off certificate verification to hide certificate problems.

## Collecting diagnostics

Capture the exact command without its API key, timestamp, HTTP status/error JSON, service logs around the request, effective non-secret configuration, and whether the issue reproduces after restart. Never include API keys, full payloads, or sensitive vectors in a support report.

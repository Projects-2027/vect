# CLI Reference

## Global options

```text
vectordb [--config FILE] [--url URL] [--api-key KEY] COMMAND
```

- `--config`: load a TOML file for server/client defaults.
- `--url`: API base URL. Defaults to `http://<configured host>:<configured port>`.
- `--api-key`: API key. Prefer `VECTORD_API_KEY` in scripts so it is not exposed in process listings.

The CLI communicates through the HTTP API; it does not bypass authentication or validation.

## Server

```text
vectordb [--config FILE] serve [SERVER OPTIONS]
```

Options after `serve`: `--host`, `--port`, `--data-dir`, `--snapshot-dir`, `--wal-autocheckpoint-frames`, request and search limits, `--hnsw-m`, `--hnsw-ef-construction`, `--hnsw-ef-search`, optimizer options, cache options, `--bootstrap-token`, `--log-level`, `--tls-cert`, and `--tls-key`.

Example:

```sh
vectordb --config /etc/vectordb/config.toml serve --host 127.0.0.1 --port 7412
```

## Collections

```text
vectordb collection create NAME --dimension N [--distance Cosine|Dot|Euclid]
vectordb collection list
vectordb collection get NAME
vectordb collection rename NAME NEW_NAME
vectordb collection delete NAME
```

Create example:

```sh
vectordb --api-key "$VECTORD_API_KEY" collection create embeddings --dimension 1536 --distance Cosine
```

## Aliases

```text
vectordb alias create ALIAS COLLECTION
vectordb alias list
vectordb alias delete ALIAS
```

Aliases are alternate names for a collection, not independent collections.

## Points

```text
vectordb points upsert COLLECTION --points JSON_OR_@FILE
vectordb points search COLLECTION --vector JSON_OR_@FILE [--limit N] [--filter JSON_OR_@FILE] [--ef N] [--with-payload] [--with-vector]
vectordb points get COLLECTION JSON_ID
vectordb points list COLLECTION [--limit N] [--offset N]
vectordb points delete COLLECTION --ids JSON_ARRAY
vectordb points count COLLECTION
```

Examples:

```sh
vectordb --api-key "$VECTORD_API_KEY" points upsert embeddings --points @batch.json
vectordb --api-key "$VECTORD_API_KEY" points search embeddings --vector @query.json --limit 10 --with-payload
vectordb --api-key "$VECTORD_API_KEY" points get embeddings 101
vectordb --api-key "$VECTORD_API_KEY" points delete embeddings --ids '[101,"item-b"]'
```

`points get` takes a JSON scalar ID. Use `101` for an integer ID and `'"101"'` (including the JSON quotes) for the string ID `"101"`.

## API tokens

```text
vectordb token create --name NAME [--role admin|readwrite|readonly]
vectordb token list
vectordb token revoke TOKEN_ID
```

The create response includes the secret once. Only an admin token can manage tokens.

## Snapshots and maintenance

```text
vectordb snapshot create [--name FILE.snapshot]
vectordb snapshot list
vectordb snapshot download FILE.snapshot --output PATH
vectordb snapshot restore PATH
vectordb checkpoint [--mode PASSIVE|FULL|RESTART|TRUNCATE]
vectordb compact
vectordb payload-index COLLECTION FIELD
vectordb index status
vectordb index optimize
```

Snapshot restore replaces the whole active database and token set. Verify the archive and confirm its provenance before restoring. HNSW indexes are rebuilt from SQLite after restore.

## Legacy migration and smoke test

```text
vectordb import-legacy --source points.db --collection NAME --dimension N [--distance METRIC] [--dry-run]
vectordb smoke-test COLLECTION
```

The import command is local and writes into the configured data directory. `smoke-test` uses the HTTP API and requires a key.

## Exit behavior

Successful commands return status `0`. CLI validation, HTTP, connection, and file errors are printed as English `Error:` messages and return a non-zero status. Machine-readable responses are JSON on standard output; diagnostics are written to standard error.

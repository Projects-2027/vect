# Legacy Data Migration

## Scope

The `import-legacy` command reads the SQLite database produced by the original single-collection prototype. It reads a `points` table with `id`, `vec`, and `payload` columns. It does not import the old FAISS index; imported vectors are written to SQLite and can be indexed by the new hnswlib optimizer.

The importer needs the vector dimension because the old database does not record it. The legacy prototype stored vectors as float32 BLOBs; the target must match their byte length (`dimension * 4`).

`basic.py` is not imported or executed by the new service. Existing `points.db` files remain migratable even if the old Python file is removed later.

## Before import

1. Stop or quiesce the process writing the legacy database.
2. Copy the full SQLite database, including any needed `-wal`/`-shm` state, using a SQLite-aware backup or clean shutdown.
3. Keep the source copy read-only and retain it until validation is complete.
4. Determine the exact embedding dimension used for every old vector.
5. Ensure the destination data directory has enough free space.

Never infer the vector dimension from a random sample. Do not point the importer at the active VectorDB database.

## Dry run

```sh
vectordb import-legacy \
  --source /backup/legacy/points.db \
  --collection imported-documents \
  --dimension 768 \
  --distance Cosine \
  --dry-run
```

Dry run checks that the table/columns exist; vector BLOBs have the expected size and finite float32 values; payloads are valid JSON objects; and reports the number of points. It does not create the target collection.

## Import

```sh
vectordb import-legacy \
  --source /backup/legacy/points.db \
  --collection imported-documents \
  --dimension 768 \
  --distance Cosine
```

The importer validates all source rows before creating the collection, then inserts in bounded batches. If the import phase fails after collection creation, it removes that newly created collection. It does not overwrite an existing collection. For a populated service, take a target snapshot first.

## Post-import validation

Start the service and verify:

```sh
vectordb --url http://127.0.0.1:7412 --api-key "$VECTORD_API_KEY" collection get imported-documents
vectordb --url http://127.0.0.1:7412 --api-key "$VECTORD_API_KEY" points count imported-documents
vectordb --url http://127.0.0.1:7412 --api-key "$VECTORD_API_KEY" smoke-test imported-documents
```

`smoke-test` fetches one point and searches with its vector. It is a basic end-to-end check, not a semantic-quality test. Use `index optimize` to build HNSW immediately, then run `index status`. Compare counts and representative point IDs/payloads against the source before retiring it.

## Data conversion notes

- The importer preserves integer IDs and JSON payload fields.
- The importer assumes the legacy vector representation is little-endian float32, matching the original x86_64 prototype.
- The collection distance is supplied by the operator; it cannot be inferred from `points.db`.
- FAISS index files are not imported.
- There is no model download or embedding recomputation.

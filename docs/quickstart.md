# Quickstart

This guide assumes a local service at `http://127.0.0.1:7412` and a securely saved admin key in `VECTORD_API_KEY`.

```sh
export VECTORD_API_KEY='paste-the-admin-key-captured-at-first-start'
```

## 1. Create a collection

Every collection has one fixed vector dimension and one distance metric:

```sh
vectordb --url http://127.0.0.1:7412 --api-key "$VECTORD_API_KEY" \
  collection create articles --dimension 3 --distance Cosine
```

Equivalent HTTP request:

```sh
curl --fail-with-body -X PUT http://127.0.0.1:7412/api/v1/collections/articles \
  -H "api-key: $VECTORD_API_KEY" -H 'Content-Type: application/json' \
  -d '{"dimension":3,"distance":"Cosine"}'
```

Supported distances are `Cosine`, `Dot`, and `Euclid`. The service does not compute embeddings: the client supplies the vector values.

## 2. Insert points

```sh
vectordb --url http://127.0.0.1:7412 --api-key "$VECTORD_API_KEY" \
  points upsert articles \
  --points '[{"id":101,"vector":[0.12,0.34,0.56],"payload":{"lang":"en","topic":"storage"}}]'
```

For larger requests, save the JSON array to a file and pass `--points @points.json`. The JSON array contains point objects with an `id`, a float32-compatible `vector` matching the collection dimension, and an optional object-valued `payload`.

## 3. Search

```sh
vectordb --url http://127.0.0.1:7412 --api-key "$VECTORD_API_KEY" \
  points search articles --vector '[0.12,0.34,0.56]' --limit 5 --with-payload
```

HTTP:

```sh
curl --fail-with-body -X POST http://127.0.0.1:7412/api/v1/collections/articles/points/search \
  -H "api-key: $VECTORD_API_KEY" -H 'Content-Type: application/json' \
  -d '{"vector":[0.12,0.34,0.56],"limit":5,"with_payload":true}'
```

Unfiltered search uses HNSW after the collection has been optimized. Newer writes are searched exactly until the background optimizer incorporates them; equality-filter searches are exact. `limit` is capped by `max_top_k`; `ef` controls HNSW search effort and is capped by `max_ef`. Payloads and vectors are omitted from search results unless requested.

Inspect or rebuild indexes with the admin CLI:

```sh
vectordb --url http://127.0.0.1:7412 --api-key "$VECTORD_API_KEY" index status
vectordb --url http://127.0.0.1:7412 --api-key "$VECTORD_API_KEY" index optimize
```

## 4. Filter by payload

```sh
curl --fail-with-body -X POST http://127.0.0.1:7412/api/v1/collections/articles/points/search \
  -H "api-key: $VECTORD_API_KEY" -H 'Content-Type: application/json' \
  -d '{"vector":[0.12,0.34,0.56],"limit":5,"filter":{"lang":"en"},"with_payload":true}'
```

For Qdrant-style match syntax, use:

```json
{
  "vector": [0.12, 0.34, 0.56],
  "limit": 5,
  "filter": {
    "must": [
      {"key": "lang", "match": {"value": "en"}}
    ]
  }
}
```

Only exact equality filters are implemented. `must` conditions are combined with AND.

## 5. Inspect and manage data

```sh
vectordb --url http://127.0.0.1:7412 --api-key "$VECTORD_API_KEY" collection list
vectordb --url http://127.0.0.1:7412 --api-key "$VECTORD_API_KEY" collection get articles
vectordb --url http://127.0.0.1:7412 --api-key "$VECTORD_API_KEY" points count articles
vectordb --url http://127.0.0.1:7412 --api-key "$VECTORD_API_KEY" points get articles 101
```

See [CLI reference](cli-reference.md) for rename, alias, delete, token, maintenance, and snapshot commands.

## 6. Use least privilege

Create a read-only key for a search client:

```sh
vectordb --url http://127.0.0.1:7412 --api-key "$VECTORD_API_KEY" \
  token create --name search-client --role readonly
```

The clear-text key is returned once. Store it securely. Read-only keys can search with POST and use GET routes, but cannot modify collections or points.

## 7. Make and verify a snapshot

```sh
vectordb --url http://127.0.0.1:7412 --api-key "$VECTORD_API_KEY" snapshot create
vectordb --url http://127.0.0.1:7412 --api-key "$VECTORD_API_KEY" snapshot list
```

Snapshots are full database backups, including collection data and token hashes. Restore is a database-wide operation; read [operations.md](operations.md) before restoring.

# Security Guide

## Security model

VectorDB is a single-process service with API-key authentication and role checks. It is intended to run behind a controlled network boundary. It does not provide user accounts, federated identity, multi-tenant isolation, audit-log retention, or distributed authorization.

The public health endpoints reveal only minimal process/readiness status. All `/api/v1/*` routes require a valid API key.

## Bootstrap and key storage

On a new database the server generates a high-entropy admin key, stores only its SHA-256 hash, and prints the clear-text key once to standard error. Treat that first-start output as a secret. The key cannot be recovered from the database.

To supply the initial key, configure `VECTORD_BOOTSTRAP_TOKEN` or the TOML `bootstrap_token` field before first start. The supplied key must contain at least 32 characters. On a database that already contains keys, changing the bootstrap setting does not rotate or replace them.

Database and snapshot files are created with owner-only permissions where supported. The service account should be the only routine reader/writer of the data and snapshot directories. Keep configuration files and environment files containing secrets readable only by administrators and the service manager.

## Roles

| Role | Read collection/point data | Search | Write collections/points/aliases | Manage API keys | Snapshot and maintenance |
| --- | --- | --- | --- | --- | --- |
| `admin` | Yes | Yes | Yes | Yes | Yes |
| `readwrite` | Yes | Yes | Yes | No | No |
| `readonly` | Yes | Yes | No | No | No |

Search uses HTTP POST but is treated as a read operation for `readonly` keys. Token list/create/revoke, snapshots, and maintenance endpoints require `admin`.

## Create, rotate, and revoke keys

Create an application key:

```sh
vectordb --api-key "$VECTORD_ADMIN_KEY" token create --name catalog-api --role readwrite
```

The response contains the clear-text key exactly once. Store it in a secret manager, then pass it to the application as `VECTORD_API_KEY`. The token list contains an identifier, name, role, and creation time, not the key itself:

```sh
vectordb --api-key "$VECTORD_ADMIN_KEY" token list
vectordb --api-key "$VECTORD_ADMIN_KEY" token revoke TOKEN_ID
```

For rotation, create a replacement key, deploy it to the client, verify traffic with the new key, and revoke the old key. Do not revoke the only admin key until a replacement has been tested.

## Authentication headers

Preferred:

```http
api-key: <secret>
```

Bearer form is also accepted:

```http
Authorization: Bearer <secret>
```

Do not put keys in URLs, query strings, source code, container images, or shell history. Avoid logging request headers.

## Transport security

Use direct TLS or a trusted HTTPS reverse proxy for every connection that crosses a host or trust boundary. Plain HTTP is suitable only for loopback or a protected private network. The server does not automatically redirect HTTP to HTTPS.

When using a reverse proxy:

- Bind the VectorDB listener to loopback or a private interface.
- Permit inbound traffic only to the proxy listener.
- Forward the API-key or Authorization header unchanged.
- Configure body-size and timeout limits at the proxy to match application limits.
- Use trusted certificate validation on clients; do not disable certificate checks.

## Snapshot and restore risks

A `.snapshot` archive contains the full SQLite database, including vector/payload data and API-key hashes. Protect archives like the original database. Restore is database-wide and replaces the active token set with the token set in the snapshot; after restore, authenticate using a key that existed when that snapshot was created.

The service validates archive structure, SHA-256, SQLite integrity, and required tables before activation. Keep an independent backup before performing a restore.

## Operational hardening

- Run as a dedicated unprivileged service account.
- Restrict data/snapshot directory permissions and filesystem access.
- Use a host firewall and a private listener.
- Keep secrets out of logs, command history, and process arguments.
- Rotate keys when operators or clients change.
- Monitor disk space: SQLite WAL and retained snapshot archives consume disk.
- Back up using the API/CLI snapshot workflow, not by copying the live SQLite main file.

## Known limitations

API keys are hashed with SHA-256 because generated keys have high entropy. There is no per-collection ACL, user account, expiration policy, rate limiting, audit log, or external identity provider in this release. Deploy network-level rate limiting and access controls where required.

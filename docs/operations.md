# Operations and Recovery

## Runtime model

The server is one Python process with a bounded pool of four HTTP worker threads. Database operations are serialized within that process. SQLite WAL provides durable transactional storage and concurrent-process coordination at the SQLite layer, but multiple application instances must not independently serve the same data directory.

All data lives below `data_dir`; all archives live below `snapshot_dir`. Plan disk capacity for the main database, transient WAL growth, online backup staging, restore staging, and retained snapshot files.

## Health monitoring

Use:

```sh
curl --fail http://127.0.0.1:7412/healthz
curl --fail http://127.0.0.1:7412/readyz
```

- `healthz`: process and HTTP responsiveness.
- `readyz`: basic SQLite store accessibility.
- Authenticated API failures should be monitored separately from health probes.

These endpoints intentionally do not disclose collection counts, disk paths, or secrets.

## WAL and checkpoints

SQLite uses WAL mode with automatic checkpoints controlled by `wal_autocheckpoint_frames` (default 1000 frames). To request a checkpoint:

```sh
vectordb --api-key "$VECTORD_ADMIN_KEY" checkpoint --mode PASSIVE
vectordb --api-key "$VECTORD_ADMIN_KEY" checkpoint --mode TRUNCATE
```

`PASSIVE` minimizes interference. `FULL`, `RESTART`, and `TRUNCATE` request progressively stronger checkpoint behavior and may wait on readers. The API reports SQLite's busy flag, log frame count, and checkpointed frame count. A nonzero busy value means not all work could be checkpointed.

Checkpointing is not a backup. Use the online snapshot operation for consistent backups.

## Create and transfer snapshots

Create:

```sh
vectordb --api-key "$VECTORD_ADMIN_KEY" snapshot create
vectordb --api-key "$VECTORD_ADMIN_KEY" snapshot list
```

Download from one service:

```sh
vectordb --api-key "$VECTORD_ADMIN_KEY" snapshot download NAME.snapshot --output ./backup.snapshot
```

Restore to a service:

```sh
vectordb --url https://target.example --api-key "$VECTORD_ADMIN_KEY" snapshot restore ./backup.snapshot
```

The server uses SQLite's online backup API to produce a consistent database image, packages it in a `.snapshot` archive, and includes a SHA-256 manifest. Restore streams the upload to a private staging file, checks archive membership and size, verifies SHA-256, runs SQLite integrity validation, and checks for required tables. It then checkpoints the active database and atomically replaces it. The prior database is kept until the new database opens and passes integrity validation; failure restores the old database.

### Restore runbook

1. Verify the source snapshot's origin and secure transfer.
2. Create and retain a fresh snapshot of the target.
3. Confirm that the restore is intended to replace every collection and token on the target.
4. Upload the archive using an admin key.
5. Check the restore response, then call `/readyz`.
6. Authenticate with an admin key that existed in the restored snapshot. The previous target's keys may no longer work.
7. Run `collection list`, point counts, and `smoke-test` on representative collections.
8. Retain the pre-restore target snapshot until service owners confirm the restored data.

Restore is database-wide; there is no per-collection restore mode in this release.

## Tombstone maintenance

Deletes are logical tombstones. They are excluded from reads/search immediately but continue occupying SQLite space until compacted:

```sh
vectordb --api-key "$VECTORD_ADMIN_KEY" compact
```

Compaction removes tombstoned SQLite rows. HNSW labels are filtered against live SQLite rows, so compaction does not affect correctness; the optimizer rebuilds an index when its deleted-entry ratio is too high. Check index state and request a rebuild with:

```sh
vectordb --api-key "$VECTORD_ADMIN_KEY" index status
vectordb --api-key "$VECTORD_ADMIN_KEY" index optimize
```

Snapshot archives contain the SQLite database, not HNSW files. Restore invalidates the target's index files; queries remain correct using exact search until the optimizer rebuilds the collection indexes.

## systemd deployment

The unit template is [`../deploy/vectordb.service`](../deploy/vectordb.service). Example preparation (adapt paths and package ownership to the host):

```sh
sudo useradd --system --home /var/lib/vectordb --shell /usr/sbin/nologin vectordb
sudo install -d -o root -g root -m 0750 /etc/vectordb
sudo install -d -o vectordb -g vectordb -m 0750 /var/lib/vectordb
```

Install the package into `/opt/vectordb/venv`, install the unit under `/etc/systemd/system/vectordb.service`, and create `/etc/vectordb/config.toml`. Use a root-owned environment file with mode `0600` if supplying a bootstrap token:

```sh
sudo install -o root -g root -m 0600 /dev/null /etc/vectordb/environment
```

The provided unit's working directory is `/var/lib/vectordb`; relative `./data` and `./snapshots` resolve beneath that directory. It restricts writes to the state path and runs unprivileged. Review the unit before enabling:

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now vectordb
sudo systemctl status vectordb
journalctl -u vectordb
```

If using a reverse proxy, keep the service bound to loopback and configure proxy TLS, body-size limits, header forwarding, and upstream timeouts.

## Upgrade procedure

1. Read release notes and verify Python compatibility.
2. Take a `.snapshot` and test that it is listed/downloadable.
3. Stop the service cleanly.
4. Install the new package into the managed virtual environment.
5. Start and check `readyz`, collections, and representative searches.
6. Keep the pre-upgrade snapshot until acceptance.

This release has no explicit schema-version migration framework yet. Do not assume arbitrary future schema upgrades are backwards-compatible.

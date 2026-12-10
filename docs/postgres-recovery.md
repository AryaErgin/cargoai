# PostgreSQL backup and recovery

Use a compatible PostgreSQL client installation with `pg_dump`, `pg_restore` and `createdb` on PATH, and the CargoAI Python environment. The commands below use libpq connection settings. Set `PGHOST`, `PGPORT` and `PGUSER` to the intended PostgreSQL instance. For a backup of the pilot database, set `PGUSER` to the maintenance role (`cargoai_maint`, see [pilot-postgres-rls.md](pilot-postgres-rls.md#maintenance-role)). The owner and the application login are subject to FORCE ROW LEVEL SECURITY, so `pg_dump` stops with an error for them. Use the maintenance role's private password file through `PGPASSFILE` or an environment secret supplied by your process manager. On Unix, a password file must be readable only by its owner. The backup utility accepts a plain database name and reads credentials through libpq. [PostgreSQL password file](https://www.postgresql.org/docs/current/libpq-pgpass.html)

## Create a backup

Choose an access-controlled, encrypted destination that supports hard links. Restrict directory permissions before creating the archive. The PostgreSQL custom format contains the full logical contents, including retained messages, documents and contact details. Encryption and expiration are properties of the chosen storage. Keep the archive and its integrity record outside the repository.

```console
python -m database.backup backup --database cargoai_pilot --archive /protected/backups/cargoai-pilot-2026-12-10.dump
```

The command writes a temporary archive beside the destination, verifies its table of contents and publishes the completed file under a new name. An existing output file is preserved. Record a SHA-256 digest in a separate protected inventory when transferring the archive. Track the backup time, PostgreSQL and application versions, and the recovery objectives agreed with the pilot operator. Test restoration on the schedule the operator chooses.

## Restore into isolation

1. Point libpq at a separate recovery instance, with incoming application traffic disabled. Give the recovery operator permission to create a database. Provision the roles and extensions used by the source in the recovery environment. A database archive preserves its objects, ownership and grants. Cluster roles, role passwords, server settings, environment secrets and external exports need separate recovery arrangements.
2. Verify the archive's origin and digest against your backup inventory. Restore only trusted archives. PostgreSQL restore can execute SQL supplied by the source database.
3. Pick a new database name and restore. The command creates that name from `template0`. If the name already exists, it stops before applying the archive.

```console
python -m database.backup restore --new-database cargoai_recovery_20261210 --archive /protected/backups/cargoai-pilot-2026-12-10.dump
```

Restore applies the archive in one transaction with its original ownership and privileges. If it fails, the newly created database can remain empty. Investigate while it is isolated, then retry into a fresh name. Count rows with the maintenance role and `CARGOAI_DB_MAINTENANCE=1`; the application login sees only one tenant. Confirm the Alembic revision, expected tenant and row counts, representative Decimal amounts, attachment byte digests and applicable role isolation before switching any connection. [PostgreSQL restore](https://www.postgresql.org/docs/current/app-pgrestore.html)

## Reapply erasures

Keep a restricted erasure register outside the database backup. For each authorized operation, retain the tenant UUID, contact UUID where applicable, operation, execution time and retention parameters. A restored database contains events only up to its backup time. Compare it with the independent register and replay outstanding operations against the recovery copy.

Point the backend's `DATABASE_URL` to the new recovery database using its protected environment settings. Confirm `current_database()` on that connection. For each applicable contact, inspect the dry run and execute the recorded erasure. Reapply the approved retention period for each affected tenant. Substitute the actual UUIDs and approved retention period below.

```console
python -m sourcing.cli --tenant-id TENANT_UUID erase-contact --contact-id CONTACT_UUID
python -m sourcing.cli --tenant-id TENANT_UUID erase-contact --contact-id CONTACT_UUID --execute
python -m sourcing.cli --tenant-id TENANT_UUID purge --months MONTHS
python -m sourcing.cli --tenant-id TENANT_UUID purge --months MONTHS --execute
```

Verify redacted contact fields, linked messages, document content and affected exports against the erasure register. Record recovery elapsed time, the last recovered change, replay outcomes and sign-off before the pilot operator admits traffic. Remove expired archives according to the pilot's retention policy. See the [pilot data map](pilot-data-map.md).

## Operational request logs

Start Uvicorn with `--no-access-log` as in the README. CargoAI records one JSON event per HTTP request with a generated request ID, the matched route template, status and elapsed milliseconds. Unknown paths have the fixed label `<unmatched>`. The response includes `X-Request-ID` on normal application responses. Configure log retention and access at the destination. Disable raw access logging in any upstream proxy or request collector before using pilot data.

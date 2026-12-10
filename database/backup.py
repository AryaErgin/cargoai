"""Create a PostgreSQL archive or restore it into a new, explicitly named database."""
import argparse
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


class BackupError(Exception):
    pass


def _database(value):
    # libpq treats connection strings and URLs as a second set of connection parameters.
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", value):
        raise BackupError("Use a plain database name of 1 to 63 letters, digits, or underscores.")
    if value.lower() in {"postgres", "template0", "template1"}:
        raise BackupError("Choose an application database.")
    return value


def _run(args, *, output=subprocess.DEVNULL):
    try:
        subprocess.run(args, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL, check=True)
    except FileNotFoundError:
        raise BackupError(f"Install the PostgreSQL client tools or put {args[0]} on PATH.") from None
    except subprocess.CalledProcessError as error:
        # Tool stderr can contain connection details and data from a failing SQL statement.
        raise BackupError(f"{args[0]} failed (exit {error.returncode}). Check credentials, privileges, disk space and client version.") from None


def backup(database, archive):
    database = _database(database)
    archive = Path(archive)
    if archive.exists():
        raise BackupError("Archive already exists. Choose a new output path.")
    # Stage on the same filesystem so publication cannot overwrite a concurrent backup or expose a partial file.
    with tempfile.NamedTemporaryFile(dir=archive.parent, prefix=".cargoai-backup-", delete=False) as handle:
        staging = Path(handle.name)
    try:
        with staging.open("wb") as handle:
            _run(["pg_dump", "--no-password", "--format=custom", "--dbname", database], output=handle)
            handle.flush()
            os.fsync(handle.fileno())
        _run(["pg_restore", "--list", "--", str(staging)])
        try:
            os.link(staging, archive)
        except FileExistsError:
            raise BackupError("Archive already exists. Choose a new output path.") from None
    finally:
        staging.unlink(missing_ok=True)


def restore(archive, new_database):
    new_database = _database(new_database)
    archive = Path(archive).resolve(strict=True)
    _run(["pg_restore", "--list", "--", str(archive)])
    try:
        _run(["createdb", "--no-password", "--maintenance-db=postgres", "--template=template0", "--", new_database])
    except BackupError as error:
        raise BackupError(f"{error} The target must be a new database.") from None
    _run(["pg_restore", "--no-password", "--single-transaction", "--exit-on-error", "--dbname", new_database, "--", str(archive)])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    save = commands.add_parser("backup")
    save.add_argument("--database", required=True)
    save.add_argument("--archive", required=True, type=Path)
    recover = commands.add_parser("restore")
    recover.add_argument("--new-database", required=True)
    recover.add_argument("--archive", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "backup":
            backup(args.database, args.archive)
            print("PostgreSQL archive saved.")
        else:
            restore(args.archive, args.new_database)
            print("Database restored. Keep it isolated while you reapply erasures and verify recovery.")
    except BackupError as error:
        print(str(error), file=sys.stderr)
        return 1
    except OSError:
        print("Recovery file operation failed. Check paths, available space, permissions and hard-link support.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

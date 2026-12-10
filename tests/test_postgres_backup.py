import os
from pathlib import Path
import subprocess

import pytest

from database import backup as tool


def test_archive_is_complete_private_and_never_overwritten(monkeypatch, tmp_path):
    calls = []
    archive = tmp_path / "backup.dump"
    secret = "credential-not-in-argv"
    monkeypatch.setenv("PGPASSWORD", secret)

    def invoke(args, **kwargs):
        assert all(secret not in str(arg) for arg in args)
        calls.append(args[0])
        if args[0] == "pg_dump":
            assert not archive.exists()
            kwargs["stdout"].write(b"PGDMP fixture")
        else:
            assert Path(args[-1]).read_bytes() == b"PGDMP fixture"
    monkeypatch.setattr(subprocess, "run", invoke)
    tool.backup("cargoai", archive)
    assert calls == ["pg_dump", "pg_restore"] and archive.read_bytes() == b"PGDMP fixture"
    if os.name != "nt":
        assert archive.stat().st_mode & 0o077 == 0
    with pytest.raises(tool.BackupError, match="already exists"):
        tool.backup("cargoai", archive)
    assert calls == ["pg_dump", "pg_restore"]


def test_dump_failure_removes_partial_archive_and_redacts_child_output(monkeypatch, tmp_path, capsys):
    def fail(args, **kwargs):
        kwargs["stdout"].write(b"incomplete")
        raise subprocess.CalledProcessError(1, args, stderr=b"private query or password")
    monkeypatch.setattr(subprocess, "run", fail)
    assert tool.main(["backup", "--database", "cargoai", "--archive", str(tmp_path / "out")]) == 1
    assert list(tmp_path.iterdir()) == []
    output = capsys.readouterr().err
    assert "pg_dump failed" in output and "private query" not in output


@pytest.mark.parametrize("database", ["postgres", "template0", "template1", "postgresql://user:secret@host/db",
                                      "dbname=cargoai password=secret", "-wrong", "", "a" * 64])
def test_rejects_maintenance_databases_and_conninfo_before_any_tool(monkeypatch, tmp_path, database):
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: pytest.fail("Unexpected database access"))
    with pytest.raises(tool.BackupError):
        tool.backup(database, tmp_path / "x")
    with pytest.raises(tool.BackupError):
        tool.restore(tmp_path / "archive.dump", database)


def test_restore_creates_new_database_without_replacing_existing_objects(monkeypatch, tmp_path):
    archive = tmp_path / "source.dump"
    archive.write_bytes(b"fixture")
    calls = []
    monkeypatch.setattr(tool, "_run", lambda args: calls.append(args))
    tool.restore(archive, "isolated_target")
    assert calls == [
        ["pg_restore", "--list", "--", str(archive)],
        ["createdb", "--no-password", "--maintenance-db=postgres", "--template=template0", "--", "isolated_target"],
        ["pg_restore", "--no-password", "--single-transaction", "--exit-on-error", "--dbname", "isolated_target", "--", str(archive)],
    ]


def test_existing_target_stops_before_restore(monkeypatch, tmp_path):
    archive = tmp_path / "source.dump"
    archive.touch()
    calls = []
    def existing(args):
        calls.append(args[0])
        if args[0] == "createdb":
            raise tool.BackupError("database exists")
    monkeypatch.setattr(tool, "_run", existing)
    with pytest.raises(tool.BackupError, match="new database"):
        tool.restore(archive, "existing_target")
    assert calls == ["pg_restore", "createdb"]

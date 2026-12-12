"""Disposable PostgreSQL cluster for the pilot RLS tests. Set CARGOAI_TEST_PG_BIN to opt in on a Unix host.

The cluster listens only on a Unix socket in a temporary directory (`-h ''`), uses scram-sha-256 with random
passwords and is stopped and deleted afterwards. Each test module passes its own port so modules never collide.
"""
from contextlib import contextmanager
from pathlib import Path
import os
import secrets
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL

from database.session import build_engine


@contextmanager
def pg_cluster(port):
    """Yield `SimpleNamespace(admin, engine, root)`: `admin` is the bootstrap superuser engine and
    `engine(user, password)` builds an engine for another login on the same cluster."""
    binaries = os.environ.get("CARGOAI_TEST_PG_BIN")
    if not binaries or os.name == "nt":
        pytest.skip("Set CARGOAI_TEST_PG_BIN to test on a fresh temporary Unix-socket cluster")
    tools = Path(binaries)
    admin_password = secrets.token_urlsafe(32)
    with TemporaryDirectory(prefix="cai-rls-") as directory:
        root = Path(directory)
        cluster = root / "cluster"
        pwfile = root / "pwfile"
        pwfile.write_text(admin_password + "\n", encoding="utf-8")
        pwfile.chmod(0o600)
        init = [tools / "initdb", "-D", cluster, "-U", "demo_admin", "--auth=scram-sha-256",
                "--no-locale", "--encoding=UTF8", "--pwfile", pwfile]
        if share := os.environ.get("CARGOAI_TEST_PG_SHARE"):
            init.extend(["-L", share])
        subprocess.run(init, check=True, stdout=subprocess.DEVNULL)
        pwfile.unlink()
        subprocess.run([tools / "pg_ctl", "-D", cluster, "-l", root / "postgres.log", "-w", "start",
                        "-o", f"-h '' -k {root} -p {port}"], check=True, stdout=subprocess.DEVNULL)

        def engine(user, password):
            return build_engine(URL.create("postgresql+psycopg", username=user, password=password, database="postgres",
                                           query={"host": str(root), "port": str(port)}))
        admin = engine("demo_admin", admin_password)
        try:
            yield SimpleNamespace(admin=admin, engine=engine, root=root)
        finally:
            admin.dispose()
            subprocess.run([tools / "pg_ctl", "-D", cluster, "-m", "fast", "-w", "stop"], check=True,
                           stdout=subprocess.DEVNULL)


def migrate_and_create_role(admin, role, password):
    """Apply every migration and create the runtime login, in one admin transaction."""
    with admin.begin() as conn:
        config = Config("alembic.ini")
        config.attributes["connection"] = conn
        command.upgrade(config, "head")
        secret = conn.scalar(text("SELECT pg_catalog.quote_literal(:password)"), {"password": password})
        conn.exec_driver_sql(f"CREATE ROLE {role} LOGIN PASSWORD " + secret)


def create_login(admin, engine, name, attributes):
    """(Re)create a login role with `attributes` and a random password; return its engine."""
    password = secrets.token_urlsafe(32)
    with admin.begin() as conn:
        secret = conn.scalar(text("SELECT pg_catalog.quote_literal(:password)"), {"password": password})
        conn.exec_driver_sql(f"DROP ROLE IF EXISTS {name}")
        conn.exec_driver_sql(f"CREATE ROLE {name} LOGIN {attributes} PASSWORD " + secret)
    return engine(name, password)

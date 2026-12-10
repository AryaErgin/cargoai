"""Keep populated SQLite foreign keys valid while Alembic replaces referenced tables."""
from contextlib import contextmanager

from alembic import op


@contextmanager
def checked_batch():
    ctx = op.get_context()
    if ctx.as_sql or ctx.dialect.name != "sqlite":
        yield
        return
    db = op.get_bind()
    if not db.connection.driver_connection.in_transaction:
        db.exec_driver_sql("BEGIN")
    previous = db.exec_driver_sql("PRAGMA defer_foreign_keys").scalar()
    db.exec_driver_sql("PRAGMA defer_foreign_keys=ON")
    yield
    if db.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
        raise RuntimeError("Migration would leave invalid foreign key references")
    if not previous:
        db.exec_driver_sql("PRAGMA defer_foreign_keys=OFF")

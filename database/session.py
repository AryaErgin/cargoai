import os
from contextlib import contextmanager
from functools import lru_cache

from dotenv import load_dotenv
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool


def database_url():
    load_dotenv()
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("DATABASE_URL is not configured")
    parsed = make_url(url)
    if parsed.drivername in ("postgres", "postgresql"):
        parsed = parsed.set(drivername="postgresql+psycopg")
    return parsed.render_as_string(hide_password=False)


def build_engine(url):
    parsed = make_url(url)
    if parsed.drivername in ("postgres", "postgresql"):
        parsed = parsed.set(drivername="postgresql+psycopg")
    options = {"pool_pre_ping": True}
    if parsed.get_backend_name() == "sqlite":
        options["connect_args"] = {"check_same_thread": False}
        if parsed.database in (None, "", ":memory:"):
            options["poolclass"] = StaticPool
    elif parsed.get_backend_name() == "postgresql":
        options["connect_args"] = {"connect_timeout": 5, "options": "-c timezone=UTC"}
    engine = create_engine(parsed, **options)
    if engine.dialect.name == "sqlite":
        @event.listens_for(engine, "connect")
        def enable_foreign_keys(connection, _):
            connection.execute("PRAGMA foreign_keys=ON")
    return engine


@lru_cache(maxsize=1)
def get_engine():
    return build_engine(database_url())


def tenant_session_factory(engine, tenant_id):
    """Use the tenant selected by authenticated access or the trusted host CLI."""
    return sessionmaker(engine, expire_on_commit=False, info={"cargoai_tenant": tenant_id})


@contextmanager
def session_scope(engine=None, tenant_id=None):
    """Infrastructure unit of work. Tenant business access belongs in repositories."""
    with tenant_session_factory(engine if engine is not None else get_engine(), tenant_id)() as session:
        with session.begin():
            yield session


@contextmanager
def auth_session_scope(engine, *, tenant_id=None, user_id=None, login_email=None, login_key=None, token_hash=None):
    """Pilot login unit of work. Under pilot RLS the auth tables are visible only through these keys: a normalized
    login email, the SHA-256 login key, a session token hash, or the resolved tenant + user (plan Q8, 6.2).

    The keys are validated before any session or connection is opened, in every mode. On SQLite and on
    PostgreSQL without pilot RLS this is an ordinary session (scoped to `tenant_id` when given)."""
    from database.pilot_rls import validate_auth_scope
    auth = validate_auth_scope(tenant_id=tenant_id, user_id=user_id, login_email=login_email, login_key=login_key,
                               token_hash=token_hash)
    factory = sessionmaker(engine, expire_on_commit=False, info={"cargoai_tenant": tenant_id, "cargoai_auth": auth})
    with factory() as session:
        with session.begin():
            yield session


@event.listens_for(Session, "after_begin")
def set_database_tenant(session, transaction, connection):
    if transaction.parent is None:
        from database.pilot_rls import begin_tenant_transaction
        begin_tenant_transaction(connection, session.info.get("cargoai_tenant"), auth=session.info.get("cargoai_auth"))


@event.listens_for(Session, "before_flush")
def preserve_rate_history(session, flush_context, instances):
    from database.models import RateSheet, Rate, RateCharge, ExchangeRate, RateEvent, SourcingEvent, TenantLlmConsent
    historical_types = (RateSheet, Rate, RateCharge, ExchangeRate, RateEvent)
    for row in [*session.deleted, *session.dirty]:
        if isinstance(row, SourcingEvent) and (row in session.deleted
                                               or session.is_modified(row, include_collections=False)):
            raise ValueError("Sourcing audit is append-only; record a new event instead")
        if isinstance(row, TenantLlmConsent) and (row in session.deleted
                                                  or session.is_modified(row, include_collections=False)):
            raise ValueError("LLM consent history is append-only; record a new consent change instead")
    for row in session.new:
        if isinstance(row, Rate):
            if row.status is None:
                row.status = "ARCHIVED" if row.is_active is False else "ACTIVE"
            row.is_active = row.status == "ACTIVE"
    for row in session.deleted:
        if isinstance(row, historical_types):
            raise ValueError("Rate history is append-only; create a new version instead")
    for row in session.dirty:
        if hasattr(row, "tenant_id") and inspect(row).attrs.tenant_id.history.has_changes():
            raise ValueError("Business row tenant ownership cannot be changed")
        if isinstance(row, historical_types) and session.is_modified(row, include_collections=False):
            changed = {attr.key for attr in inspect(row).attrs if attr.history.has_changes()}
            allowed = session.info.get("_rate_management_writes", {}).get(id(row), set())
            if not changed <= allowed:
                raise ValueError("Rate history is append-only; create a new version instead")


@event.listens_for(Session, "do_orm_execute")
def reject_historical_bulk_changes(state):
    if state.is_update or state.is_delete:
        table = getattr(state.statement, "table", None)
        if table is not None and table.name in {"rates", "rate_sheets", "rate_charges", "exchange_rates", "rate_events"}:
            raise ValueError("Rate history is append-only; create a new version instead")
        if table is not None and table.name == "sourcing_events":
            raise ValueError("Sourcing audit is append-only; record a new event instead")
        if table is not None and table.name == "tenant_llm_consents":
            raise ValueError("LLM consent history is append-only; record a new consent change instead")

"""Database engine, session factory and the declarative base shared by all models."""

from __future__ import annotations

from collections.abc import Generator
from functools import lru_cache

from sqlalchemy import Engine, MetaData, create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from krater.config import get_settings

# Explicit names for every constraint type, so Alembic autogenerate produces stable, predictable
# names instead of Postgres/SQLAlchemy defaults that can drift between runs.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


#: libpq options for every connection to Postgres: give up on a host that doesn't answer in 10 s, and notice a
#: connection that died without a goodbye in about a minute, instead of after the system's two hours.
CONNECTION_OPTIONS: dict[str, int] = {
    "connect_timeout": 10,
    "keepalives": 1,
    "keepalives_idle": 30,
    "keepalives_interval": 10,
    "keepalives_count": 3,
}


class Base(DeclarativeBase):
    """Declarative base for every Krater ORM model."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


@lru_cache
def get_engine() -> Engine:
    """Return the process-wide SQLAlchemy engine, built once from settings and cached."""
    settings = get_settings()
    return create_engine(
        settings.database_url,
        future=True,
        # Up to 20 of the portal's 40 request threads can hold a connection; the rest wait a little.
        pool_size=10,
        max_overflow=10,
        pool_timeout=15,
        # The database is on another host: a connection its network dropped is replaced, not handed to a request.
        pool_pre_ping=True,
        connect_args=CONNECTION_OPTIONS,
    )


@lru_cache
def get_sessionmaker() -> sessionmaker[Session]:
    """Return the process-wide session factory, bound to `get_engine()`."""
    return sessionmaker(bind=get_engine(), autoflush=False, expire_on_commit=False, future=True)


def get_session() -> Generator[Session, None, None]:
    """FastAPI dependency yielding a `Session`, closed after the request."""
    session = get_sessionmaker()()
    try:
        yield session
    finally:
        session.close()

"""Alembic environment. The URL comes from the caller's config, else the settings' database
(``Settings.effective_database_url``: a relative SQLite path joins ``RENO_BASE_DIR``)."""

from alembic import context

import reno_agents.db.models  # noqa: F401  (registers tables on Base.metadata)
from reno_agents.config import get_settings
from reno_agents.db.base import Base, make_engine, sqlite_foreign_keys_off

config = context.config
target_metadata = Base.metadata


def _url() -> str:
    return config.get_main_option("sqlalchemy.url") or get_settings().effective_database_url


def run_migrations_offline() -> None:
    url = _url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        render_as_batch=url.startswith("sqlite"),
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    url = _url()
    engine = make_engine(url)
    # Lazy: migrations run their own transaction control (and PRAGMA foreign_keys needs none open).
    with engine.connect().execution_options(sqlite_begin="lazy") as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=url.startswith("sqlite"),
        )
        with sqlite_foreign_keys_off(connection), context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

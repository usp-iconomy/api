import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from iconomy.accounts import grants as accounts_grants  # noqa: F401  (autogenerate)
from iconomy.accounts import models as accounts_models  # noqa: F401  (autogenerate)
from iconomy.achievements import models as achievements_models  # noqa: F401  (autogenerate)
from iconomy.circulation import models as circulation_models  # noqa: F401  (autogenerate)
from iconomy.config import get_settings
from iconomy.core.db import Base
from iconomy.courses import models as courses_models  # noqa: F401  (autogenerate)
from iconomy.distribution_codes import (
    models as distribution_codes_models,  # noqa: F401  (autogenerate)
)
from iconomy.enrollments import models as enrollments_models  # noqa: F401  (autogenerate)
from iconomy.indexer import models as indexer_models  # noqa: F401  (autogenerate)
from iconomy.peacecoin import models as peacecoin_models  # noqa: F401  (autogenerate)

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

config.set_main_option("sqlalchemy.url", str(get_settings().database_url))

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    engine = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with engine.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())

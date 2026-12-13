"""Use a supplied connection for isolated drills. Never put a URL in alembic.ini or logs."""
import os

from alembic import context
import sqlalchemy as sa


def migrate(connection):
    if connection.dialect.name == "sqlite":
        # The sqlite3 legacy driver otherwise commits DDL before the version row is written.
        connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
    context.configure(connection=connection, transactional_ddl=True)
    with context.begin_transaction():
        context.run_migrations()


provided = context.config.attributes.get("connection")
if provided is not None:
    migrate(provided)
else:
    url = os.environ["WORKBENCH_DATABASE_URL"]
    if url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+psycopg://", 1)
    engine = sa.create_engine(url, poolclass=sa.pool.NullPool)
    try:
        with engine.begin() as connection:
            migrate(connection)
    finally:
        engine.dispose()

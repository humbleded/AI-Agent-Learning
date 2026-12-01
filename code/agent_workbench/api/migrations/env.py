"""Database URL comes from the running environment and never enters migration logs."""
import os
import sqlalchemy as sa
from alembic import context

url = os.environ["WORKBENCH_DATABASE_URL"]
if url.startswith("postgresql://"):
    url = url.replace("postgresql://", "postgresql+psycopg://", 1)
engine = sa.create_engine(url)
with engine.begin() as connection:
    context.configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()

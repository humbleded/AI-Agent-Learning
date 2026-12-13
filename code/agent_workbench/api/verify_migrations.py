"""Rehearse upgrades and rollbacks in fresh local databases. No target URL is accepted."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import tempfile
import time

from alembic import command
from alembic.config import Config
import sqlalchemy as sa
from sqlalchemy.pool import NullPool

FIRST = "0001_rag_catalog"
PREVIOUS = "0003_document_management"
HEAD = "0004_retrieval_indexes"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


@contextmanager
def temporary_postgres(bin_dir, work):
    import psycopg

    def executable(name):
        path = bin_dir / (name + (".exe" if os.name == "nt" else ""))
        return str(path.resolve(strict=True))

    # Preflight the shutdown utility before starting the isolated cluster.
    ctl = executable("pg_ctl")
    data = str(work / "pgdata")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PG")}
    options = dict(cwd=work, env=env, stdin=subprocess.DEVNULL,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    password = secrets.token_urlsafe(32)
    with tempfile.NamedTemporaryFile(dir=work, delete=False) as temp:
        temp.write((password + "\n").encode())
    try:
        subprocess.run([executable("initdb"), "-D", data, "-U", "drill", "--auth=scram-sha-256",
                        "--pwfile=" + temp.name, "--no-locale", "-E", "UTF8", "--no-sync"],
                       **options, capture_output=True, check=True, timeout=90)
    finally:
        Path(temp.name).unlink(missing_ok=True)
    url = sa.URL.create("postgresql+psycopg", username="drill", password=password, host="127.0.0.1",
                        port=port, database="postgres")
    with (work / "postgres.log").open("ab") as log:
        process = subprocess.Popen([executable("postgres"), "-D", data, "-p", str(port),
                                    "-h", "127.0.0.1", "-c", "shared_buffers=16MB", "-c", "max_connections=16"],
                                   **options, stdout=log, stderr=subprocess.STDOUT)
        try:
            for _ in range(80):
                require(process.poll() is None, "local PostgreSQL failed to start")
                try:
                    with psycopg.connect(host="127.0.0.1", port=port, dbname="postgres", user="drill",
                                         password=password, connect_timeout=2) as conn:
                        current = conn.execute("SHOW data_directory").fetchone()[0]
                        require(Path(current).samefile(data), "unexpected PostgreSQL instance")
                    break
                except psycopg.OperationalError:
                    time.sleep(.25)
            else:
                raise RuntimeError("local PostgreSQL startup timed out")
            yield url
        finally:
            if process.poll() is None:
                subprocess.run([ctl, "-D", data, "-m", "fast", "-w", "stop"],
                               **options, capture_output=True, check=True, timeout=90)
                process.wait(timeout=20)


def _drill(url):
    engine = sa.create_engine(url, poolclass=NullPool)
    pg = engine.dialect.name == "postgresql"
    config = Config(str(Path(__file__).with_name("alembic.ini")))
    history = []

    def step(action, target):
        with engine.begin() as conn:
            config.attributes["connection"] = conn
            action(config, target)
            revision = conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one_or_none()
            require(revision == (None if target == "base" else HEAD if target == "head" else target),
                    "unexpected revision")
            history.append(revision or "base")

    def check_data(head):
        def indexes(table):
            return {row["name"] for row in sa.inspect(engine).get_indexes(table)}
        require(("ix_rag_chunk_lookup" in indexes("rag_chunks")) == head, "chunk index mismatch")
        require(("ix_rag_invalidation_queue" in indexes("rag_cache_invalidations")) == head, "queue index mismatch")
        require(("ix_rag_embedding_hnsw" in indexes("rag_chunks")) == pg, "unexpected HNSW index")
        with engine.connect() as conn:
            require(conn.exec_driver_sql("SELECT body FROM rag_documents").scalar_one() == "preserved", "document lost")
            require(conn.exec_driver_sql("SELECT chunk_id FROM rag_chunks").scalar_one() == "c", "chunk lost")
            require(conn.exec_driver_sql("SELECT generation FROM rag_cache_invalidations").scalar_one() == "g", "queue lost")
            require(conn.exec_driver_sql("SELECT status FROM rag_sync_state").scalar_one() == "complete", "sync state lost")

    try:
        require(not sa.inspect(engine).get_table_names(), "refusing a nonempty database")
        step(command.upgrade, FIRST)
        with engine.begin() as conn:
            conn.exec_driver_sql("""INSERT INTO rag_documents VALUES
                ('test','doc','s','upload','guide','guide.md','preserved','hash','{}','local')""")
            vector = json.dumps([1] + [0] * 383)
            embed = "CAST(:v AS vector)" if pg else ":v"
            conn.execute(sa.text(f"INSERT INTO rag_chunks VALUES ('test','doc',0,'c','sample',{embed})"), {"v": vector})
        step(command.upgrade, PREVIOUS)
        with engine.begin() as conn:
            conn.exec_driver_sql("INSERT INTO rag_cache_invalidations VALUES ('test','g',123)")
            conn.exec_driver_sql("INSERT INTO rag_sync_state VALUES ('test','g','complete',1,2,2,'{}',NULL)")
        step(command.upgrade, "head")
        check_data(True)
        result = {"dialect": engine.dialect.name, "versions": history}
        if pg:
            with engine.connect() as conn:
                result["postgres"] = conn.exec_driver_sql("SHOW server_version").scalar_one()
                result["pgvector"] = conn.exec_driver_sql("SELECT extversion FROM pg_extension WHERE extname='vector'").scalar_one()
        step(command.downgrade, PREVIOUS)
        check_data(False)
        step(command.upgrade, "head")
        check_data(True)
        step(command.downgrade, "base")
        require(sa.inspect(engine).get_table_names() == ["alembic_version"], "unexpected tables after base")
        step(command.upgrade, "head")
        return result
    finally:
        engine.dispose()


def verify(pg_bin=None):
    with tempfile.TemporaryDirectory(prefix="workbench-rollback-") as directory:
        work = Path(directory).resolve()
        if pg_bin:
            with temporary_postgres(Path(pg_bin), work) as url:
                return _drill(url)
        return _drill(sa.URL.create("sqlite", database=str(work / "drill.sqlite3")))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-bin", type=Path, help="local PostgreSQL bin directory with pgvector installed")
    args = parser.parse_args()
    print(json.dumps(verify(args.pg_bin)))

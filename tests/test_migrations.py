"""
Schema migrations: the database schema must be buildable by Alembic, not only by create_all.
"""
from pathlib import Path

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect

from app.models import Base

ROOT = Path(__file__).resolve().parent.parent
ALEMBIC_INI = ROOT / "alembic.ini"


def test_alembic_upgrade_head_builds_schema(tmp_path, monkeypatch):
    """`alembic upgrade head` on an empty database creates every table the app needs."""
    assert ALEMBIC_INI.is_file(), (
        f"no Alembic migrations: {ALEMBIC_INI.name} not found in the project root, "
        "so the schema can only be built by create_all"
    )

    db_file = tmp_path / "migrations.db"
    async_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    # env.py may read the URL from the ini option or from app.config; point both at the temp database.
    monkeypatch.setenv("DATABASE_URL", async_url)
    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", async_url)

    # Sync test on purpose: the async env.py template calls asyncio.run(), which can't run inside a test loop.
    command.upgrade(cfg, "head")

    engine = create_engine(f"sqlite:///{db_file.as_posix()}")
    try:
        tables = set(inspect(engine).get_table_names())
        assert {"threads", "thread_messages", "alembic_version"} <= tables, f"tables after upgrade head: {sorted(tables)}"

        # The migrations must build exactly what the models describe: no missing or extra tables,
        # columns, indexes or foreign keys, and no type differences.
        with engine.connect() as conn:
            mc = MigrationContext.configure(conn, opts={"compare_type": True})
            diff = compare_metadata(mc, Base.metadata)
        assert diff == [], f"migrations differ from app.models: {diff}"

        # Round trip: downgrade removes every app table, upgrade brings them back.
        command.downgrade(cfg, "base")
        tables = set(inspect(engine).get_table_names())
        assert not tables & {"threads", "thread_messages"}, f"tables after downgrade base: {sorted(tables)}"

        command.upgrade(cfg, "head")
        tables = set(inspect(engine).get_table_names())
        assert {"threads", "thread_messages"} <= tables, f"tables after re-upgrade: {sorted(tables)}"
    finally:
        engine.dispose()

"""
Schema migrations: the database schema must be buildable by Alembic, not only by create_all.
"""
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

ROOT = Path(__file__).resolve().parent.parent
ALEMBIC_INI = ROOT / "alembic.ini"


@pytest.mark.xfail(
    strict=True,
    reason="REVIEW[HIGH] app/main.py:33: schema is built by create_all at startup; there are no Alembic migrations",
)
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
    finally:
        engine.dispose()
    assert {"threads", "thread_messages", "alembic_version"} <= tables, f"tables after upgrade head: {sorted(tables)}"

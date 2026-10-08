"""
Seed an isolated benchmark database with threads and messages.

    python scripts/seed_bench.py --rows 100000              # 2 threads (heavy threads)
    python scripts/seed_bench.py --rows 100000 --threads 1000

Never touches the development database. BENCH_DATABASE_URL defaults to `async_thread_bench` on the Docker
Postgres from docker-compose.yml; any thread count other than 2 gets its own database (`..._t1000`).
Seeding tops up to --rows, so running 10k, then 50k, then 100k reuses the earlier rows.
"""
import argparse
import asyncio
import json
import os
import random
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import asyncpg
from sqlalchemy import func, insert, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.models import Base, Thread, ThreadMessage  # noqa: E402
from app.services import participant_hash  # noqa: E402

DEFAULT_URL = "postgresql+asyncpg://user:password@localhost:55432/async_thread_bench"
DEV_DATABASE = "dbname"
CHUNK = 5_000
SPREAD = timedelta(days=90)


def bench_url(threads, distribution="even"):
    url = make_url(os.environ.get("BENCH_DATABASE_URL", DEFAULT_URL))
    if threads != 2:
        url = url.set(database=f"{url.database}_t{threads}")
    if distribution != "even":
        url = url.set(database=f"{url.database}_{distribution}")
    # `reset` drops this database, so only accept names that are unmistakably benchmark databases.
    if not url.database or "bench" not in url.database or url.database == DEV_DATABASE:
        raise SystemExit(f"refusing database {url.database!r}: benchmark database names must contain 'bench'")
    return url


def admin_dsn(url):
    return url.set(drivername="postgresql", database=DEV_DATABASE).render_as_string(hide_password=False)


async def ensure_database(url):
    conn = await asyncpg.connect(admin_dsn(url))
    try:
        if not await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", url.database):
            # CREATE DATABASE has no Core construct and can't run inside a transaction.
            await conn.execute(f'CREATE DATABASE "{url.database}"')
    finally:
        await conn.close()
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine


async def drop_database(url):
    conn = await asyncpg.connect(admin_dsn(url))
    try:
        # DROP DATABASE has no Core construct and can't run inside a transaction.
        await conn.execute(f'DROP DATABASE IF EXISTS "{url.database}"')
    finally:
        await conn.close()


async def ensure_threads(engine, count):
    pairs = [(f"bench-a-{i}", f"bench-b-{i}") for i in range(count)]
    hashes = [participant_hash(a, b) for a, b in pairs]
    async with engine.begin() as conn:
        result = await conn.execute(
            select(Thread.participant_hash, Thread.id).where(Thread.participant_hash.in_(hashes))
        )
        existing = dict(result.all())
        missing = [{"id": str(uuid.uuid4()), "participant_hash": h} for h in hashes if h not in existing]
        if missing:
            await conn.execute(insert(Thread), missing)
            existing.update({row["participant_hash"]: row["id"] for row in missing})
    return [(existing[h], pair) for h, pair in zip(hashes, pairs)]


async def message_count(engine):
    async with engine.connect() as conn:
        return (await conn.execute(select(func.count()).select_from(ThreadMessage))).scalar_one()


async def analyze(engine):
    async with engine.begin() as conn:
        # ANALYZE has no Core construct; it refreshes planner statistics after bulk inserts.
        await conn.execute(text("ANALYZE thread_messages"))


async def vacuum_analyze(engine):
    # VACUUM can't run in a transaction, and running it now keeps autovacuum from firing mid-measurement.
    async with engine.connect() as conn:
        conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
        await conn.execute(text("VACUUM (ANALYZE) thread_messages"))


def thread_picker(distribution, count, rng):
    if distribution == "even":
        return lambda n: n % count
    if distribution == "zipf":
        # Zipf (s=1.1): a few very large threads and a long tail of small ones, like real inboxes.
        weights = [1 / (rank + 1) ** 1.1 for rank in range(count)]
        population = range(count)
        return lambda n: rng.choices(population, weights)[0]
    raise SystemExit(f"unknown distribution {distribution!r}; use even or zipf")


async def seed(engine, total_rows, threads=2, distribution="even"):
    thread_ids = await ensure_threads(engine, threads)
    existing = await message_count(engine)
    if existing > total_rows:
        raise SystemExit(
            f"the benchmark database already has {existing} messages, more than --rows {total_rows}; "
            "run `python scripts/run_bench.py reset` first"
        )

    rng = random.Random(42 + existing)
    pick = thread_picker(distribution, len(thread_ids), rng)
    # The column has no timezone (see the REVIEW note in app/models.py), so store naive UTC like the app does.
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for start in range(existing, total_rows, CHUNK):
        rows = []
        for n in range(start, min(start + CHUNK, total_rows)):
            thread_id, pair = thread_ids[pick(n)]
            rows.append(
                {
                    "id": str(uuid.uuid4()),
                    "thread_id": thread_id,
                    "sender_id": pair[rng.randrange(2)],
                    "body": f"bench message {n}",
                    "is_deleted_by_sender": False,
                    "created_at": now - SPREAD * rng.random(),
                }
            )
        async with engine.begin() as conn:
            await conn.execute(insert(ThreadMessage), rows)

    added = total_rows - existing
    if added:
        await vacuum_analyze(engine)
    return {"thread_ids": [t for t, _ in thread_ids], "existing": existing, "added": added}


async def main():
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("--rows", type=int, required=True)
    parser.add_argument("--threads", type=int, default=2)
    parser.add_argument("--distribution", choices=("even", "zipf"), default="even")
    args = parser.parse_args()

    url = bench_url(args.threads, args.distribution)
    engine = await ensure_database(url)
    try:
        result = await seed(engine, args.rows, args.threads, args.distribution)
    finally:
        await engine.dispose()
    print(json.dumps({"database": url.database, "rows": args.rows, "threads": args.threads,
                      "existing": result["existing"], "added": result["added"]}))


if __name__ == "__main__":
    asyncio.run(main())

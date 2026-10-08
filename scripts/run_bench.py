"""
Benchmarks for the claims in README.md, run against an isolated benchmark database (see seed_bench.py).

    python scripts/run_bench.py index --rows 100000 [--threads 1000] [--distribution zipf] --out <report.json>
    python scripts/run_bench.py endpoint --rows 100000 [--threads 1000] [--distribution zipf] [--as-is] --out <report.json>
    python scripts/run_bench.py counters --rows 100000 [--threads 1000] [--distribution zipf] --out <report.json>
    python scripts/run_bench.py dedup [--rounds 10] [--pool-size 60] --out <report.json>
    python scripts/run_bench.py dedup-http --url http://localhost:8099 [--rounds 10] --out <report.json>
    python scripts/run_bench.py reset [--threads 1000] [--distribution zipf]

Each subcommand merges its section into the JSON report at --out and prints the same section as one JSON line.
--label adds a suffix to the report key, so repeated runs are kept side by side.
"""
import argparse
import asyncio
import json
import os
import platform
import statistics
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import redis.asyncio as redis
import sqlalchemy
from sqlalchemy import func, inspect, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import seed_bench  # noqa: E402
from app.models import Thread, ThreadMessage  # noqa: E402
from app.services import participant_hash  # noqa: E402

# Logical database 15 keeps benchmark keys away from the development data in database 0.
DEFAULT_REDIS_URL = "redis://:redispassword@localhost:56379/15"
# The composite index app/models.py declares (migration a1c4e7d92b35). The A/B test drops and recreates
# this exact index, so its "before" state really has no (thread_id, created_at) index.
INDEX_NAME = "ix_thread_messages_thread_created"
PAGE_SIZE = 50
WARMUP = 20
SERVER_RUNS = 25


def redis_url():
    return os.environ.get("BENCH_REDIS_URL", DEFAULT_REDIS_URL)


def composite_index():
    table = ThreadMessage.__table__
    return next(index for index in table.indexes if index.name == INDEX_NAME)


def read_query(thread_id):
    # The exact statement read_thread_messages runs for page 1 (app/routes.py).
    return (
        select(ThreadMessage)
        .where(
            ThreadMessage.thread_id == thread_id,
            ThreadMessage.is_deleted_by_sender == False,  # noqa: E712
        )
        .order_by(ThreadMessage.created_at.asc())
        .offset(0)
        .limit(PAGE_SIZE)
    )


def count_query(thread_id):
    # The COUNT read_thread_messages runs on every page fetch (app/routes.py).
    return select(func.count(ThreadMessage.id)).where(
        ThreadMessage.thread_id == thread_id,
        ThreadMessage.is_deleted_by_sender == False,  # noqa: E712
    )


def summarize(samples, unit):
    ordered = sorted(samples)
    p95 = statistics.quantiles(ordered, n=20, method="inclusive")[18] if len(ordered) > 1 else ordered[0]
    return {
        "unit": unit,
        "iterations": len(samples),
        "mean": round(statistics.fmean(ordered), 4),
        "p50": round(statistics.median(ordered), 4),
        "p95": round(p95, 4),
        "min": round(ordered[0], 4),
        "max": round(ordered[-1], 4),
    }


async def time_orm_query(engine, stmt, iterations):
    samples = []
    async with AsyncSession(engine) as session:
        for _ in range(WARMUP):
            (await session.execute(stmt)).scalars().all()
            session.expunge_all()
        for _ in range(iterations):
            start = time.perf_counter()
            (await session.execute(stmt)).scalars().all()
            samples.append((time.perf_counter() - start) * 1000)
            session.expunge_all()
    return summarize(samples, "ms")


async def time_scalar_query(engine, stmt, iterations):
    samples = []
    async with engine.connect() as conn:
        for _ in range(WARMUP):
            await conn.execute(stmt)
        for _ in range(iterations):
            start = time.perf_counter()
            (await conn.execute(stmt)).scalar_one()
            samples.append((time.perf_counter() - start) * 1000)
    return summarize(samples, "ms")


def literal_sql(stmt):
    return stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})


async def explain(conn, sql, options):
    # EXPLAIN has no Core construct.
    raw = (await conn.execute(text(f"EXPLAIN ({options}) {sql}"))).scalar_one()
    return (json.loads(raw) if isinstance(raw, str) else raw)[0]


async def server_time(engine, stmt):
    # Execution time measured inside Postgres. TIMING OFF drops the per-node clock calls that inflate EXPLAIN ANALYZE.
    sql = literal_sql(stmt)
    samples = []
    async with engine.connect() as conn:
        for _ in range(WARMUP):
            await explain(conn, sql, "ANALYZE, TIMING OFF, FORMAT JSON")
        for _ in range(SERVER_RUNS):
            samples.append((await explain(conn, sql, "ANALYZE, TIMING OFF, FORMAT JSON"))["Execution Time"])
    return summarize(samples, "ms")


async def query_plan(engine, stmt):
    async with engine.connect() as conn:
        node = (await explain(conn, literal_sql(stmt), "FORMAT JSON"))["Plan"]
    chain = []
    while node:
        label = node["Node Type"]
        if "Index Name" in node:
            label += f" using {node['Index Name']}"
        chain.append(label)
        node = (node.get("Plans") or [None])[0]
    return " -> ".join(chain)


async def server_version(engine):
    async with engine.connect() as conn:
        # SHOW has no Core construct.
        return (await conn.execute(text("SHOW server_version"))).scalar_one()


async def thread_size(engine, thread_id):
    async with engine.connect() as conn:
        stmt = select(func.count()).select_from(ThreadMessage).where(ThreadMessage.thread_id == thread_id)
        return (await conn.execute(stmt)).scalar_one()


async def pick_targets(engine, distribution):
    async with engine.connect() as conn:
        stmt = (
            select(ThreadMessage.thread_id, func.count().label("n"))
            .group_by(ThreadMessage.thread_id)
            .order_by(func.count().desc(), ThreadMessage.thread_id)
        )
        sizes = (await conn.execute(stmt)).all()
    if distribution == "even":
        return {"thread": sizes[0][0]}
    return {"largest": sizes[0][0], "median": sizes[len(sizes) // 2][0]}


async def thread_size_stats(engine):
    async with engine.connect() as conn:
        stmt = select(func.count()).select_from(ThreadMessage).group_by(ThreadMessage.thread_id)
        sizes = sorted((await conn.execute(stmt)).scalars().all())
    return {
        "threads_with_messages": len(sizes),
        "smallest": sizes[0],
        "median": sizes[len(sizes) // 2],
        "p99": sizes[min(len(sizes) - 1, int(len(sizes) * 0.99))],
        "largest": sizes[-1],
    }


async def set_index(engine, present):
    index = composite_index()
    async with engine.begin() as conn:
        if present:
            await conn.run_sync(index.create, checkfirst=True)
        else:
            await conn.run_sync(index.drop, checkfirst=True)
    await seed_bench.analyze(engine)


def improvement(before, before_again, after, stat):
    # Compare against the faster of the two "before" runs, the conservative choice.
    best = min(before[stat], before_again[stat])
    return {"pct": round((best - after[stat]) / best * 100, 1), "speedup": round(best / after[stat], 1)}


def write_section(out, section, value, key=None):
    path = Path(out)
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if key is None:
        data[section] = value
    else:
        data.setdefault(section, {})[key] = value
    data["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    print(json.dumps({section: {key: value} if key else value}))


def report_key(args):
    key = f"{args.rows}_rows_{args.threads}_threads_{args.distribution}"
    return f"{key}_{args.label}" if args.label else key


async def record_environment(engine, out):
    write_section(out, "environment", {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "sqlalchemy": sqlalchemy.__version__,
        "postgres": await server_version(engine),
        "client_location": os.environ.get("BENCH_CLIENT_LOCATION", "host"),
        "cpus": os.cpu_count(),
    })


async def seeded_engine(args):
    url = seed_bench.bench_url(args.threads, args.distribution)
    engine = await seed_bench.ensure_database(url)
    await seed_bench.seed(engine, args.rows, args.threads, args.distribution)
    return url, engine


async def bench_index(args):
    url, engine = await seeded_engine(args)
    try:
        targets = await pick_targets(engine, args.distribution)
        statements = {name: read_query(thread_id) for name, thread_id in targets.items()}

        async def measure():
            return {
                name: {
                    "client": await time_orm_query(engine, stmt, args.iterations),
                    "server": await server_time(engine, stmt),
                    "plan": await query_plan(engine, stmt),
                }
                for name, stmt in statements.items()
            }

        # before -> after -> before again, so cache warmth and background work can't favour one side.
        await set_index(engine, False)
        before = await measure()
        await set_index(engine, True)
        after = await measure()
        await set_index(engine, False)
        before_again = await measure()

        per_target = {}
        for name, thread_id in targets.items():
            per_target[name] = {
                "rows_in_thread": await thread_size(engine, thread_id),
                "client_before": before[name]["client"],
                "client_after": after[name]["client"],
                "client_before_again": before_again[name]["client"],
                "server_before": before[name]["server"],
                "server_after": after[name]["server"],
                "server_before_again": before_again[name]["server"],
                "plan_before": before[name]["plan"],
                "plan_after": after[name]["plan"],
                "client_improvement_mean": improvement(before[name]["client"], before_again[name]["client"],
                                                       after[name]["client"], "mean"),
                "server_improvement_p50": improvement(before[name]["server"], before_again[name]["server"],
                                                      after[name]["server"], "p50"),
            }
        result = {
            "database": url.database,
            "total_rows": args.rows,
            "threads": args.threads,
            "distribution": args.distribution,
            "thread_sizes": await thread_size_stats(engine),
            "query": f"route page 1: filter thread_id + is_deleted_by_sender, ORDER BY created_at, LIMIT {PAGE_SIZE}",
            "targets": per_target,
            "note": "client = wall time through SQLAlchemy ORM and asyncpg; server = EXPLAIN (ANALYZE, TIMING OFF) "
                    "execution time inside Postgres. Improvements use the faster before run.",
        }
        await record_environment(engine, args.out)
    finally:
        await engine.dispose()
    write_section(args.out, "index_benchmark", result, key=report_key(args))


async def bench_endpoint(args):
    url, engine = await seeded_engine(args)
    targets = await pick_targets(engine, args.distribution)
    await record_environment(engine, args.out)

    # app.database builds its engine from DATABASE_URL at import time, so point it at the benchmark database first.
    os.environ["DATABASE_URL"] = url.render_as_string(hide_password=False)
    import httpx
    from app import database
    from app.main import app

    # ASGITransport skips lifespan, so connect the Redis client the read route resets ourselves.
    database.redis_client = redis.from_url(redis_url(), decode_responses=True)

    async def measure(thread_id):
        samples = []
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://bench") as client:
            path = f"/threads/{thread_id}/messages"
            params = {"page": 1, "page_size": PAGE_SIZE}
            for _ in range(WARMUP):
                (await client.get(path, params=params)).raise_for_status()
            for _ in range(args.iterations):
                start = time.perf_counter()
                response = await client.get(path, params=params)
                samples.append((time.perf_counter() - start) * 1000)
                response.raise_for_status()
        return summarize(samples, "ms")

    if args.as_is:
        # Measure the schema exactly as app/models.py builds it: no benchmark index added or dropped.
        try:
            async with engine.connect() as conn:
                indexes = await conn.run_sync(
                    lambda sync_conn: sorted(i["name"] for i in inspect(sync_conn).get_indexes("thread_messages"))
                )
            per_target = {
                name: {"rows_in_thread": await thread_size(engine, thread_id), "as_is": await measure(thread_id)}
                for name, thread_id in targets.items()
            }
        finally:
            await database.redis_client.delete(*(f"unread:{thread_id}" for thread_id in targets.values()))
            await database.redis_client.aclose()
            await database.engine.dispose()
            await engine.dispose()
        result = {
            "database": url.database,
            "total_rows": args.rows,
            "threads": args.threads,
            "distribution": args.distribution,
            "thread_messages_indexes": indexes,
            "request": f"GET /threads/{{id}}/messages?page=1&page_size={PAGE_SIZE} in-process, schema as built by the app",
            "targets": per_target,
        }
        write_section(args.out, "endpoint_as_is", result, key=report_key(args))
        return

    try:
        per_target = {}
        await set_index(engine, False)
        before = {name: await measure(thread_id) for name, thread_id in targets.items()}
        await set_index(engine, True)
        after = {name: await measure(thread_id) for name, thread_id in targets.items()}
        await set_index(engine, False)
        before_again = {name: await measure(thread_id) for name, thread_id in targets.items()}
        for name, thread_id in targets.items():
            per_target[name] = {
                "rows_in_thread": await thread_size(engine, thread_id),
                "before": before[name],
                "after": after[name],
                "before_again": before_again[name],
                "improvement_mean": improvement(before[name], before_again[name], after[name], "mean"),
                "improvement_p95": improvement(before[name], before_again[name], after[name], "p95"),
            }
    finally:
        await database.redis_client.delete(*(f"unread:{thread_id}" for thread_id in targets.values()))
        await database.redis_client.aclose()
        await database.engine.dispose()
        await engine.dispose()

    result = {
        "database": url.database,
        "total_rows": args.rows,
        "threads": args.threads,
        "distribution": args.distribution,
        "request": f"GET /threads/{{id}}/messages?page=1&page_size={PAGE_SIZE} in-process (thread lookup, COUNT, "
                   "page query, Redis reset, JSON serialisation)",
        "targets": per_target,
    }
    write_section(args.out, "endpoint_benchmark", result, key=report_key(args))


async def bench_counters(args):
    client = redis.from_url(redis_url(), decode_responses=True)
    key = f"bench:unread:{uuid.uuid4()}"
    samples = []
    try:
        for _ in range(WARMUP):
            await client.incr(key)
        for _ in range(args.iterations):
            start = time.perf_counter()
            await client.incr(key)
            await client.get(key)
            samples.append((time.perf_counter() - start) * 1_000_000)
    finally:
        await client.delete(key)
        await client.aclose()
    redis_result = summarize(samples, "us")

    url, engine = await seeded_engine(args)
    try:
        await record_environment(engine, args.out)
        targets = await pick_targets(engine, args.distribution)
        await set_index(engine, False)
        db = {}
        for name, thread_id in targets.items():
            db[name] = {
                "rows_counted": await thread_size(engine, thread_id),
                "client": await time_scalar_query(engine, count_query(thread_id), args.iterations),
                "server": await server_time(engine, count_query(thread_id)),
                "plan": await query_plan(engine, count_query(thread_id)),
            }
    finally:
        await engine.dispose()

    result = {
        "database": url.database,
        "total_rows": args.rows,
        "threads": args.threads,
        "distribution": args.distribution,
        "redis_incr_get_client": redis_result,
        "db_count": db,
        "note": "Redis sample = one INCR plus one GET round trip. COUNT runs without the composite index, "
                "as in the current schema.",
    }
    write_section(args.out, "counters", result, key=report_key(args))


def round_summary(rounds, concurrency):
    total = sum(r["requests"] for r in rounds)
    return {
        "rounds": len(rounds),
        "concurrency": concurrency,
        "total_requests": total,
        "rounds_with_exactly_one_row": sum(1 for r in rounds if r["thread_rows_for_pair"] == 1),
        "duplicate_rows": sum(max(r["thread_rows_for_pair"] - 1, 0) for r in rounds),
        "rounds_with_one_unique_id": sum(1 for r in rounds if r["unique_thread_ids"] == 1),
        "non_2xx_or_errors": sum(r["requests"] - (r["created_true"] + r["created_false"]) for r in rounds),
        "existing_thread_returned_pct": round(sum(r["created_false"] for r in rounds) / total * 100, 1),
        "mean_round_wall_ms": round(statistics.fmean(r["wall_ms"] for r in rounds), 1),
        "note": "created:false means the INSERT hit the unique constraint and the existing thread came back; "
                "it is (n-1)/n whenever dedup works. The dedup proof is one row and one unique id per round.",
        "per_round": rounds,
    }


async def fire_round(client, path_prefix, concurrency, count_rows):
    a, b = f"dedup-a-{uuid.uuid4()}", f"dedup-b-{uuid.uuid4()}"
    gate = asyncio.Event()

    async def one(i):
        sender, recipient = (a, b) if i % 2 == 0 else (b, a)
        await gate.wait()
        return await client.post(f"{path_prefix}/threads", params={"sender_id": sender},
                                 json={"with_user_id": recipient})

    # Every request waits on one gate, so all of them are released in the same event-loop tick.
    tasks = [asyncio.create_task(one(i)) for i in range(concurrency)]
    await asyncio.sleep(0)
    start = time.perf_counter()
    gate.set()
    responses = await asyncio.gather(*tasks, return_exceptions=True)
    elapsed_ms = (time.perf_counter() - start) * 1000

    ok = [r for r in responses if not isinstance(r, Exception)]
    bodies = [r.json() for r in ok if r.status_code < 300]
    return {
        "requests": concurrency,
        "transport_errors": sum(1 for r in responses if isinstance(r, Exception)),
        "non_2xx": sum(1 for r in ok if r.status_code >= 300),
        "status_codes": {str(code): sum(1 for r in ok if r.status_code == code)
                         for code in sorted({r.status_code for r in ok})},
        "errors": [repr(r) for r in responses if isinstance(r, Exception)][:5],
        "unique_thread_ids": len({body["id"] for body in bodies}),
        "created_true": sum(1 for body in bodies if body["created"]),
        "created_false": sum(1 for body in bodies if not body["created"]),
        "thread_rows_for_pair": await count_rows(participant_hash(a, b)),
        "wall_ms": round(elapsed_ms, 1),
    }


def row_counter(engine):
    async def count_rows(phash):
        async with engine.connect() as conn:
            stmt = select(func.count()).select_from(Thread).where(Thread.participant_hash == phash)
            return (await conn.execute(stmt)).scalar_one()
    return count_rows


async def bench_dedup(args):
    url = seed_bench.bench_url(2)
    check_engine = await seed_bench.ensure_database(url)

    os.environ["DATABASE_URL"] = url.render_as_string(hide_password=False)
    import httpx
    from app import database
    from app.main import app

    if args.pool_size:
        # A pool as large as the burst, so every request holds its own connection and the race is real.
        await database.engine.dispose()
        database.engine = create_async_engine(url, pool_size=args.pool_size, max_overflow=0)
        database.AsyncSessionLocal.configure(bind=database.engine)

    rounds = []
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://bench") as client:
            for _ in range(args.rounds):
                rounds.append(await fire_round(client, "", args.concurrency, row_counter(check_engine)))
        pool = database.engine.pool
        pool_info = {"pool_size": pool.size(), "pool_max_overflow": getattr(pool, "_max_overflow", None)}
    finally:
        await database.engine.dispose()
        await check_engine.dispose()

    result = {"database": url.database, "mode": "in-process ASGI, one app instance", **pool_info,
              **round_summary(rounds, args.concurrency)}
    write_section(args.out, "concurrency_dedup", result, key=args.label or f"pool_{pool_info['pool_size']}")


async def bench_dedup_http(args):
    import httpx

    url = seed_bench.bench_url(2)
    check_engine = await seed_bench.ensure_database(url)
    rounds = []
    try:
        limits = httpx.Limits(max_connections=args.concurrency, max_keepalive_connections=args.concurrency)
        async with httpx.AsyncClient(base_url=args.url, limits=limits, timeout=60) as client:
            (await client.get("/health")).raise_for_status()
            for _ in range(args.rounds):
                rounds.append(await fire_round(client, "", args.concurrency, row_counter(check_engine)))
    finally:
        await check_engine.dispose()

    result = {"database": url.database, "mode": f"HTTP to {args.url}, {args.workers} uvicorn worker processes",
              **round_summary(rounds, args.concurrency)}
    write_section(args.out, "concurrency_dedup", result, key=args.label or f"http_{args.workers}_workers")


async def reset(args):
    url = seed_bench.bench_url(args.threads, args.distribution)
    await seed_bench.drop_database(url)
    print(json.dumps({"dropped": url.database}))


def main():
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    def data_args(command, iterations):
        command.add_argument("--rows", type=int, required=True)
        command.add_argument("--threads", type=int, default=2)
        command.add_argument("--distribution", choices=("even", "zipf"), default="even")
        command.add_argument("--iterations", type=int, default=iterations)
        command.add_argument("--label", default="")
        command.add_argument("--out", required=True)

    data_args(sub.add_parser("index", help="page query latency before/after the (thread_id, created_at) index"), 500)
    endpoint = sub.add_parser("endpoint", help="full GET /threads/{id}/messages before/after the index")
    data_args(endpoint, 300)
    endpoint.add_argument("--as-is", action="store_true",
                          help="measure the schema exactly as the app builds it, without toggling the benchmark index")
    data_args(sub.add_parser("counters", help="Redis INCR/GET vs the route's COUNT query"), 1000)

    dedup = sub.add_parser("dedup", help="concurrent POST /threads for one pair, in-process")
    dedup.add_argument("--rounds", type=int, default=1)
    dedup.add_argument("--concurrency", type=int, default=50)
    dedup.add_argument("--pool-size", type=int, default=0, help="replace the app pool (0 keeps the app default)")
    dedup.add_argument("--label", default="")
    dedup.add_argument("--out", required=True)

    dedup_http = sub.add_parser("dedup-http", help="concurrent POST /threads for one pair against a running server")
    dedup_http.add_argument("--url", required=True)
    dedup_http.add_argument("--workers", type=int, required=True, help="worker count of that server, for the report")
    dedup_http.add_argument("--rounds", type=int, default=1)
    dedup_http.add_argument("--concurrency", type=int, default=50)
    dedup_http.add_argument("--label", default="")
    dedup_http.add_argument("--out", required=True)

    drop = sub.add_parser("reset", help="drop the benchmark database")
    drop.add_argument("--threads", type=int, default=2)
    drop.add_argument("--distribution", choices=("even", "zipf"), default="even")

    args = parser.parse_args()
    handlers = {"index": bench_index, "endpoint": bench_endpoint, "counters": bench_counters,
                "dedup": bench_dedup, "dedup-http": bench_dedup_http, "reset": reset}
    try:
        asyncio.run(handlers[args.command](args))
    except Exception as exc:
        print(f"{args.command} failed: {exc!r}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

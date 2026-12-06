"""Seed synthetic data and measure the reconstructed message-read workload."""

import argparse
import hashlib
import json
import os
import platform
import socket
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from reconstruction.service import messages, metadata
from reconstruction.timing import parse_server_timing

ROOT = Path(__file__).resolve().parent
HEAVY = "benchmark-heavy"
SMALL = "benchmark-small"
SIZES = {HEAVY: 50000, SMALL: 100}


def summary(values):
    ordered = sorted(values)
    return {
        "samples": len(values),
        "mean_ms": round(statistics.fmean(values), 3),
        "p50_ms": round(statistics.median(values), 3),
        "p95_ms": round(statistics.quantiles(values, n=20, method="inclusive")[18], 3),
    }


def seed(engine):
    metadata.create_all(engine)
    for index in messages.indexes:
        index.create(engine, checkfirst=True)
    with engine.begin() as conn:
        for thread_id, size in SIZES.items():
            present = conn.execute(
                text("SELECT count(*) FROM reconstruction_messages WHERE thread_id = :thread_id"),
                {"thread_id": thread_id},
            ).scalar_one()
            if present not in (0, size):
                raise RuntimeError(f"Unexpected number of existing benchmark messages for {thread_id}: {present}")
            if present:
                continue
            conn.execute(
                text("INSERT INTO reconstruction_threads (id, participant_hash) VALUES (:id, :hash)"),
                {"id": thread_id, "hash": hashlib.sha256(thread_id.encode()).hexdigest()},
            )
            conn.execute(
                text("""
                    INSERT INTO reconstruction_messages
                        (id, thread_id, sender_id, body, created_at, is_deleted_by_sender)
                    SELECT md5(:thread_id || n::text), :thread_id, 'sender',
                           'synthetic message', timestamp '2024-01-01' + n * interval '1 second', false
                    FROM generate_series(1, :size) AS n
                """),
                {"thread_id": thread_id, "size": size},
            )
        conn.execute(text("ANALYZE reconstruction_messages"))


def postgres_measurements(engine, thread_id, iterations):
    statements = {
        "count": """
            SELECT count(*) FROM reconstruction_messages
            WHERE thread_id = :thread_id AND is_deleted_by_sender IS FALSE
        """,
        "page": """
            SELECT id, sender_id, body, created_at FROM reconstruction_messages
            WHERE thread_id = :thread_id AND is_deleted_by_sender IS FALSE
            ORDER BY created_at LIMIT 50 OFFSET 0
        """,
    }
    results = {}
    with engine.connect() as conn:
        for label, sql in statements.items():
            samples = []
            plan = None
            for _ in range(iterations):
                plan = conn.execute(
                    text("EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) " + sql),
                    {"thread_id": thread_id},
                ).scalar_one()[0]
                samples.append(plan["Execution Time"])
            results[label] = summary(samples)
            results[label]["plan"] = plan["Plan"]
    return results


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def fetch_page(client, thread_id, size):
    start = time.perf_counter()
    response = client.get(f"/threads/{thread_id}/messages")
    elapsed = (time.perf_counter() - start) * 1000
    response.raise_for_status()
    data = response.json()
    if data["total"] != size or len(data["messages"]) != 50:
        raise RuntimeError(f"Incorrect response for {thread_id}")
    return elapsed, response


def measure_concurrent(base_url, concurrency, total_requests):
    """Send ``total_requests`` reads per thread from ``concurrency`` parallel clients."""
    results = {}
    for thread_id, size in SIZES.items():
        clients = [httpx.Client(base_url=base_url, timeout=60) for _ in range(concurrency)]
        try:
            for client in clients:
                fetch_page(client, thread_id, size)
            per_client = total_requests // concurrency

            def worker(client):
                return [fetch_page(client, thread_id, size)[0] for _ in range(per_client)]

            start = time.perf_counter()
            with ThreadPoolExecutor(concurrency) as pool:
                samples = [value for chunk in pool.map(worker, clients) for value in chunk]
            wall = time.perf_counter() - start
        finally:
            for client in clients:
                client.close()
        results[thread_id] = summary(samples)
        results[thread_id]["concurrency"] = concurrency
        results[thread_id]["throughput_rps"] = round(len(samples) / wall, 2)
    return results


def measure_http(iterations, concurrency, concurrent_requests):
    port = free_port()
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "reconstruction.service:app_from_env",
         "--factory", "--host", "127.0.0.1", "--port", str(port),
         "--log-level", "error", "--no-access-log"],
        cwd=ROOT.parent,
    )
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10) as client:
            for _ in range(100):
                if server.poll() is not None:
                    raise RuntimeError(f"Benchmark server exited with {server.returncode}")
                try:
                    client.get("/openapi.json").raise_for_status()
                    break
                except httpx.ConnectError:
                    time.sleep(0.1)
            else:
                raise RuntimeError("Benchmark server did not start")

            results = {}
            for thread_id, size in SIZES.items():
                samples = []
                server_parts = {"connect": [], "db": [], "other": []}
                for iteration in range(iterations + 10):
                    elapsed, response = fetch_page(client, thread_id, size)
                    if iteration >= 10:
                        samples.append(elapsed)
                        timing = parse_server_timing(response.headers["Server-Timing"])
                        server_parts["connect"].append(timing["connect"])
                        server_parts["db"].append(timing["db"])
                        server_parts["other"].append(timing["total"] - timing["connect"] - timing["db"])
                results[thread_id] = summary(samples)
                results[thread_id]["server_timing"] = {key: summary(values) for key, values in server_parts.items()}
            concurrent = measure_concurrent(f"http://127.0.0.1:{port}", concurrency, concurrent_requests)
            return results, concurrent
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--iterations", type=int, default=50)
    parser.add_argument("--concurrency", type=int, default=10)
    parser.add_argument("--concurrent-requests", type=int, default=200)
    args = parser.parse_args()
    if args.iterations < 20:
        parser.error("--iterations must be at least 20")
    if args.concurrency < 1 or args.concurrent_requests < 20 * args.concurrency:
        parser.error("--concurrent-requests must be at least 20 per concurrent client")
    url = os.environ["RECONSTRUCTION_DATABASE_URL"]
    engine = create_engine(url, poolclass=NullPool)
    try:
        seed(engine)
        with engine.connect() as conn:
            postgres_version = conn.exec_driver_sql("SHOW server_version").scalar_one()
        sequential, concurrent = measure_http(args.iterations, args.concurrency, args.concurrent_requests)
        result = {
            "environment": {
                "python": platform.python_version(),
                "platform": platform.platform(),
                "postgres": postgres_version,
                "service_sha256": hashlib.sha256((ROOT / "service.py").read_bytes()).hexdigest(),
                "description": "local HTTP and PostgreSQL; synthetic messages; sequential requests, then a fixed number of concurrent clients",
            },
            "thread_sizes": SIZES,
            "http": sequential,
            "concurrent_http": concurrent,
            "postgres": {key: postgres_measurements(engine, key, args.iterations) for key in SIZES},
        }
        args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({key: result[key] for key in ("thread_sizes", "http", "concurrent_http")}, indent=2))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()

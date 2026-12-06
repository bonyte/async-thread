# Messaging service reconstruction

This is a new, controlled reconstruction, not the original project history.
It explores a synchronous prototype first and adds async database access,
connection pooling, and a message index in version 4. It does not replace the
existing application.

The experiments use a separate PostgreSQL database and synthetic messages.
Results are observations from the experiment, not measurements from a past
development session or production workload.

Install the project's dependencies and the additional dependency in
`reconstruction/requirements.txt`. Set `RECONSTRUCTION_DATABASE_URL` to a
dedicated PostgreSQL database before running the service or benchmarks.
Never point the experiments at a database containing data you need to keep.

The reconstructed service reproduces thread creation and message send/read,
including page counts, but deliberately omits Redis unread counters and the
original ORM. It is not a full replacement for the existing API. Version 1
uses synchronous SQLAlchemy with a new connection per operation and no
message lookup index.

Run `python -m reconstruction.benchmark --out reconstruction/results-v1.json`
from the repository root. The benchmark creates its own tables and synthetic
rows in the configured database. It records sequential HTTP latency and
PostgreSQL execution times for the count and first-page queries separately.
It does not measure Redis, production traffic, or concurrency.

## Recorded results

All runs: Windows 11, Python 3.12.4, PostgreSQL 15.19 in a local Docker
container, 10 warm-up and 50 measured sequential requests per thread, first
page of 50 messages. "Count DB" and "Page DB" are separate `EXPLAIN ANALYZE`
execution times; they are not a breakdown of the HTTP time.

| Version | Run | Thread | HTTP mean | HTTP p50 | HTTP p95 | Count DB mean | Page DB mean |
|---|---|---|---:|---:|---:|---:|---:|
| 1 | first | 50,000 | 149.2 ms | 136.5 ms | 226.4 ms | 18.1 ms | 36.5 ms |
| 1 | repeat | 50,000 | 115.2 ms | 103.2 ms | 180.1 ms | 14.9 ms | 33.2 ms |
| 1 | first | 100 | 150.9 ms | 140.5 ms | 258.0 ms | 10.9 ms | 12.5 ms |
| 1 | repeat | 100 | 88.5 ms | 85.9 ms | 115.9 ms | 18.9 ms | 12.3 ms |
| 2 | first | 50,000 | 109.1 ms | 103.9 ms | 139.0 ms | 18.1 ms | 48.3 ms |
| 2 | repeat | 50,000 | 107.0 ms | 101.0 ms | 143.3 ms | 16.9 ms | 27.8 ms |
| 2 | first | 100 | 100.3 ms | 94.8 ms | 148.4 ms | 23.7 ms | 17.9 ms |
| 2 | repeat | 100 | 94.3 ms | 82.9 ms | 132.8 ms | 11.2 ms | 15.0 ms |

Version 2 adds input validation and sender soft-delete but does not change the
read path, so its read latency is expected to match version 1 within noise.
Both thread sizes scan the whole messages table because there is no index on
`thread_id`, which is why the 100-message thread is not much faster. The small
thread's HTTP latency is far above its query times, so a large share of each
request is spent outside query execution; version 3 instruments that.

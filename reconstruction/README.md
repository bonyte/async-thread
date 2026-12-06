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

### Version 3: where request time goes

Version 3 adds a `Server-Timing` header to every response, recording time
spent opening database connections (`connect`), executing statements and
fetching their rows (`db`), and the request's total. The benchmark summarizes
these per request and adds a concurrent phase: 10 clients sending 200 reads
per thread. The middleware itself adds some overhead, so version 3+ HTTP
times are not strictly comparable with versions 1–2.

| Run | Thread | HTTP mean | HTTP p95 | Connect mean | Statements mean | Other mean | 10-client mean | 10-client p95 | Throughput |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| first | 50,000 | 101.0 ms | 129.1 ms | 32.0 ms | 55.9 ms | 10.0 ms | 292.9 ms | 480.4 ms | 33.0 req/s |
| repeat | 50,000 | 142.2 ms | 205.1 ms | 47.9 ms | 75.7 ms | 14.2 ms | 345.6 ms | 489.2 ms | 27.7 req/s |
| first | 100 | 94.6 ms | 139.7 ms | 34.4 ms | 45.3 ms | 11.4 ms | 289.5 ms | 419.6 ms | 33.4 req/s |
| repeat | 100 | 110.2 ms | 136.5 ms | 49.5 ms | 42.5 ms | 13.7 ms | 284.6 ms | 390.8 ms | 33.7 req/s |

"Statements" covers the three statements a read makes (thread lookup, count,
page), including client-server round trips. "Other" is total minus connect
and statements: routing, validation and serialization.

Observations from these runs:

- Each read opens a new PostgreSQL connection (`NullPool`); opening it took
  roughly a third of the server-side time.
- The count and page queries filter out 50,000 rows with a sequential scan
  for both threads, and the page query sorts the remainder. That is why the
  100-message thread costs nearly as much as the 50,000-message thread.
- With 10 clients, latency roughly triples while throughput stays near 30
  requests/second: requests queue rather than run in parallel.
- Run-to-run variation is large (for example, a 41% higher HTTP mean in the
  heavy repeat run), so differences smaller than that should not be
  attributed to code changes.

### Version 4: index, connection pool, asyncio — measured one at a time

Version 4 adds the three changes in separate commits and benchmarks after
each, so each row shows that change on top of the previous ones. Every row is
50 sequential requests (after 10 warm-ups) plus 200 requests from 10
concurrent clients, per thread. The project's existing `asyncpg` and
`aiosqlite` packages provide the asyncio drivers.

| Step | Run | Thread | HTTP mean | HTTP p95 | Connect | Statements | Other | 10-client mean | Throughput |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|
| v3 baseline | first / repeat | 50,000 | 101.0 / 142.2 ms | 129.1 / 205.1 ms | 32.0 / 47.9 ms | 55.9 / 75.7 ms | 10.0 / 14.2 ms | 292.9 / 345.6 ms | 33.0 / 27.7 req/s |
| v3 baseline | first / repeat | 100 | 94.6 / 110.2 ms | 139.7 / 136.5 ms | 34.4 / 49.5 ms | 45.3 / 42.5 ms | 11.4 / 13.7 ms | 289.5 / 284.6 ms | 33.4 / 33.7 req/s |
| + index | first / repeat | 50,000 | 116.1 / 76.9 ms | 143.8 / 110.5 ms | 55.1 / 31.4 ms | 39.6 / 32.8 ms | 15.9 / 9.6 ms | 429.6 / 209.4 ms | 22.1 / 46.6 req/s |
| + index | first / repeat | 100 | 104.8 / 64.8 ms | 137.1 / 83.0 ms | 57.7 / 34.5 ms | 25.1 / 17.3 ms | 16.7 / 9.7 ms | 253.8 / 164.8 ms | 38.3 / 58.9 req/s |
| + pool | first / repeat | 50,000 | 35.5 / 58.4 ms | 44.9 / 90.5 ms | 0 / 0 ms | 22.8 / 37.4 ms | 10.1 / 17.3 ms | 139.1 / 116.6 ms | 68.9 / 83.1 req/s |
| + pool | first / repeat | 100 | 22.1 / 27.4 ms | 32.1 / 39.0 ms | 0 / 0 ms | 7.9 / 11.2 ms | 11.2 / 13.4 ms | 96.8 / 112.5 ms | 100.2 / 85.8 req/s |
| + asyncio | first / repeat | 50,000 | 49.0 / 54.8 ms | 73.2 / 74.7 ms | 0 / 0 ms | 29.3 / 29.1 ms | 16.4 / 20.9 ms | 207.9 / 274.2 ms | 47.3 / 35.8 req/s |
| + asyncio | first / repeat | 100 | 36.8 / 49.5 ms | 46.4 / 61.8 ms | 0 / 0 ms | 20.4 / 23.3 ms | 13.6 / 21.3 ms | 155.1 / 202.3 ms | 62.9 / 48.0 req/s |

PostgreSQL execution times (`EXPLAIN ANALYZE`, 50 samples) for the first-page
query fell from 12–54 ms (sequential scan of 50,000 rows plus sort) to about
0.1 ms (index scan) for both threads. The count fell to about 0.1–0.2 ms for
the 100-message thread; for the 50,000-message thread it remains a 12–21 ms
sequential scan, because every row in the table belongs to that thread.

Because the asyncio result went against expectations, the pooled synchronous
and asyncio services were then run alternately, twice each, against the same
database (`results-v4-interleaved-*.json`; each file's `service_sha256`
identifies the code measured):

| Run | Thread | HTTP mean | Statements | 10-client mean | Throughput |
|---|---|---:|---:|---:|---:|
| pool (sync) 1 | 50,000 | 49.8 ms | 27.5 ms | 162.6 ms | 57.8 req/s |
| asyncio 1 | 50,000 | 50.0 ms | 24.8 ms | 285.5 ms | 34.5 req/s |
| pool (sync) 2 | 50,000 | 45.4 ms | 23.9 ms | 168.0 ms | 57.4 req/s |
| asyncio 2 | 50,000 | 52.4 ms | 25.9 ms | 280.5 ms | 35.0 req/s |
| pool (sync) 1 | 100 | 29.5 ms | 8.9 ms | 169.7 ms | 57.1 req/s |
| asyncio 1 | 100 | 59.8 ms | 30.2 ms | 196.5 ms | 49.8 req/s |
| pool (sync) 2 | 100 | 26.7 ms | 8.3 ms | 141.4 ms | 68.2 req/s |
| asyncio 2 | 100 | 46.6 ms | 22.3 ms | 195.4 ms | 49.9 req/s |

### What the measurements support

- In versions 1–3, the read path's time went mostly to the database: opening
  a new connection per request and running statements that scanned the whole
  messages table. Query plans and per-request timings both show this.
- The index removed the scans and sort from the page query (about 0.1 ms in
  PostgreSQL), but request latency barely moved in these runs, because
  connection setup and round trips still dominated.
- Connection pooling then gave the largest change in this setup: connect time
  went to zero, sequential latency fell by roughly half or more, and
  concurrent throughput roughly doubled.
- Switching to asyncio did **not** improve this workload. In interleaved runs
  it had lower concurrent throughput than the pooled synchronous service, and
  higher statement time for the small thread. The cause was not isolated;
  plausible contributors include asyncpg's prepared-statement round trips, a
  single event loop on Windows, and the sync service already overlapping
  database I/O in its 40-thread pool. Asyncio may still help with much
  higher concurrency or slow I/O, which this benchmark does not test.
- The remaining heavy-thread cost is counting 50,000 rows per read; a stored
  or cached count would address it and was not part of this experiment.

### Limitations

Single machine, PostgreSQL in Docker Desktop on Windows, one uvicorn worker,
synthetic data in two threads only, no Redis, no writes during reads, and
50–200 samples per measurement. Run-to-run variation was often 30–50%, so
only differences that recur across runs, like the pooling and asyncio
results above, are worth acting on. These are new measurements from a
reconstruction, not measurements from the original project's history or
production.

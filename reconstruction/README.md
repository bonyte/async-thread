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

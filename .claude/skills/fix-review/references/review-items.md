# REVIEW[HIGH] items: dependencies, proof and order

Line numbers drift as code changes, so find items with `git grep -n "REVIEW\[HIGH\]"`. The IDs below are only for this file. When an item has been fixed (its REVIEW comment is gone), skip it.

## Recommended order (follows the 5-day rework plan)

| # | ID | Item | Depends on | Plan day |
|---|---|---|---|---|
| 1 | F1 | Alembic instead of `create_all` | n/a | Day 1 |
| 2 | F2 | Tests on Postgres instead of SQLite | n/a (Docker stack exists) | Day 1 |
| 3 | D1 | Timestamps from app clocks / without a timezone | F1 | Day 1 |
| 4 | D2+S1 | Store participants; fixes the hash collision | F1 | Day 2 |
| 5 | T1 | Real concurrency test | F2 | Day 2 |
| 6 | D3a+T2 | Per-thread `sequence`; ordering test via the endpoint | F1 | Day 2 |
| 7 | A3 | Idempotent send (`client_message_id`) | F1 (D3b column) | Day 3 |
| 8 | A4 | Redis write after commit must not fail the request | n/a | Day 3 |
| 9 | A5+A6 | Per-user unread counts with a DB read pointer; fixes the lost update | D2, D3a | Day 3 |
| 10 | A1+A2 | JWT auth + 404 for non-participants | D2 | Day 3 |

**Quick wins with no dependencies,** if the user wants something small first: **A4**, and the length-validation half of **A3b** (an empty or oversized `body` should return 422). Both are real bugs, testable through the endpoint, and need no schema change.

## Items

### F1. `create_all` instead of migrations (`app/main.py`, lifespan)
- **Bug:** schema changes can't be applied to existing databases, and several instances race to run DDL.
- **Proof:** a test that runs Alembic's `upgrade head` against a fresh database and asserts that the `threads` and `thread_messages` tables exist. Mark it xfail; it fails now because there's no Alembic config. Add a `downgrade base` → `upgrade head` round trip once it passes.
- **Fix:** `alembic init -t async alembic`; point `env.py` at `app.config.DATABASE_URL` and `app.models.Base.metadata`; generate the initial migration from the current models and check it by hand; remove `create_all` from lifespan; add `alembic` to the requirements.

### F2. Tests on SQLite (`tests/conftest.py`)
- **Bug:** SQLite serializes writes, ignores `String(N)` and handles `now()` differently, so the suite can't test the project's concurrency claims.
- **Proof:** this is a test-infrastructure item, so an xfail doesn't fit. Make `TEST_DATABASE_URL` configurable, run the existing suite against Docker Postgres (`postgresql+asyncpg://user:password@localhost:55432/dbname`), and report what changes. Commit as `test:` and say in the report that the proof is "suite runs on Postgres".
- **Fix:** default `TEST_DATABASE_URL` to the Docker Postgres; use a fresh schema per test session; give each request its own session (this also covers the MED note about the shared session).

### D1. Timestamps (`app/models.py`, TimestampMixin)
- **Bug:** `default=datetime.utcnow` overrides `server_default`, timestamps come from app-server clocks, and they have no timezone.
- **Proof:** POST a message, then assert that `created_at` in the response includes a UTC offset (`Z` or `+00:00`). It fails now because the timestamp has no timezone.
- **Fix:** `DateTime(timezone=True)`, `server_default=func.now()`, no Python default, plus a migration. Ordering moves to `sequence` (D3a), so don't try to fix ordering with timestamps.

### D2+S1. Participants not stored (`app/models.py`, Thread) + hash collision (`app/services.py`)
- **Bug S1:** `sorted(["a|b","c"])` and `sorted(["a","b|c"])` both join to `"a|b|c"`, so two different pairs share one thread.
- **Bug D2:** the hash can't be reversed, so the system can't check membership or find a recipient.
- **Proof:** through the endpoint, `POST /threads?sender_id=a|b` with `{"with_user_id":"c"}` and `POST /threads?sender_id=a` with `{"with_user_id":"b|c"}` should return **different** thread ids; today they return the same one. Optionally add a direct `participant_hash` inequality test.
- **Fix, recommended:** `user_low`/`user_high` columns, `UniqueConstraint("user_low","user_high")`, `CheckConstraint("user_low < user_high")` (which also rejects threads with yourself; validate that as a 422 in the API), plus a migration. Keep or drop `participant_hash`, and if you keep it, use length-prefixed encoding. The cheaper fix for S1 alone is length-prefix encoding (`f"{len(a)}:{a}|{len(b)}:{b}"`). It changes every existing hash, so it needs a backfill migration, and it doesn't fix D2. **Ask the user which approach to take** in the Phase 1 report.

### T1. "Race" test is sequential (`tests/test_threads.py`)
- **Bug:** the concurrency claim is untested.
- **Proof:** this is a missing test, not a code bug. The current code probably handles the race correctly, so a real concurrent test may pass straight away, which is fine; say so. Write `tests/test_concurrency.py`: `asyncio.gather` of N (≥ 20) `POST /threads` for the same pair, each request with its **own session**, on **Postgres**. Assert one row and that every response has the same id. Running it on SQLite proves nothing, so skip it there (`pytest.mark.skipif` on the URL). Rename the old test to `test_create_thread_returns_existing_on_duplicate`. No xfail and no Phase 2 unless the test exposes a real bug.

### D3a+T2. Ordering (`app/models.py` missing `sequence`; `tests/test_messages.py` ordering test)
- **Bug:** messages are ordered by `created_at`, which ties within a transaction on Postgres; the ordering test checks a copied ORM query instead of the endpoint.
- **Proof:** an endpoint test: send 3 messages, GET them, and assert each message's `sequence` is 1, 2, 3 in that order. It fails now (there's no `sequence` field).
- **Fix:** add `Thread.last_sequence` and `ThreadMessage.sequence`; assign it in the send transaction with `update(Thread)...values(last_sequence=Thread.last_sequence + 1).returning(...)`; add `UniqueConstraint("thread_id","sequence")` and an index on `(thread_id, sequence)`; order by `sequence`; add a migration; expose `sequence` in `MessageResponse`. Keyset pagination (MED) can follow in its own cycle.

### A3. No idempotency on send (`app/routes.py` send_message; `app/schemas.py` SendMessageRequest)
- **Bug A3a:** a client retry creates a duplicate message.
- **Bug A3b:** an empty or oversized `body` is accepted, and oversized only fails at the database.
- **Proof A3a:** POST the same `client_message_id` twice; assert both responses have the same message `id` and that GET returns one message. It fails now (two messages; pydantic ignores the unknown field).
- **Proof A3b:** an empty body and a 1601-character body should each return 422. Today the empty body returns 201.
- **Fix A3a:** a `client_message_id` column with `UniqueConstraint("thread_id","client_message_id")` and a migration; on IntegrityError, use a savepoint and return the existing message with 200.
- **Fix A3b:** `Field(min_length=1, max_length=1600)`. No schema change, so this can be its own small cycle.

### A4. Redis write after commit (`app/routes.py` send_message)
- **Bug:** if Redis fails after the commit, the client gets a 500 for a message that was saved, retries, and creates a duplicate.
- **Proof:** in the test, swap `app.database.redis_client` for a stub whose `incr` raises `redis.exceptions.ConnectionError`. POST a message and assert the response is 201 and that GET returns the message. It fails now with a 500.
- **Fix:** wrap the Redis call in try/except for `RedisError`, log a warning, and continue. The counter can be rebuilt (A5+A6).

### A5+A6. Unread counts per thread + lost update (`app/routes.py` send/read)
- **Bug:** the key is per thread, the sender's own messages count as unread, either reader resets the count for both, a message arriving between the SELECT and the `SET 0` loses its count, and a GET has side effects.
- **Proof:** A sends 2 messages. Assert B's unread count is 2 and A's is 0. B calls `POST /threads/{id}/read` with `{"up_to_sequence": 1}`, after which B's unread count is 1. Then a GET of the messages leaves the counts unchanged. Expose the counts with a minimal `GET /threads/{id}` (or an inbox endpoint) that returns the caller's `unread_count`.
- **Fix:** per-participant `last_read_sequence` columns plus a migration; unread is `last_sequence - last_read_sequence`; `POST /read`; remove the reset from GET; Redis becomes an optional cache keyed `unread:{thread_id}:{user_id}`, or is dropped. Update `scripts/smoke.py` and the README.

### A1+A2. No auth / no membership check (`app/routes.py`, all three routes)
- **Bug:** `sender_id` comes from the query string, so anyone can act as anyone and read any thread.
- **Proof:** a request with no `Authorization` header should get 401 (it gets 201 now); a third user posting to or reading an A–B thread should get **404, not 403**, so the response doesn't reveal that the thread exists.
- **Fix:** an `app/auth.py` dependency using **PyJWT**, with the secret from settings and no default; replace the `sender_id` query parameter with it; check membership against the participant columns; update every test and `scripts/smoke.py` to send tokens.

### Tests flagged HIGH that resolve with other items
- `tests/test_messages.py` ordering test: resolved by D3a+T2.
- `tests/test_threads.py` race test: resolved by T1.
- `tests/conftest.py` SQLite: resolved by F2.
- `app/schemas.py` MessageResponse fields (`status`, `sequence`, `thread_id`, timezone-aware time): `sequence` comes with D3a and the timestamp with D1. Add `status` ("pending") in its own small cycle, or with A3.

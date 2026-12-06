"""Per-request timing of database connection setup and statement execution.

The totals are reported in a ``Server-Timing`` response header so a client can
see how much of one request was spent opening database connections, executing
statements (including fetching their rows), and everything else.
"""

import time
from contextvars import ContextVar

from sqlalchemy import event
from sqlalchemy.engine import Engine

_current: ContextVar[dict | None] = ContextVar("reconstruction_timings", default=None)


def _add(key: str, seconds: float) -> None:
    timings = _current.get()
    if timings is not None:
        timings[key] = timings.get(key, 0.0) + seconds


def instrument_engine(engine: Engine) -> None:
    """Record connect and statement time for every request using ``engine``."""

    @event.listens_for(engine, "do_connect")
    def _connect_started(dialect, conn_rec, cargs, cparams):
        conn_rec.info["reconstruction_connect_start"] = time.perf_counter()

    @event.listens_for(engine, "connect")
    def _connect_finished(dbapi_connection, conn_rec):
        start = conn_rec.info.pop("reconstruction_connect_start", None)
        if start is not None:
            _add("connect", time.perf_counter() - start)

    @event.listens_for(engine, "before_cursor_execute")
    def _execute_started(conn, cursor, statement, parameters, context, executemany):
        conn.info.setdefault("reconstruction_execute_start", []).append(time.perf_counter())

    @event.listens_for(engine, "after_cursor_execute")
    def _execute_finished(conn, cursor, statement, parameters, context, executemany):
        _add("db", time.perf_counter() - conn.info["reconstruction_execute_start"].pop())


def add_timing_middleware(app) -> None:
    @app.middleware("http")
    async def server_timing(request, call_next):
        timings: dict[str, float] = {}
        token = _current.set(timings)
        start = time.perf_counter()
        try:
            response = await call_next(request)
        finally:
            _current.reset(token)
        total = time.perf_counter() - start
        parts = [f"{key};dur={timings.get(key, 0.0) * 1000:.3f}" for key in ("connect", "db")]
        parts.append(f"total;dur={total * 1000:.3f}")
        response.headers["Server-Timing"] = ", ".join(parts)
        return response


def parse_server_timing(header: str) -> dict[str, float]:
    result = {}
    for part in header.split(","):
        name, _, duration = part.strip().partition(";dur=")
        result[name] = float(duration)
    return result

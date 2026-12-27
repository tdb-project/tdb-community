"""
TDB – DuckDB worker process

Runs one file query at a time for the pool in `tdb.engine.pool`, so SQL that builds
huge values exhausts this process and not the server. Requests arrive on stdin and
answers leave on stdout, each as an 8-byte length and that much JSON.

JSON and not pickle: this process runs the caller's SQL, and a pickle it sent back
could run code in the server.
"""

from __future__ import annotations

import base64
import json
import os
import queue
import shutil
import struct
import sys
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from time import monotonic as time_now
from typing import Any, BinaryIO
from uuid import UUID

import duckdb

# Each worker has its own engine, so several busy sources would otherwise each claim a
# thread per core. At 4, 16 queries across 8 sources matched one shared engine; a single
# query on a 129 MB file took 641 ms against 455 ms with no limit (6 cores).
ENGINE_THREADS = min(4, os.cpu_count() or 4)

_MAX_ERROR_CHARS = 10_000
# A batch starts at one row and grows while rows are small, so wide rows are seldom
# many Python objects at once. The pool's memory limit is what holds in every case.
_SMALL_BATCH_BYTES = 256 * 1024
_NATIVE = frozenset({type(None), bool, int, float, str})


class RefusedError(Exception):
    """DuckDB's own parser read the SQL as something other than one SELECT."""


class OpenError(Exception):
    """The source's file cannot be opened."""


class BusyError(Exception):
    """Another process holds the source's file."""


class TooLargeError(Exception):
    """The result is over the response size limit."""


class DeadlineError(Exception):
    """The query ran past its time limit."""


# ---------------------------------------------------------------------------
# Values on the pipe
# ---------------------------------------------------------------------------


def _tagged(value: Any) -> Any:
    """*value* as JSON. What JSON has no type for becomes a one-key object; a real
    dict is always `{"map": …}`, so data can never be read as a tag."""
    kind = type(value)
    if kind in _NATIVE:
        return value
    if kind is list or kind is tuple:
        return [_tagged(v) for v in value]
    if kind is dict:
        return {"map": [[_tagged(k), _tagged(v)] for k, v in value.items()]}
    if isinstance(value, Decimal):
        return {"decimal": str(value)}
    if isinstance(value, datetime):
        return {"datetime": value.isoformat()}
    if isinstance(value, date):
        return {"date": value.isoformat()}
    if isinstance(value, time):
        return {"time": value.isoformat()}
    if isinstance(value, timedelta):
        return {"interval": [value.days, value.seconds, value.microseconds]}
    if isinstance(value, bytes | bytearray | memoryview):
        return {"bytes": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, UUID):
        return {"uuid": str(value)}
    return str(value)


_READERS: dict[str, Callable[[Any], Any]] = {
    "map": lambda pairs: {tuple(k) if isinstance(k, list) else k: v for k, v in pairs},
    "decimal": Decimal,
    "datetime": datetime.fromisoformat,
    "date": date.fromisoformat,
    "time": time.fromisoformat,
    "interval": lambda v: timedelta(*v),
    "bytes": base64.b64decode,
    "uuid": UUID,
}


def _untagged(obj: dict[str, Any]) -> Any:
    if len(obj) == 1:
        ((tag, value),) = obj.items()
        reader = _READERS.get(tag)
        if reader is not None:
            return reader(value)
    raise ValueError("unexpected object from the engine worker")


def dump_row(row: Sequence[Any]) -> str:
    return json.dumps(
        [v if type(v) in _NATIVE else _tagged(v) for v in row],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def load_rows(data: bytes) -> list[list[Any]]:
    return json.loads(data, object_hook=_untagged)


def write_frame(out: BinaryIO, *parts: bytes) -> None:
    out.write(struct.pack("!Q", sum(map(len, parts))))
    for part in parts:
        out.write(part)
    out.flush()


def read_frame(source: BinaryIO, limit: int | None = None) -> bytes:
    head = source.read(8)
    if len(head) < 8:
        raise EOFError
    size = struct.unpack("!Q", head)[0]
    if limit is not None and size > limit:
        raise EOFError
    data = source.read(size)
    if len(data) < size:
        raise EOFError
    return data


# ---------------------------------------------------------------------------
# Engines
# ---------------------------------------------------------------------------


def lock_engine(
    engine: duckdb.DuckDBPyConnection,
    allowed: list[str],
    request: dict[str, Any],
) -> None:
    """
    Confine *engine* to the files in *allowed*, its memory and its temporary space.

    DuckDB resolves paths written inside the SQL — `read_csv(...)`, `read_text(...)`,
    `glob(...)` — not only the file TDB registers, so `path_is_allowed()` alone confines
    registration and nothing else. External access is therefore off except for these
    files, extension autoloading is off, and the configuration is locked, so a `SET` in
    a query cannot undo any of it. The order of the `SET`s matters: DuckDB refuses to
    change the allowed lists once external access is disabled.
    """
    if allowed:
        engine.execute("SET allowed_paths = ?", [allowed])
    engine.execute("SET allowed_directories = []")
    engine.execute(f"SET threads = {ENGINE_THREADS}")
    engine.execute(f"SET memory_limit = '{int(request['memory_mb'])}MB'")
    # Rows built ahead of the reader. DuckDB counts 16 bytes for a text of any length,
    # so its default of 1 MB held 1.2 GB of 20 KB texts. This setting belongs to one
    # connection and a cursor is another, so queries must run on *engine* itself.
    engine.execute("SET streaming_buffer_size = '32KB'")
    # Always set: a database file's default is a directory beside the file.
    engine.execute("SET temp_directory = ?", [request["spill_dir"]])
    if request["spill_dir"]:
        spill_mb = int(request["spill_mb"])
        engine.execute(f"SET max_temp_directory_size = '{spill_mb}MB'")
    engine.execute("SET autoinstall_known_extensions = false")
    engine.execute("SET autoload_known_extensions = false")
    engine.execute("SET enable_external_access = false")
    engine.execute("SET lock_configuration = true")


@dataclass(frozen=True)
class Kind:
    """How one source type is opened. *keep*: the engine may stay open between
    queries. *prepare* makes the source queryable on a cursor and returns the relation
    it registered, if any."""

    open: Callable[[dict[str, Any]], duckdb.DuckDBPyConnection]
    prepare: Callable[[duckdb.DuckDBPyConnection, dict[str, Any]], Any]
    keep: bool = True


def open_file_engine(request: dict[str, Any]) -> duckdb.DuckDBPyConnection:
    """
    An engine that can read this one file and no other.

    It used to allow the whole data directory, so a source could read every other file
    mounted there (an independent review found it).
    """
    engine = duckdb.connect(":memory:")
    try:
        lock_engine(engine, [request["path"]], request)
    except BaseException:
        engine.close()
        raise
    return engine


def file_kind(read: Callable[[duckdb.DuckDBPyConnection, str], Any]) -> Kind:
    """A source that is one file, exposed as the table `data`."""

    def prepare(cur: duckdb.DuckDBPyConnection, request: dict[str, Any]) -> Any:
        # Via the relation API — no SQL string interpolation needed. A lazy view,
        # re-bound per query, so changes to the file are always picked up.
        relation = read(cur, request["path"])
        cur.register("data", relation)
        return relation

    return Kind(open_file_engine, prepare)


# Errors an edition's own source types raise, sent by name (`tdb.engine.pool.ERRORS`).
NAMED_ERRORS: dict[type[BaseException], str] = {}

KINDS: dict[str, Kind] = {"csv": file_kind(lambda cur, path: cur.read_csv(path))}


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------


class _Deadline:
    """Interrupts the cursor's query once the time is up (0: never)."""

    def __init__(self, cur: duckdb.DuckDBPyConnection, seconds: float) -> None:
        self.fired = False
        self._cur = cur
        self._timer = threading.Timer(seconds, self._fire) if seconds > 0 else None
        if self._timer:
            self._timer.daemon = True
            self._timer.start()

    def _fire(self) -> None:
        self.fired = True
        self._cur.interrupt()

    def cancel(self) -> None:
        if self._timer:
            self._timer.cancel()


class Worker:
    def __init__(self, out: BinaryIO) -> None:
        self._out = out
        self._engine: duckdb.DuckDBPyConnection | None = None
        self._key: Any = None
        self._cur: duckdb.DuckDBPyConnection | None = None
        self._deadline: _Deadline | None = None
        self._result: Any = None
        self._batch = 1

    def handle(self, request: dict[str, Any]) -> None:
        op = request["op"]
        try:
            head, rows = getattr(self, f"_op_{op}")(request)
        except BaseException as exc:  # noqa: BLE001 — every failure is an answer
            timed_out = self._deadline is not None and self._deadline.fired
            self._finish()
            head, rows = _failure(exc, timed_out), None
            if op == "schema" and head["error"] == "query":
                # No SQL of the caller's ran: the file cannot be read.
                head["error"] = "fault"
        else:
            if op != "start" and op != "fetch":
                self._finish()
        write_frame(self._out, json.dumps(head).encode())
        if rows is not None:
            write_frame(self._out, *rows)

    # -- operations ------------------------------------------------------------------

    def _op_query(self, request: dict[str, Any]) -> tuple[dict, list[bytes]]:
        columns = self._start(request)
        head = {"columns": columns, "types": self._types()}
        return head, self._fetch(request["rows"], request["max_bytes"], fill=True)

    def _op_schema(self, request: dict[str, Any]) -> tuple[dict, None]:
        relation = self._open(request)
        types = [str(t) for t in relation.dtypes]
        return {"columns": list(relation.columns), "types": types}, None

    def _op_check(self, request: dict[str, Any]) -> tuple[dict, None]:
        self._open(request)
        return {}, None

    def _op_start(self, request: dict[str, Any]) -> tuple[dict, None]:
        return {"columns": self._start(request), "types": self._types()}, None

    def _op_fetch(self, request: dict[str, Any]) -> tuple[dict, list[bytes]]:
        if self._deadline and self._deadline.fired:
            raise DeadlineError
        return {}, self._fetch(request["rows"], request["max_bytes"], fill=False)

    def _op_close(self, request: dict[str, Any]) -> tuple[dict, None]:
        return {}, None

    # -- the query -------------------------------------------------------------------

    def _open(self, request: dict[str, Any]) -> Any:
        """Open the source on the engine, ready for a query."""
        kind = KINDS[request["kind"]]
        key = [
            request[k] for k in ("kind", "path", "memory_mb", "spill_dir", "spill_mb")
        ]
        started = time_now()
        if self._engine is None or self._key != key:
            self._close_engine()
            self._engine = kind.open(request)
            self._key = key if kind.keep else None
        self._cur = self._engine
        # Opening counts against the time limit: for MongoDB it is the copy.
        seconds = request["seconds"]
        if seconds > 0:
            seconds = max(seconds - (time_now() - started), 0.001)
        self._deadline = _Deadline(self._cur, seconds)
        return kind.prepare(self._cur, request)

    def _start(self, request: dict[str, Any]) -> list[str]:
        self._open(request)
        cur, sql = self._cur, request["sql"]
        assert cur is not None
        # The engine's parser has the last word on what will run. validate_sql()
        # scans text, and a text scanner that misjudges where a literal ends can be
        # shown one statement while DuckDB executes several — every statement in the
        # string, returning only the last result.
        statements = cur.extract_statements(sql)
        if len(statements) != 1 or (statements[0].type != duckdb.StatementType.SELECT):
            raise RefusedError("Only a single SELECT statement is allowed.")
        params = request.get("params")
        self._result = cur.execute(sql, params) if params else cur.execute(sql)
        self._batch = 1
        return [d[0] for d in self._result.description]

    def _types(self) -> list[str]:
        return [str(d[1]) for d in self._result.description]

    def _fetch(self, want: int, max_bytes: int, fill: bool) -> list[bytes]:
        """Up to *want* rows as the parts of one JSON array. Without *fill* a batch may
        be shorter once it is large; only an empty one is the end."""
        parts = [b"["]
        rows = total = 0
        while rows < want:
            got = self._result.fetchmany(min(self._batch, want - rows))
            if not got:
                break
            size = 0
            for row in got:
                text = dump_row(row).encode("utf-8", "replace")
                size += len(text)
                if total + size > max_bytes:
                    raise TooLargeError
                parts.append(text if rows == 0 else b"," + text)
                rows += 1
            total += size
            self._batch = min(self._batch * 4, 1024) if size < _SMALL_BATCH_BYTES else 1
            if not fill and total > _SMALL_BATCH_BYTES * 4:
                break
        parts.append(b"]")
        return parts

    def _finish(self) -> None:
        if self._deadline:
            self._deadline.cancel()
        self._deadline = self._result = None
        if self._cur is not None and self._key is not None:
            try:
                # Drops the rows nobody read, and the view on the file.
                self._cur.execute("SELECT 1").fetchall()
                self._cur.unregister("data")
            except duckdb.Error:
                self._key = None
        self._cur = None
        if self._key is None:
            self._close_engine()

    def _close_engine(self) -> None:
        if self._engine is not None:
            self._engine.close()
        self._engine = self._key = None


def _failure(exc: BaseException, timed_out: bool) -> dict[str, str]:
    if type(exc) in NAMED_ERRORS:
        kind = NAMED_ERRORS[type(exc)]
    elif isinstance(exc, DeadlineError) or (
        timed_out and isinstance(exc, duckdb.InterruptException)
    ):
        kind = "timeout"
    elif isinstance(exc, TooLargeError):
        kind = "too_large"
    elif isinstance(exc, MemoryError | duckdb.OutOfMemoryException):
        kind = "memory"
    elif isinstance(exc, RefusedError):
        kind = "refused"
    elif isinstance(exc, BusyError):
        kind = "busy"
    elif isinstance(exc, OpenError):
        kind = "open"
    elif isinstance(exc, duckdb.PermissionException):
        kind = "file_access"
    elif isinstance(exc, duckdb.ProgrammingError | duckdb.DataError):
        # Parser, binder and catalog errors, and casts that fail on a row (which
        # surface during the fetch). File-access refusals are not among them.
        kind = "query"
    else:
        kind = "fault"
    return {
        "error": kind,
        "type": type(exc).__name__,
        "text": str(exc)[:_MAX_ERROR_CHARS],
    }


def main() -> None:
    source, out = os.fdopen(os.dup(0), "rb"), os.fdopen(os.dup(1), "wb")
    # Nothing else in this process may write into the protocol.
    os.dup2(2, 1)
    spill_dir = sys.argv[1] if len(sys.argv) > 1 else ""
    waiting: queue.SimpleQueue[bytes] = queue.SimpleQueue()

    def read() -> None:
        try:
            while True:
                waiting.put(read_frame(source))
        except EOFError:
            # The server has gone, perhaps in the middle of a query.
            if spill_dir:
                shutil.rmtree(spill_dir, ignore_errors=True)
            os._exit(0)

    threading.Thread(target=read, daemon=True).start()
    write_frame(out, b"{}")
    worker = Worker(out)
    while True:
        worker.handle(json.loads(waiting.get()))

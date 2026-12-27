"""
TDB – the processes that run DuckDB

DuckDB runs the caller's SQL, and one short query can build gigabytes: in the server's
own process that ended the server for everyone. Its `memory_limit` does not count such
values, so each query runs in a worker process and a watcher here adds up what the
workers use, ending the largest once the total passes `TDB_ENGINE_MEMORY_MB`.

A worker runs one query at a time, so ending it fails that query alone. It is kept
between queries, engine open, because starting one takes about 100 ms.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import duckdb

from tdb.config import (
    get_engine_memory_mb,
    get_engine_spill_mb,
    get_engine_workers,
    get_max_response_bytes,
)
from tdb.connectors.base import (
    QueryMemoryError,
    QueryTimeoutError,
    ResultTooLargeError,
    SourceBusyError,
)
from tdb.engine.worker import load_rows, read_frame, write_frame

_log = logging.getLogger("tdb.engine")

WORKER_MODULE = "tdb.engine.worker"

_WATCH_SECONDS = 0.01
# DuckDB's own limit, as a share of the whole: an ordinary query that needs more gets
# an error or spills to disk before the watcher ends it.
_ENGINE_SHARE = 0.6
# A query ended while holding more than this share is the cause, not a bystander.
_CULPRIT_SHARE = 0.8
# A worker that keeps more than this after a query is replaced.
_RECYCLE_MB = 150
# The worker stops a query at its time limit. One that cannot is ended this much later.
_TIMEOUT_GRACE_SECONDS = 5.0
_MAX_WAIT_SECONDS = 30.0
_PAGE_BYTES = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096


class EngineRefusedError(Exception):
    """The engine's parser read something other than one SELECT."""


class EngineFileAccessError(Exception):
    """SQL named a file other than the source's own."""


class EngineOpenError(Exception):
    """The source's file cannot be opened."""


class EngineQueryError(Exception):
    """The engine rejected the caller's SQL."""


# Errors from an edition's own source types, by the name the worker sends.
ERRORS: dict[str, Callable[[str], Exception]] = {}


class _EndedError(Exception):
    """The worker ended before it answered."""


class _Worker:
    def __init__(self, spill_dir: str) -> None:
        self.spill_dir = spill_dir
        self.ended_for: str | None = None
        self.ended_at_mb = 0.0
        self.last_source: Any = None
        self.answer_by = float("inf")
        # No secrets: the environment holds TDB's keys and this process runs SQL.
        env = {
            k: v
            for k in ("TZ", "SYSTEMROOT", "LD_LIBRARY_PATH")
            if (v := os.environ.get(k))
        }
        root = str(Path(__file__).resolve().parents[2])
        code = (
            f"import sys; sys.path.insert(0, {root!r}); "
            f"from {WORKER_MODULE} import main; main()"
        )
        self._process = subprocess.Popen(
            [sys.executable, "-I", "-c", code, spill_dir],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=env,
            cwd=os.sep,
            # A Ctrl-C in the server's terminal is the server's to handle.
            start_new_session=True,
        )
        try:
            self._read(None)
        except _EndedError:
            self.close()
            raise RuntimeError("the DuckDB worker process did not start") from None

    @property
    def pid(self) -> int:
        return self._process.pid

    def _read(self, limit: int | None) -> bytes:
        assert self._process.stdout is not None
        try:
            return read_frame(self._process.stdout, limit)
        except (EOFError, OSError, ValueError) as exc:
            raise _EndedError from exc

    def ask(self, request: dict[str, Any], seconds: float) -> dict[str, Any]:
        """The worker's answer, its rows under `rows`. Raises for a refused query."""
        assert self._process.stdin is not None
        if seconds > 0:
            self.answer_by = time.monotonic() + seconds + _TIMEOUT_GRACE_SECONDS
        try:
            try:
                write_frame(self._process.stdin, json.dumps(request).encode())
            except (OSError, ValueError) as exc:
                raise _EndedError from exc
            answer = json.loads(self._read(1 << 26))
            if "error" in answer:
                raise _as_exception(answer)
            if "rows" in request:
                # Commas and brackets come on top of the rows' own size.
                limit = request["max_bytes"] + request["rows"] + 2
                answer["rows"] = load_rows(self._read(limit))
            return answer
        finally:
            self.answer_by = float("inf")

    def memory_mb(self) -> float:
        """Memory of its own: libraries are shared between workers. 0 where there is
        no /proc, which leaves DuckDB's own limit as the only one."""
        try:
            with open(f"/proc/{self.pid}/statm") as f:
                fields = f.read().split()
            return (int(fields[1]) - int(fields[2])) * _PAGE_BYTES / 2**20
        except (OSError, IndexError):
            return 0.0

    def end(self, reason: str, at_mb: float = 0.0) -> None:
        self.ended_for, self.ended_at_mb = reason, at_mb
        self._process.kill()

    def alive(self) -> bool:
        return self.ended_for is None and self._process.poll() is None

    def exit_code(self) -> int | None:
        return self._process.wait()

    def close(self) -> None:
        self._process.kill()
        self._process.wait()
        for pipe in (self._process.stdin, self._process.stdout):
            try:
                if pipe is not None:
                    pipe.close()
            except OSError:
                pass
        if self.spill_dir:
            shutil.rmtree(self.spill_dir, ignore_errors=True)


def _as_exception(answer: dict[str, Any]) -> Exception:
    kind, text = answer["error"], answer["text"]
    if kind == "timeout":
        return QueryTimeoutError(
            "Query exceeded its time limit; TDB stopped it in its own engine."
        )
    if kind == "too_large":
        return ResultTooLargeError(get_max_response_bytes())
    if kind == "memory":
        return QueryMemoryError()
    if kind == "busy":
        return SourceBusyError(text)
    known = {
        "refused": EngineRefusedError,
        "file_access": EngineFileAccessError,
        "open": EngineOpenError,
        "query": EngineQueryError,
    }
    if kind in ERRORS:
        return ERRORS[kind](text)
    if kind in known:
        return known[kind](text)
    # A fault keeps its DuckDB type: the routers tell a missing file from a bug by it.
    cls = getattr(duckdb, answer["type"], None)
    if isinstance(cls, type) and issubclass(cls, duckdb.Error):
        return cls(text)
    return RuntimeError(f"{answer['type']}: {text}")


class Pool:
    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._idle: list[_Worker] = []
        self._busy: set[_Worker] = set()
        self._queries = 0
        self._watching = False
        # Queries stopped as bystanders run again one at a time.
        self._again = threading.Lock()
        self._spill_root: str | None = None
        self._spill_lock_file: Any = None

    # -- running ---------------------------------------------------------------------

    def run(self, request: dict[str, Any], seconds: float) -> dict[str, Any]:
        """One request to its answer. *seconds* 0 means no time limit."""
        with self._changed:
            wait = min(seconds, _MAX_WAIT_SECONDS) if seconds > 0 else _MAX_WAIT_SECONDS
            if not self._changed.wait_for(
                lambda: self._queries < get_engine_workers(), wait
            ):
                raise SourceBusyError(
                    "TDB is already running as many file queries as it may "
                    "(TDB_ENGINE_WORKERS); try again shortly."
                )
            self._queries += 1
        try:
            started = time.monotonic()
            try:
                return self._once(request, seconds)
            except QueryMemoryError as exc:
                if not exc.bystander:
                    raise
            left = 0.0
            if seconds > 0:
                left = seconds - (time.monotonic() - started)
            if (seconds > 0 and left <= 0) or not self._again.acquire(
                timeout=left if seconds > 0 else -1
            ):
                raise QueryMemoryError()
            try:
                if seconds > 0:
                    left = max(0.1, seconds - (time.monotonic() - started))
                return self._once(request, left)
            finally:
                self._again.release()
        finally:
            with self._changed:
                self._queries -= 1
                self._changed.notify()

    def _once(self, request: dict[str, Any], seconds: float) -> dict[str, Any]:
        worker = self._take(request)
        try:
            return self._ask(worker, request, seconds)
        finally:
            self._give_back(worker)

    def open(self, request: dict[str, Any], seconds: float) -> Session:
        """A result to read in batches. It holds a worker until closed. Not counted
        in TDB_ENGINE_WORKERS: the callers limit how many streams are open."""
        worker = self._take(request)
        try:
            answer = self._ask(worker, {**request, "op": "start"}, seconds)
        except BaseException:
            self._give_back(worker)
            raise
        return Session(self, worker, answer["columns"], answer["types"], seconds)

    def _ask(
        self, worker: _Worker, request: dict[str, Any], seconds: float
    ) -> dict[str, Any]:
        spill_mb = get_engine_spill_mb() if worker.spill_dir else 0
        limits = {
            "seconds": seconds,
            "memory_mb": max(1, int(get_engine_memory_mb() * _ENGINE_SHARE)),
            "spill_dir": worker.spill_dir if spill_mb else "",
            "spill_mb": spill_mb,
        }
        try:
            return worker.ask({**limits, **request}, seconds)
        except _EndedError:
            raise self._why_ended(worker) from None

    def _why_ended(self, worker: _Worker) -> Exception:
        if worker.ended_for == "timeout":
            return QueryTimeoutError(
                "Query exceeded its time limit; TDB stopped it in its own engine."
            )
        code = worker.exit_code()
        # SIGKILL that was not ours is the system running out of memory.
        if worker.ended_for == "memory" or code == -9:
            share = worker.ended_at_mb / get_engine_memory_mb()
            bystander = worker.ended_for == "memory" and share <= _CULPRIT_SHARE
            _log.warning(
                "engine_query_stopped reason=memory used_mb=%d bystander=%s",
                worker.ended_at_mb,
                bystander,
            )
            return QueryMemoryError(bystander=bystander)
        if worker.ended_for == "shutdown":
            return SourceBusyError("TDB is shutting down.")
        return RuntimeError(f"the DuckDB worker process ended with code {code}")

    # -- workers ---------------------------------------------------------------------

    def _take(self, request: dict[str, Any]) -> _Worker:
        source = (request["kind"], request["path"])
        with self._changed:
            self._idle = [w for w in self._idle if w.alive() or w.close()]
            # One with this source's engine already open, if there is one.
            match = [w for w in self._idle if w.last_source == source] or self._idle
            worker = match[0] if match else None
            if worker is not None:
                self._idle.remove(worker)
                self._busy.add(worker)
        if worker is None:
            worker = _Worker(self._new_spill_dir())
            with self._changed:
                self._busy.add(worker)
        worker.last_source = source
        with self._changed:
            if not self._watching:
                self._watching = True
                threading.Thread(
                    target=self._watch, name="tdb-engine-watch", daemon=True
                ).start()
        return worker

    def _give_back(self, worker: _Worker) -> None:
        keep = worker.alive() and worker.memory_mb() <= _RECYCLE_MB
        with self._changed:
            self._busy.discard(worker)
            if keep and len(self._idle) < get_engine_workers():
                self._idle.append(worker)
                return
        worker.close()

    def _watch(self) -> None:
        """Runs while any worker is busy."""
        quiet_since = time.monotonic()
        while True:
            with self._changed:
                busy, idle = list(self._busy), list(self._idle)
                now = time.monotonic()
                if busy:
                    quiet_since = now
                elif now - quiet_since > 1.0:
                    self._watching = False
                    return
            if busy:
                try:
                    self._check(busy, idle, now)
                except Exception:
                    # Without the watcher nothing bounds the workers.
                    _log.exception("engine_watch_failed")
            time.sleep(_WATCH_SECONDS)

    def _check(self, busy: list[_Worker], idle: list[_Worker], now: float) -> None:
        for worker in busy:
            if now > worker.answer_by and worker.ended_for is None:
                worker.end("timeout")
        used = [(w.memory_mb(), w) for w in busy if w.ended_for is None]
        total = sum(mb for mb, _ in used) + sum(w.memory_mb() for w in idle)
        if used and total > get_engine_memory_mb():
            largest, worker = max(used, key=lambda u: u[0])
            worker.end("memory", largest)

    # -- temporary files -------------------------------------------------------------

    def _new_spill_dir(self) -> str:
        """A directory for one worker's temporary files, or "" for none."""
        if not get_engine_spill_mb():
            return ""
        try:
            with self._changed:
                if self._spill_root is None:
                    _remove_stale_spill_roots()
                    self._spill_root = tempfile.mkdtemp(prefix=_SPILL_PREFIX)
                    self._spill_lock_file = _hold(self._spill_root)
            return tempfile.mkdtemp(dir=self._spill_root)
        except OSError as exc:
            _log.warning("engine_spill_unavailable error=%s", exc)
            return ""

    def close(self) -> None:
        with self._changed:
            idle, self._idle = self._idle, []
            busy = list(self._busy)
            root, self._spill_root = self._spill_root, None
            lock_file, self._spill_lock_file = self._spill_lock_file, None
        for worker in busy:
            # Its own thread closes it.
            worker.end("shutdown")
        for worker in idle:
            worker.close()
        if lock_file is not None:
            lock_file.close()
        if root is not None:
            shutil.rmtree(root, ignore_errors=True)


class Session:
    """A result being read from one worker, from any thread, one call at a time."""

    def __init__(
        self,
        pool: Pool,
        worker: _Worker,
        columns: list[str],
        types: list[str],
        seconds: float,
    ) -> None:
        self.columns = columns
        self.types = types
        self._pool = pool
        self._worker: _Worker | None = worker
        self._deadline = time.monotonic() + seconds if seconds > 0 else None

    def fetch(self, size: int) -> list[list[Any]]:
        """Up to *size* rows, fewer when they are large; empty at the end."""
        assert self._worker is not None
        left = 0.0
        if self._deadline is not None:
            left = max(0.1, self._deadline - time.monotonic())
        request = {"op": "fetch", "rows": size, "max_bytes": get_max_response_bytes()}
        return self._pool._ask(self._worker, request, left)["rows"]

    def close(self) -> None:
        worker, self._worker = self._worker, None
        if worker is None:
            return
        try:
            worker.ask({"op": "close"}, 1.0)
        except Exception:  # noqa: BLE001 — the rows are read; replace the worker
            worker.end("closed")
        self._pool._give_back(worker)


# ---------------------------------------------------------------------------
# Leftover temporary files
# ---------------------------------------------------------------------------

_SPILL_PREFIX = "tdb-engine-"


def _hold(root: str) -> Any:
    """Mark *root* as in use for as long as this process lives."""
    try:
        import fcntl
    except ImportError:
        return None
    held = open(os.path.join(root, "lock"), "w")  # noqa: SIM115
    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return held


def _remove_stale_spill_roots() -> None:
    """Temporary files hold source data, and a killed server leaves them behind."""
    try:
        import fcntl
    except ImportError:
        return
    for path in Path(tempfile.gettempdir()).glob(f"{_SPILL_PREFIX}*/lock"):
        try:
            with open(path, "r+") as held:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                shutil.rmtree(path.parent, ignore_errors=True)
        except OSError:
            continue


# ---------------------------------------------------------------------------
# The one pool
# ---------------------------------------------------------------------------

_pool: Pool | None = None
_pool_lock = threading.Lock()


def get_pool() -> Pool:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = Pool()
        return _pool


def close_pool() -> None:
    """End every worker. Called at shutdown, and between tests."""
    global _pool
    with _pool_lock:
        pool, _pool = _pool, None
    if pool is not None:
        pool.close()


atexit.register(close_pool)

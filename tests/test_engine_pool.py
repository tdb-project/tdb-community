"""
DuckDB runs in worker processes (`tdb.engine.pool`): SQL that builds huge values ends a
worker, never the server, and never another caller's query.
"""

from __future__ import annotations

import importlib
import os
import signal
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="the watcher reads /proc"
)

# 60 rows are one block to DuckDB, which builds it all before returning a row.
_WIDE_ROWS = "SELECT repeat('x', 30000000) AS a FROM range(60)"
_ONE_VALUE = "SELECT length(repeat('x', 900000000)) AS a"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("TDB_ALLOWED_DATA_DIR", raising=False)
    monkeypatch.setenv("TDB_ENGINE_MEMORY_MB", "400")
    _pool().close_pool()
    yield
    _pool().close_pool()


def _pool() -> Any:
    return importlib.import_module("tdb.engine.pool")


def _base() -> Any:
    return importlib.import_module("tdb.connectors.base")


@pytest.fixture
def source(tmp_path: Path) -> Any:
    path = tmp_path / "data.csv"
    path.write_text("id,v\n" + "".join(f"{i},value {i}\n" for i in range(5000)))
    csv = importlib.import_module("tdb.connectors.csv")
    return csv.CsvConnector({"file_path": str(path)})


def _run(source: Any, sql: str, seconds: float) -> dict[str, Any]:
    """One query with its own time limit."""
    request = source._request("query", sql=sql, rows=2, max_bytes=1000)
    return _pool().get_pool().run(request, seconds)


# -- memory --------------------------------------------------------------------------


@linux_only
@pytest.mark.parametrize("sql", [_WIDE_ROWS, _ONE_VALUE])
def test_a_query_that_builds_huge_values_is_refused_and_the_next_one_runs(
    source: Any, sql: str
) -> None:
    with pytest.raises(_base().QueryMemoryError):
        source.execute(sql, limit=100)
    assert source.execute("SELECT count(*) AS n FROM data").rows == [{"n": 5000}]


@linux_only
def test_other_callers_queries_survive_an_attack(source: Any) -> None:
    done = threading.Event()
    wrong: list[Any] = []

    def ordinary() -> None:
        while not done.is_set():
            try:
                rows = source.execute("SELECT count(*) AS n FROM data").rows
                if rows != [{"n": 5000}]:
                    wrong.append(rows)
            except Exception as exc:  # noqa: BLE001
                wrong.append(exc)

    threads = [threading.Thread(target=ordinary) for _ in range(3)]
    for t in threads:
        t.start()
    for _ in range(3):
        with pytest.raises(_base().QueryMemoryError):
            source.execute(_WIDE_ROWS)
    done.set()
    for t in threads:
        t.join()
    assert wrong == []


def test_a_query_stopped_beside_others_is_run_again(
    source: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _pool()
    real, calls = mod.Pool._once, []

    def first_time_stopped(self: Any, request: Any, seconds: float) -> Any:
        calls.append(seconds)
        if len(calls) == 1:
            raise _base().QueryMemoryError(bystander=True)
        return real(self, request, seconds)

    monkeypatch.setattr(mod.Pool, "_once", first_time_stopped)
    assert source.execute("SELECT count(*) AS n FROM data").rows == [{"n": 5000}]
    assert len(calls) == 2


def test_a_query_that_used_the_memory_itself_is_not_run_again(
    source: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    def stopped(self: Any, request: Any, seconds: float) -> Any:
        calls.append(seconds)
        raise _base().QueryMemoryError(bystander=False)

    monkeypatch.setattr(_pool().Pool, "_once", stopped)
    with pytest.raises(_base().QueryMemoryError):
        source.execute("SELECT * FROM data")
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("machine", "expected"),
    [(None, 1024), (64_000, 1024), (1024, 614), (512, 307), (100, 128)],
)
def test_the_default_leaves_room_in_a_small_container(
    monkeypatch: pytest.MonkeyPatch, machine: int | None, expected: int
) -> None:
    config = importlib.import_module("tdb.config")
    monkeypatch.setattr(config, "_machine_memory_mb", lambda: machine)
    monkeypatch.delenv("TDB_ENGINE_MEMORY_MB")
    assert config.get_engine_memory_mb() == expected
    monkeypatch.setenv("TDB_ENGINE_MEMORY_MB", "4096")
    assert config.get_engine_memory_mb() == 4096


def test_wide_rows_are_not_built_far_ahead_of_the_reader(source: Any) -> None:
    sql = "SELECT repeat('x', 20000) AS v FROM range(100000000) LIMIT 100000000"
    assert len(source.execute(sql, limit=100).rows) == 100


# -- size ----------------------------------------------------------------------------


def test_a_result_over_the_response_limit_is_refused(
    source: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TDB_MAX_RESPONSE_BYTES", "100000")
    sql = "SELECT id, repeat('y', 1000) AS t FROM data"
    assert len(source.execute(sql, limit=50).rows) == 50
    with pytest.raises(_base().ResultTooLargeError, match="TDB_MAX_RESPONSE_BYTES"):
        source.execute(sql, limit=1000)


# -- workers -------------------------------------------------------------------------


def test_a_worker_that_crashes_fails_its_query_and_is_replaced(source: Any) -> None:
    source.execute("SELECT 1 AS a")
    first = _pool().get_pool()._idle[0]
    os.kill(first.pid, signal.SIGSTOP)
    caught: list[BaseException] = []

    def run() -> None:
        try:
            source.execute("SELECT 1 AS a")
        except BaseException as exc:  # noqa: BLE001
            caught.append(exc)

    t = threading.Thread(target=run)
    t.start()
    time.sleep(0.3)
    first._process.send_signal(signal.SIGSEGV)
    first._process.send_signal(signal.SIGCONT)
    t.join(10)
    assert [type(e) for e in caught] == [RuntimeError]
    assert source.execute("SELECT 1 AS a").rows == [{"a": 1}]
    assert _pool().get_pool()._idle[0].pid != first.pid


def test_a_worker_that_ignores_its_time_limit_is_ended(
    source: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    source.execute("SELECT 1 AS a")
    stuck = _pool().get_pool()._idle[0]
    os.kill(stuck.pid, signal.SIGSTOP)
    monkeypatch.setattr(_pool(), "_TIMEOUT_GRACE_SECONDS", 0.2)
    started = time.monotonic()
    with pytest.raises(_base().QueryTimeoutError):
        _run(source, "SELECT 1 AS a", 1)
    assert time.monotonic() - started < 4


def test_queries_past_the_worker_limit_wait_then_are_refused(
    source: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TDB_ENGINE_WORKERS", "1")
    slow = (
        "SELECT count(*) FROM range(100000000) a, range(100000) b "
        "WHERE a.range + b.range = 7"
    )
    errors: list[type] = []

    def run() -> None:
        try:
            _run(source, slow, 3)
        except Exception as exc:  # noqa: BLE001
            errors.append(type(exc))

    t = threading.Thread(target=run)
    t.start()
    time.sleep(0.5)
    with pytest.raises(_base().SourceBusyError, match="TDB_ENGINE_WORKERS"):
        _run(source, "SELECT 1 AS a", 1)
    t.join()
    assert errors == [_base().QueryTimeoutError]


@linux_only
def test_a_worker_is_given_no_secrets(
    source: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TDB_API_KEYS", "worker-must-not-see-this")
    source.execute("SELECT 1 AS a")
    pid = _pool().get_pool()._idle[0].pid
    assert b"worker-must-not-see-this" not in Path(f"/proc/{pid}/environ").read_bytes()


def test_closing_ends_every_worker(source: Any) -> None:
    source.execute("SELECT 1 AS a")
    worker = _pool().get_pool()._idle[0]
    _pool().close_pool()
    assert worker._process.poll() is not None


# -- temporary files -----------------------------------------------------------------


@pytest.fixture
def temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import tempfile

    root = tmp_path / "tmp"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


_SPILLS = (
    "SELECT max(n) AS n FROM (SELECT row_number() OVER (ORDER BY h) AS n "
    "FROM (SELECT hash(range) AS h FROM range(9000000)))"
)


def test_a_query_too_big_for_memory_spills_and_leaves_nothing(
    source: Any, temp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TDB_ENGINE_MEMORY_MB", "300")
    assert source.execute(_SPILLS).rows == [{"n": 9000000}]
    left = [p for p in temp.rglob("*") if p.is_file() and p.name != "lock"]
    assert left == []
    _pool().close_pool()
    assert list(temp.iterdir()) == []


def test_without_spill_it_is_refused_and_writes_nothing(
    source: Any, temp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TDB_ENGINE_MEMORY_MB", "300")
    monkeypatch.setenv("TDB_ENGINE_SPILL_MB", "0")
    with pytest.raises(_base().QueryMemoryError):
        source.execute(_SPILLS)
    assert list(temp.iterdir()) == []


@linux_only
def test_files_a_killed_server_left_are_removed_but_not_a_running_ones(
    source: Any, temp: Path
) -> None:
    import fcntl

    for name in ("dead", "running"):
        (temp / f"tdb-engine-{name}").mkdir()
        (temp / f"tdb-engine-{name}" / "lock").touch()
        (temp / f"tdb-engine-{name}" / "rows.tmp").write_text("source data")
    with open(temp / "tdb-engine-running" / "lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        source.execute("SELECT 1 AS a")
        assert not (temp / "tdb-engine-dead").exists()
        assert (temp / "tdb-engine-running" / "rows.tmp").exists()


# -- values --------------------------------------------------------------------------


def test_values_cross_the_pipe_unchanged(source: Any) -> None:
    result = source.execute(
        "SELECT 1.50::DECIMAL(9,2) AS dec, DATE '2024-01-02' AS d, "
        "TIMESTAMP '2024-01-02 03:04:05.678' AS ts, INTERVAL 90 MINUTE AS iv, "
        "'ab'::BLOB AS b, [1, NULL, 3] AS l, {'decimal': '9'} AS s, "
        "MAP {1: DATE '2024-01-02'} AS m, 'nan'::DOUBLE AS nan, "
        "'-inf'::DOUBLE AS inf, 170141183460469231731687303715884105727 AS huge, "
        "'é\n\"☃' AS t, NULL AS n, true AS yes, "
        "'8ac41987-e837-4322-a1e8-739fbaf425ea'::UUID AS u, "
        "TIMESTAMPTZ '2024-01-02 03:04:05+00' AS tz",
        limit=1,
    )
    row = result.rows[0]
    assert row.pop("tz").startswith("2024-01-0")
    assert row == {
        "dec": "1.50",
        "d": "2024-01-02",
        "ts": "2024-01-02T03:04:05.678000",
        "iv": "PT1H30M",
        "b": "YWI=",
        "l": [1, None, 3],
        "s": {"decimal": "9"},
        "m": {"1": "2024-01-02"},
        "nan": "NaN",
        "inf": "-Infinity",
        "huge": 170141183460469231731687303715884105727,
        "t": 'é\n"☃',
        "n": None,
        "yes": True,
        "u": "8ac41987-e837-4322-a1e8-739fbaf425ea",
    }


def test_an_object_the_worker_should_not_send_is_refused() -> None:
    load_rows = importlib.import_module("tdb.engine.worker").load_rows
    for bad in (b'[[{"__reduce__": 1}]]', b'[[{"date": "2024-01-02", "x": 1}]]'):
        with pytest.raises(ValueError, match="unexpected object"):
            load_rows(bad)

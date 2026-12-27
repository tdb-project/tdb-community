"""
TDB – CSV Connector

Uses DuckDB to run SQL directly against CSV files.
DuckDB loads the file into an in-process analytical engine – no server needed.

Connection config expected:
    {
        "file_path": "/absolute/or/relative/path/to/file.csv"
    }

The connector exposes the CSV as a table called `data`.
Users can also use the source's registered name as the table name —
we rewrite the SQL before execution.

Queries run in a worker process (`tdb.engine.pool`), because one short query can build
gigabytes. It keeps the file's DuckDB engine open between queries: opening one cost
70-130 ms whatever the file size.

Day-N upgrade ideas:
  - Support glob patterns  (e.g. /data/sales_*.csv)
  - Support gzipped CSVs
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from tdb.config import (
    get_allowed_data_dir,
    get_max_response_bytes,
    get_query_timeout,
)
from tdb.connectors.base import BaseConnector, ConnectorResult, QueryError
from tdb.engine.pool import (
    EngineFileAccessError,
    EngineQueryError,
    EngineRefusedError,
    close_pool,
    get_pool,
)
from tdb.engine.validator import _mask_noncode, strip_trailing_semicolon


class SqlFileAccessError(PermissionError):
    """SQL named a file other than the source's own."""


class SqlRefusedError(ValueError):
    """DuckDB's own parser read the SQL as something other than one SELECT."""


def close_engine() -> None:
    """End every worker process. Called at shutdown, and between tests."""
    close_pool()


@dataclass
class CsvConnector(BaseConnector):
    """Read-only SQL access to a CSV file via DuckDB."""

    connection: dict[str, Any]
    _file_path: str = field(init=False)

    def __post_init__(self) -> None:
        fp = self.connection.get("file_path")
        if not fp:
            raise ValueError("CSV connector requires 'file_path' in connection config.")
        self._file_path = str(fp)

    # ------------------------------------------------------------------
    # BaseConnector interface
    # ------------------------------------------------------------------

    def validate_connection(self) -> bool:
        """Return True if the CSV file exists and is readable."""
        return os.path.isfile(self._file_path) and os.access(self._file_path, os.R_OK)

    def path_is_allowed(self) -> bool:
        """
        Return True if ``file_path`` is within ``TDB_ALLOWED_DATA_DIR``.

        When that variable is unset, all paths are allowed (opt-in confinement).
        Symlinks and ``..`` are resolved before the comparison so they cannot be
        used to escape the allowed directory.
        """
        allowed = get_allowed_data_dir()
        if not allowed:
            return True
        allowed_real = os.path.realpath(allowed)
        target_real = os.path.realpath(self._file_path)
        return target_real == allowed_real or target_real.startswith(
            allowed_real + os.sep
        )

    def _request(self, op: str, **more: Any) -> dict[str, Any]:
        """What a worker process needs to run *op* on this file."""
        path = os.path.realpath(self._file_path)
        return {"op": op, "kind": "csv", "path": path, **more}

    def get_schema(self) -> dict[str, str]:
        """
        Return column-name → DuckDB type mapping.
        Example: {"id": "BIGINT", "name": "VARCHAR", "price": "DOUBLE"}
        """
        if not self.path_is_allowed():
            raise PermissionError("file_path is outside the allowed data directory")
        with _engine_errors():
            answer = get_pool().run(self._request("schema"), get_query_timeout())
        return dict(zip(answer["columns"], answer["types"]))

    def execute(self, sql: str, limit: int = 100) -> ConnectorResult:
        """
        Run a SQL SELECT against the CSV.
        The table name `data` (or any alias) is mapped to the actual file.
        A LIMIT clause is injected if missing.
        """
        if not self.path_is_allowed():
            raise PermissionError("file_path is outside the allowed data directory")
        if not self.validate_connection():
            raise FileNotFoundError(
                f"CSV file not found or not readable: {self._file_path}"
            )

        # limit + 1, not limit: the fetch below reads one row beyond the
        # ceiling to set `truncated`, so the injected LIMIT must let that
        # sentinel row through. Injecting exactly `limit` capped the source at
        # the ceiling and made `truncated` unreachable on this path — a 5-row
        # table queried with limit=2 returned 2 rows and truncated:false,
        # while the docs promise the flag means "you got everything".
        sql_to_run = _inject_limit(strip_trailing_semicolon(sql), limit + 1)

        # At most limit + 1 rows are read whatever the SQL says: _inject_limit only adds
        # a LIMIT when the token is absent, so a user-supplied `LIMIT 99999` would
        # otherwise return every row.
        request = self._request(
            "query",
            sql=sql_to_run,
            rows=limit + 1,
            max_bytes=get_max_response_bytes(),
        )
        with _engine_errors():
            answer = get_pool().run(request, get_query_timeout())
        columns, rows_raw = answer["columns"], answer["rows"]

        # One row beyond the ceiling is what distinguishes a cut result from a
        # complete one.
        truncated = len(rows_raw) > limit
        rows = [dict(zip(columns, row)) for row in rows_raw[:limit]]
        return ConnectorResult(columns=columns, rows=rows, truncated=truncated)


@contextmanager
def _engine_errors() -> Iterator[None]:
    try:
        yield
    except EngineFileAccessError as exc:
        raise SqlFileAccessError("SQL may only read this source's own file.") from exc
    except EngineRefusedError as exc:
        raise SqlRefusedError(str(exc)) from exc
    except EngineQueryError as exc:
        raise QueryError(str(exc)) from exc


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


_LIMIT_CLAUSE = re.compile(r"\bLIMIT\b", re.IGNORECASE)


def _inject_limit(sql: str, limit: int) -> str:
    """
    Append LIMIT <n> if the query does not already contain a LIMIT clause.
    Read on the masked text, so `credit_limit`, `'no limit'` or `-- limit` is
    not taken for one.
    """
    if not _LIMIT_CLAUSE.search(_mask_noncode(sql)):
        # On its own line: a trailing `-- comment` would otherwise swallow it.
        return f"{sql.strip()}\nLIMIT {limit}"
    return sql

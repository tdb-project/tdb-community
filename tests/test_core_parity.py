"""
Invariants that must hold in BOTH editions of the shared core.

**Counterpart: `tdb-enterprise/tests/test_core_parity.py`. Same IDs, same order.**

Why this file exists rather than a diff: `src/tdb/` is vendored into
tdb-enterprise (ADR-001) and *all fifteen files legitimately differ* — the
enterprise overlay genuinely extends licensing, RBAC, encryption and
multi-source behaviour. A raw diff is therefore useless as a drift signal,
because the real divergence hides inside expected divergence. That is exactly
how the row-cap fix landed here on 2026-06-01 and never reached enterprise
until 2026-07-29 — eight weeks in which the paid tier carried a defect this
edition had already fixed.

So each invariant is asserted **independently in each edition**, never by
comparing source. A missing invariant then shows up as a short list that does
not match, instead of a diff nobody can read.

Adding an invariant here means adding it to the counterpart in the same change.
If an invariant genuinely does not apply to one edition, keep the ID and skip
it with the reason — a silent gap is the thing this file exists to prevent.
"""

from __future__ import annotations

import csv
import importlib
import json
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tdb.connectors.csv import CsvConnector, SqlFileAccessError, close_engine
from tdb.engine.validator import validate_sql
from tdb.main import app

client = TestClient(app)
HEADERS = {"Authorization": "Bearer test-key-abc"}


def _csv(tmp_path: Path, n_rows: int) -> str:
    p = tmp_path / "parity.csv"
    with p.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["id", "note"])
        for i in range(n_rows):
            w.writerow([i, "ok"])
    return str(p)


class TestP1RowCapBoundsTheFetch:
    """P1 — the cap bounds the fetch, not just the response."""

    def test_caller_supplied_limit_cannot_escape_the_cap(self, tmp_path: Path) -> None:
        c = CsvConnector(connection={"file_path": _csv(tmp_path, 500)})
        result = c.execute("SELECT * FROM data LIMIT 99999", limit=10)
        assert len(result.rows) == 10
        assert result.truncated is True

    def test_result_under_the_cap_is_not_marked_truncated(self, tmp_path: Path) -> None:
        c = CsvConnector(connection={"file_path": _csv(tmp_path, 3)})
        result = c.execute("SELECT * FROM data", limit=10)
        assert len(result.rows) == 3
        assert result.truncated is False


class TestP2ValidatorReadsCodeNotData:
    """P2 — masking of literals/comments/identifiers, without opening a bypass."""

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT * FROM t WHERE status = 'update pending'",
            "SELECT id FROM t -- delete this later",
            'SELECT "delete" FROM t',
        ],
    )
    def test_keyword_in_data_is_allowed(self, sql: str) -> None:
        assert validate_sql(sql).is_valid

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT 'a'; DROP TABLE t",
            "SELECT 'abc ; DROP TABLE t",
            "SELECT 1 /*! ; DROP TABLE t */",
            "SELECT a[1; DROP TABLE t]",
        ],
    )
    def test_write_hidden_in_apparent_data_is_refused(self, sql: str) -> None:
        assert not validate_sql(sql).is_valid


class TestP3CsvPathConfinement:
    """P3 — a CSV outside TDB_ALLOWED_DATA_DIR is refused."""

    def test_path_outside_the_allowed_dir_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        allowed = tmp_path / "allowed"
        allowed.mkdir()
        outside = _csv(tmp_path, 3)
        monkeypatch.setenv("TDB_ALLOWED_DATA_DIR", str(allowed))
        c = CsvConnector(connection={"file_path": outside})
        assert c.path_is_allowed() is False


class TestP4RefusalsAreAudited:
    """P4 — every refusal writes an audit entry with action + reason."""

    def test_a_blocked_keyword_is_audited(self, tmp_path: Path) -> None:
        from tdb.config import get_log_file

        csv_path = tmp_path / "s.csv"
        csv_path.write_text("id\n1\n")
        created = client.post(
            "/v1/sources",
            headers=HEADERS,
            json={
                "name": "parity_src",
                "source_type": "csv",
                "connection": {"file_path": str(csv_path)},
            },
        )
        client.post(
            "/v1/query",
            headers=HEADERS,
            json={"source_id": created.json()["id"], "sql": "DROP TABLE data"},
        )
        entries = [
            json.loads(ln) for ln in Path(get_log_file()).read_text().splitlines() if ln
        ]
        denied = [e for e in entries if e.get("event") == "denied"]
        assert denied
        assert denied[-1]["action"] == "query"
        assert denied[-1]["reason"]


class TestP5ReadOnly:
    """P5 — non-SELECT is refused before it reaches a connector."""

    @pytest.mark.parametrize(
        "sql",
        ["DELETE FROM t", "UPDATE t SET a=1", "INSERT INTO t VALUES (1)", "TRUNCATE t"],
    )
    def test_writes_are_refused(self, sql: str) -> None:
        assert not validate_sql(sql).is_valid


class TestP6QueryTimeout:
    """P6 — a query cannot run forever."""

    def test_the_timeout_is_configurable_and_defaults_on(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tdb.config import get_query_timeout

        monkeypatch.delenv("TDB_QUERY_TIMEOUT", raising=False)
        assert get_query_timeout() == 30
        for value, expected in (("45", 45), ("0", 0), ("-5", 30), ("abc", 30)):
            monkeypatch.setenv("TDB_QUERY_TIMEOUT", value)
            assert get_query_timeout() == expected


class TestP7TruncatedMeansRowsWereWithheld:
    """P7 — `truncated:false` is a completeness claim (e2e pass, 2026-08-11).

    The docs promise that `truncated:false` means "you received the whole
    result". For the product's whole life that was false on the most ordinary
    path: SQL with no LIMIT of its own was injected with `LIMIT <limit>`, the
    source returned exactly `limit` rows, and the len>limit sentinel check
    could never fire — a 5-row table queried with limit=2 returned 2 rows and
    `truncated:false`. An AI agent following the documented warning box then
    treats a cut result as complete and silently loses rows. The injection now
    passes limit+1 so the sentinel row can come back.
    """

    def test_injected_limit_still_reports_truncation(self, tmp_path: Path) -> None:
        c = CsvConnector(connection={"file_path": _csv(tmp_path, 5)})
        result = c.execute("SELECT * FROM data", limit=2)
        assert len(result.rows) == 2
        assert result.truncated is True

    def test_exact_fit_is_not_marked_truncated(self, tmp_path: Path) -> None:
        """limit == row count must stay false — the sentinel row must be the
        row BEYOND the ceiling, not the last row of a complete result."""
        c = CsvConnector(connection={"file_path": _csv(tmp_path, 4)})
        result = c.execute("SELECT * FROM data", limit=4)
        assert len(result.rows) == 4
        assert result.truncated is False


class TestP8CtesAreAcceptedAndStillReadOnly:
    """
    P8 — a read-only CTE runs; a data-modifying one is still refused (§7 item 8).

    `WITH … SELECT` is standard, read-only, and the natural shape for the
    analytical queries this product is sold for — and it was refused for the
    product's whole life by a prefix guard that was doing no write-protection
    work: the blocked-keyword scan runs first and ignores the opening token, so
    every writing CTE was already gone before the prefix was consulted.

    The two halves are one invariant on purpose. Accepting `WITH` without the
    refusal half would be a widened write surface; asserting the refusal without
    the acceptance is what the suite already did, and it pinned the limitation
    as intent. See decisions/cte-support-in-validate-sql.md.
    """

    @pytest.mark.parametrize(
        "sql",
        [
            "WITH a AS (SELECT 1) SELECT * FROM a",
            "with a as (select 1) select * from a",
            "/* leading comment */ SELECT 1",
        ],
    )
    def test_read_only_shapes_are_accepted(self, sql: str) -> None:
        assert validate_sql(sql).is_valid

    @pytest.mark.parametrize(
        "sql",
        [
            "WITH x AS (INSERT INTO t VALUES (1) RETURNING *) SELECT * FROM x",
            "WITH x AS (DELETE FROM t RETURNING *) SELECT * FROM x",
            "WITH x AS (SELECT 1) UPDATE t SET a = 1",
        ],
    )
    def test_a_writing_cte_is_refused(self, sql: str) -> None:
        assert not validate_sql(sql).is_valid

    def test_a_cte_runs_end_to_end_and_is_still_capped(self, tmp_path: Path) -> None:
        """
        The validator half is worthless if the connector then mishandles it.
        Accepting the statement must not cost the row cap or `truncated`.
        """
        c = CsvConnector(connection={"file_path": _csv(tmp_path, 5)})
        result = c.execute("WITH a AS (SELECT * FROM data) SELECT * FROM a", limit=2)
        assert len(result.rows) == 2
        assert result.truncated is True


class TestP9SqlCannotReachFilesBeyondTheSource:
    """
    P9 — SQL reaches the registered file, nothing else.

    `TDB_ALLOWED_DATA_DIR` only ever checked the *registered* path. DuckDB
    resolves file paths written inside the SQL too (`read_csv`, `read_text`,
    `COPY … TO`), so a plain SELECT on any registered source could read any file
    the process could, confinement set or not. The engine now refuses every
    file but the registered one and locks its configuration, and the
    validator refuses a second statement — the only route to a write, since a
    single SELECT or WITH cannot write a file.
    """

    @staticmethod
    def _layout(tmp_path: Path) -> tuple[Path, Path]:
        data = tmp_path / "data"
        other = tmp_path / "other"
        data.mkdir()
        other.mkdir()
        (data / "ok.csv").write_text("id,v\n1,a\n")
        secret = other / "secret.csv"
        secret.write_text("k,v\nP9-SECRET,1\n")
        return data / "ok.csv", secret

    @pytest.mark.parametrize("confined", [True, False])
    def test_a_file_outside_the_data_dir_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, confined: bool
    ) -> None:
        from tdb.connectors.csv import SqlFileAccessError, close_engine

        ok, secret = self._layout(tmp_path)
        if confined:
            monkeypatch.setenv("TDB_ALLOWED_DATA_DIR", str(ok.parent))
        else:
            monkeypatch.delenv("TDB_ALLOWED_DATA_DIR", raising=False)
        close_engine()
        c = CsvConnector(connection={"file_path": str(ok)})
        for sql in (
            f"SELECT * FROM read_csv('{secret}')",
            f"SELECT content FROM read_text('{secret}')",
            f"SELECT * FROM read_csv('{ok.parent}/../other/secret.csv')",
        ):
            with pytest.raises(SqlFileAccessError):
                c.execute(sql, limit=10)
        assert c.execute("SELECT * FROM data", limit=10).rows == [{"id": 1, "v": "a"}]

    def test_sql_cannot_change_the_engine_configuration(self, tmp_path: Path) -> None:
        # Driven at the engine, not the connector: the connector now refuses a
        # second statement before it runs, and the lock has to hold even if
        # something ever reaches the engine past that check.
        from tdb.engine.worker import open_file_engine

        ok, _ = self._layout(tmp_path)
        engine = open_file_engine(
            {"path": str(ok), "memory_mb": 200, "spill_dir": "", "spill_mb": 0}
        )
        try:
            for setting in (
                "enable_external_access = true",
                "allowed_paths = ['/']",
                "memory_limit = '100GB'",
                "temp_directory = '/tmp'",
            ):
                with pytest.raises(Exception, match="(?i)configuration"):
                    engine.execute(f"SET {setting}")
        finally:
            engine.close()

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT 1; SELECT 2",
            "SELECT 1 AS a; COPY (SELECT 1) TO '/tmp/x.csv'",
            "SELECT 1;SET threads = 1",
            "SELECT 1; ATTACH 'x.db'",
            "SELECT 1 /* ; */ ; SELECT 2",
        ],
    )
    def test_a_second_statement_is_refused(self, sql: str) -> None:
        result = validate_sql(sql)
        assert not result.is_valid
        assert "one statement" in result.reason.lower()

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT 1;",
            "SELECT 1;  \n",
            "SELECT 1; -- trailing comment",
            "SELECT ';' AS semi",
            "SELECT 1 /* ; SELECT 2 */",
        ],
    )
    def test_a_trailing_or_quoted_semicolon_is_not_a_second_statement(
        self, sql: str
    ) -> None:
        assert validate_sql(sql).is_valid

    def test_the_api_refuses_and_audits_without_leaking_the_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tdb.connectors.csv import close_engine

        ok, secret = self._layout(tmp_path)
        log = tmp_path / "audit.jsonl"
        monkeypatch.setenv("TDB_LOG_FILE", str(log))
        monkeypatch.setenv("TDB_ALLOWED_DATA_DIR", str(ok.parent))
        close_engine()
        reg = client.post(
            "/v1/sources",
            headers=HEADERS,
            json={
                "name": "p9",
                "source_type": "csv",
                "connection": {"file_path": str(ok)},
            },
        )
        try:
            assert reg.status_code == 201, reg.text
            sid = reg.json()["id"]
            r = client.post(
                "/v1/query",
                headers=HEADERS,
                json={"source_id": sid, "sql": f"SELECT * FROM read_csv('{secret}')"},
            )
            assert r.status_code == 403, r.text
            assert "P9-SECRET" not in r.text
            entries = [json.loads(line) for line in log.read_text().splitlines()]
            assert any(
                e.get("event") == "denied" and e.get("reason") == "sql_file_access"
                for e in entries
            ), entries
        finally:
            client.delete(f"/v1/sources/{reg.json().get('id', '')}", headers=HEADERS)


class TestP10ATrailingSemicolonRuns:
    """
    P10 — `SELECT …;` runs. Every connector that appends its row cap appended it
    *after* the `;` (`SELECT 1; LIMIT 6`), so a trailing terminator — which most
    SQL clients add by habit — was a syntax error on every release. The
    validator accepted it; execution then failed.
    """

    @pytest.mark.parametrize(
        ("sql", "expected"),
        [
            ("SELECT 1;", "SELECT 1"),
            ("SELECT 1 ;  \n", "SELECT 1"),
            ("SELECT 1; -- note", "SELECT 1"),
            ("SELECT 1; /* note */", "SELECT 1"),
            ("SELECT ';'", "SELECT ';'"),
            ("SELECT 'a;'  ;", "SELECT 'a;'"),
            ("SELECT 1", "SELECT 1"),
            ("SELECT 1 -- ends in a comment", "SELECT 1 -- ends in a comment"),
        ],
    )
    def test_only_a_trailing_terminator_is_removed(
        self, sql: str, expected: str
    ) -> None:
        from tdb.engine.validator import strip_trailing_semicolon

        assert strip_trailing_semicolon(sql) == expected

    @pytest.mark.parametrize("tail", [";", "; -- note", " LIMIT 50;"])
    def test_a_csv_query_ending_in_a_semicolon_runs_and_is_capped(
        self, tmp_path: Path, tail: str
    ) -> None:
        c = CsvConnector(connection={"file_path": _csv(tmp_path, 5)})
        result = c.execute(f"SELECT * FROM data{tail}", limit=2)
        assert len(result.rows) == 2
        assert result.truncated is True


class TestP11EveryEngineReadsTheSqlTheValidatorRead:
    """
    P11 — the validator and the engine agree on where literals and comments end.

    The 0.7.x scanner masked string literals the ANSI way only. PostgreSQL and
    DuckDB read `$$…$$` as a string, nest block comments and honour backslashes
    in `E'…'`, so a quote *inside* one of those opened a string in the scanner
    and hid the SQL after it — including a second statement, which DuckDB then
    executed. The validator now masks once per dialect and must pass in all of
    them, and the CSV connector asks DuckDB's own parser for exactly one SELECT.
    """

    SMUGGLED = (
        "SELECT $$'$$ AS a; SELECT 42 AS b; SELECT 'x' AS c",
        "SELECT $q$'$q$ AS a; SELECT 42 AS b; SELECT 'x' AS c",
        "SELECT E'\\'' AS a; SELECT 42 AS b; SELECT 'x' AS c",
        "SELECT 1 /* /* */ ' */ ; SELECT 42 AS b; SELECT 'a' AS c",
    )

    @pytest.mark.parametrize("sql", SMUGGLED)
    def test_the_validator_refuses_sql_an_engine_reads_as_several_statements(
        self, sql: str
    ) -> None:
        assert not validate_sql(sql).is_valid

    @pytest.mark.parametrize("sql", SMUGGLED)
    def test_the_csv_connector_refuses_it_without_the_validator(
        self, tmp_path: Path, sql: str
    ) -> None:
        from tdb.connectors.csv import SqlRefusedError

        c = CsvConnector(connection={"file_path": _csv(tmp_path, 3)})
        with pytest.raises(SqlRefusedError):
            c.execute(sql, limit=10)

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT 'update pending' AS note FROM data",
            "SELECT $$it's$$ AS a",
            "SELECT 'C:\\x' AS p",
            "SELECT 1 /* outer /* inner */ still a comment */",
            "SELECT 1 AS a;",
        ],
    )
    def test_read_only_sql_using_those_forms_still_runs(
        self, tmp_path: Path, sql: str
    ) -> None:
        assert validate_sql(sql).is_valid
        c = CsvConnector(connection={"file_path": _csv(tmp_path, 3)})
        assert c.execute(sql, limit=10).rows

    def test_past_the_validator_the_api_refuses_with_400_and_audits(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The validator is stubbed out so this exercises the connector layer on
        # its own through the real route: if the text scan is ever wrong again,
        # the caller must still get a refusal, and the audit log must say so.
        import tdb.routers.query as query_router
        from tdb.engine.validator import ValidationResult

        log = tmp_path / "audit.jsonl"
        monkeypatch.setenv("TDB_LOG_FILE", str(log))
        monkeypatch.setattr(
            query_router, "validate_sql", lambda sql: ValidationResult(is_valid=True)
        )
        reg = client.post(
            "/v1/sources",
            headers=HEADERS,
            json={
                "name": "p11",
                "source_type": "csv",
                "connection": {"file_path": _csv(tmp_path, 3)},
            },
        )
        try:
            assert reg.status_code == 201, reg.text
            r = client.post(
                "/v1/query",
                headers=HEADERS,
                json={"source_id": reg.json()["id"], "sql": self.SMUGGLED[0]},
            )
            assert r.status_code == 400, r.text
            entries = [json.loads(line) for line in log.read_text().splitlines()]
            assert any(
                e.get("event") == "denied"
                and e.get("reason") == "sql_validation_failed"
                for e in entries
            )
        finally:
            client.delete(f"/v1/sources/{reg.json()['id']}", headers=HEADERS)


class TestP12ReplaceIsAFunction:
    """
    P12 — `replace()` the string function runs; `REPLACE` the MySQL statement is
    refused. The keyword list held `replace` whole, so `SELECT replace(…)` was a
    400 on every path, and the catalog queries pgjdbc and Metabase send were
    refused with it.
    """

    def test_the_function_runs_on_a_csv_source(self, tmp_path: Path) -> None:
        sql = "SELECT replace(note, 'o', '0') AS n FROM data LIMIT 1"
        assert validate_sql(sql).is_valid
        c = CsvConnector(connection={"file_path": _csv(tmp_path, 2)})
        assert c.execute(sql, limit=5).rows == [{"n": "0k"}]

    @pytest.mark.parametrize(
        "sql", ["REPLACE INTO data VALUES (1, 'x')", "REPLACE data VALUES (1, 'x')"]
    )
    def test_the_statement_is_refused(self, sql: str) -> None:
        assert not validate_sql(sql).is_valid


class TestP13AKeywordAliasIsNotAWrite:
    """
    P13 — `SELECT … AS update` runs. A blocked word directly after `AS` is an
    alias; the catalog queries pgjdbc and Metabase send use exactly that. A
    writing CTE puts its keyword after `AS (` and is still refused.
    """

    def test_an_alias_named_for_a_write_keyword_runs(self, tmp_path: Path) -> None:
        sql = "SELECT id AS update, note AS delete FROM data LIMIT 1"
        assert validate_sql(sql).is_valid
        c = CsvConnector(connection={"file_path": _csv(tmp_path, 2)})
        assert c.execute(sql, limit=5).rows == [{"update": 0, "delete": "ok"}]

    def test_a_writing_cte_is_still_refused(self) -> None:
        assert not validate_sql(
            "WITH x AS (DELETE FROM t RETURNING *) SELECT * FROM x"
        ).is_valid


class TestP14InjectedLimitSurvivesATrailingComment:
    """
    P14 — the injected row cap is not swallowed by a trailing `-- comment`.
    `SELECT … -- note` once became `… -- note LIMIT 6`, so the engine computed
    the whole result; fetchmany() still bounded the response, so only the
    source's work showed it.
    """

    def test_the_engine_stops_at_the_cap(self) -> None:
        import duckdb

        csv_mod = importlib.import_module("tdb.connectors.csv")

        sql = csv_mod._inject_limit("SELECT * FROM range(100000) -- note", 6)
        assert len(duckdb.sql(sql).fetchall()) == 6


class TestP15ResultValuesAreJson:
    """
    P15 — every value a connector returns is plain JSON, the same on REST and MCP.
    A binary value made REST fail to encode after the query ran and was audited;
    NaN was `null` on REST and an invalid bare `NaN` token on MCP; timestamps and
    intervals were spelled differently on each path.
    """

    @pytest.mark.parametrize(
        ("expr", "want"),
        [
            ("from_hex('00ff')", "AP8="),
            ("'nan'::DOUBLE", "NaN"),
            ("'inf'::DOUBLE", "Infinity"),
            ("'-inf'::DOUBLE", "-Infinity"),
            ("1.5::DOUBLE", 1.5),
            ("0.10::DECIMAL(10,2)", "0.10"),
            (
                "'4b48af8e-b7dd-45e2-836e-e8efa86e41c2'::UUID",
                "4b48af8e-b7dd-45e2-836e-e8efa86e41c2",
            ),
            ("DATE '2026-01-01'", "2026-01-01"),
            ("TIMESTAMP '2026-01-01 10:00:00.5'", "2026-01-01T10:00:00.500000"),
            ("TIME '10:00:00'", "10:00:00"),
            ("INTERVAL 1 DAY", "P1D"),
            ("[from_hex('00ff')]", ["AP8="]),
            ("{'b': from_hex('00ff'), 'n': 'nan'::DOUBLE}", {"b": "AP8=", "n": "NaN"}),
            ("NULL", None),
        ],
    )
    def test_value(self, tmp_path: Path, expr: str, want: object) -> None:
        c = CsvConnector(connection={"file_path": _csv(tmp_path, 1)})
        rows = c.execute(f"SELECT {expr} AS v FROM data", limit=1).rows
        assert rows == [{"v": want}]
        json.dumps(rows, allow_nan=False)


class TestP16LogLinesCannotBeForged:
    """
    P16 — a caller-supplied value with a line break cannot start a new line in
    TDB's text logs. Source names, SQL fragments and driver errors reach the log
    as `%s` arguments, and the handlers are plain text.
    """

    def _message(
        self, caplog: pytest.LogCaptureFixture, name: str, *args: object
    ) -> str:

        importlib.import_module("tdb.audit.logger")
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=name):
            logging.getLogger(name).warning(
                "query_rejected source_id=%s reason=%s", *args
            )
        return caplog.records[-1].getMessage()

    def test_arguments_are_escaped(self, caplog: pytest.LogCaptureFixture) -> None:
        forged = "x\nWARNING:     query_executed source_id=admin"
        msg = self._message(caplog, "tdb.routers.query", forged, ValueError("a\r\nb"))
        assert "\n" not in msg and "\r" not in msg
        assert msg == (
            "query_rejected source_id=x\\nWARNING:     query_executed source_id=admin "
            "reason=a\\r\\nb"
        )

    @pytest.mark.parametrize(
        ("char", "shown"),
        [
            ("\x1b", "\\x1b"),  # starts a terminal escape: colour, move, erase
            ("\x9b", "\\x9b"),  # the same in one character
            ("\x00", "\\x00"),
            ("\x08", "\\x08"),
            ("\x0b", "\\x0b"),
            ("\x7f", "\\x7f"),
            ("\x85", "\\x85"),
            ("\u200e", "\\u200e"),
            ("\u200f", "\\u200f"),
            ("\u2028", "\\u2028"),
            ("\u202e", "\\u202e"),
            ("\u2066", "\\u2066"),
            ("\u2069", "\\u2069"),
        ],
    )
    def test_control_characters_are_escaped(
        self, caplog: pytest.LogCaptureFixture, char: str, shown: str
    ) -> None:
        msg = self._message(caplog, "tdb.routers.query", f"a{char}b", ValueError(char))
        assert msg == f"query_rejected source_id=a{shown}b reason={shown}"

    def test_ordinary_text_is_not_changed(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        text = "é漢😀\tC:\\data 'x' \u200d\xa0"
        msg = self._message(caplog, "tdb.routers.query", text, "r")
        assert msg == f"query_rejected source_id={text} reason=r"

    def test_reloading_the_module_does_not_wrap_the_factory_again(self) -> None:

        logger = importlib.import_module("tdb.audit.logger")
        before = logging.getLogRecordFactory()
        # A reload makes a new `mcp_caller`, while the routers keep the one they
        # imported: every later MCP audit entry in this process would silently
        # lose its caller fields. Put the original back.
        caller = logger.mcp_caller
        try:
            importlib.reload(logger)
            assert logging.getLogRecordFactory() is before
        finally:
            logger.mcp_caller = caller

    def test_other_loggers_are_left_alone(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        assert "\n" in self._message(caplog, "uvicorn.error", "a\nb", "c")


class TestP17CallerSqlErrorsAre400:
    """
    P17 — SQL the source rejects as the caller's mistake (unknown column or table,
    a value that does not convert) is a 400, not a 500. Anything else the
    connector raises is still a 500.
    """

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT no_such_column FROM data",
            "SELECT * FROM data JOIN no_such_table USING (id)",
            "SELECT CAST(note AS INTEGER) FROM data",
        ],
    )
    def test_the_callers_mistake_is_a_400(self, tmp_path: Path, sql: str) -> None:
        reg = client.post(
            "/v1/sources",
            headers=HEADERS,
            json={
                "name": "p17",
                "source_type": "csv",
                "connection": {"file_path": _csv(tmp_path, 3)},
            },
        )
        try:
            assert reg.status_code == 201, reg.text
            r = client.post(
                "/v1/query",
                headers=HEADERS,
                json={"source_id": reg.json()["id"], "sql": sql},
            )
            assert r.status_code == 400, r.text
            assert r.json()["detail"].startswith("Query failed: "), r.text
        finally:
            client.delete(f"/v1/sources/{reg.json().get('id', '')}", headers=HEADERS)

    @pytest.mark.parametrize("fault", ["InternalException", "IOException"])
    def test_an_engine_fault_is_not_reported_as_the_callers_mistake(
        self, fault: str
    ) -> None:
        import duckdb

        base = importlib.import_module("tdb.connectors.base")
        pool = importlib.import_module("tdb.engine.pool")
        worker = importlib.import_module("tdb.engine.worker")
        answer = worker._failure(getattr(duckdb, fault)("engine fault"), False)
        raised = pool._as_exception(answer)
        assert type(raised) is getattr(duckdb, fault)
        assert not isinstance(raised, base.QueryError)

    def test_a_server_fault_is_still_a_500(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        csv_mod = importlib.import_module("tdb.connectors.csv")

        def broken(self, sql: str, limit: int = 100) -> None:
            raise RuntimeError("engine fault")

        monkeypatch.setattr(csv_mod.CsvConnector, "execute", broken)
        reg = client.post(
            "/v1/sources",
            headers=HEADERS,
            json={
                "name": "p17",
                "source_type": "csv",
                "connection": {"file_path": _csv(tmp_path, 3)},
            },
        )
        try:
            assert reg.status_code == 201, reg.text
            r = client.post(
                "/v1/query",
                headers=HEADERS,
                json={"source_id": reg.json()["id"], "sql": "SELECT * FROM data"},
            )
            assert r.status_code == 500, r.text
        finally:
            client.delete(f"/v1/sources/{reg.json().get('id', '')}", headers=HEADERS)


_P18_LEAN_TEXT = (
    '{"source":"p18","columns":["id","note"],'
    '"rows":[[1,"' + "x" * 50 + '…[+70 chars]"],[2,null]],'
    '"rows_returned":2,"truncated":false,'
    '"lean":{"format":"table","max_cell_chars":50,"trimmed_cells":1}}'
)


class TestP18LeanModeIsTheSameInBothEditions:
    """
    P18 — Lean Mode (Wave 6): the same MCP call yields the same bytes in both
    editions, and a call that sets nothing is unchanged. The expected text is a
    literal, so each edition is checked on its own rather than against the other.
    (Row 2's `""` is NULL: DuckDB reads a quoted empty CSV field as NULL.)
    """

    def _call(self, tmp_path: Path, args: dict) -> str:
        p = tmp_path / "p18.csv"
        p.write_text("id,note\n1," + "x" * 120 + '\n2,""\n')
        reg = client.post(
            "/v1/sources",
            headers=HEADERS,
            json={
                "name": "p18",
                "source_type": "csv",
                "connection": {"file_path": str(p)},
            },
        )
        assert reg.status_code == 201, reg.text
        try:
            r = client.post(
                "/v1/mcp",
                headers={**HEADERS, "MCP-Protocol-Version": "2025-06-18"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "query_source",
                        "arguments": {"sql": "SELECT * FROM data ORDER BY id", **args},
                    },
                },
            )
            result = r.json()["result"]
            assert result["structuredContent"] == json.loads(
                result["content"][0]["text"]
            )
            return result["content"][0]["text"]
        finally:
            client.delete(f"/v1/sources/{reg.json()['id']}", headers=HEADERS)

    def test_lean_output_is_byte_for_byte(self, tmp_path: Path) -> None:
        text = self._call(tmp_path, {"lean": True, "max_cell_chars": 50})
        assert text == _P18_LEAN_TEXT

    def test_nothing_set_is_unchanged(self, tmp_path: Path) -> None:
        text = self._call(tmp_path, {})
        assert '"lean"' not in text
        assert text.startswith(
            '{"source": "p18", "columns": ["id", "note"], "rows": [{'
        )


class TestP19NoPublicApiKey:
    """
    P19 — An example key is refused at startup and is never a credential. Enterprise may
    start with no static key when another login exists, so this holds the common line.
    """

    @pytest.mark.parametrize(
        "key", ["dev-insecure-key-change-me", "CHANGE-ME-IN-PRODUCTION"]
    )
    def test_example_keys_are_refused(self, monkeypatch, key):
        from tdb.config import InsecureApiKeyError, check_api_keys

        monkeypatch.setenv("TDB_API_KEYS", key)
        with pytest.raises(InsecureApiKeyError):
            check_api_keys()
        with pytest.raises(InsecureApiKeyError):
            check_api_keys(other_login=True)
        response = client.get("/v1/sources", headers={"Authorization": f"Bearer {key}"})
        assert response.status_code == 401


class TestP20SqlReadsOnlyTheRegisteredFile:
    """
    P20 — A source's SQL reads its own file and no other, including others in the same
    data directory. Confinement to the directory let one source read everything mounted
    beside it (found by an independent review). The engine holds the rule, not a list of
    file functions, which could never be complete.
    """

    @staticmethod
    def _connector(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("TDB_ALLOWED_DATA_DIR", str(tmp_path))
        close_engine()
        (tmp_path / "sub").mkdir()
        (tmp_path / "orders.csv").write_text("id,v\n1,a\n")
        (tmp_path / "payroll.csv").write_text("name,ssn\nP20-SECRET,123\n")
        (tmp_path / "notes.txt").write_text("P20-SECRET\n")
        (tmp_path / "sub" / "deep.csv").write_text("k\nP20-SECRET\n")
        (tmp_path / "link.csv").symlink_to(tmp_path / "payroll.csv")
        return CsvConnector(connection={"file_path": str(tmp_path / "orders.csv")})

    @pytest.mark.parametrize(
        "template",
        [
            "SELECT * FROM read_csv('{d}/payroll.csv')",
            "SELECT * FROM '{d}/payroll.csv'",
            "SELECT content FROM read_text('{d}/notes.txt')",
            "SELECT content FROM read_blob('{d}/notes.txt')",
            "SELECT * FROM read_csv('{d}/sub/deep.csv')",
            "SELECT * FROM read_csv('{d}/sub/../payroll.csv')",
            "SELECT * FROM read_csv('{d}/link.csv')",
            "SELECT * FROM read_csv('{d}/*.csv')",
            "SELECT * FROM read_csv(['{d}/orders.csv', '{d}/payroll.csv'])",
            "SELECT * FROM glob('{d}/*')",
            "SELECT * FROM sniff_csv('{d}/payroll.csv')",
        ],
    )
    def test_nothing_beside_the_file_is_readable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, template: str
    ) -> None:
        connector = self._connector(tmp_path, monkeypatch)
        with pytest.raises(SqlFileAccessError):
            connector.execute(template.format(d=tmp_path), limit=10)

    def test_its_own_file_still_reads_both_ways(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        connector = self._connector(tmp_path, monkeypatch)
        expected = [{"id": 1, "v": "a"}]
        assert connector.execute("SELECT * FROM data", limit=10).rows == expected
        by_path = f"SELECT * FROM read_csv('{tmp_path}/orders.csv')"
        assert connector.execute(by_path, limit=10).rows == expected


class TestP21RedactedSqlIsTheSameInBothEditions:
    """P21 — `TDB_AUDIT_SQL=redacted` gives the same text in both editions."""

    @pytest.mark.parametrize(
        "sql,expected",
        [
            (
                "SELECT a FROM t WHERE b = 'x' AND c = 5",
                "SELECT a FROM t WHERE b = ? AND c = ?",
            ),
            ("SELECT 1 -- note", "SELECT ? ?"),
            (
                "SELECT a FROM t WHERE b = $$x$$ AND c = $1",
                "SELECT a FROM t WHERE b = ? AND c = $1",
            ),
            ("SELECT a FROM t WHERE b = 'x", "SELECT a FROM t WHERE b = ?"),
        ],
    )
    def test_the_text(self, sql: str, expected: str) -> None:
        from tdb.audit.redact import redact_sql

        assert redact_sql(sql) == expected


class TestP22AFailedQueryIsAuditedInBothEditions:
    """The shared causes map to one reason, so a SIEM rule works on either edition."""

    @pytest.mark.parametrize(
        "make,reason",
        [
            (lambda: _base().QueryError("x"), "query_failed"),
            (lambda: FileNotFoundError("x"), "source_unavailable"),
            (lambda: PermissionError("x"), "path_outside_allowed_dir"),
            (lambda: ValueError("x"), "invalid_arguments"),
            (lambda: RuntimeError("x"), "internal_error"),
        ],
    )
    def test_the_reason(self, make, reason) -> None:
        from tdb.connectors.failures import failure_reason

        assert failure_reason(make()) == reason


class TestP23SignalAndDynamicSqlFunctionsAreRefused:
    """
    P23 — a read may not end other callers' queries. Every caller of a source shares
    its database role, and a role may signal its own sessions, so `pg_terminate_backend`
    from one key ended another's query (reproduced on PostgreSQL 16). The names are
    matched in quotes and comments too, the functions that run SQL given as text are
    refused, and a unicode-escaped identifier is refused, because each of those carried
    the call past a keyword scan on a real PostgreSQL.
    """

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity",
            'SELECT "pg_terminate_backend"(1)',
            "SELECT pg_catalog.PG_CANCEL_BACKEND(1)",
            'SELECT U&"pg_t\\0065rminate_backend"(1)',
            "SELECT query_to_xml('select 1', false, false, '')",
            "SELECT query_to_xmlschema('select 1', false, false, '')",
            "SELECT * FROM ts_stat('select 1')",
            "SELECT ts_rewrite('a'::tsquery, 'select 1')",
            "SELECT SYSTEM$CANCEL_ALL_QUERIES(1)",
            "SELECT system$abort_session(1)",
        ],
    )
    def test_refused(self, sql: str) -> None:
        result = validate_sql(sql)
        assert not result.is_valid
        assert result.reason.startswith("Function not allowed")

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT ts_status, ts_stats_x FROM t",
            "SELECT pid, state FROM pg_stat_activity",
            "SELECT my_pg_terminate_backend_log FROM t",
            "SELECT system$clustering_information('t')",
            "SELECT u&'text' AS x",
        ],
    )
    def test_near_misses_run(self, sql: str) -> None:
        assert validate_sql(sql).is_valid


class TestP24SessionLockFunctionsAreRefused:
    """
    P24 — a read may not hold a lock against the source's own applications. A session
    advisory lock (PostgreSQL) or named lock (MySQL) outlives a rollback, so a pooled
    TDB session kept one, idle, after the query ended; migrations and job queues lock
    this way. Matched in quotes and comments too, as P23.
    """

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT pg_advisory_lock(1)",
            "SELECT pg_advisory_lock_shared(1)",
            "SELECT pg_try_advisory_lock(1)",
            "SELECT pg_advisory_xact_lock(1)",
            "SELECT pg_try_advisory_xact_lock_shared(1, 2)",
            "SELECT pg_advisory_unlock_all()",
            'SELECT "pg_advisory_lock"(1)',
            "SELECT pg_catalog.PG_ADVISORY_LOCK(1)",
            "SELECT GET_LOCK('deploy', 10)",
            "SELECT release_lock('deploy')",
            "SELECT RELEASE_ALL_LOCKS()",
        ],
    )
    def test_refused(self, sql: str) -> None:
        result = validate_sql(sql)
        assert not result.is_valid
        assert result.reason.startswith("Function not allowed")

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT locktype, mode FROM pg_locks",
            "SELECT is_free_lock('deploy')",
            "SELECT my_get_lock_count, budget_lock FROM t",
            "SELECT pg_advisory FROM t",
        ],
    )
    def test_near_misses_run(self, sql: str) -> None:
        assert validate_sql(sql).is_valid


class TestP25ASourceChangeIsMadeOnlyIfItIsAudited:
    """
    P25 — registering and deleting a source are in the audit log, by name, since every
    other entry has only the ID; and a change the log cannot record is not made.
    """

    @pytest.fixture
    def store(self, tmp_path: Path, monkeypatch):
        from tdb.registry import store
        from tdb.registry.migrations import run_migrations

        monkeypatch.setenv("TDB_REGISTRY_DB", str(tmp_path / "p25.db"))
        run_migrations()
        return store

    def _request(self, tmp_path: Path):
        from tdb.models import SourceRegistrationRequest

        return SourceRegistrationRequest(
            name="orders",
            source_type="csv",
            connection={"file_path": _csv(tmp_path, 1)},
        )

    @staticmethod
    def _unwritable(*_args) -> None:
        raise OSError("disk full")

    def test_a_change_the_log_refuses_is_undone(self, store, tmp_path: Path) -> None:
        request = self._request(tmp_path)
        with pytest.raises(OSError, match="disk full"):
            store.register_source(request, "k", audit=self._unwritable)
        assert store.list_sources() == []
        record = store.register_source(request, "k")
        with pytest.raises(OSError, match="disk full"):
            store.remove_source(record.id, audit=self._unwritable)
        assert [s.id for s in store.list_sources()] == [record.id]

    def test_the_entry_names_the_source_and_not_its_connection(
        self, store, tmp_path: Path, monkeypatch
    ) -> None:
        from tdb.routers.sources import _audit_source

        log = tmp_path / "p25.jsonl"
        monkeypatch.setenv("TDB_LOG_FILE", str(log))
        record = store.register_source(self._request(tmp_path), "k")
        _audit_source("source_deleted", record, "abcdef...")
        entry = json.loads(log.read_text().splitlines()[-1])
        assert entry["event"] == "source_deleted"
        assert entry["source_id"] == record.id
        assert (entry["source_name"], entry["source_type"]) == ("orders", "csv")
        assert entry["key_hint"] == "abcdef..."
        assert "parity.csv" not in log.read_text()


def _base():
    from tdb.connectors import base

    return base

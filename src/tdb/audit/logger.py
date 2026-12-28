from __future__ import annotations

import json
import logging
import os
import re
from contextvars import ContextVar
from datetime import UTC, datetime

from tdb.audit.redact import redact_fields, redact_log_value
from tdb.config import get_audit_sql_mode, get_log_file

# Which MCP client wrote an entry, and at what protocol version: set by the MCP
# endpoint for the request it serves, unset on every other path.
mcp_caller: ContextVar[dict | None] = ContextVar("mcp_caller", default=None)


# TDB's own log lines carry caller-supplied text (source names, SQL fragments,
# driver errors). The handlers are plain text and not ours to choose, so a value
# with a line break could forge a log line, and one with a terminal escape could
# recolour or erase lines for whoever reads the log. Escaping at record creation covers
# every logger, handler and call site; tracebacks (exc_info) are left as they are.
# Control characters except tab, the Unicode line separators, and the marks that
# reverse the direction of text.
_UNSAFE = re.compile(
    "[\x00-\x08\x0a-\x1f\x7f-\x9f\u200e\u200f\u2028-\u202e\u2066-\u2069]"
)


def _escape_unsafe(value: str) -> str:
    return _UNSAFE.sub(lambda m: ascii(m.group())[1:-1], value)


def _escaped(value: object) -> object:
    if isinstance(value, str):
        return _escape_unsafe(value)
    if isinstance(value, BaseException):
        return _escape_unsafe(str(value))
    return value


def _redact_record(record: logging.LogRecord) -> None:
    """With TDB_AUDIT_SQL=redacted, a log line holds no value from a statement either.
    A traceback is withheld for its exception's message, which can quote the SQL."""
    if get_audit_sql_mode() != "redacted":
        return
    if record.args:
        if isinstance(record.args, tuple):
            record.args = tuple(redact_log_value(a) for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: redact_log_value(v) for k, v in record.args.items()}
    else:
        record.msg = redact_log_value(record.msg)
    if record.exc_info and record.exc_info[0] is not None:
        kind = record.exc_info[0].__name__
        record.msg = f"{record.msg} [{kind}: traceback withheld by TDB_AUDIT_SQL]"
        record.exc_info = None


def _escaping_record_factory(base):
    def factory(*args, **kwargs):
        record = base(*args, **kwargs)
        if record.name == "tdb" or record.name.startswith(("tdb.", "tdb_enterprise")):
            _redact_record(record)
            record.msg = _escaped(record.msg)
            if isinstance(record.args, tuple):
                record.args = tuple(_escaped(a) for a in record.args)
            elif isinstance(record.args, dict):
                record.args = {k: _escaped(v) for k, v in record.args.items()}
        return record

    factory._tdb_escapes_line_breaks = True
    return factory


# Tests reload every tdb module; wrap the factory once, not once per reload.
if not getattr(logging.getLogRecordFactory(), "_tdb_escapes_line_breaks", False):
    logging.setLogRecordFactory(_escaping_record_factory(logging.getLogRecordFactory()))


def get_logger(name: str) -> logging.Logger:
    """Return a standard Python logger with the given name."""
    return logging.getLogger(name)


def _append(entry: dict) -> None:
    if get_audit_sql_mode() == "redacted":
        entry = redact_fields(entry)
    # 0600 when it creates the file: entries can hold what callers typed.
    descriptor = os.open(get_log_file(), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(descriptor, "a") as f:
        f.write(json.dumps(entry) + "\n")


def log_query(source_id: str, sql: str, rows_returned: int, key_hint: str = "") -> None:
    _append(
        {
            "event": "query",
            "source_id": source_id,
            "sql": sql,
            "rows_returned": rows_returned,
            "key_hint": key_hint,
            **(mcp_caller.get() or {}),
            "ts": datetime.now(UTC).isoformat(),
        }
    )


def log_event(event: str, fields: dict, key_hint: str = "") -> None:
    """Record a change that is neither a query nor a refusal, such as a new source."""
    _append(
        {
            "event": event,
            "key_hint": key_hint,
            **fields,
            "ts": datetime.now(UTC).isoformat(),
        }
    )


def log_denial(
    action: str,
    reason: str,
    source_id: str = "",
    sql: str = "",
    key_hint: str = "",
) -> None:
    """Record an attempt that was refused — auth, authorization, or validation.

    Denials are audit events in their own right: a reviewer asking "who tried
    what and was turned away" is asking this file, not the app log.
    """
    _append(
        {
            "event": "denied",
            "action": action,
            "reason": reason,
            "source_id": source_id,
            "sql": sql,
            "key_hint": key_hint,
            **(mcp_caller.get() or {}),
            "ts": datetime.now(UTC).isoformat(),
        }
    )

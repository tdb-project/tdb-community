import os
from functools import lru_cache

_VALID_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR"}


def get_log_level() -> str:
    level = os.environ.get("TDB_LOG_LEVEL", "INFO").upper()
    return level if level in _VALID_LOG_LEVELS else "INFO"


# Values TDB's own files and docs have shown as examples, so anyone can guess them.
_PLACEHOLDER_API_KEYS = frozenset(
    {
        "dev-insecure-key-change-me",
        "CHANGE-ME-IN-PRODUCTION",
        "your-secret-key",
        "your-secret-key-here",
    }
)


class InsecureApiKeyError(RuntimeError):
    pass


def _configured_api_keys() -> list[str]:
    raw = os.environ.get("TDB_API_KEYS", "")
    return [k.strip() for k in raw.split(",") if k.strip()]


def get_api_keys() -> list[str]:
    """Never a placeholder, even if the startup check did not run."""
    return [k for k in _configured_api_keys() if k not in _PLACEHOLDER_API_KEYS]


def check_api_keys(other_login: bool = False) -> None:
    """
    Stop startup on a key anyone could guess, or on no key when nothing else lets
    anyone in. A default used to be built in, so forgetting the variable gave a server
    with a public credential on an open port, and a warning does not stop that.
    """
    generate = (
        'Generate one with: python3 -c "import secrets; print(secrets.token_hex(32))"'
    )
    configured = _configured_api_keys()
    if any(k in _PLACEHOLDER_API_KEYS for k in configured):
        raise InsecureApiKeyError(
            f"TDB_API_KEYS holds an example value that anyone can guess. {generate}"
        )
    if not configured and not other_login:
        raise InsecureApiKeyError(f"TDB_API_KEYS is not set. {generate}")


def get_audit_sql_mode() -> str:
    """`full`, the default, or `redacted`. Anything else stops startup (check below)."""
    return os.environ.get("TDB_AUDIT_SQL", "full").strip().lower() or "full"


def check_audit_sql_mode() -> None:
    """A mistyped `redacted` must not quietly log every value in full."""
    mode = get_audit_sql_mode()
    if mode not in ("full", "redacted"):
        raise ValueError(f"TDB_AUDIT_SQL must be 'full' or 'redacted', not {mode!r}")


def get_log_file() -> str:
    return os.environ.get("TDB_LOG_FILE", "tdb_audit.jsonl")


def get_registry_db_path() -> str:
    return os.environ.get("TDB_REGISTRY_DB", "data/tdb_registry.db")


def get_allowed_data_dir() -> str | None:
    """
    Directory that CSV ``file_path`` values must reside within.

    When set, the CSV connector rejects any source whose file resolves to a
    path outside this directory (symlinks and ``..`` are resolved first). When
    unset (the default), no restriction is applied — paths are allowed as-is.
    The Docker image sets this to ``/data`` so the bundled deployment is
    confined out of the box.
    """
    val = os.environ.get("TDB_ALLOWED_DATA_DIR", "").strip()
    return val or None


def get_max_request_bytes() -> int:
    """`TDB_MAX_REQUEST_BYTES`: the largest HTTP request body taken, 4 MiB by default.
    An invalid value falls back to the default, never to "none"."""
    default = 4 * 1024 * 1024
    try:
        value = int(os.environ.get("TDB_MAX_REQUEST_BYTES", default))
    except ValueError:
        return default
    return value if value >= 1 else default


def get_query_timeout() -> int:
    """
    `TDB_QUERY_TIMEOUT`: seconds a query may run before TDB stops it, 30 by default.

    `0` disables it. An invalid value falls back to the default, never to "none".
    """
    try:
        value = int(os.environ.get("TDB_QUERY_TIMEOUT", ""))
    except ValueError:
        return 30
    return value if value >= 0 else 30


def _limit_env(name: str, default: int, minimum: int = 1) -> int:
    """An invalid value falls back to the default: a typo never removes a limit."""
    try:
        value = int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default
    return value if value >= minimum else default


def get_max_response_bytes() -> int:
    """`TDB_MAX_RESPONSE_BYTES`: the largest result one query may return, 16 MiB by
    default. A larger one is refused, never cut."""
    return _limit_env("TDB_MAX_RESPONSE_BYTES", 16 * 1024 * 1024)


@lru_cache(maxsize=1)
def _machine_memory_mb() -> int | None:
    """The container's memory limit, or the machine's memory if it has none."""
    found = []
    for path in (
        "/sys/fs/cgroup/memory.max",
        "/sys/fs/cgroup/memory/memory.limit_in_bytes",
    ):
        try:
            with open(path) as f:
                found.append(int(f.read()))
        except (OSError, ValueError):
            continue
    try:
        found.append(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES"))
    except (AttributeError, OSError, ValueError):
        pass
    return min(found) // 2**20 if found else None


def get_engine_memory_mb() -> int:
    """
    `TDB_ENGINE_MEMORY_MB`: what all file queries may use together.

    1024 by default, or 60% of the container's memory if that is less, so that the
    engine reaches its limit before the container reaches its own. Measured on a 917 MB
    CSV: at 1024 everything but a sort of the whole file finished.
    """
    machine = _machine_memory_mb()
    default = 1024 if machine is None else max(128, min(1024, machine * 6 // 10))
    return _limit_env("TDB_ENGINE_MEMORY_MB", default, minimum=128)


def get_engine_workers() -> int:
    """`TDB_ENGINE_WORKERS`: file queries that may run at once; others wait."""
    return _limit_env("TDB_ENGINE_WORKERS", 8)


def get_engine_spill_mb() -> int:
    """`TDB_ENGINE_SPILL_MB`: temporary files one file query may write when it does
    not fit in memory. They hold source data and go when it ends. `0`: none."""
    return _limit_env("TDB_ENGINE_SPILL_MB", 1024, minimum=0)

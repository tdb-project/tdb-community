# The Data-Bridge (TDB) — Community Edition

> Turn any CSV file into a clean, governed, queryable API — with an audit log on every request.

[![License: AGPL v3](https://img.shields.io/badge/license-AGPLv3-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.12+-green.svg)](https://python.org)
[![CI](https://github.com/tdb-project/tdb-community/actions/workflows/ci.yml/badge.svg)](https://github.com/tdb-project/tdb-community/actions/workflows/ci.yml)
[![Docker](https://img.shields.io/badge/docker-ghcr.io-blue.svg)](https://github.com/tdb-project/tdb-community/pkgs/container/tdb-community)

---

## What Is TDB?

TDB is a self-hosted middleware that sits in front of your data and exposes it through a
standard REST and MCP API. You register a data source once; TDB gives it a clean SQL
interface, auto-detects the schema, enforces read-only access, and logs every query to
an audit file. AI tools like Claude and Cursor connect to the MCP endpoint directly —
no custom integration required. And it is lean by design: results are sized for an
agent's context window, so the agent's tokens go on your answer
([Saving tokens](#saving-tokens-lean-mode)).

**Community edition:** one CSV file, one API key, unlimited queries, full audit log.
[Enterprise edition](https://docs.tdb.asvanlabs.com/pricing/) adds PostgreSQL, MySQL, SQL Server, Snowflake, ClickHouse, MongoDB, Parquet and DuckDB sources, as many at once as you need, single sign-on (OIDC) and SCIM, column and row policies, query approvals, paging and streaming, and a hash-chained audit log with Splunk and S3 export.


---

## Quickstart — Docker (Windows, macOS, Linux)

The image is published to GHCR — no `git clone`, no build step, no Python required. You only
need [Docker Desktop](https://www.docker.com/products/docker-desktop/). Put your CSV in a
`data/` folder next to where you run the commands below.

> **Windows: `curl.exe` for the GET, `Invoke-RestMethod` for JSON POSTs.** In PowerShell,
> `curl` is an alias for `Invoke-WebRequest`, so the Step 1 health check types `curl.exe`
> explicitly to get the real curl. For the POST requests that send a JSON body (Steps 2–3),
> PowerShell mangles quoted JSON when handing it to `curl.exe` (the spaces in your SQL get
> split into separate arguments), so the Windows snippets use the native `Invoke-RestMethod`
> cmdlet instead — it's the reliable approach across PowerShell 5.1 and 7.x.

### Step 1 — Run it (detached)

**macOS / Linux:**
```bash
export TDB_API_KEYS=$(python3 -c "import secrets; print(secrets.token_hex(32))")

docker run -d --rm --name tdb -p 8000:8000 \
  -e TDB_API_KEYS \
  -v "$PWD/data:/data:ro" \
  ghcr.io/tdb-project/tdb-community:latest
```

**Windows (PowerShell):**
```powershell
$env:TDB_API_KEYS = (python3 -c "import secrets; print(secrets.token_hex(32))")

docker run -d --rm --name tdb -p 8000:8000 `
  -e TDB_API_KEYS `
  -v "${PWD}\data:/data:ro" `
  ghcr.io/tdb-project/tdb-community:latest
```

`-d` runs TDB **detached** so this same terminal stays free for the next steps — and the
`TDB_API_KEYS` you just generated stays available to them. Naming the container `tdb` lets
the later commands refer to it by name.

> **Image tags.** `:latest` always points to the newest **stable release** (not the tip of
> `main`). For production, pin an immutable release tag like `:0.20.0` (or a `@sha256:` digest);
> `:0.20` floats to the newest patch within a minor. Want unreleased changes? Pull `:edge`,
> which tracks the latest `main` build.

Wait for it to come up. The first start takes about five seconds, and a request sent before
then fails with a connection error, so this waits for the health check rather than calling
it once:

**macOS / Linux:**
```bash
until curl -sf http://localhost:8000/health; do sleep 1; done
# → {"status":"ok"}
```

**Windows (PowerShell):**
```powershell
while (-not (curl.exe -sf http://localhost:8000/health)) { Start-Sleep 1 }
curl.exe http://localhost:8000/health
# → {"status":"ok"}
```

Then open [http://localhost:8000/docs](http://localhost:8000/docs) for the Swagger UI, and
follow logs any time with `docker logs -f tdb`.

> **Want data to survive a restart?** The `--rm` run above is ephemeral. For a persistent
> setup, grab the [`docker-compose.yml`](docker-compose.yml) from this repo (it mounts named
> volumes for the registry and audit log), set `TDB_API_KEYS` in a `.env` file (copy
> `.env.example`), and run `docker compose up -d` instead of the `docker run` above — Steps
> 2–5 are identical. See [Configuration](#configuration) for the variables it reads.

### Step 2 — Register your CSV

**macOS / Linux:**
```bash
curl -X POST http://localhost:8000/v1/sources \
  -H "Authorization: Bearer $TDB_API_KEYS" \
  -H "Content-Type: application/json" \
  -d '{"name":"mydata","source_type":"csv","connection":{"file_path":"/data/your_file.csv"}}'
```

**Windows (PowerShell):**
```powershell
$body = @{
  name        = "mydata"
  source_type = "csv"
  connection  = @{ file_path = "/data/your_file.csv" }
} | ConvertTo-Json

Invoke-RestMethod -Method Post -Uri http://localhost:8000/v1/sources `
  -Headers @{ Authorization = "Bearer $env:TDB_API_KEYS" } `
  -ContentType "application/json" -Body $body
```

Fill in the two placeholders:

- **`name`** (`mydata` above) — any label you choose for this source.
- **`file_path`** (`/data/your_file.csv` above) — the path to *your* CSV **inside the
  container**. Replace `your_file.csv` with your file's name; it must live in the `data/`
  folder you mounted in Step 1, so `/data/<your-file>.csv`.

Column names and types are auto-detected from the CSV header row, so you don't declare a
schema. The response includes the new source's `id` — copy it for Step 3.

> **The table is always named `data`.** Whatever your file or source is called, TDB exposes
> its rows as a single table named `data`. That fixed name — not your filename — is what you
> put in the `FROM` clause in Step 3.

### Step 3 — Query it (REST)

**macOS / Linux:**
```bash
curl -X POST http://localhost:8000/v1/query \
  -H "Authorization: Bearer $TDB_API_KEYS" \
  -H "Content-Type: application/json" \
  -d '{"source_id":"<id-from-step-2>","sql":"SELECT * FROM data","limit":10}'
```

**Windows (PowerShell):**
```powershell
$body = @{
  source_id = "<id-from-step-2>"
  sql       = "SELECT * FROM data"
  limit     = 10
} | ConvertTo-Json

Invoke-RestMethod -Method Post -Uri http://localhost:8000/v1/query `
  -Headers @{ Authorization = "Bearer $env:TDB_API_KEYS" } `
  -ContentType "application/json" -Body $body
```

`SELECT * FROM data` works on any CSV — swap it for any read-only query you like. The
**column names are exactly your CSV's header row** (run `SELECT * FROM data` once to see
them). The optional `limit` field caps the response: it defaults to **100** and is hard-capped
at **1,000**, so a bare `SELECT *` returns at most those rows regardless of your SQL.

**Read-only is enforced.** A query is one statement that starts with `SELECT` or
`WITH`, and any of these keywords — `INSERT`, `UPDATE`, `DELETE`, `DROP`, `CREATE`,
`ALTER`, `TRUNCATE`, `REPLACE`, `MERGE` (case-insensitive) — is rejected with a `400`
(the `replace()` string function is fine).
Keywords inside string literals and comments don't count; SQL whose literals or
comments different SQL engines would read differently is refused. Aggregations,
`WHERE`, `JOIN` (the single table is `data`), `GROUP BY`, `ORDER BY` and CTEs are all
fine.

### Step 4 — Connect an AI tool (MCP)

TDB exposes a standard [MCP](https://modelcontextprotocol.io) endpoint at `/v1/mcp`. The
Community Edition ships one tool, `query_source`. In VS Code, the free
[TDB extension](https://marketplace.visualstudio.com/items?itemName=tdb-project.tdb-vscode)
connects in one command. See [Connecting an MCP Client](#connecting-an-mcp-client) below
for Claude Code, Claude Desktop, Cursor, VS Code and other clients. To make results
smaller for the agent, see [Saving tokens](#saving-tokens-lean-mode).

### Step 5 — Check the audit log

Every query — REST or from an AI tool — is appended to a local NDJSON file inside the container:

**macOS / Linux:**
```bash
docker exec tdb cat /app/tdb_audit.jsonl | tail -3
```

**Windows (PowerShell):**
```powershell
docker exec tdb cat /app/tdb_audit.jsonl | Select-Object -Last 3
```

Each line is a self-contained JSON object — one attempt, one line:

```json
{"event":"query","source_id":"3f9c2a7e-…","sql":"SELECT * FROM data LIMIT 10","rows_returned":10,"key_hint":"a1b2c3…","ts":"2026-06-20T12:34:56.789012+00:00"}
{"event":"denied","action":"query","reason":"sql_validation_failed","source_id":"3f9c2a7e-…","sql":"DROP TABLE data","key_hint":"a1b2c3…","ts":"2026-06-20T12:35:01.114233+00:00"}
```

| Field | Meaning |
|---|---|
| `event` | `"query"` for a query that ran, `"denied"` for an attempt that was refused, `"source_registered"` or `"source_deleted"` for a change to the source (from 0.20.0), which also names it: `source_name`, `source_type`. |
| `source_id` | The registered source the query ran against. |
| `sql` | The exact SQL submitted (REST or via the MCP tool). |
| `rows_returned` | Row count in the response (after the 1,000-row cap). `"query"` events only. |
| `key_hint` | First 6 characters of the API key used, then `…`. **The raw key is never written** — this is only enough to tell two keys apart. |
| `ts` | UTC timestamp, ISO-8601 with a `+00:00` offset so SIEM tools and log parsers place it correctly. |
| `mcp_client`, `mcp_protocol` | MCP requests only: which AI client made the call (its self-reported name, or its `User-Agent`) and the MCP protocol version it used. |

**Denied attempts are audit events too.** Anything refused — a bad API key, a
non-`SELECT` statement, an unknown source, a file outside `TDB_ALLOWED_DATA_DIR` —
writes an `event: "denied"` line rather than disappearing into the app log. Two extra
fields describe it:

| Field | Meaning |
|---|---|
| `action` | What was attempted: `auth`, `query`, `register`, `mcp_auth`, or `mcp_query`. |
| `reason` | Machine-readable cause — e.g. `invalid_api_key`, `missing_api_key`, `sql_validation_failed`, `source_not_found`, `path_outside_allowed_dir`, `file_unreadable`, `registry_conflict`. |

Because it's newline-delimited JSON, you can stream it straight into `jq`, Loki, or any
log pipeline — e.g. `docker exec tdb cat /app/tdb_audit.jsonl | jq 'select(.rows_returned > 100)'`.
To review refused attempts specifically:
`docker exec tdb cat /app/tdb_audit.jsonl | jq 'select(.event == "denied")'`.

### Kubernetes

A Helm chart is in [`charts/tdb-community`](charts/tdb-community): one pod, a persistent
volume for the registry and audit log, your CSVs mounted read-only, non-root with a
read-only root filesystem. See its [README](charts/tdb-community/README.md) or the
[Kubernetes guide](https://docs.tdb.asvanlabs.com/deployment/kubernetes/).

### Stopping TDB

When you're done, stop the container from the same terminal:

```bash
docker stop tdb
```

Because it was started with `--rm`, stopping also **removes** it — the ephemeral registry and
audit log are discarded. For a setup that survives restarts, use the Compose option noted in
Step 1.

---

## Run from source (optional — contributors / no Docker)

**Most users should use the Docker quickstart above.** This path is for contributors,
or for running without Docker. Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
# 1. Clone and install
git clone https://github.com/tdb-project/tdb-community
cd tdb-community
pip install uv
uv sync

# 2. Start the server
# macOS / Linux:
TDB_API_KEYS=my-dev-key uv run tdb serve

# Windows (PowerShell):
# $env:TDB_API_KEYS="my-dev-key"; uv run tdb serve

# → Starting TDB on http://127.0.0.1:8000

# 3. Register a CSV
uv run tdb register /path/to/your/file.csv --name mydata
# → Source registered.  ID: <uuid>  Name: mydata

# 4. Query it
uv run tdb query "SELECT * FROM data LIMIT 10"

# 5. JSON or CSV output (column names are your CSV's header row)
uv run tdb query "SELECT * FROM data" --output json
uv run tdb query "SELECT * FROM data" --output csv
```

---

## Connecting an MCP Client

TDB exposes a standard [MCP](https://modelcontextprotocol.io) endpoint at `/v1/mcp` using the
**Streamable HTTP** transport. Any MCP-compatible client can connect — no local proxy or extra
process required.

**Verify the endpoint is reachable:**

**macOS / Linux:**
```bash
curl -s -X POST http://localhost:8000/v1/mcp \
  -H "Authorization: Bearer YOUR_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05"}}'
```

**Windows (PowerShell):**
```powershell
$body = @{
  jsonrpc = "2.0"
  id      = 1
  method  = "initialize"
  params  = @{ protocolVersion = "2024-11-05" }
} | ConvertTo-Json

Invoke-RestMethod -Method Post -Uri http://localhost:8000/v1/mcp `
  -Headers @{ Authorization = "Bearer YOUR_API_KEY" } `
  -ContentType "application/json" -Body $body
```

A successful response returns a JSON-RPC result with `serverInfo` and `capabilities`.

TDB speaks MCP `2024-11-05`, `2025-06-18`, `2025-11-25` and `2026-07-28` on this
one endpoint, so older and current clients both connect unchanged. See the
[MCP reference](https://docs.tdb.asvanlabs.com/api/mcp/#protocol-versions) for
what each version adds.

### Saving tokens (Lean Mode)

Every result an agent reads is paid for in its context window. From 0.13.0,
`query_source` takes two opt-in arguments:

- `lean: true` sends rows as arrays in `columns` order instead of objects that repeat
  every column name. Lossless. Measured with Claude Code: a 100-row result went from
  10,412 to 6,868 tokens, with the same answers on a 21-question check.
- `max_cell_chars: N` cuts text longer than N characters (minimum 50) and marks each
  cut `…[+N chars]`, so the agent knows to fetch that value on its own if it needs it.
  Lossy, so never switched on by `lean: true`.

Ask for it in the prompt (*"use lean: true"*), or turn it on for every call with
`-e TDB_LEAN_MODE=on` on `docker run`. A call's own arguments win, and `lean: false`
always gets the default format back. With nothing set, nothing changes. The clients
below have no Lean setting of their own: it is set here, on the server. Details in the
[MCP reference](https://docs.tdb.asvanlabs.com/api/mcp/#saving-tokens-lean-mode).

Push work into the SQL as well: `GROUP BY` and `WHERE` run in the database, so the
agent reads the answer rather than the rows behind it.

---

### VS Code (Copilot / MCP extension)

**Easiest:** install the free [TDB extension](https://marketplace.visualstudio.com/items?itemName=tdb-project.tdb-vscode)
(also on [Open VSX](https://open-vsx.org/extension/tdb-project/tdb-vscode)), run
**TDB: Connect to Server**, and enter `http://localhost:8000` and your key. The key is
kept in VS Code's secret storage. Use a local **Agent** chat: Copilot CLI sessions
don't receive the extension's key (VS Code does not pass secrets to them), so TDB
refuses their calls with `missing_api_key`. To configure it by hand instead:

Open or create `%APPDATA%\Code\User\mcp.json` (Windows) or `~/.config/Code/User/mcp.json` (Mac/Linux):

```json
{
  "servers": {
    "tdb": {
      "type": "http",
      "url": "http://localhost:8000/v1/mcp",
      "headers": {
        "Authorization": "Bearer YOUR_API_KEY",
        "MCP-Protocol-Version": "2025-11-25"
      }
    }
  }
}
```

VS Code agrees `2025-11-25` with the server but never repeats the `MCP-Protocol-Version`
header, so without that line TDB answers later requests as `2024-11-05` and your agent
misses tool titles, read-only hints and structured results. The extension adds it for you.

Save the file, then open the Command Palette (`Ctrl+Shift+P`) and run **MCP: List Servers** to confirm `tdb` shows as connected.

> **Note:** Do not use `type: "stdio"` with a `curl` command — curl is a one-shot tool, not a
> persistent process, and will produce an `ENOENT` or immediate disconnect error.

---

### Claude Code

Install the TDB plugin in a terminal (Claude Code 2.1.292 or later):

```bash
claude plugin install tdb --marketplace tdb-project/tdb-connectors
```

Then, in Claude Code, run `/plugin configure tdb@tdb-connectors` to enter
`http://localhost:8000` and your key, and `/reload-plugins` to connect. `/mcp` should show
`tdb` as connected. The key goes into your system's credential store, not into settings.

Or add the server by hand:

```bash
claude mcp add --transport http tdb http://localhost:8000/v1/mcp --header "Authorization: Bearer YOUR_API_KEY"
```

The default `local` scope keeps the key in your user configuration, not in the project.
Claude Code connects on MCP `2026-07-28`, the newest revision (tested with Claude Code
2.1.310); the audit log names it `claude-code/<version>`.

### Claude Desktop

Download `tdb.mcpb` from the
[latest tdb-connectors release](https://github.com/tdb-project/tdb-connectors/releases/latest)
and open it to install. Then enter `http://localhost:8000` and your key in **Settings →
Extensions → The Data-Bridge (TDB)**. The `query_source` tool will appear in the tools list.

A `url` entry in `claude_desktop_config.json` does not connect: that file is for local
servers Claude Desktop starts itself.

---

### Cursor

Open **Cursor Settings → MCP** and add a new server, or edit `.cursor/mcp.json` in your project root:

```json
{
  "mcpServers": {
    "tdb": {
      "type": "http",
      "url": "http://localhost:8000/v1/mcp",
      "headers": {
        "Authorization": "Bearer YOUR_API_KEY"
      }
    }
  }
}
```

---

### Windsurf (Cascade)

Edit `~/.codeium/windsurf/mcp_config.json`. Windsurf uses `serverUrl`, **not** `url` —
pasting the Cursor block above as-is will silently fail to connect:

```json
{
  "mcpServers": {
    "tdb": {
      "serverUrl": "http://localhost:8000/v1/mcp",
      "headers": {
        "Authorization": "Bearer YOUR_API_KEY"
      }
    }
  }
}
```

Reload Cascade's MCP panel from the Windsurf sidebar to pick up the change.

---

### JetBrains IDEs (IntelliJ, PyCharm, WebStorm, etc.)

Via the **AI Assistant** plugin (2025.2+): **Settings → Tools → AI Assistant →
Model Context Protocol (MCP) → Add**. JetBrains' documented HTTP config is URL-only —
there's no documented field for the `Authorization` header:

```json
{ "mcpServers": { "tdb": { "url": "http://localhost:8000/v1/mcp" } } }
```

If your IDE's Add dialog has no headers field, add the server as a **command**
instead, using [`mcp-remote`](https://github.com/geelen/mcp-remote) to inject the
header over stdio (requires Node.js):

| Field | Value |
|---|---|
| Command | `npx` |
| Arguments | `-y mcp-remote http://localhost:8000/v1/mcp --header "Authorization: Bearer YOUR_API_KEY"` |

---

### Cline (VS Code extension)

Cline sidebar → **MCP Servers → Configure MCP Servers** opens a JSON file. Set
`"type": "streamableHttp"` explicitly — omitting it makes Cline fall back to the
deprecated SSE transport, which TDB doesn't speak, and the server will show as
added but never connect:

```json
{
  "mcpServers": {
    "tdb": {
      "type": "streamableHttp",
      "url": "http://localhost:8000/v1/mcp",
      "headers": {
        "Authorization": "Bearer YOUR_API_KEY"
      },
      "disabled": false,
      "autoApprove": []
    }
  }
}
```

---

### Available MCP Tool

The single MCP tool exposed is `query_source`. It accepts:
- `sql` (required) — a SQL `SELECT` statement; use `data` as the table name.
- `source_name` (optional) — the registered source to query, by name (any case) or UUID. Defaults to the only registered source (Community Edition has just one).

Returns rows as JSON inside a JSON-RPC `tools/call` result envelope.

#### Calling the tool directly

You rarely call this by hand — your AI assistant does it for you — but it's useful for
testing the endpoint. Invoke `query_source` with a `tools/call` request:

**macOS / Linux:**
```bash
curl -s -X POST http://localhost:8000/v1/mcp \
  -H "Authorization: Bearer YOUR_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"query_source","arguments":{"sql":"SELECT * FROM data LIMIT 5"}}}'
```

**Windows (PowerShell):**
```powershell
$body = @{
  jsonrpc = "2.0"
  id      = 2
  method  = "tools/call"
  params  = @{ name = "query_source"; arguments = @{ sql = "SELECT * FROM data LIMIT 5" } }
} | ConvertTo-Json -Depth 5

Invoke-RestMethod -Method Post -Uri http://localhost:8000/v1/mcp `
  -Headers @{ Authorization = "Bearer YOUR_API_KEY" } `
  -ContentType "application/json" -Body $body
```

The result envelope wraps the rows as JSON text — the inner payload carries
`source`, `columns`, `rows`, `rows_returned`, and `truncated` (true when the
1,000-row cap dropped rows):

```json
{
  "jsonrpc": "2.0",
  "id": 2,
  "result": {
    "content": [
      { "type": "text", "text": "{\"source\": \"mydata\", \"columns\": [...], \"rows\": [...], \"rows_returned\": 5, \"truncated\": false}" }
    ]
  }
}
```

#### Querying from an AI assistant

Once the server is configured in your client (see above), you don't write SQL — you ask
in plain language and the assistant calls `query_source` for you, writing the SQL against
the `data` table. After connecting in any of the clients above, try prompts like:

- *"Using the tdb `query_source` tool, how many rows are in my data?"*
- *"Show me the first 5 rows."*
- *"What columns does the dataset have, and what does a typical row look like?"*
- *"List the top 10 customers by revenue, highest first."*
- *"How many records have country = 'IN'?"*

TDB enforces read-only access and caps every response at 1,000 rows, so the assistant
can explore freely without being able to modify your data. If a result was capped, the
`truncated` flag tells the model to narrow the query (add a `WHERE` or aggregate instead
of `SELECT *`).

> **Tip (VS Code):** if the assistant doesn't reach for the tool, name it explicitly —
> "use the **tdb** server's `query_source` tool" — or confirm it's connected via
> **MCP: List Servers** in the Command Palette.

---

## What's Included

| Feature | Details |
|---|---|
| CSV data source | One registered source at a time; SQL reads only that file |
| Auto schema detection | Column names and types inferred from CSV |
| SQL query endpoint | Read-only: `SELECT` and `WITH` only, one statement per query; writes are refused and audited |
| Row limit | Max 1,000 rows per response, with `truncated` telling you when rows were withheld |
| Query limits | A result over 16 MB is refused, a query stops after 30 seconds, and all queries share one memory limit; each can be changed |
| API key auth | `Authorization: Bearer <key>` — single static key |
| MCP server | One tool, `query_source`, for Claude, Cursor, VS Code and other MCP clients; speaks MCP `2026-07-28` and the earlier handshake revisions |
| Audit log | Every query, refused attempt and failed query, and each source registered or deleted, as NDJSON (`TDB_LOG_FILE`); MCP entries name the AI client; `TDB_AUDIT_SQL=redacted` keeps values out |
| CLI | `tdb serve`, `tdb register`, `tdb query` |
| Docker | One `docker run`, or Docker Compose for a persistent setup |
| OpenAPI / Swagger | Auto-generated at `/docs` |

---

## Community vs Enterprise

| | Community (this repo) | Enterprise |
|---|---|---|
| Data sources | One CSV source | CSV, Parquet, DuckDB, PostgreSQL, MySQL, SQL Server, Snowflake, ClickHouse, MongoDB; unlimited sources |
| Auth | Single static API key | Key rotation and management, JWT, OAuth 2.1 with PKCE, per-key rate limits; single sign-on (OIDC) and SCIM on Mid-Market |
| Access control | — | RBAC (read / readwrite / admin), MCP tool allow-lists per key; column and row policies and query approvals (a person approves sensitive reads) on Mid-Market |
| Tenants | — | Several teams or customers on one deployment, each with its own sources, keys and audit log, on Enterprise |
| MCP | `query_source` | Seven tools, prompt-injection filtering, schema annotations |
| SQL clients and BI tools | — | PostgreSQL wire gateway: Metabase, DBeaver, `psql` connect unchanged |
| Named views | — | YAML views with typed parameters |
| Row limit | 1,000 per response | 1,000 by default, configurable; page with a cursor or stream past it |
| Audit log | Local NDJSON | Hash-chained and verifiable, changes to API keys recorded too, sealed-segment retention, Splunk and S3 export |
| Observability | Health check | Prometheus metrics, schema caching |

SAML is built on request.

See the [full edition comparison](https://docs.tdb.asvanlabs.com/pricing/) — email <hello@tdb.asvanlabs.com> for pricing and a free 30-day evaluation.

---

## REST API reference

All endpoints are served under `/v1` and require `Authorization: Bearer <key>` unless
noted. The live, auto-generated request/response schemas are at
[`/docs`](http://localhost:8000/docs) (Swagger UI) — this table is the at-a-glance map.

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `POST` | `/v1/sources` | ✅ | Register a CSV source (`201`; `409` if one is already registered) |
| `GET` | `/v1/sources` | ✅ | List registered sources |
| `GET` | `/v1/sources/{id}` | ✅ | Get one source's full detail |
| `DELETE` | `/v1/sources/{id}` | ✅ | Remove a source (`204`) |
| `GET` | `/v1/sources/{id}/schema` | ✅ | Column names and inferred types — no rows |
| `POST` | `/v1/query` | ✅ | Run a read-only `SELECT` (max 1,000 rows) |
| `POST` | `/v1/mcp` | ✅ * | MCP JSON-RPC endpoint (`initialize`, `ping`, `tools/list`, `tools/call`) |
| `GET` | `/health` | — | Liveness probe → `{"status": "ok"}` |
| `GET` | `/` | — | Service banner and version |

\* On `/v1/mcp`, the `initialize` handshake and `ping` are unauthenticated so clients can
discover the server; `tools/list` and `tools/call` require the Bearer key. A request from
a browser page on another origin is refused with 403.

---

## Configuration

All configuration is via environment variables:

| Variable | Default | Description |
|---|---|---|
| `TDB_API_KEYS` | — | Required. Comma-separated list of valid API keys |
| `TDB_REGISTRY_DB` | `data/tdb_registry.db` | SQLite registry path |
| `TDB_AUDIT_SQL` | `full` | `redacted` replaces values in stored statements and engine errors with `?`, and adds `sql_redacted` and `sql_sha256` |
| `TDB_LOG_FILE` | `tdb_audit.jsonl` | Audit log output path. Default writes to the server's working directory; `.env.example` overrides this to `logs/tdb_audit.jsonl` for Docker. |
| `TDB_LOG_LEVEL` | `INFO` | Log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `TDB_MAX_REQUEST_BYTES` | `4194304` | Largest HTTP request body accepted, in bytes (from 0.18.5). A larger one is refused with `413`. |
| `TDB_QUERY_TIMEOUT` | `30` | Seconds a query may run before it is stopped with `504`. `0` means no limit. |
| `TDB_MAX_RESPONSE_BYTES` | `16777216` | Largest query result returned, in bytes. A larger one is refused with `400`. |
| `TDB_ENGINE_MEMORY_MB` | `1024` | Memory all running queries may use together, or 60% of the container's memory if that is less. A query that needs more is refused with `400`. |
| `TDB_ENGINE_WORKERS` | `8` | Queries that may run at once. More wait up to 30 seconds, then get `503`. |
| `TDB_ENGINE_SPILL_MB` | `1024` | Temporary disk space one query may use in the system's temporary directory. `0` turns it off. |
| `TDB_PORT` | `8000` | Server port. Used by both Docker Compose and the local `tdb serve` command. |
| `TDB_URL` | `http://localhost:8000` | Server URL used by the CLI (`tdb register`, `tdb query`). Set this if the server runs on a non-default port or remote host. |
| `TDB_DATA_DIR` | `./data` | Docker Compose only. Host directory mounted read-only into the container at `/data`; register CSVs using `file_path: /data/your_file.csv`. |
| `TDB_ALLOWED_DATA_DIR` | _(unset)_ | Security. When set, registered CSV `file_path` values must resolve to a path inside this directory (symlinks and `..` are resolved first); anything outside is rejected with `403`. Unset means no restriction. The Docker image defaults this to `/data`, so the bundled deployment is confined out of the box. For a bare `tdb serve`, set it to the folder holding your CSVs. |

Copy `.env.example` to `.env` and edit before first run.

---

## Development

Contributing? See [CONTRIBUTING.md](CONTRIBUTING.md) for the full workflow,
branch strategy, and PR checklist. The common commands:

```bash
# Install dev dependencies
uv sync --extra dev

# Run tests
uv run pytest

# Lint
uv run ruff check src/ tests/

# Format check
uv run ruff format --check src/ tests/
```

---

## Troubleshooting

When a request fails, the HTTP status (or JSON-RPC error code) tells you what went wrong:

| Status | What it means | Likely cause & fix |
|---|---|---|
| `401` Unauthorized | Bad or missing API key | The `Authorization: Bearer <key>` header doesn't match a value in `TDB_API_KEYS`. Over MCP this surfaces as JSON-RPC error `-32001`. Check the key and that the env var is set on the server. |
| `403` Forbidden | CSV path outside the allowed directory | `TDB_ALLOWED_DATA_DIR` is set and the `file_path` resolves (symlinks / `..` expanded) outside it. Move the CSV inside that directory, or adjust the variable. In Docker it defaults to `/data`, so register paths as `/data/<file>.csv`. |
| `404` Not Found | Unknown `source_id` | The id doesn't match a registered source. Re-list with `GET /v1/sources` and copy the current `id` (it changes when you re-register). |
| `409` Conflict | A source is already registered | Community Edition allows **one source at a time**. `DELETE /v1/sources/{id}` the existing one first, or upgrade to Enterprise for unlimited sources. |
| `400` Bad Request | Rejected SQL or bad registration | Either the SQL isn't a plain `SELECT` / contains a blocked keyword, or the CSV `file_path` is missing/unreadable at registration time. A query past a size or memory limit is also `400`, and names the setting. |
| `413` Content Too Large | The request body is over the limit | Send a smaller request, or raise `TDB_MAX_REQUEST_BYTES` (4 MB by default). |
| `503` Service Unavailable | Source file is gone, or every worker is busy | The CSV was moved or deleted **after** registration: restore the file at its registered path, or delete and re-register the source. If the message names `TDB_ENGINE_WORKERS`, try again shortly. |
| `504` Gateway Timeout | The query ran past `TDB_QUERY_TIMEOUT` | Narrow the query, or raise the limit (30 seconds by default). |

**MCP-specific gotchas:**

- **`type: "stdio"` with a `curl` command won't work.** TDB speaks Streamable HTTP — use
  `"type": "http"` with the `/v1/mcp` URL (see [Connecting an MCP Client](#connecting-an-mcp-client)). A stdio + curl config produces an immediate `ENOENT`/disconnect.
- **Handshake works but tools don't.** `initialize` is intentionally unauthenticated, so a
  reachable server can still reject `tools/list` / `tools/call` with `-32001` if the Bearer
  key is wrong or missing. Fix the `Authorization` header in your client config.

Still stuck? Turn up detail with `TDB_LOG_LEVEL=DEBUG`, follow logs via `docker logs -f tdb`,
and check the [audit log](#step-5--check-the-audit-log) to see exactly what SQL reached the server.

---

## License

[AGPLv3](LICENSE) — free to use, modify, and self-host.
If you distribute a modified version as a network service, you must release your changes under the same license.

Enterprise features and a commercial license (no AGPL obligations) are described on the [editions page](https://docs.tdb.asvanlabs.com/pricing/).

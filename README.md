# Microsoft SQL Server MCP Server

[![PyPI](https://img.shields.io/pypi/v/microsoft_sql_server_mcp)](https://pypi.org/project/microsoft_sql_server_mcp/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

<a href="https://glama.ai/mcp/servers/29cpe19k30">
  <img width="380" height="200" src="https://glama.ai/mcp/servers/29cpe19k30/badge" alt="Microsoft SQL Server MCP server" />
</a>

A Model Context Protocol (MCP) server for secure SQL Server database access.

## Features

- 🔍 List database tables
- 📊 Execute SQL queries (read-only by default; optional write mode)
- 🔐 Multiple authentication methods (SQL, Windows, Azure AD)
- 🏢 LocalDB and Azure SQL support
- 🔌 Custom port configuration
- 🧩 Opt-in JSON and standards-compliant CSV query results
- 📦 Optional file-backed storage and pagination for oversized results

## Quick Start

### Install with an MCP client

Add the server to your MCP client configuration:

```json
{
  "mcpServers": {
    "mssql": {
      "command": "uvx",
      "args": ["--from", "microsoft-sql-server-mcp", "mssql_mcp_server"],
      "env": {
        "MSSQL_SERVER": "localhost",
        "MSSQL_DATABASE": "your_database",
        "MSSQL_USER": "your_username",
        "MSSQL_PASSWORD": "your_password"
      }
    }
  }
}
```

## Configuration

### Basic SQL Authentication
```bash
MSSQL_SERVER=localhost          # Required
MSSQL_DATABASE=your_database    # Required
MSSQL_USER=your_username        # Required for SQL auth
MSSQL_PASSWORD=your_password    # Required for SQL auth
```

### Windows Authentication
```bash
MSSQL_SERVER=localhost
MSSQL_DATABASE=your_database
MSSQL_WINDOWS_AUTH=true         # Use Windows credentials
```

### Azure SQL Database
```bash
MSSQL_SERVER=your-server.database.windows.net
MSSQL_DATABASE=your_database
MSSQL_USER=your_username
MSSQL_PASSWORD=your_password
# Encryption is automatic for Azure
```

### Optional Settings
```bash
MSSQL_PORT=1433                 # Custom port (default: 1433)
MSSQL_ENCRYPT=true              # Force encryption (uses pymssql `encryption=require`)
MSSQL_TRUST_SERVER_CERTIFICATE=true  # Trust SQL Server TLS cert (default: true for non-Azure encrypt, false for Azure)
MSSQL_QUERY_TIMEOUT=300         # Query timeout in seconds (default: 300). Queries exceeding this limit are automatically terminated.
MSSQL_ALLOW_WRITES=1            # Allow INSERT/UPDATE/DELETE; tool name becomes execute_sql (default: read-only `query` tool)
MSSQL_COMMAND=query             # Optional override for the MCP tool name
```

### Read-only vs write mode

By default the server exposes a **`query`** tool that only accepts a **single** read-only `SELECT` / `WITH` / set-operation statement (parsed as T-SQL) and sets `readOnlyHint` (so Cursor Ask mode can use it). Stacked batches (`SELECT …; INSERT …`), `SELECT INTO`, `EXEC`, and other non-SELECT statements are rejected **before** they reach the database driver.

Set `MSSQL_ALLOW_WRITES=1` to expose **`execute_sql`** and allow writes. Prefer a **least-privilege read-only SQL login** for the default mode — the parser is fail-closed defense in depth, not a substitute for database permissions, and does not claim to prove arbitrary T-SQL is free of side effects.

## Query Result Formats
The default remains `legacy`. Set `MSSQL_RESULT_FORMAT` to `json` or `csv`, or
override one `query` call (or `execute_sql` in write mode) with its
`result_format` argument. JSON uses
compact `columns` and `rows` arrays; `NULL` is `null` and Unicode and delimiters
are preserved. `legacy` remains available for existing clients.

```bash
MSSQL_RESULT_FORMAT=json        # legacy, json, or csv
```

### Oversized Results
File-backed storage is opt-in via `MSSQL_RESULT_OUTPUT_DIR`. Results exceeding the
inline row or byte threshold are written as complete JSON files; MCP receives
metadata and preview rows instead of the full result.

```bash
MSSQL_RESULT_OUTPUT_DIR=/private/mssql-results
MSSQL_RESULT_MAX_INLINE_ROWS=200
MSSQL_RESULT_MAX_INLINE_BYTES=32768
```

Set `store_result: true` to force storage. Stored results can be read with
`get_sql_result` (bounded row pages) or `read_sql_result_chunk` (bounded file chunks).

Queries use bounded `fetchmany` batches before serialization and storage. Results
within the budgets below are still materialized in memory; this is not streaming
file output. Oversized queries fail explicitly instead of returning partial data.

### Concurrency and memory budgets

```bash
MSSQL_MAX_CONCURRENT_REQUESTS=4  # Active blocking handlers, read once at startup
MSSQL_MAX_PENDING_REQUESTS=64    # Additional admitted work, read once at startup
MSSQL_MAX_RESULT_ROWS=100000     # Maximum rows collected per query/resource
MSSQL_MAX_RESULT_BYTES=67108864  # 64 MiB data budget per result
```

All four limits must be positive integers. SQL, result serialization, row-page
loading and file I/O run through `asyncio.to_thread`; `list_tools` performs no
filesystem I/O. Excess requests receive a retryable busy error. A cancelled
request retains its worker slot until the underlying blocking operation exits;
queued cancelled requests are skipped. Cancellation does **not** guarantee that
SQL stopped or that a write was rolled back. Do not blindly retry writes.

The byte budget counts normalized JSON/legacy cell bytes plus columns, not total
process RSS. Python objects, serialization copies and database-driver buffering
add overhead; a single large SQL value is allocated before it can be checked.
Use narrower projections and lower concurrency on memory-constrained hosts.
The existing page-source byte limit separately bounds full-file pagination loads.
Limits affect existing legacy clients too; raise them deliberately for larger
trusted workloads. A result exceeding a fetch budget is rejected before commit
in write mode and the connection is rolled back.

Stored-file quota, expiry cleanup, publication and read snapshots are protected
by a thread lock and a cross-process `.store.lock`. All processes sharing a store
must use this implementation and consistent limits. Use a private local directory;
network-filesystem locking is not supported. Do not remove the lock file while
servers are running. The quota covers published result JSON files, not lock
metadata or temporary writes. Results can be evicted between client requests;
an unknown/expired ID is an expected error, not a permanent export guarantee.

#### Advanced result limits

These settings apply when `MSSQL_RESULT_OUTPUT_DIR` is configured. Byte values
are UTF-8 sizes; `0` disables a limit where noted.

| Environment variable | Default | Purpose |
| --- | ---: | --- |
| `MSSQL_RESULT_PREVIEW_ROWS` | `5` | Maximum preview rows in a stored-result summary. |
| `MSSQL_RESULT_PREVIEW_BYTES` | `4096` | Preview byte limit; `0` disables it. |
| `MSSQL_RESULT_DEFAULT_PAGE_ROWS` | `100` | Default rows returned by `get_sql_result`. |
| `MSSQL_RESULT_MAX_PAGE_ROWS` | `1000` | Maximum requested rows per page. |
| `MSSQL_RESULT_MAX_PAGE_BYTES` | `32768` | Serialized page limit; `0` disables it. |
| `MSSQL_RESULT_MAX_PAGE_SOURCE_BYTES` | `67108864` | Larger files must use chunk reads; `0` disables the guard. |
| `MSSQL_RESULT_MAX_CHUNK_BYTES` | `16384` | Maximum bytes returned by one chunk read. |
| `MSSQL_RESULT_TTL_SECONDS` | `86400` | Result lifetime; `0` disables expiry. |
| `MSSQL_RESULT_MAX_FILE_BYTES` | `1073741824` | Maximum single result file; `0` disables it. |
| `MSSQL_RESULT_MAX_STORE_BYTES` | `1073741824` | Total store quota; oldest results are evicted, and `0` disables it. |
| `MSSQL_RESULT_INCLUDE_PATH` | `false` | Return `result_path`; enable only for clients sharing the server filesystem. |

Stored summaries always return `result_id`. Reading every page or chunk through
MCP can still fill model context; use the export CLI or the opt-in local path for
bulk access.

## Export Stored Results
`export-sql-result` validates a complete canonical result and writes compact JSON to stdout.
Use either `--result-id ID [--result-dir DIR]` or `--results-json PATH`.
```bash
export-sql-result --result-id ID --result-dir /private/mssql-results > full-result.json
```

## Alternative Installation Methods

### Using pip
```bash
pip install microsoft_sql_server_mcp
```

Then in your MCP client configuration:
```json
{
  "mcpServers": {
    "mssql": {
      "command": "python",
      "args": ["-m", "mssql_mcp_server"],
      "env": { ... }
    }
  }
}
```

### Development
```bash
git clone https://github.com/RichardHan/mssql_mcp_server.git
cd mssql_mcp_server
pip install -e .
```

## Dependency notes

The `mcp` SDK is pinned to `>=1.0.0,<2.0.0` in both `pyproject.toml` and `requirements.txt`.

`mcp` 2.0.0 removed the legacy `Server` decorator API (`@app.list_resources()`,
`@app.list_tools()`, ...) that `src/mssql_mcp_server/server.py` is built on, so an
unconstrained install crashes at import time with:

```
AttributeError: 'Server' object has no attribute 'list_resources'
```

This matters most for `uvx --from git+...` launches, which resolve dependencies fresh on
every cold start and ignore `uv.lock`. Do not drop the upper bound until the server is
migrated to the 2.x API.

## Security

- Create a dedicated SQL user with minimal permissions (e.g. `db_datareader` for read-only deployments)
- Never use admin/sa accounts for the MCP connection
- Use Windows Authentication when possible
- Enable encryption for sensitive data
- Treat `MSSQL_ALLOW_WRITES` as an explicit opt-in; keep it off unless the user deliberately wants writes
- Read-only mode parses T-SQL and fail-closes on unsupported/stacked statements — still pair it with least-privilege DB grants

## License

MIT

### Real SQL Server integration tests

`tests/test_live_sqlserver.py` is opt-in. It connects to a disposable local SQL
Server and creates uniquely named `mcp_live_*` databases and a read-only login,
then drops only those generated objects. The supplied test administrator needs
permission to create/drop databases and logins. Remote hosts are rejected.

```bash
export MSSQL_LIVE_TEST=1
export MSSQL_LIVE_SERVER=127.0.0.1
export MSSQL_LIVE_PORT=1433
export MSSQL_LIVE_USER=sa
# Set MSSQL_LIVE_PASSWORD privately to the disposable server's SA password.
python -m pytest tests/test_live_sqlserver.py -v --tb=short --timeout=40
```

The CI `live-sqlserver` job runs the same tests against a pinned Microsoft SQL
Server 2022 Developer image. Coverage includes real JSON/CSV type round-trips,
file-backed results, concurrent queries, pagination/chunks, DB permissions,
commit/rollback, timeout recovery and MCP stdio responsiveness during slow SQL.
The ordinary unit suite skips these tests when `MSSQL_LIVE_TEST` is not enabled.

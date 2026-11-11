import asyncio
import contextlib
import json
import logging
import os
import re
from urllib.parse import quote, unquote

import pymssql
from mcp.server import Server
from mcp.types import Resource, TextContent, Tool, ToolAnnotations
from pydantic import AnyUrl
from sqlglot import exp, parse
from sqlglot.errors import ErrorLevel

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger("mssql_mcp_server")

def sanitize_error_message(message: str) -> str:
    """Redact obvious credential material from error strings returned to clients."""
    # Matches: password='x', password "x", password: x, password 'x', with password 'x'
    message = re.sub(
        r"(?i)(password\s*[=:]?\s*)(['\"])([^'\"]+)\2",
        r"\1\2***\2",
        message,
    )
    message = re.sub(
        r"(?i)(password\s*[=:]\s*)(\S+)",
        r"\1***",
        message,
    )
    message = re.sub(
        r"(?i)(pwd\s*[=:]?\s*)(['\"])([^'\"]+)\2",
        r"\1\2***\2",
        message,
    )
    return message


def validate_table_name(table_name: str) -> str:
    """Validate and escape table name to prevent SQL injection."""
    # Allow only alphanumeric, underscore, and dot (for schema.table)
    if not re.match(r'^[a-zA-Z0-9_]+(\.[a-zA-Z0-9_]+)?$', table_name):
        raise ValueError(f"Invalid table name: {table_name}")
    
    # Split schema and table if present
    parts = table_name.split('.')
    if len(parts) == 2:
        # Escape both schema and table name
        return f"[{parts[0]}].[{parts[1]}]"
    else:
        # Just table name
        return f"[{table_name}]"

def allow_writes() -> bool:
    """Whether non-SELECT statements are permitted (default: read-only)."""
    return os.getenv("MSSQL_ALLOW_WRITES", "false").lower() in ("1", "true", "yes")

def _is_truthy(value) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes")


def build_connection_config(conn: dict) -> dict:
    """Build a pymssql-compatible config dict from a connection definition.

    Accepts a dict with keys: server, database, user, password, port, encrypt,
    trust_server_certificate, windows_auth, query_timeout. Missing optional keys
    fall back to their defaults. This is the single code path used for both the
    legacy ``MSSQL_*`` env vars (via ``get_db_config``) and multi-host entries,
    so every connection gets the same LocalDB / Azure / encryption / timeout
    handling.
    """
    server = conn.get("server") or "localhost"

    # Handle LocalDB connections (Issue #6)
    # LocalDB format: (localdb)\instancename
    if server.startswith("(localdb)\\"):
        # For LocalDB, pymssql needs special formatting
        # Convert (localdb)\MSSQLLocalDB to localhost\MSSQLLocalDB with dynamic port
        instance_name = server.replace("(localdb)\\", "")
        server = f".\\{instance_name}"
        logger.info(f"Detected LocalDB connection, converted to: {server}")

    config: dict = {
        "server": server,
        "user": conn.get("user"),
        "password": conn.get("password"),
        "database": conn.get("database"),
    }
    # Port support (Issue #8) — only set when explicitly configured
    port = conn.get("port")
    if port is not None and str(port) != "":
        try:
            config["port"] = int(port)
        except (ValueError, TypeError):
            logger.warning(f"Invalid port value: {port}. Using default port.")

    # Encryption settings (Issues #11, #33, #34)
    # pymssql.connect() accepts `encryption` (not `encrypt`); values:
    # 'default' | 'off' | 'request' | 'require'
    encrypt = conn.get("encrypt")
    if config["server"] and ".database.windows.net" in config["server"]:
        config["tds_version"] = "7.4"  # Required for Azure SQL
        # Azure SQL requires encryption
        if str(encrypt if encrypt is not None else "true").lower() == "true":
            config["encryption"] = "require"
    else:
        # For non-Azure connections, respect the encrypt setting
        if str(encrypt if encrypt is not None else "false").lower() == "true":
            config["encryption"] = "require"
        else:
            config["encryption"] = "off"

    # Trust server certificate (Issue #39)
    # FreeTDS/pymssql do not expose a first-class kwarg; when requested we append
    # the ODBC-style option that many FreeTDS builds honor on the server string.
    trust = conn.get("trust_server_certificate")
    if trust is None and config.get("encryption") == "require":
        # Sensible defaults: Azure validates certs; on-prem encrypt often needs trust
        if config["server"] and ".database.windows.net" in str(config["server"]).split(";")[0]:
            trust = "false"
        else:
            trust = "true"
    if trust is not None:
        flag = "yes" if _is_truthy(trust) else "no"
        base_server = str(config["server"]).split(";")[0]
        config["server"] = f"{base_server};TrustServerCertificate={flag}"

    # Windows Authentication support (Issue #7)
    if str(conn.get("windows_auth", "false")).lower() == "true":
        # For Windows authentication, user and password are not required
        if not config["database"]:
            logger.error("MSSQL_DATABASE is required")
            raise ValueError("Missing required database configuration")
        # Remove user and password for Windows auth
        config.pop("user", None)
        config.pop("password", None)
        logger.info("Using Windows Authentication")
    else:
        # SQL Authentication - user and password are required
        if not all([config["user"], config["password"], config["database"]]):
            logger.error("Missing required database configuration. Please check environment variables:")
            logger.error("MSSQL_USER, MSSQL_PASSWORD, and MSSQL_DATABASE are required")
            raise ValueError("Missing required database configuration")

    # Query timeout support (Issue #40 / PR #41)
    timeout = conn.get("query_timeout")
    if timeout is None or str(timeout) == "":
        timeout = 300
    try:
        config["timeout"] = int(timeout)
    except (ValueError, TypeError):
        logger.warning("Invalid query timeout; using default 300 seconds")
        config["timeout"] = 300

    # Safety net: never pass unsupported `encrypt` kwarg to pymssql (PR #38 / issues #33/#34)
    config.pop("encrypt", None)

    return config


def get_db_config():
    """Get database configuration from the legacy single-host environment variables."""
    logger.info(f"MSSQL_SERVER environment variable: {os.getenv('MSSQL_SERVER', 'NOT SET')}")
    logger.info(f"Using server: {os.getenv('MSSQL_SERVER', 'localhost')}")
    return build_connection_config({
        "server": os.getenv("MSSQL_SERVER", "localhost"),
        "user": os.getenv("MSSQL_USER"),
        "password": os.getenv("MSSQL_PASSWORD"),
        "database": os.getenv("MSSQL_DATABASE"),
        "port": os.getenv("MSSQL_PORT"),
        "encrypt": os.getenv("MSSQL_ENCRYPT"),
        "trust_server_certificate": os.getenv("MSSQL_TRUST_SERVER_CERTIFICATE"),
        "windows_auth": os.getenv("MSSQL_WINDOWS_AUTH", "false"),
        "query_timeout": os.getenv("MSSQL_QUERY_TIMEOUT"),
    })


# Per-host fields: env var suffix (MSSQL_HOST_<N>_<SUFFIX>) → connection-dict key
_HOST_FIELD_MAP = {
    "NAME": "name",
    "SERVER": "server",
    "DATABASE": "database",
    "USER": "user",
    "PASSWORD": "password",
    "PORT": "port",
    "ENCRYPT": "encrypt",
    "TRUST_SERVER_CERTIFICATE": "trust_server_certificate",
    "WINDOWS_AUTH": "windows_auth",
    "QUERY_TIMEOUT": "query_timeout",
}


def _scan_host_env_vars() -> list[dict] | None:
    """Scan for ``MSSQL_HOST_<N>_*`` indexed environment variables.

    Returns a list of connection dicts (one per host index found) or
    ``None`` when no ``MSSQL_HOST_*`` variables exist.

    Expected env var pattern::

        MSSQL_HOST_1_NAME=prod
        MSSQL_HOST_1_SERVER=prod.example.com
        MSSQL_HOST_1_DATABASE=proddb
        MSSQL_HOST_1_USER=admin
        MSSQL_HOST_1_PASSWORD=secret
        MSSQL_HOST_1_PORT=1433
        MSSQL_HOST_1_ENCRYPT=false
        MSSQL_HOST_1_TRUST_SERVER_CERTIFICATE=true
        MSSQL_HOST_1_WINDOWS_AUTH=false
        MSSQL_HOST_1_QUERY_TIMEOUT=300

    Indexes don't have to be contiguous — any positive integer works.
    """
    prefix = "MSSQL_HOST_"
    indexes: set[int] = set()
    for key in os.environ:
        if key.startswith(prefix):
            # e.g. MSSQL_HOST_1_NAME → parts = ["MSSQL", "HOST", "1", "NAME"]
            parts = key.split("_")
            if len(parts) >= 4:
                try:
                    indexes.add(int(parts[2]))
                except ValueError:
                    continue

    if not indexes:
        return None

    hosts: list[dict] = []
    for idx in sorted(indexes):
        entry: dict = {}
        for suffix, field in _HOST_FIELD_MAP.items():
            value = os.getenv(f"{prefix}{idx}_{suffix}")
            if value is not None:
                entry[field] = value
        if entry:
            hosts.append(entry)

    return hosts if hosts else None


def get_all_connections() -> dict[str, dict]:
    """Return a mapping of connection-name → pymssql config dict.

    Resolution order:
    1. ``MSSQL_HOST_<N>_*`` indexed environment variables.
    2. ``MSSQL_CONNECTIONS_FILE`` – path to a JSON file with an array of
       connection objects (each must have a ``name`` key).
    3. Fall back to the legacy single-connection env vars via
       ``get_db_config()`` (connection name = ``"default"``).

    In multi-host mode a host without its own query timeout inherits
    ``MSSQL_QUERY_TIMEOUT``.
    """
    raw: list[dict] | None = None

    # 1. Indexed env vars  (MSSQL_HOST_1_*, MSSQL_HOST_2_*, …)
    raw = _scan_host_env_vars()
    if raw is not None:
        logger.info(f"Loaded {len(raw)} connection(s) from MSSQL_HOST_* env vars")

    # 2. File-based config
    if raw is None:
        connections_file = os.getenv("MSSQL_CONNECTIONS_FILE")
        if connections_file:
            try:
                with open(connections_file, encoding="utf-8") as fh:
                    raw = json.load(fh)
                logger.info(f"Loaded connections from file: {connections_file}")
            except (OSError, json.JSONDecodeError) as exc:
                logger.error(f"Failed to load connections file '{connections_file}': {exc}")
                raise ValueError(f"Invalid connections file: {exc}") from exc

    # 3. Legacy single-host fallback
    if raw is None:
        return {"default": get_db_config()}

    # Validate & build
    if not isinstance(raw, list) or len(raw) == 0:
        raise ValueError("MSSQL connections config must be a non-empty JSON array")

    default_timeout = os.getenv("MSSQL_QUERY_TIMEOUT")
    connections: dict[str, dict] = {}
    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise TypeError(f"Connection entry at index {idx} is not a JSON object")
        name = entry.get("name")
        if not name or not isinstance(name, str):
            raise ValueError(f"Connection entry at index {idx} is missing a valid 'name' field")
        if name in connections:
            raise ValueError(f"Duplicate connection name: '{name}'")
        if entry.get("query_timeout") is None and default_timeout is not None:
            entry = {**entry, "query_timeout": default_timeout}
        connections[name] = build_connection_config(entry)

    return connections


def is_multi_host() -> bool:
    """Return True when multi-host configuration is active."""
    return bool(_scan_host_env_vars() is not None or os.getenv("MSSQL_CONNECTIONS_FILE"))


def get_connection_config(connection_name: str) -> dict:
    """Resolve a single connection by name."""
    conns = get_all_connections()
    if connection_name not in conns:
        available = ", ".join(sorted(conns.keys()))
        raise ValueError(
            f"Unknown connection '{connection_name}'. Available connections: {available}"
        )
    return conns[connection_name]


def _display_server(config: dict) -> str:
    """Server[:port] without the appended connection-string options."""
    server_info = str(config.get("server", "?")).split(";")[0]
    if "port" in config:
        server_info += f":{config['port']}"
    return server_info


def get_command():
    """Get the MCP tool name (query for read-only, execute_sql for write mode)."""
    override = os.getenv("MSSQL_COMMAND")
    if override:
        return override
    return "execute_sql" if allow_writes() else "query"

# Statement roots permitted in read-only mode (fail-closed otherwise).
_READ_ONLY_ROOTS = (
    exp.Select,
    exp.Union,
    exp.Except,
    exp.Intersect,
)

# Function / procedure names that must not appear even inside an otherwise-SELECT AST.
# Defense in depth: parser gaps should not silently allow these.
_BLOCKED_NAME_FRAGMENTS = frozenset({
    "OPENROWSET",
    "OPENDATASOURCE",
    "OPENQUERY",
    "OPENXML",
    "XP_CMDSHELL",
    "SP_EXECUTESQL",
    "SP_OACREATE",
    "SP_OAMETHOD",
})


def _expression_name(node: exp.Expr) -> str | None:
    """Best-effort identifier/function name from a sqlglot node."""
    this = getattr(node, "this", None)
    if isinstance(this, str):
        return this
    if isinstance(this, exp.Identifier):
        return this.name
    if isinstance(this, exp.Expression) and hasattr(this, "name"):
        return this.name
    if hasattr(node, "name") and isinstance(node.name, str):
        return node.name
    return None


def _contains_blocked_name(tree: exp.Expression) -> bool:
    for node in tree.walk():
        name = _expression_name(node)
        if name and name.upper() in _BLOCKED_NAME_FRAGMENTS:
            return True
        # Also inspect raw SQL fragments for Command nodes
        if isinstance(node, (exp.Command, exp.Execute)):
            return True
    return False


def is_select_query(query: str) -> bool:
    """
    Fail-closed check: allow only a single read-only SELECT/WITH/set-operation.

    Uses sqlglot's T-SQL parser (not a prefix regex). Rejects stacked statements,
    SELECT INTO, DML/DDL/EXEC, and known dangerous table-valued helpers when the
    AST names them. Parse failures reject the query.

    Limitations (by design — prefer DB least-privilege as defense in depth):
    - Does not claim to prove arbitrary T-SQL is free of side effects.
    - Dialect/parser gaps fail closed (query denied) rather than allowed.
    - ``MSSQL_ALLOW_WRITES`` bypasses this gate entirely for opt-in write mode.
    """
    if not isinstance(query, str) or not query.strip():
        return False

    try:
        expressions = parse(query, read="tsql", error_level=ErrorLevel.RAISE)
    except Exception:  # noqa: BLE001 — fail closed on any parse/tokenize failure
        logger.info("Read-only gate: rejecting unparseable / unsupported T-SQL")
        return False

    # Drop empty placeholders and trailing semicolon markers.
    statements = [
        node
        for node in expressions
        if node is not None and not isinstance(node, exp.Semicolon)
    ]
    if len(statements) != 1:
        return False

    tree = statements[0]
    if not isinstance(tree, _READ_ONLY_ROOTS):
        return False

    # SELECT INTO writes a table — never read-only.
    if any(isinstance(node, exp.Into) for node in tree.find_all(exp.Into)):
        return False
    if isinstance(tree, exp.Select) and tree.args.get("into") is not None:
        return False

    return not _contains_blocked_name(tree)

# Initialize server
app = Server("mssql_mcp_server")

@app.list_resources()
async def list_resources() -> list[Resource]:
    """List SQL Server tables as resources.

    In multi-host mode the URI contains the connection name so that
    ``read_resource`` can route to the correct server:
        mssql://<connection>/<table>/data
    In single-host (legacy) mode the original format is preserved:
        mssql://<table>/data
    """
    connections = get_all_connections()
    multi = is_multi_host()
    resources: list[Resource] = []

    for conn_name, config in connections.items():
        conn = None
        cursor = None
        try:
            conn = pymssql.connect(**config)
            cursor = conn.cursor()
            # Query to get user tables from the current database
            cursor.execute("""
                SELECT TABLE_NAME
                FROM INFORMATION_SCHEMA.TABLES
                WHERE TABLE_TYPE = 'BASE TABLE'
            """)
            tables = cursor.fetchall()
            logger.info(f"[{conn_name}] Found tables: {tables}")

            for table in tables:
                if multi:
                    # Percent-encode connection and table names so URIs containing
                    # spaces or other characters illegal in the URI host/path stay
                    # valid (pydantic AnyUrl rejects raw spaces in the authority).
                    uri = (
                        f"mssql://{quote(conn_name, safe='')}"
                        f"/{quote(table[0], safe='')}/data"
                    )
                    label = f"[{conn_name}] Table: {table[0]}"
                    desc = f"Data in table {table[0]} on connection '{conn_name}'"
                else:
                    uri = f"mssql://{quote(table[0], safe='')}/data"
                    label = f"Table: {table[0]}"
                    desc = f"Data in table: {table[0]}"

                resources.append(
                    Resource(
                        uri=AnyUrl(uri),
                        name=label,
                        mimeType="text/plain",
                        description=desc,
                    )
                )
        except Exception as e:  # noqa: BLE001 — skip this connection on any DB/listing failure
            logger.error(f"[{conn_name}] Failed to list resources: {e!s}")
        finally:
            if cursor is not None:
                with contextlib.suppress(Exception):
                    cursor.close()
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()

    return resources

@app.read_resource()
async def read_resource(uri: AnyUrl) -> str:
    """Read table contents.

    URI formats:
        Single-host:  mssql://<table>/data
        Multi-host:   mssql://<connection>/<table>/data
    """
    uri_str = str(uri)
    logger.info(f"Reading resource: {uri_str}")

    if not uri_str.startswith("mssql://"):
        raise ValueError(f"Invalid URI scheme: {uri_str}")

    parts = uri_str[8:].split('/')

    if is_multi_host():
        # mssql://<connection>/<table>/data  →  parts = [conn, table, "data"]
        # Connection and table names are percent-encoded by list_resources,
        # so decode them before routing/lookup.
        if len(parts) < 2:
            raise ValueError(f"Invalid multi-host URI: {uri_str}")
        conn_name = unquote(parts[0])
        table = unquote(parts[1])
        config = get_connection_config(conn_name)
    else:
        # mssql://<table>/data  →  parts = [table, "data"]
        table = unquote(parts[0])
        config = get_db_config()

    conn = None
    cursor = None
    try:
        # Validate table name to prevent SQL injection
        safe_table = validate_table_name(table)

        conn = pymssql.connect(**config)
        cursor = conn.cursor()
        # Use TOP 100 for MSSQL (equivalent to LIMIT in MySQL)
        cursor.execute(f"SELECT TOP 100 * FROM {safe_table}")
        if cursor.description is None:
            raise RuntimeError("Query did not return a result set")
        columns = [desc[0] for desc in cursor.description]
        rows = cursor.fetchall()
        result = [",".join(map(str, row)) for row in rows]
        return "\n".join([",".join(columns)] + result)

    except pymssql.OperationalError as e:
        if "timed out" in str(e).lower():
            logger.error(
                "Query timed out after %s seconds reading resource %s",
                config.get("timeout"),
                uri_str,
            )
            raise RuntimeError(
                "Query timed out and was terminated. Please narrow the query and try again."
            ) from e
        logger.error(f"Database error reading resource {uri}: {e!s}")
        raise RuntimeError(f"Database error: {e!s}") from e
    except Exception as e:
        logger.error(f"Database error reading resource {uri}: {e!s}")
        raise RuntimeError(f"Database error: {e!s}") from e
    finally:
        if cursor is not None:
            with contextlib.suppress(Exception):
                cursor.close()
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()

@app.list_tools()
async def list_tools() -> list[Tool]:
    """List available SQL Server tools.

    In multi-host mode an extra ``connection`` parameter is required on the
    query tool so the caller can target a specific server, and a
    ``list_connections`` tool is exposed.
    """
    command = get_command()
    multi = is_multi_host()
    logger.info("Listing tools...")
    annotations = None
    if not allow_writes():
        annotations = ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=True,
        )

    properties: dict = {
        "query": {
            "type": "string",
            "description": "The SQL query to execute"
        }
    }
    required = ["query"]
    description = (
        "Execute an SQL query on the SQL Server"
        if allow_writes()
        else "Run a read-only SQL query"
    )

    if multi:
        conn_names = sorted(get_all_connections().keys())
        properties["connection"] = {
            "type": "string",
            "description": (
                "Name of the database connection to use. "
                f"Available: {', '.join(conn_names)}"
            ),
            "enum": conn_names,
        }
        required.append("connection")
        description += " (on the specified connection)"

    tools = [
        Tool(
            name=command,
            description=description,
            inputSchema={
                "type": "object",
                "properties": properties,
                "required": required
            },
            annotations=annotations,
        )
    ]

    if multi:
        tools.append(
            Tool(
                name="list_connections",
                description="List all configured database connections",
                inputSchema={"type": "object", "properties": {}},
                annotations=ToolAnnotations(
                    readOnlyHint=True,
                    destructiveHint=False,
                    idempotentHint=True,
                    openWorldHint=False,
                ),
            )
        )

    return tools

@app.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    """Execute SQL commands or list connections."""
    command = get_command()
    multi = is_multi_host()
    logger.info(f"Calling tool: {name} with arguments: {arguments}")

    if multi and name == "list_connections":
        lines = []
        for cname, cfg in get_all_connections().items():
            user = cfg.get("user", "Windows Auth")
            lines.append(
                f"- {cname}: {_display_server(cfg)}/{cfg.get('database', '?')} (user: {user})"
            )
        return [TextContent(type="text", text="Configured connections:\n" + "\n".join(lines))]

    if name != command:
        raise ValueError(f"Unknown tool: {name}")

    query = arguments.get("query")
    if not isinstance(query, str) or not query.strip():
        raise ValueError("Query is required")

    if not allow_writes() and not is_select_query(query):
        return [TextContent(
            type="text",
            text=(
                "Error: only SELECT queries are allowed in read-only mode. "
                "Set MSSQL_ALLOW_WRITES=1 to enable writes (Agent mode)."
            ),
        )]

    # Resolve the target connection config
    if multi:
        connection_name = arguments.get("connection")
        if not connection_name:
            raise ValueError("The 'connection' parameter is required in multi-host mode")
        config = get_connection_config(connection_name)
    else:
        config = get_db_config()

    conn = None
    cursor = None
    try:
        conn = pymssql.connect(**config)
        cursor = conn.cursor()
        cursor.execute(query)

        # Special handling for table listing
        if is_select_query(query) and "INFORMATION_SCHEMA.TABLES" in query.upper():
            tables = cursor.fetchall()
            result = ["Tables_in_" + str(config.get("database", "unknown"))]  # Header
            result.extend([table[0] for table in tables])
            return [TextContent(type="text", text="\n".join(result))]

        # Regular SELECT queries
        elif is_select_query(query):
            if cursor.description is None:
                raise RuntimeError("Query did not return a result set")
            columns = [desc[0] for desc in cursor.description]
            rows = cursor.fetchall()
            result = [",".join(map(str, row)) for row in rows]
            return [TextContent(type="text", text="\n".join([",".join(columns)] + result))]

        # Non-SELECT queries
        else:
            conn.commit()
            affected_rows = cursor.rowcount
            return [TextContent(type="text", text=f"Query executed successfully. Rows affected: {affected_rows}")]

    except pymssql.OperationalError as e:
        if "timed out" in str(e).lower():
            logger.error(
                "Query timed out after %s seconds: %s",
                config.get("timeout"),
                query[:200],
            )
            return [TextContent(
                type="text",
                text="Query timed out and was terminated. Please narrow the query and try again.",
            )]
        logger.error(f"Error executing SQL '{query}': {e}")
        return [TextContent(type="text", text=f"Error executing query: {sanitize_error_message(str(e))}")]
    except Exception as e:  # noqa: BLE001 — return sanitized error message to client
        logger.error(f"Error executing SQL '{query}': {e}")
        return [TextContent(type="text", text=f"Error executing query: {sanitize_error_message(str(e))}")]
    finally:
        if cursor is not None:
            with contextlib.suppress(Exception):
                cursor.close()
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()

async def main():
    """Main entry point to run the MCP server."""
    from mcp.server.stdio import stdio_server

    logger.info("Starting MSSQL MCP server...")
    connections = get_all_connections()
    if is_multi_host():
        logger.info(f"Multi-host mode: {len(connections)} connection(s) configured")
    else:
        logger.info("Single-host mode (legacy env vars)")
    # Log connection info without exposing sensitive data
    for conn_name, config in connections.items():
        user_info = config.get('user', 'Windows Auth')
        logger.info(
            f"  [{conn_name}] {_display_server(config)}/{config.get('database', '?')} as {user_info}"
        )
    logger.info("Write mode: %s", "enabled" if allow_writes() else "read-only")

    async with stdio_server() as (read_stream, write_stream):
        try:
            await app.run(
                read_stream,
                write_stream,
                app.create_initialization_options()
            )
        except Exception:
            logger.exception("Server error")
            raise

if __name__ == "__main__":
    asyncio.run(main())

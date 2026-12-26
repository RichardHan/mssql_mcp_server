"""Opt-in tests against a disposable local SQL Server, never mocked.

Set MSSQL_LIVE_TEST=1 plus MSSQL_LIVE_SERVER/PORT/USER/PASSWORD. The admin
login must be able to create/drop temporary databases and logins. This suite
refuses remote hosts and cleans up only its generated mcp_live_* objects.
"""

import asyncio
import base64
import csv
import hashlib
import io
import json
import os
import secrets
import sys
import time
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pymssql
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from pydantic import AnyUrl

from mssql_mcp_server import server

pytestmark = pytest.mark.skipif(
    os.getenv("MSSQL_LIVE_TEST") != "1", reason="opt-in disposable SQL Server required"
)


@pytest.fixture(scope="module")
def live_database():
    host = os.environ.get("MSSQL_LIVE_SERVER", "127.0.0.1")
    if host not in {"127.0.0.1", "localhost"}:
        pytest.fail("Live tests only create databases on a disposable loopback server")
    config = {
        "server": host,
        "port": int(os.environ.get("MSSQL_LIVE_PORT", "1433")),
        "user": os.environ["MSSQL_LIVE_USER"],
        "password": os.environ["MSSQL_LIVE_PASSWORD"],
        "database": "master",
        "login_timeout": 5,
        "timeout": 15,
    }
    name = "mcp_live_" + uuid4().hex
    reader = name + "_reader"
    reader_password = "ReadOnly!" + secrets.token_urlsafe(24)
    admin = pymssql.connect(**config, autocommit=True)
    try:
        cursor = admin.cursor()
        cursor.execute(f"CREATE DATABASE [{name}]")
        cursor.execute(f"CREATE LOGIN [{reader}] WITH PASSWORD=%s", (reader_password,))
        config["database"] = name
        with pymssql.connect(**config) as connection:
            cursor = connection.cursor()
            cursor.execute(
                "CREATE TABLE dbo.mcp_rows (id int PRIMARY KEY, txt nvarchar(4000), "
                "amount decimal(19,4), raw varbinary(16), created datetime2(6))"
            )
            cursor.executemany(
                "INSERT INTO dbo.mcp_rows VALUES (%s,%s,%s,%s,%s)",
                [
                    (
                        i,
                        f'中文,row {i}\r\n"quoted" ' + "x" * 100,
                        Decimal("123456789.1234"),
                        b"\x00\x01\xff" if i % 2 else None,
                        "2026-12-25T01:02:03.456789",
                    )
                    for i in range(1, 301)
                ],
            )
            cursor.execute(f"CREATE USER [{reader}] FOR LOGIN [{reader}]")
            cursor.execute(f"ALTER ROLE db_datareader ADD MEMBER [{reader}]")
            connection.commit()
        yield config, reader, reader_password
    finally:
        with admin.cursor() as cursor:
            cursor.execute(
                f"IF DB_ID('{name}') IS NOT NULL BEGIN "
                f"ALTER DATABASE [{name}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; "
                f"DROP DATABASE [{name}]; END"
            )
            cursor.execute(f"IF SUSER_ID('{reader}') IS NOT NULL DROP LOGIN [{reader}]")
        admin.close()


@pytest.fixture
def live_env(live_database, monkeypatch, tmp_path):
    config, _, _ = live_database
    for key in list(os.environ):
        if key.startswith("MSSQL_") and not key.startswith("MSSQL_LIVE_"):
            monkeypatch.delenv(key)
    for key in ("server", "port", "user", "password", "database"):
        monkeypatch.setenv("MSSQL_" + key.upper(), str(config[key]))
    monkeypatch.setenv("MSSQL_RESULT_FORMAT", "json")
    monkeypatch.setenv("MSSQL_RESULT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("MSSQL_QUERY_TIMEOUT", "15")
    return config


async def query(sql, **arguments):
    content = await server.call_tool(server.get_command(), {"query": sql, **arguments})
    return content[0].text


@pytest.mark.asyncio
async def test_live_json_types_and_csv_roundtrip(live_env):
    sql = "SELECT * FROM dbo.mcp_rows WHERE id=1"
    result = json.loads(await query(sql))
    row = result["rows"][0]
    assert row == [
        1,
        '中文,row 1\r\n"quoted" ' + "x" * 100,
        "123456789.1234",
        "base64:AAH/",
        "2026-12-25T01:02:03.456789",
    ]
    text = await query(sql, result_format="csv")
    parsed = list(csv.reader(io.StringIO(text, newline="")))
    assert parsed[1] == [str(value) for value in row]
    assert "None" in await query(
        "SELECT raw FROM dbo.mcp_rows WHERE id=2", result_format="legacy"
    )


@pytest.mark.asyncio
async def test_live_resources_and_sentinel(live_env):
    resources = await server.list_resources()
    assert any(resource.name == "Table: mcp_rows" for resource in resources)
    text = await server.read_resource(AnyUrl("mssql://mcp_rows/data"))
    result = json.loads(text)
    assert result["row_count"] == 100 and result["truncated"] is True


@pytest.mark.asyncio
async def test_live_storage_pagination_chunks_and_concurrency(live_env):
    summaries = await asyncio.gather(
        *[
            query("SELECT * FROM dbo.mcp_rows ORDER BY id", store_result=True)
            for _ in range(12)
        ]
    )
    summaries = [json.loads(text) for text in summaries]
    assert len({summary["result_id"] for summary in summaries}) == 12
    for summary in summaries:
        assert summary["row_count"] == 300 and summary["stored"] is True
        assert len(summary["preview_rows"]) <= 5
    summary = summaries[0]
    result_id = summary["result_id"]
    pages = await asyncio.gather(
        *[
            server.call_tool(
                server.GET_RESULT_TOOL,
                {"result_id": result_id, "offset": offset, "limit": 100},
            )
            for offset in (0, 100, 200)
        ]
    )
    rows = []
    for page in pages:
        result = json.loads(page[0].text)
        rows.extend(result["rows"])
    assert [row[0] for row in rows] == list(range(1, 301))
    payload = bytearray()
    offset = 0
    while True:
        content = await server.call_tool(
            server.READ_RESULT_CHUNK_TOOL,
            {"result_id": result_id, "offset_bytes": offset, "max_bytes": 4096},
        )
        chunk = json.loads(content[0].text)
        assert chunk["returned_bytes"] <= 4096
        payload.extend(base64.b64decode(chunk["data_base64"]))
        offset = chunk["next_offset"]
        if chunk["eof"]:
            break
    assert hashlib.sha256(payload).hexdigest() == summary["sha256"]
    assert json.loads(payload)["rows"] == rows


@pytest.mark.asyncio
async def test_live_read_only_gate_and_database_permissions(
    live_env, live_database, monkeypatch
):
    for sql in (
        "DELETE FROM dbo.mcp_rows",
        "SELECT * INTO copied FROM dbo.mcp_rows",
        "SELECT 1; DELETE FROM dbo.mcp_rows",
        "EXEC sp_executesql N'DELETE FROM dbo.mcp_rows'",
    ):
        assert "only SELECT" in await query(sql)
    _, reader, password = live_database
    monkeypatch.setenv("MSSQL_USER", reader)
    monkeypatch.setenv("MSSQL_PASSWORD", password)
    assert json.loads(await query("SELECT COUNT(*) AS n FROM dbo.mcp_rows"))[
        "rows"
    ] == [[300]]
    # Real DB least privilege still protects data if the application gate is bypassed.
    monkeypatch.setenv("MSSQL_ALLOW_WRITES", "1")
    with pytest.raises(RuntimeError, match="permission was denied"):
        await query("DELETE FROM dbo.mcp_rows")


@pytest.mark.asyncio
async def test_live_update_output_commit_and_budget_rollback(live_env, monkeypatch):
    monkeypatch.setenv("MSSQL_ALLOW_WRITES", "1")
    output = json.loads(
        await query(
            "UPDATE dbo.mcp_rows SET amount=7 OUTPUT inserted.id,inserted.amount WHERE id=1"
        )
    )
    assert output["rows"] == [[1, "7.0000"]]
    assert json.loads(await query("SELECT amount FROM dbo.mcp_rows WHERE id=1"))[
        "rows"
    ] == [["7.0000"]]
    monkeypatch.setenv("MSSQL_MAX_RESULT_ROWS", "2")
    with pytest.raises(RuntimeError, match="MSSQL_MAX_RESULT_ROWS"):
        await query(
            "UPDATE dbo.mcp_rows SET amount=99 OUTPUT inserted.id WHERE id BETWEEN 2 AND 5",
            store_result=True,
        )
    monkeypatch.delenv("MSSQL_MAX_RESULT_ROWS")
    assert json.loads(
        await query("SELECT COUNT(*) AS n FROM dbo.mcp_rows WHERE amount=99")
    )["rows"] == [[0]]


@pytest.mark.asyncio
async def test_live_timeout_recovers(live_env, monkeypatch):
    monkeypatch.setenv("MSSQL_ALLOW_WRITES", "1")
    monkeypatch.setenv("MSSQL_QUERY_TIMEOUT", "1")
    with pytest.raises(RuntimeError, match="timed out"):
        await query("WAITFOR DELAY '00:00:05'; SELECT 1 AS value")
    monkeypatch.setenv("MSSQL_QUERY_TIMEOUT", "15")
    assert json.loads(await query("SELECT 42 AS value"))["rows"] == [[42]]


@pytest.mark.asyncio
async def test_live_stdio_slow_queries_leave_event_loop_responsive(
    live_env, monkeypatch
):
    monkeypatch.setenv("MSSQL_ALLOW_WRITES", "1")
    # Use the checkout source in the child process, not a separately installed version.
    env = {key: value for key, value in os.environ.items() if key.startswith("MSSQL_")}
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "mssql_mcp_server"], env=env
    )
    async with (
        stdio_client(params) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        start = time.monotonic()
        slow = [
            asyncio.create_task(
                session.call_tool(
                    "execute_sql",
                    {
                        "query": f"WAITFOR DELAY '00:00:02'; SELECT {i} AS value",
                        "result_format": "json",
                    },
                )
            )
            for i in (1, 2)
        ]
        await asyncio.sleep(0.2)
        before = time.monotonic()
        tools = await session.list_tools()
        assert time.monotonic() - before < 0.75
        assert tools.tools and not any(task.done() for task in slow)
        results = await asyncio.gather(*slow)
        elapsed = time.monotonic() - start
        assert elapsed < 3.7, f"two 2s SQL waits appear serialized: {elapsed:.2f}s"
        assert all(not result.isError for result in results)
        assert [json.loads(result.content[0].text)["rows"] for result in results] == [
            [[1]],
            [[2]],
        ]

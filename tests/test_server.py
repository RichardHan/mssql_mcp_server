import os
from unittest.mock import patch

import pytest

from mssql_mcp_server.server import (
    app,
    call_tool,
    list_resources,
    list_tools,
    read_resource,
)

MULTI_HOST_ENV = {
    "MSSQL_HOST_1_NAME": "a",
    "MSSQL_HOST_1_SERVER": "h",
    "MSSQL_HOST_1_DATABASE": "db",
    "MSSQL_HOST_1_USER": "u",
    "MSSQL_HOST_1_PASSWORD": "p",
    "MSSQL_HOST_2_NAME": "b",
    "MSSQL_HOST_2_SERVER": "h",
    "MSSQL_HOST_2_DATABASE": "db",
    "MSSQL_HOST_2_USER": "u",
    "MSSQL_HOST_2_PASSWORD": "p",
}


def test_server_initialization():
    """Test that the server initializes correctly."""
    assert app.name == "mssql_mcp_server"

@pytest.mark.asyncio
async def test_list_tools():
    """Test that list_tools returns expected tools."""
    tools = await list_tools()
    assert len(tools) == 1
    assert tools[0].name == "query"
    assert "query" in tools[0].inputSchema["properties"]
    assert "connection" not in tools[0].inputSchema["properties"]

@pytest.mark.asyncio
async def test_list_tools_multi_host():
    """Multi-host mode adds a required connection param and a list_connections tool."""
    with patch.dict(os.environ, MULTI_HOST_ENV, clear=True):
        tools = await list_tools()
        names = [t.name for t in tools]
        assert names == ["query", "list_connections"]
        query_tool = tools[0]
        assert "connection" in query_tool.inputSchema["properties"]
        assert "connection" in query_tool.inputSchema["required"]
        assert set(query_tool.inputSchema["properties"]["connection"]["enum"]) == {"a", "b"}
        assert query_tool.annotations.readOnlyHint is True
        assert tools[1].annotations.readOnlyHint is True

@pytest.mark.asyncio
async def test_list_tools_multi_host_write_mode():
    """MSSQL_ALLOW_WRITES applies to every connection in multi-host mode."""
    with patch.dict(os.environ, {**MULTI_HOST_ENV, "MSSQL_ALLOW_WRITES": "1"}, clear=True):
        tools = await list_tools()
        assert [t.name for t in tools] == ["execute_sql", "list_connections"]
        assert "connection" in tools[0].inputSchema["required"]

@pytest.mark.asyncio
async def test_call_tool_invalid_name():
    """Test calling a tool with an invalid name."""
    with pytest.raises(ValueError, match="Unknown tool"):
        await call_tool("invalid_tool", {})

@pytest.mark.asyncio
async def test_list_connections_not_exposed_in_single_host_mode():
    """list_connections is only a valid tool in multi-host mode."""
    with patch.dict(os.environ, {}, clear=True), pytest.raises(ValueError, match="Unknown tool"):
        await call_tool("list_connections", {})

@pytest.mark.asyncio
async def test_call_tool_missing_query():
    """Test calling query without a query."""
    with pytest.raises(ValueError, match="Query is required"):
        await call_tool("query", {})

@pytest.mark.asyncio
async def test_call_tool_multi_host_missing_connection():
    """Multi-host mode requires the connection parameter."""
    with (
        patch.dict(os.environ, MULTI_HOST_ENV, clear=True),
        pytest.raises(ValueError, match="'connection' parameter is required"),
    ):
        await call_tool("query", {"query": "SELECT 1"})

@pytest.mark.asyncio
async def test_call_tool_multi_host_unknown_connection():
    """An unknown connection name is rejected with the available names."""
    with (
        patch.dict(os.environ, MULTI_HOST_ENV, clear=True),
        pytest.raises(ValueError, match="Unknown connection 'nope'"),
    ):
        await call_tool("query", {"query": "SELECT 1", "connection": "nope"})

@pytest.mark.asyncio
async def test_call_tool_multi_host_routes_to_named_connection():
    """The query runs against the config of the requested connection."""
    env = {**MULTI_HOST_ENV, "MSSQL_HOST_2_SERVER": "other.host"}
    with (
        patch.dict(os.environ, env, clear=True),
        patch("mssql_mcp_server.server.pymssql.connect") as mock_connect,
    ):
        cursor = mock_connect.return_value.cursor.return_value
        cursor.description = [("one",)]
        cursor.fetchall.return_value = [(1,)]
        result = await call_tool("query", {"query": "SELECT 1 AS one", "connection": "b"})
        assert mock_connect.call_args.kwargs["server"] == "other.host"
        assert result[0].text == "one\n1"

@pytest.mark.asyncio
async def test_call_tool_multi_host_read_only_gate():
    """The read-only gate applies in multi-host mode before connecting."""
    with (
        patch.dict(os.environ, MULTI_HOST_ENV, clear=True),
        patch("mssql_mcp_server.server.pymssql.connect") as mock_connect,
    ):
        result = await call_tool("query", {"query": "DELETE FROM t", "connection": "a"})
        assert "read-only mode" in result[0].text
        mock_connect.assert_not_called()

@pytest.mark.asyncio
async def test_call_tool_list_connections():
    """list_connections returns connection info without connection-string options."""
    with patch.dict(
        os.environ,
        {
            "MSSQL_HOST_1_NAME": "prod",
            "MSSQL_HOST_1_SERVER": "prod.host",
            "MSSQL_HOST_1_DATABASE": "proddb",
            "MSSQL_HOST_1_USER": "admin",
            "MSSQL_HOST_1_PASSWORD": "p",
            "MSSQL_HOST_1_ENCRYPT": "true",
        },
        clear=True,
    ):
        result = await call_tool("list_connections", {})
        assert len(result) == 1
        assert "- prod: prod.host/proddb (user: admin)" in result[0].text
        assert "TrustServerCertificate" not in result[0].text

@pytest.mark.asyncio
async def test_resource_uri_round_trip_with_spaced_connection_name():
    """Connection names with spaces produce valid URIs that route back correctly."""
    env = {**MULTI_HOST_ENV, "MSSQL_HOST_1_NAME": "payment gateway - QA"}
    with (
        patch.dict(os.environ, env, clear=True),
        patch("mssql_mcp_server.server.pymssql.connect") as mock_connect,
    ):
        cursor = mock_connect.return_value.cursor.return_value
        cursor.fetchall.return_value = [("Hash",)]
        resources = await list_resources()
        spaced = [r for r in resources if r.name.startswith("[payment gateway - QA]")]
        assert len(spaced) == 1

        cursor.description = [("id",)]
        cursor.fetchall.return_value = [(1,)]
        mock_connect.reset_mock()
        result = await read_resource(spaced[0].uri)
        assert result == "id\n1"
        cursor.execute.assert_called_with("SELECT TOP 100 * FROM [Hash]")
        assert mock_connect.call_args.kwargs["server"] == "h"

# Skip database-dependent tests if no database connection
@pytest.mark.asyncio
@pytest.mark.skipif(
    not all([
        pytest.importorskip("pymssql"),
        pytest.importorskip("mssql_mcp_server")
    ]),
    reason="SQL Server connection not available"
)
async def test_list_resources():
    """Test listing resources (requires database connection)."""
    try:
        resources = await list_resources()
        assert isinstance(resources, list)
    except ValueError as e:
        if "Missing required database configuration" in str(e):
            pytest.skip("Database configuration not available")
        raise

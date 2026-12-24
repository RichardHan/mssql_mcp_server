"""The server must keep answering while a database call is waiting."""
import asyncio
import threading
from unittest.mock import patch

import pytest
from handler_adapter import app
from pydantic import AnyUrl


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "call",
    [
        lambda: app.call_tool("query", {"query": "SELECT 1"}),
        lambda: app.read_resource(AnyUrl("mssql://users/data")),
        lambda: app.list_resources(),
    ],
    ids=["call_tool", "read_resource", "list_resources"],
)
async def test_event_loop_runs_while_database_waits(call, monkeypatch):
    for name in ("MSSQL_USER", "MSSQL_PASSWORD", "MSSQL_DATABASE"):
        monkeypatch.setenv(name, "test")
    started, release = threading.Event(), threading.Event()
    released = []

    def slow_connect(**kwargs):
        started.set()
        # Times out if the event loop is stuck until this returns.
        released.append(release.wait(2))
        raise ConnectionError("no database in this test")

    with patch("pymssql.connect", side_effect=slow_connect):
        task = asyncio.create_task(call())
        while not started.is_set():
            await asyncio.sleep(0.01)
        release.set()
        await asyncio.gather(task, return_exceptions=True)

    assert released == [True]

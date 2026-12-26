"""Regressions for integrating PR #45 with PR #51's worker threads."""

import asyncio
import json
import multiprocessing
import os
import threading
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest
from cursor_helpers import batch_cursor

from mssql_mcp_server import execution, server
from mssql_mcp_server.execution import WorkLimiter, fetch_bounded
from mssql_mcp_server.result_store import ResultStore, ResultStoreConfig
from mssql_mcp_server.serialization import build_result, serialize_json


@pytest.fixture
def db_env(monkeypatch):
    for name in ("MSSQL_USER", "MSSQL_PASSWORD", "MSSQL_DATABASE"):
        monkeypatch.setenv(name, "test")
    monkeypatch.delenv("MSSQL_ALLOW_WRITES", raising=False)
    monkeypatch.delenv("MSSQL_COMMAND", raising=False)


async def wait_event(event):
    async with asyncio.timeout(3):
        while not event.is_set():
            await asyncio.sleep(0.005)


@pytest.mark.asyncio
async def test_cancelled_worker_keeps_capacity_and_queue_is_bounded():
    limiter = WorkLimiter(active=1, pending=1)
    started, release, second_started = (threading.Event() for _ in range(3))

    def slow():
        started.set()
        assert release.wait(3)

    first = asyncio.create_task(limiter.run(slow))
    await wait_event(started)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    second = asyncio.create_task(limiter.run(second_started.set))
    try:
        await asyncio.sleep(0.05)
        assert not second_started.is_set()
        with pytest.raises(RuntimeError, match="queue is full"):
            await limiter.run(lambda: None)
    finally:
        release.set()
        await second
    assert second_started.is_set()
    assert await limiter.run(lambda: "recovered") == "recovered"


@pytest.mark.asyncio
async def test_queued_cancel_does_not_execute_sql():
    limiter = WorkLimiter(active=1, pending=1)
    started, release = threading.Event(), threading.Event()
    unwanted = Mock()

    def slow():
        started.set()
        assert release.wait(3)

    first = asyncio.create_task(limiter.run(slow))
    await wait_event(started)
    second = asyncio.create_task(limiter.run(unwanted))
    await asyncio.sleep(0.03)
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second
    release.set()
    await first
    # A probe queued after the cancelled request drains its worker as well.
    await limiter.run(lambda: None)
    unwanted.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["read_page", "read_chunk", "store"])
async def test_storage_work_does_not_block_list_tools(
    operation, monkeypatch, db_env, tmp_path
):
    monkeypatch.setenv("MSSQL_RESULT_OUTPUT_DIR", str(tmp_path))
    started, release = threading.Event(), threading.Event()
    released = []
    original = getattr(ResultStore, operation)

    def slow(self, *args, **kwargs):
        started.set()
        released.append(release.wait(3))
        return original(self, *args, **kwargs)

    store = ResultStore.from_env()
    envelope = build_result(["id"], [[1]])
    result_id = store.store(envelope, serialize_json(envelope).encode())["result_id"]
    connection = Mock()
    connection.cursor.return_value = batch_cursor(Mock(description=[("id",)]), [[1]])
    monkeypatch.setattr(server.pymssql, "connect", lambda **kw: connection)
    monkeypatch.setattr(ResultStore, operation, slow)
    if operation == "store":
        name, arguments = "query", {"query": "SELECT 1", "store_result": True}
    else:
        name = (
            server.GET_RESULT_TOOL
            if operation == "read_page"
            else server.READ_RESULT_CHUNK_TOOL
        )
        arguments = {"result_id": result_id}
    task = asyncio.create_task(server.call_tool(name, arguments))
    try:
        await wait_event(started)
        assert await asyncio.wait_for(server.list_tools(), 0.5)
    finally:
        release.set()
        await task
    assert released == [True]


@pytest.mark.asyncio
async def test_parallel_queries_have_independent_connections_and_formats(
    monkeypatch, db_env, tmp_path
):
    monkeypatch.setenv("MSSQL_RESULT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(execution, "_limiter", WorkLimiter(2, 2))
    barrier = threading.Barrier(2)
    connections = []
    lock = threading.Lock()

    def connect(**kwargs):
        conn = Mock()
        cursor = batch_cursor(Mock(description=[("value",)]), [["一,two\nthree"]])
        original = cursor.execute.side_effect

        def execute(query):
            original(query)
            barrier.wait(timeout=3)

        cursor.execute.side_effect = execute
        conn.cursor.return_value = cursor
        with lock:
            connections.append(conn)
        return conn

    monkeypatch.setattr(server.pymssql, "connect", connect)
    results = await asyncio.gather(
        server.call_tool("query", {"query": "SELECT 1", "result_format": "csv"}),
        server.call_tool("query", {"query": "SELECT 2", "store_result": True}),
    )
    assert results[0][0].text == 'value\n"一,two\nthree"'
    summary = json.loads(results[1][0].text)
    assert ResultStore.from_env().read_page(summary["result_id"])["rows"] == [
        ["一,two\nthree"]
    ]
    assert len(connections) == 2 and connections[0] is not connections[1]
    for conn in connections:
        conn.close.assert_called_once()
        conn.cursor.return_value.close.assert_called_once()


@pytest.mark.parametrize(
    "setting,value,match",
    [
        ("MSSQL_MAX_RESULT_ROWS", "3", "MAX_RESULT_ROWS"),
        ("MSSQL_MAX_RESULT_BYTES", "128", "MAX_RESULT_BYTES"),
    ],
)
def test_incremental_fetch_stops_without_fetchall(monkeypatch, setting, value, match):
    monkeypatch.setenv(setting, value)
    fetched = 0

    class Cursor:
        def fetchall(self):
            raise AssertionError("unbounded fetchall must never be used")

        def fetchmany(self, size):
            nonlocal fetched
            fetched += size
            return [["x" * 64] for _ in range(size)]

    with pytest.raises(ValueError, match=match):
        fetch_bounded(Cursor(), ["value"])
    assert fetched <= 128


@pytest.mark.parametrize("value", ["0", "-1", "abc"])
def test_invalid_fetch_budget_fails_closed(monkeypatch, value):
    monkeypatch.setenv("MSSQL_MAX_RESULT_BYTES", value)
    with pytest.raises(ValueError, match="positive integer"):
        fetch_bounded(Mock(), ["id"])


@pytest.mark.asyncio
async def test_write_over_budget_rolls_back_without_publishing(
    monkeypatch, db_env, tmp_path
):
    monkeypatch.setenv("MSSQL_ALLOW_WRITES", "1")
    monkeypatch.setenv("MSSQL_RESULT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("MSSQL_MAX_RESULT_ROWS", "1")
    conn = Mock()
    cursor = batch_cursor(Mock(description=[("id",)]), [[1], [2]])
    conn.cursor.return_value = cursor
    monkeypatch.setattr(server.pymssql, "connect", lambda **kwargs: conn)
    with pytest.raises(RuntimeError, match="MSSQL_MAX_RESULT_ROWS"):
        await server.call_tool(
            "execute_sql",
            {"query": "UPDATE t SET x=1 OUTPUT inserted.id", "store_result": True},
        )
    conn.commit.assert_not_called()
    conn.rollback.assert_called_once()
    conn.close.assert_called_once()
    assert not list(tmp_path.glob("*.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query", ["SELECT 1; DELETE FROM t", "SELECT * INTO copied FROM t", "EXEC dbo.p"]
)
async def test_read_only_gate_still_precedes_connect(monkeypatch, db_env, query):
    connect = Mock(side_effect=AssertionError("read-only gate bypassed"))
    monkeypatch.setattr(server.pymssql, "connect", connect)
    result = await server.call_tool(
        "query", {"query": query, "result_format": "json", "store_result": True}
    )
    assert "only SELECT" in result[0].text
    connect.assert_not_called()


def test_page_snapshot_prevents_eviction_between_check_and_read(tmp_path, monkeypatch):
    envelope = build_result(["id"], [[1]])
    payload = serialize_json(envelope).encode()
    config = ResultStoreConfig(output_dir=tmp_path, max_store_bytes=len(payload))
    reader, writer = ResultStore(config), ResultStore(config)
    result_id = reader.store(envelope, payload)["result_id"]
    reading, release, evicting, attempted = (threading.Event() for _ in range(4))
    original_load, original_room = reader._load_envelope, writer._make_room

    def slow_load(result_id):
        reading.set()
        assert release.wait(3)
        return original_load(result_id)

    def make_room(size):
        evicting.set()
        return original_room(size)

    def write():
        attempted.set()
        return writer.store(envelope, payload)

    monkeypatch.setattr(reader, "_load_envelope", slow_load)
    monkeypatch.setattr(writer, "_make_room", make_room)
    with ThreadPoolExecutor(2) as pool:
        page = pool.submit(reader.read_page, result_id)
        assert reading.wait(3)
        saved = pool.submit(write)
        try:
            assert attempted.wait(3)
            assert not evicting.wait(0.1)
        finally:
            release.set()
        assert page.result(timeout=3)["rows"] == [[1]]
        saved.result(timeout=3)
    with pytest.raises(FileNotFoundError):
        reader.read_page(result_id)


def _process_store(root):
    """Probe that quota transactions cannot overlap across separate processes."""

    class CheckedStore(ResultStore):
        def _make_room(self, size):
            probe = Path(root) / ".quota-probe"
            # Keep the exclusive marker, but close its handle before unlinking:
            # Windows does not allow deleting this open file.
            with probe.open("x"):
                pass
            try:
                time.sleep(0.03)
                super()._make_room(size)
            finally:
                probe.unlink()

    store = CheckedStore(ResultStoreConfig(output_dir=Path(root), max_store_bytes=300))
    envelope = build_result(["pid"], [[os.getpid()]])
    payload = serialize_json(envelope).encode()
    return [store.store(envelope, payload)["result_id"] for _ in range(6)]


def test_processes_share_atomic_quota_and_publication(tmp_path):
    with ProcessPoolExecutor(
        4, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        ids = list(pool.map(_process_store, [str(tmp_path)] * 4))
    assert len({i for batch in ids for i in batch}) == 24
    files = list(tmp_path.glob("*.json"))
    assert sum(p.stat().st_size for p in files) <= 300
    assert not list(tmp_path.glob("*.tmp"))
    for path in files:
        assert json.loads(path.read_text())["row_count"] == 1


def test_publication_stat_cannot_race_with_eviction(tmp_path, monkeypatch):
    envelope = build_result(["id"], [[1]])
    payload = serialize_json(envelope).encode()
    config = ResultStoreConfig(output_dir=tmp_path, max_store_bytes=len(payload))
    first, second = ResultStore(config), ResultStore(config)
    published, release, evicting = (threading.Event() for _ in range(3))
    destination = []
    original_replace, original_stat, original_room = (
        os.replace,
        Path.stat,
        second._make_room,
    )

    def replace(source, target):
        original_replace(source, target)
        if not destination:
            destination.append(target)

    def stat(path, *args, **kwargs):
        if destination and path == destination[0] and not published.is_set():
            published.set()
            assert release.wait(3)
        return original_stat(path, *args, **kwargs)

    def make_room(size):
        evicting.set()
        return original_room(size)

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(second, "_make_room", make_room)
    with ThreadPoolExecutor(2) as pool:
        saved_first = pool.submit(first.store, envelope, payload)
        assert published.wait(3)
        saved_second = pool.submit(second.store, envelope, payload)
        try:
            assert not evicting.wait(0.1)
        finally:
            release.set()
        assert saved_first.result(timeout=3)["byte_count"] == len(payload)
        assert saved_second.result(timeout=3)["byte_count"] == len(payload)


@pytest.mark.asyncio
async def test_worker_error_releases_admission():
    limiter = WorkLimiter(1, 1)

    def fail():
        raise ValueError("failed query")

    for _ in range(4):
        with pytest.raises(ValueError, match="failed query"):
            await limiter.run(fail)
    assert await limiter.run(lambda: "ok") == "ok"


@pytest.mark.asyncio
async def test_list_tools_does_not_touch_output_directory(monkeypatch, tmp_path):
    monkeypatch.setenv("MSSQL_RESULT_OUTPUT_DIR", str(tmp_path / "not-created"))

    def unexpected_io(*args, **kwargs):
        raise AssertionError("filesystem I/O on event loop")

    monkeypatch.setattr(Path, "mkdir", unexpected_io)
    monkeypatch.setattr(Path, "resolve", unexpected_io)
    tools = await server.list_tools()
    assert server.GET_RESULT_TOOL in {tool.name for tool in tools}

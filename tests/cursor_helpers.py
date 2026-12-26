"""Mock cursor batches reset on execute, just like a fresh result set."""

from unittest.mock import Mock


def batch_cursor(cursor, rows):
    cursor.fetchall.return_value = rows
    position = 0

    def execute(*args, **kwargs):
        nonlocal position
        position = 0

    def fetchmany(size=128):
        nonlocal position
        batch = rows[position : position + size]
        position += len(batch)
        return batch

    cursor.execute.side_effect = execute
    cursor.fetchmany = Mock(side_effect=fetchmany)
    return cursor

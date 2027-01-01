"""验证建库页大小、WAL 和存量数据的兼容性。"""

import sqlite3
from contextlib import closing

import pytest

from iosql import Database, Segment
from iosql.utils.mysqlite import Database as SQLiteFile


def _settings(path):
    with closing(sqlite3.connect(path)) as conn:
        return (conn.execute("PRAGMA page_size").fetchone()[0],
                conn.execute("PRAGMA journal_mode").fetchone()[0])


def test_page_size_applies_to_new_segments_only(tmp_path):
    """同一表可混读不同页大小的分段，重开不重写旧文件。"""
    uri = f"sqlite://{tmp_path / 'wide'}"
    columns = {"id": "integer", **{f"f{i}": "float" for i in range(499)}}
    rows = [dict.fromkeys(columns, 1.25) | {"id": i} for i in range(3)]
    with Database(uri, pragma_dict={"page_size": 8192}) as db:
        table = db.table("wide", pk=["id"], columns=columns,
                         segment=Segment.rows(max_rows=2, stats_columns=["id"]))
        table.write(rows[:1])
        old = table.segments()[0]["path"]
    assert _settings(old) == (8192, "wal")
    with Database(uri, pragma_dict={"page_size": 4096}) as db:
        table = db.table("wide")
        table.write(rows[1:])
        paths = {s["path"] for s in table.segments()}
        assert len(paths) == 2
        assert list(table.iter_select(order_by="id", batch_size=1)) == rows
    assert _settings(old) == (8192, "wal")
    assert _settings((paths - {old}).pop()) == (4096, "wal")


@pytest.mark.parametrize("key", ["page_size", "PAGE_SIZE"])
def test_file_page_size_after_wal_option(tmp_path, key):
    """单文件入口应支持大小写和任意传参顺序，保持输入字典不变。"""
    path = tmp_path / "one.db"
    options = {"journal_mode": "wal", key: 16384}
    with SQLiteFile(str(path), pragma_dict=options) as db:
        db.execute("CREATE TABLE test (id INTEGER)")
    assert _settings(path) == (16384, "wal")
    assert options == {"journal_mode": "wal", key: 16384}

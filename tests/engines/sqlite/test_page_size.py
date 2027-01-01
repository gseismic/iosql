"""验证建库页大小、WAL 和存量数据的兼容性。"""

import json
import shutil
import sqlite3
from contextlib import closing

import pytest

from iosql import Database, Partition, Segment
from iosql.exception import BadArgument, UnsafeOperation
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


def _sizes(table):
    return [_settings(seg["path"])[0] for seg in table.segments()]


def test_auto_page_size_per_table_and_copy(tmp_path):
    """同库窄表与宽表独立选页，复制整个目录后新分区继承，增列不重置。"""
    src, dst = tmp_path / "src", tmp_path / "copy"
    columns = {"id": "integer", **{f"v{i}": "float" for i in range(499)}}
    row = dict.fromkeys(columns, 1.25) | {"id": 1}
    with Database(f"sqlite://{src}") as db:
        wide = db.table("wide", pk=["id"], columns=columns, partition=Partition.range("id", every=10))
        wide.write(row)
        narrow = db.table("narrow", pk=["id"], columns={"id": "integer"})
        narrow.write({"id": 1})
        assert _sizes(wide) == [8192]
        assert _sizes(narrow) == [4096]
        assert narrow.get_table_meta()["sqlite_page_size"] == 4096
    shutil.copytree(src, dst)
    with Database(str(dst)) as db:
        wide = db["wide"]
        wide.write({"id": 2, "extra": 7})
        wide.write({"id": 10})
        assert _sizes(wide) == [8192, 8192]
        assert wide.get_table_meta()["sqlite_page_size"] == 8192
        assert wide.select(["id", "extra"], order_by="id") == [
            {"id": 1, "extra": None}, {"id": 2, "extra": 7}, {"id": 10, "extra": None},
        ]


def test_manual_preference_survives_reopen_and_override(tmp_path):
    """手动覆盖在新段创建后持久化，已有段不变，后续实例按表继承。"""
    uri = f"sqlite://{tmp_path / 'manual'}"
    with Database(uri, pragma_dict={"PAGE_SIZE": "16384"}) as db:
        table = db.table("t", pk=["id"], columns={"id": "integer"},
                         segment=Segment.rows(max_rows=1))
        table.write({"id": 0})
    for index, option in enumerate([None, {"page_size": 8192}, None], start=1):
        with Database(uri, pragma_dict=option) as db:
            table = db["t"]
            table.write({"id": index})
    with Database(uri) as db:
        assert _sizes(db["t"]) == [16384, 16384, 8192, 8192]
        assert db["t"].get_table_meta()["sqlite_page_size"] == 8192


def test_legacy_open_backfills_only_once(tmp_path):
    """模拟旧库缺少策略，单连接预算下仅打开表即可补齐，既有文件不重写。"""
    uri = f"sqlite://{tmp_path / 'legacy'}"
    with Database(uri, pragma_dict={"page_size": 16384}) as db:
        table = db.table("t", pk=["id"], columns={"id": "integer"},
                         segment=Segment.rows(max_rows=1), description="旧表")
        table.write({"id": 1})
        path = table.table_meta_path
    with closing(sqlite3.connect(path)) as conn, conn:
        meta = json.loads(conn.execute("SELECT meta FROM meta").fetchone()[0])
        meta.pop("sqlite_page_size", None)
        meta["unknown_field"] = "保留"
        conn.execute("UPDATE meta SET meta=?", (json.dumps(meta),))
        conn.execute("CREATE TABLE audit(n INTEGER)")
        conn.execute("CREATE TRIGGER log_update AFTER UPDATE ON meta BEGIN INSERT INTO audit VALUES(1); END")
    with Database(uri, pragma_dict={"query_only": 1}) as db:
        assert db["t"].select() == [{"id": 1}]
        assert "sqlite_page_size" not in db["t"].get_table_meta()
    for _ in range(2):
        with Database(uri, max_process_connections=1) as db:
            table = db.table("t")
            assert table.spec().description == "旧表"
            assert table.get_table_meta()["sqlite_page_size"] == 16384
        with closing(sqlite3.connect(path)) as conn:
            assert json.loads(conn.execute("SELECT meta FROM meta").fetchone()[0]) == {
                **meta, "sqlite_page_size": 16384}
            assert conn.execute("SELECT count(*) FROM audit").fetchone()[0] == 1
    with Database(uri) as db:
        db["t"].write({"id": 2})
        assert _sizes(db["t"]) == [16384, 16384]


@pytest.mark.parametrize("partitioned", [False, True])
def test_manual_create_table_uses_declared_width(tmp_path, partitioned):
    """无样本的显式建表依声明选页，分区延迟创建后仍沿用。"""
    columns = {"id": "integer", **{f"v{i}": "float" for i in range(999)}}
    with Database(f"sqlite://{tmp_path / 'manual_ddl'}") as db:
        part = Partition.range("id", every=10) if partitioned else None
        db["wide"].create_table(columns, pk=["id"], partition=part)
        assert db["wide"].get_table_meta()["sqlite_page_size"] == 16384
    with Database(str(tmp_path / "manual_ddl")) as db:
        db["wide"].write({"id": 1})
        assert _sizes(db["wide"]) == [16384]


def test_parquet_does_not_persist_sqlite_policy(tmp_path):
    """共享目录代码不能将 SQLite 物理配置写入 Parquet。"""
    uri = f"parquet://{tmp_path / 'p'}"
    with Database(uri) as db:
        db.table("t", pk=["id"], columns={"id": "integer"}).write({"id": 1})
    with Database(uri) as db:
        assert "sqlite_page_size" not in db["t"].get_table_meta()


def test_size_sample_counts_text_and_missing_values(tmp_path):
    """稀疏行不为缺失值分配载荷，中文变长列按 UTF-8 字节估算。"""
    with Database(f"sqlite://{tmp_path / 'sizes'}") as db:
        sparse = db.table("sparse", pk=["id"], columns={
            "id": "integer", **{f"v{i}": "float" for i in range(500)},
        })
        sparse.write({"id": 1, "v3": 1.5})
        large = db.table("text_data", pk=["id"], columns={"id": "integer", "value": "text"})
        large.write([{"id": 1}, {"id": 2, "value": "宽" * 2000}])
        assert _sizes(sparse) == [4096]
        assert _sizes(large) == [8192]


def test_invalid_page_size_rejected_before_creating_file(tmp_path):
    """显式配置和旧元数据都只能提供合法页大小，失败不能新建分段。"""
    uri = f"sqlite://{tmp_path / 'bad'}"
    with Database(uri, pragma_dict={"page_size": 7000}) as db:
        with pytest.raises(BadArgument, match="page_size"):
            db.table("t", pk=["id"])
    with Database(uri) as db:
        table = db.table("t", pk=["id"], segment=Segment.rows(max_rows=1))
        table.write({"id": 1})
        meta = table.get_table_meta()
        meta["sqlite_page_size"] = "8192"
        table._overwrite_table_meta(meta)
        with pytest.raises(UnsafeOperation, match="sqlite_page_size"):
            table.write({"id": 2})
        assert table.select() == [{"id": 1}]
        assert len(table.segments()) == 1

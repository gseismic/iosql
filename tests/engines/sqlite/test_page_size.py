"""验证建库页大小、WAL 和存量数据的兼容性。"""

import errno
import json
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from iosql import Database, Partition, Segment
from iosql.exception import BadArgument, MigrationError, UnsafeOperation
from iosql.utils.mysqlite import Database as SQLiteFile
from iosql.utils.mysqlite.exception import BadArgument as FileBadArgument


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


def _stored_meta(root):
    with closing(sqlite3.connect(root / "t" / "meta.sqlite3")) as conn:
        return json.loads(conn.execute("SELECT meta FROM meta WHERE table_name='t'").fetchone()[0])


def _legacy_table(root, *, segmented=False):
    """构造有两个数据文件、尚无页大小记录的旧表。"""
    with Database(f"sqlite://{root}", pragma_dict={"page_size": 8192}) as db:
        table = db.table("t", pk=["id"], columns={"id": "integer"},
                         partition=Partition.range("id", every=10),
                         segment=Segment.rows(max_rows=1) if segmented else None)
        table.write([{"id": 1}, {"id": 11}])
        paths = [Path(s["path"]) for s in table.segments()]
    meta = _stored_meta(root)
    del meta["sqlite_page_size"]
    with closing(sqlite3.connect(root / "t" / "meta.sqlite3")) as conn, conn:
        conn.execute("UPDATE meta SET meta=?", (json.dumps(meta),))
    (root / "t" / ".iosql.write.lock").unlink()
    return meta, paths


@pytest.mark.parametrize("dry_run", [True, False])
def test_migration_does_not_upgrade_source(tmp_path, dry_run):
    """迁移或预览不修改源表，同一实例随后正常打开仍应执行一次补写。"""
    root, dest = tmp_path / "src", tmp_path / "dst"
    before, _ = _legacy_table(root)
    with Database(root) as db:
        result = db.migrate_to(f"sqlite://{dest}", dry_run=dry_run, verify="row-count")
        assert result.source_rows == 2
        assert dest.exists() is not dry_run
        assert _stored_meta(root) == before
        assert not (root / "t" / ".iosql.write.lock").exists()
        assert db["t"].get_table_meta()["sqlite_page_size"] == 8192


def test_first_open_after_publication_refreshes_cached_declaration(tmp_path):
    """迁移发布空表后，已缓存的旧声明在首次普通打开时就应按新契约补齐。"""
    with Database(f"sqlite://{tmp_path / 'src'}") as src, Database(f"sqlite://{tmp_path / 'dst'}") as dst:
        columns = {"id": "integer", **{f"v{i}": "float" for i in range(499)}}
        src.table("t", pk=["id"], columns=columns)
        dst.table("t", pk=["id"], columns={"id": "integer"})
        src.migrate_to(dst.uri, verify="row-count")
        assert dst["t"].get_table_meta()["sqlite_page_size"] == 8192


@pytest.mark.parametrize("verify", ["row-count", None])
def test_rejected_migration_leaves_target_page_size_untouched(tmp_path, verify):
    """预检拒绝或暂存写入冲突时，源实例的显式页大小都不能泄漏到正式目标。"""
    dest = tmp_path / "dst"
    before, _ = _legacy_table(dest)
    with Database(f"sqlite://{tmp_path / 'src'}", pragma_dict={"page_size": 32768}) as db:
        table = db.table("t", pk=["id"], columns={"id": "integer"},
                         partition=Partition.range("id", every=10))
        table.write({"id": 1})
        if verify:
            with pytest.raises(BadArgument, match="row-count"):
                table.migrate_to(f"sqlite://{dest}", verify=verify)
        else:
            with pytest.raises(MigrationError) as error:
                table.migrate_to(f"sqlite://{dest}")
            assert isinstance(error.value.__cause__, sqlite3.IntegrityError)
    assert _stored_meta(dest) == before
    assert not (dest / "t" / ".iosql.write.lock").exists()
    with Database(dest) as db:
        db["t"].write({"id": 21})
        assert _sizes(db["t"]) == [8192] * 3


@pytest.mark.parametrize("segmented", [True, False])
def test_damaged_sample_does_not_block_diagnosis(tmp_path, segmented):
    """采样失败时能查询健康分区并报告坏段，修复文件后再补写真实页大小。"""
    root = tmp_path / "damaged"
    before, paths = _legacy_table(root, segmented=segmented)
    original = paths[-1].read_bytes()
    paths[-1].write_bytes(b"invalid database" * 512)
    with Database(root) as db:
        table = db["t"]
        assert table.select(where="id == 1") == [{"id": 1}]
        report = table.validate(deep=True)
        assert report.checked_segments == 2
        assert "sqlite_integrity_failed" in {e.code for e in report.errors}
        assert "row_count_mismatch" not in {e.code for e in report.errors}
        with pytest.raises((sqlite3.DatabaseError, UnsafeOperation)):
            table.select(where="id == 11")
    assert _stored_meta(root) == before
    paths[-1].write_bytes(original)
    with Database(root) as db:
        assert db["t"].get_table_meta()["sqlite_page_size"] == 8192


@pytest.mark.parametrize("mode", ["readonly", "write"])
def test_web_read_does_not_sample_or_upgrade_legacy_tables(tmp_path, monkeypatch, mode):
    """只读列表和契约查询应只读清单，不应打开采样文件或启动升级。"""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from iosql.engines.sqlite import Table
    from iosql.web import create_app

    root = tmp_path / "web"
    before, _ = _legacy_table(root)
    samples = []
    original = Table._legacy_page_size

    def sample(table):
        samples.append(table.table_name)
        return original(table)

    monkeypatch.setattr(Table, "_legacy_page_size", sample)
    with TestClient(create_app(f"sqlite://{root}", mode=mode), base_url="http://localhost") as client:
        assert client.get("/api/tables").status_code == 200
        assert client.get("/api/table/t/spec").status_code == 200
        assert samples == []
        assert _stored_meta(root) == before
        assert not (root / "t" / ".iosql.write.lock").exists()
        if mode == "write":
            assert client.post("/api/table/t/write", json={"rows": [{"id": 21}]}).status_code == 200
            assert samples == ["t"]
            assert _stored_meta(root)["sqlite_page_size"] == 8192


@pytest.mark.parametrize("command", ["spec", "cleanup-obsolete", "repartition"])
def test_cli_inspection_does_not_upgrade_legacy_tables(tmp_path, command):
    """只读检查、清理预览和重分区预览均应保持正式源库不变。"""
    from typer.testing import CliRunner
    from iosql.cli import app

    root = tmp_path / "source"
    before, _ = _legacy_table(root, segmented=True)
    args = [command, "-s", str(root), "-t", "t"]
    if command == "repartition":
        args += ["--partition", "range(id,width=20)", "--target", str(tmp_path / "dst"), "--dry-run"]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert _stored_meta(root) == before
    assert not (root / "t" / ".iosql.write.lock").exists()


@pytest.mark.parametrize("value", [1, "ON", True])
def test_query_only_does_not_claim_unmarked_legacy_database(tmp_path, value):
    """旧库只读打开不能创建类型标记或表写锁，也不应补页大小。"""
    root = tmp_path / "unmarked"
    before, _ = _legacy_table(root)
    marker = root / "__iosql_database__.json"
    marker.unlink()
    with Database(root, pragma_dict={"QUERY_ONLY": value}) as db:
        assert db.table("t").count_rows() == 2
    assert not marker.exists()
    assert not (root / "t" / ".iosql.write.lock").exists()
    assert _stored_meta(root) == before


def test_readonly_filesystem_defers_page_size(tmp_path, monkeypatch):
    """只读挂载不允许创建表锁时仍可查，下次可写打开重试。"""
    root = tmp_path / "readonly"
    before, _ = _legacy_table(root)
    original = os.open

    def deny_write_lock(path, flags, *args, **kwargs):
        if str(path).endswith(".iosql.write.lock"):
            raise OSError(errno.EROFS, os.strerror(errno.EROFS), path)
        return original(path, flags, *args, **kwargs)

    with monkeypatch.context() as patch, Database(root) as db:
        patch.setattr(os, "open", deny_write_lock)
        assert db["t"].count_rows() == 2
    assert _stored_meta(root) == before
    with Database(root) as db:
        assert db["t"].get_table_meta()["sqlite_page_size"] == 8192


@pytest.mark.parametrize("failure", ["batch_size", "commit", "connect"])
def test_retry_first_write_uses_current_sample(tmp_path, monkeypatch, failure):
    """首写未建文件便失败后，宽行重试时真实页大小与元数据以及后续分区一致。"""
    with Database(f"sqlite://{tmp_path / 'retry'}") as db:
        table = db.table("t", pk=["id"], columns={"id": "integer", "v": "text"},
                         partition=Partition.range("id", every=10))
        row = {"id": 1, "v": "x"}
        if failure == "connect":
            original = sqlite3.connect

            def unavailable(path, *args, **kwargs):
                if str(path).endswith("0.sqlite3"):
                    raise sqlite3.OperationalError("模拟建连失败")
                return original(path, *args, **kwargs)

            with monkeypatch.context() as patch, pytest.raises(sqlite3.OperationalError, match="模拟"):
                patch.setattr(sqlite3, "connect", unavailable)
                table.write(row)
        else:
            with pytest.raises(FileBadArgument if failure == "batch_size" else ValueError, match=failure):
                table.write(row, **{failure: 0})
        assert not list(Path(table.table_part_path).glob("*.sqlite3"))
        table.write({"id": 2, "v": "x" * 6000})
        table.write({"id": 12})
        assert table.get_table_meta()["sqlite_page_size"] == 8192
        assert _sizes(table) == [8192, 8192]

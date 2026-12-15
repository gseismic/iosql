"""有序限量查询必须保留全局排序，并限制跨物理文件的候选行。"""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from iosql import Case, Database, Partition, Segment
from iosql.exception import BadArgument, SchemaConflict, UnsafeOperation
from iosql.utils.mysqlite.connection_pool import DatabaseConnectionPool


@pytest.mark.parametrize("direction", ["asc", "desc"])
def test_sqlite_ordered_limit_discards_losing_file_tails(tmp_path, monkeypatch, direction):
    with Database(f"sqlite://{tmp_path / 'pages'}", max_open_partitions=1) as db:
        table = db.table("ticks", pk="ts", columns={"ts": "integer", "v": "integer"},
                         partition=Partition.range("ts", 100))
        table.write([{"ts": ts, "v": ts % 2} for ts in range(1200)])
        visits = []
        original = table._row_sort_value

        def tracked(row, field):
            visits.append(row["ts"])
            return original(row, field)

        monkeypatch.setattr(table, "_row_sort_value", tracked)
        result = table.select(["v"], order_by="ts " + direction, limit=20, to_dict=False)
        seq = range(20) if direction == "asc" else range(1199, 1179, -1)
        assert [tuple(row) for row in result] == [(ts % 2,) for ts in seq]
        assert len(visits) <= 20 + 11
        assert not any(table._db_parts_leases.values())


@pytest.mark.parametrize("direction", ["asc", "desc"])
def test_repeated_page_reuses_cached_partitions_before_eviction(tmp_path, monkeypatch, direction):
    with Database(f"sqlite://{tmp_path / 'pages'}", max_open_partitions=3) as db:
        table = db.table("ticks", pk="ts", columns={"ts": "integer"},
                         partition=Partition.range("ts", 10))
        table.write([{"ts": i} for i in range(80)])
        order = "ts " + direction
        expected = table.select(order_by=order)[:5]
        assert table.select(order_by=order, limit=5) == expected
        created = []
        original = DatabaseConnectionPool._create_connection

        def track(pool):
            if Path(pool.db_file).parent.name == "data":
                created.append(pool.db_file)
            return original(pool)

        monkeypatch.setattr(DatabaseConnectionPool, "_create_connection", track)
        assert table.select(order_by=order, limit=5) == expected
        # 先读最有希望的一个文件，再使用缓存中剩余的两个文件。
        assert len(created) <= 6
        assert len(table._db_parts) <= 3
        assert not any(table._db_parts_leases.values())


def test_ordered_key_probe_respects_ties_and_reports_missing_column(tmp_path):
    with Database(f"sqlite://{tmp_path / 'db'}", max_process_connections=1) as db:
        table = db.table("ticks", pk=["symbol", "ts"], partition=Partition.range("ts", 10),
                         columns={"ts": "integer", "symbol": "TEXT COLLATE NOCASE", "v": "integer"})
        table.write([{"ts": 10 * i, "symbol": "a" if i % 2 else "A", "v": i} for i in range(8)])
        refs = table._physical_part_refs(lightweight=True)
        # 模拟旧分区中同值且 NOCASE 并列的记录，降序会先访问文件序号最大的行。
        for ref in refs:
            with closing(sqlite3.connect(ref.path)) as conn:
                conn.execute("UPDATE data SET ts = 0")
                conn.commit()
        order = "ts desc, symbol"
        result = table.select(order_by=order, limit=2)
        assert [r["v"] for r in result] == [0, 1]
        with closing(sqlite3.connect(refs[0].path)) as conn:
            conn.execute("ALTER TABLE data RENAME COLUMN symbol TO missing")
        with pytest.raises(BadArgument, match="symbol"):
            table.select(order_by=order, limit=2)
        # 显式投影仍要验证每个文件的返回列，不能只检查排序键。
        with pytest.raises(SchemaConflict, match="symbol"):
            table.select(["symbol"], order_by="ts desc", limit=2)
        assert not any(table._db_parts_leases.values())


@pytest.mark.parametrize("engine", ["sqlite", "parquet"])
@pytest.mark.parametrize("segmented", [True, False])
def test_ordered_limit_mixed_order_or_and_competing_files(tmp_path, engine, segmented):
    with Database(f"{engine}://{tmp_path / engine}") as db:
        options = {"segment": Segment.rows(max_rows=7)} if segmented else {}
        table = db.table("ticks", pk=["part", "id"], partition=Partition.range("part", 1),
                         columns={"part": "integer", "id": "integer", "v": "integer", "s": "text"},
                         **options)
        rows = [{"part": p, "id": i, "v": None if (p + i) % 9 == 0 else (i * 7 + p) % 5,
                 "s": str(i % 3)} for p in range(3) for i in range(12)]
        table.write(rows)
        where = Case("id", ">", 4) + Case("part", "<=", 1)
        order = "v desc, s, part desc, id"
        expected = table.select(where=where, order_by=order)
        for limit in (1, 8, 13, 100):
            assert table.select(where=where, order_by=order, limit=limit) == expected[:limit]
        assert table.select(["id"], where=where, order_by=order, limit=8) == [
            {"id": row["id"]} for row in expected[:8]
        ]


def test_descending_ties_preserve_original_file_order(tmp_path):
    with Database(f"sqlite://{tmp_path / 'ties'}") as db:
        table = db.table("ticks", pk="ts", columns={"ts": "integer", "v": "TEXT COLLATE NOCASE"},
                         partition=Partition.range("ts", 1))
        table.write([{"ts": ts, "v": "A" if ts % 2 else "a"} for ts in range(9)])
        expected = table.select(order_by="v desc")
        assert table.select(order_by="v desc", limit=3) == expected[:3]


def test_single_file_must_have_physical_order_column(tmp_path):
    with Database(f"sqlite://{tmp_path / 'schema'}") as db:
        table = db.table("items", pk="id", columns={"id": "integer", "score": "integer"})
        table.write({"id": 1, "score": 42})
        path = table._physical_part_refs(lightweight=True)[0].path
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("ALTER TABLE data RENAME COLUMN score TO missing")
        with pytest.raises(BadArgument, match="score"):
            table.select(order_by="score", limit=1)


def test_ordered_limit_does_not_trust_partition_names_or_hide_missing_files(tmp_path):
    with Database(f"sqlite://{tmp_path / 'pages'}") as db:
        table = db.table("ticks", pk="ts", columns={"ts": "integer"}, partition=Partition.range("ts", 10))
        table.write([{"ts": ts} for ts in (0, 10, 20)])
        refs = table._physical_part_refs(lightweight=True)
        with table._part_db(refs[0].path) as part:
            part["data"].execute("UPDATE data SET ts = 999", commit=True)
        assert table.select(order_by="ts desc", limit=1) == [{"ts": 999}]
    with Database(f"sqlite://{tmp_path / 'pages'}") as db:
        Path(refs[0].path).unlink()
        with pytest.raises(UnsafeOperation):
            db["ticks"].select(order_by="ts desc", limit=1)


@pytest.mark.parametrize("options", [{}, {"order_by": "ts", "limit": 1}, {"limit": 8}])
def test_or_does_not_hide_a_broken_registered_table(tmp_path, options):
    with Database(f"sqlite://{tmp_path / 'pages'}") as db:
        table = db.table("ticks", pk="ts", columns={"ts": "integer"}, partition=Partition.range("ts", 10))
        table.write([{"ts": ts} for ts in (0, 10, 20)])
        victim = table._get_part_dbfile(20)
        with closing(sqlite3.connect(victim)) as conn:
            conn.execute("DROP TABLE data")
        with pytest.raises(UnsafeOperation, match=Path(victim).name):
            table.select(where=Case("ts", "=", 0) + Case("ts", ">=", 10), **options)


@pytest.mark.parametrize("engine", ["sqlite", "parquet"])
def test_segmented_enumeration_reads_one_manifest_and_contract(tmp_path, engine):
    from unittest.mock import patch

    from iosql.engines.sqlite.table import _TABLE_SEGMENT_TABLE_NAME

    with Database(f"{engine}://{tmp_path / engine}") as db:
        table = db.table("ticks", pk="id", columns={"id": "integer"},
                         partition=Partition.range("id", 10), segment=Segment.rows(max_rows=2))
        table.write([{"id": p * 10 + i} for p in range(6) for i in range(4)])
        with patch.object(table, "_segment_infos", wraps=table._segment_infos) as scans, \
                patch.object(table, "spec", wraps=table.spec) as specs:
            refs = table._physical_part_refs(lightweight=True)
            assert len(refs) == 12
            assert scans.call_count == 1
            assert specs.call_count <= 1
        # 每次枚举都要读取最新状态。仅有废弃段的分区不能被当作丢失的 legacy 文件。
        manifest = table.table_meta_db[_TABLE_SEGMENT_TABLE_NAME]
        key = refs[0].logical_part
        manifest.execute_params(
            f"UPDATE {_TABLE_SEGMENT_TABLE_NAME} SET state = ? WHERE logical_part = ?",
            ["obsolete", key], commit=True,
        )
        assert table._physical_part_refs([key], lightweight=True) == []
        assert len(table._physical_part_refs([key], include_obsolete=True, lightweight=True)) == 2
        manifest.execute_params(
            f"UPDATE {_TABLE_SEGMENT_TABLE_NAME} SET state = ? WHERE logical_part = ?",
            ["invalid", key], commit=True,
        )
        with pytest.raises(UnsafeOperation, match="非法发布状态"):
            table._physical_part_refs([key], lightweight=True)
        assert len(table._physical_part_refs([key], include_obsolete=True, lightweight=True)) == 2

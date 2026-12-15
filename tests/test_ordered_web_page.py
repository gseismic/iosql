"""有序首页在同一次文件访问内检查 NULL，同时保持分页的完整性。"""

import sqlite3
from collections import Counter
from contextlib import closing

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from iosql import Database, Partition, Segment
from iosql.engines.sqlite.table import Table
from iosql.utils.mysqlite.table import Table as PhysicalTable
from iosql.web import create_app


def _seed(uri, segmented):
    options = ({"segment": Segment.rows(max_rows=3)} if segmented
               else {"partition": Partition.range("id", 3)})
    with Database(uri) as db:
        table = db.table("items", pk="id", columns={"id": "integer", "score": "integer"}, **options)
        table.write([{"id": i, "score": None if i == 0 else i // 2} for i in range(12)])


@pytest.mark.parametrize("direction", ["asc", "desc"])
@pytest.mark.parametrize("segmented", [False, True])
def test_first_page_visits_each_file_once(tmp_path, monkeypatch, direction, segmented):
    uri = f"sqlite://{tmp_path / 'db'}"
    _seed(uri, segmented)
    visits = Counter()
    acquire = Table._acquire_part_db

    def track(self, path, auto_commit):
        visits[path] += 1
        return acquire(self, path, auto_commit)

    monkeypatch.setattr(Table, "_acquire_part_db", track)
    with TestClient(create_app(uri), base_url="http://localhost") as client:
        response = client.post("/api/table/items/rows", json={"order_by": f"id {direction}", "limit": 2})
        assert response.status_code == 200, response.text
        assert [r["id"] for r in response.json()["rows"]] == ([0, 1] if direction == "asc" else [11, 10])
        assert len(visits) == 4
        assert set(visits.values()) == {1}


@pytest.mark.parametrize("direction", ["asc", "desc"])
@pytest.mark.parametrize("segmented", [False, True])
def test_first_page_sorts_full_rows_only_for_competing_files(tmp_path, monkeypatch, direction, segmented):
    uri = f"sqlite://{tmp_path / 'db'}"
    options = {"segment": Segment.rows(max_rows=10)} if segmented else {}
    rows = [{"ts": i, "id": i % 3, "text": str(i)} for i in range(80)]
    with Database(uri) as db:
        table = db.table("ticks", pk=["id", "ts"], partition=Partition.range("ts", 10),
                         columns={"id": "integer", "ts": "integer", "text": "text"}, **options)
        table.write(rows)
        refs = table._physical_part_refs(lightweight=True)
    reverse = direction == "desc"
    queries = []
    original = PhysicalTable._query_cursor

    def track(data, sql, params=None):
        if data._table_name == "data" and "order by" in sql.lower():
            queries.append((sql, params))
        return original(data, sql, params)

    monkeypatch.setattr(PhysicalTable, "_query_cursor", track)
    with TestClient(create_app(uri), base_url="http://localhost") as client:
        url = "/api/table/ticks/rows"
        params = {"order_by": f"ts {direction}", "limit": 4}
        response = client.post(url, json=params)
        assert response.status_code == 200, response.text
        expected = rows[::-1] if reverse else rows
        assert response.json()["rows"] == expected[:4]
        assert sum("select *" in sql.lower() for sql, _ in queries) == 1
        assert sum(args == [1] for _, args in queries) == len(refs) - 1

        queries.clear()
        second = client.post(url, json=dict(params, cursor=response.json()["next_cursor"]))
        assert second.status_code == 200, second.text
        assert second.json()["rows"] == expected[4:8]
        assert all("where" in sql.lower() for sql, _ in queries)

        # 在原先落后的文件写入越界且领先的值，保持 WAL 打开。
        victim = refs[0] if reverse else refs[-1]
        ts = 999 if reverse else -1
        index = 0 if reverse else -1
        with closing(sqlite3.connect(victim.path)) as writer:
            writer.execute("UPDATE data SET ts = ? WHERE ts = ?", (ts, rows[index]["ts"]))
            writer.commit()
            rows[index]["ts"] = ts
            response = client.post(url, json=params)
            assert response.status_code == 200, response.text
            assert response.json()["rows"] == sorted(rows, key=lambda row: row["ts"], reverse=reverse)[:4]


@pytest.mark.parametrize("backend", ["sqlite", "parquet"])
@pytest.mark.parametrize("segmented", [False, True])
def test_filtered_null_at_end_of_descending_pages(tmp_path, backend, segmented):
    uri = f"{backend}://{tmp_path / 'db'}"
    _seed(uri, segmented)
    with TestClient(create_app(uri), base_url="http://localhost") as client:
        first = {"order_by": "score desc", "limit": 2}
        high = {"field": "id", "op": ">", "value": 7}
        url = "/api/table/items/rows"
        for low_id in (0, 1):
            low = {"field": "id", "op": "==", "value": low_id}
            params = dict(first, where=[{"or": [high, low]}])
            response = client.post(url, json=params)
            if low_id == 0:
                assert response.status_code == 422, response.text
                assert "NULL" in response.json()["detail"]
                continue
            ids = []
            for _ in range(3):
                assert response.status_code == 200, response.text
                payload = response.json()
                ids.extend(row["id"] for row in payload["rows"])
                if payload["next_cursor"] is None:
                    break
                response = client.post(url, json=dict(params, cursor=payload["next_cursor"]))
            assert ids == [11, 10, 9, 8, 1]
            assert payload["next_cursor"] is None


@pytest.mark.parametrize("segmented", [False, True])
def test_first_page_rejects_unknown_quoted_column(tmp_path, segmented):
    uri = f"sqlite://{tmp_path / 'db'}"
    _seed(uri, segmented)
    with TestClient(create_app(uri), base_url="http://localhost") as client:
        for order in ('"id"', '"id" desc'):
            response = client.post("/api/table/items/rows", json={"order_by": order, "limit": 1})
            assert response.status_code == 422, response.text
            assert "NULL" not in response.json()["detail"]

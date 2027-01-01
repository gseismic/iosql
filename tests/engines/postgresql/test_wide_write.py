"""宽表写入只为当前页准备参数，所有页仍使用同一列序。"""

import pytest

import iosql.engines.postgresql.table as pg


@pytest.mark.parametrize('replace,ignore', [(False, False), (False, True), (True, False)])
def test_wide_pages_reuse_sql_and_bind_only_current_page(monkeypatch, replace, ignore):
    """后页才出现的字段在前页补空，提前失败时不应读取后页的值。"""
    table = pg.Table('postgresql:///unused', 'prices')
    monkeypatch.setattr(pg, '_INSERT_MAX_PARAMS', 6)
    monkeypatch.setattr(table, '_column_types', lambda: {'id': 'int', 'x%': 'float', 'y': 'float'})
    calls = []

    class Cursor:
        def execute(self, query, params):
            calls.append((query, params))
            self.rowcount = len(params) // 3

    class Connection:
        def cursor(self):
            return Cursor()

    class LastRow(dict):
        def get(self, key, default=None):
            assert len(calls) == 2
            return super().get(key, default)

    monkeypatch.setattr(table, 'connect', Connection)
    rows = [{'id': 1, 'x%': 10}, {'id': 2},
            {'y': 32, 'x%': 31, 'id': 3}, {'id': 4, 'y': 42},
            LastRow(id=5, y=52)]
    assert table._insert_into_table(rows, 'prices', pk=['id'], replace=replace, ignore=ignore) == 5
    assert [params for _, params in calls] == [
        [1, 10, None, 2, None, None], [3, 31, 32, 4, None, 42], [5, None, 52],
    ]
    assert calls[0][0] is calls[1][0]
    assert [query.count('%s') for query, _ in calls] == [6, 6, 3]
    assert all('("id", "x%%", "y")' in query for query, _ in calls)

"""按实际 SQL 投影顺序读取宽表，额外排序列不进入输出。"""

import sqlite3
from contextlib import closing

import pytest

from iosql import Database, Partition


@pytest.mark.parametrize('backend', ['sqlite', 'parquet'])
def test_projected_batches_preserve_column_order_and_hide_sort_keys(tmp_path, backend):
    columns = ['ts'] + [f'f{i}' for i in range(63)]
    selected = ['f62', 'f1', 'f37', 'f0', 'f14', 'f61']
    rows = [dict.fromkeys(columns, None)]
    rows[0]['ts'] = 0
    rows.extend({name: t * 100 + i for i, name in enumerate(columns)} for t in (1, 2))
    with Database(f'{backend}://{tmp_path / "wide"}') as db:
        table = db.table('f', pk=['ts'], columns=dict.fromkeys(columns, 'integer'),
                         partition=Partition.range('ts', every=100))
        table.write(rows)
        for order in (None, 'ts desc'):
            expected = [{name: row[name] for name in selected}
                        for row in (rows if order is None else rows[::-1])]
            query = table.query(columns=selected, order_by=order)
            batches = list(query.iter_batches(batch_size=2))
            assert batches == [expected[:2], expected[2:]]
            assert list(batches[0][0]) == selected
            assert query.to_list() == expected
            assert table.select(selected, order_by=order, limit=1) == expected[:1]
            raw = table.iter_select(selected, order_by=order, to_dict=False)
            assert list(map(tuple, raw)) == [tuple(row.values()) for row in expected]
        assert list(table.iter_select(batch_size=2)) == rows


def test_wildcard_batch_uses_each_files_physical_column_order(tmp_path):
    uri = f'sqlite://{tmp_path / "db"}'
    rows = [{'id': 1, 'code': '001'}, {'id': 11, 'code': '011'}]
    with Database(uri) as db:
        table = db.table('t', pk=['id'], partition=Partition.range('id', every=10))
        table.write(rows)
        path = table._get_part_dbfile(10)
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript('''
            ALTER TABLE data RENAME TO old_data;
            CREATE TABLE data(code TEXT, id INTEGER PRIMARY KEY);
            INSERT INTO data SELECT code, id FROM old_data;
            DROP TABLE old_data;
        ''')
    with Database(uri) as db:
        table = db.table('t')
        assert list(table.query().iter_batches(batch_size=2)) == [rows]
        assert list(table.query(order_by='id desc').iter_rows()) == rows[::-1]

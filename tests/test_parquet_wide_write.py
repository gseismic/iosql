"""Parquet 数值列批写与主键冲突回归。"""

import math
import sys

import pytest

from iosql import Database
from iosql.engines.parquet import _bulk


@pytest.mark.parametrize('mode', ['append', 'ignore'])
def test_numeric_vectors_without_arrow_keep_precision(tmp_path, monkeypatch, mode):
    """无 Arrow 批写保留极值、负零和 NULL，重开后逐行校验。"""
    monkeypatch.setattr(_bulk, '_optional_arrow', lambda: None)
    values = [None, -0.0, 5e-324, sys.float_info.max, 1.0000000000000002, 1 << 53]
    columns = {'id': 'integer', 'i': 'integer', **{f'x{k}': 'float' for k in range(98)}}
    rows = [
        dict(id=i, i=[-(1 << 63), (1 << 63) - 1, None][i % 3],
             **{f'x{k}': values[(k + i) % len(values)] for k in range(98)})
        for i in range(512)
    ]
    uri = f'parquet://{tmp_path / "wide"}'
    with Database(uri) as db:
        table = db.table('factors', pk=['id'], columns=columns, schema_policy='strict')
        assert table.write(rows, mode=mode).rows_seen == len(rows)
    with Database(uri) as db:
        actual = db.table('factors').select(order_by='id')
        assert actual == rows
        assert math.copysign(1, actual[0]['x1']) == -1


def test_ignore_composite_keys_preserves_stored_and_first_input_rows(tmp_path):
    """忽略冲突时保留存量记录和批内首条记录，覆盖正负零相等的复合键。"""
    with Database(f'parquet://{tmp_path / "db"}') as db:
        table = db.table('factors', pk=['id', 'key'],
                         columns={'id': 'integer', 'key': 'float', 'value': 'integer'})
        table.write({'id': 0, 'key': 0.0, 'value': -1})
        rows = [{'id': i // 2, 'key': float(i % 2), 'value': i} for i in range(128)]
        table.write(rows, mode='ignore')
        newer = [dict(row, id=row['id'] + 64) for row in rows]
        table.write(newer + [dict(newer[0], key=-0.0, value=999)], mode='ignore')
        assert table.select(order_by='id, key') == [dict(rows[0], value=-1), *rows[1:], *newer]

"""宽行快速写入仍需逐值验证、保留列序并正确处理省略字段。"""

import pytest

from iosql import Database, Segment
from iosql.exception import BadArgument
from iosql.utils.mysqlite.sql import group_rows_by_keys, normalize_sqlite_parameters


def test_native_numeric_rows_still_check_last_value(tmp_path):
    """确保整批末尾的数字或文本类型冲突都在落盘前报错。"""
    with Database(f'sqlite://{tmp_path / "db"}') as db:
        columns = {'id': 'integer', **dict.fromkeys((f'v{i}' for i in range(64)), 'float'),
                   'payload': 'blob'}
        table = db.table('wide', pk=['id'], columns=columns)
        rows = [dict.fromkeys(columns, 1.25) | {'id': i, 'payload': None} for i in range(10)]
        rows[-1]['payload'] = 3
        with pytest.raises(BadArgument, match='payload'):
            table.write(rows)
        assert not table.table_parts()
        rows[-1]['payload'] = b'ok'
        rows[-1]['v63'] = 'bad'
        with pytest.raises(BadArgument, match='v63'):
            table.write(rows)
        assert not table.table_parts()


def test_limited_stats_still_check_default_after_dense_rows(tmp_path):
    """末行省略统计列时，分段范围仍应包含 SQLite 实际写入的默认值。"""
    with Database(f'sqlite://{tmp_path / "db"}') as db:
        table = db.table('wide', pk=['id'], segment=Segment.rows(max_rows=100, stats_columns=['v']))
        other = dict.fromkeys((f'f{i}' for i in range(64)), 1.5)
        table.write([{'id': 1, 'v': 2, **other}, {'id': 2, 'v': 3, **other},
                     {'id': 3, **other}], default={'v': 7})
        assert table.segments()[0]['stats']['v'] == {'min': 2, 'max': 7}
        assert table.select(['id'], where='v == 7') == [{'id': 3}]


def test_same_order_then_reordered_keys_and_custom_access():
    """乱序字典和自定义取值不能沿用前行的值顺序。"""
    class SpecialRow(dict):
        def __getitem__(self, name):
            return super().__getitem__(name) + 10

    groups = group_rows_by_keys([{'a': 1, 'b': 2}, {'a': 3, 'b': 4}, {'b': 6, 'a': 5},
                                 SpecialRow(a=7, b=8), {'b': 9}])
    assert groups == [(['a', 'b'], [[1, 2], [3, 4], [5, 6], [17, 18]]), (['b'], [[9]])]


def test_numpy_at_tail_is_normalized_even_after_native_values():
    """尾部 NumPy 标量仍需转换，调用方的列表保持原样。"""
    np = pytest.importorskip('numpy')
    values = [1, 'x', None, 1.25, np.int64(17)]
    converted = normalize_sqlite_parameters(values)
    assert converted == (1, 'x', None, 1.25, 17)
    assert type(converted[-1]) is int
    assert type(values[-1]) is np.int64

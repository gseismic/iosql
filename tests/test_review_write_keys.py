"""主键声明、绑定值和首次落盘必须一致。"""

import math

import pytest

from iosql import Database, Partition
from iosql.exception import BadArgument, TableSpecConflict


@pytest.mark.parametrize('entry', ['write', 'insert_all', 'upsert_all'])
@pytest.mark.parametrize('composite', [False, True])
def test_sqlite_nan_key_rejected_before_any_partition(tmp_path, entry, composite):
    pk = ['part', 'id'] if composite else ['id']
    with Database(f'sqlite://{tmp_path / "db"}') as db:
        table = db.table('records', pk=pk, columns={'part': 'integer', 'id': 'integer'},
                         partition=Partition.range('part', every=10) if composite else None)
        original = {'part': 0, 'id': 9}
        table.write(original)
        before = table.table_parts()
        batch = [{'part': 11, 'id': 10}, {'part': 22, 'id': float('nan')}]
        with pytest.raises(BadArgument, match=r'row\[1\].*主键'):
            getattr(table, entry)(batch, **({} if entry == 'write' else {'pk': pk}))
        assert table.table_parts() == before
        assert table.select() == [original]


@pytest.mark.parametrize('entry', ['insert_all', 'upsert_all'])
@pytest.mark.parametrize('pk', [[], ['other']])
def test_first_write_cannot_change_declared_key(tmp_path, entry, pk):
    with Database(f'sqlite://{tmp_path / "db"}') as db:
        table = db.table('records', pk='id', columns={'id': 'integer', 'other': 'integer'})
        with pytest.raises(TableSpecConflict, match='PrimaryKeyCanNotChange'):
            getattr(table, entry)([{'id': None, 'other': 1}], pk=pk)
        assert table.get_table_meta() is None
        assert table.table_parts() == []
        table.insert_all({'id': 1, 'other': 2}, pk='id')
        table.insert_all({'id': 2, 'other': 2}, pk='id')
        assert table.get_table_meta()['pk'] == ['id']
        assert table.count_rows() == 2


def test_nan_binding_depends_on_backend_and_column(tmp_path):
    np = pytest.importorskip('numpy')
    with Database(f'sqlite://{tmp_path / "sqlite"}') as db:
        table = db.table('records', pk='id', columns={'id': 'integer', 'v': 'float'})
        with pytest.raises(BadArgument, match='主键'):
            table.write({'id': np.float32('nan')})
        table.write({'id': np.int64(1), 'v': float('nan')})
        assert table.select() == [{'id': 1, 'v': None}]
    with Database(f'parquet://{tmp_path / "parquet"}') as db:
        table = db.table('records', pk='id', columns={'id': 'float'})
        table.write({'id': float('nan')})
        assert math.isnan(table.query().one()['id'])

"""整批建表、适配后路由与跨引擎数值精度。"""

import sqlite3
from pathlib import Path

import pytest

from iosql import Case, Database, Partition, Segment
from iosql.exception import BadArgument, MigrationVerificationError


@pytest.mark.parametrize('layout', [
    {'partition': Partition.range('ts', every=10)}, {'segment': Segment.rows(max_rows=1)},
])
@pytest.mark.parametrize('declared_key', [True, False])
def test_first_batch_preserves_codes_and_returns(tmp_path, layout, declared_key):
    uri = f'sqlite://{tmp_path / "sqlite"}'
    target = f'parquet://{tmp_path / "parquet"}'
    rows = [{'ts': 1, 'code': 42, 'ret': 0}, {'ts': 11, 'CODE': '000001', 'ret': 0.025}]
    expected = [{'ts': 1, 'code': '42', 'ret': 0.0}, {'ts': 11, 'code': '000001', 'ret': 0.025}]
    with Database(uri) as db:
        table = db.table('t', pk=['ts'], columns={'ts': 'integer'} if declared_key else {}, **layout)
        table.write(rows)
        assert table.spec().columns == {'ts': 'integer', 'code': 'text', 'ret': 'float'}
        assert table.select(order_by='ts') == expected
        assert 'CODE' in rows[1]
        table.migrate_to(target, verify='row-count', batch_size=1)
    with Database(target) as db:
        assert db.table('t').select(order_by='ts') == expected


@pytest.mark.parametrize('options', [{'column_order': ['ts', 'ma']}, {'unique': {'ma': True}}])
@pytest.mark.parametrize('sample', [None, 1])
def test_first_batch_includes_late_sparse_columns(tmp_path, options, sample):
    with Database(f'sqlite://{tmp_path / "db"}') as db:
        table = db.table('t', pk=['ts'], partition=Partition.range('ts', every=10))
        table.write([{'ts': 1}, {'ts': 11, 'ma': 2.5}], n_suggest_check=sample, **options)
        assert table.select(order_by='ts') == [{'ts': 1, 'ma': None}, {'ts': 11, 'ma': 2.5}]
        assert table.spec().columns['ma'] == 'float'
        if options.get('unique'):
            with pytest.raises(sqlite3.IntegrityError):
                table.write([{'ts': 2, 'ma': 7}, {'ts': 3, 'ma': 7}])


def test_invalid_first_batch_does_not_create_part_files(tmp_path):
    with Database(f'sqlite://{tmp_path / "db"}') as db:
        table = db.table('t', pk=['ts'], partition=Partition.range('ts', every=10))
        with pytest.raises(BadArgument, match='未知列'):
            table.write([{'ts': 1}, {'ts': 11, 'v': 1}], column_order=['missing'])
        assert not table.table_parts()
        assert not table.get_table_meta()
        assert not Path(table._get_part_dbfile(0)).exists()


def test_sparse_inference_visits_present_fields_only(tmp_path):
    class Row(dict):
        misses = 0

        def get(self, field, default=None):
            if field not in self:
                Row.misses += 1
            return super().get(field, default)

    rows = [Row(ts=i, **{f'f{i % 50}': i}) for i in range(1000)]
    rows[-1]['f49'] = 2**53 + 1
    rows[49]['f49'] = 0.025
    with Database(f'sqlite://{tmp_path / "db"}') as db:
        table = db.table('t', pk=['ts'])
        kwargs = {}
        table._prepare_sqlite_rows(rows, ['ts'], table.spec(), None, kwargs)
        assert Row.misses == 0
        assert kwargs['column_type']['f49'] == 'integer'


@pytest.mark.parametrize('fallback', [True, False])
@pytest.mark.parametrize('verify', [None, 'row-count'])
def test_migration_refuses_fractional_bigint_and_discards_stage(tmp_path, monkeypatch, fallback, verify):
    target = f'parquet://{tmp_path / "target"}'
    with Database(target) as db:
        db.table('keep', pk=['id']).write({'id': 10})
    with Database(f'sqlite://{tmp_path / "db"}') as db:
        table = db.table('t', pk=['id'])
        rows = [{'id': 1, 'v': 2**53 + 1}, {'id': 2, 'v': 0.025}]
        table.write(rows)
        if fallback:
            monkeypatch.setattr(table, 'iter_batches', table.iter_batches)
        with pytest.raises(MigrationVerificationError, match='v.*BIGINT') as error:
            table.migrate_to(target, verify=verify, batch_size=1)
        assert error.value.batch == 2
        assert error.value.stage == 'copying'
        assert not error.value.partial_result.published
        assert table.select(order_by='id') == rows
    with Database(target) as db:
        assert db.table('keep').select() == [{'id': 10}]
        assert 't' not in db.table_names()


def test_migration_refuses_inexact_double_from_numeric_affinity(tmp_path):
    with Database(f'sqlite://{tmp_path / "db"}') as db:
        table = db.table('t', pk=['id'], columns={'id': 'integer', 'v': 'numeric'})
        table.write({'id': 1, 'v': 2**53 + 1})
        with pytest.raises(MigrationVerificationError, match='v.*DOUBLE'):
            db.migrate_to(f'parquet://{tmp_path / "target"}')


@pytest.mark.parametrize('registered', [True, False])
@pytest.mark.parametrize('binding', [int, str])
def test_adapted_partition_address_matches_insert(tmp_path, monkeypatch, registered, binding):
    class Stamp(int):
        def __conform__(self, protocol):
            return binding(int(self) * 1000)

    factor = 2000 if registered else 1000
    if registered:
        monkeypatch.setitem(sqlite3.adapters, (Stamp, sqlite3.PrepareProtocol), lambda stamp: binding(int(stamp) * factor))
    with Database(f'sqlite://{tmp_path / "db"}') as db:
        table = db.table('t', pk=['ts'], partition=Partition.range('ts', every=10))
        rows = [{'ts': Stamp(1)}]
        assert table.spec().parts_for(rows) == [factor]
        assert table.write(rows).partitions_touched == [factor]
        assert table.spec().parts_for(rows) == [factor]
        assert table.select(where=Case('ts', '=', factor)) == [{'ts': factor}]
        assert table.validate(deep=True).ok


@pytest.mark.parametrize('binding', [int, str])
def test_adapted_integer_precision_checked_before_creating_table(tmp_path, binding):
    class Key(int):
        def __conform__(self, protocol):
            return binding(2**53 + int(self))

    with Database(f'sqlite://{tmp_path / "db"}') as db:
        table = db.table('t', pk=['id'], partition=Partition.range('id', every=1))
        rows = [{'id': Key(1)}, {'id': 0.5}]
        for operation in (table.spec().parts_for, table.write):
            with pytest.raises(BadArgument, match='整数精度'):
                operation(rows)
        assert not table.table_parts()


def test_integer_adapter_cannot_overflow_inferred_integer(tmp_path):
    class Key(int):
        def __conform__(self, protocol):
            return str(2**63 + int(self))

    with Database(f'sqlite://{tmp_path / "db"}') as db:
        table = db.table('t', pk=['id'])
        with pytest.raises(OverflowError, match='INTEGER'):
            table.write({'id': Key(1)})
        assert table.get_table_meta() is None
        db.table('codes', pk=['id'], columns={'id': 'text'}).write({'id': Key(1)})
        assert db.table('codes').select() == [{'id': str(2**63 + 1)}]

"""目录表的锁内契约、物理文件、统计和历史路由回归。"""

import os
import sqlite3
from contextlib import closing, contextmanager

import pytest

from iosql import Case, Database, Partition, Segment, TimeColumn
from iosql.exception import BadArgument, SchemaConflict, TableSpecConflict, UnsafeOperation


@pytest.fixture
def uri(tmp_path):
    return f'sqlite://{tmp_path / "db"}'


def before_lock(monkeypatch, table, write):
    """确定性模拟另一实例抢先取得写锁并完成写入。"""
    original = table._mutation_lock

    @contextmanager
    def lock():
        monkeypatch.setattr(table, '_mutation_lock', original)
        write()
        with original():
            yield

    monkeypatch.setattr(table, '_mutation_lock', lock)


def test_compact_reads_schema_and_partitions_under_lock(uri, monkeypatch):
    with Database(uri) as db, Database(uri) as other:
        table = db.table('t', pk=['id'], partition=Partition.range('id', every=10),
                         segment=Segment.rows(max_rows=2))
        table.write({'id': 1})
        rows = [{'id': 2, 'v': 42}, {'id': 11, 'v': 17}]
        before_lock(monkeypatch, table, lambda: other.table('t').write(rows))
        assert table.compact().rows_written == 3
        assert table.select(order_by='id') == [{'id': 1, 'v': None}, *rows]
        assert table.validate(deep=True).ok


def test_append_skips_unpublished_compaction_files(uri, monkeypatch):
    with Database(uri) as db:
        table = db.table('t', pk=['id'], segment=Segment.rows(max_rows=2))
        table.write([{'id': 1}, {'id': 2}])

        def fail(*args):
            raise RuntimeError('发布失败')

        monkeypatch.setattr(table, '_publish_compact_generation', fail)
        with pytest.raises(RuntimeError, match='发布失败'):
            table.compact(target_rows=1)
        table.write({'id': 3})
        assert table.select(order_by='id') == [{'id': i} for i in (1, 2, 3)]
        assert [segment['row_count'] for segment in table.segments()] == [2, 1]


@pytest.mark.parametrize('segmented', [True, False])
def test_first_writer_fixes_layout(uri, monkeypatch, segmented):
    with Database(uri) as db, Database(uri) as other:
        layout = Segment.rows(max_rows=2)
        first = db.table('t', pk=['id'], segment=layout if segmented else None)
        waiting = other.table('t', pk=['id'], segment=None if segmented else layout)
        before_lock(monkeypatch, waiting, lambda: first.write({'id': 1}))
        with pytest.raises(TableSpecConflict, match='Segment'):
            waiting.write({'id': 2})
        assert first.select() == [{'id': 1}]
        assert bool(first.spec().segment) == segmented


@pytest.mark.parametrize('delayed', [True, False])
def test_stale_declaration_cannot_replace_persisted_type(uri, monkeypatch, delayed):
    with Database(uri) as db, Database(uri) as other:
        waiting = db.table('t', pk=['id'], columns={'v': 'text'})
        first = other.table('t', pk=['id'], columns={'v': 'integer'})
        if delayed:
            before_lock(monkeypatch, waiting, lambda: first.write({'id': 1, 'v': 1}))
        else:
            first.write({'id': 1, 'v': 1})
        with pytest.raises(SchemaConflict):
            waiting.write({'id': 2, 'v': 'bad'})
        assert first.select() == [{'id': 1, 'v': 1}]


@pytest.mark.parametrize('alias', ['rowid', 'OID', '_RowID_', 'ID'])
def test_write_rejects_second_primary_key_name(uri, alias):
    with Database(uri) as db:
        table = db.table('t', pk=['id'], partition=Partition.range('id', every=10))
        table.write({'id': 1})
        with pytest.raises(BadArgument):
            table.write({'id': 2, alias: 1}, mode='replace')
        assert table.select() == [{'id': 1}]


def test_declared_rowid_and_ascii_case_mapping(uri):
    with Database(uri) as db:
        table = db.table('t', pk=['id'], columns={'rowid': 'integer', 'v': 'integer'},
                         segment=Segment.rows(max_rows=10))
        table.write({'id': 1, 'rowid': 3, 'v': 1})
        row = {'id': 2, 'rowid': 4, 'V': 2}
        table.write(row)
        assert 'V' in row
        assert table.select(where=Case('v', '=', 2)) == [{'id': 2, 'rowid': 4, 'v': 2}]
        assert table.validate(deep=True).ok


@pytest.mark.parametrize('mode', ['replace', 'ignore', 'upsert_all'])
@pytest.mark.parametrize('partitioned', [True, False])
def test_all_inferred_real_keys_checked_before_dedup(uri, mode, partitioned):
    with Database(uri) as db:
        options = {'partition': Partition.range('p', every=10)} if partitioned else {}
        if mode == 'ignore':
            options['segment'] = Segment.rows(max_rows=2)
        pk = ['p', 'id'] if partitioned else ['id']
        table = db.table('t', pk=pk, **options)
        rows = [{'id': v, **({'p': 0} if partitioned else {})} for v in (2**53, 2**53 + 1, 3.5)]
        with pytest.raises(BadArgument, match='整数精度'):
            if mode == 'upsert_all':
                table.upsert_all(rows, pk=pk)
            else:
                table.write(rows, mode=mode)
        assert table.get_table_meta() is None


@pytest.mark.parametrize('segmented', [True, False])
@pytest.mark.parametrize('missing', ['file', 'data'])
def test_damaged_partition_cannot_be_counted_or_recreated(uri, segmented, missing):
    with Database(uri) as db:
        table = db.table('t', pk=['id'], partition=Partition.range('id', every=10),
                         segment=Segment.rows(max_rows=3) if segmented else None)
        table.write([{'id': 1}, {'id': 11}])
        path = table._physical_part_refs(lightweight=True)[0].path
    if missing == 'file':
        os.rename(path, path + '.backup')
    else:
        with closing(sqlite3.connect(path)) as conn:
            conn.execute('DROP TABLE data')
    with Database(uri) as db:
        table = db.table('t')
        with pytest.raises(UnsafeOperation):
            table.count_rows()
        with pytest.raises(UnsafeOperation):
            table.write({'id': 2})
        assert os.path.exists(path) == (missing == 'data')


@pytest.mark.parametrize('field, value', [('k', 'ok'), ('id', '[[k]]')])
def test_missing_predicate_column_does_not_delete_rows(uri, field, value):
    with Database(uri) as db:
        table = db.table('t', pk=['id'])
        table.write([{'id': 1, 'k': 'ok'}, {'id': 2, 'k': 'not ok'}])
        path = table._get_part_dbfile(None)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute('ALTER TABLE data RENAME COLUMN k TO other')
    with Database(uri) as db:
        table = db.table('t')
        with pytest.raises(SchemaConflict, match='data.k'):
            table.delete(Case(field, '!=', value))
        assert table.count_rows() == 2


@pytest.mark.parametrize('alter', [True, False])
@pytest.mark.parametrize('inline', [True, False])
def test_segment_stats_include_defaults(uri, alter, inline):
    with Database(uri) as db:
        table = db.table('t', pk=['id'], segment=Segment.rows(max_rows=5))
        options = {} if inline else {'default': {'v': 7}}
        columns = {'id': 'integer', 'v': 'integer DEFAULT 7' if inline else 'integer'}
        if alter:
            table.write({'id': 1})
            table.create_table(columns, pk=['id'], alter=True, **options)
            table.write({'id': 2, 'v': 3})
        else:
            table.write([{'id': 1}, {'id': 2, 'v': 3}], column_type=columns, **options)
        case = Case('v', '=', 7)
        assert table.select(where=case) == [{'id': 1, 'v': 7}]
        assert table.validate(deep=True).ok
        assert table.delete(case) == 1


def test_delete_refresh_handles_blob_bounds(uri):
    with Database(uri) as db:
        table = db.table('t', pk=['id'], segment=Segment.rows(max_rows=5))
        table.write([{'id': 1, 'v': b'a'}, {'id': 2, 'v': b'b'}])
        assert table.delete(Case('id', '=', 1)) == 1
        assert table.segments()[0]['row_count'] == 1
        assert table.validate(deep=True).ok


def test_segment_time_normalization_and_physical_fallback(uri):
    np = pytest.importorskip('numpy')
    with Database(uri) as db:
        table = db.table('t', pk=['id'], time='ts', columns={'ts': 'integer'},
                         segment=Segment.rows(max_rows=5))
        table.write({'id': 1, 'ts': np.int64(17)})
        assert table.segments()[0]['time_min'] == 17
        table.write({'id': 2, 'ts': np.int64(19)})
        assert table.segments()[0]['time_max'] == 19
        assert table.validate(deep=True).ok


def test_latest_rank_alias_respects_sqlite_case(uri):
    with Database(uri) as db:
        table = db.table('t', pk=['ts'], time='ts', symbol_column='s')
        row = {'ts': 1, 's': 'A', '__IOSQL_LATEST_RANK': 0}
        table.write(row)
        assert table.latest().to_list() == [row]


@pytest.mark.parametrize('every, key', [('1hour', '1969123123'), ('1min', '196912312359')])
def test_pre_epoch_calendar_new_and_legacy_buckets(uri, every, key):
    with Database(uri) as db:
        table = db.timeseries('t', time=TimeColumn('ts', unit='ms', timezone='UTC'),
                              pk=['ts'], columns={'ts': 'integer'}, symbol_column=None,
                              partition=Partition.calendar('ts', every=every, timezone='UTC'))
        assert table.write({'ts': -1}).partitions_touched == [key]
        assert table.select(where=Case('ts', '=', -1)) == [{'ts': -1}]
        assert table.query(start=-1, end=-1).to_list() == [{'ts': -1}]
        table.write({'ts': 0})
        meta = table.get_table_meta()
        meta['sqlite_partition_routing'] = 1
        table._overwrite_table_meta(meta)
        paths = [ref.path for ref in table._physical_part_refs(lightweight=True)]
    # 旧版按向零截断把 -1 毫秒写在 0 所在桶，范围元数据仍从 0 开始。
    with closing(sqlite3.connect(paths[0])) as conn, conn:
        conn.execute('DELETE FROM data')
    with closing(sqlite3.connect(paths[1])) as conn, conn:
        conn.execute('UPDATE data SET ts=-1')
    with Database(uri) as db:
        table = db.table('t')
        assert table.select(where=Case('ts', '=', -1)) == [{'ts': -1}]
        assert table.query(start=-1, end=-1).to_list() == [{'ts': -1}]
        with pytest.raises(TableSpecConflict, match='repartition_to'):
            table.write({'ts': -1}, mode='replace')


def test_segment_time_after_null_and_storage_conversion(uri):
    with Database(uri) as db:
        table = db.table('t', pk=['id'], time='ts', columns={'ts': 'INTEGER CHECK(ts>0)'},
                         segment=Segment.rows(max_rows=5))
        table.write({'id': 1, 'ts': None})
        table.write({'id': 2, 'ts': '1234'})
    with Database(uri) as db:
        table = db.table('t')
        assert table.segments()[0]['time_min'] == 1234
        assert table.validate(deep=True).ok


def test_first_write_checks_all_partitions_before_creating_any(uri):
    with Database(uri) as db:
        table = db.table('t', pk=['part', 'id'], partition=Partition.range('part', every=10))
        rows = [{'part': 1, 'id': 3.5}, {'part': 11, 'id': 2**53 + 1}]
        with pytest.raises(BadArgument, match='整数精度'):
            table.write(rows, mode='replace')
        assert table.table_parts() == []


def test_rowid_cannot_be_declared_over_existing_integer_pk(uri):
    with Database(uri) as db:
        table = db.table('t', pk=['id'])
        table.write({'id': 1})
        with pytest.raises(BadArgument):
            table.write({'id': 2, 'OID': 1}, mode='replace', column_type={'OID': 'integer'})
        assert table.select() == [{'id': 1}]


@pytest.mark.parametrize('legacy', ['default', 'case'])
def test_old_incomplete_segment_stats_do_not_hide_rows(uri, legacy):
    with Database(uri) as db:
        table = db.table('t', pk=['id'], segment=Segment.rows(max_rows=10))
        table.write([{'id': 1, 'v': 3}, {'id': 2, 'v': 7}],
                    **({'default': {'v': 7}} if legacy == 'default' else {}))
        segment = table._segment_infos()[0]
        segment.stats['v'] = {'min': 3, 'max': 3}
        if legacy == 'case':
            segment.stats['V'] = {'min': 7, 'max': 7}
        table._upsert_segment_info(segment)
    with Database(uri) as db:
        table = db.table('t')
        case = Case('v', '=', 7)
        assert table.select(where=case) == [{'id': 2, 'v': 7}]
        assert table.delete(case) == 1
        assert table.validate(deep=True).ok


@pytest.mark.parametrize('layout', [
    {}, {'segment': Segment.rows(max_rows=1)}, {'partition': Partition.range('part', every=10)},
])
@pytest.mark.parametrize('other', [None, 3.5])
@pytest.mark.parametrize('reverse', [False, True])
def test_key_inference_preserves_non_key_integer(uri, layout, other, reverse):
    with Database(uri) as db:
        table = db.table('t', pk=['part', 'id'], **layout)
        rows = [{'part': 0, 'id': 1, 'v': 2**53 + 1}, {'part': 10, 'id': 2, 'v': other}]
        table.write(rows[::-1] if reverse else rows)
        assert table.select(order_by='id') == rows
        assert table.select(where=Case('v', '=', 2**53 + 1)) == [rows[0]]
        assert table.validate(deep=True).ok


@pytest.mark.parametrize('mode', ['replace', 'ignore', 'upsert'])
def test_int_enum_cannot_escape_key_precision_check(uri, mode):
    from enum import IntEnum

    class Key(IntEnum):
        A = 2**53
        B = 2**53 + 1

    with Database(uri) as db:
        table = db.table('t', pk=['id'])
        with pytest.raises(BadArgument, match='整数精度'):
            table.write([{'id': Key.A}, {'id': Key.B}, {'id': 3.5}], mode=mode)
        assert table.get_table_meta() is None


def test_strict_upsert_validates_original_field_names(uri):
    with Database(uri) as db:
        table = db.table('t', pk=['id'], schema_policy='strict',
                         columns={'id': 'integer', 'v': 'integer'})
        table.write({'id': 1, 'v': 1})
        with pytest.raises(SchemaConflict):
            table.upsert_all([{'id': 1, 'V': 2}], pk=['id'])
        assert table.select() == [{'id': 1, 'v': 1}]


def test_late_strict_contract_checked_under_lock(uri, monkeypatch):
    with Database(uri) as db, Database(uri) as other:
        waiting = db['t']
        first = other.table('t', pk=['id'], schema_policy='strict', columns={'id': 'integer'},
                            partition=Partition.range('id', every=10))
        before_lock(monkeypatch, waiting, lambda: first.write({'id': 1}))
        with pytest.raises(SchemaConflict):
            waiting.insert_all([{'id': 11, 'extra': 1}], pk=['id'])
        assert first.select() == [{'id': 1}]


@pytest.mark.parametrize('operation', ['replace', 'delete', 'select'])
@pytest.mark.parametrize('alias', ['rowid', 'Oid', '_ROWID_'])
def test_lost_business_alias_never_resolves_to_hidden_key(uri, alias, operation):
    with Database(uri) as db:
        table = db.table('t', pk=['id'], columns={'id': 'integer', alias: 'integer'})
        table.write([{'id': 1, alias: 7}, {'id': 2, alias: 7}])
        path = table._get_part_dbfile(None)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(f'ALTER TABLE data RENAME COLUMN "{alias}" TO other')
    with Database(uri) as db:
        table = db.table('t')
        assert any(issue.code == 'missing_alias_column' for issue in table.validate(deep=True).errors)
        with pytest.raises(SchemaConflict):
            if operation == 'replace':
                table.write({'id': 3, alias: 1}, mode='replace')
            elif operation == 'delete':
                table.delete(Case(alias, '!=', 7))
            else:
                table.select(where=Case(alias, '=', 7))
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute('SELECT id, other FROM data ORDER BY id').fetchall() == [(1, 7), (2, 7)]


def test_unverified_configured_stats_cannot_prune_on_read_or_append(uri):
    with Database(uri) as db:
        table = db.table('t', pk=['id'], segment=Segment.rows(max_rows=10, stats_columns=['v']))
        table.write([{'id': 1, 'v': 1}, {'id': 2, 'v': 2}])
        table.table_meta_db['_iosql_segments'].execute_params(
            'UPDATE _iosql_segments SET stats_json=?', ['{"v":{"min":1,"max":1}}'], commit=True)
    with Database(uri) as db:
        table = db.table('t')
        case = Case('v', '=', 2)
        assert table.select(where=case) == [{'id': 2, 'v': 2}]
        table.write({'id': 3, 'v': 1})
        assert table.delete(case) == 1
        assert table.validate(deep=True).ok


def test_unsafe_boundary_affinity_rejected_before_mutation(uri):
    with Database(uri) as db:
        table = db.table('t', pk=['id'], time='ts', columns={'ts': 'integer'},
                         segment=Segment.rows(max_rows=5))
        table.write({'id': 1, 'ts': None})
        meta = table.table_meta_db['_iosql_segments']
        meta.execute('ALTER TABLE _iosql_segments RENAME COLUMN time_min TO old_min', commit=True)
        meta.execute('ALTER TABLE _iosql_segments ADD COLUMN time_min TEXT', commit=True)
        with pytest.raises(SchemaConflict, match='time_min'):
            table.write({'id': 2, 'ts': 19})
        assert table.select() == [{'id': 1, 'ts': None}]


def test_wide_default_stats_append_and_delete(uri):
    columns = {f'v{i}': 'integer' for i in range(1001)}
    with Database(uri) as db:
        table = db.table('t', pk=['id'], columns=columns, segment=Segment.rows(max_rows=5))
        table.write({'id': 1, **dict.fromkeys(columns, 1)}, default=dict.fromkeys(columns, 7))
        table.write({'id': 2})
        assert table.segments()[0]['row_count'] == table.count_rows() == 2
        assert table.select(fields=['id'], where=Case('v1000', '=', 7)) == [{'id': 2}]
        assert table.delete(Case('id', '=', 1)) == 1
        assert table.segments()[0]['row_count'] == 1
        assert table.validate(deep=True).ok


@pytest.mark.parametrize('every,wrong', [('1hour', '1970010100'), ('1min', '197001010000')])
def test_parquet_misrouted_calendar_fails_before_replace(tmp_path, monkeypatch, every, wrong):
    pytest.importorskip('duckdb')
    uri = f'parquet://{tmp_path / "store"}'
    partition = Partition.calendar('ts', every=every, timezone='UTC')
    with Database(uri) as db:
        table = db.timeseries('t', time=TimeColumn('ts', unit='ms', timezone='UTC'),
                              pk=['ts'], columns={'ts': 'integer'}, symbol_column=None,
                              partition=partition)
        with monkeypatch.context() as patch:
            patch.setattr(type(partition), 'get_key', lambda self, row: wrong)
            table.write({'ts': -1})
        meta = table.get_table_meta()
        meta.pop('parquet_partition_routing', None)
        table._overwrite_table_meta(meta)
    with Database(uri) as db:
        table = db.table('t')
        with pytest.raises(TableSpecConflict, match='repartition_to'):
            table.write({'ts': -1}, mode='replace')
        assert table.table_parts() == [wrong]
        assert table.select(where=Case('ts', '=', -1)) == [{'ts': -1}]


def test_failed_default_query_disables_pruning_after_commit(uri, monkeypatch):
    from iosql.utils.mysqlite.table import Table as PhysicalTable

    with Database(uri) as db:
        table = db.table('t', pk=['id'], columns={'v': 'integer'}, segment=Segment.rows(max_rows=5))
        table.write({'id': 1, 'v': 1}, default={'v': 7})
        query = PhysicalTable.query

        def fail_minimum(self, sql, *args, **kwargs):
            if self.table_name == 'data' and 'MIN(' in sql:
                raise sqlite3.OperationalError('模拟统计失败')
            return query(self, sql, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(PhysicalTable, 'query', fail_minimum)
            table.write({'id': 2})
    with Database(uri) as db:
        table = db.table('t')
        segment, = table.segments()
        assert segment['row_count'] == table.count_rows() == 2
        assert segment['stats']['v']['complete'] is False
        assert table.select(where=Case('v', '=', 7)) == [{'id': 2, 'v': 7}]
        assert table.delete(Case('v', '=', 7)) == 1
        assert table.validate(deep=True).ok


def test_parquet_verified_calendar_allows_replace(tmp_path):
    pytest.importorskip('duckdb')
    uri = f'parquet://{tmp_path / "valid"}'
    with Database(uri) as db:
        table = db.timeseries('t', time=TimeColumn('ts', unit='ms', timezone='UTC'),
                              pk=['ts'], columns={'ts': 'integer', 'v': 'text'}, symbol_column=None,
                              partition=Partition.calendar('ts', every='1hour', timezone='UTC'))
        table.write({'ts': -1, 'v': 'old'})
        assert table.table_parts() == ['1969123123']
    with Database(uri) as db:
        table = db.table('t')
        table.write({'ts': -1, 'v': 'new'}, mode='replace')
        assert table.select() == [{'ts': -1, 'v': 'new'}]
        assert table.validate(deep=True).ok


def test_non_key_partition_prediction_keeps_exact_integer(uri):
    with Database(uri) as db:
        table = db.table('t', pk=['id'], partition=Partition.range('v', every=1))
        rows = [{'id': 1, 'v': 3.5}, {'id': 2, 'v': 2**53 + 1}]
        expected = [3, 2**53 + 1]
        assert table.spec().parts_for(rows) == expected
        assert table.write(rows).partitions_touched == expected
        assert table.spec().parts_for(rows) == expected
        assert table.select(where=Case('v', '=', 2**53 + 1)) == [rows[1]]

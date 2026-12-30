"""限量查询按需核对 SQLite 业务别名，旧清单的窄窗口不占用全部候选连接。"""

import sqlite3
from contextlib import closing
from unittest.mock import patch

import pytest

from iosql import Case, Database, Partition, Segment, TimeColumn
from iosql.exception import BadArgument, SchemaConflict, UnsafeOperation
from iosql.utils.mysqlite.connection_pool import _PROCESS_CONNECTION_BUDGET


@pytest.mark.parametrize('stream', [False, True])
def test_alias_limit_only_visits_first_file(tmp_path, stream):
    with Database(f'sqlite://{tmp_path / "store"}', max_open_partitions=2) as db:
        table = db.table('t', pk='ts', columns={'ts': 'integer', 'OID': 'text', 'v': 'float'},
                         partition=Partition.range('ts', 1))
        table.write([{'ts': i, 'OID': str(i), 'v': i * 0.5} for i in range(8)])
        with patch.object(table, '_part_db', wraps=table._part_db) as pooled, \
                patch.object(table, '_open_part_read_conn', wraps=table._open_part_read_conn) as raw:
            query = table.query(columns=['ts', 'v'], limit=1, order_by=None)
            rows = list(query.iter_rows()) if stream else query.to_list()
            assert rows == [{'ts': 0, 'v': 0.0}]
            assert pooled.call_count + raw.call_count == 1


def test_alias_guard_on_each_read_and_preflight_all_before_delete(tmp_path):
    uri = f'sqlite://{tmp_path / "store"}'
    with Database(uri) as db:
        table = db.table('t', pk='ts', time='ts', columns={'ts': 'integer', '_ROWID_': 'integer'},
                         partition=Partition.range('ts', 1))
        table.write([{'ts': i, '_ROWID_': 7} for i in range(2)])
        path = table._get_part_dbfile(1)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute('ALTER TABLE data RENAME COLUMN _ROWID_ TO other')

    with Database(uri, max_process_connections=1) as db:
        table = db.table('t')
        assert table.select(['_ROWID_'], limit=1) == [{'_ROWID_': 7}]
        predicate = Case('_ROWID_', '=', 7)
        for order in (None, 'ts'):
            with pytest.raises(SchemaConflict, match='rowid'):
                list(table.iter_select(['ts'], where=predicate, order_by=order))
            with pytest.raises(SchemaConflict, match='rowid'):
                table.select(['ts'], where=predicate, order_by=order, limit=2)
        with pytest.raises(SchemaConflict, match='rowid'):
            table.aggregate_by_bucket('ts', ['_ROWID_'], 2)
        with pytest.raises(SchemaConflict, match='rowid'):
            table.latest(by=['_ROWID_']).to_list()
        with pytest.raises(SchemaConflict, match='rowid'):
            table.delete(predicate)
        assert table.count_rows() == 2


def _legacy_table(uri, engine):
    start = 1735689600000
    opts = ({'segment': Segment.rows(max_rows=1)} if engine == 'sqlite' else
            {'partition': Partition.calendar('ts', every='1hour', timezone='UTC')})
    with Database(uri) as db:
        table = db.timeseries('t', time=TimeColumn('ts', unit='ms', timezone='UTC'),
                              pk=['ts'], columns={'ts': 'integer', 'v': 'text'}, symbol_column=None,
                              **opts)
        table.write([{'ts': start + i * 3600000, 'v': str(i)} for i in range(5)])
        if engine == 'sqlite':
            table.table_meta_db['_iosql_segments'].execute_params(
                'UPDATE _iosql_segments SET stats_json=?',
                ['{"ts":{"min":1,"max":1}}'], commit=True)
        else:
            meta = table.get_table_meta()
            meta.pop('parquet_partition_routing', None)
            table._overwrite_table_meta(meta)
    return start


@pytest.mark.parametrize('engine', ['sqlite', 'parquet'])
@pytest.mark.parametrize('budget', ['max_process_connections', 'max_ordered_read_connections'])
def test_legacy_window_only_reserves_matching_streams(tmp_path, engine, budget):
    uri = f'{engine}://{tmp_path / "store"}'
    start = _legacy_table(uri, engine)
    with Database(uri, **{budget: 2}) as db:
        table = db.table('t')
        assert len(table._physical_part_refs(lightweight=True)) == 5
        assert list(table.query(start=start, end=start + 999, order_by='ts',
                                columns=['v']).iter_batches(batch_size=1)) == [[{'v': '0'}]]
        condition = Case('ts', '=', start) + Case('ts', '=', start + 4 * 3600000)
        stream = table.iter_select(['v'], where=condition, order_by='ts desc', batch_size=1)
        with closing(stream):
            assert next(stream) == {'v': '4'}
        assert list(table.iter_select(['v'], where=condition, order_by='ts desc')) == [
            {'v': '4'}, {'v': '0'}]
        assert list(table.iter_select(where=Case('ts', '<', 1), order_by='ts')) == []
        with pytest.raises(BadArgument, match=budget):
            list(table.iter_select(where=Case('ts', '>=', start), order_by='ts'))
        assert not _PROCESS_CONNECTION_BUDGET._external_reservations


def test_legacy_probe_releases_budget_on_error(tmp_path, monkeypatch):
    uri = f'sqlite://{tmp_path / "store"}'
    start = _legacy_table(uri, 'sqlite')
    with Database(uri, max_process_connections=1) as db:
        table = db.table('t')
        assert list(table.query(start=start, end=start, order_by='ts').iter_rows()) == [
            {'ts': start, 'v': '0'}]
        # 探测只投影常量。首次读取之后到期时，立即停止且不占用预算。
        original = table._part_ordered_rows
        with monkeypatch.context() as ctx:
            def probe(path, query, size, deadline):
                assert query.sql.startswith('SELECT 1 ') and query.sql.endswith('LIMIT 1')
                yield from original(path, query, size, deadline)
                ctx.setattr('time.monotonic', lambda: deadline + 1)

            ctx.setattr(table, '_part_ordered_rows', probe)
            with pytest.raises(TimeoutError):
                list(table.iter_select(where=Case('ts', '=', start), order_by='ts', timeout_ms=5000))
        assert not _PROCESS_CONNECTION_BUDGET._external_reservations
        victim = table._physical_part_refs(lightweight=True)[-1]
        with closing(sqlite3.connect(victim.path)) as conn:
            conn.execute('DROP TABLE data')
        with pytest.raises(UnsafeOperation):
            list(table.query(start=start, end=start, order_by='ts').iter_rows())
        assert not _PROCESS_CONNECTION_BUDGET._external_reservations

"""分段清单的可裁剪字段、旧交易日边界及 SQLite 参数适配。"""

import pytest

from iosql import Case, Database, Partition, Segment


@pytest.mark.parametrize('backend', ['sqlite', 'parquet'])
def test_delete_then_append_respects_configured_stats(tmp_path, backend):
    uri = f'{backend}://{tmp_path / "db"}'
    with Database(uri) as db:
        table = db.table('ticks', pk=['id'], segment=Segment.rows(max_rows=10, stats_columns=['id']),
                         columns={'id': 'integer', 'v': 'integer'})
        options = {'default': {'v': 7}} if backend == 'sqlite' else {}
        table.write([{'id': 1, 'v': 1}, {'id': 2, 'v': 2}], **options)
        assert table.delete(Case('id', '=', 1)) == 1
        assert set(table.segments()[0]['stats']) == {'id'}
        table.write({'id': 3, 'v': 3})
    with Database(uri) as db:
        table = db.table('ticks')
        case = Case('v', '=', 3)
        assert table.select(where=case) == [{'id': 3, 'v': 3}]
        assert table.validate(deep=True).ok
        assert table.delete(case) == 1
        assert table.select() == [{'id': 2, 'v': 2}]


def test_previous_unmaintained_stats_cannot_exclude_rows(tmp_path):
    uri = f'sqlite://{tmp_path / "db"}'
    with Database(uri) as db:
        table = db.table('ticks', pk=['id'], segment=Segment.rows(max_rows=10, stats_columns=[]))
        table.write([{'id': 2, 'v': 2}, {'id': 3, 'v': 3}], default={'v': 7})
        # 模拟此前删除后错误保留的范围，第三行已写入但未合并范围。
        info, = table._segment_infos()
        info.stats['v'] = {'min': 2, 'max': 2, 'complete': True}
        table._upsert_segment_info(info)
    with Database(uri) as db:
        table = db.table('ticks')
        case = Case('v', '=', 3)
        assert table.select(where=case) == [{'id': 3, 'v': 3}]
        table.write({'id': 4, 'v': 4})
        assert table.segments()[0]['stats'] == {}
        assert table.delete(case) == 1
        assert table.validate(deep=True).ok


@pytest.mark.parametrize('backend', ['sqlite', 'parquet'])
def test_rebinding_order_key_does_not_revive_stale_ranges(tmp_path, backend):
    uri = f'{backend}://{tmp_path / "db"}'
    layout = Segment.rows(max_rows=3, stats_columns=['id'])
    with Database(uri) as db:
        table = db.table('ticks', pk=['id'], segment=layout)
        table.write([{'id': i, 'v': i} for i in range(1, 6)])
        for info in table._segment_infos():
            info.stats['v'] = {'min': 1, 'max': 1, 'complete': True}
            table._upsert_segment_info(info)
    with Database(uri) as db:
        table = db.table('ticks', pk=['id'], segment=layout, order_key='v')
        assert table.select(where=Case('v', '=', 5)) == [{'id': 5, 'v': 5}]
        table.write([{'id': 6, 'v': 1}, {'id': 7, 'v': 1}])
        # 旧活跃段回读一次，转为可安全裁剪。更新绑定也不能影响旧封存段。
        assert table.segments()[1]['stats']['v'] == {'min': 1, 'max': 5}
    with Database(uri) as db:
        table = db.table('ticks')
        assert table.select(where=Case('v', 'in', [2, 5]), order_by='id') == [
            {'id': 2, 'v': 2}, {'id': 5, 'v': 5},
        ]


@pytest.mark.parametrize('stale', ['session', 'stats'])
def test_disagreeing_session_limits_cannot_exclude_rows(tmp_path, stale):
    uri = f'sqlite://{tmp_path / "db"}'
    layout = Segment.rows(max_rows=3, stats_columns=['a', 'b'])
    with Database(uri) as db:
        table = db.table('ticks', pk=['id'], segment=layout, session_column='b')
        table.write({'id': 1, 'a': 'A', 'b': 'B'})
        info, = table._segment_infos()
        if stale == 'session':
            info.session_min = info.session_max = 'A'
        else:
            info.stats['b'].update(min='A', max='A')
        table._upsert_segment_info(info)
    with Database(uri) as db:
        table = db.table('ticks')
        assert table.query(session='B').one() == {'id': 1, 'a': 'A', 'b': 'B'}
        table.write({'id': 2, 'a': 'A', 'b': 'C'})
        assert table.validate(deep=True).ok


def test_sparse_segment_statistics_visit_only_present_fields(tmp_path):
    class SparseRow(dict):
        def __contains__(self, field):
            assert super().__contains__(field), f'不应逐列探测缺失字段 {field}'
            return True

    with Database(f'sqlite://{tmp_path / "db"}') as db:
        columns = {f'v{i}': 'integer' for i in range(100)}
        table = db.table('ticks', pk=['id'], columns={'id': 'integer', **columns},
                         segment=Segment.rows(max_rows=1000))
        rows = [SparseRow({'id': i, f'v{i % 100}': -i}) for i in range(200)]
        stats = table._batch_column_stats(rows, table.spec())
        assert stats['v99'] == {'min': -199, 'max': -99}
        table.write([dict(row) for row in rows], default={'v99': 7})
        assert table.segments()[0]['stats']['v99'] == {'min': -199, 'max': 7}
        assert table.validate(deep=True).ok


@pytest.mark.parametrize('old_stats', ['unmarked', 'missing'])
def test_old_session_and_time_bounds_restored_on_append(tmp_path, old_stats):
    uri = f'sqlite://{tmp_path / "db"}'
    with Database(uri) as db:
        table = db.table('ticks', pk=['id'], time='ts', session_column='day', order_key='seq',
                         partition=Partition.range('id', every=10),
                         segment=Segment.rows(max_rows=10, stats_columns=[]))
        table.write({'id': 1, 'ts': 100, 'seq': 1, 'day': '2025-01-02'})
        info, = table._segment_infos()
        for field in ('ts', 'day'):
            if old_stats == 'unmarked':
                info.stats[field] = {'min': '错误旧范围', 'max': '错误旧范围'}
            else:
                del info.stats[field]
        table._upsert_segment_info(info)
    with Database(uri) as db:
        table = db.table('ticks')
        table.write({'id': 2, 'ts': 200, 'seq': 2, 'day': '2025-01-03'})
        info, = table._segment_infos()
        assert (info.session_min, info.session_max) == ('2025-01-02', '2025-01-03')
        assert (info.time_min, info.time_max) == (100, 200)
        assert set(info.stats) == {'id', 'seq', 'ts', 'day'}
        assert info.stats['day']['complete'] and info.stats['ts']['complete']
        assert table.query(session='2025-01-02').one()['id'] == 1
        assert table.validate(deep=True).ok
        assert table.delete(Case('id', '=', 1)) == 1
        assert set(table.segments()[0]['stats']) == {'id', 'seq', 'ts', 'day'}


class Milliseconds(int):
    def __conform__(self, protocol):
        return int(self) * 1000


def test_sqlite_adapted_values_never_prune_on_input_bounds(tmp_path):
    with Database(f'sqlite://{tmp_path / "db"}') as db:
        table = db.table('ticks', pk=['id'], time='ts', session_column='day',
                         columns={'ts': 'integer', 'day': 'integer'},
                         segment=Segment.rows(max_rows=10))
        table.write({'id': 1, 'ts': Milliseconds(2), 'day': Milliseconds(1)})
        assert table.select(where=Case('ts', '=', 2000)) == [{'id': 1, 'ts': 2000, 'day': 1000}]
        assert table.select(where=Case('day', '=', Milliseconds(1))) == table.select()
        assert table.validate(deep=True).ok


def test_recovered_session_uses_sqlite_comparison_semantics(tmp_path):
    with Database(f'sqlite://{tmp_path / "db"}') as db:
        table = db.table('ticks', pk=['id'], session_column='day', columns={'day': 'string'},
                         segment=Segment.rows(max_rows=10, stats_columns=[]))
        table.write({'id': 1, 'day': '01'})
        info, = table._segment_infos()
        info.stats['day'] = {'min': '01', 'max': '01'}
        table._upsert_segment_info(info)
        table.write({'id': 2, 'day': '02'})
        segment, = table.segments()
        assert (segment['session_min'], segment['session_max']) == (1, 2)
        for day in ('01', '1', 1):
            assert table.query(session=day).one() == {'id': 1, 'day': 1}
        assert table.validate(deep=True).ok


@pytest.mark.parametrize('op,value', [('=', Milliseconds(1)), ('in', [Milliseconds(1)]),
                                      ('between', [Milliseconds(1), Milliseconds(2)])])
def test_sqlite_adapted_predicate_cannot_exclude_partition_or_segment(tmp_path, op, value):
    with Database(f'sqlite://{tmp_path / "db"}') as db:
        table = db.table('ticks', pk=['ts'], partition=Partition.range('ts', every=100),
                         segment=Segment.rows(max_rows=10))
        table.write({'ts': 1000})
        case = Case('ts', op, value)
        assert table.select(where=case) == [{'ts': 1000}]
        assert table.delete(case) == 1

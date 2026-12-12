"""全库 Review 中会造成数据变化或查询偏差的公开入口回归。"""

import csv
import json
import multiprocessing
import ntpath
import os
import uuid
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import pytest

from iosql import Case, Database, Partition, Segment
from iosql.cli import app
from iosql.exception import BadArgument, UnsafeOperation


@pytest.fixture(params=['sqlite', 'parquet', 'postgresql'])
def backend_db(request, tmp_path):
    engine = request.param
    name = 'review_' + uuid.uuid4().hex[:16]
    if engine == 'postgresql':
        uri = os.environ.get('POSTGRES_DSN')
        if not uri:
            pytest.skip('需要显式设置 POSTGRES_DSN')
        psycopg2 = pytest.importorskip('psycopg2')
        from psycopg2 import sql

        try:
            with Database(uri) as db:
                yield db, name
        finally:
            with closing(psycopg2.connect(uri)) as conn, conn, conn.cursor() as cur:
                cur.execute(sql.SQL('DROP TABLE IF EXISTS {} CASCADE').format(sql.Identifier(name)))
    else:
        with Database(f'{engine}://{tmp_path / engine}') as db:
            yield db, name


def test_delete_validates_all_conditions_before_modifying_data(backend_db):
    db, name = backend_db
    table = db.table(name, pk=['id'], columns={'id': 'integer'},
                     partition=Partition.range('id', every=10))
    rows = [{'id': id_} for id_ in (1, 2, 3, 21)]
    table.write(rows)
    first = {'field': 'id', 'op': '<', 'value': 3}
    invalid = {'field': 'missing', 'op': '=', 'value': 21}
    for where in ([], '', {}, [[]], [[first], []], [[first], [invalid]]):
        with pytest.raises(BadArgument):
            table.delete(where)
        assert table.select(order_by='id') == rows
    assert table.delete([[first], [Case('id', '=', 2)], [Case('id', '=', 21)]]) == 3
    assert table.select() == [{'id': 3}]


def _wait_for_rename(uri, pipe):
    with pipe, Database(uri) as db:
        table = db.table('records')
        pipe.send(table.select())
        if pipe.poll(20):
            pipe.recv()
            pipe.send(table.select())


def test_rename_overwrite_invalidates_open_instances_and_process(tmp_path):
    src, dst = (f'sqlite://{tmp_path / name}' for name in ('source', 'destination'))
    with Database(src) as source, Database(dst) as target, Database(src) as old_source:
        source_table = source.table('records', pk=['id'], columns={'id': 'integer'})
        source_table.write({'id': 1})
        cached = target.table('records', pk=['id'], columns={'id': 'integer'})
        cached.write({'id': 2})
        removed = target.table('removed', pk=['id'], columns={'id': 'integer'})
        removed.write({'id': 3})
        old_handle = old_source.table('records')
        assert cached.select() == [{'id': 2}]
        assert old_handle.select() == [{'id': 1}]
        ctx = multiprocessing.get_context('spawn')
        parent, child = ctx.Pipe()
        process = ctx.Process(target=_wait_for_rename, args=(dst, child))
        process.start()
        child.close()
        try:
            with parent:
                assert parent.poll(20)
                assert parent.recv() == [{'id': 2}]
                assert source.rename(dst, overwrite=True) is source
                parent.send(True)
                assert parent.poll(20)
                assert parent.recv() == [{'id': 1}]
            process.join(20)
            assert process.exitcode == 0
        finally:
            if process.is_alive():
                process.terminate()
                process.join(10)

        assert target.table_names() == ['records']
        assert cached.select() == [{'id': 1}]
        with pytest.raises(UnsafeOperation):
            removed.select()
        with pytest.raises(UnsafeOperation):
            old_handle.select()
        assert old_source.table_names() == []
        cached.write({'id': 4})
        with Database(dst) as reopened:
            assert reopened.table('records').select(order_by='id') == [{'id': 1}, {'id': 4}]
        assert source_table.select(order_by='id') == [{'id': 1}, {'id': 4}]


@pytest.mark.parametrize('unit', ['ms', 's'])
def test_query_and_asof_align_integer_time_bounds(backend_db, unit):
    db, name = backend_db
    table = db.table(name, pk=['ts'], time={'name': 'ts', 'unit': unit},
                     columns={'ts': 'integer', 'symbol': 'text'}, symbol_column='symbol')
    table.write([{'ts': ts, 'symbol': 'A'} for ts in (-1, 0, 1, 1000, 1001)])
    lower = '1970-01-01T00:00:00.000500Z'
    upper = '1969-12-31T23:59:59.999500Z'
    exact = '1970-01-01T00:00:01.001Z' if unit == 'ms' else '1970-01-01T00:16:41Z'
    assert table.query(start=lower, end=1).one()['ts'] == 1
    assert table.query(start=-1, end=upper).one()['ts'] == -1
    assert table.query(start=exact, end=exact).one()['ts'] == 1001
    assert table.asof(as_of=upper).one()['ts'] == -1
    assert table.query(start=0.5, end=0.5).one() is None


@pytest.mark.parametrize('unit, literal', [
    ('ms', '1970-01-01T00:00:00.000500Z'),
    ('s', '1970-01-01T00:00:00.500000Z'),
])
def test_floating_clock_keeps_subunit_bounds_and_day_tail(backend_db, unit, literal):
    db, name = backend_db
    table = db.table(name, pk=['ts'], time={'name': 'ts', 'unit': unit},
                     columns={'ts': 'double precision', 'sym': 'text'}, symbol_column='sym')
    table.write([{'ts': ts, 'sym': 'A'} for ts in (-0.5, 0.0, 0.5, 1.0)])
    expected = table.query(start=0.5, end=0.5).one()
    assert expected == {'ts': 0.5, 'sym': 'A'}
    assert table.query(start=literal, end=literal).one() == expected
    assert table.asof(as_of=literal).one() == expected
    assert table.query(date='1969-12-31').one() == {'ts': -0.5, 'sym': 'A'}
    assert len(list(table.query(date='1970-01-01').iter_rows())) == 3


def test_time_and_symbol_bounds_apply_to_all_case_branches(backend_db):
    db, name = backend_db
    table = db.table(name, pk=['sym', 'ts'], time='ts', symbol_column='sym',
                     session_column='session', columns={
                         'sym': 'text', 'ts': 'integer', 'session': 'text', 'value': 'integer',
                     })
    table.write([
        {'sym': sym, 'ts': ts, 'session': 'night' if ts == 4 else 'day', 'value': ts % 2}
        for sym in ('A', 'B', 'C') for ts in range(7)
    ])
    where = Case('value', '=', 0) + (Case('value', '=', 1) * Case('ts', '>', 1))
    options = dict(symbols=['B', 'A'], session='day', where=where, columns=['sym', 'ts'])
    query = table.query(start=1, end=4, order_by='sym, ts', **options)
    expected = [{'sym': sym, 'ts': ts} for sym in ('A', 'B') for ts in (2, 3)]
    assert query.to_list() == expected
    assert list(query.iter_rows()) == expected
    assert table.latest(as_of=4, **options).to_list() == [
        {'sym': 'B', 'ts': 3}, {'sym': 'A', 'ts': 3},
    ]


def test_sqlite_rejects_types_after_sample_before_any_write(tmp_path):
    with Database(f'sqlite://{tmp_path / "source"}') as db:
        table = db.table('records', pk=['id'], columns={'id': 'integer', 'value': 'integer'},
                         partition=Partition.range('id', every=100))
        original = {'id': -1, 'value': 99}
        table.write(original)
        parts = table.table_parts()
        rows = [{'id': i, 'value': i} for i in range(1000)]
        with pytest.raises(BadArgument, match='类型冲突'):
            table.write(rows + [{'id': 1000, 'value': 'invalid'}])
        assert table.table_parts() == parts
        assert table.select() == [original]


def test_sqlite_type_check_observes_new_column_from_another_writer(tmp_path, monkeypatch):
    uri = f'sqlite://{tmp_path / "source"}'
    with Database(uri) as writer, Database(uri) as peer:
        table = writer.table('records', pk=['id'], columns={'id': 'integer'})
        table.write({'id': 1})
        other = peer.table('records')
        insert = other.do_insert_all

        def after_schema_evolution(*args, **kwargs):
            table.write({'id': 2, 'new_value': 5})
            return insert(*args, **kwargs)

        monkeypatch.setattr(other, 'do_insert_all', after_schema_evolution)
        with pytest.raises(BadArgument, match='类型冲突'):
            other.write({'id': 3, 'new_value': 'invalid'})
        assert other.select(order_by='id') == [{'id': 1, 'new_value': None}, {'id': 2, 'new_value': 5}]


@pytest.mark.parametrize('pk, partition, bad', [
    (['id'], None, {'id': None, 'symbol': 'A'}),
    (['id', 'symbol'], None, {'id': 3, 'symbol': None}),
    (['id', 'symbol'], Partition.range('id', every=10), {'id': None, 'symbol': 'A'}),
])
def test_sqlite_rejects_null_contract_primary_keys(tmp_path, pk, partition, bad):
    with Database(f'sqlite://{tmp_path / "source"}') as db:
        table = db.table('records', pk=pk, columns={'id': 'integer', 'symbol': 'text'},
                         partition=partition)
        expected = {'id': 1, 'symbol': 'A'}
        table.write(expected)
        with pytest.raises(BadArgument, match='主键'):
            table.write([{'id': 2, 'symbol': 'A'}, bad])
        assert table.select() == [expected]
        with pytest.raises(BadArgument, match='主键'):
            table.upsert_all([bad], pk=pk)


def test_where_literals_and_query_one_match_across_backends(backend_db):
    db, name = backend_db
    table = db.table(name, pk=['id'], session_column='session',
                     columns={'id': 'integer', 'session': 'text', 'value': 'text'})
    rows = [{'id': 1, 'session': '[[value]]', 'value': 'other'},
            {'id': 2, 'session': 'value', 'value': 'value'},
            {'id': 3, 'session': '[[value]]extra', 'value': 'suffix'}]
    table.write(rows)
    for condition in ('session = "[[value]]"', Case('session', '=', {'type': 'const', 'value': '[[value]]'})):
        assert table.query(where=condition).one() == rows[0]
    assert table.query(session='[[value]]').to_list() == [rows[0]]
    assert table.query(session=['[[value]]', 'missing']).to_list() == [rows[0]]
    assert table.query(where=Case('session', '=', '[[value]]')).one() == rows[1]
    assert table.query(where=Case('session', '=', '[[value]]extra')).one() == rows[2]
    assert table.query(limit=0).one() is None
    assert table.query(order_by='id desc', limit=1).one() == rows[2]
    with pytest.raises(BadArgument, match='at most one'):
        table.query().one()
    assert table.delete('session = "[[value]]"') == 1
    assert table.select(order_by='id') == rows[1:]


@pytest.mark.parametrize('fmt', ['json', 'jsonl', 'csv'])
def test_cli_roundtrip_text_empty_blob_empty_and_null(tmp_path, invoke_separate, fmt):
    path = tmp_path / 'source'
    columns = {'id': 'integer', 'label': 'text', 'flag': 'bool', 'payload': 'blob'}
    rows = [{'id': 1, 'label': '', 'flag': True, 'payload': b'\xff\x00'},
            {'id': 2, 'label': None, 'flag': False, 'payload': b''},
            {'id': 3, 'label': r'\N', 'flag': None, 'payload': None}]
    with Database(f'sqlite://{path}') as db:
        db.table('source', pk=['id'], columns=columns).write(rows)
        db.table('target', pk=['id'], columns=columns).write(
            {'id': -1, 'label': '', 'flag': False, 'payload': b''})
    output = tmp_path / 'nested' / f'rows.{fmt}'
    result = invoke_separate(app, 'export', '-s', path, '-t', 'source', '-o', output,
                             '--order-by', 'id', '--batch-size', 1)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)['rows'] == 3
    result = invoke_separate(app, 'import', '-s', path, '-t', 'target', '-f', output, '--batch-size', 1)
    assert result.exit_code == 0, result.output
    with Database(f'sqlite://{path}') as db:
        assert db.table('target').select(order_by='id')[1:] == rows


def test_cli_preserves_legacy_csv_blobs_and_rejects_bad_boolean(tmp_path, invoke_separate):
    uri = f'sqlite://{tmp_path / "source"}'
    with Database(uri) as db:
        db.table('records', pk=['id'], columns={'id': 'integer', 'flag': 'bool', 'payload': 'blob'}).write({'id': 1})
    path = tmp_path / 'legacy.csv'
    with path.open('w', newline='') as stream:
        csv.writer(stream).writerows([('id', 'flag', 'payload'), (2, 'yes', repr(b'\xff\x00')),
                                      (3, 'truu', repr(b''))])
    result = invoke_separate(app, 'import', '-s', uri, '-t', 'records', '-f', path, '--batch-size', 1)
    assert result.exit_code == 1
    assert '第 3 行字段 flag' in result.stderr
    assert json.loads(result.stdout)['batches_committed'] == 1
    with Database(uri) as db:
        assert db.table('records').select(order_by='id') == [
            {'id': 1, 'flag': None, 'payload': None}, {'id': 2, 'flag': 1, 'payload': b'\xff\x00'}]

    jsonl = tmp_path / 'invalid.jsonl'
    jsonl.write_text('\n{"id": 4, "flag": "unknown"}\n')
    result = invoke_separate(app, 'import', '-s', uri, '-t', 'records', '-f', jsonl)
    assert result.exit_code == 1
    assert '第 2 行字段 flag' in result.stderr
    with Database(uri) as db:
        assert db.table('records').count_rows() == 2


def test_cli_export_only_publishes_complete_regular_files(tmp_path, invoke_separate, monkeypatch):
    uri = f'sqlite://{tmp_path / "source"}'
    with Database(uri) as db:
        db.table('records', pk=['id'], columns={'id': 'integer'}).write({'id': 1})
    directory = tmp_path / 'existing.jsonl'
    directory.mkdir()
    result = invoke_separate(app, 'export', '-s', uri, '-t', 'records', '-o', directory)
    assert result.exit_code == 1
    assert '导出目标必须是普通文件' in result.stderr
    assert not list(directory.iterdir())
    output = tmp_path / 'export.jsonl'
    output.write_text('original')
    replace = os.replace

    def fail_publish(source, target):
        if target == output:
            raise OSError('模拟发布失败')
        return replace(source, target)

    monkeypatch.setattr(os, 'replace', fail_publish)
    result = invoke_separate(app, 'export', '-s', uri, '-t', 'records', '-o', output)
    assert result.exit_code == 1
    assert output.read_text() == 'original'
    assert not list(tmp_path.glob('.export.jsonl.*.tmp'))


def test_migration_summary_hides_postgresql_credentials(tmp_path, invoke_separate):
    from iosql.spec import MigrationResult, RepartitionResult, TableMigrationResult

    uri = f'sqlite://{tmp_path / "source"}'
    with Database(uri) as db:
        db.table('records', pk=['id'], columns={'id': 'integer'}).write({'id': 1})
    remote = 'postgresql://role:fake-userinfo@127.0.0.1:5432/market?password=fake-query&options=fake-options'
    result = invoke_separate(app, 'migrate', '-s', uri, '--target', remote, '--dry-run')
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    for item in (payload, payload['tables'][0]):
        assert item['target_uri'] == 'postgresql://127.0.0.1:5432/market'
    assert 'fake-' not in result.output
    reverse = MigrationResult(remote, uri, [TableMigrationResult('records', source_uri=remote)])
    for result in (reverse, RepartitionResult(uri, remote, 'records', 1)):
        assert 'fake-' not in repr(result) + json.dumps(result.to_dict())


@pytest.mark.parametrize('engine', ['sqlite', 'parquet'])
def test_postgresql_bytea_migrates_losslessly(tmp_path, engine):
    uri = os.environ.get('POSTGRES_DSN')
    if not uri:
        pytest.skip('需要显式设置 POSTGRES_DSN')
    psycopg2 = pytest.importorskip('psycopg2')
    from psycopg2 import sql

    name = 'bytea_' + uuid.uuid4().hex
    target = f'{engine}://{tmp_path / "target"}'
    rows = [{'id': 1, 'data': b'\xff\x00'}, {'id': 2, 'data': b''}, {'id': 3, 'data': None}]
    try:
        with Database(uri) as db:
            table = db.table(name, pk=['id'], columns={'id': 'integer', 'data': 'blob'})
            table.write(rows)
            result = table.save_as(target, tables={name: 'records'}, verify='row-count', batch_size=1)
        assert result.published and result.verified and result.target_rows == 3
        with Database(target) as db:
            assert db.table('records').select(order_by='id') == rows
    finally:
        with closing(psycopg2.connect(uri)) as conn, conn, conn.cursor() as cur:
            cur.execute(sql.SQL('DROP TABLE IF EXISTS {}').format(sql.Identifier(name)))


def _with_pg_options(uri, **options):
    parsed = urlsplit(uri)
    parameters = dict(parse_qsl(parsed.query, keep_blank_values=True))
    parameters.update(options)
    return urlunsplit(parsed._replace(query=urlencode(parameters)))


def test_postgresql_coordination_uses_effective_libpq_options(monkeypatch):
    from iosql.coordination import resource

    for key in ('PGHOSTADDR', 'PGSERVICE'):
        monkeypatch.delenv(key, raising=False)
    overrides = 'postgresql://user@old:1234/db?host=new&port=5678&dbname=other'
    assert resource(overrides).key == resource('postgresql://new:5678/other').key
    assert resource(overrides).key != resource('postgresql://old:1234/db').key
    assert not resource(_with_pg_options(overrides, service='external')).identity_known


def test_postgresql_migration_respects_database_override_and_rejects_self_alias(tmp_path, monkeypatch):
    uri = os.environ.get('POSTGRES_DSN')
    if not uri:
        pytest.skip('需要显式设置 POSTGRES_DSN')
    psycopg2 = pytest.importorskip('psycopg2')
    from psycopg2 import sql

    name = 'iosql_review_' + uuid.uuid4().hex
    other = _with_pg_options(uri, dbname=name)
    if urlsplit(uri).hostname == '127.0.0.1':
        alias = _with_pg_options(uri, host='localhost')
    else:
        alias = None
    with closing(psycopg2.connect(uri)) as control:
        control.autocommit = True
        with control.cursor() as cur:
            cur.execute('SELECT rolcreatedb OR rolsuper FROM pg_roles WHERE rolname=current_user')
            if not cur.fetchone()[0]:
                pytest.skip('需要在专用测试实例创建临时数据库的权限')
            cur.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))
            try:
                with Database(uri) as source:
                    source.table(name, pk=['id'], columns={'id': 'integer'}).write({'id': 1})
                    assert source.migrate_to(other, tables=[name], dry_run=True).source_rows == 1
                    with pytest.warns(RuntimeWarning, match='预览不连接目标'):
                        plan = source.migrate_to('postgresql://?service=iosql-preview-only',
                                                 tables=[name], dry_run=True)
                    assert plan.source_rows == 1 and not plan.published
                    if alias:
                        with pytest.raises(BadArgument, match='同一个 PostgreSQL'):
                            source.migrate_to(alias, tables=[name], lock_timeout=2)
                    result = source.migrate_to(other, tables=[name], verify='row-count', temp_dir=tmp_path)
                    assert result.published and result.verified
                    service = tmp_path / 'pg_service.conf'
                    service.touch(mode=0o600)
                    keys = ('host', 'hostaddr', 'port', 'dbname', 'user', 'password', 'sslmode')
                    options = psycopg2.extensions.parse_dsn(other)
                    service.write_text('[iosql-review-target]\n' + ''.join(
                        f'{key}={options[key]}\n' for key in keys if key in options))
                    monkeypatch.setenv('PGSERVICEFILE', str(service))
                    service_uri = 'postgresql://?service=iosql-review-target'
                    result = source.migrate_to(service_uri, tables={name: name + '_service'},
                                               verify='row-count', temp_dir=tmp_path)
                    assert result.published and result.verified
                with Database(other) as target:
                    assert target.table(name).select() == [{'id': 1}]
                    assert target.table(name + '_service').select() == [{'id': 1}]
            finally:
                cur.execute(sql.SQL('DROP TABLE IF EXISTS {}').format(sql.Identifier(name)))
                cur.execute(sql.SQL('DROP DATABASE {}').format(sql.Identifier(name)))


def test_db_index_listing_distinguishes_user_and_constraint_indexes(tmp_path):
    from iosql.utils.mysqlite import Database as MyDatabase

    db = MyDatabase(str(tmp_path / 'file.db'))
    try:
        db.execute('CREATE TABLE records (id INTEGER PRIMARY KEY, label TEXT UNIQUE, autoindex_label TEXT)')
        db['records'].create_index('autoindex_label')
        explicit = 'records_autoindex_label_index'
        assert db.get_table_indices('records') == db.get_all_indices() == [explicit]
        automatic, = set(db.get_all_indices(exclude_autoindex=False)) - {explicit}
        db.drop_all_indices()
        assert db.get_all_indices(exclude_autoindex=False) == [automatic]
    finally:
        db.close()


def test_cli_index_check_uses_only_published_files(tmp_path, invoke_separate):
    path = tmp_path / 'source'
    with Database(f'sqlite://{path}') as db:
        table = db.table('records', pk=['id'], columns={'id': 'integer'},
                         order_key='id', segment=Segment.rows(max_rows=2))
        table.write([{'id': i} for i in range(8)])
        table.compact(target_rows=2)
        table.create_index('id')
        visible = {ref['path'] for ref in table.segments()}
        obsolete = {ref['path'] for ref in table.segments(include_obsolete=True)} - visible
        assert obsolete and all(Path(path).is_file() for path in obsolete)
    result = invoke_separate(app, 'index', 'check', '-s', path, '-t', 'records')
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)['missing'] == []
    result = invoke_separate(app, 'index', 'list', '-s', path, '-t', 'records')
    assert result.exit_code == 0, result.output
    assert {item['path'] for item in json.loads(result.stdout)['parts']} == visible


def test_local_migration_and_restore_accept_different_windows_volumes(tmp_path, monkeypatch, invoke_separate):
    source, migrated, backup, restored = (tmp_path / name for name in ('src', 'dst', 'backup', 'restored'))
    original = os.path.commonpath
    windows_commonpath = ntpath.commonpath

    def commonpath(paths):
        pair = tuple(Path(path) for path in paths)
        if set(pair) in ({source, migrated}, {backup, restored}):
            return windows_commonpath((r'C:\reviews\src', r'D:\reviews\dst'))
        return original(paths)

    monkeypatch.setattr(os.path, 'commonpath', commonpath)
    with Database(f'sqlite://{source}') as db:
        db.table('records', pk=['id'], columns={'id': 'integer'}).write({'id': 1})
        assert db.migrate_to(f'parquet://{migrated}', verify='row-count').published
        with pytest.raises(BadArgument):
            db.migrate_to(f'sqlite://{source / "nested"}')
    saved = invoke_separate(app, 'backup', '--source', source, '--target', backup)
    assert saved.exit_code == 0, saved.output
    result = invoke_separate(app, 'restore', '--backup', backup, '--target', restored)
    assert result.exit_code == 0, result.output
    with Database(str(restored)) as db:
        assert db.table('records').select() == [{'id': 1}]

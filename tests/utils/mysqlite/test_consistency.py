"""mysqlite 事务边界、预算等待与物理列回归。"""

import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest

from iosql.exception import BadArgument as IosqlBadArgument
from iosql.utils.mysqlite import Database
from iosql.utils.mysqlite.connection_pool import connection_deadline
from iosql.utils.mysqlite.database import DatabaseError
from iosql.utils.mysqlite.exception import BadArgument, DuplicateColumn, NoSuchColumn


def test_budget_waiter_can_reuse_returned_connection(tmp_path, monkeypatch):
    with Database(tmp_path / 'one.db', max_connections=2, max_process_connections=1) as db:
        waiting = Event()
        from iosql.utils.mysqlite.connection_pool import _PROCESS_CONNECTION_BUDGET as budget
        wait = budget._condition.wait

        def signal(*args, **kwargs):
            waiting.set()
            return wait(*args, **kwargs)

        monkeypatch.setattr(budget._condition, 'wait', signal)

        def checkout():
            with connection_deadline(time.monotonic() + 3), db.get_connection() as conn:
                return conn

        with ThreadPoolExecutor(max_workers=1) as executor:
            with db.get_connection() as first:
                future = executor.submit(checkout)
                assert waiting.wait(2)
            assert future.result(timeout=4) is first
        assert db.get_connection_pool_status()['created_connections'] == 1


def test_same_thread_cannot_wait_for_own_budget(tmp_path):
    with Database(tmp_path / 'a', max_process_connections=1) as a, Database(tmp_path / 'b') as b:
        with a.transaction(), connection_deadline(time.monotonic() + 1):
            with pytest.raises(IosqlBadArgument, match='max_process_connections'):
                b.tables()
            assert a.tables() == []
        assert b.tables() == []


def test_idle_pool_has_to_reclaim_budget_before_reuse(tmp_path):
    with Database(tmp_path / 'a', max_process_connections=1) as a, \
            Database(tmp_path / 'b', max_process_connections=2) as b:
        a.tables()
        b.tables()
        with a.get_connection():
            status = a.get_process_connection_budget_status()
            assert status['max_process_connections'] == status['open_process_connections'] == 1
            assert b.get_connection_pool_status()['created_connections'] == 0


@pytest.mark.parametrize('mode', [True, False])
def test_incompatible_driver_autocommit(tmp_path, mode):
    with pytest.raises(BadArgument, match='autocommit'):
        Database(tmp_path / 'db', autocommit=mode)


def test_nested_failure_rolls_back_only_inner_writes_and_ddl(tmp_path):
    with Database(tmp_path / 'db') as db:
        db.execute('CREATE TABLE t(id INTEGER PRIMARY KEY)')
        with db.transaction():
            db['t'].insert({'id': 1})
            with pytest.raises(TypeError):
                db['bad'].create_table([{'name': 'x', 'type': 'TEXT', 'comment': object()}])
            with pytest.raises(RuntimeError):
                with db.transaction():
                    db['t'].insert({'id': 2})
                    raise RuntimeError
            db['t'].insert({'id': 3})
        assert db.tables() == ['t']
        assert db['t'].select_all('id') == [{'id': 1}, {'id': 3}]


@pytest.mark.parametrize('batch', [False, True])
def test_raw_transaction_is_not_owned_by_nested_begin(tmp_path, batch):
    with Database(tmp_path / 'db') as db, db.get_connection() as conn:
        conn.execute('CREATE TABLE t(id INTEGER)')
        conn.execute('INSERT INTO t VALUES (1)')
        with pytest.raises(DatabaseError):
            if batch:
                db['t'].insert_all([{'id': 2}])
            else:
                with db.transaction():
                    pytest.fail('不应接管外层原生事务')
        assert conn.in_transaction
        assert conn.execute('SELECT id FROM t').fetchone()[0] == 1
        conn.rollback()


@pytest.mark.parametrize('finish', ['raise', 'rollback', 'raw'])
def test_transaction_schema_never_leaks_to_cache(tmp_path, finish):
    with Database(tmp_path / 'db') as db:
        table = db['t']
        table.execute('CREATE TABLE t(id INTEGER PRIMARY KEY)')
        assert table.pk() == ['id']
        with pytest.raises(RuntimeError):
            with db.transaction() as conn:
                table.add_column('v', 'INTEGER DEFAULT 7')
                assert 'v' in table.column_info()['column_type']
                assert 'v' in table.default_values()
                if finish != 'raise':
                    (conn if finish == 'raw' else db).rollback()
                    assert 'v' not in table.default_values()
                raise RuntimeError
        assert 'v' not in table.column_info()['column_type']
        assert 'v' not in table.default_values()


@pytest.mark.parametrize('batch', [True, False])
def test_defaulted_numpy_legacy_key(tmp_path, batch):
    np = pytest.importorskip('numpy')
    with Database(tmp_path / 'db') as db:
        table = db['t']
        table.execute("CREATE TABLE t(s TEXT DEFAULT 'k''ey', id INTEGER, PRIMARY KEY(s,id))")
        table.insert({'id': np.int64(42).tobytes()})
        with pytest.raises(BadArgument, match='BLOB'):
            if batch:
                table.insert_all([{'ID': np.int64(42)}], replace=True)
            else:
                table.insert({'id': np.int64(42)}, replace=True)
        table.insert({'id': np.int64(43)})
        assert table.count() == 2
        table.execute('CREATE TABLE expr(s TEXT DEFAULT CURRENT_TIMESTAMP, id INTEGER, PRIMARY KEY(s,id))')
        with pytest.raises(BadArgument, match='主键'):
            db['expr'].insert({'id': np.int64(42)})


def test_list_projection_checks_real_columns(tmp_path):
    with Database(tmp_path / 'db') as db:
        table = db['t']
        table.insert({'id': 1}, ensure_table=True)
        with pytest.raises(NoSuchColumn):
            table.select_all(['id', 'missing'])
        assert table.select_all('id + 1 AS result') == [{'result': 2}]


@pytest.mark.parametrize('entry', ['table', 'database'])
def test_indexes_check_physical_names(tmp_path, entry):
    with Database(tmp_path / 'db') as db:
        table = db['t']
        table.execute('CREATE TABLE t("v""alue" TEXT)')
        create = table.create_index if entry == 'table' else lambda field: db.create_index('t', field)
        with pytest.raises((NoSuchColumn, DatabaseError)):
            create('missing')
        assert db.get_table_indices('t') == []
        create('V"alue')
        name, = db.get_table_indices('t')
        assert table._index_info(name)[0]['cid'] == 0


def test_failed_connect_returns_file_and_process_budget(tmp_path, monkeypatch):
    with Database(tmp_path / 'db', max_connections=1, max_process_connections=1) as db:
        def fail():
            raise RuntimeError('建连失败')

        with monkeypatch.context() as patch:
            patch.setattr(db._pool, '_create_connection', fail)
            with pytest.raises(RuntimeError, match='建连失败'):
                db.tables()
        assert db.get_connection_pool_status()['created_connections'] == 0
        with connection_deadline(time.monotonic() + 1):
            assert db.tables() == []


def test_schema_cache_published_only_after_commit(tmp_path):
    with Database(tmp_path / 'db') as db, ThreadPoolExecutor(max_workers=1) as executor:
        table = db['t']
        table.execute('CREATE TABLE t(id INTEGER PRIMARY KEY)')
        with db.transaction():
            table.add_column('v', 'INTEGER DEFAULT 7')
            assert 'v' in table.default_values()
            assert 'v' not in executor.submit(table.default_values).result(timeout=3)
        assert 'v' in table.default_values()


@pytest.mark.parametrize('finish', ['commit', 'rollback', 'return'])
def test_raw_ddl_lease_does_not_publish_stale_schema(tmp_path, finish):
    with Database(tmp_path / 'db') as db, ThreadPoolExecutor(1) as executor:
        table = db['t']
        table.execute('CREATE TABLE t(id INTEGER PRIMARY KEY)')
        assert set(table.default_values()) == {'id'}
        expected = {'id', 'v'} if finish == 'commit' else {'id'}
        with db.get_connection() as conn:
            conn.execute('BEGIN')
            with db.get_connection() as nested:
                assert nested is conn
                table.add_column('v', 'INTEGER DEFAULT 7')
            assert conn.in_transaction
            assert 'v' in table.default_values()
            assert set(executor.submit(table.default_values).result(timeout=3)) == {'id'}
            if finish != 'return':
                getattr(conn, finish)()
                assert set(executor.submit(table.default_values).result(timeout=3)) == expected
        with db.get_connection() as conn:
            assert set(table.default_values()) == expected
            queries = []
            conn.set_trace_callback(queries.append)
            try:
                assert set(table.column_info()['column_type']) == expected
            finally:
                conn.set_trace_callback(None)
            assert not queries


@pytest.mark.parametrize('before_ddl', [False, True])
def test_active_cursor_snapshot_cannot_repopulate_schema_after_raw_commit(tmp_path, before_ddl):
    def read_old_schema():
        with db.get_connection() as reader:
            cursor = reader.execute('SELECT * FROM t')
            try:
                assert cursor.fetchone() is not None
                assert not reader.in_transaction
                reading.set()
                assert committed.wait(5)
                return table.default_values()
            finally:
                cursor.close()

    reading, committed = Event(), Event()
    with Database(tmp_path / 'db', wal=True) as db, ThreadPoolExecutor(1) as executor:
        table = db['t']
        table.execute('CREATE TABLE t(id INTEGER PRIMARY KEY)')
        table.execute('INSERT INTO t VALUES(1),(2),(3)')
        try:
            with db.get_connection() as conn:
                conn.execute('BEGIN')
                if not before_ddl:
                    table.add_column('v', 'INTEGER DEFAULT 7')
                future = executor.submit(read_old_schema)
                assert reading.wait(5)
                if before_ddl:
                    table.add_column('v', 'INTEGER DEFAULT 7')
                conn.commit()
        finally:
            committed.set()
        assert 'v' not in future.result(timeout=5)
        assert 'v' in table.default_values()


def test_nested_explicit_rollback_does_not_end_outer_transaction(tmp_path):
    with Database(tmp_path / 'db') as db:
        db.execute('CREATE TABLE t(id INTEGER PRIMARY KEY)')
        with db.transaction():
            db['t'].insert({'id': 1})
            with db.transaction():
                db['t'].insert({'id': 2})
                db.rollback()
                with pytest.raises(DatabaseError):
                    db.commit()
            db['t'].insert({'id': 3})
        assert db['t'].select_all('id') == [{'id': 1}, {'id': 3}]


@pytest.mark.parametrize('operation', ['query', 'insert', 'execute', 'conflict'])
def test_single_statement_respects_borrowed_raw_transaction(tmp_path, operation):
    with Database(tmp_path / 'db') as db, db.get_connection() as conn:
        conn.execute('CREATE TABLE t(id INTEGER PRIMARY KEY)')
        conn.execute('INSERT INTO t VALUES (1)')
        if operation == 'query':
            with pytest.raises(NoSuchColumn):
                db['t'].select_all(['wrong'])
        elif operation == 'conflict':
            with pytest.raises(sqlite3.IntegrityError):
                db['t'].insert({'id': 1})
        elif operation == 'insert':
            db['t'].insert({'id': 2})
        else:
            db.execute('INSERT INTO t VALUES (2)')
        assert conn.in_transaction
        assert conn.execute('SELECT COUNT(*) FROM t WHERE id=1').fetchone()[0] == 1
        conn.rollback()
        assert db['t'].count() == 0


@pytest.mark.parametrize('operation', ['single', 'nested', 'batch'])
def test_automatic_sqlite_rollback_aborts_whole_context(tmp_path, operation):
    with Database(tmp_path / 'db') as db:
        db.execute('CREATE TABLE t(id INTEGER UNIQUE ON CONFLICT ROLLBACK)')
        table = db['t']
        with pytest.raises(DatabaseError, match='回滚'):
            with db.transaction():
                table.insert({'id': 1})
                with pytest.raises(sqlite3.IntegrityError):
                    if operation == 'single':
                        table.insert({'id': 1})
                    elif operation == 'batch':
                        table.insert_all([{'id': 1}])
                    else:
                        with db.transaction():
                            table.insert({'id': 1})
                assert not db.in_transaction()
                with pytest.raises(DatabaseError, match='回滚'):
                    table.insert({'id': 3})
        assert table.count() == 0
        with db.transaction():
            table.insert({'id': 4})
        assert table.select_all('*') == [{'id': 4}]


@pytest.mark.parametrize('file_limit', [1, 2])
def test_cross_pool_nested_wait_cannot_form_cycle(tmp_path, file_limit):
    entered, leaving = Barrier(2), Barrier(2)

    def borrow(first, second):
        with first.transaction():
            entered.wait(5)
            try:
                with connection_deadline(time.monotonic() + 1):
                    with pytest.raises(IosqlBadArgument, match='max_process_connections'):
                        second.tables()
            finally:
                leaving.wait(5)

    with Database(tmp_path / 'a', max_connections=file_limit, max_process_connections=2) as a, \
            Database(tmp_path / 'b', max_connections=file_limit, max_process_connections=2) as b, \
            ThreadPoolExecutor(2) as executor:
        futures = [executor.submit(borrow, a, b), executor.submit(borrow, b, a)]
        for future in futures:
            future.result(timeout=8)
        assert a.tables() == b.tables() == []


@pytest.mark.parametrize('raw', [False, True])
def test_ddl_commit_discards_late_schema_snapshot(tmp_path, raw):
    reading, finish = Event(), Event()

    def pause(cursor, row):
        reading.set()
        assert finish.wait(5)
        return sqlite3.Row(cursor, row)

    def read_snapshot():
        with db.get_connection() as conn:
            old_factory = conn.row_factory
            conn.row_factory = pause
            try:
                return table.default_values()
            finally:
                conn.row_factory = old_factory

    with Database(tmp_path / 'db', wal=True) as db, ThreadPoolExecutor(1) as executor:
        table = db['t']
        table.execute('CREATE TABLE t(id INTEGER PRIMARY KEY, old TEXT)')
        try:
            with (db.get_connection() if raw else db.transaction()) as conn:
                if raw:
                    conn.execute('BEGIN')
                table.add_column('v', 'INTEGER DEFAULT 7')
                future = executor.submit(read_snapshot)
                assert reading.wait(5)
                if raw:
                    conn.commit()
        finally:
            finish.set()
        assert 'v' not in future.result(timeout=5)
        assert 'v' in table.default_values()


@pytest.mark.parametrize('batch', [True, False])
def test_ambiguous_numpy_defaulted_key_fails_before_insert(tmp_path, batch):
    np = pytest.importorskip('numpy')
    with Database(tmp_path / 'db') as db:
        table = db['t']
        table.execute("CREATE TABLE t(s TEXT DEFAULT 'k', id INTEGER, PRIMARY KEY(s,id))")
        table.insert({'id': np.int64(42).tobytes()})
        row = {'ID': np.int64(42), 'id': 55}
        with pytest.raises(DuplicateColumn):
            if batch:
                table.insert_all([{'id': 1}, row], replace=True)
            else:
                table.insert(row, replace=True)
        assert table.count() == 1


@pytest.mark.parametrize('finish', ['commit', 'rollback'])
def test_explicit_outer_finish_cannot_start_an_unmanaged_write(tmp_path, finish):
    with Database(tmp_path / 'db') as db:
        db.execute('CREATE TABLE t(id INTEGER PRIMARY KEY)')
        with db.transaction():
            db['t'].insert({'id': 1})
            getattr(db, finish)()
            assert not db.in_transaction()
            with pytest.raises(DatabaseError):
                db['t'].insert({'id': 2})
        assert db['t'].count() == (1 if finish == 'commit' else 0)

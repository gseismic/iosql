"""mysqlite 事务边界、预算等待与物理列回归。"""

import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from iosql.exception import BadArgument as IosqlBadArgument
from iosql.utils.mysqlite import Database
from iosql.utils.mysqlite.connection_pool import connection_deadline
from iosql.utils.mysqlite.database import DatabaseError
from iosql.utils.mysqlite.exception import BadArgument, NoSuchColumn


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

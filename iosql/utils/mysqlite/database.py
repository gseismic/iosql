import os
import sqlite3
import copy
import threading
import atexit
import weakref
from pathlib import Path
from typing import Optional, Dict, Any, List, Union
from contextlib import contextmanager
from .connection_pool import (
    DatabaseConnectionPool,
    get_process_connection_budget_status,
)
from . import table
from .logger import logger
from .const import _DEFAULT_PRAGMA 
from .sql import quoted_sql_text


class DatabaseError(Exception):
    """数据库操作错误"""
    pass


class DatabaseConnectionError(DatabaseError):
    """数据库连接错误"""
    pass


# 弱引用注册表用于退出清理，但不能延长业务对象生命周期。
_active_databases = weakref.WeakSet()
_cleanup_registered = False


def _cleanup_all_databases():
    """清理所有活跃的数据库连接"""
    global _active_databases
    if _active_databases:
        logger.info(f'程序退出，清理 {len(_active_databases)} 个数据库实例')
        for db in list(_active_databases):
            try:
                db.force_close_all_connections()
            except Exception as e:
                logger.error(f'清理数据库 {db.db_file} 时出错: {e}')
        _active_databases.clear()


def _register_cleanup():
    """注册程序退出时的清理函数"""
    global _cleanup_registered
    if not _cleanup_registered:
        atexit.register(_cleanup_all_databases)
        _cleanup_registered = True


class Database(object):
    """
    如果文件不存在，自动创建 

    定位: SQL 完备的工具，而非好用的工具 

    留意应对
    OSError: [Errno 24] Too many open files
    """
    
    def __init__(self, db_file: str, auto_commit: bool = True, verbose: int = 1,
                 pragma_dict: Optional[Dict[str, Any]] = None, 
                 wal: bool = True, max_connections: int = 10, 
                 max_process_connections: int = 32,
                 timeout: float = 5.0, **kwargs):
        """
        初始化数据库实例
        
        Args:
            db_file: 数据库文件路径；不支持 ':memory:'（池内多连接会各自得到独立内存库）
            auto_commit: 自动提交事务；为 False 时写入必须放在 transaction() 上下文或显式 commit=True
            verbose: 详细级别 (0=静默, 1=信息, 2=调试)
            pragma_dict: 自定义PRAGMA设置；未显式给出的 journal_mode/busy_timeout 分别由 wal/timeout 派生
            wal: 启用WAL模式（pragma_dict 显式给出 journal_mode 时以 pragma_dict 为准）
            max_connections: 最大连接数
            max_process_connections: 进程内所有 mysqlite 池共享的最大连接数
            timeout: 连接超时时间（秒），同时用作默认 busy_timeout
            **kwargs: 其他连接参数
        """
        self.db_file = Path(db_file)
        self.verbose = verbose
        self.auto_commit = auto_commit
        self._kwargs = kwargs
        self._kwargs.setdefault('timeout', timeout)
        self._tables = {}
        
        # 简化锁的使用
        self._lock = threading.Lock()  # 只用于关键配置操作
        self._pragma_dict = (
            copy.deepcopy(pragma_dict)
            if pragma_dict is not None
            else copy.deepcopy(_DEFAULT_PRAGMA)
        )
        # busy_timeout 与 timeout 对齐：sqlite3.connect(timeout=) 会被 PRAGMA 覆盖，
        # 调用方未显式指定 busy_timeout 时用 timeout 派生（毫秒），保证两处语义一致。
        if pragma_dict is None or 'busy_timeout' not in pragma_dict:
            self._pragma_dict['busy_timeout'] = str(max(0, int(float(timeout) * 1000)))
        # 未显式指定 journal_mode 时，wal 参数必须真实生效
        if pragma_dict is None or not pragma_dict.get('journal_mode'):
            self._pragma_dict['journal_mode'] = 'wal' if wal else 'delete'
        self._local = threading.local()
        self._schema_generation = object()
        self._raw_schema_writers = set()
        self._pid = os.getpid()
        
        # 添加连接池
        self._pool = DatabaseConnectionPool(
            str(self.db_file), 
            max_connections=max_connections,
            max_process_connections=max_process_connections,
            pragma_dict=self._pragma_dict,
            **self._kwargs
        )

        # closed flag
        self._closed = False

        # 注册到全局数据库实例注册表，用于程序退出时的自动清理
        _register_cleanup()
        _active_databases.add(self)

    def enable_wal(self, enable: bool = True) -> None:
        """启用或禁用WAL模式（同时应用到池中空闲连接）"""
        mode = 'wal' if enable else 'delete'
        self._pragma_one('journal_mode', mode)

    def _apply_pragma_to_idle(self, key: str, value: Any) -> None:
        """把 PRAGMA 应用到空闲连接；借出连接归还时更新，新连接创建时生效。"""
        if str(value) == '':
            return
        if getattr(self, '_pool', None) is not None:
            self._pool.apply_pragma_to_idle(key, value)

    def _pragma_one(self, key: str, value: Optional[str] = None) -> None:
        """设置单个PRAGMA值（value=0 等 falsy 值同样生效）"""
        self._ensure_current_process()
        value = '' if value is None else value
        key = key.lower()
        if isinstance(value, bool):
            value = '1' if value else '0'
        value = str(value)
        with self._lock:
            current_value = str(self._pragma_dict.get(key, ''))
            changed = value.lower() != current_value.lower()
            if changed:
                self._pragma_dict[key] = value
                self._apply_pragma_to_idle(key, value)

    def pragma(self, key_or_dict: Union[str, Dict[str, Any]], value: Optional[str] = None) -> None:
        """设置PRAGMA值"""
        if isinstance(key_or_dict, dict):
            if value is not None:
                raise ValueError("Cannot specify value when key_or_dict is a dictionary")
            for k, v in key_or_dict.items():
                self._pragma_one(k, v)
        else:
            self._pragma_one(key_or_dict, value)

    def __enter__(self):
        """上下文管理器入口"""
        return self

    def __exit__(self, exc_type, exc_value, exc_tb):
        """上下文管理器退出，进行适当的清理"""
        # 在异常情况下强制清理连接池，防止文件句柄泄露
        # if exc_type is not None:
        #     logger.warning(f'数据库操作异常，强制清理连接池: {exc_type.__name__}: {exc_value}')
        #     self.force_close_all_connections()
        # 正常情况下连接池会自动管理连接
        # 无论是否有异常，都尝试优雅关闭（或至少释放资源）
        try:
            if exc_type is not None:
                logger.warning(f'数据库操作异常，退出上下文: {exc_type.__name__}: {exc_value}')
        finally:
            # 始终尝试关闭/释放资源（不破坏外部接口）
            try:
                self.close()
            except Exception as e:
                logger.error(f'__exit__ 调用 close 时出错: {e}')

    def __getitem__(self, table_name: str) -> 'table.Table':
        """通过名称获取表，如果不存在则创建"""
        self._ensure_open()
        if table_name not in self._tables:
            if self.verbose >= 2:
                logger.debug(f'创建表 {self.db_file}: {table_name}')
            _table = table.Table(self, table_name=table_name)
            self._tables[table_name] = _table
        return self._tables[table_name]

    def tables(self) -> List[str]:
        """获取数据库中所有表名"""
        return self.get_all_tables()

    @contextmanager
    def get_connection(self):
        """获取数据库连接的上下文管理器"""
        self._ensure_open()
        transaction_conn = getattr(self._local, 'transaction_conn', None)
        if transaction_conn is not None:
            yield transaction_conn
            return
        raw_conn = getattr(self._local, 'raw_conn', None)
        if raw_conn is not None:
            yield raw_conn
            return

        self._ensure_db_dir()

        with self._pool.get_connection() as conn:
            local = self._local
            local.raw_conn = conn
            # 先取版本再检查写者，保证与并发 DDL 重叠的租约不会拿到新版本。
            generation = self._schema_generation
            local.schema_generation = None if self._raw_schema_writers else generation
            try:
                yield conn
            finally:
                del local.raw_conn, local.schema_generation
                self._raw_schema_writers.discard(id(conn))

    def _ensure_open(self) -> None:
        self._ensure_current_process()
        if getattr(self, '_closed', False):
            raise DatabaseConnectionError(f'Database is closed: {self.db_file}')

    def _ensure_current_process(self) -> bool:
        """fork 后丢弃线程本地事务引用并替换可能被锁住的配置锁。"""
        current_pid = os.getpid()
        if current_pid == self._pid:
            return False
        self._local = threading.local()
        self._raw_schema_writers = set()
        self._lock = threading.Lock()
        self._pid = current_pid
        return True

    def _ensure_db_dir(self) -> None:
        db_dirname = self.db_file.parent
        if not db_dirname.exists():
            if self.verbose >= 1:
                logger.debug(f'创建数据库目录: {db_dirname} ...')
            db_dirname.mkdir(parents=True, exist_ok=True)

    def in_transaction(self) -> bool:
        self._ensure_current_process()
        conn = getattr(self._local, 'transaction_conn', None)
        return (conn is not None and conn.in_transaction
                and not self._local.aborted and not self._local.finished)

    def execute(self, sql: str) -> None:
        """执行SQL语句，包含适当的错误处理。

        auto_commit=False 时不能在 transaction() 之外执行语句：连接归还时的
        rollback 会让写入静默丢失，因此这里直接拒绝。
        """
        self._ensure_open()
        if not self.auto_commit and not self.in_transaction():
            raise DatabaseError(
                'auto_commit=False 时 execute() 无法提交：'
                '请改用 db.transaction() 上下文执行写入'
            )
        if self.verbose >= 2:
            logger.debug(f'{self.db_file}: 执行: {sql}')

        with self.get_connection() as conn:
            try:
                with self._statement(conn):
                    conn.execute(sql)
            except sqlite3.Error as e:
                logger.error(f"SQL execution failed: {sql}")
                raise DatabaseError(f"SQL execution failed: {e}") from e

    def _require_live_transaction(self, conn):
        if self._local.aborted or self._local.finished or not conn.in_transaction:
            raise DatabaseError('事务已结束或被 SQLite 整体回滚，请退出 transaction() 后重试')

    @contextmanager
    def _statement(self, conn):
        """只有本语句新开的事务才由本语句提交或回滚。"""
        # SQLite 已回滚时线程仍在 transaction() 中，不能把后续语句当作独立写入。
        managed = getattr(self._local, 'transaction_conn', None) is conn
        if managed:
            self._require_live_transaction(conn)
        owned = not managed and not conn.in_transaction
        try:
            yield
            if owned:
                conn.commit()
        except BaseException:
            if owned and conn.in_transaction:
                conn.rollback()
            elif managed and not conn.in_transaction:
                self._local.aborted = True
            raise

    def commit(self) -> None:
        """提交当前 transaction() 上下文中的事务"""
        self._ensure_current_process()
        conn = getattr(self._local, 'transaction_conn', None)
        if conn is None:
            raise DatabaseError('commit requires an active transaction() context')
        self._require_live_transaction(conn)
        if self._local.savepoint_depth:
            raise DatabaseError('嵌套事务不能提交外层事务，请正常退出 transaction()')
        conn.commit()
        self._local.finished = True

    def rollback(self) -> None:
        """回滚当前 transaction() 上下文中的事务"""
        self._ensure_current_process()
        conn = getattr(self._local, 'transaction_conn', None)
        if conn is None:
            raise DatabaseError('rollback requires an active transaction() context')
        self._require_live_transaction(conn)
        depth = self._local.savepoint_depth
        if depth:
            conn.execute(f'ROLLBACK TO mysqlite_{depth}')
        else:
            conn.rollback()
            self._local.finished = True

    def _schema_changed(self, changed_table):
        if self.in_transaction():
            self._local.changed_tables.add(changed_table)
        else:
            conn = getattr(self._local, 'raw_conn', None)
            if conn is not None and conn.in_transaction:
                # 原生 commit/rollback 没有回调。最外层租约归还前禁止发布结构快照。
                self._raw_schema_writers.add(id(conn))
        self._schema_generation = object()

    def _can_share_schema(self, conn):
        # 未读完的 SELECT 也可持有旧快照，SQLite 此时的 in_transaction 为 False。
        return (not conn.in_transaction and getattr(self._local, 'raw_conn', None) is conn
                and self._local.schema_generation is self._schema_generation)

    @contextmanager
    def transaction(self, immediate: bool = True):
        """外层拥有事务，内层用保存点隔离异常。只清理由本层成功开启的事务。"""
        self._ensure_open()
        transaction_pid = os.getpid()
        conn = getattr(self._local, 'transaction_conn', None)
        if conn is not None:
            self._require_live_transaction(conn)
            depth = self._local.savepoint_depth + 1
            name = f'mysqlite_{depth}'
            conn.execute(f'SAVEPOINT {name}')
            self._local.savepoint_depth = depth
            try:
                yield conn
            except BaseException:
                if os.getpid() == transaction_pid and conn.in_transaction:
                    conn.execute(f'ROLLBACK TO {name}')
                raise
            finally:
                if os.getpid() == transaction_pid:
                    self._local.savepoint_depth -= 1
                    if not conn.in_transaction:
                        # ON CONFLICT ROLLBACK 会连外层事务和全部保存点一起撤销。
                        self._local.aborted = True
                    elif not self._local.aborted:
                        conn.execute(f'RELEASE {name}')
                else:
                    self._ensure_current_process()
            return

        self._ensure_db_dir()
        with self._pool.get_connection() as conn:
            if conn.in_transaction:
                raise DatabaseError('连接已有原生事务，请先由调用者提交或回滚')
            conn.execute('BEGIN IMMEDIATE;' if immediate else 'BEGIN;')
            self._local.transaction_conn = conn
            self._local.savepoint_depth = 0
            self._local.aborted = self._local.finished = False
            self._local.changed_tables = set()
            try:
                yield conn
                # fork 后该连接属于父进程租约，不能在子进程提交它。
                if os.getpid() == transaction_pid and not self._local.finished:
                    self._require_live_transaction(conn)
                    conn.commit()
            except BaseException:
                if os.getpid() == transaction_pid and conn.in_transaction:
                    conn.rollback()
                raise
            finally:
                if os.getpid() != transaction_pid:
                    self._ensure_current_process()
                self._local.transaction_conn = None
                if os.getpid() == transaction_pid:
                    # 其他线程可能在 DDL 提交前用旧结构重新填充缓存。
                    for changed in self._local.changed_tables:
                        changed.invalidate_cache()
                    del self._local.changed_tables, self._local.aborted, self._local.finished

    def close(self) -> None:
        """关闭数据库连接池并标记实例为已关闭"""
        # 防止重复关闭
        if getattr(self, '_closed', False):
            if self.verbose >= 2:
                logger.debug(f'Database {self.db_file} 已经关闭，忽略重复 close() 调用')
            return

        if self.verbose >= 1:
            logger.debug(f'关闭数据库连接池并释放资源 {self.db_file}')

        # 强制关闭底层连接池（如果存在）
        if hasattr(self, '_pool') and self._pool is not None:
            try:
                self._pool.force_close_all_connections()
            except Exception as e:
                logger.warning(f'force_close_all_connections 出错: {e}')

        # 标记已关闭，并从全局注册表移除
        self._closed = True
        _active_databases.discard(self)

        if self.verbose >= 2:
            logger.debug(f'已关闭数据库实例 {self.db_file}')

    def force_close_all_connections(self) -> None:
        """强制关闭所有数据库连接（并标记实例为已关闭）"""
        if hasattr(self, '_pool'):
            try:
                self._pool.force_close_all_connections()
            except Exception as e:
                logger.warning(f'force_close_all_connections 出错: {e}')
            if self.verbose >= 1:
                logger.info(f'已关闭数据库 {self.db_file} 的所有连接')

        # 标记并移除
        self._closed = True
        _active_databases.discard(self)

    
    def is_closed(self) -> bool:
        # """检查连接是否已关闭 - 连接池模式下总是可用"""
        # return False
        """检查连接是否已关闭 - 连接池模式下返回真实关闭状态"""
        return getattr(self, '_closed', False)

    def get_connection_pool_status(self) -> Dict[str, Any]:
        """返回连接池状态，便于长时间运行进程监控文件句柄使用量"""
        if not hasattr(self, '_pool') or self._pool is None:
            return {
                'max_connections': 0,
                'created_connections': 0,
                'available_connections': 0,
                'checked_out_connections': 0,
                'closed': True,
                'db_file': str(self.db_file),
            }
        return self._pool.get_pool_status()

    def get_process_connection_budget_status(self) -> Dict[str, int]:
        """返回当前进程内所有 mysqlite 连接池共享的连接预算。"""
        return get_process_connection_budget_status()

    def is_connection_pool_healthy(self) -> bool:
        """检查连接池是否没有超过配置的连接数上限"""
        if not hasattr(self, '_pool') or self._pool is None:
            return False
        return self._pool.is_pool_healthy()


    def get_conn(self) -> sqlite3.Connection:
        """获取数据库连接 - 不推荐在连接池模式下直接使用"""
        raise DatabaseError("在连接池模式下请使用 get_connection() 上下文管理器")

    def get_cursor(self) -> sqlite3.Cursor:
        """获取数据库游标 - 不推荐在连接池模式下直接使用"""
        raise DatabaseError("在连接池模式下请使用 get_connection() 上下文管理器")

    @property
    def conn(self) -> sqlite3.Connection:
        """获取数据库连接 - 不推荐在连接池模式下直接使用"""
        raise DatabaseError("在连接池模式下请使用 get_connection() 上下文管理器")

    @property
    def cursor(self) -> sqlite3.Cursor:
        """获取数据库游标 - 不推荐在连接池模式下直接使用"""
        raise DatabaseError("在连接池模式下请使用 get_connection() 上下文管理器")

    def get_all_tables(self) -> List[str]:
        """获取数据库中所有表名"""
        self._ensure_open()
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute('SELECT name FROM sqlite_master WHERE type="table"')
                table_names = [row[0] for row in cursor.fetchall()]
                cursor.close()
                return table_names
        except sqlite3.Error as e:
            raise DatabaseError(f"Failed to get table names: {e}") from e

    def get_table_indices(self, table_name: str, exclude_autoindex: bool = True) -> List[str]:
        """获取指定表的所有索引"""
        self._ensure_open()
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                sql = ("SELECT name FROM sqlite_master "
                       "WHERE type = 'index' AND tbl_name = ?")
                if exclude_autoindex:
                    # 约束自动生成的索引在 sqlite_master 中没有建索引语句。
                    sql += " AND sql IS NOT NULL"
                cursor.execute(sql, (table_name,))
                indices = [row[0] for row in cursor.fetchall()]
                cursor.close()
                return indices
        except sqlite3.Error as e:
            raise DatabaseError(f"Failed to get indices for table {table_name}: {e}") from e

    def get_all_indices(self, exclude_autoindex: bool = True) -> List[str]:
        """获取数据库中所有索引"""
        self._ensure_open()
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                sql = "SELECT name FROM sqlite_master WHERE type = 'index'"
                if exclude_autoindex:
                    sql += " AND sql IS NOT NULL"
                cursor.execute(sql)
                indices = [row[0] for row in cursor.fetchall()]
                cursor.close()
                return indices
        except sqlite3.Error as e:
            raise DatabaseError(f"Failed to get all indices: {e}") from e

    def drop_table(self, table_name: Union[str, List[str], tuple]) -> None:
        """删除一个或多个表"""
        self._ensure_open()
        if isinstance(table_name, str):
            table_names = [table_name]
        elif isinstance(table_name, (list, tuple)):
            table_names = list(table_name)
        else:
            raise ValueError('table_name must be str, list, or tuple')

        for tbl in table_names:
            try:
                sql = f'DROP TABLE IF EXISTS {quoted_sql_text(tbl)}'
                if self.verbose >= 1:
                    logger.info(f'删除表: {sql}')
                self.execute(sql)
            except DatabaseError as e:
                raise DatabaseError(f"Failed to drop table {tbl}: {e}") from e
            # 已缓存的 Table 对象必须失效，否则用旧 schema 重建会复活已删列/默认值
            cached_table = self._tables.get(tbl)
            if cached_table is not None:
                cached_table.invalidate_cache()

    def drop_index(self, index_or_indices: Union[str, List[str], tuple]) -> None:
        """删除一个或多个索引"""
        self._ensure_open()
        if isinstance(index_or_indices, (list, tuple)):
            indices = list(index_or_indices)
        elif isinstance(index_or_indices, str):
            indices = [index_or_indices]
        else:
            raise ValueError('index_or_indices must be str, list, or tuple')

        for index in indices:
            try:
                sql = f'DROP INDEX IF EXISTS {quoted_sql_text(index)}'
                if self.verbose >= 1:
                    logger.info(f'删除索引: {sql}')
                self.execute(sql)
            except DatabaseError as e:
                raise DatabaseError(f"Failed to drop index {index}: {e}") from e

    def drop_all_indices(self, exclude_autoindex: bool = True) -> None:
        """删除数据库中所有索引"""
        self._ensure_open()
        if self.verbose >= 1:
            logger.info('删除所有索引...')
        
        indices = self.get_all_indices(exclude_autoindex)
        if indices:
            self.drop_index(indices)
            if self.verbose >= 1:
                logger.info(f'已删除 {len(indices)} 个索引')

    def create_index(self, table_name: str, field: str, 
                     option: str = 'ASC', ignore_if_exists: bool = True) -> None:
        """在表字段上创建索引"""
        self._ensure_open()
        if not self.auto_commit and not self.in_transaction():
            raise DatabaseError('auto_commit=False 时请使用 db.transaction() 创建索引')
        try:
            self[table_name].create_index(field, order=option, exist_ok=ignore_if_exists)
        except sqlite3.Error as exc:
            raise DatabaseError(f'Failed to create index on {table_name}.{field}: {exc}') from exc

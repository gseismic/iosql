"""复用目录表契约与 manifest，业务数据由 DuckDB 读写 Parquet。"""

from __future__ import annotations

import os
import numbers
import math
import pickle
import tempfile
import threading
import time
import uuid
import warnings
from contextlib import closing, contextmanager

from ..._migration_progress import count_reporter
from ...migration import OMITTED
from ...coordination import atomic_json, sync_directory
from ...exception import BadArgument, SchemaConflict, TableSpecConflict, UnsafeOperation
from ...spec import PhysicalLayout, SegmentInfo, TableContract
from ...utils.createtable import build_createtable_meta
from ...utils.mysqlite.connection_pool import reserve_process_connections, release_process_connections
from ...utils.mysqlite.exception import NoSuchTable
from ...utils.parquet_files import fragment_directory, parquet_files, read_parquet
from ..sqlite.table import Table as DirectoryTable, _canon_sqlite_type, _SqliteSortKey
from ..sqlite.const import _TABLE_PART_TABLE_NAME
from ..sqlite.query_util import build_delete_query, build_select_count_query
from ._bulk import try_insert as _try_bulk_insert


_NAN_PRIMARY_KEY = object()


def _duckdb():
    try:
        import duckdb
    except ImportError as exc:
        raise BadArgument(
            'Parquet 后端需要 DuckDB；请安装或更新 iosql: '
            'python -m pip install --upgrade iosql'
        ) from exc
    return duckdb


def _sql_type(value):
    type_ = _canon_sqlite_type(value)
    if type_ is None:
        raise BadArgument(f'Parquet 不支持列类型 `{value}`；支持 integer/float/text/blob')
    return {'integer': 'BIGINT', 'float': 'DOUBLE', 'text': 'VARCHAR', 'blob': 'BLOB'}[type_]


class _Row:
    """兼容目录查询的按列名/序号访问，以及 dict(row)/tuple(row)。"""

    def __init__(self, names, values):
        self._names = names
        self._values = values

    def keys(self):
        return self._names

    def __getitem__(self, key):
        if isinstance(key, (int, slice)):
            return self._values[key]
        try:
            return self._values[self._names.index(key)]
        except ValueError as exc:
            raise KeyError(key) from exc

    def __iter__(self):
        return iter(self._values)


class _Scan:
    """只读文件查询适配器，不持有跨请求连接或可变数据缓存。"""

    def __init__(self, conn):
        self.conn = conn

    def __getitem__(self, name):
        if name != 'data':
            raise BadArgument('Parquet 文件仅包含 data 表')
        return self

    def query(self, sql, params=None, to_dict=False):
        cursor = self.conn.execute(sql, params or [])
        names = ['COUNT(*)' if d[0] == 'count_star()' else d[0] for d in cursor.description]
        rows = [_Row(names, values) for values in cursor.fetchall()]
        return [dict(row) for row in rows] if to_dict else rows

    def count(self):
        return self.conn.execute('SELECT COUNT(*) FROM data').fetchone()[0]

    def select(self, fields='*', where=None, to_dict=True):
        if fields != '*' or where is not None:
            raise BadArgument('内部 Parquet 全表读取仅支持 select("*")')
        return self.query('SELECT * FROM data', to_dict=to_dict)


class _ParquetSortKey(_SqliteSortKey):
    """与 DuckDB 一致：NaN 等于 NaN，并大于其他数值（包括正无穷）。"""

    def _value_lt(self, other_value):
        if isinstance(self.value, float) and math.isnan(self.value):
            return False
        if isinstance(other_value, float) and math.isnan(other_value):
            return True
        return super()._value_lt(other_value)


class Table(DirectoryTable):
    _storage_engine = 'parquet'
    _data_suffix = '.parquet'
    _reader_counts = {}
    _reader_counts_lock = threading.RLock()

    def __init__(self, *args, **kwargs):
        _duckdb()
        super().__init__(*args, **kwargs)

    def _overwrite_table_meta(self, meta):
        meta['storage_engine'] = self._storage_engine
        return super()._overwrite_table_meta(meta)

    def _use_contract_locked(self, contract):
        # 空表会在本层立即落盘，必须与父类使用同一个日期路由契约。
        contract = self._date_key_contract(TableContract.ensure(contract))
        for type_ in contract.columns.values():
            _sql_type(type_)
        result = super()._use_contract_locked(contract)
        # 空表也持久化契约，重开无需重复声明，且能识别正确的后端。
        if self.get_table_meta() is None:
            meta = build_createtable_meta(
                contract.columns, contract.primary_key, None,
                table_contract=contract.to_dict(),
            )
            partition = contract.to_partition()
            meta['partition'] = partition.to_meta() if partition else None
            self._overwrite_table_meta(meta)
            self._persist_contract_metadata(contract)
        os.makedirs(self.table_part_path, exist_ok=True)
        return result

    def insert_all(self, data, pk=None, extra_data=None, partition=None,
                   replace=False, ignore=False, commit=True, **kwargs):
        if not commit:
            raise BadArgument('Parquet 不支持 commit=False；请用批量 write 或 buffered_writer')
        if isinstance(data, dict):
            data = [data]
        elif data is not None:
            data = list(data)
        for index, row in enumerate(data or []):
            if not isinstance(row, dict):
                raise BadArgument(f'row[{index}] 必须是 dict')
        return super().insert_all(
            data, pk=pk, extra_data=extra_data, partition=partition,
            replace=replace, ignore=ignore, commit=commit, **kwargs,
        )

    @contextmanager
    def _mutation_lock(self):
        with self._db_parts_condition:
            if self._db_parts_closed or self._db_parts_closing:
                raise UnsafeOperation('表已关闭，请重新打开')
        key = (os.path.realpath(self.table_path), threading.get_ident())
        with self._reader_counts_lock:
            if self._reader_counts.get(key, 0):
                raise UnsafeOperation('当前线程仍持有 Parquet 读取流；请先耗尽或关闭流再写入')
        with super()._mutation_lock():
            yield

    @contextmanager
    def _read_lease(self, path, deadline=None):
        thread_id = threading.get_ident()
        key = (os.path.realpath(self.table_path), thread_id)
        with self._db_parts_condition:
            if self._db_parts_closed or self._db_parts_closing:
                raise UnsafeOperation('表已关闭，请重新打开')
            self._db_parts_leases[path] = self._db_parts_leases.get(path, 0) + 1
            self._db_parts_lease_threads[thread_id] = self._db_parts_lease_threads.get(thread_id, 0) + 1
        with self._reader_counts_lock:
            self._reader_counts[key] = self._reader_counts.get(key, 0) + 1
        fd = None
        try:
            if getattr(self._mutation_lock_state, 'depth', 0):
                yield
                return
            try:
                import fcntl
            except ImportError:
                # Windows 沿用目录后端的互斥文件锁；同线程可重入。
                with super()._mutation_lock():
                    yield
                return
            fd = os.open(os.path.join(self.table_path, '.iosql.write.lock'),
                         os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise TimeoutError('等待 Parquet 读取锁超过 timeout_ms')
                    time.sleep(0.01)
            yield
        finally:
            if fd is not None:
                os.close(fd)
            with self._reader_counts_lock:
                self._reader_counts[key] -= 1
                if not self._reader_counts[key]:
                    del self._reader_counts[key]
            with self._db_parts_condition:
                self._db_parts_leases[path] -= 1
                if not self._db_parts_leases[path]:
                    del self._db_parts_leases[path]
                self._db_parts_lease_threads[thread_id] -= 1
                if not self._db_parts_lease_threads[thread_id]:
                    del self._db_parts_lease_threads[thread_id]
                self._db_parts_condition.notify_all()

    @contextmanager
    def _connection(self, deadline=None, reserved=False, database=':memory:'):
        reservation = None if reserved else reserve_process_connections(1, self._max_process_connections)
        try:
            with tempfile.TemporaryDirectory(prefix='iosql-parquet-') as temp_dir:
                conn = _duckdb().connect(database=database, config={
                    'threads': 1, 'memory_limit': '256MB', 'temp_directory': temp_dir,
                })
                timer = None
                try:
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError('Parquet 查询超过 timeout_ms')
                        timer = threading.Timer(remaining, conn.interrupt)
                        timer.daemon = True
                        timer.start()
                    yield conn
                except _duckdb().InterruptException as exc:
                    raise TimeoutError('Parquet 查询超过 timeout_ms') from exc
                finally:
                    if timer is not None:
                        timer.cancel()
                        timer.join()
                    conn.close()
        finally:
            release_process_connections(reservation)

    def _create_view(self, conn, path, columns=None):
        if not os.path.isfile(path) or os.path.islink(path):
            raise UnsafeOperation(f'Parquet 数据文件缺失或为符号链接: {path}')
        try:
            relation = read_parquet(conn, path)
            physical = set(relation.columns)
            if columns is None:
                columns = (self.get_table_meta() or {}).get('column_info') or {}
            projections = []
            for column, info in columns.items():
                field = self._quote_identifier(column)
                projections.append(
                    field if column in physical
                    else f'CAST(NULL AS {_sql_type(info["type"])}) AS {field}'
                )
            relation.project(', '.join(projections) if projections else '*').create_view('data')
        except _duckdb().InterruptException:
            raise
        except _duckdb().Error as exc:
            raise UnsafeOperation(f'无法读取 Parquet 文件 {path}: {exc}') from exc

    @contextmanager
    def _part_db(self, part_dbfile, auto_commit=True):
        columns = (self.get_table_meta() or {}).get('column_info') or {}
        with self._read_lease(part_dbfile), self._connection() as conn:
            self._create_view(conn, part_dbfile, columns)
            try:
                yield _Scan(conn)
            except _duckdb().BinderException as exc:
                raise BadArgument(f'Parquet 查询字段或类型不兼容: {exc}') from exc
            except _duckdb().Error as exc:
                raise UnsafeOperation(f'Parquet 查询失败 {part_dbfile}: {exc}') from exc

    def _mutable_table(self, conn, path, columns, pk):
        definitions = [
            f'{self._quote_identifier(column)} {_sql_type(type_)}'
            for column, type_ in columns.items()
        ]
        if pk:
            definitions.append('PRIMARY KEY (' + ', '.join(
                self._quote_identifier(column) for column in pk
            ) + ')')
        conn.execute('CREATE TABLE data (' + ', '.join(definitions) + ')')
        if path is not None and os.path.exists(path):
            if os.path.islink(path):
                raise UnsafeOperation(f'Parquet 数据文件不能是符号链接: {path}')
            relation = read_parquet(conn, path)
            physical = set(relation.columns)
            relation.create_view('source_data')
            fields = [self._quote_identifier(column) for column in columns]
            expressions = [field if column in physical else 'NULL'
                           for column, field in zip(columns, fields)]
            conn.execute('INSERT INTO data SELECT ' + ', '.join(expressions) + ' FROM source_data')

    def _parquet_files(self, path):
        return parquet_files(path)

    @staticmethod
    def _fragment_directory(path):
        return fragment_directory(path)

    def _part_is_registered(self, part):
        """检查单个逻辑分区，避免每次写入都物化并排序全部分区。"""
        try:
            rows = self.table_meta_db[_TABLE_PART_TABLE_NAME].query(
                f'SELECT part FROM {_TABLE_PART_TABLE_NAME} WHERE table_name = ? AND part = ? LIMIT 1',
                params=[self._table_name, self._part_meta_value(part)],
            )
        except NoSuchTable:
            return False
        # SQL 的列亲和性可能匹配不同类型；保留原来 Python 成员检查的语义。
        return bool(rows) and rows[0][0] == self._part_meta_value(part)

    def _publish(self, conn, path, append=False):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.islink(path):
            raise UnsafeOperation(f'Parquet 数据文件不能是符号链接: {path}')
        initial = not os.path.exists(path)
        directory = os.path.dirname(path) if initial else self._fragment_directory(path)
        if os.path.islink(directory):
            raise UnsafeOperation(f'Parquet 数据片目录不能是符号链接: {directory}')
        os.makedirs(directory, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix='.iosql-', suffix='.tmp', dir=directory)
        os.close(fd)
        try:
            conn.table('data').write_parquet(temporary, compression='zstd')
            with open(temporary, 'rb') as file:
                os.fsync(file.fileno())
            if initial:
                os.replace(temporary, path)
                sync_directory(directory)
            else:
                previous = self._parquet_files(path)
                name = uuid.uuid4().hex + '.parquet'
                fragment = os.path.join(directory, name)
                os.replace(temporary, fragment)
                sync_directory(directory)
                sync_directory(os.path.dirname(path))
                files = [('@base' if item == path else os.path.basename(item)) for item in previous] if append else []
                atomic_json(path + '.manifest.json', {
                    'format': 'iosql-parquet-parts-v1', 'files': files + [name],
                })
                visible = set(files + [name])
                for candidate_name in os.listdir(directory):
                    if (candidate_name not in visible and len(candidate_name) == 40
                            and candidate_name.endswith('.parquet')
                            and all(char in '0123456789abcdef' for char in candidate_name[:-8])):
                        candidate = os.path.join(directory, candidate_name)
                        try:
                            if os.path.islink(candidate):
                                raise UnsafeOperation('清理目标是符号链接')
                            os.remove(candidate)
                        except (OSError, UnsafeOperation) as exc:
                            warnings.warn(f'Parquet 发布后的旧数据片清理未完成: {candidate}: {exc}', RuntimeWarning)
        finally:
            if os.path.exists(temporary):
                os.remove(temporary)

    def _do_insert_part(self, part, part_column, part_data, pk, partition=None,
                        replace=False, ignore=False, commit=True, logical_part=None, **kwargs):
        if not commit:
            raise BadArgument('Parquet 不支持 commit=False')
        if 'columns' in kwargs:
            raise BadArgument('insert_all 请用 column_type 声明列类型；推荐通过 Database.table() 建表')
        unsupported = [key for key in ('default', 'not_null', 'unique', 'index') if kwargs.get(key)]
        if unsupported:
            raise BadArgument(f'Parquet 不支持低层列约束参数: {unsupported}')
        current = self.get_table_meta()
        pk = [pk] if isinstance(pk, str) else list(pk or [])
        if current and current['pk'] != pk:
            raise TableSpecConflict('Parquet 表的主键不能变更')
        previous_partition = (current or {}).get('partition')
        new_partition = partition.to_meta() if partition else None
        if current is not None and previous_partition != new_partition:
            raise TableSpecConflict('Parquet 表的分区契约不能变更，请使用 repartition_to')
        for index, row in enumerate(part_data):
            if not isinstance(row, dict):
                raise BadArgument(f'row[{index}] 必须是 dict')
            if any(row.get(column) is None for column in pk):
                raise BadArgument(f'row[{index}] 的主键不能为空')
        column_types = {column: info['type'] for column, info in
                        ((current or {}).get('column_info') or {}).items()}
        declared = kwargs.get('column_type') or {}
        for column, type_ in declared.items():
            if column in column_types and _sql_type(type_) != _sql_type(column_types[column]):
                raise SchemaConflict(f'列 `{column}` 的持久化类型不能变更')
        proposed = self.suggest_column_types(part_data, {**column_types, **declared})
        new_columns = set(proposed) - set(column_types)
        if current and new_columns and not kwargs.get('alter', False) and self.table_parts():
            raise SchemaConflict(f'严格 schema 禁止新增列: {sorted(new_columns)}')
        column_types.update(proposed)
        for type_ in column_types.values():
            _sql_type(type_)
        meta = build_createtable_meta(column_types, pk, None, **kwargs)
        if current:
            # 保留既有列说明及约束，不能因本批次未声明而丢失。
            for column, info in current['column_info'].items():
                meta['column_info'][column] = info
        self._sync_contract_columns(meta)
        path = self._get_part_dbfile(part)
        if (not os.path.isfile(path)
                and (self._part_is_registered(part) or self._manifest_references_part_key(part))):
            raise UnsafeOperation(f'manifest 引用的 Parquet 数据文件缺失: {path}')
        fields = ', '.join(self._quote_identifier(column) for column in column_types)
        placeholders = ', '.join('?' for _ in column_types)
        action = ' OR REPLACE' if replace else ' OR IGNORE' if ignore else ''
        try:
            with self._connection() as conn:
                conn.execute('BEGIN TRANSACTION')
                self._mutable_table(conn, path if replace else None, column_types, pk)
                if (replace or ignore or not _try_bulk_insert(
                        conn, part_data, list(column_types),
                        [_sql_type(type_) for type_ in column_types.values()], fields)):
                    conn.executemany(
                        f'INSERT{action} INTO data ({fields}) VALUES ({placeholders})',
                        [[row.get(column) for column in column_types] for row in part_data],
                    )
                if not replace and os.path.exists(path) and pk:
                    read_parquet(conn, path).create_view('existing_data')
                    predicate = ' AND '.join(
                        f'data.{self._quote_identifier(column)} = existing_data.{self._quote_identifier(column)}'
                        for column in pk
                    )
                    if ignore:
                        conn.execute(f'DELETE FROM data USING existing_data WHERE {predicate}')
                    elif conn.execute(f'SELECT 1 FROM data JOIN existing_data ON {predicate} LIMIT 1').fetchone():
                        raise BadArgument('Parquet 主键冲突；append 不允许覆盖已有行')
                conn.execute('COMMIT')
                if not (ignore and os.path.exists(path) and not conn.execute(
                        'SELECT 1 FROM data LIMIT 1').fetchall()):
                    self._publish(conn, path, append=not replace)
        except _duckdb().ConstraintException as exc:
            raise BadArgument(f'Parquet 主键冲突或约束失败: {exc}') from exc
        except _duckdb().ConversionException as exc:
            raise SchemaConflict(f'Parquet 列类型不兼容: {exc}') from exc
        except _duckdb().Error as exc:
            raise UnsafeOperation(f'Parquet 文件写入失败 {path}: {exc}') from exc
        self._update_meta(part if logical_part is None else logical_part,
                          part_column, partition, meta)

    def do_insert_all(self, data, pk, partition=None, replace=False,
                      ignore=False, commit=True, **kwargs):
        runtime_partition = partition or self._partition
        if runtime_partition is not None:
            column = runtime_partition.TS_COL
            columns = kwargs.get('column_type') or (self.spec().columns if self.spec() else {})
            storage_type = _canon_sqlite_type(columns.get(column))
            for row in data:
                value = row.get(column)
                if not isinstance(value, numbers.Real):
                    continue
                if storage_type in ('integer', 'float'):
                    try:
                        finite = math.isfinite(value)
                    except OverflowError:
                        finite = False
                    if not finite:
                        raise BadArgument(f'分区列 `{column}` 必须是有限且未溢出的数值')
                if storage_type == 'integer' and value != int(value):
                    raise BadArgument(f'整数分区列 `{column}` 不能写入非整数，避免类型转换后分区错位')
                if storage_type == 'float' and value != float(value):
                    raise BadArgument(f'分区列 `{column}` 转为浮点会丢失精度，请使用 integer 类型')
        return super().do_insert_all(
            data, pk, partition=partition, replace=replace, ignore=ignore,
            commit=commit, **kwargs,
        )

    def _order_by_sql(self, order_by, fetch_fields, column_types):
        # 与全局 Python 归并一致：ASC 的 NULL 在前，DESC 的 NULL 在后。
        super()._order_by_sql(order_by, fetch_fields, column_types)
        return ', '.join(
            f'{self._quote_identifier(column)} ' + ('DESC NULLS LAST' if reverse else 'ASC NULLS FIRST')
            for column, reverse in self._parse_order_by(order_by)
        )

    def _case_can_use_bounds(self, case, type_):
        # DuckDB 可能先转换列，再比较。例如 BIGINT IN 遇到 DOUBLE 时，
        # 两个相邻的大整数可能都命中，不能按原始数值排除文件。
        type_ = _canon_sqlite_type(type_)
        value = case.value['value']
        values = value if case.op in ('in', 'between_and') else (value,)
        if type_ == 'integer':
            return all(item is None or isinstance(item, numbers.Integral) for item in values)
        if type_ == 'float':
            try:
                return all(item is None or (isinstance(item, numbers.Real) and float(item) == item)
                           for item in values)
            except OverflowError:
                return False
        if type_ == 'text':
            return all(item is None or isinstance(item, str) for item in values)
        return True

    def _row_sort_key(self, specs):
        def key(row):
            return tuple(_ParquetSortKey(self._row_sort_value(row, field)[1], reverse)
                         for field, reverse in specs)
        return key

    def _apply_order_by(self, rows, order_by):
        specs = self._parse_order_by(order_by)
        return sorted(rows, key=self._row_sort_key(specs)) if specs and rows else rows

    def _compact_sorted_rows(self, refs, spec):
        with closing(self._compact_sorted_batches(refs, spec)) as batches:
            if self._max_process_connections == 1:
                # 单连接预算下先释放排序连接，再交给后续的 segment 写入。
                with tempfile.TemporaryFile() as spool:
                    for batch in batches:
                        pickle.dump(batch, spool, protocol=pickle.HIGHEST_PROTOCOL)
                    spool.seek(0)
                    while True:
                        try:
                            batch = pickle.load(spool)
                        except EOFError:
                            break
                        yield from batch
            else:
                for batch in batches:
                    yield from batch

    @staticmethod
    def _nan_key(value):
        return _NAN_PRIMARY_KEY if isinstance(value, float) and math.isnan(value) else value

    def _stored_pk_key(self, row, pk, rules):
        return tuple(self._nan_key(value) for value in super()._stored_pk_key(row, pk, rules))

    def _latest_symbol_ranks(self, requested, symbols, column, table_spec, rules):
        if not symbols:
            return {}
        sql_type = _sql_type(self._physical_column_types(table_spec)[column])
        native_type = {'BIGINT': int, 'DOUBLE': float, 'VARCHAR': str, 'BLOB': bytes}[sql_type]
        if all(value is None or (
            type(value) is native_type and (native_type is not int or -(2**63) <= value < 2**63)
        ) for value in requested):
            ranks = {}
            for ordinal, value in enumerate(requested):
                ranks.setdefault(self._nan_key(value), ordinal)
            return ranks

        # DuckDB 为 IN 的整组操作数选择比较类型。保留每个参数的类型，
        # 以有类型的 NULL 屏蔽请求后缀，二分找出首次命中的请求序号。
        # 暂存的只是查询已经返回的 symbol，查询参数直接参与比较。
        size = len(requested)
        prefix = ', '.join(f'CASE WHEN mid > {index} THEN ? END' for index in range(size))
        with self._connection() as conn:
            conn.execute(f'CREATE TABLE matched (ordinal BIGINT, symbol {sql_type})')
            conn.executemany('INSERT INTO matched VALUES (?, ?)', [
                (index, float('nan') if value is _NAN_PRIMARY_KEY else value)
                for index, value in enumerate(symbols)
            ])
            positions = conn.execute(f"""
                WITH RECURSIVE positions(ordinal, symbol, low, high) AS (
                    SELECT ordinal, symbol, 0, {size} FROM matched
                    UNION ALL
                    SELECT ordinal, symbol,
                           CASE WHEN hit THEN low ELSE mid END,
                           CASE WHEN hit THEN mid ELSE high END
                    FROM (
                        SELECT *, (low + high) // 2 AS mid,
                               symbol IN ({prefix}) AS hit
                        FROM positions WHERE high - low > 1
                    ) AS step
                )
                SELECT ordinal, high - 1 FROM positions WHERE high - low = 1
            """, requested).fetchall()
        return {symbols[ordinal]: rank for ordinal, rank in positions}

    def _compact_sorted_batches(self, refs, spec):
        """DuckDB 磁盘暂存保留 NaN，排序可落盘，不经 SQLite 值绑定。"""
        order = list(dict.fromkeys(field for field in [
            spec.order_key, spec.time.name if spec.time else None,
            spec.partition.column if spec.partition else None, *spec.primary_key,
        ] if field))
        columns = {column: {'type': type_} for column, type_ in spec.columns.items()}
        with tempfile.TemporaryDirectory(prefix='iosql-compact-parquet-') as directory:
            with self._connection(database=os.path.join(directory, 'sort.duckdb')) as conn:
                conn.execute('CREATE TABLE rows (' + ','.join(
                    self._quote_identifier(column) + ' ' + _sql_type(type_)
                    for column, type_ in spec.columns.items()) + ')')
                for ref in refs:
                    self._ensure_ref_file_present(ref)
                    with self._read_lease(ref.path):
                        self._create_view(conn, ref.path, columns)
                        conn.execute('INSERT INTO rows SELECT * FROM data')
                sql = 'SELECT * FROM rows'
                if order:
                    keys = []
                    for column in order:
                        field = self._quote_identifier(column)
                        if _sql_type(spec.columns[column]) == 'DOUBLE':
                            # DuckDB 1.x 可能用排序键替换同列投影，并已将 -0 归为 +0。
                            # 用等价的表达式排序，单独从原列读取浮点载荷。
                            field = f'CASE WHEN {field} = 0 THEN 0::DOUBLE ELSE {field} END'
                        keys.append(f'{field} ASC NULLS FIRST')
                    sql += ' ORDER BY ' + ', '.join(keys)
                cursor = conn.execute(sql)
                names = [description[0] for description in cursor.description]
                while True:
                    batch = cursor.fetchmany(1000)
                    if not batch:
                        break
                    yield [dict(zip(names, row)) for row in batch]

    def _normalize_pk_keys(self, rows, pk, table_spec):
        with self._connection() as conn:
            fields = [f'k{i}' for i in range(len(pk))]
            definitions = [f'{field} {_sql_type(table_spec.columns[column])}' for field, column in zip(fields, pk)]
            conn.execute('CREATE TABLE keys (' + ','.join(definitions) + ', ordinal BIGINT)')
            conn.executemany('INSERT INTO keys VALUES (' + ','.join('?' for _ in range(len(pk) + 1)) + ')',
                             [tuple(row[column] for column in pk) + (index,) for index, row in enumerate(rows)])
            return [tuple(self._nan_key(value) for value in item[:-1])
                    for item in conn.execute('SELECT * FROM keys ORDER BY ordinal').fetchall()]

    def _scan_rows(self, path, query, batch_size, deadline=None, columns=None):
        with self._read_lease(path, deadline), self._connection(deadline, reserved=True) as conn:
            self._create_view(conn, path, columns)
            try:
                cursor = conn.execute(query.sql, query.params)
                names = [d[0] for d in cursor.description]
                while True:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise TimeoutError('Parquet 查询超过 timeout_ms')
                    values = cursor.fetchmany(batch_size)
                    if not values:
                        return
                    yield [_Row(names, row) for row in values]
            except _duckdb().InterruptException:
                raise
            except _duckdb().BinderException as exc:
                raise BadArgument(f'Parquet 查询字段或类型不兼容: {exc}') from exc
            except _duckdb().Error as exc:
                raise UnsafeOperation(f'Parquet 查询失败 {path}: {exc}') from exc

    def _iter_part_query_batches(self, part_dbfile, query, batch_size, deadline=None):
        yield from super()._iter_part_query_batches(part_dbfile, query, batch_size, deadline)

    def _part_ordered_rows(self, part_dbfile, query, chunk_size, deadline=None):
        columns = (self.get_table_meta() or {}).get('column_info') or {}
        def rows():
            for batch in self._scan_rows(part_dbfile, query, chunk_size, deadline, columns):
                yield from batch
        return rows()

    def iter_batches(self, batch_size=10_000):
        yield from self.iter_select_batches(batch_size=batch_size)

    def _count_migration_rows(self):
        """对隔离的迁移暂存表复用连接计数，保留每个物理文件的读取锁。"""
        refs = self._physical_part_refs(lightweight=True)
        if not refs:
            return 0
        report = count_reporter()
        total = 0
        with self._connection() as conn:
            for index, ref in enumerate(refs, 1):
                self._ensure_ref_file_present(ref)
                path = self._get_part_dbfile(ref.part_key)
                with self._read_lease(path):
                    if not os.path.isfile(path) or os.path.islink(path):
                        raise UnsafeOperation(f'Parquet 数据文件缺失或为符号链接: {path}')
                    try:
                        total += read_parquet(conn, path).count('*').fetchall()[0][0]
                    except _duckdb().Error as exc:
                        raise UnsafeOperation(f'Parquet 查询失败 {path}: {exc}') from exc
                if report is not None:
                    report(index, len(refs), total)
        return total

    def _data_file_column_bounds(self, part_key, column):
        path = self._get_part_dbfile(part_key)
        field = self._quote_identifier(column)
        with self._part_db(path, auto_commit=False) as db:
            row = db['data'].query(f'SELECT MIN({field}) AS low, MAX({field}) AS high FROM data', to_dict=True)[0]
            return {'min': row['low'], 'max': row['high']}

    @staticmethod
    def _serializable_stats(stats):
        # manifest 的 stats_json 不保存二进制或非有限浮点值，禁用相应列裁剪。
        return {
            column: ({'min': None, 'max': None, 'complete': False} if any(
                isinstance(value, (bytes, bytearray, memoryview))
                or (isinstance(value, float) and not math.isfinite(value))
                for value in (bounds.get('min'), bounds.get('max'))
            ) else bounds)
            for column, bounds in stats.items()
        }

    def _batch_column_stats(self, rows, table_spec):
        return self._serializable_stats(super()._batch_column_stats(rows, table_spec))

    def _data_file_stat_key(self, path):
        manifest = path + '.manifest.json'
        try:
            info = os.stat(manifest)
        except FileNotFoundError:
            return super()._data_file_stat_key(path)
        return (path, info.st_mtime_ns, info.st_size)

    def _data_file_column_stats(self, part_key):
        return self._serializable_stats(super()._data_file_column_stats(part_key))

    def _write_segment_rows(self, segment, logical_part, part_column, rows, pk,
                            partition, replace, ignore, commit, layout, part_kwargs):
        self._do_insert_part(
            segment.part_key, part_column, rows, pk, partition=partition,
            replace=replace, ignore=ignore, commit=commit,
            logical_part=logical_part, **part_kwargs,
        )
        if replace or ignore:
            return self._refresh_segment_info(logical_part, segment.segment_id, segment.part_key, layout)
        # 新增行计数精确，无法证明与持久类型一致的列统计会保守禁用。
        return self._increment_segment_info(segment, rows, layout, TableContract.ensure(part_kwargs['table_contract']))

    def _segment_cleanup_files(self, ref):
        files = [path for path in (ref.path, ref.path + '.manifest.json') if os.path.isfile(path)]
        directory = self._fragment_directory(ref.path)
        if os.path.islink(directory):
            raise UnsafeOperation(f'Parquet 数据片目录不能是符号链接: {directory}')
        if os.path.isdir(directory):
            for name in os.listdir(directory):
                path = os.path.join(directory, name)
                if not os.path.isfile(path) or os.path.islink(path):
                    raise UnsafeOperation(f'Parquet 数据片不是普通文件: {path}')
                files.append(path)
        return files

    def _remove_orphan_part_file(self, path):
        if not self._is_safe_part_path(path) or not self._close_part_db_if_idle(path):
            raise UnsafeOperation(f'不能清理被占用或越界的 Parquet 文件: {path}')
        for candidate in self._segment_cleanup_files(SegmentInfo(path=path, logical_part=None, segment_id=-1, part_key=None)):
            os.remove(candidate)

    def _legacy_segment_info(self, logical_part, path, *, lightweight, is_segmented, has_manifest):
        try:
            info = super()._legacy_segment_info(
                logical_part, path, lightweight=lightweight, is_segmented=is_segmented,
                has_manifest=has_manifest,
            )
            if info is not None:
                return info
        except (UnsafeOperation, _duckdb().Error):
            # 损坏文件仍保留为候选引用，查询抛错，validate 可以报告损坏。
            pass
        if not has_manifest:
            return SegmentInfo(
                logical_part=logical_part, segment_id=-1, part_key=logical_part,
                path=path, sealed=True, state='sealed',
            )
        return None

    def _validate_segment_ref_deep(self, ref, result):
        try:
            with self._part_db(ref.path, auto_commit=False) as db:
                # 读取所有列与行以检查压缩页，COUNT(*) 可能只消费 footer。
                cursor = db.conn.execute('SELECT * FROM data')
                while cursor.fetchmany(10_000):
                    pass
            super()._validate_segment_row_count(ref, result)
            self._validate_segment_time_bounds(ref, result)
            self._validate_segment_session_bounds(ref, result)
            self._validate_segment_stats(ref, result)
        except (UnsafeOperation, _duckdb().Error, OSError) as exc:
            self._add_segment_issue(result, ref, 'parquet_integrity_failed', str(exc))

    def _delete_refs(self, refs, predicate, column_types):
        spec = self.spec()
        layout = spec.physical_layout if spec else PhysicalLayout()
        column_info = {column: {'type': type_} for column, type_ in column_types.items()}
        count_query = build_select_count_query('data', predicate)
        delete_query = build_delete_query('data', predicate)
        matches = []
        # DuckDB 的比较可能按物理数据转换字面量。确认每个候选文件都能求值后再发布。
        for ref in refs:
            self._ensure_ref_file_present(ref)
            try:
                with self._connection() as conn:
                    self._create_view(conn, ref.path, column_info)
                    count = conn.execute(count_query.sql, count_query.params).fetchone()[0]
            except _duckdb().Error as exc:
                raise UnsafeOperation(f'Parquet 删除失败 {ref.path}: {exc}') from exc
            if count:
                matches.append((ref, count))

        for ref, _ in matches:
            try:
                with self._connection() as conn:
                    self._mutable_table(conn, ref.path, column_types, spec.primary_key if spec else [])
                    conn.execute(delete_query.sql, delete_query.params)
                    self._publish(conn, ref.path)
            except _duckdb().Error as exc:
                raise UnsafeOperation(f'Parquet 删除失败 {ref.path}: {exc}') from exc
            if ref.segment_id >= 0:
                self._refresh_segment_info(ref.logical_part, ref.segment_id, ref.part_key, layout)
        return sum(count for _, count in matches)

    def pragma(self, key, value=None):
        raise BadArgument('Parquet 不支持 SQLite PRAGMA')

    def create_index(self, column, order='asc', exist_ok=True):
        raise BadArgument('Parquet 不支持持久化 SQL 索引；请使用分区和 segment 裁剪')

    def drop_index(self, column):
        raise BadArgument('Parquet 不支持持久化 SQL 索引')

    def aggregate_by_bucket(self, x_col, value_cols, n_buckets, where=None, group_col=None):
        raise BadArgument('Parquet 暂不支持 aggregate_by_bucket')

    def create_table(self, column_type, pk, partition=None, **kwargs):
        return self.use_contract(TableContract(
            primary_key=[pk] if isinstance(pk, str) else list(pk),
            columns=column_type, partition=partition,
        ))

    def do_create_table(self, part_dbfile, part_table_name, createtable_meta, alter):
        raise BadArgument('Parquet 请通过 Database.table() 声明表结构')

    def _check_target(self, target_uri):
        from ...database import Database
        Database._validate_migration_target(target_uri)
        Database._reject_migration_self_target(self, target_uri)

    def migrate_to(self, target_uri, tables=OMITTED, mode='append',
                   batch_size=10_000, verify=None, dry_run=False, *,
                   specs=None, temp_dir=None, lock_timeout=30.0, target_table=OMITTED,
                   target_engine=None):
        """保留源表并复制到目标；tables 与 Database 相同，specs 支持目标重新分区。"""
        from ...migration import migrate_table
        return migrate_table(self, target_uri, tables, mode, batch_size, verify, dry_run,
                             specs=specs, temp_dir=temp_dir, lock_timeout=lock_timeout,
                             target_table=target_table, target_engine=target_engine)

    def repartition_to(self, target_uri, table_name=None, spec=None,
                       mode='append', batch_size=10_000):
        from ...migration import repartition
        return repartition(self, target_uri, table_name=table_name, spec=spec,
                           mode=mode, batch_size=batch_size)

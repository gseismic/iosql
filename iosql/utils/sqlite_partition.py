"""目录表按 SQLite 落盘值计算地址，调用者的行和 SQL 参数保持原样。"""

import re
import sqlite3
from contextlib import ExitStack, closing

from ..exception import BadArgument
from .column import SQLITE_TYPE_RANK, sqlite_type_of_value
from .mysqlite.sql import normalize_sqlite_value, sqlite_affinity
from .sqlite_schema import sqlite_column_rules


def _binding_value(value):
    value = normalize_sqlite_value(value)
    if isinstance(value, int) and type(value) not in (int, bool):
        # 和 sqlite3 绑定参数一样优先使用注册适配器，其次调用 __conform__。
        # 没有适配器时取 int 子类的底层值，不能调用可能被重写的 __int__。
        value = sqlite3.adapt(value, sqlite3.PrepareProtocol, value)
        if isinstance(value, int):
            value = int.__int__(value)
    if type(value) is int and not -(2**63) <= value < 2**63:
        raise OverflowError('Python int too large to convert to SQLite INTEGER')
    return value


def _reject_inexact_key(field, value):
    raise BadArgument(
        f'推断为 REAL 时主键 `{field}` 的值 {value} 会丢失整数精度。'
        '请显式声明 INTEGER，或使用能精确保存主键的类型'
    )


class SQLiteColumnInference:
    """按实际出现的字段归并类型，采样之外仍检查整数精度和首次出现的字段。"""

    def __init__(self, declared, pk, n_suggest_check):
        self.declared = declared
        self.pk = set(pk)
        self.limit = n_suggest_check
        self.types = {}
        self.inexact = {}

    def add(self, index, field, value):
        if field in self.declared:
            return
        # 类型仍按调用方给出的值推断。适配器可以把整数绑定为数字文本，
        # 之后还要由 SQLite 按原本推断的亲和性转换，不能提前改成 TEXT 列。
        bound = _binding_value(value)
        if type(bound) is str and isinstance(value, int) and re.fullmatch(r'[+-]?[0-9]+', bound.strip()):
            # 适配器返回十进制整数字面量时，REAL 亲和性同样会舍入。
            bound = int(bound)
            if not -(2**63) <= bound < 2**63:
                raise OverflowError(f'适配后的整数超出 SQLite INTEGER 范围，请显式将 `{field}` 声明为 TEXT')
        if type(bound) is int and abs(bound) > 2**53 and float(bound) != bound:
            self.inexact.setdefault(field, bound)
        previous = self.types.setdefault(field, None)
        if value is None or (previous and self.limit and index >= self.limit):
            return
        kind = sqlite_type_of_value(value)
        if not previous or SQLITE_TYPE_RANK[kind] > SQLITE_TYPE_RANK[previous]:
            self.types[field] = kind

    def finish(self):
        columns = dict(self.declared)
        for field, kind in self.types.items():
            if kind == 'float' and field in self.inexact:
                if field in self.pk:
                    _reject_inexact_key(field, self.inexact[field])
                # SQLite INTEGER 亲和性仍能存储非整数浮点值。
                kind = 'integer'
            columns[field] = kind or 'text'
        return columns


def sqlite_partition_column(rows, field, column_info, pk, n_suggest_check=None):
    if field in column_info:
        declaration = str(column_info[field].get('type') or 'TEXT')
        inferred = False
    else:
        inference = SQLiteColumnInference({}, pk, n_suggest_check)
        for index, row in enumerate(rows):
            inference.add(index, field, row[field])
        declaration = inference.finish()[field]
        inferred = True
    if declaration.isascii() and declaration.isalpha():
        # 普通类型名可直接求亲和性。带空格、列约束等声明交给 SQLite。
        affinity = sqlite_affinity(declaration)
    else:
        affinity, _ = sqlite_column_rules(column_info, pk, (field,))[field]
    return declaration, affinity, inferred


def sqlite_partition_values(rows, field, affinity, *, reject_inexact=False):
    """原生同亲和性参数只读分区列，其他值按实际插入规则求值。"""
    with ExitStack() as stack:
        conn = None
        for row in rows:
            value = _binding_value(row[field])
            if type(value) is int and affinity == 'REAL':
                stored = float(value)
                if reject_inexact and stored != value:
                    _reject_inexact_key(field, value)
                value = stored
            elif not (
                value is None
                or isinstance(value, bool)
                or (type(value) in (int, float) and affinity in ('INTEGER', 'NUMERIC', 'REAL', 'BLOB'))
                or (type(value) is str and affinity in ('TEXT', 'BLOB'))
            ):
                if conn is None:
                    conn = stack.enter_context(closing(sqlite3.connect(':memory:')))
                    conn.execute(f'CREATE TABLE routing (value {affinity})')
                conn.execute('INSERT INTO routing VALUES (?)', (value,))
                value = conn.execute('SELECT value FROM routing').fetchone()[0]
                conn.execute('DELETE FROM routing')
            yield value


def sqlite_partition_keys(rows, partition, *, column_info, pk):
    field = partition.TS_COL
    _, affinity, inferred = sqlite_partition_column(rows, field, column_info, pk)
    values = sqlite_partition_values(rows, field, affinity, reject_inexact=inferred and field in pk)
    with closing(values):
        for row, value in zip(rows, values):
            yield partition.get_key(row if value is row[field] else {field: value})

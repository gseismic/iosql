"""iosql 命令行工具。

退出码约定：
    0   成功
    1   业务失败（参数错误、数据/文件错误等）
    2   校验未通过（validate / index check / doctor 发现问题）
    130 用户中断（Ctrl-C）
"""

from __future__ import annotations

import ast
import base64
import csv
import errno
import functools
import inspect
import io
import json
import os
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
import webbrowser
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, NoReturn, Optional

import arrow
import typer

from iosql import Database, PartitionSpec, format_partition_spec
from iosql._migration_progress import observe as _observe_migration
from iosql.coordination import exclusive_resources, lease, operation, resource, timeout_value
from iosql.migration import backup_snapshot, publish_snapshot
from iosql.exception import DatabaseBusy, IosqlError, MigrationLockTimeout, PartitionSpecError
from iosql.utils.storage_identity import is_iosql_database


app = typer.Typer(help="iosql SQLite 目录库管理工具")
index_app = typer.Typer(help="索引检查和维护")
app.add_typer(index_app, name="index")

_PART_DATA_TABLE_NAME = "data"
_ROW_FORMATS = {"json", "jsonl", "csv"}
_WRITE_MODES = {"append", "ignore", "upsert", "replace"}
_CSV_NULL = r"\N"
_CSV_BLOB_PREFIX = "base64:"
_CSV_LIMIT_LOCK = threading.Lock()

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_VALIDATION_FAILED = 2
EXIT_INTERRUPT = 130


class _MigrationProgress:
    """将迁移事件写到 stderr；定期提示仍在处理，不影响 stdout 的 JSON。"""

    def __init__(self, heartbeat_interval=5.0, update_interval=2.0):
        self._heartbeat_interval = heartbeat_interval
        self._update_interval = update_interval
        self._started = time.monotonic()
        self._last_print = self._started
        self._status = '准备迁移'
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._disabled = False

    def _print(self, now, heartbeat=False):
        if self._disabled:
            return
        suffix = '，仍在处理' if heartbeat else ''
        try:
            typer.echo(f'[迁移] {self._status}{suffix}（已用时 {int(now - self._started)} 秒）', err=True)
        except Exception:
            # 进度输出不可用时，仍应让迁移正常完成或报告其真实错误。
            self._disabled = True
        self._last_print = now

    def __enter__(self):
        with self._lock:
            self._print(time.monotonic())
        self._thread = threading.Thread(target=self._heartbeat, daemon=True)
        try:
            self._thread.start()
        except RuntimeError:
            self._thread = None
        return self

    def __exit__(self, *args):
        self._stop.set()
        if self._thread is not None:
            self._thread.join()

    def _heartbeat(self):
        while not self._stop.wait(min(1.0, self._heartbeat_interval)):
            with self._lock:
                now = time.monotonic()
                if now - self._last_print >= self._heartbeat_interval:
                    self._print(now, heartbeat=True)

    def __call__(self, event, **details):
        if event == 'phase':
            status = details['message']
        elif event.startswith('count_'):
            side = '源表' if details['phase'] == 'source' else '暂存目标表'
            table = details['table']
            if event == 'count_start':
                status = f'统计{side} {table} 行数'
            elif event == 'count_progress':
                status = (f'统计{side} {table}：已检查文件 {details["done"]:,}/{details["total"]:,}，'
                          f'累计 {details["rows"]:,} 行')
            else:
                status = f'{side} {table} 统计完成：{details["rows"]:,} 行'
        elif event.startswith('copy_'):
            rows = details.get('rows', 0)
            total = details.get('total')
            if total is None:
                status = f'复制表 {details["table"]}：已复制 {rows:,} 行，源表总行数统计中'
            else:
                status = f'复制表 {details["table"]}：{rows:,}/{total:,} 行'
            if event == 'copy_done':
                status += '，复制完成'
        else:
            return
        with self._lock:
            self._status = status
            now = time.monotonic()
            if event not in ('count_progress', 'copy_progress') or now - self._last_print >= self._update_interval:
                self._print(now)


class _CliFailure(Exception):
    """命令失败：携带用户可读消息与退出码，由命令守卫统一打印。"""

    def __init__(self, message: str, exit_code: int = EXIT_FAILURE):
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code


def _fail(message: str, code: int = EXIT_FAILURE) -> NoReturn:
    raise _CliFailure(message, code)


def _guard_command_errors(callback):
    """把 `_CliFailure` / iosql 异常 / 文件系统错误转换为 `_fail`，避免裸 traceback。"""

    @functools.wraps(callback)
    def wrapper(*args, **kwargs):
        try:
            owned = {'migrate', 'repartition', 'backup', 'restore', 'rename_database', 'rename_table', 'web', 'ui'}
            if callback.__name__ not in owned:
                source = inspect.signature(callback).bind_partial(*args, **kwargs).arguments.get('source')
                if source:
                    source_uri = _parse_uri(source)
                    _uri_to_path(source_uri)
                    if callback.__name__ in {'doctor', 'index_list', 'index_check',
                                             'index_create', 'index_drop'}:
                        _require_sqlite_backend(source_uri, callback.__name__)
                    try:
                        resource(source_uri)
                    except ValueError as exc:
                        _fail(f'源库 URI 无效: {exc}')
                    # CLI 也有直接扫描文件的路径，租约覆盖整个命令。
                    with lease(source_uri):
                        return callback(*args, **kwargs)
            return callback(*args, **kwargs)
        except _CliFailure as exc:
            typer.secho(exc.message, fg=typer.colors.RED, err=True)
            raise typer.Exit(exc.exit_code)
        except KeyboardInterrupt:
            typer.secho("操作已中断", fg=typer.colors.RED, err=True)
            raise typer.Exit(EXIT_INTERRUPT)
        except IosqlError as exc:
            typer.secho(
                str(exc) or exc.__class__.__name__,
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(EXIT_FAILURE)
        except OSError as exc:
            typer.secho(f"文件系统操作失败: {exc}", fg=typer.colors.RED, err=True)
            raise typer.Exit(EXIT_FAILURE)

    return wrapper


def _install_error_guards(typer_app: typer.Typer) -> None:
    """为所有已注册命令安装统一错误守卫（在模块末尾、命令全部注册后调用）。"""
    for command_info in typer_app.registered_commands:
        if command_info.callback is not None:
            command_info.callback = _guard_command_errors(command_info.callback)


def _parse_uri(raw: str, *, recover: bool = True, lock_deadline: Optional[float] = None) -> str:
    from .utils.uri import resolve_database_uri
    return resolve_database_uri(raw, allow_missing=True, recover=recover, lock_deadline=lock_deadline)


def _parse_sqlite_target_uri(raw: str) -> str:
    from .utils.uri import resolve_database_uri
    return resolve_database_uri(raw, engine='sqlite', allow_missing=True,
                                inspect_existing=False)


def _require_sqlite_backend(uri: str, command: str) -> None:
    if resource(uri).backend not in ('sqlite', 'sqlite3'):
        _fail(f'{command} 目前只支持 SQLite 库')


def _uri_to_path(uri: str) -> Path:
    from .utils.uri import _local_location, normalize_uri
    _, raw_path = _local_location(normalize_uri(uri))
    if raw_path is None or raw_path == ':memory:':
        _fail('此命令只支持本地持久数据库路径')
    return Path(raw_path)


def _real_path(path: Path) -> Path:
    return Path(os.path.realpath(path))


def _is_within(child: Path, parent: Path) -> bool:
    """判断 child 是否位于 parent 内部（含相等，均按 realpath 解析）。"""
    child_real = _real_path(child)
    parent_real = _real_path(parent)
    if child_real == parent_real:
        return True
    try:
        child_real.relative_to(parent_real)
        return True
    except ValueError:
        return False


def _special_paths() -> set:
    return {_real_path(Path(os.sep)), _real_path(Path.home())}


def _missing_parent_dirs(directory: Path) -> List[Path]:
    """返回 directory 起向上、当前不存在的目录（最深层在前）。"""
    dirs: List[Path] = []
    current = directory
    while str(current) not in ("", ".") and not current.exists():
        dirs.append(current)
        current = current.parent
    return dirs


def _create_dirs(dirs: List[Path]) -> None:
    for directory in reversed(dirs):
        directory.mkdir(exist_ok=True)


def _remove_empty_dirs(dirs: List[Path]) -> None:
    for directory in dirs:
        try:
            directory.rmdir()
        except OSError:
            break


def _require_source(source: str, *, recover: bool = True,
                    lock_deadline: Optional[float] = None) -> tuple[str, Path]:
    source_uri = _parse_uri(source, recover=recover, lock_deadline=lock_deadline)
    source_path = _uri_to_path(source_uri)
    if not source_path.exists():
        _fail(f"数据库不存在: {source_path}")
    if not source_path.is_dir():
        _fail(f"iosql 数据库必须是目录: {source_path}")
    return source_uri, source_path


def _backup_path(source_path: Path) -> Path:
    # 秒级时间戳会撞名，加入微秒与进程号
    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    return source_path.with_name(f"{source_path.name}.backup_{ts}_{os.getpid()}")


def _is_iosql_like_database(path: Path) -> bool:
    """接受完整表级 manifest 或持有有效库类型标记的空库。"""
    return is_iosql_database(path, deep=True)


def _rmtree_robust(path: Path) -> None:
    """递归删除目录树，处理 FUSE 文件系统的 .fuse_hidden 残留文件。

    在 FUSE 挂载的文件系统上，已删除但仍有进程持有的文件会被重命名为
    .fuse_hidden*。这些残留文件会导致 shutil.rmtree 内部 os.rmdir 时
    触发 ENOTEMPTY 错误。
    """
    path_str = str(path)
    for attempt in range(6):
        # 每次重试前清理 .fuse_hidden* 残留文件
        for root_str, dirs, files in os.walk(path_str, topdown=False):
            for name in files:
                if name.startswith(".fuse_hidden"):
                    try:
                        (Path(root_str) / name).unlink()
                    except OSError:
                        pass
        try:
            shutil.rmtree(path_str)
            return
        except OSError as e:
            if e.errno != errno.ENOTEMPTY or attempt == 5:
                raise
            time.sleep(0.5 * (attempt + 1))


def _comma(n: int) -> str:
    return f"{n:,}"


def _json_default(value: Any) -> Any:
    if hasattr(value, "to_dict"):
        return value.to_dict()
    if isinstance(value, (bytes, bytearray, memoryview)):
        # bytes 没有可逆的 JSON 表示，统一 base64（与 --format 帮助一致）
        return base64.b64encode(bytes(value)).decode("ascii")
    return str(value)


def _echo_json(data: Any) -> None:
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2, default=_json_default))


def _parse_json_or_text(value: str) -> Any:
    if not value:
        return None
    text = value.strip()
    if text.startswith("@"):
        file_path = Path(text[1:])
        try:
            text = file_path.read_text(encoding="utf-8")
        except OSError as exc:
            _fail(f"读取文件失败: {file_path} ({exc})")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _parse_partition_value(value: str) -> Any:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _require_table(db: Database, table: str, *, for_write: bool = False):
    if table not in db.table_names():
        _fail(f"表不存在: {table}")
    return db.table(table) if for_write else db._table_for_inspection(table)


def _known_partitions(table_obj, include_obsolete: bool = False) -> set:
    """收集表当前已知的 logical partition（用于 CLI 拼写校验）。"""
    known = set(table_obj.table_parts())
    if include_obsolete:
        try:
            for item in table_obj.segments(include_obsolete=True):
                if isinstance(item, dict) and "logical_part" in item:
                    known.add(item["logical_part"])
        except Exception:
            pass
    return known


def _validate_partition_arg(table_obj, partition_value, include_obsolete: bool = False) -> None:
    """`--partition` 拼写错误时不再静默 no-op，直接报错并给出可用分区。"""
    if partition_value is None:
        return
    requested = (
        list(partition_value)
        if isinstance(partition_value, (list, tuple, set))
        else [partition_value]
    )
    known = _known_partitions(table_obj, include_obsolete=include_obsolete)
    missing = [item for item in requested if item not in known]
    if not missing:
        return
    preview = sorted((str(item) for item in known), key=str)[:10]
    more = " ..." if len(known) > 10 else ""
    _fail(
        f"分区不存在: {missing}；可用分区: [{', '.join(preview)}{more}]"
    )


def _validate_runtime_partition(spec) -> None:
    """强制解析新分区表达式，尽早暴露非法 interval / timezone（dry-run 同样生效）。"""
    try:
        partition = spec.to_partition()
    except Exception as exc:
        _fail(f"分区参数错误: {exc}")
    timezone = getattr(partition, "tz", None)
    if timezone:
        try:
            arrow.get(0).to(timezone)
        except Exception as exc:
            _fail(f"时区无效: {timezone} ({exc})")


def _resolve_rename_target_path(target: str, source_path: Path) -> Path:
    """按 Database.rename 的口径解析目标路径，用于 CLI 侧预检。"""
    value = str(target or "").strip()
    if not value:
        _fail("目标路径不能为空")
    if "://" in value:
        return _uri_to_path(_parse_sqlite_target_uri(value))
    if os.path.isabs(value) or os.sep in value or (os.altsep and os.altsep in value):
        return Path(os.path.abspath(value))
    return Path(os.path.abspath(os.path.join(os.path.dirname(str(source_path)), value)))


def _normalize_row_format(format_: str, path: Optional[Path] = None) -> str:
    value = str(format_ or "json").strip().lower()
    if value == "auto":
        if path is None:
            _fail("format=auto 需要文件路径")
        suffix = path.suffix.lower()
        if suffix in [".jsonl", ".ndjson"]:
            return "jsonl"
        if suffix == ".json":
            return "json"
        if suffix == ".csv":
            return "csv"
        _fail(f"无法根据扩展名识别格式: {path}")
    if value not in _ROW_FORMATS:
        _fail(f"不支持的格式: {format_}")
    return value


def _normalize_write_mode(mode: str) -> str:
    value = str(mode or "append").strip().lower()
    if value not in _WRITE_MODES:
        _fail(f"不支持的写入模式: {mode}")
    return value


def _normalize_verify_mode(value: Optional[str]) -> Optional[str]:
    if value in [None, ""]:
        return None
    verify = str(value).strip().lower()
    if verify in ["none", "false", "0"]:
        return None
    if verify != "row-count":
        _fail(f"不支持的校验模式: {value}")
    return verify


def _parse_table_mapping(values: List[str]) -> Optional[Any]:
    if not values:
        return None
    mapping = {}
    names = []
    for value in values:
        text = str(value or "").strip()
        if not text:
            continue
        if ":" in text:
            source, target = [item.strip() for item in text.split(":", 1)]
            if not source or not target:
                _fail(f"无效表映射: {value}")
            mapping[source] = target
        else:
            names.append(text)
    if mapping and names:
        _fail("--table 不能混用普通表名和 source:target 映射")
    return mapping if mapping else names


def _read_rows(path: Path, format_: str) -> List[Dict[str, Any]]:
    return [row for _, row in _iter_read_rows(path, _normalize_row_format(format_, path))]


def _next_csv_record(reader, file_size):
    # base64 或多行文本可超过 csv 的默认字段上限。只在解析本条记录时
    # 调整进程级配置，写入、提前退出或解析失败时均不得遗留新上限。
    with _CSV_LIMIT_LOCK:
        previous = csv.field_size_limit()
        try:
            if file_size > previous:
                csv.field_size_limit(min(file_size, 2**31 - 1))
            return next(reader, None)
        except csv.Error as exc:
            _fail(f"CSV 第 {reader.line_num} 行解析失败: {exc}")
        finally:
            csv.field_size_limit(previous)


def _iter_read_rows(path: Path, fmt: str) -> Iterable[tuple[int, Dict[str, Any]]]:
    if not path.exists():
        _fail(f"输入文件不存在: {path}")

    # utf-8-sig：兼容带 BOM 的 UTF-8 文件（三种格式统一处理）
    if fmt == "json":
        try:
            with path.open("r", encoding="utf-8-sig") as file:
                data = json.load(file)
        except json.JSONDecodeError as exc:
            _fail(f"JSON 解析失败: {exc}")
        if isinstance(data, dict):
            yield 1, data
            return
        if isinstance(data, list) and all(isinstance(item, dict) for item in data):
            yield from enumerate(data, 1)
            return
        _fail("JSON 输入必须是对象或对象数组")

    if fmt == "jsonl":
        with path.open("r", encoding="utf-8-sig") as file:
            for line_no, line in enumerate(file, 1):
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError as exc:
                    _fail(f"JSONL 第 {line_no} 行解析失败: {exc.msg}")
                if not isinstance(item, dict):
                    _fail(f"JSONL 第 {line_no} 行不是对象")
                yield line_no, item
        return

    with path.open("r", encoding="utf-8-sig", newline="") as file:
        reader = csv.reader(file, strict=True)
        file_size = os.fstat(file.fileno()).st_size
        fields = _next_csv_record(reader, file_size)
        if fields is None:
            return
        if len(fields) != len(set(fields)):
            _fail("CSV 表头有重复字段，无法确定列值")
        while (row := _next_csv_record(reader, file_size)) is not None:
            if not row:
                continue
            if len(row) != len(fields):
                _fail(f"行字段与表头不匹配（第 {reader.line_num} 行）")
            yield reader.line_num, dict(zip(fields, row))


def _iter_row_batches(
    path: Path,
    format_: str,
    batch_size: int,
) -> Iterable[List[tuple[int, Dict[str, Any]]]]:
    batch = []
    for row in _iter_read_rows(path, format_):
        batch.append(row)
        if len(batch) >= batch_size:
            yield batch
            batch = []
    if batch:
        yield batch


def _coerce_import_batch(
    batch: List[tuple[int, Dict[str, Any]]],
    table_spec,
    fmt: str,
) -> List[Dict[str, Any]]:
    column_types = dict(getattr(table_spec, "columns", None) or {})
    return [
        {
            key: _coerce_import_value(value, column_types.get(key), key, fmt, position)
            for key, value in row.items()
        }
        for position, row in batch
    ]


def _is_csv_null_escape(value):
    return isinstance(value, str) and value.startswith("\\") and value.lstrip("\\") == "N"


def _coerce_import_value(value, type_, column, fmt, position):
    if fmt == "csv" and _is_csv_null_escape(value):
        if value == _CSV_NULL:
            return None
        value = value[1:]
    normalized = str(type_).strip().lower()
    try:
        if value is None:
            return None
        if normalized in {"blob", "bytea"}:
            if fmt != "csv" and isinstance(value, dict) and set(value) == {"base64"}:
                value = value["base64"]
            if not isinstance(value, str):
                raise ValueError("应为 base64 文本")
            if fmt == "csv":
                if value == "":
                    return None
                if value.startswith(_CSV_BLOB_PREFIX):
                    value = value[len(_CSV_BLOB_PREFIX):]
                elif value.startswith(("b'", 'b"')):
                    # 历史 CSV 使用 str(bytes)，只接受解析结果为 bytes 的字面量。
                    legacy = ast.literal_eval(value)
                    if isinstance(legacy, bytes):
                        return legacy
                    raise ValueError("应为二进制字面量")
            return base64.b64decode(value, validate=True)
        if normalized in {"integer", "int", "bigint", "smallint"} and isinstance(value, str):
            return None if fmt == "csv" and value == "" else int(value)
        if normalized in {"float", "real", "double", "double precision", "numeric", "decimal"} and isinstance(value, str):
            return None if fmt == "csv" and value == "" else float(value)
        if normalized in {"boolean", "bool"}:
            if type(value) in (bool, int) and value in (0, 1):
                return bool(value)
            if isinstance(value, str):
                token = value.strip().lower()
                if fmt == "csv" and value == "":
                    return None
                if token in {"1", "true", "t", "yes", "y"}:
                    return True
                if token in {"0", "false", "f", "no", "n"}:
                    return False
            raise ValueError("未知布尔值")
    except (ValueError, SyntaxError):
        _fail(f"第 {position} 行字段 {column} 无法转换为 {type_}: {value!r}")
    return value


def _row_fields(rows: Iterable[Dict[str, Any]]) -> List[str]:
    fields: List[str] = []
    seen = set()
    for row in rows:
        for key in row.keys():
            if key not in seen:
                fields.append(key)
                seen.add(key)
    return fields


def _rows_to_csv(rows: List[Dict[str, Any]]) -> str:
    output = io.StringIO()
    fields = _row_fields(rows)
    if not fields:
        return ""
    writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(_csv_row(row) for row in rows)
    return output.getvalue()


def _csv_row(row):
    encoded = {}
    for column, value in row.items():
        if value is None:
            value = _CSV_NULL
        elif isinstance(value, (bytes, bytearray, memoryview)):
            value = _CSV_BLOB_PREFIX + _json_default(value)
        elif _is_csv_null_escape(value):
            value = "\\" + value
        encoded[column] = value
    return encoded


def _emit_rows(rows: List[Dict[str, Any]], format_: str) -> None:
    fmt = _normalize_row_format(format_)
    if fmt == "json":
        _echo_json(rows)
        return
    if fmt == "jsonl":
        for row in rows:
            typer.echo(json.dumps(row, ensure_ascii=False, default=_json_default))
        return
    typer.echo(_rows_to_csv(rows), nl=False)


def _write_row_batches_to_stream(
    file,
    batches: Iterable[List[Dict[str, Any]]],
    fmt: str,
) -> int:
    """把行批次流式写入已打开的文件，返回写入行数。"""
    rows_written = 0

    if fmt == "json":
        file.write("[\n")
        first = True
        for batch in batches:
            for row in batch:
                if not first:
                    file.write(",\n")
                file.write(
                    json.dumps(row, ensure_ascii=False, default=_json_default)
                )
                first = False
                rows_written += 1
        file.write("\n]\n" if rows_written else "]\n")
        return rows_written

    if fmt == "jsonl":
        for batch in batches:
            for row in batch:
                file.write(
                    json.dumps(row, ensure_ascii=False, default=_json_default)
                )
                file.write("\n")
                rows_written += 1
        return rows_written

    writer = None
    for batch in batches:
        if not batch:
            continue
        if writer is None:
            writer = csv.DictWriter(
                file,
                fieldnames=_row_fields(batch),
                extrasaction="ignore",
            )
            writer.writeheader()
        writer.writerows(_csv_row(row) for row in batch)
        rows_written += len(batch)
    return rows_written


def _index_report(table) -> List[Dict[str, Any]]:
    report = []
    with operation(table), table._mutation_lock():
        refs = table._physical_part_refs(lightweight=True)
        for ref in sorted(refs, key=lambda item: item.path):
            table._ensure_ref_file_present(ref)
            with table._part_db(ref.path, auto_commit=False) as db:
                report.append({
                    "path": str(ref.path),
                    "indexes": db.get_table_indices(_PART_DATA_TABLE_NAME),
                })
    return report


def _missing_indexes(table, pk_columns: List[str]) -> List[Dict[str, Any]]:
    missing = []
    expected = {column: f"{_PART_DATA_TABLE_NAME}_{column}_index" for column in pk_columns}
    for item in _index_report(table):
        indexes = set(item["indexes"])
        missing_columns = [
            column for column, index_name in expected.items()
            if index_name not in indexes
        ]
        if missing_columns:
            missing.append({
                "path": item["path"],
                "missing": missing_columns,
            })
    return missing


def _missing_index_columns(missing: List[Dict[str, Any]]) -> List[str]:
    columns = set()
    for item in missing:
        columns.update(item["missing"])
    return sorted(columns)


def _export_output_mode(output):
    try:
        mode = output.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        _fail(f"导出目标必须是普通文件: {output}")
    return stat.S_IMODE(mode)


def _partition_desc(partition) -> str:
    return format_partition_spec(partition)


def _repartition_hint(
    source: str,
    table: str,
    partition_expr: str,
    hint: str = "",
    indent: str = "    ",
) -> str:
    return (
        f"{indent}→ iosql repartition --source {source} --table {table} "
        f"--partition '{partition_expr}' --replace-source --yes{hint}"
    )


def _suggest_range_every_up(avg_rows: int, target: int, current_every: int = 1) -> int:
    ratio = target / max(avg_rows, 1)
    return max(int(current_every * ratio), current_every + 1)


def _suggest_range_every_down(avg_rows: int, target: int, current_every: int = 1) -> int:
    if current_every <= 1:
        return 1
    ratio = avg_rows / max(target, 1)
    new_every = max(int(current_every / ratio), 1)
    if new_every >= current_every:
        new_every = current_every - 1
    return new_every


def _suggest_period_up(avg_rows: int, target: int) -> str:
    ratio = target / max(avg_rows, 1)
    if ratio >= 24:
        return "2year"
    if ratio >= 8:
        return "3month"
    if ratio >= 2:
        return "1month"
    return "2week"


def _suggest_period_down(avg_rows: int, target: int) -> str:
    ratio = avg_rows / max(target, 1)
    if ratio >= 24:
        return "1hour"
    if ratio >= 8:
        return "4hour"
    if ratio >= 2:
        return "1day"
    return "1week"


_DATE_COLUMN_NAMES = {
    "date",
    "day",
    "trade_date",
    "trading_date",
    "event_date",
    "biz_date",
}
_TIMESTAMP_COLUMN_NAMES = {
    "ts",
    "time",
    "timestamp",
    "datetime",
    "event_time",
    "created_at",
    "updated_at",
}
_INTERNAL_PARTITION_COLUMNS = {"partition_key", "_partition_key", "part_key"}
_NATURAL_CALENDAR_PERIODS = [
    (5, "1week"),
    (10, "2week"),
    (21, "1month"),
    (63, "3month"),
    (126, "6month"),
    (252, "1year"),
    (504, "2year"),
    (1260, "5year"),
    (2520, "10year"),
]


def _column_names(table_spec) -> List[str]:
    names: List[str] = []
    for name in [
        table_spec.order_key,
        *(table_spec.primary_key or []),
        *list((table_spec.columns or {}).keys()),
    ]:
        if name and name not in names:
            names.append(str(name))
    return names


def _is_date_column(column: str) -> bool:
    name = column.lower()
    return (
        name in _DATE_COLUMN_NAMES
        or name.endswith("_date")
        or name.endswith("_day")
    )


def _is_timestamp_column(column: str) -> bool:
    name = column.lower()
    return (
        name in _TIMESTAMP_COLUMN_NAMES
        or name.endswith("_ts")
        or name.endswith("_time")
        or name.endswith("_at")
    )


def _infer_time_partition_base(table_spec) -> Optional[Dict[str, str]]:
    partition = table_spec.partition
    timezone = (
        table_spec.time.timezone
        if table_spec.time and table_spec.time.timezone
        else (partition.timezone if partition else None)
    ) or "UTC"

    if table_spec.time and table_spec.time.name:
        unit = table_spec.time.unit or "ms"
        kind = "calendar" if unit == "date" else "duration"
        return {
            "kind": kind,
            "column": table_spec.time.name,
            "timezone": timezone,
        }

    for column in _column_names(table_spec):
        if column.lower() in _INTERNAL_PARTITION_COLUMNS:
            continue
        if _is_date_column(column):
            return {"kind": "calendar", "column": column, "timezone": timezone}
        if _is_timestamp_column(column):
            return {"kind": "duration", "column": column, "timezone": timezone}
    return None


def _merge_factor(avg_rows: int, target_rows: int) -> int:
    if avg_rows <= 0:
        return 1
    return max(int(target_rows // avg_rows), 2)


def _natural_calendar_period(factor: int) -> Optional[tuple[str, int]]:
    candidates = [
        (days, period)
        for days, period in _NATURAL_CALENDAR_PERIODS
        if days <= factor
    ]
    if not candidates:
        return None
    days, period = candidates[-1]
    return period, days


def _recommended_calendar_every(factor: int) -> tuple[str, int]:
    if factor <= 20:
        return f"{factor}day", factor
    natural = _natural_calendar_period(factor)
    if natural:
        period, period_factor = natural
        return period, period_factor
    return f"{factor}day", factor


def _partition_expr(kind: str, column: str, every: Any, timezone: str = "UTC") -> str:
    if kind == "calendar":
        return PartitionSpec(
            column=column,
            every=every,
            kind="calendar",
            timezone=timezone,
        ).to_string()
    if kind == "duration":
        return PartitionSpec(
            column=column,
            every=every,
            kind="duration",
            time_unit="ms",
        ).to_string()
    return PartitionSpec.range(column, every).to_string()


def _display_partition_every(kind: str, every: Any) -> str:
    if kind != "duration":
        return str(every)
    expr = PartitionSpec(
        column="_",
        every=every,
        kind="duration",
        time_unit="ms",
    ).to_string()
    return expr.removeprefix("duration(_,every=").removesuffix(")")


def _add_suggestion(
    suggestions: List[Dict[str, Any]],
    label: str,
    expr: str,
    note: str,
    estimated_rows: Optional[int] = None,
) -> None:
    if any(item["expr"] == expr for item in suggestions):
        return
    suggestions.append({
        "label": label,
        "expr": expr,
        "note": note,
        "estimated_rows": estimated_rows,
    })


def _compatible_undersized_suggestion(table_spec, avg: int, factor: int):
    partition = table_spec.partition
    if not partition:
        return None
    estimated = avg * factor
    if partition.kind == "range":
        width = _to_positive_int(partition.every, 1) * factor
        return {
            "label": "兼容",
            "expr": PartitionSpec.range(partition.column, width).to_string(),
            "note": (
                f"保留当前数值分区键 {partition.column}，width={width} "
                f"(扩大 {factor} 倍)"
            ),
            "estimated_rows": estimated,
        }
    if partition.kind == "calendar":
        every, estimated_factor = _recommended_calendar_every(factor)
        expr = _partition_expr(
            "calendar",
            partition.column,
            every,
            partition.timezone or "UTC",
        )
        return {
            "label": "兼容",
            "expr": expr,
            "note": (
                f"保持当前 calendar 字段 {partition.column}，"
                f"按 {every} 合并 (max/avg≈{factor})"
            ),
            "estimated_rows": avg * estimated_factor,
        }
    if partition.kind == "duration":
        every = _scaled_duration_every(partition.every, factor)
        expr = _partition_expr("duration", partition.column, every)
        return {
            "label": "兼容",
            "expr": expr,
            "note": f"保持当前 duration 字段 {partition.column}，扩大 {factor} 倍",
            "estimated_rows": estimated,
        }
    return None


def _to_positive_int(value: Any, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _scaled_duration_every(every: Any, factor: int) -> Any:
    try:
        base_ms = PartitionSpec(
            column="_",
            every=every,
            kind="duration",
            time_unit="ms",
        ).to_partition().interval_ms
        return base_ms * factor
    except Exception:
        return f"{factor}day"


def _undersized_repartition_suggestions(table_spec, report, avg: int):
    target = report.max_rows_per_file
    factor = _merge_factor(avg, target)
    suggestions: List[Dict[str, Any]] = []

    time_base = _infer_time_partition_base(table_spec)
    if time_base:
        every: Any
        estimated_factor = factor
        every = f"{factor}day"
        if time_base["kind"] == "calendar":
            every, estimated_factor = _recommended_calendar_every(factor)
        if time_base["kind"] == "duration":
            baseline = "1day"
            if table_spec.partition and table_spec.partition.kind == "duration":
                baseline = table_spec.partition.every
            every = _scaled_duration_every(
                baseline,
                factor,
            )
        expr = _partition_expr(
            time_base["kind"],
            time_base["column"],
            every,
            time_base["timezone"],
        )
        every_text = _display_partition_every(time_base["kind"], every)
        _add_suggestion(
            suggestions,
            "推荐",
            expr,
            (
                f"按时间列 {time_base['column']} 使用 {every_text} "
                f"(max/avg≈{factor}, 目标<={_comma(target)})"
            ),
            avg * estimated_factor,
        )

        if time_base["kind"] == "calendar":
            natural = _natural_calendar_period(factor)
            if natural:
                period, period_factor = natural
                expr = _partition_expr(
                    "calendar",
                    time_base["column"],
                    period,
                    time_base["timezone"],
                )
                _add_suggestion(
                    suggestions,
                    "自然周期",
                    expr,
                    (
                        f"按时间列 {time_base['column']} 使用 {period} "
                        f"(约 {period_factor} 个交易日)"
                    ),
                    avg * period_factor,
                )

    compatible = _compatible_undersized_suggestion(table_spec, avg, factor)
    if compatible:
        _add_suggestion(
            suggestions,
            compatible["label"],
            compatible["expr"],
            compatible["note"],
            compatible["estimated_rows"],
        )

    return suggestions


def _emit_repartition_suggestions(source: str, table: str, suggestions) -> None:
    if not suggestions:
        return
    typer.echo("  suggestions:")
    for idx, item in enumerate(suggestions, 1):
        estimated = item.get("estimated_rows")
        estimate_text = (
            f", 估算~{_comma(estimated)} 行/分区"
            if estimated is not None
            else ""
        )
        typer.echo(
            f"    {idx}. {item['label']}: {item['note']}{estimate_text}"
        )
        typer.echo(
            _repartition_hint(
                source,
                table,
                item["expr"],
                indent="       ",
            )
        )


def _query_rows(
    source: str,
    table: str,
    fields: str,
    where: str,
    order_by: str,
    limit: Optional[int],
) -> List[Dict[str, Any]]:
    source_uri, _ = _require_source(source)
    db = Database(source_uri)
    try:
        t = _require_table(db, table)
        return t.select(
            fields,
            where=_parse_json_or_text(where),
            order_by=order_by or None,
            limit=limit,
            to_dict=True,
        )
    finally:
        db.close()


@app.command()
def tables(
    source: str = typer.Option(..., "--source", "-s", help="数据库 URI 或本地路径"),
    json_output: bool = typer.Option(False, "--json", help="输出 JSON"),
):
    """列出逻辑表。"""
    source_uri, _ = _require_source(source)
    db = Database(source_uri)
    try:
        names = db.table_names()
    finally:
        db.close()
    if json_output:
        _echo_json({"tables": names})
    else:
        for name in names:
            typer.echo(name)


@app.command("rename-database")
def rename_database(
    source: str = typer.Option(..., "--source", "-s", help="数据库 URI 或本地路径"),
    target: str = typer.Option(..., "--target", help="新的数据库 URI、路径或同级目录名"),
    overwrite: bool = typer.Option(False, "--overwrite", help="覆盖已有目标目录"),
    yes: bool = typer.Option(False, "--yes", "-y", help="确认覆盖操作"),
):
    """重命名 SQLite 目录库。"""
    source_uri, source_path = _require_source(source)
    _require_sqlite_backend(source_uri, 'rename-database')
    if overwrite and not yes:
        _fail("覆盖已有目标目录需要同时传 --overwrite --yes")

    # 覆盖前预检特殊路径（普通目录身份由 Database.rename 守卫拒绝）
    target_path = _resolve_rename_target_path(target, source_path)
    if target_path.is_symlink():
        _fail(f"目标路径是符号链接，拒绝覆盖: {target_path}")
    if _real_path(target_path) in _special_paths():
        _fail(f"拒绝覆盖特殊路径: {target_path}")

    db = Database(source_uri)
    try:
        db.rename(target, overwrite=overwrite)
        _echo_json({
            "source": str(source_path),
            "target_uri": db.uri,
            "overwritten": bool(overwrite),
        })
    finally:
        db.close()


@app.command("rename-table")
def rename_table(
    source: str = typer.Option(..., "--source", "-s", help="数据库 URI 或本地路径"),
    table: str = typer.Option(..., "--table", "-t", help="原表名"),
    new_table: str = typer.Option(..., "--new-table", help="新表名"),
    overwrite: bool = typer.Option(False, "--overwrite", help="覆盖已有目标表目录"),
    yes: bool = typer.Option(False, "--yes", "-y", help="确认覆盖操作"),
):
    """重命名逻辑表。"""
    source_uri, _ = _require_source(source)
    if overwrite and not yes:
        _fail("覆盖已有目标表需要同时传 --overwrite --yes")
    db = Database(source_uri)
    try:
        renamed = db.rename_table(table, new_table, overwrite=overwrite)
        _echo_json({
            "table": table,
            "new_table": renamed.table_name,
            "overwritten": bool(overwrite),
        })
    finally:
        db.close()


@app.command()
def spec(
    source: str = typer.Option(..., "--source", "-s", help="数据库 URI 或本地路径"),
    table: str = typer.Option(..., "--table", "-t", help="表名"),
):
    """输出表契约。"""
    source_uri, _ = _require_source(source)
    db = Database(source_uri)
    try:
        t = _require_table(db, table)
        table_spec = t.spec()
        if not table_spec:
            _fail(f"表无契约: {table}")
        _echo_json(table_spec.to_dict())
    finally:
        db.close()


@app.command()
def describe(
    source: str = typer.Option(..., "--source", "-s", help="数据库 URI 或本地路径"),
    table: str = typer.Option(..., "--table", "-t", help="表名"),
):
    """输出表说明、字段解释与声明值域（面向人和 LLM 的 JSON 规范结构）。"""
    source_uri, _ = _require_source(source)
    db = Database(source_uri)
    try:
        t = _require_table(db, table)
        _echo_json(t.describe())
    finally:
        db.close()


@app.command("update-metadata")
def update_metadata(
    source: str = typer.Option(..., "--source", "-s", help="数据库 URI 或本地路径"),
    table: str = typer.Option(..., "--table", "-t", help="表名"),
    description: Optional[str] = typer.Option(None, "--description", help="表介绍（省略则不修改）"),
    clear_description: bool = typer.Option(False, "--clear-description", help="清除表介绍"),
    column_descs: List[str] = typer.Option([], "--column-desc", help="字段解释 COL=TEXT，可重复；COL=（空文本）清除该列解释"),
    clear_column_descs: bool = typer.Option(False, "--clear-column-descs", help="清空全部字段解释"),
    column_ranges: List[str] = typer.Option([], "--column-range", help="声明值域 COL=LOW:HIGH，可重复；LOW/HIGH 支持数值与 inf/-inf"),
    clear_column_ranges: bool = typer.Option(False, "--clear-column-ranges", help="清空全部声明值域"),
):
    """增量更新表介绍、字段解释与声明值域（不改写业务数据）。"""
    if description is not None and clear_description:
        _fail("--description 与 --clear-description 不能同时使用")
    if column_descs and clear_column_descs:
        _fail("--column-desc 与 --clear-column-descs 不能同时使用")
    if column_ranges and clear_column_ranges:
        _fail("--column-range 与 --clear-column-ranges 不能同时使用")

    kwargs: dict = {}
    if clear_description:
        kwargs["description"] = None
    elif description is not None:
        kwargs["description"] = description

    if clear_column_descs:
        kwargs["column_descriptions"] = None
    elif column_descs:
        kwargs["column_descriptions"] = _parse_column_texts(column_descs)

    if clear_column_ranges:
        kwargs["column_ranges"] = None
    elif column_ranges:
        kwargs["column_ranges"] = _parse_column_ranges(column_ranges)

    if not kwargs:
        _fail("没有任何修改：请提供 --description/--column-desc/--column-range 或对应 --clear 选项")

    source_uri, _ = _require_source(source)
    db = Database(source_uri)
    try:
        t = _require_table(db, table, for_write=True)
        result = t.update_metadata(**kwargs)
        _echo_json(result if result is not None else t.describe())
    finally:
        db.close()


def _parse_column_texts(pairs: List[str]) -> dict:
    """解析 COL=TEXT 重复选项；空文本表示清除该列解释（映射为 None）。"""
    result: dict = {}
    for pair in pairs:
        if "=" not in pair:
            _fail(f"无效的字段解释: {pair}（格式应为 COL=TEXT，例如 price=收盘价）")
        col, text = pair.split("=", 1)
        col = col.strip()
        if not col:
            _fail(f"无效的字段解释: {pair}（列名不能为空）")
        result[col] = text if text != "" else None
    return result


_RANGE_INFINITY = {"inf": float("inf"), "+inf": float("inf"), "-inf": float("-inf")}


def _parse_range_bound(text: str, col: str, which: str) -> Any:
    key = text.strip().lower()
    if key in _RANGE_INFINITY:
        return _RANGE_INFINITY[key]
    try:
        value = float(text)
    except ValueError:
        _fail(
            f"列 {col} 的 {which} 边界无效: {text}"
            "（应为数值或 inf/-inf，例如 --column-range price=0:inf）"
        )
    if value != value:  # NaN
        _fail(f"列 {col} 的 {which} 边界不能是 NaN")
    return value


def _parse_column_ranges(pairs: List[str]) -> dict:
    """解析 COL=LOW:HIGH 重复选项为 {col: {low, high}}；边界为闭区间。"""
    result: dict = {}
    for pair in pairs:
        if "=" not in pair:
            _fail(f"无效的值域声明: {pair}（格式应为 COL=LOW:HIGH，例如 price=0:inf）")
        col, bounds = pair.split("=", 1)
        col = col.strip()
        if not col:
            _fail(f"无效的值域声明: {pair}（列名不能为空）")
        if ":" not in bounds:
            _fail(f"列 {col} 的值域缺少上界: {pair}（格式应为 COL=LOW:HIGH，例如 return=-1:1）")
        low_text, high_text = bounds.split(":", 1)
        low = _parse_range_bound(low_text, col, "low")
        high = _parse_range_bound(high_text, col, "high")
        if low > high:
            _fail(f"列 {col} 的值域无效: low({low}) > high({high})（示例: price=0:inf）")
        result[col] = {"low": low, "high": high}
    return result


@app.command()
def layout(
    source: str = typer.Option(..., "--source", "-s", help="数据库 URI 或本地路径"),
    table: str = typer.Option(..., "--table", "-t", help="表名"),
    summary: bool = typer.Option(False, "--summary", help="只输出摘要"),
):
    """输出布局诊断报告。"""
    source_uri, _ = _require_source(source)
    db = Database(source_uri)
    try:
        report = _require_table(db, table).layout_report()
        if summary:
            _echo_json({
                "table": report.table,
                "total_rows": report.total_rows,
                "total_partitions": report.total_partitions,
                "oversized_partitions": report.oversized_partitions,
                "undersized_partitions": report.undersized_partitions,
                "recommendation": report.recommendation,
            })
        else:
            _echo_json(report.to_dict())
    finally:
        db.close()


@app.command()
def parts(
    source: str = typer.Option(..., "--source", "-s", help="数据库 URI 或本地路径"),
    table: str = typer.Option(..., "--table", "-t", help="表名"),
    json_output: bool = typer.Option(False, "--json", help="输出 JSON"),
):
    """列出逻辑分区。"""
    source_uri, _ = _require_source(source)
    db = Database(source_uri)
    try:
        items = _require_table(db, table).table_parts()
    finally:
        db.close()
    if json_output:
        _echo_json({"table": table, "parts": items})
    else:
        for item in items:
            typer.echo(item)


@app.command()
def segments(
    source: str = typer.Option(..., "--source", "-s", help="数据库 URI 或本地路径"),
    table: str = typer.Option(..., "--table", "-t", help="表名"),
    include_obsolete: bool = typer.Option(
        False,
        "--include-obsolete",
        help="同时输出 compact 后的 obsolete segment",
    ),
):
    """列出物理 segment。"""
    source_uri, _ = _require_source(source)
    db = Database(source_uri)
    try:
        _echo_json(
            _require_table(db, table).segments(
                include_obsolete=include_obsolete,
            )
        )
    finally:
        db.close()


@app.command()
def compact(
    source: str = typer.Option(..., "--source", "-s", help="数据库 URI 或本地路径"),
    table: str = typer.Option(..., "--table", "-t", help="表名"),
    partition: str = typer.Option(
        "",
        "--partition",
        help="只整理指定 logical partition；默认整理全表",
    ),
    target_rows: Optional[int] = typer.Option(
        None,
        "--target-rows",
        help="新 segment 目标行数，默认使用表契约 target_rows",
    ),
):
    """整理 row segment，生成新 generation 并标记旧 segment 为 obsolete。"""
    source_uri, _ = _require_source(source)
    db = Database(source_uri)
    try:
        table_obj = _require_table(db, table, for_write=True)
        partition_value = _parse_partition_value(partition)
        _validate_partition_arg(table_obj, partition_value)
        result = table_obj.compact(
            partition=partition_value,
            target_rows=target_rows,
        )
        _echo_json(result.to_dict())
    finally:
        db.close()


@app.command()
def validate(
    source: str = typer.Option(..., "--source", "-s", help="数据库 URI 或本地路径"),
    table: str = typer.Option(..., "--table", "-t", help="表名"),
    deep: bool = typer.Option(False, "--deep", help="执行 SQLite 文件和统计深度校验"),
    include_obsolete: bool = typer.Option(
        False,
        "--include-obsolete",
        help="同时校验 compact 后的 obsolete segment",
    ),
):
    """校验表 manifest 与物理 segment 文件。"""
    source_uri, _ = _require_source(source)
    db = Database(source_uri)
    try:
        result = _require_table(db, table).validate(
            deep=deep,
            include_obsolete=include_obsolete,
        )
        _echo_json(result.to_dict())
        if not result.ok:
            raise typer.Exit(EXIT_VALIDATION_FAILED)
    finally:
        db.close()


@app.command()
def cleanup_obsolete(
    source: str = typer.Option(..., "--source", "-s", help="数据库 URI 或本地路径"),
    table: str = typer.Option(..., "--table", "-t", help="表名"),
    partition: str = typer.Option(
        "",
        "--partition",
        help="只清理指定 logical partition；默认清理全表",
    ),
    yes: bool = typer.Option(False, "--yes", help="确认删除 obsolete segment 文件"),
    no_validate: bool = typer.Option(
        False,
        "--no-validate",
        help="删除前不执行当前可见 segment 深度校验",
    ),
):
    """安全清理 compact 后的 obsolete segment 文件。"""
    source_uri, _ = _require_source(source)
    db = Database(source_uri)
    try:
        table_obj = _require_table(db, table, for_write=yes)
        partition_value = _parse_partition_value(partition)
        # 允许清理仅存在于 obsolete segment 中的分区
        _validate_partition_arg(
            table_obj,
            partition_value,
            include_obsolete=True,
        )
        result = table_obj.cleanup_obsolete(
            partition=partition_value,
            dry_run=not yes,
            validate=not no_validate,
        )
        _echo_json(result.to_dict())
    finally:
        db.close()


@app.command()
def migrate(
    source: str = typer.Option(..., "--source", "-s", help="SQLite/Parquet 源库 URI 或本地路径（自动识别）"),
    target: str = typer.Option(
        ...,
        "--target",
        help="目标库 URI 或路径；新本地库需指定后端前缀或 --target-engine",
    ),
    target_engine: Optional[str] = typer.Option(None, "--target-engine", help="新本地目标类型：sqlite 或 parquet"),
    table: List[str] = typer.Option(
        None,
        "--table",
        "-t",
        help="迁移指定表；可用 source:target 重命名，可重复传入",
    ),
    batch_size: int = typer.Option(10_000, "--batch-size", help="迁移批大小"),
    mode: str = typer.Option("append", "--mode", help="append/ignore/upsert/replace"),
    verify: Optional[str] = typer.Option(
        None,
        "--verify",
        help="迁移后校验模式；row-count 要求目标表在迁移前不存在或为空",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="只预览迁移计划，不连接目标库"),
    specs: str = typer.Option("", "--specs", help='目标布局 JSON 或 @文件，按源表名指定，如 {"ticks":{"partition":"duration(ts,every=1hour)"}}'),
    temp_dir: Optional[Path] = typer.Option(None, "--temp-dir", help="转换临时根目录；本地目标默认使用目标文件系统"),
    lock_timeout: float = typer.Option(30.0, "--lock-timeout", help="等待源/目标独占锁的总秒数"),
):
    """在 SQLite、Parquet 目录库与 PostgreSQL 目标库之间迁移数据。

    \b
    示例（请将路径和表名替换为实际值）：
      预览 SQLite → Parquet：
        iosql migrate -s src --target parquet://dst --dry-run
      迁移全部表并校验行数：
        iosql migrate -s src --target parquet://dst --verify row-count
      新目标用路径和独立引擎参数：
        iosql migrate -s src --target p --target-engine parquet --verify row-count
      只迁移 ticks 表：
        iosql migrate -s src -t ticks --target parquet://one --verify row-count
      Parquet → SQLite：
        iosql migrate -s parquet://dst --target sqlite://back --verify row-count

    迁移进度写入标准错误，完成后的 JSON 结果写入标准输出。
    """
    from .utils.uri import _local_location, normalize_uri
    lock_deadline = time.monotonic() + timeout_value(lock_timeout)
    _, raw_source_path = _local_location(normalize_uri(source))
    if raw_source_path is not None and Path(raw_source_path).is_symlink():
        _fail('源/目标库目录不能是符号链接')
    try:
        source_uri, _ = _require_source(source, recover=not dry_run, lock_deadline=lock_deadline)
    except DatabaseBusy as exc:
        raise MigrationLockTimeout('等待源库识别锁超过 lock_timeout') from exc
    write_mode = _normalize_write_mode(mode)
    verify_mode = _normalize_verify_mode(verify)
    table_arg = _parse_table_mapping(table or [])
    if batch_size <= 0:
        _fail("batch-size 必须大于 0")

    with _MigrationProgress() as progress, _observe_migration(progress):
        try:
            db = Database(source_uri, _recover=not dry_run, _lock_deadline=lock_deadline)
        except DatabaseBusy as exc:
            raise MigrationLockTimeout('等待源库识别锁超过 lock_timeout') from exc
        try:
            layout_specs = None
            if specs:
                raw_specs = Path(specs[1:]).read_text(encoding="utf-8") if specs.startswith("@") else specs
                try:
                    layout_specs = json.loads(raw_specs)
                except ValueError as exc:
                    _fail(f"specs JSON 错误: {exc}")
            result = db.migrate_to(
                target,
                tables=table_arg,
                mode=write_mode,
                batch_size=batch_size,
                verify=verify_mode,
                dry_run=dry_run, specs=layout_specs, temp_dir=temp_dir,
                lock_timeout=max(0.0, lock_deadline - time.monotonic()),
                target_engine=target_engine,
            )
        finally:
            db.close()
        progress('phase', message='预览完成' if dry_run else '迁移完成')
        _echo_json(result.to_dict())


@app.command()
def explain(
    source: str = typer.Option(..., "--source", "-s", help="数据库 URI 或本地路径"),
    table: str = typer.Option(..., "--table", "-t", help="表名"),
    fields: str = typer.Option("*", "--fields", help="查询字段"),
    where: str = typer.Option("", "--where", help="JSON where、文本 where 或 @file"),
    order_by: str = typer.Option("", "--order-by", help="排序字段"),
    limit: Optional[int] = typer.Option(None, "--limit", help="限制返回行数"),
):
    """输出查询计划。"""
    source_uri, _ = _require_source(source)
    db = Database(source_uri)
    try:
        plan = _require_table(db, table).explain_select(
            fields=fields,
            where=_parse_json_or_text(where),
            order_by=order_by or None,
            limit=limit,
        )
        _echo_json(plan.to_dict())
    finally:
        db.close()


@app.command()
def query(
    source: str = typer.Option(..., "--source", "-s", help="数据库 URI 或本地路径"),
    table: str = typer.Option(..., "--table", "-t", help="表名"),
    fields: str = typer.Option("*", "--fields", help="查询字段"),
    where: str = typer.Option("", "--where", help="JSON where、文本 where 或 @file"),
    order_by: str = typer.Option("", "--order-by", help="排序字段"),
    limit: Optional[int] = typer.Option(None, "--limit", help="限制返回行数"),
    format_: str = typer.Option("json", "--format", help="json/jsonl/csv"),
):
    """查询小规模结果。"""
    rows = _query_rows(source, table, fields, where, order_by, limit)
    _emit_rows(rows, format_)


@app.command(name="export")
def export_data(
    source: str = typer.Option(..., "--source", "-s", help="数据库 URI 或本地路径"),
    table: str = typer.Option(..., "--table", "-t", help="表名"),
    output: Path = typer.Option(..., "--output", "-o", help="输出文件"),
    fields: str = typer.Option("*", "--fields", help="查询字段"),
    where: str = typer.Option("", "--where", help="JSON where、文本 where 或 @file"),
    order_by: str = typer.Option("", "--order-by", help="排序字段"),
    limit: Optional[int] = typer.Option(None, "--limit", help="限制返回行数"),
    format_: str = typer.Option(
        "auto",
        "--format",
        help="json/jsonl/csv/auto（bytes 列以 base64 编码）",
    ),
    batch_size: int = typer.Option(10_000, "--batch-size", help="流式导出批大小"),
):
    """流式导出查询结果。

    数据先写入临时文件，全部成功后才替换 `--output`：查询或写入失败时
    旧输出文件保持不变，也不会提前创建 `--output` 的父目录。"""
    if batch_size <= 0:
        _fail("batch-size 必须大于 0")

    fmt = _normalize_row_format(format_, output)
    source_uri, _ = _require_source(source)
    _export_output_mode(output)
    missing_dirs = _missing_parent_dirs(output.parent)
    tmp_path: Optional[Path] = None
    rows = 0
    db = Database(source_uri)
    try:
        t = _require_table(db, table)
        batches = t.iter_select_batches(
            fields,
            where=_parse_json_or_text(where),
            order_by=order_by or None,
            limit=limit,
            batch_size=batch_size,
            to_dict=True,
        )
        # 最近的已有父目录和待建立的输出目录在同一文件系统。
        tmp_dir = missing_dirs[-1].parent if missing_dirs else output.parent
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{output.name}.",
            suffix=".tmp",
            dir=tmp_dir,
        )
        tmp_path = Path(tmp_name)
        with closing(batches), os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            rows = _write_row_batches_to_stream(stream, batches, fmt)
        mode = _export_output_mode(output)
        if mode is not None:
            # 保留既有文件权限，避免 mkstemp 的 0600 泄漏到导出结果
            os.chmod(tmp_path, mode)
        try:
            _create_dirs(missing_dirs)
            os.replace(tmp_path, output)
        except BaseException:
            _remove_empty_dirs(missing_dirs)
            raise
        tmp_path = None
    finally:
        db.close()
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass
    _echo_json({"rows": rows, "output": str(output), "batch_size": batch_size})


@app.command(name="import")
def import_data(
    source: str = typer.Option(..., "--source", "-s", help="数据库 URI 或本地路径"),
    table: str = typer.Option(..., "--table", "-t", help="表名"),
    file: Path = typer.Option(..., "--file", "-f", help="输入文件"),
    format_: str = typer.Option("auto", "--format", help="json/jsonl/csv/auto"),
    mode: str = typer.Option("append", "--mode", help="append/ignore/upsert/replace"),
    batch_size: int = typer.Option(10_000, "--batch-size", help="写入批大小"),
):
    """导入 JSON、JSONL 或 CSV 到既有表。

    中途失败时仍输出 JSON 汇总（error/rows_seen/rows_written/
    batches_committed），已提交批次不会回滚，并以退出码 1 结束。"""
    write_mode = _normalize_write_mode(mode)
    if batch_size <= 0:
        _fail("batch-size 必须大于 0")

    source_uri, _ = _require_source(source)
    db = Database(source_uri)
    rows_seen = 0
    rows_written: Optional[int] = 0
    batches_committed = 0
    failure: Optional[str] = None
    try:
        t = _require_table(db, table, for_write=True)
        table_spec = t.spec()
        if not table_spec:
            _fail(f"表无契约，无法使用 table.write(): {table}")
        fmt = _normalize_row_format(format_, file)
        for batch in _iter_row_batches(file, fmt, batch_size):
            batch = _coerce_import_batch(batch, table_spec, fmt)
            rows_seen += len(batch)
            result = t.write(batch, mode=write_mode)
            batches_committed += 1
            if result.rows_written is None:
                rows_written = None
            elif rows_written is not None:
                rows_written += result.rows_written
    except _CliFailure as exc:
        failure = exc.message
    except (IosqlError, sqlite3.Error, OverflowError, UnicodeError) as exc:
        failure = str(exc) or exc.__class__.__name__
    except OSError as exc:
        failure = f"文件系统操作失败: {exc}"
    finally:
        db.close()

    if failure is not None:
        typer.secho(failure, fg=typer.colors.RED, err=True)
        _echo_json({
            "error": failure,
            "rows_seen": rows_seen,
            "rows_written": rows_written,
            "batches_committed": batches_committed,
            "mode": write_mode,
            "batch_size": batch_size,
        })
        raise typer.Exit(EXIT_FAILURE)

    _echo_json({
        "rows_seen": rows_seen,
        "rows_written": rows_written,
        "batches_committed": batches_committed,
        "mode": write_mode,
        "batch_size": batch_size,
    })


@app.command()
def doctor(
    source: str = typer.Option(..., "--source", "-s", help="数据库 URI 或本地路径"),
    table: str = typer.Option("", "--table", "-t", help="表名，默认检查所有表"),
    fix: bool = typer.Option(False, "--fix", help="自动修复缺失主键索引"),
):
    """诊断数据库健康状态。"""
    source_uri, _ = _require_source(source)
    db = Database(source_uri)
    issues = 0
    unresolved = 0
    fixed = 0
    try:
        table_names = [table] if table else db.table_names()
        if not table_names:
            typer.echo("数据库中没有表")
            return

        for tname in sorted(table_names):
            t = _require_table(db, tname, for_write=fix)
            table_spec = t.spec()
            if not table_spec or not table_spec.primary_key:
                typer.echo(f"[{tname}] 无表契约或无主键，跳过")
                continue

            report = t.layout_report()
            typer.echo(
                f"\n[{tname}] rows={_comma(report.total_rows)}  "
                f"partitions={report.total_partitions}"
            )

            if table_spec.partition:
                typer.echo(f"  partition: {_partition_desc(table_spec.partition)}")
            else:
                typer.echo("  partition: none")

            pk = table_spec.primary_key
            missing_cols = _missing_index_columns(_missing_indexes(t, pk))
            existing_cols = [c for c in pk if c not in missing_cols]
            if existing_cols:
                parts = [f"{c} ✓" for c in existing_cols]
                if missing_cols:
                    parts += [f"{c} ✗" for c in missing_cols]
                typer.echo(f"  pk indexes: {', '.join(parts)}")
            else:
                typer.echo(f"  pk indexes: {', '.join(f'{c} ✗' for c in pk)}")

            oversized = report.oversized_partitions
            undersized = report.undersized_partitions
            avg = report.total_rows // report.total_partitions if report.total_partitions else 0

            if oversized:
                issues += 1
                unresolved += 1
                if table_spec.partition and table_spec.partition.kind == "range":
                    cur_every = int(table_spec.partition.every or 1)
                    suggestion = _suggest_range_every_down(avg, report.target_rows_per_file, cur_every)
                    estimated = avg * suggestion
                    hint = f"  (~{_comma(estimated)} 行/分区)"
                else:
                    suggestion = _suggest_period_down(avg, report.target_rows_per_file)
                    hint = ""
                suggestion_expr = table_spec.with_partition(every=suggestion).partition.to_string()
                typer.echo(
                    f"  oversized: {len(oversized)} 个分区行数过多 "
                    f"(max={_comma(report.max_rows_per_file)}, avg={_comma(avg)})"
                )
                typer.echo(_repartition_hint(source, tname, suggestion_expr, hint))
            elif undersized:
                issues += 1
                unresolved += 1
                typer.echo(
                    f"  undersized: {len(undersized)} 个分区行数不足 "
                    f"(min={_comma(report.min_rows_per_file)}, avg={_comma(avg)})"
                )
                suggestions = _undersized_repartition_suggestions(
                    table_spec,
                    report,
                    avg,
                )
                _emit_repartition_suggestions(source, tname, suggestions)
            else:
                typer.echo("  layout: ok")

            if missing_cols:
                issues += 1
                if fix:
                    for column in missing_cols:
                        t.create_index(column)
                        fixed += 1
                    remaining = _missing_indexes(t, pk)
                    if remaining:
                        unresolved += 1
                        typer.echo(f"    fix incomplete: {_missing_index_columns(remaining)}")
                    else:
                        typer.echo("    fix: ok")
                else:
                    unresolved += 1
                    for col in missing_cols:
                        typer.echo(
                            f"    → iosql index create --source {source} --table {tname} --column {col}"
                        )
    finally:
        db.close()

    if issues:
        typer.echo(f"\n发现 {issues} 个问题" + (f"，已修复 {fixed} 个索引" if fix else ""))
        raise typer.Exit(EXIT_VALIDATION_FAILED if unresolved else EXIT_OK)
    typer.echo("\n数据库健康状态正常")


@app.command()
def repartition(
    source: str = typer.Option(..., "--source", "-s", help="源数据库 URI 或本地路径"),
    table: str = typer.Option(..., "--table", "-t", help="表名"),
    partition: str = typer.Option("", "--partition", help="新分区表达式，如 duration(ts,every=1hour)、range(id,width=100000)"),
    every: str = typer.Option("", "--every", "-e", help="兼容选项：只替换旧分区粒度，推荐改用 --partition"),
    kind: str = typer.Option("", "--kind", help="兼容选项：duration / calendar / range，不指定则保持原有类型"),
    timezone: str = typer.Option("", "--timezone", help="兼容选项：新时区，不指定则保持原有时区"),
    target: str = typer.Option("", "--target", help="写入目标数据库，不修改源库"),
    target_table: str = typer.Option("", "--target-table", help="目标表名，默认同源表"),
    batch_size: int = typer.Option(10_000, "--batch-size", help="复制批大小"),
    dry_run: bool = typer.Option(False, "--dry-run", help="只输出计划，不写文件"),
    replace_source: bool = typer.Option(False, "--replace-source", help="用重分区结果替换源库；实际执行还必须 --yes"),
    backup: str = typer.Option("", "--backup", help="替换源库前备份到指定路径（默认自动生成）"),
    no_backup: bool = typer.Option(False, "--no-backup", help="替换源库时不备份"),
    yes: bool = typer.Option(False, "--yes", help="确认替换源库"),
):
    """按新分区策略重写表数据。

    指定 --target 时写入新库，不修改源库。
    指定 --replace-source 时替换源库，实际执行还必须传 --yes。"""

    if batch_size <= 0:
        _fail("batch-size 必须大于 0")
    if partition and (every or kind or timezone):
        _fail("--partition 不能与 --every/--kind/--timezone 同时使用")
    if target and replace_source:
        _fail("--target 与 --replace-source 不能同时使用")
    if not target and not replace_source:
        _fail("请提供 --target 写入新库，或提供 --replace-source 明确替换源库")
    if not replace_source and backup:
        _fail("--backup 只能与 --replace-source 同时使用")
    if not replace_source and no_backup:
        _fail("--no-backup 只能与 --replace-source 同时使用")
    if backup and no_backup:
        _fail("--backup 与 --no-backup 不能同时使用")
    if replace_source and not yes and not dry_run:
        _fail("替换源库必须同时提供 --replace-source --yes")

    source_uri, source_path = _require_source(source)
    _require_sqlite_backend(source_uri, 'repartition')
    db = Database(source_uri)
    try:
        t = _require_table(db, table)
        old_spec = t.spec()
        if not old_spec:
            _fail(f"表不存在或无契约: {table}")
        if partition:
            try:
                new_spec = old_spec.with_partition(partition=partition)
            except PartitionSpecError as exc:
                _fail(f"分区表达式错误: {exc}")
        else:
            if not old_spec.partition:
                _fail(f"表没有逻辑分区，请使用 --partition 指定新分区: {table}")
            new_spec = old_spec.with_partition(
                every=every or old_spec.partition.every,
                kind=kind or old_spec.partition.kind,
                timezone=timezone or old_spec.partition.timezone,
            )
        new_spec.force_partition = True
        # dry-run 也强制解析，避免非法 interval/timezone 预览成功、实跑才失败
        _validate_runtime_partition(new_spec)
        report = t.layout_report()
        source_tables = db.table_names()
        if replace_source and target_table and target_table != table and target_table in source_tables:
            _fail(f"目标表名会覆盖未选中的表: {target_table}")
    finally:
        db.close()

    if target:
        final_target_uri = _parse_sqlite_target_uri(target)
        final_target_path = _uri_to_path(final_target_uri)
        source_real = _real_path(source_path)
        target_real = _real_path(final_target_path)
        if target_real == source_real:
            _fail(f"--target 不能与源库相同: {final_target_path}")
        if _is_within(target_real, source_real):
            _fail(f"--target 不能位于源库内部: {final_target_path}")
    else:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        tmp_path = source_path.with_name(
            f"{source_path.name}.repartition_tmp_{stamp}_{os.getpid()}"
        )
        from .utils.uri import _typed_local_uri
        final_target_uri = _typed_local_uri('sqlite', str(tmp_path))
        final_target_path = tmp_path

    # 备份路径预检：与源库重叠会在替换阶段自毁数据
    planned_backup_path: Optional[Path] = None
    if replace_source and not no_backup:
        planned_backup_path = Path(backup) if backup else _backup_path(source_path)
        source_real = _real_path(source_path)
        backup_real = _real_path(planned_backup_path)
        if backup_real == source_real:
            _fail(f"--backup 不能与源库相同: {planned_backup_path}")
        if _is_within(backup_real, source_real):
            _fail(f"--backup 不能位于源库内部: {planned_backup_path}")
        if _is_within(source_real, backup_real):
            _fail(f"--backup 不能包含源库: {planned_backup_path}")

    source_replaced = bool(replace_source)
    plan = {
        "source_uri": source_uri,
        "source_path": str(source_path),
        "table": table,
        "target_uri": final_target_uri,
        "target_path": str(final_target_path),
        "final_uri": source_uri if source_replaced else final_target_uri,
        "final_path": str(source_path if source_replaced else final_target_path),
        "target_table": target_table or table,
        "source_replaced": source_replaced,
        "replaced_tables": [table],
        "preserved_tables": [name for name in source_tables if name != table] if source_replaced else [],
        "batch_size": batch_size,
        "old_partition": old_spec.partition.to_dict() if old_spec.partition else None,
        "new_partition": new_spec.partition.to_dict() if new_spec.partition else None,
        "old_partition_expr": (
            old_spec.partition.to_string() if old_spec.partition else None
        ),
        "new_partition_expr": (
            new_spec.partition.to_string() if new_spec.partition else None
        ),
        "source_layout": {
            "total_rows": report.total_rows,
            "total_partitions": report.total_partitions,
            "recommendation": report.recommendation,
        },
    }
    if dry_run:
        target_parent = final_target_path.parent
        if str(target_parent) and not target_parent.exists():
            _fail(f"目标父目录不存在: {target_parent}")
        _echo_json({"dry_run": True, "plan": plan})
        return

    if final_target_path.exists():
        _fail(f"目标数据库已存在: {final_target_path}")

    backup_path = None
    # 覆盖源库的整个窗口也持有独占锁，避免转换后又写入旧布局。
    with exclusive_resources((source_uri, final_target_uri), timeout=30.0):
        with Database(source_uri) as db2:
            t = _require_table(db2, table)
            start = time.monotonic()
            if source_replaced:
                if target_table and target_table != table and target_table in db2.table_names():
                    _fail(f"目标表名会覆盖未选中的表: {target_table}")
                # 完整快照保留未选中表的文件、契约和索引，只移除待重建的表。
                backup_snapshot(source_uri, final_target_path)
                _rmtree_robust(final_target_path / table)
            result = t.repartition_to(
                final_target_uri, table_name=target_table or table,
                spec=new_spec, batch_size=batch_size,
            )
            elapsed = time.monotonic() - start
        if source_replaced:
            if not no_backup:
                backup_path = planned_backup_path
                if backup_path.exists():
                    _fail(f"备份目标已存在: {backup_path}")
                backup_snapshot(source_uri, backup_path)
            publish_snapshot(final_target_uri, source_uri)
    if source_replaced:
        _rmtree_robust(final_target_path)

    _echo_json({
        "result": result.to_dict(),
        "plan": plan,
        "elapsed_seconds": round(elapsed, 3),
        "backup": str(backup_path) if backup_path is not None else None,
        "source_replaced": source_replaced,
    })


@app.command()
def backup(
    source: str = typer.Option(..., "--source", "-s", help="数据库 URI 或本地路径"),
    target: str = typer.Option("", "--target", help="备份目录，默认自动生成"),
):
    """备份 SQLite 目录库。"""
    source_uri, source_path = _require_source(source)
    _require_sqlite_backend(source_uri, 'backup')
    target_path = Path(target) if target else _backup_path(source_path)
    source_real = _real_path(source_path)
    target_real = _real_path(target_path)
    if target_real == source_real:
        _fail(f"备份目标不能与源库相同: {target_path}")
    if _is_within(target_real, source_real):
        _fail(f"备份目标不能位于源库内部: {target_path}")
    if _is_within(source_real, target_real):
        _fail(f"备份目标不能包含源库: {target_path}")
    if target_path.exists():
        _fail(f"备份目标已存在: {target_path}")
    backup_snapshot(source_uri, target_path)
    _echo_json({"source": str(source_path), "backup": str(target_path)})


@app.command()
def restore(
    backup_path: Path = typer.Option(..., "--backup", help="备份目录"),
    target: str = typer.Option(..., "--target", help="恢复目标 URI 或本地路径"),
    replace: bool = typer.Option(False, "--replace", help="覆盖已有目标"),
    yes: bool = typer.Option(False, "--yes", help="确认覆盖"),
):
    """从备份恢复 SQLite 目录库。

    覆盖恢复前会校验备份和目标的表级 manifest 或空库类型标记，
    并拒绝根/家目录、符号链接、以及与备份互相包含的路径。复制成功后
    通过物理代际指针统一发布；已决定提交的中断由下一次操作恢复。"""
    if not backup_path.exists() or not backup_path.is_dir():
        _fail(f"备份目录不存在: {backup_path}")
    if backup_path.is_symlink():
        _fail(f"备份目录是符号链接，拒绝使用: {backup_path}")

    target_uri = _parse_sqlite_target_uri(target)
    target_path = _uri_to_path(target_uri)
    backup_real = _real_path(backup_path)
    target_real = _real_path(target_path)
    target_exists = target_path.exists()

    # 特殊路径/符号链接优先于重叠检查，保证根/家目录给出明确拒绝原因
    if target_path.is_symlink():
        _fail(f"目标路径是符号链接，拒绝覆盖: {target_path}")
    if target_exists and target_real in _special_paths():
        _fail(f"拒绝覆盖特殊路径: {target_path}")

    # backup 与 target 重叠会在删除/复制阶段自毁唯一副本，双向拒绝
    if backup_real == target_real:
        _fail(f"备份目录与恢复目标相同，拒绝恢复: {target_path}")
    if _is_within(target_real, backup_real):
        _fail(f"恢复目标不能位于备份目录内部: {target_path}")
    if _is_within(backup_real, target_real):
        _fail(f"备份目录不能位于恢复目标内部: {target_path}")

    from .utils.uri import _typed_local_uri
    backup_uri = _typed_local_uri('sqlite', str(backup_path.resolve()))
    with exclusive_resources((backup_uri, target_uri), timeout=30.0):
        # 路径检查到加锁之间目标可能被创建；必须在独占范围重新检查授权。
        target_exists = target_path.exists()
        if not _is_iosql_like_database(backup_path):
            _fail(f"备份目录不是完整的 iosql 库，拒绝恢复: {backup_path}")

        if target_exists:
            if not replace or not yes:
                _fail("目标已存在，覆盖恢复必须同时提供 --replace --yes")
            if not target_real.is_dir():
                _fail(f"覆盖目标不是目录，拒绝删除: {target_path}")
            if not _is_iosql_like_database(target_real):
                _fail(
                    "目标目录不像 iosql 库（manifest 或分区文件无效），"
                    f"拒绝覆盖: {target_path}"
                )

        target_parent = target_path.parent
        if str(target_parent) and not target_parent.exists():
            _fail(f"目标父目录不存在: {target_parent}")

        publish_snapshot(backup_uri, target_uri)

    _echo_json({"backup": str(backup_path), "target": str(target_path)})


@app.command()
def web(
    source: str = typer.Option(..., "--source", "-s", help="数据库 URI 或本地路径"),
    write: bool = typer.Option(False, "--write", help="开启可修改模式（默认只读）"),
    host: str = typer.Option("127.0.0.1", "--host", help="服务绑定地址"),
    allowed_host: Optional[List[str]] = typer.Option(None, "--allowed-host", help="允许访问的具体 Host，可重复；绑定 0.0.0.0 时必填"),
    port: int = typer.Option(8686, "--port", help="服务端口"),
    no_browser: bool = typer.Option(False, "--no-browser", help="启动后不自动打开浏览器"),
):
    """启动本地 Web 管理台。"""
    source_uri, _ = _require_source(source)

    # 惰性导入：Web 依赖属于 [web] extra（旧名 [ui] 仍可用），未安装时给出安装指引
    try:
        from iosql.web import create_app
        import uvicorn
    except ImportError:
        _fail('Web 依赖未安装，请先执行: pip install "iosql[web]"')

    mode = "write" if write else "readonly"
    hosts = list(allowed_host or [])
    if host == "0.0.0.0" and not hosts:
        raise typer.BadParameter("绑定 0.0.0.0 时须提供 --allowed-host 具体访问地址")
    if host not in ("127.0.0.1", "localhost", "::1", "[::1]", "0.0.0.0"):
        hosts.append(host)
    web_app = create_app(source_uri, mode=mode, allowed_hosts=hosts)
    url = f"http://{host}:{port}"
    mode_label = "WRITABLE" if write else "READ-ONLY"
    typer.secho(f"iosql Web: {url} ({mode_label})", fg=typer.colors.GREEN)
    if host not in ("127.0.0.1", "localhost", "::1", "[::1]"):
        typer.secho(
            f"警告: 绑定 {host} 会暴露到网络；UI 定位为本机 localhost 工具，"
            "请勿暴露公网，尤其不要在 --write 模式下这样做。",
            fg=typer.colors.YELLOW,
        )
    if not no_browser:
        # 延迟打开浏览器，等 uvicorn 完成监听
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    uvicorn.run(web_app, host=host, port=port)


@app.command("ui", deprecated=True)
def ui(
    source: str = typer.Option(..., "--source", "-s", help="数据库 URI 或本地路径"),
    write: bool = typer.Option(False, "--write", help="开启可修改模式（默认只读）"),
    host: str = typer.Option("127.0.0.1", "--host", help="服务绑定地址"),
    allowed_host: Optional[List[str]] = typer.Option(None, "--allowed-host", help="允许访问的具体 Host，可重复"),
    port: int = typer.Option(8686, "--port", help="服务端口"),
    no_browser: bool = typer.Option(False, "--no-browser", help="启动后不自动打开浏览器"),
):
    """[已更名] 旧入口，等价于 iosql web。"""
    typer.secho(
        "提示: `iosql ui` 已更名为 `iosql web`，本别名将在未来版本移除。",
        fg=typer.colors.YELLOW,
    )
    web(
        source=source, write=write, host=host, allowed_host=allowed_host,
        port=port, no_browser=no_browser,
    )


@index_app.command("list")
def index_list(
    source: str = typer.Option(..., "--source", "-s", help="数据库 URI 或本地路径"),
    table: str = typer.Option(..., "--table", "-t", help="表名"),
):
    """列出当前生效的物理分区文件上的索引。"""
    source_uri, _ = _require_source(source)
    with Database(source_uri) as db:
        parts = _index_report(_require_table(db, table))
    _echo_json({"table": table, "parts": parts})


@index_app.command("check")
def index_check(
    source: str = typer.Option(..., "--source", "-s", help="数据库 URI 或本地路径"),
    table: str = typer.Option(..., "--table", "-t", help="表名"),
):
    """检查主键索引是否完整。"""
    source_uri, _ = _require_source(source)
    db = Database(source_uri)
    try:
        table_obj = _require_table(db, table)
        table_spec = table_obj.spec()
        if not table_spec or not table_spec.primary_key:
            _fail(f"表无契约或无主键: {table}")
        missing = _missing_indexes(table_obj, table_spec.primary_key)
    finally:
        db.close()

    _echo_json({"table": table, "missing": missing})
    if missing:
        raise typer.Exit(EXIT_VALIDATION_FAILED)


@index_app.command("create")
def index_create(
    source: str = typer.Option(..., "--source", "-s", help="数据库 URI 或本地路径"),
    table: str = typer.Option(..., "--table", "-t", help="表名"),
    column: str = typer.Option(..., "--column", "-c", help="列名"),
    order: str = typer.Option("asc", "--order", help="asc/desc"),
):
    """为表的所有物理分区文件创建列索引。"""
    order_value = str(order or "asc").lower()
    if order_value not in ["asc", "desc"]:
        _fail("order 必须是 asc 或 desc")
    source_uri, _ = _require_source(source)
    db = Database(source_uri)
    try:
        table_obj = _require_table(db, table, for_write=True)
        table_spec = table_obj.spec()
        if table_spec:
            valid_columns = set(table_spec.columns or {})
            valid_columns.update(table_spec.primary_key or [])
            if table_spec.order_key:
                valid_columns.add(table_spec.order_key)
            if column not in valid_columns:
                preview = ", ".join(sorted(str(item) for item in valid_columns)[:10])
                _fail(f"列不存在: {column}（可用列: {preview}）")
        table_obj.create_index(column, order=order_value)
    finally:
        db.close()
    _echo_json({"table": table, "column": column, "order": order_value, "created": True})


@index_app.command("drop")
def index_drop(
    source: str = typer.Option(..., "--source", "-s", help="数据库 URI 或本地路径"),
    table: str = typer.Option(..., "--table", "-t", help="表名"),
    column: str = typer.Option(..., "--column", "-c", help="列名"),
):
    """删除表的所有物理分区文件上的列索引。"""
    source_uri, _ = _require_source(source)
    db = Database(source_uri)
    try:
        dropped = _require_table(db, table, for_write=True).drop_index(column)
    finally:
        db.close()
    _echo_json({"table": table, "column": column, "dropped": dropped})


# 所有命令注册完成后统一安装错误守卫
_install_error_guards(app)
_install_error_guards(index_app)


if __name__ == "__main__":
    app()

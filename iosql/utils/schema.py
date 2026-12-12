import re
from typing import Dict, Tuple, Optional, Union
from urllib.parse import parse_qsl, unquote, urlsplit

__all__ = ['parse_db_schema']

def _raise_if_not(flag: bool, schema: Optional[str], uri: str) -> None:
    """Raise ValueError if flag is False.
    
    Args:
        flag: Boolean flag to check
        schema: Database schema name (can be None)
        uri: URI string for error message
    
    Raises:
        ValueError: If flag is False
    """
    if not flag:
        raise ValueError(f'{schema}: BadSchemaURI: {uri}')


def _parse_user_pass(user_pass: str) -> Tuple[str, Optional[str]]:
    """Parse username and password from user:pass format.
    
    Args:
        user_pass: String in format 'user:password' or 'user'
    
    Returns:
        Tuple of (username, password). Password is None if not provided.
    """
    parts = user_pass.split(':', 1)  # Split only on first ':'
    user = parts[0]
    password = parts[1] if len(parts) > 1 else None
    return user, password


def _parse_host_port_db(host_port_db: str) -> Tuple[Optional[str], Optional[int], Optional[str]]:
    """Parse host, port, and database from host:port/db format.
    
    Args:
        host_port_db: String in format 'host:port/db'
    
    Returns:
        Tuple of (host, port, db). All can be None if parsing fails.
    """
    # Use more efficient regex pattern
    match = re.match(r'^([^:]+):(\d+)/(.+)$', host_port_db)
    if match:
        host, port_str, db = match.groups()
        return host, int(port_str), db
    return None, None, None


def split_postgresql_uri(uri):
    """按 libpq 的先后顺序分离用户信息、原始位置和查询串，保留百分号编码。"""
    detail = uri.strip().split('://', 1)[1]
    # 第一个斜杠前的 @ 结束用户信息，密码中可能有 ? 或 #。
    auth = ''
    if '@' in detail.partition('/')[0]:
        userinfo, _, detail = detail.partition('@')
        auth = userinfo + '@'
    location, _, query = detail.partition('?')
    return auth, location, query


def _parse_postgresql_uri(uri):
    """优先使用 libpq 的 URI 规则。无驱动时仍可离线解析预览中的显式位置。"""
    try:
        from psycopg2 import ProgrammingError
        from psycopg2.extensions import parse_dsn
    except ImportError:
        try:
            auth, location, query = split_postgresql_uri(uri)
            parsed = urlsplit('postgresql://' + location, allow_fragments=False)
            fields = {'host': parsed.hostname, 'port': parsed.port, 'dbname': parsed.path[1:]}
            if auth:
                fields['user'], sep, password = auth[:-1].partition(':')
                if sep:
                    fields['password'] = password
            options = {name: unquote(str(value)) for name, value in fields.items() if value is not None}
            options.update(parse_qsl(query.replace('+', '%2B'), keep_blank_values=True, strict_parsing=True))
        except ValueError:
            raise ValueError('postgresql: BadSchemaURI') from None
    else:
        try:
            options = parse_dsn(uri)
        except ProgrammingError:
            raise ValueError('postgresql: BadSchemaURI') from None
    options['db'] = options.get('dbname')
    port = options.get('port')
    if isinstance(port, str) and port.isdigit():
        options['port'] = int(port)
    options.setdefault('version', '1')
    return options


def parse_db_schema(uri: str) -> Tuple[str, Dict[str, Union[str, int, bool, None]]]:
    """Parse database schema URI into schema type and options.
    
    Supported formats:
    - sqlite3:///home/lsl/database/astock
    - mysql://root:password@localhost:6379/astock
    - redis://:password@localhost:6379/0
    - redis://localhost:6379/0
    
    Args:
        uri: Database URI string
    
    Returns:
        Tuple of (schema_type, options_dict)
    
    Raises:
        ValueError: If URI format is invalid
    """
    uri = uri.strip()
    if uri.startswith(('postgresql://', 'iosql+postgresql://')):
        return 'postgresql', _parse_postgresql_uri(uri.removeprefix('iosql+'))

    # Parse version parameter
    encoded_local_path = False
    if '?' in uri:
        uri, version_part = uri.strip().split('?', 1)
        if version_part == 'iosql_path_encoding=percent':
            encoded_local_path = True
            version = '1'
        elif '=' in version_part:
            version = version_part.split('=', 1)[1]
        else:
            version = '1'
    else:
        version = '1'
    
    uri = uri.strip()
    # 保留本地根路径的分隔符；直接 rstrip('/') 会把 sqlite:/// 变为 sqlite:。
    scheme_and_detail = uri.split('://', 1)
    if len(scheme_and_detail) != 2 or scheme_and_detail[1].strip('/'):
        uri = uri.rstrip('/')
    options = {'version': version}
    
    # Split schema and detail parts
    parts = uri.split('://', 1)
    _raise_if_not(len(parts) == 2, None, uri)
    schema, detail = parts
    # iosql+ 前缀只声明使用 iosql 接口，不改变底层连接协议。
    if schema.startswith('iosql+'):
        schema = schema[len('iosql+'):]
    if encoded_local_path:
        _raise_if_not(schema in ('sqlite', 'sqlite3', 'parquet'), schema, uri)
        detail = unquote(detail)

    # Parse based on schema type
    if schema == 'mysql':
        if '@' in detail:
            auth_part, host_part = detail.split('@', 1)
            options['user'], options['password'] = _parse_user_pass(auth_part)
        else:
            host_part = detail
            options['user'] = None
            options['password'] = None

        host, port, db = _parse_host_port_db(host_part)
        _raise_if_not(host is not None and port is not None and db is not None, schema, uri)
        options.update({'host': host, 'port': port, 'db': db})

    elif schema == 'redis':
        # Handle both with and without authentication
        if '@' in detail:
            auth_part, host_part = detail.split('@', 1)
            _, password = _parse_user_pass(auth_part)
            options['password'] = password
        else:
            host_part = detail
            options['password'] = None
        
        host, port, db = _parse_host_port_db(host_part)
        _raise_if_not(host is not None and port is not None and db is not None, schema, uri)
        options.update({'host': host, 'port': port, 'db': int(db)})
        
    elif schema in ('sqlite', 'sqlite3', 'parquet'):
        # 兼容 sqlite3://:memory:、sqlite3:///:memory:（标准形式）与 sqlite3://:memory
        if detail.lstrip('/') in (':memory', ':memory:'):
            _raise_if_not(schema != 'parquet', schema, uri)
            options['memory'] = True
        else:
            options['memory'] = False
            if detail and not detail.strip('/'):
                options.update({'path': '/', 'db': ''})
                return schema, options
            # Split path and database name
            last_slash = detail.rfind('/')
            if last_slash == -1:
                options['path'] = ''
                options['db'] = detail
            else:
                options['path'] = detail[:last_slash]
                options['db'] = detail[last_slash + 1:]
    else:
        _raise_if_not(False, schema, uri)  # Unknown schema

    return schema, options


def _test_parse_db_schema() -> None:
    """Test function for parse_db_schema with various URI formats."""
    test_cases = [
        'redis://:password@localhost:6379/0',
        'redis://localhost:6379/0',
        'mysql://user:password@localhost:6379/astock',
        'sqlite3:///home/lsl/database/astock',
        'sqlite3://./database/astock',
        'sqlite3:///home/lsl/database/astock?version=2',
        'sqlite3://:memory',
    ]
    
    for uri in test_cases:
        try:
            schema, options = parse_db_schema(uri)
            print(f'URI: {uri}')
            print(f'Schema: {schema}, Options: {options}')
            print('-' * 50)
        except ValueError as e:
            print(f'Error parsing {uri}: {e}')


if __name__ == '__main__':
    _test_parse_db_schema()

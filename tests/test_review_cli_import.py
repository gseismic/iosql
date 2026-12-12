"""导出文件可直接回读，读入或写入失败时保留可核对的批次摘要。"""

import csv
import json

import pytest

from iosql import Database
from iosql.cli import app


def test_csv_roundtrip_large_fields_restores_parser_limit(tmp_path, invoke_separate):
    uri = f'sqlite://{tmp_path / "db"}'
    columns = {'id': 'integer', 'payload': 'blob', 'label': 'text'}
    row = {'id': 1, 'payload': b'\xff\x00' * 50000, 'label': '"多行\n' * 40000}
    with Database(uri) as db:
        db.table('source', pk='id', columns=columns).write(row)
        db.table('target', pk='id', columns=columns).write({'id': 0})

    path = tmp_path / 'data.csv'
    result = invoke_separate(app, 'export', '-s', uri, '-t', 'source', '-o', path)
    assert result.exit_code == 0, result.output
    limit = csv.field_size_limit()
    result = invoke_separate(app, 'import', '-s', uri, '-t', 'target', '-f', path)
    assert result.exit_code == 0, result.output
    assert csv.field_size_limit() == limit
    with Database(uri) as db:
        assert db.table('target').select(order_by='id')[-1] == row


@pytest.mark.parametrize('data, committed', [
    (b'id,v,v\n1,keep,lost\n', 0),
    (b'id,v\n1,\xff\n', 0),
    (b'id,v\n1,ok\n2,"unfinished\n', 1),
    (b'id,v\n1,ok\n1,duplicate\n', 1),
    (b'id,v\n1,ok\n99999999999999999999,overflow\n', 1),
])
def test_import_failure_reports_committed_batches(tmp_path, invoke_separate, data, committed):
    uri = f'sqlite://{tmp_path / "db"}'
    with Database(uri) as db:
        db.table('records', pk='id', columns={'id': 'integer', 'v': 'text'}).write({'id': 0})
    path = tmp_path / 'data.csv'
    path.write_bytes(data)
    limit = csv.field_size_limit()
    result = invoke_separate(app, 'import', '-s', uri, '-t', 'records', '-f', path, '--batch-size', 1)
    assert result.exit_code == 1
    assert csv.field_size_limit() == limit
    summary = json.loads(result.stdout)
    assert summary['error'] and summary['error'] in result.stderr
    assert summary['batches_committed'] == summary['rows_written'] == committed
    with Database(uri) as db:
        assert db.table('records').select(order_by='id') == [
            {'id': 0, 'v': None}, {'id': 1, 'v': 'ok'},
        ][:1 + committed]

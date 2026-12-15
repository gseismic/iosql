"""在临时 SQLite 库上对照有序限量读取和 Web 首页，逐次核对结果。"""

import argparse
import gc
import json
import statistics
import tempfile
import time
import tracemalloc
from pathlib import Path

from iosql import Database, Partition, Segment


def measure(name, read, expected, repeats):
    # 本用例第一次调用；前面的写入和其他用例可能已预热系统缓存。
    start = time.perf_counter_ns()
    result = read()
    first_ms = (time.perf_counter_ns() - start) / 1_000_000
    if result != expected:
        raise RuntimeError(f'{name} 预热结果与全局排序不符')
    samples = []
    for _ in range(repeats):
        start = time.perf_counter_ns()
        result = read()
        samples.append((time.perf_counter_ns() - start) / 1_000_000)
        if result != expected:
            raise RuntimeError(f'{name} 结果与全局排序不符')
    # 单独测 Python 分配峰值，避免跟踪开销影响延迟统计。
    gc.collect()
    tracemalloc.start()
    try:
        if read() != expected:
            raise RuntimeError(f'{name} 内存测试结果与全局排序不符')
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    print(json.dumps(dict(case=name, first_ms=round(first_ms, 3), median_ms=round(statistics.median(samples), 3),
                          peak_mib=round(peak / 1024**2, 3))), flush=True)


def benchmark(uri, args):
    rows = [{'ts': i, 'id': i, 'v': i * 309 % 317, 'text': 'a' * 256}
            for i in range(args.files * args.rows)]
    expected = {'ts': rows[:args.limit], 'ts desc': rows[::-1][:args.limit],
                'v desc, ts': sorted(rows, key=lambda r: (-r['v'], r['ts']))[:args.limit]}
    layouts = {'flat': dict(partition=Partition.range('ts', args.rows)),
               'seg': dict(segment=Segment.rows(max_rows=args.rows))}
    if args.layout:
        layouts = {args.layout: layouts[args.layout]}
    pk = ['id', 'ts'] if args.time_last_pk else ['ts', 'id']
    with Database(uri) as db:
        for name, layout in layouts.items():
            table = db.table(name, pk=pk, **layout,
                             columns={'ts': 'integer', 'id': 'integer', 'v': 'integer', 'text': 'text'})
            table.write(rows)
            for order, page in expected.items():
                measure(f'select.{name}.{order}', lambda: table.select(order_by=order, limit=args.limit),
                        page, args.repeats)
    if args.web:
        from fastapi.testclient import TestClient
        from iosql.web import create_app

        with TestClient(create_app(uri, 'readonly'), base_url='http://127.0.0.1') as client:
            def read_page():
                response = client.post(f'/api/table/{name}/rows', json={'order_by': order, 'limit': args.limit})
                response.raise_for_status()
                return response.json()['rows']

            for name in layouts:
                for order in ('ts', 'ts desc'):
                    measure(f'web.{name}.{order}', read_page, expected[order], args.repeats)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--files', type=int, default=48)
    parser.add_argument('--rows', type=int, default=300)
    parser.add_argument('--limit', type=int, default=200)
    parser.add_argument('--repeats', type=int, default=5)
    parser.add_argument('--layout', choices=['flat', 'seg'], help='仅测试按时间分区或仅按行数分段的布局')
    parser.add_argument('--time-last-pk', action='store_true', help='使用 (id, ts) 主键，按 ts 排序需要额外排序')
    parser.add_argument('--web', action='store_true', help='附加 Web 请求测试，需要安装 UI 依赖和 httpx')
    args = parser.parse_args()
    if min(args.files, args.rows, args.limit, args.repeats) < 1 or (args.web and args.limit > 5000):
        parser.error('文件数、行数、页大小及重复次数必须为正数，Web 页大小上限为 5000')
    with tempfile.TemporaryDirectory(prefix='iosql-pages-') as root:
        benchmark(f'sqlite://{Path(root) / "db"}', args)


if __name__ == '__main__':
    main()

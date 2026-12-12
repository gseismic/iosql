"""测量 PostgreSQL 已有分区上的写入校验。仅对显式提供的专用测试库运行。"""

import argparse
import json
import os
import statistics
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from itertools import chain

import psycopg2
from psycopg2 import sql

from iosql import Database, Partition
from iosql.migration_postgresql import _stage_uri


DAY = 86_400_000


def benchmark(uri, parts, repeats):
    contract = dict(pk=['ts'], partition=Partition.duration('ts', every='1day'),
                    columns={'ts': 'integer', 'value': 'integer'})
    name = 'ticks_' + str(parts)
    with Database(uri) as db:
        table = db.table(name, **contract)
        table.write([{'ts': i * DAY, 'value': 0} for i in range(parts)])
        expected = parts
        for workers, batch in [(1, 1), (1, 64), (2, 1)]:
            barrier = threading.Barrier(workers)
            offset = expected

            def writer(worker):
                # 每个线程使用独立会话，计时只覆盖写入，预热后再同步起跑。
                samples = []
                with Database(uri) as instance:
                    target = instance.table(name, **contract)
                    for step in range(repeats + 1):
                        start = offset + 1 + (step * workers + worker) * batch
                        rows = [{'ts': (i % parts) * DAY + i, 'value': i}
                                for i in range(start, start + batch)]
                        if step == 1:
                            barrier.wait(timeout=30)
                        begin = time.perf_counter_ns()
                        target.write(rows)
                        if step:
                            samples.append((time.perf_counter_ns() - begin) / 1_000_000)
                return samples

            with ThreadPoolExecutor(max_workers=workers) as pool:
                timings = list(chain.from_iterable(pool.map(writer, range(workers))))
            expected += (repeats + 1) * workers * batch
            with table.connect().cursor() as cursor:
                cursor.execute(sql.SQL('SELECT count(*), sum(value) FROM {}').format(sql.Identifier(name)))
                count, total = cursor.fetchone()
            if count != expected or total != sum(range(parts + 1, expected + 1)):
                raise RuntimeError('写入后的行数或数值合计不符')
            yield {'parts': parts, 'workers': workers, 'batch': batch, 'samples': len(timings),
                   'median_ms': round(statistics.median(timings), 3)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repeats', type=int, default=15)
    args = parser.parse_args()
    base = os.environ.get('POSTGRES_DSN')
    if not base or not 1 <= args.repeats <= 10000:
        parser.error('请显式设置专用测试库 POSTGRES_DSN，repeats 范围为 1 到 10000')
    schema = 'iosql_bench_' + uuid.uuid4().hex
    with closing(psycopg2.connect(base)) as conn, conn.cursor() as cursor:
        conn.autocommit = True
        cursor.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
        try:
            for parts in (1, 100, 500):
                for result in benchmark(_stage_uri(base, schema), parts, args.repeats):
                    print(json.dumps(result), flush=True)
        finally:
            cursor.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))


if __name__ == '__main__':
    main()

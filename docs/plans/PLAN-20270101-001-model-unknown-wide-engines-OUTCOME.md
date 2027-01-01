# 三引擎宽表读写优化结果

创建于 2027-01-01 09:29（Asia/Shanghai）。Codex，基于 GPT-6，环境未提供精确模型 ID。WORKTREE 基准为 `980b1a3482b045fb3e63205f49571edeb9cfbe8e`，对应[计划](PLAN-20270101-001-model-unknown-wide-engines.md)。下列实现、基准、测试、说明和计划索引尚未提交。

## 完成范围

- SQLite 在连接池初始化时优先设置显式页大小，保留其他配置的相对顺序，见 `iosql/utils/mysqlite/connection_pool.py:372-381`。普通数字按声明检查，分段只求统计列交集，同序字典直接取值，原生参数减少转换，见 `iosql/engines/sqlite/table.py:1252-1270,3198-3208` 和 `iosql/utils/mysqlite/sql.py:77-86,217-223`。
- Parquet 无 Arrow 时把兼容的数值列编码成列表文本参数，由 DuckDB 显式转换。批内主键唯一且类型兼容的 ignore 复用列式路径，继续检查存量冲突，见 `iosql/engines/parquet/_bulk.py:49-90`、`iosql/engines/parquet/table.py:423-440`。
- PostgreSQL 非分区写入复用列并集，按页提取参数并复用等长 SQL，保留分区各自列序和整批事务，见 `iosql/engines/postgresql/table.py:840,878,1014-1089`。
- `benchmarks/benchmark_wide_backends.py` 增加列数和 SQLite 页大小选项，核验首个数据文件页大小，示例见 `README.md` 大批量写入性能一节。

## 同机临时库对照

合成数据均预先生成，写入只计 write 调用。不同实验使用不同环境和负载，各组内部比较。耗时为中位数，机器有其他并发任务。

| 场景 | 对照 | 优化后 |
| --- | ---: | ---: |
| SQLite 200 列 × 2,000 行，含 NumPy，预热后 3 次 | 685.08 ms | 248.43 ms |
| 同上，无 NumPy | 299.39 ms | 194.87 ms |
| SQLite 500 列 × 2,000 行全扫，4 KiB 与 8 KiB 各 3 次 | 1.129 s | 0.242 s |
| 同上数据文件大小，十进制 MB | 9.30 | 16.50 |
| Parquet 100 列 × 512 行 append，DuckDB 1.5.6 无 pandas 和 Arrow，3 次 | 6.600 s | 0.148 s |
| PostgreSQL 200 列 × 10,000 行，模拟游标参数准备峰值，tracemalloc | 18,132,424 B | 998,534 B |
| 同上准备 CPU 时间，预热后 5 次 | 257.79 ms | 93.23 ms |
| PostgreSQL 17.9 真实 append，200 列 × 1,200 行，预热后交错 6 次 | 956.69 ms | 969.19 ms |

SQLite 读对照使用本轮连接池与同一基准，依次读取全部列和 4 列，读取批量 1,000，主键统计，温缓存。页大小需要显式选择。Parquet 同规模无重键 ignore 原先触发 DuckDB 256 MB 限额，本次 0.140 s，校验全量返回。PostgreSQL 首轮并行时 append 各 3 次为 779.35 和 939.71 ms，upsert 为 1248.63 和 1131.26 ms。复测单独交错执行基线和工作区写入方法，核对行数和末行，未确认端到端吞吐提升。

## 验证与边界

- 系统 Python 3.12.8 分组运行 pytest。SQLite 引擎、mysqlite 连接池与一致性、批次推断、统计和投影等 286 通过、11 项旧接口跳过。PostgreSQL 17 独立实例、Parquet、迁移和分区等 360 通过。另跑三个写入新文件和 SQLite 升级回归 53 通过。合计 699 通过，11 跳过，未跑全仓。临时 PG 实例已关闭。
- 新增 `tests/engines/sqlite/test_page_size.py`、`tests/test_sqlite_wide_writes.py`、`tests/test_parquet_wide_write.py`、`tests/engines/postgresql/test_wide_write.py` 共 13 项，末轮全部通过。页大小三项先在基线上失败。DuckDB 1.3.2、1.5.6 对 10,003 个数值与空值的列表转换复核通过，含负零。64 列基准 CLI 双后端冒烟、Ruff F/E9 与 git diff --check 通过。
- 按实测取舍，未自动放大新文件页大小，未改变旧库。Parquet 批内重键的 ignore、replace 和不能证明等价的类型保留原路径，不外推加速比例。严格列校验微基准收益不稳定，保留原实现。未使用真实业务数据，未验证冷盘和 Windows。未新增需跨任务跟踪的已确认问题。

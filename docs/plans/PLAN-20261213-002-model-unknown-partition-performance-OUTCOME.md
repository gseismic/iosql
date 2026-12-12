# 分区读写性能复查结果

创建时间为 2026-12-13 05:55（Asia/Shanghai）。执行者为 Codex，环境说明基于 GPT-6，精确模型 ID 未提供。基准提交为 `f8b55af9faf949c5bfbda17e131f08c404432738`，范围与验收方式见[计划](PLAN-20261213-002-model-unknown-partition-performance.md)。本机临时库的测量用于定位开销，不能直接推算生产吞吐。

## PostgreSQL 分区校验

2026-12-13 05:58（Asia/Shanghai），同一执行者。WORKTREE，提交前基准为 `f8b55af9faf949c5bfbda17e131f08c404432738`。修改 `iosql/engines/postgresql/table.py`、`tests/test_partition_integrity_postgresql.py` 和 `benchmarks/benchmark_partition_validation.py`，完成 [TD-20261105-1817-001](../todos/TD-20261105-1817-001-pg-partition-validation-performance.md)。写入每次都在事务和父表锁内查询完整目录，仅对内置 BIGINT duration/range 比较本次契约、schema、名称和每条边界表达式。相同才复用上一份只读解析结果。多分区写入按边界集合查找，减少重复扫描和父表摘要查询。日历修复继续逐次重新校验。目录读取成本仍随分区数增长。

在本机 PostgreSQL 14.19 上用 `python -m benchmarks.benchmark_partition_validation --repeats 25` 的同一脚本，分别加载基线和本次代码。以新、旧、旧、新顺序对照。每个会话预热一次，每次写入计时，核对行数和数值合计。下表是每个版本两轮中位数的均值，单位为毫秒。共享主机负载有波动，100 分区批量场景第一轮曾慢于基线。

| 分区数 | 单行前 → 后 | 64 行前 → 后 | 双会话单行前 → 后 |
| --- | --- | --- | --- |
| 1 | 5.528 → 4.795 | 6.801 → 5.778 | 9.232 → 8.066 |
| 100 | 9.464 → 7.357 | 36.621 → 34.131 | 16.904 → 12.652 |
| 500 | 24.014 → 13.216 | 65.005 → 42.477 | 46.288 → 27.405 |

复用断言在修复前失败。修复后 PostgreSQL 引擎、分区完整性、安全迁移和模拟驱动共 230 项通过，覆盖同名同 OID 重挂、外部 DDL、独立实例、回滚、历史日历和权限。Ruff 和差异检查通过。

## SQLite 与 Parquet 有序限量查询

2026-12-13 06:08（Asia/Shanghai），同一执行者。WORKTREE，提交前基准为 `928afd76716a0966bca7964d8a5673787391cb94`。修改 `iosql/engines/sqlite/table.py`、`iosql/utils/mysqlite/table.py`、`tests/test_plan062_sqlite.py`、`tests/test_ordered_page_cost.py` 和 `benchmarks/benchmark_ordered_page.py`。归并阶段最多保留两页候选行，使用原文件序号处理并列。SQLite 在单个连接内逐行读到无法进入结果的位置，Parquet 每文件仍按下推的 LIMIT 读取。改用已有编译路径，按执行游标核对各文件的下推 SQL。OR 查询遇到缺少 data 表的已登记分区时报告损坏路径，避免返回部分结果。

基线的 12 文件、每页 20 行用例在升降序均计算 240 次排序键，修改后不超过 31 次。缺表回归在修改前 3 项失败，覆盖旧版静默跳过和暴露底层异常。修改后目录引擎、连接管理、投影和资源等专项 631 项通过、12 项跳过。另补充逆向访问文件时 NOCASE 并列顺序用例，与下推专项合计 55 项通过、1 项跳过，与前一批有重叠。Ruff 和差异检查通过。

同一脚本 `python -m benchmarks.benchmark_ordered_page --repeats 5` 对照原基线与本次代码。临时 SQLite 库，48 个文件各 300 行，取 200 行，预热后取中位数。Python 分配峰值另用 tracemalloc 单次测量，不包含原生库与系统缓存。每次按内容和顺序核对结果。

| 布局与排序 | 中位耗时前 → 后（ms） | Python 峰值前 → 后（MiB） |
| --- | --- | --- |
| 分区 ts 升序 | 175.469 → 143.633 | 5.976 → 0.414 |
| 分区 ts 降序 | 178.758 → 141.721 | 6.053 → 0.437 |
| 分区 v 降序、ts 升序 | 229.181 → 180.255 | 6.665 → 0.688 |
| 分段 ts 升序 | 176.725 → 141.212 | 5.981 → 0.539 |
| 分段 ts 降序 | 189.089 → 148.728 | 6.056 → 0.546 |
| 分段 v 降序、ts 升序 | 234.193 → 169.906 | 6.667 → 0.795 |

一次分区升序剖析中 48 次连接创建和关闭约占 120 ms，说明剩余成本主要来自连接周转。仍按原有预算逐文件核对，不根据推算的文件范围跳过历史数据。

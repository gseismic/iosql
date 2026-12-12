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

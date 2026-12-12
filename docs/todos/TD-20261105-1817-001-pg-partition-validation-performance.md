# TD-20261105-1817-001：评估 PostgreSQL 分区契约校验的写入开销

- 创建时间：2026-11-05 18:17（Asia/Shanghai）
- 模型：Codex，环境说明其基于 GPT-6；未提供可核实的实际模型 ID。
- 初始状态：待评估。
- 来源：本次分区正确性修复及性能复核，用户要求检查分区优化项。
- 建立版本：`WORKTREE`，当前基准提交 `35275e989349ce55a65268f0da6d5fbb5c3300b9`；相关未提交文件为 `iosql/engines/postgresql/table.py`、`iosql/migration_postgresql.py`、`tests/test_partition_integrity_postgresql.py` 和本次计划及设计。工作区尚未固定为提交。

## 2026-11-05 18:17 提出

当前 PostgreSQL 写入在事务和表锁中读取并校验现有原生子分区边界，以阻止不同实例或外部 DDL 造成混合布局。该检查需要遍历子分区；在本机临时 PostgreSQL 18 中，分别预建 1、100、500 个分区后测量各 15 次单行写入，耗时中位数约为 0.81、1.67、5.85 毫秒。该结果仅用于暴露增长趋势，不能外推为生产吞吐指标。

目标是评估减少重复目录扫描的可能性，例如具备可靠失效条件的布局版本或缓存；不能仅依赖进程内缓存而漏掉其他实例和外部 DDL。价值是降低高分区数、小批量写入时的开销，同时保留当前防止错误路由的保护。优先级待评估。

完成标准：比较有代表性的分区数、写入批量与并发场景，记录改进前后耗时；验证多个实例、外部 DDL、事务回滚、历史布局及权限异常时仍能发现不兼容分区；说明缓存失效、兼容性和测试环境。此条目是待评估建议，不代表已决定采用具体方案。

## 2026-12-13 05:58 完成隔离实例对照评估

Codex（基于 GPT-6，精确模型 ID 未提供），时间均为 Asia/Shanghai。状态由“待评估”变为“已完成”。用户本轮要求继续复查和优化性能。验证版本为 WORKTREE，基准 `f8b55af9faf949c5bfbda17e131f08c404432738`，改动为 `iosql/engines/postgresql/table.py`、`benchmarks/benchmark_partition_validation.py` 和 `tests/test_partition_integrity_postgresql.py`。详见 `docs/plans/PLAN-20261213-002-model-unknown-partition-performance.md` 与 `docs/plans/PLAN-20261213-002-model-unknown-partition-performance-OUTCOME.md`。

在 PostgreSQL 14.19 的 1、100 和 500 个预建日分区上比较单行、每批 64 行及两个独立会话并发单行写。500 分区的单行中位数两轮均值由 24.014 ms 降至 13.216 ms，双会话由 46.288 ms 降至 27.405 ms。仍在同一事务持锁读取完整目录，仅复用内置 BIGINT duration/range 在契约和全部边界一致时的只读解析结果。日历历史修复保持独立，未放宽对权限、DDL、回滚和控制契约的检查。新用例及相邻专项 230 项通过。

## 2026-12-13 06:17 补记实现提交

Codex（基于 GPT-6，精确模型 ID 未提供），时间均为 Asia/Shanghai。状态保持“已完成”。对应实现提交为 `928afd76716a0966bca7964d8a5673787391cb94`。此前记录的锁内校验、同名分区重挂与回滚、双会话验证和性能对照均对应此提交。

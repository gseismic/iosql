# SQLite 复审回归修复与查询优化结果

创建于 2026-12-30 07:57（Asia/Shanghai）。执行模型为 Codex，基于 GPT-6，实际模型 ID 未提供。分析范围为 WORKTREE，基准提交 93c0402608217686cc37bb4f9af018618a0dd760。对应[计划](PLAN-20261230-001-model-unknown-sqlite-regressions.md)。本次改动尚未固定为提交，以下文件路径相对项目根目录。

## 修复与复审

| 复审意见 | 处理结果 | 工作区依据 |
| --- | --- | --- |
| 1、7 | 删除刷新和追加共用统计列配置，历史多余列不能用于裁剪。旧段缺失、冲突或不可信的交易日范围在追加时回读。自动纳入的可重新绑定字段在 stats_json 中增加内部维护标记。 | iosql/engines/sqlite/table.py:2984、3065、3173、3446 |
| 2、4、8 | 首次写入按实际出现的字段归并类型和精度，分文件前核验建表结构与列顺序。保留前导零、浮点收益率及后续分区才出现的 UNIQUE 列。稀疏分段也只收集实际值。 | iosql/engines/sqlite/table.py:3090、5195、5224，iosql/utils/sqlite_partition.py:33，iosql/utils/column.py |
| 3 | SQLite 迁移到 Parquet 的普通和加速读取路径共用批次检查。小数无法用 BIGINT 表示或整数转 DOUBLE 不精确时抛出 MigrationVerificationError，不发布暂存结果。 | iosql/_migration_sqlite_parquet.py:18，iosql/migration.py:567 |
| 5、6 | 读取文件时核对业务别名，删除保留全候选预检。带过滤条件的有序流候选超限时，逐文件探测后归并命中文件。 | iosql/engines/sqlite/table.py:4447、4704、4763 |
| 9 | 分区预测和写入遵循自定义整数适配。兼顾返回数字文本的适配器、IntEnum、精度与溢出。 | iosql/utils/sqlite_partition.py:13、33 |
| 10 | 原生 DDL 租约期间阻止向共享缓存发布旧结构，也阻止已有游标持有的旧快照迟到写回。 | iosql/utils/mysqlite/database.py:201、328、338，iosql/utils/mysqlite/table.py:872 |

按补充计划，字典输出改为按 SQL 结果列序配对。无序批次只在本游标内复用列名，避免跨文件列序混淆，见 iosql/engines/sqlite/table.py:152、3768。原生 DDL 采用控制缓存发布的方案。首次写入遇到不确定的交易日转换也会核实实际边界，已更新原先期望空边界的回归断言。使用说明见 README.md 和 iosql/utils/mysqlite/README.md。

## 验证

Linux，Python 3.12.8，DuckDB 1.3.2，独立 PostgreSQL 17.9。共新增 54 项。涉及 tests/test_sqlite_batch_inference.py、tests/test_segment_stats_regressions.py、tests/test_query_budget_regressions.py、tests/test_wide_projection.py、tests/test_plan094_regressions.py 和 tests/utils/mysqlite/test_consistency.py。

| python -m pytest 分组 | 通过 | 跳过 |
| --- | ---: | ---: |
| PostgreSQL 和相关跨后端文件 | 297 | 0 |
| 目录表、Web 及相关回归 | 926 | 6 |
| 核心、mysqlite、迁移、CLI 等其余文件 | 640 | 13 |
| tests/test_example_scenarios.py、tests/test_postgresql_credentials.py | 133 | 0 |
| tests/test_partition_integration.py、tests/01_large_partition.py | 43 | 0 |
| tests/test_web_browser.py | 63 | 0 |
| 合计 | 2102 | 19 |

- 各组按用例去重。tests 默认收集 2120 项，另显式运行 01_large_partition.py 一项。跳过为 13 项废弃入口和 6 项 Windows 专属用例。第一轮并发运行时两个测试组共享 PostgreSQL 库，独占迁移锁引发 DatabaseBusy。隔离测试数据库后各组通过，实例已停机。分组在开发过程中陆续运行，末轮重跑前三组。
- 用 64fbf82089da85f3c40390150131aa5e71057d8f 生成 33 个 SQLite 旧段、33 个 Parquet 小时分区。默认 32 个连接配额下，有序流首秒查询各返回唯一记录，旧段追加第二个交易日后深度校验通过。64 个含 oid 分区中，无序 limit=1 的普通和流式读取均只访问一个文件、核验一次别名。
- 对单文件、分段、分区三种布局分别迁移 150 行，再使后续批次出现不可表示小数。正式目标原有 150 行均逐值一致。分段目标按既有约定使用 ignore，另两类使用 replace。
- 13 个变动 Python 文件通过 Ruff F、E9 和 Python 3.9 语法解析。git diff --check 通过。未在 Python 3.9 或 Windows 原机运行。

## 本地临时样本

以下为基准提交和工作区的实际耗时中位数，单位为 ms。合成因子表 2 万行、64 列，以 query(columns=...).iter_batches(batch_size=1024) 读完并检查行数和投影。每种投影按基准、工作区、工作区、基准的顺序独立起进程，每进程先预热三次。每个版本全列取 6 个样本，6 列取 16 个样本。

| 后端 | 读取列数 | 基准 | 工作区 |
| --- | ---: | ---: | ---: |
| SQLite | 64 | 783.2 | 186.7 |
| SQLite | 6 | 70.6 | 68.9 |
| Parquet | 64 | 601.2 | 250.0 |
| Parquet | 6 | 126.4 | 75.8 |

SQLite 稀疏表 1 万行、500 个因子，每行有 ts 和一个因子。预热一次后各测三次。准备阶段由 407.2 ms 降到 11.0 ms，完整写入由 808.5 ms 降到 356.9 ms。运行负载会影响绝对计时，尤其是窄投影。未使用实际训练数据。

## 边界

保守探测仍可能访问全部候选文件，命中文件数超过连接上限仍报错。迁移精度检查发生在复制时，dry_run 不逐值验证。改动不会恢复此前已丢失的数据。直接执行原始 DDL 仍需手动失效缓存。未提交或推送。本轮复审未发现十项范围内仍需修复的逻辑问题。

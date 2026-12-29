# SQLite 复审修复结果

创建于 2026-12-25 02:35（Asia/Shanghai）。执行模型为 Codex（基于 GPT-6，具体模型 ID 未提供）。对应[计划](PLAN-20261225-002-model-unknown-sqlite-review.md)。分析范围为 WORKTREE，基准提交 64fbf82089da85f3c40390150131aa5e71057d8f。改动尚未固定为提交。

## 完成情况

复审 13 项均有回归验证。以下路径相对项目根，行号对应本次工作区。

| 复审序号 | 修复与验证 | 代码依据 |
| --- | --- | --- |
| 1、8 | 首次跨文件推断只固定键的类型。普通数值列含无法精确转成 REAL 的整数时使用 INTEGER 亲和性。核对正反顺序、NULL、IntEnum 和分区地址预测。 | iosql/engines/sqlite/table.py:5133、iosql/utils/sqlite_partition.py:13、48 |
| 2 | SQLite、Parquet 各自记录日历路由版本。缺少可信版本时保守查询，写入前验证实际归属，阻止同一主键在新桶重复发布。 | iosql/engines/parquet/table.py:113、141，iosql/engines/sqlite/table.py:5232、5245 |
| 3、4 | 语句只结束自己开启的事务。SQLite 整体回滚后禁止后续托管写入，外层退出时报告失败。普通保存点回滚仍可继续。 | iosql/utils/mysqlite/database.py:234、263、268、317，iosql/utils/mysqlite/table.py:291 |
| 5、9 | 业务别名核对 data 表的真实列，深度校验报告缺失。锁内按原始字段执行 strict 校验，覆盖延迟首次写入和 upsert_all。 | iosql/engines/sqlite/table.py:1366、2295、5133 |
| 6、7、10 | 未标记完整的分段范围不能排除候选。每批最多聚合 256 列。模拟统计执行失败后重新打开仍可查删。边界声明不安全时在数据变更前拒绝操作。 | iosql/engines/sqlite/table.py:2793、2947、3098、3388，iosql/spec.py:1306 |
| 11、12、13 | 跨池嵌套需要等待时立即报错。DDL 失效替换缓存对象，迟到的读取不能污染新缓存。插入语句生成时检查大小写等价重复列。 | iosql/utils/mysqlite/connection_pool.py:167、iosql/utils/mysqlite/table.py:872、iosql/utils/mysqlite/sql.py:103 |

其他变更包括 README.md、iosql/utils/mysqlite/README.md、tests/test_sqlite_consistency.py、tests/utils/mysqlite/test_consistency.py、本计划和结果及 docs/plans/INDEX.md。

## 验证与计划补充

- 初始 35 个新增用例在基准版本全部失败。自查增加反向输入、单文件、统计故障、有效路由、显式结束事务及分区预测。两个一致性测试文件共 104 项通过，较基准新增 48 项。
- Linux、Python 3.12.8 环境的全库回归分四组运行，合计 2047 通过、19 跳过。随后发现普通数值列作分区键时，首次 parts_for() 预测也需要同样的精度保护。抽取共享判断并新增一个测试，重跑 SQLite 和分区相关集合，577 通过、11 跳过。各轮按用例去重共 2048 通过、19 跳过，无失败。
- 跳过项为 13 个已废弃入口和 6 个 Windows 专属用例。变更的 10 个 Python 文件通过 Ruff F、E9 和 Python 3.9 语法解析。git diff --check 通过。未在 Python 3.9 运行测试。
- 以 b068ed1932a58bbf75506efd763f9b4a70c545bb 在临时目录生成错位 Parquet 分区、SQLite 缺标记统计和 TEXT 时间边界文件，验证当前代码的读取、拒写和删除行为。4 个线程持有全部进程配额，200 次嵌套争用均快速返回，释放后可重新借用，关闭后进程打开连接为零。
- PostgreSQL 17 独立测试实例已停机，专用数据、凭据与临时夹具已清理。

| 全库回归分组 | 通过 | 跳过 |
| --- | ---: | ---: |
| python -m pytest tests，排除下面三组 | 1808 | 19 |
| tests/test_example_scenarios.py 和 tests/test_postgresql_credentials.py | 133 | 0 |
| tests/test_partition_integration.py 和 tests/01_large_partition.py | 43 | 0 |
| tests/test_web_browser.py | 63 | 0 |

## 边界

按用户要求不提供旧格式迁移或旧写入语义。存在错位的日历分区或清单边界类型不符合要求时，请使用新表。未修改用户数据，既有丢失或被覆盖的数据无法通过代码修改恢复。跨池嵌套如果无法立即取得连接会抛出 BadArgument。当前复审范围内无待处理条目。

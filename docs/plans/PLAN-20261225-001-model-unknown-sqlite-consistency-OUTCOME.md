# SQLite 与 mysqlite 一致性修复结果

创建于 2026-12-25 01:09（Asia/Shanghai）。执行模型为 Codex（基于 GPT-6，具体模型 ID 未提供）。对应[修复计划](PLAN-20261225-001-model-unknown-sqlite-consistency.md)。分析与验证基于 WORKTREE，基准提交为 b068ed1932a58bbf75506efd763f9b4a70c545bb。以下改动尚未固定为提交。

## 完成情况

按用户给出的 Review 顺序覆盖全部 25 项。路径相对项目根目录，行号对应本次工作区。

| 编号 | 处理结果 | 关键依据 |
| --- | --- | --- |
| 1、2 | compact 获锁后取得结构、参数和目标分区。普通追加跳过未发布文件及其 SQLite 辅助文件。 | `iosql/engines/sqlite/table.py:1558`、`iosql/engines/sqlite/table.py:3235` |
| 3、11 | 按已落盘主键、分区、段和列类型检查旧声明，写入路径在锁内确定。 | `iosql/engines/sqlite/table.py:1158`、`iosql/engines/sqlite/table.py:5020` |
| 4、7、12 | 写入前统一 ASCII 列名、拦截重复列与隐式 rowid 别名，按整批推断检查所有 REAL 主键。 | `iosql/engines/sqlite/table.py:5086`、`iosql/utils/sqlite_partition.py:30` |
| 5、13、14 | 按实际默认值核对边界，复用标量归一化。不可序列化的统计禁用裁剪。对历史可疑统计保守扫描。 | `iosql/engines/sqlite/table.py:2756`、`iosql/engines/sqlite/table.py:2884`、`iosql/engines/sqlite/table.py:2992`、`iosql/engines/sqlite/table.py:3078`、`iosql/engines/sqlite/table.py:3339` |
| 6、25 | SQL 谓词两端限定物理表，latest 内部排名别名避开大小写等价的业务列。 | `iosql/engines/sqlite/query_util.py:129`、`iosql/engines/sqlite/table.py:2424` |
| 8、15 | 已登记目标文件或 data 表缺失时拒绝隐式重建，计数不再跳过损坏文件。 | `iosql/engines/sqlite/table.py:1786`、`iosql/engines/sqlite/table.py:5356` |
| 9、19、20 | 建连和复用一起检查预算，等待可复用归还的连接，同线程占满配额时快速失败。 | `iosql/utils/mysqlite/connection_pool.py:79`、`iosql/utils/mysqlite/connection_pool.py:122`、`iosql/utils/mysqlite/connection_pool.py:519` |
| 10、16、17、18 | 限定 sqlite3 事务模式，保存点隔离嵌套失败，批量写入复用事务入口。拒绝接管原生事务，未提交结构不进入共享缓存。 | `iosql/utils/mysqlite/connection_pool.py:296`、`iosql/utils/mysqlite/database.py:292`、`iosql/utils/mysqlite/table.py:755`、`iosql/utils/mysqlite/table.py:913` |
| 21、22、23 | 对含默认值的 NumPy 复合键检查旧 BLOB，限定列表投影，两个建索引入口共同核对物理列。 | `iosql/utils/mysqlite/table.py:608`、`iosql/utils/mysqlite/table.py:480`、`iosql/utils/mysqlite/table.py:279`、`iosql/utils/mysqlite/database.py:535` |
| 24 | 日内桶按时间差向下整除。SQLite 旧版按保守范围读取，后续写入前验证路由，发现错位会提示迁移。 | `iosql/partition/calendar.py:176`、`iosql/engines/sqlite/table.py:5172` |

## 计划差异与文件

- 项目 `.venv` 没有 pytest 和 NumPy。改用本机 Python 3.12.8，核对 iosql 从当前仓库导入。独立 PostgreSQL 17.9 实例仅用于回归。
- 将 `iosql/engines/parquet/table.py` 已有的二进制和非有限统计过滤逻辑移到目录表基类，由两个后端共用。使用约束更新在 `README.md` 和 `iosql/utils/mysqlite/README.md`。
- 新增 `tests/test_sqlite_consistency.py` 和 `tests/utils/mysqlite/test_consistency.py`。另有本计划、结果文档和 `docs/plans/INDEX.md`。没有修改项目目标或用户数据。

## 验证

- 首批 32 项目录表和 16 项 mysqlite 新用例在修复前均失败。扩展回归发现并修正了外部 DDL 缓存刷新时机和不可靠 session 统计两处兼容性差异。另补了两个模拟旧清单的漏行反例以及并发缓存、连接失败回收、嵌套回滚等场景，新增用例共 56 项。
- 8 线程在 5 个池之间切换，每个线程借用并重入 400 次，检查有效预算。关闭后真实连接计数和注册池数均为 0。进程连接上限为 1 时对照 120 次条件查询，含默认值、大小写别名、BLOB 和 compact，5 组删除及深度校验通过。
- 2026-12-25 01:11（Asia/Shanghai）最终回归分三个互不重叠的集合，合计 2,000 项通过、19 项跳过、0 项失败。临时 PostgreSQL 已停机，专用实例、凭据和大分区临时目录已清理。

| 入口 | 通过 | 跳过 |
| --- | ---: | ---: |
| `python -m pytest -q --disable-warnings -rs --tb=short --ignore=tests/test_web_browser.py --ignore=tests/test_partition_integration.py tests`（配置独立的 PostgreSQL 常规、示例和密码认证测试库） | 1894 | 19 |
| `python -m pytest -q tests/test_partition_integration.py tests/01_large_partition.py`（临时库在 /dev/shm） | 43 | 0 |
| `python -m pytest -q tests/test_web_browser.py` | 63 | 0 |

修改的 10 个 Python 文件通过 Ruff F、E9 检查及 Python 3.9 语法解析，`git diff --check` 通过。复查覆盖上述 25 项及共享的 Parquet、PostgreSQL 查询路径。

## 剩余边界

19 项跳过涉及 13 项已废弃接口和 6 项 Windows 专属文件系统行为。本机实测为 Linux 和 Python 3.12.8，未用 Python 3.9 运行测试。历史误删、已被覆盖或物理丢失的数据仍需从备份恢复。旧版日内分区若已错位，应核对 `validate(deep=True)` 并迁移后再写入。追加写入保留孤儿文件供诊断。未执行 Git 提交或推送。

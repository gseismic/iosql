# 全库修复提交复查结果

- 创建时间为 2026-12-13 05:03（Asia/Shanghai），执行者为 Codex，环境说明基于 GPT-6，未提供精确模型 ID。
- 原始基准为 `7ca78a016f6bab79a62089b15fb1d10054b53435`，范围和验证标准见 [计划](PLAN-20261213-001-model-unknown-review-followup.md)。各阶段基于 WORKTREE 验证，只列该阶段相关改动，按问题单独提交。

## 目录表主键

2026-12-13 05:03（Asia/Shanghai），WORKTREE 基准同上。修改 `iosql/engines/sqlite/table.py`，新增 `tests/test_review_write_keys.py`。首次 insert_all 和 upsert_all 按声明主键检查，避免空键、替代键破坏表契约。按 sqlite3 的绑定方式识别浮点 NaN 和 NumPy 空值。非键列与 Parquet 浮点主键保留原行为。

新增用例修复前 11 项失败。修复后主键、SQLite 契约及相关回归 97 项通过，1 项跳过，Ruff 和差异检查通过。扩大回归时发现旧测试会递归删除当前目录的 database，执行到 Parquet 阶段主动中断，当时 246 项通过、1 项跳过，未执行危险用例。原目录 6 个文件 SHA-256 核对一致。按计划先隔离用例再执行全量。

## PostgreSQL 迁移地址

2026-12-13 05:04（Asia/Shanghai），同一执行者。WORKTREE，提交前基准为 `760e7b488275cc24b3451a326bc85169ec57d22c`。`iosql/utils/schema.py`、`iosql/utils/uri.py` 与 `iosql/migration_postgresql.py` 按 libpq 的边界识别用户信息，摘要只保留位置，暂存仅替换有效 options。`tests/test_safe_migration_postgresql.py` 的六个 URI 对照用例修复前五项失败。修复后迁移、凭据、URI 和原回归 116 通过、1 跳过。`tests/test_local_uri_engine.py` 新增的无驱动离线解析用例另行通过。使用独立 PostgreSQL 14.19，Ruff 通过。

## 测试隔离

2026-12-13 05:05（Asia/Shanghai），同一执行者。WORKTREE，提交前基准为 `ea01326c72c96ff1c151889b872b7932b49c387d`。修改 `tests/engines/sqlite/` 下 6 个调用清理函数的测试文件及 `tests/utils/mysqlite/test_connection_pool.py`、`tests/utils/mysqlite/test_mysqlite.py`。pytest 使用 tmp_path，直接执行脚本时使用独立临时目录，去掉固定路径删除。两个进程从同一个临时工作目录并行运行，各 58 通过、11 个旧分区格式测试按原标记跳过。工作目录哨兵与原 database 的 6 份文件哈希均不变，相关文件 Ruff 通过。

## 浮点时间窗口

2026-12-13 05:05（Asia/Shanghai），同一执行者。WORKTREE，提交前基准为 `3a9a52d56dd35f661b41e7743d283353f6720d1e`。`iosql/spec.py`、`iosql/core/query/timeseries.py`、`iosql/engines/postgresql/query.py` 区分浮点与整数时间。前者按精确微秒差换算边界，业务日上界使用次日开区间。`tests/test_full_review_regressions.py` 增加秒、毫秒的三后端等值窗口、asof、流式读取与跨 epoch 自然日用例。时序及 PostgreSQL 日历专项 98 通过，Ruff 通过。

## CLI 导入

2026-12-13 05:09（Asia/Shanghai），同一执行者。WORKTREE，提交前基准为 `688cd0913a3e88033cdc9cb24eafeb0b3f1f5c4b`。`iosql/cli.py` 在每条 CSV 记录的解析期间按文件大小调整并恢复字段上限，拒绝重复表头和未闭合的引号。统一处理数据编码、整数溢出和 SQLite 错误，修正内部整文件读取函数的返回类型。`tests/test_review_cli_import.py` 覆盖 100000 字节 BLOB、多行文本和失败后的落盘行。修复前新增 6 项失败，修复后 CLI 专项 76 通过，Ruff 通过。计数沿用完整批次语义，不增加跨文件原子提交保证。

## Web 筛选与删除

2026-12-13 05:18（Asia/Shanghai），同一执行者。WORKTREE，提交前基准为 `5c3bcd51b62a61e94c705fe7476c9f0da6bf4ae6`。`iosql/web/app.py` 对 HTTP 字符串绑定字面值，拒绝混合叶子和分组、额外字段与歧义值对象。`iosql/web/static/js/tab-data.js` 保留等号后空串和首尾空格，`skills/iosql-usage/references/ui.md` 记录兼容性与显式列比较写法。修复前临时库删错行，冲突条件也返回 200。`tests/test_web.py` 验证两类目录库、显式列比较、错误请求与剩余行。HTTP 与图表专项 120 项通过。`tests/test_web_browser.py` 新用例改用界面清空同表保留的过滤状态后，Chrome 真实点击与刷新验证通过。JS 语法通过，Ruff 与基准比较未新增问题，浏览器文件保留原有两处按可选依赖条件导入产生的 E402。

## 时序限制与组合条件

2026-12-13 05:23（Asia/Shanghai），同一执行者。WORKTREE，提交前基准为 `462a331ca8a32b98d2e4c14d1e0247897b804013`。`iosql/core/query/timeseries.py` 将 CaseExpression 和文本条件统一分组，给每个 OR 分支追加时间、标的与交易时段约束。`tests/test_full_review_regressions.py` 的三后端用例修复前 3 项失败，修复后列表、流式和 latest 结果均符合预期。`tests/test_web.py` 验证 `/query`、`/latest` 的具体时间点。首次专项与全量迁移共享 PostgreSQL 测试库，230 通过、6 项遇到库级锁 DatabaseBusy。单独建库后整组 236 通过，未改断言与锁。Ruff 与差异检查通过。

## PostgreSQL 权限测试的登录身份

2026-12-13 05:43（Asia/Shanghai），同一执行者。WORKTREE，提交前基准为 `c5531268752ffe4c4fca992d90ba7825a9166475`。`tests/test_partition_integrity_postgresql.py` 的旧表权限用例在启用 SCRAM 的专用实例上因缺少密码失败。改用随机临时密码并从有效连接参数替换管理员身份，保留原角色授权、写入和撤权断言。独立库分区契约和安全迁移专项 61 项通过，查询参数传递管理员凭据的单例另行通过。检查测试结束后残留临时角色为 0，Ruff 和差异检查通过。

## 最终核对

2026-12-13 05:49（Asia/Shanghai），执行者为 Codex，基于 GPT-6，精确模型 ID 未提供。按计划复核 `7ca78a016f6bab79a62089b15fb1d10054b53435` 的 R01–R22、latest、CLI 兼容性与相关路径。修复后代码为 `6205a1e94726d3713508d10c77b278b4d6bb88c6`，各分项提交如下。

- `760e7b488275cc24b3451a326bc85169ec57d22c` 修复目录表首次写入可绕过契约及 SQLite 自动替换 NaN 主键
- `ea01326c72c96ff1c151889b872b7932b49c387d` 修复 PostgreSQL 迁移摘要泄露密码前缀及暂存 URI 参数偏移
- `3a9a52d56dd35f661b41e7743d283353f6720d1e` 隔离 SQLite 和 mysqlite 测试以免清除工作目录原有数据
- `688cd0913a3e88033cdc9cb24eafeb0b3f1f5c4b` 修复三后端浮点时间窗口和自然日尾部漏行
- `5c3bcd51b62a61e94c705fe7476c9f0da6bf4ae6` 修复 CLI 导入大字段失败、重复表头丢值和错误摘要缺失
- `462a331ca8a32b98d2e4c14d1e0247897b804013` 修复 Web 精确筛选丢值和条件删除误命中其他行
- `c5531268752ffe4c4fca992d90ba7825a9166475` 修复组合条件与时序查询、截面查询同时使用时报错
- `6205a1e94726d3713508d10c77b278b4d6bb88c6` 修复 PostgreSQL 权限测试在密码认证实例上无法验证受限角色的问题

### 验证和偏差

- 首轮非浏览器测试在最后几项改动前启动，1828 通过、27 跳过、3 失败。两项示例子进程触发 30 秒超时，另一项是上文的无密码权限测试。原三项在最后修复后一起重跑，全部通过。
- 从 `c5531268752ffe4c4fca992d90ba7825a9166475` 的干净副本重跑非浏览器测试，1828 通过、27 跳过、10 失败。除旧权限用例外，另 9 项是执行者错误地向凭据分离测试传入了内嵌密码的连接地址。纠正临时环境后，使用同一个独立库，在 `6205a1e94726d3713508d10c77b278b4d6bb88c6` 重跑 `tests/test_partition_integrity_postgresql.py` 和 `tests/test_postgresql_credentials.py`，55 项全部通过。两版本间只有该权限测试和计划材料变化。
- 用最终提交重新收集的测试 ID 核对干净副本及复跑记录，1865 项完全对应。去重后 1838 通过、27 跳过，失败项均已复测通过。跳过包括废弃接口或分区格式，以及当前 macOS 不具备的独立文件系统、/proc 和 Windows 文件语义。Chrome 另有 63 项通过，`tests/01_large_partition.py` 的 5 万行用例另行通过。未将多轮合并数据作为一次全绿运行。
- 补验 SQLite 和 Parquet 跨分区重叠 OR 的列表、流式、latest 及删除计数。SQLite 1000 行诊断 14 个场景、PostgreSQL 20000 行查询 4 种配置均跑通，仅验证可执行性。25 个 Python 文件通过 Python 3.9 语法解析，Ruff 未新增问题，浏览器文件两处既有 E402 单独排除。通过 JS 语法和 Git 差异检查，原 database 6 个文件 SHA-256 不变。
- 末轮复查覆盖写入与删除、库重命名与协调、时间和组合条件、游标与二进制往返、迁移与发布、索引、诊断和测试隔离。本次范围未发现仍待修复的逻辑问题。没有改动历史库数据、实例认证策略或无关性能事项，原有七份文档改动未纳入提交。

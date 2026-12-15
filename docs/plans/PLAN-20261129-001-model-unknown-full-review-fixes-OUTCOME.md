# 全库 Review 修复结果

- 创建时间为 2026-11-29 17:39（Asia/Shanghai）。
- 执行者为 Codex，环境标明基于 GPT-6，实际模型 ID 未提供。
- 实施和验证使用 WORKTREE，基准提交为 `389420805f606b94435a393d90351fb8d885bea6`。原 Review 在开始时未跟踪。主要代码改动覆盖 `iosql/`、`benchmarks/` 和 `tests/`，新增回归在 `tests/test_full_review_regressions.py`。
- 依据为 [全库 Review](../reviews/20261129-1619-REVIEW-model-unknown-38942080-full-code.md) 和 [修复计划](PLAN-20261129-001-model-unknown-full-review-fixes.md)。

## 逐项结果

| 编号 | 修复与验证 |
| --- | --- |
| R01 | 拒绝空条件和空 OR 分组。三个后端均验证了纯空分组和混入有效条件的分组，原行保留。 |
| R02 | 写入前编译完整谓词，每个候选物理文件执行一次合并后的 OR。非法后组保持原表，重叠分组只计算一次。 |
| R03 | 整库重命名在源与目标的独占租约内发布失效版本。两个已打开实例及独立进程读到新目标，被移除的表引用失效，并验证了重开和后续写入。 |
| R04 | 整数时钟按闭区间方向对齐日期时间。三个后端均覆盖毫秒、秒、epoch 两侧和 as-of。 |
| R05 | SQLite 在写入前按锁内列类型校验整批。批尾冲突和另一实例先扩列的情况均保留已有数据。 |
| R06 | SQLite 契约写入要求非空主键。覆盖单整数键、复合键、分区键和部分更新。 |
| R07 | 带引号条件、显式常量和单值 session 按字面处理。三个后端的查询、删除与显式列引用均核对。 |
| R08 | 使用版本化字符串游标，行响应的大整数使用十进制字符串。Chrome 用普通表和分段表分别正序、倒序遍历 203 行并逐页比对原值。 |
| R09 | CLI 导入保留文本空串，非法布尔值报告记录位置。覆盖 CSV、JSON、JSONL 及错误批次的提交状态。 |
| R10 | 迁移与重分区摘要中的 PostgreSQL 地址移除用户信息和查询参数。验证 CLI 预览、逐表结果和 Python 结果的字符串表示。 |
| R11 | PostgreSQL 快照把 BYTEA 转为 `bytes`。复制到 SQLite 和 Parquet 后核对行数、原始字节、空 BLOB 和 NULL。 |
| R12 | Parquet compact 独立浮点载荷与排序表达式。DuckDB 1.5.4 和 1.1.0 均覆盖重复 compact、负零、NaN、无穷和多种连接预算。 |
| R13 | Web 浏览、查询、截面和 JSONL 用 base64 对象传输 BLOB，CSV 使用 base64 前缀。SQLite 和 Parquet 均覆盖非 UTF-8 字节、空 BLOB、NULL 和 BLOB 游标。 |
| R14 | 协调键使用生效的 libpq 地址选项，正式迁移核对已连接的库身份。实库验证了不同 `dbname`、同库主机别名和 service 配置。 |
| R15 | SQLite 和 Parquet 的 `query().one()` 与 PostgreSQL 对齐。验证空集、单行、显式 limit 和多行异常。 |
| R16 | CLI 只向普通文件发布完整导出，先在目标文件系统暂存。验证目录拒绝、失败保留旧文件和跨卷的新父目录。 |
| R17 | mysqlite 根据 SQLite 索引元数据区分手工索引和约束索引。含 `autoindex` 的手工索引可列出和清理。 |
| R18 | CLI 索引检查和修复使用已发布物理引用。保留 compact 的 obsolete 文件时，索引检查仍正常返回。 |
| R19 | 迁移和恢复复用跨盘符安全的包含判断。验证不同 Windows 盘符、同盘嵌套拒绝及 macOS 跨设备迁移。 |
| R20 | CLI 的 JSON、JSONL、CSV 导入导出可恢复二进制和空值。验证同结构往返，以及旧 CSV 字节字面量的读取。 |
| R21 | PostgreSQL 查询基准和 SQLite 写入诊断均可在 macOS 执行。前者完成 20,000 行的四种配置和八组流式读取，后者完成 14 个场景。 |
| R22 | 本地集成库和示例使用独立临时目录，PostgreSQL 仅使用显式 DSN 和随机对象名。并行执行两份目录测试，另验证未设置 DSN 时三个 PostgreSQL 用例跳过。 |

## 验证

- 主环境为 macOS、Python 3.11.15、SQLite 3.53.0、DuckDB 1.5.4、PostgreSQL 14.19、Typer 0.19.2 和 Click 8.3.0。PostgreSQL 验证使用隔离的回环实例，包括密码认证测试库。
- 最终全量回归于 2026-11-29 17:43 通过，共 1,798 项通过、30 项跳过、0 项失败，用时 411.99 秒。另显式运行未纳入默认收集的 `tests/01_large_partition.py`，50,000 行专项通过。
- Chrome 浏览器套件 62 项通过。最终源码复验了两种大整数翻页布局。HTTP 专项 80 项通过。
- DuckDB 1.1.0、Typer 0.12.5 和 Click 8.1.8 的组合回归 181 项通过、10 项跳过。隔离 PostgreSQL 专项组合 112 项通过。
- Python 3.9 语法解析覆盖 216 个文件。生产代码和相关新增测试通过 Ruff，自有 Web 脚本通过 Node 语法检查。示例与技能镜像 42 对逐文件一致。

## 计划偏差与验证范围

主机系统盘曾使独立示例测试在写入 SQLite 时产生磁盘 I/O 错误。修复示例测试隔离后，最终全量回归使用逐文件核对过的源码副本和内存卷。Windows 盘符规则使用 `ntpath` 对照并经迁移、恢复入口验证。实机验证在 macOS 上完成。

已归档 [latest 重复 symbol](../known-issues/KI-20261122-1526-001-latest-duplicate-symbols.md) 和 [CLI 测试兼容性](../todos/TD-20261115-1621-001-cli-test-dependency-compatibility.md)。Review 同时引用了此前的 [Web 有序首页开销](../known-issues/KI-20261105-2142-001-web-ordered-first-page.md) 和 [PostgreSQL 高分区数校验开销](../todos/TD-20261105-1817-001-pg-partition-validation-performance.md)。

## 提交记录

2026-12-13 04:45（Asia/Shanghai），本次修复工作及其计划、结果和相关记录提交为 `7ca78a016f6bab79a62089b15fb1d10054b53435`，分支为 `master`，尚未推送。该提交前执行的 `git diff --check` 通过；本次提交请求没有另行运行测试，以上测试结果来自 2026-11-29 的实施验证。

# 计划索引

本索引从 2026-11-05 开始记录 `docs/plans/` 中的新计划；历史 `docs/dev/` 内容未补录。

| 更新时间（Asia/Shanghai） | 计划 | 状态 | 简要结果 |
| --- | --- | --- | --- |
| 2026-11-05 16:21 | [显式分区参数警告](PLAN-20261105-001-model-unknown-explicit-partition-warning.md) | 实施中 | 区分显式传参与默认值，检查相关分区风险。 |
| 2026-11-05 16:34 | [显式分区参数警告](PLAN-20261105-001-model-unknown-explicit-partition-warning.md) / [结果](PLAN-20261105-001-model-unknown-explicit-partition-warning-OUTCOME.md) | 已完成 | 增加显式参数被忽略时的警告，相关回归通过；登记五项既有分区问题。 |
| 2026-11-05 16:57 | [修复五项分区正确性问题](PLAN-20261105-002-model-unknown-partition-integrity.md) | 实施中 | 修复跨后端分区契约、calendar 边界和时间语义，并验证历史布局。 |
| 2026-11-05 17:11 | [迁移默认工作区切换到目标文件系统](PLAN-20261105-003-model-unknown-migration-workspace.md) | 实施中 | 调整默认工作区并验证跨盘、显式覆盖和失败恢复。 |
| 2026-11-05 17:25 | [迁移默认工作区切换到目标文件系统](PLAN-20261105-003-model-unknown-migration-workspace.md) / [结果](PLAN-20261105-003-model-unknown-migration-workspace-OUTCOME.md) | 已完成 | 本地目标默认目标盘暂存，跨盘、挂载点、远程目标回退和恢复验证通过。 |
| 2026-11-05 17:39 | [迁移命令进度与帮助示例](PLAN-20261105-004-model-unknown-migration-progress.md) | 实施中 | 增加阶段、文件与行数进度，并保留标准输出 JSON。 |
| 2026-11-05 17:48 | [迁移命令进度与帮助示例](PLAN-20261105-004-model-unknown-migration-progress.md) / [结果](PLAN-20261105-004-model-unknown-migration-progress-OUTCOME.md) | 已完成 | 阶段、文件和行数进度写入标准错误；帮助示例、JSON 输出及跨后端回归通过。 |
| 2026-11-05 18:20 | [修复五项分区正确性问题](PLAN-20261105-002-model-unknown-partition-integrity.md) / [结果](PLAN-20261105-002-model-unknown-partition-integrity-OUTCOME.md) | 已完成（WORKTREE） | 修复五项问题及复核发现的日期、时区、并发和兼容问题；全量测试通过，性能优化待评估。 |
| 2026-11-05 18:21 | [SQLite 到 Parquet 迁移性能优化](PLAN-20261105-005-model-unknown-sqlite-parquet-migration-performance.md) | 实施中 | 优化源表计数与复制、列式导入及大量分区下的开销，保留校验与发布语义。 |
| 2026-11-05 18:44 | [SQLite 到 Parquet 迁移性能优化](PLAN-20261105-005-model-unknown-sqlite-parquet-migration-performance.md) / [结果](PLAN-20261105-005-model-unknown-sqlite-parquet-migration-performance-OUTCOME.md) | 已完成（WORKTREE） | 优化逐文件统计与复制、列式写入和验证连接；跨盘样本全列一致，完整回归通过。 |
| 2026-11-05 18:46 | [SQLite 到 Parquet 迁移性能优化](PLAN-20261105-005-model-unknown-sqlite-parquet-migration-performance.md) / [结果](PLAN-20261105-005-model-unknown-sqlite-parquet-migration-performance-OUTCOME.md) | 已完成（WORKTREE） | 补充验证 DuckDB 1.1.0，62 项相关测试通过。 |
| 2026-11-05 20:20 | [Web 界面审查与优化](PLAN-20261105-006-model-unknown-web-ui-review.md) | 实施中 | 沿用既有结构，修复浏览、诊断和状态表达问题，优化可访问性与窄屏布局。 |
| 2026-11-05 20:55 | [Web 界面审查与优化](PLAN-20261105-006-model-unknown-web-ui-review.md) / [结果](PLAN-20261105-006-model-unknown-web-ui-review-OUTCOME.md) | 已完成（WORKTREE） | 修复浏览、分区和时间输入问题，改善状态、键盘与窄屏体验；相关回归通过，独立 PostgreSQL 测试跳过。 |
| 2026-11-05 21:30 | [Web 大表按需加载](PLAN-20261105-007-model-unknown-web-lazy-loading.md) | 实施中 | 将总览、分区明细和筛选计数改为按需加载，保留排序和分页语义。 |
| 2026-11-05 21:42 | [Web 大表按需加载](PLAN-20261105-007-model-unknown-web-lazy-loading.md) / [结果](PLAN-20261105-007-model-unknown-web-lazy-loading-OUTCOME.md) | 已完成（WORKTREE） | 首屏仅请求数据页，统计按需执行；实际库副本和相关回归通过，记录有序首页剩余成本。 |
| 2026-11-05 21:47 | [Web 大表按需加载](PLAN-20261105-007-model-unknown-web-lazy-loading.md) | 补充验证中 | 按用户要求手动测试原库，修复计数成功状态多余的 `null` 文本。 |
| 2026-11-05 22:07 | [Web 大表按需加载](PLAN-20261105-007-model-unknown-web-lazy-loading.md) / [结果](PLAN-20261105-007-model-unknown-web-lazy-loading-OUTCOME.md) | 已完成（WORKTREE） | 指定原库手动测试通过，修复计数显示、响应式状态栏、筛选链接与 6 小时分区跳转。 |
| 2026-11-05 22:13 | [Web 大表按需加载](PLAN-20261105-007-model-unknown-web-lazy-loading.md) / [结果](PLAN-20261105-007-model-unknown-web-lazy-loading-OUTCOME.md) | 已完成（WORKTREE） | 修复筛选防抖期间快速切换导致旧页复用；原库再次手测和 133 项回归通过。 |
| 2026-11-05 22:38 | [Web 浏览与截面切换回归](PLAN-20261105-008-model-unknown-web-browse-switch.md) | 实施中 | 对照新旧脚本，在隔离库覆盖反复切换及请求中切换。 |
| 2026-11-05 22:42 | [Web 浏览与截面切换回归](PLAN-20261105-008-model-unknown-web-browse-switch.md) / [结果](PLAN-20261105-008-model-unknown-web-browse-switch-OUTCOME.md) | 已完成（WORKTREE） | 旧脚本复现空表，当前脚本和 135 项相关测试通过；新增切换与延迟响应回归。 |
| 2026-11-06 00:37 | [Web 通用图表与 mchart3 接入](PLAN-20261106-001-model-unknown-generic-charts.md) | 实施中 | 设计通用条件和坐标选择，保留原始点与旧图表接口。 |
| 2026-11-06 01:22 | [Parquet 迁移目标目录与普通写入保持一致](PLAN-20261106-002-model-unknown-migration-flat-layout.md) | 实施中 | 评估安全发布方案，计划整理用户指定的单个已迁移库。 |
| 2026-11-06 01:34 | [Web 通用图表与 mchart3 接入](PLAN-20261106-001-model-unknown-generic-charts.md) / [结果](PLAN-20261106-001-model-unknown-generic-charts-OUTCOME.md) | 已完成（WORKTREE） | 通用轴与筛选、按需加载、三种后端和原库核对完成；192 项相关测试通过。 |
| 2026-11-06 01:52 | [Parquet 迁移目标目录与普通写入保持一致](PLAN-20261106-002-model-unknown-migration-flat-layout.md) / [结果](PLAN-20261106-002-model-unknown-migration-flat-layout-OUTCOME.md) | 已完成（WORKTREE） | 指定库完成无业务数据重编码的目录整理；新迁移平坦发布，完整回归及目标盘专项通过。 |
| 2026-11-06 04:33 | [自动识别本地库引擎与 URI 兼容](PLAN-20261106-003-model-unknown-auto-engine-uri.md) | 实施中 | 统一路径识别与显式前缀，防止本地库混用存储引擎。 |
| 2026-11-06 05:22 | [自动识别本地库引擎与 URI 兼容](PLAN-20261106-003-model-unknown-auto-engine-uri.md) / [结果](PLAN-20261106-003-model-unknown-auto-engine-uri-OUTCOME.md) | 已完成（WORKTREE） | 自动识别和显式前缀兼容、类型冲突保护、Parquet 绘图与完整回归完成。 |
| 2026-11-06 05:34 | [修复 URI、迁移和 Parquet 绘图的 Review 问题](PLAN-20261106-004-model-unknown-uri-review-fixes.md) | 实施中 | 修复六项并发、超时、空库和 Parquet 图表回归。 |
| 2026-11-06 05:49 | [修复 URI、迁移和 Parquet 绘图的 Review 问题](PLAN-20261106-004-model-unknown-uri-review-fixes.md) / [结果](PLAN-20261106-004-model-unknown-uri-review-fixes-OUTCOME.md) | 已完成（WORKTREE） | 六项问题及源库识别超时一并修复，完整回归和浏览器测试通过。 |
| 2026-11-15 01:07 | [示例场景梳理与 PostgreSQL 入门示例](PLAN-20261115-001-model-unknown-example-audit.md) | 实施中 | 梳理场景频率和示例边界，新增 PostgreSQL 基础读写，同步技能并隔离验证。 |
| 2026-11-15 01:24 | [示例场景梳理与 PostgreSQL 入门示例](PLAN-20261115-001-model-unknown-example-audit.md) / [结果](PLAN-20261115-001-model-unknown-example-audit-OUTCOME.md) | 已完成（WORKTREE） | 35 个示例独立运行，新增 PostgreSQL 和部分更新示例；技能同步，55 项专项验证通过。 |
| 2026-11-15 01:44 | [PostgreSQL 凭据环境变量与密码文件示例](PLAN-20261115-002-model-unknown-postgresql-credentials.md) | 实施中 | 验证 libpq 环境变量及密码文件，并更新示例和技能说明。 |
| 2026-11-15 01:51 | [PostgreSQL 凭据环境变量与密码文件示例](PLAN-20261115-002-model-unknown-postgresql-credentials.md) / [结果](PLAN-20261115-002-model-unknown-postgresql-credentials-OUTCOME.md) | 已完成（WORKTREE） | 标准环境变量和密码文件通过 SCRAM 认证，示例与技能更新；专项及示例回归通过。 |
| 2026-11-15 01:56 | [PostgreSQL 环境变量密码独立示例](PLAN-20261115-003-model-unknown-postgresql-env-example.md) | 实施中 | 新增环境变量凭据的单文件写入、查询示例并同步技能。 |
| 2026-11-15 02:01 | [PostgreSQL 环境变量密码独立示例](PLAN-20261115-003-model-unknown-postgresql-env-example.md) / [结果](PLAN-20261115-003-model-unknown-postgresql-env-example-OUTCOME.md) | 已完成（WORKTREE） | 独立环境变量示例和技能同步，SCRAM 认证及示例回归通过。 |
| 2026-11-15 02:33 | [修复全部示例检查问题](PLAN-20261115-004-model-unknown-example-review-fixes.md) | 实施中 | 修复数据清理、并发、流式读取、诊断、凭据、跨平台和单文件说明，并同步 skill。 |
| 2026-11-15 02:57 | [修复全部示例检查问题](PLAN-20261115-004-model-unknown-example-review-fixes.md) / [结果](PLAN-20261115-004-model-unknown-example-review-fixes-OUTCOME.md) | 已完成（WORKTREE） | 八项检查问题修复并同步 skill；隔离 PostgreSQL 和相关回归 154 通过、6 项 Windows 原机测试跳过。 |
| 2026-11-15 15:53 | [PostgreSQL 逻辑正确性循环审查与修复](PLAN-20261115-005-model-unknown-postgresql-correctness.md) | 实施中 | 修复五项已复现问题，覆盖事务失败、重复主键、文本精度及并发布局变更，并循环复审。 |
| 2026-11-15 16:51 | [PostgreSQL 逻辑正确性循环审查与修复](PLAN-20261115-005-model-unknown-postgresql-correctness.md) / [结果](PLAN-20261115-005-model-unknown-postgresql-correctness-OUTCOME.md) | 已完成（WORKTREE） | 修复五项及事务、标识符等复审问题；最终全量 1599 通过、99 跳过，PG 专项 235 通过；权限变化和 CLI 兼容性待评估项已记录。 |
| 2026-11-15 17:11 | [PostgreSQL 逻辑正确性循环审查与修复](PLAN-20261115-005-model-unknown-postgresql-correctness.md) / [结果](PLAN-20261115-005-model-unknown-postgresql-correctness-OUTCOME.md) | 已提交（3cb4c8b） | 修复及验证记录提交为 3cb4c8baf226bb53715f2cf8f4bc22aed77f00ad；示例规范检查尚未开始，接续见 docs/HANDOFF.md；未推送。 |
| 2026-11-15 17:20 | [示例规范检查与修正](PLAN-20261115-006-model-unknown-example-standards.md) | 实施中 | 接续示例检查授权，修正前置条件、资源释放和过时说明，逐例独立运行并同步镜像。 |
| 2026-11-15 17:52 | [示例规范检查与修正](PLAN-20261115-006-model-unknown-example-standards.md) / [结果](PLAN-20261115-006-model-unknown-example-standards-OUTCOME.md) | 已完成（WORKTREE） | 36 个示例双依赖环境独立运行通过，镜像同步；修复 DuckDB 计数兼容问题，扩大回归 593 通过、4 跳过，1.5.4 回归 55 通过，既有示例专项 8 通过。 |
| 2026-11-15 19:07 | [Parquet 六项 Review 问题循环修复](PLAN-20261115-007-model-unknown-parquet-review-fixes.md) | 实施中 | 复核并修复路径、数据片校验、发布持久性、NaN 和 ignore 空数据片六项问题。 |
| 2026-11-15 19:39 | [Parquet 六项 Review 问题循环修复](PLAN-20261115-007-model-unknown-parquet-review-fixes.md) / [结果](PLAN-20261115-007-model-unknown-parquet-review-fixes-OUTCOME.md) | 已完成（WORKTREE） | 六项及 NaN 主键、单连接 compact 边界修复；组合回归 657 通过、16 跳过，DuckDB 1.1.0 核心 115 通过、1 跳过，最终复审无待修复发现；未提交。 |
| 2026-11-15 20:55 | [SQLite 与 mysqlite 十一项 Review 循环修复](PLAN-20261115-008-model-unknown-sqlite-review-fixes.md) | 实施中 | 核实事务、绑定、逻辑登记、比较、类型、路由和缓存十一项缺陷并循环修复验证。 |
| 2026-11-15 21:28 | [SQLite 与 mysqlite 十一项 Review 循环修复](PLAN-20261115-008-model-unknown-sqlite-review-fixes.md) / [结果](PLAN-20261115-008-model-unknown-sqlite-review-fixes-OUTCOME.md) | 已完成（WORKTREE） | 十一项及精度、快照并发和 fork 边界修复；扩大回归 1535 通过、126 跳过，最终专项组合 63 通过，DuckDB 最低版 73 通过；未提交。 |
| 2026-11-22 14:49 | [SQLite 升级与目录后端十九项审查修复](PLAN-20261122-001-model-unknown-sqlite-upgrade-review.md) | 实施中 | 覆盖旧库升级、分区寻址、DDL、latest、排序及 mysqlite 批处理。 |
| 2026-11-22 15:52 | [SQLite 升级与目录后端十九项审查修复](PLAN-20261122-001-model-unknown-sqlite-upgrade-review.md) / [结果](PLAN-20261122-001-model-unknown-sqlite-upgrade-review-OUTCOME.md) | 已完成（WORKTREE） | 19 项修复并复审。最终专项 311 通过、DuckDB 最低版 116 通过。全量及其单连接复测结果见详情。 |
| 2026-11-29 16:52 | [全库 Review 修复](PLAN-20261129-001-model-unknown-full-review-fixes.md) | 实施中 | 修复 R01–R22，以及影响验收的 latest 和 CLI 测试兼容性回归。 |
| 2026-11-29 17:43 | [全库 Review 修复](PLAN-20261129-001-model-unknown-full-review-fixes.md) / [结果](PLAN-20261129-001-model-unknown-full-review-fixes-OUTCOME.md) | 已完成（WORKTREE） | 22 项已修复并逐项验证。主回归 1,798 通过、30 跳过，浏览器测试 62 通过。 |
| 2026-12-13 04:45 | [全库 Review 修复](PLAN-20261129-001-model-unknown-full-review-fixes.md) / [结果](PLAN-20261129-001-model-unknown-full-review-fixes-OUTCOME.md) | 已提交（7ca78a0） | R01–R22 修复及此前记录的验证已提交至 `master`；未推送。 |
| 2026-12-13 04:55 | [全库修复复查](PLAN-20261213-001-model-unknown-review-followup.md) | 实施中 | 复查 7ca78a0 与关联路径，优先阻止主键被改写。 |
| 2026-12-13 05:03 | [全库修复复查](PLAN-20261213-001-model-unknown-review-followup.md) / [结果](PLAN-20261213-001-model-unknown-review-followup-OUTCOME.md) | 分项完成 | 目录表主键预检专项 97 通过，1 跳过。 |
| 2026-12-13 05:04 | [全库修复复查](PLAN-20261213-001-model-unknown-review-followup.md) / [结果](PLAN-20261213-001-model-unknown-review-followup-OUTCOME.md) | 分项完成 | 修复迁移摘要残留用户信息及暂存连接参数改写。 |
| 2026-12-13 05:05 | [全库修复复查](PLAN-20261213-001-model-unknown-review-followup.md) / [结果](PLAN-20261213-001-model-unknown-review-followup-OUTCOME.md) | 分项完成 | 移除测试固定路径清理，两个并行进程各 58 通过。 |
| 2026-12-13 05:05 | [全库修复复查](PLAN-20261213-001-model-unknown-review-followup.md) / [结果](PLAN-20261213-001-model-unknown-review-followup-OUTCOME.md) | 分项完成 | 三后端浮点时钟保留单位内小数，时序专项 98 通过。 |
| 2026-12-13 05:09 | [全库修复复查](PLAN-20261213-001-model-unknown-review-followup.md) / [结果](PLAN-20261213-001-model-unknown-review-followup-OUTCOME.md) | 分项完成 | CLI 读回大字段并保留失败摘要，专项 76 通过。 |
| 2026-12-13 05:18 | [全库修复复查](PLAN-20261213-001-model-unknown-review-followup.md) / [结果](PLAN-20261213-001-model-unknown-review-followup-OUTCOME.md) | 分项完成 | 修复 Web 精确筛选和歧义条件导致的误删，HTTP 与图表 120 项通过。 |
| 2026-12-13 05:23 | [全库修复复查](PLAN-20261213-001-model-unknown-review-followup.md) / [结果](PLAN-20261213-001-model-unknown-review-followup-OUTCOME.md) | 分项完成 | 组合条件与时序限制可同时使用，独立数据库专项 236 项通过。 |
| 2026-12-13 05:43 | [全库修复复查](PLAN-20261213-001-model-unknown-review-followup.md) / [结果](PLAN-20261213-001-model-unknown-review-followup-OUTCOME.md) | 分项完成 | 修复 PostgreSQL 权限测试对无密码登录的依赖，专项 61 项及查询凭据用例通过。 |
| 2026-12-13 05:49 | [全库修复复查](PLAN-20261213-001-model-unknown-review-followup.md) / [结果](PLAN-20261213-001-model-unknown-review-followup-OUTCOME.md) | 已完成 | 8 项独立修复。非浏览器用例合并复测后 1838 通过、27 跳过，Chrome 63 项和独立大分区用例通过。 |
| 2026-12-13 05:55 | [分区读写性能复查](PLAN-20261213-002-model-unknown-partition-performance.md) | 进行中 | 对照 PostgreSQL 写入校验、目录有序查询和 Web 分页的成本及正确性。 |
| 2026-12-13 05:58 | [分区读写性能复查](PLAN-20261213-002-model-unknown-partition-performance.md) / [结果](PLAN-20261213-002-model-unknown-partition-performance-OUTCOME.md) | 分项完成 | 完成 PostgreSQL 写入校验评估，保留目录检查，专项 230 项通过。 |
| 2026-12-13 06:08 | [分区读写性能复查](PLAN-20261213-002-model-unknown-partition-performance.md) / [结果](PLAN-20261213-002-model-unknown-partition-performance-OUTCOME.md) | 分项完成 | 有序限量查询按页归并并保留并列顺序，补齐 OR 缺表报错和对照基准 |
| 2026-12-13 06:12 | [分区读写性能复查](PLAN-20261213-002-model-unknown-partition-performance.md) / [结果](PLAN-20261213-002-model-unknown-partition-performance-OUTCOME.md) | 分项完成 | Web 首页每文件仅申请一次租约，保留 NULL 检查、跨文件重复项与游标顺序 |
| 2026-12-13 06:15 | [分区读写性能复查](PLAN-20261213-002-model-unknown-partition-performance.md) / [结果](PLAN-20261213-002-model-unknown-partition-performance-OUTCOME.md) | 分项完成 | PostgreSQL one 只取最终两行，保留原用户限制、分组和排序 |
| 2026-12-13 06:18 | [分区读写性能复查](PLAN-20261213-002-model-unknown-partition-performance.md) / [结果](PLAN-20261213-002-model-unknown-partition-performance-OUTCOME.md) | 分项完成 | 单次物理文件枚举只读一次清单，避免 Parquet 逐分区扫描与重复契约解析 |
| 2026-12-13 06:32 | [分区读写性能复查](PLAN-20261213-002-model-unknown-partition-performance.md) / [结果](PLAN-20261213-002-model-unknown-partition-performance-OUTCOME.md) | 已完成 | 五项改动分别提交。按 ID 去重后非浏览器 1865 通过、27 跳过，浏览器 63 项和独立大分区测试通过，已交接。 |
| 2026-12-16 06:42 | [SQLite 多文件有序首页](PLAN-20261216-001-model-unknown-sqlite-ordered-first-page.md) | 进行中 | 分别核对连接周转、覆盖索引与全行排序成本，保留真实文件校验。 |
| 2026-12-16 06:57 | [SQLite 多文件有序首页](PLAN-20261216-001-model-unknown-sqlite-ordered-first-page.md) / [结果](PLAN-20261216-001-model-unknown-sqlite-ordered-first-page-OUTCOME.md) | 已完成（WORKTREE） | 主键非首列分区排序先核对实际首键，优先复用缓存连接。相关回归 920 通过、12 跳过，仍逐文件访问。 |
| 2026-12-25 00:49 | [SQLite 与 mysqlite 一致性修复](PLAN-20261225-001-model-unknown-sqlite-consistency.md) | 进行中 | 按本次 Review 修复 25 项，覆盖目录表、事务、连接预算和日历分区。 |
| 2026-12-25 01:11 | [SQLite 与 mysqlite 一致性修复](PLAN-20261225-001-model-unknown-sqlite-consistency.md) / [结果](PLAN-20261225-001-model-unknown-sqlite-consistency-OUTCOME.md) | 已完成（WORKTREE） | 25 项修复，新增 56 项回归，最终 2,000 通过、19 跳过、无失败。 |
| 2026-12-25 02:20 | [SQLite 复审修复](PLAN-20261225-002-model-unknown-sqlite-review.md) | 进行中 | 覆盖复审 13 项，含共享日历路由、分段统计与 mysqlite 事务和并发。 |
| 2026-12-25 02:35 | [SQLite 复审修复](PLAN-20261225-002-model-unknown-sqlite-review.md) / [结果](PLAN-20261225-002-model-unknown-sqlite-review-OUTCOME.md) | 已完成（WORKTREE） | 13 项修复，新增 48 项回归。各轮去重共 2048 通过、19 跳过、无失败。 |
| 2026-12-30 07:42 | [SQLite 复审回归修复与查询优化](PLAN-20261230-001-model-unknown-sqlite-regressions.md) | 进行中 | 覆盖十项复审意见与列投影分批读取对照。 |
| 2026-12-30 07:57 | [SQLite 复审回归修复与查询优化](PLAN-20261230-001-model-unknown-sqlite-regressions.md) / [结果](PLAN-20261230-001-model-unknown-sqlite-regressions-OUTCOME.md) | 已完成（WORKTREE） | 十项复审意见已处理。新增 54 项回归，分组合计 2102 通过、19 跳过。 |
| 2027-01-01 09:00 | [三引擎宽表读写优化](PLAN-20270101-001-model-unknown-wide-engines.md) | 进行中 | 并行核验 SQLite 页配置和写入、Parquet 批量导入、PostgreSQL 分页参数。 |
| 2027-01-01 09:29 | [三引擎宽表读写优化](PLAN-20270101-001-model-unknown-wide-engines.md) / [结果](PLAN-20270101-001-model-unknown-wide-engines-OUTCOME.md) | 已完成（WORKTREE） | SQLite、Parquet 和 PostgreSQL 读写优化，专项及集成 699 通过，11 跳过。 |
| 2027-01-01 10:04 | [SQLite 按表选页](PLAN-20270101-002-model-unknown-sqlite-page-policy.md) | 进行中 | 自动选择、新文件继承和旧表打开时补写。 |
| 2027-01-01 10:10 | [SQLite 按表选页](PLAN-20270101-002-model-unknown-sqlite-page-policy.md) / [结果](PLAN-20270101-002-model-unknown-sqlite-page-policy-OUTCOME.md) | 已完成（WORKTREE） | 旧表打开自动补写，复制后新文件继承。798 通过，11 跳过。 |
| 2027-01-01 13:45 | [SQLite 页大小复审修复](PLAN-20270101-003-model-unknown-sqlite-page-review.md) | 进行中 | 隔离迁移和 Web 检查，修复只读、损坏分段和写入重试。 |
| 2027-01-01 13:57 | [SQLite 页大小复审修复](PLAN-20270101-003-model-unknown-sqlite-page-review.md) / [结果](PLAN-20270101-003-model-unknown-sqlite-page-review-OUTCOME.md) | 已完成 | 五项复审问题均已修复，新增 19 项回归。1136 通过，12 跳过。 |

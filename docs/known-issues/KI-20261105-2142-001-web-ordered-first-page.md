# KI-20261105-2142-001：SQLite 大表有序首页仍需查询全部候选分区

- 创建时间：2026-11-05 21:42（Asia/Shanghai）。
- 模型：Codex，环境说明其基于 GPT-6；未提供可核实的完整模型 ID。
- 初始状态：未解决。
- 来源：用户反馈 `iosql web` 进入大表 Data 加载慢；本次实现按需统计时复核剩余查询成本。
- 确认版本：`WORKTREE`，基准提交 `47b8c796945aad7a710f11b93c77f88c5a2b6c00`；相关未提交文件包括 `iosql/web/static/app.js`、`iosql/web/static/js/tab-data.js`、`iosql/web/app.py` 和本次计划。工作区尚未固定为提交。引入提交未知。

## 2026-11-05 21:42 确认

对未开启物理 segment 且分区列属于主键的 SQLite 表，无筛选的 Data 首页先探测排序列是否含 NULL，再读取有序首页（`iosql/web/app.py:725`、`iosql/web/app.py:772`）。SQLite 将排序和 limit 下推到各物理文件，但 `_select_and_cases` 会遍历全部候选文件并分别执行查询（`iosql/engines/sqlite/table.py:3817`、`iosql/engines/sqlite/table.py:4256`）。条件能够裁剪分区时，候选范围可以缩小；是否扫描文件内大量行取决于索引和查询计划。

影响：分区很多、冷缓存或排序缺少合适索引时，即使只显示一页，首屏仍可能较慢。历史实测记录 `docs/dev/PLAN-069-fast-first-page-OUTCOME.md` 中的 839 MB、13 段样本冷进程首页约 5.2 秒；它不是本次用户库的冷启动测量。本次用户库临时副本在暖缓存下，从总览进入 Data 显示 200 行约 0.46 秒，未测冷缓存。

本次按需加载移除了默认的行数与 segment 统计请求，不能消除有序首页查询本身的成本。临时绕过：通过表头对时间或分区列筛选，缩小可裁剪的范围；也可按实际查询计划评估索引。不得仅依据当前分区名称假定历史布局正确而提前停止，否则可能漏行；NULL 检测和全局排序语义需保留。

关联计划：`docs/plans/PLAN-20261105-007-model-unknown-web-lazy-loading.md`。

## 2026-12-13 06:17 减少有序首页的重复访问与候选行

Codex（基于 GPT-6，精确模型 ID 未提供），时间均为 Asia/Shanghai。状态保持“未解决”。在 `f8b55af9faf949c5bfbda17e131f08c404432738` 复核此问题。`d7ec6f3d13733de09a5ce1c9e6ae1addfa32fb4d` 实现有界归并并提前结束当前文件中无法入选的有序读取。`63e794f8fd50528fda71f567984e949e4465a2a8` 合并 Web 首页检查与取页的文件租约，降序仍按完整过滤条件检查 NULL。48 个文件各 300 行、取 200 行的 SQLite 分区升序首页，预热后 5 次中位数由 376.919 ms 降至 157.004 ms，独立测得 Python 分配峰值由 6.638 MiB 降至 0.639 MiB。这是临时样本，未测用户大库冷启动。

没有可证明覆盖历史文件和外部变更的持久极值，仍逐个访问候选文件。缺少排序索引时单个文件的 SQL 仍可能扫描大量数据。原按分区列过滤的临时办法有效。详见 `docs/plans/PLAN-20261213-002-model-unknown-partition-performance.md` 和 `docs/plans/PLAN-20261213-002-model-unknown-partition-performance-OUTCOME.md`。

## 2026-12-16 06:57 减少部分有序首页的整行排序和重复建连

Codex（基于 GPT-6，精确模型 ID 未提供），Asia/Shanghai。状态保持“未解决”。WORKTREE 基准为 ，未提交改动包括 、、、 和 。

无筛选整行查询按分区键优先排序、分区键是复合主键非首列且排序列均属于主键时，已有足够候选后先按文件读取实际首键。8 文件专项中整行排序从 8 次降到 1 次。28 万行临时样本按时间降序的 Web 首页，最终工作区与基准同轮测得中位耗时为 312.360 ms 和 1567.785 ms。48 文件主键首列排序交错复测中，重复取页每次新建数据连接从 48 条降到 44 条。已验证 WAL 中的越界值、NULL、并列键、游标和并发翻页。所有候选文件仍需访问，重叠范围可能增加一次首键查询。未测用户大库冷缓存。详见[计划](../plans/PLAN-20261216-001-model-unknown-sqlite-ordered-first-page.md)和[结果](../plans/PLAN-20261216-001-model-unknown-sqlite-ordered-first-page-OUTCOME.md)。

## 2026-12-16 06:58 补全 06:57 记录的版本和文件

Codex（基于 GPT-6，精确模型 ID 未提供），Asia/Shanghai。上条记录中的反引号被命令行解释，导致基准提交和路径显示为空。经 Git 和测试文件校验，分析及验证版本为 WORKTREE，基准为 `d2f0c29c0c343bad31fcb7345bc94177e3d67952`。本轮未提交的实现和验证文件为 `iosql/engines/sqlite/table.py`、`iosql/web/app.py`、`tests/test_ordered_page_cost.py`、`tests/test_ordered_web_page.py` 和 `benchmarks/benchmark_ordered_page.py`。测量结果和“未解决”状态不变。

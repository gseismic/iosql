# 全库修复提交复查结果

- 创建时间为 2026-12-13 05:03（Asia/Shanghai），执行者为 Codex，环境说明基于 GPT-6，未提供精确模型 ID。
- 原始基准为 `7ca78a016f6bab79a62089b15fb1d10054b53435`，范围和验证标准见 [计划](PLAN-20261213-001-model-unknown-review-followup.md)。各阶段基于 WORKTREE 验证，只列该阶段相关改动，按问题单独提交。

## 目录表主键

2026-12-13 05:03（Asia/Shanghai），WORKTREE 基准同上。修改 `iosql/engines/sqlite/table.py`，新增 `tests/test_review_write_keys.py`。首次 insert_all 和 upsert_all 按声明主键检查，避免空键、替代键破坏表契约。按 sqlite3 的绑定方式识别浮点 NaN 和 NumPy 空值。非键列与 Parquet 浮点主键保留原行为。

新增用例修复前 11 项失败。修复后主键、SQLite 契约及相关回归 97 项通过，1 项跳过，Ruff 和差异检查通过。扩大回归时发现旧测试会递归删除当前目录的 database，执行到 Parquet 阶段主动中断，当时 246 项通过、1 项跳过，未执行危险用例。原目录 6 个文件 SHA-256 核对一致。按计划先隔离用例再执行全量。

# iosql 全库代码 Review

- 创建时间为 2026-11-29 16:19（Asia/Shanghai）。
- 审查模型为 Codex。环境标明基于 GPT-6，实际模型 ID 未提供，文件名采用 `model-unknown`。
- 审查基线为 `master` 的完整提交 `389420805f606b94435a393d90351fb8d885bea6`，包版本为 `0.3.0`。审查开始时工作区干净，运行验证使用该提交的归档副本。项目根的 `GOAL.md` 缺失，行为依据来自 README、仓库使用指南、接口实现及现有测试。

## 结论

**首要风险是 SQLite 和 Parquet 的条件删除。** 空分组会清空整张表。OR 条件的后一组校验失败时，前一组已经提交的删除会保留。读写主路径另有静默偏差，包括整库覆盖重命名后继续读旧目标、整数时间窗口返回错误记录，以及 Web 大整数游标舍入。建议先阻断条件删除的两条路径，再修复这些会影响数据可信度的问题。

本次记录 **22 项发现，含 P0 1 项、P1 9 项、P2 12 项**。P0 表示常规条件入口可能意外清空整张表。P1 表示可能静默删除、改写数据、返回错误记录或暴露连接凭据。P2 表示特定配置、兼容路径或使用场景会失败，或诊断结果失真。

| 编号 | 优先级 | 发现 | 确认方式 |
| --- | --- | --- | --- |
| R01 | P0 | 空条件分组使目录表全表删除 | SQLite、Parquet、PostgreSQL 对照 |
| R02 | P1 | OR 删除在完整条件校验前提交部分结果 | 三后端对照 |
| R03 | P1 | 覆盖重命名整库后，已打开实例仍读旧目标 | 两个 SQLite 实例与重新打开对照 |
| R04 | P1 | 整数时钟的时间窗口舍入到错误边界 | 三后端对照 |
| R05 | P1 | SQLite 批次尾部的类型冲突可静默落盘 | 1001 行批次与三后端对照 |
| R06 | P1 | SQLite 单整数主键的 `None` 被静默换成新 ID | 三后端对照 |
| R07 | P1 | 条件字面量被当作列引用或截去括号 | 三后端对照 |
| R08 | P1 | Web 翻页游标经 JavaScript 舍入，产生重复或漏行 | HTTP 与 JavaScript 往返 |
| R09 | P1 | CLI 导入将文本空串写成 NULL，未知布尔文本变成假 | 实际导入后读取目标 |
| R10 | P1 | 迁移摘要将带密码的连接 URI 原样写入输出 | 本地 CLI 预览与伪造凭据标记 |
| R11 | P2 | PostgreSQL 的 `BYTEA` 无法复制到两个目录后端 | PostgreSQL → SQLite、Parquet |
| R12 | P2 | DuckDB 1.5.4 的 Parquet compact 改变负零的符号 | 整理前后对照与版本复测 |
| R13 | P2 | Web 数据浏览遇到非 UTF-8 BLOB 返回 500 | 本地 HTTP 请求 |
| R14 | P2 | PostgreSQL 库身份忽略连接参数覆盖 | 实际连接两库与迁移预览 |
| R15 | P2 | 目录后端的查询对象缺少指南列出的 `.one()` | 三后端对照 |
| R16 | P2 | CLI 导出到已有目录时报告成功并留下隐藏文件 | 临时目录实测 |
| R17 | P2 | mysqlite 将名字含 `autoindex` 的用户索引视为系统索引 | SQLite 单文件实测 |
| R18 | P2 | CLI 把 compact 后的 obsolete 文件纳入当前索引诊断 | SQLite compact 与 CLI 实测 |
| R19 | P2 | Windows 跨盘符迁移和恢复遗漏公共路径异常处理 | 源码与 `ntpath` 验证 |
| R20 | P2 | CLI 二进制导出格式无法用同结构表直接导入 | JSONL、CSV 往返实测 |
| R21 | P2 | 两个基准脚本在 macOS 采集环境信息时退出 | 启动脚本实测 |
| R22 | P2 | 集成测试复用并清理固定的数据库位置 | 夹具源码与临时路径复测 |

## P0

### R01 · 空条件分组使 SQLite 和 Parquet 全表删除

当程序拼装 OR 条件时留下空分组，例如 `where=[[]]`，`Where` 会产生一个空的 AND 组。目录表的 `delete()` 逐组执行，SQL 生成器为这个组省略 WHERE。两行临时表中，SQLite 和 Parquet 都成功返回删除 2 行，读回为空。相同条件下 PostgreSQL 返回 `BadArgument`，两行保留。指南要求全表清空经显式入口完成。 [Where 解析](../../iosql/core/query/where.py#L70) · [目录表删除](../../iosql/engines/sqlite/table.py#L4869) · [删除 SQL](../../iosql/engines/sqlite/query_util.py#L279) · [PostgreSQL 守卫](../../iosql/engines/postgresql/table.py#L2100) · [使用指南](../../skills/iosql-usage/references/usage-patterns.md#L350)

建议在条件删除入口拒绝空条件、空分组及编译后没有谓词的请求。为三个后端补充空分组混入有效 OR 条件的回归，验证错误返回和数据保留。

## P1

### R02 · OR 删除在后置条件报错前已提交前一组

对两行临时表提交两组 OR 条件，第一组命中 id 1，第二组引用不存在的列。SQLite 和 Parquet 都返回 `BadArgument`，随后读回只剩 id 2。目录表先执行第一组，编译第二组时才检查列名。SQLite 单文件删除明确提交，Parquet 在该组内发布新文件。影响也及于使用同一删除入口的 Web 写模式。 [目录表分组执行](../../iosql/engines/sqlite/table.py#L4869) · [SQLite 单组提交](../../iosql/engines/sqlite/table.py#L4924) · [Parquet 发布](../../iosql/engines/parquet/table.py#L767) · [Web 删除入口](../../iosql/web/app.py#L1657)

建议在任何写入前校验完整条件，对同一物理文件合并执行 OR 谓词。验收应覆盖合法分组之后出现无效字段时整次请求零写入。

### R03 · 覆盖重命名整库后已打开的目标仍能读取旧数据

两个普通 SQLite 目录库都有 `records` 表，源为 id 1，目标为 id 2。先用第二个实例读取并缓存目标，再执行 `Database.rename(overwrite=True)`。操作成功后，重新打开目标读出 id 1，第二个实例和已缓存的表对象仍读出 id 2。普通目录重命名只重绑发起实例，其他对象依靠协调记录的代际或命名空间版本变化刷新。 [整库重命名](../../iosql/database.py#L781) · [对象重绑](../../iosql/database.py#L837) · [缓存刷新条件](../../iosql/coordination.py#L423) · [命名空间版本机制](../../iosql/coordination.py#L444)

建议将普通整库重命名纳入统一发布与失效机制，在既有独占租约内更新相关路径的命名空间。用两个预先打开的实例验证同名表、缺失表和后续读写，再覆盖跨进程。

### R04 · 时间窗口对整数毫秒时钟使用浮点乘法和向零截断

包含式起止边界同时传入 `1970-01-01T00:00:01.001Z` 时，三个后端都返回 ts 1000，正确值为 1001。起点在 epoch 之后 0.5 毫秒仍误含 ts 0，终点在 epoch 之前 0.5 毫秒也误含 ts 0。公用查询层传入上下界方向，默认实现仍对两边使用同一套浮点转换和 `int()`。该路径也用于 latest/asof 的截止点。 [时间转换](../../iosql/spec.py#L423) · [时钟取整](../../iosql/spec.py#L443) · [公共查询边界](../../iosql/core/query/timeseries.py#L100) · [约定](../../README.md#L1115)

建议采用整数微秒差计算边界。对离散整数时钟，闭区间下界向上、上界向下对齐，保留数值参数原有语义。验收覆盖 epoch 两侧、恰好落在毫秒刻度的时间及 as-of 截止。

### R05 · SQLite 只验证前 1000 行，后续类型冲突可以落盘

声明 `v: integer`，批次前 1000 行的 v 为整数，第 1001 行为字符串。SQLite 的 `write()` 成功，读回第 1001 行的 v 为原字符串。Parquet 与 PostgreSQL 在相同批次拒绝写入，行数仍为 0。目录表的预检截取前 1000 行，后续依靠 SQLite 亲和性，非数字文本可以保留在 INTEGER 列。这个行为违反指南中的固化类型承诺，可能改变排序、聚合和下游迁移结果。 [采样上限](../../iosql/engines/sqlite/table.py#L134) · [类型预检](../../iosql/engines/sqlite/table.py#L1197) · [类型冲突契约](../../README.md#L1141)

建议在绑定现有契约时对整个输入批次检查可接受的实际类型。可复用参数归一化或行迭代减少额外扫描，测试须覆盖首段以外的不兼容值以及错误批次的持久状态。

### R06 · SQLite 单整数主键的 NULL 自动分配新 ID

声明单列整数主键后，通过公开 `write()` 传入 `id=None`。SQLite 报写入 1 行并在库中生成 id 1001，Parquet 和 PostgreSQL 均返回 `BadArgument`。SQLite 入口只检查字段存在，整数主键可成为 rowid 的别名，SQL 约束无法阻止这一分配。调用者提交的身份与存储身份不同，重试可能新增另一行。 [SQLite 主键预检](../../iosql/engines/sqlite/table.py#L1340) · [建表定义](../../iosql/utils/mysqlite/sql.py#L317) · [Parquet 校验](../../iosql/engines/parquet/table.py#L385) · [PostgreSQL 校验](../../iosql/engines/postgresql/table.py#L837)

建议在契约感知写入中同时检查缺失值和 `None`，并覆盖单整数主键、复合主键和分区键。若低层工具继续支持主动分配 rowid，应明确该入口的契约。

### R07 · 字面量被重新解释成列引用

文本 WHERE 的带引号值和标为 `const` 的显式 Case，本应保留输入字符串。形似字段引用的普通字符串 `[[value]]` 穿过 `_parse_nondict_value()` 时被提取为列名，显式类型随后只覆盖 `type`，原字符串已丢失。单值 `session` 也走等值情形。用三行测试数据分别执行单值 session、引号文本 WHERE 和显式常量，三后端均返回与字面匹配不同的行，多值 session 的 IN 查询可以命中原值。 [Case 解析](../../iosql/core/query/case.py#L77) · [文本谓词](../../iosql/core/query/text_where.py#L175) · [session 条件](../../iosql/core/query/timeseries.py#L81) · [session 约定](../../README.md#L675)

建议保留显式常量的原值，让引号文本和业务筛选参数直接绑定字面量。为查询、条件删除和单值与多值的等价性补充回归。

### R08 · Web 大整数分页游标经过 JavaScript 丢失精度

对含相邻 64 位整数主键的表按 id 升序每页两行。Python HTTP 响应的首个游标为 9007199254740993。按前端实际使用的 `JSON.parse()` 与 `JSON.stringify()` 往返后，发回的值变为 9007199254740992，第二页重复读取第一页的最后一行。普通和物理 segment 游标都实测出现。向上舍入时同类问题可能跳过应返回的行。行数据本身也经同一个 JSON 解析入口。 [普通游标生成](../../iosql/web/app.py#L805) · [物理游标生成](../../iosql/web/app.py#L498) · [前端 JSON](../../iosql/web/static/js/util.js#L46) · [回传游标](../../iosql/web/static/js/tab-data.js#L611)

建议由服务端编码版本化的不透明游标，对整数按原精度解码，并为界面展示明确约定大整数传输格式。浏览器回归应翻完整表，检查上升、下降、重复和跳行。

### R09 · CLI 导入将合法文本空串和无效布尔文本改写

CLI 对 JSON、JSONL、CSV 都应用同一组类型转换。转换函数在判断列类型前把空串变成 None，把白名单外的所有布尔字符串变成 False。在有 `label: text` 和 `flag: bool` 的临时 SQLite 表导入 JSONL，输入的空标签存为 NULL，拼写错误的布尔文本存为 0，命令退出 0。这样会丢失空串、缺失值和非法输入之间的区别。 [读取输入格式](../../iosql/cli.py#L481) · [空串和布尔转换](../../iosql/cli.py#L556) · [导入批次调用](../../iosql/cli.py#L1709) · [CLI 文档约定](../../README.md#L722)

建议按格式和目标类型转换。保留 JSON 文本空串，定义 CSV 空字段语义，对不能识别的布尔标记报错并报告位置。

### R10 · CLI 迁移摘要会输出连接密码

使用带内嵌密码的 PostgreSQL 目标 URI 执行迁移预览，CLI 将 URI 原样写入标准输出的顶层和逐表 JSON 字段。临时测试仅使用随机标记，核实两处均包含该标记，预览未建立目标连接。流水线采集或分享迁移摘要时，可能将凭据一并保存。 [CLI 输出位置](../../iosql/cli.py#L1569) · [单表序列化](../../iosql/spec.py#L1517) · [全库序列化](../../iosql/spec.py#L1582)

建议在所有对外迁移摘要中统一脱敏源与目标地址，包括 URI 密码和查询参数。使用环境变量或密码文件可避免此路径下的回显。

## P2

### R11 · PostgreSQL BYTEA 无法通过 save_as 复制到目录后端

用 `blob` 契约写入 PostgreSQL 后，psycopg2 将 BYTEA 读为 `memoryview`。迁移快照将它原样放入目标批次，目录表类型推断把它识别成 text。对同一行分别执行 PostgreSQL → SQLite 和 PostgreSQL → Parquet，均在 copying 阶段报列类型冲突，正式目标未发布。两种目标都支持该契约的 BLOB 存储。 [BYTEA 映射](../../iosql/engines/postgresql/table.py#L63) · [迁移快照](../../iosql/migration_postgresql.py#L73) · [复制调用](../../iosql/migration.py#L543) · [类型推断](../../iosql/utils/column.py#L35) · [目标预检](../../iosql/engines/sqlite/table.py#L1212)

建议在来源适配层把数据库二进制对象规范成无损的 bytes，并在两个迁移方向同时断言行数和原始字节。

### R12 · DuckDB 1.5.4 下 Parquet compact 改变排序列中负零的符号

以浮点列作为 `order_key` 写入 `-0.0`。整理前读取符号为负，compact 后为正。同样的数据按 id 排序整理仍保留负零。Parquet compact 将原始行插入临时 DuckDB 表，通过 `SELECT * … ORDER BY …` 的结果重写 segment。DuckDB 2.0.0 下复测保留符号。当前依赖下限为 1.1，1.5.4 在声明的支持范围内。这个差异对按位校验或使用零符号的数值运算可见。 [Parquet 排序暂存](../../iosql/engines/parquet/table.py#L579) · [项目依赖](../../pyproject.toml#L13) · [现有回归](../../tests/test_parquet_review_regressions.py#L119)

建议在支持的版本上使排序键和原始浮点载荷独立保留。若技术上必须提高 DuckDB 下限，应同步修改依赖与兼容性说明，并覆盖首次与重复 compact。

### R13 · Web 浏览非 UTF-8 BLOB 会使整页失败

SQLite 表中有一条带任意二进制字节的 BLOB 记录，通过 Data 分页端点查询时 HTTP 返回 500，服务端异常为 `UnicodeDecodeError`。行展示路径直接返回原始 dict，交给框架默认编码器。现有通用序列化函数会以文本替换非法字节，也无法作为二进制值的无损表示。影响含普通二进制列的表，即使排序键是整数。 [Data 返回结构](../../iosql/web/app.py#L809) · [物理分页返回](../../iosql/web/app.py#L504) · [现有字节序列化](../../iosql/web/serializers.py#L20)

建议为二进制列定义可传输的表示，例如带类型标记的 base64，并让浏览、查询和导出一致使用。验收包含非 UTF-8 字节、空 BLOB 和 NULL。

### R14 · PostgreSQL 协调身份忽略生效的数据库名覆盖

两条 URI 的主机、端口和路径相同。第二条在连接参数中指定不同的 `dbname`。实际连接的 `current_database()` 返回两个不同库名，迁移预览仍报源库与目标库相同。协调资源键只从 URI 路径取库名，迁移复用该键拒绝自迁移。使用有效连接选项的部署因此可能无法迁移。 [资源键](../../iosql/coordination.py#L86) · [迁移身份比较](../../iosql/migration.py#L625)

建议按 libpq 生效的连接参数计算身份，覆盖 `dbname`、主机和端口。对仅靠字符串无法可靠归一的配置，预览应给出明确限制，正式执行应使用实际连接身份判定。

### R15 · 公开的 query().one() 在目录后端缺失

仓库使用指南将 `.one()` 列为通用查询终结方法。对相同的一行普通表调用 `table.query(limit=1).one()`，PostgreSQL 返回该行，SQLite 和 Parquet 抛 `AttributeError`。目录引擎的 `.one()` 仅出现在 latest 的对象上。用户按指南编写的通用代码切换后端时会中断。 [使用指南](../../skills/iosql-usage/SKILL.md#L213) · [目录查询对象](../../iosql/engines/sqlite/table.py#L222) · [PostgreSQL 查询对象](../../iosql/engines/postgresql/query.py#L134)

建议统一实现查询终结方法，明确空结果和多行结果行为，或在所有指南中准确标明支持范围。

### R16 · CLI 把已有目录当作导出文件并报告成功

将 `--output` 指向已有目录，命令返回 0，摘要回显该目录为 output。实际结果留在目录内部的隐藏临时文件。原因是 `shutil.move()` 将已有目录当作容器，而导出流程在移动后按成功清除临时状态。依赖返回路径打开文件的自动化会失败。 [导出输出路径](../../iosql/cli.py#L1635) · [移动与汇报](../../iosql/cli.py#L1661) · [输出文件约定](../../README.md#L724)

建议拒绝目录和其他非普通文件目标。在同一文件系统内使用明确的文件替换，跨文件系统时在目标目录暂存完整文件后再替换。验收覆盖已有目录、成功后路径以及写入失败。

### R17 · mysqlite 以索引名称子串识别自动索引

针对普通业务列 `autoindex_label` 调用 `Table.create_index()`。索引存在且表级索引列表可见，数据库级的默认列表却为空，调用 `Database.drop_all_indices()` 后该用户索引也仍存在。数据库级过滤通过名称包含 `autoindex` 来判断，忽略了 SQLite 对索引来源的记录。 [数据库级索引过滤](../../iosql/utils/mysqlite/database.py#L409) · [批量索引清理](../../iosql/utils/mysqlite/database.py#L489) · [表级索引来源](../../iosql/utils/mysqlite/table.py#L826)

建议从 SQLite 的索引来源元数据区分用户索引与约束索引。验收同时创建名字含 `autoindex` 的用户索引和自动生成的约束索引。

### R18 · CLI 索引诊断把 obsolete 文件作为生效分区

对分段 SQLite 表执行 compact，保留 obsolete 文件，再用正式 API 为当前文件建索引。CLI `index check` 仍报告四个已废弃文件的索引缺失并返回 2。诊断通过目录 glob 读取全部 SQLite 文件，建索引按 manifest 的可见引用执行。由此，使用同一诊断路径的 `doctor --fix` 无法通过重建当前布局消除这类误报。 [CLI 文件枚举](../../iosql/cli.py#L659) · [CLI 缺失判定](../../iosql/cli.py#L684) · [修复与复查](../../iosql/cli.py#L1834) · [引擎索引维护](../../iosql/engines/sqlite/table.py#L4720)

建议诊断和修复复用同一组已发布物理引用，历史文件通过显式诊断选项查询。验收应保留 compact 生成的历史文件，并检查索引状态和退出码。

### R19 · Windows 跨盘符迁移及恢复遗漏公共路径异常处理

迁移入口的第一次重叠检查已经处理不同盘符的 `ValueError`，解析 URI 之后再次直接调用 `os.path.commonpath()`。恢复使用的快照发布也有相同调用。在标准库 `ntpath` 对 C 盘和 D 盘路径验证，结果抛 `ValueError`。由此可定位 Windows 上走到该分支会在正常迁移或恢复前失败。本次未在 Windows 原机执行。 [第一次检查](../../iosql/migration.py#L586) · [第二次检查](../../iosql/migration.py#L639) · [快照路径检查](../../iosql/migration.py#L810) · [CLI 恢复调用](../../iosql/cli.py#L2115)

建议复用处理不同盘符的路径包含判断。补充跨盘符的迁移、恢复和同盘目录重叠测试。

### R20 · CLI 二进制导出格式与导入不对称

含原始 BLOB 的表成功导出为 JSONL 和 CSV。JSONL 使用 base64，CSV 写出 Python 字节字面量的文本。用同结构表导入这两份文件，两次均返回 1。导入阶段缺少 BLOB 解码，CSV 行输出也未调用帮助中描述的 base64 转换。 [JSON 字节编码](../../iosql/cli.py#L316) · [格式帮助](../../iosql/cli.py#L1621) · [CSV 写入](../../iosql/cli.py#L643) · [导入类型转换](../../iosql/cli.py#L556)

建议为支持的文件格式约定二进制编码及解码方式，区分普通文本、空值和空字节串。为兼容既有输出，可使用显式编码标记或导入参数。

### R21 · 两个基准脚本在 macOS 采集环境信息时退出

在可正常运行 PostgreSQL 的 macOS 主机上，查询基准读取不存在的 `/proc/cpuinfo`，尚未开始测量便报错。临时替换 CPU 信息采集后，可进入查询负载，流式工作进程仍依赖 Linux 的 `/proc/self/statm`。SQLite 写入诊断获得 Git 基线后因系统没有 `findmnt` 退出，临时替换挂载信息采集后 14 个小样本场景完成。 [PostgreSQL 环境采集](../../benchmarks/benchmark_postgresql_query.py#L151) · [RSS 采集](../../benchmarks/benchmark_postgresql_query.py#L40) · [SQLite 诊断采集](../../benchmarks/diagnose_sqlite_write.py#L299) · [基准入口说明](../../README.md#L1137)

建议复用已有的跨平台文件系统信息函数，并允许不可用的机器元信息为空。若某项脚本需要 Linux，请在执行前报告具体前置条件。

### R22 · 集成测试复用并清理固定的数据库位置

两个 SQLite 集成模块在每个用例前后递归清除固定的系统临时目录。并行跑套件或运行不同工作树的同一测试时，会共享并删除对方的测试数据。部分 PostgreSQL 集成测试在未设置 `POSTGRES_DSN` 时尝试默认本机连接，并在已连接的库中删除固定表名。评审回归将前者重定向到本次的独立卷，并给后者提供独立实例。 [SQLite 集成夹具](../../tests/test_partition_integration.py#L23) · [分区测试夹具](../../tests/test_partition.py#L188) · [PostgreSQL 默认连接](../../tests/engines/postgresql/test_postgresql.py#L10) · [PostgreSQL 夹具清理](../../tests/engines/postgresql/test_postgresql.py#L35)

建议使用 pytest 的 `tmp_path` 或 `tmp_path_factory`，仅在显式提供测试 DSN 时执行有写入的 PostgreSQL 集成测试，并使用每轮独立的 schema 或随机对象名。

## 已知事项

- PostgreSQL 对重复请求的 symbol 返回重复行，SQLite 与 Parquet 按首次命中顺序合并。现有跨后端测试在本基线可复现。该项沿用已有问题编号。 [已知问题 KI-20261122-1526-001](../known-issues/KI-20261122-1526-001-latest-duplicate-symbols.md) · [回归](../../tests/engines/postgresql/test_query_performance.py#L79)
- SQLite 有序首页仍遍历候选物理文件，已有记录说明冷缓存及索引不足时的代价。本次核实了当前调用链，未做业务规模冷缓存测量。 [已知问题 KI-20261105-2142-001](../known-issues/KI-20261105-2142-001-web-ordered-first-page.md) · [首页探测](../../iosql/web/app.py#L750) · [有序查询](../../iosql/engines/sqlite/table.py#L4276)
- 当前 CLI 测试在 Typer 0.19.2 与 Click 8.3.0 的专项运行中有 5 项失败及 1 项通过。4 项直接解码含标准错误输出的混合捕获结果，另 1 项访问该 Typer 版本中不存在的 `typer.core.rich`。实际子进程中的迁移预览可独立解析标准输出的 JSON，进度出现在标准错误。 [待办 TD-20261115-1621-001](../todos/TD-20261115-1621-001-cli-test-dependency-compatibility.md) · [测试兼容夹具](../../tests/conftest.py#L8) · [帮助测试](../../tests/test_migrate_progress.py#L158)
- PostgreSQL 分区写入仍会检查现有子分区边界和持久契约。高分区数下的校验成本沿用已有待评估记录。 [待办 TD-20261105-1817-001](../todos/TD-20261105-1817-001-pg-partition-validation-performance.md) · [写入校验](../../iosql/engines/postgresql/table.py#L853)

## 覆盖范围

审查覆盖所有已跟踪的第一方代码目录和入口。模块阅读侧重接口语义、数据布局、持久化顺序、失败恢复和资源边界。全量回归覆盖可收集的测试，独立探针验证关键行为。下表记录各组检查的入口和重点。

| 代码范围 | 审查与验证重点 |
| --- | --- |
| `iosql/__init__.py`、`iosql/database.py`、`iosql/table.py`、`iosql/spec.py`、`iosql/partition/`、`iosql/core/query/` | 类型与契约的构造、默认值、分区映射、条件编译、查询结果一致性 |
| `iosql/engines/sqlite/`、`iosql/utils/mysqlite/` 及公用 SQLite 工具 | 分区写入与主键、schema 演进、排序裁剪、compact、索引、连接复用、事务和旧 NumPy 主键 |
| `iosql/engines/parquet/`、`utils/parquet_files.py`、`_parquet_flat_publish.py` | 数据片集合、追加与重写、压缩和 NULL 语义、跨文件读取及平坦发布 |
| `iosql/engines/postgresql/`、`coordination_postgresql.py`、`migration_postgresql.py` | 连接与事务、分区 DDL、角色授权、批量写入、原生时序查询、暂存和正式事务 |
| `iosql/migration.py`、`coordination.py`、`file_lock.py`、URI 及存储标识工具 | 目标识别、进程和库锁、发布恢复、快照、目录代际和对象失效 |
| `iosql/cli.py`、`cli/`、`iosql/web/` 和自有静态资源 | 命令输入输出与维护、API 错误形状、过滤与翻页、浏览器事件和生命周期 |
| `pyproject.toml`、`tests/`、`examples/`、`skills/iosql-usage/examples/`、`benchmarks/` | 安装产物、可运行示例和镜像、用例约束、基准前置条件及小数据执行 |
| `docs/` 下的历史探针和原型、`iosql/web/static/vendor/` | 历史 Python 探针和原型脚本做语法检查，第三方前端资源核对打包与加载 |

## 验证

主环境为 macOS，Python 3.11.15，SQLite 3.53.0，DuckDB 1.5.4，PostgreSQL 14.19，psycopg2 2.9.10，pytest 8.4.2，FastAPI 0.121.0。回归使用 Typer 0.12.5 与 Click 8.1.8，另在 Typer 0.19.2 与 Click 8.3.0 下验证 CLI 兼容性。PostgreSQL 读写、迁移和权限用例使用隔离实例，凭据用例连接同一实例的密码认证测试库。测试与探针使用新建临时数据库。

| 验证 | 结果 |
| --- | --- |
| 主回归 `tests/` | 收集 1795 项，**1764 通过、4 失败、27 跳过、0 错误**，用时 340.51 秒。浏览器在独立套件执行。三个大数据集成用例均通过。 |
| Web 浏览器套件 | **60 通过**。Playwright 1.55.0 通过临时启动包装使用本机 Chrome 150，覆盖只读与写模式、翻页、筛选、图表及异步切换。 [浏览器测试](../../tests/test_web_browser.py#L47) |
| 独立大数据集成用例 | 将常规测试文件名规则未收集的 `tests/01_large_partition.py` 显式执行，**1 项通过**。用例写入 50,000 行并查询时间窗。 [用例](../../tests/01_large_partition.py#L20) |
| SQLite 与 Parquet 查询差分 | **216 组对照通过**。同一数据在单文件、range 分区、range + segment 之间比较 `select()` 与有序流，覆盖 AND/OR、IN、BETWEEN、NULL、多列排序和 limit。 |
| Parquet 整理版本复测 | DuckDB 2.0.0 下，现有的浮点与二进制值保真用例 **6 项通过**。1.5.4 下按浮点列排序的负零变更见 R12。 [现有回归](../../tests/test_parquet_review_regressions.py#L119) |
| 低版本冒烟 | Python 3.9.20、SQLite 3.37.0、DuckDB 1.1.3、Typer 0.9.0 的库导入、CLI 帮助、Web 工厂、SQLite → Parquet 行数校验及重新查询均完成。 |
| 跨文件系统迁移 | 在 macOS 的两个设备之间，将 SQLite 数据用独立工作区迁移到 Parquet。发布成功，目标 12 行验证通过。 |
| 静态检查 | 215 个 Python 文件按 Python 3.9 语法解析，8 个自有 JavaScript 文件和 1 段原型内联脚本通过 `node --check`，两个 Bash 文件通过 `bash -n`。生产 Python、CLI、示例与基准的 `ruff check` 通过。 |
| wheel 安装冒烟 | 构建、安装及 Web 静态资源访问用例通过。 [打包用例](../../tests/test_distribution.py#L11) |
| 示例和镜像 | 两处示例目录各 42 个文件，逐字节一致。示例场景、已有库例子和 PostgreSQL 凭据模块分别通过 118、10、15 项。复制的 PostgreSQL 启动示例连续执行两次成功，复用同一个临时实例。 [独立脚本测试](../../tests/test_example_scenarios.py#L156) · [凭据用例](../../tests/test_postgresql_credentials.py#L75) |
| 基准冒烟 | 写入、连接压力、批次扫参、SQLite/Parquet 宽表对照 4 个脚本完成。SQLite 写入诊断和 PostgreSQL 查询基准的原始入口受本机平台限制，详见 R21。 |

四项主回归失败分别为 PostgreSQL 的 `test_latest_semantics_match_sqlite[kwargs2]`，以及 Parquet 的 `test_compact_preserves_nan_null_infinities_and_other_values` 按 `value` 排序时的连接预算 1、2、32 三个参数化用例。前者对应已知问题 KI-20261122-1526-001，后三项对应 R12。27 项跳过集中在废弃接口、Linux 的 `/proc` 与内存文件系统条件、大小写敏感目录和 Windows 专用语义。 [PostgreSQL 失败断言](../../tests/engines/postgresql/test_query_performance.py#L90) · [Parquet 失败断言](../../tests/test_parquet_review_regressions.py#L144)

首轮验证受磁盘空间不足影响。后续使用独立内存卷和全新归档，修正了旧字节码路径，以及临时 pytest 启动器在 macOS 子进程中的重复启动问题。最终回归的包装仅配置测试依赖、隔离连接和两个旧测试的固定目录。232 个已跟踪的代码及构建配置文件与基准提交逐文件核对一致。Windows 的文件共享删除、目录 junction、真正的断电恢复和生产规模容量仍需相应环境验证。

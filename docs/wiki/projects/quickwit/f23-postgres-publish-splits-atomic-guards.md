---
project: quickwit
feature: postgres-publish-splits-atomic-guards
title: "Postgres 元存储的发布事务：一条语句同时推进 checkpoint、发布 staged 与标记 replaced"
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-metastore/src/metastore/postgres/metastore.rs
    symbols: [stage_splits, publish_splits, index_metadata, index_opt, index_opt_for_uid, try_apply_delta_v2, run_with_tx, convert_sqlx_err]
  - path: quickwit/quickwit-indexing/src/actors/uploader.rs
    symbols: [stage_splits, upload_split]
---

# Postgres 元存储的发布事务：一条语句同时推进 checkpoint、发布 staged 与标记 replaced

## 先讲个场景

索引的正文文件已经传到对象存储，现在要让搜索端「看见」这批数据：新 split 要从 staged 变成可见，被合并替换掉的旧 split 要下线，写入位点要向前推进一格。这三件事若分三次提交，中途失败就会留下一种奇怪的中间态——新数据可见但位点没动，或位点先动了但搜索还看不到那批数据。

更麻烦的是，这些前提本身也可能不成立：新 split 也许根本没登记成功（上传前那一步失败），旧 split 也许已被别的批次标过删除，或者请求里的发布令牌与 shard 上记录的令牌不相等。此时如果先改后查，事务回滚仍会留下一次浪费的 IO 与一次误导性的日志；如果只报一个笼统失败，运维就分不清该重建哪一格。

Quickwit 的 Postgres 元存储把这条操作收进一个事务，并用一条带 `WITH` 子句的 `UPDATE` 同时完成三事，还附带一组「结果计数」把失败原因分开：不存在、不在 staged、未被标记删除，三种前置条件各自对应一个错误。这样做的代价是 SQL 变长，好处是任何一项不满足都整体回滚，不会留下半个发布。

## 一句话职责

`publish_splits` 在一个事务里先对 `indexes` 行加锁读元数据，若请求带 checkpoint delta 就先按 source 的写入模式应用它（shard API 需要发布令牌，否则沿用 `try_apply_delta`）；随后执行一条由 `input_splits`、`updated_index_metadata`、`updated_splits` 三个 CTE 组成的语句，只有在**没有任何 split 的实际状态与期望状态不符**时才更新索引元数据、把 staged 改为 published、把 replaced 改为 marked，最后按聚合计数决定是返回空成功还是三类错误之一。

## 机制是什么

### 期望状态与实际状态在一条语句里对账

`input_splits` 把两组输入合并成「split_id + 期望状态」：`staged_split_ids` 期望 `Staged`，`replaced_split_ids` 期望 `Published`。它用左连接去读同索引下的实际 `split_state`，并加 `FOR UPDATE` 锁住这些行。于是每个输入 id 都变成四选一：不存在（`actual` 为空）、状态相符、状态不符。

`updated_index_metadata` 与 `updated_splits` 都带同一个 `NOT EXISTS` 守卫：只要 `input_splits` 里有一条 `actual_split_state != expected_split_state`，这两个 `UPDATE` 就一行都不改。这实现了「要么全部相符，要么一个都不动」——它不依赖调用方先查一遍再改，而是把判断嵌到写入的 `WHERE` 里，避免检查与更新之间的竞态。

<figure class="wiki-viz" data-viz="quickwit-f23-publish-guard" data-kind="flow-chart" data-title="一条语句三处写入共享同一守卫：任一状态不符则 checkpoint 与状态迁移都不执行"></figure>

### staged 先登记，才允许上传

同一后端里的 `stage_splits` 是发布之前的那一半。它把一批 `SplitMetadata` 序列化成 JSON，与时间范围、tags、`delete_opstamp`、成熟度时间戳、`node_id` 一起通过 `UNNEST` 送进一条 `INSERT ... ON CONFLICT(index_uid, split_id) DO UPDATE`；冲突分支只在**现有行仍是 `Staged`** 时才覆盖字段并刷新两个时间戳。返回值是 `RETURNING split_id`，若数量少于输入数量，就按差集报 `FailedPrecondition`「splits are not staged」。

这条冲突条件决定了重新 stage 的语义：同一 split 若已被发布，重复 stage 不会把它的状态改回 staged，也不会覆盖元数据；调用方会看到数量不匹配而失败。上传侧在 `stage_splits` 成功之后才逐条 `store_split`，顺序上正好利用这一点——文件先被记账，再落地。

## 数据结构长什么样

### 行级的表与请求载荷分开存

| 层 | 存了什么 | 本页关注的区别 |
|---|---|---|
| `indexes` 行 | `index_uid`、`index_id`、`index_metadata_json` | 发布时整份 JSON 被整体替换；没有逐字段更新 checkpoint 的路径。 |
| `splits` 行 | `split_id`、`split_state`、`time_range_*`、`tags`、`split_metadata_json`、`delete_opstamp`、`maturity_timestamp`、`node_id`、两个时间戳 | 状态是这一行上可变的列；元数据 JSON 是发布后不再变的载荷。 |
| 请求里的 `split_metadata_list_serialized_json` | 一整段 JSON 数组 | proto 只带字符串，字段演进由 serde 承担；stage 时逐条解出再拼列。 |
| `staged_split_ids` / `replaced_split_ids` | 两组字符串数组 | 它们只是输入清单，不携带期望以外的信息；期望状态由代码写死在 SQL 里。 |

`SplitState` 在 `splits` 行上以字符串存储（`as_str()` 参与绑定），而发布查询用字面量 `'Staged'`、`'Published'` 与 `CASE` 比较。这意味着状态集合是枚举与 SQL 字符串两处共同维护的常量，任何一侧改名都会让守卫判断失效，而不是编译期错误。`IndexCheckpointDelta` 也一样：它在请求里是序列化 JSON，进事务前先 `deserialize_index_checkpoint()`，失败直接作为 `MetastoreError` 返回，不会带着坏载荷进入 SQL。

状态列是 `VARCHAR(30)` 且 `NOT NULL`，没有数据库层的「枚举约束」；非法字符串不会被 SQL 拒绝，只会在后续比较中表现为「期望与实际不符」。这既是灵活性来源（新增状态只需改应用层），也是风险：一次拼写错误的绑定值会让所有发布都落到 `FailedPrecondition`，而错误文案仍写着「未 staged」，指向的不是真正原因。

`stage_splits` 的批量写法把「每行若干列」重组成八个并列数组再 `UNNEST`，这要求所有数组长度严格相等：`split_ids`、时间范围起止、tags、元数据 JSON、`delete_opstamp`、成熟度时间戳、`node_id` 都按同一个循环追加。若某一列被漏追加一次，`UNNEST` 会因长度不匹配而定义不清——代码里没有做长度断言，正确性依赖那个唯一的 `for` 循环不被打断。

### 表上还有触发器与约束在参与同一行

`splits` 行的 `split_id` 是主键，`index_id` 有外键指向 `indexes`；建表脚本还挂了 `AFTER INSERT OR DELETE OR UPDATE` 的触发器 `quickwit_set_index_update_timestamp_on_split_change`，它把该行的 `update_timestamp` 写回对应 `indexes` 行。也就是说，`updated_splits` 每改动一行 split，`indexes.update_timestamp` 也会被触发器改动；这与 `updated_index_metadata` 显式替换整份 `index_metadata_json` 是两条不同的写入路径，同一条语句里都可能触达 `indexes`。

这两个路径不共享一个「版本号」：触发器只改时间戳，JSON 替换只改内容，二者没有把「哪一次发布」编码进任何列。因此事后从表里读到的索引状态，是内容、时间戳与 split 行的组合，而不是一份带序号的提交记录。

## 怎么实现的

### 事务里的读锁与 checkpoint 分支

`publish_splits` 开事务后立刻调 `index_metadata(tx, index_id, true)`，这个封装最终走 `index_opt`，`lock=true` 时在 SQL 末尾追加 `FOR UPDATE`。拿到行后再比对 `index_metadata.index_uid != index_uid`：表示索引名还在，但已被重建为另一个 uid，于是返回 `NotFound(Index)` 而不是继续发布。这一步把「同名索引已换身份」与「索引根本不存在」区分在不同查询结果上——前者是行存在而 uid 不符，后者是 `index_metadata` 因 `fetch_optional` 为空直接报缺。

若请求带 checkpoint delta，则按 source 的 `source_params` 分路。走 shard API 的来源必须提供 `publish_token`，缺失时直接 `InvalidArgument`；否则调用 `try_apply_delta_v2`，它按 `(index_uid, source_id, shard_id)` 锁住 shard 行，数量不等于分区数就报 `NotFound(Shard)`，并逐条比对发布令牌。不走 shard API 的来源则直接对 `index_metadata.checkpoint` 调 `try_apply_delta`，失败被包装成 `FailedPrecondition(CheckpointDelta)`。两条路径都在同事务内完成，因此「checkpoint 写了但 split 没发布」不会作为成功结果提交。

### 三处写入与一组计数

`updated_index_metadata` 的 `UPDATE` 条件除了 `index_uid` 还要求 `NOT EXISTS` 状态不符；`updated_splits` 把 `Staged` 置为 `Published`、其余置为 `MarkedForDeletion`，并同时写 `update_timestamp` 与 `publish_timestamp`（都取 UTC 当前时刻）。注意 `CASE split_state` 的「其余」分支落在 `MarkedForDeletion`，这依赖 `input_splits` 只包含两类输入：不在这两组里的 split 不会被这条语句碰到。

最后的 `SELECT` 用五个 `COUNT/ARRAY_AGG` 给出：staged→staged 的条数、published→published 的条数、实际状态为空（不存在）的 id、期望 staged 却非 staged 的 id、期望 published 却非 published 的 id。

这三组 `ARRAY_AGG ... FILTER` 的过滤条件互不重叠：为空者是「不存在」，另两组分别按各自的期望状态挑出状态不符者。因此三类错误清单不可能同时包含同一个 id，调用方按顺序检查也不会漏掉原因。调用方按顺序检查：有不存在者先报 `NotFound`，再有状态不符者报 `FailedPrecondition`，两条文案分别写「splits are not staged」与「splits are not marked for deletion」。计数不为零却在错误清单里为空是不可能的，因为三类数组覆盖全部不符情形。

<figure class="wiki-viz" data-viz="quickwit-f23-publish-outcomes" data-kind="matrix-grid" data-title="五组计数分别对应成功与三类失败，空数组才是放行条件"></figure>

## 一次操作里数据怎么变

设索引有已发布的旧 split `s1`，现在上传完成批次要发布新 split `s2`、并替换 `s1`。事务开始，`indexes` 行被 `FOR UPDATE` 锁住；校验 uid 一致。请求里带上 checkpoint delta 与 shard 清单，`try_apply_delta_v2` 锁住对应 shard，令牌与位点都对上。随后主语句的 `input_splits` 得到两行：`(s2, Staged, 实际 Staged)`、`(s1, Published, 实际 Published)`，守卫 `NOT EXISTS` 成立，于是 `indexes` 的 JSON 被替换为含新 checkpoint 的版本，`splits` 里 `s2` 变为 `Published`、`s1` 变为 `MarkedForDeletion`，两者都拿到新的两个时间戳。五个计数给出 1 与 1，两个状态不符数组为空，函数返回空成功。

若 `s2` 因为上传前的一次失败根本没 stage 成功，`input_splits` 中它的 `actual_split_state` 为空；守卫不成立，索引元数据与两个 split 状态都没有被改。计数回传 `not_found_split_ids=[s2]`，调用方返回 `NotFound`。进程重试时，需要先重新 stage `s2`，否则同一条发布仍然会以同样的原因失败——错误是可判定的前置条件，不是暂时性故障。

若 `s1` 在本次发布之前已被别的批次标记删除，`input_splits` 记录 `(s1, Published, MarkedForDeletion)`，守卫不成立，`not_marked_split_ids` 里出现 `s1`，返回 `FailedPrecondition`。此时 checkpoint delta 也没有被提交：整个事务回滚，shard 行上的锁随事务释放。花在这次失败上的元数据写入为零，但对象存储里新 split 的文件已经存在——这属于下一层（文件与账本不一致）的清理话题，不在本页的提交语义内。

若 `replaced_split_ids` 为空而只发布新 split，语句依然成立：`input_splits` 只有 staged 一组，`updated_splits` 的「其余」分支没有行可命中，`num_marked_splits` 为 0。这解释了为什么同一段 SQL 既能处理纯新增发布，也能处理合并替换，不需要两条代码路径。

第四个场景是「同名索引被重建」。`indexes` 行还在，`index_id` 相同，但 `index_uid` 已经换成新值；`index_metadata` 能查到行，随后的 uid 比对失败，返回 `NotFound(Index)` 而不是某个 split 的前置条件错误。这一步发生在任何 split 对账之前，因此这类失败不会顺带改动 staged 或已发布的任何一行；它提醒调用方先处理索引身份，而不是反复重试发布。

## 关键取舍

- **用一条语句完成三写。** checkpoint、split 状态与索引元数据在同一 `WITH` 链上，任一不符即整体不动，这比「先查后改」少一次窗口。代价是 SQL 维护成本高：期望状态是字面量、失败分类靠聚合计数，新增一类状态要同时改枚举、SQL 与错误映射。
- **stage 的冲突分支只在仍为 staged 时覆盖。** 这让重复 stage 既不会复活已发布的 split，也不会悄悄改掉它的元数据；代价是调用方必须把「数量不匹配」当成前置条件失败，而不是幂等成功。
- **checkpoint 分路在事务内完成。** shard API 需要发布令牌，传统 source 直接推进 checkpoint，两条路径的写入都在同一事务，失败时不留半格位点。代价是发布函数同时承担了「校验 shard 令牌」的职责，调用方需理解两种来源的语义差异。

## 边界与常见误解

- **发布成功不证明文件已存在或未损坏。** 事务只校验元数据与状态，不读取对象存储里的 split 文件；源码里的硬规矩是「有文件就必须已在元存储登记」，登记在前、文件在后，因此账本成功不代表文件层同步成功。
- **`NOT EXISTS` 守卫不是逐行条件。** 它的作用是让两个 `UPDATE` 在任一不符时整体跳过，而不是只跳过有问题的那几行；正确结果是「全部成功」或「一条都不动」，不存在部分发布。
- **状态字符串在两处硬编码。** `SplitState::as_str()` 给出的值与 SQL 中的字面量必须一致；改动枚举的字符串表示不会引起编译错误，却会让守卫的 `CASE` 与期望状态失去对应。读这段代码时不要把「状态枚举存在」当成「状态比较集中在一处」。
- **触发器回写的时间戳不是 checkpoint 的证明。** split 行的 `update_timestamp` 被触发器传播到 `indexes`，因此索引级「最后修改时间」会随任一 split 变动而变；它不记录是哪一次发布推进了位点，也不能用来判断某个 checkpoint 是否已被提交。

## 源码落点

- [stage_splits 的批量 upsert 与冲突条件](/D:/opensource-repos/search/quickwit/quickwit/quickwit-metastore/src/metastore/postgres/metastore.rs#L672-L774)：八列 `UNNEST`、`ON CONFLICT` 只在 Staged 时覆盖、`RETURNING` 与差集报错。
- [publish_splits 的事务与三写](/D:/opensource-repos/search/quickwit/quickwit/quickwit-metastore/src/metastore/postgres/metastore.rs#L777-L942)：uid 校验、checkpoint 两路、三个 CTE 与五组计数。
- [index_metadata 与加锁读](/D:/opensource-repos/search/quickwit/quickwit/quickwit-metastore/src/metastore/postgres/metastore.rs#L223-L284)：`FOR UPDATE` 如何按 `lock` 参数追加到查询。
- [shard 级 checkpoint 校验](/D:/opensource-repos/search/quickwit/quickwit/quickwit-metastore/src/metastore/postgres/metastore.rs#L286-L322)：分区数量核对与令牌比对的行级锁读。

## 参考

- [Quickwit Postgres 元存储实现](https://github.com/quickwit-oss/quickwit/blob/main/quickwit/quickwit-metastore/src/metastore/postgres/metastore.rs)：本页依据的源码位置；未在本机构建 Quickwit、未运行 Postgres 元存储测试。
- [PostgreSQL 数据修改型 CTE 文档](https://www.postgresql.org/docs/current/queries-with.html#QUERIES-WITH-MODIFYING)：`WITH` 中 `UPDATE` 的执行与可见性规则，用于理解守卫语义；不代替对 Quickwit 代码路径的逐行核对。

## 与主核 / AI 的关系

检索系统在「写入可见」与「位点推进」之间做原子提交，是让搜索结果与重放位置一致的关键。对依赖检索索引的模型上下文来说，一次发布只说明元数据层面的可见性切换成功，不说明正文文件已可读、也不说明下游检索会立刻看到新分片。把本页的事务当成数据完整性证明，会把文件层与查询层的检查省掉；反过来，若把「有一条 split 不存在」当作暂时性故障盲目重试，就会在已发布的旧 split 上重复失败。

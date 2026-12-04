---
project: quickwit
feature: split-lifecycle
title: Split 的三态生命周期与内嵌恢复元数据
page_type: feature
schema_version: 1
refs:
  - path: quickwit/quickwit-metastore/src/split_metadata.rs
    symbols: [SplitMetadata, SplitState, SplitMaturity, Split, SplitInfo]
  - path: quickwit/quickwit-proto/protos/quickwit/metastore.proto
    symbols: [SplitRecoveryMetadata, StageSplits, PublishSplits, MarkSplitsForDeletion, ListStaleSplits]
  - path: quickwit/quickwit-indexing/src/models/split_attrs.rs
    symbols: [SplitAttrs, create_split_metadata, replaced_split_ids]
  - path: quickwit/quickwit-metastore/src/split_metadata_version.rs
    symbols: [VersionedSplitMetadata]
---
## 一句话职责

把「一个不可变的 Tantivy 索引分片」从暂存、可搜索到待删除的三态迁移，连同它的不可变元数据、成熟度与内嵌恢复信息，统一记在 metastore 里。

## 机制是什么

Quickwit 的索引不是一棵可原地更新的树，而是一组 `.split` 单文件的集合；split 是运维与并发的原子单位，`SplitMetadata` 是它在 metastore 里的记账条目。仓库文档开门见山：「Quickwit's index are divided into small independent immutable piece of index called split.」

**三态生命周期是整套容错的地基。** `metastore.proto` 在 `MetastoreService` 定义之前用一大段注释交代了状态机：`Staged`（文件可能已开始上传）、`Published`（可搜索）、`MarkedForDeletion`（待删除），并给出两条硬约束：「If a split has a file in the storage, it MUST be registered in the metastore」与「Before creating any file, we need to stage the split.」这两句话把「存储里有文件」与「元数据有记录」绑成不变式：崩溃恢复时只要扫一遍 `Staged` 就能回收半成品，不必比对对象存储清单。

**元数据只能向后读，不能向旧写。** `SplitMetadata` 的文档注释是「This struct can deserialize older format automatically but can only serialize to the last version」，实现上用 `#[serde(into = "VersionedSplitMetadata")]` 与 `#[serde(try_from = "VersionedSplitMetadata")]` 把「读旧写新」钉在类型系统里，兼容逻辑收在两个影子结构 `VersionedSplitMetadata` 与 `SplitMetadataV0_8` 中。

**字段设计处处在为「不做 IO 就能裁剪」服务。** `num_docs` 供规划期估算查询成本；`uncompressed_docs_size_in_bytes` 的注释特意澄清「Note this is not the split file size. It is the size of the original JSON payloads.」；`time_range` 让时间过滤在规划期就跳过整个 split；`tags` 是 `{field_name}:{field_value}` 的集合，并额外塞一条 `{field_name}!` 表示该字段确实注册在 `tag_fields` 里；`footer_offsets` 的注释是「make it possible to download the footer in a single call to `.get_slice(...)`」——它让打开一个远端 split 只需一次范围请求。

**成熟度决定「还会不会被合并」。** `SplitMaturity` 只有两态：`Mature`（不再参与合并）与 `Immature { maturation_period }`，判据是 `is_mature` 里 `create_timestamp + maturation_period <= now`。默认成熟期 48 小时；`maturity_unix_timestamp` 对已成熟返回 0，正好对齐 Postgres 里 `maturity_timestamp` 列的排序语义。

**split 自己带着恢复元数据。** proto 里 `SplitRecoveryMetadata` 的头注释是「Immutable metadata embedded directly in a split so that the metastore split metadata can be reconstructed if the metastore database is lost」，字段中还有 `parent_split_ids`——「Split IDs directly replaced when this split was published.」。这意味着元数据库整体丢失时，扫一遍 split 文件就能重建 split 表与血缘。

## 怎么实现的

**元数据在索引侧成型，在上传前定型。** `SplitAttrs` 是索引期的可变草稿：`num_docs`、`time_range`、`uncompressed_docs_size_in_bytes` 由 `Indexer` 逐条累加，`delete_opstamp` 在建 workbench 时向 metastore 取 `last_delete_opstamp` 一次性写入；`replaced_split_ids` 留给合并与删除去填。`Packager` 负责抽出 `tags` 与算好 hotcache，但不碰元数据；真正的定型发生在 `Uploader::prepare_split_for_upload`——它先用 `Default::default()` 的占位 footer 调 `create_split_metadata`（注释「Footer offsets are unknown at this point, so we use default values.」），等 `SplitPayloadBuilder::get_split_payload` 拼出单文件后才拿到真实的 `footer_range`，再用结构体更新语法回填 `footer_offsets`。

**内嵌恢复元数据也在这一刻被写进文件。** 同一个函数里 `create_split_recovery_metadata(&split_metadata, &packaged_split.split_attrs.replaced_split_ids)` 把元数据与父 split 血缘转成 proto 消息，`serialize()` 后作为 `get_split_payload` 的第三个参数塞进 split——所以「split 自述」不是事后补的，而是写文件时一并落盘的。

**时间范围宁可放宽也不收紧。** `create_split_metadata` 对 start 用 `div_euclid(1_000_000_000)`（向下取整），对 end 用 `div_ceil`（向上取整），注释给了具体反例：若把最大时间戳截断，含 1.9 秒文档的 split 会得到 1 秒的上界，按时间倒序且 `search_after` 在 1.5 秒处时会误跳过这个真正的最优命中。同一函数还会把合并策略给出的成熟度与「保留期结束前必须成熟」的上界取 `min`，避免 split 在过期前一直可被合并。

**摘要结构刻意只留展示字段。** `SplitInfo` 只保留 `split_id`、`num_docs`、`uncompressed_docs_size_bytes`、`file_name`、`file_size_bytes`，且 `as_split_info` 把 `file_size_bytes` 直接取自 `footer_offsets.end`——split 是自包含单文件，footer 的结束位置就是文件长度，不必再查一次存储元数据。

**旧状态名在解析侧兼容。** `SplitState::from_str` 把废弃的 `ScheduledForDeletion` 映射到 `MarkedForDeletion`、`New` 映射到 `Staged`，而序列化永远只输出三个新名字，`Display` 与 `as_str` 保持一致。

**「先记账、再写字节」在代码里的落点。** `Uploader` 收到一批 `PackagedSplitBatch` 后，先对整批调 `StageSplitsRequest::try_from_splits_metadata` 再 `metastore.stage_splits(...)`，失败就整批 `return`（一个字节都不上传）；`stage_splits` 成功后才 `for` 循环逐个 `upload_split(...)`，任一失败就 `kill_switch.kill_with_fault(...)` 把整条流水线打掉，让 supervisor 重建。这条顺序正是 `metastore.proto` 那句「Before creating any file, we need to stage the split」的实现形态。

**测试期时间被钉死。** `utc_now_timestamp` 在 `cfg!(any(test, feature = "testsuite"))` 下返回常量 `1640577000`，让成熟度与保留期相关的断言不依赖墙钟。

**RPC 侧只暴露迁移动作，不暴露字段级更新。** `MetastoreService` 里与生命周期相关的只有 `StageSplits`、`PublishSplits`、`MarkSplitsForDeletion`、`ListStaleSplits` 四个：状态只能沿三态前进，`delete_opstamp` 的推进是另一条专门的 RPC。

**旧格式的兼容逻辑收在两个影子结构里。** `VersionedSplitMetadata` 承担整份元数据的版本分派，`SplitMetadataV0_8` 只承担 v0.8 的字段差异；转换代码里能看到具体的历史包袱，例如 v0.8 把 `node_id` 存成 `{node_id}/{pipeline_ord}`，新实现用 `rsplit_once('/')` 只保留前半段，注释解释了为什么值得这么写而不是升一个新版本：「Since pipeline_ord is no longer needed, we only extract the `node_id` portion to keep backward compatibility. This has the advantage of avoiding a brand new version.」同处还有两条 `serde(alias)`：`index_uid` 兼容旧名 `index_id`、`uncompressed_docs_size_in_bytes` 兼容旧名 `size_in_bytes`——字段改名靠别名而不是迁移脚本。

**默认值也参与兼容语义。** v0.8 结构里 `maturity`、`tags`、`delete_opstamp`、`num_merge_ops`、`doc_mapping_uid` 全部带 `#[serde(default)]`；`doc_mapping_uid` 的注释写着「we default fill with zero: we don't know the right uid, and it's correct to assume all splits before when updates first appeared are compatible with each other.」——即「缺失字段填零」被论证成语义上正确，而不是图省事。

## 关键取舍

**源码事实：** `metastore.proto` 的「If a split has a file in the storage, it MUST be registered in the metastore」与「Before creating any file, we need to stage the split.」；`split_metadata.rs` 的「can deserialize older format automatically but can only serialize to the last version」、`uncompressed_docs_size_in_bytes` 的「Note this is not the split file size」、`tags` 注释里的 `{field_name}!` 约定、`footer_offsets` 的「single call to `.get_slice(...)`」；`split_attrs.rs` 里 `div_euclid` 与 `div_ceil` 的配套注释；`SplitRecoveryMetadata` 的「if the metastore database is lost」。

**架构推论：** 三态加「先 stage 后写文件」把崩溃恢复变成一次按状态扫描：`Staged` 超期即回收、`MarkedForDeletion` 过 grace 期即删，不需要在对象存储与元数据两侧做对账。

**架构推论：** 把不可变性写进类型（`SplitMetadata` 只读、状态靠独立 RPC 迁移），让 split 可以被任意节点缓存与复用，也使合并成为唯一的原地演化手段。

**架构推论：** 内嵌恢复元数据把「元数据库」降级成可重建的索引，代价是 split 变大、元数据出现两份真相，收益是元数据全丢仍能自愈。

**而有一处主核明显更强：元数据变更的事务性与可查询性。** 主核 `engine/db/` 的 catalog 走 WAL 与 MVCC，一次目录变更要么整体可见要么整体不可见，系统目录还能直接查出「谁引用了谁」；Quickwit 的三态迁移是单向、无事务包裹的 RPC，状态跳跃只能靠 grace period 兜底，也查不到「哪个 pipeline 正在写这个 split」——`SplitMetadata.node_id` 只是一个字符串。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `quickwit/quickwit-metastore/src/split_metadata.rs` | `SplitMetadata` | 不可变元数据：文档数、时间范围、tags、footer 偏移、delete_opstamp、doc_mapping_uid |
| `quickwit/quickwit-metastore/src/split_metadata.rs` | `Split` | 元数据加 `split_state` / `update_timestamp` / `publish_timestamp` 的运行时视图 |
| `quickwit/quickwit-metastore/src/split_metadata.rs` | `SplitState` | Staged / Published / MarkedForDeletion 三态 |
| `quickwit/quickwit-metastore/src/split_metadata.rs` | `SplitMaturity` | Mature 与 Immature{成熟期}，决定是否还能被合并 |
| `quickwit/quickwit-metastore/src/split_metadata.rs` | `SplitInfo` | 只含展示字段的摘要，文件大小取自 footer 末尾 |
| `quickwit/quickwit-proto/protos/quickwit/metastore.proto` | `SplitRecoveryMetadata` | 内嵌进 split 文件的恢复元数据与血缘 |
| `quickwit/quickwit-proto/protos/quickwit/metastore.proto` | `StageSplits` / `PublishSplits` / `MarkSplitsForDeletion` | 三态迁移的三个 RPC |
| `quickwit/quickwit-proto/protos/quickwit/metastore.proto` | `ListStaleSplits` | 列出 `delete_opstamp` 落后的 split |
| `quickwit/quickwit-indexing/src/models/split_attrs.rs` | `SplitAttrs` | 索引期的可变草稿（文档数、时间范围、替换列表） |
| `quickwit/quickwit-indexing/src/models/split_attrs.rs` | `create_split_metadata` | 把草稿定型成元数据并算成熟度 |
| `quickwit/quickwit-metastore/src/split_metadata_version.rs` | `VersionedSplitMetadata` | 读旧写新的版本闸门 |

## 参考

- [Quickwit 源码：split_metadata.rs](https://github.com/quickwit-oss/quickwit/blob/main/quickwit/quickwit-metastore/src/split_metadata.rs)
- [Quickwit 源码：metastore.proto](https://github.com/quickwit-oss/quickwit/blob/main/quickwit/quickwit-proto/protos/quickwit/metastore.proto)
- [Quickwit 仓库的 split 格式文档](https://github.com/quickwit-oss/quickwit/blob/main/docs/internals/split-format.md)
- [Lucene 的段与提交点设计](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/index/package-summary.html)

## 与主核 / AI 的关系

Quickwit 的 split 三态与主核 `engine/db/` 的 catalog 回答同一个问题——「这次改动之后，哪些数据还存在、哪些已经不在了」——但一个用单向状态机加宽限期，一个用事务加 MVCC。

**其一，三态迁移 vs 目录事务。** `SplitState` 只能前进，失败靠 GC 的 grace period 收尾；主核 catalog 的 `db_catalog_*` 走 WAL 与两阶段提交，中途失败会整体回滚，不存在「半个目录项」。

**其二，内嵌恢复元数据 vs WAL 重放。** Quickwit 让 split 自己带着 `SplitRecoveryMetadata`，元数据丢失后靠扫描存储重建；主核靠 redo 日志重放恢复内存态，恢复的权威始终是日志而不是数据文件。

**其三，成熟度 vs 版本可见性。** `SplitMaturity` 是「还能不能被重写」的业务判断，只有两档；主核的可见性由 xid 与快照决定，能表达「同一事务内可见」「已删除但对老快照可见」这类精细语义。

**其四，`footer_offsets` vs 页地址。** 前者是「一次范围请求打开整个索引结构」的物理指针，后者由 pager 的页号加 buffer pool 的 pin 表达；前者不可变所以能安全写进元数据，后者必须经过 latch。

**其五，`replaced_split_ids` vs vacuum 的回收链。** 前者显式记录血缘，能让删除与合并的因果可追溯；主核的 vacuum 只按快照判定可清理，不保留「谁替代了谁」的历史。

对 agent 工程的 5 条启示：其一，**把不可变性写进类型**，比写在注释里可靠得多，`try_from` 加 `into` 的版本闸门就是可复制的样板；其二，**状态机要有 RPC 级的动作边界**，让调用方无法跳到任意状态，容错逻辑才有唯一入口；其三，**汇聚型字段要标注单位与语义**，`uncompressed_docs_size_in_bytes` 那句「不是文件大小」省掉了无数误读；其四，**时间边界的取整方向要写进注释**，`div_euclid` 与 `div_ceil` 的配套说明是「正确性藏在细节里」的实例；其五，**关键元数据要有自愈副本**，把恢复信息内嵌进数据文件，是面对「元数据库整库丢失」这种灾难的少数可行解。

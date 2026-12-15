---
project: chroma
feature: collection-segment-uuid
title: CollectionUuid 与 SegmentUuid 身份：改名不变的稳定引用
page_type: feature
schema_version: 2
refs:
  - path: rust/types/src/collection.rs
    symbols: [CollectionUuid, DatabaseUuid, Collection, storage_prefix_for_log]
  - path: rust/types/src/segment.rs
    symbols: [SegmentUuid, Segment, empty_segment, historical_segment_for_version, file_path]
  - path: rust/types/src/flush.rs
    symbols: [SegmentFlushInfo, CollectionFlushInfo]
  - path: rust/segment/src/version_file.rs
    symbols: [generate_file_path, extract_collection_id, validate]
  - path: rust/sysdb/src/sysdb.rs
    symbols: [update_collection, delete_collection, get_collection_with_segments, fork_collection]
---

# CollectionUuid 与 SegmentUuid 身份：改名不变的稳定引用

## 先讲个场景

一个集合刚建好时叫 `docs`，用户后来想改名叫 `manual`。直觉上会担心：改了名字，之前写进去的向量、日志、段文件会不会找不到？在 chroma 里答案是不会——因为名字只是给人看的标签，系统内部的引用全部靠 uuid：`CollectionUuid` 指向集合，`SegmentUuid` 指向段。改名只改 `Collection.name` 这一列，uuid 不动，所有以 uuid 为键的引用都保持有效。

这套设计的覆盖面比改名更广。日志在对象存储里的前缀由 `CollectionUuid::storage_prefix_for_log()` 算出（`logs/{uuid}`），版本文件的路径里嵌着 `tenant/{tenant}/database/{database_id}/collection/{collection_id}/versionfiles/...`，段对象 `Segment` 带 `id: SegmentUuid` 与 `collection: CollectionUuid`，刷盘清单 `SegmentFlushInfo` 用 `segment_id: SegmentUuid` 标记新文件属于哪一段。改一次名字，这些路径与引用一个都不用动。

这一页讲清楚这两类 uuid 是怎么定义、怎么在目录与段文件之间传递、以及为什么「集合改名不影响已有段的引用」。

要理解 uuid 的重要性，先想想没有它会怎样。假设段引用的是集合名字：改名时就得遍历所有段对象、所有版本文件、所有日志路径，把旧名字换成新名字——任何一处漏改，数据就「丢了」。chroma 把这件事变简单的方法是：让引用对象根本不存储名字。段对象里只有 `collection: CollectionUuid`，版本文件路径里嵌的是 `{collection_id}`，日志前缀是 `logs/{uuid}`——没有一处存名字。改名字只是改目录表的一列，其他所有地方连感知都不会感知到。

这个选择也影响了跨进程协作。前端、worker、sysdb 是三个独立进程，它们之间传的是 uuid；名字只在用户请求入口出现一次，之后就被翻译成 uuid 一路传下去。uuid 是全局唯一的字符串，不依赖任何进程内状态——这正是分布式存储需要的引用形态。

## 一句话职责

`CollectionUuid` 与 `SegmentUuid` 都是对 `Uuid` 的 newtype 包装，作为集合与段的稳定身份贯穿目录、日志路径、版本文件与刷盘清单；引用一律按 uuid 传递，名字只用于用户入口与展示，因此改名不会让任何段引用失效。

## 机制是什么

### 两个 uuid 类型

`rust/types/src/collection.rs` 里 `CollectionUuid(pub Uuid)` 与 `DatabaseUuid(pub Uuid)` 都是 newtype，derive 了 `Copy, Clone, Debug, Default, Deserialize, Eq, PartialEq, Ord, PartialOrd, Hash, Serialize`。`new()` 用 `Uuid::new_v4()` 生成随机 v4 uuid。它还实现 `FromStr`（解析字符串）、`Display`（输出字符串）。`storage_prefix_for_log()` 返回 `format!("logs/{}", self)`——集合 uuid 直接决定日志在对象存储里的目录前缀。

`rust/types/src/segment.rs` 里 `SegmentUuid(pub Uuid)` 同样是对 Uuid 的包装，derive 的属性略少（`Copy, Clone, Debug, Default, Eq, PartialEq, Ord, PartialOrd, Hash`），实现 `new()`、`FromStr`（错误类型是 `SegmentConversionError::InvalidUuid`）、`Display`。`Segment` 结构体带 `id: SegmentUuid`、`r#type: SegmentType`、`scope: SegmentScope`、`collection: CollectionUuid`、`file_path: HashMap<String, Vec<String>>`。一个段对象同时装着自己的 uuid 与所属集合的 uuid——这是两类身份交汇的地方。

### newtype 为什么重要

用 newtype 而不是裸 `Uuid`，是为了让编译器拦住串用：`CollectionUuid` 与 `SegmentUuid` 即使底层都是 Uuid，也不能互相赋值。目录方法里这点体现得很明显——`get_collection_with_segments` 接 `CollectionUuid`，`delete_collection` 接 `CollectionUuid`，`update_collection` 也接 `CollectionUuid` 而不是名字。所有内部操作都以 uuid 为键，只有 `get_collection_by_crn` 这类面向用户的入口才用（tenant resource name + database + name）。

### 改名路径不改引用

`SysDb::update_collection` 的签名是 `(database: Option<DatabaseName>, collection_id: CollectionUuid, name: Option<String>, metadata: ..., dimension: ..., configuration: ...)`。它按 uuid 定位集合，只更新名字等可变字段——uuid 不在更新之列。`Collection` 的字段里 `collection_id` 与 `name` 并存，前者是身份，后者是标签。

段的引用为什么不受影响？因为 `Segment.collection` 存的是 `CollectionUuid` 而不是名字。改名的 SQL 只动 `collections.name`，`segments.collection` 列里的 uuid 没变。`Segment::historical_segment_for_version` 按 `segment_id: SegmentUuid` 从版本文件里取历史文件路径——它连的是段 uuid，与集合名字无关。

### 身份在刷盘与版本文件里的传递

合拢完成时，`ApplyLogsOrchestrator` 收齐的 `flush_results` 是 `Vec<SegmentFlushInfo>`，每个 `SegmentFlushInfo` 带 `segment_id: SegmentUuid` 与 `file_paths: HashMap<String, Vec<String>>`。上层 `run_register` 把这些清单写进集合的版本文件——版本文件按 `tenant/.../collection/{collection_id}/versionfiles/...` 命名，路径里嵌的是 `CollectionUuid`，目录里的段条目按 `SegmentUuid` 索引。

`VersionFileManager::generate_file_path` 用 `collection.tenant`、`collection.database_id`、`collection.collection_id` 拼路径，`extract_collection_id` 反过来从版本文件里取出 `CollectionUuid` 并校验与当前集合一致。`validate` 里检查版本文件里的 collection_id 与期望值匹配——这是防止张冠李戴的一致性检查：一个集合的版本文件绝不能挂到另一个集合上。

<figure class="wiki-viz" data-viz="chroma-uuid-layers" data-kind="layer-graph" data-title="CollectionUuid 在各层上的副本"></figure>

## 数据结构长什么样

### Collection 里的身份字段

`Collection` 结构体里与身份相关的字段有 `collection_id: CollectionUuid`（serde 重命名为 `id`）、`name: String`、`tenant: String`、`database: String`、`database_id: DatabaseUuid`，以及运行期才有的 `root_collection_id: Option<CollectionUuid>` 与 `lineage_file_path`。`root_collection_id` 用于 fork 场景——分叉出的新集合指向源集合的 uuid，谱系靠它追溯。

`#[serde(skip)]` 的运行期字段（`total_records_post_compaction`、`version_file_path` 等）不进 JSON，只在进程内流转。身份字段则都会序列化——客户端拿到的集合对象里带 `id`，后续所有请求都用它。

### Segment 里的身份与文件路径

`Segment` 的 `file_path: HashMap<String, Vec<String>>` 是「逻辑键 → 文件路径列表」的映射：比如记录段有 `data`、`index`、`metadata` 等键，每个键对应一组分片文件路径。`Segment::empty_segment()` 保留身份与元数据、清空 `file_path`——这在重建目录时很有用：段的身份不变，只是先不带文件路径。`get_shards()` 按 `file_path` 的向量长度推断分片数，为每个分片生成 `SegmentShard`。

### 刷盘清单与集合刷盘

`SegmentFlushInfo` 把段 uuid 与新文件路径绑在一起，`CollectionFlushInfo` 则把集合级信息打包：`tenant_id`、`database_name`、`collection_id`、`log_position`、`collection_version`、一组 `SegmentFlushInfo`、`total_records_post_compaction`、字节数、schema。这份结构是注册阶段的输入——它把「哪个集合、到哪个位点、哪些段的新文件」一次性交齐。

### 三个 uuid 类型的分工

仓里其实有三个 uuid newtype：`CollectionUuid`、`DatabaseUuid`、`SegmentUuid`。前两个定义在 `collection.rs`，第三个在 `segment.rs`。它们底层都是 `Uuid`，但 derive 的属性略有差别——`CollectionUuid` 与 `DatabaseUuid` 带 `Deserialize`/`Serialize`，因为集合对象要序列化进 JSON 返回给客户端；`SegmentUuid` 没有 serde derive，因为它主要在进程内与 protobuf 转换里用。

`CollectionUuid` 多了两个方法：`new()` 生成 v4 uuid，`storage_prefix_for_log()` 推出日志前缀。`DatabaseUuid` 也有 `new()`。`SegmentUuid` 的 `FromStr` 解析失败时返回 `SegmentConversionError::InvalidUuid`——这与 `CollectionUuid::FromStr` 直接返回 `uuid::Error` 不同，说明段的身份解析被包了一层领域错误类型。

### 段与分片的身份区分

`Segment` 用 `SegmentUuid` 标识一个段，段内再按 `file_path` 的向量长度分成多个 `SegmentShard`。`SegmentShard` 也带 `id: SegmentUuid`——分片共享段的 uuid，靠 shard index 区分。`get_shards()` 的注释写着 "INVARIANT: THIS ALWAYS RETURNS AT LEAST ONE SHARD"——段至少有一个分片。这里要分清两个层次：段 uuid 是身份，分片号是段内的位置；引用段用 uuid，引用段内的某个文件用「段 uuid + 逻辑键 + 分片下标」。

`clear_shard_file_paths(shard_index)` 能把某个分片的文件路径清空而不动段身份——重建时用它把某些分片的路径抹掉，段仍然是同一个段。`matches_schema` 类方法检查 `file_path` 的形状是否符合集合 schema——身份不变，但文件路径的形态要与当前 schema 匹配，否则报 `SchemaMismatchError`。

### 身份在 protobuf 转换里怎么走

段对象与 gRPC 之间要来回转换。`Segment::try_from` 类实现从 `proto_segment.id` 用 `SegmentUuid::from_str` 解析出段 uuid，把 `proto_segment.file_paths` drain 成 HashMap；反向转换则把 `SegmentUuid` 输出成字符串填进 protobuf。集合对象的转换同理——`CollectionUuid` 从 proto 里的字符串解析，输出时调 `Display`。这条转换链说明：跨进程传的是 uuid 的字符串形态，进程内才还原成类型化的 newtype。字符串是传输格式，newtype 是领域类型。

### 从生成到消费的完整链路

把 uuid 的一生串起来：`CollectionUuid::new()` 在前端建集合时生成 → 序列化进 JSON 返回客户端 → 客户端后续请求带上它 → 前端按 uuid 路由到 worker → worker 用它拼日志前缀读日志、用它拼版本文件路径读清单 → 合拢后 `SegmentFlushInfo` 用 `SegmentUuid` 标新文件 → 注册阶段把段 uuid 写进版本文件 → 查询时按集合 uuid 找到版本文件、按段 uuid 找到文件路径。整条链上名字一次都没出现——这就是「改名不影响引用」的完整论证。

<figure class="wiki-viz" data-viz="chroma-uuid-struct" data-kind="struct-layout" data-title="CollectionUuid 的存储结构排布"></figure>

## 怎么实现的

### 从 uuid 到各个落点

集合 uuid 在四个层面出现。第一，目录表里是 `collections.id`（TEXT 主键）。第二，日志路径里是 `storage_prefix_for_log()` 生成的 `logs/{uuid}`。第三，版本文件路径里是 `collection/{collection_id}/versionfiles/...`。第四，段对象的 `collection: CollectionUuid` 字段——段的归属靠它。名字只出现在 `collections.name` 与 `Collection.name`，不参与任何内部引用。

段 uuid 的落点有三个：目录表 `segments.id`、段对象 `Segment.id`、刷盘清单 `SegmentFlushInfo.segment_id`。版本文件里的段条目也按 `segment_id` 索引（protobuf 消息 `FlushSegmentCompactionInfo` 带 `segment_id: String`，由 `SegmentFlushInfo` 转换而来）。合拢时 `ApplyLogsOrchestrator` 的 `num_uncompleted_tasks_by_segment: HashMap<SegmentUuid, usize>` 按段 uuid 计数，确保每个段 writer 的任务都完成。

### 改名、删除、分叉三条路径

改名走 `update_collection`，按 uuid 定位、只改 name——不碰任何文件路径与段引用。删除走 `delete_collection(tenant, database, collection_id, segment_ids)`：先按 uuid 找到集合，再按 uuid 列表删段。分叉走 `fork_collection(source_collection_id, ..., target_collection_id, target_collection_name, ...)`：新集合拿到自己的 `CollectionUuid`，但日志位点从源集合接续；新集合的 `root_collection_id` 指向源集合，谱系靠这条 uuid 链追溯。

三条路径共同说明一件事：身份与可变属性分离。uuid 一旦生成就不变，名字、元数据、配置可以随意改。这也解释了为什么引用一律用 uuid——只有稳定的东西才适合做引用键。

### 一致性校验

`VersionFileManager::validate` 检查版本文件里的 `collection_id` 与传入集合的 `collection_id` 一致，不一致就报错。`extract_collection_id` 从版本文件里解析出 `CollectionUuid`，供上层核对。`Segment::historical_segment_for_version` 用 `SegmentUuid` 在版本文件的段列表里查找——找不到就报「missing segment」。这些检查保证 uuid 不会串：一个段不会挂到错误的集合版本上。

<figure class="wiki-viz" data-viz="chroma-uuid-flow" data-kind="flow-chart" data-title="CollectionUuid 的分叉流程"></figure>

## 一次操作里数据怎么变

把"改名"与"分叉"放在一起看：

1. **建集合**：`CollectionUuid::new()` 生成一个 v4 uuid，写进 `collections.id`；日志前缀定为 `logs/{uuid}`；三个段各自 `SegmentUuid::new()`，写进 `segments.id`，`segments.collection` 填集合 uuid。
2. **写入与合拢**：日志追加到 `logs/{uuid}` 下；合拢后 `SegmentFlushInfo { segment_id, file_paths }` 把段 uuid 与新文件路径绑定，写进版本文件 `collection/{uuid}/versionfiles/...`。
3. **改名**：`update_collection(uuid, name="manual", ...)` 只改 `collections.name`；日志前缀、版本文件路径、`segments.collection` 全部不变。段引用仍然有效。
4. **分叉**：`fork_collection(source_uuid, ..., target_uuid, "copy", ...)` 建新集合，新 uuid 生成、日志从源位点接续、`root_collection_id` 指向源 uuid；源集合与新集合的段各自独立，但共享谱系。
5. **删除**：`delete_collection(uuid, segment_ids)` 按 uuid 删集合与其段；名字不参与定位。

每一步都只动「可变字段」，uuid 从第一步生成后再没变过。这正是改名安全的根本原因：改名发生在第 3 步，而第 1、2 步写下的所有引用（日志前缀、版本文件路径、段归属）都用第 1 步生成的 uuid——它们与名字没有数据依赖，改名自然不会波及它们。第 4 步的分叉也没有复用源 uuid：新集合是一个新身份，通过 `root_collection_id` 建立血缘，这样两个集合可以独立删除与修改，互不干扰。

值得补充的是位点与身份的组合。集合对象里 `log_position: i64` 是随时间推进的可变字段，`collection_id` 是固定的。查询时效性靠位点推进，段归属靠 uuid——两者正交。这也是为什么一个集合可以有多个版本文件而不混淆：版本路径固定用 uuid 定位集合，版本号在路径里单独编码。

再看一致性校验在链路上的作用。`VersionFileManager::validate` 比对版本文件里的 `collection_id` 与当前集合的 `collection_id`，`extract_collection_id` 从版本文件里反解出 uuid。查询方加载版本文件后先校验、再用里面的段路径——万一路径拿错了集合的版本文件，校验当场失败，不会把别的集合的数据读出来。这套检查依赖 uuid 的唯一性：如果引用的是名字，重名集合（不同库下可以有同名集合）就会在这里撞车——这正是 uuid 做身份的又一个实际收益。

## 关键取舍

**uuid 做身份，名字做标签。** 代价是用户看到的是 uuid 与名字两套标识；收益是改名、迁移、分叉都不影响引用。这是分布式系统里常见的「稳定身份 + 可变属性」模式。

**newtype 而非裸 Uuid。** 编译期就能拦住把 `SegmentUuid` 当 `CollectionUuid` 用的错误，代价是多几行包装代码。

**引用按 uuid，查询按名字。** 内部路径、段归属、版本文件全用 uuid；用户接口保留按名字查（如 `get_collection_by_crn`）。两套入口并存，在门面层做转换。

**serde 与 protobuf 的分工。** `CollectionUuid` 带 serde derive，因为集合对象要往返 JSON；`SegmentUuid` 不带，它在 protobuf 转换里用字符串解析。同一套身份概念，按通信场景选择不同的序列化方式。

## 边界与常见误解

- **误解：改名会让已有段引用失效。** 不。段引用存的是 `CollectionUuid`，改名只动 `name` 列。
- **误解：CollectionUuid 与 SegmentUuid 可以互换。** 不。它们是不同的 newtype，编译器会拦住混用。
- **误解：版本文件路径里嵌的是集合名。** 不。`generate_file_path` 用的是 `tenant`、`database_id`、`collection_id`，全是身份而非名字。
- **误解：fork 出的新集合沿用源 uuid。** 不。`fork_collection` 生成新的 `target_collection_id`，通过 `root_collection_id` 追溯源集合。
- **误解：段 uuid 随分片变化。** 不。一个段的所有分片共享同一个 `SegmentUuid`，靠 shard index 区分；清空分片路径也不动段身份。

uuid 与名字的分工可以浓缩成一句：**凡是会变的东西都不能做引用键**。名字会变、配置会变、位点会变，只有 uuid 从生成那刻起就不变。chroma 把这句话落到了每一层——目录表用 uuid 做主键，日志用 uuid 做前缀，版本文件用 uuid 做路径，段用 uuid 做归属。理解这一点，前面那些关于改名、分叉、删除的问题就都有了同一个答案。

- **误解：客户端看到的 `id` 是字符串而非 uuid。** 表面如此，实质不是。`Collection` 在 pyo3 下的 `id` getter 把 `collection_id.to_string()` 交给 Python 的 `uuid.UUID` 构造，客户端拿到的是真正的 UUID 对象；往返之间不丢身份信息。
- **误解：段 uuid 决定文件路径。** 不。段 uuid 只标识段身份；实际文件路径存在 `Segment.file_path` 的「逻辑键 → 路径列表」里，由合拢刷盘时写入。uuid 是查文件的索引键，不是路径本身的组成部分。
- **误解：集合配置变更要重建 uuid。** 不。`update_collection` 按 uuid 定位，configuration、schema、metadata、dimension 都在同一个 uuid 下原地更新——uuid 代表「这个集合对象本身」，而不是「这个配置版本」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/types/src/collection.rs` | `CollectionUuid` | 集合身份与日志前缀推导 |
| `rust/types/src/segment.rs` | `SegmentUuid`、`Segment` | 段身份与段对象 |
| `rust/types/src/flush.rs` | `SegmentFlushInfo` | 段 uuid 与新文件路径的绑定 |
| `rust/segment/src/version_file.rs` | `generate_file_path` | 版本文件路径里的集合身份 |
| `rust/sysdb/src/sysdb.rs` | `update_collection`、`fork_collection` | 改名与分叉按 uuid 操作 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)
- [UUID v4 规范（RFC 4122）](https://www.rfc-editor.org/rfc/rfc4122)

## 与主核 / AI 的关系

与主核 catalog 的表 oid 类似：`CollectionUuid`/`SegmentUuid` 是稳定身份，名字是可变属性。区别在于主核的 oid 是进程内整数，chroma 的 uuid 是跨进程全局唯一字符串——这是分布式对象存储的必然选择。

对 agent 工程的启示直接而实用：给任何长期资源分配不可变 uuid，所有跨请求引用都用它；名字、标签、路径这些会变的东西只做展示。这样重命名、迁移、分叉都不会打断已有的引用链。

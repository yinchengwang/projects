---
project: quickwit
feature: split-immutable-unit
title: Split 不可变单元：一个索引分片就是一个自包含文件
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-metastore/src/split_metadata.rs
    symbols: [SplitMetadata, Split, SplitState, SplitMaturity, footer_offsets, num_docs, try_from_recovery_metadata]
  - path: quickwit/quickwit-metastore/src/split_metadata_version.rs
    symbols: [VersionedSplitMetadata, SplitMetadataV0_8]
  - path: quickwit/quickwit-storage/src/bundle_storage.rs
    symbols: [BundleStorage, open_from_storage, locate_split_footer_range, BundleFileRanges]
  - path: quickwit/quickwit-indexing/src/actors/packager.rs
    symbols: [build_hotcache, write_hotcache]
  - path: quickwit/quickwit-indexing/src/actors/merge_executor.rs
    symbols: [process_merge, replaced_split_ids, MergeOperationType]
---

# Split 不可变单元：一个索引分片就是一个自包含文件

## 先讲个场景

你接手一个日志集群，运营同学问了一个看似简单的问题：「昨天下午那批日志，为什么查的时候只扫了几个文件，而不是把整个索引翻一遍？」你打开对象存储桶，发现里面没有传统数据库那种巨大的数据文件，也没有原地增长的索引目录，只有成百上千个以 `.split` 结尾的小文件，每个几十兆到几百兆。你试着删掉其中一半——查询立刻少了一半结果，而剩下的文件完全没变，没有一个字节被重写。

更让你意外的是合并。你让系统做一次 compaction，它并没有「打开旧文件、就地整理、写回去」，而是把若干个旧 split 读出来，生成一个全新的 split 文件，然后在元数据里把新的标成可搜、旧的标成待删。整个过程里，任何一个已经发布的 split 文件都没有被修改过一字节。

三个疑问冒出来。第一，为什么查询结果能精确到「哪几个 split」——难道每个小文件都自带一份可判定的元信息？第二，为什么合并要走「读旧写新」而不是原地整理，这样不是更费空间吗？第三，既然 split 是文件，查询端凭什么只下载几百字节就能打开它，而不是把整个文件拉到本地？

答案都压在 `quickwit-metastore/src/split_metadata.rs` 里的 `SplitMetadata` 结构体上：它把「这个分片装了什么、覆盖了哪个时间段、正文文件的 footer 在哪一段字节」全部编码成一份可以独立存放、独立读取的记录。这一页讲的就是这份不可变单元到底由什么构成、查询端如何仅凭元数据定位正文、以及为什么「不可变」是后面所有机制的地基。

## 一句话职责

`Split` 是 Quickwit 索引的最小发布单位：它由一个可变的三态字段（`split_state`）和一份永不修改的 `SplitMetadata` 组成，元数据里记录了 `split_id`、文档数、时间范围、tag 集合与 `footer_offsets`，而正文是一个把 tantivy segment 与热缓存打包进单文件的 `.split` bundle；索引本身不持有文档，只持有一张 split 列表，所有写入、合并与删除都以「生成一个新 split、换掉一个旧 split」的方式完成。

## 机制是什么

### 「索引是一堆不可变分片」意味着什么

Quickwit 不做原地更新。一份索引在 metastore 里表现为一串 split 记录，每条记录指向对象存储上的一个 `.split` 文件。文件一旦生成并发布，内容就固定下来；要改变数据只能生成一个新文件，再用元数据把引用换过去。这条纪律带来三个直接后果：发布是「改一行记录」而不是「改一个文件」；多个查询可以并发读同一个 split 而不需要锁；任意一个 split 文件损坏，影响面被限制在这一片，不会污染整个索引。

文档 `docs/internals/split-format.md` 把这件事说得很直白：索引被切成「small independent immutable piece of index called split」，而且「a split consists in a single file, with the extension `.split`」。一个 split 就是一个自包含文件，这是后面所有设计的支点——因为文件自包含，它才能被独立上传到 S3、被独立缓存、被独立从一个节点搬到另一个节点。

### `Split` 与 `SplitMetadata`：可变外壳包住不可变内核

`split_metadata.rs` 里的 `Split` 结构体只有三个字段：`split_state`、`update_timestamp`、`publish_timestamp`，再加上一个被 `#[serde(flatten)]` 展平的 `split_metadata`。这个布局是刻意的：状态、更新时间与发布时间是会随运维动作改变的外壳，而 `SplitMetadata` 是「Immutable part of the split」——结构体的注释直接这么写。三态 `SplitState` 只有 `Staged`、`Published`、`MarkedForDeletion` 三档，从 `Staged` 到 `Published` 再到删除，动的始终只是 metastore 里的这条记录，正文文件一个字节都不搬。

`SplitMetadata` 通过 `#[serde(into = "VersionedSplitMetadata")]` 与 `#[serde(try_from = "VersionedSplitMetadata")]` 做序列化：它可以反序列化旧格式，但只会序列化成最新版本。这意味着一份老 split 的记录在被读取时会先经过 `split_metadata_version.rs` 的 `SplitMetadataV0_8` 适配——`index_id` 被别名成 `index_uid`，`size_in_bytes` 被别名成 `uncompressed_docs_size_in_bytes`，旧的 `node_id/pipeline_ord` 被 `rsplit_once('/')` 砍掉流水线序号以兼容新模型。版本闸门集中在 `VersionedSplitMetadata` 这一个枚举上，而不是散落在每个字段里。

### 为什么凭元数据就能定位正文

`SplitMetadata` 有两个字段专管「正文在哪、怎么打开」：`footer_offsets: Range<u64>` 记录打开 split 必须下载的 footer 字节区间，注释明确写着它让 footer「in a single call to `.get_slice(...)`」被拉下来。`BundleStorage::open_from_storage` 先拿对象大小，再调 `locate_split_footer_range` 定位 footer 区间，随后一次 `get_slice` 把这段字节读回，交给 `open_from_split_bytes` 解出 `BundleFileRanges`。`BundleFileRanges` 是一张「文件名到字节区间」的映射，tantivy 的 `.idx`/`.pos`/`.term` 都在这张表里。

所以查询端打开一个 split 的网络路径是「一次拿 footer → 解出映射 → 按区间读需要的 segment 文件」，而不是「把整个 .split 下载下来」。这也是为什么 `footer_offsets` 被放进元数据而不是从文件里现算——它就是为了让打开动作只花一次范围请求。文档还给出了无元数据时的自愈路径：读最后 16 字节的固定 trailer 拿 footer 起始偏移与 `QWFT` 魔数；老格式没有 trailer，就读末尾四字节的 hotcache 长度再往前倒推 bundle 元数据长度。

### 不可变单元里装了什么

一个 `.split` 文件内部是一个小型静态文件系统：`docs/internals/split-format.md` 列出三类内容——tantivy 的索引文件、一个记录字段名/类型/能力的 Quickwit 专用文件、一个名为 `split_recovery_metadata` 的版本化 protobuf 条目。文件布局是「所有文件拼接 + footer」。footer 依次是 `BundleFileRanges` 的 JSON、`u32` 的 JSON 长度、hotcache、`u32` 的 hotcache 长度，以及可选的固定 trailer。hotcache 由索引侧的 `packager.rs` 用 `build_hotcache` 生成，内部调用 tantivy 的 `write_hotcache`，把打开索引必须预读的文件段压成一个小缓存。

`split_recovery_metadata` 是这个设计里最抗灾的一环。`SplitMetadata::try_from_recovery_metadata` 能从 bundle 内嵌的这份 protobuf 反推出完整的 `SplitMetadata` 与父 split 列表——它校验时间范围起点不晚于终点、footer 区间非空、缺失 `index_uid` 或 `doc_mapping_uid` 直接报错。也就是说，即使整个 metastore 数据库丢失，只要 split 文件还在，就能从文件里重建出对应的元数据记录。这就是为什么「不可变」不只是性能取舍，还是灾备能力的前提。

### 合并以 split 为单位，而不是 segment 为单位

tantivy 的一个索引内部有多个 segment，但 Quickwit 从不单独操作某个 segment。`merge_executor.rs` 的 `process_merge` 把一批 split 的 tantivy 目录读进来合并，产出一个 `IndexedSplit`，并在结果里写入 `replaced_split_ids`——这个字段就是「这批旧 split 被新 split 取代」的声明。`MergeOperationType` 只有 `Merge` 与 `DeleteAndMerge` 两种，说明连删除也被建模成「生成一个不含被删文档的新 split」。

为什么不以 segment 为单位？因为发布、缓存、租约、GC 全都是围绕 split 这一层设计的：metastore 记账记的是 split，对象存储上传的是 `.split` 文件，查询侧预热与缓存的粒度也是 split。如果允许以 segment 为单位替换，就得在每一层都引入二级粒度，复杂度会爆炸。以 split 为单位虽然写放大更大，但换来的是每一层都只需要理解一个概念。

<figure class="wiki-viz" data-viz="quickwit-split-immutable-ownership" data-kind="arch-layers" data-title="索引只持有 split 列表、split 内部才持有 tantivy segment 的三层拥有关系"></figure>

## 数据结构长什么样

### `SplitMetadata` 的字段清单

`SplitMetadata` 十五个字段（按声明顺序）：

| 字段 | 类型 | 语义 |
|---|---|---|
| `split_id` | `SplitId` | 与 index URI 拼成唯一地址，定位正文文件 |
| `index_uid` | `IndexUid` | 所属索引的身份（含 incarnation） |
| `partition_id` | `u64` | 分区号，用于按 `tenant_id` 之类字段隔离文档 |
| `source_id` | `SourceId` | 来源标识 |
| `node_id` | `String` | 生成该 split 的节点 |
| `num_docs` | `usize` | 分片内记录数（注释里有 `TODO make u64`） |
| `uncompressed_docs_size_in_bytes` | `u64` | 原始 JSON 载荷字节和，不是文件大小 |
| `time_range` | `Option<RangeInclusive<i64>>` | 有时间戳字段时的闭区间，单位是秒 |
| `create_timestamp` | `i64` | 创建时间，也是成熟度计算的起点 |
| `maturity` | `SplitMaturity` | `Mature` 或带成熟周期的 `Immature` |
| `tags` | `BTreeSet<String>` | `{field}:{value}` 形式的唯一 tag 集合 |
| `footer_offsets` | `Range<u64>` | 打开 split 必须下载的 footer 字节区间 |
| `delete_opstamp` | `u64` | 删除水位线，合并时取参与 split 的最小值 |
| `num_merge_ops` | `usize` | 经历过的合并次数 |
| `doc_mapping_uid` | `DocMappingUid` | 创建时的文档映射身份，只有相同 UID 才能互相合并 |

`footer_offsets` 与 `num_docs` 是查询侧最常读的两个：前者决定要发几次范围请求，后者决定结果规模与成本评分。`time_range` 与 `tags` 是剪枝用的：查询带时间过滤或 tag 过滤时，metastore 直接按这两列排除不相干 split，避免产生无用的 leaf 任务。

### `Split` 外壳与版本化适配

```rust
pub struct Split {
    pub split_state: SplitState,
    pub update_timestamp: i64,
    pub publish_timestamp: Option<i64>,
    #[serde(flatten)]
    pub split_metadata: SplitMetadata,
}
```

`#[serde(flatten)]` 让元数据字段在序列化时与外壳字段平铺在同一层，所以一条 metastore 记录看起来是「状态字段 + 元数据字段」的混合体，但 Rust 类型上是严格分开的。`SplitState` 的 `FromStr` 除了三个当前值，还接受两个历史值：`ScheduledForDeletion` 映射成 `MarkedForDeletion`，`New` 映射成 `Staged`——注释都标了 Deprecated，这是升级兼容的又一处细节。

版本化的一侧，`VersionedSplitMetadata` 用 `#[serde(tag = "version")]` 把版本写进同一个字段，当前只有 `V0_8` 一个变体，并通过 `#[serde(alias = "0.8")]` 与 `#[serde(alias = "0.7")]` 把老版本都收敛过来。换句话说，格式升级不是靠新增变体堆叠，而是靠「读旧写新」——所有历史版本在读的时候被归一化成同一个最新结构，写出去时永远是最新版。

### bundle 的物理布局

`.split` 文件不是裸的 tantivy 目录，而是 `BundleStorage` 管理的打包格式。文件尾部依次是 `BundleFileRanges` 的 JSON、JSON 长度、hotcache、hotcache 长度，以及可选的 trailer。trailer 由三部分构成：footer 起始偏移（`u64`）、格式版本（`u32`）与四字节魔数 `QWFT`。`locate_split_footer_range` 优先认这个 trailer，因为它是定长的、从文件末尾往前读一次就能定位；没有 trailer 的老 split 则回退到「读末尾四字节当 hotcache 长度，再往前推 bundle 元数据长度」。

写侧默认仍产老格式，因为老 reader 会把最后四字节当成 hotcache 长度，无法理解追加的 trailer。要启用 trailer 得显式设置 `QW_ENABLE_SPLIT_FOOTER_TRAILER=true`，而且文档要求分两阶段推：先把所有 reader 升级完，再在 writer 上打开开关。这一条给出了一条重要纪律——**格式的可发现性 upgrade 必须 reader 先行**，否则新旧 reader 对同一段尾字节的解释会冲突。

<figure class="wiki-viz" data-viz="quickwit-split-immutable-metadata" data-kind="struct-layout" data-title="SplitMetadata 在序列化记录里的字段排布：哪些字段管定位、哪些管剪枝、哪些管血缘"></figure>

## 怎么实现的

### 第一步：从文档到 split 文件的落盘

索引流水线里，`packager` actor 接收索引好的 tantivy 目录，生成 `SplitMetadata` 与 bundle。它做三件关键事：调用 `build_hotcache` 把 tantivy 目录里必须预读的文件段写成 hotcache；遍历 `index_meta.list_segment_files()` 收集所有 segment 文件；把 `split_recovery_metadata` 写进 bundle 作为内嵌的恢复信息。此时 `SplitMetadata` 的 `num_docs`、`time_range`、`tags` 都已经从索引内容里统计出来。

`build_hotcache` 的内部是在 split scratch directory 上开一个 `MmapDirectory`，再调 tantivy 的 `write_hotcache`。这一步把「打开索引必须读哪些字节」固化进文件，让查询端后续可以用极少的范围请求完成预热。整个 packager 阶段不改 `SplitMetadata` 的身份字段——`split_id`、`doc_mapping_uid` 在 split 创建时就定下来了。

### 第二步：metastore 只存记录，不存正文

`SplitMetadata` 本身不落进 split 正文文件；它作为一条记录存在 metastore 里（Postgres 表或文件后端的 JSON）。唯一的例外是内嵌的 `split_recovery_metadata`，它把关键字段冗余一份进 bundle，用于元数据库丢失时的重建。两条路径的归一点是 `try_from_recovery_metadata`：它把 protobuf 里的 `time_range_start_inclusive`/`end_inclusive` 拼成 `RangeInclusive`，把 `maturation_period_millis` 转成 `SplitMaturity::Immature`，把 `parent_split_ids` 转成 `Vec<SplitId>` 返回。

这条「正文里嵌一份元数据副本」的做法解决了不可变设计的一个固有难题：正文与元数据分开存放后，谁来负责把两者对上？答案是让正文自带身份——即使 metastore 全丢，`open_from_storage` 也能从文件里反推出记录，再重新注册回去。

### 第三步：查询端用 footer_offsets 打开 split

`BundleStorage::open_from_storage` 是打开路径的入口。它先 `file_num_bytes` 拿对象大小，再 `locate_split_footer_range` 算出 footer 区间，然后一次 `get_slice` 拉回 footer 字节，交给 `open_from_split_bytes` 解出 `BundleFileRanges` 与 hotcache。从这一刻起，tantivy 看到的不再是一个远端对象，而是一个能按路径做区间读的本地式目录——`BundleStorage` 实现了 `Storage` trait，把「读某个 segment 文件」翻译成「在 bundle 里读对应字节区间」。

`footer_offsets` 如果已经在 metastore 记录里，`locate_split_footer_range` 可以直接用它，省掉 trailer 探测；如果没有，就走自发现。查询侧的 `leaf.rs` 最终用 `open_index_with_caches` 把 `BundleStorage` 挂进 tantivy 的 `Searcher`，随后遍历 `searcher.segment_readers()` 做收集。整条链路上，split 始终是那个不可变的字节容器。

### 第四步：合并与删除都是「换记录」

`merge_executor.rs` 的 `process_merge` 把一批 split 的 tantivy 目录下载到 scratch 目录，用 tantivy 的合并能力产出一个新索引，再重新走 packager 路径生成一个新 split。结果里的 `replaced_split_ids` 列出所有被取代的旧 split id。提交时，metastore 在一次原子操作里把新 split 置为 `Published`、把旧 split 置为 `MarkedForDeletion`。

`MergeOperationType::DeleteAndMerge` 走的是单 split 分支——它断言 `splits.len() == 1`，在合并时把 `delete_opstamp` 对应的删除应用到新 split 上。无论哪种类型，正文文件都只增不减：旧文件先留着，等 GC 走过宽限期后才被物理删除。这就是「不可变」在运维层面的含义——没有任何一次在线操作会改写已经发布的字节。

### 第五步：状态跃迁只动元数据

`SplitState` 的三档构成一个单向链：`Staged` → `Published` → `MarkedForDeletion`。`Staged` 表示文件可能已经上传到存储但还没被搜索看到；`Published` 才进入查询计划；`MarkedForDeletion` 仍可能在宽限期内被在途查询引用，直到 GC 清理。`from_str` 里保留的两个历史别名说明这条状态机在版本演进中发生过改名，但语义保持兼容。

每一次跃迁改的是 `Split.update_timestamp` 与 `split_state`，`SplitMetadata` 里的十几个字段一动不动。正因为元数据与状态是分离的，同一个 split 可以在不同节点被并发查询而不需要任何锁——查询只看不可变部分，写入只改可变外壳。

<figure class="wiki-viz" data-viz="quickwit-split-immutable-footer" data-kind="flow-chart" data-title="open_from_storage 定位 footer 的两条路径：新 trailer 优先、老格式倒推回退"></figure>

## 一次操作里数据怎么变

看一次典型的「写入一批日志 → 合并 → 查询」的链路，只盯住五个量：metastore 里的 split 条数、每条的状态、`footer_offsets`、对象存储上的 `.split` 文件数、查询端发出的范围请求数。

| 步 | 动作 | 记录条数 | 状态变化 | 文件数 | 范围请求 |
|---|---|---|---|---|---|
| 0 | 索引开始前 | 0 | — | 0 | 0 |
| 1 | 生成 split A 并上传正文 | 1 | A = `Staged` | 1 | 0 |
| 2 | 发布 split A | 1 | A → `Published` | 1 | 0 |
| 3 | 查询命中 A | 1 | 不变 | 1 | 1（footer）+ N（segment） |
| 4 | 生成 split B 取代 A | 2 | B = `Staged` | 2 | 0 |
| 5 | 发布 B、标记 A | 2 | B → `Published`，A → `MarkedForDeletion` | 2 | 0 |
| 6 | GC 清理 A | 1 | A 记录删除 | 1 | 0 |

### 第 1 步到第 2 步：先有文件，再有可见性

`Staged` 这个状态的存在，是为了把「文件已经写进对象存储」和「查询可以看到它」切成两个时刻。如果文件写到一半就发布，查询会读到残缺内容；先 staged 再 published，让发布变成一个原子的元数据动作。这也是 `footer_offsets` 必须在 staged 阶段就填好的原因——发布后查询可能立刻来读，没有补写元数据的窗口。

### 第 3 步：一次 footer 请求换来回 N 次 segment 请求

查询命中 A 后，leaf 节点先读一次 footer 区间解出 `BundleFileRanges`，再按实际需要的 segment 文件发范围请求。如果查询带时间过滤，metastore 在规划阶段就用 `time_range` 排除了 A，连这一次 footer 请求都不会发生。这就是不可变单元带来的分层剪枝：先在元数据层排除 split，再在文件层只读需要的 segment。

需要强调的是，`footer_offsets` 直接来自 metastore 记录时，`locate_split_footer_range` 就不必再读尾部 trailer 做探测——一次范围请求既是「拿 footer」也是「开目录」。只有在记录缺失或重建场景下，才需要走末尾 16 字节的定长 trailer 回退路径。换句话说，元数据越完整，查询链路越短；这也是 Quickwit 愿意把定位信息冗余存进 metastore 的原因。

### 第 4 步到第 6 步：写放大换安全

合并生成 B 的过程里，A 和 B 同时存在，对象存储空间短暂翻倍。发布的那一刻，查询计划从「A」切成「B」，A 进入宽限期——在途的查询如果还持有 A 的引用，仍能把结果读完。直到 GC 确认没有在途引用，A 的文件才被物理删除。整个过程没有任何一次对 A 内容的写入，这就是「以不可变换并发安全」的具体兑现。

## 关键取舍

### 取舍一：写放大换发布原子性与并发安全

原地更新省空间，但要求读写互斥、要求崩溃后能回滚半写入的状态。Quickwit 选择「读旧写新 + 元数据换引用」，空间上多花一倍，换来的是发布动作变成一次记录更新、查询读的是永不改变的字节、崩溃时最多留下一些没人引用的 staged 文件。对于一个把索引放在对象存储、查询节点随时可能增减的分布式系统，这个取舍几乎是必然的。

### 取舍二：把定位信息冗余进元数据，而不是每次从文件里现算

`footer_offsets` 同时存在于 metastore 记录与 split 内嵌的恢复信息里。冗余的代价是两处可能不一致，但收益是查询端不需要先下载文件尾部才能知道 footer 在哪——元数据库直接给出区间，一次请求就能打开。Quickwit 用 `try_from_recovery_metadata` 让两者保持可互相推导，把不一致风险收敛到「重建时」这一个时刻。

### 取舍三：以 split 为合并粒度，容忍内部多 segment

tantivy 的 segment 是更细的合并单位，但 Quickwit 不暴露它。原因是上层所有机制——metastore 记账、发布、租约、缓存、GC——都以 split 为单位，暴露 segment 会让每一层都引入二级粒度。代价是写放大更大、合并必须重写整个 split；收益是概念单一，每一层都能独立演进。

### 取舍四：默认产老格式，trailer 靠显式开关推进

`QW_ENABLE_SPLIT_FOOTER_TRAILER` 默认关闭，因为老 reader 会把尾部四字节当 hotcache 长度，追加 trailer 会让它们直接读错。这个取舍把「格式演进」变成一个运维排期问题而不是代码兼容问题：先升级所有 reader，再打开 writer 开关。它牺牲了新格式的即时可用，换来了滚动升级期间不会读到坏数据。

## 边界与常见误解

**误解一：以为 split 是一个目录，里面装着若干文件。** 它是单个 `.split` 文件，`BundleStorage` 在文件内部模拟出一个「文件名到字节区间」的映射。tantivy 以为自己在读目录，实际读的是 bundle 内的一段字节。

**误解二：以为 `SplitState` 的变化会改写 split 文件。** 三态跃迁只改 metastore 记录，正文文件从 staged 到删除都是同一份字节。删除的「物理动作」发生在 GC 阶段，且只是删文件，不是改文件。

**误解三：以为 `num_docs` 或 `uncompressed_docs_size_in_bytes` 是文件大小。** 注释明确写着后者是「原始 JSON 载荷的字节和，不是 split 文件大小」。真正的文件大小对应 `footer_offsets.end`，`as_split_info` 就是这么填 `file_size_bytes` 的。

**误解四：以为成熟度是可见性开关。** `SplitMaturity` 只决定能否被合并，不决定能否被搜到。未成熟的 split 照样在查询计划里，只是还会被合并器挑中继续合并。

**误解五：以为元数据库丢了就没救了。** 每个 split 内嵌了 `split_recovery_metadata`，`try_from_recovery_metadata` 能从文件反推出 `SplitMetadata` 与父 split 列表。只要文件还在，记录可以重建。

**误解六：以为 `footer_offsets` 指向整个文件。** 它只覆盖 footer 那段字节——`BundleFileRanges` 的 JSON、hotcache 与长度字段。segment 正文在 footer 之前的区间里，由 `BundleFileRanges` 这张映射表逐个定位。把 `footer_offsets` 当成文件大小会漏掉真正需要读的 segment 区间。

**误解七：以为所有 split 都有固定 trailer。** 写侧默认仍产老格式，因为老 reader 把尾部四字节当 hotcache 长度。只有设置了 `QW_ENABLE_SPLIT_FOOTER_TRAILER=true` 写出的 split 才带 16 字节 trailer；`locate_split_footer_range` 必须同时支持两种布局，reader 先升级是滚动发布的前提。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `quickwit/quickwit-metastore/src/split_metadata.rs` | `SplitMetadata` | 不可变元数据的十五个字段定义 |
| `quickwit/quickwit-metastore/src/split_metadata.rs` | `Split` | 可变外壳：状态与两个时间戳 |
| `quickwit/quickwit-metastore/src/split_metadata.rs` | `footer_offsets` | 一次范围请求打开 split 的关键字段 |
| `quickwit/quickwit-metastore/src/split_metadata.rs` | `try_from_recovery_metadata` | 从内嵌 protobuf 反推元数据与父 split |
| `quickwit/quickwit-metastore/src/split_metadata_version.rs` | `VersionedSplitMetadata` | 读旧写新的版本闸门 |
| `quickwit/quickwit-storage/src/bundle_storage.rs` | `open_from_storage` | 从 footer 打开 split bundle 的入口 |
| `quickwit/quickwit-storage/src/bundle_storage.rs` | `locate_split_footer_range` | trailer 优先、legacy 回退的 footer 定位 |
| `quickwit/quickwit-indexing/src/actors/packager.rs` | `build_hotcache` | 生成 hotcache，固化启动必读集 |
| `quickwit/quickwit-indexing/src/actors/merge_executor.rs` | `process_merge` | 读旧写新的合并，产出 `replaced_split_ids` |

## 参考

- [Quickwit 官方仓库](https://github.com/quickwit-oss/quickwit)：`SplitMetadata`、`BundleStorage`、`packager` 等全部符号的出处。
- [Quickwit Split Format 文档](https://github.com/quickwit-oss/quickwit/blob/main/docs/internals/split-format.md)：split 单文件格式、footer 布局与 trailer 灰度推进的权威说明。
- [Quickwit 架构概览](https://quickwit.io/docs/overview/architecture)：索引与检索如何围绕不可变 split 组织。

## 与主核 / AI 的关系

主核的存储层同样追求「追加写、不原地改」，但把页级可变状态显式建了出来；Quickwit 把可变部分压缩到 `SplitState` 一个字段，不可变部分交给 `SplitMetadata`。五条工程启示：

1. **不可变单元是并发的免费午餐。** 只要正文永不改变，多个 reader 就不需要锁。给 agent 设计共享状态时，优先问「能不能把可变部分剥出来单独管理」，而不是一上来就加锁。
2. **定位信息要跟着数据走。** `footer_offsets` 冗余在元数据与文件里，让打开动作只需一次范围请求。缓存与检索系统都应把「去哪读」和「读什么」一起存，避免先探测再读取的两跳。
3. **状态越多，越要拆成可变外壳 + 不可变内核。** `Split` 只把三个可变字段放在外层，其余全部冻结。这类结构让状态机的推理面积极小。
4. **格式演进要 reader 先行。** trailer 的灰度顺序说明：在分布式系统里，"能读新格式"必须先于"会写新格式"，否则滚动升级期间必然读到坏数据。
5. **自描述数据是灾备底线。** 内嵌 `split_recovery_metadata` 让元数据库全丢仍可重建。任何把元数据与正文分离的系统，都应在正文里留一份可反推的身份副本。

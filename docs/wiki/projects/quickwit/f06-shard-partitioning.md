---
project: quickwit
feature: shard-partitioning
title: Shard 与索引分片：逻辑分区、物理 split 与文件名里的 shard_id
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-proto/src/types/shard_id.rs
    symbols: [ShardId, as_str, as_u64, From]
  - path: quickwit/quickwit-metastore/src/split_metadata.rs
    symbols: [Split, SplitMetadata, partition_id, split_id]
  - path: quickwit/quickwit-indexing/src/models/split_attrs.rs
    symbols: [SplitAttrs, partition_id, create_split_metadata]
  - path: quickwit/quickwit-metastore/src/checkpoint.rs
    symbols: [PartitionId, SourceCheckpoint, per_partition]
  - path: quickwit/quickwit-proto/src/types/split_id.rs
    symbols: [SplitId, new, from_ulid]
  - path: quickwit/quickwit-storage/src/split_cache/mod.rs
    symbols: [strip_suffix]
---

# Shard 与索引分片：逻辑分区、物理 split 与文件名里的 shard_id

## 先讲个场景

你给一个 Kafka source 配了 4 个分区（`max_num_partitions = 4`），写入端按消息 key 把文档分散到 4 个 shard。查询时你只想搜 `tenant_id = acme` 的数据，希望引擎只访问相关 split，而不是把整个索引的所有 split 都扫一遍。你打开索引目录，看到的却是一堆 `<split_id>.split` 文件——文件名里是 ULID 风格的长串，没有 `shard-3` 这样的可读标签。

这里有两层东西被混淆了：**shard 是摄取自的逻辑分区**，代表「文档从哪条流来、按什么顺序来」；**split 是索引侧的物理文件**，代表「一批已被索引的文档」。`ShardId` 与 `SplitId` 是两套独立生成的标识，文件名里用的是 `SplitId`（ULID），而不是 `ShardId`。那查询按 tenant 裁剪时靠什么定位文件？靠 split 元数据里的 `partition_id` 字段——它由 shard 路由决定，被写进 `SplitMetadata` 与 `SplitAttrs`，但**不直接编进文件名**。

这一页讲清楚这套映射：shard 怎么变成 checkpoint 里的 `PartitionId`，`partition_id` 怎么随 split 一起落进元数据，为什么文件名用 ULID 而不是分片号，以及为什么「索引分片」与「物理 split」不是一一对应关系。

## 一句话职责

`ShardId` 是全局唯一的逻辑分区键（字符串，通常来自 Kafka 分区号补零成 20 位）；摄取侧的 checkpoint 按 `PartitionId` 记录位点；索引侧把 shard 路由结果写成 `SplitAttrs.partition_id`，生成 `SplitId`（ULID）作为文件名；查询侧按 split 元数据里的 `partition_id` 裁剪要访问的 split，文件名本身不携带分片信息。

## 机制是什么

### Shard 是摄取层的逻辑分区

`ShardId` 定义在 `quickwit-proto`，是对 `ByteString` 的包装，要求**全局唯一**——不同 source 的两个 shard 不能有相同 id。数字 shard 号通过 `From<u64>` 转成 20 位补零字符串（`format!("{shard_id:0>20}")`），所以 Kafka 分区 3 变成 `"00000000000000000003"`；也可以用 ULID 生成字符串 id。`as_u64()` 尝试把字符串解析回数字——只有数字型 shard id 才能解析成功。

shard 的核心用途在 checkpoint：`SourceCheckpoint` 里 `per_partition: HashMap<PartitionId, Position>`，按分区记录已处理到的位置。`PartitionId` 是 `Arc<String>` 包装，`From<u64>` 同样补零成 20 位——这与 `ShardId` 的数字表示对齐。写入端按 shard 并行拉取、按分区推进位点，重启后从每个分区的断点继续。

### Split 是索引侧的物理文件

`Split` 由可变部分（`split_state`、`update_timestamp`、`publish_timestamp`）与不可变的 `SplitMetadata` 组成，后者带 `#[serde(flatten)]`。`SplitMetadata` 里有关联字段：`split_id`、`index_uid`、`partition_id`、`source_id`、`node_id`、`num_docs`、`footer_offsets` 等。`partition_id: u64` 记录这批文档来自哪个逻辑分区，`split_id` 是文件的唯一标识。

`SplitId` 定义在 `quickwit-proto/src/types/split_id.rs`，内部是 `Arc<str>`（克隆便宜，频繁当缓存键用）。`SplitId::new()` 生成一个 ULID；若环境变量 `QW_RANDOM_SPLIT_PREFIX=true`，会把 ULID 末 4 位随机字符挪到前缀（`4random_22remaining`），用于在 S3 上打散键前缀、避免热点。源码特别强调：代码其余部分必须把 `SplitId` 当**不透明字符串**，不许从中提取时间戳——这个间接层让生成器可以改格式而不波及全系统。

<figure class="wiki-viz" data-viz="quickwit-shard-partitioning-relate" data-kind="graph-relate" data-title="索引、shard、split 与 partition_id 的归属关系"></figure>

### 文件名用 SplitId，不用 shard_id

存储层里 split 文件路径是 `<index_uri>/<split_id>.split`：索引根目录下直接放 `<split_id>.split`。`split_cache` 从文件名反解 id 时用 `strip_suffix(".split")`。**没有任何地方把 shard_id 编进 split 文件名**。查询按分片裁剪时，从 metastore 拿到 split 列表，按每条 `SplitMetadata.partition_id` 过滤，再按 `split_id` 拼出文件路径去读。

### 两者不是一一对应

一个 shard 在摄取过程中会连续产出多个 split（每攒够一批文档就提交一个），所以 shard → split 是 1:N。反过来，合并可以把不同 shard 的 split 合到一起——源码注释说不同 `partition_id` 的 split 合并「不伤害正确性，但理想情况下不该合」。所以 split → shard 也不是严格 1:1：一个 split 的 `partition_id` 记录了主要来源分区，但合并后可能混合了多个分区的文档。这就是「逻辑分区」与「物理文件」分离的直接后果。

### 它不解决什么

- **不保证 split 与 shard 一一对应。** 一个 shard 产生多个 split；合并也可能混合多个分区。
- **不从文件名反推 shard。** 文件名只有 ULID 风格的 `SplitId`，`partition_id` 只在元数据里。
- **不按 shard 并行查询。** shard 是写入并行单位；查询并行按 split 调度，两者粒度不同。
- **不把 ShardId 做成数字。** 它是字符串，数字型只是其中一种约定（补零 20 位）。

### 上下游是谁

- **上游**：source 配置 `max_num_partitions` 决定 shard 数；路由表达式按字段值把文档分配到 shard。
- **核心**：`ShardId`/`PartitionId` 在 checkpoint 中定序；`SplitAttrs.partition_id` 把分区写进 split 元数据。
- **下游**：metastore 按 `partition_id` 过滤 split；storage 按 `split_id` 拼文件名读取。

## 数据结构长什么样

### ShardId 的两种形态

`ShardId(ByteString)` 内部是字节串。`From<u64>` 用 `format!("{shard_id:0>20}")` 补零到 20 位——这样数字 3 与字符串 `"3"` 不是同一个 id，且与 `PartitionId::from(u64)` 的表示一致。`From<Ulid>` 用 ULID 字符串。`as_u64()` 只对补零后的数字串有效，对 ULID 型返回 None。Serialization 直接写成字符串。

### SplitMetadata 的分区字段

`SplitMetadata` 里 `partition_id` 与 `source_id`、`node_id` 相邻存放——这三个字段一起回答「这批数据从哪个 source 的哪个分区来、由哪个节点产出」。查询规划按 source/partition 裁剪时读的是前两个，故障排查与容量统计时看的是 `node_id`。`num_docs` 与 `footer_offsets` 则服务代价估算：根搜索按 `num_docs` 估任务权重，叶搜索按 `footer_offsets` 只读 split 尾部索引，不必下载整个文件。把分区标签与这些物理字段放在同一结构里，正是「逻辑来源与物理布局在 split 这一层汇合」的具体表现。

### 文件名反解的边界

`split_cache` 从本地缓存文件名反解 id 时只做一件事：`split_filename.strip_suffix(".split")`。它不解析 ULID、不读随机前缀、不查 shard——得到的是一个不透明字符串，直接当 key 用。这说明存储层对 id 的唯一要求是「能唯一命名文件」，任何语义（分区、时间、来源）都不从文件名读取。若开启 `QW_RANDOM_SPLIT_PREFIX`，文件名从 26 字符 ULID 变成 27 字符的 `4random_22remaining.split`，反解逻辑一行都不用改——这就是「把 id 当不透明串」带来的好处。

### SplitId 的 ULID 布局

默认 `SplitId::new()` 生成 26 字符的 ULID（Crockford base32）。开启 `QW_RANDOM_SPLIT_PREFIX` 后布局变成 `<4 随机字符>_<22 剩余字符>`（27 字符）：把 ULID 末 4 位（纯随机位）挪到前面，保留全部熵，同时让 S3 键前缀分散。文件名是 `{split_id}.split`——前缀变化对查询透明，因为代码把 id 当不透明串。

| 标识 | 生成处 | 形态 | 用途 |
|---|---|---|---|
| `ShardId` | source 分区 | 20 位补零数字或 ULID 字符串 | checkpoint 位点、写入并行 |
| `PartitionId` | checkpoint | `Arc<String>`，同样补零 | 位点表键 |
| `partition_id` | split 元数据 | u64 | 查询裁剪、合并策略 |
| `SplitId` | `SplitId::new()` | ULID（可带随机前缀） | 文件名、缓存键 |

### 为什么用 Arc 包住字符串

`ShardId` 内部是 `ByteString`，`PartitionId` 与 `SplitId` 内部是 `Arc<String>` / `Arc<str>`。这些都是引用计数包装：id 在摄取、搜索、缓存各层被大量复制与当哈希键，若每次克隆都复制整段字符串，开销会很明显。`Arc` 让克隆只增引用计数，实际字符串只存一份。`SplitId` 的注释特意点出这一点——「 frequently used as a cache key and copied around the search and indexing pipelines」。这也是为什么这几类标识不直接用 `String`：它们不是数据本身，而是到处流转的键。

### 两套 id 的全局性差异

`ShardId` 的注释要求「globally unique」，但这里的全局是跨 source、跨索引的——不允许两个不同 source 的 shard 用同一个 id。这个约束让控制面仅凭 shard id 就能定位唯一摄取任务。`SplitId` 的全局性来自 ULID 的随机性，不需要集中分配。两者都满足全局唯一，但实现方式完全不同：一个是约定 + 命名空间管理，一个是概率唯一 + 不透明串。理解这一点才不会以为「shard 号 3 与 split 的 ULID 能互相推导」。

<figure class="wiki-viz" data-viz="quickwit-shard-partitioning-array" data-kind="array-segments" data-title="分片号与 split 文件名里各自的编码方式"></figure>

## 怎么实现的

### 第一步：source 按分区产生 shard

source 的 `max_num_partitions` 把流切成固定数量的分区。每条文档按路由表达式或 key 被分配到某个 `ShardId`。`ShardId` 保证全局唯一——不同 source 的同号分区也必须靠 source 维度区分。数字分区号用 20 位补零字符串表示，便于排序与健康检查（控制面节点间同步 shard 分配时直接用字符串比较）。

### 第二步：checkpoint 按分区记位点

`SourceCheckpoint.per_partition` 以 `PartitionId` 为键、`Position` 为值。每个 shard 独立推进：摄取端按位置顺序发文档，确认后把该分区的位置写进 checkpoint。重启时从每个分区的断点恢复。这一步把「写入并行」建立在 shard 粒度上——同分区有序、跨分区无序。

### 第三步：文档带着 partition_id 进 split

`SplitAttrs` 记录这批文档的 `partition_id`，由上游路由结果决定。`create_split_metadata` 把它复制进 `SplitMetadata`，再随发布写进 metastore。这一步是 shard 信息进入物理世界的唯一通道——之后查询只能靠元数据里的 `partition_id` 识别分区，不能再回头问 shard。

`create_split_metadata` 在复制分区号的同时还做了一件与分区相关的事：它按 merge policy 计算 split 的成熟度，并受保留策略约束。虽然这看似与分区无关，但成熟度决定合并与搜索调度，而合并可能混合不同分区——于是分区隔离的「理想情况」与合并策略的「实际选择」在这里交汇。源码的立场很务实：不强制隔离，只在合并策略里提供考虑 `partition_id` 的机会。

### 第四步：SplitId 生成与落盘

`SplitId::new()` 生成 ULID（可选随机前缀），split 打包后用 `<split_id>.split` 作为对象存储键。注意 `SplitId` 与 `ShardId` 完全独立生成：前者在索引侧每次提交时生成，后者在摄取侧由 source 分区定义。文件名里没有任何分片信息，这是「物理 split 不绑定逻辑 shard」的具体体现。

### 第五步：查询按元数据裁剪

查询规划从 metastore 列出相关 split，按 `partition_id` 与查询条件（如 tenant 过滤）筛掉不相关的，再按 `SplitId` 拼路径去存储读 footer 与正文。这里有个重要边界：裁剪靠的是 split 元数据里的 `partition_id`，不是文件名解析；若一个 split 在合并后混合了多个分区，`partition_id` 只是一个代表值，查询仍可能因它而漏掉混进来的其他分区文档——这就是源码注释说「不同 partition_id 不该合并」的原因。

### 第六步：合并对分区的影响

`MergePolicy` 挑候选 split 时可以考虑 `partition_id`：理想情况下只合并同分区的 split，避免混合。但源码明确说混合不伤害正确性——因为查询过滤 tenant 时依赖的是文档里的实际字段值，而不是 split 的分区标签；分区标签只是裁剪优化。合并后新 split 拿到新的 `SplitId`，`partition_id` 取来源之一或按规则决定。

<figure class="wiki-viz" data-viz="quickwit-shard-partitioning-flow" data-kind="flow-chart" data-title="文档按 shard 路由、写入 split 与查询裁剪的分叉"></figure>

## 一次操作里数据怎么变

一个 Kafka source、4 个分区，文档按 `tenant_id` 路由，看一条 `acme` 文档从 shard 到 split 的路径：

| 步 | 对象 | 标识 | 说明 |
|---|---|---|---|
| 0 | 文档 | `tenant_id=acme` | 路由表达式算出目标 shard |
| 1 | ShardId | `"00000000000000000003"` | 第 3 号分区，20 位补零 |
| 2 | checkpoint | `PartitionId("…03") → Position(offset=150)` | 位点按分区推进 |
| 3 | SplitAttrs | `partition_id=3`, `num_docs=500` | 攒够一批提交 |
| 4 | SplitId | `01HZX…`（ULID） | 索引侧独立生成，与 shard 号无关 |
| 5 | split 文件 | `01HZX….split` | 文件名没有分片标签 |
| 6 | SplitMetadata | `partition_id=3`, `split_id=01HZX…` | 发布进 metastore |
| 7 | 查询 | `WHERE tenant_id=acme` → 按 partition_id=3 裁剪 | 只读相关 split |

第 4 步是很多人会困惑的地方：既然第 1 步已经有 shard 号，为什么不再用它当文件名？因为 shard 号只在单个 source 内唯一、且稳定不变；而 split 是每次提交都新生成的不可变文件，需要一个全局唯一且不透露语义的标识。ULID 满足「分布式生成无冲突」，加上可选随机前缀满足「S3 键分散」，比稳定的分片号更合适。

### 分区标签的局限

`partition_id` 是 u64，而 shard id 是字符串（可能是 ULID）。当 shard 用 ULID 字符串时，`SplitAttrs.partition_id: u64` 无法直接容纳它——路由层需要把字符串 shard id 映射到 u64 分区号，或者用另一种分区方案。这提醒我们：源码里 `partition_id` 与 `ShardId` 是两套类型，只有数字型 shard 才能自然对应；ULID 型 shard 的分区信息走其他路径。

另一处局限是「位点按分区、数据按 split」之间的错位。checkpoint 记录的是每个 `PartitionId` 处理到哪个位置，而 split 一旦发布就脱离了分区流——它只是一批已索引文档。若某个 split 因合并混合了多个分区，checkpoint 的 per-partition 位点无法告诉你这个 split 里具体混了哪些分区的文档，只能靠文档自身的字段在查询时过滤。这再次说明：分区标签是写入期的路由提示，不是读期的数据隔离保证。

### 一个 shard 产多个 split 的完整时间线

把第 1–6 步扩展成时间维度会更清楚：分区 3 的流持续到来，摄取端每处理一批就推进一次 checkpoint，但索引端不是每批都立刻提交——它在内存里攒够阈值或遇到 force_commit 才产出一个 split。于是同一个 `ShardId("…03")` 先后产出 split A、B、C，三个不同的 `SplitId`、三个文件名，但 `partition_id` 都是 3。checkpoint 位点始终是「已确认处理到的位置」，可能领先于「已落成 split 的位置」——中间那些还在内存索引里的文档尚未可查。这个领先量正是写入可见性延迟的来源，也是 checkpoint 推进必须与 split 发布协调的原因。

## 关键取舍

**逻辑分区 vs 物理文件。** shard 服务于写入顺序与位点管理，split 服务于索引不可变与查询调度。两者解耦让写入并行度与查询并行度可以独立调整，代价是「按分区裁剪」只能靠元数据标签，不是文件系统层级的目录结构。

**ULID vs 分片号做文件名。** ULID 分布式生成无冲突、不透露语义，可选随机前缀还能打散 S3 热点；分片号稳定但只在 source 内唯一、且会暴露时间顺序。源码把 `SplitId` 定为不透明串，正是为了保留换生成策略的自由。

**补零 20 位字符串 vs 整数。** `ShardId` 与 `PartitionId` 都把数字补零成定宽字符串，让排序、序列化、健康检查格式统一，代价是 `as_u64()` 只能解析这类特定格式，ULID 型 shard 走另一条路。

## 边界与常见误解

**误解一：以为 split 文件名里有 shard 号。** 没有。文件名是 `{split_id}.split`，`split_id` 是 ULID；分片信息在 `SplitMetadata.partition_id` 里。

**误解二：以为一个 shard 对应一个 split。** 不是。一个 shard 连续产出多个 split（攒批提交）；合并也可能把多个 shard 的 split 合到一起。

**误解三：以为 `ShardId` 一定是数字。** 它是字符串包装。`From<u64>` 补零 20 位只是常见约定，也支持 ULID 字符串。

**误解四：以为 `partition_id` 能精确代表 split 里所有文档的分区。** 合并后可能混合多个分区，`partition_id` 只是代表值。源码说混合「不伤害正确性」但「理想情况下不该合」——它只是裁剪优化，不是数据隔离保证。

**误解五：以为随机前缀改变了 SplitId 的熵。** 没有。它只是把 ULID 末 4 位纯随机字符挪到前面，总熵不变，目的是打散 S3 键前缀避免热点。

**误解六：以为查询按 shard 并行。** 不是。shard 是写入并行单位；查询按 split 调度，在叶节点本地并发执行多个 split 搜索。

**误解七：以为 `ShardId` 的全局唯一靠中心化分配。** 不是。数字型靠 source 维度的约定（分区号 + source 身份），ULID 型靠概率唯一；控制面维护 shard 分配表，但 id 本身不靠计数器发放。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `quickwit/quickwit-proto/src/types/shard_id.rs` | `ShardId` | 全局唯一的逻辑分区键 |
| `quickwit/quickwit-proto/src/types/split_id.rs` | `SplitId` | ULID 文件标识，可带随机前缀 |
| `quickwit/quickwit-metastore/src/split_metadata.rs` | `SplitMetadata` | `partition_id` 随 split 发布 |
| `quickwit/quickwit-indexing/src/models/split_attrs.rs` | `SplitAttrs` | 路由结果写进 split 元数据 |
| `quickwit/quickwit-metastore/src/checkpoint.rs` | `PartitionId` | 位点表的分区键 |
| `quickwit/quickwit-storage/src/split_cache/mod.rs` | `strip_suffix` | 从文件名反解 split_id |

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit-proto`、`quickwit-metastore`、`quickwit-indexing` 的实现。
- [Quickwit 文档：索引与 shard](https://quickwit.io/docs/concepts/architecture)：分布式索引的分区与 split 概念。
- [ULID 规范](https://github.com/ulid/spec)：`SplitId` 使用的可排序唯一标识格式。

## 与主核 / AI 的关系

主核的表/页是「逻辑与物理强绑定」的存储单元；quickwit 把逻辑 shard 与物理 split 彻底解耦，让写入并行与查询调度各自演化。三条启示：

1. **逻辑分区与物理文件解耦。** 用元数据标签而非文件名承载分区语义，让文件布局可独立优化（ULID、随机前缀、合并）。AI 数据管道里也应把「数据来自哪个分区」与「数据存在哪个文件」分开。
2. **把标识当不透明串。** `SplitId` 不许外部提取语义，换生成策略时不波及全系统；这是可演进接口的好范例。
3. **裁剪靠元数据不靠命名。** 查询按 `partition_id` 过滤 split 而非解析文件名——命名只是寻址，元数据才是语义。

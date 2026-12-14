---
project: quickwit
feature: checkpoint-position-record
title: Checkpoint 位点记录
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-metastore/src/checkpoint.rs
    symbols: [PartitionId, PartitionDelta, IndexCheckpoint, SourceCheckpoint, IndexCheckpointDelta, SourceCheckpointDelta, check_compatibility, try_apply_delta, record_partition_delta]
  - path: quickwit/quickwit-proto/src/types/position.rs
    symbols: [Position, Beginning, Offset, Eof, as_eof]
  - path: quickwit/quickwit-indexing/src/source/mod.rs
    symbols: [SourceRuntime, fetch_checkpoint, BatchBuilder, emit_batches]
  - path: quickwit/quickwit-indexing/src/models/raw_doc_batch.rs
    symbols: [RawDocBatch, checkpoint_delta, force_commit]
  - path: quickwit/quickwit-indexing/src/source/doc_file_reader.rs
    symbols: [ObjectUriBatchReader, read_batch, record_partition_delta, Position]
  - path: quickwit/quickwit-metastore/src/metastore/file_backed/file_backed_index/mod.rs
    symbols: [publish_splits, try_apply_delta]
---

# Checkpoint 位点记录

## 先讲个场景

一个 Kafka source 正在消费三个分区的消息。进程跑到一半被 kill，重启后你要回答一个要命的问题：每条消息到底处理到哪了？如果从最开始重读，会重复摄入几百万条；如果跳过一段没处理的，数据就永久丢失。Quickwit 的答案是一个按 source、按分区记录的位点：`IndexCheckpoint` 里存着"每个 source 的每个 partition 最后处理到的 Position"。重启时 `fetch_checkpoint` 把它读回来，source 从每个分区的位点继续往下读。

但位点不是随便记一个数字就够。它必须回答三个细节：第一，位点的单位是什么——Kafka 用消息 offset、文件 source 用字节偏移、ingest API 用队列 offset，`Position` 枚举用 `Beginning`、`Offset`、`Eof` 三档统一承载；第二，一批数据的位点怎么表达——`PartitionDelta` 用 `(from, to]` 区间，起点是"期望的旧位置"，终点是"处理完的新位置"；第三，如果重启后发现位点与手里的 delta 对不上怎么办——`check_compatibility` 用三分比较判断兼容、跳过或拒绝。这一页讲的就是这份位点记录的数据结构、推进步骤与兼容性防线。

## 一句话职责

Checkpoint 位点记录是"索引 → source → partition"三层 map：`IndexCheckpoint` 按 `SourceId` 找 `SourceCheckpoint`，后者按 `PartitionId` 找 `Position`；写入时通过 `SourceCheckpointDelta` 携带每个分区的 `(from, to]` 区间，`check_compatibility` 校验起点不与已确认位点冲突后 `try_apply_delta` 把终点写进去，从而让 source 重启后能从分片级精确续读。

## 机制是什么

### 三层 map 对应三层身份

`checkpoint.rs` 里的结构像俄罗斯套娃。`IndexCheckpoint` 是 `BTreeMap<SourceId, SourceCheckpoint>` 的扁平化包装（`#[serde(flatten)]`），`SourceCheckpoint` 是 `BTreeMap<PartitionId, Position>` 的包装。一级索引是 source——一个索引可以有多个摄取源；二级索引是 partition——每个 source 有多个分片；叶子是 `Position`——该分片最后处理到的位置。这套结构决定了位点只能"按 source 定位、按 partition 逐个推进"。

`PartitionId` 是对 `Arc<String>` 的包装，既能表示 Kafka 分区号，也能表示 ingest 队列号或文件 source 的默认分区。`From<u64>` 把数字格式化成 20 位左补零的字符串，让字符串的字典序与数值序一致——`BTreeMap` 按 key 迭代时分区顺序稳定。`SourceCheckpoint` 里若某个 partition 缺失，语义是"它的一条消息都没处理过"，这是 `position_for_partition` 返回 `Option<&Position>` 的原因。

### Position 的三档与 EOF 语义

`Position` 枚举定义在 `quickwit-proto/src/types/position.rs`，三档是 `Beginning`、`Offset(Offset)`、`Eof(Option<Offset>)`。`Beginning` 表示分区起点，`Offset` 是具体位置（字节偏移或消息 offset），`Eof` 表示"读到分区末尾"，`Eof(None)` 表示从未写入过任何消息。排序规则是 `Beginning < Offset < Eof`，`Eof(None) < Eof(offset)`。

`as_eof()` 把 `Beginning` 转成 `Eof(None)`、把 `Offset(o)` 转成 `Eof(Some(o))`——这个转换在文件 source 读到文件尾时用到：`ObjectUriBatchReader::read_batch` 在读到末尾时记 `Position::eof(new_offset)`，普通批次记 `Position::offset(new_offset)`。位点能区分"暂时读到这"和"确认读完了"，这对判断 source 是否需要继续拉取很关键。

### delta 表达一批数据

`SourceCheckpointDelta` 内部是 `BTreeMap<PartitionId, PartitionDelta>`，每个 `PartitionDelta` 是 `{from: Position, to: Position}`，表达区间 `(from, to]`——注意是左开右闭。`IndexCheckpointDelta` 再包一层 `source_id`，是跨节点传输的原子单元：它既说明"哪个 source"，又说明"每个分区从哪到哪"。

`TryFrom<Range<u64>>` 揭示了单位换算：Rust 的 `[start, end)` 被转成 `(start-1, end-1]`。`start==0` 时 from 是 `Position::Beginning`，否则是 `Offset(start-1)`；`end==0` 时 to 是 `Beginning`。之所以减一，是因为位点记的是"最后处理的那条"而不是"下一条的起点"。理解这个换算，才能明白为什么 delta 里的数字看起来总是比批次的文档编号小一。

### record_partition_delta 的链式规则

`record_partition_delta(partition_id, from, to)` 往 delta 里记一个分区区间。它先拒绝 `from >= to`（空区间或负区间，`EmptyOrNegativeDelta`）；然后用 `BTreeMap::entry` 检查该分区是否已有区间：若已有且 `existing.to == from`，把终点延长到 `to`（链式追加）；若已有但 `existing.to != from`，返回 `IncompatibleCheckpointDelta`（不连续）；若没有则插入新区间。这条规则让一个批次里同一分区的多段读取能被拼成一段连续区间，同时拒绝交错乱序的拼接。

### 兼容性三分比较

`SourceCheckpoint::check_compatibility(delta)` 对每个 delta 分区做三分比较：当前位点与 `delta.from` 相等——兼容（正常衔接）；当前位点小于 `delta.from`——兼容但 warn（`some positions were skipped`，例如 Kafka 超过保留期后的跳位）；当前位点大于 `delta.from`——返回 `IncompatibleCheckpointDelta`（delta 落后于已确认位点）。`try_apply_delta` 先跑兼容性检查，通过后才逐个 `insert(partition, partition_delta.to)`；不兼容时一个分区都不写。这套"先校验后写入"是位点不越过未确认数据的直接保证。

<figure class="wiki-viz" data-viz="quickwit-checkpoint-layout" data-kind="struct-layout" data-title="IndexCheckpoint 的三层 map：索引到 source 到 partition 再到 Position"></figure>

## 数据结构长什么样

### 四层结构的字段清单

| 结构 | 内部字段 | 语义 |
|---|---|---|
| `IndexCheckpoint` | `per_source: BTreeMap<SourceId, SourceCheckpoint>` | 一个索引的全部 source 位点 |
| `SourceCheckpoint` | `per_partition: BTreeMap<PartitionId, Position>` | 一个 source 的各分区末位置 |
| `IndexCheckpointDelta` | `source_id`, `source_delta` | 一次发布携带的位点增量 |
| `SourceCheckpointDelta` | `per_partition: BTreeMap<PartitionId, PartitionDelta>` | 各分区的 `(from, to]` 区间 |

`IndexCheckpoint` 与 `SourceCheckpoint` 都是可序列化的：前者 `#[serde(flatten)]` 把 source map 平铺，后者自定义 `Serialize`/`Deserialize` 把 `BTreeMap<String, String>` 转成 `BTreeMap<PartitionId, Position>`——wire 上分区 id 与位置都是字符串，读回时用 `Position::from(String)` 解析。这让位点能以 JSON 形式存在 metastore 记录里，也能跨节点传输。

### `PartitionDelta` 的区间语义

```rust
pub struct PartitionDelta {
    pub from: Position,
    pub to: Position,
}
```

`from` 是排他起点（delta 之前的位点），`to` 是包含终点（delta 之后的新位点）。`record_partition_delta` 的链式检查要求新 delta 的 `from` 等于现有 `to`，所以一个 delta 内同一分区的多次记录必须首尾相接。`Debug` 实现把区间打成 `partition:(from..to]`，读作"处理了 from 之后到 to 为止"。

### `Position` 的取值与排序

`Position::Beginning` 序列化成空字符串（`BEGINNING = ""`），`Offset` 是 20 位补零的数字字符串，`Eof(None)` 是 "~"（`EOF_PREFIX`），`Eof(Some(offset))` 是 "~" 加偏移。注意这里的 `Display` 实现同时是 chitchat 与 serde 的序列化格式，注释明确写着"Modify with care"——改动它会牵动集群状态传播与位点持久化两处。`as_i64`/`as_u64`/`as_usize` 对 `Offset` 与 `Eof(Some)` 返回内部数字，对 `Beginning`/`Eof(None)` 返回 None。这套设计让"分区起点"和"分区末尾"成为一等公民，而不是用一个哨兵数字（如 -1）表示。

`Offset` 本身是对 `ByteString` 的包装，构造时统一用 `format!("{offset:0>20}")` 补齐到固定宽度。这一步和 `PartitionId::from(u64)` 的补零异曲同工：都是为了让字符串排序等价于数值排序。`Position` 的 `Ord` 实现直接用枚举变体的声明序（Beginning < Offset < Eof），所以 `BTreeMap<PartitionId, Position>` 里的 value 也能被稳定比较——虽然位点 map 只用 key 做索引，但测试中经常需要比较两个 checkpoint 的大小关系。

`Position` 还提供了 `as_eof()`：把 `Beginning` 变成 `Eof(None)`、把 `Offset` 变成 `Eof(Some)`，而 `Eof` 保持不变。文件 source 在 `ObjectUriBatchReader::read_batch` 读到文件末尾时会把普通 offset 转成 eof 位点，告诉下游"这个分区已经读完"。这个转换让位点能表达"暂时读到第 N 条"与"确认读完了"的区别，是文件 source 判断续读是否需要继续的依据。

### 位点落在哪里

位点不写进 split 正文，而是存进 metastore：Postgres 后端存 `index_metadata.checkpoint`，file_backed 后端存索引 manifest 的 `checkpoint` 字段。`SourceRuntime::fetch_checkpoint` 读 `index_metadata` 后调 `source_checkpoint(source_id)` 取回该 source 的位点——若 source 已注册却查不到位点，返回 `Internal` 错误。发布时位点随 `PublishSplitsRequest.index_checkpoint_delta_json_opt` 一起到达 metastore，被 `deserialize_index_checkpoint` 还原成 `IndexCheckpointDelta`。

### 位点 vs. split 元数据：两种"进度"

容易混淆的是，`SplitMetadata` 里的 `delete_opstamp` 与 checkpoint 位点不是一回事。`delete_opstamp` 是删除任务的水位线，标记 split 上应用到了哪个删除操作；checkpoint 位点是摄取源的处理进度，标记 source 读到了哪条消息。前者服务于删除过滤，后者服务于断点续读。两者各自独立演进，发布 split 时一起被写进 metastore 记录，但语义完全不同——把删除水位当成摄取位点会导致重读或漏删。

### 序列化的字符串边界

`SourceCheckpoint` 自定义序列化把 `BTreeMap<PartitionId, Position>` 转成 `BTreeMap<String, String>`：key 是 `partition.0`（`Arc<String>` 解引用），value 是 `position.to_string()`。反序列化时用 `PartitionId::from(string)` 与 `Position::from(string)` 反向还原。`IndexCheckpointDelta` 则整体被 `serde_json::to_string` 塞进 proto 的可选字符串字段，跨 gRPC 边界传输。这条"字符串化"的设计让位点格式对人类可读（直接在 metastore 里能看到 `{"partition-1": "00042"}` 这样的值），代价是每次访问都要解析字符串。

<figure class="wiki-viz" data-viz="quickwit-checkpoint-advance" data-kind="step-machine" data-title="一次成功写盘后 checkpoint 的推进步骤：只有 delta 校验通过才写终点" steps: 5></figure>

## 怎么实现的

### 第一步：source 从 metastore 读回位点

`SourceRuntime::fetch_checkpoint` 构造 `IndexMetadataRequest::for_index_uid`，向 metastore 拉索引元数据，然后 `checkpoint.source_checkpoint(self.source_id())` 取该 source 的 `SourceCheckpoint`（可能是空的）。每个具体 source（Kafka、文件、ingest API、Pulsar、Kinesis）在 `emit_batches` 开头都调它，用返回的位点决定从哪里开始读。这是重启续读的起点。

### 第二步：读批次时用 record_partition_delta 记增量

source 每批构造 `SourceCheckpointDelta`。以文件 source 为例，`ObjectUriBatchReader::read_batch` 每读一批就调 `record_partition_delta(partition_id, Position::offset(old), Position::offset(new))`（读到末尾时用 `Position::eof`）；Kafka source 用 `Position::offset(offset)` 记当前消息位置。`RawDocBatch` 把 `docs`、`checkpoint_delta`、`force_commit` 绑在一起——位点和文档在同一批次里产生，不会错配。

### 第三步：indexer 把分区增量串起来

`RawDocBatch` 流进 indexer，`SourceCheckpointDelta::extend` 把多批的增量拼成一段：`extend` 内部对每个分区调 `record_partition_delta`，要求前后严格相接。indexer 把这些增量累积成 `IndexCheckpointDelta { source_id, source_delta }`，放进 `IndexedSplit` 的 `checkpoint_delta_opt`。此时位点还没落盘——它跟着 split 一起走，等发布才推进。

### 第四步：uploader 与 publisher 携带位点

uploader 在 `make_publish_operation` 里把 `checkpoint_delta_opt` 打包进 `SplitsUpdate`；publisher 用 `serialize_checkpoint_delta` 把它序列化成 JSON，填进 `PublishSplitsRequest.index_checkpoint_delta_json_opt`。位点在整条索引流水线里始终与对应 split 绑定，从不单独提交——这是"位点不越过未确认数据"的结构性保证。

### 第五步：metastore 校验并写入

`publish_splits` 反序列化出 `IndexCheckpointDelta`，调 `index_checkpoint.try_apply_delta(delta)`。后者按 source_id 找到 `SourceCheckpoint`，先 `check_compatibility` 三分比较，通过后把每个分区的 `to` 写进 `per_partition`。这一步和 split 状态变更在同一个 `mutate` 闭包里，一次落盘——位点与 split 可见性要么一起成功，要么一起不变。

### 第六步：不兼容时的处理

若 `check_compatibility` 发现 delta 起点早于当前位点，返回 `IncompatibleCheckpointDelta`，`try_apply_delta` 不修改任何分区，整次发布失败。publisher 收到错误后按错误类型决定重试或终止流水线。位点停在原地，source 下次重启仍从已确认位点续读——重复数据不会发生，因为不合法的 delta 被拒绝。

### 第七步：跳过间隙的容忍

`check_compatibility` 对"当前位点小于 delta 起点"只 warn 不拒绝。这对应 Kafka 分区超过保留期被清理的场景：位点被跳过一段，但 delta 仍在已确认位点之后，继续推进是安全的。这一设计让位点机制能容忍外部系统的保留策略，而不是僵化地要求严格连续。

### 第八步：分片级精度的来源

位点之所以能精确到分片级，是因为 `SourceCheckpoint` 按 `PartitionId` 分别记位置。一个 source 的三个分区可以有三个不同的 offset，`check_compatibility` 与 `try_apply_delta` 都逐分区处理。重启时 source 对每个分区独立续读，不会因某个分区落后而拖累其他分区。这个精度来自结构——`BTreeMap<PartitionId, Position>` 的 key 就是分片身份。

<figure class="wiki-viz" data-viz="quickwit-checkpoint-gap" data-kind="flow-chart" data-title="位点兼容性三分比较：相等衔接、落后容忍、超前拒绝"></figure>

## 一次操作里数据怎么变

跟踪 Kafka source 的一个分区，看四个量：`SourceCheckpoint` 里的位点、`SourceCheckpointDelta` 的 `(from, to]`、`IndexCheckpointDelta`、`PublishSplitsRequest` 的序列化字段。

| 步 | 动作 | 已存位点 | delta | 请求字段 | 结果 |
|---|---|---|---|---|---|
| 0 | 重启读位点 | 10 | — | — | 分区 p 从 10 续读 |
| 1 | 读消息 11–15 | 10 | (10, 15] | — | 批次带 delta |
| 2 | indexer 累积 | 10 | (10, 15] | — | split 携带 delta |
| 3 | publisher 序列化 | 10 | (10, 15] | JSON | 请求带位点 |
| 4 | metastore 写盘 | 15 | 已消费 | — | 位点推进到 15 |
| 5 | 再次重启 | 15 | — | — | 从 15 续读 |

### 第 1 步：位点与文档同批产生

读消息 11–15 时，`record_partition_delta(p, offset(10), offset(15))` 记录 `(10, 15]`。这个 delta 和 5 条文档一起进 `RawDocBatch`。位点的 `from=10` 正是已存位点——衔接合法。

### 第 3 步：序列化跨节点传输

publisher 把 `IndexCheckpointDelta` 序列化成 JSON 放进请求。wire 上分区 id 与位置都是字符串，metastore 用 `Position::from(String)` 还原。`serialize_checkpoint_delta` 在 publisher 侧、`deserialize_index_checkpoint` 在 metastore 侧，两端对称。

### 第 4 步：原子写入

metastore 在 `mutate` 闭包里先校验位点兼容（10 ≤ 10，相等衔接），再把 `to=15` 写进 `SourceCheckpoint.per_partition[p]`。同时 split 从 staged 变 published。两者一次落盘，没有半状态。

### 为何先校验后写是必要的

假设反过来——先写终点再校验——那么一次不兼容的 delta 会先把位点推到错误值，再在后续步骤报错。进程若在这两步之间崩溃，位点就永久越过了未确认数据，重启后 `fetch_checkpoint` 读到错误值，那批消息再也不会被重读。`try_apply_delta` 的"check_compatibility 全通过才 insert"顺序把这两个动作绑成一个不可分的整体——这正是位点机制可靠性的来源。

### 第 5 步：重启续读

新进程 `fetch_checkpoint` 读到 p=15，从 15 之后继续读。若第 4 步失败（位点没推进），重启仍从 10 读，重读那 5 条——但因为 split 也没发布，查询结果不会重复。这就是位点与 split 绑定提交的最终意义。

### 从第 0 步到第 5 步的因果闭环

把六步连起来看：读回位点决定从哪开始，读批次产生 `(from, to]` 增量，增量随 split 发布，metastore 校验后写终点，下次读回又读到新终点。这是一个自我强化的闭环——每一步的输出都是下一步的输入。闭环上任何一处失败（读批次失败、发布失败、兼容性拒绝）都会让位点停在上一个已确认值，而位点的幂等性正是从"只前进、不回退、先校验后写入"这三条规则里来的。

## 关键取舍

### 取舍一：区间带起点 vs. 只记终点

`PartitionDelta` 同时记 `from` 与 `to`，让 metastore 能判断 delta 是否落在已确认位点之前。只记终点就无从防御重复应用。代价是 delta 体积翻倍、需要维护链式衔接；收益是重复摄入与落后 delta 在元数据层被拦住。

### 取舍二：字符串分区 id vs. 数值

`PartitionId(Arc<String>)` 用字符串而非整数，能统一 Kafka 分区号、ingest 队列号和文件 source 的默认分区。`From<u64>` 的 20 位补零让数值分区的字典序与数值序一致。代价是每次 `as_u64` 要解析字符串；收益是跨 source 的统一表示。

### 取舍三：容忍跳过间隙 vs. 严格连续

`check_compatibility` 对"位点小于 delta 起点"只 warn，容忍 Kafka 保留期清理造成的跳位。代价是可能掩盖真正的数据丢失；收益是位点机制能适应外部系统的保留策略，不会因一段被清理的消息卡死整条流水线。

### 取舍四：位点随 split 提交 vs. 独立提交

位点被绑进 `PublishSplitsRequest` 与 split 一起提交，而不是 source 独立上报。这让"位点推进"与"数据可见"共享一次原子写，代价是位点推进必须等 split 发布——但如果发布失败，位点也不会前移，避免"位点越过未确认数据"。

## 边界与常见误解

**误解一：以为位点是一个全局数字。** 它是三层 map，按 source、按分区分别记录。同一 source 的不同分区位点可以相差很远。

**误解二：以为 `Position::Eof` 只是 End-of-file 的缩写。** 它表示"确认读到分区末尾"，`Eof(None)` 还表示"从未写入过消息"。排序上 `Offset < Eof`，所以 EOF 位点不会与某个 offset 混淆。

**误解三：以为 delta 里的数字与文档编号一致。** `TryFrom<Range<u64>>` 做了 `[start, end)` → `(start-1, end-1]` 的换算，位点记的是"最后处理那条"而非"下一条起点"。wire 上 `Beginning` 序列化成空字符串、EOF 序列化成 "~" 加偏移，不是字面量 "beginning"/"eof"。

**误解四：以为位点不兼容只影响单个分区。** `check_compatibility` 一旦发现任一分区不兼容就返回错误，`try_apply_delta` 不修改任何分区——要么全部应用，要么全部不应用。

**误解五：以为位点独立于 split 提交。** 位点随 `PublishSplitsRequest` 与 split 一起发布，共用一次 metastore `mutate` 落盘。这是"不丢不重"的结构性保证。

**误解六：以为跳位一定报错。** 当前位点小于 delta 起点时只 warn（`some positions were skipped`），不拒绝；只有 delta 起点早于当前位点才判不兼容。

**误解七：以为 `delete_opstamp` 是摄取位点。** 它是 split 上的删除任务水位线，服务于删除过滤；checkpoint 位点才是 source 的读取进度。两者独立演进，不要混用。

**误解八：以为位点只支持数字偏移。** `Position` 有 `Beginning`、`Offset`、`Eof` 三档，EOF 状态用枚举值而非魔法数字表达，排序上 `Beginning < Offset < Eof`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `quickwit/quickwit-metastore/src/checkpoint.rs` | `IndexCheckpoint` | source → partition → Position 三层 map |
| `quickwit/quickwit-metastore/src/checkpoint.rs` | `PartitionDelta` | 分区的 `(from, to]` 区间 |
| `quickwit/quickwit-metastore/src/checkpoint.rs` | `check_compatibility` | 兼容 / 跳过 / 拒绝三分比较 |
| `quickwit/quickwit-metastore/src/checkpoint.rs` | `try_apply_delta` | 先校验后写入的位点推进 |
| `quickwit/quickwit-proto/src/types/position.rs` | `Position` | Beginning / Offset / Eof 三档 |
| `quickwit/quickwit-indexing/src/source/mod.rs` | `fetch_checkpoint` | 重启时从 metastore 读回位点 |
| `quickwit/quickwit-indexing/src/models/raw_doc_batch.rs` | `checkpoint_delta` | 文档与位点同批绑定 |
| `quickwit/quickwit-indexing/src/source/doc_file_reader.rs` | `ObjectUriBatchReader::read_batch` | 读取时记录分区增量 |

## 参考

- [Quickwit 官方仓库](https://github.com/quickwit-oss/quickwit)：`IndexCheckpoint`、`Position`、`check_compatibility` 等符号的出处。
- [Quickwit 摄取文档](https://quickwit.io/docs/overview/architecture)：source 位点与索引发布的关系。
- [Quickwit Metastore 设计](https://quickwit.io/docs/internals/metastore)：checkpoint 在 metastore 中的存储形态。

## 与主核 / AI 的关系

主核用事务日志的顺序号追踪复制进度，Quickwit 用三层 map + `(from, to]` 区间做到同样的事，但完全在对象存储之上。五条工程启示：

1. **位点要带期望起点。** `PartitionDelta.from` 让重复应用在元数据层就被识别，比靠调用方去重可靠。
2. **先校验后写入是原子性的廉价实现。** `check_compatibility` 全通过才 `try_apply_delta`，不兼容时一个分区都不动。
3. **按分片独立记录。** `BTreeMap<PartitionId, Position>` 让一个分区的落后不拖累其他分区，重启后各自续读。
4. **把进度与数据绑定提交。** 位点随 split 一起发布，避免"进度越过未确认数据"这类最难查的 bug。
5. **哨兵状态要做成一等公民。** `Beginning` / `Eof` 用枚举值而非魔法数字，排序与序列化都清晰可推理。

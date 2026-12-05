---
project: influxdb
feature: table-buffer
title: chunk_time 列式内存表与覆盖写去重
page_type: feature
schema_version: 1
refs:
  - path: influxdb3_write/src/write_buffer/table_buffer.rs
    symbols: [TableBuffer, ChunkTimeBuffer, MutableTableChunk, SnapshotChunk, BufferedBatches, var_col_max_bytes, partitioned_record_batches]
  - path: influxdb3_write/src/lib.rs
    symbols: [ChunkFilter]
---
## 一句话职责

把解析好的行按「数据时间所属的 gen1 时间窗」塞进列式构建器，并在同一个窗内用行键哈希把覆盖写折叠成「旧行标记作废、新行继承缺字段」——这是 InfluxDB 3 唯一需要在内存里做去重的地方。

## 机制是什么

`table_buffer.rs` 的第一行注释就是它的定位：「The in memory buffer of a table that can be quickly added to and queried」。`TableBuffer` 只有两个字段：`chunk_time_to_chunks: BTreeMap<i64, ChunkTimeBuffer>` 与 `snapshotting_chunks: Vec<SnapshotChunk>`。**`BTreeMap` 而不是 `HashMap`** 是因为查询要按时间范围扫，有序结构让「取某个区间内的窗」变成一次区间迭代。

`ChunkTimeBuffer` 是「一个时间窗内的所有 chunk 加上跨越它们的覆盖写索引」。字段注释把这个设计的目的说得比任何文档都清楚：「A chunk_time usually holds one chunk; a var-column overflow splits it into several, and hoisting the index here keeps overwrite collapsing working across the split — including on WAL replay, where batch boundaries (and therefore split points) can differ from the original ingest.」**索引必须挂在窗上而不是 chunk 上**，否则重放时批边界不同、切分点不同，覆盖写就会漏掉。

`row_key_to_index: HashMap<u128, (usize, usize)>` 的注释写「Overwrite identity of each live row -> (chunk index, row index)」，值里同时存 chunk 序号与行序号——因为一个窗可能有多个 chunk。行键本身由 `row_key_for` 算：把 tag 列按 `ColumnId` 排序（`tag_scratch.sort_unstable_by_key(|(id, _)| *id)`），逐列把 `id.to_be_bytes()`、长度、值字节依次写进 scratch，最后追加 `row.time.to_be_bytes()`，再用 `SipHasher13::new_with_keys(k0, k1)` 算 128 位。**排序 + 定长编码 + 时间戳** 三件事合起来保证了「同一行键在任何批次顺序下都得到同一个哈希」。

覆盖写的落地在 `add_rows`。它先取 `last = self.chunks.len() - 1`（新行永远追加到最后一个 chunk），然后对每行：

- `row_key_to_index.get(&row_key)` 命中且 `ci == last`：追加到当前 chunk，`CarrySource::Local(ri)` 让新行继承旧行缺的字段，然后 `target.mark_superseded(ri)` 把旧行标作废；
- 命中但 `ci != last`：旧行在更早的 split chunk 里，`CarrySource::Foreign(&earlier[ci], ri)` 从那个 chunk 继承字段，并 `earlier[ci].mark_superseded(ri)`；
- 未命中：`CarrySource::None`，普通追加。

两次 `split_at_mut(last)` 是为了绕过借用检查——同时可变地持有「前面的 chunk 数组」和「最后一个 chunk」，这正是「跨 chunk 继承」在 Rust 里的写法。

作废不是删除。`MutableTableChunk` 里有一个 `live: BooleanBufferBuilder` 与 `superseded_count`，`mark_superseded` 只改位图并计数。真正过滤发生在 `materialize`：它的注释写「Rows superseded by a later duplicate are skipped in the same pass that copies the builders, so no consumer (query or persist) sees two versions of one point from this chunk and no second copy is made to hide them」，也就是说**查询与落盘共用同一个过滤动作**，不存在「查询时过滤、落盘时再过滤」的两套逻辑。`live_rows` 在没有作废行时返回 `runs: None` 的快速路径（`LiveRows { rows: rows.clone(), kept: rows.len(), runs: None }`）。

溢出切分是另一条独立机制。`var_col_max_bytes()` 返回 Arrow 变长列的字节上限（生产代码里读 `influxdb3_types::arrow_limits::ARROW_VAR_COL_MAX_BYTES`，测试用 `thread_local` 的 `TEST_VAR_COL_MAX_BYTES` 覆写）。`buffer_chunk` 先扫一遍这批行，按列累计 string/tag 的字节数得到 `incoming_per_column`，然后 `would_exceed_limit_with` 判断「现有字节 + 新增字节是否超限」，超了就在窗里 `push` 一个 `MutableTableChunk::new()`。`saturating_add` 而不是裸加，避免累计值溢回小数字导致误判。

`partitioned_record_batches` 是查询侧的出口：它接受 `ChunkFilter`，先按 `test_time_stamp_min_max` 剪掉时间不重叠的快照 chunk，再按表 schema 的列顺序把每列取出来重建 `RecordBatch`（`column_by_name` 找不到就报 `Error::FieldNotFound`），最后按 `chunk_time` 分组返回 `HashMap<i64, BufferedBatches>`。

## 怎么实现的

从「缓冲入口」到「落盘出口」的完整链路是这样的：

1. `TableBuffer::buffer_chunk(chunk_time, rows)` 取或建该窗的 `ChunkTimeBuffer`，算溢出、必要时切 chunk，再 `ctb.add_rows(rows)`；
2. `add_rows` 逐行算行键、查索引、继承字段、标作废、更新索引；
3. 快照时 `TableBuffer::snapshot(table_def, older_than_chunk_time)` 把**所有小于水位**的窗整块 `remove` 出来，逐窗、逐 chunk 转成 `SnapshotChunk`，并把这些 chunk 移到 `self.snapshotting_chunks`；
4. `partitioned_record_batches` 让查询同时看到两类数据——`snapshotting_chunks` 里冻结的 `record_batch`，以及仍活跃的 `chunk_time_to_chunks`；
5. 每个 `SnapshotChunk` 的 Parquet 落盘完成后，`remove_snapshotting_chunk(chunk_time, chunk_ordinal)` 才把它摘掉。

第 3 步有两条容易被忽略的细节，都在 `snapshot` 的注释里。第一，**作废行全满的 chunk 会被跳过**：「Every row of an earlier split chunk can be superseded by overwrites landing in a later split; such a chunk has nothing to persist and would otherwise become an empty parquet file.」判断条件是 `chunk.superseded_count == chunk.row_count`。第二，`chunk_ordinal` 是切分序号：「The ordinal makes each chunk individually addressable, both for its parquet path and for `remove_snapshotting_chunk` once that parquet file exists.」

第 5 步的注释解释了为什么不能整表清空：「Callers persist the chunks of one snapshot concurrently and must drop each chunk only once its own parquet file is queryable — a chunk is served from `snapshotting_chunks` until then, and from the parquet file after, so dropping it early makes those rows briefly invisible to queries.」**可见性窗口是「冻结 chunk 存在到对应 Parquet 可读」这段区间**，提前摘掉就会有短暂的数据丢失窗口。

`queryable_buffer` 侧还做了一层排序补偿。它在组装 chunk 列表时用 `(snapshotting, snapshotting_min_max, i64::MAX - 1)` 这样的元组给冻结 chunk 记账，注释写「Snapshotting (frozen, pre-persist) batches rank strictly below live batches: an overwrite arriving while a snapshot's parquet files are being written lands in a live chunk and must win dedup against the frozen state deterministically.」——**冻结数据永远排在活跃数据之前**，这样「快照期间来的覆盖写」在去重时稳定地赢。

`superseded_since_watermark` 与 `reset_superseded_watermark` 两个方法挂着 `expect(dead_code, reason = "read by a materialization cache that does not exist yet")`。这是仓库里罕见的「为未来留的钩子并且明确标注」的例子——它承认了设计意图（作废位置的水位可以给物化缓存做增量刷新）而实现尚未存在。

## 关键取舍

**源码事实：** `ChunkTimeBuffer` 的「hoisting the index here keeps overwrite collapsing working across the split — including on WAL replay, where batch boundaries (and therefore split points) can differ from the original ingest」；`row_key_for` 的排序 + `to_be_bytes` 编码 + `SipHasher13` 128 位；`add_rows` 的三种 `CarrySource`；`materialize` 的「no consumer (query or persist) sees two versions of one point from this chunk and no second copy is made to hide them」；`var_col_max_bytes` 的 `ARROW_VAR_COL_MAX_BYTES`；`would_exceed_limit_with` 的 `saturating_add`；`snapshot` 的「such a chunk has nothing to persist and would otherwise become an empty parquet file」与 `chunk_ordinal` 的双重用途；`remove_snapshotting_chunk` 的「dropping it early makes those rows briefly invisible to queries」；`queryable_buffer` 里「frozen batches rank strictly below live batches」；两个 `dead_code` 水位的 `reason`。

**架构推论：**

- **行键必须与批次顺序无关**，否则重放（批边界不同）与在线写入会算出不同的去重结果，同一份数据在两次恢复后可能长得不一样。排序 tag 列正是为了消除顺序依赖。
- **作废位图而不是物理删除**，让「追加」保持 O(1)，把过滤成本推到一次批量 materialize；代价是内存里会留死行，且 `computed_size` 必须把 `live.capacity() / 8` 也算进去。
- **索引挂在窗级**是一个「为了重放一致性而多付一点内存」的选择：chunk 级索引更省，但切分点变化会导致索引失效。
- **溢出切分而不是报错**，让超大 string 列（接近 Arrow 的 ~2 GiB 上限）仍可写入，代价是同一时间窗会产出多个 Parquet 文件、路径需要 `chunk_ordinal` 后缀。

**而有一处主核明显更强：** 主核 `engine/db/src/storage/heap.c` 与 `heap_compact.c` 处理「同一主键被覆盖」用的是**页内元组版本链 + 显式 vacuum/compaction 回收**：旧版本留在页里，由 `heap_compact.c` 在空间阈值触发时整理，回收后的空间回到 `freelist.c` 供后续复用。InfluxDB 3 的作废行**不会被回收**——它们留在内存 chunk 里直到快照，快照后整块丢弃。主核的机制支持「长事务仍要看到旧版本」，InfluxDB 3 只需要「当前快照之后的最新版本」，因此它可以把回收这件事完全省掉。反过来说，主核必须做原地更新与空间复用，所以它的写入路径天然包含 latch、freelist 与 compaction 三套机制，而 InfluxDB 3 的写入路径只有一个 `HashMap` + 一个位图。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `influxdb3_write/src/write_buffer/table_buffer.rs` | `TableBuffer` | 表级缓冲：时间窗到 chunk 的有序映射 + 冻结 chunk 列表 |
| `influxdb3_write/src/write_buffer/table_buffer.rs` | `ChunkTimeBuffer` | 单窗的 chunk 数组与跨 chunk 的覆盖写索引 |
| `influxdb3_write/src/write_buffer/table_buffer.rs` | `MutableTableChunk` | 列式构建器、存活位图、作废计数、变长列字节计数 |
| `influxdb3_write/src/write_buffer/table_buffer.rs` | `SnapshotChunk` | 冻结后的不可变批次及其序号与时间范围 |
| `influxdb3_write/src/write_buffer/table_buffer.rs` | `BufferedBatches` | 查询侧拿到的「窗 → 批次」结果单元 |
| `influxdb3_write/src/write_buffer/table_buffer.rs` | `var_col_max_bytes` | 变长列字节上限，测试可 thread-local 覆写 |
| `influxdb3_write/src/write_buffer/table_buffer.rs` | `partitioned_record_batches` | 按时间过滤、按 schema 列序重建批次 |
| `influxdb3_write/src/lib.rs` | `ChunkFilter` | 时间下界/上界与 tag 字面量保证组成的过滤器 |

## 参考

- [InfluxDB 3 Core 源码仓库](https://github.com/influxdata/influxdb)
- [Apache Arrow 的列式内存格式规范](https://arrow.apache.org/docs/format/Columnar.html)
- [InfluxDB 3 Core 的数据模型文档](https://docs.influxdata.com/influxdb3/core/reference/key-concepts/data-elements/)
- [Apache Arrow Rust 实现的 BooleanBufferBuilder 文档](https://docs.rs/arrow/latest/arrow/array/builder/struct.BooleanBufferBuilder.html)
- [InfluxDB 3 Core 的写入去重与覆盖语义说明](https://docs.influxdata.com/influxdb3/core/write-data/)

## 与主核 / AI 的关系

主核 `engine/db/` 与 InfluxDB 3 都面对「同一行键被重复写入」的问题，但一个用**版本链 + 空间回收**，一个用**位图 + 整窗丢弃**。

**其一，旧版本的生命周期。** 主核的元组有显式版本头，`engine/db/src/storage/heap.c` 的扫描按可见性挑版本，旧版本要等 compaction 才回收；InfluxDB 3 的旧行在 `mark_superseded` 之后立刻对所有消费者不可见，只在内存里占着位置，快照后随 chunk 一起消失。前者支持长时间点查询与长事务，后者只支持「最新值」。

**其二，去重的时机。** 主核在**读**时判定可见性（每行都要判），InfluxDB 3 在**写**时折叠（每行只判一次），读时只做一次位图过滤。写时折叠意味着去重结果被固化进内存结构，代价是「同一行键再加入新字段」需要 `CarrySource` 的继承逻辑。

**其三，空间管理。** 主核有 `freelist.c` 与 `heap_compact.c` 两套机制回收页内与页间空洞；InfluxDB 3 没有回收器，只有 `var_col_max_bytes` 触发的切分与快照后的整体丢弃。这是「不可变文件 + 整块重写」模型的直接推论：既然文件写一次就不再改，内存里的中间态也就不需要回收器。

**其四，可见性窗口的显式化。** InfluxDB 3 用 `snapshotting_chunks` 把「已冻结但 Parquet 还没可读」这段窗口做成一个显式状态，`remove_snapshotting_chunk` 是唯一的出口；主核的等价窗口是「脏页已刷但检查点未推进」，它由 WAL 的 LSN 水位隐式表达。前者好推理，后者好压缩。

对 agent 工程的启示：**一，去重键的计算必须与到达顺序无关**，排序 + 定长编码是消除顺序依赖的通用手法，任何「先到先得」的哈希都会在重放路径上埋雷。**二，索引挂在哪个层级要按「会被切分的最小单位」的父级来定**，挂在会变的层级上就注定在重放时失配。**三，把「不可见但未消失」做成显式状态**，`snapshotting_chunks` 比「靠时序假设数据还在」可靠。**四，过滤逻辑只写一份**，`materialize` 同时服务查询与落盘，避免了「查询看不到、落盘却写进去」这类漂移。**五，为未实现的优化留钩子时标注清楚**，`expect(dead_code, reason = ...)` 让后来者知道这是设计意图而不是死代码。

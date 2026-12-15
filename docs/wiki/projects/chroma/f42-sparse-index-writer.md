---
project: chroma
feature: sparse-index-writer
title: SparseIndexWriter 稀疏索引构建：按维度建倒排，查询只走近邻维度
page_type: feature
schema_version: 2
refs:
  - path: rust/index/src/sparse/writer.rs
    symbols: [SparseWriter, SparseFlusher, set, delete, commit, delta, block_size, max_writer, offset_value_writer]
  - path: rust/index/src/sparse/types.rs
    symbols: [DEFAULT_BLOCK_SIZE, DIMENSION_PREFIX, encode_u32, decode_u32, TopKHeap, threshold]
  - path: rust/index/src/sparse/reader.rs
    symbols: [SparseReader, wand, CursorHead, CursorBody, dimension_upper_bound, block_upper_bound, load_block_maxes]
  - path: rust/segment/src/blockfile_metadata.rs
    symbols: [SparseIndexWriter, SparseIndexFlusher, fork_sparse_index_writer, is_key_maxscore_enabled]
---

# SparseIndexWriter 稀疏索引构建：按维度建倒排，查询只走近邻维度

## 先讲个场景

一条文本经过嵌入后得到的不是 1536 个浮点数，而是「第 5 维 0.8、第 10 维 0.3、第 9527 维 1.2」这样只有几百个非零项的清单。如果把这样的向量按稠密方式存，几乎所有字节都是零；如果查询时也按稠密方式打分，就要把每个文档的每一维都乘一遍。

Chroma 的稀疏索引走的是倒排路线：把「(维度, 文档偏移) → 值」这样的三元组按维度分桶，同一维度的所有文档条目排在一起，形成一条 posting list。查询来了之后，只取查询里非零的那几个维度对应的列表，在列表内部用 WAND 的枢轴（pivot）机制跳过不可能进前 k 的文档。代价从「文档数 × 全维度」变成「查询非零维度数 × 这些维度上的文档数」。

这一页讲清楚这条倒排是怎么建出来的。`SparseWriter` 先把所有写操作攒进一个以维度为键的 `DashMap`，`commit` 时按维度排序、把值写进 offset-value blockfile，同时为每 `block_size`（默认 128）个偏移算出块最大值，写进 max blockfile。查询侧 `SparseReader::wand` 用这两个上界决定哪些文档必须真正打分。读完之后应该能回答：为什么分块最大值能让查询跳过整段文档，以及「按维度建倒排」具体落在哪两个 blockfile 的哪些键上。

## 一句话职责

`SparseIndexWriter` 是 segment 层的一个枚举门面（`Wand(SparseWriter)` 或 `MaxScore(MaxScoreWriter)`），WAND 分支把稀疏向量的非零项按维度攒进 `delta: DashMap<u32, DashMap<u32, Option<f32>>>`，`commit` 时写 offset-value blockfile 与 max blockfile 两个文件，查询只用查询非零维度涉及的列表与块上界打分。

## 机制是什么

### 两个同名但不同层的 SparseIndexWriter

源码里有两个同名类型，先把它们分开，否则读代码会迷路。第一个在 `rust/blockstore/src/arrow/sparse_index.rs`，是 blockfile 内部的「稀疏索引」写入器：它维护 `BTreeMap<SparseIndexDelimiter, Uuid>`，把键范围映射到块 id，服务于 Arrow blockfile 的随机读取。第二个在 `rust/segment/src/blockfile_metadata.rs`，是本页的主角：`pub(crate) enum SparseIndexWriter<'me>`，它决定稀疏向量索引用 WAND 还是 MaxScore 算法实现。

本页讲第二个。它上面挂着两条分支：`Wand(SparseWriter<'me>)` 与 `MaxScore(MaxScoreWriter<'me>)`；`set` / `delete` / `commit` 只是按分支转发。分支的选择来自 schema：新集合若 `is_key_maxscore_enabled(sparse_key)` 为真就建 MaxScore，否则建默认 WAND；已有集合则看 segment 的 `file_path` 里有没有 posting blockfile——有就 fork MaxScore，有 max + offset-value 两个文件就 fork WAND。这条路由让同一份元数据段能同时承载两种稀疏索引格式。

### 写路径：先攒增量，再按维度提交

`SparseWriter` 的核心字段是 `delta: Arc<DashMap<u32, DashMap<u32, Option<f32>>>>`。外层键是维度 id，内层键是文档 offset，值是 `Option<f32>`：`Some(v)` 表示 upsert，`None` 表示删除。`set(offset, sparse_vector)` 遍历传入的 `(dimension_id, value)`，对每个维度 `entry(dimension_id).or_default().insert(offset, Some(value))`；`delete` 同理写 `None`。这一步完全在内存里，没有碰 blockfile。

为什么用两层 DashMap 而不是一层？因为 commit 阶段需要按维度遍历所有受影响条目，并和旧索引的同维度数据合并。外层按维度分桶后，一次 `delta.remove(dimension_id)` 就能把该维度的全部更新一次取走，天然形成"按维度处理"的批次。内层 DashMap 再按 offset 分桶，方便与旧的 offset→value 映射合并。

<figure class="wiki-viz" data-viz="chroma-siw-layers" data-kind="arch-layers" data-title="SparseIndexWriter 在 segment 与 index 两层之间的依赖与转发方向"></figure>

### 谁调用这个门面

`MetadataSegmentWriterShard` 持有 `sparse_index_writers: HashMap<String, SparseIndexWriter>`，每个启用稀疏索引的 metadata key 对应一个独立索引——这意味着同一个集合可以为不同元数据字段各建一份稀疏倒排。`set` / `delete` 由元数据写入路径按字段分发到对应 writer。此外还有一个 `legacy_sparse_index_writer: Option<SparseIndexWriter>`，专门承载早期没有 key 命名空间时留下的裸 `SPARSE_*` 索引：老的合拢流程总会刷一份稀疏索引，哪怕集合从没用过稀疏向量（那份索引是空的），fork 时要把它带着走，否则下次打开会因"部分索引存在、部分不存在"而失败。

### 为什么 WAND 是默认

schema 未提供显式算法选择时走 WAND 分支。WAND 把上界拆成"维度级"与"块级"两级，查询侧用枢轴累加维度上界确定"至少有可能进前 k 的最大文档号"，再用块上界跳过整段。它不需要像 MaxScore 那样为每一维维护一个独立的 posting blockfile 目录，两个 `<u32, f32>` blockfile 就能承载全部数据。代价是每个 query term 在枢轴阶段都要读一次维度最大值与块最大值——但这两个文件比 offset-value 文件小得多，代价可接受。

### 与查询侧的契约

写入端与查询端不共享进程内状态，唯一的契约就是两个 blockfile 的键布局：offset-value 文件里 `(encode_u32(dim), offset) → f32`，max 文件里 `(DIM, dim) → f32` 与 `(encode_u32(dim), block_end) → f32`。`SparseReader::load_block_maxes` / `load_offset_values` 按前缀批量加载，`wand` 再按 `(dimension_id, encoded_prefix, query)` 建游标。只要写入端保证键布局与排他上界语义，查询端就能正确工作——这也是为什么 `max_offset + 1` 这个"加一"必须写对。

### 查询侧只用非零维度涉及的列表

`SparseReader::wand` 拿到查询向量后，先把它转成 `(dimension_id, encode_u32(dimension_id), query)` 三元组，并为查询里每个维度建一个游标。游标有两个上界：`dimension_upper_bound = query * dimension_max`（整维的上界）与 `block_upper_bound = query * block_max`（当前块的上界）。枢轴选择时累加各维的 `dimension_upper_bound`，一旦超过当前 top-k 阈值就确定一个 pivot；若已累加的 `block_upper_bound` 不够高且 pivot 落在下一个块边界之前，就跳到块边界。这就是"查询只访问查询非零维度涉及的列表"的具体含义——没有出现在查询里的维度根本不会建游标，自然不会被读取。

### 三块关键数据的分工

| 数据 | 存储位置 | 用途 |
|---|---|---|
| `(维度, 文档 offset) → 值` | offset-value blockfile，前缀 `encode_u32(dim)` | 真正参与打分的稀疏值 |
| `维度 → 全局最大值` | max blockfile，前缀 `DIM` | WAND 枢轴选择时的整维上界 |
| `(维度, 块结束 offset) → 块最大值` | max blockfile，前缀 `encode_u32(dim)` | 跳过整个块的上界 |

块结束 offset 是**排他上界**：`(max_offset + 1, max_value)`，表示这个块覆盖 `[start, max_offset+1)`。查询侧找"offset < block_next_offset 的第一个块"，用排他上界让区间判断统一。

## 数据结构长什么样

### delta 的两层结构

`delta` 是 `Arc<DashMap<u32, DashMap<u32, Option<f32>>>>`。外层 `u32` 是维度 id，内层 `u32` 是文档 offset，`Option<f32>` 编码写操作类型。举一个具体例子：两次 `set(42, [(5, 0.8), (10, 0.3)])` 与 `set(46, [(5, 1.1)])` 之后，delta 里是：

- `5 → {42: Some(0.8), 46: Some(1.1)}`
- `10 → {42: Some(0.3)}`

再调 `delete(42, [5])` 后，`5 → {42: None, 46: Some(1.1)}`。commit 时 `None` 会转成 offset-value blockfile 的 `delete`，`Some` 转成 `set`。

### block_size 与块边界

`DEFAULT_BLOCK_SIZE = 128`（定义在 `sparse/types.rs`），`SparseWriter::new` 的第一个参数就是 block_size。`commit` 里把某维度所有 offset-value 按 offset 排序后，`chunks(block_size as usize)` 分块，每一块 fold 出 `(max_offset, max_value)`，然后写入 `(max_offset + 1, max_value)`。维度最大值 `dimension_max` 则是所有块最大值里的最大者，写进 `DIM` 前缀下。

### 维度编码：base64 前缀

`encode_u32(value)` 把一个 `u32` 维度 id 编成 base64 字符串，用作 blockfile 的 prefix；`decode_u32` 反解。`DIMENSION_PREFIX = "DIM"` 是维度最大值专用的前缀。`commit` 里把所有维度编码后加上 `DIMENSION_PREFIX` 一起排序，把 `DIM` 排到最后处理——因为 `DIM` 字典序大于 base64 编码，`max_writer` 的 `ordered_mutations` 要求写操作按键序提交。这是一个容易被忽略的约束：如果排序规则变了，blockfile 会拒绝写入。

### SparseFlusher 的两个文件 id

`SparseFlusher` 持有 `max_flusher` 与 `offset_value_flusher` 两个 `BlockfileFlusher`。`flush()` 分别以 `<u32, f32>` 类型刷盘；`max_id()` 与 `offset_value_id()` 返回各自的 blockfile id，供上层登记到 segment 的 `file_path`。上层 `SparseIndexFlusher::flush` 按 `metadata_key` 决定键名：有 key 时用 `sparse_max_key(key)` / `sparse_offset_value_key(key)` 做命名空间，没有 key 时用裸的 `SPARSE_MAX` / `SPARSE_OFFSET_VALUE` 承载遗留的匿名索引。

### 为什么块边界按偏移而不是按条数

reader 在跳块时用的是"文档 offset"，不是"第几条记录"。max blockfile 里一条块上界写成 `(block_end_offset, max_value)`，其中 block_end_offset 是排他上界；查询侧结构是 `CursorBody { block_iterator, block_next_offset, block_upper_bound, .. }`，`wand` 里 `body.block_next_offset <= offset` 时就推进到下一条块上界。按 offset 而非按序数的好处是：跳过文档时可以一次性把游标推到块结束处，而不需要知道该块里到底有多少条——块可能因为删除而稀疏，条目数与 offset 跨度并不一致。代价是 writer 分块时用 `chunks(block_size)` 按条数切，但记录的是最后一条的 `max_offset + 1`；若 offset 间隔很大，一个 128 条的块可能跨越几万个 offset，块上界因此偏松，剪枝效果下降。这是稀疏文档 offset 不均匀时的固有弱点，源码没有做特殊补偿。

<figure class="wiki-viz" data-viz="chroma-siw-array" data-kind="array-segments" data-title="offset-value 按 block_size 切成连续分段与每段的排他结束偏移"></figure>

### 与主核稀疏索引的差别

主核的多模态索引以页为单位纳入 buffer pool，稀疏值的块边界与页边界是两回事；Chroma 的稀疏索引块边界直接由 `block_size` 决定，块最大值写进独立的 max blockfile。这个差别决定了上界计算的成本：Chroma 读一个块的最大值只需在 max blockfile 上按 `(prefix, block_end)` 定位一次，不需要把整块稀疏值读出来。

### 空维度与遗漏键的处理

若某维度这次的更新把最后一个 offset 删掉，`offset_values.is_empty()` 为真，代码会从 `dimension_maxes` 里移除该维度，且不会往 max blockfile 写任何条目。查询侧 `wand` 对每个查询维度先 `all_dimension_max.get(dimension_id)`，取不到就 `continue`——这个维度根本不会建游标。这条路径保证了"删空的维度不再产生读放大"：即使 offset-value 文件里还残留着旧键，只要维度最大值不存在，查询就不会访问它。反过来，写入端必须保证维度最大值与块最大值同生共死，否则查询侧会读到维度上界非零但块数据缺失的矛盾状态。

### 两层 DashMap 的锁粒度

外层 DashMap 的 `entry(dimension_id)` 拿到的内层映射本身又是一个 DashMap，所以两个线程同时 `set` 同一个维度的不同 offset 时，冲突只发生在内层这一个文档键上；不同维度之间完全无锁竞争。这个设计让批量灌入稀疏向量时几乎不会因为维度热点串行——相比之下，如果整个 `delta` 是单个 `HashMap<(dim, offset), Option<f32>>`，所有写入都要抢同一把锁。代价是内层映射数量随维度增长，且 commit 时需要遍历两层嵌套结构。

## 怎么实现的

### fork 与 fresh 两条构造路径

`fork_sparse_index_writer` 先看 `posting_file_path`：有则读 `SparsePostingBlock` blockfile，构造 `MaxScoreReader` 并包进 `MaxScoreWriter`，得到 `SparseIndexWriter::MaxScore`；否则看 `max_file_path` 与 `offset_value_file_path` 是否都在，在则分别读两个 `<u32, f32>` blockfile，构造 `SparseReader` 并包进 `SparseWriter`，得到 `SparseIndexWriter::Wand`；两者都没有就返回 `None`。fresh 路径对称：schema 打开 MaxScore 就建 posting writer，否则建两个 `<u32, f32>` writer。

这个"靠文件路径判断算法"的设计让 fork 不需要额外元数据：posting blockfile 存在即 MaxScore，max+offset-value 存在即 WAND。代价是每种算法的产物必须在 flush 时登记到正确的 `file_path` 键，否则下次 fork 会选错分支——`sparse_max_key` / `sparse_posting_key` 这套命名就是为此存在。

### 一次 set 的真实轨迹

<figure class="wiki-viz" data-viz="chroma-siw-trace" data-kind="trace-path" data-title="一次 set 从维度分桶到块上界写入经过与跳过的节点"></figure>

`set(42, [(5, 0.8), (10, 0.3)])` 走过：`SparseIndexWriter::set` → 分支匹配 `Wand(w)` → `SparseWriter::set` → 对每个 `(dim, val)`：`delta.entry(dim).or_default().insert(offset, Some(val))`。这里没有 blockfile 访问，也没有读旧值。跳过的节点是 `commit` 里的排序、块 fold、维度最大值计算——这些只在提交时发生。

随后 `commit` 的轨迹是：`delta.iter()` 收集所有维度 id，加上 `old_reader.get_dimension_max()` 的键，排序去重；为每个维度编码 prefix；`delta.remove(dimension_id)` 取出该维全部更新；与 `old_reader.get_offset_values(prefix)` 的旧值合并；对更新按 offset 排序，逐个 `offset_value_writer.set(prefix, offset, value)` 或 `delete`；把合并后的全部 offset-value 按 offset 排序、分块、算块最大值；最后把维度最大值与块最大值写进 `max_writer`，两个 writer 各自 `commit`。

### 删除与增量合并

删除写 `None`，commit 时走 `offset_value_writer.delete::<_, f32>(prefix, offset)`，同时从 `offset_values` 映射里 `remove(offset)`。合并旧值是增量提交的关键：若某维度这次只改了一个 offset，`old_reader.get_offset_values(prefix)` 会把该维度已有的所有 offset-value 读出来，与新更新合并后重新计算块最大值——因为删掉一个高值可能让整个块的最大值下降。代码里对"该维度没有更新但有旧块最大值"的情况做了特殊处理：直接沿用旧块最大值，跳过重写。

### 排序约束与 ordered_mutations

写入 `max_writer` 前，`encoded_dimensions` 按编码后的 prefix 排序，且 `DIMENSION_PREFIX` 被作为伪维度 push 进去一起排序，确保 `DIM` 前缀最后写。`offset_value_writer` 也按同样顺序处理各维度。这条顺序不是优化而是硬约束：`BlockfileWriterOptions::new(...).ordered_mutations()` 要求写操作按键序提交，违反会报错。

### 上界如何影响查询代价

查询侧的 WAND 循环里，`threshold` 来自 `TopKHeap::new(k).threshold()`，空堆时是一个极小值。每轮累加 `threshold <= accumulated_dimension_upper_bound` 找 pivot，再用 `accumulated_block_upper_bound < threshold && pivot_offset < min_block_next_offset` 决定是否跳到块边界。块越小，块最大值越紧，跳过的文档越多，但 max blockfile 里的条目也越多；块越大则相反。默认 128 是在"上界精度"与"元数据量"之间的折中。

## 一次操作里数据怎么变

还是用 `set(42, [(5, 0.8), (10, 0.3)])` 与 `set(46, [(5, 1.1)])`：

1. 两次 `set` 后，delta 是 `5 → {42: 0.8, 46: 1.1}`、`10 → {42: 0.3}`。此刻 blockfile 完全没动。
2. `commit` 收集维度 `{5, 10}`，编码成 base64 prefix，加上 `DIM` 一起排序，准备逐个处理。
3. 维度 5：合并旧值（假设无旧值），按 offset 排序得 `[(42, 0.8), (46, 1.1)]`，写入 `(encode(5), 42) → 0.8`、`(encode(5), 46) → 1.1`。`block_size=128`，这两个 offset 都在第一块，fold 出 `(46, 1.1)`，写入 `(encode(5), 47) → 1.1`（排他上界 46+1）。`dimension_max = 1.1` 暂存。
4. 维度 10：写入 `(encode(10), 42) → 0.3`，块边界 `(encode(10), 43) → 0.3`，`dimension_max = 0.3`。
5. 处理 `DIM` 前缀：写 `(DIM, 5) → 1.1`、`(DIM, 10) → 0.3`。两个 writer `commit`，`SparseFlusher` 返回两个文件 id。

现在把查询接上：假设查询是 `[(5, 2.0)]`，k=1。`wand` 只为维度 5 建一个游标，`dimension_upper_bound = 2.0 * 1.1 = 2.2`，`block_upper_bound = 2.0 * 1.1 = 2.2`。空堆的 `threshold` 是极小值，枢轴累加直接超过阈值，pivot 落在 offset 42。此时文档 42 的得分是 `2.0 * 0.8 = 1.6`，文档 46 是 `2.0 * 1.1 = 2.2`——按分数排序后前 1 名是文档 46。注意查询维度 10 虽有数据（文档 42 上值 0.3），但因为查询里它是零，完全没有建游标、没有读它的列表，文档 42 因此拿不到那一维的贡献。这正体现了稀疏查询的代价与结果都由"查询非零维度"决定。

三个不变式：**每个维度的块边界偏移严格递增**（否则 reader 的 `find(offset < block_next_offset)` 会死循环）、**维度最大值 ≥ 所有块最大值**（否则枢轴累加的上界不成立，会漏掉候选）、**`DIM` 键最后写**（否则 `ordered_mutations` 拒绝）。

再把一次删除接进这条轨迹：`delete(42, [5])` 只把 `delta[5][42]` 写成 `None`，此刻 offset-value 文件里 `(encode(5), 42) → 0.8` 还在，查询仍可能命中。只有下一次 `commit` 才会把该键 `delete`，并从合并映射里移除 offset 42。由于维度 5 现在只剩 `46 → 1.1`，块 fold 得到 `(46, 1.1)`，块上界仍是 `47 → 1.1`，维度最大值也仍是 1.1——删除的是次大值，上界不变。若删的是 `46 → 1.1`，块上界就会降到 0.8，`(DIM, 5)` 也跟着降到 0.8：这正是 writer 必须读旧值重新 fold 而不能只追加新上界的原因。写入端只要漏掉一次重算，查询侧 `wand` 的枢轴累加就会用一个偏大的上界，可能把本该跳过的文档当作候选，虽不会漏结果，却会白白打分。

最后看一次"维度被删空"：`delete(46, [5])` 之后维度 5 的 offset-value 集合为空，`commit` 走 `offset_values.is_empty()` 分支，从 `dimension_maxes` 里移除键 5，且不为它写任何块上界或维度上界。下一次查询 `[(5, 2.0)]` 时，`wand` 在 `all_dimension_max.get(5)` 处取不到值，直接 `continue`，维度 5 连游标都不建。删除的最终效果不是"写一条 0 值上界"，而是"让整维从索引里消失"——这是一个容易误判的语义差异：若上层靠"维度最大值是否存在"推断某字段有没有稀疏数据，删空字段与从未写过字段在索引层是不可区分的。

## 关键取舍

**两阶段写换合并成本。** `set` 只改内存，`commit` 一次性读旧值、合并、重算上界、写两个文件。代价是提交前的写入不可见；收益是一个维度只重写一次，块最大值总能反映最新值，不会出现"值删了但上界还是旧的"的失真。

**块级上界换元数据量。** 默认 128 条一块，每块在 max blockfile 里占一条 `(block_end, max_value)`。块越小上界越紧、跳过的文档越多，但条目数线性增长；块越大则相反。这是典型的索引粒度旋钮。

**按维度分桶换查询裁剪。** 查询只为零非维度建游标，天然不会读无关列表；但反过来，若查询维度很多（比如几百个），游标排序与枢轴累加的成本会上升。稀疏索引适合"查询也稀疏"的场景。

**双分支门面换格式兼容。** `SparseIndexWriter` 把 WAND 与 MaxScore 收在一个枚举里，靠文件路径 fork，兼容了两种历史格式；代价是每个操作都要 `match`，且必须保证 flush 登记的文件键与算法一致。

## 边界与常见误解

**误解一：以为这里的 SparseIndexWriter 就是 blockfile 的稀疏索引。** 不是。同名类型有两个：blockstore 的 `arrow/sparse_index.rs` 里那个维护 `BTreeMap<Delimiter, Uuid>` 把键范围映射到块 id；本页讲的是 segment 层的枚举门面，决定稀疏向量索引用 WAND 还是 MaxScore。两者分层不同，别混。

**误解二：以为 `set` 会立即写 blockfile。** 不会。`set` / `delete` 只改 `delta` 的两层 DashMap，所有排序、合并、上界计算、写入都发生在 `commit`。提交前查询看不到新数据。

**误解三：以为删除会把块最大值也删掉。** 不会直接删。`None` 更新先转成 offset-value 的 `delete` 并从合并映射里移除，然后整维重新分块、重算块最大值——所以删除一个高值会让所在块的上界下降，这正是需要读旧值合并的原因。

**误解四：以为偏移上界是包含的。** 不是。写入的是 `max_offset + 1`，是排他上界。reader 用 `offset < block_next_offset` 找块，两者配套。把上界当包含会漏掉最后一条。

**误解五：以为所有稀疏索引都用 WAND。** 不。schema 可以开启 `is_key_maxscore_enabled`，新集合走 MaxScore；fork 时看 posting blockfile 是否存在也走 MaxScore。两条路径的产物分别登记在 `sparse_posting_key` 与 `sparse_max_key` / `sparse_offset_value_key` 下。

**误解六：以为块最大值存在 offset-value 文件里。** 不。它在 max blockfile 里，前缀是 `encode_u32(dim)`；offset-value 文件只存 `(维度, offset) → 值`。拆成两个文件是为了让 WAND 枢轴选择只读小得多的上界数据。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/segment/src/blockfile_metadata.rs` | `SparseIndexWriter` | segment 层 WAND/MaxScore 门面 |
| `rust/segment/src/blockfile_metadata.rs` | `fork_sparse_index_writer` | 按文件路径 fork 既有稀疏索引 |
| `rust/index/src/sparse/writer.rs` | `SparseWriter` | WAND 写入器本体 |
| `rust/index/src/sparse/writer.rs` | `delta` / `set` / `delete` | 两层维度分桶的增量暂存 |
| `rust/index/src/sparse/writer.rs` | `commit` / `SparseFlusher` | 排序、分块、写两个 blockfile |
| `rust/index/src/sparse/types.rs` | `DEFAULT_BLOCK_SIZE` / `DIMENSION_PREFIX` | 128 条分块与维度上界前缀 |
| `rust/index/src/sparse/types.rs` | `encode_u32` / `TopKHeap` | 维度编码与 top-k 阈值 |
| `rust/index/src/sparse/reader.rs` | `SparseReader` / `wand` | 查询侧枢轴选择与块跳过 |

## 参考

- [Chroma 官方仓库](https://github.com/chroma-core/chroma)：`rust/index/src/sparse/{writer,reader,types}.rs` 与 `rust/segment/src/blockfile_metadata.rs` 是本页符号出处。
- [WAND: Efficient query evaluation using a two-level retrieval process](https://dl.acm.org/doi/10.1145/956863.956972)：维度上界累加找枢轴的算法来源，对应本页 `dimension_upper_bound` 与 pivot 选择。
- [Block-Max WAND: Faster top-k document retrieval](https://dl.acm.org/doi/10.1145/2009916.2009962)：块级上界跳过整段文档的思路来源，对应本页 `block_upper_bound` 与块边界。

## 与主核 / AI 的关系

主核若要支持稀疏向量检索，这一页最值得借鉴的是**上界与值分文件存储**：把 `(块结束, 块最大值)` 单独放在小文件里，WAND 枢轴选择只读它，真正打分时才读大的 offset-value 文件。这种"上界索引与数据分离"的模式与 B+ 树的内部节点/叶子节点分工同构，但 Chroma 把它做成了可独立 fork 的 blockfile，粒度更粗、实现更简单。

对 AI 应用而言，BM25 风格的稀疏向量在混合检索里很常见。`block_size=128` 意味着每 128 个文档才有一个块上界，若查询词非常稀有（只命中少数文档），块上界会偏松，跳过的文档少；若查询词很常见，块上界紧，裁剪效果好。给 agent 设计混合检索接口时，应当把"稀疏部分用倒排 + 上界剪枝"与"稠密部分用 HNSW/SPANN"显式分开，并让两边的 top-k 归并发生在同一个阈值上——否则两路召回的分数不可比，融合结果会失真。

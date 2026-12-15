---
project: chroma
feature: arrow-blockfile
title: Arrow Blockfile 列式块存储：一段记录如何按列落盘再按列取回
page_type: feature
schema_version: 2
refs:
  - path: rust/blockstore/src/arrow/blockfile.rs
    symbols: [ArrowBlockfileReader, ArrowUnorderedBlockfileWriter, get_block, get_prefix, get_range, load_blocks_for_keys, count_blocks_for_prefix]
  - path: rust/blockstore/src/arrow/block/types.rs
    symbols: [Block, RecordBatchWrapper, binary_search_by, binary_search_prefix_key, get_prefix, get_range, get_size]
  - path: rust/blockstore/src/arrow/provider.rs
    symbols: [BlockManager, RootManager, Block, max_concurrent_block_loads, format_key, prefetch]
  - path: rust/blockstore/src/arrow/sparse_index.rs
    symbols: [SparseIndexWriter, SparseIndexWriterData, get_target_block_id, get_block_ids_range, set_count]
  - path: rust/blockstore/src/arrow/types.rs
    symbols: [ArrowReadableKey, ArrowReadableValue, ArrowWriteableKey, ArrowWriteableValue]
  - path: rust/blockstore/src/arrow/block/delta/storage.rs
    symbols: [BlockStorage, RecordBatch, into_arrow]
---

# Arrow Blockfile 列式块存储：一段记录如何按列落盘再按列取回

## 先讲个场景

你向 Chroma 写入一批记录，每条记录有前缀（prefix）、键（key）和值（value）；随后查询侧要「把这个前缀下的所有键值扫出来」。如果底层是一张行表，每行把 prefix、key、value 三个字段挨个存，那么扫描时每取一条记录都要把三个字段一起读进缓存——哪怕你只关心 key 这一列，value 那几 KB 的向量或位图也得跟着过一遍总线。更糟的是，当值是可变长的大对象（向量数组、RoaringBitmap、稀疏 posting 列表），一行会横跨多个内存页，扫描一次就要多次随机访存。

Chroma 的段（Segment）底层不是行表，而是 **Arrow 列式 Blockfile**：一个块（`Block`）就是一张 `RecordBatch`，列按 `(prefix, key, value)` 排列，三列各自连续存放，行按 prefix 与 key 排好序。同一个前缀下的 key 在 key 列里是一段连续切片，key 列本身是定长或变长偏移数组，可以整段顺序扫描、向量化比较。读者 `ArrowBlockfileReader` 不读整张行表，而是先通过稀疏索引定位目标块，把块里的 key 列二分或顺序扫一遍，最后才按命中位置去 value 列取值。缓存也不止一层：每个读者自己有一张 `loaded_blocks` 表保存已经取过的块，下面还有 `BlockManager` 的持久化块缓存，再往下才是对象存储里的 Arrow IPC 文件。

这一页讲清楚三件事：一个块在内存和对象存储上到底长什么样；`ArrowBlockfileReader` 的按列取数路径如何从内存缓存一级级下沉到对象存储；以及为什么「列扫描」比逐行读取同样的字节少做很多工作。读完之后你会明白，这里的「列式」不是存储格式的噱头，而是块内二分、前缀扫描、预取三条路径共同依赖的物理前提。

<figure class="wiki-viz" data-viz="chroma-abf-cache" data-kind="cache-hierarchy" data-title="Arrow 块从读者本地缓存到对象存储的四级下沉路径"></figure>

## 一句话职责

`ArrowBlockfileReader` 持有 `BlockManager` 与 `RootReader`，把「按 prefix/key 取值、按前缀扫描、按范围流式读」统一成一次稀疏索引定位加一次块读取：块以 Arrow `RecordBatch` 形式按列存储，同一个前缀的 key 连续排列，读取时先定位块、再在 key 列二分，只在命中位置解码 value，块级缓存未命中则经 `BlockManager` 从对象存储拉取并写入持久化缓存。

## 机制是什么

Chroma 的段层要同时服务三种形态的查询：按元数据 key 点查、按前缀批量取、按 key 范围流式扫描。它们对存储的诉求并不一样——点查要能快速定位单行，批量取要能顺序扫过一段连续数据，范围扫描要能在两层（块间与块内）都做收窄。列式 Blockfile 用「块间稀疏索引 + 块内有序三列」同时满足这三者：稀疏索引把搜索键映射到候选块，块内 prefix/key 两列有序让二分与范围定位变得便宜，value 列与键列物理分离让比较阶段完全不用解码大对象。理解这一点，才能看懂下面每个方法为什么先看索引、再看列、最后才碰值。

### 一个块就是一张三列 RecordBatch

`Block` 结构体只有一个数据字段和一个 `Uuid`：`pub data: RecordBatchWrapper`、`pub id: Uuid`。注释写得很直白——数据存在 Arrow record batch 里，列模式是 `(prefix, key, value)`，并且「按 prefix 与 key 排序存放以便高效查找」。所以块不是「行的集合」，而是「三列对齐的数组集合」：第 0 列是 `StringArray` 类型的 prefix，第 1 列是 key（实现 `ArrowReadableKey` 的具体类型，如 `u32`、`f32`、`bool`、`&str`），第 2 列是 value（实现 `ArrowReadableValue`，可以是 `RoaringBitmap`、向量数组等）。

列式布局带来两个直接后果。第一，定位 key 时只需要碰 prefix 列与 key 列，value 列完全不参与比较——对大 value 类型这意味着比较阶段几乎不读 value 的字节。第二，同一前缀的 key 在 key 列里连续，范围扫描可以用「找到 prefix 起点下标 → 顺序截取一段 → 对 key 列做 `get_range`」完成，而不需要逐行判断前缀是否相等。`Block::get_size` 把所有列（含子数组、null 位图）的 buffer 长度按 64 字节向上对齐后求和，这个数字既用于块分裂阈值，也作为缓存权重。

### `ArrowBlockfileReader` 的三个状态字段

读者结构体只有四个字段：`block_manager: BlockManager`、`root: RootReader`、`loaded_blocks: Arc<RwLock<HashMap<Uuid, Box<Block>>>>`、`marker: PhantomData<(K, V, &'me ())>`。其中 `loaded_blocks` 是**读者自己的块表**——它和 `BlockManager` 的持久化缓存是两层：持久化缓存跨读者、跨查询存在，读者本地表只服务当前 reader 的生命周期。

`get_block` 的路径是：先查 `loaded_blocks` 的读锁；没有就调 `block_manager.get(prefix_path, block_id, priority)` 取块，拿到后加写锁插入本地表。这里有一段值得注意的 `unsafe`：插入后返回 `&Block` 引用时用 `transmute` 延长生命周期，注释用七条不变量保证安全——只插入 `Box<Block>`、永不移除、永不改写、不与其它线程共享引用（读者单线程）、HashMap 与引用同生共死。这是一条用约定换性能的边界：读者对块的引用可以跨 await 使用而不持锁，代价是需要人工维护这七条不变量。

### 稀疏索引：先定位块，再定位行

`RootReader` 内部持有 `SparseIndexWriter`（读写共用同一结构），它的 `data` 包含一个 `BTreeMap<SparseIndexDelimiter, Uuid>` 的 `forward` 映射、反查用的 `reverse`、以及 `counts`。`forward` 的键是 `Start` 或 `Key(CompositeKey)`，值就是块 ID；`get_target_block_id(&CompositeKey)` 在这个有序映射里找到「start key 小于等于搜索键的最大那个块」，也就是搜索键应该落在哪个块。

所以一次 `get(prefix, key)` 实际是两步：先用 `CompositeKey::new(prefix, key)` 组出复合键，调 `get_target_block_id` 定位块；再从该块里 `block.get(prefix, key)`。后者内部是 `binary_search_by`——在 prefix 列和 key 列上做二分，比较器先比 prefix 再比 key。这就是「按列扫描」的第一层含义：**二分只触及键列，不解码值列**。`binary_search_by` 特意不在 `Equal` 时提前退出，让循环次数只取决于数组长度，换取 CPU 分支预测的稳定性。

### 按前缀取数：一次定位多个块，再并行加载

查询某个前缀下的全部键值时，`get_prefix` 不逐条调 `get`。它先调 `sparse_index.get_block_ids_range(prefix..=prefix, ..)` 拿到所有可能包含该前缀的块 ID 列表，然后对每个块并发执行 `get_block`，在 async 上下文里直接调 `block.get_prefix::<K, V>(prefix)` 把该前缀的切片取出来，最后把各块结果 `flatten` 成一个迭代器。并发度由 `block_manager.max_concurrent_block_loads()` 限制，避免一次前缀扫描把几十个 S3 流同时打满。

`Block::get_prefix` 内部用 `find_smallest_index_of_prefix` 与 `find_smallest_index_of_next_prefix` 在 prefix 列上二分出该前缀的起止下标，再对 key 列与 value 列的这一段做 `get_range`。范围查询 `get_range(prefix_range, key_range)` 更复杂：它遍历 prefix 列中落在范围内的每个前缀段，对每段在 key 列上二分出 key 的起止下标，把若干 `(start, end)` 下标区间收集起来，最后统一 `flatten`——整个过程同样只在命中区间才解码 value。

### 预取：把块提前写进磁盘缓存

`ArrowBlockfileReader` 还提供批量预取入口 `load_blocks_for_keys` 与 `load_blocks_for_prefixes`：前者把一批 `(prefix, key)` 转成复合键后调 `get_all_target_block_ids` 得到块列表，后者直接取前缀覆盖的块 ID；两者都汇入 `load_blocks`，它筛掉本地已有的块，用 `buffer_unordered(max_concurrent_block_loads)` 并发拉取。更上层的 `ArrowBlockfileProvider::prefetch` 走的是另一条：先 `root_manager.should_prefetch(id)` 做 8 小时 TTL 去重，再从存储读 root 拿到全部块 ID，调 `block_manager.prefetch` 只写磁盘缓存、不污染内存缓存——这是为「马上要用的大批量块」准备的路径，比如量化 SPANN 分裂时一次要取 500 多个块。

<figure class="wiki-viz" data-viz="chroma-abf-sequence" data-kind="sequence-diagram" data-title="一次按前缀取数在 Reader、SparseIndex、BlockManager 与对象存储之间的往返"></figure>

## 数据结构长什么样

### Block 的列布局与二分不变量

`Block` 的 `data: RecordBatchWrapper` 是对 Arrow `RecordBatch` 的封装。三列的意义与访问方式：

| 列 | Arrow 类型 | 作用 | 谁读它 |
|---|---|---|---|
| 0 `prefix` | `StringArray` | 命名空间，同前缀的行连续 | `binary_search_by`、`get_prefix` 的起止定位 |
| 1 `key` | 由 `ArrowReadableKey` 决定的具体数组 | 块内排序键，同前缀内按 key 升序 | `binary_search_by`、`get_range` 的 key 边界定位 |
| 2 `value` | 由 `ArrowReadableValue` 决定的数组 | 真正的数据（位图、向量、字符串等） | 只在命中行上由 `V::get` 解码 |

块有序是硬不变量：`binary_search_by` 的注释明确写着「如果切片没排序，或比较器与底层排序顺序不一致，返回结果未定义」。有序性由写入侧保证——无序 writer 用 `UnorderedBlockDelta` 在内存里维护排序，提交时 `finish` 成有序 `RecordBatch`；有序 writer 则靠 `remaining_block_stack` 把写入按 key 顺序引导到对应块。

### ArrowReadableKey / ArrowReadableValue 抽象

`ArrowReadableKey<'referred_data>` 要求 `Key + PartialOrd`，提供 `get(array, index)`、`get_range(array, offset, length)` 与 `add_to_delta`。`ArrowReadableValue` 提供 `get`、`get_range`、`add_to_delta`，以及可选的 `get_raw_bytes`——类型若不支持裸字节访问就继承默认 `None`。写入侧对应 `ArrowWriteableKey` / `ArrowWriteableValue`：后者关联一个 `SizeTracker`（多是 `SingleColumnSizeTracker`，位图等例外有自己的 tracker），用来在 delta 阶段估算序列化后的字节数，决定何时分裂块。

这套抽象把「列怎么存」与「块怎么管」解耦：`Block`、`SparseIndex`、`BlockManager` 都不关心具体的 key/value 类型，只在泛型处调用 trait 方法。换一种 value 类型（比如从 ` RoaringBitmap` 换成 ` SparsePostingList`）只需要实现 trait，不用改块管理逻辑。

### SparseIndexWriter 的三张映射

`SparseIndexWriterData` 维护 `forward: BTreeMap<SparseIndexDelimiter, Uuid>`、`reverse: HashMap<Uuid, SparseIndexDelimiter>`、`counts: BTreeMap<SparseIndexDelimiter, u32>`。构造时插入 `Start → initial_block_id`；块分裂时 `add_block(split_key, new_block_id)` 在 `Key(split_key)` 处插入新块，`replace_block` 原子替换块 ID，`set_count` 只在 commit 时批量回填（注释强调「不打算增量更新」）。

三个操作各有边界：`remove_block` 在只剩一个块时拒绝删除（要留一个 dummy 块，否则段 open 逻辑会因为「部分索引已初始化」而崩）；`apply_updates` 在一次锁内批量完成替换与新增，先替换旧块再插入新块，注释说明这能防止悬空引用；`get_target_block_id` 是读路径的核心，返回「start key 小于等于目标的最大块」。

### BlockManager 与 RootManager 的分工

`BlockManager` 持有 `block_cache: Arc<dyn PersistentCache<Uuid, Block>>`、`storage: Arc<Storage>`、`default_max_block_size_bytes`、指标与并发上限。`get` 先查缓存，未命中走 `get_inner`：`storage.fetch` 拉字节，`Block::from_bytes_owned` 反序列化，再 `block_cache.insert` 写回。**块按 UUID 编址**，存储键由 `format_key` 生成——老集合 `prefix_path` 为空时用 `block/{id}`，否则 `{prefix_path}/block/{id}`。

`RootManager` 只管 root（稀疏索引）：`get` 先查自己的 `root_cache`，未命中则从 `{prefix_path}/root/{id}` 拉字节并 `RootReader::from_bytes::<K>` 反序列化。`get_all_block_ids` 不构造具体 key 类型的 root，直接从字节里抽全部块 ID——注释说明这是为了在不知道 key 类型时也能预取。`should_prefetch` 用 `prefetched_roots` 哈希表做 8 小时 TTL 去重，避免反复预取同一 blockfile。

### 为什么「列扫描」比逐行读取省

把一次前缀扫描拆开看：逐行读要取 N 行 × (prefix + key + value) 的字节，每行可能触发一次解码与一次缓存行加载；列式读只顺序扫 prefix 列与 key 列（两者都紧凑排列），在 key 列上用二分或定长比较定位，只有最终命中的 M 行才解码 value。当 value 是大对象（向量 768 维 ≈ 3 KB、位图几百字节）且 M ≪ N 时，省下的是 (N − M) × value 大小的解码与访存。再加上块级缓存：同前缀的 key 往往落在少数几个块，prefetch 把这些块提前放进磁盘缓存，查询时连 S3 往返都省了。

<figure class="wiki-viz" data-viz="chroma-abf-space" data-kind="space-scale" data-title="不同记录规模下列扫描实际触及的字节与逐行读取的对比"></figure>

## 怎么实现的

### 构造与字段装配

`ArrowBlockfileReader::new(block_manager, root)` 把两个管理器存下来，`loaded_blocks` 初始化为空 `HashMap`，`marker` 用 `PhantomData` 占位以绑定 `K`、`V` 与引用生命周期。读者不可直接由外部构造——`new` 是 `pub(super)`，实际由 `ArrowBlockfileProvider::read` 调用：provider 先用 `root_manager.get::<K>(id, prefix_path, max_block_size)` 取 root，成功后包成 `BlockfileReader::ArrowBlockfileReader(ArrowBlockfileReader::new(...))`。这保证 reader 一定持有一个有效 root。

### get：稀疏索引定位 + 块内二分

`get` 是主体路径：`CompositeKey::new(prefix.to_string(), key.clone())` → `sparse_index.get_target_block_id(&search_key)` → `get_block(target_block_id, P0)` → `block.get(prefix, key.clone())`。优先级固定是 `StorageRequestPriority::P0`（交互查询的最高优先级）。块取不到时记录一条 error 日志并返回 `Ok(None)`——注意这是「大概率索引指向了不存在的块」的降级，而不是抛错；调用方拿到 `None` 后按「键不存在」处理。

### get_prefix：先取块 ID，再并发抽前缀

`get_prefix` 先用 `get_block_ids_range(prefix..=prefix, ..)` 拿到覆盖该前缀的块 ID。若为空直接返回空迭代器。否则为每个块建一个 async 任务：取块成功后在 async 上下文里立刻 `block.get_prefix::<K, V>(prefix)`——注释说明这是「趁还在 async 上下文就把前缀数据抽出来」，因为 `get_prefix` 返回的是借用块内数组的迭代器，必须在块引用还活着时构造。全部任务用 `buffered(max_concurrent_block_loads)` 并发收集，错误统一转成 `ArrowBlockfileError::BlockNotFound` 或 `BlockFetchError`。

### get_range 与流式版本

`get_range` 与 `get_range_stream` 是范围查询的两种形态。前者一次性把覆盖范围的块全部加载成 `Vec<&Block>`（同样受并发上限约束），返回 `flat_map(block.get_range(...))` 的迭代器；后者用 `futures::stream::iter` + `try_filter_map` 逐块加载、逐块展开，适合结果集很大、不能一次装进内存的场景。两者都先问稀疏索引 `get_block_ids_range(prefix_range, key_range)`，把「哪些块可能包含这个范围」的问题交给索引层。

### contains、count、rank 三条旁路

`contains` 走与 `get` 相同的块定位与块内二分，但只判 `block.get` 是否为 `Some`；块取不到时直接返回 `Ok(false)`。`count` 有两条路：root 版本 ≥ `V1_1` 时直接把稀疏索引 `forward` 里各块的 `count` 求和，O(块数) 且不读块；老版本则预加载全部块后逐块 `len()` 累加。`rank` 用来回答「这个 key 前面有多少个元素」：先定位目标块，把前面的块 ID 取出来，新版本同样用 `counts` 求和、老版本逐块 `len()`，最后在目标块里调 `binary_search_prefix_key` 拿到块内插入位置，两者相加。这三处体现了同一设计原则：**能用稀疏索引元数据回答的，就不去读块本体**。

### load_blocks：去重、限流、并发拉取

`load_blocks` 先按 `loaded_blocks` 过滤掉已在本地的块，空列表直接返回；否则用 `stream::iter(...).map(get_block).buffer_unordered(max_concurrent_block_loads).for_each(...)` 并发拉取并丢弃结果——拉取本身会把块插入 `loaded_blocks`，所以后续 `get_block` 就是纯查表。注释解释了限流原因：量化 SPANN 分裂时一次可能发 500 多个块请求，不限流会把单线程 runtime 打满。`load_blocks_for_keys` 与 `load_blocks_for_prefixes` 只是把输入转成块 ID 列表后调它。

### 块缓存的两层结构与 unsafe 生命周期

`get_block` 里「先读锁查、未命中再取、写锁插入」是典型的双重检查：两个并发读者可能同时发现块不在本地，都去 `BlockManager` 取；插入时第二个读者会发现块已在表里，于是返回已有 `Box<Block>` 的引用，而不是替换——替换会让第一个读者手里的引用悬空。代码用七条注释不变量论证 `transmute` 延长生命周期的安全性：`Box<Block>` 只插不删、插后不改、不与其它线程共享、HashMap 与引用同生命周期。这是整页里最需要小心维护的边界：任何给 `loaded_blocks` 加「移除」操作的代码都会让这些引用失效。

### 按列取数的端到端路径

把上面几段拼起来：上层调 `reader.get_prefix("meta", ..)` → 稀疏索引 `get_block_ids_range` 给出块 ID → `get_block` 查本地表未命中 → `BlockManager.get` 查持久化缓存未命中 → `storage.fetch` 从 S3 拉字节 → `Block::from_bytes_owned` 反序列化成 `RecordBatch` → 写回持久化缓存与本地表 → `block.get_prefix` 在 prefix 列二分出起止、在 key 列 `get_range`、在 value 列按命中下标解码。这条链上，比较阶段只碰前两列，网络往返只发生在缓存未命中时，且块按 UUID 整块传输——一次拉取服务后续所有针对该块的查询。

## 一次操作里数据怎么变

设一个 blockfile 当前只有一个块 B0，稀疏索引 `forward = { Start → B0 }`，`count(B0) = 4`，B0 的 `(prefix, key, value)` 三列依次为 `(a,1,v1) (a,3,v3) (b,2,v2) (b,5,v5)`。现在依次发生三件事：查询 `get("a", 3)`、按前缀扫描 `get_prefix("b")`、`count()`。

| 步 | 动作 | 稀疏索引 | 本地块表 | 实际读取的列 |
|---|---|---|---|---|
| 0 | reader 构造 | `Start→B0`，count=4 | 空 | 无 |
| 1 | `get("a",3)` 定位块 | 不变 | 插入 B0（缓存未命中则先从 S3 拉） | prefix 列 + key 列二分，命中后读 value 列 1 格 |
| 2 | `get_prefix("b")` | `get_block_ids_range("b"..="b",..)` → B0 | 已有 B0，纯查表 | prefix 列二分出 b 段，key 列读整段 [2,5]，value 列读 2 格 |
| 3 | `count()`（版本 ≥ V1_1） | 读 `counts` 求和 → 4 | 不变 | 无（只读索引元数据） |

第 1 步是关键：复合键 `(a,3)` 在稀疏索引里映射到 B0（因为只有一个块且 start 是 `Start`），块内 `binary_search_by` 先比 prefix 列再比 key 列，命中下标 1，最后 `V::get` 只解码 value 列第 1 格——value 列另外三格一个字节都没碰。第 2 步的前缀扫描同样只触碰 b 段的 key 与 value，a 段完全跳过。

这里还藏着一个容易被忽略的不变式：稀疏索引的 `counts` 只在 commit 时批量回填，写入过程中的 delta 不会更新它。所以如果此刻有另一个 writer 正在往 B0 追加新行，读者看到的 `count()` 仍是 4，直到那次写入 commit 并刷新 count 为止。这是「读已提交快照」而非「读最新写入」的语义——对正在 compaction 的段来说，这正是想要的行为：查询看到的是一致的已封段版本，不会被半写状态干扰。反过来，需要读到刚写入数据的场景必须走 writer 的 `get_owned` 读自己的 delta，而不能依赖 reader 的稀疏索引计数。

### 块未命中时多走的那一跳

若第 1 步时 `block_cache` 与本地表都没有 B0，`get_block` 会走 `BlockManager.get_inner`：先 `format_key(prefix_path, B0.id)` 拼出存储键，再 `storage.fetch` 拉取；拉取回调里 `Block::from_bytes_owned` 把 Arrow IPC 字节还原成 `RecordBatch`，`block_cache.insert` 同时写内存与磁盘缓存。这一跳的代价是网络往返加反序列化，之后同 blockfile 的所有查询都从缓存走。`prefetch` 路径的区别只在最后一步——它调 `insert_to_disk` 只写磁盘，不占内存缓存配额。

### 范围扫描时索引如何收窄块集

若 B0 因写入增长分裂成 B1(start)、B2(key=3)、B3(key=6)，稀疏索引变成 `{Start→B1, Key(3)→B2, Key(6)→B3}`。查询 `get_range("a"..="b", 4..=7)` 时，`get_block_ids_range` 根据 prefix 范围与 key 范围先剔除不可能覆盖的块：B1 的 key 上限是 3，B2 覆盖 [3,6)，B3 从 6 起，所以只有 B2、B3 会被加载。块内再用 `binary_search_prefix_key` 对每段前缀二分出 key 的起止下标。两级过滤叠加，让一次范围查询不必读整个 blockfile。

## 关键取舍

**列式 vs 行式。** 列式让按列扫描与二分只触及必要列，代价是写入时要维护多列的对齐与排序（delta 阶段用 size tracker 估算、commit 时 `finish` 成 RecordBatch），且单行点查要分别访问三列的不同位置。Chroma 的查询形态以「按前缀/范围批量取」为主，列式收益远大于点查损失。

**本地块表 vs 直接用持久化缓存。** 读者自己维护 `loaded_blocks` 换来跨 await 的稳定引用与零锁读取，代价是那七条 unsafe 不变量——一旦有人给表加移除逻辑，整条引用链就会悬空。这是典型的「把正确性寄托在维护纪律上」。

**索引元数据计数 vs 读块计数。** `count`/`rank` 在 V1_1+ 直接读稀疏索引的 `counts`，把 O(块大小) 的操作降到 O(块数)；代价是 `counts` 只能在 commit 时批量回填，写入过程中不可见——正在写的 reader 看不到尚未提交的新条目，这是可接受的语义。

**整块拉取 vs 按列拉取。** 对象存储上块以整块 Arrow IPC 文件存放，`storage.fetch` 一次拉全块而不是按列拉。这牺牲了网络字节数（ value 列跟着 key 列一起过网络），换取一次往返服务后续所有查询，且反序列化后列式优势仍在。配合 prefetch 的磁盘缓存，冷启动成本被进一步摊薄。

## 边界与常见误解

**误解一：以为 `Block` 里存的是「行的数组」。** 它是一张 Arrow `RecordBatch`，三列 `(prefix, key, value)` 各自连续，行按 prefix/key 排序。`binary_search_by` 的注释明确说未排序时结果未定义——有序性是写入侧用 delta 维护的硬不变量。

**误解二：以为 `get_block` 里的 `unsafe transmute` 是随手写的。** 它依赖七条不变量：只插 `Box<Block>`、永不移除、永不改写、不跨线程共享引用、HashMap 与引用同生共死、块从缓存取出后不再变化。任何给 `loaded_blocks` 加删除操作的代码都会让所有已返回的 `&Block` 悬空。

**误解三：以为 `count()` 每次都要读块。** 版本 ≥ `V1_1` 时直接把稀疏索引 `counts` 求和，完全不加载块；只有老版本才逐块 `len()`。这意味着刚写入但未 commit 的条目不会反映在 `count` 里。

**误解四：以为前缀扫描会逐条调 `get`。** `get_prefix` 一次性问索引要覆盖该前缀的所有块 ID，并发加载后在 async 上下文里直接抽前缀切片，最后 `flatten`。逐条 `get` 会重复定位块并串行二分，是这条路径刻意避免的。

**误解五：以为 `prefetch` 和普通读取走同一条缓存。** `ArrowBlockfileProvider::prefetch` 用 `should_prefetch` 做 8 小时 TTL 去重，再让 `BlockManager.prefetch` 只写磁盘缓存（`insert_to_disk`），不占内存缓存；普通读取走 `insert` 同时写内存与磁盘。前者是「提前备料」，后者是「马上要用」。

**误解六：以为 `get` 取不到块会抛异常。** 它记录 error 日志后返回 `Ok(None)`，调用方按「键不存在」处理。真正抛错的是 `get_range`/`get_prefix` 里的块缺失——那里转成 `ArrowBlockfileError::BlockNotFound`。同一个「块不在」在不同 API 里语义不同。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/blockstore/src/arrow/blockfile.rs` | `ArrowBlockfileReader` | 读者主体：持有 block_manager/root/loaded_blocks，提供 get/前缀/范围/计数/rank |
| `rust/blockstore/src/arrow/blockfile.rs` | `get_block` | 本地表查块、未命中经 BlockManager 拉取、unsafe 延长引用生命周期 |
| `rust/blockstore/src/arrow/blockfile.rs` | `load_blocks` | 去重 + `buffer_unordered` 限流并发预取 |
| `rust/blockstore/src/arrow/block/types.rs` | `Block` | 三列 RecordBatch 的物理布局与有序不变量 |
| `rust/blockstore/src/arrow/block/types.rs` | `binary_search_by` | 块内二分：先比 prefix 列再比 key 列，不提前退出保证分支可预测 |
| `rust/blockstore/src/arrow/block/types.rs` | `get_size` | 各列 buffer 按 64 字节对齐求和，用于分裂阈值与缓存权重 |
| `rust/blockstore/src/arrow/provider.rs` | `BlockManager` | 块级缓存、对象存储拉取、`format_key` 编址、并发上限 |
| `rust/blockstore/src/arrow/provider.rs` | `RootManager` | root 稀疏索引缓存与 `should_prefetch` 的 8 小时 TTL |
| `rust/blockstore/src/arrow/sparse_index.rs` | `SparseIndexWriter` | forward/reverse/counts 三张映射与 `get_target_block_id` |
| `rust/blockstore/src/arrow/types.rs` | `ArrowReadableKey` | 键列从 Arrow 数组还原与范围读取的 trait |
| `rust/blockstore/src/arrow/block/delta/storage.rs` | `BlockStorage` | delta 阶段按列累积，提交时 `into_arrow` 成 RecordBatch |

## 参考

- [Chroma 官方仓库](https://github.com/chroma-core/chroma)：`rust/blockstore` 的 Arrow blockfile 实现，本页全部符号的出处。
- [Apache Arrow 文档：RecordBatch 与列式内存布局](https://arrow.apache.org/docs/python/data.html)：理解三列连续存放与向量化扫描的基础。
- [Chroma Blockstore 设计说明](https://github.com/chroma-core/chroma/tree/main/rust/blockstore)：块、稀疏索引、provider 三层结构的源码入口。

## 与主核 / AI 的关系

主核的存储层同样可以按列组织，但把「列存 + 缓存 + 预取」做成了显式分层；对照这一页，五条工程启示：

1. **列式布局是查询形态的函数。** 查询以按前缀/范围批量取为主，就把 key 列做成连续且有序，让二分与顺序扫描只触及必要列。给 agent 设计存储时，先问「读多列还是读单列」，再决定行存还是列存。

2. **unsafe 需要写清不变量。** `get_block` 用七条注释论证 `transmute` 的安全边界；给 agent 生成这类代码时，不变量必须写在代码旁边，否则后续维护者加一个 `remove` 就会静默制造悬空引用。

3. **能用元数据回答的查询，别读数据。** `count`、`rank` 优先读稀疏索引 `counts`，把 O(块大小) 降成 O(块数)。这是「索引即答案」的思路，值得在聚合类接口里系统性应用。

4. **缓存分层要明确职责。** 读者本地块表服务单查询的稳定引用，持久化缓存跨查询复用，prefetch 只写磁盘避免污染内存——三层各有明确的写入策略。混成一层会让预取数据挤掉热数据。

5. **整块拉取是网络与计算的折中。** 对象存储按块传输多读了 value 列，但一次往返服务后续所有查询，且列式优势在计算侧保留。分布式设计里，「少往返」往往比「少字节」更重要。

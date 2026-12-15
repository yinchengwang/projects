---
project: milvus
feature: text-column-cache
title: TextColumnCache：按路径缓存 LOB reader 的文本列读取
page_type: feature
schema_version: 2
refs:
  - path: internal/core/src/segcore/TextColumnCache.h
    symbols: [TextColumnCache, TextColumnCacheConfig, CachedTextLobReader, GetOrCreateReader, ReadBatch, ReadBatchInto, Clear, reader_cache_, file_cache_hits_, file_cache_misses_, GetGlobalTextColumnCache, TextLobReaderFactory]
  - path: internal/core/src/segcore/TextColumnCache.cpp
    symbols: [ReadLobBatch, DefaultTextLobReaderFactory, IsInlineData, DecodeInlineText, SemiInlineGet, CreateLobColumnReader]
  - path: internal/core/src/segcore/TextColumnCacheReadTest.cpp
    symbols: [RepeatedLobReadsReuseReadersButReadDataAgain, InlineTextNeedsNoFileReads]
  - path: internal/core/src/index/scalar/text/TextIndexReader.cpp
    symbols: [PhraseMatchQuery]
---

# TextColumnCache：按路径缓存 LOB reader 的文本列读取

## 先讲个场景

一张集合里存着大量文本字段。长文本不会整条塞进列缓冲，而是先写进 LOB 溢写区，列里只留一个编码引用；查询要把文本还原出来，就得按引用去 LOB 文件里读。问题在于：同一段、同一个字段的文本引用往往分布在同一个 LOB 目录里，而每次查询都重新打开这个目录的文件 reader、重建索引、再读数据，代价很高。`TextColumnCache` 就是为这件事准备的：它按 `lob_base_path` 缓存已经打开的 `LobColumnReader`，重复查询命中缓存直接复用 reader。

这里要先纠正一个常见误解：这个缓存**不缓存词项，也不缓存查询结果**。它缓存的是"文件 reader"这一种对象。短语匹配由另一条路径上的 `TextIndexReader::PhraseMatchQuery` 调 Tantivy 引擎完成；`TextColumnCache` 负责的是把文本值从 LOB 引用解回原文。测试 `RepeatedLobReadsReuseReadersButReadDataAgain` 说得很直白：第二次、第三次读同样的引用，文件 open 次数为 0，但 LOB 数据仍被重新读取——"current LOB path caches readers, not previously read payload"。本页按这个事实展开，不按"词项缓存"的想象展开。

## 一句话职责

`TextColumnCache` 用一把 `reader_cache_`（LRU，容量来自 `max_file_readers`）把 `lob_base_path` 映射到 `CachedTextLobReader`，`ReadBatch`/`ReadBatchInto` 先分流内联文本、再把待读引用交给缓存的 reader 批量异步读取，重复访问省掉文件打开开销。

## 机制是什么

### 缓存的键与值

键是 `lob_base_path`，典型形态是 `{partition}/lobs/{field_id}`——一个分区里某个文本字段的 LOB 根目录。值是 `CachedTextLobReader`，里面只有一个 `std::shared_ptr<LobColumnReader>`。之所以包一层 holder，是为了让工厂注入与并发读取解耦：缓存持有 reader 的共享所有权，多个查询可以同时拿同一个 reader 消费。类本身不可拷贝、不可移动，全局只有一个 `GetGlobalTextColumnCache()` 单例（用 `std::call_once` 构造）。

### 读路径的两段分流

`ReadBatch` 对每个 `EncodedRef` 先看是否空引用（`data == nullptr || size == 0`），结果置空字符串；再用 `IsInlineData` 判断是否内联数据，是的话 `DecodeInlineText` 直接解出，**完全不碰文件**；剩下的才收进 `pending_refs`，走 `GetOrCreateReader` 拿 reader，再由 `ReadLobBatch` 批量读。测试 `InlineTextNeedsNoFileReads` 用一个根本不存在的路径验证了这条路：内联文本连续读三次，文件 open 次数为 0，也没有任何 range 读取。

### 双重检查的 GetOrCreateReader

`GetOrCreateReader` 先用 `reader_cache_mutex_` 加 `reader_cache_.get` 查缓存，命中就 `file_cache_hits_++` 返回；未命中则 `file_cache_misses_++`，用注入的 `TextLobReaderFactory` 造 reader（默认工厂是 `CreateLobColumnReader`），再加锁做一次 `get`：若期间别的线程已经放进去了就返回那个，否则 `put` 自己的。这是标准的双重检查模式——构造函数注入 `reader_factory_` 正是为了测试时能替换工厂、统计调用次数。

### 批量异步读取的同步收口

`ReadLobBatch` 调 `cached_reader->reader->ReadBatchAsync(refs)` 得到 future，再用 `cachinglayer::SemiInlineGet` 同步收口：能在当前调用栈内联完成就不切线程，未完成时挂起等待。它对 `std::bad_alloc`、`folly::OperationCancelled`、`folly::FutureCancellation`、`folly::FutureException` 等分别映射成 `SegcoreError` 错误码，保留类型化错误。`ReadBatchInto` 是零拷贝版本，直接把结果写进 protobuf 的 `RepeatedPtrField<std::string>* dst`，省掉一次 vector 拷贝。

### 与短语查询的分工

`TextIndexReader::PhraseMatchQuery` 先在 Tantivy 倒排索引上按短语与 slop 算出候选位图 `TargetBitmap`——这一步产出的是"哪些行命中"。`TextColumnCache` 在另一条路径上把命中行的文本值还原出来。用户读到的"短语查询走缓存"实际上是两段：索引给候选行，缓存给候选行的文本值。把两者混成一个缓存，会既读不懂源码也写不对图。

<figure class="wiki-viz" data-viz="milvus-textcache-reader-state" data-kind="collection-state" data-title="文本缓存当前持有的 LOB reader 集合：热路径常驻、冷路径被 LRU 淘汰"></figure>

## 数据结构长什么样

### TextColumnCacheConfig 与 LRU 容量

配置只有一个字段：`max_file_readers = 64`，注释写得很清楚是"Maximum number of cached file readers"。构造函数把它传给 `reader_cache_(config.max_file_readers)`。注意这个 64 是 reader 数量而不是字节数，也不是文本条数——它决定最多同时记住多少个 LOB 目录的 reader。超过容量时 LRU 淘汰最久未用的那个，下一次访问该路径就会重新 open。

### CachedTextLobReader 持有共享 reader

`CachedTextLobReader` 只有一个成员 `std::shared_ptr<milvus_storage::lob_column::LobColumnReader> reader`，构造函数接收并 `std::move` 进去。缓存值是 `std::shared_ptr<CachedTextLobReader>`，所以多个调用方可以同时 pin 同一个 holder。holder 本身无锁——线程安全由 reader 自己保证（源码注释："Native LobColumnReader supports concurrent reads and retains in-flight resources"）。

### 两个计数器

`file_cache_hits_` 与 `file_cache_misses_` 都是 `mutable std::atomic<size_t>`，用 `fetch_add(..., std::memory_order_relaxed)` 累加：命中加在第一次 `get` 成功处，未命中加在决定走工厂处。它们是可观测性入口——测试通过替换工厂统计 `factory_calls`，间接验证重复读不再新建 reader；`hits/misses` 则为线上判断缓存是否有效提供数据。

### EncodedRef 三种形态

引用分三类：空引用（`data == nullptr` 或 `size == 0`），结果直接置空；内联引用（`IsInlineData(ref.data)` 为真），`DecodeInlineText` 本地解出；LOB 引用，指向 LOB 文件里的实际载荷，必须经 reader 读。这个三分法是 `ReadBatch` 与 `ReadBatchInto` 共有的骨架，两者只在"结果放哪里"上不同。

### LobColumnConfig 由路径与属性构成

未命中时构造 `LobColumnConfig`：把 `lob_base_path` 与传入的 `properties` 填进去，再交给工厂。测试里还会设置 `field_id`、`inline_threshold`、`max_lob_file_bytes` 等字段，但生产路径主要依赖 base path 与 properties。reader 的内部缓存（footer、索引等）由 LOB 实现自己维护，`TextColumnCache` 不介入。

### 全局单例的生命周期

`GetGlobalTextColumnCache` 用 `static std::unique_ptr<TextColumnCache>` 加 `static std::once_flag`，`std::call_once` 里 `make_unique<TextColumnCache>()`。所有段共享这一个实例，缓存按 `lob_base_path` 天然隔离不同字段与分区。析构时 `~TextColumnCache` 调 `Clear()`，`Clear()` 在锁内 `reader_cache_.clean()` 清空所有 reader。

### 为什么缓存 reader 是个好粒度

把缓存粒度定在 reader 而不是文本值，有一个容易被忽略的好处：LOB reader 内部自己维护 footer、索引与 in-flight 资源（源码注释说 native reader "retains in-flight resources"）。如果每次查询都重新建 reader，这些内部结构也要重建；缓存住 reader 就等于连它的内部预热状态一起复用。反过来，不缓存文本值意味着缓存内存不随查询的数据量增长——一段 128KB 的文本读一万次，缓存占用的内存只与 reader 数量有关。测试刻意用"不可压缩的 128KB 文本"正是为了让这个区别显眼：如果缓存了载荷，第二次读的 range 请求会是 0；实测却是每次都读，所以结论只能写成"复用 reader 而非载荷"。

### 与写入侧 LOB 溢写的闭环

写入侧 `SegmentGrowingImpl::Insert` 对 TEXT 字段调 `GetTextLobSpillover(field_id)` 拿到溢写器，再对每个文本 `WriteAndEncode(text)` 生成 `EncodedRef` 存进 `ConcurrentVector<std::string>`。读取侧 `TextColumnCache` 按同一套 LOB 编码约定解引用。写入把大文本搬到 LOB 文件、列里只留引用；读取把引用解回原文。理解这个闭环，才能明白为什么缓存键是 LOB 路径而不是字段值——它缓存的是"打开那一批 LOB 文件的方式"，而不是内容本身。

<figure class="wiki-viz" data-viz="milvus-textcache-lob-trace" data-kind="trace-path" data-title="一次文本值还原走缓存的轨迹：先分流内联、再按路径取 reader、批量读取"></figure>

## 怎么实现的

### 第一步：入口与空引用短路

`ReadBatch(lob_base_path, fs, properties, encoded_refs)` 开头判空：引用向量为空直接返回空 vector。`ReadBatchInto` 对应地直接 return。接着按引用数预分配 `results` 向量。这一步保证空输入不触发任何 reader 创建，也不产生计数器变化。

### 第二步：逐引用分流

遍历 `encoded_refs`：空引用把 `results[i]` 置空字符串；`IsInlineData(ref.data)` 为真时调 `DecodeInlineText(ref.data, ref.size)` 写回结果；其余记录原下标 `pending_indices` 与引用 `pending_refs`。`ReadBatchInto` 完全对称，只是把写回目标换成 `dst->Mutable(i)`。分流确保了即使一批里只有部分引用落在文件里，也只对那部分付 reader 成本。

### 第三步：GetOrCreateReader 首次查缓存

`pending_refs` 非空才调 `GetOrCreateReader`。第一段临界区里加 `lock_guard<mutex>`，`reader_cache_.get(lob_base_path)` 返回 `std::optional<shared_ptr<CachedTextLobReader>>`；命中则 `file_cache_hits_.fetch_add(1, relaxed)` 并立即返回。所有查缓存的动作都在锁内，避免读写 LRU 结构时的数据竞争。

### 第四步：未命中走工厂建 reader

未命中先 `file_cache_misses_.fetch_add(1, relaxed)`，再构造 `LobColumnConfig`（`lob_base_path`、`properties`），调用 `reader_factory_(std::move(fs), config)`。工厂返回 `arrow::Result<unique_ptr<LobColumnReader>>`，失败时 `ToSegcoreError` 转成 `SegcoreError` 并 `ThrowInfo` 抛出，带路径与错误信息。默认工厂 `DefaultTextLobReaderFactory` 直接转调 `CreateLobColumnReader(std::move(fs), config)`。

### 第五步：双重检查后放入缓存

工厂成功后把 `unique_ptr` 转成 `shared_ptr<CachedTextLobReader>`，再进第二段临界区：又一次 `reader_cache_.get(lob_base_path)`，若已有（说明并发期间别的线程先放好了）就丢弃自己的返回别人的；否则 `reader_cache_.put(lob_base_path, cached_reader)`。返回 holder。这段逻辑让并发首次访问同一个路径只会有一个 reader 存活，其余线程复用它。

### 第六步：ReadLobBatch 批量读取

`ReadLobBatch(cached_reader, pending_refs, lob_base_path)` 调 `reader->ReadBatchAsync(refs)` 再用 `SemiInlineGet` 同步收口；失败则 `ToSegcoreError` + `ThrowInfo`，带上路径。异常分类很细：`std::bad_alloc` → `MemAllocateFailed`，`folly::OperationCancelled`/`FutureCancellation` → `FollyCancel`，`FutureException` → `FollyOtherException`，标准异常保留类型，其他 → `UnexpectedError`。这样调用方可以按错误码区分资源不足、取消与一般故障。

### 第七步：结果回填

`ReadBatch` 按 `pending_indices[i]` 把读回的 `texts[i]` 移到 `results[original_idx]`；`ReadBatchInto` 则写到 `dst->Mutable(pending_indices[i])`。注意回填用的是 `std::move`——文本可能很大，避免拷贝。循环上界同时检查 `pending_indices.size()` 与 `texts.size()`，对 reader 返回 fewer 结果的情况保持安全。

### 第八步：Clear 与并发读

`Clear()` 在 `reader_cache_mutex_` 锁内 `reader_cache_.clean()`，清空所有 reader。`TextColumnCacheTest` 里的两个测试专门验证：同一个缓存上的 reader 支持并发 `ReadBatch`/`ReadBatchInto` 调用；`Clear` 之后再次读同一路径会重新 open 文件。这说明缓存的线程安全边界在"reader 集合的读写"，而不在"reader 内部的读取"——后者由 native reader 自己保证。

### 第九步：两条调用来源

`SegmentGrowingImpl.cpp` 在查询 growing 段文本列时调 `GetGlobalTextColumnCache()` 的 `ReadBatchInto`；`ChunkedSegmentSealedImpl.cpp` 在查 sealed 段文本列时调 `GetGlobalTextColumnCache()` 的 `ReadBatch`。两者都用全局单例，只按 `lob_base_path` 区分。写入侧则相反：`Insert` 用 `GetTextLobSpillover` 的 `WriteAndEncode` 生成引用存进列缓冲。读缓存与写溢写在两条路径上，通过 `EncodedRef` 对接。

### 第十步：把全链路连起来

写入：文本 → `WriteAndEncode` → `EncodedRef` 进列缓冲。读取：`EncodedRef` → 空/内联/LOB 三分流 → LOB 分支按 `lob_base_path` 查 LRU → 命中复用 reader、未命中工厂新建并放入 → `ReadBatchAsync` + `SemiInlineGet` 批量读 → 回填原文。短语查询另走 `TextIndexReader::PhraseMatchQuery` 得候选位图，与本链并行。整页的核心结论只有一句：缓存的是 reader，不是词项，也不是查询结果。

<figure class="wiki-viz" data-viz="milvus-textcache-capacity-curve" data-kind="curve-plot" data-title="reader 缓存容量与重复文本读取的 open 成本权衡：过小频繁重建、过大占内存"></figure>

## 一次操作里数据怎么变

看一个最小实例：同一字段、同一分区的 4 个文本引用连续读三次，缓存容量设为 2 个 reader。

| 步 | 动作 | 缓存状态 | 说明 |
|---|---|---|---|
| 0 | 初始 | 空，`hits=0 misses=0` | 全局单例刚构造 |
| 1 | 第一批 4 引用 | miss +1，open 一次 | 工厂建 reader 放入缓存 |
| 2 | 第二批 4 引用 | hit +1，open 0 次 | 复用 reader，但 LOB 数据重读 |
| 3 | 第三批 4 引用 | hit +1，open 0 次 | 与第二次行为一致 |
| 4 | 换字段路径 | miss +1，put 第二个 reader | 缓存装两个不同路径 |
| 5 | 再换第三个路径 | miss +1，淘汰最久未用 | LRU 容量=2 生效 |

第 2、3 步是全页的关键：open 次数为 0，但数据仍被重新读取。测试用不可压缩的 128KB 文本与 `CountingTextFileSystem` 验证了这一点——"caches readers, not previously read payload"。所以如果你期待"重复查询命中缓存直接出结果"，这里要改成"重复查询命中缓存直接复用 reader，但仍重读 LOB 载荷"。

第 5 步展示了容量权衡：路径数超过 `max_file_readers` 后，LRU 淘汰最久未用的 reader，下一次访问被淘汰的路径会再付一次 open。容量不是越大越好——每个 reader 持有内部结构（`TextIndexRamPayloadBytes` 那类开销在文本索引侧，LOB reader 自己也有 footer/索引），64 个 reader 的总内存要算进去。

第 1 步的双重检查也值得细看：若同一时刻有两个线程都 miss 同一路径，两个都会造 reader，但第二段临界区保证只有一个被 `put`，另一个被丢弃。结果是一次 open 还是两次取决于时序——缓存省的是"后续重复访问"，不严格保证"并发首次只 open 一次"。

把三次读连起来看，还能推出缓存容量的实际意义。假设这批引用来自同一字段、同一分区，路径不变，那么第 1 步之后的 hit/miss 完全由"路径是否被 LRU 淘汰"决定：连续读同路径，第 2、3 步都是 hit；中间插入足够多其他路径的读、把这条路径挤出 64 个 reader 的窗口，下一次读就变成 miss 并重新 open。注意这一切与"文本是否被读过"无关——缓存从不记录文本内容，只记录"这条路经的 reader 还开着"。所以判断缓存是否有效，要看 miss 率与 open 次数，而不是看"查询内容是否重复"。

第 4 步换字段路径时，缓存装进第二个 reader；第 5 步再换第三个路径触发淘汰。这个过程可以用 `file_cache_hits_`/`file_cache_misses_` 观测：稳定工作集下 miss 只在首次出现，容量附近抖动时 miss 会随路径切换次数上升。测试里通过替换 `TextLobReaderFactory` 统计 `factory_calls`，验证的正是"重复读不再新建 reader"——与计数器是同一件事的两种观测方式。

## 关键取舍

**缓存 reader 而不是文本载荷。** 优点是内存占用与文本量解耦：128KB 文本读一万条也不会把缓存撑爆；代价是重复读同一批引用仍要重新读 LOB 数据，省掉的只是文件 open 与 reader 构造。这是与"词项缓存"最本质的区别。

**按路径做键，而不是按引用或查询。** 优点是一个字段的所有引用共享一个 reader，命中率高且键空间小（分区数×文本字段数）；代价是路径切换频繁时每个路径都要一个 reader，`max_file_readers` 成为硬上限。

**双重检查加锁，而不是无锁。** 优点是在并发首次访问时不会重复放入 reader，`hits/misses` 计数也准确；代价是每次查缓存都要抢 `reader_cache_mutex_`，高 QPS 下这把锁是潜在热点。

**工厂注入。** 构造函数接受 `TextLobReaderFactory`，生产走 `CreateLobColumnReader`，测试可替换成计数工厂。优点是错误路径与并发行为可测；代价是多一层间接，读代码时要先确认当前用的是哪个工厂。

## 边界与常见误解

- **误解：TextColumnCache 缓存词项或查询结果。** 它只缓存 `lob_base_path → CachedTextLobReader`；测试明确写着缓存 reader 而非已读载荷。
- **误解：短语查询由 TextColumnCache 完成。** 短语匹配是 `TextIndexReader::PhraseMatchQuery` 调 Tantivy 引擎算候选位图；缓存负责还原文本值，两者分工不同。
- **误解：重复读同一引用不会再读 LOB 数据。** 只会省掉文件 open 与 reader 构造，数据仍会被 `ReadBatchAsync` 重新读取。
- **误解：内联文本也要打开 LOB 文件。** `IsInlineData` 为真时 `DecodeInlineText` 本地解出，`InlineTextNeedsNoFileReads` 测试用不存在的路径验证了 open=0。
- **误解：max_file_readers 限制文本条数。** 它限制 reader 数量（默认 64），与文本条数、字节数无关。
- **误解：Clear 之后 reader 还能复用。** `Clear()` 调 `reader_cache_.clean()` 清空全部；测试验证 Clear 后重新读会再次 open 文件。
- **误解：缓存的键是 field_id。** 键是完整的 `lob_base_path`（典型 `{partition}/lobs/{field_id}`），分区也参与区分。
- **误解：所有文本字段共享同一个 reader。** 全局单例是共享的，但 reader 按路径隔离；不同分区或字段各有自己的 reader。
- **误解：缓存命中就完全没有文件 I/O。** 命中只省掉 open 与 reader 构造，`ReadBatchAsync` 仍会重新读取 LOB 载荷；只有内联文本那条分流才真正零文件读取。
- **误解：ReadBatch 与 ReadBatchInto 是两套缓存。** 两者共用同一个 `GetOrCreateReader` 与 `ReadLobBatch`，只在结果落点不同：一个返回 vector，一个写进 protobuf 字段。
- **误解：构造缓存时会立刻打开 LOB 文件。** reader 是首次有非内联引用需要读时才由工厂创建，空引用与内联引用都不会触发创建。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/core/src/segcore/TextColumnCache.h` | `TextColumnCache` / `reader_cache_` / `max_file_readers` | LRU reader 缓存的结构与容量 |
| `internal/core/src/segcore/TextColumnCache.cpp` | `GetOrCreateReader` | 双重检查查缓存、工厂建 reader、put |
| `internal/core/src/segcore/TextColumnCache.cpp` | `ReadBatch` / `ReadBatchInto` / `ReadLobBatch` | 三分流、批量异步读与结果回填 |
| `internal/core/src/segcore/TextColumnCache.cpp` | `GetGlobalTextColumnCache` / `Clear` | 全局单例与清空 |
| `internal/core/src/segcore/TextColumnCacheReadTest.cpp` | `RepeatedLobReadsReuseReadersButReadDataAgain` | 验证"复用 reader 但重读载荷" |
| `internal/core/src/index/scalar/text/TextIndexReader.cpp` | `PhraseMatchQuery` | Tantivy 短语匹配，与文本还原分工 |

## 参考

- [Milvus 源码仓库：TextColumnCache.h](https://github.com/milvus-io/milvus/blob/master/internal/core/src/segcore/TextColumnCache.h)
- [Milvus 文档：全文检索与短语匹配](https://milvus.io/docs/full-text-search.md)
- [Milvus 文档：字符串字段与文本值读取](https://milvus.io/docs/string-field.md)

## 与主核 / AI 的关系

主核 `engine/db/` 的页缓存把磁盘页按页号缓存进内存，重复读同一页省掉 I/O 但数据仍在内存里；`TextColumnCache` 把"打开文件 reader"这一步按路径缓存，重复读省掉 open 但仍重读载荷——两者都缓存"访问的中间对象"而不是最终结果，只是中间对象一个是页、一个是 reader。

对 agent 工程有五条启示：其一，写文档前先回源码核选题前提——这一页的清单标题说"词项缓存"，实际代码是 reader 缓存，照抄就会写出整个虚构机制；其二，缓存的键要与访问局部性匹配（这里按路径而非按查询）；其三，双重检查加锁能在并发首次访问时避免重复构造，但要接受查缓存仍要抢锁；其四，把工厂注入进缓存类，能让"读数据"与"测行为"解耦；其五，用计数器与替换工厂把"省了什么、没省什么"变成可测事实，而不是凭直觉宣称命中率。

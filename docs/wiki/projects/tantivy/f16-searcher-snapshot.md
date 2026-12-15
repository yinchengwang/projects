---
project: tantivy
feature: searcher-snapshot
title: Searcher 的快照与跨段执行：一次查询为什么始终看到同一份索引
page_type: feature
schema_version: 2
refs:
  - path: src/core/searcher.rs
    symbols: [Searcher, SearcherInner, SearcherGeneration, from_segment_readers, generation_id, doc, num_docs, doc_freq, segment_readers, search, search_with_statistics_provider, search_with_executor]
  - path: src/reader/mod.rs
    symbols: [IndexReader, IndexReaderBuilder, InnerIndexReader, ReloadPolicy, create_searcher, open_segment_readers, track_segment_readers_in_inventory, reload, searcher]
  - path: src/core/executor.rs
    symbols: [Executor, SingleThread, ThreadPool, map, multi_thread]
  - path: src/reader/warming.rs
    symbols: [Warmer, warm_new_searcher_generation, garbage_collect]
  - path: src/directory/managed_directory.rs
    symbols: [ManagedDirectory, garbage_collect]
  - path: src/indexer/segment_updater.rs
    symbols: [save_metas, list_files, schedule_garbage_collect]
---

# Searcher 的快照与跨段执行：一次查询为什么始终看到同一份索引

## 先讲个场景

一个搜索服务正在跑一条耗时几百毫秒的跨段查询，同一时刻写入进程提交了新文档、后台合并线程把十几个小段压成一个大段。如果查询一边扫描一边看目录，就会出现「前半段来自旧段、后半段来自新段」的撕裂结果——同一篇文档可能被算两次，另一篇刚提交的文档又可能只在一部分段里可见。tantivy 用一层薄薄的读端快照消除了这种风险：每条查询开始时从 `IndexReader` 取一个 `Searcher`，这个对象持有当时那一批 `SegmentReader` 的不可变列表，直到查询结束都不会变。后台的 commit 与合并只会让 `IndexReader` 换掉内部指针，新的查询取到新 `Searcher`，老查询继续在老 `Searcher` 上跑完。

这层设计的关键不在「锁」，而在「所有权」：`Searcher` 是 `Arc<SearcherInner>` 的浅克隆，`SearcherInner` 里装着段读端、store 读端与一个 `SearcherGeneration`。只要还有 `Searcher` 存活，它引用的段文件就不会被垃圾收集器删除——源码注释直说「It guarantees that the `Segment` will not be removed before the destruction of the `Searcher`」。于是读写并行不需要在搜索热路径上加写锁：写端只换元数据指针、只追加新文件，删文件由 GC 在确认没有活跃引用后才做。

这一页要讲清楚四件事：`Searcher` 与 `SearcherGeneration` 分别持有什么、`IndexReader` 如何用 `ArcSwap` 原子换掉快照、`search_with_executor` 如何先造一个 Weight 再按段扇出执行、以及 reload 与 GC 之间靠什么协议保证「老搜索器仍安全」。最后会交代默认 `OnCommitWithDelay` 策略的一个实际陷阱：commit 返回时新数据不一定立刻可见。

<figure class="wiki-viz" data-viz="tantivy-searcher-snapshot-readers" data-kind="graph-relate" data-title="Searcher 持有多个 SegmentReader 的快照"></figure>

## 一句话职责

`Searcher` 是 `Arc<SearcherInner>` 的浅克隆，持有某一代的 `Vec<SegmentReader>`、`Vec<StoreReader>` 与 `SearcherGeneration`；`IndexReader` 用 `ArcSwap<SearcherInner>` 保存当前快照，`search_with_executor` 先造一次 Weight、再通过 `Executor::map` 按段扇出收集，老快照在引用消失前不会被 GC 删除。

## 机制是什么

### 快照的最小单元是 SearcherGeneration

`SearcherGeneration` 有两个字段：`segments: BTreeMap<SegmentId, Option<Opstamp>>` 与 `generation_id: u64`。前者记录这一代搜索器看到的每个段 ID 及其删除 opstamp，后者是单调递增的代号。`from_segment_readers` 遍历段读端，把 `segment_id()` 与 `delete_opstamp()` 塞进 BTreeMap。源码注释解释了为什么既要 id 又要段清单：这是给 `Warmer` API 用的，实现者可以按 `generation_id` 缓存搜索器级产物，也可以按 `(segment_id, delete_opstamp)` 缓存段级产物，或按 `segment_id` 缓存不可变文档级产物——两种信息合在一起，才能判断哪些产物该刷新、哪些该回收。

`SearcherInner::new` 里有一处断言：把传进来的段读端映射成 `(segment_id, delete_opstamp)` 的 BTreeMap，必须与 generation 的 `segments()` 完全相等，否则 panic，信息是「Set of segments referenced by this Searcher and its SearcherGeneration must match」。这不是冗余校验——generation 是 GC 与 Warmer 判断活跃资源的依据，一旦与真实段列表不同步，就会误删文件或漏清缓存。

### Searcher 只是 Arc 的浅克隆

`Searcher` 结构体只有一个字段 `inner: Arc<SearcherInner>`，并派生 `Clone`。因此 `IndexReader::searcher()` 每次返回的都是「加载当前 Arc、克隆一份、包成 Searcher」——开销是一次原子引用计数递增，不涉及打开文件或复制段数据。文档明确要求「This method should be called every single time a search query is performed」，并强调「The same searcher must be used for a given query, as it ensures the use of a consistent segment set」。换句话说，一致性契约由调用方遵守：一条查询里只能用同一个 Searcher，不能中途再取一次。

`SearcherInner` 另外持有 `schema: Schema`、`index: Index`、`store_readers: Vec<StoreReader>` 与 `generation: TrackedObject<SearcherGeneration>`。store 读端与段读端一一对应，`doc(DocAddress)` 直接用 `doc_address.segment_ord` 当 `store_readers` 的下标路由，把 `doc_id` 交给该段的 reader。因为段号是快照内的下标，跨代段列表变化时同一个序号可能指向不同段——这也是 DocAddress 只在产生它的快照内有意义的深层原因。

### ArcSwap 让换代成为一次原子指针替换

`InnerIndexReader` 的核心是 `searcher: arc_swap::ArcSwap<SearcherInner>`。初始化时 `create_searcher` 造出第一个 `Arc<SearcherInner>`，用 `ArcSwap::from` 装进去。`reload()` 重新走一遍 `create_searcher`，拿到新的 `Arc<SearcherInner>` 后只调一次 `self.searcher.store(searcher)`；`searcher()` 则 `self.searcher.load().clone().into()`。读端拿到的是加载瞬间的那份 Arc 的克隆，之后写端再 store 多少次都不会影响它——这就是「老查询继续服务老快照」的全部机制。

`create_searcher` 分三步。第一，`open_segment_readers` 先 `index.directory().acquire_lock(&META_LOCK)`，在持锁期间调 `index.searchable_segments()` 并逐段 `SegmentReader::open`；注释说明这把锁是为了防止「正在打开文件时 GC 把文件删掉」。第二，`track_segment_readers_in_inventory` 用 `searcher_generation_counter.fetch_add(1, AcqRel)` 取代号，构造 `SearcherGeneration` 并在 `Inventory` 里登记为 `TrackedObject`——登记的意义是让 Warmer 的后台 GC 能看到「还有哪些代存活」。第三，`SearcherInner::new` 建 store 读端并做一致性断言，最后 `warm_new_searcher_generation` 让注册的 warmer 预热新代。

### 一次 search 的控制流

`Searcher::search` 只是转调 `search_with_statistics_provider(query, collector, self)`。后者先看 `collector.requires_scoring()`：需要打分就用 `EnableScoring::enabled_from_statistics_provider(statistics_provider, self)`，不需要就用 `disabled_from_searcher(self)`；然后从 `index.search_executor()` 取执行器，进入 `search_with_executor`。这一层设计的价值是「统计源可替换」：BM25 的 idf 默认从当前 Searcher 的段统计累加，调用方也可以传自定义 `Bm25StatisticsProvider` 调整打分统计，而不改查询与执行路径。

`search_with_executor` 只有十几行，顺序很讲究：先 `query.weight(enabled_scoring)?` 造一次 Weight；再 `collector.check_schema(self.schema())?` 校验收集器与 schema 兼容；然后 `executor.map` 对 `segment_readers.iter().enumerate()` 的每个 `(segment_ord, segment_reader)` 调 `collector.collect_segment(weight.as_ref(), segment_ord as u32, segment_reader)`；最后 `collector.merge_fruits(fruits)`。**Weight 只造一次、跨段共享**，而每段各自建 scorer 与 segment collector——这正是「跨段统计为何在启动时先算」的答案：idf 依赖全索引文档频率，必须在段级 scorer 之前算出，而 doc_freq 的累加本身又要遍历所有段，所以只能放在 weight 构造期。

<figure class="wiki-viz" data-viz="tantivy-searcher-snapshot-search-seq" data-kind="sequence-diagram" data-title="一次 search 从 Searcher 到各段 scorer 的调用"></figure>

### Executor 按段切任务，不按文档

`Executor` 是枚举：`SingleThread` 在调用线程顺序跑，`ThreadPool(Arc<rayon::ThreadPool>)` 用 rayon 池。`map` 在单线程分支里直接 for 循环 collect 结果；线程池分支先把参数收成 `Vec`，再用 `pool.scope` 为每个参数 `scope.spawn` 一个任务，结果通过 `crossbeam_channel::unbounded()` 以 `(idx, fruit)` 形式回传，主调方按 `idx` 填回 `result_placeholders`，保证返回顺序与段顺序一致。文档注释坦率地说实现「rather naive」：并行度就是段数，对单个大段无能为力；它不提升吞吐，实际上可能有害，但能降低平均响应时间。

两个实现细节值得记住。其一，闭包 `f` 与 `fruit_sender` 都是借用（`&f`、`&fruit_sender_ref`），避免被 move 进每个 closure；其二，无论单线程还是多线程，任务里的 panic 都会传播给调用方——测试 `test_panic_propagates_single_thread` 与 `test_panic_propagates_multi_thread` 分别固化了这一点，后者连 panic 消息都传不出来。因此「段内 scorer 抛 panic」不会静默产生半份结果。

### ReloadPolicy：自动 reload 不保证时序

`ReloadPolicy` 有两个变体。`Manual` 完全不自动刷新，必须手工调 `IndexReader::reload()`；`OnCommitWithDelay` 是默认值，通过 `directory().watch(WatchCallback)` 监听 `meta.json` 变化，在后台线程触发 reload。文档用很长的篇幅警告：自动 reload「happens on a background thread and is **not** guaranteed to have completed by the time `IndexWriter::commit()` returns」，紧接着一次 search 仍可能看到提交前的状态，这对所有 Directory 实现都成立，包括 `RamDirectory`。要保证确定性，必须用 `Manual` 并在 commit 后自己调 `reload()`。

这条警告把「索引可见性」与「搜索快照一致性」分成了两件事：后者由 Searcher 保证，前者由 reload 策略决定。混淆两者会写出「commit 完立刻搜却搜不到」的 bug，然后误以为是快照坏了。

### GC 与快照的安全协议

`ManagedDirectory::garbage_collect` 接收一个 `get_living_files` 闭包，在持 `meta_informations` 读锁与 `META_LOCK` 的情况下算出存活文件集合，再删除不在集合里的托管文件。源码注释详细描述了它要防的竞态：若先算存活文件、再有人创建新文件、然后 GC 开始删，新文件会被误删；另一条是「进程 B 正在加载新搜索器、已读出段列表 → writer 改 meta → GC 删掉 B 还没打开的文件」。所以存活文件清单必须在锁内、由回调现算。

`segment_updater.list_files()` 提供的正是这份清单：它调 `index.list_all_segment_metas()` 收集所有被跟踪的段（包括尚未写入已提交 meta 的 in-flight 段），加上 `META_FILEPATH`。注释强调要包含 in-flight 段，否则 GC 会删掉正在写的文件。注意这里靠的是 `Inventory`/`TrackedObject` 的引用跟踪而非 Searcher 直接参与——段的引用由 `SegmentMetaInventory` 与 `SearcherGeneration` 的 inventory 两层跟踪，GC 只有在确认没有活跃引用后才真正删文件。

### Warmer 也按代工作

`Warmer` trait 有两个方法：`warm_new_searcher_generation(&Searcher)` 在新代创建后预热，`garbage_collect(&[&SearcherGeneration])` 清理旧代产物。热身状态里的后台 GC 线程周期性取 `searcher_generation_inventory.list()`，算出仍存活的代，交给每个 warmer 清理。这与段文件 GC 是两套独立机制：前者清缓存/派生数据，后者清磁盘文件，但共用「代」这个身份标识。

## 数据结构长什么样

### Searcher 与其内部对象的字段

| 类型 | 字段 | 作用 |
|---|---|---|
| `Searcher` | `inner: Arc<SearcherInner>` | 廉价可克隆的公开句柄 |
| `SearcherInner` | `schema`、`index`、`segment_readers`、`store_readers`、`generation` | 一份完整快照的全部读端 |
| `SearcherGeneration` | `segments: BTreeMap<SegmentId, Option<Opstamp>>`、`generation_id` | 快照身份，供 Warmer/GC 识别 |
| `InnerIndexReader` | `searcher: ArcSwap<SearcherInner>`、`searcher_generation_counter`、`searcher_generation_inventory` | 持有当前快照并原子换代 |

`SearcherInner` 是 crate 私有的，外部只能通过 `Searcher` 的方法访问；这层封装保证了「快照不可变」不是约定而是类型约束——没有任何公开方法能改一份已存在的 Searcher 里的段列表。

### 三个 id 的不同作用域

| 标识 | 作用域 | 出现位置 |
|---|---|---|
| `generation_id` | 一次 reload 生成的搜索器代 | `SearcherGeneration::generation_id()` |
| `SegmentId` | 段的持久身份（UUID） | `SearcherGeneration::segments()` 的键 |
| `segment_ord` | 快照内段读端的数组下标 | `doc(DocAddress)` 的路由键 |

`generation_id` 每次 reload 单调递增（`fetch_add(1, AcqRel)`）；`SegmentId` 跨 commit 稳定，同一段被不同 Searcher 代引用时 ID 相同；`segment_ord` 只在某一代内有意义，段清单重排后同一个序号指向不同段。理解这三个 id 的区别，才能解释为什么 DocAddress 不能跨快照使用。

### 快照生命周期中的对象状态

| 阶段 | `ArcSwap` 内容 | 老 Searcher 的状态 |
|---|---|---|
| 初始 | `create_searcher` 的 Arc | 不存在 |
| 新 commit 后 reload | store 新 Arc | 老 Arc 仍被查询引用，段文件保留 |
| 老查询结束 | 不变 | 老 Arc 引用计数归零，generation 从 inventory 消失 |
| GC 触发 | 不变 | 无引用的段文件才可删除 |

状态表说明「换代」与「回收」是两件事：前者是 `ArcSwap::store`，后者由引用计数与 inventory 共同决定时机。

### 统计源与执行器作为参数

`search_with_statistics_provider` 把 `Bm25StatisticsProvider` 作为参数，`search_with_executor` 把 `Executor` 作为参数。两者都是「把策略从机制里抽出来」的例子：打分统计可以是默认 Searcher 或自定义实现，执行可以是单线程或线程池，而跨段收集的主流程不变。代价是 API 表面多两个方法，好处是测试与特殊场景（例如快速路单线程、分布式统计）不必复制搜索循环。

### SegmentReader 里被快照冻结的东西

`SegmentReader` 是段读端，段内大部分数据结构在打开时就固定了：倒排 reader、位置 reader、fast field reader、fieldnorm reader、alive bitset 与 store reader 都从该段的组件文件构造。快照持有的 `Vec<SegmentReader>` 因此不是「指向可变文件的句柄」，而是「一组只读视图」。删除作业对段的影响只体现在 `delete_opstamp()` 与 alive bitset 上，而这两者又写进 `SearcherGeneration` 的 BTreeMap 里被冻结。于是同一代 Searcher 里，一篇文档是否存活、字段长度是多少、term 的倒排是什么，全部固定——这就是搜索热路径能完全无锁的前提。

一个实际后果是「alive bitset 的更新不等于段重写」：删除只改 alive 文件与 opstamp，段的数据文件不变；老快照里的 SegmentReader 仍用自己打开时的位图判断存活，因此老查询看到的是删除发生前的存活集合。新快照重新打开 SegmentReader 才看到新位图。这条与 f03 页讲的 tombstone 语义衔接，只是这里从读端视角再看一遍。

### 为什么要同时有 store_readers 和 segment_readers

`SearcherInner` 把 `store_readers` 与 `segment_readers` 分开各存一个 Vec，而不是把 store reader 塞进 SegmentReader。原因是 store 的行存有独立的 LRU 块缓存（`doc_store_cache_num_blocks`，默认 `DOCSTORE_CACHE_CAPACITY`），缓存容量与生命周期是搜索器级的配置；把 store 读端单独持有，便于在 `IndexReaderBuilder` 里统一配置、也便于 `doc_store_cache_stats()` 跨段汇总统计。两个 Vec 下标一一对应，`doc(DocAddress)` 用 `segment_ord` 同时定位 store reader，`collect_segment` 用同一个序号定位段读端——下标是它们之间的隐式连接键。这个设计也解释了为什么 `segment_ord` 一旦跨快照就危险：它同时是两张表的下标。

<figure class="wiki-viz" data-viz="tantivy-searcher-snapshot-state-diff" data-kind="state-diff" data-title="commit 前后新旧 Searcher 看到的段列表"></figure>

## 怎么实现的

### 第一步：建 reader 时锁定 reload 策略

`IndexReaderBuilder::new` 默认 `ReloadPolicy::OnCommitWithDelay`、`num_warming_threads = 1`、`doc_store_cache_num_blocks = DOCSTORE_CACHE_CAPACITY`。`try_into` 创建 `SearcherGenerationInventory` 与 `WarmingState`，构造 `InnerIndexReader`，再按策略决定是否注册目录 watch：`Manual` 不注册，`OnCommitWithDelay` 注册一个回调，在检测到 commit 时后台 `reload()`，失败只记 `error!` 日志。这一步决定了「新数据何时可见」，但不影响快照一致性本身。

### 第二步：create_searcher 在 META_LOCK 下打开段

`open_segment_readers` 先拿 `META_LOCK`，再 `index.searchable_segments()` 并逐段 `SegmentReader::open`。`searchable_segments` 内部走 `searchable_segment_metas()`，即只取 meta.json 里已提交且非删除态的段——未 commit 的 in-memory buffer 不在其中。这解释了「未提交数据搜不到」在快照层的表现：它根本没进段清单，不会被任何 Searcher 看到。

### 第三步：为这一代分配 generation_id 并登记

`track_segment_readers_in_inventory` 用 `fetch_add(1, AcqRel)` 取号，构造 `SearcherGeneration`，交给 `searcher_generation_inventory.track()` 变成 `TrackedObject`。`AcqRel` 保证代号分配的原子性与跨线程可见顺序。`TrackedObject` 会在 drop 时自动从 inventory 移除——因此「哪些代还活着」不需要手工维护，直接看 inventory 的 `list()`。

### 第四步：构造 SearcherInner 并断言一致性

`SearcherInner::new` 先把段读端的 `(segment_id, delete_opstamp)` 收集成 BTreeMap，与 generation 的 `segments()` 逐项比对；不等就 panic。随后按 `doc_store_cache_num_blocks` 为每段建 `StoreReader`，组装出完整的 `SearcherInner`。这个断言把「段清单与代身份必须一致」从注释变成了运行时硬约束。

### 第五步：预热新代

`warming_state.warm_new_searcher_generation(&searcher.clone().into())` 把新 Searcher 交给注册的 warmer。Warmer 可以按 generation_id 建搜索器级缓存，也可以按段 ID 建段级缓存。预热在 `ArcSwap::store` 之前完成，因此新快照一旦对外可见，其派生数据也已就绪——这是「换代对用户零感知」的前提。

### 第六步：reload 只做一次原子 store

`reload()` 重新执行 `create_searcher` 的全部步骤，然后 `self.searcher.store(searcher)`。注意 store 的是新的 `Arc<SearcherInner>`，老 Arc 不销毁——它可能还被若干在途查询持有。`ArcSwap::store` 的语义是原子替换指针，老值的析构延迟到最后一个引用消失。这正是读写并行的核心：写端不修改老快照，只在旁边造新快照再换指针。

### 第七步：每次查询取一次 Searcher 并全程复用

`IndexReader::searcher()` 调 `self.searcher.load().clone().into()`。`load()` 返回当前 Arc 的守卫，`.clone()` 递增引用计数，`.into()` 包成 `Searcher`。文档要求每次查询都调用它，并且同一查询内只用它——因为跨两次调用可能跨越一次 reload，混用两个快照会破坏一致性。调用方拿到 Searcher 后，直到 `search` 返回前都持有这个 Arc，GC 不能删它引用的段文件。

### 第八步：search 决定打分开关与执行器

`search` 转调 `search_with_statistics_provider(query, collector, self)`。若收集器要求打分，用 `EnableScoring::enabled_from_statistics_provider(statistics_provider, self)`，把自定义统计源与当前 Searcher 绑进去；否则 `disabled_from_searcher(self)`。随后取 `index.search_executor()` 并进入 `search_with_executor`。这条分支让 `Count` 这类不需要分数的收集器跳过 idf 计算，而 TopDocs 走完整打分。

### 第九步：weight 只造一次，跨段共享

`search_with_executor` 第一句是 `let weight = query.weight(enabled_scoring)?`。Weight 持有这次查询的段无关状态——例如 BM25 的 idf 与平均字段长度，它们由 `Searcher::doc_freq` 遍历所有段累加得到。把这一步放在扇出之前，既避免每段重复算全局统计，也保证所有段用的是同一份统计。随后 `collector.check_schema(self.schema())?` 提前拒绝不兼容的收集器，避免在段级跑到一半才失败。

### 第十步：Executor.map 按段扇出

`executor.map` 的输入是 `segment_readers.iter().enumerate()`，每个任务调用 `collector.collect_segment(weight.as_ref(), segment_ord as u32, segment_reader)`。单线程分支顺序执行；线程池分支用 rayon `scope.spawn` 并行，结果经 channel 以 `(idx, fruit)` 回传并按下标归位（源码注释明确说 pool.scope 内借用 `f` 与 sender，不 move）。每段在自己的 SegmentCollector 里建 scorer、推进命中、收集文档，互不共享可变状态——这正是「段不可变」假设带来的便利。

### 第十一步：merge_fruits 收口

所有段的结果以 `Vec<C::Fruit>` 返回后，`collector.merge_fruits(fruits)` 合成最终 `C::Fruit`。对 TopDocs 来说，就是把每段的 Top-K 归并成全局 Top-K；对 Count 来说就是求和。段级结果的存在，让合并阶段可以并行化前置工作，同时保持最终结果的确定性（结果按下标归位，不受线程完成顺序影响）。

### 第十二步：doc 与 doc_freq 都走快照

`doc(DocAddress)` 用 `segment_ord` 下标访问 `store_readers`，再 `get(doc_id)`；`doc_freq(term)` 遍历 `segment_readers`，每段 `inverted_index(term.field())?` 后 `doc_freq(term)?`，累加成 u64。两者都不碰写端、不加写锁——因为段文件只读，读端可以随意并发。注意 `doc_freq` 是查询期现算的，没有缓存；段数多时它是纯重复开销，这也是主核状态视图相较更强的地方。

### 第十三步：GC 在锁内计算存活文件

`ManagedDirectory::garbage_collect` 在持有 `meta_informations` 读锁与 `META_LOCK` 时调用 `get_living_files()`；`segment_updater.list_files()` 收集所有 tracked 段（含 in-flight）与 `META_FILEPATH`。不在存活集合里的托管文件被删，删不掉的记录进 `GarbageCollectionResult.failed_to_delete_files`。Windows 上对仍被 mmap 的文件删除会失败，源码特意在非 Windows 平台才打 error 日志——这是平台差异，不是致命错误。

### 第十四步：Warmer 的代级 GC

WarmingState 的后台线程周期性取 `searcher_generation_inventory.list()`，算出仍存活的 generation 列表，逐个调 warmer 的 `garbage_collect(&live_generation_refs)`。这与文件 GC 并行工作：前者清派生缓存，后者清磁盘文件；两者都以「代」或「段的引用状态」为判据，而不是靠搜索线程主动通知。

## 一次操作里数据怎么变

以「两个段 A、B 的索引，查询在跑，同时提交新段 C 并合并 A+B 为 D」为例。

| 时刻 | IndexReader 的 ArcSwap | 在途查询的 Searcher | 磁盘文件 |
|---|---|---|---|
| t0 查询开始 | gen0 = [A, B] | 取到 gen0 的 Arc | A、B |
| t1 commit 新段 C | 仍 gen0 | 仍扫 A、B | A、B、C |
| t2 reload | store gen1 = [A, B, C] | 仍扫 A、B（老 Arc 未释放） | A、B、C |
| t3 新查询开始 | gen1 | 取到 gen1 的 Arc，扫 A、B、C | A、B、C |
| t4 合并 A+B → D 提交 | 仍 gen1 | gen0 查询若仍在跑，仍扫 A、B | A、B、C、D |
| t5 reload | store gen2 = [C, D] | gen1 查询仍扫 A、B、C | A、B、C、D |
| t6 老查询结束 | gen2 | gen0 Arc 引用计数归零 | A、B 可被 GC |
| t7 GC | gen2 | — | 删除 A、B 文件，保留 C、D |

表里的关键点是 t4–t6：合并已经产出了 D 并写进新 meta，但老查询仍在 A、B 上跑，因此 A、B 的文件必须保留到最后一个持有它们的 Searcher 销毁。文件 GC 靠 inventory 的引用跟踪与 `META_LOCK` 保证这一点，而不是靠「查询结束后通知 GC」。

### 从字段统计看 weight 的共享

假设 BM25 需要 term `rust` 的 idf。查询开始后 `query.weight(enabled_scoring)` 被调用，`TermWeight` 通过 `Searcher::doc_freq` 逐段累加：gen0 下 A 段 doc_freq=3、B 段=2，总频率 5，除以 `num_docs()`（同样是各段 `num_docs` 之和）得到 idf。这个值被缓存进 Weight。随后每段各自建 scorer 时直接用缓存的 idf，不再遍历其他段。若换成 gen1，新查询的 Weight 会从 A、B、C 三段重新累加——同一 term 在不同快照下可能得到不同 idf，这正是「快照一致性」在打分层的体现。

### 从 DocAddress 看快照边界

查询返回 `TopDocs` 里的 `DocAddress(segment_ord, doc_id)`。调用方拿它去 `searcher.doc(addr)` 取回原文时，必须用**同一个** Searcher：若中途 reload 导致段列表重排，同一个 `segment_ord` 在新快照里可能指向另一段，取回的将是错误文档。源码把 `doc` 的路由写成 `store_readers[doc_address.segment_ord as usize]`，没有任何跨快照校验——这个约束靠文档约定而非运行时检查。工程上的稳妥做法是把 Searcher 与结果一起传递，或者在返回前就把文档取回。

### 从 enable_scoring 看两条分支的差异

同一条查询在不同收集器下走 `search_with_statistics_provider` 的两条分支。若收集器是 `TopDocs::order_by_score()`，`requires_scoring()` 为真，`EnableScoring` 携带统计源与 Searcher，Weight 构造阶段会算 idf、每段 scorer 也会算 BM25 分数；若收集器是 `Count`，打分被关掉，`EnableScoring::disabled_from_searcher(self)` 让下游跳过分数计算——收集器只数命中文档。两条分支用的段列表、执行器、快照完全相同，差别只在「要不要算分」。这也是为什么 `search_with_statistics_provider` 要把打分开关做成入参：把「计分与否」从「扫描哪些段」里解耦，两种收集器共享同一个扇出循环。

### 从代id看 GC 的判断链

t6 之后老查询结束、gen0 的 Arc 引用计数归零，`TrackedObject<SearcherGeneration>` 从 inventory 中消失。Warmer 的后台线程下次运行时，`list()` 里只剩 gen1、gen2，于是把 gen0 对应的派生缓存交给各 warmer 的 `garbage_collect`。与此同时若触发文件 GC，`list_files()` 收集的是当前 tracked 段——此时 A、B 的 `SegmentMeta` 若已无 tracked 引用，就不在存活集合里，文件被删。两条清理链都发生在查询结束之后，而不是 commit 或 reload 的瞬间。把「逻辑可见性」（reload 已完成）与「物理回收」（无引用后才删）分开，正是快照模型能同时做到读写并行与资源安全的关键。

## 关键取舍

**Arc 浅克隆 vs 复制段读端。** `Clone` 只递增引用计数，使「每次查询取一个 Searcher」几乎零成本；代价是调用方必须自己保证同一查询内不换 Searcher，API 层没有强制。

**ArcSwap 换代 vs 原地更新。** 换代让老快照天然不可变，读写无需锁；代价是内存中可能同时存在多份段读端与 store 读端，GC 时机依赖引用计数，磁盘峰值高于稳态。

**Weight 跨段共享 vs 每段重算。** 一次 weight 构造让 idf 等全局统计只算一次；代价是这些统计在查询期间冻结，恰好符合快照语义——若边扫边更新，反而会破坏一致性。

**按段切任务 vs 按文档切任务。** 段不可变且各自独立，切段几乎零协调成本；代价是并行度上限等于段数，单个大段无法加速，源码注释对此毫不掩饰。

**自动 reload 的便利 vs 时序不确定。** `OnCommitWithDelay` 免去了手工 reload，但「commit 返回不等于可见」；要求确定性的场景必须切 `Manual` 并显式 reload。

**锁内算存活文件 vs 先算后锁。** `garbage_collect` 在两把锁内回调计算存活集合，杜绝误删；代价是 GC 期间会阻塞 meta 相关操作，且回调不能做慢 I/O。

## 边界与常见误解

**误解一：以为 commit 后立刻能搜到。** 默认 `OnCommitWithDelay` 是后台异步 reload，commit 返回时新数据可能仍不可见；要确定性就用 `Manual` + `reload()`。

**误解二：以为 Searcher 会随 reload 自动更新。** `IndexReader` 换的是内部 `ArcSwap`，已经取到手的 `Searcher` 永远指向老快照；新查询要重新调 `reader.searcher()`。

**误解三：以为 DocAddress 可以跨快照使用。** `segment_ord` 是快照内下标，段列表重排后会指向不同段；取回文档必须用产生该地址的同一个 Searcher。

**误解四：以为并行执行会提升吞吐。** `Executor::map` 的文档明确说按段切任务不提升吞吐、甚至可能有害，它降低的是平均响应时间。

**误解五：以为单个大段也能多线程加速。** 任务数等于段数，单大段只有一个任务；源码注释直言 "powerless at making search faster if your index consists in one large segment"。

**误解六：以为 SearcherGeneration 只存段清单。** 它同时存 `generation_id` 与 `(SegmentId, DeleteOpstamp)` 映射，后者是 Warmer 判断缓存粒度的依据。

**误解七：以为 GC 只看已提交段。** `list_files()` 刻意包含所有 tracked 段（含 in-flight 段）与 `META_FILEPATH`，否则会删掉正在写入的文件。

**误解八：以为自动 reload 失败会抛给commit方。** 回调里 reload 失败只记 `error!` 日志，不影响写端；这保证了写入路径不被读端故障拖垮。

**误解九：以为 doc_freq 有缓存。** `Searcher::doc_freq` 每次遍历所有段现算，段数多时是纯重复开销；自定义 `Bm25StatisticsProvider` 才能替换它。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/core/searcher.rs` | `Searcher`、`SearcherInner` | 快照句柄与内部读端集合 |
| `src/core/searcher.rs` | `SearcherGeneration`、`from_segment_readers` | 代身份与段/opstamp 映射 |
| `src/core/searcher.rs` | `search_with_executor`、`doc_freq`、`doc` | 跨段执行、统计累加与文档路由 |
| `src/reader/mod.rs` | `InnerIndexReader`、`ArcSwap`、`reload`、`searcher` | 原子换代与快照获取 |
| `src/reader/mod.rs` | `ReloadPolicy`、`open_segment_readers` | 可见性策略与 META_LOCK 下的开段 |
| `src/core/executor.rs` | `Executor`、`map` | 按段扇出与结果归位 |
| `src/reader/warming.rs` | `Warmer`、`warm_new_searcher_generation` | 代级预热与缓存回收 |
| `src/directory/managed_directory.rs` | `garbage_collect` | 锁内存活文件计算与删文件 |
| `src/indexer/segment_updater.rs` | `list_files`、`save_metas` | 存活文件清单与原子提交 |

## 参考

- [tantivy 源码：searcher.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/core/searcher.rs)：快照结构、search 流程与 doc_freq。
- [tantivy 源码：reader/mod.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/reader/mod.rs)：ArcSwap 换代、ReloadPolicy 与开段协议。
- [tantivy 源码：executor.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/core/executor.rs)：按段切任务的单线程/线程池执行器。
- [tantivy 源码：managed_directory.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/directory/managed_directory.rs)：锁内计算存活文件的垃圾收集。
- [tantivy 官方文档：IndexReader](https://docs.rs/tantivy/latest/tantivy/struct.IndexReader.html)：快照获取与 reload 策略的公开契约。

## 与主核 / AI 的关系

主核 `engine/db/` 用 WAL + MVCC + buffer pool 支持原地更新，tantivy 用不可变段 + 快照换代支持批量写入；两者都在解决「读写并行时看到一致状态」，但把一致性成本放在了不同地方。

1. **用不可变性换掉锁。** 段落盘后只读，搜索热路径不必加锁；主核的页可变，必须靠 latch 与 MVCC 可见性规则。对 agent 系统而言，若数据以批量导入为主，前者能显著降低查询路径复杂度。
2. **快照是引用计数而非时间戳。** `Searcher` 的 Arc 决定资源何时回收，主核用事务号与快照水位判断可见性——前者简单、生命周期确定，后者能表达更细的语义。
3. **策略参数化。** `Bm25StatisticsProvider` 与 `Executor` 作为方法参数而非硬编码，让统计源与执行策略可替换；给 agent 设计查询框架时，这类「策略注入点」比散落的 if 分支更容易演进。
4. **时序契约要写进文档。** commit 返回不等于可见、同一查询必须用同一 Searcher、DocAddress 不跨快照——这些都不是编译器能保证的，必须靠文档与测试固化；跳过任何一条都会得到偶发的诡异结果。
5. **回收要与活跃引用联动。** GC 在锁内现算存活文件、Warmer 按代清缓存，都是「谁还活着由引用决定」的思路；设计带后台清理的检索服务时，显式追踪引用比设固定保留时间更可靠。

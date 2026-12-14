---
project: tantivy
feature: index-writer-memory-commit
title: IndexWriter 的内存段到 commit：未提交的数据为什么搜不到
page_type: feature
schema_version: 2
refs:
  - path: src/indexer/index_writer.rs
    symbols: [IndexWriter, IndexWriterOptions, MEMORY_BUDGET_NUM_BYTES_MIN, add_document, add_indexing_worker, prepare_commit, commit, delete_term, apply_deletes, compute_deleted_bitset]
  - path: src/indexer/segment_writer.rs
    symbols: [SegmentWriter, for_segment, finalize, mem_usage]
  - path: src/indexer/prepared_commit.rs
    symbols: [PreparedCommit, commit_future, set_payload, abort]
  - path: src/indexer/segment_updater.rs
    symbols: [SegmentUpdater, save_metas, schedule_commit, schedule_add_segment]
  - path: src/index/index_meta.rs
    symbols: [IndexMeta, SegmentMeta, max_doc, num_docs]
  - path: src/indexer/stamper.rs
    symbols: [Stamper, stamp, stamps]
---

# IndexWriter 的内存段到 commit：未提交的数据为什么搜不到

## 先讲个场景

你写了一个小程序，先从 CSV 里读一万篇文档，循环调用 `IndexWriter::add_document` 全部塞进去，然后立刻 `index.reader()?.searcher()` 查一个刚加进去的词，结果是空的。你以为哪里写错了，于是把这一万篇重新加一遍，结果更糟——索引里出现了两万篇。你加上一句 `index_writer.commit()?`，再查，这次似乎有了，但换到另一台机器或稍等片刻再查又会发现：刚 commit 完的一次查询，偶尔还是拿不到那批文档。

这不是 bug，而是 tantivy 写路径的两道分界线在起作用。第一道是 **commit**：`add_document` 只把文档盖一个递增的 `opstamp` 塞进内存管道，真正建段、落盘、换 `meta.json` 都发生在 `commit` 里；没 commit 之前，磁盘上的段清单根本没变，任何搜索器都看不到这批文档。第二道是 **reload**：`commit` 只保证数据写到了目录，`IndexReader` 的搜索器仍持有旧快照，默认 `ReloadPolicy::OnCommitWithDelay` 是异步刷新的，`commit` 返回那一刻搜索器未必已经换过。源码里 `commit` 的文档注释专门写了这段：想让搜索确定性地反映这次提交，要用 `ReloadPolicy::Manual` 加一次显式 `reload()`。

这一页讲的就是从 `add_document` 到 `commit` 之间发生了什么：文档先进每个 indexing thread 的内存 `SegmentWriter`，`commit` 时切队列、join 线程、把内存段序列化成不可变段文件，最后用一次原子写把新段清单落进 `meta.json`。理解了这条链，你就能回答三个常见问题：为什么未提交搜不到、为什么一次 commit 后段数约等于线程数、为什么中途崩溃不会留下半提交。

## 一句话职责

`IndexWriter` 把 `add_document` 收进按线程分叉的内存段（`SegmentWriter`），`commit` 是一次屏障：切断文档队列、join 全部 indexing worker、让每个 worker 把内存段 `finalize` 成不可变段文件，再由 `SegmentUpdater::schedule_commit` 依次 `purge_deletes`、`commit` 段清单、`save_metas` 原子替换 `meta.json`。提交之前的文档只存在于内存和管道里，提交之后的段对已有 `Searcher` 仍要等一次 reload 才可见。

## 机制是什么

### 它解决什么

**第一，把「高频小写入」变成「低频大段落盘」。** tantivy 的架构原则是搜索和索引的内存占用 O(1)、搜索尽量快，代价是更新批量化。`add_document` 本身不做磁盘 I/O，只是 `stamper.stamp()` 拿一个号码，然后 `send_add_documents_batch` 把一个 `AddOperation` 塞进跨线程队列。真正的段构建在 indexing worker 线程里完成：它从队列取一批批文档，喂给自己的 `SegmentWriter`，倒排、列存、行存都先写在内存的 arena 里，直到 `mem_usage()` 逼近 `memory_budget_per_thread` 才 `finalize` 落盘。没有这套内存缓冲，每篇文档都写一次盘，倒排表根本无法做差分与位打包。

**第二，把一次提交变成一次可恢复的原子切换。** `save_metas` 先把 `IndexMeta` 序列化成 JSON，然后 `directory.sync_directory()`，最后 `directory.atomic_write(META_FILEPATH, ...)`。段文件在 `finalize` 时已经写完并落定，`meta.json` 是段的唯一入口，只有它指向的段才算已提交。于是崩溃只可能留下两种状态：meta 还是旧的（未提交的那批文档丢掉，符合预期），或者 meta 已经是新的（段文件必然完整）。绝不会出现「meta 指向一个写了一半的段」。

**第三，把写入与读取彻底解耦。** 已打开的 `Searcher` 持有一个 `SearcherGeneration` 和一组 `SegmentReader`，它不持有写锁，也不会因为 `commit` 而重读段清单。`commit` 返回后，老搜索器继续在老段上把查询跑完；新搜索器要由 `IndexReader::reload()` 按 `ReloadPolicy` 生成。这就是「写入不阻塞读取、读取看不到写入中间态」的全部机制。

<figure class="wiki-viz" data-viz="tantivy-index-writer-memory-commit-steps" data-kind="step-machine" data-title="文档从 add 到 commit 之间内存段经历的状态变化"></figure>

### 它为什么值得单独讲

`IndexWriter` 是整个 tantivy 里唯一同时碰「内存可变状态」和「磁盘不可变段」的地方。往上是用户循环调用 `add_document`，往下是 `SegmentWriter` 的三路写入器和 `SegmentUpdater` 的元数据管理。`commit` 横跨这两侧：它要先把写端的可变状态冻结（切队列、join 线程），才能把读端的不可变快照切换过去。把这条链拆开看，才能理解「未提交搜不到」不是一道开关，而是内存段、段文件、meta.json、搜索器四层状态的逐级推进。

### 它不解决什么

- **不提供行级事务。** `commit` 是整批提交，不能只提交某几篇；`PreparedCommit::abort` 走的是 `rollback()`，丢弃自上次提交以来的全部改动，而不是回滚单条。
- **不保证 commit 后立即可搜。** 已打开的 reader 按 `ReloadPolicy` 刷新，默认 `OnCommitWithDelay` 是异步的；`commit` 的文档注释明确警告「a search right after commit() can still miss the documents just committed」。
- **不限制内存总量，只限制每线程预算。** `memory_budget_per_thread` 是单个 `SegmentWriter` 的 arena 上限；开了 N 个线程，峰值就是大约 N 倍预算，选项检查只保证不低于 `MEMORY_BUDGET_NUM_BYTES_MIN`。
- **不实时合并段。** `commit` 末尾会 `consider_merge_options()`，但合并由 `MergePolicy` 和后台 merge 线程决定，一次 commit 通常先留下约等于线程数的新段。

### 上下游是谁

- **上游**：用户的 `index.writer(num_threads, memory_budget)` 或 `writer_with_num_threads`，产出 `IndexWriterOptions`；`Stamper` 提供单调 `opstamp`；`DeleteQueue` 提供删除操作流。
- **下游**：`SegmentWriter::for_segment` 建内存写入器，`finalize` 写段文件；`SegmentUpdater::schedule_add_segment` / `schedule_commit` 管段清单与 meta；`IndexMeta` 落盘成 `meta.json`。
- **邻居**：`IndexReader::reload()` 把新 `meta.json` 变成新 `Searcher`；`MergePolicy::compute_merge_candidates` 决定何时合并；`garbage_collect` 回收不再引用的段文件。

## 数据结构长什么样

### IndexWriter 持有哪几样东西

`IndexWriter<D>` 的关键字段可以分成三组：`options` 里有 `num_worker_threads` 与 `memory_budget_per_thread`；`workers_join_handle: Vec<JoinHandle>` 记录所有 indexing worker；`segment_updater` 是通往元数据世界的句柄；`stamper` 与 `committed_opstamp` 管号码；`delete_queue` 与 `document_channel` 管两条进入管道的操作流。注意 `add_document(&self, ...)` 只需不可变引用——它给队列发消息，不需要独占写者；真正需要 `&mut self` 的是 `prepare_commit`，因为它要切断队列、join 并重建 worker。

`IndexWriterOptions` 的构造器会检查 `memory_budget_per_thread`，小于 `MEMORY_BUDGET_NUM_BYTES_MIN`（定义为 `MARGIN_IN_BYTES * 15`）就返回 `InvalidArgument`。这个下限不是随手定的：每次 `finalize` 前后要留出余量，太小会导致刚建档就触发刷段，段数爆炸。

### SegmentWriter 是四路写入器的集合

`SegmentWriter` 的字段是 `max_doc`、`segment`、`inverted_index`、`fast_fields`、`store_writer`、`custom_plugins`、`doc_opstamps`、`schema`。`for_segment(memory_budget, segment)` 在构造时就把三路内置插件写入器和用户自定义插件全部建好。每来一篇文档，`max_doc` 加一，`doc_opstamps` 记下这篇文档的 opstamp；倒排、列存、行存各自往自己的内存 arena 追加。`mem_usage()` 返回当前 arena 用量，worker 循环用它和 `memory_budget - MARGIN_IN_BYTES` 比较，超了就 break 出文档循环，先 `finalize` 这段。

这里有个关键顺序：`finalize` 按 `inverted_index → fast_fields → store → custom plugins` 的写序逐个 `serialize(segment, mapping)`，并消费掉 `self`（`finalize(self)`），所以一个 `SegmentWriter` 一旦落盘就不能再收文档；worker 若要继续写，得新建下一个段。

### 三段元数据的分工

`SegmentMeta` 记录单段的 `max_doc`（最高 DocId + 1）与 `num_deleted_docs`，`num_docs()` 直接返回 `max_doc() - num_deleted_docs()`；`DeleteMeta` 记删除操作的 `opstamp`，删除文件名也带这个号码；`IndexMeta` 是顶层清单，字段有 `index_settings`、`persisted_custom_extensions`、`segments`、`schema`、`opstamp`、`payload`。`save_metas` 就是把 `IndexMeta` 变成一个 `meta.json`——段文件再多，入口只有这一份 JSON。

### PreparedCommit 是一把有借期的锁

`PreparedCommit<'a, D>` 只持有一个 `&'a mut IndexWriter<D>`、`payload: Option<String>` 和 `opstamp`。因为它是可变借用，`prepare_commit` 到 `commit`/`abort` 之间，用户在同一线程上不可能再调 `add_document`。它提供 `opstamp()`、`set_payload()`、`abort()`、`commit()` 与 `commit_future()`。`commit_future` 的注释坦白写着：尽管叫 prepare，这一步并不轻——此时删除还没 flush。

### 队列里的操作与删除游标

进入 channel 的不只有 `AddOperation`，还有 `DeleteOperation`。两者都带 opstamp，共用同一个 `Stamper` 发的序号，所以「删除只影响它之前插入的文档」这条规则才能用号码比较来实现。`DeleteQueue` 是一个链表式的操作序列，`DeleteCursor` 是它的游标；每个 worker 持有一份游标副本，`skip_to(batch[0].opstamp)` 把游标推到某批文档的起始号码，之后 `compute_deleted_bitset` 沿游标逐条扫描 opstamp 不大于目标值的删除操作。这样的好处是：worker 不需要共享一把删除锁，各自按号码推进即可；代价是删除操作要广播给所有 worker，每个段都要重放一遍匹配的查询。

### 段清单为什么按 max_doc 降序排

`SegmentUpdater::save_metas` 在写 meta 之前，把已提交段按 `Reverse(segment_meta.max_doc())` 排序。注释解释得很具体：这是让多线程搜索更高效的启发式——大段排前面，Executor 切任务时大段先占满线程。它不是搜索器层做的，因为作者遇到过一个真实场景：一份静态索引分布在 5 块 SSD 上，`UnionDirectory` 把 5 块盘的段交错拼成「千层饼」，大段交替来自不同盘。段清单的顺序因此既是逻辑视图，也是物理布局的反映——meta.json 里段数组一换，搜索的并行切分方式也跟着变。

### 三路写入器共享同一份 schema

`SegmentWriter::for_segment` 从 `segment.schema()` 拿 schema，构造 `InvertedIndexPluginWriter`、`FastFieldsPluginWriter`、`StorePluginWriter` 三个写入器；每篇文档的字段该进哪路，仍由 `FieldEntry` 的三个开关决定（这是 f01 讲过的强类型契约）。这解释了为什么 commit 这个看似「只管落盘」的机制必须理解 schema：一次 finalize 会把倒排、列存、行存、自定义插件按固定写序逐个序列化，任何一路的字段能力判断都发生在 add_document 阶段，commit 只负责把已经攒好的数据写成不可变文件。

<figure class="wiki-viz" data-viz="tantivy-index-writer-memory-commit-sequence" data-kind="sequence-diagram" data-title="prepare_commit 切队列 join worker 写段再写 meta.json 的先后次序"></figure>

## 怎么实现的

### 第一步：add_document 只发消息，不建段

`IndexWriter::add_document` 的全部工作只有两行：`let opstamp = self.stamper.stamp();` 然后 `self.send_add_documents_batch(smallvec![AddOperation { opstamp, document }])?;`。`Stamper` 内部是一个 `Arc<AtomicU64>`，`stamp()` 用原子自增取号，`stamps(n)` 一次取 n+1 个号用于批量导入。队列满了 `send` 会阻塞，这就是背压：写入速度快过建段速度时，`add_document` 会把调用方卡住，而不是无限堆积内存。到这一步，磁盘上一个字节都没动，文档只在一个跨线程 channel 里。

### 第二步：每个 worker 各持一个内存段

`start_workers` 按 `options.num_worker_threads` 调 `add_indexing_worker`。每个 worker 线程在 `add_indexing_worker` 里建一个 `delete_cursor`，然后进入循环：把 document receiver clone 成迭代器，`.filter(|batch| !batch.is_empty()).peekable()`，先 `peek()` 一眼——若有批次，就 `delete_cursor.skip_to(batch[0].opstamp)` 把删除游标推到这批文档的起始号码；若没有，说明队列已断（commit 或 writer 被 drop），`index_writer_bomb.defuse()` 后线程退出。`peek` 的意义写在注释里：避免在根本没有文档时创建空的段文件。

### 第三步：内存 arena 攒够才 finalize

worker 把迭代器交给 `index_documents`。后者 `SegmentWriter::for_segment(memory_budget, index.new_segment())` 建写入器，逐文档 `add_document`，每次循环查 `mem_usage()`；一旦 `mem_usage >= memory_budget - MARGIN_IN_BYTES`，就 `debug!` 一句「Buffer limit reached」，break 出循环。之后 `segment_writer.finalize()` 返回每篇文档的 `doc_opstamps`，`with_max_doc(max_doc)` 把段元数据补齐。注意这段路径上完全没有磁盘写入——`finalize` 之前，所有倒排与列存都在匿名内存里。

### 第四步：finalize 把内存段变成不可变段文件

`SegmentWriter::finalize` 先检查 `manual_doc_id_mapping` 必须是 false（否则要改用 `finalize_with_doc_id_mapping`），再按 `sort_by_field` 算一次可选的 `DocIdMapping`，最后 `finalize_inner` 按写序调用四个 `serialize`。每个插件自己打开自己的 serializer、写完关闭。写完之后 `segment_with_max_doc` 交给 `apply_deletes`：若删除队列里没有操作，直接返回 `None`，连段都不用重新打开；若有，就用 `compute_deleted_bitset` 逐条删除操作在段里找命中文档，`is_deleted(doc, delete_opstamp)` 的判断保证「删除只影响在它之前插入的文档」。最后 `schedule_add_segment(segment_entry).wait()` 把新段登记到 `SegmentUpdater`。到这一步，段文件已经完整落盘，但 `meta.json` 还没改——所以这个段还不能搜。

### 第五步：prepare_commit 冻结写端

`prepare_commit(&mut self)` 是整个写路径的屏障。它先 `recreate_document_channel()`——丢掉当前 channel 并新建一个，于是后续 `add_document`（如果可能的话）会进新队列，而老 worker 手里的 receiver 迭代完就结束。接着 `std::mem::take(&mut self.workers_join_handle)` 取出所有 join handle，逐个 `join()`；每个 worker 成功退出后立即 `add_indexing_worker()` 补一个新 worker，为下一次提交做准备。join 期间发生的正是第三步、第四步：每个 worker 把自己手上的内存段 finalize 落盘、登记段。全部 join 完，`stamper.stamp()` 取一个 `commit_opstamp`，包成 `PreparedCommit` 返回。

这里有个细节：`prepare_commit` 借用 `&mut self`，`PreparedCommit` 又持有这个可变借用，因此从 prepare 到 commit 之间，用户不可能再从别的引用调 `add_document`——Rust 的借用检查把「提交屏障期间不许再写入」做成了编译期约束。

### 第六步：commit 把段清单写进 meta.json

`commit()` 只是 `self.prepare_commit()?.commit()` 的语法糖。`PreparedCommit::commit` 调 `commit_future().wait()`，`commit_future` 再调 `segment_updater.schedule_commit(self.opstamp, self.payload)`。`schedule_commit` 的任务体依次是：`purge_deletes(opstamp)` 把到期删除应用到各段；`segment_manager.commit(segment_entries)` 把暂存的段推进已提交集合；`save_metas(opstamp, payload)` 写元数据；`garbage_collect_files` 回收无人引用文件；`consider_merge_options()` 看是否要合并。

`SegmentUpdater::save_metas` 负责构造 `IndexMeta`：`committed_segment_metas()` 取已提交段，按 `Reverse(max_doc)` 排序（大段排前面有利于多线程搜索），连同 settings、schema、opstamp、payload 一起装进 `IndexMeta`。底层 `save_metas(metas, directory)` 才是真正落盘：`serde_json::to_vec_pretty` → 追加换行 → `fail_point!("save_metas")` 注入故障 → `directory.sync_directory()` → `directory.atomic_write(META_FILEPATH, buffer)`。先 sync 目录再原子替换，正是「中途崩溃不会留下半提交」的实现：段文件在 finalize 时已经完整，元数据要么整个旧、要么整个新。

### 第七步：写入完成不等于搜索可见

`commit` 返回的是这次提交的 `opstamp`，它代表「数据已经持久化到 Directory」，不代表「已打开的 reader 已经看到」。`commit` 的文档注释写得很清楚：默认 `ReloadPolicy::OnCommitWithDelay` 下 reload 是异步的、不保证在 `commit()` 返回时完成，所以紧接着的搜索仍可能漏掉刚提交的文档。要确定性可见，要么用 `ReloadPolicy::Manual` 并显式 `IndexReader::reload()`，要么参考 `reload_after_commit` 示例等待。读写解耦的好处是老查询不会被提交打断，代价是可见性有一个由 reload 策略控制的延迟窗口。

### 第八步：commit 之后段数为什么约等于线程数

每个 indexing worker 在自己的循环里反复「攒段 → finalize → 登记」。一次 commit 只是让所有当前 worker 收尾，因此 N 个 worker 通常贡献 N 个新段——除非某个 worker 在攒段途中已经因为内存预算刷过多次段，或者某个 worker 恰好没拿到文档（`peek` 为空，不建段）。这也是为什么小批量高频 commit 会产生大量小段：`commit` 末尾虽然调了 `consider_merge_options()`，但合并是否发生、合并哪些段由 `LogMergePolicy` 决定，默认 `DEFAULT_MIN_NUM_SEGMENTS_IN_MERGE = 8` 意味着少于 8 个同层小段并不触发合并。

### 第九步：abort 与 payload 是同一把锁的两种用法

`PreparedCommit` 还提供 `set_payload(&mut self, payload: &str)`，把任意字符串写进 `IndexMeta.payload`，供调用方记住这次提交对应的业务位点；`abort(self)` 则调 `rollback()`，丢弃未提交的改动并重建 writer。注意 `abort` 和 `commit` 都会消费掉 `PreparedCommit`，所以一次 prepare 只能二选一——这也避免了「既提交又回滚」这种自相矛盾的状态。

### 第十步：崩溃恢复看的是 meta.json 的 opstamp

重新打开索引时，`Index::open` 读的是 `meta.json` 里的段清单与 `opstamp`。已经 finalize 但没有进入 meta 的段文件会成为孤儿，由 `garbage_collect` 清理；已经写进 meta 的段则必须完整——这是 `atomic_write` 保证的。因此「上次提交走到哪一步」= `commit_opstamp()`，它也是删除操作推进的基准。这一条把内存段、段文件、meta 三层状态串成了一个可恢复的序列。

<figure class="wiki-viz" data-viz="tantivy-index-writer-memory-commit-visible" data-kind="state-diff" data-title="commit 前后 Searcher 可见段清单与未提交文档的差异"></figure>

## 一次操作里数据怎么变

以两个 indexing worker、连续加三篇文档再一次 commit 为例，只看状态推进：

1. **导入前**：`meta.json` 里 `segments: []`、`opstamp: 0`；两个 worker 在 channel 上阻塞等待；`segment_updater` 的已提交集合为空。
2. **add 三篇**：每次 `add_document` 从 `Stamper` 取 1、2、3 三个 opstamp，三个 `AddOperation` 进 channel。磁盘没有任何变化；此时用任何 `Searcher` 查这三个词都查不到。
3. **worker 取走文档**：worker A 拿到 opstamp 1、3 两篇，worker B 拿到 opstamp 2 一篇；A 与 B 各自 `for_segment` 建 `SegmentWriter`，在内存 arena 里追加倒排、列存、行存，`max_doc` 分别变成 2 和 1。磁盘仍然没有新段文件。
4. **`prepare_commit`**：`recreate_document_channel` 切断队列；join 两个 worker。A 的 `mem_usage()` 未超预算，被 join 触发的收尾直接 `finalize`，写出段 seg_A（2 篇）；B 写出段 seg_B（1 篇）。两个段都通过 `schedule_add_segment` 登记为暂存段，`meta.json` 还没动。
5. **`commit`**：`schedule_commit` 里 `purge_deletes` 发现没有删除操作，早退；`segment_manager.commit` 把 seg_A、seg_B 推进已提交集合；`save_metas` 按 `max_doc` 降序排成 `[seg_A, seg_B]`，写进 `meta.json`，opstamp 取 prepare 时取的 4。
6. **可见性**：此刻磁盘上已有两个完整段，但老 `Searcher` 仍指向空段列表，查询依旧为空。直到 `IndexReader::reload()` 按策略读到新 `meta.json`，新 `Searcher` 才持有 `[seg_A, seg_B]`，三篇文档这时才被搜到。

再看失败路径。假设 worker A 写完 seg_A 但 `save_metas` 之前进程断电：磁盘上有完整的 seg_A、seg_B 文件，`meta.json` 仍是 `opstamp: 0`、`segments: []`。重开索引看到的是空索引，两个段文件成为孤儿等待 GC——这与「三篇文档没有提交」的语义一致。反过来，如果断电发生在 `atomic_write` 之后，meta 指向两个段，两个段必然完整，因为它们在 finalize 阶段就写完了。原子性不在「一次写完所有文件」，而在「段文件先完整、meta 最后一次性切换」。

再补一个高频写入的场景：若调用方在两次 commit 之间加了十万篇文档，两个 worker 的内存预算各是 50 MB，那么 `mem_usage()` 会在攒段途中多次触顶，worker 反复 finalize 出多个段。一次 commit 只让当前这些段进入 meta，之前已经 finalize 并登记的段早已在暂存集合里；`segment_manager.commit` 把它们一并推进已提交集合。所以「一次 commit = 一段」只在文档量小于单 worker 内存预算时成立，稍大数据集下一次 commit 往往产出远多于线程数的段——这正是 `LogMergePolicy` 存在的理由。

还有一个容易被忽略的中间态：`schedule_add_segment(...).wait()` 里的 `wait()` 会阻塞 worker，直到 `SegmentUpdater` 确认新段已被接纳。这保证 finalize 完的段不会在 meta 更新前被 GC 当成孤儿删掉——段的生命周期由 `SegmentEntry` 与 inventory 跟踪，而不是靠「文件在不在」。写端的阻塞点因此不只在 channel 满的时候，也在段登记确认的时候。

## 关键取舍

**批量吞吐 vs 更新实时性。** 内存段 + 批量 commit 换来极高的导入吞吐和极快的搜索（段不可变、无需锁），代价是未 commit 不可见、commit 后还要等 reload。这与主核 `engine/db/` 的 WAL + MVCC 路线相反：主核每次事务提交立刻对其他事务可见，但每行都要付事务号与 latch 的成本。

**每线程一段 vs 全局一段。** 每 worker 各持 `SegmentWriter`，避免了跨线程抢内存 arena，但一次 commit 会产出约等于线程数的段，段多则查询要扇出更多段。内存预算越大，刷段越少，段数越少，但峰值内存越高——这是 `memory_budget_per_thread` 这个参数的核心权衡。

**原子 meta 切换 vs 文件级事务。** tantivy 只保证 meta.json 的原子替换，不保证多文件事务；它靠「段先写完、meta 后切换」的顺序把不可变段的完整性变成前提。这比实现一个真正的多文件事务轻得多，代价是任何跨段的一致性都必须通过 meta 来表达。

**编译期借用做屏障 vs 运行期锁。** `PreparedCommit` 持有 `&mut IndexWriter`，编译期就杜绝了 prepare 与 commit 之间的新写入；相比运行期加一把写锁，代价是 API 形态稍复杂（要先 prepare 拿对象再 commit），收益是无需担心锁泄漏。

## 边界与常见误解

- **以为 commit 后立刻能搜到**：不能。默认 `ReloadPolicy::OnCommitWithDelay` 异步刷新，源码注释明确警告「a search right after commit() can still miss the documents just committed」。要确定性可见得用 `ReloadPolicy::Manual` 加显式 `reload()`。
- **以为 add_document 会写盘**：不会。它只 `stamp()` 拿号码并发消息，真正的段构建在 worker 线程的内存 arena 里；没 finalize、没写 meta 之前，磁盘上一个字节都没动。
- **以为内存预算是全局上限**：不是。`memory_budget_per_thread` 是每线程的，N 个 worker 峰值约为 N 倍；`IndexWriterOptions` 只检查它不低于 `MEMORY_BUDGET_NUM_BYTES_MIN`。
- **以为 prepare_commit 很轻**：它的注释自己否定了——「this operation is not at all really light」，此时删除尚未 flush，join worker 会触发段 finalize。
- **以为一次 commit 只产一段**：通常产出约等于 worker 数量的段；某个 worker 若中途因内存预算刷过段会更多，没拿到文档的 worker 则一段不产。
- **以为 abort 能回滚单篇文档**：不能。`PreparedCommit::abort` 走 `rollback()`，丢弃自上次提交以来的全部改动，没有行级回滚。
- **以为段文件写了一半会造成索引损坏**：不会。`meta.json` 是唯一入口，`atomic_write` 保证它要么旧要么新；未进入 meta 的段文件是孤儿，由 `garbage_collect` 清理。
- **以为一次 commit 只产一段**：数据量超过单 worker 内存预算时，worker 会多次刷段，一次 commit 可能产出远多于线程数的段；`LogMergePolicy` 默认要凑够 8 个同层小段才合并。
- **以为 `commit()` 返回后内存段已经全部清空**：不一定。commit 后 worker 被补建，新 channel 已打开，若调用方立刻继续 add，新文档又开始在新内存段里累积——这些属于下一次提交，不属于刚返回的 opstamp。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/indexer/index_writer.rs` | `IndexWriter` / `add_document` / `prepare_commit` / `commit` | 写入门面：盖 opstamp、发管道、提交屏障 |
| `src/indexer/index_writer.rs` | `add_indexing_worker` / `MEMORY_BUDGET_NUM_BYTES_MIN` | 每线程一段的 worker 循环与每线程内存下限 |
| `src/indexer/segment_writer.rs` | `SegmentWriter` / `for_segment` / `finalize` / `mem_usage` | 内存四路写入器与按预算刷段落盘 |
| `src/indexer/prepared_commit.rs` | `PreparedCommit` / `commit_future` / `abort` / `set_payload` | 提交窗口的借用锁、payload 与回滚 |
| `src/indexer/segment_updater.rs` | `SegmentUpdater` / `schedule_commit` / `save_metas` | 段清单推进与 meta.json 原子替换 |
| `src/index/index_meta.rs` | `IndexMeta` / `SegmentMeta` / `num_docs` | 已提交快照的结构与文档计数 |
| `src/indexer/stamper.rs` | `Stamper` / `stamp` / `stamps` | 单调 opstamp 的分配 |

## 参考

- [tantivy 官方仓库](https://github.com/quickwit-oss/tantivy)：`src/indexer/` 下写入、段、提交的全部实现，本页符号出处。
- [tantivy 的 ARCHITECTURE.md](https://github.com/quickwit-oss/tantivy/blob/main/ARCHITECTURE.md)：不可变段、批量更新与索引架构的设计说明。
- [tantivy 的 reload_after_commit 示例](https://github.com/quickwit-oss/tantivy/blob/main/examples/reload_after_commit.rs)：确定性地让搜索看到刚提交的数据。
- [tantivy docs.rs 文档](https://docs.rs/tantivy/latest/tantivy/indexer/struct.IndexWriter.html)：`IndexWriter` 与 `ReloadPolicy` 的公开 API 说明。

## 与主核 / AI 的关系

主核 `engine/db/` 的提交走 WAL + latch + MVCC：事务提交后对其他事务立即可见，代价是每行要携带事务号、页要支持原地更新与脏页刷盘。tantivy 反过来，把「不可变段 + 原子 meta 替换」做成架构假设，用批量提交与 reload 延迟换吞吐和搜索速度。两者没有优劣，只是更新频率与查询模式的取舍不同。

对 agent 工程的启示有三条。其一，**可见性延迟要写进 API 契约**：`commit` 返回不等于能搜到，这种「成功但暂时不可见」若不显式说明，调用方会写出反复重复导入的代码。其二，**用类型系统表达时序约束**：`PreparedCommit` 的可变借用把「提交窗口内不许写入」变成编译期保证，比运行期锁更难写错。其三，**崩溃安全靠顺序而非事务**：先完整写段、再原子切 meta，把复杂的多文件一致性问题化简成一次原子写——让 agent 设计持久化协议时，优先考虑能否把安全性压缩到一个原子操作上。

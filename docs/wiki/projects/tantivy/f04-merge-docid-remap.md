---
project: tantivy
feature: merge-docid-remap
title: 段合并的 DocId 重映射：旧段编号为什么不能直接复用
page_type: feature
schema_version: 2
refs:
  - path: src/indexer/merger.rs
    symbols: [IndexMerger, MAX_DOC_LIMIT, open_with_custom_alive_set, get_doc_id_from_concatenated_data, generate_doc_id_mapping_with_sort_by_field, write]
  - path: src/indexer/doc_id_mapping.rs
    symbols: [MappingType, SegmentDocIdMapping, DocIdMapping, new_permutation, get_new_doc_id, iter_old_doc_addrs, is_trivial]
  - path: src/indexer/log_merge_policy.rs
    symbols: [LogMergePolicy, compute_merge_candidates, deletes_ratio, DEFAULT_MIN_NUM_SEGMENTS_IN_MERGE, DEFAULT_LEVEL_LOG_SIZE, DEFAULT_DEL_DOCS_RATIO_BEFORE_MERGE]
  - path: src/indexer/segment_writer.rs
    symbols: [SegmentWriter, finalize_with_doc_id_mapping]
  - path: src/index/index_meta.rs
    symbols: [SegmentMeta, with_max_doc, num_docs, max_doc]
  - path: src/indexer/segment_updater.rs
    symbols: [SegmentUpdater, save_metas, merge]
---

# 段合并的 DocId 重映射：旧段编号为什么不能直接复用

## 先讲个场景

你的索引被高频 commit 切出了一堆小段：上午导入了三批，每批两个 worker 各产一段，目录里躺着六个段；每段的 DocId 都从 0 开始，所以「DocId=0」这个词在六个段里各有一篇。你想查前 10 条结果，执行器要把查询扇出到六个段、每段建一个 scorer、各自维护一个 Top-K 堆，最后再 merge——段数一多，查询延迟就被段数拖住。

后台合并来救场：它把六个小段写成一个大段。写完之后，新段里的文档必须有一个全新的、从 0 到 N-1 连续的 DocId 空间——你不能把旧段 A 的 DocId=3 和旧段 B 的 DocId=3 都原样塞进新段，那会撞号；也不能只拼接不重排，因为被删文档的 DocId 留着空洞，倒排位打包、fieldnorm 数组、fast field 列全都依赖 DocId 稠密。于是合并器要建一张「旧 (段号, DocId) → 新 DocId」的映射表，倒排、列存、行存按这张表把每篇文档搬到新槽位；删除掉的文档不进映射，空间就此回收。

这一页讲的是这张映射表怎么建、怎么被三路写入器共享、以及合并后段清单怎么原子替换。读完你会明白：为什么新段 DocId 必须从 0 重新分配、为什么 `SegmentDocIdMapping` 要区分 `Stacked` / `StackedWithDeletes` / `Shuffled` 三种类型、以及为什么合并不会让正在跑的查询读到半合并状态。

## 一句话职责

`IndexMerger::write` 先建一张 `SegmentDocIdMapping`（按段顺序堆叠、跳过已删文档，或按排序字段重排），再把它交给倒排、列存、行存等每个插件的 `merge`；每个写入器用 `iter_old_doc_addrs()` 按新 DocId 顺序读旧文档、用 `get_new_doc_id()` 把旧编号翻译成新编号，最终写出一个 DocId 从 0 连续编号的新段，再由 `SegmentUpdater` 一次性替换 `meta.json` 的段清单。

## 机制是什么

### 它解决什么

**第一，消除 DocId 撞号。** 每个段的 DocId 都从 0 开始，是段内局部编号。多个段合成一段时，局部编号不再唯一，必须换成一套新的全局编号。`SegmentDocIdMapping` 的核心字段 `new_doc_id_to_old_doc_addr: Vec<DocAddress>` 就是这张表：数组下标是新 DocId，元素是 `(segment_ord, old_doc_id)` 地址；反向表由 `DocIdMapping` 的 `old_doc_id_to_new: Vec<DocId>` 提供，写入器反查时用。

**第二，顺便回收删除空间。** 删除只在 `.del` 位图里清位，主数据没动。合并时 `get_doc_id_from_concatenated_data()` 用 `reader.doc_ids_alive()` 只遍历存活 DocId，被删文档不进映射表，自然不会写进新段。映射类型据是否有删除选 `StackedWithDeletes` 或 `Stacked`，`is_trivial()` 对两者都返回 true（数组有序），让写入器能走快路径。

**第三，让查询不被段数拖慢。** `LogMergePolicy::compute_merge_candidates` 按段大小分层，把同一量级的小段凑成一组；层内段数达到 `DEFAULT_MIN_NUM_SEGMENTS_IN_MERGE`（8）才合并。合并后段数下降，查询扇出减少，每段的 scorer 与 Top-K 堆数量同步下降。`DEFAULT_LEVEL_LOG_SIZE = 0.75` 控制层级间距——按 `log2(num_docs)` 分组，档位之间差 0.75 就切新层。

<figure class="wiki-viz" data-viz="tantivy-merge-docid-remap-steps" data-kind="step-machine" data-title="合并器逐段读文档并分配新 DocId 的过程"></figure>

### 它为什么值得单独讲

合并是 tantivy 唯一会「重写已落盘文档」的路径，也是唯一同时改动倒排、列存、行存三路数据的路径。三路写入器在写入期是独立的（各写各的文件），在合并期却被同一张 `SegmentDocIdMapping` 串起来——它们必须按完全一致的新 DocId 重排，否则同一个 DocId 在倒排里指向 A 文档、在 store 里指向 B 文档，查询结果就会错位。把这张映射表讲清楚，才能理解「合并不是简单的文件拼接」。

### 它不解决什么

- **不保证合并立即发生。** `commit` 末尾只 `consider_merge_options()`，是否合并由 `MergePolicy` 决定；默认策略要凑够 8 个同层段，且 `DEFAULT_MAX_DOCS_BEFORE_MERGE = 10_000_000` 以上的段不参与候选。
- **不合并超大批量的单段。** `MAX_DOC_LIMIT = 1 << 31`，超过上限的段不参与合并；这是 DocId 用 `u32` 表达的硬边界。
- **不改变排序字段的语义。** 若索引配了 `sort_by_field`，合并可以按该字段重排（`Shuffled`），但这是建索引时声明的排序，不是合并时才决定的排序。
- **不阻塞正在跑的查询。** 合并产出新段后，老搜索器仍持有旧段，老段文件在 GC 时才会删（前提是没人引用）。

### 上下游是谁

- **上游**：`LogMergePolicy::compute_merge_candidates` 挑选要合并的段；`SegmentUpdater::merge` 打开这些段；`IndexMerger::open_with_custom_alive_set` 为每段建 `SegmentReader`（可携带自定义 alive 位图）。
- **核心**：`get_doc_id_from_concatenated_data()` 或 `generate_doc_id_mapping_with_sort_by_field()` 建映射；`DocIdMapping::new_permutation` 校验一一对应并建反向表。
- **下游**：倒排、fast field、store、自定义插件各自的 `merge` 消费映射写新段；`SegmentUpdater::save_metas` 把新段清单原子写进 `meta.json`；`garbage_collect` 回收旧段文件。

## 数据结构长什么样

### SegmentDocIdMapping 是正向表

`SegmentDocIdMapping` 的字段：`new_doc_id_to_old_doc_addr: Vec<DocAddress>`（下标 = 新 DocId，值 = 旧地址）、`alive_bitsets: Vec<Option<ReadOnlyBitSet>>`（每段的存活位图，供写入器跳过死文档）、`mapping_type: MappingType`。`iter_old_doc_addrs()` 按新 DocId 顺序产出旧地址，`mapping_type()` 让写入器知道自己能否走堆叠快路径，`is_trivial()` 对 `Stacked` 与 `StackedWithDeletes` 返回 true、`Shuffled` 返回 false。

`MappingType` 三个变体的注释写得很清楚：`Stacked` 是无删除的纯拼接；`StackedWithDeletes` 是拼接但跳过被删文档（注释举例 `[(0,1),(0,3)]` 表示 DocId 0、1 已删）；`Shuffled` 是按排序字段重排、不再保持源段顺序。

### DocIdMapping 是段内反向表

`DocIdMapping` 有两个数组：`new_doc_id_to_old: Vec<DocId>` 与 `old_doc_id_to_new: Vec<DocId>`。`new_permutation(new_doc_id_to_old)` 会校验映射是一一对应的：建一个 `BitSet::with_max_value(max_doc)`，每个 old id 必须小于 max_doc 且首次出现，否则 `InvalidArgument("Mapping must be a permutation of the segment doc ids")`。校验通过后 `old_doc_id_to_new[old] = new` 建反向表，`get_new_doc_id(doc_id)` 就是一次数组下标。`remap<T: Copy>(&self, els: &[T])` 按新顺序重排任意数组——字段值列正是靠它跟随文档重排。

反向表的存在解释了一个常见疑问：为什么合并时字段值不会错位？因为每个插件都拿同一张表，倒排按新 DocId 写 posting，fast field 按 `remap` 把列值重排，store 按新 DocId 顺序搬运压缩块。三路共用一张表，错位就不可能发生。

### 三种映射类型各自省了什么

`MappingType` 的三个变体不只是标签，它们直接决定写入器走哪条路径。`Stacked` 表示源段按序拼接、没有任何删除，正向表的地址序列天然单调递增；`StackedWithDeletes` 表示按序拼接但跳过死文档，地址序列仍然单调，只是中间跳号；`Shuffled` 表示按排序字段重排，地址序列不再单调。`is_trivial()` 对前两者返回 true，让写入器可以假定「新 DocId 递增时旧地址也递增」，用顺序读而不是随机跳转——这对倒排与 store 的顺序写盘很关键。

这个假定也解释了为什么 K 路归并那么重要：若索引声明了排序字段却没做全局归并，而是每段各自排好再拼接，正向表就不会按全局排序键单调，写入器既拿不到 trivial 快路径，查询结果也不满足排序约定。`generate_doc_id_mapping_with_sort_by_field` 用全局 ordinal 与 `Column::first` 比较，正是为了保证跨段有序。

### 合并上下文里的 DocAddress

`DocAddress { segment_ord, doc_id }` 在合并上下文里的 `segment_ord` 是「待合并段列表中的序号」，由 `get_doc_id_from_concatenated_data` 的 `enumerate()` 生成；它不是全局段号，也不写进最终索引。这个临时编号只活到本次合并结束：插件读它来定位「该去哪个 reader 的第几个 DocId 取数据」，写出新段后就被丢弃。最后落盘的只有新段的段 UUID 与新 DocId——旧地址随着老段文件一起进入 GC。

### 一个例子把三张表摆在一起

沿用「seg_A 有 0,1,2（1 已删），seg_B 有 0,1」的例子：正向表是 `[(0,0), (0,2), (1,0), (1,1)]`，反向表（按旧地址查新号）是 `{(0,0)→0, (0,2)→1, (1,0)→2, (1,1)→3}`，`(0,1)` 不在任何一张表里。倒排写入器遍历正向表得到新 DocId 顺序，fast field 写入器用反向表把每列的旧值搬到新槽，store 写入器按正向表顺序搬运文档字节。三张视图同源、分工不同——正向表给顺序读，反向表给随机查，alive 位图给死文档二次确认。

### 三段元数据与段号

`SegmentMeta` 记录 `max_doc`、`num_deleted_docs` 与段 UUID；合并前每段有自己的 `max_doc`，合并后新段 `with_max_doc(total_num_new_docs)` 把总文档数写成新上限。`DocAddress { segment_ord, doc_id }` 里的 `segment_ord` 是「在待合并段列表里的序号」——注意它是合并上下文里的临时编号，不是全局段号。`SegmentUpdater::merge` 用 inventory 跟踪这些段「正在合并」，防止 GC 误删。

<figure class="wiki-viz" data-viz="tantivy-merge-docid-remap-matrix" data-kind="matrix-grid" data-title="旧段 DocId 到新段 DocId 的映射与删除跳过"></figure>

## 怎么实现的

### 第一步：LogMergePolicy 挑候选段

`compute_merge_candidates` 先过滤掉 `num_docs() > max_docs_before_merge` 的段，再按 `Reverse(max_doc)` 从大到小排序。接着用 `chunk_by` 分层：对每个段算 `log2(clip_min_size(num_docs))`，若它小于 `current_max_log_size - level_log_size`（默认档距 0.75），就开一个新层。层内满足「段数 ≥ 8」或「某段删除比例超过 `deletes_ratio`」才成为 `MergeCandidate`。删除比例的默认值是 `DEFAULT_DEL_DOCS_RATIO_BEFORE_MERGE = 1.0`，源码注释坦白说这是个「不很合理、为向后兼容保留」的默认值——所以它实际上不会因删除触发合并。

### 第二步：打开每段读者，收集 alive 位图

`IndexMerger::open_with_custom_alive_set(schema, settings, segments, alive_bitset)` 为每段建 `SegmentReader`；`collect_alive_bitsets()` 从每段拿 `alive_bitset().bitset().clone()`，装成 `Vec<Option<ReadOnlyBitSet>>`。若某段没有删除，对应项是 `None`。这份位图集合随映射一起交给写入器，让它们在重排时跳过死文档——映射表本身已经不含死文档，位图是给写入器做二次确认与优化用的。

### 第三步：建映射（无排序字段走堆叠）

`get_doc_id_from_concatenated_data()` 先算 `total_num_new_docs()`（各段 `num_docs` 之和），然后按段序、段内 DocId 序遍历 `reader.doc_ids_alive()`，把每个存活文档的地址 `(segment_ord, doc_id)` 推入 `mapping`。`has_deletes` 为任一 `reader.has_deletes()`，据此选 `StackedWithDeletes` 或 `Stacked`。被删文档不进 `mapping`，这就是空间回收的起点。

### 第四步：建映射（有排序字段走 K 路归并）

若索引配了 `sort_by_field`，`write` 先检查 `is_disjunct_and_sorted_on_sort_property(sort_by_field)`；若各段在该字段上的值域不相交且已排序，可以走堆叠快路径；否则 `generate_doc_id_mapping_with_sort_by_field` 做 K 路归并：数值字段直接比较 `Column::first(doc)` 的 u64 值，字符串/字节字段用 `remapped_term_ord` 比较全局 ordinal，缺失值用 `Option` 的 Ord（None 在升序里排最前、降序里排最后）。归并结果按排序键顺序填入 `sorted_doc_ids`，映射类型标 `Shuffled`。源码注释特别提醒：按需加载字段访问器会造成 15 倍性能回退，所以访问器在合并开始时一次性备好。

### 第五步：反向表建好，交给所有插件

`DocIdMapping::new_permutation` 从正向表建反向表并校验一一对应。`write()` 然后按写序遍历 `builtin_plugins().chain(custom_plugins)`——倒排、fast fields、store、自定义插件——逐个调 `plugin.merge(PluginMergeContext { readers, doc_id_mapping, target_segment, schema, settings })`。每个插件自己打开 serializer、按映射重排、写完关闭；`IndexMerger::write` 本身不驱动增量写入器。这一层设计让「新增一种索引能力」只需实现一个插件的 merge，不必改合并器主流程。

### 第六步：写入器按新 DocId 重写数据

倒排插件读旧段的 posting，按 `get_new_doc_id(old)` 把 DocId 换成新编号，重新差分位打包写进新段；fast field 插件用 `remap` 把列值重排到新 DocId 顺序；store 插件按新 DocId 顺序搬运文档字节，重建块与偏移表。因为三路都用同一张表，同一个新 DocId 在三份文件里指向同一篇文档。若某段有删除，被删文档的旧 DocId 不在正向表里，不会被任何插件写进新段——段文件总量因此下降。

### 第七步：新段清单一次性替换

合并完成后，`SegmentUpdater` 把旧段标记为「正在合并」的 inventory 项移除、把新段登记进去，再 `save_metas` 原子替换 `meta.json`。正在运行的查询仍持有老 `Searcher`，它引用的是老段列表；新段只有在下一次 reload 后才进入搜索快照。旧段文件要等所有引用它们的 Searcher 释放、GC 判定无引用后才删。因此合并对查询是透明的：不会读到半合并状态，也不会因为文件被删而报错。

### 第八步：DocId 上限与失败模式

`MAX_DOC_LIMIT = 1 << 31`，`IndexMerger::write` 返回的 `max_doc` 不能超过它——DocId 是 `u32`，留出最高位给符号等用途。映射校验失败（重复或越界的旧 DocId）会返回 `InvalidArgument`，合并中止，老段保持不变。由于 meta 最后才换，任何中途失败都只留下孤立的新段文件，由 GC 清理——这与 commit 的原子性保证是同一套机制。

### 第九步：为什么小段堆积才触发合并

合并不是免费的：它要重写全部数据，写放大等于「合并段总字节 / 最终段字节」。若每次 commit 都合并，导入速度会被反复重写拖垮。`LogMergePolicy` 用分层 + 最小段数（8）把合并推迟到「小段足够多」时才做；`level_log_size = 0.75` 让相邻量级的段归到一层，避免把大段和小段混在一起反复重写。删除比例默认不触发合并，也是出于同样的写放大顾虑（源码自述是兼容遗留）。

### 第十步：与删除的闭环

f03 讲过删除只在 `.del` 位图里清位、`num_docs` 减一但空间不回收。合并正是这条链路的终点：`doc_ids_alive()` 跳过死文档、映射表不含它们、三路写入器不写它们、老段文件 GC 删除。`num_docs` 在合并前后保持不变（少掉的文档早已不计入），变的只是磁盘字节数与段数——这解释了为什么「删除后空间不降、合并后才降」。

<figure class="wiki-viz" data-viz="tantivy-merge-docid-remap-sequence" data-kind="sequence-diagram" data-title="merge 线程读多段写出新段再换 meta.json 的调用顺序"></figure>

## 一次操作里数据怎么变

假设待合并两段：seg_A 有 DocId 0、1、2，其中 1 已删（alive=101）；seg_B 有 DocId 0、1，都活着。合并前两段各有一份倒排、列存、行存与 seg_A 的 `.del` 文件。

1. **挑候选**：`compute_merge_candidates` 把两个小段归到同一层。默认要 8 段才合并，这里假设运维调低了 `min_num_segments` 或两段删除比例超阈值，于是它们成为 `MergeCandidate`。
2. **建读者**：`open_with_custom_alive_set` 为两段各开 `SegmentReader`，`collect_alive_bitsets()` 收集 `[Some(101), None]`。
3. **建正向映射**：`get_doc_id_from_concatenated_data()` 按段序遍历存活 DocId，产出 `[(0,0), (0,2), (1,0), (1,1)]`。数组下标 0、1、2、3 就是新 DocId；seg_A 的 DocId=1 因为位是 0，不进表。
4. **建反向表**：`DocIdMapping::new_permutation` 校验四个旧 DocId 各出现一次，建 `old_doc_id_to_new`；`mapping_type = StackedWithDeletes`，`is_trivial() = true`。
5. **写新段**：`IndexMerger::write` 按写序调四个插件。倒排把 `(0,0)` 的 posting 写成新 DocId 0、`(0,2)` 写成 1、`(1,0)` 写成 2、`(1,1)` 写成 3；列存与行存用同一张表重排。新段 `max_doc = 4`，`num_docs = 4`，没有 `.del` 文件。
6. **替换清单**：`save_metas` 把段清单从 `[seg_A, seg_B]` 换成 `[new_seg]`，opstamp 推进。老查询仍在旧段上跑；新查询 reload 后只看新段。
7. **回收**：老 Searcher 释放后，GC 删除 seg_A、seg_B 的所有文件与 `seg_A.del`。磁盘上只剩新段的四篇文档——删除掉的 seg_A DocId=1 彻底消失。

再看失败路径。若 `new_permutation` 校验时发现某个旧地址出现两次（比如两个段的 `segment_ord` 被错填成同一个值），它立刻返回 `InvalidArgument`，合并中止，老段与 meta 完全不变。若 `IndexMerger::write` 写到一半进程崩溃，磁盘上会留下几个写了一半的新段文件，但 meta 仍指向老段；重开索引时这些孤立文件被 GC 清理——这与 f02 的 commit 原子性是同一套「段先完整、meta 最后切换」机制，只是这里的「段完整」由插件各自写完自己的 serializer 保证。

还要补一个时间维度：合并线程与搜索线程可以同时工作。合并读的是老段（此时老段文件必须存在，inventory 把它们标记为「正在合并」防止 GC 误删），写的是新段文件；搜索线程只认自己 Searcher 里的老段列表。两条路径唯一的交点是 `meta.json` 的替换，而这次替换是原子的。因此用户观察到的是「某一刻搜索结果突然从老段切到新段」，不存在一个查询同时读两版的中间态。

再看排序字段场景：若索引按 `timestamp` 升序建，上述四篇文档的时间戳分别是 30、10、40、20，`Shuffled` 映射会按 10、20、30、40 排成新 DocId 0、1、2、3，顺序与上例完全不同。数值走 `Column::first()`，字符串走 `remapped_term_ord`，缺失值在升序里排最前——K 路归并保证跨段有序，而不是每段各自排序后拼接。

## 关键取舍

**整段重写 vs 原地更新。** 合并重写全部存活文档，写放大高，但换来 DocId 连续、位打包与列存高效、删除空间彻底回收。主核 `engine/db/` 的 vacuum 可以按页增量回收，写放大低，但页内会有碎片、需要 latch 保护并发。两种路线对应「读优化」与「写优化」的不同优先级。

**按段堆叠 vs 按字段重排。** `Stacked` / `StackedWithDeletes` 保留源段顺序，映射数组天然有序，写入器能走快路径；`Shuffled` 按排序字段重排，查询可以做早退与前缀优化，但 K 路归并成本高，且需要跨段全局 ordinal。是否重排由建索引时的 `sort_by_field` 决定，合并只是执行者。

**一张映射表给所有插件 vs 各插件自己算。** 共享 `SegmentDocIdMapping` 保证三路一致，代价是插件接口必须理解映射语义；若各插件自己算，容易出现「倒排按堆叠、store 按排序」的错位 bug。这是「共同依赖比各自正确更重要」的典型案例。

**延迟合并 vs 即时合并。** 默认等 8 个同层段才合并，把写放大摊薄；代价是段数多时查询慢、删除空间滞留。删除比例默认不触发合并（为兼容保留的 1.0），意味着「删了很多也不合并」是默认行为，运维必须主动调参或手动 merge。

## 边界与常见误解

- **以为合并就是把段文件拼起来**：不是。每段 DocId 都从 0 开始，必须经 `SegmentDocIdMapping` 重映射成新段全局编号，否则倒排里多个 DocId=0 会撞号。
- **以为被删文档会在合并时「再删一次」**：不会。删除早已翻位，合并时 `doc_ids_alive()` 根本不遍历死文档，它们不进映射表，被自然丢弃。
- **以为一次 commit 就会合并**：不会。`commit` 只 `consider_merge_options()`，`LogMergePolicy` 默认要 8 个同层段；删除比例默认 1.0 也不会触发。
- **以为 `StackedWithDeletes` 不是 trivial 映射**：它是。`is_trivial()` 对 `Stacked` 和 `StackedWithDeletes` 都返回 true，只有 `Shuffled` 返回 false。
- **以为排序是合并时才决定的**：不是。只有索引声明了 `sort_by_field` 才走 K 路归并；否则永远按段序堆叠。合并不凭空引入排序语义。
- **以为合并会阻塞搜索**：不会。新段写完后一次性换 meta，老 `Searcher` 继续用老段，老段文件等无引用后才 GC；不会读到半合并状态。
- **以为 DocId 可以超过 `u32`**：不能。`MAX_DOC_LIMIT = 1 << 31` 是硬上限，段超过它就不能参与合并，这是 DocId 用 32 位表达的边界。
- **以为列存字段值不需要重排**：需要。`DocIdMapping::remap` 把列值按新 DocId 顺序重排，否则同一个新 DocId 在倒排与列存里会指向不同文档。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/indexer/merger.rs` | `IndexMerger` / `MAX_DOC_LIMIT` / `write` | 合并器主流程：建映射、按写序调插件、返回新段文档数 |
| `src/indexer/merger.rs` | `get_doc_id_from_concatenated_data` / `generate_doc_id_mapping_with_sort_by_field` | 堆叠与 K 路排序归并两条建映射路径 |
| `src/indexer/doc_id_mapping.rs` | `MappingType` / `SegmentDocIdMapping` / `is_trivial` | 三种映射类型与正向地址表 |
| `src/indexer/doc_id_mapping.rs` | `DocIdMapping` / `new_permutation` / `get_new_doc_id` | 反向表、一一对应校验与按新 DocId 重排 |
| `src/indexer/log_merge_policy.rs` | `compute_merge_candidates` / `deletes_ratio` | 分层挑段、最小段数阈值与删除比例 |
| `src/indexer/segment_writer.rs` | `finalize_with_doc_id_mapping` | 手动映射模式下的段写入入口 |
| `src/index/index_meta.rs` | `SegmentMeta` / `with_max_doc` / `num_docs` | 新段元数据与文档计数 |
| `src/indexer/segment_updater.rs` | `save_metas` / `merge` | 段清单原子替换与合并调度 |

## 参考

- [tantivy 官方仓库](https://github.com/quickwit-oss/tantivy)：`src/indexer/merger.rs` 与 `doc_id_mapping.rs`，本页符号出处。
- [tantivy 的 ARCHITECTURE.md](https://github.com/quickwit-oss/tantivy/blob/main/ARCHITECTURE.md)：不可变段、合并与 DocId 设计的架构说明。
- [Lucene 的 MergePolicy 与段合并](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/index/package-summary.html)：同类分层合并策略的对照。
- [tantivy docs.rs：MergePolicy](https://docs.rs/tantivy/latest/tantivy/indexer/trait.MergePolicy.html)：合并策略的公开接口与候选段语义。

## 与主核 / AI 的关系

主核 `engine/db/` 的回收走页级 vacuum 与 freelist：页可以原地改写、按页增量回收，代价是要 latch 保护并发、页内会有碎片。tantivy 的合并走整段重写 + 全局 DocId 重映射，读端可以忽略并发、压缩手段得以保持高效，代价是写放大与「必须凑够段才划算」。两者都是「标记删除 + 延迟回收」，只是回收粒度与并发模型不同。

对 agent 工程的启示有三条。其一，**共享一张映射表比各自正确更重要**：倒排、列存、行存只要各算各的编号，就会在数据层产生难以排查的错位；让所有写入器消费同一份 `SegmentDocIdMapping`，把一致性变成接口约束。其二，**用校验守住不变量**：`new_permutation` 强制一一对应，重复的旧 DocId 在合并前就抛错，而不是等查询时才发现数据错乱。其三，**默认值要自述来源**：`del_docs_ratio = 1.0` 这种「为兼容保留、实际不触发」的默认值必须在注释里标明，否则 agent 会把它当成推荐配置，误以为删除会自动触发合并。

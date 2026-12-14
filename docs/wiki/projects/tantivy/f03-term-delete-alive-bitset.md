---
project: tantivy
feature: term-delete-alive-bitset
title: 删除按 term 落地到 alive_bitset：max_doc 不变而 num_docs 减一
page_type: feature
schema_version: 2
refs:
  - path: src/indexer/index_writer.rs
    symbols: [IndexWriter, delete_term, delete_query, compute_deleted_bitset, advance_deletes, apply_deletes]
  - path: src/indexer/delete_queue.rs
    symbols: [DeleteQueue, DeleteCursor, push, skip_to, advance]
  - path: src/query/term_query/term_query.rs
    symbols: [TermQuery, new]
  - path: src/fastfield/alive_bitset.rs
    symbols: [AliveBitSet, is_alive, is_deleted, open, write_alive_bitset, num_alive_docs]
  - path: src/index/index_meta.rs
    symbols: [SegmentMeta, DeleteMeta, num_docs, max_doc, num_deleted_docs, with_delete_meta]
  - path: src/indexer/stamper.rs
    symbols: [Stamper, stamp]
---

# 删除按 term 落地到 alive_bitset：max_doc 不变而 num_docs 减一

## 先讲个场景

你负责的搜索服务要支持「按业务 id 下线文章」。你想到 tantivy 里没有 `delete_by_id(id)` 这样的 API，只有 `delete_term(term)`，于是先给 id 字段建一个 text 字段并声明 `STRING`（不分词、整串当一个 term），把业务 id 写进去。然后你写：

```rust
writer.delete_term(Term::from_field_text(id_field, "article-1024"));
writer.commit()?;
```

再查 `article-1024`，果然搜不到了。但你看索引目录时发现：段文件一个都没少，`article-1024` 的原始字节还躺在 docstore 里，`max_doc` 也没变。你有点慌——删除到底做了什么？你甚至试着把索引目录整个复制到另一台机器，删除依然生效，说明删除状态确实写在索引里，而不是留在写入进程的内存里。

答案是：tantivy 的删除**不重写段、不挪动任何文档**，它只是在段旁边多写一份存活位图（alive bitset），把被删文档的 DocId 对应的位清掉。搜索器读倒排命中 DocId 后先查这份位图，位是 0 就跳过；只有段被合并时，这些文档才会被真正丢掉。位图的下标就是段内紧凑 DocId，所以删一篇文档的成本是一次位测试加一次位写入，与段有多大无关。

这带来两个反直觉的结果。其一，`max_doc` 表示段内「最高 DocId + 1」，删除不挪文档，所以它不变；变的是 `num_deleted_docs` 与 `num_docs = max_doc - num_deleted_docs`，后者立刻减一。其二，磁盘占用不会下降：倒排、行存、列存文件一个字节没少，只是多了一份 `.del` 位图——空间要等合并才回收。这一页就是把「`delete_term` → 编译成查询 → 逐段匹配 → 清位 → 写 `.del` 文件 → 合并时回收」这条链接起来，顺便说清楚为什么「删除按值而非按 id」是 tantivy 的自然结果，而不是疏忽。

## 一句话职责

`delete_term(term)` 把 term 包装成 `TermQuery::new(term, IndexRecordOption::Basic)`，编译成不打分权重后连同 `Stamper` 给的 opstamp 塞进 `DeleteQueue`；每个段在需要时由 `compute_deleted_bitset` 重放删除游标，把命中文档的位从 `BitSet` 里 `remove`，写成带 commit_opstamp 的 `.del` 文件；`AliveBitSet::is_alive(doc)` 决定搜索时该 DocId 是否跳过，`num_docs = max_doc - num_deleted_docs` 则让删除立刻反映在计数上。

## 机制是什么

### 它解决什么

**第一，删除必须便宜。** 不可变段的核心假设是「落盘后只读」。若删除一篇文档就要重写整个段，高频删除会把导入吞吐全部吃掉。tantivy 的做法是把删除表达成一份位图：段内有 `max_doc` 个紧凑 DocId，位图就开 `max_doc` 位，删谁就清谁那一位。`AliveBitSet::is_alive(doc)` 一次位测试，`is_deleted(doc)` 就是它的取反，成本几乎为零。

**第二，删除必须有时序。** 用户连续做「加 A → 删 A → 加 A」时，第二次加的 A 不能被第一次删除误伤。`Stamper` 给每次 add 和 delete 都发单调 opstamp，`compute_deleted_bitset` 的核心判断 `doc_opstamps.is_deleted(doc_matching_delete_query, delete_op.opstamp)` 保证「删除只影响 opstamp 小于自己的文档」。号码是全局的、跨 add/delete 共用，所以时序不需要额外数据结构。

**第三，删除必须广播到所有段。** 一个 term 可能出现在多个段里，而且段是在删除之后才创建的也可能包含这个 term。`delete_term` 并不立刻扫所有段——它只是往 `DeleteQueue` 里压一条操作，每个 worker/段在处理自己的文档批次时，用 `DeleteCursor::skip_to(batch[0].opstamp)` 把游标推到合适位置，之后逐条重放。这也是删除比单段写入贵的原因：同一条删除会被每个段各自消费一次。

<figure class="wiki-viz" data-viz="tantivy-term-delete-alive-bitset-steps" data-kind="step-machine" data-title="delete_term 从解析 term 到翻位写 .del 文件的全过程"></figure>

### 它为什么值得单独讲

删除是 tantivy 里最容易和「关系型数据库行删除」混淆的机制：后者把行标记为删除并靠 MVCC 控制可见性，前者把删除**编译成查询**、按段重放、结果写进位图。它没有主键概念，`delete_term` 的语义是「删掉所有含这个 term 的文档」——如果 term 不唯一，就是一批；如果字段没索引，term 根本匹配不到任何文档，删除静默无效。理解这一点，才能解释「删除为什么按值而非按 id」以及「为什么没有主键概念」。

### 它不解决什么

- **不回收磁盘空间。** 删除只翻位，段文件字节不变；空间要靠 `LogMergePolicy` 触发合并才回收。默认 `DEFAULT_DEL_DOCS_RATIO_BEFORE_MERGE = 1.0` 意味着删除比例不会触发合并（为向后兼容保留）。
- **不保证删除即时可见。** 和删除一样，删除后的段清单变化要经过 commit 与 reader reload；未 commit 的删除只在队列里。
- **不提供唯一主键。** `delete_term` 删的是所有匹配 term 的文档；要做「按 id 删一篇」，得自己保证 id 字段的值唯一、成 term。
- **不在删除时重写 docstore。** 被删文档的原始 JSON 仍在 store 文件里；只有合并时新段不携带这些文档，旧文件才会被 GC 删掉。

### 上下游是谁

- **上游**：用户的 `delete_term(term)` / `delete_query(query)`；`Stamper` 分配 opstamp；`TermQuery` / `BooleanWeight` 提供匹配能力。
- **下游**：`DeleteQueue` 存放操作序列，`DeleteCursor` 供各 worker/段重放；`compute_deleted_bitset` 产出 `BitSet`，`write_alive_bitset` 落成 `.del` 文件；`AliveBitSet` 供搜索期过滤。
- **邻居**：`SegmentMeta::with_delete_meta(num_deleted_docs, opstamp)` 更新段元数据；`IndexMerger::collect_alive_bitsets` 在合并时读取位图；`LogMergePolicy::deletes_ratio` 看删除比例决定是否合并。

## 数据结构长什么样

### alive_bitset 是一位一文档的位图

`AliveBitSet` 只有两个字段：`num_alive_docs: usize` 与 `bitset: ReadOnlyBitSet`。它存的是**存活**文档，而不是删除文档——`is_alive(doc)` 直接 `bitset.contains(doc)`，`is_deleted(doc)` 取反。`AliveBitSet::open(bytes)` 从 `OwnedBytes` 打开，`write_alive_bitset(&bitset, writer)` 把一份 `BitSet` 序列化出去；注意它不负责 `terminate()`，调用方自己关 writer。

位图的下标就是段内紧凑 DocId：段内文档按 `[0, max_doc)` 连续编号，所以删 DocId=7 只需清第 7 位，不需要任何查找。`AliveBitSet::num_alive_docs()` 返回位数，`space_usage()` 返回字节数——对一个一百万文档的段，位图只有约 125 KB。

<figure class="wiki-viz" data-viz="tantivy-term-delete-alive-bitset-array" data-kind="array-segments" data-title="alive_bitset 中每个段内 DocId 占一位的布局"></figure>

### DeleteQueue 是带游标的块链表

`DeleteQueue` 内部是 `Arc<RwLock<InnerDeleteQueue>>`，删除操作先写进 `writer: Vec<DeleteOperation>`，`flush()` 时 `std::mem::take` 拿走整批，做成一个只读 `Block { operations, next }` 挂到链表尾。`cursor()` 从最后一块的末尾开始——注释明确写着「过去的删除操作访问不到」，新游标只能看到创建之后的操作。每个 worker 拿一份 `DeleteCursor { block: Arc<Block>, pos: usize }`，用 `advance()` 前进、`get()` 看当前项（不推进）、`skip_to(target_opstamp)` 循环 `advance` 到当前项 opstamp ≥ 目标值。

这种设计让多个段能并发重放同一份删除流：队列只追加、游标只读，不需要给每段复制一份删除列表。代价是老操作要等所有引用它的游标都释放才能 GC。

### DeleteMeta 把删除绑到段上

`DeleteMeta { opstamp, num_deleted_docs }` 挂在 `SegmentMeta` 的 `tracked.deletes` 上。`num_docs()` 的计算是 `max_doc() - num_deleted_docs()`：删完一篇，`max_doc` 仍是段内最高 DocId + 1（文档字节还在原位），`num_deleted_docs` 变 1，于是 `num_docs` 减一。`delete_opstamp()` 返回这份删除的 opstamp，`with_delete_meta(num_deleted_docs, opstamp)` 生成带删除元信息的新段。删除文件名也带这个号码——`SegmentMeta::relative_path(SegmentComponent::Delete)` 拼出 `.<commit_opstamp>.del`，所以同一段的多版删除可以共存，重开时按 opstamp 选最新。

### TermQuery 是删除的「匹配器」

`delete_term` 内部 `TermQuery::new(term, IndexRecordOption::Basic)`，再 `delete_query(Box::new(query))`。`TermQuery` 是最简单的查询：它不打分，只找含这个 term 的文档。`delete_query` 里 `query.weight(EnableScoring::disabled_from_schema(...))` 把查询编译成不打分权重，装进 `DeleteOperation { opstamp, target: weight }`。权重是可重放的——`compute_deleted_bitset` 里用 `target.for_each_no_score(segment_reader, ...)` 逐段推进命中文档。这正是「删除编译成查询」的字面含义：删的是查询匹配集，而不是某个主键。

### 删除流的三层对象关系

把删除从用户调用到搜索期过滤串起来，一共三层对象。最外层是 `DeleteOperation`，它只记录「opstamp + 编译好的权重」；中间层是 `DeleteQueue` 与 `DeleteCursor`，前者存所有操作、后者让每个消费方记住自己读到哪；最内层是每段自己的 `.del` 文件（`write_alive_bitset` 写出的 `ReadOnlyBitSet`），搜索器打开段时把它加载成 `AliveBitSet`。三层各有清晰边界：`DeleteOperation` 不认识段，`DeleteCursor` 不认识 term，`AliveBitSet` 不认识删除操作——它只知道哪些 DocId 还活着。

这种分层带来一个重要性质：删除操作可以早于段存在。用户在 commit 之前先删一个 term、再 add 一篇含这个 term 的文档，删除会先入队列；新段 finalize 时 `apply_deletes` 用 `DocToOpstampMapping::WithMap` 比较两篇文档的 opstamp，判断新文档的插入晚于删除，于是它存活。反过来若先 add 再 delete，号码大小相反，新文档就被清位。整个判断不依赖任何「段创建时间」字段，只靠 opstamp。

### 位图为什么不做成压缩格式

`AliveBitSet` 的底是 `ReadOnlyBitSet`，`is_alive` 是内联的一次 `contains`。它没有用位打包以外的压缩，原因和 fast field 一样：DocId 稠密且小，位图本身已经极省空间（一百万文档约 125 KB），再压缩反而会让「判断一位」变成「先解压一块」，拖慢搜索热路径。`space_usage()` 直接返回 `bitset().num_bytes()`，运维能一眼看出删除文件占多少。代价是位图大小与 `max_doc` 成正比而不是与删除数成正比：只删一篇也要写一份覆盖全段的位图——这正是「小段删除不划算、合并才回收」的经济学根源。

## 怎么实现的

### 第一步：delete_term 把 term 变成不打分查询

`IndexWriter::delete_term(&self, term: Term) -> Opstamp` 的第一行是 `TermQuery::new(term, IndexRecordOption::Basic)`，然后 `self.delete_query(Box::new(query))`。它有一个向后兼容的宽容处理：若 term 对当前索引无效（字段不存在、类型不对），`delete_query` 返回错误，但 `delete_term` 用 `unwrap_or_else(|_| self.stamper.stamp())` 吞掉错误、只返回一个 opstamp。所以「删一个不存在字段的 term」不会报错——这是自述的兼容行为，调用方若想发现错误得自己检查字段。

`delete_query` 本身是 `#[doc(hidden)]`：它先 `query.weight(EnableScoring::disabled_from_schema(&self.index.schema()))` 编译权重，再从 `Stamper` 取 opstamp，把 `DeleteOperation { opstamp, target: weight }` 推进 `DeleteQueue`。注意这里取号码在编译权重之后，因此 opstamp 反映的是删除操作入队的时刻，不是用户开始构造查询的时刻。

### 第二步：删除进队列，不立刻作用到段

`DeleteQueue::push` 只是 `write()` 锁住内部 writer 然后 `push(delete_operation)`，没有段扫描、没有位图更新。队列里的操作要等到段被处理时才被重放，触发点有两处：worker 在 `index_documents` 前用 `delete_cursor.skip_to(batch[0].opstamp)` 准备游标；段 finalize 后 `apply_deletes(&segment, &mut delete_cursor, &doc_opstamps)` 计算这份新段的删除位图；commit 时 `advance_deletes` 处理已存在段上的新删除。删除的可见性与新文档一样，都要经过 commit。

### 第三步：重放时按 opstamp 过滤，保证时序

`compute_deleted_bitset` 是整个删除机制的核心。循环 `while let Some(delete_op) = delete_cursor.get()`，先 `if delete_op.opstamp > target_opstamp { break; }`，再用 `for_each_no_score(segment_reader, &mut |docs| ...)` 拿匹配文档，对每个 `doc` 检查 `doc_opstamps.is_deleted(doc, delete_op.opstamp)`，条件成立才 `alive_bitset.remove(doc)` 并置 `might_have_changed = true`，最后 `delete_cursor.advance()`。

这里的 `DocToOpstampMapping` 有两种形态。`WithMap(doc_opstamps)` 用于新段：每篇文档有自己的 opstamp，`is_deleted(doc, delete_opstamp)` 判断「该文档的插入号码 < 删除号码」；`None` 用于已提交段：文档 opstamp 对当前 writer 不可见，删除无差别作用于段内所有匹配文档。前者让「同一次 commit 内先加后删」也正确，后者避免了对旧段保留每篇文档的号码。

### 第四步：新段上的删除走 apply_deletes 早退路径

`apply_deletes` 一开头 `if delete_cursor.get().is_none()` 就返回 `None`——队列里没有删除操作，连段都不用重新打开。有的话取 `doc_opstamps` 的最大值当 `max_doc_opstamp`，开一个 `BitSet::with_max_value_and_full(max_doc)`（全 1 = 全部存活），用 `WithMap` 重放。返回的 `Option<BitSet>` 只有 `may_have_deletes` 为真时是 `Some`。`SegmentWriter::finalize` 拿到它后交给 `SegmentEntry::new(meta, delete_cursor, alive_bitset_opt)`——注意此时位图还在内存里，并没有写 `.del` 文件。

### 第五步：已提交段上的删除走 advance_deletes，写 .del 文件

`advance_deletes(segment, segment_entry, target_opstamp)` 处理已有段。它有两道早退：`segment_entry.meta().delete_opstamp() == Some(target_opstamp)` 说明已经更新到同一号码；`alive_bitset().is_none() && delete_cursor().get().is_none()` 说明这段与上次状态之间没有任何删除。两道都不成立才 `SegmentReader::open(&segment)`，把已有 alive bitset 克隆出来（没有就 `BitSet::with_max_value_and_full(max_doc)`），用 `DocToOpstampMapping::None` 重放删除，再与段原有的 alive bitset `intersect_update`——这一步合并了「之前写入时的删除」与「这次新增的删除」。

写文件的条件很精确：`num_deleted_docs = max_doc - alive_bitset.len()`，只有当它大于 `num_deleted_docs_before` 时才 `segment.with_delete_meta(num_deleted_docs, target_opstamp)`，打开 `SegmentComponent::Delete` 写文件，`write_alive_bitset(&alive_bitset, ...)` 后 `terminate()`。若删除操作匹配到的文档早已被之前的删除覆盖，位图没变化，就不写新文件——避免无意义的磁盘写。

### 第六步：搜索期只翻一位就跳过

`AliveBitSet::is_alive(doc)` 是 `#[inline]` 的 `self.bitset.contains(doc)`，一次位测试。搜索路径拿到倒排命中的 DocId 后查这份位图：位为 0 就跳过这篇文档，不进入收集器。`iter_alive()` 则按位序产出存活 DocId，合并时用。`num_alive_docs` 在 `open` 时由 `bitset.len()` 算好，展示统计不必每次扫位图。

### 第七步：删除对计数的影响

一次删除后，`SegmentMeta::max_doc()` 不变（段内文档字节还在），`num_deleted_docs()` 加一，`num_docs() = max_doc - num_deleted_docs` 减一。搜索器展示的文档总数是各段 `num_docs` 之和，所以用户马上能看到命中数变少。但磁盘占用不变：`docstore`、`postings`、`fastfields` 都没动，只多了一份 `.del` 位图文件。要真正回收，得等合并。

### 第八步：多个段各自持有一份删除文件

`delete_term` 的 term 若出现在多个段，每个段都要重放同一条删除操作，各自生成自己的 `.del` 文件。文件名里嵌着 `commit_opstamp`（`relative_path` 拼出 `.<opstamp>.del`），所以同一段在不同 commit 上的删除可以共存，重开时取最新 opstamp 的那份。`DeleteCursor` 可以被任意多个 worker clone，正是为了支持这种「一次删除、多段重放」的广播语义。

### 第九步：删除与合并的交接

合并开始时，`IndexMerger::collect_alive_bitsets()` 收集每段的 alive 位图；`get_doc_id_from_concatenated_data()` 用 `reader.doc_ids_alive()` 只遍历存活 DocId，生成 `new_doc_id_to_old_doc_addr` 映射，映射类型依据是否有删除选 `StackedWithDeletes` 或 `Stacked`。于是被删文档不会进入新段，新段 DocId 从 0 连续重排——这就是「删除后空间要等合并才回收、合并同时完成 DocId 重映射」的连接点（详见 f04）。

### 第十步：常见失败模式

**字段没索引，删除静默无效。** 删除编译成 `TermQuery`，它只在倒排里找 term；字段 `is_indexed()` 为 false 时根本没有 posting，匹配集为空，不会有人报错。

**删除写错 term 的值。** `STRING` 字段把整串当一个 term，`Term::from_field_text(id_field, "article-1024")` 才能匹配；若字段用了默认 `TEXT` 分词器，"article-1024" 可能被切成多个 term，删除就对不上。

**删除未 commit 就关 writer。** 删除只在队列里，`drop` 不会替你 commit；重开索引时删除丢失。这与 add 的语义一致——一切以 commit 为准。

<figure class="wiki-viz" data-viz="tantivy-term-delete-alive-bitset-diff" data-kind="state-diff" data-title="删除前后 num_docs 与 max_doc 的不同变化"></figure>

## 一次操作里数据怎么变

假设段 seg_A 有 5 篇文档（DocId 0–4），业务 id 分别是 `a1..a5`，`max_doc = 5`、`num_deleted_docs = 0`、`num_docs = 5`：

1. **发起删除**：`delete_term(Term::from_field_text(id_field, "a3"))` 包装成 `TermQuery(IndexRecordOption::Basic)`，`delete_query` 编译成不打分权重，`Stamper` 给 opstamp 7，操作压入 `DeleteQueue`。此刻 seg_A 的位图和元数据完全没变。
2. **commit 触发 advance_deletes**：`advance_deletes(seg_A, entry, 7)` 发现段上次 delete_opstamp 不是 7、且队列里有操作，打开 `SegmentReader`，从已有全 1 位图克隆出 `BitSet`（若无则新建）。
3. **重放匹配**：`compute_deleted_bitset` 用 `for_each_no_score` 在段里找 term "a3" 的命中文档，得到 DocId 2。检查 `DocToOpstampMapping::None`（旧段），`doc_opstamps.is_deleted(2, 7)` 为真，执行 `alive_bitset.remove(2)`，位图现在是 `111011`（第 2 位从 1 变 0）。游标 `advance()`。
4. **写 .del 文件**：`alive_bitset.len()` 变成 4，`num_deleted_docs = 5 - 4 = 1 > 0`，于是 `seg_A.with_delete_meta(1, 7)` 生成新元数据，文件名变成带 opstamp 7 的 `.del`，`write_alive_bitset` 写出位图。段的主数据文件一个字节没动。
5. **更新计数**：`num_docs() = max_doc() - num_deleted_docs() = 5 - 1 = 4`。搜索器展示总数从 5 变 4；查 "a3" 命中 DocId 2，被 `is_alive(2) == false` 过滤，结果是空。
6. **等待合并**：磁盘占用仍是 5 篇文档 + 一份位图。直到 `LogMergePolicy` 选中 seg_A 参与合并，`IndexMerger` 用 `doc_ids_alive()` 跳过 DocId 2，新段只有 4 篇文档、DocId 从 0 重排到 3，旧 `.del` 文件与旧段文件在 GC 时删除。

再看同一次 commit 内「先加后删」的时序。用户 add 一篇 id="a6" 得到 opstamp 8，接着 delete_term("a6") 得到 opstamp 9，然后 commit。`apply_deletes` 拿到这篇文档的 opstamp 8，`DocToOpstampMapping::WithMap` 判断 `8 < 9` 成立，清掉它的位；若顺序反过来（先删 opstamp 8、后加 opstamp 9），`9 < 8` 不成立，新文档存活。号码是唯一依据，不靠执行顺序的猜测。

再补一个容易忽略的操作细节：`apply_deletes` 与 `advance_deletes` 虽然都调用 `compute_deleted_bitset`，但传入的 `target_opstamp` 不同。前者用于新段，取的是这批文档中最大的 opstamp（即「段创建前的所有删除都作用」）；后者用于旧段，取的是本次 commit 的 opstamp（即「把旧段推进到这次提交」）。两个入口共用同一个重放函数，只是目标号码和 `DocToOpstampMapping` 形态不同——这是 tantivy 删除代码里最值得记住的复用点。

还有一个排障线索：`DeleteQueue::cursor()` 从最后一块的末尾开始，注释明确写着「过去的删除操作访问不到」。这意味着 worker 若在某条删除入队之后才启动，它不会重放到那条旧删除——但这不会造成漏删，因为那些删除早已体现在它们当时所在段的 `.del` 文件里，新 worker 只需处理自己创建的新段。理解这一点，才不会被「游标看不到旧操作」吓到。

## 关键取舍

**位图过滤 vs 原地删除。** 位图方案让删除只花一位、不碰主数据文件，代价是每次搜索命中后多一次位测试、磁盘空间要等合并才回收。原地删除（主核 `engine/db/` 的 MVCC + 页内标记）能立即回收行槽、可见性由事务快照表达，但每行要带事务号、页要支持并发修改。

**删除编译成查询 vs 按主键查行。** 前者复用整套查询执行器（term、范围、布尔、模糊都能当删除条件），表达能力极强；代价是没有 O(1) 主键删除，用户必须自己保证 id 字段成唯一 term，而且删除成本与匹配文档数成正比。

**opstamp 定序 vs 版本号字段。** 全局单调号码同时表达插入与删除的先后，不需要每段存「每篇文档的版本」；代价是号码必须由单点 `Stamper` 发放（`fetch_add` 原子操作），且旧段上的删除只能无差别作用（`DocToOpstampMapping::None`）。

**多段广播 vs 全局删除索引。** 同一删除被每段各自重放，避免维护一份全局映射；代价是段数越多删除越贵，且每条删除要在每个段的 `.del` 文件里留一份副本。

## 边界与常见误解

- **以为删除会回收磁盘空间**：不会。`max_doc` 不变、主数据文件不动，只多一份 `.del` 位图；空间要等合并、`doc_ids_alive()` 跳过被删文档后才回收。
- **以为 tantivy 有主键删除 API**：没有。`delete_term` 删的是「所有匹配 term 的文档」，要靠业务保证 id 成唯一 term；字段没索引时删除静默无效，`delete_term` 的兼容分支连错误都吞掉。
- **以为删除后 `max_doc` 会减一**：不会。`max_doc` 是段内最高 DocId + 1，文档字节还在原位；减的是 `num_deleted_docs` 对应的 `num_docs`。
- **以为删除只作用在一个段**：会广播到所有命中段，每段各自重放并写自己的 `.del` 文件，文件名里嵌 commit_opstamp。
- **以为同一次 commit 里「先加后删」会误删后加的文档**：不会。`DocToOpstampMapping::WithMap` 用每篇文档的 opstamp 与删除 opstamp 比较，`9 < 8` 不成立时新文档存活。
- **以为 `.del` 文件每次删除都重写**：不是。`advance_deletes` 只在 `num_deleted_docs` 真的增加时才写新文件；若删除命中的是已被删的文档，位图没变化就不写。
- **以为 `AliveBitSet` 存的是删除标记**：存的是**存活**标记。`is_alive(doc)` 为真才保留，`is_deleted(doc)` 是它的取反；读代码时别把 `bitset.remove(doc)` 理解成「从删除集合里移除」。
- **以为删除立刻对搜索可见**：不对。删除与 add 一样要 commit，且已打开的 reader 还要 reload 才换搜索器快照。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/indexer/index_writer.rs` | `delete_term` / `delete_query` / `compute_deleted_bitset` | term 包装成查询、入删除队列、按 opstamp 重放清位 |
| `src/indexer/index_writer.rs` | `advance_deletes` / `apply_deletes` | 已提交段与新段两条删除落地路径 |
| `src/indexer/delete_queue.rs` | `DeleteQueue` / `DeleteCursor` / `skip_to` | 删除操作的块链表与多段共享游标 |
| `src/query/term_query/term_query.rs` | `TermQuery` | 删除用的不打分 term 匹配器 |
| `src/fastfield/alive_bitset.rs` | `AliveBitSet` / `is_alive` / `write_alive_bitset` | 存活位图的读写与搜索期过滤 |
| `src/index/index_meta.rs` | `SegmentMeta` / `DeleteMeta` / `num_docs` / `with_delete_meta` | 删除计数、opstamp 与 `.del` 文件名 |
| `src/indexer/stamper.rs` | `Stamper` / `stamp` | 给 add 与 delete 共用单调号码 |

## 参考

- [tantivy 官方仓库](https://github.com/quickwit-oss/tantivy)：`src/indexer/` 与 `src/fastfield/alive_bitset.rs`，本页符号出处。
- [tantivy 的 ARCHITECTURE.md](https://github.com/quickwit-oss/tantivy/blob/main/ARCHITECTURE.md)：不可变段、删除位图与合并的架构说明。
- [tantivy docs.rs：IndexWriter::delete_term](https://docs.rs/tantivy/latest/tantivy/indexer/struct.IndexWriter.html#method.delete_term)：删除 API 的公开语义与兼容说明。
- [Lucene 的 delete 与 tombstone 设计](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/index/package-summary.html)：同类「标记后合并」删除模型对照。

## 与主核 / AI 的关系

主核 `engine/db/` 的行删除靠 MVCC：每行带 xmin/xmax，事务快照决定可见性，删除在事务提交后立刻对其他事务生效，但行槽要等 vacuum 才回收。tantivy 用段级位图：一位一文档、无事务快照、删除按 term 广播到段，代价是可见性要等 commit + reload、空间要等合并。两者都把「标记」与「物理回收」分开，只是标记的粒度与定序方式不同。

对 agent 工程的启示有三条。其一，**把删除表达成查询**能极大扩展能力面（任何可匹配的条件都能删），但要在 API 层明确「删的是匹配集，不是主键」，否则 agent 会写出删错一片的代码。其二，**全局单调序号是最轻的时序协议**：add 与 delete 共用 opstamp，一段代码就能判定「删除是否晚于插入」，比维护每文档版本号简单得多。其三，**区分「计数变化」与「空间变化」**：`num_docs` 减一而磁盘不变，这种语义差如果不写清楚，运维会误判删除失败而反复触发合并。

---
project: meilisearch
feature: incremental-indexing-pipeline
title: 增量索引流水线与段合并
page_type: feature
schema_version: 1
refs:
  - path: crates/milli/src/update/index_documents/mod.rs
    symbols: [IndexDocuments, execute, IndexDocumentsMethod, execute_raw]
  - path: crates/milli/src/update/index_documents/helpers/grenad_helpers.rs
    symbols: [create_sorter, sorter_into_reader, GrenadParameters]
  - path: crates/milli/src/update/index_documents/typed_chunk.rs
    symbols: [TypedChunk, write_typed_chunk_into_index, ChunkAccumulator]
  - path: crates/milli/src/update/new/merger.rs
    symbols: [merge_cbo_bitmaps, merge_and_send_docids]
---
## 一句话职责

一次文档写入被拆成「并行抽取 → 外部排序 → 按类型分块 → 与库内旧值做 del/add 归并」四段，最后落回那二十多个倒排库。

## 机制是什么

`IndexDocuments` 是写入的门面，`IndexDocumentsMethod` 决定语义：

```rust
pub enum IndexDocumentsMethod {
    /// Replace the previous document with the new one, removing all the already known attributes.
    #[default]
    ReplaceDocuments,
    /// Merge the previous version of the document with the new version, ...
    UpdateDocuments,
}
```

`execute` 只有两件事：若没有增删就早退；否则把 `Transform` 的 sorter 变成 `TransformOutput`，再交给 `execute_raw`：

```rust
let output = self.transform.take().expect("Invalid document addition state").output_from_sorter(self.wtxn, &self.progress)?;
let indexed_documents = output.documents_count as u64;
let number_of_documents = self.execute_raw(output)?;
```

真正的流水线在 `execute_raw`。它的结构是**一个抽取线程 + 一个消费循环 + 一条无界通道**：

```rust
let (lmdb_writer_sx, lmdb_writer_rx): (Sender<Result<TypedChunk>>, Receiver<Result<TypedChunk>>) = crossbeam_channel::unbounded();
```

`TypedChunk` 是分块的数据类型枚举，每个变体对应一类倒排输出：`WordDocids`、`WordPositionDocids`、`WordPairProximityDocids`、`FieldIdFacetStringDocids`、`GeoPoints`、`VectorPoints{...}`、`Documents`……并且有一条：

```rust
const MERGED_DATABASE_COUNT: usize = 7;
const PREFIX_DATABASE_COUNT: usize = 4;
const TOTAL_POSTING_DATABASE_COUNT: usize = MERGED_DATABASE_COUNT + PREFIX_DATABASE_COUNT;
```

这三个常量进了进度上报（`total_databases`），也就是说**要写几个库是编译期算出来的**，与 `db_name` 的库清单对应。

分块大小不是固定值，而是按线程数与输入规模算：

```rust
let default_chunk_size = 1024 * 1024 * 4; // 4MiB
let min_chunk_size = 1024 * 512; // 512KiB
let chunk_count = if current_num_threads > 2 { (current_num_threads * 3 / 4).max(2) } else { current_num_threads };
total_size.map_or(default_chunk_size, |size| (size as usize) / chunk_count).max(min_chunk_size)
```

「线程数的 3/4」这个系数留在了代码里没有任何注释解释，只能从「留 1/4 给消费侧」反推。

## 怎么实现的

四段流水线各自有明确的数据形态：

**第一段抽取。** `rayon::spawn` 里跑 `extract_and_send_grenad_chunks`，先用 `grenad_obkv_into_chunks(reader, pool_params, documents_chunk_size)` 把 obkv 按大小切成若干块，每块再并行跑各 extractor。`GrenadParameters` 只有一个方法：

```rust
pub fn max_memory_by_thread(&self) -> Option<usize> {
    self.max_memory.map(|max_memory| max_memory / rayon::current_num_threads())
}
```

——每个 sorter 的内存上限按线程数均分，`create_sorter` 还把它压到一个硬顶：

```rust
const MAX_GRENAD_SORTER_USAGE: usize = 500 * 1024 * 1024; // 500 MiB
builder.dump_threshold(memory.min(MAX_GRENAD_SORTER_USAGE));
builder.allow_realloc(false);
```

`allow_realloc(false)` 是硬约束：**允许到顶就 dump 到磁盘，不允许向上要内存**，这样「内存用量」有确定上界。

**第二段排序与归并。** `sorter_into_reader` 把 `Sorter` 写成临时文件再 mmap 回来（`as_cloneable_grenad` 的 `# Safety` 注释直说「We use memory mapping inside. So, according to the Rust community, it's unsafe.」）。mmap 让 reader 可 clone，从而能被多个线程共享读取。

**第三段落库。** `ChunkAccumulator` 负责把同类的 `TypedChunk` 攒在一起：

```rust
pub struct ChunkAccumulator {
    inner: Vec<Vec<TypedChunk>>,
}
pub fn pop_longest(&mut self) -> Option<Vec<TypedChunk>> { ... }
pub fn insert(&mut self, chunk: TypedChunk) {
    match self.inner.iter().position(|right| right.first().is_some_and(|right| chunk.mergeable_with(right))) { ... }
}
```

`mergeable_with` 判断两类 chunk 能否并组：大多数变体要求「同变体」，`VectorPoints` 还额外要求 `embedder_name` 与 `expected_dimension` 相同。消费循环用 `recv_timeout(500ms)` ——**超时就把攒得最长的组先写掉**，这是在「等更多块合批」与「不让流水线停顿」之间取的折中。

`write_typed_chunk_into_index` 按首元素分派，`Documents` 分支用 `MergerBuilder::new(KeepLatestObkv)` 做多路归并（后到的覆盖先到的），并顺手处理 `_vectors` 字段（不可解析时原样写、为空时跳过）。

**第四段与旧值归并。** `merge_and_send_docids` 走 `merge_scan_and_send_docids`，核心是 `merge_cbo_bitmaps`：

```rust
(Some(current), Some(del), add) => {
    debug_assert!(del.is_subset(&current), "del is not a subset of current, which must be impossible.");
    let output = match add {
        Some(add) => (&current - (&del - &add)) | (add - del),
        None => &current - del,
    };
    if output.is_empty() { Ok(Operation::Delete) }
    else if current == output { Ok(Operation::Ignore) }
    else { Ok(Operation::Write { bitmap: output, status: Updated }) }
}
```

`(&current - (&del - &add)) | (add - del)` 这一行是增量更新的全部语义：**先算纯删除 `del - add`（既删又加等于没删），从当前位图里减掉，再把纯新增 `add - del` 并进去**。两个减法的顺序依赖位图差集，`add` 同时出现在两侧才不会误删。`debug_assert!(del.is_subset(&current))` 声明了一条不变量：删的一定是已在的。

归一化之后只有三种结局：空则 `Delete`、没变则 `Ignore`、变了则 `Write`。`Ignore` 是性能关键——**没有实际变化的条目完全不写库**，避免 LMDB 页面脏化。

## 关键取舍

**源码事实：** `typed_chunk.rs` 里 `MERGED_DATABASE_COUNT = 7`、`PREFIX_DATABASE_COUNT = 4`、`TOTAL_POSTING_DATABASE_COUNT = 11`（前两者之和）都进了进度上报；`grenad_helpers.rs` 里 `MAX_GRENAD_SORTER_USAGE = 500 * 1024 * 1024` 与 `builder.allow_realloc(false)`；`mod.rs` 的 chunk 大小用 `(current_num_threads * 3 / 4).max(2)` 计算并夹在 4MiB 与 512KiB 之间；`ChunkAccumulator::pop_longest` 按最长组弹出，消费循环用 `recv_timeout(500ms)` 触发；`merge_cbo_bitmaps` 的公式是 `(&current - (&del - &add)) | (add - del)`，并带 `debug_assert!(del.is_subset(&current))`。

**架构推论：** 外部排序 + mmap 让一次导入的内存占用与文档总量脱钩，只与线程数、chunk 大小、sorter 上限有关；代价是临时文件 I/O 进入关键路径，`allow_realloc(false)` 之后 sorter 溢出频率由数据分布决定。

**架构推论：** `del/add` 双位图表达增量，让「替换一个词」只需两次集合运算而不必读回旧文档重算；代价是所有倒排库都必须能表达 del 与 add 两侧，`TypedChunk` 的每个变体都要配一套对应的 merge function。

**架构推论：** `Ignore` 结局让「重复导入同一批文档」近似幂等，且不产生写放大；代价是「数据其实没变」这件事只有比较后才知道，比较本身要解码旧位图。

**架构推论：** `recv_timeout(500ms)` 的 500 是硬编码的耐心值——太短则合批效果差、太多小 chunk 各写一遍库；太长则抽取慢时消费侧空转。这个数字没有注释解释，属于经验值。

**而有一处主核明显更强：** 主核 `engine/db/` 的全文模态走「不可变段 + 定期合并」的路线——`ft_index_add` 只追加新段、不改老段，`ft_merge.h` 的时序被写死成「标 MERGING → 写新段 → 标 DEAD → 回收页」四步并解释了为什么第 4 步必须在第 3 步之后（否则回滚时老段的页已被新段占用）；而 meilisearch 直接对老库做 del/add 改写，虽然快，但「改写中途失败」的正确性完全依赖 LMDB 事务，没有段级的时间点可以回退，也没有「老数据在合并前始终可读」这条保证——删除一旦提交，位图就永久薄了，只能靠 dump 恢复。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `crates/milli/src/update/index_documents/mod.rs` | `IndexDocuments` | 写入门面（wtxn + 设置差 + 进度） |
| `crates/milli/src/update/index_documents/mod.rs` | `execute` | 早退与转交 `execute_raw` |
| `crates/milli/src/update/index_documents/mod.rs` | `IndexDocumentsMethod` | 替换与合并两种写入语义 |
| `crates/milli/src/update/index_documents/mod.rs` | `execute_raw` | 并行抽取、通道、消费循环的骨架 |
| `crates/milli/src/update/index_documents/helpers/grenad_helpers.rs` | `create_sorter` | 外部排序器（含 500MiB 硬顶与禁重分配） |
| `crates/milli/src/update/index_documents/helpers/grenad_helpers.rs` | `sorter_into_reader` | sorter 落临时文件并 mmap 回读 |
| `crates/milli/src/update/index_documents/helpers/grenad_helpers.rs` | `GrenadParameters` | 每线程内存预算 |
| `crates/milli/src/update/index_documents/typed_chunk.rs` | `TypedChunk` | 按倒排类型分块的数据载体 |
| `crates/milli/src/update/index_documents/typed_chunk.rs` | `write_typed_chunk_into_index` | 按块类型写对应库 |
| `crates/milli/src/update/index_documents/typed_chunk.rs` | `ChunkAccumulator` | 同类块攒组并按最长组写出 |
| `crates/milli/src/update/new/merger.rs` | `merge_cbo_bitmaps` | del/add 与旧位图的增量归并 |
| `crates/milli/src/update/new/merger.rs` | `merge_and_send_docids` | 并行归并并向写端发位图 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)
- [Meilisearch 文档：索引与文档写入](https://www.meilisearch.com/docs/learn/indexing/indexing)
- [grenad：外部排序与归并库](https://github.com/meilisearch/grenad)
- [LMDB 设计说明](http://www.lmdb.tech/doc/)

## 与主核 / AI 的关系

写入路径是两边差别最大的地方：主核走「不可变段 + 合并」，meilisearch 走「原地 del/add 改写」。

**「del/add 双位图增量」对应主核的段级追加。** 主核 `ft_index.h` 说「写入只追加 —— 所以索引是『追加 + 定期合并』的形态」，删除靠 tombstone，`ft_merge.h` 里删的文档在合并时才物理丢弃；meilisearch 直接算差集改写旧位图，删除立即生效且立即占位。

**「外部排序 + mmap」对应主核的段内有序构建。** 主核建段时词表与 posting 必须有序（`ft_segment.h` 说字典区必须连号、读侧按连续区间二分），meilisearch 用 grenad sorter 保证同样性质。

**「`Ignore` 结局」对应主核合并时的 doc_id 唯一性检查。** 主核 `ft_merge.h` 明确「检测到重复就报 E_CORRUPT」，把「同一文档出现两次」当错误；meilisearch 用 `current == output` 判定「其实没变」并跳过写入，把重复导入当正常幂等。

**「段时序四步」对应主核的页池回收顺序。** 主核把「标 MERGING → 写新段 → 标 DEAD → 回收页」的次序写死并解释原因（回滚安全）；meilisearch 没有段这一层，只有 LMDB 事务的提交/回滚。

对 agent 工程最直接的五条启示：其一，**内存上界要用「到顶就落盘 + 禁重分配」硬约束**，别靠调参碰运气；其二，**增量更新的公式要把「既删又加」这一项显式写出来**，`del - add` 漏了就是误删；其三，**给「其实没变」一个独立结局**，它是幂等与避免写放大的唯一来源；其四，**流水线里「攒批」与「不停顿」要用超时折中**，且那个超时值必须写清依据；其五，**不可变结构的时间点比原地改写更容易回退**——代价是空间与合并成本，这笔账要在设计期算清。

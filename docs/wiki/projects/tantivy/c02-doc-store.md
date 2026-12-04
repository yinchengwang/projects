---
project: tantivy
feature: doc-store
title: 行存文档的块压缩与解压缓存
page_type: feature
schema_version: 1
refs:
  - path: src/store/writer.rs
    symbols: [StoreWriter, store_bytes, close, stack, check_flush_block]
  - path: src/store/reader.rs
    symbols: [StoreReader, get_document_bytes, DocStoreVersion, BlockCache, CacheStats]
  - path: src/store/compressors.rs
    symbols: [Compressor, ZstdCompressor]
  - path: src/store/index/skip_index.rs
    symbols: [SkipIndex, seek, LayerCursor]
---
## 一句话职责

把标记为 stored 的字段按行序列化、攒到块大小后压缩落盘，并提供「按 DocId 找到块、解压、切出文档」的取回路径。

## 机制是什么

**doc store 是行存，且明确不是给逐条取用的。** `src/store/mod.rs` 的模块文档：「The docstore is a row-oriented storage that, for each document, stores a subset of the fields that are marked as stored in the schema. The docstore is compressed using a general-purpose algorithm like LZ4.」ARCHITECTURE.md 给了使用纪律：「As a rule of thumb, if you hit the docstore more than 100 times per search query, you are probably misusing tantivy.」

**写入时是流式的，不像别的组件等 finalize。** `StoreWriter` 的结构体注释直接点明：「Contrary to the other components of `tantivy`, the store is written to disc as document as being added, as opposed to when the segment is getting finalized. The skip list index on the other hand, is built in memory.」——文档立刻压缩落盘，只有跳表索引留在内存。

**块大小默认 16K。** 模块文档：「When the buffer exceeds `block_size` (defaults to 16K), the buffer is compressed using LZ4 or Zstd and the resulting block is written to disk.」单测里的 `BLOCK_SIZE: usize = 16_384` 就是这个默认值。

**压缩算法可配，且配置随文件走。** `Compressor` 有三个变体：`None`、`Lz4`、`Zstd(ZstdCompressor)`，后两者在 feature 关闭时连变体都不存在（`#[cfg(feature = ...)]`）。`ZstdCompressor` 只有 `compression_level: Option<i32>`，注释「The compression level, if unset defaults to zstd::DEFAULT_COMPRESSION_LEVEL = 3」。

**序列化格式带版本，且版本号参与反序列化。** `DocStoreVersion` 与 `DOC_STORE_VERSION = DocStoreVersion::V2` 并存；`StoreReader` 把 `doc_store_version` 一路传给 `BinaryDocumentDeserializer::from_reader`，所以老格式能被新代码读。`DocStoreFooter::deserialize` 里若读到比 `DOC_STORE_VERSION` 更新的版本直接 `panic!`（「actual doc store version: {}, max_supported: {}」）——读太新是硬错，读太旧只是分支。

**页脚固定 28 字节，字段布局写死在注释里。** `DocStoreFooter` 的注释：「offset : 8 bytes, compressor id: 1 byte, reserved for future use: 15 bytes」，加上版本 4 字节共 28。`SIZE_IN_BYTES = 28`，另一个测试断言 `core::mem::size_of::<DocStoreFooter>() == 16`——结构体内存布局与盘上布局不同，盘上留了 15 字节保留位。

**解压缓存是 LRU，容量按块数计。** `DOCSTORE_CACHE_CAPACITY = 100`，`IndexReaderBuilder` 的默认值同源，注释「The doc store readers cache by default DOCSTORE_CACHE_CAPACITY(100) decompressed blocks.」`BlockCache` 内部是 `Mutex<LruCache>` 加两个原子计数器，`CacheStats` 可 `AddAssign` / `Sum`，`Searcher::doc_store_cache_stats()` 把所有段的统计求和。

## 怎么实现的

**攒块靠「文档偏移表 + 数据缓冲」两个 vec。** `StoreWriter` 的字段：`current_block: Vec<u8>`、`doc_pos: Vec<u32>`、`num_docs_in_current_block`、`block_size`。`store` 先 `doc_pos.push(self.current_block.len() as u32)` 记下这条文档的起始偏移，再 `BinaryDocumentSerializer::new(&mut self.current_block, schema).serialize_doc(document)` 追加字节。

**块满的判据包含偏移表的开销。** `check_flush_block` 里 `let index_len = self.doc_pos.len() * std::mem::size_of::<usize>();` 再比较 `self.current_block.len() + index_len > self.block_size`。注释「this does not count the VInt storing the index length itself, but it is negligible in front of everything else.」——把偏移表大小算进块预算，避免「数据刚好装满 + 偏移表把块撑爆」。

**刷块时偏移表跟在数据后面，末尾再写条数。** `send_current_block_to_compressor` 先 `reserve((doc_pos.len() + 1) * 4)`，把每个 `pos` 序列化到 `current_block` 尾部，再 `(self.doc_pos.len() as u32).serialize(...)`。所以一个解压后的块结构是「文档字节 ... 偏移数组 ... 条数」，读者从尾部 4 字节知道有多少条、往前推出偏移数组起点，就能算任意一条文档的 `[start, end)`。

**空块不写。** `send_current_block_to_compressor` 开头 `if self.current_block.is_empty() { return Ok(()) }`，`close` 时再刷一次尾巴并 `block_compressor.close()`。

**`stack` 是合并时的省事捷径。** 注释：「This method is an optimization compared to iterating over the documents in the store and adding them one by one, as the store's data will not be decompressed and then recompressed.」实现是先把当前块刷掉，再 `block_compressor.stack_reader(store_reader)` 直接把旧块的压缩字节搬过去。副作用在单测 `test_merge_with_changed_compressor` 里暴露：换了压缩算法后 stacking 被禁用。

**读取先过跳表定位，再过缓存，最后才解压。** `get_document_bytes` → `block_checkpoint(doc_id)` 调 `skip_index.seek(doc_id)` → `read_block(&checkpoint)`：先 `cache.get_from_cache(cache_key)`（键是 `checkpoint.byte_range.start`），未命中才 `data.slice(byte_range).read_bytes()` 再 `decompressor.decompress_block`，最后 `put_into_cache`。

**取文档用「块内相对位置」切字节。** `get_document_bytes_from_block` 里 `let doc_pos = doc_id - checkpoint.doc_range.start;` 再 `block_read_index(&block, doc_pos)?` 得到区间，`block.slice(range)`。也就是说跳表给的是「块覆盖的文档号区间」，块内再靠自己那张偏移表定位。

**跳表是多层结构，`seek` 逐层缩小范围。** `SkipIndex { layers: Vec<Layer> }`，`open` 先读一个 `Vec<VInt>` 的层结束偏移，再切片成 `Layer`。`seek(target)` 从 `cur_checkpoint = { doc_range: 0..1, byte_range: 0..first_layer_len }` 起步，每层用 `seek_start_at_offset(target, cur_checkpoint.byte_range.start)` 找 `checkpoint.doc_range.end > target` 的第一个，逐层把范围收窄。`checkpoints()` 取最后一层（最细粒度）全部列举。

**`iter` 是唯一该被批量使用的入口。** `StoreReader::iter(alive_bitset)` 在文档注释里提醒：「The `alive_bitset` has to be forwarded from the `SegmentReader` or the results may be wrong.」——因为块的文档号是连续的，但逻辑上已删除的文档仍在块里。

**版本与压缩器都从页脚恢复。** `StoreReader::open` 先 `DocStoreFooter::extract_footer`（切最后 28 字节），再 `data_and_offset.split(footer.offset as usize)` 把数据区与偏移索引区分开，`SkipIndex::open(index_data)` 打开跳表。所以「压缩器是谁」「跳表在哪」全部由页脚一处决定，不需要外部传入。

## 关键取舍

**源码事实：** `src/store/mod.rs` 里「if you hit the docstore more than 100 times per search query, you are probably misusing tantivy」与块大小 16K 的说明，以及「If the last document requested was in the same block, the reader is smart enough to avoid decompressing the block a second time, but their is no real uncompressed block* cache」这句早期注释；`src/store/writer.rs` 的 `check_flush_block` 把 `doc_pos.len() * size_of::<usize>()` 计入预算、`send_current_block_to_compressor` 把偏移表追加在数据后；`src/store/reader.rs` 的 `DOCSTORE_CACHE_CAPACITY = 100`、缓存键用 `byte_range.start`；`src/store/footer.rs` 的 28 字节布局与 `reserved for future use: 15 bytes`；`src/store/index/skip_index.rs` 的多层 `seek`。

**架构推论：** 「流式写 + 跳表留内存」把 docstore 从 finalize 的长尾里摘出来，让大段写入的内存峰值只与「当前块 + 跳表条目」相关，而不是与段大小相关。

**架构推论：** 块内自带偏移表而非全局文档偏移索引，使每个块「自描述」：解压后就地能切任意文档，读者不需要维护额外的映射。

**架构推论：** LRU 键用块起始字节偏移（物理位置）而不是块序号，省掉一层「块号到偏移」的查表，代价是点查密度低时会重用不到。

**架构推论：** 版本号写进页脚并区分「读旧」与「读新」，是一种很务实的兼容策略：向后兼容靠分支，向前兼容靠硬失败，不留「猜着读」的空间。

**而有一处主核明显更强：随机读写与缓存的一体化。** 主核 `engine/db/` 的 buffer pool 同时服务索引页、堆页与 WAL 读，缓存、淘汰、pin、刷脏是一套统一机制，且有 `pg_buffercache` 这类可观测入口；tantivy 的 docstore 缓存只服务一种块、容量按块数写死、统计只有命中/未命中两个计数，`CacheStats` 也没有暴露到任何查询接口上。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/store/writer.rs` | `StoreWriter` | 流式攒块写入器 |
| `src/store/writer.rs` | `store_bytes` | 直接写入已序列化文档字节 |
| `src/store/writer.rs` | `check_flush_block` | 数据 + 偏移表超预算即刷块 |
| `src/store/writer.rs` | `stack` | 合并时直接搬运压缩块 |
| `src/store/writer.rs` | `close` | 刷最后一块并写跳表 |
| `src/store/reader.rs` | `StoreReader` | 解压 + LRU 缓存 + 跳表定位 |
| `src/store/reader.rs` | `get_document_bytes` | 按 DocId 取原始字节 |
| `src/store/reader.rs` | `DocStoreVersion` | 文档序列化格式版本 |
| `src/store/reader.rs` | `BlockCache` | 以块起始偏移为键的 LRU |
| `src/store/reader.rs` | `CacheStats` | 命中/未命中计数（可求和） |
| `src/store/compressors.rs` | `Compressor` | None / Lz4 / Zstd 三选一 |
| `src/store/compressors.rs` | `ZstdCompressor` | 可选压缩级别（默认 3） |
| `src/store/index/skip_index.rs` | `SkipIndex` | 多层跳表索引 |
| `src/store/index/skip_index.rs` | `seek` | 逐层收窄到目标块 |
| `src/store/index/skip_index.rs` | `LayerCursor` | 单层 checkpoint 迭代器 |

## 参考

- [tantivy 源码：src/store/reader.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/store/reader.rs)
- [tantivy 源码：src/store/writer.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/store/writer.rs)
- [Lucene 的 StoredFields 与压缩块设计](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/codecs/lucene90/package-summary.html)
- [LZ4 块格式规范](https://github.com/lz4/lz4/blob/dev/doc/lz4_Block_format.md)
- [Zstandard 压缩格式文档](https://facebook.github.io/zstd/zstd_manual.html)

## 与主核 / AI 的关系

tantivy 的 docstore 与主核 `engine/db/` 的堆表都在回答「给一个行号，把整行拿回来」，但一个把压缩与缓存全做在段内，一个把页管理交给 buffer pool。

**其一，16K 压缩块 vs 8K 堆页。** 块与页都是 I/O 单位，差值在「一块装多少行」：docstore 追求压缩率（块越大压缩越好），堆页追求随机访问粒度（页越小浪费越少）。

**其二，块内偏移表 vs 页内 item 指针。** `doc_pos` 数组等价于页内的 item pointer 数组；区别是 docstore 把偏移表放进压缩块内部（跟着数据一起压），主核放在页头不压缩。

**其三，多层跳表 vs 页目录 / FSM。** `SkipIndex` 的层数随文件增长自适应，主核用固定层级的间接块；前者省元数据，后者定位路径更短。

**其四，`stack` 的零解压搬运 vs 页级拷贝。** 合并时 `stack` 直接搬压缩字节，是「压缩格式相同就不解开」的优化；主核合并索引时通常要解到元组再重写，因为页格式变了。

**其五，`DocStoreVersion` vs 页格式版本。** 两者都把版本写进文件，但 tantivy 在读者侧按版本分支反序列化，主核的旧页格式通常要求 `pg_upgrade` 显式转换。

对 agent 工程的 5 条启示：其一，**把「拿得慢」写进文档**，`100 次/查询` 这种量化提醒比「性能敏感」有用得多；其二，**块要自描述**，解压后的块自带偏移表，读者才能在不维护额外索引的情况下切任意行；其三，**缓存键用物理位置**能省一层映射，但要在注释里说明为什么不用逻辑编号；其四，**合并期不做无谓的解压-重压缩**，`stack` 这类捷径值得为它留一个 API；其五，**版本兼容分两个方向**：读旧靠分支、读新靠硬失败，别让「猜着读」成为可能。

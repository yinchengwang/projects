---
project: meilisearch
feature: inverted-index-databases
title: LMDB 倒排库族与压缩位图
page_type: feature
schema_version: 1
refs:
  - path: crates/milli/src/index.rs
    symbols: [Index, db_name, NUMBER_OF_DBS, word_docids, word_prefix_docids, word_pair_proximity_docids, word_position_docids, documents]
  - path: crates/milli/src/heed_codec/mod.rs
    symbols: [CboRoaringBitmapCodec, RoaringBitmapCodec]
  - path: crates/milli/src/lib.rs
    symbols: [DocumentId, FieldId, MAX_WORD_LENGTH]
---
## 一句话职责

`Index` 把「一个索引」实现成同一个 LMDB 环境里的一组数据库，每个库只回答一种倒排关系，值一律是压缩后的 RoaringBitmap 或 obkv 文档。

## 机制是什么

meilisearch 的检索内核没有「索引对象」这层抽象；`crates/milli/src/index.rs` 里的 `pub struct Index` 就是索引本身：一个 `heed::Env<WithoutTls>` 加一组 `Database` 字段。字段的文档注释就是它的定义，例如：

- `word_docids: Database<'static, Str, CboRoaringBitmapCodec>` —— 「A word and all the documents ids containing the word」；
- `word_prefix_docids` —— 「A prefix of word and all the documents ids containing this prefix」；
- `word_pair_proximity_docids: Database<'static, U8StrStrCodec, CboRoaringBitmapCodec>` —— 「Maps the proximity between a pair of words with all the docids where this relation appears」；
- `word_position_docids: Database<'static, StrBEU16Codec, CboRoaringBitmapCodec>` —— 「Maps the word and the position with the docids that corresponds to it」；
- `documents: Database<'static, BEU32, ObkvCodec>` —— 「Maps the document id to the document as an obkv store」。

键类型是索引契约的另一半：`Str` 表示词本身直接当键，`StrBEU16Codec` 表示「词 + 大端 u16」，`U8StrStrCodec` 表示「u8 邻近度 + 两个词」。于是「查某词在某位置的文档」不是扫一张表，而是拼一个前缀键做区间读。

库名清单集中在 `pub mod db_name`（`WORD_DOCIDS`、`EXACT_WORD_DOCIDS`、`WORD_PAIR_PROXIMITY_DOCIDS`、`WORD_POSITION_DOCIDS`、`DOCUMENTS` 等），并且有一条写死的上限：

```rust
const NUMBER_OF_DBS: u32 = 27 + Cellulite::nb_dbs();
```

`new_with_creation_dates` 里紧接着 `options.max_dbs(NUMBER_OF_DBS)`。也就是说**新增一个倒排库必须同时改 `db_name` 与这个常量**，否则打开环境时 LMDB 会直接拒绝——库的个数是编译期常量，不是运行期配置。

另一半契约在 `lib.rs` 的类型别名里：`DocumentId = u32`、`FieldId = u16`、`Position = u32`、`Attribute = u32`，以及三条长度上限 `MAX_LMDB_KEY_LENGTH = 500`、`MAX_FACET_VALUE_LENGTH = MAX_LMDB_KEY_LENGTH - 32`、`MAX_WORD_LENGTH = MAX_LMDB_KEY_LENGTH / 2`。倒排键的长度上限不是随手定的，它由 LMDB 的键长推出来，超过的文档词在分词阶段就被丢弃。

## 怎么实现的

值的编码是 `CboRoaringBitmapCodec`（`crates/milli/src/heed_codec/roaring_bitmap/`）。它自己的注释把取舍写得很直白：

```rust
/// This is the limit where using a byteorder became less size efficient
/// than using a direct roaring encoding, it is also the point where we are able
/// to determine the encoding used only by using the array of bytes length.
pub const THRESHOLD: usize = 7;
```

三条分支构成整套设计：

1. **元素数 ≤ 7**：逐个写 `NativeEndian` u32，不写 RoaringBitmap 头，因为头本身就要占这么多字节；
2. **元素数 > 7**：走 `roaring.serialize_into(writer)`，带完整位图头；
3. **解码**：`deserialize_from` 只看 `bytes.len()` —— 小于等于「阈值乘四字节」就按整数数组解，否则按 `RoaringBitmap::deserialize_unchecked_from` 解。

第三条是支点：**编码方式由字节长度隐式决定**，既不需要 tag 字节，也不需要格式版本号。代价是「8 个以上元素时位图必须真的更省」，所以同一个阈值也被 `serialized_size` 复用去预估落盘尺寸。

另有一条 `intersection_with_serialized`：短编码直接在字节上逐 u32 判 `other.contains(integer)`，长编码走 `intersection_with_serialized_unchecked`，避免为了求交先把整张位图解码成堆对象再算。

写入顺序由 `update/index_documents/typed_chunk.rs` 的 `write_typed_chunk_into_index` 决定：它按 `TypedChunk` 的首个变体分支（`TypedChunk::Documents(_)` 走 obkv 合并，其余分支各写对应的倒排库），同批多个 chunk 先用 `mergeable_with` 判断能否合并，再落库。读侧由 `Index::search` 把 `rtxn`、`fields_ids_map`、`index_uid` 一并塞进 `Search::new`，之后所有读取都通过 `SearchContext` 复用同一批数据库句柄与缓存。

## 关键取舍

**源码事实：** `crates/milli/src/index.rs` 的 `Index` 字段注释把每个库的语义写死（`word_docids` 是「A word and all the documents ids containing the word」），`NUMBER_OF_DBS = 27 + Cellulite::nb_dbs()` 与随后的 `options.max_dbs(NUMBER_OF_DBS)` 把库数变成常量；`CboRoaringBitmapCodec::THRESHOLD = 7` 及其注释说明「字节长度同时表达编码方式」；`lib.rs` 用 `MAX_WORD_LENGTH = MAX_LMDB_KEY_LENGTH / 2` 把词长上限绑到 LMDB 键长上。

**架构推论：** 用「一组库各管一种关系」换取查询侧的前缀区间读——每种关系都能用键前缀精确定位，不必在同一条记录里塞多种关系再过滤；代价是元数据面变宽，库的增删要同步改常量。

**架构推论：** 长度即格式让解码零分支成本，但也意味着**格式对长度分布敏感**：一旦某类词条的 posting 普遍落在 8 个附近，两种编码会在同一长度上反复切换，压缩率取决于真实数据而非设计。

**架构推论：** 词长上限从存储约束反推，把「超长词」问题前移到分词阶段丢弃，避免了键长溢出这类运行时错误；代价是超长 token 无法按原样检索。

**而有一处主核明显更强：** 主核 `engine/db/` 的全文模态把「段」做成显式物理结构（`FtSegment` 的段头记录 `doc_count` / `total_len` / `dict_start` / `post_start`），一个段内字典区与倒排区的页边界固定、可校验、可回收；meilisearch 的倒排库族没有这层边界——库之间靠 `db_name` 的命名约定维系，没有任何元数据声明「这个库属于哪个索引版本」，于是版本迁移只能靠 `main` 库里的 `version` 键与升级任务兜底。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `crates/milli/src/index.rs` | `Index` | 一个索引即一个 LMDB 环境加一组倒排库 |
| `crates/milli/src/index.rs` | `db_name` | 27 个库的库名常量清单 |
| `crates/milli/src/index.rs` | `NUMBER_OF_DBS` | 打开环境时的 `max_dbs` 上限 |
| `crates/milli/src/index.rs` | `word_docids` / `word_prefix_docids` | 词与词前缀到文档位图 |
| `crates/milli/src/index.rs` | `word_pair_proximity_docids` / `word_position_docids` | 邻近度、位置两类复合键倒排 |
| `crates/milli/src/index.rs` | `documents` | 文档号到 obkv 正文 |
| `crates/milli/src/heed_codec/mod.rs` | `CboRoaringBitmapCodec` / `RoaringBitmapCodec` | 条件位图编码与纯位图编码 |
| `crates/milli/src/lib.rs` | `DocumentId` / `FieldId` / `MAX_WORD_LENGTH` | id 宽度与倒排键长上限 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)
- [Meilisearch 官方文档：索引与设置](https://www.meilisearch.com/docs/learn/configuration/settings)
- [LMDB 设计说明](http://www.lmdb.tech/doc/)
- [RoaringBitmap 论文与实现](https://roaringbitmap.org/)
- [heed：LMDB 的 Rust 封装](https://github.com/meilisearch/heed)

## 与主核 / AI 的关系

主核（`engine/db/`）的全文模态与这里在「倒排到底该拆成几层」上路径不同，但都收敛到同一个结论：**倒排的每一层都必须是可直接区间读的有序结构**。

**「一组库各管一种关系」对应主核 `ft_segment` 的字典区 + 倒排区两段式。** 主核把词表与 posting 分成两个连续区间，`FtSegment` 的段头显式记录 `dict_start` / `dict_count` / `post_start` / `post_count`；meilisearch 把每种关系单独开库，靠 `db_name` 命名而非段头字段来定位。差别在主核的边界**可校验可回收**（页池按连续块发放），meilisearch 的边界只有命名。

**「长度即编码格式」对应主核 `bm25.h` 里钉死的参数。** 主核把 `FT_BM25_K1` / `FT_BM25_B` 写成宏并注明「钉死，不做成可配置」；meilisearch 把压缩阈值钉成 `THRESHOLD = 7` 并让字节长度同时承担格式标识。两者都是「用常量换掉一层可配置性」。

**「键长上限反推词长上限」对应主核 `FT_MAX_TOKEN_LEN = 64`。** 主核分词器的注释明确说超长词「截断保留前段」，并解释分词规则是索引格式的一部分；meilisearch 的 `MAX_WORD_LENGTH` 是同一类前移约束。

**「写入按 TypedChunk 分支落库」对应主核的 `ft_index_add` 只追加新段。** 主核写入不改老段，靠段合并收敛；meilisearch 直接改写 27 个库，靠 LMDB 事务保证原子性。

对 agent 工程最直接的五条启示：其一，**一索引多用例时，把「一种关系一个库」当成默认结构**，键里编码复合维度而不是加索引列；其二，**编码格式可以靠长度区分，但阈值必须是单一常量并写清理由**；其三，**键长上限要从存储引擎反推并前移到解析阶段**，不要在写入时才发现溢出；其四，**库的增删要与一个显式计数常量同改**，否则环境打开就失败；其五，**求交要在序列化形态上做**，解码再算会把位图的优势抹平。

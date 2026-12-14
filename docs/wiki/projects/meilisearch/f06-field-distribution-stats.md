---
project: meilisearch
feature: field-distribution-stats
title: 字段分布统计：每字段一份文档计数，边写边累计与全量重算
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/lib.rs
    symbols: [FieldDistribution, DocumentId, FieldId]
  - path: crates/milli/src/index.rs
    symbols: [FIELD_DISTRIBUTION_KEY, put_field_distribution, field_distribution]
  - path: crates/milli/src/update/new/extract/documents.rs
    symbols: [DocumentExtractorData, field_distribution_delta, Extractor, process]
  - path: crates/milli/src/update/new/indexer/extract.rs
    symbols: [field_distribution, saturating_add_signed, retain]
  - path: crates/milli/src/update/new/reindex.rs
    symbols: [field_distribution]
  - path: crates/milli/src/vector/error.rs
    symbols: [PossibleEmbeddingMistakes]
---

# 字段分布统计：每字段一份文档计数，边写边累计与全量重算

## 先讲个场景

你给一批文档建索引，每篇文档有不同的字段：有的有 `title`，有的多了个 `brand`，有的带了 `_geo` 坐标。你想知道「索引里到底哪些字段出现过、各出现在多少篇文档里」——这个信息看起来简单，却在两个地方派上用场：一是检测「用户是不是把 `_vectors` 拼错成了 `_vector`」这类向量字段错误，二是在设置变更或版本升级后重建索引统计。

如果你以为字段分布是一张「按数字/字符串/地理类型分别计数」的表，那会读错源码。真实的 `FieldDistribution` 类型别名只有一行：`BTreeMap<String, u64>`——键是字段名字符串，值是「多少篇文档含这个字段」。没有类型分桶，没有值分布直方图，地理字段也只是两个保留名 `_geo` 与 `_geojson` 的普通计数项。类型信息属于分面索引与列存，不属于这张分布表。

这一页讲清楚这张表怎么维护：正常写入时怎么「边写边累计」，删除与更新怎么只改 delta，多线程抽取的 delta 怎么归并，以及为什么仍保留一条全量重算路径。读完你会明白：为什么字段分布的维护几乎零额外扫描，以及为什么它不是过滤查询的快速返回依据。

## 一句话职责

`FieldDistribution = BTreeMap<String, u64>` 把每个字段名映射到「包含它的文档数」，存在 `main` 库的 `fields-distribution` 键下；正常写入由 `DocumentsExtractor` 在抽取阶段产出 `field_distribution_delta`（新增 +1、删除 −1），归并时 `saturating_add_signed` 累加并 `retain` 掉归零项；设置变更或升级走 `reindex::field_distribution` 遍历全部文档重算。

## 机制是什么

### 一张计数表，不是类型直方图

`crates/milli/src/lib.rs` 里 `pub type FieldDistribution = BTreeMap<String, u64>;`——一行类型别名，没有任何额外结构。键是顶层字段名（字符串），值是无符号计数。用 `BTreeMap` 而非 `HashMap` 是因为分布需要稳定排序输出（快照测试与调试都按字段名字字典序展示）。地理字段不单独建类型：源码用 `RESERVED_GEO_FIELD_NAME`（`_geo`）与 `RESERVED_GEOJSON_FIELD_NAME`（`_geojson`）两个保留名，把它们当作普通字段名一起计数。

存储上，`Index::put_field_distribution` 用 `main.remap_types::<Str, SerdeJson<FieldDistribution>>().put(...)` 把整张表序列化成 JSON 存进 `main` 库；`field_distribution()` 反向读出。键常量是 `FIELD_DISTRIBUTION_KEY = "fields-distribution"`。整表一次读写，没有按字段拆键——这决定了它的读取是「一次反序列化」，不是逐字段查询。

### 边写边累计：delta 而不是重扫

`DocumentsExtractor` 的每线程数据 `DocumentExtractorData` 里有两个字段：`docids_delta: DelAddRoaringBitmap` 与 `field_distribution_delta: HashMap<String, i64>`。后者用有符号整数，因为一次文档变更可能同时减和加。抽取阶段对三种变更分别处理：

- **Deletion**：遍历被删文档的所有顶层字段（含 geo/geojson），每个字段 delta −1。
- **Update**：先遍历 `current`（旧内容）每个字段 −1，再遍历 `merged`（新旧合并后内容）每个字段 +1。
- **Insertion**：遍历新内容每个字段 +1。

关键点是 `iter_top_level_fields().chain(geo_iter).chain(geojson_iter)`——地理字段通过与普通字段同一条链被计数，不需要特殊结构。整个过程只读文档内容，不额外扫描索引——文档本来就要被抽取，分布统计搭了这趟车。

<figure class="wiki-viz" data-viz="meilisearch-field-distribution-struct" data-kind="struct-layout" data-title="FieldDistribution 的字段名到计数映射与保留名字段"></figure>

### 线程局部 delta 的归并

每个 rayon 工作线程持有一个 `ThreadLocal<FullySend<RefCell<DocumentExtractorData>>>`，各自累计 delta，避免加锁。归并阶段（`indexer/extract.rs`）遍历所有线程的 data：对每个 `(field, delta)` 调 `*current = current.saturating_add_signed(delta)`——`current` 是全局 `field_distribution` 的对应项，初始从 `index.field_distribution(wtxn)` 读入。用 `saturating_add_signed` 是为了防止异常 delta 造成下溢；注释说明「adding the delta should never cause a negative result, as we are removing fields that previously existed」。归并末尾 `field_distribution.retain(|_, v| *v != 0)` 把归零的字段从表里删掉——字段完全消失时不留零值项。

### 谁真正消费这张表

`field_distribution` 的主要消费者是 `PossibleEmbeddingMistakes::new`：它构造一个编辑距离 ≤2 的自动机（`LevenshteinAutomatonBuilder::new(2, true)`），编译出匹配 `_vectors` 的 DFA，然后遍历分布里的每个字段名——`count == 0` 跳过、含 `.` 的嵌套字段跳过、`Distance::Exact(0)`（正好叫 `_vectors`）跳过，其余 `Exact(_)`（编辑距离 1–2 的拼写变体，比如少写一个字母或多写一个字母）被记进 `vectors_mistakes`，用于给用户「你是不是把 `_vectors` 拼错了」的提示。设置更新路径也读它（`update/settings.rs`）。

**过滤查询不走这张表。** 过滤与分面依赖 `facet_*` 系列数据库与位图，不是 `field_distribution`。清单里「分布为空时过滤查询走快速返回的分支」这条规划与源码不符——我按事实改画成「向量字段拼写检测」的判定分支。

### 全量重算路径

`reindex::field_distribution` 是另一条路径：它遍历 `index.documents_ids(wtxn)` 的每个 docid，用 `DocumentFromDb::new` 读出文档，再 `iter_top_level_fields().chain(geo_iter).chain(geojson_iter)` 累加计数，最后 `put_field_distribution` 整表写回。这条路径在两处被调用：版本升级 v1_12 的 `FixFieldDistribution` 修复步骤，以及设置触发的重索引。它比增量累计贵得多，但只在「分布可能不可信」时跑一次。

### 它不解决什么

- **不记录字段值的类型分布。** 只有「有无此字段」的计数，值类型信息在别处。
- **不服务过滤快速返回。** 过滤走分面数据库，不看这张表。
- **不统计嵌套字段的值。** 含 `.` 的字段在向量错误检测里被跳过；顶层计数基于 `iter_top_level_fields`。
- **不实时更新读取。** 分布随批次提交写入，查询之间看到的是上次提交的表。

### 上下游是谁

- **上游**：文档抽取器从待处理文档变更里产生 delta；升级流程直接调全量重算。
- **核心**：`indexer/extract.rs` 归并 delta；`indexer/write.rs` 把最终表 `put_field_distribution`。
- **下游**：`PossibleEmbeddingMistakes` 做向量字段拼写检测；快照测试与调试展示字段覆盖情况。

## 数据结构长什么样

### 类型别名与存储键

```rust
pub type FieldDistribution = BTreeMap<String, u64>;
pub const FIELD_DISTRIBUTION_KEY: &str = "fields-distribution";
```

`put_field_distribution(wtxn, &distribution)` 序列化整张表；`field_distribution(rtxn)` 读回。`clear_documents` 会 `put_field_distribution(wtxn, &FieldDistribution::default())` 把表清空——删库时分布也跟着归零。

| 组成 | 类型 | 语义 |
|---|---|---|
| 键 | `String` | 顶层字段名，或保留名 `_geo` / `_geojson` |
| 值 | `u64` | 包含该字段的文档数 |
| 容器 | `BTreeMap` | 按字段名有序，便于稳定输出 |
| 存储 | `SerdeJson<FieldDistribution>` | 整表 JSON，存 `main` 库一个键 |

### 为什么用 SerdeJson 存整表

分布表被 `remap_types::<Str, SerdeJson<FieldDistribution>>()` 映射成一个 JSON 值存进 heed（LMDB）的 `main` 库。字段名是字符串、计数是 u64，JSON 编码简单直观，快照测试也能直接打印。代价是「更新一个字段的计数」要反序列化整表、改动、再序列化整表写回——所以分布表不在逐文档路径上直接写，而是由每批次的 `put_field_distribution` 一次性写回。这与「边写边累计 delta、批次末统一落盘」的分工正好配套：LMDB 里存的是批次粒度的快照，不是实时计数。

### 为什么地理字段用保留名

`RESERVED_GEO_FIELD_NAME` 与 `RESERVED_GEOJSON_FIELD_NAME` 是引擎保留字段，用户文档里出现 `_geo`、`_geojson` 会被当作地理数据解析。把它们当作普通字段名计入分布，让「有多少文档带地理信息」这个问题与其他字段用同一套计数逻辑回答——不需要单独的地理计数器。`iter_top_level_fields().chain(geo_iter).chain(geojson_iter)` 这条链在抽取器、旧 transform、全量重算三处都出现，保证三条路径对地理字段的处理完全一致。

### DocumentExtractorData 的 delta

`field_distribution_delta: HashMap<String, i64>` 用 `i64` 而非 `u64`，因为同一批次里一个字段可能既有减又有加。`entry_ref(f).or_default()` 拿到可变的引用再 `*entry -= 1` / `*entry += 1`。这里用 `hashbrown::HashMap` 与 `entry_ref` 是因为字段名是从 bump 分配器借来的引用，避免重复分配字符串。

### DelAddRoaringBitmap 与分布的配合

同一个 `DocumentExtractorData` 里还有 `docids_delta: DelAddRoaringBitmap`，记录「哪些 docid 被删、哪些被加」。分布 delta 回答「字段计数怎么变」，位图 delta 回答「文档集合怎么变」——两者在归并阶段一起应用：位图更新 `document_ids` 与 `modified_docids`，分布更新计数字典。一个描述文档存在性，一个描述字段覆盖度，同批抽取、同批归并，因而在同一事务里保持一致。

### 与 fields_ids_map 的关系

分布表的键是字段名字符串，而不是 `FieldId`。仓库里另有 `FieldsIdsMap` 把字段名压成 u16 数字 ID，倒排键用的是数字。分布表选择字符串键，是因为它的消费者（拼写检测、设置校验、快照展示）都按人可读的字段名工作，且它不在倒排热路径上——用字符串省去「数字 ID 反查名字」的步骤。这个取舍再次说明：分布表是「诊断/摘要」层的数据结构，不是「检索」层的数据结构。

### 旧路径的 transform 实现

除了新版 extractor，`update/index_documents/transform.rs` 里还有一条旧路径：它先 `index.field_distribution(wtxn)` 读入现有表，再遍历 sorter 归并流，按每个 KV 的 `KvReaderDelAdd` 状态判断——`(None, Some(_))` 新字段 +1，`(Some(_), None)` 字段移除 −1（用 `checked_sub(1)`，减到零就从表里 `entry.remove()`）。两条路径结论一致：都是「读旧表 + 应用增减 delta」，不是重扫全部文档。

<figure class="wiki-viz" data-viz="meilisearch-field-distribution-steps" data-kind="step-machine" data-title="文档写入时更新字段分布的 delta 累计步骤"></figure>

## 怎么实现的

### 第一步：读入旧表

`indexer/mod.rs` 在索引开始前 `let mut field_distribution = index.field_distribution(wtxn)?;`，把已有表读进内存，作为本批累计的起点。这保证增量更新建立在历史计数之上，不会丢失之前批次的统计。

### 第二步：抽取阶段累计 delta

`DocumentsExtractor::process` 对每个 `DocumentChange` 分三类处理。Deletion 取 `deletion.current(...)` 读旧内容，逐字段 −1，再往 `docids_delta` 记 `insert_del_u32(docid)`。Update 先 `update.current(...)` 逐字段 −1，再 `update.merged(...)` 逐字段 +1。Insertion 对新内容逐字段 +1。三类都通过 `iter_top_level_fields().chain(geo_iter).chain(geojson_iter)` 覆盖地理字段。

注意 Update 的语义：它必须先减旧内容再加新内容，因为一个字段可能从有到无、从无到有、或值变了但字段仍在。只有「减旧 + 加新」才能正确反映字段覆盖度的净变化。源码里那段循环刻意分两次读内容——这是正确性的来源，不是冗余。

### 第三步：归并线程数据

`indexer/extract.rs` 里 `for document_extractor_data in datastore` 遍历所有线程局部数据：对每个 `(field, delta)`，用 `saturating_add_signed` 把它加到全局表；同时 `document_extractor_data.docids_delta.apply_to(document_ids, modified_docids)` 应用文档集合变化。最后 `field_distribution.retain(|_, v| *v != 0)` 清理归零项。

### 第四步：写回

`indexer/write.rs` 收到最终 `BTreeMap<String, u64>`，调 `index.put_field_distribution(wtxn, &field_distribution)` 整表写回。至此本批次的字段分布提交完成，与文档数据在同一事务里生效。

### 第五步：全量重算的触发条件

`reindex::field_distribution` 在两种情况下被调用：一是升级流程 `v1_12::FixFieldDistribution`（历史版本的分布表可能有 bug，需要重建），二是设置变更需要重索引时。它遍历所有文档，用 `DocumentFromDb::new` 读取并逐字段累加——这是「边写边累计」之外的兜底路径，用一次全扫描换取分布表的可信度。

### 第六步：消费——向量字段拼写检测

`PossibleEmbeddingMistakes::new(field_distribution)` 用编辑距离自动机扫描字段名，找出「接近 `_vectors` 但不完全相同」的字段并计数。这不是核心搜索路径，而是一个诊断功能：用户本想用向量字段却拼错名字时，引擎能给出提示。这也是为什么分布表只需「字段有无」的计数——检测拼写错误不需要值类型或直方图，只需要字段名集合与出现次数。

<figure class="wiki-viz" data-viz="meilisearch-field-distribution-flow" data-kind="flow-chart" data-title="字段分布用于向量拼写检测的判定分支"></figure>

## 一次操作里数据怎么变

一批三个文档：doc1 有 `title`、`price`；doc2 有 `title`、`brand`；doc3 有 `title`、`_geo`。初始分布为空。

| 步 | 动作 | 字段 delta | 累计分布 |
|---|---|---|---|
| 0 | 读入旧表 | — | `{}` |
| 1 | 抽取 doc1（新增） | title +1, price +1 | 线程表局部累计 |
| 2 | 抽取 doc2（新增） | title +1, brand +1 | 线程表局部累计 |
| 3 | 抽取 doc3（新增） | title +1, _geo +1 | 线程表局部累计 |
| 4 | 归并 | 汇总各线程 delta | {title:3, price:1, brand:1, _geo:1} |
| 5 | 写回 | — | `fields-distribution` 键更新 |

若下一步删除 doc2，Deletion 分支对 `title`、`brand` 各 −1，归并后变 `{title:2, price:1, _geo:1}`——`brand` 计数归零，被 `retain` 从表里移除。整个过程中没有一次「扫描全部文档重算」——只处理了发生变化的 doc2。

### 一个容易被误读的位置

`PossibleEmbeddingMistakes` 里 `if *count == 0 { continue; }` 看似多余——`retain` 已经清掉零值。但全量重算路径 `reindex::field_distribution` 用 `insert(field, 1)` 与 `get_mut` 累加，理论上不会有零值；保留这个判断是防御性的：万一分布表来自旧版本或手工构造，零值字段不该被当成拼写错误提示。`if field.contains('.') { continue; }` 则明确把嵌套字段排除——`_vectors` 是顶层保留字段，带点号的路径不可能是它的拼写变体。

### 编辑距离自动机的代价

`LevenshteinAutomatonBuilder::new(2, true)` 的第二个参数是 `normalized`，它让自动机对大小写不敏感；`build_dfa("_vectors")` 把目标词编译成确定有限自动机。之后对每个字段名只需一次 `automata.eval(field)` 就能判定编辑距离类别——`Exact(0)` 是精确匹配、`Exact(_)` 是近距离变体、`AtLeast(_)` 是距离超过 2。这比逐对计算编辑距离快得多，尤其当索引里有成百上千个不同字段名时。分布表在这里提供的正是「去重后的字段名集合」——不需要重复检查每篇文档里的同名字段，一次遍历 `BTreeMap` 的键就够。

### 与设置更新的联系

`update/settings.rs` 也会读 `field_distribution`——当配置 embedders 时，引擎需要知道语料里有哪些字段、出现多少文档，辅助判断配置是否合理。这条路径与向量拼写检测共享同一份分布表，说明它的定位是「字段覆盖度的全局摘要」：任何需要「这个字段在语料里常不常见」的判断都能复用它，而不必各自扫描文档。

### 与 clear_documents 的交互

`clear_documents` 把分布表直接置为 `FieldDistribution::default()`（空表）。之后若没有新文档写入，分布保持空——此时 `PossibleEmbeddingMistakes::new` 遍历空表，不会产出任何提示。这与「过滤查询快速返回」无关：过滤查询本就不读这张表，它读的是 facet 数据库，而 clear_documents 对那些库另有清理逻辑。

## 关键取舍

**增量 delta vs 全量重算。** 正常写入用 delta 累计，成本与「变更的文档数」成正比；重索引与升级用全量重算，成本与「总文档数」成正比但只在必要时跑。前者省算力，后者兜正确性——两条路径并存是对「常态高效、异常可靠」的折中。

**BTreeMap vs HashMap。** 分布表用 BTreeMap 保证稳定顺序，delta 用 HashMap 追求累计速度。同一份逻辑在「存储/展示」与「计算」两种场景下选了不同容器，各取所长。

**有符号 delta vs 无符号计数。** delta 必须能表达「删除一个字段」，所以用 i64；最终计数不能为负，所以用 u64，并用 `saturating_add_signed` 与 `retain` 守住非负不变式。

## 边界与常见误解

**误解一：以为字段分布按值类型分别计数。** 没有。`FieldDistribution = BTreeMap<String, u64>` 只记「每字段出现在多少文档里」，类型信息在分面索引与列存里。

**误解二：以为过滤查询靠字段分布快速返回空集。** 不靠。过滤走 facet 数据库与位图；清单里那条规划与源码不符，本页已改画成向量拼写检测分支。

**误解三：以为地理字段有独立的分布结构。** 没有。`_geo` 与 `_geojson` 作为保留字段名，通过 `chain(geo_iter).chain(geojson_iter)` 与普通字段一起计数。

**误解四：以为更新文档只加不减。** Update 必须先把旧内容的字段各 −1，再把新内容的各 +1，否则字段覆盖度会虚高。

**误解五：以为零值会留在分布表里。** 归并末尾 `retain(|_, v| *v != 0)` 清掉归零项；旧路径 transform 用 `checked_sub` 减到零时 `entry.remove()`。

**误解六：以为字段分布是实时可见的。** 它随批次事务写入；查询之间看到的是上次提交的表，不是「此刻」的统计。

**误解七：以为 delta 用 u64 更省空间。** delta 必须能表示「删了一个字段」，所以用有符号 i64；最终计数才用 u64。用无符号数表达增减会无法处理删除分支。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/milli/src/lib.rs` | `FieldDistribution` | `BTreeMap<String, u64>` 类型别名 |
| `crates/milli/src/index.rs` | `FIELD_DISTRIBUTION_KEY` | `main` 库里的存储键 |
| `crates/milli/src/index.rs` | `put_field_distribution` | 整表序列化写回 |
| `crates/milli/src/update/new/extract/documents.rs` | `DocumentExtractorData` | 每线程的 delta 容器 |
| `crates/milli/src/update/new/indexer/extract.rs` | `saturating_add_signed` | delta 归并 |
| `crates/milli/src/update/new/reindex.rs` | `field_distribution` | 全量重算路径 |
| `crates/milli/src/vector/error.rs` | `PossibleEmbeddingMistakes` | 字段名拼写检测消费者 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/milli` 的抽取器与索引更新实现。
- [Meilisearch 文档：Filtering](https://www.meilisearch.com/docs/learn/filtering_and_sorting/filter_search_results)：过滤实际依赖的可过滤属性与 facet 数据库。
- [BTreeMap 文档](https://doc.rust-lang.org/std/collections/struct.BTreeMap.html)：有序映射，保证分布输出稳定。

## 与主核 / AI 的关系

主核的统计走系统目录与统计视图，可查询、可解释；meilisearch 用一张轻量计数表服务诊断与重索引判定。三条启示：

1. **统计要跟着主数据流走。** 分布 delta 在文档抽取时顺带产生，零额外扫描；给 agent 设计可观测性时，优先把统计挂到已有数据路径而不是另起一次扫描。
2. **增量路径与全量路径并存。** 常态用 delta 省算力，异常（升级、设置变更）用全量重算兜底；单一路径要么慢要么不可信。
3. **别让清单的规划替你读源码。** 清单写「按类型分桶」，源码是「字段名计数」；清单写「过滤快速返回」，实际消费者是向量拼写检测。写页前回源码核实，是这条工作流最重要的一步。

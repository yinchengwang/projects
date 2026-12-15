---
project: chroma
feature: idf-weighting
title: IDF 加权全文打分：把查询里人人都有的词压下去
page_type: feature
schema_version: 2
refs:
  - path: rust/worker/src/execution/operators/idf.rs
    symbols: [Idf, IdfInput, IdfOutput, IdfError, scale]
  - path: rust/segment/src/blockfile_metadata.rs
    symbols: [MetadataSegmentReaderShard, dimension_counts, sparse_index_readers, legacy_sparse_index_reader]
  - path: rust/segment/src/blockfile_record.rs
    symbols: [RecordSegmentReaderShard, count]
  - path: rust/types/src/metadata.rs
    symbols: [SparseVector, from_triples, from_pairs, MetadataValue]
  - path: rust/types/src/operation.rs
    symbols: [MaterializedLogOperation]
  - path: rust/worker/src/execution/operators/fetch_log.rs
    symbols: [FetchLogOutput]
---

# IDF 加权全文打分：把查询里人人都有的词压下去

## 先讲个场景

你在一个存了几万篇技术文章的集合里搜「向量 数据库 索引」。如果只看词频，几乎每篇文章都含「数据库」，它的原始查询权重还被用户设得很高——于是结果首页全是被「数据库」这个词拉高的文章，真正讲「向量索引」的那几篇反而排在后面。这就是全文检索里最经典的问题：常见词处处出现，本身几乎没有区分度，却因为出现次数多而主导了打分。

Chroma 的处理不是改文档侧的分数，而是在查询进入稀疏打分之前，先把查询向量的每个词元按逆文档频率重新加权。`rust/worker/src/execution/operators/idf.rs` 里的 `Idf` 算子从元数据段的稀疏索引里取出每个词的文档频率 `n_t`，从记录段取出集合文档总数 `n`，套用 `ln((n - n_t + 0.5) / (n_t + 0.5) + 1)` 算出权重，再乘回查询向量的对应分量，产出 `scaled_query`。常见词 `n_t` 接近 `n`，公式分子小、权重低；稀有词 `n_t` 接近零，权重高。

这件事里有三个值得追问的细节。第一，`n_t` 可能来自还没合拢的日志，算子必须一边读段一边按日志的增删改修正计数；第二，稀疏索引在块量化下会高估文档频率，`n_t` 可能大于 `n`，不处理就会算出负权重；第三，查询向量可以带 `tokens` 也可以不带，两条路径分别走 `from_triples` 与 `from_pairs`，前者还要校验 token 与 indices 长度一致。这一页就把这三点连同公式的取舍讲清楚。

## 一句话职责

`Idf` 算子以 `query: SparseVector` 与 `key: String` 为配置，并行打开记录段 reader 与元数据段 reader，用 `count()` 得到 `n`、用 `dimension_counts(&query.indices)` 得到每个词的 `n_t`，扣除或补上日志里的增删改后调用 `scale(n, n_t)` 算出 IDF 权重，最后把权重乘进查询向量的每个 value，输出 `IdfOutput { scaled_query }`。

## 机制是什么

### 权重乘在查询侧，不是文档侧

`Idf::run` 不碰任何文档向量，它只改查询向量。`self.query.iter()` 产出 `(index, value)` 对，对每个词元算 `scale(n, nt)`，乘回去变成 `(index, scale * value)`。这个位置很关键：稀疏索引后续的 WAND / MaxScore 打分会拿 `scaled_query` 去和文档的稀疏向量做点积累加，所以一个词的最终贡献同时取决于文档里的词频与查询里的 IDF 权重。把 IDF 放在查询侧意味着同一份文档索引不需要为每次查询重写，权重随查询的 `n_t` 现场算。

公式本身是经典 smoothed IDF：`ln(1 + (n - n_t + 0.5) / (n_t + 0.5))`。源码把 `+1` 用 `ln_1p` 实现，等价于 `ln(1+x)`，在 `x` 很小时数值更稳定。`0.5` 是平滑项，保证 `n_t = 0` 时分母不为零、`n_t = n` 时分子不为零。测试 `test_idf_basic_scaling` 用十篇文档做样例：词 0 出现在 5 篇，`ln(2) ≈ 0.693`；词 2 只出现在 1 篇，`ln(7.33) ≈ 1.992`——稀有词的权重接近常见词的三倍，这就是「把人人都有的词压下去」的量化含义。

### `scale` 的第一行是防御，不是数学

```rust
fn scale(n: f32, nt: f32) -> f32 {
    let nt = nt.min(n);
    ((n - nt + 0.5) / (nt + 0.5)).ln_1p()
}
```

`nt.min(n)` 这行看起来多余，但源码注释写得很清楚：稀疏索引可能高估文档频率——例如 MaxScore 用 1024 个文档一个块的量化上界来估计 `n_t`，估计值会超过集合真实文档数。若不夹住，`n - nt + 0.5` 变负，对数内部可能为负，IDF 直接变成 `NaN` 或负数，乘进查询向量后会污染整个打分。夹住之后 `n_t == n` 时权重是 `ln(1 + 0.5/(n+0.5))`，略大于零而不是负无穷——「所有文档都有的词」得到最低但非负的权重。测试 `test_idf_clamps_df_above_collection_size` 用 `scale(10.0, 1500.0)` 断言结果不小于零且等于 `scale(10.0, 10.0)`，把这个防御钉住了。

### `n` 与 `n_t` 来自两个不同的 reader

`Idf::run` 同时构造两个 future 并用 `tokio::try_join!` 并发等待：记录段那一路 `RecordSegmentReaderShard::from_segment` 建 reader 后立刻 `reader.count().await` 拿到段内文档数；元数据段那一路 `MetadataSegmentReaderShard::from_segment` 建 reader，本身不返回计数。前者如果遇到 `UninitializedSegment`，不报错而是返回 `(None, 0)`——集合还没有合拢过任何段，文档数完全由日志决定；后者没有这种降级，建 reader 失败直接返回 `IdfError::MetadataReader`。

`n_t` 的读取在元数据 reader 上：`metadata_segment_reader.sparse_index_readers.get(&self.key).or(metadata_segment_reader.legacy_sparse_index_reader.as_ref())`，取到 `SparseIndexReader` 后调 `dimension_counts(&self.query.indices)`。这里体现了 chroma 的 schema 迁移状态：新版按 metadata key 建独立稀疏索引，老集合只有一个匿名索引，算子用 `or` 做回退。两边都没有时 `nts` 保持空 `HashMap`，后面每个词的 `n_t` 都按默认零算——稀有词待遇，而不是报错。

### 日志修正让计数跟上最新写入

段里的计数滞后于日志，所以算子把日志也物化进来：`materialize_logs(&record_segment_reader, input.logs.clone(), None, &plan)`，再逐条 `hydrate`。对每条日志，它先判断这条操作是否「删掉了某个稀疏向量的旧值」：

- `Initial` 与 `AddNew`：旧向量不算，跳过减法。
- `OverwriteExisting` 与 `DeleteExisting`：需要减旧值。
- `UpdateExisting`：只有当待合并元数据里确实包含 `self.key` 的 `SparseVector` 时才减。

需要减时，从 `get_data_record()` 的 metadata 里取出旧 `SparseVector`，对它的每个 index 做 `nts.get_mut(index).saturating_sub(1)`。然后无条件处理新值：`get_metadata_to_be_merged()` 里若有 `SparseVector`，对每个 index 做 `saturating_add(1)`。最后修正 `n`：只有 `AddNew` 让 `n + 1`，`DeleteExisting` 让 `n - 1`，其余三种不动。两套 `saturating_*` 防止计数下溢——日志顺序异常或重复删除时不会把 `u32` 绕到最大值。

这段逻辑解释了为什么 IDF 需要 `record_segment` 与 `logs` 两个输入：只算段会得到滞后于写入的文档频率，用户刚删掉一篇人人都有该词的文章，查询权重却没跟上；只算日志又拿不到合拢后的历史数据。两者相加才是集合此刻的真实计数。

### 两条输出路径取决于 tokens

查询向量可能带 `tokens: Option<Vec<String>>`。带 token 时走 `from_triples`，把 `(token.clone(), index, scale * value)` 三元组装回 `SparseVector`，token 原样保留；不带 token 时走 `from_pairs`，只保留 `(index, scale * value)`。两条路的权重计算完全一样，区别只是输出是否携带可读词元。

带 token 时多一道校验：`tokens.len() != self.query.indices.len()` 就返回 `IdfError::TokenLengthMismatch { tokens, indices }`，错误码 `InvalidArgument`。这是整页唯一一个真正的用户输入错误——其他失败都是段 reader 或日志物化的内部错误。校验放在权重循环之前，避免算出一半结果才发现 token 对不上。

### 布隆预检的开关与整个 worker 一致

`RecordSegmentReaderOptions.use_bloom_filter` 的判定条件是 `bloom_filter_manager.is_some_and(|mgr| input.logs.len() >= mgr.storage_fetch_threshold())`。日志条数达到阈值才开布隆，因为布隆过滤器本身要额外读一块存储，日志很少时不划算。这与 `count_records.rs` 和 `ranked_group_by.rs` 的写法逐字一致——f47、f50 都讲过这道闸门。

<figure class="wiki-viz" data-viz="chroma-idf-curve" data-kind="curve-plot" data-title="IDF 权重随文档频率占比变化的取舍：常见词受压、稀有词抬高"></figure>

## 数据结构长什么样

### Idf 与它的三个输入输出结构

```rust
pub struct Idf {
    pub query: SparseVector,
    pub key: String,
}
pub struct IdfInput {
    pub blockfile_provider: BlockfileProvider,
    pub logs: FetchLogOutput,
    pub mask: SignedRoaringBitmap,
    pub metadata_segment: Segment,
    pub record_segment: Segment,
    pub bloom_filter_manager: Option<BloomFilterManager>,
    pub shard_index: u32,
}
pub struct IdfOutput {
    pub scaled_query: SparseVector,
}
```

`Idf` 自己只有两个配置字段：查询向量与要读哪个元数据 key 的稀疏索引。`IdfInput` 里有个 `mask: SignedRoaringBitmap` 字段值得注意——它被声明但在 `run` 的当前实现里没有使用，检索侧的过滤掩码在更前面的 `KnnFilterOrchestrator` 里已经生效，这里带着它只为算子签名统一。写这页时不要把「IDF 按掩码过滤」当成机制写进去。

`FetchLogOutput` 是 `Chunk<LogRecord>` 的类型别名，由 f49 讲的 `LogFetchOrchestrator` 产出。`Segment` 是段定义，不是段数据本身；真正的 reader 在 `run` 里按 `shard_index` 从 `SegmentShard::try_from` 构造。

### SparseVector 的三元组结构

`SparseVector` 定义在 `rust/types/src/metadata.rs`，核心是三组等长的向量：`indices: Vec<u32>`、`values: Vec<f32>` 与可选的 `tokens: Option<Vec<String>>`。`from_pairs` 接受 `(u32, f32)` 迭代器，`from_triples` 接受 `(String, u32, f32)` 迭代器。IDF 的输出只改 `values`，`indices` 顺序原样保留，token 原样透传——所以 `scaled_query.indices[i]` 永远与输入 `query.indices[i]` 对应同一词元。

`MetadataValue::SparseVector` 是这个类型在元数据里的包装。`Idf::run` 判断日志更新是否改动了目标 key 时，就是看 `get_metadata_to_be_merged()` 里有没有 `MetadataValue::SparseVector(_)`——其他类型的更新不会触发旧向量的计数扣减。

### 两种 reader 的分工

| reader | 构造入口 | 在 IDF 里取什么 | 失败降级 |
|---|---|---|---|
| `RecordSegmentReaderShard` | `from_segment(shard, provider, bloom)` | `count()` → `n`；`hydrate` 旧向量 | `UninitializedSegment` → `(None, 0)` |
| `MetadataSegmentReaderShard` | `from_segment(shard, provider)` | `dimension_counts(indices)` → `n_t` | 无降级，返回错误 |

记录段 reader 同时承担两个角色：给出文档总数，以及为日志里的记录补出完整旧数据。元数据段 reader 只读稀疏索引，不参与文档总估值。把两个 reader 的构造放进 `try_join!` 是因为它们互不依赖——这是整个 `run` 里唯一的并发点，之后的日志修正与权重计算都是串行的。

### 文档频率表的形态

`nts` 是一张 `HashMap<u32, f32>`，键是稀疏向量的维度编号（也就是词元哈希后的 index），值是拥有该词的文档数。它来自 `dimension_counts(&self.query.indices)`——只查查询里出现的词，不扫整个索引。`self.key` 决定读哪个稀疏索引：新版集合按元数据 key 各建一棵，`sparse_index_readers` 是一张 `HashMap<String, SparseIndexReader>`；老集合的匿名索引用 `legacy_sparse_index_reader`。

这张表的值类型是 `f32` 而不是整数，因为稀疏索引的计数可能是量化估计值（MaxScore 的块上界）。这也是 `scale` 里 `nt.min(n)` 与 `saturating_sub` 用浮点与整数两套防御的原因。

### IdfError 的五种失败面

`IdfError` 有六个变体：`Chroma(Box<dyn ChromaError>)`、`LogMaterializer`、`MetadataReader`、`RecordReader`、`SegmentShard`、`TokenLengthMismatch { tokens, indices }`。前五个是内部错误透传，最后一个是唯一的用户输入错误，错误码 `InvalidArgument`。`code()` 方法把前四个交给来源错误的 `code()`，`TokenLengthMismatch` 单独返回 `InvalidArgument`——上层据此决定是报「服务内部错」还是「请求参数错」。

<figure class="wiki-viz" data-viz="chroma-idf-relate" data-kind="graph-relate" data-title="Idf 算子与两个 reader、稀疏索引、日志、公式之间的持有与指向关系"></figure>

## 怎么实现的

### 第一步：并行建两个 reader

`run` 先定义 `record_segment_reader_fut` 异步块：`SegmentShard::try_from((&input.record_segment, input.shard_index))` 建分片，再 `RecordSegmentReaderShard::from_segment(&shard, &input.blockfile_provider, input.bloom_filter_manager.clone())`。成功时同时拿 reader 与 `reader.count().await`；`UninitializedSegment` 时返回 `(None, 0)`；其他错误包成 `IdfError::from`。

元数据那一路先建 `metadata_segment_shard`，再 `MetadataSegmentReaderShard::from_segment(&shard, &provider)`，包成 `IdfError::from`。两个 future 交给 `tokio::try_join!`，任一失败就短路返回。这一步的设计目标是让最慢的那个 reader 决定延迟，而不是两者相加。

### 第二步：物化日志并按操作类型修正计数

`plan.use_bloom_filter` 按前面讲的阈值算出来，`materialize_logs(&record_segment_reader, input.logs.clone(), None, &plan)` 把日志变成可 hydrate 的记录。对每条日志先 `hydrate(record_segment_reader.as_ref())`，拿到带完整旧数据的 `log`。

接着判断旧向量是否要扣减。条件表达式是三层 `match`：`Initial | AddNew` 返回 false，`OverwriteExisting | DeleteExisting` 返回 true，`UpdateExisting` 则看 `get_metadata_to_be_merged()` 里 `self.key` 对应的值是不是 `SparseVector`。需要扣减时 `get_data_record() → metadata → get(self.key) → SparseVector(existing)`，遍历 `existing.indices`，对 `nts` 里对应项 `saturating_sub(1)`。

新向量那半边无条件执行：`get_metadata_to_be_merged()` 里若有 `SparseVector(new_embedding)`，遍历 `new_embedding.indices` 做 `saturating_add(1)`。注意这里只改 `nts`，不改 `n`——一条更新不会产生新文档。

### 第三步：修正文档总数

`n` 的修正用一条独立 `match`：`Initial | OverwriteExisting | UpdateExisting` 保持 `n`，`AddNew` 加一，`DeleteExisting` 减一。`n` 初始来自 `record_segment_reader.count()`，未初始化段时是零。测试 `test_idf_with_deletions` 从十篇删两篇后断言 `n = 8`，词 0 从 5 篇减到 3 篇，IDF 从 0.693 升到 0.944——删除让稀有度上升，权重随之抬高。

`UpdateExisting` 不改 `n` 是因为更新只换内容不换文档数；`OverwriteExisting` 同理。但两者都可能换掉稀疏向量，所以旧计数要扣、新计数要加——`n_t` 与 `n` 的修正规则不同，不能合成一个 `match`。

### 第四步：算权重并乘回查询

带 token 路径先校验长度，再 `SparseVector::from_triples(self.query.iter().zip(tokens.iter()).map(...))`。每个元素里 `nt = nts.get(&index).cloned().unwrap_or_default() as f32`，缺席词按零算；`scale = scale(n, nt)`；产出 `(token.clone(), index, scale * value)`。不带 token 路径走 `from_pairs`，产出 `(index, scale * value)`。两条路都以 `Ok(IdfOutput { scaled_query })` 收尾。

`unwrap_or_default()` 对 `f32` 返回 0.0，所以「索引里没统计过的词」被视为极稀有词，得到最高权重 `scale(n, 0) = ln(1 + (n+0.5)/0.5)`。测试 `test_idf_missing_terms` 对 n=10 算出 `ln(22) ≈ 3.091`，并把查询 value=2.0 的词放大到 6.182。这个默认值是保守的——宁可让陌生词权重高，也不要因为统计缺失把它压掉。

### 第五步：为什么 clamp 与 saturating 缺一不可

`scale` 里的 `nt.min(n)` 防的是浮点域的高估；日志修正里的 `saturating_sub(1)` 防的是整数域的下溢。前者来自稀疏索引的量化估计，后者来自日志与段的重复覆盖。两个防御针对不同的数据源，不能互相替代：只在 `scale` 里夹住而放任 `nts` 下溢，计数会绕到巨大的值再被夹到 `n`，权重变成最低但文档频率信息全丢；只在 `nts` 里 saturating 而不在 `scale` 里夹住，量化高估仍会产生负权重。

### 第六步：token 校验的位置

长度校验在权重循环之前，构造 `scaled_query` 之前。这样设计有两个好处：失败时不浪费一次完整的 reader 构造与日志物化之后的计算——严格说 reader 与物化已经做了，校验只省下最后的循环；更重要的是错误码明确，`TokenLengthMismatch` 会映射到 `InvalidArgument`，上层能直接把请求判为坏参数而不是服务故障。测试 `test_idf_tokens_length_mismatch_returns_error` 用两个 indices 配一个 token，断言精确返回 `tokens: 1, indices: 2`。

### 第七步：错误如何收口

`Idf::run` 里 reader 构造错误经 `IdfError::from` 转成 `MetadataReader` / `RecordReader`，日志物化错误转成 `LogMaterializer`，`SegmentShard::try_from` 错误转成 `SegmentShard`。这些错误最终由调用它的编排器包进自己的 error enum。IDF 本身不做重试、不降级到「不加权」——拿不到准确的 `n` 或 `n_t` 就整条查询失败，避免给出一份权重错乱却看起来正常的排序。

<figure class="wiki-viz" data-viz="chroma-idf-state-diff" data-kind="state-diff" data-title="IDF 操作前后：查询向量的 value 如何被权重改写，token 与 index 如何保持不变"></figure>

## 一次操作里数据怎么变

沿用源码测试 `test_idf_basic_scaling` 的十篇文档场景。词 0 出现在 5 篇、词 1 在 3 篇、词 2 在 1 篇、词 3 在 5 篇、词 4 在 2 篇。查询向量五个词的原始 value 都是 1.0，带 token，key 是 `sparse_embedding`。

| 阶段 | `n` | `nts`（词→文档数） | 查询 value |
|---|---|---|---|
| 输入 | 0（未算） | 空 | `[1.0, 1.0, 1.0, 1.0, 1.0]` |
| 记录段 reader 就位 | 10 | 空 | 不变 |
| 元数据 reader 就位 | 10 | `{0:5, 1:3, 2:1, 3:5, 4:2}` | 不变 |
| 日志为空，无修正 | 10 | 同上 | 不变 |
| 词 0 加权 | 10 | 5 | `ln(1 + 5.5/5.5) = 0.693` |
| 词 1 加权 | 10 | 3 | `ln(1 + 7.5/3.5) = 1.146` |
| 词 2 加权 | 10 | 1 | `ln(1 + 9.5/1.5) = 1.992` |
| 词 3 加权 | 10 | 5 | `0.693` |
| 词 4 加权 | 10 | 2 | `ln(1 + 8.5/2.5) = 1.482` |
| 输出 | 10 | 不变 | `[0.693, 1.146, 1.992, 0.693, 1.482]` |

整条链里只有最后一列被改写。`indices` 保持 `[0,1,2,3,4]`，`tokens` 原样透传，元数据段与记录段都不被写回——IDF 是纯读算子。

整条链里只有最后一列被改写。`indices` 保持 `[0,1,2,3,4]`，`tokens` 原样透传，元数据段与记录段都不被写回——IDF 是纯读算子。

把场景换成 `test_idf_with_deletions`：删掉词 2 的唯一持有者（offset 1）与词 0 的一个持有者（offset 4）后，`n` 从 10 降到 8，`nts` 变成 `{0:3, 1:2, 2:0}`。词 2 的权重从 1.992 跳到 `ln(1 + 8.5/0.5) = ln(18) ≈ 2.890`——唯一含它的文档被删了，剩下的查询词里它变得最稀有。这正是「计数跟随最新写入」的实际效果：如果只读段不读日志，词 2 的权重还停留在 1.992，排序结果会偏向那些已经不存在的文档。

再看 `test_idf_with_updates`：文档 5 原本只有词 0，更新后换成词 1 与词 2；文档 6 原本只有词 3，更新后换成词 0。文档总数仍然是 10，但 `nts` 从 `{0:5,1:3,2:1,3:5,4:2}` 变成 `{0:5,1:4,2:2,3:4,4:2}`——词 0 一减一加保持不变，词 1 与词 2 各加一，词 3 减一。对应权重里词 2 从 1.992 降到 1.482，词 3 从 0.693 升到 0.893。这解释了为什么算子对 `UpdateExisting` 要「先看旧向量扣减、再看新向量累加」，而不是简单跳过：更新会同时改变两个词的稀有度，只做一半会让 `nts` 与真实文档数对不上。

四种操作的修正规则合起来是一张表：`Initial` 不动任何计数（段内基线已经算过），`AddNew` 只加新向量索引并让 `n+1`，`DeleteExisting` 只扣旧向量索引并让 `n-1`，`OverwriteExisting` 与 `UpdateExisting` 既扣旧又加新但不改 `n`。日志顺序本身决定了同一 id 多次出现时的中间状态，而 `saturating_*` 保证无论顺序如何，计数都停在合法区间内——这是算子在「准确性」与「不能崩」之间选了后者。

## 关键取舍

**查询侧加权而非重建文档索引。** IDF 乘在查询向量上，文档的稀疏向量保持原样。好处是索引一次建成不用随查询重写，坏处是每次查询都要现场读 `n` 与 `n_t`，并做一次日志修正——这两步的代价分摊在每次查询上。选择查询侧是因为 `n_t` 本来就是查询相关的量：同一个词在不同查询上下文里的稀有度不同，放到文档侧就只能用一个全局固定权重。

**高估时夹住而非报错。** 稀疏索引的块量化会高估文档频率，算子选择把 `nt` 夹到 `n` 让权重降到最低，而不是把查询判为失败。这是「宁可保守排序，不可拒绝查询」的取向。副作用是当量化严重高估时，常见词与所有词都有的词得到相同的最低权重，区分度丢失但结果仍可用。

**日志修正用 saturating 而非精确计数。** `saturating_sub` 在下溢时停在零而不是报错，让日志顺序异常或重复删除不会拖垮查询。代价是计数一旦被 saturating 夹到零，后续的 `saturating_add` 会从零开始累加，可能与实际文档数有偏差——但权重计算对小的 `n_t` 不敏感，`ln` 曲线在那里变化很陡却都指向「稀有词高权重」的同一结论。

**tokens 缺失与 tokens 不匹配是两种状态。** `tokens: None` 是合法输入，走 `from_pairs`；`tokens: Some(vec)` 但长度不对才是 `InvalidArgument`。这让调用方可以选择只传数值向量（例如由上游 embedding 函数生成），也可以传可读词元用于调试与展示，而不需要为两种形态建两条算子。

## 边界与常见误解

**误解一：以为 IDF 改的是文档向量。** 它只改查询向量。`scaled_query` 是 `IdfOutput` 的唯一字段，元数据段与记录段全程只读，没有任何写回。文档侧的词频由稀疏索引自己的 writer 维护，与这里无关。

**误解二：以为 `default` 或掩码参与加权。** `IdfInput.mask: SignedRoaringBitmap` 被声明但 `run` 里没有使用。过滤发生在更前面的 `KnnFilterOrchestrator`，IDF 不按掩码重新统计文档频率。把 mask 当机制写进去会得到一份看起来合理但源码里不存在的流程。

**误解三：以为 `n_t` 越大权重越高。** 恰好相反。公式里 `n_t` 在分子做减法、分母做加法，值越大权重越低。词出现在所有文档里时权重接近零，出现在极少数文档里时权重最高——这是「逆」文档频率的含义。

**误解四：以为 `n_t = 0` 会导致除零。** 分母有 `0.5` 平滑项，`n_t = 0` 时 `scale = ln(1 + (n+0.5)/0.5)`，是有限值。真正要防的是 `n_t > n` 导致对数内部为负，源码用 `nt.min(n)` 处理。

**误解五：以为未初始化段会让查询失败。** `RecordSegmentReaderShard::from_segment` 返回 `UninitializedSegment` 时，算子把 reader 置 `None`、计数置零，继续走日志路径。只有元数据 reader 建失败才返回错误——两种 reader 的降级策略不同，不能一概而论。

**误解六：以为 token 校验发生在最后。** 它在权重循环之前。长度不匹配时 reader 与日志物化已经做完，只是省下了循环与输出构造；但错误码在此时就确定了，不会被后续的 reader 错误掩盖。

**误解七：以为日志只影响 `n_t`。** 它同时影响 `n`：`AddNew` 让 `n` 加一，`DeleteExisting` 让 `n` 减一，其他三种操作不动。只修正词频不修正总数，会让整条公式的分子分母同时偏掉。

**误解八：以为 IDF 权重可以大于一或小于零。** 都可以。`n_t = 0` 时权重远大于一（n=10 时约 3.09）， Rare 词查询值会被放大数倍；`n_t = n` 时权重只是接近零而非等于零，因为平滑项保证分子分母都非零。源码测试用 `clamped >= 0.0` 断言下界，没有上界。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/worker/src/execution/operators/idf.rs` | `Idf` / `IdfInput` / `IdfOutput` | 算子的配置、依赖与输出，query 与 key 两个字段 |
| `rust/worker/src/execution/operators/idf.rs` | `scale` | smoothed IDF 公式与 `nt.min(n)` 高估防御 |
| `rust/worker/src/execution/operators/idf.rs` | `IdfError` / `TokenLengthMismatch` | 五种内部错误与唯一的用户输入错误，错误码 InvalidArgument |
| `rust/segment/src/blockfile_metadata.rs` | `MetadataSegmentReaderShard` / `dimension_counts` | 按 key 取稀疏索引并查询每个词的文档频率 |
| `rust/segment/src/blockfile_metadata.rs` | `sparse_index_readers` / `legacy_sparse_index_reader` | 新版按 key 建索引与老版匿名索引的回退 |
| `rust/segment/src/blockfile_record.rs` | `RecordSegmentReaderShard` / `count` | 段内文档总数与日志记录的 hydrate 来源 |
| `rust/types/src/metadata.rs` | `SparseVector` / `from_triples` / `from_pairs` | 稀疏查询向量的三元组结构与两条输出路径 |
| `rust/types/src/metadata.rs` | `MetadataValue` | 日志更新里识别 SparseVector 的包装类型 |
| `rust/types/src/operation.rs` | `MaterializedLogOperation` | 决定旧计数是否扣减、n 是否增减的五种操作 |
| `rust/worker/src/execution/operators/fetch_log.rs` | `FetchLogOutput` | `Chunk<LogRecord>` 类型别名，IDF 的日志输入 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)：`idf.rs` 是本页所有符号的出处，测试文件里的数值断言可直接复核。
- [Okapi BM25：逆文档频率部分](https://en.wikipedia.org/wiki/Okapi_BM25)：IDF 公式的来源与平滑项的动机。
- [Chroma 官方文档：稀疏与全文检索](https://docs.trychroma.com/docs/collections/read)：稀疏向量与元数据 key 的用户侧配置方式。

## 与主核 / AI 的关系

主核的全文索引也有 IDF 加权，但那是在索引建立时把权重烘进 posting list 的全局统计量，查询时只做查表。Chroma 把这一步挪到查询侧，用一次段计数加日志修正确定当下权重，换来「写入即可影响排序」的时效性——刚删掉一篇常见词文档，下一次查询的权重就变了。这对 agent 工程有三条启示。

其一，**统计量要能跟上写入**。把文档频率当成静态配置会让排序在持续写入的集合里逐渐失真。Chroma 用「段基线 + 日志增量」的组合让计数跟随最新状态，代价是每次查询多两次 reader 构造。让 agent 设计检索服务时，应把统计更新延迟当作一等指标，而不只是索引更新延迟。

其二，**估计值的上界要显式防御**。稀疏索引的块量化高估 `n_t`，算子没有假装计数精确，而是用 `clamp` 把错误方向收敛到「权重最低」这一安全侧。凡是用了近似统计的地方，都要明确错误偏向哪边，并让偏向与业务安全方向一致。

其三，**唯一的用户输入错误要单独成类**。IDF 有五种内部错误，但只有 token 长度不匹配映射到 `InvalidArgument`。把「用户写错了」与「服务坏了」在错误码上分开，让调用方不必靠匹配字符串猜该重试还是该改请求。

其四，**声明了却不使用的字段要在文档里点出来**。`IdfInput.mask` 就是这样的字段。不点出来，读者会自己补一套不存在的过滤语义，进而把整套排序逻辑理解错——对 agent 写文档而言，指出「这里没有发生什么」和指出「这里发生了什么」同样重要。

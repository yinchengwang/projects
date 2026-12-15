---
project: chroma
feature: spann-posting-list
title: SPANN 分区与 PostingList：中心只进 HNSW，向量只进倒排
page_type: feature
schema_version: 2
refs:
  - path: rust/index/src/spann/types.rs
    symbols: [SpannIndexWriter, SpannIndexReader, SpannPosting, add_to_postings_list, append, rng_query, fetch_posting_list, is_deleted, is_outdated, try_delete_posting_list, determine_search_nprobe, MAX_REASSIGN_DEPTH, VersionsMapInner]
  - path: rust/types/src/spann_posting_list.rs
    symbols: [SpannPostingList, compute_size]
  - path: rust/types/src/spann_configuration.rs
    symbols: [InternalSpannConfiguration, SpannIndexConfig, split_threshold, search_nprobe]
  - path: rust/index/src/hnsw_provider.rs
    symbols: [HnswIndexProvider, HnswIndexRef]
  - path: rust/index/src/spann/utils.rs
    symbols: [rng_query, cluster, KMeansAlgorithmInput]
---

# SPANN 分区与 PostingList：中心只进 HNSW，向量只进倒排

## 先讲个场景

你要在一个上亿条的集合里查最近的十向量。如果照 HNSW 的路子把每一条向量都塞进图，图会大到装不进内存，查询时跳几十层也只覆盖图的一小片，想提高召回就得把 `ef_search` 拉到很大，延迟跟着涨。SPANN 换了一个思路：先把向量分成很多个簇，每个簇算一个中心，只有这些中心进 HNSW；真正的向量留在簇自己的一份 `SpannPostingList` 里。查询时在图里搜出最近的几个中心，再去把这些中心的倒排表整段拉出来算距离。

于是「亿级向量不用扫全部数据也能找到候选」这件事被拆成两个可以分别调的整数：中心图里搜几个入口，以及每个入口的倒排表有多长。前者由 `determine_search_nprobe` 决定，后者由 `split_threshold` 卡住上限——一条 posting 一旦超过阈值就被 k-means 劈成两半，所以任何一次拉取的代价都有天花板。

但这份设计带来一个必须讲清楚的对应关系：`head_id` 这个 `u32` 同时是 HNSW 里的节点编号和 `BlockfileWriter` 里 posting 的键。图里能搜到的中心，磁盘上必须有一份同名倒排；反过来，倒排表被回收掉之后，图里的中心也必须删除。这一页就沿着 `SpannIndexWriter` 与 `SpannIndexReader` 两条路径，把「中心与 PostingList 如何一一对应、写入时怎么维护、读取时怎么筛掉旧版本」讲透。

## 一句话职责

`SpannIndexWriter` 把每个分区中心写进 HNSW、把分区内的向量写进以 `head_id` 为键的 `SpannPostingList`；`SpannIndexReader` 先用 `rng_query` 在图里找若干最近中心，再用 `fetch_posting_list` 按同一 `head_id` 取回整段倒排、按 `versions_map` 过滤旧版本并去重，从而实现「只扫若干分区、不扫全库」的候选召回。

## 机制是什么

### 它解决什么

**一、把图索引的对象从「向量」换成「中心」。** `SpannIndexWriter` 的 `hnsw_index` 字段类型是 `HnswIndexRef`，里面只放中心向量；向量本身进的是 `posting_list_writer`。图的大小因此是中心数而不是记录数，`next_head_id` 只在「一条 posting 都没有最近的头」时才 `fetch_add`，也就是图的节点只在分区诞生时增长。

**二、把随机写变成顺序追加。** `add_to_postings_list` 先跑 `rng_query` 拿到最近头，再对每个头调 `append`。`append` 在分区锁内把新 id、版本、向量追加到三块数组的末尾，若长度还在 `split_threshold` 以内就直接 `set` 回 blockfile——这是典型的「读一整段、追加一条、写回一整段」，单条写入的代价与分区大小成正比，但分区大小被阈值钳住。

**三、用版本而不是原地删除。** `versions_map` 是一张 `RwLock<VersionsMapInner>`，`delete` 只把 id 的版本写成 `0`，不碰 posting；`update` 只把版本加一，再插一条新向量进倒排。旧条目仍躺在 posting 里，直到 `append`、`fetch_posting_list` 或 GC 碰巧扫过时才被 `is_outdated` 判定为过期并跳过。

### 它不解决什么

**不做精确最近邻。** 查询只打开 `determine_search_nprobe` 个中心，真正最近的向量可能落在没被打开的中心里。召回率由「中心数 × 每中心长度 × 打开的中心数」三者共同决定，SPANN 只给上界保证，不给精确性保证。

**不在写入时清理全部旧版本。** `delete` 是 O(1) 的版本置零，posting 里的僵尸条目要等后续读或 GC 才 disappear。所以刚做完一次大批量删除，posting 的物理长度不会立刻缩短。

**不替调用方决定距离函数。** `normalize` 只在 `DistanceFunction::Cosine` 时应用于写入向量，查询向量的归一化由 reader 的调用方负责；`params.space` 同时决定 k-means 聚类与 `rng_query` 用的距离。

### 上下游是谁

- **上游**：worker 的分布式向量段把一条条 `(offset_id, embedding)` 交给 `SpannIndexWriter::add` / `update` / `delete`；`InternalSpannConfiguration` 由集合 schema 转换而来，提供 `search_nprobe`、`split_threshold`、`write_nprobe` 等全部阈值。
- **中间**：`rng_query`（`spann/utils.rs`）包装 `hnsw_index.query`，按顺序施加 nprobe、epsilon 与 RNG 过滤；`cluster` 与 `KMeansAlgorithmInput` 提供分区分裂时的二聚类。
- **下游**：`SpannIndexFlusher::flush` 返回 `SpannIndexIds`，把 HNSW 索引与 posting/versions blockfile 的文件 id 交给段层持久化；查询侧 `SpannIndexReader` 用 `from_id` 从这些 id 重建三份读取器。

<figure class="wiki-viz" data-viz="chroma-sp38-cache" data-kind="cache-hierarchy" data-title="SPANN 从内存锁态到 Blockfile 再到对象存储的逐级下沉"></figure>

## 数据结构长什么样

### SpannPostingList：三个等长数组

`rust/types/src/spann_posting_list.rs` 里的定义只有三个字段：

```
pub struct SpannPostingList<'referred_data> {
    pub doc_offset_ids: &'referred_data [u32],
    pub doc_versions: &'referred_data [u32],
    pub doc_embeddings: &'referred_data [f32],
}
```

`doc_offset_ids` 与 `doc_versions` 一一对应，`doc_embeddings` 是摊平的 `len × dimensionality` 个 `f32`，第 i 条向量的区间是 `[i * dimensionality, (i + 1) * dimensionality)`。`compute_size` 把三段字节长度相加——它只算有效载荷，不含 blockfile 的块头。

这个布局的关键在于「embedding 不是指针数组而是连续浮点流」。好处是序列化时一整段 `extend_from_slice` 就能追加，坏处是任何一次删除或重排都要 `copy_within` 搬动浮点。`append` 里正是这么做的：先用 `local_indices` 记下哪些位置仍然有效，再按顺序把有效项搬到前缀，最后 `truncate(up_to_date_index * dimensionality)`。

### head_id：图节点与 blockfile 键的同一个整数

`SpannIndexWriter` 有 `hnsw_index: HnswIndexRef`、`posting_list_writer: BlockfileWriter`、`next_head_id: Arc<AtomicU32>`。当一个查询向量在图里找不到任何最近头（`rng_query` 返回空），`add_to_postings_list` 会 `next_head_id.fetch_add` 拿到新 id，然后用同一个 `next_id` 做两件事：`posting_list_writer.set("", next_id, &posting_list)` 与 `hnsw_index.add(next_id as usize, embeddings)`。

源码注释明确写了顺序不能反：**先写 posting 再写 hnsw**，否则中心一旦在图里可被搜到，却还没有倒排表，就成了一个悬空中心。反过来，`try_delete_posting_list` 在删掉一条 posting 之前先 `hnsw_index.delete(head_id as usize)`，保证图里搜不到之后才移除倒排。一添一删的顺序正好相反，共同守护同一个不变量：图里可见的中心必有倒排。

### versions_map：版本 0 即删除

`VersionsMapInner` 只有一个 `HashMap<u32, u32>`，被 `Arc<RwLock<...>>` 包住。`add_versions_map` 用 `insert(id, 1)` 建版本（计数从 1 开始），`delete` 用 `insert(id, 0)` 表示删除，`update` 先读当前版本再加一。`is_deleted` 判据是 `version == 0`；`is_outdated` 判据是「当前版本为 0，或者 posting 里记的版本小于当前版本」。

写入侧直接持有内存中的 `versions_map` 并随 `commit` 落盘；读取侧 `SpannIndexReader.versions_map` 是一个 `BlockfileReader<'me, u32, u32>`，从持久化文件里按 id 查版本。两侧的判定逻辑相同，只是数据来源不同——这也是 `fetch_posting_list` 要并行发 `future::try_join_all` 一次性取回所有 id 版本的原因。

### SpannIndexReader：三份读取器拼成一次查询

`SpannIndexReader` 字段是 `posting_lists`、`hnsw_index`、`versions_map`、`dimensionality`、`adaptive_search_nprobe` 与 `params`。`from_id` 要求 `hnsw_id`、`pl_blockfile_id`、`versions_map_blockfile_id` 三者都非空，缺一个就返回 `UninitializedIndex`；posting 与 versions 的 reader 用 `tokio::join!` 并发打开。

`from_id` 拿到的 `params` 是 `InternalSpannConfiguration`，里面 `search_nprobe`、`search_rng_epsilon`、`search_rng_factor`、`split_threshold`、`space` 共同决定读路径。注意 reader 并不直接存 `DistanceFunction`，而是每次从 `params.space.clone().into()` 现造一个——`space` 是可序列化的枚举，`DistanceFunction` 是运行期对象，边界就划在这里。

### 分区的「中心—倒排」对一览

| 对象 | 存放位置 | 键 | 谁写 | 谁读 |
|---|---|---|---|---|
| 中心向量 | `HnswIndexRef`（内存图 + 落盘四文件） | `head_id as usize` | `add_to_postings_list` / `spawn` | `rng_query` |
| 倒排表 | `BlockfileWriter/Reader` | `head_id`（`u32`） | `append` / `try_delete_posting_list` | `fetch_posting_list` |
| 点版本 | `VersionsMapInner` + blockfile | 点 `offset_id` | `add_versions_map` / `update` / `delete` | `is_outdated` |
| 下一个头号 | `next_head_id` + 持久化 | 单值 | `fetch_add` | `open` 时恢复 |

这张表把「同一个整数在四个位置出现」这件事摊开：`head_id` 在 HNSW 图里是 `usize` 偏移，在 posting blockfile 里是 `u32` 键，在分裂的临时数组 `new_head_ids` 里是 `i32`（ `-1` 表示尚未分配），落到 `SpannIndexIds` 时又变成一个可持久化的索引 id。四次类型转换都不做数值校验，因为值域保证来自 `next_head_id: AtomicU32` 这唯一的分配源——只要分配器不回绕，四处就天然一致。

`SpannIndexWriter` 的字段里还有 `cleaned_up_hnsw_index: Option<HnswIndexRef>`，它指向 GC 重建后的干净图。当 HNSW 侧触发 `FullRebuild` 策略时，写路径会先把新图挂到这个字段，确认可用后再替换 `hnsw_index`。这是「中心图与 posting 必须一致」不变量的另一面：图可以被整体换掉，但 posting 的键不变，因此换图之后同一批 `head_id` 依然指向同一批倒排。

还有一层容易被忽略的映射：`posting_list_partitioned_mutex` 是按 `head_id` 分区的异步互斥锁，而不是按点 id。这意味着两个更新同一个点的并发写，如果落到两个不同中心，可以并行推进；它们最终靠 `versions_map` 的版本号收敛，而不是靠锁串行化。锁的粒度选择再次印证了「中心是并行的单位、点是版本收敛的单位」这一分工。

<figure class="wiki-viz" data-viz="chroma-sp38-matrix" data-kind="matrix-grid" data-title="倒排条目保留判定矩阵：删除位、版本落后与重复 id 三条件的真假格"></figure>

## 怎么实现的

### 第一步：写入先发版本号

`SpannIndexWriter::add` 做了三件事：`add_versions_map(id)` 拿到版本并把点写进 `versions_map`；若 `distance_function == Cosine` 就把向量 `normalize`；然后 `add_to_postings_list`。`update` 的差别只在版本处理——它先读旧版本，旧版本为 0 就报 `VersionNotFound`（不允许更新已删除点），否则写 `curr_version + 1` 再走同一条 `add_to_postings_list`。`delete` 最短，只把版本置 0。

这条顺序很重要：版本号先于向量落盘，所以任何一次 `append` 拿到的 `version` 都已经在 `versions_map` 里登记过，`is_outdated` 的判定不会读到「版本表里还没有的点」。代价是一次写入要跨两个存储对象，版本表与 posting 之间不是原子事务，靠的是读侧的「就新不就旧」规则来收敛。

### 第二步：rng_query 找中心，不找点

`add_to_postings_list` 第一步 `let (ids, _, head_embeddings) = self.rng_query(embeddings).await?`。`rng_query` 把 `write_nprobe`、`Some(nreplica_count)`、`write_rng_epsilon`、`write_rng_factor` 与 `space` 一起传给 `spann/utils.rs` 的同名函数，在 HNSW 图上搜出若干最近中心，并依次施加 epsilon 剪枝与 RNG 剪枝。返回值里 `head_embeddings` 是 centers 的向量副本，供后续分裂时算「新头是否比旧头更近」。

注意写路径传了 `nreplica_count`，读路径 `SpannIndexReader::rng_query` 传的是 `None`——写要挑多个副本头新增，读只要若干入口，两者策略不同。写侧还顺手把 `num_rng_calls` 与 `num_centers_fetched_rng` 两个计数器 `fetch_add`，对应到 `SpannMetrics` 的 opentelemetry counter。

### 第三步：没有中心就造一个

`ids.is_empty()` 只在索引为空或所有点都被删过时出现。这时 `next_head_id.fetch_add` 分配新 id，然后按「先 posting 后图」的顺序落两处：构造一个只含单点的 `SpannPostingList` 写进 `posting_list_writer`，再检查 `hnsw_index` 容量——若 `hnsw_len + 1 > hnsw_capacity` 就 `resize(hnsw_capacity * 2)`——最后 `hnsw_index.add(next_id as usize, embeddings)`。

源码注释解释了为什么这种「每个并发首点各建一个头」是可以接受的：这种点数量很小，后续 GC 会把它们合并掉。也就是说，图的节点数并不是从一开始就最优，而是在写入过程中被 `split` 与 `merge_posting_lists` 不断修正。

### 第四步：有中心就 append，并在锁内顺手清理

`append(head_id, id, version, embedding, head_embedding, depth)` 拿的是 `posting_list_partitioned_mutex.lock(&head_id).await`——按头分区的异步互斥锁，保证同一个 posting 不会被并发改写，不同 posting 仍可并行。锁内先 `is_head_deleted`：若这个头已经从 HNSW 里删掉，就检查点是否也过期，没过期就 `drop(write_guard)` 释放锁后递归 `reassign`，深度超过 `MAX_REASSIGN_DEPTH`（4）就返回 `MaxReassignDepthExceeded` 让调度器重试，而不是静默丢点。

接着 `get_owned` 把整段 posting 读出来，`reserve_exact` 后把新 id、版本、向量追加到三数组。然后遍历所有 `doc_versions`，读 `versions_map` 把仍有效的位置记进 `local_indices`，`up_to_date_index` 统计有效条数。源码特意注明锁的获取顺序是为了防死锁，且这种「只在内存里筛掉过期项、不为无效向量分配空间」的做法比先物化全部 embedding 再筛省内存。

### 第五步：阈值之内写回，超过阈值就分裂

若 `up_to_date_index <= split_threshold`，`append` 走快路径：用 `local_indices` 把有效项压实到前缀，`truncate` 三个数组，再 `set` 回 blockfile，`num_pl_modified` 加一。这里有一个微妙的并发收敛：如果新追的点在 `append` 期间被别的线程重分配导致版本变化，`local_indices` 可能为空，源码选择直接 `return Ok(())`，把最终写入交由那次 reassign 负责。

若长度超过阈值，`num_splits` 加一，`local_indices` 被 `shuffle` 后作为 k-means 样本索引，构造成 `KMeansAlgorithmInput` 交给 `cluster`，`k` 固定为 2。分裂后的每个新头都要跑 `collect_and_reassign_split_points`：逐点比较到旧头与新头的距离，只有「新头更近」（NPA check，`new_dist > old_dist` 才重分配）的点才迁走，迁完还对每个新头 `try_delete_posting_list` 清理空表。分裂本身会递归触发 append，所以整条链用 `depth` 参数封顶。

### 第六步：删除头之前先删图节点

`try_delete_posting_list` 是「图与倒排必须一致」的执行者。它同样先拿分区锁，若 `is_head_deleted` 为真就直接返回；否则读 posting，逐条跑 `is_outdated`，只有当 `outdated_count == doc_offset_ids.len()`（整段全过期）时，才先在 hnsw 写锁里 `delete(head_id as usize)`，再从 `posting_list_writer` 删掉这条 posting。两个操作的顺序是「先图后倒排」，与创建时的「先倒排后图」严格相反。

`is_head_deleted` 的实现有点绕：它不查单独的删除标记，而是 `hnsw_index.get(head_id)`，只要不是 `Ok(Some(_))` 就认为头已删。源码留了 TODO 说应该从 hnswlib 拿准确错误而不是靠错误类型猜。这意味着一个「查询失败」与「节点不存在」会被同等对待，是读侧可见的一个粗糙边界。

### 第七步：读侧先定 nprobe

`SpannIndexReader::determine_search_nprobe(collection_num_records_post_compaction, k)` 先算下界 `min_nprobe = ceil(k * 20 / split_threshold)`——注释写「至少查 20 倍于 k 的点」，再除以每簇容量得到至少要开几个簇。上界则分支：`adaptive_search_nprobe` 为真时按集合规模给 24（≤50 万）、32（≤100 万）或 64（更大）；为假时直接用 `params.search_nprobe`。最后返回 `max(optimal, min)`。

这一步把「召回预算」变成了单个整数：k 变大或 `split_threshold` 变小都会抬高下界，集合变大则会抬高自适应上界。`rng_query` 把这个整数当 nprobe， epsilon/factor 取 `search_*` 版本，且传 `None` 给 replica 数——查询不要求每个簇都有多个副本头。

### 第八步：fetch_posting_list 拉整段并双重过滤

`fetch_posting_list(head_id)` 先用 `posting_lists.get("", head_id)` 取回 `SpannPostingList`，空表直接返回空向量。否则先 `future::try_join_all` 并行查所有 `doc_offset_id` 的当前版本，收不齐就报 `VersionsMapNotFound`。然后遍历每个位置：若 `is_version_outdated(actual_versions[index], res.doc_versions[index])` 为真就跳过；若 `unique_ids` 已含这个 id 也跳过；否则切出 `doc_embeddings[index * dimensionality..(index + 1) * dimensionality]` 构造一个 `SpannPosting` 返回。

这里有两个值得记的细节。第一，版本过滤在前、去重在后，所以一个 id 的旧版本条目不会「占位」挡掉新版本——旧条目先被过滤掉，新条目才进 `unique_ids`。第二，返回的 `SpannPosting` 只带 `doc_offset_id` 与 `doc_embedding`，不带版本；版本信息在这一层被消费掉，上层只看到干净的候选。

### 第九步：split 之外的回收动作

`SpannIndexWriter` 还有一整套围绕 posting 的维护函数，它们都建立在同一个「读整段—筛有效—写整段」骨架上。`get_up_to_date_count` 只数有效条数；`remove_outdated_entries` 用 `local_indices` 压实；`merge_posting_lists` 把小簇并进近邻；`garbage_collect_head` 处理头的回收；`eligible_to_gc` 按阈值判断一个头是否该进回收队列。它们共用 `versions_map` 与分区锁，因此与写入路径互斥。

这套机制解释了为什么 SPANN 的版本回收不能简单做「物理删除」：一条 posting 里可能同时有 id 的旧版本和新版本，物理删除一个条目得先确认它确实是旧版本，而这需要读 `versions_map`。所以回收总是「读—判—压实—写」，不是单点删除。

### 第十步：commit 把内存态变成可持久化的 flusher

`SpannIndexWriter::commit(self)` 消费自身，返回 `SpannIndexFlusher`。它分别提交 posting blockfile、versions-map blockfile 与 max-head-id blockfile，再提交 HNSW 索引；`flush` 返回 `SpannIndexIds`，里面是三份文件 id 加一个 hnsw id。关键点在于 `commit` 之后 writer 不再可用，任何后续写入都必须新建 writer 并 `from_id` 打开已有文件——这是 Rust 所有权在存储层上的直接体现，避免「提交后继续改内存态造成落盘分叉」。

也正因为 `commit` 消费 self，一层写入的边界天然就是一次段封口：worker 每攒够一批就提交一次，读者通过新返回的 id 看到不可变快照，旧 id 仍可被其他读者继续使用。这与 WAL3 的「片段不可变、清单换指针」是同一套哲学在不同层的体现。

### 第十一步：一次写入的递归封顶

`MAX_REASSIGN_DEPTH = 4` 贯穿 split → reassign → append → split 整条链。`append` 追到已删头时会检查 `depth > MAX_REASSIGN_DEPTH`，`collect_and_reassign_split_points` 也带 `depth` 并在超过时把剩余重分配推迟到下一次顶层写入。源码注释写得很直白：超过深度时若返回 `Ok(())` 会把点从索引里丢掉，所以必须返回错误让调度器重试。

这条封顶是 SPANN 写入路径上最重要的活性保障：没有它，两个互相靠近的分区在持续分裂与合并下可以让一次 insert 无限递归，而调用方看不到任何失败。有了它，最坏情况变成「一次写入失败、重试一次」，代价可观测、可恢复。

<figure class="wiki-viz" data-viz="chroma-sp38-tree" data-kind="tree-ops" data-title="查询沿 HNSW 中心图推进到若干 head 再展开 PostingList 的遍历路径"></figure>

## 一次操作里数据怎么变

一次 `add(42, e)` 到一次 `search` 的形态演变：

1. **版本登记**：`add_versions_map(42)` 把 `versions_map[42] = 1`，Cosine 空间下 `e` 被 `normalize`。此时图与倒排都还没动。
2. **找头**：`rng_query(e)` 在图里搜出两个最近中心，假设是 `head_id = 7` 与 `head_id = 19`，并带回它们的中心向量。若图为空则走 `ids.is_empty()` 分支建新头，这里假设图非空。
3. **追加**：对 7 与 19 各跑一次 `append`。分区锁内读出各自 posting，把 `(42, 1, e)` 追加到三数组末尾，筛掉过期项。若 19 的长度越过 `split_threshold`，走 k-means 二分裂，新头号由 `next_head_id.fetch_add` 分配，新头也追加进图。
4. **落盘**：`commit` 把两份被改过的 posting、版本表与图一起封成新文件，`flush` 返回 `SpannIndexIds`。所有旧 id 继续可读。
5. **查询**：`fetch_posting_list(7)` 与 `fetch_posting_list(19)` 各拉回一段 `SpannPostingList`，`future::try_join_all` 并行查版本，`doc_version == 1` 与当前版本相等 → 保留；`unique_ids` 让 42 只出现一次。
6. **删后再查**：`delete(42)` 把版本写成 0，`fetch_posting_list` 里 `is_version_outdated(0, 1)` 为真 → 42 被跳过。posting 的物理长度没变，直到下一次 `append` 压实或 GC 回收这个头。

这六步里最值得记住的是 **id 的四次身份变换**：写入侧是「点 id 42 + 版本 1」，append 后变成 posting 里的一条三元组，commit 后变成 blockfile 的一个 `head_id → SpannPostingList` 条目，查询后变成 `SpannPosting { doc_offset_id: 42, doc_embedding: e }`。每一步都有明确的 owning 函数，出问题可以逐段定位。

把这六步再放大一层看，能发现三个不同步的时刻，它们决定了「写完立刻查」和「封段后查」的差异。第一个时刻在第 1 步与第 2 步之间：`versions_map` 已经登记了版本 1，但 posting 与图都还没动，此时若有并发查询打开旧快照，它看不到 42——这是可接受的，因为写入还没提交。第二个时刻在第 3 步与第 4 步之间：内存锁态里 42 已经进了两段 posting，但 blockfile 还没 `set` 落盘，查询若从已提交的旧 `SpannIndexIds` 读，同样看不到 42。第三个时刻在 `commit` 与 `flush` 之间：flusher 已经冻结了内存态，但对象存储里还没有文件，只有 `flush` 返回新 id 之后，读者才能通过新 id 看到这批数据。

这三个窗口说明 SPANN 提供的是「按 id 的快照可见性」，而不是「写入即可见」。一次段封口返回的新 id 就是一条新的可见性边界：拿旧 id 的读者继续看旧快照，拿新 id 的读者才看到 42。writer 消费自身（`commit(self)`）的设计保证了不存在「提交后又改内存态」的第四条路径，从而让这条边界干净利落。

对一次 `search` 而言，同样的边界体现在候选的完整性上：第 5 步里 nprobe 决定开几个中心，若 42 落在未被打开的第 31 号中心里，即使它已经完整落盘、版本有效，这次查询也拿不到它。这不是一致性问题，而是近似检索的固有取舍——召回预算用整数暴露出来，调参的人因此知道自己在拿什么换延迟。

## 关键取舍

**中心进图、点进倒排，而不是点也进图。** 图的大小从 O(记录数) 降到 O(分区数)，代价是召回从「图搜索保证」退化为「分区覆盖保证」——没被 nprobe 命中的簇里的点直接错过。`determine_search_nprobe` 的 `k * 20 / split_threshold` 就是在给这个损失设下界。

**追加写整段，而不是单点更新。** posting 是三块连续数组，追加与压实都很便宜，但任何一次修改都要整段 `set` 回 blockfile。分区大小被 `split_threshold` 钳住，所以最坏写入代价有上界；这也是为什么分裂阈值既是召回旋钮也是写入放大旋钮。

**版本标记删除，而不是物理删除。** `delete` 是 O(1) 的一次 hashmap 写，但把清理成本推迟到读侧与 GC。好处是删除不阻塞写入、不搬动浮点数组；坏处是刚删完的一段 posting 仍然占空间，且 `scan()` 这类调试接口必须自己再做一次版本过滤。

**先 posting 后图、删时先图后 posting。** 这对相反的顺序用两个写操作换来「图里可见的中心必有倒排」这一不变量。代价是两步之间不是原子事务，崩溃窗口里可能留下孤立 posting——但因为图里还看不到它，这个孤立对象对查询不可见，属于可容忍的垃圾。

## 边界与常见误解

**误解一：以为 `head_id` 只是 HNSW 的内部编号。** 它同时是 posting blockfile 的键，创建时 `next_id` 被同时写进两处，删除时也必须先从图里摘掉。`hnsw_index` 与 `posting_list_writer` 是同一份逻辑分区的两个索引面。

**误解二：以为 `delete` 会把向量从 posting 里删掉。** 它只把 `versions_map` 里的版本写成 0。posting 里的旧条目仍在，直到 `append` 压实、`fetch_posting_list` 过滤或 `garbage_collect_head` 回收。刚删完时 `compute_size` 不会变小。

**误解三：以为 `update` 等于「删了再插」且会立刻生效。** 它把版本加一再插一条新向量，旧向量留在原 posting 里。读侧靠 `is_outdated` 选新版本，所以同一 id 在一段 posting 里出现两次是正常状态，不是数据错误。

**误解四：以为 `determine_search_nprobe` 直接返回 `params.search_nprobe`。** 它返回 `max(optimal, ceil(k*20/split_threshold))`，且 `adaptive_search_nprobe` 为真时 optimal 由集合规模分三档给出。配置里那个值只是下界之一，不是最终值。

**误解五：以为 `rng_query` 的 epsilon/factor 过滤只在查询时做。** 写路径也做，且用 `write_*` 系列阈值并传 `nreplica_count`，读路径传 `None`。同一个函数被两种策略复用，阈值来源不同。

**误解六：以为深度封顶 `MAX_REASSIGN_DEPTH` 是性能优化。** 它是活性保障：超过深度时返回 `Ok(())` 会把正在追的重分配点从索引里静默丢掉，所以源码选择返回错误让调度器重试。把它当性能参数调大会引入丢点风险。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/index/src/spann/types.rs` | `SpannIndexWriter` | 写侧主体：版本登记、rng_query、append、分裂与回收 |
| `rust/index/src/spann/types.rs` | `SpannIndexReader` | 读侧主体：nprobe 决策、拉 posting、版本过滤与去重 |
| `rust/index/src/spann/types.rs` | `add_to_postings_list` | 新建头时「先 posting 后图」的顺序守护 |
| `rust/index/src/spann/types.rs` | `append` | 分区锁内追加、压实与 k-means 分裂 |
| `rust/index/src/spann/types.rs` | `try_delete_posting_list` | 删头时「先图后倒排」的顺序守护 |
| `rust/index/src/spann/types.rs` | `fetch_posting_list` | 并行查版本、按版本过滤并按 id 去重 |
| `rust/index/src/spann/types.rs` | `determine_search_nprobe` | 召回预算到打开中心数的换算 |
| `rust/types/src/spann_posting_list.rs` | `SpannPostingList` | 三数组倒排布局与 `compute_size` |
| `rust/types/src/spann_configuration.rs` | `InternalSpannConfiguration` | `split_threshold`、`search_nprobe` 等阈值的来源 |
| `rust/index/src/hnsw_provider.rs` | `HnswIndexRef` | 中心图句柄，写入与查询共用的图对象 |
| `rust/index/src/spann/utils.rs` | `rng_query` | nprobe/epsilon/RNG 三段过滤的包装 |

## 参考

- [Chroma 官方仓库](https://github.com/chroma-core/chroma)：`rust/index/src/spann/` 下 writer、reader、utils 与 quantized_spann 的完整实现，本页所有符号的出处。
- [SPANN: Highly-efficient Billion-scale Approximate Nearest Neighbor Search](https://arxiv.org/abs/2111.08566)：分区中心进图、倒排表存原始向量的设计来源，以及 nprobe 与分区大小的取舍分析。

## 与主核 / AI 的关系

主核的向量层若要做大规模近似检索，SPANN 给出的可迁移经验是：**给图索引换一个更小的索引对象**，把大对象留在可顺序扫的连续块里，再用一个整数（这里是 nprobe）把「扫多少」暴露成旋钮。对 AI 应用来说，RAG 召回阶段常常在「内存放不下全量向量」与「延迟不能随数据量线性涨」之间卡住；中心图加倒排把这两个约束拆开，使调参变成两件独立的事。

但要警惕版本语义的复杂度：这里的删除是逻辑标记、读侧才过滤、GC 才回收，三层异步加起来意味着「刚删完立刻查」与「 compaction 后查」看到的空间占用不同。给 agent 设计类似的索引接口时，要么把这种最终一致性写进契约，要么像这里一样把版本判定集中在 `is_outdated` 一处，避免每个调用点各写一套规则。

---
project: chroma
feature: quantized-spann-center-search
title: QuantizedSpann 中心搜索与量化：双中心图、旋转码本与簇内粗排
page_type: feature
schema_version: 2
refs:
  - path: rust/index/src/spann/quantized_spann.rs
    symbols: [QuantizedSpannIndexWriter, QuantizedDelta, QuantizedSpannIds, QuantizedSpannFlusher, add, rotate, navigate, rng_select, register, spawn, balance, scrub, rebuild_on_drift, commit, finish, open]
  - path: rust/index/src/spann/utils.rs
    symbols: [query_quantized_cluster, cluster]
  - path: rust/segment/src/quantized_spann.rs
    symbols: [QuantizedSpannSegmentReaderShard, navigate, rotate, get_cluster, get_version]
  - path: rust/worker/src/execution/operators/quantized_spann_center_search.rs
    symbols: [QuantizedSpannCenterSearchInput, QuantizedSpannCenterSearchOutput]
  - path: rust/worker/src/execution/operators/quantized_spann_bruteforce.rs
    symbols: [QuantizedSpannBruteforceOperator, QuantizedSpannBruteforceInput, QuantizedSpannBruteforceOutput]
  - path: rust/worker/src/execution/orchestration/quantized_spann_knn.rs
    symbols: [QuantizedSpannKnnOrchestrator]
---

# QuantizedSpann 中心搜索与量化：双中心图、旋转码本与簇内粗排

## 先讲个场景

你已经读过普通 SPANN：中心进 HNSW、向量进 PostingList，查询开若干个中心后把整段原始向量拉回来算距离。现在集合维度是 1536，簇里躺着几百条 `f32` 向量，每拉一个簇就是几百乘 1536 乘 4 字节的原始浮点。一次查询开几十个簇，光搬运这些浮点就把内存带宽吃满——真正算距离的指令反而成了次要开销。

QuantizedSpann 的答案是：把簇里的向量在写入时就压成 4 比特码（`Code::<4>`），查询时在压缩表示上做粗排，不解码回原始向量。但压缩会引入方向偏差，所以它在量化之前先乘一个随机正交旋转矩阵 `rotation`——把残差的方向「打散」到各维，让标量量化对各个方向一视同仁。还有一个更隐蔽的问题：旋转之后，中心本身也在变；如果全局量化中心漂移得太多，量化索引里存的码就对不上新中心了，于是写入收尾时有 `rebuild_on_drift` 这一步专门检测并重建。

更复杂的是，这里其实有**两个**中心图，不是一个：`raw_centroid` 存原始旋转中心，供写入导航；`quantized_centroid` 带着 `quantization_center` 参数，供读取时搜簇。两个图存的是同一批 `cluster_id`，但距离计算的数值路径不同。查询侧先 `rotate` 查询向量，再用量化中心图 `navigate` 拿到簇 id 列表，再逐簇用 `query_quantized_cluster` 在 4 比特码上打分。这一页就把「旋转—量化—双中心图—簇内粗排」这条链从写入一路拆到 worker 编排，把每一步改了哪些字段、谁持有谁讲清楚。

## 一句话职责

`QuantizedSpannIndexWriter` 把向量旋转后以 4 比特码存进按 `cluster_id` 分区的 `QuantizedCluster`，同时在 `raw_centroid` 与 `quantized_centroid` 两个 USearch 索引里维护中心；查询侧 `QuantizedSpannKnnOrchestrator` 先旋转查询、在量化中心图里搜出若干簇，再对每个簇跑 `query_quantized_cluster` 在码上做带版本过滤的粗排，最后归并截断。

## 机制是什么

### 它解决什么

**一、用 4 比特码替代原始向量做簇内打分。** `QuantizedCluster` 里存的是 `codes: &[u8]` 而不是 `f32` 向量。`Code::<4>::size(dim)` 等于 12 字节头加 `packed_len(dim)`，后者是 `padded_dim_4bit(dim) * 4 / 8`——每维 4 比特，且维度先补齐到 256 的倍数。相比之下原始向量是 `dim * 4` 字节，1536 维就是从 6144 字节压到约 780 字节，一个数量级的差距。

**二、旋转让标量量化各向同性。** `rotate` 对 Cosine 先 `normalize`，再乘 `&self.rotation * ColRef::from_slice(...)`。`rotation` 是 `create` 时用 `UnitaryMat { dim, standard_normal: StandardNormal }` 采出的随机正交矩阵，写入与读取必须用同一份——它被存进 `embedding_metadata` blockfile 的 `PREFIX_ROTATION` 前缀下，`open` 时按列读回并 `Mat::from_fn(dimension, dimension, |i, j| columns[j].2[i])` 重建。矩阵一旦不一致，所有码和查询就全对不上。

**三、双中心图承担不同职责。** `raw_centroid` 是 `quantization_center: None` 的普通 USearch 索引，`navigate` 走它——写入时要找「原始旋转空间里最近的中心」。`quantized_centroid` 是 `quantization_center: Some(center)` 的索引，读取侧 `QuantizedSpannSegmentReaderShard` 持有的就是它，查询时 `navigate` 走量化路径。两者用同一个 `USearchIndexConfig`（除量化中心外），由 `flush` 分别落盘成 `raw_centroid_id` 与 `quantized_centroid_id`。

### 它不解决什么

**不减少打开的簇数量。** 这一点最容易被清单里那句「量化粗排能把打开的簇数量压下去」误导。打开多少簇由 `navigate(query, count)` 的 `count` 决定，也就是 worker 传入的搜索预算；量化改变的是**每个簇内**的打分成本，不是簇的数量。

**不做精确距离。** `query_quantized_cluster` 用 `Code::<4>::distance_query` 给出的是估计值，靠 `rabitq_distance_query` 的 `correction / norm / radial` 三个头字段还原内积。它是 RaBitQ 的无偏估计，维度越高误差越小，但不是精确距离。

**不共享单比特路径。** `Code::<1>` 的位运算打分路径（Hamming + popcount）虽然存在于同一 crate，但 QuantizedSpann 的簇内打分走的是 `Code::<4>` 的 `distance_query`——`query_quantized_cluster` 里硬编码 `Code::<4, &[u8]>::size` 与 `Code::<4, &[u8]>::new`。单比特是另一页的主题。

### 上下游是谁

- **上游**：`SpannIndexConfig` 提供 `write_nprobe`、`nreplica_count`、`write_rng_epsilon/factor`、`split_threshold`、`merge_threshold`、`center_drift_threshold`、`search_*` 等全部阈值；`create` 用它们配置两个 USearch 索引。
- **中间**：`rng_select` 施加 epsilon 与 RNG 过滤；`rebuild_on_drift` 在 `finish` 阶段检查全局量化中心是否漂移。
- **下游**：worker 侧 `quantized_spann_knn.rs` 把一次查询拆成 LoadCenter → CenterSearch → 每簇 LoadCluster + Bruteforce → KnnMerge 五类算子，输出 `RecordMeasure` 交给上层投影。

<figure class="wiki-viz" data-viz="chroma-qs39-graph" data-kind="graph-relate" data-title="中心搜索结果如何扇出到簇加载与量化粗排算子的持有关系"></figure>

## 数据结构长什么样

### QuantizedDelta：内存里的簇暂存

```
#[derive(Clone)]
struct QuantizedDelta {
    center: Arc<[f32]>,
    codes: Vec<Arc<[u8]>>,
    ids: Vec<u32>,
    length: usize,
    versions: Vec<u32>,
}
```

五个字段必须严格对齐：`ids[i]`、`versions[i]`、`codes[i]` 是同一条记录的三面，`length` 是当前有效条数，`center` 是这个簇的中心向量。`append` 一次往四个向量里各 `push` 一个值并把 `length += 1`；`scrub` 时用 `swap_remove` 同时删四处的无效项，再把 `length` 重写成 `ids.len()`。`swap_remove` 是 O(1) 但会打乱顺序，这在码与 id 同步移动的前提下是安全的——它不依赖任何顺序不变式。

注意 `codes` 的元素是 `Arc<[u8]>`，每个码单独引用计数；`commit` 时再 `flat_map(|c| c.iter())` 摊平成一整段 `Vec<u8>` 写进 `QuantizedCluster`。设计意图是让 split/merge 时重用的码只需克隆 `Arc`，不复制字节。

### QuantizedCluster：磁盘上的簇形态

`rust/types/src/quantized_cluster.rs` 里 `QuantizedCluster<'data>` 有 `center`、`codes`、`ids`、`versions` 四个 borrowed slice，`compute_size` 把四段字节相加。还有 `QuantizedClusterOwned` 用四个 `Vec` 持有同样的数据，并提供两个方向的 `From` 转换——读取侧 `get_cluster` 返回 Owned，粗排时 `QuantizedCluster::from(&owned)` 借回来，避免整簇复制。

### QuantizedSpannIds：五个文件身份

```
pub struct QuantizedSpannIds {
    pub embedding_metadata_id: Uuid,
    pub prefix_path: String,
    pub quantized_centroid_id: IndexUuid,
    pub quantized_cluster_id: Uuid,
    pub raw_centroid_id: IndexUuid,
    pub scalar_metadata_id: Uuid,
}
```

五个 id 对应五份持久化对象：旋转矩阵与量化中心（embedding_metadata）、量化簇（quantized_cluster）、长度/下一簇号/版本（scalar_metadata）、量化中心图、原始中心图。读取侧 `from_segment` 要求这五个路径键全部存在，少一个就报 `uninitialized segment`——这与普通 SPANN 只需三份 id 形成鲜明对比。

### 写侧的四张并发表

`QuantizedSpannIndexWriter` 的内存态由四张 DashMap/DashSet 组成：`cluster_deltas: DashMap<u32, QuantizedDelta>` 是簇暂存，`embeddings: DashMap<u32, Arc<[f32]>>` 是旋转后向量的缓存（split 时要重新量化），`tombstones: DashSet<u32>` 记录被 drop 的簇 id，`versions: DashMap<u32, u32>` 是每个点的当前版本。另有一张 `balancing: DashSet<u32>` 作为正在平衡中的簇去重集，防止同一个簇被并发 balance。

`remove(id)` 只做 `*entry += 1` 并返回新版本——QuantizedSpann 没有「版本 0 即删除」的约定，更新统一表现为版本递增。这一点和普通 SPANN 的 `versions_map` 语义不同，读侧的版本比较逻辑也就不同：`is_valid(id, version)` 要求全局版本**等于**记录版本，而不是「不小于」。

### blockfile 前缀：一份文件里塞三类数据

`commit` 写三份 blockfile，但用前缀区分条目：`PREFIX_LENGTH`、`PREFIX_NEXT_CLUSTER`、`PREFIX_VERSION` 进 scalar_metadata（值都是 `u32`）；`PREFIX_CENTER`、`PREFIX_ROTATION` 进 embedding_metadata（值是 `Vec<f32>`）；量化簇用空前缀写进 quantized_cluster。两个 singleton 键都是 `SINGLETON_KEY = 0`——`next_cluster_id` 与全局量化中心各占一份文件里的第 0 号键，靠前缀隔离。

值得停下来看一眼尺寸账：`embedding_metadata` 里 `PREFIX_ROTATION` 逐列写 `dim` 个长度为 `dim` 的 `Vec<f32>`，所以一个 1536 维索引的旋转矩阵本身就要 `1536 × 1536 × 4 ≈ 9 MB`。它是五份文件里最重的一份，且只在 `create` 时写入（`commit` 里 `if self.file_ids.is_none()` 才写列），`open` 时按 `PREFIX_ROTATION..=PREFIX_ROTATION` 一次性 `get_range` 读回。这个「写一次、每次打开必读」的形态解释了为什么读取侧专门校验列数与列长——矩阵一旦与落盘的码不在同一个旋转空间，所有距离估计都会静默错位，而校验是唯一能提前拦住它的关卡。

`scalar_metadata` 则相反，它是三类小值混在一份 `u32→u32` blockfile 里：`length` 按簇号索引、`PREFIX_NEXT_CLUSTER` 只有一个 singleton、`version` 按点号索引，三者都塞进同一份 `u32→u32` blockfile。`open` 时用三次 `get_range` 把三类前缀分别捞出来，还原成 `cluster_lengths: DashMap`、`next_cluster_id: AtomicU32` 与 `versions: DashMap`。尤其要注意 `cluster_lengths` 的用途：它并不是为了记录「当前有多少条」这么简单，`open` 要靠它为每个簇预建一个 `QuantizedDelta`——中心从 `raw_centroid.get(cluster_id)` 取，长度从这张表取，codes/ids/versions 留空等 `load` 时懒加载。也就是说，磁盘上的 `length` 字段是内存 delta 的「骨架」，决定了打开索引时哪些簇会进入可写状态。

最后看 `QuantizedCluster` 的 codes 布局：`chunk(code_size)` 把一整段字节切成每条记录的码，`code_size = Code::<4>::size(dim)`。1536 维时它是 12 字节头加 `padded_dim_4bit(1536) * 4 / 8 = 768` 字节，共约 780 字节；对照原始向量 `1536 × 4 = 6144` 字节，压缩比约 7.9 倍。四个 slice 同步 append、同步 `swap_remove` 的纪律，正是为了让落盘时 `flat_map(|c| c.iter())` 能直接摊平成一段连续 codes 而与 ids/versions 逐条对齐——内存布局对落盘形态的迁就在这里体现得淋漓尽致。

<figure class="wiki-viz" data-viz="chroma-qs39-collection" data-kind="collection-state" data-title="写入过程中四张并发表与两个中心图此刻实际装着的元素"></figure>

## 怎么实现的

### 第一步：add 先把向量旋转进量化空间

`add(id, embedding)` 先校验 `embedding.len() == dimension`，不符就返回 `DimensionMismatch { expected, got }`。然后 `rotate(embedding)` 得到 `Arc<[f32]>`，塞进 `embeddings` 缓存。接着用 `config.write_nprobe.unwrap_or(default_write_nprobe())` 作 `count` 调 `navigate(&rotated, write_nprobe)`——注意这一步走的是 `raw_centroid`，也就是未量化的原始中心图，因为写入要按真实距离找簇。

`navigate` 的实现只有一行：`raw_centroid.search(query, count)`，错误包成 `QuantizedSpannError::CentroidIndex`。它不做 epsilon/RNG 过滤——过滤在下一步 `rng_select` 里做。这一步的设计把「图上搜候选」与「挑哪些候选落点」分开，两个步骤可以用不同阈值。

### 第二步：rng_select 用两道过滤挑副本簇

`rng_select(candidates)` 先取 `first_distance = candidates.distances.first().copied().unwrap_or(0.0)`，然后逐个候选施加两道过滤。第一道 epsilon：`if (distance - first_distance).abs() > write_rng_epsilon * first_distance.abs() { break; }`——因为候选按距离升序，一旦偏离首距离超过相对阈值就可以直接 break，不必继续。第二道 RNG：若已选中的某个中心 `sel` 满足 `write_rng_factor * distance(center, sel).abs() <= distance.abs()`，就跳过当前候选——这是相对邻域剪枝，避免把彼此太近的中心都选上。最后 `nreplica_count` 是硬上限。

两道过滤都用 `unwrap_or(default_*)` 兜底。值得注意的是 epsilon 比较里 `first_distance` 取绝对值，因此 inner-product 空间下距离为负时也可用，但阈值的相对意义会随符号变化——这是配置时要留意的一处细节。

### 第三步：remove 增版本，register 写码

`add` 拿到 `rng_cluster_ids` 后调 `remove(id)` 把 `versions[id]` 加一，得到新版本。然后 `register(id, rotated, &rng_cluster_ids, version)`：对每个目标簇，先用 `centroid(cluster_id)` 取中心，再 `let code = Code::<4>::quantize(&embedding, &centroid)` 算出 4 比特码，`append(cluster_id, id, version, code)` 把它追加进 delta。若 `len > split_threshold`，把这个簇 id 放进 `staging` 返回。

这里有一个关键分支：如果所有目标簇都取不到中心（`centroid` 返回 None）或都 append 失败，`registered` 仍为 false，此时 `register` 会 `Code::<4>::quantize(&embedding, &embedding)` 用向量自己当中心，构造一个只含单点的 `QuantizedDelta` 并 `spawn` 出新簇。这对应「索引为空、找不到任何簇」的初始情形——和普通 SPANN 的 `ids.is_empty()` 分支是同一类逻辑，只是这里把「没有可用中心」而不是「图查询为空」当作触发条件。

### 第四步：spawn 分配簇号并同时写两个图

`spawn(delta)` 用 `next_cluster_id.fetch_add(1, Ordering::Relaxed)` 拿到新簇号，把 delta 插进 `cluster_deltas`，然后**两次** `add(cluster_id, &center)`：一次进 `raw_centroid`，一次进 `quantized_centroid`。两个索引共享同一批 id，但量化中心索引会按 `quantization_center` 重新解释向量。这一步解释了为什么读取侧只要打开 `quantized_centroid_id` 就能搜到全部簇，而写入侧必须同时维护两个 id。

### 第五步：balance 串起 scrub、split、merge

`add` 对 `register` 返回的每个 staging 簇 `Box::pin(self.balance(cluster_id, 0)).await`。`balance` 先 `if !self.balancing.insert(cluster_id) { return Ok(()) }` 去重——同一个簇正在平衡就跳过。然后 `scrub(cluster_id)`：`load` 缺失的持久化条目，再用 `swap_remove` 删掉 `!is_valid(id, version)` 的项，返回新长度。接着按长度分叉：`len > split_threshold` 走 `split`，`len > 0 && len < merge_threshold` 走 `merge`，收尾 `balancing.remove`。

`scrub` 的 `load` 有个细节：`if cluster_deltas.get(&cluster_id).is_none_or(|d| d.ids.len() >= d.length) { return Ok(()) }`——只有当前 delta 的元素数小于声明长度时才去 blockfile 补读，避免重复加载。`load` 时用 `Code::<4, &[u8]>::size(dimension)` 切 `persisted.codes.chunks(code_size)`，逐条 push，保证码与 id、version 对齐。

### 第六步：split 用二聚类重组，merge 并进近邻

`split(cluster_id, depth)` 先 `drop(cluster_id)`——从两个中心图里 `remove`，把 id 记进 `tombstones`，并从 `cluster_deltas` 取出 delta；`drop` 还会 `load_raw(&ids)` 把有效点的原始旋转向量补进 `embeddings` 缓存。然后过滤出仍有效的 `(id, version, embedding)`，用 `utils::split` 做二聚类得到左右中心与两组点。若点数不超过阈值就 `spawn(delta)` 把原簇放回去；否则为两组各造一个 `QuantizedDelta`，码用 `Code::<4>::quantize(emb, &left_center)` 重新算——因为中心变了，原来的码不能直接用。

`merge(cluster_id, depth)` 先 `navigate(&source_center, write_nprobe)` 找邻居，挑第一个不等于自己的簇作为目标，把有效条目 append 过去，再 drop 掉源簇。两者都有 `if depth > MAX_BALANCE_DEPTH { return Ok(()) }` 的递归封顶——这里的 `MAX_BALANCE_DEPTH = 4` 与普通 SPANN 的 `MAX_REASSIGN_DEPTH = 4` 是两条独立的链。

### 第七步：finish 收尾并检测量化中心漂移

`finish(&mut self, usearch_provider)` 必须在 `commit` 之前调用。它先对所有 mutated 簇 `scrub`，再找出 `length == 0` 的簇逐个 `drop`，最后 `rebuild_on_drift(usearch_provider)`。

`rebuild_on_drift` 把所有簇中心逐维求平均得到 `new_center`，算 `diff = new_center - self.center` 的平方范数 `drift_dist_sq`，与 `center_drift_threshold.powi(2) * center_norm_sq` 比较。超过阈值就重建两个 USearch 索引（都走 `OpenMode::Create`），把所有簇中心重新 `add` 进去，并把 `self.center = new_center.into()`。这一步之所以必要，是因为量化中心是编码的参考点——参考点漂移而码不变，粗排结果就会系统性偏差。重建后 commit 会把新中心写进 `PREFIX_CENTER`。

### 第八步：commit 写三份 blockfile，flush 收五个 id

`commit(self)` 消费 writer，创建三个 `BlockfileWriterOptions`（都 `ordered_mutations()`，量化簇另设 `max_block_size_bytes(cluster_block_size)`），若 `file_ids` 存在就对 quantized_cluster 与 embedding_metadata `fork` 原文件。`cmek` 非空时给三份都加 `with_cmek`。

量化簇写入时先收集「有变更的簇 id + tombstones」，排序后逐个 `set` 或 `delete`。scalar_metadata 写三类：按簇号排序的 `PREFIX_LENGTH`、单条 `PREFIX_NEXT_CLUSTER`、按点号排序的 `PREFIX_VERSION`。embedding_metadata 写 `PREFIX_CENTER` 单条，以及仅在新建索引时（`file_ids.is_none()`）逐列写 `PREFIX_ROTATION`。

`QuantizedSpannFlusher::flush(self)` 依次 flush 三个 blockfile，再 `usearch_provider.flush()` 两个中心图，返回五个 id。注意 `flush` 先取 id 再 flush——`flusher.id()` 在 flush 前后都可调用，但源码选择先取，和 RecordSegmentFlusher 的做法一致。

### 第九步：读取侧先旋转、再搜量化中心图

worker 的 `QuantizedSpannKnnOrchestrator` 把查询拆成算子链。`QuantizedSpannLoadCenterOperator` 打开 reader；`Knn` 作为 `Operator<QuantizedSpannCenterSearchInput, QuantizedSpannCenterSearchOutput>` 的 `run` 只有三行：

```
let rotated_query = input.reader.rotate(&self.embedding)?;
let cluster_ids = input.reader.navigate(&rotated_query, input.count)?;
Ok(QuantizedSpannCenterSearchOutput { cluster_ids, rotated_query: rotated_query.into() })
```

`reader.rotate` 与写入侧 `writer.rotate` 是同一个变换：Cosine 先 normalize，再乘同一份 rotation。这一步是双中心图能对齐的前提——查询必须和写入落在同一个旋转空间里。`reader.navigate` 走的是 `quantized_centroid.search(rotated_query, count)`，返回 `result.keys`（簇 id），不返回距离——距离在簇内粗排时重新算。

`reader` 的 `from_segment` 从段的 `file_path` 里解析五个 key，校验 prefix 一致，读回 rotation 矩阵（校验列数与列长都等于 dimension）与量化中心，然后打开量化中心图、量化簇 reader、scalar_metadata reader，并对 `PREFIX_VERSION` 做 `load_blocks_for_prefixes` 预热——把版本块提前塞进 blockfile 缓存，避免粗排时每条记录都远端 GET。

### 第十步：每簇独立粗排，版本与过滤在闭包里

`QuantizedSpannBruteforceOperator.run` 把 `QuantizedClusterOwned` 借成 `QuantizedCluster`，调 `query_quantized_cluster(&cluster, &rotated_query, &distance_function, predicate)`。`predicate` 是一个闭包：`input.global_versions.get(&id) != Some(&version)` 就返回 false（版本必须精确相等），再按 `SignedRoaringBitmap::Include(rbm) => rbm.contains(id)` 或 `Exclude(rbm) => !rbm.contains(id)` 做过滤。

`query_quantized_cluster` 先预计算 `c_norm`、`c_dot_q`、`q_norm`、`r_q`（查询减中心），然后按 `Code::<4>::size(center.len())` 切 codes，逐条 `Code::<4>::new(code_bytes).distance_query(distance_fn, &r_q, c_norm, c_dot_q, q_norm)`。`seen` 去重、`predicate` 过滤，最后按距离 `sort_unstable` 排序返回 `SearchResult`。算子把 `keys` 与 `distances` zip 成 `RecordMeasure`，`truncate(self.count)` 后交给 KnnMerge。

这一步是整页的核心：**量化真正省下的是「拉原始向量 + 算浮点距离」这件事**，簇内每条记录只解一个 12 字节头加几十字节码，用 `f32::dot` 在补齐到 256 倍的 grid 向量上算一次内积，再代进 `rabitq_distance_query` 的公式。高维场景下这比搬运 `dim * 4` 字节的原始向量便宜得多。

### 第十一步：编排器把结果汇入统一归并

`QuantizedSpannKnnOrchestrator` 实现了一串 `Handler`：`KnnLog` 结果 → LoadCenter → CenterSearch → 对每个 `cluster_id` 发 `QuantizedSpannLoadClusterInput` 与 `QuantizedSpannBruteforceInput` → 每簇输出 `QuantizedSpannBruteforceOutput { records }` → `KnnMergeOutput`。它与普通 HNSW 的 `KnnOrchestrator` 共用 `KnnMergeOperator` 与 `Merge { k: fetch }`，因此量化路径与普通路径在结果合并这一层是同构的——区别只在候选是怎么算出来的。

这也解释了为什么量化路径可以整条替换而不动投影层：对上层而言，量化簇粗排返回的仍是 `Vec<RecordMeasure>`，排序键 `measure: f32` 的含义（距离）没变，只是精度从精确估计退化为 RaBitQ 估计。

<figure class="wiki-viz" data-viz="chroma-qs39-steps" data-kind="step-machine" data-title="一次 add 中 QuantizedDelta 五个字段被逐步改写的状态机"></figure>

## 一次操作里数据怎么变

一次 `add(id=42, e)` 到一次量化查询，形态演变如下：

1. **旋转**：`rotate(42 的向量)` 得到 `rotated`，写进 `embeddings[42]`。Cosine 空间下先 normalize，再左乘 1536×1536 的 rotation，结果仍是一个 1536 维 `f32` 向量——旋转不改维度，只改方向分布。
2. **导航**：`navigate(rotated, write_nprobe)` 在 `raw_centroid` 图上搜出若干候选中心；`rng_select` 施加 epsilon 与 RNG 过滤，假设选出簇 7 与簇 19。
3. **版本**：`remove(42)` 把 `versions[42]` 从 0（缺省）增到 1，返回新版本 1。
4. **注册**：对簇 7 与 19 各算 `Code::<4>::quantize(rotated, center)`，得到一个含 12 字节头和约 780 字节 packed 的码，`append` 进各自 delta 的 `codes/ids/versions`，`length += 1`。
5. **收尾**：若某簇 `length > split_threshold`，`balance` 触发 scrub/split；`finish` 全局 scrub 后检查 `center` 漂移，超过阈值就重建两个中心图；`commit` + `flush` 产出五个文件 id。
6. **查询**：查询向量经同一 rotation 旋转，`quantized_centroid.search(rotated_q, count)` 返回簇 id 列表，每个簇用 `query_quantized_cluster` 在码上打分、按版本精确匹配过滤、去重排序，截成 `RecordMeasure` 交给 KnnMerge。

六步里最值得记的是 **码与版本的绑定**：`codes[i]`、`ids[i]`、`versions[i]` 三者同步 append、同步 swap_remove、同步 commit，任何一处错位都会让查询匹配到错误的码。`QuantizedDelta` 用四个平行向量而不是一个结构体数组，是为了让 `commit` 能直接摊平成 `QuantizedCluster` 的四个 slice——这是一种「为落盘形态优化内存布局」的选择，代价是维护对齐的责任全落在 `append`/`scrub`/`load` 三个函数上。

再把这六步按可见性切开，会看到与普通 SPANN 相同的「提交边界」，但多了一层漂移风险。旋转矩阵在第 1 步就已确定，贯穿写入与查询；量化中心在第 5 步可能被 `rebuild_on_drift` 改写。假设一次 `add` 让簇中心整体外移，`finish` 算出 `drift_dist_sq > threshold² × center_norm_sq`，于是重建两个索引并更新 `self.center`——但此时已有码是按旧中心算出的 `Code::<4>::quantize(embedding, old_center)`，若 `rebuild_on_drift` 只重建索引而不重算码，新中心图与旧码之间就产生了系统性偏差。源码的做法是把中心漂移控制在一个小阈值内（`center_drift_threshold`），让旧码在阈值内仍近似有效，而不做全量重新量化——这是「写入成本」与「召回精度」之间一个静默的折中，不在任何注释里明说，只能从 `rebuild_on_drift` 只重建索引、不触碰 `codes` 看出来。

查询侧的边界则是五个文件的原子性：`from_segment` 要求五个路径键全部存在，少一个就报 `uninitialized segment`。这比普通 SPANN 的三文件要求更严格，也更必要——rotation 丢了查询无法对齐，量化中心丢了簇搜索失效，raw 中心丢了后续写入无法导航，版本块丢了粗排无法过滤。五份文件必须同生共死，这正是 `QuantizedSpannFlusher::flush` 一次性返回五个 id 的意义：它们不是一个索引的五个可选缓存，而是同一次封段的五个切面。

## 关键取舍

**旋转矩阵换量化精度。** 乘一个随机正交矩阵不改变向量内积与距离关系（正交变换保距），却让残差各维方差更均匀，4 比特标量量化的误差因此更均匀。代价是写入与读取必须共享同一份矩阵，且矩阵本身要持久化（1536×1536 个 `f32`，约 9 MB），`embedding_metadata` 因而成为五份文件里最重的一份。

**两个中心图换导航与检索的分离。** `raw_centroid` 给写入按真实距离找簇，`quantized_centroid` 给读取按量化距离搜簇。好处是两条路径的阈值与索引参数可以独立（`OpenMode::Create` 与 `OpenMode::Fork` 也各自独立），坏处是 `spawn` 与 `rebuild_on_drift` 必须同时维护两者，漏掉一个就出现「写入能找到、查询搜不到」的不对称。

**码复用换 split 成本。** `codes` 存成 `Vec<Arc<[u8]>>`，split/merge 时重用的码只克隆 `Arc`。但中心一旦变化，码必须重新量化——`split` 里对左右两组点重新调 `Code::<4>::quantize`，就是为此。`Arc` 省的是复制，省不了重算。

**精确版本匹配换一致性。** 读侧用 `global_versions.get(&id) != Some(&version)` 过滤，而不是普通 SPANN 的「不小于」。这让一次更新后旧码立即失效，不需要「版本 0 即删除」的约定；代价是 `remove` 必须先于 `register` 完成，否则新码会带上旧版本被误杀——`add` 里 `remove` 排在 `register` 之前正是这个原因。

## 边界与常见误解

**误解一：以为量化能减少打开的簇数量。** 不能。打开多少簇由 `navigate` 的 `count`（来自 worker 的搜索预算）决定；量化减少的是每个簇内打分的字节数与计算量。把两者混为一谈会误调参数——想提高召回该调 count，想降低内存带宽才调量化位数。

**误解二：以为查询侧用 `raw_centroid` 搜簇。** 不。读取侧 `QuantizedSpannSegmentReaderShard` 只持有 `quantized_centroid`，`raw_centroid_id` 在 `from_segment` 里被显式忽略（注释写 `not needed for the reader`）。写入侧才用 `raw_centroid` 导航。

**误解三：以为 `Code::<1>` 的 Hamming 路径也用在 QuantizedSpann 上。** 不。`query_quantized_cluster` 硬编码 `Code::<4>`，走 unpack grid + `f32::dot` + `rabitq_distance_query` 的路径，不用位运算。单比特的 `distance_quantized_query` 是独立模块。

**误解四：以为 `finish` 是可选的收尾调用。** 不是。它负责 scrub、删空簇和 `rebuild_on_drift`；跳过它，漂移的量化中心会被原样写进 `PREFIX_CENTER`，后续查询在偏移的参考点上做码估计，召回会系统性变差。源码注释明确写 `Must be called before commit()`。

**误解五：以为 `versions` 用「版本 0 即删除」语义。** 不。QuantizedSpann 的 `remove` 只是版本递增，`is_valid` 要求精确相等；这与普通 SPANN 的 `is_deleted(version) == (version == 0)` 是两套规则。跨页阅读时不要把普通 SPANN 的删除语义套过来。

**误解六：以为 `rotation` 在 `open` 时重新随机生成。** 不。`create` 时用 `UnitaryMat` 采样一次，commit 写进 `PREFIX_ROTATION`，open 时按列读回并校验列数/列长等于 dimension。若 `open` 时重新采样，所有已落盘的码全部失效——这也是为什么读取侧要专门校验矩阵尺寸。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/index/src/spann/quantized_spann.rs` | `QuantizedSpannIndexWriter` | 写侧主体：add、rotate、navigate、rng_select、register |
| `rust/index/src/spann/quantized_spann.rs` | `QuantizedDelta` | 簇内存暂存的五字段结构与 swap_remove 清理 |
| `rust/index/src/spann/quantized_spann.rs` | `rebuild_on_drift` | 量化中心漂移检测与双中心图重建 |
| `rust/index/src/spann/quantized_spann.rs` | `QuantizedSpannFlusher` | 三 blockfile + 两中心图落盘，返回五 id |
| `rust/index/src/spann/utils.rs` | `query_quantized_cluster` | 簇内 4 比特码粗排与版本/过滤闭包 |
| `rust/segment/src/quantized_spann.rs` | `QuantizedSpannSegmentReaderShard` | 读取侧：旋转、量化中心搜索、簇与版本读取 |
| `rust/worker/src/execution/operators/quantized_spann_center_search.rs` | `QuantizedSpannCenterSearchOutput` | 中心搜索产出的 cluster_ids 与 rotated_query |
| `rust/worker/src/execution/operators/quantized_spann_bruteforce.rs` | `QuantizedSpannBruteforceOperator` | 每簇粗排算子的谓词与截断 |
| `rust/worker/src/execution/orchestration/quantized_spann_knn.rs` | `QuantizedSpannKnnOrchestrator` | LoadCenter→Search→LoadCluster+Bruteforce→Merge 编排 |

## 参考

- [Chroma 官方仓库](https://github.com/chroma-core/chroma)：`rust/index/src/spann/quantized_spann.rs`、`rust/segment/src/quantized_spann.rs` 与 `rust/worker/src/execution/{operators,orchestration}/quantized_spann_*`，本页所有符号的出处。
- [RaBitQ: Quantizing High-Dimensional Vectors for Efficient Approximate Nearest Neighbor Search](https://arxiv.org/abs/2405.12497)：随机旋转、残差标量化与无偏距离估计的理论来源，对应 `rabitq_distance_query` 的推导。
- [SPANN: Highly-efficient Billion-scale Approximate Nearest Neighbor Search](https://arxiv.org/abs/2111.08566)：分区中心图加倒排的原始设计，QuantizedSpann 在其上加了量化层。

## 与主核 / AI 的关系

主核若要做高维向量的低成本召回，QuantizedSpann 给出一条清晰的分层：**导航用未量化中心图、检索用量化中心图、簇内打分用压缩码**。三个层次各有自己的误差预算，互不混淆。对 AI 应用来说，RAG 召回常卡在「向量维度高、内存带宽贵」这一关；把簇内打分从浮点搬运换成 4 比特码内积，是在不牺牲「开几个簇」这个召回旋钮的前提下，单独压低单簇成本。

但要记住旋转矩阵与量化中心的持久化责任：它们一旦丢失或不一致，整个索引静默失效——查询仍能返回结果，只是结果全错。给 agent 设计类似的压缩索引时，应当把「变换参数与数据同生命周期」做成硬约束（像这里的五文件 id 一起返回、少一个就拒绝打开），而不是在文档里提醒调用方别忘了保存矩阵。

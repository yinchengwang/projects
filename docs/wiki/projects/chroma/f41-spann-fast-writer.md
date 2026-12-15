---
project: chroma
feature: spann-fast-writer
title: FastSpannIndexWriter 快速建段：内存暂存、末尾一次性提交
page_type: feature
schema_version: 2
refs:
  - path: rust/index/src/spann/fast_writer.rs
    symbols: [FastSpannIndexWriter, SpannPostingListOwned, HeadData, WriteStats, rng_query, add_to_postings_list, insert_to_posting_list, append, scrub_posting_list, split_posting_list, commit]
  - path: rust/types/src/spann_configuration.rs
    symbols: [InternalSpannConfiguration, write_nprobe, nreplica_count, write_rng_epsilon, write_rng_factor, split_threshold, merge_threshold, reassign_neighbor_count, default_write_nprobe, default_nreplica_count, default_split_threshold]
  - path: rust/types/src/spann_posting_list.rs
    symbols: [SpannPostingList, compute_size]
  - path: rust/index/src/spann/types.rs
    symbols: [SpannIndexFlusher, GarbageCollectionContext]
---

# FastSpannIndexWriter 快速建段：内存暂存、末尾一次性提交

## 先讲个场景

有一批 200 万条向量要灌进一个还没建好的 SPANN 集合。如果走普通的 `SpannIndexWriter`，每来一条向量就要在 blockfile 里定位它归属的 posting list、读出旧列表、追加、再写回去；中心向量还要在 HNSW 里同步增删。写到对象存储上时，这些随机小写入会被放大成大量往返。

`FastSpannIndexWriter` 是给这种"一次性大批量导入"准备的路径。它把中心（`heads`）、版本（`versions`）、向量（`embeddings`）都放在进程内的 `DashMap` 里，`add` 只改这些内存表；删中心、拆簇、并簇也只在内存里做。真正写到 blockfile 的动作被推迟到 `commit`：它遍历内存里的每个 head，把暂存的三条平行数组（`ids` / `versions` / `embeddings`）拍平成 `SpannPostingList`，按顺序 `set` 进 blockfile，再 `commit`。于是"两百万次随机写"变成"每个中心一次顺序写 + 一次提交"。

这条路径的"快"到底来自哪里？不是来自多线程流水线——源码里没有为每个阶段开一个 worker 线程。它来自三个具体的工程决定：**用内存 HashMap 换掉逐条随机 IO**、**用末尾分批提交换掉逐条落盘**、**用 RNG 规则把一条向量复制到少数几个中心而不是全部近邻**。这一页就沿 `fast_writer.rs` 的真实代码把这三件事摊开，顺带说清它和 `SpannIndexWriter` 的边界在哪里。

## 一句话职责

`FastSpannIndexWriter` 把 SPANN 的中心图与 posting list 的写操作先全部暂存在 `DashMap`（`heads` / `versions` / `embeddings` / `deleted_heads`），用 `rng_query` 选中心、`append` 追加、`scrub_posting_list` 与 `split_posting_list` 维护簇大小，最后在 `commit` 里一次性把 posting list、版本表与 HNSW 中心图写进 blockfile 并返回 `SpannIndexFlusher`。

## 机制是什么

### 三条平行数组构成一个 posting list

`SpannPostingListOwned` 是内存里的暂存结构，只有三个字段：`ids: Vec<u32>`、`versions: Vec<u32>`、`embeddings: Vec<Arc<[f32]>>`。三者下标一一对应——第 i 个 id 的版本是 `versions[i]`，向量是 `embeddings[i]`。这个"平行数组"形态与落盘形态 `SpannPostingList` 完全对齐：后者是 `doc_offset_ids` / `doc_versions` / `doc_embeddings`，只不过向量被拍平成一个 `f32` 缓冲区。`commit` 里那段 `flat_map(|e| e.iter().cloned())` 就是把 `Vec<Arc<[f32]>>` 变成连续 `Vec<f32>` 的桥。

为什么用三条数组而不是 `Vec<(u32, u32, Arc<[f32]>)>`？因为写入时必须能追加、删除时能按下标收敛，而且落盘格式本来就分三列。平行数组让 `insert_to_posting_list` 只做三次 `push`，让 `scrub` 阶段三个向量同步 `retain`，不需要解构元组。代价是三条数组必须始终等长——代码没有显式断言，靠"只通过 `insert_to_posting_list` 与 `scrub` 两条入口修改"这个约定维持。

### 一个中心携带哪些状态

`HeadData` 把中心和它的簇绑在一起：`centroid: Arc<[f32]>`、`posting_list: SpannPostingListOwned`、`length: u32`。`length` 是簇的当前条目数，直接拿去和 `InternalSpannConfiguration.split_threshold` 比较，避免每次都读 `posting_list.ids.len()`。`heads: Arc<DashMap<u32, HeadData>>` 以 `head_id` 为键，可以被多个并发 `add` 同时更新——`insert_to_posting_list` 拿到的是 `get_mut` 的写锁，另一个线程想改同一个 head 会在这里排队。

`FastSpannIndexWriter` 自身还持有 `next_head_id: Arc<AtomicU32>`（新中心的 id 分配器）、`hnsw_index: HnswIndexRef`（中心图的可读写引用）、`deleted_heads: Arc<DashMap<u32, ()>>`（待删中心集合）、`gc_context: GarbageCollectionContext`（回收策略），以及 `stats: WriteStats`。`WriteStats` 是一组 `Arc<AtomicU32>` / `Arc<AtomicU64>` 计数器，记录 `num_pl_modified`、`num_heads_created`、`num_heads_deleted`、`num_reassigns`、`num_splits`、`num_merges` 等，在 `commit` 里由 `emit_counters` 统一上报 OTel。这些计数器是观测点，不参与数据路径决策。

### 副本与分层：HNSW 管中心，posting list 留在底层

<figure class="wiki-viz" data-viz="chroma-fw-layer" data-kind="layer-graph" data-title="同一个 head 在 HNSW 各层的副本与它唯一的一份 posting list"></figure>

要理解这张图，先要拆掉一个常见误解：SPANN 的 posting list **不在 HNSW 的分层图里**。HNSW 里只存中心向量（`head_id -> centroid`），`rng_query` 在图上搜的是"离这条向量最近的几个中心"。一旦中心选定，向量本体被写进 `heads[head_id].posting_list`，那是 blockfile 上的一个独立键值项，和 HNSW 的层完全没有关系。

所以图里的"分层"是 HNSW 自己的分层：某个 head 作为点插入 HNSW 后，可能同时出现在上层和底层（每层的邻居集合各自独立）；但它对应的 posting list 只有一份，挂在 `heads` 里。查询时走中心图找到 head，再按 `head_id` 去取 posting list——这是 SPANN "中心做导航、向量留倒排"的分工，也是为什么批量导入的难点集中在"如何给向量挑中心"而不是"如何把向量塞进图"。

### 选中心的两个阈值

`rng_query` 用 `InternalSpannConfiguration` 里四个写入参数挑中心：`write_nprobe` 是 HNSW 上先取多少个候选（默认 32），`write_rng_epsilon` 是候选距离的相对容忍度（默认 5.0），`nreplica_count` 是最多复制几份（默认 8），`write_rng_factor` 是 RNG 剪枝的严格度（默认 1.0）。

它先向 HNSW 查 `k = write_nprobe` 个中心，按 `distance <= (1 + epsilon) * distances[0]` 过滤出一个"差不多近"的集合；注意距离可能为负（内积语义），代码对"两个都为负"的情况反转比较方向。然后按 RNG 规则逐个试探：若当前候选与已选中心的相对距离满足 `rng_factor * dist <= distance`，就拒绝它——因为已有的中心已经"遮住"了它。最后返回最多 `nreplica_count` 个 `(id, distance, centroid)` 三元组。

这套规则决定了批量导入的写放大上限：一条向量最多被写进 8 个 posting list，而不是被写进"所有近邻中心"。默认 `write_nprobe=32` 保证候选池足够大，`write_rng_epsilon=5.0` 允许相当宽的近邻范围，两者配合让 RNG 剪枝有得选。

### 分叉点：没有中心就造一个

`add_to_postings_list` 有一个关键分叉。若 `rng_query` 返回的 `ids` 为空（只可能发生在索引全空、或此前的数据全被删掉，以及并发插入的头几条），就用 `next_head_id.fetch_add(1)` 拿一个新 id，构造只含这一条向量的 `SpannPostingListOwned`，先 `heads.insert` 再写 HNSW。注释明确写"Insert into heads DashMap before HNSW (ensures head is set up before becoming discoverable)"——顺序反了的话，另一个线程可能从 HNSW 搜到一个还没有 `HeadData` 的中心，在 `rng_query` 的 `self.heads.get()` 处被跳过。

若 `ids` 非空，就对每个返回的中心调 `append`。`append` 先 `insert_to_posting_list` 拿到写入后的 `current_length`，若它不超过 `split_threshold` 就结束；一旦超阈值，进入 `scrub_posting_list`——先清理已删除或过时条目，再看是否需要 `split_posting_list`。这是第二个分叉点：簇"变脏"和簇"变大"是两件不同的事，分开处理。

<figure class="wiki-viz" data-viz="chroma-fw-flow" data-kind="flow-chart" data-title="add 沿 rng_query 结果在新建中心、普通追加与超阈值拆分之间的分叉"></figure>

## 数据结构长什么样

### 临时结构与落盘结构的对应

| 结构 | 形态 | 谁持有 |
|---|---|---|
| `SpannPostingListOwned` | 三条平行 `Vec`（ids / versions / embeddings） | `HeadData.posting_list` |
| `HeadData` | `centroid` + `posting_list` + `length` | `heads: DashMap<u32, HeadData>` |
| `SpannPostingList` | 三个切片引用（doc ids / versions / embeddings） | `commit` 里临时构造，交给 blockfile |
| `WriteStats` | 11 个 `Arc<AtomicU32/U64>` | `FastSpannIndexWriter.stats` |

`SpannPostingList` 的 `compute_size` 用来估算一条 posting list 的字节数，blockfile 在决定块分割时会用到它。这意味着"攒多少条再落盘"不是固定的：向量维度越高，`compute_size` 给出的单条开销越大，一个 block 能装的条目越少。以 768 维 f32 向量为例，单条向量的本体就是 3072 字节，加上 id 与版本各 4 字节，一个 1MB 的块大约只能装三百多条；换到 1536 维则减半。这个估算只用于块大小规划，不改变逻辑上的簇划分——`split_threshold` 数的是条目条数，不是字节数，所以高维向量会让同一个 posting list 占更多物理块。

### 三条数组为什么不用元组向量

表面上 `Vec<(u32, u32, Arc<[f32]>)>` 更自然：一条记录把三个字段绑在一起，不会出现"长度不一致"这类错误。源码选择三条平行数组，是因为读写两端都按列组织。写入端 `insert_to_posting_list` 只需三次 `push`，删除端 `scrub_posting_list` 用 `retain` 按列同步收缩；读取端 `commit` 拍平时需要把向量列 `flat_map` 成连续缓冲，而 id 列与版本列直接以切片形式交给 `SpannPostingList`——如果存的是元组，每次提交都要先做一次列式转置，反而多一遍拷贝。平行数组把"列式"这个落盘形态提前到了内存阶段，代价是把等长不变量交给代码约定而非类型系统保证。

### DashMap 的并发边界

`heads` / `versions` / `embeddings` / `deleted_heads` 都是 `Arc<DashMap<..>>`，这意味着不同 `head_id` 的写入可以真正并行，而同一 `head_id` 只在 `insert_to_posting_list` 的 `get_mut` 期间串行。`rng_query` 里读 `heads.get()` 拿的是读锁，拿到 `centroid` 的 `Arc` 后就立刻释放，不会在 HNSW 查询期间长期持锁——这一点很关键，否则新中心的 `heads.insert` 会被查询阻塞。`next_head_id` 用 `AtomicU32` 而不是锁，是因为分配 id 只需要一次原子加法，不需要保护其他状态。四个 DashMap 之间没有跨表事务：一次 `add` 会先写 `versions` 再写 `embeddings` 最后写 `heads`，中途异常会留下部分状态，这也是为什么这条路径只用于"可整体重试的批量导入"，而不是在线写入。

### 字段顺序与宽度为什么重要

`HeadData` 里 `length: u32` 排在最后，是因为它只是个计数缓存；真正决定 posting list 内容的是前两个字段。`SpannPostingListOwned` 的三条数组顺序固定为 ids→versions→embeddings，因为 `commit` 里的 flatten 代码按这个顺序读：先 `&head_data.posting_list.ids`，再 `&...versions`，最后才是拍平的 `doc_embeddings`。任何一次字段重排而忘记改 `commit`，都会把 id 当成版本写进去。

`next_head_id` 用 `AtomicU32` 而不是 `Mutex<u32>`，是因为分配 id 是唯一一次原子操作，不需要在整个 `add` 期间持锁。`versions` 用 `DashMap<u32, u32>` 按文档 id 存版本号：新增走 `add_versions_map`，更新走 `update` 里的 `get_mut` 加一并写回，删除把版本置 0。`is_deleted(version)` 就是判版本是否为 0——删除不是物理移除条目，而是写一个 tombstone 版本，由后续 `scrub_posting_list` 统一清理。

### 配置字段的实际取值

`InternalSpannConfiguration` 里与本页直接相关的默认值：`write_nprobe = 32`、`nreplica_count = 8`、`write_rng_epsilon = 5.0`、`write_rng_factor = 1.0`、`split_threshold = 50`、`merge_threshold = 50`、`reassign_neighbor_count = 64`。测试里为了快速触发拆分，把 `split_threshold` 改成 100、`reassign_neighbor_count` 改成 8、`merge_threshold` 改成 50——这说明这些参数确实是热路径的旋钮，不是摆设。

值得注意的是 `merge_threshold` 默认 50 与 `split_threshold` 默认 50 相等。簇长度掉到 50 以下会尝试并入邻近簇，涨到 50 以上会尝试拆分；中间没有明确的滞回区间，实际行为由 `try_merge_posting_list` 与 `split_posting_list` 各自的额外条件（比如是否能找到合适的合并目标）来稳定。

<figure class="wiki-viz" data-viz="chroma-fw-struct" data-kind="struct-layout" data-title="FastSpannIndexWriter 与 HeadData、SpannPostingListOwned 的字段顺序和宽度"></figure>

## 怎么实现的

### from_id 的三条装配分支

`FastSpannIndexWriter::from_id` 是构造入口。它接收 `hnsw_id`、`versions_map_id`、`posting_list_id`、`max_head_id_bf_id` 四个可选 id，每条都对应"复用还是新建"的分支：`hnsw_id` 有值就 `hnsw_index_from_id`（`fork` 已有索引），否则 `create_hnsw_index`；`versions_map_id` 有值就 `load_versions_map_and_cluster_data` 读出版本与中心，否则给两个空 `DashMap`；`posting_list_id` 有值就 `fork_postings_list` 并同时拿一个 `BlockfileReader`，否则 `create_posting_list`。`max_head_id_bf_id` 有值就从 blockfile 里读 `MAX_HEAD_OFFSET_ID`，读失败或缺失时回退到 1。

这个设计让同一份 writer 既能"从零建段"也能"接着已有段继续写"。批量导入通常走全 None 的分支：所有内存表从空开始，末尾一次提交生成全新的不可变文件——这也解释了为什么它叫 FastWriter 而不是普通 writer：它不擅长就地小改，擅长从零造一整段。

### add 的写路径

`add(id, embedding)` 做四件事：先 `add_versions_map(id)` 拿版本号；再按 `params.space` 转成 `DistanceFunction`，若是 Cosine 就 `normalize` 向量（RNG 剪枝用相对距离，必须先归一化）；然后把归一化向量存进 `embeddings: DashMap<u32, Arc<[f32]>>`；最后 `add_to_postings_list`。注意 `Arc<[f32]>` 的共享：同一个向量的 `Arc` 被存进 `embeddings` 表，又被 `clone` 后塞进每个命中中心的 posting list——多份引用指向同一块向量数据，没有复制向量本体。

`update` 走另一条路：在 `versions` 里把当前版本加一，若当前版本为 0（已删除）就直接报 `VersionNotFound`；然后重新归一化、覆盖 `embeddings`、再调一次 `add_to_postings_list`。旧版本条目留在原 posting list 里，由 `is_outdated` 在 `scrub` 时识别。`delete` 则把版本置 0，同样不碰 posting list 本体。

### scrub 与 split 的两级维护

`scrub_posting_list` 先遍历列表，用 `is_deleted(version)`（版本为 0）和 `is_outdated(id, version)`（版本表里的当前值比列表里的大）筛掉过时条目，再重写 `HeadData.posting_list`。清理之后若长度仍超过 `split_threshold`，才进入 `split_posting_list`。

`split_posting_list` 的实质是一次局部重聚类：它把原簇的向量喂给 `cluster`（KMeans 风格），得到两个新中心，然后把原 posting list 里的点按新中心重新分配，走 `collect_and_reassign_split_points`。`collect_and_reassign` 系列函数也会处理"邻近点重分配"（`collect_and_reassign_nearby_points`）和"小簇合并"（`try_merge_posting_list`），三者共用 `reassign` 原语。`ReassignReason` 枚举把触发原因分成 `Split`、`Nearby`、`Merge` 三类，代码按原因走不同的样本选择策略。

这里有一个性能取舍：`split` 会调用 KMeans，比单纯追加重得多；但只在簇超过阈值时发生，而阈值默认 50 意味着大约每 50 条才触发一次。批量导入时大量向量同时涌入，同一簇可能被多个并发 `add` 同时判定超阈值——`insert_to_posting_list` 持有 `get_mut` 锁直到函数返回，所以第二个线程看到的是已经追加后的长度，不会重复触发同一个 `split`。

### commit 的一次性提交

`commit(self)` 是整条路径的收口，分三段，每段用一个 `Stopwatch` 记录延迟：

1. **posting list**：遍历 `heads`，跳过空列表，把三条平行数组拍成 `SpannPostingList`，`posting_list_writer.set("", head_id, &pl)`；再遍历 `deleted_heads`，对每个被删中心 `delete::<u32, &SpannPostingList>`；最后 `commit::<u32, &SpannPostingList>()` 拿到 `pl_flusher`。
2. **版本表**：新建一个 writer，把 `versions` 里的全部条目写入、`commit`，拿到 `versions_map_flusher`。
3. **HNSW 中心图**：把 `hnsw_index` 里的数据持久化，拿到 `hnsw_flusher`。

三者打包成 `SpannIndexFlusher` 返回。`emit_counters` 在开头先把 `WriteStats` 里的计数上报——这是唯一一次统一观测点，所以运行期指标是"整批导入的汇总"，不是逐条曲线。

关键的顺序约束体现在注释里："先 heads 后 HNSW"保证中心在可被发现前已经就绪；`commit` 里则反过来——posting list 先写、版本表其次、中心图最后。这个顺序保证了即使中途失败，也不会出现"中心图指向一个还没有 posting list 的 head"的中间状态。

### 为什么这比逐条 upsert 快

把成本拆开算：逐条 upsert 的每次写要（a）HNSW 查中心、（b）读 posting list、（c）写 posting list、（d）写版本、（e）改中心图。FastWriter 的每次 `add` 只做（a）和内存里的（b'）（c'）（d'）；（e）里新增中心仍会立即写 HNSW，但新增中心是少数事件。所有 blockfile 写被合并到 `commit` 的循环里，顺序遍历 `heads`，把随机写变成顺序写。

再叠加 `compute_size` 与 blockfile 的块管理：一次 `commit` 写 10 万个 head，每个 head 的 posting list 是一个连续写的键值项，blockfile 可以按大小切成合适的块；而逐条写会让同一 posting list 被反复读出重写，每次都可能触发块分裂。这就是"快一个量级"的真正来源——不是算法更聪明，而是 IO 形态从随机变成顺序。


## 一次操作里数据怎么变

看一个具体序列：`add(42, v)` 到 `add(46, v')`。

1. `add(42, v)`：`add_versions_map(42)` 返回版本 1；Cosine 空间下 `v` 被归一化成 `Arc<[f32]>`，存进 `embeddings[42]`。
2. `rng_query(v)` 在 HNSW 上取 32 个候选，按 `write_rng_epsilon=5.0` 过滤，再用 `write_rng_factor=1.0` 做 RNG 剪枝，假设留下中心 7 和中心 11。
3. `append(7, 42, 1, v, centroid_7)`：`insert_to_posting_list` 把 42 追加到 `heads[7].posting_list` 三条数组的末尾，`length` 加一。若新的 `length <= 50` 就返回；中心 11 同理。
4. `add(46, v')`：若 `v'` 离所有现有中心都很远，`rng_query` 的候选全被 epsilon 过滤掉，`ids` 为空——`fetch_add(1)` 拿到 `next_head_id=12`，构造只含 46 的 `SpannPostingListOwned`，`heads.insert(12, ...)`，再把 12 作为新点加进 HNSW；`num_heads_created` 加一。
5. 现在 `commit`：`heads` 里有 7、11、12 三个键。对 7 和 11，把三条数组拍平成 `SpannPostingList` 并 `set`；对 12 同理。然后写版本表 `{42:1, 46:1}`，最后持久化 HNSW 中心图。返回 `SpannIndexFlusher` 交给上层 flush。

三个值得记的不变式：**平行数组始终等长**（ids / versions / embeddings 同步增删）、**先 heads 后 HNSW**（中心可发现前必须有数据）、**commit 时 posting list → 版本表 → 中心图**（避免悬空引用）。破坏任何一条都不会立即报错，但会在查询时读到不一致的簇。

把序列再推进一步：假如在第 4 步之后又来一次 `update(42, v_2)`，版本号从 1 变成 2，`embeddings[42]` 被覆盖成新的 `Arc`，而 `heads[7].posting_list` 里第 42 条仍是版本 1 的旧向量——旧条目没有原地修改。`commit` 时不做去重，两条都会被写进 blockfile；查询侧 `SpannIndexReader` 遇到同一 id 的两个版本时，靠 `is_outdated` 按版本表里的当前值（2）过滤掉旧的（1）。所以这套暂存结构把"一致性维护"推迟到了读取端，写入端只保证版本单调递增。`scrub_posting_list` 在簇超阈值时才会主动清理这些旧条目，未超阈值的簇可以长期带着 tombstone 与旧版本运行——这是空间换写入吞吐的又一处体现。

再补一个失败模式：若 `divide by zero` 之外的情况让 `commit` 中途失败（例如 blockfile `set` 报错），`WriteStats` 的计数器已经在开头 `emit_counters` 上报过了，但数据一个字都没落盘。这意味着监控上看到的 `num_pl_modified` 只能当作"本次尝试修改了多少簇"的近似值，不能当作"成功写入多少簇"的精确值。批量导入的重试因此必须按整段重做，而不是增量续传——这也从侧面解释了为什么这条路径要等到 `commit` 才统一观测。

## 关键取舍

**内存暂存换随机写。** 把所有 posting list 放在 `DashMap` 里，代价是导入期间内存占用随数据量线性增长；收益是把对象存储上的随机小写合并成 `commit` 时的顺序大块写。这是"快一个量级"的主要来源。

**末尾提交换即时可见。** `add` 返回后数据只在内存里，查询看不到；只有 `commit` + flush 完成才可见。这决定了它只能用于"离线建段"，不能用于在线写入——在线写入要走 `SpannIndexWriter` 的逐条路径。

**RNG 复制换写放大上限。** 一条向量最多写进 `nreplica_count`（默认 8）个中心，而不是所有近邻。代价是某些查询可能漏掉"第 9 近"的中心；收益是写放大有硬上限，批量导入的吞吐可预测。

**KMeans 拆分换簇质量。** `split_posting_list` 调 `cluster` 重聚类，比按距离切分贵，但能让新中心更贴合数据分布。由于只在超 `split_threshold` 时触发，均摊成本可控。

## 边界与常见误解

**误解一：以为 FastWriter 有一条多线程流水线。** 源码里没有"批量写 worker / 分区 worker"的分工；`DashMap` 只提供并发安全的键值访问，实际计算都是同步 `async fn` 里的顺序逻辑。它的"快速"来自 IO 合并，不是线程并行。

**误解二：以为 posting list 在 HNSW 的层里。** 不是。HNSW 只存中心（`head_id -> centroid`），向量本体存在独立的 posting list 键值项里。同一个 head 在 HNSW 多层各有副本，但它的 posting list 只有一份。

**误解三：以为删除会立刻从 posting list 移除条目。** 不会。`delete` 只是把版本置 0（tombstone），真正清理发生在 `scrub_posting_list`；`is_outdated` 还负责淘汰"版本表已更新但列表里还是旧版本"的条目。

**误解四：以为 `FastSpannIndexWriter` 是 `SpannIndexWriter` 的替代品。** 两者在不同文件、不同生命周期：`FastSpannIndexWriter` 在 `fast_writer.rs`，一次性建段；`SpannIndexWriter` 在 `types.rs`，支持在线增删改。前者 `commit` 返回 `SpannIndexFlusher`，后者有自己的 flush 流程。混用会导致数据不可见。

**误解五：以为 `write_nprobe` 就是最终写入的中心数。** 不是。它只是 HNSW 上先取的候选数（默认 32）；真正写入的中心数由 `rng_query` 的 epsilon 过滤与 RNG 剪枝决定，上限是 `nreplica_count`（默认 8）。两者作用在不同阶段。

**误解六：以为更新会原地改写 posting list 里的向量。** 不会。`update` 只递增版本表并覆盖 `embeddings` 表，旧条目留原列表里，靠读侧 `is_outdated` 过滤或 `scrub_posting_list` 清理。所以同一个 id 在一段里可以同时存在多个版本，`is_deleted`（版本为 0）与 `is_outdated`（版本落后）是两个独立判定。

**误解七：以为 `WriteStats` 的计数器反映成功写入量。** 不全是。`emit_counters` 在 `commit` 开头就上报，此时还没有任何 posting list 真正 `set` 进 blockfile；若后续写失败，监控值会高于实际落盘量。它适合看导入规模与热点分布，不适合做写入成功的对账。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/index/src/spann/fast_writer.rs` | `FastSpannIndexWriter` | 批量建段 writer 本体 |
| `rust/index/src/spann/fast_writer.rs` | `SpannPostingListOwned` | 三条平行数组的内存暂存结构 |
| `rust/index/src/spann/fast_writer.rs` | `HeadData` | 中心 + posting list + 长度 |
| `rust/index/src/spann/fast_writer.rs` | `rng_query` | 候选过滤与 RNG 剪枝选中心 |
| `rust/index/src/spann/fast_writer.rs` | `add_to_postings_list` | 新建中心与追加的分叉 |
| `rust/index/src/spann/fast_writer.rs` | `append` / `scrub_posting_list` / `split_posting_list` | 追加、清理、拆分三级维护 |
| `rust/index/src/spann/fast_writer.rs` | `commit` | 一次性提交 posting list、版本表、中心图 |
| `rust/types/src/spann_configuration.rs` | `InternalSpannConfiguration` | 写入参数与默认值 |
| `rust/types/src/spann_posting_list.rs` | `SpannPostingList` / `compute_size` | 落盘 posting list 形态与字节估算 |
| `rust/index/src/spann/types.rs` | `SpannIndexFlusher` / `GarbageCollectionContext` | 提交产物与回收策略上下文 |

## 参考

- [Chroma 官方仓库](https://github.com/chroma-core/chroma)：`rust/index/src/spann/fast_writer.rs` 是本页全部符号与行为描述的出处。
- [SPANN: Highly-efficient Billion-scale Approximate Nearest Neighbor Search](https://arxiv.org/abs/2111.08566)：中心图导航 + posting list 留向量的分区索引思想来源，对应本页 `rng_query` 与 `SpannPostingListOwned` 的分工。
- [HNSW: Efficient and robust approximate nearest neighbor search](https://arxiv.org/abs/1603.09320)：`hnsw_index` 的分层近邻搜索来源，解释为什么中心图能快速给出候选。

## 与主核 / AI 的关系

主核若要实现"批量导入专用写路径"，这一页最值得借鉴的是**把写放大拆成两个阶段**：导入期只改内存结构、提交期一次性顺序落盘。这个模式不依赖 Chroma 的对象存储细节，任何有"批量装载"需求的索引都能套用——关键是定义清楚提交产物的顺序约束（本页是 posting list → 版本表 → 中心图），以及可见性边界（`commit` 之前数据不可查）。

对 AI 应用来说，批量导入常常是 RAG 建库的第一步。`nreplica_count=8` 意味着每条向量的写入成本有硬上限，`split_threshold=50` 意味着每 50 条左右才做一次较重的热点重聚类——这两个数字直接决定导入吞吐。但要记住它只适用于"从零建段"：在线增量更新必须走另一条路径，否则用户新写的向量会一直停在内存里查不到。给 agent 设计导入接口时，应当把"离线建段"与"在线写入"显式分成两个入口，并让前者在 `commit` 后返回可查询的段句柄，避免把可见性边界藏起来。

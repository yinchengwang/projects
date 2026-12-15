---
project: chroma
feature: maxscore-sparse-pruning
title: MaxScore 稀疏打分剪枝：用每维上界把整批文档挡在打分之外
page_type: feature
schema_version: 2
refs:
  - path: rust/index/src/sparse/maxscore.rs
    symbols: [MaxScoreWriter, MaxScoreReader, query, with_block_size, commit, DirectoryLookup, TermState, filter_competitive]
  - path: rust/index/src/sparse/cursor.rs
    symbols: [PostingCursor, CursorSource, window_upper_bound, drain_essential, score_candidates, dimension_max, current_block_max]
  - path: rust/types/src/sparse_posting_block.rs
    symbols: [SparsePostingBlock, Directory, dim_max_weight, max_offsets, max_weights, with_posting_count]
  - path: rust/index/src/sparse/types.rs
    symbols: [TopKHeap, threshold, push, Score]
---

# MaxScore 稀疏打分剪枝：用每维上界把整批文档挡在打分之外

## 先讲个场景

一个 SPLADE 风格的查询只有十几维非零，但库里有一亿文档。朴素做法是把查询与每个文档的每一维都乘一遍——一亿次点积，绝大多数结果都是零。稀疏索引已经把「(维度, 文档) → 值」建成倒排，于是不存在于查询里的维度根本不用读；但就算只看查询的那十几维，每维的 posting list 也可能覆盖几百万文档，全部打分依然太贵。

MaxScore 的关键观察是：**一个文档能拿到的总分有一个可以提前算出的上界**。对某个查询词 `t`，它在任一文档上的贡献不超过 `query_weight(t) × max_weight(t)`——后者是这个维度所有 posting 条目里的最大权重。把查询里所有词的上界加起来，就得到任何文档的分数天花板。如果这个天花板还进不了当前的前 k 名，整批文档可以直接跳过，一个乘法都不用做。

更进一步，权重不是按整维存的，而是按块存的：`Directory` 为每个 posting block 记了 `max_offset` 与 `max_weight`。查询时按 4096 个文档一个窗口推进，每窗重新算「窗口上界」——只取与窗口重叠的那些块的最大权重。窗口一变，上界跟着收紧，剪枝就越狠。这一页沿 `maxscore.rs` 的真实代码讲清楚：上界怎么算、essential / non-essential 怎么切、候选怎么只在一小片窗口里打分、以及块数据怎样按需从 blockfile 缓存搬进游标。

## 一句话职责

`MaxScoreReader::query` 按 4096 文档窗口推进，用 `PostingCursor::window_upper_bound` 给每个查询维算窗口上界，按前缀和把词切成 essential 与 non-essential：essential 用 `drain_essential` 灌进累加器与位图，non-essential 只对位图命中的候选做 `score_candidates`，全程用 `filter_competitive` 按预算剪掉进不了前 k 的候选，最终由 `TopKHeap` 给出排序结果。

## 机制是什么

### 三阶段窗口循环

`query` 的主体是一个 `while window_start <= max_doc_id` 的循环，每轮处理 4096 个文档（`WINDOW_WIDTH = 4096`），分三件事：

1. **分区**：为每个 term 算 `window_score = query_weight × cursor.window_upper_bound(start, end)`，按窗口上界升序排序，累加前缀和，第一个让前缀和达到 `threshold` 的位置就是分界点 `essential_idx`。右侧（上界大）是 essential，左侧是 non-essential。
2. **Phase 1**：对每个 essential term 调 `drain_essential`，把它在窗口内的 posting 值累加进 `accum[doc - window_start]`，并在 `bitmap` 里置位。
3. **Phase 2**：从位图抽出候选文档，按 non-essential 从强到弱处理，先用剩余预算 `filter_competitive` 裁剪候选，再 `score_candidates` 做归并打分。

Phase 3 是把存活候选推入 `TopKHeap`，`threshold` 随堆更新。窗口末尾按位图把 `accum` 里被碰过的槽位清零，避免全量 memset。

### 上界的两个来源

窗口上界来自 `PostingCursor::window_upper_bound`：先用 `partition_point(|&max| max < window_start)` 找到第一个重叠块，再从该块往后遍历，取 `dir_max_weights[bi]` 的最大值，遇到 `dir_max_offsets[bi] >= window_end` 就停。这里的 `dir_max_weights` 与 `dir_max_offsets` 来自 `Directory`——每个维度一份，随 posting 块一起写在 blockfile 里。

维度级上界 `dimension_max()` 来自 `Directory::dim_max_weight()`，即所有块最大值的最大者。它在 `query` 的 Batch 1 里用来算初始 `max_score = query_weight * dir.dim_max_weight()`，给 term 排序；窗口级上界则在每轮循环里重算，更紧。两级上界的差别正是"整维上界"与"当前窗口上界"的差别：一个查询词在全局很重，但在某个窗口里的块最大值可能很低，窗口上界就会把它归到 non-essential。

### essential 与 non-essential 的判据

判据不是绝对权重，而是**前缀和是否够得着 threshold**。按窗口上界升序走，累加到 `prefix >= threshold` 时停。停点左侧的词即使全部取最大值，加起来也不足以把一个零分文档推过阈值——所以它们不需要对所有文档打分，只需要对已经被 essential 抬起的候选打分。停点右侧的词可能单独把文档推进前 k，必须对每个含它的文档打分。

`threshold` 初始来自空堆（`TopKHeap::threshold()`），随候选入堆不断更新。这意味着前期堆没满时阈值很低，分区会更保守（更多词被划为 essential）；堆满后阈值升高，分区更激进，剪枝更多。这是 MaxScore 的自适应特性：阈值越紧，跳过越多。

### 缓存层级：View 与 Lazy 两条游标路径

<figure class="wiki-viz" data-viz="chroma-ms-cache" data-kind="cache-hierarchy" data-title="查询块数据从 blockfile 缓存到 View/Lazy 游标的逐级搬运"></figure>

`query` 分三批加载数据。Batch 1 对所有查询维并行加载 directory 块并解析元数据。Batch 2 判断每个维度的 block 数：若 `block_count <= MAX_VIEW_BLOCKS`（常量 2），走 eager View 路径，直接 `load_blocks_for_prefixes` 拿原始块并用 `PostingCursor::open` 打开；块多则走 `open_lazy`，先不加载数据。Batch 3 在阈值稳定后，按 `LOAD_WIDTH = WINDOW_WIDTH * 256` 的粒度批量 `load_data_for_keys`、再 `populate_from_cache` 填进 Lazy 游标——并且只加载与当前大段重叠的块，跳过上界打不过阈值的块。

`PostingCursor` 的 `CursorSource` 枚举有 `View`、`Lazy`、`Eager` 等变体：`View` 只解压 offset 到 `offset_buf`，权重按 f16 原字节逐条读（`read_value_at`）再转 f32，避免整块 f16→f32 转换；`Lazy` 用原始块切片按偏移读；`Eager` 持有整个 `SparsePostingBlock`。这三种形态对应"数据在缓存里、在原始块里、已完全解压"三种驻留级别，是内存与对象存储之间的搬运台阶。

## 数据结构长什么样

### Directory：每个维度的块目录

`Directory` 有四个字段：`max_offsets: Vec<u32>`、`max_weights: Vec<f32>`、`dim_max_weight: f32`、`posting_count: Option<u32>`。前两个数组一一对应，第 i 项是第 i 个 posting 块的最大 offset 与最大权重；`dim_max_weight` 是所有 `max_weights` 的最大值，构造时由 `fold(0.0, f32::max)` 算出；`posting_count` 是 version-1 目录携带的精确条目数，老版本（version-0）没有，读侧走估算路径。

`Directory::into_parts(max_entries_per_part)` 把目录切成 `DirectoryBlock` 分片，`cap` 取 `max_entries_per_part.max(1).min(u16::MAX)`，只有第 0 片携带 `posting_count`。`from_parts` 合并时若在第 0 片之外的片上看到 count 戳会报警——这是写侧 bug 或磁盘损坏的信号。

### TermState：查询期每个 term 的状态

`TermState<'a>` 有五个字段：`cursor: PostingCursor<'a>`、`encoded_dim: String`、`query_weight: f32`、`max_score: f32`、`window_score: f32`。`max_score` 是维度级上界（排序用），`window_score` 是窗口级上界（分区用），两者每轮可能重算。term 在 Batch 1 按 `max_score` 排序，在每轮窗口按 `window_score` 重排——同一份 term 列表每窗顺序都可能变。

### 窗口累加器与位图

`accum` 是 `vec![0.0f32; 4096]`，`bitmap` 是 `[u64; 64]`（每个 u64 覆盖 64 个槽，`div_ceil(64) = 64` 个字）。候选抽取用 `trailing_zeros()` 弹位，按文档 id 升序得到 `cand_docs` / `cand_scores`。位图的价值在于：候选数远小于 4096 时，收集与清零都正比于候选数而非窗口宽度。

### 两个常量决定的空间开销

`WINDOW_WIDTH = 4096`、`LOAD_WIDTH = WINDOW_WIDTH * 256 = 1,048,576`，即每约 256 个窗口才触发一次大批加载。`MAX_VIEW_BLOCKS = 2` 决定小维走 eager、大维走 lazy。`DEFAULT_BLOCK_SIZE = 1024` 是 writer 侧的分块大小（`SPARSE_POSTING_BLOCK_SIZE_BYTES = 1MB` 是 blockfile 的块大小上限，两者不是一回事）。

### Directory 分片如何装进 blockfile

`Directory` 可能有很多块——每 1024 个 posting 条目产生一个块，一亿文档某维全命中就有近十万块。`Directory::into_parts(max_entries_per_part)` 把 `max_offsets` 与 `max_weights` 按 `cap = max_entries_per_part.max(1).min(u16::MAX as usize)` 切成 `DirectoryBlock` 分片，每片都能独立装进一个 blockfile 块。`max_entries_for_block_size(SPARSE_POSTING_BLOCK_SIZE_BYTES)` 由 1MB 上限反推出每片最多多少条元数据。只有第 0 片携带 `posting_count`：`set_posting_count` 盖戳，`from_parts` 只从第 0 片读 count，其余片若带戳会被记 error 并忽略。这个"只在首片盖戳"的约定让目录即使跨多个物理块，也能在合并时恢复唯一一个精确计数。

### PostingCursor 的三种驻留形态

`CursorSource` 的变体决定了块数据在哪一层：`View` 持有原始块切片（`&[u8]`）并只把 offset 解压进 `offset_buf`，权重走 `read_value_at` 按 f16 原字节逐条转换；`Lazy` 同样持有原始块但通过 `raw_blocks[bi]?` 按需取值；`Eager` 持有完整的 `SparsePostingBlock`（已全部解压）。三者的构造入口不同：`open` 建 View、`open_lazy` 建 Lazy、`from_blocks` 建 Eager。`PostingCursor` 还维护 `block_idx` 与 `pos`，`next()` 在越过块尾时递增 `block_idx` 并 `ensure_forward_block` 预取下块——这是为顺序扫描做的流水线 locality 优化，让当前块还在算时下一块已经在路上。

### 上界数组的布局

`dir_max_offsets` 与 `dir_max_weights` 在 cursor 里是平行的两个 `Vec`，下标即块序号。`current_block_max()` 直接返回 `dir_max_weights[block_idx]`，`current_block_end()` 返回 `dir_max_offsets[block_idx]`；`window_upper_bound` 用 `partition_point` 二分定位起始块，再线性扫到窗口末端。这个"二分 + 短线性扫描"的组合让每个 term 每窗的上界计算只触及与窗口重叠的少数几块，而不是扫全部目录——目录本身可能很长，但每窗只看一小段。

### 位图为什么用 u64 字而不是 Vec<bool>

`bitmap: [u64; 64]` 定长 512 位，恰好覆盖一个 4096 窗口的一半（这里实现只用了 64 字覆盖 4096 槽中的前 4096 位，实际是 64×64=4096）。候选抽取靠 `trailing_zeros()` 一次弹一个置位，清零靠同一套弹位循环，两者都正比于候选数；若用 `Vec<bool>`，要么逐槽扫描 4096 次，要么额外维护一个候选数组去重。`filter_competitive` 又在候选数组上原地压缩，因此"位图找候选 + 数组算分 + 弹位清零"三段共用同一个稀疏表示，是这套实现一致性的关键。

<figure class="wiki-viz" data-viz="chroma-ms-space" data-kind="space-scale" data-title="不同文档规模下上界目录、累加器与候选位图的占用比例"></figure>

## 怎么实现的

### Batch 1：加载 directory 并建 term 元数据

`query` 先把查询向量收成 `(u32, f32)` 列表，对每个维 `encode_u32` 得到 base64 前缀，拼上 `DIRECTORY_PREFIX` 形成 `dir_prefixes`，一次 `load_blocks_for_prefixes` 并行加载。随后对每个维度 `get_directory(encoded_dim)`：若目录不存在或 `num_blocks() == 0` 就跳过该维。`max_score = query_weight * dir.dim_max_weight()`，连同 `dir.max_offsets()` / `dir.max_weights()` 的副本存进 `TermMeta`。若所有查询维都没有目录，直接返回空结果——这是"查询非零维度根本不在索引里"的快速出口。

### Batch 2：小维走 View，大维走 Lazy

对每个 `TermMeta`，`count_blocks_for_prefix` 得到块数。`block_count <= MAX_VIEW_BLOCKS`（默认 2）时，先加载该维的块，尝试 `get_raw_from_cache` 收集原始块切片：若全部拿到就 `PostingCursor::open(raw_blocks, offsets, weights)` 建 View 游标；否则退回 `get_posting_blocks` + `from_blocks` 建 Eager 游标。块数超过 2 时建 `open_lazy(offsets, weights)` 游标，此时一个数据块都还没加载。cursor 建好后统一 `advance(0, &mask)` 定位到第一个符合 mask 的文档。

### 排序与堆初始化

term 先按 `max_score` 升序排（`total_cmp` 处理 NaN），`TopKHeap::new(k)` 建堆，`threshold = heap.threshold()`。堆空时阈值是极小值，所以第一轮几乎全部 term 都是 essential——这是"先攒足候选再收紧"的策略。随后进入窗口循环。

### 每轮窗口：重算上界并分区

`window_end = min(window_start + 4095, max_doc_id)`。对每个 term 算 `query_weight * cursor.window_upper_bound(start, end)` 写回 `window_score`，再按 `window_score` 升序重排。分区时从最小上界累加前缀和，第一个 `prefix >= threshold` 的下标记作 `essential_idx`；若所有 term 加起来都够不到阈值，`essential_idx` 保持 `terms.len()`——意味着所有 term 都是 non-essential，本窗没有 essential 项可灌，后面会走 `cand_docs.is_empty()` 的快路径直接跳过。

### 分块预取：每 256 窗才触发一次

`load_end` 记录已预取到的位置，`if load_end < window_end` 时才算下一大段：`load_start = load_end + 1`、`load_end += LOAD_WIDTH`。对每个 term 调 `collect_overlapping_blocks(load_start, load_end, &mut overlapping)` 收集重叠块下标，组成 `(encoded_dim, block_seq)` 键列表，一次 `load_data_for_keys` 批量加载，再对涉及的 term 调 `populate_from_cache` 把块填进 Lazy 游标。大段内上界打不过阈值的块不会被收集——这就是清单里"上界计算与提前终止的判定条件从内存到对象存储逐级下沉"的实际含义：目录常驻、块按需加载、无关块根本不取。

### Phase 1：drain essential 灌累加器与位图

`for term in terms[essential_idx..]` 调 `drain_essential(window_start, window_end, query_weight, &mut accum, &mut bitmap, &mask)`。该方法遍历游标在窗口内的 posting 条目，对每条做 `accum[doc - window_start] += query_weight × value` 并置位 `bitmap`。对 View/Lazy 源只解压 offset，权重按 f16 原字节逐条读，省掉整块转换。游标返回时定位到窗口末尾，下一窗从那里继续。

### 候选抽取：位图弹位

遍历 64 个 u64 字，对每个非零字反复取 `trailing_zeros()` 得到槽下标，压入 `cand_docs`（文档号 = `window_start + idx`）与 `cand_scores`（= `accum[idx]`），然后 `bits &= bits.wrapping_sub(1)` 清掉最低位。若 `cand_docs` 为空，说明没有 essential term 碰到任何文档，直接推进 `window_start` 并跳过 Phase 2、堆更新与累加器清零——这是最便宜的一轮。

### Phase 2：预算裁剪 + 归并打分

先算 `remaining_budget = sum(terms[..essential_idx].window_score)`。从最强（最右）的 non-essential term 往弱处理：若堆已满且 `remaining_budget > 0`，用 `cutoff = threshold - remaining_budget` 调 `filter_competitive` 把"当前分 + 全部剩余上界也够不着阈值"的候选删掉；候选一旦清空就停止后续 term。若 `window_score == 0` 跳过。否则 `score_candidates(window_start, window_end, qw, &cand_docs, &mut cand_scores)`：游标按 offset 与候选数组做归并，命中则累加 `qw × value`。处理完把该 term 的上界从预算里减掉。

`filter_competitive` 有标量与 SIMD 两版（另有 `filter_competitive_scalar` 用于对照测试），测试 `filter_competitive_simd_matches_scalar` 断言两版一致。它按 cutoff 过滤候选数组，原地压缩保留分数高于 cutoff 的项。

### Phase 3：入堆、清零、推进

`for (ci, &doc) in cand_docs.iter().enumerate()` 把 `cand_scores[ci]` 与 doc 推入堆，`threshold = heap.push(...)` 返回新阈值。随后按位图把碰过的 `accum` 槽位清零、bitmap 字清零，避免全量 memset。最后 `window_start = window_end.wrapping_add(1)`，若回绕到 0 就终止循环。`heap.into_sorted_vec()` 给出按分数降序的结果。

<figure class="wiki-viz" data-viz="chroma-ms-seq" data-kind="sequence-diagram" data-title="directory、游标、累加器、TopKHeap 在一个窗口内的往返顺序"></figure>

### 提前终止的两种形态

清单说"提前终止的判定条件"，源码里其实有两级：一是 `essential_idx == terms.len()` 时本窗无 essential 项，`cand_docs` 为空直接跳过整个 Phase 2/3；二是 Phase 2 里 `cand_docs.is_empty()` 时 `break`，后续更弱的 term 一个都不处理。还有一种隐含的终止：`window_start` 超过 `max_doc_id` 就退出循环，`max_doc_id` 取自所有 term 的 `dir_max_offsets.last()` 最大值——若所有 term 的目录都是空的，循环根本不进。

### 写侧：MaxScoreWriter 的两趟提交

`MaxScoreWriter::commit` 分两趟。Pass 1 按 `encoded_dim` 排序处理每个维度，把 delta 的更新应用到 posting 块：若有老 reader 与目录，走"后缀重写"——找到第一个受影响块 `first_affected = partition_point(|&max_off| max_off < min_affected_offset)`，只加载并重写从它开始的后缀块，前缀块由 fork 的 blockfile 原样带过。Pass 2 写目录分片，按 `dir_prefix` 排序（`DIRECTORY_PREFIX = "d" > base64 大写`，保证目录键排在后 posting 键之后，满足 `ordered_mutations`）。

`with_exact_count` 只在条目数装得进 `u32` 时才给目录打上精确 count；溢出时宁可留成未计数（version-0 语义），让 readers 走估算——因为一个饱和的 count 会让 `count_postings` 把它当真实文档频率，IDF 塌成约 0，这个词就被静默地从打分里丢掉。

<figure class="wiki-viz" data-viz="chroma-ms-diff" data-kind="state-diff" data-title="一个窗口处理前后 accum、bitmap、阈值与游标位置的逐项变化"></figure>

### 剪枝正确性的根据

所有跳过都建立在同一个不等式上：term 在任一文档上的贡献 ≤ `query_weight × 上界`，所有 term 贡献和 ≤ 上界前缀和。若前缀和 < threshold，则这些 term 无论如何组合都进不了前 k。实现里 `filter_competitive` 用 `cutoff = threshold - remaining_budget`，即"当前分至少要超过阈值减去剩余全部可能贡献"——这是同一个不等式改写后的判定。只要 `Directory` 的 `max_weights` 不小于块内真实最大权重、`dim_max_weight` 不小于所有块最大值，剪枝就不会漏掉真正的前 k 文档。

## 一次操作里数据怎么变

设查询 `[(5, 2.0), (10, 0.5)]`，k=1，维度 5 的某窗口块最大权重 1.1，维度 10 的块最大权重 0.3。

1. Batch 1：`max_score(5) = 2.0 × 1.1 = 2.2`，`max_score(10) = 0.5 × 0.3 = 0.15`；term 按 max_score 升序排成 `[10, 5]`。建空堆，`threshold` 极小。
2. 窗口 `[0, 4095]`：`window_score(10) = 0.15`、`window_score(5) = 2.2`，重排仍 `[10, 5]`（升序）。前缀和：0.15 < threshold，2.35 ≥ threshold（堆空时阈值极小，几乎立刻满足），`essential_idx = 1`——只有 term 5 是 essential。
3. `drain_essential` 把文档 42（值 0.8）的 `accum[42] += 2.0 × 0.8 = 1.6`，文档 46（值 1.1）的 `accum[46] += 2.2`，位图置位 42 与 46。候选 `[42 → 1.6, 46 → 2.2]`。
4. 非 essential 的 term 10：`remaining_budget = 0.15`，堆未满所以不做预算裁剪。`score_candidates` 发现文档 42 在维度 10 上有值 0.3，`cand_scores[42] += 0.5 × 0.3 = 0.15`，变成 1.75；文档 46 无维度 10 条目，不变。
5. 入堆：堆 `[1.75@42, 2.2@46]`，k=1 挤出 1.75，`threshold = 2.2`。清零 `accum[42]` / `accum[46]` 与位图，推进窗口。最终 `into_sorted_vec()` 返回 `[2.2@46]`。

若下一窗里维度 5 的块最大权重降到 0.05：`window_score(5) = 2.0 × 0.05 = 0.1`，`window_score(10) = 0.15`，排序变 `[5, 10]`，前缀和 0.1 < 2.2，0.25 < 2.2——没有 term 能让前缀和达标，`essential_idx = 2`，`cand_docs` 为空，这一窗被整窗跳过。上界收紧直接换来零打分。

三个不变式：**块最大权重 ≥ 块内任一真实权重**（否则剪枝漏结果）、`dim_max_weight = max(块最大权重)`（否则初始排序错）、**`accum` 与位图每窗清零**（否则跨窗串扰）。

把窗口推到更极端的情形，能看清两级上界如何配合。假设某维有 5 个 posting 块，块最大权重分别是 `[0.9, 0.6, 0.2, 0.1, 0.05]`，`dim_max_weight = 0.9`。窗口 A 只覆盖第 0 块，`window_upper_bound` 取 `max(0.9) = 0.9`，与维度上界相同——此时两级上界没有差别。窗口 B 覆盖第 2、3 块，上界降到 `max(0.2, 0.1) = 0.2`，只有维度上界的 22%。若查询权重是 1.0、当前 threshold 是 0.5，窗口 A 里这一维单独就可能把文档推过阈值（必须当 essential 处理），窗口 B 里它最多贡献 0.2，连 threshold 都够不到，自然被划到 non-essential——只要别的 essential term 已经把候选抬起，它才被顺带打分。同一 term 在不同窗口被分到不同类别，正是窗口上界比全局上界更强的地方。

再看批量预取与窗口推进的节奏。`LOAD_WIDTH = 1,048,576` 个文档约等于 256 个窗口，`load_end` 一次前进这么远。第 0 窗触发一次大批加载，把覆盖 `[1, 1048576]` 的所有重叠块从 blockfile 取进缓存并填进各 Lazy 游标；接下来 255 个窗口都直接走 `window_upper_bound` 与 `drain_essential` 的纯内存路径，不再访问 blockfile。到第 256 窗再触发下一批。这种"256 窗一次 IO"的节奏把对象存储延迟摊到了几十万文档的打分上——清单里"上界计算与提前终止的判定条件从内存到对象存储逐级下沉"的实际收益就在这里：绝大多数窗口只看内存里的目录元数据，只有跨大段时才下沉到存储。

最后补一个失败模式：若 writer 写块时把一个高权重条目的值写低了（或 `Directory` 的 `max_weights` 与块内容不一致），`window_upper_bound` 会低估真实贡献，前缀和分区就可能把本该 essential 的 term 划到 non-essential，导致某些文档少拿了这一维的分数——而且不会报错，只会静默漏召回。这正是 `filter_competitive` 有标量与 SIMD 两版对照测试、且目录 count 溢出时宁可留空也不用饱和值的原因：在这一套算法里，**错的元数据比慢的元数据危险得多**。

## 关键取舍

**窗口上界换打分次数。** 每窗重算 `window_upper_bound` 有成本（遍历重叠块），但换来的是精确剪枝：全局很重的词在某个窗口可能很轻，从而被划入 non-essential。窗口越小上界越紧、剪枝越狠，但循环轮数越多。4096 是折中。

**前缀和分区换两阶段打分。** essential 全量打分、non-essential 只打候选，比"所有词都全量打分"省，但也比"只打一个词"多一次分区排序。当查询维很多时，排序成本上升；当查询维少而 posting 长时，收益最大。

**Lazy 游标换内存与 IO。** 小维 View 直接进缓存，大维 Lazy 按需加载，避免把几百万条目一次性解压进内存。代价是 Lazy 路径的随机读更多，代码路径也更复杂（`ensure_forward_block`、`populate_from_cache` 多个分支）。

**精确 count 换 IDF 正确性。** `with_exact_count` 宁可留空也不用饱和值，因为一个假的 count 会静默毁掉打分。这是"宁可走慢的估算路径，也不给错误的上界"的取舍。

## 边界与常见误解

**误解一：以为上界是查询向量与块内向量的真实最大点积。** 不是。`window_upper_bound` 取的是"块最大权重 × 查询权重"，是逐维上界之和的近似——它不是任意文档的真实最大点积，而是一个**保证不小于**真实贡献的松上界。松一点只会少剪枝，不会漏结果。

**误解二：以为所有 term 都对所有文档打分。** 不。只有 essential term 走 `drain_essential` 全量灌；non-essential 只通过 `score_candidates` 对位图里已被 essential 抬起的候选打分。根本没有候选的窗口直接跳过。

**误解三：以为 `DEFAULT_BLOCK_SIZE=1024` 是 blockfile 的块大小。** 不是。它是 writer 侧 posting 逻辑分块大小；blockfile 的物理块上限是 `SPARSE_POSTING_BLOCK_SIZE_BYTES = 1MB`（`maxscore.rs`）。两者是两个不同层的概念，别混。

**误解四：以为 `MAX_VIEW_BLOCKS=2` 是性能调优的数字。** 它决定小维走 eager、大维走 lazy，是代码路径的分叉点，不只是调优参数。块数刚好等于 2 走 View，等于 3 就走 Lazy——路径完全不同。

**误解五：以为 `posting_count` 缺失是错误。** 不是。version-0 目录故意不带精确 count，`with_exact_count` 在计数溢出 `u32` 时也主动留空。两者都让 readers 走估算路径，是设计好的回退，不是损坏。

**误解六：以为 MaxScore 与 WAND 是同一个查询算法。** 不是。WAND 走 `reader.rs` 的 `wand`，用 `dimension_upper_bound` 累加找 pivot；MaxScore 走 `maxscore.rs` 的 `query`，用窗口分区 + 预算裁剪。两者共用 `TopKHeap` 与稀疏 blockfile，但剪枝机制不同，产物登记在不同 file_path 键下。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/index/src/sparse/maxscore.rs` | `MaxScoreReader::query` | 窗口化三阶段查询主循环 |
| `rust/index/src/sparse/maxscore.rs` | `MaxScoreWriter::commit` | 两趟提交：posting 后缀重写 + 目录分片 |
| `rust/index/src/sparse/maxscore.rs` | `TermState` / `filter_competitive` | term 窗口状态与预算裁剪 |
| `rust/index/src/sparse/cursor.rs` | `PostingCursor::window_upper_bound` | 窗口块最大权重上界 |
| `rust/index/src/sparse/cursor.rs` | `drain_essential` / `score_candidates` | 两阶段打分 |
| `rust/types/src/sparse_posting_block.rs` | `Directory` / `dim_max_weight` | 块目录与维度级上界 |
| `rust/index/src/sparse/types.rs` | `TopKHeap` / `threshold` | top-k 堆与动态阈值 |

## 参考

- [Chroma 官方仓库](https://github.com/chroma-core/chroma)：`rust/index/src/sparse/maxscore.rs` 与 `rust/index/src/sparse/maxscore.md` 是本页算法与数据的出处。
- [MaxScore: Faster top-k document retrieval using the MaxScore algorithm](https://dl.acm.org/doi/10.1145/856955.856958)：Turtle & Flood 的原始 MaxScore 上界剪枝思想来源，对应本页前缀和分区与预算裁剪。
- [SPLADE: Sparse Lexical and Expansion Model for First Stage Ranking](https://arxiv.org/abs/2107.05720)：高维稀疏词向量的典型来源，解释为什么查询与文档都稀疏时块上界剪枝收益最大。

## 与主核 / AI 的关系

主核若要实现稀疏 top-k，这一页最值得借鉴的是**把"上界"做成可独立计算的一等公民**：`Directory` 里每条块上界都能在解压 posting 之前读到，剪枝决策完全基于它。这种"元数据先于数据"的设计让打分器永远先问"值不值得打"，再决定要不要付解压代价——与查询优化器里"先看统计信息再定计划"同构。其次是**预算裁剪的不等式写法**：`cutoff = threshold - remaining_budget` 把"剩余全部贡献也够不着"判定压成一次比较，既正确又便宜。

对 AI 应用而言，混合检索里的稀疏支路常是召回瓶颈。`WINDOW_WIDTH=4096` 与 `DEFAULT_BLOCK_SIZE=1024` 决定了剪枝粒度：文档 id 越集中，窗口内块越紧，跳过越多；文档 id 稀疏分散时块上界偏松，收益下降。给 agent 设计检索接口时，应当让稀疏支路的 top-k 与稠密支路共用同一个阈值语义——否则两路的"前 k 名"不可比，融合时会把本该被剪掉的文档重新捞回来。还要提醒：MaxScore 的正确性完全依赖上界不小于真实贡献，任何对 `Directory` 权重的错误写入都会导致静默漏召回，而不是报错——这一点比性能优化更值得在接口层设防。

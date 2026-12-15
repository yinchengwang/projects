---
project: qdrant
feature: hnsw-params
title: HNSW 参数：m、ef_construct 与阈值
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/types.rs
    symbols: [HnswConfig, ef_construct, full_scan_threshold, max_indexing_threads, DEFAULT_HNSW_EF_CONSTRUCT, DEFAULT_FULL_SCAN_THRESHOLD, mismatch_requires_rebuild]
  - path: lib/segment/src/types/graph_indexing.rs
    symbols: [IndexingEffort, default_ef_construct, IndexingAlgorithm]
  - path: lib/segment/src/index/hnsw_index/config.rs
    symbols: [HnswGraphConfig, full_scan_threshold, ef, m0, payload_m0, HNSW_INDEX_CONFIG_FILE]
  - path: lib/segment/src/index/hnsw_index/hnsw.rs
    symbols: [derive_config, load_or_derive_config, BYTES_IN_KB, available_vector_count]
  - path: lib/segment/src/index/hnsw_index/mod.rs
    symbols: [HnswM, level_m, get_num_indexing_threads]
  - path: lib/segment/src/index/hnsw_index/graph_layers_builder.rs
    symbols: [get_random_layer, level_from_sample, level_factor]
---

# HNSW 参数：m、ef_construct 与阈值

## 先讲个场景

你已经知道 HNSW 是多层可导航小世界图：高层稀疏做粗定位、零层稠密做精搜。现在到了真正要调它的时候——建集合时你要在 `HnswConfig` 里填 `m`、`ef_construct`、`full_scan_threshold`，还可能碰到 `payload_m`、`max_indexing_threads`、`indexing_effort` 这一串字段。问题是这些旋钮各自管什么？改 `m` 是让图更密还是让层更多？`ef_construct` 和搜索时的 `ef` 有什么关系？把 `full_scan_threshold` 调大是把小段排除在图外吗？这些问题的答案散落在配置声明、段内配置推导、建图器与查询规划四条线上，光看字段注释容易混淆。

更麻烦的是，有些字段改了必须重建索引，有些只是换个读取策略、根本不用动图。源码里 `mismatch_requires_rebuild` 专门把这两类分开：`m`、`ef_construct`、`full_scan_threshold`、`payload_m`、`memory`、`inline_storage`、`indexing_algorithm`、`indexing_effort` 变了要重建，而 `max_indexing_threads` 变了不用——因为它只影响建图时开多少线程，不改变最终图长什么样。把"哪些参数改变物理结构"这件事想清楚，是调 HNSW 的前提。这一页把三件事讲透：`m` 与 `ef_construct` 各自管图的哪一维、`full_scan_threshold` 怎样把 KB 阈值换成向量条数、以及段规模跨过阈值时为什么走图比全扫划算。

## 一句话职责

`HnswConfig` 是集合级的 HNSW 声明面：`m` 决定每点连接数与随机层级分布，`ef_construct` 决定建图时搜多宽，`full_scan_threshold` 决定小段跳过建图走精确扫描；这些值经 `derive_config` 推导成段级 `HnswGraphConfig`（含 `m0`、`ef`、`indexed_vector_count`）落进 `hnsw_config.json`，供建图与查询读取。

## 机制是什么

### 配置面声明：HnswConfig 的字段族

`HnswConfig` 定义在 `lib/segment/src/types.rs`，是用户创建集合时填的那份配置。核心字段四个：`m`（每点连接数，默认 16）、`ef_construct`（建图时考虑多少个邻居，`Option<usize>` 可空）、`full_scan_threshold`（低于此大小优先全扫，单位 KB，默认 10000）、`max_indexing_threads`（建图线程数，0 表示自动）。其余字段是进阶开关：`payload_m` 补 payload 感知的边、`memory` / `on_disk` 管图链接的驻留位置、`inline_storage` 把原向量副本塞进图文件、`indexing_algorithm` 选建图算法、`indexing_effort` 调建图投入的精力。字段注释写得很直白：`m` 越大搜索越准但越占空间，`ef_construct` 越大越准但建图越慢。

### 从集合配置到段配置：derive_config 的换算

用户填的 `full_scan_threshold` 是 KB，段内真正拿来判定的是"向量条数"。`derive_config` 做的就是这个换算：先取 `vector_storage.size_of_available_vectors_in_bytes()` 除以 `available_vector_count()` 得到平均每条向量占多少字节，再用 `full_scan_threshold.saturating_mul(BYTES_IN_KB).checked_div(avg_vector_size)` 把 KB 阈值换成向量条数。除不尽或存储为空时用 1 兜底。换出来的条数、连同 `m`、`ef_construct()`、`max_indexing_threads`、`payload_m` 与 `vector_count`，一起喂给 `HnswGraphConfig::new`。这段换算解释了为什么注释写"1Kb = 1 vector of size 256"——256 维 f32 向量正好 1024 字节，1 KB 阈值就约等于 1 条向量。

### 段级配置：HnswGraphConfig 存了什么

`HnswGraphConfig` 在 `config.rs` 里，是真正落盘的那份。`new` 做三件派生：`m0 = m * 2`（零层连接数是高层两倍）、`ef = ef_construct`（搜索默认束宽初始化为建图宽度）、`payload_m0 = payload_m.map(|v| v * 2)`。它还多存一个 `indexed_vector_count`，记下建图时的向量数。配置经 `save` 用 `atomic_save_json` 写进 `hnsw_config.json`（常量 `HNSW_INDEX_CONFIG_FILE`），加载时 `load_universal` 读回；读不到才走 `derive_config` 现算。把配置落盘而不是每次重算，是为了让段重启后仍用建图当时的参数，哪怕集合配置后来变了。

### m 的双重作用：连接数与层级分布

`m` 不只是"每点连几条边"。建图器 `GraphLayersBuilder` 里 `level_factor = 1.0 / (max(hnsw_m.m, 2) as f64).ln()`，`get_random_layer` 用 `level_from_sample` 把一个 `[0,1)` 随机样本映射成层级：`(-sample.ln() * level_factor).floor()`。注释给出分布：当 `level_factor = 1/ln(m)` 时 `floor` 得到 `P(level >= l) = m^-l`，即"每 m 个点有一个到达 1 层"。这里特意用 `floor` 而非四舍五入——四舍五入会给出 `m^-(l-0.5)`，在 `m=16` 时让 1 层点数变成四倍，白白撑大上层却没有搜索收益。所以调 `m` 同时改了两件事：图稠密度与层数增长速率。

### m0 与 level_m：零层加倍连接

`HnswM`（在 `hnsw_index/mod.rs`）把"高层 M"和"零层 M"分开存成 `m` 与 `m0`。`new2(m)` 把 `m0` 设为 `2*m`，`level_m(level)` 在 `level == 0` 时返回 `m0`、否则返回 `m`。建图器给每层的 `LinksContainer::with_capacity` 与 `fill_from_sorted_with_heuristic` 都吃 `level_m(level)`，所以零层邻居表容量天然是高层两倍。这是 HNSW 的标准做法：底层承担精搜、需要更密的连边，上层只需稀疏导航。

### ef_construct 的解析：indexing_effort 兜底

`ef_construct` 是 `Option<usize>`，可以不填。`ef_construct()` 方法在填了时返回配置值，没填时回退到 `indexing_effort().default_ef_construct()`：`IndexingEffort::Low` 给 64、`Medium` 给 100（`DEFAULT_HNSW_EF_CONSTRUCT`）、`High` 给 200、`XHigh` 给 400。这让用户只需说"我想要高质量建图"，不必记具体数字。显式填的值优先于 effort 派生——注释明确说"An `ef_construct` set explicitly takes precedence"。`with_resolved_ef_construct` 把解析后的值固化进配置再持久化，保证旧版本读得懂。

### full_scan_threshold 的双重含义

`full_scan_threshold` 有两个使用点。其一，集合级的 `HnswConfig` 注释说它是"条件估算命中点数小于该 KB 阈值时查询规划改走全扫"——这是搜索侧的Selector。其二，段级的 `HnswGraphConfig` 把它换成向量条数后，配合 `indexed_vector_count` 参与"这个段值不值得建图"的判定。两条线共用同一个数字，但一条作用在查询规划、一条作用在段优化。这就是为什么改它需要重建：`mismatch_requires_rebuild` 把它列入比较，因为改了阈值会改变哪些段建图、哪些段走扫描，物理布局随之不同。

### 改哪些参数会触发重建

`mismatch_requires_rebuild` 把 `HnswConfig` 解构，逐项比较：`m`、`ef_construct()`（解析后比）、`full_scan_threshold`、`payload_m`、`memory_placement()`、`inline_storage`、`indexing_algorithm()`、`indexing_effort()`，任一不同即需重建。刻意排除的有 `max_indexing_threads`（不影响最终图）以及 `on_disk` / `memory` 的表达形式（通过 `memory_placement()` 解析后比较，用新字段表达同一驻留位置不会触发重建）。这张"重建清单"是调参时最实用的一张表：知道哪些改动是便宜的（重启即生效），哪些是昂贵的（后台优化器要重建整个段）。

<figure class="wiki-viz" data-viz="qdrant-hnsw-params-m-ef-matrix" data-kind="matrix-grid" data-title="m 与 ef_construct 分别管边数与建图宽度的参数矩阵"></figure>

## 数据结构长什么样

### HnswConfig 与 HnswGraphConfig 的字段对照

| 字段 | HnswConfig（集合级） | HnswGraphConfig（段级） | 谁派生谁 |
|---|---|---|---|
| 连接数 | `m`（默认 16） | `m` 原样搬入 | 直接复制 |
| 零层连接数 | 无显式字段 | `m0 = m * 2` | `new` 派生 |
| 建图宽度 | `ef_construct: Option`（空则按 effort） | `ef_construct` 已解析 | `ef_construct()` |
| 搜索束宽 | 无 | `ef = ef_construct` | `new` 派生 |
| 全扫阈值 | `full_scan_threshold`（KB） | `full_scan_threshold`（向量条数） | `derive_config` 换算 |
| payload 连接数 | `payload_m: Option` | `payload_m` 与 `payload_m0 = payload_m*2` | `new` 派生 |
| 建图线程 | `max_indexing_threads` | 原样搬入 | 直接复制 |
| 建图时向量数 | 无 | `indexed_vector_count` | 取 `vector_count` |

这张表说明：段级配置不是集合配置的副本，而是"解析加派生"的产物——把可空的填实、把 KB 换成条数、把 `m` 展开成 `m0`。

### 落盘文件与加载路径

图配置写在段目录下的 `hnsw_config.json`，以 JSON 原子落盘（`atomic_save_json`）。`load_or_derive_config` 先试着 `load_universal` 读这个文件；读到就直接返回，段用建图当时的参数；读不到才调 `derive_config` 从集合配置和当前存储现算。这意味着配置是段的"出生证明"：哪怕集合的 `HnswConfig` 后来被改了，老段仍按自己的 `hnsw_config.json` 搜索，直到优化器重建它。

### level_factor 与几何分布

`GraphLayersBuilder` 的 `level_factor` 在构造时算好：`1.0 / (max(hnsw_m.m, 2) as f64).ln()`。`m` 取 2 作下界防止 `ln(1)=0` 除零。`level_from_sample` 里先把样本下限钳到 `f64::MIN_POSITIVE`，因为 `Uniform::new(0.0, 1.0)` 是半开区间、样本可能恰好是 0.0，而 `ln(0.0)` 是负无穷，`floor` 后转成 `usize` 会饱和到 `usize::MAX`，导致 `set_levels` 无界分配。这个边界处理说明参数推导不只是数学公式，还要防住浮点极端值。

### 图链接文件与驻留档

`graph_residency`（在 `hnsw.rs`）把 `Memory` 配置（`Cold` / `Cached` / `Pinned`）解析成 `GraphLinksResidency`，`clamp_to_low_memory` 会在节点低内存模式下降级。`populate_override` 按请求的 `LoadProfile` 进一步降级驻留位置——图链接对三种驻留都支持，同一份文件可以从冷加载升到 pinned 或反向降级。这是配置面上"驻留"那一维的真实形态：不改图内容，只改加载方式。

### 建图线程数的自动档

`get_num_indexing_threads(max_indexing_threads)`：传 0 时用 `common::cpu::get_num_cpus()` 拿 CPU 数，再 `clamp(1, thread_count_for_hnsw(num_cpu))`；传非 0 就直接用指定值。注释建议保持在 8 到 16 之间，太多线程反而让图质量变差或建图变慢。因为线程数不改变最终图的逻辑结构，它被 `mismatch_requires_rebuild` 明确排除——改它只需重启，不必重建。

### 字段归类的意义

把 `HnswConfig` 字段按作用分三组，读配置时不易混淆：图结构类有 `m`、`payload_m`、`indexing_algorithm`、`indexing_effort`、`inline_storage`；搜索类有 `full_scan_threshold` 与 `memory` / `on_disk`；过程类有 `max_indexing_threads` 与 `ef_construct`。这个分组帮我们理解为什么 `mismatch_requires_rebuild` 只挑其中一部分比较——它挑的是"改变图物理结构"的那些，过程类里只有 `ef_construct` 因为影响图质量被列入，线程数则被排除。


<figure class="wiki-viz" data-viz="qdrant-hnsw-params-ef-curve" data-kind="curve-plot" data-title="ef_construct 增大时建图时长与召回提升的取舍曲线"></figure>

## 怎么实现的

### 从集合配置到段配置的一条完整路径

创建段时，`load_or_derive_config` 是入口。它先拼出 `hnsw_config.json` 的路径，调 `HnswGraphConfig::load_universal`；如果文件在，直接返回里面的配置——这是重启恢复的正常路径。文件不在（首次建段）时，它 borrow `vector_storage`，取 `available_vector_count()` 与 `size_of_available_vectors_in_bytes()`，调用 `derive_config`。后者先用总字节数除以向量条数得平均向量大小，再把 KB 阈值乘 `BYTES_IN_KB` 后除以平均大小，得到阈值对应的向量条数，最后 `HnswGraphConfig::new` 把 `m`、`ef_construct()`、`full_scan_threshold`、`max_indexing_threads`、`payload_m`、`vector_count` 打包成段配置。这条路径把"用户填的 KB"和"段内用的条数"接了起来。

### m 如何影响建图的层级分配

建图器构造时算好 `level_factor`。每插入一个点，`get_random_layer` 从 `Uniform::new(0.0, 1.0)` 抽一个样本，交给 `level_from_sample` 用 `(-sample.ln() * level_factor).floor()` 映射成层级。样本越小，`-ln` 越大，层级越高——于是只有极少数样本能上到高层。注释给出的分布是 `P(level >= l) = m^-l`，`m=16` 时约每 16 个点有一个上到 1 层、每 256 个上到 2 层。`set_levels` 按层级给点补齐 `LinksContainer::with_capacity(self.hnsw_m.level_m(level))`：零层按 `m0` 扩容、高层按 `m`。这解释了为什么 `m` 同时控制图稠密度与塔的高度——一个参数、两处 effect。

### ef_construct 在建图里的实际用法

`GraphLayersBuilder` 的 `link_new_point_on_level` 把 `self.ef_construct` 作为候选搜索宽度传给 `search_on_level`（这里指的是建图时在同一批已插入点上找候选的那次小搜索），拿回一批按分数排序的邻居。接着按 `use_heuristic` 分两路：`link_with_heuristic` 用 `fill_from_sorted_with_heuristic` 对候选做多样性剪枝，把结果压到 `level_m` 条；`link_without_heuristic` 则走简单的 `connect`。所以 `ef_construct` 决定的是"剪枝前看多少候选"，而 `m` / `level_m` 决定"剪枝后留多少边"。两者一宽一窄：宽度决定质量上限，连接数决定最终空间占用。

### full_scan_threshold 如何指导段的选择

在索引优化侧，`IndexingOptimizer` 用 `indexing_threshold_kb` 与段的向量字节数比较：`vectors_size_bytes < indexing_threshold_kb * 1024` 的段不建图，留在可追加形态走精确扫描。这与 `full_scan_threshold` 是同一套思想的两个入口——前者是后台优化判定该不该建图，后者是查询规划判定该不该走图搜索。段级 `HnswGraphConfig.full_scan_threshold` 被转成向量条数后，供搜索侧使用。两者共同保证：小段不付建图开销，用全扫反而更快；大段才值得建图，用图搜索分摊线性扫描成本。

### payload_m 与 payload 感知边

`payload_m` 是 `Option<usize>`，表示每点额外的 payload 感知连接数；注释说"若未设，取值等于 m"。`HnswGraphConfig::new` 把它派生成 `payload_m0 = payload_m.map(|v| v*2)`，与 `m0` 的规则一致。`HnswConfig` 的注释还指出一个细节：`m` 设为 0 会禁用主 HNSW 图，但只要有效 `payload_m` 为正，仍可为有索引的 payload 字段建附加边——所以"m=0"不等于"完全没有图"。`mismatch_requires_rebuild` 把 `payload_m` 列入比较，改它会触发重建，因为附加边是物理结构的一部分。

### indexing_effort 与 indexing_algorithm 的分工

`IndexingAlgorithm`（`auto` / `hnsw`）决定用哪个建图器：`auto` 按段选择与向量支持情况挑 PiPNN 或 HNSW，`hnsw` 强制逐点插入。`IndexingEffort`（`low` / `medium` / `high` / `xhigh`）决定投入多少建图精力：对 HNSW 它派生默认 `ef_construct`（64/100/200/400），对 PiPNN 它设置自己的参数。两者都在 `mismatch_requires_rebuild` 的比较里——因为它们改变最终图的质量与结构，不是纯读取开关。把 effort 与显式 `ef_construct` 分开，让用户可以先选档、再按需微调。

### 改参数的生效路径

参数改动的生效分两种。`max_indexing_threads`、`memory` 的表达形式这类"不改变图"的改动，重启或重新加载段即生效，不进重建清单。而 `m`、`ef_construct`、`full_scan_threshold`、`payload_m`、`inline_storage`、`indexing_algorithm`、`indexing_effort` 进了 `mismatch_requires_rebuild`：集合配置与段配置一比对，发现差异就标记段需要优化，后台优化器建新段、换段、撤旧段。这条路径把"改配置"和"重建物理索引"绑在一起，避免配置与图的实际情况不一致。

### 阈值两侧的搜索路径差异

段规模小于阈值时走 `PlainVectorIndex`：按可见掩码或 payload 点集逐点算距，结果精确、没有图搜索的近似误差，代价是 O(n) 扫描。跨过阈值后走 HNSW：从入口点逐层贪心下降，零层用 `ef` 宽束扩散，结果近似但耗时趋平。阈值就是把这两条曲线交点处的段规模固定下来——小段全扫更快，大段图搜更快。调优 `full_scan_threshold` 的本质，是移动这个交点来匹配自己的数据分布与硬件。

### 配置落盘的原子性

`HnswGraphConfig::save` 用 `atomic_save_json` 写文件：先写临时文件再原子改名，避免写到一半崩溃留下半截 JSON。`load_universal` 用 `read_json_via` 配合 `ok_not_found` 把"文件不存在"转成 `Ok(None)`，区分"没配置"与"配置损坏"。这两点让配置文件的生命周期与段的建图/加载对齐：建完图立刻落一份完整配置，重启时要么完整读到、要么明确知道缺失而重算。

<figure class="wiki-viz" data-viz="qdrant-hnsw-params-threshold-diff" data-kind="state-diff" data-title="段规模跨过 full_scan_threshold 时走扫描与走图的状态差异"></figure>

## 一次操作里数据怎么变

跟踪一次"把 m 从 16 调到 32、full_scan_threshold 从 10000 调到 20000"的配置变更，看配置值怎么一路变成段的行为。

| 阶段 | 动作 | m / m0 | ef_construct / ef | 全扫阈值 |
|---|---|---|---|---|
| 初始集合配置 | 用户填 `HnswConfig` | m=16 | ef_construct=None（effort=medium） | 10000 KB |
| 解析 | `ef_construct()` 兜底 | — | 100（DEFAULT_HNSW_EF_CONSTRUCT） | — |
| 段配置 | `HnswGraphConfig::new` | m=16, m0=32 | ef=100 | 换算成条数 |
| 改配置 | 用户改 m=32、阈值=20000 | m=32 | 不变 | 20000 KB |
| 重建判定 | `mismatch_requires_rebuild` | m 不同 → true | 相同 | 阈值不同 → true |
| 优化器换段 | 新段按新配置建图 | m=32, m0=64 | ef=100 | 新阈值 |

关键点有三处。第一，`ef_construct=None` 在解析阶段就被填成 100，所以"显式填 100"和"不填走 medium"在段配置里完全一样——这也体现在 `mismatch_requires_rebuild` 用 `ef_construct()`（解析后）比较。第二，`m` 变化不只是边数翻倍：`level_from_sample` 的 `level_factor` 也跟着变（从 `1/ln(16)` 到 `1/ln(32)`），上层的点数分布随之改变，塔会变矮。第三，阈值从 10000 KB 改成 20000 KB，意味着更多原本建图的段现在走全扫——这是搜索路径的切换，不是图本身的重画，但仍被列入重建清单，因为段的物理组织要跟着变。

### 阈值换算的数值示例

假设段里有 100 万条 256 维 f32 向量，每条约 1024 字节（1 KB）。`derive_config` 算平均向量大小约 1024 字节，默认阈值 10000 KB × 1024 = 10,240,000 字节，除以 1024 得 10,000 条。也就是说这个段远大于阈值，会建图。若段只有 5,000 条同样向量，总大小约 5 MB < 10 MB，低于阈值，走全扫。这条换算把"KB 阈值"变成直觉可理解的"多少条向量以内不建图"。

### 两个阈值的区别

集合注释里的 `full_scan_threshold` 说的是"条件估算命中点数小于阈值时查询规划走全扫"，这是针对带过滤查询的——即使段很大，若过滤条件只命中几条，全扫也比进图划算。段级 `HnswGraphConfig` 里的阈值则针对整段规模决定建不建图。两者用同一个数字，但一个作用在查询时、一个作用在建段时。理解这一点才能解释为什么调它既影响索引布局、又影响查询规划。

### 阈值两侧的代价对比

全扫的代价与段内向量条数成正比：5000 条要算 5000 次距离，结果精确但查询延迟随数据增长线性上升。图搜索的代价主要取决于图的出度与搜索束宽：入口点逐层下降只需走常数步，零层扩散虽要算一批邻居，但与总点数无关，所以数据越大图搜索的性价比越高。阈值就是这两条代价曲线交点处的数据规模——小于它时线性扫描的常数因子更小，大于它时图搜索的亚线性优势压倒建图与游走开销。调 `full_scan_threshold` 不是"图好不好"的问题，而是"在当前数据规模下哪条路更便宜"的问题。


## 关键取舍

### 取舍一：一个 m 同时管稠密度与层数

`m` 既决定每层连接数，又通过 `level_factor` 决定几何分布的底数。好处是调一个旋钮就能整体改变图的规模，坏处是无法独立控制"边数"与"塔高"——想只改一个得动代码或用 `HnswM::new(m, m0)` 这种显式构造（主要在测试与远程建图里）。

### 取舍二：零层连接数加倍

`m0 = 2*m` 让底层比上层密一倍。代价是零层邻居表占更多空间，换来的是精搜阶段有更大的扩散面、召回更稳。这是把空间预算集中在最需要精度的那一层。

### 取舍三：显式值与 effort 派生并存

`ef_construct` 允许为空、由 `indexing_effort` 兜底，降低了用户的决策负担；同时允许显式覆盖，保留精细控制。代价是配置比较多一层解析逻辑（`ef_construct()`、`with_resolved_ef_construct`），但换来了"选档即用"与"专家微调"两种入口。

### 取舍四：重建清单精确区分昂贵与便宜改动

`mismatch_requires_rebuild` 把不改变图的参数（线程数、驻留表达形式）排除在重建外，避免无谓的全段重建；把改变物理结构的参数全列入，保证配置与图一致。这个区分让用户知道哪些调参是"免费的"、哪些要等后台优化。

## 边界与常见误解

**误解一：以为 `m` 只管连接数。** 不是。它还通过 `level_factor = 1/ln(m)` 决定层级几何分布，`P(level >= l) = m^-l`。调 `m` 会同时改变图的稠密度和塔的高度。

**误解二：以为 `m=0` 就完全没有图。** 不是。`HnswConfig` 注释说 `m=0` 禁用主 HNSW 图，但只要有效 `payload_m` 为正，仍可为有索引的 payload 字段建附加边。

**误解三：以为 `ef_construct` 就是搜索时的 ef。** 不是。`ef_construct` 管建图时看多少候选，`HnswGraphConfig::new` 把段级 `ef` 初始化为它；搜索时还能按请求再覆盖 `ef`。两者初值相同但语义不同——一个影响图质量，一个影响查询召回与延迟。

**误解四：以为不填 `ef_construct` 就没有值。** 不是。`ef_construct()` 会从 `indexing_effort` 派生：low=64、medium=100、high=200、xhigh=400，默认 effort 是 medium。

**误解五：以为 `full_scan_threshold` 单位是字节。** 不是。集合配置里是 KB（`HnswGraphConfig` 注释特意说"number of vectors, not KiloBytes"，但那是段级换算后的值）；`derive_config` 用 `BYTES_IN_KB` 把它换成向量条数。注释还给出换算基准："1Kb = 1 vector of size 256"。

**误解六：以为改 `max_indexing_threads` 要重建索引。** 不用。它只影响建图并行度、不改变最终图，`mismatch_requires_rebuild` 明确把它排除。

**误解七：以为 `on_disk` 和 `memory` 是两个独立的重建触发器。** 不是。`memory_placement()` 把二者解析成统一的驻留档再比较，用新字段表达旧开关的同一档位不会触发重建。

**误解八：以为段重启会重算配置。** 不会。`load_or_derive_config` 先读 `hnsw_config.json`，读到就直接用建图当时的参数；只有文件缺失才走 `derive_config` 现算。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/types.rs` | `HnswConfig` | 集合级配置声明与默认值 |
| `lib/segment/src/types.rs` | `mismatch_requires_rebuild` | 区分需重建与不需重建的参数 |
| `lib/segment/src/types/graph_indexing.rs` | `IndexingEffort` | effort 到默认 ef_construct 的映射 |
| `lib/segment/src/index/hnsw_index/config.rs` | `HnswGraphConfig` | 段级配置与 m0/ef 派生 |
| `lib/segment/src/index/hnsw_index/hnsw.rs` | `derive_config` | KB 阈值换算成向量条数 |
| `lib/segment/src/index/hnsw_index/mod.rs` | `HnswM` | m 与 m0 的分层连接数 |
| `lib/segment/src/index/hnsw_index/graph_layers_builder.rs` | `get_random_layer` | 几何分布决定点层级 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`HnswConfig`、`HnswGraphConfig`、`GraphLayersBuilder` 的直接出处。
- [Qdrant 索引配置文档](https://qdrant.tech/documentation/guides/optimize/)：`m`、`ef_construct`、`full_scan_threshold` 的产品语义与调参建议。
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：连接数与层级几何分布的理论依据。

## 与主核 / AI 的关系

主核（`engine/db/`）若要接入 HNSW，这一页有四条可迁移的经验。

1. **配置要分声明面与派生面。** qdrant 用 `HnswConfig`（用户填）与 `HnswGraphConfig`（段内用）两层，把可空值填实、把单位换算、把派生字段算好。给 agent 设计配置系统时，别让运行时代码反复解析用户填的原始值——一次性派生并落盘更稳。

2. **一个参数改变多处行为时要写清分布公式。** `m` 同时管连接数与层级分布，`level_factor = 1/ln(m)` 把这件事量化。给 agent 写索引参数说明时，把"调这个会连带影响什么"用公式写死，而不是只写一句"越大越准"。

3. **区分昂贵改动与便宜改动。** `mismatch_requires_rebuild` 精确列出哪些参数要重建、哪些不用。给 agent 设计配置热更新时，先分类"改了要重建物理结构"和"改了只需重新加载"，避免把所有改动都当成重载。

4. **阈值要有明确的换算基准。** `full_scan_threshold` 从 KB 换成向量条数，注释给出"1Kb = 1 vector of size 256"。给 agent 写阈值参数时，同时给出换算示例，让调参者知道这个数字在自己的数据上意味着多少条。

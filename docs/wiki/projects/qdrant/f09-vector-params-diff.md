---
project: qdrant
feature: vector-params-diff
title: 集合配置增量更新：VectorParamsDiff 只改部分参数、ConfigMismatch 触发重建
page_type: feature
schema_version: 2
refs:
  - path: lib/collection/src/operations/types.rs
    symbols: [VectorParamsDiff, VectorsConfigDiff, check_vector_names]
  - path: lib/collection/src/operations/config_diff.rs
    symbols: [DiffConfig, HnswConfigDiff, update]
  - path: lib/collection/src/config.rs
    symbols: [update_vectors_from_diff]
  - path: lib/collection/src/collection/collection_ops.rs
    symbols: [update_vectors_from_diff, update_quantization_config_from_diff]
  - path: lib/shard/src/optimizers/config_mismatch_optimizer.rs
    symbols: [ConfigMismatchOptimizer, has_config_mismatch, plan_optimizations]
  - path: lib/segment/src/types.rs
    symbols: [mismatch_requires_rebuild]
---

# 集合配置增量更新：VectorParamsDiff 只改部分参数、ConfigMismatch 触发重建

## 先讲个场景

集合建好以后，你发现 HNSW 图的连接数 `m` 设得太小、召回不够；或者你想给一个已经积累了百万点的集合打开标量量化，省下一半内存。最笨的办法是导出所有点、改配置、再全部重新导入——但那意味着停机、重写、且要保证导入期间不丢写。

qdrant 给出的答案是「配置也能增量更新」：你只提交一个 `VectorParamsDiff`，里面写 `hnsw_config: { m: 32 }`，其他字段一个字都不提。服务端把这份 diff 覆盖到现有配置上——没给的字段继承旧值，给了的字段顶替旧值——再把新配置持久化。注意这一步只改了**配置文件**，磁盘上已经建好的 HNSW 图还是按老参数建的，量化码也还没生成。真正让物理存储追上新配置的是后台的 `ConfigMismatchOptimizer`：它逐段比较「段内生效配置」与「集合当前要求配置」，发现不一致就把段标记成待优化，优化器重建新段、生成新图或新量化码，再通过代理段原子换段。

所以这一页讲两件事：diff 如何拼出新配置，以及新配置如何慢慢变成物理现实。这是「配置变更改变的是物理存储而非语义」的典型——点还是那些点，向量值没变，但它们的组织方式换了。

<figure class="wiki-viz" data-viz="qdrant-vector-params-diff-quantization" data-kind="state-diff" data-title="改量化开关前后段内计算结果与物理存储的差异"></figure>

## 一句话职责

`VectorParamsDiff` 用一组 `Option` 字段表达「只改这几项」，经 `VectorsConfigDiff.check_vector_names` 校验向量名后由 `CollectionParams::update_vectors_from_diff` 逐字段 `update` 合并进现有配置并落盘；随后 `ConfigMismatchOptimizer` 用 `has_config_mismatch` 比较段内生效配置与新配置，把 HNSW 或量化不一致的段送进 `plan_optimizations` 重建，达到「改配置不动点、后台慢慢换物理存储」的效果。

## 机制是什么

### 增量更新的核心：Option 字段充当「未指定」标记

`VectorParamsDiff` 有四个字段：`hnsw_config: Option<HnswConfigDiff>`、`quantization_config: Option<QuantizationConfigDiff>`、`on_disk: Option<bool>`、`memory: Option<Memory>`。全部是 `Option`——`None` 表示「这项不动」，`Some` 才表示要改。这就是 diff 的全部秘密：用类型系统区分「没给」与「给了空值」，不需要额外的布尔标记。

`HnswConfigDiff` 自身也是同样的形态：`m`、`ef_construct`、`full_scan_threshold`、`max_indexing_threads`、`on_disk`、`memory`、`payload_m`、`inline_storage`、`indexing_algorithm`、`indexing_effort` 十个字段全是 `Option`。要只改 `m`，提交 `{"m": 32}`，其余九个字段反序列化成 `None`，合并时自然继承旧值。

### DiffConfig trait：一处定义、多处复用

`DiffConfig<Diff>` trait 只声明一个核心方法 `fn update(&self, diff: &Diff) -> Self`，语义是「diff 优先级更高，diff 里给的字段一定出现在结果里」。它还有 `update_opt` 辅助方法：`None` 直接返回 self 的克隆。这个 trait 为 `HnswConfig`、`HnswConfigDiff`、`OptimizersConfig` 等多个类型实现——同一套「按字段覆盖」逻辑复用到集合配置、优化器配置、HNSW 配置等各个层面。

`impl DiffConfig<HnswConfigDiff> for HnswConfig` 的 `update` 逐字段写 `m: m.unwrap_or(self.m)`、`ef_construct: ef_construct.or(self.ef_construct)`……每个字段要么是 `Some(新值)` 要么回退到旧值。注意 `Option::or` 与 `unwrap_or` 的细微差别：`Option<Option<T>>` 场景用 `or` 保留嵌套结构，`Option<T>` 用 `unwrap_or` 取旧标量。这正是「嵌套 Option 表达三层语义」的地方——`Some(None)` 可以表示「显式清空某字段」，与 `None`（不动）区分开。

### 合并落到配置对象并落盘

`CollectionParams::update_vectors_from_diff` 遍历 `VectorsConfigDiff.0` 的每个 `(vector_name, update_params)`，先 `get_vector_params_mut(vector_name)` 取到该向量的现有参数（向量名不存在直接报错），再解构 diff 的四个字段逐个应用。HNSW 的处理有个分支：若现有 `vector_params.hnsw_config` 已经是 `Some`，就 `existing_hnsw.update(&hnsw_diff)` 合并；否则直接把 diff 本身当成新配置。量化配置则是整份替换——四种量化变体或 `Disabled` 直接映射成新的 `QuantizationConfig`，`Disabled` 变成 `None`。

上层 `Collection::update_vectors_from_diff` 在持有 `collection_config` 写锁时先做 `check_vector_names` 校验，再调用合并，最后 `config.save(&self.path)` 写到磁盘。源码注释明确写着：改完之后必须调用 `recreate_optimizers_background` 用新配置重建优化器——这一步就是让后台优化器看到新参数的桥梁。

### 后台重建：ConfigMismatchOptimizer

配置写了不等于物理变了。`ConfigMismatchOptimizer` 的注释说得直白：用户改了 HNSW 参数，某个段已按旧参数建了图，现在配置与生效值不一致，这个段必须重新优化才能应用新配置。

`has_config_mismatch` 逐段检查四类不一致：payload 存储冷热、`id_tracker` 内存放置、稠密向量的 HNSW/量化配置、稀疏索引的内存放置。以稠密向量为例：段内 `vector_data.index` 若是 `Indexes::Hnsw(effective_hnsw)`，就取目标 HNSW 配置（向量专属优先，否则用全局），调 `effective_hnsw.mismatch_requires_rebuild(&target_hnsw)`——只重建那些真正影响图结构的参数变了的情况，不是任何字段一变就无脑重建。量化则是比较段内 `quantization_config` 与目标，参数变了且需重建就标 True；若当前段未索引，只检查「开启状态是否变化」，并用一个 feature flag 防无限循环。

`plan_optimizations` 把有 mismatch 的段按向量字节数从大到小排序，逐个 `planner.plan(vec![segment_id])` 交给通用优化框架。重建出的新段用新配置建图或编码量化码，再通过 `ProxySegment` 原子替换——这段交接机制在 e01 优化页讲过，这里只需知道「配置变更最终落到一次后台换段」。

### 为什么改配置是「慢一拍生效」

写入配置是同步的、毫秒级；段重建是异步的、秒到分钟级。中间窗口里，查询仍用段内旧配置生效的物理结构（旧图、无量化码），但集合配置文件已经是新的。这正是 `ConfigMismatchOptimizer` 存在的意义：让物理状态最终收敛到配置声明，而不是在配置写入那一刻阻塞所有查询。

<figure class="wiki-viz" data-viz="qdrant-vector-params-diff-overlay" data-kind="struct-layout" data-title="VectorParamsDiff 可选字段逐项覆盖基准配置的布局"></figure>

## 数据结构长什么样

### VectorParamsDiff 的四个字段

`VectorParamsDiff` 定义在 `lib/collection/src/operations/types.rs`，四个字段各自携带独立的「是否改动」语义：

| 字段 | 类型 | 合并方式 | 说明 |
|---|---|---|---|
| `hnsw_config` | `Option<HnswConfigDiff>` | 逐字段 update（增量） | 空对象 `{}` 会 unset 该向量专属 HNSW 配置，回退到全局 |
| `quantization_config` | `Option<QuantizationConfigDiff>` | 整份替换 | 四型之一或 `Disabled`；`Disabled` 映射成 `None` 即关闭 |
| `on_disk` | `Option<bool>` | 直接覆盖 | 已废弃，推荐用 `memory` |
| `memory` | `Option<Memory>` | 直接覆盖 | 原始向量存储的内存放置，pinned 不支持稠密向量 |

`hnsw_config` 的 serde 属性写着 `skip_serializing_if = "is_hnsw_diff_empty"`——`None` 或 `Some(HnswConfigDiff::default())` 都不序列化，因为两者都表示「没有实质改动」。`is_hnsw_diff_empty` 的判断就是「Option 为空 或 diff 等于默认值」。

### HnswConfigDiff 的十字段模板

`HnswConfigDiff` 的十个字段全带 `#[serde(skip_serializing_if = "Option::is_none")]`。其中 `ef_construct` 有 `#[validate(range(min = 4))]`——小于 4 的建图宽度直接被校验拒绝；`full_scan_threshold` 有 `min = 10`。`indexing_effort` 有四个档位（low/medium/high/xhigh），注释写明各自派生出的默认 `ef_construct` 是 64/100/200/400。`m=0` 会关闭主 HNSW 图，但 `payload_m` 为正时仍会建 payload 感知的边——注释特别提醒「仅靠这个设置不保证精确搜索」。

这些字段不是简单的数据容器：`m` 控每节点边数、`ef_construct` 控建图时候选宽度、`full_scan_threshold` 控小段是否走全扫描、`payload_m` 控过滤感知边——每个字段对应一种误差或代价来源。改哪一个，就在对应的维度上改变搜索质量或建图成本。

### QuantizationConfigDiff 的五种分支

`QuantizationConfigDiff` 是枚举：`Scalar(ScalarQuantization)`、`Product(ProductQuantization)`、`Binary(BinaryQuantization)`、`Turbo(TurboQuantization)`、`Disabled(Disabled)`。`new_disabled()` 返回 `Disabled(Disabled::Disabled)`，用来显式关闭量化。`Validate` 实现逐变体调各自参数的 `validate()`，`Disabled` 恒通过。这个枚举与 `QuantizationConfig` 四型一一对应，唯独多出一个 `Disabled` 来表达「从有到无」——因为 `None` 在 diff 里已经被「不动」占用了，必须有个显式值才能表达「关掉」。

### VectorsConfigDiff：按向量名索引的 diff 表

`VectorsConfigDiff(pub BTreeMap<VectorNameBuf, VectorParamsDiff>)` 是一张以向量名为键的 diff 表。它让多路命名向量能各自独立改配置——比如文本向量改 HNSW 参数，图片向量开量化，互不影响。`check_vector_names` 遍历所有键，用 `collection.vectors.get_params(vector_name)` 确认每个名字都在集合里，不存在就报 `vector_name_not_exists`。`From<VectorParamsDiff>` 实现把单份 diff 包成默认向量名（`DEFAULT_VECTOR_NAME`）的映射表，方便单向量集合用。

### 段内生效配置与 mismatch 判定

`ConfigMismatchOptimizer` 拿到的不是 diff，而是重建后的 `SegmentOptimizerConfig`：里面有 `dense_vectors: HashMap<VectorName, VectorDataConfig>` 等目标配置。它用 `segment.config()` 读段的生效配置，逐项比较。`mismatch_requires_rebuild` 在 `HnswConfig`、`QuantizationConfig` 等类型上都有实现——这个方法只回答一个问题：当前参数与目标参数的差异是否**需要重建物理结构**。比如 HNSW 的 `max_indexing_threads` 变了不影响图结构，不需要重建；`m`、`ef_construct` 变了则影响图，需要重建。这种细分避免了「改个线程数就全库重建」的浪费。

<figure class="wiki-viz" data-viz="qdrant-vector-params-diff-rebuild" data-kind="step-machine" data-title="新配置下发后优化器标记段并重建索引的推进"></figure>

## 怎么实现的

### 第一步：API 层接收并校验请求

REST 与 gRPC 的 `UpdateCollection` 请求携带 `vectors: Option<VectorsConfigDiff>`（或等价的 gRPC 结构），经 `conversions.rs` 转成内部的 `VectorsConfigDiff`。`VectorParamsDiff` 自身的 `#[validate(nested)]` 会校验嵌套的 `HnswConfigDiff`（如 `ef_construct >= 4`）与量化参数——在写配置之前就挡下非法值。

### 第二步：校验向量名存在

`Collection::update_vectors_from_diff` 在 `collection_config` 写锁内先调 `update_vectors_diff.check_vector_names(&config.params)`。这一步防止 diff 引用一个集合里根本不存在的向量名——否则合并时会新建一个幽灵配置，与实际点数据对不上。

### 第三步：逐向量合并字段

`CollectionParams::update_vectors_from_diff` 遍历 diff 表，对每个向量名 `get_vector_params_mut` 取现有参数，解构出四个字段逐个处理：HNSW 有旧值就 `existing.update(&hnsw_diff)`，没旧值就把 diff 升格成完整配置；量化按五分支映射成新的 `QuantizationConfig` 或 None；`on_disk` 与 `memory` 直接覆盖 `Some` 值。合并全程只碰配置结构，不碰任何段文件。

### 第四步：持久化并重建优化器

`config.save(&self.path)` 把新配置写到集合目录。随后 `recreate_optimizers_background` 用新配置重建优化器集合——这是让 `ConfigMismatchOptimizer` 看到新目标配置的关键一步。若不重建，后台优化器仍持旧目标，永远不会发现 mismatch。

### 第五步：优化器扫描段找不一致

`ConfigMismatchOptimizer::plan_optimizations` 遍历 `planner.remaining()` 里的每个段，调 `has_config_mismatch` 检查四类不一致。稠密向量侧比较 HNSW `mismatch_requires_rebuild` 与量化参数差异，稀疏侧比较索引内存放置，另加 payload 存储冷热与 id_tracker 放置。有 mismatch 的段按 `max_available_vectors_size_in_bytes()` 从大到小排序——先重建大段，收益最高。

### 第六步：重建与换段

对每个选中的段，`planner.plan(vec![segment_id])` 把它交给通用段优化框架。优化线程读旧段、按新配置建新段（新 HNSW 图或新量化码），优化期间写入由 `ProxySegment` 承接，完成后原子替换。查询在换段前后看到的是同一批点，只是物理组织变成了新配置的样子。

### 第七步：物理收敛

换段完成后，段内生效配置与新集合配置一致，`has_config_mismatch` 返回 false，优化器不再选中它。至此「改配置」这件事才算真正完成——从配置写入到物理收敛，中间隔着一次或多次后台换段。

## 一次操作里数据怎么变

看一个具体例子：集合有一路名为 `text` 的向量，当前配置 `m=16`、无量化、向量在 RAM。开发者提交 diff：`{"text": {"hnsw_config": {"m": 32}, "quantization_config": {"scalar": {...}}}}`。

| 步 | 动作 | 集合配置 | 段内生效配置 | 查询路径 |
|---|---|---|---|---|
| 0 | 改前 | m=16，无量化 | m=16 的图，原始向量 | 原始向量算距 |
| 1 | API 校验 diff | 未改 | 未改 | 同上 |
| 2 | check_vector_names 通过 | 未改 | 未改 | 同上 |
| 3 | 合并：m→32，开标量量化 | 已改，落盘 | 未改 | 同上 |
| 4 | 重建优化器 | 已改，新目标 | 未改 | 同上 |
| 5 | mismatch 检测命中该段 | 已改 | m=16 ≠ 32、无量化 ≠ scalar | 同上 |
| 6 | 后台建新段 | 已改 | 新段 m=32 图 + 量化码 | 新段走近似打分 |
| 7 | 原子换段完成 | 已改 | m=32、scalar | 量化搜索 + 重打分 |

关键点在第 3 步与第 6 步之间：配置文件已经变了，但查询仍用旧段的物理结构——这就是「慢一拍生效」。第 6 步是真正花钱的地方：建图要重跑 HNSW 插入，量化要扫全段训练码本并编码。

再看「未给字段继承旧值」的具体表现。假设 diff 只有 `hnsw_config: {"m": 32}`，`HnswConfigDiff` 的其余九个字段都是 `None`。`existing_hnsw.update(&hnsw_diff)` 里 `ef_construct` 走 `diff.ef_construct.or(self.ef_construct)`——diff 是 None，取旧值。`memory` 同理。最终新配置只有 `m` 从 16 变成 32，其余字段原样保留。这正是「增量」二字的意思：不是重声明整份配置，而是把给的几项顶上去。

量化开关的变化最能说明「配置变更改变物理存储而非语义」。开启标量量化后，段的向量文件旁边多出一份量化码文件，搜索时 `RawScorer` 分派到量化打分器，先算近似距再用原始向量重打分。关闭量化则反过来——量化码文件不再被使用，优化器重建段时不再生成它。点的外部 id、payload、向量值全程不变，变的是「用什么结构回答查询」。

把这个例子再往前推一步，看看「索引段」与「可追加段」在配置变更上的差别。`has_config_mismatch` 对 appendable 段格外宽容：`id_tracker` 的内存放置只在段不可追加时才检查，因为可追加段用的是 mutable tracker，内存放置本来就不适用。量化的开启状态检查也留了一个 feature flag 的口子——未索引段上如果开了 appendable quantization，开关变化会被单独判定，避免「改一次配置、优化器反复重建同一段」的死循环。这些分支说明配置收敛不是简单的「比一下值不等就重建」：优化器要理解每种结构在什么形态下才适用某个配置，才能既不漏改也不空转。

时间轴上还有一点值得强调。第 5 步的 mismatch 检测发生在 `plan_optimizations` 里，它只做规划、不执行重建——真正的建图或编码发生在后续优化线程里。也就是说配置写完以后，至少隔了「优化器扫描」与「后台执行」两道异步关卡，物理结构才会变。这解释了为什么在高频更新的生产集合上改 HNSW 参数，不会立刻看到召回率跳变——得等所有段都依次重建完，效果才是全局一致的。

## 关键取舍

### 用 Option 表达「未指定」而非默认值

diff 的每个字段都是 `Option`，让「不动」与「改成默认」可区分。`HnswConfigDiff` 用 `is_hnsw_diff_empty` 把 `Some(default)` 也视作「无改动」——这是对「显式传了个空对象」的宽容处理，避免误触发重建。代价是每个字段都要写 `unwrap_or(self.x)` 的合并样板，但换来的是语义清晰。

### 配置写入与物理重建解耦

配置同步落盘、物理异步重建，让改配置不阻塞在线查询。代价是中间窗口里「配置声明」与「物理现实」不一致，需要 `ConfigMismatchOptimizer` 这个额外组件来收敛。这是典型的最终一致性取舍——用一点复杂度换可用性。

### 按是否影响物理结构决定是否重建

`mismatch_requires_rebuild` 细分到字段级别：改图结构参数触发重建，改线程数之类不触发。这让「改个非结构参数」不会引起全库重建。代价是每种配置类型都要实现一个判定方法，但它把「哪些字段值得花钱」的知识固化在类型里。

### 优先重建大段

`plan_optimizations` 按向量字节数倒序，先优化大段。这让有限的计算预算优先花在收益最高的段上——大段重建后省下的内存或提升的召回最大。

## 边界与常见误解

**误解一：以为改配置立即改变查询结果。** 不会。配置同步落盘，但段内物理结构要等 `ConfigMismatchOptimizer` 后台重建才更新。中间窗口里查询仍按旧段生效配置走。

**误解二：以为 diff 要重声明整份配置。** 不需要。没给的字段全是 `None`，合并时继承旧值。只写 `{"m": 32}` 就够了。

**误解三：以为传空 `hnsw_config: {}` 会把 HNSW 关掉。** 不会。`is_hnsw_diff_empty` 把空 diff 视作「无改动」，直接跳过。要关主图得显式设 `m: 0`。

**误解四：以为量化配置也是逐字段合并。** 不是。`quantization_config` 是整份替换——四型之一或 `Disabled`。只有 HNSW 配置是逐字段 `update`。

**误解五：以为任何配置字段变化都会触发重建。** 不会。`mismatch_requires_rebuild` 只在不影响物理结构的字段上返回 false，比如建图线程数。改了非结构字段不会全库重建。

**误解六：以为 diff 可以引用任意向量名。** `check_vector_names` 会校验每个名字都在集合里，不存在直接报 `vector_name_not_exists`——防止新建幽灵配置。

**误解七：以为 `m=0` 就能保证精确搜索。** 源码注释明确否定：`payload_m` 为正时仍会建 payload 感知边，且这个设置「alone does not guarantee exact search」。要精确得用查询侧 `exact` 参数。

**误解八：以为改配置会改点的向量值或 payload。** 不会。整个流程只碰配置结构和段物理组织，点的外部 id、payload、向量值一个字节都不变。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/collection/src/operations/types.rs` | `VectorParamsDiff` / `VectorsConfigDiff` / `check_vector_names` | diff 结构、按名索引与向量名校验 |
| `lib/collection/src/operations/config_diff.rs` | `DiffConfig` / `HnswConfigDiff` / `update` | 逐字段覆盖的合并逻辑 |
| `lib/collection/src/config.rs` | `update_vectors_from_diff` | 把 diff 合并进现有配置 |
| `lib/collection/src/collection/collection_ops.rs` | `update_vectors_from_diff` / `update_quantization_config_from_diff` | 持锁校验、落盘与优化器重建 |
| `lib/shard/src/optimizers/config_mismatch_optimizer.rs` | `ConfigMismatchOptimizer` / `has_config_mismatch` / `plan_optimizations` | 段配置比对与重建规划 |
| `lib/segment/src/types.rs` | `mismatch_requires_rebuild` | 字段级判定是否需要重建物理结构 |

## 参考

- [Qdrant 官方文档：Collection 更新](https://qdrant.tech/documentation/concepts/collections/)：通过 API 更新集合参数的说明。
- [Qdrant 官方仓库](https://github.com/qdrant/qdrant)：`lib/collection/src/operations/config_diff.rs`、`lib/shard/src/optimizers/config_mismatch_optimizer.rs` 的源码出处。
- [Qdrant 官方文档：量化](https://qdrant.tech/documentation/guides/quantization/)：量化配置与重新索引的关系。

## 与主核 / AI 的关系

主核同样要支持「在线改配置」，这里给出三点可借鉴的经验。

1. **用 Option 区分「未指定」与「显式默认」。** `VectorParamsDiff` 的每个字段都是 `Option`，让增量更新有精确的语义。agent 生成的部分更新请求也应有同样的区分——一个字段缺失与一个字段被显式清空，是两件完全不同的事。
2. **配置声明与物理现实解耦，用后台收敛补上。** 配置同步落盘、索引异步重建，让改配置不阻塞查询。代价是需要一个显式的 mismatch 检测器。agent 的运行时配置变更也应如此：先更新声明，再让执行层逐步收敛，而不是在写入点阻塞所有任务。
3. **重建判定下沉到字段级。** `mismatch_requires_rebuild` 只在该字段真的影响物理结构时才触发重建，避免「改个线程数全库重来」。agent 的配置变更若代价高昂，也要有这种「哪些改动值得重建」的判定，而不是一律全量重做。

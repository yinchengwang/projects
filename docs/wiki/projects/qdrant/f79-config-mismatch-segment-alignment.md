---
project: qdrant
feature: config-mismatch-segment-alignment
title: ConfigMismatchOptimizer：把配置漂移落成可替换的新段
page_type: feature
schema_version: 2
refs:
  - path: lib/shard/src/optimizers/config_mismatch_optimizer.rs
    symbols: [ConfigMismatchOptimizer, has_config_mismatch, plan_optimizations, requested_vectors_memory]
  - path: lib/segment/src/types.rs
    symbols: [HnswConfig, mismatch_requires_rebuild, QuantizationConfig]
  - path: lib/collection/src/optimizers_builder.rs
    symbols: [build_segment_optimizer_config, build_optimizers]
  - path: lib/collection/src/operations/config_diff.rs
    symbols: [HnswConfigDiff, DiffConfig]
  - path: lib/shard/src/optimizers/segment_optimizer.rs
    symbols: [SegmentOptimizer, optimized_segment_builder, temp_segment]
  - path: lib/shard/src/optimize.rs
    symbols: [build_new_segment, finish_optimization, execute_optimization]
  - path: lib/collection/src/collection_manager/optimizers/config_mismatch_optimizer.rs
    symbols: [test_hnsw_config_mismatch, test_quantization_config_mismatch_vector_specific, test_id_tracker_memory_mismatch]
---

# ConfigMismatchOptimizer：把配置漂移落成可替换的新段

## 先讲个场景

集合已经运行了一段时间。工程师先给一批小段建立 HNSW，再从集合配置中把 `m` 改大，并关闭量化：查询仍可能命中旧图与旧量化码，直到每张漂移段重做。另一位工程师只调高建图线程数，希望新任务更快，并不期待旧图因此全部重写。两次更新在日志里只是一组配置差异，后台却要区分：前者改变了最终索引形态，后者只改变构建资源。若一看到集合配置变了就重建所有段，运维很快会在每次试参数时付出不必要的磁盘重写；若一直不处理，一部分段会长期保留旧形态。下面的模型先追踪一张已经建过索引的段，看看目标字段改变后它如何被选中、重新构建并换走。配置变更本身不是永久阻塞写入的全局重建。

## 一句话职责

`ConfigMismatchOptimizer` 读取剩余段的生效配置，把与现行集合目标不兼容的段提交为单段重建任务，让公共建段与换段流程生成符合目标结构的新段。它不比较历史操作文本；只有目标段已经建立的索引、当前结构或放置与目标的要求不同，并且该差异值得重建时，才向规划器提交一次工作请求。

## 机制是什么

### 漂移靠目标形态判断，不靠历史操作日志猜测

一次集合更新可能涉及普通增删、命名向量和多个全局配置。对这张优化器而言，这些操作共同影响的是已生成的 `SegmentOptimizerConfig` 和全局 HNSW 配置；具体是哪个请求造成了不同不在比较范围里。它的判断对象区分了段格式和设置对象：内存映射变冷，可能不改变某一维数值，却会改变这个向量分布在大段上的布局。

### 先看已经生成的索引，再对比它的专属字段

仅有一个 HNSW 参数的差异不意味着普通前缀扫描段需要重建。`Indexes::Plain` 不受 HNSW 比较分支处理，只有 `Indexes::Hnsw(effective_hnsw)` 才读取目标的 `HnswConfig`。量化存在性变更也依赖于已有索引或者源码接受的 appendable quantization 条件。否则刚建的普通段和新配置不同只说明它尚未执行索引任务，不应陷入不断按目标建同一种普通段的循环。

### 对齐是新段的可验证结果

`mismatch_requires_rebuild` 这个名字表达判据，不表示修改源元数据。通用 `SegmentOptimizer` 与实际构建路径按配置创建新段。在旧段仍服务查询与写入的时候，目标任务与代理并行；完成之后再替换。对齐是否能保持还由后续发布检查、写追平和真实配置回读保证，不由一次布尔判断保证。

## 数据结构长什么样

- `ConfigMismatchOptimizer` 自己持有 `segments_path`、`temp_path`、`thresholds_config`、`segment_optimizer_config`、`global_hnsw_config`、`hnsw_global_config` 和耗时聚合器。它没有独立的段索引；`planner.remaining()` 是每次任务选择时看见的集合，取到的是同段上的 `RwLock`。
- `SegmentOptimizerConfig` 内含按向量名索引的 `dense_vectors` 和 `sparse_vectors`，并携带目标段的 `payload_storage_type`、`id_tracker_memory` 及 `cache_after_build`。稠密侧各有 `hnsw_config` 与 `quantization_config`；`build_segment_optimizer_config` 填入向量参数，将向量级 HNSW 覆盖到全局设置。量化则是向量的配置优先于全局量化配置，缺省才用全局结果；缺省向量的内存位置以 `Option<Memory>` 能表达未指定。`global_hnsw_config` 是后备规则，不等于只要存在就强制全部趋同。
- 段的 `SegmentConfig` 是带字段名和变体的现役记录。`vector_data` 中同时可见 `index` 和 `quantization_config`；`index` 是 `Indexes::Plain` 或带结构的 `Indexes::Hnsw`。稀疏侧用 `index.index_type`，源码区分为 `MutableRam`、`ImmutableRam` 与 `Mmap`。这种结构能区分 HNSW 的强弱放置与稀疏请求的布局，不能只把两边的内存开关当一种字段。
- 磁盘上的段不是计划中的模型快照，而是部件集合。规划只读 `segment.config()`、`vector_names()` 与有效向量大小等接口；前者可看到现存图、量化和存储类型，后者用于编排顺序。构建完成后 `SegmentBuilder` 由独立临时部件汇成能加载的目标目录，而不是只把上述布尔值改为新值。磁盘中短小的配置记录、向量文件、图和稀疏索引可以分别变化；一份配置是否和目的相符，不应从某个索引文件的大小去猜。`OptimizationPlanner` 保存 `remaining`、`scheduled`、`running` 和 `optimizer`。剩余项是 `BTreeMap<SegmentId, &Arc<RwLock<Segment>>>`，已为其他优化器排入的段在这里除名。本类 `plan_optimizations` 调用 `planner.plan(vec![segment_id])` 构建单输入批次，调度层再把它解释为需要做优化工作的一组来源。`Segments` 的读锁保护读取时区间的配置与有效大小；`OptimizationPlanner::remaining` 不是历史版本集合，只留下当时还没被拿走的工作来源。
- 目标是值的组合，而非全局变量单独起作用。`DenseVectorOptimizerConfig` 中的 `size`、`distance`、`hnsw_config`、`quantization_config` 与 `multivector_config` 等对象构成命名向量目标，稀疏侧还有独立的 `storage_type`、`modifier` 和索引类型。一个新向量名不应以旧向量值作为不知名向量的缺省。向量名字来自配置字段，内部还被 `VectorNameBuf` 表示，不能把名字相同当成底层布局已相同；索引类型和内存位置各存于不同位置。
- 一次现存差异在 `planner.scheduled` 中成为 `(Option<Arc<Optimizer>>, Vec<SegmentId>)` 的一项；计划者的 `optimizer` 被设置为本优化器的自身引用。对原段执行的是 `OptimizationPlanner::remaining` 的管理副本，随后真正的源段被判读为可操作对象。若它已经成为代理，不属于正常待优化来源，这时是并发状态约束，而非漂移检查应当误报的理由。

## 怎么实现的

### 1. 先判断负载与 ID 追踪器的公共形态

`has_config_mismatch` 先读目标段自身的 `payload_storage_type.is_cold()` 与规划要求的冷热是否相等，不相等即返回真。ID 放置检查有前提：现行要求由 `id_tracker_memory` 提供，旧段必须不是 appendable，且实际 tracker 放置不同。未索引的普通段使用可变 tracker，真正建立索引时才采用当前要求；若把这条放进所有段的检查，就会让普通段因为仍未切换存储形式反复进入队列。

### 2. 向量各自评估，任一项不同就能选中整张段

稠密侧的 `vector_data.iter().any` 以向量为单位串起三个检查。已建 HNSW 时，同名向量的 `DenseVectorOptimizerConfig.hnsw_config` 为目标，没有命中该名时回退至 `global_hnsw_config`；比较的是 `effective_hnsw` 而非后台计划中的全部字段。仅 `mismatch_requires_rebuild` 为真就触发重建。`m` 决定主图每个节点的边数；默认 `payload_m` 可能沿袭 `m`，比较用公开结构中的对应值，不能把它另当未检查项。

### 3. 设计要求用作输入，而非能立刻改历史

稠密原向量要通过 `requested_vectors_memory` 得到配置指定的内存放置；若段实际存储有 `Some(memory)`，冷热不一致也会触发。求值涉及 `Memory::is_cold`，即显式 `Cold` 与 `Cached` 的区别，`Cached`、`Pinned` 对有两者行为的接口不视为都需变冷。目标未显式指定时，此处不把自动放置当成已经设置的一个常量。随后有一个 `mismatch_requires_rebuild` 的单独调用，历史代码如只与一个布尔是否存放在盘上对比，便不能准确解释这里的三态内存语义。

### 4. HNSW 的重建判据采用最终有效形态

`HnswConfig::mismatch_requires_rebuild` 逐项比较 `m`、解析得到的有效 `ef_construct`、`full_scan_threshold`、`payload_m`，以及解析得到的实际 `memory_placement`、`inline_storage`、解析得到的 `indexing_algorithm`。`max_indexing_threads` 并不在比较列表里；`ef_construct` 若由 `indexing_effort` 推导，表示默认的显式赋值和对应推导有相同的有效值，不能当作新建图。其它解析型字段同理，保留旧配置中的显式写法不是目标。

### 5. 量化既有参数比较，也有状态跨越的分支

两侧 `quantization_config` 都是 `Some` 时，`zip` 配合 `QuantizationConfig::mismatch_requires_rebuild` 比较，当前实现的判据是枚举结构的相等性；量化档位、参数乃至量化种类的差异都可导致不相等。关闭则改变 `is_some()` 结果。源码只有在两个配置都非空时比较微参数，不能把缺省本身当成“已关闭量化”与某种不可见参数的差别。`memory_placement()` 与启用量化要分开看：只是改变量化内容或开关，并不等于原始向量内存位置变更。

### 6. 从无到有要验证能否让本任务生效

`unwrap_or_else` 在有一方没有量化配置时继续做状态判断：`vector_data.index.is_indexed()` 或满足适配的 appendable 条件。追加条件不仅看全局 `appendable_quantization`，还要求两边存量化开关时的对象支持该模式。`QuantizationConfig::supports_appendable` 源代码只认 `Binary` 与 `Turbo`，不要把全部量化配置都当成可追加。这仍只是触发条件；实际建图与挂载行为还取决于目标配置和通用优化策略，不能由这里的布尔值独自保证生成某种 HNSW。

### 7. 显式放置先规范化，再处理稀疏索引

`requested_sparse_index_memory` 从同名稀疏配置读取有效 position，若没有请求便返回空不从后续判断触发。存在请求时，`MutableRam` 被明确忽略：源码上的注释就是 mutable RAM 不重建。`ImmutableRam` 与 `Mmap` 都进入 `memory_placement` 比较：cold/cached 的 Mmap 索引不等同于 pinned 的不可变内存索引。开关仍针对有明确要求的同名向量、同类型索引，而不是把所有稀疏结构改造成一套新格式。

### 8. 选段顺序只表达一个单段任务

合格段经由 `filter_map` 按 `max_available_vectors_size_in_bytes()` 得到体积，循环内过滤保留真实零，读取错误走 `unwrap_or_default`，规划并不把错误变成段无数据。再按 `Reverse(*vector_size)` 降序排列，逐项 `planner.plan(vec![segment_id])`。不同段是一个个任务，不会由本函数合成多张束。大的漂移段在计划中更靠前，并不等于已取得最高运行时优先级，也不保证不会撞见调度预算或已被其他任务占用的段。

### 9. 信任配置目标，却不越权代替构建器

从 `impl SegmentOptimizer` 可见：`optimized_segment_builder` 通用方法收集各段同名向量的有效数据量，再按阈值和延迟点决定目标形态。配置修改可能让一部分段输出转为带索引或不同存储布局；这种改变也通过配置本身动态发生。独立传感器式的解释是：这类比较提供应重做的候选，`ShardOptimizationStrategy` 拿同一优化器的参考配置驱动 builder，最终由 `SegmentBuilder`、索引与量化构建路径落实。源码没有宣称校验完成后无需处理更新，因此不可把“立刻关闭量化”误理解为立刻删除活动段的码。

### 10. 可验证的是完成后的新段，而不是输入里的变化

测试先在随机段上用 `IndexingOptimizer` 生成索引，把新配置放入优化器。在 HNSW 与按命名向量的测试里，改动后计划才出现，完成重建后读出新段配置。量化与 ID 追踪器也有实际段配置断言，能验证用现行要求而非把全局字段覆盖所有情况。测试的测试工具本身是 `plan_optimizations_for_test`，验证静态计划与真实构建；不把它们当作生产并发调度或所有配置有效值都覆盖的证明。

### 11. 未对齐与失败是不同的问题

配置变更本身可能合法，但段已经被其他优化占住，或者替换失败，这时要检查时间点、Io/CPU permit、操作取消以及源段有没有被改成代理。`ConfigMismatchOptimizer` 只提供选择，并不跳过通用优化流程的限制。回看选段判据可解释为何某些字段不会留下永久旧设置，或为什么某些任务不启动；若要解决构建资源、数据完整性、存储不可读等故障，应在构建和换段层诊断，不能靠关闭配置优化来进行修复。

## 一次操作里数据怎么变

用小型集合说明：S1 原先建过 HNSW，`m=16`，量化启用，负载与 ID 在内存；随后合法地把 `m` 设为 `32`、`ef_construct` 设为 `200`，又将量化关闭。S2 仍是普通扫描段，S3 另有待处理删除。这里仅定义例子不含实际向量。

1. **源段 C1 记下旧形态。** 改配置先保存现行目标。新目标与 C1 已生成索引时看到的目标并列存在；C1 现有的图与量化部件仍可读取。普通段 C2 不因配置中有新的 HNSW 值而自动被本优化器选中，所以同一集合里两种状态可以同时存活。
2. **读取 C1 的现役结构。** `has_config_mismatch` 先在 HNSW 比较中看到有效的 `m` 与 `ef_construct` 不同；关量化也移除目标对象。只要有一个差异被满足，就足以让该段进入计划，并不要求所有检查都失败。若 C2 的配置已经符合自身策略，反复选中它就没有实现上的依据。
3. **编排单段任务。** 把 C1 放入一个单段来源的批次。若它已经被同轮别的规划取走，则不在 remaining；得到任务后进入代理、构建、追平与换段公共流程，不与其他任务一起构成一个跨段事务。新输出与目标的关系先由优化器提供目标形态，随变量和待索引段的状态由构建层落实。
4. **输出 C1′ 携带新形态。** 公共构建阶段给新段 HNSW 使用新的建图设置并移除目标中的量化，C1′ 的向量内部行号由构建器重新归并。如果新输出仍在阈值下采用普通策略，应按实际 `SegmentBuilder` 的目标处理；原段有索引、有量化，不足以单独决定输出有图或有码。
5. **发布后重判。** 有效读到 C1′ 的配置与现行设置一致时，就不再因原来的漂移提交它。后续写入、合批或阈值策略可能使它再次成为某些优化器的任务；这是基于新段与新设置重新判断，而不是已提交的计划自动对后续变化生效。

<figure class="wiki-viz" data-viz="qdrant-align-config-matrix" data-kind="matrix-grid" data-title="配置漂移核对：一项不同，不等于每项重建"></figure>

## 关键取舍

1. **按生效段而非请求猜旧值。** 启动、配置恢复与从 API 更新都影响配置，检查实际生存形态能避免只看记忆中的更改。代价是读取每段配置并解开其有效设置；而建段动作仍可能耗时。
2. **区分轻参数差异与布局差异。** 某些构建线程数与最终索引形态无关，不必为了完全字面相同去重建。另一方面，内存放置改变成冷盘也会被比较，即使数字并未改；这项机制以布局为判断轴，而非承诺所有变化都便宜。
3. **默认与显式等价值需要规范化。** 能避免显式默认值触发无意义重建或不符目标的旧形态被误放行，配置分层的覆盖也会影响同名的目标。代价是源码对部分字段直接结构判等、对另一部分使用解析值，更换前必须读相应实现。
4. **批量优化依赖公共流程而非复制特例。** 此优化器只需提供风险较小的单段方案；它依赖替换与回收逻辑。代价是“对齐完成”滞后于配置改动，且任务可因源段状态和资源而失败。

## 边界与常见误解

- **不是说漂移一出现，旧段就立即失效。** API 可以改变目标配置，规划、构建与换段是异步的。期间仍由旧形态服务；不能据此认为变更未持久化或旧段立即损坏。
- **不是说改量化参数就只看量化开关。** 当两侧都存在量化目标，`QuantizationConfig::mismatch_requires_rebuild` 会直接比较配置结构。反过来，内存冷热点属另一个维度，并不存在“整个量化配置结构全不同但任何改变都只用挂载完成”的普遍保证。
- **不是所有段都必须 HNSW 对齐。** `Indexes::Plain` 不进入 HNSW 差异分支；新的配置也可能自然选择 plain。ID 放置针对非 appendable，稀疏 `MutableRam` 不要求重建。
- **不是任意调整设置都必定导致本优化器处理。** 例如 `HnswConfig::mismatch_requires_rebuild` 不比较线程数；显式 `memory` 与旧的等价开关经实际值比较，默认算法和由 effort 推导的 `ef_construct` 也看解析结果。另一个优化器仍可因尺寸或删除等其他原因选同一段。
- **不是计划后就已经扣除了还在运行的段。** 规划器依赖输入的剩余集合；一轮有成功也可能因调度或资源限制继续留下漂移。最终到新段配置与调度执行记录核对，比单次返回的计划数量更有说明力。

## 源码落点

- `lib/shard/src/optimizers/config_mismatch_optimizer.rs`：各类内存位置、HNSW 与量化判断，单段过滤和体积降序。
- `lib/segment/src/types.rs`：`HnswConfig`、`QuantizationConfig` 与 `Indexes` 的有效比较和 appendable 量化分支。
- `lib/collection/src/optimizers_builder.rs`：实际目标配置的构建；`lib/collection/src/optimizers_builder.rs` 的 `build_optimizers` 说明优化器的组合。
- `lib/shard/src/optimizers/segment_optimizer.rs`、`lib/shard/src/optimize.rs`：优化策略、目标构建、追平、换段与持久化。
- `lib/collection/src/collection_manager/optimizers/config_mismatch_optimizer.rs`：HNSW、向量级量化与 ID 放置测试。

## 参考

- [Qdrant：配置集合](https://qdrant.tech/documentation/guides/administration/)：集合更新后触发的后续效果，以本版本源码为准。
- [Qdrant：优化器配置](https://qdrant.tech/documentation/guides/optimize/)：后台优化配置与段形态的关系。

## 与主核 / AI 的关系

AI 检索应用升级训练模型后常会更新索引参数，旧库要在一个可继续服务的扩展过程里逐步采用新格式。这里不搬移逻辑业务 ID，而是为可本地处置的段建立替代结构；对应用而言，持续写入、命中质量与磁盘占用需要按阶段验证。主核里的配置迁移也应有生效状态与明确的目标段：改目标、重建完成与旧版本回收是三种不同观察，不能用一个配置文件修改时间替代持久验证。

<figure class="wiki-viz" data-viz="qdrant-align-config-rebuild" data-kind="step-machine" data-title="重建是把目标形态重新做出来"></figure>

<figure class="wiki-viz" data-viz="qdrant-align-config-fork" data-kind="flow-chart" data-title="有漂移才入队，无漂移不提交"></figure>

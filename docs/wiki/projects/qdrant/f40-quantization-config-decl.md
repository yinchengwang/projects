---
project: qdrant
feature: quantization-config-decl
title: 量化配置面 QuantizationConfig：四型声明与驻留开关
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/types.rs
    symbols: [QuantizationConfig, ScalarQuantizationConfig, ProductQuantizationConfig, BinaryQuantizationConfig, TurboQuantQuantizationConfig, CompressionRatio, ScalarType, Memory, mismatch_requires_rebuild, supports_appendable, memory_placement, always_ram]
  - path: lib/collection/src/operations/config_diff.rs
    symbols: [QuantizationConfigDiff, Disabled, new_disabled]
  - path: lib/collection/src/collection/collection_ops.rs
    symbols: [update_quantization_config_from_diff]
  - path: lib/shard/src/optimizers/config_mismatch_optimizer.rs
    symbols: [ConfigMismatchOptimizer, has_config_mismatch, mismatch_requires_rebuild]
  - path: lib/segment/src/vector_storage/quantized/quantized_vectors/config.rs
    symbols: [QuantizedVectorsConfig, QuantizedStorageKind, storage_kind, demote_ram_to_mmap]
  - path: lib/segment/src/vector_storage/quantized/quantized_vectors.rs
    symbols: [memory_placement, is_ram, quantized_vector_size]
---

# 量化配置面 QuantizationConfig：四型声明与驻留开关

## 先讲个场景

你建了一个向量集合，想给向量做量化省内存。qdrant 不让你直接指定"我要某种编码器"，而是让你在 Collection 配置里声明一个 `QuantizationConfig`——它是一个 untagged 枚举，四个变体对应四种量化：`Scalar`（逐维分档）、`Product`（子空间码本）、`Binary`（逐位符号）、`Turbo`（旋转加标量码）。每型有自己的配置结构，但都共享一组驻留开关：`memory`（Cold/Cached/Pinned 三档）与已废弃的 `always_ram`。声明之后，优化器会在后台按这份配置重建段、编出量化副本；搜索时再用查询参数决定要不要用这份副本。

这里有个容易踩坑的事实：**改配置不是立即生效的**。`update_quantization_config_from_diff` 只把新配置写进 Collection 配置并落盘，注释明确说之后必须调 `recreate_optimizers_background` 重建优化器。真正的变化要等 `ConfigMismatchOptimizer` 发现"段里的量化配置与目标不一致"，把这段挑出来优化重建，新段才带上新量化。所以用户改完开关立刻查，很可能还在用旧段——这个"慢一拍"是设计使然，不是 bug。

第二个要看清的是四个变体不是一个维度的四档，而是四种不同机制的并列。`Scalar` 带 `type` 与 `quantile`（分位截断），`Product` 带 `compression`（X4 到 X64 五档压缩比），`Binary` 带 `encoding` 与 `query_encoding`（非对称查询），`Turbo` 带 `bits`（五档位宽）。它们共享驻留开关与 `mismatch_requires_rebuild` 的"不匹配即重建"语义，但码宽、精度、适用库规模各不相同。这一页从四型声明出发，一路拆到驻留开关解析、增量 diff、配置失配检测、优化器重建段，以及驻留档位对内存与延迟的取舍。

<figure class="wiki-viz" data-viz="qdrant-qcfg-four-type-matrix" data-kind="matrix-grid" data-title="四型量化配置与码宽精度对照矩阵：按库规模与精度需求选型"></figure>

## 一句话职责

`QuantizationConfig` 是 Collection 配置里的量化声明：以 `Scalar`/`Product`/`Binary`/`Turbo` 四型之一指定编码方式，各型带自己的参数与共享的 `memory`/`always_ram` 驻留开关；改动通过 `QuantizationConfigDiff` 增量下发，由 `ConfigMismatchOptimizer` 检测失配并触发后台重建段，新段按目标配置编出量化副本。

## 机制是什么

### 它解决什么

**第一，把四种量化机制收进一个配置入口。** 用户不必知道编码器类名，只需在 Collection 配置里选一个变体、填它的参数。`QuantizationConfig` 是 `#[serde(untagged)]` 枚举，序列化时按内部结构自动判别类型——`scalar`、`product`、`binary`、`turboquant` 各自一套字段，不会混淆。

**第二，用统一开关控制驻留。** 四型配置都有 `memory: Option<Memory>` 与废弃的 `always_ram: Option<bool>`，`memory_placement()` 把两者解析成 `Option<Memory>`。这样"码常驻内存还是留在盘上"对所有量化类型用同一套语义表达，节点级低内存模式也能统一降级。

**第三，让配置变更可检测、可落地。** 每个配置结构实现 `mismatch_requires_rebuild`，`QuantizationConfig` 再汇总。优化器拿段内实际配置与目标配置比对，不一致就标记这段需要优化。`QuantizationConfigDiff` 则让 API 只传变化的部分，未声明的保持原值。

### 它不解决什么

- **不是立即生效的开关。** 配置写盘后要等优化器重建段；`recreate_optimizers_background` 之前的优化器仍用旧配置。
- **不直接编码向量。** 配置只是声明，真正的编码由 `lib/quantization` 的编码器与各 `create_*` 完成。
- **不控制查询时的开关。** `ignore`/`rescore`/`oversampling` 属于查询参数 `QuantizationSearchParams`，与建段配置是两回事。
- **不保证任何量化都能追加。** `supports_appendable()` 只对 Binary/Turbo 返回 true；Scalar/Product 在新段上只能走不可变布局。
- **不改变原始向量。** 量化配置只决定量化副本怎么编，原始向量存储与距离度量不受影响。

### 上下游是谁

- **入口**：Collection 的 `VectorParams.quantization_config` 与集合级 `quantization_config`；后者作为缺省，前者按向量名覆盖。
- **变更**：`update_quantization_config_from_diff` 接收 `QuantizationConfigDiff`（四个变体加 `Disabled`）写回配置；`Disabled` 把 `quantization_config` 设为 `None`。
- **检测**：`ConfigMismatchOptimizer::has_config_mismatch` 遍历段的 `vector_data`，对每个向量名比对 HNSW、内存驻留与量化配置。
- **落地**：建段时 `QuantizedVectors::create` 按配置分派到四种 `create_*`；加载时 `storage_kind` 把配置映射成十个 `QuantizedStorageKind` 变体之一。

## 数据结构长什么样

### QuantizationConfig：untagged 四型枚举

`QuantizationConfig` 有四个变体：`Scalar(ScalarQuantization)`、`Product(ProductQuantization)`、`Binary(BinaryQuantization)`、`Turbo(TurboQuantization)`。每个包装结构只有一个嵌套字段——`scalar: ScalarQuantizationConfig`、`product: ProductQuantizationConfig`、`binary: BinaryQuantizationConfig`、`turbo: TurboQuantQuantizationConfig`。这种"枚举 + 单字段包装"的形态让 serde untagged 能按内部结构判别变体，也让 `#[validate(nested)]` 把校验委托给具体配置。

### 四型各自的专属参数

`ScalarQuantizationConfig` 有 `r#type: ScalarType`（当前只有 `Int8`）、`quantile: Option<f32>`（范围 0.5 到 1.0，用于分位截断）与共享驻留字段。`ProductQuantizationConfig` 有 `compression: CompressionRatio`，五档 `X4/X8/X16/X32/X64` 分别对应每向量 1/2/4/8/16 字节的桶大小。`BinaryQuantizationConfig` 有 `encoding: Option<BinaryQuantizationEncoding>`（OneBit/TwoBits/OneAndHalfBits）与 `query_encoding: Option<BinaryQuantizationQueryEncoding>`（Default/Binary/Scalar4Bits/Scalar8Bits），后者允许查询用不同量化以提高精度。`TurboQuantQuantizationConfig` 有 `bits: Option<TurboQuantBitSize>`，五档 `Bits1/Bits1_5/Bits2/Bits4/Bits8`，默认 `Bits4`。

### 共享驻留开关与废弃字段

四型配置都有 `memory: Option<Memory>` 与 `always_ram: Option<bool>`。后者标注 `#[deprecated(since = "1.19.0", note = "Use memory instead")]`，注释给出精确语义：`always_ram=true` 表示强制进 RAM 且不被驻留配置淘汰（即 Pinned），`false` 表示跟随存储（等同未设置）。`legacy_always_ram_placement` 把 `Some(true)` 转成 `Some(Memory::Pinned)`、`Some(false)` 或 `None` 转成 `None`。`memory_placement()` 调 `Memory::resolve(self.memory, legacy_always_ram_placement(self.always_ram))`，即新参数优先、旧参数兜底。

### 缺省与覆盖的两级结构

量化配置在集合里有两级来源。`CollectionConfig.quantization_config` 是集合级缺省，`VectorParams.quantization_config` 是向量级覆盖。`config.rs` 的 `to_base_vector_data` 用一个闭包融合两者：只有当向量级没有显式配置时才采用集合级，注释明确说这是为了避免不同向量混用不同量化方法。段的 `SegmentConfig` 里每个向量名最终保存一份"实际生效"的量化配置——这是 `ConfigMismatchOptimizer` 比对的"现状"端。理解这两级结构很重要：用户可能在集合级改了量化，但某个向量有覆盖，于是那个向量不会跟着变。

### 配置的相等性与哈希

四型配置都派生了 `PartialEq`、`Eq`、`Hash`（Scalar 因为含 `always_ram`/`memory` 手工实现了 `Hash`）。`mismatch_requires_rebuild` 的语义就是 `self != other`，依赖这些派生实现逐字段比较。`QuantizationConfigDiff` 同样派生 `PartialEq`/`Eq`/`Hash`，`oversampling` 之类的浮点参数在别处用 `OrderedFloat` 包装以便哈希。配置相等性是失配检测的基石：只要有一个字段不同——哪怕是 `memory` 从 `None` 变成 `Some(Cold)`——就判为需要重建。`QuantizationConfigDiff` 的 `Disabled` 变体持有一个 `Disabled::Disabled` 单值，用于显式表达"关闭"而非"未设置"，这个区别在 serde 反序列化时至关重要。

### 位宽与压缩比的枚举档位

`CompressionRatio` 五档 `X4/X8/X16/X32/X64` 与 `get_bucket_size` 的 1/2/4/8/16 字节一一对应，`TurboQuantBitSize` 五档与内核 `TQBits` 的关系在前一页已核过。这些枚举是"有限档位"而非连续参数：用户不能写"压缩 5.3 倍"，只能选预设档。这种设计让码长可预先算准（`quantized_vector_size` 按枚举分派），避免任意参数导致的边界情况。档位越少，配置面越可控，代价是精度调节不如连续参数灵活。

### Memory 三档

`Memory` 枚举三档：`Cold`（不预加载，首次请求慢、按使用缓存）、`Cached`（启动时预热到磁盘缓存，内存紧张时可淘汰）、`Pinned`（加载进 RAM 且永不淘汰，要求组件始终放得下）。注释明确推荐 Pinned 用于"频繁查询的小组件，如量化向量或主索引"。`resolve(memory, legacy)` 是简单的 `memory.or(legacy)`；`clamp_to_low_memory` 在加载期应用节点级低内存模式，只降级运行时结果、不改持久化配置。

### 配置失配判据

`mismatch_requires_rebuild` 在四个配置结构上各有一份，语义都是"两配置不同即需要重建"。`QuantizationConfig` 的汇总版本也是 `self != other`。`ConfigMismatchOptimizer` 用它判断段内量化配置与目标是否一致；此外还处理"启用状态变化"：若段内有/无量化与目标有/无不一致，且段已建索引或存在 appendable 变化，也要重建。这个判据刻意保守——宁可多重建，也不让段带着旧量化 served 查询。

<figure class="wiki-viz" data-viz="qdrant-qcfg-rebuild-steps" data-kind="step-machine" data-title="改量化配置后优化器重建段：标记待优化、编新量化副本、原子换段"></figure>

## 怎么实现的

### 第一步：Collection 配置里声明四型之一

用户建集合时在 `VectorParams.quantization_config` 里放一个 `QuantizationConfig`，或在集合级配置里放一份作为所有向量的缺省。`CollectionConfig` 持有 `quantization_config: Option<QuantizationConfig>`，改它要重建优化器。段配置里每个向量名也各自保存实际生效的 `quantization_config`——这是"段内现状"，与目标配置比对后决定要不要重建。`config.rs` 的 `to_base_vector_data` 用闭包把集合级量化与向量级量化融合：只有向量级没显式配置时才用集合级，避免混用不同量化方法。

### 第二步：驻留开关的解析

`QuantizationConfig::memory_placement()` 按变体分派到各配置的 `memory_placement()`，后者用 `Memory::resolve` 把新 `memory` 与旧 `always_ram` 归一。`QuantizedVectors::memory_placement(requested, cold_vector_storage)` 再做一次解析：`follow_storage` 取决于原向量存储是否冷（冷则 Cold，否则 Pinned），`requested.unwrap_or(follow_storage).clamp_to_low_memory()`。这意味着没显式设置时量化码跟随原向量驻留——原向量在盘上，码也冷；原向量在内存，码 Pinned。四型配置共享这条解析路径。

### 三档驻留的实际行为差异

Cold 档不预加载数据，首次请求要从盘上读，之后按使用缓存——适合超大库或冷数据。Cached 档在启动时把数据预热进磁盘缓存，首次请求快，但内存紧张时页可被淘汰。Pinned 档把数据读进 RAM 且永不淘汰，要求组件始终放得下，注释明确推荐给"频繁查询的小组件，如量化向量或主索引"。对量化码来说，体量通常远小于原始向量，Pinned 往往是划算的：一次常驻换来每次搜索免于读盘。`clamp_to_low_memory` 会在加载期应用节点级低内存模式——NoResident 把 Pinned 降级到盘上变体，NoPopulate 进一步跳过缓存预热，把所有档降为 Cold；这个降级只作用于运行时结果，不写回持久化配置。

### 第三步：storage_kind 把配置映射成后端

`QuantizedVectorsConfig::storage_kind(cold_vector_storage)` 是"量化方法 × 后端"的唯一决策点。它先看 `storage_type`（Immutable/Mutable）与 `is_ram`，再匹配四型：Scalar 在 Mutable 时报错，否则 Ram/Mmap 二选一；Product 同理；Binary 有 Ram/Mmap/Chunked 三档；Turbo 也有三档。结果是一个 `QuantizedStorageKind` 枚举变体。`demote_ram_to_mmap` 让加载期把 Ram 降为 Mmap——immutable 布局下两者盘上格式相同，只是 bring-into-memory 方式不同，降级无需重建。

### 第四步：变更经 QuantizationConfigDiff 增量下发

`QuantizationConfigDiff` 在 `config_diff.rs` 里定义，五个变体对应四型加 `Disabled`。`update_quantization_config_from_diff` 拿到 diff 后，对四个量化变体分别 `replace` 成新的 `QuantizationConfig::*`；`Disabled` 把 `config.quantization_config` 设为 `None`。配置写盘后注释要求调 `recreate_optimizers_background`——因为优化器在构造时快照了配置，不重建就看不到新目标。这就是"改了开关但段没变"的原因：目标变了，执行者还是旧的。

### 第五步：ConfigMismatchOptimizer 检测失配

`ConfigMismatchOptimizer::has_config_mismatch` 遍历 `segment_config.vector_data`。对每个向量名：先看索引（Plain 跳过，Hnsw 用 `mismatch_requires_rebuild` 比对目标 hnsw），再看原始向量内存驻留（required_memory 与段内 memory 的 `is_cold()` 是否一致），最后看量化：段内 `quantization_config` 与目标 `quantization_config` 都存在时用 `mismatch_requires_rebuild` 比对；否则走 `unwrap_or_else` 分支，处理"启用状态变化"——若段有量化而目标无、或反之，且段已建索引或出现 appendable 变化，也判为失配。注释说明"未索引段只应用 appendable 量化，所以检查任一配置是否 appendable 以避免无限循环"。

### 第六步：失配段被选中优化

`ConfigMismatchOptimizer` 实现 `SegmentOptimizer`，`has_config_mismatch` 返回 true 的段进入优化队列。优化器复用通用的 `SegmentOptimizer` 流程：为选中段建一个临时目录，用目标配置重建段——原始向量重排、按新量化配置编出新的量化副本、建 HNSW 图（若配置要求）。新段完成后原子替换旧段，代理段在优化期承接写入。用户看到的"改配置慢一拍"就是这段时间：从写盘到优化器检测再到新段就绪。

### 第七步：新段按目标配置编码

建段时 `QuantizedVectors::create` 匹配目标 `QuantizationConfig` 四型，分别调 `create_scalar`/`create_pq`/`create_binary`/`create_turbo`。每型用自己的参数：Scalar 用 `quantile` 做分位截断，Product 用 `compression` 换算桶大小，Binary 用 `encoding`/`query_encoding`，Turbo 用 `bits` 并决定 TQ 模式。构建完把 `QuantizedVectorsConfig` 写进 `quantized.config.json`，与码一起落盘。旧段的量化文件随段一起被回收，不会留下孤儿码文件。

### 第八步：加载时按新配置装配

段加载时 `QuantizedVectors::load` 读 `quantized.config.json`，`load_impl` 调 `storage_kind` 选后端。若用户把 `memory` 从 Pinned 改成 Cold，`is_ram(cold_vector_storage)` 变为 false，`storage_kind` 选 Mmap 而非 Ram，`load_single` 用 `mmap()` 闭包打开码文件而非 `ram()`。因为两种后端盘上格式一致，这个切换在同一次段加载里完成——但仍是"重新加载段"而非运行时热切换，进一步优化也要重建。

### 第九步：Disabled 关闭量化的路径

`QuantizationConfigDiff::Disabled` 把集合配置设为 `None`。`ConfigMismatchOptimizer` 检测到"段有量化、目标无量化"，若段已建索引则判为失配，触发重建。新段不再持有 `QuantizedVectors`（`Option` 为 `None`），搜索路径的 `is_quantized_search` 返回 false，全部走原始向量。注意关闭量化同样要等优化器重建——不是一个即时开关。

### 第十步：配置失配与 HNSW 失配的独立性

`has_config_mismatch` 把 HNSW 配置失配、内存驻留失配、量化配置失配放在同一个遍历里，任一命中就选中该段重建。这意味着改量化配置常与改 HNSW 参数一起生效——一次优化把段整体按新配置重建。对用户来说这是好事：避免多次重建叠加开销；对调试来说要记住"改量化触发的重建也可能同时改了图参数"，不能把延迟变化全归因于量化。

### 第十一步：驻留开关与码长的分工

`memory`/`always_ram` 只决定"码怎么放内存"，不影响"码多长"。码长由 `quantized_vector_size` 按量化配置算：Scalar 按维度每维一字节，Product 按 `compression` 得桶大小，Binary 按维度与编码打包，Turbo 按位宽。驻留档位改变的是加载后端（Ram/Mmap/Chunked）与是否预热页缓存，不改变盘上每条记录的字节数。这个分工让 `demote_ram_to_mmap` 能在加载期自由切换档位而不碰码布局。

## 一次操作里数据怎么变

一次"把标量量化的 `memory` 从跟随存储改成 Pinned"的操作：

| 步 | 动作 | 数据状态 | 结果 |
|---|---|---|---|
| 0 | 提交 diff | `QuantizationConfigDiff::Scalar` 带新 `memory=Pinned` | 配置待写 |
| 1 | 写盘 | `update_quantization_config_from_diff` 替换集合配置并保存 | 目标已变 |
| 2 | 重建优化器 | `recreate_optimizers_background` | 优化器见新目标 |
| 3 | 检测 | `has_config_mismatch` 比对段内与目标驻留 | 段被选中 |
| 4 | 重建 | 临时目录按新配置建段、编量化副本 | 新段就绪 |
| 5 | 换段 | 原子替换旧段，代理段承接期写入 | 生效 |
| 6 | 加载 | `storage_kind` 因 Pinned 选 Ram 后端 | 码常驻 RAM |

第 1 步只改磁盘上的配置，不动任何段；第 3 步才把段挑出来；第 5 步用户才看到效果。第 6 步的 Ram 后端让后续搜索免于读盘——但内存里多驻留一份码，这正是驻留开关的取舍。

### 换成切换量化类型的操作

若不是改驻留而是"把 Scalar 换成 Binary"，前四步完全相同——diff 写成 `QuantizationConfigDiff::Binary`，`update_quantization_config_from_diff` 把集合配置整体替换为 `QuantizationConfig::Binary`，优化器检测到段内 Scalar 与目标 Binary 的 `mismatch_requires_rebuild` 为真。第 4 步重建时，`QuantizedVectors::create` 的分派从 `create_scalar` 切到 `create_binary`，码长由 `quantized_vector_size` 按 Binary 的编码与维度重算——原来每维一字节的码变成按位打包的字节串。第 6 步加载时 `storage_kind` 可能因为 Binary 支持 appendable 而选 `BinaryChunkedMmap`，码文件布局都变了。这是比改驻留更重的变更：不只是换后端，而是整套编码与文件布局重写。

### 关闭量化后的查询路径

`Disabled` 让集合配置为 `None`，重建后的段 `quantized_vectors` 槽为 `None`。查询侧 `is_quantized_search` 第一条件 `quantized_storage.is_some()` 就失败，`get_oversampled_top` 返回原 `top`，`postprocess_search_result` 的 `rescore` 因 `quantization_enabled=false` 而跳过。整条量化路径被干净地旁路，用户看到精确的原始向量搜索结果。这也解释了为什么"关闭量化"必须重建段而非简单置个标志——段的量化文件要一并回收，`Option` 要真正变成 `None`，查询判定才有可靠的依据。

### 从配置到生效的时间线小结

把三步操作放在一起看：无论改驻留、换类型还是关闭，链路都是"写盘 → 重建优化器 → 检测失配 → 后台重建段 → 原子换段"。写盘是毫秒级的，重建可能是分钟级的（取决于库大小与向量维度）。这段时间里集合照常服务查询，只是用着旧段的旧量化。理解这条时间线，才能正确解释"改完参数延迟没变"或"改完立刻查结果一样"的现象——不是参数没生效，是段还没换完。等优化器完成、新段上线，配置才真正体现在检索行为上。

<figure class="wiki-viz" data-viz="qdrant-qcfg-ram-state-diff" data-kind="state-diff" data-title="开启 always_ram/Pinned 前后码常驻内存差异：搜索免读盘但内存被码占用"></figure>

## 关键取舍

**untagged 四型 vs 统一参数。** 四型各有专属字段，表达力强但配置面更宽；untagged 枚举让 JSON 按结构判别，用户不用写类型标签。代价是配置错误只能在各型的 `validate` 里发现。

**新 memory vs 旧 always_ram。** 前者三档更精细，后者只有"强制 RAM"一档。新参数优先、旧参数兜底，兼容老集合；两者冲突时静默取新值（`Memory::resolve`），只有优化器路径的 `resolve_or_warn` 会打警告。

**配置立即写盘 vs 段延迟重建。** 写盘快、可回滚；重建慢但保证段自洽。用户必须理解"配置已改、段未换"的中间态，否则误判开关失效。

**mismatch 即重建 vs 原地改。** qdrant 选择重建整段而非原地重编码，换来段内布局始终一致、优化路径统一；代价是改配置要付出一次完整建段成本。

**Pinned vs Cold vs Cached。** Pinned 最快但占内存，Cold 最省内存但首次请求读盘，Cached 预热页缓存可被淘汰。量化码通常体量小，注释推荐 Pinned；超大库或内存紧张时选 Cold。

## 边界与常见误解

- **以为改配置立即生效。** 不会。只写盘，要等 `ConfigMismatchOptimizer` 重建段；`recreate_optimizers_background` 之前优化器还用旧配置。
- **以为四型是同一维度的四档。** 不是。Scalar/Product/Binary/Turbo 是四种独立机制，参数不同、码宽不同。
- **以为 `always_ram=false` 表示强制留盘。** 不是。`legacy_always_ram_placement` 把 false 映射到 `None`，即跟随原向量驻留。
- **以为 `memory` 与 `always_ram` 冲突会报错。** 不会。`Memory::resolve` 静默取新值；只有优化器的 `resolve_or_warn` 打警告。
- **以为 `Disabled` 是立即关闭量化。** 不是。它把集合配置设为 `None`，段仍要经优化器重建才移除量化副本。
- **以为改驻留档要重新编码码。** 不用。`demote_ram_to_mmap` 说明 Ram/Mmap 盘上格式一致，档位切换只换加载后端。
- **以为 Scalar/Product 能追加写。** 不能。`supports_appendable()` 只对 Binary/Turbo 为 true，其余在 Mutable 分支报错。
- **以为集合级量化与向量级量化混用没问题。** 会避免。`to_base_vector_data` 只在向量级未配置时才用集合级，防止不同量化方法混在一段。
- **以为改量化只影响量化。** 不。改量化会触发整段重建，可能同时应用新的 HNSW 与内存配置，延迟变化未必全来自量化。
- **以为位宽五档都在配置里。** Turbo 的集合侧是五档（1/1.5/2/4/8），不含内核的 16 位——那是 TQ-as-datatype 内部路径。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/types.rs` | `QuantizationConfig` / 四型配置结构 | untagged 四型声明与专属参数 |
| `lib/segment/src/types.rs` | `Memory` / `memory_placement` | 三档驻留与新旧开关解析 |
| `lib/collection/src/operations/config_diff.rs` | `QuantizationConfigDiff` / `Disabled` | 增量配置变更与关闭量化 |
| `lib/collection/src/collection/collection_ops.rs` | `update_quantization_config_from_diff` | 写回集合配置并要求重建优化器 |
| `lib/shard/src/optimizers/config_mismatch_optimizer.rs` | `ConfigMismatchOptimizer` / `has_config_mismatch` | 失配检测与选中段重建 |
| `lib/segment/src/vector_storage/quantized/quantized_vectors/config.rs` | `QuantizedStorageKind` / `storage_kind` | 配置到后端的唯一映射 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`types.rs`、`config_diff.rs`、`config_mismatch_optimizer.rs` 的直接出处。
- [Qdrant 量化配置文档](https://qdrant.tech/documentation/guides/quantization/)：四型量化的用户侧配置示例与 `always_ram` 说明。

## 与主核 / AI 的关系

主核（`engine/db/`）若要设计"可声明、可变更、延迟落地"的量化配置面，这一页提供五条可迁移的经验。

1. **用 untagged 枚举表达互斥配置。** 四型各有专属字段、按结构判别，比"一个大一统结构加一堆 Option"更不容易出现非法组合。给 agent 写配置时，让类型系统替你挡掉无效搭配。
2. **新旧参数要有明确的归一规则。** `memory` 优先、`always_ram` 兜底，且语义明确写进注释。给 agent 设计配置迁移时，把"旧值映射到哪档"写死，别让调用方猜。
3. **配置写盘与生效解耦，并显式暴露中间态。** 配置先落盘、优化器后落地，注释要求重建优化器。给 agent 写"改配置"流程时，明确区分"目标已变"与"执行者已更新"，否则会出现改了没生效的错觉。
4. **失配检测集中在一处。** `has_config_mismatch` 把 HNSW、驻留、量化三类失配在一个遍历里比对。给 agent 写配置校验时，把"要不要重建"的判断收敛到一个函数，避免各模块各自判。
5. **驻留档与编码布局解耦。** Ram/Mmap 共用盘上格式，档位切换免重建。给 agent 设计存储时，把"数据怎么编"与"数据怎么放内存"分成两个正交维度——前者决定语义，后者只决定性能。

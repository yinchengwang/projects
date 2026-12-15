---
project: qdrant
feature: quantized-vectors-mount
title: 量化挂载 QuantizedVectors：随段共存的量化副本
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/segment/mod.rs
    symbols: [Segment, VectorData, vector_data, quantized_vectors]
  - path: lib/segment/src/vector_storage/quantized/quantized_vectors.rs
    symbols: [QuantizedVectors, raw_scorer, builds_from_codes, memory_placement, quantized_vector_size, get_bucket_size]
  - path: lib/segment/src/vector_storage/quantized/quantized_vectors/config.rs
    symbols: [QuantizedVectorsConfig, QuantizedStorageKind, QUANTIZED_DATA_PATH, QUANTIZED_META_PATH, QUANTIZED_CONFIG_PATH, storage_kind]
  - path: lib/segment/src/vector_storage/quantized/quantized_vectors/create.rs
    symbols: [create, quantize_dense, calibration_mask, QuantizedVectorsStorageType]
  - path: lib/segment/src/vector_storage/quantized/quantized_vectors/load.rs
    symbols: [load, load_impl, load_single, load_multi]
  - path: lib/segment/src/index/vector_index_search_common.rs
    symbols: [is_quantized_search, get_oversampled_top, postprocess_search_result]
---

# 量化挂载 QuantizedVectors：随段共存的量化副本

## 先讲个场景

你有一个千万级、768 维的向量集合，原始 f32 向量裸存就要 30 GB。给集合开启标量量化之后，优化器在后台把段重建一遍：新的段里除了原来的原始向量文件，多出一组量化码文件。这两套存储同时活在同一个段里，共享同一套内部行号——第 42 行的原始向量和第 42 行的量化码说的是同一个点。搜索时，系统按查询参数决定：要么走量化码快速粗筛，要么走原始向量精确算距；走量化时还能先多捞一批候选，再用原始向量按行号回取、精确重打分截取 TopK。

这里第一个要看清的事实是：**量化副本不是替换原始向量，而是与它并存**。`Segment` 结构里每个向量名对应一个 `VectorData`，它同时持有 `vector_index`、`vector_storage` 与 `quantized_vectors` 三个槽位。`quantized_vectors` 的类型是 `Arc<AtomicRefCell<Option<QuantizedVectors>>>`——注意那个 `Option`：段可以没有量化副本，这份选项就是"是否挂载"的开关。建量化段不是把原向量改小，而是给同一个段再挂一份按行号对齐的紧凑副本。

第二个容易踩坑的地方是文件布局。量化码并不塞进原向量文件，而是单独落成 `quantized.data`（码本体）与 `quantized.meta.json`（码本/元数据）两份文件，配置又单独写进 `quantized.config.json`。打开一个量化段要先后加载哪几份、按什么步长读码，全由配置里的 `QuantizedVectorsConfig` 说了算。这一页从 `VectorData` 的三件套关系出发，一路拆到文件并列布局、创建与加载分派、打分器切换，以及"量化搜索什么时候真的生效"的判定。

<figure class="wiki-viz" data-viz="qdrant-quant-mount-coexist-graph" data-kind="graph-relate" data-title="原始存储与量化副本同段并存：VectorData 三件套共享行号"></figure>

## 一句话职责

`QuantizedVectors` 是挂在 `VectorData` 里的量化副本：它与原始向量存储共享内部行号，把码本体、码本元数据与配置分文件落盘，按 `storage_kind` 选 RAM/mmap/chunked 后端，按 `raw_scorer` 把查询分派到量化打分器，从而在"原始精确"与"量化近似"两条打分路径之间切换。

## 机制是什么

### 它解决什么

**第一，让一份点数据同时具备两种精度档。** 原始向量存储保住精确性，量化副本提供紧凑、快速的近似打分。两者按行号严格对齐：给定 `PointOffsetType`，既能从 `vector_storage` 取到原始向量，也能从 `QuantizedVectors` 取到同一行的码。这种对齐是重打分能"按行号回取原向量"的前提——没有它，粗筛出的候选无法还原成精确分。

**第二，把"量化是否启用"变成一处判定。** `is_quantized_search` 用三个条件相与：量化存储存在、查询没设 `quantization.ignore`、查询没设 `exact`。三个条件任一不满足就退回原始打分。调用方（HNSW 图搜索、Plain 精确扫描）只需问这一个函数，不必各自记一套规则。

**第三，把码长与后端选择集中成单一事实源。** `quantized_vector_size` 是每条量化向量在盘上字节数的唯一来源，create、load、只读打开三条路径都调它，保证三方对记录步长不会分歧。`storage_kind` 则是"量化方法 × 后端"的唯一决策点，把四型量化与 RAM/mmap/chunked 的组合收敛成十个枚举变体，让加载器只需做一次扁平匹配。

### 它不解决什么

- **不是替换原向量。** 量化副本与原向量共存，`Option` 为 `None` 时段照常用原始向量工作。
- **不负责编码算法本身。** 标量分档、PQ 码本训练、二值符号位、TQ 旋转都在 `lib/quantization` 里；这一层只负责挂载、落盘与分派。
- **不改变点的可见性。** 删除点仍由 id_tracker 与删除位图判定；量化副本只压缩向量，不承载 payload 或版本。
- **不保证每种量化都可追加。** Scalar 与 Product 量化明确拒绝 `Mutable` 后端，只有 Binary 与 TurboQuant 支持 appendable 存储。
- **不替查询做重打分。** 是否重打分由 `postprocess_search_result` 依据 `rescore` 参数决定，量化挂载本身只提供打分器。

### 上下游是谁

- **上游**：`Segment` 的 `vector_data` 哈希映射 holding 住每个向量名的 `VectorData`；`VectorIndexOpenArgs` 把 `quantized_vectors` 传给 Plain/HNSW 索引构造器。
- **下游**：`QuantizedQueryScorer` 用编码后的查询在码上打分；`postprocess_search_result` 在重打分阶段按行号回取原向量。
- **邻居**：`builds_from_codes` 判断建图时能否只用码打分（PQ 的查询要从原向量编码，答案不同）；`MemoryReporter` 把码文件与常驻内存分别计入内存账。

<figure class="wiki-viz" data-viz="qdrant-quant-mount-files-layout" data-kind="struct-layout" data-title="量化码文件与码本配置文件并列：quantized.data、meta、config 各司其职"></figure>

## 数据结构长什么样

### VectorData：三件套共享一行号

`Segment` 用 `vector_data: HashMap<VectorNameBuf, VectorData>` 按向量名分槽。每个 `VectorData` 含三个 `Arc<AtomicRefCell<...>>` 字段：`vector_index`（索引）、`vector_storage`（原始向量）、`quantized_vectors`（量化副本，类型为 `Option<QuantizedVectors>`）。三者由同一个 `PointOffsetType` 行号索引：索引里的图链接、原始向量文件的第 N 行、量化码文件的第 N 条记录，指向的是同一个点。这就是"一份点挂两套存储"的完整含义。`Segment` 的 `Drop` 实现会依次清掉这三份结构的缓存，量化副本的 `clear_cache` 与原始存储并列调用。

### QuantizedVectors：五字段的持有者

`QuantizedVectors` 结构体有五个字段：`storage_impl: QuantizedVectorStorage`（实际码存储枚举）、`config: QuantizedVectorsConfig`、`path: PathBuf`（段目录）、`distance: Distance`、`datatype: VectorStorageDatatype`。`distance` 与 `datatype` 从原始向量存储拷贝而来——量化存储本身不保存这些信息，打分时要把它们传给打分器。`builds_from_codes` 通过尝试构造内部打分器来判断能否只用码建图：能构造返回 `true`，返回 `InternalScorerUnsupported` 则说明该量化方法（PQ）的查询必须从原向量编码。

### 文件组：码、码本、配置三份分离

`config.rs` 里一组常量定义了量化文件路径：`QUANTIZED_CONFIG_PATH = "quantized.config.json"`（整份配置）、`QUANTIZED_DATA_PATH = "quantized.data"`（不可变码本体）、`QUANTIZED_APPENDABLE_DATA_PATH = "quantized_data"`（可追加码）、`QUANTIZED_META_PATH = "quantized.meta.json"`（码本与元数据）、`QUANTIZED_OFFSETS_PATH` 与 `QUANTIZED_APPENDABLE_OFFSETS_PATH`（多向量偏移表）。`get_data_path` 与 `get_offsets_path` 按 `storage_type` 在 immutable/mutable 两套名字间选一。`QuantizedVectorsConfig` 序列化进 config 文件，字段含 `quantization_config`、`vector_parameters` 与 `storage_type`（immutable 时序列化跳过）。码与码本分文件存放，意味着打开量化段要先读 config 定尺寸与后端，再按 `get_data_path` 打开码文件、按 `get_meta_path` 读码本。

### QuantizedStorageKind：十种后端组合

`storage_kind` 根据 `storage_type`（Immutable/Mutable）与 `is_ram` 把四型量化映射到十个变体：`ScalarRam`/`ScalarMmap`、`PqRam`/`PqMmap`、`BinaryRam`/`BinaryMmap`/`BinaryChunked`、`TqRam`/`TqMmap`/`TqChunked`。Scalar 与 Product 在 `Mutable` 时直接返回 service error，只有 Binary/TurboQuant 有 chunked 变体。`demote_ram_to_mmap` 提供"加载期把 pinned 降为 mmap"的能力：immutable 布局下 RAM 与 mmap 的盘上格式相同，只是 bring-into-memory 方式不同，所以降级无需重建；chunked 布局格式不同，保持原样。

### 码长：一个函数管住 create/load/open

`quantized_vector_size` 按量化配置分派：Scalar 调 `encoded_vectors_u8::get_quantized_vector_size`；Product 先用 `get_bucket_size` 把压缩比 X4/X8/X16/X32/X64 换成 1/2/4/8/16 字节；Binary 按 `is_multi` 选 `u8` 或 `u128` 字长；Turbo 用 `convert_tq_bits` 与 `tq_mode` 算尺寸。注释明确它是 create、load、read-only-open 三方共用的单一事实源。加载时 `load_single` 先算 `size = config.quantized_vector_size(false)`，再把这个步长交给 `QuantizedRamStorage::from_file` / `QuantizedStorage::from_file` / `QuantizedChunkedStorage::new`。

### 只读视图与内存账

量化副本有可变与只读两条平行路径：`read_only.rs` 导出 `ReadOnlyQuantizedVectors<S>`，把存储与泛型后端绑在一起，供优化后的只读段使用；可追加段则用 `QuantizedVectors`。两条路径共享同一份盘上格式，只是包装类型不同，读路径通过 `QuantizedVectorsRead` 这个 trait 统一取打分器。`MemoryReporter` 的实现把 `files()` 列出的码文件按 `FileStorageIntent::OnDisk` 记账，若 `heap_size_bytes()` 大于零再额外记一份常驻堆内存——这让用户能分别看到"码文件占多少盘"与"常驻内存吃多少"。对 Pinned 档，码被读进堆，堆字节数反映常驻量；对 mmap/Cold 档，`heap_size_bytes()` 为零，账上只留文件尺寸。

### 元数据为何单独一份文件

`quantized.meta.json` 存的是"解释码所必需的参数"：标定阶段算出的上下界、分位区间或码本、TQ 的旋转与校正量等。把这些放进独立 JSON 而非塞进码文件头部，有两个好处。一是码本体保持纯粹的定长记录，加载时按 `quantized_vector_size` 直接切分，热路径无需逐条解析头信息；二是元数据可以原子替换，配置与码本一起作为"这段量化是怎么编的"的单一事实源被校验。加载时 `EncodedVectors*::load` 先读 meta，再用它构造编码器；若 meta 里的维度或位宽与 config 里的 `vector_parameters` 对不上，整段加载失败，而不是返回半装配的量化副本。

### 配置里的距离与反转标志

`QuantizedVectorsConfig` 里保存的 `vector_parameters` 已经把 qdrant 的 `Distance` 翻译成量化库的 `DistanceType`，并带上 `invert` 标志（Euclid 与 Manhattan 为真）。这意味着打分器拿到的分要按 `invert` 决定排序方向：距离类越小越好，相似度类越大越好。这个翻译只发生在建段时一次，之后加载直接复用 config 里的结果——避免每次加载都重新解释距离语义，也保证建段与查询用的是同一套解释。

## 怎么实现的

### 第一步：Segment 装配时按向量名挂载量化副本

`create_segment` 在装配段时调用 `QuantizedVectors::load`，把返回的 `Option<QuantizedVectors>` 放进 `Arc<AtomicRefCell<Option<QuantizedVectors>>>`。`open_vector_index` 通过 `VectorIndexOpenArgs` 把这个 Arc 传给 `PlainVectorIndex::new` 或 `HNSWIndex::open`。也就是说，量化副本不是索引的一部分，而是与索引并列、由索引按需取用的一个存储槽。索引拿到的始终是同一个 Arc，因此段内多个读路径看到的是同一份量化状态。

### 第二步：create 按向量存储枚举分派到四条构建路径

`QuantizedVectors::create` 对 `VectorStorageEnum` 做一个大匹配：各种 `Dense*`（volatile、memmap、graph-inline、appendable、Turbo 变体）走 `create_impl` 或 `create_turbo_impl`，各种 `MultiDense*` 走 `create_multi_impl` 或 `create_turbo_multi_impl`，`Sparse*` 直接返回 `WrongSparse`。`create_impl` 取 `vector_dim`、`total_vector_count`、`distance`、`datatype`，把每个原始向量先经 `PrimitiveVectorElement::quantization_preprocess` 预处理，再交给 `quantize_dense`。

### 第三步：calibration_mask 把删除点排除在训练之外

`calibration_mask` 为每个向量产出一个布尔标记：`!vector_storage.is_deleted_vector(point)`。注释点出关键原因——已删除点仍占一个存储槽，槽里填的是 `default_vector` 占位向量，对 Cosine 甚至不是单位长度；若把它算进分位统计或码本训练，会污染量化参数。稠密向量每点一个标记，多向量每点 `inner_count(point)` 个标记。这个掩码随向量迭代器一起传给 `create_*`，训练阶段只用 `keep == true` 的向量。

### 第四步：quantize_dense 按四型量化分叉

`quantize_dense` 先用 `construct_vector_parameters` 构造 `quantization::VectorParameters`：把 qdrant 的 `Distance` 映射成量化库的 `DistanceType`（Cosine 对 Scalar/PQ/Binary 因兼容用 Dot、只有 Turbo 用 Cosine；Euclid 用 L2；Dot 用 Dot；Manhattan 用 L1），并按距离设 `invert`。然后匹配 `QuantizationConfig` 的四个变体，分别调用 `create_scalar`、`create_pq`、`create_binary`、`create_turbo`。 turbo 路径还多传 `tq_rotation` 与 `input_already_rotated`——由 `turbo_target_rotation` 根据源是否已旋转决定。构建完把 `QuantizedVectorsConfig` 用 `atomic_save_json` 写进 `quantized.config.json`，保证配置与码一起落盘、不出现半截状态。

### 第五步：load 优先读配置，缺省时按特性开关自动建空容器

`QuantizedVectors::load` 先看 `quantized.config.json` 是否存在：存在就 `read_json` 读配置并走 `load_impl`。不存在时看特性开关 `appendable_quantization`——关掉直接返回 `None`；打开则检查 `quantization_config.supports_appendable()`，只有支持追加的方法才用 `max_threads = 1` 自动建一个空的 `Mutable` 容器（新段 `count == 0`，预扫描短路，线程预算无关紧要）。带真实数据的重量化不走这里，而是走 `SegmentBuilder::build`。

### 第六步：load_impl 装配存储并算冷/热落位

`load_impl` 先问原向量存储 `is_cold()`，再按是否多向量分派到 `load_multi` 或 `load_single`，两者都用 `config.storage_kind(cold_vector_storage)` 做一次扁平匹配，构造出 `QuantizedVectorStorage` 的某个变体。单向量路径里 `ram`/`mmap`/`chunked` 三个闭包分别构造三种后端，再交给 `EncodedVectorsU8/PQ/Bin/TQ::load` 读 meta 文件。装配完，如果 `memory_placement` 结果是 `Memory::Cached`，调 `populate()` 预热页缓存——代码注释说明 cached 档仍保持 mmap 后端，只是加载时把页预热。

### 第七步：memory_placement 解析 RAM 开关

`memory_placement(requested, cold_vector_storage)` 先算 `follow_storage`：原存储冷则 `Cold`，否则 `Pinned`；然后 `requested.unwrap_or(follow_storage).clamp_to_low_memory()`。`requested` 来自新的 `memory` 参数（已对废弃的 `always_ram` 做过解析），未设置时跟随原向量存储。节点级低内存模式会把结果降级。注释强调各落位档的盘上字节布局完全相同，所以日后翻回另一档无需重建。`is_ram` 就是判断结果为 `Memory::Pinned`。

### 第八步：打分器按开关在原始与量化之间切换

`raw_scorer` 调 `build_quantized_raw_scorer`，把 `storage_impl`、量化配置、`distance`、`datatype`、查询一起交给分派层。`QuantizedQueryScorer::new` 先把查询经 `Metric::preprocess` 与 `quantization_preprocess` 预处理，再 `encode_query` 成码域查询；打分时 `score_stored_batch` 用 `hw.vector_io_read` 记一笔冷存储读盘量，再扫码累加近似分。原始路径则由 `FilteredScorer::new` 构造 `MetricQueryScorer` 算浮点距。两条路径的接口都是 `RawScorer`，调用方无感。

### 第九步：搜索判定与过采样截断

`is_quantized_search` 的三条件相与决定走哪条路；`get_oversampled_top` 在量化启用且 `oversampling > 1.0` 时把候选数放大成 `oversampling * top`，否则返回原 `top`。`postprocess_search_result` 在 `rescore` 为真时构造一个**不含量化存储**的 `FilteredScorer`（第三参数传 `None::<&Q>`），用原始向量对候选重打分、排序、反转，最后 `truncate(top)`。传 `None` 正是"重打分必须回取原向量"的代码表达——量化打分器在这一步被刻意排除。

### 第十步：可变与不可变的写入边界

`upsert_vector` 只对 `BinaryRam`/`BinaryChunkedMmap`/`TQRam`/`TQChunkedMmap` 及其多向量变体开放，其余分支返回 "Quantized vector storage is immutable and does not support upsert" 的 service error。`flusher` 同样只为这些可变变体返回真实刷盘闭包，不可变存储由 builder 在返回前刷好。`files()`/`immutable_files()` 把 `quantized.config.json` 一并纳入清单，保证快照不漏量化副本。

## 一次操作里数据怎么变

拿一个已建好量化的段（原始 f32 + 标量量化码共存）走一次带重打分的搜索：

| 步 | 动作 | 数据状态 | 结果 |
|---|---|---|---|
| 0 | 段加载 | 读 `quantized.config.json` 得尺寸与 `storage_kind` | 配置就位 |
| 1 | 开码文件 | 按 `get_data_path` 打开 `quantized.data`，读 `quantized.meta.json` | 量化存储装配 |
| 2 | 查询预处理 | `Metric::preprocess` + `quantization_preprocess` | 预处理查询 |
| 3 | 判定 | `is_quantized_search`：有副本、非 ignore、非 exact | 走量化路径 |
| 4 | 过采样 | `get_oversampled_top` 把 K 放大为 `oversampling × K` | 候选池变大 |
| 5 | 粗筛 | `raw_scorer` 在码上累加近似分 | 多候选粗排 |
| 6 | 重打分 | `postprocess_search_result` 传 `None` 给量化器，按行号取原向量精算 | 精确分 |
| 7 | 截断 | 排序反转后 `truncate(K)` | 最终 TopK |

第 1 步的 `size` 来自 `quantized_vector_size`，与建段时同一函数，所以加载步长与写入步长天然一致。第 6 步的 `None::<&Q>` 是整个链路的枢纽：粗筛用量化副本，精排刻意不用——这正是"两种存储同段共存"带来的自由。若关闭 `rescore`，第 6 步跳过，直接把粗排结果截断，速度更快但精度更粗。

### 一次写入在可变量化副本上怎么变

对支持追加的 Binary/TQ 段，一次 Upsert 会同时更新原始向量与量化码两份数据。原始向量先写进 mmap 可追加文件；随后 `PlainVectorIndex::on_vector_add`（或只读视图里的对应路径）拿到 `quantized_vectors` 的可变借用，调 `upsert_vector(id, vector)`。该方法按稠密还是多向量分派到 `upsert_vector_dense` / `upsert_vector_multi`，再落到 `EncodedVectorsWrite::upsert_vector`——用同一个行号 `id` 把新码写进码文件的对应位置。两份存储因共享行号而天然同步：下次搜索按这个行号取原始向量或取码，拿到的都是这次写入的新值。对不可变的 Scalar/PQ 段，`upsert_vector` 直接报错，写入只能由优化器重建一个新段来完成——这正是"改配置慢一拍生效"在底层的原因。

### 段目录里两套文件的并列

从磁盘看，一个已挂载量化的段目录里，原始向量文件（如 `vector.storage`）与量化文件（`quantized.data`、`quantized.meta.json`、`quantized.config.json`）并列存在，谁也不覆盖谁。快照清单通过 `files()` 把量化三件套与原始文件一起收进去，恢复时按同一份 config 重建量化副本。若哪份文件丢失或校验不过，段加载整体失败——qdrant 宁可拒绝打开一个不完整的段，也不返回"原始在、量化缺"的半可用状态，这与它在段加载期校验维度版本的纪律一致。

<figure class="wiki-viz" data-viz="qdrant-quant-mount-info-state" data-kind="state-diff" data-title="未量化段与已量化段同点可取信息：粗排快但误差大，需回取原向量"></figure>

## 关键取舍

**共存 vs 替换。** 量化副本挂在 `VectorData` 的独立槽位而非改写原向量，换来"粗筛用码、精排用原向量"的双档能力，代价是段内多一组文件与内存占用。对只想要近似结果的用户，`ignore`/`rescore=false` 可以完全绕开原向量。

**码与码本分文件 vs 内联。** `quantized.data` 与 `quantized.meta.json` 分离，让码本体保持定长记录、元数据单独校验；代价是打开段要读多份文件，且必须靠 config 把两者绑在一起。

**Pinned vs Cold vs Cached。** `memory_placement` 让码常驻内存（快、吃内存）或留在盘上（省内存、按页读），盘上格式统一使切换免重建；`Cached` 则保持 mmap 但加载时预热页缓存，是两者之间的折中。

**Mutable vs Immutable。** 只有 Binary/TQ 支持追加码，支持在线写入；Scalar/PQ 必须一次建好后不可变，换数据要走优化器重建段。这个限制直接反映在 `storage_kind` 的错误分支里。

**默认重打分因型而异。** `default_rescoring` 对 Binary 与 TQ 的 1/1.5/2 位返回 `true`（码太粗，必须精排），对 Scalar/PQ/TQ 的 4/8 位返回 `false`（码已够准，默认只在用户要求时重排）。这是按量化误差特性设的默认值，不是一刀切。

## 边界与常见误解

- **以为量化会删掉原向量。** 不会。两套存储同段共存，`Option<QuantizedVectors>` 为 `None` 时段就是纯原始存储。
- **以为重打分用的是量化打分器。** 错。`postprocess_search_result` 刻意传 `None::<&Q>`，重打分走原始 `FilteredScorer`。
- **以为所有量化都能追加写。** 不能。Scalar/PQ 在 `storage_kind` 的 `Mutable` 分支直接报错。
- **以为 `exact=true` 还会走量化。** 不会。`is_quantized_search` 把 `exact` 作为否决条件之一。
- **以为量化文件只有码。** 还有 `quantized.meta.json`（码本/元数据）、`quantized.config.json`、多向量时的 offsets 文件，快照清单要把它们全带上。
- **以为改 RAM 开关要重建段。** 不用。注释明确各落位档盘上布局一致，翻转免重建；只有 chunked 与 flat 布局之间才需重新组织。
- **以为删除点也参与码本训练。** 不参与。`calibration_mask` 用 `is_deleted_vector` 把它们排除，避免占位向量污染统计。
- **以为 PQ 建图也能只用码。** 不行。`builds_from_codes` 对 PQ 返回 `false`，因为 PQ 查询要从原向量编码。
- **以为 `quantized_vector_size` 各处各算各的。** 它是 create/load/open 共用的单一函数，尺寸不变式由它一锤定音。
- **以为量化段不能在线写。** Binary/TQ 的 Ram/Chunked 后端支持 `upsert_vector`，行号同步更新码；只有 Scalar/PQ 与 mmap 不可变后端拒绝写入。
- **以为 meta 可省略。** 没有 `quantized.meta.json` 就无法解释码（分位区间、码本或旋转量都在里面），加载会失败；它是码语义的一部分。
- **以为 Pinned 与 Cold 的盘上格式不同。** 相同。差异只在 bring-into-memory 方式，所以 `demote_ram_to_mmap` 能在加载期降级而不重建。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/segment/mod.rs` | `Segment` / `VectorData` | 三件套挂载结构，行号对齐的载体 |
| `lib/segment/src/vector_storage/quantized/quantized_vectors.rs` | `QuantizedVectors` / `raw_scorer` / `quantized_vector_size` | 量化副本持有者、打分分派与码长单一来源 |
| `lib/segment/src/vector_storage/quantized/quantized_vectors/config.rs` | `QuantizedVectorsConfig` / `QuantizedStorageKind` / `storage_kind` | 文件路径常量与十种后端决策 |
| `lib/segment/src/vector_storage/quantized/quantized_vectors/create.rs` | `create` / `quantize_dense` / `calibration_mask` | 四型量化的构建分派与训练掩码 |
| `lib/segment/src/vector_storage/quantized/quantized_vectors/load.rs` | `load` / `load_impl` / `load_single` | 加载、后端装配与空容器自动创建 |
| `lib/segment/src/index/vector_index_search_common.rs` | `is_quantized_search` / `get_oversampled_top` / `postprocess_search_result` | 量化搜索判定、过采样与重打分截断 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`segment/mod.rs`、`quantized_vectors.rs`、`config.rs`、`load.rs` 的直接出处。
- [Qdrant 量化文档](https://qdrant.tech/documentation/guides/quantization/)：量化开关、oversampling 与 rescore 的用户侧语义。

## 与主核 / AI 的关系

主核（`engine/db/`）若要实现"原始 + 近似"双档存储，这一页提供四条可迁移的经验。

1. **近似副本与原始数据并存，而不是替换。** 给 agent 设计索引结构时，把近似层挂在独立槽位（这里是 `Option<QuantizedVectors>`），让精确层始终可作为回退与重打分来源。
2. **尺寸与后端选择收敛成单一函数。** `quantized_vector_size` 与 `storage_kind` 各管一件事，create/load/open 三方共用，避免"各算各的"导致读错步长。
3. **判定逻辑集中一处。** `is_quantized_search` 把三条件相与，调用方不再各自记规则；给 agent 写分支时，把"走哪条路"的决策收进一个函数。
4. **重打分要显式排除近似打分器。** `postprocess_search_result` 传 `None` 是意图的编码表达；给 agent 写多级检索时，把"精排必须看原始数据"写成参数而非口头约定。

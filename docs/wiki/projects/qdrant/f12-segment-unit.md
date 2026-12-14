---
project: qdrant
feature: segment-unit
title: Segment 段单元：点、向量、payload 与索引同居一个目录
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/segment/mod.rs
    symbols: [Segment, VectorData, SEGMENT_STATE_FILE, id_tracker, vector_data, payload_index, payload_storage]
  - path: lib/segment/src/entry/entry_point.rs
    symbols: [ReadSegmentEntry, StorageSegmentEntry, NonAppendableSegmentEntry, SegmentEntry, search_batch, point_version]
  - path: lib/segment/src/segment_constructor/segment_constructor_base/segment.rs
    symbols: [build_segment, create_segment, SegmentVersion]
  - path: lib/segment/src/segment_constructor/simple_segment_constructor.rs
    symbols: [build_simple_segment, VectorDataConfig, Indexes, DEFAULT_VECTOR_NAME]
  - path: lib/segment/src/vector_storage/dense/dense_vector_storage.rs
    symbols: [VECTORS_PATH, DELETED_PATH]
  - path: lib/segment/src/index/hnsw_index/graph_layers.rs
    symbols: [HNSW_GRAPH_FILE, HNSW_LINKS_FILE]
  - path: lib/segment/src/segment/read_view/search.rs
    symbols: [retrieve, retrieve_resolved, retrieve_at]
---

# Segment 段单元：点、向量、payload 与索引同居一个目录

## 先讲个场景

你建了一个集合，灌进去一百万个点，然后开一次带过滤的搜索。客户端看到的是「一个集合里搜出 10 条」，但服务端根本没有一张叫「集合」的大表——它把一百万个点切成十几个 Segment，每个 Segment 是磁盘上一个以 UUID 命名的目录，内部躺着一组互相独立的二进制文件：`segment.json` 存配置、向量目录里是 `matrix.dat` 与 `deleted.dat`、图目录里是 `graph.bin` 与 `links.bin`、id_tracker 有自己的 mapping 与 versions 文件、payload 索引有自己的字段文件。搜索时，每个段各自在自己的文件上算出局部 Top-10，最后由上层把十几份结果合并。

为什么这样切？因为向量索引的更新代价极高——HNSW 建图之后很难就地插入，payload 字段索引也要为新增字段重建。把数据切成多个不可变段之后，写入只追加到当前的可追加段，旧段保持只读；后台优化器把几个小段合并成一个大段、给它重建索引，合并完就换上新的只读段。Collection 因此不是一张表，而是**一组段的集合加上一个视图切换机制**。

这里有三个问题要拆开。第一，一个段目录里到底有哪些文件，它们之间靠什么对齐？第二，`Segment` 这个结构体把哪几份结构持有在手里，为什么查询要同时取三路数据？第三，为什么向量文件占空间的绝大部分，而映射与索引都很小——这直接决定了优化内存时该先动哪里。这一页就从「Collection 拆成段、段拆成文件」这条线讲清楚。

<figure class="wiki-viz" data-viz="qdrant-segment-collection-files-layers" data-kind="arch-layers" data-title="Collection 分段到段内文件的架构分层：集合、段目录、向量与索引各一组文件"></figure>

## 一句话职责

`Segment` 是一个独立管理一组点的单元：它持有 `id_tracker`（外部 ID↔内部行号）、`vector_data`（按向量名分槽的 `VectorData`，含 `vector_index`、`vector_storage` 与量化数据）、`payload_index` 与 `payload_storage`，并把这些结构持久化在同一个 UUID 目录的一组文件里。Collection 由多个段拼成全集，写入以段为单位追加，查询以段为单位并行后再合并；段的建、开、切由 `build_segment` / `create_segment` / `SegmentVersion` 这组构造与版本文件管理。

## 机制是什么

### 一个段就是一个 UUID 目录，一组文件各管一摊

`build_segment` 新建一个段时先 `Uuid::new_v4()`，把 UUID 字符串作为目录名挂在 `segments_path` 下，`fs::create_dir_all` 建目录，然后调 `create_segment` 在目录里把各组件的文件建出来。收尾有两步：`segment.save_current_state()` 写 `segment.json`，最后是 `SegmentVersion::save` 写版本文件——源码注释明确版本文件是**最后一个写的**，因为它被用来判断段是否建成；没写版本文件的段在重启加载时会被跳过。这个「最后落版本号」的顺序是整个段目录的一致性标记。

段目录里没有一张大一统的表，而是按组件分文件：`segment.json` 存 `SegmentConfig`（向量维度、距离、存储类型、索引类型、量化配置）；向量存储用 `matrix.dat` 存稠密向量、`deleted.dat` 存向量级删除位图；HNSW 图用 `graph.bin` 存层级入口、`links.bin` 存邻接表；id_tracker 的可追加形态把映射变更记在 `mutable_id_tracker.mappings`、版本记在 `mutable_id_tracker.versions`，不可变形态压成 `id_tracker.mappings` / `id_tracker.versions` / `id_tracker.deleted` 三组文件；payload 索引的字段数据按字段类型拆成多个 `*.bin` / `*.dat`。命名分散在各自的模块常量里，这不是随意——每个组件独立决定自己的文件格式与加载策略，段只是把它们组装在同一个目录。

### Collection 是段的集合，不是一张大表

上层 Collection 持有一组段，写操作路由到当前可追加段，读操作广播到所有段再合并。这个切分带来的直接好处是：写入不需要改动旧段的索引（HNSW 建图后再插入代价高），只需往可追加段尾部加向量；旧段保持不可变，可以被安全地并发读取、快照、迁移。坏处是一次查询要访问所有段、合并局部结果——但段数被后台优化器控制在有限范围，这个代价可控。

段与段之间靠 `initial_version` 与 `version` 两个序号字段对齐：一个段有初始版本号和最新更新版本号，上层据此判断哪些段覆盖哪些操作。一个段可以为空（`version` 为 `None`），也可以承载一批连续的更新。`segment_type` 字段（`SegmentType`）标注它是可追加还是只读，决定它能接受哪些操作。

### 三份结构对齐在同一内部行号上

一个段里的向量、payload 与 ID 映射并不互相存储对方的键，而是**都按内部行号 `PointOffsetType` 对齐**：id_tracker 的第 n 行记着外部 ID 与版本，向量存储的第 n 行记着该点的向量，payload 存储的第 n 行记着该点的 JSON 负载，payload 索引的第 n 位记着字段是否存在。行号是连接三份结构的唯一纽带，这也是上一页讲 id_tracker 为什么反查要用数组下标直达的原因。

`Segment` 结构体的字段就是这个设计的直接映射：`id_tracker: Arc<AtomicRefCell<IdTrackerEnum>>`、`vector_data: HashMap<VectorNameBuf, VectorData>`、`payload_index: Arc<AtomicRefCell<StructPayloadIndex>>`、`payload_storage: Arc<AtomicRefCell<PayloadStorageEnum>>`。注意 `vector_data` 是一个 HashMap，按向量名分槽——一个点可以有多路命名向量，每路有自己的存储、索引与量化数据，但共享同一个内部行号。查询时，`SegmentReadView` 用 `resolve_external_ids` 把外部 ID 翻成行号，再从 `id_tracker`、`vector_storage`、`payload_index` 三路取数据拼成结果。

<figure class="wiki-viz" data-viz="qdrant-segment-three-way-holding" data-kind="graph-relate" data-title="段内 ID 映射、向量、payload 与索引三件套的持有关系：对外只露 SegmentEntry 接口"></figure>

### 外层只露 trait，不露结构

`Segment` 的字段全是 `pub`，但上层并不直接摸它们——它拿到的是 `ReadSegmentEntry`、`StorageSegmentEntry`、`NonAppendableSegmentEntry`、`SegmentEntry` 四个 trait 的对象。这四个 trait 按能力分层：只读面 `ReadSegmentEntry` 提供 `search_batch`、`retrieve`、`read_filtered`、`point_version` 等方法；`StorageSegmentEntry` 加版本、flush 与快照；`NonAppendableSegmentEntry` 加删除与字段索引、向量名的管理；`SegmentEntry` 再加 `upsert_point`、`set_payload` 等写入方法。可追加段实现全部四层，只读段只实现前两层——调用方按能力选择接口，换段实现不改调用代码。这是下一页 f13 要细讲的核心契约，这里只需记住：段对外**只露接口不露结构**，三份数据藏在接口后面。

### 为什么向量文件最大：空间与优化收益

向量文件 `matrix.dat` 按「维度 × 4 字节 × 点数」线性增长——128 维、一百万点就是 512 MB。加上量化数据（int8 压到 128 MB、PQ 更小）、HNSW 图（每点几十字节的邻接表）与 payload 索引（按字段稀疏存储），向量存储始终是单段里最大的一块。id_tracker 的映射文件是变更日志，增量增长；`segment.json` 只有几百字节。这就是为什么优化内存时先动向量存储：把它从内存 mmap 换到磁盘、或加量化，收益是数量级的；压缩 id_tracker 或 payload 索引只能省小头。

## 数据结构长什么样

### `Segment` 的字段全景

| 字段 | 类型 | 作用 |
|---|---|---|
| `uuid` | `Uuid` | 段目录名，也是全局唯一标识 |
| `initial_version` | `Option<SeqNumberType>` | 段创建时的初始操作序号 |
| `version` | `Option<SeqNumberType>` | 最新应用到本段的操作序号；`None` 表示空段 |
| `persisted_version` | `Arc<Mutex<Option<SeqNumberType>>>` | 已落盘的序号，flush 时更新 |
| `segment_path` | `PathBuf` | 段目录的绝对路径 |
| `id_tracker` | `Arc<AtomicRefCell<IdTrackerEnum>>` | 外部 ID↔内部行号 + 版本 |
| `vector_data` | `HashMap<VectorNameBuf, VectorData>` | 按向量名分槽，每槽一组索引/存储/量化 |
| `payload_index` | `Arc<AtomicRefCell<StructPayloadIndex>>` | 字段索引，按 key 建倒排与范围结构 |
| `payload_storage` | `Arc<AtomicRefCell<PayloadStorageEnum>>` | 点的 JSON 负载 |
| `appendable_flag` | `bool` | 是否还能往本段追加点 |
| `segment_type` | `SegmentType` | 段的存储/索引类型 |
| `segment_config` | `SegmentConfig` | 建段时固定的配置（维度、距离、索引类型） |
| `error_status` | `Option<SegmentFailedState>` | 上次操作失败的状态；非空时后续更新全被拒 |

`Arc<AtomicRefCell<T>>` 是这里反复出现的包装：`Arc` 让读视图能克隆出多个共享引用，`AtomicRefCell` 在运行时区分读写借用——读视图拿到不可变借用并发读，写入路径拿可变借用独占。这是段内并发的基石。之所以不用 `RwLock` 而用 `AtomicRefCell`，是因为段的读写边界与操作序号绑定：读视图是一次性的快照，借用关系在视图创建时就确定，不需要锁的排队与唤醒。`payload_storage`、`payload_index`、`id_tracker`、`vector_data` 里的每个组件都套了这层，让多个并发查询能共享同一份数据而不复制。

`version_tracker` 与 `pending_changes_logs` 两个字段容易忽略但很关键：前者追踪段的版本推进，后者记录加载时发现的待处理变更日志路径（代理段的写入先落在这些日志里，等段恢复可写时再回放）。`error_status` 则是一道闸门——一旦某个操作失败，段被标记错误状态，后续所有更新都被拒绝，直到原始操作被正确重放。这三个字段一起保证段不会在半坏状态下继续接受写入。

`segment_type: SegmentType` 与 `appendable_flag: bool` 看起来重复，实则分工不同：前者描述段的存储与索引类型（决定用哪种 vector storage 与 index），后者只是一个「还能不能追加」的布尔开关。`append_only_mutations` 是更细的实验性开关——它让可追加段走「克隆再墓碑」的路径，底下的向量与 payload 存储永远不被原地改写，面向 S3 这类偏好纯追加的存储；这是运行时标志，不写进 `segment.json`。三个开关叠在一起，决定一个段「是什么类型、能否追加、以何种方式追加」。

### `VectorData` 三件套

`VectorData` 只有三个字段：`vector_index: Arc<AtomicRefCell<VectorIndexEnum>>`（索引，可能是 HNSW 或 Plain）、`vector_storage: Arc<AtomicRefCell<VectorStorageEnum>>`（向量介质，可能是内存 volatile 或 mmap appendable）、`quantized_vectors: Arc<AtomicRefCell<Option<QuantizedVectors>>>`（可选量化数据）。三者独立可替换：换索引不动存储、换存储不动量化。这个「三件套按名分槽」的设计让同一个段能同时服务多个命名向量，每路独立配置维度与距离。

### 文件布局一瞥

段目录的顶层是 `segment.json`（配置快照）与版本文件；向量数据按向量名再分子目录。稠密向量的核心文件是 `matrix.dat`（向量矩阵，按行号定长）与 `deleted.dat`（向量级删除位图）；HNSW 索引在图子目录里写 `graph.bin` 与 `links.bin`；id_tracker 的可追加实现写 `mutable_id_tracker.mappings` / `mutable_id_tracker.versions`，不可变实现写 `id_tracker.mappings` / `id_tracker.versions` / `id_tracker.deleted`；payload 索引按字段类型写 `map_index` / `numeric_index` / `full_text_index` 各自的文件族。整组文件由 `segment.json` 里的配置解释——脱离配置单独看 `matrix.dat` 只知道是一串字节，不知道维度和距离。

<figure class="wiki-viz" data-viz="qdrant-segment-file-space-scale" data-kind="space-scale" data-title="单段各文件占用空间比例：向量文件占大头、映射与索引是小头"></figure>

## 怎么实现的

### 第一步：建段——UUID 目录、组件建文件、版本号最后落

`build_segment(segments_path, config, deferred_internal_id, ready)` 先生成 UUID，建 `segments_path/<uuid>/` 目录，再调 `create_segment`。`create_segment` 按 `SegmentConfig` 把每个组件建出来：向量存储按 `VectorDataConfig` 的 `storage_type` 选 volatile（内存）或 mmap（磁盘），索引按 `index` 字段选 Plain（暴力扫）或 HNSW（建图），payload 索引按 `payload_storage_type` 选实现，id_tracker 按 `id_tracker_memory` 选内存或磁盘形态。所有组件以 `IndexLoadMode::CreateIfMissing` 打开——文件不存在就建空，存在就加载，这一模式让「新建段」与「重启打开段」复用同一条代码路径。组件建完后写 `segment.json`，最后才写版本文件。

`build_simple_segment` 是测试与简单场景的快捷入口：它造一个只有默认向量名、指定维度与距离的 `SegmentConfig`，索引选 `Indexes::Plain {}`，可调 `build_segment` 建段。多向量名的场景则用 `build_segment_with_two_named_vecs` 直接塞两个 `VectorDataConfig` 进 HashMap。

### 第二步：写点——按行号同时改三份结构

`SegmentEntry::upsert_point(op_num, point_id, vectors)` 是段级写入入口。它先经 id_tracker 把外部 ID 翻成内部行号（新点分配新行、老点复用旧行），然后把向量写进 `vector_data` 对应名字的存储、把版本写进 id_tracker 的版本槽。payload 的写入走 `set_payload`，它改 `payload_storage` 并同步 `payload_index`。每份结构各自负责自己的持久化：向量写到 `matrix.dat`、映射变更追加到 mapping 日志、payload 索引写自己的字段文件。上层不关心这些文件，只看到 `upsert_point` 返回成功与否。

写入的幂等性由操作序号保证：源码注释说四个 trait 的所有操作都假设幂等——同一个 `op_num` 重复执行，状态不变。`upsert_point` 会先比较传入的 `op_num` 与段当前版本，旧操作直接返回 `false` 不执行（测试里 `upsert_point(3, ...)` 在版本已到 8 时被拒）。

### 第三步：读点——三路取数拼成结果

`SegmentReadView::retrieve` 是读路径的典型：先 `id_tracker.resolve_external_ids` 把外部 ID 批量翻成行号，再 `retrieve_resolved` 按行号从向量存储与 payload 存储取数，拼成 `SegmentRecord`。若只想按已知行号取（比如搜索后处理，行号直接来自向量索引），走 `retrieve_at`：它先 `internal_versions_batch` 批量拿版本，过滤掉被删的、延迟隐藏的、版本不匹配的行，再取数。三条路径的共同点是——**行号是唯一入口，三路数据各自按行号取，最后拼起来**。

搜索走 `search_batch`：向量索引在 `vector_storage` 上算出候选行号与分数，payload 索引把过滤条件解析成行号 bitset，两者求交后按分数排序，再用行号从 id_tracker 翻回外部 ID、从 payload_storage 取负载。这正是 f11 讲的双向映射的用武之地：搜索的入口是「向量→行号→候选」，出口是「行号→外部 ID→返回」。

### 第四步：更新可见性——段的版本与 flush

`StorageSegmentEntry::flusher(force, up_to)`  capturing 一个 flush 闭包，`up_to` 参数限制这次 flush 能宣称「已持久化」的最高版本。源码注释详细解释了这个参数：一次更新操作会在同一个操作号下分几个加锁阶段写段，flush 若在阶段之间抓到段，只拿到了操作的一部分；若宣称这个版本已持久化，后续 flush 会跳过它，WAL 确认前移，剩下的部分就永久丢了。所以 `up_to` 必须是抓取 flush 时已知完整应用的最新操作号。这个细节说明段的持久化不是「一把锁写完整段」，而是分组件、分阶段提交，靠操作号串联。

### 第五步：段的替换——从可追加到只读

当一个可追加段写满或达到阈值，优化器会把它和几个其他段合并成一个新段：新建 UUID 目录、把活点搬进去、重建索引、写版本文件，然后上层把段集合里的旧段换成新段。旧段不再被写，等所有读视图释放后删除。整个过程对调用方透明——调用方一直只对 `SegmentEntry` trait 编程，换的是 trait 背后的实现对象。这是 f13 的「可追加段与只读段互换不改调用方」的实际落地。

## 一次操作里数据怎么变

新建一个段，写两个点，做一次过滤搜索，看目录与结构怎么变：

| 步 | 动作 | 段目录/文件 | 三份结构 |
|---|---|---|---|
| 0 | `build_segment` | 建 UUID 目录、`segment.json`、版本文件 | 三份结构全空 |
| 1 | `upsert_point(1, 42, v)` | `matrix.dat` 写入第 0 行 | id_tracker 行 0→42、版本 1；向量行 0；payload 空 |
| 2 | `set_payload(2, 42, {city:北京})` | payload 索引字段文件新增 | payload 行 0 写入，索引加入 42 的行号 |
| 3 | `search(filter city=北京)` | 读 `matrix.dat` + 字段索引文件 | 索引给行号 0，向量算分，翻回 ID 42 |
| 4 | 优化器合并 | 建新 UUID 目录、写新版本文件 | 活点搬入新段、旧段换下 |

第 0 步的版本文件最后写，是「段建成」的标记；第 1、2 步各组件独立写自己的文件，靠行号 0 对齐；第 4 步的新段目录生成后，旧目录不会立刻删——等读视图释放，这是段替换的基本节奏。

把这几步的行号与版本连起来看：第 1 步写 42 时，id_tracker 给它分配行号 0、版本记为 1，`matrix.dat` 第 0 行落下向量字节；第 2 步 `set_payload` 不带新向量，只改 payload 行的 JSON 并把 42 的行号加进 `city` 字段索引，版本推进到 2。两条操作的版本号不同，但都指向同一个行号 0——三个组件靠行号而不是版本号对齐。搜索时拿到的是行号 0，版本只在「这条记录是否对当前读视图可见」的判断里用：延迟可见段会用 `internal_versions_batch` 批量取版本，过滤掉版本不匹配或已墓碑的行。

一个细节值得记：第 0 步建段时索引选的是 `Indexes::Plain {}`（暴力扫），因为空段没必要一上来就建 HNSW。等段长大到阈值，后台优化器才会把它变成带 HNSW 索引的不可变段。也就是说，「段里的文件组」不是建段那天就固定不变的——索引文件会在优化时新增，这正是多段设计的意义：用一次次重建换取每个阶段的写入与查询效率。

### 一次写点的三路扇出

`upsert_point` 看似一个调用，实际扇出到三个组件：id_tracker 获得外部 ID→行号的映射与版本、vector_storage 写入向量字节、payload_storage 保持原负载（整点替换时清空旧 payload）。若是 `set_payload` 则只动 payload 两件套，向量不动。这个「按写什么决定动哪几路」的粒度，是 f13 接口分层（可追加段的 `SegmentEntry` 把 `upsert_point`、`set_payload`、`delete_point` 拆成不同方法）的直接依据。

## 关键取舍

### 取舍一：多段而非单表——用查询合并换写入与优化局部性

单个大表写入简单，但 HNSW 建图后无法高效插入、字段索引改动要全表重建。切成多段后，写入只碰可追加段尾部，优化器只处理局部段，代价是查询要广播到所有段再合并。向量搜索天然适合并行与 Top-k 合并，这个代价被摊薄了——**用读时的合并开销换写与优化的局部性**。

### 取舍二：一份数据按组件拆文件——独立可替换

向量、图、ID 映射、payload 索引各有自己的文件格式与加载策略，段只负责组装。这让量化、换存储介质、换索引类型都能独立演进，不用动其他组件。代价是一个段有十几个文件、格式散落在不同模块，加载时要靠 `segment.json` 串起来。

### 取舍三：行号作为唯一连接键——三段对齐而非互相存引用

向量不存 payload，payload 不存图节点，它们只存行号。这让每份结构能独立扩容、独立 mmap，代价是所有跨结构访问都要经过 id_tracker 翻译。f11 已经讲过翻译的成本：正查 BTreeMap O(log n)、反查数组 O(1)，把这个代价压到了可接受范围。

### 取舍四：版本号最后落——最后一步标记完整

版本文件是段目录里最后写的，也是判断段是否建成与是否可加载的依据。这是一个「提交标记」模式：前面所有文件写完才落版本，重启时没版本文件的目录直接跳过。代价是建段过程中多一次写，收益是崩溃后不会加载半成品段。

## 边界与常见误解

**误解一：以为 Collection 是一张大表。** 它是一组段的集合，写入追加到可追加段，查询广播到所有段再合并。段才是存储与索引的最小单位。

**误解二：以为段目录里只有向量文件。** 还有 `segment.json`（配置）、版本文件、id_tracker 的映射与版本文件、payload 索引的字段文件族。向量文件最大，但不是唯一。

**误解三：以为向量、payload、ID 映射互相存引用。** 它们只靠内部行号对齐，行号是唯一连接键。这也是为什么 id_tracker 的反查必须数组下标直达。

**误解四：以为一个段只能有一个向量。** `vector_data` 是按名字分槽的 HashMap，一个点可以有多路命名向量，每路有自己的 `VectorData` 三件套，共享同一个行号。

**误解五：以为 `Segment` 的 pub 字段就是给调用的。** 它是 Rust 模块内的可见性；上层通过四个 trait 使用段，不直接摸字段。字段 pub 是为了子模块（read_view、update_only 等）能访问。

**误解六：以为 flush 一次把整段落盘。** `flusher` 分组件、分阶段，靠 `up_to` 限制能宣称持久化的版本，防止抓到半更新状态时误报水位。

**误解七：以为优化器合并段时会保留旧目录。** 它建新 UUID 目录、写新版本文件，上层换段引用后旧目录才等读视图释放再删——目录名随合并而变。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/segment/mod.rs` | `Segment` | 段结构体的全部字段与三份结构持有 |
| `lib/segment/src/segment/mod.rs` | `VectorData` | 向量名分槽的索引/存储/量化三件套 |
| `lib/segment/src/segment/mod.rs` | `SEGMENT_STATE_FILE` | `segment.json` 配置快照常量 |
| `lib/segment/src/entry/entry_point.rs` | `ReadSegmentEntry` / `SegmentEntry` | 段对外的分层只读/写入接口 |
| `lib/segment/src/segment_constructor/segment_constructor_base/segment.rs` | `build_segment` | UUID 目录建段、版本号最后落 |
| `lib/segment/src/vector_storage/dense/dense_vector_storage.rs` | `VECTORS_PATH` / `DELETED_PATH` | `matrix.dat` 与 `deleted.dat` 文件名 |
| `lib/segment/src/index/hnsw_index/graph_layers.rs` | `HNSW_GRAPH_FILE` / `HNSW_LINKS_FILE` | 图与邻接表文件名 |
| `lib/segment/src/segment/read_view/search.rs` | `retrieve` / `retrieve_at` | 外部 ID 与行号两路取数入口 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`lib/segment/src/segment/` 与 `segment_constructor/` 下段组装、建目录与文件持久化的实现。
- [Qdrant 文档：Architecture](https://qdrant.tech/documentation/concepts/architecture/)：集合、分片、段与存储的层级关系。
- [Qdrant 文档：Storage](https://qdrant.tech/documentation/concepts/storage/)：向量、payload 与索引在磁盘上的组织方式。
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：图索引为什么难就地插入，从而需要不可变段与合并。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）用「堆表 + 索引」的单文件组织，段是 Qdrant 特有的分层单元，五条工程启示：

1. **不可变分段是索引友好写入的前提。** 图索引建好后就地更新代价高，追加段 + 后台合并把随机写变成顺序写；agent 维护向量索引时也应把写入与重建分开，别在热索引上做增量插入。

2. **一份数据按组件拆文件让各部分独立演进。** 向量介质、图、ID 映射、payload 索引各有格式与加载策略；agent 的持久化状态也应把「索引」「数据」「元数据」拆开，而不是塞进一个大 blob。

3. **行号作为唯一连接键，翻译成本要提前算。** 三路数据只靠内部行号对齐，所以双向映射必须高效；agent 设计多模态数据时，也要先确定那个贯穿各模态的内部键，再决定每个模态怎么按它寻址。

4. **提交标记最后写，崩溃不留半成品。** 版本文件最后落，没版本文件的段目录被跳过；agent 写自己的持久化目录时，也应设计一个「最后落、最先查」的完整性标记。

5. **分层 trait 让替换对调用方透明。** 段只露 `ReadSegmentEntry` / `SegmentEntry` 等接口，换实现不改调用方——这正是下一页 f13 的主题，也是 agent 设计可替换组件时最值得借鉴的一招。

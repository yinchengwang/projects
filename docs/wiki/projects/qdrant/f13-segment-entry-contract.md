---
project: qdrant
feature: segment-entry-contract
title: SegmentEntry 契约：段对外统一的读写面与能力分层
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/entry/entry_point.rs
    symbols: [ReadSegmentEntry, StorageSegmentEntry, NonAppendableSegmentEntry, SegmentEntry, is_proxy, point_version, search_batch, upsert_point, set_payload]
  - path: lib/segment/src/segment/entry.rs
    symbols: [ReadSegmentEntry, StorageSegmentEntry, NonAppendableSegmentEntry, SegmentEntry, upsert_point, delete_point, set_payload]
  - path: lib/segment/src/segment/read_only/read_entry.rs
    symbols: [ReadOnlySegment, ReadSegmentEntry, search_batch, retrieve, is_proxy]
  - path: lib/segment/src/segment/read_only/mod.rs
    symbols: [ReadOnlySegment, ReadOnlyVectorData, pending_reload]
  - path: lib/shard/src/segment_holder/mod.rs
    symbols: [SegmentHolder, appendable_segments, non_appendable_segments, is_appendable, segment_points]
  - path: lib/segment/src/segment/mod.rs
    symbols: [Segment, vector_data, payload_index]
---

# SegmentEntry 契约：段对外统一的读写面与能力分层

## 先讲个场景

你调用一次 `query_points`，请求里带着过滤条件 `city == "北京"`。调用链走到分片层时，面对的是十几个段：有的还在接收写入（可追加段），有的已经建好 HNSW 图封存起来（只读段），有的刚加载进来还在追赶最近的写入。分片层不需要知道这些差别——它把查询交给每个段的 `search_batch` 方法，拿到每段的局部 Top-k，最后合并。

如果每个段实现都有自己的方法名与参数，这一层就得写十几个分支：判断段的类型、选对应的方法、处理各自的错误。qdrant 的做法是把所有段实现都收敛到同一组 trait：`ReadSegmentEntry`（只读）、`StorageSegmentEntry`（持久化与版本）、`NonAppendableSegmentEntry`（不可追加的写）、`SegmentEntry`（可追加写）。可追加段 `Segment` 实现全部四层；只读段 `ReadOnlySegment` 只实现第一层。上层对 trait 编程，换段实现不改调用代码。

这里有三个问题要拆开。第一，四层 trait 到底怎么切，为什么删除放在 `NonAppendableSegmentEntry` 而追加放在 `SegmentEntry`？第二，`ReadOnlySegment` 与 `Segment` 共用同一套读取视图，为什么只读段不实现写入 trait 也能被同样的查询路径调用？第三，分片层怎么按能力把段分到两个集合、并在建图后把可追加段换成只读段而调用方无感？这一页就把这条「接口到实现」的链路讲清楚。

<figure class="wiki-viz" data-viz="qdrant-segment-entry-trait-layers" data-kind="arch-layers" data-title="SegmentEntry 四层 trait 到可追加段与只读段实现的架构分层"></figure>

## 一句话职责

`ReadSegmentEntry`、`StorageSegmentEntry`、`NonAppendableSegmentEntry`、`SegmentEntry` 四层 trait 定义了段对外的完整能力面：只读查询、持久化与版本、不可追加段也能做的写（删除/建索引/管理向量名）、只有可追加段能做的写（`upsert_point`、`set_payload`）。`Segment` 实现全部四层，`ReadOnlySegment` 只实现 `ReadSegmentEntry`；上层 `SegmentHolder` 按 `is_appendable()` 把段分进两个 BTreeMap，对 trait 编程，实现互换不改调用方。

## 机制是什么

### 四层 trait 的能力阶梯

这四层不是平铺的，而是一条继承链：`ReadSegmentEntry` 是基线；`StorageSegmentEntry: ReadSegmentEntry + SnapshotEntry` 加版本与 flush；`NonAppendableSegmentEntry: StorageSegmentEntry` 加不改「点集合结构」的写；`SegmentEntry: NonAppendableSegmentEntry` 加需要追加的写。继承关系本身就是能力声明——拿到 `&dyn SegmentEntry` 的对象一定能调用所有只读方法，反过来拿到 `&dyn ReadSegmentEntry` 的对象不可能调到写入方法。这是编译期保证，不是运行时检查。

分层的关键在中间那层：`NonAppendableSegmentEntry` 的方法（如 `delete_point`、`build_field_index`、`create_vector_name`）虽然会改状态，但**不要求段还能追加新点**。删除只是给现有行号打墓碑、建索引只是给已有字段补结构，这些操作在不可变段上也能做。真正要求「段还有空间写新行」的只有 `SegmentEntry` 的 `upsert_point`、`upsert_point_raw`、`update_vectors`、`set_payload` 等——它们会分配新行号或改向量存储的内容。把这两类写分开，正是为了让建好图的只读段仍能接受删除与索引变更，而不必退回可追加段。

### 幂等假设与操作序号

四个 trait 的注释都写着同一句话：「假设所有操作都是幂等的——无论执行多少次，存储状态相同」。幂等靠操作序号 `op_num: SeqNumberType` 实现：段记录自己最近应用的操作号（`version`），传入更旧的 `op_num` 直接被拒。`SegmentEntry::upsert_point` 的测试里，版本已推进到 8 时再传 `op_num = 3` 会被拒绝——这防止 WAL 回放时重复应用旧操作。幂等性是段能被安全重放的前提，也是只读段能「追赶」写入的基础。

### 两种段实现共享一套读视图

`Segment` 与 `ReadOnlySegment` 虽然 struct 不同，但只读方法都委托到同一个 `SegmentReadView`。`Segment::search_batch` 的实现是 `self.with_view(|view| view.search_batch(...))`，`ReadOnlySegment::search_batch` 也是同样的形态。区别只在 `with_view` 和 `is_appendable` 的取值：可追加段的 `appendable_flag` 为真，可以拿到写视图；只读段永远为假，只暴露读视图。

`ReadOnlySegment` 的 struct 字段 mirrors `Segment`，但把每个组件换成只读形态：`id_tracker` 是 `ReadOnlyIdTrackerEnum`、`vector_data` 是 `ReadOnlyVectorData`（内含 `VectorIndexReadEnum`、`VectorStorageReadEnum`、`ReadOnlyQuantizedVectors`）、`payload_index` 是 `ReadOnlyStructPayloadIndex`、`payload_storage` 是 `ReadOnlyPayloadStorage`。这些只读形态来自同一份磁盘文件的不同打开模式——同一组 `links.bin`、`matrix.dat`、id_tracker 文件，既能被 `Segment` 打开成可写视图，也能被 `ReadOnlySegment` 打开成只读视图。这是「换段实现不改调用方」的物理基础：**同一份数据，两种打开方式**。

### `SegmentHolder` 按能力分流

分片层的 `SegmentHolder` 维护两个 BTreeMap：`appendable_segments` 与 `non_appendable_segments`。加段时按 `segment.get().read().is_appendable()` 分流；查询时通过 `non_appendable_then_appendable_segments()` 把两段链起来遍历；写入时只挑可追加段。这个分流让调用方永远不用判断「这个段是什么类型」——要写就拿 `SegmentHolder` 给的可追加段（它保证实现了 `SegmentEntry`），要读就对两个集合里的所有段调 `ReadSegmentEntry` 方法。

`is_proxy()` 是 trait 里的一个特殊开关：代理段（写入先落变更日志、稍后回放的段）虽然可能 `is_appendable` 为真，但 `write_segment` 会跳过代理段（源码里 `can_apply_operation = !write_segment.is_proxy() && write_segment.is_appendable()`）。也就是说，能力判定不止「能不能追加」一个维度，代理状态会让一个段从写入路径里被排除——这层判断封装在 holder 里，调用方依然只对 trait 编程。

### 建图后换段：调用方无感的秘密

一个可追加段写满后，优化器新建一个只读段，把活点搬进去、建好 HNSW 图、写好版本文件，然后 holder 把旧段从 `appendable_segments` 移除、把新段插入 `non_appendable_segments`。整个过程对调用方透明：它手里拿的是 `&dyn ReadSegmentEntry`，换之前指向 `Segment`，换之后指向 `ReadOnlySegment`，但调用的方法名、参数、返回类型完全一致。这就是「可追加段与只读段互换不改调用方」的字面意思——靠 trait 统一方法签名，靠 holder 统一持有形态。

<figure class="wiki-viz" data-viz="qdrant-segment-entry-read-write-sequence" data-kind="sequence-diagram" data-title="Collection 经 SegmentEntry 读写段的一次往返：写走 upsert、读走 search 带过滤"></figure>

## 数据结构长什么样

### 四层 trait 的方法全景

| 层 | 代表方法 | 能力 | 谁能实现 |
|---|---|---|---|
| `ReadSegmentEntry` | `search_batch`、`retrieve`、`read_filtered`、`point_version`、`share_filter`、`score_bm25` | 只读查询与统计 | `Segment`、`ReadOnlySegment`、代理段 |
| `StorageSegmentEntry` | `version`、`persistent_version`、`flusher`、`flush`、`drop_data`、`data_path` | 版本推进、持久化、快照 | `Segment` |
| `NonAppendableSegmentEntry` | `delete_point`、`build_field_index`、`apply_field_index`、`create_vector_name`、`delete_vector_name` | 不改点集合结构的写 | `Segment` |
| `SegmentEntry` | `upsert_point`、`upsert_point_raw`、`upsert_moved_point`、`update_vectors`、`delete_vector`、`set_payload`、`set_full_payload` | 追加新行或改向量内容的写 | `Segment` |

`create_field_index` 是一个有默认实现的方法（在 `NonAppendableSegmentEntry` 上）：它先 `delete_field_index_if_incompatible`，再调 `build_field_index`，拿到 `BuildFieldIndexResult` 后调 `apply_field_index`。如果配置里 `field_schema` 是 `None`（旧版自动推断），它直接返回 `TypeInferenceError`——源码注释写明「我们不再自动推断，因为不可靠」。这个默认实现把「建索引」拆成删旧、构建、应用三步，具体实现只需填三个钩子。`BuildFieldIndexResult` 的四个变体（`SkippedByVersion`、`AlreadyExists`、`IncompatibleSchema`、`Built`）让默认实现能区分「版本太旧跳过」「已存在跳过」「schema 冲突报错」「真建出来了」四种情况，只有最后一种才继续调 `apply_field_index`。

`ReadSegmentEntry` 一侧的方法比写入侧宽得多：除了 `search_batch`、`retrieve`、`read_filtered`，还有 `share_filter`（一次解析过滤条件供批量搜索复用）、`score_bm25`（BM25 文本打分）、`rescore_with_formula`（用 payload 值按公式重排）、`facet`、`order_by` 等。这些方法都只需要读数据与索引，所以放在最底层。值得注意的是 `vector_with_behavior`：它带一个 `DeferredBehavior` 参数，允许调用方显式要求看到延迟写入的最新头——这是把 f11 讲的 deferred 语义从 id_tracker 一路透传到段接口的例子。

### `Segment` 与 `ReadOnlySegment` 的字段对照

`Segment` 持有 `Arc<AtomicRefCell<IdTrackerEnum>>`、`Arc<AtomicRefCell<StructPayloadIndex>>`，而 `ReadOnlySegment` 持有 `Arc<AtomicRefCell<ReadOnlyIdTrackerEnum<S>>>`、`Arc<AtomicRefCell<ReadOnlyStructPayloadIndex<S>>>`。`vector_data` 一侧分别是 `VectorData`（`VectorIndexEnum` + `VectorStorageEnum` + `Option<QuantizedVectors>`）与 `ReadOnlyVectorData`（`VectorIndexReadEnum<S>` + `VectorStorageReadEnum<S>` + `Option<ReadOnlyQuantizedVectors<S>>`）。两侧的字段名一一对应，这正是 `SegmentReadView` 能用泛型同时服务两侧的原因——它只看字段的 trait 约束（`IdTrackerRead`、`PayloadIndexRead`、`PayloadStorageRead`、`VectorDataRead`），不看具体类型。

`ReadOnlySegment` 多出两个字段：`pending_reload`（id_tracker 增量已消费但还没扇出到所有组件的状态）与 `reload_fs`（缓存的文件系统列表，用于 live reload 比较变化）。这两个字段服务于「只读段也能追赶最新写入」的场景：段建好后仍可能有后续写操作落在它的文件里，`live_reload` 把增量同步到只读视图，中途失败时增量留在 `pending_reload` 里，下次合并新变化一起重放——组件不会各自漂移。

### 分片层的两个集合

`SegmentHolder::appendable_segments` 与 `non_appendable_segments` 都是 `BTreeMap<SegmentId, LockedSegment>`，按 ID 排序保证遍历顺序确定。加段、删段、flush、查询都按这两个集合分别处理。`LockedSegment` 是持段的锁包装：holder 存的是它而不是裸段，读视图通过 `segment.get().read()` 拿读锁、写路径拿写锁——这层锁与 trait 的能力分层正交，trait 决定「能调什么方法」，锁决定「同一时刻谁能调」。`SegmentId` 是 holder 分配的虚拟 ID（来自 `id_source: AtomicUsize`），与段的 UUID 不是一回事——holder 用连续的整数 ID 做确定性排序与 flush 依赖图的键，段自己用 UUID 做全局标识与目录名。

<figure class="wiki-viz" data-viz="qdrant-segment-entry-capability-diff" data-kind="state-diff" data-title="可追加段与只读段可调用方法集合的差异：只读面没有写入方法"></figure>

## 怎么实现的

### 只读路径：从 holder 到段到视图

分片层遍历 `non_appendable_then_appendable_segments()`，对每个段拿 `&dyn ReadSegmentEntry`，调 `search_batch`。可追加段的 `Segment::search_batch` 用 `with_view` 拿读视图、委托 `SegmentReadView::search_batch`；只读段同理。`SegmentReadView` 内部先 `id_tracker.resolve_external_ids` 把外部 ID 翻成行号（若带 ID 过滤），再让向量索引在向量存储上按过滤 bitset 搜候选，最后用行号从 id_tracker 翻回外部 ID、从 payload 存储取负载。这条链路对两种段完全一致——换实现只换视图后面的组件类型。

### 写入路径：holder 只挑可追加段

`SegmentHolder` 的写入路径先找可追加段，调 `SegmentEntry::upsert_point`。`Segment::upsert_point` 的实现：先 `debug_assert!(self.is_appendable())`（调试期断言段可追加），`check_named_vectors` 校验维度，把向量按配置预处理（如 cosine 归一化），再用 `internal_id_with_behavior(..., WithDeferred)` 查外部 ID 是否已有行号。已有则走 `handle_point_mutate` 替换向量（append-only 模式下克隆到新行并墓碑旧行），没有则 `insert_new_vectors` 分配新行号。整个过程只有可追加段能走——只读段根本没实现 `SegmentEntry`，类型系统就不会给它这个调用。

### 删除路径：放在中间层的理由

`delete_point` 放在 `NonAppendableSegmentEntry` 而非 `SegmentEntry`，是因为删除能给只读段的现有行打墓碑，不需要分配新行。这带来一个实际好处：建好图的段仍能接受删除操作——HNSW 图不用重建，只在 id_tracker 的墓碑位上记一笔，查询时过滤掉被删的行。如果删除被放在 `SegmentEntry`，每次删点都要把只读段退回可追加段重建图，代价不可接受。接口分层在这里直接服务于性能优化。

### 字段索引与向量名的管理

`build_field_index`、`apply_field_index`、`create_vector_name`、`delete_vector_name` 同样在 `NonAppendableSegmentEntry`。建索引是给已有数据补结构、改配置，不需要追加点。`create_vector_name` 的注释说明了两种段的不同行为：可追加段建真实的、可写的向量存储与 Plain 索引；不可变段只建一个空的占位存储。这体现了「同一接口、不同实现」的精髓——方法签名一致，但不同段按自身能力给出不同行为，调用方不需要分支。

### 段的替换：holder 原子换引用

优化器完成合并后，`SegmentHolder` 修改两个 BTreeMap：移除旧的可追加段、插入新的只读段。因为调用方持有的是 trait 对象引用而非具体段，且 holder 的段访问都经过锁，换引用的瞬间之后所有新查询都打到新段，正在进行的查询用旧视图跑完——调用方全程无感。这也是为什么段用 `Arc<AtomicRefCell<T>>` 包装：换的是 Arc 指向的对象，已克隆的视图继续持有旧对象直到释放。

## 一次操作里数据怎么变

看一次完整的「写点 → 建图换段 → 带过滤查询」：

| 步 | 调用方动作 | 实际调用 | 段实现 |
|---|---|---|---|
| 0 | 写点 | `SegmentHolder` 挑可追加段 → `SegmentEntry::upsert_point` | `Segment` |
| 1 | 建图换段 | 优化器建 `ReadOnlySegment` → holder 换引用 | trait 对象切换 |
| 2 | 带过滤查询 | 遍历两段 → `ReadSegmentEntry::search_batch` | `Segment` / `ReadOnlySegment` |
| 3 | 删点 | `NonAppendableSegmentEntry::delete_point` | 只读段也能做 |

第 1 步之后，调用方手里同一个「段列表」里的元素从 `Segment` 变成了 `ReadOnlySegment`，但第 2 步的 `search_batch` 调用一行不改。这就是 trait 统一方法签名的直接价值。

把写入与读取两条路径叠起来看，会更清楚接口分层解决的是什么。写入时 holder 先找可追加段，拿到的对象一定能调 `SegmentEntry::upsert_point`——因为 holder 只把实现了这一层的段放进 `appendable_segments`。读取时 holder 遍历两个集合，拿到的对象只能调 `ReadSegmentEntry::search_batch`——因为两类段都实现了这一层。同一份查询代码因此能同时打在两种段上，不需要知道背后是 `Segment` 还是 `ReadOnlySegment`。

换段的瞬间还有一个并发细节：`Arc` 让已克隆的读视图继续持有旧段对象，直到它释放；新查询从 holder 拿到的是新段的 `Arc`。所以「换引用」不是把对象原地改造，而是换掉 holder 里的指针——旧视图照常跑完，新视图看到新段。这个模式让段替换不需要停顿查询，代价是短时间内新旧两份段数据同时驻留内存。

分段写入的优势在这里也体现出来：一次 upsert 只需要改可追加段的几个组件，不必触碰已经建好图的只读段；而查询虽然要广播到所有段，但每段各自在自己的文件上算局部结果，天然可以并行。接口分层把这两种节奏的差异封在 trait 后面，让调用方看到的是一个统一的「段」。

### 为什么读写粒度要这样切

`upsert_point` 会分配新行号、写向量存储——这些操作只有可追加段能做；`delete_point` 只打墓碑——只读段也能做；`build_field_index` 只改索引结构——与段是否可追加无关。接口按「这个操作是否需要分配新行或改向量内容」切分，把不需要的写能力下放到中间层，让只读段保留了最多的可用能力，又不用承担 HNSW 重建的代价。

## 关键取舍

### 取舍一：四层 trait 而不是一个大接口

把所有方法塞进一个 `SegmentEntry` 会让只读段被迫实现 `upsert_point`（哪怕只是抛错），并且调用方无法从类型上知道「这个段能不能写」。四层拆分让能力成为类型的一部分：拿到 `&dyn ReadSegmentEntry` 就不可能写，拿到 `&dyn SegmentEntry` 才可能写。**用接口数量的增加换编译期的能力保证**。

### 取舍二：删除放在中间层而非写入层

`delete_point` 若放在 `SegmentEntry`，每次删点都要退回可追加段；放在中间层让只读段能就地打墓碑。代价是「写入」这个概念被拆到两层，读者要理解「删除是一种不需要追加的写」。收益是建好图的段无需因删除而重建——这在向量库里是数量级的差异。

### 取舍三：两种段实现共享读视图

`Segment` 与 `ReadOnlySegment` 都委托 `SegmentReadView`，只靠泛型参数区分组件类型。代价是读视图要写成泛型、约束多个 trait；收益是查询逻辑只有一份，两种段的行为天然一致——不会因为实现分叉导致「可追加段和只读段搜出不同结果」。

### 取舍四：holder 分流而非调用方判断

`SegmentHolder` 用两个 BTreeMap 按 `is_appendable` 分流，调用方拿到的段天然具备所需能力。代价是 holder 要维护两个集合的一致性；收益是「按能力选段」的判断集中在一处，业务代码不用到处写 `if segment.is_appendable()`。

## 边界与常见误解

**误解一：以为只读段什么写都不能做。** 它能做 `delete_point`、`build_field_index`、`create_vector_name` 等 `NonAppendableSegmentEntry` 方法，只是不能 `upsert_point`。段上的删除与索引变更不需要追加新行。

**误解二：以为 `Segment` 的 pub 字段是给上层调用的。** 上层拿到的是 trait 对象，只调 trait 方法；字段 pub 是给子模块（read_view、update_only）访问的。换实现时调用方不受影响，正是因为没人直接摸字段。

**误解三：以为 `ReadOnlySegment` 是另一套查询代码。** 它和 `Segment` 共用 `SegmentReadView`，只是组件类型不同（只读 vs 可写）。查询结果一致，不会因段类型产生分歧。

**误解四：以为 `is_proxy` 等于 `is_appendable`。** 代理段可能 `is_appendable` 为真但 `is_proxy` 也为真，写入路径会跳过它——两个判定维度独立。

**误解五：以为建图换段时调用方要改代码。** 换的是 holder 里的 trait 对象引用，调用方一直对 `&dyn ReadSegmentEntry` 编程，方法签名不变，一行不改。

**误解六：以为幂等靠去重实现。** 它靠操作序号 `op_num`：更旧的操作号被直接拒掉，同一操作重复提交不会改变状态。这是 WAL 回放安全的基础。

**误解七：以为 `create_field_index` 是具体的。** 它是 `NonAppendableSegmentEntry` 的默认方法，内部调 `delete_field_index_if_incompatible` → `build_field_index` → `apply_field_index` 三个钩子；`field_schema` 为 `None` 时直接返回 `TypeInferenceError`，不再自动推断。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/entry/entry_point.rs` | `ReadSegmentEntry` / `SegmentEntry` | 四层 trait 的定义与继承关系 |
| `lib/segment/src/entry/entry_point.rs` | `create_field_index` | 建索引默认方法（删旧→构建→应用） |
| `lib/segment/src/segment/entry.rs` | `Segment` 的四层实现 | `search_batch`、`upsert_point`、`delete_point` 的具体实现 |
| `lib/segment/src/segment/read_only/read_entry.rs` | `ReadOnlySegment` | 只读段只实现 `ReadSegmentEntry`，委托共享视图 |
| `lib/segment/src/segment/read_only/mod.rs` | `pending_reload` | 只读段追赶写入的未同步增量 |
| `lib/shard/src/segment_holder/mod.rs` | `SegmentHolder` | 按 `is_appendable` 分流两个段集合 |
| `lib/shard/src/segment_holder/mod.rs` | `segment_points` | 按 `&dyn ReadSegmentEntry` 判断 ID 归属 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`lib/segment/src/entry/entry_point.rs` 定义四层 trait，`segment/entry.rs` 与 `segment/read_only/` 给出两种实现。
- [Qdrant 文档：Architecture](https://qdrant.tech/documentation/concepts/architecture/)：集合、分片与段的层级，以及段优化时不可变替换的思路。
- [Rust trait 对象文档](https://doc.rust-lang.org/book/ch17-02-trait-objects.html)：`&dyn Trait` 如何实现运行时多态与能力擦除。
- [Qdrant 文档：Indexing](https://qdrant.tech/documentation/concepts/indexing/)：建好图后段为何转为只读，以及字段索引的增量维护。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）用函数调用而非 trait 分层暴露能力，Qdrant 的四层 trait 给出了更细的范式，五条工程启示：

1. **让能力成为类型的一部分。** 只读方法与写入方法拆成不同 trait，调用方从拿到的类型就知道能做什么；agent 的工具接口也应把「只读」「可写」「可管理员」拆开，别让每个工具都带一个 `write: bool` 参数。

2. **按「是否需要改结构」切分写入。** 删除与建索引不需要追加新行，放在中间层让只读段也能做；agent 的状态变更也要区分「打标记」与「追加新记录」，前者不必让不可变对象退化成可变。

3. **同一数据两种打开方式。** `Segment` 与 `ReadOnlySegment` 从同一组文件打开出不同能力的视图；agent 的持久化状态也可以同时提供可写句柄与只读快照句柄，共用一套读取逻辑。

4. **共享读逻辑避免行为分叉。** 两种段都委托 `SegmentReadView`，保证查询结果一致；agent 若有多个执行后端，也应把公共逻辑抽成一层，避免后端间行为漂移。

5. **能力判定集中在一处。** `SegmentHolder` 按 `is_appendable` 分流，业务代码不写判断；agent 的工具选择也应有个中央路由，而不是让每个调用方自己判断目标是否可用。

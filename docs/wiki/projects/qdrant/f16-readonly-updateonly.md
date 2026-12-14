---
project: qdrant
feature: readonly-updateonly
title: 只读段与只写段：ReadOnly 与 UpdateOnly 两种形态
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/segment/read_only/mod.rs
    symbols: [ReadOnlySegment, ReadOnlyVectorData, pending_reload, reload_fs, with_view]
  - path: lib/segment/src/segment/read_only/live_reload.rs
    symbols: [live_reload, live_preload]
  - path: lib/segment/src/segment/read_only/lifecycle.rs
    symbols: [open, open_gated, build_cached_fs]
  - path: lib/segment/src/segment/update_only/mod.rs
    symbols: [LookupSegment, DeleteOnlySegment, AppendableSegment, UpdateOnlySegmentEnum, WriterIdTrackerState]
  - path: lib/edge/src/read_only/live_reload.rs
    symbols: [LiveReloadOutcome, live_reload, live_reload_impl]
  - path: lib/segment/src/segment/read_only/read_entry.rs
    symbols: [ReadOnlySegment, search_batch, retrieve, is_proxy]
---

# 只读段与只写段：ReadOnly 与 UpdateOnly 两种形态

## 先讲个场景

同一个向量库里，段有两种截然不同的活法。一批段已经建好 HNSW 图、封存起来，查询流量天天打在它们上面，它们几乎不再接受新行；另有一批段正在接收写入，新向量一行行追加进去，但没人指望它们提供最快的图搜索。如果这两种段用同一套结构，就会陷入两难：为了写得快就得留可追加的尾巴，为了查得快就得把文件冻结成定长——同一个文件不可能既定长又追加。

qdrant 的答案是把「读」和「写」拆成两套物理形态。读侧是 `ReadOnlySegment`：它用 `ReadOnlyVectorData`、`ReadOnlyStructPayloadIndex` 等只读组件从同一组磁盘文件打开视图，靠 `live_reload` 追赶 leader 刷下去的增量。写侧是 update-only 系列：`LookupSegment` 负责读相位定位点，`DeleteOnlySegment` 与 `AppendableSegment` 是写相位的两种形态，分别处理「只能打墓碑」与「可以追加新行」的段。

这里有三个问题要拆开。第一，只读形态和可追加形态的文件布局到底差在哪，为什么优化必须换段而不是原地改。第二，段从可追加转成只读后，哪些能力消失、哪些反而变快，`live_reload` 替换的到底是数据还是读取实现。第三，在线换段时怎么保证查询透明——新段文件没就绪就保留旧段，失败时不能把查询打到一个半装配的段上。这一页就把这三条链路讲清楚。

## 一句话职责

`ReadOnlySegment` 用只读组件从磁盘文件打开不可变读取视图，靠 `live_reload` 把 id_tracker 增量扇出到各组件并保持原子一致；update-only 侧用 `LookupSegment` 做读相位、`DeleteOnlySegment` 与 `AppendableSegment` 做写相位，两种形态文件布局不同、不可互写；`live_reload` 以清单快照为准热换整段读取实现，失败保留旧段，对查询透明。

## 机制是什么

### 读侧与写侧是两套镜像结构

`ReadOnlySegment` 的字段与可追加段 `Segment` 一一对应，但每个组件换成只读形态：`id_tracker` 是 `ReadOnlyIdTrackerEnum`，`vector_data` 是 `ReadOnlyVectorData`（内含 `VectorIndexReadEnum`、`VectorStorageReadEnum`、`ReadOnlyQuantizedVectors`），`payload_index` 与 `payload_storage` 也各有只读版本。字段名相同、类型不同——这是 `with_view` 能用同一套 `SegmentReadView` 服务两侧的原因：读视图只看 trait 约束，不看具体类型。

写侧的 `UpdateOnlySegmentEnum` 是另一个维度：`DeleteOnlySegment` 与 `AppendableSegment` 是写相位的两种形态。`LookupSegment` 是读相位，它只打开解析一次更新所需的东西——id tracker、payload 存储与向量存储，不打开向量索引、量化向量、payload 索引。源码注释写明：在远程后端上，那些索引文件根本不会被拉取。读相位拿到 `WriterIdTrackerState`，据此决定写相位用哪种 tracker 形态恢复。

<figure class="wiki-viz" data-viz="qdrant-readonly-updateonly-layers" data-kind="layer-graph" data-title="同段在只读与更新两种布局下的文件职责对照：定长不可变 vs 带追加日志"></figure>

### 为什么要换段而不是原地改

HNSW 图是一条按邻居链接维护的结构，建图时对每个点反复搜索候选、剪枝、双向连边。如果允许在图上原地追加新行，每加一个点都要更新邻居表、可能触发剪枝和反向边调整，写入路径就会背上建图成本。qdrant 的选择是把图段冻结：新写入先进可追加段（Plain 索引，精确扫描），攒够后由优化器另建一个带图的只读段，把活点搬过去、建好图，再换段。**用「换整个段」换掉了「在可变图上维护写入一致性」**。

两种形态的文件因此不可互写：只读段的向量文件是定长的快照，图链接文件按固定行号索引；可追加段的向量存储带追加尾巴。把可追加段当只读打开可以（同一组文件、不同视图），但反过来把只读段当可写用，就会追加到一段按定长行号索引的文件上——结构不对。

### `live_reload` 换的是读取实现，不是数据

`ReadOnlySegment::live_reload` 分两步。`live_preload` 先 `probe_committed` 锚定 `max_committed_id`，若探测没变化且 `pending_reload` 为空就跳过昂贵的目录 LIST 与预取；否则快照目录、对 id_tracker、payload 存储、payload 索引与每个向量数据调 `live_preload`，把待取文件交给预取池并等待。`live_reload` 再真正消费：先 `id_tracker.live_reload` 排出增量，合进 `pending_reload`，再把累积的删除与插入扇出到所有组件，全部成功后才 `publish_staged` 让新插入对读者可见。

这里的要点是：**文件在磁盘上，读取句柄在内存里**。`live_reload` 更新的是各个只读组件打开的句柄与它们的缓存文件信息（`reload_fs`），不是把向量数据搬来搬去。读者通过一个原子替换看到新的读取实现——换的是 Arc 背后的对象与组件状态，查询代码一行不改。这也是为什么它叫「live reload」而不是「rewrite」。

### `pending_reload` 是失败回退的关键

id_tracker 的增量排出是不可重放的：一旦 `live_reload` 把它从 tracker 里 drain 出来，tracker 的内部状态就前进了。源码注释解释为什么要把它先合进 `pending_reload`：如果某个组件在中途失败，增量不能丢——下次 reload 会把 tracker 的新变化与 `pending_reload` 里留下的旧增量合并成一个并集重放，于是没有任何组件会停在「部分 reload」的漂移状态。只有全部组件成功后才清空 `pending_reload` 并 `rotate_cache_file_info`。这个设计把「热换失败」的代价限制在「下次重试」，而不是「段不可用」。

## 数据结构长什么样

### `ReadOnlySegment` 的字段

除四类只读组件外，`ReadOnlySegment` 多出两个字段。`pending_reload` 是 `AtomicRefCell<LiveReloadResult>`，装已消费但未完全扇出的增量；`reload_fs` 是 `AtomicRefCell<CachedFs<S::Fs>>`，保留 open 时的缓存文件系统——`live_preload` 用它重新快照目录并预取，`live_reload` 消费预取结果，留着上一次的目录列表才能让「没变化」探测有比较基准。还有 `segment_type` 与 `segment_config`，前者标 Plain/Indexed，后者来自持久化配置。

`ReadOnlyVectorData` 三件套分别对应只读的索引、存储、量化向量。`with_view` 把 id_tracker、payload 索引、payload 视图与向量数据组装成一个 `SegmentReadView`，其中 `appendable_flag` 恒为 false——这是类型层面的「不可追加」声明，读视图里任何依赖追加能力的代码都拿不到真值。

<figure class="wiki-viz" data-viz="qdrant-readonly-updateonly-capability" data-kind="state-diff" data-title="段从可追加转只读后可调用能力的变化：写入面消失、读取面换实现"></figure>

### 读相位的三个组件

`LookupSegment` 只开 id tracker、payload 存储与向量存储：定位一个点需要先把外部 id 翻成内部行号（tracker），再取它的向量（vector storage）与负载（payload storage）。它不开向量索引——因为更新不需要搜近邻；不开量化向量——因为不需要近似打分；不开 payload 索引——因为不需要按字段过滤。远程后端因此少拉几份文件，这是把「更新只读取所需文件」写进类型结构的结果。

### 写相位的两种形态

`WriterIdTrackerState` 是两相位交接的枢纽。`Appendable` 变体携带 `AppendableIdTrackerState`（`max_claimed_internal_id`、`pending_inserts`、`mappings_end`），它来自 `ReadOnlyIdTrackerEnum::Appendable` 的最后一次读——三个字段必须来自同一次映射日志读取，所以它们打包在一起传递而不让写相位重读。`DeleteOnly` 变体携带 immutable 或 disk-resident 的已删点位图，若读相位已在内存里持有就直接带走，省掉写相位再读一次位图文件。

### 句柄的生命周期

`ReadOnlySegment::open` 接收 fs、路径、uuid、`deferred_internal_id`、`load_profile`，内部 `build_cached_fs` 建缓存文件系统，再 `schedule_open_with_cached_fs` 异步打开各组件。`open_gated` 多一个 `DeleteGating` 参数：立即放行删除或按水位 held 住删除。这个开关服务于 follower 场景——leader 刷下去的写已经可见，但删除要等水位确认后才能放行，避免读到「新数据已到、旧数据刚被删掉」的中间态。

### 两态字段的一一对照

把 `Segment` 与 `ReadOnlySegment` 的字段并排看，会更清楚「镜像」二字的含义。可追加段持 `Arc<AtomicRefCell<IdTrackerEnum>>` 与 `Arc<AtomicRefCell<StructPayloadIndex>>`；只读段持 `Arc<AtomicRefCell<ReadOnlyIdTrackerEnum<S>>>` 与 `Arc<AtomicRefCell<ReadOnlyStructPayloadIndex<S>>>`。`vector_data` 一侧分别是 `VectorData`（`VectorIndexEnum` + `VectorStorageEnum` + `Option<QuantizedVectors>`）与 `ReadOnlyVectorData`（`VectorIndexReadEnum<S>` + `VectorStorageReadEnum<S>` + `Option<ReadOnlyQuantizedVectors<S>>`）。字段名一一对应，只是每个组件被换成 Read 形态的对应物。

正因为字段名与职责镜像，`SegmentReadView` 才能用泛型同时服务两侧：它只看 `IdTrackerRead`、`PayloadIndexRead`、`PayloadStorageRead`、`VectorDataRead` 这些 trait 约束，不看具体类型。代价是读视图要写成泛型、约束多个 trait；收益是查询逻辑只有一份，不会因段类型不同产生结果分歧。

### 刷新过程中的三个水位

只读段刷新牵涉三个不同的「进度」，容易混。`max_committed_id` 来自 `probe_committed`，表示 leader 在磁盘上已提交的映射上限；`pending_reload` 里的删除与插入列表表示已消费但还没扇出完的增量；`waterline` 是 shard 层传入的持久化水位，决定删除门控能放到哪。三者分工不同：第一个用来探测「有没有变化」，第二个用来保证失败可重放，第三个用来决定删除可见性。把任何一个当成另外两个，都会在 follower 追赶时出现「数据到了但删早了」或「增量丢了却以为同步完」的错误。

## 怎么实现的

### 第一步：只读段从同一组文件打开

`ReadOnlySegment::open` 用 `build_cached_fs` 给段目录建一个缓存文件系统句柄，把 `version.info`、`segment.json` 与向量文件路径都 schedule 进去，然后 `schedule_open_with_cached_fs` 把它们装配成只读组件。这一步不复制数据，只是用只读模式重新打开可追加段写出的那组文件——这正是「同一份数据、两种打开方式」的物理基础。

### 第二步：查询走共享读视图

`ReadOnlySegment::with_view` 把四个只读组件借出来，嵌进 `SegmentReadView`，调 `f(view)`。查询代码（search、retrieve、count、facet、order_by）只认 `SegmentReadView`，不认段类型。所以优化器把可追加段换成只读段后，查询路径一行不改——换的是 `with_view` 背后的组件类型，不是查询逻辑。

### 第三步：`live_preload` 锚定水位与探测变化

`live_preload` 先对 `reload_fs.inner()` 做 `probe_committed`，拿到 `max_committed_id`。若 `probe.is_unchanged()` 且 `pending_reload` 为空，直接返回——这是常见情况，leader 没写新数据就不必做目录 LIST。否则 `cache_file_info_async` 快照目录，再对每个组件调 `live_preload` 把变化的文件 staged 进预取池，`join!(fs.wait_all(), join_all(preloads))` 等待全部就绪。任一个预取失败就 `discard_prefetched` 并返回错误，段保持原状。

### 第四步：`live_reload` 扇出增量

`live_reload` 先 drain id_tracker 的 delta，`pending.merge(fresh)` 合进累积集。若累积集为空，只需 `publish_staged` 并 `rotate_cache_file_info` 就返回——说明只有 tracker 水位前进，没有实际点变化。否则用 `SortedSlice` 把删除与插入列表做成有序视图，依次传给 payload 存储、payload 索引与每个向量数据的 `live_reload`。全部成功后 `publish_staged` 让新插入对读者可见，清空 `pending_reload`，轮换缓存文件信息。

### 第五步：失败时保留旧段

`ReadOnlySegment` 层的失败处理靠 `pending_reload` 保留增量、组件原地不动。shard 层（`ReadOnlyEdgeShard::live_reload`）再做一层：`live_reload_impl` 拿 `live_reload_lock`，最多尝试 `MAX_ATTEMPTS` 次。一次 attempt 以某个清单快照为准，若中途段被 leader 移除，就重读清单确认并重试；若仍不收敛，打 warn 并返回 `LiveReloadOutcome::ManifestChanged`——shard 仍一致（每次 swap 都是原子的），只是没反映最新段，下次继续。文件拉不到的段跳过 reload、继续服务旧状态，下次重试；段 reload 失败但能重开的就原地重开。

### 第六步：水位与删除门控

带 waterline 的 follower 用 `live_reload_up_to` 传入水位，先把它抬到 state.highest 的最大值（低水位乱序到达不改变状态）。`finish_gated_reload` 在 reload 完整收敛后把 gate 抬到 waterline、移除清单里不再列出的段，再对每个段 `release_held_deletes(gate)`。删除门控保证「数据已到但删除未放行」的窗口里，读者不会看到被删的点突然消失而新点还没到——它把删除的可见性也绑定到水位，而不是绑定到本地文件变化。

### 第七步：写相位两形态如何分工

update-only 侧先跑 `LookupSegment` 读相位定位点，再按 `WriterIdTrackerState` 决定写相位：`Appendable` 态用 `AppendableSegment`，它带 `UpdateOnlyAppendableIdTracker` 能分配新行号；`DeleteOnly` 态用 `DeleteOnlySegment`，它带 `DeleteOnlyIdTrackerEnum` 只能给已有点打墓碑。两者都只在**一个批次**内存活，批次结束就丢弃——背后的 append-only 组件不跨调用保留状态。这就是「正在写入的段是 UpdateOnly 形态」的准确含义：它是批次的写视图，不是长期驻留的段。

### 第八步：在线换段对查询透明

优化器把新段文件写齐、图建好、版本文件落盘后，holder 原子替换段集合里的引用。查询方持有的是 `Arc` 指向的读视图，旧视图继续跑完，新查询从 holder 拿到新段的 Arc。换段不修改任何组件内容，只换引用；失败时 holder 不动，旧段继续承接查询。这与 `live_reload` 是两条互补路径：前者换「整段文件集合」的读取实现，后者在同一段内追赶增量。

<figure class="wiki-viz" data-viz="qdrant-readonly-updateonly-reload-fork" data-kind="flow-chart" data-title="live_reload 触发时机与失败回退分叉：新段文件就绪才热换、失败保留旧段"></figure>

## 一次操作里数据怎么变

看一次 follower 追赶 leader 的过程：

| 步 | leader 侧 | follower 侧 | 读者看到 |
|---|---|---|---|
| 0 | 段有 100 个点，图已建好 | 段以只读形态打开同一组文件 | 100 个点 |
| 1 | 追加 10 个点，flush 落盘 | 尚无感知 | 仍是 100 个点 |
| 2 | 段清单更新 | `live_preload` 探测到变化，staging 新文件 | 仍是 100 个点 |
| 3 | — | `live_reload` 排出 tracker 增量，合进 pending | 仍是 100 个点 |
| 4 | — | 增量扇出到 payload、向量、量化组件 | 仍是 100 个点（未 publish） |
| 5 | — | `publish_staged`、清空 pending、rotate 文件信息 | 110 个点 |
| 6 | 优化器换段，旧段被移除 | reload 检测到清单变化，换入新段引用 | 查询透明切到新段 |

第 4 到第 5 步之间是关键窗口：组件已经看到新数据，但 `publish_staged` 还没调用，读者仍看到旧集合。这个「先扇出、后发布」的顺序保证读者永远不会到达一个组件还服务不了的行号。

第 6 步的不同在于它换的不是增量而是整段。leader 把优化后的段写成一个新目录、更新清单；follower 的 reload 逐段比对清单，新段表现为「清单里有、holder 里没有」→ 加载并插入，旧段表现为「holder 里有、清单里没有」→ 移除。整个过程由 `live_reload_lock` 串行化，每次 swap 原子完成，读者要么看到旧段、要么看到新段，不会看到半装配状态。

两个方向的变化在一次 reload 里可以同时发生：某个段只是文件尾部追加了新行（走增量扇出），另一个段被整个替换成优化后的新目录（走清单 swap）。`live_reload_impl` 把这两类变化放在同一把锁下处理，所以读者不会观察到「一个段更新了、另一个段还没更新」的撕裂状态——整批 reload 要么全部完成、要么保留当前状态下次继续。

再往写相位看一次批次的生命周期：`LookupSegment` 先定位点，从 `WriterIdTrackerState` 得到该段是 `Appendable` 还是 `DeleteOnly`；前者开 `AppendableSegment` 分配新行号，后者开 `DeleteOnlySegment` 只打墓碑。批次结束两个写段都被丢弃，底层 append-only 组件不跨调用保留——这意味着下次更新又要重新走一遍读相位。用「每批次重新定位」换掉了「长期持有可变写句柄」的一致性负担。

## 关键取舍

### 取舍一：换整段 vs 原地改图

在可变 HNSW 图上写入要同步维护邻居表，代价高且难保证一致性。换段把复杂度转移到后台优化器，换来读侧不可变与写侧可追加的各自最优。代价是短时间内新旧两段同时驻留内存、查询要广播到多段——这是分段架构本来就承担的成本。

### 取舍二：`pending_reload` 累积 vs 失败即回滚

回滚一个已经 drain 的 tracker 增量很难（它不可重放），所以选择把增量累积起来等下次重试。代价是失败后 `pending_reload` 里可能堆着多批变更，下次 reload 一次性重放；收益是组件永远不会被留在漂移状态。

### 取舍三：探测跳过 vs 每次全量 reload

`live_preload` 用 `probe_committed` 与空 pending 判定「没变化」就跳过目录 LIST 与预取。代价是探测本身要读 tracker 的 committed 状态；收益是稳态下 reload 几乎零成本，只有 leader 真刷了数据才付全量代价。

### 取舍四：删除按水位门控 vs 按本地变化立即生效

`DeleteGating::Held` 把删除的可见性绑定到 leader 的持久化水位，而不是本地文件何时变化。代价是 follower 的删除可见可能滞后一拍；收益是「新数据已可见、删除还没放行」的窗口里查询结果自洽，不会出现点突然消失的抖动。

### 取舍五：读相位只开必要文件

`LookupSegment` 不打开索引类文件，更新路径在远程后端少拉数据。代价是同一段在读写两侧要维护两套组件形态；收益是更新延迟与网络传输都按「真正需要的字段」计费，这对 remote 场景是数量级的差别。

## 边界与常见误解

- **以为只读段和写入段是同一套组件。** 只读侧用 `ReadOnlyVectorData` 等只读形态，写侧 update-only 用 `LookupSegment` + `DeleteOnlySegment`/`AppendableSegment`，结构镜像但类型不同。
- **以为 `live_reload` 会重写向量数据。** 它只更新只读组件的打开句柄与缓存文件信息，磁盘上的文件由 leader 的 flush 写入；follower 侧换的是读取实现。
- **以为 reload 失败会让段不可用。** 失败时组件不动、`pending_reload` 保留增量，段继续用旧状态服务；shard 层最多重试若干次，不收敛也只是保留当前状态。
- **以为新插入在扇出到组件时立刻可见。** 必须先 `publish_staged`；在此之前读者看到的还是旧集合，这保证了行号可达性。
- **以为写相位的段长期驻留。** `DeleteOnlySegment` 与 `AppendableSegment` 为一个批次打开、随批次丢弃，底层 append-only 组件不跨调用保留状态。
- **以为 `DeleteOnlySegment` 能追加新行。** 它只带 `DeleteOnlyIdTrackerEnum`，只能打墓碑；能分配新行号的是 `AppendableSegment`。
- **以为 `LookupSegment` 会打开向量索引。** 它只开 id tracker、payload 存储与向量存储三类解析更新所需的文件，索引与量化文件在远程后端根本不拉取。
- **以为在线换段会打断正在跑的查询。** 换的是 holder 里的 Arc 引用，已克隆的旧读视图继续跑完，新查询看到新段——查询代码无需修改。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/segment/read_only/mod.rs` | `ReadOnlySegment` / `ReadOnlyVectorData` | 只读段字段与只读组件三件套 |
| `lib/segment/src/segment/read_only/mod.rs` | `pending_reload` / `reload_fs` | 失败回退增量与缓存文件系统 |
| `lib/segment/src/segment/read_only/live_reload.rs` | `live_preload` / `live_reload` | 探测、预取、扇出与发布的两步 reload |
| `lib/segment/src/segment/read_only/lifecycle.rs` | `open` / `open_gated` | 只读段的打开与删除门控 |
| `lib/segment/src/segment/update_only/mod.rs` | `LookupSegment` / `WriterIdTrackerState` | 读写两相位分工与 tracker 状态交接 |
| `lib/segment/src/segment/update_only/mod.rs` | `DeleteOnlySegment` / `AppendableSegment` | 只删与可追加两种写形态 |
| `lib/edge/src/read_only/live_reload.rs` | `LiveReloadOutcome` / `live_reload_impl` | shard 层热换、重试与水位门控 |
| `lib/segment/src/segment/read_only/read_entry.rs` | `ReadOnlySegment` / `is_proxy` | 只读段实现的读取 trait |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`lib/segment/src/segment/read_only/` 与 `update_only/` 给出只读与更新两种形态的完整实现。
- [Qdrant 文档：Architecture](https://qdrant.tech/documentation/concepts/architecture/)：段优化后转只读、以不可变替换承接查询的思路。
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：图结构为何需要冻结后批量构建，而非在线原地追加。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）的索引与堆表分离同样体现「不可变索引 + 可变写入」的思路，Qdrant 的两种形态给出五条工程启示：

1. **不可变结构换可预测读性能。** 图段冻结后查询路径稳定；agent 的索引一旦建好就应视为只读，增量写入走旁路结构，别在索引上原地更新。

2. **失败回退靠增量累积，不靠回滚。** `pending_reload` 把不可重放的增量留到下次合并重放。agent 的异步同步任务若消费了不可回退的状态，也要把未完成部分累积起来重试，而不是假装没发生过。

3. **先扇出后发布。** 组件全部更新完才 `publish_staged`，读者不会到达服务不了的行号。agent 更新多视图状态时应遵循同样的顺序：先准备、后原子切换可见性。

4. **只加载真正需要的字段。** `LookupSegment` 不拉索引文件，更新延迟按所需数据计费。agent 读外部资源时也应按需取字段，而不是整包拉取。

5. **删除可见性绑定到持久化水位。** `DeleteGating::Held` 让 follower 的删除不早于数据确认。agent 的缓存失效同样应绑定数据源的版本，避免「新数据已到、旧数据被删」的中间态被观察到。

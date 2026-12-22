---
project: qdrant
feature: indexing-optimizer-proxy-rebuild
title: IndexingOptimizer 建图优化：代理段背后的离线重建
page_type: feature
schema_version: 2
refs:
  - path: lib/shard/src/optimizers/indexing_optimizer.rs
    symbols: [IndexingOptimizer, is_optimization_required, plan_optimizations]
  - path: lib/shard/src/optimizers/segment_optimizer.rs
    symbols: [SegmentOptimizer, optimized_segment_builder, max_num_indexing_threads, OptimizationPlanner]
  - path: lib/shard/src/optimize.rs
    symbols: [execute_optimization, build_new_segment, optimize_segment_propagate_changes, finish_optimization, unwrap_proxy, OptimizationPaths]
  - path: lib/shard/src/proxy_segment/mod.rs
    symbols: [ProxySegment, UnsyncedProxySegment, finalize, propagate_to_wrapped]
  - path: lib/shard/src/segment_holder/proxy.rs
    symbols: [unproxy_segments]
  - path: lib/shard/src/segment_holder/mod.rs
    symbols: [SegmentHolder, swap_new, replace, register_segment_drop, sync_segment_manifest]
  - path: lib/segment/src/segment_constructor/segment_builder.rs
    symbols: [SegmentBuilder, update, build, update_quantization, populate_vector_storages]
  - path: lib/segment/src/types.rs
    symbols: [Indexes, HnswConfig]
  - path: lib/collection/src/update_workers/optimization_worker.rs
    symbols: [UpdateWorkers, launch_optimization, optimization_worker_fn]
---

# IndexingOptimizer 建图优化：代理段背后的离线重建

## 先讲个场景

一批不停追加的向量先把一个可写段喂大。查询仍能命中这些点，但每次都要扫原始向量空间；图还没建，加速的上限就摆在那里。不能把整个分片停下来：读者还在查，写者还在 upsert，甚至删除操作也正从正在复制的旧段上划过。把这些依赖全部停掉再建图，代价不是多花几秒，而是把一次后台维护变成业务停更。

Qdrant 把它当作一次段重建：先把原段从活动位置上换下，但外部仍看到同一个位置；再把活的向量与负载重排进新段，在新段上建立索引；最后只在一个短临界区内对齐最新变更并替换。这张页不重讲 HNSW 内部如何选邻居，而讲**谁决定该建、何时冻结、写去了哪里、以及凭什么可以把新段交给读者**。读者还会看到它怎样回应规模变化：阈值先让小数据继续直读，后台任务让图的构建与查询并行，结束时让代理退场而非让任何已完成的操作丢失。

## 一句话职责

`IndexingOptimizer` 计划哪些段应成为有索引或冷存储的形态；通用 `execute_optimization` 用代理、离线新段、增量追平与可恢复替换来实现，从而让建图是一份可发布的新文件集合，而不是在老段内存里硬改。

## 机制是什么

### 它负责判定，不负责重写全部算法

`IndexingOptimizer` 是选段策略。它的 `is_optimization_required` 查看每个稠密向量的 `is_indexed` 与有效存储字节数，比较索引阈值与内存映射阈值；无向量的索引状态、已冷存储或有意迁移的参数，也能成为候选。稀疏向量有自己的条件。具体新段的配置由 `optimized_segment_builder` 汇总后生成，真正创建、填数、建索引的是 `SegmentBuilder`。因此优化的单位是整段数据与元数据，不只是嵌入一个图文件。

### 阈值是有效字节，不是点数

`available_vectors_size_in_bytes` 累加段内**可供使用**的向量占据的空间；建新段时会把各输入段对同一个向量名的体积相加，取最大的一份作为 `maximal_vector_store_size_bytes`。这就是多命名向量共享阈值但不硬凑总截距的做法。低于阈值通常保留 `plain` 配置，而不是按请求的 HNSW 配置立刻在 Appendable 段里建图。高阈值意味着查询还在回退到逐点扫描。

### 代理不是一个第二份真实数据

`ProxySegment` 持有 `wrapped_segment`、`deleted_mask` 与 `pending_changes`，还保存版本和原配置。它给外面的读写接口提供一层可继续操作的视图：包装段冻结后，写路径把该写的变更落到配套可写段或变更记录里。代理记录删除、负载索引与向量名等变更，只有同步删标记后才可供模糊查询使用；构建中用 `UnsyncedProxySegment::finalize` 在持段集合写锁的时间点一拍完成，避免在冻住之前把新增偏移错误滤掉。

### 优化不需要独占整个写入系统

`execute_optimization` 先看段集合里是否已有**没有被优化的 appendable 段**。若没有，才 `create_temp_segment` 建额外写段，用 `factory.temp_segment(false)` 发一个初始不可加载的段，登记后补版本文件。若其他普通可写段还在，就共用它们承接迁移时的追加。代理与共同写段一起组成活动集合；这避免了每次建图都再造一套够大的写入通道。

## 数据结构长什么样

关键对象不是一个巨型状态变量，而是由内存索引和两份磁盘目录理解的。

- `SegmentHolder` 是活动段集合，维护 appendable 与 non-appendable 两类位置。`swap_new` 是一次持写锁的内存操作：为新段发 ID、插进去、移出旧 ID 并返回移出的 `LockedSegment`。`replace` 保留原来 ID，用来安装、回退代理。ID 和磁盘目录 UUID 是两层标识。
- `OptimizationPaths` 只有 `segments_path` 和 `temp_path`。前者是最终段目录的父目录，后者供 `SegmentBuilder` 暂放尚未发布的数据。目录路径的搬迁与活动集合的替换是两步；在版本文件落妥以前，新目录并不是一个被认可的可恢复段。
- `SegmentBuilder` 在 `update` 中先取各源的 ID 追踪器，由 `for_each_unique_point` 合成 `points_to_insert`，每条 `PointData` 同时带外部点 ID、来源段位置、源内部 ID、版本和排序值。外部 ID 让人看到的是同一条记录，内部 ID 却是某个段内的行号。新段按自己拥有的内部范围重挂映射；合并时要按版本决定旧副本或被删向量。
- 每个目标向量存储都把输入段的旧索引放入 `old_indices`，同时将源向量由 `merge_from` 拷入目标。不是把旧图当作可直接继承的目标索引：新顺序、新内部偏移和待迁入的数据要一起被解释。新图在目标内生成，旧图只随目标配置而输入建图逻辑。
- 输出是 `Segment`，其中有加载回来的 `vector_data`、`quantized_vectors`、`id_tracker` 与 `payload_index`。配置中的 `Indexes::Hnsw` 表示可选用近似图索引，`Indexes::Plain` 表示全扫，不要用“有某种 payload 索引”来替代这里的 `is_indexed` 判定。
- `finish_optimization` 拿到的 `applied_changes` 不是操作日志文件本身，而是离线追平阶段已处理过的 `ProxyChanges` 快照。它是下一轮差分排除的依据，防止把之前记过的一次删除又在最终段上处理一遍。
- `UnsyncedProxySegment` 是一项阶段性约束而不是另一个存储载体。它携带尚未快照的 `ProxySegment`，按类型要求只能通过 `finalize` 变成可用代理；`deleted_mask: Option<BitVec>` 在同步之前没有值，推迟使用这个读取边界。新代理的值还包含 `deleted_deferred_count`、`wrapped_config` 和独立 `pending_changes` 日志层。
- `NewSegmentToken` 是建段许可，不是点 ID。在建段时从 `temp_segment` 返回，允许把新段发到追写路径公开前先登记进段 manifest。它把“目录已经生成”和“后续允许向它路由写”分开，填写完段状态后才进入有写流量保护的阶段。
- 读图之后还有第三种“旧内容”：`OptimizationPlanner::scheduled` 里记的是待执行批次，`SegmentHolder.running_optimizations` 计的是可能正在写入新段的进行中批次。两者用来判断未来段数，却不能代替活动集合中实际的 `SegmentId` 查找及是否已包装的检查。
- 源码还携带阶段性控制：`OperationError::Cancelled`、`OperationDurationsAggregator` 与 `ProgressTracker`。取消能结束正在复制的长任务，进度能告诉维护者卡片挂在量化还是向量索引阶段，耗时统计是观测证据而非预设 SLA。

## 怎么实现的

### 1. 先挑最大的未建图段，再决定配谁

`plan_optimizations` 先把每个候选的**最大可用向量存储**大小作为排序键：需要优化的在 `unindexed`，已索引或已落到盘上的在 `indexed`，各按升序排列。它从 `unindexed.pop_back()` 取最大的。若 `planner.expected_segments_number()` 小于 `default_segments_number`，单独计划它，因为会新增一份图而整体段数还没够小；否则倾向于让一个批次至少替换两个旧段，以平衡建图期间追加通道的数量。先找最小的 unindexed：两张加起来严格小于 `max_segment_size_kb` 的阈值才合批；否则再找最小的 indexed，并排除自己，满足同一阈值才合批；都不行就仍优化一张最大者。

### 2. 计划是快照，执行仍须重查

`plan_optimizations` 遍历 optimizers 和 `planner.remaining()`，由 `planner.plan` 从剩余集里拿走已安排的 ID。同一轮不能让两个计划引用同一张代理，所以后续计划不会重取前面的段。`OptimizationPlanner::expected_segments_number` 计剩余、已排批次和正在运行的任务；它不是一定回来的产出保证，调度可能跳过，任务可能报错，但给下一轮提供了保守估计。真正执行时 `execute_optimization` 重新获取所有输入，若少了一张或已有 `Proxy`，返回零点结果。这样计划只是建议，不是隔空调用锁的令牌。

### 3. 新段配置由有效体积推导

`optimized_segment_builder` 只接受 input 为 `Original` 的段，累计每个向量名可用体积，计算是否跨过索引阈值、mmap 阈值。它总检查 `any_has_deferred`；有延迟点时即使未到字节门槛，仍选择 `indexed()`，否则这些点可能永远等不到图中 promotable 的出口。稠密配置随后按 `cold`/`cached` 与阈值决定部件放置，并在允许时采用单文件映射或内存映射。稀疏侧按新体积选 `MutableRam`、`Mmap` 或 `ImmutableRam`，并不按图的种类一概而论。最后交给 `SegmentBuilder::new(temp_path, …)`，设置首段建图后缓存处理等策略。

### 4. 建图阶段的三步耗时构成

`SegmentBuilder::update` 的工作是逐源去重并按需重排。对租户型 `defragment_keys` 先算哈希叠加的 `ordering`，若设了键则按它排序；每个目标向量存储调用 `merge_from` 返回的 `internal_range` 必须等于目标 ID 追踪器预留范围，不相等时直接报错。逐点再写负载索引，新目标没有延迟点却重复登记一个外部 ID 会进入去重断言分支。它把来源各段最大版本当新段版本的下界，为读可见性保留其次序。

`build_new_segment` 的缓慢部分分为复制与索引。`SegmentBuilder::update` 下存在段读锁，新段刚建立，读者看不见它，所以不用担心被它半成品读到。随后 `populate_vector_storages` 预热数据以配合 IO，再通过 `resource_budget.replace_with` 将 IO 配额换成 CPU 配额；这段转换不是把许可借出去当作空操作。`build` 在临时目录写 ID 映射与负载，建量化、稠密图与稀疏索引，写段状态，再 `rename_while_held` 移到最终 UUID 目录并重开。`ready=false` 时不写最终版本标记，是一份可加载的准备品，而不是按重启目录扫描就能发现的活动段。

### 5. 建完不等于冻结期间什么都没发生

`optimize_segment_propagate_changes` 先检查停止标志，再调用上面的构建，完成后取 `proxy_changes` 的快照。索引变化是否需要回放，由 `IndexChangeReplay::of` 依策略决定：旧式优化器若带完整 `payload_schema`，索引另行重建，所以跳过代理索引事件；没有该策略则需应用。`applied_changes.propagate` 把删点、向量与索引变化写进新段，期间代理仍服务写请求。新段此时能看见“旧数据 + 已追平变更”，可代理还保留同一批来源，所以某位读者尚未看到这次结果，不能把它当作一次已经原子发布的替换。

为什么删除要与新增变更分开处理？代理冻结期间，如果空写段或追加段仍可能变动，单靠复制旧段读到的是一幅旧画面。增量追平必须有最终冻住写入的窗口，才能得到确定的最终覆盖。该窗口内的无关更新只是暂等，不是等到整次 HNSW 构建才被放行。

### 6. 为什么几何图和量化是两件事

`build` 先算 `update_quantization`。它根据每个向量的配置判断，Appendable 段在非实验路径或量化算法不支持追加时跳过；非 Appendable 的量化存储是 `Immutable`，支持追加的才有 `Mutable` 路径。随后才进入 `build_vector_index`，传入目标数据与量化存储。图内可能通过码表示距离或候选，但这不等于把每根向量换成量化码。删除高占比也主要留下软删标记，除非正是优化器要重排段，否则旧行物理空间并不因点不可见就自动归还。

### 7. 必须在切换前完成的恢复标记

最终阶段 `finish_optimization` 通过 `upgradable_read`、`acquire_updates_lock` 与升级写锁，按固定锁序把更新登记、最终对账、持久化和切换串起来。它取得代理的最终 `proxy_changes`，减去已处理的 `applied_changes`；该减法只保留新到变更。`propagate` 后强制 `optimized_segment.flush(true)`，然后调用 `SegmentVersion::save`。注释把原因写得很明确：从切换开始代理离开活动集合，旧数据不能再充当可重启加载的来源；新段没有标记会被忽略或清理，删点游说回来。缓存持久性不只是提高性能。

### 8. 新内容起作用之后，旧内容的物理删除可以晚一点

`swap_new` 把新段装进去并移出代理，接着注册 `register_segment_drop`，用代理的 `persistent_version` 作为 WAL 确认上限，直到新段版本跨越持久化水位才释放数据。这条规则解决一个很具体的崩溃情形：删点已经以 CoW 方式改变内存，但新副本尚未全持久化，旧物理行必须留下，重启才能重放删点；不能先让 WAL 承认这些低版本变更，再把旧文件删除。没空清干净也不能靠重试慢慢补，`register_segment_drop` 在淡出代理时同步登记这个锁点。

### 9. 回退是带数据的回退，不是只回退指针

构建与收尾返回 Err，常规恢复调 `unwrap_proxy`，即 `SegmentHolder::unproxy_segments`。第一阶段读原段上继续串行传播，更新锁未拿；第二阶段拿更新锁后传播最后一小段差分，再升级段集合写锁，用原 `wrapped_segment` 替换代理。代价重的传播不一直握锁，但最终必须补出这个窄窗口。如果这个补传也失败，它不替换代理，直接保留自建代理层，否则已确认的删除会跟旧副本一起复活。源码还隐含一个更细的测试分支：收尾调用若已越过 `swap_new`，新段实际已披露，恢复时看到 Source 而非 Proxy 会跳过它，不会假装老段仍然是活动真相。

## 一次操作里数据怎么变

假设一个 appendable 源段 S 虽有候选，但数量仍少；另一个超过阈值的 plain 段 P 正在成为本批对象。续写业务已流入另一个 appendable 段，故这轮没有创建额外的写段。此时更新一下原有删除比例并不会改变正在复制的 P：它已经冻结，删除进入代理。以下轨迹记的是两张不同目标的变更，而非把批次的所有段都混成一个庞大的新段。

1. 先把 P 配置变成含 HNSW 的目标配置。`update` 只为活跃点分配新的内部位置；若它原有软删位，活点不能带着旧位置继续进新图。新增的 T 是 P 冻结前最后写入的活点，随冻结画面被读到。正在代理服务下的新 T 同时能在临时写段找到，只有这个继续有效的记录可以返回。
2. `build` 先写量化、ID 与属性结构，在图的构建过程中 `old_indices` 传递旧索引以参与对应逻辑；最终磁盘上有目标自己写出的近似图与向量文件。此时新图里没有后来才在代理收到的删 P 指令，所以它还不是服务读者的索引。后台构建让访问代理，两者同时查：代理的原段投影是旧图视角，配套增量是较新的记录。
3. 构建结束，追平阶段把第一批删除写入新段。代理仍发布原层次的视图；正在写入的其他段继续接新操作。新段图里保留着刚删掉的行到下一次整理前仍是物理存在，不等于在读接口上可见。
4. 最后一小批更新在收尾中同步，随后写新状态、刷盘、保存版本。源目录、配额、临时派生的写段都在准备；此刻活动索引仍然是代理。原子的是后面短暂切换的视图，而不是所有构建耗时。
5. `swap_new` 后读者走到新段；此前旧代理退场。旧数据按 flush 水位延迟删除，代理记录的 WAL 承认上限交给段集合，直到新段版本已被确认持久。一次崩溃会让重启器依据持久标记和重放处理；不意味着刚做的变换在没有任何日志时也能恢复回来。

如果要修改本页图示里的概率、耗时或回收百分比，应把它们视为解释用参数。源码没有承诺生产环境快多少，也没有允许凭小样本得出每次建图约有相同收益。

<figure class="wiki-viz" data-viz="qdrant-index-rebuild-sequence" data-kind="sequence-diagram" data-title="冻住原段：代理承接更新，最终切到有图的新段"></figure>

## 关键取舍

1. **用一次构建换长期不扫。** 图可把很多比较压成邻接搜索，但必须接受建图时间、额外空间和可能出现的近似误差。小段基数太小，维护图可能比扫原始向量更贵，所以有阈值而不是一律建图。
2. **复制出另一个可用段，避免修改在线段。** 这天然保留一个能回退的发布源，也让代理能把新写分开；代价是两套文件并存期间磁盘需求接近附加上整份结构。不能把“旧段学前缀”误读成“永远不会多占空间”。
3. **用锁换一致，用离线追平缩短锁的时长。** 大块处理不拿更新排他锁，小段对齐才冻结。锁变短并未让并发消失，最终追平太长、传播失败或事实不满足时仍需明确补救。
4. **CPU 与 IO 许可分离有助于避免两类峰值重叠。** 预热阶段偏 IO、建图偏计算，借同一批建图资源控制并发。它约束的是资源占用，不会承诺后台构建延时绝对为零。
5. **删除有读可见与磁盘回收两个时刻。** 代理字段与图内软标记立即改变查询视图；旧文件、旧向量行要等新段被承认及清理条件满足才消失。二者故意分开，才有失败回退与 WAL 重放的安全余量。

## 边界与常见误解

- **不是“所有未建图段都会被一起并成一张图”。** 配额、剩余段数与是否可加两项决定合批；阈值严格比较。未满足就单段，或同批另一张也未建图的段。
- **不是点数小于阈值就绝不建图。** `any_has_deferred` 可强制建图以解除延迟。实际的阈值字段单位是 KB，源码用 `BYTES_IN_KB` 换算，字节乘算用了饱和处理。常见数字是默认配置的例子，不是本页假设数据的绝对性能。
- **不是“代理段自己拷一份完整搜索数据”。** 代理依赖其包装的只读段、写入承接与变化记录；`finalize` 前它不能直接安装发布，否则删除位图的范围和安全无法保证。
- **不是一边建图一边把每次写都迁进未完成的图。** 构建读取冻结快照；变化另走代理层，完成后才追平。追平到一半不意味着外部已经看见切换。
- **不是内存写进去就算持久。** 收尾追平后强制 flush、再保存版本、注册旧数据删除的承认上限，各有次序。任意去掉一个就可能在旧副本还在、新副本又被忽略的重启窗口里制造不可见释放。
- **不是所有建图都是 HNSW。** 还有稠密命名向量、稀疏索引混合与旧迭代构造器。样例索引节点是行为示意，具体实现路径和文件名要与目标配置对照。

## 源码落点

- `lib/shard/src/optimizers/indexing_optimizer.rs`：`is_optimization_required`、`plan_optimizations` 的条件与合批。
- `lib/shard/src/optimizers/segment_optimizer.rs`：`optimized_segment_builder`、`OptimizationPlanner`、`max_num_indexing_threads`。
- `lib/shard/src/optimize.rs`：`execute_optimization`、`build_new_segment`、`finish_optimization`、`unwrap_proxy`。
- `lib/shard/src/proxy_segment/mod.rs` 与 `segment_holder/proxy.rs`：冻结位图、变化记录、回退时的两阶段传播。
- `lib/segment/src/segment_constructor/segment_builder.rs`：`update`、量化与索引构建、最终目录搬迁。
- `lib/collection/src/update_workers/optimization_worker.rs`：规划、开始与失败上报、召回完成后的再次检查。

## 参考

- [Qdrant：Optimizer 配置](https://qdrant.tech/documentation/guides/optimize/)
- [Qdrant 上游源码](https://github.com/qdrant/qdrant)：本页起作用的三个边界是 `IndexingOptimizer`、`OptimizationStrategy` 与 `SegmentHolder`，分别回答为什么建、建什么与如何公开。

## 与主核 / AI 的关系

主核是数据与机制真相：点版本、内部偏移、段发布、持久化边界都在这里。AI 应用把它当作可检索记忆时，依赖的是最终暴露的检索结果，而不是某个尚未收敛的构建临时文件；需要时可以把数据带入模型上下文，也可以在本地运行。RAG 不负责选择伺机建图的机器，索引优化器也不负责判断一段文本该不该进知识库。理解这层，就不会把“查得快了”误当作向量语义变了，或把后台维护误认为模型训练。

<figure class="wiki-viz" data-viz="qdrant-index-rebuild-steps" data-kind="step-machine" data-title="一次建图优化：从冻结到替换，错误回到哪里"></figure>

<figure class="wiki-viz" data-viz="qdrant-index-rebuild-fork" data-kind="flow-chart" data-title="同一批段：候选、体积和并发如何决定是否建图"></figure>

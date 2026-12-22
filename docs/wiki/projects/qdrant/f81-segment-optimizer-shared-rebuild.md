---
project: qdrant
feature: segment-optimizer-shared-rebuild
title: SegmentOptimizer 公共骨架：选段各有政策，建段与交接共用一条管线
page_type: feature
schema_version: 2
refs:
  - path: lib/shard/src/optimizers/segment_optimizer.rs
    symbols: [SegmentOptimizer, optimized_segment_builder, temp_segment, optimize]
  - path: lib/shard/src/optimize.rs
    symbols: [execute_optimization, optimize_segment_propagate_changes, finish_optimization, unwrap_proxy]
  - path: lib/segment/src/segment_constructor/segment_builder.rs
    symbols: [SegmentBuilder, update, build, populate_vector_storages]
  - path: lib/collection/src/optimizers_builder.rs
    symbols: [build_optimizers, build_segment_optimizer_config]
  - path: lib/shard/src/optimizers/indexing_optimizer.rs
    symbols: [IndexingOptimizer, is_optimization_required]
  - path: lib/shard/src/optimizers/merge_optimizer.rs
    symbols: [MergeOptimizer, plan_optimizations]
  - path: lib/shard/src/optimizers/vacuum_optimizer.rs
    symbols: [VacuumOptimizer, plan_optimizations]
  - path: lib/shard/src/optimizers/config_mismatch_optimizer.rs
    symbols: [ConfigMismatchOptimizer, has_config_mismatch]
  - path: lib/shard/src/segment_holder/proxy.rs
    symbols: [unproxy_segments]
  - path: lib/segment/src/pending_changes/proxy_changes.rs
    symbols: [ProxyChanges, exclude_applied]
---

# SegmentOptimizer 公共骨架：选段各有政策，建段与交接共用一条管线

## 先讲个场景

同一分片中有几张普通段：一张的增长已经需要 HNSW，一张删除比例变高，两张被 MergeOptimizer 排进同一个候选批。还有一张在后台配置发生漂移。四个优化器面对不同的目标，它们不能各自写一套复制、重排、加锁、崩溃处理与旧段回收代码，否则某个索引建好却没有持久化、某条删除被复制后又被旧副本带回等细节，都要在四个地方修正。

共用骨架也不等于四个优化器只剩一份实现。一个索引优化器通常处理一张大小或索引形态合适的来源，合批器把多个段汇聚成一次输出；真空器保留活点并处理删除；配置漂移器把目标更新为当前策略。它们通过 `SegmentOptimizer` 接上公共流程，核心共用的是从“若干原段组成一个新段”到安全换出旧视图的承办机制。

## 一句话职责

`SegmentOptimizer` 将选段政策、目标段配置和共用构建管线连接起来；公共 `SegmentBuilder` 与 `execute_optimization` 完成点数据重建、索引装配、代理变更追平和发布，不从优化器名字猜该搬哪些点或必须建什么索引。

## 机制是什么

### 两个角色：政策提供者与执行策略

具体优化器实现 `SegmentOptimizer`，提供 `plan_optimizations`、目标配置、阈值、路径和统计对象。`ShardOptimizationStrategy` 只持有这个优化器的共享引用，把它转成执行层使用的 `OptimizationStrategy`。因此索引、清理、合并等入口都可以调用同一种 optimize，而构建器接收的还是每个入口提供的目标结构，不是一套为了合批悄悄关掉所有索引的固定模板。

### 叠层处理演进：断言准备的是源，不变的旧值不混入业务结果

公共流程需要普通来源段、隔离变更的保护层、携带新内部偏移的目标段和最后的活动状态。代理不是未来输出的预写稿，目标 builder 也不是可直接发布的旧物。调用方给出任务、目标配置和资源，执行层在公开步骤里管理这些区别。

### 可连续观察的是结果，骨架提供一致性路径

建段期间旧代理继续服务读写。新段已有向量存储、索引与追踪器时还没有版本确认；完成前方再吸收代理上的短窗口变化，强制刷盘与保存版本，再换出旧视图。架构复用是为了集中处理协议，而不是让每类优化器都自证原子性。

## 数据结构长什么样

- 预检统计是临时量，将每个来源目录的 `dir_disk_size` 相加得到 `space_occupied`，需求估计 `space_needed` 是它的两倍。源码借这个粗略门槛检查临时盘是否明显放不下，并非对索引、图、量化、CoW 与复制后压缩收益的精确大小模型。遇到某个目录读取错误，`and_then` 让统计结果成为空值，检查记警告后尝试；它比拒绝启动更保守，却也可能将失败延迟到实际构建。配额还有持续更新用途，这里只是预查而非替所有写请求作统一磁盘审批。
- `build_new_segment` 的收集器是 `HashSet<PayloadKeyType>`，退出前包成具体的去重整排列表；代理原本对点输入和索引分别记录，不会把变更清单当作要复制的一列普通数据。它先从输入索引定位租户字段，构建对象再对该字段排序。点集合的稳定身份、当前内容与排序线索来自不同部件；并非只搬一条向量数组，ID 映射或标记信息却可以忽略。若某向量缺失、图无法重建或出错，过滤-修改路径会叠加这些日志，需要确认最后更新没丢。
- `ShardOptimizationStrategy` 的 `payload_schema()` 返回目标明确要求的索引集合时，慢阶段里的代理建立/移除意图只用于重整，不用它反覆覆盖新方案；发布前仍须追平点删除与其它变更。若策略不供固定集合，变更指针需在复制时加入目标。原始代理的缓冲日志负责把它未被复制前后对齐，而新段中的局部索引实在装配步骤写出；恢复时必须把删点与索引意图写回源，而不能仅拆掉代理返回旧对象就当作无变化。
- 持久接口的调用方不拥有是否存好版本的自由。`SegmentBuilder::build(..., ready: bool, ...)` 的源实现可传 `true` 保存版本；优化路径明确传 `false`，因此返回的尚在运行的对象为了完成未传似代理更新而不自动带合格版本。`finish_optimization` 追平、强刷并 `SegmentVersion::save` 后才满足可加载条件。任务返回非零不是新代际的业务序号；版本、目录 UUID 和由 `swap_new` 重新分配的 holder ID 应分别看。
- `SegmentOptimizer` 的必选接口是 `name`、`segments_path`、`temp_path`、`segment_optimizer_config`、`hnsw_global_config`、`threshold_config`、`plan_optimizations` 和 `get_telemetry_counter`。默认 `num_indexing_threads` 由 `max_num_indexing_threads` 取各命名向量的有效设置，不能用一个全局线程数字代替每次作业的需求。默认 `temp_segment` 使用目标配置的 `plain_segment_config`，构建一个临时可追加段并返回 `NewSegmentToken`。类型对象不实现 Clone 承接整个任务；执行中用共享引用把所需配置和策略带进后台作业。
- `SegmentOptimizerConfig` 是建新段所需的冻结目标。它装 `dense_vectors`、`sparse_vectors`、`payload_schema`、`payload_storage_type`、`id_tracker_memory`、`cache_after_build` 和可选的 `live_vector_names`。前后两种视图有不同用途：套用目标要稳定一跳构建，新命名的向量竞争需再查活 schema。`plain()`、`indexed()` 是配置里能定形的部件选项，目标输入字节量、阈值和延迟点还决定最终 builder 对每个向量采用哪一个。
- `SegmentBuilder` 的临时目录里放临时 ID 追踪器、payload 存储、同名但分别建目录的向量存储、索引、量化及字段索引。它保留 `version`、`old_indices`、`defragment_keys`、`indexed_fields`、`live_vector_names` 等工作状态；`old_indices` 是重建时可用的来源对象，不是要让它原地变旧索引的指针。最终实例化键控对象由部件读取与写入负责；`build` 消费这些工作对象并产出 `Segment`。
- `OptimizationResult` 当前只有 `points_count`。构建期间的工作集合包括多个 `LockedSegment` 来源与代理、`ProxyChanges`、`SegmentBuilder`、一个输出段和 `OptimizationPaths`。`OptimizationPaths` 仅提供 `segments_path` 与 `temp_path`；它不是持久化计划，也不是一条段版本号。段目录 UUID、holder 内的 `SegmentId` 和点内部 offset 分属不同编号系统。
- `ProxyChanges` 存 `deleted_points`、`index_changes`、`vector_name_changes`。删除项带 `local_version` 与 `operation_version`，索引有 `Create`、`Delete`、`DeleteIfIncompatible` 的变化类型；`ProxyIndexChange` 的版本用来排序，不能把一条命名向量意图与一条具体点删除混为同一摘要。多代理的变化可 `merge`，最后追平用 `exclude_applied` 扣掉慢阶段已做过项，重改同键的更新版本仍需单独传播。

## 怎么实现的

### 1. 四个具体优化器把不同问题接到同一 trait

`IndexingOptimizer::is_optimization_required` 看同名向量的可用体积，检查未索引段的索引阈值、冷盘或 mmap 策略与延迟点；它还能安排未索引或卡在非紧凑形态的段优化，不限于把 Plain 换为 HNSW。`MergeOptimizer` 输出多个 `SegmentId` 的批，计划源自剩余候选和体积预算。`VacuumOptimizer` 对单张段的点级与索引级删除比作评价并排序。`ConfigMismatchOptimizer` 只据现行结构、实际内存位置与目标字段差别提报。`build_optimizers` 将四个实现实例都接入。各自不需重写构建、替换和代理释放。不同实现共用基础，不意味着它们同时争抢一个候选段。

### 2. 政策提供目标，通用入口把消费计划交给执行层

`SegmentOptimizer::optimize` 以 `OptimizationPaths` 复制路径并构造 `ShardOptimizationStrategy`，传入名字、来源 ID、输出 UUID、延迟点标记和其他运行参数调用 `execute_optimization`。`ShardOptimizationStrategy` 的四个决策入口分别转调 `optimized_segment_builder`、`temp_segment`、`live_vector_names` 和 `payload_schema`。构建器的形态与实时命名集合检查由优化器指定；基于原段创建与代理对位的执行协议由 shard 公共代码掌握，不是把 SegmentBuilder 的每一步写成各优化器自己的闭包。

### 3. 目标不是由优化器名字决定，而是输入总量与标记计算

`optimized_segment_builder` 遍历来源，按向量名累计 `available_vectors_size_in_bytes`，并记 `any_has_deferred`。最大一项同名累计体积达到索引阈值，或来源含延迟点，就进入带索引目标分支。达到 mmap 阈值时，默认冷布局或有相应冷放置要求可令存储采用 `Mmap`；单文件 mmap 等功能旗标与实际 `Memory` 要求影响其他内存放置。`plain()` 对稠密向量选择 Plain，对可支持的量化可能仍保留可追加形式；零量化与关索引并不由函数名直接断言。

### 4. 新段部件在临时目录生成，输入不与输出共用映射

`SegmentBuilder::new` 创建临时目录，再按 `SegmentConfig` 开临时 ID 追踪器、负载与向量存储，记录每向量旧索引供构建读取。新段的普通存储不依原段路径命名来定位行，量化由 `update_quantization` 写入新目标，字段索引在自己的构建阶段装配。`populate_vector_storages` 预热各向量存储，准备从 I/O 复制转向 CPU 计算。源码把“新段能搜索”与“写入已完成图、量化、字段索引及版本持久化”分开，所以不能把最先写好的向量文件当作执行完成。

### 5. 从唯一外部 ID 汇出目标点表，版本决定输赢

`SegmentBuilder::update` 用 `for_each_unique_point` 遍历多个来源追踪器，汇成 `PointData` 的外部 ID、源序号、源内部偏移、版本和局部排序。同一外部 ID 取最高版本，赢家若为 tombstone就不成为目标活点；缺失的数据不能凭空补。重组内部行从当前 builder 的可用数量开始计算连续范围；每个目标向量存储用这段范围写入，其它部件须依赖同一输出偏移。不能把移端近邻或单段内位置原样抄到不同目标的映射里。

### 6. 命名向量检查允许剪掉历史名，遇到未知新名必须停

`update` 看到源有、目标无的向量名时，不一律取舍。`live_vector_names` 确认它已经从集合删掉，旧数据仍残留则可剪枝；若仍在实时 schema，意味着旧配置优化器对上并发新建命名向量，应返回 `OperationError::cancelled` 等待新配置。目标有而源缺失也会取消，因为更可能是发生删除而非所供数据都具备该向量。实时集合状态没有接入时，源码保守取消，不沿缺失源当作无错误。这种可重试取消由 worker 与 tracker 识别，构建器提供判断证据，不靠重跑同任务碰运气。

### 7. 负载重排服务 I/O 局部性，不替查询过滤正确性

`build_new_segment` 从来源的有效租户字段索引收集 `defragmentation_keys`，经 `set_defragment_keys` 交给独立构建。如果设置了键，`update` 从现有字段索引的数值或哈希得到加权排序值，对目标点顺序以该值排序，再重排目标内部偏移。近似哈希或无序枚举不构成严格等价租户的查询合同，它用于减少随机磁盘访问；主键仍用于正确查回，删除标记基于版本身份。合批、建图和真空都能复用这项优化，但字段组合的权重和方法不能替代策略校验。

### 8. 字段索引是重建任务的一部分，与点变更是两本账

`build_new_segment` 在复制点之后读取代理索引变化，以 `Create`、`Delete`、`DeleteIfIncompatible` 改动 builder 的 indexed_fields；即使索引只用于重整，也需反映期间变更。若策略给了 `payload_schema`，它用 `set_indexed_fields` 替换收集方案，之后慢阶段从代理重放索引变更时可 `Skip`，避免旧计划覆盖明确的当前目标。构造阶段的 `build` 才按 indexed_fields 真正调用 `set_indexed`，生成字段索引并结束其临时写入，因而删除一个索引从代理意图变成目标产物还需整个流程交付。

### 9. 先准备写承接，再在同一写锁下让代理替代来源

`execute_optimization` 先检验目标 ID 都存在且是 `Original`、没有已被别的优化代理包住，随后 `check_segments_size` 以现有目录表和临时盘空间做明显不足的预检查；统计不到大小会记日志而后尝试，不是吞吐估计。它检查除所选输入外是否有另张 appendable 段；没有则创建独立 COW 写入段，登记 manifest、保存版本，最终把它注册在 holder。`UnsyncedProxySegment` 先建隔离对象，在冻结来源及挂 locked proxy 时才 `finalize` 删除位图，避免并发写同时在冻结窗口漏画位。临时签名和旧位置回收均需保持到确认。

### 10. 慢路径做体量工作，快路径决定一致转换

`optimize_segment_propagate_changes` 在来源已隔离的情况下调用 `build_new_segment`、追平主量快照后返回 `(optimized_segment, applied_changes)`。`finish_optimization` 再取得 updatable holder 与更新的互斥锁，补一次代理差分，确认当前更新窗口。它把追平成功的数据强刷，再 `SegmentVersion::save` 保存加载资格，随后 `swap_new` 用新段替换若干代理 ID。完成前的持久化命令不是装饰：已确认 WAL 的变更不会因重启再靠回放补到唯一新家，漏写新文件可能直接让数据消失。

### 11. 刷盘和清单通过，新段发布才能让旧副本退出服务

最后把替换下来的代理原样交给 `register_segment_drop`，每个动作用输出段版本作 `ready_at`、原代理持久版本作 `ack_pin`，让刷盘水位覆盖才释放其数据。旧段仍可能涉及 COW 搬出的文件或待重放所在分区，必须等可推进版本过门槛。若删除返回 `StillInUse`，回收句柄交回等待下轮；返回失败则不能偷偷放出被保护对象。`sync_segment_manifest` 要在回收旧目录前跟上；延迟点有清单时，按批去重移除旧可见版本，必要时减少跨层重复视图。没有立即消失的旧版本号，不等于点数据依然合法。

### 12. 失败恢复与“已发布之后的错误”须分开

构建返回错误时，若为取消，先处理尚未发布的目标目录，再 `unwrap_proxy` 做源头恢复。 `unproxy_segments` 先传播代理附加行为，并在更新锁下再次传播最后差分，才能改回原始段；传播失败就保留代理，不能把仍只在代理中的删点丢掉。更新搬写回来的主要工作在宽松锁下，最后短临界段保证差分完整。其他非取消错误可能来自发布之后，源码明确不把那些已活动目标当孤儿来删，否则会误伤真实可见段。回收失败亦不意味着重新把已换出的代理当成旧正常来源。

### 13. 目标被交回集合之后，资源与状态还有一个收尾

`finish_optimization` 返回新段可用点数，不是业务写入事务的承诺计数；`running_optimizations` 计数句柄在 execute 成功返回时 drop，后台 tracker 则分别记录实际完成、取消与错误。CPU 许可在 builder 构造与索引装配后释放，页面和数据没有随资源预算消耗而变少。目标导入 ID、可供查询或写的最新地址都由新段对象一起接管，不要人为把公共管线压成“原目录 rename 成为新段”或“每个点独立加锁迁移”，它们不是这里的机制。

## 一次操作里数据怎么变

- 假设只有源段 C1：外部 ID `a` 的内部偏移 0，`b` 的内部偏移 1，均带原向量；两者不表示相邻外部 ID 必须占据相邻行。这里以选一张来源的单输入优化为例，目标暂定为有量化需求的 HNSW 形态；如果来源是一批，公共输出仍只能有一份追踪器和一个重排后的新行号表。这个具体例子不假设优化一定会改变段数，也不以目录存在证明某个版本已被服务见证。操作的观察点是复制之前、写隔离窗口、加载最终数据与持久回收。

1. **来源 C1 被代理保护。** 第一轮读取还在原段。后台准备写容量，再以 Proxy 在原 holder ID 处接下读与写；搬移正在读的旧点与输入容量不因新写而改变。靠近发布前，新增的一条 `b` 删除只写进代理和其隔离状态，旧点的可见性仍按版本解释。
2. **新 builder 先复制评估后的点表。** C1 的源偏移经过重排成为输出暂存位置，本例暂留 `a`，`b` 等待后续在代理里发生的删点。`vector_data` 按目标配置重新写入，并向不同索引生成器提供同一个输出内部行。目录暂存在 temp_path 中独立创建，旧图不直接成为新段目标。
3. **装配阶段构建目标形态。** 选中的 HNSW 或普通扫描、量化、稀疏索引与负载索引各按目标要求执行。全量复制已完成不代表这里结束。主量追平后再冻结更新补少量变化，包括本例代理上的 `b` 删除；强制刷盘且保存新版本，让未来加载的新状态也保留删除。若量化初始化失败或构建被取消，还在临时段或目标候选中但未发布，不会直接清除源代理里的删除。完成处理的结果是新读取应解析到一致的点身份和向量，不是让删除后的值作为另一个对象靠“少搜一次”被忽略。
4. **返回应用层的是替代结果。** 发布把 C1 Proxy 替成新段，随后代理原文件留到新段版本刷盘水位覆盖及可回收时。业务点 `b` 不能因仅找到旧源副本便被恢复，`a` 的向量、ID 和负载应同属新内部行。下一个优化器看见的是已替换活动段，而不是继续重建原 C1。

<figure class="wiki-viz" data-viz="qdrant-builder-vacuum-diff" data-kind="state-diff" data-title="同一输入段：建图换出新结构，清理留下活点新布局"></figure>

## 关键取舍

1. **共用行为放进管线，优化政策可独立演化。** 新策略主要实现选段、目标形态和阈值；代理、构建、恢复由公共实现承接。代价是具体优化器仍需理解通用目标策略会如何改变输出，不能只看名字推测产物形态。
2. **慢构建不长期拦截前台更新。** 旧代理保持读写，最终发布只需阻挡很短的变更窗口。代价是必须准备写承接、记录代理删除及其他变化，释放也要后置，工程正确性依赖多个条件而不是一个重命名。
3. **为随机盘读取质量重新布局，不重写业务身份。** 合批和单段重建都可利用租户字段排序，输出偏移全新计算，外部 ID 和版本仍保持语义。代价是没有某字段索引时不能凭空加速局部性，也不能把近似排序等同管理员定义的分区约束。
4. **构建少了即时可见的危险，但需要持久门槛。** 目标先写入，最终保存版本再换入，旧段回收晚于水位；这主要保全一致恢复。代价是暂存和新旧同时存在加重磁盘使用，清理吞吐可能是延迟动作，不能假定上一步结束就能回收空间。

## 边界与常见误解

- **不是说所有名称像“优化”的任务都必然增删同一类数据。** 公共入口用同一 `SegmentBuilder`，但具体优化器提供目标和候选政策，哪些来源合并、是否保留、图有无及权重都由配置与状态决定；`IndexingOptimizer` 可能同时整理老删除、合段或承载新写。
- **不是说新建可写段就是额外的一项输出数据。** 当原优化占用可追加来源且无其它可写段，会先准备 COW 未来写入段。它是为了保证原段复制时仍能继续写入；仅算 `points_count` 不揭示它的存在，段数量预算和刷盘还要单独核对。
- **不是拿实时 schema 去凭直觉剪掉所有目标没有的列。** 删除命名向量后可清残留；还在活 schema 的未知源列意味着并发创建风险，必须取消重试。反过来缺源列也需保守，绝不能把缺失当作空向量径直写进目标。
- **不是 `swap_new` 或新目录出现就已经清掉旧数据。** 换出代理后注册后置释放与原持久版本上限，让刷盘覆盖，旧目录仍可能为恢复所用。目标版本可加载发生在换入前，内存可见与磁盘旧数据清除是两个不同的时点。
- **不是错误都回滚同一个界面。** 发布前的取消通常会恢复代理到原来源；cancel 很接近、复制或发布后又要看具体错误，源码为取消清理孤儿，而其它发布后错误可能已留下有效活动新段。不能要求一次恢复动作在对象已可见之后仍能无损失地回旧路径。

## 源码落点

- `lib/shard/src/optimizers/segment_optimizer.rs`：trait、优化策略适配、按总量构造目标段与公共 optimize。
- `lib/shard/src/optimize.rs`：原段检查、COW 与代理、慢追平、版本保存、替换、后置释放和恢复。
- `lib/segment/src/segment_constructor/segment_builder.rs`：临时建段、唯一外部 ID 与行号、命名向量、索引装配与加载。
- `lib/shard/src/segment_holder/proxy.rs`、`lib/segment/src/pending_changes/proxy_changes.rs`：两次恢复传播、更新版本差异与变更数据。
- `lib/shard/src/optimizers/` 与 `lib/collection/src/optimizers_builder.rs`：具体优化器选段与共享配置组装。

## 参考

- [Qdrant：优化器配置](https://qdrant.tech/documentation/guides/optimize/)：解释面向用户的优化阈值和写入行为。
- [Qdrant：源代码仓库](https://github.com/qdrant/qdrant)：各优化器的政策与公用构建执行分层定义于此版本。

## 与主核 / AI 的关系

AI 搜索常同时改变分块、嵌入模型与过滤条件，若每次都从离线库重建，检索会中断；若边搜边修改原文件，旧索引会混入不同版本。Qdrant 共享骨架的价值是把慢重建与可见切换分开，以保存更新和旧副本协议守住用户语义。主核可复用这种“政策与替换机制分离”的设计：调整索引或质量档位是政策，如何避免读漏和确认持久化是核心服务；测试也应对一个外部 ID 的最终可见性验收，而不只比较某个构建函数成功返回。

<figure class="wiki-viz" data-viz="qdrant-builder-shared-layers" data-kind="arch-layers" data-title="优化器共用建段骨架：政策在上，部件与交付契约在下"></figure>

<figure class="wiki-viz" data-viz="qdrant-builder-commit-steps" data-kind="step-machine" data-title="统一骨架六步：准备来源到安全释放，恢复是旁路"></figure>

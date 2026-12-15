---
project: milvus
feature: growing-vector-index
title: KnowhereGrowingVectorIndex：增量段的内存索引
page_type: feature
schema_version: 2
refs:
  - path: internal/core/src/index/growing/KnowhereGrowingVectorIndex.h
    symbols: [KnowhereGrowingVectorIndex, IAppendable, TryBuildAccepted, BuildFromSource, AddFromSource, PublishAccepted, PublishPoison, accepted_row_end_, accepted_physical_count_, built_, publication_pending_]
  - path: internal/core/src/index/growing/KnowhereGrowingVectorIndex.cpp
    symbols: [CommitIfNeeded, Flush, Append, CreateEngine, BuildConfig, MaterializeValidity, WithSourceRows, AddBatch, RethrowIfPoisoned, PublishAccepted]
  - path: internal/core/src/index/growing/GrowingVectorSource.h
    symbols: [GrowingVectorSource, ContiguousRows, CopyRows, Row]
  - path: internal/core/src/common/GrowingOffsetMapping.h
    symbols: [GrowingOffsetMapping, ValidCountBelow, GetPhysicalToLogicalIds, GetLogicalOffset]
  - path: internal/core/src/index/contracts/growing/IGrowingIndex.h
    symbols: [IGrowingIndex, IAppendable, VectorBatch, PublishSnapshot, PinSnapshot, snapshot_]
  - path: internal/core/src/query/SearchOnGrowing.cpp
    symbols: [SearchOnGrowing, PinGrowingIndex, CoveredRowEnd, SearchOnIndex, used_interim_index_, plan_bound, index_covers_query, BruteForceSearch]
---

# KnowhereGrowingVectorIndex：增量段的内存索引

## 先讲个场景

用户往 Milvus 写入一批向量，数据先落进一个 growing 段，这个段还在不断被追加。如果每次查询都得把这批向量从头到尾暴力扫一遍做精确距离计算，写入越久、段越大，查询就越慢——可这段数据还没封存，还不能建正式的落盘索引。Milvus 的解法是给 growing 段配一份「临时索引」`KnowhereGrowingVectorIndex`：写入过程里它悄悄把已攒够的向量喂进一个 Knowhere 内核节点，让增量搜索走近似最近邻而不是全扫；只有末尾那一小撮还没进内核的尾行，查询时补一段暴力扫。等段封存，这份内存索引就让位给正式的 sealed 索引。

这页按 `KnowhereGrowingVectorIndex.h` / `.cpp`、`GrowingVectorSource.h`、`GrowingOffsetMapping.h`、`IGrowingIndex.h` 与 `SearchOnGrowing.cpp` 的真实代码，把这条「边写边建、封存切换」的路径逐层拆开。深页的重点在跨边界的每一步：数据从哪来、物理行与逻辑行怎么对应、索引什么时候建、失败时怎么退回暴力、读者凭什么认为自己看到的是一致快照。

<figure class="wiki-viz" data-viz="milvus-gvi-steps" data-kind="step-machine" data-title="增量段边追加边入索引：新行进简易结构、搜索合并扫尾"></figure>

## 一句话职责

`KnowhereGrowingVectorIndex` 是一个「可追加的临时向量索引」：它一边通过 `IAppendable` 接收 growing 段的写入，一边把达到阈值的向量喂给一个 Knowhere 内核节点，通过 `IGrowingIndex` 的快照机制把「已索引前缀 + 未索引尾行」作为一个一致的读视图发布出去；查询端据此选择走 `SearchOnIndex` 还是退回 `BruteForceSearch`，段封存后这份索引不再使用。

## 机制是什么

### 一个写者、一份共享内核、一张冻结前缀

类注释把并发模型写得很清楚：一个写者持有一个活的 Knowhere 节点，发布的读者共享这个节点，但每个读者绑定一个固定的物理行计数和一张冻结的可空映射；读者在调用近似搜索之前，必须先应用这个物理前缀。这句话是整页的骨架——内核节点可以被追加，但读者看到的「覆盖到哪一行」是发布那一刻冻结的，不会因为写者继续 append 而漂移。

### 两个能力接口拼成一个索引

它同时继承 `IGrowingIndex` 与 `IAppendable<VectorBatch<...>>`。前者负责发布和快照——`PublishSnapshot`、`PinSnapshot`、`Flush`、`CommitIfNeeded`；后者负责接收写入——`Append`。契约里明确这两个能力是独立的 mixin，不是按能力派生子类。于是插入路径拿到 `IAppendable` 只管喂数据，查询路径拿到 `IGrowingIndex` 只管 pin 快照，两条路径在快照处会合。

### 数据源是借来的视图，不是自有副本

构造时传入一个 `GrowingVectorSource`，模板类通过 `WithSourceRows` 取数：先试 `ContiguousRows` 拿一段连续视图，能拿到就直接消费；拿不到再 `CopyRows` 拷到临时缓冲。当 `retain_source_as_data_view` 为真，`CreateEngine` 会把 source 打包成一个 `ViewDataOp`，内核通过 `Row(physical_offset)` 直接读调用方内存——这是零拷贝路径，代价是调用方必须保证这块内存在引擎使用期间一直有效。

### 物理行与逻辑行是两套计数

可空字段会把空行压缩掉，于是「物理向量数」与「公开行号」不是一回事。`accepted_physical_count_` 记已接收的向量个数，`accepted_row_end_` 记已接收到的公开行末尾，`GrowingOffsetMapping` 负责两者互转：`ValidCountBelow(logical)` 给出某公开行之前的物理数，`GetPhysicalToLogicalIds` 给出一段物理窗口对应的逻辑行，`GetLogicalOffset` 反查某物理偏移的公开行。冷建索引与追加都要把这两套计数对齐，否则位图就会错位。

### 阈值之前只有原始数据，阈值之后才有内核

`build_threshold_` 是冷构建的门槛。低于阈值时，engine 还没建，唯一可信的是原始数据与 append-only 的映射；一旦达到阈值，`TryBuildAccepted` 用前 `build_threshold_` 个物理向量冷建内核，再把阈值之后的存量一次性追加进去。这个分界决定了查询行为：阈值之前全靠暴力，阈值之后才走索引加扫尾。

<figure class="wiki-viz" data-viz="milvus-gvi-seal-diff" data-kind="state-diff" data-title="封存前后索引形态的变化：简易内存结构换成正式落盘索引"></figure>

## 数据结构长什么样

### 不变配置与可变状态

成员分成两堆。构造期锁定、之后只读的有 `value_type_`、`index_type_`、`metric_type_`、`version_`、`dim_`、`build_threshold_`、`build_params_`、`search_defaults_`、`retain_source_as_data_view_`、`build_thread_num_`。可变的是 `source_`、`engine_`（`optional<KnowhereEngine>`）、`validity_`（`GrowingOffsetMapping`）、`nullable_`、`accepted_row_end_`、`accepted_physical_count_`、`built_`、`publication_pending_`。前者描述「这个索引是什么」，后者描述「它现在到哪了」。

### `writer_mutex_` 与 `poison_mutex_`

两把锁各管一件事。`writer_mutex_` 串行化 `Append` / `Flush` 的写者工作；`poison_mutex_` 只保护一个 `exception_ptr poison_`。查询侧的 `CommitIfNeeded` 与 `RethrowIfPoisoned` 只碰 poison，绝不在写者持锁时等待 Build/Add——注释反复强调查询只能观察到「已经发布的终态失败」，不能去抢写者正在做的活。把失败状态和写者状态分锁，是这套并发设计的关键。

### `accepted_row_end_` 与 `accepted_physical_count_`

这两个计数是「已接收」的边界，不是「已发布」的边界。接收先于发布：`Append` 接受一段数据后，可能只更新这两个计数、不立刻发布；`publication_pending_` 记着「有一代接受但还没发布」。发布发生在 `PublishAccepted`，它把当前的 engine 连同这两个计数一起冻结成一个快照。一个范围可以被接受但其发布被中断，重放时靠 `row_end <= accepted_row_end_` 判断是「已接受、只补发布」还是「新数据、要真追加」。

### `built_` 与 `publication_pending_`

`built_` 表示内核是否已经冷建过；没有内核就谈不上追加，也谈不上索引搜索。`publication_pending_` 表示「有已接受的进度还没写进读快照」。这两个布尔把状态切成几段：没建且未达阈值、没建但达阈值待建、已建但发布挂起、已建且已发布。任何一步失败都不能把「部分索引」暴露给读者。

### `validity_` 的物理—逻辑脊椎

`GrowingOffsetMapping` 是一本 append-only 的账：`Append(batch.valid, logical_rows, accepted_row_end_, accepted_physical_count_)` 把每个批次的可空信息记下来。冷建时 `MaterializeValidity` 从脊椎里恢复出公开行的有效性位图，交给内核的 `IdMapData::FromValidBitmap`。位图是 LSB-first 的，且必须由调用方保持存活——`IdMapData` 只是视图它、不拷贝。

### `poison_` 的终态语义

`poison_` 不是「临时错误」，而是「这个所有者已经坏了」的终态标记。一旦 `AddBatch` 或冷建之后追加失败，`PublishPoison` 就把它写上，此后所有 `CommitIfNeeded` / `Flush` / `Append` 一进来就 `RethrowIfPoisoned`。读者不会看到一个半新半旧的索引：要么拿到上一代已发布快照，要么拿到明确的失败，没有中间态。

### `family_` 与模板显式实例化

`Family()` 返回 `families::kVectorMem`，把自己登记成内存向量索引家族，让构建与加载调度按家族找到它。文件末尾对 `float`、`float16`、`bfloat16`、`sparse_u32_f32` 四种物理类型显式实例化整个模板：这与 `KnowhereEngine` 的六种类型集合不同，因为增长索引只处理这几种能在内存里就地追加的表示。模板在编译期展开，运行期不靠虚分派选类型——成员里的 `value_type_` 只用于断言与自描述，真正的类型分支在实例化那一刻就定死了。

<figure class="wiki-viz" data-viz="milvus-gvi-tail-state" data-kind="collection-state" data-title="增量段已索引前缀与未索引尾行的状态：尾行走暴力补扫"></figure>

## 怎么实现的

### 第一步：构造期把不可变配置一次锁定

构造函数接收值类型、索引类型、度量、版本、维度、阈值、构建参数、搜索默认参数、数据源、是否保留视图与一个可选的线程数回调。它先断言值类型等于该模板类型的物理类型、数据源非空、阈值大于零；稠密向量还要求维度大于零，稀疏向量允许维度为零但不得为负。然后调用 `engine_.emplace(CreateEngine())` 建出一个初始引擎。这里所有断言都是「配置不可能成立」级别的，错了就直接拒绝构造，不会拖到写入中途。

### 第二步：`CreateEngine` 按驻留形态分两条路

`CreateEngine` 里，如果 `retain_source_as_data_view_` 为假，就走普通的 `KnowhereEngine` 构造函数，建一个自有节点的内存索引；如果为真，就把 `source_` 移进一个 lambda，构造 `ViewDataOp`——内核给一个物理偏移，lambda 就调 `source->Row(offset)` 返回那行的地址，走 DataView 构造函数。两条路都用 `use_knowhere_build_pool = true`。最后 `engine.SetDim(dim_)` 把维度定下来。零拷贝路径让冷建不必先复制一遍数据，但把数据生命周期的责任推给了调用方。

### 第三步：`BuildConfig` 每次重建构建线程数

`BuildConfig` 返回构建配置：若没提供 `build_thread_num_` 回调，直接用构造时传入的 `build_params_`；否则把回调结果写进 `NUM_BUILD_THREAD` 字段。注释点明这个回调存在的理由——构建线程数配置刷新后，已存在的 growing 段在下一次 Build/Add 时要能用上新值，所以不在构造期把线程数写死，而是每次构建前重新解析。这是「配置项热更新」在这条路径上的落点。它也让同一份索引在配置变更前后的构建能用不同资源，而不必重建整个所有者。

### `optional<KnowhereEngine>` 的空态

`engine_` 用 `optional` 而不是裸对象，是因为「还没建好」与「建好了但失败被清空」都需要表达。构造时它就被 `emplace` 成一个空节点，冷建失败时 `reset()` 回到空态；查询端只看已发布的快照，不直接读这个成员。空态让「没有可用内核」成为显式状态，而不是靠某个标志位加一个可能无效的句柄来表示。

### 搜索默认参数与构建参数各归其位

`build_params_` 只在 `BuildConfig` 里被读取，决定内核怎么建、用几个线程；`search_defaults_` 则被打包进发布的 `VectorIndex`，查询端生成有效配置时用它当增长段的默认值。两组参数在构造期就分开存好：前者随构建时生效，后者随快照一代代发布。把它们放在一个对象里混用会让「这次构建用的线程数」与「这次查询用的默认 ef」互相污染，所有者用两个不可变字段把这条边界写死。

### 第四步：`Append` 先做一批完整性校验

`Append(row_begin, batch)` 拿着 `writer_mutex_`，先 `RethrowIfPoisoned`，再校验逻辑行数、区间不溢出、可空性批次间一致、维度一致。可空批次里 `valid` 指针非空表示有空行，物理行数由统计 `valid` 里的 true 得到；不可空批次物理数等于逻辑数。稀疏向量额外断言批次维度不低于实际观测到的稀疏维度。任何一条不满足就抛错，且此时映射和引擎都还没动——校验全部前置。

### 第五步：重放已接受区间只补发布，不再追加

如果 `row_end <= accepted_row_end_`，说明这段区间之前已经整体接受过。这正是写入泵重放一段不可变已确认区间的情况。此时若恰好 `row_end == accepted_row_end_` 且 `publication_pending_`，就调 `PublishAccepted` 把挂起的发布补完，然后直接返回；不会把同一批向量再加一次。这条幂等规则是恢复语义的核心：重放只能推进发布，不能重复写内核。

### 第六步：先记映射，再动引擎

真正处理新区间时，`Append` 先断言 `row_begin == accepted_row_end_`——不允许跳过或重叠。若之前有挂起发布先补掉。然后 `validity_.Append` 把这一批的可空信息记进脊椎，再确定可空标志。注释强调映射发布先于任何引擎变更：映射预留失败时两个状态都不变；映射记好之后若 Add 失败，就把所有者毒化，保证这条未发布的映射后缀永远不会被暴露出去。这是「先记账、后干活、失败封口」的顺序。

### 第七步：没建内核时，攒够阈值才冷建

`built_` 为假时，`Append` 先把 `accepted_row_end_` 和 `accepted_physical_count_` 推进到整批的末尾——即便冷建随后失败，也能从全部历史行重试。接着若物理数还小于阈值就返回，继续只靠原始数据；若达标就调 `TryBuildAccepted`。这里有个重要取舍：接受先于构建，失败不会丢掉已接收的数据，原始数据始终是可恢复的真源。

### 第八步：`TryBuildAccepted` 冷建内核

`TryBuildAccepted` 先算出要覆盖的公开行前缀：非可空时等于阈值本身；可空时因为空行被压缩，要用 `GetLogicalOffset(build_threshold_ - 1) + 1` 反查第 `build_threshold_` 个物理向量对应的公开行。然后调 `BuildFromSource(build_threshold_, build_logical_count)`。冷建若抛异常，就记录警告、把 `engine_.reset()`、返回 false——此时没有已发布引擎，查询继续走原始回退，完整源数据还留着供下次重试。失败被「吞」成回退，而不是毒化。

### 第九步：`BuildFromSource` 怎么喂内核

`BuildFromSource` 先断言传入的物理数正好等于阈值，取出当前引擎（没有就 `CreateEngine`），把可空性算出来：可空时用 `MaterializeValidity(0, logical_count)` 恢复位图。然后通过 `WithSourceRows` 取前 `physical_count` 个物理向量：连续视图拿得到就直接消费，否则 `CopyRows` 拷一份。对每个 batch 生成 `GenDataSet`，可空时挂上 `IdMapData::FromValidBitmap`，稀疏时标记稀疏，最后调 `native_index.Build(dataset, config, use_pool, options)`，其中 `options.growing = nullable`。status 非 success 就按 `KnowhereBuildStatusToErrorCode` 抛出。成功后 `SetDim(native_index.Dim())`，把引擎装回 `engine_`。

### 第十步：冷建成功后把阈值后的存量一次追加

`TryBuildAccepted` 在 `built_ = true` 后，紧接着调 `AddFromSource(build_threshold_, accepted_physical_count_ - build_threshold_, build_logical_count, accepted_row_end_ - build_logical_count)`，把冷建阈值之后、已经接收但还没进内核的那段存量补进去。这一步若失败就 `PublishPoison` 并抛出——因为内核已经存在，追加失败是终态，不能假装回退到原始全扫（那样会漏掉已索引部分）。追加成功后，若不是 DataView 模式就把 `source_` 释放掉：内核已经拥有这份数据，借来的源不再需要。

### 第十一步：`AddBatch` 把新行并进活内核

已建好之后，每个新批次走 `AddBatch`：先断言 `built_` 且 engine 存在，生成 dataset；可空时同样挂上从这一批 validity 打出来的位图。注释特别指出，可空批次即便整批都是空行也必须送到内核——因为 IdMap 的公开行域要跟着段一起往前走， armed 的 IdMap 拒绝任何不带 id-map 输入的批次。然后调 `native_index.Add`，status 非成功就按错误码抛出。稀疏向量在追加后再用内核的 `Dim()` 刷新一次维度。

### 第十二步：`Flush` 与 `CommitIfNeeded` 的分工

`Flush` 拿写锁、先查毒化；若有挂起发布就 `PublishAccepted` 返回；若已建或未达阈值就什么都不做；否则若未建且达标就尝试冷建，失败就带着完整源数据退回，成功则标记挂起并发布。`CommitIfNeeded` 更轻：只 `RethrowIfPoisoned`，不等待任何在飞的 Build/Add，也不去补发布。契约注释点明它们各自服务的场景——`Flush` 用于加载/重开这种需要强边界的场合，`CommitIfNeeded` 用于查询前的常规提交；后者不能等，因为查询可以 pin 住上一代已发布快照继续走。

### 第十三步：`PublishAccepted` 冻结一代快照

`PublishAccepted` 断言 `built_` 且 engine 存在，然后构造一个 `VectorIndex`：把当前 engine 拷贝进去，同时把 `accepted_row_end_`、`accepted_physical_count_` 与 `search_defaults_` 一起绑定，调 `PublishSnapshot(index, accepted_row_end_)`，最后清掉 `publication_pending_`。`IGrowingIndex::PublishSnapshot` 在锁内断言新快照的 `covered_row_end` 不小于旧快照，然后交换；旧快照在锁外释放，已 pin 住它的读者不受影响。读者拿到的永远是「物理前缀 + 映射 + 计数 + 内核」这一整套一起冻结的视图，而不是各自随时变化的几个变量。

### 第十四步：查询端按覆盖边界二选一

`SearchOnGrowing` 先解析可见边界 `plan_bound`（取请求的 `active_count_` 或段的可见计数），再 `PinGrowingIndex` 拿到快照 pin。只有 `index_pin` 存在、`CoveredRowEnd() >= plan_bound` 且字段不是 VECTOR_ARRAY 时，`index_covers_query` 才为真。为真就把 `search_conf.active_count_` 设成 `min(plan_bound, CoveredRowEnd())`，强制用 reader 的度量，调 `SearchOnIndex` 走内核近似搜索，并打上 `used_interim_index_ = true`。为假——低于阈值或发布滞后——就退回原始分块，对未索引部分走 `BruteForceSearch`。这条二选一是「索引加末段暴力」这一说法在代码里的真实形态：要么整段可见范围都被索引覆盖，要么退回原始，并不是每次都把两段结果拼起来。

## 一次操作里数据怎么变

看一个可空浮点字段从空段到封存的完整推进。

**起点**：`built_ = false`，`accepted_row_end_ = 0`，`accepted_physical_count_ = 0`，engine 是构造时建的空节点，`source_` 保留着 DataView 视图。此时查询 `plan_bound` 为 0，pin 到的快照不存在或覆盖为 0，走空结果。

**第一批 40 行，其中 4 行空**：`Append` 校验维度与可空性，`validity_.Append` 记下这 40 行的可空映射，物理数变成 36。`accepted_row_end_ = 40`、`accepted_physical_count_ = 36`。因为 36 小于阈值（假设阈值 100），不冷建，不发布索引快照。查询仍走暴力。

**第二批 80 行，全部有效**：物理数累计到 116，达到阈值。先记映射，`accepted_row_end_ = 120`、`accepted_physical_count_ = 116`。`TryBuildAccepted` 算公开前缀：第 100 个物理向量对应公开行 104（前面有 4 个空行），所以构建覆盖公开行 0..104。`BuildFromSource(100, 104)` 恢复位图、取前 100 个物理向量、`native_index.Build`。成功后再把第 100..116 个物理向量、公开行 104..120 追加进去。`source_` 释放，`built_ = true`，发布覆盖到 120 的快照。

**查询**：`plan_bound = 120`，`CoveredRowEnd() = 120`，`index_covers_query` 为真，走 `SearchOnIndex`，用 reader 的度量与 `active_count_ = 120`，打上 `used_interim_index_`。若此时又写进 8 行但还没触发下一次发布，`accepted_row_end_` 变成 128 而快照仍覆盖 120：`plan_bound = 128 > 120`，覆盖不成立，查询退回对原始分块的暴力扫描——这就是「总带一小段全扫」的来源。

**重放**：若写入泵把 0..120 这段重放一遍，`row_end = 120 <= accepted_row_end_`，若恰好有挂起发布就补发，否则直接返回，不会重复追加。

**失败分叉**：若冷建时内核返回错误，`engine_.reset()`、返回 false，查询继续暴力，源数据还在，下一批写入会再次尝试；若冷建成功但补追加失败，则 `PublishPoison` 并抛出，此后一切操作抛同一个异常，读者仍可 pin 住上一代快照而被明确告知失败，而不是静默拿到过期结果。

**封存收尾**：段写满要封存时，`Flush` 把最后一段已接受但未发布的进度发布干净——若还挂起就补发，若未建但达标就先尝试冷建。封存完成后这份临时内存索引不再服务查询，查询切到 sealed 段的正式索引上。整个过程里「接受—发布」的那条边界始终是切换点：封存前没有未发布的尾巴遗漏，封存后不再有新的追加。

## 关键取舍

**阈值之前不建索引。** 用小表建内核得不偿失，阈值让暴力扫在小数据量下保持简单；代价是大批写入到达阈值那一刻有一次集中的冷建开销。

**接受先于发布。** 数据先记进映射与计数，再发布快照；失败要么回退（冷建失败）要么毒化（追加失败）。收益是不会出现半新半旧的中间态；代价是有一段「已接受未发布」的窗口，需要 `publication_pending_` 记账与重放补发。

**DataView 零拷贝。** 保留 source 作为视图能让内核直接读调用方内存，省一次拷贝；代价是调用方要保证内存生命周期，且非 DataView 模式成功后要主动释放 source。

**物理与逻辑分账。** 用 `GrowingOffsetMapping` 把空行压缩后的两套计数分开，可空字段才能正确建索引；代价是每次追加都要同时推进两个计数，冷建还要反查公开行前缀。

**失败分两类。** 冷建失败可回退重试，追加失败终态毒化。收益是「从没成功过」和「成功过又坏了」两种情形被区别对待；代价是调用方要理解 backoff 与毒化的差别。

**锁分离。** 写者锁与毒化锁分开，查询只碰毒化锁，不阻塞在 Build/Add 上；收益是查询延迟不受写者影响；代价是毒化状态必须与发布顺序严格配合，否则会漏报。

**快照整代冻结。** 内核、物理前缀、映射、计数一起发布；收益是读者拿到一致视图；代价是每次发布要构造一个新 `VectorIndex`，不能直接原地改字段。

## 边界与常见误解

**误解一：growing 段查询总是「索引结果 + 尾行暴力」两段拼接。** 不是。`SearchOnGrowing` 是一次二选一：可见范围被快照覆盖就整段走 `SearchOnIndex`，否则整段退回原始分块暴力扫。「索引加末段」描述的是覆盖边界的构成，不是每次都跑两遍再合并。

**误解二：每写一批就立刻建一次索引。** 不是。低于 `build_threshold_` 完全不建；达阈值时冷建一次，之后每批走 `AddBatch` 增量追加，不是反复冷建。

**误解三：冷建失败会让这个段不能再查。** 不会。冷建失败时没有已发布引擎，源数据完整保留，查询继续走原始暴力，后续批次会重试冷建。只有「成功之后追加失败」才毒化。

**误解四：`Flush` 会等所有在飞的 Build/Add 结束。** 不会。`CommitIfNeeded` 明确不等；`Flush` 也只处理已接受的挂起发布与未建时的一次冷建，不抢写者正在做的活。

**误解五：读者 pin 住快照就能看到最新写入。** 不能。pin 冻结的是发布那一刻的覆盖前缀；写者之后接受的行不在这一代里，要等下一次 `PublishAccepted` 才可见。

**误解六：空行也被送进内核参与搜索。** 不直接参与。空行的信息以 `IdMapData::FromValidBitmap` 的位图形式交给内核，用来推进公开行域；但可空批次即使全空也仍要调 `AddBatch`，否则 IdMap 的域不前进。

**误解七：`source_` 一直被持有以供回退。** 只在 DataView 模式或未建内核时保留。冷建成功且非 DataView 模式后 `source_.reset()`，回退不再依赖它——这也意味着冷建失败必须发生在 release 之前。

**误解八：封存时把这份内存索引搬成落盘索引。** 不是搬运。`state-diff` 图里封存前后是两种形态：这份临时索引是内存中的可追加节点，封存后由另一套 sealed 索引加载路径建正式落盘索引；这里只负责在封存前把已接受的进度发布干净。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/core/src/index/growing/KnowhereGrowingVectorIndex.h` | `KnowhereGrowingVectorIndex` / `IAppendable` / `accepted_row_end_` | 类声明、成员布局与两能力接口 |
| `internal/core/src/index/growing/KnowhereGrowingVectorIndex.cpp` | `Append` / `TryBuildAccepted` / `BuildFromSource` / `PublishAccepted` | 写入、冷建、追加、发布的实现 |
| `internal/core/src/index/growing/GrowingVectorSource.h` | `GrowingVectorSource` / `ContiguousRows` / `CopyRows` | 内核取数的连续视图与拷贝回退 |
| `internal/core/src/common/GrowingOffsetMapping.h` | `GrowingOffsetMapping` / `ValidCountBelow` / `GetPhysicalToLogicalIds` | 物理行与公开行的双向映射 |
| `internal/core/src/index/contracts/growing/IGrowingIndex.h` | `IGrowingIndex` / `IAppendable` / `PublishSnapshot` | 发布与快照契约 |
| `internal/core/src/query/SearchOnGrowing.cpp` | `SearchOnGrowing` / `PinGrowingIndex` / `index_covers_query` | 查询按覆盖边界在索引与暴力间二选一 |

## 参考

- [Milvus 源码：KnowhereGrowingVectorIndex.cpp](https://github.com/milvus-io/milvus/blob/master/internal/core/src/index/growing/KnowhereGrowingVectorIndex.cpp)：增量索引的追加、冷建、发布与毒化实现。
- [Milvus 源码：SearchOnGrowing.cpp](https://github.com/milvus-io/milvus/blob/master/internal/core/src/query/SearchOnGrowing.cpp)：查询端按快照覆盖边界选择索引搜索或暴力扫描。
- [Milvus 文档：索引说明](https://milvus.io/docs/index-explained.md)：用户侧索引类型与 growing/sealed 段的区别。

## 与主核 / AI 的关系

主核（`engine/db/`）若要给在线写入的段做增量索引，这份实现提供四条可借鉴经验：

1. **写者推进、读者冻结。** 内核节点可以持续追加，但读者拿到的是「前缀计数 + 映射 + 内核」一起冻结的一代快照，避免边写边读到半新半旧的视图。
2. **接受与发布分离。** 数据先记进 append-only 映射，再单独发布；失败要么安全回退要么终态毒化，中间态不暴露给读者。
3. **失败按阶段分类。** 「还没成功过」可回退重试，「成功过又坏了」才封口，两种语义不能混成一种错误。
4. **查询用覆盖边界做单一决策。** 用 `CoveredRowEnd` 与可见水位比一次，整段选索引或整段选暴力，不让两条路径在结果层做脆弱的拼接。

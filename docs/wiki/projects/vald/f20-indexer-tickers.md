---
project: vald
feature: indexer-tickers
title: Indexer 四个 ticker 的建索引与存索引节奏：普通与强制双档错峰推进
page_type: feature
schema_version: 2
refs:
  - path: pkg/manager/index/service/indexer.go
    symbols: [Indexer, index, Start, createIndex, saveIndex, saveOnTick, loadInfos, shouldSaveList, indexInfos, minUncommitted, createIndexConcurrency, saveIndexConcurrency, creationPoolSize, indexing, saving, NumberOfUUIDs, NumberOfUncommittedUUIDs, IsIndexing, IsSaving, LoadIndexDetail]
  - path: pkg/manager/index/service/option.go
    symbols: [defaultOptions, WithIndexingDuration, WithIndexingDurationLimit, WithSaveIndexDuration, WithSaveIndexDurationLimit, WithMinUncommitted, WithCreationPoolSize, WithIndexingConcurrency, WithSaveConcurrency]
  - path: pkg/manager/index/usecase/indexer.go
    symbols: [New, run, Start]
  - path: pkg/manager/index/config/config.go
    symbols: [Data, New]
  - path: internal/config/index.go
    symbols: [Indexer, AutoIndexDurationLimit, AutoIndexCheckDuration, AutoSaveIndexWaitDuration, AutoSaveIndexDurationLimit, AutoIndexLength, CreationPoolSize, Bind]
  - path: pkg/manager/index/handler/grpc/handler.go
    symbols: [IndexInfo, IndexDetail]
---

# Indexer 四个 ticker 的建索引与存索引节奏：普通与强制双档错峰推进

## 先讲个场景

想象你运维着一个有几百个 agent 的 vald 集群，写入一直在持续：新的向量通过 vqueue 进入每个 agent，等待被建成图索引。索引不建，搜索就只能扫未提交的原始向量，慢且不准；索引建了不落盘，agent 一重启就全丢。于是有两个必须周期做的事——**把未提交向量建进图**（CreateIndex），**把建好的图写到持久存储**（SaveIndex）。这两件事都很贵：建索引要重排图结构、消耗大量 CPU；存索引要压缩整份图并写对象存储，可能持续几分钟。

如果只用一个周期同时做这两件事，运维会立刻遇到麻烦：写入有高峰低谷，高峰时几分钟就攒出成千上万条未提交向量，低谷时可能一小时才几条。固定频率地建图，低谷期就在为几条向量反复重建整张图，白白烧 CPU；固定频率地存图，又可能在建图还没完成时抢到锁，把半代索引写出去。vald 的 index-manager 给出的答案是**把两个动作各拆成普通档与强制档，用四个独立 ticker 各管一条节奏**：普通档短周期、带低水位跳过，负责"够多了才建/才存"；强制档长周期、不看水位，负责"再不建就太久、再不存就丢"。运维只需配四个周期和两个上限，其余交给这四个 ticker 自己错峰推进。这一页就从 `Start` 里那四行 `time.NewTicker` 开始，一直拆到 `saveOnTick` 的抢锁失败分支，把每条节奏的触发条件、跳过判定与并发约束讲清楚。

<figure class="wiki-viz" data-viz="vald-tickers-timeline-gantt" data-kind="timeline-gantt" data-title="四个 ticker 在一个周期内的触发与重叠"></figure>

## 一句话职责

`Start` 为建索引与存索引各开一对普通/强制 ticker（`it`/`itl`/`st`/`stl`），普通建索引走 `createIndex(ctx, true)` 按 `minUncommitted` 低水位跳过、强制建索引走 `createIndex(ctx, false)` 不看水位；两个存索引 tick 都通过 `saves.Go` 并发调 `saveOnTick`，后者用 `mu.TryLock` 让普通与强制存索引互斥，抢不到锁的强制档把 ticker 重置成短周期快速重试，从而在不堆 goroutine 的前提下保证每代索引最终被保存。

## 机制是什么

### 四个 ticker 不是两个循环

`Start` 在拿到 discoverer 的错误通道 `dech` 并 `loadInfos` 之后，进入一个单一的 `for`/`select` 循环。循环体里最关键的初始化是四个 `time.NewTicker`：`it` 用 `indexDuration`，`itl` 用 `indexDurationLimit`，`st` 用 `saveIndexDuration`，`stl` 用 `saveIndexDurationLimit`。四个 ticker 在同一个 select 里被监听，任何一个到点都会唤醒循环，处理完再把**触发自己的那个 ticker**重置到自己的周期——建索引两条走 `it.Reset(idx.indexDuration)` 与 `itl.Reset(idx.indexDurationLimit)`，存索引两条的重置发生在 `saveOnTick` 内部。这意味着四条节奏彼此独立：普通建索引每分钟跑一次，不影响强制建索引每三十分钟跑一次，也不会和每三小时的强制存索引对齐。**错峰不是靠 sleep 拼出来的，而是靠四个独立计时器天然不在同一时刻触发。**

### 周期缺省值怎么处理

`Start` 在开 ticker 之前先做一轮归一化：某个 Duration 小于等于零就赋成 `math.MaxInt64`。这一步是因为 `time.NewTicker` 收到非正周期会直接 panic，而运维配置里"关掉某条节奏"的自然表达就是留空或写零。用 `math.MaxInt64` 代替零，等于让这条 ticker 在可预见的时间内永不触发，但又不需要在 select 里写额外的 nil 判断。四个字段的默认值来自 `defaultOptions`：`WithIndexingDuration("1m")`、`WithIndexingDurationLimit("30m")`、`WithSaveIndexDurationLimit("3h")`，`WithSaveIndexDuration` 不在默认列表里，所以 `saveIndexDuration` 初始为零，在 `Start` 中被归一成 `math.MaxInt64`——**普通存索引默认关闭，只有强制存索引每三小时跑一次**。这条默认值组合很容易被误读成"存索引每三小时一次、建索引每三十分钟一次"，实际上普通建索引一分钟一次、强制建索引三十分钟一次只是它的兜底。

### 普通档与强制档的分工

普通档与强制档的区别集中在 `createIndex` 的第二个参数 `enableLowIndexSkip`。普通 tick 传 `true`：某个 agent 的 `uncommitted` 低于 `minUncommitted` 就跳过，不发起 RPC。强制 tick 传 `false`：即使 `uncommitted` 为零也要调 `CreateIndex`。为什么强制档必须不看水位？因为低水位跳过是"省 CPU"的优化，但优化不能无限期推迟——如果某个 agent 一直卡在阈值之下（比如写入稀疏的分片），它那批未提交向量就永远不会进图，搜索会长期看不到它们。强制档就是给这种情况一个硬性上界：**最多三十分钟，无论水位高低都强制建一次**。存索引侧的分工类似但更复杂：普通存索引只处理 `shouldSaveList` 里排过队的地址，强制存索引会把所有 agent 都扫一遍，这是它独有的"覆盖没排队地址"的能力，也是抢锁失败时必须快速重试强制档的原因。

### 错误处理分成两条通道

`Start` 的循环把错误分成两类。建索引是同步的：`err = idx.createIndex(...)` 直接返回错误，循环末尾若错误不是 `context.Canceled` 或 `context.DeadlineExceeded` 就 `log.Error` 并往 `ech` 送，送之前还要再和 `ctx.Done()` 做一次 select，避免阻塞在无人接收的通道上。存索引是异步的：`saves.Go` 起一个 goroutine 执行 `saveOnTick`，错误由 `saveOnTick` 自己包好、记日志、送进 `ech`，主循环不等待它完成。这个差异不是随意的——存索引可能跑几分钟，如果同步执行，整个 ticker 循环会被卡住，建索引 tick 也随之停摆；异步执行让四条节奏真正解耦。`defer saves.Wait()` 保证 `Start` 退出前所有在途存索引 goroutine 都被等完，`defer close(ech)` 写在它后面，确保通道关闭时不会再有写入者。

### 上下游是谁

- **配置上游**：`internal/config.Indexer` 的 `AutoIndexCheckDuration`、`AutoIndexDurationLimit`、`AutoSaveIndexWaitDuration`、`AutoSaveIndexDurationLimit`、`AutoIndexLength`、`CreationPoolSize` 六个字段，经 `pkg/manager/index/config.Data` 读入，再由 `usecase.New` 用 `WithIndexingDuration`、`WithIndexingDurationLimit`、`WithSaveIndexDuration`、`WithSaveIndexDurationLimit`、`WithMinUncommitted`、`WithCreationPoolSize` 装进 `service.index`。
- **下游执行**：`createIndex` 与 `saveIndex` 都通过 `idx.client.GetClient().OrderedRangeConcurrent` 并发打 agent，`concurrency` 由 `createIndexConcurrency`/`saveIndexConcurrency` 控制；usecase 里两者都取 `cfg.Indexer.Concurrency`。
- **观测出口**：`IndexInfo` 把 `NumberOfUUIDs`、`NumberOfUncommittedUUIDs`、`IsIndexing`、`IsSaving` 四个读数暴露成 `payload.Info_Index_Count`，`IndexDetail` 把 `indexInfos` 快照逐地址摊开——运维看到的就是这四个 ticker 的当前状态。

<figure class="wiki-viz" data-viz="vald-tickers-create-skip-flow" data-kind="flow-chart" data-title="createIndex 低水位跳过与强制触发的分叉"></figure>

## 数据结构长什么样

### index 结构体：四个周期与两个上限

`index` 结构体把四个周期放在连续四个字段里：`indexDuration`（普通建索引周期）、`indexDurationLimit`（强制建索引周期上限）、`saveIndexDuration`（普通存索引周期）、`saveIndexDurationLimit`（强制存索引周期上限）；两个并发度是 `createIndexConcurrency` 与 `saveIndexConcurrency`，一个 `creationPoolSize` 是建索引时传给 agent 的池大小，`minUncommitted` 是低水位阈值。**"两个上限"其实是 `indexDurationLimit` 与 `saveIndexDurationLimit`**——它们分别给"再不建索引"和"再不存索引"设了一个时间上界，与低水位的数量阈值正交。此外 `indexing` 与 `saving` 是两个 `atomic.Bool`，分别保证同一时刻只有一次建索引、一次存索引在跑；`uuidsCount` 与 `uncommittedUUIDsCount` 是两个 `atomic.Uint32`，是 `loadInfos` 汇总出来的全局读数。

### 两张同步映射：indexInfos 与 shouldSaveList

`indexInfos` 是 `sync.Map[string, *payload.Info_Index_Count]`，按 agent 地址存最近一次 `loadInfos` 读到的 `Stored` 与 `Uncommitted`。它是低水位跳过判定的唯一依据——`createIndex` 里 `info, ok := idx.indexInfos.Load(addr)`，只有 `ok` 为真且 `GetUncommitted()` 满足条件才跳过；如果某地址没有快照（`ok` 为假），就**不跳过**，照常建索引，这是保守选择。`shouldSaveList` 是 `sync.Map[string, bool]`，记录哪些地址"建过索引、需要下次存索引"。`createIndex` 成功或遇到非前置条件错误时都会 `Store(addr, true)` 把它入队；`saveIndex` 对每个地址做 `LoadAndDelete(addr)`，取到才真正调 `SaveIndex`。两张映射一个读一个写，串起"建索引→存索引"的交接：**建索引自己不落盘，只把地址记进待存队列，落盘交给存索引 ticker。**

### agent 客户端缓存与发现客户端

`agentCache` 是 `sync.Map[*grpc.ClientConn, agent.Client]`，`getAgentClient` 用 `LoadOrCompute` 按连接对象懒建 agent 客户端，避免每个 tick 都重新构造 stub。`client` 是 discoverer 客户端，提供 `GetAddrs` 与 `GetClient`；`vcCache` 是 vald 客户端连接缓存，`loadInfos` 里通过 `idx.vcCache.Get(conn).IndexInfo(ctx, emptyPayload, copts...)` 拿到每个 agent 的计数。`emptyPayload` 是一个包级共享的 `*payload.Empty`，注释明确它是"共享不可变"的 protobuf 请求——两个只读 RPC 共用同一个空请求对象，省掉每次分配的开销。

### 错误通道与等待组

`ech` 是容量一百的 `chan error`，由 `Start` 创建并返回给 usecase；`dech` 是 discoverer 客户端自己的错误通道，主循环用 `derr, ok := <-dech` 接它的错误，`ok` 为假时把局部变量置 nil，让 select 以后不再监听已关闭的通道——这是一个容易忽略的细节，否则关闭的通道会持续就绪，把循环变成忙等。`saves` 是一个 `sync.WaitGroup`，但它用的是扩展的 `Go` 方法而不是 `Add(1)`/`Done()`，这里 `saves.Go(func(){...})` 直接把一个函数作为受跟踪的 goroutine 启动，配合 `defer saves.Wait()` 做生命周期收敛。`mu` 是一把普通的 `sync.Mutex`，只在两个存索引 ticker 之间共享，用来让普通存索引与强制存索引互斥——它是 `saveOnTick` 抢锁逻辑的核心，与 `saving` 原子位形成两层保护：`mu` 管"两类 tick 谁在落盘"，`saving` 管"是否已有一次 SaveIndex 在跑"。

### 六个配置字段如何落进结构

运维侧 `internal/config.Indexer` 的六个字段——`AutoIndexCheckDuration`、`AutoIndexDurationLimit`、`AutoSaveIndexWaitDuration`、`AutoSaveIndexDurationLimit`、`AutoIndexLength`、`CreationPoolSize`——在 `usecase.New` 里被逐一映射成 `service` 的 option：`AutoIndexCheckDuration → WithIndexingDuration`、`AutoIndexDurationLimit → WithIndexingDurationLimit`、`AutoSaveIndexWaitDuration → WithSaveIndexDuration`、`AutoSaveIndexDurationLimit → WithSaveIndexDurationLimit`、`AutoIndexLength → WithMinUncommitted`、`CreationPoolSize → WithCreationPoolSize`。这张一一对应表很重要：字段名与内部字段名并不同名（`AutoIndexCheckDuration` 对应 `indexDuration` 而非 `indexDurationCheck`），配置排障时必须按这张表核对，而不是按名字猜。`Bind()` 方法对四个时间字符串做 `GetActualValue` 环境变量展开，所以 Helm values 里写 `_AUTO_INDEX_CHECK_DURATION_` 这种占位符会在启动前被实际值替换。

<figure class="wiki-viz" data-viz="vald-tickers-save-lock-step" data-kind="step-machine" data-title="saveOnTick 加锁失败后重置 ticker 的推进"></figure>

## 怎么实现的

### 第一步：构造期先挡住非法配置

`New` 遍历 `append(defaultOptions, opts...)` 逐个应用 functional option，任何一个返回错误就包成 `errors.ErrOptionFailed` 退出。应用完先把 `indexing`、`saving` 两个布尔量显式 `Store(false)`，再做一次组合校验：`indexDuration`、`indexDurationLimit`、`saveIndexDurationLimit` 三者同时小于等于零时返回 `errors.ErrInvalidConfig`。注意校验里**没有 `saveIndexDuration`**——因为普通存索引默认关闭是合法配置，只要强制存索引上限在，manager 就能工作。三个量的"或"关系决定了最小可用配置：运维可以只配普通的、只配强制的，甚至两者都配，但不能三个都没有，否则 manager 启动后什么也不会做。

### 第二步：usecase 把配置映射成 option

`usecase.New` 先把 discoverer 的客户端选项与 agent 客户端选项各取一份，追加 `grpc.WithErrGroup(eg)`，再用 `discoverer.New` 构造发现客户端。这里挂了一个 `WithOnDiscoverFunc` 回调，把拿到的 `addrs` 就地反转——目的是让地址顺序在 index-manager 视角里换一个起点，避免它和 gateway 总是从同一个 agent 开始扫。`service.New` 随后收到六个 option：`WithIndexingConcurrency`、`WithSaveConcurrency`（两者都取 `cfg.Indexer.Concurrency`，源码注释说明没有独立的 save-concurrency 键，`manager.index.saver.*` 属于索引保存 job，不属于这里）、`WithIndexingDuration`、`WithIndexingDurationLimit`、`WithSaveIndexDuration`、`WithSaveIndexDurationLimit`、`WithCreationPoolSize` 与 `WithMinUncommitted`。这一层只是搬运，不含调度逻辑，但它是"运维改配置能生效"的唯一通路——漏接一个 option，那个字段就永远停在默认值。

### 第三步：Start 拉起发现客户端并读第一份快照

`Start` 第一件事是 `idx.client.Start(ctx)`，拿回 discoverer 的错误通道 `dech`；失败就直接返回，不启动任何 ticker。紧接着 `idx.loadInfos(ctx)` 读第一份索引快照，失败同样直接返回。为什么先把快照读出来才开循环？因为第一个建索引 tick 到来时可能只有几十秒，如果没有初始快照，`createIndex` 对全部地址都拿不到 `ok`，就会对所有 agent 无条件建索引——在几百个 agent 的集群里这是一次巨大的 CPU 尖峰。先读一份快照，让低水位跳过从第一轮起就生效。如果这一轮 `loadInfos` 拿不到地址（discoverer 还没发现任何 Pod），它会把两个计数置零、`indexInfos.Clear()`，返回 nil，不阻塞启动。

### 第四步：四个 ticker 的创建与归一

循环 goroutine 里先把四个非正周期归一成 `math.MaxInt64`，然后 `time.NewTicker` 创建 `it`、`itl`、`st`、`stl`，四个 `defer Stop()` 依次注册。随后定义 `finalize` 闭包：取 `ctx.Err()`，只有当错误**不是** `context.Canceled` 与 `context.DeadlineExceeded` 时才返回它，否则返回 nil——这是把"正常停机"从错误通道里过滤掉，避免 usecase 把关闭当成故障上报。`select` 的六个分支里，`ctx.Done()` 与 `dech` 是事件驱动，其余四个是计时驱动；每个计时分支处理完都把自己 `Reset`，所以某条节奏被慢操作拖长后，下一次触发从处理结束时刻重新计时，而不是补上积压的 tick。

### 第五步：普通建索引 tick 与低水位跳过

`it.C` 分支调 `idx.createIndex(grpc.WithGRPCMethod(ctx, "core.v1.Agent/CreateIndex"), true)`，末尾 `it.Reset(idx.indexDuration)`。第二个参数 `true` 就是 `enableLowIndexSkip`：`createIndex` 先用 `indexing.CompareAndSwap(false, true)` 抢运行位，抢不到（上一次还在跑）直接返回 nil，这是防止建索引叠加的第一道闸；抢到后 `defer indexing.Store(false)`。紧接着 `loadInfos(ctx)` 刷新快照，失败只 `log.Warnf` 不返回错误——注释解释得很清楚：上轮留下的快照只反映上轮结束时的残留量，可能已经陈旧，但比没有强，所以刷新失败时沿用旧快照继续。这一步体现了"可用性优先"：快照陈旧只是让跳过判定不够精确，不该让整个建索引停摆。

### 第六步：强制建索引 tick 与不看水位

`itl.C` 分支调 `idx.createIndex(..., false)`，末尾 `itl.Reset(idx.indexDurationLimit)`。`false` 让 `createIndex` 里的跳过条件退化成只看 `info.GetUncommitted() == 0` 这一项——等一下，源码里那个条件是 `if ok && (info.GetUncommitted() == 0 || (enableLowIndexSkip && info.GetUncommitted() < idx.minUncommitted))`，也就是说**即使强制档，快照里 `uncommitted` 恰好为零的 agent 仍然会被跳过**。这是读源码时必须纠正的一个直觉：强制档的"强制"是相对于低水位而言的，它不看 `minUncommitted` 阈值，但尊重"确实没有未提交向量"这个事实——对零未提交的 agent 建索引毫无意义。所以准确说法是：强制档把跳过条件从"零或低于阈值"收紧成"仅零"。

### 第七步：并发扇出与逐 agent 判定

`createIndex` 用 `idx.client.GetClient().OrderedRangeConcurrent(ctx, idx.client.GetAddrs(ctx), idx.createIndexConcurrency, callback)` 扇出。回调里先从 `indexInfos.Load(addr)` 取快照，按上两步的条件决定是否跳过；不跳过就 `idx.getAgentClient(conn).CreateIndex(ctx, &payload.Control_CreateIndexRequest{PoolSize: idx.creationPoolSize}, copts...)`。`PoolSize` 是建图时的池大小，直接透传运维配的 `creationPoolSize`。`OrderedRangeConcurrent` 的"ordered"含义是它按地址列表顺序推进、但并发度受第三个参数限制——这保证了即使几百个 agent，也只同时有 `createIndexConcurrency` 个 CreateIndex 在跑，不会把 CPU 打满。回调返回的错误最终由 `errors.Join` 汇总，单个 agent 的失败不会阻断其余 agent。

### 第八步：建索引结果如何进待存队列

`CreateIndex` 成功时，回调走 `idx.shouldSaveList.LoadOrStore(addr, true)`；如果 `ok` 为真说明地址已经在队列里（`log.Debugf` 记一句），无论哪种情况都返回 nil。失败时先 `status.FromError(err)` 取状态码：**`codes.FailedPrecondition` 算跳过**——log.Debugf 后返回 nil，不入队不报错，这对应 agent 侧"当前状态不允许建索引"的正常拒绝；**其他错误才真正入队**——源码注释解释了这个看似反直觉的决定：agent 可能在报错前已经建出了新的一代索引（比如在删除相之后被取消、统计或 k8s 导出错误、回复丢失），所以即便 RPC 返回错误，也要 `shouldSaveList.Store(addr, true)` 让下一轮存索引再试一次，SaveIndex 在 agent 侧对"没有新东西"是 no-op。入队后 `log.Warnf` 并 `return err`，让错误进入 `ech`。

### 第九步：两个存索引 tick 都异步启动

`st.C` 与 `stl.C` 分支各做一件事：`saves.Go(func(){ idx.saveOnTick(ctx, &mu, st, false, ech) })` 与 `saves.Go(func(){ idx.saveOnTick(ctx, &mu, stl, true, ech) })`。两者传同一个 `&mu` 但 `force` 分别是 `false` 与 `true`，ticker 分别是 `st` 与 `stl`。用 `saves.Go` 而不是直接调用，是因为存索引可能耗时数分钟：直接调用会占住 select 循环，让建索引 tick 与另一路存索引 tick 都排不上队。异步化之后两条节奏并行，`mu` 保证真正落盘的那段互斥。主循环自己不处理存索引错误——`saveOnTick` 内部已经包好消息（`an error occurred during save indexing` / `an error occurred during force save indexing`）、记日志、送 `ech`，主循环只需要继续监听其他 ticker。

### 第十步：saveOnTick 的抢锁分叉

进入 `saveOnTick` 先按 `force` 选 `period` 与 `msg`：普通档取 `saveIndexDuration`，强制档取 `saveIndexDurationLimit`。然后包在 `safety.RecoverFunc` 里执行，防止 panic 打穿 goroutine。**核心分支是 `if !mu.TryLock()`**：普通档抢不到锁就直接 `return nil`——它本来就是"有空才存"的低优先级节奏，错过这一轮无所谓；强制档抢不到锁时执行 `t.Reset(min(idx.saveIndexDuration, idx.saveIndexDurationLimit))`，把触发自己的 ticker 重置成两个周期里较短的那个，然后 `return nil`，**不阻塞在 `mu` 上**。源码注释点明了设计意图：强制档是唯一能覆盖没进 `shouldSaveList` 地址的通道，所以必须尽快再试；但如果用阻塞锁等待，每个失败 tick 都会堆积一个卡住的 goroutine，几小时后就是泄漏。用短周期重置代替排队，让重试次数有界、goroutine 不堆积。

### 第十一步：拿到锁的存索引与收尾重置

抢到锁后 `defer mu.Unlock()` 与 `defer t.Reset(period)` 依次注册——**无论存索引成功还是失败，ticker 都回到自己的正常周期**，锁也一定释放。随后 `idx.saveIndex(grpc.WithGRPCMethod(ctx, "core.v1.Agent/SaveIndex"), force)`。`saveIndex` 自己也有 `saving.CompareAndSwap(false, true)` 防重入，再用 `OrderedRangeConcurrent` 按 `saveIndexConcurrency` 扇出。回调里 `_, queued := idx.shouldSaveList.LoadAndDelete(addr)`：普通档只处理 `queued` 为真的地址（`if !queued && !force { return nil }`），强制档 `force` 为真时对所有地址调 `SaveIndex`——这就是强制档"覆盖没排队地址"的具体实现。若 `SaveIndex` 报 `codes.FailedPrecondition`，同样算跳过；其他错误时，如果 `queued` 为真就把地址重新 `Store(addr, true)` 放回队列，让下一轮存索引重试，避免一次失败丢掉这一代索引。错误经包装后走 `ech`，收尾由两个 defer 释放锁并重置 ticker。

### 第十二步：状态读数怎么回流给运维

四个 ticker 的状态通过两个原子布尔量暴露：`createIndex` 开始时 `indexing.Store(true)`、结束时 `Store(false)`；`saveIndex` 对 `saving` 做同样的事。`indexing` 的 CAS 失败（上一次还在跑）直接返回 nil，所以外部看到的 `IsIndexing() == true` 明确表示"有一次建索引正在跑"，而不是"曾有人请求建索引"。`loadInfos` 每次汇总 `GetStored()` 与 `GetUncommitted()` 到 `uuidsCount`/`uncommittedUUIDsCount`，`NumberOfUUIDs`/`NumberOfUncommittedUUIDs` 把它们暴露出去。gRPC handler 的 `IndexInfo` 把这四个读数组成 `payload.Info_Index_Count` 返回，`IndexDetail` 则把 `indexInfos.Range` 逐地址摊开成 `payload.Info_Index_Detail.Counts`。运维用前者看总体趋势，用后者定位"哪个 agent 一直有未提交向量"。

## 一次操作里数据怎么变

看一个三 agent 集群在默认配置下的十分钟。初始时刻三个 agent 的 `uncommitted` 分别是 500、50、0，`indexInfos` 里存着这份快照，`shouldSaveList` 为空。

第一分钟，`it` 到点，`createIndex(true)` 抢到 `indexing`，先 `loadInfos` 刷新快照。agent A 的 500 大于 `minUncommitted=100`，跳过条件不成立，发起 CreateIndex；agent B 的 50 小于 100 且 `enableLowIndexSkip` 为真，直接跳过；agent C 的 0 命中第一个条件，也跳过。A 建索引成功，`shouldSaveList` 里多了 A 的地址。B、C 的未提交向量继续攒着。

第十分钟，`itl` 到点，`createIndex(false)` 强制档。刷新快照后 B 攒到了 150、C 攒到了 20。两者的 `uncommitted` 都低于阈值 100，但强制档传 `false` 使得跳过条件里的第二个子条件 `(enableLowIndexSkip && info.GetUncommitted() < minUncommitted)` 恒假；第一个子条件 `GetUncommitted() == 0` 对 150 与 20 也都为假。所以 B 和 C **都不会跳过**，都发起 CreateIndex 并成功入队。这正是强制档的意义：把两条长期低于阈值的水位都兜底建一次。建完后 `shouldSaveList` 里三个地址齐全。

假设普通存索引没配（默认关闭），直到第三小时 `stl` 到点，`saves.Go` 起 goroutine 调 `saveOnTick(force=true)`。如果此刻没有普通存索引在跑，`mu.TryLock` 成功，`defer t.Reset(saveIndexDurationLimit)` 注册，`saveIndex(force=true)` 对三个地址都调 SaveIndex，`shouldSaveList` 被 `LoadAndDelete` 清空。若其中一次 SaveIndex 报了非前置条件错误，该地址被重新塞回 `shouldSaveList`，下一轮强制存索引再试。整个过程中 `saving` 布尔量在 SaveIndex 期间为真，`IndexInfo` 能查到。

再看一次"普通存索引撞上强制档"的微观过程。假设运维配了 `AutoSaveIndexWaitDuration=30m`，普通存索引与三小时强制存索引恰好在同一分钟到点：两个 `st.C`/`stl.C` 分支各起一个 goroutine。谁先抢到 `mu` 谁落盘；另一个若来自普通档就直接退出、丢掉这次机会，若来自强制档则把 `stl` 重置成 `min(30m,3h)=30m`，三十分钟后重试。这里 goroutine 数始终是有界的——两个 tick 各起一个、失败者立即返回，不会像阻塞锁那样每轮堆积一个等待者。落盘结束后两个 defer 把锁释放、ticker 回到各自周期，下一次普通存索引要再等三十分钟，强制存索引再等三小时。`IndexDetail` 里三个地址的 `Info_Index_Count` 始终是最近一次 `loadInfos` 的读数，不会半更新——因为 `indexInfos` 的整体替换发生在 `loadInfos` 末尾，读请求要么看到旧快照、要么看到完整的新快照。

## 关键取舍

**省 CPU 与保新鲜之间的取舍落在 `minUncommitted` 上。** 普通建索引按数量阈值跳过，阈值越高建图次数越少、CPU 越省，但未提交向量变成可搜索索引的等待窗口越长。强制档用 `indexDurationLimit` 给这个窗口设上界：无论水位多低，最长三十分钟必建一次。两个旋钮组合起来，既避免了低谷期反复重建，又不让稀疏分片永远不被索引。

**普通/强制双档的"错峰"是为了避免两败俱伤。** 建索引与存索引都重，若两个动作共用同一个 ticker，一次存索引的三分钟会让建索引也延后三分钟；分开四条节奏后，建索引的短 tick 不会被存索引拖住，存索引的 goroutine 也不会反过来阻塞建索引循环。代价是配置面变复杂——运维要理解四个周期与两个上限，这也是 `_index.md` 把它作为生命周期层重点讲的原因。

**抢锁失败用短重试而不是排队，是在选"有界重试"而非"严格及时"。** 强制存索引本来应该尽快覆盖所有地址，但阻塞等锁会让每个失败 tick 堆一个 goroutine。源码宁愿把 ticker 重置成 `min(saveIndexDuration, saveIndexDurationLimit)` 快速再试，也不让 goroutine 堆起来。这里牺牲的是"强制档一定在精确时刻跑"，换的是内存与调度可预测。

**构建结果与落盘解耦，换来失败可恢复。** `createIndex` 不直接存索引，只把地址写进 `shouldSaveList`；存索引 tick 再按队列或强制全量落盘。这样即便 CreateIndex 的 RPC 回复丢了，地址仍在队列里，下一轮 SaveIndex 会补上；反过来 SaveIndex 失败也会把地址放回队列。两道"重排队"让一次瞬时故障不会永久丢掉一代索引。

## 边界与常见误解

- **误解一："强制建索引就是不看任何水位，所有 agent 都建"。** 源码里的跳过条件是 `info.GetUncommitted() == 0 || (enableLowIndexSkip && info.GetUncommitted() < idx.minUncommitted)`，强制档只把第二个子条件关掉，第一个子条件仍在——快照里 `uncommitted` 恰好为零的 agent 依旧跳过。强制档是"不因低于阈值而跳过"，不是"零向量也建图"。
- **误解二："普通存索引默认每三小时跑一次"。** 默认值里只有 `WithSaveIndexDurationLimit("3h")`，没有 `WithSaveIndexDuration`；`saveIndexDuration` 初始为零，在 `Start` 里被归一成 `math.MaxInt64`，所以普通存索引默认关闭，三小时那次是强制存索引。
- **误解三："四个 ticker 在同一个 select 里，所以它们共享一个周期"。** 每个分支只 `Reset` 触发自己的那个 ticker，四条节奏相互独立；"错峰"是独立计时器的自然结果，不是人为排班。
- **误解四："存索引抢不到锁就放弃了"。** 普通档确实放弃这一轮，但强制档会把 ticker 重置成 `min(saveIndexDuration, saveIndexDurationLimit)` 快速重试——放弃的是"此刻"，不是"这一代索引"。
- **误解五："`loadInfos` 失败会让建索引停下来"。** 失败只记 `log.Warnf`，用上一轮快照继续。下一次建索引开始时还会再试一次刷新，所以陈旧快照是可恢复的短暂状态，不是故障锁死。
- **边界：`New` 的三量校验不含 `saveIndexDuration`。** 只配强制存索引上限、把普通存索引留空是合法配置；三个量（普通建、强制建、强制存）同时非正才会被 `ErrInvalidConfig` 挡下。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pkg/manager/index/service/indexer.go` | `Start` / `createIndex` / `saveOnTick` / `saveIndex` | 四 ticker 调度与双档执行 |
| `pkg/manager/index/service/indexer.go` | `indexInfos` / `shouldSaveList` / `loadInfos` | 快照与待存队列的交接 |
| `pkg/manager/index/service/option.go` | `defaultOptions` / `WithIndexingDuration` / `WithMinUncommitted` | 默认值与阈值注入 |
| `pkg/manager/index/usecase/indexer.go` | `New` / `run` | 配置到 option 的映射 |
| `internal/config/index.go` | `AutoIndexCheckDuration` / `AutoSaveIndexDurationLimit` | 运维侧字段定义 |
| `pkg/manager/index/handler/grpc/handler.go` | `IndexInfo` / `IndexDetail` | 状态读数出口 |

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)
- [Vald 官方文档：Index Manager](https://vald.vdaas.org/docs/design/)
- [Go time.Ticker 官方文档](https://pkg.go.dev/time#Ticker)
- [Vald 配置参考](https://vald.vdaas.org/docs/configuration/)

## 与主核 / AI 的关系

**对主核（多模态数据库内核）的借鉴是"把周期任务拆成普通/强制双档"。** 主核的后台整理（如 vacuum、压缩、统计刷新）常面对同样的二选一：频繁跑烧 CPU，稀疏跑留陈旧。vald 的答案是用数量阈值（低水位）控制普通档、用时间上限控制强制档，两者正交。主核若要有类似的后台任务，可以照这个形状设计：一个 `minPending` 控制"够多了才做"，一个 `maxLag` 控制"再不做就超时"，而不是拍一个固定周期。

**第二个借鉴是"抢锁失败用短重试而非阻塞排队"。** 主核的后台任务如果共用互斥锁，慢任务会让快任务堆 goroutine；vald 的 `mu.TryLock` + 强制档短 ticker 重置是一个有界重试的范例。代价是"强制档不一定在精确时刻执行"，换来的是内存与调度可预测——这是后台任务该有的取舍。

**第三个借鉴是"构建与持久化解耦、靠重排队恢复"。** 主核的索引构建与落盘若绑在一次调用里，网络闪断就可能丢掉一次构建成果；vald 用 `shouldSaveList` 这张小映射把两件事接起来，任一侧失败都把地址放回队列，用幂等的 no-op 兜底。这个模式可以直接映射到"先写内存结构、再由后台刷盘"的子系统。

**对 AI 工程的映射**：向量库的增量索引维护是 RAG 系统的隐性问题——嵌入模型更新或文档追加后，索引何时重建、何时持久化，直接决定检索新鲜度。vald 的双档 ticker 给出一个可参考的策略：**低水位省算力、时间上限保新鲜、失败重排队保不丢代次**。把这三个性质做进检索服务的索引维护层，比单纯"每十分钟全量重建"更省心，也更容易向运维解释。

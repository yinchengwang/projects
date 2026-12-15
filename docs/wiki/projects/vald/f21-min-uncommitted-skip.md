---
project: vald
feature: min-uncommitted-skip
title: minUncommitted 低水位跳过：先刷新快照再逐 agent 判定，别为几条向量重建整张图
page_type: feature
schema_version: 2
refs:
  - path: pkg/manager/index/service/indexer.go
    symbols: [createIndex, loadInfos, indexInfos, minUncommitted, shouldSaveList, createIndexConcurrency, NumberOfUncommittedUUIDs]
  - path: pkg/manager/index/service/option.go
    symbols: [WithMinUncommitted, defaultOptions]
  - path: pkg/manager/index/usecase/indexer.go
    symbols: [New]
  - path: internal/config/index.go
    symbols: [Indexer, AutoIndexLength, Bind]
  - path: apis/grpc/v1/payload/payload.pb.go
    symbols: [Info_Index_Count, GetUncommitted]
  - path: pkg/manager/index/service/indexer_test.go
    symbols: [Test_index_createIndex_refreshesInfosBeforeSkip]
---

# minUncommitted 低水位跳过：先刷新快照再逐 agent 判定，别为几条向量重建整张图

## 先讲个场景

一个 vald 集群里有几十个 agent，写入流量并不均匀：热门分片每分钟新增上万条向量，冷门分片一小时才来几十条。`index-manager` 每分钟触发一次普通建索引；如果不加任何判定，它每分钟都会对所有 agent 调用 CreateIndex——热门分片当然需要，可冷门分片那几十条向量也触发一次全图重建，CPU 全花在重复搭建几乎一样的图上。更糟的是，建索引是一次性的重操作：agent 侧要经历删除相、插入相、图结构重排，哪怕未提交队列里只有一条向量，它也要把整张索引重建一遍。

`minUncommitted` 就是给这个浪费踩刹车的旋钮：agent 报告"未提交向量数"低于这个阈值时，普通建索引跳过它，让它继续攒。攒得越多，单次建图的边际成本越低。但跳过不能无限期——所以 index-manager 还有一条长周期的强制建索引通道，保证稀疏分片最多等一个上限周期。这里真正容易被忽略的是**判定用的是哪一份未提交数**：如果用上一轮遗留的快照，一个刚从零涨到高水位的 agent 会被误判成"还是零"而继续跳过；vald 的选择是每次建索引前先 `loadInfos` 刷新快照，用 agent 当前上报的数判定。这一页就把这条"先刷新、再逐 agent 比水位、再决定建不建"的链路拆清楚。

## 一句话职责

`createIndex(ctx, enableLowIndexSkip)` 在抢到 `indexing` 运行位后先 `loadInfos(ctx)` 刷新 `indexInfos`，再对每个 agent 按 `info.GetUncommitted() == 0 || (enableLowIndexSkip && info.GetUncommitted() < minUncommitted)` 判定跳过：只为零或普通档低于阈值时跳过，强制档（`enableLowIndexSkip=false`）只跳过真正为零的 agent，从而避免为极少量未提交向量重建整张图，又不让稀疏分片永久失去索引机会。

## 机制是什么

### 阈值解决的是"建图成本 vs 攒批收益"

图索引的重建成本与未提交向量的数量几乎无关——无论一条还是一万条，agent 都要走一遍完整的删除相与插入相。这意味着每建一次图的边际收益随未提交数量递增：攒一百条再建，一次 CPU 峰值换来一百条可搜索；来一条就建，同样峰值只换来一条。`minUncommitted` 就是把这个直觉变成配置：阈值越高，跳过的 agent 越多，CPU 越省，但向量从写入到可搜索的等待窗口越长。它是可用性换算力的一维旋钮，另一维由强制建索引的时间上限兜底——两者合起来才是完整的"省 CPU 与保新鲜"取舍。

### 跳过判定的两个子条件

`createIndex` 的逐 agent 回调里，跳过条件是一个二段式布尔式：先取 `info, ok := idx.indexInfos.Load(addr)`，只有 `ok` 为真才做判定；判定是 `info.GetUncommitted() == 0 || (enableLowIndexSkip && info.GetUncommitted() < idx.minUncommitted)`。第一段"为零就跳过"对普通档与强制档一视同仁——没有未提交向量，建图毫无意义。第二段"低于阈值就跳过"还要求 `enableLowIndexSkip` 为真，这正是普通建索引 tick 传的值；强制建索引 tick 传 `false`，让第二段恒假，从而覆盖掉那些长期低于阈值的稀疏 agent。**关键理解是：强制档取消的是"低水位跳过"，不是"零向量跳过"。** 一个真为零的 agent 即使被强制 tick 扫到，依旧会被第一段挡下。

<figure class="wiki-viz" data-viz="vald-minuc-curve" data-kind="curve-plot" data-title="minUncommitted 取值与建索引次数、索引新鲜度的取舍曲线"></figure>

### 判定基于刷新后的快照，而不是上一轮的残留

`createIndex` 一进来就先 `loadInfos(ctx)`，注释写得很直白："the skip decision below needs the agents' current uncommitted counts; the snapshot taken after the previous run only reflects what was left right after that run's CreateIndex." 上一轮结束时留下的快照只反映那轮建完的残留——建完通常归零，所以旧快照会低估当前水位。如果拿旧快照判定，一个刚攒到高水位的 agent 会被当成"还是空的"继续跳过，新鲜度就被无形拖长。`loadInfos` 失败时只 `log.Warnf`，沿用旧快照继续——这是"可用性优先"的折中：快照陈旧只是判定不够精确，不该让整个建索引停摆；下一轮还会再试刷新。

### 判定是 per-agent 而不是全局

`indexInfos` 是 `sync.Map[string, *payload.Info_Index_Count]`，按地址独立存每份快照。跳过判定在 `OrderedRangeConcurrent` 的逐地址回调里做，每个 agent 只看自己的 `Uncommitted`。这带来一个重要结果：同一轮建索引里，热门 agent 建、冷门 agent 跳，是**部分执行**而非全有全无。`NumberOfUncommittedUUIDs` 那个全局原子计数只是把 `loadInfos` 读到的各 agent 数加总，给人看总体趋势；它不参与单个 agent 的跳过判定。如果把判定写成"全局未提交数 < 阈值就整体跳过"，冷门分片就永远搭不了热门分片的便车，这正是源码刻意避免的。

### 没有快照就照常建

`ok` 为假（该地址在 `indexInfos` 里没有条目）时，条件整体为假，于是**不跳过**，直接建索引。这是保守选择：拿不到快照就假设"可能有未提交向量"，宁可多建一次也不能漏建。新加入的 agent 在被 `loadInfos` 收录之前就属于这种情况——它第一次遇到建索引 tick 时会被无条件建一次，之后才进入按水位判定的常态。

## 数据结构长什么样

### minUncommitted 字段与默认值

`minUncommitted` 是 `index` 结构体里的 `uint32` 字段，运维侧对应 `internal/config.Indexer.AutoIndexLength`（注意变量名不同名：`AutoIndexLength` 经 `usecase.New` 的 `WithMinUncommitted(cfg.Indexer.AutoIndexLength)` 注入）。`defaultOptions` 里 `WithMinUncommitted(100)` 给出默认值一百，`WithMinUncommitted` 的实现只在 `n > 0` 时赋值——**运维写零不会把阈值关掉，而是保留默认值一百**。这是一个容易踩的坑：想让低水位跳过失效，不能靠配零，得用强制建索引通道（或者把阈值调到极小但非零）。`AutoIndexLength` 在 `Bind()` 里走 `GetActualValue` 环境变量展开，所以它也能被部署环境覆盖。

### Info_Index_Count：判定的数据源

`payload.Info_Index_Count` 是 agent 侧 `IndexInfo` RPC 的回包类型，字段包括 `Stored`、`Uncommitted`、`Indexing`、`Saving`。跳过判定只读 `GetUncommitted()`——也就是 vqueue 里还没被建进图的向量数。`loadInfos` 把每个地址读到的 `*Info_Index_Count` 存进 `indexInfos`，同时把各地址的 `GetStored()` 与 `GetUncommitted()` 原子加总到 `uuidsCount` 与 `uncommittedUUIDsCount`。`IndexInfo` gRPC handler 再把这两个总数与 `IsIndexing()`、`IsSaving()` 组回一个 `Info_Index_Count` 暴露给运维——**同一个消息类型既做内部判定数据源，又做外部状态出口**，但内部读逐地址版本、外部读汇总版本，两者用途不同。

### 跳过之后的数据去向

被跳过的 agent 这一轮什么都不做：不建索引、不写 `shouldSaveList`、不报错。它的未提交向量继续留在 agent 的 vqueue 里，等待下一轮普通 tick 或强制 tick。`shouldSaveList` 只在真正调用了 CreateIndex（成功或其他错误）时才写入——所以"跳过"与"建索引"在待存队列上也有清晰的分界：跳过不留痕，建了才需要后续存。这也保证了待存队列不会因为反复跳过而膨胀。

### 全局计数与逐地址快照的分工

`uuidsCount`（`GetStored()` 总和）与 `uncommittedUUIDsCount`（`GetUncommitted()` 总和）是 `loadInfos` 在遍历所有 agent 时用 `atomic.AddUint32` 累加出来的两个全局读数，供 `NumberOfUUIDs`/`NumberOfUncommittedUUIDs` 暴露。它们的语义是"整个 manager 看到的库存"，用于监控曲线和容量规划——比如看到 `uncommittedUUIDsCount` 长期缓慢上升，说明建索引速度跟不上写入，该调低阈值或缩短周期了。但这两个全局数**不进跳过判定**：判定读的是 `indexInfos` 里该地址自己的那份 `*Info_Index_Count`。这个分工很重要——如果拿全局数判定，一个热点分片把总数顶高就会让所有冷门分片一起被建，或者反过来总数低时把本该建的热点分片也跳掉。逐地址判定让同一轮里冷热分片各走各的分支，互不牵连。

### 测试怎么固定住"先刷新再判定"

`Test_index_createIndex_refreshesInfosBeforeSkip` 是源码里专门钉住这条语义的回归测试。它构造一个 `fakeIndexAgent`，让 `IndexInfo` 返回一个可动态设置的 `uncommitted` 值，同时手工往 `idx.indexInfos` 里塞一个"上一轮残留"的 stale 值，然后调 `createIndex` 数 CreateIndex 被调用了几次。测试用例覆盖了四种组合：stale 为零但当前有积压（普通档仍要建）、stale 低但当前超过阈值（要建）、stale 高但当前为零（跳过）、stale 高但当前低且普通档（跳过）。最后一个断言还检查建完之后 `indexInfos` 里的值等于 agent 当前的实时值——说明收尾的 `loadInfos` 把快照写回了最新。这组测试把"先刷新、用当前值判定"从一句注释变成了可执行的契约。

<figure class="wiki-viz" data-viz="vald-minuc-matrix" data-kind="matrix-grid" data-title="各 agent 的 uncommitted 与跳过判定的格"></figure>

## 怎么实现的

### 第一步：阈值注入与不可为零的约束

`WithMinUncommitted(n)` 只在 `n > 0` 时把值写进 `idx.minUncommitted`，否则保持原值（默认是 `defaultOptions` 里的一百）。这意味着零值选项等价于"不覆盖"，而不是"关掉跳过"。运维如果想让所有 agent 都建索引，感觉上应该把 `AutoIndexLength` 设为零，但实际不会生效——阈值仍是一百。这时该用 `AutoIndexDurationLimit` 强制档来兜底稀疏分片，而不是试图关掉低水位。理解这一点对排障很关键：看到"某 agent 一直没被建索引"时，先查它上报的 `Uncommitted` 是否长期低于阈值，再查强制档周期是否配置正确。

### 第二步：建索引前的快照刷新

`createIndex` 抢到 `indexing.CompareAndSwap(false, true)` 后，`defer idx.indexing.Store(false)` 保证运行位释放，然后立刻 `idx.loadInfos(ctx)`。`loadInfos` 用 discoverer 的 `GetAddrs` 取地址列表；列表为空时把两个计数清零、`indexInfos.Clear()` 返回 nil。非空时用 `RangeConcurrent` 并发调每个 agent 的 `IndexInfo`，把回包存进一个局部 `infoMap`，并原子累加 `Stored` 与 `Uncommitted`。成功后遍历旧 `indexInfos`：新快照里没有的地址删掉，有的覆盖；新快照里多出来的地址再补进旧表。这个"先删旧、再补新"的两遍合并保证 `indexInfos` 最终精确等于本轮读到的集合，不会残留已下线 agent 的旧快照。

### 第三步：刷新失败时的降级路径

`loadInfos` 返回错误时，`createIndex` 不返回错误，只 `log.Warnf("failed to refresh index infos before CreateIndex, using the previous snapshot: %v", err)`，然后继续用现有的 `indexInfos` 做判定。这条降级路径让"某个 agent 的 IndexInfo 超时"不会阻断整轮建索引——其余 agent 的快照仍然有效，照常判定。代价是这个 agent 用自己的旧快照判定：旧值偏低会多建一次（浪费但安全），旧值偏高会跳过一次（损失新鲜度但下一轮纠正）。无论哪种，都是单轮、可恢复的短暂偏差。

### 第四步：逐地址快照读取与跳过判定

`OrderedRangeConcurrent(ctx, idx.client.GetAddrs(ctx), idx.createIndexConcurrency, callback)` 启动扇出。回调第一行 `info, ok := idx.indexInfos.Load(addr)`，紧接着一个复合条件：`if ok && (info.GetUncommitted() == 0 || (enableLowIndexSkip && info.GetUncommitted() < idx.minUncommitted)) { return nil }`。`ok` 为假时不进分支，照常建索引。条件里 `GetUncommitted()` 被调用两次，读的是同一个不可变 protobuf 快照（`loadInfos` 每次 `Store` 整份新对象，不会原地改），所以两次读取一致，不存在"判定中途水位变了"的竞态。

### 第五步：普通档与强制档的同一段代码

两档不是两套实现，而是同一个 `createIndex` 用参数分叉：普通 tick 调 `createIndex(ctx, true)`，强制 tick 调 `createIndex(ctx, false)`。参数直接喂进跳过条件的 `enableLowIndexSkip` 位置。这种设计让两档共享 CAS 防重入、快照刷新、并发扇出、错误分类、入队与收尾刷新等所有逻辑，唯一的区别就是低水位那一项。**可测试性也因此变好**：单元测试 `Test_index_createIndex_refreshesInfosBeforeSkip` 用同一段代码跑不同的 `lowIndexSkip`/`stale`/`live` 组合，验证"旧快照为零但当前有积压时要建""旧快照有积压但当前为零时跳过""强制档遇到当前低水位仍要建"等关键行为。

### 第六步：不跳过时的建索引与入队

通过判定的 agent 调 `getAgentClient(conn).CreateIndex(ctx, &payload.Control_CreateIndexRequest{PoolSize: idx.creationPoolSize}, copts...)`。`FailedPrecondition` 视为 agent 侧的正常拒绝（比如它自己判断没有可建的东西），`log.Debugf` 后返回 nil，不入队；其他错误虽然返回 err，但先把地址 `shouldSaveList.Store(addr, true)`，因为 agent 可能在报错前已建出新代索引。成功则 `LoadOrStore(addr, true)` 入队。跳过、前置条件拒绝、成功、其他错误这四条路径在待存队列上的行为各不相同，低水位跳过是唯一"完全不留痕"的一条。

<figure class="wiki-viz" data-viz="vald-minuc-diff" data-kind="state-diff" data-title="跳过前后 indexInfos 快照的差异"></figure>

## 一次操作里数据怎么变

设 `minUncommitted = 100`，三个 agent 的当前 `Uncommitted` 分别是 500、40、0。普通 tick 到来，`loadInfos` 刷新出这三份快照并存进 `indexInfos`，全局 `uncommittedUUIDsCount` 汇总成 540。逐地址判定：A 的 500 不为零、也不低于阈值，建索引；B 的 40 不为零但低于阈值且 `enableLowIndexSkip=true`，跳过；C 的 0 命中第一段，跳过。`shouldSaveList` 只多了 A 的地址，B 与 C 这一轮既不建也不存。

下一分钟，B 又攒了 70 条，当前变成 110；A 建完后归零，C 还是零。再一轮普通 tick：`loadInfos` 刷新后 A 变零（跳过）、B 变 110（建）、C 仍零（跳过）。`shouldSaveList` 里 B 入队。注意 B 的快照从上一轮的 40 变成了 110——正是"先刷新再判定"让 B 及时越过阈值，没有因为上一轮的 40 被继续跳过。

如果 B 的写入一直稀疏，每分钟只攒两三条，可能连续几十分钟都低于 100，普通档一路跳过。此时 `itl` 强制档到点，传 `enableLowIndexSkip=false` 重跑同一段代码：刷新快照后 B 的 20 条不再触发第二段跳过（条件里 `enableLowIndexSkip && ...` 恒假），也不为零，于是建索引。B 的这批稀疏向量最长等一个 `indexDurationLimit` 周期就被兜底建进图。`uncommittedUUIDsCount` 在强制建完后由收尾的 `loadInfos` 重新汇总，回到零附近。

把视角拉到整个 `shouldSaveList`：跳过分支完全不碰这张映射，而成功与其他错误分支都会往里写地址。也就是说"这一轮谁建了索引"可以从待存队列精确还原——队列里没有 B 和 C，就说明它们被跳过了；队列里多了 A，就说明 A 真的建了。下一轮存索引只按这张队列里的地址落盘，跳过的 agent 不会凭空产生一次没有建图成果的 SaveIndex。`loadInfos` 每轮都重新汇总全部地址，所以就算某 agent 连续跳过几十轮，它的未提交计数也会在全局读数里持续体现，监控不会因为它"没建索引"就把这批向量漏掉——运维能从 `IndexDetail` 的逐地址 `Info_Index_Count` 里直接看到 B 堆到了多少条，再决定要不要调低阈值或缩短强制档周期。

## 关键取舍

**阈值高低直接兑换 CPU 与新鲜度。** 设得高，冷门分片跳过得多、建索引次数少、CPU 省，但向量等待入图的时间长；设得低，新鲜度好但接近"每分钟全量重建"。默认值一百是折中：对每秒几千写入的热门分片几乎总在阈值之上，对冷门分片则挡住无意义的重建。

**刷新快照用一次额外 RPC 换判定准确。** 每次建索引前对所有 agent 调一轮 `IndexInfo`，这是额外开销；但不刷新就会拿上轮残留判定，把刚攒满的 agent 误跳过。源码选择多花一轮轻量 RPC（IndexInfo 只读计数，比 CreateIndex 轻得多），换跳过的准确性。刷新失败时降级用旧快照，不让这个开销变成单点故障。

**强制档是低水位的"超时保险"。** 跳过不能无限期，否则稀疏分片永远进不了图。强制档复用同一段 `createIndex` 代码，只把 `enableLowIndexSkip` 关掉，就得到一条"低水位不豁免、但零向量仍跳过"的兜底路径。用参数分叉而不是复制实现，保证了两档行为不会漂移。

**per-agent 判定保留部分执行能力。** 判定放在逐地址回调里，同一轮里热门分片建、冷门分片跳。全局计数只用于展示，不参与判定——这让跳过决策精确落到每个 agent，不会因为某个热点分片的水位高就顺带把冷门分片也建了（或反过来）。

## 边界与常见误解

- **误解一："配 `AutoIndexLength: 0` 就能关掉低水位跳过"。** `WithMinUncommitted` 只在 `n > 0` 时赋值，零等价于"不覆盖"，阈值还是默认的一百。要兜底稀疏分片应该用强制建索引周期，而不是指望把阈值设零。
- **误解二："强制档不看水位，所以零向量的 agent 也会建索引"。** 跳过条件的第一段 `info.GetUncommitted() == 0` 对两档都生效。强制档只关掉第二段低水位判定，真正为零的 agent 依旧跳过。
- **误解三："判定用上一轮留下的快照就够了"。** 上一轮的快照只反映建完后的残留（通常为零），拿它判定会把刚攒满的 agent 误判成空。源码每次先 `loadInfos` 刷新，测试专门覆盖了这个行为。
- **误解四："跳过是全局决定，一轮里要么全建要么全跳"。** 判定在 `OrderedRangeConcurrent` 的逐地址回调里做，每个 agent 看自己的 `Uncommitted`。全局 `NumberOfUncommittedUUIDs` 只是汇总展示，不进判定。
- **边界：没有快照的 agent 照常建索引。** `indexInfos.Load(addr)` 的 `ok` 为假时条件整体为假，不跳过。新上线还没被 `loadInfos` 收录的 agent 会先被无条件建一次。
- **边界：刷新失败只告警不中断。** `loadInfos` 报错时沿用旧快照，建索引继续；这是单轮可恢复的短暂偏差，不会让整轮停摆。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pkg/manager/index/service/indexer.go` | `createIndex` | 跳过判定的主函数，两档共用 |
| `pkg/manager/index/service/indexer.go` | `loadInfos` / `indexInfos` | 快照刷新与逐地址数据源 |
| `pkg/manager/index/service/option.go` | `WithMinUncommitted` / `defaultOptions` | 阈值注入与默认值一百 |
| `internal/config/index.go` | `AutoIndexLength` | 运维侧阈值字段 |
| `apis/grpc/v1/payload/payload.pb.go` | `Info_Index_Count` / `GetUncommitted` | 判定所读的未提交计数 |
| `pkg/manager/index/service/indexer_test.go` | `Test_index_createIndex_refreshesInfosBeforeSkip` | 固定"先刷新再判定"的回归测试 |

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)
- [Vald 官方文档：Index Manager](https://vald.vdaas.org/docs/design/)
- [Go sync.Map 官方文档](https://pkg.go.dev/sync#Map)
- [Vald 配置参考](https://vald.vdaas.org/docs/configuration/)

## 与主核 / AI 的关系

**对主核（多模态数据库内核）的借鉴是"按边际收益决定是否做重操作"。** 图索引重建的成本与批量大小近乎无关，所以攒批比逐个处理划算。主核的 vacuum、后台压缩、统计刷新都有类似形状：设置 `minPending` 阈值，低于就跳过，再用一个时间上限兜底。vald 的具体实现给出两个细节值得照抄——判定要读"当前"状态而非上轮残留（刷新优先于判定），以及判定要按分区/分片逐个做而非全局汇总（保留部分执行能力）。

**第二个借鉴是"零值配置语义要讲清楚"。** `WithMinUncommitted(0)` 不表示关掉跳过而是保留默认值，这类"零值=不覆盖"的 functional option 约定在配置系统里很常见，也很容易让运维误用。主核若采用类似模式，应当在字段注释与文档里显式说明零值的含义，并给出"真正想关掉该机制"的正确做法（这里是走强制档）。

**对 AI 工程的映射**：RAG 系统的向量索引维护常有"增量入库就重建索引"的朴素实现，写入稀疏时 CPU 浪费明显。vald 的低水位跳过给出一个可落地的策略——设一个最小未提交数阈值，攒够再建，并用长周期强制档保证新鲜度上界。把这条做进向量服务的索引维护层，可以在不牺牲太多新鲜度的前提下显著降低重建频率；而"先刷新当前计数再判定"这一点，提醒我们在做类似跳过决策时不要拿上一次的缓存当现状。

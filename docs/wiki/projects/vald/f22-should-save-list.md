---
project: vald
feature: should-save-list
title: shouldSaveList 待存队列：建索引失败的 agent 也留队，下一轮存索引再试一次
page_type: feature
schema_version: 2
refs:
  - path: pkg/manager/index/service/indexer.go
    symbols: [shouldSaveList, createIndex, saveIndex, saveOnTick, loadInfos, Start]
  - path: pkg/manager/index/service/option.go
    symbols: [WithSaveConcurrency, WithSaveIndexDuration, WithSaveIndexDurationLimit]
  - path: pkg/manager/index/usecase/indexer.go
    symbols: [New]
  - path: internal/net/grpc/codes/codes.go
    symbols: [FailedPrecondition]
  - path: internal/net/grpc/status/status.go
    symbols: [FromError]
  - path: pkg/manager/index/service/indexer_test.go
    symbols: [Test_index_createIndex_queuesOnError, Test_index_saveIndex_requeueOnError]
---

# shouldSaveList 待存队列：建索引失败的 agent 也留队，下一轮存索引再试一次

## 先讲个场景

index-manager 每分钟建一次图索引、每隔几小时把图写进持久存储。建索引与存索引不在同一次 RPC 里：agent 侧 `CreateIndex` 只是把未提交向量并进图，`SaveIndex` 才是把整份图压缩落盘。两个动作之间靠一张小小的映射衔接——`shouldSaveList`，一个 `sync.Map[string, bool]`，键是 agent 地址，值只是占位。它的语义只有一句："这个地址建过索引，下一轮存索引时要去看看"。

这张队列最容易被低估的地方，是它对**失败**的处理。直觉上，只有 `CreateIndex` 成功的 agent 才该进待存队列；失败的没建出东西，存什么？vald 的源码偏偏反着做：除了 `FailedPrecondition`（agent 明确说当前状态不允许建）算跳过不入队，**其他任何错误都会把地址写进 `shouldSaveList`**。原因是建索引不是原子的——agent 可能已经走完删除相、开始插入新向量，随后统计导出或 k8s 上报出错，RPC 返回了错误，但新的一代索引其实已经建出来了。如果不把它留队，这一代索引就永远不会落盘，agent 一重启就白建了。SaveIndex 在 agent 侧对"没有新东西"是 no-op，所以多存一次几乎零成本，漏存一次却可能丢代次。这一页就把这张队列的入队、出队、失败重排队与强制档全量覆盖讲清楚。

## 一句话职责

`shouldSaveList` 是建索引与存索引之间的待存地址集合：`createIndex` 成功或遇非前置条件错误时用 `LoadOrStore(addr, true)` 入队，`saveIndex` 普通档用 `LoadAndDelete(addr)` 只存队列里的地址、失败时把 `queued` 的地址重新 `Store` 回去，强制档 `force=true` 则扫全部 agent 而不看队列，从而让一次失败不会永久丢掉已经建出的那代索引。

## 机制是什么

### 一张占位映射撑起建存之间的交接

`shouldSaveList` 的类型是 `sync.Map[string, bool]`，定义在 `index` 结构体里。值 `bool` 不承载信息，只因为 Go 的 `sync.Map` 需要一个值类型——真正有用的是"键在不在"。`createIndex` 负责往里写：RPC 成功写、非 `FailedPrecondition` 的错误也写；`saveIndex` 负责往外取：`LoadAndDelete(addr)` 拿到就存、没拿到且不是强制档就跳过。这张映射把"建索引"与"存索引"解耦成两个独立节奏——建索引 tick 每分钟跑，不关心存；存索引 tick 按自己的周期跑，只处理队列里积攒的地址。

### 为什么失败也要入队

源码在 `createIndex` 的错误分支写了一段很长的注释，核心是："The agent may have built a new index generation before failing (e.g. canceled after the delete phase, statistics or k8s export errors, a lost reply), so queue it for the next save tick anyway; SaveIndex is a no-op on the agent when nothing new was built." 建索引是多阶段的：删除旧向量、插入新向量、更新统计、导出元数据，中间任一步出错都会让 RPC 返回错误，但前一步可能已经改动了图。从 manager 的视角看，唯一安全的做法是"宁可多存、不可漏存"——多存一次 SaveIndex 是 no-op，漏存一次就可能让已经建出的新索引在重启后丢失。这就是失败入队的根本原因：**用一次廉价的额外存索引，换一代索引不白建**。

### 前置条件是唯一的例外

`FailedPrecondition` 是唯一的"不算失败"的错误码：`status.FromError(err)` 取到状态码后，若 `st.Code() == codes.FailedPrecondition`，`createIndex` 只 `log.Debugf` 一句就 `return nil`，不入队、不报错。这对应 agent 侧主动拒绝——比如它判断自己没有可建的东西、或者状态机不允许此刻建索引。这类拒绝意味着"确实没建出新东西"，所以不需要后续存索引。其他错误码（超时、取消、内部错误等）无法做出这个保证，一律入队。区分两种错误让队列不会塞满"明确什么都没做"的地址，同时又兜住"做了但报错"的地址。

<figure class="wiki-viz" data-viz="vald-savelist-collection" data-kind="collection-state" data-title="shouldSaveList 里此刻排队的 agent 地址集合"></figure>

### 取出即删除：队列是"待办"不是"历史"

`saveIndex` 对每个地址调用 `_, queued := idx.shouldSaveList.LoadAndDelete(addr)`——取值同时删除。这意味着一个地址被存索引流程拿走后，队列里就不再有它；下一次建索引若又成功，会重新 `LoadOrStore` 把它放回去。队列因此始终表示"尚未被存索引处理过"的待办集合，而不是"建过索引的历史集合"。普通档 `if !queued && !force { return nil }`——没排队又不是强制档，就直接跳过这个 agent。这个"取出即删"的设计有个微妙后果：如果 SaveIndex 失败，必须把地址重新 `Store` 回去，否则这次待办就丢了——源码在错误分支里正是这么做的。

### 强制档绕过队列

`saveOnTick` 调 `saveIndex(ctx, force)` 时，`force` 来自 ticker：普通存索引 tick 传 `false`，强制存索引 tick 传 `true`。`saveIndex` 里的判断是 `if !queued && !force { return nil }`——`force` 为真时这个条件恒假，所以**强制档对所有地址都调 SaveIndex**，无论它们在不在队列里。这是强制档独有的能力：覆盖那些"建索引成功但入队后队列状态被并发改动"或"从没排过队但需要兜底存一次"的 agent。普通档只处理队列，省事；强制档全量覆盖，兜底。两者配合，让"大部分时候按队列存、偶尔全量兜底"成为默认策略。

## 数据结构长什么样

### index 结构体里的位置

`shouldSaveList sync.Map[string, bool]` 与 `indexInfos sync.Map[string, *payload.Info_Index_Count]` 相邻定义，前者管"待存"，后者管"快照"。两个映射一个写入侧（建索引产出的待办）、一个读取侧（建索引判定用的水位），互不混淆。建索引tick 会同时碰两者：`loadInfos` 刷新 `indexInfos`，逐地址判定后把结果写进 `shouldSaveList`；存索引 tick 只碰 `shouldSaveList`，不读 `indexInfos`。

### 并发安全靠 sync.Map 的方法语义

`LoadOrStore(addr, true)` 是原子的"有则取、无则存"：多个建索引回调（受 `createIndexConcurrency` 限制但可能并发）同时写同一个地址时，只有一个会真的插入，其余拿到已存在的 `ok=true`，源码据此 `log.Debugf("addr %s already queued for saveIndex")` 后返回 nil。这个幂等性很重要——同一地址被多轮建索引重复入队不会让队列膨胀成多条（映射按地址去重），也不会让同一地址在内存里留下多个布尔值。`LoadAndDelete(addr)` 同样是原子的：存索引并发扇出时，每个地址只会被一个回调取出，不会出现"两次都以为自己拿到了待办"的竞态。

### 与创建/保存并发度的关系

`createIndex` 用 `OrderedRangeConcurrent(ctx, GetAddrs(ctx), createIndexConcurrency, callback)` 扇出，入队动作发生在这个回调里；`saveIndex` 用 `OrderedRangeConcurrent(ctx, GetAddrs(ctx), saveIndexConcurrency, callback)` 扇出，出队动作发生在它的回调里。两个并发度在 `usecase.New` 里都取 `cfg.Indexer.Concurrency`（源码注释说明没有独立的 save-concurrency 键）。高并发下同一地址可能同时被建索引回调写、被存索引回调取——`sync.Map` 的方法语义保证这两个动作是原子的，`LoadOrStore` 与 `LoadAndDelete` 谁先谁后只会决定这次存索引看不看得见最新入队，不会破坏映射的一致性。

### 两道回归测试钉住队列语义

源码里有两个测试把这张队列的行为固定成契约。`Test_index_createIndex_queuesOnError` 用五种 `createErr` 组合验证入队判定：成功入队、`Internal`（建完后统计导出失败）入队、`Canceled`（删除相之后被取消）入队、`Unavailable`（回复丢失）入队，只有 `FailedPrecondition`（没什么可建）不入队——每条断言都检查 `shouldSaveList` 里有没有该地址。`Test_index_saveIndex_requeueOnError` 则用六种组合验证出队与重排队：排队地址保存失败仍留在队列、强制保存排队地址失败也留下、成功保存出队、`FailedPrecondition` 跳过也出队、强制保存未排队的地址失败不入队、未排队又非强制根本不调 SaveIndex。这两张用例表基本就是本节所有规则的忠实镜像——它们是"失败也入队、失败要放回、强制不看队列"这三条最反直觉语义的可执行证明。

### 前置条件错误码的来源

`FailedPrecondition` 在 vald 里是 `internal/net/grpc/codes` 包对 gRPC 同名状态码的再导出（`FailedPrecondition = codes.FailedPrecondition`），判定通过 `status.FromError(err)` 拿到 `*Status` 后比 `st.Code()`。这个状态位是 agent 侧主动表达的"当前状态不允许这个操作"，manager 只负责按码分流：建索引侧把它当跳过、存索引侧把它当跳过并出队。把错误码判断集中在 `status.FromError` 这个入口，而不是散落在字符串匹配里，保证了建与存两侧对前置条件的理解完全一致。

<figure class="wiki-viz" data-viz="vald-savelist-error-flow" data-kind="flow-chart" data-title="CreateIndex 返回 FailedPrecondition 与其他错误的分叉"></figure>

## 怎么实现的

### 第一步：建索引回调的成功与失败分叉

`createIndex` 的逐地址回调里，通过判定的 agent 调 `CreateIndex`，随后按结果分三条路。成功：`shouldSaveList.LoadOrStore(addr, true)`，若 `ok` 为真说明已在队列（记 Debug），返回 nil。错误：先 `status.FromError(err)`，取到 `st` 且 `st.Code() == codes.FailedPrecondition` 时只记 Debug 并 `return nil`，不入队。其他错误：`shouldSaveList.Store(addr, true)`，记 Warn，`return err`。三条路里只有前置条件拒绝不留痕，其余两条都让地址进入待存队列。

### 第二步：为什么用 LoadOrStore 而不是 Store

成功分支用 `LoadOrStore` 是因为它要区分"首次入队"与"已在队列"，后者只记一条 Debug 日志避免刷屏；错误分支直接用 `Store` 是因为无论之前在不在队列，都要保证地址在队列里（`Store` 覆盖写同值，幂等）。两个方法的选择体现了对日志噪音的考虑：高 QPS 下同一地址反复建索引成功是常态，每次都 Warn/Debug 会淹没真正的问题；`LoadOrStore` 返回的 `ok` 让"重复入队"降格成一条安静的 Debug。

### 第三步：存索引 tick 如何穿过队列

`Start` 的 `st.C` 与 `stl.C` 分支分别 `saves.Go(func(){ saveOnTick(ctx, &mu, st|stl, false|true, ech) })`。`saveOnTick` 按 `force` 选好 period 与 msg 后，用 `mu.TryLock()` 保证两类存索引互斥，拿到锁就调 `saveIndex(ctx, force)`。`saveIndex` 先用 `saving.CompareAndSwap(false, true)` 防重入，然后 `OrderedRangeConcurrent` 扇出。普通档下，没排队的地址在 `if !queued && !force { return nil }` 处被挡下——这是队列真正起作用的地方：它把"该存哪些 agent"从"所有 agent"收窄到"建过索引的那批"。

### 第四步：取出即删与失败重排队

`_, queued := idx.shouldSaveList.LoadAndDelete(addr)` 把地址从队列摘掉。随后调 agent 的 `SaveIndex(ctx, emptyPayload, copts...)`。若成功，返回 nil，地址不再在队列里——它的待办已完成。若报错且 `st.Code() == codes.FailedPrecondition`，同样算跳过，返回 nil；注意**此时地址已被 `LoadAndDelete` 取走且不会放回**，因为前置条件拒绝意味着 agent 侧没存、也没必要再存——这对应建索引侧的同码处理。若报其他错误：`if queued { idx.shouldSaveList.Store(addr, true) }` 把原本排过队的地址放回队列，记 Warn，返回 err。放回队列是关键：这次 SaveIndex 失败可能是暂时的（对象存储抖动、agent 重启），下一轮存索引会从队列里重新拿到它再试一次。

### 第五步：强制档覆盖没排队的地址

`force=true` 时，`if !queued && !force` 恒假，所以每个地址都会走到 `SaveIndex`。此时 `queued` 的值只影响错误分支：若 `queued` 为真（该地址本来就在队列里），失败时放回；若 `queued` 为假（强制档新覆盖的地址），失败时不放回——因为强制档本来就不是靠队列驱动的，下一个强制周期会再次全量覆盖它。这个细节避免了强制档一次失败就把大批"从没排队"的地址塞进队列，让队列在强制档之后不会无意义膨胀。

<figure class="wiki-viz" data-viz="vald-savelist-retry-trace" data-kind="trace-path" data-title="一次建索引失败后到下一轮存索引的轨迹"></figure>

## 一次操作里数据怎么变

设两个 agent：A 建索引成功、B 的 CreateIndex 报了内部错误（但 agent 侧其实已经建出新代索引）。建索引 tick 结束，`shouldSaveList` 里有 A、B 两个地址。

普通存索引 tick 到来，`saveOnTick(force=false)` 拿锁、调 `saveIndex`。扇出回调对 A：`LoadAndDelete(A)` 得到 `queued=true`，调 SaveIndex 成功，A 的待办完成，队列里不再有 A。对 B：`LoadAndDelete(B)` 得到 `queued=true`，调 SaveIndex 也成功，B 的待办同样完成——尽管它的 CreateIndex 当时报了错，但那代索引被成功存下，没有白建。队列现在为空。

再看失败版本：B 的 SaveIndex 返回内部错误。`LoadAndDelete(B)` 已经把 B 取走，错误分支 `if queued { Store(B,true) }` 把它放回。队列里又只剩 B。下一个普通存索引 tick 到来，B 被重新取出再试；若这次成功，队列清空；若继续失败，继续放回。地址在队列里一直留到存成功为止，不会因为一次瞬时故障丢掉那代索引。

强制存索引 tick 到来时，即使队列是空的，也会对所有地址调 SaveIndex。假设 C 从未建过索引、从没进过队列，强制档照样给它发一次 SaveIndex——agent 侧若没有新东西就是 no-op。若这次对 C 的 SaveIndex 失败，`queued=false`，错误分支不放回，C 不会进队列；下一个强制周期会再覆盖它。

再追踪一次"建索引失败入队"的完整轨迹：B 的 CreateIndex 报了 `Unavailable`（回复丢失），manager 无从知道 agent 侧是否已建完，于是 `Store(B,true)` 入队并 `return err`，错误经 `Start` 送进 `ech` 记为一次告警，但队列里 B 的待办不受影响。下一个普通存索引 tick 若撞上强制存索引正在持锁，普通档 `mu.TryLock` 失败直接退出，B 继续留在队列；再下一个普通 tick 拿到锁，`LoadAndDelete(B)` 把 B 取出，SaveIndex 成功，B 出队。整条轨迹里 B 从"建索引报错"到"存索引成功"跨越了两个 tick 周期，靠的正是队列把中间状态稳稳接住。若中间某次 SaveIndex 也失败，`if queued { Store(B,true) }` 再把它放回，轨迹继续延长，直到某次成功为止——不会有一次失败让 B 从队列里消失。

这段轨迹还说明"错误上报"与"待办保留"是两条独立的线：B 的 CreateIndex 错误经 `ech` 送到 usecase，触发一次日志/指标告警；与此同时队列里的 B 待办照常保留。运维看到告警时，可以确信这个地址的存索引任务没有丢，会在后续 tick 里自动重试——不需要人工干预，也不会因为错误被"消费掉"就从待办里消失。

## 关键取舍

**用一次廉价的多余存索引换"不丢代次"。** 建索引失败也入队，代价是 SaveIndex 可能被多调几次（agent 侧 no-op），收益是那些"报错前已经建出新索引"的 agent 不会漏存。这个取舍在"建索引非原子"的前提下几乎必然正确——SaveIndex 的成本远低于丢一代索引的代价。

**队列是待办而非历史，靠重排队实现重试。** `LoadAndDelete` 取出即删让队列保持精简，失败时用 `Store` 放回实现重试。相比"用布尔标志位标记成功/失败"的方案，这种"取出-失败-放回"的循环更简单，且天然支持任意次重试。

**普通档按队列、强制档全量，覆盖两个极端。** 普通档省事，只处理建过索引的地址；强制档兜底，扫全部地址。两者由同一个 `saveIndex` 的 `force` 参数分叉，共享并发扇出与错误分类逻辑，行为不会漂移。

## 边界与常见误解

- **误解一："建索引失败的 agent 不该存索引"。** 源码明确把非 `FailedPrecondition` 的错误地址入队，因为 agent 可能在报错前已建出新代索引；SaveIndex 对"没新东西"是 no-op，多存一次几乎零成本。
- **误解二："前置条件错误也算失败，要入队重试"。** 正好相反：`FailedPrecondition` 是唯一被当成"正常跳过"的错误码，不入队、不报错。它代表 agent 明确拒绝且什么都没做。
- **误解三："强制存索引也只看队列里的地址"。** `force=true` 让 `if !queued && !force` 恒假，强制档对所有地址调 SaveIndex，不看队列。队列只约束普通档。
- **误解四："SaveIndex 失败后地址从队列里消失了"。** 若该地址原本 `queued=true`，错误分支会 `Store(addr,true)` 放回，下一轮再试；只有强制档新覆盖的、原本没排队的地址失败时不放回。
- **边界：`LoadOrStore` 保证重复入队幂等。** 同一地址被多轮建索引成功写队列时，只有第一次真的插入，其余拿到 `ok=true` 只记 Debug，队列不会膨胀。
- **边界：`mu.TryLock` 与 `saving` 两道保护。** 两类存索引 tick 先抢 `mu`，`saveIndex` 自己还有 `saving.CompareAndSwap` 防重入；前者管"哪类 tick 在落盘"，后者管"是否已有 SaveIndex 在跑"。
- **边界：SaveIndex 报前置条件也会出队。** `LoadAndDelete` 已经把地址取走，若此时报 `FailedPrecondition`，源码不把地址放回——agent 明确表示"没什么可存"，这次待办就算完成了。
- **边界：队列按地址去重，不按代次计数。** 同一个地址连续多轮建索引成功，`LoadOrStore` 只会保留一条记录；它表达的是"这个地址有待存的事"，而不是"攒了几代待存"。存一次会把该地址当前所有未落盘的成果一起写走，所以按地址记账足够。
- **边界：存索引失败的上报与重排队互不替代。** 错误经 `ech` 上报给 usecase 记指标/日志，但队列的重排队独立进行——不会因为错误被上报就从队列里移除，也不会因为重排队就吞掉错误不上报。运维看到告警时能确定该地址的待办仍在下一轮队列里。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pkg/manager/index/service/indexer.go` | `shouldSaveList` | 待存地址映射 |
| `pkg/manager/index/service/indexer.go` | `createIndex` | 成功/失败入队分叉 |
| `pkg/manager/index/service/indexer.go` | `saveIndex` | 出队、失败重排队、强制覆盖 |
| `pkg/manager/index/service/indexer.go` | `saveOnTick` | force 参数来源与抢锁 |
| `internal/net/grpc/status/status.go` | `FromError` | 取状态码判定前置条件 |
| `internal/net/grpc/codes/codes.go` | `FailedPrecondition` | 唯一"跳过不入队"的错误码 |

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)
- [Vald 官方文档：Index Manager](https://vald.vdaas.org/docs/design/)
- [Go sync.Map 官方文档](https://pkg.go.dev/sync#Map)
- [gRPC 状态码参考](https://grpc.io/docs/guides/status-codes/)

## 与主核 / AI 的关系

**对主核（多模态数据库内核）的借鉴是"构建与持久化解耦、用待办队列衔接"。** 主核的后台构建（如索引创建、物化视图刷新）与刷盘常绑在一次调用里，网络抖动就可能丢掉一次构建成果。vald 用一张小映射把两步接起来，任一侧失败都把地址放回队列，用幂等的 no-op 兜底。这个模式可以直接映射到"先写内存结构、再由后台刷盘"的子系统——待办集合是"待办"不是"历史"，取出即删、失败放回，简单且天然支持重试。

**第二个借鉴是"区分'明确没做'与'做了但报错'"。** `FailedPrecondition` 与"其他错误"的分叉，本质是区分两类失败：前者确定没有副作用，可以安静跳过；后者可能有副作用，必须保守重试。主核在处理后台任务的错误时也该做类似区分——不是所有错误都值得重试，但"无法确认有没有副作用"的错误必须重试。

**对 AI 工程的映射**：向量索引的"建图→落盘"两步在 RAG 系统里同样存在，增量建图失败后要不要重试落盘，直接关系索引持久性。vald 的待存队列给出一条实用策略：**建图失败也留队（因为可能已部分完成），用幂等 no-op 让多存一次几乎免费，用重排队让瞬时故障不丢代次**。把这条做进向量服务的索引维护层，可以显著降低"建了却没存、重启后白建"的概率。

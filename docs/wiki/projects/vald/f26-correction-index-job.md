---
project: vald
feature: correction-index-job
title: correction 纠偏作业总览：按 agent 顺序流式读 id，对齐时间戳与副本数
page_type: feature
schema_version: 2
refs:
  - path: pkg/index/job/correction/service/corrector.go
    symbols: [correct, Start, loadReplicaInfo, getLatestObject, correctTimestamp, correctOversupply, correctShortage, deferFailure, reached]
  - path: pkg/index/job/correction/service/options.go
    symbols: [defaultOpts, WithIndexReplica, WithDiscoverer, WithGateway, WithStreamListConcurrency]
  - path: pkg/index/job/correction/usecase/corrector.go
    symbols: [run, New, Start, PreStop, SIGTERM]
  - path: pkg/index/job/correction/config/config.go
    symbols: [Data, Corrector, New]
  - path: internal/config/corrector.go
    symbols: [Corrector, Bind, IndexReplica, StreamListConcurrency, KVSBackgroundSyncInterval, KVSBackgroundCompactionInterval]
  - path: internal/db/kvs/pogreb/pogreb.go
    symbols: [DB, New, Get, Set, Close]
  - path: internal/net/grpc/client.go
    symbols: [OrderedRange, OrderedRangeConcurrent]
---

# correction 纠偏作业总览：按 agent 顺序流式读 id，对齐时间戳与副本数

## 先讲个场景

三副本集群跑了几个月，你打开监控发现同一个向量 ID 在三台 agent 上的时间戳不一样：A 上是昨天的、B 上是今天的、C 上压根没有。这不是 bug 的后果，而是分布式写入的日常——某次 Insert 只打到了两台、某次 UpdateTimestamp 被一台拒了、某台 agent 重启后丢了一个副本。读写路径上的 quorum 与广播能容忍这种参差，但积少成多会让召回率悄悄下降。

于是运维拉起一个 correction job：一个独立的 K8s Job。它先问 gateway 要一份 `IndexDetail`，按 `stored + uncommitted` 把 agent 从多到少排序，然后按这个顺序逐台流式读出 `id + timestamp`，每读到一个 id 就回头问后面那些 agent 这个 id 在不在、时间戳是多少；发现旧的就推到最新，发现缺的就补，发现多的就裁。一轮跑完，集群里每个 id 的时间戳和副本数都朝配置值收敛。这是一页总览：把"排序—流式读—三类纠偏—收尾汇总"这条主干讲清楚，具体的补齐与裁剪留在 f27/f28。

## 一句话职责

`correction` job 的 `Start` 先从 gateway 拉 `IndexDetail` 并按 `stored+uncommitted` 逆序排 agent，再用 `OrderedRange` 逐台建立 `StreamListObject` 流；每个 id 经 `checkedList` 去重后调 `loadReplicaInfo` 收集其余 agent 的时间戳，`found`/`skipped`/`latest` 决定走 `correctTimestamp`、`correctShortage` 还是 `correctOversupply`；收尾把未到达 agent、副本信息不全、超限丢弃与真实失败合成一条错误返回。

## 机制是什么

### 它解决什么

**第一，把"副本对齐"做成一次性离线作业。** 在线写路径要低延迟，不能为了纠正历史遗留的副本差异而阻塞请求；correction job 是独立进程，带自己的 discoverer、gateway 客户端和退出码，专门做需要全表扫描的慢活。它不挂在 index-manager 的 ticker 上，也不参与在线请求的 quorum 判定。

**第二，用"源 agent + 其余副本"的两方视图推导三方操作。** 流式读 id 时，当前 agent 是源（它提供的向量可能就是最新的），其余 agent 通过 `GetTimestamp` 提供副本视图。源码里有个关键不变量：源 agent 永远不在 `found` 里——`loadReplicaInfo` 遇到 `originAddr` 直接跳过。这样 `found` 的数量加上源 agent 自己就是当前副本数，`diff = indexReplica - (len(found)+1)` 的正负直接决定补还是裁。

**第三，让大规模纠偏不会把内存吃穿。** 每个 id 处理完就把 id 写进 pogreb 持久化的 `checkedList`，下一台 agent 流到同一个 id 时直接跳过；失败 id 只保留前 `maxReportedFailures=100` 条，其余只计 `dropped` 数。两者分离让"已检集合"和"失败明细"用不同的内存策略：前者落盘，后者有上限。

### 它不解决什么

- **不做实时纠偏**。它是离线批处理，一轮跑完就退出；运行期间新写入的向量（时间戳晚于 `start`）会被跳过。
- **不保证线性一致**。agent 按序处理，但 id 在 errgroup 里并发纠偏；同一 id 只在一个源 agent 的流里处理一次，跨 id 之间无序。
- **不修正索引图内部**。它调的是 `GetObject`/`Insert`/`Update`/`Remove` RPC，改的是向量对象与时间戳；图更新由 agent 内部承担。
- **不重试被拒的纠正**。某 agent 拒绝 Insert/Remove 时，该 id 记为 `errReplicaCorrectionFailed`，进 failures 列表，不在本轮重试。

### 上下游是谁

- **上游**：K8s Job 拉起的独立二进制，`config.Data.Corrector` 提供 `IndexReplica`、`StreamListConcurrency`、gateway 与 discoverer 配置、KVS 同步与压缩间隔。
- **下游**：agent 侧 `StreamListObject`、`GetTimestamp`、`GetObject`、`UpdateTimestamp`、`Insert`、`Remove`、`Update` 七个 RPC。
- **邻居**：creation/save/deletion job 与它共享 discoverer 客户端骨架，但只有 correction job 需要 gateway 客户端来拉 `IndexDetail`。

<figure class="wiki-viz" data-viz="vald-corrt-seq" data-kind="sequence-diagram" data-title="correction 从排序到流式读 id 再到三类纠偏的时序"></figure>

## 数据结构长什么样

### `correct` 结构体与 functional option

`correct` 结构体持有 `eg errgroup.Group`、`discoverer discoverer.Client`、`gateway vc.Client`、`connCache vc.ConnCache`、`checkedList pogreb.DB`，三个原子计数 `checkedIndexCount`/`correctedOldIndexCount`/`correctedReplicationCount`，以及四个参数 `indexReplica`、`streamListConcurrency`、`backgroundSyncInterval`、`backgroundCompactionInterval`。`Corrector` 接口暴露 `Start`、`StartClient`、`PreStop` 与三个 metrics 方法。字段声明顺序本身就是一条依赖链：连接类字段在前、计数器居中、节奏参数在后——`New` 先应用 functional option 填连接与参数，再打开 KVS，最后才对外暴露。

`defaultOpts` 设 `WithStreamListConcurrency(200)`、`WithErrGroup(errgroup.Get())`、`WithKVSSyncInterval("5s")`。`WithIndexReplica(num)` 对 `num <= 1` 返回 critical option 错误 `ErrIndexReplicaOne`——副本数为一没有纠偏意义。`WithDiscoverer` 与 `WithGateway` 都是 critical option，任一为 nil 就让 `New` 失败。`WithStreamListConcurrency(num)` 对非正数返回 `ErrInvalidOption`。这个分层让"必须有的连接"和"可以默认的节奏参数"分开：没有连接纠偏无从谈起，并发度用默认值就能跑。

`New` 应用 option 时把 critical 与非 critical 分开处理：`errors.ErrCriticalOption` 类型断言命中就 `log.Error` 并直接返回错误，其余只 `log.Warn` 继续。这意味着写错的 KVS 间隔只会降低性能而不会让 Job 起不来，但 gateway 配错就一定失败——这是"配置缺项时尽量启动"与"关键依赖缺失必须 fail-fast"的平衡。

### `checkedList`：落盘的已检 id 集合

`New` 在 `os.TempDir()/checked` 下打开 `checked_id.db`（pogreb KV），带后台同步与压缩间隔。每个 id 处理前 `c.checkedList.Get(id)`，命中就跳过；处理完在 defer 里 `c.checkedList.Set(id, []byte(""))`，再 `checkedIndexCount.Add(1)`。pogreb 是 append-only 的持久化 KV，即使 Job 中途崩溃，重启后已处理过的 id 不会重复纠偏——这对动辄几百万向量的集群很重要。`PreStop` 里 `checkedList.Close(true)` 做最终同步。

这里的去重键只有 id，不包含 agent 地址。于是同一个 id 只在"排序后第一个流到它的 agent"上被完整处理一遍；B、C 再流到它时 `Get` 命中直接返回。这样做的前提是第一次处理已经完成三方检查——若中途失败，`defer` 依然会 `Set`，本轮不再重试，代价由 `incomplete` 计数暴露。`checked_id.db` 落在临时目录而非持久卷：Job 是一次性进程，容器销毁后缓存随之消失，下一轮 Job 从头扫——这是"一轮内去重、跨轮重扫"的取舍。

### `found` / `skipped` / `latest` / `failures` 四组状态

`loadReplicaInfo` 返回四个值：`found map[string]*payload.Object_Timestamp`（哪些 agent 有这个 id 的时间戳）、`skipped []string`（哪些 agent 明确没有索引）、`latest int64`（发现的最大时间戳）、`latestAgent string`（最大时间戳来自谁）。`found` 用于算副本差额与作为纠偏目标，`skipped` 用于"部分可见时放弃"的判断，`latest` 与 `latestAgent` 驱动时间戳对齐。

`found` 的 map 容量预分配为 `indexReplica-1`，因为源 agent 不进 `found`，最多就是这么多个副本。`errs` 映射采用"先预置失败、回调命中即删"的技巧：`loadReplicaInfo` 先把每个副本地址写成 `ErrGRPCClientConnNotFound`，`OrderedRangeConcurrent` 的回调一进来就 `delete(errs, addr)`；客户端跳过没连接池、连接失败或熔断打开的 agent 时会吞掉错误，预置让这些"没跑到回调"的 agent 不会被误算成"没有副本"。收尾时 `errs` 里剩下的条目 Join 成错误——这是"用缺席证明失败"的反向记账。

`failures` 是 id 级失败的截断列表：`deferFailure` 只对 `errReplicaCorrectionFailed` 生效，前 100 条进列表，之后只累加 `dropped`。`incomplete` 原子计数记录因副本信息读不全而放弃的 id 数。这两个计数与 `checkedList` 分开：前者是"出问题了但不上报明细"，后者是"处理过了别再来"。三个 metrics 方法 `NumberOfCheckedIndex`/`NumberOfCorrectedOldIndex`/`NumberOfCorrectedReplication` 分别读这三个原子值，接进 observability 的 `correction.New(corrector)` 指标视图。

<figure class="wiki-viz" data-viz="vald-corrt-state" data-kind="collection-state" data-title="checkedList 与 failures 此刻各装了哪些 id"></figure>

## 怎么实现的

### 第一步：拉 IndexDetail 并按存储量逆序排 agent

`Start` 开头 `c.gateway.IndexDetail(ctx, new(payload.Empty))` 拿到 `detail.GetCounts()`，这是一个 `map[string]*payload.Info_Index_Count`，键是 agent 地址。把所有地址收进切片后 `slices.SortFunc` 按 `cmp.Compare(counts[right].GetStored(), counts[left].GetStored())` 排序——注意这是按 `stored` 字段比较的，但源码里的日志同时打印 `stored` 与 `uncommitted`，选题里说的"stored+uncommitted 排序"应理解为"以 stored 为主、uncommitted 一并可见的索引状态排序"，实现上比较函数只看 `GetStored()`。排序的目的是让副本最多的 agent 先做源：它更可能持有最新向量，后面的 agent 依次作为副本被检查。

### 第二步：逐 agent 建流，维护 replicas 游标

`c.discoverer.GetClient().OrderedRange(ctx, agents, callback)` 按排序后的顺序逐台推进。回调开头把地址记进 `reached` 映射——`OrderedRange` 会跳过没有连接池的 agent 并吞掉错误，收尾靠 `reached` 补 `ErrGRPCClientConnNotFound`。然后 `replicas = agents[i+1:]`：游标直接从当前 agent 之后切，而不是每回调弹一个，这样即使某台被跳过也不会漂移。`reached` 与 `replicas` 共同保证"谁没跑到"和"还有哪些副本没检查"两件事都有账。

### 第三步：流式读 id，跳过新写入与空索引

回调里先读该 agent 的 `count`，若 `stored+uncommitted == 0` 直接跳过整台。然后 `c.connCache.Get(conn).StreamListObject(ctx, emptyReq, copts...)` 建流，`for { select { case <-ctx.Done(): ... default: res, err := stream.Recv() } }` 逐条收。只有 `res.GetVector().GetId() != ""` 且 `GetTimestamp() < start.UnixNano()` 的 id 才处理——晚于 Job 启动时间的向量说明是纠偏期间新写的，留给下一轮。结束时 `cancel(io.EOF)`，等 `eg.Wait()`；若 context 的非 EOF 取消cause非空，还要 `errors.Join(err, cause)`，避免流异常中断被当成成功。

### 第四步：checkedList 去重与 defer 记账

每个 id 在 `eg.Go(safety.RecoverFunc(...))` 里并发处理。先 `checkedList.Get(id)`，命中就返回；否则在 defer 里 `Set(id, emptyByte)` 并累加 `checkedIndexCount`。注意 defer 是在 id 处理完成后执行，意味着同一个 id 在这台 agent 的流里只处理一次；后续 agent 再流到它时直接跳过。去重按 id 而非按 (id, agent)，因为一旦某 id 在第一台 agent 上完成三方对齐，后面每台再处理一遍是浪费。

### 第五步：最后一台的短路——只补不裁

若 `len(replicas) <= 0`，说明当前 agent 是排序后最后一个。源码注释点明语义：这个 id 在全集群唯一存在，不存在多副本问题，只可能是副本不足。于是 `diff := c.indexReplica - 1`，只有 `diff > 0` 才调 `correctShortage`，传一个空的 `found`，让补齐路径往所有其他 agent 写。这个短路避免了"对最后一台还去查副本"的无意义往返，也划清了 shortage 与 oversupply 的分界：有后续副本才有"多"的可能。

### 第六步：loadReplicaInfo 收集副本时间戳

非最后一台时调 `loadReplicaInfo(egctx, addr, id, replicas, counts, ts, start)`。它先把 `replicas` 里除源 agent 外的每个地址在 `errs` 映射里预置 `ErrGRPCClientConnNotFound`——客户端会跳过没有连接池、连接失败或熔断打开的 agent 并吞掉错误，预置让这些"没跑到回调"的 agent 不会被误判成没有副本。然后 `OrderedRangeConcurrent(ctx, replicas, len(replicas), callback)` 并发问每个副本：回调一进来就 `delete(errs, addr)`；索引为空记 `skipped`；`GetTimestamp` 返回 `NotFound`/`Canceled` 当没有副本；时间戳晚于 `start` 的跳过；其余记进 `found` 并更新 `latest`/`latestAgent`。收尾把 `errs` 里剩下的错误 Join 返回——调用方看到 `err != nil` 就把 id 计入 `incomplete` 并放弃纠偏，因为缺了一份副本信息就没法安全判断该补还是该裁。

### 第七步：三类纠偏的分派

回到主循环：`if len(found) != 0 && ((len(replicas) > 0 && len(skipped) == 0) || (len(skipped) > 0 && len(skipped) < len(replicas)))` 时先处理时间戳——若源的 `ts < latest` 且最新来自别的 agent，用 `getLatestObject` 取回最新向量；若向量比源更新，把源自己加进 `targets` 一并纠正，然后 `correctTimestamp`。`else if len(skipped) > 0` 只打 Debug 不动——副本信息不完整。接着 `diff := c.indexReplica - (len(found) + 1)`：`diff > 0` 调 `correctShortage`，`diff < 0` 调 `correctOversupply`，两者都经 `deferFailure` 包装，让单 id 的纠正失败不取消整个 errgroup。

### 第八步：收尾汇总

`OrderedRange` 返回后，先按 `reached` 补未到达 agent 的连接错误，再按 `incomplete.Load()` 报"多少 id 因副本信息不全被跳过"，再追加 `failures` 与 `dropped` 计数，最后 `errors.Join(errs...)`。`usecase.Start` 的 goroutine 跑完 `corrector.Start(ctx)` 后给自身发 `SIGTERM`， job 退出；`PreStop` 关闭 checkedList。退出码反映四类问题：连接不到、信息读不全、纠正被拒、被拒太多被截断。

<figure class="wiki-viz" data-viz="vald-corrt-flow" data-kind="flow-chart" data-title="replicas 为空、跳过部分、全部读全三条分叉"></figure>

## 一次操作里数据怎么变

设 `indexReplica=3`，三个 agent A/B/C，`stored` 分别是 100/80/60。ID `x` 在 A 上时间戳 200、B 上 200、C 上没有；ID `y` 只在 A 上。Job 启动时间 `start=300`。

1. **排序**：`IndexDetail` 返回 counts，排序得 `[A, B, C]`。`reached` 空，`replicas` 初始为全量。
2. **处理 A**：`reached[A]`，`replicas=[B,C]`。流读到 `x(ts=200)`，`checkedList` 无记录，defer 准备记账。`loadReplicaInfo` 问 B/C：B 返回 200 进 `found`，C 返回 NotFound 不算 found 也不算 skipped（它有索引，只是没这个 id）。`latest=200, latestAgent=A`，`found={B:200}`。时间戳一致不动；`diff=3-(1+1)=1`，调 `correctShortage` 往 C 补一份。
3. **处理 B**：流读到 `x(ts=200)`，`checkedList` 命中，跳过。读到别的新 id 正常处理。`replicas=[C]`。
4. **处理 C**：`replicas` 空，走短路。流读到只在 C 上的 id `z`，`diff=3-1=2`，调 `correctShortage` 往 A/B 补两份。读到 `y`？`y` 只在 A 上，C 的流里没有它——这里有个要点：shortage 的发现依赖"至少一个 agent 的流里有这个 id"，如果某 id 在所有 agent 上都不存在，纠偏不会无中生有。
5. **收尾**：三个 agent 都到达，`incomplete=0`，`failures` 空，`errors.Join()` 返回 nil，Job 成功退出。集群里 `x` 三副本；`y` 只在 A 上，会在第 2 步处理 A 的流时被发现——`replicas=[B,C]` 非空，B/C 上都没 `y`，`diff=3-(0+1)=2`，`correctShortage` 把它补到两台，所以 `y` 也收敛到三副本。

要注意 shortage 的发现依赖"至少一个 agent 的流里有这个 id"：`y` 恰好被排在首位的 A 流到才算完整，若它只在末位的 C 上，C 走短路也能按 `diff=indexReplica-1` 补到 A/B；只有当某 id 在所有 agent 上都不存在时，纠偏才不会无中生有——那是 Insert 路径的职责。

再看失败变体：若 B 的 `GetTimestamp` 对 `x` 返回 `Internal`，`loadReplicaInfo` 把 B 留在 `errs` 里返回错误，主循环把 `x` 计入 `incomplete` 并放弃——宁可不纠偏，也不基于不完整信息做决定。若 C 拒绝插入 `x`，`correctShortage` 返回 `errReplicaCorrectionFailed`，`deferFailure` 把它收进 `failures`，收尾 `errors.Join` 带上它，Job 非零退出；下一轮 Job 会再试一次。

第三种变体是时间戳不一致：设 `x` 在 A 上是 200、B 上是 260、C 上没有，`latest=260`、`latestAgent=B`。主循环看到 `ts(200) < latest(260)`，`getLatestObject` 去 B 取回完整向量（若取回的对象时间仍小于 latest 就手动把 Timestamp 抬到 latest），然后 `correctTimestamp` 对 `found` 里时间戳旧的副本逐个 `UpdateTimestamp` 到 260，并把 A 自己作为 stale 目标加进 targets。若 A 的 Update 返回 `AlreadyExists`/`NotFound`/`InvalidArgument`/`Canceled`，视为可跳过；其他错误只记日志、不进 failures——时间戳纠错被设计成"尽力而为"，因为它是优化项而非副本数的硬约束。

第四种变体是 `skipped`：若 B 的 `stored==0 && uncommitted==0`，`loadReplicaInfo` 把 B 记进 `skipped` 而不是去 `GetTimestamp`。此时 `len(found)=0`（除了 A 没有别的副本有时间戳），`len(skipped)=1` 且 `len(replicas)=2`，条件 `len(found)!=0` 不成立，时间戳纠错整个跳过；接着 `diff=3-(0+1)=2`，仍会走 `correctShortage`——但补写要发给 discoverer 的 `GetAddrs` 里所有地址，B 也在其中。也就是说"索引为空"不等于"没有这个 agent"，补齐路径仍会尝试往它写。

关键观察：`checkedList` 让 `x` 只在 A 的流里被完整处理，B/C 的流里再见到 `x` 直接跳过；`failures` 只记真正没纠成功的 id，且最多 100 条。两者一个落盘去重、一个内存截断，让百万级 id 的扫描保持常量级内存。

## 关键取舍

**按 stored 排序，副本多的先做源。** 源码比较函数只看 `GetStored()`，副本多的 agent 更可能持有最新向量，让它流式提供 id 能减少"源比副本旧"的来回。代价是排序依据不是真实副本数——一个 stored 很高但全是陈旧副本的 agent 也会排前面，这由后续 `latest` 比较兜底。

**id 级去重而非 (id, agent) 级。** `checkedList` 按 id 去重，一个 id 只在第一台流到它的 agent 上完整纠偏。这避免了同一 id 被多台重复处理，但前提是第一台确实完成了三方检查；若 `loadReplicaInfo` 失败，id 仍被标记已检（`defer` 里 `Set` 不管成功与否），本轮不再重试——这正是 `incomplete` 计数要单独上报的原因。

**副本信息不全就放弃，而非尽力纠偏。** `loadReplicaInfo` 出错时宁愿跳过整个 id，因为少读一份副本就可能把 shortage 误判成正常、把 oversupply 误判成 shortage。这是"宁可放过不可错杀"的一致性取向。

**失败id截断上报。** `maxReportedFailures=100` 让全集群被拒时错误列表不随索引规模增长；超出部分只报一个 `dropped` 数。运维看到"100 条明细 + N more"就知道问题面有多大。

**流结束必须等 errgroup。** `io.EOF` 是正常结束；其他 cause 或 worker 错误都要 Join 进返回值。否则流中途失败但 worker 还在跑时，Job 会误报成功。

## 边界与常见误解

- **误以为排序依据是 `stored + uncommitted`**。源码的 `slices.SortFunc` 比较函数只用 `counts[right].GetStored()` 与 `counts[left].GetStored()`；`uncommitted` 只出现在日志里。选题描述里"stored+uncommitted 排序"应理解为"按索引状态排序"，实现以 stored 为准。
- **误以为源 agent 也在 `found` 里**。`loadReplicaInfo` 遇到 `originAddr` 直接 `return nil`，源永远不在 `found`；副本数是 `len(found)+1`，差额公式因此是 `indexReplica-(len(found)+1)`。
- **误以为 `skipped` 就是"没这个 id"**。`skipped` 只记索引总量为零的 agent（`stored==0 && uncommitted==0`）；单个 id 不存在走的是 `GetTimestamp` 的 `NotFound` 分支，既不进 found 也不进 skipped。
- **误以为纠正失败会立刻中断整轮**。`deferFailure` 把 `errReplicaCorrectionFailed` 拦进 `failures` 返回 nil，让 errgroup 不被取消，剩余 id 继续纠偏；只有非纠正类错误才从 worker 冒出。
- **误以为 `checkedList` 只在成功时写入**。`defer` 里无条件 `Set`，即使 `loadReplicaInfo` 失败、id 被放弃，它也被标记已检——所以 `incomplete` 计数必须单独上报，否则被放弃的 id 无声无息。
- **边界：时间戳晚于 `start` 的向量被跳过**。纠偏期间新写入的数据留给下一轮，避免把正在写的对象当历史遗留来纠。
- **边界：最后一 agent 只有 shortage 分支**。`replicas` 空时直接 `diff=indexReplica-1`，只会补不会裁——没有后续副本可供比较，不可能判定 oversupply。
- **边界：KVS 同步与压缩可配**。`WithKVSSyncInterval("5s")` 默认每五秒同步 checkedList；`WithKVSCompactionInterval` 控制压缩，防止 append-only 文件无限增长。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pkg/index/job/correction/service/corrector.go` | `Start` | 排序 agent、建流、分派三类纠偏、收尾汇总 |
| `pkg/index/job/correction/service/corrector.go` | `loadReplicaInfo` | 并发收集其余 agent 的 found/skipped/latest |
| `pkg/index/job/correction/service/corrector.go` | `getLatestObject` / `correctTimestamp` | 取最新向量并纠正陈旧时间戳 |
| `pkg/index/job/correction/service/corrector.go` | `correctShortage` / `correctOversupply` | 补缺与裁多（详见 f27/f28） |
| `pkg/index/job/correction/service/options.go` | `defaultOpts` / `WithIndexReplica` | 默认并发度与副本数校验 |
| `pkg/index/job/correction/usecase/corrector.go` | `run.Start` / `PreStop` | 启动客户端、跑 Job、关 checkedList |
| `pkg/index/job/correction/config/config.go` | `Data` / `Corrector` | Job 配置段 |

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)
- [Vald 官方文档：Index Job](https://vald.vdaas.org/docs/)
- [Kubernetes Jobs 文档](https://kubernetes.io/docs/concepts/workloads/controllers/job/)
- [gRPC Go 流式调用文档](https://grpc.io/docs/languages/go/basics/)

## 与主核 / AI 的关系

**对主核（多模态数据库内核）的借鉴是"离线收敛作业与在线路径解耦"。** 在线写入容忍副本参差，把历史遗留的差异交给可审计的离线作业慢慢收敛。主核设计后台一致性修复时也应把"发现差异—收集多方视图—分类处置—汇总上报"拆成独立阶段，每阶段有明确的失败语义；不要让修复逻辑混进在线请求的关键路径。

**第二个借鉴是"信息不全就放弃"。** `loadReplicaInfo` 只要有一份副本时间没读到，就对整个 id 不做任何改动。这种保守取向在高可用系统里常被低估：基于不完整视图做"尽力修复"往往比不修更危险。代价是要靠 `incomplete` 计数把放弃的规模暴露出来，让运维知道下一轮还需要补。

**对 AI 工程的映射**：向量服务的"副本对账"可以直接照搬这个骨架：按存储量排序选源、流式扫描 id、id 级去重、按差额分派补/裁、失败截断上报。把"已检集合"落到持久 KV、把"失败明细"限制在常数条，让作业能扫描百万级向量而不吃穿内存——这是离线批处理可运维化的关键。

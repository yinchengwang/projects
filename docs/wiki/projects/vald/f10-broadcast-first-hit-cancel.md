---
project: vald
feature: broadcast-first-hit-cancel
title: broadcastFirst 首个命中即取消：Exists/GetObject 只要一份答案就收手
page_type: feature
schema_version: 2
refs:
  - path: pkg/gateway/lb/handler/grpc/object.go
    symbols: [broadcastFirst, errBroadcastFirstDone, existsWithID, Exists, getObjectWithReq, GetObject, GetTimestamp, spanErrorCode]
  - path: pkg/gateway/lb/service/gateway.go
    symbols: [BroadCast, BroadCastSlice, NextRotateOffset, BroadCastKind, READ, READ_PRIMARY]
  - path: internal/sync/atomic/alias.go
    symbols: [Bool]
  - path: internal/net/grpc/status/status.go
    symbols: [Errorf]
---

# broadcastFirst 首个命中即取消：Exists/GetObject 只要一份答案就收手

## 先讲个场景

客户端问一句："uuid X 在不在库里？"十个 agent 里任何一台持有 X 都能回答"在"，不需要凑齐十份答案。若网关像搜索那样把请求广播给全部 agent、等所有人回包再汇总，一次 `Exists` 的延迟就被最慢的那台拖住——而那台可能正在 GC、正在重建索引，跟 X 在不在毫无关系。

`broadcastFirst` 就是为这类"一份答案就够"的读设计的：它给所有目标发同一个回调，谁先返回一个被 `hit` 判定为命中的结果，就立刻 `Swap` 命中标志并 `cancel` 掉整个广播 context，其余还在路上的回调看到 context 结束就退出，网关把第一份命中结果交还客户端。整个过程不需要等最慢的 agent。

更聪明的是它还带一层"覆盖探测"：对象按三副本分布时，用 `len(addrs) - replica + 1` 个 agent 就必然覆盖到至少一份副本，所以先只打这个最小的覆盖子集；没命中再按环形顺序补打剩下的 agent。这一层让"找一个对象"在大规模集群里也不必一次打满所有机器。这一页就把命中即取消、覆盖两波与结果只写一次这三段讲透。

## 一句话职责

`broadcastFirst(ctx, s, name, probeCover, hit, call)` 建一个可取消的 `bctx` 与一个 `atomic.Bool hasHit`，`cb` 对每个目标执行 `call`，首个 `hit(r)` 为真且 `Swap(true)` 成功者写入 `hitVal` 并 `cancel(errBroadcastFirstDone)`；`probeCover` 且副本数大于一时先用 `BroadCastSlice` 打 `len(addrs)-replica+1` 个 agent 的覆盖子集，没命中再用 `READ_PRIMARY` 补打剩余，否则直接 `BroadCast(READ)`；最终返回 `hitVal`、`ok` 与合并后的错误。

## 机制是什么

### 它解决什么

**第一，把读延迟从"最慢的 agent"手里夺回来。** `Exists`、`GetObject`、`GetTimestamp` 这类点查只要一份肯定答案。广播全部目标但首个命中即取消，意味着缓存命中的那台快响应直接定调，慢节点不再成为尾延迟瓶颈。取消是 `context.WithCancelCause` 的 `cancel(errBroadcastFirstDone)`——带原因的取消，便于诊断时知道"这次是命中了才收手"。

**第二，用覆盖子集减少第一波的扇出。** 三副本、十个 agent 时，任意 `10 - 3 + 1 = 8` 台里必有一份对象副本。第一波只打这八台而不是十台，省下两台的 RPC；若对象根本不存在或恰好只在没打到的两台里，第二波再补那两台。这与搜索的 `searchSubsetCount` 思路相近，但目标不同：搜索是"凑够候选"，这里是"找到任意一份"。

**第三，让结果写入天然无锁。** 只有 `hit(r) && !hasHit.Swap(true)` 的那个回调会写 `hitVal`。`Swap` 是原子的，第一个抢到的 goroutine写值，后续命中者看到 `Swap(true)` 返回 true（已被占用）就跳过。虽然多个回调并发，但只有一个写者，因此 `hitVal` 不需要额外加锁——这是这一机制最值得注意的并发细节。

<figure class="wiki-viz" data-viz="vald-bfirst-cancel-seq" data-kind="sequence-diagram" data-title="broadcastFirst 首个命中后 cancel 其余目标的时序"></figure>

### 它不解决什么

- **不保证返回的是"最好"的那份答案。** 首个命中即返回，若多个副本的值不一致（例如正在更新窗口），拿到的是最先回包的那份。点查的语义接受这种弱一致性，最终一致性由写入侧的时间戳机制保证。
- **不把"没命中"当错误。** 所有目标都查过、没有一个 `hit` 时，`ok = false` 且 `err` 可能为 nil；调用方（如 `Exists`）再决定把它包装成 `ErrObjectIDNotFound`。取消原因 `errBroadcastFirstDone` 也不是错误——它只是内部信号。
- **不保证取消能立刻停掉所有 agent 侧工作。** `cancel` 结束的是网关这边的 context；已经发出的 RPC 在 agent 侧可能仍在执行，只是网关不再等它。回调里的 `range` worker 看到 `ictx.Err() != nil` 就返回，不记结果。
- **不区分哪个 agent 命中。** 返回值只有 `T`（对象/ID/时间戳），没有命中地址。调用方拿不到"谁回答的"这一信息。

### 上下游是谁

- **上游**：`Exists`、`getObjectWithReq`（被 `GetObject` 与 `getObject` 复用）、`GetTimestamp` 三个入口传各自的 `hit` 谓词与 `call` 回调。`Exists` 与 `GetObject` 都传 `probeCover = true`。
- **下游**：`BroadCastSlice` 打覆盖子集（第一波 `READ`、第二波 `READ_PRIMARY`），`BroadCast` 打全量 `READ`。选客户端时 `READ`/`READ_PRIMARY` 都落到读副本客户端——`BroadCastSlice` 里有个专门的回退分支：若读客户端不是主客户端，就退回 `broadCastWith` 的全量 `RangeConcurrent`，因为读副本客户端的地址键是 DNS 名而不是 Pod IP。
- **错误整形**：`handleObjectBroadCastError` 把每个目标的 RPC 错误做分类，`spanErrorCode` 把 context 取消映射成 `codes.Canceled`、覆盖探测失败映射成 `codes.Internal`。

## 数据结构长什么样

### 两个局部状态

`broadcastFirst` 内部只有两个共享状态：`hitVal T`（泛型，存首个命中值）与 `hasHit atomic.Bool`。前者由单一写者赋值，后者用 `Bool` 的 `Swap` 方法抢占写权。两者都定义在 `broadcastFirst` 函数体的 `var (...)` 块里，随调用创建、随返回销毁，不跨请求共享。这与 `DoMulti` 的 `doMultiCarrier` 池化不同——这里的状态太轻，不值得池化。

### 回调 cb 的四步

`cb` 是每个目标的执行体：`sctx := ctx` 并在 trace 开启时挂一个 span（名字是 `apiName + "/" + name + "/BroadCast/" + target`）；`r, cerr := call(sctx, sspan, target, vc, copts...)` 执行真正的 RPC；`if cerr != nil { return cerr }` 直接把错误交回广播层；`if hit(r) && !hasHit.Swap(true) { hitVal = r; cancel(errBroadcastFirstDone) }` 抢占写权、写值、取消。注意 `hasHit.Swap(true)` 在 `hit(r)` 为真时才调用——未命中的结果不会消耗写权，也不会触发取消。

### 覆盖子集的两波地址

第一波：`cover := len(addrs) - s.replica + 1`，`offset := s.gateway.NextRotateOffset(len(addrs))`，用 `BroadCastSlice(bctx, READ, addrs, offset, cover, cb)` 从轮转起点环形取 `cover` 个地址。第二波：`remOffset := (offset + cover) % len(addrs)`，用 `BroadCastSlice(bctx, READ_PRIMARY, addrs, remOffset, len(addrs)-cover, cb)` 补剩下的。两波用同一个 `cb`，因此命中标志在第二波依然有效——若第一波没命中、第二波某个 agent 命中，`hitVal` 照样被写、`cancel` 照样触发。

<figure class="wiki-viz" data-viz="vald-bfirst-probe-flow" data-kind="flow-chart" data-title="probeCover 开启时先打覆盖子集再补剩余的分叉"></figure>

### 名字标签 name 的作用

`broadcastFirst` 的第一个业务参数是 `name` 字符串：`Exists` 传 `"exists"`、`getObjectWithReq` 传 `"getObject"`、`GetTimestamp` 传 `"getTimestamp"`。它不参与命中判定，只用于给每个目标的 span 命名——`apiName + "/" + name + "/BroadCast/" + target`。这样在 trace 系统里，同一次点查扇出到各 agent 的调用可以按名字前缀聚在一起，也能一眼看出是哪个 API 的广播。把 `name` 与 `hit`/`call` 一起传，是让通用函数在不同 RPC 间复用又不丢可观测性的手段。

### 三个调用入口的 hit 谓词差异

`Exists` 只关心 ID 是否存在：`oid.GetId() != ""`。`GetObject` 要同时拿到 ID 与向量：`ovec.GetId() != "" && ovec.GetVector() != nil`——只回 ID 没回向量不算命中，因为调用方要的就是向量本身。`GetTimestamp` 要时间戳的 ID：`ots.GetId() != ""`。三个谓词都宽松地只判"非空"，不判内容正确性——这与"首个命中即答案"的语义一致：点查的信任边界在 agent 侧，网关只做有无判断。把谓词传进来而不是写死，是 `broadcastFirst` 能对三种读复用的关键。

### 结果的定型顺序

`broadcastFirst` 返回前依次检查：第一波后 `if hasHit.Load() { return hitVal, true, nil }`；第二波（或未开覆盖探测的全量广播）后同样先查 `hasHit`，命中就返回；否则 `if err == nil { err = ctx.Err() }`，把"没人命中"翻译成错误——若 context 是因为超时结束的，`ctx.Err()` 就是 `DeadlineExceeded`；若只是所有目标都正常回包但没命中，`ctx.Err()` 是 nil，于是返回 `ok=false, err=nil`，由调用方决定语义。这套顺序保证"命中优先于错误"：即使广播过程中有 agent 报错，只要有一个命中就返回成功。

<figure class="wiki-viz" data-viz="vald-bfirst-hit-state" data-kind="state-diff" data-title="首个命中前后 hasHit 与 hitVal 的状态变化"></figure>

## 怎么实现的

### 第一步：建可取消 context

`bctx, cancel := context.WithCancelCause(ctx)`，`defer cancel(nil)`。`WithCancelCause` 让取消带上原因，命中时用 `cancel(errBroadcastFirstDone)`，正常结束时 `defer cancel(nil)` 兜底释放资源。所有广播调用都用 `bctx`——一旦命中，这个 context 的结束会沿着 `BroadCastSlice`/`BroadCast` 传到每一层的 worker。

### 第二步：定义 hit 谓词与 call 回调

调用方传入两个闭包。`hit` 判断结果是否有效：Exists 用 `oid.GetId() != ""`，GetObject 用 `ovec.GetId() != "" && ovec.GetVector() != nil`，GetTimestamp 用 `ots.GetId() != ""`。`call` 执行 RPC 并把错误交给 `handleObjectBroadCastError` 整形。把"什么算命中"交给调用方，是这个函数能对三种读复用的关键。

### 第三步：定义 cb 回调并抢占写权

`cb` 里 `hit(r) && !hasHit.Swap(true)` 是整条链的枢纽。`Bool` 的 `Swap` 返回旧值：第一个命中者拿到 false（旧值是 false），`!false` 为真，进入写值分支；后续命中者拿到 true，`!true` 为假，跳过。这保证 `hitVal` 只被写一次，也保证 `cancel` 只被调用一次（多次调用也无害，但语义上清晰）。

### 第四步：probeCover 分叉判断

`if probeCover && s.replica > 1 { if addrs := s.gateway.Addrs(ctx); len(addrs) > s.replica { ... } }`。三道条件：调用方要求覆盖探测、副本数大于一、agent 数大于副本数。若 agent 数不大于副本数（例如两台 agent 配三副本），覆盖子集会退化成全部 agent，分波没意义，直接落到全量 `BroadCast`。注意这里用的是原始 `ctx` 取地址，不是 `bctx`——取地址不需要取消语义。

### 第五步：第一波覆盖探测

`cover = len(addrs) - replica + 1`，`offset = NextRotateOffset(len(addrs))`，调 `BroadCastSlice(bctx, READ, addrs, offset, cover, cb)`。第一波结束后 `if hasHit.Load() { return hitVal, true, nil }`——命中直接返回，连第二波都不进。若 `!sliced`（读副本客户端触发了全量回退）或 `ctx.Err() != nil`（调用方超时/取消），源码谨慎地返回错误而不是继续补打：`if err == nil { err = ctx.Err() }`，零值结果加 false。若 `err` 是 `errGRPCClientConnNotFoundStar`（一个连接都找不到），也直接返回错误。

### 第六步：第二波补打剩余

`remOffset := (offset + cover) % len(addrs)`，对剩下 `len(addrs) - cover` 个地址用 `READ_PRIMARY` 打第二波。这里刻意换成主客户端：第一波用读副本客户端（可能只有部分节点），第二波用主客户端兜底覆盖全部副本。第二波后同样先查 `hasHit`，命中即返回；否则合并两波的错误：`err == nil` 时取 `err2`，两者都非 nil 时 `errors.Join(err, err2)`，都为 nil 时退回 `ctx.Err()`。最后返回零值、`ok=false`、合并后的错误。

### 第七步：不开覆盖探测时的全量广播

若条件不满足，`err = s.gateway.BroadCast(bctx, READ, cb)` 一次打全部读目标。`Broadcast` 对 READ 不拍目标集、不补未达，只把实际回调抛出的错误汇起来。之后 `if hasHit.Load()` 返回命中；否则 `if err == nil { err = ctx.Err() }`，返回零值、`ok=false`。这条路径最朴素，也是 `GetObject`/`GetTimestamp` 在 agent 数不多时的实际走法。

### 第八步：调用方定型

`Exists` 用 `existsWithID` 包一层：`broadcastFirst` 返回 `ok=false` 且 `err=nil` 时，`Exists` 把 `ok=false` 翻译成 `ErrObjectIDNotFound(uuid)`；`getObjectWithReq` 翻译成 `ErrObjectNotFound(nil, uuid)`；`GetTimestamp` 同理。错误路径上 `spanErrorCode(err, codes.NotFound)` 把 `context.Canceled`/`DeadlineExceeded`/`errGRPCClientConnNotFoundStar` 分别映射成 `Canceled`/`DeadlineExceeded`/`Internal`，其余走 `NotFound` 兜底。至此，一次点查才变成对外的 gRPC 状态。

### 第九步：为什么不需要锁保护 hitVal

把并发模型理一遍：`cb` 会在多个 goroutine 里同时执行，但写 `hitVal` 的分支被 `hasHit.Swap(true)` 收敛成唯一一个 goroutine。Go 的内存模型里，原子操作 `Swap` 提供 happens-before 保证：第一个写者完成 `hitVal = r` 后才 `cancel`；读侧在主 goroutine 里 `hasHit.Load()` 为真后读 `hitVal`，通过原子量的同步关系看到写入值。因此 `hitVal` 虽然是普通变量，却不会被并发读写——这是"用一次原子抢占换掉一把锁"的典型手法。

## 一次操作里数据怎么变

一次十 agent、三副本的 `Exists`，uuid X 只存在于 a7 上：

1. `existsWithID` 调 `broadcastFirst(ctx, s, "exists", true, hit, call)`，`hit` 是 `oid.GetId() != ""`。
2. `WithCancelCause` 建出 `bctx`，`hitVal` 初始是 nil，`hasHit` 初始为 false。
3. `probeCover=true` 且 `replica=3`、`len(addrs)=10>3`：`cover = 10 - 3 + 1 = 8`，`NextRotateOffset(10)` 假设返回 2，第一波打 `a2…a9`（环形八个地址），用 `READ` 客户端。
4. a2–a6、a8–a9 的 agent 没有 X，回包里 `Id` 为空，`hit` 为假，`cb` 不触发取消；a7 的 agent 有 X，`hit` 为真，`hasHit.Swap(true)` 返回 false，写 `hitVal = oid(X)`、`cancel(errBroadcastFirstDone)`。
5. 其余仍在路上的回调看到 `ictx.Err() != nil`（context 已取消）就返回，不再写任何结果。
6. `BroadCastSlice` 汇合后，第一波末尾 `hasHit.Load()` 为真，直接 `return hitVal, true, nil`。第二波（a0、a1）根本没发。
7. `Exists` 拿到 `ok=true`，返回 `id(X)`；整个点查只等了 a7 的响应时间，而不是最慢的 agent。
8. trace 侧能看到 `apiName+"/exists/BroadCast/a2"…"/a9"` 八个 span，其中 a7 那个带命中标记；第二波 a0/a1 的 span 从未创建。取消不是"让 span 变红"，而是"后续的 span 根本不出现"——这正是首个命中省下的工作量。a7 命中的时刻早于慢节点回包，主 goroutine 在 `BroadCastSlice` 汇合点读到 `hasHit` 为真就直接返回，慢节点的剩余处理全部落在后台，不占本次点查的延迟。
9. 若 trace 未开启，`sspan` 是 nil，回调跳过 span 创建与 `RecordError`，命中与取消逻辑丝毫不变——可观测性是可选层，不参与正确性判断。

### 状态在两个 goroutine 之间的可见性

把 a7 的回调与主 goroutine 合起来看：`a7` goroutine 里 `hasHit.Swap(true)` 成功 → 写 `hitVal` → `cancel(errBroadcastFirstDone)`；主 goroutine 在 `BroadCastSlice` 汇合后 `hasHit.Load()` 读到 true → 读 `hitVal`。`Swap`/`Load` 都是原子操作，建立 happens-before 关系，因此主 goroutine 看到的 `hitVal` 必定是 a7 写完的值，而不是半写状态。若把 `hasHit` 换成普通 bool，这段代码就是数据竞争——Go 的 race detector 会抓到。源码选择 `atomic.Bool` 而不是加锁，是因为这里只需要"一个比特的写权仲裁"，不需要保护一段临界区。

### 对象恰好在被跳过的两台里

若 X 只在 a0 或 a1（第一波没覆盖到的两台）：第一波八台都回"没命中"，`hasHit` 仍为 false，`sliced=true` 且 `ctx.Err()=nil`，进入第二波 `READ_PRIMARY` 打 a0、a1。a0 命中，`hitVal` 被写、`cancel` 触发，第二波返回命中。这正是覆盖探测"副本间隙里的对象仍能被找到"的保证——第一波用 `agents-replica+1` 覆盖绝大多数情况，第二波补上剩下的窗口。

### 完全没命中的情况

X 根本不在库里：两波都跑完，`hasHit` 为 false，`err` 是两波错误的合并（若都正常回包则为 nil），返回 `ok=false`。`Exists` 把 `ok=false` 翻译成 `ErrObjectIDNotFound`，`GetObject` 翻译成 `ErrObjectNotFound`，调用方收到 `NotFound`。注意这里没有 `Unavailable` 补错——读路径不关心"没问到的 agent"，只关心"有没有命中"。

## 关键取舍

**首个命中 vs 收集全部。** 点查只需要一份肯定答案，首个命中即返回把延迟从"最慢节点"降到"最快命中节点"。代价是无法发现副本间不一致——拿到的是第一份而非最新的一份。

**覆盖两波 vs 全量广播。** 第一波只打 `agents-replica+1` 台，省下副本数减一台的 RPC；用轮转起点让不同请求覆盖不同的子集。代价是对象恰好在被跳过的副本里时要多跑一波，延迟翻倍——但这是少数情况。

**原子抢占 vs 加锁。** `hasHit.Swap(true)` 把并发写 `hitVal` 收敛成单一写者，省掉一把锁。代价是代码正确性依赖对原子操作 happens-before 语义的理解，读代码时不如锁直观。

**命中优先于错误。** 即使某些 agent 回错，只要有一个命中就返回成功。对点查这是正确的：一个肯定答案足以回答问题，个别失败节点不影响结论。

**取消由网关发起、agent 侧不保证停。** `cancel` 只结束网关 context，已发出的 RPC 可能在 agent 侧继续。这换取了网关侧的低延迟，但代价是 agent 侧可能做无用功——在点查量远大于写入量的场景里可接受。

## 边界与常见误解

- **以为 `Exists` 会等全部 agent 回包，其实首个命中就 cancel 其余**：延迟由最快命中的 agent 决定，不是最慢的。
- **以为覆盖探测第一波打 `replica` 台，其实打 `len(addrs)-replica+1` 台**：这是"任意这么多台必含至少一份副本"的最小覆盖数，不是副本数。
- **以为 `hitVal` 需要加锁保护，其实 `hasHit.Swap(true)` 保证只有一个写者**：原子抢占既选写者又提供 happens-before 同步。
- **以为 `errBroadcastFirstDone` 是错误要上报，其实它只是内部取消原因**：命中导致的取消不会变成调用方的错误。
- **以为第二波还用读副本客户端，其实用 `READ_PRIMARY` 主客户端兜底**：读副本客户端只按 DNS 名索引，补打必须回到主客户端才能覆盖全部地址。
- **以为没命中会报 `Unavailable`，其实 `ok=false, err=nil` 由调用方翻译成 `NotFound`**：读路径不补未达，只区分命中与没命中。
- **以为覆盖探测对两台 agent 配三副本也分波，其实 `len(addrs) > replica` 不成立时直接全量广播**：分波在 agent 数不大于副本数时没有意义。
- **以为覆盖探测第一波用主客户端，其实用 READ 读副本客户端**：只有第二波补打才换 `READ_PRIMARY` 主客户端；读副本客户端按 DNS 名索引，第一波打 Pod IP 时需要它自己的地址视图。
- **以为 `ErrObjectNotFound` 由 `broadcastFirst` 产生，其实由调用方翻译**：函数只返回 `ok=false, err=nil`（没命中且无错误），包装成 `NotFound` 的是 `Exists`/`getObjectWithReq`/`GetTimestamp`。
- **以为取消会等所有 agent 收尾，其实网关只等 `BroadCastSlice` 汇合**：worker 看到 context 结束就返回，慢节点在 agent 侧可能仍在跑，但它的剩余工作不占本次点查延迟。
- **以为 trace 是正确性的一部分，其实 `trace.Enabled()` 为假时全程跳过 span**：命中、抢占、取消都不依赖 span，可观测性是可选层。

## 源码落点

`pkg/gateway/lb/handler/grpc/object.go` 的 `broadcastFirst` 实现建 context、定义 cb、覆盖两波与全量广播，`errBroadcastFirstDone` 是内部取消原因；调用入口 `existsWithID`/`Exists`、`getObjectWithReq`/`GetObject`、`GetTimestamp` 各传自己的 `hit` 与 `call`，`spanErrorCode` 负责错误码映射。`pkg/gateway/lb/service/gateway.go` 的 `BroadCastSlice`、`BroadCast`、`NextRotateOffset`、`READ`/`READ_PRIMARY` 提供两波扇出与轮转起点。`internal/sync/atomic/alias.go` 的 `Bool` 是标准库 `atomic.Bool` 的类型别名，提供 `Swap` 抢占，`internal/net/grpc/status/status.go` 的 `Errorf` 构造带码错误。

## 参考

- [Vald 官方文档：对象查询 API](https://vald.vdaas.org/docs/)
- [Vald GitHub 源码仓库](https://github.com/vdaas/vald)
- [Go context.WithCancelCause 文档](https://pkg.go.dev/context#WithCancelCause)

## 与主核 / AI 的关系

这一页讲的是"只读一份答案的请求该怎样扇出"：首个命中即取消把延迟交给最快节点，覆盖两波把扇出压到最小必要集，原子抢占让结果写入无锁。对主核而言，同构问题是"点查/存在性判断在多副本存储上如何平衡扇出与尾延迟"——答案就是这两条：一份肯定答案就收手，用副本覆盖率算出最小探测集。对 AI 工程，向量库的 `Exists`、`GetObject`、缓存查询、特征点查都面临同样的选择——要不要等最慢的分片？可迁移的三条经验是：把"什么算命中"交给调用方谓词、用原子抢占保证单一写者、用覆盖率推导最小探测集而非全量广播。前提是点查语义接受"第一份即答案"的弱一致性；若业务要求读到最新副本，这套机制需要配合写入侧的时间戳或版本检查才能正确。

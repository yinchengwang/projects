---
project: vald
feature: bcwrite-fixed-targets
title: BroadCast 写路径的固定目标集：掉出发现列表的 agent 也算失败
page_type: feature
schema_version: 2
refs:
  - path: pkg/gateway/lb/service/gateway.go
    symbols: [BroadCast, broadCastWith, BroadCastKind, callback, getBroadcastCarrier, putBroadcastCarrier, clientForKind, GetAgentCount, Addrs]
  - path: internal/net/grpc/client.go
    symbols: [RangeConcurrent, RangeSliceConcurrent]
  - path: internal/errors/errors.go
    symbols: [JoinMap]
  - path: internal/net/grpc/codes/codes.go
    symbols: [Unavailable]
---

# BroadCast 写路径的固定目标集：掉出发现列表的 agent 也算失败

## 先讲个场景

客户端发一次 `Delete`，要删掉 uuid X 的向量。集群里三个 agent 各持一份副本，网关在广播开始的瞬间从 discoverer 客户端拿到三个地址：a、b、c。请求扇出去之后，K8s 滚动发布把 b 从 Endpoints 里摘掉，b 的 gRPC 连接被 drained，`RangeConcurrent` 根本没能把回调派发给它。a 和 c 都删除成功，网关只收到两份成功回包，于是返回成功——客户端以为这件事已经做完了。

麻烦出在几分钟之后：b 带着还没更新过的索引重新加入集群，X 又"复活"了。对搜索系统来说，删掉的对象从副本里重新冒出来，比一次删除报错严重得多。 vald 的应对不是"等所有 agent 都回包"——那会把一次缩容卡成超时——而是在广播**之前**把目标地址拍成一份固定快照，广播结束再逐个核对：凡是快照里、回调却没跑过的地址，一律补一条 `Unavailable` 错误。写请求因此不会"以为成功"。

读路径的处理完全不同。`Search`、`Exists` 少问一台机器，只是少一份候选或慢一点，不会引入脏数据，所以读广播不必记目标集、也不必为未达地址补错。这一页就把写广播的"先拍目标、再核对未达"这条链讲透：目标集从哪里来，`ran` 集合在哪里记，为什么取消的 context 会让补错逻辑整体停手，以及读写的收尾为什么不能共用一套汇总。

## 一句话职责

`BroadCast` 在 `kind == WRITE` 时先用 `g.client.GetAddrs(fctx)` 拍下本次必须触达的地址快照，交给 `broadCastWith` 扇出；`broadcastCarrier` 的 `callback` 方法只在回调真的跑起来时把地址记进 `ran`，收尾时凡快照中存在却不在 `ran` 里的地址都被补成 `codes.Unavailable`，所有错误经 `JoinMap` 按地址排序合并返回；读路径既不拍快照也不补错，只把实际回调抛出的错误汇起来。

## 机制是什么

### 它解决什么

**第一，解决"发现列表在广播途中变了"的竞态。** discoverer 客户端的地址池是动态的：Pod 重启、扩缩容、熔断摘除都会改它。若广播过程中读的是"当前地址"，那么一个在中途掉出列表的 agent 就会从本次写请求的目标里消失，网关看不到它没写成功，就会把部分写当成全部写。`BroadCast` 在入口处执行 `targets = g.client.GetAddrs(fctx)`，把这件事钉死在调用开始的那一刻——之后地址池怎么变，本次请求的目标集不变。

**第二，区分"跑过但失败"与"根本没跑"。** 回调失败会进 `ferr`，回调压根没被 `RangeConcurrent` 派发（无健康连接、熔断在发请求前拒绝）则既不在 `ran` 里也不在 `ferr` 里。`broadCastWith` 的收尾循环专门补后者：目标是让调用方拿到一份完整的"哪些地址没写成功"清单，而不是一份"哪些地址回了错"清单。这两者的差集正是写路径最容易漏掉的部分。

**第三，给读路径一条便宜得多的路。** `READ` 不拍目标集，收尾时看 `hasErr`：`!hasErr` 直接返回 nil，有错才 `JoinMap`。读广播不关心"有几个 agent 没问到"——那是 `searchSubsetCount` 和 quorum 那一层的事——只关心"有没有哪个 agent 回了错需要上报"。把读写塞进同一套汇总，要么读路径背上无意义的未达核对，要么写路径漏掉未达地址。

<figure class="wiki-viz" data-viz="vald-bcwrite-read-vs-write" data-kind="flow-chart" data-title="读广播与写广播在目标快照、回调记账和收尾汇总上的三处分叉"></figure>

### 它不解决什么

- **不保证写操作在 agent 侧原子完成。** 网关只保证"每个目标都被尝试过且失败可见"，不提供跨 agent 事务。a 删成功、b 补报 `Unavailable`，整体返回错误，但 a 上的删除不会回滚；调用方重试时要能容忍幂等。
- **不区分掉队的原因。** 补出来的错误统一是 `codes.Unavailable`，文案固定为"no healthy connection, or the request was rejected before it was sent"——无连接和熔断打开在返回码上不可分辨，要查具体原因得看客户端侧指标。
- **不重试未达地址。** `BroadCast` 只跑一轮，把未达交给调用方决定重试。这与 `DoMulti` 的"不够再补一遍"是两个不同层级的策略，别混。
- **不在 context 已取消时补错。** `if kind == WRITE && fctx.Err() == nil` 是一道硬门槛：超时或取消的写不再往 agent 身上扣"未达"的帽子，因为没跑是调用方主动收手造成的。

### 上下游是谁

- **上游**：所有走 `BroadCast(ctx, WRITE, f)` 的写 RPC——插入、删除、更新、Flush 等——只提供回调 `f`，不感知目标集与未达核对。
- **下游**：`internal/net/grpc/client.go` 的 `RangeConcurrent` 负责把回调扇出到客户端当前地址池；`internal/errors/errors.go` 的 `JoinMap` 负责把 `ferr` 按 key 排序合并，保证多次调用拿到的首错稳定。
- **配置**：`clientForKind` 按 `BroadCastKind` 选客户端：`READ` 取读副本客户端，其余取主客户端。写路径一定落在主客户端上。

## 数据结构长什么样

### BroadCastKind 三值

`BroadCastKind` 是 `int` 的别名，常量依次是 `READ`、`WRITE`、`READ_PRIMARY`。`READ` 走 `GetReadClient()`，`WRITE` 与 `READ_PRIMARY` 走 `GetClient()`。写路径固定用 `WRITE`，`READ_PRIMARY` 是 `broadcastFirst` 在第二波补打时用的——它用主客户端但语义仍是读，所以不会触发未达补错。同一个 kind 参数同时决定"选哪个客户端"和"要不要补未达"，读代码时要分开看这两处。

### broadcastCarrier 的三个状态字段

`broadcastCarrier` 从 `broadcastCarrierPool` 借出，关键字段是 `ran map[string]struct{}`（回调真正执行过的地址）、`ferr map[string]error`（地址到错误的映射）、`hasErr atomic.Bool`（读路径的快速失败标志），外加 `kind`、`f`、`cbFn` 和一把 `mu sync.Mutex`。`ran` 只在 `kind == WRITE` 时写；`hasErr` 只在读路径写。两者互斥使用，不是两套并行账本。

池化是有意为之：广播是热路径，每次调用都新建两张 map 会放大 GC 压力。`getBroadcastCarrier` 只重置 `g`、`kind`、`f` 和 `hasErr`，`putBroadcastCarrier` 在归还时 `clear` 两张 map；超过 `maxBroadcastRanCap`（256）时直接换新 map，避免一次异常大的集群把池撑爆。注意 `ran` 与 `ferr` 在**锁内**写，而 `broadCastWith` 在读它们之前先让 `RangeConcurrent` 把全部 worker 汇合完，所以读侧不需要再持锁——源码注释专门说明了这一点。

### 目标集快照与环形索引

`targets []string` 只在写路径赋值，是 `g.client.GetAddrs(fctx)` 的返回值切片。`broadCastWith` 的 `isSlice == false` 分支不用它做扇出——`RangeConcurrent` 自己从客户端快照取地址——只在收尾核对时遍历它。换句话说，这份快照**只用于判定未达，不用于决定打谁**。这个分工很关键：扇出用客户端的实时快照可以享受连接池的健康检查，核对用入口处拍下的快照可以抓住发现列表的漂移。

切片广播（`BroadCastSlice`）走 `isSlice == true` 分支，此时收尾按 `offset + i` 环形索引遍历 `addrs`，`idx >= n` 时减一圈。这一支服务于 "只打一部分 agent" 的子集路由，写路径的 `BroadCast` 不传切片参数，所以本文只把它作为对照，不展开。

### carrier 池化的边界

`broadcastCarrierPool` 的 `New` 函数预分配 `defaultBroadcastRanCap`（8）个槽位的 `ran` map，并把 `cbFn` 绑到 carrier 自己的 `callback` 方法上。`putBroadcastCarrier` 归还时若 map 长度超过 `maxBroadcastRanCap`（256），直接换新 map 丢弃旧的大对象，否则 `clear` 保留底层数组。这意味着一次广播的 agent 数哪怕远超 256，也不会把一张巨大的 map 永久留在池里——池只服务于常见规模，异常规模用完即弃。读路径从不写 `ran`，所以它复用的是上一次写请求留下的空 map，容量足够时零分配。

### 未达错误为何用 status.Errorf 构造

补错必须是一个带 gRPC 状态码的 error，否则调用方 `status.Code(err)` 拿不到 `Unavailable`，会把"没跑"与"普通内部错误"混成一类。`status.Errorf(codes.Unavailable, ...)` 生成的状态错误能被 `JoinMap` 原样拼接，也能被上层的 `errhandler` 识别并映射到对应的 HTTP/gRPC 返回码。文案里特意并列了"无健康连接"与"请求在发出前被拒绝"两种原因，因为源码确实无法区分它们——熔断在 `doVoidPolicyTarget` 之前打开，与连接池里根本没有该地址，从 callback 这一层看是一样的：回调没被调用。

### 未达错误的构造

补错用 `status.Errorf(codes.Unavailable, "agent %s was not reached: ...", addr)`，落在 `c.ferr[addr]`。由于 `ferr` 是 map，同一地址若回调已经写了错，就不会再被覆盖——补错发生在 `if _, ok := c.ran[addr]; !ok` 之内，跑过且失败的地址已经在 `ferr` 里，不需要补。最后 `errors.JoinMap(c.ferr)` 按 key 排序拼接，既保证首错可预测，也让"按地址去重"天然成立：map 的 key 就是地址。

<figure class="wiki-viz" data-viz="vald-bcwrite-target-machine" data-kind="step-machine" data-title="一次写广播从拍目标快照到汇总未达地址的六步推进"></figure>

## 怎么实现的

### 第一步：BroadCast 入口分流 kind

`BroadCast(ctx, kind, f)` 先把 `ctx` 交给 trace 层：`trace.Enabled()` 时开一个 span 并 `defer trace.End(span)`，后续所有步骤用的是 `fctx`。这一步不碰业务，只保证整条广播链在同一个 trace 上下文里。随后 `client := g.clientForKind(kind)` 选定客户端——写路径落到主客户端。选客户端发生在拍目标之前，两者用的是同一个 `fctx`，因此 trace 采样状态一致。

### 第二步：只有 WRITE 拍目标快照

`var targets []string; if kind == WRITE { targets = g.client.GetAddrs(fctx) }`。读路径的 `targets` 保持 nil，一路传到 `broadCastWith` 也不会被解引用（收尾分支有 `kind == WRITE` 保护）。写路径拿到的切片是一次调用内的稳定视图：discoverer 客户端随后怎么改地址池，这个切片都不变。源码注释把代价也写明了——如果某个 agent 是因为缩容被有意摘掉的，本次广播仍会把它报成未达，调用方需要重试；这是用一次误报换"不把写当成已完成"。

### 第三步：broadCastWith 借出 carrier

`c := getBroadcastCarrier(g, kind, f)` 从池里取状态载体，`defer putBroadcastCarrier(c)` 保证无论成败都归还。`getBroadcastCarrier` 把 `c.hasErr.Store(false)`，因为池里的对象是上一次调用用过的，必须清掉旧标志；`ran` 和 `ferr` 则留到归还时清。接着根据 `isSlice` 决定用 `RangeSliceConcurrent` 还是 `RangeConcurrent`：写路径走后者，第二参数是 `-1`，表示不限制并发。至此，控制流从服务层进入客户端层的扇出。

### 第四步：client.RangeConcurrent 扇出

`client.RangeConcurrent(fctx, -1, c.cbFn)` 遍历客户端当前的连接快照，对每个目标调用 `c.cbFn`。这里有个容易看错的点：扇出用的是客户端**当前**快照，不是第二步拍下的 `targets`。后果是两者可能不一致——广播中途新加入的 agent 可能收到这次写，中途掉出的可能收不到。正是这个不一致让第五步的核对成为必要：网关不看"客户端这次实际打了谁"，只认"入口快照里该打谁"。

### 第五步：callback 只在回调真跑起来时记账

`broadcastCarrier` 的 `callback` 开头先判 `if ictx.Err() != nil { return nil }`——已取消的 worker 直接返回 nil，让 `Range*` 把这些地址当成"健康但没做事"收集掉，而不是把它们算成失败。然后 `cerr := c.f(ictx, addr, c.g.getValdClient(conn), copts...)` 才真正执行业务回调。接着是读路径的快路径：`if c.kind != WRITE && cerr == nil && !c.hasErr.Load() { return nil }`——读且成功且尚无错误时连锁都不进。写路径没有这条快路径，必定进锁。

进锁后第一件事是 `if c.kind == WRITE { c.ran[addr] = struct{}{} }`，**无条件**记录，不管 `cerr` 是什么。这是"跑过"与"成功"的分界线：`ran` 表示回调被执行过，成功与否由 `ferr` 另记。随后 `cerr != nil` 时写 `c.ferr[addr] = cerr`，读路径同时置 `hasErr`；`cerr == nil` 且 `ferr` 里已有该地址时 `delete(c.ferr, addr)`，把之前记的错抹掉。

### 第六步：RangeConcurrent 汇合后才读共享状态

`RangeConcurrent` 返回时，所有 worker 已经 join。`broadCastWith` 的注释明确写着：`c.ran` 与 `c.ferr` 此刻可以无锁读取。这是整个设计的性能关键——锁只发生在每个回调的写侧，收尾的核对是单线程顺序扫描，不需要再抢锁。若把核对也放进锁里，大数据集下反而会成为新的热点。

### 第七步：扇出层错误提前返回

`if err != nil { return err }` 处理的是 `RangeConcurrent` 自己返回的错误，例如客户端快照为空时的 `ErrGRPCClientConnNotFound("*")`。这种情况下 `ferr` 里未必有内容，直接把扇出层错误交给调用方即可，没必要再做未达核对。注意这一支在读写两条路径上都成立。

### 第八步：读路径用 hasErr 决定成败

`if kind != WRITE && !c.hasErr.Load() { return nil }`。读路径只在至少有一个回调报错时才走到最后的 `JoinMap`；一个错都没有就直接成功返回。这意味着读广播**不检查 ran**、不遍历地址、不补任何错误——哪怕一半 agent 因为无连接被跳过，只要跑起来的那些都成功，读路径就认为这次广播成功。对 Search 来说这是正确的取舍：少几个分片只是召回略降，不值得为此报错。

### 第九步：写路径按目标快照补未达

`if kind == WRITE && fctx.Err() == nil` 是补错的双重门槛：kind 必须是写，且 context 未结束。满足后分两种遍历方式：`isSlice` 为真时按 `offset + i` 环形索引走 `count` 个地址，`idx >= n` 时减一圈；否则遍历整个 `addrs`。对每个地址判 `if _, ok := c.ran[addr]; !ok`，没跑过就往 `c.ferr[addr]` 写入 `status.Errorf(codes.Unavailable, ...)`。由于 `ferr` 可能是 nil，补错前还有 `if c.ferr == nil { c.ferr = make(map[string]error) }` 的惰性初始化。

这一步的语义要读准：补的是"入口快照里的地址，回调没跑"，不是"回包里失败的地址"。后者在第五步已经由 `ferr` 记下了。两条来源汇到同一张 map，才形成完整的失败面。

### 第十步：context 已取消时主动收手

为什么 `fctx.Err() == nil` 这道门槛必须存在？设想一次写入因为客户端超时被取消，`RangeConcurrent` 里大量 worker 看到 `ictx.Err() != nil` 后在 callback 开头就返回，此时 `ran` 几乎是空的。若还按第九步补错，调用方会收到一长串 `Unavailable`，把"我自己取消的"误读成"agent 全挂了"。源码选择在取消时跳过补错，只把已经实际发生的 `ferr` 交出去——这是把归因留给调用方，而不是制造噪音。

### 第十一步：JoinMap 定型返回

`return errors.JoinMap(c.ferr)`。这个函数按 map key 排序后拼接所有非 nil 错误，空 map 返回 nil，单条直接返回原错，多条才 `Join`。排序带来的确定性很重要：同一组失败在不同调用里返回的首错一致，调用方按 `status.Code(err)` 判断时不会因 map 遍历顺序而抖动。到此，一次写广播的成败才算定型。

### 第十二步：carrier 归还与池上限

`defer putBroadcastCarrier(c)` 在 `broadCastWith` 返回前执行。`ran`/`ferr` 的容量超过 `maxBroadcastRanCap`（256）时直接换新 map 并丢弃旧的大 map，否则 `clear` 后保留底层数组；`g`、`f` 置 nil 断开引用，`cbFn` 保持不变因为下一次 `getBroadcastCarrier` 还会复用同一个 carrier 实例。这套池化让广播路径的分配次数与 agent 数量解耦。

<figure class="wiki-viz" data-viz="vald-bcwrite-skip-trace" data-kind="trace-path" data-title="一次写广播里某个 agent 回调没跑时的轨迹与未达补错"></figure>

### 第十三步：扇出层的取消传播

`RangeConcurrent` 收到的是 `fctx`，而回调收到的是它派生出的 `ictx`。当写请求中途被取消，`ictx.Err()` 非零，callback 开头就返回 nil，让 `Range*` 把这些地址当成"健康但没做事"收集。这里有个刻意的设计：取消的 worker 返回 nil 而不是错误，是因为取消不是 agent 的错——把取消算进 `ferr` 会让调用方误判 agent 故障。源码注释用 `//nolint:nilerr` 标注这处"有错却返回 nil"，说明这是有意为之而非疏漏。补错门槛 `fctx.Err() == nil` 与 callback 的 `ictx.Err()` 检查前后呼应：取消时不记 ran、不补未达，失败面只保留真正发生过的部分。

### 第十四步：ferr 的写覆盖语义

`callback` 里对 `ferr` 的处理不是简单追加，而是"后者覆盖前者，成功则删除"：`cerr != nil` 时写 `c.ferr[addr] = cerr`，`cerr == nil` 且 `ferr` 已有该地址时 `delete(c.ferr, addr)`。这意味着同一地址若被多次回调（客户端 backoff 可能重试），只有最后一次的结果算数。这个语义与 `Insert` 里"只保留每个目标最新失败，后来成功就清除"的做法一致——两处都把"最终状态"而非"历史错误"作为成功判据。写广播虽然本身不重试，但底层客户端的重连与 backoff 会让同一目标重复进 callback，所以这份覆盖逻辑是必要的防御。

### 第十五步：为什么说 targets 是"事实快照"而非"执行清单"

把 `clientForKind`、`GetAddrs`、`RangeConcurrent` 三者放在一起看，能看清写路径的两套地址来源。`clientForKind(WRITE)` 选中主客户端；`GetAddrs(fctx)` 从 discoverer 客户端读一份地址切片当 targets；`RangeConcurrent` 则从主客户端自己的连接快照里取地址来扇出。两者都是"当前地址"，但取的时机不同：targets 在广播入口取，连接快照在扇出时取。中间的窗口里，discoverer 可能已经更新了地址池——新加入的 agent 可能进了连接快照从而参与了扇出，却不在 targets 里；掉出的 agent 可能还在 targets 里却不在连接快照里。前一种情况网关不报未达（它只检查 targets 里的地址），后一种情况网关报未达。这个不对称是有意的：写关心的是"调用开始时认定的目标有没有写成功"，而不是"运行时恰好连上的机器写了没有"。

### 第十六步：与 JoinMap 错误排序的耦合

补错写到 `c.ferr` 这个 map 里，最终交给 `errors.JoinMap`。`JoinMap` 对 `map[K]error` 的 key 排序后拼接，带头错误的 code 由排序后第一条决定。写广播的地址是字符串 key，按字典序排；这意味着即便多个 agent 同时失败，调用方拿到的首错也是稳定的——同一个失败集合每次都返回同一条错误。这对上层 `errhandler` 的错误码映射很重要：若首错顺序抖动，同一个故障可能被映射成不同状态码，重试策略就会摇摆。`broadcastCarrier` 用 map 而非切片存 `ferr`，正是为了让 `JoinMap` 能做这件事。

### 第十七步：读写共享代码但语义分家

`broadCastWith` 是读写共用的函数体，但通过 `kind` 把语义切得干净：READ 不拍 targets、不记 ran、用 `hasErr` 快路径跳过锁、不补未达；WRITE 拍 targets、记 ran、每次进锁、补未达。同一份代码里塞了两条不同的状态机，靠 `kind` 常量分派。这样安排的好处是扇出逻辑（RangeConcurrent、carrier 池、错误合并）只写一遍；代价是阅读时必须时刻记住当前 kind，否则容易把读路径的 `hasErr` 快路径错套到写路径上。源码在 `BroadCast` 的接口注释里专门写明了"READ does not report unreached agents"，就是给读者提这个醒。

### 第十八步：同地址重复回调的防御

`getBroadcastCarrier` 每次借出 carrier 只重置 `hasErr`，不清 `ran`/`ferr`——清理发生在上一次归还时。归还时若 map 长度超过 `maxBroadcastRanCap`（256）直接换新，否则 `clear` 保留底层数组。这里有两条容易被忽略的防御：其一，`getBroadcastCarrier` 不清 map，是因为 `putBroadcastCarrier` 已经清过；若两处都清，等于做两遍无用功。其二，`cbFn` 在 carrier 的 `New` 里绑定一次就永不改写，所以池里取出的 carrier 的 `cbFn` 永远指向自己的 `callback` 方法——若换成每次 get 时重绑，反而可能在并发下绑错实例。池化的正确性依赖这两个"只在一处做"的约定。

### 第十九步：未达补错为什么不用等 agent 确认

写广播的收尾是单方面的判定：网关看的是"入口快照里的地址有没有进 ran"，而不是"有没有 agent 回报没收到"。后者根本不可能——一个没收到请求的 agent 不会发任何消息。这正是第十四步 ferr 覆盖逻辑与第十五步地址来源分析要连起来看的原因：网关必须对"沉默"做出主动解释，否则失败集合会系统性偏小。固定目标集提供了判定的基准（调用开始时的地址），ran 提供了执行事实，ferr 把两者合并成一份可返回的失败面。整套机制的价值不在于"多打几次"，而在于让无法从 agent 处获得的失败变得可见。

## 一次操作里数据怎么变

一次三 agent（a、b、c）、`kind = WRITE` 的 `Delete`，b 在广播开始后被摘出发现列表：

1. **入口**：`BroadCast` 拿到 `ctx` 与一个只做删除的回调 `f`，`clientForKind(WRITE)` 选中主客户端。
2. **拍快照**：`targets = g.client.GetAddrs(fctx)` 得到 `[a, b, c]`。此后 discoverer 把 b 摘掉，这份切片不变。
3. **借 carrier**：`getBroadcastCarrier` 从池里取出对象，`kind = WRITE`、`hasErr` 归零，`ran`/`ferr` 此刻为空。
4. **扇出**：`RangeConcurrent(fctx, -1, c.cbFn)` 按客户端当前快照派发。b 的连接已被摘除，回调没被派发到 b；a、c 的回调执行。
5. **记账**：a、c 进 callback，先记 `ran[a]`、`ran[c]`；业务回调都返回 nil，`ferr` 仍为空。b 既不在 `ran` 也不在 `ferr`。
6. **收尾核对**：`RangeConcurrent` 汇合，扇出层没报错，`kind == WRITE` 且 `fctx.Err() == nil` 成立。遍历 `targets`：a、c 在 `ran` 里跳过，b 不在，于是 `ferr[b] = Unavailable("agent b was not reached...")`。
7. **定型**：`JoinMap(ferr)` 只有一条，直接返回那条 `Unavailable`。客户端看到删除失败，可以重试；b 重新加入时若还带着旧对象，至少调用方知道这次没删干净。
8. **收尾清理**：`putBroadcastCarrier` 把 `ran`/`ferr` 清空后归还池子。carrier 里装的都是地址字符串与错误对象，若不清理就会把上一次请求的失败面带进下一次广播；`g` 与 `f` 置 nil 则断开对网关和回调闭包的引用，避免池长期持有调用方对象。

### 为什么"入口快照"与"回调记账"要分两张表

把这三步连起来看，能看清这个机制的精度从哪来：入口快照 `targets` 回答"按调用开始时的事实，谁应该收到这次写"；`ran` 回答"实际上谁收到了"；`ferr` 回答"收到的里面谁办砸了"。三者的差集各有含义——`targets - ran` 是未达，`ran ∩ ferr` 是执行但失败，`targets - ferr` 是完整成功面。任何把两张表合并的方案都会丢掉其中一个差集：只看 `ferr` 就看不见 b，只看 `ran` 就分不清 a 是成功还是失败。调用方拿到的是 `JoinMap(ferr)`，因此未达与执行失败对它是同一种"这次写不完整"的信号，只是 `Unavailable` 这个码暗示了尚未触达。

### 与读广播的对照

同样三个 agent、b 同样掉队，但 `kind = READ`（例如一次 `Exists`）：`targets` 是 nil，扇出只打到 a、c，两者都成功，`hasErr` 保持 false，收尾在 `!hasErr` 处直接返回 nil。网关不会为 b 报任何错——读少一份答案不致命。若 a 回了一个错误，`hasErr` 置位，`ferr[a]` 被 `JoinMap` 返回；b 依然不出现在错误里。这就是"读只收错误、写还补未达"的完整差异。

### 取消时的轨迹

若第 4 步之后客户端超时，`fctx.Err()` 非零：第 5 步里尚未开始的 worker 在 callback 开头 `ictx.Err() != nil` 处直接返回，不记 `ran`；第 6 步的 `fctx.Err() == nil` 不成立，补错整段跳过；第 7 步只返回已经记在 `ferr` 里的错误。调用方拿到的是超时上下文而非一串伪造的 `Unavailable`。

## 关键取舍

**固定目标集 vs 跟随实时拓扑。** 写路径宁可把缩容中故意摘掉的 agent 也报成未达，也不让发现列表的变化把一次部分写伪装成全部写。代价是缩容窗口内的写会多出可重试的报错——用一次误报换"不丢写"。

**补未达 vs 等全部回包。** 网关不等慢 agent：只要 `RangeConcurrent` 汇合就收尾，未达以错误形式上报而不是阻塞成超时。这让写路径的尾延迟由最快的一批 agent 决定，失败面由错误清单完整表达。

**读写分账 vs 统一汇总。** `ran` 只写于 `WRITE`，`hasErr` 只写于读。两套账本分开，读路径保持快路径（成功时连锁都不进），写路径承担核对成本。合并成一套会让读路径为无意义的未达核对买单。

**取消时收手 vs 一律补错。** context 结束时跳过补错，避免把主动取消误归因成 agent 不可用。这是准确性优先于"错误清单看起来完整"的选择。

**池化状态 vs 每次新建。** carrier 跨请求复用，锁内写、锁外读，把分配次数压下来；代价是必须小心清理 `hasErr` 与超大 map，源码用 `maxBroadcastRanCap` 兜底。

## 边界与常见误解

- **以为 `targets` 决定扇出对象，其实它只用于收尾核对**：扇出走 `RangeConcurrent` 的客户端当前快照，入口快照只用来判定"谁该跑却没跑"。两者在广播中途可能不一致，这正是补错存在的原因。
- **以为 `ran` 记的是成功地址，其实它记的是回调执行过的地址**：失败的地址也在 `ran` 里，只是另有 `ferr`。补错只针对"不在 `ran`"的地址。
- **以为读路径也会补未达，其实 `kind != WRITE` 时 `targets` 是 nil 且收尾直接 `!hasErr` 返回**：读广播不会因为少问一台就报错。
- **以为 context 取消后会收到一串 `Unavailable`，其实 `fctx.Err() != nil` 时补错整段被跳过**：取消由调用方感知，网关不往 agent 身上扣帽子。
- **以为 `Unavailable` 能区分无连接与熔断，其实两者文案与返回码完全相同**：要定位具体原因得看客户端侧指标与日志。
- **以为 `hasErr` 会在写路径上置位，其实它只对读路径有用**：`callback` 里 `if c.kind != WRITE` 才 `hasErr.Store(true)`，写路径的成败完全由 `ferr` 表达，`hasErr` 在收尾的 `kind != WRITE` 门槛处也用不上。
- **以为 carrier 归还时两张 map 都保留，其实超大 map 会被直接换掉**：超过 `maxBroadcastRanCap`（256）时换新，避免一次异常大的集群把池永久撑大。
- **以为 `JoinMap` 的顺序不稳定，其实它按 map key 排序后拼接**：同一组错误每次返回的首错一致。
- **以为 `BroadCast` 会重试未达地址，其实它只报不补**：重试策略由调用方或更高层（如 `DoMulti`）决定。

## 源码落点

`pkg/gateway/lb/service/gateway.go` 的 `BroadCast` 拍目标快照、`clientForKind` 选客户端、`broadCastWith` 扇出与补错、`broadcastCarrier` 的 `callback` 记账、`getBroadcastCarrier`/`putBroadcastCarrier` 池化；`internal/net/grpc/client.go` 的 `RangeConcurrent` 与 `RangeSliceConcurrent` 负责把回调扇出到连接快照；`internal/errors/errors.go` 的 `JoinMap` 按 key 排序合并错误；`internal/net/grpc/codes/codes.go` 定义 `Unavailable` 返回码。agent 数查询在 `GetAgentCount` 与 `Addrs`。

## 参考

- [Vald 官方文档：Gateway 与广播](https://vald.vdaas.org/docs/)
- [Vald GitHub 源码仓库](https://github.com/vdaas/vald)
- [gRPC 状态码定义（Unavailable）](https://grpc.github.io/grpc/core/md_doc_statuscodes.html)

## 与主核 / AI 的关系

这一页讲的是分布式写路径里最容易漏掉的一类失败：**调用根本没发出去**。vald 用"入口快照 + 实际执行集合 + 未达补错"三件套，把发现列表漂移造成的部分写变成可见错误。对主核（多模态数据库内核）而言，同构问题是"批量写入时副本节点临时失联，提交路径如何不让调用方误以为全部落盘"——答案是同一套：先固定目标集，再核对未达，错误按目标可枚举。对 AI 工程，多模型投票、多检索器写入、分布式特征回填都要回答"没跑起来的那一路算什么"：要么补错误，要么在语义上明确它可忽略，最忌讳的是静默当成成功。可迁移的三条经验是：目标集在请求入口固定、区分"执行过但失败"与"根本没执行"、context 取消时把归因交还调用方而不是制造假错误。前提是写操作本身要幂等——网关不回滚已经成功的那几路。

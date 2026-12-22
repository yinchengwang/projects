---
project: milvus
feature: rootcoord-timetick-sync
title: 时间戳同步 TimetickSync 与水位推进
page_type: feature
schema_version: 2
refs:
  - path: internal/rootcoord/timeticksync.go
    symbols: [ttHistogram, newTtHistogram, update, get, remove, timetickSync, chanTsMsg, newChanTsMsg, getTimetick, newTimeTickSync, sendToChannel, updateTimeTick, addSession, delSession, initSessions, startWatch, sendTimeTickToChannel, getSessionNum, getDmlChannelNames, getDmlChannelNum, listDmlChannels, addDmlChannels, removeDmlChannels, broadcastDmlChannels, broadcastMarkDmlChannels, getSyncedTimeTick, minTimeTick, ddlSourceID]
  - path: internal/rootcoord/root_coord.go
    symbols: [Core, initInternal, sendTimeTick, sendMinDdlTsAsTt, startTimeTickLoop, startServerLoop, UpdateChannelTimeTick]
  - path: internal/rootcoord/scheduler.go
    symbols: [scheduler, GetMinDdlTs, taskLoop]
  - path: internal/rootcoord/ddl_ts_lock_manager.go
    symbols: [DdlTsLockManager, ddlTsLockManager, GetMinDdlTs]
  - path: internal/rootcoord/dml_channels.go
    symbols: [dmlChannels, newDmlChannels, broadcast, broadcastMark, getChannelNames, addChannels, removeChannels]
  - path: internal/util/sessionutil/session_util.go
    symbols: [Session]
  - path: pkg/util/paramtable/component_param.go
    symbols: [TimeTickInterval, DmlChannelNum]
---

# 时间戳同步 TimetickSync 与水位推进

## 先讲个场景

集群里有好几个 Proxy，每个 Proxy 都在不停地往 DML 渠道里写数据：插入、删除、更新各自带着 TSO 分配出来的时间戳。下游的 DataCoord、QueryNode 在看到某个时间戳 T 时才继续处理，前提是它们得知道「T 之前的数据都已经到了，不会有更晚的时间戳混进来？」。如果直接拿最早提交者的时间戳广播，一个掉队的 Proxy 的数据就会被越过，读出去就是缺一块的视图。

Milvus 的解法是 `timetickSync`：RootCoord 把所有活跃 Proxy 的会话记在一张表里，每轮收集它们各自报告的各渠道时间戳，对每个渠道取最小值，把这个最小值作为 TimeTick 广播给所有 DML 渠道。这样水位永远不超过任何节点已经看到的进度——代价是它也被最慢的那个节点拖住。这页讲这件事的具体实现：会话表怎么维护、一轮快照怎么发布、最小值怎么算、水位记在哪个直方图里、以及它在 streaming 模式下会被谁取代。

<figure class="wiki-viz" data-viz="milvus-tts-map" data-kind="collection-state" data-title="各节点上报时间戳的当前集合"></figure>

## 一句话职责

`timetickSync` 是一个按会话收集 `ChannelTimeTickMsg` 并聚合成渠道级水位的结构：它维护 `sess2ChanTsMap`（会话 → 该会话各渠道的时间戳）、把收齐的一轮快照经 `sendChan` 交给 `startWatch`，由后者对每个渠道取所有会话的最小值，通过 `dmlChannels.broadcast` 发成 `TimeTickMsg`，并把结果记进 `syncedTtHistogram`。

## 机制是什么

### 会话表与会话的生命周期

`timetickSync` 的核心字段是 `sess2ChanTsMap map[UniqueID]*chanTsMsg`，键是 Proxy 的 `ServerID`。值是 nil 表示「该会话这一轮还没交」，非 nil 则是上一个窗口里它交来的 `ChannelTimeTickMsg` 解析结果。会话从哪来？`initInternal` 里构造 `proxyWatcher` 时把 `c.chanTimeTick.initSessions` 注册为初始会话回调，把 `AddSessionFunc(c.chanTimeTick.addSession)` 与 `DelSessionFunc(c.chanTimeTick.delSession)` 注册为增删回调；`addSession` 对版本 `>=2.6.0-dev` 的新 Proxy 直接忽略（新 Proxy 不再参与根时间戳同步），旧会话则加入表并置 nil。

### 每轮上报：updateTimeTick

`updateTimeTick(in, reason)` 持 `t.lock`。它依次校验：`len(in.ChannelNames)==0 && in.DefaultTimestamp==0` 时直接 return nil；`len(in.Timestamps) != len(in.ChannelNames)` 报内部错误；`in.Base.SourceID` 不在 `sess2ChanTsMap` 报错「unrecognized session」；对 DDL 源（`sourceID == -1`）还检查 `DefaultTimestamp` 是否小于上一轮，回退只 Warn 并丢弃。校验通过后写入 `newChanTsMsg(in, cnt)`：首见计数为 1，重复上报把计数 `prev.cnt+1`。随后 `sendToChannel()` 做一次「能不能凑齐」的判定。

### sendToChannel：凑齐才发布

它先在 `sess2ChanTsMap` 里找值是 nil 的会话（记入 `idleSessionList`）与最大计数 `maxCnt`。只要 `idleSessionList` 非空就不发布（若 `maxCnt % 10 == 0` 打告警「session idle for long time」）。全部非 nil 时：建一个克隆 map `ptt`，并把 `sess2ChanTsMap` 每个键重新写成 nil（开启新窗口）。然后非阻塞地把 `ptt` 送到容量 1 的 `sendChan`：若消费者还没取走，这次 `ptt` 就被丢弃，因为旧的比新的更值得关心。

### startWatch：每渠道取最小值并广播

`startWatch` 先注册 `streamingNotifier`：如果 streaming 服务就绪，本循环记录一条日志后直接返回（streaming 模式接管）。否则启动 `timerecord.LongTermChecker`（`ttChecker`，周期 2 分钟）。循环里每次从 `sendChan` 收到 `sessTimetick`：取 `local := sessTimetick[ddlSourceID]`，其 `chanTsMap` 为空就跳过；对 `local.chanTsMap` 的每个渠道启动一个 goroutine，从 `minTs := ts`（DDL 源的值）出发遍历所有会话的 `getTimetick(chanName)` 取更小者，再 `sendTimeTickToChannel([]string{chanName}, mints)`。成功后 `syncedTtHistogram.update(chanName, mints)`。

### 会话离开也触发一次判定

`delSession(sess)` 在会话存在时 `delete` 它并再调一次 `sendToChannel()`——因为表里少了一个可能永远不交的会话，原本凑不齐的一轮现在也许能发。`addSession` 反过来把新会话以 nil 加入，会让下一轮凑不齐。这样实时的 Proxy 上下线自然影响水位推进的节奏。

### streaming 模式下会被取代

`startWatch` 与 `startTimeTickLoop` 都在进入时检查 `snmanager.StaticStreamingNodeManager.RegisterStreamingEnabledListener` 得到的 notifier：若 `streamingNotifier.IsReady()` 为真，两者都不启动各自的循环（后者只负责 DDL 源 tick），并在 `Ready()` 事件到来时退出正在运行的循环。原因是 streaming 架构下由 streamingnode 在 WAL 上统一打 TimeTick，`rootcoord` 不再广播。

## 数据结构长什么样

### timetickSync 的字段

```go
type timetickSync struct {
    ctx      context.Context
    sourceID typeutil.UniqueID
    dmlChannels *dmlChannels
    lock sync.Mutex
    sess2ChanTsMap map[typeutil.UniqueID]*chanTsMsg
    sendChan chan map[typeutil.UniqueID]*chanTsMsg
    syncedTtHistogram *ttHistogram
}
```

字段分四组：**身份**（`ctx`、`sourceID`）、**渠道**（`dmlChannels`，负责把消息真的广播出去）、**会话表与快照通道**（`sess2ChanTsMap`、`sendChan`）、**输出水位**（`syncedTtHistogram`）。`sourceID` 是本 RootCoord 的服务器 ID，被写进每条 TimeTickMsg 的 `Base.SourceID`，便于下游辨认来源。

### chanTsMsg 与会话内的时间戳

`chanTsMsg` 有三个字段：`chanTsMap map[string]Timestamp`、`defaultTs Timestamp`、`cnt int64`。`newChanTsMsg(in, cnt)` 把 `in.ChannelNames[i]` 与 `in.Timestamps[i]` 配成 map 项，`defaultTs` 取 `in.DefaultTimestamp`。`getTimetick(channelName)` 查 map 命中就返回，否则回退到 `defaultTs`——这解决了一轮里某个渠道没单独报告、却仍应参与最小值计算的场景。

### ttHistogram 与 syncedTtHistogram

`ttHistogram` 只是包了一层的 `*typeutil.ConcurrentMap[string, Timestamp]`（泛型并发 map）。`update(channel, ts)` 是 `Insert`（覆盖写而非取小），`get(channel)` 查不到返回 `ZeroTimestamp`，`remove(channels...)` 逐个 `GetAndRemove`。实例叫 `syncedTtHistogram`，记录每个渠道最近一次成功广播出去的水位。`getSyncedTimeTick(channel)` 就是读它。

### 快照形状

`sendChan` 的元素类型是 `map[UniqueID]*chanTsMsg`，即「会话 ID → 该会话这一轮的渠道表」。它容量为 1（`newTimeTickSync` 注释里说明：Milvus 只关心最新一次 time tick）。`getSessionNum()` 读会话表长度，`listDmlChannels()`/`getDmlChannelNum()`/`addDmlChannels()`/`removeDmlChannels()` 是对 `dmlChannels` 的薄包装。`minTimeTick(tt ...Timestamp)` 是给别处用的取最小值工具。

### 三种视图的对照

把上面几个类型放在一起，可以看清 `timeticksync.go` 的数据流向。最左边是输入：`ChannelTimeTickMsg`，它来自两处——Proxy 通过 gRPC 调用 `UpdateChannelTimeTick`，RootCoord 自己的 `startTimeTickLoop` 则把 DDL 源时间戳经 `sendTimeTick` 送进来。输入经 `updateTimeTick` 校验后变成 `chanTsMsg`，存进 `sess2ChanTsMap`，外层键是会话编号，内层键是渠道名。中间一层是 `sendChan`，容量为 1，元素是整轮快照，即一张从会话编号指向该会话渠道表的映射。最右边是输出：`startWatch` 消费快照，对每个渠道取所有会话里的最小值，把结果广播成 `msgstream.TimeTickMsg` 发往 `dmlChannels`，同时把值写进 `syncedTtHistogram`。

这条数据流有三个容易忽略的细节。第一，`defaultTs` 是所有本轮没单独报告渠道的回退值，因此一个会话只需报告发生变化的渠道，就能参与全部渠道的最小值比较。第二，`cnt` 记录每个会话累计上报了多少轮，只在判断某会话是否长期未报时使用（`maxCnt % 10 == 0` 会打告警），既不参与最小值，也不决定谁先被等待。第三，`getTimetick` 先把稀疏上报补齐为完整向量，最小值再在这个补齐后的向量上逐个比较。理解这三点，就能明白为什么一轮里只报了一个渠道、也能推动其他未变化渠道的水位。

<figure class="wiki-viz" data-viz="milvus-tts-steps" data-kind="step-machine" data-title="水位逐轮推进的步骤"></figure>

### 为什么凑齐而不是等超时

这里没有超时兜底。`updateTimeTick` 只会更新某会话的值并尝试发布，`sendToChannel` 只检查是否还有会话为 nil，二者都不看时间。一个会话长期不来，其余会话每轮上报都只会把 `sess2ChanTsMap` 里自己的那一格写好，但发布条件永远不满足，于是水位停在最后成功发布的那个值。代码用两处观测弥补：一是 `maxCnt % 10 == 0` 时打「session idle for long time」告警，点出哪些会话在发呆；二是 `startWatch` 的长稳检查 `timerecord.LongTermChecker`，若 2 分钟没成功同步就告警。两者都是提示，不会自动踢掉会话或伪造它的值——宁可停住，也不越界。

## 一次操作里数据怎么变

看一条来自 Proxy 101 的时间戳消息。**收到前**：`sess2ChanTsMap` 里 101 的值是 nil（上一窗口已被 `sendToChannel` 置空），`sendChan` 里空，`syncedTtHistogram["chan-1"]` 是上一次广播出去的值，`sendChan` 的深度为 0。

**updateTimeTick 进入**：加 `t.lock`；`ChannelNames` 与 `Timestamps` 长度一致；`SourceID=101` 在表里，通过。构造 `chanTsMsg{chanTsMap: {"chan-1":150}, defaultTs: 150, cnt: prev.cnt+1}` 并写回 `sess2ChanTsMap[101]`。

**判定**：`sendToChannel` 扫描表，发现 102、103 仍是 nil → `idleSessionList` 非空 → 立即 `return false`；`updateTimeTick` 释放锁返回 nil。此时表里 101 这一格变成 150，其他格仍是 nil（等待它们各自的下一轮）。

**都到齐后**：假设 102、103 也先后上报，最后一次 `updateTimeTick` 里 `sendToChannel` 发现无 nil：克隆 `ptt`（含 101/102/103 及 DDL 源 -1 四份 `chanTsMsg`），把四格全部复位成 nil，`select` 把 `ptt` 送入 `sendChan`（深度变 1）。

**消费者取走**：`startWatch` 收到 `sessTimetick`；`local := sessTimetick[-1]`，对其 `chanTsMap`（所有 DML 渠道）逐渠道 goroutine：`mints` 从 150 起，逐个比较 101/102/103 各 `getTimetick(chanName)`，取到最小（例如 102 只到 120）→ 广播 `TimeTickMsg{TimeStamp: 120}`；成功后 `syncedTtHistogram["chan-1"]` 更新为 120。

**回看水位变化**：`syncedTtHistogram` 从上一轮 100 变成 120——只进不退，只要 102 仍是 120 它就停在那；直到所有人都超过 120 才会前进。

**再对比一次 DDL 源的上报**：`sendMinDdlTsAsTt` 每 200ms 取 `min(ddlTsLockManager.GetMinDdlTs(), scheduler.GetMinDdlTs())`，构造一份全渠道填同一时间戳的 `ChannelTimeTickMsg`（`SourceID=-1`），调 `sendTimeTick` 进入同一个 `updateTimeTick`。它在本轮里就以 `ddlSourceID` 这一格出现；如果 `scheduler` 里的队列还没清空，它的值停住，于是最小值被它压住——这正是「DDL 未完成会卡住时间戳广播」的机制。反过来若所有 Proxy 都领先它，最小值仍等于 DDL 源，说明广播速度同时被两条输入的最慢者约束。

**最后看一次渠道变化**：某集合新建时，某个 DDL ack 回调调用 `addDmlChannels(names...)` 把新渠道注册进 `dmlChannels`。此后 `sendTimeTick` 里 `listDmlChannels()` 返回的渠道列表就多了这一条，于是后续每轮 `ChannelTimeTickMsg` 的 `ChannelNames` 与 `Timestamps` 都包含它，`startWatch` 也会为它单独取最小值并广播。删除渠道时 `removeDmlChannels` 把它从广播集合里去掉，但历史图 `syncedTtHistogram` 中它最后的值保留下来——因为已经对外宣布过的水位不能凭空消失。

**把六个状态记成一行**：开始是「各会话 nil，等待上报」；某个会话上报后进入「部分已报」，这一格变成非 nil；全部非 nil 后 `sendToChannel` 克隆快照、把所有格写回 nil、快照进 `sendChan`，状态变成「快照待消费」；`startWatch` 取走后「快照已消费」，逐渠道取最小值；广播成功则「水位已更新」，直方图记下 mints；若下一窗口有人没交，就回到「部分已报」并一直卡在那里，posted 值只对无缺项的轮次成立。

<figure class="wiki-viz" data-viz="milvus-tts-curve" data-kind="curve-plot" data-title="节点上报间隔与水位滞后的关系"></figure>

## 关键取舍

**取最小值，牺牲快换取不漏。** 每个渠道的水位等于所有会话的最小上报值。好处是任何节点都不会被越过；代价是最慢节点决定整体进度——一个 Proxy 卡顿 1 秒，所有下游的读都停在它的时间戳上。

**凑齐才发，允许卡住。** `sendToChannel` 要求所有会话本轮都有值才发布，防止拿上一轮旧值冒充本轮。代价是一个会话长期不来（进程挂了但会话还在）会让水位停住。`maxCnt % 10` 告警与 `timerecord.LongTermChecker` 只是观测提示，不是自动踢除机制。

**容量 1 的快照通道，丢掉过时值。** `sendChan` 只放最新一份，满了就丢。下游关心的是「最新的水位」，旧的快照没有价值，所以这种丢弃是安全的——但代价是不可能靠通道回放历史。

**双源合成更保守。** DDL 源本身是 `min(scheduler 水位, ddlTsLockManager 水位)`，再与 Proxy 取最小。后台带锁 DDL 若 `inProgressCnt>0`，`ddlTsLockManager` 返回不变的 `lastTs`，从而让整个 DDL 源时间戳停滞，保护进行中的元数据变更。

**旧 Proxy 才参与，新 Proxy 不参与。** `addSession`/`initSessions` 对版本 `>=2.6.0-dev` 的 Proxy 直接跳过。这说明这套 timetickSync 是给旧架构（rootcoord 广播时间戳）用的兼容路径；streaming 模式下由 `streamingNotifier` 让两个循环都不运行。

## 边界与常见误解

**误解一：水位等于最快的节点。** 不是，而是所有会话上报值中的最小值——最慢的那个决定水位。`syncedTtHistogram.update` 写入的是 `mints`，即比较后的最小值。

**误解二：单轮没凑齐时会用旧值顶上。** 不会。`sendToChannel` 只要发现任一会话是 nil 就 return false，整轮不发布。会话表里上一轮的值已被复位成 nil，不会被拿来凑数。

**误解三：水位会因某轮更小而后退。** 在同一轮内最小值取自己，跨轮若是 `defaultTs` 回退，`updateTimeTick` 对 DDL 源直接丢弃；`syncedTtHistogram.update` 虽是覆盖写，但输入因凑齐判定保持单调，所以实际观测到的水位不回退。`removeDmlChannels` 也明确不清直方图。

**误解四：新版本 Proxy 也走这套同步。** `addSession` 对 `>=2.6.0-dev` 直接忽略；streaming 就绪时 `startWatch` 与 `startTimeTickLoop` 都会退出。这套机制是旧架构路径。

**误解五：`sendToChannel` 内部加锁。** 它自身不加锁，依赖调用方（`updateTimeTick`、`initSessions`、`addSession`、`delSession`）先持 `t.lock`；直接调用会破坏互斥。

**误解六：空消息或长度不匹配也会被记录下来。** 不会。`updateTimeTick` 对「无渠道名且默认时间戳为 0」的消息直接返回 nil，不做任何记录；`Timestamps` 与 `ChannelNames` 长度不等则报内部错误并返回，也不会更新会话表。

**误解七：会话退出了，历史它贡献的那个小值会被追认。** `delSession` 只是把会话从表里删掉并重试一次发布，已经记进 `syncedTtHistogram` 的值不回退；接下来的窗口里最小值只由仍在表中的会话与 DDL 源决定，被删会话不再参与。

## 源码落点

| 文件 | 符号 | 作用 |
|---|---|---|
| `internal/rootcoord/timeticksync.go` | `timetickSync` / `chanTsMsg` / `newTimeTickSync` | 会话表、快照通道与构造 |
| `internal/rootcoord/timeticksync.go` | `updateTimeTick` / `sendToChannel` | 上报校验、凑齐判定与发布 |
| `internal/rootcoord/timeticksync.go` | `startWatch` / `sendTimeTickToChannel` | 消费者取最小值、广播与记账 |
| `internal/rootcoord/timeticksync.go` | `addSession` / `delSession` / `initSessions` | 会话增删与初始化，版本过滤 |
| `internal/rootcoord/timeticksync.go` | `ttHistogram` / `syncedTtHistogram` / `getSyncedTimeTick` | 水位直方图与读取 |
| `internal/rootcoord/timeticksync.go` | `dmlChannels` 相关统一方法 | 渠道名增删与广播包装 |
| `internal/rootcoord/root_coord.go` | `initInternal` / `startServerLoop` | 构造与启动两个循环 |
| `internal/rootcoord/root_coord.go` | `sendMinDdlTsAsTt` / `sendTimeTick` / `startTimeTickLoop` | DDL 源时间戳的生成与注入 |
| `internal/rootcoord/root_coord.go` | `UpdateChannelTimeTick` | Proxy 上报的 gRPC 入口与校验 |
| `internal/rootcoord/scheduler.go` | `GetMinDdlTs` / `syncTsLoop` | 普通 DDL 水位与定时注入 |
| `internal/rootcoord/ddl_ts_lock_manager.go` | `ddlTsLockManager.GetMinDdlTs` | 后台带锁 DDL 的水位 |
| `pkg/util/paramtable/component_param.go` | `TimeTickInterval` / `DmlChannelNum` | tick 间隔默认 200ms 与渠道数默认 16 |

## 参考

- [Milvus 源码：rootcoord/timeticksync.go](https://github.com/milvus-io/milvus/blob/master/internal/rootcoord/timeticksync.go)
- [Milvus 源码：rootcoord/root_coord.go](https://github.com/milvus-io/milvus/blob/master/internal/rootcoord/root_coord.go)
- [Milvus 源码：rootcoord/dml_channels.go](https://github.com/milvus-io/milvus/blob/master/internal/rootcoord/dml_channels.go)
- [Milvus 源码：rootcoord/scheduler.go](https://github.com/milvus-io/milvus/blob/master/internal/rootcoord/scheduler.go)
- [Milvus 源码：rootcoord/ddl_ts_lock_manager.go](https://github.com/milvus-io/milvus/blob/master/internal/rootcoord/ddl_ts_lock_manager.go)

## 与主核 / AI 的关系

- **水位取最小是分布式可见性的通用骨架**：主核的单机 MVCC 可见性靠事务 ID 比较与最小活跃事务号（类似最小水位）；Milvus 把同样的「最小者决定边界」搬到多节点收敛上，用于时间戳可见性。对比两者可见：单机有锁表可直接查，多节点必须靠消息交换。
- **凑齐窗口 + 有界最新快照**：`sendChan` 容量 1 丢弃过时快照，是「状态型消��者只关心最新状态」的典型；与日志回放型消费者（需要完整历史）相反，选哪个取决于消费者是否需要重放。
- **给主核的教训**：任何「等待所有参与者」的窗口都会把最慢者变成全局瓶颈；要有旁路与可观测（告警、长稳检查），也要有明确的降级路径（新版本 Proxy 不走这套，streaming 模式接管）。

## 怎么实现的

### 构造：恢复既有渠道

`newTimeTickSync` 先 `getNeedChanNum(Params.RootCoordCfg.DmlChannelNum, chanMap)` 决定渠道数（`DmlChannelNum` 默认 16），再用 `newDmlChannels(initCtx, factory, Params.CommonCfg.RootCoordDml.GetValue(), int64(chanNum))` 建 `dmlChannels`，并把 `chanMap` 里每个集合记录的物理渠道名逐个 `addChannels` 恢复进来。随后 `initSessions` 还会先把 `ddlSourceID`（-1）本身放进会话表，再把历史 Proxy 会话加入。`ddlSourceID` 是 DDL 时间戳源，由 RootCoord 的 `startTimeTickLoop` 每 200ms 通过 `sendTimeTick` 上报。

### updateTimeTick 的校验顺序

参数校验严格下令：空消息（无渠道名且默认时间戳 0）静默返回；长度不等报 `WrapErrServiceInternalMsg`；`SourceID` 不在会话表同样报内部错误。三者之外，DDL 源的非单调回退检查是单独的：`sourceID == t.sourceID` 不成立时才走——注意代码条件是 `in.Base.SourceID == t.sourceID` 且 `prev != nil && in.DefaultTimestamp < prev.defaultTs`，成立才 Warn 返回 nil（不更新）。这保护了 DDL 源的时间戳不倒退。

### sendToChannel 的二次判断与重入

`updateTimeTick` 在 `t.lock` 内调用 `sendToChannel`，所以 `sendToChannel` 本身不再加锁（注释明确「lock is needed by the invoker」）。`initSessions`、`addSession`、`delSession` 同样在锁内调它。判定逻辑有两层：一是是否有 idle/nil 会话；二是 `select` 里 `sendChan` 是否有空位。有 nil 就整轮放弃；`sendChan` 满了就丢这轮快照但会话表已经复位成 nil，新一轮会收集下一批上报。

### startWatch 的 goroutine 模型

每收到一个快照，`startWatch` 就在主循环里遍历 `local.chanTsMap`，对每个渠道 `go func(chanName, ts)` 启动一个 goroutine 取最小值并广播，最后 `wg.Wait()` 等全部完成。广播耗时超过 `TimeTickInterval` 时只打 Warn（`rootcoord send tt to all channels too slowly`）。整轮结束后 `checker.Check()` 重置长稳计时，避免 2 分钟无 tick 告警。

### DDL 源时间从哪来

RootCoord 的 `startTimeTickLoop` 用 `time.NewTicker(TimeTickInterval)`（默认 200ms）循环 `sendMinDdlTsAsTt()`。后者每当 RootCoord 状态为 `Healthy` 时才执行：取 `minBgDdlTs := c.ddlTsLockManager.GetMinDdlTs()` 与 `minNormalDdlTs := c.scheduler.GetMinDdlTs()` 的较小者；为 `ZeroTimestamp`（启动中）或 `MaxTimestamp`（异常）时只 Warn 不发送；否则构造 `ChannelTimeTickMsg`（`ChannelNames` 为全部 DML 渠道名，`Timestamps` 全填 t，`SourceID=ddlSourceID`）交给 `chanTimeTick.updateTimeTick(ttMsg, "timetick loop")`。

### ddlTsLockManager 与 scheduler 的两条输入

- `scheduler.GetMinDdlTs()`：由 `setMinDdlTs` 在每次任务完成后从最小堆弹出已完成任务、写 `minDdlTs`。`scheduler` 还有 `syncTsLoop` 定时注入空任务推高水位。
- `ddlTsLockManager.GetMinDdlTs()`：若 `inProgressCnt.Load()>0` 返回 `lastTs`（有进行中的后台 DDL 时不推进）；否则在 `Lock()` 内 `tsoAllocator.GenerateTSO(1)` 得新 TS，`UpdateLastTs(ts)` 后返回。
- 两者取最小成为 DDL 源的 `DefaultTimestamp`，进入 timetickSync 后再与各 Proxy 的来源取最小。

### sendTimeTickToChannel 的打包

方法签名 `sendTimeTickToChannel(chanNames []string, ts typeutil.Timestamp) error`。它先算 `sub := tsoutil.SubByNow(ts)`，对每个渠道名设 `metrics.RootCoordInsertChannelTimeTick.WithLabelValues(chanName).Set(float64(sub))`。然后构造 `msgstream.MsgPack{Msgs: []}`，里面放一个 `*msgstream.TimeTickMsg`：`BaseMsg{BeginTimestamp: ts, EndTimestamp: ts, HashValues: []uint32{0}}`，内嵌 `*msgpb.TimeTickMsg{Base: MsgBase(MsgType_TimeTick, Timestamp: ts, SourceID: t.sourceID)}`。最后 `t.dmlChannels.broadcast(chanNames, &msgPack)`。

### 读水位的其他调用点

`getSyncedTimeTick(channel)` 是供其他 RootCoord 代码读最近一次成功广播的时间戳的接口。`broadcastDmlChannels` 与 `broadcastMarkDmlChannels` 让 RootCoord 能用同一组 DML 渠道发送别的消息（后者的返回 `map[string][]byte` 用于标记），`removeDmlChannels` 在移除渠道时**刻意不**清 `syncedTtHistogram`（源码注释：channel ts shouldn't go back），以维持「历史上已经对外广播过的水位」证据不丢。

### 与 DML 渠道管理的关系

`chanMap` 哪里来？`initInternal` 里 `chanMap := c.meta.ListCollectionPhysicalChannels(c.ctx)`——从 MetaTable 读出每个集合对应的物理渠道名。启动恢复时这些渠道会被加回 `dmlChannels`，保证已有数据的渠道也能收到时间戳广播。新建集合的渠道由别处（DDL ack 回调）通过 `addDmlChannels` 加进来。

### 测试与阅读线索

`timeticksync_test.go` 里有 `TestTimetickSync`、`TestMultiTimetickSync`、`Test_ttHistogram_get`、`TestTimetickSyncWithExistChannels`、`TestTimetickSyncInvalidName` 五个用例，`dml_channels_test.go` 则有 `TestDmlChannels`、`TestGetNeedChanNum` 等；前者覆盖会话表更新与历史图读取，后者覆盖多渠道的注册与广播。阅读时留意 `getNeedChanNum`：它把配置的 `DmlChannelNum` 与当前已用渠道数比较取大者，所以扩容历史不会缩编。另有两处易混：`addSession` 过滤新版本 Proxy 的条件是 `>=2.6.0-dev`；`startWatch` 的 `RegisterStreamingEnabledListener` 失败时直接返回（只留日志），不会对外报错。

### 与渠道管理对象的衔接

`ttHistogram` 内嵌的是 `*typeutil.ConcurrentMap[string, Timestamp]`，这是 Milvus 自带的泛型并发映射，内部用分段锁降低冲突。它的 `Insert` 是覆盖写，`Get` 返回 `(value, ok)`，`GetAndRemove` 用于移除。这意味着 `ttHistogram.update(channel, ts)` 并不会自己取最小值——它只是记录「这次广播出去的值」。最小值语义全部由 `startWatch` 里的比较逻辑保证，二者不要混淆。

`dmlChannels` 一侧还有一个 `channelsHeap`（按某种优先级排序的 `dmlMsgStream` 指针堆），用来在多条 DML 渠道间做选择。它与本页的水位计算无关，但在阅读 `dml_channels.go` 时会遇到，知道它属于「渠道选择」而非「时间戳聚合」可避免张冠李戴。

### 字段之间的生命周期对应

会话表里一个键的三种可能形态很关键。**nil**：该会话在表里但本轮尚未上报——`sendToChannel` 会因它而放弃整轮。**非 nil**：本轮已上报，记录着 `chanTsMap` 与 `cnt` 计数。**键不存在**：会话不在表里（没加入或已 `delSession`），`getSessionNum` 少计它，最小值计算也不会看它。`addSession` 把新会话写成 nil；`delSession` 删除并立即调 `sendToChannel`；`sendToChannel` 在成功发布后把所有键写回 nil。三者配合让「凑齐」的判定简单而明确。

### 一张图的读法

把上面几个类型放在一起看，可以画出 `timeticksync.go` 的数据流向。最左边是输入：`ChannelTimeTickMsg`（来自 gRPC 的 `UpdateChannelTimeTick` 或 RootCoord 自己的 `sendTimeTick`）。它经 `updateTimeTick` 校验后变成 `chanTsMsg` 存进 `sess2ChanTsMap[sourceID]`，键是会话编号，值是这一轮该会话各渠道的时间戳与默认值。中间一层是 `sendChan`，容量 1，元素是整轮快照 `map[UniqueID]*chanTsMsg`。最右边是输出：`startWatch` 消费快照，按渠道取最小值后发 `msgstream.TimeTickMsg` 到 `dmlChannels`，同时把值写进 `syncedTtHistogram[chanName]`。

这条数据流有三个汇聚点值得记住。第一，`defaultTs` 是所有「本轮没单独报告」渠道的回退值，它让一个会话只需报告发生变化的渠道即可参与全部渠道的最小值计算。第二，`cnt` 只是每个会话的累计上报次数，用来判断某个会话是否长时间未报（`maxCnt % 10 == 0` 时告警），它不参与最小值计算，也不决定谁先被等待。第三，`getTimetick(chanName)` 用「命中 map 就返回、否则回退 defaultTs」的规则把稀疏的渠道上报补齐成完整的向量，最小值比较对这些补齐后的值逐个进行。


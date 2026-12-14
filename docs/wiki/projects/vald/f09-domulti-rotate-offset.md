---
project: vald
feature: domulti-rotate-offset
title: DoMulti 多播与轮转偏移：打到 replica 个 agent 就收手，起点每轮右移一格
page_type: feature
schema_version: 2
refs:
  - path: pkg/gateway/lb/service/gateway.go
    symbols: [DoMulti, getDoMultiCarrier, putDoMultiCarrier, doMultiCarrier, visit, NextRotateOffset, GetAddrs]
  - path: internal/net/grpc/client.go
    symbols: [RangeSliceConcurrent, OrderedRange]
  - path: pkg/gateway/lb/handler/grpc/insert.go
    symbols: [Insert, errByTarget, locs, warnPartialWrite]
  - path: internal/errors/errors.go
    symbols: [JoinMap]
---

# DoMulti 多播与轮转偏移：打到 replica 个 agent 就收手，起点每轮右移一格

## 先讲个场景

客户端写一条向量，配置是三副本。集群里有十个 agent。如果网关把这次写广播给全部十个，网络与 agent 侧的压力就是实际需要的三倍多——三副本只需要三个 agent 各存一份，剩下七个只是陪跑。反过来，如果每次都固定打前三个 agent，前三个就会吃掉全部写流量，其余七个长期空闲，一旦前三个里有机器抖动，写入成功率立刻塌下去。

`DoMulti` 就是这道选择题的答案：一次写只要求成功打到 `replica` 个 agent，起步位置由 `NextRotateOffset` 在全部 agent 地址上轮转，这次从第三台开始，下次从第四台开始，把写压力摊平。第一轮若因为个别 agent 熔断、连接不健康而没凑够数，它会把已经访问过的地址排除掉，再按地址顺序补一轮。补完还不够？那就把已有结果交给调用方，由调用方决定是报部分成功还是报错。

这里有个容易误读的边界：`DoMulti` 的"够数"是按回调成功次数算的，不是按 agent 总数算的；而且它的补打是"再走一遍剩余地址"，不是无限重试。把它当成"广播到所有 agent"会误判写放大，把它当成"重试直到成功"又会误判写入的可靠性。这一页就把首轮扇出、轮转偏移推进、补打收口这三段讲清楚。

## 一句话职责

`DoMulti(ctx, num, f)` 取网关当前全部 agent 地址，把 `num` 夹到 `[0, len(addrs)]`，用 `NextRotateOffset` 选一个环形起点，通过 `RangeSliceConcurrent` 只让前 `limitInt` 个 agent 执行回调并累计成功数 `cur`；若首轮成功数不足或扇出报错，构造已访问地址集合，用 `OrderedRange` 在未访问地址上补打直到凑够或遍历完，最后返回扇出层错误——调用方再结合成功的 `locs` 判定部分写。

## 机制是什么

### 它解决什么

**第一，把"写几份"与"集群多大"解耦。** 调用方传进来的 `num` 通常是副本数 `s.replica`，它与 agent 总数无关。十个 agent 配三副本，`limitInt` 就是三，写请求只扇出三个目标。数据分布在哪些 agent 上由其余机制（discoverer 地址池、索引分布）负责，`DoMulti` 只管"这次要几份成功"。

**第二，用轮转起点摊平写压力。** 若起点恒为零，每批写都打地址列表的前三段，前三台会长期超载。`NextRotateOffset(total)` 用一个原子计数器 `rrIdx` 每次加一后取模，返回 `[0, total)` 内的起点；`RangeSliceConcurrent` 从这个起点往后环形取 `limitInt` 个地址，`idx >= n` 时减一圈。于是同一份三副本写会依次落在不同的三台组合上。

**第三，给失败留一条补打路径。** 首轮命中的 agent 可能熔断打开、连接不健康或回调返回错误，这些地址不会贡献成功数。`DoMulti` 把首轮实际访问过的地址记进 `visited`，成功数不足时从 `addrs` 里排除它们，剩下的按地址顺序再走一轮。补打用 `OrderedRange` 而不是并发扇出，且每次回调前都再判一次 `c.cur.Load() < limit`——一旦凑够就不再多打。

<figure class="wiki-viz" data-viz="vald-domulti-flow" data-kind="flow-chart" data-title="DoMulti 首轮扇出与凑不够数时补打的流程分叉"></figure>

### 它不解决什么

- **不保证恰好写满 num 份。** `DoMulti` 只在还有未访问地址时尽力补打；全部 agent 都试过仍不够，它返回的是扇出层错误或 nil，成功份数由调用方从 `locs` 里数。写不満副本属于"欠副本"，由调用方告警或后续 correction 作业纠偏。
- **不按地址去重成功结果。** 成功地址记进 `visited` 是为了"别再打第二次"，不是业务结果去重；业务侧的 `locs` 由调用方自己维护。
- **不重试同一个目标。** 首轮失败的 agent 进了 `visited`，补打时被排除。客户端自己的 backoff 可能在单次调用内重试同一目标，但那是客户端层的事，不在 `DoMulti` 的控制里。
- **不在 `num` 大于 agent 数时打满多轮。** `limitInt` 被夹到 `len(addrs)`，所以最多每个 agent 一次；配错副本数导致 `num` 远超集群规模时，扇出静默收敛到全部 agent，不会报错。

### 上下游是谁

- **上游**：`Insert` 用 `s.replica` 调 `DoMulti`，更新路径（update 源文件）的补副本分支也用它；调用方只提供回调 `f`，不感知轮转与地址池。
- **下游**：`RangeSliceConcurrent` 负责按起点与数量从客户端连接快照取目标；补打走 `OrderedRange`。两者都在 `internal/net/grpc/client.go`。
- **调用方收尾**：`Insert` 把成功地址累进 `locs`、失败地址累进 `errByTarget`，最后用 `JoinMap` 合并错误，并在成功份数不足时调 `warnPartialWrite`。`DoMulti` 自己不返回成功份数。

## 数据结构长什么样

### doMultiCarrier 的五个字段

`doMultiCarrier` 是每次 `DoMulti` 调用借出的状态载体：`g *gateway` 指回网关、`f` 是调用方回调、`visitFn` 是绑到自身 `visit` 方法的函数值、`visited []string` 存已访问地址、`cur atomic.Int64` 记成功次数、`limit int64` 是目标份数。成功数用原子量而非普通整数，是因为首轮 `RangeSliceConcurrent` 会并发调用 `visit`，多个 worker 同时 `c.cur.Add(1)`。

`visit` 的逻辑很短但顺序关键：`if c.cur.Load() >= c.limit { return nil }` 先做快路径，凑够就直接返回不再打；然后 `c.f(ictx, addr, ...)` 执行业务回调，失败直接返回错误不记成功；最后 `pos := int(c.cur.Add(1) - 1)` 把成功数加一并取到下标，若 `pos < len(c.visited)` 就把地址写进 `visited`。注意 `visited` 的长度在借出时已被置为 `limitInt`，所以每次成功恰好占一个槽位，不会越界。若首轮一个都没成功，`visited` 全是空串，补打阶段的 `seen` 集合也因此为空——所有地址都会进入 `remaining`。

### 成功计数与已访问切片的一致性

`cur` 与 `visited` 由同一行更新维护：`pos := int(c.cur.Add(1) - 1)` 先把原子计数加一，再用减一后的值当写入下标。因为 `Add` 是原子的，并发调用 `visit` 时每个成功者拿到互不相同的 `pos`，正好落在 `[0, limitInt)` 内——这正是 `getDoMultiCarrier` 保证 `len(visited) == limitInt` 的原因。若某个回调返回错误，`Add` 不会执行，`visited` 里就留下一个空串；补打阶段的循环用 `if addr != ""` 跳过空槽，不会把空串当成地址去匹配。这套"原子下标 + 定长切片"的组合让并发记账无需额外加锁，是 `DoMulti` 能在高 QPS 下保持轻量的关键。

### rrIdx 的原子性与溢出

`rrIdx atomic.Uint64` 挂在 `gateway` 结构体上，与 `vcCache`、`client` 并列，还留了 `_ [128]byte` 做字段对齐。它只有 `NextRotateOffset` 一个写入点：`g.rrIdx.Add(1)`。多个 goroutine 并发请求时，原子加一保证每个请求拿到不同的计数值，起点因此均匀推进。`uint64` 在可预见的请求量下不会溢出；即便溢出，Go 的无符号回绕也能让取模继续工作——从一个极大的值回到零，起点依然在合法区间。这也说明轮转起点不是一个需要精确持久化的状态：它只服务于负载均衡，重启后从零开始完全可以接受。

<figure class="wiki-viz" data-viz="vald-rotate-step" data-kind="step-machine" data-title="NextRotateOffset 在多次请求间的轮转偏移推进"></figure>

### carrier 池化与容量上限

`getDoMultiCarrier(g, limitInt, f)` 从 `doMultiCarrierPool` 借出对象，设置 `g`、`f`、`limit`，把 `cur.Store(0)`，并按 `cap(c.visited) >= limitInt` 决定是截取到 `limitInt` 长度还是重新分配。`putDoMultiCarrier` 归还时若 `cap(c.visited) > maxDoMultiVisitedSliceCap`（256）就新分配一个小切片丢弃大的，否则 `clear` 后截到零长；`g` 与 `f` 置 nil 断开引用。这样高频写路径不会每次都分配两张切片。

### 起点从哪来

`NextRotateOffset(total)` 在 `total <= 1` 时直接返回零——只有一台 agent 时轮转没有意义。否则 `int((g.rrIdx.Add(1) - 1) % uint64(total))`：`rrIdx` 是 `gateway` 上的 `atomic.Uint64`，每次调用加一，减一后取模得到从零开始的递增起点。第一次调用返回零，第二次返回一，依此循环。这个计数器是全局于网关实例的，跨请求累加，因此连续请求会落在连续起点上。

### num 的夹取

`limitInt := min(max(num, 0), len(addrs))`。负数 `num` 被夹到零，`limitInt == 0` 时 `DoMulti` 直接返回 nil，一个 agent 都不打；超过 agent 数的 `num` 被夹到 `len(addrs)`。这个夹取是静默的——调用方传了很大的副本数不会收到错误，只会看到扇出收敛到全部 agent。配错 `s.replica` 时，问题会表现成"写压力比预期大"而不是配置报错。

<figure class="wiki-viz" data-viz="vald-domulti-matrix" data-kind="matrix-grid" data-title="num 与 agent 数量组合下的实际扇出格"></figure>

## 怎么实现的

### 第一步：取地址并处理空池

`addrs := g.client.GetAddrs(sctx)` 拿到网关客户端当前的 agent 地址。若 `len(addrs) == 0`，返回 `errors.ErrGRPCClientConnNotFound("*")`——没有可用 agent 时不能假装成功。这个错误在 `Insert` 里会被包装成 `codes.Internal`，因为"一个 agent 都找不到"属于服务配置问题，不是简单的写失败。

### 第二步：夹取目标数与决定是否轮转

`limitInt := min(max(num, 0), len(addrs))`，`limit := int64(limitInt)`。`limitInt == 0` 直接返回 nil。接着 `offset := 0; if len(addrs) > limitInt { offset = g.NextRotateOffset(len(addrs)) }`：只有当 agent 数严格大于目标数时才轮转，否则起点恒为零——三台 agent 要三份时，全部都要打，轮转没有意义。

### 第三步：借 carrier 并首轮扇出

`c := getDoMultiCarrier(g, limitInt, f)`，`defer putDoMultiCarrier(c)`。`client := g.client.GetClient()` 固定取主客户端——`DoMulti` 用于写，不走读副本客户端。首轮 `client.RangeSliceConcurrent(sctx, addrs, offset, limitInt, limitInt, c.visitFn)`：从 `offset` 起取 `limitInt` 个地址，并发度也是 `limitInt`，即全部目标同时打。回调是 `c.visitFn`，成功数由 `visit` 里的原子加一累计。

### 第四步：判断是否进入补打

`if err != nil || c.cur.Load() < limit` 是补打门槛。扇出层报错要补，成功数不足也要补。这里 `err` 是 `RangeSliceConcurrent` 的返回值，包含客户端连接层面的错误；回调自身的失败不改变 `err`，只让 `cur` 不增长。因此"三个目标有两个回错"会走补打，"扇出直接报连接找不到"也会走补打。

### 第五步：构造已访问集合

`recorded := min(int(c.cur.Load()), len(c.visited))`，然后用 `c.visited[:recorded]` 里非空地址建 `seen map[string]struct{}`。注意它只取成功数对应的前缀——`visited` 是按成功顺序写的，前缀里的地址都是已成功访问过的。失败的地址不在这段前缀里，但它们同样是"已访问过的"，为什么不会被补打？因为首轮扇出的目标集合就是从 `offset` 起的 `limitInt` 个地址，补打时排除的是成功地址，其余地址（包括首轮失败的和首轮没轮到的）都进入 `remaining`，按地址顺序重走一遍。这个设计让失败目标有机会在补打里重试，但用的是 `OrderedRange` 的顺序调用而非并发。

读到这里要分清两个"访问"：`visited` 记的是成功地址，用于避免重复成功；`remaining` 是全部地址减去成功地址，包含首轮失败者。补打并不会因为某地址"首轮尝试过"就跳过它。

### 第六步：补打直到凑够或遍历完

`remaining` 用 `make([]string, 0, len(addrs))` 预分配，按 `addrs` 原顺序 append 未成功地址。`client.OrderedRange(sctx, remaining, callback)` 逐个调用，回调里再判 `if c.cur.Load() < limit` 与 `if _, ok := seen[addr]; !ok`，双重保证不超额、不重复。成功后 `c.cur.Add(1)` 并 `seen[addr] = struct{}{}`。若 `OrderedRange` 自身报错，直接返回该错误。补打不限制轮次——只有这一次顺序遍历，遍历完就结束。

### 第七步：返回什么

补打结束后 `return nil`。即使成功数仍小于 `limit`，`DoMulti` 也不在这里报错——它把"够不够"的判定留给调用方。扇出层的 `err` 在补打分支里被 `err = client.OrderedRange(...)` 覆盖，所以如果首轮有连接错误而补打成功，最终返回 nil。调用方通过回调里累计的 `locs` 与 `errByTarget` 还原真实结果。

### 第八步：调用方如何定型

`Insert` 的回调把成功地址写进 `ins.locs`、失败写进 `ins.errByTarget`。`DoMulti` 返回后，若 `err` 是 `errGRPCClientConnNotFoundStar`（客户端一个连接都找不到）就报 `codes.Internal`；否则用 `JoinMap(ins.errByTarget)` 合并回调记录的失败。若 `len(ins.locs) == 0`（一个 agent 都没写成），即使 `DoMulti` 返回 nil 也报 `Unavailable("stored the vector on no agent")`；成功但少于副本数时调 `warnPartialWrite` 告警，仍返回成功。这套收尾把 `DoMulti` 的"尽力"语义补成了完整的写入语义。

## 一次操作里数据怎么变

一次十 agent、`num = 3`（三副本）、`rrIdx` 当前为 12 的 `Insert`：

1. **取地址**：`GetAddrs` 返回十个地址 `a0…a9`。
2. **夹取**：`limitInt = min(max(3, 0), 10) = 3`，`limit = 3`。
3. **算起点**：`len(addrs) > limitInt`，`NextRotateOffset(10)` 得 `(12+1-1) % 10 = 2`，起点是 `a2`。
4. **首轮**：`RangeSliceConcurrent` 从 `a2` 取三个地址 `a2,a3,a4`，并发执行回调。假设 `a3` 熔断打开没跑，`a2`、`a4` 成功，`cur = 2`，`visited = [a2,a4]`。
5. **触发补打**：`cur (2) < limit (3)`，`seen = {a2,a4}`，`remaining = [a0,a1,a3,a5…a9]`（首轮失败者 `a3` 也在内）。
6. **补打**：`OrderedRange` 按序走到 `a0`，回调里 `cur < 3` 成立，执行成功，`cur = 3`，`seen` 加入 `a0`；后续地址回调在 `cur >= limit` 快路径直接返回，不再打。
7. **返回**：`DoMulti` 返回 nil。`Insert` 看到 `locs` 有三个地址，不告警，正常返回；下一次请求的 `rrIdx` 变成 13，起点移到 `a3`。
8. **carrier 归还**：`putDoMultiCarrier` 把 `visited` 清空到零长、`cur` 归零后放回池子，`g`/`f` 置 nil。下一次请求借出时 `getDoMultiCarrier` 会把 `visited` 重新截到 `limitInt` 长度，并 `cur.Store(0)`，不会把上一轮的三个成功地址带进新请求。

### 三张状态表的分工

把这次请求的三段状态连起来看：`visited` 记首轮成功的地址（用于补打时排除），`cur` 记成功次数（用于凑够即停），调用方的 `locs` 记业务意义上的成功位置（用于最终返回）。三者起点相同但用途不同——`visited` 是网关层的"别再打"，`cur` 是数量闸门，`locs` 是业务结果。若把 `visited` 当成 `locs` 用，就会把"网关成功调用过"误当成"agent 真的存了向量"；`visit` 只在 `c.f` 返回 nil 后才记地址，正是为了守住这条边界。

### 与不轮转的对照

若起点恒为零，上面这次写会从 `a0,a1,a2` 开始；连续一万次写里前三台吃掉三万份写入，后七台几乎零写入。有了轮转，起点在十台上均匀推进，每个地址被选作起点的概率相同，写压力自然摊平。轮转并不保证每份副本落在不同物理节点——那是地址池与调度层的事——只保证"起步位置不总偏向同一端"。

### num 被夹取的两种边界

`num = 0` 时 `limitInt = 0`，`DoMulti` 立即返回 nil，没有 agent 收到写。调用方若没有别的检查，会看到一个空 `locs`，`Insert` 在 `len(ins.locs) == 0` 处报 `Unavailable`。`num = 100` 而 `len(addrs) = 10` 时 `limitInt = 10`，`len(addrs) > limitInt` 不成立，起点为零，`RangeSliceConcurrent` 打全部十台。两种边界都不报错——配置错误只会以行为偏差的形式出现。

## 关键取舍

**够数即收手 vs 广播全员。** 只打 `replica` 个 agent 省下网络与 agent 侧开销，代价是"成功三份"不等于"全部节点一致"，剩余副本的补齐要靠后台 correction 作业。这是写路径的延迟/成本优先选择。

**轮转起点 vs 固定起点。** 轮转把写压力摊到所有 agent，代价是地址池顺序变化时会让"下一次起点"的含义漂移——`rrIdx` 对模数取模，agent 数一变，同一计数值落到不同地址。这是可接受的，因为目的只是分散而非精确寻址。

**并发首轮 + 顺序补打。** 首轮用 `RangeSliceConcurrent` 全并发降低尾延迟，补打用 `OrderedRange` 顺序走、凑够即停，避免补打阶段再放大并发压力。两段用不同的客户端方法，不是同一套扇出的两个参数。

**静默夹取 vs 报错拒绝。** `num` 越界被夹到合法区间而不是报错，让调用方无需处理配置边界；代价是配错副本数时问题隐蔽。源码把显式判断都放在调用方（`len(ins.locs) == 0` 等），不在网关层替它做语义决策。

## 边界与常见误解

- **以为 `DoMulti` 会打到全部 agent，其实只打 `limitInt` 个**：`limitInt` 是 `num` 夹到 `[0, len(addrs)]` 的结果，通常等于副本数而非集群规模。
- **以为起点每次都是零，其实 `NextRotateOffset` 用原子计数器轮转**：只有 `total <= 1` 或 `len(addrs) == limitInt` 时起点才是零。
- **以为补打会重试所有首轮目标，其实 `seen` 里是成功地址**：首轮失败的地址不在 `seen` 中，会被放进 `remaining` 再打一次；成功地址才被排除。
- **以为补打是无限重试，其实只有一次 `OrderedRange` 顺序遍历**：遍历完仍未凑够就结束，欠副本交给调用方与 correction 作业。
- **以为 `DoMulti` 返回 nil 就代表写满了 num 份，其实它不报成功份数**：成功份数由调用方从 `locs` 里数，一个都没成功时 `Insert` 才报 `Unavailable`。
- **以为 `num` 配大会报错，其实被静默夹到 agent 数**：扇出收敛到全部 agent，表现为写放大而非配置错误。
- **以为 `rrIdx` 是每台 agent 独立计数，其实它是网关实例上的一个 `atomic.Uint64`**：所有请求共享同一个计数器。
- **以为 `visited` 记的是访问过的全部地址，其实它按成功顺序只写成功地址**：失败回调直接 return，不占 `visited` 槽位；补打的 `seen` 只排除成功者，失败者会被再打一次。
- **以为 `rrIdx` 需要持久化，其实它只是负载均衡状态**：网关重启后从零开始轮转完全可以接受，不需要精确恢复。

## 源码落点

`pkg/gateway/lb/service/gateway.go` 的 `DoMulti` 负责取地址、夹取、轮转、首轮扇出与补打，`NextRotateOffset` 负责偏移推进，`getDoMultiCarrier`/`putDoMultiCarrier` 负责状态载体池化，`doMultiCarrier` 的 `visit` 方法负责并发记账。`internal/net/grpc/client.go` 的 `RangeSliceConcurrent` 与 `OrderedRange` 提供两种扇出。调用方收尾在 `pkg/gateway/lb/handler/grpc/insert.go` 的 `Insert`，错误合并用 `internal/errors/errors.go` 的 `JoinMap`。

## 参考

- [Vald 官方文档：写入与副本](https://vald.vdaas.org/docs/)
- [Vald GitHub 源码仓库](https://github.com/vdaas/vald)

## 与主核 / AI 的关系

这一页讲的是"一次写要几份、从哪开始、不够怎么办"：用 `limitInt` 把副本需求与集群规模解耦，用轮转偏移把写压力摊平，用一次顺序补打给失败留余地。对主核而言，同构问题是"多副本写入时如何选目标并避免热点"——答案同样是先定份数、再轮转起点、失败补一遍而不是广播全员。对 AI 工程，多模型写入、多存储后端复制、分布式特征回填都面临"写几份算成功"的抉择：把份数当配置、把起点当状态、把补打当一次性兜底，而不是无限重试或全量广播。要记住它的前提——`DoMulti` 不报成功份数、不保证写满、越界静默夹取，语义收尾在调用方；脱离这些前提照搬，"省流量"会以欠副本的形式反噬一致性。

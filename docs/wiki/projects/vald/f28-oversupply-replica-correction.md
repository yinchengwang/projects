---
project: vald
feature: oversupply-replica-correction
title: correctOversupply 裁掉多余副本：按差额删到副本数达标，成功才递减差额
page_type: feature
schema_version: 2
refs:
  - path: pkg/index/job/correction/service/corrector.go
    symbols: [correctOversupply, loadReplicaInfo, deferFailure, errReplicaCorrectionFailed, correctedReplicationCount]
  - path: pkg/index/job/correction/service/options.go
    symbols: [WithIndexReplica, ErrIndexReplicaOne]
  - path: internal/errors/corrector.go
    symbols: [ErrNoAvailableAgentToRemove, ErrIndexReplicaOne]
  - path: internal/net/grpc/client.go
    symbols: [Do, Client]
  - path: internal/net/grpc/context.go
    symbols: [WithGRPCMethod]
  - path: internal/net/grpc/codes/codes.go
    symbols: [NotFound, Canceled]
  - path: apis/grpc/v1/payload/payload.pb.go
    symbols: [Remove_Request, Object_ID]
---

# correctOversupply 裁掉多余副本：按差额删到副本数达标，成功才递减差额

## 先讲个场景

运维把副本数从 3 调到 2，或者一次误操作让同一个向量 ID 在四台 agent 上都有。在线读的 quorum 按 2 算，多余的副本不会让结果错，但会浪费存储、让旧副本在后台继续参与建图。correction 作业扫到这些 id 时，`diff = indexReplica - (len(found)+1)` 为负，就走到 `correctOversupply`——它从发现的全部 agent 里挑出那些确实有这个 id 的，逐个发 `Remove`，每删掉一份就把差额加一，直到副本数达标。

这里有个和直觉相反的细节值得先说清：选题里常说"按时间戳裁掉旧的那几份、保留最新的那份"，但源码并没有比较时间戳。`correctOversupply` 只读取 `found` 的键（哪些 agent 有这个 id），完全不看值（各 agent 上的时间戳）；它按 `GetAddrs` 返回的地址顺序删，谁排在前面就先删谁，删够差额就停。保留哪份、删哪份由地址顺序决定，不是由新旧决定。这一页按源码如实展开：先讲判定与删除循环，再用一张矩阵看清 found/skipped 组合下的处置，最后跟一遍一个多余副本被删掉的完整轨迹。

## 一句话职责

`correctOversupply` 在 `diff<0` 时取 `GetAddrs` 地址表，构造 `Remove_Request{Id}`，按地址顺序只对 `found` 命中或源 agent 自己发 `Do(Remove)`；每成功（含 `NotFound`）都 `diff++` 并 `correctedReplicationCount.Add(1)`，`Canceled` 跳过不计；循环结束仅在 `diff<0 && rerrs!=nil` 时返回 `errReplicaCorrectionFailed`。

## 机制是什么

### 它解决什么

**第一，把"副本过多"做成有界的删除作业。** 和补齐一样，裁剪也用 `diff` 作游标，但它不再计算"目标是谁"的复杂集合：地址表来自 `GetAddrs`，过滤条件只有"这个地址上有这个 id"（`found[daddr]` 存在或 `daddr==selfAddr`）。删到 `diff>=0` 就停，不多删一份——这是"收敛到配置副本数"而不是"清空所有副本"。

**第二，用 `diff++` 把删除进度与指标绑在一起。** 每次 `Remove` 成功（或 agent 报告 `NotFound`，说明这份本来就没了、目标已达成）就 `diff++` 并给 `correctedReplicationCount` 加一。差额从负数往零走，走到零循环自然结束。若中途某个 agent 拒绝删除，错误进 `rerrs`，差额不增——它不阻止继续删其他 agent，但会让最终判定带上失败。

**第三，把"环境限制"与"纠正失败"分开。** 循环结束后只有 `diff<0 && rerrs!=nil` 才返回 `errReplicaCorrectionFailed`：若 `GetAddrs` 为空，一开始就返回 `ErrNoAvailableAgentToRemove`；若地址上有这个 id 的 agent 全都删成功了，`diff` 归零，即使中间有过失败也返回 nil——最终达标覆盖中间失败。这个判定与 `correctShortage` 完全镜像。

### 它不解决什么

- **不按时间戳挑选保留哪份**。这是最容易被误解的一点：源码只把 `found` 当集合（键）用，值里的时间戳从未参与决策。删谁由 `GetAddrs` 的地址顺序决定。
- **不删除索引为空的 agent**。`skipped` 里的 agent（`stored==0 && uncommitted==0`）不在 `found` 里，也不是源，裁剪循环不会碰它。
- **不保证删掉的是"旧副本"**。因为不比时间戳，可能被删的恰好是时间戳最新的那份——这是当前实现的行为，也是它与"保留最新"语义的差距。
- **不等待图更新生效**。`Remove` 把删除放进 agent 的 vqueue，`uncommitted` 增加；真正从图里消失要等下一轮 `CreateIndex`。

### 上下游是谁

- **上游**：`correct.Start` 主循环在 `diff<0` 时调用；`found` 来自 `loadReplicaInfo`，`diff` 是 `indexReplica-(len(found)+1)`。
- **下游**：通过 `Do(WithGRPCMethod(RemoveRPC), daddr, callback)` 打到目标 agent 的 `Remove` RPC；错误码 `NotFound`/`Canceled` 有专门分支。
- **邻居**：`correctShortage` 是镜像操作（补缺），`correctTimestamp` 处理时间戳不一致；三者共享 `found`、`diff`、`deferFailure` 与 `correctedReplicationCount`。

<figure class="wiki-viz" data-viz="vald-over-flow" data-kind="flow-chart" data-title="oversupply 判定与按地址删除的分叉"></figure>

## 数据结构长什么样

### `correctOversupply` 的参数面

签名是 `correctOversupply(ctx, id, selfAddr, debugMsg string, found map[string]*payload.Object_Timestamp, diff int) (err error)`。与 `correctShortage` 参数完全相同——这不是巧合：补与裁是对称操作，都由"当前 agent 流的 id、源地址、其余副本的时间戳映射、差额"四个输入决定。`latestObject *payload.Object_Vector` 在 shortage 里是必用的（要补出去），在 oversupply 里根本没出现在参数表——删除只需要 id，不需要向量内容。这是两者最直观的结构差异。

`found` 在这里退化为纯集合：`for _, daddr := range addrs { _, ok := found[daddr]; if ok || daddr == selfAddr { ... } }` 只用键判断存在性，值 `*payload.Object_Timestamp` 从未解引用。换句话说，`loadReplicaInfo` 辛苦收集的时间戳在裁剪路径上完全不用；它只为 shortage 的向量来源与时间戳纠正服务。读者若带着"按时间戳裁"的预期读这段代码，会找不到任何比较——因为确实没有。

`diff` 是负数游标（例如配置 2 副本、实际 3 份时 `diff=-1`）。它与 shortage 的正数游标共用同一套循环结构，只是移动方向相反：shortage 每补一份 `diff--`（正数趋零），oversupply 每删一份 `diff++`（负数趋零）。`correctedReplicationCount` 在两个方向上都做 `Add(1)`——它统计的是"纠正了的副本份数"，不分补还是删。

### `Remove_Request` 与错误哨兵

请求体是 `&payload.Remove_Request{Id: &payload.Object_ID{Id: id}}`，只有 id，没有向量、没有时间戳、没有 force 标志。agent 侧收到后把删除放进队列，返回成功即代表"接受删除请求"，不代表图已更新——这点与 Insert 一样。

`rerrs error` 用 `errors.Join` 累积每次删除失败，并 `errors.Wrapf(err, "failed to delete object %s from agent(%s)", id, daddr)` 带上 id 与地址，运维能直接定位"哪个 id 在哪台删不掉"。最终 `errors.Join(errReplicaCorrectionFailed, rerrs)` 把哨兵与明细绑一起，上层 `deferFailure` 靠 `errors.Is` 识别并收进截断列表。若 `GetAddrs` 为空，连循环都不进，直接返回 `internal/errors` 包里的 `ErrNoAvailableAgentToRemove`——与 shortage 的 `ErrNoAvailableAgentToInsert` 成对。

### 数据结构之间的对应关系

把这条路径上的四个输入并排看：`id string` 是被纠正的向量主键，在整轮删除里只作为 `Remove_Request.Id.Id` 出现；`selfAddr string` 是当前 correction 作业所在 agent 的地址，用于补上 `found` 里没有的源副本；`found map[string]*payload.Object_Timestamp` 的键是 agent 地址、值是各副本的时间戳；`diff int` 是副本差额。注意 `found` 的值类型 `*payload.Object_Timestamp` 虽然带时间戳，但 oversupply 只取键，值从未参与任何比较——这决定了「删谁」只由 `GetAddrs` 返回的地址顺序决定。

循环里被修改的状态只有三处：`diff`（每删成功或遇 `NotFound` 加一，遇 `Canceled` 与普通失败不动）、`correctedReplicationCount`（原子计数，每确认少一份加一）、`rerrs`（每次 `Do` 返回错误时 `errors.Join` 追加一条带地址的包装错误）。`newSegmentsDeleted` 之类的结构不存在于这条路径——删除是逐个 id 独立作业，不需要批次的映射表。请求体 `Remove_Request` 只带 `Object_ID{Id: id}`，没有时间戳、没有 force 标志，也没有向量内容；这与 shortage 需要 `latestObject *payload.Object_Vector` 作为插入载荷形成对照，也是 oversupply 签名里根本没有 `latestObject` 参数的原因。

<figure class="wiki-viz" data-viz="vald-over-matrix" data-kind="matrix-grid" data-title="found 与 skipped 组合下的处置矩阵"></figure>

## 怎么实现的

### 第一步：取地址表，空则失败

`addrs := c.discoverer.GetAddrs(ctx)`；`len(addrs)==0` 时返回 `errors.ErrNoAvailableAgentToRemove`。日志打出 `configured: indexReplica, stored: len(found)+1, diff, id, debugMsg, found`——注意这里的 `stored` 是"当前已查到的份数"（len(found)+1），不是 agent 的索引存储量，命名容易混淆。这一条日志把"配几、查到几、差几、删哪些"一次说清。

### 第二步：构造 Remove 请求并进入地址循环

`req := &payload.Remove_Request{Id: &payload.Object_ID{Id: id}}` 构造完成后 `for _, daddr := range addrs`。外层先判 `diff < 0`——差额已达标就整个循环空转，不再删；这是"删够就停"的护栏。内层两个条件：`_, ok := found[daddr]`（这个 agent 在副本映射里）或 `daddr == selfAddr`（它是源 agent）。只有满足其一的地址才发删除。源 agent 之所以总是候选，是因为它一定有这个 id（id 就是从它的流里读出来的），但它不在 `found` 里。

### 第三步：Do(Remove) 与回调内错误分类

`Do(WithGRPCMethod(ctx, vald.PackageName+"."+vald.RemoveRPCServiceName+"/"+vald.RemoveRPCName), daddr, callback)` 按地址单选目标。回调里 `c.connCache.Get(conn).Remove(ctx, req, copts...)` 真正发请求。错误分类：`NotFound` → `diff++`、计数加一、`return nil, nil`（这份本来就没了，目标状态已达成，与 deletion job 把 NotFound 当跳过同）；`Canceled` → `return nil, nil`，但**不** `diff++`（取消不算删除成功，差额保留）；非 gRPC 错误记日志后返回；其他状态码原样返回。成功路径同样是 `diff++`、计数加一、`return nil, nil`。

这里 `Canceled` 与 `NotFound` 的区别值得留意：两者都返回 `(nil, nil)` 让 `Do` 认为调用"没出错"，但 `NotFound` 递增差额、`Canceled` 不递增。语义是：NotFound 证明这份副本不存在（超额已减少一份），Canceled 只是这次尝试没做成（超额仍在）。`Do` 的返回值看不出差别，差额游标把两者区分开。

### 第四步：失败累积与继续

`Do` 返回错误时 `rerrs = errors.Join(rerrs, errors.Wrapf(err, "failed to delete object %s from agent(%s)", id, daddr))`，然后继续下一个地址。一个 agent 拒绝删除不阻止删其他 agent——这与 shortage 的 `ierrs` 策略一致。差额只在成功路径递增，所以失败的删除不会让游标误动。

### 第五步：最终判定

`if diff < 0 && rerrs != nil { return errors.Join(errReplicaCorrectionFailed, rerrs) }`；否则返回 nil。三种收尾状态：差额归零（删够了）——返回 nil，即使中途有过失败；差额仍负但没有任何删除错误（地址列表里能删的都删了，仍不够？实际不会发生——能删的都删成功差额必归零；除非 `found` 与实际不符）——返回 nil；差额仍负且有删除错误——返回哨兵 + 明细，上层 `deferFailure` 收进 failures，Job 最终非零退出，下一轮再试。

### 第六步：上层如何汇入 Job 退出码

`Start` 主循环里 `return deferFailure(c.correctOversupply(...))`。`deferFailure` 只对带 `errReplicaCorrectionFailed` 的错误生效：前 100 条进 `failures`，之后累加 `dropped`，返回 nil 让 errgroup 继续处理剩余 id。收尾 `errors.Join(errs...)` 把 failures、dropped、incomplete、未到达 agent 的错误合成一条。`correctedReplicationCount` 通过 `NumberOfCorrectedReplication()` 暴露给 observability 的 `correction.New(corrector)`——运维能看到这一轮删了多少份多余副本。

<figure class="wiki-viz" data-viz="vald-over-trace" data-kind="trace-path" data-title="一个多余副本被删除的完整轨迹"></figure>

## 一次操作里数据怎么变

设 `indexReplica=2`，ID `m` 在 A（源，ts=500）、B（ts=500）、C（ts=480）、D（ts=490）四台 agent 上都有；`found={B:500, C:480, D:490}`，`len(found)+1=4`，`diff=2-4=-2`。`GetAddrs` 返回 `[A,B,C,D]`。

1. **进入裁剪**：`diff=-2<0`，构造 `Remove_Request{Id:"m"}`。
2. **遍历 A**：`daddr==selfAddr`，命中候选。发 `Remove`。A 接受删除，回 nil。`diff++` 得 -1，计数 +1。
3. **遍历 B**：`found[B]` 存在，发 `Remove`。B 回 nil。`diff++` 得 0，计数 +1。
4. **遍历 C、D**：外层 `diff<0` 不成立，循环体空转——尽管 C、D 上还有 m，也不再删。集群此刻只剩 C、D 两份 m，恰好等于配置的 2。
5. **收尾**：`diff=0`，条件 `diff<0` 不成立，返回 nil。注意被删的是 A、B（地址表最前两位），保留的是 C、D——而 C 的时间戳 480 是四份里最旧的，D 是 490。这印证了"不按时间戳裁"：最新时间戳的两份反而被删了。

再看三个变体：

**变体一：A 的 Remove 返回 `NotFound`。** 说明 A 上其实已经没有 m（可能与流读时的快照不一致），`diff++`、计数 +1，效果与成功一样——目标状态"少一份"已达成。

**变体二：B 的 Remove 返回 `Canceled`。** 回调 `return nil, nil`，但 `diff` 不增（仍是 -1）。继续遍历 C：`found[C]` 存在且 `diff<0`，发 `Remove`，C 回 nil，`diff++` 得 0。最终删掉 A、C 两份达标，B 上的 m 还在；差额归零所以返回 nil。B 的残留留给下一轮——下一轮 `loadReplicaInfo` 会重新统计份数，若仍超额再删。

**变体三：B 的 Remove 返回 `Internal`。** 错误进 `rerrs`，`diff` 不增。继续删 C：`diff++` 得 -1；再删 D：`diff++` 得 0。差额归零，`diff<0` 不成立，返回 nil——"最终凑到配置数"覆盖"中间一次失败"，B 上的 m 虽然没删掉，但总量已达标。若 C、D 也失败，`diff` 停在 -1 且 `rerrs` 非空，返回 `errReplicaCorrectionFailed`，上层收进 failures，Job 非零退出。

关键观察：`diff` 是唯一游标，只在确认"少了一份"时递增；`rerrs` 只记录"尝试删但没删掉"的失败。地址顺序决定删谁，时间戳完全不参与——这是理解这一页最重要的两点。

为什么外层 `diff<0` 检查必须放在循环体里、而不是只在进循环前判一次？因为每成功删除一份，`diff` 就往零靠近一步；如果只在开头判断，删除会一路把地址表走完，把本该保留的副本也删掉。把检查放进每次迭代，`diff` 一旦归零，后续地址即使也在 `found` 里也不会再被访问——这就是「收敛到配置副本数」而不是「清空所有多余副本」的实现方式。反过来，若把 `diff` 的递增放到 `Do` 调用之前，那么即使删除失败或取消，游标也会前进，最终会误判达标并留下多余副本；源码把递增写在成功与 `NotFound` 两个分支里，正是为了避免这种假收敛。

另一个容易忽略的顺序是「先判 `len(addrs)==0` 再进循环」：没有可用 agent 时连 `Remove_Request` 都不构造，直接返回 `ErrNoAvailableAgentToRemove`，让上层区分「环境不可用」与「纠正失败」。而 `deferFailure` 的截断（前 100 条进 failures、之后只计 dropped）发生在更外层，单个 id 的 `rerrs` 只影响这一条是否被记为失败，不会让 errgroup 取消其余 id 的处理。

## 关键取舍

**按地址顺序删，不按时间戳挑。** 源码只把 `found` 当集合用，不做任何时间戳比较。好处是判定极简（有这个 id 就删，删够就停），代价是可能删掉最新的那份、留下旧的——当前实现接受这个代价，因为副本数达标比"保留最新"更优先；时间戳一致性由 `correctTimestamp` 负责，两者不耦合。

**`NotFound` 递增差额，`Canceled` 不递增。** 两者都让 `Do` 返回 `(nil, nil)`，但只有"确认这份不存在"才算超额减少。这个区分让取消不会掩盖未纠正的超额。

**失败明细带地址与 id。** `errors.Wrapf` 把"哪个 id 在哪台删不掉"写进错误，上层 failures 列表前 100 条可直接定位问题；超出部分只报 dropped 计数。

**删够就停。** 外层 `diff<0` 护栏保证不多删一份——即使地址表里还有 agent 有这个 id，差额归零后也不碰。这与"收敛到配置副本数"的目标一致，而不是"清空所有多余副本"。

**与 shortage 对称。** 参数表相同、游标方向相反、失败判定镜像（`diff>0 && ierrs!=nil` vs `diff<0 && rerrs!=nil`）。对称结构让补与裁可以共用 `deferFailure`、`correctedReplicationCount` 与整个 errgroup 调度，代码理解成本最低。

## 边界与常见误解

- **误以为按时间戳裁、保留最新那份**。源码从未读取 `found` 的值（时间戳），只用作"哪些 agent 有这个 id"的集合。删谁由 `GetAddrs` 的地址顺序决定——完全可能删掉时间戳最新的两份、留下旧的。时间戳一致性另由 `correctTimestamp` 处理。
- **误以为删掉后立即可查**。Remove 把删除放进 agent 的 vqueue，`uncommitted` 增加；真正从图里消失要等下一轮 `CreateIndex`。裁剪经过一次建索引才真生效。
- **误以为 `Canceled` 和 `NotFound` 一样递减超额**。两者都返回 `(nil, nil)`，但 `NotFound` 做 `diff++`、`Canceled` 不做——取消不算删除成功，差额留到下一轮。
- **误以为会删 `skipped` 的 agent**。`skipped` 里的 agent 索引为空，不在 `found` 里、也不是源，裁剪循环不碰它。它本来就没有这个 id。
- **误以为差额仍负但没有删除错误也会报错**。只有 `diff<0 && rerrs!=nil` 才返回 `errReplicaCorrectionFailed`；没有具体失败就不算纠正失败，避免把"环境与配置不符"误判为作业错误。
- **误以为删除失败会中断整轮**。失败进 `rerrs` 但循环继续删其他地址；上层 `deferFailure` 把哨兵错误收进截断列表、返回 nil，让 errgroup 继续处理剩余 id。
- **边界：`GetAddrs` 为空直接失败**。返回 `ErrNoAvailableAgentToRemove`，与 shortage 的 `ErrNoAvailableAgentToInsert` 成对，也与 creation job 的 fail-fast 一致。
- **边界：`WithIndexReplica(1)` 让整个 job 起不来**。选项把副本数为一视为 critical option 错误 `ErrIndexReplicaOne`——一副本下没有纠偏对象，裁剪路径自然无从触发。
- **边界：源 agent 总在候选里**。它不在 `found` 中，但 `daddr==selfAddr` 让它成为删除候选——id 就是从它的流里读出来的，它一定有这份。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pkg/index/job/correction/service/corrector.go` | `correctOversupply` | 按差额与地址顺序删除多余副本、记账与最终判定 |
| `pkg/index/job/correction/service/corrector.go` | `loadReplicaInfo` | 提供 found（此处只用作集合）与 diff 的计算依据 |
| `pkg/index/job/correction/service/corrector.go` | `deferFailure` / `errReplicaCorrectionFailed` | 把 id 级失败收进截断列表而不取消 errgroup |
| `pkg/index/job/correction/service/options.go` | `WithIndexReplica` | 副本数校验（<=1 报 ErrIndexReplicaOne） |
| `internal/errors/corrector.go` | `ErrNoAvailableAgentToRemove` / `ErrIndexReplicaOne` | 无可用 agent 与一副本配置的错误哨兵 |
| `internal/net/grpc/client.go` | `Do` / `Client` | 按地址单选目标的 gRPC 调用原语 |
| `internal/net/grpc/codes/codes.go` | `NotFound` / `Canceled` | 删除回调里的两类特殊状态码 |
| `apis/grpc/v1/payload/payload.pb.go` | `Remove_Request` / `Object_ID` | 删除请求结构 |

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)
- [Vald 官方文档：Remove](https://vald.vdaas.org/docs/)
- [gRPC Go 错误处理规范](https://grpc.io/docs/guides/error/)
- [Kubernetes Jobs 文档](https://kubernetes.io/docs/concepts/workloads/controllers/job/)

## 与主核 / AI 的关系

**对主核（多模态数据库内核）的借鉴是"对称的补齐与裁剪"。** correctShortage 与 correctOversupply 参数表相同、游标方向相反、失败判定镜像，共用同一套 errgroup 与计数骨架。主核做副本数收敛时也可以把"补"与"裁"设计成对称操作，用同一个差额游标驱动，减少两套逻辑各自演化的风险。

**第二个借鉴是"目标状态优先于数据新旧"。** 当前实现只保证副本数达标，不保证保留最新的那份——因为"有几份"是硬约束，"哪份最新"交给另一个阶段（correctTimestamp）。把一致性拆成正交的维度（数量、时间戳），每个维度一个函数、一个判定，比混在一起处理更容易推理与排障。缺点是裁剪可能暂时留下旧副本，但下一轮时间戳纠偏会补上。

**对 AI 工程的映射**：向量服务的"副本裁剪"可以直接照搬这个骨架：按差额定量、对有该 id 的地址逐个删除、成功或确认不存在才递增差额、失败明细带地址、删够就停。把"删除请求"与"图更新生效"分开（Remove 进队列、CreateIndex 才移出图），让裁剪既有即时计数又不假装立刻生效——这对需要可运维的在线向量服务是关键。

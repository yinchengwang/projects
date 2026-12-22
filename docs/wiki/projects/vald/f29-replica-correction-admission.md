---
project: vald
feature: replica-correction-admission
title: 副本纠偏的准入判定：主副本、found、skipped 与不完整视图
page_type: feature
schema_version: 2
refs:
  - path: pkg/index/job/correction/service/corrector.go
    symbols: [correct, Start, loadReplicaInfo, deferFailure, incomplete, reached, correctTimestamp, correctShortage, correctOversupply]
  - path: pkg/index/job/correction/service/options.go
    symbols: [WithIndexReplica, WithStreamListConcurrency, WithDiscoverer, WithGateway]
  - path: internal/net/grpc/client.go
    symbols: [OrderedRange, OrderedRangeConcurrent, Do]
  - path: apis/grpc/v1/payload/payload.pb.go
    symbols: [Info_Index_Count, Object_TimestampRequest, Object_Timestamp]
---

# 副本纠偏的准入判定：主副本、found、skipped 与不完整视图

## 先讲个场景

运维把副本数设为二，集群却有三台 agent。同一主键在甲、乙上有记录，丙的索引计数还是零。纠偏作业从甲读到主键，从乙的 `GetTimestamp` 得知它也持有一份，到了丙，没有再发对象请求，只把丙记入 `skipped`。此时能不能按“未找到”的口径补副本？不能直接这样算。代码的先决条件是不知道成员是否齐全，就既不补也不裁，先留下清单供下一轮判断。另有更隐蔽的情况：某台 agent 有数据、建议读取却因为断连没进回调，这种“没看到证据”与“没有这个对象”必须分开。

本页只解释 `Start` 与 `loadReplicaInfo` 如何决定一条记录能否进入三种纠偏动作。为了不让读者把这里看成另一套删除算法，下面只描述由谁放行，不重复展开删除与补齐的循环。遇到超额直接删除时应读 [correctOversupply 的差额循环](<f28-oversupply-replica-correction.md>)；这里的 `found` 和 `skipped` 计数不能替代它的删除规则，更不能把它改写成按时间戳淘汰旧副本。

## 一句话职责

准入层把已到达的主副本和它看见的其余成员归纳为可执行证据：用非零计数区分未请求的成员，用带返回码的查询区分不存在与读取失败，再按 `found`、`replicas`、`skipped` 的组合决定是否允许时间戳、补齐或裁剪分支；失败通信不冒充不存在。成员只在某个回调真正运行时，才会进入读取计划的下一阶段。

## 机制是什么

### 主副本在一轮扫描中排在复核之前

`IndexDetail` 给出每个 agent 的 `stored` 与 `uncommitted` 计数，作业按两者之和降序排列。这一顺序决定哪个 provider 的流先被发现，而不是并发读取所有副本再统一合并。尚未进入内存队列的新数据不会先出现在 `StreamListObject` 的结果里；因此某个排在后面的 agent 反而是确认原始版本是否存在的关键。

每处理一条流，`replicas` 由当前地址之后尚未被访问的列表决定，不再回头查前面已经处理的对象。这里用的是执行进度，不是一致性快照。一条主键在第一个到达的回调中很快就可能提交给工作池，因此单靠后面的访问顺序不能证明整个集群的稳定状态。

### 一次成员查询有三种不同的空证据

对剩余成员调用 `OrderedRangeConcurrent`。若 `counts` 明确给出了零索引的 agent，加入 `skipped` 后返回，不发查询。其余成员发 `GetTimestamp`：成功返回对象则进入 `found`；`NotFound`、空响应、响应时间戳晚于启动时刻都返回正常，但不进入 `found`。取消也返回正常；它尤其不能解释为已经确认没有该副本。因此，在更正计划里，“不在 found 中”只是保守的候选描述，不是最终实存集合。

异常返回值又会与“未进入回调”区分。连接池不存在、连接查找失败或熔断打开可能由下层吞掉，`errs` 在并发前对每个候选预埋 `ErrGRPCClientConnNotFound`，回调真正运行后先删除自己那一项。重试回调若成功，也不会继续保留首次失败。最终按固定地址遍历 `errs`，只要还有一项就返回错误，调用者跳过整个主键。

### 可见证据与全量判断是两件事

`found` 有内容，而且没有 `skipped`，或者 `skipped` 数严格介于零和剩余成员数之间时，才能尝试纠正最早发现的时间戳及数量。后一个组合意味着有一些跳过成员、却仍有能够返回对象的成员；前者则需要剩余地址集合本身非空。两个计数都为零、全体跳过、或者只有一份返回视图时，条件各有不同，不应用一句“found 非空即可纠偏”代替。

即使时间戳准入成功，也不能把数量分支遗漏。三种动作的顺序由主流程决定：先读取较新的对象并处理时间戳，再计算 `diff = indexReplica - (len(found) + 1)`，正数走补齐、负数走裁剪。数量差额来自这次收集到的视图。判断条目有无多余副本不是通过逐个比较 `found` 的值来选谁最新；那是另一条独立路径。

<figure class="wiki-viz" data-viz="vald-correction-admission-flow" data-kind="flow-chart" data-title="副本纠偏的准入分叉：先保留读取失败，再区分跳过与未找到"></figure>

## 数据结构长什么样

一次 `loadReplicaInfo` 接收 `originAddr, id, replicas, counts, ts, start`，返回 `found, skipped, latest, latestAgent, err`。`found` 是地址到 `*payload.Object_Timestamp` 的映射，键承载“谁返回了对象”，值保留时间戳，供后面挑选较新来源及个数统计。对象的标识与其时间来自 `GetTimestamp`，而不是把每个成员的整个向量都装进来。`found` 初始的容量取自 `c.indexReplica-1`，仅作容量提示，会增加，不能用来决定是否修剪。`skipped` 清楚保留了那些有明细却没有索取对象的地址，读取逻辑就知道自己丢失了一部分检索范围。`latest` 初始为零，`latestAgent` 初始为源地址，只有 `latest > ts` 时才改成新来源；时间相同不强行换主。

`replicas` 是地址切片，是安排查询和统计 `skipped` 长度的分母，不是只装还没有主键的地址。`skipped` 用切片保存零计数地址，主要价值是区分“全部成员都跳过”和“部分成员跳过”。`counts` 是 `map[string]*payload.Info_Index_Count`，对具体主键不可知，只证明这个 agent 此刻是否有存储与未提交索引；它不能代替 `GetTimestamp` 回答对象是否存在。`errs` 是辅助地址到错误的映射，回调成功先删掉预埋失败；因此地址一直缺席于 `found` 不代表可以把它当成正常跳过。

以外层数据为例：剩余成员为 `[B, C, D]`，计数分别为有数据、空、有数据；B 返回时间戳 300、C 零计数、D 返回 `NotFound`，源 A 的时间戳为 100。结果是 `found={B:300}`，`skipped=[C]`，`latest=300`，`latestAgent=B`，没有通信错误。`len(found)+1=2`、`len(skipped)=1` 且 `len(replicas)=3`，时间戳准入成立。D 不是被证实的缺失，只是没有返回对象；下一次再查才可能得到不同的集合。这个例子说明返回映射只表示这一段时间里读到了哪些记录，不是结束后仍然可信的全集群资产表。

另一个容易混淆的点：外层还会使用 `checkedList`，它是在 pogreb 中记下已经处理的 ID；它与这里只记录零计数地址的 `skipped` 不是同一个概念。前者防止重复处理，后者只影响这一次主键的读取计划。`map[string]struct{}` 形式的 `reached` 又只记哪些成员回调运行过，用于遍历结束后的补错；它既不替代 `found` 中的对象和时间戳，也不决定是否允许裁剪。这三个结构虽都以字符串地址或主键为键，服务的却是三个不同阶段，排查时不可拿其中一份去证明另一份。

## 怎么实现的

### 从明细计数到待查成员

`Start` 先取 `IndexDetail`，把地址按 `GetStored` 与对应明细之和从大排到小；日志再打印计数、索引与保存状态。每进入一个回调就登记 `reached`，按当前地址找到切片位置；只留下尚未访问的成员，避免因某个地址被下层跳过而错误定位下一台。若当前 agent 的已提交与未提交总量都为零，则跳过它的对象流，但前面的集合进度并不因此变形。

### 读取候选时同时建立计划

`loadReplicaInfo` 要求 `ts < start.UnixNano()` 才允许外层召回工作池。简化地说，如果整条流的结果比作业开始还新，它就不参与这一轮；这保护的是有界处理的窗口，但并不意味着流期间不会出现晚到的新版本。并发回调中的 `found`、`skipped`、预埋的 `errs` 均需加锁；读取 `counts` 只读，不加锁。一个常规成功回调先解除了本地址的失败状态，再判断是否跳过，然后用 `GetTimestamp` 读数据。

时间戳更新只在 `latest < ots.GetTimestamp()` 时进入，并且还要大于主副本时间才换 `latestAgent`。这里写的是严格大于，不把同时间戳另一个 agent 认定为新所有者。最终错误按地址切片顺序拼接，不让 map 遍历影响错误内容的次序。

### 可纠时间戳，不代表可以执行搬运

主流程的 `latestObject` 起初是流的当前对象；若当前版本落后，且 `latestAgent != addr`，就调用 `getLatestObject`，以同 ID 读取指定来源。对象有效且返回时间戳不小于 `latest` 才替换当前处理对象。覆盖映射 `targets` 通常就是 `found`，只在对象已提升时，再浅拷贝映射并把原始 `addr` 与它原来的 `ts` 加到目标里。所以较慢的主副本也能出现在目标集合里。

源码在这一步调用的是 `correctTimestamp`，它发送 `Update_TimestampRequest{Id, Timestamp}`，经 `UpdateTimestamp` 服务方法改变时间戳，并不是把两块浮点数组熔成一个对象再 Insert。旧概括中的“最新向量整体覆盖”不符合本轮实现。随后数量差额仍由原来的 `found` 计算，不把额外添加的源地址混入 `found` 的长度。详情见 [温度戳纠偏的方向与搬运边界](<f30-freshness-timestamp-correction.md>)。

### 不完整判断在动作之前

清除重组证据的最直接方法是 `incomplete.Add(1)` 后返回 nil。调用者只放弃这个 ID 的纠偏，并不终止其他 ID 的工作池。即使读到了部分 `found`，只要某地址最终留下读取错误，仍不发出补齐或裁剪。这条边界远强于“看起来多一号就删”的启发式规则。

<figure class="wiki-viz" data-viz="vald-correction-admission-matrix" data-kind="matrix-grid" data-title="准入矩阵：主副本、skipped、found 与读取错误的组合"></figure>

### 结果记录与退出条件是两层

读流结束时先通过 `eg.Wait()` 收束工作池，再让 `OrderedRange` 继续下一台。超额删除和补齐返回的 `errReplicaCorrectionFailed` 由 `deferFailure` 截留至多 `maxReportedFailures` 条，防止一条 agent 的拒绝阻断后面全部记录。`incomplete` 是单独的原子计数，最终追加到作业错误并返回非零。遍历结束后还对未进入 `reached` 的明细地址补连接错误；未入明细但属于发现集的连接缺口不会单靠这份逐项补录自动消失。

### 何时拒绝与可重试的边界

`NotFound`、空对象不进入 `found`，会造成数量估算保守；太新的对象也不进入 `found`，同样不等于被旧副本已经安全淘汰。一个异常读取则更严重，整个 ID 要等后续作业重新评估。至于已经从 `found` 中消失、但仍在源集合中的地址，它是否存在并未被独立证实；`correctShortage` 对这类目标走 `Insert`，遇 `AlreadyExists` 还会读取对象，按需转 `Update`，并非第二次盲目写入就产生两份。需要具体情况时，应读 [补齐路径的对象分支](<f27-shortage-replica-correction.md>)，不要把“不在 found”写成“必然为空”。

<figure class="wiki-viz" data-viz="vald-correction-admission-trace" data-kind="trace-path" data-title="一次拒绝补写的轨迹：预埋连接错误如何保留到工作池"></figure>

## 一次操作里数据怎么变

设一次作业开始于 100，副本数二，扫描甲上的 `k`（ts=60），剩余乙、丙、丁。明细显示丙的计数为零；乙返回 80，丁的调用未运行。计划开始时不是 `found={乙}` 就补丁，而是先完成成员收集，并保留丁的错误占位。随后把乙与丙的结果分别写入集合。

1. 读取甲：主副本进入工作池，基于它身后的剩余名单查询，不将其作为 `found` 的成员。
2. 探乙：成功清除预埋状态，响应进入 `found`，`latest` 从零升到 80，`latestAgent` 从甲换成乙。
3. 探丙：明细里已提交与未提交都为零，记入 `skipped`，没有发对象查询，`found` 不变。
4. 探丁：连接问题使回调未运行，预埋失败仍在。即使 `found` 有一项，计划也不满足完整证据要求。
5. 提交前汇总：返回错误，`Start` 增加 `incomplete`，不调用补齐、裁剪或时间戳操作，也不把本条写入正常完成计数。
6. 其他 ID：在工作池里继续；全部返回后，外层在结果里附上跳过的数量，不把读取中断仅写日志后声明成功。

若把丁的异常改成有回调的 `NotFound`，则不再有读取错误，`found` 有一项、`skipped` 有一项，可以准入。此时源甲时间为 60、乙为 80，计划包含乙和落后的甲；目标数组中的甲不是多余的 `found` 成员，也不能通过增大该映射的计数来影响差额。数量差额为二减二等于零；在时间戳也不是更新来源时，我得到的是不做改写的判断，并不是无条件发出写请求。若乙和丁都正常返回对象，丙全部跳过，那么 `found` 长度为二、主副本再加一份，差额为负，可进入裁剪路径；可见性改善只改变准入，不改变裁剪算法。进程在下一轮扫描时可以重新获得这些读取结果，因此本页任何例子只表示一次观察。

## 关键取舍

**保守漏修优先于错误地写副本。** 失败的响应不与不存在混淆，牺牲修正速度，换取不会把读取问题当作可随手覆盖的依据。`skipped` 的精确计数还展示了零存储 agent 可以被识别，却没有被冒充为一次成功的成员检查。

**并发查询换吞吐，逐地址记账换可解释性。** 只要收到一条 ID 就可能进入工作池，成员读取允许并行；多个并发回调由小临界区录入和最新值比较。并不是所有读取结束才去逐台串行进行。

**修正范围与进程退出分离。** `incomplete` 让整份作业知道有未核对完的 ID，同时局部返回使后续主键还能处理。仅局部跳过而不最终给错误会让运维误以为全库闭合，这与把第一条错误直接拿去终止工作池一样都偏离设计。

## 边界与常见误解

- **`skipped` 不是 NotFound。** 它由明细的零 `stored` 与零 `uncommitted` 引起，尚未查主键。查询中对象缺失、空响应、太新或取消，通常只是没装入 `found`。
- **`found` 不是存在性保证表。** 当前是保守收集结果，不能把未入表成员等同为空；对缺失候选的补齐会处理 `AlreadyExists` 与较新对象。
- **这里的 skipped 不是检查名单。** `checkedList` 记已经处理的 ID；`skipped` 记跳过查询的地址，两者既不共享结构，也不共享生命周期。
- **准入条件不是“found 非空”。** 要额外考虑剩余集合长度和 skipped 数。数组同时为空时，求解的是这一扫描进度下的单份不足，并不证明整个集群只有这一个副本。
- **碰到 `Found` 也未必发生写。** 条件准入只控制时间戳分支；数量分支根据差额决定，差额为零且版本不落后时可能什么都不改。
- **所有成员都可见也不等于固定快照。** `IndexDetail`、计数和流各有读取时刻，更新或删除可引起变化；本段代码没有锁死全集群，不能据此声称清理后立即满足谷歌一致读取。
- **该页的裁剪归 f28。** `correctOversupply` 看地址和差额，不按 `found` 的时间戳挑旧记录；数量达标也不能替代独立的版本对齐。

## 源码落点

| 位置 | 符号与作用 |
|---|---|
| `pkg/index/job/correction/service/corrector.go` 157–257、355–411 | `Start` 排序与进度；`found`、`skipped` 的调用点、`incomplete` 的汇总 |
| 同文件 436–546 | `loadReplicaInfo` 预埋错误、零计数跳过、成功装表和最终错误 |
| 同文件 549–637 | `getLatestObject`、`correctTimestamp` 的召回条件及实际请求 |
| 同文件 640–802 | 两个镜像函数：正差额补写、负差额删除的最终规则 |
| `pkg/index/job/correction/service/options.go` | `WithIndexReplica`、`WithStreamListConcurrency` 等装配 |
| `internal/net/grpc/client.go` | `OrderedRangeConcurrent` 与枚举回调；核对下层可能吞掉回调错误 |

## 参考

- 同项目的[拷贝纠正总流程](<f26-correction-index-job.md>)：先理解 agent 排序、持久化检查名单、流式接收。
- 同项目的[超额裁剪](<f28-oversupply-replica-correction.md>)与[补齐不足](<f27-shortage-replica-correction.md>)：差额相同时为什么并不能靠同一个动作解决。
- [Vald 源码仓库](https://github.com/vdaas/vald)：以仓库内 `corrector.go` 和其选项为准。
- [gRPC 状态码指引](https://grpc.io/docs/guides/status-codes/)：NotFound、Canceled 与一般失败在代码里为何需要区别处理。

## 与主核 / AI 的关系

这里的要点是把“没有对象”“暂不查询”“查询失败”这三种信息缺口分别标识。数据库的副本修复和 AI 检索索引的后台维护都可沿用：先确定哪些证据足以修改结构，再判断版本和数量。如果一次遍历既想合并同一键的重复数据，又忽略读取失败，就可能在最不适合删除时改写资料。将准入、版本对齐和数量收敛分开，可以让主核解释一次修补究竟依据哪类证据，避免用有效率高的策略自动猜出缺失。

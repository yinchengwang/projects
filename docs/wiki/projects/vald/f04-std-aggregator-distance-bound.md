---
project: vald
feature: std-aggregator-distance-bound
title: 标准聚合器与距离上界剪枝：有序数组加原子上界的无锁快筛
page_type: feature
schema_version: 2
refs:
  - path: pkg/gateway/lb/handler/grpc/aggregation.go
    symbols: [valdStdAggr, DistPayload, rankable, cmpDist, newStd, preallocLen, maxAggrPrealloc, dedupSortByID]
  - path: pkg/gateway/lb/handler/grpc/search.go
    symbols: [selectAggregator]
---

# 标准聚合器与距离上界剪枝：有序数组加原子上界的无锁快筛

## 先讲个场景

一次 `Search` 广播出去，12 个 agent 各自回了 6 条候选，聚合器要在 72 条里挑出全局最近的 10 条。最朴素的做法是把 72 条全塞进一个切片，收尾时整体排序再截断——这是 `valdSliceAggr` 走的路。但搜索是高并发热路径：同一个 lb 网关可能同时处理几百个请求，每个请求都在做"排序 + 去重"，CPU 和分配压力都不小。

`valdStdAggr` 走了另一条路：它维护一个**始终按距离升序**的结果切片，新回包来一条就二分找位置插一条，切片永远只保留前 `num` 条。更关键的是它还维护一个**距离上界** `maxDist`——当前第 10 名候选的距离。一个 agent 的回包是按距离升序的，所以只要看它的第一条：如果第一条的距离已经不小于当前上界，说明这 6 条里有任何一条能挤进 Top-10——整包可以直接丢掉，连锁都不用进。只有第一条优于上界的回包，才值得进锁逐条处理。

这一页要讲清楚三个细节：距离上界为什么存成 `atomic.Uint64` 里的 `Float64bits` 而不是 `float64`；二分插入时切片元素怎么搬移、尾部怎么截断；以及为什么"整包跳过"这个判断必须在加锁之前做。这三处合起来，才是"无锁快筛"这个说法的全部含义——不是完全没有锁，而是绝大多数候选在锁外就被筛掉了。

## 一句话职责

`valdStdAggr` 用 `result` 有序切片维持全局 Top-k、用 `seen` 映射按 ID 去重、用 `maxDist`（`atomic.Uint64` 存的 `Float64bits`）记录当前最差候选的距离上界；`Send` 先在锁外用回包第一条与上界比较，整包不可能进榜就跳过，可能进榜才进锁逐条去重、二分插入并收紧上界，`Result` 置 `closed`、归还 `seen`、截断切片后返回。

## 机制是什么

### 它解决什么

**第一，把"排序"摊到每次插入里。** 结果切片始终保持升序，新候选通过二分找到插入点，把后面的元素整体右移一格再写入。这样收尾时不需要再排一次序——`Result` 只在 `num != 0` 时把切片截到 `num` 条。相比"先攒后排序"的 `valdSliceAggr`，它把排序成本分散到每次 `Send`，代价是插入时的元素搬移。

**第二，用上界把大多数回包挡在锁外。** `maxDist` 是当前第 `num` 名的距离，任何距离不小于它的候选都进不了 Top-k。agent 的局部回包按距离升序，第一条就是最优点；若第一条都不优于上界，后面只会更差，整包跳过。这个判断在加锁之前完成，所以高 QPS 下真正需要进锁的只有少数回包——锁竞争被压到很小的临界区。

**第三，去重与结果合并在同一处完成。** `seen` 映射记录已入选的 ID，重复 ID 保留先到的那条。这既省结果槽位，也避免同一条向量在最终列表里出现两次——三副本集群里，同一个 ID 从多个 agent 回来是常态。

<figure class="wiki-viz" data-viz="vald-stdaggr-layout" data-kind="struct-layout" data-title="valdStdAggr 的字段布局与 maxDist 的 Float64bits 原子位表示"></figure>

### 它不解决什么

- **不重新排序 agent 的回包。** 它假设回包已按距离升序——这是 agent 侧索引保证的。若上游给的是乱序回包，循环里的 `break`（遇到第一条不小于上界的候选就停）会提前截断后续可能更优的候选。
- **不做数值稳定性兜底。** 距离先转成 `float64` 再比较，`float32` 到 `float64` 是精确转换，所以与原值同序；`NaN` 由 `rankable` 挡掉——它没有次序，混进有序数组会破坏二分不变量。
- **不限制 `num` 的大小。** `num` 完全由客户端给，聚合器用 `maxAggrPrealloc`（4096）钳住预分配容量，但切片仍会按 `append` 增长——钳位只是容量提示，不是条数上限。
- **不在 `num == 0` 时做上界剪枝。** `num == 0` 表示"不限制条数"，此时没有"第 num 名"可作上界，`maxDist` 停在初始的 `math.MaxFloat64`，`Send` 虽仍读它但永远不会因它跳过候选，`Result` 也不截断。

### 上下游是谁

- **上游**：`selectAggregator` 把 `Unknown`、`ConcurrentQueue` 以及未知枚举值都映射到 `newStd`——`ConcurrentQueue` 是历史名字，现在底层是有序切片而不是队列。`forwardSearchConfig` 把 `num` 换成 `fnum` 转发给 agent，所以每个 agent 回的是局部 Top-fnum。
- **下游**：`aggregationSearch` 的回调把 `Search_Response` 送进 `Send`，收尾时取 `Result` 交给 `finalizeAggregationResponse`。回退判定用到的 `hasResults` / `uniqueCount` 也是这个结构的方法。
- **邻居**：`valdPairingHeapAggr` 用配对堆维护同样的 Top-k 语义；`valdSliceAggr` / `valdPoolSliceAggr` 把去重与排序推迟到 `Result`。`dedupSortByID` 是切片聚合器在收尾时调用的Stable 去重排序函数，`valdStdAggr` 不调用它——它在 `Send` 时就用 `seen` 去重了。

## 数据结构长什么样

### 七个字段各司其职

`valdStdAggr` 有七个字段：`result` 是 `*payload.Object_Distance` 的有序切片，`seen` 是 `map[string]struct{}` 去重表，`maxDist` 是上界，`num` 是客户端要的 Top-k，`fnum` 是转发给每个 agent 的 Top-k，`mu` 是保护 `result` 与 `seen` 的互斥锁，`closed` 是原子布尔，标记 `Result` 已被调用。

关键在"锁外读什么、锁内读什么"：`maxDist` 与 `closed` 是原子的，可以在锁外读；`result` 与 `seen` 不是，必须在锁内访问。这个划分决定了 `Send` 的两段结构——先用原子的 `maxDist` 在锁外做快筛，进锁后再碰 `result` 与 `seen`。

| 字段 | 类型 | 谁写它 | 是否原子 |
|---|---|---|---|
| `result` | `[]*payload.Object_Distance` | `Send` 插入、`Result` 清空 | 否，需 `mu` |
| `seen` | `map[string]struct{}` | `Send` 写入、`Result` 归还池 | 否，需 `mu` |
| `maxDist` | `atomic.Uint64` | `newStd` 初始化、`Send` 收紧 | 是，可锁外读 |
| `num` / `fnum` | `int` | 构造时写一次 | 不可变 |
| `mu` | `sync.Mutex` | — | — |
| `closed` | `atomic.Bool` | `Result` 置真 | 是 |

这四个字段的布局不是随意堆在一起，而是围绕"锁外能读什么"这一条线划定的。`maxDist` 与 `closed` 放在能被原子访问的位置，让 `Send` 的第一段判断完全不碰锁；`result` 与 `seen` 只有一把 `mu` 保护，因为它们总是一起改——插入候选的同时要写去重映射，两者必须在同一个临界区里保持一致，否则会出现"候选进了结果但 ID 没进 seen"的窗口，同一个 ID 就会被重复插入。`num` 与 `fnum` 构造后不再改，可以无锁读，它们分别约束结果上限与回包截断长度。

### closed：结果已经交出去的标记

`Result` 的第一行是 `closed.Store(true)`，这不只是"我要返回了"的通知，更是防止并发 `Send` 污染已归还资源的栅栏。`seen` 映射在 `Result` 里被 `putAggrSeen` 清干净并放回 `aggrSeenPool`，若此后还有 `Send` 进来写这个映射，就会把数据写进另一个请求正在使用的池对象——这是跨请求污染，比丢结果更严重。因此 `Send` 进锁前与进锁后各查一次 `closed`：第一次避开大多数已完成请求，第二次堵住"第一次检查后 Result 抢先执行"的窗口。

### result 切片的不变量

`result` 全程满足三个不变式：按距离升序、长度不超过 `num`（`num != 0` 时）、每个 ID 至多一条。这三件事分别在二分插入、尾部截断、`seen` 去重处维护。它们互相依赖——二分依赖有序，尾部截断依赖长度已达 `num`，`uniqueCount` 依赖无重复。破坏任何一个，后续操作都会建立在错误前提上：乱序会让二分找错插入点，超长会让 `maxDist` 与末位距离脱节，重复 ID 会让最终列表里同一个向量出现两次。理解这三个不变量，就理解了 `Send` 里每一步的目的。

### maxDist：距离以 Float64bits 存在原子整数里

`atomic.Uint64` 没有 `Float64` 版本，所以代码把距离用 `math.Float64bits` 转成 `uint64` 存进去，读出来时再用 `math.Float64frombits` 转回 `float64`。这不是编码技巧而是必需：原子操作只认整数类型，而距离是浮点数。`newStd` 把它初始化成 `math.Float64bits(math.MaxFloat64)`——上界一开始是最大浮点数，任何有限距离都优于它。`Send` 在插入后若发现新的末位距离更小，才把 `fmax` 更新并 `Store` 回原子变量；整个过程里 `maxDist` 单调不增。

### DistPayload 与距离包装

`DistPayload` 把 `Object_Distance` 的原始指针与 `float64` 化的距离绑在一起，`cmpDist` 用 `cmp.Compare` 做升序比较。`valdStdAggr` 本身不存 `DistPayload`——它的 `result` 直接存指针，比较时现场调 `GetDistance()` 转 `float64`；`DistPayload` 主要给切片聚合器与配对堆用。但四者共用同一套距离语义：`float32 → float64` 精确、升序比较、`NaN` 由 `rankable` 统一挡掉。

### readyState：closed 的双重检查

`Send` 在进锁前检查一次 `closed.Load() || ctx.Err() != nil`，进锁后再检查一次 `closed.Load()`。为什么要查两次？`Result` 可能在第一次检查之后、进锁之前把 `closed` 置真并把 `seen` 归还池——若不二次检查，`Send` 会从一个已归还的 map 里读，造成数据竞争甚至污染别的请求。两次检查分别覆盖"进锁前快速放弃"与"进锁后确认状态没变"两个窗口。

## 怎么实现的

### 第一步：newStd 定容量与上界

`newStd(num, fnum, replica)` 先算容量提示 `rhint = preallocLen(num * replica)`，若 `num > 0` 改成 `preallocLen(num + 1)`。`preallocLen(n) = max(min(n, maxAggrPrealloc), 0)`，`maxAggrPrealloc = 1 << 12 = 4096`。这就是说，结果切片预分配到 `num + 1` 条，但最多 4096 条容量——`num` 完全由客户端给，钳住容量才能防住"一个请求骗出吉字节分配"。然后 `maxDist.Store(math.Float64bits(math.MaxFloat64))`，上界初始化完成。

### 第二步：Send 的三道锁前剪枝

`Send` 进来先看 `closed` 与 `ctx.Err()`，任一命中直接返回。然后取 `data.GetResults()`，若 `fnum > 0` 且回包超过 `fnum` 条，只取前 `fnum` 条——这与 `forwardSearchConfig` 转发的 `fnum` 对齐，再多也没意义。若结果是空切片，返回。第三道剪枝是 `rankable(result[0]) && float64(result[0].GetDistance()) >= math.Float64frombits(v.maxDist.Load())`：回包第一条已经不优于上界，整包跳过。这三道都在锁外，是"无锁快筛"的主体。

### 第三步：进锁后重建上界快照

过了快筛才 `v.mu.Lock()`，进锁后再次检查 `closed`。若 `seen` 为 nil，从 `aggrSeenPool.Get()` 取一个映射。然后 `fmax := math.Float64frombits(v.maxDist.Load())`，把原子上界读进局部变量 `fmax`，`dirtyMax := false`。后续比较都用这个局部值，只有循环发现上界可收紧时才在末尾一次性 `Store` 回去——避免每条候选都做一次原子写。

### 第四步：逐条遍历与两种跳过

循环里有两道跳过。`if !rankable(dist) { continue }` 挡掉 `nil` 与 `NaN`，这些候选不参与排序也不进 `seen`。`distance := float64(dist.GetDistance())` 之后，`if distance >= fmax { break }`——注意是 `break` 不是 `continue`：回包按距离升序，既然当前这条已经不优于上界，后面的只会更差，整段剩下的都可以不看。这里依赖回包有序，是整段逻辑的前提。

### 第五步：按 ID 去重

`id := dist.GetId()`，若 `seen[id]` 已存在就 `continue`。否则 `seen[id] = struct{}{}`。先到的那条保留，后到的相同 ID 被丢掉——这与三副本场景下"同一向量多个 agent 都回"的现实吻合。去重发生在插入之前，因此 `result` 里每个 ID 最多出现一次，`uniqueCount()` 直接返回 `len(result)` 即可。

### 第六步：二分找插入点

`rl := len(v.result)`。若切片为空或新距离不小于末位距离（`distance >= float64(v.result[rl-1].GetDistance())`），插入点 `i = rl`，直接追加到尾部。否则用 `slices.BinarySearchFunc` 在切片里二分：比较器在 `elem.distance <= target` 时返回 -1，否则返回 1——找到第一个大于新距离的位置。`valdStdAggr` 自己不存 `DistPayload`，比较器直接对 `elem.GetDistance()` 转 `float64` 后比较。

<figure class="wiki-viz" data-viz="vald-stdaggr-segments" data-kind="array-segments" data-title="结果数组二分插入时的元素搬移分段：插入点后移一位、尾部被截断"></figure>

### 第七步：未满时的右移插入

若 `num == 0` 或切片还没攒满 `num` 条，走追加分支：`v.result = append(v.result, nil)` 扩一格，若 `i < rl` 则用 `copy(v.result[i+1:], v.result[i:rl])` 把插入点之后的元素整体右移一位，最后 `v.result[i] = dist` 写入新候选，`rl++`。`copy` 处理重叠区间是安全的——Go 的 `copy` 语义保证源被目的覆盖前先读，因此原地右移不会破坏数据。若这次插入让切片刚好攒满 `num`，再检查末位距离是否小于 `fmax`，是则记下新的上界。

### 第八步：已满时的尾部截断

若 `num != 0` 且 `rl >= num`，说明榜已满。只有当插入点 `i < num`（新候选确实比榜内某条更优，能挤进去）时才动作：`copy(v.result[i+1:v.num], v.result[i:v.num-1])` 把第 i 位到第 num-1 位右移一格，覆盖掉原第 num-1 位——尾部的 `.` 元素被截断。`v.result[i] = dist` 写入新候选。结果切片长度保持 `num` 不变。若 `i >= num`，新候选比榜内所有条都差，什么都不做，`continue`。插入后同样检查新的末位距离是否小于 `fmax`。

### 第九步：收紧上界与 Result 收尾

循环结束后若 `dirtyMax` 为真，`v.maxDist.Store(math.Float64bits(fmax))` 把收紧后的上界写回。注意 `fmax` 只在"末位距离变小"时才更新——因为插入位置可能靠前，新末位仍是原来的那条更差候选，此时上界不变。收尾 `Result` 先 `closed.Store(true)`，再进锁 `putAggrSeen(v.seen)` 归还映射、`v.seen = nil`、`res := v.result`、`v.result = nil`，解锁后若 `num != 0` 且 `len(res) > num` 截断到 `num`，返回 `Search_Response{Results: res}`。切片置 nil 是为了让底层数组在请求结束后可回收——聚合器对象本身可能来自池，但结果要交给调用方，不能一起归还。

### 第十步：hasResults 与 uniqueCount

`hasResults` 进锁看 `len(v.result) > 0`；`uniqueCount` 进锁返回 `len(v.result)`。标准聚合器在 `Send` 时就维护 `seen`，`result` 里没有重复 ID，所以 `len(result)` 天然是去重后的数量——这与切片聚合器要在 `uniqueCount` 里现场建 `seen` 数一遍形成对比。回退判定读这两个方法，因此标准聚合器的回退判定几乎零额外成本。

## 一次操作里数据怎么变

`num=3`、`fnum=3`、当前上界已经收到 0.42（3 条结果距离分别是 0.10 / 0.25 / 0.42）。新的 agent 回包是 `[0.05, 0.30, 0.90]`：

1. **锁前快筛**：`result[0]=0.05`，`0.05 < 0.42`，通过。若回包第一条是 0.50，整包会在这一步被跳过，后面三步都不发生。
2. **进锁**：`fmax = 0.42`，`dirtyMax = false`，`seen` 里已有前三条的 ID。
3. **第一条 0.05**：`0.05 < fmax`，ID 未见过，二分得插入点 `i=0`（最优）。榜已满（`rl=3 >= num`），`copy(result[1:3], result[0:2])` 把 0.10 / 0.25 右移一位，`result[0] = 0.05`。末位变成 0.25，`0.25 < 0.42`，`fmax = 0.25`，`dirtyMax = true`。
4. **第二条 0.30**：`0.30 >= fmax(0.25)`，`break`——后面那条 0.90 也不看。
5. **上界回写**：`maxDist.Store(Float64bits(0.25))`，上界从 0.42 收紧到 0.25。
6. **下个回包**：若第一条是 0.30，因 `0.30 >= 0.25` 被整包跳过——连锁都不进。

三步之后结果数组变成 `[0.05, 0.10, 0.25]`，上界 0.25。一次 `Send` 只改了插入点附近的元素，上界只在确有帮助时回写。这就是"大多数应答只做一次比较"的具体含义——上界以下的新回包，第一次比较就决定了它的命运。

### 一个整包被拒的对照

再走一遍反例：假设当前榜仍是 `[0.05, 0.10, 0.25]`、上界 0.25，新回包是 `[0.30, 0.35, 0.90]`。锁前快筛看到 `result[0]=0.30 >= 0.25`，直接 `return`，不进锁、不查 `closed` 之外的任何字段、不碰 `seen`、不遍历回包、不写原子变量。这次 `Send` 的全部代价是一次 `Load`、一次 `Float64frombits` 和一次浮点比较——纳秒级。对比上一段"挤进一条"的路径，后者要走二分、`copy` 搬移、ID 去重和上界回写。两波广播带回的回包里，只有极少数能挤进当前 Top-k，绝大多数都走这条对照路径——这正是标准聚合器在高 QPS 下仍能把锁竞争压住的原因。

### 三次状态变化的归属

把这两段放在一起看，一次 `Send` 真正会改的状态只有三处：结果切片（插入或截断）、`seen` 映射（新 ID 入表）、`maxDist`（末位变优时回写）。三处分别由二分插入、去重判断、上界检查 owning，彼此不混淆。回包被整包拒绝时三处都不动；回包挤进一条时三处可能只动两处（若末位没变，上界就不回写）。理解"改了哪几处、谁负责改"，比记住每行代码更重要——它决定了排障时该看哪个字段：结果不对看 `result`，重复 ID 看 `seen`，剪枝过猛看 `maxDist`。

<figure class="wiki-viz" data-viz="vald-stdaggr-diff" data-kind="state-diff" data-title="一次 Send 前后结果数组与上界的变化：要么整包被拒、要么只改插入点附近几格"></figure>

## 关键取舍

**有序数组 vs 全排序。** 维护有序切片让每次插入付 `O(log n)` 二分加 `O(n)` 搬移，换来收尾时零排序。`n` 被 `num` 钳住（默认很小，比如 10），搬移成本可接受；若 `num` 很大，搬移会变贵——这正是 `maxAggrPrealloc` 必须钳住容量提示的原因。切片聚合器选了另一端：`Send` 时只追加，`Result` 时一次性排序，适合候选多但 `num` 小的场景。

**锁外快筛 vs 精确判断。** 快筛只看回包第一条，这是个保守但正确的剪枝：局部回包有序是前提。若回包乱序，第一条差但后面有优的，就会被误跳过——所以用这个结构必须确保 agent 侧返回有序结果。换来的是绝大多数回包在锁外就被丢弃，锁竞争被压到最低。

**原子上界 vs 加锁读。** `maxDist` 用原子整数存 `Float64bits`，让快筛不必进锁。代价是每次读取都要 `Float64frombits` 转换，且上界只能单调收紧——它不能"放宽"，因为一旦放宽就可能让本该被跳过的回包重新进锁。单调性是这个结构正确性的重要部分。

**预分配提示 vs 硬上限。** `newStd` 按 `num+1` 预分配但钳到 4096，这只是容量提示，切片仍会 `append` 增长。它没有把 `num` 变成服务端硬限制——恶意的大 `num` 仍可能让切片增长超过 4096，只是不会在 agent 回包之前就骗出吉字节内存。这是"防初始分配"而非"防总量"的取舍。

## 边界与常见误解

- **以为 `ConcurrentQueue` 名字意味着并发队列，其实 `selectAggregator` 把它映射到 `newStd`**：底层是有序切片加二分插入，不是队列。这个名字是早期版本遗留，源码里已经没有队列结构。
- **以为 `Send` 完全没有锁，其实只有快筛在锁外**：`maxDist` 与 `closed` 是原子的，所以第一条与上界的比较可以不进锁；真正修改 `result` 与 `seen` 时仍在 `mu` 保护下。"无锁快筛"说的是大多数候选在锁外被淘汰，不是整个 `Send` 无锁。
- **以为 `break` 是 `continue`，其实遇到第一条不优于上界的候选就终止整段遍历**：这依赖 agent 回包按距离升序，若上游乱序，后面的更优候选会被漏掉。
- **以为 `num == 0` 时上界仍生效，其实 `maxDist` 停在 `math.MaxFloat64`**：没有第 `num` 名可作上界，任何有限距离都优于它，快筛永远通过；`Result` 也不截断。零表示不限制条数，不是要零条结果。
- **以为 `maxDist` 存的是 `float64`，其实存的是 `Float64bits` 后的 `uint64`**：原子操作只认整数类型，读时必 `Float64frombits` 转回。把它当普通浮点数读会读到错误的位模式。
- **以为 `uniqueCount()` 要现数一遍，其实标准聚合器直接返回 `len(result)`**：`seen` 在 `Send` 时就保证了 `result` 里无重复 ID。这与 `valdSliceAggr` 的现场去重计数不同，不能把两者的复杂度混为一谈。
- **以为预分配钳到 4096 就限制了结果数，其实那只是容量提示**：切片仍会 append 增长，钳位只防"回包之前的初始大分配"，不是服务端硬上限。

## 源码落点

标准聚合器的全部实现集中在 `pkg/gateway/lb/handler/grpc/aggregation.go`：`valdStdAggr` 结构体、`newStd`、`preallocLen` 与 `maxAggrPrealloc` 常量、`Send`、`Result`、`hasResults`、`uniqueCount`。距离语义在同文件的 `DistPayload`、`rankable`、`cmpDist`；切片聚合器的对照实现 `valdSliceAggr` 与 `dedupSortByID` 也在同一文件。聚合器选择在 `pkg/gateway/lb/handler/grpc/search.go` 的 `selectAggregator`，它把 `Unknown` / `ConcurrentQueue` / 未知值都映射到 `newStd`。

## 参考

- [Vald 官方文档：搜索聚合算法配置](https://vald.vdaas.org/docs/)
- [Vald GitHub 源码仓库](https://github.com/vdaas/vald)
- [Go slices 包文档：BinarySearchFunc 与 SortStableFunc](https://pkg.go.dev/slices)

## 与主核 / AI 的关系

这一页讲的是"用不变量换性能"：有序数组 + 单调上界 + 原子快筛，三者共同把高 QPS 下的排序与去重成本压到最低。对 AI 应用来说，RAG 的 Top-k 合并是每次查询都要走的热路径；vald 的标准聚合器给出三条可迁移经验：把排序摊到插入而不是堆在收尾、用单调上界把明显无效的候选在锁外筛掉、以及用原子整数存浮点比较量以便无锁读取。但要记住它的前提——回包有序、距离无 NaN、`num` 有界；脱离这三个前提照搬结构，快筛的 `break` 与二分不变量都会失效。对照到 agent 的检索合并层，这三项分别对应"增量维护有序候选""上界剪枝""并发读取的原子化"——少任何一条，"快"就会以某种形式反噬正确性。

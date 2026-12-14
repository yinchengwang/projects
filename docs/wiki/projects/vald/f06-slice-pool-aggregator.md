---
project: vald
feature: slice-pool-aggregator
title: 切片与池化切片聚合器：先全部收进数组，收尾才去重排序截断
page_type: feature
schema_version: 2
refs:
  - path: pkg/gateway/lb/handler/grpc/aggregation.go
    symbols: [valdSliceAggr, valdPoolSliceAggr, newSlice, newPoolSlice, buildResultLocked, dedupSortByID, DistPayload, rankable, cmpDist, poolDist, poolLen, maxAggrPrealloc, preallocLen, aggrSeenPool]
  - path: pkg/gateway/lb/handler/grpc/search.go
    symbols: [selectAggregator]
---

# 切片与池化切片聚合器：先全部收进数组，收尾才去重排序截断

## 先讲个场景

还是那次 `Search` 广播：网关把请求扇出到多个 agent，每个 agent 回一份按距离升序的局部候选。前面两页看过的标准聚合器与配对堆，都在 `Send` 阶段就忙着维护有序结构——一条候选进来，要么二分插入切片、要么换堆根。这一页讲另外两条路：`valdSliceAggr` 与 `valdPoolSliceAggr`。

它们的选择很激进：**收的时候什么都不做**。`Send` 只把每条候选包成 `DistPayload` 追加进数组，不去重、不排序、不比较上界；一直等到 `Result` 被调用，才由 `buildResultLocked` 一次性做三件事——按 ID 去重、按距离稳定排序、截断到 `num`。这把成本从"每次写入"整体挪到了"收尾一次"，换来的是极简的写入路径：一次 `append` 就完事。

池化版本再往前走一步：那份结果数组本身也来自 `sync.Pool`。请求开始时借出、写满、收尾时清空归还，高 QPS 下连初始分配都省了。这一页要讲清楚三件事：四种聚合算法在 `selectAggregator` 里到底怎么分派；切片路径为什么敢把排序全堆到收尾；以及池化版本的 `poolLen` 与 `maxAggrPrealloc` 怎么配合，既让池里切片容量合适，又不让一个超大请求把几个 GB 钉在全局池里。

## 一句话职责

`valdSliceAggr` 在 `Send` 里只把有效候选追加进 `result` 切片，`Result` 时由 `buildResultLocked` 调 `dedupSortByID` 按 ID 去重、按距离稳定排序、截断到 `num`；`valdPoolSliceAggr` 嵌入它，唯一差别是底层切片从 `poolDist` 借出、收尾清空后归还，并用 `poolLen` 记录见过的最大容量。

## 机制是什么

### 它解决什么

**第一，把写入路径压到最简。** `Send` 里只有三件事：`fnum` 截断、空回包与 `ctx.Err()` 检查、然后一个 `for` 循环把 `rankable` 的候选 `append` 进切片。没有二分查找、没有 `copy` 搬移、没有堆合并。当候选数量不大、而 `num` 又很小时，这个 O(n) 追加比"每条都 O(log n) 插入"更直接，也更容易写对。

**第二，把去重与排序合并成收尾的一次线性扫描加一次排序。** `dedupSortByID` 先按 ID 保留首次到达的条目（与标准聚合器、配对堆的 `visited` 语义一致），清空腾出的尾部防止旧引用滞留，再 `slices.SortStableFunc` 按距离稳定升序排。稳定排序保证同距离候选的到达顺序不被打乱——这在多 agent 同时回相同距离时让结果确定。

**第三，用池子摊薄分配。** `valdPoolSliceAggr` 从一个全局 `sync.Pool[[]DistPayload]` 借切片，`poolLen` 用原子值记住见过的最大预分配长度，让池里新建的切片一开始就有合适容量。请求结束时 `clear` 切片再放回，容量超过 `maxAggrPrealloc`（4096）的干脆丢弃，避免大数组长期占用池子。

<figure class="wiki-viz" data-viz="vald-slice-algo-matrix" data-kind="matrix-grid" data-title="四种聚合算法与 selectAggregator 枚举分派的对照矩阵"></figure>

### 它不解决什么

- **不在 `Send` 阶段控制结果数量。** 切片会一直增长到收尾才截断到 `num`，中途 `result` 的长度可能远大于 `num`——这是用内存换写入简单。
- **不维护距离上界。** 没有 `maxDist`、没有快筛，任何 `rankable` 的候选都会进数组；`uniqueCount` 判定也只能现场建映射数一遍。
- **不保证同 ID 保留最优距离。** `dedupSortByID` 保留的是**首次到达**的那条，不是距离最小的那条；这与四种聚合器的语义一致——同 ID 的多个副本距离相同（同一向量的副本），先到即可。
- **不在池化版本里共享结果切片。** 收尾 `buildResultLocked` 会另造一份 `[]*Object_Distance` 返回给调用方，原 `[]DistPayload` 清空归还，二者不共享底层数组。

### 上下游是谁

- **上游**：`selectAggregator` 把 `Search_SortSlice` 映射到 `newSlice`、把 `Search_SortPoolSlice` 映射到 `newPoolSlice`；`forwardSearchConfig` 把 `fnum` 写进转发配置，每个 agent 回局部 Top-fnum。
- **下游**：`aggregationSearch` 的回调把局部回包送进 `Send`，收尾取 `Result` 交给 `finalizeAggregationResponse`；两波广播回退判定读 `hasResults` 与 `uniqueCount`。
- **邻居**：`valdStdAggr` 与 `valdPairingHeapAggr` 在 `Send` 时维护有序结构；四者共用 `DistPayload`、`rankable`、`aggrSeenPool` 与 `maxAggrPrealloc`。

## 数据结构长什么样

### valdSliceAggr 的四个字段

`valdSliceAggr` 只有四个字段：`result []DistPayload` 装所有有效候选，`num` 是最终 Top-k，`fnum` 是转发给每个 agent 的 Top-k，`mu` 保护 `result`。没有 `seen`、没有 `maxDist`、没有 `closed`——这是四种实现里最精简的结构。`newSlice(num, fnum, replica)` 把 `result` 预分配到 `preallocLen(num * replica)` 的容量，然后就再也不碰容量提示。

`DistPayload` 是统一的距离包装：`raw` 是 `*payload.Object_Distance` 原始指针，`distance` 是 `float64` 化的距离。`rankable` 在入口挡掉 `nil` 与 `NaN`，`cmpDist` 用 `cmp.Compare` 做升序比较——`float32` 到 `float64` 精确转换，所以按 `distance` 比较与原值同序。

### valdPoolSliceAggr：嵌入加两个全局量

`valdPoolSliceAggr` 嵌入 `valdSliceAggr`，自己不声明任何新字段。差别全在构造与收尾：切片来自全局 `poolDist`，容量由全局 `poolLen` 决定。`poolDist` 是 `sync.Pool[[]DistPayload]`，`New` 返回 `make([]DistPayload, 0, poolLen.Load())`；`poolLen` 是 `atomic.Uint64`，记录见过的最大预分配长度，只增不减。

这个"只增"很关键：`newPoolSlice` 算出 `l = preallocLen(num * replica)`，若 `poolLen.Load() < l` 就 `Store(l)`。于是池里新建的切片容量会随着历史请求的峰值涨上去，之后同样的请求直接借到够大的切片，不再重新分配。`preallocLen` 又把 `l` 钳在 `maxAggrPrealloc`（4096）以内，所以池容量有硬上限。

<figure class="wiki-viz" data-viz="vald-slice-pool-hierarchy" data-kind="cache-hierarchy" data-title="池化切片在对象池与结果数组之间的流转层级：借出、填满、清空归还"></figure>

### 切片在三个层级之间流转

把池化版本的内存流转画成三层最直观：最上面是全局 `poolDist`，中间是本次请求的 `valdPoolSliceAggr.result`，下面是收尾交给调用方的 `Search_Response.Results`。请求开始时从 `poolDist.Get()` 借一片，`res[:0]` 清零长度；`Send` 一路 `append` 把它填满；`Result` 里 `buildResultLocked` 另造 `[]*Object_Distance` 返回给下层，原切片 `clear` 后 `Put` 回上层。三层各司其职，返回的响应不持有池对象，池对象也不持有响应指针。

### 预分配上限为什么是 4096

`maxAggrPrealloc = 1 << 12 = 4096`，`preallocLen(n) = max(min(n, maxAggrPrealloc), 0)`。`num` 完全由客户端给，没有服务端上限；若不钳住，一个 `num` 特别大的请求就能在 agent 回包之前先骗出吉字节级的初始分配。4096 这道钳位针对的正是"回包之前的初始分配"——它是容量提示而非条数硬限，切片之后仍会按 `append` 增长，但恶意请求至少不能在没有数据时就吃满内存。

<figure class="wiki-viz" data-viz="vald-slice-space-scale" data-kind="space-scale" data-title="num 再大也只预分配 4096 格：maxAggrPrealloc 的空间占比"></figure>

### 池化归还的两道防线

`valdPoolSliceAggr.Result` 在 `buildResultLocked` 之后检查：`v.result != nil` 且 `cap(v.result) <= maxAggrPrealloc` 才 `clear` 后 `poolDist.Put(v.result[:0])`。两道防线各有用途：`clear` 把每个 `DistPayload` 清零，防止池对象长期持有 `raw` 指针、把整个响应对象钉在内存里；容量判断则防止异常巨大的切片污染全局池——超容量的数组直接置 nil 交给 GC。

### hasResults 与 uniqueCount 的代价

`hasResults` 进锁看 `len(v.result) > 0`，很便宜。`uniqueCount` 却要进锁、`aggrSeenPool.Get()` 借一个映射、遍历整个切片把每个 `raw.GetId()` 写进 `seen`，返回 `len(seen)` 后再 `putAggrSeen` 归还。这是切片路径的隐性成本：两波广播每次回退判定都可能调它一次，候选多时每次都要线性扫描一遍。标准聚合器与配对堆的 `uniqueCount` 直接返回已有映射/数组的长度，没有这笔开销。

## 怎么实现的

### 第一步：newSlice 定容量

`newSlice(num, fnum, replica)` 返回 `&valdSliceAggr{num: num, fnum: fnum, result: make([]DistPayload, 0, preallocLen(num * replica))}`。容量按 `num * replica` 算——预想每个副本组都可能贡献一份候选——但被 `preallocLen` 钳到 4096。`num` 或 `replica` 为零时容量为 0，切片会在第一次 `append` 时自动增长。

### 第二步：Send 的追加循环

`Send` 取 `data.GetResults()`，若 `fnum > 0` 且结果超过 `fnum` 条只取前 `fnum` 条；空回包或 `ctx.Err() != nil` 直接返回。然后加锁，循环每条候选：`if !rankable(dist) { continue }` 挡掉无效项，其余 `append(v.result, DistPayload{raw: dist, distance: float64(dist.GetDistance())})`。没有去重、没有排序、没有上界比较——这就是整条路径的全部写入逻辑。锁的粒度覆盖整个循环，因为多个 agent 的回调会并发调用 `Send`，切片 append 必须串行。

### 第三步：Result 与 buildResultLocked

`Result` 加锁调 `buildResultLocked` 再解锁。`buildResultLocked` 是全页的核心：第一步 `v.result = dedupSortByID(v.result)`；第二步 `top := v.result`，若 `num != 0 && len(top) > num` 就 `top = top[:num]`；第三步新建 `[]*payload.Object_Distance`，容量 `len(top)`，逐条 `append(r.raw)` 返回。注意返回的切片是新建的，与 `v.result` 不共享底层数组——这对池化版本尤其重要，因为它马上要把 `v.result` 归还池子。

### 第四步：dedupSortByID 的去重

`dedupSortByID(x)` 先处理 `len(x) <= 1` 的平凡情况。否则从 `aggrSeenPool.Get()` 借一个 `map[string]struct{}`，用 `out := x[:0]` 在原数组上原地压缩：遍历 `x`，`id := p.raw.GetId()`，若 `seen[id]` 不存在就记录并 `out = append(out, p)`。先到的条目留下，后到的同 ID 被跳过——与标准聚合器的 `seen`、配对堆的 `visited` 语义完全一致。遍历完 `putAggrSeen(seen)` 归还映射。

### 第五步：清空尾部与稳定排序

去重后 `clear(x[len(out):])` 把腾出的尾部槽位清零，避免被丢弃的 `DistPayload`（以及它指向的整个响应对象）继续留在数组里可达。然后 `slices.SortStableFunc(out, cmpDist)` 按距离稳定升序排。稳定是关键：多个 agent 回相同距离时，先到的仍排在前面，结果可复现。整个 `dedupSortByID` 是原地操作，不额外分配结果数组——唯一的分配是收尾那一步新建的 `[]*Object_Distance`。

### 第六步：newPoolSlice 借出切片

`newPoolSlice(num, fnum, replica)` 先算 `l := uint64(preallocLen(num * replica))`，若 `poolLen.Load() < l` 就 `poolLen.Store(l)`，让全局峰值容量只增不减。然后 `res := poolDist.Get()`：池里若有切片就 `res[:0]` 清零长度复用，否则 `make([]DistPayload, 0, l)` 新建一个。最后返回 `&valdPoolSliceAggr{result: res, num: num, fnum: fnum}`。它不调用 `newSlice`——因为要控制切片的来源，直接填嵌入结构的字段。

### 第七步：池化版本的 Result 归还

`valdPoolSliceAggr.Result` 与父版本几乎一样，只在 `buildResultLocked` 之后多一段：若 `v.result != nil`，且 `cap(v.result) <= maxAggrPrealloc`，就 `clear(v.result)` 后 `poolDist.Put(v.result[:0])`，然后 `v.result = nil`。归还前 `clear` 是为了切断对响应对象的引用；容量判断是为了不让过大的数组留在池里。`buildResultLocked` 返回的结果切片是新建的，因此归还池对象不会影响调用方拿到的结果。

### 第八步：uniqueCount 的现场去重代价

`uniqueCount` 进锁后 `seen := aggrSeenPool.Get()`，遍历 `v.result` 把每个 `p.raw.GetId()` 写进映射，`n := len(seen)`，`putAggrSeen(seen)` 后返回。切片路径在 `Send` 时不建映射，所以这里必须现算。两波广播的回退判定会在首波结束后调它，若首波带回上千条候选，这次线性扫描就是实打实的成本——这是"写入简单"换来的代价，也是三种去重时机（标准聚合器的 `Send` 去重、配对堆的 `Send` 去重、切片的 `Result` 去重）之间最直接的对比点。

### 第九步：num 等于零的语义

`num == 0` 在切片路径里表示"不限制条数"：`buildResultLocked` 的 `if v.num != 0 && len(top) > v.num` 不成立，跳过截断，全部去重排序后的候选都进结果。这与标准聚合器跳过尾部截断、配对堆改走最小堆的语义一致。`fnum == 0` 时 `Send` 也不截断回包——四个实现对这两个边界的处理保持统一。

<figure class="wiki-viz" data-viz="vald-slice-step-machine" data-kind="step-machine" data-title="Send 只追加、Result 才去重排序的推进：五步把候选数组变成 Top-k"></figure>

## 一次操作里数据怎么变

设 `num = 3`、`fnum = 3`，三个 agent 的回包依次到达（每个回包内部按距离升序）：

1. **第一波追加**：agent A 回 `[0.10(id=x), 0.25(id=y)]`，`Send` 把两条包成 `DistPayload` 追加，`result = [x@0.10, y@0.25]`。没有排序动作、没有去重映射。
2. **第二波追加**：agent B 回 `[0.05(id=z), 0.30(id=x)]`，追加后 `result = [x@0.10, y@0.25, z@0.05, x@0.30]`。注意此时数组既不是升序（0.05 在后面），又有重复 ID（x 出现两次）——切片路径容忍这种"脏"状态直到收尾。
3. **回退判定**：首波只有两个 agent 应答，补齐第二波前调 `uniqueCount()`，现场建映射数出 `{x, y, z}` 三个 ID，够 `minNum` 就不补波。这次判定线性扫了四条候选。
4. **收尾去重**：`Result` 调 `buildResultLocked` → `dedupSortByID`。遍历时 x 的第一次出现（0.10）进 `out`，y 进，z 进，x 的第二次出现（0.30）被 `seen` 挡掉。`out = [x@0.10, y@0.25, z@0.05]`，尾部第 4 格 `clear`。
5. **稳定排序**：`slices.SortStableFunc(out, cmpDist)` 得 `[z@0.05, x@0.10, y@0.25]`。同距离时先到者优先，这里距离都不同，顺序唯一。
6. **截断与返回**：`num=3`，长度正好 3，不截断。新建 `[]*Object_Distance` 按序填入 z、x、y 的 `raw` 返回。池化版本此时 `clear(v.result)` 把四条 `DistPayload` 清零，`poolDist.Put(v.result[:0])` 归还，容量若超过 4096 则丢弃。

整条路径里，`Send` 只做了 4 次 `append`；去重、排序、截断集中发生在 `Result` 的一次临界区里。对照标准聚合器：那 4 次 append 会变成 4 次二分查找加若干次 `copy` 搬移，而收尾几乎零成本。两者是同一笔成本在时间轴上的不同摆放。

### 池化版本多出来的两次动作

若这次用的是 `valdPoolSliceAggr`，在第 1 步之前还要先做一次借出：`newPoolSlice` 算出 `l = preallocLen(3 * 3) = 9`，把 `poolLen` 抬到至少 9，再从 `poolDist.Get()` 借一片 `[:0]` 的切片。若池里恰好有一片容量 16 的空闲切片，就直接复用，连 `make` 都省了。第 6 步之后则多一次归还：`clear(v.result)` 把四格 `DistPayload` 的 `raw` 与 `distance` 都清零——这一步不可省，否则池对象会一直拽着 agent 回包的整个 `Search_Response`；因 `cap=16 <= 4096`，`poolDist.Put(v.result[:0])` 把它放回池子，等下一个请求来借。

### 为什么这组数字能说明取舍

把 4 次 append 与 1 次排序放在一起，就能看清"成本摆放"的含义：切片路径在广播回调里几乎不做判断（每次只一次 `rankable` 加一次 `append`），回调占用临界区的时间极短，多个 agent 的回调排队进锁的等待也短；代价是 `Result` 那一下要独占锁做完整去重加排序，这段时间里这个聚合器不能被别的回调写入——但此时广播已经收齐，没有并发写入了，所以那把锁形同虚设。标准聚合器反过来：每次回调都在临界区里做二分与搬移，锁竞争贯穿整个广播过程，收尾却几乎瞬时。哪种更好取决于候选总数与 `num` 的比值——这正是四种实现并存的理由，而不是谁替代谁。

## 关键取舍

**写入简单 vs 收尾集中。** 切片路径的 `Send` 是 O(1) append，代价全堆到 `Result` 的 O(n log n) 排序；标准/配对堆把成本摊到每次插入。候选多而 `num` 小时，一次排序反而比反复搬移便宜；候选少时差距不大。四种实现并存正是为了让不同负载各取所需。

**稳定排序 vs 任意顺序。** `slices.SortStableFunc` 保证同距离候选的到达顺序不变，代价是稳定排序通常比不稳定排序多一点常数开销。对搜索结果来说，同距离时"先到的 agent 排在前面"是可复现性的基础，这点开销值得。

**池化复用 vs 引用滞留风险。** `poolDist` 摊薄了分配，但池对象会跨请求存活；若不清空，一个 `DistPayload.raw` 就能把整份响应钉在内存里。`clear` 加容量门槛是必须付的维护成本。

**预分配钳位 vs 硬上限。** `maxAggrPrealloc` 只钳初始容量提示，切片仍会 `append` 增长。它防的是"无数据时骗出大内存"，不是"结果条数上限"——`num` 无服务端上限这一点没有改变。

## 边界与常见误解

- **以为切片聚合器在插入时就去重排序，其实 `Send` 只 `append`**：去重与排序全在 `Result` 的 `buildResultLocked` 里做，中途 `result` 可能既乱序又有重复 ID。
- **以为 `dedupSortByID` 保留距离最小的那条，其实保留首次到达的那条**：`seen` 映射按遍历顺序记录，后到的同 ID 被跳过。这与标准/配对堆的 `visited` 语义一致，不要误以为是"按距离择优"。
- **以为池化版本返回的结果切片来自池子，其实 `buildResultLocked` 新建了 `[]*Object_Distance`**：池里的 `[]DistPayload` 收尾就被 `clear` 归还，两者不共享底层数组。
- **以为 `maxAggrPrealloc` 限制了结果条数，其实只是容量提示**：切片仍会增长，钳位只防回包前的大分配；容量超过 4096 的数组归还时会被丢弃。
- **以为 `poolLen` 会随请求回落，其实它只增不减**：`newPoolSlice` 只在 `poolLen.Load() < l` 时才 `Store(l)`，记住的是历史峰值，避免池里新建切片容量反复波动。
- **以为 `uniqueCount` 是 O(1)，其实切片路径要线性扫描**：它现场借 `aggrSeenPool` 映射遍历整个 `result`，这是"写入不做去重"的直接代价；标准聚合器与配对堆则直接返回已有结构长度。
- **以为 `num == 0` 会返回空结果，其实表示不限制条数**：`buildResultLocked` 跳过截断，全部候选去重排序后返回。

## 源码落点

切片与池化切片聚合器的实现集中在 `pkg/gateway/lb/handler/grpc/aggregation.go`：`valdSliceAggr`、`newSlice`、`Send`、`buildResultLocked`、`Result`、`hasResults`、`uniqueCount`，以及 `valdPoolSliceAggr`、`newPoolSlice`、全局 `poolDist` / `poolLen` 与 `dedupSortByID`。共用的 `DistPayload`、`rankable`、`cmpDist`、`maxAggrPrealloc`、`preallocLen`、`aggrSeenPool` 也在同文件。分派入口是 `pkg/gateway/lb/handler/grpc/search.go` 的 `selectAggregator`，把 `Search_SortSlice` 映射到 `newSlice`、`Search_SortPoolSlice` 映射到 `newPoolSlice`。

## 参考

- [Vald 官方文档：搜索聚合算法配置](https://vald.vdaas.org/docs/)
- [Vald GitHub 源码仓库](https://github.com/vdaas/vald)
- [Go slices 包文档：SortStableFunc 稳定性保证](https://pkg.go.dev/slices)

## 与主核 / AI 的关系

这一页讲的是"同一目标、不同成本摆放"：切片路径把去重排序全压到收尾，换得极简写入；池化版本再用对象池摊薄分配，并用容量钳位与清空守住引用边界。对 AI 应用来说，检索合并层的选择往往不是"哪种算法最优"，而是"候选规模与 QPS 下把成本放在哪一段"——候选多、`num` 小时一次排序反而便宜，高 QPS 时池化能省下大量分配。可迁移的经验有三条：先明确写入与收尾的成本分配、池化对象归还前必须清空引用、容量提示要有上限以防恶意输入。但要记住前提：同 ID 保留的是首次到达而非距离最优，稳定排序保证的是可复现性而非更优召回——脱离这两点谈"排序"会误判结果语义。

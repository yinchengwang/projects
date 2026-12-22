---
project: vald
feature: vqueue-dual-queue
title: vqueue 插入删除双队列：写请求先进两个内存队列，建图时才真正落地
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/internal/vqueue/queue.go
    symbols: [Queue, vqueue, index, New, PushInsert, PushDelete, push, popIfSame, PopInsert, PopDelete, getVector, IVExists, DVExists, IVQLen, DVQLen, loadIVQ, loadDVQ, newer]
  - path: pkg/agent/core/ngt/service/ngt.go
    symbols: [InsertWithConfig, insert, DeleteWithTime, delete, CreateIndex, createIndexLocked, IVQLen, DVQLen]
  - path: pkg/agent/internal/memstore/data_manager.go
    symbols: [Exists, GetObject, ListObjectFunc]
---

# vqueue 插入删除双队列：写请求先进两个内存队列，建图时才真正落地

## 先讲个场景

客户端调 `Insert` 写入一条向量，几毫秒后就拿到了成功。可如果此刻去查 agent 的内存，会发现这条向量并不在 NGT 图里，也不在任何已索引的键值里——它在 `il` 这张 `sync.Map` 上躺着，等着某次 `CreateIndex` 把它取出来调 `core.Insert`。删除也是一样：`Delete` 并没有立刻把 oid 从图里摘掉，它只是往 `dl` 里记下"这个 uuid 在什么时候删的"，等下一轮建图时由删除相处理。

为什么要把"写"和"建"拆成两个队列？因为图索引的插入代价远高于一次写表：每加一个点都要连边、调度数、维护树。若每个写请求都同步改图，写吞吐会被建图拖垮，读侧也会被建图锁挡。于是 agent 采用两段式：**写路径只碰内存队列，建图路径按队列批量提交**。而"先写后建"会带来一个新问题——同一 uuid 在一轮建图期间可能先被删再被插、或被插后再被删，队列里同时躺着相互矛盾的指令。vqueue 的答案就是**插入与删除各用一个队库存，加上时间戳，在读取和建图时比出谁新**。

## 一句话职责

`Queue` 接口用两个独立的 `sync.Map[string, index]` 分别保存待插入的 `(vector, timestamp)` 与待删除的 `timestamp`，用 `IVQLen`/`DVQLen` 两个原子计数反映各自积压量；`PushInsert` 在删除时间戳更新时丢弃插入，`getVector`/`IVExists`/`DVExists` 在读取时按"插入比删除新"给出存在性，`RangePopInsert`/`RangePopDelete` 在建图时按时间戳过滤、排序并把已应用的条目弹出。

## 机制是什么

### 它解决什么

**第一，把写请求与建图彻底解耦。** `PushInsert` 与 `PushDelete` 不碰 NGT 图、不碰 kvs，只在内存队库上做一次 `sync.Map` 写入就返回。建图频率由 `alen`、ticker 与 index-manager 决定，与写 QPS 无关。写请求再多，也只是让队列变长。

**第二，让"删"比"插"便宜。** 插入队库的值是 `index{uuid, vector, timestamp}`，带着完整向量切片；删除队库的值是 `index{uuid, timestamp}`，`vector` 为零值 nil。删除积压一万条 uuid 只占一万个字符串加时间戳，不重复存向量。向量本体已经在 kvs 与图里，删除只需要一个"何时删"的标记。

**第三，让两个队列独立计数、独立看。** `ic` 与 `dc` 分开维护，`CreateIndex` 入口检查 `IVQLen()+DVQLen()` 是否为 0；启动时的自动索引水位看的是 `IVQLen`；监控可分别导出两个数。只看插入量，会把"只删不插"的批次误判成无事可做。

### 它不解决什么

- **不保证写立即可读为"已索引"**。写成功后向量只在 `il` 里；`GetObject` 会优先从队列读到它，但图检索要等建图。
- **不负责持久化**。队列在内存，进程崩溃即丢失；持久化是 `SaveIndex` 把 kvs 与图落盘的事。
- **不做跨副本协调**。同一个 uuid 在两个副本上可能有不同的时间戳与队列状态，清理由 correction 作业在外部对齐。
- **不校验向量**。维度、NaN 由 `core.Insert` 在建图时报错，队列只负责搬运。
- **不按到达顺序消费**。`RangePopInsert`/`RangePopDelete` 先把可处理的快照按时间戳降序排好再逐条调回调，队库不是先进先出队列。

### 上下游是谁

- **上游**：`ngt.insert` 调 `PushInsert`、`ngt.delete` 调 `PushDelete`；`memstore.Exists`/`GetObject` 调 `GetVectorWithTimestamp` 读"队列里的存在性"。
- **下游**：`ngt.createIndexLocked` 先 `RangePopDelete(ctx, now, cb)`，再 `RangePopInsert(ctx, now, cb)`，应用成功才 `nopvq.Add(vqProcessedCnt)`。
- **邻居**：`kvs` 存已索引的 uuid↔oid 双向映射；`SaveIndex` 从 kvs 与队列取当前对象，不直接读这两个 `sync.Map`。

## 数据结构长什么样

### `vqueue` 的两个同步表与两个计数

```go
type vqueue struct {
    il, dl sync.Map[string, index]
    ic, dc uint64
}
type index struct {
    uuid      string
    vector    []float32
    timestamp int64
}
```

`il` 是插入队库，`dl` 是删除队库，两者都是 `Map[string, index]`，键是 uuid。插入条目里 `vector` 是调用方给的向量切片（不拷贝），`timestamp` 是纳秒时间戳；删除条目的 `vector` 恒为 nil，只有 `uuid` 与 `timestamp` 有意义。`ic` 与 `dc` 是原子计数器：插入队库在条目新增时加一、弹出时减一；删除队库同理。两个计数器是独立的，所以同一个 uuid 可以同时在 `il` 里占一格、在 `dl` 里占一格，`ic` 与 `dc` 各记各的。

`push` 用 `LoadPointer`/`CompareAndSwapPointer`/`LoadOrStorePointer` 三个指针级操作完成"仅当新时间戳更新时才写入"：已存在同一 uuid 时，若队列里的不比新条目旧就直接返回，否则 CAS 换指针；不存在时先 `AddUint64(cnt, 1)` 再 `LoadOrStorePointer`，若是并发下已被别人放进去了，就把它刚加的这一下减回去，再做一次新旧比较。注释交代了两条规矩：**计数器只增不减地对应地图的存在性**，所以先加再存、失败再退；**弹出的并发安全靠指针身份**，`popIfSame` 只在当前 map 里仍是同一个 `*index` 时才 CAS 成 nil 并减计数，避免把"刚被新条目替换掉的位置"误删。

### `IVQLen`/`DVQLen` 与 `loadIVQ`/`loadDVQ`

`IVQLen` 返回 `atomic.LoadUint64(&v.ic)` 转成 int；`DVQLen` 同理读 `dc`。`loadIVQ(uuid)` 先看 `ic == 0`，为 0 直接返回不存在——这样在删除队列为空或插入队列为空时，读路径省掉一次哈希查找。`loadDVQ` 同样先看 `dc == 0`。这个短路是纯优化，不改语义：计数为 0 时对应的 map 里没有有效条目。

### `getVector` 的合并规则

`getVector(uuid, enableDeleteTimestamp)` 先读 `il`。若插入队库没有，且 `enableDeleteTimestamp` 为真，再读 `dl`，把删除时间戳带回去；若插入队库有，再读 `dl`，只有 `newer(its, dts)` 才认为存在，即 `its > dts`。相等时视为已经被删除——这正是"先插后删同时间戳"与"更新时先删 t 再插 t+1"两种情况的边界。`IVExists` 调用 `getVector(uuid, false)`，只看插入是否有效；`DVExists` 先看 `dc == 0`，再调 `getVector(uuid, true)`，只有 `ok` 为 false 且 `dts != 0` 时才认为删除有效。

### `RangePopInsert` / `RangePopDelete` 的快照与排序

`RangePopInsert(ctx, now, f)` 先读 `ic`，为 0 直接返回；用 `il.RangePointer` 遍历，跳过时间戳 `newer(idx.timestamp, now)` 的条目（还没到可处理时点），跳过有删除在排队的时间戳（由 `RangePopDelete` 处理或取消），其余 append 进临时切片 `uii`；然后 `slices.SortFunc` 按 `timestamp` 降序排；逐条调 `f`，返回 true 才 `popIfSame`，返回 false 停止。`RangePopDelete` 结构对称，只是过滤条件与"f 返回 applied"的含义不同。

两个方法都先用计数做一次短路：`RangePopInsert` 在入口看 `ic == 0`，`RangePopDelete` 看 `dc == 0`；这决定了空队列根本不会分配切片、也不会走一次全图遍历。临时切片按计数值预分配容量，容量只是提示——遍历期间并发写入可能让实际条目数超过预分配值，切片自动增长，但这不影响正确性。两个方法都只在遍历结束后才按时间戳排序，排序对象是快照里的指针，而不是现场逐个读队列，所以排序期间到来、时间戳更大的新条目不会被这次消费取走。

`index` 结构体里三个字段的服务对象并不对称：`uuid` 在插入与删除两边都用作 map 键，`timestamp` 在两边都承担排序与胜负判定的职责，而 `vector` 只在插入条目里有意义。`popIfSame` 的 `cnt` 递减用 `atomic.AddUint64(cnt, ^uint64(0))` 实现，等价于减一；如果 CAS 发现当前值已不是 `idx`，就什么都不做，从而保证计数不会低于实际条目数。`loadIVQ` 与 `loadDVQ` 都在读取前用原子计数快速过滤，避免在空队列上做无意义的哈希查找。

<figure class="wiki-viz" data-viz="vald-vqueue-struct" data-kind="struct-layout" data-title="vqueue 里 il 与 dl 两个同步表的布局"></figure>

## 怎么实现的

### 第一步：`PushInsert` 的时间戳补齐与空值跳过

`PushInsert(uuid, vector, timestamp)` 先看两个无效条件：`len(uuid) == 0` 或 `vector == nil` 时直接返回 nil。注意这里不返回错误，因为队库的接口只承诺"接受一条写"，无效输入被静默忽略。接着 `timestamp == 0` 时用 `time.Now().UnixNano()` 补上——零值时间戳没有比较意义，必须有一个真实的纳秒。补完后 `dts, ok := v.loadDVQ(uuid)`；若 `ok && newer(dts, timestamp)`（即删除比这次插入更新），直接返回 nil。这把"先删后插"中的旧插入挡在门外，避免它进队库后又去跟删除比较。

### 第二步：`PushDelete` 只存标记

`PushDelete` 同样跳过空 uuid、补零时间戳，然后构造 `index{uuid, timestamp}`——`vector` 没赋值，为零值 nil——`push(&v.dl, &v.dc, uuid, &idx)` 完事。它不做任何"删除是否比已有删除新"的检查，`push` 内部会按时间戳截断。删除的幂等也在 `push` 里：同一 uuid 再来一条更旧或相等的删除，`newer(idx.timestamp, oidx.timestamp)` 为假，函数直接返回。

### 第三步：`push` 为什么只加一次计数

注释写得很清楚：旧的实现里每次重推同一个 uuid 都先 `AddUint64(cnt, 1)` 再发现已存在就减回来，所有写者会在同一条缓存行上争抢计数器。现在先 `m.LoadPointer(uuid)`：已存在就走 CAS 路径，不碰计数器；只有真正插入新键时才加一，若 `LoadOrStorePointer` 发现被别人抢先，再把加的那一下减回去并做新旧比较。这保证了 `ic`/`dc` 永远与"该 map 里有这个键"一一对应，`IC` 不会因为重复推送而虚高。

### 第四步：`popIfSame` 的指针身份

弹出不能只按 uuid 删：读到一个旧条目 `idx` 之后，另一个 goroutine 可能已经给同一 uuid 推了更新的条目。若直接 `Delete(uuid)`，会把新条目连带删掉。`popIfSame` 用 `CompareAndSwapPointer(uuid, idx, nil)`，只有当前值仍是这个指针才换成 nil 并减计数；若已经被换成新指针，CAS 失败，什么都不做。这个设计让弹出操作对并发写入安全，代价是每个弹出多一次指针比较。

### 第五步：`getVector` 的三个分支

`getVector` 先 `loadIVQ(uuid)`。`ok` 为 false 时若 `enableDeleteTimestamp` 为真再 `loadDVQ`，把删除时间戳带回，存在性为 false——这就是 `DVExists` 需要的"只有删除没有插入"的情形。`ok` 为 true 时读 `loadDVQ`：删除不存在或时间戳为 0 时，存在性为 `vec != nil`；删除存在时，存在性为 `newer(its, dts)`。相等时返回 false，注释点明这是 `Update` 场景下删与插时间戳相同的缘故——更新必须先删再插，若两者时间戳相同，读侧会认为已删。

### 第六步：`RangePopInsert` 的三重过滤

遍历 `il` 时，`idx.timestamp > now` 的跳过——建图只处理调用时刻之前到来的写入。然后查 `loadDVQ(uuid)`：若存在删除时间戳比这条插入更新，说明这次插入已经被删除覆盖，`popIfSame` 直接把它摘掉；若存在删除但删除更旧或相等，则**不弹出也不放进快照**，`return true` 继续遍历，把插入留在队库——注释解释了原因：`RangePopDelete` 那一刻可能还没看到这条删除，如果先应用插入再应用旧的删除，会让刚指向的新对象被旧删除误删。剩下的条目进 `uii`，按时间戳降序排好后逐条调 `f`；`f` 返回 true 才 `popIfSame`，返回 false 整个 range 提前结束。

### 第七步：`RangePopDelete` 的"applied"语义

遍历 `dl` 时同样跳过 `timestamp > now` 的条目。回调 `f(uuid, dts)` 返回 `applied`：为 false 表示索引对象比删除更新、没删任何东西，这时只弹出这一条删除本身；为 true 表示 `uuid` 已从索引移除，删除已落实，于是**把该 uuid 的所有删除都弹出**（可能有一条比 `didx` 更新的删除在遍历期间被推进来），并顺手取消比最新删除更旧的插入，而更新的插入留在队库。这个设计让"删除已生效"不需要再经历一次逐条删除，同时保留了更新插入不被旧删除误杀。

### 第八步：`CreateIndex` 如何消费两个队库

`createIndexLocked` 先 `ic := n.vq.IVQLen() + n.vq.DVQLen()`，为 0 直接报 `ErrUncommittedIndexNotFound`；`now := time.Now().UnixNano()` 作为本次快照的截止时刻。先 `RangePopDelete(ctx, now, cb)`：回调里若 `n.kvs.Get(uuid)` 的时间戳比 `dts` 更新则返回 false 跳过；否则 `n.kvs.Delete(uuid)` 拿到 oid，再 `n.core.Remove(uint(oid))`，并把处理条数累加到 `vqProcessedCnt`。删除相跑完 `n.gc()`，再检查 `skipped := ctx.Err()`；若上下文已结束且删除一条未处理，直接返回错误而不进插入相——注释说明：部分删除后应用插入会让 `kvs.Set` 重新指向新 oid、把旧 oid 留成孤儿。插入相 `RangePopInsert(ctx, now, cb)` 里，`kvs.Get(uuid)` 已有时且 `kts >= timestamp` 则返回 true 丢弃；否则 `n.core.Insert(vector)` 拿新 oid、`n.kvs.Set(uuid, oid, timestamp)`，若 `exists` 还要 `n.core.Remove(old oid)` 避免残留指向。最后 `n.core.CreateIndex(poolSize)` 把图建好，`n.nocie.Add(1)` 与 `n.nopvq.Add(vqProcessedCnt)` 记账。

<figure class="wiki-viz" data-viz="vald-vqueue-count" data-kind="collection-state" data-title="两个队列此刻各自的条目与计数"></figure>

### 第九步：计数与地图不一致时

理论上 `ic`、`dc` 与地图条目数一一对应，但读操作不加锁：`IVQLen()` 拿到一个值后，另一 goroutine 可能马上删除了一条。`CreateIndex` 在入口与进入 `createIndexLocked` 各读一次总量，正是为了容忍这种波动：第一次读到 0 就不做，第二次为 0 就报错退出。`loadDVQ` 里的 `dc == 0` 短路同理——它可能误判为无删除，但那种误判只发生在"刚好删完"的瞬间，错过的删除下一轮补上。

<figure class="wiki-viz" data-viz="vald-vqueue-push-flow" data-kind="flow-chart" data-title="PushInsert 遇到更新删除时间戳时的分叉"></figure>

## 一次操作里数据怎么变

设某次写入序列：`PushInsert("u1", v1, 100)`、`PushInsert("u2", v2, 110)`、`PushDelete("u2", 130)`、`PushInsert("u3", v3, 120)`。初始 `ic = 0, dc = 0`，`CreateIndex` 入口读到 0 返回 `ErrUncommittedIndexNotFound`。

第一条 `PushInsert` 后 `il` 有 `u1 → {v1, 100}`，`ic = 1`，`dc = 0`。第二条后 `il` 有 `u1 → {v1, 100}`、`u2 → {v2, 110}`，`ic = 2`。第三条 `PushDelete("u2", 130)` 后 `dl` 有 `u2 → {ts:130, vec:nil}`，`dc = 1`，`il` 里的 `u2` 不动。此时读 `GetVectorWithTimestamp("u2")` 得到 `(v2, 110, 130, false)`：插入时间戳 110 不大于删除 130，对外表现为不存在；`IVExists("u2")` 也返回 false（`getVector` 里 `newer(its, dts)` 为假）。第四条 `PushInsert("u3", v3, 120)` 后 `ic = 3`。

进入 `CreateIndex`：`ic := 3 + 1 = 4`，不为 0。删除相遍历 `dl`：`u2` 删除时间戳 130 不超过 `now`，取出；回调里 `kvs.Get("u2")` 若已存在且 `kts > 130` 就跳过，否则删除 kvs 记录并 `core.Remove(oid)`，`vqProcessedCnt` 加一，返回 applied。插入相遍历 `il`：`u1` 与 `u3` 进快照；`u2` 的插入因 `dl` 里已有时间戳更大的删除被 `RangePopInsert` 当场弹出过滤掉。排序后按 120、100 依次调回调，`core.Insert` 后 `kvs.Set` 写入新映射，`ic` 逐条减一。`dc` 在删除相里因 `applied` 被减到 0。建图完成后，`ic = 0, dc = 0`，`nopvq` 增加 3。

如果在此期间又有 `PushInsert("u4", v4, now+1)` 到来，它时间戳大于 `now`，不会被这次 `RangePopInsert` 取出，留在队库等下一轮。计数器随之变为 1，下一次 `CreateIndex` 的入口就会放行。

把时间线拉长一点看：假设这次建图还没结束时，`u2` 又收到一次删除 `PushDelete("u2", 200)`，`dl` 里就有了 `u2 → 200`，`dc` 从 0 变成 1；紧接着 `PushInsert("u2", v2b, 201)` 进来，因为 201 比删除 200 新，它通过入口检查进了 `il`，`ic` 加一。下一轮 `CreateIndex` 的 `now` 晚于 201，删除相先处理 `u2` 的删除但 `kvs.Get("u2")` 会发现它已不存在（上一轮已删），回调返回 true，删除被弹出；插入相同样弹出 `u2` 的新向量，`core.Insert` 得新 oid、`kvs.Set` 重建映射。整个过程中没有任何一步需要回头改历史，两个队库只是各自记录"当前最新的待插入"和"当前最新的待删除"，由统一的 `now` 截止线决定每一轮取哪些。

再对照读侧：取出之前，`GetVectorWithTimestamp("u2")` 返回插入时间戳 110 与删除时间戳 130，存在性为假，所以外部查不到 `u2`；取出之后 kvs 里已经没有 `u2`，`GetObject` 回落到 `getVector` 也查不到，返回 `objectIDNotFoundError`。对于没有被删除覆盖的 `u1`，取出前后的差别只在"从哪里读到"：之前从 `il` 里拿向量，之后从 kvs 拿 oid 再按 oid 取向量，对外看到的内容一致。这个过程不需要任何额外的锁来协调——消费者读的是快照指针，写者继续往队库推新条目，两者通过 `now` 与时间戳比较自然分开。

## 关键取舍

**双队库换的是写入延迟。** 一次 `Insert` 结束在 `sync.Map` 上，不触碰图与锁；代价是读侧与建图侧要 反复处理"队列与 kvs 的合并视图"。这个代价集中在少数几个函数里，而不是写路径的每一步。

**删除只存时间戳，省的是内存而非指令。** `dl` 每格只有一个 uuid 与一个 int64，删除不复制向量。删除的语义完整地由"uuid + 时间戳"表达，不需要保留被删向量，因为删除只需定位到哪个 oid 去移除。

**按时间戳而非到达顺序。** 两个队库都可能被乱序写入，`newer` 比较让新操作压住旧操作，`RangePop*` 排序让同一批内也按新者优先。代价是每次读写都多一次比较，换来的是删除与更新在并发下仍收敛到可预期的状态。

**建图时两相顺序固定。** 删除相先跑，插入相后跑，中途 `ctx` 断了还会跳过插入相。这个顺序让"先删后插"的更新语义在批量层面也能成立，而不是依赖单条回调里自觉排序。

## 边界与常见误解

- **"删除立即从图里消失"不成立**。`PushDelete` 只写 `dl`，`GetObject` 与 `Exists` 因为能读到 `dl` 的时间戳而表现为不存在，但真正 `core.Remove` 在删除相里才发生。
- **"`IVQLen` 是待建索引总量"不准确**。`IVQLen` 只数插入队库；`CreateIndex` 的有效判定是 `IVQLen()+DVQLen()`，自动水位与部分监控看的是前者。
- **`PushInsert` 丢弃过期插入返回 nil**。调用方无法从返回值区分"已入队"与"被删除覆盖"，这是有意为之，因为两者对"写成功"而言等价。
- **`getVector` 的相等不算存在**。`newer(its, dts)` 用 `>` 而非 `>=`，相等时按已删除处理；`RangePopDelete` 的应用判定也按旧删除不会压住新索引。
- **队库不是 FIFO**。消费者先按时间戳降序排序再逐条回调，顺序由时间戳决定，到达顺序不保证。
- **两个计数不是同一批事务的位点**。`IVQLen` 与 `DVQLen` 分别原子读，各自都快照一个瞬间；连续两次读之间队列可能变化，不能把两个数想当然地当作同一时刻的联合快照。
- **`PushDelete` 不做存在性校验**。它与 `PushInsert` 一样只接受写入；是否真有一条可删的记录，由 `ngt.delete` 的前置校验（查 kvs 与 `IVExists`）决定，删除相里查不到也只是 `kvs.Delete` 返回 false 后继续。
- **`vector` 切片不自持**。`PushInsert` 把调用方的切片直接存进条目，不拷贝；调用方此后修改同一个底层数组，会改变队列里看到的向量，这是按引用共享的约定，调用方不应复用该数组。
- **建图完成不等于持久化**。两个队库都弹出、`nopvq` 累计之后，写请求仍未落盘；持久化由 `SaveIndex` 另行完成。

## 源码落点

| 位置 | 符号与职责 |
|---|---|
| `pkg/agent/internal/vqueue/queue.go` 31–47 | `Queue` 接口全集 |
| 同文件 49–58 | `vqueue`、`index` 结构体 |
| 同文件 77–110 | `PushInsert`、`PushDelete` 入口与时间戳补齐 |
| 同文件 112–146 | `push` 与 `popIfSame` 的 CAS 与计数 |
| 同文件 148–205 | `PopInsert`/`PopDelete`/`getVector` 及存在性合并 |
| 同文件 210–230 | `IVExists`、`DVExists` |
| 同文件 232–336 | `RangePopInsert`、`RangePopDelete` 快照与排序 |
| 同文件 355–388 | `IVQLen`/`DVQLen`、`loadIVQ`/`loadDVQ`、`newer` |
| `pkg/agent/core/ngt/service/ngt.go` 1500–1695 | `CreateIndex`、`createIndexLocked` 两相消费 |
| `pkg/agent/internal/memstore/data_manager.go` 33–75 | `Exists`、`GetObject` 的队列优先视图 |

## 参考

- [Vald](https://vald.vdaas.org/docs/)
- [Go sync.Map](https://pkg.go.dev/sync#Map)
- [Go sync/atomic](https://pkg.go.dev/sync/atomic)
- 同项目的[Update 的删后插入与副本补齐](<f12-update-delete-then-insert.md>)、[CreateIndex 的删除相与插入相](<f44-create-index-delete-insert-phases.md>)以及[自动索引 ticker](<f34-ngt-start-auto-index.md>)。

## 与主核 / AI 的关系

主核的写入与建索引同样可以拆成"先入内存增量集合、批量提交到索引"的两段，用增删分开的日志或队列，并给每条记录带时间戳，让乱序到达的插入与删除在消费时按时间戳决定胜负，而不是按到达顺序。AI 检索系统的文档更新也可借鉴：写入成功意味着进入待索引队列，不等于可被向量检索到；"删除"在读到删除时间戳后即可对外表现为不存在，但真正从图中移除是异步的。双队列的独立计数提醒监控要同时看插入与删除的积压量，只看一侧会误判批次是否有活可干。

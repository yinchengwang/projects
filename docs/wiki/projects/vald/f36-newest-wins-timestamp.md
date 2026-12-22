---
project: vald
feature: newest-wins-timestamp
title: newest-wins 时间戳判定：同一 uuid 的插入与删除谁新谁赢
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/internal/vqueue/queue.go
    symbols: [newer, PushInsert, PushDelete, push, getVector, IVExists, DVExists, RangePopInsert, RangePopDelete, Range]
  - path: pkg/agent/core/ngt/service/ngt.go
    symbols: [update, delete, insert, CreateIndex, createIndexLocked]
  - path: pkg/agent/internal/memstore/data_manager.go
    symbols: [Exists, GetObject, UpdateTimestamp, ListObjectFunc]
---

# newest-wins 时间戳判定：同一 uuid 的插入与删除谁新谁赢

## 先讲个场景

同一 uuid 在很短时间里被改了两次：一次删除时间戳 100，一次插入时间戳 120。在单机单线程里顺序执行当然没问题，可 agent 收到的是网关广播来的并发请求，两个操作可能乱序到达，也可能一个先到队列、另一个晚到；还有一个更隐蔽的来源：上一轮建图进行到一半时新来的删除，与下一轮才能被处理的插入。如果系统按"谁后到谁生效"，同一份数据在不同副本上可能收敛到不同结果；如果按"时间戳大者胜"，无论到达顺序如何，最后的生效操作是确定的。

newest-wins 就是 vald agent 用来决定"插入与删除谁压谁"的规则：**比较 `timestamp`，大者胜，相等时删除赢**。这条规则散落在 vqueue 的 `PushInsert`/`getVector`/`RangePop*` 与 `CreateIndex` 的回调里，每处比较的对象略有不同，但都是同一个 `newer(a, b)` 即 `a > b`。这一页把这套判定的触发点、矩阵与副作用讲清楚。

## 一句话职责

`newer(ts1, ts2)` 定义为 `ts1 > ts2`，被 `PushInsert` 用于"删除更新就丢弃插入"、被 `getVector`/`IVExists`/`DVExists` 用于"插入更新才算存在"、被 `RangePopInsert`/`RangePopDelete` 用于筛选可处理条目并在删除落地后取消更旧插入、被 `CreateIndex` 的回调用于"kvs 里的索引对象更新就不应用这条队项"；更新的插入通过 `delete(t)` 再 `insert(t+1)` 保证严格大于同次删除。

## 机制是什么

### 它解决什么

**第一，让乱序到达有确定结果。** 两个写请求的时间戳由网关或调用方给出，不依赖到达顺序。插入 120 与删除 100 无论谁先到，结果都是插入存在；插入 100 与删除 130 无论谁先到，结果都是已删除。

**第二，让删除能压住迟到的插入。** `PushInsert` 入口检查 `dl` 里是否已有一条更新的删除，命中就静默丢弃这次插入。这样，即使插入请求在网络里绕了一圈晚到，也不会把已删的 uuid 复活在队列里。

**第三，让建图不必回头改历史。** 每一轮 `CreateIndex` 只处理时间戳不晚于 `now` 的队项。若本轮开始后又有新的删除推进来，新的插入会等下一轮，由下一轮的删除相与插入相按时间戳比较决定。

### 它不解决什么

- **不处理多个 agent 之间同一 uuid 的不同时间戳**。它只是本 agent 内存队库内部的规则；副本间对齐是 correction 作业的事。
- **不保证同一时间戳的不同操作语义合理**。`it == dt` 一律按删除赢处理；若调用方真的给出相同时间戳的两个相反操作，结果是删除生效，不是报错。
- **不比较 kvs 之外的东西**。`PushInsert` 只看 `dl`，不看 kvs；插入是否会被真正应用由 `CreateIndex` 插入相回调再查一次 kvs 时间戳决定。
- **不改变 `Delete` 的前置校验**。`ngt.delete` 在 `validation` 为真时仍要求 uuid 存在于 kvs 或插入队库，否则返回 `ErrObjectIDNotFound`。

### 上下游是谁

- **上游**：`ngt.InsertWithConfig` 与 `DeleteWithTime` 把时间戳传下来（零值由 `ngt` 补 `time.Now().UnixNano()`，再零则由 vqueue 补）；`memstore.UpdateTimestamp` 也读写同一组时间戳。
- **下游**：所有比较最终落到 `newer`，而它的结果决定 `getVector` 的第四个返回值、`RangePop*` 是否弹出、`CreateIndex` 是否跳过。
- **邻居**：kvs 每格的 `timestamp` 是"已索引对象"的时间戳，与队库里的插入/删除时间戳同场比较，是 `CreateIndex` 回调那几处判断的对象。

## 数据结构长什么样

### `index` 里的 `timestamp`

`vqueue` 的每个条目都是一个 `index{uuid string, vector []float32, timestamp int64}`。`timestamp` 在插入条目里由 `PushInsert` 参数或 `time.Now().UnixNano()` 填充，在删除条目里由 `PushDelete` 参数或 `time.Now().UnixNano()` 填充。它是纳秒整数：`int64` 足以容纳到 2262 年，但也意味着 `math.MaxInt64` 这类极端值在 `t+1` 时会回绕，`ngt.update` 因此在入口检查并返回 `ErrInvalidTimestamp`。

### kvs 的每格也带时间戳

`kvs` 的正向表值是 `ValueStructUo{value uint32, timestamp int64}`，反向表值是 `valueStructOu{value string, timestamp int64}`。`CreateIndex` 插入相 `n.kvs.Set(uuid, oid, timestamp)` 把队库里的插入时间戳原样写进 kvs；删除相遇到"索引对象比删除更新"时只弹出删除而不改 kvs。kvs 的时间戳是"这个 oid 被索引时的时刻"，用来与后来推来的过期删除或过期插入比较。

### `newer` 与等号

```go
func newer(ts1, ts2 int64) bool { return ts1 > ts2 }
```

没有 `>=` 的变体。`getVector` 的 `newer(its, dts)` 在相等时为假，所以相等按删除处理；`PushInsert` 的 `newer(dts, timestamp)` 在相等时为假，不丢弃插入；`push` 里的 `!newer(idx.timestamp, oidx.timestamp)` 在相等时也不替换已有条目。相等时各处行为并不统一：有的按删除赢，有的保留旧条目，这是因为它问的是"新的这条是否严格更新"，而不是"算不算赢"。

### `CreateIndex` 回调里的比较对象

删除相：`if _, kts, ok := n.kvs.Get(uuid); ok && kts > dts { return false }`，kvs 里的索引对象更新时跳过删除。插入相：`if exists && kts >= timestamp { return true }`，kvs 里的对象时间戳不小于插入时跳过插入。注意删除相用 `kts > dts`，插入相用 `kts >= timestamp`——前者只在严格更新时保留对象，后者在相等时也保留 kvs 里的。这个不对称是理解边界用例的关键。

### 三种比较对象与各自的时间戳

同一组状态里其实有三处时间戳：`il` 里待插入条目的 `timestamp`、`dl` 里待删除条目的 `timestamp`、`kvs` 里已索引对象的 `timestamp`。`getVector`、`IVExists`、`DVExists`、`Range` 只比前两者；`CreateIndex` 的两个回调把第三者也拉进来。`memstore.Exists` 在队库读不到有效插入时会退回 kvs，再用 `dts > its` 决定对外是否存在；`GetObject` 同样在队列命中时直接返回，未命中时才读 kvs 并再确认一次删除时间戳有没有更新。

因此同一个 uuid 可能在 kvs 里有一个 oid，在 `dl` 里有一个更旧的标记，还有一条正在写路径上到达的新的插入——三种时间彼此独立。理解每一处判断是拿哪两个时间戳比较，比记住"newest wins"这个短语更重要：不同位置比较的对象并不相同，相等时的处理也不相同。kvs 的 `Set` 只在真正插入图成功之后才写入新 oid 与时间戳，因此 kvs 的时间戳始终是"上一次成功提交"的时刻，不会因队库里的新条目而提前抬升。


<figure class="wiki-viz" data-viz="vald-ww-curve" data-kind="curve-plot" data-title="时间戳先后与最终生效操作的关系曲线"></figure>

## 怎么实现的

### 第一步：写入时的时间戳补齐

`ngt.InsertWithConfig(uuid, vec, t, skipStrictExistCheck)` 里 `if t <= 0 { t = time.Now().UnixNano() }`；`Insert` 直接传 `time.Now().UnixNano()`。`DeleteWithTime(uuid, t)` 同样处理。vqueue 的 `PushInsert`/`PushDelete` 只在 `timestamp == 0` 时补当前纳秒，不再对负数做处理——负时间戳会被当作比任何正数更旧参与比较。

### 第二步：更新时删除与插入的时间戳错开

`ngt.update` 先 `readyForUpdate(uuid, vec, t)` 校验存在性与向量，再 `delete(uuid, t, true)` 推删除，然后 `t++` 后 `insert(uuid, vec, t, false)` 推插入。插入的时间戳恰好比删除大 1，因此在 `getVector` 的 `newer(its, dts)` 里为真，更新后的对象立即可见。如果 `t == math.MaxInt64`，`t+1` 会回绕成负数、比删除更旧，`update` 因此在开始前就拒绝。

### 第三步：`RangePopInsert` 里对删除时间戳的三种反应

遍历时，若 `loadDVQ(uuid)` 有值且 `newer(dts, idx.timestamp)`，`popIfSame` 把这条插入从 `il` 摘掉；有删除但删除不比插入新（相等或更旧）时直接 `return true`，条目留在 `il` 里等删除被处理；无删除才进快照。三种反应分别对应"已被覆盖"、"并发竞争，等删除落地"、"无竞争"。

### 第四步：`RangePopDelete` 落地后的取消动作

`RangePopDelete` 的回调返回 applied（删除已落实），就把该 uuid 的删除条目弹出，然后 `dts, ok := v.PopDelete(didx.uuid)` 取最新删除时间戳（可能比刚处理的 `didx.timestamp` 新），若 `il` 里仍有该 uuid 且 `newer(dts, iidx.timestamp)`，`popIfSame` 把这条插入摘掉——它已被最新删除覆盖。注意注释：更新的插入必须留下，它要在一轮里压过删除。

### 第五步：`CreateIndex` 删除相的跳过判定

`RangePopDelete(ctx, now, cb)` 回调里，`if _, kts, ok := n.kvs.Get(uuid); ok && kts > dts` 就 `return false` 并记日志。返回 false 让 `RangePopDelete` 只弹出这一条删除而不动其它——因为索引对象比删除更新，旧删除不该移除它。这正是"更新插入 120、删除 100 都留在队库"时，删除相不会误删索引对象的保护。

### 第六步：`CreateIndex` 插入相的跳过判定

`RangePopInsert(ctx, now, cb)` 回调里，`ooid, kts, exists := n.kvs.Get(uuid)`，若 `exists && kts >= timestamp` 就 `return true` 并记日志，跳过这条插入。返回 true 让 `RangePopInsert` 把它弹出——这是一条过期的插入，队列里不该留着；但 kvs 与图都不动。

### 第七步：`Range` 与 `memstore` 的读侧合并

`vqueue.Range` 遍历 `il`，`dts, ok := v.loadDVQ(uuid)`；只有 `!ok || newer(idx.timestamp, dts)` 才调用回调。注意这里的条件包含 `!ok`（无删除）与"插入严格更新"两种，与 `getVector` 中"插入严格更新"一致。`memstore.ListObjectFunc` 先遍历队库中的插入：与 kvs 比较 `ts > kts` 时把 uuid 记进 `dup` 并调回调，再从 kvs 遍历，跳过 `dup` 里已处理的与仍有更新的删除待处理的 uuid。这两处让只读视图与建图使用同一套胜负。

<figure class="wiki-viz" data-viz="vald-ww-matrix" data-kind="matrix-grid" data-title="插入时间戳与删除时间戳大小关系的判定矩阵"></figure>

### 第八步：`DVExists` 与 `IVExists`

`IVExists` 调 `getVector(uuid, false)`，只在插入有效时返回时间戳。`DVExists` 先看 `dc == 0`，再调 `getVector(uuid, true)`，若 `ok` 为 false 且 `dts != 0` 才返回 `dts` 与 true。因此在插入比删除新时 `DVExists` 是 false，只有删除压过插入或只有删除时才为 true。

### 第九步：补副本与纠偏作业里的时间戳

纠偏作业把不存在的 oid 补写到副本时会直接 `Insert` 并带上原对象时间戳；若目标副本已经有更新的对象，插入会被 `CreateIndex` 插入相回调按 `kts >= timestamp` 跳过。纠正时间戳的 `UpdateTimestamp` 走 `memstore.UpdateTimestamp`，按插入/删除队库是否命中、kvs 是否命中，以及三组时间戳的大小分支出十余种组合，`force` 参数可以绕过"必须更新才写"的检查。例如只有 kvs 有记录、时间戳为 100，队库都空，传入 `ts = 150`：函数走 `kv.SetTimestamp` 把 kvs 时间戳抬到 150；若传入 `ts = 80` 且非 force，则返回 `ErrNewerTimestampObjectAlreadyExists`，不修改任何东西。这一层把 newest-wins 从队库内部延伸到了纠偏路径。

### 第十步：同一套比较在不同层的分工

| 位置 | 比较对象 | 相等时 | 结果 |
|---|---|---|---|
| `PushInsert` | 删除队库时间戳 vs 新插入 | 不丢弃 | 删除更新才丢弃插入 |
| `getVector` | 插入 vs 删除队库时间戳 | 视为已删 | 返回存在性 |
| `RangePopInsert` | 删除队库 vs 插入条目 | 保留插入、等删除 | 摘掉已被覆盖的插入 |
| `CreateIndex` 删除相 | kvs 时间戳 vs 删除 | 执行删除 | 索引对象更新才跳过 |
| `CreateIndex` 插入相 | kvs 时间戳 vs 插入 | 跳过插入 | kvs 不旧于插入就丢弃 |
| `memstore.UpdateTimestamp` | 三类时间戳 | 除强制外拒绝 | 决定改写或拒绝 |

<figure class="wiki-viz" data-viz="vald-ww-diff" data-kind="state-diff" data-title="一次过期插入被丢弃前后的 kvs 与队列状态"></figure>

## 一次操作里数据怎么变

设 kvs 里 `u1 → oid 7, ts 200`。现在 `PushInsert("u1", v, 150)` 到来：入口看 `dl` 里无删除（`dc == 0` 短路），不丢弃；`150 > kvs 200` 不成立，但 `PushInsert` 不看 kvs，它照样进了 `il`。`il` 里此时是 `u1@150`，`ic` 加一。

下一次 `CreateIndex` 的插入相：`RangePopInsert` 先过滤——无删除排队，`u1@150` 进快照；回调里 `n.kvs.Get("u1")` 得到 `kts = 200, exists = true`，条件 `exists && kts >= timestamp`（200 ≥ 150）成立，日志记 `skipped insert operation for kvsdb id: u1`，`return true`。`RangePopInsert` 收到 true 就 `popIfSame` 把 `u1@150` 摘掉，`ic` 减一。结果：kvs 仍是 `oid 7, ts 200`，没有 `core.Insert`，没有 oid 变更，`u1@150` 被清理。

再看另一种：kvs 里 `u1 → oid 7, ts 100`，`PushDelete("u1", 130)` 进 `dl`。删除相 `RangePopDelete` 取出 `u1@130`，回调 `kvs.Get` 得 `kts=100`，`100 > 130` 为假，于是 `kvs.Delete("u1")` 返回 `oid 7`，`core.Remove(7)`，`vqProcessedCnt++`，返回 true。`RangePopDelete` 拿到 applied，弹出 `u1@130` 并查 `il` 里有无更旧的 `u1` 插入，有则摘掉。

最后几种结果可以对照：若 `il` 与 `dl` 都有 `u1`，插入 120 删除 100，`getVector` 返回存在性真，删除相则因 kvs 里 120 更新而返回 false，只弹出那条删除；若插入 100 删除 130，读侧返回假，删除相删掉 kvs 与图里的旧 oid；若两者时间戳相等 100，读侧认为已删，插入相在 `RangePopInsert` 阶段就因删除排队而不进快照，`CreateIndex` 也能按删除相完成移除。

更新路径的时间戳变化也值得走一遍：`UpdateWithTime("u1", v2, 100)` 在 `ngt.update` 里先 `delete("u1", 100, true)` 把删除 100 放进 `dl`，再 `t++` 后 `insert("u1", v2, 101, false)` 把插入 101 放进 `il`，两者都成功后返回。读侧 `getVector("u1")` 比较 101 与 100，101 更大，存在性为真，向量是新的 v2；`IVExists` 也返回真。进入 `CreateIndex`，删除相遇到 `u1@100`，查 kvs 得旧对象时间戳 50，`50 > 100` 为假，删除旧 oid；插入相遇到 `u1@101`，kvs 此时已无 `u1`（刚被删除），`exists` 为假，直接 `core.Insert(v2)`，`kvs.Set("u1", 新 oid, 101)`。更新在数据面前表现为"旧 oid 被删、新 oid 被建、时间戳抬到 101"。

这个更新里有一个容易忽略的细节：`delete` 与 `insert` 两步之间没有加锁，另一个并发的 `PushDelete("u1", 200)` 可能插在插入 101 之后到达，也可能在插入 101 之前。若它先到，`PushInsert` 会发现删除 200 比 101 新，于是悄悄丢掉插入 101，最终结果按删除赢，这是正确的；若它后到，`dl` 里会有两条删除，`RangePopDelete` 按时间戳从新到旧处理，先处理 200，成功删除后再处理 100，发现 kvs 里已无记录，于是直接记为已处理。两个顺序都收敛到"u1 被删除"。

收尾时还有一步：`RangePopDelete` 拿到 applied 后，会把 `il` 里比最新删除更旧的插入摘掉——把 101 摘走，`ic` 减一。若此时恰好还有一条 250 的新插入在 `il` 里，`newer(200, 250)` 为假，它不会被误摘，留给下一轮处理。这种"删除落地顺手清理更旧插入"的动作，在 `PushDelete` 与 `PushInsert` 各干一半之外，补上了第三块拼图。

## 关键取舍

**时间戳而非版本向量。** 每个 uuid 只存一个 int64，比较是单条指令，不需要维护版本列表或合并逻辑。代价是要求各写入方的时间戳大体可比较（纳秒时钟或网关生成），时钟不一致时规则仍确定但结果未必符合直觉。

**相等按删除。** `getVector` 用严格大于，所以 `it == dt` 时对读侧表现为不存在；这个选择让"删除"在同时间戳时保守地赢，不会把应当消失的对象留下。

**多处比较各管一段。** `PushInsert` 只看 `dl`，`RangePopInsert` 看 `dl` 与 `now`，`CreateIndex` 回调看 kvs，三层各自只解决看到的那部分竞争；不是一处比较，而是按职责在各层重复检查同一套语义。

## 边界与常见误解

- **"时间戳大就一定是最终值"不完整**。超过本轮 `now` 的条目不会在那一刻被处理，即使它时间戳新的；它作用体现在后续的读取与下一轮建图。
- **"过期插入返回错误"不成立**。`PushInsert` 被删除压住时返回 nil；`CreateIndex` 跳过过期插入返回 true 表示处理完，外部只看到队库少了一条、kvs 不变。
- **"`Range` 与 `GetVector` 一致"需小心**。`Range` 只用 `newer(its, dts)` 来判断是否回调，没有 `getVector` 那种返回 dts 供调用方处理的分支。
- **"删除相与插入相咬合完美"不保证**。`CreateIndex` 注释提到：如果删除相因上下文中途结束，插入相会需要特别的小心，否则 `kvs.Set` 重指向后旧 oid 会成为孤儿；删除相会把这类情况先挡住。
- **"时间戳相同时总按删除赢"只对读侧成立**。`PushInsert` 的入口条件 `newer(dts, timestamp)` 在相等时为假，不会丢弃插入；相等的插入仍会进队库，只是读取时被 `getVector` 判为不存在，并在建图的插入相被跳过。
- **"force 可以绕过一切比较"不准确**。`memstore.UpdateTimestamp` 的 `force` 只绕开"必须更新才写"那一层判断，仍要经过队库与 kvs 的存在性分支，并且队库操作失败时会回滚。
- **"kvs 时间戳只由 `Set` 修改"不完整**。`memstore.UpdateTimestamp` 会通过 `kv.SetTimestamp(uuid, oid, ts)` 直接抬升已索引对象的时间戳，但不改 oid；这类操作常出现在补齐更旧副本后把时间戳对齐到最新对象的场景。

## 源码落点

| 位置 | 符号与职责 |
|---|---|
| `pkg/agent/internal/vqueue/queue.go` 387–389 | `newer` 定义 |
| 同文件 77–110 | `PushInsert`/`PushDelete` 入口比较 |
| 同文件 180–230 | `getVector`、`IVExists`、`DVExists` 的存在性合并 |
| 同文件 232–336 | `RangePopInsert`/`RangePopDelete` 过滤、排序与取消 |
| 同文件 338–353 | `Range` 只回调有效插入 |
| `pkg/agent/core/ngt/service/ngt.go` 1291–1306 | `update` 删除 t 再插入 t+1 |
| 同文件 1500–1695 | `CreateIndex` 回调里的 kvs 时间戳比较 |
| `pkg/agent/internal/memstore/data_manager.go` 148–233 | `UpdateTimestamp` 对三种时间戳的判定 |

## 参考

- [Vald](https://vald.vdaas.org/docs/)
- [Go slices.SortFunc](https://pkg.go.dev/slices#SortFunc)
- 同项目的[vqueue 插入删除双队列](<f35-vqueue-dual-queue.md>)、[Update 的删后插入与副本补齐](<f12-update-delete-then-insert.md>)与[时间戳纠偏](<f30-freshness-timestamp-correction.md>)。

## 与主核 / AI 的关系

主核的增量写入同样可以采用 newest-wins：每条写操作带一个单调时间戳，插入与删除到达时只比较时间戳决定谁留下，不必依赖到达顺序，也不用为每个 uuid 维护复杂版本向量。AI 检索系统更新文档时，同样应让"最新写入"在有并发时胜出，而不是让碰巧最后到达的请求获胜。这个规则的边界也值得借用：相等时谁赢要明确，超出当前批次的写入要留到下一轮再处理，不可在同一批里把新写入与旧删除错配成半套结果。

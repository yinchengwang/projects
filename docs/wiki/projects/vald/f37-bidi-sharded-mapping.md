---
project: vald
feature: bidi-sharded-mapping
title: bidi 双向映射：512 分片的 uuid↔oid 两张表，单把分片锁与时间戳更新
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/internal/kvs/kvs.go
    symbols: [BidiMap, bidi, uoShard, ouShard, ValueStructUo, valueStructOu, New, Get, GetInverse, Set, SetTimestamp, Delete, DeleteInverse, Range, Len, getShardID, slen, mask, maxHashKeyLength]
  - path: pkg/agent/core/ngt/service/ngt.go
    symbols: [createIndexLocked, toSearchResponse, SaveIndex]
  - path: pkg/agent/internal/memstore/data_manager.go
    symbols: [GetObject, Exists, UpdateTimestamp, dropStaleQueued]
---

# bidi 双向映射：512 分片的 uuid↔oid 两张表，单把分片锁与时间戳更新

## 先讲个场景

索引里每个对象都有两个名字：调用方认识的 `uuid` 字符串，和 NGT 内部用的 `oid`（C 层的无符号整数）。写入时 agent 先把向量交给 `core.Insert`，拿回一个 `oid`，然后 `kvs.Set(uuid, oid, timestamp)` 把这个对应关系记下来；搜索时 NGT 返回的是若干 `oid`，`toSearchResponse` 要反查成 `uuid` 才能给调用方；删除时 `kvs.Delete(uuid)` 要同时拿到 `oid` 才能 `core.Remove`。所以一个结构要能**按 uuid 找 oid、按 oid 找 uuid**，而且两条路径都得跟上并发写入。

最直白的做法是用一张 `map[string]uint32` 加一张 `map[uint32]string` 加一把大锁。但 agent 每秒要承受大量 `Get`/`Set`/`Delete`，一个全局锁会让这些完全无关的 uuid 互相排队。bidi 的选择是：把两张表都切成 512 个分片，每个分片自带 `RWMutex`；正向按 uuid 哈希定位分片，反向按 oid 的低 9 位定位分片。这一页讲这套分片里每一格的结构、写与换值的过程，以及 `SetTimestamp` 那句和字面不同的语义。读完可以回答三个问题：为什么写入会拿两把不同的分片锁、为什么换值时还要回头清理旧的反向格、为什么 `SetTimestamp` 在“旧时间戳”上其实不做比较。

## 一句话职责

`BidiMap` 接口用 `uo [512]*uoShard` 保存 `uuid → {oid, timestamp}`、用 `ou [512]*ouShard` 保存 `oid → {uuid, timestamp}`，每个分片各带一把 `RWMutex` 且按缓存行对齐；`Set` 正向写入后同步维护反向条目，`SetTimestamp` 仅在映射仍指向目标值时改两表时间戳，`Delete`/`DeleteInverse` 双向摘除并递减 `Len`，`Range` 在持读锁下拷贝分片快照再并发回调。

## 机制是什么

### 它解决什么

**第一，正反向都要快。** 写入拿新 oid 后要建立 `uuid → oid`；搜索返回 oid 后要反查 `oid → uuid`；删除要么给定 uuid 查 oid，要么给定 oid 查 uuid。两张表各自 `map` 实现，两条路径都是一次哈希查找加一次读锁。

**第二，分片降低锁竞争。** 正向按 `getShardID(key)` 定位，反向按 `val & mask` 定位。两个不同 uuid 落在不同分片时，它们的写入互不阻塞，互不触碰对方的锁；同一分片内才排队。512 个分片把全局锁拆成 512 把，读用 `RLock` 允许多个读者并发。

**第三，缓存行对齐减少伪共享。** `uoShard` 与 `ouShard` 末尾都有 `_ cpu.CacheLinePad`，让每个分片的互斥量独占缓存行，相邻分片的锁不在同一条缓存行上抖动。这个细节只在 `golang.org/x/sys/cpu` 支持的平台上生效。

### 它不解决什么

- **不保证两表始终一致**。`Set` 先写正向、解锁，再写反向，中间有窗口；若并发 `Delete` 在正向写完、反向写前把这条删掉，反向表可能残留一条。`Set` 的恢复依靠后续 `Set` 时的旧反向清理。
- **不做时间戳胜负比较**。`SetTimestamp` 只看映射是否指向目标值，不比时间戳大小；`memstore.UpdateTimestamp` 才在调用前按三处时间戳判断。
- **不持久化**。整个 bidi 在内存，落盘由 `SaveIndex` 从 `Range` 取当前映射写盘。
- **不追踪 oid 复用**。NGT 的 oid 可能在 Remove 后被再次分配，两表按当前映射更新，旧映射的清理时机落在 `Set` 与 `Delete` 上。

### 上下游是谁

- **上游**：`ngt.createIndexLocked` 在 `core.Insert` 后调 `n.kvs.Set(uuid, uint32(oid), timestamp)`，在删除相调 `n.kvs.Delete(uuid)`；`toSearchResponse` 用 `n.kvs.GetInverse(d.ID)` 把 oid 变回 uuid。
- **下游**：`memstore.Exists`/`GetObject` 的组合视图同时读 kvs 与队库；`memstore.UpdateTimestamp` 写 kvs 的时间戳；`dropStaleQueued` 回滚被并发修改的队列条目。
- **邻居**：`SaveIndex` 通过 `Range` 取 kvs 全量写盘；`genuine` 之类的 map 概念在这里是分片 map 的集合，一个 `bidi` 实例持有两套 512 片。

## 数据结构长什么样

### `bidi` 的两个分片数组与计数器

```go
type bidi struct {
    ou          [slen]*ouShard
    uo          [slen]*uoShard
    concurrency int
    l           uint64
}
```

`slen = 512`，`mask = 0x1FF`（即 511），`maxHashKeyLength = slen / 2 = 256`。`ou` 是反向分片数组（键为 `uint32` 的 oid），`uo` 是正向分片数组（键为 `string` 的 uuid）。`New` 一次性 `make([]ouShard, slen)` 与 `make([]uoShard, slen)`，再把每个元素的地址填进两个指针数组。`concurrency` 是 `Range` 允许的并发数，`l` 是原子计数器：只在正向条目从无到有时加一，在 `Delete`/`DeleteInverse` 时减一，`Len()` 读它。

### 分片结构与值结构

```go
type uoShard struct { m map[string]ValueStructUo; mu sync.RWMutex; _ cpu.CacheLinePad }
type ouShard struct { m map[uint32]valueStructOu; mu sync.RWMutex; _ cpu.CacheLinePad }
type ValueStructUo struct { value uint32; timestamp int64 }
type valueStructOu struct { value string; timestamp int64 }
```

正向分片的 `ValueStructUo` 存 oid 与时间戳；反向分片的 `valueStructOu` 存 uuid 与时间戳。两边都保留时间戳，因此按任一方向查都能拿到"这个映射是何时建立的"；`SetTimestamp` 会把两个方向的时间戳一并更新。注意 `map` 是懒分配的：分片的 `m` 初始为 nil，`Set` 里发现为 nil 才 `make`。

### 分片定位：`getShardID` 与 `val & mask`

正向分片用 `getShardID(key string) uint64`：`len(key) > maxHashKeyLength` 时对前 256 字节做哈希，否则对整个字符串哈希，结果都 `& mask`。反向分片直接 `b.ou[val&mask]`，用 oid 的低 9 位决定落在哪个分片。两个方向的分片编号没有相关性——同一个对象的正向分片与反向分片编号可以完全不同。这是理解"为什么一次 `Set` 要先后拿两把不同的锁"的前提。

### `Len` 与 `Range`

`Len()` 对 `b.l` 做原子读。`Range(ctx, f)` 用 `errgroup.New(ctx)`，并发数超过 0 时 `SetLimit(b.concurrency)`；对每个 `uo` 分片起一个 goroutine，先 `RLock`、把该片所有条目复制到本地 `snapshot` 切片，再 `RUnlock`，然后逐条回调 `f(e.key, e.val.value, e.val.timestamp)`；`f` 返回 false 或 ctx 结束时该分片的遍历提前结束。快照的做法让回调执行期间不再持有分片锁，避免回调里再操作 kvs 时死锁。

### 两套表之间的关系与不变量

两张表各自独立寻址，但内容是同一批映射的两面：对任何一个对象，正向格 `uo[getShardID(uuid)].m[uuid]` 与反向格 `ou[oid&mask].m[oid]` 都应指向彼此。代码并不用一把全局锁去保证这条不变量，而是在写得当时逐格维持它：`Set` 先更新正向，再删除旧 oid 对应的反向格，最后写入新 oid 的反向格；`Delete` 先删正向，再确认反向格仍指向这个 uuid 才删；`SetTimestamp` 在正向与反向都确认身份后才改时间戳。分片只影响哪两把锁被用到，不改变这套步骤的顺序。此外，`l` 只在正向条目数变化时增减，所以 `Len()` 读到的数不代表反向条目的条数，在并发窗口里两表条数可能短暂不等。分片里的 map 还可能残留无用的桶，删除只是逻辑删除，空间回收依赖 Go 的垃圾回收，不在此处做压缩。

<figure class="wiki-viz" data-viz="vald-bidi-layout" data-kind="struct-layout" data-title="bidi 里 uoShard 与 ouShard 双向分片的结构布局"></figure>

## 怎么实现的

### 第一步：`New` 一次性布局

```go
b := &bidi{l: 0, concurrency: 0}
for _, opt := range append(defaultOptions, opts...) { opt(b) }
ouBuf := make([]ouShard, slen)
uoBuf := make([]uoShard, slen)
for i := range slen { b.ou[i] = &ouBuf[i]; b.uo[i] = &uoBuf[i] }
return b
```

`bidi` 本身不含数据，所有的 map 都在后续 `Set` 时懒初始化到分片里。`concurrency` 默认 0 表示 `Range` 不设上限。由于分片是切片上连续分配的，`CacheLinePad` 让相邻分片在缓存行上不共享。

### 第二步：`Get` 与 `GetInverse` 的读路径

`Get(key)`：`b.uo[getShardID(key)].mu.RLock()` → `vs, ok := s.m[key]` → `RUnlock()`；`ok` 为假返回 `0, 0, false`，否则返回 `vs.value, vs.timestamp, true`。`GetInverse(val)`：`b.ou[val&mask].mu.RLock()` → `s.m[val]` → `RUnlock()`，返回 `vs.value, vs.timestamp, true`。两条路径都只持读锁、只查一个分片。

### 第三步：`Set`——先正向，再旧反向清理，最后新反向

`Set(key, val, ts)` 先拿 `uo := b.uo[getShardID(key)]`，`uo.mu.Lock()`，`uo.m` 为 nil 时 `make(map[string]ValueStructUo)`；记下 `vs, loaded := uo.m[key]`，写 `uo.m[key] = ValueStructUo{val, ts}`，然后 `uo.mu.Unlock()`。**如果 `loaded` 为真且 `vs.value != val`**，说明同一个 uuid 换了 oid：拿 `oldOu := b.ou[vs.value&mask]`，加锁，确认 `oldOu.m[vs.value]` 的 `value == key` 才 `delete(oldOu.m, vs.value)`，解锁。若 `loaded` 为假则 `atomic.AddUint64(&b.l, 1)`。最后拿 `ou := b.ou[val&mask]`，加锁，写 `ou.m[val] = valueStructOu{key, ts}`，解锁。

### 第四步：`Delete` 与 `DeleteInverse`

`Delete(key)` 先锁 `uo` 片，`vs, ok := uo.m[key]`，`ok` 就 `delete(uo.m, key)`，解锁；再 `val = vs.value`，若 `ok` 则锁 `b.ou[val&mask]`，确认 `cur.value == key` 才 `delete(ou.m, val)`，解锁并 `AddUint64(&b.l, ^uint64(0))` 减计数。`DeleteInverse(val)` 对称：先锁 `ou` 片按 val 删，拿到 `key` 后锁 `uo` 片，确认指向 val 才删，最后减计数。两条删除路径都先改自己那侧的表，再去另一侧确认身份后删除——因此两个方向并发删同一条时不会重复计数。

### 第五步：`SetTimestamp` 的语义与名字的偏差

```go
func (b *bidi) SetTimestamp(key string, val uint32, ts int64) bool {
    uo := b.uo[getShardID(key)]
    uo.mu.Lock()
    vs, ok := uo.m[key]
    if !ok || vs.value != val { uo.mu.Unlock(); return false }
    uo.m[key] = ValueStructUo{value: val, timestamp: ts}
    uo.mu.Unlock()
    ou := b.ou[val&mask]
    ou.mu.Lock()
    ovs, ok := ou.m[val]
    if ok && ovs.value == key { ou.m[val] = valueStructOu{value: key, timestamp: ts} }
    ou.mu.Unlock()
    return true
}
```

名字叫 `SetTimestamp`，但代码里**没有任何"ts 与旧时间戳比较"的语句**。它做的是"如果 key 仍映射到 val，就把两侧时间戳改成 ts"。注释也写明：与 `Set` 不同，它从不复活被并发 `Delete` 移除的映射，也不覆盖被并发 `Set` 重新指向的映射。时间戳新旧由调用方保证——`memstore.UpdateTimestamp` 在调用前会比较 `kts`、`its`、`dts`。反向侧的更新还要再确认 `ovs.value == key`，因为并发 `DeleteInverse` 可能已经把反向格挪走。

### 第六步：`Len` 与计数漂移

`b.l` 只在正向条目从无到有（`Set` 的 `!loaded`）时加一，在 `Delete`/`DeleteInverse` 成功时减一。`DeleteInverse(val)` 走的是按反向格查到的 `key` 去删正向，也会减一。注意 `Set` 里对已存在 key 换 oid 不加减，对新增 key 才加。由于两个方向的计数共用同一个 `l`，`Len()` 读到的数反映的是正向条目数，与 `oo` 反向表的条目数未必逐刻相等——并发时段内两表可能短暂不一致。

### 第七步：`Range` 的快照与并发

`Range` 对分片数组逐个起 goroutine，每片先持读锁把 `m` 里的 `(k, v)` 复制到本地 `snapshot`，释放读锁后再遍历快照逐条回调。这样即使回调很长，也不会阻塞该分片的写者。`errgroup` 收集各分片回调返回的错误；`f` 返回 false 时该分片提前结束，不影响其它分片。若想限制并发，可用 `WithConcurrency` 设置 `b.concurrency`。

<figure class="wiki-viz" data-viz="vald-bidi-set-flow" data-kind="step-machine" data-title="Set 写入正反两张表并带时间戳的推进"></figure>

### 第八步：事故窗口与一致性策略

`Set` 中正向解锁与反向解锁之间不是原子的：若此刻有另一个 `Delete(key)` 拿到正向分片锁，它会删掉刚写的正向条目，再查反向表时若旧 oid 仍在、值仍是 key 就删掉旧的；随后 `Set` 执行到最后一步，把新 oid 的反向条目写进去——留下一条没有正向对应的反向孤儿。读取方 `GetInverse` 就会看到这个 oid 对应的 uuid，虽然它已从 `Get` 里消失。反过来，若 `Delete` 先锁住旧 oid 反向片并删掉旧条，`Set` 的旧清理这一步会发现 `cur` 已不存在，跳过删除；最后它仍会写入新 oid 的反向条目。这两种交错都需要靠后续的 `Set`/`Delete` 的**身份确认**逐步收敛，而不是靠锁的互相排斥。`cur.value == key` 这个检查就是这类收敛的核心：它让清理只发生"确认指向自己"的格子上。

### 第九步：并发 `Set` 与 `Delete` 的交错里靠什么收敛

`memstore.UpdateTimestamp` 与 `CreateIndex` 的调用方都依赖 `SetTimestamp` 返回的布尔值：`false` 表示"没改，交给调用方重新看状态"——例如 `kv.SetTimestamp` 失败时 `memstore.UpdateTimestamp` 递归回到 `UpdateTimestamp` 重新读一遍再决定。

### 第十步：`getShardID` 的截断与边界

`getShardID` 对超过 256 字节的 key 只对前 256 字节做哈希；两个前 256 字节相同的 uuid 会落进同一个分片，但 map 的键仍是完整 `string`，因此它们不会互相覆盖，只会共享同一把锁与同一个桶。这是刻意的取舍：哈希长串代价高，而长 uuid 极少见；分片数 `slen = 512` 也是硬编码，注释里留有 `4096` 被注释掉的旧值。`mask = 0x1FF` 与 `slen - 1` 一致，改 `slen` 时必须同步改 `mask`，否则取模会出界或漏掉高位。

<figure class="wiki-viz" data-viz="vald-bidi-ts-flow" data-kind="flow-chart" data-title="SetTimestamp 的四个分叉：正向命中、正向不符、反向命中、反向被改"></figure>

## 一次操作里数据怎么变

设正向分片 `uo[17]` 里 `u1 → {7, 100}`，反向 `ou[7]` 里 `7 → {u1, 100}`。此时 `Set("u1", 8, 200)`：

1. 锁 `uo[17]`；查 `u1` 得 `vs = {7, 100}, loaded = true`；写 `uo[17].m[u1] = {8, 200}`；解锁。正向表里 `u1` 已指向 8。
2. 因 `loaded` 为真且 `vs.value=7 != 8`，锁 `ou[7]`；查 `ou[7].m[7]` 得 `cur = {u1, 100}`，其 `value == "u1"`；`delete(ou[7].m, 7)`；解锁。此时 `ou[7]` 空，`ou[8]` 尚未写入。
3. 锁 `ou[8]`；`ou[8].m[8] = {u1, 200}`；解锁。最终：`Get("u1")` 返回 `(8, 200, true)`；`GetInverse(8)` 返回 `("u1", 200, true)`；`GetInverse(7)` 返回 `("", 0, false)`。`b.l` 在第一步 `loaded` 为真时未加，故仍为 1。

对比 `Set("u1", 9, 250)`：再走一遍同样的四步，`ou[8]` 里那条因 `cur.value == "u1"` 被删，`ou[9]` 写入 `{"u1", 250}`。

再看 `SetTimestamp("u1", 9, 300)`：锁 `uo[17]`，`vs.value == 9` 为真，写 `{9, 300}`；解锁；锁 `ou[9]`，`ovs.value == "u1"` 为真，写 `{"u1", 300}`；返回 true。两个方向的时间戳都变成 300。若此时并发 `Delete("u1")` 已删掉正向条目，`SetTimestamp` 在锁后读到 `!ok`，直接返回 false，反向条目保持原样且不会被创建。

再看分片定位对结果的影响。`getShardID("u1")` 与 `getShardID("u2")` 若都等于 17（哈希碰撞到同一片），则 `Set("u1", …)` 与 `Set("u2", …)` 在第一步就争同一把 `uo[17]` 锁，串行执行；而它们的反向分片 `ou[7]`、`ou[8]` 往往落在不同编号，第二步互不阻塞。反过来说，两个拥有相邻 oid（低 9 位相同）的不同对象的反向写入会挤在同一片，正向却不在同一片。分片策略让任何一次完整 `Set` 都不只触碰一把锁，锁顺序也不固定，因此代码里从不嵌套持有两把分片锁——每次都是拿一把、做完、放掉。

再看 `Delete` 的一轮：`Delete("u2")` 先锁 `uo[getShardID(u2)]`，读到 `vs.value = 8` 后删除正向条目并解锁，接着锁 `ou[8 & 511]`，确认 `cur.value == "u2"` 才删掉反向条目，同时 `b.l` 减一。若此时另一条 `Set("u2", 9, 400)` 正跑到正向写完、还没写反向新条目那一步，删除方可能删掉正向、按 8 找到反向格，但该格已因前一次换值被清理或不存在，于是跳过；之后 `Set` 执行到写 `ou[9]`，留下一格孤立的反向条目。下一轮对 `u2` 的 `Set` 会先写正向 `{9, …}`，再检查旧 oid 8 的反向格（空的）跳过删除，最后写 `ou[9]` 覆盖那条孤立条目，于是收敛。整个过程中每次清理都先确认 `cur.value` 是否等于自己，避免误删另一个 key 刚占用的 oid 格。

再补一个 `GetInverse` 的读数：`GetInverse(8)` 在第一步之后、第二步之前读到的是 `("u1", 100, true)`，因为反向格尚未被删；在第三步之后读到的则是 `("u1", 200, true)`；而 `GetInverse(7)` 在第二步之后返回假。这三个读数反映出 `Set` 并不是一个对外原子可见的操作：两个方向的读者可能在同一个 `Set` 的中间时刻各自看到不同的状态。

## 关键取舍

**分片而非全局锁。** 512 把读写锁把无关 uuid 的写入并行化；代价是每个分片额外 64 字节缓存行对齐与更大的固定开销，小数据集里这种开销相对明显。分片数在编译期由 `slen` 固定，不按核数或负载自适应。

**两份数据而非一份索引表。** 反向表让 oid 到 uuid 的查询是 O(1) 而不是扫描全表；代价是写入要维护两处，且两表之间存在不一致窗口，读取方必须容忍。

**身份确认而非强一致。** `cur.value == key` 这样的检查让并发删除与替换不会误删别人的格子，换来的是偶发的临时不一致要由后续操作收敛，而不是一次事务保证。

**`SetTimestamp` 不做比较。** 名字暗示它负责时间戳的推进，实际只负责"在映射仍存在且指向目标时改写"，把新旧判断留给调用方。这样它可以在更正时间戳时被安全调用，不必复制一套胜负逻辑。

## 边界与常见误解

- **`SetTimestamp` 不比较时间戳。** 源码注释说它"只在 key 仍映射到 val 时改时间戳并回报是否改了"，没有 `if ts < current` 的守卫；"旧时间戳不改"是 `memstore.UpdateTimestamp` 与 `CreateIndex` 回调做的判断，不是 `SetTimestamp` 自己的。
- **`Set` 无条件覆盖。** 它不与已有条目的时间戳比较，同一 key 重复 `Set` 都会改写；这也是为什么调用链上需要 `CreateIndex` 在调用前检查 `kvs.Get` 与时间戳的关系。
- **两个方向在同一个锁下不对等。** 一次 `Set` 先拿正向锁、释放、再拿旧反向锁、再拿新反向锁——是三次独立的锁段，不是一个临界区。因此对"中间窗口"并发读，`Get` 与 `GetInverse` 可能看到不一致的结果，这是设计取舍而非 bug。
- **分片编号不相关。** `getShardID(key)` 与 `val & mask` 是两套独立映射，正反分片编号相同纯属巧合；不要按编号假设某个分片只存一一对应的条目。
- **`Range` 给出的是快照。** 回调期间其它写者可以继续 `Set`/`Delete`，回调使用的仍是开始时的快照。
- **`Set` 不会清掉别的 uuid 的正向条目。** 当同一 oid 被分配给另一个 uuid 时，`Set` 只覆盖反向格；被挤掉的正向条目要靠后续 `Delete` 或覆写才会离开，因此反向格与正向格可以暂时各说各话。
- **`SetTimestamp` 只保证正向条目被改写。** 返回 true 仅代表正向的 `key → val` 改写成功；反向格若恰好指向别的 key 就不会被改，此时两表时间戳暂时不同步。
- **`DeleteInverse` 与 `Delete` 并发可能重复计数一次。** 两边都从自己那侧查到同一映射后，都尝试 `AddUint64(&b.l, ^uint64(0))`；`l` 的原子减法不设为不下溢，只是两方先后时读到的数会多减一次，再次 `Set` 新 key 会补回。

## 源码落点

| 位置 | 符号与职责 |
|---|---|
| `pkg/agent/internal/kvs/kvs.go` 30–40 | `BidiMap` 接口 |
| 同文件 42–69 | `valueStructOu`、`ValueStructUo`、`ouShard`、`uoShard`、`bidi` 结构体 |
| 同文件 71–99 | `slen`/`mask` 常量、`New` 分片分配 |
| 同文件 101–126 | `Get`、`GetInverse` 读路径 |
| 同文件 128–183 | `Set`、`SetTimestamp` 写路径 |
| 同文件 185–231 | `Delete`、`DeleteInverse` 双向删除 |
| 同文件 233–275 | `Range` 快照与并发遍历 |
| 同文件 277–294 | `Len`、`Close`、`getShardID` |
| `pkg/agent/core/ngt/service/ngt.go` 1584–1666、2421 | `CreateIndex` 回调里 `kvs.Set`/`kvs.Delete`、搜索反查 `GetInverse` |

## 参考

- [Vald](https://vald.vdaas.org/docs/)
- [Go sync.RWMutex](https://pkg.go.dev/sync#RWMutex)
- [Go map](https://pkg.go.dev/builtin#map)
- 同项目的[newest-wins 时间戳判定](<f36-newest-wins-timestamp.md>)、[vqueue 插入删除双队列](<f35-vqueue-dual-queue.md>)与[SearchByID 回退到向量检索](<f11-search-by-id-fallback.md>)。

## 与主核 / AI 的关系

主核的向量索引同样需要 uuid 与内部编号的双向查找，本文的两个取舍可以直接借用：把两张反向表切成带独立读写锁的分片，以降低无关写入的锁竞争；反向表让搜索结果 id 到文档 id 的映射是常数时间。区别在于，主核若要求写时强一致，需要在两表之间加一个原子提交协议，而不是像这里这样用身份确认在并发窗口里兜底。AI 检索系统把向量写入与文档元数据写入分开时，也可借鉴"正向写先落、反向条目附时间戳、时间戳更新仅改存在的映射"这套模式，并注意"不在映射中的旧 key 不会被复活"的语义对幂等重试的意义。

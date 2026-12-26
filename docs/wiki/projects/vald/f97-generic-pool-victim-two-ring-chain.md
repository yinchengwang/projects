---
project: vald
feature: generic-pool-victim-two-ring-chain
title: "泛型对象池的两轮缓存：private 槽、无锁环形队列、GC 时整轮降级为 victim"
page_type: feature
schema_version: 2
refs:
  - path: internal/sync/pool.go
    symbols: [noCopy, poolHeader, allPoolsMu, allPoolsHead, oldPoolsHead, Lock, Unlock, init, registerPool, poolCleanup, runtimeRegisterPoolCleanup, stdPoolCleanup]
  - path: internal/sync/pool_fast.go
    symbols: [poolLocalPadSize, Pool, New, header, poolLocalInternal, poolLocal, Put, Get, getSlow]
  - path: internal/sync/poolqueue.go
    symbols: [dequeueBits, dequeueMask, dequeueLimitDivisor, dequeueLimit, poolChainInitSize, poolChainGrowthFactor, poolSlotEmpty, poolSlotOccupied, poolSlot, poolDequeue, poolChain, poolChainElt, cap32, unpack, pack, pushHead, popHead, popTail, takeSlot, pushHeadGrow]
  - path: internal/sync/pool_race_hooks.go
    symbols: [poolRaceEnabled, poolRaceAcquire, poolRaceRelease]
  - path: internal/sync/pool_no_race_hooks.go
    symbols: [poolRaceEnabled, poolRaceAcquire, poolRaceRelease]
---

# 泛型对象池的两轮缓存：private 槽、无锁环形队列、GC 时整轮降级为 victim

## 先讲个场景

一个高频分配的对象（缓冲区、临时切片、解析器）如果每次都从堆上申请，GC 压力会明显上升。标准库的 `sync.Pool` 解决这件事，但它是为 `interface{}` 设计的：存取都要装箱，泛型化以后还要付接口转换的代价。

Vald 的实现是**泛型版的同类算法**：`Pool[T]` 用四个层次存放对象——每个 P（处理器）一个 private 槽、一个可增长的无锁环形队列、其他 P 的队列尾部、以及一轮 GC 之前的旧缓存（victim）。它的关键设计在于「什么时候丢掉」：不是随手淘汰，而是**借助 GC 的两轮节奏让对象自然老化**。


这类对象池在向量检索服务里出现得很频繁：每次查询都要分配距离缓冲区、候选列表、结果切片，而这些对象的生命周期极短。用 `sync.Pool` 会因为「装箱 + 类型断言」额外付一份代价，这正是泛型版本存在的理由。

对象池的价值不在「省一次分配」，而在「让热路径不触碰垃圾收集器」。这一点决定了它的评价标准：命中率高不高、命中之后还要不要做原子操作、以及一次 GC 会把多少缓存清掉。
## 一句话职责

`Pool[T]` 有 `New func() T` 与一个 `poolHeader` 两个字段。`Put` 先取当前 P 的 `poolLocal`，private 槽空就放进 private，否则 `pushHead` 到该 P 的 `poolChain`。`Get` 先看 private，再 `popHead`，都没有则 `getSlow` 去偷别的 P 的队列尾，最后才看 victim 与 `New`。`poolQueue` 那组类型（`poolDequeue` 与 `poolChain`）是这个池的无锁队列实现；`pool.go` 负责把池挂进运行时的那条清理链。

## 机制是什么

### private 槽是「每个 P 一个格子」，不是队列

`poolLocalInternal[T]` 只有三项：`shared poolChain[T]`、`private T`、`privateSet bool`。`Put` 的逻辑是「private 空就占用，非空才入队」；`Get` 对称——private 有值就取走并清空标志，否则从队列头部取。

这条设计把「同一个 P 上最热的那一次存取」变成**两次普通内存访问**：不需要原子操作、不需要 CAS、不需要链表遍历。代价是每个 P 只能存一个对象，第二个对象必须进队列。

`poolLocal[T]` 在内部结构之后**加了 96 字节的填充**（`poolLocalPadSize = 96`），注释说明目的是让「指针、map、标量三种常见实例化」都把结构对齐到**恰好 128 字节的步长**——即「按 2 的幂次数位移索引，且零伪共享」。这条填充不是防御性的，而是布局计算的结果。

<figure class="wiki-viz" data-viz="vald-f97-pool-three-tiers" data-kind="layer-graph" data-title="四层存储：private 槽、本 P 队列、他 P 队列、victim 轮"></figure>

### 队列是「单生产者多消费者的环形缓冲」，满了就换更大的环

`poolDequeue[T]` 由 `vals []poolSlot[T]` 与 `headTail atomic.Uint64` 两个字段构成。`headTail` 打包两个 32 位索引：**高 32 位是 head、低 32 位是 tail**。`unpack` 用 `>> dequeueBits` 与 `& dequeueMask` 取出两者，`pack` 用 `<< dequeueBits | (tail & dequeueMask)` 拼回。

队列满的判据是一个环绕比较：`(tail+n)&dequeueMask == head`。这里 `n` 是容量（`cap32()`），而 `& dequeueMask` 让 tail 加上整圈后**绕回 head 的位置**——满与空用「head 是否追上绕圈后的 tail」区分。

每个槽有一个 `state uint32`（`poolSlotEmpty = 0` / `poolSlotOccupied = 1`）。`pushHead` 在写入前先 `atomic.LoadUint32(&slot.state)`，不是 empty 就返回 `false`——注释写明这是「确保并发的 popTail 已经把这个槽清干净」。写入本身是普通赋值，注释解释为什么不需要原子：「单生产者写槽，下面的 `headTail.Add` 提供释放屏障」；`Add(1 << dequeueBits)` 就是把 head 前进一格。

`popTail` 用 `CAS` 前移 tail，然后在取走值之后 **`atomic.StoreUint32(&slot.state, poolSlotEmpty)`**——注释点明「原子释放与 pushHead 里的 `atomic.LoadUint32` 同步」。`popHead` 则用**普通赋值**把 `slot.state` 置空，理由同样在注释里：「P 的所有者是唯一生产者，普通存储释放这个槽，省掉 LOCK 开销」。

**同一次清空，两条路径用了两种写法**，把所有权的判断写在了代码里：head 侧的所有权是独占的，tail 侧则是跨 P 竞争。

<figure class="wiki-viz" data-viz="vald-f97-pool-ring-slot-states" data-kind="state-diff" data-title="槽的四种状态迁移：空、写入中、占用、被两端分别清空"></figure>

## 数据结构长什么样

这四个常量之间有一个隐含约束：`dequeueMask` 的位宽必须与 `dequeueBits` 一致，而 `dequeueLimit` 必须严格小于 `1<<(dequeueBits-1)`。前者决定拆包的写法，后者决定「满」判据的环绕比较是否歧义——两条都被写成常量表达式，改动一处就得同时改另一处。

### 环形缓冲的四个常量

| 常量 | 值 | 用途 |
|---|---|---|
| `dequeueBits` | `32` | head 与 tail 各占 32 位 |
| `dequeueMask` | `1<<32 - 1` | 取单侧索引的掩码 |
| `dequeueLimitDivisor` | `4` | 单个环的上限是索引空间的四分之一 |
| `dequeueLimit` | `(1<<32) / 4 = 1<<30` | 单个环的元素上限 |

为什么环的上限是索引空间的四分之一？`pushHead` 与 `popTail` 都要做「tail 加容量后绕回」的比较，而容量必须严格小于索引空间的一半才能保证「满」与「空」不会被同一个 `headTail` 值表示。取四分之一比一半更保守，也给「同一时刻 head 与 tail 的差值」留出宽裕的环绕余地。

`poolChain[T]` 是「可变长的队列」：`head *poolChainElt[T]` 是当前可写的环，`tail atomic.Pointer[poolChainElt[T]]` 是其他 P 偷取时用的尾部。每个 `poolChainElt[T]` 内嵌一个 `poolDequeue[T]` 并带上 `next`/`prev` 两个原子指针，构成**双向链表**。

链的成长在 `pushHeadGrow` 里：当前环满（或还没有环）就新建一个，容量是 `min(len(d.vals)*poolChainGrowthFactor, dequeueLimit)`——从 `poolChainInitSize = 8` 起步、每次加倍、封顶 `1<<30`。新环挂到 `head` 之前，旧环的 `next` 指向新环、新环的 `prev` 指向旧环。


`poolChainElt[T]` 内嵌（而不是指针引用）`poolDequeue[T]`，于是「环」与「链节」是同一块内存：拿到链节就等于拿到环。这省掉一次间接寻址，也让 `pushHead` 可以直接在 `c.head` 上调 `d.pushHead` 而不必先解引用。
### header 只有两个普通指针加两个原子指针

`poolHeader` 的字段是 `local unsafe.Pointer`、`victim unsafe.Pointer`、`allNext atomic.Pointer[poolHeader]`、`oldNext atomic.Pointer[poolHeader]`，还有 `localSize`/`victimSize` 两个 `uintptr`、一个 `inAll atomic.Bool` 与一个 `noCopy`。

注释写明了为什么用 `unsafe.Pointer` 而不是 `[]poolLocal[T]`：「与运行时的 STW `poolCleanup` 共享 GC 管理的本地与 victim 数组，与 `T` 及构建模式无关」。于是这个 pool 的表头是**类型无关的**——它可以被挂进一条全局链表，而链表本身不需要知道元素类型。

`noCopy` 提供一对空的 `Lock`/`Unlock`，注释说明用途：「给 vet 的 copylocks 检查器看」。这是 Go 生态里让静态检查器识别「此结构不可复制」的通行手法，运行期没有作用。

<figure class="wiki-viz" data-viz="vald-f97-pool-header-global-chain" data-kind="flow-chart" data-title="两条全局链表与一次 STW 轮转的顺序"></figure>


`poolChain` 的 `head` 是普通指针而非原子指针，这也不是疏漏：`pushHead` 只由「当前 P 的所有者」调用，而 P 的归属在同一时刻唯一；`tail` 则可能被任意其他 P 读，所以必须是原子指针。**同一结构里两个对称字段一个是普通指针、一个是原子指针**，这个不对称正是所有权不对称的直接投影。
## 怎么实现的


`popHead` 与 `popTail` 都用 `CompareAndSwap` 推进索引，但两者 CAS 的字段位置不同：前者改的是 `head`（高 32 位），后者改的是 `tail`（低 32 位）。由于 `headTail` 是单一 64 位原子量，一次 CAS 同时「检查」了两端——这正是单字打包的意义：不用两个原子量就能保证两端视图一致。
### `Put`/`Get` 都先 pin 住当前 P

两个方法的第一步都是 `runtimeProcPin()` 拿到 `pid`，最后一步都是 `runtimeProcUnpin()`。这中间的所有操作都假定「当前 goroutine 不会被调度到别的 P 上」，因此 per-P 的 `poolLocal` 是安全的。

取 local 的方法是 `indexLocal[T](locals, pid)`，但前置条件写得很清楚：`if uintptr(pid) < s`（`s` 是 `localSize` 的原子读）才走这条路，否则调 `pinSlow`。`pinSlow` 会补齐或重建 local 数组，然后返回该 P 的槽。

`Get` 的 `getSlow(pid)` 是真正的「偷」：先按 `(pid+i+1)%size` 挨个遍历其他 P，每个都 `popTail`——从**尾部**取。这与自己取 `popHead` 形成对照：**所有 P 都从头部取自己的、从尾部取别人的**，于是两端的竞争模式不同，`popHead` 可以是普通存储而 `popTail` 必须原子。

偷完一轮才看 victim：`size = victimSize`、`locals = victim`，同样按 `(pid+i+1)%size` 遍历。这条顺序（先主缓存再旧缓存）在注释里写明：「让对象在经过 GC 后能老化掉」。

### 清理链是「挂在运行时的单一钩子上」

`pool.go` 的 `init()` 调 `runtimeRegisterPoolCleanup(poolCleanup)`，而后者通过 `//go:linkname` 指向标准库的 `sync.runtime_registerPoolCleanup`。注释说明这一步的动机：「运行时只存一个全局 hook，所以标准库的 `sync.Pool` 清理必须在这里一起链上」。

于是 `poolCleanup` 的第一句是 `stdPoolCleanup()`——先把标准库的清理跑一遍。然后两轮循环：第一轮把 `oldPoolsHead` 上的记录全部**清空 victim**（`atomic.StorePointer(&h.victim, nil)` 与 `victimSize = 0`），第二轮把 `allPoolsHead` 上的记录**把 local 挪成 victim**（`victim = local`、`victimSize = localSize`，然后清空 local），并把它们挂到 `oldPoolsHead`。

这就是两轮节奏：**第一次 GC 后对象进 victim，第二次 GC 后对象被真正丢弃**。于是「一个对象最多活两轮 GC」这件事不是靠计时器，而是靠 GC 自己的节拍。

注意 `poolCleanup` 里的所有访问都走 `sync/atomic`，注释给的理由是「让 race 检测器在 `runtime.GC()` 与 mutator 之间观察到原子同步」——即便在 STW 期间理论上没有并发。

### race 构建下额外补一对 acquire/release

`pool_race_hooks.go` 与 `pool_no_race_hooks.go` 是同一文件的两个 `//go:build` 分支：前者 `poolRaceEnabled = true` 并调 `runtime.RaceAcquire`/`RaceRelease`，后者把两个函数实现成空。`Put` 与 `Get` 里三处 `if poolRaceEnabled` 都调这两函数，参数是 `&l.privateSet` 的地址。

注释解释了为什么需要它们：「只有 shard 的固定所有者访问它的 private 槽与队列头；运行时不会把同一个 P 上的 goroutine 交接报告给 race 检测器。用 shard 的 `privateSet` 地址作为事件键，包括 GC 已把它移到 victim 缓存之后」。

也就是说：**这段代码的并发正确性依赖「同一 P 上的 goroutine 交接不被 race 检测器看见」这一事实**，而 race 构建下这种「看不见」会让检测器误报，于是显式补一对 acquire/release 来同步。非 race 构建下这两次调用是空操作，零开销。

## 一次操作里数据怎么变

第三组场景是「偷取失败」。设系统只有一颗 P、队列为空：`getSlow` 的第一轮遍历只包含自己，`popTail` 返回 `false`；第二轮 `victimSize` 为 0，直接返回零值。于是 `Get` 一路走到 `New`——三条路径（private、队列、偷取）全部落空时才会分配新对象，这条顺序保证了 New 是最少被调用的那个。

设 P0 第一次 `Put(x)`。`pid = 0`，`localSize` 为 1（`pinSlow` 已补齐），拿到 P0 的 `poolLocal`；`privateSet == false`，于是 `l.private = x`、`privateSet = true`，直接返回。**这一路没有任何原子操作**（除了读 `localSize` 与 `local` 两个指针）。

再 `Put(y)`：private 已被占用，走 `l.shared.pushHead(y)`。当前 `head` 为 nil，于是 `pushHeadGrow` 建第一个环（`poolChainInitSize = 8` 个槽），挂到 `head` 与 `tail`，再 `pushHead(y)`：`headTail` 为空（head == tail == 0），`(0+8)&mask == 0` 成立吗？不成立（8 ≠ 0），所以不满；槽 `vals[0&7]` 的 state 是 empty，写入 `y`、置 occupied、`headTail.Add(1<<32)`。

现在 P1 来 `Get()`：P1 的 private 空、自己的队列也空（还没写过），于是 `getSlow(pid=1)`：第一轮从 `(1+0+1)%1 = 0` 起遍历——只有 P0 一个槽（`size` 是 1），对它 `popTail`。`headTail` 为 `(1<<32)|0`，tail 是 0、head 是 1，不等，所以非空；`CAS` 把 tail 改成 1，取走 `vals[0]` 的值 `y`，并 `atomic.StoreUint32` 清空槽。

这就是跨 P 偷取：**从尾部取**，取的是最先入队的那个。于是本 P 取得「最新」，别人取得「最旧」——与「栈在本地、队列在远端」的直觉一致。

最后看 GC：第一轮 `poolCleanup` 把 P0 的 local 数组整体挪成 victim（private 槽里的 `x` 也一起过去），第二轮把它清空。在这两轮之间，`Get` 仍能从 victim 里拿到 `x`；第二轮之后 `x` 就真正消失了。


再补一个细节：`Get` 在 `!ok` 且 `New != nil` 时调 `p.New()`，否则返回零值。也就是说「池空且没有 New」不是错误，而是一次静默的零值返回——调用方必须自己判断这个零值是否可用。

第四组是队列成长的一个具体时刻：第一个环 8 个槽写满后，`pushHeadGrow` 建一个 16 槽的新环并把它设为 `head`。此时链上有两个环，`popHead` 从新环取、取空后沿 `prev` 回到旧环保继续取；而 `popTail` 从 `tail`（仍指向旧环）取，取空后如果旧环的 `next` 非空就 CAS 把 `tail` 前移到新环。**两端在链上的方向相反**，这是双向链存在的唯一理由。

把上面四组场景连起来看，每次 `Get` 都在按同一张优先级表找对象：private → 本 P 队列头 → 他 P 队列尾 → victim 列表 → New。理想情况下第一个分支命中就结束，最坏情况下五个分支全部落空。于是「对象池的命中率」可以精确地表述为「前四个分支中至少一个命中的比例」。

## 关键取舍

- **private 槽只存一个。** 同一 P 的热路径零原子操作；代价是第二个对象必须进队列。
- **本 P 取头、他 P 取尾。** 两端竞争模式不同，头侧可用普通存储；代价是队列必须支持双端操作，实现复杂度上升。
- **环容量封顶 `1<<30`。** 保证「满」与「空」的环绕比较不歧义；代价是单个环不能无限增长，超出后换新环。
- **对象靠 GC 两轮老化。** 不需要额外淘汰策略；代价是「什么时候丢」由 GC 决定，`GOGC` 调大时对象活得更久。
- **表头类型无关、挂全局链表。** 一次 STW 能清掉所有池；代价是必须用 `unsafe.Pointer` 与 `//go:linkname` 挂在运行时的钩子上。

## 边界与常见误解
- **`allPoolsMu` 只在冷启动时用。** 它保护「首次挂链」这一次性动作，`registerPool` 用 `inAll.Swap` 做幂等判断，正常路径上不加锁。
- **`oldNext` 与 `allNext` 是两个不同的链。** 同一节点在两轮之间会先从 `allPools` 链移到 `oldPools` 链，字段不同是为了让两条链各自独立。

- **`Put(nil)` 不是「放回空指针」。** 注释明确写「与标准库不同，`Pool[T]` 保留零值」，即存指针类型的零值时它确实被存进去了，取出来也会是 nil——不区分「没取到」与「存的就是 nil」。
- **`Get` 返回零值不代表池空。** 池里可能有别的 P 存进来的零值；判空只能看 `ok` 的布尔值，而公开的 `Get` 不返回它。
- **偷取是「按 P 顺序」而不是「随机」。** `(pid+i+1)%size` 是一个确定序列，`size` 变化时这个序列也随之变化。
- **`poolCleanup` 里也用原子操作。** 即便在 STW 期间也不放宽，理由是让 race 检测器看到同步。
- **两个 `//go:build` 文件必须成对存在。** 少了任一个，race 构建或非 race 构建会缺符号而编译失败。

- **`Pool[T]` 不可复制。** `poolHeader` 里嵌了 `noCopy`，复制后两个池会共享同一条全局链表节点。
- **`Pin` 期间不能阻塞在其他 P 上。** `runtimeProcUnpin` 之前的所有操作都假定「当前 goroutine 还在这颗 P 上」。
## 源码落点
- **`privateSet` 是唯一标记 private 槽被占用的字段。** 清空 private 的同时必须把它置回 `false`，否则下次 Put 会误判。

- [表头与全局链表](/D:/opensource-repos/vector/vald/internal/sync/pool.go#L24-L58)：`poolHeader` 的 `unsafe.Pointer` 字段与「与 STW 共享」的注释、三条全局变量。
- [清理链的挂载与两轮轮转](/D:/opensource-repos/vector/vald/internal/sync/pool.go#L60-L98)：`init` 里 `runtimeRegisterPoolCleanup`、`poolCleanup` 先 `stdPoolCleanup` 再两轮循环、`//go:linkname` 两处。
- [Pool 与 local 的布局](/D:/opensource-repos/vector/vald/internal/sync/pool_fast.go#L27-L56)：`poolLocalPadSize = 96` 的 128 字节对齐理由、`New` 与 `header` 两个字段、`privateSet` 标志。
- [`Put` 与 `Get` 的四个阶段](/D:/opensource-repos/vector/vald/internal/sync/pool_fast.go#L58-L131)：pin、取 local、private 优先、队列头、race 钩子的三处插入点。
- [`getSlow` 的两轮偷取](/D:/opensource-repos/vector/vald/internal/sync/pool_fast.go#L133-L160)：按 `(pid+i+1)%size` 遍历、每处 `popTail`、以及「先主缓存后 victim」的顺序。
- [环形队列的常量与槽状态](/D:/opensource-repos/vector/vald/internal/sync/poolqueue.go#L20-L52)：四个位运算常量、`poolSlot` 的 `state`、`headTail` 的打包约定。
- [两端各自的清空写法](/D:/opensource-repos/vector/vald/internal/sync/poolqueue.go#L74-L136)：`pushHead` 的满判据与「单生产者」注释、`popHead` 的普通存储、`popTail` 的原子释放。
- [链的成长](/D:/opensource-repos/vector/vald/internal/sync/poolqueue.go#L138-L183)：`pushHeadGrow` 的 `min(len*2, dequeueLimit)`、`popHead`/`popTail` 沿双向链走的两种顺序。
- [race 钩子的两个构建分支](/D:/opensource-repos/vector/vald/internal/sync/pool_race_hooks.go#L17-L35)：`//go:build race`、`runtime.RaceAcquire`/`RaceRelease` 与用 `privateSet` 作事件键的理由。

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)：`internal/sync/pool.go`、`pool_fast.go`、`poolqueue.go` 与两个 hooks 文件，本页所有符号的出处。
- [Go 标准库 `sync.Pool` 的设计说明](https://pkg.go.dev/sync#Pool)：本页只用它确认「per-P 缓存 + victim + GC 两轮老化」这一算法形态确实源自标准库，不引用其内部实现细节。

## 与主核 / AI 的关系

这是「把对象生命周期挂到 GC 节奏上」的一个完整实现：private 槽吃掉最热的一次、环形队列吃掉次热的若干次、跨 P 偷取吃掉负载不均、victim 轮到吃掉一次 GC 的时间窗。需要记住的三条边界是——`Put` 零值与「没取到」在公开 API 上不可区分、环容量封顶是因为环绕比较不能有歧义、以及清理钩子必须与标准库 `sync.Pool` 的清理串联（运行时只有一个全局槽位）。把「对象一定在下一轮 GC 被回收」当承诺会落空：它可能在 victim 里再活一轮。

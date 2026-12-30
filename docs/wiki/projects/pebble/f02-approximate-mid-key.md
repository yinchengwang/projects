---
project: pebble
feature: approximate-mid-key
title: "Pebble 的 ApproximateMidKey（mid_key.go 279 行）：给定 KeyRange 与 epsilon，只用 SST 元数据与索引块估计把区间按数据量一分为二的分隔键；返回的键未必是数据库里真实存在的键"
page_type: feature
schema_version: 2
refs:
  - path: mid_key.go
    symbols: [ApproximateMidKey, KeyRange, epsilon, loadReadState, collectMidKeySSTs, resolveEdgeSizes, findMidKey, mergeWalkStraddlers, midKeySST, fullSize, contained, effectiveSize, upperBound, TableMetadata, EstimatedReferenceSize, L0SublevelFiles, Overlaps]
---

# Pebble 的 ApproximateMidKey：不读数据块，靠元数据与索引块估出区间中点

## 先讲个场景

数据库里一段键区间 `[start, end)` 要按「数据量」对半切开，切点就是所谓 `midKey`。找它有两种极端做法：把区间里所有数据块都读一遍、边读边累加，最准确；或者只用「第几层、每层多长」这种粗粒度元数据，快但可能偏得很离谱。

Pebble 的 `ApproximateMidKey` 走中间：**只读 SST 的元数据与索引块，不读数据块**，用 `epsilon` 控制「切点多准」。返回的切点是一个**分隔键**（来自 SST 索引块），它在排序上不小于它所在数据块里的每个键，但**未必真的存在于数据库里**。

一个更直观的说法：你发现某个键区间读起来特别慢，想把它一分为二、让一半的操作假设及时返回一个比奇悪的平常触不到的分割点，再廻分别做。

这个函数它有一个很典型的用法：读路径发现某个键区间读起来慢，想把它一分为二，对应两个盘定边界在郗郣的位置。于是读侧先问一下“中间在哪”，再拿这个切点。它还接了一个用途相关的返回值：「左边这一半大概有多少」，让调用方就能判断值不值得切。

## 一句话职责

- 输入一个 `KeyRange` 与 `epsilon`；返回 `midKey` 与它左侧子区间的估算大小 `lhsSize`。
- 拿不到切点时返回 `(nil, 0, nil)`：区间太小、没重叠 SST、或者所有候选切点都落在端点之外。
- 读状态用 `loadReadState` 拿一份快照，返回前 `defer readState.unref()` 归还。

从调用方看一段更具体的例子。假设某个 SST 里装有键 `a` 到 `m`，另一块装着 `n` 到 `z`，调用方给一个区间 `[b, y)` 与 `epsilon = 512`。`ApproximateMidKey` 先看这两块 SST 是不是整个落在 `[b, y)` 内：第一块只落了一部分（`a` 在区间外），第二块也一样。于是它把它们都算作「部分重叠」，需要读索引块估出各自落在区间里的部分。如果两块占的量差不多，估算出 `totalSize` 后目标就是一半；若其中一块自己的大小正好越过目标，就用它的索引块条目做更细的定位。

为什么不用真实键当切点？因为切点只在索引块里找最近的分隔符就够了：**这个函数的目的是决定「区间该从哪儿对半切」，不是返回一个可点名的记录主键**。所以返回的分隔键甚至可能对不上数据库里任何一行数据。调用方拿到它之后，只把它当一个「排序位置」来用。

画面这里还有个容易被忽略的细节：`epsilon` 其实是**误差条**，不是「精确度越高越好」的旋钮。函数内部多处拿它做比较：区间总量不大于 `2ε` 就直接放弃；某个 SST 的有效大小不大于 ε 就在细化时跳过。换句话说，ε 越大，读的索引块越少，但返回的切点离精确中点越远。

## 机制是什么

### 入口的五道前置检查

1. `d.closed.Load()` 非空直接 `panic`——数据库已关不返回错误而是崩。
2. `d.cmp(kr.Start, kr.End) >= 0` 返回 `errors.New("invalid key-range specified (start >= end)")`——等于或倒序都拒。
3. `readState := d.loadReadState()`，随后 `defer readState.unref()`。
4. `ssts := d.collectMidKeySSTs(readState.current, kr)`；`len(ssts) == 0` 返回 `nil, 0, nil`。
5. `totalSize, err := d.resolveEdgeSizes(ssts, kr, epsilon)`；若 `totalSize <= 2*epsilon`，返回 `nil, 0, nil`（范围相对误差条太小）。

通过之后调 `d.findMidKey(ctx, ssts, kr, totalSize/2, epsilon)`。

### `midKeySST` 的五个字段

| 字段 | 类型 | 含义 |
|---|---|---|
| `meta` | `*manifest.TableMetadata` | 上游元数据 |
| `upperBound` | `[]byte` | `min(meta.Largest().UserKey, kr.End)` |
| `fullSize` | `uint64` | `meta.Size + meta.EstimatedReferenceSize()` |
| `contained` | `bool` | 整个 SST 是否落在区间内 |
| `effectiveSize` | `uint64` | 初值为 `fullSize`，`resolveEdgeSizes` 可能把它改小 |

### 收集的两层循环

L0 按 `v.L0SublevelFiles` 逐个 sublevel 扫描，注释说这样避开 `Version.Overlaps` 在 L0 上的传递边界膨胀；其它层用 `v.Overlaps(level, bounds).All()`。`bounds` 是 `base.UserKeyBoundsEndExclusive(kr.Start, kr.End)`——区间右端是不含的。

### 不确定度怎么收敛

`resolveEdgeSizes` 先把 `contained` 的 SST 大小直接加进 `knownSize`，把部分重叠的放进 `unresolvedEdges` 并把它们的 `fullSize` 加进 `uncertainty`。当 `uncertainty > 2*epsilon` 时把这些边按 `fullSize` **降序**排序，逐个调 `d.fileCache.estimateSize` 得到重叠大小，再按比例换算成 `effectiveSize`。循环里每处理一个就缩小不确定度，看到 `uncertainty <= 2*epsilon` 即停。最后的估计是 `knownSize + uncertainty/2`——剩下的不确定度折半当估计。

<figure class="wiki-viz" data-viz="pebble-f02-approximate-mid-key" data-kind="flow-chart" data-title="Pebble 的 ApproximateMidKey：只用元数据与索引块估计区间中点"></figure>

## 数据结构长什么样

### 两个中间容器

`midKeySST` 与「可变的边集合」一起出现在 `resolveEdgeSizes` 里：它由三个局部变量支撑——`knownSize`（已解析 SST 的大小和）、`uncertainty`（未解析的 `fullSize` 和）、`unresolvedEdges`（待解析的下标列表）。解析过程就是「把元素从 `uncertainty` 移到 `knownSize`，同时改小 `effectiveSize`」。

### `straddler` 这个局部类型

`mergeWalkStraddlers` 里定义了一个函数内类型：`entries []sstable.BlockEntry` 与游标 `pos int`。每个跨过目标点的 SST 贡献一个 `straddler`，它们各自有一个块条目数组，`pos` 指向下一个要消费的条目。

### 三种返回形态

| 情形 | `midKey` | `lhsSize` |
|---|---|---|
| 找到切点（SST 上界或块分隔符） | 那个键的克隆 | 左侧估算大小 |
| 区间太小 / 没有重叠 SST | `nil` | 0 |
| 候选切点落在端点之外 | `nil` | 0 |

「克隆」很重要：返回值是 `slices.Clone(ub)` 或 `slices.Clone(sep)`，因为原切片指向的字节很可能来自元数据或索引块缓存，不拷贝的话调用方持有它会有生命周期风险。

### 误差参数如何传到每一层

`epsilon` 被依次传给 `resolveEdgeSizes`、`findMidKey`、`mergeWalkStraddlers` 三个函数。`resolveEdgeSizes` 用它判断「还要不要再读边」，`findMidKey` 用它判断「当前上界是否已经在目标附近」，`mergeWalkStraddlers` 用它跳过「大小不超过 epsilon 的跨点 SST」。

### 三个返回值

| 情况 | `midKey` | `lhsSize` | `error` |
|---|---|---|---|
| 正常找到 | 分隔键的克隆 | 左侧估算 | `nil` |
| 区间太小、无重叠 SST、候选落端点外 | `nil` | 0 | `nil` |
| 入参非法（`start >= end`）或内部读取出错 | — | — | 非空 |

两个中间籿架都是用局部变量构造的：`knownSize`、`uncertainty`、`unresolvedEdges` 三个量在 `resolveEdgeSizes` 里一路跟着循环变化；而 `straddler` 则是 `mergeWalkStraddlers` 里的局部类型，做“每个跨过目标的 SST 一份、用 `pos` 指向下个条目」的事。

另外还要注意：`contains` 和 `contained` 并不一样——字段名是 `contained`，接受它的方法是 `m.ContainedWithinSpan(d.cmp, kr.Start, kr.End)`。这个字段在 `resolveEdgeSizes` 中诀定一个 SST 是“完整在区间内”还是“只重叠了一部分”；前者直接计大小，后者要读索引块。三个返回值各带一个含义：第一个是切点，第二个是左侧估算大小，第三个是错误。这种“三元组时要抽出来看”的答案，读函数签名的时候就该分清楚。
### 谁在什么时候读这些字段

按读取顺序看一遍：`ApproximateMidKey` 入口只看输入与计数；`collectMidKeySSTs` 读 `Largest().UserKey`、调用 `EstimatedReferenceSize` 与 `ContainedWithinSpan`；`resolveEdgeSizes` 读 `contained` 与 `fullSize`，并往 `effectiveSize` 里写；`findMidKey` 读 `upperBound` 与 `effectiveSize`；`mergeWalkStraddlers` 再读 `effectiveSize` 做跳过判断。可以看到 **每一层都只读自己需要的字段，并不把结构体整体当作一个不可分的单元交动**，没有任何一个函数把整个结构体整体消费掉。

## 怎么实现的

### `collectMidKeySSTs` 里的 `addFile`

闭包先算 `fullSize := m.Size + m.EstimatedReferenceSize()`，再算上界 `ub := m.Largest().UserKey`，若 `ub` 不小于 `kr.End` 就把它截成 `kr.End`。`contained` 由 `m.ContainedWithinSpan(d.cmp, kr.Start, kr.End)` 给出；`effectiveSize` 初值就是 `fullSize`。所有 SST 都按这两种循环扫出来，最后 `return ssts`。

### `resolveEdgeSizes` 的排序与换算

排序用 `slices.SortFunc(unresolvedEdges, func(a, b int) int { return stdcmp.Compare(ssts[b].fullSize, ssts[a].fullSize) })`——注意 `a` 与 `b` 对调，得到的是降序。换算那一句是 `resolvedSize = uint64(float64(overlapSize) * float64(fullSize) / float64(meta.Size))`，只在 `meta.Size > 0` 时做。

### `findMidKey` 的两条返回路

先按 `upperBound` 排序逐项累加 `effectiveSize`：若 `sum + sz > target + epsilon`，说明这块 SST 越过了目标，就交给 `mergeWalkStraddlers` 做块级细化；否则 `sum += sz`，若 `sum >= target - epsilon` 就用 `ssts[i].upperBound`；用之前还要检查它不是区间端点本身。整个循环走完都没到目标时返回 `nil, 0, nil`。

### `mergeWalkStraddlers` 的多路归并

对每个 `effectiveSize > epsilon` 的 SST 调 `d.fileCache.collectBlockEntries(ctx, meta, kr.Start, kr.End)` 取块条目。然后在一个循环里「找当前分隔符最小的那个 straddler」（`pos` 越界就跳过）、累加它的 `Size`，到 `sum >= deficit` 就把它当作切点返回。没有 straddler 可细化时退回第一个 SST 的上界。

### 为什么返回「分隔键」而不是「键」

索引块里的分隔符满足「不小于本块所有键」，所以它天然是把数据切成两半的合法边界；直接用它比去找一个真实存在的键更省事，代价是它可能不在库里。这个语义在函数的注释里写得很清楚。

### 五个字段的对照

| 字段 | 何时被赋值 | 何时被改 |
|---|---|---|
| `meta` | `addFile` 里传进来 | 不改 |
| `upperBound` | `min(Largest.UserKey, kr.End)` | 不改 |
| `fullSize` | `meta.Size + EstimatedReferenceSize()` | 不改 |
| `contained` | `ContainedWithinSpan(cmp, Start, End)` | 不改 |
| `effectiveSize` | 初值 `fullSize` | `resolveEdgeSizes` 里可能改小 |

**除了 `effectiveSize` 之外，其余四个字段写一次就不再变**。这也是为什么 `resolveEdgeSizes` 可以直接改切片里元素的字段——`ssts` 是按值放进切片的 `midKeySST`，改的是切片底层数组里的那一份。

### 局部变量构成的三笔账

`resolveEdgeSizes` 用三个局部量记「已知多少、还不知道多少、还有谁没解析」：`knownSize` 是已解析 SST 的大小和、`uncertainty` 是未解析 SST 的 `fullSize` 之和、`unresolvedEdges` 是这些未解析项在 `ssts` 里的下标。每解析一个元素就做三件事：把它从 `unresolvedEdges` 里消耗掉、把它的 `fullSize` 从 `uncertainty` 里减去、把解析出的 `resolvedSize` 加进 `knownSize`。

### 另外两个类型

`mergeWalkStraddlers` 里定义的局部类型 `straddler` 只有两个字段：`entries []sstable.BlockEntry` 与游标 `pos int`。每个跨过目标点的 SST 对应一个 `straddler`。它没有方法，全靠外层函数里的循环操作。

`ApproximateMidKey` 的返回是一个三元组：`midKey []byte`、`lhsSize uint64` 与 `error`。前两个都是「没有就是零值」的约定——`nil` 切片与 0，而不是用错误来表示「没有切点」。

## 一次操作里数据怎么变

从 `ApproximateMidKey` 的入口走一遍：

1. 检查数据库是否已关；再比 `Start` 与 `End`，倒序或相等直接报错。
2. 载入读状态，取当前版本；`collectMidKeySSTs` 把 L0 与 L1+ 的候选 SST 收进一个切片，每个都带 `fullSize` 与 `contained`。
3. 没有候选就返回空；否则 `resolveEdgeSizes` 把「完全在区间内」的加起来，把「部分重叠」的排序后逐个用索引块估算。
4. 若估算总量不超过 `2*epsilon`，返回空；否则取 `target = totalSize / 2` 进入 `findMidKey`。
5. `findMidKey` 按上界排序累加：在目标附近命中一个 SST 就用它的上界；若某个 SST 自己越过了目标，就进 `mergeWalkStraddlers` 用它的索引块条目做更细的定位。
6. 返回的键是「克隆」出的切片，同时返回 `lhsSize`；调用方之后不再持有任何读状态或索引块引用（`defer` 已经 `unref`）。

### `addFile` 闭包的四步

先算 `fullSize := m.Size + m.EstimatedReferenceSize()`，再算上界 `ub := m.Largest().UserKey`，若 `ub` 不小于 `kr.End` 就把它截成 `kr.End`；`contained` 由 `m.ContainedWithinSpan(d.cmp, kr.Start, kr.End)` 给出；`effectiveSize` 的初值就是 `fullSize`。四步之后 `append` 到 `ssts`。

### 为什么上界要截到 `kr.End`

`upperBound` 用作「这块 SST 在区间里最右侧的位置」。若 SST 的最**大**键已经超出区间右端，那么在区间内它能贡献到的位置就只是右端本身——不截的话排序会把它摆到区间之外，连累后面的判定。

### `resolveEdgeSizes` 的降序排序

```go
slices.SortFunc(unresolvedEdges, func(a, b int) int {
	return stdcmp.Compare(ssts[b].fullSize, ssts[a].fullSize)
})
```

比较里把 `a`、`b` 对调，所以排出来是「`fullSize` 从大到小」。这一选择与「先减掉最大的不确定项」相对应：每解析一个，`uncertainty` 下降得最多。

### `estimateSize` 与比例换算

`d.fileCache.estimateSize(meta, kr.Start, kr.End)` 返回的是该 SST 落在这段区间里的大致大小；随后用 `float64(overlapSize) * float64(fullSize) / float64(meta.Size)` 换算成 `effectiveSize`，只在 `meta.Size > 0` 时才做这一步。换算体现的是「按相对占比折算」的思路，而不是直接拿估算值。

### `findMidKey` 的窗口

它把目标 `target = totalSize / 2` 当成「左侧该有多少」，逐个 SST 累加 `effectiveSize`。命中窗口有两个方向：`sum + sz > target + epsilon` 是「这块自己越过了窗口」；`sum >= target - epsilon` 是「这块刚刚够到窗口」。前者进入细化、后者直接拿上界。

### `mergeWalkStraddlers` 的跳过条件

第一个循环里 `if ssts[i].effectiveSize <= epsilon { continue }`：大小不超过误差条的 SST 在细化时被跳过——它整个都能被吸收进误差预算里，没必要读它的索引块。接着对留下的每个 SST 调 `collectBlockEntries`，把非空的结果追加成 `straddler`。

### `mergeWalkStraddlers` 的归并循环

每一轮在 `straddlers` 里找「当前分隔符最小的那个」，取它的条目 e、`sum += e.Size`；到 `sum >= deficit` 就把 `e.Separator` 当结果返回（先验证它不在端点之外）。没有到 deficit 就 `pos++` 继续。若一轮都没找到可推进的条目（`best == -1`），跳出循环返回 `nil, 0, nil`。

再看「没有候选」的路径：`collectMidKeySSTs` 返回空切片时函数直接 `return nil, 0, nil`，一个字节的索引块都不读。这个分支存在的理由很直接——范围里根本没有 SST 重叠，就没有数据可分。

再看「区间太小」：`resolveEdgeSizes` 返回的 `totalSize` 不大于 `2*epsilon` 时，函数同样返回空。这一步发生在读完元数据与（可能的）边索引块之后，因此它比「没候选」多花了一点读的力气，但换来的是避免给出一个毫无意义的切点。

再看一个正常路径的收尾：如果 `findMidKey` 中某个 SST 的上界正好落在窗口内，返回的是 `slices.Clone(ub)`，并把当前的 `sum` 当 `lhsSize`；之后调用方可以用这个 `lhsSize` 与 `totalSize` 比较，决定是否值得据此切分。整个过程里 `readState` 的引用计数在 `defer` 时归还，归一次。

## 关键取舍

- **只读元数据与索引块，不读数据块。** 估算足够准以判断「值不值得对半切」；代价是结果带误差，需要用 `epsilon` 把它限制在可接受范围。
- **返回分隔键而不是真实键。** 索引块里现成的分隔符就能当切点；代价是这个键在数据库中可能不存在。
- **边界 SST 按大小降序细化。** 先处理贡献最大的不确定项，尽快把 `uncertainty` 压到 `2*epsilon` 以下；代价是需要对边 SST 的索引块做一次缓存读取。
- **`2*epsilon` 的双向对称误差**：目标取总量一半、判定上下各留 epsilon；代价是区间小时直接放弃（返回空）而不硬凑一个结果。
- **`defer readState.unref()`**：返回前一定归还读状态；代价是函数里不能再手动提前释放。

- **误差条而不是精确阈值。** `epsilon` 同时决定「读多少边索引块」「细化时跳过哪些 SST」，读得越少越快；代价是切点精度随 ε 变化。
- **参数全部走值传递。** `KeyRange`、`epsilon`、`target` 都是值；只有 `ssts` 切片会被原地修改 `effectiveSize`；代价是调用方得接受这个切片是「工作区」。
- **细化阶段用索引块条目的 `Size` 累加。** 每个条目代表一个数据块的大致大小；代价是整个估计依赖索引块里的尺寸恰好准确。

## 边界与常见误解

- **以为返回的一定是真实键：** 它是 SST 索引块的分隔符，注释明说「may not correspond to any key stored in the database」。
- **以为区间为空或倒序时也返回空结果：** 倒序或相等返回的是 **错误**（`start >= end`），不回退成空结果。
- **以为 `midKey == nil` 意味着出错：** 区间太小、没有重叠 SST、或候选都落在端点外时都会返回 `nil, 0, nil`，错误通道是第三个返回值。
- **以为估计值就是精确总量：** `resolveEdgeSizes` 的返回值是 `knownSize + uncertainty/2`，仍带不确定度。
- **以为会读数据块：** 注释写明「uses only SST metadata and index blocks — no data blocks are read」。

- **以为 `target` 是精确一半：** 它是 `totalSize / 2`，而 `totalSize` 本身是估算值（knownSize + uncertainty/2）。
- **以为窗口外面返回的是「最近的一个」：** 越界立即返回 `nil`，不做就近取整。
- **以为 `collectMidKeySSTs` 会去重：** 它只是按层收集，L0 与 L1+ 的循环各扫各的。
- **以为 `upperBound` 就是 SST 的最大键：** 它被 `kr.End` 截过，是区间内的上界而不是原始最大键。
- **以为没找到切点时 `lhsSize` 是某个有意义的值：** 这时它被返回 0。

- **以为 `ApproximateMidKey` 会保证返回的切点对称：** 它只能保证“不超过误差条”，不超过 `epsilon` 的不对称是可以的。

- **以为给小区间会得到一个“最接近”的切点：** 不会，区间小到 `2*epsilon` 以内时直接返回空结果。
- **以为这个函数会改动传入的 `KeyRange` 或元数据：** 它只改工作区 `ssts` 里的 `effectiveSize`。

## 源码落点

- [`ApproximateMidKey` 入口](/D:/opensource-repos/key-value/pebble/mid_key.go#L16-L55)：五个前置检查与返回条件。
- [`midKeySST`](/D:/opensource-repos/key-value/pebble/mid_key.go#L58-L80)：五个字段与 `fullSize`、`contained`、`effectiveSize`。
- [`collectMidKeySSTs`](/D:/opensource-repos/key-value/pebble/mid_key.go#L82-L130)：L0 逐 sublevel、L1+ 用 `Overlaps`。
- [`resolveEdgeSizes`](/D:/opensource-repos/key-value/pebble/mid_key.go#L132-L190)：不确定度与排序细化。
- [`findMidKey`](/D:/opensource-repos/key-value/pebble/mid_key.go#L192-L230)：按 `upperBound` 累加的两条返回路。
- [`mergeWalkStraddlers`](/D:/opensource-repos/key-value/pebble/mid_key.go#L232-L279)：多路归并索引块分隔符。

## 参考

- [Pebble 源码仓库](https://github.com/cockroachdb/pebble)：`mid_key.go`，本页全部符号的出处。
- [Pebble 文档入口](https://github.com/cockroachdb/pebble/blob/master/docs/index.md)：本页只用它说明这个项目本身。

## 与主核 / AI 的关系

这一页是 Pebble 的 `ApproximateMidKey`：用元数据与索引块估区间中点，误差由 `epsilon` 控制，返回的是分隔键。需要记住四条边界——**返回的键可能不存在**、**倒序会报错**、**`nil` 不是错误**、**不读数据块**。

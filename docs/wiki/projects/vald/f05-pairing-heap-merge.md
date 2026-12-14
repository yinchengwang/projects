---
project: vald
feature: pairing-heap-merge
title: 配对堆聚合器与堆内成对归并：数组式左孩子右兄弟堆维护 Top-k
page_type: feature
schema_version: 2
refs:
  - path: pkg/gateway/lb/handler/grpc/pairing_heap.go
    symbols: [pairingNode, pairingNull, pairingArenaPool, defaultPairingArenaCap, mergeMinNodes, mergeMaxNodes, mergePairsMinNodes, mergePairsMaxNodes]
  - path: pkg/gateway/lb/handler/grpc/aggregation.go
    symbols: [valdPairingHeapAggr, newPairingHeap, DistPayload, rankable, maxAggrPrealloc, aggrSeenPool, putAggrSeen, preallocLen]
  - path: pkg/gateway/lb/handler/grpc/search.go
    symbols: [selectAggregator]
---

# 配对堆聚合器与堆内成对归并：数组式左孩子右兄弟堆维护 Top-k

## 先讲个场景

一次 `Search` 广播出去，网关要从上百条来自不同 agent 的候选里挑出全局最近的十条。前两页已经看过两条路：标准聚合器把结果维持在有序切片里、每条候选二分插入；切片聚合器先全收进数组、收尾时一次排序。配对堆是第三条路——它不维护有序数组，而是把候选放进一个**配对堆**：一个左孩子右兄弟表示的堆，根永远是当前最差的候选（当 `num > 0` 时用最大堆），新候选挤进来时换掉根、把根原来的孩子成对归并回去。

为什么值得为同一件事再写一种结构？因为 Top-k 合并的写入模式很特别：绝大多数候选根本进不了榜，少数能进榜的又只需要替换掉当前最差的那条。有序切片每次插入要 `O(n)` 搬移元素，配对堆换根加成对归并在摊还意义下更便宜，而且节点存在池化的数组里，用 `int32` 索引互指，不带指针。高并发搜索下，这两点合起来能减少分配与搬移。

这一页要把配对堆的实现讲透：一个节点只有 `dp`、`child`、`sibling` 三个字段，两根索引怎么就能表达一整棵树；`mergeMaxNodes` 为什么只改两处索引就完成一次合并；成对归并为什么要走两趟；以及 `valdPairingHeapAggr` 为什么除了 `maxDist` 还要单独留一个原子的 `filled` 位。读到最后你会发现，这四种聚合器不是重复劳动，而是在"写入成本 / 收尾成本 / 内存占用"三者之间各占一个角。

## 一句话职责

`valdPairingHeapAggr` 把候选收进一个数组式左孩子右兄弟配对堆：`num > 0` 时以最大堆维护恰好 `num` 个节点，根是当前最差候选，新候选替换根后把旧根的孩子用 `mergePairsMaxNodes` 成对归并回去；`num == 0` 时改建最小堆；`Result` 按从差到好的顺序弹出根，倒填进结果切片，得到距离升序的全局 Top-k。

## 机制是什么

### 它解决什么

**第一，用换根代替搬移。** 榜满之后，一条新候选只有在优于当前最差候选（堆根）时才值得留下。配对堆把"最差候选"放在根上，于是替换操作变成：把根节点的 `dp` 覆盖成新候选，先把旧根的孩子成对归并成一棵子树，再把这棵子树与新根合并。整个过程不移动其他节点在数组里的位置，只改几个索引。对照有序切片：每次插入都要 `copy` 把插入点之后的元素整体右移一格，`num` 越大越贵。

**第二，把指针换成数组索引。** `pairingNode` 存的是 `child` 与 `sibling` 两个 `int32` 索引，不是 `*` 指针。节点统一放在 `nodes` 切片里，`pairingNull = -1` 表示空。这样做的好处是整块节点数组可以从 `sync.Pool` 里借出、清空后归还，请求之间复用，不产生逐节点分配；坏处是索引必须自己管，越界检查全靠代码纪律。

**第三，用两个原子位把快筛挡在锁外。** `maxDist` 存当前最差候选的距离，`filled` 标记堆是否已经攒满 `num` 个节点。只有 `filled` 为真时"最差候选"才存在，`maxDist` 才有意义。因此锁外快筛的条件是 `filled.Load()` 与距离上界比较同时成立——这正是 `filled` 必须单独占一个原子位的原因：它和 `maxDist` 一样要在加锁前读到，而且要在满额那一刻由 `Send` 一起置上。

<figure class="wiki-viz" data-viz="vald-pairing-tree-ops" data-kind="tree-ops" data-title="配对堆节点的父子合并路径：合并不改数组位置、只改两个索引"></figure>

### 它不解决什么

- **不保证严格的堆序。** 配对堆只保证根是最小（`num == 0`）或最大（`num > 0`），孩子之间、兄弟之间没有全序。它不做二叉堆那种下沉/up-heap 维护，摊还代价来自"合并时重构"而不是"插入时调平"。
- **不在 `num > 0` 时提供无限淘汰上限。** `nodes` 最多长到 `num` 个，满额后走替换路径；`num` 完全由客户端给，数组容量靠 `pairingArenaPool` 复用与 `maxAggrPrealloc` 归还门槛约束，不是服务端硬上限。
- **不负责距离的比较语义。** `float32` 转 `float64` 的精确性、`NaN` 的丢弃都由 `rankable` 与 `DistPayload` 统一处理；配对堆只调用 `mergeMinNodes` / `mergeMaxNodes` 比较 `dp.distance`。
- **不在 `Send` 时产出有序结果。** 堆内的节点顺序是树形而非线性；真正的升序列表在 `Result` 里靠反复取根、倒填下标生成。

### 上下游是谁

- **上游**：`selectAggregator` 把 `Search_PairingHeap` 枚举映射到 `newPairingHeap(num, fnum, replica)`；`forwardSearchConfig` 把 `fnum` 写进转发配置，所以每个 agent 回的是局部 Top-fnum，`Send` 收到超过 `fnum` 条时只取前 `fnum` 条。
- **下游**：`aggregationSearch` 的回调把每个局部回包喂进 `Send`，收尾取 `Result` 交给 `finalizeAggregationResponse`；两波广播的回退判定读 `hasResults` 与 `uniqueCount`。
- **邻居**：`valdStdAggr` 用有序切片加原子上界，`valdSliceAggr` / `valdPoolSliceAggr` 先追加后排序。四者共用 `aggrSeenPool`（去重映射池）与 `maxAggrPrealloc`（预分配钳位），但只有配对堆把 `merge*` 系列函数单独拆进了 `pairing_heap.go`。

## 数据结构长什么样

### pairingNode：左孩子右兄弟的三个字段

`pairingNode` 只有三个字段：`dp` 是 `DistPayload`，把原始 `Object_Distance` 指针与 `float64` 化的距离绑在一起；`child` 指向第一个孩子；`sibling` 指向下一个兄弟。这是经典的左孩子右兄弟表示法：一个节点的孩子串成一条兄弟链，链头挂在 `child` 上。于是"某个节点的所有孩子"就是从 `nodes[a].child` 开始、沿 `sibling` 一直走下去的那条链。

这套表示法让合并变成纯索引操作。要把两棵树 `a`、`b` 并起来：先按距离决定谁当根（距离小者或大者），然后把另一棵的根挂成新根的第一个孩子，并让它的 `sibling` 指向新根原来的孩子链。整棵树的结构就靠 `child` 与 `sibling` 两条链表达，数组里的位置从头到尾没动过。

<figure class="wiki-viz" data-viz="vald-pairing-layout" data-kind="struct-layout" data-title="pairingNode 数组与 root 索引的布局：int32 互指、pairingNull 哨兵"></figure>

### pairingNull 与 int32 索引

`pairingNull` 是一个 `int32` 常量，值为 `-1`，代表"空节点"。`root == pairingNull` 表示堆是空的；`child == pairingNull` 表示没有孩子；`sibling == pairingNull` 表示这是兄弟链的最后一个。三个位置都用同一个哨兵，判空逻辑因此高度一致——`mergeMinNodes` 与 `mergeMaxNodes` 开头两行都是"若 `a` 为空返回 `b`，若 `b` 为空返回 `a`"。

用 `int32` 而不是 `int` 或指针有两个原因。其一，`pairingNode` 占的空间更小， arena 池里能塞进更多节点；其二，索引是相对数组位置的，清空数组后整块归还池子，下一个请求拿到的是同样的索引布局，不需要重新分配节点对象。代价是索引必须由代码保证落在 `[0, len(nodes))` 内——源码在几处 `int32(len(v.nodes))` 转换旁写了 `nolint:gosec` 注释说明它有界。

### pairingArenaPool 与惰性初始化

`pairingArenaPool` 是 `sync.Pool[[]pairingNode]`，`New` 返回 `make([]pairingNode, 0, defaultPairingArenaCap)`，`defaultPairingArenaCap = 32`。`newPairingHeap` 只填 `root`、`num`、`fnum` 三个字段，`nodes` 与 `visited` 都留空；真正要到 `Send` 进锁后才发现 `nodes == nil`，这时才从池里借一个。这个惰性初始化很重要：一次搜索里大量 agent 回包为空或被快筛挡掉，根本用不上节点数组，就不会去借池对象。

归还同样有条件：`Result` 里只有当 `cap(v.nodes) <= maxAggrPrealloc`（4096）才 `clear` 后放回池子。容量超标的数组直接丢弃，避免一个异常巨大的请求把大数组长期钉在全局池里，污染后续所有请求的内存占用。

### valdPairingHeapAggr 的九个字段

结构体有九个字段：`maxDist`（`atomic.Uint64`，距离上界）、`nodes`（节点数组）、`visited`（去重映射，由 `mu` 保护）、`result`（结果切片，通常为空）、`root`（堆根索引）、`num` / `fnum`（构造期写入，之后只读）、`mu`（互斥锁）、`closed` 与 `filled`（两个 `atomic.Bool`）。锁外能读的只有 `maxDist`、`filled`、`closed` 与不可变的 `num`/`fnum`；`nodes`、`visited`、`root`、`result` 一律在锁内访问。

### 一对必须一起更新的原子位

`maxDist` 与 `filled` 在 `Send` 末尾一起回写：`dirtyMax` 为真时 `Store` 上界，`dirtyFill` 为真时 `filled.Store(true)`。为什么 `filled` 也要原子？因为锁外快筛写成 `if v.filled.Load() && rankable(result[0]) && 距离 >= maxDist`，它要在加锁之前就判断"堆满了没有、满额后的最差距离是多少"。若 `filled` 不是原子的，这个判断就得进锁，快筛就失去意义。换句话说，`filled` 是"最差候选存在"这一事实的锁外可见标记，和 `maxDist` 的数值是一对——数值没有标记就无权解释，标记没有数值就无法比较。

### 配对堆的不变量

结构里有三条不变式：`num > 0` 时 `len(nodes) <= num`，且满额后根是最大距离；`num == 0` 时根是最小距离、节点数不限；`visited` 里的 ID 与 `nodes` 里的节点一一对应（满额替换时旧根被复用、新 ID 入表，旧 ID 已被去重挡在门外）。`Result` 的弹出逻辑完全依赖前两条——堆序若被破坏，倒填出来的列表就不是升序。

## 怎么实现的

### 第一步：newPairingHeap 只填三个字段

`selectAggregator` 遇到 `Search_PairingHeap` 调 `newPairingHeap(num, fnum, replica)`。构造函数刻意忽略 `replica` 参数（签名里写成 `_ int`），只返回 `&valdPairingHeapAggr{root: pairingNull, num: num, fnum: fnum}`。这里没有预分配 `nodes`、没有取 `visited`、也没有初始化 `maxDist`——`atomic.Uint64` 的零值就是合法的（位模式零对应浮点数 0.0），但快筛只会在 `filled` 为真时读它，而 `filled` 初始为假，所以零值上界不会被误用。惰性初始化把分配推迟到真正需要插入候选的那一刻。

### 第二步：mergeMaxNodes 只改两个索引

`mergeMaxNodes(nodes, a, b)` 是一次最大堆合并。若 `a` 或 `b` 是 `pairingNull`，直接返回另一个——空树与任何树合并就是那棵树本身。接着比较 `nodes[b].dp.distance > nodes[a].dp.distance`，若 `b` 更大就交换 `a`、`b`，保证 `a` 是根（距离最大）。然后执行两行核心赋值：`nodes[b].sibling = nodes[a].child`，把 `b` 的根接到 `a` 原孩子链的头部；`nodes[a].child = b`，把 `b` 设为 `a` 的新孩子。最后返回 `a`。

整次合并只改了 `nodes[b].sibling` 与 `nodes[a].child` 两个索引，没有搬移任何 `dp`，没有遍历整棵树。这就是"数组式堆不需要指针"的具体含义：树的结构完全由数组元素里的两个整数表达，合并就是改写两个整数。代价是这两行必须按序执行——先让 `b` 的兄弟指向旧孩子链，再让 `a` 的孩子指向 `b`，反了就会把旧孩子链丢掉。

### 第三步：mergeMinNodes 的对称版本

`mergeMinNodes` 与最大版本几乎逐行对称，唯一差别是交换条件改成 `nodes[b].dp.distance < nodes[a].dp.distance`——让距离最小者当根。它服务于 `num == 0` 的不限条数路径：没有淘汰上限，就不需要"最差候选"概念，直接维护一棵最小堆，`Result` 时从根开始依次弹出，天然得到升序。两个合并函数被拆在 `pairing_heap.go` 里而不是塞进聚合器方法，是因为它们被 `Send` 的插入路径与 `Result` 的弹出路径同时复用，抽出来才能共用同一套索引操作。

### 第四步：mergePairsMaxNodes 的两趟归并

移除堆根后，需要把根的整条孩子链重新合成一棵树。`mergePairsMaxNodes(nodes, first)` 做两趟：第一趟从 `first` 开始沿 `sibling` 走，每两个相邻节点取出来、把它们的 `sibling` 先清空（避免旧链残留），调 `mergeMaxNodes` 合成一个，把合并结果挂到 `mergedList` 的链头。若走到末尾只剩一个节点，直接把它挂到链头并跳出。

第二趟从 `mergedList` 的下一个节点开始，再沿链逐个取节点，逐个 `acc = mergeMaxNodes(nodes, cur, acc)`，把第一趟的若干棵树归并成一棵。为什么要两趟？因为配对堆的经典做法就是"先两两配对，再从左到右合并配对结果"——一次成对归并把孩子数减半，第二次把减半后的树合成单棵。只看第一趟会得到一堆分散的树根，堆就散了；只看第二趟则等于线性合并，失去配对的价值。两趟合起来摊还代价更低，这正是选择配对堆而不是二叉堆的动机。

### 第五步：mergePairsMinNodes 是同构的镜像

`mergePairsMinNodes` 与第一趟/第二趟的结构完全一致，只是每步合并换成 `mergeMinNodes`。它只在 `num == 0` 的 `Result` 弹出路径上被调用。把两个成对归并函数并列放在一起看，可以确认配对堆的"方向"完全由 `mergeMinNodes` / `mergeMaxNodes` 的交换比较决定，成对归并的骨架（清空旧 sibling、两两合并、再从左到右收束）与方向无关。这种对称性让 `num > 0` 与 `num == 0` 两条路径共用同一份结构代码。

### 第六步：Send 的三道锁外剪枝

`Send` 开头先看 `closed.Load() || ctx.Err() != nil`，命中直接返回——这与标准聚合器一致，防止候选写进已归还的资源或已取消的请求。然后取 `data.GetResults()`，若 `fnum > 0` 且结果数超过 `fnum`，只保留前 `fnum` 条；空回包直接返回。第三道是配对堆特有的：`if v.filled.Load() && rankable(result[0]) && float64(result[0].GetDistance()) >= math.Float64frombits(v.maxDist.Load()) { return }`。

注意这道快筛比标准聚合器多了一个前提 `filled.Load()`：堆没满时根本没有"最差候选"，`maxDist` 还不是有效上界，不能拿它剪枝。这正好解释了 `filled` 为什么必须是独立原子位——它就是这道判断的门票。三道剪枝都在加锁前完成，绝大多数进不了榜的回包在这里就被丢掉，不会碰到 `mu`。

### 第七步：进锁后的惰性初始化与局部快照

过了快筛才 `v.mu.Lock()` 并 `defer v.mu.Unlock()`，进锁后再次检查 `closed`，堵住"第一次检查后 `Result` 抢先执行"的窗口。接着做三件惰性初始化：`visited == nil` 时从 `aggrSeenPool.Get()` 取映射；`nodes == nil` 时从 `pairingArenaPool.Get()` 取节点数组，取不到才 `make([]pairingNode, 0, defaultPairingArenaCap)`。然后读两个局部快照：`filled := v.filled.Load()`，`fmax := math.Float64frombits(v.maxDist.Load())`，并置 `dirtyMax`、`dirtyFill` 为假。后续循环只用这两个局部变量比较，只有需要时才在末尾一次性 `Store` 回去，避免每条候选都做原子写。

### 第八步：逐条 rankable 与满额 break

循环里先 `if !rankable(dist) { continue }` 挡掉 `nil` 与 `NaN`；再算 `distance := float64(dist.GetDistance())`。然后 `if filled && distance >= fmax { break }`——注意和快筛一样带 `filled` 前提，而且用 `break` 不是 `continue`：回包按距离升序，既然当前这条已经不优于上界，后面的只会更差，整段剩余都可以不看成。之后按 ID 去重：`id := dist.GetId()`，若 `visited` 里已有就 `continue`，否则写入 `visited`。这一步与标准聚合器相同，保证一个 ID 只贡献一个节点。

### 第九步：未满时的逐个插入与满额翻转

`num > 0` 且 `len(v.nodes) < v.num` 时走插入分支：`idx := int32(len(v.nodes))`，`append` 一个 `pairingNode{dp: DistPayload{raw: dist, distance: distance}, child: pairingNull, sibling: pairingNull}`，然后 `v.root = mergeMaxNodes(v.nodes, v.root, idx)` 把它并进堆。当 `len(v.nodes) == v.num` 那一刻，堆首次攒满：`filled = true`，`fmax = v.nodes[v.root].dp.distance`（根就是当前最差候选的距离），`dirtyMax = true`，`dirtyFill = true`。这一刻之前 `maxDist` 从不参与剪枝，这一刻之后它成为有效上界——`filled` 与 `maxDist` 在同一处一起诞生，这就是它们必须成对的原因。

### 第十步：已满时的换根与旧根孩子的成对归并

堆满之后不再 append。代码先 `oldRoot := v.root`，再 `sub := mergePairsMaxNodes(v.nodes, v.nodes[oldRoot].child)`——把旧根的孩子链成对归并成一棵子树。然后**复用旧根的数组槽位**：`v.nodes[oldRoot] = pairingNode{dp: 新候选的 DistPayload, child: pairingNull, sibling: pairingNull}`，即把最差候选直接覆盖成新候选，再把刚归并好的 `sub` 与新根合并：`v.root = mergeMaxNodes(v.nodes, sub, oldRoot)`。

这个顺序很讲究。必须先 `sub := mergePairsMaxNodes(...)` 把旧根的孩子收拢，再覆盖旧根槽位；否则孩子链会随着 `dp` 一起被覆盖掉，整棵子树丢失。覆盖时把 `child` 与 `sibling` 都置 `pairingNull`，是因为旧根原来的孩子已经被 `sub` 接管，新根要从干净的索引开始参与合并。合并后若新的根距离 `newMax < fmax`，说明最差候选变优了，更新局部 `fmax`、`dirtyMax = true`——上界单调收紧，与标准聚合器一致。

### 第十一步：num 等于零时的最小堆路径

`num == 0` 表示不限制条数，没有淘汰上限，也不需要"最差候选"。此时走另一条分支：`idx := int32(len(v.nodes))`，append 节点，`v.root = mergeMinNodes(v.nodes, v.root, idx)`。节点数不受 `num` 约束，只随有效候选增长；`filled` 永远是假，锁外快筛与满额 `break` 都不生效。这条路把配对堆退化成一个纯最小堆：每次插入只做一次 `mergeMinNodes`，收尾时依次弹根就是升序。对照标准聚合器在 `num == 0` 时把 `maxDist` 停在 `math.MaxFloat64`、切片聚合器在 `buildResultLocked` 里跳过 `top[:num]` 截断——四种实现对"零表示不限"的语义一致。

### 第十二步：上界与 filled 的回写

循环结束后，`if dirtyMax { v.maxDist.Store(math.Float64bits(fmax)) }`，`if dirtyFill { v.filled.Store(true) }`。注意 `dirtyFill` 只在首次攒满那一刻为真，之后换根不再设置它——`filled` 一旦为真就不再翻转，是单调的状态。`dirtyMax` 则在每次新根距离更优时为真。两个回写都在锁内完成，读侧在锁外看到的是 Either 旧值或新值，不会出现"标记已置但上界还是旧值"的撕裂——因为两者在同一次临界区里写入，而快筛读的是两个独立原子，最坏情况是多做一次进锁或无谓跳过一条，不会破坏结果正确性。

### 第十三步：Result 从差到好倒填

`Result` 先 `closed.Store(true)` 再进锁，`putAggrSeen(v.visited)` 归还映射、`visited = nil`，`res := v.result`、`v.result = nil`（通常 `result` 一直是空切片，这里是沿用其他聚合器的收尾形状）。`num > 0` 时取 `k := len(v.nodes)`，若 `k > 0` 先确保 `res` 容量够（够就 `res[:k]`，否则新建长度 `k` 的切片），然后 `for i := k - 1; i >= 0; i--`：每次把堆根 `v.nodes[v.root].dp.raw` 写到 `res[i]`，再 `v.root = mergePairsMaxNodes(v.nodes, v.nodes[v.root].child)` 弹掉根、重整剩余堆。

因为 `num > 0` 维护的是最大堆，根是当前最差候选；从后往前倒填意味着最差的落到最后一位，最优的落到下标零——结果与标准聚合器一样是距离升序。`num == 0` 时维护的是最小堆，改成从下标零开始正序填根，同样得到升序。两条路径的差别只在遍历方向，弹根后重整都走 `mergePairs*Nodes`。

### 第十四步：节点归还与两个查询方法

弹出结束后，若 `v.nodes != nil` 且 `cap(v.nodes) <= maxAggrPrealloc`，就 `clear(v.nodes)` 后 `pairingArenaPool.Put(v.nodes[:0])`；容量超标的大数组不归还，直接置 nil 交给 GC。`v.root = pairingNull` 复位。收尾返回 `&payload.Search_Response{Results: res}`。`hasResults` 进锁看 `len(v.nodes) > 0`，`uniqueCount` 进锁返回 `len(v.visited)`——因为 `visited` 记录了每个入选 ID，它的长度天然就是去重后的数量，不需要像切片聚合器那样现场建映射数一遍。

<figure class="wiki-viz" data-viz="vald-pairing-state" data-kind="collection-state" data-title="堆内此刻的 Top-k 与待归并根列表状态：filled 前后节点数与上界的变化"></figure>

## 一次操作里数据怎么变

设 `num = 3`、三副本场景，转发 `fnum = 3`，某 agent 回包距离序列是 `[0.05, 0.30, 0.90]`（升序），此前堆里已有三条 `[0.10, 0.25, 0.42]`、`filled = true`、`maxDist = 0.42`。

1. **快筛**：`filled` 为真，`result[0] = 0.05 < 0.42`，通过。若回包第一条是 0.50，整包在这里返回，后面都不发生。
2. **进锁快照**：`fmax = 0.42`，`filled = true`，`visited` 里是前三个 ID。
3. **第一条 0.05**：`0.05 < fmax`，ID 未见过，写入 `visited`。堆已满（`len(nodes) == 3 == num`），走换根路径：`oldRoot` 指向距离 0.42 的节点，`sub = mergePairsMaxNodes(nodes, nodes[oldRoot].child)` 把它孩子收拢；把该槽位的 `dp` 覆盖为 0.05、`child`/`sibling` 清零，再 `root = mergeMaxNodes(nodes, sub, oldRoot)`。新根距离 0.25（`0.30` 那棵树的最大根，或归并后的最大者）小于 `fmax`，`fmax = 0.25`、`dirtyMax = true`。
4. **第二条 0.30**：`0.30 >= fmax(0.25)`，`break`——后面的 0.90 不看。这一步依赖回包有序。
5. **回写**：`maxDist.Store(Float64bits(0.25))`，`filled` 已是真不再写。堆内三条节点的距离变成 `{0.05, 0.10, 0.25}`，上界收紧到 0.25。
6. **Result**：最大堆根是 0.25，倒填 `res[2] = 0.25`、弹根重整；再取 0.10 填 `res[1]`、再取 0.05 填 `res[0]`。返回 `[0.05, 0.10, 0.25]` 的升序列表。
7. **归还**：`clear(nodes)`、容量未超标则放回 `pairingArenaPool`，`visited` 归还 `aggrSeenPool`，`root` 复位为 `pairingNull`。

对照"整包被拒"的反例：若当前上界已是 0.25，新回包第一条 0.30，快筛一步返回，既不开锁、不读 `visited`、也不碰 `nodes` 与任何原子变量。一次 `Send` 的全部代价是一次 `filled.Load`、一次 `maxDist.Load` 和一次浮点比较。两波广播带回的回包里，只有极少数能挤进当前 Top-k——配对堆把绝大多数挡在锁外，这正是它在高 QPS 下仍有价值的原因。

### 三次状态变化的归属

把一遍走完，真正被改的状态只有三处：`nodes` 数组里那个被复用的槽位（换根）、`visited` 映射（新 ID 入表）、`maxDist` 原子位（末位变优时回写）。`filled` 只在首次满额时动一次。四者分别由换根路径、去重判断、上界检查、满额翻转 owning，彼此不混淆。排障时也能按现象定位：结果不对看 `nodes` 的堆序与弹根方向，重复 ID 看 `visited`，剪枝过猛看 `maxDist` 与 `filled` 的配对。

### num 等于零的对照：最小堆一路弹到底

上面这条走的是 `num > 0` 的最大堆路径。若把 `num` 设为零，语义就从"只保留十条"变成"不限制条数"，整条路径跟着换方向。没有淘汰上限，`filled` 永远是假，锁外快筛与满额 `break` 都不生效；`Send` 里每个有效候选都 append 一个新节点，再 `v.root = mergeMinNodes(v.nodes, v.root, idx)` 并进最小堆，根始终是当前最近的那条。

`Result` 的弹根也跟着对称：`for i := range k` 从下标零开始正序填，每次取最小堆根写到 `res[i]`，再用 `mergePairsMinNodes` 把剩余孩子重整成一棵。最小堆根依次是 0.05、0.10、0.25……正序填出来天然就是升序，不需要最大堆那条倒填技巧。两条路径共用同一套 `pairingNode` 数组与成对归并骨架，差别只在比较方向与遍历方向——这正是把 `merge*` 函数拆到 `pairing_heap.go` 单独复用的价值：一份结构代码，服务两种 Top-k 语义。

## 关键取舍

**换根 vs 搬移。** 配对堆满额后改索引、复用槽位，摊还写入更轻；有序切片每次插入 `copy` 搬移 `O(n)` 元素。配对堆为此付出的是树形结构更脆弱——合并顺序写反（`sub` 先算还是先覆盖旧根）会直接丢子树，而切片的 `copy` 语义直观得多。

**两趟成对归并 vs 单趟线性合并。** `mergePairs*Nodes` 先把孩子两两配对再收束，摊还代价优于逐个线性合并；代价是代码要维护两套循环，且必须清空旧 `sibling` 防止残留链串进新树。这是"用实现复杂度换渐近复杂度"的典型取舍。

**原子 filled vs 进锁判满。** 单独留一个原子位，让"堆满没有"能在锁外判断，快筛因此可以完全不进锁；代价是 `filled` 与 `maxDist` 必须在同一临界区里一起更新，否则读侧可能看到不一致的组合。标准聚合器不需要这个位，因为它用"结果切片长度达到 `num`"表征满额，而那是锁内状态——它把满额判断放进锁里，换来少一个原子位。

**池化 arena vs 逐节点分配。** 节点放 `[]pairingNode` 并整块归还池，高 QPS 下分配次数被摊薄；代价是索引越界靠纪律保证，且归还前要 `clear` 防止旧 `DistPayload` 把整个响应对象钉在池里。`maxAggrPrealloc` 这道归还门槛则防止大数组污染全局池。

## 边界与常见误解

- **以为配对堆里有指针，其实节点用 `int32` 索引互指**：`pairingNode` 的 `child`/`sibling` 都是 `int32`，`pairingNull = -1` 是唯一哨兵。整块节点数组可以清空归还池，不需要逐个释放节点对象。
- **以为 `mergeMaxNodes` 会重排数组，其实它只改两个索引**：`nodes[b].sibling = nodes[a].child` 与 `nodes[a].child = b` 两行完成合并，`dp` 一个都不搬。理解这一点才知道为什么数组式堆能省掉指针和搬移。
- **以为 `num > 0` 时堆是最小堆，其实是最大堆**：根是"当前最差候选"，这样新候选才能一眼比较、直接换根；只有 `num == 0` 的不限条数路径才走 `mergeMinNodes` 建最小堆。
- **以为快筛只看 `maxDist` 就够了，其实必须带 `filled.Load()` 前提**：堆没满时不存在"最差候选"，`maxDist` 的零或旧值没有意义。`filled` 单独占一个原子位正是为了让这道判断能在锁外完成。
- **以为换根时可以先覆盖旧根再归并孩子，其实顺序会丢子树**：必须先 `sub := mergePairsMaxNodes(nodes, nodes[oldRoot].child)` 收拢孩子链，再覆盖旧根槽位；`child`/`sibling` 清零是因为旧孩子已由 `sub` 接管。
- **以为 `Result` 直接按堆序输出，其实要倒填**：`num > 0` 的最大堆根是最差候选，必须 `for i := k-1; i >= 0; i--` 从后往前写，最优才落到下标零。`num == 0` 的最小堆才是正序填。
- **以为 `uniqueCount` 要现场去重，其实直接返回 `len(visited)`**：`visited` 在 `Send` 时就按 ID 挡住重复，长度天然是去重数；这与 `valdSliceAggr.uniqueCount` 每次建映射现数形成对比。

## 源码落点

配对堆的结构与合并原语全在 `pkg/gateway/lb/handler/grpc/pairing_heap.go`：`pairingNode`、`pairingNull`、`defaultPairingArenaCap`、`pairingArenaPool` 与四个合并函数 `mergeMinNodes`、`mergeMaxNodes`、`mergePairsMinNodes`、`mergePairsMaxNodes`。聚合器主体在 `pkg/gateway/lb/handler/grpc/aggregation.go` 的 `valdPairingHeapAggr`、`newPairingHeap`、`Send`、`Result`、`hasResults`、`uniqueCount`；共用的 `DistPayload`、`rankable`、`aggrSeenPool`、`putAggrSeen`、`maxAggrPrealloc` 也在同文件。分派入口是 `pkg/gateway/lb/handler/grpc/search.go` 的 `selectAggregator`，它把 `Search_PairingHeap` 映射到 `newPairingHeap`。

## 参考

- [Vald 官方文档：搜索聚合算法配置](https://vald.vdaas.org/docs/)
- [Vald GitHub 源码仓库](https://github.com/vdaas/vald)
- [配对堆：一种可合并的堆数据结构（OEIS 相关综述）](https://en.wikipedia.org/wiki/Pairing_heap)

## 与主核 / AI 的关系

这一页讲的是"用数据结构把热路径变便宜"：配对堆把 Top-k 合并的写入从"搬移元素"变成"改两个索引"，用池化数组消掉逐节点分配，用两个原子位把满额判断与剪枝挡在锁外。对 AI 应用而言，检索合并层是每次 RAG 查询都要走的热路径，vald 的配对堆给出三条可迁移经验：让最差候选常驻可快速替换的位置、把节点放在可整块复用的连续内存里、把"是否达到淘汰阈值"做成锁外可读的原子标记。但要记住它的前提——回包有序、距离无 `NaN`、换根顺序不能颠倒；树形结构比有序数组更脆弱，一旦合并顺序写错，丢的不是性能而是候选本身。对照到 agent 的检索合并层，这三项分别对应"最差者常驻替换位""内存池化""阈值的原子化"——少任何一条，"摊还更便宜"都会以某种形式反噬正确性。

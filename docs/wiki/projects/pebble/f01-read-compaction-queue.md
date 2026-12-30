---
project: pebble
feature: read-compaction-queue
title: "Pebble 的 readCompactionQueue（94 行）：长度 5 的定长数组加一个占用前缀 size；add 合并重叠区间并挤掉最老的一条，combine 从旧队列并新队列，remove 从队头取出"
page_type: feature
schema_version: 2
refs:
  - path: read_compaction_queue.go
    symbols: [readCompactionQueue, readCompactionMaxQueueSize, queue, size, combine, add, shiftLeft, remove, readCompaction, base, Compare, newQu, start, end]
---

# Pebble 的读压缩队列：只保留最近五个不重叠区间的定长数组

## 先讲个场景

Pebble（CockroachDB 的 LSM 存储引擎，Go 实现）里，「读压缩」是迭代器读得多了之后给数据做的一种整理：它把某个 `[start, end]` 区间交给后台压缩，好让后续扫描不必翻过许多层。这些区间会被记在一个很小的队列里——`readCompactionQueue`。

它的设计非常直白：**队列长度固定为 5，队列里的五个区间两两不重叠，队头最老、队尾最新。** 新来的区间若与某个已有区间重叠，就把那条旧的删掉（因为新来的覆盖了同一段钥匙空间）；队列满了再挤掉最老的一条。这张清单就是「最近读过的五个热点区间」。

放在一条读路径上看更直观：一个迭代器扫描一段键区间，当它发现某个文件被反复 seek、其「允许 seek 次数」被耗到零时，就会把那个文件的区间记进自己的 `pendingCompactions`；迭代器关掉时，这些待压缩条目被合并进数据库的 `readCompactions`。数据库后台在看到没有刷写任务时才会从队列里取一条、试着排一次读压缩。

之所以要有这个队列，是因为「哪些区间值得压」是读侧才知道的信息，但真正执行压缩的是后台。队列就是这两边之间最多五条的小信箱；它要做的取舍全是「最多五条怎么保留」。

## 一句话职责

- 队列是一个 `[5]*readCompaction` 的定长数组加 `size`，不变式是「前 `size` 个槽非 `nil`，且按插入顺序排列」。
- `add` 装一个新条目：先把与它重叠的旧条目清掉、再 `shiftLeft` 补齐空位、最后放进去（满则先左移一位腾出末尾）。
- `combine` 把一份较新的队列合并进较旧的那份，逐条走 `add`；`remove` 从队头取出并整体左移。

## 机制是什么

### 三个成员

| 名称 | 类型 | 说明 |
|---|---|---|
| `readCompactionMaxQueueSize` | `const = 5` | 队列上限；注释说只对「最近读过的区间」做压缩 |
| `queue` | `[5]*readCompaction` | 定长数组，前 `size` 个元素非 `nil` |
| `size` | `int` | 占用个数，`≤ 5` |

`readCompaction` 本身有三个字段：`level`、`start`/`end` 两字节区间、`tableNum`（带这个压缩的文件编号）。队列比较区间用的是一个 `cmp base.Compare` 回调——也就是调用方传进来的比较器，不是写死的字节序比较。

### `add` 的判重不是排序

`add` 拿新条目 `rc` 与队列里已有的 `sz` 个元素逐一比较：先把两个区间的左端按 `cmp` 排好（起点小的那个当 `left`），再检查 `cmp(right.start, left.end) <= 0`。**相等也算重叠**——新区间的起点正好落在旧区间的终点上时，旧的会被删。这里没有对已有元素排序的步骤，所以「顺序」只是插入顺序，不是区间大小顺序。

### `shiftLeft` 是搬空位

删除会在数组中间留下 `nil`，于是 `shiftLeft` 从前往后找第一个 `nil` 的位置（`nilPos`），遇到后面的非 `nil` 就往那个空位搬一个、并把原位置清空，直到满前缀重新连上。代价是每次搬都只有五个槽位，注释指出「因为最大长度是 5，这个搬动很便宜」。

### 满了怎么腾位置

`add` 的最后一步：如果 `size == 5`，就 `copy(queue[0:], queue[1:])` 把整体左移一位、把 `queue[4]` 留给新条目；否则只 `size++` 并把新条目写到 `queue[size-1]`。所以**满了之后挤掉的是队头那条最老的**。

<figure class="wiki-viz" data-viz="pebble-f01-read-compaction-queue" data-kind="flow-chart" data-title="Pebble 的 Read Compactions 队列：最多五条、只保留不重叠区间的区间表"></figure>

## 数据结构长什么样

### 队列的槽位模型

```
下标:    0      1      2      3      4
       [ rcA ] [ rcB ] [ rcC ] [ nil ] [ nil ]
        \\_____ 前 size=3 个为占用前缀 ______/
```

- `queue` 是数组不是切片，长度永远是 5，不存在「扩容」；容量不够时不是报错而是按上面的规则挤掉一条旧记录。
- `size` 与数组内容有不变式：**前 `size` 个槽非 `nil`、后面全是 `nil`**。删元素时会暂时破坏它，`shiftLeft` 的作用就是把它补回来。
- 队头 `queue[0]` 是最老的（`remove` 取的就是它），队尾 `queue[size-1]` 是最新的（`add` 放的就是它）。

### `readCompaction` 的三个字段

| 字段 | 说明 |
|---|---|
| `level` | 这个压缩发生在哪一层 |
| `start`、`end` | `[start, end]` 区间，注释说明「用来去重」 |
| `tableNum` | 关联的文件编号；文件已不在该层时跳过这条压缩 |

`tableNum` 与 `level` 只被下游的 `pickReadTriggeredCompactionHelper` 用来判断这条压缩还值不值得做；队列本身只关心 `start`/`end`。

### 被谁用

`db.go` 的 `compact` 结构里有一个字段 `readCompactions readCompactionQueue`；`iterator.go` 的 `Iterator` 自己有一份 `readSampling.pendingCompactions readCompactionQueue`。也就是说，**迭代器在采样时把待做的压缩暂存在自己的队列里，关闭时再合并进数据库级别的队列**。两个队列是同一个类型。

三条不变式

1. **占用的永远是一个连续前缀**：下标 `[0, size)` 里的槽非 `nil`，其后全为 `nil`。这是注释里写的不变式；删除导致的空位要立刻靠 `shiftLeft` 补上。
2. **区间两两不重叠**：新条目与原条目按 `cmp` 比，起点等于旧终点的情形也算重叠；重叠时旧条目被置 `nil`。
3. **顺序是插入顺序**：`queue[0]` 最老、`queue[size-1]` 最新；队列不按区间的左端排序，所以不能假设前面的条目「更小」。

### 与其它压缩队列的区别

读写路径上还有别的「待办」结构，这个队列的特别之处在于它是**按区间**而不是按文件排队的：同样一个文件，被扫过不同的键区间，可能产生多条不同的读压缩条目；它们靠「区间重叠」判重，而不是靠文件编号去重。也正因为按区间排队，条目的 	ableNum 只有在真正去排一次压缩时才被用来核对「这个文件还在不在这一层」。

### 谁在维护「不重叠」这条不变式

不是数据结构本身的字段约束，而是 dd 的循环：每加入一条，先把与它重叠的旧条目清成 
il。因此如果绕开 dd 直接写 queue[i]，重叠条目就会留在队列里；shiftLeft 只负责「洞」，不负责「重叠」。这一点在读 
emove 与 combine 时同样成立：它们不会重新检查区间关系。
## 怎么实现的

### `combine`：把较新的一份并进较旧的一份

```go
func (qu *readCompactionQueue) combine(newQu *readCompactionQueue, cmp base.Compare) {
	for i := 0; i < newQu.size; i++ {
		qu.add(newQu.queue[i], cmp)
	}
}
```

接收方 `qu` 是较旧的队列，参数 `newQu` 是较新的。循环把 `newQu` 里的每一条按顺序 `add` 进 `qu`。因此合并的结果受 `add` 的规则支配：新来的会替换掉重叠的那些旧条目，满了还会挤掉最老的。

### `add` 的逐条比较

对 `i := 0; i < sz; i++`，取 `left := qu.queue[i]`、`right := rc`；若 `cmp(left.start, right.start) > 0` 就交换两者。再判 `cmp(right.start, left.end) <= 0` 决定是否重叠：重叠则 `qu.queue[i] = nil` 并且 `qu.size--`。注意这里只判一次——**两个相邻区间若首尾相接也算重叠**，因为用的是 `<=`。

### `shiftLeft` 的填空

从 `i := 0` 走到 `4`：先记住第一个 `nil` 的下标；此后每遇到一个非 `nil` 元素就把它搬到 `nilPos` 上、旧位置清空、`nilPos` 前进一格。做一次就能把中间所有洞补上。

### `remove` 的取头与左移

`size == 0` 返回 `nil`；否则 `c := qu.queue[0]`，`copy(qu.queue[0:], qu.queue[1:])`，`qu.queue[qu.size-1] = nil`，`qu.size--`，返回 `c`。它取的是队头（最老的那条），不是最新那条。

### `add` 在满队列时的分支

```go
if qu.size == readCompactionMaxQueueSize {
	copy(qu.queue[0:], qu.queue[1:])
	qu.queue[qu.size-1] = rc
} else {
	qu.size++
	qu.queue[qu.size-1] = rc
}
```

两种情况都写到 `qu.queue[qu.size-1]`：满的时候 `size` 不变（仍是 5）、先左移腾出第 4 槽；不满的时候先 `size++` 再写。这个写法让两个分支共用最后一行。

### 

### 与 `readCompaction` 的关系

队列只存指向 `readCompaction` 的指针；`readCompaction` 有 `level`、`start`、`end`、`tableNum` 四个字段。队列判重只读 `start` 与 `end`；`level` 与 `tableNum` 只有下游 `pickReadTriggeredCompactionHelper` 用——它拿 `overlapSlice` 去找 `level` 上的文件，比 `TableNum` 是否一致，不一致就跳过这条压缩，继续取下一条。

### 两个持有者

| 持有者 | 字段 | 生命周期 |
|---|---|---|
| `DB.compact`（`db.go`） | `readCompactions readCompactionQueue` | 全库一份，由多个迭代器合并进来 |
| `Iterator.readSampling`（`iterator.go`） | `pendingCompactions readCompactionQueue` | 每个迭代器一份，`Close` 时并入前者 |

两处是同一种类型，操作也相同：`add` 与 `size` 在 `iterator.go` 里被读，`remove` 与 `combine` 在 `compaction_picker.go` 与 `iterator.go` 用到。

## 一次操作里数据怎么变

假设队列初始为空。

1. `add(rc1)`：`size` 从 0 到 1，`queue[0] = rc1`。没有比较，也没有 `shiftLeft` 的事。
2. `add(rc2)`，与 `rc1` 不重叠：`sz=1`，比较后不删任何槽；`shiftLeft` 无事可做；`size` 不满 5，直接 `queue[1] = rc2`，`size = 2`。
3. `add(rc3)`，与 `rc1` 重叠：在第一轮比较里 `queue[0]` 被置 `nil`、`size` 减 1；接着 `shiftLeft` 把 `queue[1]`（`rc2`）搬到 `queue[0]`；最后 `size = 2`、`queue[1] = rc3`。**结果是 `rc1` 被新来的 `rc3` 顶掉，`rc2` 保留。**
4. 这样一直加到 `size == 5`。再 `add(rc6)` 且都不重叠时，走满队列分支：整体左移、`rc6` 写到 `queue[4]`；队头 `rc1` 被挤出。

再看合并：迭代器关闭时调 `db.mu.compact.readCompactions.combine(&i.readSampling.pendingCompactions, i.cmp)`，把自己的待压缩条目逐条交给数据库队列。合并之后的数据库队列仍满足「最多五条、两两不重叠、最近的在队尾」。

最后看消费：`compaction_picker.go` 的 `pickReadTriggeredCompaction` 在批量循环里 `env.readCompactionEnv.readCompactions.remove()` 逐条取出，交给 `pickReadTriggeredCompactionHelper` 判断是否值得做；它还会在「正在刷写」或队列为空时直接返回 `nil`。这就是队头取出、逐条挑的真实使用方式。

### 为什么满队列分支要把 `size` 保持为 5

`if qu.size == readCompactionMaxQueueSize` 时执行的是 `copy(qu.queue[0:], qu.queue[1:])` 与 `qu.queue[qu.size-1] = rc`：第一句把 1..4 号槽搬到 0..3、4 号槽因此被复制为空；第二句把 `rc` 写进 4 号槽。`size` 不增不减，仍为 5。走 `else` 的那支则是 `qu.size++` 再写 `queue[size-1]`。两个分支共用「写到 `queue[size-1]`」这一句，只是 `size` 的处理不同。

### `add` 里循环的变量都是谁

`sz := qu.size` 是进入时拷的局部量；循环里如果删了条目会 `qu.size--`，但循环上界用的是 `sz`，所以不会因为 `size` 变小而少看元素。循环结束后才做 `shiftLeft` 与写新条目。这个「先扫完、再补洞、再放入」的三段顺序，是 `add` 能在一个循环里处理多条重叠的原因。

再看「删除之后再 `add` 不重叠的新条目」：假设 `queue` 是 `[rc2, rc3]`、`size=2`，新 `rc4` 与两者都不重叠。循环 `i=0,1` 各比较一次，都不删；`shiftLeft` 无事发现；`size` 不满 5，于是 `queue[2] = rc4`、`size=3`。插入顺序保持为「最老在 0」。这个例子说明 `shiftLeft` 只在有洞时才真正搬东西；无重叠时它只是空转一遍。

再看一个「重叠且满了」的组合：`queue` 有五个条目、新 `rc` 与 `queue[2]` 重叠。循环里 `i=2` 时删掉它为 `nil`、`size` 变 4；`shiftLeft` 把 `queue[3]`、`queue[4]` 各往左搬一格，空位补到 3；最后 `size` 不满 5（是 4），所以走 `else`：`size++` 成 5、`queue[4] = rc`。结果是「满了」的状态又回来了，队头那条没有被挤掉——因为删除已经给它省出一个位置。

对照一下「五个都不重叠」的情形：`size=5`、循环一轮前后都不删、`shiftLeft` 无事可做，于是走满队列分支，整体左移把最老的挤掉、新条目放末尾。两种情形都是把新条目放进去，区别只在是否真的丢掉了旧条目。

## 关键取舍

- **定长数组加占用计数，而不是切片。** 五个元素足够小，用数组免去扩容与指针间接；代价是「满了」这件事要显式处理（挤掉最老一条），而不是自动涨容量。
- **只保留最近的五条。** 注释说目标是「只对最近读过的区间做压缩」；代价是更早的热点会被挤掉，需要重新被读到才会再入队。
- **重叠即删旧。** 新条目覆盖了同一段钥匙空间，旧的那条就没必要再做；代价是队列不会告诉你「曾有哪些区间被合并过」。
- **用调用方的 `cmp` 做比较。** 比较器来自数据库选项（可以自定义字节序），于是队列本身不假设任何排序规则；代价是所有相关方法都要多带一个 `cmp` 参数。
- **删除后靠 `shiftLeft` 维护「占用前缀」不变式。** 不搬到下标 0、只做最小搬动；代价是每次 `add` 都可能多走一遍五格扫描。

## 边界与常见误解

- **以为队列会按区间起点排序：** 不会，它只按插入顺序排列；判重时才用 `cmp` 比左右端。
- **以为首尾相接不算重叠：** 用的是 `<=`，起点等于旧终点也算重叠，旧条目被删。
- **以为满了会扩容：** 不会，满了就 `copy` 左移、挤掉最老的 `queue[0]`。
- **以为 `remove` 取最新的一条：** 它取的是 `queue[0]`，最老的那条。
- **以为 `size == 0` 时 `remove` 会返回错误：** 它返回 `nil`。
- **以为队列两两不重叠是天然成立的：** 这是 `add` 维护出来的结果；如果直接改数组也能绕开它。
- **以为 `combine` 会把参数里的元素也清掉：** 它只读 `newQu.queue[i]` 并调用 `add`，不会修改 `newQu` 本身（`newQu` 的条目被读走，但它的 `size` 与槽位不变）。

- **以为队列里有重复区间也不在乎：** 这条不变式是靠 `add` 维护的，直接改数组就能破坏它。
- **以为 `combine` 会清空它的参数：** 它只读 `newQu.queue[i]` 并调 `add`，不修改 `newQu` 自己。
- **以为队列会按区间大小排序：** 仅按插入顺序排，`queue[0]` 是最早加进来的那条。
- **以为满了后会丢新来的：** 满了也不丢新的，它丢的是最老的 `queue[0]`。
- **以为合并之后两个队列会成为同一份：** `combine` 只把 `newQu` 的条目逐条 `add` 进来，两个队列对象本身互不相干，`newQu` 的字段一个也不改。
- **以为区间相等也算重叠：** 只看起点是否落在旧区间内（`start <= end`），两条区间完全一样时也在这条判定里。


## 源码落点

- [常量与两个字段](/D:/opensource-repos/key-value/pebble/read_compaction_queue.go#L8-L29)：`readCompactionMaxQueueSize`、`queue`、`size` 与不变式注释。
- [`combine`](/D:/opensource-repos/key-value/pebble/read_compaction_queue.go#L31-L38)：把 `newQu` 逐条 `add` 进来。
- [`add`](/D:/opensource-repos/key-value/pebble/read_compaction_queue.go#L40-L68)：逐条比较、删重叠、`shiftLeft`、满队列左移。
- [`shiftLeft`](/D:/opensource-repos/key-value/pebble/read_compaction_queue.go#L70-L82)：把 `nil` 洞后的元素搬到空位。
- [`remove`](/D:/opensource-repos/key-value/pebble/read_compaction_queue.go#L84-L94)：从队头取出并整体左移。

## 参考

- [Pebble 源码仓库](https://github.com/cockroachdb/pebble)：`read_compaction_queue.go`，本页全部符号的出处。
- [Pebble 官方文档](https://github.com/cockroachdb/pebble/blob/master/docs/index.md)：本页只用它说明这个项目本身，没有用它作行为断言。

## 与主核 / AI 的关系

这一页是 Pebble 的读压缩队列：94 行、定长 5 的数组加一个 `size`、一条「两两不重叠、按插入顺序」的不变式。需要记住四条边界——**满了挤掉的是队头最老的**、**首尾相接也算重叠**、**`remove` 返回 `nil` 而不是报错**、**顺序是插入顺序而不是排序顺序**。

---
project: boltdb
feature: page
title: page 头与四种标志位
page_type: feature
schema_version: 2
refs:
  - path: page.go
    symbols: [page, pageHeaderSize, branchPageFlag, leafPageFlag, metaPageFlag, freelistPageFlag, typ, leafPageElement, branchPageElement, PageInfo]
  - path: tx.go
    symbols: [Page, page, forEachPage, checkBucket, write, writeMeta]
  - path: bucket.go
    symbols: [Stats, _forEachPageNode, inlineable]
  - path: node.go
    symbols: [read, write, pageElementSize]
  - path: db.go
    symbols: [allocate, pageInBuffer]
  - path: freelist.go
    symbols: [freed, read, write, free]
---

# page 头与四种标志位

## 先讲个场景

线上一个 boltdb 文件出了点怪事：某个 `Get` 偶尔返回一条不该存在的旧值。你手边没有工具，只有这个文件和十六进制查看器。经验告诉你先看页头——每页开头那 16 个字节里，第 8 个字节是 `flags`。于是你在偏移 `0x8000`（第 8 页，页大小 4096）看到 `02 00`，在偏移 `0x9000` 看到 `01 00`，在偏移 `0x0000` 看到 `04 00`，在偏移 `0x2000` 看到 `10 00`。四个值：`0x02`、`0x01`、`0x04`、`0x10`。你把它们念成"叶页、分支页、meta 页、freelist 页"，然后卡在三个问题上。

第一，为什么是这四个数？如果页类型是一个枚举，正常写法是 0、1、2、3 或 1、2、3、4；`0x01 / 0x02 / 0x04 / 0x10` 这个序列中间缺了 `0x08`，明显不是"第几种页"的编号。第二，你自己的程序里明明用 `tx.Page(id)` 打出过第五种类型 `free`，可你在十六进制里找不到任何一个字节写着"free"——这个类型是哪儿来的？第三，`flags` 只有两个字节，那 `count` 也是两个字节；一个 freelist 页里可能有六万多个空闲页号，两个字节怎么装得下？

这三个问题都指向同一个结构。boltdb 全库只有一种页头、一种页结构体，`meta`、`freelist`、`branch`、`leaf` 四种页**不是四种 C 结构体**，而是同一个 `page` 结构体配四种 `flags` 值，靠 `flags` 的位来决定页头之后那段字节该怎么解释。所以读懂这 16 个字节，等于拿到了读整份文件的钥匙：`count` 在不同类型的页上含义完全不同，`overflow` 决定这一页物理上占几页，`ptr` 根本不是数据而是一个地址锚点。而 `free` 那个"类型"压根不在页里——它是 `Tx.Page` 现场问 freelist 得出的结论，页头的 `flags` 一个字都没参与。

这一页要讲的就是这 16 个字节：五个字段各自的宽度与偏移、四个标志位的取值与判定顺序、`count` 在四种页上的四种语义、`overflow` 为什么是"额外页数"而不是"总页数"，以及一个极易被忽略的事实——源码里对"这一页是什么"有**四处不同的判定**，判定顺序还不一致，两位都置的坏页在不同调用点会得到不同的答案。

## 一句话职责

`page` 是 boltdb 唯一的页头结构：`id`（`pgid`，偏移 0，8 字节）标识页号，`flags`（`uint16`，偏移 8）用位标志区分 branch（`0x01`）、leaf（`0x02`）、meta（`0x04`）、freelist（`0x10`），`count`（`uint16`，偏移 10）是元素或条目数量，`overflow`（`uint32`，偏移 12）是"这一页之后还连了几页"，`ptr`（`uintptr`，偏移 16）只提供"页头之后第一个字节"的地址；`pageHeaderSize` 由 `unsafe.Offsetof(((*page)(nil)).ptr)` 算出 16，`typ()` 按 branch → leaf → meta → freelist 的顺序做位测试，全不命中时返回 `unknown<%02x>`。

## 机制是什么

### 它解决什么

**一、把四种页压成一个结构体，读页的代码就不用先知道页类型。** `db.page(id)` 只做一件事：`&db.data[id * pageSize]`，返回 `*page`。它不看 `flags`，也不需要 `switch`。所有调用方拿到的是同一个 `*page`，要判断类型时才调 `typ()` 或自己测位。如果四种页是四个不同的结构体，那么"根据页号取页"就必须先读到类型、再选结构体，而类型本身又在页里——这个自指会让 `db.page` 无法只做地址计算。

**二、让"这一页有几个元素"和"这一页占几页"分开表达。** 元素数量是逻辑量（`count`），物理页数是存储量（`overflow`）。一个大 value 落成一页时 `count = 1`、`overflow = 3`，读的人立刻知道"一条记录，占了四页"。合成一个字段就得牺牲其中一个：要么用元素数推页数（做不到，元素大小不定），要么用页数推元素数（做不到，一页能塞多少条不定）。

**三、让类型判定是 O(1) 的位测试，而不是字符串比较或表查找。** `typ()` 里只有四次 `&` 加一次比较。这对 `Tx.Page`、`Bucket.Stats`、`Tx.Check` 这类"扫全库每一页"的路径很关键：一页一次位测试，六万页就是六万次位测试，成本可以忽略；如果改成"读一个类型字符串再比较"，同样的循环会多出六万次内存比较。

### 它不解决什么

**不提供类型校验和。** `flags` 没有校验和，`count` 也没有。一个被覆写了两个字节的 `flags` 会被 `typ()` 如实翻译成另一个类型或 `unknown<xx>`，读代码不会因此中止——`mmap` 层面 `flags` 只是一个普通的 `uint16`。真正拦坏页的是 `meta.validate`（只管页 0 和页 1）和 `Tx.Check`（只在 `StrictMode` 下跑），普通读路径上没有任何一页做过 `flags` 合法性检查。

**不限制"一页只能有一种类型"。** 结构上 `flags` 是位集合，`0x01 | 0x02 = 0x03` 是合法值，没有任何代码阻止它出现。`typ()` 对此的回答是"branch"，因为 branch 排在最前面；`Bucket.Stats` 的回答是"leaf"，因为它先测 leaf 位。这不是 bug 修补点，而是"位标志 + 判定顺序"这套设计的固有代价：它没有"非法组合"这个状态。

**不表达"这一页现在空闲"。** 页头里没有 free 位。一页被 COW 淘汰之后，它的 `flags` 保持原样，只有 freelist 的 `cache` 里多了一个 `true`。所以从文件字节上你永远看不出某页已经死了——必须结合当前 meta 指向的 freelist 页反查，这也是"用十六进制手工救库"这件事在 boltdb 上格外难的根本原因。

**不管页头之后的字节怎么排。** 元素区怎么切、`pos` 相对谁、key 与 value 谁先，全在 `leafPageElement` / `branchPageElement` 里，页头只负责给出"元素区起点"这个地址（`&p.ptr`）。meta 页和 freelist 页甚至不用元素数组，它们各自有一套完全不同的布局。

### 上下游是谁

- **上游**：`db.page(id)` 与 `db.pageInBuffer(b, id)` 都只按 `id * pageSize` 算地址，不做任何校验；`pageSize` 来自 meta（建库时定死）。`db.allocate` 在返回页缓冲时顺手写 `p.overflow = uint32(count - 1)`——**`overflow` 是分配方写的，不是使用方写的**。
- **下游**：`node.read` 只测 `leafPageFlag` 一位决定 `n.isLeaf`；`typ()` 供 `Tx.Page` 与 `Tx.Check` 报错文案用；`bucket.Stats` 与 `tx.forEachPage` 各自测位决定要不要递归；`p.meta()` 把"偏移 16"硬编码成"meta 起点"。
- **邻居**：`freelistPageFlag` 这一支与 `freelist.read` / `freelist.write` 强耦合——freelist 页的 `count` 不是元素数而是 pgid 条目数，且 `count == 0xFFFF` 时第一个槽改存真实条目数。这个约定只有 freelist 自己和 `Tx.Page` 的显示逻辑知道，别的页类型一概不认。

<figure class="wiki-viz" data-viz="boltdb-page-header-layout" data-kind="struct-layout" data-title="page 头的 16 字节：id/flags/count/overflow/ptr 的偏移、宽度，以及 ptr 为什么只是元素区起点"></figure>

## 数据结构长什么样

### 16 字节页头与五个字段

```go
type page struct {
	id       pgid
	flags    uint16
	count    uint16
	overflow uint32
	ptr      uintptr
}
```

| 字段 | 类型 | 宽度 | 偏移 | 语义 |
|---|---|---|---|---|
| `id` | `pgid`（`uint64`） | 8 | 0 | 页号。等于"页在文件里的偏移除以 `pageSize`" |
| `flags` | `uint16` | 2 | 8 | 位标志：`0x01` branch、`0x02` leaf、`0x04` meta、`0x10` freelist |
| `count` | `uint16` | 2 | 10 | 元素数 / freelist 条目数 / meta 页上无意义 |
| `overflow` | `uint32` | 4 | 12 | 这一页之后额外连着几页（物理页数 = `overflow + 1`） |
| `ptr` | `uintptr` | 8 或 4 | 16 | 不存数据。只用来取"页头之后第一个字节"的地址 |

五个字段在偏移上没有任何填充：8 + 2 + 2 + 4 正好 16，`ptr` 是 8 字节对齐要求的类型，所以它落在 16 也不吃亏。`pageHeaderSize` 写成 `int(unsafe.Offsetof(((*page)(nil)).ptr))` 而不是常量 16，好处是"元素区起点"这个概念被绑在字段上：在 `ptr` 之前加字段，`pageHeaderSize` 自动变大，`node.size`、`freelist.size`、`node.write` 里所有 `pageHeaderSize + ...` 的算式一行都不用改。

32 位平台上 `ptr` 只有 4 字节，结构体大小从 24 变成 20，但 `Offsetof(ptr)` 仍是 16——这正好是"元素区从页头之后开始"想要的答案，也解释了为什么用 `Offsetof` 而不是 `Sizeof`：`Sizeof` 会把 `ptr` 自己的宽度算进页头，32 位下就会把元素区起点错算成 20。

### flags 是位标志，不是枚举序号

四个常量在 `page.go` 里是连在一起声明的：

```go
const (
	branchPageFlag   = 0x01
	leafPageFlag     = 0x02
	metaPageFlag     = 0x04
	freelistPageFlag = 0x10
)
```

值域的形状说明它是一组独立的位：`0x01`、`0x02`、`0x04` 是连续的三位，然后跳到 `0x10`，中间 `0x08` 空着。如果是枚举，不会有空位。空着的原因源码里没有注释，从二进制里能确定的只有：`0x08` 从未被任何页写入过，`0x10` 之后到 `0xFFFF` 都没用——`flags` 虽然是 `uint16`，实际上只用了四位。

另一个必须一起记的事实：`page.go` 里还有第二个常量组，只有一个值——

```go
const (
	bucketLeafFlag = 0x01
)
```

`bucketLeafFlag` 的数值与 `branchPageFlag` 相同，但**它们不在同一个字段里**。`page.flags` 的 `0x01` 表示"这是分支页"；`leafPageElement.flags`（以及内存里的 `inode.flags`）的 `0x01` 表示"这个元素的值是一个子 bucket 头"。两个字段同名不同义、共用数值空间，是这份代码里最容易读串的一处。

### count 在四种页上的四种含义

`count` 是一个 `uint16`，但它的解释权完全在页类型手里：

| 页类型 | `count` 的含义 | 取值上界 | 谁写它 |
|---|---|---|---|
| leaf | 叶页上 `leafPageElement` 的个数 | 65535（`node.write` 里 `>= 0xFFFF` 直接 panic） | `node.write` |
| branch | 分支页上 `branchPageElement` 的个数 | 同上 | `node.write` |
| meta | 无意义。`init` 写 0 只是因为缓冲全零 | — | 没人写 |
| freelist | 空闲 pgid 条目数；等于 `0xFFFF` 时表示"溢出"，真实条目数存在第一个 pgid 槽里 | 65534 条以内直接编码 | `freelist.write` |

freelist 那一行是这套设计里唯一的"字段复用"：`uint16` 装不下 65536 以上的条目数，于是 `count == 0xFFFF` 变成一个哨兵，`freelist.write` 把 `pgid(lenids)` 写进数组第 0 个槽，真正的 pgid 从第 1 个槽开始；`freelist.read` 对应地先判哨兵、再从首槽取真实数量、`idx` 从 1 起。

meta 页那一行的"没人写"值得强调：`init` 里写的是 `p.count = 0`，而 `meta.write` 完全不碰 `count`。所以 `Tx.Page(0).Count` 永远是 0，它不表示"meta 里有 0 个东西"，只表示"这个字段在这一类页上没有定义"。

### overflow 是"额外页数"，不是"总页数"

`db.allocate(count)` 里只有一行相关代码：

```go
p.overflow = uint32(count - 1)
```

所以 `overflow = 0` 意味着"就是这一页"，`overflow = 3` 意味着"从 `id` 起连着四页"。读端统一用 `overflow + 1` 换成物理页数：`tx.write` 里 `size := (int(p.overflow) + 1) * tx.db.pageSize`，`freelist.free` 里 `for id := p.id; id <= p.id+pgid(p.overflow); id++`，`tx.Check` 里 `for i := pgid(0); i <= pgid(p.overflow); i++`。三处都是闭区间加一。

这里有一个显示层的陷阱：`PageInfo.OverflowCount` 直接赋的是 `int(p.overflow)`，没有加一。所以 `Tx.Page` 打出来的 `OverflowCount` 是"额外页数"，一页内容完整的普通叶页打印 `OverflowCount: 0`，不是 1。把它当"总页数"用会把所有大 value 的占用算小一页。

### ptr 是锚点，不是指针

`ptr` 的类型是 `uintptr`，但它从不被读写。存在的唯一理由是提供一个地址：`&p.ptr` 就是"页头之后第一个字节"的地址（因为 `ptr` 在偏移 16）。所有元素数组都从这个地址强转出来：

```go
n := &((*[0x7FFFFFF]leafPageElement)(unsafe.Pointer(&p.ptr)))[index]
```

`p.meta()` 也是同一个手法：`(*meta)(unsafe.Pointer(&p.ptr))`——把偏移 16 当成 meta 的起点。所以"meta 页的 meta 在偏移 16"这件事不是算出来的，而是"`pageHeaderSize` 恰好等于 `ptr` 的偏移"这个巧合被直接利用了。

`leafPageElements()` 有一个反直觉细节：它返回的切片长度是 `0x7FFFFFF`，不是 `p.count`。

```go
if p.count == 0 {
	return nil
}
return ((*[0x7FFFFFF]leafPageElement)(unsafe.Pointer(&p.ptr)))[:]
```

也就是说这个切片"名义上"覆盖了整个地址空间。调用方必须自己用 `p.count` 限界——`cursor.searchPage` 里就是 `sort.Search(int(p.count), ...)`，用 `count` 而不是切片长度当上界。把返回值当"元素列表"直接遍历，会读到页边界之外的字节。

<figure class="wiki-viz" data-viz="boltdb-page-flags-grid" data-kind="matrix-grid" data-title="四个标志位的取值、位占用的空档，以及四处判定对同一 flags 值给出的不同答案"></figure>

## 怎么实现的

### 第一步：页头宽度来自类型，不来自手写常量

`pageHeaderSize` 是这段代码里唯一"算出来的尺寸"。它同时被三个地方依赖：`node.size()` 从它起算节点序列化长度、`freelist.size()` 从它起算 freelist 页大小、`node.write` 用它定位元素数组起点。三处都不写 16，一律引用常量。这条约束的直接后果是：任何往 `page` 里加字段的改动，只要加在 `ptr` 之前，元素区就整体后移，且三处代码自动跟上；加在 `ptr` 之后则完全无效（`Offsetof` 不变），元素区不动，新字段会与元素区重叠。

### 第二步：typ() 的四路位测试与顺序

```go
if (p.flags & branchPageFlag) != 0 {
	return "branch"
} else if (p.flags & leafPageFlag) != 0 {
	return "leaf"
} else if (p.flags & metaPageFlag) != 0 {
	return "meta"
} else if (p.flags & freelistPageFlag) != 0 {
	return "freelist"
}
return fmt.Sprintf("unknown<%02x>", p.flags)
```

四条 `&` 都是"非零即命中"，没有一条要求"只有这一位"。这是位标志的标准写法，代价是顺序成了语义的一部分：`0x03` 会被判成 branch，`0x06` 会被判成 leaf（因为 leaf 在 meta 之前），`0x14` 会被判成 meta。顺序本身不是随便排的——`unknown` 分支要兜住"四位全不命中"，所以四条必须在最后一条之前把所有合法位覆盖完，剩下 `0x08`、`0x20` 之类只能落到兜底。

### 第三步：unknown<%02x> 为什么是"至少两位"

`%02x` 在 Go 的 `fmt` 里是"最小宽度 2"，不是"截断到 2 位"。`page_test.go` 里有一条断言用的正是这个性质：`flags: 20000` 打出来是 `unknown<4e20>`——20000 的十六进制是 `4e20`，四位，原样输出；`flags: 0` 才是 `unknown<00>`。所以这个格式串的意图是"小的值补齐两位、大的值完整显示"，而不是"只看低字节"。手工排障时如果拿 `xxd` 看到 `flags` 是 `0x1000`，`typ()` 会打出 `unknown<1000>`，五个字符，不截断。

### 第四步：Tx.Page 的 free 不来自 flags

这是整页最值得记的一条。`Tx.Page(id)` 的类型判定是两段式的：

```go
if tx.db.freelist.freed(pgid(id)) {
	info.Type = "free"
} else {
	info.Type = p.typ()
}
```

`freed()` 的实现只有一行：`return f.cache[pgid]`——查 freelist 的 `cache` map。所以"free"是**当前时刻的回收状态**，不是页里的持久标记。同一个页，在写事务 A 提交后可能显示 `free`，在一次重启后（`cache` 由 `read` + `reindex` 重建）可能又显示 `leaf`——因为崩溃后 pending 里的页全都被当作可用页写进了新的 freelist 页，而旧页上的 `flags` 从来没被清过。

这也是"四种标志位"这个说法需要修正的地方：页头里只有 branch、leaf、meta、freelist 四种值，`Tx.Page` 能打出的第五种 `free` 来自另一个数据结构。规划里"这些类型都由同一个 page 头的 flags 决定"这句话对前四种成立，对 free 不成立。

### 第五步：Tx.Page 的越界返回 nil, nil

```go
if tx.db == nil {
	return nil, ErrTxClosed
} else if pgid(id) >= tx.meta.pgid {
	return nil, nil
}
```

高于高水位的页号返回 `(nil, nil)`：既不是错误，也没有 info。调用方必须判 `info == nil`，否则下一行 `info.Type` 直接空指针。这是全库少见的"成功但不给结果"的返回形态，和 `freelist.allocate` 返回 0 表示"没有可复用页"是同一套习惯：用零值表达"没有"，而不是用 error 表达。

### 第六步：Tx.Page 读的是 mmap，不是 tx.pages

```go
p := tx.db.page(pgid(id))
```

注意这里调的是 `tx.db.page`，不是 `tx.page`。后者会先查 `tx.pages` 里的脏页缓冲，前者永远从 mmap 取。于是有一个直接影响排障的行为：**在一个写事务里刚 Put 过、还没提交的页，`Tx.Page` 看到的是它在磁盘上的旧版本**——`count` 是旧的、`flags` 可能还是旧的、`overflow` 更是旧的（新页在 `tx.pages` 里，而 mmap 上那个页号可能还没被写过）。`Tx.Page` 的注释写着"只有在可写事务中使用时才是并发安全的"，说的就是这个前提：它假设你能接受 mmap 的快照语义。

### 第七步：meta 页不经过 count 与 overflow

`meta.write` 只设置两个页头字段：

```go
p.id = pgid(m.txid % 2)
p.flags |= metaPageFlag
```

`count` 与 `overflow` 都没碰。`writeMeta` 每次 `make([]byte, pageSize)` 造一个全新缓冲，所以这两项是零。这意味着一个 meta 页的 `overflow` 永远是 0——meta 从不跨页；而 `count` 永远是 0，`Tx.Page` 打出来 `Count: 0`。同理 `init` 里写 meta 用的是 `p.flags = metaPageFlag`（赋值），而 `meta.write` 用 `|=`：在当前实现里两者等价，因为两条路径拿到的缓冲都保证是零值。

### 第八步：node.read 与 node.write 只用一位

```go
n.isLeaf = ((p.flags & leafPageFlag) != 0)
```

注意它**只问 leaf 位**，不问 branch 位。所以一个 `0x03` 的坏页在 `node.read` 眼里是叶页（哪怕 `typ()` 说它是 branch），接下来它会按 `leafPageElement` 去解释元素区，`count`、`ksize`、`vsize` 全是垃圾值，`_assert(len(inode.key) > 0)` 有可能当场 panic，也有可能读出一堆乱码 key 而继续跑。写回时 `node.write` 是对称的：`isLeaf` 为真就 `|= leafPageFlag`，否则 `|= branchPageFlag`——它不会清掉另一个位，所以一个脏页被写成叶页之后，`flags` 可能变成 `0x03`，越修越坏。

### 第九步：Tx.Check 的判据是"两位都没有"

```go
} else if (p.flags&branchPageFlag) == 0 && (p.flags&leafPageFlag) == 0 {
	ch <- fmt.Errorf("page %d: invalid type: %s", int(p.id), p.typ())
}
```

这是全库唯一一处主动检查页类型的地方，但它的判据是"既不是 branch 也不是 leaf"，`0x03`（两位都置）会被静默放过。它也就抓不到"两位都置"这类损坏——要抓得改成"恰好一位"。同一段代码里紧邻的两条检查（`p.id > tx.meta.pgid` 报越界、`reachable` 重复报多重引用）都比这条严格。

### 第十步：Bucket.Stats 的判定顺序与 typ() 相反

```go
if (p.flags & leafPageFlag) != 0 {
	...
} else if (p.flags & branchPageFlag) != 0 {
	...
}
```

`typ()` 是 branch 优先，`Stats` 是 leaf 优先。对一个正常的页两者没有区别（正常页只有一位），但对 `0x03` 的坏页，`Stats` 会把它算成叶页并用 `leafPageElement` 去读 `pos/ksize/vsize`，`typ()` 会把它叫 branch，`node.read` 会把它当叶页，`tx.checkBucket` 会放行。四个调用点、三种结论——这是"位标志 + 各自测位"这套写法的真实代价，也是读这段代码时必须自己建立的一张对照表。

<figure class="wiki-viz" data-viz="boltdb-page-typ-trace" data-kind="trace-path" data-title="同一个 flags 值在 typ()、node.read、Bucket.Stats、Tx.Check 四处判定下的实际走向"></figure>

## 一次操作里数据怎么变

拿一个冷启动的空库（页大小 4096，`init` 之后四页）走一次 `Put` 加提交，只看页头四个字段。起点：页 0、1 是 meta（`flags = 0x04`，`count = 0`，`overflow = 0`），页 2 是 freelist（`0x10`，`count = 0`），页 3 是根叶页（`0x02`，`count = 0`），`meta.pgid = 4`。

| 步 | 动作 | 写入的页 | `id` | `flags` | `count` | `overflow` |
|---|---|---|---|---|---|---|
| 1 | `Put("mode","fast")` | 无（只改内存 inode） | — | — | — | — |
| 2 | `spill` 旧根叶页 3 → `free(2, 页 3)` | 无 | 3 | `0x02` | 0 | 0 |
| 3 | `allocate(1)` 走高水位 → 页 4，`p.overflow = 0` | 页 4（缓冲） | 4 | `0x00`（未写） | — | 0 |
| 4 | `node.write(页 4)`：`flags |= leafPageFlag`、`count = 1` | 页 4 | 4 | `0x02` | 1 | 0 |
| 5 | 提交 freelist：`free(2, 页 2)`，`size()` = `pageHeaderSize + 8 × 2` = 32 字节 → `allocate(1)` = 页 5 | 页 5 | 5 | `0x00` | — | 0 |
| 6 | `freelist.write(页 5)`：`flags |= freelistPageFlag`、`count = 2`（页 3 与页 2） | 页 5 | 5 | `0x10` | 2 | 0 |
| 7 | `writeMeta`：`txid = 2` → `2 % 2 = 0` → 页 0 | 页 0 | 0 | `0x04` | 0 | 0 |
| 8 | 事务结束，`Tx.Page` 复查 | — | — | — | — | — |

第 8 步之后，`Tx.Page` 对这几个页号的输出是：页 0 → `Type: "meta"`、`Count: 0`；页 1 → `"meta"`（旧的那份，`txid` 还是 1）；页 2 → `"free"`、`Count: 0`；页 3 → `"free"`、`Count: 0`；页 4 → `"leaf"`、`Count: 1`；页 5 → `"freelist"`、`Count: 2`。页 6 及以上 → `(nil, nil)`，因为 `meta.pgid = 6`。注意页 2 与页 3 报 `free` 的时刻：它们在第 2 步与第 5 步被 `free` 进 pending，同时写进 `cache`；`freed()` 查的正是 `cache`，所以提交之后立刻就是 `free`，不用等 `release` 把它们搬进 `ids`。

三点值得留意。

**第一，页 2 与页 3 的 `flags` 在第 2、5 步之后一个字节都没变。** 它们显示为 `free` 完全靠 `cache`。如果你把这两个页的字节抠出来单独看，页 3 仍然是一个 `count = 0` 的合法叶页，页 2 仍然是一个 `count = 0` 的合法 freelist 页——"死页"在字节层面是看不出来的。

**第二，`count` 的含义在第 6 步换了一次。** 页 4 的 `count = 1` 是"一个元素"，页 5 的 `count = 2` 是"两个空闲页号"。同一个字段，同一个文件，相隔一页就要换一套解释。

**第三，页 4 在被 `node.write` 之前 `flags` 是 `0x00`。** `db.allocate` 拿到的缓冲是零值（`pagePool` 取出的缓冲在回池前被逐字节清零，`make` 出来的也是零），所以"分配后、写之前"的页头是 `flags = 0`、`count = 0`——一个 `typ()` 会报 `unknown<00>` 的页。这个中间态只在事务内部存在，不会落盘（`tx.write` 只写 `tx.pages` 里的页，而那些页在写之前都已经过 `node.write` 或 `freelist.write`）。

### 大 value 的跨页形态

`Put` 一个 9000 字节的 value 时，`node.size()` 会算出超过一页，`spill` 里 `split` 切不开（`splitTwo` 在 `len(n.inodes) <= minKeysPerPage*2` 时直接返回 `nil`，单条记录根本碰不到分裂），于是 `tx.allocate` 按 `(n.size()/pageSize)+1` 要页。`db.allocate(3)` 里 `p.overflow = 2`，物理上占 3 页；`tx.write` 按 `(2+1) * pageSize` 一次写出三页；`freelist.free` 释放时按 `id` 到 `id+2` 三页一起挂进 pending。整条链上只有第一个页头有 `flags` 与 `count`，后两页是纯数据，它们在前 16 字节上的位置恰好是 value 的中间字节——**看起来像页头，但不是页头**。`Tx.Page` 对后面两个页号照样会返回一个 `PageInfo`，但 `Count` 与 `OverflowCount` 是从 value 中间字节读出来的垃圾值。这是 `Tx.Page` 的一个真实局限：它无法识别"页号落在一个溢出页内部"。

## 关键取舍

### 取舍一：位标志而不是枚举，代价是"非法组合"没有定义

如果 `flags` 是枚举（1/2/3/4），那么 `0x03` 这种值就是非法的，`typ()` 可以显式返回 `invalid<03>`，`Tx.Check` 也能一眼抓住。代价是判定退化成"相等比较"，而"相等比较"没法表达"一页既是 A 又是 B"这类未来可能的组合（比如给页加一个"已加密"位）。

现在拿到的是：类型判定是四次位测试，快且省内存；坏页只能靠"四位全不中"被识别成 `unknown`；"两位都中"这个状态在四个调用点得到三种不同答案。**用"快 + 可扩展"换掉了"非法状态可识别"**。要补这一课只能在 `Tx.Check` 里加"恰好一位"的判断，而那是 `StrictMode` 才跑的路径。

### 取舍二：一个结构体承载四种页，代价是字段语义随类型漂移

`count` 在叶页是元素数、在 freelist 页是条目数、在 meta 页无意义；`overflow` 在普通页是"额外页数"、在 meta 页恒 0；`ptr` 只在叶页/分支页是元素区起点、在 meta 页是 meta 起点。四个字段，三套解释。

换成"四个结构体 + 一个公共前缀"会怎样：`db.page(id)` 就得先读到类型、再转成对应结构体，而类型本身要靠读页头——多一次解引用、多一个 `switch`，且每种结构体都要重复声明 `id` 与 `flags`。**用"字段含义随类型漂移"换掉了"每类页一个类型"**，这在只有四种页、且四种页的公共前缀确实是同一个头的时候是划算的。

### 取舍三：`free` 不进页头，代价是"页的死活"依赖外部状态

如果页头里有 free 位，那么手工排障时一眼能看出死页，`Tx.Check` 也能直接扫出"标记为 free 但仍可达"的矛盾。代价是每释放一页都要原地改那一页的页头——而 COW 的全部意义就是"不原地改旧页"。一旦原地改 `flags`，一个还活着的读事务就可能读到"页被标死但内容还在"的中间态，而这正是要避免的。

现在拿到的是：旧页字节完全不动，死活只记在 `freelist.cache` 里；重启后 `cache` 由磁盘上的 freelist 页重建，pending 全变可用。**用"死活不可从单页字节判定"换掉了"对旧页的原位写"**，这一条是 COW 设计的硬约束，不是疏忽。

### 取舍四：`OverflowCount` 不做加一

`PageInfo.OverflowCount` 直接暴露 `p.overflow` 的原始值。加一变成"总页数"对使用者更友好，但 `PageInfo` 的三个字段（`ID`、`Count`、`OverflowCount`）都是"原始字段直传"，加一会让这一个字段的语义与其它两个不一致。源码选了"一致 + 需要自己加一"。**代价是每个使用者都要记得 `+1`**，`tx.write`、`freelist.free`、`tx.Check` 三处都自己加了一遍。

## 边界与常见误解

**误解一：以为 `Tx.Page` 打出的五种类型都来自页头的 `flags`。** 只有 `branch`、`leaf`、`meta`、`freelist` 四种来自 `flags`；`free` 来自 `db.freelist.freed(pgid)`，也就是 `cache` map 的一次查表。页头里没有一个字节表示"这页空闲"，一页被回收之后它的 `flags` 原值保留。

**误解二：以为 `0x10` 是"第 16 种页"。** 它是第 5 位（`1 << 4`），前面 `0x08` 空着。四个值是独立的位，不是序号。`flags` 是 `uint16`，实际只用了四位，`0x08`、`0x20` 到 `0x8000` 全部未使用。

**误解三：以为 `OverflowCount` 是"这一页总共占几页"。** 它是 `p.overflow` 的原始值，`overflow = 0` 表示只占一页。物理页数要自己 `+1`：`tx.write` 里是 `(overflow + 1) * pageSize`。

**误解四：以为 `bucketLeafFlag` 与 `branchPageFlag` 是同一个东西。** 数值都是 `0x01`，但作用字段不同：`page.flags & 0x01` 是"分支页"，`leafPageElement.flags & 0x01`（以及 `inode.flags`）是"这条记录的值是一个子 bucket 头"。读 `Bucket.Stats` 时两个 `0x01` 会同时出现在一个函数里（页头一个、元素一个），含义完全不同。

**误解五：以为 `count` 在所有页上都是"元素数"。** freelist 页上是"空闲 pgid 条目数"，且 `count == 0xFFFF` 是溢出哨兵、真实数量存在第一个 pgid 槽里。meta 页上 `count` 从未被写，永远是 0，不表达任何信息。

**误解六：以为 `typ()` 的 `unknown<%02x>` 会截断成两位。** `%02x` 是"最小宽度 2"。`flags = 20000`（`0x4e20`）打出来是 `unknown<4e20>`，四位全在。只有小于 `0x10` 的值才补零成两位。

**误解七：以为 `leafPageElements()` 返回的就是"这一页的元素列表"。** 它返回的切片长度是 `0x7FFFFFF`，与 `p.count` 无关；`count == 0` 时才返回 `nil`。调用方必须用 `p.count` 当上界（`cursor.searchPage` 就是这么做的）。直接 `range` 这个切片会越界读。

**误解八：以为 `ptr` 里存着某个指针。** `ptr` 的值从来没被读过。代码里只出现 `&p.ptr`（取地址），不出现 `p.ptr`（取值）。它的作用是让 `&p.ptr` 恰好等于"页头之后第一个字节"的地址，从而把 16 这个偏移变成一个类型安全的锚点。

**误解九：以为「这一页是什么类型」全库只有一个答案。** 至少四处判定，顺序还不一致：`typ()` 先 branch；`node.read` 只问 leaf 位；`Bucket.Stats` 先 leaf；`tx.checkBucket` 要求"branch 与 leaf 两位都没有"。对一个 `flags = 0x03` 的坏页，这四个地方给出"branch / 叶页 / 叶页 / 合法"四种结论。

**误解十：以为 `Tx.Page` 能看到当前写事务刚改的页。** 它调的是 `tx.db.page(id)`（直接从 mmap 取），不是 `tx.page(id)`（会先查 `tx.pages`）。未提交的脏页在 mmap 上还是旧版本，`Count` 与 `OverflowCount` 都是旧的。

**误解十一：以为 meta 页的 `overflow` 可能是非零的。** `meta.write` 只设置 `id` 与 `flags`，`writeMeta` 每次新建零值缓冲，所以 meta 页 `overflow` 恒为 0、`count` 恒为 0。meta 从不跨页。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `page.go` | `page` | 页头五字段：`id`、`flags`、`count`、`overflow`、`ptr` |
| `page.go` | `pageHeaderSize` | `unsafe.Offsetof(ptr)` 算出 16，元素区与 meta 的共同起点 |
| `page.go` | `branchPageFlag` | `0x01`；与 `bucketLeafFlag` 同值但不同字段 |
| `page.go` | `leafPageFlag` | `0x02`；`node.read` 只用这一位判 `isLeaf` |
| `page.go` | `metaPageFlag` | `0x04`；`init` 赋值、`meta.write` 或等 |
| `page.go` | `freelistPageFlag` | `0x10`；`0x08` 空档之后的第四位 |
| `page.go` | `typ` | branch → leaf → meta → freelist → `unknown<%02x>` |
| `page.go` | `leafPageElement` | 叶页元素头：`flags`、`pos`、`ksize`、`vsize` |
| `page.go` | `branchPageElement` | 分支页元素头：`pos`、`ksize`、`pgid` |
| `page.go` | `PageInfo` | `Tx.Page` 的返回体：`ID`、`Type`、`Count`、`OverflowCount` |
| `tx.go` | `Page` | 两段式判型：先问 `freelist.freed`，再回落到 `typ()` |
| `tx.go` | `page` | 先查 `tx.pages` 脏页再回落 mmap，`Tx.Page` 不走这条 |
| `tx.go` | `forEachPage` | 只对 branch 位递归子页 |
| `tx.go` | `checkBucket` | 判据是"branch 与 leaf 两位都没有" |
| `tx.go` | `write` | 按 `overflow + 1` 算物理大小并按块写出 |
| `tx.go` | `writeMeta` | 只设置 `id` 与 `flags`，`count`/`overflow` 保持零 |
| `bucket.go` | `Stats` | 判定顺序为 leaf 优先，与 `typ()` 相反 |
| `bucket.go` | `_forEachPageNode` | 页分支走 `branchPageFlag`，节点分支走 `isLeaf` |
| `bucket.go` | `inlineable` | 判据是 `n.isLeaf`（来自 `node.read` 的 leaf 位）加元素上的 `bucketLeafFlag`，与 `page.flags` 不再直接打交道 |
| `node.go` | `read` | `n.isLeaf = (p.flags & leafPageFlag) != 0` |
| `node.go` | `write` | 按 `isLeaf` 或等对应位，不清另一位 |
| `node.go` | `pageElementSize` | 元素头尺寸由 `isLeaf` 选，16 字节 |
| `db.go` | `allocate` | `p.overflow = uint32(count - 1)` 的写出点 |
| `db.go` | `pageInBuffer` | 按 `id * pageSize` 算地址，不看 `flags` |
| `freelist.go` | `freed` | `free` 类型的唯一来源：`f.cache[pgid]` |
| `freelist.go` | `read` | `count == 0xFFFF` 时从首槽取真实条目数 |
| `freelist.go` | `write` | 溢出时 `p.count = 0xFFFF`，首槽存 `pgid(lenids)` |
| `freelist.go` | `free` | 按 `id` 到 `id + overflow` 闭区间释放 |

## 参考

- [boltdb 官方仓库](https://github.com/boltdb/bolt)：`page.go` 的页头定义与四个标志位、`tx.go` 的 `Page` 与 `write`、`freelist.go` 的 `read`/`write` 溢出约定，本页所有符号的出处。
- [Go 标准库 unsafe](https://pkg.go.dev/unsafe)：`Offsetof` 的语义决定了 `pageHeaderSize` 为什么用 `Offsetof(ptr)` 而不是 `Sizeof(page)`，也解释了 32 位平台上元素区起点为什么仍是 16。
- [Go 标准库 sync](https://pkg.go.dev/sync#Pool)：`db.pagePool` 的 `Pool` 语义——回池缓冲在 `tx.write` 里被逐字节清零，这是"分配后写之前 `flags` 是 0"的前提。
- [boltdb README](https://github.com/boltdb/bolt/blob/master/README.md)：单文件、mmap、COW B+ 树的整体设计，帮助把页头放回"整棵树就是一片页数组"的语境里。

## 与主核 / AI 的关系

主核的存储层同样有页与页头，但页类型靠"上层传下来的 kind"而不是"页内的位"，判型集中在解析层一处。对照这一页，五条工程启示：

1. **一个字段承载多套语义时，必须把"解释权在哪"写死。** `count` 在四种页上四种含义，靠的是"页类型决定解释"这条约定，而页类型本身又来自同一个页头——解释链是闭环的，只能靠文档与调用点纪律维持。给 agent 生成这类结构时，要让它在结构体旁边把"每种类型的字段解释表"写出来，否则后来者一定按自己遇到的第一种用法去理解。
2. **判定顺序是语义，不是实现细节。** `typ()` 先 branch、`Stats` 先 leaf，两处都"对"，但对坏页给出的答案不同。凡是有"多个位可能同时为真"的地方，判定顺序就该被当成契约的一部分写进注释或文档，而不是留给读者从 `if` 的顺序里推断。
3. **"非法状态"如果无法表示，就必须有一处显式检查。** `flags` 允许 `0x03`，四处判定各自给出结论，唯一检查它的 `checkBucket` 又恰好放过了这个值。一个可扩展的位域如果没有一个"恰好一位"的断言，扩展性就变成了不可观测的宽容。
4. **零值要有明确的语义。** `overflow = 0` 表示"就一页"、`allocate` 返回 0 表示"没有可复用页"、`Tx.Page` 返回 `(nil, nil)` 表示"页号越界"。三个零值三种"没有"，都靠调用点自己判。这类设计的可读性完全依赖返回点附近的注释，agent 生成代码时应该被要求把零值语义写成显式断言或文档字符串。
5. **派生状态不要藏进持久结构。** `free` 不在页头里，是"当前 freelist 的看法"。这个选择让 COW 得以成立（旧页字节永不改），代价是所有外部工具都必须先读 meta、再读 freelist 页，才能判断一页的死活。给 agent 设计诊断工具时，要让它显式区分"页里写的"与"当前事务认为的"这两层。

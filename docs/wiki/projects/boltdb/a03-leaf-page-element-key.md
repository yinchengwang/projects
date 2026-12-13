---
project: boltdb
feature: leaf-page-element-key
title: leafPageElement：key 与 value 的定位
page_type: feature
schema_version: 2
refs:
  - path: page.go
    symbols: [leafPageElement, leafPageElements, leafPageElementSize, bucketLeafFlag, key, value]
  - path: node.go
    symbols: [read, write, pageElementSize, size, inode]
  - path: cursor.go
    symbols: [keyValue, nsearch, elemRef]
  - path: bucket.go
    symbols: [Put, Get, openBucket, MaxKeySize, MaxValueSize]
---

# leafPageElement：key 与 value 的定位

## 先讲个场景

你拿到一个 boltdb 文件，想跳过官方 API，直接用十六进制查看器把一页叶页读出来。页头那 16 个字节已经不是问题：`flags` 是 `0x02`、`count` 是 3，你知道接下来该读 3 个元素。可是元素长什么样，查看器里看不出来。

你从偏移 16 开始数：头四个字节是 `00 00 00 00`，下一个四字节是 `20 00 00 00`，再下一个是 `04 00 00 00`，再下一个是 `04 00 00 00`。你猜这 16 个字节是一个元素头，四个 `uint32` 依次是 `flags = 0`、`pos = 32`、`ksize = 4`、`vsize = 4`。但马上卡住两个问题。第一，这个 `pos = 32` 是相对谁的 32？相对页首？相对元素数组起点？还是相对这个元素头本身？你数到偏移 32 处，发现那里躺着另一组看起来像元素头的数据，而不是你期待的 key 字节，于是"相对页首"这条被排除了。第二，这 3 个元素头排完之后，key 和 value 在哪儿？是每个元素头后面紧跟着它自己的 key/value，还是所有 key/value 堆在页尾的另一区？查看器里偏移 64 之后确实有一串可读 ASCII，看起来像 `modefastcfg...`，key 和 value 之间没有任何分隔符。你需要知道规则才能切开：先按什么顺序摆、每条从哪儿开始、长度读哪个字段。

还有一个更隐蔽的问题：你自己的程序里用 `Get` 读到过空值和不存在的 key 两种情况，前者返回一个长度为 0 的切片，后者返回 `nil`。在字节层面，这两种情况长什么样？一个 `vsize = 0` 的元素和"根本没有这个元素"，在页上是完全不同的两件事，可如果你只会数元素个数，很容易把它们混为一谈。

这三个问题——`pos` 相对谁、key/value 摆在哪个区、空值与不存在怎么区分——答案全在 `leafPageElement` 这 16 个字节和它的 `key()`、`value()` 两个方法里。这一页要讲的就是这件事：叶页元素头的四字段、相对自身定位的偏移公式、`node.write` 把元素头数组和数据区一次写好的顺序，以及读路径上零拷贝切片为什么只在事务内有效。

## 一句话职责

`leafPageElement` 是叶页上每条记录的 16 字节元素头：`flags`（`uint32`，偏移 0）标记这条值是不是子 bucket，`pos`（`uint32`，偏移 4）是数据区相对于**本元素头自身地址**的偏移，`ksize`（`uint32`，偏移 8）与 `vsize`（`uint32`，偏移 12）分别是 key 与 value 的长度；`key()` 从 `pos` 处切出 `ksize` 字节，`value()` 从 `pos + ksize` 处切出 `vsize` 字节，全部元素头排成连续数组摆在页头之后，所有 key/value 连续摆在元素头数组之后。

## 机制是什么

### 它解决什么

**一、用一个相对偏移同时解决"变长记录怎么切"和"元素头可以脱离页首解读"。** key 和 value 长度任意，元素头必须记录它们在页里的位置与长度。`pos` 选的是"相对本元素头"，而不是相对页首或相对元素数组起点。这里的关键收益在内联 bucket 上：一个被内联进父元素 value 的子 bucket，其伪造的叶页并不在真实页面的页首，而是躺在某个 value 字节串中间（偏移 `bucketHeaderSize` 之后）。这时"相对页首"无从算起——页首在逻辑上不存在——但"相对元素头自身"依然成立，元素头与它自己的 key/value 是在同一次 `node.write` 里一起摆好的，搬到任何地址都自洽。换句话说，相对自身是让"元素头 + 它的数据"成为一个可以整段搬运的自包含单元的那个选择。

**二、让任意长的 key/value 不需要额外间接层。** `ksize` 与 `vsize` 是 `uint32`，单条记录的长度上限实际由 `Put` 入口的 `MaxKeySize`（32768）与 `MaxValueSize`（`(1 << 31) - 2`）夹住，远在 `uint32` 范围之内。定位一条记录不需要跟随指针、不需要读第二张表：读元素头三个数字，做一次加法，就是 value 的起点。没有间接层也就没有第二处可能不一致的地方——`value()` 的起点永远等于 `key()` 的起点加 `ksize`，这条等式由代码构造出来，而不是靠存储时再写一个 `vpos` 字段维持，两个字段永远不会写岔。

**三、把元素头数组和数据区分开，让二分查找只碰头、不碰数据。** `nsearch` 对叶页做二分时，每次比较只需要调用 `key()`，也就是先读元素头的 `pos` 与 `ksize`，再跳到数据区取 key 字节做比较。元素头连续排成 16 字节一格的数组，扫描时命中缓存的概率比"头与数据交错排布"高得多：交错时每比一次都要跳过大段 value；两区分离时，元素头本身是紧凑的，整个元素头数组往往就一两个缓存行。value 在这个阶段完全不碰，直到命中之后 `keyValue` 才去切 value。

### 它不解决什么

**不做任何边界校验。** `key()` 与 `value()` 把当前元素地址强转成一个 `[maxAllocSize]byte` 数组视图，然后直接按 `pos` 与 `ksize` 切片。这个数组视图名义上覆盖整个地址空间，切片表达式能通过的唯一条件是下标不超出这个虚拟长度——它不检查是否越出本页、是否越出文件映射区。一页的 `pos` 被写坏到指向映射之外时，读到那一页会直接触发 SIGBUS（内存映射文件读到未分配的文件页），而不是返回一个 error。`node.read` 唯一的事后检查是 `_assert(len(inode.key) > 0)`：它只能抓到 `ksize` 被清零成 0 这一种损坏，抓不到指错位置但长度非零的损坏。

**不保证元素在页上按 key 排序。** 排序是在内存里 `node.put` 用 `sort.Search` 找插入位置维持的，`node.write` 只是按 `n.inodes` 的现有顺序逐个落盘，它不做任何排序。也就是说，页上元素有序是一条由写路径纪律维持的性质，而不是 `leafPageElement` 结构本身的性质——结构里没有序号，也没有"前一个元素的 key"可以拿来校验。

**不区分值是否跨页。** 一个上万字节的 value 占的是 `overflow + 1` 页的连续映射区，`value()` 切出的切片会横跨页边界，这在 mmap 语境里天然成立，但结构上没有任何字段标记"第几页到第几页"。跨页的全部信息只在页头的 `overflow` 里，元素头对自己是否跨页一无所知。

**不表达"值为空"与"记录不存在"的区别——这要靠 value 切片的 `nil` 与非 `nil` 在调用层区分。** 页上 `vsize = 0` 是一条真实存在的记录，`Get` 返回的切片长度为 0 但不是 `nil`；不存在的 key 在 `Get` 里返回 `nil`。区别不在页上，在 `keyValue` 返回给调用方的切片是否为空指针这件事上。

### 上下游是谁

- **上游**：`node.read` 是唯一的读入者——它按 `p.count` 逐个取 `p.leafPageElement(i)`，把 `flags`、`key()`、`value()` 拆进内存 `inode`；`cursor.keyValue` 是另一条只读路径——当游标栈顶落在真实页上（没有物化成 node）时，它临时取元素头现切 `key` 与 `value`，不经过 `node.read`。
- **下游**：`node.write` 是唯一的写出者——它从内存 `inode` 列表反向摆出元素头数组与数据区并计算每一个 `pos`；`bucket.openBucket` 是下游的另一个消费者——当元素的 `flags` 带 `bucketLeafFlag` 时，"value"根本不是用户数据，而是 `bucket` 头加内联页的字节串，由它按 `bucketHeaderSize` 切开重新解释。
- **邻居**：`branchPageElement` 用的是同一套相对自身定位的惯例，但它没有 `vsize`——分支元素存的是 `pos`、`ksize`、子页号 `pgid` 三个字段，因为分支页不承担数据。两个元素结构同为 16 字节、同住一个页头之后，用 `flags` 的 leaf 位区分该按哪一种解释。

<figure class="wiki-viz" data-viz="boltdb-leaf-layout" data-kind="array-segments" data-title="叶页元素头与 key/value 数据区的连续排布：pos 是相对元素头的偏移、value 紧接 key 之后"></figure>

## 数据结构长什么样

### 16 字节元素头与四个字段

```go
type leafPageElement struct {
	flags uint32
	pos   uint32
	ksize uint32
	vsize uint32
}
```

| 字段 | 类型 | 宽度 | 元素内偏移 | 语义 |
|---|---|---|---|---|
| `flags` | `uint32` | 4 | 0 | 普通记录为 0；带 `bucketLeafFlag`（`0x01`）时值是一个子 bucket |
| `pos` | `uint32` | 4 | 4 | 本条记录的 key 相对**本元素头地址**的偏移 |
| `ksize` | `uint32` | 4 | 8 | key 的字节长度（恒 ≥ 1） |
| `vsize` | `uint32` | 4 | 12 | value 的字节长度（可为 0） |

四个 `uint32` 严丝合缝凑成 16 字节，没有任何填充：`leafPageElementSize` 用 `unsafe.Sizeof(leafPageElement{})` 算出这个值，而不是手写常量 16。`node.pageElementSize()` 在叶节点上返回它，`node.write` 用它定位数据区起点，`node.size()` 用它累计节点序列化总长——三处引用同一个常量，改元素头宽度只需要改结构定义。

注意 `flags` 是 `uint32` 而不是页头那种 `uint16` 位域。它实际只用最低一位 `bucketLeafFlag`，其余 31 位在正常写入中恒为 0。同一数值 `0x01` 在两个字段里含义完全不同：`page.flags` 的 `0x01` 是"这是分支页"，`leafPageElement.flags` 的 `0x01` 是"这条记录的值是个子 bucket 头"。这个同值不同义在 `cursor` 代码里会同时出现：`keyValue` 返回第三个值就是元素 `flags`，调用方紧接着测 `bucketLeafFlag` 决定要不要把 value 置 `nil` 对外呈现。

### pos 相对元素头自身：一条可以手算的公式

`key()` 的实现只有两步：先把元素头自己的地址当成字节数组起点，再在 `pos` 处切出 `ksize` 字节：

```go
func (n *leafPageElement) key() []byte {
	buf := (*[maxAllocSize]byte)(unsafe.Pointer(n))
	return (*[maxAllocSize]byte)(unsafe.Pointer(&buf[n.pos]))[:n.ksize:n.ksize]
}
```

由此得到本页最重要的一条算术：`key 在页上的绝对偏移 = 元素头绝对偏移 + pos`，`value 在页上的绝对偏移 = 元素头绝对偏移 + pos + ksize`。`node.write` 写元素头时，`pos` 是这样算出来的：数据区当前写指针的绝对地址减去当前元素头的绝对地址。写指针从"页头之后全部元素头排完"的位置起步，逐条记录前进 `ksize + vsize` 字节。于是第 `i` 条记录的 `pos` 等于 `(count - i) × 元素头尺寸 + 前面所有记录的数据长之和`。排越靠前的元素，`pos` 越大——这正是开头那个十六进制例子里第一个元素 `pos = 32` 而不是小数字的原因。

还有一个容易看漏的语言细节：`key()` 与 `value()` 切片用的是三索引形式 `[:n.ksize:n.ksize]`，把新切片的容量截断到与长度相等。效果是调用方拿到切片后哪怕执行 `append`，也必然触发重新分配，不会悄悄把后面那条记录的 key 字节覆写掉。对比之下，分支元素的 `key()` 用的是两索引形式 `[:n.ksize]`，不截断容量。这是一个真实存在的不一致：叶元素防了 append 覆写，分支元素没防。

<figure class="wiki-viz" data-viz="boltdb-leaf-element-head" data-kind="struct-layout" data-title="leafPageElement 的 flags/pos/ksize/vsize 四字段：bucketLeafFlag 位与 ksize/vsize 同处一个 16 字节头"></figure>

### 两区布局：元素头在前，数据在后

一页叶页在页头之后被切成两个区：

1. **元素头区**：从 `&p.ptr` 起，`count` 个 `leafPageElement` 连续排列，每个 16 字节。
2. **数据区**：紧接元素头区之后，按元素顺序逐条写 key 再写 value，条与条之间没有任何分隔字节或对齐填充。

`node.write` 拿到页缓冲后，先写 `p.count`，再算数据区起点：元素头区之后第一个字节。随后逐条处理内存 `inode`：先填元素头四个字段（`pos` 按上面的公式现算，`flags`、`ksize`、`vsize` 直接抄自 `inode`），再把 key 与 value 拷进数据区写指针处，写指针前进。元素头与数据在同一次遍历里交替落笔，但物理上严格两区：**所有元素头在前，所有数据在后**。

这带来两个可直接从字节上验证的性质。其一，数据区的总长等于 `node.size()` 减去页头与元素头区——`size()` 的算式就是 `pageHeaderSize + Σ(元素头 + key 长 + value 长)`。其二，页上最后一条记录的数据结束处就是本页有效内容的结束处，剩余字节是分配时清零的缓冲残余，没有任何尾部标记告诉你"有效数据到此为止"——界限只能靠 `count` 与每个元素的长度字段反推。

`p.leafPageElements()` 返回的切片长度是 `0x7FFFFFF` 这个名义值，与实际 `count` 无关（`count` 为 0 时才返回 `nil`）。它能成立靠的是把 `&p.ptr` 强转成一个巨大数组再取全长切片。调用方必须自己用 `p.count` 限界——`nsearch` 里就是 `sort.Search(int(p.count), ...)`。把这个切片当成"元素列表"直接遍历，会一路读到映射区之外的字节。

### flags 带 bucketLeafFlag 时，value 根本不是用户数据

普通 `Put` 写进元素的 `flags` 恒为 0（`node.put` 调用时传的 flags 参数就是 0）。只有 `CreateBucket` 写子 bucket 时才带上 `bucketLeafFlag`。这时元素头里的 `ksize` 是 bucket 名的长度，`vsize` 是"bucket 头 + 子 bucket 的（内联）页字节"的总长，`value()` 切出的字节串要按两段解释：前 `bucketHeaderSize` 字节是一个 `bucket` 结构体（存根页号 `root` 与自增序列号 `sequence`）；若 `root` 为 0，剩下的字节是一个被内联的叶页，页头与元素头全是真的，只是没有页号。`bucket.openBucket` 做的就是这层重新解释。

这就是元素结构能被普通值与桶值共用的原因：`flags` 一个位就切换了上层对同一段字节的解释，元素头本身的四个字段在两种情形下格式完全相同。

还有一个符号层面的坑要标出来：`bucketLeafFlag` 定义在 `page.go` 里，与页头四标志同居一个文件，却不属于页头字段。它与 `branchPageFlag` 数值同为 `0x01`，分属两个字段域（页头 `flags` 与元素头 `flags`），读代码时看到字面量 `0x01` 必须先看它附在哪个结构上再判含义。`leafPageElementSize` 这条尺寸常量也定义在 `page.go`，与 `branchPageElementSize` 并排——两类元素同为 16 字节、共用同一套“相对自身 `pos`”惯例，差别只在叶元素多一个 `vsize`、分支元素多一个子页号 `pgid`。下一页拆分支元素时会看到，这个“同尺寸同惯例”不是框架层面的巧合，而是 `node.pageElementSize` 用叶/分支二选一就把两种布局切换干净的原因。

## 怎么实现的

### 第一步：node.read 把元素拆成 inode，零拷贝

`node.read(p)` 先只问页头一个位得到 `n.isLeaf`，再按 `p.count` 逐个取元素头。叶分支逐个做三件事：`inode.flags = elem.flags`、`inode.key = elem.key()`、`inode.value = elem.value()`。注意 `key` 与 `value` 这里拿到的是指向 mmap 原页的切片视图，不是拷贝——内存 `inode` 与页上字节共享同一块存储。这也是为什么读事务里返回的 key/value 切片只在事务存活期内有效：事务结束、mmap 可能被重新映射之后，这些视图指向的内存不再有保证。`node.dereference()` 是这条路的出口：mmap 增长导致数据段被重新映射时，需要把每个 `inode` 的 key/value 逐个拷到堆上，递归处理全部子节点。

### 第二步：key() 与 value() 的三索引切片

`value()` 与 `key()` 结构相同，只是起点多加一个 `ksize`：

```go
func (n *leafPageElement) value() []byte {
	buf := (*[maxAllocSize]byte)(unsafe.Pointer(n))
	return (*[maxAllocSize]byte)(unsafe.Pointer(&buf[n.pos+n.ksize]))[:n.vsize:n.vsize]
}
```

三件事同时发生：起点是 `pos + ksize`（value 紧接 key，不是单独存的偏移）；长度是 `vsize`；容量被三索引截断到等于长度。没有任何一步检查这个范围是否落在页内。`n.pos + n.ksize` 本身是 `uint32` 加法，key 长的绝对上限是 `MaxKeySize`、value 长的上限由 `Put` 守在 `(1 << 31) - 2`，正常写入的数据不会溢出这个加法；但读到一个被改坏的页时，`pos` 与 `ksize` 是任意 `uint32`，切片表达式只对着 `[maxAllocSize]byte` 这个虚拟数组做界限判定——`maxAllocSize` 在 64 位平台是 `0x7FFFFFFF`，虚拟视图远大于真实映射，越出映射区的部分会在真正访问内存时以 SIGBUS 形式爆出来。

<figure class="wiki-viz" data-viz="boltdb-leaf-keyvalue-trace" data-kind="trace-path" data-title="key() 与 value() 从元素头现切切片的路径：value 起点是 pos+ksize、长度是 vsize"></figure>

### 第三步：node.write 先算 pos，再顺序写数据区

`node.write(p)` 的顺序是：根据 `isLeaf` 或等页头标志位；检查 `len(n.inodes) >= 0xFFFF` 直接 panic（`count` 是 `uint16`，65535 条是硬顶）；写 `p.count`；`count` 为 0 就到此为止。数据区起点在代码里写成"页头之后、全部元素头之后"——取 `&p.ptr` 为起点切一刀，长宽是 `pageElementSize × len(inodes)`，切掉的就是元素头区，剩下的是数据区。逐条处理时，每条先填元素头：`pos` 用当前数据写指针地址减元素头地址，`flags`/`ksize`/`vsize` 抄自 `inode`；然后把 key、value 依次拷进数据区并推进写指针。写指针不够长时（单页装不下、需要溢出到多页），代码重新按 `maxAllocSize` 切一刀视图继续写——这是这段代码在处理大 value 时的一处自我续命，避免数据区视图把小页缓冲的边界当成真实边界。

关键在于 `pos` 是在"写指针与元素头地址都已知"的时刻算出来的相对距离，而不是预先算好再填。写完之后反过来读也成立：任何一个元素头自带它的数据位置，不需要知道页头在哪儿、不需要知道它是第几个元素。这条性质对内联页不是锦上添花，而是刚性需求——内联页的"页首"就是 value 字节串里的任意偏移，只有相对自身的定位还能解释。

### 第四步：nsearch 与 keyValue 的双态读取

游标在叶层有两种落法，在 `elemRef` 里以 `node` 是否为 `nil` 区分。落在物化过的内存节点上时，比较直接读 `inode.key`，完成二分后 `keyValue` 返回 `inode` 的三字段。落在真实页上时，`nsearch` 用 `leafPageElements()` 的切片配合 `p.count` 做 `sort.Search`，每次比较调用一遍元素头的 `key()`；命中之后 `keyValue` 返回 `elem.key()`、`elem.value()`、`elem.flags`。同一个游标位置、同一条记录，在写事务里因为节点已被物化，走的是内存形态；在读事务里走的是页形态。两条路返回的 key/value 字节内容完全相同，差别只在底层存储是堆上的 `inode` 还是 mmap 里的元素头区域，而 `bucketLeafFlag` 的判定对两种形态一视同仁。

### 第五步：Put 入口把长度与冲突挡在元素头之外

元素头的 `ksize`/`vsize` 之所以可信，是因为 `Bucket.Put` 在记录进入 `node.put` 之前先过四道关：事务已关闭返回 `ErrTxClosed`；非可写事务返回 `ErrTxNotWritable`；key 为空返回 `ErrKeyRequired`；key 超过 `MaxKeySize` 返回 `ErrKeyTooLarge`；value 超过 `MaxValueSize` 返回 `ErrValueTooLarge`。过关之后先 `seek` 到目标位置，若同名记录已带 `bucketLeafFlag`，返回 `ErrIncompatibleValue` 拒绝把桶当普通值覆写；否则以 `flags = 0` 调 `node.put` 插入或覆写内存 `inode`。注意 `Put` 只对 key 做 `cloneBytes`，value 不克隆——它的契约注释写明"supplied value must remain valid for the life of the transaction"，调用方传进来的 value 切片在落盘（`node.write` 真正拷贝时）之前必须持续有效。`node.put` 内部还有两道断言：旧 key 与新 key 都不能为空，最终 `inode.key` 非空的 `_assert` 与 `node.read`、`node.write` 里的同名断言共同保证了 `ksize ≥ 1` 这条不变量，让读路径上"空 key"只能来自损坏的页。

还有一层要单独说清的失败模式：元素头定位本身不校验，那么这条链上真正负责"坏到什么程度会怎样"的，是三层各自独立的兜底，每层只管一段。一是入口层（`Put` 与 `node.put`）：空 key、超长 key、超长 value、往桶名上覆写普通值，都在变成元素头之前被挡下，这层保证了"正常写入产生的页"，元素头的 `pos`、`ksize`、`vsize` 一定自洽。二是读入层（`node.read`）：它逐个元素拆 `inode` 后只做 `_assert(len(inode.key) > 0)`，拦截的是"`ksize` 被清成 0"这一种最典型的损坏（比如页被截断写了一半、缓冲没清干净就落了盘），对"指错位置但长度正常"的损坏没有任何反应——那种损坏会一路读出乱码 key 继续往下走，直到某个上层比较或断言偶然撞上。三是访问层（`key()` 与 `value()` 的切片）：虚拟视图的界限判定只在极端值（比如 `pos` 接近 `maxAllocSize`）时才触发，绝大多数错位都会在真的去读那块 mmap 内存时以段错误的形式暴露，而不是以错误返回的形式。三层加起来是一条"越往后越粗、越往后越晚才爆"的防线：好的数据在第一层就不会产生，坏数据在第二层可能被部分拦截，漏网的坏数据在第三层以崩溃而不是错误收场。理解这条防线的形状，就能预判手工改页的风险：自己动手改 `pos` 或长度，改对了自洽、改错了不会得到一句报错，而是得到不可预测的崩溃位置——定位时回头看元素头再反推，比看崩溃栈有用。

### 第六步：bucketLeafFlag 命中时，value 的解释权换人

当 `keyValue` 返回的 `flags` 带 `bucketLeafFlag`，三条上层路径各自做不同动作：`Cursor.First`/`Next`/`Prev`/`Seek` 把 value 置 `nil` 只返回 key，对外呈现"这是一个桶而不是一条记录"；`Bucket.Get` 直接返回 `nil`，同名桶不会被当成普通值读出；`Bucket.Bucket` 则反过来用这个标记确认同名记录真的是桶，再把 value 交给 `openBucket` 重新解释成 `bucket` 加内联页。`Delete` 与 `Put` 在入口先测这个位，桶与普通值互相拒绝覆写。也就是说，`flags` 这一位是元素头与上层 API 之间的一道分水岭：位清零是普通键值，位置位整段 value 的含义改由 bucket 层接管。

还要再往下追一层：子 bucket 的 value 字节串具体怎么拼。"`bucket` 头 + 内联页"不是一个抽象说法，它是 `bucket.write` 真的 `make` 一块缓冲、前 `bucketHeaderSize` 字节放 `bucket{root, sequence}`、紧接着在偏移 28 处放一整页伪 `page`（真实页头加元素头加数据）拼出来的。普通桶与内联桶的区别只在 `root` 一个字段：内联桶的 `bucket.root` 是 0，伪页紧跟头后；普通（独立落页）桶的 `root` 是一个非零页号，这时 value 之后没有伪页，`openBucket` 只解头、不设 `child.page`，之后的读写直接按 `root` 页号走。`CreateBucket` 新建桶时走的正是内联形态（`bucket{}` 零值加一个空叶 `node`），先把它当一条 `flags = bucketLeafFlag` 的普通元素写进父叶页；等这个子桶内容长起来、或者被再次写入撑大，提交期 `spill` 时它才独立落页、`root` 被改写成新页号，父元素的那条记录随之重写。也就是说，"桶"的物理形态本身有两态，而元素头的 `flags` 位在两态之间不变，变的只是 value 字节串内部布局——元素层始终只管按 `pos` 与长度把字节串切出来，bucket 层才区分内联与独立。理解这一点，能避免犯一个常见误读：看到带 `bucketLeafFlag` 的元素就以为 value 一定是"独立桶页的索引"，事实上初生小桶的值里躺着的是整页数据。

## 一次操作里数据怎么变

起点是一个已经存在的叶页：页大小 4096，`count = 2`，两条记录是 `mode → fast` 与一张 100 字节的值。元素头区占 32 字节（16 页头 + 2 × 16 元素头），数据区从页内偏移 48 开始。

| 步 | 动作 | 页上变化 |
|---|---|---|
| 1 | 初始页：元素 0（`mode`）、元素 1（100 字节 value） | 元素 0 在偏移 16：`flags=0`、`pos=32`、`ksize=4`、`vsize=4`；元素 1 在偏移 32：`pos=24`、`ksize` 为其 key 长、`vsize=100` |
| 2 | `Put("mode", "slow")`，事务内 | 页上一个字节没变；变化只在内存：游标 `node()` 物化叶页为 `node`，`put` 在 `inodes[0]` 上把 value 切片换成新值，`flags` 仍为 0 |
| 3 | 提交，`spill` 旧页进 freelist，`allocate` 新的单页 | 旧页原封不动进 pending；新页缓冲先 `node.write`：`count=2`，元素头区照旧两格，`pos` 按新的数据长重新算，数据区依次写两条记录的 key+value |
| 4 | 事务后 `Get("mode")` | `keyValue` 从新页元素 0 现切：`key` 为 `mode`、`value` 为 `slow`，`flags=0` 不是桶，正常返回 slow |

第 3 步算出来的 `pos` 值得手算一遍验证：数据区从偏移 48 起，元素 0 的头在 16，`pos = 48 − 16 = 32`；元素 0 的数据共 8 字节（4 + 4），元素 1 的数据起点在偏移 56，元素 1 的头在 32，`pos = 56 − 32 = 24`。注意元素 1 的 `pos` 比元素 0 小——`pos` 不是"排位序号"，它纯粹是当前写指针到本元素头的距离，先写的元素反而数值大。

`CreateBucket("sub")` 的落盘形态与普通 Put 共用同一条元素通道，差别只有三处：元素 `flags` 为 `bucketLeafFlag`；value 不是用户字节，而是 `bucket.write()` 产出的"bucket 头 + 若为内联桶则整页伪页字节"；`CreateBucket` 之后父游标失效（被显式作废），因为父叶页的解释方式变了。

把这条链从头到尾再走一遍，能看到“元素头”在哪几个时刻被碰、哪几个时刻纹丝不动。事务开始时游标只是栈上记了页号与下标，元素头还没被读；`Put` 定位时走到 `seek`，这一层只做二分并读 `key()`，元素头的 `pos` 与两个长度在这里第一次被用上，但只用了 `pos` 与 `ksize`，`vsize` 与 `flags`（除非撞上桶名）都没碰；`node()` 物化时才真正逐个读全部元素头把它们翻译成 `inode`，从这一刻起后续改动全在内存里进行，页上的元素头进入只读状态直到提交；提交时 `node.write` 在新页上把元素头逐格重写出来，旧页的元素头从头到尾没有被改过一个字节。这条“读时翻译成内存形态、写时整页在新址重摆”的往返，就是 COW 在叶页粒度上的样子：元素头不是一个可以原地增删的活结构，而是一页快照的序列化格式，每次提交都重新编码一次，旧编码留给仍在读它的旧事务。新 value 比旧的长时，第二条记录在新页上的数据起点与 `pos` 会整体后移，元素 0 的 `pos` 通常不变——因为它的数据起点只取决于页头与元素头区总长，与它自己的 value 长度无关；第一个受影响的永远是排在它后面的元素。

<figure class="wiki-viz" data-viz="boltdb-leaf-put-diff" data-kind="state-diff" data-title="一次 Put 前后叶页元素头的变化：inode 被 node.write 重写成新元素、旧页整体让出"></figure>

## 关键取舍

### 取舍一：pos 相对元素头自身，放弃"绝对偏移更好算"的直觉

相对页首的绝对偏移在调试时更好读：看到 `pos = 48` 就知道数据在页内 48 处。放弃它换来的是自包含：元素头连同它的数据可以脱离页首被搬到任何位置（内联桶就是活例子），`key()` 不需要任何页级上下文，只需要自己的地址。代价是每个元素头都要在写时现算、读时相对当前地址做加法，而且 `pos` 的数值随元素排位变化（排越前数值越大），手工排障时不能直接拿它当页内偏移用，必须先加元素头自身位置。**用"可移植"换掉了"可直接读作绝对位置"**。

### 取舍二：两区分离而不是头数据交错，放弃"单条记录局部修改"

如果每条记录是"元素头 + 紧跟的 key/value"交错排布，那么覆写一条记录理论上只动它那一小段，`pos` 甚至可以省掉（数据就在头后面固定位置）。放弃交错换来的是读路径的属性：二分查找只碰元素头区、完全不碰 value，而且写入一页只需要"先写全部头，再顺序写全部数据"一趟扫描，不需要为每条记录单独算数据落点。代价是页是整页重写的——交错式局部更新本来就被 COW 否决了（旧页永不原地修改），所以这个代价实际上不存在：提交时整页都要重写，两区分离是免费的。**用"整页重写"（反正 COW 画了要交的钱）换掉了"查找只碰头区"**。

### 取舍三：零拷贝切片，放弃"返回拷贝更安全"的省心

`node.read` 与 `keyValue` 返回的都是指向 mmap 的视图，性能上读路径省掉全部分配与拷贝，写事务里物化时也先共享后在需要时才拷（`dereference` 在 mmap 重新映射时才逐条深拷贝）。代价是生命周期契约被推给调用方：切片只在当前事务内有效，跨事务持有就是悬垂视图，`Get`、`Cursor` 的注释反复声明这一点。**用"调用方自己管生命周期"换掉了"每次读都拷贝"**。这条取舍是 mmap 型数据库的标配，它把 GC 压力换成了文档纪律。

## 边界与常见误解

**误解一：以为 `pos` 是相对页首的偏移。** 它是相对**本元素头地址**的偏移。第一个元素的 `pos` 等于元素头区总长加页头（本例 32），要用"元素头绝对偏移 + pos"才能得到数据在页上的位置。拿 `pos` 直接当页内偏移去查看器里定位，必然找错地方。

**误解二：以为每个元素头后面紧跟着自己的 key/value。** 实际是两区分离：全部 `count` 个元素头先排完，所有 key/value 再在数据区按顺序连续排布，key 与 value 之间没有分隔符，靠的是相邻元素头记录的 `pos` 与长度串准。

**误解三：以为元素 `flags` 的 `0x01` 和页头 `flags` 的 `0x01`（分支页）是同一回事。** 同值不同字段：页头 `0x01` 是 branch，元素头 `0x01` 是 `bucketLeafFlag`（值是子 bucket）。一个位错位读，普通值会被当成桶、桶会被当成普通值。

**误解四：以为 `key()` 与 `value()` 会校验范围是否落在页内。** 两者都只对 `[maxAllocSize]byte` 虚拟数组切片，不查页尾、不查文件尾。页上 `pos`/`ksize`/`vsize` 被改坏时，轻则切出一截错误数据，重则访问到映射区外的内存触发 SIGBUS，而不是返回 error。这套代码的可信性来自写路径纪律，不来自读路径校验。

**误解五：以为 `leafPageElements()` 返回的就是 `count` 个元素的列表。** 它返回名义长度 `0x7FFFFFF` 的切片（`count == 0` 时才返回 `nil`）。用 `len()` 当上界遍历会直通映射区。正确上界永远是页头的 `p.count`，`nsearch` 就是这么做的。

**误解六：以为 value 为空的记录和不存在的 key 都读出 `nil`。** 存在且 `vsize = 0` 时，`Get` 返回长度为 0、但不是 `nil` 的切片；不存在才返回 `nil`。但带 `bucketLeafFlag` 的元素在 `Get` 里也直接返回 `nil`——同名的桶读起来跟不存在没区别，这是刻意的语义分岔，要区分只能靠不去读桶名。

**误解七：以为 `Put` 会把 value 一起拷贝一份再插入。** `Put` 只对 key 做 `cloneBytes`，value 原样交给 `node.put`，契约要求调用方保证 value 在整个事务（直到 `node.write` 真正落盘拷进数据区）内持续有效。传一个会被随后改掉的缓冲，落盘的是被改后的内容。

**误解八：以为覆盖一个 key 只改叶页上那一条记录的字节。** 事务内改的只是内存 `inode`；提交时整页被 `node.write` 重写到一块新页上，旧页原封不动进 freelist 等待复用。页上不存在"原地改一条元素头"这种写路径。

**误解九：以为 `value` 的起点由 `vsize` 或单独的字段决定。** value 的起点永远等于 `pos + ksize`，没有独立字段。这个构造保证了 key 与 value 在页上连续且不重叠，但也意味着 `ksize` 被改坏时 key 与 value 会一起错位，两处一起读坏。

**误解十：以为带 `bucketLeafFlag` 的 value 一定是“独立桶页的索引”。** 初生小桶走内联形态：value 是 `bucket` 头加一整页伪页字节，伪页的页头与元素头都是真的，只是没有页号。桶变大后独立落页，`root` 才被写成新页号。元素 `flags` 位在两态之间不变，变的只是 value 内部布局。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `page.go` | `leafPageElement` | 元素头四字段：`flags`、`pos`、`ksize`、`vsize`，共 16 字节 |
| `page.go` | `leafPageElements` | 名义长 `0x7FFFFFF` 的元素切片，`count` 为 0 时返回 `nil`，调用方须自限界 |
| `page.go` | `leafPageElementSize` | 元素头尺寸，由 `unsafe.Sizeof` 算出（16），三处引用共用 |
| `page.go` | `bucketLeafFlag` | 元素 `flags` 唯一有效位 `0x01`，与页头 branch 位同值不同义 |
| `page.go` | `key` | 从 `pos` 处三索引切出 `ksize` 字节，容量截断防 append 覆写 |
| `page.go` | `value` | 从 `pos + ksize` 处切出 `vsize` 字节，同样三索引截断 |
| `node.go` | `read` | 逐个元素头拆成 `inode`，key/value 为 mmap 视图，零拷贝 |
| `node.go` | `write` | 先摆元素头区、按数据写指针相对距离算 `pos`、再顺序写数据区 |
| `node.go` | `pageElementSize` | 按 `isLeaf` 选元素头尺寸，叶节点取 16 |
| `node.go` | `size` | 页头加每条记录的元素头与 key/value 长之和 |
| `node.go` | `inode` | 内存形态：`flags`、`pgid`、`key`、`value`，与元素头一一对应 |
| `cursor.go` | `keyValue` | 双态返回：node 走 `inode`，page 走元素头现切 |
| `cursor.go` | `nsearch` | 叶层二分，只凭 `key()` 比较、不碰 value |
| `cursor.go` | `elemRef` | 栈顶引用：`page`、`node`、`index` 三字段区分两种落法 |
| `bucket.go` | `Put` | 四道长度与状态关卡，普通写入 flags 恒 0，value 不克隆 |
| `bucket.go` | `Get` | 桶标记命中或 key 不符返回 `nil`，空 value 返回非 `nil` 空切片 |
| `bucket.go` | `openBucket` | 把带 `bucketLeafFlag` 的 value 重新解释为 bucket 头加内联页 |
| `bucket.go` | `MaxKeySize` | key 长度上限 32768，`Put` 入口以此拦截 |
| `bucket.go` | `MaxValueSize` | value 长度上限 `(1 << 31) - 2`，以 `int64` 比较防溢出 |

## 参考

- [boltdb 官方仓库](https://github.com/boltdb/bolt)：`page.go` 的 `leafPageElement` 与 `key`、`value` 方法、`node.go` 的 `read` 与 `write`，本页全部实现细节的出处。
- [Go 标准库 unsafe](https://pkg.go.dev/unsafe)：`Sizeof` 与指针强转的语义，解释了为什么元素头地址可以当字节数组起点、为什么 `pos` 是相对自身地址的距离。
- [Go 语言规范切片表达式](https://go.dev/ref/spec#Slice_expressions)：三索引切片 `[:len:len]` 截断容量的语义，这是 `key` 与 `value` 防 append 覆写的实现依据。

## 与主核 / AI 的关系

主核的页内记录同样是"定长头 + 变长数据"，但主核的元素头通常存绝对偏移或直接存长度并由解析层统一校验边界。对照这一页，五条工程启示：

1. **相对自身偏移是自包含单元的买路钱。** 元素头加它的 key/value 能整段搬运、能脱离页首解读，靠的就是 `pos` 相对自身。这类设计在"同一结构既可能住在真实页里、又可能住在某个值字节串里（内联）"时是刚需，但代价是偏移不可直接读作绝对位置，排障时必须先还原坐标系。
2. **三索引切片是廉价的防覆写契约。** `[:len:len]` 让返回切片的 `append` 必然重新分配，一行代码堵住一类"拿到视图后顺手改数据把邻居写坏"的事故。给 agent 生成返回视图的代码时，应要求它默认带容量截断，并把"视图不得外逃"写进契约。
3. **零拷贝的代价是生命周期契约外包。** 读路径全程视图、只在 mmap 重映射时被迫深拷贝，性能好但要求每个公开 API 把"只在事务内有效"声明清楚。没有这句声明，调用方持跨事务切片就是埋雷。
4. **不做边界校验就必须有写时纪律兜底。** 读函数的无检查以 `Put` 的长度上限、`node.put` 的插入纪律、 `_assert` 对空 key 的拦截为前提。信任边界被上移到入口后，任何绕过入口直写文件字节的路径（包括手工修复工具）都要自己复刻这些纪律。
5. **同一字段位在不同结构里另有含义时，命名必须带前缀。** `bucketLeafFlag` 与 `branchPageFlag` 数值相同但属于不同字段域，靠名字里的命名空间避免读串。agent 生成位域常量时应按字段域分组命名，并禁止两个域复用裸数字。

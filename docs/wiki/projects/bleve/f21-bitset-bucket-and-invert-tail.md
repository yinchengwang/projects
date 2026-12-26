---
project: bleve
feature: bitset-bucket-and-invert-tail
title: "一个用移位定位的位集合：取反之后要清尾巴、排除名单只挡写入不挡查询，以及一张在初始化时量出来的类型大小表"
page_type: feature
schema_version: 2
refs:
  - path: util/bitset.go
    symbols: [Bitset, data, numBits, exclude, NewBitset, Add, Remove, Contains, Invert, Iterate, Count, Clear, roaring, OnesCount64]
  - path: size/sizes.go
    symbols: [init, SizeOfBool, SizeOfFloat32, SizeOfFloat64, SizeOfInt, SizeOfMap, SizeOfPtr, SizeOfSlice, SizeOfString, SizeOfUint8, SizeOfUint16, SizeOfUint32, SizeOfUint64, Size]
  - path: util/keys.go
    symbols: [BoltSnapshotsBucket, BoltSnapshotsBucket, BoltMetaDataSegmentTypeKey, BoltMetaDataSegmentVersionKey, BoltMetaDataTimeStamp, BoltStatsKey, BoltUpdatedFieldsKey, TotBytesWrittenKey, BoltMetaDataFileWriterIDKey, BoltSegmentWriterIDsKey, MappingInternalKey]
---

# 一个用移位定位的位集合：取反之后要清尾巴、排除名单只挡写入不挡查询，以及一张在初始化时量出来的类型大小表

## 先讲个场景

索引里有些「哪些文档命中」的集合，按文档号（整数）记。几十万个号若用 `map[int]bool` 存，内存很大、遍历也慢。**位集合**用「第 n 个位是否置一」表示「第 n 个号在不在」。

`Bitset` 就是这么一份：**一片 `[]uint64`，每个字装 64 个号**。核心是两件事——**定位**（一个整数落到哪个字的哪位）与**边界**（最后一个字里那些超出的位怎么办）。

另一处麻烦是**取反**：把「命中集合」变成「没命中的集合」。对每个字按位取反很容易，但**最后一个字里会多出一批超出上限的位**——它们不对应任何合法文档号，却会被计数、被遍历出来。


第二层麻烦在**「类型的大小在 Go 里不是常量」**。索引的段文件要按字节算尺寸；不同的类型在 32 位与 64 位平台上大小不同——于是「一个 `int` 占几字节」这句在编译期答不出来。

第三层麻烦在**「有一批号被排除在外」**。一个集合的补集本应是「所有不在集合里的号」——但若某些号被名单排除，取反后它们也不该出现。
## 一句话职责

`Bitset` 持 `data []uint64`、`numBits int`（上限）、`exclude *roaring.Bitmap`（排除名单）。`Add` 先查排除名单再置位；`Invert` 逐字取反后**清掉最后一个字里超出的位、并把更后面的字置零**，再按排除名单清一批位。`Iterate` 按升序回调每个置位的号；`Count` 用 `bits.OnesCount64` 累加。

## 机制是什么

### 定位：右移六位找桶、低六位找位

```
bucket := val >> 6    // Equivalent to val / 64
bit := uint(val & 63) // Equivalent to val % 64
```

**两条移位把「除以 64」与「取模 64」都变成了一次位运算。** `>> 6` 是除以 64 的商（桶号），`& 63` 是余数（那个桶里的第几位）。

于是 `b.data[bucket] |= (1 << bit)` 就把这个号记下了。**`1 << bit` 里那个 `1` 是无类型的整数常量，与 `uint64` 与上时会按上下文取类型**——这行在 Go 里能编译，是因为常量移位的结果被推断成 `uint64`。

### 加入前的排除名单：一条不对称

```
func (b *Bitset) Add(val int) {
    if b.exclude != nil && b.exclude.Contains(uint32(val)) {
        return
    }
    ...
}
```

**`Add` 会先查排除名单**——在名单里就直接返回、不置位。

**但 `Contains` 不查这个名单**：

```
func (b *Bitset) Contains(val int) bool {
    bucket := val >> 6
    bit := uint(val & 63)
    return (b.data[bucket] & (1 << bit)) != 0
}
```

**于是「被排除的值」在 `Add` 里被拒、却在 `Contains` 里照常回答。** 这两条各自看都合理（`Add` 尊重名单、`Contains` 只说「这一位是不是一」），但**合起来读就是一个容易踩的点**：不能指望 `Add(v)` 之后再 `Contains(v)` 必为真。

<figure class="wiki-viz" data-viz="bleve-f21-bitset-locate" data-kind="flow-chart" data-title="整数怎么变成某一位"></figure>

### 取反的三步收尾

`Invert` 先逐字取反：

```
for i := range b.data {
    b.data[i] = ^b.data[i]
}
```

**然后是三件收尾**：

1. 把 `lastBucket`（`numBits >> 6`）那个字里超出的位清掉：`b.data[lastBucket] &= (1 << uint(b.numBits&63)) - 1`；
2. 把 `lastBucket` 之后的字全置零；
3. 按 `exclude` 名单把每一个被排除的位清掉。

**第 1、2 两步处理的是「取反把尾巴也翻了」。** 注释把理由写得很清楚：

> 「the flip above sets the trailing bits beyond numBits in the last bucket(s), which do not correspond to valid values - clear them so that Iterate and Count never see them」

**「让遍历与计数永远看不到那些位」**——如果不做这两步，`Count` 会把它们算进去、`Iterate` 会回调出超过上限的号。

### 取反后还要按名单清位

第 3 步值得单独说：**取反会把「空白」全部变成「置位」**，而排除名单里的位也可能变成一。于是那句循环把 `exclude` 里的每个号在那片数组里清一次：

```
it := b.exclude.Iterator()
for it.HasNext() {
    bit := uint64(it.Next())
    word := bit / 64
    if word < uint64(len(b.data)) {
        b.data[word] &^= uint64(1) << (bit % 64)
    }
}
```

**这里用的是 `bit / 64` 与 `bit % 64` 而不是移位**——与 `Add` 里那两行不同。这只是写法差异（编译器通常都会优化成移位），但它让「同一件事在这里写得与别处不同」这个不一致变得可见。

<figure class="wiki-viz" data-viz="bleve-f21-invert-tail-clear" data-kind="matrix-grid" data-title="取反之后要清掉的三处"></figure>

## 数据结构长什么样

### 三个字段各管一件事

| 字段 | 作用 |
|---|---|
| `data []uint64` | 位存储本体 |
| `numBits int` | 上限（构造时给的 `maxVal`） |
| `exclude *roaring.Bitmap` | 排除名单，**可为空** |

**`NewBitset(maxVal int, exclude *roaring.Bitmap)` 里算桶数用 `(maxVal / 64) + 1`**——那个 `+1` 是必要的：`maxVal = 64` 时第 64 位落在第二个字里，只分配一个桶就会越界。

**`numBits` 存的是「上限」而不是「已用位数」**——这个名字有点误导：它其实是最高的合法值。于是 `Invert` 里 `lastBucket := b.numBits >> 6` 算的正是「上限所在的那个桶」。

### `size/sizes.go` 是一张运行时量出来的表

```
func init() {
    var b bool
    SizeOfBool = int(reflect.TypeOf(b).Size())
    ...
}
```

**十三个包级变量在 `init` 里逐个用 `reflect` 量出来**：`bool`、`float32/64`、`int`、`map[int]int`、`*int`、`[]int`、`string`、`uint8/16/32/64`。

**为什么不用常量？** 因为 `sizeof` 在 Go 里依赖平台（32 位与 64 位上 `int`、指针、`map`、`slice`、`string` 的大小不同）。**这些大小在编译期不可知，只能在运行时量**——而 `init` 是「包加载后、被使用前」执行一次的钩子。

代价是**它们不再是编译期常量**：任何依赖它们的常量表达式都会变成运行期计算。收益是「同一份代码在 32 位与 64 位上自动得到正确大小」。

### `util/keys.go` 是十八个字节切片常量

`BoltSnapshotsBucket = []byte{'s'}` 这类**单字节键**与 `BoltMetaDataSegmentTypeKey = []byte("type")` 这类多字节键混在一起。

**用小写字母做桶名是 BoltDB 里常见的做法**——`'s'`、`'t'`、`'c'`、`'n'`、`'p'`、`'d'`、`'i'`、`'m'` 各占一个桶。

**这些是 `var` 而不是 `const`**：Go 里 `[]byte` 不能是常量（切片不是可比较的值）。**于是它们是可被修改的包级变量**——某处若误写 `BoltDeletedKey[0] = 'x'`，会改掉全局那个切片。**这条是 Go 里「用 `[]byte` 做键」的固有代价**。


### `data` 与 `numBits` 的关系

`numBits` 是「合法值的上界」，`data` 的长度是「这个上界需要多少个字」。两者的关系是 `len(data) == (numBits / 64) + 1`。**若有人手工改了 `numBits` 而不动 `data`**，`Invert` 里那句 `if lastBucket < len(b.data)` 就是一个保护——**它只在桶号没越界时才动那个字**。

这条 `if` 前面的注释说明作者预见到了「`numBits` 与数组长度不匹配」的可能。**它是一个防御而不是正常路径**。

### 排除名单是一个 `roaring` 位图

`exclude` 的类型是 `*roaring.Bitmap`，而不是另一份 `Bitset`。**roaring 位图是一种压缩的整数集合**——对稀疏与稠密分布都省内存。**这里用它是因为名单通常很小且稀疏。**

构造时传的是指针、可为 `nil`——于是「有没有排除名单」用 `b.exclude != nil` 判断。`Add` 与 `Invert` 里各有一个这样的判断。

`Iterate` 里的 `originalVal := (bucketIdx << 6) + bitIdx` 是 `Add` 里那两步的逆运算——**桶号左移六位加位号，还原成原来的整数**。这条「加的逆是拆、拆的逆是合」让定位与还原对称。

`Iterate` 里的内层循环每轮都算 `1 << uint(bitIdx)`——**这是一个每次迭代都要移一次的常量表达式**。编译器会不会把它提出来是另一回事，但这段代码的写法是「每次重算」。
## 怎么实现的

### `Iterate` 用「整桶为零就跳过」加速

```
for bucketIdx, bucket := range b.data {
    if bucket == 0 { continue }
    for bitIdx := 0; bitIdx < 64; bitIdx++ {
        if (bucket & (1 << uint(bitIdx))) != 0 {
            originalVal := (bucketIdx << 6) + bitIdx
            f(originalVal)
        }
    }
}
```

**外层遍历每个字、遇到全零的字直接跳过；内层遍历一个字里的 64 位、置位的回调。**

**「整桶为零就跳过」这条优化对稀疏集合很有效**：若集合里只有几个号、而数组有几千个字，绝大多数字都是零、被一跳而过。**内层的 64 次循环则是常数开销。**

### `Count` 用 `bits.OnesCount64`

```
count := 0
for _, word := range b.data {
    count += bits.OnesCount64(word)
}
return count
```

**每个字的置位数由 `bits.OnesCount64`（通常是硬件指令）给出**——比逐位遍历快得多。

**而这条「只看每个字」的计数依赖一个前提**：超出 `numBits` 的位必须为零。这正是 `Invert` 那两步收尾的意义所在——**没有它们，`Count` 会把取反后多出的尾部位也数进去**。


`Bitset` 的所有方法都没有加锁——**它被假定只由一个线程访问**。若某处要在多个查询线程之间共享同一个 `Bitset`，同步要靠调用方。这条「无锁」让每个方法都是一行级的开销。

`size/sizes.go` 里每个变量都先声明一个零值、再取它的类型——`var b bool; SizeOfBool = int(reflect.TypeOf(b).Size())`。**这个「先造一个零值再问类型」的写法**是 `reflect.TypeOf` 的唯一用法：它需要一个值才能得到类型。
## 一次操作里数据怎么变

设构造 `NewBitset(100, nil)`。桶数是 `100/64 + 1 = 2`，于是 `data` 有两个 `uint64`、`numBits = 100`。

`Add(5)`：桶 `5 >> 6 = 0`、位 `5 & 63 = 5`，置第 0 个字的第 5 位。`Add(70)`：桶 1、位 6，置第 1 个字的第 6 位。`Count()` 得 2。

`Invert()`：第 0 个字取反、第 1 个字取反。之后 `lastBucket = 100 >> 6 = 1`；`b.data[1] &= (1 << uint(100 & 63)) - 1`，即 `(1 << 36) - 1`——**只保留第 1 个字低 36 位**。第 1 个字里第 36 位以上全归零。

此时 `Count()` 应该是 `64 - 1 + 36 - 1 = 98`（原来的 100 个合法号里，5 与 70 两位被取反为 0、其余 98 位为一）。**这 98 的成立完全依赖那两步收尾**——少了它们，`Count()` 会给出 100 以上。

若 `exclude` 名单里含 5：`Add(5)` 会直接返回、不置位；但 `Invert` 后的第 3 步会遍历名单、把第 5 位清掉——**于是那个号在取反后仍不在集合里**。


第六个场景是「`Remove(5)` 删一个不存在的号」：`b.data[bucket] &^= (1 << bit)` 对一个为 0 的位与上非——**结果仍是 0，无害**。这条「无需先查存在」让 `Remove` 只有一行。

第七条是「`Add(5)` 重复加入」：`|=` 同样幂等——**置位两次结果一样**。这两条「一个操作本身就幂等」的语义让调用方不必先判断。

第八个场景是「`Clear()` 之后再 `Count()`」：`Clear` 把每个字都置零，于是 `Count` 得 0。**它与 `Invert` 相比简单得多**——不需要处理尾巴，因为全零必然合法。

第九个场景是「`Iterate` 在同一字里遇到多个置位」：内层的 `for bitIdx := 0; bitIdx < 64; bitIdx++` 按位号升序走，于是**同一个字里的号按升序回调**。这条升序是注释里那句「in ascending order」的来源。

第十个场景是「`numBits` 不是 64 的倍数」：比如 100。这时 `lastBucket = 100 >> 6 = 1`、`numBits & 63 = 36`，掩码保留低 36 位。**若 `numBits` 是 64 的倍数（比如 64）**：`lastBucket = 1`、`numBits & 63 = 0`，`(1 << 0) - 1 = 0`——**第 1 个字整个清零，正确**。这条边界说明掩码对「余数为零」也是对的。

第十一个场景是「`exclude` 为 `nil`」：`Add` 里那个判断为假、直接置位；`Invert` 里第 3 步整段跳过。**两条判断让 `nil` 名单完全等同「没有名单」。**

第十二个场景是「排除名单里有一个超过数组容量的号」：`word < uint64(len(b.data))` 那条判断会跳过它——**于是越界的号不会被写进那片数组**。这只是防御，不是常见情形。

第十三个场景是「两个位在同一字里」：`bucketIdx << 6` 是那一个字的基号，加 `bitIdx` 得具体号。
## 关键取舍

- **移位定位（`>> 6` 与 `& 63`）。** 一次位运算；代价是桶号与位号都靠手工算。
- **排除名单只挡 `Add` 不挡 `Contains`。** 各行其责；代价是 `Add(v)` 后 `Contains(v)` 可能为假。
- **取反后清尾巴。** `Count`/`Iterate` 看不到越界位；代价是那一行掩码运算必须正确。
- **取反后再按名单清位。** 排除名单在取反后仍生效；代价是多一次遍历。
- **`Iterate` 整桶为零跳过。** 稀疏集合快；代价是内层仍要走 64 位。
- **`Count` 用 `OnesCount64`。** 硬件指令、快；代价是依赖「尾部位为零」这个前提。
- **类型大小在 `init` 里量。** 跨平台正确；代价是失去编译期常量。
- **Bolt 键是可变 `var` 切片。** 灵活；代价是误改会污染全局。


八条取舍的共同背景是**这是一条被查询热路径反复调用的结构**：每个方法都要快。于是定位用移位、计数用硬件指令、遍历跳过全零字——**三处都是为了让一个「集合成员判断」尽可能便宜**。
## 边界与常见误解

- **`Add(v)` 后再 `Contains(v)` 可能为假。** 若 `v` 在排除名单里。
- **取反后必须清尾巴。** 否则 `Count`/`Iterate` 会看到越界的号。
- **`Count` 依赖「尾部位为零」。** 这正是 `Invert` 那两步收尾的意义。
- **`numBits` 存的是上限不是已用位数。** `lastBucket := numBits >> 6` 用的是这个上限。
- **`NewBitset` 的 `(maxVal / 64) + 1` 那个 `+1` 不能省。** 否则边界值会越界。
- **类型大小是运行期变量。** 不能用在常量表达式里。
- **Bolt 键是可变切片。** 误改会污染全局。

- **`Add` 与 `Remove` 都幂等。** 重复调用无害，不必先查存在。
- **`Invert` 里那个 `lastBucket < len` 是防御。** `numBits` 与数组长度不匹配时它会保护。
- **`Clear` 把所有字置零。** 不需要清尾巴，全零一定合法。
- **`Iterate` 的回调按升序。** 外层是桶号、内层是位号，两层都升序。
- **`Bitset` 没有加锁。** 共享它要靠调用方同步。
- **`numBits` 是 64 的倍数时掩码算出 0。** 第 `lastBucket` 个字整个清零，正确。
- **`exclude` 为 `nil` 等同没有名单。** 两处判断都跳过。
- **排除名单里越界的号会被跳过。** `word < uint64(len(b.data))` 判断保护。
- **同一字里多个位置位时按位号升序回调。** 由内层循环的顺序决定。
- **排除名单的类型是 `roaring.Bitmap`、不是另一份 `Bitset`。** 它用压缩表示。
- **`data` 与 `numBits` 的关系是 `(numBits/64)+1`。** 手工改 `numBits` 时它可能不成立。
## 源码落点

- [三个字段与桶数](/D:/opensource-repos/search/bleve/util/bitset.go#L18-L34)：`data`、`numBits`、`exclude`、`(maxVal / 64) + 1`。
- [移位的两种定位](/D:/opensource-repos/search/bleve/util/bitset.go#L36-L49)：`Add` 的 `b.exclude.Contains` 早退、`val >> 6` 与 `val & 63`、`b.data[bucket] |= (1 << bit)`。
- [`Remove` 与 `Contains`](/D:/opensource-repos/search/bleve/util/bitset.go#L51-L66)：`&^=` 清除一位、`Contains` 不做排除名单检查。
- [取反的两步收尾](/D:/opensource-repos/search/bleve/util/bitset.go#L68-L87)：逐字 `^`、`lastBucket := b.numBits >> 6`、掩码 `(1 << uint(b.numBits&63)) - 1`、后续字置零、以及那句「never see them」的注释。
- [取反后按排除名单清位](/D:/opensource-repos/search/bleve/util/bitset.go#L88-L99)：`exclude.Iterator()`、`bit / 64` 与 `bit % 64`、`word < uint64(len(b.data))` 的边界判断。
- [整桶为零就跳过](/D:/opensource-repos/search/bleve/util/bitset.go#L101-L119)：`Iterate` 的外层 `if bucket == 0 { continue }`、内层 64 位循环与 `originalVal := (bucketIdx << 6) + bitIdx`。
- [`OnesCount64` 计数](/D:/opensource-repos/search/bleve/util/bitset.go#L121-L131)：`Count` 与 `Clear`。
- [在 `init` 里量类型大小](/D:/opensource-repos/search/bleve/size/sizes.go#L20-L42)：十三个 `reflect.TypeOf(x).Size()` 与 `int(...)`。
- [十八个 Bolt 键](/D:/opensource-repos/search/bleve/util/keys.go#L19-L34)：单字节桶名与多字节键、以及 `MappingInternalKey`。

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`util/bitset.go`、`size/sizes.go`、`util/keys.go`，本页所有符号的出处。
- [Go `reflect.Type.Size` 的文档](https://pkg.go.dev/reflect#Type)：本页只用它确认「`Size()` 返回该类型在运行期的大小（字节）」这条语义。

## 与主核 / AI 的关系

这是「用位集合记整数集合」的一组做法：移位定位、加入前的排除名单、取反后清尾巴、整桶为零跳过的遍历，外加一张在 `init` 里量出来的类型大小表。需要记住的三条边界是——排除名单只挡写不挡读、取反后不清尾巴会让 `Count` 偏大、以及那些 `SizeOf*` 是运行期变量而非常量。把第二条忽略，会在一次 `Invert` 之后看到一个比上限还大的计数。

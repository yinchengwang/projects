---
project: bleve
feature: nil-receiver-boost-default-and-bits-sort-key
title: "把「没设置」做成可调用：指针接收者上的默认值、JSON 省略与可求值字符串；以及把浮点位模式翻转成可排序整数"
page_type: feature
schema_version: 2
refs:
  - path: search/query/boost.go
    symbols: [Boost, Value, GoString]
  - path: numeric/float.go
    symbols: [Float64ToInt64, Int64ToFloat64]
  - path: search/scorer/sqrt_cache.go
    symbols: [SqrtCache, MaxSqrtCache, init]
  - path: search/query/term.go
    symbols: [TermQuery, BoostVal, NewTermQuery, SetBoost, Boost, SetField, Field, Searcher]
---

# 把「没设置」做成可调用：指针接收者上的默认值、JSON 省略与可求值字符串；以及把浮点位模式翻转成可排序整数

## 先讲个场景

每个查询类型都有一个可选的 boost 字段。它有两种状态：**没设**（用默认 1.0）与**设了某个数**。Go 里表达「没设」的常规做法是用一个指针字段，`nil` 表示缺席（这使得带 `omitempty` 的 JSON 标签可以把空值省掉）。

麻烦在于调用方。它们不该写 `if q.BoostVal != nil { ... } else { 1.0 }` 这样的分支——那是把「默认值是多少」这条知识复制到每一个使用点。于是让**方法本身**处理 `nil` 接收者：`Value()` 与 `GoString()` 都定义在 `*Boost` 上，`nil` 时分别返回 `1.0` 与 `"boost unspecified"`。

另一个场景来自完全不相干的一处：把 `float64` 变成可排序的 `int64`。浮点数的位模式不是单调的——负数在高位上是 1，所以位模式大的反而数值小。要让「位模式顺序 = 数值顺序」，必须**翻转**。


第二个场景与浮点排序有关：搜索结果要按某个浮点字段排序，而排序器往往只认可比较的整数或字符串。若直接把 `float64` 的位模式当整数用，**负数会排到正数后面**——因为负浮点的最高位是 1，解释成有符号整数时是个很大的负数，但它的实际数值只是略微小于零。
## 一句话职责

`boost.go` 定义 `Boost` 这个 `float64` 的命名类型与两个**指针接收者**方法：`Value()` 给出实际权重（`nil` 时 1.0）、`GoString()` 给出用于 `%#v` 字符串化的文本（`nil` 时一句说明）。`numeric/float.go` 提供一对互逆的位模式变换，让浮点数可以按整数比较。`sqrt_cache.go` 则是一个 64 项的小表，供评分时按词频直接查平方根。

## 机制是什么

### `nil` 接收者是合法状态，方法负责兜底

```
func (b *Boost) Value() float64 {
	if b == nil { return 1.0 }
	return float64(*b)
}
```

在 Go 里对 `*T` 接收者的方法调用允许接收者为 `nil`——方法体照常执行，只要不解引用。这里正是利用这一点：**`nil` 是「未设置」的规范表示，而方法把它翻译成默认值**。

这条写法带来两个直接好处。其一，`TermQuery.Boost()` 可以写成一行 `return q.BoostVal.Value()`（字段为 `nil` 时方法仍可用）；其二，**调用方永远不用判空**。

`GoString()` 同样在 `nil` 上返回 `"boost unspecified"`——它不是返回 `"0"` 也不是返回空串，而是一句**能被读懂的缺席说明**。这对 `%#v` 打印与测试失败信息很重要：看到 `boost unspecified` 就知道是没设，而不是设成了零。

注意 `GoString()` 在非 `nil` 时用 `fmt.Sprintf("%f", *b)`——**`%f` 而不是 `%v`**，于是输出固定六位小数。这个选择让字符串化的结果稳定，便于比对。

<figure class="wiki-viz" data-viz="bleve-f19-boost-nil-receiver" data-kind="flow-chart" data-title="两种状态、两个方法、一个默认值"></figure>

### 位模式翻转：把「最高位是符号」换成「单调可排序」

`Float64ToInt64(f)` 与 `Int64ToFloat64(i)` 是一对互逆函数，各自只有三行：

```
fasint := int64(math.Float64bits(f))
if fasint < 0 { fasint = fasint ^ 0x7fffffffffffffff }
return fasint
```

读法：先取位模式当整数。若这个整数是负的（意味着浮点数的符号位是 1，即原值是负数），就把它与 `0x7fffffffffffffff` 异或——**只翻转低 63 位，保持符号位不变**。

效果是：负数（位模式高位为 1、整数解释为负）被映射到「更小」的整数区间，而且负得越多、整数越小；正数（位模式高位为 0、整数解释为正）保持原样，数值越大整数越大。于是**整数的顺序与浮点的数值顺序一致**。

为什么不直接反转所有位（`~x`）？那样符号位也会翻，正数会跑到负数区间去。**只翻低 63 位**恰好让「负浮点 → 负整数」「正浮点 → 正整数」这两段保持各自的符号，同时段内顺序正确。

`Int64ToFloat64` 是它的逆：若 `i < 0` 同样异或 `0x7fffffffffffffff`，再 `math.Float64frombits`。**两个函数的条件判断都是 `i < 0`**，这条对称性保证往返成立。

<figure class="wiki-viz" data-viz="bleve-f19-float-bits-order" data-kind="matrix-grid" data-title="三个区间与一次异或：正数、负数、以及只翻低 63 位"></figure>


第三个机制是那张 64 项的表。它与前两个不同：不是「怎么表达缺席」，而是「怎么把一次昂贵计算换成一次内存读」。三者放在一起说明这个包里的共同倾向——**凡是可以预先算好或用一个指针表示的状态，都不留给调用方判断**。

「缺席在内存与协议两层是同一个概念」这条一致性值得单独记一句：`nil` 指针既决定了内存里的状态，也决定了 JSON 里键的有无。两者对齐，才不需要在序列化层再写一遍「未设置怎么表示」。
## 数据结构长什么样

### 一个命名类型、两个自由函数、一张 64 项表

| 成员 | 形态 | 作用 |
|---|---|---|
| `Boost` | `type Boost float64` | 命名类型（不是别名，不能与 `float64` 混用） |
| `(*Boost).Value()` | 指针接收者，返回 `float64` | `nil` → 1.0 |
| `(*Boost).GoString()` | 指针接收者，返回 `string` | `nil` → `"boost unspecified"` |
| `Float64ToInt64` | 函数 | 位模式翻转 |
| `Int64ToFloat64` | 函数 | 逆变换 |
| `SqrtCache` | `[]float64`，长度 64 | 0..63 的平方根 |
| `MaxSqrtCache` | 常量 64 | 表的长度上界 |

`type Boost float64` 用的是**类型定义而不是类型别名**（`type Boost = float64` 会是别名）。这让「某个字段是不是 boost」在类型系统里可区分——`BoostVal *Boost` 与 `*float64` 不是同一个字段类型。代价是调用方必须显式转换。

`SqrtCache` 是包级 `var`，在 `init()` 里填满。**`init` 保证了任何包外使用之前它已经被填好**，因此 `SqrtCache[int(freq)]` 可以不加检查地直接索引——前提是 `freq` 落在 `0..63`。

<figure class="wiki-viz" data-viz="bleve-f19-boost-shapes" data-kind="layer-graph" data-title="命名类型、指针方法与包级表"></figure>


### 命名类型与别名的差别

`type Boost float64` 是类型定义：`Boost` 与 `float64` 是两个不同的类型，`q.BoostVal.Value()` 返回值可以赋给 `float64` 变量（因为 `float64(*b)` 显式转换过），但反过来把一个 `float64` 直接赋给 `*Boost` 字段则不行——必须经 `SetBoost` 转一次。

这层「麻烦」换来的是类型安全：一个函数参数类型若是 `Boost`，就不会被误传成任意浮点；而字段声明里的 `*Boost` 也明确标示「这是权重，不是随便一个数」。

### 三者的共同形状：一个定义点

三个机制各有一个「唯一的定义点」：默认值 1.0 只在 `Value()` 里出现一次；翻转常量 `0x7fffffffffffffff` 只在这两个函数里各出现一次；表的长度 `MaxSqrtCache` 只声明一次，`make` 与循环都用它。

这条形状让「改一处就到处生效」成为可能——调整默认权重、改翻转掩码、扩表长度，都只碰一处。对比之下，若默认值散落在若干 `Searcher` 构造点，改起来就要找齐所有位置。

### 表是包级变量而不是常量

`SqrtCache` 声明为 `var` 而非 `const`——切片本身不能是常量。真正固定的是它的**长度与内容**，但语言层面没有地方强制这两点：任何包内代码都能重新赋值 `SqrtCache = nil` 或改其中一项。

这条「可变的包级状态」是这段代码最脆弱的地方，也是它为什么只有 64 项的一个补充解释：表小，改动它造成的后果范围也小。真正的防线是「除 `init` 之外没人碰它」这条约定。

`Boost` 只有两个方法且都定义在指针类型上——**值类型 `Boost` 没有方法**。于是从字段拿到 `*Boost` 才能调 `Value()`，而拿到一个 `float64` 变量（已解引用）就调不了。这条设计强迫调用方保持「这是一份可选配置」的语义，直到真的要用时才转换。
## 怎么实现的

### 每个查询类型都要自己写一遍 `SetBoost`

`TermQuery` 的实现是：

```
func (q *TermQuery) SetBoost(b float64) {
	boost := Boost(b)
	q.BoostVal = &boost
}
func (q *TermQuery) Boost() float64 { return q.BoostVal.Value() }
```

`SetBoost` 先造一个局部 `Boost` 再取它的地址——**每次设置都分配一个新的 `Boost`**（它在堆上，因为地址逃逸了）。

这段代码在 `search/query/` 下几乎每个查询类型里都重复一遍（`*Boost` 字段出现在 20 多个文件里）。**没有用一个嵌入结构统一**，代价是重复，收益是每个查询类型的 JSON 形状可以各自定制（字段名同为 `boost`，但外层结构各不相同）。

`Searcher` 构造时传的是 `q.BoostVal.Value()`——**直接走指针方法**，所以未设置时自然得到 1.0，不需要在 `Searcher` 里再写一次判空。这正是把默认值放在方法里的收益落点。

### 平方根表只用 64 项

`SqrtCache` 只有 64 项。评分时 `freq` 超过 63 就必须回退到 `math.Sqrt`——那条回退逻辑在评分器里，不在这个文件里。**表的长度是「绝大多数文档的词频都在 64 以内」这条经验的编码**；超出就付一次真平方根。

`init()` 里用的是 `math.Sqrt(float64(i))` 逐个填，而不是一个静态数组字面量。**这保证了表里的值与 `math.Sqrt` 的结果逐位相同**——若手抄常量，一个末位错就会让「查表」与「回退」两条路径给出不同分数。


三个文件加起来不到一百行，但各自解决一个「否则会在很多地方重复」的问题：默认值、排序语义、以及一次昂贵计算。它们的共同点是**把一个分散的知识点收敛到一个定义处**。
## 一次操作里数据怎么变

设有人构造一个 `TermQuery` 但没调 `SetBoost`：`BoostVal` 是 `nil`。调 `q.Boost()` → `q.BoostVal.Value()` → 接收者为 `nil`，返回 `1.0`。`Searcher` 里把这个 1.0 传给 `searcher.NewTermSearcher`。**全程没有一次判空分支**。

若调 `q.SetBoost(2.5)`：局部 `boost := Boost(2.5)`，`q.BoostVal = &boost`。此后再调 `Value()` 返回 2.5，`GoString()` 返回 `"2.500000"`（六位小数）。

若打印 `%#v` 且未设置：`GoString()` 返回 `"boost unspecified"`。

再看浮点转换：把 `1.5` 转成整数。`Float64ToInt64(1.5)`：位模式的最高位是 0，`int64(...)` 是正的，不异或，返回那个位模式整数。把 `-1.5` 转：位模式最高位是 1，`int64` 为负，异或低 63 位，得到一个**更小的正整数？不——异或后符号位仍为 1，所以仍是负数**，但其绝对值被压缩，于是整体落在「比所有正浮点更小」的区间里。

这条性质正是「可排序」的定义：对任意两个浮点 `a`、`b`，`a < b` 当且仅当 `Float64ToInt64(a) < Float64ToInt64(b)`。**前提是两者都不是 `NaN`**——`NaN` 的位模式不参与这个序，转换函数不做检查。

`Int64ToFloat64` 走同一条路径反转：`i < 0` 时异或、然后 `Float64frombits`。两个方向的条件相同，于是对每个非 `NaN` 的浮点，往返得到原值。

最后看平方根表的一个边界：`freq = 0` 时 `SqrtCache[0] = math.Sqrt(0) = 0`。`freq = 63` 时表里有值；`freq = 64` 时已经越界——**调用方必须自己保证 `freq < MaxSqrtCache` 或走回退路径**。


第七个场景是往返的上界：`Float64ToInt64` 与 `Int64ToFloat64` 对 `+Inf`、`-Inf` 与 `±0` 都能正确往返。`+0` 与 `-0` 是不同位模式，转换后得到不同的整数——**于是「数值相等」的两个零在排序键上不相等**。这是位模式排序的一个已知副作用：它排的是「表示」而不是「值」。

第八个场景是字段为 `nil` 但被 JSON 序列化：`BoostVal *Boost` 带 `json:"boost,omitempty"`，于是未设置时 `boost` 键**整个不出现在输出里**。反序列化时缺键就得到 `nil`，回到「未设置」。**缺席在协议层与内存层是同一个概念**，这是 `nil` 表示法的一个额外收获。

若把默认值写成 `Boost(1.0)` 存在字段里，JSON 会输出 `"boost": 1.000000`，与「未设置」在协议上就无法区分了。

第九个场景是 `SetBoost` 的分配：每次调用 `boost := Boost(b)` 都会在堆上分配一个 8 字节的对象，因为它的地址被存进了 `q.BoostVal`。改一次 boost 就分配一次——**对查询构造期来说可以接受，但如果有人在循环里反复设置同一个查询的 boost，分配就会累积**。
## 关键取舍

- **「未设置」用 `nil` 指针 + 方法兜底。** 调用方零判空；代价是每次 `SetBoost` 都分配一个新的 `Boost`。
- **`GoString` 对 `nil` 返回一句说明而不是数字。** 打印与测试信息可读；代价是这个字符串不是合法数字。
- **`Boost` 是类型定义而不是别名。** 字段类型可区分；代价是调用方必须显式转换。
- **浮点排序用「翻低 63 位」而不是全反转。** 保留符号分段；代价是 `NaN` 不在这个序里，函数不做检查。
- **平方根表只有 64 项、用 `math.Sqrt` 填。** 与回退路径逐位一致；代价是超出 63 的词频要付真平方根。


这五条取舍背后是同一条判断标准：「这条知识应该放在哪里？」默认值放在方法里、缺席表达放在指针里、排序语义放在翻转函数里、表值放在初始化里——每一条都是把知识从多个调用点搬到一个定义点。
## 边界与常见误解

- **`nil` 接收者是合法的。** `Value()` 与 `GoString()` 都在 `nil` 上返回有意义的值。
- **`GoString()` 的输出不是数字。** 未设置时返回 `"boost unspecified"`。
- **`Boost` 不是 `float64` 的别名。** `type Boost float64` 是类型定义，两者不能直接互赋。
- **浮点排序不含 `NaN`。** 转换函数不做检查，`NaN` 的位模式不参与这个序。
- **`SqrtCache` 只有 64 项，索引 64 就越界。** 超出必须回退 `math.Sqrt`。

- **`+0` 与 `-0` 的排序键不同。** 位模式排序排的是表示而非数值，两个数学零会得到两个不同整数。
- **`Boost` 与 `float64` 不能隐式互赋。** 它是类型定义，跨越边界必须显式转换。
- **`omitempty` 让「未设置」在 JSON 里也缺席。** 若把默认值直接存进字段，协议层就无法区分「未设置」。
- **`MaxSqrtCache` 只在声明处出现一次。** `make` 与填表循环都引用它，扩表只需改一处。
- **`SqrtCache` 是可变的包级状态。** 语言不阻止任何人重新赋值或改元素，防线只有「除初始化外没人碰」这条约定。
- **每次 `SetBoost` 都会分配一个 8 字节对象。** 地址被存进字段，于是局部变量逃逸到堆。
- **方法只定义在指针类型上。** 拿到值类型的 `Boost` 无法直接调 `Value()`，必须先有指针。
- **`%f` 输出固定六位小数。** `GoString` 不用 `%v`，于是 `2.5` 打印成 `2.500000`，字符串比对时要按这个形。
## 源码落点

- [两种状态与两个方法](/D:/opensource-repos/search/bleve/search/query/boost.go#L18-L34)：`type Boost float64`、`Value` 的 `nil` 分支返回 `1.0`、`GoString` 的 `"boost unspecified"` 与 `%f`。
- [位模式翻转与逆变换](/D:/opensource-repos/search/bleve/numeric/float.go#L17-L31)：两个函数都以 `i < 0` 为条件、异或 `0x7fffffffffffffff`、`math.Float64bits`/`Float64frombits`。
- [平方根表](/D:/opensource-repos/search/bleve/search/scorer/sqrt_cache.go#L17-L26)：包级 `var`、`MaxSqrtCache = 64`、`init` 里用 `math.Sqrt` 填满。
- [查询类型里的一次具体用法](/D:/opensource-repos/search/bleve/search/query/term.go#L26-L63)：`BoostVal *Boost` 与 `omitempty`、`SetBoost` 的「造局部变量再取地址」、`Boost()` 的一行转发、`Searcher` 直接把 `Value()` 传给构造器。

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`search/query/boost.go`、`numeric/float.go`、`search/scorer/sqrt_cache.go` 与 `search/query/term.go`，本页所有符号的出处。
- [Go 规范：方法值与接收者](https://go.dev/ref/spec#Method_values)：本页只用它确认「指针接收者的方法可以在 `nil` 接收者上调用，只要不解引用」这一语义。

## 与主核 / AI 的关系

这是「把默认值放在能力上而不是调用点上」的一个具体做法：可选字段用 `nil` 表达缺席、方法把缺席翻译成默认值，于是使用处不必知道默认值是多少。另一半是把「不可比较的位模式」变成「可比较的整数」——翻低 63 位保住符号分段。需要记住的三条边界是——`nil` 接收者合法且必须处理、`GoString` 的缺席输出不是数字、以及浮点排序不含 `NaN`。把最后这条当成「也处理了 `NaN`」，会在把它当成排序键时静默地把 `NaN` 放到某个未定义的位置。

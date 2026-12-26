---
project: bleve
feature: interleave-morton-bits-and-float-transposition
title: "把两个三十二位值交错成一个六十四位：五步先移再与把位散开、两数各占一半，拆的时候按相反次序；以及一个把浮点位模式变成可排序整数的做法"
page_type: feature
schema_version: 2
refs:
  - path: numeric/bin.go
    symbols: [Interleave, Deinterleave, interleaveMagic, interleaveShift]
  - path: numeric/float.go
    symbols: [Float64ToInt64, Int64ToFloat64]
  - path: fusion/fusion.go
    symbols: [FusionResult, Hits, Total, MaxScore]
  - path: util/json.go
    symbols: [MarshalJSON, UnmarshalJSON]
---

# 把两个三十二位值交错成一个六十四位：五步先移再与把位散开、两数各占一半，拆的时候按相反次序；以及一个把浮点位模式变成可排序整数的做法

## 先讲个场景

地理坐标要变成一个数：**经度一个 32 位整数、纬度一个 32 位整数**，合成一个 64 位。合完之后要能「按这个数排序」——于是两个坐标的位要交错排开：**经度占偶数位、纬度占奇数位**。

这个交错后的数叫 Morton 码。它在上一个范围里与「空间位置」相关：**前缀相同的两个码，位置也相近**。


第二层麻烦在**「浮点能不能像整数一样排」**。浮点的位模式是 IEEE 754 规定的：正数与负数按位模式排，**恰好是「负数越大、位模式越大」**——与数值顺序相反。

第三层是**「`NaN` 怎么办」**：`NaN` 的位模式不落在那个有序区间里——于是这套保序变换对它不成立。

再补一句：这段代码被 `geo/morton` 一类的地方调用——**把二维坐标压成一个可排序的数**。

它的用途决定了它的输入输出：**一个 64 位整数、两个 32 位输入**。

所以这一页讲的是两套位级技巧，各管一种「用小整数表示大东西」。
## 一句话职责

`Interleave(v1, v2)` 把两个 `uint64` 的低 32 位用「五步先移后与」散到交替的位上，再把第二个左移一位或进去。`Deinterleave(b)` 按相反次序拆出一个。`Float64ToInt64`/`Int64ToFloat64` 一对把浮点的位模式变成一个**保序**的整数。

## 机制是什么

### 五个掩码各是一道筛子

```
var interleaveMagic = []uint64{
    0x5555555555555555, 0x3333333333333333, 0x0F0F0F0F0F0F0F0F,
    0x00FF00FF00FF00FF, 0x0000FFFF0000FFFF, 0x00000000FFFFFFFF,
    0xAAAAAAAAAAAAAAAA,
}
var interleaveShift = []uint{1, 2, 4, 8, 16}
```

**五个移位量是 `1 2 4 8 16`**（2 的幂逐级放大）。**掩码 `[0]` 是 `0x5555...`**——二进制里每隔一位一个 1，即「只留偶数位」。往后每个掩码的「连续段」变长一倍：两个 1、四个 1、八位、十六位、三十二位。

**掩码 `[6] = 0xAAAA...` 是 `[0]` 的反**——拆的时候用得到，它在 `Deinterleave` 的第一行里出现（`b & interleaveMagic[0]`？不，`Deinterleave` 用的也是 `[0]`——`0x5555...` 那一位）。

**先移再与** 这组操作的作用是「把相邻的位拉开到目标间距」：

| 步 | 移位量 | 效果 |
|---|---|---|
| 1 | 16 | 高 16 位与低 16 位拉开 |
| 2 | 8 | 每一半内部的 8 位再拉开 |
| 3 | 4 | 再细分 |
| 4 | 2 | 再细分 |
| 5 | 1 | 到最终的「每隔一位」 |

**五步的移位量从大到小。** 于是每条指令把「已被拉开的部分」再拉开一半。

<figure class="wiki-viz" data-viz="bleve-f22-interleave-bits" data-kind="flow-chart" data-title="把两个三十二位值交错成一个"></figure>

<figure class="wiki-viz" data-viz="bleve-f22-float-order-transform" data-kind="matrix-grid" data-title="浮点位模式的保序变换"></figure>

### 两个数各散一遍，再或起来

```
v1 = ...五步...;   // 只留偶数位
v2 = ...五步...;   // 同样五步
return (v2 << 1) | v1;
```

**`v1` 与 `v2` 经过同样五步之后都只占「交替的那一半位」**——`v1` 占偶数位。**然后 `v2 << 1` 让到奇数位，再 `| v1`**。

**这条「两个数不重叠」是整个算法能成立的依据**——它们占的位是互补的。

### 拆的时候次序相反

```
b &= interleaveMagic[0]
b = (b ^ (b >> interleaveShift[0])) & interleaveMagic[1]
...
```

**第一行先取 `0x5555...` 只留偶数位**——于是「另一个数」被滤掉。**然后五步右移并异或、每步跟着一个掩码，移位量从 `1` 到 `16`**——与缩过去的次序**相反**。

**用异或而不是或**：因为被移下来的那一位与原有的那一位可能都是 1；异或保证「原位的 1 与移来的 1 抵消为 0」，而实际上这两者不可能同时为 1（掩码保证）。


把这两层放在一起看，这一页的主题是**「用一种可排序的整数表示别的东西」**：Morton 码用一个 64 位整数表示一个二维点、`Float64ToInt64` 用一个 64 位整数表示一个浮点的序。

那条注释说这段代码「改编自 Lucene 的 `BitUtil`」——**也就是说 Bleve 这里并不自创位技巧，而是搬了 Lucene 里那段成熟实现**。

`Interleave` 里那十行是成对的（`v1` 五行、`v2` 五行）——**若把这两段写成循环，移位量要按顺序从表尾走到表头**；展开成十行是「为了不让循环变量出现」。

五个移位量从 `[4]` 到 `[0]` 倒着取，即从 16 到 1——**代码里读出来就是「先看表尾」**。

两个方向的移位量是同一个表——**交错从表尾到表头、拆解从表头到表尾**。
## 数据结构长什么样

### 三个文件的角色

| 文件 | 内容 |
|---|---|
| `numeric/bin.go` | 两个掩码表 + `Interleave`/`Deinterleave` |
| `numeric/float.go` | 浮点位模式的两向变换 |
| `fusion/fusion.go` | 一个三字段的结果结构 |

**`bin.go` 里那两张表都是 `var` 而不是 `const`**——Go 里没有「切片常量」，于是只能 `var`。**这使它们可以被改**（与 `util/keys.go` 一样的小代价）。

### `FusionResult` 三个字段

```
type FusionResult struct {
    Hits     search.DocumentMatchCollection
    Total    uint64
    MaxScore float64
}
```

**三个字段各是「命中列表」「总数」「最高分」**——**一个融合两个排序结果的产物**（`fusion` 包里有 `rrf.go` 与 `rsf.go` 两个融合算法）。

**`MaxScore` 在这里**：融合后要保留一个「最高分」供下游用。**这条让「融合」不只是重排列表、还要带着分数走。**

### `util/json.go` 的两个可替换函数

```
var (
    MarshalJSON   = json.Marshal
    UnmarshalJSON = json.Unmarshal
)
```

**它们被设成变量而非常量**——注释写着「Should only be overwritten during process init()」。**这条让测试或集成方可以在启动时换掉 JSON 实现**（比如换成更快的库）。

**注释里的「should only」是一个约定而不是强制**——技术上运行期也能改。


### `Interleave` 接收与返回的都是 `uint64`

它的签名 `Interleave(v1, v2 uint64) uint64`——**两个入参与一个返回值都是 64 位**，但注释说明只看每个入参的低 32 位。**于是高位被丢弃。**

**这条「只看低 32 位」是调用方要记住的前提**：若传进来的数超过 32 位，高半的位不会被交错进去。

### 那个「反掩码」`[6]`

七个掩码里前六个与「散开」相关、最后一个 `0xAAAAAAAAAAAAAAAA` 是 `[0]` 的反——**它在这段代码里没有被用到**（两个函数用的是 `[0]` 到 `[5]`）。

**这与「少一个」的推测不同**——那第 7 个条目是留着还是历史遗留，从代码里看不出理由。**只能确认：它存在、且这两函数不用它。**

`Interleave` 与 `Deinterleave` 都是包级函数——**没有类型、没有方法**，与 `size/sizes.go` 一样是「纯函数集合」。

`FusionResult` 的三个字段名是 `Hits`/`Total`/`MaxScore`——**与下游 collector 里的三个概念一一对应。**

`interleaveShift` 是 `[]uint` 而 `interleaveMagic` 是 `[]uint64`——**移位量是「无符号整型」，掩码是 64 位**。这两者类型不同只是因 Go 的移位要求。

两个掩码表都是包级变量——**与 `size/sizes.go` 的 `SizeOf*` 一样，它们是「包级的共享数据」。**

`Deinterleave` 与 `Interleave` 都只用一个 64 位参数——**这条「单参数」让它们都能被直接调**。

这两个函数的返回类型都是 `uint64`——**一个交错值、一个拆出来的 32 位结果（放在 64 位里）**。

`FusionResult` 是 `fusion` 包里三种类型之一——**另两个文件里是融合算法本身**。

`interleaveMagic` 有七个元素、`interleaveShift` 有五个——**两者的长度不同，这并非错位而是因为它们用途不同**。
## 怎么实现的

### 浮点位模式的保序变换

`Float64ToInt64(f)` 三行：

```
fasint := int64(math.Float64bits(f))
if fasint < 0 {
    fasint = fasint ^ 0x7fffffffffffffff
}
return fasint
```

**先把浮点变成它的 64 位位模式，再当成 `int64`。** 若它是负的（最高位为 1，即原浮点是负数），**异或 `0x7fffffffffffffff` 把低 63 位取反**。

**这条变换让「有符号整数的升序」与「浮点数的升序」一致**：

- 正浮点的位模式最高位是 0 → `int64` 为正、保持原样；
- 负浮点的位模式最高位是 1 → 异或低 63 位后，**绝对值越大的负浮点变成 `int64` 里越小的值**；
- 于是「所有负数」都小于「所有正数」，而各自内部也保序。

**逆变换 `Int64ToFloat64` 也是三行、同样是 `if i < 0`**——两条判断一样，于是往返成立。

### 那条注释的出处

`bin.go` 开头两行注释：「adapted from `org.apache.lucene.util.BitUtil`，which was adapted from bithacks」。

**「改编自 Lucene、那又改编自一篇位技巧网页」**——这条两跳的出处说明了这段代码的来源。**它不是什么新发明，是一个流传久远的位技巧。**


`Deinterleave` 里那五步的重点在「掩码逐级变宽」——**它反向撤销了 `Interleave` 把位拉开的过程**。

`util/json.go` 里那两个变量的名字是 `MarshalJSON`/`UnmarshalJSON`——**它们与 `encoding/json` 包里的同名函数重名**，在 imports 时用别名或直接包一层。**这种「同名变量」会让调用处看不出哪个是标准库、哪个是可替换的那个**。

`fusion.go` 里只有那个结构定义、没有任何函数——**结构是给 `rrf.go`/`rsf.go` 两个融合算法用的**。

`util/json.go` 里那句注释「Should only be overwritten during process init()`-like initialization」——**它把这个变量定位为「启动时可配」，与运行期热切换区分开**。
## 一次操作里数据怎么变

设两个值 `v1 = 0x00000001`（只有一个最低位）、`v2 = 0x00000000`。`v1` 做五步：移位逐步把它挪到更高的位；最终它落在偶数位的某一位上（具体哪一位取决于那五步的累积效果）。`v2` 全零、散完还是零。`(v2 << 1) | v1` 就是 `v1` 那个散开的结果。

再看 `Float64ToInt64(1.5)`：`1.5` 的位模式最高位是 0，`int64` 为正、不变。`Float64ToInt64(-1.5)`：位模式最高位是 1、`int64` 为负、异或低 63 位倒转。

再看 `Float64ToInt64(0.0)` 与 `Float64ToInt64(-0.0)`：**两者的位模式不同**（`-0.0` 最高位为 1），于是前者为正 0、后者异或之后是一个负数。**按这个序，`-0.0 < 0.0`——尽管它们数值相等。**

最后看 `Deinterleave(Interleave(a, b))`：它只拆出 `v1` 那半——**要得到 `b` 还得把结果右移一位再拆一次**（注释里写着「to get the other 32-bit value, shift it by 1 first」）。


第六条是「两个数都有值」：`v1` 散到偶数位、`v2` 散后左移一位到奇数位。`|` 合并时**因为是互补的位、不会相互覆盖**。

第七条是「`v1` 与 `v2` 相同」：交错结果是「每位都同样的两份」——**它仍是一个合法的交错值**，拆回去仍是两个相同的数。

第八条是「`Deinterleave` 收到一个交错值」：第一行 `b &= interleaveMagic[0]` 只留下偶数位（`0x5555...`）——**于是另一个数的位被滤掉**。

第九条是「拆另一个数」：把交错结果右移一位、再调一次 `Deinterleave`——**那次取到的是原本的 `v2`**（因为右移之后 `v2` 的位落到了偶数位）。

第十条是「`Float64ToInt64` 收到正无穷」：位模式最高位为 0、`int64` 为正——**它落在这个序的最顶端附近**（比所有有限正浮点都大）。

第十一条是「收到负无穷」：最高位为 1、异或低 63 位——**落在最底端附近**（比所有有限负浮点都小）。

第十二条是「往返 `Int64ToFloat64(Float64ToInt64(x))`」：对每个非 `NaN` 的浮点还原成原值——**因为两个方向的判断条件相同。**

第十三条是「`MarshalJSON` 在启动时被换掉」：换成一个更快库的那个函数——**此后所有调它的地方都走新的**。

第十四条是「运行期把它换掉」：技术上可以，但注释说「should only ... during process init」——**那是一个约定、不是语法禁止**。
## 关键取舍

- **五步先移再与。** 位散得开；代价是每步两个操作、共十步。
- **两个掩码表是 `var`。** 表达清楚；代价是可被改。
- **两数各占一半位。** 合起来无冲突；代价是拆时要分别拆。
- **拆用异或而不是或。** 在掩码保证下等价；代价是读的人要想一下。
- **浮点变换用异或 `0x7fff...`。** 保序；代价是 `NaN` 不适用、`±0` 不相等。
- **两个方向的判断都是 `i < 0`。** 往返对称；代价是「原浮点正负」与「整数正负」的对应要读一遍才明白。
- **JSON 函数设成可替换的变量。** 可在启动时换实现；代价是「约定只在 init 改」没有强制。
- **`FusionResult` 保留 `MaxScore`。** 下游可用；代价是融合要带着分数走。


八条取舍的共同背景是**这是一段位运算**：它的价值在「快且省内存」。一条约 20 条位指令的路径，比一次查表或一次对象分配廉价得多。
## 边界与常见误解

- **`Deinterleave` 只拆出其中一个数。** 另一个要右移一位再拆。
- **`Float64ToInt64` 让 `-0.0` 与 `0.0` 的排序键不同。** 它排的是位模式。
- **`NaN` 不适用这套序。** 转换不做检查。
- **两个方向的判断都是 `i < 0`。** 那条对称保证往返。
- **掩码表 `[6]` 是 `[0]` 的反。** 在拆的某些步用得到。
- **`MarshalJSON` 是变量。** 技术上运行期也能改，注释里的「should only」是约定。
- **`FusionResult` 的三个字段各管一件事。** 命中列表、总数、最高分。

- **只看低 32 位。** 入参高半的位被丢弃。
- **`interleaveMagic[6]` 在这两个函数里没被用到。** 它在表里存在。
- **拆另一个数要先右移一位。** 注释里明说了。
- **`±0` 数值相等但排序键不同。** 位模式排序的已知现象。
- **`±Inf` 的变换也成立。** 落在这套序的两端。
- **往返对非 `NaN` 成立。** 两个方向的条件一致。
- **换掉 `MarshalJSON` 是全局的。** 所有调用处一起变。
- **「只在 init 改」是约定。** 运行期改不报错。
- **两个掩码表都是包级变量。** 可被改。
- **位运算的输入只取低 32 位。** 这是注释里的前提。
- **`Deinterleave` 只有一个参数。** 一个 64 位交错值。
- **两个函数的输入都只看低 32 位（`Deinterleave` 看整个 64 位）。**
- **`Deinterleave` 的返回值是一个 64 位整数。** 值只占 32 位。
- **`FusionResult` 三个字段与下游 collector 的概念对应。**
## 源码落点

- [两张表：七个掩码与五个移位](/D:/opensource-repos/search/bleve/numeric/bin.go#L3-L13)：`interleaveMagic` 的七个十六进制常量、`interleaveShift = []uint{1, 2, 4, 8, 16}`。
- [`Interleave` 的五步与合并](/D:/opensource-repos/search/bleve/numeric/bin.go#L15-L30)：两个数各做五步 `(v | (v << s)) & m`、最后 `(v2 << 1) | v1`、以及那条「adapted from org.apache.lucene.util.BitUtil」注释。
- [`Deinterleave` 的反序拆](/D:/opensource-repos/search/bleve/numeric/bin.go#L32-L40)：`b &= interleaveMagic[0]`、五步 `(b ^ (b >> s)) & m`、以及「to get the other 32-bit value, shift it by 1 first」。
- [浮点变换的两个方向](/D:/opensource-repos/search/bleve/numeric/float.go#L7-L18)：`int64(math.Float64bits(f))`、`if fasint < 0 { ... ^ 0x7fffffffffffffff }`、`Int64ToFloat64` 的 `if i < 0` 与 `Float64frombits`。
- [`FusionResult` 三个字段](/D:/opensource-repos/search/bleve/fusion/fusion.go#L21-L25)：`Hits`、`Total`、`MaxScore`。
- [两个可替换的 JSON 函数](/D:/opensource-repos/search/bleve/util/json.go#L18-L22)：`MarshalJSON`/`UnmarshalJSON` 与「Should only be overwritten during process init()」那句注释。

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`numeric/bin.go`、`numeric/float.go`、`fusion/fusion.go`、`util/json.go`，本页所有符号的出处。
- [位操作技巧（Stanford bithacks）](https://graphics.stanford.edu/~seander/bithacks.html)：本页只用它确认「先移再与可以逐级把位散开」这类位技巧的出处——`bin.go` 的注释自己引用了它。

## 与主核 / AI 的关系

这是「用一个 64 位整数同时装两个 32 位坐标并保持空间局部性」的一组做法：五步先移再与把位散开、两数各占一半、拆时按相反次序。需要记住的三条边界是——`Deinterleave` 只拆出其中一个数、`±0` 的排序键不同、以及 `NaN` 不适用这套保序变换。把第一条当成「一次拆出两个数」，会在取另一个坐标时拿到错的值。

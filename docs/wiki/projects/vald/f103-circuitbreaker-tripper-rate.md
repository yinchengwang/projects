---
project: vald
feature: circuitbreaker-tripper-rate
title: "熔断的跳闸条件：Tripper 接口（ShouldTrip(Counter) bool）、TripperFunc 把普通函数适配成它、NewRateTripper 给出按失败比例的默认实现——样本数不超过下限先不跳，否则失败数除以总数大于等于阈值就跳"
page_type: feature
schema_version: 2
refs:
  - path: internal/circuitbreaker/tripper.go
    symbols: [Tripper, ShouldTrip, TripperFunc, NewRateTripper, Counter, Successes, Fails, float32, int64, rate, min]
  - path: internal/circuitbreaker/state.go
    symbols: [State, StateUnknown, StateClosed, StateOpen, StateHalfOpen, String]
---

# 熔断的跳闸条件：Tripper 接口（ShouldTrip(Counter) bool）、TripperFunc 把普通函数适配成它、NewRateTripper 给出按失败比例的默认实现——样本数不超过下限先不跳，否则失败数除以总数大于等于阈值就跳

## 先讲个场景

一个熔断器要回答「**现在该跳闸吗**」。 **判断条件可能有很多种**：失败比例超了、连续失败几次、超时太多。 **于是把这个判断抽成一个接口：**给一个计数器、回一个布尔。



一个熔断器要知道「现在该不该跳闸」，但判断条件可以是比例、可以是连续失败次数等等。


于是把「该不该跳」抽成一个接口：传入一个计数器、回一个布尔值。


这页讲的只有接口、适配函数与那个默认的比例判定，不涉及熔断器其它部分。


这种跳闸条件的设计思路在很多熔断器里都常见，这一页只看其中一种。


这里不讲它如何切换状态，只讲它怎么决定「该不该跳」这个布尔值。


下面先把接口的签名与那个默认实现并排放在一起看，再看一次判定里那两个计数的用法。

第二层麻烦是**「怎么让这个判断可换」**：接口与函数类型。**
## 一句话职责

`Tripper` 接口只有一个方法 `ShouldTrip(Counter) bool`。 `TripperFunc` 是 `func(Counter) bool` 的类型，它实现了 `Tripper`（转调那个函数）。 `NewRateTripper(rate float32, min int64) Tripper` 返回一个按失败比例判断的 `Tripper`：**总样本数（成功 + 失败）不超过 `min` 就返回 `false`**，否则返回 `失败数 / 总数 >= rate`。另附 `State` 枚举（状态名）。

## 机制是什么

### 一个接口

```
type Tripper interface { ShouldTrip(Counter) bool }
```

**一个方法、一个入参、一个布尔。** **于是**「该不该跳闸」就是它。 **传入的是 `Counter`**——**于是**判断所需的计数由那个类型给。

### `TripperFunc`：把函数变成接口

```
type TripperFunc func(Counter) bool
func (f TripperFunc) ShouldTrip(c Counter) bool { return f(c) }
```

**一个函数类型**——**给它定义 `ShouldTrip` 方法**——**于是**任何 `func(Counter) bool` 都能被转成 `TripperFunc` 然后当 `Tripper` 用。 **这就是 Go 里「用函数适配接口」的常见写法。**

**「闭包就能带状态」**——**于是** `NewRateTripper` 用闭包捕获 `rate` 与 `min`、返回一个 `Tripper`。

### 默认实现：`NewRateTripper`

```
func NewRateTripper(rate float32, min int64) Tripper {
    return TripperFunc(func(c Counter) bool {
        successes, fails := c.Successes(), c.Fails()
        if fails+successes <= min { return false }
        return float32(fails)/float32(successes+fails) >= rate
    })
}
```

**两步**：

1. 从计数器取「成功数」与「失败数」。
2. **若 `fails + successes <= min` → `false`**（样本太少、先不跳）。
3. 否则算 **`float32(fails) / float32(successes+fails)`**——失败占总数的比例——**`>= rate` 就 `true`**。

**「`<= min`」**——**是「不超过」，于是「正好等于 min」也还不跳**——**要到 `min + 1` 才开始判断。**

**「`>= rate`」**——**是「大于等于」，于是「正好等于阈值」也算到了**。

**「`float32(fails)/float32(successes+fails)`」**——**两边都转成 `float32` 再做除法**——**于是**这是浮点除法、不是整数除法。

**「`min` 是 `int64`、`rate` 是 `float32`」**——**两个入参类型不同。** **于是**「下限是一个大整数、比例是一个单精度浮点」。

<figure class="wiki-viz" data-viz="vald-f103-tripper-rate" data-kind="flow-chart" data-title="熔断器的「跳闸条件」：一个接口、一个函数类型、一个默认实现"></figure>

<figure class="wiki-viz" data-viz="vald-f103-state-enum" data-kind="matrix-grid" data-title="状态枚举：零值是未知，String 走 default 给 unknown"></figure>

### 那个 `State` 枚举

**同一个包里还有 `state.go`**：

```
type State uint32
const ( StateUnknown State = iota; StateClosed; StateOpen; StateHalfOpen )
func (s State) String() string { … "closed" / "open" / "half-open" / "unknown" }
```

**四个状态**：未知、关闭、打开、半开——**`iota` 从 0 起**。 **`String()` 把每个转成小写名字**——**`unknown` 是 `default` 分支**——**于是**「不认识的值」也叫 unknown。

**「`StateUnknown` 是 0」**——**于是**「零值状态」就是「未知」。 **`StateClosed` 是 1、`StateOpen` 是 2、`StateHalfOpen` 是 3。**



先把接口与默认实现分两层看，再解释它们之间的适配关系。


下面先把整个实现贴出来，再逐行解释其中两个条件各自的用意。


注意上面那段代码里有两处比较，一处是样本总数与下限比、一处是比例与阈值比。


所以那几个比较符的写法决定了边界行为，读的时候不可换个方向去理解。


总的来说，本页想说明一个事实：默认的比例判定很直接，关键在于先卡住样本下限。

把这两层放在一起看，这一页是**一个「该不该跳闸」的判定器**。**
## 数据结构长什么样

### `Counter` 只被用到两个方法

**`Successes()` 与 `Fails()`**——**返回什么类型**本页不展开。 **本页只按那两个值的和当作「总数」——**于是**「总数 = 成功 + 失败」，没有单独的总数方法。**

### `TripperFunc` 就是那个函数签名

**`func(Counter) bool`**——**一个参数、一个布尔返回值。** **于是**任何同签名的函数或闭包都能转成它。 **`NewRateTripper` 返回的是 `Tripper`（接口）、里面装的是 `TripperFunc`。**

### `rate` 与 `min` 被闭包捕获

**`rate float32`、`min int64`**——**两个值都在闭包里**——**于是**每次 `ShouldTrip` 都能用。 **于是**「一个 tripper」=「一个闭包 + 两个常量」。

### `State` 是 `uint32`

**底层是 `uint32`**——**于是**能取四个小值。 **`String()` 是值接收者**——**于是**`StateClosed.String()` 直接能调。


### 一个接口、一个函数类型、一个构造函数

**三个东西各一个职责。** **`Tripper` 是契约、`TripperFunc` 是适配器、`NewRateTripper` 是默认条件的工厂。**

### `NewRateTripper` 的两个入参

**`rate float32` 与 `min int64`**——**于是**一个是比例阈值、一个是样本下限。 **两个都由调用方定。**

### 那个 `Counter`


这一段把那个接口、那个函数适配类型与那个默认构造函数的入参再说清楚一些。


最容易忽略的是：那两个入参并不都是同一个类型，一个是单精度浮点、一个是长整数。


四个状态名分别是未知、关闭、打开与半开，分别对应 0、1、2、3 四个小整数。


那个接口与那个函数类型之间差一步转换，这一步靠 Go 的方法集规则来完成。


还有那个状态枚举，它的 `iota` 从零起，所以未赋值的零值就是未知状态而非关闭。


看清楚这一点之后，再看下面一次判定里这几个数据各自是怎么被用上的。


也别忘了那个 `Tripper` 返回值是接口类型，具体装着的那个闭包或函数是看不见的。


再补充一点：那两个计数都来自同一个计数器对象，说明它们是同一次统计的两个分量。


要理解这个判定器，关键就在于分清接口与实现、以及哪两个参数被抓住。


最后提醒：状态枚举虽然在这个包里，但本页没有找到判定函数用到它的地方，两者只是同包关系。


那两个角色的分工很清楚：接口对调用者承诺一个方法，实现者则被藏在一个函数或闭包里。

**接口 `Counter`**——**本页只按它有 `Successes()` 与 `Fails()` 说。** **另 `state.go` 里有 `State`、一个 `uint32`。**
## 怎么实现的

### 为什么用「函数类型 + 方法」的写法

**Go 不允许给 `func` 直接加方法**——**于是**起一个具名类型 `TripperFunc`、再给它加 `ShouldTrip`。 **于是**「普通函数 → 接口」的转换一行 `TripperFunc(f)` 就行。

### 为什么先判 `min` 再算比例

**样本太少时比例没有意义**——**例如 1 次失败、0 次成功，比例是 1.0、却不该据此跳闸。** **于是**先卡一个下限。 **那条 `<=` 让「正好达到下限」也仍不判。**

### 为什么转 `float32`

**`fails` 与 `successes` 大概是整数**——**若用整数除法会是 0 或 1。** **于是**两边都转 `float32` 再除。 **于是**阈值 `rate` 也是 `float32`。

### 本页不展开的

**谁调用 `ShouldTrip`**、**`Counter` 是什么类型**（一个结构体？一个接口？）、**`State` 在哪用**——**本页都没读。**



另外要说明：那个计数接口的方法名是首字母大写的，所以它是导出的、跨包可见。


还有一个细节：那个判定函数没有修改计数器的任何字段，只是读那两个数。


这些实现细节都只是按源码字面读出来的，没有对边界数值做过实测。


若想在别处使用同样的阈值，直接再调一次这个构造函数就可以了，每次得到的都是独立的闭包。


至于那个 `String` 方法的分支，本页只是按四个 case 分别给出的字符串来讲。


把上面的解释拼起来看，这个函数做的事不过是两个条件与一次除法偶然组合在一起。

**两个 Go 文件加起来七十来行**——**都很短。**
## 一次操作里数据怎么变

**`NewRateTripper(0.5, 10)`**：得到一个 `Tripper`。

**计数：成功 6、失败 4**：总数 10，`<= 10` → `false`。 **不跳。**
**成功 5、失败 6**：总数 11 > 10，比例 6/11 ≈ 0.545 >= 0.5 → `true`。 **跳。**

**成功 0、失败 1**：总数 1 <= 10 → `false`。 **不跳**（即使比例是 1.0）。
**rate 设 0.0**：只要总数超过 `min`，任何比例都 `>= 0` → `true`。

**`StateClosed.String()`** → `"closed"`。 **一个不认识的 `State(9)`** → `"unknown"`。


**再看一个「正好等于阈值」**：**比如 `rate = 0.5`、成功 1、失败 1、且 `min` 设 0**——**总数 2 > 0、比例 0.5 `>= 0.5` → `true`。**


下面用两个具体的计数例子说明什么时候返回真、什么时候返回假，以及状态名字串怎么给出来。


若把那个 `min` 设得很大，那么很长一段时间里它都返回假，不跳闸。


下面把「还在下限内」「刚过下限且比例不足」「刚过下限且比例达标」三种情形分开写。


而那个除法如果改成整数相除，小比例的结果会变成零，所以必须两边先转浮点。


另外，假如成功与失败加起来恰好等于那个下限，仍然返回假、不会进入比例判断。


这些例子都只是按代码字面推算的，本页并没有真的编译运行过这一段逻辑。


此外那个状态名字串只在需要显示时调，不会影响任何跳闸判断。


另外，如果把阈值设成一，那么只有全部失败时比例才达到一、才会跳。


比如成功 9、失败 2、下限 10：总数 11 超过下限，比例约 0.182，若阈值 0.2 则不跳。


若阈值设成 0.5、成功与失败相等，那个浮点运算的结果很可能是精确的中间值。


实际调用时，那个判断函数几乎不做什么重活，只读两个数、做一次除法而已。


例如阈值设 0.3、下限设 5，成功 4 失败 1 时总数 5 不超下限，仍返回假。


若是成功 50、失败 10、下限 20、阈值 0.1，则总数为 60、比例约 0.167，达到阈值、返回真。


而若失败数是零，比例就是零，不可能达到一个正的阈值，永远不跳。

**一个细节是「`min` 是负的呢」**：**`fails+successes <= min` 永假**——**于是**每次都算比例。 **本页只按字面说。**
## 关键取舍

- **接口只有一个方法。** 任何条件都能实现；代价是「每个实现都要有个计数可读」。
- **`TripperFunc` 用函数适配接口。** 闭包可用；代价是「多一个具名类型」。
- **默认实现按失败比例。** 简单；代价是「不区分失败的严重程度」。
- **先卡 `min` 下限。** 小样本不乱跳；代价是「真出问题也要等到下限后才跳」。
- **`<= min` 不跳。** 正好达到下限也先按兵不动；代价是「下限的定义要读懂」。
- **浮点除法。** 比例不丢；代价是「`float32` 有精度」。
- **阈值比较用 `>=`。** 正好达到也跳；代价是「边界算「到」了」。
- **`rate` 与 `min` 是闭包捕获的。** 创建后不可改；代价是「要换阈值得新建一个 Tripper」。
- **`State` 的零值是未知。** 未赋值时不误判成「关闭」；代价是「默认值无意义」。



另外，那两个常量参数被闭包俘获，意味着创建之后阈值与下限都不能再变。


这些取舍合在一起，就构成了这个很短的默认判定逻辑的全部行为。


可见这组取舍本身就说明了接口与默认实现分离的用意。

九条取舍的共同背景是**一个按失败比例的熔断判定**。**
## 边界与常见误解

- **总数 = `Successes() + Fails()`。** 没有「其他」这个类别在代码里。
- **`min` 是「不超过」不跳。** 正好等于下限时仍不判断比例。
- **阈值比较是 `>=`。** 正好等于 `rate` 也跳。
- **比例是浮点除法。** 两边都转 `float32`。
- **`StateUnknown` 是 0。** 零值 = 未知。
- **不认识的状态值 `String()` 给 `"unknown"`。** 走 `default`。

- **`min` 为负时不再保护。** 计算比例一直做。**

- **`min` 设得很大时长期不跳。** 返回假。


- **阈值与下限创建后固定。** 要改就换一个新的判定器。


- **比例用的是浮点除法。** 先转成单精度再做除法。


- **总数正好等于下限时不跳。** 判断条件是不超过它。


- **本节只是静态推断。** 未编译也未运行。


- **状态名字串不参与判定。** 只是用来显示。


- **阈值设为一意味着全失败才跳。** 只要有一次成功比例就小于一。


- **比例为 0 时永不跳。** 失败为零时永远不到任意正阈值。


- **阈值加下限同时生效。** 先看下限、再看阈值。


- **判定函数只读不写。** 不修改计数器。


- **那个状态名字串只对小写做转换。** 四个外部名字是小写的。

- **总数与 `min` 比时是 `<=`。** 正好等也保护。**
## 源码落点

- [`Tripper` 接口与 `TripperFunc` 适配器](/D:/opensource-repos/vector/vald/internal/circuitbreaker/tripper.go#L17-L27)：`type Tripper interface { ShouldTrip(Counter) bool }`、`type TripperFunc func(Counter) bool`、`func (f TripperFunc) ShouldTrip(c Counter) bool { return f(c) }`。
- [`NewRateTripper`：取两计数、判 `<= min`、算比例 `>= rate`](/D:/opensource-repos/vector/vald/internal/circuitbreaker/tripper.go#L29-L40)：`if fails+successes <= min { return false }`、`return float32(fails)/float32(successes+fails) >= rate`。
- [`State` 枚举与 `String()`](/D:/opensource-repos/vector/vald/internal/circuitbreaker/state.go#L16-L39)：`StateUnknown State = iota`、`StateClosed`、`StateOpen`、`StateHalfOpen`、`switch s { … default: return "unknown" }`。

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)：`internal/circuitbreaker/tripper.go` 与 `internal/circuitbreaker/state.go`，本页所有符号的出处。
- [Go 官方文档：方法集](https://go.dev/ref/spec#Method_sets)：本页只参考「给函数类型定义方法后，它就能满足接口」这条规则。

## 与主核 / AI 的关系

这一页是熔断器的「跳闸条件」：一个单方法接口、一个函数适配类型、一个按失败比例的默认实现。需要记住的三条边界是——先看 `fails+successes <= min`（正好等于下限也不跳），再算 `float32` 失败占比并比较 `>= rate`（正好等于阈值就跳），以及 `State` 的零值是未知而不是关闭。

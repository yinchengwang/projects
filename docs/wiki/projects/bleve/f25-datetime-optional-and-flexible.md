---
project: bleve
feature: datetime-optional-and-flexible
title: "「可选的日期解析器」与它背后的「灵活」解析器：optional 包只登记一个名字并把六个格式交给 flexible.New；flexible 的 ParseDateTime 从第一个起逐条 time.Parse、成功返回「时刻 + 命中的格式」、都失败给 ErrInvalidDateTime；它的构造函数会校验配置里有没有 layouts"
page_type: feature
schema_version: 2
refs:
  - path: analysis/datetime/optional/optional.go
    symbols: [Name, rfc3339NoTimezone, rfc3339NoTimezoneNoT, rfc3339Offset, rfc3339NoTime, layouts, DateTimeParserConstructor, time, flexible, RFC3339Nano, RFC3339, analysis, registry]
  - path: analysis/datetime/flexible/flexible.go
    symbols: [Name, DateTimeParser, layouts, New, ParseDateTime, time, Parse, ErrInvalidDateTime, DateTimeParserConstructor, config, layouts, string, init, registry, RegisterDateTimeParser]
---

# 「可选的日期解析器」与它背后的「灵活」解析器：optional 包只登记一个名字并把六个格式交给 flexible.New；flexible 的 ParseDateTime 从第一个起逐条 time.Parse、成功返回「时刻 + 命中的格式」、都失败给 ErrInvalidDateTime；它的构造函数会校验配置里有没有 layouts

## 先讲个场景

有人往索引里写日期——**格式五花八门**：带不带纳秒、带不带时区、用 `T` 还是空格、只有日期没有时间。**于是需要一种「试试几个格式、哪个行就用哪个」的解析器。**


第二层麻烦是**「谁来真的挨个试」**——不是每个解析器自己写一遍循环。

**下面先看格式，再看引擎。**

**一句结束：六个格式、一个试解析的引擎。**

**两样各看一段。**


往索引里写日期时，输入的格式往往五花八门，得有一种宽松的解析器。


这篇文章讲的就是这两层：预设与引擎，以及各自要配置什么。


有人想用现成的一套，有人想自己列格式，于是分出两个名字。


下面把预设的格式清单与通用的解析引擎分开来看。


这两种可用法各有自己的名字，挑一个就行。


现成的那一套不够时，自己配一份 layouts 即可。

**下面先看格式串，再看解析循环。**
## 一句话职责

`optional` 包：`const Name = "dateTimeOptional"`、一个**固定的** `layouts` 六项切片、一个 `DateTimeParserConstructor`——**它不管配置、直接 `flexible.New(layouts)` 返回**。`flexible` 包：`DateTimeParser{layouts []string}`、`New(layouts)`、`ParseDateTime`（逐条 `time.Parse`）、以及它自己的构造函数（从 config 的 `layouts` 里取）。

## 机制是什么

### `optional` 包的四个自定义格式串

```
const rfc3339NoTimezone = "2006-01-02T15:04:05"
const rfc3339NoTimezoneNoT = "2006-01-02 15:04:05"
const rfc3339Offset = "2006-01-02 15:04:05 -0700"
const rfc3339NoTime = "2006-01-02"
```

**Go 的参考时间（`2006-01-02 15:04:05`）写法**——**这是 Go 的「布局串」。** **这四个是自定义的**：**无时区的（T 分隔）、无时区的（空格）、带偏移的、只有日期的。** **另外两个借用标准库：**`time.RFC3339Nano` 与 `time.RFC3339`。

### 那个六项 `layouts` 的顺序

```
var layouts = []string{ time.RFC3339Nano, time.RFC3339, rfc3339NoTimezone, rfc3339NoTimezoneNoT, rfc3339Offset, rfc3339NoTime }
```

**先两个标准（带纳秒的、不带纳秒的）、再四个自定义。** **于是**带纳秒的优先、只有日期的最后。

**「顺序重要吗？」**——**`flexible` 是逐条试、第一个成功的就用。** **而 `RFC3339Nano` 在 `RFC3339` 之前**——**于是**带纳秒的输入会先落在 Nano 那个格式上。

### `optional` 的构造函数不管配置

```
func DateTimeParserConstructor(config map[string]interface{}, cache *registry.Cache) (analysis.DateTimeParser, error) {
    return flexible.New(layouts), nil
}
```

**它收 `config` 与 `cache`、但都不用**——**直接返回 `flexible.New(layouts)`（第二个返回值 `nil`、即无错误）。** **于是「选了 dateTimeOptional 这个名」就不用配 `layouts`。**

### `flexible` 的 `ParseDateTime`

```
func (p *DateTimeParser) ParseDateTime(input string) (time.Time, string, error) {
    for _, layout := range p.layouts {
        rv, err := time.Parse(layout, input)
        if err == nil { return rv, layout, nil }
    }
    return time.Time{}, "", analysis.ErrInvalidDateTime
}
```

**逐个 layouts、`time.Parse(layout, input)`**——**成功就返回三个东西**：**那个 `time.Time`、那个 `layout` 串、`nil`。**

**「成功的返回值里那个 layout」**——**于是调用方能知道「用的是哪一个格式」**——**这个细节很实用（比如要反过来按同一格式输出，或用它做诊断）。**

**都失败**：**返回零值 `time.Time{}`、空串、`analysis.ErrInvalidDateTime`**。

### `flexible` 的构造函数会校验

```
layouts, ok := config["layouts"].([]interface{})
if !ok { return nil, fmt.Errorf("must specify layouts") }
```

**从 `config["layouts"]` 取**——**类型断言为 `[]interface{}`**；**断言失败 → 返回 `nil, 错`（「must specify layouts」）。** **然后遍历、把其中是 `string` 的元素收进 `layoutStrs`；** **最后 `return New(layoutStrs), nil`。**

**「非 `string` 的元素被跳过」**——**于是**一个含数字的 layouts 不会报错、只是跳过那个。 **「所以」`flexible` 的 layouts 可以是空的（若都跳了）——而 `ParseDateTime` 会直接落到 `ErrInvalidDateTime`。**

### 两个 `Name`

**`optional`：`"dateTimeOptional"`；`flexible`：`"flexiblego"`。** **于是它们各自登记一个名字。**

**`flexible` 的 `init()` 里 `registry.RegisterDateTimeParser(Name, DateTimeParserConstructor)`**——**失败就 `panic`。** **于是「注册失败」在启动就炸。**

<figure class="wiki-viz" data-viz="bleve-f25-datetime-optional-layouts" data-kind="flow-chart" data-title="日期可选解析器：六个格式挨个试"></figure>

<figure class="wiki-viz" data-viz="bleve-f25-two-names-preset-engine" data-kind="matrix-grid" data-title="两个名字：preset 与 engine"></figure>

### 「预设」与「引擎」的关系

**`optional` 不自己解析**——**它只把一套固定 layouts 交给 `flexible.New`。** **于是**「可选」是一种「预设」；**`flexible` 是那个「可配的引擎」。**

**而 `flexible` 的 `New(layouts)` 不校验 layouts**（构造函数直接建一个）。**于是**空的 layouts 是合法的、只是解析永远失败。


把这两层放在一起看，这一页的主题是**「一套预设格式与一个通用的试格式引擎」**。

**那个 `registry.Cache` 是一个注册表缓存**——**于是**构造函数留着这一位。**

**那个 `analysis.ErrInvalidDateTime` 来自 `analysis` 包**——**于是**是一个共享错误。**

**那个 `cache` 参数在 `optional` 里没用上**——**但**签名里留着。**

**那个 `optional` 的包名就是 `optional`**——**于是**它专门装这一个预设。**

**那个 `flexible` 的构造在被注册表调用时**——**于是一份配置换来一个解析器。**

**那个 `flexible.New` 收的是一份 `[]string`**——**于是**传什么存什么。
## 数据结构长什么样

### `DateTimeParser` 只有一个字段

```
type DateTimeParser struct { layouts []string }
```

**一个「布局串的切片」**——**于是**解析器就是「一串格式」。 **`New(layouts)` 把传进来的切片直接存起来、不拷贝。**

### 那个 `optional` 的 `layouts` 是包级 `var`

**一个可变的包级变量**——**于是**外面（同包）能改它。 **正常用法只读。**

### 四个常量就是一个格式串

**`rfc3339NoTimezone` 等四个都是 `const string`**——**于是**它们只是字面量。

### 那个 `Name` 是常量

**两个包各一个 `const Name`**——**于是**注册用的名字。 **`"dateTimeOptional"` 与 `"flexiblego"`。**


### 那个 `layouts` 的两处

**`optional` 里一份固定的六个；`flexible` 里一份构造时传进去的。** **前者是常量池、后者是实例字段。**

### 一个 `analysis.DateTimeParser` 接口

**两个构造函数都返回这个接口**——**于是**注册表不关心具体类型。 **里面应当有 `ParseDateTime` 方法。**

### 那个 `time.Time` 与 `string` 与 `error`

**`ParseDateTime` 返回三个值**——**三个各有各的意思。** **第一个是结果、第二个是命中格式、第三个是错。**

**两个包里各一份 layouts。**

**一份固定、一份可配。**

**一个切片、一个名字常量、一个格式串数组。**

**`optional` 那个变量就是六个串。**

**`flexible` 那个字段是一串串。**

**一个切片加一个名字。**

**那个切片可以空。**

**两个小包、一处字段、一个接口。**

**没有复杂嵌套。**

**一个接口、两个实现。**


要说清的东西很少：一个格式切片、一个名字、一个接口与两个实现。


它们之间靠的是一个接口与一个共享的解析循环，没有别的封装。


而那个接口本身没有字段，它只是一个契约。


两份格式清单一个写在包级变量里、一个在构造时交进来，全部是字符串。


这个设计里只有数据与一个接口，没有缓冲区、没有缓存。


读完这一节只需记住一句话：两个包各持一份字符串切片，别的东西都没有。


那个结构体只有一个字段，所以连构造函数都只做了一次赋值。


两份清单指向的都是同一类「用于 time.Parse 的布局字符串」，只是来源不同。


还有一件事：这几处都没有加锁，因为读切片本身不需要锁。


此外那个接口还要求实现「把自己那套格式讲出来」的解析方法，签名是固定的，要返回三个值才行。


读完这一节，再看下面一次解析怎么走。

**一个包一个名字。**
## 怎么实现的

### 为什么 `ParseDateTime` 要返回那个 `layout`

**三个返回值里第二个**——**命中的那个格式。** **本页只按签名说这一点有用；具体谁用它、本页不展开。**

### 为什么 `optional` 的构造函数不用 `cache`

**它不查注册表、不需要别的解析器。** **于是**`cache` 被忽略。 **开了个 `_`？**——**不，它就是没用那俩参数**（Go 只报未使用的局部变量、不报未使用的参数）。

### 为什么 `flexible` 的构造函数要判 `ok`

**因为 Go 的类型断言有两种形式**——**带 `ok` 的不 panic。** **于是**「没这个键」或「类型不对」都会落到 `!ok`、返回一个明确的错。

### 本页不展开的

**`analysis.ErrInvalidDateTime` 的具体值**、**谁调 `ParseDateTime`**（谁在用这些解析器）——**本页都没读。**


**两个文件加起来不到一百行**——**都很小。**

**那个 `optional` 的 `layouts` 可以直接被 `flexible.New` 收走**——**于是**两处是同一套类型。**

**那个「逐个试」的循环很短**——**于是**读起来就是「遍历、解析、成功即返」。**

**那个 `config` 的键名是 `"layouts"`**——**于是**配置里要写这个名字。**

**那个 `optional` 文件里看不到任何「循环」**——**于是**它是一个纯预设。**

**那个 `optional` 的名字里带 Optional**——**于是**它是「可选的」那一档。

**那个 `optional` 里的 `layouts` 就六个元素**——**于是**最多试六次。
## 一次操作里数据怎么变

**一个带纳秒的 RFC 3339 串**：`optional` 的解析器（即 `flexible.New(layouts)`）→ 第一条 `RFC3339Nano` 就 `time.Parse` 成功 → 返回 `(时刻, time.RFC3339Nano, nil)`。

**一个只有日期的串「2024-01-02」**：前五条都失败、第六条 `rfc3339NoTime` 成功 → 返回 `(那天零时, "2006-01-02", nil)`。

**一个不是日期的串「abc」**：六条全失败 → `(time.Time{}, "", analysis.ErrInvalidDateTime)`。

**构造 `flexible`**：`config` 里没有 `layouts` → `ok` 为假 → `nil, "must specify layouts"`。**有一个非字符串元素**——它被跳过。 **全是非字符串** → `New(空)` → `ParseDateTime` 永远失败。


**再看一个「两条都能解析」**：**先匹配的那条赢。** **于是**顺序决定了哪个格式被用在返回里。

**一个细节**：`optional` 那个 `layouts` 的第四个（`rfc3339Offset`）带空格分隔的日期与时间——**本页只按那个格式串说。**

**再看一个「`flexible.New` 传空 layouts」**：**`ParseDateTime` 立即落到错误**。**

**一个细节是那个 `string` 元素往 `layoutStrs` 里 append**——**于是**遇错跳过别的元素。**

**再看一个「配置里有 `layouts` 但类型不对」**：**比如一个字符串而不是数组**——**于是** `!ok` 也返回那个错。

**一个细节是那个 `config` 是 `map[string]interface{}`**——**于是**要断言。**

**再看一个「`flexible` 的 `Name` 与 `optional` 的 `Name`」**：**两个字符串不同**——**于是**注册时不撞。

**一个细节是那个 `optional` 文件里没有 `init()`**——**于是** `dateTimeOptional` 这个名怎么被注册，本页不展开。**

**再看一个「那个 `time.Parse` 失败时会给什么」**：**返回错误**——**于是否循环继续。** **本页只按它返回错误说。**

**一个细节是「那个 `layout` 串」**——**它就是传进去的那个字面量**——**于是**返回的也是它。**

**再看一个「两个打包的格式都能合理解析」**：**先命中的。** **于是**返回用的可能是前者。

**一个细节是「只有日期的串」**：**前五个都失败、最后一个才成。** **于是**它给了「那天零点」。

**再看一个「构造成功以后 `layouts` 还是原来那个」**：**它只保存了切片头**——**于是**切片底层数组若被改、解析器也受。**


下面看一次解析调用里，那个格式切片是怎么被用到的。


每次调用都是从头试起，不会记住上次命中哪个。


有的输入第一条就成，有的要试到最后一条。

**一个细节是 `New(layouts)` 没 `copy`**——**于是**它直接指着传入的数组。
## 关键取舍

- **预设一套六个格式。** 选一个名字就用；代价是「固定的、不能改」。
- **`optional` 不管配置。** 简单；代价是不能定制顺序、不能加格式。
- **`flexible` 可配 layouts。** 灵活；代价是「要配、不然报错」。
- **逐条试。** 简单；代价是「最坏 O(layouts 数)」。
- **返回命中的 layout。** 可诊断/可回显；代价是「多返回值」。
- **都失败给 `analysis.ErrInvalidDateTime`。** 统一的「无效日期」；代价是「看不出试了哪些」。
- **`flexible` 构造里跳过非字符串。** 不闹；代价是「一个配错的元素被静默忽略」。
- **`flexible` 的 `init()` 注册、失败 panic。** 注册失败立刻知道；代价是「启动就炸」。
- **`layouts` 是包级 `var`。** 可改；代价是「不是只读」。


九条取舍的共同背景是**两个小的日期解析包**。

**那个 `optional` 没有 `init`**——**于是**它不被自己注册。**

**那个 `optional` 的 `layouts` 没写 `[...]string{...}`**——**而是 `[]string{...}`**——**语法一样。**
## 边界与常见误解

- **`optional` 的解析器就是「flexible 加一套固定 layouts」。** 自己不解析。
- **顺序：先标准、后自定义。** 带纳秒的排第一。
- **都失败给 `ErrInvalidDateTime`。** 不是返回零值、就是错误。
- **`flexible` 的构造函数缺 `layouts` 就报错。** 「must specify layouts」。
- **非字符串元素被跳过、不报错。** 于是 layouts 可能变成空的。
- **两个名字不同。** `dateTimeOptional` 与 `flexiblego`。

- **两条都能解析时先匹配的赢。** 顺序重要。
- **带偏移那个用空格分隔。** 在自定义那组里。
- **空 layouts 直接落到错误。** 循环一次也不跑。
- **构造函数遇非字符串只跳过。** 别的元素也收。
- **`layouts` 不是数组也报错。** `!ok` 同一句。
- **`config` 是一个 map。** 键是字符串。
- **两个 `Name` 不同。** 不撞名。
- **`optional` 文件里没写 `init`。** 本页不展开它怎么注册。
- **`time.Parse` 失败给错误。** 循环继续。
- **返回的 `layout` 就是传进去那个字面量。** 没改造。
- **只有日期的给零点。** 用时区默认。
- **某个格式能解析就停。** 不会往后找更准的。
- **`New` 不拷贝切片。** 存的是同一底层数组。

- **同一输入多个格式都行时取第一个。** 后面更精确的不看。


- **都失败给的是同一个错误。** 不透露试过哪几条。

- **后果是共享。** 改原切片会牵连。
## 源码落点

- [`optional` 的四个自定义格式常量](/D:/opensource-repos/search/bleve/analysis/datetime/optional/optional.go#L26-L29)：`rfc3339NoTimezone`、`rfc3339NoTimezoneNoT`、`rfc3339Offset`、`rfc3339NoTime`。
- [`layouts` 的六项与顺序](/D:/opensource-repos/search/bleve/analysis/datetime/optional/optional.go#L31-L38)：`time.RFC3339Nano, time.RFC3339, rfc3339NoTimezone, rfc3339NoTimezoneNoT, rfc3339Offset, rfc3339NoTime`。
- [`optional` 的构造：不管配置、直接 `flexible.New(layouts)`](/D:/opensource-repos/search/bleve/analysis/datetime/optional/optional.go#L40-L42)：`func DateTimeParserConstructor(config map[string]interface{}, cache *registry.Cache) (analysis.DateTimeParser, error) { return flexible.New(layouts), nil }`。
- [`flexible` 的 `Name` 与 `DateTimeParser` 那个字段](/D:/opensource-repos/search/bleve/analysis/datetime/flexible/flexible.go#L25-L40)：`const Name = "flexiblego"`、`type DateTimeParser struct { layouts []string }`、`New(layouts []string) *DateTimeParser`。
- [`ParseDateTime` 的循环、成功返回 layout、都失败给 `ErrInvalidDateTime`](/D:/opensource-repos/search/bleve/analysis/datetime/flexible/flexible.go#L42-L50)：`for _, layout := range p.layouts { rv, err := time.Parse(layout, input); if err == nil { return rv, layout, nil } }`、`return time.Time{}, "", analysis.ErrInvalidDateTime`。
- [`flexible` 的构造：缺 layouts 报错、跳过非字符串](/D:/opensource-repos/search/bleve/analysis/datetime/flexible/flexible.go#L52-L66)：`config["layouts"].([]interface{})`、`if !ok { return nil, fmt.Errorf("must specify layouts") }`。
- [`init()` 注册、失败 panic](/D:/opensource-repos/search/bleve/analysis/datetime/flexible/flexible.go#L68-L73)：`registry.RegisterDateTimeParser(Name, DateTimeParserConstructor)`、`panic(err)`。

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`analysis/datetime/optional/optional.go` 与 `analysis/datetime/flexible/flexible.go`，本页所有符号的出处。
- [`time.Parse` 文档](https://pkg.go.dev/time#Parse)：本页只用它确认「按一个布局串解析、对不上就报错」这条语义。

## 与主核 / AI 的关系

这一页讲两个小包：「可选的日期解析器」只是把六个格式交给「灵活的解析器」；后者逐条 `time.Parse`、成功返回时刻与命中的格式、都失败给 `ErrInvalidDateTime`。需要记住的三条边界是——`optional` 不管配置（固定的六项），所以 `layouts` 顺序不可改；`flexible` 的构造函数缺 `layouts` 会报错、非字符串元素被静默跳过；以及都失败时返回的是错误而不是一个零值时刻。

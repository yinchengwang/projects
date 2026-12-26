---
project: bleve
feature: reverse-filter-rune-order
title: "bleve 的 reverse token filter（analysis/token/reverse/reverse.go，Name = reverse）：Filter 把每个 token.Term 换成 reverse(Term)；reverse 先把 []byte 拆成 []rune，按「基字符 + 跟随的组合记号（unicode.Mn/Me/Mc）」拼成一个字素宽度 wid，再从 output 尾部往前 copy 原字节，于是倒序不拆散带重音的字符"
page_type: feature
schema_version: 2
refs:
  - path: analysis/token/reverse/reverse.go
    symbols: [unicode, utf8, analysis, registry, Name, ReverseFilter, NewReverseFilter, Filter, analysis.TokenStream, TokenStream, reverse, ReverseFilterConstructor, config, map, interface, registry.Cache, Cache, TokenFilter, err, init, registry.RegisterTokenFilter, RuneLen, string, len, inputRunes, cursorIn, cursorOut, output, make, rune, Is, Mn, Me, Mc, copy, byte]
---

# bleve 的 reverse token filter（analysis/token/reverse/reverse.go，Name = reverse）：Filter 把每个 token.Term 换成 reverse(Term)；reverse 先把 []byte 拆成 []rune，按「基字符 + 跟随的组合记号（unicode.Mn/Me/Mc）」拼成一个字素宽度 wid，再从 output 尾部往前 copy 原字节，于是倒序不拆散带重音的字符

## 先讲个场景

**先把结论说在前面**：**它不是把字节反过来，而是把「基字符 + 组合记号」整块反过来**——**于是**「带重音的字母不会被拆成两半」。


Bleve 要能让「后缀」参与匹配时要有个把 token 倒过来写的过滤器。 **但倒序不能按字节倒**——**于是**`reverse` 按「字素」倒、把组合记号与基字符一起搬。 **这一页看 `analysis/token/reverse/reverse.go`。**


Bleve 要能让「后缀」参与匹配时要有个把 token 倒过来写的过滤器。

**但倒序不能按字节倒**——**于是**`reverse` 按「字素」倒、把组合记号与基字符一起搬。

**这一页看 `analysis/token/reverse/reverse.go`。**

**下面先说它的结构与两个函数、再逐个看几个重载怎么接到 `reverse` 调度上。**

**它在 `analysis/token/reverse` 包里**——**于是**「老式路径」。

**下面进入正文。**

**再看「为什么在 `analysis/token/` 下跳了两级」**——**于是**「`token` 目录下按名字分子目录」。

**于是**「一个过滤器一个包」

**再看「版权头是 2019 Couchbase」**——**于是**「年份较晚」。

**再看「它在 `token` 包下」**——**于是**「作用于 token」。
## 一句话职责

`analysis/token/reverse/reverse.go`（67 行）：**`const Name = "reverse"`**；**`type ReverseFilter struct{}`**，`NewReverseFilter()` 造一个；**`Filter(input analysis.TokenStream) analysis.TokenStream`** 对每个 `token` 做 **`token.Term = reverse(token.Term)`** 后返回同一个 `input`；`init()` 里 **`registry.RegisterTokenFilter(Name, ReverseFilterConstructor)`**，失败 `panic`。 私有函数 **`reverse(s []byte) []byte`**：**`inputRunes := []rune(string(s))`**、`cursorIn := 0`、`cursorOut := len(s)`、`output := make([]byte, len(s))`；每个「字素」的宽度 **`wid`** 先取 `utf8.RuneLen(inputRunes[i])`，再累加其后所有 `unicode.Mn`/`Me`/`Mc` 的 `RuneLen`；然后 **`copy(output[cursorOut-wid:cursorOut], s[cursorIn:cursorIn+wid])`**，`cursorIn += wid`、`cursorOut -= wid`。

## 机制是什么

### `ReverseFilter` 与 `Filter`

```
type ReverseFilter struct{}
func NewReverseFilter() *ReverseFilter { return &ReverseFilter{} }
func (f *ReverseFilter) Filter(input analysis.TokenStream) analysis.TokenStream {
    for _, token := range input {
        token.Term = reverse(token.Term)
    }
    return input
}
```

**`Filter` 只做一件事**——**于是**「把每个 `token.Term` 换成 `reverse` 的结果」。 **`token` 是 `analysis.TokenStream` 里的指针**——**于是**「原地改」。 **不改 `Position` 等**——**于是**「只动 `Term`」。 **`NewReverseFilter` 空构造**——**于是**「无配置」。

### `reverse` 的宽度计算

```
func reverse(s []byte) []byte {
    cursorIn := 0
    inputRunes := []rune(string(s))
    cursorOut := len(s)
    output := make([]byte, len(s))
    for i := 0; i < len(inputRunes); {
        wid := utf8.RuneLen(inputRunes[i])
        i++
        for i < len(inputRunes) {
            r := inputRunes[i]
            if unicode.Is(unicode.Mn, r) || unicode.Is(unicode.Me, r) || unicode.Is(unicode.Mc, r) {
                wid += utf8.RuneLen(r)
                i++
            } else {
                break
            }
        }
        copy(output[cursorOut-wid:cursorOut], s[cursorIn:cursorIn+wid])
        cursorIn += wid
        cursorOut -= wid
    }
    return output
}
```

**`inputRunes := []rune(string(s))`**——**于是**「按 rune 看」。 **`wid` 从基字符的 `utf8.RuneLen` 起**——**于是**「至少一个 rune 宽」。 **内层循环**：**只要下一个 `r` 是 `Mn`（非间距记号）、`Me`（包围）或 `Mc`（间距组合记号），就把它的 `RuneLen` 累加进 `wid` 并 `i++`；否则 `break`**——**于是**「一类字素 = 一个基字符 + 其后的组合记号」。 **`copy`**：**从 `s[cursorIn:cursorIn+wid]` 拷到 `output[cursorOut-wid:cursorOut]`**——**于是**「按原字节、不重新编码」。 **`cursorIn` 增、`cursorOut` 减**——**于是**「双指针相向。 **`output` 长度与 `s` 相同**——**于是**「字节数不变」。

### 注册

**`ReverseFilterConstructor`**：**`(config, cache)` 都不用，返回 `NewReverseFilter(), nil`**。 **`init()`**：**`registry.RegisterTokenFilter(Name, ReverseFilterConstructor)`**，**出错 `panic(err)`**。 **于是**「导入该包就注册了名为 `reverse` 的过滤器」。

### 注释

**`// Name is the name used to register ReverseFilter in the bleve registry`**；**`// reverse(..) will generate a reversed version of the provided unicode array and return it back to its caller.`**。

<figure class="wiki-viz" data-viz="bleve-f40-reverse-filter-rune-order" data-kind="flow-chart" data-title="bleve reverse 过滤器：按字素整块倒序"></figure>

## 数据结构长什么样

**再看「为什么变量表里也列着 `wid`」**：**它的初值来自 `utf8.RuneLen`、之后只增不减。**

**于是**「它就是那一块字素的宽度」。


### 三个东西

| 名字 | 种类 | 要点 |
|---|---|---|
| `Name` | `const` | `"reverse"`，注册用的名字 |
| `ReverseFilter` | `struct{}` | 空结构体，只有 `Filter` 方法 |
| `reverse` | 函数 | `func([]byte) []byte`，字素倒序 |

**于是**「三样」。 **于是**「`reverse` 是私有的」。

### `reverse` 里的局部变量

| 变量 | 类型 | 初值 | 作用 |
|---|---|---|---|
| `cursorIn` | `int` | `0` | 读 `s` 的字节位置 |
| `inputRunes` | `[]rune` | `[]rune(string(s))` | 按 rune 遍历用 |
| `cursorOut` | `int` | `len(s)` | 写 `output` 的字节位置 |
| `output` | `[]byte` | `make([]byte, len(s))` | 结果，与 `s` 等长 |
| `wid` | `int` | `utf8.RuneLen(...)` | 当前字素的字节宽度 |

**于是**「五个变量」。 **于是**「一个输出、两个指针、一个 rune 切片、一个宽度」。

### 输入输出类型

**入参 `s []byte`**——**于是**「字节切片」。 **返回 `[]byte`**——**于是**「同型」。 **于是**「`token.Term` 是 `[]byte`」——**于是**「直接换」。


**读完这一节**：**三个东西一张表**——**于是**形状清楚。

**「`ReverseFilter` 是空结构体」**——**于是**「只靠方法」。

**「`reverse` 是私有函数」**——**于是**「外部不用它」。

**再看「那张五行变量表」**——**于是**「`cursorIn`、`inputRunes`、`cursorOut`、`output`、`wid`」。

**于是**「一表列完」。

**再看「输入输出类型」**——**于是**「都是 `[]byte`」。

**于是**「同型」。

**再看「表里那行 `ReverseFilter` 的描述」**——**于是**「空结构体、只有 `Filter`」。

**于是**「没有别的字段」。

**再看「那行 `Name`」**——**于是**「常量」。

**于是**「注册用」。

**再看「表里两表」**——**于是**「第一张列三个东西、第二张列五个变量」。

**于是**「作者读到的结构」。

**于是**「一张表就能把这几样看尽」。

**于是**「这一节完」。

**再看「`ReverseFilterConstructor` 的签名」**——**于是**「收 `config` 与 `cache` 都不用」。

**于是**「返回接口 `analysis.TokenFilter`」。

**于是**「与 `registry` 注册签一致」。

**于是**「`err` 总是 `nil`」


**再看「表里那一列『要点』」**——**于是**「`Name` 是注册名、`ReverseFilter` 是空结构体、`reverse` 是函数」。

**于是**「三种不同」。

**于是**「各自一眼可认」。

**再看「`ReverseFilter` 的方法集」**——**于是**「只有一个 `Filter`」。

**于是**「没有 `Close` 之类」。

**于是**「最简接口」。

**于是**「一个方法」。

**再看「`reverse` 函数的注释」**——**于是**「英文里说『generate a reversed version of the provided unicode array』」。

**于是**「关键词是 unicode array」。

**于是**「按 unicode、不按字节」。

**于是**「与实现一致」。

**再看「变量表里 `wid` 的初值」**——**于是**「是 `utf8.RuneLen(inputRunes[i])`」。

**于是**「不是常量」。

**于是**「每个字素算一次」。

**于是**「这正是关键」。

**再看「表里两表的行数」**——**于是**「一张 3 行、一张 5 行」。

**于是**「共 8 行」。

**于是**「表里讲完」。

**再看「这段的『变量表』里那列初值」**——**于是**「`cursorIn` 0、`cursorOut` `len(s)`」。

**于是**「一个加、一个减」。

**于是**「初始各在两端」。

**再看「表里那行 `Name` 的注释」**——**于是**「就是注册名」。

**于是**「= `reverse`」。

**于是**「写了注释」。

**再看「『一张表见底』这句」**——**于是**「这里列出的结构就是这些、没了」。

## 怎么实现的

### 为什么先 `[]rune(string(s))`

**要按 rune 走**——**于是**「`[]rune`」。 **但内层用 `utf8.RuneLen` 算字节宽**——**于是**「原 `s` 的字节还被用来 `copy`」。 **于是**「rune 只用于判断，字节用于拷贝」。

### 为什么把 Mn/Me/Mc 并进同一个字素

**这三个是组合记号**——**于是**「它们必须跟在基字符后面、不能单独倒到前面」。 **于是**「`if unicode.Is(unicode.Mn, r) || unicode.Is(unicode.Me, r) || unicode.Is(unicode.Mc, r)`」。 **于是**「累加宽度」。 **于是**「遇到其他字符就 `break`」。

### 为什么 `copy` 用原来 `s` 而不是 `output`

**从 `s[cursorIn:cursorIn+wid]` 拷到 `output`**——**于是**「原样按字节搬」。 **于是**「不重新做 `EncodeRune`」。 **于是**「省一次编码」。 **于是**「字节数自然相等」。

### 为什么 `output` 用 `make` 而不是复用 `s`

**新分配一个等长 `[]byte`**——**于是**「不改原数组」。 **于是**「返回值是新的」。 **于是**「`token.Term` 被赋成新切片」。

### 为什么 `cursorIn` 与 `cursorOut` 一增一减

**从前往后读、从后往前写**——**于是**「每个字素整块搬到相反位置」。 **于是**「第一块进尾部、最后一块进头部」。 **于是**「倒序」。

### 为什么注册失败就 `panic`

**`init()` 里的 `panic(err)`**——**于是**「重名就直接炸」。 **于是**「`RegisterTokenFilter` 出错不多见」。 **于是**「包的设计如此」。

### 本页不展开的

**`analysis.TokenStream` 的定义**、**`registry.RegisterTokenFilter`**、**`Token.KeyWord` 等字段**——**本页没读**。


**再看「`for i := 0; i < len(inputRunes); {` 这句」**——**于是**「没有在 `for` 里写 `i++`、而是循环体里自己加」。

**于是**「因为内层还要多 `i++`」。

**于是**「外层头只判断」。

**再看「`output := make([]byte, len(s))`」**——**于是**「长度与原 `s` 相同」。

**于是**「不会越界、也不会多」。

**于是**「`cursorOut` 从 `len(s)` 起」。

**再看「`cursorIn` 与 `cursorOut` 的类型」**——**于是**「`int`」。

**于是**「`len(s)` 也是 `int`」。

**于是**「下标合法」。

**再看「`break` 的位置」**——**于是**「在 `else` 里」。

**于是**「遇到非组合记号就跳出内层」。

**于是**「外层接着下一块」。

**再看「为什么 `Filter` 返回 `input` 而不返回新流」**——**于是**「原地改」。

**于是**「调用方拿回同一个」。

**再看「`inputRunes[i]` 每次都取一次」**——**于是**「内层 `r := inputRunes[i]`」。

**于是**「外层先取 `inputRunes[i]` 给 `RuneLen`」。

**于是**「先外后内」。

**再看「`if` 里那个 `i < len(inputRunes)`」**——**于是**「防止越界」。

**于是**「到末尾就停」。

**再看「为什么 `for i < len(inputRunes)` 里还要 `i++`」**——**于是**「因为它不是常规 `for` 头」。

**于是**「每次循环自己加」。

**再看「`go-porterstemmer` 不在本文件」**——**于是**「`reverse` 不依赖外部库」。

**于是**「只用标准库」。

**再看「`copy` 的返回」**——**于是**「没用它、直接忽略」。

**于是**「因为长度已经算好」。

**再看「这段的 `for` 循环写在函数里」**——**于是**「纯函数、不改全局」。

**于是**「无状态」。

**再看「`ReverseFilterConstructor` 里的变量」**——**于是**「三个参数都下划线不用」。

**于是**「直接 `return`」。

**再看「`ReverseFilter` 的接收者名 `f`」**——**于是**「方法里没用它」。

**于是**「空结构体的方法常常这样写」。
## 一次操作里数据怎么变

**再看「三个词各自在哪」**：**`reverse` 在 `Filter` 里被调用、`Filter` 由 `analysis.TokenStream` 的消费者调用。**

**于是**「分层调用」。

**于是**「本页只说这一文件」。


**输入 `s = "abc"`**：**`inputRunes` 3 个** → 第 1 个字素 `wid = 1`、`copy(output[2:3], s[0:1])` → `cursorIn=1, cursorOut=2` → 第 2 个 `copy(output[1:2], s[1:2])` → 第 3 个 `copy(output[0:1], s[2:3])` → **`output = "cba"`**。

**带组合记号的输入**：**基字符 `width 1`、后面跟一个 `Mn` 的 `RuneLen=2`** → **`wid = 3`** → **整块 `copy` 到尾部** → **该组合记号与基字符保持一起**。 **于是**「不会出现记号与基字符分开的情况」。

**遇到一个 `Mc`（间距组合）**——**同样累加**。 **于是**「三类都并」。

**`token.KeyWord` 为真**——**`Filter` 不做检查**——**于是**「照样倒」。 **（`porter` 过滤器会看 `KeyWord`，`reverse` 不看；本页只按本文件说。）**

**注册**：**`import` 该包 → `init()` 跑 → `registry.RegisterTokenFilter("reverse", ReverseFilterConstructor)`**。


**下面按四种情形各走一遍。**

**先看 `abc`** → 三次 `copy` → 得 `cba`。

**再看带组合记号的输入** → 整块搬。

**再看遇到一个 `Mc`** → 同样累加。

**最后看 `KeyWord` 为真** → 照样倒。

**再看「第 1 步里 `wid` 是多少」**——**于是**「`abc` 都是单字节 rune、`wid = 1`」。

**于是**「每次搬 1 字节」。

**于是**「拼成 `cba`」。

**再看「`inputRunes` 的长度」**——**于是**「rune 个数、不是字节数」。

**于是**「外层循环走 rune」。

**于是**「内层也走 rune」。

**于是**「`i` 是 rune 下标」。

**再看「`copy` 的切片范围」**——**于是**「源 `s[cursorIn:cursorIn+wid]`」。

**于是**「目标 `output[cursorOut-wid:cursorOut]`」。

**于是**「长度都是 `wid`」。

**于是**「复制成功」。

**再看「多个 token」**——**于是**「`for _, token := range input` 逐个倒」。

**于是**「`reverse` 每个都调一次」。

**于是**「每个分配一个 `output`」。

**再看「最后一句『注册』」**——**于是**「`import` 时 `init()` 跑」。

**于是**「`registry` 里有 `reverse` 这一项」。

**于是**「写配置就能用」。

**再看「`reverse` 的头几句」**——**于是**「先设 `cursorIn := 0`」。

**于是**「再转 runes」。

**于是**「再设 `cursorOut := len(s)`」。

**于是**「再 `make`」。

**再看「若输入只有 1 个字素」**——**于是**「一次循环后 `cursorIn == len(s)`、`cursorOut == 0`」。

**于是**「退到尾部、正好搬完」。

**于是**「输出与输入一样」。

**再看「`Filter` 里的 `for`」**——**于是**「`range` 遍历」。

**于是**「拿到 `token` 指针」。

**于是**「给它赋值」。

**于是**「返回 `input`」。

**再看「这两个 `for` 的嵌套」**——**于是**「外层定块、内层扩块」。

**于是**「内层扩完才 `copy`」。

**于是**「每块只 `copy` 一次」。

**再看「如果开头就是组合记号」**——**于是**「`wid` 取它的宽度、内层接着并」。

**于是**「它自己也算一块」。

**于是**「本页不推断这种情况是否合法」。

**再看「『问候』两个字这种直观例」**——**于是**「两个 rune、各 3 字节」。

**于是**「两次 `wid=3`、`copy` 3 字节」。

**于是**「结果就是倒着的两个汉字」。

**再看「这个直观例的结果」**——**于是**「`cursorIn` 依次 0、3；`cursorOut` 依次 6、3」。

**于是**「最后填满 `output`」。
## 关键取舍

- **倒序按字素（rune + 组合记号）而不是按字节。** 不拆散重音；代价是「要 `[]rune` 再算宽」。
- **先转 `[]rune` 再用 `utf8.RuneLen` 算宽。** 判断按 rune、拷贝按字节；代价是「两套表示」。
- **只并 `Mn`/`Me`/`Mc` 三类。** 覆盖常见组合类；代价是「其他类不并」（本页不推断原因）。
- **`copy` 拷原来的字节。** 不重编码；代价是「要先算准 `wid`」。
- **新分配 `output`。** 不改原数组；代价是「多一次分配」。
- **原地改 `token.Term`。** 不新增 token；代价是「流长度不变」。
- **不改 `Position`。** 只换词面；代价是「位置信息不随倒序调整」。
- **不看 `KeyWord`。** 所有 token 都倒；代价是「与 `porter` 行为不同」。
- **`init` 注册、失败 `panic`。** 自动注册；代价是「重名即炸」。
- **构造器不读 `config`。** 无参数；代价是「不可配置」。
- **`ReverseFilter` 空结构体。** 无状态；代价是「无可复用字段」。


**只并 `Mn`/`Me`/`Mc`**——**于是**「常见组合类」。

**代价是**「其他类不并」。

**`output` 与 `s` 等长**——**于是**「字节数守恒」。

**代价是**「要先分配」。

**用两个 `int` 指针**——**于是**「简单」。

**用 `copy` 而不是 `append`**——**于是**「目标长度固定」。

**代价是**「要先定宽」。

**构造器不返回 `err`（总是 `nil`）**——**于是**「无失败路径」。

**`import` 即注册**——**于是**「不用手写注册代码」。

**代价是**「靠 `init()` 副作用」

**一个方法一个接口**——**于是**「实现起来短」。

**`for` 头不写 `i++`**——**于是**「灵活」。

**只用标准库**——**于是**「依赖少」。

**忽略 `copy` 返回值**——**于是**「简洁」。

**`reverse` 纯函数**——**于是**「可重入」。

**参数用下划线**——**于是**「显式表明不用」。
## 边界与常见误解

- **按字素倒序、不是按字节倒序。** 字节反转会把 UTF-8 打乱。
- **组合记号类只有 `Mn`、`Me`、`Mc`。** 其他 `unicode` 类别不参与这个累加。
- **`copy` 用 `s` 的原字节。** 它不重新编码。
- **`Filter` 原地写回并返回同一个 `input`。** 它不新造一个 TokenStream。
- **`Filter` 不看 `KeyWord`。** 这一点与 `porter` 过滤器不同。
- **注册名是 `"reverse"`。** 取自 `const Name` 这个常量。

- **三个东西：`Name`、`ReverseFilter`、`reverse`。** 其中后者是私有的。
- **空结构体、无配置。** 构造器根本不读 `config` 与 `cache`。
- **按字素倒而不是按字节倒。** 这就是这个过滤器里最关键、最需要注意、也最容易被人误解的一条取舍所在。
- **五个局部变量：`cursorIn`、`inputRunes`、`cursorOut`、`output`、`wid`。** 表里列了。
- **输入输出都是 `[]byte`。** 同型。
- **`ReverseFilter` 没有别的字段。** 它就是一个空结构体。
- **`i` 是 rune 下标、不是字节下标。** `inputRunes` 按 rune。
- **两张表：三个东西 + 五个变量。** 结构一眼见底。
- **`copy` 源与目标长度都是 `wid`。** 不越界。
- **`err` 总是 `nil`。** 构造器不报错。
- **每个 token 一次 `reverse` 调用。** 各分配各的 `output`。
- **三种不同：常量、空结构体、私有函数。** 表里列着。
- **`import` 后 `init()` 把 `reverse` 注册进 `registry`。** 无需显式调用。
- **`ReverseFilter` 只有一个方法 `Filter`。** 最简接口。
- **`reverse` 先设指针、再转 runes、再 `make`。** 这是源码顺序。
- **注释里说 `unicode array`。** 按 unicode、不按字节。
- **单字素输入输出一样。** 一次搬完。
- **表 3 行 + 5 行。** 合起来一共 8 行。
- **内层扩完才 `copy`。** 每块只 `copy` 一次。
- **初始 `cursorIn=0`、`cursorOut=len(s)`。** 两端起。
- **开头是组合记号时它单独算一块。** 本页不推断是否合法。
## 源码落点

- [`Name` 与 `ReverseFilter`](/D:/opensource-repos/search/bleve/analysis/token/reverse/reverse.go#L25-L36)：`const Name = "reverse"`、`token.Term = reverse(token.Term)`。
- [`reverse` 的宽度循环与 `copy`](/D:/opensource-repos/search/bleve/analysis/token/reverse/reverse.go#L56-L88)：`inputRunes := []rune(string(s))`、`unicode.Is(unicode.Mn, r) || unicode.Is(unicode.Me, r) || unicode.Is(unicode.Mc, r)`、`copy(output[cursorOut-wid:cursorOut], s[cursorIn:cursorIn+wid])`。
- [`ReverseFilterConstructor` 与 `init` 注册](/D:/opensource-repos/search/bleve/analysis/token/reverse/reverse.go#L38-L50)：`registry.RegisterTokenFilter(Name, ReverseFilterConstructor)`。

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`analysis/token/reverse/reverse.go`，本页所有符号的出处。
- [Go `unicode` 包：Mn / Me / Mc 类别](https://pkg.go.dev/unicode)：本页只用它说明组合记号三类的含义。

## 与主核 / AI 的关系

这一页是 Bleve 的 `reverse` token filter：把每个 `token.Term` 按字素倒序（基字符 + `Mn`/`Me`/`Mc` 组合记号一起搬），先转 `[]rune` 判断、再用 `utf8.RuneLen` 累加宽度、从原字节 `copy` 到新切片尾部；不按字节倒、不看 `KeyWord`、不改 `Position`。需要记住三条边界——只并三类组合记号、`copy` 用的是原 `s` 的字节、`Filter` 原地写回。

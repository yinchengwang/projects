---
project: bleve
feature: regexp-char-filter
title: "regexp 字符过滤器：CharFilter 两个字段（r *regexp.Regexp 与 replacement []byte），Filter 就是 s.r.ReplaceAll(input, s.replacement)；New 收已编译的正则与替换字节；CharFilterConstructor 从 config 读 regexp（缺则报错、编译失败报错）与 replace（缺省一个空格）；init 用 registry.RegisterCharFilter 注册名字 regexp"
page_type: feature
schema_version: 2
refs:
  - path: analysis/char/regexp/regexp.go
    symbols: [Name, CharFilter, regexp, replacement, New, Filter, ReplaceAll, input, CharFilterConstructor, config, registry, Cache, analysis, fmt, Errorf, Compile, replace, RegisterCharFilter, init, panic]
---

# regexp 字符过滤器：CharFilter 两个字段（r *regexp.Regexp 与 replacement []byte），Filter 就是 s.r.ReplaceAll(input, s.replacement)；New 收已编译的正则与替换字节；CharFilterConstructor 从 config 读 regexp（缺则报错、编译失败报错）与 replace（缺省一个空格）；init 用 registry.RegisterCharFilter 注册名字 regexp

## 先讲个场景

Bleve 的**字符过滤器**在分词之前对原始字节做替换（比如把某些字符换成别的）。 **「正则过滤器」就是其中一种**：**用户给一个正则、再给一个替换串**——**命中的片段全部换成那个串。** **这个包叫 `regexp`，注册名也是 `regexp`。**


Bleve 的字符过滤器在分词之前对原始字节做替换（比如把某些字符换成别的）。

**「正则过滤器」就是其中一种**：**用户给一个正则、再给一个替换串**——**命中的片段全部换成那个串。**

**这个包叫 `regexp`，注册名也是 `regexp`。**

**下面看它怎么存这两个东西、怎么被造出来。**

**它在 Bleve 的 `analysis/char` 目录下**——**于是**它和别的字符过滤器（如 html）是一类。

**于是**配置里写 `regexp` 这个名字，就会用到它。

**它只有五十六行**——**于是**读起来很快。

**下面直接进正文，看看它怎么用它。**

**它的用途是「预处理」**——**于是**在分词之前把不想要的字符换掉或删掉。
## 一句话职责

`analysis/char/regexp/regexp.go` 里：**`Name = "regexp"`**；**`CharFilter`** 两个字段 `r *regexp.Regexp` 与 `replacement []byte`；**`New(r, replacement)`** 只是把两样放进结构体；**`Filter(input []byte) []byte`** 就是一句 `s.r.ReplaceAll(input, s.replacement)`；**`CharFilterConstructor(config, cache)`** 从配置里读 `regexp`（必须是字符串、且要 `regexp.Compile` 成功）与 `replace`（缺省 `" "` 一个空格）；**`init()`** 把它注册为 `regexp` 这个名字。

## 机制是什么

### 两个字段与一句 `ReplaceAll`

```
type CharFilter struct {
	r           *regexp.Regexp
	replacement []byte
}

func (s *CharFilter) Filter(input []byte) []byte {
	return s.r.ReplaceAll(input, s.replacement)
}
```

**`r` 是已编译的 `*regexp.Regexp`、`replacement` 是 `[]byte`**——**于是**结构体只存这两样。 **`Filter` 一句话**：**`ReplaceAll` 把 `input` 里所有匹配换成 `replacement`**——**于是**「全部命中都换」。 **「没有命中」**——**于是** `ReplaceAll` 原样返回（按标准库语义）。 **「输入是 `[]byte`、输出也是 `[]byte`」**——**于是**字符过滤器在字节层面工作。

### `New` 只是包装

```
func New(r *regexp.Regexp, replacement []byte) *CharFilter {
	return &CharFilter{r: r, replacement: replacement}
}
```

**它收「已编译好的正则」**——**于是**编译不在这里做。 **于是**调用方要自己先 `regexp.Compile`。

### 构造器：读配置、编译、给默认替换

```
func CharFilterConstructor(config map[string]interface{}, cache *registry.Cache) (analysis.CharFilter, error) {
	regexpStr, ok := config["regexp"].(string)
	if !ok {
		return nil, fmt.Errorf("must specify regexp")
	}
	r, err := regexp.Compile(regexpStr)
	if err != nil {
		return nil, fmt.Errorf("unable to build regexp char filter: %v", err)
	}
	replaceBytes := []byte(" ")
	replaceStr, ok := config["replace"].(string)
	if ok {
		replaceBytes = []byte(replaceStr)
	}
	return New(r, replaceBytes), nil
}
```

**四步**：

1. **`config["regexp"].(string)`**——**类型断言**；**不是字符串就报错 `must specify regexp`**（**于是**缺 `regexp` 也被这里抓到）。
2. **`regexp.Compile(regexpStr)`**——**编译失败就报错 `unable to build regexp char filter: %v`**（**于是**把原因带上）。
3. **`replaceBytes := []byte(" ")`**——**默认替换是一个空格**。
4. **`config["replace"].(string)`**——**若给了字符串就改成它**（**于是**可以是空串——删掉命中片段）。

**于是**「不给 `replace` 就用空格」。 **「`cache` 参数」**——**签名里有、函数里没用到**（本页只说这一点，不推断为何）。

### `init` 注册

```
func init() {
	err := registry.RegisterCharFilter(Name, CharFilterConstructor)
	if err != nil {
		panic(err)
	}
}
```

**把 `CharFilterConstructor` 以名字 `regexp` 注册进 `registry`**——**于是**配置里写 `"type": "regexp"` 就能被找到。 **注册失败就 `panic`**——**于是**「注册不上就起不来」。

<figure class="wiki-viz" data-viz="bleve-f38-regexp-char-filter" data-kind="flow-chart" data-title="regexp 字符过滤器：一个编译好的正则替换一切命中"></figure>

<figure class="wiki-viz" data-viz="bleve-f38-regexp-constructor-path" data-kind="matrix-grid" data-title="regexp 过滤器的两条路径：配置怎么变成过滤器、过滤器怎么用"></figure>

## 数据结构长什么样

### `CharFilter`

**两个字段**：`r *regexp.Regexp`、`replacement []byte`。 **都是小写（未导出）**——**于是**包外只能经 `New` 造。

### 那个 `Name` 常量

**`const Name = "regexp"`**——**于是**注册名与包名一致。 **于是**「名字 regexp」是它的对外标识。

### 配置映射

**`map[string]interface{}`**——**于是**两个键：`regexp` 与 `replace`，值都期望是 `string`。 **于是**「用类型断言读出来」。

### 依赖

**`fmt`、`regexp`（标准库）、`analysis`、`registry`**——**于是**它只依赖标准库与 Bleve 自己的两个包。 **「`analysis.CharFilter`」是接口**——**于是**构造器返回接口类型。


**这个结构体只有两个字段**——**于是**它的形状一眼就能看完。

**「`r` 是 `*regexp.Regexp`」——是标准库里那个指针类型**；**「`replacement` 是 `[]byte`」——是字节切片**。

**「两个字段都未导出」**——**于是**包外只能经 `New` 构造。

**它没有别的方法**——**于是**除了 `Filter` 这一个方法之外没有别的行为。

**它也没有接口声明**——**于是**「实现 `analysis.CharFilter`」是由方法签名对上接口。

**于是** `Filter([]byte) []byte` 这个签名就是它符合接口的全部。

**`regexp` 字段名与包名重名**——**于是**包内写 `regexp.Regexp` 时要注意。

**「`replacement` 是一个 `[]byte`」**——**于是**可以直接来自 `[]byte(某个字符串)`。

**于是**「替换」用的是字节切片、不是字符串。

**再看那两条 `import` 之外的依赖**：**`analysis` 与 `registry`**——**于是**一个给接口、一个给注册。

**于是**这个文件只有四件「数据」：`Name`、两个字段、以及映射里的两个键。

**还有一个 `cache *registry.Cache` 是构造器的参数**——**于是**它出现在签名里。

**`CharFilter` 是一个普通结构体**——**于是**它没有任何嵌入字段。

**「`r *regexp.Regexp`」是一个指针**——**于是**它指向编译结果。

**于是**「编译结果」是共享的、结构体只存引用。

**而 `replacement` 是一个切片头**——**于是**它也只是一段引用加长度。

**读完两字段**：**正则（编译结果）与替换字节**——**于是**这个结构只有这些。

**再把 `Name` 与配置的两个键算进去**——**于是**「名字、两个字段、两个配置键」。

**这就是 `regexp` 这个字符过滤器的全部数据。**

**再看那个常量**：**`Name = "regexp"` 是一个 `const`**——**于是**它在编译期就是常量。

**于是**注册时直接用它、不用变量。

**而两个字段都是小写开头**——**于是**它们在包外不可见。

**于是**「这个结构只有两个内部字段」就是从外部能看到的全部了。

**这个结构体与 `CharFilterConstructor` 的返回类型一致**——**于是**构造器返回的就是它（作为接口）。

**于是**这个结构体与那个接口就是一配——写起来很短。

**下面直接进正文，看看它怎么用它。**
## 怎么实现的

### 为什么 `New` 不编译

**结构体里存的是 `*regexp.Regexp`**——**于是** `New` 的签名要求调用方先编译好。 **于是**「正则只会编译一次」。 **于是**对一个输入反复 `Filter` 时不用重新编译。

### 为什么 `Filter` 只有一句

**把「匹配规则」与「替换方式」都交给标准库的 `ReplaceAll`**——**于是**这个包只负责把配置变成一对「正则 + 替换字节」。 **于是**「过滤器」本身没有额外状态。

### 为什么默认替换是空格

**不写 `replace` 时**——**于是**命中片段被换成一个空格（而不是被删掉）。 **于是**「默认」是一个「断开」的操作。 **要删掉就显式给 `""`**——**于是**「空串替换」是删除。

### 为什么缺 `regexp` 与编译失败要分别报错

**两件事不同**：**一个是「没给」、一个是「给了但写错」**——**于是**消息不同。 **于是**配置错误时能看出是哪一种。

### 为什么用 `init` 注册

**Bleve 的注册表在包被导入时自动收**——**于是**不用手动调注册。 **于是**`import _ "…/analysis/char/regexp"` 就生效。

### 本页不展开的

**`registry.RegisterCharFilter` 的实现**、**`analysis.CharFilter` 接口的定义**、**`cache` 参数为什么没用到**——**本页都没读。**


**先看那个构造器的 `cache` 参数**——**签名里有、函数体里没用到**；**本页只说这一点、不推断为何如此。**

**再看两条 `fmt.Errorf`**——**一个是「缺 `regexp`」、一个是「编译失败」**——**于是**消息不同。

**最后看那个 `init`**——**它调 `registry.RegisterCharFilter`**；**于是**名字 `regexp` 在包被导入时就注册好了。

**再看那个 `Name`**：**它是 `const Name = "regexp"`**——**于是**一个字符串常量。

**而 `init` 里注册时用的就是它**——**于是**名字只有一处定义。

**于是**「改名只改一处」。

**再看那个 `New` 的返回类型 `*CharFilter`**——**于是**返回的是指针。

**于是** `Filter` 的接收者 `s` 也是指针。

**于是**「一个过滤器对象」被反复调用。

**还有一点**：**`CharFilterConstructor` 的第一个返回值是 `analysis.CharFilter`**——**于是**它返回接口而不是具体类型。

**于是**调用方看不到 `r` 与 `replacement`。

**这个文件里还有一条 `fmt.Errorf` 带 `%v` 格式化错误**——**于是**编译错误原因被带出来。

**于是**「为什么编译失败」能看到。

**还有**：**`New` 的 `replacement` 参数直接存进结构体**——**于是**没有复制。

**于是**调用方之后改那个切片会影响过滤器。
## 一次操作里数据怎么变

**从配置构造**：**`config{"regexp":"\\d+","replace":"#"}`** → **读 `regexp` 得 `\d+`** → `Compile` 成功 → **`replace` 给的是 `#`** → 返回 `&CharFilter{r, []byte("#")}`。

**没给 `replace`**：**→ 默认 `[]byte(" ")`** → 于是命中被换成空格。

**给的 `replace` 是空串**：**`[]byte("")`** → 于是命中被删。

**给了 `regexp` 但不是字符串（如数字）**：**类型断言失败** → **报错 `must specify regexp`**。 **没给 `regexp`** → 同样断言失败 → 同一错误。

**给的 `regexp` 编译不过**：**`regexp.Compile` 返回错误** → **报错 `unable to build regexp char filter: …`**。

**`Filter(input)`**：**`s.r.ReplaceAll(input, s.replacement)`** → 返回替换后的新 `[]byte`。 **无命中原样**。


**下面把「从配置造」与「过滤」两步各走一遍。**

**先看配置只有 `regexp` 一项时**：**读它得字符串、编译成功、`replace` 没有 → 用默认的空格** → 返回一个 `CharFilter`。

**再看配置有 `replace` 时**：**用给的字符串** → 于是命中换成它。

**最后看 `Filter(input)`**：**传入的 `input` 是原始字节**——**`ReplaceAll` 后返回新切片**。

**于是**「一次过滤」=「一句 `ReplaceAll`」。

**再看 `ReplaceAll` 的一个含义**：**它把所有「不重叠的匹配」都换掉**——**于是**不是只换第一个。

**于是**如果正则能匹配多处，它们都会被替换。

**而 `s.r` 是编译好的**——**于是**每次过滤不用重新编译。

**再看几个具体输入**：**正则 `\d+`、替换 `#`、输入 `a12b345`**——**于是**结果 `a#b#`。

**正则 `\s+`、无 `replace`**——**于是**替换成空格 → 连续空白压成一个空格。

**正则 `.`、`replace` 为空串**——**于是**删掉所有字符。

**于是**配置里那两样决定结果。

**再看 `Filter` 的返回**：**它是「新切片」**——**于是**可能与原 `input` 共享底层数组（本页不展开 Go 的切片实现）。

**于是**「不修改入参」是「不改写已有字节」。

**再看 `New` 的返回**：**一个指针**——**于是**每次 `New` 得到新对象。

**再看「从哪里拿 `CharFilterConstructor`」**：**它被 `init` 注册**——**于是**配置里写名字就能调到它。

**于是**「配置 → 编译 → 一个 `analysis.CharFilter`」。

**而过滤本身**——**就是 `ReplaceAll` 一句**。

**再看那一步的返回**：**成功时 `New(r, replaceBytes)` 与 `nil`**——**于是**构造器返回「过滤器 + 无错」。

**失败时**：**`nil` 与一个 `error`**——**于是**那种情况没有过滤器。

**再看一个「`regexp` 值为空串」的情况**：**空正则可以编译**（本页按 Go 的 `Compile` 语义）——**于是**它会匹配每个位置。

**于是**替换会把每个位置都换成替换串。** **不过本页不展开空正则的行为。**
## 关键取舍

- **`New` 收已编译的正则。** 编译一次；代价是「调用方要自己编译」。
- **`Filter` 一句话。** 简洁；代价是「行为全依赖标准库语义」。
- **默认替换一个空格。** 断开命中；代价是「想删要显式给空串」。
- **`replace` 可选。** 少写配置；代价是「默认不是删除」。
- **缺 `regexp` 与编译失败分别报错。** 消息清楚；代价是「两条消息」。
- **`cache` 参数没用。** 签名统一；代价是「看着像需要它」。
- **`init` 里注册、失败 `panic`。** 自动生效；代价是「注册失败直接崩」。
- **名字常量与包名一致。** 好记；代价是「名字与包名耦合」。
- **字段未导出。** 封装；代价是「包外不能直接改」。


**把「编译」放在构造器里、放到 `New` 之外**——**于是** `New` 简单、构造器负责检查。

**代价是** `New` 的调用方要自己保证正则已编译。

**加一个字符过滤器再加一个 `init` 注册**——**于是**新增一个名字。

**代价是**每个包都要写 `init`。

**把配置里的字符串转成 `[]byte` 一次**——**于是**过滤时不用再转。

**代价是**每次构造都分配。

**构造器不做缓存**——**于是**每次配置解析都重新编译。

**没有做「惰性编译」**——**于是**构造时就编译、构造失败就报错。

**默认值是空格而不是省略**——**于是**未配置 `replace` 时命中被空格隔开。
## 边界与常见误解

- **`New` 不做编译。** 要求传已编译的 `*regexp.Regexp`。
- **默认替换是空格。** 不是空串。
- **`replace` 给空串才是删除。** 于是命中片段消失。
- **缺 `regexp` 报 `must specify regexp`。** 类型断言失败也报这条。
- **`Filter` 返回新切片。** 不修改 `input`（按 `ReplaceAll` 语义）。

- **两个字段都未导出。** 包外不能直接改。
- **只有 `regexp` 一项也能造。** `replace` 有默认值。
- **过滤不修改 `input`。** 返回新切片。
- **`ReplaceAll` 换了所有不重叠匹配。** 不是只换第一个。
- **它只有 `Filter` 一个方法。** 没有别的行为。
- **实现接口靠签名对上。** 没有显式断言。
- **`\d+` 换 `#` 得 `a#b#`。** 两段数字各换一次。
- **`.` 换空串是删光。** 每个字符都被命中。
- **`\s+` 默认压成空格。** 用默认替换。
- **返回的切片可能是新底层数组。** 本页不展开实现。
- **`New` 每次返回新对象。** 是新建出来的那个指针值。
- **`CharFilter` 没有嵌入字段。** 就是两个字段。
- **`constructor` 由 `init` 注册。** 配置里写名字就能调到它。
- **成功返回过滤器与 nil 错误。** 失败返回 nil 与错误。
- **失败时拿不到过滤器。** 返回的接口是 nil。
- **`Name` 是一个编译期常量。** 它是 const 而不是 var 变量。
- **两个字段都不导出。** 都是小写字母开头。
- **空正则可以编译。** 本页只按 Go 的语义说。
## 源码落点

- [`Name` 与 `CharFilter` 两字段](/D:/opensource-repos/search/bleve/analysis/char/regexp/regexp.go#L24-L31)：`const Name = "regexp"`、`type CharFilter struct { r *regexp.Regexp; replacement []byte }`。
- [`New`](/D:/opensource-repos/search/bleve/analysis/char/regexp/regexp.go#L33-L38)：`func New(r *regexp.Regexp, replacement []byte) *CharFilter { return &CharFilter{r: r, replacement: replacement} }`。
- [`Filter` 的一句 `ReplaceAll`](/D:/opensource-repos/search/bleve/analysis/char/regexp/regexp.go#L40-L42)：`return s.r.ReplaceAll(input, s.replacement)`。
- [构造器的两步检查](/D:/opensource-repos/search/bleve/analysis/char/regexp/regexp.go#L44-L54)：`regexpStr, ok := config["regexp"].(string)`、`regexp.Compile(regexpStr)`。
- [`replace` 的默认值与覆盖](/D:/opensource-repos/search/bleve/analysis/char/regexp/regexp.go#L55-L60)：`replaceBytes := []byte(" ")`、`replaceStr, ok := config["replace"].(string)`。
- [`init` 注册](/D:/opensource-repos/search/bleve/analysis/char/regexp/regexp.go#L62-L67)：`registry.RegisterCharFilter(Name, CharFilterConstructor)`。

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`analysis/char/regexp/regexp.go`，本页所有符号的出处。
- [Go `regexp` 包文档：`Regexp.ReplaceAll`](https://pkg.go.dev/regexp#Regexp.ReplaceAll)：本页只用它确认「替换所有匹配、返回新切片」这一语义。

## 与主核 / AI 的关系

这一页是 Bleve 的 regexp 字符过滤器：`CharFilter` 存「编译好的正则 + 替换字节」，`Filter` 一句 `ReplaceAll` 把所有命中换成替换；构造器从配置读 `regexp`（缺则报错、编译失败报错）与 `replace`（缺省一个空格），`init` 把构造器注册为名字 `regexp`。需要记住三条边界——`New` 不编译、默认替换是空格而不是空串、以及缺 `regexp` 与编译失败是两条不同消息。

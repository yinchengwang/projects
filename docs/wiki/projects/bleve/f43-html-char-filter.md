---
project: bleve
feature: html-char-filter
title: "Bleve 的 analysis/char/html 字符过滤器：const Name = html；htmlCharFilterRegexp = regexp.MustCompile 匹配 <…> 标签（</?[!\\w]+ 属性组+ /?>）；CharFilter{r *regexp.Regexp, replacement []byte}，New() 的 replacement 是 []byte（一个空格）；Filter 用 r.ReplaceAllFunc、闭包返回 bytes.Repeat(s.replacement, len(in))；CharFilterConstructor 忽略 config 与 cache 直接 New；init() 里 registry.RegisterCharFilter(Name, …)，出错 panic"
page_type: feature
schema_version: 2
refs:
  - path: analysis/char/html/html.go
    symbols: [bytes, regexp, bleve, analysis, registry, const, Name, html, var, htmlCharFilterRegexp, MustCompile, type, CharFilter, Regexp, replacement, byte, func, New, Filter, input, ReplaceAllFunc, bytes, Repeat, CharFilterConstructor, config, map, string, interface, registry, Cache, analysis, CharFilter, error, init, RegisterCharFilter, panic]
---

# Bleve 的 analysis/char/html 字符过滤器：const Name = html；htmlCharFilterRegexp = regexp.MustCompile 匹配 <…> 标签（</?[!\\w]+ 属性组+ /?>）；CharFilter{r *regexp.Regexp, replacement []byte}，New() 的 replacement 是 []byte（一个空格）；Filter 用 r.ReplaceAllFunc、闭包返回 bytes.Repeat(s.replacement, len(in))；CharFilterConstructor 忽略 config 与 cache 直接 New；init() 里 registry.RegisterCharFilter(Name, …)，出错 panic

## 先讲个场景

把一段带 HTML 标签的文本送进 Bleve 的 `html` 字符过滤器：`<a href="x">hello</a>`。 **它会把所有标签（连同属性）换成「等长的空格」**——**于是**「剩下的文字还在原来的位置」。 **这一页看 `analysis/char/html/html.go`（57 行）怎么做到：注册名、那条正则、替换函数、构造器**。


把一段带 HTML 标签的文本送进 Bleve 的 `html` 字符过滤器：`<a href="x">hello</a>`。

**它会把所有标签（连同属性）换成「等长的空格」**——**于是**「剩下的文字还在原来的位置」。

**这一页看 `analysis/char/html/html.go`（57 行）怎么做到：注册名、那条正则、替换函数、构造器**。

**下面先说表。**

**它在 `analysis/char/html/` 下**——**于是**「与 `regexp`、`zerowidthnonjoiner` 同属 `char` 目录」。

**下面进入正文。**

**再看「版权头写 Couchbase」**——**于是**「2014 年」。


**再看「`import` 里一个别名 `regexpCharFilter`」**——**于是**「那是 `zerowidthnonjoiner` 里的写法、不是本文件」。


**再看「这个包里有没有测试文件」**——**于是**「本页没读到 `_test.go`」。


**再看「这个文件有没有 `package` 注释」**——**于是**「没写包注释」。


**再看「`html.go` 里有没有第二个类型」**——**于是**「只有一个 `CharFilter`」。


**再看「`html.go` 的 `registry.RegisterCharFilter` 在 `init` 里」**——**于是**「包加载即注册」。


**再看「`html.go` 里没有 `var _ analysis.CharFilter = …` 这种断言」**——**于是**「编译器在注册处检查」。


**再看「这个文件的 `package` 是 `html`」**——**于是**「与 `net/html` 不同名、靠导入路径区分」。


**再看「这条正则里 `(?:…)` 非捕获组」**——**于是**「括号不产生分组结果」。

## 一句话职责

- **`const Name = "html"`**
- **`var htmlCharFilterRegexp = regexp.MustCompile(...)`**：模式 `</?[!\w]+((\s+\w+(\s*=\s*(?:".*?"|'.*?'|[^'">\s]+))?)+\s*|\s*)/?>`——**起头 `</?`、标签名 `[!\w]+`、属性组重复、可选 `/?>`**。
- **`type CharFilter struct { r *regexp.Regexp; replacement []byte }`**
- **`func New() *CharFilter`**：`r: htmlCharFilterRegexp`、`replacement: []byte(" ")`。
- **`func (s *CharFilter) Filter(input []byte) []byte`**：`s.r.ReplaceAllFunc(input, func(in []byte) []byte { return bytes.Repeat(s.replacement, len(in)) })`。
- **`func CharFilterConstructor(config map[string]interface{}, cache *registry.Cache) (analysis.CharFilter, error)`**：`return New(), nil`（**不看 `config`、不看 `cache`**）。
- **`func init()`**：`registry.RegisterCharFilter(Name, CharFilterConstructor)`，出错 `panic(err)`。

## 机制是什么

### 那条正则

```
var htmlCharFilterRegexp = regexp.MustCompile(`</?[!\w]+((\s+\w+(\s*=\s*(?:".*?"|'.*?'|[^'">\s]+))?)+\s*|\s*)/?>`)
```

**`</?`**——**于是**「开始标签与结束标签都匹配」。 **`[!\w]+`**——**于是**「标签名以 `!` 或单词字符组成」。 **属性部分 `((\s+\w+(\s*=\s*(?:".*?"|'.*?'|[^'">\s]+))?)+\s*|\s*)`**——**于是**「可以有多个空白分隔的属性；值可以是双引号、单引号、或无引号」。 **尾部 `/?>`**——**于是**「自闭合 `/>` 也行」。 **`regexp.MustCompile`**——**于是**「模式写错就在包初始化时 panic」。

### `Filter`

```
func (s *CharFilter) Filter(input []byte) []byte {
	return s.r.ReplaceAllFunc(input, func(in []byte) []byte {
		return bytes.Repeat(s.replacement, len(in))
	})
}
```

**`ReplaceAllFunc` 对每个匹配调闭包**——**于是**「拿到 `in`（匹配到的标签字节）」。 **返回 `bytes.Repeat(s.replacement, len(in))`**——**于是**「一个空格重复 `len(in)` 次」。 **`len(in)` 是匹配到的原字节数**——**于是**「替换后总长度不变」。 **`s.replacement` 是 `[]byte(" ")`**——**于是**「重复的是一个空格」。 **于是**「原本 `<b>` 的那几个字节就变成空格」。 **于是**「不是删除、不是只换一个空格」。

### `New`、构造器与注册

**`New()` 每次新建 `&CharFilter{r: htmlCharFilterRegexp, replacement: []byte(" ")}`**——**于是**「`replacement` 每次新分配一字节切片」。 **`CharFilterConstructor` 直接 `return New(), nil`**——**于是**「没有可配参数」。 **`init()` 里 `registry.RegisterCharFilter(Name, CharFilterConstructor)`**——**于是**「名字 `"html"` 可被分析器按名取用」。 **注册失败 `panic(err)`**。

<figure class="wiki-viz" data-viz="bleve-f43-html-char-filter" data-kind="flow-chart" data-title="Bleve 的 char/html 字符过滤器：把 HTML 标签换成等长空格"></figure>

## 数据结构长什么样

### 三个东西

| 名字 | 形态 | 说明 |
|---|---|---|
| `Name` | `const string` | `"html"` |
| `htmlCharFilterRegexp` | `*regexp.Regexp` | 匹配 HTML 标签 |
| `CharFilter` | 结构体 | `r`、`replacement` |

**于是**「一个常量、一个变量、一个结构体」。 **于是**「`replacement` 是 `[]byte`」。

### 函数一览

| 函数 | 可见性 | 作用 |
|---|---|---|
| `New()` | `func` | 返回 `*CharFilter` |
| `Filter(input)` | 方法 | 正则替换 |
| `CharFilterConstructor(config, cache)` | `func` | 注册用构造器 |
| `init()` | 包初始化 | 注册 `Name` |

**于是**「`CharFilter` 是注册所需的接口实现」。 **于是**「`Filter` 收 `[]byte` 返 `[]byte`」。

### 正则的组成

| 片段 | 含义 |
|---|---|
| `</?` | 可选斜杠 |
| `[!\w]+` | 标签名 |
| `((\s+\w+(\s*=\s*(?:".*?"|'.*?'|[^'">\s]+))?)+\s*\|\s*)` | 属性组 |
| `/?>` | 可选自闭合斜杠加 `>` |

**于是**「四种片段」。 **于是**「属性值三种写法」。 **于是**「本页只拆结构、不讲回溯性能」。


**读完这一节**：**一张常量/类型表、一张函数表、一张正则片段表**——**于是**形状清楚。

**「一个常量、一个变量、一个结构体」**——**于是**「`Name`、`htmlCharFilterRegexp`、`CharFilter`」。

**「四种片段」**——**于是**「起斜杠、标签名、属性组、收尾」。

**再看「函数表里 `Filter` 那一行」**——**于是**「方法、`input []byte`」。

**于是**「返回 `[]byte`」。

**再看「函数表里 `CharFilterConstructor` 那一行」**——**于是**「收 `config map[string]interface{}` 与 `cache *registry.Cache`」。

**于是**「返回 `(analysis.CharFilter, error)`」。

**再看「常量/类型表那三行」**——**于是**「`Name`、`htmlCharFilterRegexp`、`CharFilter`」。

**于是**「形态列写 `const string`、`*regexp.Regexp`、结构体」。

**于是**「说明列各一句话」。

**于是**「表里都是本文件看得到的东西」。

**再看「正则片段表里 `属性组` 那行」**——**于是**「用 `\|\s*` 表示『或』」。

**于是**「表里在竖线前加了反斜杠转义」。

**于是**「免得被 Markdown 表格当成列分隔」。

**再看「函数表里 `New` 那行」**——**于是**「`func New() *CharFilter`、无参数」。

**于是**「返回指针」。

**再看「函数表里 `init` 那行」**——**于是**「可见性列写包初始化」。

**于是**「不能被直接调用」。

**再看「正则片段表四行」**——**于是**「`</?`、`[!\w]+`、属性组、`/?>`」。

**于是**「一行一段」。

**于是**「含义列各一句话」。

**于是**「表里只拆结构」。

**再看「常量/类型表里 `htmlCharFilterRegexp` 的说明」**——**于是**「后面写『匹配 HTML 标签』」。

**于是**「不是『匹配所有尖括号』」。

**于是**「它能匹配到什么由正则决定」。

**再看「`CharFilter` 两个字段的类型」**——**于是**「`*regexp.Regexp` 与 `[]byte`」。

**于是**「一个指针、一个切片」。

**于是**「说明列写『正则 + 替换字节』」。

**再看「类型表里只列了三行」**——**于是**「本文件没有别的类型」。

**于是**「`CharFilter` 是唯一的 `type`」。

**于是**「函数表列了四个函数」。

**再看「函数表四行」**——**于是**「`New`、`Filter`、`CharFilterConstructor`、`init`」。

**于是**「一共四个函数或方法或包初始化函数」。

**于是**「其中两个是本文件的 `func`、一个是方法、一个是 `init`」。

**再看「类型表里 `Name` 的形态」**——**于是**「`const string`」。

**于是**「不是 `var`」。

**于是**「编译期常量」。

**再看「函数表里 `Filter` 的说明列」**——**于是**「写『正则替换』」。

**于是**「不写『过滤掉』」。

**于是**「因为它不是删除、是替换」。
## 怎么实现的

**再看「`html.go` 的 `New()` 每次新分配一个 `replacement`」**：**相当于 `[]byte(" ")` 这个一字节切片。**

**于是**「每个实例各一份」。


### 为什么替换要「等长空格」而不是删掉

**`bytes.Repeat(s.replacement, len(in))`**——**于是**「长度等于 `in` 原字节数」。 **于是**「字符偏移不变」。 **于是**「上游若记录位置，不会因为过滤而整体前移」。 **于是**「用空格填掉标签占的位」。

### 为什么用 `ReplaceAllFunc` 而不是 `ReplaceAll`

**`ReplaceAll` 只能给固定替换串**——**于是**「这里替换长度随每个匹配变化」。 **于是**「用 `ReplaceAllFunc` 按 `len(in)` 算重复次数」。 **于是**「闭包捕获 `s.replacement`」。

### 为什么 `New` 里每次 `[]byte(" ")`

**`[]byte(" ")` 从字符串字面量转换**——**于是**「每次调用都得到新切片」。 **于是**「`htmlCharFilterRegexp` 是包级共享的编译结果」。 **于是**「只编译一次」。

### 为什么构造器不看 `config`

**`CharFilterConstructor(config map[string]interface{}, cache *registry.Cache)`**——**于是**「签名里有两参数」。 **于是**「函数体里 `return New(), nil`」。 **于是**「没有可配的东西」。

### 为什么 `init` 里出错要 `panic`

**`if err != nil { panic(err) }`**——**于是**「注册失败在包加载时就崩」。 **于是**「不会带着一个没注册的过滤器继续跑」。 **于是**「`registry.RegisterCharFilter` 返回 `error`」。

### 本页不展开的

**`analysis.CharFilter` 接口**、**`registry.RegisterCharFilter` 的实现**、**`html` 过滤器被哪个分析器用**、**`MustCompile` 的内部**——**本页没读**。


**再看「`Filter` 的签名」**——**于是**「`func (s *CharFilter) Filter(input []byte) []byte`」。

**于是**「同一个切片长度进、长度出」。

**于是**「不改调用方的 `input`、返回新切片」。

**再看「`New()` 里 `r: htmlCharFilterRegexp`」**——**于是**「结构体字面量字段初始化」。

**于是**「`replacement: []byte(" ")`」。

**再看「`init` 里的错误变量名 `err`」**——**于是**「`err := registry.RegisterCharFilter(Name, CharFilterConstructor)`」。

**于是**「写在包级 `init`」。

**再看「`New()` 的返回类型」**——**于是**「`*CharFilter`」。

**于是**「而构造器返回 `analysis.CharFilter` 接口」。

**再看「`Filter` 里 `bytes.Repeat` 的两个参数」**——**于是**「`s.replacement` 与 `len(in)`」。

**于是**「前者是替换物、后者是长度」。

**再看「`New()` 的 `r` 字段」**——**于是**「指向包级正则」。

**于是**「不重新编译」。

**再看「`html.go` 的 `import` 里 `bytes`」**——**于是**「只用于 `bytes.Repeat`」。

**于是**「不用 `bytes` 的别的函数」。

**再看「`CharFilterConstructor` 的参数名 `config` 与 `cache`」**——**于是**「函数体里都没用到」。

**于是**「`return New(), nil`」。

**再看「`r.ReplaceAllFunc` 的调用者」**——**于是**「`s *CharFilter` 的接收者」。

**于是**「方法名 `Filter` 与接口 `analysis.CharFilter` 对应」。

**再看「`Filter` 里 `s` 接收者名」**——**于是**「用的是 `s`」。

**于是**「`s.r`、`s.replacement`」。

**再看「`New` 里那行 `return &CharFilter{…}`」**——**于是**「返回 `*CharFilter`」。

**于是**「不是值类型」。
## 一次操作里数据怎么变

**再看「全流程的输入是 `input []byte`」**：**输出也是 `[]byte`，中间只经过 `regexp` 与 `bytes`。**

**于是**「除了 `regexp` 与 `bytes` 没有别的标准库依赖」。


**分析器按名 `"html"` 取**：**`registry`** → 调 **`CharFilterConstructor(config, cache)`** → **`New()`** → **`&CharFilter{r: htmlCharFilterRegexp, replacement: []byte(" ")}`**。

**`Filter(input)`**：**`s.r.ReplaceAllFunc(input, fn)`** → 对每个匹配 `in` 调 **`fn(in)`** → **`bytes.Repeat(s.replacement, len(in))`** → 返回「空格 × `len(in)`」。

**合成输出**：匹配到的标签在原地变成等长空格、其余字节原样。

**标签像 `<b>`**：**`len(in)` 为 3** → 返回 3 个空格。

**像 `<a href="x">`**：**`len(in)` 为 12** → 返回 12 个空格。

**像 `</a>`**：**`len(in)` 为 4** → 返回 4 个空格。

**不是标签的 `hello`**：**不匹配** → 原样保留。


**下面按六步各走一遍。**

**先按名取** → 构造器。

**再 `New()`** → 得到 `*CharFilter`。

**再 `Filter(input)`** → `ReplaceAllFunc`。

**每个匹配** → 空格重复 `len(in)` 次。

**像 `<b>`** → 3 个空格；**像 `<a href="x">`** → 12 个空格；**像 `</a>`** → 4 个空格；**`hello`** → 原样。

**再看「`ReplaceAllFunc` 那一步」**——**于是**「`s.r.ReplaceAllFunc(input, fn)`」。

**于是**「`fn` 收到 `in []byte`」。

**于是**「返回 `[]byte`」。

**再看「取过滤器那步」**——**于是**「按名 `"html"` 找注册表」。

**于是**「注册表里是 `CharFilterConstructor`」。

**于是**「并不是直接存一个实例」。

**再看「`<a href="x">` 那例的字节数」**——**于是**「`<a`、空格、`href`、`=`、`"x"`、`>` 共 12 个」。

**于是**「返回连续 12 个空格字节」。

**再看「`hello` 那例」**——**于是**「没有 `<` 起头」。

**于是**「正则不匹配」。

**于是**「原样返回」。

**再看「合成输出」**——**于是**「`ReplaceAllFunc` 返回的新字节切片」。

**于是**「标签位置是空格、其余原样」。

**于是**「丢给下游的是同一个长度的缓冲」。

**再看「`Filter` 没匹配到任何标签时」**——**于是**「`ReplaceAllFunc` 原样返回输入切片」。

**于是**「也要走一遍正则」。

**再看「`<b>` 那例的字节数」**——**于是**「`<`、`b`、`>` 共 3 字节」。

**于是**「返回连续 3 个空格字节」。

**于是**「与 `len(in)` 这个数字一致」。

**再看「按名取那步的失败情形」**——**于是**「名字写错就取不到」。

**于是**「本页不展开注册表怎么报错」。

**于是**「只说按名 `"html"` 能取到」。

**再看「`</a>` 那例」**——**于是**「`<`、`/`、`a`、`>` 共 4 字节」。

**于是**「返回连续 4 个空格字节」。

**于是**「三种标签长度各不相同、空格个数也就不同」。

**再看「`s.r.ReplaceAllFunc` 里的 `s.r`」**——**于是**「`s.r` 是 `*regexp.Regexp`」。

**于是**「在 `input` 上找所有匹配」。

**于是**「每个匹配的长度就是 `len(in)`」。

**再看「输出合成那步」**——**于是**「非匹配部分原样拼接、匹配部分换成空格」。

**于是**「总长与输入相同」。

**于是**「下游拿到的下标仍指向原字符」。

**再看「全流程的输入输出类型」**——**于是**「`input []byte` 进、`[]byte` 出」。

**于是**「中间只经过 `regexp` 与 `bytes`」。
## 关键取舍

- **正则而不是解析器。** 简单；代价是「只看模式、不建 DOM」。
- **标签换成等长空格字节。** 位置不变；代价是「输出里还留着空白」。
- **`ReplaceAllFunc` 逐匹配算长度。** 灵活；代价是「每个匹配一次闭包」。
- **`replacement` 存成 `[]byte`。** 可直接给 `bytes.Repeat`；代价是「每次 `New` 新分配」。
- **`htmlCharFilterRegexp` 是包级变量。** 只编译一次；代价是「全局共享」。
- **`New()` 不接参数。** 固定行为；代价是「不能换替换物」。
- **构造器忽略 `config`。** 简单；代价是「不可配置」。
- **`init` 里注册失败就 `panic`。** 早失败；代价是「包加载即崩」。
- **`MustCompile` 写错就 panic。** 早失败；代价是「编译期不查」。


**`Filter` 返回新切片而不是原地改**——**于是**「调用方原有缓冲不动」。

**用结构体字面量初始化 `CharFilter`**——**于是**「两个字段都显式写」。

**用 `init()` 做注册**——**于是**「`import` 即生效」。

**代价是**「隐式副作用」。

**`New` 返回具体类型、构造器返回接口类型**——**于是**「内部用指针、外面用接口」。

**`bytes.Repeat` 按 `len(in)` 重复**——**于是**「每个标签得到等长空白」。

**`r` 字段共用包级正则**——**于是**「多个 `CharFilter` 实例共享一个 `*regexp.Regexp`」。

**只引入 `bytes` 包**——**于是**「`bytes.Repeat` 一个调用」。

**构造器签名由注册接口决定**——**于是**「必须收两个参数但可不用」。

**方法名 `Filter` 与接口同名**——**于是**「满足接口」。

**接收者名用 `s`**——**于是**「别的 Go 代码常用 `s` 或 `c`」。


**保留等长空白而不是删除**——**于是**「下游索引或偏移不会错位」。

**代价是**「结果里多了很多空格」。
## 边界与常见误解

- **替换物是「空格 × 匹配长度」，不是删除、也不是一个空格。** 由 `bytes.Repeat` 决定。
- **正则用 `\w` 与 `[^'">\s]+` 两段，属性值三种写法都收。** 双引号、单引号、无引号。
- **`Filter` 只在该包内以 `[]byte` 进出。** 不转 `string`。
- **`New()` 不接受任何参数。** `replacement` 恒为那一个空格。
- **`CharFilterConstructor` 的 `config` 与 `cache` 未使用。** 直接 `New()`。
- **注册失败会 `panic`。** 不静默忽略。

- **三张表：常量/类型表、函数表、正则片段表。** 形状清楚。
- **替换是等长的空格而不是删除。** 位置不变。
- **`replacement` 是 `[]byte` 不是字符串。** 字段类型是 `[]byte`。
- **`Filter` 签名是 `(s *CharFilter) Filter(input []byte) []byte`。** 切片进出。
- **`CharFilterConstructor` 返回 `(analysis.CharFilter, error)`。** 两参数两返回。
- **常量/类型表三行都是本文件里看得到的。** 没有外部符号当行。
- **注册表里存的是构造器而不是实例。** 每次按名取才 `New()`。
- **正则片段表里像 `｜` 的竖线被转义成 `\\|`。** 免得被当表格列分隔。
- **`<a href="x">` 的 `len(in)` 是 12。** 不是字符数、是字节数。
- **`New` 返回 `*CharFilter` 指针、无参数。** 不是值。
- **`init` 不能直接被调用。** 只有包加载时执行。
- **正则片段表一共四行。** 各自一句话。
- **`Filter` 返回新切片，总长度与输入一致。** 下游拿到同长度缓冲。
- **没有匹配时 `ReplaceAllFunc` 原样返回。** 仍要跑一遍正则。
- **`Filter` 的输出长度总是等于输入的长度。** 无论匹配几个。
- **按名取时名字写错就取不到。** 本页不展开注册表怎么报错。
- **`CharFilter` 是本文件唯一的 `type`。** 函数表列了四个函数。
## 源码落点

- [`Name` 与 `htmlCharFilterRegexp`](/D:/opensource-repos/search/bleve/analysis/char/html/html.go#L25-L27)：`const Name = "html"`、`regexp.MustCompile`。
- [`CharFilter`、`New`、`Filter`](/D:/opensource-repos/search/bleve/analysis/char/html/html.go#L29-L47)：`r`、`replacement`、`ReplaceAllFunc`、`bytes.Repeat(s.replacement, len(in))`。
- [`CharFilterConstructor` 与 `init`](/D:/opensource-repos/search/bleve/analysis/char/html/html.go#L49-L57)：`return New(), nil`、`registry.RegisterCharFilter`、`panic(err)`。

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`analysis/char/html/html.go`，本页所有符号的出处。
- [Bleve 官方文档](https://blevesearch.com/docs/)：本页只用它说明 Bleve 这个项目本身。

## 与主核 / AI 的关系

这一页是 Bleve 的 `analysis/char/html` 过滤器：正则匹配 HTML 标签，`Filter` 用 `ReplaceAllFunc` 把每个匹配换成 `bytes.Repeat(空格, len(in))`——**等长空格、位置不变**；`Name` 是 `"html"`，`New()` 无参，构造器忽略 `config`/`cache`，`init()` 注册失败即 `panic`。需要记住三条边界——**替换不是删除而是一个空格重复 `len(in)` 次**、**属性值三种写法**、**`CharFilterConstructor` 没参数可配**。

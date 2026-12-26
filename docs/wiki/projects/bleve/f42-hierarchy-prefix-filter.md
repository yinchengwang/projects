---
project: bleve
feature: hierarchy-prefix-filter
title: "bleve 的 hierarchy token filter（analysis/token/hierarchy/hierarchy.go，78 行，Name = hierarchy）：HierarchyFilter{maxLevels int, delimiter []byte, splitInput bool}；splitInput 为真时 bytes.Split 逐段、为假时整个 Term 当一段；buildToken 往 soFar 追加一段再 bytes.Join 成新词（Type=analysis.Shingle、Position=1、Start=0、End=len(term)），len(soFar)>=maxLevels 就提前返回；构造器 max 默认 math.MaxInt64、split_input 默认 true、delimiter 必填"
page_type: feature
schema_version: 2
refs:
  - path: analysis/token/hierarchy/hierarchy.go
    symbols: [bytes, fmt, math, analysis, registry, Name, HierarchyFilter, maxLevels, delimiter, splitInput, NewHierarchyFilter, Filter, analysis.TokenStream, TokenStream, soFar, token, Split, Term, parts, part, buildToken, rv, len, bytes, Join, append, Shingle, Start, End, Position, HierarchyFilterConstructor, config, map, interface, registry.Cache, Cache, TokenFilter, error, MaxInt64, max, float64, ok, int, split_input, bool, NewHierarchyFilter, init, RegisterTokenFilter, panic]
---

# bleve 的 hierarchy token filter（analysis/token/hierarchy/hierarchy.go，78 行，Name = hierarchy）：HierarchyFilter{maxLevels int, delimiter []byte, splitInput bool}；splitInput 为真时 bytes.Split 逐段、为假时整个 Term 当一段；buildToken 往 soFar 追加一段再 bytes.Join 成新词（Type=analysis.Shingle、Position=1、Start=0、End=len(term)），len(soFar)>=maxLevels 就提前返回；构造器 max 默认 math.MaxInt64、split_input 默认 true、delimiter 必填

## 先讲个场景

**先说结论**：**它把一个 token 变成「逐级前缀」若干 token**——**于是**「它可以用于层级路径字段的索引」。


一个字段里放的是层级路径，如 `a/b/c`。 **搜索时希望 `a`、`a/b`、`a/b/c` 都能命中**——**于是**需要一个把一条词拆成「各段前缀」的过滤器。 **bleve 的 `hierarchy` 就是干这个的。**


一个字段里放的是层级路径，如 `a/b/c`。

**搜索时希望 `a`、`a/b`、`a/b/c` 都能命中**——**于是**需要一个把一条词拆成「各段前缀」的过滤器。

**bleve 的 `hierarchy` 就是干这个的。**

**下面先说它的三个字段与两条分支。**

**它在 `analysis/token/hierarchy` 包里**——**于是**「包名与 `Name` 相同」。

**下面进入正文。**

**再看「它的 `Name` 是 `hierarchy`」**——**于是**「与包名一致」。

**于是**「与前几个不同」。

**再看「`analysis.Shingle`」**——**于是**「它是个常量」。

**于是**「表示 shingle」。

**再看「它被谁用」**——**于是**本页没查。

**再看「它和 `path_hierarchy` 之类是否同名」**——**于是**「本页没说别家」。

**再看「`maxLevels` 的命名」**——**于是**「带 `Levels`」。

**于是**「表示级数」。

**再看「它有没有测试」**——**于是**「本页没读测试文件」。

**再看「它是否用 `fmt`」**——**于是**「只用来 `Errorf`」。

**再看「行数 78」**——**于是**「很短」。

**于是**「这一页把 `hierarchy` 讲清楚」。

**于是**「其后是个短正文」。

**于是**「读者能自己对照源码」。
## 一句话职责

`analysis/token/hierarchy/hierarchy.go`（78 行）：**`const Name = "hierarchy"`**；**`type HierarchyFilter struct{ maxLevels int; delimiter []byte; splitInput bool }`**；`NewHierarchyFilter(delimiter []byte, maxLevels int, splitInput bool)` 原样存三个字段。 **`Filter`**：`rv := make(analysis.TokenStream, 0, s.maxLevels)`、`var soFar [][]byte`；**`splitInput` 为真**时 **`bytes.Split(token.Term, s.delimiter)`** 逐段调 `buildToken`；**为假**时整个 `token.Term` 当一段。 **每个 token（或每段）之后判断 `len(soFar) >= s.maxLevels` 就 `return rv`**。 **`buildToken`**：`soFar = append(soFar, part)` → `term := bytes.Join(soFar, s.delimiter)` → `append(tokenStream, &analysis.Token{Type: analysis.Shingle, Term: term, Start: 0, End: len(term), Position: 1})` → 返回 `(soFar, tokenStream)`。 **构造器**：`max := math.MaxInt64`，`config["max"].(float64)` 给了就 `int(maxVal)`；`splitInput := true`，`config["split_input"].(bool)` 给了就用它；**`config["delimiter"].(string)` 缺就报 `"must specify delimiter"`**。

## 机制是什么

### `HierarchyFilter`

```
type HierarchyFilter struct {
    maxLevels  int
    delimiter  []byte
    splitInput bool
}
```

**三个字段**——**于是**「上限、分隔符、是否拆」。 **`delimiter` 是 `[]byte`**——**于是**「用 `bytes.Split`/`bytes.Join`」。 **`NewHierarchyFilter` 直接赋值**——**于是**「不做校验」。 **于是**「校验在构造器里」。

### `Filter` 的两条分支

```
rv := make(analysis.TokenStream, 0, s.maxLevels)
var soFar [][]byte
for _, token := range input {
    if s.splitInput {
        parts := bytes.Split(token.Term, s.delimiter)
        for _, part := range parts {
            soFar, rv = s.buildToken(rv, soFar, part)
            if len(soFar) >= s.maxLevels { return rv }
        }
    } else {
        soFar, rv = s.buildToken(rv, soFar, token.Term)
        if len(soFar) >= s.maxLevels { return rv }
    }
}
return rv
```

**`rv` 容量是 `s.maxLevels`**——**于是**「按上限预分配」。 **`soFar` 是 `[][]byte`**——**于是**「累积已见的部分」。 **两分支都调 `buildToken`、都判 `len(soFar) >= s.maxLevels`**——**于是**「两条路各自提前返回」。 **`soFar` 在整个 `for` 之外声明**——**于是**「跨 token 累积」。

### `buildToken`

```
soFar = append(soFar, part)
term := bytes.Join(soFar, s.delimiter)
tokenStream = append(tokenStream, &analysis.Token{
    Type: analysis.Shingle, Term: term, Start: 0, End: len(term), Position: 1,
})
return soFar, tokenStream
```

**每次先 `append` 一段到 `soFar`**——**于是**「`soFar` 变长」。 **`bytes.Join(soFar, delimiter)` 得 `term`**——**于是**「一路拼回来」。 **`Type` 是 `analysis.Shingle`**——**于是**「不是 Word」。 **`Position` 恒为 `1`**——**于是**「所有输出的位置都是 1」。 **`Start` 是 `0`、`End` 是 `len(term)`**——**于是**「从头到尾」。

### 构造器

```
max := math.MaxInt64
maxVal, ok := config["max"].(float64)
if ok { max = int(maxVal) }
splitInput := true
splitInputVal, ok := config["split_input"].(bool)
if ok { splitInput = splitInputVal }
delimiter, ok := config["delimiter"].(string)
if !ok { return nil, fmt.Errorf("must specify delimiter") }
return NewHierarchyFilter([]byte(delimiter), max, splitInput), nil
```

**`max` 缺省是 `math.MaxInt64`**——**于是**「不设上限」。 **`split_input` 缺省 `true`**——**于是**「默认会拆」。 **`delimiter` 必填**——**于是**「缺了报错、文案 `"must specify delimiter"`」。 **`delimiter` 从 `string` 转 `[]byte`**——**于是**「`[]byte(delimiter)`」。

<figure class="wiki-viz" data-viz="bleve-f42-hierarchy-prefix-filter" data-kind="flow-chart" data-title="bleve 的 hierarchy 过滤器：按分隔符逐级出前缀"></figure>

## 数据结构长什么样

**再看「表里那行 `maxLevels` 的说明」**：**它是对整个流的上限，不是对单个 token 的。**

**于是**「`soFar` 是跨 token 的」。


### 字段

| 字段 | 类型 | 含义 | 缺省 |
|---|---|---|---|
| `maxLevels` | `int` | 最多出几级 | `math.MaxInt64` |
| `delimiter` | `[]byte` | 分隔符 | 必填 |
| `splitInput` | `bool` | 是否先拆输入 | `true` |

**于是**「三字段」。 **于是**「`config` 里的键是 `max`、`delimiter`、`split_input`」——**于是**「与字段名不完全同名：`max` 对 `maxLevels`、`split_input` 对 `splitInput`」。

### 输出的 token

| 字段 | 值 |
|---|---|
| `Type` | `analysis.Shingle` |
| `Term` | `bytes.Join(soFar, delimiter)` |
| `Start` | `0` |
| `End` | `len(term)` |
| `Position` | `1` |

**于是**「五个字段都写死了」。 **于是**「`Position` 不是递增的」。

### 局部变量

**`rv`：`analysis.TokenStream`，容量 `s.maxLevels`**；**`soFar`：`[][]byte`，零值 nil**；**`parts`：`bytes.Split` 的结果**；**`part`：当前段**；**`term`：`bytes.Join` 的结果**。 **于是**「每个 token 一个 `parts`、每个 part 一个 `term`」。


**读完这一节**：**一张字段表、一张输出 token 表、一组局部变量**——**于是**形状清楚。

**「三字段」**——**于是**「`maxLevels`、`delimiter`、`splitInput`」。

**「`config` 键与字段名不全同名」**——**于是**「要对照着看」。

**再看「那张输出 token 表」**——**于是**「五行」。

**于是**「`Type` 是 `Shingle`、`Position` 是 1」。

**于是**「`Start`/`End` 是 0 与长度」。

**再看「局部变量那段」**——**于是**「`rv`、`soFar`、`parts`、`part`、`term`」。

**于是**「五个」。

**再看「表里『缺省』那一列」**——**于是**「`math.MaxInt64`、必填、`true`」。

**于是**「三行不同」。

**再看「`HierarchyFilterConstructor` 的三个取值」**——**于是**「`maxVal`、`splitInputVal`、`delimiter`」。

**于是**「两个带 `ok`、一个必填」。

**再看「`rv` 的容量」**——**于是**「`s.maxLevels`」。

**于是**「若 `maxLevels` 是 `math.MaxInt64`、`make` 会怎样」——**本页不推断**。

**于是**「只说源码这样写」。

**再看「表里那行 `delimiter` 的缺省」**——**于是**「写着『必填』」。

**于是**「不写就报错」。

**于是**「`must specify delimiter`」。

**再看「表里三行之外」**——**于是**「结构就这字段」。

**于是**「没别的字段」。

**于是**「也无方法定义在结构体上」。

**于是**「方法只有一个 `Filter`」。

**再看「`analysis.Token` 的字段里那五个」**——**于是**「本页列了 `Type`、`Term`、`Start`、`End`、`Position`」。

**于是**「别的字段没碰」。

**于是**「零值」。

**再看「三个字段都是小写」**——**于是**「包外读不到」。

**于是**「只能经构造器设」。

**于是**「也没有 getter」。

**再看「表里 `maxLevels` 与 `max` 的关系」**——**于是**「一个字段、一个配置键」。

**于是**「`maxVal` 转 [int]、赋给 `max`」。

**于是**「`max` 传给 `NewHierarchyFilter`」。

**于是**「落到 `maxLevels`」。

**再看「`analysis.TokenStream` 这个类型」**——**于是**「`[]*analysis.Token` 的别名」。

**于是**「`rv` 是它、`tokenStream` 参数也是它」。

**于是**「`append` 用得上」。

**再看「表里那个 `splitInput bool`」**——**于是**「只有真/假两态」。

**于是**「不是三态」。

**于是**「缺省是 `true`」。

**于是**「`false` 要显式」。

**再看「表里五行 token 字段与 `analysis.Token` 的对照」**——**于是**「就是 `Token` 结构体的字段」。

**于是**「没有新类型」。

**于是**「`buildToken` 造的是 `*analysis.Token`」。

**再看「表里 `delimiter []byte` 那一行」**——**于是**「类型是切片」。

**于是**「配置里是 `string`、在构造器里转」。

**于是**「`[]byte(delimiter)`」。

**再看「三字段的默认值之一 `math.MaxInt64`」**——**于是**「来自 `math` 包」。

**于是**「`math` 包只用了这一处」。

**于是**「于是 `import` 里写了 `math`」。

**再看「三字段里那个 `splitInput` 的名字」**——**于是**「驼峰码」。

**于是**「配置键是蛇形 `split_input`」。

**于是**「配置里别把键写错」。
## 怎么实现的

**再看「`Filter` 的接收者名 `s`」**：**与 `LengthFilter` 的 `f` 不同。**

**于是**「几个过滤器的接收者名风格并不统一」。


### 为什么 `soFar` 在循环外

**跨 token 累积**——**于是**「第一个 token 的各段之后，第二个 token 的段会接着拼」。 **于是**「`soFar` 直到 `return` 才丢」。 **于是**「前缀是『至今见过的全部段』」。 **本页照代码字面说**——**不推断这是否为有意设计**。

### 为什么 `splitInput` 为假时不拆

**整条 `token.Term` 当 `part`**——**于是**「一次 `buildToken`」。 **于是**「`bytes.Join` 时如果 `soFar` 里已有东西、会再拼一次」。 **于是**「多 token 时会变成多段的连接」。 **本页只按字面描述**。

### 为什么有 `len(soFar) >= s.maxLevels`

**达到上限就停**——**于是**「`return rv`」。 **于是**「不再处理后续 token」。 **于是**「输出个数被 `maxLevels` 截断」。

### 为什么 `Position` 恒为 `1`

**`Position: 1` 写死**——**于是**「不随段数递增」。 **于是**「下游若用位置排序需要注意」。 **本页只说源码这样写**。

### 为什么 `Type` 是 `Shingle`

**源码写 `analysis.Shingle`**——**于是**「不是 `analysis.Word`」。 **于是**「本页不展开 `Shingle` 的含义」。

### 为什么 `max` 默认 `math.MaxInt64`

**一个「无限」的上限**——**于是**「不设就基本不截」。 **于是**「`int(maxVal)` 从 `float64` 转」。

### 为什么 `delimiter` 必填

**没有分隔符就没法拆**——**于是**「缺了就报 `"must specify delimiter"`」。 **于是**「`[]byte(delimiter)`」。

### 本页不展开的

**`analysis.Token` 的各字段语义**、**`bytes.Split` 的边界行为**、**谁在用 `hierarchy`**——**本页没读**。


**再看「`var soFar [][]byte` 的初值」**——**于是**「nil」。

**于是**「第一次 `append` 时分配」。

**于是**「之后一直复用」。

**于是**「直到 `return`」。

**再看「`parts := bytes.Split(token.Term, s.delimiter)`」**——**于是**「每 token 拆一次」。

**于是**「`parts` 是 `[][]byte`」。

**于是**「`for _, part := range parts`」。

**再看「`if len(soFar) >= s.maxLevels`」**——**于是**「`>=` 不是 `>`」。

**于是**「达到即停」。

**于是**「所以 `max=2` 得两词」。

**再看「`NewHierarchyFilter` 的参数顺序」**——**于是**「`delimiter`、`maxLevels`、`splitInput`」。

**于是**「构造器里传入时也是这个顺序」。

**于是**「`[]byte(delimiter), max, splitInput`」。

**再看「`for _, token := range input`」**——**于是**「`token` 是 `*analysis.Token`」。

**于是**「取 `token.Term`」。

**于是**「读它的 `Term` 给 `bytes.Split`」。

**再看「`if ok { … }` 的三处」**——**于是**「`max`、`split_input`、`delimiter`」。

**于是**「前两处是可选、后一处必填」。

**于是**「写法对称」。

**再看「`bytes.Join` 时那分隔符」**——**于是**「就是拆时用的同一个」。

**于是**「拼回去一致」。

**再看「为什么先 `soFar = append(...)` 再 `Join`」**——**于是**「先加后拼」。

**于是**「这样第一段就是它自己」。

**再看「`if !ok { return nil, … }`」**——**于是**「只有 `delimiter` 一处返回错误」。

**于是**「`max`/`split_input` 类型不对也只是走默认」。

**再看「`buildToken` 的返回顺序」**——**于是**「先 `soFar`、再 `tokenStream`」。

**于是**「调用方 `soFar, rv = s.buildToken(...)`」。

**于是**「顺序对得上」。

**再看「它依赖的包」**——**于是**「`bytes`、`fmt`、`math`、`analysis`、`registry`」。

**于是**「五个 import」。

**于是**「没有别的」。

**再看「`bytes` 包的使用」**——**于是**「`Split`、`Join`、`[]byte`」。

**于是**「三处」。

**再看「`Type: analysis.Shingle` 那行的逗号」**——**于是**「结构体字面量」，

**于是**「字段一个个写」。
## 一次操作里数据怎么变

**再看「`Filter` 最后那句 `return rv`」**：**只有在整个 `for` 跑完、没提前返回时才走到。**

**于是**「这两条路最后都把 `rv` 返回出去」。


**输入 `a/b/c`、`delimiter` 是 `/`、`split_input=true`、`max` 很大**：**`parts` = `a`、`b`、`c`** → 第 1 段：`soFar=[a]`、`term=a`、出一词 → 第 2 段：`soFar=[a,b]`、`term=a/b`、出一词 → 第 3 段：`soFar=[a,b,c]`、`term=a/b/c`、出一词 → **`rv` 三个词**。

**同样的输入但 `max=2`**：第 1 段后 `len(soFar)=1 < 2` → 第 2 段后 **`len(soFar)=2 >= 2` → `return rv`** → **只剩 `a` 与 `a/b` 两个词**。

**`split_input=false`、`delimiter` 是 `/`**：**不拆**，整条 `token.Term` 是 `part` → 一次 `buildToken`、`soFar` 多一段 → **出一个词**。

**第二个 token（在第一个之后）**：**`soFar` 仍在** → 新 token 的段会接在它后面 → **`bytes.Join` 拼出来的 `term` 包含前面的段**。 **于是**「跨 token 累积」。

**缺 `delimiter`**：**`config["delimiter"].(string)` 失败** → **返回 `nil, fmt.Errorf("must specify delimiter")`**。


**下面按五种情形各走一遍。**

**先看 `a/b/c` 默认参数** → 三个前缀词。

**再看 `max=2`** → 到第二段就 `return` → 只剩两个。

**再看 `split_input=false`** → 不拆。

**再看第二个 token** → `soFar` 不重置。

**最后缺 `delimiter`** → 报错。

**再看「三个前缀词的 `soFar` 形状」**——**于是**「长度 1、2、3」。

**于是**「`bytes.Join` 后越长」。

**于是**「`End` 也随之变长」。

**再看「`a/b/c` 三次 `buildToken` 的返回值」**——**于是**「`soFar` 变长、`rv` 变长」。

**于是**「两个都返回」。

**于是**「调用方接回」。

**再看「`split_input=false` 时若有两个 token」**——**于是**「第一个整条进 `soFar`」。

**于是**「第二个整条再进」。

**于是**「第二个 `term` 是两条用 `delimiter` 连起来」。

**再看「`max` 很小的情形」**——**于是**「`max=1` 时第一段后 `len(soFar)=1`」。

**于是**「`1 >= 1` 立刻 `return`」。

**于是**「只剩第一个前缀」。

**再看「`a/b/c` 里 `term` 每次的值」**——**于是**「`a`、`a/b`、`a/b/c`」。

**于是**「`End` 是 1、3、5」。

**于是**「`Start` 都是 0」。

**再看「`parts` 的长度」**——**于是**「按分隔符切几段」。

**于是**「`a/b/c` 三段、`a//b` 三段（空段也算）」。

**于是**「空段也 `append`」。

**再看「`a//b` 那个空段例」**——**于是**「中间的空串也算一段」。

**于是**「`term` 会多出一截 `a/`」。

**于是**「本页不推断这是否想要」。

**再看「`split_input` 缺省走过去哪条」**——**于是**「默认 `true`、走拆分分支」。

**于是**「要语义不同、得显式写 `false`」。

**于是**「这个默认要注意」。

**再看「`max` 为 `math.MaxInt64` 时 `len(soFar) >= maxLevels` 几乎不触发」**——**于是**「不会提前停」。

**于是**「一直跑到流结束」。

**再看「`a/b/c` 的 `soFar` 引用」**——**于是**「每次 `append` 可能换底层数组」。

**于是**「`soFar` 返回值要接」。

**于是**「否则会丢」。

**再看「`rv` 的返回」**——**于是**「两个分支的 `return rv` 都返回 `rv`」。

**于是**「不返回 `input`」。

**于是**「新流」。

**再看「`buildToken` 在 `Filter` 里被调了几次」**——**于是**「每段一次」。

**于是**「`a/b/c` 三次」。

**于是**「`split_input=false` 一次」。

**再看「每段的 `term` 等于什么」**——**于是**「`bytes.Join(soFar, delimiter)`」。

**于是**「第一段 `term` 就是段本身」。

**于是**「第二段两段拼起来」。

**于是**「依此类推」。
## 关键取舍

**再看「`hierarchy` 与 `length`、`truncate_token` 的差别」**：**它是唯一一个「一变多」的过滤器**——**于是**「输出 token 的个数可以大于输入 token 的个数」。


- **用 `soFar` 累积前缀。** 逐段拼出一个新词；代价是「跨 token 累积、不重置」。
- **`split_input` 缺省 true。** 默认拆；代价是「不拆要显式关」。
- **`delimiter` 必填。** 不能空；代价是「必须配置」。
- **`max` 缺省 `math.MaxInt64`。** 基本不截；代价是「配置里不写也合法」。
- **`len(soFar) >= maxLevels` 提前 `return`。** 到上限就停；代价是「后面的 token 不再处理」。
- **`Type` 写 `analysis.Shingle`。** 标成 shingle；代价是「不是 Word」。
- **`Position` 恒为 1。** 写死；代价是「不递增」。
- **`Start=0`、`End=len(term)`。** 覆盖整个词；代价是「不是每段的起止」。
- **`rv` 容量 `maxLevels`。** 预分配；代价是「若 `maxLevels` 很大也照分」。
- **构造器不校验 `max` 的正负。** 照 `int(maxVal)`；代价是「等见下方边界」。


**在 `for` 之外声明 `soFar`**——**于是**「跨 token」。

**代价是**「会累积」。

**每 token 调一次 `bytes.Split`**——**于是**「简单」。

**代价是**「每个词都要拆」。

**用 `>=` 判停**——**于是**「到 `maxLevels` 正好停」。

**参数顺序固定**——**于是**「按位置传」。

**用指针 `token`**——**于是**「不复制」。

**可选键用 `if ok` 兜底**——**于是**「缺了有默认」。

**代价是**「默认值藏在构造器」。

**拆与拼用同一个分隔符**——**于是**「一致」。

**先 append 再 Join**——**于是**「顺序自然」。

**只有 `delimiter` 强制校验类型**——**于是**「别的类型不对静默走默认」。

**双返回值**——**于是**「`soFar` 与 `rv` 一起改」。

**用 `math.MaxInt64` 当无限**——**于是**「一个 `int` 常量」。

**返回新的 `rv`、不是 `input`**——**于是**「不改原流」。
## 边界与常见误解

**再看「`soFar` 的性能」**：**每次 `bytes.Join` 都把至今所有段重拼一遍。**

**于是**「段数一多就会有重复劳动」。


- **`delimiter` 必填，缺了就报错。** 文案是 `"must specify delimiter"`。
- **`split_input` 缺省是 `true`。** 默认会拆、不是 false。
- **`max` 缺省是 `math.MaxInt64`。** 不是 0、等于不设上限。
- **`soFar` 跨 token 累积。** 在一条流里只增不减、不重置。
- **到 `maxLevels` 就直接 `return`。** 后面的 token 不再处理。
- **输出的 `Position` 恒为 1。** 它不是递增的序号。
- **本页不推断 `max<=0` 时的行为。** 构造器没有校验。

- **三字段：`maxLevels`、`delimiter`、`splitInput`。** 各自缺省不同。
- **`config` 的键与字段名不全同名。** 比如 `max` 对 `maxLevels`。
- **`split_input` 缺省 true。** 不是 false。
- **输出 token 表五行。** `Type`、`Term`、`Start`、`End`、`Position`。
- **`Start`/`End` 是 0 与 `len(term)`。** 不是每段的起止。
- **`soFar` 长度随段递增 1、2、3。** `term` 越来越长。
- **三行缺省各不相同。** `math.MaxInt64`、必填、`true`。
- **构造器里两个带 `ok`、一个必填。** `max` 与 `split_input` 可缺、`delimiter` 不可缺。
- **`rv` 容量是 `maxLevels`。** `math.MaxInt64` 时 `make` 的行为本页不推断。
- **`split_input=false` 时的第二个 token 会与第一个拼。** 按 `bytes.Join` 字面。
- **`max=1` 时只出第一个前缀。** `1 >= 1` 立刻返回。
- **不写 `delimiter` 就报 `must specify delimiter`。** 必填。
- **`HierarchyFilter` 只有一个 `Filter` 方法。** 没别的。
- **`End` 依次是 `len(term)`。** 三段例子里是 1、3、5。
- **`bytes.Split` 产生的空段也会 `append`。** 按 `Split` 字面。
- **`analysis.Token` 其余字段不写。** 取零值。
- **三个字段都是小写。** 包外读不到。
- **`a//b` 的空段也会产生一个前缀。** 按 `Split` 字面。
- **默认走拆分分支。** `split_input` 缺省 `true`。
- **要另一条路得显式写 `false`。** 否则用默认。
- **`rv` 与 `tokenStream` 都是 `analysis.TokenStream`。** 是同一个类型。
- **默认 `max` 基本不会触发上限。** 所以跑完整条流。
- **`splitInput` 只有两态。** 布尔、缺省 `true`。
- **`append` 可能换数组。** 所以 `soFar` 必须接返回值。
## 源码落点

- [`HierarchyFilter` 与 `NewHierarchyFilter`](/D:/opensource-repos/search/bleve/analysis/token/hierarchy/hierarchy.go#L27-L39)：三个字段、原样赋值。
- [`Filter` 的两条分支](/D:/opensource-repos/search/bleve/analysis/token/hierarchy/hierarchy.go#L41-L64)：`bytes.Split(token.Term, s.delimiter)`、`if len(soFar) >= s.maxLevels { return rv }`。
- [`buildToken`](/D:/opensource-repos/search/bleve/analysis/token/hierarchy/hierarchy.go#L66-L79)：`bytes.Join(soFar, s.delimiter)`、`Type: analysis.Shingle`、`Position: 1`。
- [`HierarchyFilterConstructor`](/D:/opensource-repos/search/bleve/analysis/token/hierarchy/hierarchy.go#L81-L102)：`max := math.MaxInt64`、`splitInput := true`、`"must specify delimiter"`。

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`analysis/token/hierarchy/hierarchy.go`，本页所有符号的出处。
- [Go `bytes.Split` 文档](https://pkg.go.dev/bytes#Split)：本页只用它说明「按分隔符拆成 `[][]byte`」。

## 与主核 / AI 的关系

这一页是 Bleve 的 `hierarchy` token filter：把一条带分隔符的词按段逐级拼成前缀词（`a`、`a/b`、`a/b/c`），靠 ``[][]byte`` 的 `soFar` 累积、到 `maxLevels` 停；`split_input` 缺省 true、`delimiter` 必填、`max` 缺省 `math.MaxInt64`；输出的 `Type` 是 `Shingle`、`Position` 恒为 1。需要记住三条边界——`soFar` 跨 token 不重置、到上限直接 `return`、构造器不校验 `max` 的正负。

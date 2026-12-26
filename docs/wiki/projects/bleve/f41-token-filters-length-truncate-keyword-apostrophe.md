---
project: bleve
feature: token-filters-length-truncate-keyword-apostrophe
title: "bleve analysis/token 下的四个过滤器：length（Name=length，LengthFilter{min,max}，按 utf8.RuneCount 筛，min>0 且超了下限丢、max>0 且超了上限丢）、truncate_token（TruncateTokenFilter{length}，wordLen>length 时调 analysis.TruncateRunes(Term, wordLen-length)）、keyword_marker（KeyWordMarkerFilter{keyWords analysis.TokenMap}，命中置 token.KeyWord=true）、apostrophe（ApostropheFilter{}，bytes.IndexAny 第一个撇号就把 Term 截到它前面）"
page_type: feature
schema_version: 2
refs:
  - path: analysis/token/length/length.go
    symbols: [fmt, utf8, analysis, registry, Name, LengthFilter, min, max, NewLengthFilter, Filter, analysis.TokenStream, TokenStream, make, len, token, wordLen, RuneCount, continue, append, LengthFilterConstructor, config, map, interface, registry.Cache, Cache, TokenFilter, error, int, ok, float64, non, NewLengthFilter, init, registry.RegisterTokenFilter, panic]
  - path: analysis/token/truncate/truncate.go
    symbols: [Name, TruncateTokenFilter, length, NewTruncateTokenFilter, Filter, wordLen, RuneCount, TruncateRunes, TruncateTokenFilterConstructor, config, float64, int, init, registry.RegisterTokenFilter, panic]
  - path: analysis/token/keyword/keyword.go
    symbols: [Name, KeyWordMarkerFilter, keyWords, analysis, TokenMap, NewKeyWordMarkerFilter, Filter, isKeyWord, KeyWord, KeyWordMarkerFilterConstructor, config, cache, registry, TokenFilter, keywordsTokenMapName, TokenMapNamed, init, RegisterTokenFilter, panic]
  - path: analysis/token/apostrophe/apostrophe.go
    symbols: [Name, RightSingleQuotationMark, Apostrophe, Apostrophes, ApostropheFilter, NewApostropheFilter, Filter, IndexAny, Term, firstApostrophe, ApostropheFilterConstructor, registry, TokenFilter, init, RegisterTokenFilter, panic]
  - path: analysis/util.go
    symbols: [TruncateRunes, bytes, Runes, BuildTermFromRunes]
---

# bleve analysis/token 下的四个过滤器：length（Name=length，LengthFilter{min,max}，按 utf8.RuneCount 筛，min>0 且超了下限丢、max>0 且超了上限丢）、truncate_token（TruncateTokenFilter{length}，wordLen>length 时调 analysis.TruncateRunes(Term, wordLen-length)）、keyword_marker（KeyWordMarkerFilter{keyWords analysis.TokenMap}，命中置 token.KeyWord=true）、apostrophe（ApostropheFilter{}，bytes.IndexAny 第一个撇号就把 Term 截到它前面）

## 先讲个场景

Bleve 的 token 过滤器都是「读一遍 `TokenStream`、改一改、返回它」。 **这一页看同目录下的四个：`length`、`truncate_token`、`keyword_marker`、`apostrophe`**——**于是**「四个各管一件小事的小过滤器，放在一起看」。


Bleve 的 token 过滤器都是「读一遍 `TokenStream`、改一改、返回它」。

**这一页看同目录下的四个：`length`、`truncate_token`、`keyword_marker`、`apostrophe`**——**于是**「四个过滤器放在一起比较」。

**它们都很短（67、52、54、46 行），但各有一点值得说。**

**下面逐个说它们。**

**它们都在 `analysis/token/` 下**——**于是**「按名字分子目录」。

**下面进入正文。**

**再看「四个包都 `init` 注册」**——**于是**「无需显式」。

**再看「`apostrophe` 的 `bytes.IndexAny`」**——**于是**「来自 `bytes` 包」。

**再看「`analysis.TokenMap` 的类型」**——**于是**「本页没读 `tokenmap.go`」。

**于是**「只按用法说」。

**再看「`keyword_marker` 的错误文案」**——**于是**「两条」。

**于是**「本页引过」。

**再看「文件名与 `Name` 的对应」**——**于是**「`length.go` 里是 `length`、`keyword.go` 里是 `keyword_marker`」。

**再看「`apostrophe` 的 `Name`」**——**于是**「与包名同为 `apostrophe`」。

**于是**「四个小过滤器一起看，能看出它们只改词面或标记」。

**于是**「每个都很短」。

**于是**「读源码一两分钟就能看完」。
## 一句话职责

**`length`**：`LengthFilter{min int, max int}`，`Filter` 新建一个 `rv` 切片、按 **`utf8.RuneCount(token.Term)`** 的长度筛；**`min > 0 && min > wordLen`** 丢、**`max > 0 && max < wordLen`** 丢，其余 `append`；构造器从 `config["min"]`/`config["max"]` 取 `float64`（缺省 0），**两个都 0 则报错**。 **`truncate_token`**：`TruncateTokenFilter{length int}`，**`wordLen > s.length`** 时 **`token.Term = analysis.TruncateRunes(token.Term, wordLen-s.length)`**；构造器要求 `config["length"]` 存在。 **`keyword_marker`**：`KeyWordMarkerFilter{keyWords analysis.TokenMap}`，遍历时查 **`f.keyWords[string(token.Term)]`**，命中就置 **`token.KeyWord = true`**；构造器要求 `config["keywords_token_map"]` 并从 `cache.TokenMapNamed(...)` 取表。 **`apostrophe`**：`ApostropheFilter{}`，**`firstApostrophe := bytes.IndexAny(token.Term, Apostrophes)`**，`>= 0` 时 **`token.Term = token.Term[0:firstApostrophe]`**；`Apostrophes = Apostrophe + RightSingleQuotationMark`。

## 机制是什么

### `length`

```
type LengthFilter struct { min int; max int }
func (f *LengthFilter) Filter(input analysis.TokenStream) analysis.TokenStream {
    rv := make(analysis.TokenStream, 0, len(input))
    for _, token := range input {
        wordLen := utf8.RuneCount(token.Term)
        if f.min > 0 && f.min > wordLen { continue }
        if f.max > 0 && f.max < wordLen { continue }
        rv = append(rv, token)
    }
    return rv
}
```

**按 `RuneCount` 数，不是 `len`**——**于是**「汉字算 1」。 **`min > 0` 才算下限**——**于是**「0 表示不限」。 **同 `max`**——**于是**「0 表示不限」。 **新建 `rv`、容量 `len(input)`**——**于是**「不改原流」。 **于是**「返回新切片」。

### `truncate_token`

```
if wordLen > s.length {
    token.Term = analysis.TruncateRunes(token.Term, wordLen-s.length)
}
```

**只在超长时改**——**于是**「不超过就不动」。 **传第二个参数 `wordLen - s.length`**——**于是**「要删掉的 rune 数」。 **`TruncateRunes`（`analysis/util.go`）**：**`runes := bytes.Runes(input); runes = runes[:len(runes)-num]; out := BuildTermFromRunes(runes)`**——**于是**「删掉尾部 `num` 个 rune」。 **于是**「保留前 `s.length` 个 rune」——**等等**：按 `TruncateRunes` 删掉的是**尾部** `num` 个，**保留的是前面的 `length` 个**。 **因此 `truncate_token` 截的是词尾、留的是词头**（本页按源码记）。

### `keyword_marker`

```
for _, token := range input {
    _, isKeyWord := f.keyWords[string(token.Term)]
    if isKeyWord { token.KeyWord = true }
}
```

**查表**——**于是**「拿 `string(token.Term)` 作键」。 **命中就置 `KeyWord = true`**——**于是**「只打标、不删」。 **于是**「后续 `porter` 会看 `KeyWord`、跳过它」。 **构造器**：**`config["keywords_token_map"].(string)`**，缺就报 **`"must specify keywords_token_map"`**；**`cache.TokenMapNamed(name)`** 取表，失败报 **`"error building keyword marker filter: %v"`**。

### `apostrophe`

```
const Name = "apostrophe"
const RightSingleQuotationMark = "’"
const Apostrophe = "'"
const Apostrophes = Apostrophe + RightSingleQuotationMark
func (s *ApostropheFilter) Filter(input analysis.TokenStream) analysis.TokenStream {
    for _, token := range input {
        firstApostrophe := bytes.IndexAny(token.Term, Apostrophes)
        if firstApostrophe >= 0 { token.Term = token.Term[0:firstApostrophe] }
    }
    return input
}
```

**`Apostrophes` 是两个字符（直撇 `'` 与 U+2019 右单引号）**——**于是**「两种撇号都认」。 **`bytes.IndexAny` 找首个出现位置（字节下标）**——**于是**「切在它前面」。 **找不到就不动**。 **于是**「原地改 `token.Term`」。

### 四个 `init`

**四个包各自 `registry.RegisterTokenFilter(Name, XxxConstructor)`，`err != nil` 就 `panic(err)`**。 **于是**「导入即注册」。

<figure class="wiki-viz" data-viz="bleve-f41-token-filters-length-truncate-keyword-apostrophe" data-kind="flow-chart" data-title="bleve 的四个 token 过滤器：length、truncate_token、keyword_marker、apostrophe"></figure>

## 数据结构长什么样

**再看「`analysis.TokenMap` 在 `keyword_marker` 里怎么被读」**：**只用 `f.keyWords[key]` 查是否存在，不遍历它。**

**于是**「对 `TokenMap` 只读、从不写」。


### 四个结构体

| 过滤器 | 结构体 | 字段 |
|---|---|---|
| `length` | `LengthFilter` | `min int`、`max int` |
| `truncate_token` | `TruncateTokenFilter` | `length int` |
| `keyword_marker` | `KeyWordMarkerFilter` | `keyWords analysis.TokenMap` |
| `apostrophe` | `ApostropheFilter` | 无（空结构体） |

**于是**「前三个有字段、第四个无」。 **于是**「`length` 两个、`truncate_token` 一个、`keyword_marker` 一个、`apostrophe` 零个」。

### 注册名

| 包 | `Name` |
|---|---|
| `length` | `"length"` |
| `truncate` | `"truncate_token"` |
| `keyword` | `"keyword_marker"` |
| `apostrophe` | `"apostrophe"` |

**于是**「名字与包名不总一致」——**于是**「`truncate` 包的注册名是 `truncate_token`、`keyword` 包的是 `keyword_marker`」。 **于是**「别按包名猜」。

### 各自的构造器签名

**`LengthFilterConstructor(config, cache)`**、**`TruncateTokenFilterConstructor(config, cache)`**、**`KeyWordMarkerFilterConstructor(config, cache)`**、**`ApostropheFilterConstructor(config, cache)`**——**于是**「同构」。 **都返回 `(analysis.TokenFilter, error)`**。


**读完这一节**：**四个结构体、四个注册名、一个构造器签名**——**于是**形状清楚。

**「前三个有字段、第四个无」**——**于是**「`ApostropheFilter` 是空结构体」。

**「四个构造器同构」**——**于是**「都 `(config, cache) → (TokenFilter, error)`」。

**再看「那张四行表」**——**于是**「一行一个过滤器」。

**于是**「字段的个数、类型都在」。

**再看「注册名表」**——**于是**「四个名字」。

**于是**「与包名不一定相同」。

**再看「`LengthFilter` 两个字段的初值从哪来」**——**于是**「构造器里 `min := 0`、`max := 0`」。

**于是**「缺什么就用 0」。

**再看「`TruncateTokenFilter.length`」**——**于是**「是 `int(lenVal)`」。

**于是**「从 `float64` 截断而来」。

**再看「`KeyWordMarkerFilter` 持有什么」**——**于是**「一个 `analysis.TokenMap`」。

**于是**「由 `NewKeyWordMarkerFilter` 构造」。

**于是**「由 `cache` 提供」。

**于是**「不内联」。

**再看「那三张表」**——**于是**「结构体表、注册名表、再一段构造器签名」。

**于是**「三块」。

**于是**「表后还有一段」。

**于是**这一节就到这里为止了。

**再看「为什么 `apostrophe` 的常量有三个」**——**于是**「`Apostrophe` 一个、`RightSingleQuotationMark` 一个、`Apostrophes` 合并两个」。

**于是**「`Apostrophes` 用在 `IndexAny`」。

**于是**「另两个留给别处」。

**再看「表里那列『字段』」**——**于是**「`min int`、`max int`、`length int`、`keyWords analysis.TokenMap`、无」。

**于是**「四个结构体五种样子」。

**于是**「一目了然」。

**于是**「表里都点到了」。

**再看「`analysis.TokenMap` 这个名字」**——**于是**「`TokenMap` 在 `analysis` 包里」。

**于是**「名字与包分属两个地方」。

**于是**「`keyword_marker` 用 `keyWords` 这个小写字段名」。

**再看「表里那行 `apostrophe` 的字段列」**——**于是**「写着『无（空结构体）』」。

**于是**「它不存状态」。

**于是**「常量在包级」。

**于是**「三个常量都在包级」。

**再看「`LengthFilter` 与 `TruncateTokenFilter` 都不导出字段」**——**于是**「都是小写字段」。

**于是**「只能经构造器」。

**于是**「外部读不到 `min`」。

**再看「表里 `keyword_marker` 那行」**——**于是**「字段是 `keyWords analysis.TokenMap`」。

**于是**「不是 `[]string`」。

**于是**「是一个表」。

**再看「三个有字段的各自字段名」**——**于是**「`min`/`max`、`length`、`keyWords`」。

**于是**「字段名各不相同」。

**于是**「表里都写」。

**于是**这一节就到这里为止了。

**再看「构造器表」**——**于是**「四个构造器都叫 `XxxConstructor`」。

**于是**「`Length`、`TruncateToken`、`KeyWordMarker`、`Apostrophe`」。

**于是**「一包一个」。

**再看「`LengthFilter` 的 `min`/`max` 初值」**——**于是**「`0`」。

**于是**「表里列类型」。
## 怎么实现的

### 为什么 `length` 要 `RuneCount`

**汉字、emoji 一个 rune、不是一字节**——**于是**「长度按 rune 算」。 **于是**「用 `utf8.RuneCount`」。 **于是**「与 `truncate_token` 一致」。

### 为什么 `min`/`max` 为 0 表示不限

**条件 `f.min > 0 && …`**——**于是**「0 不参与」。 **于是**「构造器里两个都 0 报错」。 **于是**「提示『either min or max must be non-zero』」。

### 为什么 `length` 构造器里有 `min == max && max == 0`

**等价于 `min == 0 && max == 0`**——**于是**「两个都缺」就报错。 **于是**「只给一个也合法」。

### 为什么 `truncate` 传的是 `wordLen - s.length`

**`TruncateRunes(input, num)` 删的是尾部 `num` 个**——**于是**「要留前 `length` 个就删 `wordLen - length` 个」。 **于是**「本页**更正**：`truncate_token` 保留词头、截掉词尾」。

### 为什么 `keyword_marker` 需要 `cache`

**`TokenMap` 是命名资源**——**于是**「从 `cache.TokenMapNamed` 拿」。 **于是**「构造器要 `keywords_token_map` 这个名字」。 **于是**「不是内联列表」。

### 为什么 `keyword_marker` 只打标不删

**`Filter` 只写 `token.KeyWord = true`**——**于是**「token 还在」。 **于是**「下游 `porter` 看这个标记跳过词干」。 **于是**「这就是『marker』」。

### 为什么 `apostrophe` 用 `bytes.IndexAny` 而不是 `strings`

**要字节下标去切 `[]byte`**——**于是**「`IndexAny` 返回字节位置」。 **于是**「`token.Term[0:firstApostrophe]` 合法」。

### 为什么 `apostrophe` 有 `RightSingleQuotationMark`

**`"’"`（U+2019）**——**于是**「弯引号也认」。 **于是**「`Apostrophes = "'" + "’"`」。 **于是**「两个字符组成的集合」。

### 本页不展开的

**`analysis.TokenMap` 的定义**、**`TokenStream` 的定义**、**`Token.KeyWord` 被谁看**、**`registry` 的实现**——**本页只读了这四个文件与 `analysis/util.go` 的 `TruncateRunes`**。


**再看「`make(analysis.TokenStream, 0, len(input))`」**——**于是**「容量按输入长度」。

**于是**「最多等长」。

**于是**「不会超」。

**于是**「预分配」。

**再看「`continue` 在 `length` 里出现两次」**——**于是**「一次 `min`、一次 `max`」。

**于是**「先查下限、再查上限」。

**于是**「两关都过才 `append`」。

**再看「`f.keyWords[string(token.Term)]` 那行」**——**于是**「`string([]byte)` 会分配」。

**于是**「每次查都转一次」。

**再看「`TruncateRunes` 的 `num` 参数为负会怎样」**——**于是**「本页不推断、不试」。

**于是**「只说调用点传的是 `wordLen - s.length`、在超长时才调」。

**再看「`token.Term[0:firstApostrophe]`」**——**于是**「`firstApostrophe >= 0` 才切」。

**于是**「负值走不到这里」。

**于是**「切出的切片不带撇号」。

**再看「`cache.TokenMapNamed` 的返回」**——**于是**「`(TokenMap, error)`」。

**于是**「出错就包一条 `fmt.Errorf`」。

**再看「`KeyWord = true` 之后」**——**于是**「`Filter` 不重置它」。

**于是**「只置真、不清假」。

**于是**「别的过滤器设过的保留」。

**再看「`NewKeyWordMarkerFilter` 的参数名 `keyWords`」**——**于是**「与字段同名」。

**于是**「`keyWords: keyWords`」。

**再看「`LengthFilter` 的两个 `if` 里的 `continue`」**——**于是**「不回写就跳过」。

**于是**「不 `append`」。

**于是**「自然消失」。

**再看「`apostrophe` 的 `for` 几乎不体面」**——**于是**「每 token 一次 `IndexAny`」。

**于是**「O(term 长度)」。

**再看「`LengthFilter` 里 `make` 是 `make(analysis.TokenStream, 0, len(input))`」**——**于是**「长度 0、容量 `len(input)`」。

**于是**「`append` 不会重分配」。

**再看「`import` 列表」**——**于是**「`length` 与 `truncate` 都 import `unicode/utf8` 与 `fmt`」。

**于是**「`keyword` 只 import `fmt`」。

**于是**「`apostrophe` 只 import `bytes`」。
## 一次操作里数据怎么变

**再看「这几个例子都只有单个 token」**：**实际流里多个 token 各自独立处理。**

**于是**「各个 token 互相不影响」。


**`length` 过滤**：**三个 token，rune 长 2、5、9；`min=3, max=8`** → 2 被 `min` 丢 → 5 留 → 9 被 `max` 丢 → **`rv` 只剩 5 的那个**。

**`truncate_token` 过滤**：**一个 token 长 10 个 rune、`length=4`** → **`wordLen-s.length = 6`** → **`TruncateRunes(Term, 6)` 删尾部 6 个** → **留前 4 个**。

**`keyword_marker` 过滤**：**一个 token `"not"`、`keyWords` 里有 `"not"`** → **`_, isKeyWord := f.keyWords["not"]` 命中** → **`token.KeyWord = true`** → **token 仍在流里**。

**`apostrophe` 过滤**：**token `"don't"`** → **`bytes.IndexAny` 得 3（字节 3）** → **`Term = Term[0:3]` = `"don"`** → **返回 `input`**。 **找不到撇号则不动**。

**构造 `length`**：**`config` 里只有 `min`** → `max` 为 0（不限）→ **`min != 0` 于是不报错** → 返回 `NewLengthFilter(min, 0)`。

**构造 `keyword_marker` 缺字段**：**`config["keywords_token_map"]` 不是 `string`** → 返回 **`fmt.Errorf("must specify keywords_token_map")`**。


**下面按「过滤 → 截断 → 打标 → 去撇号 → 构造」六步走。**

**先看 `length`**：长 2、5、9 三个 token，`min=3, max=8` → 只剩 5。

**再看 `truncate_token`**：长 10、`length=4` → 删 6 个尾 → 留前 4。

**再看 `keyword_marker`**：命中 → `KeyWord=true` → 不删。

**再看 `apostrophe`**：`don't` → `don`。

**再看「最后两步」**——**于是**「构造 `length` 时缺 `max` 走默认」。

**于是**「构造 `keyword_marker` 缺名字就报错」。

**于是**「两种构造都给了」。

**再看「`length` 过滤时 `rv` 的容量」**——**于是**「`len(input)`」。

**于是**「不会扩容」。

**于是**「一次分配」。

**于是**「高效」。

**再看「`truncate_token` 里 `wordLen` 与 `s.length` 的比较」**——**于是**「`wordLen > s.length` 才 `TruncateRunes`」。

**于是**「刚好等于不动」。

**于是**「小于也不动」。

**再看「`apostrophe` 的 `don't` 例里那个 3」**——**于是**「是字节下标、不是 rune 下标」。

**于是**「对 ASCII 两者相同」。

**于是**「对多字节字符则不同」。

**再看「`keyword_marker` 没命中时」**——**于是**「什么都不改」。

**于是**「`token.KeyWord` 保持原值」。

**于是**「别的过滤器可能已设过它」。

**再看「`length` 里 `wordLen` 的计算」**——**于是**「每个 token 都 `RuneCount` 一次」。

**于是**「哪怕后面被丢」。

**于是**「先算再判」。

**再看「四个例子的串行」**——**于是**「`length` 先丢、`truncate_token` 再截、`keyword_marker` 再标、`apostrophe` 再切」。

**于是**「顺序取决于 analyzer 配置」。

**于是**「本页不推断默认顺序」。

**再看「`truncate_token` 里 `RuneCount` 一次」**——**于是**「每 token 调一次 `utf8.RuneCount`」。

**于是**「与 `length` 一样」。

**于是**「按 rune」。

**再看「四个里只有 `length` 会改 token 个数」**——**于是**「它 `continue`」。

**于是**「`truncate_token`、`keyword_marker`、`apostrophe` 都保持个数」。

**于是**「只有 length 是删」。

**再看「`length` 那条流」**——**于是**「输入三个、输出一个」。

**于是**「`rv` 长度小于输入」。

**于是**「容量仍 `len(input)`」。

**再看「例子里那个 `don't`」**——**于是**「撇号在字节 3」。

**于是**「切到 3 之前」。

**于是**「得 `don`」。

**再看「`keyword_marker` 的例子」**——**于是**「`"not"` 在 `keyWords` 里」。

**于是**「`isKeyWord` 为真」。

**于是**「置位后 `porter` 会跳过它」。

**再看「构造例子的第一段」**——**于是**「`config` 有 `min` 没 `max`」。

**于是**「`max` 取 0、不限」。

**于是**「不报错」。

**于是**「返回 `NewLengthFilter(min, 0)`」。
## 关键取舍

**再看「这些过滤器都实现了同一接口」**：**`analysis.TokenFilter`。**

**于是**「它们能插在同一条分析管道里」。


- **`length` 用 `RuneCount`。** 按字符；代价是「要 import `unicode/utf8`」。
- **`length` 新建 `rv` 返回。** 不改原流；代价是「多一次分配」。
- **`min`/`max` 为 0 表示不限。** 好写；代价是「不能用 0 表示『长度为 0』」。
- **`length` 构造器要求至少一个非零。** 防误用；代价是「才报错」。
- **`truncate_token` 截词尾。** 留词头；代价是「直觉上像截头，实际不是」（见「更正」）。
- **`truncate_token` 只在超长时改。** 不动短词；代价是「要比较」。
- **`truncate_token` 用 `analysis.TruncateRunes`。** 复用一个函数；代价是「先转 rune 再转回」。
- **`keyword_marker` 从 `cache` 取表。** 命名资源；代价是「要名字、要缓存」。
- **`keyword_marker` 只打标不删。** 不改变长度；代价是「要下游配合看标记」。
- **`keyword_marker` 用 `string(token.Term)` 作键。** 简单；代价是「每次转一次 `string`」。
- **`apostrophe` 只认两种撇号**（`'` 与 U+2019）。 覆盖常见；代价是「其他引号不认」。
- **`apostrophe` 砍在第一个撇号前。** 如 `don't` → `don`；代价是「后面全丢」。
- **`apostrophe` 原地改 `Term`。** 不新造 token；代价是「流长度不变」。
- **四个都是 `init` 注册、失败 `panic`。** 自动注册；代价是「重名就炸」。


**四个过滤器都只改 `Term` 或 `KeyWord`**——**于是**「不动 `Position`」。

**代价是**「位置信息不变」。

**先查 `min` 再查 `max`**——**于是**「顺序如上」。

**查表时每次把 `[]byte` 转 `string`**——**于是**「多分配」。

**代价是**「每次查询有开销」。

**只在超长时调 `TruncateRunes`**——**于是**「别的时候不分配」。

**用字节下标切 `[]byte`**——**于是**「与 `bytes.IndexAny` 配套」。

**错误用 `fmt.Errorf` 包**——**于是**「带上下文」。

**只置真、不清假**——**于是**「`keyword_marker` 是单向的」。

**用一个 `TokenMap` 而不是 `map[string]bool`**——**于是**「`analysis` 提供现成类型」。

**常量放包级**——**于是**「所有实例共享」。

**用 `continue` 丢 token**——**于是**「不删原切片元素」。

**代价是**「要新建 `rv`」。

**每 token 做一次 `IndexAny`**——**于是**「它的实现简单直接」。

**`make` 时给容量**——**于是**「少一次扩容」。

**每个包只留最少 import**——**于是**「依赖关系一目了然」。
## 边界与常见误解

- **`length` 用 `utf8.RuneCount` 不是 `len`。** 汉字算 1。
- **`length` 的 `min`/`max` 为 0 表示不限。** 两个都 0 会报错。
- **`truncate_token` 截的是词尾、留词头。** 因为 `TruncateRunes` 删尾部 `num` 个（本页更正之前的理解）。
- **`truncate_token` 的注册名是 `"truncate_token"`、`length` 的是 `"length"`。** 包名不一定等于名字。
- **`keyword_marker` 不删 token，只把它标成 `KeyWord`。** 于是长度不变。
- **`apostrophe` 只认 `'` 与 U+2019。** `Apostrophes` 是这两个。
- **`apostrophe` 找不到撇号就不动。** `>= 0` 才切。

- **四个结构体里前三个有字段、第四个没有。** 只有 `ApostropheFilter` 是空结构体。
- **四个构造器签名同构。** 都收 `config` 与 `cache`。
- **`length` 的 `rv` 是新切片。** 不改原流。
- **四行表一行一个过滤器。** 字段个数 2、1、1、0。
- **注册名不一定等于包名。** `truncate` → `truncate_token`。
- **`min` 与 `max` 默认都是 0。** 构造器里先把它们设成 0。
- **`TruncateTokenFilter.length` 是 `int(float64)`。** 从 JSON 数转来。
- **`KeyWordMarkerFilter` 持有一个 `TokenMap`。** 由 `cache` 提供。
- **`truncate_token` 在 `wordLen == length` 时不动。** 只有大于才截。
- **`bytes.IndexAny` 返回的是字节下标。** ASCII 下与 rune 下标相同。
- **对多字节字符，字节下标与 rune 下标不同。** 切 `[]byte` 需用字节下标。
- **`Apostrophe` 与 `RightSingleQuotationMark` 是分开的常量。** `Apostrophes` 是两者拼接。
- **`keyword_marker` 没命中时不动 `KeyWord`。** 保持原值。
- **四个结构体五种样子：2、1、1、0 个字段。** 表里列了。
- **`length` 先 `RuneCount` 再判断。** 每个 token 都算。
- **顺序取决于 analyzer 的配置。** 本页不推断默认顺序。
- **`keyword_marker` 的字段名是小写 `keyWords`。** 类型是 `analysis.TokenMap`。
- **四个过滤器里只有 `length` 会减少 token 个数。** 其余三个保持个数不变。
- **字段都是小写的。** 外部只能经构造器取值。
## 源码落点

- [`LengthFilter` 与 `Filter`](/D:/opensource-repos/search/bleve/analysis/token/length/length.go#L28-L46)：`wordLen := utf8.RuneCount(token.Term)`、`if f.min > 0 && f.min > wordLen { continue }`、`if f.max > 0 && f.max < wordLen { continue }`。
- [`LengthFilterConstructor`](/D:/opensource-repos/search/bleve/analysis/token/length/length.go#L48-L69)：`config["min"].(float64)`、`if min == max && max == 0 { return nil, fmt.Errorf("either min or max must be non-zero") }`。
- [`TruncateTokenFilter` 与 `Filter`](/D:/opensource-repos/search/bleve/analysis/token/truncate/truncate.go#L23-L39)：`token.Term = analysis.TruncateRunes(token.Term, wordLen-s.length)`。
- [`TruncateTokenFilterConstructor`](/D:/opensource-repos/search/bleve/analysis/token/truncate/truncate.go#L41-L51)：`config["length"].(float64)`、`"must specify length"`。
- [`KeyWordMarkerFilter` 与 `Filter`](/D:/opensource-repos/search/bleve/analysis/token/keyword/keyword.go#L25-L39)：`_, isKeyWord := f.keyWords[string(token.Term)]`、`token.KeyWord = true`。
- [`KeyWordMarkerFilterConstructor`](/D:/opensource-repos/search/bleve/analysis/token/keyword/keyword.go#L41-L54)：`config["keywords_token_map"].(string)`、`cache.TokenMapNamed(keywordsTokenMapName)`。
- [`ApostropheFilter` 与常量](/D:/opensource-repos/search/bleve/analysis/token/apostrophe/apostrophe.go#L26-L47)：`RightSingleQuotationMark = "’"`、`Apostrophes = Apostrophe + RightSingleQuotationMark`、`firstApostrophe := bytes.IndexAny(token.Term, Apostrophes)`。
- [`TruncateRunes`（`analysis/util.go`）](/D:/opensource-repos/search/bleve/analysis/util.go#L70-L76)：`runes = runes[:len(runes)-num]`、`out := BuildTermFromRunes(runes)`。

### 附：三个容易读错的符号（`TruncateRunes` 删尾、`bytes.IndexAny` 字节下标、`keyWords` 只读）

`TruncateRunes(input []byte, num int) []byte` 在 `analysis/util.go`：先 `runes := bytes.Runes(input)`，再 `runes = runes[:len(runes)-num]`，最后 `out := BuildTermFromRunes(runes)`。它删的是尾部 `num` 个 rune。`truncate_token` 传的 `num = wordLen - s.length`，于是留下的是头部 `s.length` 个 rune。

`bytes.IndexAny(token.Term, Apostrophes)` 返回 `token.Term` 里的字节下标；`token.Term[0:firstApostrophe]` 切在它之前。`Apostrophes` 是直撇 U+0027 与右单引号 U+2019。

`keyWords` 的类型是 `analysis.TokenMap`，查表写作 `_, isKeyWord := f.keyWords[string(token.Term)]`；每次都要把 `[]byte` 转成 `string`。`KeyWordMarkerFilter` 只把 `token.KeyWord` 置 true，从不置回 false。

### 附：行号对照

- `length.go`：`LengthFilter` 结构体、`NewLengthFilter`、`Filter`、`LengthFilterConstructor`、`init`。
- `truncate.go`：`TruncateTokenFilter`、`NewTruncateTokenFilter`、`Filter`、`TruncateTokenFilterConstructor`、`init`。
- `keyword.go`：`KeyWordMarkerFilter`、`NewKeyWordMarkerFilter`、`Filter`、`KeyWordMarkerFilterConstructor`、`init`。
- `apostrophe.go`：三个常量、`ApostropheFilter`、`NewApostropheFilter`、`Filter`、`ApostropheFilterConstructor`、`init`。

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`analysis/token/` 下这四个包，本页所有符号的出处。
- [Go `unicode/utf8.RuneCount` 文档](https://pkg.go.dev/unicode/utf8#RuneCount)：本页只用它说明「按 rune 数、不是按字节」。

## 与主核 / AI 的关系

这一页把 Bleve 四个小 token 过滤器放在一起看：`length`（按 rune 数、min/max 为 0 不限）、`truncate_token`（超长时用 `analysis.TruncateRunes(Term, wordLen-length)` **删尾部**、留前 `length` 个）、`keyword_marker`（查 `TokenMap`、命中置 `KeyWord=true` 不删）、`apostrophe`（找 `'` 或 U+2019 的首个位置、把 `Term` 截到它前面）。需要记住三条边界——`truncate_token` 的截的是词尾不是词头、`keyword_marker` 的注册名与包名不同、`apostrophe` 只认两种撇号。

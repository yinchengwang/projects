---
project: bleve
feature: character-tokenizers-letter-whitespace-web
title: "三个基于字符判定或正则的分词器构造器：letter 用 unicode.IsLetter、whitespace 用自己写的 notSpace（取反 unicode.IsSpace）、web 把邮件/网址/@/# 四条正则用竖线拼成一条交给 exceptions tokenizer；前两个都只是给 character.NewCharacterTokenizer 换个 rune 判定函数、第三个用 unicode 分词器作兜底；三个都在 init 里注册、注册失败就 panic"
page_type: feature
schema_version: 2
refs:
  - path: analysis/tokenizer/letter/letter.go
    symbols: [Name, TokenizerConstructor, registry, RegisterTokenizer, character, NewCharacterTokenizer, unicode, IsLetter, Cache, Tokenizer]
  - path: analysis/tokenizer/whitespace/whitespace.go
    symbols: [Name, TokenizerConstructor, notSpace, IsSpace, NewCharacterTokenizer, RegisterTokenizer, Cache, Tokenizer]
  - path: analysis/tokenizer/web/web.go
    symbols: [Name, TokenizerConstructor, email, url, twitterHandle, twitterHashtag, exceptions, exceptionsRegexp, regexp, MustCompile, strings, Join, exception, NewExceptionsTokenizer, unicode, Cache, Tokenizer]
  - path: analysis/tokenizer/character/character.go
    symbols: [IsTokenRune, CharacterTokenizer, NewCharacterTokenizer, Tokenize, isTokenRun, DecodeRune, RuneError, Token, Term, Start, End, Position, Type, AlphaNumeric]
---

# 三个基于字符判定或正则的分词器构造器：letter 用 unicode.IsLetter、whitespace 用自己写的 notSpace（取反 unicode.IsSpace）、web 把邮件/网址/@/# 四条正则用竖线拼成一条交给 exceptions tokenizer；前两个都只是给 character.NewCharacterTokenizer 换个 rune 判定函数、第三个用 unicode 分词器作兜底；三个都在 init 里注册、注册失败就 panic

## 先讲个场景

要分词。**「按字母切」与「按空白切」看起来是两种不同的分词器**——**可它们只差一个「某个 rune 算不算 token 字符」的判定。** **另有一个「网页」分词器**要让邮件地址、网址、`@name`、`#tag` 不被拆开。 **三个文件都很短。**


要给文本分词，分词器可以按字母切、按空白切，也可以让网页里的特殊串不被拆开。

**这几种在 Bleve 里都是「分析链」的第一环**：输入字节进、token 流出来。

**下面三个文件各是一个这样的分词器**，都很短。

**这一页因此更像「读三种现成的分词器设定」**，而不是读一段算法。

**每一个都只写了几行**——**挑到这一页是因为它们恰好放在一起、又能互为对照。**

**到这里把场景说完**：**同一份文本，按字母切、按空白切、按网页规则切，得到的结果不一样。**

**于是**要有三种分词器可选。

**下面先看三个构造器各长什么样，再看它们的行为。**
## 一句话职责

**`letter`**：`TokenizerConstructor` 调 `character.NewCharacterTokenizer(unicode.IsLetter)`。 **`whitespace`**：同法传自己写的 `notSpace(r rune) bool { return !unicode.IsSpace(r) }`。 **`web`**：把 `email`、`url`、`twitterHandle`、`twitterHashtag` 四个正则串用 `|` 拼成一个 `exceptionsRegexp`，再 `exception.NewExceptionsTokenizer(exceptionsRegexp, remainingTokenizer)`，而 `remainingTokenizer` 是从 registry 拿的 `unicode` 分词器。 **三个都在 `init()` 里 `registry.RegisterTokenizer(Name, TokenizerConstructor)`，失败 `panic`。**

## 机制是什么

### 那个「底座」：`character.NewCharacterTokenizer(f IsTokenRune)`

**`IsTokenRune` 是 `func(r rune) bool`**——**一个「这个字符要不要当作 token 的一部分」的判定。 **`CharacterTokenizer` 只存这个函数。 **于是** `letter` 与 `whitespace` 的构造器都只有一行：**调那个底座、把判定函数传进去**。

**`Tokenize(input []byte)` 的流程**（本页只按读了的前半段说）：**先 `make(analysis.TokenStream, 0, 1024)`**、然后 `for currRune, size := utf8.DecodeRune(input[offset:]); currRune != utf8.RuneError; …` 逐 rune 走。 **「`isTokenRun(currRune)` 为真」→ `end = offset + size`**（把末位置往前推）；**为假 → 若 `end − start > 0` 就造一个 `Token { Term: input[start:end], Start: start, End: end, Position: count+1, Type: analysis.AlphaNumeric }`、`count++`、`start = offset + size`、`end = start`**。 **末尾若还 `end − start > 0`** 再收最后一个 token。

**于是**「一段连续的、判定为真的字符」就是一个 token。 **于是**「判定函数是什么」决定了「什么会被当成分隔」。

### `letter` 的构造器

```
const Name = "letter"
func TokenizerConstructor(config map[string]interface{}, cache *registry.Cache) (analysis.Tokenizer, error) {
    return character.NewCharacterTokenizer(unicode.IsLetter), nil
}
```

**传的是标准库的 `unicode.IsLetter`**、**返回 `nil` 错误**。 **于是**字母（含非拉丁字母）算 token 字符、其余都当分隔。 **「名字是 `letter`」**——**于是**注册表里以这个名字登记。

### `whitespace` 的构造器

```
const Name = "whitespace"
func TokenizerConstructor(config map[string]interface{}, cache *registry.Cache) (analysis.Tokenizer, error) {
    return character.NewCharacterTokenizer(notSpace), nil
}
func notSpace(r rune) bool { return !unicode.IsSpace(r) }
```

**判定函数叫 `notSpace`**——**它是 `!unicode.IsSpace(r)`**。 **于是**空白算分隔、**其它一律算 token 内容**（标点、数字、符号都不拆）。 **「于是 `letter` 与 `whitespace` 只差那个函数」**。

### `web` 的四条正则

```
var email = `(?:[a-z0-9!#$%&'*+/=?^_` + "`" + `{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_` + "`" + `{|}~-]+)*|`
var url = `(?i)\b((?:[a-z][\w-]+:(?:/{1,3}|[a-z0-9%])|www\d{0,3}[.]|[a-z0-9.\-]+[.][a-z]{2,4}/)(?:[^`
var twitterHandle = `@([a-zA-Z0-9_]){1,15}`
var twitterHashtag = `#([a-zA-Z0-9_])+`
```

**四条**：**邮件**（一个很长的正则、跨两行）、**网址**（带 `(?i)` 不区分大小写）、**`@` 加至多 15 个字母数字下划线**、**`#` 加一个或多个**。

**拼起来**：`var exceptions = []string{email, url, twitterHandle, twitterHashtag}` → `regexp.MustCompile(strings.Join(exceptions, "|"))` → `exceptionsRegexp`。 **于是**整条匹配「这四种之一」。 **「`MustCompile`」**——**于是**编译失败就在 init 时 panic。

### `web` 的构造器

```
func TokenizerConstructor(...) (analysis.Tokenizer, error) {
    remainingTokenizer, err := cache.TokenizerNamed(unicode.Name)
    if err != nil { return nil, err }
    return exception.NewExceptionsTokenizer(exceptionsRegexp, remainingTokenizer), nil
}
```

**先从 cache 拿 `unicode` 分词器**（找不到就返回错）——**然后交给 `exception.NewExceptionsTokenizer(正则, 兜底)`**。 **于是**匹配到「邮件/网址/@/#」的整段被保留为一个 token、**其余部分交给 `unicode` 分词器**。

### 三个 `init()`

```
func init() {
    err := registry.RegisterTokenizer(Name, TokenizerConstructor)
    if err != nil { panic(err) }
}
```

**每个文件都有一个**——**于是**导入这个包就把它登记进 registry。 **「失败就 panic」**——**于是**注册不上是导入时的错。

<figure class="wiki-viz" data-viz="bleve-f26-character-tokenizers" data-kind="flow-chart" data-title="三个字符类 tokenizer：都由同一个底座造"></figure>

<figure class="wiki-viz" data-viz="bleve-f26-tokenize-loop" data-kind="matrix-grid" data-title="CharacterTokenizer 的 Tokenize：一段连续的「算」字就是一个 token"></figure>

## 数据结构长什么样

### 三个构造器的签名一样

**`func(config map[string]interface{}, cache *registry.Cache) (analysis.Tokenizer, error)`**——**三个都忽略 `config`**、**`letter` 与 `whitespace` 连 `cache` 都不用**。 **`web` 用 `cache` 取 `unicode` 分词器。**

### `CharacterTokenizer` 只有一个字段

**`isTokenRun IsTokenRune`**——**一个函数**。 **于是**它是个「带一个判定函数的结构体」。

### `Token` 的五个字段（底座造的那个）

**`Term`（字节切片）、`Start`、`End`、`Position`、`Type`**——**`Position` 从 1 开始（`count+1`）**。 **`Type` 固定是 `analysis.AlphaNumeric`。**

### `web` 的包级变量

**四个正则串 + `exceptions` 切片 + `exceptionsRegexp`**——**全部在包级 `var`**。 **于是**正则只编译一次（包初始化时）。


**三个构造器都忽略 `config`**——**于是**它们没有可调参数。

**`letter` 与 `whitespace` 连 `cache` 都不读**——**于是**它们不依赖别的组件。

**`web` 要读 `cache`**——**于是**它必须在 registry 里有 `unicode` 分词器。

**底座的 `Token` 里 `Position` 是「第几个 token」**——**于是**它是从 1 开始的。

**三个构造器的返回类型一样**：**一个接口 `analysis.Tokenizer` 与一个 `error`。**

**`web` 那个 `exceptionsRegexp` 是包级变量**——**于是**每次构造不会重新编译它。

**那个 `CharacterTokenizer` 结构体只有一个字段**——**于是**它的实例很轻。

**那个 `Token` 里没有原串的拷贝**——**`Term` 是 `input` 的一段切片。**

**于是三个文件都是「写配置」为主**：**一个常量名、一个构造器、一个 init。**

**`letter` 与 `whitespace` 的构造器体只有一行**，**`web` 稍多一点（取缓存 + 建分词器）。**

**下面看它们的「值」怎么流动**。

**它们三个共同的形状就是「一个小文件、一个构造器、一个 init」。**

**那个 `Name` 常量各不同**：**`letter`、`whitespace`、`web`**。

**那个 registry 的注册表是一个「名字到构造器」的映射**——**于是**名字不能重复。

**`cache` 是个「按名字找组件」的容器**——**于是** `web` 用它找 `unicode` 分词器。

**这三个包都只有一百行以内**——**于是**下面读起来很快。

**它们的名字也是注册表里的键**：**外部按 `"letter"`、`"whitespace"`、`"web"` 取用。**

**那个 `IsTokenRune` 类型是 `func(rune) bool`**——**于是**标准库的 `unicode.IsLetter` 正好能当它用。

**到这里三个结构都讲清了**：**一个字判定函数型、一个只存它的结构体、一个四字段正则集。**

**还有那个初始化顺序**：**`letter` 与 `whitespace` 依赖 `case` 包的 `character`**，**`web` 依赖 `unicode` 与 `exception`。**

**读完这一节**：**三个包共有的就是「构造器 + init」这个形状。**

**没有额外的类型**：**`letter`、`whitespace`、`web` 都没有定义自己的结构体**，**全都用别人提供的。**

**大小上，一个 `CharacterTokenizer` 只有一个函数字段**——**于是**在堆上只需放进一个函数指针。

**`exceptionsRegexp` 是一枚已编译的正则**——**于是** `web` 的分词器同时持有正则与兜底分词器。

**那个 `IsTokenRune` 类型可以在别处自定义**——**于是**第三个字符分词器只要再写一个满足它的函数。
## 怎么实现的

### 为什么 `letter` 与 `whitespace` 只写一行

**逻辑在底座里**、只把「判定」参数化——**于是**新分词器只写一个 `func(r rune) bool`。 **于是**代码很短。

### 为什么 `web` 要「兜底分词器」

**正则只能认出那四种**——**剩下的内容还得切**。 **于是**把 `unicode` 分词器当 `remainingTokenizer` 交给 exceptions 分词器。

### 为什么 `web` 用 `MustCompile`

**正则串是常量**、编译失败只能是程序错误——**于是**让它 panic 在启动时暴露。 **于是**运行期不必再判断。

### 本页不展开的

**`exception.NewExceptionsTokenizer` 的实现**（本页只按「整段保留、其余交兜底」说）、**`unicode` 分词器**、**registry 如何按名字找**——**本页都没读。**


**先说为什么底座能把两个判定函数复用成两个分词器。**

**再说 `web` 为什么不能只用底座**：**它的两条规则（整段保留与兜底切分）不是「按字符判定」能表达的。**

**最后说 `init()` 里为什么直接 `panic`。**

**再补一句**：**`letter` 用 `unicode.IsLetter` 而不是「ASCII 字母」**——**于是**非拉丁字母也算。

**而 `whitespace` 的 `notSpace` 用的是 `!unicode.IsSpace`**——**于是**各种空白（含全角空格）都算分隔。

**再说那个「为什么 web 要自己拼正则」**：**它的规则是「整段匹配」而不是「逐字符判定」**，**底座的那套做不到。**

**还有一个问题：那个 `count` 是从零起还是从一起**——**本页按 `Position: count + 1` 说它从 1 起。**

**`Start` 与 `End` 都是字节偏移**——**于是**它们不是「第几个 rune」。

**这一段还提一句**：**几个实现都只依赖 `analysis` 与 `registry` 两个包**——**于是**它们之间没有互相依赖。

**`web` 还依赖 `exception` 与 `unicode` 分词器**——**于是**它比另两个多两个依赖。

**它们的 repo 都在 `analysis/tokenizer` 下**，**各是一个子包**——**于是**导入哪个包就注册哪个名字。

**没有导入就 `registered` 里没有**——**于是**用名字取会失败。

**还有一个细节**：**`letter` 与 `whitespace` 构造器不判 `config` 是否为 nil**——**本页只说它们没用它。**

**`web` 也没用 `config`。**
## 一次操作里数据怎么变

**`letter` 对一个输入**：连续的字母连起来成为一个 token、数字/标点/空白作为分隔。 **空输入** → 底层循环一次不进 → 空 token 流。

**`whitespace` 对 `"a b"`**：`a` 一个 token、`b` 一个 token。 **对 `"a-b c"`**：`a-b` 是一个 token（因为 `-` 不是空白）。

**`web` 对 `"@alice https://x.com"`**：`@alice` 匹配 `twitterHandle`、整段一个 token；网址整段一个 token；其余部分交给 `unicode`。

**导入 `letter` 包**：`init()` 调 `RegisterTokenizer("letter", …)`；失败 → `panic`。


**下面按几种输入，看每种分词器给出什么样的 token。**

**先看 `letter`**：输入 `ab1 cd`、连续字母 `ab` 一个 token、`1` 与空格分隔、`cd` 又成一个。

**再看 `whitespace`**：同样的输入 `ab1 cd`，`ab1` 是一个 token、`cd` 是一个。

**再看 `web`**：输入里若有网址，整个网址是一个 token；没有就全交给 `unicode`。

**另一种输入**：**全是空白**——**`letter` 与 `whitespace` 都不产出 token。** **`web` 交给 `unicode`、也大概是空。**

**输入里只有数字**：**`letter` 一个都不给**、**`whitespace` 整段是一个 token。**

**输入里有 `@ab`**：**`web` 的 `twitterHandle` 匹配到它、整段保留。** **而 `letter` 会把它拆成 `ab`**。

**以上都是按代码推出来的、没有运行过。**

**再看另一种输入 `a@b.c`**：**`web` 的 email 正则匹配它、整段保留**；**而 `letter` 会切成 `a`、`b`、`c` 三段（`@` 与 `.` 不算字母）。**

**输入里有 `#tag`**：**`web` 的 `twitterHashtag` 匹配它、整段保留。**

**输入里只有 `@`**：**`twitterHandle` 要求至少一个字符、于是不匹配。**

**还有一点**：**`letter` 与 `whitespace` 都返回 `nil` 错误**，因为不读 cache。

**`web` 的错误只可能来自 `cache.TokenizerNamed`**（找不到）。**

**于是**「找不到兜底分词器」是 `web` 唯一会返回的错误。

**若被 `web` 的 `email` 匹配到一段用户名带点号的邮箱**——**于是**它整体作为 token。

**若那个正则匹配到半个词**——**本页不细推**，只说匹配的段保留。

**若输入是空串**——**三种分词器都给空流。**

**最后再说一遍 `letter` 与 `whitespace` 的差别**：**前者按「是不是字母」分、后者按「是不是空白」分。**

**于是同一段文本、两种切法。**

**三段描写的结论是**：**换判定函数即换分词。**

**`web` 的例外在于「整段匹配」。**

**再看「`letter` 对含空格的输入」**——**于是**空格两侧的字母各自成 token。

**而 `whitespace` 去掉空格后、一段连续的字符仍是一个 token。**

**也就是，`letter` 只给字母、`whitespace` 按空白把整段留下。**
## 关键取舍

- **判定函数参数化。** 换分词只写一个函数；代价是「底座复杂度收口在 character 包」。
- **`letter` 用 `unicode.IsLetter`。** 含非拉丁字母；代价是「数字不算 token 字符」。
- **`whitespace` 用取反的 `IsSpace`。** 只按空白切；代价是「标点与数字都留在 token 里」。
- **`web` 把四种模式拼成一条正则。** 一个正则一次匹配；代价是「一条长正则难读、难调」。
- **`web` 用 `MustCompile`。** 启动时暴露错误；代价是「运行期不能恢复」。
- **`web` 把 `unicode` 当兜底。** 其余内容仍会被切；代价是「多一次 cache 查找」。
- **三个都在 `init()` 里注册。** 导入即生效；代价是「不能重复注册」。
- **注册失败 `panic`。**** 立即暴露；代价是「导入方没法优雅处理」。**
- **`config` 被忽略。** 三个都不可配置；代价是「想改参数得另写分词器」。


**这些取舍加在一起看**：**三个分词器都很薄、逻辑都在别处**。

**`letter` 与 `whitespace` 两行搞定**，`web` 也只是拼一条正则。

**于是这个文件的代码量几乎等于「配置」**。

**还有一个点**：**`web` 把四条正则拼成一条**——**于是**一条正则的编译可能很慢、但不常做。

**而 `letter` 与 `whitespace` 没有正则**——**于是**它们只靠一个字符判定。

**最后一句**：**三个分词器的参数全部写死**——**于是**要调得另建自己的构造器。

**但它们已经能覆盖「按字母」「按空白」「网页」三种常见场景。**

**`Start`/`End` 用字节偏移**——**于是**切片 `input[start:end]` 直接合法。

**而 `Position` 用序号**——**于是**它与字节偏移是两种量。
## 边界与常见误解

- **`letter` 与 `whitespace` 用的是同一个底座。** 只换判定函数。
- **`whitespace` 的分隔只是空白。** 标点、数字留在 token 里。
- **`web` 用 `regexp.MustCompile`。** 正则写错在 init 就 panic。
- **`web` 的 `@` 最多 15 个字符。** `twitterHandle` 的 `{1,15}`。
- **`letter` 与 `whitespace` 不读 `cache`。** 只有 `web` 读。****
- **`Position` 从 1 开始。** `count + 1`。

- **`letter` 对 `ab1 cd` 给出两个 token。** `1` 不算字母。
- **`whitespace` 对 `ab1 cd` 也给出两个。** 但切法不同（`ab1`）。
- **`web` 只在匹配四条正则时整段保留。** 其余照常切。
- **只有数字的输入**：`letter` 不给 token。
- **`@ab` 在 `web` 里整段保留。** 在 `letter` 里被拆。
- **`Term` 是指向输入的一段切片。** 不是拷贝。
- **`@` 单独出现不匹配。** 至少要一个字符。
- **`a@b.c` 在 `web` 是整段。** 在 `letter` 是三段。
- **以上为静态推断。** 未编译运行。
- **`web` 唯一可能返回错的来源是 cache。** 找不到就错。
- **`letter` 与 `whitespace` 永不失败。** 返回 nil 错误。**
- **空输入给空流。** 三种都一样。
- **标准库的 `IsLetter` 正好满足那个函数类型。** 不必包一层。**
- **两个的分隔不同。** 字母与非字母、空白与非空白。
- **同一段文本切法不同。** 这是三种分词器并存的理由。
- **三个包都没有自定义结构体。** 全部用现成的。
- **`web` 的例外是整段匹配。** 不是逐字符。
- **`letter` 遇空白就分界。** 两侧各成 token。
- **`whitespace` 只按空白切。** 去空白后一段仍是一个。**
## 源码落点

- [`letter` 的 `Name` 与构造器](/D:/opensource-repos/search/bleve/analysis/tokenizer/letter/letter.go#L21-L26)：`const Name = "letter"`、`return character.NewCharacterTokenizer(unicode.IsLetter), nil`。
- [`whitespace` 的构造器与 `notSpace`](/D:/opensource-repos/search/bleve/analysis/tokenizer/whitespace/whitespace.go#L21-L27)：`NewCharacterTokenizer(notSpace)`、`func notSpace(r rune) bool { return !unicode.IsSpace(r) }`。
- [`web` 的四条正则与 `exceptionsRegexp`](/D:/opensource-repos/search/bleve/analysis/tokenizer/web/web.go#L21-L26)：`twitterHandle = `@([a-zA-Z0-9_]){1,15}``、`twitterHashtag = `#([a-zA-Z0-9_])+``、`regexp.MustCompile(strings.Join(exceptions, "|"))`。
- [`web` 的构造器：cache 取 unicode 分词器、交 exceptions](/D:/opensource-repos/search/bleve/analysis/tokenizer/web/web.go#L28-L34)：`remainingTokenizer, err := cache.TokenizerNamed(unicode.Name)`、`return exception.NewExceptionsTokenizer(exceptionsRegexp, remainingTokenizer), nil`。
- [三个 `init` 里的注册](/D:/opensource-repos/search/bleve/analysis/tokenizer/letter/letter.go#L28-L33)：`err := registry.RegisterTokenizer(Name, TokenizerConstructor); if err != nil { panic(err) }`。
- [`CharacterTokenizer` 的结构、构造与 `Tokenize` 的前半](/D:/opensource-repos/search/bleve/analysis/tokenizer/character/character.go#L22-L64)：`type IsTokenRune func(r rune) bool`、`isTokenRun IsTokenRune`、`utf8.DecodeRune`、`Token{Term: input[start:end], Start: start, End: end, Position: count + 1, Type: analysis.AlphaNumeric}`。

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`analysis/tokenizer/{letter,whitespace,web,character}/*.go`，本页所有符号的出处。
- [Go 标准库 `unicode` 包](https://pkg.go.dev/unicode)：本页只用它确认 `IsLetter` 与 `IsSpace` 的语义。

## 与主核 / AI 的关系

这一页是 Bleve 三个分词器构造器：`letter` 与 `whitespace` 都是给同一个 `CharacterTokenizer` 底座换一个 rune 判定函数（`unicode.IsLetter` 与取反的 `unicode.IsSpace`）；`web` 则把四条正则拼成一条、与 `unicode` 分词器一起交给 exceptions tokenizer。需要记住三条边界——`whitespace` 只按空白切（标点数字都留在 token 里）、`web` 的 `@` 最多 15 个字符、以及三个都在 `init` 里注册、失败就 `panic`。

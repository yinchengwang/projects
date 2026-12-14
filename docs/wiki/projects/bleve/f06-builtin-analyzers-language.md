---
project: bleve
feature: builtin-analyzers-language
title: 内置分析器与语言包：注册表里的过滤器组合
page_type: feature
schema_version: 2
refs:
  - path: registry/analyzer.go
    symbols: [RegisterAnalyzer, AnalyzerBuild, AnalyzerNamed, AnalyzerConstructor, AnalyzerTypesAndInstances]
  - path: registry/registry.go
    symbols: [Cache, NewCache, typeFromConfig]
  - path: analysis/analyzer/standard/standard.go
    symbols: [AnalyzerConstructor, Name]
  - path: analysis/analyzer/keyword/keyword.go
    symbols: [AnalyzerConstructor, Name]
  - path: analysis/lang/en/analyzer_en.go
    symbols: [AnalyzerConstructor, AnalyzerName]
  - path: analysis/lang/fr/analyzer_fr.go
    symbols: [AnalyzerConstructor, AnalyzerName]
  - path: analysis/lang/fa/analyzer_fa.go
    symbols: [AnalyzerConstructor, AnalyzerName]
  - path: analysis/lang/cjk/analyzer_cjk.go
    symbols: [AnalyzerConstructor, AnalyzerName]
  - path: analysis/analyzer/custom/custom.go
    symbols: [AnalyzerConstructor, getTokenFilters, Name]
---

# 内置分析器与语言包：注册表里的过滤器组合

## 先讲个场景

你打开 Bleve 的文档，看到一长串分析器名字：`standard`、`keyword`、`simple`、`web`、`en`、`fr`、`de`、`ar`、`fa`、`cjk`、`ckb`、`hi`……二十多个。第一反应是「每个语言都有一套独立实现，工作量大得惊人」。但当你点开 `analyzer_en.go`、`analyzer_fr.go`、`analyzer_cjk.go`，发现每个文件都不到 80 行，而且结构几乎一模一样：取几个 tokenizer 与 filter，按特定顺序塞进 `analysis.DefaultAnalyzer` 的切片，返回。

真相是：**语言包不是算法实现，而是过滤器组合配方**。`en` 的波特词干、`fr` 的轻词干与省音、`de` 的词干、`ar` 的阿拉伯语归一，这些算法各自实现在一个 token filter 里；语言包只是在 `AnalyzerConstructor` 里把它们按该语言的正确顺序拼起来。真正需要写核心算法的是「新增一种过滤器」，而新增一种语言通常只是「换一组现成过滤器的组合」。注册表（`registry`）让这种组合可以按需构造与缓存，未用到的语言包不会付出构造成本。

但组合不是随便拼的：过滤器的顺序会改变结果。`fr` 把 lowercase 放在 elision（省音）之前，`fa` 把零宽非连接符过滤放在 CharFilter 段而不是 TokenFilter 段，`en` 在所有步骤之后才做词干化。顺序错了，词形就对不上。这一页把注册表机制、语言包的组合模式、以及「名字拼错在哪一步暴露」讲清楚。

## 一句话职责

`registry` 用全局 map 把分析器、tokenizer、token filter、char filter 的名字映射到构造函数，各内置分析器与语言包在 `init()` 里 `RegisterAnalyzer` 注册；构造时 `AnalyzerBuild` 按名字查表调 constructor，从 cache 里取所需组件拼成 `DefaultAnalyzer`，名字未注册则返回 `no analyzer with name or type ... registered`。

## 机制是什么

### 注册表是一个名字到构造函数的 map

`registry/analyzer.go` 里 `AnalyzerRegistry map[string]AnalyzerConstructor` 是全局注册表，`RegisterAnalyzer(name, constructor)` 往里写，重名返回 `attempted to register duplicate analyzer named ...`。`AnalyzerConstructor` 的类型是 `func(config map[string]interface{}, cache *Cache) (analysis.Analyzer, error)`——它不直接持有分析器实例，而是「给你配置与缓存，你造一个」。这种延迟构造让注册表只存配方，不存成品。

### 缓存把构造结果复用起来

`AnalyzerCache.AnalyzerNamed(name, cache)` 走 `ItemNamed(name, cache, AnalyzerBuild)`：先看缓存里有没有该名字的实例，没有就调 `AnalyzerBuild` 构造并缓存。`DefineAnalyzer(name, typ, config, cache)` 则用 `DefineItem` 按 typ 查构造函数、用 config 构造、按 name 存——这是用户自定义分析器的入口。`AnalyzerTypesAndInstances` 遍历整个注册表，用空配置试构造：能成功的列为 instance（预置可直接用），失败的列为 type（需要参数）。

### 所有组件共用一张 Cache

`registry/registry.go` 的 `Cache` 结构同时持有 `Analyzers`、`CharFilters`、`Tokenizers`、`TokenFilters`、`TokenMaps`、`DateTimeParsers`、`Highlighters` 等十张子缓存。分析器构造函数从 cache 里取 tokenizer 与 filter，走的正是这些子缓存的 `Named` 方法。所以一个分析器的构造是「消费其他已注册组件」的过程：组件 themselves 也走「注册 → 按需构造 → 缓存」的同一套机制。整条链是统一的惰性组合系统。

### 语言包只是过滤器组合配方

`en.AnalyzerConstructor` 取 unicode tokenizer 与四个 filter（所有格、lowercase、英文停用词、porter 词干），按顺序拼成 `TokenFilters` 切片。`fr.AnalyzerConstructor` 取 unicode tokenizer 与四个 filter（lowercase、省音 elision、法文停用词、轻词干）。`cjk.AnalyzerConstructor` 取 unicode tokenizer 与三个 filter（宽度、lowercase、bigram）。三个语言包的代码结构完全相同，只是取的 filter 不同。新增语言 = 写一个新 filter（若现成没有）+ 拼一个 constructor 并注册。

### fa 的 CharFilter 与跨语言复用

`fa.AnalyzerConstructor` 是少数在 CharFilter 段有内容的：`CharFilters: [zerowidthnonjoiner]` 先清掉零宽非连接符，再用 unicode tokenizer 切分，TokenFilters 里依次是 lowercase、阿拉伯语归一（`ar.NormalizeName`）、波斯语归一（`fa.NormalizeName`）、波斯语停用词。这里有两个值得注意的设计：其一，字符级清理放在分词前，因为它要处理的是原始字节里的不可见字符；其二，波斯语复用了阿拉伯语归一化 filter——两种语言共享一部分文本处理逻辑，语言包通过组合实现复用，而不是复制算法。

### 未注册名字在建索引阶段暴露

`AnalyzerBuild` 里 `cons, registered := analyzers[name]`，`!registered` 返回 `no analyzer with name or type '%s' registered`。`AnalyzerConstructor` 内部若取一个未注册的 filter，`cache.TokenFilterNamed(...)` 同样返回错误，进而让整个分析器构造失败。这些错误都在 `mapping` 层给字段绑定分析器时、或首次建索引时暴露——因为分析器是按需构造的。这就是「拼写错的分析器名为什么在建索引阶段才报出来」的答案：注册期只登记构造函数，不验证依赖。

<figure class="wiki-viz" data-viz="bleve-lang-registry-layers" data-kind="arch-layers" data-title="分析器注册表到语言包到具体过滤器的分层：新增语言为什么只注册不写核心"></figure>

## 数据结构长什么样

### 注册表的四类组件

`registry` 为分析链的四类组件各维护一张全局注册表：`charFilters`、`tokenizers`、`tokenFilters`、`analyzers`（还有 tokenMaps、dateTimeParsers 等）。每张表是 `map[string]XxxConstructor`。一个分析器构造函数通过 `cache.TokenizerNamed(name)`、`cache.TokenFilterNamed(name)`、`cache.CharFilterNamed(name)` 消费其他三类。四类组件共享同一套「名字 → constructor」抽象，这是组合系统能成立的基础。

### 分析器构造函数的固定形态

```go
func AnalyzerConstructor(config map[string]interface{}, cache *registry.Cache) (analysis.Analyzer, error) {
    tokenizer, err := cache.TokenizerNamed(unicode.Name)
    if err != nil { return nil, err }
    // ... 依次取各 filter ...
    rv := analysis.DefaultAnalyzer{
        Tokenizer: tokenizer,
        TokenFilters: []analysis.TokenFilter{f1, f2, f3},
    }
    return &rv, nil
}
```

每个语言包的 constructor 都是这个模板的变体：取组件、检查每个 error、拼 `DefaultAnalyzer`。`init()` 里调用 `RegisterAnalyzer(Name, AnalyzerConstructor)`，重名 panic。这套同构让语言包极易复制粘贴——好处是新增语言成本低，坏处是错误处理和顺序全靠复制时不出错。

### 各语言能力对照

| 分析器 | CharFilter | Tokenizer | TokenFilters（按顺序） |
|---|---|---|---|
| `standard` | 无 | unicode | lowercase, 英文停用词 |
| `keyword` | 无 | single | 无 |
| `en` | 无 | unicode | 所有格, lowercase, 英文停用词, porter 词干 |
| `fr` | 无 | unicode | lowercase, elision 省音, 法文停用词, light 词干 |
| `cjk` | 无 | unicode | width, lowercase, bigram |
| `fa` | zerowidthnonjoiner | unicode | lowercase, 阿拉伯语归一, 波斯语归一, 波斯语停用词 |
| `ar` | 视具体实现 | unicode | 阿拉伯语归一等 |

这张表说明「语言包能力不一致」是设计事实：standard 不词干化、en 才词干化、cjk 用 bigram 而不是词干、fa 有字符级预处理。跨语言检索必须分别配置，不能指望一个分析器适配所有语言。

<figure class="wiki-viz" data-viz="bleve-lang-capability-matrix" data-kind="matrix-grid" data-title="各语言分析器的大小写与词干与停用词支持矩阵：跨语言检索为什么要分别配置"></figure>

矩阵的每一行都是一次显式取舍。`en` 选择 porter 词干，是因为英语有丰富的屈折变化（run/running/ran），词干化能把它们归一到同一词项；`fr` 用更温和的 light 词干，避免法语复杂形态被过度削减；`cjk` 完全放弃词干，改用 bigram，因为中日韩文本没有空格也没有屈折，切分本身就是主要问题；`fa` 把力气花在字符级清理与文字归一上，因为波斯文与阿拉伯文的书写变体（零宽字符、yeh 与 keheh 的区分）才是检索障碍。这些差异意味着一个多语言字段无法靠单一分析器通吃——要么按语言拆字段，要么用 custom 分析器拼一个折中组合，而后者往往在两侧语言上都得不到最优。

### custom 分析器的配置驱动路径

`analysis/analyzer/custom/custom.go` 的 `CustomAnalyzerConstructor` 从 config map 里读 `tokenizer`、`char_filter`、`token_filter` 等字段，`getTokenFilters` 把名字列表逐个解析成 filter 实例，拼成 `DefaultAnalyzer`。这是用户自定义分析器的路径——它不写代码，只在配置里指定组件名与顺序。与语言包的「构造函数里硬编码组合」相比，custom 把组合下沉到配置，代价是错误只能在运行时发现。

<figure class="wiki-viz" data-viz="bleve-lang-register-fail" data-kind="flow-chart" data-title="分析器名字未注册时的构造失败分支：查注册表失败就返回错误，拼写错的分析器名为什么在建索引阶段暴露"></figure>

## 怎么实现的

### 第一步：init 注册

每个语言包文件末尾都有 `func init() { err := registry.RegisterAnalyzer(AnalyzerName, AnalyzerConstructor); if err != nil { panic(err) } }`。Go 的 init 在包首次被 import 时执行，所以「哪些分析器可用」取决于编译进二进制的包——通常由一个聚合 import 文件把全部语言包 import 进来触发注册。重名注册直接 panic，这是对开发者的硬约束，不是运行时错误。

### 第二步：类型区分 type 与 instance

`AnalyzerTypesAndInstances` 用 `emptyConfig` 与 `emptyCache` 试构造每个注册项：构造成功的（如 standard、keyword 这类零配置可用的）进 instances；失败的（如 custom 需要 type 等参数的）进 types。这个区分让配置界面能展示「哪些名字可直接填、哪些需要额外参数」。它试构造用的空 cache 意味着依赖其他组件的构造函数可能在这里失败——所以这个分类并不精确，但足够做 UI 提示。

### 第三步：按需构造与缓存

`AnalyzerNamed(name)` 首次调用时 `AnalyzerBuild` 构造并缓存，之后命中缓存直接返回。这意味着语言包的构造成本只在首次使用时支付。若一个索引用了 en 与 fr 两个字段，两个分析器各构造一次，共享同一批底层 filter（filter 也各自缓存）。这套惰性缓存让二十多个内置分析器不会在启动时全部实例化。

### 第四步：错误沿构造链向上传播

分析器构造中任何一步 `Named` 失败都 `return nil, err`；`AnalyzerBuild` 用 `fmt.Errorf("error building analyzer: %v", err)` 包装；`AnalyzerNamed` 直接返回。`mapping` 层绑定分析器时拿到这个错误，最终在建索引时暴露。所以「分析器名拼错」与「分析器依赖的 filter 没注册」两类错误都沿同一条链浮上来，文案不同但路径一致。

### 第五步：语言包的过滤顺序为何重要

`fr` 把 lowercase 放在 elision 之前：省音过滤（去掉 l'、d' 之类的缩合）通常在小写文本上匹配更稳。`en` 把词干化放最后：先去所有格、转小写、去停用词，剩下的词才做 porter——否则词干化可能把停用词变成非停用词形态。`fa` 把阿拉伯语归一放在波斯语归一之前：两种归一有重叠，顺序决定最终词形。这些顺序都是语言 specialists 调出来的，换序会改变检索行为。

### 第六步：语言包之间如何复用过滤器

`fa` 复用 `ar.NormalizeName` 是语言包复用的典型：阿拉伯语归一化 filter 实现在 `analysis/lang/ar` 包里，波斯语分析器直接从 cache 按名字取。因为注册表是全局的，只要 ar 包被 import，它的 filter 就可用。这种跨语言复用避免了重复实现，也意味着「ar 包没被 import」会让 fa 构造失败——依赖是隐式的，靠 import 图保证。

### 第七步：聚合 import 保证注册齐全

Bleve 通常在主包或 plugin 包里集中 import 所有分析器/过滤器包，触发它们的 init。使用方若只 import 核心包，可能发现 `standard` 都没注册——因为 standard 在 `analysis/analyzer/standard` 包里，不 import 就不会注册。这是全局注册表模式的典型陷阱：可用性依赖 import 图，不在类型系统里。

这种「注册即可用、不注册即缺失」的模式还带来一个测试上的便利：每个语言包可以单独 import 并测自己的分析器，不必构造整个 Bleve。实际上 `analyzer_en_test.go`、`analyzer_fr_test.go` 等测试文件都是只 import 自己的包与 registry，构造一个空 Cache 就调 `AnalyzerNamed(AnalyzerName)` 验证词项序列。这验证了「语言包自包含」的设计目标——它只依赖 registry 与几个通用 filter 包，不依赖索引层或查询层。反过来说，若一个语言包依赖了另一个语言包的 filter（如 fa 依赖 ar），测试时就必须把被依赖的包也 import 进来，否则构造会因缺少 filter 而失败——这条隐式依赖在测试里也必须显式处理。

### 第八步：定义自定义分析器的路径

`DefineAnalyzer(name, typ, config, cache)` 是用户扩展的入口：它走 `DefineItem(name, typ, config, cache)`，先按 typ 在注册表里找 constructor，再用 config 构造，最后按 name 存入缓存。这与 `AnalyzerNamed` 的区别在于——后者按「已有名字」取，前者按「类型名 + 用户给定名字」造一个新实例。映射配置里那段 `custom_analysis` JSON 就是靠这条路径把用户定义的分析器装进索引的：声明 type=custom、tokenizer、char_filter、token_filter 列表，`CustomAnalyzerConstructor` 从 config 里逐项解析并拼装。整条扩展路径仍然复用同一套注册表与缓存，没有第二套机制。

## 一次操作里数据怎么变

以「首次给字段绑定 `en` 分析器并写入一篇文档」为例：

| 步 | 动作 | registry 状态 | cache 状态 |
|---|---|---|---|
| 0 | 程序启动，import 语言包 | analyzers 含 en/fr/… | 空 |
| 1 | 字段映射要 en | 不变 | Analyzers 空 |
| 2 | `AnalyzerNamed("en")` | 查表命中 | 未命中，触发构造 |
| 3 | 构造 en | 取 4 个 filter | 各 filter 惰性构造并缓存 |
| 4 | en 实例入缓存 | 不变 | Analyzers 含 en |
| 5 | 文档写入 | 不变 | en 复用，Analyze 产出 token |

若第 2 步的名字拼成 `"inglish"`：查 `analyzers["inglish"]` 未命中，`AnalyzerBuild` 返回 `no analyzer with name or type 'inglish' registered`，绑定字段时拿到错误——这就是「拼写错在建索引阶段暴露」的完整路径。

缓存的命中/未命中贯穿整个过程：第 2 步未命中触发构造，第 4 步写入缓存，之后的每个文档写入都命中缓存、跳过构造。这意味着分析器的构造成本按「分析器种类数」而非「文档数」分摊——一篇文档与一万篇文档，构造各分析器的次数相同。这也是为什么惰性构造 + 缓存对语言包这种「种类多、单个便宜」的组件特别合适：真正贵的分词工作发生在每次 Analyze，而不是构造分析器对象本身。

再看一个更细的时序：第 3 步「构造 en」时，四个 filter 各自也走一次「未命中 → 构造 → 缓存」。因为 `en` 与 `standard` 共享 lowercase 与英文停用词两个 filter，若索引里同时有两个字段分别用这两种分析器，lowercase 与停用词 filter 只构造一次、被两种分析器共享。cache 的粒度是「组件名」而不是「分析器名」——这让共享成为自动结果，不需要分析器之间显式协商。

### 注册成功与构造成功的区别

| 阶段 | 检查什么 | 失败示例 |
|---|---|---|
| `init()` 注册 | 名字是否重复 | 重复注册直接 panic |
| `AnalyzerBuild` | 名字是否在注册表 | 拼错名字 → no analyzer registered |
| constructor | 依赖组件是否注册 | 缺 filter → TokenFilterNamed 报错 |
| `Analyze` | 运行期分词 | 少见，通常无错 |

四道检查分属不同阶段，错误暴露时机从编译期（panic）到启动期（注册）到建索引期（构造）逐步后移。理解这一点，才能定位「为什么这个错误这么晚才报」。

### 三种分析器的实际使用建议

| 字段类型 | 推荐分析器 | 原因 |
|---|---|---|
| 全文正文 | `en` / `fr` / 对应语言包 | 词干化与停用词提升召回 |
| ID / 邮箱 / 标签 | `keyword` | 整段成一个词项，精确匹配 |
| 中文 / 日文 | `cjk` | bigram 切分无空格文本 |
| 多语言混合兜底 | `standard` | lowercase + 英文停用词，不激进 |

## 关键取舍

### 取舍一：注册表 + init 注册 vs 显式工厂列表

全局注册表让语言包能独立注册、按需组合，代价是可用性依赖 import 图——没 import 的包就不注册，错误只在运行时暴露。显式工厂列表更可控但扩展麻烦。Bleve 选注册表，配合集中 import 文件解决可用性问题。

### 取舍二：语言包用组合而非实现

语言包只拼过滤器不改 Analyze 主流程，让新增语言成本低、核心稳定。代价是过滤器顺序与依赖靠人工维护，跨语言复用靠隐式 import 依赖——fa 复用 ar 的 filter 就是 Example。

### 取舍三：零配置预置 vs 配置驱动 custom

standard/en/cjk 把组合硬编码在 constructor 里，零配置可用；custom 把组合下沉到 config map，灵活但要运行时解析。两者并存，让「常见场景零配置、特殊场景可定制」。

### 取舍四：构造结果缓存 vs 每次新建

分析器与过滤器都缓存在 Cache 里，首次构造后复用。代价是分析器必须无状态——好在它们只是 tokenizer 与 filter 的容器，天然无状态。

### 取舍五：重名注册 panic vs 覆盖

`RegisterAnalyzer` 重名返回错误，调用方通常 panic。这让重复注册立即暴露，而不是静默覆盖导致行为不定。对全局注册表而言，fail-fast 比容错更重要。

## 边界与常见误解

**误解一：以为每个语言包都实现了自己的词干算法。** 词干算法在某个 token filter 里独立实现；语言包只是从 cache 取现成 filter 并组合。新增语言通常不写核心算法。

**误解二：以为所有内置分析器都能零配置构造。** `AnalyzerTypesAndInstances` 用空配置试构造：standard/en 等成功（instance），custom 等失败（type，需要参数）。

**误解三：以为分析器名拼错会在编译时报错。** 注册与构造都在运行期；拼错名字在 `AnalyzerBuild` 查表失败时报错，通常发生在建索引绑定字段阶段。

**误解四：以为 import 核心包就有全部分析器。** 分析器在各自包里靠 init 注册；不 import 对应包就不会注册。通常用集中 import 文件保证齐全。

**误解五：以为过滤器的顺序无关紧要。** 顺序直接改变词形：fr 的 lowercase 在 elision 前、en 的词干化在最后、fa 的阿拉伯语归一在波斯语归一前，换序会改变结果。

**误解六：以为 fa 与 ar 完全独立。** fa 复用 ar 的归一化 filter（`ar.NormalizeName`），通过全局注册表按名取用——依赖是隐式的，靠 import 图保证。

**误解七：以为重名注册会静默覆盖。** `RegisterAnalyzer` 返回 duplicate 错误，调用方通常 panic，是 fail-fast。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `registry/analyzer.go` | `RegisterAnalyzer` | 按名注册构造函数，重名报错 |
| `registry/analyzer.go` | `AnalyzerBuild` | 按名查表构造，名字未注册报错 |
| `registry/analyzer.go` | `AnalyzerTypesAndInstances` | 空配置试构造区分 type/instance |
| `registry/registry.go` | `Cache` | 十张子缓存共享的组合上下文 |
| `analysis/analyzer/standard/standard.go` | `AnalyzerConstructor` | lowercase + 英文停用词组合 |
| `analysis/analyzer/keyword/keyword.go` | `AnalyzerConstructor` | 只用 single tokenizer |
| `analysis/lang/en/analyzer_en.go` | `AnalyzerConstructor` | 所有格 + lowercase + 停用词 + porter |
| `analysis/lang/fr/analyzer_fr.go` | `AnalyzerConstructor` | lowercase + elision + 停用词 + 轻词干 |
| `analysis/lang/fa/analyzer_fa.go` | `AnalyzerConstructor` | ZWNJ 字符过滤 + 双层归一 |
| `analysis/lang/cjk/analyzer_cjk.go` | `AnalyzerConstructor` | width + lowercase + bigram |
| `analysis/analyzer/custom/custom.go` | `CustomAnalyzerConstructor` | 配置驱动的组合路径 |

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：各语言包与注册表的全部符号出处。
- [Bleve 官方分析器文档](https://blevesearch.com/docs/Analyzers/)：内置分析器列表与选择建议。
- [Snowball 词干算法](http://snowball.tartarus.org/)：`en` 的 porter 与各语言词干算法的来源。
- [Unicode 归一化 UAX #15](https://www.unicode.org/reports/tr15/)：ar/fa 归一化 filter 的标准依据。
- [Go init 函数](https://go.dev/doc/effective_go#init)：包级注册模式的语言机制。

## 与主核 / AI 的关系

主核（`engine/db/`）把能力注册成可查询的元数据与显式分层；Bleve 用全局注册表 + init 把分析器做成可组合的配方。五条工程启示：

1. **注册表把「有哪些能力」与「怎么实现」解耦。** 语言包只注册配方，核心不改；给 agent 设计插件系统时，注册表是低成本的扩展点。
2. **组合顺序是语义的一部分。** 过滤器换序就改变结果；给 agent 生成组合代码时，顺序必须与参考实现逐项核对，不能当作无序集合。
3. **隐式依赖要靠显式 import 图管理。** fa 复用 ar 的 filter、分析器靠 init 注册，都依赖 import 齐全；这类隐式依赖应当有构建期检查或集中 import 点。
4. **fail-fast 优于静默覆盖。** 重名注册直接 panic，让配置冲突立即暴露；全局可变状态下，容错往往掩盖更严重的问题。
5. **惰性构造 + 缓存降低启动成本。** 分析器与过滤器首次使用时才构造并缓存；这种「用多少造多少」的策略适合能力多而实际用到少的系统。

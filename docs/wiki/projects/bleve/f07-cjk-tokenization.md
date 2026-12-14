---
project: bleve
feature: cjk-tokenization
title: 中文与 CJK 的分词：unicode tokenizer 切单字、cjk_bigram 组二元 gram
page_type: feature
schema_version: 2
refs:
  - path: analysis/lang/cjk/cjk_bigram.go
    symbols: [CJKBigramFilter, Filter, outputBigram, buildUnigram, flush, outputUnigram, BigramName]
  - path: analysis/lang/cjk/analyzer_cjk.go
    symbols: [AnalyzerConstructor, AnalyzerName]
  - path: analysis/lang/cjk/cjk_width.go
    symbols: [CJKWidthFilter, WidthName]
  - path: analysis/tokenizer/unicode/unicode.go
    symbols: [UnicodeTokenizer, Tokenize, convertType]
  - path: analysis/type.go
    symbols: [Token, TokenType, Ideographic, Single, Double, Position]
  - path: analysis/freq.go
    symbols: [TokenFrequency, TokenLocation]
  - path: search/query/match_phrase.go
    symbols: [MatchPhraseQuery, firstPosition, lastPosition]
---

# 中文与 CJK 的分词：unicode tokenizer 切单字、cjk_bigram 组二元 gram

## 先讲个场景

你有一段中文 `"你好世界"`，没有空格。英文那套按空白切词的 tokenizer 在这里只会得到一整块——查询 `"你好"` 无法命中。Bleve 的 `cjk` 分析器给出的答案是：先把每个汉字切成单字 token（`你`、`好`、`世`、`界`），再把相邻两字两两组合成 bigram（`你好`、`好世`、`世界`）。这样用户查 `"你好"` 能命中 bigram，查单字 `"你"` 也能命中 unigram——只要配置了 `output_unigram`。

这套方案的关键不在「切成 bigram」本身，而在两个细节。第一，`unicode` tokenizer 靠 `segment` 库把汉字识别为 `Ideographic` 类型，每个汉字一个 token，自带字节偏移与位置序号；`cjk_bigram` 过滤器只对 `Ideographic` 类型的 token 做组合，其他类型（数字、拉丁词）原样通过——所以中英混排文本里中文走 bigram、英文走原词。第二，过滤器用一个长度 2 的环形缓冲（`container/ring`）缓存相邻两个字，每来一个新字就吐出一个 bigram，同时处理不相邻（中间夹了非汉字）时的 flush。重叠 gram 提升了召回，代价是索引体积变大——每个汉字平均产生两个 bigram。

这一页把 cjk 分词从 tokenizer 的单字切分、bigram 过滤器的环形缓冲、位置与偏移的还原，到索引体积与召回的取舍逐层拆开。

## 一句话职责

`unicode` tokenizer 用 `segment` 把汉字切成 `Ideographic` 类型单字 token（带字节偏移与位置），`CJKBigramFilter.Filter` 用长度 2 的 ring 缓冲滑动窗口，对每个相邻汉字对调 `outputBigram` 产出 `Double` 类型 bigram（可选 `buildUnigram` 产出 `Single` 类型单字），非汉字 token 经 `flush` 后原样通过。

## 机制是什么

### 两级流水线：先单字，再 bigram

`cjk.AnalyzerConstructor` 组装的流水线是：`unicode` tokenizer → `cjk_width` filter → `lowercase` filter → `cjk_bigram` filter。unicode tokenizer 先把 `"你好世界"` 切成四个 `Ideographic` token，每个 `Term` 是一个汉字、带 `Start`/`End` 字节偏移与 1-based `Position`。width filter 把全角 ASCII 转半角，lowercase 转小写（对汉字无作用）。最后 bigram filter 把相邻单字两两组合。两级分工让「单字切分」由通用 tokenizer 负责、「组合」由语言专属 filter 负责，cjk 包不必自己写 tokenizer。

### 为什么 tokenizer 切的是单字而不是词

`UnicodeTokenizer.Tokenize` 用 `github.com/blevesearch/segment` 的 `NewWordSegmenterDirect`。对中文，`segment` 把每个汉字识别为 `Ideo` 类型，`convertType` 把它映射成 `analysis.Ideographic`。注意 segment 库本身有字典分词能力，但 Bleve 的 unicode tokenizer 在这里按段切分，中文表现为单字。好处是无需词典、对任何汉字都工作；代价是不做语义分词——`"世界"` 不会有更高权重，只是相邻两个单字。bigram filter 随后把相邻字组合，相当于用重叠二元组近似「词」。

<figure class="wiki-viz" data-viz="bleve-cjk-bigram-process" data-kind="step-machine" data-title="连续汉字切成 bigram 词项的过程：每个相邻字对都成为 term"></figure>

### 环形缓冲的滑动窗口

`CJKBigramFilter.Filter` 的核心是 `r := ring.New(2)` 与 `itemsInRing`。遍历输入 token：对 `Ideographic` token，把汉字（可能一个 token 含多个汉字，用 `bytes.Runes` 拆开）逐个造成单字 token，放进 ring 的当前位置（`r = r.Next(); r.Value = token`），`itemsInRing` 最多增到 2。每次放完：若 `itemsInRing > 1` 且 `outputUnigram` 为真，先吐出前一个字的 unigram；再调 `outputBigram`——若 ring 里有两个字，就把它们拼成 `Double` 类型 bigram 输出。`ring.Move(-1)` 拿到前一个字，`ring.Next()` 拿当前字，两者 Term 拼接就是 bigram。

### 不相邻时的 flush

放进新字前有一个检查：若 ring 里已有字（`itemsInRing > 0`），取 `curr := r.Value.(*analysis.Token)`，检查 `token.Start - curr.End != 0`——若不相邻（中间夹了跳过的内容或字符不连续），先 `flush` 清空 ring，把残留的单字吐出（作为 unigram），`itemsInRing` 归零，再放新字。这保证 bigram 只组合真正相邻的字。遇到非 `Ideographic` token（英文、数字）时，也先 `flush` 清空缓冲，再把这个 token 原样输出并调整 Position——所以中英混排时英文单词不会被强行并进中文 bigram。

### output_unigram 的开关

`CJKBigramFilter` 只有一个字段 `outputUnigram bool`，由 `CJKBigramFilterConstructor` 从 config 读 `output_unigram`（默认 false）。为真时，每处理一个字都会额外吐出单字 unigram（`buildUnigram`），并且结尾再补一个尾部 unigram。为假时只输出 bigram——此时最后一个字没有后继，会丢失（除了 `flush` 在结尾吐出的残留）。开启 unigram 让单字查询也能命中，代价是索引里同时存单字与 bigram，体积更大。

### Position 与 Start/End 的还原

bigram token 的 `Term` 是两个汉字字节的拼接，`Start` 取前一个字的 Start、`End` 取后一个字的 End，`Position` 用 `outputPos`（输出序号，不是原始字位置）。unigram token 保留原字的 Start/End 与 Type=Single。offset 的保留让高亮能把 bigram 命中映射回原文的两个汉字区间——`TokenFrequency` 把这些偏移收进 `TokenLocation`。`Double`/`Single` 类型让下游区分 bigram 与 unigram。

### 重叠 gram 与召回

对 `"你好世界"`，bigram 输出 `你好`、`好世`、`世界` 三个 term，相邻 gram 共享一个字。重叠的意义在于：用户查任意连续两字组合都能命中；查单字需要 unigram 开关。`cjk_bigram_test.go` 的 `TestCJKBigramFilter_outputBigram` 用 `"一"` 与 `"二"` 两个 token 验证：`Term = "一二"`、`Type = Double`、`Position = 输入 pos`、`Start = 0`、`End = 6`（两字各占 3 字节）。这个测试直接确认了偏移与位置的还原规则。重叠也带来冗余：同一个字出现在两个 bigram 里，索引中存了两份它的字节；这正是下一节要讨论的体积代价的来源。

## 数据结构长什么样

### CJKBigramFilter 与 ring

```go
type CJKBigramFilter struct {
    outputUnigram bool
}
```

只有一个布尔字段，无状态地靠 `Filter` 内的局部 `ring.New(2)` 工作——ring 与 `itemsInRing`、`pos`、`outputPos` 都是函数局部变量，每次调用重新初始化，所以过滤器本身可并发复用。ring 长度固定 2，保存相邻两个 `*analysis.Token`。

### 三种输出 token 的类型

| token | Term | Type | Position | Start/End |
|---|---|---|---|---|
| bigram | 两字拼接 | `Double` | outputPos | 前字 Start 到后字 End |
| unigram | 单字 | `Single` | outputPos | 原字 Start/End |
| 非汉字原样 | 原 Term | 原 Type | outputPos | 原 Start/End |

`TokenType` 枚举里的 `Single` 与 `Double` 就是为这种 shingle/bigram 场景准备的，它们与 `AlphaNumeric`、`Ideographic`、`Numeric` 等并列，共九个值。`buildUnigram` 在 ring 有 2 个字时用 `r.Move(-1)` 取前一个、有 1 个字时直接取当前；`flush` 在只剩 1 个字时吐出 unigram 并清空。下游过滤器可以据 Type 区分处理——例如某些查询改写只对 Double 类型的 bigram 生效。

### cjk 分析器的完整组合

`cjk.AnalyzerConstructor` 从 cache 取：`unicode.Name` tokenizer、`cjk_width.WidthName`（全角转半角）、`lowercase.Name`、`cjk_bigram.BigramName`，组成 `DefaultAnalyzer{Tokenizer: unicodeTokenizer, TokenFilters: [width, lowercase, bigram]}`。注意没有停用词、没有词干——中文没有这些概念。宽度转换放在 bigram 之前，保证全角字符先归一，否则全角与半角会产生不同 bigram。

### 位置序号的双轨

`Filter` 里有两个位置计数：`pos` 从 1 开始，每次造单字 token 时递增（原文字位置）；`outputPos` 从 1 开始，每次输出 token（bigram 或 unigram）时递增（输出位置）。bigram 用 outputPos 作 Position——所以三个 bigram 的位置是 1、2、3，而不是原始字的 1、2、3、4 中的某两个。短语查询用输出位置判相邻，bigram 序列本身是连续的。

### ring 环形缓冲为何能无状态复用

`CJKBigramFilter` 自身只有一个 `outputUnigram` 布尔字段，ring、`itemsInRing`、`pos`、`outputPos` 全是 `Filter` 函数内的局部变量。这意味着同一个 filter 实例可以被多个 goroutine 并发调用——每次调用各自创建 ring，互不共享可变状态。`registry` 缓存的正是这种无状态 filter 实例，被多个分析器、多个文档写入共享而无需加锁。若把这些游标放进 filter 字段，就必须加锁，性能与正确性都会复杂化。局部化状态是这里的关键设计：过滤器只描述「怎么变换」，不记录「变换到哪一步」。

### width 过滤器的归一作用

`cjk_width` filter（WidthName = "cjk_width"）负责把全角 ASCII 字符归一成半角：全角的字母、数字、逗号、空格转成半角形式。它放在 bigram 之前有两个原因：其一，全角与半角若不归一，同一段文本会因输入法的全角状态产生不同的 token；其二，bigram 是逐字节拼接的，全角字符占 3 字节而半角占 1 字节，不归一会同时影响 Term 与 Start/End 偏移。width filter 在字节层面完成归一后，后续 bigram 的偏移计算才稳定。这是一段「字符级归一必须在分词级组合之前」的顺序约束。

<figure class="wiki-viz" data-viz="bleve-cjk-offset-mapping" data-kind="array-segments" data-title="bigram 词项与原始字符偏移的对应：重叠 gram 共享部分偏移，高亮时怎么还原回原文字节"></figure>

## 怎么实现的

### 第一步：unicode tokenizer 切单字

`UnicodeTokenizer.Tokenize` 遍历 `segment.NewWordSegmenterDirect(input)` 的每个段；`segment.Ideo` 与 `segment.Kana` 都映射为 `analysis.Ideographic`。每个汉字段成为一个 token，Start/End 是字节偏移（汉字 UTF-8 占 3 字节），Position 递增。空白与标点被跳过但推进 start，保证偏移对回原文。

### 第二步：width 与 lowercase 预处理

`cjk_width` filter 把全角 ASCII 字符转成半角（如全角逗号、全角字母），避免在 bigram 阶段产生重复形态。lowercase 对汉字无效，但对中英混排里的英文字符生效。两者都在 bigram 之前，保证进入 bigram 的 token 已归一。

### 第三步：bigram filter 的逐字循环

`Filter` 遍历输入 token。若 token 是 Ideographic：用 `bytes.Runes(tokout.Term)` 拆出每个汉字（一个 token 可能含多字），对每个 rune：`rlen := utf8.RuneLen(run)`，造单字 token（Term=原字节切片、Start/End 按 sofar 累加、Position=pos），然后走 ring 逻辑。若 token 非 Ideographic：flush ring、原样输出、调整 Position。

### 第四步：相邻性检查与 flush

放新字前，若 ring 有字，`curr := r.Value.(*analysis.Token)`，`if token.Start - curr.End != 0` 说明不相邻，先 `flush`（吐出残留 unigram、清 ring、itemsInRing=0）。`flush` 在 `itemsInRing == 1` 时调 `buildUnigram` 吐出最后一个字，然后把 ring 当前值置 nil、计数归零。

### 第五步：放字与输出 bigram

`r = r.Next(); r.Value = token`，`itemsInRing` 增到最多 2。若 `itemsInRing > 1 && outputUnigram`，先 `buildUnigram` 吐出前一个字（`builtUnigram = true`，末尾会把 itemsInRing 减 1）。然后 `outputBigram`：若 itemsInRing == 2，`r.Move(-1)` 拿前一个字、`Next()` 拿当前字，拼 Term、Type=Double、Position=outputPos、Start=前字 Start、End=后字 End，输出并 outputPos++。

### 第六步：尾部处理

循环结束后 `if itemsInRing == 1 || s.outputUnigram`：若 itemsInRing == 2 先 `r = r.Next()`，再 `buildUnigram` 吐出最后一个字（或最后一个 bigram 的后半）。这保证开启 unigram 时所有单字都被输出，关闭时最后一个孤立字也通过 flush 逻辑处理。

### 第七步：配置构造

`CJKBigramFilterConstructor` 读 `config["output_unigram"].(bool)`，默认 false，调 `NewCJKBigramFilter(outputUnigram)`。`init()` 里 `RegisterTokenFilter(BigramName, ...)` 注册。构造期错误（config 类型不对）被静默忽略——`ok` 为 false 时用默认值，这是配置解析的宽松策略。

### 第八步：下游的短语查询与高亮

`MatchPhraseQuery.Searcher` 用同一个分析器处理查询串，对中文查询也走 bigram 流水线，产出 bigram token 序列。短语判定用 token.Position 的相对差——bigram 序列位置连续，所以查询 `"你好世界"` 的 bigram（你好、好世、世界）与文档的同序列匹配。`TokenFrequency` 把 bigram 的 Start/End 收进 TokenLocation，高亮时把命中 bigram 的两字区间标亮。短语判定与高亮各取 Position 与 Start/End 之一，从同一批 token 服务两种用途。

这里有一个容易忽略的约束：查询与入库必须用同一 `output_unigram` 配置。若入库时开了 unigram、查询时关了，查询只有 bigram 而文档里同时有单字与 bigram，短语匹配的 Position 序列会错位；反过来则文档里没有单字，单字查询无法命中。分析器配置属于索引契约的一部分，改变它必须重建索引——这与英文分析器改变词干配置要重建是同一条纪律。

### 第九步：从 token 到索引 term

`TokenFrequency` 按 `string(token.Term)` 把 bigram 收进 `map[string]*index.TokenFreq`：`你好` 与 `好世` 是两个不同的键，各自的 Locations 记录 Start/End/Position。倒排表里每个 bigram term 挂一条 posting 列表，指向含该 bigram 的文档。查询 `"你好"` 时只查 `你好` 这一条 posting；查询 `"好世"` 查另一条。由于 bigram 重叠，一篇含 `"你好世界"` 的文档会同时出现在三条 posting 里——这是体积代价在索引侧的体现。高亮时从 posting 命中取回 Location 的 Start/End，就能在原文里标出对应的两个字。

## 一次操作里数据怎么变

以 `output_unigram = true` 处理 `"你好世界"` 为例（每字 3 字节）：

| 输入字 | ring 内容 | 输出 | 类型 | Position | Start-End |
|---|---|---|---|---|---|
| 你(0-3) | [你] | 你 | Single | 1 | 0-3 |
| 好(3-6) | [你,好] | 你 + 你好 | Single+Double | 2,3 | 0-3 / 0-6 |
| 世(6-9) | [好,世] | 好 + 好世 | Single+Double | 4,5 | 3-6 / 3-9 |
| 界(9-12) | [世,界] | 世 + 世界 | Single+Double | 6,7 | 6-9 / 6-12 |
| 尾部 | [界] | 界 | Single | 8 | 9-12 |

注意 bigram 的 Start/End 跨越两个字（你好是 0-6），高亮时会标亮两字。unigram 与 bigram 同时存在，索引里有 4 个单字 + 3 个 bigram 共 7 个 term。

### output_unigram 开关的影响

| 配置 | 输出 term 数 | 单字查询 | 索引体积 |
|---|---|---|---|
| `false`（默认） | 3 个 bigram | 不命中 | 小 |
| `true` | 4 单字 + 3 bigram | 命中 | 约翻倍 |

<figure class="wiki-viz" data-viz="bleve-cjk-unigram-tradeoff" data-kind="curve-plot" data-title="单字与二元 gram 的索引体积和召回对比：中文分析器的取舍"></figure>

### 中英混排的分流

文本 `"hello 你好"`：unicode tokenizer 产出 `hello`（AlphaNumeric，位置1）、`你`（Ideographic，位置2）、`好`（Ideographic，位置3）。bigram filter 遇到 hello（非 Ideographic）先 flush 空 ring、原样输出 hello；再处理两个汉字，产出 bigram 你好。英文走原词、中文走 bigram，同一次 Analyze 里两种策略并存。flush 在这里的作用是「切断」——它保证 hello 不会被当作汉字参与组合，也保证 hello 与 你 之间的空格不会制造虚假的相邻关系。混排文本因此能同时获得英文的精确词匹配与中文的 bigram 召回，而不需要用户为不同语言拆成不同字段。

### 一个含多字的 Ideographic token

`Filter` 用 `bytes.Runes(tokout.Term)` 拆 token 内的 rune，说明一个 Ideographic token 可能含多个汉字。当 segment 把连续汉字归为一段时，这个 token 的 Term 是一串汉字字节；`sofar` 逐个累加 `utf8.RuneLen(run)`，为每个字造出带正确 Start/End 的单字 token。这样无论 tokenizer 把 `"你好世界"` 切成四个单字 token 还是一个四字 token，bigram filter 的输出都一致——它对「token 粒度」是鲁棒的，只认字节偏移的连续性。

### 测试的验证点

`cjk_bigram_test.go` 分三组测试：`TestCJKBigramFilter_buildUnigram` 验证单字输出，`TestCJKBigramFilter_outputBigram` 验证两字拼接的 Term/Type/Position/Start/End（如 `"一"`+"二"` → Term="一二"、Type=Double、Start=0、End=6），`TestCJKBigramFilter` 验证整条流。这些测试直接锁定了本文描述的偏移与类型规则——若有人改了 ring 逻辑或 Position 分配，测试会立刻失败。

### 边界窗口的三种情况

| 情况 | 触发 | 处理 |
|---|---|---|
| ring 只有一个字 | 首字或单字输入 | 只出 unigram（若开启），不出 bigram |
| ring 有两个字 | 连续两汉字 | 出 bigram，可选同时出 unigram |
| 中间夹非汉字或结尾 | Start-End 不连续 / 输入结束 | flush 清 ring，吐出残留 unigram |

这三种情况覆盖了所有输入形态，是理解 bigram filter 行为的最小状态机。把第一步到第九步连起来看，一次 Analyze 的状态变化是：输入字节流 → unicode tokenizer 产出单字 token → width 归一全角 → lowercase → bigram filter 逐字滑窗 → 尾部 flush → TokenStream → TokenFrequency 按 Term 分组存入 Locations。整个过程没有跨 token 的共享状态（ring 是局部变量），输出顺序确定。

## 关键取舍

### 取舍一：单字切分 + bigram vs 字典分词

不依赖词典、任何汉字都能切，实现简单；代价是不懂词义，`"世界"` 不会作为整体优先。用重叠 bigram 近似词，召回高但精度依赖查询也是 bigram。Bleve 选这条轻量路线，符合其「全内存、快、聚焦搜索」的设计。

### 取舍二：output_unigram 默认 false

默认只出 bigram，索引小；单字查询不命中。开启后召回提升但体积约翻倍。这个开关把「精度与体积」的取舍交给用户——短字段（标题）可开，长字段（正文）可关。

### 取舍三：ring 缓冲 vs 切片索引

用 `container/ring` 长度 2 做滑动窗口，逻辑清晰（Move(-1) 取前一个）；代价是接口抽象开销。对短输入影响可忽略，换来代码可读性。

### 取舍四：Position 用输出序号而非原字位置

bigram 的 Position 是输出序号，保证 bigram 序列连续、短语查询简单；代价是丢失了与原始字位置的直接对应（要靠 Start/End 还原）。这是「查询友好优先于位置精确」的取舍。

### 取舍五：不相邻时 flush

用 `token.Start - curr.End != 0` 判断相邻，保证 bigram 只组合连续字符；代价是中间夹标点时 bigram 断开。对中文标点（如逗号）这通常是正确行为——短语不应跨标点。

## 边界与常见误解

**误解一：以为 cjk 分析器做了词典分词。** 它没有；unicode tokenizer 按段切单字，bigram filter 只组合相邻字，不懂词义。

**误解二：以为 bigram 的 Position 是原字位置。** 它用的是输出序号 outputPos，bigram 序列位置连续（1,2,3…），与原字位置不是一回事。

**误解三：以为输出 unigram 默认开启。** `output_unigram` 默认 false，只输出 bigram；单字查询默认不命中。

**误解四：以为英文在 cjk 分析器里也被拆成单字。** 不；非 Ideographic token 经 flush 后原样输出，英文仍是一个词。

**误解五：以为一个 token 只含一个汉字。** `Filter` 用 `bytes.Runes(tokout.Term)` 拆一个 token 内的多个 rune，所以一个 Ideographic token 可能含多字，逐个处理。

**误解六：以为 bigram 会跨标点组合。** 不会；相邻性检查 `token.Start - curr.End != 0` 在不连续时先 flush，bigram 断开。

**误解七：以为宽度转换在 bigram 之后。** 它在之前（width → lowercase → bigram），保证全角字符先归一，避免重复 bigram。

**误解八：以为 cjk 分析器有停用词过滤。** 没有；组合里只有 width、lowercase、bigram 三个 filter。

**误解九：以为 filter 的 ring 缓冲是实例字段、会被并发共享。** ring、itemsInRing、pos、outputPos 都是 `Filter` 的局部变量，每次调用重建，filter 实例本身无状态可并发复用。

**误解十：以为改 output_unigram 只影响查询、不必重建索引。** 它决定入库时生成哪些 term；查询与入库配置不一致会导致 Position 序列错位或单字查不到，改变它必须重建索引。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `analysis/lang/cjk/cjk_bigram.go` | `CJKBigramFilter` | 单字段、无状态过滤器 |
| `analysis/lang/cjk/cjk_bigram.go` | `Filter` | ring 滑动窗口主循环 |
| `analysis/lang/cjk/cjk_bigram.go` | `outputBigram` | 拼两字成 Double token |
| `analysis/lang/cjk/cjk_bigram.go` | `buildUnigram` | 吐出 Single 单字 token |
| `analysis/lang/cjk/cjk_bigram.go` | `flush` | 不相邻/结尾时清缓冲 |
| `analysis/lang/cjk/analyzer_cjk.go` | `AnalyzerConstructor` | width+lowercase+bigram 组合 |
| `analysis/lang/cjk/cjk_width.go` | `CJKWidthFilter` | 全角转半角 |
| `analysis/tokenizer/unicode/unicode.go` | `convertType` | Ideo/Kana → Ideographic |
| `analysis/type.go` | `TokenType` | Single/Double 类型枚举 |
| `analysis/freq.go` | `TokenFrequency` | bigram 偏移收进 TokenLocation |

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`CJKBigramFilter` 与 cjk 分析器全部符号出处。
- [Bleve CJK 分析器文档](https://blevesearch.com/docs/Analyzers/)：cjk 与 cjk_bigram 的配置说明。
- [Unicode Text Segmentation (UAX #29)](https://www.unicode.org/reports/tr29/)：`segment` 库识别 Ideographic 的标准依据。
- [N-gram 语言模型](https://en.wikipedia.org/wiki/N-gram)：二元 gram 重叠提升召回的原理。
- [container/ring 文档](https://pkg.go.dev/container/ring)：长度 2 环形缓冲的用法。

## 与主核 / AI 的关系

主核（`engine/db/`）把全文做成多模态内核的一个模态；Bleve 把 CJK 处理做成通用 tokenizer + 语言专属 filter 的组合。五条工程启示：

1. **通用能力与语言特化分层。** tokenizer 切单字是通用的，bigram 组合是 CJK 专属的；把语言特化放进 filter，核心不必为每种语言改动。
2. **重叠 gram 是召回与体积的直接交换。** bigram 提升召回但翻倍体积，`output_unigram` 把这个交换显式交给配置；给 agent 设计中文检索时要明确说明这一取舍。
3. **位置与偏移分属两套坐标。** bigram 的 Position 是输出序号、Start/End 是原文偏移，短语查询与高亮各取所需；双坐标系系统要分别说明约束。
4. **不相邻检测保护组合的正确性。** `Start - End != 0` 让 bigram 不跨标点，这类「组合前提」应当显式检查，而不是默认输入连续。
5. **轻量方案的适用边界。** 单字 + bigram 不依赖词典、覆盖任何汉字，但不懂词义；给 agent 选型时要说明「简单方案能覆盖多少、在什么规模下该换词典分词」。

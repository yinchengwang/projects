---
project: solr
feature: reversed-wildcard-filter
title: ReversedWildcardFilter 的反转通配
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/analysis/ReversedWildcardFilter.java
    symbols: [ReversedWildcardFilter, incrementToken, reverse, withOriginal, markerChar, captureState, restoreState]
  - path: solr/core/src/java/org/apache/solr/analysis/ReversedWildcardFilterFactory.java
    symbols: [ReversedWildcardFilterFactory, shouldReverse, getMarkerChar, NAME, maxPosAsterisk, maxPosQuestion, minTrailing, maxFractionAsterisk, create]
  - path: solr/core/src/java/org/apache/solr/parser/SolrQueryParserBase.java
    symbols: [getWildcardQuery, getReversedWildcardFilterFactory, getRangeQuery, isRangeShouldBeProtectedFromReverse, REVERSE_WILDCARD_LOWER_BOUND, leadingWildcards]
  - path: solr/core/src/java/org/apache/solr/analysis/TokenizerChain.java
    symbols: [TokenizerChain, getTokenFilterFactories, createComponents]
---

# ReversedWildcardFilter 的反转通配

## 先讲个场景

倒排索引本质上是一张按词项字典序排列的表，前缀查询 `*`（如 `run*`）可以很容易地定位到以 `run` 开头的一段连续词项，做一次范围扫描就把 `running`、`runner`、`runway` 全捞出来。可用户经常反过来查：输入 `*ing`，想找到所有以 `ing` 结尾的词。这时前缀扫描完全帮不上忙——以 `ing` 结尾的词在字典序里散落在整张词项表的各处，唯一的老实办法是把所有词项从头到尾遍历一遍，逐个判断结尾，词项表越大越慢。Solr 给出的解法很巧妙：既然索引只能按"开头"快速扫描，那就把每个词**倒过来**再存一份。`running` 正着存是 `running`，倒着存是「gninnur」（再加一个特殊标记字符区分）；用户查 `*ing` 时把查询词也倒过来变成 `gni*`，再去倒序词项上做前缀扫描，`gni` 开头的一段正好对应所有 `ing` 结尾的原词。这就是 `ReversedWildcardFilter` 的反转通配：**用索引空间换查询时间，把后缀通配问题转换成前缀通配问题**。代价也很直白——类注释明说 `withOriginal=true` 时词元数翻倍，倒排表与词项字典按比例膨胀。这一页沿着源码把"索引时怎么多存一份""查询时怎么决定反转""哪些查询才反转"三条线讲透。

<figure class="wiki-viz" data-viz="solr-reversed-write-steps" data-kind="step-machine" data-title="原词项与反转词项写入索引的过程"></figure>

## 一句话职责

`ReversedWildcardFilter` 在索引分析链里为每个词元额外产出一个"标记字符 + 反转词串"的词元，查询侧由 `ReversedWildcardFilterFactory.shouldReverse` 判断该不该把通配符查询反转，`SolrQueryParserBase.getWildcardQuery` 据此构造反转后的自动机去命中反转词项，从而让后缀通配也能走倒排前缀扫描。

## 机制是什么

### 一份词元变两份：反转词元与原词元

`ReversedWildcardFilter` 是一个 `final` 的 `TokenFilter`，构造时吃进上游 `TokenStream` 加两个参数：`withOriginal`（是否保留原词元）与 `markerChar`（标记字符）。它的 `incrementToken()` 有个实例字段 `save`（类型是 Lucene 的 `State`），用来在两次调用之间暂存状态。核心流程是：上游 `incrementToken()` 返回 true 拿到一个词元；若词元长度为 0 直接放行；否则记下原位置增量 `origOffset`；当 `withOriginal=true` 时先把位置增量改成 0、用 `captureState()` 把"原词元、位置归零"的状态存进 `save`；接着把词元缓冲区扩一位、末位写上 `markerChar`，调用静态方法 `reverse()` 整段反转，再把位置增量恢复成 `origOffset` 后返回。下一次调用进来发现 `save != null`，就 `restoreState(save)` 恢复原词元、`save=null` 后返回。所以一个上游词元在下游变成两个词元：**先返回一个带标记字符的反转词元（保留原位置增量），再返回一个原词元（位置增量为 0，与反转词元同位置）**。位置增量为 0 是关键——它让这两个词元落在同一位置，短语查询不会把它们当成两个相邻的词。

### 标记字符把反转词元与真实词元隔开

反转串前面为什么要加 `markerChar`？因为如果只做裸反转，「running」的反转串「gninnur」可能恰好和索引里某个真实词元撞车。默认标记字符是 `ReverseStringFilter.START_OF_HEADING_MARKER`（一个控制字符，值约等于 `\u0001`），反转后它落在词串开头（因为反转是整段做的，末尾追加的标记字符反转后跑到最前面）。`ReversedWildcardFilterFactory.getMarkerChar()` 把这个字符暴露给查询侧，查询侧构造自动机时用它做锚点。正因为反转词元都以这个控制字符开头，代码才能一眼区分"这是反转出来的词项"还是"这是原文词项"。`SolrQueryParserBase` 里还有个常量 `REVERSE_WILDCARD_LOWER_BOUND`，定义为标记字符加一，专门用作范围查询的下界哨兵。

### reverse 方法对代理对特殊处理

`reverse(char[] buffer, int start, int len)` 是公开的静态方法，不是简单的首尾交换。它改写自 Apache Harmony 的 `AbstractStringBuilder.reverse0()`，在反转时检查 `Character.isSurrogatePair`：若一端是 UTF-16 代理对（Supplementary 字符），就保持这对代理的内部顺序不被反转，只把整对挪到对称位置。否则反转一个代理对会拆出一个非法码元。方法用 `allowFrontSur` / `allowEndSur` 两个布尔量追踪两端是否允许按代理对处理，遇到一端是代理对另一端不是的奇数长度边界时还有单独收尾分支。这段实现细节说明反转通配对非 BMP 字符（表情、部分汉字扩展区）也是安全的，不是只管 ASCII。

### 工厂决定参数，过滤器只管执行

`ReversedWildcardFilterFactory` 继承 Lucene 的 `TokenFilterFactory`，SPI 名 `NAME = "reversedWildcard"`。构造函数据受四个参数并给默认值：`withOriginal=true`、`maxPosAsterisk=2`、`maxPosQuestion=1`、`minTrailing=2`、`maxFractionAsterisk=0.0f`；参数解析完若 `args` 还有剩余就抛 `IllegalArgumentException("Unknown parameters: ...")`。`create(TokenStream)` 只做一件事：`new ReversedWildcardFilter(input, withOriginal, markerChar)`。所以"要不要保留原词""标记字符是什么"在索引侧由工厂固定，而"这次查询要不要反转"是查询侧的另一套判断——两者通过同一个工厂对象里的 `shouldReverse()` 联系起来。工厂的 `getIndexAnalyzer()` 链里有没有它，是查询侧能否启用反转的前提。

### 反转在查询侧是自动机变换，不是字符串反转

最容易误解的一点：查询侧并没有把查询词当普通字符串 `new StringBuilder().reverse()` 反转，而是在`WildcardQuery.toAutomaton` 生成的有限状态自动机上做变换。当判断要反转时，代码先把"匹配标记字符"接在自动机末尾（`Operations.concatenate(automaton, Automata.makeChar(markerChar))`），再对整个自动机做 `Operations.reverse(automaton)`，反转后的自动机去匹配反转词项。这比字符串反转严谨：它保留了通配符语义与确定化的工作上限，而且能处理自动机里任意形态的通配结构。这个设计也解释了为什么 `getWildcardQuery` 返回的不是普通 `WildcardQuery` 而是一个覆写了 `toString()` 的 `AutomatonQuery`——对外看起来还是原来的查询串，内部跑的却是反转自动机。

### 索引侧与查询侧靠同一个标记字符对齐

反转能否命中，取决于两侧用的是不是同一个 `markerChar`。索引侧由工厂构造过滤器时把 `markerChar` 传进 `ReversedWildcardFilter`，过滤器把它写进反转词元的首字符；查询侧通过 `getMarkerChar()` 从同一个工厂实例取回这个字符，用来拼接与反转自动机。两侧共享同一个工厂对象，因此标记字符天然一致，不依赖配置作者手动对齐。而且这个字符没有被 `ReversedWildcardFilterFactory` 暴露成 init 参数——它固定取自 `ReverseStringFilter.START_OF_HEADING_MARKER`，用户无法在 schema 里改。换句话说，反转词元的"命名空间"是被源码焊死的，查询侧不可能因为配错标记字符而找不到它们。这也意味着 `REVERSE_WILDCARD_LOWER_BOUND` 这个下界哨兵的含义是稳定的：它永远是标记字符加一，范围防护的边界不会随配置漂移。

<figure class="wiki-viz" data-viz="solr-reversed-query-trace" data-kind="trace-path" data-title="一次后缀通配查询转到反转字段的轨迹"></figure>

## 数据结构长什么样

### 索引里的两份条目

把词元 `running` 经过 `ReversedWildcardFilter` 后，下游索引器实际收到两个 `IndexableField` 词项：一个是原词 `running`（位置增量 0），一个是反转词 `\u0001gninnur`（位置增量沿用原值）。两者位置相同，但文本完全不同。词项字典里于是同时出现 `running` 与 `\u0001gninnur` 两个条目，各自带自己的倒排链表。字典序上，控制字符开头的所有反转词项会聚在词项表最前面一段——这正是前缀扫描能快速圈定它们的物理基础。类注释明确说词元数翻倍会"proportionally increases the size of postings and term dictionary in the index"，所以反转字段的空间开销接近普通字段的两倍，这是开启它之前必须接受的账。

### 工厂的五个参数与默认值

| 参数 | 默认值 | 作用 |
|---|---|---|
| `withOriginal` | `true` | 是否同时产出原词元；`false` 时索引里只留反转词元 |
| `maxPosAsterisk` | `2` | `*` 出现在前两个字符（1-based 位置 1、2）才触发反转 |
| `maxPosQuestion` | `1` | `?` 出现在第一个字符才触发反转 |
| `minTrailing` | `2` | 最后一个通配符之后至少要有 2 个字符，否则不反转 |
| `maxFractionAsterisk` | `0.0f` | `*` 位置小于词长乘该比例时触发反转；默认 0 表示关闭 |

这套参数的意图是**只反转"前导通配符"这类真正需要后缀扫描的查询**，避免把 `foo*bar` 这种中间通配符也反转——后者反转后并不比原扫描更快。`minTrailing` 是性能护栏：尾部只剩 1 个字符时反转前缀极短，会匹配海量词项，不如老实全扫。

### 查询解析器侧的缓存字段

`SolrQueryParserBase` 有个字段 `private Map<FieldType, ReversedWildcardFilterFactory> leadingWildcards`，按字段类型缓存"该类型是否带反转过滤器"的判定结果。`getReversedWildcardFilterFactory(FieldType)` 第一次查某个类型时，取它的 `getIndexAnalyzer()`，若是 `TokenizerChain` 就调 `getTokenFilterFactories()` 逐个看过滤器实例，找到 `ReversedWildcardFilterFactory` 就记进 map；下次同类型直接命中缓存。这个 `null` 值也会被缓存（用 `containsKey` 区分"查过但没有"和"没查过"），所以判定只做一次。注意它只看**索引分析链**——反转过滤器必须配在 `type="index"` 的分析器里才生效，配在查询分析器里这一步看不到。

### 范围查询的下界哨兵

`REVERSE_WILDCARD_LOWER_BOUND` 是用 `ReverseStringFilter.START_OF_HEADING_MARKER + 1` 构造的单字符字符串。`isRangeShouldBeProtectedFromReverse(field, part1)` 在 `part1 == null`（范围没有下界，如 `{* TO 100]`)且该字段有反转过滤器时返回 true，`getRangeQuery` 于是把下界换成这个哨兵，并把起始边界强制改成包含（`startInclusive || reverse`）。这样范围查询的下界就落在所有反转词项（都以标记字符开头，码点小于哨兵）之上，避免它们混进范围结果。这是反转字段引入的一个隐性副作用：范围查询也得配套防护。

<figure class="wiki-viz" data-viz="solr-reversed-shouldreverse-flow" data-kind="flow-chart" data-title="shouldReverse 判断查询词是否反转的分支"></figure>

## 怎么实现的

### 第一步：索引分析链里挂上过滤器

一切从 schema 配置开始。用户在一个 `TextField` 的 `type="index"` 分析器里声明 `<filter class="solr.ReversedWildcardFilterFactory" .../>`。`FieldTypePluginLoader.readAnalyzer` 加载词元过滤器工厂时按 SPI 名实例化 `ReversedWildcardFilterFactory`，把它收进 `filters` 数组；`TokenizerChain.createComponents` 里 `for (TokenFilterFactory filter : filters) ts = filter.create(ts);` 逐个包裹，最后 `new TokenStreamComponents(tk, ts)` 把源头分词器与末端流交给 Lucene。这里有个硬前提：过滤器必须挂在**索引分析器**上。查询侧 `getReversedWildcardFilterFactory` 只查 `fieldType.getIndexAnalyzer()` 的过滤器链，配在 `type="query"` 里的反转过滤器不会被查询侧发现，于是索引里存了反转词元、查询却不知道要反转，双向失衡。

### 第二步：工厂解析参数并拒绝未知项

`ReversedWildcardFilterFactory` 构造函数依次调 `getBoolean(args, "withOriginal", true)`、`getInt(args, "maxPosAsterisk", 2)`、`getInt(args, "maxPosQuestion", 1)`、`getInt(args, "minTrailing", 2)`、`getFloat(args, "maxFractionAsterisk", 0.0f)` 把参数从 `args` 里摘出来。摘完若 `args` 非空就抛 `IllegalArgumentException("Unknown parameters: " + args)`——写错参数名不会静默忽略，而是加载期就失败。`markerChar` 字段初始化为 `ReverseStringFilter.START_OF_HEADING_MARKER`，没有对应的 init 参数，用户改不了它（除非换实现）。`create(TokenStream)` 把 `withOriginal` 与 `markerChar` 交给新建的 `ReversedWildcardFilter`。这一步把配置固化成过滤器实例，后续整条索引链都按这套参数运行。

### 第三步：incrementToken 第一次调用产出反转词元

Lucene 索引器驱动流时调用 `ReversedWildcardFilter.incrementToken()`。若 `save != null`（这是同词元的第二次调用），先 `restoreState(save)`、`save=null`、`return true`，恢复出原词元。否则先 `if (!input.incrementToken()) return false;` 把上游结束信号原样转发——上游没词元了，本过滤器也不产。拿到词元后 `int oldLen = termAtt.length();`，长度为 0 就直接 `return true` 放行空词元（不做反转，避免给空串加标记字符）。然后 `int origOffset = posAtt.getPositionIncrement();` 记下原位置增量，为后面恢复做准备。这段代码体现了过滤器实现的基本功：先探上游、再处理、把结束状态如实传递。

### 第四步：captureState 暂存原词元

当 `withOriginal=true` 时，代码先 `posAtt.setPositionIncrement(0)` 把位置增量改成 0，再 `save = captureState()`。`captureState()` 把当前所有属性（此时 `CharTermAttribute` 还是原词文本）快照下来。位置增量改成 0 的用意是：这个原词元稍后恢复时，位置与紧接着返回的反转词元相同。若 `withOriginal=false`，这一段被跳过，`save` 一直是 null，一个上游词元只产出一个反转词元——索引空间省一半，但原词不再可查，只适合"这个字段永远只用通配查"的极端场景。默认值 `true` 是稳妥选择，代价是空间翻倍。

### 第五步：追加标记字符并整段反转

接着 `char[] buffer = termAtt.resizeBuffer(oldLen + 1);` 把词元缓冲区扩一位，`buffer[oldLen] = markerChar;` 在末尾写上标记字符，再 `reverse(buffer, 0, oldLen + 1);` 把包括标记字符在内的整段反转。以 `running` 为例，缓冲区先变成 `running\u0001`，反转后变成 `\u0001gninnur`——标记字符跑到最前面。`reverse` 是静态工具方法，内部对代理对做特殊处理，保证非 BMP 字符不被拆坏。之后 `posAtt.setPositionIncrement(origOffset);` 把位置增量恢复成原值，`termAtt.copyBuffer(buffer, 0, oldLen + 1);` 把反转结果写回属性，`return true` 交给下游。此时下游拿到的是反转词元，而原词元还静静躺在 `save` 里。

### 第六步：restoreState 补回原词元

下一次 `incrementToken()` 进来，第一行的 `if (save != null)` 成立：`restoreState(save)` 把属性恢复成快照时的状态——文本是原词 `running`，位置增量是刚才设的 0；`save = null` 清空；`return true`。于是同一个上游词元产出的两个下游词元依次是：反转词元（位置增量 `origOffset`)、原词元（位置增量 0）。**先反转、后原词，且后者的位置增量为 0**。值得注意的是类注释写的是"先原词后反转词"，与代码的先后正好相反——读代码时以 `save` 的存取顺序为准。位置增量为 0 让两个词元同位置，这对短语查询很重要：如果给原词元一个非零增量，`"running fast"` 这类短语会因为多出一个位置而对不上。`reset()` 方法把 `save` 清成 null，保证流复用时不残留上一次的状态。

### 第七步：查询入口 getWildcardQuery 分流

查询侧从 `SolrQueryParserBase.getWildcardQuery(field, termStr)` 进入。它先处理两个特例：`"*".equals(termStr)` 时，若是 `*:*` 或没有显式字段就返回 `newMatchAllDocsQuery()`，若是 `foo:*` 就返回 `getExistenceQuery(field)`——这两种都不需要反转机制。其余情况才进入反转逻辑：先 `FieldType fieldType = schema.getFieldType(field);`，再 `termStr = analyzeIfMultitermTermText(field, termStr, fieldType);` 用多词项分析器把查询词归一化（这一步只处理词元，不改变通配结构）。然后 `ReversedWildcardFilterFactory factory = getReversedWildcardFilterFactory(fieldType);` 拿到该字段的反转工厂。这一步是反转能否启用的闸门：工厂为 null 就直接走到方法末尾 `return newWildcardQuery(new Term(field, termStr))`，退回普通通配查询。

### 第八步：从索引分析链里发现工厂并缓存

`getReversedWildcardFilterFactory` 是"查询侧知道索引侧配了反转"的桥梁。它用 `leadingWildcards` 这个 `Map<FieldType, ReversedWildcardFilterFactory>` 做缓存：先 `fac = leadingWildcards.get(fieldType)`，若 `fac != null || leadingWildcards.containsKey(fieldType)` 就直接返回（后者覆盖"查过但确实没有"的情况，避免重复扫链）。首次查某类型时，`Analyzer a = fieldType.getIndexAnalyzer();`，`if (a instanceof TokenizerChain tc)` 才继续——自定义 analyzer 即使配了反转过滤器也发现不了，这是实现的边界。然后 `TokenFilterFactory[] factories = tc.getTokenFilterFactories();` 遍历，`if (factory instanceof ReversedWildcardFilterFactory) { fac = ...; break; }`。最后 `leadingWildcards.put(fieldType, fac)` 连 null 一起缓存。这套缓存让"字段有没有反转"的判定在解析器生命周期里只做一次。

### 第九步：shouldReverse 判定要不要反转

找到工厂后，`getWildcardQuery` 并不无条件反转，而是调 `factory.shouldReverse(termStr)`。这个方法的判定链值得逐条看：先用 `indexOf('?')` 与 `indexOf('*')` 找第一个通配符位置 `posQ` / `posA`，两者都为 -1 就 `return false`——**不含通配符的查询词永不反转**，这是工厂类注释明确写的保证。接着用 `lastIndexOf` 找最后的通位符位置，取较大者为 `lastPos`；再用 `posQ` 与 `posA` 的较小者（都有时）作为代表位置 `pos`。然后 `if (len - lastPos < minTrailing) return false;`——尾部字符太少就拒绝反转，这是性能护栏。之后三条触发条件依次判断：`posQ < maxPosQuestion`（前导问号）、`posA < maxPosAsterisk`（前导星号）、`maxFractionAsterisk > 0 && pos < len * maxFractionAsterisk`（星号落在前段比例内）。注意位置比较用的是 0-based 的 `indexOf` 与 1-based 的默认值配合：`maxPosAsterisk=2` 时 `indexOf('*')` 为 0 或 1 都满足 `< 2`，正好覆盖前两个字符。任一条件成立就返回 true，否则 false。

### 第十步：构造反转自动机或排除误命中

`shouldReverse` 为 true 时，代码先把查询词转成自动机：`Automaton automaton = WildcardQuery.toAutomaton(term, Operations.DEFAULT_DETERMINIZE_WORK_LIMIT);`。然后 `Operations.concatenate(List.of(automaton, Automata.makeChar(factory.getMarkerChar())))` 把"匹配标记字符"接到末尾，再 `Operations.reverse(automaton)` 整体反转。这个反转自动机去匹配索引里的反转词项——原本"以 ing 结尾"的语义在反转空间里变成"以 markerChar+gni 开头"，正好命中 `\u0001gninnur` 这类词项。`shouldReverse` 为 false 时（工厂激活但查询不该反转，如 `foo*bar`），代码走另一条：`falsePositives = concatenate(markerChar, makeAnyString())`，然后 `Operations.minus(automaton, falsePositives, ...)` 把"以标记字符开头的反转词项"从匹配集合里减掉，避免它们成为误命中。这是反转字段的必要性防护：既然索引里存了两类词项，普通通配查询就得主动把反转词项排除掉。

### 第十一步：AutomatonQuery 包装与透明外观

反转完毕后代码 `return new AutomatonQuery(term, automaton) { ... };`，并覆写 `toString(String field)`：从 `getField().equals(field)` 判断是否输出字段名，然后 `buffer.append(term.text())`。覆写的目的是让查询在日志与调试输出里看起来还是用户写的原查询串（`*ing`），而不是暴露内部那台反转自动机。这个"外观透明、内里反转"的包装对运维很友好——看 `toString` 不会误以为查询被改写了。若工厂为 null，方法末尾返回的是 `newWildcardQuery(new Term(field, termStr))`，走 Lucene 原生通配；两者对外行为一致，只是命中路径不同。

### 第十二步：范围查询的下界防护

反转过滤器还会波及范围查询。`isRangeShouldBeProtectedFromReverse(field, part1)` 先 `checkNullField(field)`、`SchemaField sf = schema.getField(field)`，然后 `return part1 == null && getReversedWildcardFilterFactory(sf.getType()) != null;`。`getRangeQuery` 据此决定：若需要保护，就把下界换成 `REVERSE_WILDCARD_LOWER_BOUND`（标记字符+1），并把 `startInclusive` 强制为 true（`startInclusive || reverse`）。因为所有反转词项都以标记字符（码点约 1）开头，都小于下界哨兵（码点约 2），于是被挡在范围之外。这一步容易被忽略，但少了它，像 `[* TO 100]` 这样的无下界范围查询就会把一堆反转词元当普通数值/文本卷进来。**反转通配不是一个孤立的过滤器，它要求在通配、范围两条查询路径上都做配套处理**。

### 第十三步：前缀查询走常量评分的独立路径

反转过滤器只解决通配符查询的后缀问题，纯前缀查询 `run*` 并不经过 `getWildcardQuery` 的反转分支，而是由 `getPrefixQuery(field, termStr)` 处理。它同样先 `analyzeIfMultitermTermText(field, termStr, schema.getFieldType(field))` 做多词项归一化，然后 `return newPrefixQuery(new Term(field, termStr));`。源码注释明确写"Solr has always used constant scoring for prefix queries"——前缀查询不参与评分计算，所有命中文档得分相同。这条路径与反转无关，因为反转词项都以标记字符开头，前缀 `run` 本来就该去原词项里做前缀扫描，无需反转。理解这条分流的价值在于排查：用户若抱怨"前缀查询命中了反转词元"，答案是不必要的担心——`run*` 走的是 `newPrefixQuery`，压根不碰标记字符那套自动机；真正需要 `minus(falsePositives)` 排除反转词项的，是 `getWildcardQuery` 在工厂激活但 `shouldReverse=false` 的那条分支。

### 第十四步：字段没启用反转时的完整回退

把整条判定链反向走一遍，能看清"没配反转过滤器"时的行为。`getReversedWildcardFilterFactory(fieldType)` 扫索引分析链找不到 `ReversedWildcardFilterFactory`，往 `leadingWildcards` 缓存里记入 null（用 `containsKey` 与"没查过"区分）。`getWildcardQuery` 拿到 factory 为 null，跳过整段自动机变换，直接走末尾的 `newWildcardQuery(new Term(field, termStr))`。这时 `*ing` 交给 Lucene 原生 `WildcardQuery`，它只能用标准的词项枚举逐个判断后缀——功能照样正确，只是慢。这个回退说明反转通配是纯优化：**配了它，后缀通配从全表扫描降为前缀段扫描；没配它，语义不变，代价回到 O(全词项)**。同理，`getRangeQuery` 里 `isRangeShouldBeProtectedFromReverse` 因 factory 为 null 返回 false，范围查询也不必换下界哨兵——因为索引里根本没有反转词元需要防。整套机制的开与关，都收敛到"索引分析链里有没有这个工厂"这一个事实上。

### 第十五步：多词项分析器先归一化再判定

反转判定之前还有一道前置工序 `analyzeIfMultitermTermText(field, part, fieldType)`。它的门槛写在源码里：字段类型必须是 `TextField` 且 `getMultiTermAnalyzer()` 非空，否则原样返回。满足条件时调 `TextField.analyzeMultiTerm(field, part, multiAnalyzer)` 拿到 `BytesRef`，结果为 null 就退回原串，否则 `out.utf8ToString()`。`getWildcardQuery` 正是先跑这一步，再把归一化后的 `termStr` 交给 `shouldReverse` 与自动机构造。这样做的原因在于多词项分析器（通常是 `KeywordTokenizer` 加 normalize 过滤器，见分析链那页）会把整段查询词按小写化等规则归一，却保留通配符字符本身——于是 `shouldReverse` 用 `indexOf('*')` 判断的位置是在归一化后的文本上算的，而自动机也基于同一份归一化文本生成，判定与匹配用的是同一形态。注意这道工序与反转是正交的：即使字段没配反转工厂，`getWildcardQuery` 也会先归一化再退回原生通配。它保证了"配了反转"与"没配反转"两条路径看到的是同一份查询词形态，不会因为多了一层分析而产生语义漂移。

## 一次操作里数据怎么变

跟踪查询 `*ing` 在一次后缀通配检索里的数据流，看五个量：查询词、判定结果、自动机、命中词项、最终结果。

| 阶段 | 输入 | 输出 | 改了什么 |
|---|---|---|---|
| 解析查询 | 查询串 `title:*ing` | `termStr = "ing"`，通配结构保留在自动机里 | 拆出字段与词项模式 |
| 发现工厂 | `FieldType` | `ReversedWildcardFilterFactory`（索引链里有） | 确认字段启用反转 |
| 反转判定 | `termStr = "*ing"` | `shouldReverse` 返回 true（前导 `*`、尾部 3 字符足够） | 决定走反转路径 |
| 自动机变换 | `WildcardQuery.toAutomaton("*ing")` | 末尾接标记字符后整体反转 | 语义从后缀匹配变反转前缀匹配 |
| 命中词项 | 反转词项 `\u0001gninnur` | 原文档 `running` 被命中 | 反转词项与原词项同位置 |

把这张表再往实现深处对一层：查询词 `*ing` 里的 `*` 并不会出现在 `term` 的文本里，`termStr` 经 `analyzeIfMultitermTermText` 归一化后交给 `WildcardQuery.toAutomaton`，通配符结构已经被编进自动机的转移边里。`shouldReverse` 看到的 `termStr` 是原始带 `*` 的字符串，所以它才能用 `indexOf('*')` 判断前导位置；而构造出的自动机描述的是"任意前缀 + ing"这个语言，接上标记字符、整体反转后变成"标记字符 + gni + 任意后缀"，正好覆盖索引里所有反转词项。换句话说，判定用字符串、匹配用自动机，两者各司其职。

三个观察点。**第一，索引侧的双份条目是查询侧反转的前提**：如果索引时没挂 `ReversedWildcardFilter`，词项字典里没有 `\u0001...` 开头的条目，查询侧就算反转了自动机也匹配不到任何东西。**第二，`shouldReverse` 是一道性能闸门**：`minTrailing=2` 保证反转后的前缀至少有 2 个字符，`*ing` 有 3 个尾部字符所以放行；像 `*a` 这种尾部只有 1 个字符的查询会被拒绝反转，回退到全词项扫描——反转它反而更慢。**第三，普通通配查询必须排除反转词项**：因为反转字段里同时存在两类词项，`foo*` 这样的普通前缀查询如果不做 `minus(falsePositives)`，就会把以标记字符开头的反转词项也算进去，产生误命中。这三点合起来说明：反转通配是以"索引时多写一份 + 查询时两套路径各自处理"换来的能力，任何一半缺失都会导致召回错误。

## 关键取舍

**源码事实**：`withOriginal=true` 时词元数翻倍，类注释明说倒排表与词项字典按比例增长；`shouldReverse` 用 `minTrailing=2` 拒绝尾部字符过少的反转；`getReversedWildcardFilterFactory` 只看索引分析链且按 `FieldType` 缓存判定；`getWildcardQuery` 反转时走 `AutomatonQuery`，不反转时做 `minus(falsePositives)` 排除反转词项；范围查询用 `REVERSE_WILDCARD_LOWER_BOUND` 做下界防护。

**架构推论**：用"索引多写一份"换"查询能走前缀扫描"，把 O(全词项) 的后缀匹配降到 O(前缀段)。空间接近翻倍是最直接的成本，字段基数越高、词越长，多出来的倒排越可观。所以反转过滤器只应该配在真正需要后缀通配的字段上，而不是给所有文本字段无脑开启。

**取舍点**：`shouldReverse` 只反转前导通配符，不反转中间通配。这是有意的——`foo*bar` 反转成 `rab*oof` 后依然是中间通配，前缀扫描帮不上忙，白付反转代价。`maxFractionAsterisk` 默认 0.0f 正是把这条附加触发关掉，交给用户按需微调。默认值的选择体现了"宁可少反转、不做无效反转"的保守立场。

**取舍点**：`withOriginal=false` 能省一半索引空间，但原词项不再存在，等于声明"这个字段只用于通配查询"。灵活性换空间，适合日志摘要、一次性检索字段这类场景；通用文本字段几乎都该留默认 true。

**架构推论**：反转只在索引分析链里发现，导致自定义 analyzer 无法享受此机制——`getReversedWildcardFilterFactory` 的 `instanceof TokenizerChain` 是硬门槛。这是实现耦合带来的限制，配置自定义 analyzer 的用户需要知道这条路走不通。

## 边界与常见误解

- **以为反转过滤器配在查询分析器也会生效**：其实 `getReversedWildcardFilterFactory` 只查 `fieldType.getIndexAnalyzer()` 的过滤器链；配在 `type="query"` 里查询侧发现不了，索引里存了反转词元却没人查，白占空间。
- **以为查询词会被字符串反转**：其实 `getWildcardQuery` 是在 `WildcardQuery.toAutomaton` 生成的自动机上做 `Operations.concatenate` + `Operations.reverse`，不是 `StringBuilder.reverse()`；`AutomatonQuery.toString()` 还把外观还原成原查询串。
- **以为任何带 `*` 的查询都会反转**：其实 `shouldReverse` 先排除无通配符词，再用 `minTrailing` 拒绝尾部字符过少的词，只放行前导通配符；`foo*bar`、`*a` 都不会反转。
- **以为反转词项和原词项在不同位置**：其实 `withOriginal=true` 时原词元的位置增量被设成 0，与反转词元同位置；这正是短语查询不会错乱的原因。
- **以为开了反转后普通前缀查询也能直接用**：其实 `getWildcardQuery` 在工厂激活但 `shouldReverse=false` 时会走 `minus(falsePositives)` 主动排除反转词项，否则会把 `\u0001...` 开头的词元算成误命中。
- **以为反转通配只影响通配查询**：其实 `getRangeQuery` 还要用 `REVERSE_WILDCARD_LOWER_BOUND` 把无下界范围的下界顶到所有反转词项之上，否则范围查询会混入反转词元；这是一个容易漏掉的配套改动。
- **以为 `reverse()` 是简单首尾交换**：其实它对 UTF-16 代理对做特殊保持，避免拆坏非 BMP 字符；裸交换会破坏表情等代理对字符。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/analysis/ReversedWildcardFilter.java` | `incrementToken` / `reverse` | 索引时产出反转词元与同位置原词元 |
| `solr/core/src/java/org/apache/solr/analysis/ReversedWildcardFilterFactory.java` | `shouldReverse` / `getMarkerChar` | 判断查询是否反转、暴露标记字符 |
| `solr/core/src/java/org/apache/solr/parser/SolrQueryParserBase.java` | `getWildcardQuery` / `getReversedWildcardFilterFactory` | 查询侧构造反转自动机与发现工厂 |
| `solr/core/src/java/org/apache/solr/parser/SolrQueryParserBase.java` | `isRangeShouldBeProtectedFromReverse` / `REVERSE_WILDCARD_LOWER_BOUND` | 范围查询的下界防护 |
| `solr/core/src/java/org/apache/solr/analysis/TokenizerChain.java` | `getTokenFilterFactories` / `createComponents` | 索引链挂上反转过滤器 |

## 参考

- [Apache Solr 源码仓库](https://github.com/apache/solr)
- [Solr 参考指南：过滤器与通配符查询](https://solr.apache.org/guide/solr/latest/indexing-guide/filters.html)
- [Lucene ReversedWildcardFilter 文档](https://lucene.apache.org/core/9_0_0/analysis/common/org/apache/lucene/analysis/reverse/ReversedWildcardFilterFactory.html)
- [Solr ReversedWildcardFilterFactory SPI 说明](https://solr.apache.org/guide/solr/latest/indexing-guide/filters.html#reversedwildcardfilterfactory)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的倒排索引：主核按词项前缀组织倒排表，前缀查询走范围扫描，后缀匹配本就没有捷径。Solr 的反转通配给出了一个通用思路——**当查询形态与索引组织方向不一致时，可以把数据按另一种方向再组织一份，让问题在变换后的空间里变简单**。这与向量库里为不同度量建不同索引、为近似检索加量化索引是同一种工程权衡。

**其一，变换要双向配套。** 反转词元必须在索引侧写入、查询侧判定、范围侧防护三处都处理，缺一处就召回错误。agent 系统里给提示做归一化（如小写化、去标点）时同理：写入记忆与检索记忆必须走同一套归一化，否则两边对不上。

**其二，成本要显式记账。** `withOriginal=true` 让索引接近翻倍，这是一个明写在类注释里的代价。agent 给文档建多路索引（关键词、向量、摘要）时也该把每路的存储与更新成本摆出来，而不是默认"多建索引总没错"。

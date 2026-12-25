---
project: bleve
feature: facet-builder-total-missing-other
title: "分面计数器的三本账：Total 是访问数，Missing 是没命中值，Other 靠差值"
page_type: feature
schema_version: 2
refs:
  - path: search/facets_builder.go
    symbols: [FacetBuilder, FacetsBuilder, Add, RequiredFields, StartDoc, UpdateVisitor, EndDoc, Results, TermFacets, NumericRangeFacets, DateRangeFacets, FacetResult, Merge, Fixup, FacetResults]
  - path: search/facet/facet_builder_terms.go
    symbols: [TermsFacetBuilder, NewTermsFacetBuilder, SetPrefixFilter, SetRegexFilter, UpdateVisitor, StartDoc, EndDoc, Result]
  - path: search/facet/facet_builder_numeric.go
    symbols: [NumericFacetBuilder, NewNumericFacetBuilder, AddRange, UpdateVisitor, Result]
  - path: search/collector/topn.go
    symbols: [SetFacetsBuilder, FacetResults, updateFieldVisitor, neededFields]
---

# 分面计数器的三本账：Total 是访问数，Missing 是没命中值，Other 靠差值

## 先讲个场景

在搜索结果里给一个字段做分面统计时，最容易只注意命中的那些取值：品牌上有三种，各有多少条。可是结果里往往还有「这个字段没有值」和「值不在我们列出的前几名」两类文档，总数又和「命中的计数」对不上。把三者混成一个数，就会出现「分面计数加起来小于命中总数」却找不到零头的困惑。

更麻烦的是三种分面的口径并不一样：词项分面按访问到的词项计次，数值与日期分面只在真正落进某个范围时才计次，一个值可以同时落进多个团。若不先问清这份结果来自哪种构建器，把 `Total` 横向比较就会得出矛盾结论。Bleve 的分面实现让这件事变成三次独立的记账：收集器对每条命中调用 `StartDoc`，对文档值逐项调用 `UpdateVisitor`，在结束一条文档时调用 `EndDoc`。

Bleve 的分面实现让这件事变成三次独立的记账：收集器对每条命中调用 `StartDoc`，对文档值逐项调用 `UpdateVisitor`，在结束一条文档时调用 `EndDoc`；最后 `Result` 把 `Total`、`Missing` 与 `Other` 一并写到同一份结果对象。请求侧的 `size` 决定只展示前几名，被截掉的那些计数并不消失，而是并入 `Other`。本页只讨论这几个数与字段值的计数规则，不涉及排序或高亮。

## 一句话职责

`FacetsBuilder` 按字段把「同一条命中触发的多个分面」分成一组；`UpdateVisitor(field, term)` 只把对应字段的词项交给该组构建器。`TermsFacetBuilder` 读词项、过滤前缀与正则、累积每个取值的次数；`NumericFacetBuilder` 从前缀编码数字还原成浮点，再按各自定义的范围做 `min <= v < max` 的判定。两者都以 `(Total, Missing, Other)` 与各自的项列表给出结果，`FacetResult::Fixup` 在合并后再做排序与截断，把溢出部分累计进 `Other`。

## 机制是什么

### 三本账各自在不同阶段被写

每条命中进入收集器时，`StartDoc` 把「本行是否见到值」的标志清成假；值访问时 `UpdateVisitor` 把该值计入，并把标志置真；`EndDoc` 在标志仍为假时把 `Missing` 加一。所以缺失与出现过的值不是同一个计数器：一条文档既没有该字段，或字段存在但没有可取的值时，它不进入任何取值桶，却会进 `Missing`。`Total` 的定义则随构建器而异：这与「命中总数」并非同一个数。

`TopNCollector::SetFacetsBuilder` 在注册时把分面需要的字段名并入 `neededFields`，若已有就不重复追加；收集阶段再把同一个值访问回调分给分面构建器与排序器。这意味着同一个字段可能既用于分面又用于排序，而 `neededFields` 只表达「这些字段需要由文档值读取器读出来」，不区分两者的用途。

<figure class="wiki-viz" data-viz="bleve-f16-facet-accumulate" data-kind="flow-chart" data-title="一条命中从 StartDoc 到 EndDoc：值访问只触碰该字段的构建器，未见值只加 Missing"></figure>

### 词项分面与数值分面的「总数」口径不同

`TermsFacetBuilder::UpdateVisitor` 在最前就把 `fb.total++` 加一，然后才判断前缀与正则是否匹配；因此 `Total` 统计的是「访问到的词项个数」，包括被过滤器挡下的那些。数值构建器不是这样：它只在解析成功、位移为 0 并且落入某个范围时才 `total++`，不同范围各加一次，所以一个落在两个范围上的值会让 `Total` 加两次。两者都可以称为 `Total`，但它表示的量不同，把两种分面的 `Total` 相互比较没有意义。

## 数据结构长什么样

### 构建器、结果对象与聚合容器的分工

| 对象 | 持有的内容 | 在本页的用途 |
|---|---|---|
| `FacetsBuilder` | 名称、`facets` 列表、`facetsByField` 映射、`fields` 列表 | 一次请求的登记表；`UpdateVisitor` 靠 `facetsByField` 只给该字段的构建器，避免其他字段的分面被误加。 |
| `FacetBuilder` 接口 | `StartDoc`、`UpdateVisitor`、`EndDoc`、`Result`、`Field`、`Size` | 不同分面共用同一生命周期；接口不规定「同一个值是否可被多个范围重复计数」，那属于具体实现。 |
| `TermsFacetBuilder` | `field`、`size`、`prefixBytes`、`regex`、`termsCount`、`total`、`missing`、`sawValue` | 前缀与正则过滤在建桶时做，`term` 转字符串只在匹配后才发生。 |
| `NumericFacetBuilder` | `field`、`size`、`termsCount`、`ranges`、`total`、`missing`、`sawValue` | 范围是预先登记的 `(名称, min, max)`，命中时按名称计次。 |
| `FacetResult` | `Field`、`Total`、`Missing`、`Other`、`Terms`、`NumericRanges`、`DateRanges` | 三者与三类条目共存，未要求恰好只填其中一类。 |
| `TermFacets`、`NumericRangeFacets`、`DateRangeFacets` | 条目切片与查找表、排序接口 | `Add` 按命名合并计数；`Fixup` 排序后截断并把溢出计入 `Other`。 |

`TermFacets::Add` 用一个 `termLookup` 找同名条目，命中就把计数加到已有对象；数值与日期分面的 `Add` 则用 `Same` 比较 `Min/Max` 或 `Start/End` 的指针与取值。指针为 `nil` 表示边界不限，`Same` 对 nil 与非 nil 的差异单独判断，所以「只有下界」和「只有上界」不会被当成同一条。命名相同但边界不同的两个范围会各占一项，而不是合并。

`TermFacets` 的 `Len` 对 nil 接收者返回零，`Terms` 也对 nil 返回空切片，这让 `FacetResult::Size` 在只有数值或日期条目时仍能计算而不崩溃。这类防御性写法掩盖了一个事实：结果对象并不保证三类都已被填充，读取方要按字段名先判断哪一类存在，再去排序或做数量统计。

### 日期范围分面把「零时刻」当作边界不限

`DateTimeFacetBuilder` 与数值构建器同构：它同样先看 `PrefixCoded` 的 `Shift()==0`，再用 `time.Unix(0, i64)` 还原时间，然后逐范围判断。区间条件是「起点是零值，或 `t` 不早于起点」且「终点是零值，或 `t` 严格早于终点」——起闭终开，与数值范围一致。`Result` 输出 `DateRangeFacet` 时也是先检查零值再格式化：零起点的范围不带 `Start` 字段，零终点不带 `End`，与 `Same` 按指针比较的规则对齐。日期分面的 `total` 与数值分面相同，只在真正落入某个范围时才增加。

`FacetsBuilder` 的 `Add` 会把同一个构建器的 `Field()` 变量加进 `fields`，`RequiredFields` 直接返回这份切片，因此同一字段被两个分面登记时会出现两次同名字段。`SetFacetsBuilder` 在追加到 `neededFields` 前逐项查重，所以重复名字在那里被折叠成一个读取需求，而 `RequiredFields` 本身不做去重。这一处差别的后果是：读取器只按去重后的字段集合取一次值，但分面构建器仍按自己的分组各记一次。

## 怎么实现的

### 过滤发生在计入之前，但 Total 已经算过了

词项构建器先做零分配的 `bytes.HasPrefix` 与 `regexp.Match` 检查；不匹配直接返回，因此词项不会进入 `termsCount`，`sawValue` 也不会被置真。只有全通过之后，才把 `term` 转成字符串并插入计数表。这样一来，一条只有不匹配取值的文档在结束时仍会增加 `Missing`，即便它确实在字段上有值；而 `Total` 已经在每次访问中加过一。前缀与正则只是限制进入分桶的词项，不是定义「有没有值」的依据。

### Result 给出的是初值，Fixup 才是截断点

术语构建器的 `Result` 遍历全部计数，构造 `TermFacet`，然后 `sort.Sort` 按次数降序、同次数按词项升序，再截到「`size` 与已有条数较小」处；截断后的余项计数立即合成 `Other = total - 保留项之和`。如果 `size` 大于条目数，则只截到条目数，此时 `other` 可能为零，也可能因过滤掉了词项而仍为正值。数值构建器走同样的三步，只是以范围名与次数排序，并且在 `size` 小于范围条目数时才截断。

`FacetResult::Fixup` 是另一条截断路径，服务于合并后的结果：它按当前 `TermFacets`、`NumericRanges` 或 `DateRanges` 的顺序依次检查（源码是 `if / else if`），排序后把超出 `size` 的部分合计进 `Other`，并把切片缩短。若三类里同时存在，本次 `Fixup` 只处理非空的第一类，另两类在该次调用里不参与排序与截断。

<figure class="wiki-viz" data-viz="bleve-f16-facet-three-books" data-kind="matrix-grid" data-title="一次 Result 与一次 Fixup：Total、Missing、Other 的来源并不都在同一处"></figure>

### 合并是逐名字、逐条目相加

`FacetResults::Merge` 对另一个结果的每个名字，若当前没有就直接挂上对方对象，有就调 `FacetResult::Merge`：`Total`、`Missing`、`Other` 先加，词项按名合并、范围按边界合并。第一条「没有就直接挂上」不是复制一份，而是把对方的 `*FacetResult` 引用存进本表；之后的合并会修改该对象。`FacetResults::Fixup` 只对指定名字做截断，名字不存在则什么都不做，不返回错误。

## 一次操作里数据怎么变

设请求只有一条命中，品牌字段在两个词项上出现过；分面 `size` 为 1，并设了前缀 `b`。收集器先 `StartDoc`，随后访问 `brand:android` 与 `brand:banana`：两次都有 `total++`，前缀 `b` 对两者都通过，`sawValue` 为真，`termsCount` 得 `{android:1, banana:1}`。`EndDoc` 不加 `Missing`。`Result` 先排序，同次数按词项升序，`android` 居前，`size=1` 截到一项，`Other = 2 - 1 = 1`。

再加一条同字段值为 `brand:cherry` 的命中。它同样通过前缀，计数变为三者各 1；排序仍在同次数下按词项升序，`Fixup` 或 `Result` 都会把 `banana` 与 `cherry` 的合计计入 `Other`，即 `3 - 1 = 2`。若该条命中有一个前缀不满足的值 `carpet`，`UpdateVisitor` 仍然 `total++` 但会提前返回，`sawValue` 不会因为这一项而置真；若它没有其他通过的值，它在 `EndDoc` 时被记为 `Missing`，同时仍使 `Total` 变大。这个组合很容易被误算成「该文档已计入某个桶」。

换一条数值范围分面：字段上两个值 3 与 7，范围 `low` 为 `[0,5)`、`high` 为 `[5,10)`。访问 3 时 `PrefixCoded` 解出 `Shift()==0` 才继续，落在 `low`，`termsCount["low"]` 加一、`total` 加一；访问 7 落在 `high`，同样各加一。若某一文档同时落进两个重叠范围，两个范围都会各计一次，`Total` 也随之计两次；这与「一个文档只算一次」的直觉相反。

还要注意 `Total` 只在落进至少一个范围时才增长：一个数值虽能解码，却不在任何已登记区间内，它既不进桶也不加 `Total`，而 `sawValue` 已在入口置真，所以也不进 `Missing`。这与词项分面「每个访问都加 `Total`」的口径正好相反。两个构建器面对「有值但未被采用」时，词项分面把它算进 `Total`、也可能算进 `Missing`，数值分面则两边都不算。读结果时若不加区分，同一份数据换一种分面就会出现不同总数。

三种构建器的公共部分只有生命周期与结果对象，计数规则各自独立：词项按访问次数、数值与日期按命中范围次数。`FacetsBuilder::Results` 遍历登记表时只按名称取 `Result()`，不会把三种口径换算成一个统一量；调用方若把两张不同分面的 `Total` 相加或相减，得到的就是一个没有定义的新数字。

## 关键取舍

- **用三条计数器分开描述三种「不在桶里」。** `Missing` 只管「没见到通过过滤的值」，`Total` 管访问口径，`Other` 管截断与未展示部分，三者由差值拼出一个自洽的画像。代价是读结果的人必须知道该构建器的 `Total` 口径，否则会把三个不等于当作数据矛盾。
- **过滤在计数表之前、`Total` 之后。** 前缀与正则用字节匹配，避免把不相关词项转成字符串；代价是它们不影响 `Missing` 的判定，一条字段有值但全被过滤掉的文档仍会被记作缺失。
- **截断有两处，且行为不必相同。** `Result` 每类分面都能自行截断并计算 `Other`；合并后的 `Fixup` 只处理第一类非空的分组。把二者当成同一个动作，会在混合结果里漏掉 `NumericRanges` 或 `DateRanges` 的 `Other` 调整。

## 边界与常见误解

- **`Total` 不等于命中条数，也不等于桶内计数之和。** 词项分面的 `Total` 是访问次数，数值分面只在通过前缀编码与范围检查时增加；两者都可能大于或小于「结果条数」。要得到「属于这类值的文档数」需要另做统计，分面结果提供的是按各自口径的计数。
- **`Missing` 只表示没有通过的值。** 一条文档在该字段上有值、但全部被前缀或正则过滤，或者数值无法解为 `Shift()==0`，都算 `Missing`；反之，只要有一个值通过，`Missing` 就不增加。它与「字段在映射里没有被索引」是两件不同的事，后者不会进入本收集器。
- **`Other` 是差值，不是另一个精确桶。** 它混合了两种来源：被 `size` 截掉的条目，以及因过滤未进入计数表的访问。若有命名重复的条目被 `Add` 合并，尚在展示范围的计数也可能因同次数排序而被挤到 `Other`；单看某个条目的 `Count` 无法还原原始访问序列。
- **结果对象可同时装多类条目，截断却只认第一类。** `Result` 对各自构建器只填自己那一类，但 `Merge` 与 `Fixup` 接收的是共享的 `FacetResult`；若合并后 `Terms` 与 `NumericRanges` 都不为空，`Fixup` 的 `if / else if` 只处理 `Terms`，数值范围的排序与 `Other` 调整留在原状态。跨分片合并一个本应已截断的结果时，需要显式确认哪一类先被处理。

## 源码落点

- [分面的统一生命周期与合并、截断](/D:/opensource-repos/search/bleve/search/facets_builder.go#L45-L411)：接口、`FacetsBuilder`、三类条目容器，以及 `Merge`、`Fixup`、`Results`。
- [词项分面](/D:/opensource-repos/search/bleve/search/facet/facet_builder_terms.go#L34-L157)：`Total` 在过滤前递增、前缀与正则的字节检查、`Result` 的排序与截断。
- [数值范围分面](/D:/opensource-repos/search/bleve/search/facet/facet_builder_numeric.go#L43-L157)：前缀编码还原、范围判定的半开区间，以及多范围重复计数。
- [收集器接入分面](/D:/opensource-repos/search/bleve/search/collector/topn.go#L315-L330)：`neededFields` 合并与值访问回调的分派。
- [分面时间的两个入口](/D:/opensource-repos/search/bleve/search/collector/topn.go#L652-L669)：`SetFacetsBuilder` 只补字段名，`FacetResults` 由构建器的 `Results` 给出。

## 参考

- [Bleve 分面构建与结果合并](https://github.com/blevesearch/bleve/blob/master/search/facets_builder.go)：本页依据的源码位置；未在本机构建 Bleve 或运行其分面测试。
- [Bleve 搜索结果与收集器](https://github.com/blevesearch/bleve/blob/master/search/collector/topn.go)：分面字段如何并入读取器所需字段的入口；不将单次收集等同于跨分片合并。

## 与主核 / AI 的关系

用分面做数据画像时，`Total`、`Missing`、`Other` 各回答一个不同的问题：有多少次值访问、多少条命中没有可用值、多少计数被折叠。把它们当成同一份「状态汇总」，会让检索质量判断建立在错误分母上。模型如果依赖某字段的分布去挑选上下文，应知道这些数来自哪类构建器与哪种截断，并且不与主核的统计或向量检索的相似度分数互换。

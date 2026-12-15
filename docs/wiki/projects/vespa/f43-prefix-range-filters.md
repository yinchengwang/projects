---
project: vespa
feature: prefix-range-filters
title: 前缀与范围项：Prefix、Range与集合过滤
page_type: feature
schema_version: 2
refs:
  - path: container-search/src/main/java/com/yahoo/prelude/query/PrefixItem.java
    symbols: [PrefixItem, getItemType, toProtobuf, stringValue]
  - path: container-search/src/main/java/com/yahoo/prelude/query/IntItem.java
    symbols: [IntItem, parseAndAssignLimits, setLimits, toExpression, getHitLimit, toProtobuf, from]
  - path: container-search/src/main/java/com/yahoo/prelude/query/RangeItem.java
    symbols: [RangeItem, getFrom, getTo]
  - path: container-search/src/main/java/com/yahoo/prelude/query/Limit.java
    symbols: [Limit, isInclusive, toRangeStart, toRangeEnd, isInfinite]
  - path: container-search/src/main/java/com/yahoo/prelude/query/MultiRangeItem.java
    symbols: [MultiRangeItem, addPoint, addRange, sortedRanges, overlap, overPoints, overRanges]
  - path: searchlib/src/vespa/searchlib/query/proto_tree_converter.hpp
    symbols: [handle, addPrefixTerm, addRangeTerm, ItemPrefixTerm, ItemIntegerRangeTerm, ItemFloatingPointRangeTerm]
  - path: searchlib/src/vespa/searchlib/query/numeric_range_spec.h
    symbols: [NumericRangeSpec, lower_inclusive, upper_inclusive, with_diversity]
  - path: searchlib/src/vespa/searchlib/attribute/string_matcher.cpp
    symbols: [StringMatcher, lookup_in_dictionary, prefix_lookup_comparator, lookupRange]
  - path: searchlib/src/vespa/searchlib/attribute/postinglistsearchcontext.cpp
    symbols: [PostingListSearchContext, lookupRange, lookupTerm, lower_bound]
  - path: searchlib/src/vespa/searchlib/attribute/attribute_blueprint_factory.cpp
    symbols: [visit, AttributeFieldBlueprint, CreateBlueprintVisitor, visit_wset_or_in_term]
---

# 前缀与范围项：Prefix、Range与集合过滤

## 先讲个场景

你在做一个商品搜索框，输入到一半就想看到结果：用户输入 `wireless`，希望把 `wireless charger`、`wireless mouse`、`wireless earbuds` 全捞出来，但不希望匹配 `wired`。与此同时筛选栏里还有三个条件——价格在 `[100;500]` 之间、评分大于 `4`、品牌属于一组选中的集合。如果把这些需求全交给通用词项和布尔组合去硬拼，你会遇到两个麻烦。

第一个麻烦是前缀。用通配符 `*wireless*` 或后缀表达式去做，往往要把字典里所有词都扫一遍逐个判断；词表一百万项，输入一个字符就全表扫一次，输入框做不到实时。Vespa 把这些需求做成了**专用查询项**：`PrefixItem` 声明"我要匹配词的开头"，容器侧序列化成 `ItemPrefixTerm` 下发，内容侧拿前缀去字典里做一次范围定位，命中词整段取出，不需要逐词比较。

第二个麻烦是开闭边界与集合。价格 `[100;500]` 到底含不含 500？`>4` 为什么是不含 4？品牌集合是一堆离散值，逐个 OR 起来在文档多时很慢。Vespa 用 `RangeItem` 表达带端点的数值范围、用 `Limit` 把"含不含端点"写死在项上、用 `MultiRangeItem` / `InItem` 把集合与区间压成紧凑结构交给属性列。这一页就从查询项的构造讲到字典与属性列上的落点，把"选对项为什么能走快路径、选错项为什么退化成扫描"讲清楚。

## 一句话职责

`PrefixItem`、`RangeItem`、`MultiRangeItem`、`InItem` 把三类过滤意图编码成专用查询项：前缀项经 `toProtobuf` 写 `ItemPrefixTerm`，内容侧用 `prefix_lookup_comparator` + `lookupRange` 在字典里取一段词区间；范围项把上下界与开闭标志写进 `NumericRangeSpec` 交给属性列；集合项压成多区间或多词交给属性倒排，各自避开全表扫描。

## 机制是什么

### 前缀是一次字典区间定位，不是逐词通配

普通词项 `WordItem` 在字典里查的是"这个词在不在"，命中一个词号就取一段 posting。前缀项不一样：它要的是"所有以这个词开头的词"。`StringMatcher::lookup_in_dictionary` 里分了两路——`_helper.is_prefix()` 为真时，先 `enum_store.prefix_lookup_comparator` 造一个只比较前 `_prefix_len` 个字符的比较器，再 `dict.lookupRange(comp, comp)` 让同一个比较器同时当下界和上界；否则走 `string_lookup_comparator` + `lookupTerm` 只查一个词。

`prefix_lookup_comparator` 的关键在 `EnumStoreStringComparator`：它带一个 `_prefix_len`，构造时若 `is_prefix` 就把查找值经 `FoldedStringCompare::size` 折成前缀长度，`less` 里调 `FoldedStringCompare::compareFoldedPrefix` 只比这段。于是字典这棵有序树里，所有共享该前缀的词在排序上连续排成一段，`lookupRange` 用 `lower_bound` 找到下界、`seekPast` 找到上界，中间整段就是命中集。**前缀比通配符便宜的全部原因就在这里**：比较只走一次二分定位，不逐词扫。

### 范围把开闭写进项，而不是交给数据判断

`IntItem` 用两个 `Limit` 字段 `from`、`to` 表达上下界，`Limit` 是不可变的，内含 `number`、`inclusive`、`infinite` 三位。构造函数里 `inclusive = inclusive || infinite`——无穷端点永远是包含的，避免出现"开无穷"这种无意义的边界。`parseAndAssignLimits` 把表达式串拆成几类：`<n` 是从负无穷到 n（不含 n）、`>n` 是从 n 到正无穷（不含 n）、`[a;b]` 与 `<a;b>` 是闭/开区间、`n` 是等值。注意源码里 `boolean inclusiveEnd = e.startsWith("[")`——结束括号的包含性实际上由**起始**字符决定，这是实现里的一个真实写法，而不是分别看两端字符。

`setLimits` 还会在 `from > to` 时把两端翻过来，所以用户倒着写 `[500;100]` 不会得到空集，而是被纠正成 `[100;500]`。下发的 protobuf 分两种：`needsFloatingPoint` 判断端点能否用 long 精确表示，能则写 `ItemIntegerRangeTerm`、不能则写 `ItemFloatingPointRangeTerm`，两者都带 `lower_inclusive` / `upper_inclusive` 两个布尔。`proto_tree_converter.hpp` 的 `handle` 把它们还原成 `NumericRangeSpec`，整条链上开闭标志一直跟着走，最后属性侧的 `NumericRangeMatcher::match` 用 `_low <= v && v <= _high` 做闭区间判断——**端点归属从查询项一路带到匹配器，不由数据分布决定**。

### 集合过滤走属性倒排，不是拼 OR

集合包含有两种形态。`InItem` / `StringInItem` / `NumericInItem` 表达"字段值属于一组离散词"，`attribute_blueprint_factory.cpp` 的 `visit_wset_or_in_term` 处理它们：若属性有 docid posting store 就走 `DirectMultiTermBlueprint` 直接对倒排做多路归并，否则退化成 `createShallowWeightedSet` 为每个词建一个子 blueprint。`MultiRangeItem` 则表达"落在若干不重叠区间之一"，`addRange` 在追加时惰性排序并把重叠区间合并（`sortedRanges`），`encodeBlueprint` 把 `startInclusive` / `endInclusive`、索引名与编码方式压进一个 metadata 字节。

这两条路的共同点是：集合被压进一次属性列访问，而不是在查询树里展开成几百个 Or 孩子。这正是"选对项"的性能意义。

### 三类项与底层结构

| 查询项 | 序列化消息 | 内容侧落点 | 快路径 |
|---|---|---|---|
| `PrefixItem` | `ItemPrefixTerm` | `StringMatcher::lookup_in_dictionary` → `lookupRange` | 字典有序树一次区间定位 |
| `RangeItem` / `IntItem` | `ItemIntegerRangeTerm` / `ItemFloatingPointRangeTerm` | `NumericRangeSpec` → `NumericRangeMatcher` | 数值属性列范围筛 |
| `InItem` / `MultiRangeItem` | 多词 / 压缩区间 | `DirectMultiTermBlueprint` / 展开的 `AttributeFieldBlueprint` | 属性倒排多路归并 |

<figure class="wiki-viz" data-viz="vespa-filter-item-matrix" data-kind="matrix-grid" data-title="三类过滤项与底层结构的对应矩阵：前缀走字典、范围走数值列、集合走属性倒排"></figure>

### 它不解决什么

它不做模糊编辑距离匹配——前缀是严格字符前缀，拼错一个字母就漏；模糊交给 `FuzzyItem`。它不保证范围查询一定用字典——数值属性若没有 B 树字典，`lookupRange` 会退化成过滤扫描。它不替字段决定用哪种结构——字段必须先声明成索引或属性，项只是选路，字段没开相应结构时 blueprint 会落成空结果。

### 上下游是谁

- **上游**：YQL 与简单查询串解析器把 `wireless*`、`[100;500]`、`in [a,b]` 分别解析成这三类项；`IntItem.from` 是代码里手工构造范围项的工厂。
- **下游**：`BlueprintBuilderVisitor::buildTerm` 按字段是属性还是索引，分别调 `attributes().createBlueprint` 或 `indexes().createBlueprint`，把项变成可执行的 blueprint。
- **邻居**：`SubstringItem`、`SuffixItem`、`RegExpItem` 走正则路径，`StringRangeItem` 走字符串区间，与这里的前缀/数值范围同属"专用项"家族但落点不同。

## 数据结构长什么样

### PrefixItem：一个 WordItem 的形状

`PrefixItem extends WordItem`，自己几乎不加字段：三个构造函数分别接 `prefix`、`prefix + isFromQuery`、`prefix + indexName`，都转发给父类。`getItemType` 返回 `ItemType.PREFIX`，`getName` 返回字符串 `PREFIX`，`stringValue` 在词后面补一个 `*`。`toProtobuf` 构造 `ItemPrefixTerm`，把 `ToProtobuf.buildTermProperties` 生成的属性（索引名、权重、唯一 id 等）和 `getWord()` 一起写进去。

它刻意**不带前缀长度字段**——长度在内容侧由 `FoldedStringCompare::size(lookup_value)` 现场算。好处是容器侧项很轻、序列化紧凑；代价是折叠规则（大小写、Unicode 折叠）必须在两端一致，否则前缀长度会算错。

### Limit：三位一体的不可变边界

```java
public class Limit {
    public static final Limit NEGATIVE_INFINITY = new Limit(Double.NEGATIVE_INFINITY, false);
    public static final Limit POSITIVE_INFINITY = new Limit(Double.POSITIVE_INFINITY, false);
    private final Number number;
    private final boolean inclusive;
    private final boolean infinite;
    public Limit(Number number, boolean inclusive) {
        this.number = number;
        this.infinite = Double.isInfinite(number.doubleValue());
        this.inclusive = inclusive || infinite;
    }
}
```

`toRangeStart` / `toRangeEnd` 负责把边界渲染回表达式：包含用 `[` `]`，不含用 `<` `>`，无穷端点省略数字。`isSmallerOrEqualTo` 在两数相等时看对方的 `isInclusive()`——这是区间合并与排序时判定端点能否相接的核心。

### NumericRangeSpec：跨语言的开闭载体

`searchlib/src/vespa/searchlib/query/numeric_range_spec.h` 里的 `NumericRangeSpec` 有 14 个字段，前几个最关键：`valid`、`valid_integers`、`lower_inclusive`、`upper_inclusive`，接着是浮点与整数两套上下限、`rangeLimit`，再往后是 diversity 相关字段。`has_lower_limit` / `has_upper_limit` 用"不等于无穷"判断边界是否真的给了，`has_range_limit` 看 `rangeLimit != 0`，`with_diversity` 看 `maxPerGroup` 或 `diversityAttribute` 是否设置。

这份结构是 Java 的 `IntItem` 与 C++ 匹配器之间的桥：`proto_tree_converter.hpp` 收到 protobuf 后，把 `lower_inclusive()` / `upper_inclusive()` 原样写进 `spec`，再包成 `query::Range` 交给 `addRangeTerm`。开闭标志在跨语言链上一次都没被重新计算。

### MultiRangeItem：压缩区间与元数据字节

`MultiRangeItem<Type>` 持有一个 `List<Range<Type>> ranges` 和一个 `sorted` 标志。`Range` 是 `start` / `end` 两个 `Number`。`addPoint` 就是 `addRange(point, point)`。`addRange` 若发现新区间与末尾重叠，会一路弹出所有重叠区间、合并成一个再插回；完全乱序追加时置 `sorted = false`，等 `sortedRanges()` 被调用时统一排序再剪掉重叠。

`encodeBlueprint` 把四个信息压进一个 metadata 字节：最低位表示起止索引是否同一个（同字段的 point 集合）、`0b10` 表示下界包含、`0b100` 表示上界包含、高 5 位是编码方式 id（统一整数、long、double、压缩整数、压缩正整数）。随后写入索引名与每个区间的起止值。这套编码让"一组离散点"也能塞进同一结构——每个点是 `[v, v]` 区间。

### 索引侧的 prefix 开关：字典从哪来

前缀快路径要字典，而字典不是天然存在的。`config-model` 的 `Index` 对象有一个 `prefix` 字段，派生阶段把它写进 `IndexschemaConfig` 的 `prefix` 项；只有开了这个开关的文本索引字段，建索引时才为词表构建可供前缀定位的有序字典。属性侧的 `EnumStore` 则靠字符串枚举的比较器（折叠或未折叠）维持字典序，`prefix_lookup_comparator` 从那里取比较策略。字段声明阶段的一个布尔，决定了查询期 `lookupRange` 是二分定位还是过滤扫描——这是"声明期决定的结构，查询期只能选择用不用"的典型例子。

### 集合项的三种 Java 形态

`InItem` 只是抽象基类，持有 `indexName` 一个字段；真正的离散集合由子类承载：`StringInItem`、`NumericInItem` 各写 `ItemType.STRING_IN` / `ItemType.NUMERIC_IN`，`PureWeightedString` / `PureWeightedInteger` 则把权重一起带上。它们最终都经 `WeightedSetItem.addToken` / `addInternal` 存成 `CopyOnWriteHashMap`，序列化时写 `ItemWeightedSet` 或对应的数值变体。内容侧 `visit(WeightedSetTerm&)` 与 `visit(InTerm&)` 都汇到 `visit_wset_or_in_term`——Java 侧分了三个类，C++ 侧收成一条处理路径。

<figure class="wiki-viz" data-viz="vespa-prefix-dict-tree" data-kind="tree-ops" data-title="前缀在有序字典里定位词区间：按字符下探、前缀命中的词段整段取出"></figure>

## 怎么实现的

### 第一步：查询串到专用项

解析器看到 `wireless*` 造 `PrefixItem`，看到 `[100;500]` 造 `IntItem`（或直接 `RangeItem`），看到 `in` 列表造 `InItem`。`IntItem.setNumber` 先 `parseAndAssignLimits`，把字符串拆成上下界与开闭；`asNumber` 会依次尝试 `Long.valueOf`、`BigInteger`、`Double.valueOf`，所以超大整数不会丢精度。`RangeItem` 只是 `IntItem` 的便利子类，两个 `Limit` 都构造为 `inclusive = true`，`getFrom` / `getTo` 把 `Limit.number()` 取出来。

### 第二步：容器侧序列化

`PrefixItem.toProtobuf` 写 `ItemPrefixTerm`。`IntItem.toProtobuf` 先看 `from.equals(to)`：相等就是等值项，写 `ItemIntegerTerm` 或 `ItemFloatingPointTerm`；不等就是范围，写带开闭标志与可选 `rangeLimit` 的 `ItemIntegerRangeTerm` / `ItemFloatingPointRangeTerm`。`MultiRangeItem.toProtobuf` 走 `asCompositeItem().toProtobuf`——它把压缩区间展开成 `OrItem`（同字段）或 `Or(And, And, ...)`（起止两个字段），**序列化那一刻才展开**，查询树内部始终紧凑。

### 第三步：内容侧反序列化

`proto_tree_converter.hpp` 的 `handle(ItemPrefixTerm&)` 调 `addPrefixTerm`，`handle(ItemIntegerRangeTerm&)` 与 `handle(ItemFloatingPointRangeTerm&)` 各造 `NumericRangeSpec` 再 `addRangeTerm`。转换中补齐了 Java 侧没有的 diversity 字段。至此查询树里的节点是 C++ 的 `PrefixTerm` / `RangeTerm`，`query_term_simple.h` 里 `isPrefix()` 由 `_type == Type::PREFIXTERM` 判定——这个布尔决定后面走前缀还是精确路径。

### 第四步：proton 建 blueprint

`BlueprintBuilderVisitor::buildTerm` 对每个字段看 `field.attribute_field`：是属性就 `attributes().createBlueprint(...)`，否则收集进 `indexFields` 后 `indexes().createBlueprint(...)`，最后 `mixer.mix` 把两路结果合起来。前缀/范围/集合项都被 `visit(ProtonPrefixTerm&)` 等分支转到 `buildTerm`——**同一套分派**，差别只在属性侧 visitor 怎么处理。

### 第五步：属性侧前缀的字典区间定位

`CreateBlueprintVisitor` 的 `visit(PrefixTerm& n)` 落到 `visitTerm(n)`，造出 `AttributeFieldBlueprint`。执行时 `StringMatcher::lookup_in_dictionary` 为真前缀造 `prefix_lookup_comparator`，`dict.lookupRange(comp, comp)`。`PostingListSearchContext::lookupRange` 用 `_lowerDictItr.lower_bound(root, ..., low)` 找下界，`_upperDictItr = _lowerDictItr` 后用 `seekPast(..., high)` 跳到上界之后，`_uniqueValues = _upperDictItr - _lowerDictItr` 得到区间内词数。若字典不是 B 树（`get_has_btree_dictionary()` 为假），直接 `_uniqueValues = 2` 强制走过滤扫描——这就是"字段没建字典时前缀退化"的真实分叉。

### 第六步：范围的开闭判定落到匹配器

`visit(RangeTerm& n)` 从 `n.getTerm().getSpec()` 拿 `NumericRangeSpec`，复制一份（可选 diversity 处理）后包进 `streaming::QueryTerm`，交给 `AttributeFieldBlueprint`。属性侧的 `NumericRangeMatcher::match` 是 `_low <= v && v <= _high` 的闭区间。开区间如何表达？靠 `NumericRangeSpec` 的 `lower_inclusive` / `upper_inclusive` 与端点调整——`cappedRange` 在边界处把 `_low` / `_high` 收进类型可表示范围，整数侧还要避开未定义值（`numMin + 1`）。

### 第七步：集合的多路归并

`visit_wset_or_in_term` 对 `InTerm` / `WeightedSetTerm` 优先走 `DirectMultiTermBlueprint`：`createDirectMultiTerm` 循环 `n.getNumTerms()` 用 `LookupKey` 加词，最后 `complete(estimate)`。没有直接倒排时走 `createShallowWeightedSet`，为每个词造一个子 `AttributeFieldBlueprint` 再挂到上层 blueprint 上。`MultiRangeItem` 因为序列化时已展开成 Or/And 树，进入属性侧时走的是普通 `visit` 分派——它不与 `InTerm` 共享这条快路径。

### 第八步：字段结构决定能否走快路径

三类项的快路径都依赖字段先开了相应的索引/属性结构：前缀要有字符串字典（B 树或折叠字典），范围要数值属性列，集合要属性倒排。`IndexSchema` 的 `prefix` 开关决定文本索引字段是否构建前缀字典；属性字段由 `AttributeFields` 派生出列。项本身不改变字段结构，只在选择 blueprint 时读取它——写错字段类型不会报"项不支持"，而是静默落成空结果或慢路径。

<figure class="wiki-viz" data-viz="vespa-range-boundary-fork" data-kind="flow-chart" data-title="范围表达式上下界开闭的判定分叉：<、>、[;]、<;> 各自落在哪些 Limit 上"></figure>

## 一次操作里数据怎么变

看一次 `wireless*` 加 `[100;500]` 加品牌集合的查询，从查询串到命中集，数据形态怎么变。

1. **解析**：`wireless*` → `PrefixItem(getWord()="wireless")`，`ItemType.PREFIX`。`[100;500]` → `IntItem`，`from = Limit(100, true)`、`to = Limit(500, true)`，内部 `expression = "[100;500]"`。品牌集合 → `StringInItem` 持一组词。
2. **序列化**：前缀写 `ItemPrefixTerm{word="wireless"}`；范围经 `needsFloatingPoint` 判定两端都能用 long，写 `ItemIntegerRangeTerm{lower=100, upper=500, lower_inclusive=true, upper_inclusive=true}`；集合写多个 term。
3. **反序列化**：`handle` 把前缀变成 `addPrefixTerm`，把范围变成 `query::Range(NumericRangeSpec{valid=true, valid_integers=true, lower_inclusive=true, upper_inclusive=true, ...})` 再 `addRangeTerm`。开闭标志原样保留。
4. **建 blueprint**：`buildTerm` 看到前缀字段是属性，走 `attributes().createBlueprint`；`visit(PrefixTerm&)` 造 `AttributeFieldBlueprint`。范围字段同理，`visit(RangeTerm&)` 造另一个 `AttributeFieldBlueprint`，内部 `QueryTerm` 带 `NumericRangeSpec`。
5. **执行前缀**：`lookup_in_dictionary` 造前缀比较器，`lookupRange` 在字典里 `lower_bound` 到 `wireless`，`seekPast` 越过所有 `wireless*` 的词后停。`_uniqueValues` 等于这段词数，比如 3（`wireless charger`、`wireless mouse`、`wireless earbuds`），取出三段 posting 合并成候选集。
6. **执行范围**：`NumericRangeMatcher` 对每个 docid 的属性值做 `100 <= v && v <= 500`。500 分的产品被保留——因为 `[100;500]` 的 `upper_inclusive=true`。若写成 `[100;500>`，则 `upper_inclusive=false`，500 被排除；这差异来自项，不来自数据里有没有 500 分的产品。
7. **执行集合**：`DirectMultiTermBlueprint` 对品牌词的 posting 做多路归并，得到集合命中的 docid 集。
8. **合并**：三路候选在 `mixer.mix` 里按字段语义（与/或）合成最终命中集交给排序阶段。整个过程里，前缀只碰了字典的一段、范围只扫了属性列的目标区间、集合只归并了几个 posting——没有任何一步全表扫。

这条链最值得记住的是**开闭在四个环节里始终一致**：Java `Limit.inclusive` → protobuf `lower_inclusive` / `upper_inclusive` → `NumericRangeSpec.lower_inclusive` → `NumericRangeMatcher` 的端点判断。任何一环把端点重新计算，都会让 `[100;500]` 悄悄变成 `[100;500>`。

### 字典迭代器在范围查询里的状态演进

范围落在属性字符串字典上时，`PostingListSearchContext::lookupRange` 里的两个迭代器经历了一条固定的推进路径。进函数时 `_lowerDictItr` 与 `_upperDictItr` 都是无效态；`lower_bound(root, ..., low)` 把前者停在第一个不小于下界的词上，`_upperDictItr = _lowerDictItr` 让它从同一位置起步。随后 `if (_upperDictItr.valid() && !high.less(EnumIndex(), _upperDictItr.getKey()))` 检查当前词是否还在上界之内——若是，就 `seekPast(..., high)` 一路跳到第一个越过上界的词。`_uniqueValues = _upperDictItr - _lowerDictItr` 用两个树迭代器的距离算出区间内词数。这一步不做任何逐词字符串比较，距离就是结果，区间空时两者相等得零。

若字段没有 B 树字典，`get_has_btree_dictionary()` 为假，函数提前返回并把 `_uniqueValues` 设成二。二的语义是"别走零值或单值的优化路径，改用过滤"——它不是一个真实词数，而是给下游的一个信号：**这条查询走的是慢路径**。同一个范围项在有字典和无字典的字段上结果相同、代价不同，差别完全由字段声明阶段决定。

### hitLimit 的正负决定扫描方向

`RangeItem` 的第三个构造参数是 `hitLimit`，`IntItem` 把它存进 `hitLimit` 字段并写进表达式串的第三个分号段。`RangeItem` 的类注释写清楚了方向语义：正数是"从 `from` 往 `to` 走，攒够 limit 就停"，负数是"从 `to` 往 `from` 走"，零是不限制、范围内全命中。所以 `[100;500;10]` 与 `[100;500;-10]` 在匹配的文档集合上可能完全不同——前者取最靠近 100 的十条，后者取最靠近 500 的十条。这是个容易被当成"返回条数"而忽略方向的参数：`toProtobuf` 把它写成 `has_range_limit` 加 `range_limit`，`NumericRangeSpec` 收成 `rangeLimit`，一路保持正负号。

`setHitLimit` 会重算 `expression`（调 `toExpression(from, to, hitLimit)`），把新的 limit 插回方括号内；因此表达式串始终是这个项的唯一外部表示，`getNumber()` 与 `stringValue()` 都返回它。这解释了为什么调试时看到的查询串里带着第三个数字——它不是噪声，而是控制扫描方向的旋钮。

## 关键取舍

**专用项 vs 通用项。** 前缀、范围、集合各写一套项与落点，换来快路径，代价是查询项种类膨胀、每种都要在容器与内容两侧各写一遍分派。Vespa 选择把它们做成一等公民，是因为这三类过滤在所有搜索请求里占比极高。

**字典定位 vs 过滤扫描。** 前缀范围依赖 B 树字典；字典缺失时 `lookupRange` 直接把 `_uniqueValues` 设成 2 走过滤。这是"有结构就快、没结构就慢但结果正确"的务实选择——不因为字段没建字典就报错，而是降级。

**压缩 vs 展开时机。** `MultiRangeItem` 内部保持压缩区间列表，直到 `toProtobuf` 才展开成 Or 树。这减少了查询树在容器里的节点数，代价是序列化那一刻的展开开销与代码路径分叉。

**开闭写死在项上。** 端点归属由 `Limit.inclusive` 决定，不根据数据推断。这让语义稳定可预测，代价是用户写错括号（比如想含 500 却写了 `<`）时不会得到"近似正确"的结果，而是精确地少一条。

## 边界与常见误解

- **以为前缀项带长度字段，其实它只有词。** 前缀长度在内容侧由 `FoldedStringCompare::size` 现场算，折叠规则两端必须一致，否则区间会错位。
- **以为 `RangeItem` 是独立机制，其实它只是 `IntItem` 的便利子类。** 源码注释明说"does not add any functionality"，两个端点都构造为包含。真正表达范围的是 `IntItem` 的两个 `Limit`。
- **以为 `<a;b>` 的两端分别看括号，其实 `parseAndAssignLimits` 里 `inclusiveEnd = e.startsWith("[")`——结束包含性由起始字符决定。** 这是实现里的真实写法，遇到 `>` 结尾的混合写法要按这个逻辑推。
- **以为 `from > to` 会返回空集，其实 `setLimits` 会把两端翻过来。** `[500;100]` 会被纠正成 `[100;500]`，不是空结果。
- **以为 `MultiRangeItem` 在查询树里是一堆 Or 节点，其实它内部是压缩区间列表。** 只有 `toProtobuf` / `asCompositeItem` 时才展开成 `OrItem`，`encodeBlueprint` 甚至把区间压进一个 metadata 字节。
- **以为范围过滤一定走字典，其实数值属性没有 B 树字典时 `lookupRange` 会退化成过滤扫描。** `_uniqueValues = 2` 就是这条降级的标记。
- **以为 `hitLimit` 只是返回条数，其实正负号决定从哪端开始攒。** `[100;500;10]` 从 100 端往右取，`[100;500;-10]` 从 500 端往左取，匹配的文档集合不同；零才是不限制。
- **以为集合项与 `MultiRangeItem` 共享快路径，其实不共享。** `InTerm` 走 `DirectMultiTermBlueprint`，`MultiRangeItem` 序列化后走普通 Or/And 分派，两条路在属性侧完全不同。
- **以为无穷端点也能开，其实 `Limit` 构造时 `inclusive = inclusive || infinite` 强制包含。** 无穷没有可对比的端点值，开无穷没有意义，这条约束写死在构造函数里。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `container-search/src/main/java/com/yahoo/prelude/query/PrefixItem.java` | `PrefixItem` | 前缀项构造、`ItemType.PREFIX` 与 `ItemPrefixTerm` 序列化 |
| `container-search/src/main/java/com/yahoo/prelude/query/IntItem.java` | `IntItem` | 表达式解析、双 `Limit` 边界、范围项 protobuf |
| `container-search/src/main/java/com/yahoo/prelude/query/Limit.java` | `Limit` | 不可变边界：数值、开闭、无穷三字段 |
| `container-search/src/main/java/com/yahoo/prelude/query/RangeItem.java` | `RangeItem` | 闭区间便利子类 |
| `container-search/src/main/java/com/yahoo/prelude/query/MultiRangeItem.java` | `MultiRangeItem` | 区间压缩、重叠合并与 metadata 编码 |
| `searchlib/src/vespa/searchlib/query/proto_tree_converter.hpp` | `handle` | 前缀/整数范围/浮点范围的反序列化 |
| `searchlib/src/vespa/searchlib/query/numeric_range_spec.h` | `NumericRangeSpec` | 开闭标志与双类型上下限的跨语言载体 |
| `searchlib/src/vespa/searchlib/attribute/string_matcher.cpp` | `StringMatcher` | 前缀比较器与 `lookupRange` 分派 |
| `searchlib/src/vespa/searchlib/attribute/postinglistsearchcontext.cpp` | `PostingListSearchContext` | 字典 `lower_bound` / `seekPast` 的区间定位 |
| `searchlib/src/vespa/searchlib/attribute/attribute_blueprint_factory.cpp` | `CreateBlueprintVisitor` | 前缀/范围/集合项的 blueprint 分派 |

## 参考

- [Vespa 文档：查询语言中的范围与前缀](https://docs.vespa.ai/en/query-language.html)：`wireless*`、范围与 `in` 集合的写法与语义。
- [Vespa 文档：schema-reference 索引与属性](https://docs.vespa.ai/en/reference/schema-reference.html)：前缀字典与属性列的结构前提。
- [Vespa 源码：numeric_range_spec.h](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/query/numeric_range_spec.h)：开闭标志与上下限字段的定义。

## 与主核 / AI 的关系

这三类专用项体现的是同一条工程原则：**把高频过滤意图做成一等结构，而不是让通用算子去拼**。对照主核，五条启示值得记下。

1. **快路径要有结构前提。** 前缀要字典、范围要属性列、集合要倒排。给 agent 设计检索接口时，要让它先确认字段建了什么结构，再选算子，否则会静默走慢路径。
2. **边界语义要端到端不变。** 开闭从 Java `Limit` 到 C++ `NumericRangeMatcher` 四次转换都原样保留。任何"顺手重算端点"的重构都会改变结果——这类跨语言布尔最好只在一处生成、其余处只传递。
3. **压缩表示要选好展开时机。** `MultiRangeItem` 在序列化时才展开，让容器内的查询树保持紧凑。给 agent 设计中介表示时，"何时展开"和"如何压缩"同样重要。
4. **降级要明确标记。** `lookupRange` 用 `_uniqueValues = 2` 标记无字典路径，结果正确但性能不同。让系统能自我报告"我走了哪条路"，比悄悄降级更可运维。
5. **特殊写法要写进注释。** `inclusiveEnd = e.startsWith("[")` 这种反直觉实现若不点明，后来者会按字面理解而误判边界。给 agent 生成解析代码时，解析规则的每一条分支都该配一句"为什么"。

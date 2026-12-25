---
project: solr
feature: hash-range-query-two-phase-cache
title: "哈希区间过滤：用两阶段迭代器把「算哈希」推到确认命中之后，并把整段哈希表按 reader 缓存"
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/search/join/HashRangeQuery.java
    symbols: [HashRangeQuery, CACHE_KEY_PREFIX, createWeight, isCacheable, scorerSupplier, getCache, hash, visit, toString, equals, equalsTo, hashCode]
  - path: solr/core/src/java/org/apache/solr/search/join/HashRangeQParser.java
    symbols: [HashRangeQParser, FIELD, LOWER_BOUND, UPPER_BOUND, parse]
  - path: solr/core/src/java/org/apache/solr/search/join/HashRangeQParserPlugin.java
    symbols: [HashRangeQParserPlugin, NAME, createParser]
---

# 哈希区间过滤：用两阶段迭代器把「算哈希」推到确认命中之后，并把整段哈希表按 reader 缓存

## 先讲个场景

分片路由要靠一个稳定的哈希：同一个文档 ID 无论落在哪台机器，都得出同一个整数。于是「这个分片该收哪些文档」变成「哈希值落在哪个区间」——这就是 `{!hash_range f=id l=… u=…}` 的用途。


一个具体后果是：**区间过滤的代价不随区间宽窄变化**。查一整段区间与查一个点，首次查询付的都是全量哈希；之后两者都只是逐条比较。这与「范围扫描」的直觉相反——它们共用同一份预计算。
难点不在比较，而在**算出每个文档的哈希**：先取 doc values 里的字节，再算 MurmurHash3。这比一次整数比较贵得多，而绝大多数文档并不在目标区间内。于是实现的关键就落在「什么时候算」。


这条过滤并不「选中一批文档」然后打分，它是纯粹的布尔门：命中就保持原分数、不命中就排除。因此它更适合当作 `fq` 使用，而不是放在 `q` 的主查询位置——放在主查询里会让它在解释树中占一层，而它对分数没有任何贡献。
## 一句话职责

还有一个与运维相关的读法：缓存名 `hash_<field>` 让运维可以直接按名字在缓存统计里看到它。若某个字段的哈希缓存频繁未命中，说明段在反复合并，或者缓存容量不足以容纳该字段的数组。

再补一层动机：分片路由用的哈希必须是**跨进程稳定**的。Java 的 `String.hashCode` 不满足这一点（它依赖字符编码细节且容易碰撞），MurmurHash3 的 32 位变体在实现上是纯整数运算，同一字节序列在任何 JVM 上得到同一结果。选择它就是为了让「哪个分片收这个文档」成为可预测的函数。

场景里还有一个隐含成本：`computeIfAbsent` 内部要遍历整段 doc values，这段时间请求是阻塞的。缓存命中时没有这段等待，因此**首次查询与后续查询的延迟分布是双峰的**——排查慢查询时看到「每段第一次特别慢」属于预期行为。

`HashRangeQuery` 是对 `(field, lower, upper)` 三元组的包装，`createWeight` 里返回一个 `ConstantScoreWeight`，其 `scorerSupplier` 用 `TwoPhaseIterator` 把「枚举所有有 doc values 的文档」与「哈希落在区间内」分成两阶段。`HashRangeQParser` 只负责从 localParams 取 `f`/`l`/`u` 三个短名参数并构造查询，`HashRangeQParserPlugin` 把插件名 `hash_range` 绑到它。


这三件事（稳定哈希、按段预计算、区间不进缓存键）合起来，让「分片路由过滤」从一次全量扫描变成一次数组寻址。它们也各自是一条可以单独失效的假设：换了哈希算法就跨进程不一致、段一合并就要重算、把区间塞进缓存键就丧失复用。
## 机制是什么

### 两阶段迭代器的两阶段各做什么

`TwoPhaseIterator` 的第一阶段是 `approximation`——这里直接传 `docValues` 本身，也就是「所有有该字段值的文档」。第二阶段是 `matches()`——对当前 doc 算出哈希再与 `[lower, upper]` 比较。

真正省下开销的是 `matchCost()`：有缓存时返回 `2`，无缓存时返回 `100`。Lucene 用这个值在「先走近似再逐个确认」与「干脆直接扫」之间做权衡——代价低时先确认更划算，代价高时先确认反而拖慢。这条返回值把「有没有缓存」直接反映进了查询计划。

`matches()` 里的取哈希是二选一：`cache != null ? cache[docValues.docID()] : hash(docValues)`。有缓存就一次数组寻址，没有就现场算。

<figure class="wiki-viz" data-viz="solr-f28-hashrange-two-phase" data-kind="flow-chart" data-title="两阶段：先枚举有 doc values 的文档，再对候选算哈希"></figure>

### 缓存是「整个 leaf 的 int 数组」

`getCache(context)` 做的不是逐条缓存，而是**为这个 leaf 一次性算出全部文档的哈希**，塞进一个长度等于 `maxDoc()` 的 `int[]`。构造时用 `docValues.nextDoc()` 逐条推进，边推进边 `hashes[doc] = hash(docValues)`。

缓存键是 `IndexReader.CacheHelper.getKey()`——也就是 leaf reader 的身份，而不是文档 ID 或字段值。于是「缓存是否有效」由 Lucene 的 reader 生命周期决定：段没变，缓存就一直可用；段被合并替换，键就变，旧数组自然失效。

缓存本身来自 `SolrIndexSearcher.getCache(CACHE_KEY_PREFIX + field)`，键名前缀是 `hash_`。**每个字段一张缓存**：不同字段的哈希互不干扰，也不会因为共用缓存而互相驱逐。

<figure class="wiki-viz" data-viz="solr-f28-hashrange-cache-scope" data-kind="layer-graph" data-title="三层作用域：搜索器级缓存、leaf reader 键、per-doc 数组"></figure>

## 数据结构长什么样

### 三个字段与一个前缀

| 成员 | 类型 | 作用 |
|---|---|---|
| `field` | `String` | 参与哈希的字段名 |
| `lower` | `int` | 区间下界（含） |
| `upper` | `int` | 区间上界（含） |
| `CACHE_KEY_PREFIX` | `"hash_"` | 与字段名拼成缓存键 |



缓存数组的长度取 `maxDoc()` 而不取 `numDocs()`，也是有意为之：`docValues.docID()` 的上界就是 `maxDoc()`，用 `numDocs()` 会越界。代价是删档越多、数组越稀疏，但稀疏不会带来正确性问题，只浪费内存。

字段名必须能取到 `SortedDocValues` 才有这套逻辑。若字段是 `NUMERIC`（数值 doc values）或根本没有 doc values，`getSortedDocValues` 返回 `null`，后续 `TwoPhaseIterator` 的近似迭代器就是 `null`——这是这条查询只能在「单值字符串字段」上用的原因。
三个字段全部 `protected final` 还有一层用意：子类可以读到它们、但不能改。`HashRangeQuery` 本身没有子类，这条修饰更像是「值在构造后恒定的声明」，而不是为扩展预留。

`toString` 的形态与解析参数的短名一一对应：`f`、`l`、`u` 三个字母既是构造参数名，也是 `toString` 里的键名。于是日志里打印出来的字符串**可以直接粘回去当查询语法用**——这类「往返可解析」的 `toString` 在 Lucene 查询里是常见约定，方便复现问题。
三个字段全部 `protected final`，`toString` 把它们还原成 `{!hash_range f=%s l=%d u=%d}` 的语法形式。`hashCode` 用 `classHash()` 起手，再按 31 递乘依次混入 `field`、`lower`、`upper`——顺序固定，与 `equalsTo` 的三项比较对应。

### 缓存数组的形状

`hash()` 的输入是 `lookupOrd(ordValue())` 得到的 `BytesRef`，而 `murmurhash3_x86_32` 拿的是它的 `bytes`、`offset`、`length` 三件套。这意味着哈希的对象是**字段值的原始字节**，不是字符串表示——同一个词在不同编码下字节不同，哈希也就不同。

因此「同一份数据在两套索引间哈希一致」要求的不只是同一个字段名，还包括同一个分析链与同一个字段值编码。跨集群做区间路由时，这条前提必须两边同时成立。

数组长度是 `context.reader().maxDoc()`，下标是 **leaf 内的 docID**。这意味着：

其一，数组按 leaf 划分，而不是按整索引。一个索引有多个段，就有多份数组，各自只覆盖自己的段。

其二，数组里存的是「每个有值的文档的哈希」，而 `maxDoc()` 包含被删除的文档——`nextDoc()` 只会枚举存活且有值的文档，所以数组里可能有空洞（`0`）。这不会造成误判，因为空洞对应的 doc 永远不会进入第二阶段。

其三，`int[]` 而不是 `long[]`：MurmurHash3 的 32 位变体输出本就是 `int`，区间比较也用 `int`。

<figure class="wiki-viz" data-viz="solr-f28-hashrange-cache-lifecycle" data-kind="state-diff" data-title="缓存的四种状态：无 reader 键、无缓存、计算中、命中"></figure>

## 怎么实现的

### 下标是 leaf 内的 docID，不是全局 ID

数组下标直接来自 `docValues.docID()`，而 doc values 的 `docID()` 是**段内编号**。因此同一个文档在合并前后会得到不同下标，同一个下标在合并前后指向不同文档。数组与 leaf 一一绑定，不能跨段复用。

这也解释了为什么缓存键必须取 `reader.getReaderCacheHelper().getKey()` 而不是别的：只有 reader 身份能保证「下标语义不变」。

### 缓存条目的键与值各是什么

`SolrCache<IndexReader.CacheKey, int[]>` 的键是 `getKey()` 返回的 reader 缓存键，值是一整个 `int[]`。于是「一条缓存」对应「一个 leaf 的全部哈希」，而不是某个区间、某个查询。

这也解释了为什么 `CACHE_KEY_PREFIX + field` 是缓存的**名字**而不是键：字段名决定进哪个缓存容器，leaf 身份决定容器里取哪一条。两层索引拼起来，才定位到一个数组。

### 三种「拿不到缓存」的分支

`getCache` 有连续三道判断，任何一道不通过就返回 `null`，退回一个文档一个文档地算：

第一道，`context.reader().getReaderCacheHelper()` 为 `null`——这个 leaf 没有缓存键，无法作为缓存索引。

第二道，`searcher` 不是 `SolrIndexSearcher`。注释举了例子：**delete-by-query**。这条注释说明删除路径里也会构造这个查询，但它拿不到 Solr 的缓存容器，于是只能逐条算。

第三道，`getCache("hash_" + field)` 返回 `null`——缓存没注册或被禁用（例如缓存容量为 0）。

三道的共同效果是「缓存是优化，不是正确性的一部分」：缺失时查询结果完全一致，只是慢。

### 一级缓存与二级缓存是两回事

这里其实有两层缓存：`SolrCache<CacheKey, int[]>` 是 Solr 的搜索器级缓存（有容量、有淘汰），而 `computeIfAbsent` 是它的原子接口。第二层是「缓存未命中时，对当前 leaf 算一次数组」。

`computeIfAbsent` 的 lambda 只在键不存在时执行，且由底层保证同一键不被并发重复计算。于是多个请求同时查同一 leaf 时，只有一个算数组，其余等它的结果——**这也是为什么 `hash()` 里那句 TODO（「同 ord 的相邻文档也许可以复用 lookupOrd」）没有被实现**：计算已经是每 leaf 一次，逐条优化意义不大。

<figure class="wiki-viz" data-viz="solr-f28-hashrange-miss-branches" data-kind="matrix-grid" data-title="三种拿不到缓存的分支与退化为逐条计算"></figure>

## 一次操作里数据怎么变

设一个 leaf 有 100 万文档，全部带 `id` 字段，缓存已注册且搜索器是 `SolrIndexSearcher`。

第一次查询 `{!hash_range f=id l=-100 u=100}`：`getCache` 走到第三道，`computeIfAbsent` 未命中，于是分配 `int[1000000]`、遍历 doc values、对每个文档 `lookupOrd` 拿 `BytesRef` 再 `Hash.murmurhash3_x86_32(bytes, offset, length, 0)`，填满数组。这个数组被缓存下来，键是这个 leaf 的 reader key。

同一查询再来一次：`computeIfAbsent` 命中，直接返回同一数组。`matches()` 变成 `cache[docID]` 一次寻址加一次整数比较；`matchCost()` 从 `100` 降到 `2`。

第三次查询换区间 `l=900000 u=950000`：数组复用（缓存键含字段名不含区间），只是比较条件变了。**这就是把「区间」与「缓存」解耦的收益**——区间是查询参数，哈希是数据属性。

现在看缓存失效：段被合并，新 leaf 有新 reader key。旧数组还在缓存里但键不再被任何 leaf 引用，下一次被淘汰。新 leaf 第一次查询会重新算数组——**合并不复用旧哈希**，即便文档内容没变。

最后看退化路径：在 delete-by-query 里跑同一查询，`searcher` 不是 `SolrIndexSearcher`，`getCache` 直接返回 `null`。此时 `matches()` 每次都现场 `hash(docValues)`，`matchCost()` 报 `100`；结果完全一致，但删一批文档要付全量哈希的代价。



还有一个「区间越窄不一定越快」的推论：窄区间只是让 `matches()` 更常返回假，但两阶段迭代器仍要为每个候选算一次哈希（有缓存时是寻址）。真正的省时来自缓存把哈希从「每次算」变成「一次算、多次读」。
### 老实现与修剪历史

这个类在历史上用过两条不同的取哈希路径：早期版本逐条 `docValues` 计算，之后加了按 leaf 的数组缓存。缓存的出现改变了 `matchCost` 的取值，也改变了「缓存缺失时慢多少」的分布——有缓存时慢的是首次查询，无缓存时慢的是每一次查询。


### 与块 join 的对照

同一个包里的 `BlockJoinParentQParser`/`WithDescendantsQuery` 处理的是父子文档的位次关系，靠 `docsWithField` 与位集判定；`HashRangeQuery` 处理的是值的哈希，靠 doc values 与整数比较。两者都实现成 Lucene `Query`，但一个偏爱特定位次结构、一个偏爱值域截取。放在一起看能明白：join 包里的「join」不限于父子关系，任何「用另一个字段筛选当前文档」都可能落在这一包。
这条演化留下的一个痕迹是 `hash()` 上那条 TODO：「同 ord 的相邻文档也许可以复用 lookupOrd，省掉一次 ord 到 BytesRef 的解引用」。它没有被实现，因为按 leaf 的整体预计算已经是更粗的粒度——逐条优化在这个粒度下收益有限。
## 关键取舍

- **两阶段而不是一次比较。** 让「算哈希」只为候选文档付代价；代价是 `matchCost()` 必须给出一个可信的估计，估错会让 Lucene 选错计划。
- **整段预计算而不是惰性逐个。** 一旦有缓存，后续所有区间查询都只做寻址；代价是首次要为整个 leaf 付一次全量遍历与一次 `int[]` 分配。
- **缓存键只含字段名与 reader 身份。** 区间变化时缓存仍有效；代价是同一字段不同区间的查询共享一份数组，无法按区间裁剪。
- **三种缺失都退化为逐条。** 保证正确性不依赖缓存；代价是 delete-by-query 这类路径会明显更慢。
- **哈希用 32 位 MurmurHash3。** 与分片区间的整数宽度一致；代价是不同字段必须用同一算法，否则同一区间在不同字段上不通用。

- **`equalsTo` 不比缓存状态。** 两个区间相同的查询对象恒相等，无论此刻缓存里有没有数组。
这条也解释了为什么 `matchCost()` 的 `100` 是个粗略估计：它同时代表「一次 `lookupOrd` 加一次哈希」的代价，而 Lucene 只拿它做比较。真要精确评估，得按文本长度与 ord 分布算，源码没有这么做。

## 边界与常见误解
- **区间两端都是闭区间。** 比较用的是 `hash >= lower && hash <= upper`，边界值本身会被命中；写路由规则时若按开区间理解，会漏掉恰好落在边界的文档。
- **数组下标与外部 doc ID 无关。** 拿外部 ID 去索引这个数组会得到无关的哈希值。
- **同一 leaf 的数组被所有区间共享。** 换区间不重算；这也是「区间不进缓存键」的直接后果。
- **`maxDoc()` 的数组可能被 GC 压力抛弃。** 它是普通 `int[]`，缓存的淘汰策略决定它的寿命，而不是查询的生命周期。
- **`toString` 的输出可回填成查询语法。** 它保持 `{!hash_range f=… l=… u=…}` 形态，不是单纯的调试描述。

- **缓存缺失不改变结果。** `getCache` 返回 `null` 只影响速度，不影响哪些文档被命中。
- **缓存按 leaf 而非按段文件。** 同一个段被重新打开后 reader key 可能不同，旧数组按这层身份失效。
- **`cache` 数组长度是 `maxDoc()`，可能含未初始化项。** 被删除或该字段无值的文档不会进第二阶段，所以空洞无害。
- **`CACHE_KEY_PREFIX` 决定「每字段一张缓存」。** 改前缀会影响缓存复用范围，但不影响查询语义。
- **`HashRangeQuery` 只比较，不保证跨字段一致。** 哈希是对字段值算的；同一文档在两个不同字段上的哈希可以落在完全不同的区间。

## 源码落点
- **哈希输入是字节而不是字符串。** 字段值经过分析链后写入 doc values，哈希针对的是那份字节。

- [查询字段与前缀](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/search/join/HashRangeQuery.java#L53-L63)：三个字段、`CACHE_KEY_PREFIX = "hash_"` 与构造函数。
- [两阶段迭代器](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/search/join/HashRangeQuery.java#L65-L92)：`isCacheable` 的 doc values 判定、`matches()` 的缓存二选一、`matchCost()` 的 `2` 与 `100`。
- [取缓存的三道判断](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/search/join/HashRangeQuery.java#L94-L122)：无 reader key、searcher 类型、缓存未注册，以及 `computeIfAbsent` 的全量填充。
- [哈希计算](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/search/join/HashRangeQuery.java#L124-L129)：`lookupOrd` + `murmurhash3_x86_32`，以及那条未被实现的 TODO。
- [等价与输出](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/search/join/HashRangeQuery.java#L131-L158)：`toString` 的语法形态、`equalsTo` 三项比较、`hashCode` 的 31 递乘。
- [解析与插件绑定](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/search/join/HashRangeQParser.java#L27-L47)：`f`/`l`/`u` 三个短参数与 `parse()` 的一行构造。

## 参考

- [Solr 源码仓库](https://github.com/apache/solr)：`solr/core/src/java/org/apache/solr/search/join/` 下的 `HashRangeQuery.java`、`HashRangeQParser.java`、`HashRangeQParserPlugin.java`，本页所有符号的出处。
- [Lucene 的 `TwoPhaseIterator` 文档](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/search/TwoPhaseIterator.html)：本页只用它确认「近似枚举 + 逐条确认」两阶段与 `matchCost` 的用途，不引用其内部调度细节。

## 与主核 / AI 的关系

分片路由需要「同一个键总落在同一个区间」这件事，而这条过滤把这个要求变成一次哈希比较。实现上值得记住的是三条边界：缓存缺失只降速不改结果、缓存按 leaf 的 reader 身份生效因而合并后会重算、以及「区间」是查询参数而「哈希」是数据属性——所以换区间不必重算。把最后这条搞反（比如把区间也塞进缓存键），会让同一份数据在不同区间下反复重算整段哈希。

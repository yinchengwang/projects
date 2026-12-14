---
project: solr
feature: fieldtype-analyzer-trio
title: FieldType 的分析器三件套
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/schema/FieldType.java
    symbols: [FieldType, getIndexAnalyzer, getQueryAnalyzer, setIndexAnalyzer, setQueryAnalyzer, supportsAnalyzers, indexAnalyzer, queryAnalyzer, isExplicitAnalyzer, isExplicitQueryAnalyzer]
  - path: solr/core/src/java/org/apache/solr/schema/FieldTypePluginLoader.java
    symbols: [readAnalyzer, constructMultiTermAnalyzer, setIsExplicitAnalyzer, setIsExplicitQueryAnalyzer, setIsExplicitMultiTermAnalyzer]
  - path: solr/core/src/java/org/apache/solr/schema/TextField.java
    symbols: [TextField, getFieldQuery, parseFieldQuery, getMultiTermAnalyzer, analyzeMultiTerm, supportsAnalyzers, getSpecializedRangeQuery]
  - path: solr/core/src/java/org/apache/solr/schema/IndexSchema.java
    symbols: [getIndexAnalyzer, getQueryAnalyzer, refreshAnalyzers, SolrIndexAnalyzer, SolrQueryAnalyzer, getFieldOrNull]
---

# FieldType 的分析器三件套

## 先讲个场景

你在 `schema.xml` 里给同一个字段类型写了两个 `<analyzer>`：一个标 `type="index"`，里面放标准分词加小写过滤；另一个标 `type="query"`，里面只放小写过滤、不带分词。写入 "Quick Brown Fox" 后，查 `title:quick` 命中，查 `title:"Quick Brown Fox"` 却落空。反过来，如果你只写了一个不标 `type` 的 `<analyzer>`，索引和查询会共用它，两种查法都能命中。差别不在数据，而在字段类型同时持有三套分析器：索引分析器、查询分析器、多词项分析器，它们分别被写入路径、查询路径和通配/范围路径取用。

更隐蔽的是第四种情况：字段类型没有显式声明查询分析器时，加载器会把索引分析器直接复制给查询侧；但声明了之后，两侧就分道扬镳。如果你只改了索引侧的分词规则、忘了同步查询侧，就会出现"写得进去、搜不出来"的静默故障。这不是配置写错一行那么简单——它来自 `FieldType` 把三套分析器当成三个独立字段来保存这个事实。理解这三件套分别在哪条路径上被调用，是诊断这类问题的前提。

## 一句话职责

`FieldType` 用一个索引分析器把字段取值切成词项写入 Lucene，用一个查询分析器把查询串切成词项去匹配，再用一个多词项分析器服务通配、前缀与范围查询；三者的赋值在 schema 加载阶段完成，运行时按路径各取所需。

## 机制是什么

### 基类默认让两侧共用同一个分析器

`FieldType` 源码里有两个私有字段：`private Analyzer indexAnalyzer = new DefaultAnalyzer(256)` 和 `private Analyzer queryAnalyzer = indexAnalyzer`。注意后一行是直接把前一个对象引用赋过来，不是再造一个。这意味着默认情况下索引与查询用同一个 `DefaultAnalyzer`——它把整段文本按最多 256 字符切成单个词项，不做真正的分词。`getIndexAnalyzer()` 与 `getQueryAnalyzer()` 只是把这两个字段返回出去，被调用很多次也不会改变什么。

### 只有支持分析的类型才能设置

`setIndexAnalyzer` 与 `setQueryAnalyzer` 都是 `final` 方法，内部先调 `supportsAnalyzers()`。基类实现返回 `false`，于是不支持分析的类型（比如数值类型）一旦被调用就抛 `SolrException`，错误码是 `SERVER_ERROR`，消息里带上类型名和"does not support specifying an analyzer"。`TextField` 覆写 `supportsAnalyzers()` 返回 `true`，才打开这道门。这个设计把"哪些类型允许配分析器"变成类型自身的能力声明，而不是配置层的松散约定。

### 加载器按 type 属性分三路读取

`FieldTypePluginLoader.create` 用三次 `node.child` 找 `<analyzer>` 子节点：第一次找 `type="query"`，第二次找 `type="multiterm"`，第三次找没有 `type` 或 `type="index"` 的那个。三路分别交给 `readAnalyzer` 构造出 `Analyzer` 实例。若类型不是 `HasImplicitIndexAnalyzer` 的实例，且两侧都拿到了分析器，就分别调 `setIndexAnalyzer` 与 `setQueryAnalyzer`；若某个缺失，就把另一个复制过去。这就是"写一个分析器两侧共用、写两个就分家"的来源。

### 显式标记决定序列化时写回什么

`FieldType` 里还有 `isExplicitAnalyzer` 与 `isExplicitQueryAnalyzer` 两个布尔位，由加载器通过 `setIsExplicitAnalyzer`、`setIsExplicitQueryAnalyzer` 设置。它们不参与运行时切词，只在把 schema 描述序列化回去时决定写 `analyzer` 还是 `indexAnalyzer`/`queryAnalyzer`。`TextField` 额外有 `isExplicitMultiTermAnalyzer` 与对应的 getter/setter，逻辑完全对称。这提醒我们：显式与否是"配置意图"层面的信息，和实际用哪个对象是两件事。

### 多词项分析器有兜底构造逻辑

若类型没有被显式指定多词项分析器，加载器调 `constructMultiTermAnalyzer(queryAnalyzer)`：查询分析器若不是 `TokenizerChain`，直接返回 `new KeywordAnalyzer()`；若是，则调用其 `getMultiTermAnalyzer()`，从链里抽出适合单词项场景的组件（重音折叠、小写过滤等）。`TextField` 的字段 `multiTermAnalyzer` 保存这个结果，`getMultiTermAnalyzer()` 返回它。这条兜底路径保证通配查询不会因为用户没配而拿不到分析器。

<figure class="wiki-viz" data-viz="solr-fieldtype-analyzer-trio" data-kind="struct-layout" data-title="FieldType 同时持有索引、查询、多词项三个分析器引用"></figure>

## 数据结构长什么样

### 三个分析器字段的布局

| 字段 | 声明位置 | 默认值 | 谁读它 |
|---|---|---|---|
| `indexAnalyzer` | `FieldType` 私有字段 | `new DefaultAnalyzer(256)` | 写入路径、`IndexSchema` 的索引委托器 |
| `queryAnalyzer` | `FieldType` 私有字段 | 与 `indexAnalyzer` 同一对象 | 查询路径、`IndexSchema` 的查询委托器 |
| `multiTermAnalyzer` | `TextField` 保护字段 | `null`，加载时补上 | 通配/前缀/范围查询 |

三者不是数组也不是 map，而是三个独立引用：`FieldType` 管前两个，`TextField` 子类在基类之上再加第三个。这个布局直接解释了为什么可以给两侧配不同规则——它们本来就是两个槽位。

### 显式标记与能力开关

`FieldType` 还有 `isExplicitAnalyzer`、`isExplicitQueryAnalyzer` 两个布尔位，`TextField` 再加 `isExplicitMultiTermAnalyzer`。加上 `supportsAnalyzers()` 这个能力开关，一共六个状态位围绕三件套运转。属性 `TOKENIZED`、`OMIT_TF_POSITIONS` 等则放在 `properties` 位掩码里，与分析器分开存——是否在索引里切词是属性，`indexAnalyzer` 怎么切是行为，两者独立。

### 委托器按字段名分发

`IndexSchema` 自身不保存每个字段的分析器，而是构造两个委托器：`SolrIndexAnalyzer` 与 `SolrQueryAnalyzer`，后者继承前者。两者各有一个 `analyzers` map，构造时遍历所有字段，把 `f.getName()` 映射到 `f.getType().getIndexAnalyzer()` 或 `getQueryAnalyzer()`。`getWrappedAnalyzer(fieldName)` 先查这个 map，没命中就调 `getDynamicFieldType(fieldName)` 拿动态字段类型的分析器。也就是说，字段名到分析器的分发是两张按路径分开的缓存表。

### 刷新时整体重建

`refreshAnalyzers()` 做的事只有两行：`indexAnalyzer = new SolrIndexAnalyzer()` 和 `queryAnalyzer = new SolrQueryAnalyzer()`。`IndexSchema` 构造末尾会调它，注释提示：如果修改了字段 map，必须重新调用它来更新分析器。这跟整页前面反复出现的"不可变快照 + 换指针"是同一手法——不原地改委托器，而是造一对新的替掉。

### 三件套的装配时序

加载器先读三路 `<analyzer>`，再判断类型是否支持分析器，接着设置两个显式标记，最后才把分析器对象装进类型。类型对象装好之后，`IndexSchema` 构造 `SolrIndexAnalyzer`/`SolrQueryAnalyzer` 时按字段名把它们抄进 map。时序是"配置 → 类型对象 → 委托器缓存"，任何一步改了分析器，后续步骤都要重跑。

### 显式标记与序列化回写

`isExplicitAnalyzer`、`isExplicitQueryAnalyzer` 与 `isExplicitMultiTermAnalyzer` 三个布尔位本身不切词，它们存在的唯一理由是让托管 schema 在把类型描述写回 `managed-schema.xml` 时还原用户意图：只配了一个 analyzer 时写 `<analyzer>`，配了两个时分别写 `indexAnalyzer` 与 `queryAnalyzer`，显式多词项分析器则写 `multiTermAnalyzer`。`FieldType` 里 `INDEX_ANALYZER`、`QUERY_ANALYZER`、`MULTI_TERM_ANALYZER` 三个常量字符串就是这些属性名。也就是说，"是不是用户显式配置的"被当作一等状态保存，而不只是在加载瞬间决定怎么装对象。

### 忽略索引分析器的特例

`FieldTypePluginLoader.create` 里有个分支专门给 `HasImplicitIndexAnalyzer` 的类型：若同时给了 query 与 index 分析器，打 warn 说"Ignoring index-time analyzer for field"；若只有 query 分析器，则把它当作两侧共用。这类类型自带隐含的索引分析逻辑，所以加载器不让你覆盖它。这条分支解释了为什么有时候在 schema 里写了 `<analyzer type="index">` 却不生效——不是配置被静默丢弃，而是类型声明了"索引侧我自己来"。

### positionIncrementGap 对两个分析器的同步设置

`FieldType.setArgs` 里还有一处细节：若 initArgs 里有 `positionIncrementGap`，会分别对 `getIndexAnalyzer()` 与 `getQueryAnalyzer()` 调 `setPositionIncrementGap`，且要求两者都是 `SolrAnalyzer` 实例，否则抛异常。这保证多值字段的词项位置间隔在索引与查询两侧一致——又一处"两侧配套"的显式维护，只不过配套的不是分词规则，而是位置语义。

<figure class="wiki-viz" data-viz="solr-fieldtype-analysis-paths" data-kind="flow-chart" data-title="写入路径取索引分析器，查询路径取查询分析器，通配路径取多词项分析器"></figure>

## 怎么实现的

### 第一步：从配置节点读出三路分析器

`FieldTypePluginLoader.create` 依次用三次 `node.child` 定位配置节点：查询侧找 `type="query"`，多词项侧找 `type="multiterm"`，索引侧找无 `type` 或 `type="index"`。每路交给 `readAnalyzer` 构造 `Analyzer`。`readAnalyzer` 会检查是否同时指定了 `class` 属性和嵌套的 tokenizer/filter——两者不能共存，否则抛"can not be combined with nested analysis factories"。

### 第二步：判断类型是否支持分析器

若 `ft instanceof HasImplicitIndexAnalyzer`，走特殊分支：先调 `setIsExplicitAnalyzer(false)`；若查询分析器为空就把索引分析器复制过去；若查询分析器存在则标记显式并调 `setQueryAnalyzer`。否则走普通分支：两侧互为兜底，哪边缺就复制另一边，并分别调 `setIsExplicitQueryAnalyzer` 与 `setIsExplicitAnalyzer` 记录是否用户显式指定。

### 第三步：TextField 补上多词项分析器

在普通分支里，若 `ft instanceof TextField` 且多词项分析器为空，调 `constructMultiTermAnalyzer(queryAnalyzer)` 兜底，再调 `setIsExplicitMultiTermAnalyzer(false)`；否则标 `true`。最后统一调 `setMultiTermAnalyzer`。这一步只在有索引分析器时执行——没有分析器的类型不需要多词项分析器。

### 第四步：写入路径用索引分析器切词

写入文档时，`FieldType.createField(field, value)` 把取值转成 Lucene 字段。`TextField` 的字段带 `TOKENIZED` 属性，Lucene 在建索引时调用 `IndexSchema.getIndexAnalyzer()`，后者返回 `SolrIndexAnalyzer`，它按字段名从 `analyzers` map 取出该类型对象的 `getIndexAnalyzer()`，用它把文本切成词项。

### 第五步：查询路径用查询分析器切词

`TextField.getFieldQuery(parser, field, externalVal)` 的实现是 `parseFieldQuery(parser, getQueryAnalyzer(), field.getName(), externalVal)`。`parseFieldQuery` 用 `new QueryBuilder(analyzer).createPhraseQuery(field, queryText)` 构造查询。这里直接取类型对象的 `getQueryAnalyzer()`，绕过了 `IndexSchema` 的委托器——两条路径取分析器的入口不同，但都落到同一个 `FieldType` 实例的两个不同字段上。

### 第六步：通配与范围走多词项分析器

`TextField.getSpecializedRangeQuery` 先调 `getMultiTermAnalyzer()`，再用 `analyzeMultiTerm(field, part, multiAnalyzer)` 把范围上下界转成 `BytesRef`。`analyzeMultiTerm` 要求分析器最多产出一个词项：一个都没有返回 `null`（可能被 StopFilter 过滤掉），多于一个就抛 `BAD_REQUEST`，消息是"analyzer returned too many terms"。这条约束把多词项分析器限定成"单词项规范化器"，与索引分析器的多词切分角色清楚分开。

### 第七步：动态字段走同一套分发

若字段名没有显式声明，`IndexSchema.getWrappedAnalyzer` 在 map 未命中时调 `getDynamicFieldType(fieldName)`，拿到动态字段原型类型后取它的分析器。所以动态字段和显式字段用的是同一套三件套结构，只是找到类型对象的路径不同。这也是为什么改一个动态字段的类型分析器会影响所有匹配该模式的字段。

### 第八步：改分析器必须刷新委托器

`refreshAnalyzers()` 重建 `SolrIndexAnalyzer` 与 `SolrQueryAnalyzer`。`IndexSchema` 的注释明确说：修改字段 map 后要调它更新分析器。托管 schema 下新增字段走的是"造一个新 schema 对象"的路，构造末尾自然重跑这一对委托器的构造，所以不会拿到半更新的状态。若在运行时直接改类型对象的分析器而不刷新，委托器 map 里缓存的仍是旧引用——这是最容易踩的坑。

<figure class="wiki-viz" data-viz="solr-fieldtype-analyzer-mismatch" data-kind="state-diff" data-title="索引与查询分析器一致与不一致时的命中差别"></figure>

## 一次操作里数据怎么变

跟踪文本 "Quick Brown Fox" 在三种配置下从写入到查询的变化，看四个量：索引词项、查询词项、是否命中、范围查询是否可用。

| 步 | 配置 | 索引词项 | 查询 quick | 查询整句 | 范围查询 |
|---|---|---|---|---|---|
| 0 | 只配一个分析器 | quick/brown/fox | 命中 | 命中 | 走兜底分析器 |
| 1 | 索引分词、查询不分词 | quick/brown/fox | 不命中 | 命中 | 走兜底分析器 |
| 2 | 索引不分词、查询分词 | Quick Brown Fox | 不命中 | 命中 | 走兜底分析器 |
| 3 | 两侧都不分词 | Quick Brown Fox | 不命中 | 命中 | 走兜底分析器 |

### 第 0 步：两侧共用时天然配套

只写一个不标 `type` 的 `<analyzer>` 时，加载器把同一个对象同时装进两个槽位。写入切出的词项与查询切出的词项用同一套规则，所以 `quick` 和整句查询都能命中自己写进去的内容。这是最省心也最常见的配置。

### 第 1 步：查询侧不分词导致单词查不到

索引侧有分词、查询侧只有小写过滤时，写入产出 quick/brown/fox，而查 `quick` 经查询分析器得到词项 `quick`——看起来应该命中。真正的断裂出现在查整句时：查询侧不切词，产出 "quick brown fox" 一个词项，而索引里没有这个整值词项，落空。反过来的配置（索引不切、查询切）则让 `quick` 落空，因为索引里只有整值。

### 第 2 步：两侧都不分词时退化为精确匹配

把两个分析器都设成 `KeywordAnalyzer` 效果的类型，索引里只存整值。这跟字符串类型的行为接近，但字段仍是 `TextField`，仍保留 `TOKENIZED` 属性与多词项分析器，所以范围查询还能用。这正是三件套分开带来的组合空间：切词行为与范围能力可以独立配置。

### 第 3 步：范围查询绕开两套分析器

范围查询 `price:[a TO z]` 不经过索引/查询分析器，而是走 `getMultiTermAnalyzer()` 产出的 `analyzeMultiTerm`。它要求每段只有一个词项，否则报错。于是同一个字段上，普通查询用一套规则、范围查询用另一套——这就是"三件套"而不是"两件套"的实际意义。

### 组合的代价由配置者承担

三件套给了极大的灵活性，但没有任何机制保证三者语义一致。加载器只做"缺谁补谁"的兜底，不做"两侧切词规则是否兼容"的校验。要让写入与查询配套，责任落在写 schema 的人身上——这也是为什么把三件套画成三个独立槽位比画成一个"分析器"更能反映真实风险。

## 关键取舍

### 取舍一：共用默认 vs. 两侧独立

基类让 `queryAnalyzer` 默认指向 `indexAnalyzer`，省去重复配置，代价是改一侧会同时影响两侧。显式声明两个分析器换来精确控制，代价是要自己保证配套。两种模式由加载器根据配置自动选择，不需要额外开关。

### 取舍二：能力声明 vs. 运行时判断

`setIndexAnalyzer` 是 `final` 且先查 `supportsAnalyzers()`，把"能不能配"变成类型自身的声明。好处是非法配置在加载期就抛 `SERVER_ERROR`，坏处是自定义 FieldType 必须记得覆写 `supportsAnalyzers()`，否则分析器配置静默失效——其实是抛错而不是静默，但报错发生在运行时而非编译期。

### 取舍三：多词项兜底构造 vs. 强制用户配置

没配多词项分析器时，加载器从查询分析器链里抽 `getMultiTermAnalyzer()`，抽不到就退回 `KeywordAnalyzer`。这让最简配置也能跑通配查询，代价是兜底规则不一定符合业务期望——比如需要中文分词的场景，兜底出来的英文友好规则可能不合适。

### 取舍四：委托器缓存 vs. 每次按名查类型

`IndexSchema` 用两个 map 缓存字段名到分析器的映射，查起来是一次哈希命中；代价是字段 map 变化后必须调 `refreshAnalyzers()` 重建。若改成每次从字段类型现取，就省掉刷新这一步，但每次查询都多一次字段查找和解引用。Solr 选了前者，与它整体"读侧无锁靠写侧造新对象"的立场一致。

## 边界与常见误解

**误解一：以为改索引分析器查询也跟着变。** 只有两侧共用同一个对象时才会；显式声明两个分析器后，改一侧不影响另一侧。

**误解二：以为三件套都在 FieldType 里。** 多词项分析器 `multiTermAnalyzer` 定义在 `TextField` 子类，基类只有 `indexAnalyzer` 与 `queryAnalyzer`。

**误解三：以为多词项分析器可以产出多个词项。** `analyzeMultiTerm` 明确拒绝多于一个词项，抛 `BAD_REQUEST`，一个都没有反而返回 `null`。

**误解四：以为不支持分析器的类型配了分析器会静默忽略。** `setIndexAnalyzer` 会抛 `SolrException`，错误码 `SERVER_ERROR`，消息带类型名。

**误解五：以为 `isExplicitAnalyzer` 影响运行时选哪个分析器。** 它只在序列化 schema 描述时决定写哪个属性名，运行时选哪个对象看的是两个分析器引用本身。

**误解六：以为字段 map 改了分析器自动生效。** 必须重建 `SolrIndexAnalyzer`/`SolrQueryAnalyzer`；托管 schema 整体换对象时会自然重跑构造，直接改类型对象则不会。

**误解七：以为没有 `<analyzer>` 就没有分析器。** 基类字段初始化时就给了 `new DefaultAnalyzer(256)`，两侧共用它。

**误解八：以为显式标记影响运行时选哪个分析器。** 三个布尔位只服务于 schema 序列化回写，运行时选哪个对象只看两个分析器引用。

**误解九：以为给任何类型写 `<analyzer type="index">` 都会生效。** 对 `HasImplicitIndexAnalyzer` 类型，加载器会忽略索引侧分析器并打 warn。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/schema/FieldType.java` | `indexAnalyzer` / `queryAnalyzer` | 两个独立槽位，默认同一对象 |
| `solr/core/src/java/org/apache/solr/schema/FieldType.java` | `setIndexAnalyzer` / `setQueryAnalyzer` | 经 `supportsAnalyzers` 守门后赋值 |
| `solr/core/src/java/org/apache/solr/schema/FieldTypePluginLoader.java` | `readAnalyzer` | 按 `type` 属性构造三路分析器 |
| `solr/core/src/java/org/apache/solr/schema/FieldTypePluginLoader.java` | `constructMultiTermAnalyzer` | 多词项分析器的兜底构造 |
| `solr/core/src/java/org/apache/solr/schema/TextField.java` | `getFieldQuery` | 查询路径直接取 `getQueryAnalyzer()` |
| `solr/core/src/java/org/apache/solr/schema/TextField.java` | `analyzeMultiTerm` | 范围查询要求恰好一个词项 |
| `solr/core/src/java/org/apache/solr/schema/IndexSchema.java` | `refreshAnalyzers` | 字段变更后重建两个委托器 |

## 参考

- [Apache Solr 官方仓库](https://github.com/apache/solr)：`FieldType`、`FieldTypePluginLoader`、`TextField`、`IndexSchema` 的源码出处。
- [Solr 字段类型与分析器文档](https://solr.apache.org/guide/solr/latest/indexing-guide/field-types.html)：索引与查询分析器配置说明。
- [Lucene Analyzer API](https://lucene.apache.org/core/9_0_0/analysis/common/org/apache/lucene/analysis/Analyzer.html)：分析器与 TokenStream 的基础契约。

## 与主核 / AI 的关系

主核用一套编码规则贯穿读写两端，Solr 把"写入怎么切"与"查询怎么切"拆成两个可独立配置的槽位。五条工程启示：

1. **默认共用、显式分离。** 相等时共用对象省配置，需要差异时才显式声明两个，避免一开始就有两份重复定义。
2. **能力开关放在被配置对象上。** `supportsAnalyzers()` 让类型自己声明能不能配，非法配置在加载期就被拦下。
3. **兜底规则要显式记录。** `isExplicitAnalyzer` 这类布尔位把"用户配的还是系统补的"记下来，序列化时能还原真实意图。
4. **不同查询形态走不同分析路径。** 单词查询、通配查询、范围查询各取所需，别用一套规则硬套所有场景。
5. **缓存映射要配重建入口。** `refreshAnalyzers()` 的存在提醒：凡是按名缓存的映射，都必须有明确的失效与重建时机。

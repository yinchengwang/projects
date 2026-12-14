---
project: solr
feature: dynamic-field-wildcard
title: 动态字段的通配匹配
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/schema/IndexSchema.java
    symbols: [getFieldOrNull, getFieldTypeNoEx, getDynamicFieldType, isDynamicField, dynamicFieldCache, dynamicFields, isValidFieldGlob, isValidDynamicField, dynamicFieldListToSortedArray, DynamicReplacement, DynamicPattern, NameStartsWith, NameEndsWith]
  - path: solr/core/src/java/org/apache/solr/schema/SchemaField.java
    symbols: [SchemaField, getName, getType, create]
  - path: solr/core/src/java/org/apache/solr/update/DocumentBuilder.java
    symbols: [toDocument, getFieldOrNull, addField, usedFields]
---

# 动态字段的通配匹配

## 先讲个场景

你的文档来自多个第三方系统，每个系统往同一个索引里塞不同名字的字段：`user_i`、`score_i`、`age_i` 是整数，`title_s`、`body_s`、`tags_s` 是字符串，`created_dt`、`updated_dt` 是日期。如果按显式字段来声明，每来一个新系统就要改一次 schema、reload core。动态字段给出的办法是写三条模式：`*_i` 绑 `pint`、`*_s` 绑 `string`、`*_dt` 绑 `date`。于是任何以前缀开头、以这些后缀结尾的字段名都会自动获得对应类型——`user_i` 是整数、`title_s` 是字符串，无需逐个声明。

动态字段也是托管 schema 下"加一个字段不必改配置"的基础。`SchemaManager` 处理字段新增时，如果字段名命中了某个动态模式，就不需要往 `fields` map 里加显式条目——值的类型由模式原型决定。这让 schemaless 模式的写入路径变简单：客户端塞什么字段名，只要模式能接住就行。

真正的难点在冲突：如果我同时写了 `*_i` 和 `user_*` 两条模式，`user_i` 该绑谁？答案是 Solr 把所有动态字段按模式串长度降序排序，匹配时取第一条命中的——更长的模式优先，也就是更具体的规则优先。理解这个"按长度排序、取首个命中"的简单规则，就能解释为什么多个模式同时命中时不会有歧义、为什么 `*` 通配（长度 1）总是最后兜底。

## 一句话职责

动态字段用带单个 `*` 前缀或后缀的字段名模式绑定 `FieldType`；`IndexSchema.getFieldOrNull` 按模式长度降序找首个命中的模式，为未知字段名现场构造一个 `SchemaField` 并缓存。

## 机制是什么

### 模式只能是前缀星或后缀星

`isValidFieldGlob` 要求名字以 `*` 开头或以 `*` 结尾，且整串只有一个 `*`。`isValidDynamicField` 用这条规则校验每个动态字段定义，模式非法就抛 `SERVER_ERROR`，消息是"should have either a leading or a trailing asterisk, and no others"。同时禁止动态字段设默认值或 required——因为动态字段是按需生成的，没有统一的"这个字段必有值"语义。重复定义同一个模式也会被 `isDuplicateDynField` 拦下。

### 模式被解析成三种策略

`DynamicReplacement.DynamicPattern.createPattern` 把模式串分三类：以 `*` 开头 → `NameEndsWith`（固定部分是去掉首星后的后缀，匹配用 `name.endsWith`）；以 `*` 结尾 → `NameStartsWith`（固定部分是去掉尾星后的前缀，匹配用 `name.startsWith`）；没有星 → `NameEquals`（精确相等）。`DynamicField` 包住一个 `SchemaField` 原型和一个 `pattern`，`matches(name)` 直接委派给 `pattern.matches(name)`。

### 排序规则是模式串长度降序

`DynamicReplacement.compareTo` 的实现只有一行：`return other.pattern.length() - pattern.length()`。长度指原始正则串（含星号）的字符数。`dynamicFieldListToSortedArray` 用 `Arrays.sort` 排序，注释明确"Longest comes first"。于是 `user_*`（6 字符）排在 `*_i`（3 字符）前面，`*_i` 又排在 `*`（1 字符）前面。匹配循环一旦 `df.matches(fieldName)` 命中就 `break`，所以最短、最泛的模式只有在没有更具体模式命中时才会被选中。

### 现场构造并缓存 SchemaField

`getFieldOrNull(name)` 的顺序是：先查显式 `fields` map，命中直接返回；再查 `dynamicFieldCache`，命中返回缓存实例；否则遍历 `dynamicFields`，首个命中就调 `df.makeSchemaField(fieldName)` 造一个新的 `SchemaField`，放进 `dynamicFieldCache` 后返回。`makeSchemaField` 里 `new SchemaField(prototype, name)` 用原型类型、属性造字段，只改名字。所以动态字段不是"预生成所有可能字段"，而是"第一次见到字段名时按模式生成一个，之后复用"。

### fieldType 查询可以绕过造字段

若只需要类型、不需要完整字段对象，`getFieldTypeNoEx(name)` 提供快路径：显式字段直接返回 `f.getType()`，动态字段则先查 `dynamicFieldCache`，命中取缓存字段的类型，否则遍历模式取原型类型。注释说它比 `getField` 更高效，因为动态字段不必构造完整 SchemaField——这正好解释了为什么 `IndexSchema` 的委托器分发走 `getDynamicFieldType` 而不是 `getFieldOrNull`。

<figure class="wiki-viz" data-viz="solr-dynamicfield-match-path" data-kind="trace-path" data-title="一个未知字段名按模式长度降序匹配动态字段的轨迹"></figure>

## 数据结构长什么样

### 动态字段表的构成

| 结构 | 类型 | 作用 |
|---|---|---|
| `dynamicFields` | `DynamicField[]` | 按模式长度降序排好的模式数组 |
| `dynamicFieldCache` | `Cache<String, SchemaField>` | 字段名 → 现场生成的字段实例 |
| `fields` | `Map<String, SchemaField>` | 显式字段表，优先级最高 |

`dynamicFieldCache` 用 Caffeine 的 `Cache`，`getIfPresent`/`put` 两个操作出现在 `getFieldOrNull`、`isDynamicField`、`getDynamicFieldType` 三处。它是"模式 → 实例"的物化缓存，让同一个动态字段名第二次访问时不再跑模式匹配循环。

### DynamicPattern 的三个子类

`NameStartsWith`（`xxx*`）保存去掉尾星的前缀，`matches` 用 `startsWith`，`remainder(name)` 返回去掉前缀后的剩余部分；`NameEndsWith`（`*xxx`）保存去掉首星的后缀，`matches` 用 `endsWith`，`remainder` 返回去掉后缀后的剩余部分；`NameEquals` 做精确相等。`subst(replacement)` 把剩余部分拼回模式——这一对方法是给动态复制 `DynamicCopy.getTargetField` 用的。

### 原型的不可变语义

`DynamicField.prototype` 是加载 schema 时构造的 `SchemaField`，一旦定下不再改变。`makeSchemaField(name)` 每次 `new SchemaField(prototype, name)` 造的是新对象，不会改动原型。因此"改一个动态字段的类型"实际上是通过托管 schema 产生新 schema 对象、换掉整个 `dynamicFields` 数组实现的，与前面几页"不可变快照 + 换指针"的立场一致。

### 缓存与重建的关系

`dynamicFieldCache` 的键是字段名、值是那个字段的 `SchemaField` 实例。模式集合变了（比如新增动态字段），缓存里旧的实例就不该继续用。托管 schema 走"造新 schema 对象"的路，新对象带新的 `dynamicFieldCache`，旧 searcher 继续用旧缓存——不会出现"半新半旧"的状态。这也解释了为什么 `IndexSchema` 的字段变更方法都返回新对象而不是原地修改。

### remainder 与 subst 的另一处用途

`DynamicPattern` 除了 `matches`，还提供 `remainder(name)` 与 `subst(replacement)`。前者返回字段名去掉固定部分后的剩余串，后者把剩余串拼回另一个模式的固定部分。这两个方法在动态字段本身没被用到，却服务于动态复制：`DynamicCopy.getTargetField` 用它们把源字段名翻译成目标字段名。因此动态字段与动态复制共享同一套模式语义——前缀星与后缀星的"剩余部分"定义一致，才让 `*_s → *_all` 这样的映射可预测。

### 排序的稳定与同长度模式

`compareTo` 只比较模式串长度，同长度时返回 0，`Arrays.sort` 对对象数组是稳定排序，所以同长度模式保持加载时的相对顺序。这意味着当 `*_i` 与 `*_s` 同长度时，谁先定义谁先匹配——但两者后缀不同，不会真冲突。若真有两条同长度且都能命中同一字段的模式（例如 `user_*` 与 `*_i` 长度恰好相同），那么配置顺序就决定了结果。写模式时最好让不同规则的模式长度有差异，避免把优先级交给配置顺序。

<figure class="wiki-viz" data-viz="solr-dynamicfield-layout" data-kind="struct-layout" data-title="动态字段数组按模式长度降序排列与缓存表结构"></figure>

## 怎么实现的

### 第一步：加载时校验与排序

`IndexSchema` 加载字段时对每个动态字段调 `isValidDynamicField`：不许有默认值、不许 required、模式必须恰好一个星且在首或尾、不许重复。收集完后 `dynamicFieldListToSortedArray` 把 `List<DynamicField>` 转成数组并按 `compareTo` 排序，结果存进 `dynamicFields`。排序一次完成，运行时不再重排。

### 第二步：getFieldOrNull 先查显式表

`fields.get(fieldName)` 命中就直接返回。这条路径最快，也保证显式字段永远优先于动态字段——即使有 `*_i` 模式，一个显式声明的 `user_i` 仍按自己声明的类型走。注释里明确"若同名字段已在缓存里，不要让所有模式都匹配"。

### 第三步：查缓存再遍历模式

`dynamicFieldCache.getIfPresent(fieldName)` 命中就返回。否则遍历 `dynamicFields`，因数组已按长度降序，第一个 `df.matches(fieldName)` 命中的就是最具体模式。调 `df.makeSchemaField(fieldName)` 造字段，放进缓存再返回。循环结束还没命中就返回 null，上层 `getField` 会抛 `BAD_REQUEST` 说"undefined field"。

### 第四步：模式匹配的具体逻辑

`NameStartsWith.matches` 执行 `name.startsWith(fixedStr)`，例如 `title_s` 匹配模式 `*_s` 时 fixedStr 是 `_s`，`endsWith` 命中；`NameEndsWith.matches` 执行 `name.endsWith(fixedStr)`，例如模式 `user_*` 的 fixedStr 是 `user_`，`startsWith` 命中。注意命名有点反直觉：`NameStartsWith` 对应模式 `xxx*`（名字以固定串开头），`NameEndsWith` 对应模式 `*xxx`（名字以固定串结尾）。

### 第五步：写入时动态字段和显式字段同路

`DocumentBuilder.toDocument` 对每个输入字段调 `schema.getFieldOrNull(name)`，拿到的可能是显式字段也可能是动态生成的字段。后续 `addField` 用它的 `getType().createFields(...)` 把值变成 Lucene 字段——动态字段与显式字段在写入路径上完全同构，唯一区别是前者第一次访问时要造字段。

### 第六步：查询侧分析器也走动态分发

`IndexSchema.SolrIndexAnalyzer.getWrappedAnalyzer(fieldName)` 在显式 `analyzers` map 未命中时调 `getDynamicFieldType(fieldName).getIndexAnalyzer()`；`SolrQueryAnalyzer.getWrappedAnalyzer` 对查询侧做同样的事。所以动态字段不仅决定写入时怎么切词，也决定查询时怎么切词——两侧都从同一个类型对象取分析器，配套性与显式字段一样。

### 第七步：动态字段与复制的叠加

`getCopyFieldsList` 先处理 `dynamicCopyFields` 里的通配源模式，把它们转成针对当前源字段名的 `CopyField`。若一个未知字段 `foo_s` 命中动态字段 `*_s` 又命中动态复制 `*_s → *_all`，它既会作为 string 字段被索引，也会被复制进 `foo_all`。这两件事独立发生，分别走 `getFieldOrNull` 与 `getCopyFieldsList` 两条路径。

### 第八步：托管 schema 的变更路径

`ManagedIndexSchema.addDynamicFields`、`deleteDynamicFields`、`replaceDynamicField` 都在浅拷贝的新 schema 对象上重建 `dynamicFields` 数组与缓存。删除动态字段时要清理 `dynamicFieldCache` 里由该模式生成的实例，否则旧字段对象会残留。整体仍是"造新对象换指针"，读侧无需加锁。

<figure class="wiki-viz" data-viz="solr-dynamicfield-presence" data-kind="state-diff" data-title="同一未知字段在有与无动态模式时的入库结果"></figure>

## 一次操作里数据怎么变

跟踪字段名 `user_i` 取值 `42` 在四种 schema 配置下的入库结果，看四个量：是否生成字段、绑定类型、索引编码、无模式时的结局。

| 步 | schema 模式 | 生成的字段 | 绑定类型 | 索引编码 | 结局 |
|---|---|---|---|---|---|
| 0 | 无动态字段 | 无 | — | — | 报 undefined field |
| 1 | 只有 `*_i` | user_i | pint | IntPoint | 写入成功 |
| 2 | `*_i` 与 `user_*` | user_i | user_* 的类型 | 由该类型定 | 长模式优先 |
| 3 | 只有 `*` | user_i | * 的类型 | 由该类型定 | 兜底命中 |

### 第 0 步：没有模式时字段未知

`getFieldOrNull("user_i")` 在显式表、缓存、模式数组里都找不到，返回 null。`toDocument` 里 `used` 保持 false，`hasField` 为 true，最终抛 `BAD_REQUEST` 说"unknown field 'user_i'"。若通过查询路径访问，`getField` 抛的是"undefined field"。这就是"无模式时字段被丢弃"的准确含义——不是静默忽略，而是报错拒绝。

### 第 1 步：匹配后置后缀模式

模式数组里只有 `*_i`（`NameEndsWith`，fixedStr=`_i`）时，`user_i.endsWith("_i")` 为真，命中。`makeSchemaField("user_i")` 用原型（绑 `pint`）造字段，缓存起来。写入时 `pint` 的 `createField` 产出 IntPoint，支持范围查询。

### 第 2 步：两个模式同时命中时取长的

若同时有 `*_i`（3 字符）与 `user_*`（6 字符），排序后 `user_*` 在前。`user_i` 既以 `_i` 结尾也以 `user_` 开头，但遍历先遇到 `user_*`，命中后 `break`，所以绑的是 `user_*` 的类型。这就是为什么"更具体的模式优先"——具体实现只是"按长度降序 + 首个命中"。

### 第 3 步：通配模式兜底

`*` 是长度为 1 的 `NameEndsWith`，fixedStr 是空串，`name.endsWith("")` 恒为真。它排在数组最后，只有所有具体模式都没命中时才生效。这也是为什么可以把它当"默认字段类型"用——只是注释指出 default field 的实现方式与之等价，但 Solr 已经移除了单独的 default 字段机制。

### 缓存让重复访问变便宜

第一次见到 `user_i` 时跑了一次模式循环并造了字段；之后每次 `getFieldOrNull("user_i")` 都在 `dynamicFieldCache` 命中，不再遍历模式。在一个文档批次里有成千上万个 `user_i` 字段时，这个缓存把 O(模式数) 的匹配降到一次哈希查找——这也是动态字段能用于高基数场景的原因。

### 动态字段让 schemaless 写入成立

回看四步，`getFieldOrNull` 是写入与查询共用的字段名解析入口。动态字段存在时，这个入口为任何"看起来像某类数据"的字段名返回可用类型，于是客户端无需先改 schema 再写入。代价是类型选择由命名约定决定——字段名起错后缀，值就被绑到错误类型，而且错误只在写入或查询时才暴露。把动态模式当成"命名即类型契约"来设计，比事后补救更省事。

## 关键取舍

### 取舍一：模式只能前缀星或后缀星 vs. 任意正则

Solr 限制模式只能有一个星且在首或尾，换来 O(1) 的 `startsWith`/`endsWith` 匹配和简单的长度排序。代价是表达力有限——不能写 `user_*_i` 这样的中间通配。这个限制由 `isValidFieldGlob` 在加载期强制执行。

### 取舍二：按长度排序取首个 vs. 收集全部命中再裁决

排序法只需一次线性扫描、首个命中即返回；代价是"更具体"被简化成"模式串更长"，无法表达"后缀规则比前缀规则更重要"这类语义。若一个前缀模式恰好比后缀模式短，即使业务上后缀更具体，也会被前缀抢走。

### 取舍三：现场造字段并缓存 vs. 预生成所有字段

按需生成避免枚举无限字段名空间，缓存让重复访问变快；代价是缓存本身要有失效机制——模式集合变了必须换新 schema 对象连带换缓存。这是"不可变快照"立场在动态字段上的又一次体现。

### 取舍四：显式字段优先 vs. 模式优先

`fields` map 先查，使显式声明永远压过动态模式。好处是用户可以为特例字段精确指定类型；代价是改一个显式字段不会被模式"自然接住"，要显式改声明。这个优先级是写死在 `getFieldOrNull` 顺序里的。

## 边界与常见误解

**误解一：以为模式可以是任意通配符。** 只能有一个 `*` 且在开头或结尾，中间通配不支持。

**误解二：以为多个模式命中会报错。** 不会，按模式串长度降序取首个命中，更长的优先。

**误解三：以为动态字段是预先生成好的。** 实际是第一次访问字段名时 `makeSchemaField` 现场造，并放进 `dynamicFieldCache`。

**误解四：以为动态字段能设默认值或 required。** `isValidDynamicField` 明确禁止，加载期抛 `SERVER_ERROR`。

**误解五：以为 `NameStartsWith` 匹配以某串结尾的字段。** 恰好相反：`NameStartsWith` 对应模式 `xxx*`，用 `startsWith` 匹配；`NameEndsWith` 对应 `*xxx`，用 `endsWith` 匹配。

**误解六：以为 `*` 模式会抢走具体模式的字段。** `*` 长度最短排最后，只有其他模式都不命中才兜底。

**误解七：以为无模式时字段被静默忽略。** 写入路径抛"unknown field"，查询路径抛"undefined field"，都是显式错误。

**误解八：以为动态字段只影响写入。** 查询侧分析器也走 `getDynamicFieldType` 分发，两侧都从同一类型对象取。

**误解九：以为同长度模式冲突会报错。** 不会；`compareTo` 返回 0 时稳定排序保留配置顺序，由先后决定谁先命中，因此最好让模式长度有差异。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/schema/IndexSchema.java` | `getFieldOrNull` | 显式表 → 缓存 → 模式数组的查找顺序 |
| `solr/core/src/java/org/apache/solr/schema/IndexSchema.java` | `isValidDynamicField` | 单星、无默认值、无 required 的校验 |
| `solr/core/src/java/org/apache/solr/schema/IndexSchema.java` | `compareTo` | 按模式长度降序，长模式优先 |
| `solr/core/src/java/org/apache/solr/schema/IndexSchema.java` | `makeSchemaField` | 用原型现场生成字段实例 |
| `solr/core/src/java/org/apache/solr/update/DocumentBuilder.java` | `getFieldOrNull` | 写入路径的动态字段入口 |

## 参考

- [Apache Solr 官方仓库](https://github.com/apache/solr)：`IndexSchema`、`DynamicReplacement`、`SchemaField` 的源码出处。
- [Solr 动态字段文档](https://solr.apache.org/guide/solr/latest/indexing-guide/schema-elements.html#dynamic-fields)：模式定义与匹配规则。
- [Caffeine Cache 文档](https://github.com/ben-manes/caffeine)：`dynamicFieldCache` 所用的缓存实现。

## 与主核 / AI 的关系

主核用显式 catalog 定义列，Solr 用动态模式让未声明字段自动获得类型。五条工程启示：

1. **限制表达力换可预测性。** 只许前缀星或后缀星，让匹配与优先级都变成 O(1) 和一次排序，避免任意正则带来的性能与歧义。
2. **优先级要有一条可解释的规则。** "长模式优先"虽然简单，但确定、可预测——比"最具体的语义优先"这种主观判断更适合工程系统。
3. **按需物化 + 缓存。** 无限字段名空间不能预生成，第一次访问时造实例再缓存，把重复成本降到哈希查找。
4. **显式声明压过模式。** 特例用显式字段表达，模式只做兜底——给系统留一条精确控制的出口。
5. **缓存要随配置整体换代。** 模式集合变化时用新 schema 对象连带换缓存，避免半新半旧；这与读侧无锁的立场一脉相承。

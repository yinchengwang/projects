---
project: solr
feature: copyfield-doc-build
title: CopyField 的字段复制
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/schema/IndexSchema.java
    symbols: [getCopyFieldsList, registerCopyField, loadCopyFields, copyFieldsMap, copyFieldTargetCounts, isCopyFieldTarget, getCopySources]
  - path: solr/core/src/java/org/apache/solr/schema/CopyField.java
    symbols: [CopyField, getSource, getDestination, getMaxChars, getLimitedValue, UNLIMITED]
  - path: solr/core/src/java/org/apache/solr/update/DocumentBuilder.java
    symbols: [toDocument, getCopyFieldsList, addCopyFields, addOriginalField, addField, getFieldOrNull, usedFields]
  - path: solr/core/src/java/org/apache/solr/schema/SchemaField.java
    symbols: [SchemaField, getName, getType, multiValued, createFields]
---

# CopyField 的字段复制

## 先讲个场景

你有两个字段：`title`（标题）和 `body`（正文），查任意一个词只能命中对应字段。用户想要"在标题或正文里搜这个词"时，得写 `q=title:quick OR body:quick`。如果还有 `summary`、`tags`、`author_bio` 五个字段都要参与，查询串会越来越长，而且每加一个字段就要改所有查询代码。`copyField` 给出的办法是：把这几个字段的内容都复制进一个统一的 `catchall` 字段，查询只写 `q=catchall:quick`。客户端仍然只提交 title 和 body——catchall 不需要客户端填值，复制发生在文档进入 Lucene 之前。

关键问题是复制到底在哪一步发生、复制进去的值按谁的分析器切词。答案是：在 `DocumentBuilder.toDocument` 里，对输入文档的每个字段查 `schema.getCopyFieldsList(name)`，拿到目标字段列表后逐个调 `addCopyFields`——它用目标 `SchemaField` 的类型去 `addField`。所以目标字段的分析器决定索引里最终存什么词项，源字段只提供字符值。理解"复制是建 Document 时的字段展开，不是索引后的数据同步"，是排查复制不生效、复制后词项不对的第一原则。

## 一句话职责

`CopyField` 在 schema 里声明"源字段 → 目标字段"的映射；写入时 `DocumentBuilder` 把源值按目标字段类型再索引一次，让多个来源汇聚到一个统一字段，客户端无需为目标字段填值。

## 机制是什么

### 复制关系是加载期注册的表

`IndexSchema.loadCopyFields` 遍历 `<copyField>` 节点，读 `source` 与 `dest` 属性，再调 `registerCopyField(source, dest, maxCharsInt)`。注册结果放进两个结构：`copyFieldsMap` 是 `Map<String, List<CopyField>>`，key 是源字段名（或通配模式），value 是 `CopyField` 列表；`copyFieldTargetCounts` 记录每个目标字段被多少个指令指向。加载时还检查目标不能是 uniqueKey 字段，否则抛 `SERVER_ERROR`。

### CopyField 对象本身很薄

`CopyField` 只有三个字段：`source`（源 SchemaField）、`destination`（目标 SchemaField）、`maxChars`（复制字符上限，`UNLIMITED = 0` 表示不限）。`getLimitedValue` 在 `maxChars > 0` 且取值更长时截断到前 `maxChars` 个字符。它不持有分析器、不做切词——它只是"谁复制到谁、最多多少字"的数据对象。

### 建文档时按源字段查列表

`DocumentBuilder.toDocument` 遍历输入的 `SolrInputField`，对每个字段先调 `schema.getFieldOrNull(name)` 拿源 SchemaField，再调 `schema.getCopyFieldsList(name)` 拿所有要复制到的目标。这一步发生在把字段加入 Lucene `Document` 之前，所以复制是输入文档到索引文档的转换阶段完成的，不是索引写完之后再补。

### 用目标字段类型重新 addField

`addCopyFields` 对每个 `CopyField cf` 取 `cf.getDestination()`，然后调 `addField(out, destinationField, fieldValue, ...)`。`addField` 内部会走目标字段类型的 `createFields`，也就是用目标字段的分析器把同一个字符值重新切词。所以源字段是 `string` 整值、目标字段是 `text_general` 分词时，catchall 里存的是切好的词项——复制传的是字符值，不是已切好的词项。

### 目标是多值字段才能接多个来源

若多个源复制到同一个目标，`addCopyFields` 检查 `if (!destinationField.multiValued() && destHasValues)` 就抛 `BAD_REQUEST`，消息是"Multiple values encountered for non multiValued copy field"。`usedFields` 集合记录目标是否已经有值。`loadCopyFields` 末尾还会对 `copyFieldTargetCounts > 1` 且非多值的目标打 warn——多个来源指向单值字段在加载期就给出预警。

<figure class="wiki-viz" data-viz="solr-copyfield-build-flow" data-kind="flow-chart" data-title="文档入库时 CopyField 在建 Document 阶段被触发"></figure>

## 数据结构长什么样

### 两张表的分工

| 结构 | 类型 | 作用 |
|---|---|---|
| `copyFieldsMap` | `Map<String, List<CopyField>>` | 源字段名/模式 → 目标指令列表 |
| `copyFieldTargetCounts` | `Map<SchemaField, Integer>` | 目标字段 → 被多少指令指向 |
| `dynamicCopyFields` | `DynamicCopy[]` | 源模式含 `*` 的通配复制指令 |

`copyFieldsMap` 服务精确源字段查询，`dynamicCopyFields` 服务通配源模式。两者合起来让 `getCopyFieldsList(sourceField)` 既能命中精确源，也能命中模式源。`isCopyFieldTarget(f)` 直接查 `copyFieldTargetCounts.containsKey(f)`，用来判断某个字段是不是复制目标。

### 动态复制的目标名替换

`DynamicCopy` 继承 `DynamicReplacement`，其 `getTargetField(sourceField)` 先调 `pattern.remainder(sourceField)` 取源名去掉模式后的剩余部分，再调 `destination.pattern.subst(remainder)` 拼出目标名，最后 `makeSchemaField` 造出目标字段。前缀模式 `*_s` 的 remainder 是去掉后缀的部分，后缀模式 `s_*` 的 remainder 是去掉前缀的部分——两者分别对应 `NameEndsWith` 与 `NameStartsWith` 的 remainder 实现。所以一条 `*_txt → *_all` 指令会把 `title_txt` 复制到 `title_all`，不需要写 N 条精确指令。

### maxChars 的边界语义

`CopyField.getLimitedValue(val)` 的判据是 `maxChars == UNLIMITED || val.length() < maxChars ? val : val.substring(0, maxChars)`。注意用的是严格小于：长度恰好等于 `maxChars` 时走 substring，结果相同但多一次拷贝。`maxChars` 为负在构造时就抛 `IllegalArgumentException`。加载期 `maxChars` 解析失败只打 warn、按不限处理，所以一个写错的 `maxChars="abc"` 不会让配置加载失败，但会悄悄变成全量复制——排查截断不生效时要回看加载日志。

### 精确表与通配数组的查找成本

`getCopyFieldsList(sourceField)` 每次调用都先遍历 `dynamicCopyFields` 数组，把能匹配当前源名的通配指令转成 `CopyField`，再追加 `copyFieldsMap.get(sourceField)` 的固定列表。因此通配指令越多，每个字段的写入成本越高——这是把灵活性放在写入路径上的直接代价。固定指令表是哈希命中，成本与条目数无关；通配数组则线性扫描。若 schema 里定义了几十条 `*_s`、`*_i` 这样的通配复制，每个输入字段都要把整个数组过一遍。

### 目标计数与字段删除的连锁

`copyFieldTargetCounts` 不仅用于加载期 warn，也是字段删除时的核对表。`ManagedIndexSchema` 删字段时，若该字段是复制目标，必须把指向它的指令一并清掉，否则会留下悬空的目标引用。删除源字段时，`removeCopyFieldSource` 会把相关指令摘出来，再 `rebuildCopyFields` 用新的 SchemaField 重建。这一连串操作都在浅拷贝的新 schema 对象上进行，因此在跑的 searcher 不受影响——又一个"变更换对象"的实例。

### CopyField 对象的三元组

每个 `CopyField` 实例保存 `(source, destination, maxChars)`。`source` 与 `destination` 都是活着的 `SchemaField` 引用，不是名字字符串——加载时 `registerCopyField` 已经把名字解析成对象。`maxChars` 默认 `CopyField.UNLIMITED`，可以在 `<copyField>` 上用 `maxChars` 属性限制。构造时若 `source` 或 `destination` 为 null 抛 `IllegalArgumentException`，`maxChars` 为负也抛同样异常。

### 动态复制的目标名替换

`DynamicCopy` 继承 `DynamicReplacement`，`getTargetField(sourceField)` 用 `pattern.remainder(sourceField)` 取源名里去掉模式的剩余部分，再用 `destination.pattern.subst(remainder)` 拼出目标字段名。例如源模式 `*_txt`、目标模式 `*_all`，源字段 `title_txt` 复制进 `title_all`。这让"一批字段各自复制到对应的另一批字段"不必写 N 条指令。

### 唯一键不能作为目标

`loadCopyFields` 明确检查 `dest.equals(uniqueKeyFieldName)` 就抛错。这是硬性限制——uniqueKey 是文档身份，如果允许复制覆盖，多条源可能写出同一个 id 值，破坏文档唯一性。`DocumentBuilder.addCopyFields` 里还有一行 TODO：ban copyField populating uniqueKeyField；注释说"too problematic to support"，目前靠加载期检查拦住标准声明路径。

<figure class="wiki-viz" data-viz="solr-copyfield-relations" data-kind="graph-relate" data-title="多个源字段复制进同一个目标字段的多对一关系"></figure>

## 怎么实现的

### 第一步：加载期解析 copyField 指令

`IndexSchema.loadCopyFields` 从根节点与 `<fields>` 子节点里收集所有 `<copyField>`，读 `source`、`dest`、`maxChars`。`maxChars` 解析失败只打 warn、按 `UNLIMITED` 处理，不中断加载。目标若是 uniqueKey 直接抛错。

### 第二步：registerCopyField 分流精确与通配

`registerCopyField` 先判断 source/dest 是否是合法 glob（只有一个 `*` 且在开头或结尾）。四种组合分别处理：源与目标是精确字段时直接放进 `copyFieldsMap`；源是通配时创建 `DynamicCopy` 放进 `dynamicCopyFields`；目标是动态字段引用时创建 `DynamicField` 作为目标。最后一律 `incrementCopyFieldTargetCount(dest)`。

### 第三步：写入时按字段名取复制列表

`DocumentBuilder.toDocument` 对每个输入字段调 `getCopyFieldsList(name)`。该方法先把所有 `dynamicCopyFields` 里能用当前源名生成目标的转成 `CopyField` 加入结果，再把 `copyFieldsMap.get(sourceField)` 的固定指令追加进来。所以一个源字段可以同时命中通配指令和精确指令。

### 第四步：源字段本身也要合法

`toDocument` 里 `sfield = schema.getFieldOrNull(name)`，如果为 null 且没有复制指令接住，`used` 标志保持 false，最后抛 `BAD_REQUEST` 说"unknown field"。但注意：即使源字段未定义，只要它命中了动态复制指令（`copyFields != null`），值仍会被复制——`addCopyFields` 不要求 `sfield` 非 null。这正是"模式能接住未知字段"的入口。

### 第五步：逐个目标 addField

`addCopyFields` 对每个目标先做三类检查：DenseVectorField 只能复制到同类型；目标非多值且已有值时抛错；`maxChars` 大于 0 且源值是 `CharSequence` 时截断。然后调 `addField(out, destinationField, fieldValue, ...)`，用目标字段类型建 Lucene 字段，并把目标名加入 `usedFields`。

### 第六步：目标分析器决定最终词项

`addField` 最终走到目标 `SchemaField.getType().createFields(...)`。如果目标是文本类型，分析器把值切成词项；如果目标是字符串类型，整值作为一个词项。源字段类型只决定"原值怎么被读出来"，不决定复制进目标后怎么切词。这是排查"复制了却搜不到"的关键——看目标字段的分析器，而不是源的。

### 第七步：核必填字段与移动最大字段

复制处理完后，`toDocument` 遍历 `schema.getRequiredFields()`，缺失的用默认值补上，否则抛"missing required field"。最后 `moveLargestFieldLast(out)` 把最大的 stored 字段挪到 Document 末尾，让 Lucene 在不取回它时可以跳过加载——这是独立于复制但同一阶段的优化。

### 第八步：schema 变更时复制表一起重建

托管 schema 下 `ManagedIndexSchema` 的 `addFields`、`deleteField`、`addCopyFields`、`deleteCopyFields` 都会浅拷贝 `copyFieldsMap` 与 `copyFieldTargetCounts` 到新 schema 对象，再在新对象上增删。字段被删时要 `removeCopyFieldSource` 与 `rebuildCopyFields` 重接引用。整个过程仍是"造新对象换指针"，旧 searcher 持有的旧 schema 继续用旧复制表。

<figure class="wiki-viz" data-viz="solr-copyfield-target-analysis" data-kind="state-diff" data-title="同一个源值复制到不同分析器目标字段的索引结果"></figure>

## 一次操作里数据怎么变

跟踪源字段 `title`（string 类型）取值 "Quick Brown Fox" 复制到不同目标时的变化，看四个量：目标类型、目标词项、查询 quick 是否命中、是否要求多值。

| 步 | 目标字段 | 目标类型 | 索引词项 | 查 quick | 多值要求 |
|---|---|---|---|---|---|
| 0 | 无复制 | — | title 整值 | 不命中 | — |
| 1 | catchall | text_general | quick/brown/fox | 命中 | 单值即可 |
| 2 | catchall | string | Quick Brown Fox | 不命中 | 单值即可 |
| 3 | 第二个源也复制进 catchall | text_general | 追加词项 | 命中 | 必须 multiValued |

### 第 0 步：没有复制时各字段独立

只对 `title` 建索引，值作为整值存。查 `catchall:quick` 什么都找不到——catchall 字段根本没被填过。这是没有 copyField 时的默认状态。

### 第 1 步：复制到文本目标

`title` 的值 "Quick Brown Fox" 被取出来，交给目标 `catchall` 的类型 `text_general` 的 `createFields`。索引分析器切成 quick/brown/fox 三个词项。查 `catchall:quick` 命中。注意源字段仍是 string，整值没被改动——复制是"按目标类型再索引一次"。

### 第 2 步：复制到字符串目标

目标换成 `string` 类型后，同一个值作为整值词项存入 catchall。查 `catchall:quick` 落空，只有查完整值才命中。复制本身成功了，但目标分析器决定了可搜性——这是最常见的误判点。

### 第 3 步：多个源汇入同一目标

若 `body` 也复制进 catchall，且 catchall 不是 `multiValued`，`addCopyFields` 发现 `usedFields` 里已有 catchall 就抛 `BAD_REQUEST`。所以汇聚字段必须声明 `multiValued="true"`。加载期 `copyFieldTargetCounts` 也会对多源单值目标打 warn。

### 复制是展开不是同步

回看四步，`CopyField` 从不修改源字段，也不在索引后运行。它只在 `toDocument` 阶段把字符值展开成额外的 Lucene 字段。已写入的文档不会因为后来新增 copyField 指令而补上目标值——必须重新索引。这与"触发器"或"视图"的直觉不同，是操作上最容易踩的坑。

### 为什么目标类型比源类型更值得关注

排查复制问题时，最常见的错误是盯着源字段的分析器找原因。但复制链里源类型只参与"把输入值规范成可读字符"，从 `addCopyFields` 开始，值就完全交给目标 `SchemaField` 的类型处理。若目标是文本类型，切词、大小写归一、停用词过滤都由目标的分析链决定；若目标是字符串或点字段类型，则整值或数值编码由目标决定。因此当"复制成功却搜不到"时，第一件事应该是打开 schema 看目标的 `<field>` 绑了哪个 `type`，而不是回头查源。这条经验在三件套与类型绑定两页里也反复出现：Solr 的字段行为始终由持有它的类型对象定义，复制只是把同一个值再喂给另一个类型一次。

### 通配复制与动态字段的组合效果

当源模式与目标模式都带 `*` 时，`DynamicCopy.getTargetField` 会把源名去掉模式前缀或后缀后的剩余部分，拼进目标模式。这意味着 `*_txt` → `*_all` 一条指令能同时覆盖 `title_txt`、`body_txt`、`summary_txt`，分别写进 `title_all`、`body_all`、`summary_all`。如果目标只有一个固定的 `catchall`，则多条源会汇聚到同名字段，此时 `multiValued` 与 `usedFields` 的检查就成了唯一防线。理解"模式替换生成的是字段名而不是值"，才能判断一条通配复制到底会产出几个目标、会不会触发单值冲突。

## 关键取舍

### 取舍一：目标多值 vs. 单值

多值目标能接多个来源，代价是字段值列表变长、排序聚合要用 `multiValuedFieldCache()` 语义；单值目标更省，但只能有一个来源，多源会抛错。`copyFieldTargetCounts` 的加载期 warn 把风险提前暴露。

### 取舍二：精确源表 vs. 通配模式

`copyFieldsMap` 让精确源查找是一次哈希命中，`dynamicCopyFields` 让模式覆盖未知字段。两者叠加让 `getCopyFieldsList` 要遍历通配数组再合并精确列表，查询成本略高，但换来"新增字段不用改 schema"的灵活性。

### 取舍三：复制时截断 vs. 全量复制

`maxChars` 能限制复制长度，避免 catchall 被超长正文撑爆；代价是截断后尾部词项丢失，搜不到。默认 `UNLIMITED` 保真，但要求运维自己控制源字段长度。

### 取舍四：目标分析器独立 vs. 继承源分析器

Solr 让目标字段类型决定复制后的切词，而不是继承源字段的分析器。好处是同一个 catchall 可以统一配置一套适合搜索的分析链；代价是源与目标的规则可能不一致，需要写 schema 的人显式对齐。

## 边界与常见误解

**误解一：以为复制发生在索引写完之后。** 实际在 `DocumentBuilder.toDocument` 建 Document 阶段完成，新增指令不会补旧文档。

**误解二：以为客户端要给目标字段填值。** 目标字段由 `addCopyFields` 填充，客户端只提交源字段。

**误解三：以为复制传的是已切好的词项。** 传的是字符值，目标字段类型重新 `createFields`，切词按目标分析器做。

**误解四：以为多个源能复制到单值目标。** 第二个源会触发 `BAD_REQUEST`；目标必须 `multiValued="true"`。

**误解五：以为 uniqueKey 可以当复制目标。** `loadCopyFields` 明确抛错拦下。

**误解六：以为源字段必须先显式定义才能被复制。** 源字段未定义但命中动态复制指令时，`addCopyFields` 仍会执行；只有既未定义也无复制才报 unknown field。

**误解七：以为 maxChars 截断按词边界。** `getLimitedValue` 是 `val.substring(0, maxChars)`，按字符硬截，可能切在词中间。

**误解八：以为 maxChars 写错会让 core 起不来。** 加载期解析失败只打 warn，按 `UNLIMITED` 处理，复制变成全量。

**误解九：以为删字段只删字段本身。** 若字段是复制目标或源，托管 schema 还要清掉指向它的指令、重建剩余复制表，否则会留下悬空引用。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/schema/IndexSchema.java` | `loadCopyFields` | 加载期解析指令并拦截 uniqueKey 目标 |
| `solr/core/src/java/org/apache/solr/schema/IndexSchema.java` | `getCopyFieldsList` | 合并通配与精确复制指令 |
| `solr/core/src/java/org/apache/solr/schema/CopyField.java` | `getLimitedValue` | 按 maxChars 截断源值 |
| `solr/core/src/java/org/apache/solr/update/DocumentBuilder.java` | `addCopyFields` | 用目标字段类型建 Lucene 字段 |
| `solr/core/src/java/org/apache/solr/schema/SchemaField.java` | `multiValued` | 决定目标能否接多个源 |

## 参考

- [Apache Solr 官方仓库](https://github.com/apache/solr)：`IndexSchema`、`CopyField`、`DocumentBuilder` 的源码出处。
- [Solr copyField 文档](https://solr.apache.org/guide/solr/latest/indexing-guide/schema-elements.html#copyfield)：复制指令的配置方式。
- [Solr 动态字段文档](https://solr.apache.org/guide/solr/latest/indexing-guide/schema-elements.html#dynamic-fields)：通配字段模式的定义。

## 与主核 / AI 的关系

主核用显式列类型在写入时决定编码，Solr 用 copyField 把一个值按另一个字段类型再编码一次。五条工程启示：

1. **展开发生在入口而非出口。** 在文档构造阶段展开，下游只需面对统一的字段集合。
2. **目标契约决定结果。** 复制传字符值、目标决定切词——跨系统传值时明确"谁负责解释语义"比传已编码结果更清晰。
3. **汇聚点要显式声明容量。** 多值目标是汇聚的前提，加载期就该对多源单值给出预警。
4. **通配覆盖未知但精确更快。** 两种查找路径并存时，把模式匹配放在列表前置、精确表放后面，兼顾灵活与常用路径的性能。
5. **配置变更不等于数据回填。** 新增复制规则只影响之后写入的文档，这一语义要在运维流程里讲清楚。

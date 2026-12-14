---
project: vespa
feature: fieldsets
title: FieldSets：默认字段集合与自定义分组
page_type: feature
schema_version: 2
refs:
  - path: config-model/src/main/java/com/yahoo/schema/FieldSets.java
    symbols: [FieldSets, addUserFieldSetItem, addBuiltInFieldSetItem, builtInFieldSets, userFieldSets, owner]
  - path: config-model/src/main/java/com/yahoo/schema/document/FieldSet.java
    symbols: [FieldSet, fieldNames, fields, queryCommands, matching, linguisticsProfile, addFieldName]
  - path: config-model/src/main/java/com/yahoo/schema/processing/BuiltInFieldSets.java
    symbols: [BuiltInFieldSets, SEARCH_FIELDSET_NAME, INTERNAL_FIELDSET_NAME, addDocumentFieldSet, addSearchFieldSet, process]
  - path: config-model/src/main/java/com/yahoo/schema/processing/FieldSetSettings.java
    symbols: [FieldSetSettings, checkFieldNames, checkMatching, checkTypes, checkLinguisticsTokens, assignLinguistics]
  - path: config-model/src/main/java/com/yahoo/schema/parser/ConvertParsedSchemas.java
    symbols: [convertFieldSet, addUserFieldSetItem, setMatching, queryCommands]
  - path: document/src/main/java/com/yahoo/document/DocumentType.java
    symbols: [DocumentType, addFieldSets, fieldSetAll, fieldSet, getAllUniqueFields, AllFields]
---

# FieldSets：默认字段集合与自定义分组

## 先讲个场景

假设一份 `.sd` 声明了十几个字段：`title`、`body`、`price`、`category`、`brand`、`embedding` 等等。前端有两个入口：搜索框只想在 `title` 与 `body` 上查全文，但结果卡片要显示 `title`、`price`、`category`；推荐接口只想做向量召回，绝不碰文本字段。如果每个入口都手写一份字段清单，两处清单会和 schema 里的字段声明各说各话——某天把 `body` 改名成 `description`，搜索代码里还留着旧名字，查询静默地变成只搜一个字段，召回悄悄掉下去，没有人会收到报错。Vespa 的答案是把这份清单写进 schema 本身：`fieldset searchfields { title, body }`，再给推荐接口写 `fieldset vectoronly { embedding }`。于是查询只带一个集合名，字段清单只有一份权威来源。

但这样做立刻带出三个必须弄明白的问题。第一，集合里装的到底是什么——是字段对象本身，还是一串名字？如果字段本体被删掉或改名，集合会跟着变，还是留下一个失效项？第二，框架自己有没有默认集合，`[document]`、`[search]`、`[internal]` 这三个方括号名字分别由谁填充？第三，schema 支持继承，子 schema 和父 schema 都声明了同名集合时，成员是相加、覆盖，还是各算各的？这三个问题的答案分布在 `FieldSets.java`、`BuiltInFieldSets.java`、`FieldSetSettings.java` 和 `DocumentType.java` 四处，这一页把它们串起来：集合的声明期形状、派生期校验、配置下发、运行期取用，以及每一处错配到底在什么时点被拦住。

## 一句话职责

`FieldSets` 是一个 schema 拥有的名字→集合注册表，把一组字段名打包成一个可复用的集合名；它保存的是名字清单而不是字段所有权，字段本体始终归文档类型所有；内置集（默认集）与用户集分两张 `LinkedHashMap` 存放，继承时在读取时合并父集，派生期再校验名字是否存在、类型是否相容，最后把集合成员写入索引配置与文档类型配置，让查询侧用一个集合名就能批量选字段。集合的价值在于消除重复：同一组字段可以在搜索入口、推荐入口、聚合脚本里反复引用，而字段清单只在 schema 里维护一次；字段一旦改名，所有引用这份集合的查询都会随部署重新解析，不会再各自握着一份过期名单。

## 机制是什么

### 集合是名字清单，不是字段容器

`FieldSet` 对象自己不持有任何 `Field` 或 `SDField` 的所有权。它的 `fieldNames` 是一个 `TreeSet<String>`，只记名字；`fields` 是一个 `TreeSet<ImmutableSDField>`，按 `ImmutableSDField::asField` 排序，而且注释明确写着「字段直到 derive 阶段才被赋值」。换句话说，声明期集合只是一张字符串清单，派生期才会把名字解析成不可变字段的引用集合。`addFieldName` 只往 `fieldNames` 里塞字符串，完全不查这个字段是否存在——查存在性是后面 `FieldSetSettings.checkFieldNames` 的职责。这个分工是理解一切失效场景的钥匙：集合是「指向字段表的名字指针」，不是「装着字段的盒子」。

### 两张表：内置集与用户集

`FieldSets` 实例持有 `Optional<Schema> owner` 和两张 `LinkedHashMap<String, FieldSet>`：`builtInFieldSets` 与 `userFieldSets`。用户集来自 `.sd` 里的 `fieldset` 块，由 `addUserFieldSetItem` 逐项加入，当集合名第一次出现时才 `new FieldSet(setName)`；内置集由派生 processor 写入，用 `computeIfAbsent(setName, FieldSet::new)` 一行完成「取或建」。`LinkedHashMap` 意味着插入顺序被保留——这是配置输出稳定、同名覆盖行为可预测的前提，但成员名字落在 `TreeSet` 里又会被排成字典序，两个顺序不要混为一谈。

### 继承合并发生在读取时，而不是写入时

`builtInFieldSets()` 与 `userFieldSets()` 都不是直接返回内部 map：当 `owner` 有父 schema 且自己那张表非空时，先 `new LinkedHashMap<>(父表)` 再 `putAll(自己的表)`，返回 `Collections.unmodifiableMap`；自己那张表为空时直接返回父表的不可修改视图；没有 owner 或没有继承时才返回自身视图。由此得到两条规则：父集合的成员在前、子集合在后；同名集合被子集合整体覆盖，不是合并成员。而且这个合并是「读时计算」——每次调用都会新建一份 map，内部真实表不因读取而改动。

### 派生期把名字绑到字段对象，并做部署期校验

`BuiltInFieldSets` 这个 `Processor` 在 `process` 里先 `addDocumentFieldSet()` 再 `addSearchFieldSet()`，最后 `schema.getDocument().setFieldSets(schema.fieldSets())`，把 schema 的集合表挂到文档类型上，使集合能随文档配置一起下发。`FieldSetSettings` 则遍历 `userFieldSets().values()`，依次跑 `checkFieldNames`、`checkMatching`、`checkNormalization`、`checkLinguisticsTokens`、`checkStemming`、`checkUnstemmedTextMix`、`checkTypes`、`assignLinguistics`：字段不存在、张量字段与普通字段混用、带 `tokens` 设置的词干不一致这三类是直接抛 `IllegalArgumentException`，其余多为 `deployLogger` 警告。也就是说，集合成员的错误绝大多数在部署期就炸出来，不会拖到查询时。

### 它不解决什么

它不拥有字段、不决定字段的索引方式、不做运行期的字段值取值。`FieldSet` 里的 `matching` 与 `linguisticsProfile` 是「集合整体用哪种匹配与语言配置」的派生结论，不是给成员字段重新设定属性；`queryCommands` 是从文法带过来的索引命令。它是「选字段的快捷方式」，而不是「新的字段类型」。集合里的每个字段仍然按自己的声明走索引、属性和摘要路径，`FieldSetSettings` 只检查它们能否安全地放在一起搜索；`IndexInfo` 也只是把集合展开成一组索引命令，不会为集合单独建一份数据。理解这一点，才不会误以为给字段分组就等于给它们重新定义了存储形态。

### 上下游是谁

- **上游**：`SchemaParser.jj` 把 `fieldset` 块解析成 `ParsedFieldSet`（纯数据类，只有 `fields`、`queryCommands`、`matchInfo`），`ParsedSchema.addFieldSet` 用 `verifyThat(!containsKey)` 拒绝重名；`ConvertParsedSchemas.convertFieldSet` 再把它转成运行期对象。
- **下游**：`IndexInfo.getConfig` 用 `notInCommands` 判断集合名是否已作为索引命令出现，未出现就 `addFieldSetCommands`，把 `queryCommands`、语言 profile 以及按成员字段推导出的索引/属性命令写进 indexinfo 配置；`SchemaInfo.addFieldSetConfig` 把内置集与用户集的成员清单都写进 schema-info 配置；文档类型侧 `DocumentType.addFieldSets` 把名字集合变成 `Set<Field>`。
- **邻居**：容器侧还有一个同名但不同包的 `com.yahoo.search.schema.FieldSet`，它实现 `FieldInfo`，用 `representativeField()` 取第一个 schema 已知字段来回答 `type()`、`isAttribute()`、`isIndex()`、`matchType()`——这是查询规划视图，和 config-model 的声明期对象是两回事。

<figure class="wiki-viz" data-viz="vespa-fieldsets-collection-state" data-kind="collection-state" data-title="字段集合里装着的字段名清单状态：集合只存名字，字段本体仍归文档类型"></figure>

## 数据结构长什么样

一张集合表其实横跨了三个对象：文法侧的 `ParsedFieldSet`、声明侧的 `FieldSet` 与运行期的 `DocumentType.fieldSets`。三者形状相近但职责不同，弄清各自持有什么，才能解释「为什么集合能引用还不存在的字段」以及「为什么改名不会自动同步」。

### `FieldSets`：两张表加一个 owner

```java
public class FieldSets {
    private final Optional<Schema> owner;
    private final Map<String, FieldSet> userFieldSets;
    private final Map<String, FieldSet> builtInFieldSets;
    public void addUserFieldSetItem(String setName, String field) { ... }
    public void addBuiltInFieldSetItem(String setName, String field) { ... }
    public Map<String, FieldSet> builtInFieldSets() { ... }
    public Map<String, FieldSet> userFieldSets() { ... }
}
```

`owner` 用来回溯父 schema：两张 getter 都靠它做继承合并。`addUserFieldSetItem` 是「先查再建」，集合不存在时先放一个新的 `FieldSet`，再 `addFieldName(field)`；`addBuiltInFieldSetItem` 是 `computeIfAbsent(...).addFieldName(field)` 的紧凑写法，语义相同。两者都不做去重以外的校验，`TreeSet` 天然吃掉重复名字。

### `FieldSet`：五个字段，两个在不同阶段赋值

| 字段 | 容器 | 什么时候填 | 作用 |
|---|---|---|---|
| `name` | `String`（final） | 构造时 | 集合名，配置里的键 |
| `fieldNames` | `TreeSet<String>` | 解析/派生期 | 名字清单，字典序 |
| `fields` | `TreeSet<ImmutableSDField>` | derive 期 | 解析后的字段引用 |
| `queryCommands` | `LinkedHashSet<String>` | 解析期 | 从 `fieldset` 块带来的索引命令 |
| `matching` / `linguisticsProfile` | `Matching` / `String` | `FieldSetSettings` 校验期 | 集合整体的匹配与语言配置结论 |

`fields` 与 `fieldNames` 并存是有意的：前者要等所有字段声明解析完、继承关系确定后才能填；后者文法一读到就能记下来。`FieldSetSettings.assignLinguistics` 只在成员数至少两个时才动作，且取第一个字段的 `getSearchLinguisticsProfile()`——注释说这只在所有成员共享同一 profile 时才有效。

### `ParsedFieldSet`：文法与对象之间的中转站

`ParsedFieldSet extends ParsedBlock`，只有 `fields`、`queryCommands`、`matchInfo` 三个可变成员，`getFieldNames()` / `getQueryCommands()` 都返回 `List.copyOf` 的快照。类注释明说「用尽量简单的数据结构，不要在这里放复杂逻辑」——校验和解析都留给后面的 processor。同名集合的拒绝发生在 `ParsedSchema.addFieldSet`：`verifyThat(! fieldSets.containsKey(fsName), "already has fieldset", fsName)`。

### 三个内置名字

`BuiltInFieldSets` 定义 `SEARCH_FIELDSET_NAME = "[search]"`（由 `addSearchFieldSet()` 从 `schema.extraFieldList()` 填充）和 `INTERNAL_FIELDSET_NAME = "[internal]"`（由 `CreateFastMapSearch`、`CreatePositionZCurve`、`Processor`、`UriHack` 等 processor 从不同位置填入）。第三个名字来自 `DocumentType.DOCUMENT`，即 `"[document]"`，由 `addDocumentFieldSet()` 从 `schema.getDocument().fieldSet()` 填充并跳过 `isExtraField()` 的字段。方括号是内置集的命名约定，用户集通常用普通标识符。

### 运行期 `DocumentType` 的 `fieldSets` 表

配置模型里的集合最终要在文档类型上落地。`DocumentType` 有一个 `Map<String, Set<Field>> fieldSets`，它是运行期查询解析集合名的唯一入口；理解它的构造方式，才能解释「同名集合在父子类型间到底怎么合并」。

`DocumentType` 有一个 `Map<String, Set<Field>> fieldSets`。`addFieldSets(Map<String, Collection<String>>)` 先把每个父类型同名集合的成员加进来，再按 `getAllUniqueFields()` 的顺序挑出名字命中的 `Field`，最后 `ImmutableSet.copyOf` 冻结；若传入表不含 `AllFields.NAME`，会自动补一份全字段集合。`fieldSet()` 等价于 `fieldSet(DOCUMENT)`，`fieldSetAll()` 等价于 `fieldSet(AllFields.NAME)`，`fieldSet(String name)` 直接从 map 取——注意它可能返回 `null`，集合名写错不会在取用点抛异常。

<figure class="wiki-viz" data-viz="vespa-fieldsets-reference-graph" data-kind="graph-relate" data-title="字段集合到文档类型字段表的引用关系：集合引用名字，字段本体归文档类型"></figure>

## 怎么实现的

### 第一步：`.sd` 的 `fieldset` 块落到 `ParsedFieldSet`

文法识别 `fieldset <名字> { ... }` 后，`ParsedFieldSet` 的 `addField` 与 `addQueryCommand` 逐条收进列表，`matchSettings()` 惰性建一个 `ParsedMatchSettings`。`ParsedSchema.addFieldSet` 把结果放进 `LinkedHashMap<String, ParsedFieldSet>`，插入前查重。到此为止没有任何语义校验：集合可以引用还不存在的字段，也可以把张量字段和普通字段写在一起。

### 第二步：`convertFieldSet` 写进 `userFieldSets`

`ConvertParsedSchemas.convertSchema` 遍历 `parsed.getFieldSets()` 调 `convertFieldSet`：先对每个字段名调 `schema.fieldSets().addUserFieldSetItem(setName, field)`；再把每个 query command 加进 `userFieldSets().get(setName).queryCommands()`；最后若有 match 设置，就临时造一个 `new SDField(setName, DataType.STRING)`，用 `ConvertParsedFields.convertMatchSettings` 转出 `Matching`，再 `setMatching` 到集合上。这里借 `SDField` 当转换器是历史实现留下的写法，集合本身并不是字段。

### 第三步：`BuiltInFieldSets` 派生三个内置集

processor 的 `process` 先 `addDocumentFieldSet()`：遍历 `schema.getDocument().fieldSet()`，跳过 `SDField.isExtraField()` 为真者，其余用 `DocumentType.DOCUMENT` 作为集合名调 `addBuiltInFieldSetItem`。再 `addSearchFieldSet()`：遍历 `schema.extraFieldList()`，用 `"[search]"` 作集合名。`"[internal]"` 则由别的 processor 在各自阶段追加（例如 `CreatePositionZCurve` 加 Z 曲线字段）。最后 `schema.getDocument().setFieldSets(schema.fieldSets())` 把两张表整体挂到文档类型，使它们在文档配置里可见。

### 第四步：`FieldSetSettings` 做部署期校验

`process` 遍历用户集依次检查：`checkFieldNames` 用 `schema.getField(f) == null` 收集不存在的名字，单个报 `Field 'x' in fieldset 'y' does not exist.`，多个报 `Fields a,b in ... do not exist.`；`checkMatching` 发现成员 matching 不一致就 `deployLogger.logApplicationPackage(Level.WARNING, ...)` 并把已经确定的 matching 设回集合；`checkLinguisticsTokens` 对每个字段与之前所有字段两两比较，显式 tokens 冲突直接抛异常；`checkTypes` 把 `TensorDataType` 成员与非张量成员分栈，两边都非空就抛 `Illegal mixing of tensor fields ... and non-tensor fields ...`；`assignLinguistics` 取第一个字段的搜索语言 profile 交给 `IndexInfo`。

### 第五步：`IndexInfo` 把集合变成可搜索索引命令

`IndexInfo.getConfig` 先写普通索引命令，再遍历 `fieldSets.values()`（构造时来自 `schema.fieldSets().userFieldSets()`），对 `notInCommands(fieldSet.getName())` 为真的集合调 `addFieldSetCommands`：写入 `queryCommands`、语言 profile，然后遍历 `fieldSet.fields()` 推导 stemming、normalizing、lowercasing 等命令。源码注释直说这一步是「Make user defined field sets searchable」——不写进 indexinfo 配置，集合名在搜索后端就没人认识。

### 第六步：`SchemaInfo` 把成员清单写进 schema-info

`SchemaInfo.addFieldSetConfig` 先写内置集再写用户集：每个集合建一个 `SchemaInfoConfig.Schema.Fieldset.Builder`，`name(fieldSet.getName())`，再对每个 `getFieldNames()` 调 `fieldSetBuilder.field(fieldName)`。容器侧据此知道一个集合名展开后是哪些字段，配合前一节的 `com.yahoo.search.schema.FieldSet.representativeField()` 推断类型与匹配方式。

### 第七步：`ConvertParsedTypes` 把集合挂到文档类型配置

`ConvertParsedTypes` 在构造待填充的文档类型时，先把文档内字段列表以 `"[document]"` 为键放进 `fieldSets`，再把每个解析后的 `schema.getFieldSets()` 以 `fieldset.name()` 为键、成员为值放进去，最后 `docToFill.addFieldSets(fieldSets)`。这一步把 config-model 的字符串清单交给运行期的 `DocumentType` 去解析成 `Set<Field>`。

### 第八步：`DocumentTypeManagerConfigurer` 在运行期重建集合

配置分发到节点后，`DocumentTypeManagerConfigurer` 遍历 `docTypeConfig.fieldsets()` 收集成 `Map<String, Collection<String>>`，同时收集 `importedfield`，再 `docType.addFieldSets(fieldSets)`。于是查询侧拿到的 `DocumentType.fieldSet(name)` 已经是一个不可变的 `Set<Field>`，按继承关系与声明顺序排好；`fieldSetAll()` 走 `AllFields.NAME` 那份自动补全的集合。

<figure class="wiki-viz" data-viz="vespa-fieldsets-membership-matrix" data-kind="matrix-grid" data-title="默认集与自定义集的成员对照矩阵：常用字段覆盖与专用字段分组"></figure>

## 一次操作里数据怎么变

把时间轴分成「部署期」和「查询期」两段看，集合的两次形态转换就很清楚。同一个集合名在两端指向的对象完全不同：部署期它是一串待校验的字符串，查询期它是一份冻结的 `Set<Field>`。

部署期，`.sd` 文本经文法变成 `ParsedFieldSet`（一串字符串），`convertFieldSet` 把它变成 `FieldSets.userFieldSets` 里的 `FieldSet`（仍是字符串清单，外加 matching 与 queryCommands），`BuiltInFieldSets` 补出 `[document]` / `[search]` / `[internal]`，`FieldSetSettings` 对每个用户集做存在性与类型校验——这一步若报 `Field 'x' ... does not exist`，部署直接失败，错集合不会流到线上。随后 `IndexInfo` 把集合转成 indexinfo 配置里的索引命令，`SchemaInfo` 把成员清单转成 schema-info 配置，`ConvertParsedTypes` 把同一份清单塞进文档类型配置。

查询期，请求只带集合名。`DocumentTypeManagerConfigurer` 已把文档类型配置还原成 `fieldSets` 映射，取用点调 `fieldSet(name)` 得到 `Set<Field>`；容器侧 `FieldSet.representativeField()` 从 schema 里找第一个已知成员，用它的 `isIndex()` / `isAttribute()` / `matchType()` 决定这条查询走索引还是属性、按什么匹配方式展开词项。结果里不会多出一个「集合字段」——集合只是筛选器，不进文档值。

再走一遍「删字段」的故障路径，就能看清这个设计的强约束：`fieldNames` 存的是字符串，删掉 `body` 声明不会自动从名为 `searchfields` 的集合里移除它；但下一次部署时 `FieldSetSettings.checkFieldNames` 会用 `schema.getField("body") == null` 抓到它并抛异常，把不一致挡在上线之前。运行期若集合名本身写错，`DocumentType.fieldSet(String)` 只会返回 `null`，不会抛错——这是它和部署期强校验之间有意的分工。实务里还要记住一个细节：`DocumentType.addFieldSets` 里父集合成员来自 `parent.fieldSet(entry.getKey())`，而自身成员来自 `getAllUniqueFields()`（按名字去重后的字段顺序）。因此「父在前、自身在后」的顺序在运行期与在 config-model 读时合并视图里的顺序口径并不相同——前者用于取 `Set<Field>`，后者用于生成配置清单，别把两者当成同一份排序。若集合被用在 `summary` 或排序表达式里，这个顺序差异还会影响结果的呈现顺序，部署前要在测试环境里用真实文档核对一遍。

## 关键取舍

### 名字清单 vs 字段对象引用

声明期只存 `TreeSet<String>`，换来的是文法解析简单、继承合并可以整体覆盖、配置输出稳定；代价是名字和字段之间可能短暂失配，必须靠部署期校验兜底。派生期再填 `TreeSet<ImmutableSDField>`，让 `IndexInfo.addFieldSetCommands` 能按成员的实际类型推导 stemming 等命令。两个阶段用两个集合表达，而不是一个可变对象里反复改状态。

### 部署期强校验 vs 查询期宽容

字段不存在、张量混用、tokens 冲突这三类是硬错误；matching、normalizing、stemming 不一致只是警告，集合会挑一个值继续工作（`checkMatching` 甚至注释了 TODO，承认当前行为是为了兼容历史）。查询期则完全信任已部署的配置：`fieldSet(name)` 查不到就返回 `null`，不再复核。这个取舍把校验成本一次性付在部署上，热路径不重复校验。

### 读时合并 vs 写时合并

继承集合的合并放在 `builtInFieldSets()` / `userFieldSets()` 里读时计算，并包成 `unmodifiableMap`：父类 schema 后续若被重新配置，子类读到的合并视图会跟着变，不需要在每条继承边上维护副本。代价是每次调用都新建 `LinkedHashMap`，在配置构建期调用频率很低，这个开销可以接受。

## 边界与常见误解

- **误解一：集合拥有字段本体。** 不是。字段本体归 `SDDocumentType` / `DocumentType` 的 `contentStructType`，`FieldSet` 只存名字，派生后才补一份不可变字段引用集合；删字段不会自动删集合项。
- **误解二：集合成员顺序就是 `.sd` 里的声明顺序。** 不是。`fieldNames` 是 `TreeSet`，按字典序；运行期 `Set<Field>` 则按 `getAllUniqueFields()` 的声明/继承顺序。两个顺序用途不同，别拿一个推另一个。
- **误解三：内置集和用户集可以随便同名覆盖。** 同名确实会 `putAll` 覆盖，但 `[document]` / `[search]` / `[internal]` 由多个 processor 在不同阶段填充，覆盖掉内置集意味着丢掉框架生成的成员，检索行为会变。方括号名字应视为保留字。
- **误解四：张量字段能和其他字段放一个集合里。** `FieldSetSettings.checkTypes` 明确把两边分开，混合就抛 `Illegal mixing of tensor fields ... and non-tensor fields ...`；向量召回与其他字段必须分集合。
- **误解五：集合名写错会报查询错误。** 不会。`DocumentType.fieldSet(String)` 直接 `fieldSets.get(name)`，未命中返回 `null`；只有在部署期引用了不存在的字段名才会被 `checkFieldNames` 拦住。
- **误解六：`fieldSetAll()` 与 `fieldSet()` 是同一份集合。** 不是。前者走 `AllFields.NAME`，包含隐藏的合成字段，后者只走 `DOCUMENT`；把摘要或过滤逻辑建立在 `fieldSetAll()` 上，会把内部字段暴露给查询。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `config-model/src/main/java/com/yahoo/schema/FieldSets.java` | `FieldSets`、`addUserFieldSetItem`、`addBuiltInFieldSetItem`、`builtInFieldSets`、`userFieldSets` | 两张集合表的注册与继承合并 |
| `config-model/src/main/java/com/yahoo/schema/document/FieldSet.java` | `FieldSet`、`fieldNames`、`fields`、`queryCommands`、`matching` | 集合对象的数据结构 |
| `config-model/src/main/java/com/yahoo/schema/parser/ParsedFieldSet.java` | `ParsedFieldSet`、`addField`、`getFieldNames` | 文法解析中转 |
| `config-model/src/main/java/com/yahoo/schema/parser/ConvertParsedSchemas.java` | `convertFieldSet`、`setMatching` | 解析对象转配置对象 |
| `config-model/src/main/java/com/yahoo/schema/processing/BuiltInFieldSets.java` | `BuiltInFieldSets`、`SEARCH_FIELDSET_NAME`、`INTERNAL_FIELDSET_NAME` | 内置集填充 |
| `config-model/src/main/java/com/yahoo/schema/processing/FieldSetSettings.java` | `FieldSetSettings`、`checkFieldNames`、`checkTypes`、`checkLinguisticsTokens` | 部署期校验 |
| `config-model/src/main/java/com/yahoo/schema/derived/IndexInfo.java` | `IndexInfo.getConfig`、`addFieldSetCommands`、`notInCommands` | 集合转索引命令 |
| `config-model/src/main/java/com/yahoo/schema/derived/SchemaInfo.java` | `SchemaInfo.addFieldSetConfig` | 成员清单写 schema-info |
| `config-model/src/main/java/com/yahoo/document/DocumentType.java` | `DocumentType.addFieldSets`、`fieldSet()`、`fieldSetAll()` | 运行期集合解析 |
| `container-search/src/main/java/com/yahoo/search/schema/FieldSet.java` | `FieldSet`、`representativeField`、`FieldInfo` | 查询规划视图 |

## 参考

- [Vespa 官方文档：fieldset 语法](https://docs.vespa.ai/en/reference/schemas/schemas.html#fieldset)
- [Vespa 源码仓库：config-model 模块](https://github.com/vespa-engine/vespa/tree/master/config-model)
- [Vespa 官方文档：文档类型与继承](https://docs.vespa.ai/en/documents.html)

## 与主核 / AI 的关系

**与主核的关系**：`FieldSets` 相当于主核里的「列族 / 视图定义」——把一组字段打包成一个逻辑名字，查询侧只认名字，物理侧仍按字段各自的类型与索引方式服务。差别在于 Vespa 把这份定义写进 `.sd` 并在部署期强校验（字段不存在、张量混用直接拒绝），而主核的视图定义通常在 catalog 里，字段删除往往留下依赖视图需要显式处理。Vespa 的「名字清单 + 派生期绑定」是一个值得借鉴的折中：声明期保持简单，派生期一次性把名字解析成对象并暴露错配。

**与 AI 工程的关系**：检索增强应用常需要「按场景选字段子集」——语义检索走向量字段、关键词检索走文本字段、结构化过滤走属性字段。把这些子集做成 schema 里的命名集合，而不是散落在各个 agent 的提示词或查询代码里，有三点好处：字段改名时部署期就能发现所有引用；查询只需传一个稳定的集合名；张量与文本不会在一个集合里误混。对 agent 系统来说，这相当于把「检索工具的参数 schema」收进受版本管理的配置，而不是让每个调用方自己拼字段清单。

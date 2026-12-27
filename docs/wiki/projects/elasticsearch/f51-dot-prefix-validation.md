---
project: elasticsearch
feature: dot-prefix-validation
title: "Elasticsearch 的 dot-prefix-validation 模块（modules/dot-prefix-validation）：抽象类 DotPrefixValidator<RequestType> 实现 MappedActionFilter，validateIndices 对以 '.' 开头的索引名发弃用警告（有状态）或抛 IllegalArgumentException（无状态/无状态模式且无产品来源头）；两个 Setting：cluster.indices.validate_dot_prefixes（bool 默认 true、NodeScope）与 cluster.indices.validate_ignored_dot_patterns（字符串列表、Dynamic）；四个子类 CreateIndexDotValidator、AutoCreateDotValidator、CreateDataStreamDotValidator、IndexTemplateDotValidator，由 DotPrefixValidationPlugin 在 createComponents 里 new 并登记为 actionFilters"
page_type: feature
schema_version: 2
refs:
  - path: modules/dot-prefix-validation/src/main/java/org/elasticsearch/validation/DotPrefixValidator.java
    symbols: [DotPrefixValidator, MappedActionFilter, VALIDATE_DOT_PREFIXES, cluster, indices, validate_dot_prefixes, Setting, NodeScope, IGNORED_INDEX_NAMES, IGNORED_INDEX_PATTERNS_SETTING, validate_ignored_dot_patterns, Pattern, PatternSyntaxException, IllegalArgumentException, DeprecationLogger, apply, getIndicesFromRequest, validateIndices, isInternalRequest, isStateless, getProductOrigin, stripDateMath, getFirstChar, isSystemName, IGNORED_INDEX_NAMES, deprecationLogger, deprecation, dot, index]
  - path: modules/dot-prefix-validation/src/main/java/org/elasticsearch/validation/DotPrefixValidationPlugin.java
    symbols: [DotPrefixValidationPlugin, Plugin, ActionPlugin, AtomicReference, MappedActionFilter, createComponents, clusterService, systemIndices, CreateIndexDotValidator, CreateDataStreamDotValidator, AutoCreateDotValidator, IndexTemplateDotValidator, getMappedActionFilters, getSettings, VALIDATE_DOT_PREFIXES, IGNORED_INDEX_PATTERNS_SETTING]
  - path: modules/dot-prefix-validation/src/main/java/org/elasticsearch/validation/CreateIndexDotValidator.java
    symbols: [DotPrefixValidator, CreateIndexDotValidator, CreateIndexRequest, getIndicesFromRequest, request, index, actionName, TransportCreateIndexAction]
  - path: modules/dot-prefix-validation/src/main/java/org/elasticsearch/validation/AutoCreateDotValidator.java
    symbols: [DotPrefixValidator, AutoCreateDotValidator, CreateIndexRequest, getIndicesFromRequest, request, index, actionName, AutoCreateAction]
  - path: modules/dot-prefix-validation/src/main/java/org/elasticsearch/validation/CreateDataStreamDotValidator.java
    symbols: [DotPrefixValidator, CreateDataStreamDotValidator, CreateDataStreamAction, Request, getIndicesFromRequest, request, getName, actionName]
  - path: modules/dot-prefix-validation/src/main/java/org/elasticsearch/validation/IndexTemplateDotValidator.java
    symbols: [DotPrefixValidator, IndexTemplateDotValidator, TransportPutComposableIndexTemplateAction, Request, getIndicesFromRequest, Arrays, asList, indices, HashSet, Set, actionName]
---

# Elasticsearch 的 dot-prefix-validation 模块（modules/dot-prefix-validation）：抽象类 DotPrefixValidator<RequestType> 实现 MappedActionFilter，validateIndices 对以 '.' 开头的索引名发弃用警告（有状态）或抛 IllegalArgumentException（无状态/无状态模式且无产品来源头）；两个 Setting：cluster.indices.validate_dot_prefixes（bool 默认 true、NodeScope）与 cluster.indices.validate_ignored_dot_patterns（字符串列表、Dynamic）；四个子类 CreateIndexDotValidator、AutoCreateDotValidator、CreateDataStreamDotValidator、IndexTemplateDotValidator，由 DotPrefixValidationPlugin 在 createComponents 里 new 并登记为 actionFilters

## 先讲个场景

Elasticsearch 里有一批「**以点开头**」的索引名（`.ml-state`、`.monitoring-es-8-…` 之类）。 **点前缀曾经允许、但正在被弃用**——**于是**有一个独立模块 `modules/dot-prefix-validation` 专门做这件事：**挂在动作过滤链上，在请求执行前检查请求里的索引名**。 **有状态（stateful）集群只发弃用警告；无状态（stateless）集群直接拒绝**。 **这一页看这个模块的六个文件。**


Elasticsearch 里有一批「**以点开头**」的索引名（`.ml-state`、`.monitoring-es-8-…` 之类）。

**点前缀曾经允许、但正在被弃用**——**于是**「有一个独立模块 `modules/dot-prefix-validation` 专门做这件事」。

**挂在动作过滤链上，在请求执行前检查请求里的索引名**。

**有状态（stateful）集群只发弃用警告；无状态（stateless）集群直接拒绝**。

**这一页看这个模块的六个文件。**

**它在 `modules/dot-prefix-validation` 下**——**于是**「是一个独立 module」。

**下面进入正文。**

**再看「这个模块有几个源文件」**——**于是**「`module-info.java` 加六个 Java 文件」。

**再看「`isStateless` 由谁决定」**——**于是**「`DiscoveryNode.isStateless(clusterService.getSettings())`」。

**再看「`IGNORED_INDEX_PATTERNS_SETTING` 那个设置的名字」**——**于是**「`cluster.indices.validate_ignored_dot_patterns`」。

**再看「`module-info.java` 有 13 行」**——**于是**「本页没读它的内容」

**再看「`DotPrefixValidator` 类的可见性是 `public abstract`」**——**于是**「要继承的」。

**再看「这个类名字里的 `DotPrefix`」**——**于是**「点前缀」。

**再看「这个模块的包名 `org.elasticsearch.validation`」**——**于是**「在 `validation` 包」。
## 一句话职责

`modules/dot-prefix-validation/src/main/java/org/elasticsearch/validation/` 下有：**`DotPrefixValidator<RequestType>`**（抽象类、`implements MappedActionFilter`）——两个 `Setting`、一串忽略名单、`apply(...)` 里取索引名调 `validateIndices`；**`DotPrefixValidationPlugin extends Plugin implements ActionPlugin`**——`createComponents` 里把四个子类 `new` 出来放进 `AtomicReference<List<MappedActionFilter>>`；四个子类 **`CreateIndexDotValidator`**（`TransportCreateIndexAction.TYPE.name()`）、**`AutoCreateDotValidator`**（`AutoCreateAction.NAME`）、**`CreateDataStreamDotValidator`**（`CreateDataStreamAction.NAME`）、**`IndexTemplateDotValidator`**（`TransportPutComposableIndexTemplateAction.TYPE.name()`），各自实现 `getIndicesFromRequest` 与 `actionName`。

## 机制是什么

### `DotPrefixValidator` 的两个 Setting

```
public static final Setting<Boolean> VALIDATE_DOT_PREFIXES = Setting.boolSetting(
    "cluster.indices.validate_dot_prefixes", true, Setting.Property.NodeScope);
public static final Setting<List<String>> IGNORED_INDEX_PATTERNS_SETTING = Setting.stringListSetting(
    "cluster.indices.validate_ignored_dot_patterns",
    List.of("\\.ml-anomalies-.*", ...),
    (patternList) -> patternList.forEach(pattern -> { Pattern.compile(pattern); ... }),
    Setting.Property.NodeScope, Setting.Property.Dynamic);
```

**第一个是布尔、默认 `true`**——**于是**「默认开启」。 **第二个是字符串列表、带校验器（每个 pattern 都要能 `Pattern.compile`）**——**于是**「默认值就是一串内置正则」。 **`Dynamic`**——**于是**「可运行时改」。 **构造器把它编译成 `Set<Pattern> ignoredIndexPatterns`、并注册 `addSettingsUpdateConsumer`**。

### `validateIndices` 的分支

```
Set<String> indices = getIndicesFromRequest((RequestType) request);
if (isEnabled) { validateIndices(indices); }
chain.proceed(task, action, request, listener);
```

**`apply` 先取索引名、再校验、再放行**——**于是**「校验在链上」。 **`validateIndices` 开头 `if (indices == null || isInternalRequest()) return;`**。 **`isStateless == false && productOrigin != null` 也 `return`**。 **然后对每个非空名字取首字符**：`.` 开头的才管；`<` 开头的先用 `stripDateMath` 去掉 `<>`。 **再过三道忽略**：`IGNORED_INDEX_NAMES`、`systemIndices.isSystemName`、`ignoredIndexPatterns` 的正则匹配。 **都不是** → **`isStateless` 时**：**有 `productOrigin` 只记 `logger.warn` 并 `continue`**（注释说 header 用户可控、将来也要拒绝）；**没有就 `throw new IllegalArgumentException("Index [" + index + "] name beginning with a dot (.) is not allowed")`**；**有状态时发 `deprecationLogger.warn(DeprecationCategory.INDICES, "dot-prefix", …)`**。

### 四个子类与插件

```
actionFilters.set(List.of(
    new CreateIndexDotValidator(context, clusterService, systemIndices),
    new CreateDataStreamDotValidator(context, clusterService, systemIndices),
    new AutoCreateDotValidator(context, clusterService, systemIndices),
    new IndexTemplateDotValidator(context, clusterService, systemIndices)));
```

**四个子类各覆盖 `getIndicesFromRequest` 与 `actionName`**——**于是**「每个负责一类请求」。 **`CreateIndexDotValidator` 与 `AutoCreateDotValidator` 都返回 `Set.of(request.index())`**。 **`CreateDataStreamDotValidator` 用 `request.getName()`**。 **`IndexTemplateDotValidator` 用 `new HashSet<>(Arrays.asList(request.indices()))`**。 **`DotPrefixValidationPlugin.getMappedActionFilters()` 返回 `actionFilters.get()`**。

<figure class="wiki-viz" data-viz="elasticsearch-f51-dot-prefix-validation" data-kind="flow-chart" data-title="Elasticsearch 的 dot-prefix-validation 模块：点前缀索引名校验"></figure>

## 数据结构长什么样

### 两个 Setting

| Setting | 类型 | 默认 | 属性 |
|---|---|---|---|
| `cluster.indices.validate_dot_prefixes` | `Boolean` | `true` | `NodeScope` |
| `cluster.indices.validate_ignored_dot_patterns` | `List<String>` | 一串内置正则 | `NodeScope`、`Dynamic` |

**于是**「一个布尔、一个列表」。 **于是**「列表带校验器」。 **于是**「只有后者 `Dynamic`」。

### 忽略名单

| 名单 | 形态 | 内容 |
|---|---|---|
| `IGNORED_INDEX_NAMES` | `Set<String>` | `.elastic-connectors-v1`、`.elastic-connectors-sync-jobs-v1`、`.ml-state` |
| `systemIndices.isSystemName(...)` | 方法 | 系统索引自动忽略 |
| `ignoredIndexPatterns` | `volatile Set<Pattern>` | 由 Setting 编译而来 |

**于是**「三道忽略」。 **于是**「名字先 `stripDateMath` 再比对」。 **于是**「正则用 `matches()` 全串匹配」。

### 四个子类的动作名

| 子类 | `actionName()` | 索引名来源 |
|---|---|---|
| `CreateIndexDotValidator` | `TransportCreateIndexAction.TYPE.name()` | `Set.of(request.index())` |
| `AutoCreateDotValidator` | `AutoCreateAction.NAME` | `Set.of(request.index())` |
| `CreateDataStreamDotValidator` | `CreateDataStreamAction.NAME` | `Set.of(request.getName())` |
| `IndexTemplateDotValidator` | `TransportPutComposableIndexTemplateAction.TYPE.name()` | `new HashSet<>(Arrays.asList(request.indices()))` |

**于是**「四个动作」。 **于是**「`actionName()` 名字与 `TYPE.name()`、`NAME` 两种写法混用」。 **于是**「都返回 `Set<String>`」。

### 内部请求的判定

**`isInternalRequest()`**：**`isSystemContext`**（`threadContext.isSystemContext()`）、**`actionOrigin` 非空**（`ACTION_ORIGIN_TRANSIENT_NAME`）、**`_security_privilege_category` 头等于 `"operator"`**——**于是**「三选一为真即内部」。


**读完这一节**：**一张 Setting 表、一张忽略名单表、一张子类表、一段内部请求判定**——**于是**形状清楚。

**「一个布尔、一个列表」**——**于是**「只有列表是 `Dynamic`」。

**「三个忽略」**——**于是**「名字、系统索引、正则」。

**再看「Setting 表里默认值的写法」**——**于是**「`true` 与『一串内置正则』」。

**于是**「后者是 `List.of(...)`」。

**再看「忽略名单表里 `IGNORED_INDEX_NAMES` 三个名字」**——**于是**「`.elastic-connectors-v1`、`.elastic-connectors-sync-jobs-v1`、`.ml-state`」。

**于是**「三个都是字符串」。

**再看「子类表里 `IndexTemplateDotValidator` 那一行」**——**于是**「`new HashSet<>(Arrays.asList(request.indices()))`」。

**于是**「它返回一个 `HashSet`」。

**于是**「其余三个都是 `Set.of(...)`」。

**再看「内部请求判定的三行」**——**于是**「`actionOrigin`、`isSystemContext`、`isInternalOrigin`、`isOperator`」。

**于是**「最后 `return isSystemContext || isInternalOrigin || isOperator`」。

**于是**「三项取或」。

**于是**「没有『全部同时成立』的要求」。

**再看「四个子类的构造器」**——**于是**「每个都收 `ThreadContext`、`ClusterService`、`SystemIndices` 三样」。

**于是**「都 `super(threadContext, clusterService, systemIndices)`」。

**于是**「参数一致」。

**于是**「表里没列构造、正文提一句」。

**再看「忽略名单表里『内容』那一列」**——**于是**「三个名字是直接写的字符串字面量」。

**于是**「正则用 `volatile Set<Pattern>` 存编译结果」。

**于是**「`Pattern` 不可变」。

**于是**「每次更新换整个集合」。

**再看「子类表里 `actionName()` 那一列」**——**于是**「两个用 `TYPE.name()`、两个用 `NAME`」。

**于是**「写法不同、结果都是字符串」。

**于是**「表里一字不差抄」。

**于是**「可对照源码」。


**再看「`isInternalRequest()` 的三项」**——**于是**「`isSystemContext`、`isInternalOrigin`、`isOperator`」。

**于是**「三选一」。

**再看「Setting 表里『属性』那一列」**——**于是**「`NodeScope` 两个、`Dynamic` 一个」。

**于是**「表里三格」。

**于是**「只写看到的」。


**再看「四个子类的 `getIndicesFromRequest` 的返回」**——**于是**「都返回 `Set<String>`」。

**于是**「`Set.of(...)` 或 `HashSet`」。

**再看「Setting 表里 `Dynamic` 只出现在第二行」**——**于是**「第一个没有 `Dynamic`」。

**于是**「表里写了」。

**再看「忽略名单表三行」**——**于是**「名字、系统索引、正则各一行」。

**于是**「三行三形态」。

**于是**「表在一节里」。

**再看「`systemIndices.isSystemName` 这行」**——**于是**「系统索引自动跳过」。

**于是**「它们不用写进名单里」。
## 怎么实现的

### 为什么有状态只警告、无状态拒绝

**源码 `if (isStateless) { … throw … } else { deprecationLogger.warn(…) }`**——**于是**「两种集群两种处理」。 **于是**「`isStateless` 由 `DiscoveryNode.isStateless(clusterService.getSettings())` 得出」。 **于是**「`productOrigin` 在无状态时只降级为警告」。 **于是**「注释说将来也会拒绝」。

### 为什么 `isInternalRequest` 有三种

**`isSystemContext || isInternalOrigin || isOperator`**——**于是**「系统上下文、带动作来源、operator 特权类别都不查」。 **于是**「`actionOrigin` 要 `Strings::hasText`」。 **于是**「`_security_privilege_category` 是头名」。

### 为什么 `productOrigin` 要单独取

**`threadContext.getHeader(Task.X_ELASTIC_PRODUCT_ORIGIN_HTTP_HEADER)`**——**于是**「从线程上下文取头」。 **于是**「`Strings.hasText` 才当非 `null`」。 **于是**「有状态时它让校验直接返回」。

### 为什么 `getFirstChar` 与 `stripDateMath` 分开

**`getFirstChar` 遇 `<` 看下一位**——**于是**「`<.ml-…>` 这类日期数学名也能判点」。 **于是**「`stripDateMath` 再去掉 `<>`」。 **于是**「`assert` 结尾是 `>`」。

### 为什么校验器在 Setting 里

**`stringListSetting` 的第三参数是校验器**——**于是**「非法正则抛 `IllegalArgumentException`」。 **于是**「文案 `invalid dot validation exception pattern: [...]`」。

### 为什么用 `volatile Set<Pattern>`

**`updateIgnoredIndexPatterns` 换引用**——**于是**「动态更新后别的线程能看到」。 **于是**「`Pattern` 对象本身不可变」。

### 本页不展开的

**`MappedActionFilter`、`ActionFilterChain` 的定义**、**`SystemIndices` 的实现**、**`DeprecationCategory` 的枚举**、**各动作类**、**`module-info.java`**——**本页没读**。


**再看「`apply` 里的类型转换」**——**于是**「`(RequestType) request` 强转」。

**于是**「`@SuppressWarnings("unchecked")`」。

**于是**「由子类的 `actionName` 对上」。

**再看「`actionFilters` 是 `AtomicReference`」**——**于是**「`getMappedActionFilters()` 返回 `actionFilters.get()`」。

**于是**「一个不可变的 `List.of(...)`」。


**再看「`createComponents` 的返回」**——**于是**「`return Set.of();`」。

**于是**「不注册别的组件」。

**再看「`getProductOrigin` 的返回类型」**——**于是**「`@Nullable String`」。

**于是**「`Strings.hasText` 为假时返回 `null`」。

**再看「`IGNORED_INDEX_PATTERNS_SETTING` 的默认 `List.of(...)`」**——**于是**「有二十来条正则」。

**于是**「以 `\\.ml-`、`\\.monitoring-`、`\\.fleet-`、`\\.kibana-` 等开头」。

**再看「`actionName()` 在 `MappedActionFilter` 里是什么」**——**于是**「本页没读那个接口的定义」。

**于是**「只按子类返回的方法名」。


**再看「`validateIndices` 的第一个参数标 `@Nullable`」**——**于是**「可能传 `null`」。

**于是**「开头判 `indices == null`」。

**再看「`deprecationLogger` 在类里的声明」**——**于是**「`DeprecationLogger.getLogger(DotPrefixValidator.class)`」。

**于是**「非 `private`」。


**再看「`updateIgnoredIndexPatterns` 的参数」**——**于是**「`List<String> patterns`」。

**于是**「重新 `Pattern.compile`」。

**再看「`getFirstChar` 的返回类型」**——**于是**「返回 `char`」。

**于是**「`index.charAt(0)`」。

**于是**「`<` 时看 `substring(1).charAt(0)`」。

**再看「`stripDateMath` 的 `assert`」**——**于是**「以 `<` 开头时断言结尾是 `>`」。

**再看「`throw` 那一行」**——**于是**「`isStateless` 为真且 `productOrigin == null`」。

**于是**「才抛」。

**再看「`PatternSyntaxException` 的 catch」**——**于是**「包进 `IllegalArgumentException`」。

**于是**「原异常作 cause」。
## 一次操作里数据怎么变

**再看「五个分支的先后」**：**先判 `indices` 是否为空或内部请求，再看 `isStateless == false` 加产品头。**

**于是**「两道提前返回」。


**再看「异常之后谁处理」**：**本页不展开 `chain.proceed` 之外的调用方怎么接这个异常。**

**于是**「只说到抛」。


**请求进入 `apply`**：**`getIndicesFromRequest((RequestType) request)`** → **`isEnabled` 为真就 `validateIndices(indices)`** → **`chain.proceed(...)`**。

**校验开头**：**`indices == null` 或 `isInternalRequest()`** → **直接 `return`**。

**有状态 + 产品来源头**：**`isStateless == false && productOrigin != null`** → **`return`**（不校验）。

**逐个索引名**：**空串跳过** → **`getFirstChar(index)`** → **首字符是 `.`** → **`stripDateMath`** → **过三道忽略**。

**无状态、没被忽略**：**`productOrigin != null`** → **`logger.warn` 并继续**；**否则** → **`throw new IllegalArgumentException`**。

**有状态、没被忽略**：**`deprecationLogger.warn(DeprecationCategory.INDICES, "dot-prefix", ...)`**。


**下面按六步各走一遍。**

**先 `apply`** → 取索引名、校验、放行。

**再看开头两个 `return`** → `null` 或内部请求。

**再看有状态 + 产品来源头** → 返回。

**再看逐个索引名** → 判点、去 `<>`、三道忽略。

**再看无状态** → 抛或警告；**有状态** → 弃用警告。

**再看「`chain.proceed` 那一步」**——**于是**「校验结束继续传」。

**于是**「无论警告与否都放行（抛异常除外）」。

**于是**「过滤链不吞请求」。

**再看「逐个索引名的循环」**——**于是**「`for (String index : indices)`」。

**于是**「空名字用 `Strings.hasLength` 跳」。

**于是**「`.` 开头的才进内层」。


**再看「有状态那一例的 `deprecationLogger.warn` 参数」**——**于是**「`DeprecationCategory.INDICES`、key `dot-prefix`、文案」。

**于是**「三个参数」。

**再看「无状态那条的文案」**——**于是**「`Index [` 开头、`name beginning with a dot (.) is not allowed` 结尾」。

**于是**「中间是索引名」。

**于是**「`IllegalArgumentException`」。

**再看「`isEnabled` 为假时」**——**于是**「不调 `validateIndices`」。

**于是**「`chain.proceed` 照常」。

**于是**「相当于关掉校验」。

**再看「`validateIndices` 里那个 `isStateless` 分支」**——**于是**「真：看 `productOrigin`」。

**于是**「假：`deprecationLogger.warn`」。

**于是**「两条路」

**再看「有状态那例的最终效果」**——**于是**「记一条弃用警告」。

**于是**「是 warning、不是 exception」。

**于是**「所以请求继续走」。

**再看「`validateIndices` 里忽略判定的顺序」**——**于是**「先 `IGNORED_INDEX_NAMES`」。

**于是**「再系统索引」。

**于是**「再正则」。

**于是**「任一命中 `continue`」。

**再看「无状态那条的 `throw`」**——**于是**「`throw new IllegalArgumentException(...)`」。

**于是**「异常往外抛」。

**于是**「不会走到 `chain.proceed`」。


**再看「`apply` 里那句 `if (isEnabled)`」**——**于是**「布尔为真才校验」。

**于是**「没存 `isStateless` 之外的开关」。

**于是**「Setting 只管开与关」。

**再看「`productOrigin` 在无状态那支的用途」**——**于是**「有它只警告」。

**于是**「没它才抛」。

**于是**「`continue` 与 `throw` 两种后半」。

**再看「空名字那一例」**——**于是**「`Strings.hasLength(index)` 假就跳过」。

**于是**「也就不去判是否点开头」。
## 关键取舍

- **点前缀校验做成独立模块。** 可单独启用；代价是「多一个插件」。
- **校验器是抽象类、子类只给索引名与动作名。** 复用；代价是「四个子类各写两份小方法」。
- **有状态发弃用警告、无状态抛异常。** 渐进收紧；代价是「同一名字两种行为」。
- **无状态有产品来源头时降级为警告。** 过渡；代价是「注释说要将来也拒绝」。
- **先 `stripDateMath` 再比对。** 支持 `<...>` 日期数学；代价是「多一步字符串处理」。
- **三道忽略名单（名字、系统索引、正则）。** 白名单；代价是「要维护」。
- **忽略正则来自 `Dynamic` Setting。** 可调；代价是「要能编译」。
- **校验器在 Setting 里编译正则。** 早失败；代价是「启动/设置更新要过编译」。
- **`volatile Set<Pattern>` 换引用。** 无锁；代价是「每次换整个集合」。
- **内部请求三种来源都跳过。** 宽；代价是「operator 特权类别也免查」。


**用泛型参数 `RequestType`**——**于是**「强转但可控」。

**用 `AtomicReference` 存过滤列表**——**于是**「`createComponents` 填、`getMappedActionFilters` 取」。

**代价是**「本页没说为什么用 `AtomicReference`」。

**`getProductOrigin` 标 `@Nullable`**——**于是**「调用方要判 `null`」。

**默认忽略名单挺长**——**于是**「内置产品索引都照顾到」。

**`actionName()` 由子类各给**——**于是**「一个子类一个动作名」。

**`deprecationLogger` 字段是包内可见**——**于是**「没写 `private`」。

**`getFirstChar` 返回 `char`**——**于是**「点号与字符直接比」。

**用 `assert` 判结尾 `>`**——**于是**「只在开断言时检查」。

**异常文案写着 `is not allowed`**——**于是**「直接说」。

**catch 后换异常类型**——**于是**「调用方只 catch `IllegalArgumentException`」。
## 边界与常见误解

- **点前缀在无状态集群是抛 `IllegalArgumentException` 不是警告。** 有状态才是弃用警告。
- **无状态且有产品来源头时只记 warning、不抛。** 源码注释说将来也会拒绝。
- **内部请求（系统上下文、动作来源、operator 类别）不校验。** 三选一。
- **`<` 开头的日期数学名先去掉 `<>` 再判点。** 靠 `getFirstChar` 与 `stripDateMath`。
- **忽略正则用 `matches()` 全串匹配。** 不是 `find()`。
- **正则非法在 Setting 校验器里抛 `IllegalArgumentException`。** 文案以 `invalid dot validation exception pattern:` 开头。

- **三张表：Setting 表、忽略名单表、子类表。** 形状清楚。
- **默认 `validate_dot_prefixes` 是 `true`。** 所以默认开启。
- **只有忽略正则那个 Setting 是 `Dynamic`。** 布尔那个只有 `NodeScope`。
- **`IGNORED_INDEX_NAMES` 三个名字。** `.elastic-connectors-v1`、`.elastic-connectors-sync-jobs-v1`、`.ml-state`。
- **`chain.proceed` 在校验之后才调用。** 抛异常时不放行。
- **`IndexTemplateDotValidator` 返回 `HashSet`。** 其余三个是 `Set.of(...)`。
- **逐个名字的循环只处理非空、`.` 开头的。** 空名字跳过。
- **内部请求三来源是取或。** 一项成立即跳过。
- **无状态抛的文案以 `Index [` 开头、`name beginning with a dot (.) is not allowed` 结尾。** 中间放索引名。
- **四个子类构造器都收三样参数。** 且都传给 `super`。
- **`isEnabled` 为假就不做校验。** 但 `chain.proceed` 照常走。
- **忽略名单的名字是字符串字面量、正则编译后存 `Set<Pattern>`。** 后者不可变。
- **`isStateless` 真时看 `productOrigin`，假时发弃用警告。** 两条路。
- **`actionName()` 两个用 `TYPE.name()`、两个用 `NAME`。** 写法不同。
- **有状态那例只记弃用警告不抛。** 请求继续走。
- **Setting 表『属性』列三格：两个 `NodeScope`、一个 `Dynamic`。** 只写源码里看到的。
- **忽略判定顺序是名字、系统索引、正则。** 任一命中即 `continue`。
- **无状态抛异常时就不走 `chain.proceed` 了。** 异常往外抛。
- **布尔那个 Setting 没有 `Dynamic`。** 只有 `NodeScope`。
## 源码落点

- [`DotPrefixValidator` 的两个 Setting](/D:/opensource-repos/search/elasticsearch/modules/dot-prefix-validation/src/main/java/org/elasticsearch/validation/DotPrefixValidator.java#L56-L111)：`cluster.indices.validate_dot_prefixes`、`cluster.indices.validate_ignored_dot_patterns`、`IGNORED_INDEX_NAMES`。
- [`apply` 与 `validateIndices`](/D:/opensource-repos/search/elasticsearch/modules/dot-prefix-validation/src/main/java/org/elasticsearch/validation/DotPrefixValidator.java#L143-L213)：取索引名、`isEnabled`、`isInternalRequest`、`.` 判断、忽略三道、无状态抛、有状态 warn。
- [`getFirstChar`、`stripDateMath`、`isInternalRequest`、`getProductOrigin`](/D:/opensource-repos/search/elasticsearch/modules/dot-prefix-validation/src/main/java/org/elasticsearch/validation/DotPrefixValidator.java#L215-L249)：`<` 处理、`isSystemContext`、`ACTION_ORIGIN_TRANSIENT_NAME`、`"operator"`、`X_ELASTIC_PRODUCT_ORIGIN_HTTP_HEADER`。
- [`DotPrefixValidationPlugin`](/D:/opensource-repos/search/elasticsearch/modules/dot-prefix-validation/src/main/java/org/elasticsearch/validation/DotPrefixValidationPlugin.java#L33-L47)：`createComponents` 里四个子类、`getMappedActionFilters`、`getSettings`。
- [`IndexTemplateDotValidator`](/D:/opensource-repos/search/elasticsearch/modules/dot-prefix-validation/src/main/java/org/elasticsearch/validation/IndexTemplateDotValidator.java#L29)：`new HashSet<>(Arrays.asList(request.indices()))`、`TransportPutComposableIndexTemplateAction.TYPE.name()`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`modules/dot-prefix-validation`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `dot-prefix-validation` 模块：抽象类 `DotPrefixValidator` 实现 `MappedActionFilter`，在 `apply` 里取索引名、调 `validateIndices`、再 `chain.proceed`；以 `.` 开头的索引名要过三道忽略（`IGNORED_INDEX_NAMES`、系统索引、正则），剩下的在无状态集群抛 `IllegalArgumentException`、有状态集群发 `deprecationLogger.warn`；无状态但带产品来源头时只记 warning。两个 Setting 里 `validate_ignored_dot_patterns` 是 `Dynamic`、带正则编译校验。四个子类各管一类动作，由插件在 `createComponents` 里登记。需要记住三条边界——**无状态才是抛异常**、**内部请求三来源不校验**、**日期数学名先去 `<>` 再判点**。

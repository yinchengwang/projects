---
project: vespa
feature: query-profile-freeze-variants
title: QueryProfile：查询档案的继承、变体与冻结
page_type: feature
schema_version: 2
refs:
  - path: container-search/src/main/java/com/yahoo/search/query/profile/QueryProfile.java
    symbols: [QueryProfile, freeze, clone, get, lookup, set, accept, visitVariants, visitInherited, visitContent, combineValues, combineProfiles, getDimensions, addInherited, setDimensions, declaredContent, isDeclaredOverridable]
  - path: container-search/src/main/java/com/yahoo/search/query/profile/QueryProfileVariants.java
    symbols: [QueryProfileVariants, freeze, accept, acceptSingleValue, acceptAllValues, inherit, set, get, getVariant, FieldValues, FieldValue, matches, compareTo]
  - path: container-search/src/main/java/com/yahoo/search/query/profile/CopyOnWriteContent.java
    symbols: [CopyOnWriteContent, freeze, clone, deepClone, unmodifiableMap, isWritable, isDeepUnmodifiable]
  - path: container-search/src/main/java/com/yahoo/search/query/profile/DimensionBinding.java
    symbols: [DimensionBinding, createFrom, createFor, getValues, isNull, nullBinding]
  - path: container-search/src/main/java/com/yahoo/search/query/profile/DimensionValues.java
    symbols: [DimensionValues, matches, compareTo, createFrom, isMoreSpecificThan]
  - path: container-search/src/main/java/com/yahoo/search/query/profile/QueryProfileCompiler.java
    symbols: [QueryProfileCompiler, compile, collectVariants, wildcardExpanded]
  - path: container-search/src/main/java/com/yahoo/search/query/profile/compiled/CompiledQueryProfile.java
    symbols: [CompiledQueryProfile, get, listValues]
  - path: container-search/src/main/java/com/yahoo/search/query/profile/compiled/DimensionalMap.java
    symbols: [DimensionalMap, get, Builder]
---

# QueryProfile：查询档案的继承、变体与冻结

## 先讲个场景

应用包里放一份 `query-profiles/default.xml`，写着 `hits=10`、`sources=my_schema`；再放一份 `mobile.xml`，`inherits="default"`，把 `hits` 改成 5，并为 `device` 维度声明两个变体：`device=ios` 时 `hits=3`、`device=android` 时 `hits=4`。请求进来时只带一个参数 `device=ios`，容器就从这份档案里读出 `hits=3`——既不是 default 的 10，也不是 mobile 主值的 5，而是命中变体的 3。这份"配置文件到运行参数之间的中间格式"就是 `QueryProfile`：它不是最终给查询用的属性表（那是 `QueryProfileProperties`/`CompiledQueryProfile`），而是构造期可写、构造完冻结成只读的一棵带值、带对其他档案引用、按请求参数选变体的数据容器。之所以要冻结，是因为同一份档案会被并发的成千上万条查询共享读取——读写混用会撕裂状态。这一页拆开它的三块内容（值、变体、继承引用）、冻结如何级联到被引用的档案、变体如何按维度特异性选择、以及冻结后的档案如何被编译成快速查找结构。读懂之后你会明白，QueryProfile 是一份"写完就封存、运行期只读、按上下文变形"的配置树。

## 一句话职责

`QueryProfile` 是配置到运行结构之间的中间格式：持有一份值表、一组按维度声明的变体与一串继承档案引用，构造期可写，`freeze()` 后连内容和引用一起变为只读，运行期由编译后的 `CompiledQueryProfile` 按请求上下文查值。

## 机制是什么

### 一份档案装三块东西

类注释把 QueryProfile 定义成"带 id 与 class（类型）的数据容器"：id 形如 `name:version`，class 指向定义允许内容的 `QueryProfileType`，此外有一串继承档案的 id、一组声明式的谓词（定义本档案在什么请求参数下适用）与数据内容。数据内容分两类：命名的值（primitive、可替换字符串或子档案）与对其他档案的命名引用。字段层面，`content` 是 `CopyOnWriteContent`，`variants` 是 `QueryProfileVariants`，`inherited` 是 `List<QueryProfile>`，`value` 允许非叶节点也带一个值（支持 `a=value1`、`a.b=value2` 这种写法），`type` 是可选的字段类型约束。这四块并存，才让一份档案既能当默认值集，又能当模板。

### 中间格式，不是运行结构

类注释明确："This serves the purpose of an intermediate format between configuration and runtime structures - the runtime structure used is QueryProfileProperties." 源码里的 TODO 又补了一句："Now that we used CompiledQueryProfiles at runtime we can remove this." 也就是说，构造期我们用可写的 QueryProfile 树来表达继承与变体，部署时 `QueryProfileCompiler` 把它摊平成 `CompiledQueryProfile`——后者用 `DimensionalMap` 按上下文快速查值。QueryProfile 的价值在"好表达"，CompiledQueryProfile 的价值在"查得快"。把两者分开，是为了让继承与变体的复杂合并只在部署时算一次。

### 构造可写、冻结只读

构造器注释写得很直白：档案在 `freeze()` 之前可以自由修改但不能被访问；`freeze()` 之后变为可读但不可修改，一直保持到不再被引用。`freeze()` 是 synchronized 的：若已冻结直接返回；先 `resolvedDimensions = getDimensions()` 记下维度，再依次 `variants.freeze()`、对每个继承档案 `inheritedProfile.freeze()`、`content.freeze()`，把 `inherited` 变成 `List.copyOf`，最后 `super.freeze()`。注意它级联冻结了变体、继承档案与内容里嵌入的子档案——一处冻结，整棵可达的图都封存。

### 冻结是不可逆的状态跃迁

`FreezableSimpleComponent` 的 `freeze()` 一旦调用就没有解冻路径；所有 setter 与 `set(name, value, ...)` 开头都调 `ensureNotFrozen()`，冻结后写入直接抛异常。`declaredContent()` 也要求未冻结——因为 `content.unmodifiableMap()` 虽是只读视图，但语义上"声明期才读声明内容"。相反 `get`/`lookup` 在冻结后可正常调用。这条边界把"配置期"与"运行期"切得干净：冻结之前只写不读，冻结之后只读不写。

### 继承按深度优先、顺序有关

`addInherited` 把档案加到继承列表末尾；注释强调顺序有关——变量按继承列表顺序深度优先解析。`getDimensions()` 在变体为空时会顺着 inherited 链找第一个非空的维度列表。查找时 `accept` 按"本档案 → 变体 → 内容 → 继承档案"的顺序访问，`visitInherited` 逐个递归调用继承档案的 `accept`，`visitor.isDone()` 为真就提前停——先遇到的值优先，这正是"本地覆盖继承"的实现。

### 变体是按维度声明的虚拟档案

`QueryProfileVariants` 不真的为每个维度组合实例化一份档案，只显式存"各变体里实际设置的值"。维度是一组名字，查找时从请求上下文里按名字取值。值可设在某个多维点，也可设在只指定部分维度的超区域上；"通配符"维度用 null 表示。`FieldValue.compareTo` 按特异性排序：左边维度更具体的值排在前面，`matches` 判断一个值是否匹配给定的维度值（条件为 null 视为通配）。于是同一份档案对不同请求给出不同值——这就是变体的全部。

### 写时复制让克隆廉价

`CopyOnWriteContent` 是 HashMap 的包装：克隆时不复制底层 map，直到某次写入才复制。它有三种状态——WRITABLE（可自由改）、COPYONWRITE（被克隆引用，再写要先复制）、FROZEN（永不改）。`freeze()` 把可修改的 map 包成 unmodifiableMap 并清空 map 引用，同时递归冻结值里的 QueryProfile。`QueryProfile.clone()` 在已冻结时直接返回 this（共享只读对象），未冻结时才复制 variants、inherited 与 content。省拷贝的动机很实际：部署时要为每个继承分支复制档案，若每层都深拷贝整张表会非常贵。

<figure class="wiki-viz" data-viz="vespa-queryprofile-frozen-state" data-kind="collection-state" data-title="冻结后查询档案里的值、变体与继承引用三块并存状态"></figure>

## 数据结构长什么样

### QueryProfile 的字段表

| 字段 | 类型 | 作用 |
|---|---|---|
| `source` | `String` | 来源文件名（final） |
| `owner` | `QueryProfileRegistry` | 拥有它的注册表，可为空（仅测试） |
| `type` | `QueryProfileType` | 允许的字段集合与类型，null 表示不校验 |
| `value` | `Object` | 本节点的值，让非叶节点也能带值 |
| `variants` | `QueryProfileVariants` | 按维度声明的虚拟档案，null 表示无变体 |
| `resolvedDimensions` | `List<String>` | 冻结时记下的维度列表 |
| `inherited` | `List<QueryProfile>` | 继承的档案，冻结后为不可修改列表 |
| `content` | `CopyOnWriteContent` | 名字到值/子档案的映射 |
| `overridable` | `Map<String, Boolean>` | 字段级可覆盖设置 |

`source` 与 `owner` 在构造时定下；`type`、`value`、`variants`、`inherited`、`content`、`overridable` 都在构造期可变、冻结后封闭。`inherited()` 在未冻结时返回不可修改视图、冻结后直接返回内部列表——两条路径都保证调用方拿不到可写的继承列表，要加继承只能走 `addInherited`。

### Variants 的三张索引

`QueryProfileVariants` 内部有三张结构，服务不同访问路径：`fieldValuesByName` 是字段名到 `FieldValues` 的 map，支持单值快速查找；`inheritedProfiles` 是不同维度设置下的继承档案列表，也存在 `FieldValues` 里；`variants` 是按特异性排序的 `QueryProfileVariant` 列表，用于遍历所有值。`FieldValues` 持一个 `resolutionList: List<FieldValue>`，`FieldValue` 是 `(DimensionValues, Object)` 二元组。`FieldValue.compareTo` 委托 `DimensionValues.compareTo`——按维度从左到右比"谁设得更具体"，注意这个排序与 equals 不一致：两个维度集合相同但值不同的 FieldValue 比较结果是 0。

### DimensionBinding 与 DimensionValues

`DimensionBinding` 是不可变的"维度名列表 → 维度值"绑定，持有 `dimensions`、`values`、`context` 三样。`createFrom(Map)` 按 map 的键顺序取维度，`createFrom(List, Map)` 从上下文抽取逐维的值，`createFor(newDimensions)` 在新维度集上重建绑定——若维度列表是同一个对象直接复用（源码依赖列表身份比较做性能优化）。`nullBinding` 是全空的单例，`isNull()` 在维度为 null 或值全为 null 时为真。`DimensionValues.matches` 逐位比对，条件值为 null 视为通配；`compareTo` 按"左边维度更具体者优先"返回 -1/0/1。

### CopyOnWriteContent 的三态

| 状态 | 判据 | map | unmodifiableMap |
|---|---|---|---|
| WRITABLE | `!frozen && (map!=null \|\| unmodifiableMap==null)` | 可写的底层 map | null 或 map 的只读包装 |
| COPYONWRITE | `!frozen && map==null && unmodifiableMap!=null` | null | 指向被克隆来源的 map |
| FROZEN | `isFrozen()` | null | 只读包装或 `Map.of()` |

`clone()` 若内容全是不可变值（`isDeepUnmodifiable`），就把本对象转入 COPYONWRITE 并返回一个共享同一只读 map 的克隆；若值里含未冻结的 QueryProfile，就放弃延迟复制、直接 `deepClone`。这条分支保证"共享安全"：只有确认值不可变才敢共享。

### 编译后的运行结构

`CompiledQueryProfile` 持四张 `DimensionalMap`：`values`（路径 → 带来源的值）、`types`、`references`、`unoverridables`。`DimensionalMap` 是不可变的 `Map<CompoundName, DimensionalValue<VALUE>>`，`get(key, context)` 先按路径取到该键的所有维度变体，再按上下文选值。`QueryProfileCompiler.compile` 遍历所有变体路径，调 `visitValues` 把每个值连同来源写进这四张 map，最后 build 成不可修改结构。运行期查值不再走访问者递归，而是两跳 map 查找。

<figure class="wiki-viz" data-viz="vespa-queryprofile-freeze-machine" data-kind="step-machine" data-title="从构造可改到 freeze 之后只读的推进过程：级联冻结变体、继承与内容"></figure>

## 怎么实现的

### 第一步：构造期建立可写档案

`QueryProfile(ComponentId id, String sourceName, QueryProfileRegistry owner)` 调父类 `FreezableSimpleComponent(id)`，存下 source 与 owner；若 id 非匿名就 `validateName(id.getName())`——名字必须匹配 `[$a-zA-Z_/][-$a-zA-Z0-9_/()]*`。此时档案处于 WRITABLE 状态，可以调 `set`、`setType`、`addInherited`、`setDimensions`、`setValue` 等。所有写操作都要求未冻结，构造期的自由修改是这份中间格式存在的意义。

### 第二步：set 把点名拆成路径递归

`set(String name, Object value, ...)` 把名字包成 `CompoundName`，按 `DimensionBinding.createFrom(getDimensions(), context)` 解析维度绑定，最后进 `set(CompoundName, Object, DimensionBinding, QueryProfileRegistry)`。后者调 `setNode`：若名字是复合名（含点），先 `getQueryProfileExact(name.first(), true, binding)` 取到或创建第一段对应的子档案，再递归 `parent.setNode(name.rest(), ...)`；否则 `setLocalNode`。这段递归让 `a.b=value` 自动建出 `a` 子档案——"任何缺失的结构都会被创建"，注释写得很清楚。

### 第三步：setLocalNode 做类型转换与写入

`setLocalNode(localName, value, parentType, binding, registry)` 做三件事：`convertToSubstitutionString` 把含 `$` 占位符的字符串转成 `SubstituteString`；`checkAndConvertAssignment` 按类型校验转换（类型 strict 且字段未声明就抛 `IllegalInputException`，引用类型在无 registry 时也抛）；`localPut` 真正写入。`localPut` 在维度绑定为空时把值与已有值经 `combineValues` 合并后 put 进 content；绑定非空时创建或取 `QueryProfileVariants`，按维度值写进变体。

### 第四步：combineValues 处理值与子档案的混合

`combineValues(newValue, existingValue)` 分两种情形。新值是 QueryProfile 而旧值不是：若新值不可修改就包成 `BackedOverridableQueryProfile`，把旧值设成新档案的 `value`，返回新档案——这让"给一个档案节点补一个标量值"变得可能。两者都是档案：`combineProfiles` 确保旧档案可修改（必要时包一层），让旧档案继承新档案，再把旧内容里新档案不允许覆盖的键删掉。新值是标量而旧值是档案：若旧档案可修改就 `setValue`，否则包一层再设。这段逻辑支撑"多次 set 同一路径"的累积语义。

### 第五步：变体的声明与特异性

`setDimensions(String[])` 会创建 `QueryProfileVariants` 并抹掉已有变体；`addInherited(profile, dimensionValues)` 若绑定为空就加进普通继承列表，否则 `variants.inherit(profile, dimensionBinding.getValues())` 在对应变体里加继承。`set` 带维度时写进 `variants.set(fieldName, dimensionValues, value)`，后者同时更新 `getVariant(...).set(...)`（声明形态）与 `fieldValuesByName`（查询优化结构）。`FieldValue.compareTo` 按维度特异性排序，`matches` 逐位比对——更具体的变体排在前面，先被访问者取到。

### 第六步：查找通过访问者按优先级遍历

`get(name, context, substitution)` 构造 `DimensionBinding` 后调 `lookup`，后者造一个 `SingleValueQueryProfileVisitor` 并 `accept`。`accept` 的顺序是：`onQueryProfile` → `visitVariants` → `visitContent` → `visitInherited`，每步后检查 `visitor.isDone()`。`visitVariants` 调 `variants.accept`，后者按"单值特化"或"遍历全部"两条路径；`acceptSingleValue` 用一个双指针在字段值和继承档案之间按特异性取最具体的匹配。先命中者胜，这就是"本地值 > 变体 > 继承值"的优先级来源。

### 第七步：SubstituteString 在读取时展开

`get(CompoundName, binding, substitution)` 取出节点后检查：若是 String 直接返回（快路径）；若是 `SubstituteString`，调 `substitute(binding.getContext(), substitution)` 用上下文与属性表展开。注意替换发生在读取时而不是写入时——同一份档案在不同查询里可以展开出不同值，这正是"可替换字符串"的意义。`listValues` 也走同样的替换，但用 `entry.getValue().getClass() == String.class` 做快路径跳过。

### 第八步：freeze 级联封存整棵可达图

`freeze()` 先 `resolvedDimensions = getDimensions()` 把当前维度定格；若有 variants 就 `variants.freeze()`；对每个 inherited 档案递归 `freeze()`；`content.freeze()`；把 inherited 转成 `List.copyOf`；最后 `super.freeze()`。`QueryProfileVariants.freeze()` 逐个冻结 `FieldValues`，`Map.copyOf(fieldValuesByName)`，冻结 `inheritedProfiles`，`Collections.sort(variants)` 后逐个冻结并 `List.copyOf`。`CopyOnWriteContent.freeze()` 把 map 包成 unmodifiableMap、清空 map 引用，并递归冻结值里的 QueryProfile。三处冻结合起来，保证冻结后任何路径都改不动。

### 第九步：clone 的浅拷贝与深拷贝分支

`QueryProfile.clone()` 在已冻结时返回 this——只读对象共享是安全的。未冻结时 `super.clone()` 后分别处理：variants 克隆、inherited 新建 `ArrayList`、content 调 `clone()`。`CopyOnWriteContent.clone()` 若内容空直接返回新实例；若 `isDeepUnmodifiable` 为真就把本对象转 COPYONWRITE 并返回一个共享只读 map 的克隆；否则 `deepClone` 逐项 `cloneIfNecessary`。`cloneIfNecessary` 只对 QueryProfile 做克隆，其他类型视为不可变。这条分支让"构造期大量派生档案"保持低成本。

### 第十步：编译把树摊平成快速查找结构

`QueryProfileCompiler.compile(registry)` 遍历输入注册表所有档案，逐个 `compile(inputProfile, output)` 并注册。`compile` 建四张 `DimensionalMap.Builder`，先 `collectVariants` 收集该档案所有有值的维度组合（含 null 组合兜底），再对每个变体路径调 `visitValues` 取值，把值、类型、引用标记、不可覆盖标记分别 put 进对应 builder。最后 `new CompiledQueryProfile(...)` 用 build 结果构造。编译把"继承 + 变体 + 替换"的递归访问一次性展开成静态表，运行期只做 map 查找。

### 第十一步：通配符展开处理欠指定变体

`collectVariants` 递归收集本档案内容、本档案变体、BackedOverridable 的 backing 与每个继承档案的变体，并对父子不同维度做 `combined`。最后 `wildcardExpanded` 把欠指定的变体显式展开：例如 `[-,b=b1]`、`[a=a1,-]`、`[a=a2,-]` 展开为 `[a=a1,b=b1]`、`[a=a2,b=b1]`。注释解释原因：左侧指定的值优先，若不展开，查 `[a=a1,b=b1]` 会落到 `[a=a1,-]` 的默认集合，而本该优先的 `[-,b=b1]` 变体值就被埋没了。这一步是变体优先级正确性的关键。

### 第十二步：运行期按上下文查编译结果

`CompiledQueryProfile.get(name, context, substitution)` 把名字包成 `CompoundName` 后从 `entries`（`DimensionalMap<ValueWithSource>`）里 `get(name, context)`；`DimensionalMap.get` 先按路径取到 `DimensionalValue`，后者按上下文选最匹配的值。`listValues` 同样按前缀遍历 `entries`，必要时做替换。`QueryProfileProperties` 是运行期属性的门面，把编译档案的值铺进查询的属性链——这就是类注释说的"runtime structure"。

### 第十三步：类型校验在写入期完成

`checkAndConvertAssignment` 在 `setLocalNode` 里执行：类型为空直接放行；字段未声明且类型 strict 就抛；引用类型但 registry 为空就抛"Query profile references is not supported"；否则 `fieldDescription.getType().convertFrom(value, registry)`，转换失败抛非法输入。`QueryProfileType.isStrict` 决定"写错字段名是被拒还是被忽略"。类型校验放在写入期而不是读取期，让运行时查值零校验成本。

### 它不解决什么

它不做请求期修改——冻结后任何 setter 都抛异常，要改只能构造新档案再冻结。它不做查询语义——只为查询提供默认参数，真正的查询解析与排序在别处。它不做持久化格式——XML 由 config-model 解析成档案，编译结果通过配置文件下发。它也不保证跨档案的类型一致——每个档案有自己的 type，继承时按各自类型解释。

### 上下游是谁

- **上游**：应用包的 query-profiles XML 与 .type 定义，由 config-model 的 `QueryProfiles`/`QueryProfileVariants` 构建器解析成可写档案树。
- **构造**：`set`/`addInherited`/`setDimensions` 建值、继承与变体，`combineValues` 处理多次写入。
- **封存**：`freeze()` 级联冻结 variants、inherited、content，转入只读。
- **编译**：`QueryProfileCompiler.compile` 收集变体、展开通配符、摊平到 `CompiledQueryProfile` 的四张 `DimensionalMap`。
- **运行**：`CompiledQueryProfile.get/listValues` 按请求上下文查值，经 `QueryProfileProperties` 铺进查询属性链。

<figure class="wiki-viz" data-viz="vespa-queryprofile-variant-matrix" data-kind="matrix-grid" data-title="请求参数与变体维度的选择矩阵：按声明谓词选最具体变体，再叠加继承链"></figure>

## 一次操作里数据怎么变

看 `mobile.xml`（继承 default、`hits=5`、device 维度下 ios=3/android=4）从解析到一次 `device=ios` 请求查值，数据怎么走全程。

1. **构造 default**：解析器造 `QueryProfile(id=default)`，`set("hits", 10, null)` 把 10 放进 default 的 content；`set("sources", "my_schema", null)` 同理。
2. **构造 mobile**：`QueryProfile(id=mobile)`，`addInherited(default)` 把 default 加进 inherited；`set("hits", 5, null)` 把 5 放进 mobile 的 content；`setDimensions(["device"])` 建 `QueryProfileVariants`。
3. **声明变体**：`set("hits", 3, context={device:ios}, registry)` 因维度绑定非空写进 variants——`getVariant([ios]).set("hits", 3)` 同时更新 `fieldValuesByName["hits"]`；`set("hits", 4, {device:android}, ...)` 同理。
4. **冻结 mobile**：`freeze()` 记下 dimensions=["device"]，冻结 variants（排序并 copyOf 三张索引）、递归冻结 inherited 里的 default、冻结 content，inherited 转 `List.copyOf`，最后 super.freeze()。此后 mobile 只读。
5. **编译**：`QueryProfileCompiler.compile(mobile, registry)` 的 `collectVariants` 收集到 null、[device=ios]、[device=android] 三个组合，`wildcardExpanded` 确认无欠指定组合；对每个组合 `visitValues` 把 hits 的值连同来源写进 values map。
6. **运行期查值**：请求带 `device=ios`，`CompiledQueryProfile.get("hits", {device:ios})` → `DimensionalMap.get` 按路径 "hits" 找到 DimensionalValue，按上下文选中 `ValueWithSource(value=3, binding=[device=ios])`，返回 3。
7. **另一请求**：请求带 `device=android`，同样路径选中 value=4。请求不带 device 时命中 null 组合，取主值 5；若 mobile 自己没设 hits，就沿继承链取 default 的 10。

整段旅程里 "hits" 这个键有四个可能的值：变体 ios=3、变体 android=4、主值 5、继承值 10。选择顺序由"变体 → 主内容 → 继承"的访问次序与维度特异性共同决定。混淆这四个数字，是调 query profile 时最常见的误判。注意编译发生在部署期：上面第 5 步把继承与变体展开成静态表之后，运行期第 6、7 步只做两次 map 查找，不再递归走访问者树——这正是"中间格式便于表达、编译结果便于查询"的分工落地。若请求还带 `model=ESTIMATE` 这类查询期参数，这些参数走的是查询属性链，优先级高于档案提供的默认值；档案只在属性链里"没有该键"时兜底，不会覆盖调用方显式写的值。

### 为什么改档案要重建而不是就地改

档案冻结后 `set` 开头的 `ensureNotFrozen()` 会抛 `IllegalStateException`。假设线上要临时把 ios 的 hits 从 3 调到 2，不能拿到正在服务的档案就地写——那会让并发查询读到半改状态。正确做法是解析一份新档案、设好值、冻结、编译，然后整体替换注册表中的 `CompiledQueryProfile`。这与 f50 里 Context "不可变或可 freeze、要改就 shallowCopy" 是同一种并发安全思路：共享只读、变更走替换。

### 可替换字符串的一次展开

若 default 里写 `sources="$mySource"`，构造期 `convertToSubstitutionString` 把它存成 `SubstituteString`。冻结后编译，`listValues` 与 `get` 在读取时调 `substitute(context, substitution)` 用查询属性表里的 `mySource` 展开。同一份档案对不同请求展开出不同 sources——替换推迟到读取期，让"模板"而非"死值"成为可能。快路径是纯 String 直接返回，不走替换。

## 关键取舍

**中间格式 vs 运行结构。** QueryProfile 便于表达继承与变体，但遍历访问者成本高；`CompiledQueryProfile` 用不可变 map 换取查值速度。代价是部署时多一次编译，且改档案要走"重建—替换"。

**构造可写 vs 冻结只读。** 构造期自由修改让配置表达灵活，冻结后只读让并发共享安全。代价是没有原地更新，任何改动都要新建并替换整棵档案。

**深拷贝 vs 写时复制。** `CopyOnWriteContent` 克隆时不复制、写入时才复制，让大量派生档案保持低成本；代价是状态机复杂（WRITABLE/COPYONWRITE/FROZEN），要小心 `isDeepUnmodifiable` 的分支判断。

**虚拟变体 vs 实例化。** `QueryProfileVariants` 只存实际设置的值，不为每个维度组合造对象；代价是查找时要按特异性匹配，还要在编译期做 wildcardExpanded 保证欠指定组合不丢优先级。

**写入期校验 vs 读取期校验。** 类型在 `checkAndConvertAssignment` 写入时校验，运行期查值零成本；代价是构造期要拿到 registry 才能解析引用类型，缺 registry 会直接抛异常。

## 边界与常见误解

- **以为冻结后还能改档案，其实所有 setter 都先 `ensureNotFrozen()`**：`set`/`setType`/`addInherited`/`setDimensions` 冻结后抛 `IllegalStateException`，要改只能新建替换。
- **以为 `clone()` 总是深拷贝，其实冻结时直接返回 this、内容全不可变时共享只读 map**：只有含未冻结子档案才 `deepClone`。
- **以为继承值会覆盖本地值，其实访问者先 `visitContent` 再 `visitInherited`，本地优先**：`isDone()` 一旦为真就停止，继承值不会被读到。
- **以为变体是提前实例化好的档案，其实 `QueryProfileVariants` 只存显式设置的值**：未设置的组合靠 `matches` 与特异性在查找时推导。
- **以为维度顺序无关，其实 `compareTo` 按从左到右的特异性排序、左边更具体**：`[a=a1,-]` 比 `[-,b=b1]` 更具体，这与 wildcardExpanded 的存在直接相关。
- **以为 `hits=3` 是唯一答案，其实同一档案对 ios/android/无维度请求分别给 3/4/5（继承时可能是 10）**：四个数字对应四条访问路径。
- **以为 `value` 字段只属于叶节点，其实注释明确允许非叶节点带值**：支撑 `a=value1`、`a.b=value2` 这种混合写法。
- **以为替换字符串在写入时展开，其实 `SubstituteString.substitute` 在 `get`/`listValues` 读取时才调**：所以同一档案能给不同请求展开出不同值。
- **以为 strict 类型与宽松类型行为一样，其实 strict 且字段未声明直接抛 `IllegalInputException`**：宽松类型只跳过未声明字段。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `container-search/src/main/java/com/yahoo/search/query/profile/QueryProfile.java` | `freeze` / `set` / `accept` / `combineValues` | 三块内容、级联冻结、访问优先级与值合并 |
| `container-search/src/main/java/com/yahoo/search/query/profile/QueryProfileVariants.java` | `acceptSingleValue` / `FieldValue.compareTo` | 变体按特异性选择与虚拟档案 |
| `container-search/src/main/java/com/yahoo/search/query/profile/CopyOnWriteContent.java` | `clone` / `freeze` | 写时复制与三态封存 |
| `container-search/src/main/java/com/yahoo/search/query/profile/DimensionBinding.java` | `createFor` / `isNull` | 维度绑定与跨档案维度切换 |
| `container-search/src/main/java/com/yahoo/search/query/profile/QueryProfileCompiler.java` | `compile` / `wildcardExpanded` | 摊平编译与欠指定组合展开 |
| `container-search/src/main/java/com/yahoo/search/query/profile/compiled/CompiledQueryProfile.java` | `get` | 运行期按上下文快速查值 |

## 参考

- [Vespa 文档：Query profiles](https://docs.vespa.ai/en/query-profiles.html)：档案文件、继承与变体的声明方式。
- [Vespa 文档：Query profile reference](https://docs.vespa.ai/en/reference/query-profile-reference.html)：可配置字段、类型与覆盖规则。
- [Vespa 源码：QueryProfile.java](https://github.com/vespa-engine/vespa/blob/master/container-search/src/main/java/com/yahoo/search/query/profile/QueryProfile.java)：freeze、accept 与 combineValues 的实现。

## 与主核 / AI 的关系

QueryProfile 把"可继承、可变体、冻结后共享"的配置树做成了完整范式，五条启示如下。

1. **配置与运行结构分离。** 可写树表达意图，编译后的不可变结构承担高频查找。给 agent 设计配置系统时，把"好编辑"与"查得快"分成两层，编辑层在部署时摊平到运行层。
2. **共享对象默认冻结。** `freeze()` 级联封存整棵图，`clone()` 冻结后直接共享。给 agent 设计并发共享状态时，默认只读、要改就重建替换，别就地改。
3. **优先级要有确定的遍历顺序。** 变体 → 主内容 → 继承，配合 `isDone()` 早停与特异性排序。给 agent 设计多层配置覆盖时，把顺序显式化并配 wildcard 展开测试，否则欠指定组合会悄悄埋没高优先级值。
4. **昂贵操作前移。** 类型校验在写入期、变体展开在编译期，运行期只剩两跳 map 查找。给 agent 设计热路径时，把校验与展开挪到冷路径，让每次调用成本可预测。
5. **延迟复制要证明安全。** `CopyOnWriteContent` 只在确认值全不可变时才共享 map，否则深拷贝。给 agent 做写时复制优化时，先证明共享对象的不可变性，再省拷贝——否则省下的是时间，赔上的是正确性。

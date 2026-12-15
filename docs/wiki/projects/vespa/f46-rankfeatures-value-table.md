---
project: vespa
feature: rankfeatures-value-table
title: RankFeatures：排序特征的值表与编码
page_type: feature
schema_version: 2
refs:
  - path: container-search/src/main/java/com/yahoo/search/query/ranking/RankFeatures.java
    symbols: [RankFeatures, features, compoundNameCache, put, verifyType, getObject, getDouble, getTensor, getString, asMap, isEmpty, prepare, encode, clone, cloneFor, isFeatureName]
  - path: container-search/src/main/java/com/yahoo/search/query/Ranking.java
    symbols: [Ranking, rankFeatures, rankProperties, getFeatures, getProperties, prepare, clone]
  - path: container-search/src/main/java/com/yahoo/search/query/ranking/RankProperties.java
    symbols: [RankProperties, properties, put, get, getAsTensor, remove, isEmpty]
  - path: container-search/src/main/java/com/yahoo/fs4/MapEncoder.java
    symbols: [MapEncoder, encodeMap, encodeSingleValue, getUtf8]
  - path: container-search/src/main/java/com/yahoo/search/query/properties/RankProfileInputProperties.java
    symbols: [RankProfileInputProperties, requireSettable, typeOf, verifyType, throwIllegalInput]
  - path: container-search/src/main/java/com/yahoo/search/query/properties/QueryPropertyAliases.java
    symbols: [QueryPropertyAliases, unalias]
  - path: container-search/src/main/java/com/yahoo/search/query/Properties.java
    symbols: [Properties, requireSettable, setParentQuery]
  - path: container-disc/src/main/java/com/yahoo/processing/request/CompoundName.java
    symbols: [CompoundName]
---

# RankFeatures：排序特征的值表与编码

## 先讲个场景

你在容器侧写一个 Searcher，想把一个用户向量塞进请求，让排序表达式里的 `query(userEmbedding)` 能读到它。你拿到 `query.getRanking().getFeatures()`，调 `put("query(userEmbedding)", tensor)`，然后期待核内按这个名字取值。问题来了：这个值放在哪里、以什么类型、用什么名字下发？倘若你手里的向量恰好只有一个格子（比如一个标量被包成 `tensor<float>()`），它会不会原样当成张量传下去？倘若你写错了特征名——少写一个括号、大小写不对——取值时是悄悄返回空，还是当场报错？这一页讲的就是排序特征在容器侧的那张表：名字到值的映射怎么维护，三种值类型怎么落进去，`query(...)` 与 `$` 前缀的键怎么在下发前被搬到属性表里，最后整张表怎么按 `feature` 前缀编成二进制。读懂之后你会明白，为什么特征名写错在取值阶段才暴露，为什么单格张量会悄悄变成数值，以及为什么改一张表要 clone 而不是原地改。

## 一句话职责

`RankFeatures` 是查询排序特征的容器：它用 `LinkedHashMap<String,Object>` 按名字存 `Double`、`Tensor` 或 `String`，`put` 时按类型与张量秩决定落法，`prepare` 把 `query(...)` 与 `$` 前缀的键搬进 `RankProperties`，`encode` 经 `MapEncoder` 以 `feature` 为表名下发给后端。

## 机制是什么

### 一张以名字为键的 LinkedHashMap

`RankFeatures implements Cloneable`，字段只有两个：`private final Ranking parent` 与 `private final Map<String,Object> features`。构造器 `RankFeatures(Ranking parent)` 直接 `new LinkedHashMap<>()`——是有序 Map，遍历顺序就是插入顺序。这个选择不是装饰：`encode` 把 Map 编成二进制表时按 entrySet 顺序写出，稳定的插入顺序让同一请求的可观测形态可预期，调试与对比时不会因 HashMap 的哈希顺序不同而抖动。整张表对外通过 `asMap()` 暴露，注释明确写着"this map may be modified to change the rank features"——它是一个可被 Searcher 直接改的活对象，不是不可变快照。

### 第三种值类型：字符串只用于相等比较

`put` 有三个重载，对应三种落法。`put(String name, double value)` 直接写 `Double`。`put(String name, Tensor value)` 先 `verifyType`，再看 `value.type().rank()`：秩为 0（单格、标量张量）就写 `value.asDouble()`，否则写张量本身。`put(String name, String value)` 的注释很关键：字符串值在排序里以该字符串的哈希值可用，只能用于和其他字符串做相等比较，不能干别的。也就是说这张表不是"随便什么都能塞"的袋子，三种类型各有明确语义：`Double` 是数值特征，`Tensor` 是向量特征，`String` 是离散标签（比较相等）。

### 取值器按类型分家，错型当场抛异常

`getObject` 原样返回 `features.get(name)`，不存在返回 null。`getDouble` 只在值是 `Double` 时返回 `OptionalDouble.of`，遇到 `Tensor` 或 `String` 抛 `IllegalArgumentException`，文案带特征名与实际类型（张量还会 `toAbbreviatedString()`）。`getTensor` 反过来：值是 `Tensor` 原样返回，是 `Double` 则 `Tensor.from((Double)feature)` 升成张量，是 `String` 抛异常；它的报错文案里还提示"特征名没在所选 rank profile 的 schema 里定义"这一常见成因，并给出文档链接。`getString` 只接受 `String`。四个取值器共享同一条"缺值返回空、错型抛异常"的契约——错拼的特征名通常在这里以"值是字符串/类型不符"的形式暴露，而不是静默返回默认值。

### prepare 是"换表"，不是"删特征"

`prepare(RankProperties rankProperties)` 的注释解释了动机：查询特征被当作 rank property 下发，由后端的 query feature executor 拾取；对用户要隐藏这层实现。它遍历 `features.keySet()`，把两类键挑出来：`query(` 开头且 `)` 结尾的，去掉首尾变成里面的名字；`$` 开头的，去掉 `$`。 两个列表都先收集完再统一应用：逐项 `rankProperties.put(name, features.remove(key))`。这样避免在遍历 Map 时改结构抛 `ConcurrentModificationException`。余下不带这两类前缀的键留在 `features` 表里，走 `encode` 下发。所以 `query(...)` 不是"特殊特征类型"，只是命名约定——它的值可以是 `Double` 也可以是 `Tensor`。

### encode 按 feature 表名下发

`encode(ByteBuffer buffer)` 一行：`return MapEncoder.encodeMap("feature", features, buffer)`。`MapEncoder.encodeMap` 写出表名的 UTF-8 长度与字节、条目数，再逐条写 key 的长度与字节、value 的长度与字节。value 的编码由 `getUtf8` 统一：张量走 `TypedBinaryFormat.encode((Tensor)value)`（带类型头的二进制），其他值走 `Utf8.toBytes(value.toString())`。所以一个 `Double` 与一个 `String` 在线上都是 UTF-8 文本，区别只在后端按 rank profile 声明的类型解释它——这正是 `RankProfileInputProperties` 要提前做类型校验的原因。

### 校验发生在写路径上，不在下发时

`verifyType` 调 `parent.getParent().properties().requireSettable(...)`，键用 `new CompoundName(List.of("ranking","features",key))` 构造，并放进静态 `compoundNameCache`（`CopyOnWriteHashMap`）复用。`CompoundName` 是把 `a.b.c` 的分段名表示成不可变列表的类，缓存避免每次 put 都重新拆名。真正拒错值的是属性链里的 `RankProfileInputProperties.requireSettable`：若 `RankFeatures.isFeatureName(name.toString())` 成立（`ranking.features.` / `rankfeature.` / `featureoverride.` / `input.` 四种前缀之一），它按 `name.last()` 与当前 profile 查期望输入类型；非字符串声明时 `verifyType` 检查张量 `isAssignableTo`，或拒绝"期望张量却给了标量"。这一步把维度错配拦在查询组装期，而不是等后端排序程序拿到错维张量。

### isFeatureName 与别名归一

`isFeatureName` 认四种前缀：`ranking.features.`、`rankfeature.`、`featureoverride.`、`input.`。用户写 `rankfeature(query(x))` 会被 `QueryPropertyAliases.unalias` 把前缀换成 `ranking.features`（`input` 同理），`rankproperty` 换成 `ranking.properties`。所以同一个特征可以经由 HTTP 参数、query profile、Searcher 直接 put 三条路径进来，最后都归一到 `ranking.features.<name>` 这个规范名上；`verifyType` 的缓存键也就是这个名字。

<figure class="wiki-viz" data-viz="vespa-rankfeatures-name-value-state" data-kind="collection-state" data-title="排序特征表里名字到值的映射状态：LinkedHashMap 按名字存 Double、Tensor 或 String"></figure>

## 数据结构长什么样

### 表本身的字段

| 字段 | 类型 | 语义 | 备注 |
|---|---|---|---|
| `parent` | `Ranking` | 反向指回所属排序配置 | 用于取 properties 做类型校验 |
| `features` | `Map<String,Object>` | 名字到值的有序表 | 实际是 `LinkedHashMap` |
| `compoundNameCache` | `static Map<String,CompoundName>` | 前缀名到 CompoundName 的缓存 | `CopyOnWriteHashMap`，静态共享 |

`RankProperties` 是另一张表：`Map<String,List<Object>> properties`，同一个键可以挂多个值（multimap）。`get` 把值列表逐个 `toString()` 成只读 `List<String>`；`getAsTensor` 专供从 RankFeatures 搬来的张量/数值，要求该键恰好一个值，否则抛"unexpected multiple values"。两张表的职责分工很清楚：`features` 是"还没prepare的特征"，`properties` 是"已经归一、要发给后端的属性"。

### 三种取值的落法对照

`put` 的三个重载是这张表的入口，理解它们要先看清"写进去的类型"与"表里实际存的形态"并非总是一回事。

| put 的值 | 条件 | 落进表的形态 | 取值器 |
|---|---|---|---|
| `double` | 总是 | `Double` | `getDouble` / `getTensor`（升成张量） |
| `Tensor` | `type().rank()==0` | `value.asDouble()` → `Double` | `getDouble` |
| `Tensor` | `type().rank()>0` | 原样 `Tensor` | `getTensor` |
| `String` | 总是 | `String` | `getString` |

`Double` 与 `Tensor` 两种形态互不排斥地被同一张 Map 持有，Map 的值类型是 `Object`，所以四个取值器必须自己做 `instanceof` 判别。这也是为什么 `getDouble` 遇到非 `Double` 要抛异常而不是静默转换——它无法替调用方决定该把 `Tensor` 降值还是把 `String` 当数值。

单格张量自动降成数值，是这张表最容易踩的一条：你 put 进去的是 `tensor<float>()`，getObject 拿到的却是 `Double`。后续 `getTensor` 能把它升回来，但 `getDouble` 也成立——两种取法都通，只是形态不同。

### 表里有哪些键可以存在

`LinkedHashMap` 对键没有额外约束，任何字符串都能 put 进去。但 `prepare` 按前缀把键分成两类：`query(`…`)` 与 `$` 开头的是"查询特征"，会被搬进 `RankProperties`；其余键留在表里走 `encode`。`isFeatureName` 又从属性名这一侧认四种前缀（`ranking.features.` / `rankfeature.` / `featureoverride.` / `input.`），用于决定写入时是否做类型守卫。也就是说，同一个名字在不同阶段有不同的身份：写入时是"特征名"，prepare 后可能变成"属性名"，下发时又回到"feature 表的键"。

### prepare 前后的键迁移

| 键形态 | prepare 前 | prepare 后 |
|---|---|---|
| `query(userEmbedding)` | 留在 features | 名字变 `userEmbedding` 进 properties |
| `$myFeature` | 留在 features | 名字变 `myFeature` 进 properties |
| `myPlainFeature` | 留在 features | 仍在 features，走 encode |

迁移不是删除：`features.remove(key)` 与 `rankProperties.put(newName, value)` 成对出现，值原地搬家。若某特征名从不同路径写进来两次，后者覆盖前者（`Map.put` 的常规语义），但 `rankProperties` 是 multimap，同名可以挂多个值。

<figure class="wiki-viz" data-viz="vespa-rankfeatures-tensor-rank-layout" data-kind="struct-layout" data-title="单格张量与多格张量在表里的存储差异布局：秩为零经 asDouble 收成数值，秩大于零原样留"></figure>

### 二进制表形态

`encodeMap("feature", ...)` 的字节布局是：表名长度（int）→ 表名 UTF-8 字节 → 条目数（int）→ 每条的 key 长度、key 字节、value 长度、value 字节。张量值以 `TypedBinaryFormat` 编码，自带类型信息；数值与字符串以 UTF-8 文本编码。这张表随查询包一起下发，后端按 rank profile 声明的类型把文本值解释回数值或张量。

### 这张表不持有排序分

值得澄清的是，features 表里放的是"表达式要读的输入"，不是"表达式算出来的输出"。每篇候选算出的排序分在后端由 rank program 产出、进 hitcollector 的堆，不会回流到这张表。容器侧这张表在查询下发那一刻就冻结了——Searcher 如果在分发之后改它，已经发出去的查询包不受影响。

## 怎么实现的

### 第一步：从 Ranking 拿到这张表

`Ranking` 持有 `private RankProperties rankProperties = new RankProperties()` 与 `private RankFeatures rankFeatures`（构造时才 new）。`getFeatures()` 返回 RankFeatures，`getProperties()` 返回 RankProperties。Searcher 通常的入口是 `query.getRanking().getFeatures().put(name, value)`——注意这是 `Ranking` 字段而不是 `Query` 字段，排序特征归属于排序配置这一层，与查询树、分页、超时是并列的不同切面。`Ranking.clone()` 里若有这两个字段，会 `rankProperties.clone()` 与 `rankFeatures.cloneFor(clone)`——`cloneFor` 用新 parent 建一个 `new LinkedHashMap<>(features)` 的表，让克隆拥有独立的表，不会与原件共享可变状态。

### 第二步：put 时的类型守卫

`put(String,Tensor)` 第一件事是 `verifyType(name, value)`。它取 `parent.getParent().properties()`（即 Query 的属性链），用 `compoundNameCache.computeIfAbsent(name, key -> new CompoundName(List.of("ranking","features",key)))` 拿到或构造规范名，再调 `requireSettable(name, value, Map.of())`。属性链头部的 `RankProfileInputProperties` 会拦截：若 `isFeatureName` 为真，按 `typeOf(name)` 查 `session.rankProfileInput(name.last(), query.getRanking().getProfile())` 拿到期望的 `InputType`；若声明不是字符串型，就 `verifyType` 检查张量类型是否 `isAssignableTo` 期望类型，或拒绝"期望张量却给标量"。维度不符在这里抛 `IllegalAssignmentException`，文案里带 profile 名。

### 第三步：单格张量降值

类型守卫过后才看秩。`value.type().rank() == 0` 的张量只有一个格子，`value.asDouble()` 把它收成一个 `Double` 写进表。这不是优化，而是形态归一：标量张量与数值在排序表达式里语义一致，用一种形态存可以让 `getDouble` 不必处理两种类型。秩大于 0 的张量（向量、矩阵）原样存 `Tensor`，由 `getTensor` 取出。一个直接后果是：同一段 `put("x", tensor)` 代码，传进来的张量形状不同，表里落的形态就不同——这是选题里"同一个 put 两种落法"的源码根据。

### 第四步：字符串值的哈希语义

`put(String,String)` 不调 `verifyType`——因为它只用于相等比较，不需要张量维度。注释说明字符串值在排序中以哈希值可用，可与其他字符串做相等比较，但不保证其他用途。这条约束让字符串特征只能做分类判断（比如"这个文档属于实验组吗"），不能拿来做数值运算——排序表达式若写 `myStringFeature * 2`，拿到的其实是哈希值，结果没有业务意义。表里三种值类型各有边界，越界就是语义错误而不是编译错误。

### 第五步：取值时的类型契约

`getDouble` 见到 `Tensor` 抛异常时，会把张量 `toAbbreviatedString()` 进文案；`getTensor` 见到 `String` 抛异常时，会提示"name 未在当前 profile 的 schema 中定义"并附文档链接——因为字符串值最常见的来源就是 schema 里没声明该输入，请求参数被当成字符串传了进来。`getString` 见到 `Double` 或 `Tensor` 同样抛异常。这三个拒绝分支是诊断特征名拼错的主要线索：错误不会在 put 时立刻爆（put 只校验类型声明），而是在取值器按既定类型读取时拒错型。

### 第六步：asMap 暴露可变视图

`asMap()` 直接返回内部 `features`，没有包 `Collections.unmodifiableMap`。注释写明"这张 Map 可被修改以改变查询的排序特征"。这给 Searcher 两种改法：走 `put` 重载（带类型守卫与降值），或直接 `asMap().put(name, value)`（绕过守卫）。前者安全、后者灵活——但后者绕过了 `verifyType`，错维张量不会被当场拦住。理解这一点才能解释为什么某些维度错误只在后端排序程序里暴露：它被写进了表，却没经过写路径的校验。`isEmpty()` 则直接转给 `features.isEmpty()`，供 `prepare` 与 `encode` 快速跳过空表。

### 第七步：prepare 搬走前缀键

`Ranking.prepare()` 按顺序调 `rankFeatures.prepare(rankProperties)`、`matchPhase.prepare`、`secondPhase.prepare`、`matching.prepare`、`softTimeout.prepare`，再处理 rankScoreDropLimit 与 elementGap。`RankFeatures.prepare` 自己先 `if (isEmpty()) return`，然后遍历 features 的键：匹配 `query(`…`)` 的取中间部分，匹配 `$` 开头的去掉 `$`，两个列表分别收集待删键与待插名，最后逐项 `rankProperties.put(newName, features.remove(oldKey))`。这一步把"查询特征"伪装成"rank property"下发，对用户隐藏后端 query feature executor 的拾取细节。它只搬这两类前缀，其余键留在 features 表里走 `encode`。

### 第八步：RankProperties 的多值容器

被搬过来的值进 `RankProperties.put(name, value)`，它 `computeIfAbsent(name, k -> new ArrayList<>())` 再 `list.add(value)`——同一名字可以有多个值。后端读时，普通属性用 `get(name)` 拿到 `toString()` 后的字符串列表，查询特征则用专门的 `getAsTensor(name)`：要求恰好一个值，是 `Tensor` 原样返回，是 `Double` 走 `Tensor.from((Double)value)` 升成张量。这里也有一道维度信任边界：字符串值会在 getAsTensor 里抛异常，提示"通常在 schema 里未声明该特征"。从 features 搬到 properties 的张量在这个口被按张量语义还原。

### 第九步：encode 编成二进制表

`encode` 只对剩下的 features 操作：`MapEncoder.encodeMap("feature", features, buffer)`。`encodeMap` 见空表就返回 0，否则写表名长度与字节、条目数、逐条 key/value 的长度与字节。Value 的编码分流在 `getUtf8`：张量走 `TypedBinaryFormat.encode`，其余走 `Utf8.toBytes(value.toString())`。返回值 1 表示写了一个 map。这张表与 rank properties 一样随查询包下发；两者在后端被不同的 executor 消费——properties 里的查询特征由 query feature executor 按 rank profile 声明的类型解释，features 表里其余键则落到另一条下发路径。

### 第十步：别名让三条写入路径归一

用户在 HTTP 参数里写 `rankfeature(query(x))`，`QueryPropertyAliases.unalias` 把 `rankfeature`/`input` 前缀换成 `ranking.features`，`rankproperty` 换成 `ranking.properties`；query profile 里的同名字段走同一套别名。于是"参数写法""Searcher 直接 put""属性链设置"三条路径最终都落到 `ranking.features.<name>` 这一个规范名上。`isFeatureName` 认的四种前缀正是这套归一规则的判别条件——它决定 `RankProfileInputProperties.requireSettable` 要不要做类型校验。

### 第十一步：clone 的隔离语义

`RankFeatures.clone()` 与 `cloneFor(Ranking parent)` 都建 `new LinkedHashMap<>(features)`——浅拷贝 Map，值对象（`Double`/`Tensor`/`String`）本身共享。因为 Tensor 是不可变的，共享安全；可变的是 Map 结构，拷贝后两个表可以独立 put/remove 而不互相污染。这支撑了容器侧的克隆分发：每个 Searcher 分支拿到自己的 Query 克隆，各自改排序特征不会串到别的分支。结合 `Ranking.clone()` 里对 properties 的同样处理，整条排序子树的克隆语义是一致的：结构复制、值共享。

<figure class="wiki-viz" data-viz="vespa-rankfeatures-source-matrix" data-kind="matrix-grid" data-title="字段特征与原生特征的来源对照矩阵格：文档属性列取值、索引结构现算、查询特征下发三列"></figure>

### 它不解决什么

它不执行排序表达式——那是后端 `RankSetup` 与各相位程序的事；它不决定哪份 rank profile 被选中——那是 `Ranking.profile` 与请求参数的事（见 f44）；它不把字符串特征转成数值特征——字符串只保留哈希相等语义；它也不校验张量的物理维度与属性列是否匹配——`verifyType` 只校验查询期能拿到的 `InputType` 声明。它管的只是"容器侧这张表怎么存、怎么搬、怎么编码"。

### 上下游是谁

- **上游**：Searcher 链与 query profile 通过 `getFeatures().put(...)` 或属性别名写入。
- **同层**：`Ranking.prepare()` 把特征表与 match-phase、second-phase、matching、softTimeout 的属性一起推进 `RankProperties`。
- **校验**：`RankProfileInputProperties.requireSettable` 用 rank profile 的输入声明做类型守卫。
- **下游**：`MapEncoder.encodeMap` 编成 fs4 二进制表，后端 query feature executor 按名字取值参与打分。

## 一次操作里数据怎么变

看一次带用户向量的请求，从 Searcher 写入到后端取值，RankFeatures 表里的数据经历的完整旅程。

1. **请求进来**：`Query` 初始化，属性链搭好，`RankProfileInputProperties` 在链头，`DefaultProperties` 在链尾。此时 `Ranking.rankFeatures` 是空表，`rankProperties` 也是空表。
2. **Searcher 写入**：某 Searcher 取到用户向量张量 `tensor<float>(d[768])`，调 `query.getRanking().getFeatures().put("query(userEmbedding)", v)`。`verifyType` 查 profile 输入声明，确认 query(userEmbedding) 期望 768 维，类型匹配通过；`v.type().rank()` 是 1，于是表里落 `name → Tensor`。
3. **再写一个标量**：Searcher 又 `put("query(boost)", 1.5)`，`features` 里多一条 `Double`。若它误把 `tensor<float>()`（单格）当向量传进来，`asDouble()` 会把它收成 `Double`——表形态与代码意图不一致，但取值时两种取法都通。
4. **写错名**：若 Searcher 写的是 `put("query(userEmbding)", v)`（少了个 e），`verifyType` 发现 profile 里没这个输入声明，`isFeatureName` 虽为真但 `typeOf` 查不到类型，校验可能放行；到后端 `getAsTensor("userEmbding")` 拿不到值，排序表达式里的 query(userEmbedding) 读到空——错名在取值侧暴露。
5. **prepare 搬表**：`Ranking.prepare()` 先把 `query(userEmbedding)` 的键去掉 `query(...)` 包裹变成 `userEmbedding`，值 `Tensor` 移进 `rankProperties.put("userEmbedding", v)`；`query(boost)` 同理变成 `boost → Double`。`features` 表此时只剩不带前缀的键。
6. **属性累积**：后续 `secondPhase.prepare`、`matching.prepare` 等把重排数、匹配参数也写进同一张 `rankProperties`，与查询特征共处一个 multimap，靠名字区分。
7. **encode 下发**：`RankFeatures.encode` 把剩余的 features 表按 `feature` 名编成二进制，张量值带类型头；rank properties 则按 rank-property 通道下发。两者一起进查询包送到内容节点。
8. **后端拾取**：query feature executor 按 rank profile 的输入声明，从 properties 里取 `userEmbedding` 的张量、`boost` 的数值，把它们注册成排序表达式可见的查询特征；其余 features 表里的键通过各自的 feature 名进入特征值集合。
9. **参与打分**：首相位表达式 `bm25(title) + query(boost) * dot(query(userEmbedding), attribute(embedding))` 逐候选求值——查询向量只解析一次，每个候选取属性列向量做内积。特征表到这里完成使命。

这条链最值得记住的是**名字的四次变形**：用户写的 `rankfeature(query(x))` → 别名归一成 `ranking.features.query(x)` → prepare 去掉包裹变成属性名 `x` → 后端 executor 按 profile 声明注册成表达式里的 `query(x)`。任何一次变形写错，都会走到"表里查不到值"的同一类症状。

### 克隆再写入会怎样

`ClusterSearcher` 把 Query clone 成多份分发前，若某 Searcher 在 clone 上调 `getFeatures().put("query(extra)", 1)`， clones 各自的表互不影响——因为 `cloneFor` 复制了 LinkedHashMap 的结构。但值对象共享：若某处直接改了 Tensor 的内部状态（正常不会，Tensor 不可变），所有 clone 都会看到。这是"结构隔离、值共享"的直接后果，也是为什么表里只放不可变值。

## 关键取舍

**有序表 vs 哈希性能。** 用 `LinkedHashMap` 存特征，牺牲一点查找常数换稳定的遍历顺序——下发顺序可预期，调试时可比对。特征数量通常个位数到几十，哈希常数的差异可以忽略。

**put 时降值 vs 保留原形态。** 单格张量经 `asDouble()` 收成 `Double`，让标量张量与数值统一形态、取值器少一个分支；代价是 `getObject` 看到的形态与 put 进去的类型不同，读者要理解"秩为零会变形"这条隐含规则。

**prepare 搬键 vs 原样下发。** 把 `query(...)` 与 `$` 前缀键搬进 rank properties，对用户隐藏后端 executor 的实现细节；代价是"特征"与"属性"两张表的边界随 prepare 移动，读源码时要清楚特征在哪个阶段住在哪张表里。

**asMap 可变 vs 只读快照。** 暴露可变 Map 让 Searcher 能灵活改特征，但绕过了 put 的类型守卫。灵活性换来了"错维张量可能到后端才暴露"的风险。

**字符串只保哈希相等。** 字符串特征不参与数值运算，避免了对离散标签做无意义算术；代价是它只能做相等比较，不能表达序关系。

## 边界与常见误解

- **以为 put 张量就存张量，其实 `type().rank()==0` 时经 `asDouble()` 存成 `Double`**：表形态与传进去的类型不同，`getObject` 看得见这个变形。
- **以为 `getTensor` 只接受张量，其实它也接受 `Double` 并 `Tensor.from` 升成标量张量**：只有 `String` 会被拒；反过来 `getDouble` 遇到张量会抛异常。
- **以为特征名写错会在 put 时就报错，其实 `verifyType` 只校验类型声明、未必能发现拼写错误**：错名常在后端 `getAsTensor` 取值时才暴露为"未定义"或"拿不到值"。
- **以为 `query(...)` 是一种特殊特征类型，其实它只是命名约定**：`prepare` 按前缀把它搬进 `RankProperties`，值本身可以是 `Double` 或 `Tensor`。
- **以为 prepare 是删特征，其实它把值搬进属性表**：`features.remove(key)` 与 `rankProperties.put(name, value)` 成对出现，值不丢，只换住处。
- **以为 `asMap()` 返回只读视图，其实它直接暴露内部可变 Map**：能绕过 `verifyType` 写入，错维张量不会被当场拦住。
- **以为字符串特征能参与数值排序，其实它只以哈希值用于相等比较**：`getString` 只接受 `String`，把它当数值用是语义错误。
- **以为 clone 出来的特征表共享可变状态，其实 Map 结构独立、值共享**：`cloneFor` 复制 `LinkedHashMap`，Tensor 不可变所以共享安全。
- **以为 `encode` 会把所有特征发出去，其实它只编 `features` 表里剩下的键**：被 prepare 搬走的 `query(...)` 与 `$` 键走 rank-properties 通道，不在 feature 表里。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `container-search/src/main/java/com/yahoo/search/query/ranking/RankFeatures.java` | `features` / `put` / `prepare` / `encode` | 名字到值的表、三种落法、前缀搬移与二进制编码 |
| `container-search/src/main/java/com/yahoo/search/query/Ranking.java` | `getFeatures` / `prepare` | 特征表归属与 prepare 调用顺序 |
| `container-search/src/main/java/com/yahoo/search/query/ranking/RankProperties.java` | `getAsTensor` | 搬移后的张量取值与多值约束 |
| `container-search/src/main/java/com/yahoo/fs4/MapEncoder.java` | `encodeMap` / `getUtf8` | feature 表的字节布局与张量/文本分流 |
| `container-search/src/main/java/com/yahoo/search/query/properties/RankProfileInputProperties.java` | `requireSettable` | 按 profile 输入声明做的类型守卫 |
| `container-search/src/main/java/com/yahoo/search/query/properties/QueryPropertyAliases.java` | `unalias` | rankfeature/input 前缀归一到 ranking.features |

## 参考

- [Vespa 文档：Rank features](https://docs.vespa.ai/en/reference/rank-features.html)：查询特征与文档特征的名字空间与声明方式。
- [Vespa 文档：Querying with tensors](https://docs.vespa.ai/en/ranking/tensor-user-guide.html#querying-with-tensors)：查询张量的声明、类型校验与排序表达式引用。
- [Vespa 源码：RankFeatures.java](https://github.com/vespa-engine/vespa/blob/master/container-search/src/main/java/com/yahoo/search/query/ranking/RankFeatures.java)：值表、prepare 与 encode 的完整实现。

## 与主核 / AI 的关系

RankFeatures 这张表是"查询侧状态怎么安全穿过容器边界"的一个缩影，五条工程启示如下。

1. **名字是跨层契约。** 用户写法、别名归一、prepare 去包裹、后端注册，四次变形都围绕同一个名字。给 agent 设计跨模块参数传递时，先把规范名与变形规则定死，否则调试会陷在"值明明写了却读不到"的迷宫里。
2. **形态归一是双刃剑。** 单格张量自动降成数值，减少了取值分支，却让 `getObject` 的形态与 put 的类型不一致。设计归一化规则时要同时写清"什么时候变形"与"变形后怎么读回"，否则调用方只能靠踩坑发现。
3. **校验要放在最早的写入口。** `verifyType` 在 put 时查 profile 声明，把维度错配拦在查询组装期；但 `asMap` 的可变视图是旁路。给 agent 做状态容器时，要么封住旁路，要么明确标注"走旁路自己负责类型"。
4. **隐藏实现细节要付认知成本。** prepare 把查询特征伪装成 rank property，用户不用知道后端 executor，但读源码的人得知道值换过了表。抽象边界越"透明"，越要在文档里写清数据实际住在哪里。
5. **浅拷贝的边界要写明。** `cloneFor` 复制表结构、共享不可变值，让并发改写安全；前提是值真的不可变。给 agent 做状态快照时，先确认值类型的可变性，再决定深拷贝还是浅拷贝。

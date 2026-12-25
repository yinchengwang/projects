---
project: opensearch
feature: retention-lease-immutable-collection
title: "保留租约：一条不可变的「保留序号下界」，配一个带任期与版本的不可变集合"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/seqno/RetentionLease.java
    symbols: [RetentionLease, id, retainingSequenceNumber, timestamp, source, writeTo, toXContent, isFragment, fromXContent, equals, hashCode, toString]
  - path: server/src/main/java/org/opensearch/index/seqno/RetentionLeases.java
    symbols: [RetentionLeases, primaryTerm, version, leases, contains, get, EMPTY, writeTo, toXContent, fromXContent, equals, hashCode, toMap]
---

# 保留租约：一条不可变的「保留序号下界」，配一个带任期与版本的不可变集合

## 先讲个场景

副本落后时，主分片希望「这段历史先别删」，好让副本只补操作、不必搬文件。这个「先别删」不是一个请求，而是一个承诺：只要租约还在，序号大于等于 `retainingSequenceNumber` 的操作就不能被清理。承诺要有归属——是谁提的、什么时候提的、什么时候失效；也要有集合语义——一批租约以什么方式被版本化、被同步、被校验。

OpenSearch 把它拆成两级不可变对象：单个 `RetentionLease` 持有四个字段，集合 `RetentionLeases` 持有「主分片任期 + 集合版本 + 按 ID 索引的租约表」。两者都不可变，任何「续租」「新增」「移除」都会构造一个新集合。

不可变带来一个必须回答的问题：怎么判断手上这份比对方那份新？只靠「内容是否相同」不够——两份不同的集合可能都合法。于是集合额外带两个标量：主分片任期与集合版本。

这两个标量也解释了为什么这个对象要序列化：租约集合需要在主分片与副本之间同步，需要落进提交点，也需要通过集群状态的 JSON 暴露给运维接口。三种载体对形状的要求各不相同，但字段集合必须一致。

## 一句话职责

`RetentionLease` 是四元组（`id`、`retainingSequenceNumber`、`timestamp`、`source`）的不可变载体，构造时逐项校验、序列化时按 `String`/`ZLong`/`VLong`/`String` 顺序写、JSON 化时按四个具名解析字段输出。`RetentionLeases` 在此基础上加两个标量：`primaryTerm`（这份集合由哪个任期创建）与 `version`（集合自身的版本），内部用 `Map<String, RetentionLease>` 按 ID 索引，`EMPTY` 是「任期 1、版本 0、无租约」的常量。

## 机制是什么

### 构造是唯一一道校验关

`RetentionLease` 的构造器做了四件事：`id` 不得为 `null` 且不得为空串；`retainingSequenceNumber` 不得为负；`timestamp` 不得为负；`source` 不得为 `null` 且不得为空串。任一不满足就抛 `IllegalArgumentException`，消息里带上具体字段与出界值。

而**反序列化构造器不做这些校验**：`RetentionLease(StreamInput)` 直接 `readString` / `readZLong` / `readVLong` / `readString` 赋给字段。也就是说「从线缆或磁盘读回来的租约」与「本地新建的租约」在合法性上并不对称——读回的路径假定写入侧已经校验过。这条不对称在恢复与复制路径上是必要的：若反序列化也做全量校验，就得为「历史数据里存在过一条空 source」这类情况写出降级分支。

<figure class="wiki-viz" data-viz="opensearch-f36-lease-fields" data-kind="matrix-grid" data-title="四个字段各自的约束、序列化宽度与 JSON 字段名"></figure>

### 集合版本与任期是两个独立的单调量

`RetentionLeases` 的构造器校验两条：`primaryTerm > 0`、`version >= 0`，其余交给 `Objects.requireNonNull`。二者语义不同：`primaryTerm` 说明「这批租约是在哪个主分片任期登记的」，用于跨任期比较——新任期上任后旧集合不应被当作权威；`version` 是集合自身的递增版本，用于判断「我手上的这份是不是最新的」。

内部表由 `toMap` 从集合折叠而来：用 `LinkedHashMap` 保留顺序，重复 ID 在合并函数里先 `assert` 两侧 ID 相等、随后抛 `IllegalStateException("duplicate retention lease ID [...]")`。注意断言与异常同时存在：断言在开启断言时给出「expected X to equal X」这种看似矛盾的文本，异常则在任何构建下都抛出。

`Collections.unmodifiableMap` 与 `toMap` 的组合值得单独看一步：折叠先产生一个「可变的 `LinkedHashMap`」，包装发生在构造器里、折叠之后。因此「表内容在构造期间可变、构造完成后不可变」这段窗口完全在构造器内部，外部拿到的引用永远是不可变视图。`LinkedHashMap` 的选择也不是随手：它让「按 ID 遍历」的顺序与传入集合的顺序一致，于是同一份租约集合在两次序列化之间保持稳定字节序，这让「内容相等即版本可比」的推断成立。

<figure class="wiki-viz" data-viz="opensearch-f36-lease-version-term" data-kind="layer-graph" data-title="从单个租约到集合：任期、版本与按 ID 索引的不可变表"></figure>

## 数据结构长什么样

### 不可变靠「包装」而不是「复制」

| 对象 | 字段 | 不可变机制 |
|---|---|---|
| `RetentionLease` | 四个 `final` 字段 | 构造后无 setter；`equals`/`hashCode` 全部参与。 |
| `RetentionLeases` | `primaryTerm`、`version` 两个 `long`，`Map<String,RetentionLease>` | 表用 `Collections.unmodifiableMap(toMap(leases))` 包装，外部只能读。 |

`RetentionLeases.EMPTY` 是 `new RetentionLeases(1, 0, Collections.emptyList())`，注释写明它代表「提交点里找不到租约集合」时使用。于是「没有租约」不是一个 `null`，而是一份合法的、任期 1 版本 0 的空集合；这消掉了调用方对 `null` 的分支。

`leases()` 返回 `Collection<RetentionLease>`，`contains(id)` 与 `get(id)` 直接委托给内部 `Map`。三者都不返回可变视图——`unmodifiableMap` 只挡住了 `put`/`remove`，`values()` 迭代出的 `RetentionLease` 本身也是不可变的。

### 四个字段的语义边界

| 字段 | 作用 | 更新方式 | 不能用来做什么 |
|---|---|---|---|
| `id` | 集合内唯一键 | 新建时指定，续租时沿用 | 不能当「租约稳定性」的证明，新租约可复用旧 ID。 |
| `retainingSequenceNumber` | 保留序号下界 | 续租时抬高 | 不能当作「已处理到哪」，它是禁止回收的边界。 |
| `timestamp` | 创建或续租时刻 | 续租时刷新 | 不能当排序主键，多节点时钟不保证单调。 |
| `source` | 谁提出的 | 新建时指定 | 不能依赖它做去重，同一来源可持有多个租约。 |

四条语义都写在构造器的校验上：`id` 与 `source` 不得为空串（说明这两个字段被当作标识使用而不是自由文本），序号与时间戳不得为负（说明二者都是单调量）。校验不涉及「与已有租约的关系」，那是集合层的事。

`equals` 让四个字段全部参与比较，包括 `timestamp`。这意味着「续租」——只抬高序号并刷新时间戳——会得到一份与旧版完全不相等的租约；即便序号未变，时间戳一变就不再相等。于是「内容相等」在租约层面几乎等价于「同一时刻的同一承诺」，而不能用来判断「是不是同一个租约」——后者要看 `id`。

`hashCode` 与 `equals` 一一对应，因此租约可以直接作为哈希键使用；但集合内部并没有这么做，它用 `id` 做键，说明「同一 ID 不同内容」在集合层被当作冲突而不是两个条目。

`toString` 一路把四个字段拼成可读文本，`equals` 则要求四个字段全部相等。两个方法服务于不同读者：前者给日志与错误消息用，后者给集合与测试用。集合层从不用 `equals` 比较两个租约是否「同一条」，它用 `id`——这一点在下一节的去重逻辑里会再出现一次。

## 怎么实现的

### 序列化宽度按「可能为负」与「通常很小」分开选

`writeTo` 的四个写出方法不是随手挑的：`id` 与 `source` 用 `writeString`，`retainingSequenceNumber` 用 `writeZLong`（ZigZag 编码），`timestamp` 用 `writeVLong`（变长无符号）。读侧一一对称：`readString`、`readZLong`、`readVLong`、`readString`。

为什么序号用 ZigZag，而时间戳用变长无符号？构造器里两者的校验其实都是「不得为负」，所以在正常数据上二者都非负。区别在调用侧：序号在某些路径上可以取哨兵负数，而时间戳只是「毫秒级单调数」。用 `writeZLong` 让负数也能紧凑编码，用 `writeVLong` 则假定非负以便省掉符号位。这条选择没有在任何注释里解释，只能从编码方式本身读出意图——把它当成两者可互换会让负数序号的往返尺寸变大。

### JSON 与二进制是两套独立的形状

`RetentionLease` 的 `toXContent` 输出四个字段：`id`、`retaining_sequence_number`、`timestamp`、`source`，由三个 `ParseField` 与一个 `ConstructingObjectParser` 描述，`fromXContent` 用同一个解析器读回。`isFragment()` 返回 `true`——它说明这个对象在 JSON 里是「片段」而非独立文档，因此序列化时不会自带开闭花括号。

`RetentionLeases` 的 JSON 形状是 `primary_term`、`version`、`leases` 三个字段，`toXContentFragment` 由内部类实现。于是「一条租约」与「一批租约」的 JSON 层次不同：前者是扁平四元组，后者包了一层带版本信息的容器。把两者混在一起解析会丢掉 `primaryTerm` 与 `version`。

<figure class="wiki-viz" data-viz="opensearch-f36-lease-immutable-flow" data-kind="flow-chart" data-title="新建、序列化、反序列化与集合折叠四条路径的校验差异"></figure>

## 一次操作里数据怎么变

设主分片为某个副本建租约：`id = "peer-recovery-7"`、`retainingSequenceNumber = 120`、`timestamp = 1735689600000`、`source = "peer-recovery"`。四个校验全部通过，对象建立；此时它只是一个值，不影响任何清理决策。

把它放进集合：`primaryTerm = 4`、`version = 9`，传入一个只含它的列表。`toMap` 折叠成单条映射，`unmodifiableMap` 包装后构造完成。`contains("peer-recovery-7")` 为真，`get` 返回同一条租约。

若调用方试图再构造一个同 ID 的集合，`toMap` 的合并函数被触发：断言比较两侧 ID（它们相等，因此断言通过），紧接着抛出 `IllegalStateException`。于是「重复 ID」在集合层面被拒绝，而不是被静默合并——后者会让版本号与真实内容脱节。

若这条租约要经过线缆：写出四段、读回四段，字段完全还原，但**读回的对象不经过构造校验**。设有人在旧版本里写出过一条 `source = ""` 的租约（当时校验规则不同），读回路径会照单全收；此后这份集合里就存在一条本地构造器永远造不出来的租约。

最后看 `EMPTY`：它的 `primaryTerm` 是 1，而一份真实集合的任期可能是 4。于是「找不到租约集合」与「在任期 1 下没有任何租约」在字段上无法区分，调用方必须结合上下文判断——这正是为什么 `EMPTY` 的注释要写明「用于提交点里找不到集合时」。

再设想一次续租：同一条租约只改 `retainingSequenceNumber`（从 120 抬到 180）与 `timestamp`，然后重新构造集合、把 `version` 从 9 加到 10。此时旧集合对象仍然完整存在，任何一个先前持有它的线程继续读到的是「保留下界 120」的旧视图，直到它自己换成新引用。这就是不可变 + 版本号组合的核心性质：读侧永远看到某个完整时刻的集合，而不是「正在被改一半」的表。

若把租约集合存进提交点的 `userData`，序列化路径是 `writeTo`；从提交点读回时走反序列化构造器，不做校验。于是「同一份集合在内存里合法、从盘上读回后可能不合法」这个可能性必须由上层处理——它不在这一层被挡住。

## 关键取舍

- **不可变对象 + 版本号，而不是可变集合加锁。** 每次变更都产生新对象，读侧无需加锁；代际比较靠 `version` 与 `primaryTerm` 两个标量。代价是频繁续租会产生大量短命对象与多次整体复制。
- **构造校验与反序列化校验不对称。** 只在新建路径做完整校验，读回路径信任写入侧。好处是恢复与复制路径简单，代价是历史数据里的非法值会在内存中长期存在。
- **重复 ID 直接抛异常而不是覆盖。** 让「集合内容与版本号脱节」无法发生；代价是调用方在同步多份集合时必须先自己解决 ID 冲突。
- **`EMPTY` 用固定的任期 1 与版本 0。** 免掉 `null` 分支；代价是「空集合」与「任期 1 的空集合」不可区分。

## 边界与常见误解

- **反序列化不校验，读回的租约可能违反构造规则。** 把「能读回来」当作「数据合法」会放过历史脏值。
- **`primaryTerm` 与 `version` 不是同一个东西。** 前者绑定主分片任期，后者是集合自身版本；用 `version` 比较跨任期的两份集合会得出错误的新旧关系。
- **`EMPTY` 不是 `null` 的等价物。** 它的任期是 1 而非「未知」，版本是 0 而非「尚未创建」；在需要区分这两种情形的地方必须额外判断。
- **`isFragment()` 为真意味着 JSON 没有外层花括号。** 把它当作完整对象去解析会缺一层结构。
- **集合构造只校验两个标量。** `primaryTerm > 0` 与 `version >= 0` 是仅有的两条数值校验，表内容完全交给 `toMap` 与元素构造负责；因此「一个任期合法、版本合法但内含非法元素」的集合在构造期不会暴露问题，除非元素本身走了构造器。
- **`equals` 把时间戳算进去。** 同一 `id` 的两条租约仅因时间戳不同就不相等；用 `equals` 判断「是不是同一条租约」会得到否定答案，正确判据是 `id`。
- **`source` 是自由文本但不是唯一键。** 构造器只要求它非空，同一来源可以持有任意多条租约；把它当成「来源即租约」的等价物，会在同一节点反复建租约时叠加出多条记录。

## 源码落点

- [单个租约的字段与构造校验](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/index/seqno/RetentionLease.java#L58-L138)：四个 `final` 字段、构造器的四条校验与反序列化构造器的不校验。
- [序列化与 JSON 形状](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/index/seqno/RetentionLease.java#L140-L210)：`writeString`/`writeZLong`/`writeVLong` 的宽度选择、四个 `ParseField` 与 `isFragment`。
- [集合的字段与常量](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/index/seqno/RetentionLeases.java#L64-L152)：`primaryTerm`、`version`、`EMPTY` 的定义与注释。
- [集合构造与不可变包装](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/index/seqno/RetentionLeases.java#L154-L200)：两条校验与 `Collections.unmodifiableMap`。
- [按 ID 折叠与去重](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/index/seqno/RetentionLeases.java#L273-L285)：`toMap` 的 `LinkedHashMap` 顺序保留、断言与重复 ID 异常。

## 参考

- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)：`server/src/main/java/org/opensearch/index/seqno/` 下的 `RetentionLease.java` 与 `RetentionLeases.java`，本页符号出处。
- [ZigZag 与变长编码（Protocol Buffers 编码规范）](https://protobuf.dev/programming-guides/encoding/)：`ZLong` 与 `VLong` 的编码差异来源；本页只用它解释「为什么负数序号用 ZigZag」这一推断。

## 与主核 / AI 的关系

「保留序号下界」是把资源保留从「配置阈值」变成「数据契约」的做法：谁还需要这段历史，谁就持有一个带版本的租约，没人持有才允许回收。对需要增量同步的检索副本而言，这条下界直接决定恢复是补操作还是搬文件；对依赖多副本一致性的流程而言，`primaryTerm` 保证换主之后旧集合不会被误当权威。把租约当成普通配置项、或忽略它的版本与任期，就会在换主与恢复的交叉点上做出错误判断。

---
project: solr
feature: query-limit-timeout-cancellation-interface
title: "查询限额的三件套：一个继承 Lucene 超时接口的限额契约、一个只包一层叶子收集器的取消开关、以及一个往超时异常里塞消息的壳"
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/search/QueryLimit.java
    symbols: [QueryLimit, currentValue, adjustShardRequestLimit]
  - path: solr/core/src/java/org/apache/solr/search/QueryLimitsExceededException.java
    symbols: [QueryLimitsExceededException]
  - path: solr/core/src/java/org/apache/solr/search/CancellableCollector.java
    symbols: [QueryCancelledException, collector, isQueryCancelled, getLeafCollector, collect, scoreMode, cancel, getInternalCollector]
  - path: solr/core/src/java/org/apache/solr/search/ReRankOperator.java
    symbols: [ADD, MULTIPLY, REPLACE, op, applyAsDouble, get, toLower]
---

# 查询限额的三件套：一个继承 Lucene 超时接口的限额契约、一个只包一层叶子收集器的取消开关、以及一个往超时异常里塞消息的壳

## 先讲个场景

一个查询跑得太久会拖垮整台机器。Lucene 提供了两种「让它早点停」的机制：一是**超时**（`QueryTimeout`，由查询自己周期性检查），二是**可中断的目录读取器**（`ExitableDirectoryReader`，在目录层面抛异常）。Solr 在这个基础上补了两件事：把「限额」抽象成一种**可携带当前消耗量、并能预先调整分片请求**的对象，以及一个**包装任意收集器的取消开关**。

这三件东西都很小：一个接口、一个异常子类、一个包装类。它们的价值不在代码量，而在**接口的形状**——形状决定了「限额」能做到什么、做不到什么。


难点在于「中止」这件事必须发生在**深处**：查询的执行栈从 HTTP 处理到分片分发、到 Lucene 的收集器、再到目录读取。任何一层想停下来，都要有一个能从深处传到顶层的信号，而且这个信号的代价不能与遍历的文档数成正比——否则「为了能中止」付出的开销比不中止还大。
## 一句话职责

`QueryLimit` 继承 Lucene 的 `QueryTimeout`，额外要求两样东西：`currentValue()`（当前已消耗多少）与 `adjustShardRequestLimit(...)`（发分片请求之前是否有机会调整、乃至跳过它）。`QueryLimitsExceededException` 是 `ExitingReaderException` 的子类，用一句话承载「哪个限额被突破」。`CancellableCollector` 把任意 `Collector` 包一层，在取叶子收集器与逐文档收集两处检查一个 `AtomicBoolean`，一旦被置位就抛 `QueryCancelledException`。

## 机制是什么

### 限额被抽象成「接口而不是参数」

`QueryLimit extends QueryTimeout` 这一行决定了它的位置：任何需要 `QueryTimeout` 的地方（Lucene 的 `IndexSearcher`、`ExitableDirectoryReader` 的构造）都能直接吃一个 `QueryLimit`，不需要类型转换。于是「限额」不是 Solr 私有的概念，而是**站在 Lucene 超时机制上的扩展**。

扩展的第二个方法是 `adjustShardRequestLimit`，它的文档写得很具体：「允许限额在需要时调整分片请求参数」，返回 `true` 表示「应该在发送前就跳过这个分片请求，因为限额会在执行期间被突破」。

这条契约把一个本来只能在**执行中**发现的事实，提前到了**发送前**可判：如果某台分片注定会因为限额而中止，那就不必浪费一次网络往返。默认实现返回 `false`，也就是「不调整、照常处理」——**这是一条保守的默认**：不做预判就不会误杀，代价是有时分片会白跑一趟再被中止。

`currentValue()` 的文档还加了一条纪律：「读这个值不应影响结果（除了读它花的时间）」。这条要求把 `currentValue` 限制成**纯观测**——它不能触发限额的推进，也不能消耗任何额度。返回类型是 `Object`，文档说「尽可能数值化，非数值时其 `toString()` 应适合日志或直接展示给用户」。用 `Object` 而不是 `long` 或 `double`，是因为限额的度量单位各不相同：可能是时间、可能是文档数、可能是内存字节数。

<figure class="wiki-viz" data-viz="solr-f29-query-limit-interface" data-kind="layer-graph" data-title="QueryLimit 站在 Lucene QueryTimeout 之上，两个额外契约"></figure>

### 取消开关的两处检查，第二处才是真正生效的地方

`CancellableCollector` 的 `getLeafCollector` 先检查一次 `isQueryCancelled.get()`，被置位就抛 `QueryCancelledException`；然后返回一个 `FilterLeafCollector`，覆写 `collect(int doc)` 时**再检查一次**。

两处检查的分工：第一处挡的是「取消发生在切换叶子之前」，第二处挡的是「取消发生在遍历当前叶子的过程中」。后者才是关键——一次叶子遍历可能涉及成千上万个文档，若不逐文档检查，取消要等到叶子结束才生效，等于没取消。

`scoreMode()` 直接转发给内部收集器，说明这个包装**不改变评分语义**。`cancel()` 用 `compareAndSet(false, true)` 而不是 `set(true)`：这是幂等的写法，重复取消不会报错，也避免了不必要的写。

`cancel` 是 `public` 而 `isQueryCancelled` 是 `private` 的——外部只能「请求取消」，不能「查询是否已取消」。这条封闭让取消成为**单向信号**：发出之后，唯一能观察到它生效的方式就是异常。

<figure class="wiki-viz" data-viz="solr-f29-cancellable-collector-two-checks" data-kind="flow-chart" data-title="取消信号的两处检查点与异常出口"></figure>


三条契约里最容易被忽略的是 `currentValue` 的「读不影响结果」那条纪律：它把「报出进度」与「推进限额」彻底分开，于是日志、监控、UI 都可以随时读，而不担心读一次就把额度用掉一点。

包装层与限额层的共同点是：**它们都不改变被包装者的语义**。`scoreMode()` 原样转发、`QueryLimit` 继承而不替换超时接口——这让「要不要中止」成为一个可插拔的横切关注点，而不是要重写整条查询路径。
## 数据结构长什么样

### 一个接口三个成员、一个异常一个构造函数、一个包装类两个字段

| 类型 | 成员 | 形态 |
|---|---|---|
| `QueryLimit` | `currentValue()` | 抽象，返回 `Object` |
| `QueryLimit` | `adjustShardRequestLimit(ShardRequest, String, ModifiableSolrParams)` | 默认实现返回 `false` |
| `QueryLimit` | （继承）`shouldExit()` | 来自 `QueryTimeout` |
| `QueryLimitsExceededException` | 构造函数 `(String msg)` | 唯一成员 |
| `CancellableCollector` | `collector: Collector` | `final` |
| `CancellableCollector` | `isQueryCancelled: AtomicBoolean` | `final`，构造时新建 |
| `CancellableCollector` | `QueryCancelledException`（内部类） | 空体 `RuntimeException` |

`adjustShardRequestLimit` 的三个参数分别是分片请求对象、分片名、可修改的请求参数。**第三个参数是可写的**——这说明限额不仅能「跳过」，还能「改写」：比如把分片请求里的行数上限调低，让它在服务端早点结束。返回值只表达「跳过与否」，参数改写则是另一条通道。

`QueryCancelledException` 是**静态内部类且空体**——没有消息、没有字段、没有栈追踪的定制。这符合它的用途：它是一次性的控制流信号，而不是给人读的错误。

`CancellableCollector` 的构造函数用 `Objects.requireNonNull(collector, "Internal collector not provided but wrapper collector accessed")` 挡 null。错误消息那句「wrapper collector accessed」暗示了这个类曾经可能有一个延迟初始化的版本，但现在没有。

<figure class="wiki-viz" data-viz="solr-f29-cancellable-collector-fields" data-kind="matrix-grid" data-title="三个类型的成员与两处封闭"></figure>


### 三处封闭各有理由

`QueryLimit` 的 `adjustShardRequestLimit` 给了默认实现而 `currentValue` 没有——因为前者「大多数字额不需要调整分片请求」，后者「每个子类都有不同的度量」。默认实现把「不调整」变成不需要实现的一行，而强制实现则保证没有人能悄悄回避「报出消耗量」这项义务。

`CancellableCollector` 的两个字段都是 `final`，于是包装一旦建立就不可换内胆、不可换开关。取消状态只能通过 `cancel()` 单向置位，没有任何 setter——这条封闭把「取消」从「可切换的状态」变成「一次性事件」。

`ReRankOperator` 的三个常量各自持有一个 `DoubleBinaryOperator`，于是「算子是什么」这件事从 switch 分支变成了枚举值本身。加一个算子只需要加一个常量，所有 switch 都要跟着改的旧写法被消除了。

`MaxScoreCollector` 有两个初值值得一提：`maxScore` 是 `Float.MIN_VALUE`（正的最小数，不是负数的最小值），`collectedAnyHits` 从 `false` 起。于是「一个文档都没收集到」与「收集到但最高分恰好是最小正数」这两种情形**不会混淆**——前者返回 `NaN`，后者返回那个极小的正数。

三个类型加起来不到一百二十行，其中 `QueryLimitsExceededException` 只有六行。这份「小」不是偶然：它们都是**把一个外部机制（Lucene 的超时、目录退出、收集器）接进 Solr 的适配层**，适配层最理想的形态就是薄——越薄，越不容易与外部机制产生语义冲突。
## 怎么实现的

### `getInternalCollector()` 让包装层可被剥掉

除了 `cancel`，包装类还暴露了 `getInternalCollector()`——把内部的收集器原样交回。这条访问器的存在，说明上层在**某些路径上需要绕过检查**：比如统计、解释或二次收集。它也让「是否需要可取消」这件事可以在运行期被判断，而不是靠类型区分。

### `ReRankOperator` 用枚举承载三个二元算子

同一个包里的 `ReRankOperator` 展示了「把算子做成枚举」的写法：三个常量 `ADD`/`MULTIPLY`/`REPLACE`，各自持有一个 `DoubleBinaryOperator`，`applyAsDouble` 转发给它。`REPLACE` 忽略第一遍分数只取第二遍，是「重排序完全覆盖首次评分」的语义。

枚举上的注释有一段少见的自嘲：「我们用的算子**确实**是不可变的，即使没法这样标注；errorprone 的 TIP 建议改用抽象方法会让这个枚举声明长出五倍，所以算了」——于是加了 `@SuppressWarnings("ImmutableEnumChecker")`。这条注释记录了一次**有意的取舍**：为了可读性，选择抑制一条静态检查的告警。

`get(String p)` 的解析用 `valueOf(p.toUpperCase(Locale.ROOT))`，解析失败就抛 `SolrException(BAD_REQUEST, "Invalid reRankOperator: " + p)`。**显式指定 `Locale.ROOT`** 是关键——用默认区域设置做 `toUpperCase`，在土耳其语环境下 `i` 会变成 `İ` 而不是 `I`，枚举查找就会失败。`toLower()` 同样带 `Locale.ROOT`。

`get` 对 `null` 返回 `null` 而不是抛错，说明「没给算子」是合法的缺省，由调用方决定默认值。

## 一次操作里数据怎么变

设一次查询被包成 `CancellableCollector`。构造时 `isQueryCancelled` 是 `false`、`collector` 是内部收集器。

搜索开始，`getLeafCollector` 被调用：第一次检查 `isQueryCancelled.get()` 为假，通过；返回 `FilterLeafCollector`。此时如果另一个线程调用了 `cancel()`，`compareAndSet(false, true)` 成功置位。

遍历当前叶子：内部收集器每收集一个文档，包装层的 `collect` 先检查一次——现在为真，抛 `QueryCancelledException`。**取消在下一个文档就被感知**，而不是等这个叶子跑完。

`scoreMode()` 从头到尾转发给内部收集器，因此「是否按分数收集」这件事完全由被包装者决定，包装层不掺和。这也是为什么这个包装可以套在任意收集器上：它不假设任何评分语义。

再看 `MaxScoreCollector` 的一个相关细节：它在 `setScorer` 里做 `setMinCompetitiveScore`。第一次见到评分器时 `maxScore` 还是 `Float.MIN_VALUE`，于是设下界为 `0f`；之后每次刷新都设成 `Math.nextUp(maxScore)`——**比当前最高分严格更高的值**。于是 Lucene 可以跳过所有不可能超过当前最高分的文档。`nextUp` 而不是 `maxScore + 微小量`，保证了「恰好等于最高分的文档」仍会被收集。

最后看 `QueryLimitsExceededException`：它继承 `ExitingReaderException`，于是抛出时会被 `ExitableDirectoryReader` 识别为「应该中断读取」。构造只接收消息、不做任何包装。这条继承关系是它全部的意义——**异常类型本身就是协议**。


再把三条路径并排看：限额走的是「查询自己周期性问 `shouldExit()`」；取消走的是「收集时逐文档查一个原子布尔」；`ExitingReaderException` 走的是「目录层抛异常」。三者触发的粒度不同（查询级 / 文档级 / 目录调用级），却最终都收敛到同一个出口——**一次被中断的搜索**。

第六个场景是「取消已生效但遍历还在叶子外部」：如果取消发生在 `getLeafCollector` 之前，下一次取叶子时第一次检查就会抛异常，一个文档都不会被收集。两种情形的差别在于**取消生效的延迟**：文档内取消延迟零个文档，叶子间取消延迟到下一次取叶子。
## 关键取舍

- **限额做成接口继承超时接口。** 任何需要 `QueryTimeout` 的地方都能直接用；代价是必须同时实现 `currentValue` 与 `adjustShardRequestLimit` 两条额外契约。
- **`adjustShardRequestLimit` 默认不调整。** 保守默认不会误杀分片；代价是有时分片白跑一趟。
- **`currentValue` 返回 `Object`。** 度量单位可以各不相同（时间/文档数/字节）；代价是调用方要自己判断类型。
- **取消用原子布尔 + 两处检查。** 取消能在下一个文档生效；代价是每个文档多一次原子读。
- **`cancel()` 用 `compareAndSet`。** 幂等；代价是无从得知「之前是否已被取消」。


四条取舍有个共同点：都在「能不能多知道一点」与「要不要多付一点」之间选了保守的一侧。保守的代价是可观测性略差（比如不知道是否已被取消），换来的是更少的耦合与更少的误判。
## 边界与常见误解

- **`getInternalCollector()` 让检查可被绕过。** 拿到内部收集器后直接调它的 `collect`，取消就不会被感知。
- **`adjustShardRequestLimit` 返回 `true` 只是「建议跳过」。** 真正跳过与否由调用方决定，接口不强制。
- **`currentValue` 不得影响结果。** 文档明确要求读它只花时间、不推进额度。
- **`ReRankOperator.get(null)` 返回 `null` 而不抛错。** 「没指定算子」是合法情形。
- **枚举解析必须带 `Locale.ROOT`。** 否则在土耳其语等区域设置下大小写折叠会产生不同字母，枚举查找失败。

- **三处中止手段的粒度不同。** 超时按查询周期性检查、取消按文档检查、退出异常按目录调用抛。
- **`CancellableCollector` 不改评分语义。** `scoreMode()` 原样转发，因此它可以套在任意收集器上。
- **枚举常量携带算子，不是靠 switch 分派。** 加算子只需加常量，不必改分支。
- **`maxScore` 的初值是正的最小浮点数。** 它与「没收集到任何文档」靠 `collectedAnyHits` 区分，不是靠分数本身。
- **适配层刻意做薄。** 四个类合起来不到一百二十行，语义几乎全部来自被继承或被包装的外部类型。
- **`REPLACE` 算子会让第一遍分数完全失效。** 它不是「加权」，而是「覆盖」，用错会丢掉主查询的相关性贡献。
## 源码落点

- [限额接口的两个额外方法](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/search/QueryLimit.java#L19-L44)：`currentValue` 的「读不影响结果」纪律、`adjustShardRequestLimit` 的三参数与默认 `false`。
- [超时异常的子类](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/search/QueryLimitsExceededException.java#L19-L24)：`extends ExitingReaderException` 与唯一的构造函数。
- [取消包装类的字段与构造](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/search/CancellableCollector.java#L26-L46)：`QueryCancelledException` 空体、两个 `final` 字段、`requireNonNull` 的消息。
- [两处检查与单向信号](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/search/CancellableCollector.java#L47-L71)：`getLeafCollector` 的第一次检查、`collect` 里的逐文档检查、`scoreMode` 的转发、`cancel` 的 `compareAndSet` 与 `getInternalCollector`。
- [三算子枚举](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/search/ReRankOperator.java#L21-L31)：三个常量与 `REPLACE` 的「忽略第一遍」语义、`ImmutableEnumChecker` 的抑制理由。
- [解析与域无关的小写化](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/search/ReRankOperator.java#L46-L60)：`valueOf(p.toUpperCase(Locale.ROOT))`、`BAD_REQUEST` 错误、`get(null)` 返回 `null`、`toLower` 的 `Locale.ROOT`。
- [最大分收集器的下界推进](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/search/MaxScoreCollector.java#L43-L61)：`Float.MIN_VALUE` 的初值分支设为 `0f`、之后用 `Math.nextUp` 推进下界、`collectedAnyHits` 决定返回 `maxScore` 还是 `NaN`。

## 参考

- [Apache Solr 源码仓库](https://github.com/apache/solr)：`solr/core/src/java/org/apache/solr/search/` 下的 `QueryLimit.java`、`QueryLimitsExceededException.java`、`CancellableCollector.java` 与 `ReRankOperator.java`，本页所有符号的出处。
- [Lucene `IndexSearcher` / `Collector` 文档](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/search/Collector.html)：本页只用它确认「收集器以叶子为单位取 `LeafCollector`、逐文档 `collect`」这一调用形态。

## 与主核 / AI 的关系

这是「把中止能力做成可插拔包装」的一个具体做法：限额通过继承站在 Lucene 已有的超时机制上，取消通过包一层收集器实现且不改变评分语义。需要记住的三条边界是——`getInternalCollector()` 会让检查被绕过、`adjustShardRequestLimit` 只是建议不是强制、以及取消是**单向信号**（只能请求，不能查询状态）。把最后这条当双向会写出「先查再取消」的竞态代码，而它在这个设计里根本没有对应的读取入口。

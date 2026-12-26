---
project: elasticsearch
feature: probes-load-reflect-and-readiness-empty-request
title: "用反射探测系统负载并把「拿不到」压成一个负数：三条失败路径都返回负一，负数在缩放成百分比时仍然保持"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/monitor/Probes.java
    symbols: [getLoad, scaleToPercent, OperatingSystemMXBean, Method, invoke, logger]
  - path: server/src/main/java/org/elasticsearch/health/ImpactArea.java
    symbols: [ImpactArea, SEARCH, INGEST, BACKUP, DEPLOYMENT_MANAGEMENT, displayValue]
  - path: server/src/main/java/org/elasticsearch/readiness/ReadinessRequest.java
    symbols: [ReadinessRequest, writeTo, validate, ActionRequest, StreamInput, StreamOutput]
  - path: server/src/main/java/org/elasticsearch/gateway/CorruptStateException.java
    symbols: [CorruptStateException, ElasticsearchCorruptionException]
---

# 用反射探测系统负载并把「拿不到」压成一个负数：三条失败路径都返回负一，负数在缩放成百分比时仍然保持

## 先讲个场景

节点要报出「我有多忙」——通常用「平均负载 ÷ CPU 核数」这样的比例。但**取这个数的方式在不同 JVM 上不同**：

- 有些 `OperatingSystemMXBean` 实现上有 `getCpuLoad()` 这样的方法；
- 有些只有 `getSystemLoadAverage()`；
- 还有些两个都没有。

代码不能假设某个方法一定存在（那会在别的 JVM 上 `NoSuchMethodError`），也不能为每种 JVM 写一份分支。做法是：**在启动时用反射找出一个可用方法，之后按 `Method` 调用**；而「找不到方法」与「调用失败」都要有一个共同的表达。

`Probes` 的答案是：**返回 `-1`**。


第二层麻烦在**「一个没有参数的请求」也要写完整**。就绪探针的请求（「你准备好接收流量了吗」）没有任何参数，但在 Elasticsearch 的网络框架里它必须是一个 `ActionRequest` 子类——而那个基类要求四个方法都存在。

于是这段代码的价值在于它展示了**「最小完整形态」**：四个方法都在，但全部委托父类或返回 `null`。
## 一句话职责

`Probes.getLoad(method, osMxBean)` 调一次反射，成功返回那个 `double`（即使它是负数也原样返回）；`method` 为空或调用抛异常时打一条调试日志并返回 `-1`。`scaleToPercent(load)` 把非负值乘 100 截断成 `short`，负值直接传 `-1` 下去。

## 机制是什么

### 三条失败路径共用同一个返回值

| 情形 | 处理 | 返回 |
|---|---|---|
| `method == null` | 打调试日志「Method is null. Returning default value.」 | `-1` |
| 反射调用抛异常 | 打调试日志（带异常对象）并返回 | `-1` |
| 调用成功但值本身为负 | 打调试日志「Method returned negative value.」 | **那个负值** |

**第三条与第一、二条的差别是本段的要点**：前两者是「拿不到」，返回 `-1`；后者是「拿到了、值就是负的」，于是**原样返回这个负值**，只是多打一条日志。

**调用方只看到数值**，看不出「没拿到」与「拿到负数」的区别。这是这条设计的代价——收益是**调用方不必处理任何异常，也不必判断「这个方法在不在」**。

### 为什么异常要被吞掉

`method.invoke` 会抛 `IllegalAccessException` / `InvocationTargetException`，二者都是受检异常。若让它们冒泡，`getLoad` 的调用方（一条指标采集路径）就要处理两种检查异常——**而这条路径的意义恰恰是「拿不到就报一个空值」**。

于是 `catch (Exception e)` 吞掉、只留一条调试日志。**注意 `logger.debug` 而不是 `warn`**：这条探测在多数 JVM 上本来就会走某个失败分支（比如「没有 `getCpuLoad` 方法」），如果打 `warn`，每个节点启动都会有几条警告——**变成噪声**。用 `debug` 意味着「默认不显示，需要时才开」。

<figure class="wiki-viz" data-viz="es-f47-probe-reflect-fallback" data-kind="flow-chart" data-title="反射探测与它的三种失败"></figure>

### `-1` 这条约定为什么能穿过缩放

```
public static short scaleToPercent(double load) {
    return load < 0 ? -1 : (short) (load * 100);
}
```

**`load < 0` 那一步就是这条约定的续期**：负值（无论来自「拿不到」还是「值真的是负的」）在缩放后仍是 `-1`，于是**「无读数」这件事一路传到最终展示**，不会被 `(short)(-0.5 * 100)` 这种截断变成 `0`（一个看起来合理、实际是假的 0）。

这条续期让 `-1` 成为一个**贯穿两层的哨兵值**：在最底层表示「拿不到」，在展示层表示「无数据」。**若没有这一行判断，一个取不到读数的节点会被报成「负载 0%」**。


把这几处放在一起看，它们有一个共同点：**用一个最小的、约定清楚的类型承载一件事**——一个枚举承载「问题出在哪个域」、一个空请求承载「这个动作不需要参数」、一个异常类型承载「持久状态不一致」、一个负数承载「无读数」。
## 数据结构长什么样

### 三个极小的类型，三种「只承载一件事」的方式

| 类型 | 形态 | 承载什么 |
|---|---|---|
| `ImpactArea` | 枚举带一个 `displayValue` | 健康问题的四个域 |
| `ReadinessRequest` | 空的 `ActionRequest` 子类 | 「这个请求没有参数」 |
| `CorruptStateException` | 两个构造器的异常子类 | 「持久状态出了一致性问题」 |

**`ImpactArea` 的四个取值是 `SEARCH`、`INGEST`、`BACKUP`、`DEPLOYMENT_MANAGEMENT`**，每个带一个小写下划线形式的展示值。这条「枚举名与展示值分开」的做法让**外部契约（展示值）不随内部命名变化**——后端可以改名，客户端看到的还是 `deployment_management`。

它也没有 `valueOf(String)` 之类的解析方法——**这条是刻意的**：枚举只用于「内部给出一个值并展示」，不从外部字符串解析。

<figure class="wiki-viz" data-viz="es-f47-empty-request-wire" data-kind="matrix-grid" data-title="一个没有字段的请求走了哪些路"></figure>

### `ReadinessRequest` 没有字段，但四个方法一个不少

```
public final class ReadinessRequest extends ActionRequest {
    public ReadinessRequest() {}
    public ReadinessRequest(StreamInput in) throws IOException { super(in); }
    public void writeTo(StreamOutput out) throws IOException { super.writeTo(out); }
    @Override public ActionRequestValidationException validate() { return null; }
}
```

**它是一个不含任何参数的请求**（「这个节点准备好接收流量了吗？」不需要参数），于是四个方法全部只调父类或返回 `null`。

- `validate()` 返回 `null` 而不是一个空异常对象——**这是 Elasticsearch 里「无校验错误」的约定**（返回 null 表示通过）。
- `writeTo` 只调 `super.writeTo(out)`：**父类会序列化 `ActionRequest` 自己的字段**（比如父任务 id）。
- 构造器 `ReadinessRequest(StreamInput in)` 也是 `super(in)`。

**这段代码里最值得看的是它「什么都没做」这件事本身**：它把一个动作请求的最小完整形态写出来——四个方法一个都不能省，因为网络传输与校验框架要求它们存在。

### `CorruptStateException` 的两个构造器

一个类型里只有一个 `message` 构造器与一个把 `Throwable` 整个吞进去的构造器。后者会拷贝 cause 的栈与消息——**这条让「包装底层异常」不丢栈**。


### `Probes` 是一个只有静态方法的工具类

`Probes` 没有实例字段、没有构造器——**它的两个方法都是静态的**。这条形态说明它不是一个「对象」，而是两个独立函数的容器。

「静态方法集合」在 Java 里常被用来放「不依赖实例状态的纯逻辑」。**这里的 `getLoad` 与 `scaleToPercent` 恰好都是纯函数**：给定同样输入必有同样输出（`getLoad` 的日志是副作用但不影响返回值）。于是它们不需要 `this`，写成静态最直接。

代价是无法通过继承或接口替换行为——**测试这些方法时不能注入一个假实现，只能真的传一个 `Method` 或一个 `double`**。

`CorruptStateException` 的父类名 `ElasticsearchCorruptionException` 说明了它是**一类异常中的一员**而不是孤例——于是捕获时既可以按父类统一处理、也可以按具体子类区分「出在网关」。
## 怎么实现的

### 反射为什么在启动时找一次

`Probes` 的签名是 `getLoad(Method method, ...)`——**`Method` 由调用方传进来**。这条设计说明「找方法」与「调方法」是分开的：

- 找方法的动作（在 `OperatingSystemMXBean` 上试几个候选名、看哪个存在）由**启动时做一次**；
- 调方法（`getLoad`）在**每次采集指标时做**。

**这条分工让热路径只付一次 `invoke` 的成本**，而不必每次遍历方法名。代价是那个 `Method` 对象要缓存下来——而它的持有者（一处字段）在 `Probes` 之外。

### 为什么 `scaleToPercent` 用 `short`

返回 `short` 而不是 `int` 大概是为了「指标值」这类序列化格式里省字节。**而 `short` 的上界 32767 意味着乘 100 之后的值必须 ≤ 327.67**——于是这个函数**假定 `load` 不超过约 3.27**。

若某个 JVM 报出的负载值是 5.0（比如一台超载很严重的机器），`(short)(500)` 得到 500（没溢出，因为 500 < 32767）。**但若 `load` 是 400，`(short)(40000)` 会溢出成负值**——而负数会被下游当成「无读数」。**这个溢出边界没有防护**，它是这条 `short` 选择的隐含限制。


`ReadinessRequest` 被声明为 `final`——**不能再被继承**。对这样一个「只是把方法委托给父类」的类，`final` 是合适的：它没有任何留给子类扩展的设计意图。
## 一次操作里数据怎么变

设一台节点启动。启动时在某 `OperatingSystemMXBean` 上试了几个方法名，找到 `getCpuLoad`，把那个 `Method` 存下来。

一次指标采集：调 `getLoad(method, osMxBean)`。反射调用成功，返回 `0.35`。`getLoad` 检查 `load < 0` 为假，直接返回 `0.35`——**这次没有打任何日志**。

`scaleToPercent(0.35)` → `0.35 < 0` 为假 → `(short)(35.0)` = `35`。**最终报出的负载是 35。**

换一台 JVM（没有那个方法）：`method` 是 `null`。`getLoad` 打一条 `debug`「Method is null. Returning default value.」，返回 `-1`。`scaleToPercent(-1)` → `-1 < 0` 为真 → 返回 `-1`。**下游看到 `-1`，知道这台机没有读数。**

换一台超载的机：`getLoad` 拿回 `4.0`（不常见但可能），`ensure load < 0` 为假，返回 `4.0`。`scaleToPercent(4.0)` → `(short)(400)` = `400`。**报出 400%**——虽然数学上这个数表示「负载是核数的 4 倍」，但它超出 100 的含义；下游若把它当百分比，就会得到一个看起来荒谬的数。

最后是溢出情形：某 JVM 报 `400.0`，`(short)(40000)` 溢出成 `-25536`，**下游会把它读成「无读数」**。而这是一台真实超载的机——**误判方向是「把真问题报成没数据」**。


第六个场景是「`method.invoke` 返回的不是 `double`」：`(double) method.invoke(osMxBean)` 这行强制转换在返回值类型不符时抛 `ClassCastException`——**而它也在 `try` 块里，于是被 `catch (Exception e)` 接住、返回 `-1`**。

这条「所有反射相关异常都统一成 `-1`」的做法让调用方无需区分。**代价是「方法找到了但签名不对」这种编程错误也被静默**——它本该在开发期暴露，而不是在运行期变成一个「无读数」。

第七个场景是「`scaleToPercent` 收到 `0.0`」：`0.0 < 0` 为假，于是 `(short)(0.0 * 100)` 得 `0`。**这是合法的 0%**——与「无读数」的 `-1` 不同，两者在数值上不会撞车。

第八个场景是「`scaleToPercent` 收到 `-0.0`」：在浮点里 `-0.0 < 0` 为假（`-0.0 == 0.0`），于是走非负分支，得 `0`。**于是负零被当成 0%，与 `-1` 的无读数区分开。**这条在浮点比较里是标准行为，但很容易被误以为「负号会保留」。

第九个场景是「`getLoad` 成功但读数是 `0.5`」：`load < 0` 为假，于是不打任何日志、直接返回 `0.5`。**正常路径上没有日志输出**——这条让热路径保持安静。

第十个场景是「`logger.debug` 的参数是一个 lambda」：异常分支里写的是 `logger.debug(() -> "...", e)`——**把字符串拼接延迟到「确实要输出时才做」**，于是日志级别高于 `debug` 时那次拼接不执行。
## 关键取舍

- **反射探测而不是直接调用。** 跨 JVM 可用；代价是热路径多一次方法调用。
- **失败返回 `-1` 而不是抛异常。** 调用方只读数值；代价是「没拿到」与「值为负」不可区分。
- **异常只打 `debug`。** 不刷噪声；代价是默认日志里看不到探测失败。
- **负值原样返回、缩放时仍保持。** 哨兵贯穿两层；代价是「真负数」与「无读数」在数值上撞车。
- **`scaleToPercent` 返回 `short`。** 省字节；代价是超过 327.67 的负载会溢出成负值。
- **`ImpactArea` 的展示值与枚举名分离。** 外部契约稳定；代价是两处要同步。
- **`ReadinessRequest` 四个方法全在但都委托父类。** 框架要求完整；代价是这段代码读起来什么都不做。

## 边界与常见误解

- **`getLoad` 的三条失败路径共用 `-1`。** 调用方无法区分「没方法」「调用失败」「值本身是负的」。
- **异常被 `catch (Exception)` 吞掉。** 只留一条 `debug` 日志。
- **`load < 0` 在缩放里仍返回 `-1`。** 于是哨兵不会变成 `0`。
- **`scaleToPercent` 的 `short` 会溢出。** 负载超过约 327.67 时截断成负值，被下游误读成无读数。
- **`validate()` 返回 `null` 表示通过。** 不是返回一个空异常对象。
- **`ImpactArea` 没有从字符串解析的方法。** 它只用于内部给出并展示。
- **`CorruptStateException` 的 `Throwable` 构造器会拷贝栈。** 包装底层异常不丢栈。

- **`(double)` 强转失败也被吞成 `-1`。** 签名不对这种编程错误被静默。
- **`Probes` 只有静态方法。** 于是行为无法通过替换实例来注入。
- **`0.0` 与 `-0.0` 都被当成 0%。** 它们不与 `-1` 的无读数撞车。
- **`ImpactArea` 的展示值是小写下划线形式。** 与枚举名的大小写不同，外部契约靠它。
- **正常路径不打日志。** 只有失败或负值才留日志，且是调试级别。
- **`ReadinessRequest` 是 `final`。** 它无意被继承。
- **`CorruptStateException` 属于一类异常。** 可按父类统一捕获，也可按子类区分。
- **异常分支的日志消息是延迟拼接的。** 用 lambda 把构造推迟到真要输出时。
- **`ImpactArea` 的展示值稳定。** 枚举改名不影响外部契约。
- **`Probes` 的 `getLoad` 先打一条调试日志。** 每次调用都留一行「开始探测」。
## 源码落点

- [三条失败路径](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/monitor/Probes.java#L16-L43)：`method != null` 判断、`catch (Exception e)` 的 `debug` 日志、`load < 0` 的那条日志、以及返回 `-1` 的三处。
- [缩放里那一步续期](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/monitor/Probes.java#L45-L48)：`load < 0 ? -1 : (short) (load * 100)`。
- [四个取值与展示值](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/health/ImpactArea.java#L12-L27)：`SEARCH`/`INGEST`/`BACKUP`/`DEPLOYMENT_MANAGEMENT` 的字符串、构造器与 `displayValue()`。
- [四个方法都委托父类的请求](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/readiness/ReadinessRequest.java#L13-L31)：`ReadinessRequest(StreamInput)` 的 `super(in)`、`writeTo` 的 `super.writeTo(out)`、`validate()` 返回 `null`。
- [两个构造器与两个父类](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/gateway/CorruptStateException.java#L9-L27)：`extends ElasticsearchCorruptionException` 与 `CorruptStateException(Throwable ex)`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/` 下的 `monitor/Probes.java`、`health/ImpactArea.java`、`readiness/ReadinessRequest.java`、`gateway/CorruptStateException.java`，本页所有符号的出处。
- [`OperatingSystemMXBean` 的文档](https://docs.oracle.com/en/java/javase/17/docs/api/jdk.management/com/sun/management/OperatingSystemMXBean.html)：本页只用它确认「`getCpuLoad` 这类方法不是标准接口的一部分、需要反射探测」这条事实。

## 与主核 / AI 的关系

这是「在不确定环境里取一个数、取不到就用一个哨兵值代替」的一组做法：反射探测、异常吞成 `-1`、缩放时保持 `-1`、以及那个会把大值溢成负数的 `short`。需要记住的三条边界是——`-1` 无法区分三类情形、`short` 溢出会把超载误报成无读数、以及异常只打 `debug` 默认看不见。把第二条当成「不会发生」，会在最需要读到真实负载的机器上得到「无数据」。

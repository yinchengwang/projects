---
project: opensearch
feature: tracer-factory-optional-chain-and-noop
title: "追踪工厂用一串 Optional 映射建出追踪器：三步各自可能短路，兜底是一个进程唯一的空实现"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/telemetry/tracing/TracerFactory.java
    symbols: [TracerFactory, tracer, getTracer, close, createTracerContextStorage, createDefaultTracer, createWrappedTracer, telemetrySettings, tracer, TelemetrySettings, Telemetry, ThreadContext, Optional, Closeable]
  - path: server/src/main/java/org/opensearch/telemetry/tracing/NoopTracerFactory.java
    symbols: [getTracer, close, NoopTracer, Tracer]
  - path: server/src/main/java/org/opensearch/telemetry/metrics/NoopMetricsRegistryFactory.java
    symbols: [getMetricsRegistry, close, MetricsRegistry]
  - path: server/src/main/java/org/opensearch/monitor/jvm/JvmPid.java
    symbols: [getPid, ProcessHandle, pid]
  - path: server/src/main/java/org/opensearch/env/ShardLock.java
    symbols: [ShardLock, shardId, closed, getShardId, close, closeInternal, setDetails, AtomicBoolean, compareAndSet]
---

# 追踪工厂用一串 Optional 映射建出追踪器：三步各自可能短路，兜底是一个进程唯一的空实现

## 先讲个场景

追踪器是「可选的」：有些部署装了追踪后端、有些没装。没装的时候，**调用方仍然要能调用 `getTracer()` 拿到一个对象**——否则每个用到追踪的地方都要先判断「有没有」。于是需要一个「能用但什么都不做」的实现。

`TracerFactory` 的做法是一条 `Optional` 映射链：

```
return telemetry.map(Telemetry::getTracingTelemetry)
    .map(tracingTelemetry -> createDefaultTracer(tracingTelemetry, threadContext))
    .map(defaultTracer -> createWrappedTracer(defaultTracer))
    .orElse(NoopTracer.INSTANCE);
```

**四步：取遥测 → 建默认追踪器 → 包一层 → 空就兜底。** 前三步任一步得到 `null`（或输入本身就是 `Optional.empty()`），后面就短路。


第二层麻烦在**「关闭」要只发生一次**。一个分片的目录锁可能在多条路径上被关闭（正常卸载、节点退出、异常清理），而关闭本身要释放锁文件或删目录。**若被调两次，第二次会对一个已经释放的东西再操作。**

第三层是**进程号**：有些指标要报出「这是哪个进程」，而取进程号在不同 Java 版本上有不同写法。

这些类型在本页并列出现，是因为它们共同展示了**「一个类可以只为一件事存在」**这件小事。
## 一句话职责

`TracerFactory` 在构造时把追踪器建好并存进 `tracer` 字段，`getTracer()` 只返回这个字段。构造路径是三步 `map` 加一个 `orElse`；`close()` 把 `tracer.close()` 的 `IOException` 吞成一条 `warn` 日志。

## 机制是什么

### 三次 `map` 各可能短路

`Optional.map` 的语义是「值存在才执行，返回值包装成 `Optional`」——若映射函数返回 `null`，结果就是 `Optional.empty()`。于是这三步**每一步都可能让整条链落空**：

| 步 | 做的事 | 可能短路的原因 |
|---|---|---|
| 1 | `telemetry.map(Telemetry::getTracingTelemetry)` | `Telemetry` 为 `empty`，或其 `getTracingTelemetry()` 返回空 |
| 2 | `map(... -> createDefaultTracer(...))` | 建默认追踪器的过程失败（返回 `null`） |
| 3 | `map(defaultTracer -> createWrappedTracer(defaultTracer))` | 包装过程失败 |

**这条链的写法让「失败」与「没有」走同一条路**：无论哪一步得到 `null`，最终都落到 `orElse(NoopTracer.INSTANCE)`。

代价是**没有错误信息**——「遥测没装」与「建追踪器时出错了」最终得到同一个空实现，日志里也没有任何提示。

<figure class="wiki-viz" data-viz="os-f40-tracer-factory-optional-chain" data-kind="flow-chart" data-title="一层 Optional 串起三级回退"></figure>

### `createTracerContextStorage` 是留给子类的钩子

```
protected TracerContextStorage<String, Span> createTracerContextStorage(
    TracingTelemetry tracingTelemetry, ThreadContext threadContext
) {
    return new ThreadContextBasedTracerContextStorage(threadContext, tracingTelemetry);
}
```

**这是整个类里唯一一个 `protected` 方法。** `createDefaultTracer` 调它拿上下文存储，再建 `DefaultTracer`。

**这条安排让子类能替换「追踪上下文怎么存」而不必重写整个建追踪器的流程。** 类名里的 `ThreadContextBased` 说明默认做法是用 OpenSearch 的线程上下文——把它做成一个可覆写的方法，意味着别的实现（比如用独立的 Map）也能接进来。

### 空实现是单例

`NoopTracer.INSTANCE` 与 `NoopMetricsRegistry.INSTANCE` 都是**常量字段**。于是「没装遥测」这条路径上的对象是**进程唯一**的——没有分配、没有状态、equals 比较也是同一个引用。

`NoopTracerFactory` / `NoopMetricsRegistryFactory` 各自只有两个方法：`getXxx()` 返回那个单例、`close()` 是空体。

**这两个工厂的形状完全对称**——只是「指标」与「追踪」两条遥测管线各一份。**空体 `close()` 是刻意的：它们没有要收尾的资源。**


把这两层放在一起看，这一页的主题是**「让可选能力在调用方看来总是存在，而代价被关在一处」**：追踪器要么是真的、要么是空实现；分片锁要么关一次、要么什么都不做。

注意 `ShardLock` 的类文档最后一句「Internal processes should acquire a lock on a shard before executing any write operations」——**它把这条加锁要求写成文档而不是强制检查**。
## 数据结构长什么样

### `TracerFactory` 只持两个字段

| 字段 | 类型 | 用途 |
|---|---|---|
| `telemetrySettings` | `TelemetrySettings` | 构造 `WrappedTracer` 时传 |
| `tracer` | `Tracer` | 已建好的追踪器 |

**追踪器在构造时建好、之后不再变**——这点由类文档里那句「is created during class initialization and cannot subsequently be changed」说明。于是 `getTracer()` 只是一次字段读取。

`telemetrySettings` 被存下来**只为传给 `createWrappedTracer`**；建完之后它似乎不再被读——但保留这个字段让子类（或未来改动）能拿到构造时的设置。

### `ShardLock` 是一个带「只关一次」语义的抽象类

```
public abstract class ShardLock implements Closeable {
    private final ShardId shardId;
    private final AtomicBoolean closed = new AtomicBoolean(false);

    @Override
    public final void close() {
        if (this.closed.compareAndSet(false, true)) {
            closeInternal();
        }
    }
    protected abstract void closeInternal();
}
```

**这段代码里最值得学的是 `close()` 被声明为 `final`，而真正的关闭动作交给 `closeInternal()`。**

这条设计把「只关一次」这件事**从每个子类收进基类**：子类不必自己判断「是不是已经关了」，基类用一次 `compareAndSet(false, true)` 保证 `closeInternal` 至多被调一次。

若不这样写，每个具体锁都要重复「已关闭则跳过」的逻辑——**而漏写一次的后果是对已经释放的目录再删一遍**。

`setDetails` 是一个空体方法，文档说明「这些细节会显示在获取失败的异常旁边，且只能由持有者调用」。**它存在的意义是给子类一个可选的钩子**——默认不做任何事。

<figure class="wiki-viz" data-viz="os-f40-shard-lock-close-once" data-kind="state-diff" data-title="关闭的原子闸门"></figure>

### `JvmPid` 是一个单方法的包级类

```
class JvmPid {
    static long getPid() {
        return ProcessHandle.current().pid();
    }
}
```

**包级可见（没有 `public`）、一个静态方法、一行转发。** 它的存在是为了把 `ProcessHandle` 这一处 API 调用收在一个地方——**于是 Java 版本差异或平台差异若影响取进程号，只需改这一行。**


### 为什么空实现在两个工厂里都写成单例

`NoopTracer.INSTANCE` 与 `NoopMetricsRegistry.INSTANCE` 都是常量。`NoopTracerFactory.getTracer()` 返回它、`close()` 空体——**这段代码里没有任何分配**。

单例的意义是**「没装遥测」这条路径上对象恒等**：任何两处拿到的空追踪器是同一个对象，于是比较、去重、缓存都不需要特别处理。若每次 `getTracer()` 都新建一个空对象，就会在「谁持有哪个空追踪器」这类问题上有无谓的分歧。

同形的写法在两个工厂里重复出现——**指标与追踪各一份**。这份重复是「两条管线各自完整」的选择：读一个工厂不必去看另一个。

`ShardLock` 还被标注了 `@PublicApi(since = "1.0.0")` 与 `@opensearch.api`——**说明它是公开的扩展点**，第三方可以让自己的锁继承它。

`JvmPid` 的类注释只有一行「JVM Process ID」与 `@opensearch.internal` 标注——**它被定位为实现细节**，不被当作对外接口。

`ShardLock.setDetails(String)` 的文档写了调用约束：「duty only be called by the holder of this lock」——**这条约束没有在代码里检查**。
## 怎么实现的

### `close()` 为什么吞 `IOException`

```
@Override
public void close() {
    try {
        tracer.close();
    } catch (IOException e) {
        logger.warn("Error closing tracer", e);
    }
}
```

`Closeable.close()` 声明抛 `IOException`，而这个 `close()` 不抛——**它把异常变成一条 `warn`**。

这条选择在关闭路径上很常见：**关闭发生在节点退出时，此时没有谁还能「处理」这个错误**。打一条警告是能把信息留下来的唯一做法。

注意 `TracerFactory` 也 `implements Closeable` 但 `close` 没有 `throws`——**Java 允许实现方法比接口声明的更窄**（不抛异常）。

### 三层对象各管一件事

建出来的追踪器实际是三层嵌套：

1. **`DefaultTracer`**：持有 `TracingTelemetry` 与 `TracerContextStorage<String, Span>`；
2. **`WrappedTracer`**：持有 `telemetrySettings` 与那个 `DefaultTracer`；
3. **`NoopTracer`**：仅在整条链落空时使用（不参与嵌套）。

**「默认实现」与「包装」分开是有意的**：`DefaultTracer` 不知道设置（采样开关之类），`WrappedTracer` 负责读设置、决定要不要把调用转下去。于是同一份 `DefaultTracer` 能被不同设置复用。


`createDefaultTracer` 与 `createWrappedTracer` 都是 `private`——**外部无法直接调它们**，只能经由那条 `Optional` 链。唯一的扩展点是 `protected` 的 `createTracerContextStorage`。

再看 `NoopTracerFactory` 与 `NoopMetricsRegistryFactory`：**它们的 `close()` 是空体**，因为空实现没有任何资源要收尾——**而 `TracerFactory.close()` 有内容**，因为它持有的是真追踪器。两个同名方法在同一层上「一个有内容一个空」正好说明了空实现的含义。
## 一次操作里数据怎么变

设节点启动、装了追踪遥测。构造 `TracerFactory`：第一步 `telemetry` 有值，`getTracingTelemetry()` 返回一个 `TracingTelemetry`；第二步调 `createDefaultTracer`——它先调 `createTracerContextStorage` 建一个基于线程上下文的存储，再 `new DefaultTracer(tracingTelemetry, storage)`；第三步 `createWrappedTracer` 用 `telemetrySettings` 把它包进 `WrappedTracer`。**三次 `map` 都执行，`orElse` 不触发**。

`getTracer()` 返回那个 `WrappedTracer`。之后每次追踪调用都经过它——**它根据设置决定转不转下去**。

设没装遥测：`telemetry` 是 `Optional.empty()`。三次 `map` **一次都不执行**，`orElse` 返回 `NoopTracer.INSTANCE`。`getTracer()` 返回空实现，调用方照常调用——**它们的所有操作都是空操作**。

`close()` 时：`tracer.close()` 若抛 `IOException`，被 `catch`、打一条 `warn`、正常返回。**于是节点退出不会因为「关追踪器失败」而中断**。

再看 `ShardLock`：两个线程同时调 `close()`。第一个的 `compareAndSet(false, true)` 成功、执行 `closeInternal()`；第二个的 `compareAndSet` 返回 `false`、什么都不做。**`closeInternal` 只被调一次**——这正是这条 `final` 设计要保证的。


第六个场景是「`orElse` 不触发但追踪器是包装过的」：`getTracer()` 返回的是 `WrappedTracer` 而不是 `DefaultTracer`。**调用方看不出差别**（都是 `Tracer`），但每次追踪调用都要先经过包装这一层。

这条「多一层」的代价换来的是「设置可以在包装层读」——**`DefaultTracer` 不必知道自己被什么设置包着**。

第七个场景是「`telemetry` 有值但 `getTracingTelemetry()` 返回 `null`」：第一步 `map` 得 `Optional.empty()`，后面两步都跳过。**于是「有遥测对象但没有追踪可用」也落到空实现**——这与「完全没有遥测」走同一条路。

第八个场景是「`close()` 被调两次」：`TracerFactory.close()` 没有防重复——它第二次还会再调 `tracer.close()`。**这条「只关一次」的保护没有在追踪工厂上做，而是在 `ShardLock` 上做了。**

第九个场景是「`ShardLock` 的两个线程同时关闭」：这是那段 `compareAndSet` 存在的意义。**若改用普通的 `if (!closed)` 再赋值，两个线程可能同时通过判断**，于是 `closeInternal` 被调两次。

`AtomicBoolean` 的那一次 `compareAndSet(false, true)` 是**一个不可分割的读改写**——它让「检查」与「置位」合为一步。**这正是「先检查再行动」的并发写法最容易出错的地方。**

第十个场景是「`getPid()` 被调很多次」：它每次都调 `ProcessHandle.current().pid()`，**没有缓存**。这条选择让结果永远新鲜——代价是每次多一次 JDK 调用。
## 关键取舍

- **`Optional` 映射链建追踪器。** 写法紧凑、短路自然；代价是失败原因被抹平。
- **兜底用单例空实现。** 调用方不必判空；代价是「没装」与「建失败」不可区分。
- **追踪器在构造时建好、之后不变。** `getTracer()` 零成本；代价是无法运行期切换。
- **`createTracerContextStorage` 设为 `protected`。** 子类能只换存储；代价是这层可覆写性成了公开契约。
- **`close()` 吞 `IOException` 打 `warn`。** 关闭路径不抛；代价是关闭失败只留在日志里。
- **`ShardLock.close` 设为 `final`。** 「只关一次」由基类保证；代价是子类不能自定义关闭时序。
- **`setDetails` 默认空体。** 子类可选钩子；代价是默认不做任何事。


七条取舍的共同背景是**这是 BOM 层以下的类，很多它依赖的东西是可选的**。于是「可选」这件事要用一种不打扰调用者的方式表达——`Optional` 链与单例空实现就是那种方式。
## 边界与常见误解

- **`Optional` 链上的失败没有日志。** 「没装遥测」与「建追踪器出错」得到同一个空实现。
- **空实现是单例。** 它们没有状态，比较靠引用。
- **`createTracerContextStorage` 是 `protected` 钩子。** 子类可替换上下文存储。
- **`close()` 吞 `IOException`。** 只留一条 `warn`，不向上抛。
- **`ShardLock.close()` 是 `final`。** 「只关一次」由基类保证，子类写 `closeInternal`。
- **`setDetails` 默认不做任何事。** 它是一个可选钩子。
- **`NoopXxxFactory.close()` 是空体。** 它们没有要收尾的资源。

- **空追踪器是单例且零分配。** 任何两处拿到的都是同一个对象。
- **`WrappedTracer` 是最终返回的那一层。** 调用方看不出它是包装过的。
- **「有遥测但没追踪」也走空实现这条路。** `getTracingTelemetry()` 返回空就短路。
- **`TracerFactory.close()` 不防重复调用。** 「只关一次」保护只做在 `ShardLock` 上。
- **`compareAndSet(false, true)` 是原子的一步。** 「检查」与「置位」不可分开。
- **`ShardLock` 是公开扩展点。** 第三方可继承并实现 `closeInternal`。
- **`JvmPid` 是包级类。** 不被当作对外接口。
- **`NoopXxxFactory.close()` 空而 `TracerFactory.close()` 有内容。** 空实现的含义正在此处。
- **`setDetails` 只在获取失败时的异常里被显示。** 它本身默认什么都不做。
- **`getPid()` 每次都调 JDK，不缓存。** 结果总新鲜，代价是多一次调用。
- **`ShardLock.setDetails` 的调用约束只写在文档里。** 代码不检查。
- **`NoopTracer.INSTANCE` 是常量字段。** 它不经过 `getTracer()` 的分配路径。
- **`createDefaultTracer` 与 `createWrappedTracer` 是 `private`。** 外部只能经由那条链建追踪器。
- **`ShardLock.toString()` 显示分片号。** 它是异常的常见附加上下文。
- **`TracerFactory` 只声明 `implements Closeable`。** 关闭方法不抛受检异常。
## 源码落点

- [三步映射与兜底](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/telemetry/tracing/TracerFactory.java#L64-L68)：`telemetry.map(...).map(...).map(...).orElse(NoopTracer.INSTANCE)` 的完整链。
- [构造时建好、之后不变](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/telemetry/tracing/TracerFactory.java#L35-L45)：`tracer` 字段在构造器里一次赋值、`getTracer()` 直接返回。
- [关闭吞 `IOException`](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/telemetry/tracing/TracerFactory.java#L52-L57)：`try { tracer.close(); } catch (IOException e) { logger.warn(...); }`。
- [唯一一处 `protected` 钩子](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/telemetry/tracing/TracerFactory.java#L59-L62)：`createTracerContextStorage` 返回 `ThreadContextBasedTracerContextStorage`。
- [空追踪工厂的两个方法](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/telemetry/tracing/NoopTracerFactory.java#L27-L36)：`getTracer` 返回单例、`close()` 空体。
- [空指标工厂的同形](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/telemetry/metrics/NoopMetricsRegistryFactory.java#L27-L36)：`NoopMetricsRegistry.INSTANCE` 与空 `close()`。
- [只关一次的原子闸门](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/env/ShardLock.java#L40-L60)：`closed` 的 `AtomicBoolean`、`final close()` 的 `compareAndSet(false, true)`、`abstract closeInternal()` 与空体 `setDetails`。
- [一行转发的进程号](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/monitor/jvm/JvmPid.java#L41-L45)：包级类与 `ProcessHandle.current().pid()`。

## 参考

- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)：`server/src/main/java/org/opensearch/` 下 `telemetry/tracing/TracerFactory.java`、`telemetry/metrics/NoopMetricsRegistryFactory.java`、`env/ShardLock.java`、`monitor/jvm/JvmPid.java`，本页所有符号的出处。
- [Java `Optional` 的文档](https://docs.oracle.com/en/java/javase/17/docs/api/java.base/java/util/Optional.html)：本页只用它确认「映射函数返回 `null` 时结果是 `empty`」这条语义。

## 与主核 / AI 的关系

这是「用一个可选链建出对象、落空时用单例空实现兜底」的一组做法：三步可能短路的 `map`、一个进程唯一的空对象、以及把「只关一次」收进基类的 `final close`。需要记住的三条边界是——映射链上的失败没有日志、空实现让「没装」与「建失败」不可区分、以及 `ShardLock.close` 是 `final` 所以子类只能写 `closeInternal`。把第一条当成「失败会被记录」，会在排查「为什么没有追踪数据」时发现日志里什么都没有。

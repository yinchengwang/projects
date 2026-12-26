---
project: opensearch
feature: stream-limiter-pause-and-priority-levels
title: "把每批字节攒起来、够了门槛再向限速器问一次：暂停的纳秒数大于零才通知外面；以及一个六级的优先级枚举，顺序来自常量声明的次序"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/common/StreamLimiter.java
    symbols: [StreamLimiter, maybePause, Listener, onPause, rateLimiterSupplier, bytesSinceLastRateLimit, getMinPauseCheckBytes, pause]
  - path: server/src/main/java/org/opensearch/common/Priority.java
    symbols: [Priority, IMMEDIATE, URGENT, HIGH, NORMAL, LOW, LANGUID, readFrom, writeTo, fromByte, after, sameOrAfter, value, PublicApi]
  - path: server/src/main/java/org/opensearch/common/StreamContext.java
    symbols: [StreamContext, provideStream, partSize, lastPartSize, numberOfParts, getNumberOfParts, apply]
  - path: server/src/main/java/org/opensearch/common/AsyncBiFunction.java
    symbols: [AsyncBiFunction, apply, ActionListener]
---

# 把每批字节攒起来、够了门槛再向限速器问一次：暂停的纳秒数大于零才通知外面；以及一个六级的优先级枚举，顺序来自常量声明的次序

## 先讲个场景

从一个流里搬数据，搬得太快会把存储端压垮。**要限速**——但每搬一小批就问一次「该停多久」太贵，于是**把字节攒起来、够一个门槛再问**。

另一个场景：调度里的任务有先后。**一个六级优先级枚举**，它在序列化里只占一个字节。


第二层麻烦在**「谁先谁后」要有一个定数**：任务的优先级要能存、还要能比较——**于是它被做成一个带字节值的六级枚举**。

再补一句：这三处共用一个「把参数交给别人决定」的思路。

还有一处：`Priority` 带 `@PublicApi(since = "1.0.0")`——**它是从 1.0.0 起就公开的那个**。

这两件事被放进同一个包里：一个管**流搬太快**，一个管**任务排先后**。

两个问题各有一个小类回答——**一个问「该停多久」，一个问「谁先跑」**。

还有一个「分包取流」的小类也在这里——**它按包号算位置与大小**。
## 一句话职责

`StreamLimiter.maybePause(bytes)` 把字节累加到一个计数、取一个限速器（可能为空）、计数够门槛就调 `rateLimiter.pause(累计数)`、把计数清零、若停得大于零就通知 `Listener.onPause(nanos)`。`Priority` 是一个六常量的枚举，带 `fromByte`/`writeTo`/`readFrom` 三个序列化函数与 `after`/`sameOrAfter` 两个比较。

## 机制是什么

### 门槛与累计：为什么不在每批上都算

```
bytesSinceLastRateLimit += bytes;
final RateLimiter rateLimiter = rateLimiterSupplier.get();
if (rateLimiter != null) {
    if (bytesSinceLastRateLimit >= rateLimiter.getMinPauseCheckBytes()) {
        long pause = rateLimiter.pause(bytesSinceLastRateLimit);
        bytesSinceLastRateLimit = 0;
        if (pause > 0) { listener.onPause(pause); }
    }
}
```

**四层嵌套**：先加数 → 取限速器 → 判空 → 判门槛 → 算暂停 → 清零 → 判大于零 → 通知。

**`getMinPauseCheckBytes()` 是 Lucene `RateLimiter` 给的一个「最小检查量」**——**累计超过它才值得算一次暂停**。**这条让「每批都问」变成「够量才问」。**

**那条 `rateLimiterSupplier.get()` 是一个 `Supplier<RateLimiter>`**——**用供货者而不是直接持有一个限速器**：于是限速器可以晚一点才有（或这一处根本没有）。**`null` 那一支说明「没有限速器」是合法状态**。

**`bytesSinceLastRateLimit = 0` 在 `pause(...)` 之后**——**于是这次累计的字节已经被「结算」了**，下一轮从零开始。**这条清零在「通知」之前、但不在「暂停」之前。**

### 把「停多久」的决定交给限速器

**`rateLimiter.pause(累计数)` 返回一个纳秒数**——**这个数就是「按你的速率，这些字节要让对方停多久」**。`StreamLimiter` 自己不决定停多久，只是把它交回给限速器。

**而 `if (pause > 0)` 这条**：**停零秒不算暂停**——于是不通知。**这条让「被记为暂停」只发生在真有等待的时候。**

### 优先级枚举：六个常量各带一个字节

```
IMMEDIATE((byte) 0), URGENT((byte) 1), HIGH((byte) 2),
NORMAL((byte) 3), LOW((byte) 4), LANGUID((byte) 5);
```

**每个常量后面括号里的那个 `(byte)` 是构造器参数**——枚举构造器 `Priority(byte value)` 把那个字节存到 `private final byte value`。

**三个序列化函数**：`readFrom(StreamInput)` 读一个字节 → `fromByte`；`writeTo(priority, StreamOutput)` 写那个字节；`fromByte` 用一个 `switch` 把 `0..5` 变成常量、**别的值抛 `IllegalArgumentException`**（消息里带那个数）。

**那条 switch 与枚举常量的顺序对应**——**若两者不一致，序列化就错位。** 而枚举常量名字后面的值独自成一份映射——**有两条平行的序号**（声明次序与 `value` 字段）。

<figure class="wiki-viz" data-viz="opensearch-f41-stream-limiter-pause" data-kind="flow-chart" data-title="每来一批字节就加数，攒够了才去暂停"></figure>

<figure class="wiki-viz" data-viz="opensearch-f41-priority-levels" data-kind="layer-graph" data-title="六个优先级：一个字节、两条比较"></figure>

### 那两条比较靠声明次序

```
public boolean after(Priority p) { return this.compareTo(p) > 0; }
public boolean sameOrAfter(Priority p) { return this.compareTo(p) >= 0; }
```

**枚举的 `compareTo` 比的是声明次序**（ordinal）。于是 `URGENT.after(IMMEDIATE)` 为真——**因为 `URGENT` 声明在 `IMMEDIATE` 之后**。

**而 `value` 字段的次序也是 0 到 5**——于是两者此刻一致。**但 `after`/`sameOrAfter` 用的是 `compareTo`（声明次序），不是 `value`**。

**这两条注释里的例子**：「`Priority.URGENT.after(Priority.IMMEDIATE)` returns `true`」「`Priority.URGENT.sameOrAfter(Priority.IMMEDIATE)` returns `true`」。**「after」意思是「跑在……之后」——所以 `URGENT` 晚于 `IMMEDIATE`。**


把这两层放在一起看，这一页的主题是**「把一个判断参数化到一个对象里」**：`StreamLimiter` 自己不设速率、只问供货者；`Priority` 的「先后」靠声明次序。

`Listener` 的方法参数是 `long nanos`——**纳秒**，不是毫秒也不是秒。

`StreamContext` 的文档说那个供货函数在「called with the partNumber, partSize and position」——**三个参数**。

而「攒字节」那条让 `StreamLimiter` **这个类不带速率**——它只是把「问谁」与「问什么」转给那两样依赖。

而 `Priority` 的「先后」来自声明次序——**这要求改枚举顺序时要小心、因为 `after` 与序列化都跟着它**。

还有一个细节：`StreamLimiter` 的类注释只一句「limits the transfer of bytes」——**没有更多说明**。
## 数据结构长什么样

### 三个类的字段对照

| 类型 | 字段 | 说明 |
|---|---|---|
| `StreamLimiter` | `Supplier<RateLimiter>` | 限速器的供货者（可为空） |
| | `Listener` | 暂停时的回调 |
| | `int bytesSinceLastRateLimit` | 累计未结算的字节 |
| `Priority` | `byte value` | 序列化用的一字节 |
| `StreamContext` | `streamSupplier` 等四字段 | 分包取流 |

**`StreamContext` 的四个字段**：一个「三分函数」`CheckedTriFunction<Integer, Long, Long, InputStreamContainer, IOException>` + `partSize`、`lastPartSize`、`numberOfParts`。**那个泛型列表的最后两个是容器类型与异常类型**。

### `StreamContext` 的分包位置与大小

```
long position = partSize * partNumber;
long size = (partNumber == numberOfParts - 1) ? lastPartSize : partSize;
return streamSupplier.apply(partNumber, size, position);
```

**位置是「每包大小 × 包号」**——于是第 0 包的位置是 0、第 1 包是 `partSize`。**而大小只有最后一包特判成 `lastPartSize`**。

**这条「位置总用 `partSize` 乘、大小最后一包例外」意味着最后一包可能比前面短或长**——**但它前面的那些包都是 `partSize`**。

### `StreamContext` 的拷贝构造器给子类用

```
protected StreamContext(StreamContext streamContext) { ... 四个字段照抄 ... }
```

**它是 `protected`**——**给「继承它并改写行为」的子类用的**（注释写「Copy constructor for overriding class」）。于是那个私有字段的复制只有子类能做。


### 三个类都在 `org.opensearch.common` 包里

它们分属三个文件：`StreamLimiter.java`、`Priority.java`、`StreamContext.java`，另一个 `AsyncBiFunction.java` 是第四个。**四者互不依赖**——它们是同一包里并列的四种小工具。

**`StreamLimiter` 与 `StreamContext` 都与「流」有关**：一个限速、一个分包。**`Priority` 与 `AsyncBiFunction` 与调度有关**：一个排先后、一个异步回调。

### `StreamLimiter` 的那个计数是 `int`

`bytesSinceLastRateLimit` 是一个 `int`——**不是 `long`**。**于是累计到一个超过 `int` 上限时它会溢出（二十亿字节）。** 那是个可能不会到的地方、但值得记下。

### `Priority` 的 `PublicApi` 注解

枚举上有一个 `@PublicApi(since = "1.0.0")`——**说明这个类型从 1.0.0 起就是公开 API**。它带一个 `since` 字符串。

`StreamContext` 的分数与大小都是 `long` 而包号是 `int`——**位置能很大、包号不必**。

`StreamContext` 的四个字段里两个是 `long`、一个是 `int`、一个是函数——**只有那一个函数类型是泛型**。

`StreamLimiter` 的成员只有那一个 `int` 计数是可变的——它另外两个字段（供货者与监听者）都是 `final`。

`StreamLimiter.Listener` 是那个嵌套接口——**外部要传一个 `StreamLimiter.Listener`**。

### `Priority` 的两个序号要一致

**声明次序**（`ordinal`）与 **`value` 字段**是两个序号。**当前它们一致（0 到 5）**，但代码里没有任何东西保证这一点——`fromByte` 的 switch 与枚举常量的排列是手动对齐的。

**`StreamContext` 是给插件供货流的入口**——一个函数加上三个数字。

以及 `Priority` 那个 `value` 字段是 `private final` 的——**外部读不到它、只能经 `writeTo` 写出**。

一个计数、两个 `final` 字段，是 `StreamLimiter` 的全部。

**`StreamLimiter` 没有「速率」这个字段**——速率在 Lucene 的限速器里。

`StreamLimiter` 两个依赖与一个计数，仅此而已。

**一个计数、两样依赖**。
## 怎么实现的

### `Listener` 是一个只有一个方法的嵌套接口

```
public interface Listener { void onPause(long nanos); }
```

**它在 `StreamLimiter` 里**（嵌套）——**于是调用方只看到 `StreamLimiter.Listener`**。方法带一个 `long nanos`——**暂停的纳秒数**。

**`@opensearch.internal`** 标在两个类上——**一条注解说明它们是内部 API**。

### `AsyncBiFunction` 是一个带监听者的三元「函数」

```
public interface AsyncBiFunction<T, U, C> {
    void apply(T t, U u, ActionListener<C> listener);
}
```

**它不是一个「返回 `C` 的函数」而是一个「接受两个参数与一个监听者、返回空」的接口**。**「异步」体现在那个 `ActionListener` 参数**——结果通过它回推、不是通过返回值。

**于是这个接口与 `java.util.function.BiFunction` 的关系只是名字**；**不同之处有三**：多一个监听者参数、返回 `void`、泛型三个。


`StreamContext` 的文档说它能「supply streams to vendor plugins」——**是给第三方插件用的一个入口**。

`AsyncBiFunction` 的泛型三个参数是 `<T, U, C>`——**两个入参类型与一个结果类型**。

`AsyncBiFunction` 没有 `throws`——**那个接口的方法不声明受检异常**（异步的错误走监听者那边）。

`AsyncBiFunction` 那个文件还带着两段许可证头（一份 Apache 的、一份「Modifications Copyright OpenSearch Contributors」）——**这是从 Elasticsearch 那版分出来时带的**。

`StreamContext` 的 `provideStream` 有一句「It is the responsibility of caller to ensure that stream is properly closed after consumption otherwise it can leak resources」——**关闭的责任在调用方**。

那个 `bytesSinceLastRateLimit` 的判定是 `>=` 而不是 `>`——**恰好等于门槛也算够了**。
## 一次操作里数据怎么变

设阈值 `getMinPauseCheckBytes()` 是 `1024`、当前累计 `0`。第一批 600 字节：`+= 600`、取限速器、600 < 1024 → **不暂停、计数留下 600**。第二批 600：累计 1200 ≥ 1024 → 调 `pause(1200)`、得到一个纳秒数（比如 300000）、**计数归零**、300000 > 0 → 通知监听者 `onPause(300000)`。

若 `rateLimiterSupplier.get()` 返回 `null`：**什么都不做、也不清零**——于是那个计数继续累加。

若 `pause` 返回 0：计数照样归零、但不通知。**「不通知」与「没参与」的区别在于：计数归零了。**

再看 `StreamContext.provideStream(1)`：位置 `partSize × 1`，大小 `partSize`（若第 1 包不是最后一包）→ 交给 `streamSupplier.apply(1, partSize, partSize)`。

再看 `Priority.fromByte(3)` → `NORMAL`；`fromByte(9)` → 抛 `IllegalArgumentException("can't find priority for [9]")`。


第六条是「没限速器那次之后又有了限速器」：上一次跳过时**没有清零**——于是累计数是旧的，下一次比较时会带上它。**这可能让下一次更早到门槛。**

第七条是「阈值是 0」：`getMinPauseCheckBytes()` 返回 0——**任何正数都 ≥ 0**，于是每次都去算暂停。

第八条是「`Priority` 的 `writeTo` 再 `readFrom`」：写那个 `value`、读回同一个数 → `fromByte` 得同一个常量。**往返成立。**

第九条是「`value` 为 2」：`fromByte(2)` → `HIGH`。**2 与声明次序的 2 对应。**

第十条是「用 `sameOrAfter` 比较同一个」：`compareTo` 得 0、`>= 0` 成立 → 真。**同优先级算「不早于」。**

第十一条是「`Priority.after` 传空」：`this.compareTo(null)` 会抛 `NullPointerException`——**这里没有判空**。

第十二条是「`fromByte` 收到 -1」：`switch` 匹配不到 → 抛异常、消息里带 `-1`。**负数也是非法值。**

第十三条是「`provideStream` 拿到最后一包号」：`partNumber == numberOfParts - 1` → 大小取 `lastPartSize`。

第十四条是「`provideStream` 的包号越界」：**这个方法不检查包号范围**——它只做乘法与那个比较。**越界的包号会把位置算到文件之外。**

第十五条是「`getNumberOfParts` 返回 1」：`provideStream(0)` 时 `0 == 1 - 1` → 大小取 `lastPartSize`。**单包场景下那个大小就是整个流。**

第十六条是「`Priority.fromByte` 收 0」→ `IMMEDIATE`。**0 是最急的那个。**

第十七条是「`LANGUID` 是 5」：声明在最后、值也最大 → `after` 对任何别的优先级都为真。**它排在最后。**

第十八条是「累计恰好到门槛」：`>=` 成立 → 调 `pause`。**「恰好等于」也算够了。**

第十九条是「`Priority` 的 `ordinal` 与 `value` 不一致」：**当前代码里没有这样的常量**——但两者是两份独立的数，改一处、忘一处就会错。

第二十条是「`StreamLimiter` 的 `maybePause` 收到 0 字节」：计数不变、门槛若已到仍会问一次 `pause`——**于是「0 字节」也能触发一次判断。**
## 关键取舍

- **攒字节、够门槛再问。** 少调一次限速器；代价是暂停会迟一点。
- **用 `Supplier` 而不是直接持有限速器。** 可以没有；代价是每次都要调 `get()` 并判空。
- **没有限速器就不清零。** 简单；代价是若有后来又有了、累计数可能是旧的。
- **`pause>0` 才通知。** 只记真正的等待；代价是「通知」与「清零」不同步发生。
- **`Listener` 是用 `long nanos` 的接口。** 简单；代价是调用方要自己解释单位。
- **优先级用 `byte` 序列化。** 省空间；代价是六值用完就得改类型。
- **`after`/`sameOrAfter` 用 `compareTo`。** 复用枚举的次序；代价是「声明次序」成了语义本身。
- **`StreamContext` 的拷贝构造器 `protected`。** 只有子类用；代价是外部复制要多写一行。


八条取舍的共同背景是**这是一批给插件与内部调用的小工具**：每个都小、只做一件事。**而 `@opensearch.internal` 那条注记说明它们不是给外部用户的稳定 API。**

另有一条：**`Priority` 是 `@PublicApi` 而其余三个是 `@opensearch.internal`**——同一个包里两者的稳定性承诺不同。

还有一条：`StreamContext` 的四个字段都是 `final`——**构造之后不变**。
## 边界与常见误解

- **`rateLimiterSupplier.get()` 为 `null` 时不清零。** 只跳过。
- **`pause` 返回 0 时计数仍清零。** 只是不通知。
- **清零在 `pause` 之后。** 于是累计数已交给它。
- **`after` 用 `compareTo`（声明次序）。** 不是 `value` 字段。
- **`fromByte` 对 0..5 之外的值抛异常。** 不是返回默认。
- **`StreamContext` 最后一包的大小是 `lastPartSize`。** 不是 `partSize`。
- **`AsyncBiFunction` 有三个类型参数、返回 `void`。** 结果经 `ActionListener` 回推。

- **跳过时不清零。** 之后若有限速器、累计数仍带着。
- **阈值 0 时每次都触发。** 任何正数都 ≥ 0。
- **同优先级 `sameOrAfter` 为真。** `>= 0`。
- **`writeTo` 与 `readFrom` 往返成立。** 一个字节。
- **`after(null)` 会 NPE。** 没有判空。
- **`fromByte(-1)` 抛异常。** 只有 0..5 合法。
- **`provideStream` 不检查包号越界。** 只算位置与大小。
- **最后一包大小是 `lastPartSize`。** 靠一个比较。
- **单包时大小取 `lastPartSize`。** 因为 0 就是最后那一包。
- **`StreamLimiter` 两个字段是 `final`。** 只有计数会变。
- **`IMMEDIATE` 的值是 0。** 最小那个。
- **`LANGUID` 的值是 5、声明最后。** 排在最后。
- **累计恰好到门槛就触发。** `>=` 不是 `>`。
- **`Priority` 的两个序号要手动对齐。** 没有东西保证。
- **收到 0 字节也能触发 `pause`。** 只要门槛已到。
- **`Priority` 的 `value` 是私有的。** 只能经 `writeTo` 写出。
- **`StreamContext` 的四个字段都是 `final`。** 构造后不变。
- **`StreamLimiter` 没有「速率」这个字段。** 它在那个 Lucene 限速器里。
- **`StreamContext` 只给位置与大小，不检查越界。**
## 源码落点

- [`maybePause` 的四层与清零](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/common/StreamLimiter.java#L35-L52)：`bytesSinceLastRateLimit += bytes`、`rateLimiterSupplier.get()` 判空、`getMinPauseCheckBytes()` 的门槛、`pause = rateLimiter.pause(...)`、`= 0`、`if (pause > 0) listener.onPause(pause)`。
- [`StreamLimiter` 的字段与 `Listener`](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/common/StreamLimiter.java#L19-L33)：`Supplier<RateLimiter>`、`Listener listener`、`int bytesSinceLastRateLimit`、`void onPause(long nanos)`。
- [`Priority` 六个常量与三个序列化函数](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/common/Priority.java#L35-L74)：`(byte) 0` 到 `(byte) 5`、`readFrom`/`writeTo`/`fromByte` 与那个 `IllegalArgumentException` 消息。
- [`after` 与 `sameOrAfter`](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/common/Priority.java#L76-L90)：`this.compareTo(p) > 0` 与 `>= 0` 以及两段带例子的注释。
- [`StreamContext.provideStream` 的位置与大小](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/common/StreamContext.java#L55-L66)：`partSize * partNumber`、最后一包特判、`streamSupplier.apply(partNumber, size, position)`。
- [`StreamContext` 的拷贝构造器](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/common/StreamContext.java#L32-L45)：`protected StreamContext(StreamContext streamContext)` 四个字段照抄。
- [`AsyncBiFunction` 的三元形态](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/common/AsyncBiFunction.java#L31-L39)：`void apply(T t, U u, ActionListener<C> listener);`。

## 参考

- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)：`server/src/main/java/org/opensearch/common/StreamLimiter.java` 等四个文件，本页所有符号的出处。
- [Java 枚举文档](https://docs.oracle.com/en/java/javase/17/docs/api/java.base/java/lang/Enum.html)：本页只用它确认「`compareTo` 比较的是枚举常量的声明次序」这条语义。

## 与主核 / AI 的关系

这是「把限速做成一个攒够再问的小对象」的做法：累计字节、够门槛才调限速器、清零、只有真暂停才通知；旁边一个六级优先级枚举只占一个字节。需要记住的三条边界是——`pause` 返回零仍会清零计数、`after` 比较的是声明次序而不是那个 `value` 字段、以及 `fromByte` 对 0..5 之外的值是抛异常。把第一条当成「没暂停就什么都没变」，会在那个计数上得到一个不同步的状态。

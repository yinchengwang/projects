---
project: solr
feature: shard-handler-abstract-and-replica-source
title: "分片处理器的那张抽象：五个方法（准备、提交、取回两种、取消、拿工厂）与一个静态的参数改写；以及一个只有三个方法的「副本来源」接口背后的坐标约定"
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/handler/component/ShardHandler.java
    symbols: [ShardHandler, prepDistributed, submit, takeCompletedIncludingErrors, takeCompletedOrError, cancelAll, getShardHandlerFactory, setShardAttributesToParams, ShardRequest, ShardResponse, ModifiableSolrParams, ShardParams, CommonParams, DISTRIB, INDENT, ResponseBuilder]
  - path: solr/core/src/java/org/apache/solr/handler/component/ReplicaSource.java
    symbols: [ReplicaSource, getSliceNames, getReplicasBySlice, getSliceCount]
---

# 分片处理器的那张抽象：五个方法（准备、提交、取回两种、取消、拿工厂）与一个静态的参数改写；以及一个只有三个方法的「副本来源」接口背后的坐标约定

## 先讲个场景

一个查询要分发给若干分片、再从这些分片收回答。**「怎么发、怎么收」是策略、不是流程**——**于是有一张抽象。

而「哪些分片、各自有哪些副本」是另一个问题。**那个问题交给一个只有三个方法的接口。


第二层麻烦是**「这台分片有多个副本、发给哪一个」**：得先知道有哪些。

**一个查怎么发、发给谁。**

**一句话：怎么发收、发给谁。**

**下面按两张抽象分开讲。**

**两张抽象各自很小。**

**下面按方法逐个看，并指出源码里那条自问「这个抽象是否名不副实」的 TODO。**

**两者都很小。**

**一个查、一个片表——下面按方法逐个看。**

**下面正题。**

**这两张抽象都在同一个包 `org.apache.solr.handler.component` 里，且都很短：一个是 78 行的抽象类、一个是 35 行的接口。**

**这两张抽象一个面向「发」、一个面向「表」。**

**两者各只看一个方面——一个管「怎么发收」、一个管「发给谁」。**
## 一句话职责

`ShardHandler` 是一个抽象类：`prepDistributed`、`submit`、`takeCompletedIncludingErrors`、`takeCompletedOrError`、`cancelAll`、`getShardHandlerFactory` 六个抽象方法，外加一个静态的 `setShardAttributesToParams`。`ReplicaSource` 是包内可见接口：三个方法（片名列表、按序号取副本、片数）。

## 机制是什么

### `ShardHandler` 的六个抽象方法

| 方法 | 参数 / 返回 | 注释里的要点 |
|---|---|---|
| `prepDistributed(rb)` | `ResponseBuilder` | 「准备」——引导出它需要的数据结构 |
| `submit(sreq, shard, params)` | 三个参数 | 可能异步；调用方**必须**去取完成情况 |
| `takeCompletedIncludingErrors()` | → `ShardResponse` | 取「上一次结果」、遇错也不提前返回 |
| `takeCompletedOrError()` | → `ShardResponse` | 取「上一次结果」或遇错立刻返回 |
| `cancelAll()` | — | 取消所有未完成请求 |
| `getShardHandlerFactory()` | → `ShardHandlerFactory` | 拿工厂 |

**「取回」有两个**——**一个「遇错不提前返回」、一个「遇错立刻返回」。** **两个都返回一个 `ShardResponse`**——**于是「把错误也当一种响应拿回来」与「拿不到就提前交回」是两条路。

**而 `submit` 的注释点明「它可能异步」**——**于是 `submit` 返回不代表请求已发出、更不代表有结果。** **调用方必须调那两个 `take...` 之一去取。** **而注释又说「调用方有责任保证在 submit 之前不能调它们」**——**这条是前置条件、不是运行时检查。

**类注释里有一句更重要的**：**「每个分布式请求各建一个新实例、且不要假定它是线程安全的」。** **于是这个抽象不是共享的、是「一次请求一个」。

### `submit` 的 `shard` 参数是「竖线分隔的多个 URL」

**注释的原文给了一个例子**：`"http://solr1:8983/solr/foo1|http://solr2:7574/solr/foo2"`——**一个分片的多个副本用竖线拼成一个字符串。**

**于是「一个分片的若干副本」在 `submit` 这一层是一个字符串**——**「用哪个副本」由那个字符串里选（或按策略选）。** **这条与下面 `ReplicaSource` 的「按片号取列表」是同一件事的两种表示。

### 一个 `TODO` 直接质疑接口本身

`takeCompletedOrError` 上面那条注释**先是一段注释、再是一个 `TODO`**：

**「这个方法难道不该收一个 `ShardRequest` 吗？`ShardHandler` 似乎并不真的区分不同的 `ShardRequest` 对象、那它宣称的『与某个 `ShardRequest` 相关』是什么意思？」**

**这条 `TODO` 是源码里一条诚实的「这里名不副实」。** **注释说「Returns a ShardResponse of the last response correlated with a ShardRequest」——但它没有参数指明是哪一个 `ShardRequest`**——**于是「与那个相关」的「那个」只能从上下文里知道。

**这条与 `submit`「可能异步」合起来看**：**一个实例里悬着若干请求、取回时不指明要哪一个**——**于是「一次取回拿到的是哪个」是实现的约定。**

<figure class="wiki-viz" data-viz="solr-f33-shard-request-param-rewrite" data-kind="flow-chart" data-title="一个子请求的参数怎么被改"></figure>

<figure class="wiki-viz" data-viz="solr-f33-replica-source-three-methods" data-kind="matrix-grid" data-title="两张表：名字与副本，按号取"></figure>

### 静态方法 `setShardAttributesToParams` 的五行

```
params.remove(ShardParams.SHARDS);
params.set(DISTRIB, Boolean.FALSE.toString());
params.remove(INDENT);
params.remove(CommonParams.HEADER_ECHO_PARAMS);
params.set(ShardParams.IS_SHARD, true);
params.set(ShardParams.SHARDS_PURPOSE, purpose);
params.set(CommonParams.OMIT_HEADER, false);
```

**七行（第一行还有一句注释「不是顶层请求」）。四步语义**：

| 步 | 动作 | 说明 |
|---|---|---|
| 删 | `SHARDS`、`INDENT`、`HEADER_ECHO_PARAMS` | 三样顶层才要的东西 |
| 设假 | `DISTRIB = false` | 这个请求不再分发 |
| 设真 | `IS_SHARD = true` | 它是分片请求 |
| 写用途 | `SHARDS_PURPOSE = purpose` | 调用方传的整数 |
| 设假 | `OMIT_HEADER = false` | 别省头 |

**「删三样、设三样、再改一样」**——**七行里三件是「删」、四件是「设」。**

**「`HEADER_ECHO_PARAMS` 被删」与「`OMIT_HEADER` 设为假」是两个不同的参数**——**名字相近、方向相反**——**这条最容易读混。

**那个 `purpose` 是一个 `int`**——**由调用方传进来、这个方法不解释它。** **于是「这个子请求是干嘛用的」是调用方定的、不是这个方法推断的。

**`setShardAttributesToParams(params, purpose)`** 的签名只有那两样——**于是它不碰任何别的状态、只改传进来的那个 `params`。


把这两层放在一起看，这一页的主题是**「分片请求的两张抽象」**：怎么发收、发给谁。

**`takeCompletedIncludingErrors` 与 `takeCompletedOrError` 名字里都带 `take`**——**于是它们都是「取走」语义、不是「看一眼」。**

**`ReplicaSource` 三个方法里两个返回 `List<String>`**——**于是「名字」与「副本地址」在这套接口里都是字符串。**

**那两个 `take...` 方法名里没有「与哪个相关」的参数**——**这正是那条 `TODO` 在问的。**
## 数据结构长什么样

### `ReplicaSource` 的三个方法

```
interface ReplicaSource {
  List<String> getSliceNames();
  List<String> getReplicasBySlice(int sliceNumber);
  int getSliceCount();
}
```

**三个方法**：**全部片名（一个 `List<String>`）、按片号取副本（另一个 `List<String>`）、片数（一个 `int`）。**

**「一个片号、一个片名、一份副本清单」**——**于是「片」在这套接口里有两套表示：名字与序号。**

**`getReplicasBySlice` 的注释写「0-indexed slice number」**——**于是片号从零起数。** **而 `getSliceNames()` 返回的那个列表——考察是否同序——本页只按名字与序号并存的接口确认，不断言它们一一对应。

**接口是包内可见的**（`interface ReplicaSource` 没有 `public`）——**于是它只在这个包里用。**

**也标了 `@lucene.experimental`**——**于是它是实验性的。

### `ShardHandler` 是抽象类而不是接口

**它带一个静态方法 `setShardAttributesToParams`**——**接口不能有（Java 8 之后可以，但这里显然用的是抽象类）。** **本页只确认它是 `abstract class`。

**六个抽象方法里两个取回方式并列**——**于是「怎么取回来」是策略的一部分。

### 「副本」与「片」在这两个类型里的出现方式

**`ReplicaSource` 里「副本」是一份 `List<String>`**（每个副本一个 URL 串）；**`ShardHandler.submit` 里「一个分片的副本」是一个用竖线拼起来的字符串。**

**两种表示不一样**：**前者是列表、后者是拼接串。** **于是「从接口的列表到 submit 的拼接串」这一步转换不在这个文件里。


### 两个类型各自的可见性

**`ShardHandler` 是 `public abstract class`**（对外可见、不能被直接实例化）；**`ReplicaSource` 是包内接口**（没有 `public` 修饰）。**两种可见性各对一种用途**：**前者是策略扩展点、后者只在包里用。**

### 「片」与「片号」的两套表示

`getSliceNames()` 与 `getReplicasBySlice(int)` 各用一种——**名字与序号。** **本页只确认两个方法都在、不推断那两个顺序是否一致。**

### 那个 `purpose` 参数的类型

`setShardAttributesToParams(ModifiableSolrParams params, int purpose)`——**一个 `int`。** **它被原样写进 `ShardsParams.SHARDS_PURPOSE`。** **而它是什么含义、有哪些取值，这个文件里看不到。**

### 六个抽象方法里四个没有返回值

**`prepDistributed`、`submit`、`cancelAll` 三个各返回 `void`**——**而两个 `take...` 返回 `ShardResponse`、`getShardHandlerFactory` 返回工厂。**

### 一个细节：那个 `purpose` 是 `int`

**它在注释里没说取值范围。** **于是「有哪些用途」这件事只能去别处查。**

**一个抽象类加一个包内接口。**

### 还有一条：两个 `take` 都返回 `ShardResponse`

**不是 `List<ShardResponse>`**——**于是「取一次」拿到的是一份、不是一批。**

**`take` 每次一份、不是一批。**

### 一个很短的接口

**`ReplicaSource` 三个方法里两样返回列表、一样返回整数**——**它不做任何计算、只是一份「片与副本」的视图。**

**三个方法、六个抽象方法、一个静态改写。**
## 怎么实现的

### 为什么 `prepDistributed` 要收 `ResponseBuilder`

**「准备」这一步要建它需要的追踪结构**——**而那个 `ResponseBuilder` 是整个请求的上下文（提供请求与响应状态）。** **注释说「引导出它执行或跟踪外发请求所需的数据结构」。

**于是「准备」与「提交」是分开的两步**——**先备好、再一条条提交。** **这条与「一次请求一个实例」的约定配套。

### `cancelAll` 的存在说明了什么

**有「取消全部未完成」这个方法**——**于是实现是「异步的、可能留着没完成的请求」。** **若全是同步的，取消就没有意义。** **这条与方法注释里「可能异步」互相印证。

### `getShardHandlerFactory` 为什么在处理器上

**「取回它所属的工厂」**——**于是可以从一个处理器反查到工厂。** **本页只确认这个方法存在与返回类型；它的用途（比如「再建一个同类型的新实例」是猜）不写。


`prepDistributed` 的参数名是 `rb`——**与其它方法里的 `ResponseBuilder` 缩写一致。**

**`cancelAll` 没有参数**——**于是取消的是「全部未完成」、不能只取消一个。**
## 一次操作里数据怎么变

**先** `prepDistributed(rb)`：建好它要用的结构。

**再** `submit(sreq, "http://solr1:8983/solr/foo1|http://solr2:7574/solr/foo2", params)`：**那个字符串里是同一个分片的两个副本**——发给其中一个。

**然后** 循环：`takeCompletedIncludingErrors()` 一条条取回来（**遇错也不提前返回**）——或 `takeCompletedOrError()`（**遇错立刻返回那个响应**）。

**最后** 若请求被放弃：`cancelAll()` 把未完成的取消掉。

**而参数那一面**：在把参数发给子请求之前调一次 `setShardAttributesToParams(params, purpose)`——**它把 `DISTRIB` 设假（这个请求不要再分发）、`IS_SHARD` 设真、删掉 `SHARDS` 与 `INDENT` 与 `HEADER_ECHO_PARAMS`、写进 `purpose`、并把 `OMIT_HEADER` 设假。**

**另一面**：`ReplicaSource` 的调用方拿到 `getSliceCount()` 个片——**对第 `i` 个**（零起）调 `getReplicasBySlice(i)` 得一份副本清单、`getSliceNames()` 得它的名字。


第六条是「一次 `submit` 之后立刻 `takeCompletedOrError`」：**如果那条同步、可能当场返回**——**注释没保证这一点、只说「可能异步」。**

第七条是「调用 `takeCompletedIncludingErrors` 两次」：**每次都取回「上一次结果」**——**于是取两次拿到的可能是不同请求的结果（这个接口不指明哪一个）。**

第八条是「一个请求被 `cancelAll` 取消之后仍调 `take...`」：**会拿到什么取决于实现**——**本页只看抽象、不猜。**

第九条是「`prepDistributed` 没先调就直接 `submit`」：**注释没说会怎样**——**而 `submit` 的注释只说「调之前不能调 `take...`」。**

第十条是「同一个 `params` 对象被连着改写两次」：**第二次覆盖第一次的 `purpose`**——**于是「最后一次设的用途」生效。**

第十一条是「`params` 里原本有一个 `SHARDS`」：**被删掉**——**于是「它不是顶层」这件事从参数上就看不出来了。**

第十二条是「`INDENT` 原本不存在」：**`remove` 一个不存在的参数是无害的**——**于是那三行删都是幂等的。**

第十三条是「`OMIT_HEADER` 原本是真」：**被改成假**——**于是「要头」这件事被强制。**

第十四条是「`DISTRIB` 原本为真」：**被改成假**——**于是这个子请求自身不再被分发。**

第十五条是「`IS_SHARD` 原本为假」：**被设为真**——**子请求身份被写上。**

第十六条是「`getReplicasBySlice` 传一个越界的片号」：**返回什么取决于实现**——**接口里不写。**

第十七条是「`getSliceNames` 的数量与 `getSliceCount` 不一致」：**接口不保证它们相等**——**本页只看见两者都存在。**
## 关键取舍

- **抽象类而不是接口。** 能带静态方法；代价是只能单继承。
- **两个取回方式并列。** 「遇错不提前」与「遇错即返」各有用；代价是调用方要多选一个。
- **`submit` 收一个拼接串。** 一个参数装下多个副本；代价是要解析竖线。
- **取回时不指明 `ShardRequest`。** 签名短；代价是源码里那条 `TODO` 的质疑——「它真的区分吗」。
- **一次请求一个实例、不保证线程安全。** 无锁、简单；代价是调用方不能跨请求共享。
- **参数改写集中在一个静态方法。** 一处可查；代价是它改了调用方传进来的对象。
- **`purpose` 由调用方给整数。** 对面按它分支；代价是这个整数没有在这里的类型化。
- **`ReplicaSource` 是包内接口、标实验性。** 可改；代价是外部不能实现它。


八条取舍的共同背景是**这是一层「策略」而非「流程」**：它只声明要做什么、具体怎么做由实现定。

另有一条：**`ReplicaSource` 标了 `@lucene.experimental`**——**于是这个接口的签名可能还会变。**
## 边界与常见误解

- **`ShardHandler` 不保证线程安全。** 每个分布式请求各建一个。
- **`submit` 可能异步。** 必须调 `take...` 取结果。
- **两个取回方式差在「遇错是否提前返回」。** 都返回一个 `ShardResponse`。
- **取回时没有 `ShardRequest` 参数。** 源码里有一条 `TODO` 点名这一点。
- **`HEADER_ECHO_PARAMS` 与 `OMIT_HEADER` 是两个参数。** 一个删、一个设假。
- **`ReplicaSource` 的片号从零起。** 注释写了 `0-indexed`。
- **副本在两种表示里不同形。** 列表 vs 竖线拼接串。

- **「可能异步」不等于「一定异步」。** 注释只说可能。
- **两次取回之间没有固定的对应关系。** 接口不指明哪一个。
- **取消后取回拿到什么取决于实现。** 抽象里不写。
- **`submit` 之前必须先 `prepDistributed`。** 注释里没明说会怎样。
- **两次改写以后者为准。** `purpose` 被覆盖。
- **原本的 `SHARDS` 被删掉。** 从参数上看不出是顶层。
- **删一个不存在的参数无害。** `remove` 幂等。
- **`OMIT_HEADER` 被强制设假。** 不是保留原值。
- **取一次拿到一份。** 不是一批。
- **`DISTRIB` 被强制设假。** 不再分发。
- **`IS_SHARD` 被强制写真。** 不是原值。
- **越界片号的行为取决于实现。** 接口不保证。
- **`ReplicaSource` 只做视图。** 不计算。
- **`setShardAttributesToParams` 是静态的。** 不依赖实例。
- **名字数量与片数不一定一致。** 接口不保证。
- **`setShardAttributesToParams` 是静态改写。** 不依赖实例。
## 源码落点

- [`ShardHandler` 的类注释与 `prepDistributed`](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/handler/component/ShardHandler.java#L24-L36)：`New ShardHandler instances are created for each individual distributed request`、`public abstract void prepDistributed(ResponseBuilder rb);`。
- [`submit` 的「可能异步」与那个竖线拼接串的例子](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/handler/component/ShardHandler.java#L38-L54)：`"http://solr1:8983/solr/foo1|http://solr2:7574/solr/foo2"`、`must invoke ... takeCompletedIncludingErrors() or ... takeCompletedOrError()`。
- [两个取回方法与那条 `TODO`](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/handler/component/ShardHandler.java#L56-L72)：`takeCompletedIncludingErrors` 的「won't return early」、`takeCompletedOrError` 的「immediately returns ... if there was an error」与那段 `TODO`。
- [`cancelAll` 与 `getShardHandlerFactory`](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/handler/component/ShardHandler.java#L74-L80)：`Cancels all uncompleted requests managed by this instance`。
- [`setShardAttributesToParams` 的七行](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/handler/component/ShardHandler.java#L82-L89)：四次 `remove`/`set` 的次序、`DISTRIB`、`IS_SHARD`、`SHARDS_PURPOSE`、`OMIT_HEADER`。
- [`ReplicaSource` 的三个方法与注释](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/handler/component/ReplicaSource.java#L29-L41)：`getSliceNames()`、`getReplicasBySlice(int sliceNumber)`（`0-indexed slice number`）、`getSliceCount()`、`@lucene.experimental`。

## 参考

- [Solr 源码仓库](https://github.com/apache/solr)：`solr/core/src/java/org/apache/solr/handler/component/ShardHandler.java` 与 `ReplicaSource.java`，本页所有符号的出处。
- [`ModifiableSolrParams.set` 说明](https://solr.apache.org/docs/9_0_0/solr-solrj/org/apache/solr/common/params/ModifiableSolrParams.html)：本页只用它确认「`set` 覆盖、参数对象可变」这条语义。

## 与主核 / AI 的关系

这是 Solr 分布式查询里两张相邻的抽象：一张是「怎么把请求发出去、怎么收回来」、一张是「哪些分片、各有哪些副本」。需要记住的三条边界是——`ShardHandler` 不保证线程安全（每个分布式请求新建一个）、两个取回方法差在「遇错是否提前返回」、以及重写参数时 `HEADER_ECHO_PARAMS`（删掉）与 `OMIT_HEADER`（设假）是两个不同的参数。把第三条当成同一个，会在子请求里要么多回显一份头、要么把该有的头省掉。

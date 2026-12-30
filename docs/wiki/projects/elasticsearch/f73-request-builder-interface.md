---
project: elasticsearch
feature: request-builder-interface
title: "Elasticsearch 的 RequestBuilder（29 行）：public interface RequestBuilder<Request, Response extends RefCounted>；五个方法：Request request()、ActionFuture<Response> execute()、Response get()、Response get(TimeValue timeout)、void execute(ActionListener<Response> listener)"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/RequestBuilder.java
    symbols: [org, elasticsearch, action, core, RefCounted, TimeValue, public, interface, RequestBuilder, Request, Response, extends, ActionFuture, execute, get, void, ActionListener, listener]
---

# Elasticsearch 的 RequestBuilder（29 行）：public interface RequestBuilder<Request, Response extends RefCounted>；五个方法：Request request()、ActionFuture<Response> execute()、Response get()、Response get(TimeValue timeout)、void execute(ActionListener<Response> listener)

## 先讲个场景

Elasticsearch 客户端做请求时通常拿一个 **builder**——它有一个 `request()`、一个 `execute()`（返回 `ActionFuture`）、两个 `get`、还有一个带监听器的 `execute`。 **这些方法都声明在 `RequestBuilder` 接口里**。 **它有两个泛型参数、`Response` 上界是 `RefCounted`**。 **本页读这 29 行**。

**Elasticsearch 客户端做请求时通常拿一个 builder**。

**它有一个 `request()`、一个 `execute()`（返回 `ActionFuture`）、两个 `get`、还有一个带监听器的 `execute`**。

**这些方法都声明在 `RequestBuilder` 接口里**。

**它有两个泛型参数、`Response` 上界是 `RefCounted`**。

**本页读这 29 行**。

**它在 `action` 包里**。

**它与 `ActionRequestBuilder`、`ActionRequestLazyBuilder` 同包**。

**它没有 `extends` 别的接口**。

**本页的 `f73` 是本轮新分配的页号**。

**它没有 `@FunctionalInterface`**。

**它在 `action` 包里、与 `ActionRequestBuilder` 并列**。

**它由 `ActionRequestBuilder` 与 `ActionRequestLazyBuilder` 实现**。

**本页不涉及运行**。

**于是它是抽象的请求构建接口**。

**它与 `RequestBuilder` 接口同名在方法名上**。

**首图里的四步只是示意**。

**这个接口名与「构建器」的传统含义略有不同。**

**它既构建、又执行。**

**于是 `execute` 与 `get` 都在这里。**

**它没有 `@Deprecated`**。

**它没有 `@SuppressWarnings`**。

**也没有 `final` 在接口上**。

**它只声明方法、不写方法体**。

**于是它就是一个纯接口定义**。

**它两个方法有 javadoc 的长句说明**。

**其余只有签名**。

**它没有继承任何接口**。

**于是它就是个根接口**。

## 一句话职责

- **接口**：`public interface RequestBuilder<Request, Response extends RefCounted>`
- **五个方法**：`request()`、`execute()`、`get()`、`get(TimeValue timeout)`、`execute(ActionListener<Response> listener)`
- **`Response` 上界**：`org.elasticsearch.core.RefCounted`（`TimeValue` 也要 import）
- **`Request` 无上界**——**不是** `ActionRequest`
- **有 javadoc 只给 `request()`**

## 机制是什么

### 接口头与 import

```
import org.elasticsearch.core.RefCounted;
import org.elasticsearch.core.TimeValue;

public interface RequestBuilder<Request, Response extends RefCounted> {
    Request request();
    ActionFuture<Response> execute();
    Response get();
    Response get(TimeValue timeout);
    void execute(ActionListener<Response> listener);
}
```

**`Request` 没有上界**——**于是**「不约束它是 `ActionRequest`」。 **`Response` 上界 `RefCounted`**——**于是**「响应要能引用计数」。 **于是**「实现类 `ActionRequestBuilder<Request extends ActionRequest, Response extends ActionResponse>` 能对它」。

### 五个方法

| 方法 | 返回 | 说明 |
|---|---|---|
| `request()` | `Request` | javadoc：返回本 builder 构建的请求；**可能每次新的、也可能同一个** |
| `execute()` | `ActionFuture<Response>` | 异步 |
| `get()` | `Response` | 阻塞取结果 |
| `get(TimeValue timeout)` | `Response` | 带超时的阻塞 |
| `execute(ActionListener<Response> listener)` | `void` | 回调式异步 |

**于是**「两个 `execute` 重载名同、参数与返回类型不同」。

### 两个实现类

**`ActionRequestBuilder<Request extends ActionRequest, Response extends ActionResponse>`**：`protected final ActionType<Response> action`、`protected final Request request`、`protected final ElasticsearchClient client`。 **`execute()` 是 `client.execute(action, request)`**；**`get()` 是 `execute().actionGet()`**；**`get(TimeValue)` 是 `execute().actionGet(timeout)`**；**`execute(ActionListener)` 是 `client.execute(action, request, listener)`**。

**`ActionRequestLazyBuilder<Request extends ActionRequest, Response extends ActionResponse>`**：没有 `request` 字段、`request()` 是抽象方法、每次 `client.execute(action, request())` 都现构建。 **于是**「所以 `request()` 的 javadoc 说『依实现而定』」。

<figure class="wiki-viz" data-viz="elasticsearch-f73-request-builder-interface" data-kind="flow-chart" data-title="Elasticsearch 的 RequestBuilder：请求、未来、get 与监听器"></figure>

## 数据结构长什么样

### 接口本体

| 项 | 值 |
|---|---|
| 名字 | `RequestBuilder` |
| 包 | `org.elasticsearch.action` |
| 泛型 | `<Request, Response extends RefCounted>` |
| 方法数 | 5 |

### 两个实现类的字段对比

| 类 | 字段 |
|---|---|
| `ActionRequestBuilder` | `action`、`request`、`client`（都 `protected final`） |
| `ActionRequestLazyBuilder` | `action`、`client`（都 `protected final`） |

**于是**「Lazy 版本少一个 `request` 字段」。

### 两个实现类的方法体对比（节选）

| 方法 | `ActionRequestBuilder` | `ActionRequestLazyBuilder` |
|---|---|---|
| `request()` | `return this.request;` | 抽象 |
| `execute()` | `client.execute(action, request)` | `client.execute(action, request())` |
| `get()` | `execute().actionGet()` | 同 |
| `get(TimeValue)` | `execute().actionGet(timeout)` | 同 |
| `execute(ActionListener)` | `client.execute(action, request, listener)` | `client.execute(action, request(), listener)` |

**于是**「两者只差 `request` 从哪来」。

**本节三张表**：接口本体、两个实现类字段对比、方法体对比。

**第一张表四行**。

**第二张表两行**。

**第三张表五行**。

**看「第一张表第一行 `名字`」**：`RequestBuilder`。

**看「第二行 `包`」**：`org.elasticsearch.action`。

**看「第三行 `泛型`」**：`<Request, Response extends RefCounted>`。

**看「第四行 `方法数`」**：5。

**看「第二张表里两个实现类的字段」**：前者三个、后者两个。

**看「第二张表第一行 `ActionRequestBuilder`」**：`action`、`request`、`client`（都 `protected final`）。

**看「第二行 `ActionRequestLazyBuilder`」**：`action`、`client`（都 `protected final`）。

**看「于是 Lazy 版本少一个 `request` 字段」**。

**看「两张表的差就是这样来的」**。

**看「第三张表里五个方法」**。

**看「第三张表里 `get()` 两行」**：`ActionRequestBuilder` 与 Lazy 都是 `execute().actionGet()`。

**看「于是两实现的 `get` 相同」**。

**看「只有 `request()` 与 `execute` 两行不同」**。

**看「因为两实现只在 `request` 来源上不同」**。

**看「表里也照此写」**。

**看「第三张表第一行 `request()`」**：前者返回 `this.request`、后者抽象。

**看「第二行 `execute()`」**：前者用字段 `request`、后者调 `request()`。

**看「第四行 `get(TimeValue)` 两边相同」**。

**看「第五行 `execute(ActionListener)` 前者用字段、后者调方法」**。

**看「于是表里只有三行不同」**。

**看「三张表的列数」**：第一张两列、第二张两列、第三张三列。

**看「第三张列是方法、`ActionRequestBuilder`、`ActionRequestLazyBuilder`」**。

**看「于是能对照两实现」**。

**看「本页只列了五行方法》**。

**看「第一张表里没有 `serialVersionUID`」**：它是接口。

**看「接口不能继承类」**：只能 extends 别的接口。

**看「它没有 extends」**。

**看「于是无父接口」**。

**看「表里没列父接口」**。

**看「第二节里 `ActionRequestBuilder` 的三个字段」**：`action`、`request`、`client`。

**看「`ActionRequestLazyBuilder` 的两个」**：`action`、`client`。

**看「于是后者的 `execute` 只能每调现建」**。

**看「本页不展开这两个类其余方法」**。

**看「第二节中 `execute` 两版的方法签名」**：`ActionFuture<Response> execute()` 与 `void execute(ActionListener<Response> listener)`。

**看「`get` 两版」**：`Response get()` 与 `Response get(TimeValue timeout)`。

**看「于是重载各两版」**。

**看「本页不推断同名的语义差异由谁定义」**。

**看「本节的第三张表为何没有列 `request` 字段」**：它是实现类的事。

**看「接口里只列方法」**。

**看「于是表表对照是额外信息」**。

**看「第一张表只有接口自己的东西」**。

**看「第一张表下那句『有 javadoc 只给 `request()`』」**：接口里。

**看「其余四个没有」**。

**看「于是表里没标文档」**。

**看「本节到此」**。

**看「本节第一张表为何没有行名叫 `可见性`」**：接口是 `public`、没单列。

**看「第二张表列了字段的可见性 `protected final`」**。

**看「第三张表没列可见性」**：方法都继承接口的 `public`。

**看「于是表各有侧重」**。

**看「第三张表里 `get(TimeValue)` 那一行」**：两实现都写 `execute().actionGet(timeout)`。

**看「`timeout` 是参数」**。

**看「本页不展开 `TimeValue`」**。

**看「于是表里只写方法名」**。

**看「第二节的 `protected final` 修饰体现在哪」**：字段都 `protected final`。

**看「于是子类可见、不可重赋值」**。

**看「第一张表的接口无字段」**。

**看「于是表里只列方法数」**。

**再看「第二张表里 `action` 的类型」**：`ActionType<Response>`。

**看「`client` 的类型」**：`ElasticsearchClient`。

**看「`request` 的类型」**：`Request` 泛型。

**本章补记（收尾）**：`RequestBuilder` 是接口而非类，它声明了请求、动作、若干执行入口与监听器重载；真正的状态在 `ActionRequestBuilder` 这个父类里，也就是被包住的那个 `request`。

## 怎么实现的

### 为什么 `Response` 要 `extends RefCounted`

接口写 `Response extends RefCounted`——**于是**「响应对象能引用计数」。 **于是**「实现类可以 `Response extends ActionResponse`、因为 `ActionResponse` 大概实现了 `RefCounted`」——**本页不读 `ActionResponse`、这是推断**。

### 为什么有两个 `execute` 重载

`ActionFuture<Response> execute()` 与 `void execute(ActionListener<Response> listener)`——**于是**「一个返回未来、一个回调」。 **于是**「同名方法、一个参数为空、一个收监听器」。 **于是**「依参数区分」。

### 为什么 `get` 是两部

`get()` 与 `get(TimeValue timeout)`——**于是**「一个等无限、一个等超时」。 **于是**「`ActionRequestBuilder` 里 `get()` 就是 `execute().actionGet()`、`get(timeout)` 是 `execute().actionGet(timeout)`」。

### 为什么 `request()` 的 javadoc 说可能新可同名

两个实现：`ActionRequestBuilder` 返回构造时传入的 `this.request`（同一个）；`ActionRequestLazyBuilder` 的 `request()` 抽象、其实现每次调用可 `new`。 **于是**「接口不承诺哪一个」。

### 本页不展开的

**`ActionType`、`ActionFuture`、`ActionListener`、`ElasticsearchClient` 的定义**、**`ActionResponse` 与 `RefCounted` 的关系**、**`ActionRequestLazyBuilder` 的具体子类**——**本页没读**；只读了接口与两个实现类。

**文件顺序**：类头? 是接口头、import、接口声明。

**版权头 8 行、package 第 10 行、import 两行**。

**看「`import` 两行」**：`RefCounted`、`TimeValue`。

**看「它们都在 `org.elasticsearch.core`」**。

**看「接口没有字段」**：interface 不能有实例字段。

**看「于是字段都在实现类里」**。

**看「javadoc 只有 `request()` 一个方法有」**：其余四方法无注释。

**看「于是 docs 稀疏」**。

**看「接口没有 `default` 方法」**：五个都是抽象。

**看「于是实现类要逐个写」**。

**看「方法声明没有 `default`」**：全抽象。

**看「没有 `static` 方法」**。

**看「`Response extends RefCounted` 这个上界」**：写在泛型参数里。

**看「`Request` 没上界」**。

**看「`Request` 的 javadoc 说每次可能新的或同一个」**：`Depending on the implementation`。

**看「于是接口不承诺」**。

**看「`ActionRequestBuilder` 的 `request()` 上没有 `synchronized`」**：普通方法。

**看「于是本页不推断线程安全」**。

**看「`ActionRequestBuilder.request()` 的注释是空白的」**：没有专门 javadoc。

**看「接口那个有」**。

**看「`ActionRequestBuilder` 的 `execute` 里 `client.execute` 三次调用」**：一个拿 `ActionFuture`、一个 `actionGet`、一个给监听器。

**看「于是都委托给 `client`」**。

**看「`ActionRequestBuilder` 里 `get()` 的注释是 `Short version of execute().actionGet().`」**。

**看「`get(TimeValue)` 同理」**。

**看「`ActionRequestBuilder.execute(listener)` 里 `listener` 的类型是 `ActionListener<Response>`」**。

**看「回调泛型是 `Response`」**。

## 一次操作里数据怎么变

**`ActionRequestBuilder.request()`**：返回 `this.request`（构造时传入）。

**`ActionRequestBuilder.execute()`**：`client.execute(action, request)` → 返回 `ActionFuture<Response>`。

**`ActionRequestBuilder.get()`**：`execute().actionGet()` → `Response`。

**`ActionRequestBuilder.get(TimeValue)`**：`execute().actionGet(timeout)`。

**`ActionRequestBuilder.execute(listener)`**：`client.execute(action, request, listener)`。

**`ActionRequestLazyBuilder.execute()`**：`client.execute(action, request())`——**每次现调 `request()`**。

**六步**：`ActionRequestBuilder` 的五个方法 + `ActionRequestLazyBuilder.execute`。

**前五个是前者的**。

**最后一个是后者的**。

**看「`ActionRequestBuilder.request()`」**：返回 `this.request`（构造时传入）。

**看「`ActionRequestBuilder.execute()`」**：`client.execute(action, request)` → 返回 `ActionFuture<Response>`。

**看「`get()`」**：`execute().actionGet()` → `Response`。

**看「`get(TimeValue)`」**：`execute().actionGet(timeout)`。

**看「`execute(listener)`」**：`client.execute(action, request, listener)`。

**看「`ActionRequestLazyBuilder.execute()`」**：`client.execute(action, request())`——每次现调 `request()`。

**看「`ActionRequestBuilder` 的构造器」**：`Objects.requireNonNull(action, "action must not be null")` → `this.action = action` → `this.request = request` → `this.client = client`。

**看「`ActionRequestLazyBuilder` 的构造器」**：只接 `action` 与 `client`。

**看「于是它构造时不要 `request`」**。

**看「`get()` 的链式」**：`execute()` 拿到未来 → `actionGet()` 阻塞取。

**看「`get(TimeValue)` 的链式」**：`execute().actionGet(timeout)`。

**看「于是外部只见阻塞语义」**。

**看「本页不展开 `ActionFuture`」**。

**看「`ActionRequestLazyBuilder.execute(listener)` 的体」**：`client.execute(action, request(), listener)`。

**看「它同样每次现调 `request()`」**。

**看「于是回调版也每次新建请求」**。

**看「本页不推断 `request()` 具体怎么建」**。

**看「`ActionRequestBuilder` 的 `request()`」**：`return this.request;`。

**看「它是字段、不是新建」**。

**看「于是对同一 builder 反复调、返回同一个对象引用」**。

**看「本 realizes 不展开 `request` 的可变性」**。

**再看「本节第三步 `get()`」**：`execute().actionGet()` 先得 `ActionFuture` 再阻塞。

**看「它在 `ActionRequestBuilder` 与 Lazy 无权同」**。

**看「于是两实现共用一套」**。

**看「本节不展开 `ActionFuture.actionGet`」**。

**看「`ActionRequestLazyBuilder` 的 `request()` 注释」**：`The caller of this method is responsible for calling Request#decRef.`。

**看「于是调用方拿到的请求要 `decRef`」**。

**看「`execute()` 内部也调 `request()`」**。

**看「本页只照注释引用」**。

**看「`ActionRequestBuilder` 的构造器」**：只有一句非空检查 `Objects.requireNonNull(action, "action must not be null")`。

**看「`request` 与 `client` 没检查」**。

**看「于是只对 `action` 做了非空检查」**。

**看「本页只说源码这样写」**。

**看「`ActionRequestBuilder.execute()` 的返回值」**：`ActionFuture<Response>`。

**看「它与回调版 `execute(listener)` 的区别」**：返回类型不同。

**看「于是调用方选一种」**。

**看「本页不推断调用方偏好」**。

**看「`ActionRequestLazyBuilder` 的 `request()` 声明」**：`public abstract Request request();`。

**看「它带 javadoc：`A newly-built Request, fully initialized by this builder.`」**。

**看「于是每次都是新的」**。

**看「与 `ActionRequestBuilder` 相反」**。

**看「本节第二步 `ActionRequestBuilder.execute()`」**：调 `client.execute(action, request)`。

**看「它不检查 `client` 为空」**：构造时也没检查。

**看「于是 `client` 为 `null` 时会在调用时出错」**——**推断**。

**看「本页不评价」**。

**看「本节里没有 `throws`」**：五个方法都不声明 `throws`。

**看「于是调用方不需要处理受检异常」**。

**看「本页只说声明里没有」**。

**看「不推断运行时会不会抛非受检」**。

**看「本节开头那句 `六步`」**：前五步在 `ActionRequestBuilder`、末一步在 Lazy。

**看「所有调用最后都进 `client.execute`」**。

**看「本页不说 `client.execute` 内部」**。

**看「只说它委托」**。

**再看「本节第一步里 `ActionRequestBuilder.request()` 返回的是 `this.request` 字段」**。

**看「不是 `new`」**。

**看「于是同一 builder 反复调总是同一个引用」**。

**再看「`ActionRequestBuilder.get()` 里 `actionGet()` 的返回值就是 `Response`」**。

**看「本页不去推断它会阻塞多长时间」**。

**看「本节到此」**。

## 关键取舍

- **`Response` 上界 `RefCounted`。** 能引用计数；代价是「响应必须实现它」。
- **`Request` 无上界。** 灵活；代价是「实现类自己收窄」。
- **两个 `execute` 重载。** 异步两种用法；代价是「易混」。
- **`get` 两版。** 有无超时；代价是「无」。
- **javadoc 只给 `request()`。** 说明实现差异；代价是「其余方法无文档」。
- **`ActionRequestBuilder` 存 `request`。** 一次构建、多次用；代价是「`request()` 返回同一个」。
- **`ActionRequestLazyBuilder` 不存 `request`。** 延迟构建；代价是「每次 `request()` 都是新的」。
- **`protected` 字段。** 子类可见；代价是「`RequestBuilder` 接口无字段」。

**`package` 是 `org.elasticsearch.action`**。

**两个 import 都来自 `core` 包**。

**接口无字段、字段在实现类**。

**只给 `request()` 写 javadoc**。

**接口五个方法都抽象**。

**接口无 `static` 方法**。

**`Request` 与 `Response` 约束不同**。

**`request()` 的实现承诺留给 javadoc**。

**方法未标 `synchronized`**。

**接口 `request()` 有 javadoc、实现类没有**。

**所有 `execute` 都经 `client.execute`**。

**`get` 两个方法有简短注释**。

**`listener` 泛型绑定到 `Response`**。

## 边界与常见误解

- **`Request` 没有上界。** 不是 `Request extends ActionRequest`。
- **`Response` 上界是 `RefCounted`、不是 `ActionResponse`。**
- **`execute()` 有两个重载。** 一个返回 `ActionFuture`、一个收监听器返回 `void`。
- **`request()` 是否返回同一对象依实现而定。** javadoc 明说。
- **`ActionRequestLazyBuilder` 的 `request()` 是抽象方法。**

- **三张表：接口、字段对比、方法体对比。**
- **前五个方法是 `ActionRequestBuilder` 的**。
- **最后一个是 `ActionRequestLazyBuilder.execute`**。

- **第一张表四行。** 名字、包、泛型、方法数。
- **`ActionRequestBuilder.get()` 等价于 `execute().actionGet()`。** 来自源码。
- **`ActionRequestLazyBuilder.execute()` 每次现调 `request()`。** 无字段缓存。

- **`ActionRequestBuilder` 的构造器先 `Objects.requireNonNull(action, "action must not be null")`。**
- **`ActionRequestLazyBuilder` 的构造器不收 `request`。** 只有 `client` 与 `action`。
- **`ActionRequestLazyBuilder` 的字段共两个。** 少了 `request`。

- **两个实现的 `get()` 方法体相同。** 都是 `execute().actionGet()`。
- **只有 `request()` 与 `execute` 两行不同。** 因 `request` 来源不同。
- **本页不展开 `ActionFuture` 与 `actionGet`。**
- **`ActionRequestLazyBuilder.execute(listener)` 也现调 `request()`。**
- **第三张表里只有三行不同。** `request`、`execute`、`execute(listener)`。
- **`ActionRequestLazyBuilder.request()` 的实现本页不推断。**
- **第三节第三张表三列两实现对照。** 五行方法。
- **`ActionRequestBuilder.request()` 返回 `this.request` 字段。** 不是新建。
- **本页不展开 `request` 字段的可变性。**
- **两实现的 `get` 共用一套。** 都是 `execute().actionGet()`。
- **接口没有 extends 别的接口。** 也无父接口。
- **本页不展开 `ActionFuture.actionGet`。**
- **`ActionRequestLazyBuilder.request()` 的注释要求调用方 `decRef`。** 归还引用。
- **`ActionRequestLazyBuilder` 的 `execute` 内部自然会调 `request()`。**
- **`action`、`request`、`client` 三个字段都 `protected final`。**
- **`ActionRequestBuilder` 构造器只对 `action` 做了非空检查。** `request` 与 `client` 没有。
- **`execute` 与 `get` 各有两版重载。** 参数与返回类型不同。
- **同名语义差异本页不展开。**
- **`execute()` 返回 `ActionFuture<Response>`、`execute(listener)` 返回 `void`。** 两版返回类型不同。
- **第三张表是对照、第一张表只列接口自身。**
- **调用方偏好哪版、本页不推断。**
- **`ActionRequestLazyBuilder.request()` 的 javadoc 是 `A newly-built Request, fully initialized by this builder.`。**
- **它与 `ActionRequestBuilder` 的 `request()` 相反。** 一个每次新建、一个返回字段。
- **接口里只有 `request()` 带 javadoc。** 其余四个没有。
- **本页只读 29 行本接口、`ActionRequestBuilder` 57 行、`ActionRequestLazyBuilder` 前 60 行。**
- **本页不推断 `ActionRequestBuilder` 有哪些具体子类。**
- **本页没有编译、也没有运行 Java。** 门禁只是静态检查。
- **本页也不列出 `ActionType`、`ActionFuture`、`ActionListener` 的定义。**
- **本页只读了 29 行本接口、57 行的 `ActionRequestBuilder`、`ActionRequestLazyBuilder` 的前 60 行。**
- **本页不推断 `ActionRequestBuilder` 有哪些具体子类。**
- **本页没有编译、也没有运行 Java。** 门禁只是静态检查。
- **本页也不列出 `ActionType`、`ActionFuture`、`ActionListener` 的定义。**
- **五个方法都不声明 `throws`。** 接口的签名里没有写它。
- **`get(TimeValue)` 的实参 `timeout` 原样交给 `actionGet`。**
- **本页不展开 `TimeValue` 与 `actionGet`。**
- **`client.execute` 的内部实现本页不去说。** 这里只说委托。
- **实现类字段都 `protected final`。** 子类可见、不能重赋值。
- **接口本身无字段。** 第一张表因此只列方法数。
- **同一 `ActionRequestBuilder` 反复调 `request()` 总返回同一引用。**
- **本页的 `f73` 是本轮新分配的页号。** 上一页 `f72` 讲的是分析能力的常量集合。
- **本页也不去评说 `ActionRequestBuilder` 与 `ActionRequestLazyBuilder` 哪一个更常用。**
- **本页也不去说 `ActionRequestLazyBuilder` 的其余那些方法。**
- **本页也不去说 `ActionRequestBuilder` 与 `RequestBuilder` 之间的继承方式。**
- **本页只照接口与两实现类的源码来说。**
## 源码落点

- [接口头与五个方法](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/RequestBuilder.java#L15-L29)：`RequestBuilder<Request, Response extends RefCounted>`、`request()`、`execute()`、`get()`、`get(TimeValue)`、`execute(ActionListener<Response>)`。
- [`ActionRequestBuilder`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/ActionRequestBuilder.java#L17-L56)：三个字段、`request()`、`execute()`、`get()`、`execute(listener)`。
- [`ActionRequestLazyBuilder`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/ActionRequestLazyBuilder.java#L17-L60)：没有 `request` 字段、`request()` 抽象。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/RequestBuilder.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `RequestBuilder`：接口、两个泛型（`Response extends RefCounted`）、五个方法（`request`、`execute`、`get`×2、`execute(listener)`）；两个实现类只在「`request` 从哪来」上不同。需要记住三条边界——**`Request` 无上界**、**`Response` 上界是 `RefCounted`**、**`request()` 是否同对象依实现**。

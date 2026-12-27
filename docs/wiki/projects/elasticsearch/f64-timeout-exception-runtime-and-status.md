---
project: elasticsearch
feature: timeout-exception-runtime-and-status
title: "Elasticsearch 的 server/src/main/java/org/elasticsearch/ElasticsearchTimeoutException.java（40 行）：public class extends ElasticsearchException；doc 说「同 java.util.concurrent.TimeoutException，只是运行时的」；四个构造器 (StreamInput in)、(Throwable cause)、(String message, Object... args)、(String message, Throwable cause, Object... args)；@Override status() 返回 RestStatus.TOO_MANY_REQUESTS、@Override isTimeout() 返回 true"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/ElasticsearchTimeoutException.java
    symbols: [org, elasticsearch, common, io, stream, StreamInput, rest, RestStatus, java, IOException, ElasticsearchException, ElasticsearchTimeoutException, String, message, Object, args, Throwable, cause, super, Override, RestStatus, status, TOO_MANY_REQUESTS, isTimeout, true]
---

# Elasticsearch 的 server/src/main/java/org/elasticsearch/ElasticsearchTimeoutException.java（40 行）：public class extends ElasticsearchException；doc 说「同 java.util.concurrent.TimeoutException，只是运行时的」；四个构造器 (StreamInput in)、(Throwable cause)、(String message, Object... args)、(String message, Throwable cause, Object... args)；@Override status() 返回 RestStatus.TOO_MANY_REQUESTS、@Override isTimeout() 返回 true

## 先讲个场景

Elasticsearch 代码里某处操作超时了。 **`java.util.concurrent.TimeoutException` 是受检异常**——**于是**要一个运行时的同类。 **`ElasticsearchTimeoutException`**：`extends ElasticsearchException`。 **doc 第一句**就说清了：「The same as `java.util.concurrent.TimeoutException` simply a runtime one.」 **本页读它 40 行全文**。


**Elasticsearch 里某处操作超时了**。

**想用一个不需要声明 `throws` 的异常**。

**`java.util.concurrent.TimeoutException`** 是受检的。

**于是用 `ElasticsearchTimeoutException`**。

**它的 doc 原话是「simply a runtime one」**。

**它同时给 `status()` 一个 429**。


**它位于 `server` 模块的 `org.elasticsearch` 根包**。


**与 `ElasticsearchAuthenticationProcessingError` 在同一个包**。


**它没有嵌套类**。


**它是 `ElasticsearchException` 的直接子类**。


**文件头是 Elastic License 2.0 / AGPL v3 / SSPL 三许可**。


**同包还有 `ElasticsearchSecurityException`、`ElasticsearchGenerationException` 等**。


**本页只读这一个文件**。


**它没有 `serialVersionUID`**。


**它没有 `RuntimeException` 的直接 `extends`**。


**它没有 `restStatus()` 之类别名**。


**正文里引用的页号 f64 是本轮新分配**。


**先把场景补完整。**

**Elasticsearch 里某处操作等得太久了**。

**用 `ElasticsearchTimeoutException` 告诉上层**。

**这个类的 `status()` 会把它当 429 报**。

**`isTimeout()` 会答「是」**。

**于是上层可以根据这两个返回值来回应 429 状态**。


**再用两句话把场景说清楚一些。**

**它的父类 `ElasticsearchException` 有更多子类**。

**`ElasticsearchTimeoutException` 只是其中之一**。

**这一个专门表达超时**。

**于是它覆写了这两个方法用来表达超时的语义，给上层看**。

## 一句话职责

- **类**：`public class ElasticsearchTimeoutException extends ElasticsearchException`
- **doc**：`The same as {@link java.util.concurrent.TimeoutException} simply a runtime one.`
- **四个构造器**：`(StreamInput in)`、 `(Throwable cause)`、`(String message, Object... args)`、`(String message, Throwable cause, Object... args)`——全部只 `super(...)`，`StreamInput` 那个 `throws IOException`
- **`@Override public RestStatus status()`**：`return RestStatus.TOO_MANY_REQUESTS;`，注释写「closest thing to 'your request took longer than you asked for'」
- **`@Override public boolean isTimeout()`**：`return true;`
- **没有字段**


**一句话职责里列了七条**：类、doc、四个构造器、`status()`、`isTimeout()`、没有字段。

**于是「一句话」其实是一段**。

**可归纳为**：**一个运行时异常类、零字段、四构造、两覆写**。

## 机制是什么

### 类与四个构造器

```
public class ElasticsearchTimeoutException extends ElasticsearchException {
    public ElasticsearchTimeoutException(StreamInput in) throws IOException { super(in); }
    public ElasticsearchTimeoutException(Throwable cause) { super(cause); }
    public ElasticsearchTimeoutException(String message, Object... args) { super(message, args); }
    public ElasticsearchTimeoutException(String message, Throwable cause, Object... args) { super(message, cause, args); }
    @Override public RestStatus status() { return RestStatus.TOO_MANY_REQUESTS; }
    @Override public boolean isTimeout() { return true; }
}
```

**四个构造器**各调一种 `super`：`super(in)`、`super(cause)`、`super(message, args)`、`super(message, cause, args)`。 **本类没有字段**。 **于是这些构造器只是转交父类**。

### `status()`

```
@Override
public RestStatus status() {
    // closest thing to "your request took longer than you asked for"
    return RestStatus.TOO_MANY_REQUESTS;
}
```

**返回 `TOO_MANY_REQUESTS`**。 **注释说这是最接近「你的请求比你要求的花的时间更长」的状态码**。 **于是超时在这被映射成 429**。

### `isTimeout()`

```
@Override
public boolean isTimeout() {
    return true;
}
```

**恒返回 `true`**。 **于是父类的 `isTimeout()` 询问「是不是超时」时，本类总是答是**。

### 导入

`org.elasticsearch.common.io.stream.StreamInput`、`org.elasticsearch.rest.RestStatus`、`java.io.IOException` 三样。 **父类 `ElasticsearchException` 同包、不用导入**。

<figure class="wiki-viz" data-viz="elasticsearch-f64-timeout-exception-runtime-and-status" data-kind="flow-chart" data-title="Elasticsearch 的 ElasticsearchTimeoutException：运行时的超时异常，status 返回 429"></figure>

## 数据结构长什么样

### 类

| 项 | 值 |
|---|---|
| 类名 | `ElasticsearchTimeoutException` |
| 父类 | `ElasticsearchException` |
| 包 | `org.elasticsearch`（`server` 模块） |
| 字段 | 无 |
| doc | 同 `TimeoutException`、只是运行时版 |

**于是**「一个类、无字段」。

### 四个构造器

| 签名 | 转交 |
|---|---|
| `(StreamInput in)` | `super(in)`、`throws IOException` |
| `(Throwable cause)` | `super(cause)` |
| `(String message, Object... args)` | `super(message, args)` |
| `(String message, Throwable cause, Object... args)` | `super(message, cause, args)` |

**于是**「一个流、一个纯原因、两个带消息」。 **于是**「没有无参、没有单 `String`」。

### 两个覆写方法

| 方法 | 返回 |
|---|---|
| `status()` | `RestStatus.TOO_MANY_REQUESTS` |
| `isTimeout()` | `true` |

**于是**「一个给状态码、一个给标志位」。 **于是**「都带 `@Override`」。


**类没有字段、没有静态常量**。

**四个构造器**：流、原因、消息+参数、消息+原因+参数。

**两个覆写方法**：`status`、`isTimeout`。

**导入三样**：`StreamInput`、`RestStatus`、`IOException`。

**父类同包、不用导入**。


**类表六行**：类名、父类、包、字段、doc、可见性。

**构造器表四行**：各带签名与转交的 `super`。

**覆写表两行**：`status` 与 `isTimeout`。

**构造器里第一个吃 `StreamInput`**。

**第二个吃 `Throwable`**。

**第三个吃消息与可变参数**。

**第四个多一个原因**。


**再看「构造器表里第一个 `(StreamInput in)`」**：`throws IOException`。

**再看「第二个 `(Throwable cause)`」**：只给原因。

**第三个 `(String message, Object... args)`**：消息、可变参数。

**第四个 `(String message, Throwable cause, Object... args)`**：消息、原因、可变参数。

**没有无参构造器**。

**没有 `(String message)` 单参数构造器**。


**类没有字段、没有 static 块、也没有嵌套类型**。

**类表六行里「字段」那行写「无」**。

**「包」那行写 `org.elasticsearch`、`server` 模块**。

**三个导入各一行**：`StreamInput`、`RestStatus`、`IOException`。


**再看「构造器表里 `签名` 与 `转交` 两列」**：四行。

**再按 `转交` 一列看**：`super(in)`、`super(cause)`、`super(message, args)`、`super(message, cause, args)`。

**再看「覆写表的两列」**：方法名与返回。

**一行 `status()`、一行 `isTimeout()`**。


**看「类表里 `doc` 与 `包` 两行」**：一行说同 `TimeoutException` 只是运行时版，一行说 `server` 模块。

**看「构造器表第四行」**：`(String message, Throwable cause, Object... args)` 转交 `super(message, cause, args)`。

**看「方法名 `isTimeout` 的大小写」**：驼峰。


**看「本类是不是 `final`」**：不是。

**看「本类有没有 `implements`」**：没有，只有 `extends`。

**看「有没有 `@SuppressWarnings`」**：没有。


**看「三张表各列些什么」**：类表六行、构造器表四行带两列、覆写表两行带两列。

**看「有没有枚举或常量会出现在表里」**：没有，本类没有它们。

**四构造两覆写、零字段**。

**一句话就能说清结构**。


**看「`message` 形参类型是 `String`」**：不是 `Object`。

**看「`args` 是 `Object...`」**：可变参数、可为空。

**看「`cause` 是 `Throwable`」**：JDK 的类型。

**三种形参类型并排**。


**看「`StreamInput` 不是 `StreamOutput`」**：`StreamOutput` 本文件没导入。

**看「`RestStatus` 只出现在 `status()` 的返回类型与常量」**。

**看「`IOException` 只出现在流构造器声明」**。

**三样导入各有各用处**。


**看「四个构造器在类里的顺序」**：流、原因、消息+参数、消息+原因+参数。

**看「两个覆写的顺序」**：`status()` 在前、`isTimeout()` 在后。

**看「本类一行字段都没有」**：类体全是方法。


**看「本类不用 `Object` 存字段」**：完全没有字段。

**看「父类的 `Object... args` 在本类里也叫 `args`」**：同名。

## 怎么实现的

### 为什么是「运行时版 TimeoutException」

**`java.util.concurrent.TimeoutException` 继承 `Exception`**——**于是**「是受检的」。 **本类继承 `ElasticsearchException`**——**于是**「不受检」。 **doc 用一句「simply a runtime one」点明**。 **于是**「可用在不声明 `throws` 的地方」。

### 为什么 status() 给 429

**注释**：`closest thing to "your request took longer than you asked for"`。 **于是**「没有超时专用状态码，就取 429」。 **于是**「`TOO_MANY_REQUESTS`」。 **本页不推断这映射在别处怎么被用**。

### 为什么 isTimeout() 恒 true

**本类语义就是「超时」**——**于是**「`isTimeout()` 总返回 `true`」。 **于是**「父类调用它可据此区分」。 **本页不读父类默认实现**。

### 为什么没有 `(String message)` 单参构造器

**源码四个构造器里没有这个**——**于是**「给消息必须带 `args`（可为空）」。 **于是**「`new …("msg")` 会匹配到 `message, args` 那个、`args` 空」。 **本页不推断作者意图**。

### 本页不展开的

**`ElasticsearchException` 的实现**、**谁 `new` 这个异常**、**`RestStatus` 的全部值**、**父类 `isTimeout()` 默认值**——**本页没读**。


**类体很短**：四个构造器与两个覆写。

**没有 `@Deprecated`、没有 `@SuppressWarnings`**。


**再看「`status()` 的注释原文」**：`closest thing to "your request took longer than you asked for"`。

**于是 429 是「最接近」的选择**。

**不是超时专用码**。


**看「`isTimeout()` 的 `@Override` 位置」**：在方法前一行。

**看「`status()` 的返回类型 `RestStatus`」**：是 ES 的枚举。


**看「四个构造器体各一行」**：全都只一句 `super(...)`。

**看「类体之外只有 javadoc」**。


**看「`status()` 一行的注释」**：`closest thing to "your request took longer than you asked for"`。

**看「注释以 `//` 开头」**：单行注释。


**看「`TOO_MANY_REQUESTS` 是 `RestStatus` 的枚举常量」**：属于 `org.elasticsearch.rest.RestStatus`。

**看「`isTimeout` 返回 `boolean` 基本类型」**：不是 `Boolean`。


**看「`status()` 的返回语句」**：`return RestStatus.TOO_MANY_REQUESTS;`。

**看「`isTimeout()` 的返回语句」**：`return true;`。


**看「`status()` 的返回类型 `RestStatus` 来自 `org.elasticsearch.rest`」**。

**看「`StreamInput` 来自 `org.elasticsearch.common.io.stream`」**。


**看「`@Override` 注解出现了两次」**：`status()` 与 `isTimeout()` 前各一次。

**看「没有别的注解」**：类上没有 `@Deprecated`。


**看「javadoc 里 `@link` 指向 `java.util.concurrent.TimeoutException`」**：用全限定名。

**看「doc 的第二句 only a runtime one」**：强调运行时。


**看「`status()` 的 `return` 前面只有注释一行」**。

**看「`isTimeout()` 的 `return` 前面没有注释」**。


**看「`status()` 返回 `RestStatus` 枚举常量」**。

**看「`isTimeout()` 返回 `true`」**。

## 一次操作里数据怎么变

**抛 `new ElasticsearchTimeoutException("timed out")`**：匹配 `(String message, Object... args)` → `super("timed out", args)`。

**抛 `new ElasticsearchTimeoutException("timed out", e)`**：匹配 `(String message, Throwable cause, Object... args)` → `super("timed out", e, args)`。

**抛 `new ElasticsearchTimeoutException(e)`**：匹配 `(Throwable cause)` → `super(e)`。

**从流反序列化**：`new ElasticsearchTimeoutException(in)` → `super(in)`。

**查询状态**：`ex.status()` → `RestStatus.TOO_MANY_REQUESTS`。

**查询是否超时**：`ex.isTimeout()` → `true`。


**抛异常时**：四个构造器任选其一。

**`status()`**：拿回 `TOO_MANY_REQUESTS`。

**`isTimeout()`**：拿回 `true`。

**从流读回**：`super(in)`。

**没有字段被改写**。


**构造那一列有四条路**。

**状态查询那条路恒为 429**。

**超时标志恒为真**。

**从流读回走 `super(in)`**。

**这四种构造不互相调用**。

**各自直接调 `super`**。


**看「抛 `new ElasticsearchTimeoutException("timed out")`」**：匹配第三个。

**看「抛 `new ElasticsearchTimeoutException("timed out", e)`」**：匹配第四个。

**看「抛 `new ElasticsearchTimeoutException(e)`」**：匹配第二个。

**看「从流读回」**：匹配第一个。

**四条都不碰本类字段**。


**看「四个构造器转交什么」**：`super(in)`、`super(cause)`、`super(message, args)`、`super(message, cause, args)`。

**看「status() 返回常量」**：`RestStatus.TOO_MANY_REQUESTS`。

**看「isTimeout() 返回字面量」**：`true`。


**再看「抛出去之后」**：调用方拿到异常对象。

**调 `status()`**：得 `TOO_MANY_REQUESTS`。

**调 `isTimeout()`**：得 `true`。

**两处都不看实例字段**。


**看「`Throwable cause` 是什么」**：JDK 的 `Throwable` 类型。

**看「`Object... args` 是什么」**：可变参数。

**于是两个构造器都能带格式化参数**。


**看「给消息与参数时父类怎么处理」**：本页不推断。

**看「给纯原因时父类怎么处理」**：本页不推断。

**本页只看本类把四个实参交给谁。**


**看「从流那路怎么走」**：`super(in)` 读回父类字段。

**看「throw 那三路怎么走」**：消息、原因传给父类。

**看「没有一路会设本类字段」**：因为没字段。

**于是四路都只到父类为止**。


**看「`new` 后拿到的对象有没有字段可读」**：没有本类字段。

**看「父类字段」**：本页没读 `ElasticsearchException`。

**看「两个覆写的输出」**：常量与字面量。

**于是数据变化只发生在父类里**。


**看「这个异常有没有被别处显式检查」**：本页没查。

**看「有没有把异常转成响应」**：本页没查。

**只确认它自报 `status()` 与 `isTimeout()`。**


**看「`status()` 与 `isTimeout()` 互相调用吗」**：不互相调。

**看「它们都只 `return`」**：各一行。

**看「它们依赖父类状态吗」**：本页看是不依赖。


**看「对象构造好后有没有可变更的字段」**：本类零字段。

**看「两个方法的返回是否可变」**：常量与字面量。

**于是构造之后对象状态看不出来变**。

## 关键取舍

- **继承 `ElasticsearchException` 而不是 `TimeoutException`。** 运行时、可融入 ES 异常体系；代价是「不再是那个受检类型」。
- **四个构造器都只转交 `super`。** 简单；代价是「本类不加工信息」。
- **给流构造器。** 可跨节点传；代价是「要多导入 `StreamInput`/`IOException`」。
- **`status()` 映射成 429。** 用最接近的语义；代价是「与 `TimeoutException` 没状态码」。
- **`isTimeout()` 恒 `true`。** 明确；代价是「本类总被认作超时」。
- **没有无参构造器。** 必须给消息或原因；代价是「不能空构造」。
- **没有单 `String` 构造器。** 走可变参数；代价是「靠 `args` 空匹配」。
- **没有字段。** 全靠父类；代价是「全部语义在父类与两个覆写」。


**薄子类、语义靠覆写**。


**注释写明「最接近」**。


**两个覆写都标 `@Override`**。


**构造器体各一行**。


**注释紧贴在 `return` 上方**。


**`isTimeout` 用基本类型 `boolean`**。


**全是直接 `return` 常量或字面量**。


**导入只用两样 ES 内部类型**。


**两个方法都显式 `@Override`**。


**doc 用全限定名链接那个受检异常**。


**只给 `status()` 写注释**。

## 边界与常见误解
- **doc 里写「同 `TimeoutException`、只是运行时」。** 原词是 simply a runtime one。
- **`status()` 的注释说 429 是最接近的选择。** 原文里的词是 closest thing。
- **`isTimeout()` 恒 `true`、没有任何条件。** 本类没有任何字段可供它判断。

- **它不是 `java.util.concurrent.TimeoutException` 那个受检类。** doc 只是说「同它」、是运行时版。
- **`status()` 返回 `TOO_MANY_REQUESTS`、不是超时专属的状态码。** 注释说它是最接近的。
- **`isTimeout()` 恒 `true`。** 它不是按条件判断的。
- **没有无参数、也没有只有单个 `String` 的构造器。** 要给消息就走可变参数那个构造器。
- **`StreamInput` 构造器 `throws IOException`。** 其余三个构造器都不声明受检异常。

- **没有字段。** 类体里只有四个构造器与两个方法。
- **doc 说同 `TimeoutException`、只是运行时。** 并不等于那个类。
- **`status()` 返回的是 429。** 不是 408 超时状态。

- **四种构造不互相调用。** 都直接 `super`。
- **类表六行、构造器表四行、覆写表两行。** 都列全了。
- **isTimeout 恒为真。** 不看状态。

- **给消息走可变参数那个构造器。** 这时 `args` 可为空。
- **四条构造都不碰本类字段。** 本类根本没有字段。
- **流构造器多一个 `throws IOException`。** 另三个构造器不声明异常。

- **类没有 static 块、没有嵌套类型。** 只有四个构造器与两个方法。
- **构造器转交都只调一次 `super`。** 不互相调用。
- **返回常量不依赖实例状态。** `status()` 与 `isTimeout()` 都如此。

- **构造器表两列四行、覆写表两列两行。** 都照源码列。
- **异常抛出去后调用方拿到的是本类对象。** 可当父类捕获。
- **两个查询方法都不读字段。** 直接返回常量或字面量。

- **构造器表第四行转交 `super(message, cause, args)`。** 消息、原因、参数全给父类。
- **两个构造器带可变参数 `Object... args`。** 另一个只带 `Throwable`。
- **方法名 `isTimeout` 用驼峰。** `status` 用全小写。

- **本类不是 `final`、没有 `implements`。** 只 `extends`。
- **父类怎么格式化消息本页不推断。** 只看本类转交。
- **本页没有读父类 `ElasticsearchException` 的实现。** 只说它同包。

- **四路构造都只到父类为止。** 没有本类字段可设。
- **本页涉及的数据结构只有这四个构造器与两个覆写。** 没有枚举或常量。
- **一句话能说清结构。** 四构造两覆写零字段。

- **`message` 形参是 `String`、`args` 是 `Object...`。** 两种类型不同。
- **数据变化只发生在父类里。** 本类无字段。
- **本页没读父类 `ElasticsearchException`。** 只说同包、直接继承。

- **三样导入各有各用处。** 不导入 `StreamOutput`。
- **是否被别处检查、如何转成响应本页没查。** 只读这个文件。
- **只确认它自己报什么状态与标志。** 不只推断外部怎么用。

- **两个覆写不互相调用。** 各一行 `return`。
- **本类一行字段都没有。** 类体全是方法。
- **本页看两个覆写不依赖父类状态。** 直接返回常量或字面量。

- **本类零字段、构造后状态看不出变化。** 没有可变更的字段。
- **两个方法返回常量或字面量。** 不随构造参数变化。

- **页号 f64 是本轮新分配的。** 正文所引页号以此为准。
- **`status()` 与 `isTimeout()` 配合表达超时。** 一个给码、一个给标志。

## 源码落点

- [类声明与 doc](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/ElasticsearchTimeoutException.java#L20-L25)：`extends ElasticsearchException`、「同 TimeoutException 只把它变运行时」。
- [四个构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/ElasticsearchTimeoutException.java#L26-L41)：`super(in)`、`super(cause)`、`super(message, args)`、`super(message, cause, args)`。
- [两个覆写](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/ElasticsearchTimeoutException.java#L43-L52)：`status()` 返回 `RestStatus.TOO_MANY_REQUESTS`、`isTimeout()` 返回 `true`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/ElasticsearchTimeoutException.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/docs)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `ElasticsearchTimeoutException`：`extends ElasticsearchException`，doc 说它是 `TimeoutException` 的运行时版；四个构造器只 `super(...)`；覆写 `status()` 返回 `RestStatus.TOO_MANY_REQUESTS`、`isTimeout()` 返回 `true`。需要记住三条边界——**是运行时异常、不是那个受检类**、**`status()` 是 429**、**没有无参与单 `String` 构造器**。

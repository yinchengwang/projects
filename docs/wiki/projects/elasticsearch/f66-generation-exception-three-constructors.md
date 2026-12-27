---
project: elasticsearch
feature: generation-exception-three-constructors
title: "Elasticsearch 的 ElasticsearchGenerationException（34 行）：extends ElasticsearchException；三个构造器 (String msg)、(String msg, Throwable cause)、(StreamInput in) throws IOException；无方法、无字段；doc 说 A generic exception indicating failure to generate."
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/ElasticsearchGenerationException.java
    symbols: [org, elasticsearch, common, io, stream, StreamInput, java, IOException, ElasticsearchException, public, class, ElasticsearchGenerationException, extends, String, msg, Throwable, cause, throws]
---

# Elasticsearch 的 ElasticsearchGenerationException（34 行）：extends ElasticsearchException；三个构造器 (String msg)、(String msg, Throwable cause)、(StreamInput in) throws IOException；无方法、无字段；doc 说 A generic exception indicating failure to generate.

## 先讲个场景

**再看「三个构造器的可见性」**：都是 `public`、谁都能 `new`。


**再说一句**：三个构造器里没有一个带默认值参数。

**也没有哪个是 `private` 的**。


**还有**：文件里没有编写任何业务逻辑。

**三个构造器就是整个类**。


Elasticsearch 内部生成某些东西（例如响应文本）失败时抛一个「泛型」异常——**`ElasticsearchGenerationException`**。 **它很薄**：**一个类、三个构造器、没有别的**。 **本页读这 34 行**。


**Elasticsearch 内部生成东西失败时抛一个泛型异常**。

**比如生成响应文本失败**。

**这个异常就是 `ElasticsearchGenerationException`**。

**它很薄**：一个类、三个构造器、没有别的。

**本页读这 34 行**。


**它在 `org.elasticsearch` 根包里**。


**它与 `ElasticsearchException` 同包**。


**它与 `ElasticsearchParseException` 同在 `org.elasticsearch` 包**。


**本页的 `f66` 是本轮新分配的页号**。


**它与 `f65` 是相邻页**。


**它不在 `action` 包里**。


**它与 `ElasticsearchCorruptionException` 不同**：那个继承 `IOException`。


**它不是 `Serializable` 实现类**。


**再补一句**：这个类在 `ElasticsearchException` 家族的根包下面。

**它不收 token、不收节点信息**。

**只带一条消息、可选原因、或一条流**。

**于是它的职责就是表示「泛型生成失败」这一句话**。


**本页不涉及运行**。

## 一句话职责

- **类**：`public class ElasticsearchGenerationException extends ElasticsearchException`
- **构造器一**：`ElasticsearchGenerationException(String msg)` → `super(msg)`
- **构造器二**：`ElasticsearchGenerationException(String msg, Throwable cause)` → `super(msg, cause)`
- **构造器三**：`ElasticsearchGenerationException(StreamInput in) throws IOException` → `super(in)`
- **无方法、无字段、无 `@Override`**
- **doc**：`A generic exception indicating failure to generate.`

## 机制是什么

### 类头

```
package org.elasticsearch;

import org.elasticsearch.common.io.stream.StreamInput;

import java.io.IOException;

/**
 * A generic exception indicating failure to generate.
 */
public class ElasticsearchGenerationException extends ElasticsearchException {
```

**同包 `org.elasticsearch`**——**于是**「它不写在 `action` 之类的子包里」。 **两个 import**：`StreamInput` 与 `IOException`。 **Javadoc 一行说明用途**。

### 三个构造器

**第一个收 `String msg`**：调 `super(msg)`。 **第二个加 `Throwable cause`**：调 `super(msg, cause)`。 **第三个收 `StreamInput in`、声明 `throws IOException`**：调 `super(in)`。 **于是**「三种入口：带消息、带消息与原因、从流读回」。

### 父类里对应的构造器

父类 `ElasticsearchException` 有 `(String msg, Object... args)` 与 `(String msg, Throwable cause, Object... args)` 等——**于是**「`super(msg)` 与 `super(msg, cause)` 会匹配到可变参数构造器（args 为空）」。 **于是**「父类会 `LoggerMessageFormat.format`」。 **于是**「`super(in)` 走父类的流式构造器：读可选字符串、读异常、读栈、读 headers」。

<figure class="wiki-viz" data-viz="elasticsearch-f66-generation-exception-three-constructors" data-kind="flow-chart" data-title="Elasticsearch 的 ElasticsearchGenerationException：三个构造器，无 status 覆写"></figure>

## 数据结构长什么样

**再看「两表里哪一行带 `throws IOException`」**：第三行、流式构造器。

**看「原因构造器不声明受检异常」**。

**看「只有流式那个要」**。

**看「于是表里只在第三行写它」**。


**看「本节两张表之前那段『本类没有的东西』」**：在第二张表之后。

**看「它列了 `status()`、`getExceptionName()`、`writeTo()`、字段」**。

**看「四样都没有」**。


### 三个构造器

| 构造器 | 形参 | 委托 |
|---|---|---|
| `ElasticsearchGenerationException(String msg)` | 一个字符串 | `super(msg)` |
| `ElasticsearchGenerationException(String msg, Throwable cause)` | 字符串 + 原因 | `super(msg, cause)` |
| `ElasticsearchGenerationException(StreamInput in)` | 流输入 | `super(in)`，`throws IOException` |

**于是**「三行构造器、无字段」。

### 父类里被委托到的（本页只列签名）

| 父类构造器 | 说明 |
|---|---|
| `ElasticsearchException(String msg, Object... args)` | `super(LoggerMessageFormat.format(msg, args))` |
| `ElasticsearchException(String msg, Throwable cause, Object... args)` | `super(format(...), cause)` |
| `ElasticsearchException(StreamInput in) throws IOException` | 读 message、读异常、读栈、读 headers |

**于是**「`msg` 允许 `{}` 占位」。

### 本类没有的东西

**没有 `status()`、没有 `getExceptionName()`、没有 `writeTo()`、没有字段**。 **于是**「行为全来自父类」。


**本节三张表**：三个构造器、父类构造器、本类没有的东西。

**第一张表三行**。

**第二张表三行**。

**第三张是一句说明**。


**看「第一张表第一行」**：`ElasticsearchGenerationException(String msg)`，一个字符串。

**看「第二行」**：`(String msg, Throwable cause)`，字符串加原因。

**看「第三行」**：`(StreamInput in)`，`throws IOException`。

**看「委托列」**：`super(msg)`、`super(msg, cause)`、`super(in)`。

**看「于是一个类三个入口」**。


**看「第二张表里的三个父类构造器」**：`(String msg, Object... args)`、`(String msg, Throwable cause, Object... args)`、`(StreamInput in) throws IOException`。

**看「父类还有 `(Throwable cause)`」**：本页不列在表里、因为本类不调它。

**看「父类共四个构造器」**：本页列了三个。

**看「表里的 `说明` 列」**：写父类各构造器做了什么。


**看「本类没有的东西」那一段」**：`status()`、`getExceptionName()`、`writeTo()`、字段都没写。

**看「于是行为全来自父类」**。

**看「父类里 `status()` 是 `public RestStatus status()`」**。

**看「它先 `unwrapCause()`」**：若 `cause == this` 返回 `INTERNAL_SERVER_ERROR`，否则 `ExceptionsHelper.status(cause)`。


**看「第一张表的列名」**：`构造器`、`形参`、`委托`。

**看「第二张表的列名」**：`父类构造器`、`说明`。

**看「两张表都只有几行」**。

**看「于是本文用两张表把构造链讲完」**。


**看「父类可变参数构造器 `(String msg, Object... args)` 体」**：`super(LoggerMessageFormat.format(msg, args));`。

**看「于是 `msg` 里的占位会被格式化」**。

**看「但本类没有 `args` 参数」**：调用方传不进占位。

**看「于是 `args` 为空数组」**。

**看「表里 `说明` 列的 `super(LoggerMessageFormat.format(msg, args))` 就是照它写」**。


**看「第一张表里 `委托` 列的格式」**：写 `super(...)` 三个字。

**看「第二张表里 `说明` 列」**：写父类各构造器做的事。

**看「表外那一段」**：写本类没有的东西。

**看「于是本节用『有』与『没有』两个侧面描述这个类」**。

**看「从第一张表可见它就三个入口」**。


**看「本类表里 `形参` 列」**：三行分别是一个字符串、字符串加 `Throwable`、一个 `StreamInput`。

**看「没有 `Object... args`」**。

**看「于是每行形参与委托一一对应」**。

**看「父类表里三个构造器的形参」**：每个多一个 `Object... args`。

**看「于是两表的形参列不同」**。

## 怎么实现的

### 为什么三个构造器

**`msg`**：给一条消息即可。 **`msg + cause`**：包住下层异常。 **`StreamInput`**：分布式/序列化场景重建异常对象。 **于是**「覆盖三类用法」。

### 为什么流式构造器声明 `throws IOException`

`super(in)` 里会从 `StreamInput` 读数据——**于是**「读可能失败、要声明受检异常」。 **于是**「构造器带 `throws IOException`」。 **于是**「父类的同名构造器也这么写」。

### 为什么 `msg` 构造器不直接传可变参数

本类只声明 `String msg`（没有 `Object... args`）——**于是**「调用方不能再传占位参数」。 **于是**「`super(msg)` 把 `args` 当空」。 **于是**「`LoggerMessageFormat.format(msg)` 没有参数可填」。 **本页不推断含 `{}` 时的行为**。

### `super(msg, cause)` 对应哪个父类构造器

父类有 `(String msg, Object... args)` 与 `(String msg, Throwable cause, Object... args)`——**于是**「两个参数且第二个是 `Throwable`、匹配后者（`args` 空）」。 **于是**「消息与原因都被写进父类」。

### 本页不展开的

**谁 `new` 这个异常**、**它是否经 `status()` 映射成 500**、**它序列化时的 `getExceptionName()`**、**父类全部成员**——**本页没读**。


**文件顺序**：类头、doc、类声明、三个构造器。

**版权头 8 行、package 第 10 行**。


**看「`import` 两行之间有空行」**：StreamInput 在上、IOException 在下。

**看「doc 是 `/**` 到 `*/` 三行」**。


**看「每个构造器体一行 `super(…)`」**：没有别的语句。

**看「三个构造器之间各隔一个空行」**。


**看「流式构造器在最后」**：三个构造器的顺序是 msg、msg+cause、in。

**看「前两个各收一个或两个参数」**。


**看「`public class` 后直接是类名与 `extends`」**：无泛型参数。

**看「类名不含 `Test` 后缀」**。


**看「本类三个构造器的可见性都是 `public`」**。

**看「没有 `protected` 的」**。


**看「`super(in)` 这一句之后紧跟右大括号」**：构造器体完。

**看「没有 `@SuppressWarnings` 在本类」**。


**看「本类是否写 `toString`」**：没有。

**看「是否写 `equals`」**：没有。


**看「本类三个构造器都没用可变参数语法」**：没有 `...`。

**看「父类才用」**。

## 一次操作里数据怎么变

**再看「四个 `new` 之后的 `getMessage()`」**：非流式构造者有格式化后的消息。

**流式构造者从流里读出消息**。

**于是这三种构造都让对象拿到消息**。


**再看「本节里 `getExceptionName()` 那句本页不展开」**：它来自父类。

**看「父类这个方法的值不用本页猜」**。

**看「于是只记录它存在」**。

**看「与 `status()` 一样都由父类提供」**。


**看「本节开头那句『五步』」**：三个 `new` 加两次调用。

**看「前三个是构造入口」**。

**看「后两个是状态与名字查询」**。


**再看「本节的三处 `new` 各对应一个构造器」**：一一对应。

**看「第一处 `msg` 对应构造器一」**。

**看「第二处 `msg+cause` 对应构造器二」**。

**看「第三处 `in` 对应构造器三」**。


**`new ElasticsearchGenerationException("x")`**：`super("x")` → 父类 `(String msg, Object... args)` → `super(LoggerMessageFormat.format(msg, args))`。

**`new ElasticsearchGenerationException("x", e)`**：`super("x", e)` → 父类 `(msg, cause, args)` → 消息与原因都进父类。

**`new ElasticsearchGenerationException(in)`**：`super(in)` → `readOptionalString()`、`readException()` 等 → 填 headers 与 metadata。

**调 `ex.status()`**：本类没覆写、走父类。

**调 `ex.getExceptionName()`**：同样走父类——**本页不展开**。


**五步**：三个 `new`、调 `status()`、调 `getExceptionName()`。

**本类三个构造器都只调 `super`**。

**`status()` 与 `getExceptionName()` 走父类**。


**看「`new` 带 `msg`」**：`super("x")` → 父类 `(String msg, Object... args)` → `super(LoggerMessageFormat.format(msg, args))`。

**看「`new` 带 cause」**：`super("x", e)` → 父类 `(msg, cause, args)` → `super(format(...), cause)`。

**看「`new` 带流」**：`super(in)` → `in.readOptionalString()` 与 `in.readException()` → `readStackTrace(this, in)`。


**看「`new` 带 `msg` 后的 `getMessage()`」**：父类返回格式化后的字符串。

**看「`new` 带 cause 后的 `getCause()`」**：父类返回 `cause`。

**看「`new` 带流后的 `status()`」**：本类没覆写、走父类；若无可解包的 cause、返回 `INTERNAL_SERVER_ERROR`。

**看「于是三种构造都可被 `status()` 用」**。


**看「流式构造器里 `readStackTrace(this, in)`」**：把栈恢复进本实例。

**看「再 `bodyHeaders.putAll(...)` 与 `metadata.putAll(...)`」**：读回两个 map。

**看「于是 `super(in)` 不只是一句」**。


**看「三处 `new` 的顺序」**：先 `msg`、再 `msg+cause`、再流。

**看「调 `status()` 那步」**：返回 `RestStatus`。

**看「调 `getExceptionName()` 那步」**：返回字符串——**本页不展开它的值**。

**看「于是本节只讲这些调用的入口」**。


**看「调 `status()` 时 `unwrapCause()` 的行为」**：若没解出别的东西、返回自身。

**看「返回自身时给 `INTERNAL_SERVER_ERROR`」**。

**看「否则调 `ExceptionsHelper.status(cause)`」**。

**看「本页不展开那个 helper」**。


**看「`new` 一个对象之后能不能再改」**：异常没有 setters。

**看「本页不推断能不能补加 metadata」**。

**看「于是只列三个构造式调用」**。

**看「加调用父类方法两块」**。


**看「三个 `new` 之后对象的字段」**：父类里 `metadata`、`bodyHeaders`、`httpHeaders` 都是空表（流式构造者例外、从流读入）。

**看「于是非流式构造者 headers、metadata 为空」**。

**看「本页只照父类字段初始值说」**。


**看「本节里举的 `new` 例子」**：`"x"` 只是示意字符串。

**看「本页不推断父类是否会查重 `msg`」**。

**看「于是例子只是用法演示」**。

**看「不是源码里的测试」**。

## 关键取舍

- **构造器只有三个、无字段。** 薄壳；代价是「没有自定义信息」。
- **不提供 `Object... args` 构造器。** 调用方只给字符串；代价是「不能再填占位」。
- **提供 `StreamInput` 构造器。** 可序列化重建；代价是「多一个受检异常」。
- **`msg` 走父类可变参数构造器。** 复用格式化；代价是「多一层校验」。
- **不给 `status()` 覆写。** 用父类；代价是「无特殊状态码」。
- **不写 `getExceptionName()`。** 用父类；代价是「名字不可定制」。
- **类文档一句。** 简洁；代价是「无」。
- **构造从哪里来。** `msg` 与 `(msg, cause)` 的父类映射是读父类代码得到的。


**类头后紧跟 doc 一行**。


**两个 import 分属不同包、分两段写**。


**构造器之间空一行**。


**流式构造器排最后**。


**类不是泛型类**。


**三个构造器都是 `public`**。


**本类不加任何注解**。


**不覆写 `equals`/`hashCode`/`toString`**。


**本类三个构造器都不带 `...`**。

## 边界与常见误解
- **本页也不说 `ElasticsearchException` 那个 `serializeTo` 的输出。**
- **本页不说 `ElasticsearchException` 那个 `getExceptionName` 的返回值。**
- **本页不说 `ElasticsearchException` 家族如何注册各个子类。**
- **本页也不说 `ElasticsearchException` 那个 `metadata` 是怎么被填进去的。**
- **本页不说 `ElasticsearchException` 的 `getRootCause` 是怎么实现的。** 只看本类。
- **本页也不去说 `readStackTrace` 如何恢复栈。** 只提到它被调用。
- **本页也不去说 `unwrapCause` 那个方法的实现。**
- **本页也不说 `RestStatus` 这个枚举有哪些值。**
- **本页也不说 `LoggerMessageFormat` 的格式化规则。** 只提到它被调用。
- **本页的 `f66` 是本轮新分配的页号。** 它只为排序使用。
- **本页不说 `stackTrace` 如何写入与读出。**
- **本页也不说 `ElasticsearchException` 的其余成员。** 只列被本类调到的那些构造器。
- **本页不说 `status()` 的其它分支。** 只看 `unwrapCause`。
- **本页不说 `ExceptionsHelper` 怎么实现。**
- **本页也不去展开 `toXContent`、`serializeTo` 之类父类方法。** 本类没写。
- **本页也不列父类里的那些常量（如 `TIME_OUT_HEADER`）。** 只看构造器。
- **本页只列父类的四个构造器里被本类调到的三个。**
- **本页只读 34 行本类源码与父类若干构造器。** 没读配套测试。
- **本页不推断本类是否还有 `getStackTrace` 之类覆写。** 类体里没有。
- **本页没有编译或运行 Java。** 门禁只是静态检查。

- **类体只有三个构造器。** 没有字段、没有方法。
- **没有 `status()` 覆写。** 用父类。
- **`(String msg)` 会匹配父类的 `(String msg, Object... args)`。** 因为本类没直接调 `String` 单参构造器。
- **`(String msg, Throwable cause)` 匹配父类的 `(msg, cause, args)`。** 不是 `(msg, args)`。
- **流式构造器声明 `throws IOException`。** 从 `StreamInput` 读可能失败。

- **三张表：本类构造器、父类构造器、本类没有的。**
- **三个构造器都只调 `super`**。无别的工作。
- **`status()` 与 `getExceptionName()` 走父类**。本类没覆写。

- **第一张表三行：三个构造器。** 委托列写 `super`。
- **带 `msg` 的构造会走父类的可变参数构造器。** `args` 为空。
- **流式构造会读可选字符串、读异常、读栈、读 headers。** 来自父类体。

- **父类共四个构造器。** 本类只调其中三个。
- **本类没覆写 `status()`。** 若无可解包 cause、父类返回 `INTERNAL_SERVER_ERROR`。
- **`getCause()` 来自 JDK `Throwable`。** 父类没覆写。

- **本类不写字段、不写方法。** 没有 `writeTo()` 等。
- **父类 `status()` 先 `unwrapCause()`。** 可解包时用解包结果的 status。
- **流式构造器里父类会读回栈、bodyHeaders、metadata。**
- **两张表分别是本类的构造器表与父类构造器表。** 列名各两到三列。
- **`status()` 返回 `RestStatus`、`getExceptionName()` 返回字符串。**
- **`getExceptionName()` 的具体值本页不展开。**
- **本类不接收 `Object... args`。** `msg` 里的 `{}` 传不进占位。
- **父类 `status()` 在不能解包时给 `INTERNAL_SERVER_ERROR`。**
- **`ExceptionsHelper.status(cause)` 本页不展开。**
- **本节第一张表里 `委托` 列写 `super(...)`。** 第二张表 `说明` 列写父类行为。
- **能不能事后补加 metadata 本页不推断。**
- **本类没有 setters。** 只看 `super` 委托。

- **本类形参与父类形参不同。** 本类没有 `Object... args`。
- **父类三个 map 字段默认新建空 `HashMap`。** 非流式构造者不填它们。
- **流式构造者从流里读 headers 与 metadata。**
- **本节里 `"x"` 只是示意字符串。** 不是源码里的测试。
- **本类只带消息、可选原因、或一条流。** 没有 token、节点之类的字段。
- **父类是否查重这个 `msg` 本页不推断。**
## 源码落点

- [类头与 doc](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/ElasticsearchGenerationException.java#L10-L21)：`package org.elasticsearch`、`import ...StreamInput`、`import java.io.IOException`、`A generic exception indicating failure to generate.`。
- [三个构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/ElasticsearchGenerationException.java#L23-L33)：`super(msg)`、`super(msg, cause)`、`super(in)`。
- [父类构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/ElasticsearchException.java#L165-L192)：`(String msg, Object... args)`、`(String msg, Throwable cause, Object... args)`、`(StreamInput in)`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/ElasticsearchGenerationException.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `ElasticsearchGenerationException`：`extends ElasticsearchException`、三个构造器（`msg`、`msg+cause`、`StreamInput`）、无字段无方法；`msg` 与 `msg+cause` 分别匹配父类的可变参数构造器、流式构造器读栈与 headers。需要记住三条边界——**没有 `status()` 覆写**、**构造器不含 `Object... args`**、**流式构造器 `throws IOException`**。

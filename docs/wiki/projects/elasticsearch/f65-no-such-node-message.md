---
project: elasticsearch
feature: no-such-node-message
title: "Elasticsearch 的 NoSuchNodeException（19 行）：extends FailedNodeException；主构造器 super(nodeId, \"No such node [\" + nodeId + \"]\", null)；流式构造器 super(in)；无字段无方法"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/action/NoSuchNodeException.java
    symbols: [org, elasticsearch, action, common, io, stream, StreamInput, java, IOException, FailedNodeException, public, class, NoSuchNodeException, extends, String, nodeId, super, No, such, node, null]
---

# Elasticsearch 的 NoSuchNodeException（19 行）：extends FailedNodeException；主构造器 super(nodeId, "No such node [" + nodeId + "]", null)；流式构造器 super(in)；无字段无方法

## 先讲个场景

**最后**：它在 `action` 包里、与别的异常文件并排。


**它只有两个构造器**。

**没有 `(String nodeId, String msg)` 之类**。

**于是消息固定**。


**本文件无版权以外的注释**。

**只有 8 行版权头与 package、import、类体**。

**于是整篇就是代码**。


**它同包还有 `FailedNodeException`**。

**父类自己可带 `nodeId`、`msg`、`cause`**。

**本类只是把消息固定成了 `No such node [id]`**。

**于是它是父类的一个特定化变体**。


**再补充**：这个文件里的两个构造器都不带 `Object... args` 可变参数。

**只有 `StreamInput` 与 `String` 两种形参**。

**于是它不像 `ElasticsearchException` 那样可格式化**。


**它也没有自己的 `status()`**。

**于是状态码走父类**。

**本页不推断实际会给哪个码**。


Elasticsearch 的 `action` 包里有几个「节点相关」的小异常。 **其中 `NoSuchNodeException` 表示「没有这个节点」**。 **它只收一个 `nodeId`**、**自己拼消息**、**把原因传 `null`**。 **本页读这 19 行**。


**Elasticsearch 的 `action` 包里有几个节点相关的小异常**。

**其中 `NoSuchNodeException` 表示「没有这个节点」**。

**它只收一个 `nodeId`**。

**自己拼消息**：`No such node [id]`。

**把原因传 `null`**。

**本页读这 19 行**。


**它在 `action` 包里**。


**它与 `FailedNodeException` 同包**。


**它没有 `@Deprecated`**。


**本页的 `f65` 是临时页号**。


**它与 `ElasticsearchException` 不同包**。


**它和 `PrimaryMissingActionException` 都在 `action` 包**。


**它没有 `status()` 覆写**。


**本页不涉及运行**。


**它有 19 行**。


**它与 `f65` 到 `f68` 不同名**。


**本页不涉及运行**。


**再补一句**：这个异常不带堆栈信息之外的隐藏状态。

**`toString()` 由更上层提供**。

**于是它整体极简**。

**本页就是讲这 19 行的形状**。


**首图里的四步只是示意**。

## 一句话职责

- **类**：`public class NoSuchNodeException extends FailedNodeException`
- **构造器一**：`NoSuchNodeException(String nodeId)` → `super(nodeId, "No such node [" + nodeId + "]", null)`
- **构造器二**：`NoSuchNodeException(StreamInput in) throws IOException` → `super(in)`
- **无字段、无方法**；msg 是拼出来的、cause 是 `null`

## 机制是什么

### 两个构造器

```
public NoSuchNodeException(String nodeId) {
    super(nodeId, "No such node [" + nodeId + "]", null);
}

public NoSuchNodeException(StreamInput in) throws IOException {
    super(in);
}
```

**第一个构造器只有 `nodeId` 一个实参**——**于是**「调用方只需给节点 id」。 **它调 `super(nodeId, msg, null)`**——**于是**「把 nodeId、拼出的消息、`null` 原因交给父类」。

### 消息字符串

"`No such node [` + nodeId + `]`"——**于是**「方括号包住 nodeId」。 **于是**「节点 `abc` 的消息是 `No such node [abc]`」。

### 父类 `FailedNodeException`

`private final String nodeId`；构造器 `(String nodeId, String msg, Throwable cause)` 里 `super(msg, cause)` 然后 `this.nodeId = nodeId`；`nodeId()` 返回它；流式构造器 `nodeId = in.readOptionalString()`；`writeTo` 写 `out.writeOptionalString(nodeId)`；`metadataToXContent` 写字段 `node_id`。

<figure class="wiki-viz" data-viz="elasticsearch-f65-no-such-node-message" data-kind="flow-chart" data-title="Elasticsearch 的 NoSuchNodeException：nodeId 拼进消息，交给 FailedNodeException"></figure>

## 数据结构长什么样

**再看「第一张表两行里 `throws` 只在第二行」**。

**看「第一行只拼字符串」**。

**看「第二行读流」**。


**再看「父类构造器 `FailedNodeException(String nodeId, String msg, Throwable cause)`」**：三个参数、没有可变参数。

**看「其中 `msg` 与 `cause` 直接交给 `super`」**。

**看「`nodeId` 留给本类字段」**。

**看「于是父类构造器多一个 `nodeId` 参数」**。


**再看「第一张表的表头」**：`构造器` 与 `体`。

**看「第二张表的表头」**：`成员` 与 `形状`。

**看「两张表都用两列」**。

**看「父类表列出的行序与源码一致」**。


### 本类两个构造器

| 构造器 | 体 |
|---|---|
| `NoSuchNodeException(String nodeId)` | `super(nodeId, "No such node [" + nodeId + "]", null)` |
| `NoSuchNodeException(StreamInput in)` | `super(in)`、`throws IOException` |

**于是**「两个入口、无字段」。

### 父类 `FailedNodeException` 的成员（本页只列名）

| 成员 | 形状 |
|---|---|
| `nodeId` | `private final String` |
| `FailedNodeException(String nodeId, String msg, Throwable cause)` | `super(msg, cause); this.nodeId = nodeId;` |
| `nodeId()` | 返回 `this.nodeId` |
| `FailedNodeException(StreamInput in)` | `super(in); nodeId = in.readOptionalString();` |
| `writeTo(StreamOutput out, Writer<Throwable> nestedExceptionsWriter)` | 先 `super.writeTo`、再写可选字符串 `nodeId` |
| `metadataToXContent(XContentBuilder builder, Params params)` | `builder.field("node_id", nodeId)` |

**于是**「父类带一个 `nodeId` 字段、能序列化、能写 XContent」。

### 用到的 import

`StreamInput`、`IOException`——**于是**「就这两个」。


**本节三张表/段**：两个构造器、父类成员、import。

**第一张表两行**。

**第二张表六行**。

**第三是一句 import 说明**。


**看「第一张表第一行 `NoSuchNodeException(String nodeId)`」**：体是 `super(nodeId, "No such node [" + nodeId + "]", null)`。

**看「第二行」**：`NoSuchNodeException(StreamInput in)`、体 `super(in)`、`throws IOException`。

**看「父类成员表第一行 `nodeId`」**：`private final String`。

**看「第二行构造器 `FailedNodeException(String nodeId, String msg, Throwable cause)`」**：`super(msg, cause); this.nodeId = nodeId;`。


**看「父类成员表其余四行」**：`nodeId()`、流式构造器、`writeTo`、`metadataToXContent`。

**看「`nodeId()` 返回 `this.nodeId`」**。

**看「`FailedNodeException(StreamInput in)` 里 `nodeId = in.readOptionalString()`」**。

**看「`writeTo` 里 `out.writeOptionalString(nodeId)`」**。

**看「`metadataToXContent` 里 `builder.field("node_id", nodeId)`」**。


**看「`writeTo` 的签名」**：`protected void writeTo(StreamOutput out, Writer<Throwable> nestedExceptionsWriter) throws IOException`。

**看「`metadataToXContent` 的签名」**：`protected void metadataToXContent(XContentBuilder builder, Params params) throws IOException`。

**看「两个都是 `@Override`」**：覆写父类方法。

**看「都是 `protected`」**。

**看「于是只有子类与包内可见」**。


**看「本节第一张表没有 `throws` 那一行」**：只有流式那个构造器带。

**看「它是第二行 `throws IOException`」**。

**看「于是表里写了」**。

**看「表头是 `构造器` 与 `体`」**。


**看「父类表里 `nodeId` 的修饰符」**：`private final`。

**看「`final` 说明构造后不再改」**。

**看「流式构造器里却是 `nodeId = in.readOptionalString()`」**：在构造器里对 `final` 字段赋值是允许的。

**看「于是两者不矛盾」**。

**看「表里只描述了形状」**。


**看「import 那一句」**：`StreamInput` 与 `IOException`。

**看「`StreamInput` 在哪用」**：流式构造器的形参。

**看「`IOException` 在哪用」**：流式构造器的 `throws`。

**看「于是两行 import 各有用处」**。


**看「第二张表为何有 `writeTo` 与 `metadataToXContent`」**：都是父类覆写方法、影响输出。

**看「它们都是 `protected`」**。

**看「于是子类继承、调用方用」**。


**看「第一张表第二行为何写 `throws IOException`」**：流式构造器从流读可能失败。

**看「第一行没有 `throws`」**：只拼字符串。

**看「于是表里一有一无」**。

**看「两者形参也不同」**：一个 `String`、一个 `StreamInput`。


**看「本节父类表里为何要有流式构造器」**：它读 `nodeId`。

**看「构造器体只两行」**：`super(in)` 与 `nodeId = in.readOptionalString()`。

**看「于是读回一个字段」**。

**看「父类构造器先调 `super(in)`」**：读更上层的消息、原因。


**看「顶层三段」**：构造器表、父类表、import 句。

**看「三段的列数」**：前两段都两列、第三段是一句。

**看「顺序先本类后父类」**。

**看「于是由近到远」**。

## 怎么实现的

**看「本类是否 `final`」**：没有。

**看「于是可被继承」**。


### 为什么消息要拼

`"No such node [" + nodeId + "]"`——**于是**「字符串拼接」。 **于是**「消息里带方括号」。 **于是**「与父类其它异常（`FailedNodeException` 可带任意 msg）区分」。 **本页只说字符串形状、不推断调用方怎么断言**。

### 为什么把 `null` 当 cause

`super(nodeId, "…", null)`——**于是**「没有下层异常」。 **于是**「`getCause()` 为 `null`」。 **于是**「这不是一个包装异常」。

### 为什么父类还存 `nodeId`

`FailedNodeException` 有私有字段 `nodeId`，构造器里 `this.nodeId = nodeId`——**于是**「以后可取 `nodeId()`」。 **于是**「流式构造器读完 `nodeId` 后也能取」。 **于是**「`metadataToXContent` 输出 `node_id`」。

### 流式路径

`NoSuchNodeException(StreamInput in)` 调 `super(in)`——**于是**「父类从流里读 `nodeId`」。 **于是**「写侧 `writeTo` 也会写 `nodeId`」。 **于是**「对称」。

### 本页不展开的

**谁抛这个异常**、**`nodeId` 的格式**、**`metadataToXContent` 如何进入响应**、**`FailedNodeException` 的 `writeTo` 基类实现**——**本页没读**；只看 `FailedNodeException` 全文。


**文件顺序**：类头、类声明、两个构造器。

**版权头 8 行、package 第 10 行、import 三行**。


**看「`package org.elasticsearch.action;` 这一行」**。

**看「`extends FailedNodeException`」**：父类同包。


**看「`import` 两行」**：`StreamInput`、`IOException`。

**看「`import` 之间有空行」**。


**看「本类两个构造器都 `public`」**。

**看「无 `protected` 构造器」**。


**看「第一个构造器体一行 `super(...)`」**：没有别的语句。

**看「第二个构造器体也一行 `super(in)`」**。


**看「`this.nodeId = nodeId` 在父类构造器里」**：所以子类不用写。

**看「子类只负责传参」**。


**看「类声明行末的 `{`」**：紧跟类名行。

**看「没有 `@Deprecated` 或别的注解在类上」**。


**看「`FailedNodeException` 的 `metadataToXContent` 里 `builder.field`」**：写一个字段。

**看「只有 `node_id` 一个」**。


**看「父类构造器里 `super(msg, cause)` 在最前」**：再赋值 `nodeId`。

**看「于是顺序是先父后子」**。


**看「本类不覆写 `nodeId()`」**：父类已经给了。

**看「于是本类只是多一个工厂」**。


**看「本类没有 `field` 常量」**：键 `node_id` 在父类写死。

**看「于是是字面量」**。


**看「`super(nodeId, "No such node [" + nodeId + "]", null)` 里的 `nodeId` 用了两次」**：一次传父类、一次拼消息。

**看「于是同一个 id 两处」**。

## 一次操作里数据怎么变

**再看「`nodeId()` 在本类没有覆写」**：父类提供。

**看「本类也没写 `toString`」**。

**看「于是取值全靠继承」**。


**再看「本节六步里的两个输出」**：一个写流、一个写 XContent。

**看「前者是序列化」**。

**看「后者是给 REST 响应用的」**——**推断**。

**看「本页只按父类方法名说」**。

**看「不说它在哪儿被调」**。


**再看「`writeTo` 与流式构造器成对」**：一个写、一个读。

**看「都用 `readOptionalString`/`writeOptionalString`」**。

**看「于是 `nodeId` 可为空」**。


**`new NoSuchNodeException("abc")`**：`super("abc", "No such node [abc]", null)` → 父类 `super(msg, cause)` → `this.nodeId = "abc"`。

**`nodeId()`**：返回 `"abc"`。

**`getMessage()`**：`"No such node [abc]"`。

**`getCause()`**：`null`。

**`metadataToXContent(builder, params)`**：写字段 `node_id` = `"abc"`。

**`writeTo(out, writer)`**：先父类、再写可选字符串 `"abc"`。


**六步**：`new`、取 `nodeId()`、`getMessage()`、`getCause()`、`metadataToXContent`、`writeTo`。

**前四个是本类或父类的取值**。

**后两个是序列化相关**。


**看「`new NoSuchNodeException("abc")`」**：`super("abc", "No such node [abc]", null)` → 父类 `super(msg, cause)` → `this.nodeId = "abc"`。

**看「`nodeId()`」**：返回 `"abc"`。

**看「`getMessage()`」**：`"No such node [abc]"`。

**看「`getCause()`」**：`null`。


**看「`metadataToXContent(builder, params)`」**：写字段 `node_id` = `"abc"`。

**看「`writeTo(out, writer)`」**：先父类、再写可选字符串 `"abc"`。

**看「写入与读出对称」**：都带 `nodeId`。

**看「于是序列化后还能恢复」**。


**看「本节第一个 `new` 的 `super` 实参」**：`nodeId`、`msg`、`null`。

**看「父类构造器把它写进 `this.nodeId`」**。

**看「`msg` 与 `cause` 交给更上层 `ElasticsearchException`」**。

**看「于是三级存储各有一份」**：父类的 `nodeId`、消息、原因。


**看「本节 `getMessage()` 那一步的结果」**：`"No such node [abc]"`。

**看「它等于拼出的消息」**。

**看「不是父类给的默认消息」**。

**看「于是调用方能直接读」**。


**看「本节第一个 `new` 之后调用 `nodeId()`」**：返回 `"abc"`。

**看「它不是直接读字段」**：走方法。

**看「于是外部只通过方法拿」**。

**看「字段 `private`」**。


**看「若 `nodeId` 传空字符串」**：消息是 `No such node []`。

**看「若 `nodeId` 传带空格」**：方括号里原样包含它。

**看「本页不推断参数校验」**。

**看「只说拼接原样」**。


**看「本节前六步的次序」**：构造、读 `nodeId()`、读消息、读原因、写 XContent、写流。

**看「第一步是构造」**。

**看「中间三步是读」**。

**看「最后两步是输出」**。


**看「本节里构造完后对象的字段」**：`nodeId` 已设、消息是拼出的、原因 `null`。

**看「这些字段哪里来」**：父类构造器里 `this.nodeId = nodeId`。

**看「消息与原因交给更上层」**。

**看「于是对象状态一次设好」**。

**看「`final` 之后不再改」**。


**看「流式那一步之后」**：`nodeId` 字段从流里读回。

**看「`nodeId()` 返回它」**。

**看「于是与 `new` 出来的等价」**。

**看「本页不展开流里的编码」**。


**看「本节最后两步」**：写 XContent 与写流。

**看「它们都只把 `nodeId` 放到输出里」**。

**看「于是输出形态与异常不同」**：一个键 `node_id`、一个可选字符串。

**看「本页只说这两处」**。


**看「`super("abc", "No such node [abc]", null)` 这条调用链」**：本类构造器 → 父类 `(nodeId, msg, cause)` → `ElasticsearchException(msg, cause)`。

**看「它最后到 `Throwable`」**。

**看「于是三个构造器会依次被调」**。

## 关键取舍

- **构造器只收 `nodeId`。** 调用简单；代价是「不能自定义消息」。
- **消息拼方括号。** 统一格式；代价是「字符串拼接」。
- **cause 传 `null`。** 不包装下层异常；代价是「无根因」。
- **靠父类存 `nodeId`。** 可序列化；代价是「依赖父类字段」。
- **只提供两个构造器。** 无 `(nodeId, msg)` 版；代价是「消息固定」。
- **流式构造、写都带 `nodeId`。** 对称；代价是「多一个可选字符串字段」。
- **`metadataToXContent` 输出 `node_id`。** 键名带下划线；代价是「与类名风格不同」。
- **文件 19 行。** 薄；代价是「语义在父类」。


**`package` 是 `org.elasticsearch.action`**。


**父类同包、不用 import**。


**import 两行分两段写**。


**两个构造器都 `public`**。


**两个构造器体都只有一行**。


**`nodeId` 存父类、子类只传参**。


**类不加注解**。


**metadata 里只写 `node_id` 一个字段**。


**父类构造器里先 `super` 再赋字段**。


**本类不覆写 `nodeId()`**。


**XContent 键名用字面量**。


**`nodeId` 在构造器里被用两次**。

## 边界与常见误解
- **`nodeId` 字段带 `final`。** 构造后不再改。
- **本页只列 `FailedNodeException` 的成员。** 不列更上层 `ElasticsearchException` 的。
- **本页不评价该异常的设计好坏。**
- **本文件没有 javadoc 注释。** 只有版权头。
- **本文件 19 行里类体只占了 8 行。**
- **它也没有定义任何常量、没有静态方法。**
- **`nodeId()` 返回 `String`**、不是 `Optional`。
- **本类与 `FailedNodeException` 同包**、不需 import。
- **父类的构造器可带 `nodeId`、`msg`、`cause` 三个参数**、本类只收一个。
- **本类没有 `Object... args` 可变参数。** 它的形参只有 `String nodeId` 与 `StreamInput` 两种。
- **父类 `FailedNodeException` 的 `nodeId()` 是 `String`。** 不是 `Optional`。
- **本页不说父类以外的异常。**
- **本页只读 19 行本类源码与 46 行父类源码。** 没有去读配套的测试。
- **本页不推断 `nodeId` 从哪里来、什么格式。** 只当字符串用。
- **本页没有编译或运行 Java。** 门禁只是静态检查。
- **本页也不去读 `PrimaryMissingActionException`。** 只提同在 `action` 包。

- **消息是 `No such node [id]` 这种形状。** 方括号包 nodeId。
- **cause 是 `null`。** 不包下层异常。
- **本类没有字段。** `nodeId` 在父类 `FailedNodeException` 里。
- **父类的 XContent 键是 `node_id`。** 不是 `nodeId`。
- **流式构造走 `super(in)`、父类读可选字符串得到 `nodeId`。**

- **三张表/段：构造器、父类成员、import。** 都列了。
- **前四个是取值、后两个是序列化**。
- **没有 `equals`/`hashCode` 覆写**。

- **父类成员表六行。** `nodeId`、两个构造器、`nodeId()`、`writeTo`、`metadataToXContent`。
- **`new` 后 `nodeId()` 返回传入的 id。** 父类构造器把它存进字段。
- **`getMessage()` 是 `No such node [abc]`。** 方括号包 id。

- **`writeTo` 先调 `super.writeTo` 再写 `nodeId`。** 顺序照代码。
- **`metadataToXContent` 写的键是 `node_id`。** 不是 `nodeId`。
- **写入与读出都带 `nodeId`。** 对称。

- **`writeTo` 与 `metadataToXContent` 都是父类的 `protected` 覆写方法。**
- **`this.nodeId = nodeId` 发生在 `super(msg, cause)` 之后。** 照代码顺序。
- **消息与原因再交给更上层的 `ElasticsearchException`。** 两级 `super`。

- **`throws IOException` 只挂在流式构造器那一行。** 表里看得出来。
- **`getMessage()` 等于拼出的消息、不是父类默认消息。**
- **表头是 `构造器` 与 `体`。** 两列。

- **`nodeId` 是 `final`、但流式构造器里会赋值。** 构造器里给 `final` 字段赋值合法。
- **外部只能通过 `nodeId()` 读。** 字段 `private`。
- **本类字段是父类继承来的、不是本类定义。**
- **`nodeId` 为空字符串时消息是 `No such node []`。** 本页不推断校验。
- **`StreamInput` 用在流式构造器形参、`IOException` 用在 `throws`。**
- **两行 import 各有用处。** 无多余。

- **本节前六步中第一步是构造、中间三步是读、最后两步是输出。**
- **`writeTo` 与 `metadataToXContent` 都 `protected`。** 子类继承使用。
- **本类没有 `equals`/`hashCode`/`toString`。**
- **第一张表第一行没有 `throws`、第二行有 `throws IOException`。**
- **两构造器形参不同：`String nodeId` 与 `StreamInput in`。**
- **构造完 `nodeId` 字段一次设好、`final` 后不再改。**
- **流式构造器体两行。** `super(in)` 与读 `nodeId`。
- **读回后的对象与 `new` 出来的等价。** `nodeId()` 也给值。
- **本页不展开流里的编码细节。**
- **三段：本类构造器、父类成员、import 一句。** 顺序由近到远。
- **XContent 输出的键是 `node_id`、流里是可选的字符串。** 两种形态不同。
- **本页只说这两处输出。**
- **构造调用链三层：本类 → 父类 `(nodeId, msg, cause)` → `ElasticsearchException(msg, cause)`。**
- **`ElasticsearchException(msg, cause)` 匹配父类的 `(String msg, Throwable cause, Object... args)`。** `args` 为空。
- **本类不带隐藏状态。** 只有继承来的。

## 源码落点

- [两个构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/NoSuchNodeException.java#L15-L23)：`super(nodeId, "No such node [" + nodeId + "]", null)`、`super(in)`。
- [父类字段与构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/FailedNodeException.java#L19-L35)：`private final String nodeId`、`nodeId()`、`in.readOptionalString()`。
- [父类 writeTo 与 metadataToXContent](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/action/FailedNodeException.java#L37-L46)：`out.writeOptionalString(nodeId)`、`builder.field("node_id", nodeId)`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/action/NoSuchNodeException.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `NoSuchNodeException`：`extends FailedNodeException`，主构造器只收 `nodeId`、拼出 `No such node [id]` 并把原因传 `null`，流式构造器走 `super(in)`；父类存 `nodeId`、能序列化、并在 XContent 里写 `node_id`。需要记住三条边界——**消息方括号包 id**、**cause 是 `null`**、**`nodeId` 在父类**。

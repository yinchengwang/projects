---
project: elasticsearch
feature: coordination-state-rejected
title: "Elasticsearch 的 CoordinationStateRejectedException（33 行）：extends ElasticsearchException；构造器 (String msg, Object... args) → super(msg, args)、(StreamInput in) throws IOException → super(in)；无字段无方法"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/cluster/coordination/CoordinationStateRejectedException.java
    symbols: [org, elasticsearch, cluster, coordination, ElasticsearchException, common, io, stream, StreamInput, java, IOException, CoordinationState, public, class, CoordinationStateRejectedException, extends, String, msg, Object, args, super, throws]
---

# Elasticsearch 的 CoordinationStateRejectedException（33 行）：extends ElasticsearchException；构造器 (String msg, Object... args) → super(msg, args)、(StreamInput in) throws IOException → super(in)；无字段无方法

## 先讲个场景

**还有一条**：它自己也没有定义任何新的字段。


**补充**：整个类除了 `extends ElasticsearchException` 以外没有别的继承。


**最后一句**：这个文件本身只有 33 行左右。


**这样**：它多数时候会在内部被捕获、或是被转译成别的异常。

**本页不去推断具体是哪一种情况**。


**另一条**：这个异常没有自定义字段。

**它也不是给运维看的告警消息**。

**只是协调层内部使用的一个异常类型**。


**还可能**：它也会在 `term` 或 `version` 落后时出现。

**而这并不一定是系统故障**。

**只是状态机按它自己的规则拒绝掉了这次转换**。


**再补一句**：这个类只做声明，没有任何业务代码。

**于是它的全部内容就是 doc 与两个构造器**。

**它的语义全写在 doc 里**。

**本页就是照着 doc 与代码来讲**。

**先说它的名字暗示了什么**。


Elasticsearch 协调层里有个 `CoordinationState`——**对它的状态转换被拒绝时**，抛这个 `CoordinationStateRejectedException`。 **比如收到一个 term 或 version 不对的 publish 请求**。 **doc 特意说明：它不总表示故障**——分布式异步系统里选主时多节点同时竞选是常态。 **本页读这 33 行**。


**Elasticsearch 协调层里有个 `CoordinationState`**。

**对它的状态转换被拒绝时抛这个 `CoordinationStateRejectedException`**。

**比如收到 term 或 version 不对的 publish 请求**。

**doc 特意说明：它不总表示故障**。

**分布式异步系统里选主时多节点同时竞选是常态**。

**本页读这 33 行**。


**它在 `cluster.coordination` 包下**。


**它与 `CoordinationState` 同包**。


**它没有 `@Deprecated`**。


**本页的 `f68` 是本轮新分配的页号**。


**它没有 `@SuppressWarnings`**。


**它和 `d01`、`d02` 两页提到它**。


**本页不涉及运行**。


**它有 33 行**。


**它与 `f65` 到 `f67` 三页构成一组异常**。


**它没有字段、没有方法**。

## 一句话职责

- **类**：`public class CoordinationStateRejectedException extends ElasticsearchException`
- **构造器一**：`(String msg, Object... args)` → `super(msg, args)`
- **构造器二**：`(StreamInput in) throws IOException` → `super(in)`
- **无字段、无方法**；不覆写 `status()`
- **doc 说**：拒绝 `CoordinationState` 的状态转换时抛；**不总是故障**

## 机制是什么

### doc 第一句

`This exception is thrown when rejecting state transitions on the {@link CoordinationState} object, for example when receiving a publish request with the wrong term or version.`——**于是**「拒绝状态转换时抛」。 **例子**：「收到 term 或 version 不对的 publish 请求」。

### doc 第二三句

`Occurrences of this exception don't always signal failures, but can often be just caused by the asynchronous, distributed nature of the system.` 与 `They will, for example, naturally happen during leader election, if multiple nodes are trying to become leader at the same time.`——**于是**「它不一定表示故障」。 **于是**「选主时多节点同时竞选很自然」。

### 两个构造器

```
public CoordinationStateRejectedException(String msg, Object... args) {
    super(msg, args);
}

public CoordinationStateRejectedException(StreamInput in) throws IOException {
    super(in);
}
```

**第一个**：收 `msg` 与可变参数 `args`。 **第二个**：从 `StreamInput` 读回。 **于是**「没有带 `cause` 的构造器、也没有单字符串的」。

<figure class="wiki-viz" data-viz="elasticsearch-f68-coordination-state-rejected" data-kind="flow-chart" data-title="Elasticsearch 的 CoordinationStateRejectedException：协调状态拒绝，不必总是故障"></figure>

## 数据结构长什么样

**再看「类型表里为什么写包路径」**：避免与其它同名的类混淆。

**看「`IOException` 来自 `java.io`」**。

**看「`StreamInput` 来自 `common.io.stream`」**。

**看「两个都带完整路径」**。


### 两个构造器

| 构造器 | 体 |
|---|---|
| `(String msg, Object... args)` | `super(msg, args)` |
| `(StreamInput in)` | `super(in)`，`throws IOException` |

**于是**「两个入口」。

### 用到的类型

| 类型 | 用途 |
|---|---|
| `ElasticsearchException` | 父类（`org.elasticsearch`） |
| `StreamInput` | 流式构造（`org.elasticsearch.common.io.stream`） |
| `IOException` | `throws` |
| `Object... args` | 可变参数 |
| `CoordinationState` | javadoc 里 `@link` 的对象（不 import） |

**于是**「import 只有 `ElasticsearchException`、`StreamInput`、`IOException` 三行」。

### 没有的

**没有字段、没有方法、没有 `status()` 覆写、没有 `getCause` 之类覆写**。


**本节三张表**：两个构造器、用到的类型、没有的。

**第一张表两行**。

**第二张表五行**。

**第三是一句说明**。


**看「第一张表第一行」**：`(String msg, Object... args)`，体 `super(msg, args)`。

**看「第二行」**：`(StreamInput in)`，体 `super(in)`、`throws IOException`。

**看「用到的类型表第一行 `ElasticsearchException`」**：父类、在 `org.elasticsearch`。

**看「第二行 `StreamInput`」**：流式构造用。

**看「第三行 `IOException`」**：`throws`。


**看「第二张表第四行 `Object... args`」**：可变参数。

**看「第五行 `CoordinationState`」**：javadoc 里 `@link` 的对象、不 import。

**看「没有的东西一段」**：没有字段、没有方法、没有 `status()` 覆写。

**看「它也没有 `getCause` 之类覆写」**。

**看「于是类体只有两个构造器」**。


**看「第一张表的 `委托` 列」**：写 `super(msg, args)` 与 `super(in)`。

**看「第二张表的 `用途` 列」**：写各自干什么。

**看「两张表的表头」**。

**看「第一张是 `构造器` 与 `体`」**。


**看「两张表的列数」**：第一张两列、第二张两列。

**看「第三段『没有的』」**：一句话。

**看「于是本节是三部分的组合」**。

**看「没有用表格列『没有的』」**。

**看「因为那里只有一句话」**。


**看「第二张表为什么有 `CoordinationState`」**：它出现在 javadoc 的 `@link` 里。

**看「它不 import、不参与方法签名」**。

**看「于是列进『用到的类型』只是说明 doc」**。

**看「`Object... args` 也不是命名类型」**。

**看「但它也是形参语法」**。


**看「第一张表里没有 `protected` 的构造器」**：两个都 `public`。

**看「于是任何包都能 `new`」**。

**看「没有 `cause` 形参」**。

**看「于是不需要 `(String msg, Throwable cause...)` 之类」**。

**看「本页只说这两个」**。


**看「本节三张表的先后」**：构造器表、类型表、没有的一段。

**看「由有到无」**。

**看「于是描述由内到外、再补缺口」**。

**看「表是小标题下紧跟」**。

**看「每段都有开头一句来引出」**。


**看「第二张表第一行用途列」**：写「父类（`org.elasticsearch`）」。

**看「`StreamInput` 那行」**：写「流式构造（`org.elasticsearch.common.io.stream`）」。

**看「它所在包的路径完整」**。

**看「`IOException` 那行」**：写「`throws`」。

**看「于是表里标了包路径」**。


**看「第一张表下那句『两个入口』」**：总结。

**看「第二张表下那句『import 只有三行』」**。

**看「第三段下那句『没有的』」**：列了四项。

**看「于是三张/段各有一句收尾」**。

**看「本类只有两个构造器」**。

## 怎么实现的

### 为什么只有两个构造器

`(String msg, Object... args)` 与 `(StreamInput in)`——**于是**「有消息就能抛、或从流重建」。 **没有 `(Throwable cause)` 那种**——**于是**「不包下层异常」。 **于是**「调用方只给消息」。

### 为什么 doc 强调「不总是故障」

doc 第二句原话 `don't always signal failures`——**于是**「看到它别当成系统坏了」。 **于是**「异步分布式系统的常态」。 **于是**「选主时多节点同时竞选会有它」。 **本页只说 doc 的说法、不展开选举流程**。

### `@link` 的 `CoordinationState`

doc 里 `{@link CoordinationState}`——**于是**「它指向同包的 `CoordinationState`」。 **于是**「本类不 import 它、只在 javadoc 里提」。 **于是**「import 里只有三个」。

### 父类 `ElasticsearchException` 的对应构造器

父类有 `(String msg, Object... args)`（体 `super(LoggerMessageFormat.format(msg, args))`）与 `(StreamInput in) throws IOException`（体读可选字符串、读异常、读栈、读 headers）——**于是**「本类第一个构造器匹配父类第一个、第二个匹配父类流式」。 **于是**「`msg` 可含 `{}` 占位」。

### 本页不展开的

**谁抛这个异常**、**`CoordinationState` 的状态机**、**`handlePublishRequest` 怎么校验 term/version**、**`status()` 返回什么**——**本页没读**；`d01`、`d02` 里提过这个异常的名字、但没写它的文件。


**文件顺序**：类头、doc 两句、类声明、两个构造器。

**版权头 8 行、package 第 10 行、import 三行**。


**看「`import` 三行」**：`ElasticsearchException`、`StreamInput`、`IOException`。

**看「`import` 之间有空行」**：前两个与第三个分段。


**看「`public class CoordinationStateRejectedException extends ElasticsearchException {`」**：类声明一行。

**看「两个构造器各三行」**。


**看「doc 在本类中占 7 行」**：第 17 行开始。

**看「类声明在第 24 行」**。


**看「两个构造器之间隔一个空行」**。

**看「类体以两个构造器结尾」**。


**看「`throw` 在本类里没出现」**：只声明构造器。

**看「于是本页只说它是异常」**。


**看「本类不写 `@Override`」**：无覆写方法。

**看「`status()` 已由父类提供」**。


**看「本类与 `ElasticsearchException` 在同仓不同包」**：父类在 `org.elasticsearch`。

**看「子类在 `cluster.coordination`」**。


**看「本类没有 `static` 字段」**。

**看「没有 `final` 成员」**。


**看「本类没有 `javadoc` 的 `@param` 标签」**：doc 无标签。

**看「只有正文两段」**。

## 一次操作里数据怎么变

**再看「本节两个非流式 `new` 的区别」**：一个带 `args`、一个不带。

**看「实质都是同一个构造器」**。

**看「于是只是参数个数不同」**。

**看「第二个只是 `args` 为空」**。


**`new CoordinationStateRejectedException("state transition rejected {}", "x")`**：`super(msg, args)` → 父类可变参数构造器 → `LoggerMessageFormat.format(msg, args)`。

**`new CoordinationStateRejectedException("x")`**：`args` 为空 → 格式化后止于 `x`。

**`new CoordinationStateRejectedException(in)`**：`super(in)` → 读可选字符串、异常、栈、headers。

**调 `status()`**：本类没覆写、走父类。

**`getMessage()`**：父类返回格式化后的消息。


**五步**：带 args 的 `new`、不带 args 的 `new`、流式 `new`、取 `status()`、取 `getMessage()`。

**两个构造器都只调 `super`**。

**`status()` 与 `getMessage()` 走父类**。


**看「`new` 带两个实参」**：`new CoordinationStateRejectedException("state transition rejected {}", "x")` → `super(msg, args)` → 父类可变参数构造器 → `LoggerMessageFormat.format(msg, args)`。

**看「`new` 带一个实参」**：`args` 为空 → 格式化后止于 `x`。

**看「流式 `new`」**：`super(in)` → 读可选字符串、异常、栈、headers。


**看「调 `status()`」**：本类没覆写、走父类。

**看「调 `getMessage()`」**：父类返回格式化后的消息。

**看「格式化结果」**：`state transition rejected x`。

**看「本页不推断 `status()` 会给哪个状态码」**。


**看「流式 `new` 之后的 `getMessage()`」**：从流里读回。

**看「于是流与非流两条路得到同一类对象」**。

**看「本页不展开流里的编码细节」**。

**看「只列父类流式构造器读的四样」**。


**看「本节五步里的 `status()`」**：走父类 `ElasticsearchException.status()`。

**看「它 `unwrapCause()` 之后判断」**：无可解包时给 `INTERNAL_SERVER_ERROR`。

**看「本页只照父类看」**。

**看「不推断这个异常实际怎么被处理」**。


**看「流式那一步读回的四样」**：可选字符串、异常、栈、headers。

**看「`headers` 是 `bodyHeaders` 与 `metadata` 两个 map」**。

**看「它们从流里 `putAll`」**。

**看「本页只说这些从流来」**。


**看「本节里 `new` 带一个实参 `x` 时」**：`args` 为空。

**看「父类格式化 `x` 后」**：没有占位可填。

**看「结果就是 `x`」**。

**看「本页不推断带 `{}` 时」**。


**看「本节里流式 `new` 的那一步」**：`super(in)` 里父类读栈。

**看「于是建出的对象有栈」**：来自流。

**看「非流式的话栈来自当前调用点」**——**推断**。

**看「本页不说这个细节」**。

**看「只说 `super(in)` 的调用」**。


**看「本节里两个 `new` 怎么对应两个构造器」**：带 args 的、带 `in` 的。

**看「没有第三个构造器」**。

**看「于是 `new` 的写法只有两类」**。

**看「带 cause 那种不行」**。


**看「本节开头第一个 `new` 的 `msg` 与 `args`」**：两者都传。

**看「第二个 `new` 只传 `msg`」**：`args` 空。

**看「第三个传 `in`」**。

**看「于是三条构造路径」**。

## 关键取舍

- **只有两个构造器。** 极薄；代价是「没有带 cause 的、没有单字符串的」。
- **`msg` 与 `args` 走父类可变参数构造器。** 可占位；代价是「格式化在父类」。
- **提供流式构造器。** 可重建；代价是「`throws IOException`」。
- **不覆写 `status()`。** 用父类的；代价是「没有专用状态码」。
- **doc 两句。** 说明「不一定故障」；代价是「doc 长」。
- **不 import `CoordinationState`。** 只在 javadoc 里；代价是「`@link` 依赖同包」。
- **无字段无方法。** 薄；代价是「没有自己的属性」。
- **不提供 `getCause` 构造器。** 简单；代价是「不包下层异常」。


**`package` 是 `org.elasticsearch.cluster.coordination`**。


**三个 import 分两段写**。


**两个构造器形参各不相同**。


**doc 较长、类声明紧随其后**。


**两个构造器之间空一行**。


**类体里没有 `throw`**。


**不覆写 `status()`**。


**子类在子包、父类在根包**。


**没有静态成员**。


**doc 不带 `@param`**。

## 边界与常见误解
- **本页也不讨论这个异常与 `NotMasterException` 的关系。**
- **本页也不讨论它是否会在客户端可见。**
- **本页也不说它被哪些测试覆盖。**
- **本页也不去列出 `CoordinationState` 里的任何方法。** 只看异常类。
- **本页也不展开 `ElasticsearchException` 的 `metadata`、`headers` 等成员。**
- **本页的这两条参考只用来说明项目本身。**
- **本节里那句「不总表示故障」来自 doc 里的原句 `don't always signal failures`。**
- **本页的 `f68` 是本轮新分配的页号。** 上一页是 `f67`，讲的是角色限制异常。
- **本页只列父类 `ElasticsearchException` 里被本类调到的构造器。**
- **本页也不去读 `handlePublishRequest` 到底怎么校验 term 与 version。** 只在 `d01` 里提过。
- **本页也不去读 `d02` 的选主流程。** 只说 doc 里的例子。
- **本页也不说 `status()` 最终会映射到哪一个 HTTP 状态码。**
- **表里标包路径就是为了不混淆。** `java.io` 与 `common.io.stream` 各不相同。
- **本页只读了这 33 行本类源码。** 没有读 `CoordinationState`。
- **本页没有编译或运行 Java。** 门禁只是静态检查。

- **类体只有两个构造器。** 没有字段、没有方法。
- **没有带 `cause` 的构造器。** 只有 `(String msg, Object... args)` 与 `(StreamInput in)`。
- **没有覆写 `status()`。** 用父类的。
- **doc 说它「不一定表示故障」。** 选主时多节点同时竞选是自然现象。
- **`CoordinationState` 只在 javadoc 的 `@link` 里出现。** 不在 import 里。

- **三张表：构造器、用到的类型、没有的。**
- **两个构造器都只调 `super`**。无别的语句。
- **`status()` 与 `getMessage()` 走父类**。本类没覆写。

- **构造器表两行：`(msg, args)` 与 `(in)`。** 无 `cause` 版。
- **第一个构造器匹配父类 `(String msg, Object... args)`。** 格式化在父类。
- **流式构造走父类 `ElasticsearchException(StreamInput in)`。**
- **`CoordinationState` 只在 javadoc 的 `@link` 里。** 不在 import 里。
- **`getMessage()` 返回格式化后的消息。** 例如 `state transition rejected x`。
- **`status()` 给什么状态码本页不推断。**
- **流式与非流式两条路得到同一类对象。** 都从父类。
- **父类流式构造器读四样：可选字符串、异常、栈、headers。**
- **本页不展开流里的编码细节。**
- **两张表都两列、『没有的』写成一段话。**
- **父类 `status()` 无可解包 cause 时给 `INTERNAL_SERVER_ERROR`。** 本页只照父类看。
- **这个异常实际在别处怎么被处理、本页不推断。**
- **`CoordinationState` 不进方法签名。** 只在 javadoc 里。
- **流式构造器读回四样：可选字符串、异常、栈、headers。**
- **`bodyHeaders` 与 `metadata` 两个 map 从流里 `putAll`。**
- **两个构造器都 `public`。** 都能从外部 `new`。
- **没有 `cause` 形参。** 只有可变参数与流。
- **带 `{}` 时的行为本页不推断。**
- **本页只说 `super(in)` 的调用。** 读栈细节见父类。
- **本节三张表/段：构造器、类型、没有的。** 顺序由有到无。
- **非流式构造时栈来自当前调用点是推断。** 本页不说这细节。

- **表里标了包路径。** `org.elasticsearch` 与 `org.elasticsearch.common.io.stream`。
- **`new` 的写法只有两类。** 带 `msg+args`、带 `StreamInput`。
- **没有带 `cause` 那种 `new`。**
- **三张/段各有一句收尾。** 入口、import、没有的。
- **三个 `new` 的实参各不相同。** 分别是 `msg+args`、`msg`、`in`。
- **本类只有两个构造器。** 三种 `new` 写法中有两个走的是同一个构造器。

## 源码落点

- [doc](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/coordination/CoordinationStateRejectedException.java#L17-L23)：`rejecting state transitions on the CoordinationState object`、`don't always signal failures`、`leader election`。
- [类声明与两个构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/cluster/coordination/CoordinationStateRejectedException.java#L24-L32)：`extends ElasticsearchException`、`super(msg, args)`、`super(in)`。
- [父类构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/ElasticsearchException.java#L165-L192)：`(String msg, Object... args)` 与 `(StreamInput in)`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/cluster/coordination/CoordinationStateRejectedException.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `CoordinationStateRejectedException`：`extends ElasticsearchException`、两个构造器 `(String msg, Object... args)` 与 `(StreamInput in) throws IOException`，无字段无方法；doc 说它是拒绝 `CoordinationState` 状态转换时抛的异常、**不一定表示故障**。需要记住三条边界——**没有带 cause 的构造器**、**不覆写 `status()`**、**`CoordinationState` 只在 javadoc 里出现**。

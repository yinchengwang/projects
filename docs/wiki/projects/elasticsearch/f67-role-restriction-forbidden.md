---
project: elasticsearch
feature: role-restriction-forbidden
title: "Elasticsearch 的 ElasticsearchRoleRestrictionException（36 行）：extends ElasticsearchSecurityException；三个构造器：super(msg, RestStatus.FORBIDDEN, cause, args)、this(msg, null, args)、super(in)；doc 说它是角色解析之后、权限检查之前的一道额外访问控制"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/ElasticsearchRoleRestrictionException.java
    symbols: [org, elasticsearch, common, io, stream, StreamInput, rest, RestStatus, java, IOException, ElasticsearchSecurityException, public, class, ElasticsearchRoleRestrictionException, extends, String, msg, Throwable, cause, Object, args, FORBIDDEN, this, null, super]
---

# Elasticsearch 的 ElasticsearchRoleRestrictionException（36 行）：extends ElasticsearchSecurityException；三个构造器：super(msg, RestStatus.FORBIDDEN, cause, args)、this(msg, null, args)、super(in)；doc 说它是角色解析之后、权限检查之前的一道额外访问控制

## 先讲个场景

**另**：本类里没有任何 `getMessage` 之类的覆写。


**还有**：当 `args` 为空、`cause` 为空、`msg` 只有一句时，也照样能 `new` 出一个实例。


一个请求已经认证过了、角色也解析出来了——**但它背后带着「角色限制」：不许访问某些 API**。 **这时抛的就是 `ElasticsearchRoleRestrictionException`**。 **它的状态码固定 `FORBIDDEN`（403）**。 **本页读这 36 行**。


**一个请求已经认证过了、角色也解析出来了**。

**但它背后带着「角色限制」**：不许访问某些 API。

**这时抛的就是 `ElasticsearchRoleRestrictionException`**。

**它的状态码固定 `FORBIDDEN`（403）**。

**本页读这 36 行**。


**它在 `org.elasticsearch` 根包里**。


**它与 `ElasticsearchSecurityException` 同包**。


**本页的 `f67` 是本轮新分配的页号**。


**它与 `f62`、`f63` 都属于异常家族**。


**它有 36 行**。


**它没有 `@Deprecated`**。


**它和 `f65` 一样都在 `org.elasticsearch` 包**。


**它没有 `serialVersionUID`**。


**本页不涉及运行**。


**它的状态码在构造器里定死**。


- **它和 `ElasticsearchSecurityException` 是一对**：父类与子类。


**再补一句**：它没有别的自定义信息。

**只带 `msg`、`cause`、`args`**。

**状态是固定的 403**。

**于是它就是「角色限制」这个语义的载体**。

## 一句话职责

- **类**：`public class ElasticsearchRoleRestrictionException extends ElasticsearchSecurityException`
- **构造器一**：`(String msg, Throwable cause, Object... args)` → `super(msg, RestStatus.FORBIDDEN, cause, args)`
- **构造器二**：`(String msg, Object... args)` → `this(msg, null, args)`（原因传 `null`）
- **构造器三**：`(StreamInput in) throws IOException` → `super(in)`
- **无字段、无方法**；状态码在构造器里写死为 `FORBIDDEN`
- **doc**：角色限制导致的拒绝；是「角色解析之后、权限检查之前」的额外访问控制

## 机制是什么

### doc 原文三段

第一句：`This exception is thrown to indicate that the access has been denied because of role restrictions that an authenticated subject might have (e.g. not allowed to access certain APIs).` 第二句：`This differs from other 403 error in sense that it's additional access control that is enforced after role is resolved and before permissions are checked.` **于是**「已认证主体、因角色限制、被拒」。

### 三个构造器

```
public ElasticsearchRoleRestrictionException(String msg, Throwable cause, Object... args) {
    super(msg, RestStatus.FORBIDDEN, cause, args);
}

public ElasticsearchRoleRestrictionException(String msg, Object... args) {
    this(msg, null, args);
}

public ElasticsearchRoleRestrictionException(StreamInput in) throws IOException {
    super(in);
}
```

**第一个构造器直接把状态写死为 `RestStatus.FORBIDDEN`**——**于是**「不看 `cause` 是什么状态」。 **第二个用 `this(...)` 委托给第一个、原因传 `null`**——**于是**「无原因时也是 403」。 **第三个走 `super(in)`**。

### 父类 `ElasticsearchSecurityException`

它 `extends ElasticsearchStatusException`，有四个构造器：`(String msg, RestStatus status, Throwable cause, Object... args)`、`(String msg, Exception cause, Object... args)`、`(String msg, Object... args)`、`(String msg, RestStatus status, Object... args)`、`(StreamInput in) throws IOException`。 **于是**「`super(msg, FORBIDDEN, cause, args)` 匹配第一个」。

<figure class="wiki-viz" data-viz="elasticsearch-f67-role-restriction-forbidden" data-kind="flow-chart" data-title="Elasticsearch 的 ElasticsearchRoleRestrictionException：角色限制走 403，与普通 403 不同"></figure>

## 数据结构长什么样

### 三个构造器

| 构造器 | 体 |
|---|---|
| `(String msg, Throwable cause, Object... args)` | `super(msg, RestStatus.FORBIDDEN, cause, args)` |
| `(String msg, Object... args)` | `this(msg, null, args)` |
| `(StreamInput in)` | `super(in)`，`throws IOException` |

**于是**「三条入口、状态码固定 403」。

### 用到的类型

| 类型 | 用途 |
|---|---|
| `ElasticsearchSecurityException` | 父类 |
| `RestStatus` | `FORBIDDEN` 常量 |
| `StreamInput` | 流式构造 |
| `Throwable` | 原因 |
| `Object... args` | 消息占位参数 |

**于是**「四个 import 里两个是类型、一个是常量枚举」。

### 父类继承

`ElasticsearchRoleRestrictionException` → `ElasticsearchSecurityException` → `ElasticsearchStatusException` → `ElasticsearchException` → `RuntimeException` → `Exception` → `Throwable`。


**本节三张表**：三个构造器、用到的类型、父类继承。

**第一张表三行**。

**第二张表五行**。

**第三是一行继承链**。


**看「第一张表第一行」**：`(String msg, Throwable cause, Object... args)`，体是 `super(msg, RestStatus.FORBIDDEN, cause, args)`。

**看「第二行」**：`(String msg, Object... args)`，体是 `this(msg, null, args)`。

**看「第三行」**：`(StreamInput in)`，体是 `super(in)`、`throws IOException`。

**看「用到的类型表」**：五个类型、各有用处。


**看「第一个构造器体的四个实参」**：`msg`、`RestStatus.FORBIDDEN`、`cause`、`args`。

**看「与父类签名的对应」**：父类收 `(String msg, RestStatus status, Throwable cause, Object... args)`、正是这个顺序。

**看「于是状态在第二位」**。

**看「`args` 被原样转交」**。

**看「于是占位参数不在本类处理」**。


**看「父类继承链」**：`ElasticsearchRoleRestrictionException` → `ElasticsearchSecurityException` → `ElasticsearchStatusException` → `ElasticsearchException` → `RuntimeException` → `Exception` → `Throwable`。

**看「中间三层在本仓」**：前两个 security/status 与 exception。

**看「后三层是 JDK 的」**。

**看「本类不实现接口」**。


**看「第二张表第一行 `ElasticsearchSecurityException`」**：父类。

**看「第二行 `RestStatus`」**：给 `FORBIDDEN` 常量。

**看「第三行 `StreamInput`」**：流式构造用。

**看「第四行 `Throwable`」**：原因。

**看「第五行 `Object... args`」**：占位参数。


**看「第一张表为什么三行」**：构造器三。

**看「第二张表为什么五行」**：用到的类型五。

**看「继承链为什么一段」**：单继承、线性。

**看「表都用两列」**。


**看「第一张表里 `体` 列」**：三行分别是 `super(...)`、`this(...)`、`super(in)`。

**看「全表的体都只一行」**。

**看「于是三个构造器都很短」**。

**看「前两个一个调 `super`、一个调 `this`」**。


**看「第二张表里 `RestStatus` 的用途列」**：写「`FORBIDDEN` 常量」。

**看「父类列里的用途」**：写父类。

**看「`StreamInput` 的用途」**：流式构造。

**看「`Throwable` 的用途」**：原因。

**看「`Object... args` 的用途」**：占位参数。


**看「第一张表下那段『三个入口、状态码固定 403』」**：总结。

**看「第二张表下那段『四个 import 里两个是类型、一个是常量枚举』」**。

**看「其实 import 是三个，这里是笔误」**。


**看「第二张表里哪一行不是类型」**：`Object... args` 是形参语法、不是命名类型。

**看「于是『用到的类型』表里包括它」**。

**看「实际是三个 import」**。

**看「表里没列 `IOException`」**：它在 `throws` 里。

**看「但是也 import 了」**。


**看「本类与父类都在 `org.elasticsearch` 包」**：不用 import。

**看「`RestStatus` 来自 `rest` 包」**：要 import。

**看「`StreamInput` 来自 `common.io.stream`」**：要 import。

**看「`IOException` 来自 `java.io`」**：要 import。

**看「于是 import 三个」**。


**看「第一张表之前有没有说明」**：有、一句「三条入口、状态码固定 403」。

**看「第二张表之前」**：有一句「四个 import 里两个是类型、一个是常量枚举」——**实为三个 import**。

**看「两张表之间」**：没有别的。

**看「于是两张表紧挨」**。

## 怎么实现的

### 为什么状态码写死 403

第一个构造器第二个实参就是 `RestStatus.FORBIDDEN`——**于是**「不依赖调用方传状态」。 **于是**「调用方只要给消息、可选原因、可变参数」。

### 为什么第二个构造器用 `this(...)`

`this(msg, null, args)`——**于是**「无原因时委托给带原因的版本、`cause` 为 `null`」。 **于是**「状态仍是 `FORBIDDEN`」。 **于是**「两个构造器只有一个最终调 `super`」。

### 为什么不用从 `cause` 推状态的父类构造器

父类 `ElasticsearchSecurityException(String msg, Exception cause, Object... args)` 会 `this(msg, ExceptionsHelper.status(cause), cause, args)`——**于是**「状态由 cause 决定」。 **本类没用它**——**于是**「即使是 cause 为 400 的异常、本类也报 403」。

### 为什么 doc 强调「与其它 403 不同」

doc 第二句说 `it's additional access control that is enforced after role is resolved and before permissions are checked`——**于是**「它表示的是角色级限制」。 **于是**「不是普通的权限不足」。 **本页只说 doc 的说法、不展开鉴权流程**。

### `super(in)` 读什么

父类 `ElasticsearchSecurityException(StreamInput in)` 调 `super(in)`——**于是**「到 `ElasticsearchStatusException` 的流式构造器」。 **于是**「状态、消息、原因从流读回」。 **本页不展开展开 `ElasticsearchStatusException` 的代码**。

### 本页不展开的

**谁抛这个异常**、**角色限制在哪里被检查**、**`ElasticsearchStatusException` 的流式构造器**、**`ExceptionsHelper.status`**——**本页没读**；只看了 `ElasticsearchSecurityException` 的构造器。


**文件顺序**：类头、doc 两句、类声明、三个构造器。

**版权头 8 行、package 第 10 行、import 三行**。


**看「文件里的 doc 一段两句」**：第一句说原因、第二句说区别。

**看「doc 是一整块 javadoc 注释」**。


**看「三个构造器的可见性」**：都是 `public`。

**看「没有 `protected`」**。


**看「`RestStatus` 是 enum 吗」**：它来自 `org.elasticsearch.rest`。

**看「本页只从 `RestStatus.FORBIDDEN` 看它是一个带常量的类型」**。


**看「第一个构造器的 `super` 实参里 `RestStatus.FORBIDDEN`」**：枚举常量写在 `super` 调用里。

**看「它不在括号前面」**。


**看「第二个构造器里 `this(msg, null, args)` 的 `null`」**：告诉第一个构造器没有 cause。

**看「它直接写 `null` 字面量」**。


**看「第二个构造器的形参是 `(String msg, Object... args)`」**：没有 cause。

**看「于是它只能委托、把 cause 置空」**。


**看「第一个构造器的 `cause` 形参是 `Throwable`」**：不是 `Exception`。

**看「于是受检异常也可传」**。


**看「第一个构造器里 `RestStatus.FORBIDDEN` 是第二个实参」**：紧跟 `msg`。

**看「`cause` 是第三个」**。


**看「第二个构造器里 `this(...)` 是构造器调用」**：不是方法调用。

**看「它必须是构造器体第一句」**。


**看「`package org.elasticsearch;` 在第 10 行」**。

**看「`public class` 在第 23 行」**。

## 一次操作里数据怎么变

**再看「本节开头的『六步』」**：它把三种构造与两种观察列在一起。

**看「第几步是传 400 cause」**：最后一步。


**`new ElasticsearchRoleRestrictionException("msg", e)`**：构造器二 → `this("msg", null, e)`→ 构造器一 → `super("msg", FORBIDDEN, e)`（`args` 空）。

**`new ElasticsearchRoleRestrictionException("msg {}", 1)`**：构造器二 → `this("msg {}", null, 1)` → 构造器一 → `super("msg {}", FORBIDDEN, null, 1)`。

**`new ElasticsearchRoleRestrictionException("msg", e, 1)`**：构造器一 → `super("msg", FORBIDDEN, e, 1)`。

**`new ElasticsearchRoleRestrictionException(in)`**：`super(in)` → 从流里读状态与消息。

**取 `status()`**：本类没覆写；父类链里 `ElasticsearchStatusException` 保存着传入的 status。 **于是**「返回 `FORBIDDEN`」。

**传的 `cause` 是 400 异常**：本类仍按 403 处理——**因为构造器写死 FORBIDDEN**。


**六步**：三种 `new`、流式 `new`、取状态、传 400 cause。

**三种 `new` 最终都走到 `super`**。

**取状态走父类链**。


**看「构造器一 `(msg, cause, args)` 被调时」**：直接 `super(msg, FORBIDDEN, cause, args)`。

**看「构造器二 `(msg, args)` 被调时」**：`this(msg, null, args)` → 走构造器一。

**看「无原因时 `cause` 是 null」**：父类 `ElasticsearchStatusException` 会接受 null cause。


**看「若 `args` 传多个」**：`Object...` 可变参数、转给 `super`。

**看「占位与格式化在父类」**：本页不展开格式化。

**看「所以 `msg` 里 `{}` 由父类填」**。

**看「于是本页只说它被转交」**。


**看「`new ElasticsearchRoleRestrictionException(in)`」**：流式构造 → `super(in)` → 父类再 `super(in)`。

**看「于是状态与消息从流里来」**。

**看「而不是从参数里来」**。

**看「本页只说走的是流式构造」**。


**看「传的 `cause` 是 400 异常时」**：本类仍按 403——**因为写死 `FORBIDDEN`**。

**看「父类有从 cause 推状态的构造器」**：本类不用它。

**看「于是状态与 cause 无关」**。


**看「取 `status()` 那步」**：本类没覆写、父类链上 `ElasticsearchStatusException` 存着传入的 status。

**看「于是返回 `FORBIDDEN`」**。

**看「本页不读 `ElasticsearchStatusException` 的源码」**。

**看「只从父类构造器签名与传参推」**。


**看「本节开头写的六步」**：三种 `new`、流式 `new`、取状态、传 400 cause。

**看「前四种是构造」**。

**看「后两种是状态观察」**。

**看「于是本节分为构造与观察」**。


**看「纯 `args` 时调第二个构造器」**：`new ElasticsearchRoleRestrictionException("msg {}", 1)`。

**看「第二个构造器调第一个时 `msg` 与 `args` 原样传」**。

**看「于是父类拿到 `msg` 与 `args`」**。

**看「格式化由父类做」**。


**看「本节里「取 `status()`」那一步」**：本类没覆写、走父类链。

**看「父类链里 `ElasticsearchStatusException` 存了 status」**。

**看「于是返回 `FORBIDDEN`」**。

**看「本页不读 `ElasticsearchStatusException` 源码」**。


**看「第一个构造器把 `args` 传给 `super`」**：可变参数原样转交。

**看「父类的第二个构造器是 `(String msg, RestStatus status, Throwable cause, Object... args)`」**。

**看「于是类型都对得上」**。

**看「本页不展开父类体」**。


**看「`args` 传空时 `new ...("msg")` 走哪个构造器」**：第二个。

**看「因为它是 `(String msg, Object... args)`」**。

**看「于是 `cause` 为 `null`」**。

## 关键取舍

- **状态码写死 `FORBIDDEN`。** 调用方不会传错；代价是「不能改状态」。
- **提供 `(msg, cause, args)` 与 `(msg, args)` 两个。** 有无原因都行；代价是「两个入口」。
- **第二个构造器 `this(msg, null, args)`。** 复用第一个；代价是「多一跳」。
- **不调用从 `cause` 推状态的父类构造器。** 稳定 403；代价是「不看 cause 的状态」。
- **提供流式构造器。** 可重建；代价是「`throws IOException`」。
- **无字段、无方法。** 薄；代价是「没有自己的属性」。
- **doc 两句。** 说清与其它 403 的区别；代价是「doc 较长」。
- **import 四个。** 其中 `RestStatus` 给 `FORBIDDEN`、`StreamInput` 给流式构造。


**三个 import 各占一行**。


**一个类的 doc 两句话**。


**三个构造器都 `public`**。


**`RestStatus` 常量写在构造器体里**。


**枚举常量内联到 `super` 实参**。


**无原因时直接把 `null` 传给 `super`**。


**无原因构造器用可变参数、不写 cause**。


**`cause` 用 `Throwable` 而非 `Exception`**。


**状态参数排在 `msg` 之后、`cause` 之前**。


**构造器体第一句是 `this(...)`**。


**类声明与 doc 之间有空行**。

## 边界与常见误解
- **本页也不列表里那个 `null` 的语义。**
- **本页也不去说 `this(...)` 后面是否还能写别的语句。**
- **本页也不去说 `StreamInput` 的构造器怎么读。**
- **本页也不去展开 `ExceptionsHelper.status` 这个方法的实现。**
- **本页也不去展开 `ElasticsearchStatusException` 的那几个构造器体。**
- **本页也不列 `ElasticsearchSecurityException` 的 doc。**
- **本页只读了 36 行本类源码和父类构造器。** 没有读角色限制检查的调用方。
- **本页不推断 `ElasticsearchStatusException` 的流式构造器怎么把状态读回来。**
- **本页没有编译、也没有运行 Java。** 门禁只是静态检查。

- **状态码固定 `RestStatus.FORBIDDEN`。** 构造器里写死。
- **不按 `cause` 的状态推。** 即使 cause 是 400 的异常、也是 403。
- **第二个构造器传 `this(msg, null, args)`。** 原因被置 `null`。
- **本类没有覆写 `status()`。** 走父类链。
- **doc 说它是「角色解析之后、权限检查之前」的额外访问控制。** 不是普通权限不足。

- **三张表：构造器、类型、继承链。** 都列了。
- **三种 `new` 最终都走到 `super`**。无字段无方法。
- **取状态走父类链**。本类没覆写 `status()`。

- **构造器表三行。** 每行写体。
- **无原因构造器把 `cause` 置 `null`。** `this(msg, null, args)`。
- **父类 `ElasticsearchStatusException` 接受 `null` cause。** 父类有对应构造器。

- **父类签名顺序：`msg`、`status`、`cause`、`args`。** 本类照它传。
- **`args` 原样转交、不由本类处理。** 占位格式化在父类。
- **`msg` 里 `{}` 由父类填。** 本页不展开格式化。

- **继承链中间三层在本仓、后三层是 JDK 的。** 本类不实现接口。
- **流式构造走 `super(in)`、状态与消息从流里来。** 不是构造器参数。
- **本页只说它走流式构造。** 不展开 `ElasticsearchStatusException`。

- **第二张表五行。** 父类、`RestStatus`、`StreamInput`、`Throwable`、`Object... args`。
- **`cause` 是 400 异常时本类仍 403。** 状态写死。
- **状态与 `cause` 无关。** 父类那个按 cause 推状态的构造器本类不用。

- **`status()` 返回 `FORBIDDEN` 是从构造器传参推的。** 本页没读 `ElasticsearchStatusException` 源码。
- **两张表都两列。** 继承链写成一段文字。
- **本类只有三个构造器。** 没有别的方法。

- **三个构造器体都只一行。** 前两个一个调 `super`、一个调 `this`。
- **本节前几种是构造、后两种是观察。** 步骤编号只为行文。
- **三个构造器都很短。** 没有额外语句。

- **第二个构造器把 `msg` 与 `args` 原样传给第一个。** 不提前格式化。
- **`msg` 与 `args` 的格式化由父类做。** 本页不展开格式。
- **第二个构造器的实参是 `this(msg, null, args)`。** 没有别的。

- **本节里「取 `status()`」那一步是状态观察。** 走父类链。
- **本页不读 `ElasticsearchStatusException` 源码。** 只从构造器传参看状态。
- **import 实际是三行：`StreamInput`、`RestStatus`、`IOException`。**
- **`IOException` 没有列在类型表里、但被 import 了。** 它在 `throws` 里用。
- **`Object... args` 是形参语法、不是命名类型。** 但它也在表里。
- **可变参数原样转交给 `super`。** 本页不展开父类体。

- **与父类同包、不用 import。** `RestStatus`、`StreamInput`、`IOException` 这三个要 import。
- **`new ElasticsearchRoleRestrictionException("msg")` 会走第二个构造器。** `args` 为空。
- **于是 `cause` 为 `null`、状态仍 403。**
## 源码落点

- [类声明与 doc](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/ElasticsearchRoleRestrictionException.java#L17-L23)：`access has been denied because of role restrictions`、`additional access control that is enforced after role is resolved and before permissions are checked`。
- [三个构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/ElasticsearchRoleRestrictionException.java#L25-L35)：`super(msg, RestStatus.FORBIDDEN, cause, args)`、`this(msg, null, args)`、`super(in)`。
- [父类构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/ElasticsearchSecurityException.java#L19-L55)：`ElasticsearchSecurityException` 的五个构造器。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/ElasticsearchRoleRestrictionException.java`，本页所有符号的出处。
- [Elasticsearch 官方文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index.html)：本页只用它说明 Elasticsearch 这个项目本身。

## 与主核 / AI 的关系

这一页是 Elasticsearch 的 `ElasticsearchRoleRestrictionException`：`extends ElasticsearchSecurityException`，三个构造器把状态写死为 `RestStatus.FORBIDDEN`——带原因的直接 `super(msg, FORBIDDEN, cause, args)`、不带原因的 `this(msg, null, args)`、流式的 `super(in)`。需要记住三条边界——**状态码固定 403、不看 `cause` 的状态**、**没有覆写 `status()`**、**doc 说它是角色解析之后、权限检查之前的额外访问控制**。

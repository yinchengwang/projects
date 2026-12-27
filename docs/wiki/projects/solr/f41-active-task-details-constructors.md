---
project: solr
feature: active-task-details-constructors
title: "Solr 的 ActiveTaskDetails（33 行）：public class 无 extends；两个构造器——public ActiveTaskDetails() {} 与 public ActiveTaskDetails(String id, String query) 把形参赋给同名字段；两个字段 @JsonProperty public String id 与 @JsonProperty public String query"
page_type: feature
schema_version: 2
refs:
  - path: solr/api/src/java/org/apache/solr/client/api/model/ActiveTaskDetails.java
    symbols: [org, apache, solr, client, api, model, com, fasterxml, jackson, annotation, JsonProperty, ActiveTaskDetails, public, String, id, query, this]
---

# Solr 的 ActiveTaskDetails（33 行）：public class 无 extends；两个构造器——public ActiveTaskDetails() {} 与 public ActiveTaskDetails(String id, String query) 把形参赋给同名字段；两个字段 @JsonProperty public String id 与 @JsonProperty public String query

## 先讲个场景

Solr 里有一个「活跃任务」的查询在跑。 **要把它记成一条 `id` 加 `query` 的明细**——**于是**有 `ActiveTaskDetails`。 **这个类只有两个字段与两个构造器**：一个空构造、一个两参构造直接赋值。 **本页读这 33 行**。


**Solr 里有一个活跃任务的查询在跑**。

**要把它记成一条明细**：`id` 加 `query`。

**于是有 `ActiveTaskDetails`**。

**它没有父类**。

**只有两个字段与两个构造器**。

**本页读这 33 行**。

**下面先说它的字段与构造器。**


**它在 `model` 包里**。


**它的版权头是 Apache 2.0**。


**它没有 `@Schema` 注解**。


**它与 `ConfigZnodeVersionResponse` 不同：没有父类**。


**本页没读这个类的使用者**。


**它只有 33 行**。


**本页不涉及运行**。


**再补一句**：这个类名里带 `Details`，指「明细」。

**它出现的场景与「活跃任务」有关**。

**仅从类名看**，它存的是任务的两项信息。

**本页不推断它被谁用**。

**下面接着说它的字段。**


**它没有 `@Schema` 注解**。


**本页没有读它的使用者**。


**本页所述只来自这一个文件**。


**它只 33 行**。

## 一句话职责

- **类**：`public class ActiveTaskDetails`（没有 `extends`）
- **构造器一**：`public ActiveTaskDetails() {}`
- **构造器二**：`public ActiveTaskDetails(String id, String query) { this.id = id; this.query = query; }`
- **字段**：`@JsonProperty public String id;` 与 `@JsonProperty public String query;`
- **没有 getter、没有方法**；字段都 `public`
- **导入**只有 `JsonProperty`

## 机制是什么

### 类体全文

```
public class ActiveTaskDetails {
  public ActiveTaskDetails() {}
  public ActiveTaskDetails(String id, String query) {
    this.id = id;
    this.query = query;
  }
  @JsonProperty public String id;
  @JsonProperty public String query;
}
```

**两个构造器**：无参与两参。 **无参的体是空的 `{}`**——**于是**「不初始化任何字段」。 **两参的把两个形参赋给同名字段**。 **于是**「`id` 与 `query` 先 `null`、构造后可非空」。

### 字段

`@JsonProperty public String id;` 与 `@JsonProperty public String query;`——**于是**「两个 `String`、都 `public`、都带裸 `@JsonProperty`」。 **于是**「JSON 键就是 `id` 与 `query`」。

### 没有的

没有父类、没有 `implements`；没有 getter/setter；没有 `equals`/`hashCode`；类上没有注解。

<figure class="wiki-viz" data-viz="solr-f41-active-task-details-constructors" data-kind="flow-chart" data-title="Solr 的 ActiveTaskDetails：一个无参构造加一个 id/query 两参构造"></figure>

## 数据结构长什么样

**再看「字段表里 `id` 那一行的 JSON 键」**：与 `id` 字段名一致。

**再看「`query` 那一行」**：与 `query` 字段名一致。

**于是两张字段表里键名列与字段名列都相同**。

**这是裸注解的结果**。


### 字段

| 字段 | 类型 | 注解 | JSON 键 |
|---|---|---|---|
| `id` | `String` | `@JsonProperty` | `id` |
| `query` | `String` | `@JsonProperty` | `query` |

**于是**「两个都 `public`」。 **于是**「都 `String`」。

### 两个构造器

| 签名 | 体 |
|---|---|
| `ActiveTaskDetails()` | 空 `{}` |
| `ActiveTaskDetails(String id, String query)` | `this.id = id; this.query = query;` |

**于是**「一个空、一个赋值两遍」。 **于是**「形参与字段同名、靠 `this.` 区分」。

### 继承

无 `extends`、无 `implements`——**于是**「直接继承 `Object`」。 **于是**「`equals` 按引用」。


**本节两张表**：字段表与构造器表。

**字段表三列**：字段、类型、注解。

**构造器表两列**：签名、体。

**再加一段「继承」说明**。


**看「字段表第一行 `id`」**：类型 `String`、注解 `@JsonProperty`、JSON 键 `id`。

**看「第二行 `query`」**：一样。

**看「构造器表两行」**：空体与赋值体。

**看「继承」一段**：没有 `extends`、没有 `implements`。

**于是类直接继承 `Object`**。


**再看「构造器表里 `体` 列第一行」**：写的是「空 `{}`」。

**第二行**：写的是 `this.id = id; this.query = query;` 两句。

**再看「字段表里两个 JSON 键」**：`id` 与 `query`。

**再看「继承一段」**：无 `extends`、无 `implements`。


**看「字段表里 `注解` 列」**：`@JsonProperty`（没写名字）。

**看「字段表里 `JSON 键` 列」**：与字段名相同。

**看「构造器表里 `签名` 列第二行」**：`ActiveTaskDetails(String id, String query)`。

**看「第一行」**：`ActiveTaskDetails()`。


**看「导入」**：一行 `com.fasterxml.jackson.annotation.JsonProperty`。

**看「没有导入别的」**：没有 `List`、`Map`。

**于是本类只用到一个注解类型**。

**`Object` 不用导入**。


**再看「字段表有没有第四列」**：没有。

**构造器表也没有第三列**。

**于是两张表都是最简的列数**。

**继承说明不列成表**。


**再看「构造器表的签名差异」**：一个有参一个无参。

**看「字段都叫 `id`/`query`」**：与两参构造的形参同名。

**看「字段类型都是 `String`」**。


**再看「两参构造的形参名 `id`」**：与字段名 `id` 一字不差。

**再看「形参名 `query`」**：也与字段名一字不差。

**于是 `this.id` 与 `this.query` 不能省**。


**再看「类有没有 `abstract`」**：没有。

**看「有没有 `final`」**：没有，可被继承。

**看「有没有 `record` 关键字」**：没有，是普通类。

**看「有没有 `sealed`」**：没有。

**于是它是一个普通可继承的 POJO 类**。


**看「两个字段的声明在同一处」**：两行连着写。

**看「它们都在类体最后」**：构造器之后。

**看「中间没有空行隔开」**：两行紧挨。

**于是源码里这两行是一组**。


**看「两个字段表的例子」**：`id` 可以是 `"t1"`、`query` 可以是 `"q=*:*"`。

**看「这只是举的例子」**：不是源码里的默认值。

**看「源码里没有默认值」**：字段没初始化。

**于是无参构造后它们都是 `null`**。

**这点前面已说过**。

## 怎么实现的

### 为什么有显式的无参构造器

**类里写了 `public ActiveTaskDetails() {}`**——**于是**「即使有另一个构造器，也保留无参的」。 **于是**「`new ActiveTaskDetails()` 仍可用」。 **于是**「反序列化时也需要无参构造」。

### 为什么两参构造只赋值

**`this.id = id; this.query = query;`**——**于是**「不做校验、不设置默认值」。 **于是**「传什么存什么」。 **本页不推断是否允许传 `null`**。

### 为什么形参与字段同名

`ActiveTaskDetails(String id, String query)`——**于是**「形参名与字段名相同」。 **于是**「必须写 `this.id` 才能指到字段」。 **于是**「`this.` 两处不能省」。

### 为什么字段标 `@JsonProperty` 却不写名字

注解是裸 `@JsonProperty`——**于是**「键默认取字段名」。 **于是**「键是 `id` 与 `query`」。 **本页不展开 Jackson 的其它属性**。

### 本页不展开的

**谁构造 `ActiveTaskDetails`**、**它嵌在哪个响应里**、**`id`/`query` 的语义**、**是否参与序列化/反序列化**——**本页没读**。


**类体顺序**：先两个构造器、再两个字段。

**字段放最后**。


**看「无参构造器的体是 `{}`」**：一行搞定。

**看「两参构造器的体两行」**：各赋一个字段。


**看「`this.id = id;` 与 `this.query = query;` 的先后」**：先 `id` 后 `query`。

**看「两处 `this.`」**：都写了。


**看「类声明行之后紧跟无参构造」**：第一行就是 `public ActiveTaskDetails() {}`。

**看「第二行起是两参构造」**：跨四行。


**看「文件里的空行」**：类声明后一行空行、然后是无参构造。

**看「无参构造后也有空行」**：然后才是两参构造。


**看「字段的 `public` 修饰符」**：显式写了。

**看「没有 `final`」**：可再赋值。


**看「无参构造器的可见性 `public`」**：外部可 `new`。

**看「两参构造也 `public`」**。


**看「两参构造体的两行都是赋值语句」**：没有 `if`、没有 `throw`。

**看「于是构造不会失败」**。


**看「`ActiveTaskDetails` 这个名字里的 `Active`」**：指明活跃。

**看「`Details`」**：明细。


**看「类体内只有两类东西」**：构造器与字段。

**看「没有静态成员」**。


**看「没有 `static` 块」**。

**看「也没有初始化块」**。

## 一次操作里数据怎么变

**再看「本节开头列出的六步」**：两个构造、直接赋值、序列化、反序列化、比较。

**其中两个构造是入口、域赋值是变化**。

**其余只是观察**。


**再看「无参构造之后直接赋值」**：`d.id = "t1"; d.query = "q=*:*";`。

**看「这跟两参构造结果一样」**。

**看「于是两种写法等价」**——**就本页可见的字段状态而言是这样**。


**`new ActiveTaskDetails()`**：空构造 → `id` 与 `query` 都是 `null`。

**`new ActiveTaskDetails("t1", "q=*:*")`**：两参构造 → `this.id = "t1"`、`this.query = "q=*:*"`。

**直接赋值**：`d.id = "t2"` —— 字段 `public`。

**序列化**：`{"id":"t1","query":"q=*:*"}` 两键。

**反序列化**：用无参构造 + 反射填两字段。

**比较**：`d1.equals(d2)` 按 `Object` 的引用比较。


**六步**：两个构造、直接赋值、序列化、反序列化、比较。

**无参构造后两字段都是 `null`**。

**两参构造后两字段都有值**。

**反序列化走无参构造加反射**——**推断**。

**于是无参构造要保留**。


**看「`new ActiveTaskDetails()`」**：空构造，两字段仍 `null`。

**看「`new ActiveTaskDetails("t1", "q=*:*")`」**：两参构造赋值。

**看「`d.id = "t2"`」**：字段 `public`、可再赋。

**看「序列化」**：两键 `id`、`query`。

**看「反序列化」**：走无参构造。


**再看「序列化出来的两键」**：`id` 与 `query`。

**看「`query` 是 String 还是别的类型」**：`String`。

**看「`id` 是 `String`」**：不是 `long`。

**于是两者都是字符串**。


**看「赋值后比较两个实例」**：按引用。

**看「为什么」**：没覆写 `equals`。

**看「`hashCode` 也一样」**：没覆写。

**于是 `HashSet` 之类按引用区分**——**推断**。


**看「如果不调用两参构造、直接用无参构造再赋值」**：结果一样。

**看「于是两个构造各有用处」**：两参方便、无参给反序列化。

**看「这些是用法推断」**。

**本页只从代码看一半**。


**看「`d.id` 与 `d.query` 的类型」**：都是 `String` 引用。

**看「赋一个 `null` 进去是否允许」**：语言层面允许，但本页不推断业务含义。

**看「传空串能否」**：本页不推断。

**看「于是本类不做任何检查」**。


**再看「本节开头的六步」**：两个构造、直接赋值、序列化、反序列化、比较。

**`new` 两次分别走两个构造**。

**赋值一步可直接改字段**。

**后三步都只是看它**。

**于是本类没有任何行为、只保存状态**。


**再看「JSON 序列化时两个字段的顺序」**：本页不推断。

**看「反序列化缺了某个键会怎样」**：本页不推断。

**看「这些细节都在 Jackson 里」**。


**看「若从 JSON 反序列化」**：用无参构造。

**看「若代码里手写 `new`」**：可用两参构造。

**看「两条路都到同一状态」**。


**再看「两字段都为 `null` 时序列化」**：本页不推断输出。

**再看「只赋值了一个时」**：本页不推断。

**再看「都赋值后」**：两键都出现、推断如此。

## 关键取舍

- **显式保留无参构造。** 反序列化可用；代价是「多一个构造器」。
- **两参构造只赋值。** 简单；代价是「无校验」。
- **形参与字段同名。** 直白；代价是「要写 `this.`」。
- **字段 `public`、无 getter。** 直接读；代价是「无封装」。
- **`@JsonProperty` 不写名字。** 键=字段名；代价是「改名会改协议」。
- **无 `extends`。** 就是一个 POJO；代价是「没有公共响应字段」。
- **无 `equals`/`hashCode`。** 按引用；代价是「不按值比较」。
- **无类级注解。** 不配置；代价是「无」。


**字段声明放在构造器之后**。


**无参构造的体为空**。


**先赋 `id` 后赋 `query`、与形参顺序一致**。


**构造器在前、字段在后**。


**空行只用于分组**。


**字段不用 `final`**。


**两个构造器都 `public`**。


**构造器体里没有分支**。


**名字里带 `Details`**。


**没有静态字段或静态方法**。


**不用初始化块**。

## 边界与常见误解
- **`id` 与 `query` 的语义本页不说。** 只看它们都是 `String` 字段。
- **本页没读 `ActiveTaskDetails` 的引用处。** 只说它在 `model` 包里。
- **本页不说它是否用于响应。** 只据源码说它有两个构造器与两字段。
- **本类没有父类、没有接口。** 所以它不继承任何响应字段。
- **两个构造器各一个体：一个是空体、一个两行赋值。** 没有第三种构造路径。
- **本页只读了这 33 行源码。** 既没有读任何端点、也没有读它的使用方。

- **`ActiveTaskDetails` 没有父类。** 直接继承 `Object`。
- **无参构造与两参构造都存在。** 不是只留其中一个。
- **字段 `public`、没有 getter。** 直接访问。
- **`@JsonProperty` 不写名字、键=字段名。**
- **没有 `equals`/`hashCode`。** 按引用比较。

- **两张表加一段继承说明。** 字段、构造器、继承都列了。
- **无参构造后两字段都是 `null`。** 用两参构造才直接拿到值。
- **没有 `equals`/`hashCode`、按引用比较。** 无父类、直接继承 `Object`。

- **字段表三列、构造器表两列。** 都列全了。
- **它直接继承 `Object`。** 源码里既没有写 `extends`、也没有写 `implements`。
- **字段 `public`、可再次赋值。** 除了两参构造之外也能直接改。

- **两参构造的体两句话。** 各赋一个字段。
- **`id` 与 `query` 都是 `String` 类型。** 它们都不是数字型。
- **构造器表两行各有一个「体」列。** 列内容照源码写成。

- **注解没写名字、JSON 键与字段名相同。** 这两列保持一致。
- **没覆写 `equals`/`hashCode`。** 按引用区分。
- **`HashSet` 之类按引用区分是推断。** 本页只看源码。

- **导入只有一行 `JsonProperty`。** 没有导入 `List` 或 `Map`。
- **两个构造各有用处是用法推断。** 本页只看代码本身。
- **无参构造后也可再赋值。** 得到与两参构造同样的状态。

- **字段表三列、构造器表两列。** 它们都是最简列数。
- **这两个字段都是 `String` 引用类型、可以为 `null`。** 本页不推断其业务含义。
- **本类不做任何的值检查。** 传什么就存什么。

- **本类里面没有任何行为、只保存状态。** 它不定义任何方法。
- **两参构造的形参名与字段名相同。** 全靠 `this.` 来区分。
- **两个构造器一个无参一个有参。** 都 `public`。

- **构造器的形参名与字段名一字不差。** 这两个字段都是如此。
- **`this.` 这两个字不能省。** 否则变成给形参自己赋值。

- **类不是 `abstract`、不是 `final`、不是 `record`。** 是普通可继承类。
- **JSON 序列化字段顺序本页不推断。** 那是 Jackson 的细节。
- **反序列化缺少键的行为本页不推断。** 只说无参构造可用。

- **这两个字段的声明紧挨在一起。** 它们两行之间没有空行来隔开。
- **两条路都到同一状态。** 它们序列化的结果是相同的。

- **源码里没有默认值。** 字段没有初始化表达式。
- **只赋值一个、或都为 `null` 时的序列化本页不推断。** 那是 Jackson 的事。
- **举例里的 `"t1"`、`"q=*:*"` 不是默认值。** 只是演示。

## 源码落点

- [类与两个构造器](/D:/opensource-repos/search/solr/solr/api/src/java/org/apache/solr/client/api/model/ActiveTaskDetails.java#L22-L29)：`public ActiveTaskDetails()`、`public ActiveTaskDetails(String id, String query)`。
- [两个字段](/D:/opensource-repos/search/solr/solr/api/src/java/org/apache/solr/client/api/model/ActiveTaskDetails.java#L31-L32)：`@JsonProperty public String id`、`@JsonProperty public String query`。

## 参考

- [Solr 源码仓库](https://github.com/apache/solr)：`solr/api/src/java/org/apache/solr/client/api/model/ActiveTaskDetails.java`，本页所有符号的出处。
- [Apache Solr 官方文档](https://solr.apache.org/guide/)：本页只用它说明 Solr 这个项目本身。

## 与主核 / AI 的关系

这一页是 Solr 的 `ActiveTaskDetails`：无父类、两个字段 `id` 与 `query`（都 `String`、`public`、`@JsonProperty` 不写名），两个构造器——空构造与 `(String id, String query)` 赋值构造。需要记住三条边界——**两个构造器都在**、**字段 `public` 无 getter**、**没有 `equals`/`hashCode`、按引用比较**。

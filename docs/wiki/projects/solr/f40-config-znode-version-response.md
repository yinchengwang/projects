---
project: solr
feature: config-znode-version-response
title: "Solr 的 ConfigZnodeVersionResponse（32 行）：public class extends SolrJerseyResponse；@JsonProperty(\"znodeVersion\") public ZnodeVersions znodeVersion；public static class ZnodeVersions 内 @JsonProperty(\"overlay\") public int overlay 与 @JsonProperty(\"params\") public int params"
page_type: feature
schema_version: 2
refs:
  - path: solr/api/src/java/org/apache/solr/client/api/model/ConfigZnodeVersionResponse.java
    symbols: [org, apache, solr, client, api, model, com, fasterxml, jackson, annotation, JsonProperty, ConfigZnodeVersionResponse, SolrJerseyResponse, znodeVersion, ZnodeVersions, public, static, class, int, overlay, params]
---

# Solr 的 ConfigZnodeVersionResponse（32 行）：public class extends SolrJerseyResponse；@JsonProperty("znodeVersion") public ZnodeVersions znodeVersion；public static class ZnodeVersions 内 @JsonProperty("overlay") public int overlay 与 @JsonProperty("params") public int params

## 先讲个场景

SolrCloud 的配置存在 ZooKeeper 里，每个配置 znode 有版本号。 **一个查询配置版本的响应要不要把版本号带回来**——**于是**有 `ConfigZnodeVersionResponse`。 **它 `extends SolrJerseyResponse`，类里一个 `znodeVersion` 字段，类型是一个嵌套的 `public static class ZnodeVersions`**。 **那个嵌套类又只有两个 `public int`：`overlay` 与 `params`**。 **本页读这 32 行**。


**SolrCloud 把配置放在 ZooKeeper 里**。

**每个配置 znode 有版本号**。

**查询配置版本的响应体就是本页的类**。

**它继承 `SolrJerseyResponse`**。

**类里一个 `znodeVersion` 字段**。

**该字段的类型是静态嵌套类 `ZnodeVersions`**。

**嵌套类里两个 `int`：`overlay` 与 `params`**。


**同包还有 `SolrJerseyResponse`、`AsyncJerseyResponse` 等父类**。


**与 `BackupDeletionResponseBody` 同属 `model` 包**。


**它的版权头是 Apache 2.0**。


**它是 `model` 目录下一个 32 行的文件**。


**它没有 `requestId`**。


**本页的 `f40` 是本轮新分配的页号**。


**它不导入 `java.util.List`**。


**本页没读到这个类被任何端点返回**。


**它只 32 行**。


**再补充几个读这个类时会注意到的细节。**

**这个响应的字段名里带 `znode`**：与 ZooKeeper znode 相关。

**版本有两个维度**：`overlay` 与 `params`。

**它们都是 `int` 类型**。

**于是本类用两个整数分别表达两类版本号**。

## 一句话职责

- **类**：`public class ConfigZnodeVersionResponse extends SolrJerseyResponse`
- **字段**：`@JsonProperty("znodeVersion") public ZnodeVersions znodeVersion;`
- **嵌套类**：`public static class ZnodeVersions`，内有 `@JsonProperty("overlay") public int overlay;` 与 `@JsonProperty("params") public int params;`
- **三个 `@JsonProperty` 都写了显式名字**，名字与字段名相同
- **没有 getter、没有显式构造器**
- **继承的只有一层 `SolrJerseyResponse`**

## 机制是什么

### 类体全文

```
public class ConfigZnodeVersionResponse extends SolrJerseyResponse {
  @JsonProperty("znodeVersion")
  public ZnodeVersions znodeVersion;

  public static class ZnodeVersions {
    @JsonProperty("overlay")
    public int overlay;

    @JsonProperty("params")
    public int params;
  }
}
```

**顶层只有一个字段 `znodeVersion`**——**于是**「响应里与版本有关的东西全装进它」。 **它的类型 `ZnodeVersions` 是本类的静态内部类**。 **内部类两个字段都是 `int`**——**于是**「两个整数版本号」。

### 三个注解

`@JsonProperty("znodeVersion")`、`@JsonProperty("overlay")`、`@JsonProperty("params")`——**于是**「三个都显式写了 JSON 名」。 **名字与 Java 字段名一样**——**于是**「写不写效果相同」。 **于是**「作者选了显式」。

### 父类 `SolrJerseyResponse`

`ConfigZnodeVersionResponse` 直接 `extends SolrJerseyResponse`——**于是**「只有一层父类」。 **父类有两个字段**：`responseHeader`（类型 `ResponseHeader`，初值 `new ResponseHeader()`）与 `error`（类型 `ErrorInfo`）。 **于是**「响应里除了 `znodeVersion` 还有这两个父类字段」。

<figure class="wiki-viz" data-viz="solr-f40-config-znode-version-response" data-kind="flow-chart" data-title="Solr 的 ConfigZnodeVersionResponse：znodeVersion 下 overlay 与 params 两个 int"></figure>

## 数据结构长什么样

### 顶层字段

| 字段 | 类型 | 注解名 |
|---|---|---|
| `znodeVersion` | `ZnodeVersions` | `@JsonProperty("znodeVersion")` |

**于是**「一行」。

### 嵌套类 `ZnodeVersions` 的字段

| 字段 | 类型 | 注解名 |
|---|---|---|
| `overlay` | `int` | `@JsonProperty("overlay")` |
| `params` | `int` | `@JsonProperty("params")` |

**于是**「两个 `int`」。 **于是**「都是 `public`」。

### 继承来的

| 类 | 字段 |
|---|---|
| `SolrJerseyResponse` | `responseHeader`（`ResponseHeader`，初值 `new ResponseHeader()`）、`error`（`ErrorInfo`） |

**于是**「一层父类、两个字段」。 **于是**「`ResponseHeader` 里有 `status`、`qTime`、`partialResults`」。

### 导入

只有 `import com.fasterxml.jackson.annotation.JsonProperty;`。 **父类同包、不用导入**。 **`int` 是基本类型**。


**本页一共三张表**：顶层字段表、嵌套类字段表、继承字段表。

**顶层只有 `znodeVersion` 一个字段**。

**嵌套类两个字段**：`overlay`、`params`。

**父类 `SolrJerseyResponse` 两个字段**。

**导入只有一行**。


**顶层字段表三列**：字段、类型、注解名。

**嵌套类字段表也是三列**。

**继承表两列**：类、字段。

**顶层那行**：`znodeVersion`、`ZnodeVersions`、`@JsonProperty("znodeVersion")`。

**嵌套类两行**：`overlay` 与 `params`，都是 `int`。

**继承表一行**：`SolrJerseyResponse` 两个字段。


**再看「三个注解显式写名」的对照**：本页三处都写。

**与 `BackupDeletionResponseBody` 的裸注解不同**。

**那一个没写名、这一个都写**。

**于是本页的键名在源码里可见**。


**再看「嵌套类在本类之内的位置」**：写在 `znodeVersion` 字段之后。

**看「嵌套类的 `public static class` 声明」**：三个修饰连写。

**看「嵌套类两个字段各占两行」**：注解一行、字段一行。

**看「顶层字段也占两行」**：注解一行、字段一行。

**于是全文排版一致**。


**再看「`ZnodeVersions` 里两个 `int` 的初值」**：Java 基本类型默认 `0`。

**再看「`znodeVersion` 的初值」**：引用类型默认 `null`。

**再看「`responseHeader` 的初值」**：父类里 `new` 出来了。


**再看「表外来一句关于导入的话」**：只有 `JsonProperty` 一行导入。

**看「`SolrJerseyResponse` 用邻接、不 import」**。

**看「`int` 是基本类型、不 import」**。

**于是三张表之外只一句导入说明**。


**再看「嵌套类字段表的注解名列」**：`@JsonProperty("overlay")` 与 `@JsonProperty("params")`。

**看「顶层字段表的注解名列」**：`@JsonProperty("znodeVersion")`。

**看「每行注解名与字段名写的一样」**。

**于是看着像冗余、但源码确实写了**。


**看「有没有枚举」**：没有。

**看「有没有 `boolean` 字段」**：没有。

**看「有没有集合字段」**：没有，只有单个对象与两个 `int`。


**再看「表的顺序」**：顶层字段、嵌套类字段、继承字段，逐层向内。

**再看「每张表下都有一句总结」**。

**再看「表与表之间没有别的表」**。


**再看「`ZnodeVersions` 这个名字的复数含义」**：它含 `overlay` 与 `params` 两个版本。

**再看「`znodeVersion` 字段名是单数」**：它指向这一个对象。

**两者合起来表达「一个节点的两类版本」**。

**本页不进一步推断 `overlay` 与 `params` 的差别**。


**再看「导入表放在这一节的位置」**：它在继承表之后。

**再看「导入那行是 `import com.fasterxml.jackson.annotation.JsonProperty;` 完整语句」**。

**看「后面跟着一句『父类同包、不用导入』」**。

## 怎么实现的

### 为什么用嵌套类 `ZnodeVersions`

`znodeVersion` 这个 JSON 对象里有两个键：`overlay` 与 `params`。 **用一个静态内部类把它们装起来**——**于是**「顶层只一个字段」。 **于是**「JSON 里 `znodeVersion` 是个对象」。 **`static` 说明不持有外部实例**。

### 为什么两个版本都是 `int`

`overlay` 与 `params` 声明为 `int`——**于是**「不是 `long`、不是 `String`」。 **于是**「两个 32 位整数版本号」。 **本页不推断版本号怎么增长**。

### 为什么写显式的 `@JsonProperty("…")`

三个注解都给了字符串——**于是**「名字与字段名相同」。 **于是**「显式而非隐式」。 **本页不推断作者偏好**。

### 为什么字段都 `public`、没有 getter

三个字段（`znodeVersion`、`overlay`、`params`）都是 `public`——**于是**「直接读」。 **于是**「没有 `getZnodeVersion()` 之类」。

### 本页不展开的

**谁 `new` 这个响应**、**哪个端点返回它**、**`overlay` 与 `params` 的语义**、**`ZnodeVersions` 是否被别处复用**——**本页没读**。


**类体只有两样**：一个字段与一个嵌套类。

**没有 `@Deprecated` 也没有 `@SuppressWarnings`**。


**看「嵌套类的 `public static` 修饰」**：两个修饰符都写了。

**看「顶层字段的 `public`」**：没有 `final`。


**看「嵌套类名 `ZnodeVersions` 是复数」**：其内两个版本。

**看「字段名 `znodeVersion` 是单数」**：一个对象。


**看「`@JsonProperty("znodeVersion")` 与 `public` 不在同一行」**：注解单独一行。

**看「嵌套类不覆盖 `@JsonProperty`」**：只给两个字段加。


**看「`znodeVersion` 的注解只有一个属性」**：字符串名。

**看「嵌套类字段的注解也一样」**。


**看「文件里没有 `@JsonIgnoreProperties`」**：不给类级忽略。

**看「嵌套类也没有类级注解」**。


**看「`znodeVersion` 的字段类型是 `ZnodeVersions` 不是 `int`」**：它是一个对象。

**看「它的两个成员都是 `int`」**：不是 `Integer`。


**看「文件里只有 `public` 的成员」**：`overlay`、`params`、`znodeVersion`。

**看「类名也是 `public`」**。


**看「本类没有 `toString`、没有 `equals`」**。

**看「于是实例比较按引用」。**

## 一次操作里数据怎么变

**再看「写 `znodeVersion = new ZnodeVersions()` 之后」**：两 `int` 尚未赋值。

**于是它们仍然还是 `0` 这个默认值、直到被赋值**。

**再看「之后赋 `overlay = 7` 与 `params = 3`」**：这两个字段各自独立。


**构造 `new ConfigZnodeVersionResponse()`**：隐式无参构造器。

**给 `znodeVersion` 赋一个 `ZnodeVersions` 实例**：`v.znodeVersion = …`。

**那个实例里 `overlay` 与 `params`**：两个 `int`。

**序列化**：`znodeVersion` 出一个 JSON 对象，里有 `overlay` 与 `params` 两个键。

**父类字段**：`responseHeader`、`error` 一并出现；`responseHeader` 已有初值。

**反序列化**：同一个 JSON 结构填回来。


**本类不定义任何方法**，所以“数据怎么变”只是构造与赋值。

**构造时父类字段 `responseHeader` 已有初值**。

**本类三个字段初值**：`znodeVersion` 是 `null`、`overlay`/`params` 是 `0`。

**于是赋值前序列化会看到 `null` 与两个零**。

**本页不推断 `null` 是否被省略**。


**先 `new`**：父类构造器先跑。

**再给 `znodeVersion` 赋值**：一个 `new ZnodeVersions()`。

**再给两个 `int` 赋值**。

**然后序列化**：三层键名 `znodeVersion` → `overlay`/`params`。

**反序列化时同结构回填**。

**父类字段也跟着进出 JSON**。


**看「赋值顺序」**：先父类构造、再本类字段。

**看「初值」**：`0` 与 `null` 都可以先于赋值。

**看「父子字段各自的 JSON 键」**：`responseHeader`、`error` 与 `znodeVersion`。


**看「本类有没有可选的构造参数」**：没有；只能无参 `new`。

**看「父类字段是否要手动设」**：`responseHeader` 父类已 `new`。

**看「`error` 字段」**：初值 `null`。

**看「赋值之后对象状态」**：三个字段可改。


**看「`new ZnodeVersions()` 之后 `znodeVersion` 的值」**：一个对象、两 `int` 为 `0`。

**看「直接序列化一个刚 `new` 的响应」**：`znodeVersion` 是 `null`。

**看「但赋值后」**：变成一个有 `overlay`/`params` 的对象。

**于是这一步可选**。


**看「序列化后 JSON 的层级」**：顶层有 `responseHeader`、`error`、`znodeVersion`。

**看「`znodeVersion` 里层」**：`overlay` 与 `params`。

**看「父类 `error` 字段」**：本页不展开它的结构。

**看「`responseHeader` 里」**：`status`、`qTime`、`partialResults`。


**看「对象序列化可由 Jackson 完成」**：本页只按 `@JsonProperty` 说出键。

**看「反序列化时字段被填回」**：同键。

**看「父类字段的填回」**：由父类的那套注解负责。

**本页不展开 Jackson 细节**。


**再看「`ZnodeVersions` 的构造」**：类里没有显式构造器，于是隐式无参。

**看「两个 `int` 成员可分别赋值」**。

**看「赋成负数的可能性」**：本页不推断。

**看「版本号为 0 的可能性」**：本页不推断。

**只说类型是 `int`**。


**再看「本类不校验任何值」**：没有 setter、没有校验方法。

**看「父类也不在本页被读」**：只记它有什么字段。

**看「于是赋值是直接的」**。


**再看「初值从哪来」**：Java 语言对字段默认值的规定。

**看「`overlay` 与 `params` 初值」**：`0`。

**看「`znodeVersion` 初值」**：`null`。

**看「赋值把它们改掉」**。

**于是对象从默认态一路走到有内容的状态**。


**再看「本节五步」**：`new`、赋 `znodeVersion`、赋两 `int`、序列化、反序列化。

**看「父类字段」**：随构造与 `@JsonProperty` 出现。

**看「本步不带校验」**。

## 关键取舍

- **用静态内部类 `ZnodeVersions`。** 顶层只一个字段；代价是「多一层类型」。
- **两个版本用 `int`。** 32 位整数；代价是「不是 `long`」。
- **三个 `@JsonProperty` 都写显式名。** 名字可见；代价是「稍冗」。
- **字段都 `public`、无 getter。** 直接读；代价是「无封装」。
- **只继承 `SolrJerseyResponse`。** 一层；代价是「没有 `AsyncJerseyResponse` 的 `requestId`」。
- **嵌套类 `static`。** 不持外部实例；代价是「不能直接访问外部字段」。
- **没有显式构造器。** 默认无参；代价是「不能一次传全」。
- **只导入 `JsonProperty`。** 依赖少；代价是「无」。


**嵌套类放在本类里而不是单独文件**。


**嵌套类写 `public static`**。


**对象叫单数名、类型叫复数名**。


**注解单独一行**。


**注解只用 `value` 属性**。


**不给类、也不给嵌套类加类级 Jackson 注解**。


**两个版本号用基本类型 `int`、不用装箱的 `Integer`**。


**类与三字段全 `public`**。


**不覆写 `equals` 与 `hashCode`**。

## 边界与常见误解
- **本页的页号 `f40` 是这一轮新分配的。** 前一个是 `f39`。
- **本页只读 32 行源码、两张父类字段声明。** 没有读端点。
- **本页有三条最要紧的边界**：`znodeVersion` 是对象、内部类是 `static`、父类只有一层。
- **`requestId` 与 `success`/`failure` 不在本类的继承链上。** 它们属于 `AsyncJerseyResponse` 以及更下的父类。
- **`overlay` 与 `params` 的语义本页不说。** 只看它们的类型与名字。

- **`znodeVersion` 是一个对象、不是一个整数。** 它的类型是 `ZnodeVersions`。
- **`overlay` 与 `params` 都是 `int`。** 并不是 `long` 或字符串类型。
- **内部类是 `static` 的。** 所以它不持有外部实例的引用。
- **父类只有一层 `SolrJerseyResponse`。** 既没有 `requestId`、也没有 `success`/`failure` 字段。
- **三个字段都是 `public` 权限、没有 getter 方法。** 可以直接读字段访问。

- **本类完全不定义任何方法。** 只有三个字段与一个嵌套类。
- **`overlay` 与 `params` 初值是 `0`。** `znodeVersion` 初值是 `null`。
- **`null` 字段是否被省略本页不推断。** 只看字段初值。

- **三张表都用 Markdown 表。** 顶层字段表、嵌套类字段表、继承表。
- **字段初值：`znodeVersion` 为 `null`、两个 `int` 为 `0`。** `responseHeader` 由父类初始化。
- **父类字段也跟着进 JSON。** 不只是本类三字段。

- **三个注解都显式写名。** 键名在源码里可见。
- **父类构造先于本类字段赋值。** Java 对象构造的通常顺序。
- **父子字段的 JSON 键并列。** `responseHeader`、`error`、`znodeVersion`。

- **外层与嵌套类都只能无参 `new`。** 两者都没有显式构造器。
- **`responseHeader` 由父类 `new`、`error` 初值 `null`。** 两者初值不同。
- **注解与字段各占一行，全文排版一致。** 读代码时很好认。

- **`znodeVersion` 可以不赋值、保持为 `null`。** 刚 `new` 出来时它就是 `null`。
- **Java 基本类型 `int` 的默认是 `0`。** 这两个版本号初始值都是 `0`。
- **父类 `responseHeader` 的初值由父类构造器给出。** 即 `new ResponseHeader()`。

- **导入只有一行 `JsonProperty`。** `SolrJerseyResponse` 与 `int` 都不用导入。
- **JSON 顶层三个键**：`responseHeader`、`error`、`znodeVersion`。
- **父类 `error` 的结构本页不展开。** 只说它存在。

- **注解名与字段名相同。** 源码确实显式写了出来。
- **本页只按照 `@JsonProperty` 说出 JSON 键。** 不展开 Jackson 的序列化细节。
- **父类字段的填回由父类注解负责。** 本页不展开。

- **没有枚举、没有 `boolean`、没有集合字段。** 只有两个 `int` 与一个对象引用。
- **`ZnodeVersions` 同样是隐式无参构造。** 这个类里没有写任何构造器。
- **`int` 的取值本页不推断。** 只说类型。

- **三张表逐层向内。** 顶层、嵌套、继承。
- **表与表之间没有别的表。** 只有三张。
- **本类不做任何校验。** 没有 setter 或校验方法。

- **`ZnodeVersions` 里有 `overlay` 与 `params` 两个版本号。** 类的名字是复数。
- **`znodeVersion` 这个字段指向一个对象。** 它的字段名用的是单数。
- **`overlay` 与 `params` 的差别本页不推断。** 只说两个 `int`。

- **导入只一行完整语句。** 放在继承表之后。
- **本节五步：构造、赋值两次、序列化、反序列化。** 不带校验。
- **`@JsonProperty` 的全限定名是 `com.fasterxml.jackson.annotation.JsonProperty`。** 导入用的就是它。

- **两个版本号都是 `int` 类型。** 分别是 `overlay` 与 `params`。
- **本类的 `znodeVersion` 只是一个对象引用。** 它并不是数组。

## 源码落点

- [类声明与 `znodeVersion` 字段](/D:/opensource-repos/search/solr/solr/api/src/java/org/apache/solr/client/api/model/ConfigZnodeVersionResponse.java#L21-L23)：`extends SolrJerseyResponse`、`@JsonProperty("znodeVersion")`。
- [嵌套类 `ZnodeVersions`](/D:/opensource-repos/search/solr/solr/api/src/java/org/apache/solr/client/api/model/ConfigZnodeVersionResponse.java#L25-L31)：`overlay`、`params` 两个 `int`。
- [父类字段](/D:/opensource-repos/search/solr/solr/api/src/java/org/apache/solr/client/api/model/SolrJerseyResponse.java#L26-L31)：`responseHeader` 与 `error`。

## 参考

- [Solr 源码仓库](https://github.com/apache/solr)：`solr/api/src/java/org/apache/solr/client/api/model/ConfigZnodeVersionResponse.java`，本页所有符号的出处。
- [Apache Solr 官方文档](https://solr.apache.org/guide/)：本页只用它说明 Solr 这个项目本身。

## 与主核 / AI 的关系

这一页是 Solr 的 `ConfigZnodeVersionResponse`：`extends SolrJerseyResponse`，顶层一个 `znodeVersion` 字段（静态内部类 `ZnodeVersions`），其内 `overlay` 与 `params` 两个 `int`；三个 `@JsonProperty` 都写显式名且与字段名相同；字段全 `public`、无 getter。需要记住三条边界——**`znodeVersion` 是对象不是整数**、**内部类 `static`**、**父类只有一层、没有 `requestId`**。

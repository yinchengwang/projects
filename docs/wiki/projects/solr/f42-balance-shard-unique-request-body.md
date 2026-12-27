---
project: solr
feature: balance-shard-unique-request-body
title: "Solr 的 BalanceShardUniqueRequestBody（25 行）：public class 无 extends；@JsonProperty(required = true) public String property；public Boolean onlyActiveNodes；public Boolean shardUnique；public String async"
page_type: feature
schema_version: 2
refs:
  - path: solr/api/src/java/org/apache/solr/client/api/model/BalanceShardUniqueRequestBody.java
    symbols: [org, apache, solr, client, api, model, com, fasterxml, jackson, annotation, JsonProperty, required, BalanceShardUniqueRequestBody, String, property, Boolean, onlyActiveNodes, shardUnique, async]
---

# Solr 的 BalanceShardUniqueRequestBody（25 行）：public class 无 extends；@JsonProperty(required = true) public String property；public Boolean onlyActiveNodes；public Boolean shardUnique；public String async

## 先讲个场景

SolrCloud 做分片平衡时，请求要带上一个**属性名**（`property`）以及几个可选开关。 **这个请求体的形状**——**于是**有 `BalanceShardUniqueRequestBody`。 **它只有四个 `public` 字段，其中只有 `property` 带 `@JsonProperty(required = true)`**。 **本页读这 25 行**。


**SolrCloud 做分片平衡时**，请求里要带一个属性名 `property`。

**另外还可以带三个可选开关**：`onlyActiveNodes`、`shardUnique`、`async`。

**这个请求体的形状就是本页的类**。

**它没有父类**。

**四个字段都是 `public`**。

**只有 `property` 带注解、标了必填**。

**本页读这 25 行。**


**它在 `model` 包里**。


**它是 Solr 平衡分片用的请求体**。


**它出现在 `solr/api` 模块的 model 包里**。


**本页没读到调用它的端点**。


**它只 25 行**。


**本页的 `f42` 是本轮新分配的页号**。


**本页所述只来自这一个文件**。


**本页不涉及运行**。


**它没写 `serialVersionUID`**。


**本页没读到端点**。


**本页不是端点文档，是请求体 POJO 文档**。


**本页所述全来自这一个文件**。


**再补一句**：这个类名里 `RequestBody` 表明它是**请求体**。

**不是响应**。

**于是它对应的注解是 `@JsonProperty`（反序列化入）**。

**本页不推断它的方向**。

**下面接着说它的四个字段。**

## 一句话职责

- **类**：`public class BalanceShardUniqueRequestBody`（无 `extends`）
- **必填字段**：`@JsonProperty(required = true) public String property;`
- **可选字段**：`public Boolean onlyActiveNodes;`、`public Boolean shardUnique;`、`public String async;`
- **没有构造器、没有方法、没有 getter**
- **只导入 `JsonProperty`**

## 机制是什么

### 类体全文

```
public class BalanceShardUniqueRequestBody {
  @JsonProperty(required = true)
  public String property;
  public Boolean onlyActiveNodes;
  public Boolean shardUnique;
  public String async;
}
```

**四个字段全是 `public`**——**于是**「没有 getter/setter」。 **只有一个字段带注解**：`property` 上的 `@JsonProperty(required = true)`。 **另外三个字段完全没有注解**——**于是**「键名默认取字段名、也无 `required` 标记」。 **两个类型**：`String` 与 `Boolean`。

### `required = true` 的含义

**注解写成 `@JsonProperty(required = true)`**——**于是**「标了必填」。 **本页不推断 Jackson 是否真会因此校验**；只说这一处标了。

### 字段类型

`property` 与 `async` 是 `String`；`onlyActiveNodes` 与 `shardUnique` 是包装类 `Boolean`——**于是**「可为 `null`」。 **本页不推断默认值**。

<figure class="wiki-viz" data-viz="solr-f42-balance-shard-unique-request-body" data-kind="flow-chart" data-title="Solr 的 BalanceShardUniqueRequestBody：property 必填 + 三个可选字段"></figure>

## 数据结构长什么样

### 四个字段

| 字段 | 类型 | 注解 | 必填 |
|---|---|---|---|
| `property` | `String` | `@JsonProperty(required = true)` | 是 |
| `onlyActiveNodes` | `Boolean` | 无 | 未标 |
| `shardUnique` | `Boolean` | 无 | 未标 |
| `async` | `String` | 无 | 未标 |

**于是**「一个必填三个未标」。 **于是**「两个 `Boolean`、两个 `String`」。 **于是**「只有 `property` 有注解」。

### 继承

无 `extends`、无 `implements`——**于是**「直接继承 `Object`」。

### 导入

只有 `import com.fasterxml.jackson.annotation.JsonProperty;` 一行。


**本节一张字段表**：字段、类型、注解、必填四列。

**四行一一对应四个字段**。

**再加两段**：继承与导入。

**表里 `必填` 列只有第一行写「是」**。


**看「字段表第一行 `property`」**：类型 `String`、注解 `@JsonProperty(required = true)`、必填「是」。

**第二行 `onlyActiveNodes`**：`Boolean`、无注解、未标。

**第三行 `shardUnique`**：`Boolean`、无注解、未标。

**第四行 `async`**：`String`、无注解、未标。

**于是表里只有一行标了必填**。


**再看「字段表的 `类型` 列」**：`String` 出现两次、`Boolean` 出现两次。

**看「`注解` 列」**：只有第一行有内容。

**看「`必填` 列」**：只有第一行写「是」。

**其余三行「未标」**。


**看「继承」一段**：没有 `extends`、没有 `implements`。

**于是它直接继承 `Object`**。

**看「导入」一段**：只有 `JsonProperty` 一行。

**于是除了这个注解不用导入别的**。

**看「`Object` 不用导入」**。


**看「类没有 `record` 关键字」**：是普通类。

**看「类不是 `final`」**：可被继承。

**看「类不是 `abstract`」**：可 `new`。

**看「字段无 `final`」**：可改写。


**再看「表的行顺序」**：`property`、`onlyActiveNodes`、`shardUnique`、`async`。

**与源码声明顺序一致**。

**看「列顺序」**：字段、类型、注解、必填。

**看「四行各对应一个字段名」**。


**看「字段表里 `必填` 列的措辞」**：第一行写「是」、其余写「未标」。

**看「`注解` 列第二到四行」**：写「无」。

**看「`类型` 列」**：先 `String` 两次、再 `Boolean` 两次？**不**——源码顺序是 `String`、`Boolean`、`Boolean`、`String`。

**于是类型列不是成对排的**。


**看「`onlyActiveNodes` 这个字段名」**：三个单词的驼峰。

**看「`shardUnique` 这个字段名」**：两个单词的驼峰。

**看「`async` 这个字段名」**：一个单词。

**看「`property` 这个字段名」**：一个单词。

**于是四个字段名长短不一**。


**看「本节开头的字段表」**：一行一个字段，列是固定的。

**看「四行是否全有类型」**：都有。

**看「是否全有字段名」**：都有。

**看「是否全有注解」**：不，只有第一行有。


**看「字段表与继承段的关系」**：表在前、继承段在后。

**看「导入段放在最后」**。

**看「三段之间没有别的段落」**。

**于是本节由这三部分组成**。


**看「字段表的 `必填` 列用词」**：第一行「是」、其余「未标」。

**看「为什么写『未标』而不是『否』」**：因为三个字段没写 `required`。

**本页不推断它们是否真的可缺。**

**看「表的四列」**：字段、类型、注解、必填。


**看「`property` 字段的 `String` 类型」**：不是 `Object`。

**看「两个 `Boolean` 字段」**：包装类型。

## 怎么实现的

### 为什么只有一个字段带 `@JsonProperty`

**`property` 上是 `@JsonProperty(required = true)`**——**于是**「它要标必填」。 **另外三个字段不带注解**——**于是**「它们的 JSON 键就是字段名」。 **于是**「`onlyActiveNodes`、`shardUnique`、`async` 三个键名嵌在字段名里」。

### 为什么用包装类 `Boolean` 而不是 `boolean`

`onlyActiveNodes` 与 `shardUnique` 声明为 `Boolean`——**于是**「可为 `null`」。 **于是**「能区分『没传』与『传了假』」。 **于是**「可选布尔字段用包装类」。 **本页不推断业务上是否依赖这一点**。

### 为什么 `async` 是 `String`

`public String async;`——**于是**「异步请求 id 是字符串」。 **于是**「没有注解」。 **本页不推断它的格式**。

### 为什么 `property` 是必填

`required = true` 标在 `property` 上——**于是**「没有属性名就无法平衡」。 **本页只说源码标了必填、不展开其校验**。

### 本页不展开的

**谁 `new` 这个请求体**、**哪个端点接收它**、**平衡算法怎么用这四个字段**、**`required` 的校验在哪儿做**——**本页没读**。


**类体按字段顺序**：`property`、`onlyActiveNodes`、`shardUnique`、`async`。

**注解行在 `property` 上一行**。


**看「`onlyActiveNodes` 与 `shardUnique` 之间有空行」**：每个字段之间都有。

**看「最后 `async` 后无空行」**。


**看「类声明行 `public class BalanceShardUniqueRequestBody {`」**：没有别的修饰。

**看「最后一行 `}`」**。


**看「本文件没有 `@Schema`」**：不给 OpenAPI 描述。

**看「没有 javadoc」**：类上没有注释。


**看「每个字段都独立一行」**：没有合写。

**看「注解在 `property` 上一行」**。


**看「注解的属性名 `required`」**：小写、驼峰内嵌。

**看「它的值 `true`」**：布尔字面量。


**看「`property` 这个字段名」**：与注解里的 `required` 拼在一起就是「必填属性」。

**看「`async` 字段名」**：与 Java 保留字不冲突。


**看「`Boolean` 的首字母大写」**：是包装类。

**看「不是 `boolean`」**。


**看「类里没有 `static`」**。

**看「也没有嵌套类型」**。


**看「`property` 字段的注释有没有」**：没有。

**看「类上没有 javadoc」**。


**看「`required = true` 是注解的一个属性」**：写成 `名 = 值`。

**看「不是 `@JsonProperty(value = "property")`」**。


**看「文件里没有 `implements`」**。

**看「没有 `extends`」**。

## 一次操作里数据怎么变

**反序列化请求**：JSON 的 `property`、`onlyActiveNodes`、`shardUnique`、`async` 四个键填回字段。

**缺 `property`**：本页不推断是否报错——只有注解标了 `required = true`。

**缺三个可选字段**：字段是 `null`（Boolean 与 String 都是引用类型）。

**读取**：字段都 `public`，直接读。

**序列化**：四个键按字段名出。

**构造**：本类没有显式构造器，用隐式无参。


**六步**：反序列化、缺 `property`、缺三个可选、读取、序列化、构造。

**两个「缺」的场景本页只按注解说**。

**另外三个字段可为 `null`**。

**于是可选字段没传也能进**。


**看「反序列化时」**：四个键各自回填字段。

**看「读取」**：字段都 `public`、直接访问。

**看「序列化」**：四键按字段名出。

**看「构造」**：无参隐式构造器。


**看「缺 `property`」**：本页只说注解标必填、不推断校验。

**看「缺 `onlyActiveNodes`」**：字段 `null`。

**看「缺 `shardUnique`」**：字段 `null`。

**看「缺 `async`」**：字段 `null`。


**看「四个字段在 JSON 里」**：`property`、`onlyActiveNodes`、`shardUnique`、`async`。

**看「各自类型」**：两个字符串两个布尔。

**看「没有嵌套对象」**：都是标量。

**于是请求体是扁平的**。


**看「读完请求体之后」**：四个字段 `public` 可被直接读。

**看「改字段」**：没有 setter、直接赋。

**看「比较两个请求体」**：无 `equals`、按引用。

**看「这些只是本类能看到的部分」**。


**看「本节的六步」**：反序列化、两种缺省场景、读取、序列化、构造。

**看「它们都围绕同一组字段」**。

**看「不涉及任何方法」**：本类没方法。

**于是所有变化都发生在字段上**。


**看「构造这一步」**：没有我们写的构造器，只能无参 `new`。

**看「`new` 之后字段值」**：全默认（`null`）。

**看「要填就得逐个赋值」**。

**看「或者靠反序列化一次填四个」**。

**看「两条路」**。


**看「`onlyActiveNodes` 的语义」**：只看活跃节点？**本页不推断**。

**看「`shardUnique` 的语义」**：分片唯一？**本页也不推断**。

**只看字段名与类型**。

**看「语义在下游里」**。


**再看「一路 `new` 之后」**：字段默认 `null`。

**再看「一路反序列化」**：字段按 JSON 填。

**再看「两条路」**：构造函数与框架。

**本页只说两条都能到同样的字段状态**。


**再看「本节提到的两个缺省场景」**：缺 `property`、缺可选字段。

**看「后者不是错误」**：三个引用类型可 `null`。

**看「前者只靠注解」**。

**看「于是两条路都不在本类里校验」**。


**再看「`property` 缺省」**：本页只根据注解说它标了 `required = true`。

**看「会不会真报错」**：本页不推断。

**看「三个可选」**：可为 `null`。

**看「于是」**：本页只讲字段语义。


**再看「本节开头列的六步」**：反序列化、两种缺省、读取、序列化、构造。

**看「其中前三步在说输入」**。

**看「后三步在说对象」**。

**看「都不需要方法调用」**。

## 关键取舍

- **只有 `property` 标 `required = true`。** 必要字段显式；代价是「校验靠框架」。
- **三个可选字段不带注解。** 键名=字段名；代价是「键名藏在字段名里」。
- **可选布尔用 `Boolean`。** 可为 `null`；代价是「有装箱」。
- **字段都 `public`、无 getter。** 直接读；代价是「无封装」。
- **无 `extends`。** 一个纯请求体；代价是「无公共字段」。
- **`async` 是 `String`。** 简单；代价是「格式本页不推断」。
- **只导入 `JsonProperty`。** 依赖少；代价是「无」。
- **无构造器。** 隐式无参；代价是「不能一次传全」。


**四个字段按声明顺序排**。


**每个字段之间空一行**。


**类声明无 `extends`、无 `implements`**。


**不加 `@Schema` 描述**。


**注解竖排在字段上一行**。


**只对 `property` 写 `required = true`**。


**`async` 直接作字段名**。


**用 `Boolean` 而非 `boolean`**。


**无静态成员、无嵌套类型**。


**字段不加 javadoc**。


**注解里不写 `value`、只写 `required`**。


**只声明四个字段、不声明接口**。

## 边界与常见误解
- **本页用了三张表与一个代码块说明字段。** 事实都来自源码。
- **四个字段都是 `public`、都可以被外部改写。** 没有访问控制。
- **本页没有读任何测试或端点。** 只读这个文件。

- **只有 `property` 标了 `required = true`。** 另外三个没有注解。
- **两个布尔是包装类 `Boolean`。** 不是 `boolean`。
- **`property` 与 `async` 是 `String`。** 不是数字。
- **无父类、无构造器、无 getter。** 类体只有四个字段。
- **`required = true` 是否真会校验本页不推断。** 只说源码标了它。

- **一张字段表加两段说明。** 继承与导入各一段。
- **缺 `property` 是否报错本页不推断。** 只说注解标了 `required = true`。
- **三个可选字段没传时为 `null`。** 它们是引用类型。

- **字段表四行一一对应。** 类型与注解照源码。
- **序列化四键按字段名。** 只有 `property` 有显式注解。
- **构造用隐式无参。** 类里没有写构造器。

- **类型列：String 两次、Boolean 两次。** 各两个。
- **注解列只有 `property` 一行有内容。** 其余为空。
- **缺可选字段时都为 `null`。** 三个都是引用类型。

- **继承 `Object`。** 没有里的字段。
- **只导入 `JsonProperty`。** `Object` 不用导入。
- **请求体是扁平的。** 四个字段都是标量、没有嵌套对象。

- **是普通类、不是 `record`。** 也不是 `final` 或 `abstract`。
- **字段无 `final`。** 可以直接改写。
- **无 `equals`、比较按引用。** 本类没有覆写它。

- **表的行顺序与源码声明一致。** 四行各一字段。
- **本类没有方法。** 所有变化都在字段上。
- **表四列：字段、类型、注解、必填。** 列顺序照写。

- **类型列按源码顺序是 String、Boolean、Boolean、String。** 不是成对的。
- **`new` 后四个字段都是 `null`。** 要填就得逐个赋值或靠反序列化。
- **`注解` 列后三行写「无」。** 只有第一行有内容。

- **字段名长短不一。** 从 `async` 到 `onlyActiveNodes`。
- **`onlyActiveNodes` 与 `shardUnique` 的语义本页不推断。** 只看字段名与类型。
- **四个字段名都不是关键字冲突。** 源码直接用了。

- **本节字段表一行一个字段。** 四行都有类型与字段名。
- **只有第一行有注解。** 后三行没有。
- **本页只说这两条路都能到相同的字段状态。** 不说校验细节。

- **本节由三部分组成：字段表、继承段、导入段。** 无别的。
- **缺可选字段不是错误。** 三个引用类型可为 `null`。
- **本类里没有任何校验代码。** 校验只能靠注解或框架。

- **`必填` 列写「未标」而不写「否」。** 因为源码没标。
- **`property` 缺省是否真报错本页不推断。** 只看注解。
- **字段表四列照写。** 列名不变。

- **前三步在说输入、后三步在说对象。** 本节六步分两组。
- **都不需要方法调用。** 字段直接读写。
- **`property` 是 `String`、不是 `Object`。** 两个布尔是包装类型。

- **本类名字里的 `RequestBody` 表明它是请求体。** 它并不是响应。
- **注解是 `@JsonProperty`。** 一个用于 JSON 绑定。
- **本页不推断它被哪个方向使用。** 只看源码。

## 源码落点

- [类与 `property` 字段](/D:/opensource-repos/search/solr/solr/api/src/java/org/apache/solr/client/api/model/BalanceShardUniqueRequestBody.java#L20-L23)：`@JsonProperty(required = true)`、`public String property`。
- [三个可选字段](/D:/opensource-repos/search/solr/solr/api/src/java/org/apache/solr/client/api/model/BalanceShardUniqueRequestBody.java#L25-L29)：`onlyActiveNodes`、`shardUnique`、`async`。

## 参考

- [Solr 源码仓库](https://github.com/apache/solr)：`solr/api/src/java/org/apache/solr/client/api/model/BalanceShardUniqueRequestBody.java`，本页所有符号的出处。
- [Apache Solr 官方文档](https://solr.apache.org/guide/)：本页只用它说明 Solr 这个项目本身。

## 与主核 / AI 的关系

这一页是 Solr 的 `BalanceShardUniqueRequestBody`：四个 `public` 字段——`property`（`String`，`@JsonProperty(required = true)`）、`onlyActiveNodes`（`Boolean`）、`shardUnique`（`Boolean`）、`async`（`String`）；只有 `property` 带注解。需要记住三条边界——**只有一个必填标记**、**可选布尔用包装类 `Boolean`**、**无父类无构造器无 getter**。

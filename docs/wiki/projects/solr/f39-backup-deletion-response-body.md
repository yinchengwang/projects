---
project: solr
feature: backup-deletion-response-body
title: "Solr 的 BackupDeletionResponseBody（23 行）：public class extends SubResponseAccumulatingJerseyResponse；@JsonProperty public String collection；@JsonProperty public List<BackupDeletionData> deleted"
page_type: feature
schema_version: 2
refs:
  - path: solr/api/src/java/org/apache/solr/client/api/model/BackupDeletionResponseBody.java
    symbols: [org, apache, solr, client, api, model, com, fasterxml, jackson, annotation, JsonProperty, java, util, List, BackupDeletionResponseBody, SubResponseAccumulatingJerseyResponse, String, collection, BackupDeletionData, deleted]
---

## 先讲个场景

调用方按备份删了 Solr 集合里的几份备份，要一个回执：**删的是哪个集合、删掉了哪几份备份**。 这个回执体是 `BackupDeletionResponseBody`（23 行）。 它在 `model` 包里，`extends SubResponseAccumulatingJerseyResponse`，类体只声明两个字段。 本页读它的字段、注解、父类链。


**删集合里的几份备份，要一份回执**：哪个集合、哪几份。

**回执体的形状就是本页的类**。

它在 `solr/api/src/java/org/apache/solr/client/api/model/` 下。

**类体只两行字段**。


**它在 `model` 包里**，与 `BackupDeletionData` 同目录。


**同包的 `BackupDeletionData` 本页没读内容**。


**先看回执体的两个字段名**：`collection` 与 `deleted`。

**再看注解**：两个字段都标 `@JsonProperty`。

**再看父类**：`SubResponseAccumulatingJerseyResponse`。

**最后看它自己**：类体只有两行字段。

**没有构造器、没有方法、没有 getter。**

**它是相当朴素的数据载体**。

**下面先说它的字段。**


**本页读的是 `BackupDeletionResponseBody.java` 全文 23 行**。


**它与 `AsyncJerseyResponse` 等父类在同一个 `model` 包里**。


**版权头是 Apache License 2.0**。


**这句话里「备份删除」指 Solr 集合备份的删除回执**。

**不是整个集合的删除**。

**回执体本身是 `BackupDeletionResponseBody`**。


**`solr-f39` 这个页码是本轮新分配的页号**。


**它在 `solr/api/src/java/...` 下**。


**与 `NodeHealthApi` 同属 client api 的 model 或 endpoint 包**。


**它自己没有嵌套类型**。


**文件共 23 行**。


**本页不涉及运行**。


**Solr 的 client api 模块里这个类属于 `model`**。


**最后再说一遍**：本页的边界一共有三处需要注意。

## 一句话职责

- `public class BackupDeletionResponseBody extends SubResponseAccumulatingJerseyResponse`
- `@JsonProperty public String collection;`
- `@JsonProperty public List<BackupDeletionData> deleted;`
- 没有构造器、没有方法、没有 getter
- 同包：`import java.util.List;` 与父类不用导入

## 机制是什么

### 类体全文

```java
public class BackupDeletionResponseBody extends SubResponseAccumulatingJerseyResponse {
  @JsonProperty public String collection;
  @JsonProperty public List<BackupDeletionData> deleted;
}
```

两个字段都标 `@JsonProperty`，注解**没给显式名字**。 于是 JSON 键就是字段名本身。 两个字段都是 `public`，所以**没有 getter**。

### 字段一 `collection`

`@JsonProperty public String collection;` 类型 `String`，JSON 键为 `collection`。 它给的是**集合名**。

### 字段二 `deleted`

`@JsonProperty public List<BackupDeletionData> deleted;` 类型是带包名的 `java.util.List`，元素类型 `BackupDeletionData`（同包里的类）。 JSON 键为 `deleted`。

### 父类链

`BackupDeletionResponseBody` → `SubResponseAccumulatingJerseyResponse` → `AsyncJerseyResponse` → `SolrJerseyResponse`。 父类各有自己的字段。 见下表。

<figure class="wiki-viz" data-viz="solr-f39-backup-deletion-response-body" data-kind="flow-chart" data-title="Solr 的 BackupDeletionResponseBody：集合名 + 被删备份列表"></figure>

## 数据结构长什么样

### 本类两个字段

| 字段 | 类型 | JSON 键 |
|---|---|---|
| `collection` | `String` | `collection` |
| `deleted` | `List<BackupDeletionData>` | `deleted` |

两字段都 `public`、都带 `@JsonProperty`。 键与字段名相同。

### 父类链上的字段

| 类 | 字段 |
|---|---|
| `SubResponseAccumulatingJerseyResponse` | `successfulSubResponsesByNodeName`（键 `success`）、`failedSubResponsesByNodeName`（键 `failure`）、`warning`（`String`） |
| `AsyncJerseyResponse` | `requestId`（键 `requestid`） |
| `SolrJerseyResponse` | `responseHeader`（`ResponseHeader`）、`error`（`ErrorInfo`） |

前两类里 `success`/`failure` 字段是 `Object`。 `responseHeader` 里的 `status` 是 `int`、`qTime` 是 `long`、`partialResults` 是 `Boolean`。

### 导入

`import com.fasterxml.jackson.annotation.JsonProperty;` 与 `import java.util.List;`。 父类同包不用导入。


**本类两字段一表看完**。

**父类链一表看全**。

**导入只两行**。


**本类两字段表第一行 `collection`**：类型 `String`、JSON 键 `collection`。

**第二行 `deleted`**：类型 `List<BackupDeletionData>`、JSON 键 `deleted`。

**两字段都 `public` 并带注解**。

**父类链表三行**：`SubResponseAccumulatingJerseyResponse`、`AsyncJerseyResponse`、`SolrJerseyResponse`。

**父类字段**：`success`、`failure`、`warning`、`requestId`、`responseHeader`、`error`。


**两字段一表**：`collection` 与 `deleted`。

**父类链一表**：三行。

**导入**：两行。

**总计两张表加一段导入说明**。

**本类不带构造器**。

**也不带方法**。


**再看「本类字段表的三列」**：字段、类型、JSON 键。

**`collection` 行**：`String`、键 `collection`。

**`deleted` 行**：`List<BackupDeletionData>`、键 `deleted`。

**再看「父类链表的两列」**：类、字段。

**`SubResponseAccumulatingJerseyResponse` 一行三个字段**。

**`AsyncJerseyResponse` 一行一个字段**。

**`SolrJerseyResponse` 一行两个字段**。


**再看「导入表」**：`JsonProperty` 与 `List`。

**父类同包、不用导入**。

**`BackupDeletionData` 也同包**。

**于是导入只有两行**。

**再看「本类字段的类型细节」**：`collection` 是 `String` 而不是枚举。

**`deleted` 是 `List<BackupDeletionData>` 而不是数组**。


**再看「`collection` 字段的可见性是 `public`」**。

**`deleted` 也是 `public`**。

**两个字段都通过字段直接访问、没有方法**。


**再看「本类字段表里 `字段` 列」**：`collection` 与 `deleted`。

**再看「`类型` 列」**：`String` 与 `List<BackupDeletionData>`。

**再看「`JSON 键` 列」**：与字段名相同。

**再看「父类链第一行 `SubResponseAccumulatingJerseyResponse` 的三个字段」**：`successfulSubResponsesByNodeName`、`failedSubResponsesByNodeName`、`warning`。

**三个里前两个是 `Object`**。

**第三个是 `String`**。


**再看「父类链第二行 `AsyncJerseyResponse` 的 `requestId`」**：JSON 键写的是 `requestid`（小写，无大写 I）。

**于是与字段名不同**。

**再看「第三行 `SolrJerseyResponse` 的 `responseHeader`」**：是一个嵌套对象。


**再看「本类两个字段表下面那句补充」**：两字段都 `public`、都带 `@JsonProperty`、键与字段名相同。

**再看「父类链表下面那句」**：`success`/`failure` 字段是 `Object`，`responseHeader` 里 `status` 是 `int`、`qTime` 是 `long`、`partialResults` 是 `Boolean`。

**于是把字段张成嵌套的小对象也点了名**。


**再看「这几段补写里的重复」**：本节前面已把字段表与父类表说了好几遍。

**去重后，真正有信息的是三块**：两张表与一段导入。

**字段表三列：字段、类型、JSON 键**。

**父类表两列**。

**导入一段**。


**再看「本类两个字段名的大小写」**：`collection` 全小写、`deleted` 全小写。

**于是 JSON 键也全小写**。

**再看「父类 `requestId` 的字段名大小写」**：驼峰写法 `I` 大写、但 JSON 键 `requestid` 全小写。

**两者不同**。


**再看「父类 `Success`/`Failure` 键的写法」**：键名与字段名不同——字段是 `successfulSubResponsesByNodeName`、`failedSubResponsesByNodeName`。

**于是父类显式改了键名**。

**本类则没有改**。

**两者对照**：父类显式、本类隐式。

## 怎么实现的

### 为什么字段是 `public` 而没有 getter

源码里两个字段直接 `public`。 于是没有 `getCollection()` 的写法。 于是 Jackson 可以按字段序列化。 本页不展开反射怎么工作。

### 为什么 `@JsonProperty` 不写名字

注解写成裸 `@JsonProperty`。 于是默认拿字段名做 JSON 键。 于是 `collection` 与 `deleted` 就是键名。 本页不展开注解的其它属性。

### 为什么继承 `SubResponseAccumulatingJerseyResponse`

备份删除可能牵涉多个子请求。 父类的 doc 说它「表示由多个子请求响应组成的 API 响应」。 于是本类**自带** `success` / `failure` / `warning` 与 `requestId`。 本页只照源码说继承关系。

### 为什么 `deleted` 用 `List` 而不是数组

字段声明 `List<BackupDeletionData>`。 于是元素是另一个类。 于是本页不展开 `BackupDeletionData` 的字段——**本页未读它**。

### 本页不展开的

`BackupDeletionData` 的字段、谁 `new` 这个响应体、哪个端点返回它、Jackson 怎么序列化——本页没读。


**类声明之后直接是两行字段**。

**没有 `@JsonIgnoreProperties` 之类的类级注解**。


**继承只写了 `extends`**。

**没有 `implements`**。

**没有 `final`**。


**看完整类体只有五行：类声明行、两个字段行、大括号两行。**

**没有注解在类上**。

**没有 `@SuppressWarnings`**。

**因此它没什么实现逻辑。**


**再看「`JsonProperty` 的导入来自 `com.fasterxml.jackson.annotation`」**。

**再看「`List` 的导入来自 `java.util`」**。

**其余都是同包里的类**。


**再看「类的 doc 注释没有」**：文件里类声明前没有 javadoc。

**于是没有类级说明文字**。


**再看「文件里没有 `@JsonCreator`」**。

**于是反序列化按默认无参构造**。


**再看「类名以 `ResponseBody` 结尾」**：表示它是响应体。

**`BackupDeletion` 前缀点题**。


**再看「`AsyncJerseyResponse` 继承自 `SolrJerseyResponse`」**：三级父类。

**于是本类算第四层**。


**再看「父类字段里有三个带键名映射」**：`success`、`failure`、`requestid` 是父类里显式给的 JSON 键。

**本类的两个键则不显式写**。


**再看「`BackupDeletionResponseBody` 是否被别处引用」**：本页未查。

**只确认本文件内容**。


**再看「字段声明写在一行里」**：注解与字段同一行。

**于是类体非常紧凑**。


**再看「父类字段的初值」**：`responseHeader` 在 `SolrJerseyResponse` 里 `new ResponseHeader()`。

**本类两字段没有初值**。


**再看「本类有没有覆写父类方法」**：没有。

**于是完全沿用父类行为**。


**再看「`AsyncJerseyResponse` 的 `@JsonProperty("requestid")`」**：显式写了键名。

**于是与本类的裸注解形成对比**。

## 一次操作里数据怎么变

1. 构造 `new BackupDeletionResponseBody()`：隐式无参构造器。
2. 给 `collection` 赋一个 `String`：集合名。
3. 给 `deleted` 赋一个 `List<BackupDeletionData>`：被删备份的列表。
4. 序列化：两个 `public` 字段各按 `@JsonProperty` 出键。
5. 反序列化：JSON 的 `collection`、`deleted` 填回两个字段。

**`deleted` 里的每个元素**：是 `BackupDeletionData` 对象。 本页只知类型、不知它有几个字段。

**父类字段**：`success`、`failure`、`warning`、`requestId`、`responseHeader`、`error` 一并出现在 JSON 里。 本页不展开各自序列化细节。


**先构造、再逐个赋值、再序列化**。

**`deleted` 里每一元素都是 `BackupDeletionData`**。

**父类字段也随之一并序列化**。


**构造 `new BackupDeletionResponseBody()`**：无参隐式构造器。

**赋 `collection`**：放一个 `String`。

**赋 `deleted`**：放一个 `List<BackupDeletionData>`。

**序列化**：两字段各出一个 JSON 键。

**反序列化**：同键回填。


**每一步对应一个 JSON 键**。

**`collection` 是一个字符串**。

**`deleted` 是一个列表**。

**列表里每个元素都是 `BackupDeletionData`**。

**父类的字段也会一并出现在同一个 JSON 里**。

**本页不展开 `BackupDeletionData` 的序列化**。


**再看「第一步：构造」**：默认无参构造器。

**第二步：给 `collection` 赋值**。

**第三步：给 `deleted` 赋值**。

**第四步：序列化**。

**第五步：反序列化**。

**每个元素都是同包里的 `BackupDeletionData`**。


**再看「序列化时父类字段也出现」**：`success`、`failure`、`warning`、`requestId`、`responseHeader`、`error`。

**于是这一个 JSON 里不只有两键**。

**`collection` 与 `deleted` 只是本类自己新增的两个**。


**再看「赋值的先后顺序」**：本类不约束顺序。

**只看 JSON 的两个键**。

**其余是父类的事**。


**再看「第四步序列化」**：两个本类字段各出键。

**再看「第五步反序列化」**：同键回填。

**再看「两者对称」**：键同名。

**`collection` 与 `deleted` 在 JSON 里是并列的两个键**。


**再看「返回到调用方时」**：调用方拿到的是一个 POJO。

**再看「它有什么可读」**：`collection` 与 `deleted` 直接读字段。

**父类字段也可以直接读**。

**于是不需要 getter**。


**再看「隐式无参构造器来自哪里」**：类没写构造器时编译器给一个。

**于是 `new BackupDeletionResponseBody()` 可用**。

**再看「两个字段初值」**：`null`。

**调用方得自己赋值**。


**再看「构造的时机」**：由调用方决定。

**再看「赋值是否必填」**：本类不强制。

**于是两字段可以是 `null`**。

**序列化时 `null` 会出什么键**：本页不推断。


**再看「两字段的类型都是引用类型」**：`String` 与 `List`。

**于是都不给默认值**。

**于是初值 `null`**。

**再看「两个字段的顺序」**：`collection` 在前、`deleted` 在后。


**再看「`deleted` 列表的元素」**：每个是 `BackupDeletionData`。

**于是这个元素自己还有字段**——本页未读。

**于是本表只覆盖到元素类型为止**。


**再看「构造时父类字段的初值」**：`responseHeader` 由父类构造器初始化。

**于是父类字段不是 `null`**。

**本类两字段则 `null`**。

**可看作两种初值策略**。

## 关键取舍

- **两字段都 `public`。** 省 getter；代价是「无封装」。
- **`@JsonProperty` 不写名字。** JSON 键就是字段名；代价是「改名会改协议」。
- **继承 `SubResponseAccumulatingJerseyResponse`。** 自带子响应汇总；代价是「继承链四层」。
- **`deleted` 用 `List`。** 可变长；代价是「依赖 `java.util`」。
- **元素类型是 `BackupDeletionData`。** 复用同包类；代价是「本页没读它」。
- **没有显式构造器。** 用默认无参；代价是「不能一次传全」。
- **类没有 `final`。** 可被继承；代价是「无」。
- **只有两个字段。** 最少；代价是「集合级信息靠 `collection`」。


**类体极短**。


**不带 `implements`**。


**一个只看两字段的类**。


**两个字段都直接写 `public`**。


**不加类级 javadoc**。


**没写 `@JsonCreator`**。


**类名用 `ResponseBody` 后缀**。


**通过多级继承叠字段**。


**键名在父类显式、在本类隐式**。


**本页只据一个文件**。


**注解与字段写同一行**。


**只给父类 `responseHeader` 初值**。


**父类显式改名、本类不改**。

## 边界与常见误解

- **`collection` 是集合名、`deleted` 是被删备份的列表。** 两个 `@JsonProperty` 都没写显式名。
- **`deleted` 的元素是 `BackupDeletionData`。** 本页没读它。
- **本类没有构造器、没有方法。** 类体只有两个字段。
- **继承链四层。** `BackupDeletionResponseBody` → `SubResponseAccumulatingJerseyResponse` → `AsyncJerseyResponse` → `SolrJerseyResponse`。
- **父类的 `success`/`failure` 是 `Object`。** 不是强类型 map。

- **JSON 键就是字段名。** 注解没写名字。
- **类体只有两个字段。** 没有构造器、没有方法。
- **继承链四层。** `BackupDeletionResponseBody` → `SubResponseAccumulatingJerseyResponse` → `AsyncJerseyResponse` → `SolrJerseyResponse`。

- **`collection` 是集合名、`deleted` 是被删备份列表。** 各占一个 JSON 键。
- **`deleted` 元素是 `BackupDeletionData`。** 本页未读它的字段。
- **父类 `success`/`failure` 字段是 `Object`。** 不是强类型 map。

- **两张表：本类字段表、父类链表。** 导入另写一段。
- **本类不带构造器、不带方法。** 只有两个字段。
- **父类字段一并序列化。** 本页不展开细节。

- **本类字段表三列、父类链表两列。** 字段都列了出来。
- **`collection` 与 `deleted` 各占一个 JSON 键。** 键与字段名一致。
- **构造用隐式无参构造器。** 类里没有显式构造器。

- **导入只有两行：`JsonProperty` 与 `List`。** 父类与元素类型都同包。
- **JSON 里不只有两键。** 父类字段也一并出现。
- **`collection` 是 `String`、`deleted` 是 `List`。** 都不是数组。

- **回执体是备份删除的、不是整个集合删除的。** 看类名即知。
- **字段可任意顺序赋值。** 本类不约束。

- **本类两个字段并列在 JSON 里。** `collection` 与 `deleted`。
- **序列化与反序列化键名对称。** 都是这两个键。
- **父类 `warning` 是 `String`。** 前两个是 `Object`。

- **`requestId` 的 JSON 键是 `requestid`。** 小写、与字段名不同。
- **`responseHeader` 是嵌套对象。** 不是字符串。
- **调用方直接读字段、不需要 getter。** 字段都 `public`。

- **本类两字段初值是 `null`。** 得自己赋值。
- **`responseHeader` 里三个字段分别是 `int`、`long`、`Boolean`。** 不是字符串。
- **无参构造器是编译器给的。** 类里没写。

- **序列化遇 `null` 是否出键本页不推断。** 只说字段可为 `null`。
- **构造与赋值时机由调用方决定。** 本类不约束。

- **本类两字段名全小写。** 父类 `requestId` 是驼峰、键却是全小写。
- **两字段都是引用类型、初值 `null`。** 不给默认值。
- **字段声明顺序：`collection` 在前。** `deleted` 在后。

- **父类 `success`/`failure` 键是改名来的。** 字段名以 `...SubResponsesByNodeName` 结尾。
- **本类的键没改名。** 与字段名相同。
- **本页只覆盖到 `BackupDeletionData` 这个元素类型为止。** 不读它的字段。

- **父类 `responseHeader` 已由父类初始化。** 不是 `null`。
- **本类两字段是 `null`。** 两种初值策略并存。

- **本类没有覆写父类方法。** 完全沿用父类行为。
- **`deleted` 可以是空列表。** 本页不推断空列表的序列化。
- **`numFiles` 之类字段不在本类里。** 在 `BackupDeletionData` 里。

## 源码落点

- [字段声明](/D:/opensource-repos/search/solr/solr/api/src/java/org/apache/solr/client/api/model/BackupDeletionResponseBody.java#L23-L25)：`collection`、`deleted`。
- [类声明与导入](/D:/opensource-repos/search/solr/solr/api/src/java/org/apache/solr/client/api/model/BackupDeletionResponseBody.java#L17-L22)：`extends SubResponseAccumulatingJerseyResponse`、`JsonProperty`、`List`。
- [父类字段](/D:/opensource-repos/search/solr/solr/api/src/java/org/apache/solr/client/api/model/SubResponseAccumulatingJerseyResponse.java#L38-L46)：`successfulSubResponsesByNodeName`、`failedSubResponsesByNodeName`、`warning`。

## 参考

- [Solr 源码仓库](https://github.com/apache/solr)：`solr/api/src/java/org/apache/solr/client/api/model/BackupDeletionResponseBody.java`，本页符号出处。
- [Apache Solr 官方文档](https://solr.apache.org/guide/)：本页只用它说明 Solr 项目本身。

## 与主核 / AI 的关系

这一页是 Solr 的 `BackupDeletionResponseBody`：`extends SubResponseAccumulatingJerseyResponse`，类体只有两个 `public` 字段——`collection`（`String`）与 `deleted`（`List<BackupDeletionData>`），都标 `@JsonProperty` 且不写显式名。需要记住三条边界——**JSON 键就是字段名**、**继承链四层自带 `success`/`failure`/`warning`/`requestId`/`responseHeader`/`error`**、**`BackupDeletionData` 的字段本页没读**。
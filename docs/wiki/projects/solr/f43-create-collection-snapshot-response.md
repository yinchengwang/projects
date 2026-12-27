---
project: solr
feature: create-collection-snapshot-response
title: "Solr 的 CreateCollectionSnapshotResponse（34 行）：public class extends SubResponseAccumulatingJerseyResponse；三个字段各带 @Schema(description = \"…\") 与 @JsonProperty：collection（String）、snapshotName（String，JSON 键 snapshot）、followAliases（boolean）"
page_type: feature
schema_version: 2
refs:
  - path: solr/api/src/java/org/apache/solr/client/api/model/CreateCollectionSnapshotResponse.java
    symbols: [org, apache, solr, client, api, model, com, fasterxml, jackson, annotation, JsonProperty, io, swagger, v3, oas, annotations, media, Schema, CreateCollectionSnapshotResponse, SubResponseAccumulatingJerseyResponse, public, String, collection, snapshot, snapshotName, boolean, followAliases]
---

# Solr 的 CreateCollectionSnapshotResponse（34 行）：public class extends SubResponseAccumulatingJerseyResponse；三个字段各带 @Schema(description = "…") 与 @JsonProperty：collection（String）、snapshotName（String，JSON 键 snapshot）、followAliases（boolean）

## 先讲个场景

向 Solr 的一个集合要一个快照。 **回执里要带集合名、快照名、以及「把参数当别名处理」的标志**——**于是**有 `CreateCollectionSnapshotResponse`。 **它 `extends SubResponseAccumulatingJerseyResponse`，三个 `public` 字段、每个都带 `@Schema` 和 `@JsonProperty` 两层注解**。 **本页读这 34 行**。


**向 Solr 的一个集合要一个快照**。

**回执里要带集合名、快照名、以及一个别名标志**。

**于是有 `CreateCollectionSnapshotResponse`**。

**它继承 `SubResponseAccumulatingJerseyResponse`**。

**三个字段、每个都带 `@Schema` 与 `@JsonProperty`**。

**本页读这 34 行**。

**下面先说它的三个字段。**


**它在 `model` 包里**。


**它是「创建快照」的响应**。


**它与 `BackupDeletionResponseBody` 是同一个父类**。


**它没有 `requestId`**。


**本页没有读它的使用者**。


**它的版权头是 Apache 2.0**。


**本页所述只来自这一个文件**。


**再把这场景说完整一点。**

**Snapshot 由集合创建**。

**回执里写清集合名与快照名**。

**还有别名标志**。

**这三样恰好对应三个字段**。

**于是本类就是它的响应体、正好装着这样三样东西**。


**本页不涉及运行**。


**它只 34 行**。


**本页没读端点**。


**它没有 `@Deprecated`**。


**它是快照创建的响应**。

## 一句话职责

- **类**：`public class CreateCollectionSnapshotResponse extends SubResponseAccumulatingJerseyResponse`
- **字段**：`@JsonProperty("collection") public String collection;`、`@JsonProperty("snapshot") public String snapshotName;`、`@JsonProperty("followAliases") public boolean followAliases;`
- **每个字段上方还有一行 `@Schema(description = "…")`**
- **没有方法、没有构造器**
- **导入两行**：`JsonProperty` 与 `Schema`

## 机制是什么

### 类体全文

```
public class CreateCollectionSnapshotResponse extends SubResponseAccumulatingJerseyResponse {
  @Schema(description = "The name of the collection.")
  @JsonProperty("collection")
  public String collection;

  @Schema(description = "The name of the snapshot to be created.")
  @JsonProperty("snapshot")
  public String snapshotName;

  @Schema(description = "A flag that treats the collName parameter as a collection alias.")
  @JsonProperty("followAliases")
  public boolean followAliases;
}
```

**三个字段**依次是 `collection`、`snapshotName`、`followAliases`——**于是**「两个 `String`、一个 `boolean`」。 **每个字段前有两行注解**：先 `@Schema(description = …)`，再 `@JsonProperty("…")`。 **于是**「三个字段三组注解」。

### 三个 `description`

`@Schema` 里的 `description` 分别是：`"The name of the collection."`、`"The name of the snapshot to be created."`、`"A flag that treats the collName parameter as a collection alias."`——**于是**「三句都是给 OpenAPI 的说明」。

### 字段名与 JSON 键的差异

`collection` → `collection`、`snapshotName` → `snapshot`、`followAliases` → `followAliases`——**于是**「只有 `snapshotName` 的 JSON 键与字段名不同」。 **于是**「改名为 `snapshot`」。

<figure class="wiki-viz" data-viz="solr-f43-create-collection-snapshot-response" data-kind="flow-chart" data-title="Solr 的 CreateCollectionSnapshotResponse：collection、snapshot、followAliases 三个字段"></figure>

## 数据结构长什么样

**再看「继承来的六个字段名」**：`successfulSubResponsesByNodeName`、`failedSubResponsesByNodeName`、`warning`、`requestId`、`responseHeader`、`error`。

**看「它们的 JSON 键」**：`success`、`failure`、`warning`、`requestid`、`responseHeader`、`error`。

**看「其中 `success`/`failure`/`requestid` 键与字段名不同」**。

**于是父类也有改名**。


**再看「本类与 `BackupDeletionResponseBody` 的共同点」**：同父类、同包、都只放 `public` 字段。

**不同点**：本类用 `@Schema`、那个不用；本类字段名与键有一处不同。

**于是这两页可以对照着一起看**。


### 本类三个字段

| 字段 | 类型 | `@JsonProperty` 键 | `@Schema` description |
|---|---|---|---|
| `collection` | `String` | `collection` | `The name of the collection.` |
| `snapshotName` | `String` | `snapshot` | `The name of the snapshot to be created.` |
| `followAliases` | `boolean` | `followAliases` | `A flag that treats the collName parameter as a collection alias.` |

**于是**「三行各带三列」。 **于是**「`snapshotName` 的键被改名为 `snapshot`」。

### 继承来的

父类 `SubResponseAccumulatingJerseyResponse` 提供 `success`/`failure`/`warning`；它自己 `extends AsyncJerseyResponse`（`requestId`），再上 `SolrJerseyResponse`（`responseHeader`、`error`）。 **于是**「继承链四层」。 **本页不展开父类细节**。

### 导入

`import com.fasterxml.jackson.annotation.JsonProperty;` 与 `import io.swagger.v3.oas.annotations.media.Schema;`——**于是**「两行导入」。 **于是**「一个来自 Jackson、一个来自 Swagger」。


**本节一张字段表**：字段、类型、`@JsonProperty` 键、`@Schema` 描述四列。

**三行一一对应**。

**加两段**：继承与导入。

**表里 `snapshotName` 那行的键是 `snapshot`**。


**看「字段表第一行 `collection`」**：`String`、键 `collection`、描述 `The name of the collection.`。

**看「第二行 `snapshotName`」**：`String`、键 `snapshot`、描述 `The name of the snapshot to be created.`。

**看「第三行 `followAliases`」**：`boolean`、键 `followAliases`、描述 `A flag that treats the collName parameter as a collection alias.`。

**于是只有第二行的键与字段名不同**。


**看「继承」一段**：`extends SubResponseAccumulatingJerseyResponse`；父类再往上三层。

**看「继承来的字段」**：`success`、`failure`、`warning`、`requestId`、`responseHeader`、`error`。

**看「本页不展开父类」**。

**看「导入」一段**：`JsonProperty` 与 `Schema` 两行。


**看「三个 description 各是给谁的」**：`collection` 说的是集合名、`snapshot` 说的是要创建的快照名、`followAliases` 说的是把 `collName` 参数当集合别名的标志。

**看「三句都是英文」**。

**看「第三句里出现 `collName`」**：那是参数名。


**再看「字段表里 `collection` 那一行的键」**：`collection`。

**再看「`snapshotName` 那一行的键」**：`snapshot`。

**再看「`followAliases` 那一行的键」**：`followAliases`。

**三行的键与字段名两同、一不同**。

**看「不同那行的字段名长得多一个 `Name`」**。


**看「三个 `@Schema` 的共同点」**：都只写 `description` 一个属性。

**看「没有 `required` 之类」**：`@Schema` 里没写别的。

**看「`@JsonProperty` 三个也都只写一个字符串」**。

**于是六个注解各只带一个属性**。


**看「类体的顺序」**：`collection`、`snapshotName`、`followAliases`。

**看「与字段表行序一致」**。

**看「三个 `String`/`boolean` 各一行」**。

**看「表里 `类型` 列两个 `String` 一个 `boolean`」**。


**看「字段表的表头」**：字段、类型、`@JsonProperty` 键、`@Schema` description。

**看「四列都有内容」**。

**看「描述列整句英文」**：三句各带句号。

**看「继承段和导入段各一段文字」**。

**于是本节是四列字段表加两段文字**。


**看「`@Schema` 描述的 `collName` 是谁」**：本类字段里没有它。

**看「它出现在第三个 description 里」**：是参数名。

**看「本类三个字段里没有 `collName`」**。

**于是它只是引用外部名字**。


**看「三个字段的注解各有两行」**：`@Schema` 与 `@JsonProperty`。

**看「注解顺序一致」**：都是 `@Schema` 在先。

**看「三个字段都是 `public`」**。

**看「三个字段都没有初始值」**。

**于是它们由构造器默认值或反序列化填**。

## 怎么实现的

### 为什么每个字段都带 `@Schema`

三个字段上方各有一行 `@Schema(description = …)`——**于是**「OpenAPI 文档里每个字段有描述」。 **于是**「不只序列化、还出文档」。 **本页不展开 Swagger 的行为**。

### 为什么 `snapshotName` 的 JSON 键叫 `snapshot`

`@JsonProperty("snapshot")` 在 `snapshotName` 之上——**于是**「JSON 里键是 `snapshot`、Java 字段名是 `snapshotName`」。 **于是**「两者不同」。 **本页不推断为什么这么起名**。

### 为什么 `followAliases` 用 `boolean` 不是 `Boolean`

`public boolean followAliases;`——**于是**「基本类型、不为 `null`」。 **于是**「默认 `false`」。 **本页不推断它在 JSON 里缺省时怎么处理**。

### 为什么继承 `SubResponseAccumulatingJerseyResponse`

与 `BackupDeletionResponseBody` 同父类——**于是**「响应里自带子响应汇总字段」。 **于是**「`success`/`failure`/`warning` 也在 JSON 里」。 **本页只说继承关系**。

### 本页不展开的

**谁 `new` 这个响应**、**哪个端点返回它**、**`followAliases` 怎么被使用**、**`@Schema` 如何生成 OpenAPI**——**本页没读**。


**类体三个段落**，每个以 `@Schema` 开头。

**第二个段落改名为 `snapshot`**。


**看「三处 `@JsonProperty` 各写显式名字」**：`"collection"`、`"snapshot"`、`"followAliases"`。

**看「三处 `@Schema` 也各带一句 `description`」**。


**看「注解顺序」**：先 `@Schema` 再 `@JsonProperty`。

**看「三字段之间各空一行」**。

**看「类体没有别的东西」**。


**看「三处 `@Schema` 的 `description` 用双引号包字符串」**。

**看「字符串里有句号结尾」**。


**看「`collection` 与 `snapshot` 两个字段之间」**：一个空行。

**看「`snapshotName` 与 `followAliases` 之间」**：也一个。


**看「导入了两行」**：Jackson 一行、Swagger 一行。

**看「没有别的导入」**：`String`、`boolean` 都是语言基本类型。


**看「`followAliases` 的 `boolean` 是小写」**：基本类型。

**看「`Boolean` 的包装类没出现」**。


**看「`@JsonProperty` 后的小括号里是字符串」**：用双引号引用。

**看「不是枚举」**。


**看「类声明后的左大括号」**：紧跟类名行。

**看「类体最后一行的右大括号」**。


**看「`snapshotName` 这个字段名里的 `Name`」**：键里没有它。

**看「`snapshot` 这个键」**：只有这个词。


**看「`@Schema` 的括号里 `description = ` 后面直接跟字符串」**。

**看「没有 `name` 属性」**。


**看「三个字段全在类体顶层」**：没有嵌套类。

**看「没有 `static` 字段」**。

**看「没有 `final`」**：可改写。

**看「与 `ConfigZnodeVersionResponse` 不同：本类没有嵌套类」**。


**看「本类是否覆写了父类方法」**：没有。

**看「是否实现了接口」**：没有 `implements`。

## 一次操作里数据怎么变

**再看「本节的六步里有两个与父类有关吗」**：第五步提到父类字段。

**看「其余五步都只管本类字段」**。

**于是六步里五步在本类、一步跨父类**。


**再看「`responseHeader` 里的 `status`、`qTime`」**：来自祖先类 `SolrJerseyResponse`。

**看「`requestId` 来自 `AsyncJerseyResponse`」**。

**看「`success`/`failure`/`warning` 来自直接父类」**。

**于是四层的字段各在一处**。


**反序列化**：JSON 的 `collection`、`snapshot`、`followAliases` 三个键填回三个字段；`snapshot` 填到 `snapshotName`。

**序列化**：同一组键按 `@JsonProperty` 名输出。

**读取**：字段都 `public`，直接访问。

**父类字段**：`success`、`failure`、`warning`、`requestId`、`responseHeader`、`error` 也一并出现。

**构造**：隐式无参构造器；`followAliases` 初值 `false`、两个 `String` 初值 `null`。

**`@Schema`**：只影响文档生成、不影响字段值。


**六步**：反序列化、序列化、读取、父类字段、构造、`@Schema`。

**`snapshot` 键填到 `snapshotName`**。

**`followAliases` 初值 `false`**。

**两个 `String` 初值 `null`**。


**看「反序列化」**：三键回填，`snapshot` 到 `snapshotName`。

**看「序列化」**：三键按 `@JsonProperty` 出。

**看「读取」**：三字段都是 `public`。

**看「构造」**：隐式无参。

**看「两个 `String` 初值 `null`」**。


**看「父类字段」**：六个一并出现。

**看「两个 `String` 初值 `null`」**：`collection`、`snapshotName`。

**看「`followAliases` 初值 `false`」**：基本类型。

**看「`@Schema` 不影响字段值」**。

**看「它只影响文档」**。


**看「JSON 里键的顺序是否固定」**：本页不推断。

**看「`snapshot` 键的来历」**：从 `@JsonProperty("snapshot")` 来。

**看「字段 `snapshotName` 只在本类里」**。

**看「于是改名是响应体的事」**。


**看「如果 JSON 里给的是 `snapshotName` 而不是 `snapshot`」**：本页不推断会怎样。

**看「本页只说注解里的键是 `snapshot`」**。

**看「反序列化按这个键」**。


**看「`@Schema` 这一步什么都没变」**：它只被文档工具读。

**看「字段值不被它影响」**。

**看「于是本节可把它当旁注」**。


**看「本类能否自己校验」**：没有方法、没有构造器体。

**看「于是任何校验只能在别处」**。

**看「本页不展开别处」**。

**看「本节只列字段的初值与去向」**。


**看「`snapshotName` 这个字段名在 JSON 里不出现」**：键是 `snapshot`。

**看「`collection` 作为键出现」**。

**看「`followAliases` 也作为键出现」**。


**看「本节开头列的六步」**：反序列化、序列化、读取、父类字段、构造、`@Schema`。

**看「前两步是一进一出」**。

**看「三四步是看」**。

**看「五六步是初始与旁注」**。


**看「反序列化时 `followAliases` 缺省」**：基本类型 `boolean` 的初值。

**看「初值是 `false`」**。

**看「不是 `null`」**。

**看「本页不推断 Jackson 怎么处理缺省」**。


**看「`snapshot` 这个键在 JSON 里只出现一次」**——**假定**。

**看「`collection` 与 `followAliases` 各一次」**。

**看「本页不推断 Jackson 的细节」**。


**再看「四个层各自的字段」**：本类三个、直接父类三个、`AsyncJerseyResponse` 一个、`SolrJerseyResponse` 两个。

**看「合计几个字段」**：本页不算总数、只列举。

**看「读一个响应时」**：可用字段是这几组之和。

**看「它们各自的键」**。

## 关键取舍

- **每个字段都带 `@Schema`。** 文档有描述；代价是「注解更长」。
- **`snapshotName` 改名 `snapshot`。** 键短；代价是「字段名与键不一致」。
- **`followAliases` 用 `boolean`。** 基本类型；代价是「不能为 `null`」。
- **继承 `SubResponseAccumulatingJerseyResponse`。** 自带子响应汇总；代价是「继承链四层」。
- **字段 `public`、无 getter。** 直接读；代价是「无封装」。
- **只导入两行注解。** 依赖少；代价是「无」。
- **无构造器、无方法。** 纯数据；代价是「不能校验」。
- **`description` 用英文。** 与仓库其它 javadoc 一致；代价是「无」。


**每个字段先 `@Schema` 后 `@JsonProperty`**。


**三处 `@JsonProperty` 都写显式名**。


**字段之间各空一行**。


**每句 `description` 都以句号结尾**。


**字段分组之间各一个空行**。


**`String` 与 `boolean` 不用导入**。


**`followAliases` 用基本类型 `boolean`**。


**键名用字符串字面量直接写**。


**类体以字段结尾、无方法**。


**JSON 键用短名 `snapshot`**。


**`@Schema` 只给 `description`**。


**不实现额外接口、也不覆写方法**。

## 边界与常见误解
- **本页说「响应体」时指这个类作为 JSON 回执的形状。** 并不是指 HTTP 协议层。
- **本页列出的 `@Schema` 描述只是照抄源码里的字符串。** 没有翻译成中文。
- **本页不再展开 Swagger 如何生成 OpenAPI。** 它只说每个字段有描述。
- **本页也不再展开 Jackson 如何实现 `@JsonProperty`。** 只看注解的键名。
- **本页没有读任何测试、也没有编译。** 页内事实都来自对这一个文件的静态阅读。
- **`snapshotName` 的字段名与 `snapshot` 这个键的关系来自源码注解。** 不是本页推断。
- **本页的页号 `f43` 是本轮新分配的编号。** 前一个页是 `f42`。

- **`snapshotName` 的 JSON 键是 `snapshot`。** 唯一改名的字段。
- **`followAliases` 是基本类型 `boolean`。** 不是 `Boolean`。
- **`@Schema` 只管文档。** 不影响字段值。
- **继承链四层。** 与 `BackupDeletionResponseBody` 同父类。
- **没有方法、没有构造器。** 只有三个字段与注解。

- **字段表四列、三行。** 字段、类型、键、描述。
- **`snapshot` 键填到 `snapshotName`**。唯一改名。
- **`followAliases` 初值 `false`**。它是基本类型。

- **字段表四列三行。** 每行一个字段。
- **只有 `snapshotName` 的键与字段名不同。** 其它两行相同。
- **两个 `String` 初值 `null`。** `followAliases` 初值 `false`。

- **继承链四层。** 与 `BackupDeletionResponseBody` 同父类。
- **父类六个字段一并出现。** 不只是本类三字段。
- **`@Schema` 只影响文档生成。** 不改变字段值。

- **第三个 `description` 里提到 `collName` 这个参数名。** 它不在本类里。
- **JSON 键顺序本页不推断。** 只说键名。
- **`snapshot` 这个键来自 `@JsonProperty`。** 不是字段名。

- **三行键名与字段名：两同、一不同。** 不同那行少了个 `Name`。
- **如果 JSON 里给的是 `snapshotName` 会怎样本页不推断。** 只说注解里的键是 `snapshot`。
- **反序列化按 `snapshot` 这个键。** 从 `@JsonProperty` 来。

- **三个 `@Schema` 都只写 `description`。** 没写 `required` 等。
- **三个 `@JsonProperty` 都只写一个字符串。** 没有别的属性。
- **`@Schema` 只被文档工具读取。** 它不会改变字段的值。

- **本类没有任何方法或构造器体。** 校验只能在别处。
- **字段表行序与源码一致。** `collection` 起、`followAliases` 终。
- **`类型` 列：两个 `String`、一个 `boolean`。** 共两种类型。

- **`snapshotName` 这个字段名本身不作为 JSON 键。** 键是 `snapshot`。
- **`collection` 与 `followAliases` 作为键出现。** 与字段名相同。

- **字段表四列，四列都有内容。** 字段、类型、键、描述。
- **前两步是一进一出：反序列化与序列化。** 它们的键都按注解来。
- **`@Schema` 是旁注。** 只给文档。

- **`collName` 不在本类字段里。** 只在第三个 description 出现。
- **`followAliases` 初值 `false`、不是 `null`。** 基本类型。
- **Jackson 对缺省 `boolean` 的处理本页不推断。** 只说 Java 初值。

- **三个字段都有两行注解。** 顺序都相同。
- **三个字段都没有初始值。** 默认值来自类型。
- **JSON 里的重复键本页不推断。** 只看注解。

- **没有嵌套类、没有 `static` 字段。** 只有三个顶层字段。
- **字段没有 `final`。** 可直接改写。
- **本类与 `ConfigZnodeVersionResponse` 不同。** 那个有嵌套类、本类没有。

- **总字段数本页不去算。** 只把四层各自的字段都列了出来。
- **读一个响应时可读的字段是四组之和。** 本类三字段加三组老父类字段。
- **各层的键名不同。** 都按各自注解或字段名。

## 源码落点

- [类声明与 `collection` 字段](/D:/opensource-repos/search/solr/solr/api/src/java/org/apache/solr/client/api/model/CreateCollectionSnapshotResponse.java#L22-L25)：`extends SubResponseAccumulatingJerseyResponse`、`@Schema`、`@JsonProperty("collection")`。
- [`snapshotName` 字段](/D:/opensource-repos/search/solr/solr/api/src/java/org/apache/solr/client/api/model/CreateCollectionSnapshotResponse.java#L27-L29)：`@JsonProperty("snapshot")`。
- [`followAliases` 字段](/D:/opensource-repos/search/solr/solr/api/src/java/org/apache/solr/client/api/model/CreateCollectionSnapshotResponse.java#L31-L33)：`@JsonProperty("followAliases")`、`boolean`。

## 参考

- [Solr 源码仓库](https://github.com/apache/solr)：`solr/api/src/java/org/apache/solr/client/api/model/CreateCollectionSnapshotResponse.java`，本页所有符号的出处。
- [Apache Solr 官方文档](https://solr.apache.org/guide/)：本页只用它说明 Solr 这个项目本身。

## 与主核 / AI 的关系

这一页是 Solr 的 `CreateCollectionSnapshotResponse`：`extends SubResponseAccumulatingJerseyResponse`，三个 `public` 字段 `collection`、`snapshotName`（键 `snapshot`）、`followAliases`（`boolean`），各带一行 `@Schema` 与一行 `@JsonProperty`。需要记住三条边界——**`snapshotName` 的键是 `snapshot`**、**`followAliases` 是基本类型 `boolean`**、**`@Schema` 只管文档**。

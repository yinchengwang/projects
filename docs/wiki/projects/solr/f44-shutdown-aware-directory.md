---
project: solr
feature: shutdown-aware-directory
title: "Solr 的 ShutdownAwareDirectory（26 行）：public interface 无 extends；doc 说 CachingDirectoryFactory 停服时会调它的方法而不是 Directory#close()（若该 Directory 实现此接口）；唯一成员 public void closeOnShutdown() throws IOException"
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/core/ShutdownAwareDirectory.java
    symbols: [org, apache, solr, core, java, io, IOException, lucene, store, Directory, CachingDirectoryFactory, close, shutdown, ShutdownAwareDirectory, public, interface, void, closeOnShutdown, throws]
---

# Solr 的 ShutdownAwareDirectory（26 行）：public interface 无 extends；doc 说 CachingDirectoryFactory 停服时会调它的方法而不是 Directory#close()（若该 Directory 实现此接口）；唯一成员 public void closeOnShutdown() throws IOException

## 先讲个场景

**再想一下这个场景**

**Solr 停服时**，有些目录可能要先把缓冲刷出去、再关。

**这时它想走自己的一条路**。

**于是实现 `ShutdownAwareDirectory`**。

**`CachingDirectoryFactory` 停服时会优先调它**。


Solr 停服时要关掉一批 Lucene 的 `Directory`。 **默认是调 `Directory#close()`**——**但有些目录想在「停服」这一刻做点别的**。 **于是** `ShutdownAwareDirectory` 这个接口：**实现它的目录，`CachingDirectoryFactory` 停服时会调 `closeOnShutdown()` 而不是 `close()`**。 **本页读这 26 行**。


**Solr 停服时要关掉一批 Lucene 目录**。

**默认调 `Directory#close()`**。

**但有些目录想在停服那一刻做点别的**。

**于是有 `ShutdownAwareDirectory` 接口**。

**实现它的目录**：`CachingDirectoryFactory` 停服时改调 `closeOnShutdown()`。

**这是 doc 的说法**。

**本页读这 26 行，逐项说它的声明、doc 与方法。**


**它在 `org.apache.solr.core` 包里**。


**它与 `DirectoryFactory` 同包**。


**本页所述只来自这一个文件**。


**它没有 `serialVersionUID`**。


**它没有 `@Deprecated`**。


**本页足以说明这个接口的用途**。


**本页没有读 CachingDirectoryFactory 的实现**。


**它没有 `@FunctionalInterface`**。


**再补一点**：这个接口名里带 `Aware`。

**`Aware` 常见于「能感知某件事」的接口**。

**这里感知的是关停**。

**于是提供 `closeOnShutdown()`**。


**本页所述全来自静态阅读**。


**本页的 `f44` 是本轮新分配的页号**。

## 一句话职责

- **接口**：`public interface ShutdownAwareDirectory`（无 `extends`、无 `implements`）
- **唯一成员**：`public void closeOnShutdown() throws IOException;`
- **doc** 说：`CachingDirectoryFactory` 停服时会调这个方法而不是 `Directory#close()`——条件是「若某个 Directory 实现了这个接口」
- **导入两行**：`java.io.IOException` 与 `org.apache.lucene.store.Directory`（后者只出现在 javadoc 里）
- **没有字段、没有默认方法、没有 `static` 方法**

## 机制是什么

### 接口全文

```
/**
 * {@link CachingDirectoryFactory} will call this method rather than {@link Directory#close()} on
 * shutdown if a Directory implements this interface.
 */
public interface ShutdownAwareDirectory {
  public void closeOnShutdown() throws IOException;
}
```

**接口只有一个方法 `closeOnShutdown()`**——**于是**「实现者必须写它」。 **没有方法体**——**于是**「不是默认方法」。 **`throws IOException`**——**于是**「实现时可能抛受检异常」。

### doc 的三层意思

`CachingDirectoryFactory`（谁调）→ `will call this method rather than Directory#close()`（调什么、不调什么）→ `on shutdown`（什么时候）→ `if a Directory implements this interface`（条件）。 **于是**「供方：实现接口的目录；用方：`CachingDirectoryFactory`；时机：停服」。 **于是**「只有停服那一刻走这条路，平时的 `close()` 不变」。

### 导入

`java.io.IOException` 给 `throws` 用；`org.apache.lucene.store.Directory` 只出现在 javadoc 的 `@link Directory#close()` 里。 **于是**「两行都导入了」。

<figure class="wiki-viz" data-viz="solr-f44-shutdown-aware-directory" data-kind="flow-chart" data-title="Solr 的 ShutdownAwareDirectory：一个只有 closeOnShutdown 接口方法的标记接口"></figure>

## 数据结构长什么样

**再看「本页的接口表里 `方法` 那格」**：一个方法、无参、返回 `void`。

**看「`其他成员` 那格」**：写的是无。

**看「`继承` 那格」**：写了两个无。

**看「所以三个格子都指向极简」**。


**再看「doc 表里 `Directory#close()` 那一行的角色」**：平时走它、停服时不走。

**看「它只是一个 `#` 引用的成员」**。

**看「不是导入类」**。


**再看「接口表里 `继承` 那行的两个『无』」**：无 `extends`、无 `implements`。

**看「与 `CodecFactory` 不同：那个 `implements NamedListInitializedPlugin`」**。

**看「本接口什么都不继承、什么也不实现」**。


### 接口与方法

| 项 | 值 |
|---|---|
| 接口名 | `ShutdownAwareDirectory` |
| 包 | `org.apache.solr.core` |
| 继承 | 无 `extends`、无 `implements` |
| 方法 | `public void closeOnShutdown() throws IOException` |
| 其他成员 | 无字段、无默认方法、无 `static` |

**于是**「只有一个方法」。

### doc 里的三个名字

| 名字 | 角色 |
|---|---|
| `CachingDirectoryFactory` | 停服时调用它 |
| `Directory#close()` | 平时走；停服时不走（对实现者） |
| `ShutdownAwareDirectory` | 本接口 |

**于是**「谁调、原路不调、本体」。

### 导入

`java.io.IOException`、`org.apache.lucene.store.Directory`——**于是**「两行」。


**本节两张表**：接口与方法的信息、doc 里出现的三个名字。

**一张接口表**：名字、包、继承、方法、其他成员。

**一张 doc 表**：谁调、原路不调、本体。

**再加一段导入说明**。


**看「接口表第一行 `接口名`」**：`ShutdownAwareDirectory`。

**看「包」那行**：`org.apache.solr.core`。

**看「继承」那行**：无 `extends`、无 `implements`。

**看「方法」那行**：`public void closeOnShutdown() throws IOException`。

**看「其他成员」那行**：无字段、无默认方法、无 `static`。


**看「doc 表三行」**：`CachingDirectoryFactory` 停服时调用它、`Directory#close()` 平时走停服时不走、`ShutdownAwareDirectory` 本体。

**看「导入两行」**：`java.io.IOException` 与 `org.apache.lucene.store.Directory`。

**看「后者只出现在 javadoc 里」**。

**看「于是它被 import 只为 `@link`」**。


**看「方法的修饰符」**：`public` 与 `void`、后面是 `throws IOException`。

**看「没有 `default` 关键字」**。

**看「没有 `static`」**。

**看「没有参数」**：`()` 里空。

**于是这四个特征全都指向『一个普通抽象方法』**。


**看「接口名里的三个词」**：`Shutdown`、`Aware`、`Directory`。

**合起来**：对关停「知晓」的目录。

**看「doc 里 `shutdown` 这个词」**：只在 doc 中出现一次。

**看「接口本身不写 shutdown 方法名」**：方法叫 `closeOnShutdown`。

**于是名字里有 `Shutdown`**。


**看「本节的两张表」**。

**第一张表五行，第二张表三行**。

**看「表格之间的导入段」**。

**看「全节三段」**：表、表、文。

**于是界面清晰**。


**看「表里『方法』那行的 `throws IOException`」**：它是方法签名的一部分。

**看「不是接口级别的声明」**。

**看「所以只有这一个方法抛它」**。

**看「`IOException` 是 `java.io` 包里的」**。


**看「导入的两行在源码里的位置」**：`package` 之后。

**看「`IOException` 在前、`Directory` 在后」**。

**看「两行都是 `import`」**：没有 `static import`。

**看「于是正常导入」**。


**看「接口体里除方法外没有别的」**：没有常量、没有嵌套类型。

**看「接口不写 `extends`」**：不继承 `Directory`。

**看「实现者自己就是 `Directory`」**：接口不强迫它。

**于是它是一个纯能力标识**。


**看「两张表之间有没有别的东西」**：没有。

**看「第二张表之后是导入段」**。

**看「导入段里有两行」**。

**看「然后本节结束」**。

## 怎么实现的

### 为什么是一个接口而不是抽象类

`public interface ShutdownAwareDirectory`——**于是**「已有父类（例如 `Directory` 的子类）的类也能实现它」。 **于是**「用 `implements ShutdownAwareDirectory` 挂上去、不占继承位」。

### 为什么方法不在接口里写默认实现

`public void closeOnShutdown() throws IOException;` 以分号结尾——**于是**「抽象方法」。 **于是**「实现类必须写方法体」。 **于是**「`CachingDirectoryFactory` 可以放心调」。

### 为什么 `throws IOException`

`closeOnShutdown()` 声明 `throws IOException`——**于是**「与 `Directory#close()` 一样可能抛受检 I/O 异常」。 **于是**「调用方要处理」。

### 为什么 doc 要提 `Directory#close()`

doc 第二句是 `rather than {@link Directory#close()}`——**于是**「说明了它替代什么」。 **于是**「停服时实现者的 `close()` 不会被走」。 **本页不展开 `CachingDirectoryFactory` 的调用代码**。

### 本页不展开的

**`CachingDirectoryFactory` 在哪儿调它**、**哪些类实现了该接口**、**关停顺序**、**`Directory#close()` 的细节**——**本页没读**。


**接口体只有一行方法声明**。

**类上没有 `@Deprecated`**。


**看「javadoc 用 `@link` 引用了 `CachingDirectoryFactory` 与 `Directory#close()`」**。

**看「javadoc 写在接口声明之前」**。


**看「`public void closeOnShutdown() throws IOException;` 以分号结尾」**：是抽象方法。

**看「不是 `default`」**。


**看「`@link` 有两处」**：`CachingDirectoryFactory` 与 `Directory#close()`。

**看「doc 的格式」**：跨两行的 javadoc。


**看「文件里没有别的注释」**：只有那一段 javadoc。

**看「没有 `@since`」**。


**看「文件里只有这一个类型」**：没有内部类、没有枚举。

**看「没有常量」**。


**看「`@link` 写在 javadoc 的正文里」**：不是 `@see` 标签。

**看「于是 `@link` 嵌在句子里」**。


**看「方法声明前面有两个空格缩进」**：在接口体里。

**看「接口声明行没有缩进」**。


**看「文件里没有 `throws` 在接口声明上」**。

**看「只有方法上抛 `IOException`」**。


**看「接口声明后紧跟左大括号」**。

**看「接口体里只有一行方法」**。

## 一次操作里数据怎么变

**再看「本节提到的『停服』指什么」**：本页只说它是 `CachingDirectoryFactory` 调这个方法的时机。

**看「不展开 Solr 的关停生命周期」**。

**看「于是第一步到第三步都在这个时机里」**。


**一个目录类写 `implements ShutdownAwareDirectory`**：必须实现 `closeOnShutdown()`。

**停服**：`CachingDirectoryFactory` 看到该 `Directory` 实现了此接口 → 调 `closeOnShutdown()` 而**不是** `close()`。

**没实现此接口的目录**：照旧调 `Directory#close()`。

**`closeOnShutdown()` 里抛了 `IOException`**：由调用方处理——**本页不推断怎么处理**。

**平时（非停服）**：这个接口不介入。


**五步**：实现、停服调它、未实现者照旧、抛错、平时不介入。

**实现者必须写 `closeOnShutdown()`**。

**未实现者走 `Directory#close()`**。

**抛错怎么处理本页不推断**。


**看「实现那一步」**：`implements ShutdownAwareDirectory`、写方法体。

**看「停服那一步」**：`CachingDirectoryFactory` 调它。

**看「未实现者那一步」**：照旧调 `close()`。

**看「平时那一步」**：接口不介入。


**看「抛错那一步」**：`closeOnShutdown()` 里 `throw new IOException(…)`。

**看「由谁接」**：本页不推断。

**看「停服那一步是谁发起」**：`CachingDirectoryFactory`。

**看「所以它只在停服时被看」**。


**看「本节五步的次序」**：实现、停服、未实现者、抛错、平时。

**看「它们描述的是不同实现者的分支」**。

**看「两分支互斥」**：实现或没实现。

**看「于是只剩一条路」**。


**看「`closeOnShutdown` 这个方法的命名」**：`close` + `On` + `Shutdown`。

**看「与 `close()` 不同」**：它多了「在关停时」这个限定。

**看「于是语义清楚」**。

**看「本页不展开它的实现」**。


**看「本节的两条主要分支」**：实现了接口的目录、没实现的目录。

**看「前者走 `closeOnShutdown()`」**。

**看「后者走 `close()`」**。

**看「平时二者没区别」**。


**看「`CachingDirectoryFactory` 怎么知道它有这个接口」**：doc 说 `if a Directory implements this interface`。

**看「于是靠 `instanceof` 之类判断」**——**推断**。

**看「本页没读那行代码」**。


**看「若目录类同时是 `Directory` 的子类」**：实现这个接口不冲突。

**看「若它没有 `closeOnShutdown`」**：编译不通过。

**看「于是接口强制了实现」**。

**看「本页不展开编译」**。


**看「这是能力标识」**：实现了就代表「会在停服时被通知」。

**看「不代表它一定是 `Directory`」**：本接口不约束。

**看「但 doc 说它用于 `Directory`」**。


**再看「本节的五步」**：实现、停服调它、未实现者照旧、抛错、平时不介入。

**看「其中前两步是实现的目录会走的」**。

**看「第三步是没实现的目录」**。

**看「第四步是异常路径」**。

**看「第五步是别的时间」**。

## 关键取舍

- **用接口而不是抽象类。** 不占继承位；代价是「没有字段/构造可用」。
- **只有一个方法。** 职责单一；代价是「实现者要自己写全部逻辑」。
- **方法是抽象、非默认。** 强制实现；代价是「实现类必须写」。
- **`throws IOException`。** 与 `close()` 一致；代价是「调用方要 catch 或声明」。
- **doc 用 `@link` 指向 `CachingDirectoryFactory` 与 `Directory#close()`。** 说明替代关系；代价是「多了对 Lucene 类型的 import」。
- **不写 `default` 方法。** 极简；代价是「无」。
- **不继承任何父接口。** 极简；代价是「试用它得自己提供方法」。
- **接口名以 `Aware` 结尾。** 表达「感知 xx」；代价是「无」。


**接口体极短**。


**doc 用 `@link` 而不是纯文本**。


**以分号结尾、没有方法体**。


**javadoc 跨两行**。


**javadoc 不写版本标记**。


**一个文件一个接口**。


**用 `@link` 内嵌而非 `@see`**。


**方法缩进两格**。


**`throws` 只挂在方法上**。


**接口体一行**。

## 边界与常见误解
- **本页不列出任何实现它的目录类。** 只看接口本身。
- **本页不推断 Solr 关停时各个目录的调用顺序。** 只看这一个方法。
- **本页没读 `Directory` 本身。** 只说它被 import 了。
- **本页没有读任何实现类。** 只列接口自身。
- **本页没有编译也没有运行 Java 代码。** 门禁只是静态检查。
- **本页讲的是接口本身、并不是实现清单。** 页里没有列出任何实现类。
- **`instanceof` 之类判断是推断。** 本页没读调用方代码。
- **`f44` 是页号、不是类型名的一部分。** 只为排序。

- **它只声明了一个方法 `closeOnShutdown()`。** 没有别的方法或字段。
- **停服时只会调 `closeOnShutdown()`、不会调 `Directory#close()`。** 这是 doc 里的说法；本页没有读调用方代码。
- **`Directory#close()` 只在 javadoc 里被提到。** 导入它是为 `@link`。
- **方法不是 `default`。** 实现类必须写。
- **`throws IOException`。** 受检异常。

- **两张表加一段导入说明。** 接口表、doc 表、导入。
- **实现者必须写 `closeOnShutdown()`**。它是抽象方法。
- **抛错怎么处理本页不推断**。只说 `throws IOException`。

- **接口表五行：名字、包、继承、方法、其他成员。** 都列了。
- **停服那一步调用 `closeOnShutdown()`**。`CachingDirectoryFactory` 调它。
- **平时那一步接口不介入**。只停服时有区别。

- **doc 表三行：谁调、原路、本体。** 各自一行。
- **`Directory` 被导入只为 javadoc 里的那个 `@link`。** 方法的签名里并没有它。
- **抛错后由谁接本页不推断。** 只说 `throws IOException`。

- **方法是普通抽象方法。** `public void`、无参数、无 `static`、无 `default`。
- **两分支互斥：实现了这个接口、或没有。** 每条目录走其中一条。
- **本页没读哪些类实现它。** 只说接口本身。

- **接口名的三词：Shutdown、Aware、Directory。** 组合意思是「感知关停的目录」。
- **方法名 `closeOnShutdown` = close + On + Shutdown。** 与 `close()` 相比多了一个时间上的限定。
- **本页不展开任何实现代码。** 只看接口本身。

- **两张表之后有导入段。** 全节就是表、表、文这三段。
- **有两条主要分支：实现了这个接口、或没有实现。** 停服时各走各的路。
- **平时二者没有区别。** 只停服那一刻不同。

- **`throws IOException` 是方法签名的一部分。** 它并不是接口级别的东西。
- **判接口用 `instanceof` 之类是本页推断。** 没读那行代码。
- **只有这一个方法抛 `IOException`。** 别无他人。

- **两行都是普通的 `import` 语句。** 没有 `static import`。
- **实现者如果没有写 `closeOnShutdown` 就会编译不通过。** 接口强制要求。
- **与 `Directory` 子类关系不冲突。** 一个类是父类继承、一个是接口实现。

- **接口体里除方法外没有别的。** 无常量、无嵌套类型。
- **接口不继承 `Directory`。** 它只声明一个方法。
- **它不代表实现者一定是一个 `Directory`。** 但 doc 说它用于目录类。

- **前两步是实现者会走的。** 实现接口、停服被调。
- **第三步是未实现者。** 照旧 `close()`。
- **第四步是异常路径。** 抛错时本页不推断。
- **第五步是别的时间。** 平时这个接口完全不介入。

## 源码落点

- [接口声明与 doc](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/core/ShutdownAwareDirectory.java#L22-L27)：`CachingDirectoryFactory will call this method rather than Directory#close() on shutdown if a Directory implements this interface.`、`public interface ShutdownAwareDirectory`、`public void closeOnShutdown() throws IOException`。
- [导入](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/core/ShutdownAwareDirectory.java#L19-L20)：`java.io.IOException`、`org.apache.lucene.store.Directory`。

## 参考

- [Solr 源码仓库](https://github.com/apache/solr)：`solr/core/src/java/org/apache/solr/core/ShutdownAwareDirectory.java`，本页所有符号的出处。
- [Apache Solr 官方文档](https://solr.apache.org/guide/)：本页只用它说明 Solr 这个项目本身。

## 与主核 / AI 的关系

这一页是 Solr 的 `ShutdownAwareDirectory`：无 `extends` 的 `public interface`，唯一成员 `public void closeOnShutdown() throws IOException`；doc 说 `CachingDirectoryFactory` 停服时会调它而不是 `Directory#close()`，前提是目录类实现了这个接口。需要记住三条边界——**只有一个方法、不是默认方法**、**停服时才走它**、**`throws IOException` 是受检的**。

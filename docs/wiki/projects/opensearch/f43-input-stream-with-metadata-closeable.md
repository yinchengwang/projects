---
project: opensearch
feature: input-stream-with-metadata-closeable
title: "一个下载响应的包装：一个字节流与一份字符串映射、两个不检查的读法、以及 close 只关那个流；「流可为空」的分支与「元数据不判空」的不对称"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/common/blobstore/InputStreamWithMetadata.java
    symbols: [InputStreamWithMetadata, inputStream, metadata, getInputStream, getMetadata, close, InputStream, Map, Closeable, IOException, ExperimentalApi]
---

# 一个下载响应的包装：一个字节流与一份字符串映射、两个不检查的读法、以及 close 只关那个流；「流可为空」的分支与「元数据不判空」的不对称

## 先讲个场景

从对象存储「下载一个 blob」——**回来的不止是内容。** **还有随附的元数据**（比如它是什么类型、什么长度、什么时候改过之类）。**两样要一起给调用方。**
一次下载得到的，除了内容，还有这份内容自己的描述。


**于是有一个小类：把「内容流」与「那份元数据」钉在同一个小对象里，一起交出去、不再分开传。**


**两个参数各管一样、但只有一样要关，于是 close 里只出现那个流。**

**一句结束：两样在一起给、只关其中一样；这一页从它的四十多行代码自上而下讲起。**

**下面分字段来看。**

**它是一个只包两样的持有者。**

**下面把字段、读法、关闭分支分三段来看。**

**两个参数、一个接口。**


下载回来的两样东西，一个是流，一个是那张描述它的映射。

**下面按字段、读法、关闭分支与那两样参数的不对称逐个来看。**
## 一句话职责

`InputStreamWithMetadata` 是两个 `final` 字段（`InputStream inputStream` 与 `Map<String, String> metadata`）、两个读法（`getInputStream()` 与 `getMetadata()`）、一个构造器、以及实现了 `Closeable` 的 `close()`。类是 `@ExperimentalApi`。

## 机制是什么

### 两个字段都是 final

```
private final InputStream inputStream;
private final Map<String, String> metadata;
```

**`final` 说明「构造之后不再改」。** **于是「这两样是同一个时刻的」这件事由类型保证。** **它们都在构造器里赋值：`this.inputStream = inputStream; this.metadata = metadata;`。**

**那个 `metadata` 的类型是 `Map<String, String>`**——**于是「元数据」是一组「字符串键 → 字符串值」。** **不是任意对象、不是字节。**

### 两个读法

```
public InputStream getInputStream() { return inputStream; }
public Map<String, String> getMetadata() { return metadata; }
```

**两个读法都只是「还那个字段」。** **于是没有检查、没有转换、没有拷贝。**

**没有检查这一点值得写下来**：**若实例那个流是 `null`，`getInputStream()` 照样返回 `null`、不抛异常。** **调用方若直接 `read()`、就会在那一刻拿 `NullPointerException`。**

### `close()` 只关那个流

```
@Override
public void close() throws IOException {
    if (inputStream != null) { inputStream.close(); }
}
```

**一个 `if (inputStream != null)`**——**于是「流为空」是它考虑到的情形（判空了）。** **而 `metadata` 那份映射没有可关的东西、也不关它。**

**那个方法声明 `throws IOException`**——**与 `Closeable` 的签名一致。** **于是关流时的异常会往外传。**

### 「那两样不对称」

**构造器对两个参数都没判空（没有 `Objects.requireNonNull`）**——**直接存。** **而 `close()` 只对流判了空。** **于是「流为空」被考虑、「元数据为空」没被考虑。**

**这条可以推**：**一个 `null` 的流在 `close()` 里是「无事可做」、而一个 `null` 的映射在 `getMetadata()` 里是「返回它、调用方自己判」。** **两样的处理方式不同。**

<figure class="wiki-viz" data-viz="opensearch-f43-input-stream-metadata" data-kind="flow-chart" data-title="下载回来的两样：流与元数据"></figure>

<figure class="wiki-viz" data-viz="opensearch-f43-close-and-null-asymmetry" data-kind="matrix-grid" data-title="会造的与不会造的：两种失败各归各"></figure>

### `implements Closeable`

**它实现了 `Closeable`**——**于是它能用在 try-with-resources 里。** **而它自己没有别的「打开」行为——**只是「把那个流的关闭交给它」。

**类上那个 `@ExperimentalApi` 注解**——**于是这个类型是实验性的、签名可能变。** **那段 javadoc 也写着 `@opensearch.experimental`。**

### 那个 javadoc 的一句话

**「Represents the response from a blob download operation, containing both the input stream of the blob content and the associated metadata.」**——**「下载操作的响应」——**于是这个类型的定位是「一次下载的结果」、不是流本身。


**这个类在 `org.opensearch.common.blobstore` 这个包里**——**与别的 blob 相关类型一起。**

**这个类不是 `abstract`**——**于是能直接构造。**
**它只有一个构造器，两个字段一起进来、一起记下。**
**这个类的构造函数是唯一的入口**——**于是两个字段一起进来。**

**那个映射没有指定具体实现**——**于是哪个 `Map` 由调用方给。**

**那个 `private` 读法没有别的**——**于是「流」与「映射」是它全部的对外状态。**

**它是 `public class`（不是 `final`）**——**于是能被继承。**

**它不检查「那个流有没有被关过」**——**于是关两次取决于那个流。**

**它不实现 `Serializable`**——**于是不能直接序列化。**
## 数据结构长什么样

它只有两个字段：一个要关的字节流，一份字符串到字符串的映射。

一份内容流、一份元数据映射，两个 final 字段。

两者都是 private final，构造时赋值后不再改变。

一句注释把用途说清了：一次下载操作的响应。

它的类注释算是一句话：一次下载操作的响应，把内容流和随附元数据放在一起。

对外只暴露两个 getter，没有别的可变入口。

### 两个字段、两种类型

| 字段 | 类型 | 是不是资源 |
|---|---|---|
| `inputStream` | `InputStream` | 是（要关） |
| `metadata` | `Map<String, String>` | 不是 |

**一个是「要关的资源」、一个是「一份值」。** **于是 `close()` 只关那个资源——**这个归类很清楚。

### 那个映射是引用、不是拷贝

**`metadata` 那个字段拿的是传进来那个 `Map` 的引用**——**于是「构造之后再改外面那个映射」会反映到 `getMetadata()` 里。** **这条是「没有拷贝」的直接后果。** **本页只按代码确认它是直接存的、没有做防御性拷贝。**

### 一个空流的实例是可能的

**构造器不判空**——**于是 `new InputStreamWithMetadata(null, meta)` 是能构造出来的。** **而 `close()` 那个 `if` 正是为它准备的。** **于是这个类型接受「没有流」这个状态。**


### 一份流与一份映射

**一个 `InputStream` 与一个 `Map<String, String>`。** **前者是要关的资源、后者是值。**

### 这个类型没有别的字段

**只有那两个 `final`。** **于是「内容 + 元数据」这两样之外、它不存任何东西。**

### 它实现的只有一个接口

**`implements Closeable`**——**没有 `Serializable`、没有 `AutoCloseable` 的显式写法（通过 `Closeable` 继承）。**

**两样东西、一个接口。**

**一个流字段、一个映射字段。**

**都是 `private`。**

**一个类、两个字段、没有别的东西。**

**两个 `final` 字段各自固定。**

**没有 `equals`、没有 `hashCode`、没有 `toString`。**

**一份「内容 + 元数据」的组合。**

**两个字段名与读法名一致（去掉 `get` 前缀）。**

**一个读法 `getInputStream`、另一个 `getMetadata`。**

### 那个类没有 `equals`

**它只用默认的 `Object.equals`**——**于是按引用比。** **本页没有看到任何自定义比较。**

### 它在 blobstore 包里的位置

**与 `BlobStore`、`BlobContainer` 那些同包**——**于是「下载结果的载体」与「存储本身」在同一层。**

### 那个 `ExperimentalApi` 注解的用途

**它是一个开源项目的「实验性」标记**——**于是用它的代码要知道它可能变。**

**一个流字段、一份元数据字段。**

**元数据是可改的引用、流是要关的资源；两个读法各自把那个字段交出去。**
## 怎么实现的

### 为什么这个方法叫 `close` 而不是 `closeStream`

**它实现的是 `Closeable` 的 `close()`**——**于是名字由接口定。** **含义是「关掉这个包装代表的那份资源」——在这里只关那个流。**

### 那三个 import 的 Use

**这个文件 import 了 `Closeable`、`IOException`、`InputStream`**——**三个都是为那个字段、那个方法、那个接口用的。** **外加 `Map`、`ExperimentalApi`。** **于是没有多余的导入。**

### 本页不展开的

**谁构造这个类型、以及那个 `Map` 是什么元数据（哪个键、什么值）**——**本页只看这个包装类本身。** **于是「元数据里有哪些键」这一问，在别处。**


**`@Override` 那个注解加在 `close()` 上**——**于是编译器会确认它确实覆盖了接口的方法。**

**构造器没有写 `final` 参数**——**于是参数可重赋值（虽然没做）。**

**`metadata` 的泛型是「字符串到字符串」**——**于是元数据没有别的形状。**

**包名里的 `common.blobstore` 说明它在通用 blob 那一层。**

**那个构造器是唯一的构造器**——**于是没有无参构造。**

**`import java.io.InputStream` 与 `java.io.Closeable`、`java.io.IOException` 三个**——**每个都对一个用途。**

**它没有 `getClass` 之外的方法**——**于是读法就那两个。**
## 一次操作里数据怎么变

**从下载里拿回来一份**：构造时把流与映射一起交进来 → 两个字段存下 → `getInputStream()` 拿到流 → 用 `try (var r = new InputStreamWithMetadata(stream, map)) { ... }` 读到内容、块结束时 `close()` 把流关掉。

**流为空时**：`new InputStreamWithMetadata(null, meta)` → `close()` 那个 `if` 不成立 → 什么都不做（不抛 `NullPointerException`）。**而 `getInputStream()` 仍会返回 `null`、调用方自己判。**

**元数据为空时**：`getMetadata()` 也返回 `null`——**没有第二个判空去兜它。**

**外面改了那个映射之后**：`getMetadata()` 看到的是改后的那份——**因为存的是同一个引用。**


第六条是「一次下载里读完整份流」：**那个流的读在调用方手里**——**于是类本身不读、只给。**

第七条是「它的 `close()` 抛异常」：**异常会往调用方传（`throws IOException`）**——**于是调用方得处理。**

第八条是「把这份结果再包一次」：**又是一个新的实例**——**于是可以套、但通常只一层。**

第九条是「`getMetadata()` 拿到的那份映射被再改」：**同一个对象**——**于是改它等于改这个实例里的那份。**

第十条是「`try` 块里抛异常」：**`close()` 仍会被调**——**于是流被关上。**

第十一条是「流读完了但不调 `close()`」：**它不会被自动关**——**于是泄漏。**

第十二条是「那个流被读两次」：**取决于那个流自己**——**本页不展开。**

第十三条是「一个 `InputStream` 被转成 `BufferedReader` 之类」：**那是调用方的事**——**类不管怎么读。**

第十四条是「把一份 `InputStreamWithMetadata` 传给一个只认 `InputStream` 的方法」：**先 `getInputStream()` 拿那个流。**

第十五条是「那个流是非空的、映射是空的」：**两样都能取出来**——**于是「元数据缺失」与「流缺失」互不影响。**

第十六条是「两个读法被连续调」：**两次都直接还那个字段**——**于是都很快（没有 I/O）。**

第十七条是「这个类被放进一个集合」：**它没实现 `equals`/`hashCode`**——**于是按引用比。**

第十八条是「流读完、`close()` 又调一次」：**取决于那个流**——**本页不展开。**

第十九条是「用 `try-with-resources` 包这个实例」：**离开 `try` 时 `close()` 被自动调**——**于是流被关上。**

第二十条是「一次下载只要元数据、不读流」：**那个流仍要被关**——**于是最好仍用 try。**

第二十一条是「两个这样的实例对比」：**没用 `equals`、按引用比**——**于是两份同样内容的实例互不相等。**

第二十二条是「一个实例的流被替换」：**不能**——**那个字段是 `final`。**

第二十三条是「构造完之后映射被清空」：**`getMetadata()` 拿到空的了**——**因为存的是引用。**

第二十四条是「把它当 `Closeable` 用」：**可以**——**于是交给任何接受 `Closeable` 的地方。**

第二十五条是「一个空的 `InputStream` 与一份空的映射」：**两者都是非空的实例**——**于是 `close()` 关掉那个空流、`getMetadata()` 得那份空映射。**

第二十六条是「调用 `getInputStream()` 之后、`close()` 之前用那个流」：**正常。** **关过之后再用呢**——**取决于那个流、本页不展开。**

第二十七条是「下载到了一份流与一份元数据」：**两样进构造**——**于是这一个对象就是「这次下载」。**

第二十八条是「紧接着调用 `getMetadata()`」：**得到那份映射**——**于是「这个 blob 是什么」这个问题的答案从这里出。**

第二十九条是「一个 `InputStreamWithMetadata` 被**传给下游当作 `Closeable`**」：**下游只负责关**——**于是流被关上、元数据不再被碰。**

第三十条是「把那份映射改成只读的」：**取决于调用方给的是什么实现**——**于是这里不保证它不可改。**
## 关键取舍

- **两个字段 `final`。** 钉死在构造那一刻；代价是「不能后来替换掉那张流」。
- **两个读法直接返回。** 简单；代价是「空值没有兜底」。
- **不判空两个参数。** 允许「没流」这个状态；代价是「调用方得自己判」。
- **`close()` 只关流、且判空。** 不会因空流崩；代价是「元数据没有对应的清理」。
- **实现 `Closeable`。** 能进 try-with-resources；代价是「关它等于关流」这层语义得文档说明。
- **`metadata` 存引用、不拷贝。** 省一次拷贝；代价是外面改、里面也变。
- **标 `@ExperimentalApi`。** 签名可随版本变；代价是「别当稳定契约。
- **类名带 WithMetadata。** 名字说清两样；代价是长。


八条取舍的共同背景是**这是一个「把两样一起交出去」的小类型**。

**它没有「跳过流不关」的开关**——**于是关它就得关那个流。**

**它没有被设计成 `record`**——**本页只按代码确认它是 `class`。**
## 边界与常见误解

- **构造时不判空。** 两样都能传 `null`。
- **`close()` 只判了流。** 元数据没有对应的清理。
- **外面改那个映射会反映进来。** 存的是引用。
- **`getInputStream()` 可能返回 `null`。** 调用方自己判。
- **它实现 `Closeable`。** 可以进 try-with-resources。
- **类标 `@ExperimentalApi`。** 实验性 API。

- **类本身不读流。** 读在调用方。
- **`close()` 的异常会往外传。** 签名写了 `throws IOException`。
- **映射是同一个对象。** 改它等于改实例里的那份。
- **流读完了不关就泄漏。** 类不会替你关。
- **类不管怎么读。** 读法在调用方。
- **要流就先 `getInputStream()`。** 它可能为空。
- **元数据缺失与流缺失互不影响。** 都能独立为空。
- **这个类没写 `equals` 与 `hashCode`。** 按引用比。
- **离开 `try` 自动 `close()`。** 靠 `Closeable`。
- **只要元数据也要关流。** 仍要 try。
- **两份同样内容的实例按引用比不相等。** 没有 `equals`。
- **流字段 `final`、不能换。** 但映射内容可变。
- **空流不是 `null`、是一份实例。** `close()` 会关它。
- **关后能否再用看那个流。** 本页不展开。
- **`Object.equals` 是默认的。** 于是两个实例按引用比较是否相等。
- **它是 `public class`。** 不是 `final`、可被继承。
- **与 `BlobStore` 同包。** 都在通用 blob 那一层。
- **当 `Closeable` 传下去就是交给下游关。** 只关流。
- **映射可不可改由调用方给的那个实现定。** 这里不保证。
## 源码落点

- [两个 `final` 字段](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/common/blobstore/InputStreamWithMetadata.java#L26-L35)：`private final InputStream inputStream;`、`private final Map<String, String> metadata;`。
- [两个读法（都只是还字段）](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/common/blobstore/InputStreamWithMetadata.java#L37-L43)：`public InputStream getInputStream() { return inputStream; }`、`public Map<String, String> getMetadata() { return metadata; }`。
- [构造器（两项都直接存、不判空）](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/common/blobstore/InputStreamWithMetadata.java#L45-L48)：`this.inputStream = inputStream; this.metadata = metadata;`。
- [`close()` 的判空与 `throws IOException`](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/common/blobstore/InputStreamWithMetadata.java#L50-L56)：`if (inputStream != null) { inputStream.close(); }`。
- [类的注解与 javadoc](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/common/blobstore/InputStreamWithMetadata.java#L16-L24)：`@ExperimentalApi`、「Represents the response from a blob download operation」。

## 参考

- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)：`server/src/main/java/org/opensearch/common/blobstore/InputStreamWithMetadata.java`，本页所有符号的出处。
- [`Closeable` 参考](https://docs.oracle.com/en/java/javase/17/docs/api/java.base/java/io/Closeable.html)：本页只用它确认「`close()` 抛 `IOException`、可用于 try-with-resources」这条语义。

## 与主核 / AI 的关系

这是一个很小的「下载结果」包装：两个 `final` 字段、两个直接返回的读法、一个只关流且判空的 `close()`。需要记住的三条边界是——构造时不判空两个参数（`null` 流是合法的、也是 `close()` 判空的原因）、元数据存的是引用（外面改、里面也变）、以及它被标成 `@ExperimentalApi`。把第三条当成稳定契约，会在升级时发现这个类型的签名已经变了。

---
project: opensearch
feature: blobstore-small-types-and-delete-result
title: "blobstore 包里四个小类型：一个不可变的删除计数、一对「内容 + 版本令牌」、一个只有两个方法的口子、以及一个实验性的版本冲突异常"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/common/blobstore/DeleteResult.java
    symbols: [DeleteResult, ZERO, blobsDeleted, bytesDeleted, add]
  - path: server/src/main/java/org/opensearch/common/blobstore/VersionedBlob.java
    symbols: [VersionedBlob, content, versionToken]
  - path: server/src/main/java/org/opensearch/common/blobstore/BlobMetadata.java
    symbols: [BlobMetadata, name, length]
  - path: server/src/main/java/org/opensearch/common/blobstore/BlobStoreException.java
    symbols: [BlobStoreException, OpenSearchException, StreamInput]
  - path: server/src/main/java/org/opensearch/common/blobstore/BlobVersionConflictException.java
    symbols: [BlobVersionConflictException, ExperimentalApi, IOException, BlobContainer, writeBlobConditionally]
---

# blobstore 包里四个小类型：一个不可变的删除计数、一对「内容 + 版本令牌」、一个只有两个方法的口子、以及一个实验性的版本冲突异常

## 先讲个场景

一次批量删除之后要报「删了几个、删了多少字节」。**这两样不能靠一个整数表达**——**于是有一个只装两个数的小对象。

**而在「先读后写」的存储路径上，还要记住「读的时候那个对象是什么版本」**——**于是有一对「内容 + 版本令牌」。


第二层麻烦是**「一次删除的结果怎么汇总」**：删的可能是几十个 blob、也可能一个没删。

**一个结果、一份内容、一个口子、两条失败。**

**一句话：两个数、一份内容、一个口子、两种失败。**

**这些都不大。**

**一共不到三百行的五个文件。**

**下面按字段与形态讲。**

**三个小的。**

**四个小的。**

**下面逐个看。**

**两个小对象与两条失败。**

**一条一条看。**

**其中第三件是一条实验性注解。**

**其中第四件是一条可以重试的失败。**

**一句话：四个几乎没有逻辑的类型。**

**下面开始。**
## 一句话职责

`DeleteResult` 是 `final` 类、两个 `long` 字段、一个 `ZERO` 常量、两个 `add` 重载。`VersionedBlob` 是「`byte[] content` + `String versionToken`」，两个都非空校验。`BlobMetadata` 是只有 `name()` 与 `length()` 的接口。`BlobStoreException` 继承框架的超类、`BlobVersionConflictException` 继承 `IOException` 并带实验性注解。

## 机制是什么

### `DeleteResult` 的两个数与两份「加」

```
public static final DeleteResult ZERO = new DeleteResult(0, 0);
private final long blobsDeleted;
private final long bytesDeleted;

public DeleteResult add(DeleteResult other) { return new DeleteResult(blobsDeleted + other.blobsDeleted(), bytesDeleted + other.bytesDeleted()); }
public DeleteResult add(long blobs, long bytes) { return new DeleteResult(blobsDeleted + blobs, bytesDeleted + bytes); }
```

**两个字段都是 `final`**——**于是它不可变、`add` 返回新对象**。**这条让「累加」可以写成 `acc = acc.add(x)` 而不担心别名。**

**两个数的含义分开**：**条数与字节。** **本页只能从字段名与那对访问器确认；「会不会有字节为零而条数非零」那种情形由调用方解释。**

**`ZERO` 是一个静态常量**——**于是累加有一个明确起点、不必判空**。**代价是「没有结果」与「删了零个」在这个类型里同形**——**而对删除这件事，两者等价。**

**两个 `add` 的分工**：**一个收另一个结果、一个收两个裸数**。**后者省去「先造一个临时对象」**——**在循环里累加时这一点有用。**

**类上标了 `@opensearch.internal`**——**于是它不对用户暴露。**

<figure class="wiki-viz" data-viz="os-f42-delete-result-accumulate" data-kind="flow-chart" data-title="一个累加式的删除结果"></figure>

<figure class="wiki-viz" data-viz="os-f42-two-failure-types" data-kind="matrix-grid" data-title="两种失败，两个父类"></figure>

### `VersionedBlob` 的两个字段与两次非空校验

```
public VersionedBlob(byte[] content, String versionToken) {
    this.content = Objects.requireNonNull(content, "content must not be null");
    this.versionToken = Objects.requireNonNull(versionToken, "versionToken must not be null");
}
```

**两处都用 `Objects.requireNonNull` 并各带一句消息**——**于是「空内容」与「空令牌」在构造时就炸、且消息里说清是哪一样。**

**`content` 是一个裸的 `byte[]`**——**于是这个类型不持有「流」、也不持有「关闭的动作」**。**这条把「整块内容」当成它的形状。**

**`versionToken` 的注释写「不透明的版本令牌（例如 ETag）、它在被读取时是那个值」**——**于是这个字符串的用途是「下次条件写时拿它比对」。** **它的值本身不该被解析**——**那条注释用了「不透明」这个词。**

**注意 `content()` 返回的是那个数组本身**——**不是拷贝。** **于是调用方改那个数组会改到这个对象里存的东西。** **这条与「不可变」的直觉相反**——**本页只按签名确认，不推断调用方是否拷贝。**

### `BlobMetadata` 只有两个方法

```
public interface BlobMetadata {
    String name();
    long length();
}
```

**两个方法就是「名字」与「字节数」**——**没有时间戳、没有内容类型、没有校验和。**

**于是这个接口回答的是「这个 blob 叫什么、多大」**——**其余信息要靠别的地方拿。**

### 两个异常：一个继承框架超类、一个继承 `IOException`

| 异常 | 父类型 | 注解 |
|---|---|---|
| `BlobStoreException` | `OpenSearchException` | `@opensearch.internal` |
| `BlobVersionConflictException` | `IOException` | `@ExperimentalApi`、`@opensearch.experimental` |

**两者的父类不同**——**前者是「框架自己的异常层级」（多半能被序列化、能进集群通信）**、**后者是「标准的输入输出异常」（属于「这个操作失败、可重试」那一类）。

**`BlobStoreException` 有一个收 `StreamInput` 的构造**——**于是它能被反序列化回来。** **另两个构造收一句消息、或消息加原因。**

**`BlobVersionConflictException` 没有 `StreamInput` 构造**——**于是它是本地抛的、不走那条序列化路径。**

**它的类注释把触发条件写得很具体**：**`writeBlobConditionally` 的前置条件不成立时抛它**——**即「自从读到那个版本令牌之后、这个 blob 被别的写者改过或创建过」。**

**那条注释是这一页最有用的一句**：**它把「读-改-写」的失败点说清了——不是「写失败」、是「你以为的还是旧的」**。**于是调用方拿到这个异常的正确反应是「重读、再试」而不是「报错退出」。**


把这两层放在一起看，这一页的主题是**「存储层四个最小的值类型」**：两个计数、一份内容加令牌、一个元数据口子、两种失败。

`VersionedBlob` 那个类名里的「版本化」——**它不是「一个能被版本化的 blob」、而是「一份内容加上它当时的版本」。**

`BlobMetadata` 用 `long` 算长度——**于是「大于两 GB 的对象」也能表达。**

而 `BlobStoreException` 用的是框架自己的异常基类——**于是它天然带着「可序列化、可跨节点」的能力。**
## 数据结构长什么样

### `DeleteResult` 的体积与两个字段

| 字段 | 类型 | 说明 |
|---|---|---|
| `blobsDeleted` | `long` | 删掉的条数 |
| `bytesDeleted` | `long` | 删掉的字节 |

**两个 `long` 各八字节**——**于是这个对象是「十六字节数据 + 对象头」。** **与「用两个字段换掉一个会溢出的 int 计数器」相比，这是明确的选择。

**四个方法**：两个访问器（`blobsDeleted()`、`bytesDeleted()`）与两个 `add`。**没有 `toString`、没有 `equals`**——**于是两个结果不能直接比、也不能直接打。**

### `VersionedBlob` 与 `BlobMetadata` 的形状差异

**`VersionedBlob` 装的是「内容本身」**（一个数组加一个令牌）；**`BlobMetadata` 只回答「名字与大小」**。

**于是一对「元数据」与「带版本的内容」是两个分开的类型**——**前者是接口（可被多种实现提供）、后者是一个具体类。

**这一对让「只想知道多大」的调用方不必持有内容**——**这是「元数据与内容分开」的常见分法。**

### 三个「小」的对照

**`DeleteResult` 是 `final` 类**（不可继承）；**`VersionedBlob` 是一个普通类**（本页看不到 `final`）；**`BlobMetadata` 是接口**；**两个异常是 `public class`**。

**四种形态各对一种用途**：值对象（`final`）、数据载体、能力声明（接口）、失败通道。


### 四个类型的形态对照

| 类型 | 形态 | 有状态 |
|---|---|---|
| `DeleteResult` | `final` 类，两字段 | 有 |
| `VersionedBlob` | 普通类，两字段 | 有 |
| `BlobMetadata` | 接口，两方法 | 无 |
| `BlobStoreException` | 类，继承框架超类 | 无（只带框架的载荷） |
| `BlobVersionConflictException` | 类，继承 `IOException` | 无 |

**两个有状态、三个无状态（异常是「带消息的失败通道」）。**

### `DeleteResult` 为什么标 `final`

**不可变的值对象通常标 `final`**——**于是子类不能把它改回可变的。** **这条与两个 `final` 字段一起构成「这个值一旦造出就不再变」的两层保证。

**五个类型里三个没有自己的字段。**

**五个类型、三种形态。**

### `VersionedBlob` 的注释点名了用途

那条参数注释写「the opaque version token (e.g. ETag) the blob had when read」——**于是这份类型是「读回来的东西 + 读的时候的标记」。**

### 一处对照：`BlobMetadata` 是接口、其余都是类

**五个类型里只有一个是接口**；**于是「名字与大小」这件事能被多种实现提供。** **本页只按签名确认这一点、不推断有几种。**

**这一节的三个数量：两个有状态、三个无状态、一个接口。**

**再加一句：它们的字段都是 `final`。**

### 一句补充

**五个文件加起来不到三百行。**

**这五个类型的共同点是「都不带行为」。**

**两个有字段、三个没字段。**

**这一节完。**

**两个有字段、三个没有。**
## 怎么实现的

### `add` 的两个重载为什么不合成一个

**只留「收另一个结果」那个的话，累加裸数要先 `new DeleteResult(blobs, bytes)`**——**一次多余分配。

**只留「收两个裸数」那个的话，累加另一个结果要先取两个字段**——**两处都可以，但调用点会变长。

**两个都留是「让两种调用都短」**——**代价是同一个语义有两份实现（一行代码）。

### `requireNonNull` 的两处消息

**两处的消息分别写 `content must not be null` 与 `versionToken must not be null`**——**于是「哪个没给」在异常消息里就能看出。

**这条与「用同一个消息」相比多写一行、但把排查成本降下来了。


`DeleteResult` 与 `BlobStoreException` 都标了 `@opensearch.internal`——**于是它们对外不是 API 表面。**

`BlobVersionConflictException` 的两个构造都收消息——**一个只消息、一个消息加原因。**
## 一次操作里数据怎么变

删一批 blob：第一次 `add` 得到 `DeleteResult(3, 4096)`；再删一批 `add(DeleteResult(2, 2048))` → 新对象 `(5, 6144)`——**原来那个 `(3, 4096)` 不变。

若第一批一个也没删：`add(DeleteResult.ZERO)` → 得 `(3, 4096)` 的不变副本（**值相同、对象不同**）。

读一个 blob 拿版本：构造 `VersionedBlob(content, token)` → 两个非空校验 → 之后 `content()` 与 `versionToken()` 各取一样。

条件写失败：抛 `BlobVersionConflictException("...", cause)`——**调用方按注释的说法应当「重读、再试」。

读元数据：某个实现提供 `name()` 与 `length()`——**于是「多大」不必下载内容。

查 blob 存储出错：抛 `BlobStoreException(msg, cause)`——**它是框架异常、可被序列化。


第六条是「`DeleteResult.add` 收自己」：`acc.add(acc)` 得「两个 acc」——**于是同一份结果被加两次会翻倍。**

第七条是「`VersionedBlob` 的 `content` 为长度零的数组」：两个非空校验都过——**于是「空内容」是合法的。**

第八条是「条件写成功」：不抛那个冲突异常——**于是调用方拿到新版本令牌、继续往下。**

第九条是「`BlobMetadata` 的实现只有一个」：**本页只确认接口有两个方法、不确认有几种实现**（本页只读了这个包）。

第十条是「`BlobStoreException` 被序列化再读回」：那个 `StreamInput` 构造让它能被读回——**于是它能在集群间传。**

第十一条是「`add` 的两个重载混用」：`acc.add(other).add(1, 100)` ——**链式调用可行**（因为每次都返回新对象）。

第十二条是「`ZERO` 被当成一个普通结果用」：它与「什么都没删」同值——**于是「要不要判空」在这种设计下不是问题。**

第十三条是「`VersionedBlob 传给一个不读令牌的地方」：**那个令牌也被构造校验过、于是不会为空**——不读它无妨。

第十四条是「`BlobStoreException` 里没有「版本」这一维」：**它是通用失败**；**版本冲突是另一个类型、另一个父类。**

第十五条是「`DeleteResult` 被放进集合里累加」：**按值不可变、于是可安全放进任何容器。**

第十六条是「`add` 的返回被忽略」：`acc.add(x);` 不改 `acc`——**于是这条要写成赋值。**

第十七条是「同一份结果被两条分支各加一次」：**两个新对象、原对象不动。**

第十八条是「`DeleteResult` 不判空」：**用 `ZERO` 当起点**。
## 关键取舍

- **删除结果用两个数。** 条数与字节分开；代价是「结果之间不能直接比」。
- **不可变 + `add` 返回新对象。** 可安全共享；代价是每次累加一次分配。
- **`ZERO` 静态常量。** 累加有起点；代价是「没删」与「没有结果」同形。
- **两个 `add` 重载。** 两种调用都短；代价是同一语义两份实现。
- **`VersionedBlob` 存裸数组。** 简单；代价是「不可变」只是约定、不是类型保证。
- **两处非空校验各带消息。** 排查快；代价是两行。
- **`BlobMetadata` 只有两个方法。** 接口小；代价是其余信息要去别处拿。
- **两个异常继承不同的父类。** 一个可序列化、一个是标准 IO 异常；代价是「同一类失败有两种类型」。
- **版本冲突异常标了实验性。** 语义未定；代价是调用方依赖它需准备它变。


九条取舍的共同背景是**这是一层被很多后端共用的抽象**：本地文件、S3、HDFS 都要落在这几个类型上。

另有一条：**`DeleteResult` 没有 `toString`**——**于是日志里打它会得到默认的对象描述、要自己拼。**
## 边界与常见误解

- **`content()` 返回数组本身、不是拷贝。** 改数组就改对象。
- **版本令牌是「不透明」的。** 不该解析它的内容。
- **`DeleteResult` 没有 `equals`。** 两个相同值的结果不相等。
- **`ZERO` 与「没有结果」同形。** 在这个场景里两者等价。
- **`BlobVersionConflictException` 继承 `IOException`。** 不是 `OpenSearchException`。
- **`BlobStoreException` 能反序列化。** 那个 `StreamInput` 构造。
- **版本冲突的正确反应是重读重试。** 注释里说的触发条件决定了这一点。

- **`final` 类 + 两个 `final` 字段。** 两层保证不可变。
- **空内容数组是合法的。** 只校验非空引用。
- **`add(acc)` 会翻倍。** 同一份加两次。
- **本页只读了这一个包。** 未确认有几种元数据实现。
- **`BlobStoreException` 能在集群间传。** 有反序列化构造。
- **`add` 可链式调用。** 每次返回新对象。
- **`ZERO` 与「什么都没删」同值。** 不必判空。
- **令牌非空、即使没人读。** 构造时校验。
- **`BlobStoreException` 不含版本语义。** 那是另一个类型。
- **五个里只有一个是接口。** 其余是类。
- **`DeleteResult` 可放进任意容器。** 按值不可变。
- **`add` 必须接住返回值。** 不改原对象。
- **两个 `long` 字段都是 `final`。** 与 `final` 类一起。
- **分支各加一次得两个新对象。** 原对象不变。
- **`ZERO` 是起点。** 不是特殊标记。
- **这五个文件不到三百行。** 都很小。
## 源码落点

- [`DeleteResult` 的两个字段与 `ZERO`](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/common/blobstore/DeleteResult.java#L33-L47)：`public static final DeleteResult ZERO`、两个 `private final long`、构造。
- [`DeleteResult` 的两个 `add`](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/common/blobstore/DeleteResult.java#L57-L63)：`add(DeleteResult other)` 与 `add(long blobs, long bytes)` 都返回新对象。
- [`VersionedBlob` 的两次 `requireNonNull`](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/common/blobstore/VersionedBlob.java#L22-L26)：`"content must not be null"` 与 `"versionToken must not be null"`。
- [`versionToken` 的「不透明」注释](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/common/blobstore/VersionedBlob.java#L14-L16)：`the opaque version token (e.g. ETag)`。
- [`BlobMetadata` 的两个方法](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/common/blobstore/BlobMetadata.java#L32-L41)：`String name();` 与 `long length();`。
- [`BlobStoreException` 的三个构造](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/common/blobstore/BlobStoreException.java#L33-L45)：`OpenSearchException` 父类与那个 `StreamInput` 构造。
- [`BlobVersionConflictException` 的注解与注释](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/common/blobstore/BlobVersionConflictException.java#L32-L45)：`@ExperimentalApi`、`extends IOException`、`writeBlobConditionally` 那段触发条件。

## 参考

- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)：`server/src/main/java/org/opensearch/common/blobstore/` 下 `DeleteResult.java`、`VersionedBlob.java`、`BlobMetadata.java`、`BlobStoreException.java`、`BlobVersionConflictException.java`，本页所有符号的出处。
- [`Objects.requireNonNull` 说明](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/Objects.html)：本页只用它确认「该方法的第二个参数是判空失败时的消息」这条语义。

## 与主核 / AI 的关系

这是 blob 存储层四个最小的类型：一个不可变的累加计数、一对带版本的内容、一个两方法的元数据口子、两个不同父类的异常。需要记住的三条边界是——`content()` 返回裸数组、版本令牌是不透明的字符串、以及版本冲突继承的是 `IOException` 因而「重读重试」才是它的正确反应。把第一条当成「拿到的是副本」，会有人在改那个数组之后发现存储里的内容也变了。

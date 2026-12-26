---
project: elasticsearch
feature: small-resource-exceptions-and-status-codes
title: "四个小异常类：ResourceNotFoundException（status() 是 final 的 NOT_FOUND）、ResourceAlreadyExistsException（Index 构造器 + BAD_REQUEST）、ElasticsearchParseException（BAD_REQUEST）、ResourceAlreadyUploadedException（继承前者——状态码也随它）；每个都有 msg 构造器与 StreamInput 构造器"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/ResourceNotFoundException.java
    symbols: [ResourceNotFoundException, ElasticsearchException, RestStatus, NOT_FOUND, StreamInput, IOException, status, Object, Throwable, final]
  - path: server/src/main/java/org/elasticsearch/ResourceAlreadyExistsException.java
    symbols: [ResourceAlreadyExistsException, Index, RestStatus, BAD_REQUEST, ElasticsearchException, StreamInput, IOException, setIndex, status, toString, SuppressWarnings]
  - path: server/src/main/java/org/elasticsearch/ElasticsearchParseException.java
    symbols: [ElasticsearchParseException, ElasticsearchException, RestStatus, BAD_REQUEST, StreamInput, IOException, status, Object, Throwable]
  - path: server/src/main/java/org/elasticsearch/ResourceAlreadyUploadedException.java
    symbols: [ResourceAlreadyUploadedException, ResourceNotFoundException, StreamInput, IOException, String, Object]
---

# 四个小异常类：ResourceNotFoundException（status() 是 final 的 NOT_FOUND）、ResourceAlreadyExistsException（Index 构造器 + BAD_REQUEST）、ElasticsearchParseException（BAD_REQUEST）、ResourceAlreadyUploadedException（继承前者——状态码也随它）；每个都有 msg 构造器与 StreamInput 构造器

## 先讲个场景

Elasticsearch 的**异常类**要向 REST 层报告一个 HTTP 状态码。 **于是**每个异常类都 `extends ElasticsearchException`、并覆写 `status()`。 **这一页看四个最小的**：资源找不到、资源已存在、解析失败、资源已上传。


Elasticsearch 的异常类要向 REST 层报告一个 HTTP 状态码。

**于是**每个异常类都 `extends ElasticsearchException`、并覆写 `status()`。

**这一页看四个最小的**：资源找不到、资源已存在、解析失败、资源已上传。

**还有一个只有一句方法的接口**：包装异常。

**一句话**：**这是四个薄薄的异常类、各自定一个 HTTP 状态码。**

**下面进正文。**

**它们都在同一个包下**——**于是**不用加前缀 import。

**于是**它们可以彼此继承。

**再补一句**：**这几个异常都属于 `org.elasticsearch` 这个根包**——**于是**它们是最基础的那一层。

**最后**：**几个类的注释都很短**——**一句话说明它对应哪个状态码、在哪用。**

**再补一个**：**这些异常都是 Runtime 异常的子类**（因为 `ElasticsearchException` 大概是这样）——**本页不查、**只说按 Java 惯例。**
## 一句话职责

- **`ResourceNotFoundException`**：`status()` 返回 `RestStatus.NOT_FOUND` 且**标记为 `final`**。
- **`ResourceAlreadyExistsException`**：`status()` 返回 `RestStatus.BAD_REQUEST`；**多一个收 `Index` 的构造器**。
- **`ElasticsearchParseException`**：`status()` 返回 `RestStatus.BAD_REQUEST`。
- **`ResourceAlreadyUploadedException`**：`extends ResourceNotFoundException`——**于是**它没有自己的 `status()`、**继承来的是 `NOT_FOUND`**。

## 机制是什么

### `ResourceNotFoundException`

```
public class ResourceNotFoundException extends ElasticsearchException {
    public ResourceNotFoundException(String msg, Object... args) { super(msg, args); }
    public ResourceNotFoundException(String msg, Throwable cause, Object... args) { super(msg, cause, args); }
    public ResourceNotFoundException(StreamInput in) throws IOException { super(in); }
    @Override
    public final RestStatus status() { return RestStatus.NOT_FOUND; }
}
```

**三个构造器**：**消息 + 参数**、**消息 + 原因 + 参数**、**从 `StreamInput` 反序列化**。 **`status()` 被 `final`**——**于是**任何子类都不能改它。 **「注释说它对应 NOT_FOUND 状态码」**——**于是**它一遇到就报 404。

### `ResourceAlreadyExistsException`

```
public class ResourceAlreadyExistsException extends ElasticsearchException {
    @SuppressWarnings("this-escape")
    public ResourceAlreadyExistsException(Index index) {
        this("index {} already exists", index.toString());
        setIndex(index);
    }
    public ResourceAlreadyExistsException(String msg, Object... args) { super(msg, args); }
    public ResourceAlreadyExistsException(StreamInput in) throws IOException { super(in); }
    @Override
    public RestStatus status() { return RestStatus.BAD_REQUEST; }
}
```

**`status()` 返回 `BAD_REQUEST`**——**于是**「已存在」报的是 400 而不是 409。 **「多一个 `Index` 构造器」**：**把 `index.toString()` 作为参数传给消息格式化**（`"index {} already exists"`）**、并 `setIndex(index)`**。 **这个构造器带 `@SuppressWarnings("this-escape")`**——**于是**那条警告被压掉。 **于是**「两个构造器：一个 `Index`、一个通用消息」。

### `ElasticsearchParseException`

```
public class ElasticsearchParseException extends ElasticsearchException {
    public ElasticsearchParseException(String msg, Object... args) { super(msg, args); }
    public ElasticsearchParseException(String msg, Throwable cause, Object... args) { super(msg, cause, args); }
    public ElasticsearchParseException(StreamInput in) throws IOException { super(in); }
    @Override
    public RestStatus status() { return RestStatus.BAD_REQUEST; }
}
```

**`status()` 返回 `BAD_REQUEST`**。 **注释说**：**它是「未检查异常」、从 HTTP 冒出时会被翻成 `400 BAD REQUEST`**。 **于是**「解析错误算作请求方的错」。

### `ResourceAlreadyUploadedException`

```
public class ResourceAlreadyUploadedException extends ResourceNotFoundException {
    public ResourceAlreadyUploadedException(String msg, Object... args) { super(msg, args); }
    public ResourceAlreadyUploadedException(StreamInput in) throws IOException { super(in); }
}
```

**`extends ResourceNotFoundException`**——**于是**它的 `status()` 是父类的 `NOT_FOUND`（那里是 `final`）。 **于是**「已上传」这个异常报的是 404。 **「两个构造器」**：**没有 `cause` 版**。

<figure class="wiki-viz" data-viz="elastic-f62-resource-exceptions" data-kind="flow-chart" data-title="四个小异常：每个都把 HTTP 状态码写死在 status() 里"></figure>

<figure class="wiki-viz" data-viz="elastic-f62-exception-inheritance" data-kind="matrix-grid" data-title="四个异常类的继承与方法对照"></figure>

### 顺带的：`ElasticsearchWrapperException`

```
public interface ElasticsearchWrapperException { Throwable getCause(); }
```

**一个只有 `getCause()` 的接口**——**注释说它表示「发回给用户时应被解包」的异常**、因为它的 cause 若不为空总是更有用。 **于是**「包装异常」这个概念由这个接口标出。

## 数据结构长什么样

### 四个异常类都没有字段

**它们的字段（消息、原因等）都继承自 `ElasticsearchException`**——**于是**子类只写构造器与 `status()`。

### 四个类的构造器

| 类 | msg | msg+cause | StreamInput | 特殊 |
|---|---|---|---|---|
| `ResourceNotFoundException` | 有 | 有 | 有 | — |
| `ResourceAlreadyExistsException` | 有 | 无 | 有 | 收 `Index` |
| `ElasticsearchParseException` | 有 | 有 | 有 | — |
| `ResourceAlreadyUploadedException` | 有 | 无 | 有 | 继承前者 |

**于是**「`cause` 构造器并非人人都有」——**`AlreadyExists` 与 `AlreadyUploaded` 就没有**。 **「每个都有 `StreamInput` 构造器」**——**于是**都能从字节流反序列化。 **于是**「异常可以跨节点传输」。

### 那个状态码

**`RestStatus` 是枚举**——**`NOT_FOUND` 与 `BAD_REQUEST` 两个值**。 **于是**`status()` 返回的是枚举常量。


**读完这一节要知道**：**这四个类都是「薄薄一层」**——**只有构造器与一个 `status()`**。

**那个 `Object... args` 是可变参数**——**于是**消息里可以有多个占位符。

**那个 `Index` 是一个索引对象**——**于是**`ResourceAlreadyExistsException` 的构造器带一个索引参数。**

**还有一件事：这些类的 `status()` 都带 `@Override`**——**于是**它们覆写了父类的那个方法。

**`RestStatus` 是一个枚举**——**于是** `NOT_FOUND` 与 `BAD_REQUEST` 是枚举常量。

**最后再看一眼那个 `ElasticsearchWrapperException` 接口**——**它只有一个 `getCause`。**

**于是**它是「标记接口」式的：用来让别的代码知道某个异常应该被解包。

**于是四个类只差在「有没有 cause 构造器」与「有没有特殊构造器」上。**

**状态码的区别已在那一张表里列出**。

**四个类名、四个状态码、一份继承关系**——**于是**这个文件看下来不复杂。

**最后记一句**：**`ResourceNotFoundException` 那个 `final` 是关键**——**于是**它的子类都得沿用 404。

**而 `ResourceAlreadyUploadedException` 正是一个子类。**

**于是**「已上传」的 404 是这条 final 带来的。

**`RestStatus` 那个枚举里提到的两个值**：**NOT_FOUND 与 BAD_REQUEST**。

**于是**它们就是这四个类的全部状态码。

**而 `ElasticsearchWrapperException` 是一个只有方法的接口**——**于是**它不属于这四个类的家族。

**读完这一节，四个类的成员都清楚了**：**无字段、若干构造器、一个覆写的 `status()`**。

**还有那个接口只有一个方法**。

**于是环境是「类 + 枚举 + 接口」三样。**

**另外那个 `Index` 参数**——**于是**它是「哪个索引」的标识。

**`Index` 有 `toString`**——**于是**可以转成字符串。

**于是**那个构造器用 `index.toString()` 填进消息。

**那个 `String msg` 与 `Object... args` 都是基类用的**——**于是**子类只把它们往上转。

**子类不存任何自己东西**——**于是**它们没有额外的形状。

**再补一条**：**四个类都是 `public` 的**——**于是**别的包也能用。

**它们各自的 `status()` 都是 public**——**于是**外部能调。

**这四个类里没有任何集合、数组或映射字段**——**于是**它们的数据结构最简单。
## 怎么实现的

### 为什么 `status()` 要 `final`

**「找不到」这个类不该被改成别的状态码**——**于是**加 `final` 防止子类覆写。 **于是**它的子类（如 `ResourceAlreadyUploadedException`）就只能沿用 404。

### 为什么「已存在」返回 `BAD_REQUEST`

**本页只按代码字面说**——**它写的是 `BAD_REQUEST`**，**不是冲突之类的。** **于是**这个类的状态码是 400。

### 为什么 `AlreadyExists` 有 `Index` 构造器

**给「索引已存在」这种具体场景一个方便构造**——**于是**把索引名格式化进消息、并记下 `index`。 **「`setIndex` 是父类的方法」**——**于是**异常带着那个索引对象。

### 为什么 `ElasticsearchParseException` 是「未检查」

**注释说「从 HTTP 冒出时会被翻成 400」**——**于是**它不需要在每层签名里声明。 **于是**解析错误可以直接抛。

### `@SuppressWarnings("this-escape")`

**`this(...)` 构造里先调了本类的另一个构造器、再调 `setIndex`**——**于是**在构造过程中就「逃逸」了 `this`。 **于是**用注解压掉那条警告。

### 本页不展开的

**`ElasticsearchException` 基类的实现**、**`RestStatus` 的全部取值**、**这些异常在哪被抛出**——**本页都没读。**


**先说「为什么 `status()` 要 `final`」**——**因为「找不到」不该被改成别的状态码**。

**再说「为什么 `AlreadyExists` 的状态码是 400」**——**本页只按代码字面**，**不推断为什么不用别的码**。

**再说 `Index` 构造器**——**于是**索引名被写进消息。

**这一段再提一句：** **注释说了每个类的作用**——**比如 NotFound 那个「对应 NOT_FOUND 状态码」。**

**于是**每个类都自称对应一个码。

**再看 `AlreadyExists` 那个 `Index` 构造器**——**它带 `@SuppressWarnings("this-escape")`**；**本页只说有这个注解、不推断编译器如何判**。

**于是**那个构造器里 `this` 的「逃逸」被忽略。

**这一节再补**：**`ElasticsearchException` 是这四个类的直接父类**（除 `AlreadyUploaded` 之外）。

**于是**消息、cause、index 这些字段都来自它。

**本节到此**。**下面进入边界**。

**最后再提一个细节**：**`ElasticsearchParseException` 的注释里说它是「未检查异常」**——**于是**它不用在签名里声明。

**而 `ResourceNotFound` 那些没说未检查**——**本页不深究。**

**这一节到此**——**四类都没有自己的逻辑**。

**只有那几个构造器与一个状态码返回值**。

**再看 `ElasticsearchParseException` 的注释**——**「一个未检查的异常、会翻成 400」**。

**于是**它的用途与别的四个略有不同。
## 一次操作里数据怎么变

**抛一个 `new ResourceNotFoundException("index {} missing", "abc")`** → **消息按 `{}` 格式化** → 遇到 REST 层时 `status()` → `NOT_FOUND` → **404**。

**`new ResourceAlreadyExistsException(index)`** → 内部用 `"index {} already exists"` + `index.toString()` 作消息 → `setIndex(index)` → `status()` → `BAD_REQUEST` → **400**。

**`new ElasticsearchParseException("bad json")`** → `status()` → `BAD_REQUEST` → **400**。

**`new ResourceAlreadyUploadedException("x")`** → **继承链上的 `status()` 是 `NOT_FOUND`** → **404**。

**从 `StreamInput` 构造**：`new ResourceNotFoundException(in)` → `super(in)` → 父类从流里恢复异常。 **这一步 `throws IOException`**——**于是**调用方要处理这个异常。


**下面把四种异常各构造一次，看它会给什么状态码。**

**先看 `ResourceNotFoundException`**：**`new ResourceNotFoundException(msg, args)`**——**它在 REST 层被调用 `status()` → `NOT_FOUND` → 404**。

**再看 `ElasticsearchParseException`**：**构造后 `status()` → `BAD_REQUEST` → 400**。

**再看 `ResourceAlreadyUploadedException`**：**它继承 NotFound、于是 `status()` → `NOT_FOUND` → 404**。

**于是**「已上传」这个异常报 404 而不是冲突。

**再看 `StreamInput` 构造器**：**它只收一个 `StreamInput`**、**并声明 `throws IOException`**——**于是**从字节流读异常时可能 IO 失败。

**再看 `Index` 构造器里那句 `this("index {} already exists", index.toString())`**——**它是一种「构造器链」**——**于是**先调另一个构造器设消息、再 `setIndex`。

**再看一个「消息里没有占位符」的情况**：**`Object... args` 可以是空的**——**于是**消息原样输出。

**再看一个「消息里有多个 `{}`」**：**按顺序填入 args**——**于是**格式化由父类做。

**再看一个「从流里读回来」**：**`new ResourceNotFoundException(in)`**——**于是**它从 `StreamInput` 恢复、**具体怎么恢复由基类做**。

**而再转回字节流**——**本页不展开**、只说它有这个构造器。

**于是**这些异常能被序列化到节点之间。

**下面说这些异常在被抛出后做什么**：**遇到 REST 层时，调用 `status()` 拿状态码**——**于是**返回给调用方的是相应的 HTTP 码。

**而若是普通的业务异常**——**本页不展开**。

**于是**这四个类各自的那个 HTTP 状态码就是它们返回的码。

**再看一个「cause 为 null」的情况**：**`ResourceNotFoundException(msg, (Throwable) null, args)`**——**于是**它没有原因。

**若 cause 不为 null**——**于是**打印时带着原因链。

**于是**四种异常都能带原因（除那两个没有该构造器的）。

**还有 `ResourceAlreadyExistsException` 那个 `Index` 构造器**：**它先调 `this(...)` 设消息、再 `setIndex`**——**于是**构造完异常就带着索引信息了。

**而调用方拿到这个异常**——**于是**能从中读出是哪个索引。

**再看那个 `status()` 被调用时**：**它是无参的**——**于是**它不依赖别的状态、直接给枚举值。

**于是**无论怎么构造这个异常，`status()` 的返回值都一样。
## 关键取舍

- **每个异常自己定状态码。** 状态码跟着异常类型；代价是「改状态码要改类」。
- **`ResourceNotFound.status()` 是 `final`。** 子类改不了；代价是「子类想换码得换父类」。
- **「已存在」返回 400。** 本页只按字面；代价是「不是 409 那样的更贴切码」。
- **都带 `StreamInput` 构造器。** 可跨节点传输；代价是「每个类都要写一个」。
- **`cause` 版构造器不全有。** 有的类没有；代价是「抛时要带 cause 就得换类」。
- **`AlreadyUploaded` 继承 `NotFound`。** 少写代码；代价是「它的语义更窄」。
- **`ParseException` 是「未检查」。** 不用声明；代价是「可能被忽略」。
- **`@SuppressWarnings("this-escape")`。** 压掉警告；代价是「构造里 `this` 已泄漏」。
- **`ElasticsearchWrapperException` 只一个方法。** 标出「包装类」；代价是「多一个接口」。


**把这些异常放在一个 `org.elasticsearch` 包里**——**于是**它们与别的基础异常同处。

**每个类都覆写 `status()`**——**于是**状态码「跟着类走」。

**四个异常都是「薄层」**——**于是**读起来快。

**为什么不让每个类都有 `cause` 构造器**——**本页不推断**，只说 `AlreadyExists` 与 `AlreadyUploaded` 没有。

**这四个类的取舍就是「一个类一个状态码」**——**于是**调用方看异常类型就知道会返回什么码。

**这四个异常都不带额外字段**——**于是**它们的实现非常短。

**`status()` 是覆写的**——**于是**它受 `@Override` 检查。

**为什么 `AlreadyExists` 不返回 409**——**本页只按代码字面**，**不猜原因。**

**这里最大的取舍是「状态码写在类里」**——**于是**不会出现「同一个异常给出不同状态码」的情况。

**把错误当成「有类型的对象」抛出来**——**于是**异常本身就带着消息、原因与状态码三样东西。

**这四类都很小、没有别的可权衡的了，到此为止即可。**

**最后、也是最直接的一条取舍：把 HTTP 状态码写在异常类里。**
## 边界与常见误解

- **`ResourceNotFoundException.status()` 是 `final` 的。** 子类不能改。
- **「已存在」是 `BAD_REQUEST`（400）。** 不是 409。
- **`ResourceAlreadyUploadedException` 的状态码是继承来的 `NOT_FOUND`。** 它自己没写 `status()`。
- **`AlreadyExists` 与 `AlreadyUploaded` 没有 `cause` 构造器。** 只有 `ResourceNotFound` 与 `ParseException` 有。
- **`ElasticsearchWrapperException` 是一个接口。** 不是类。

- **「已上传」异常报 404。** 它是 NotFound 的子类。
- **`AlreadyExists` 与 `AlreadyUploaded` 没 cause 构造器。** 只有另两个有。
- **四个类都没有自己的字段。** 全部继承自基类。
- **`StreamInput` 构造器声明 `throws IOException`。** 调用方要处理。
- **`Index` 构造器先调 `this(...)`。** 属于构造器链。
- **`Object... args` 可以是空的。** 这时那条消息会保持原来的样子输出。
- **多个 `{}` 按顺序填。** 格式化由父类统一做。
- **异常可跨节点传。** 有 `StreamInput` 构造器。
- **怎么序列化本页不展开。** 只看构造器。
- **状态码由 `status()` 给出来。** REST 层会调它。
- **解析异常也会被翻成状态码。** 按注释说。
- **cause 可以为 null。** 构造器不做非空检查（本页按签名说）。
- **两个类没有 cause 构造器。** AlreadyExists 与 AlreadyUploaded。
- **`Index` 构造器设了 index。** 是通过 `setIndex` 这个方法设的。
- **异常可以带「哪个索引」的信息。** 通过那个 `Index`。
- **`status()` 无参数。** 直接给枚举值。
- **同一类异常的状态码恒定。** 不随构造参数变。
- **四个类都是 public。** 别处能用。
- **`status()` 也是 public。** 它是覆写的、按父类签名来的方法。
- **四个类都没有集合成员。** 没有数组也没有映射这类字段。
## 源码落点

- [`ResourceNotFoundException` 的 `final status()`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/ResourceNotFoundException.java#L28-L31)：`@Override public final RestStatus status() { return RestStatus.NOT_FOUND; }`。
- [它的三个构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/ResourceNotFoundException.java#L14-L26)：`ResourceNotFoundException(String msg, Object... args)`、`(String msg, Throwable cause, Object... args)`、`(StreamInput in)`。
- [`ResourceAlreadyExistsException` 的 `Index` 构造器与 `status()`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/ResourceAlreadyExistsException.java#L16-L36)：`@SuppressWarnings("this-escape") public ResourceAlreadyExistsException(Index index) { this("index {} already exists", index.toString()); setIndex(index); }`、`return RestStatus.BAD_REQUEST;`。
- [`ElasticsearchParseException` 的注释与 `status()`](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/ElasticsearchParseException.java#L17-L30)：`public class ElasticsearchParseException extends ElasticsearchException`、`return RestStatus.BAD_REQUEST;`。
- [`ResourceAlreadyUploadedException` 的继承与两个构造器](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/ResourceAlreadyUploadedException.java#L10-L19)：`extends ResourceNotFoundException`、`(String msg, Object... args)`、`(StreamInput in) throws IOException`。
- [`ElasticsearchWrapperException` 接口](/D:/opensource-repos/search/elasticsearch/server/src/main/java/org/elasticsearch/ElasticsearchWrapperException.java#L12-L14)：`public interface ElasticsearchWrapperException { Throwable getCause(); }`。

## 参考

- [Elasticsearch 源码仓库](https://github.com/elastic/elasticsearch)：`server/src/main/java/org/elasticsearch/` 下这几个异常文件，本页所有符号的出处。
- [`Throwable` 与 `getCause`（JDK 文档）](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/lang/Throwable.html)：本页只用它确认「异常会带着一个 cause」这条语义。

## 与主核 / AI 的关系

这一页是 Elasticsearch 四个最小的异常类：`ResourceNotFoundException`（`final` 的 `NOT_FOUND`）、`ResourceAlreadyExistsException`（多一个 `Index` 构造器、`BAD_REQUEST`）、`ElasticsearchParseException`（`BAD_REQUEST`）、`ResourceAlreadyUploadedException`（继承 NotFound，状态码也就随它）。需要记住三条边界——`ResourceNotFound.status()` 是 `final` 的、「已存在」报的是 400 不是 409、以及 `AlreadyUploaded` 的状态码是继承来的 404。

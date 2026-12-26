---
project: opensearch
feature: bucketed-directory-child-prefix-filter
title: "只改一个方法的目录包装：按固定前缀从列目录结果里剔掉子层目录，其余全部透传；以及两个只用接口约束的契约"
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/BucketedCompositeDirectory.java
    symbols: [BucketedCompositeDirectory, CHILD_DIRECTORY_PREFIX, listAll]
  - path: server/src/main/java/org/opensearch/index/IndexCreationValidator.java
    symbols: [IndexCreationValidator, validate]
  - path: server/src/main/java/org/opensearch/index/IngestionShardPointer.java
    symbols: [IngestionShardPointer, OFFSET_FIELD, serialize, asString, asPointField, newRangeQueryGreaterThan]
  - path: server/src/main/java/org/opensearch/index/Message.java
    symbols: [Message, getPayload, getTimestamp]
---

# 只改一个方法的目录包装：按固定前缀从列目录结果里剔掉子层目录，其余全部透传；以及两个只用接口约束的契约

## 先讲个场景

Lucene 的 `Directory` 抽象把「一个文件集合」这件事收在一处：读、写、删、列全部都在这个接口上。要在不改动内层实现的前提下改变某一项行为，标准做法是**包装**——`FilterDirectory` 提供一个构造参数把内层目录塞进去，然后每个方法默认转发。

这里要改变的行为只有一个：**列全部文件时，把子层目录的条目剔掉**。因为上下文感知（context aware）的索引会在同一个目录里生成临时子目录，而上层的文件清单不应该看见它们。

难点在两个地方：`Directory` 的方法有好几个，**改多了会破坏别处的语义**；而「子层目录」没有类型标记可用，只能靠**命名约定**识别。


具体到 OpenSearch，上下文感知索引会给每个上下文在同一个 Lucene 目录下建一个子目录，把该上下文的段文件放进去。而段管理、合并、提交这些**按「目录里有哪些文件」工作的机制，不应该把子目录当成自己的文件**。于是需要一个「对上层隐藏子目录、对下层仍能写入」的视图。

这正好是包装类的用途：不改内层、不改调用方，只在两者的接缝处改变一处可见性。
## 一句话职责

`BucketedCompositeDirectory` 继承 `FilterDirectory`，**只覆写 `listAll()`**：把内层返回的文件名数组过一遍「不以 `temp_` 开头」的过滤、再去重。其余方法（创建、打开、删除、改名、同步等）全部沿用父类的透传。

同目录另外两个文件提供了与它互补的一课：`IndexCreationValidator` 与 `IngestionShardPointer` 都是**只有方法签名、没有实现的接口**——把约束写在类型上。

## 机制是什么

### 一个前缀常量承担「类型标记」的职责

```
public static final String CHILD_DIRECTORY_PREFIX = "temp_";
```

子层目录在文件系统里与普通文件混在一起，`listAll()` 拿到的只是一个 `String[]`——**没有「这是目录」的标志**。于是识别只能靠名字前缀。

这条设计的代价很直接：**任何人只要创建以 `temp_` 开头的文件，就会从清单里消失**。前缀不是保留字，只是约定。而收益是零开销——不需要 `stat` 每个条目去判断类型，不需要维护一张登记表。

常量是 `public static final`，因为**另一处（创建子目录的那段代码）必须用同一个前缀**。两处共用同一个常量，是这条约定唯一的机械化保障。

### 流式三步：过滤、去重、收集

```
Arrays.stream(super.listAll())
    .filter(fileName -> !fileName.startsWith(CHILD_DIRECTORY_PREFIX))
    .distinct()
    .toArray(String[]::new);
```

三步各自解决一件事：

- `filter` 剔掉子层目录条目——**这是本类的全部逻辑**；
- `distinct` 去掉重复项——底层实现（尤其是复合目录）**不保证清单唯一**；
- `toArray(String[]::new)` 收集回数组，因为 `Directory.listAll()` 的返回类型是 `String[]` 而不是集合。

`distinct` 用的是 `equals`，对 `String` 来说就是逐字符比较——**对有共同长前缀的一组名字，这比按哈希去重更慢**，但清单通常不大，这里选了简单。

**顺序没有被保留也没被重新排序。** `distinct` 在流里保持首次出现的顺序，但底层返回的顺序本身未定义。上层若有排序需求要自己做。

<figure class="wiki-viz" data-viz="os-f39-bucketed-directory-filter" data-kind="flow-chart" data-title="取列表、筛前缀、去重三步"></figure>


顺带值得对照的是同目录那两个接口。它们与目录包装形成互补：**包装类在运行时改变行为，接口在编译期约束能力**。前者靠一份实现，后者靠一纸签名。两者都是「不做多余的事」的写法——包装不重新实现目录，接口不写任何默认实现。

还有一处值得对照：`IngestionShardPointer` 上的那种「点字段 + 范围查询」的组合，把「按偏移量恢复」这件事拆成「写进索引」与「从索引按范围扫」两半。**写入用点、查询用范围**，是范围恢复场景里常见的一对，与目录过滤无关但同一套「把能力写在签名里」的思路。
## 数据结构长什么样

### 一个常量、一个受保护构造、一个覆写方法

| 成员 | 形态 | 说明 |
|---|---|---|
| `CHILD_DIRECTORY_PREFIX` | `public static final String` | `"temp_"`，子层目录的命名前缀 |
| 构造 | `protected BucketedCompositeDirectory(Directory in)` | 只转发给 `super(in)` |
| `listAll()` | `public String[] throws IOException` | 唯一的覆写 |
| 父类 | `FilterDirectory` | 每个方法默认转发到内层 |

构造函数是 `protected` 而不是 `public`——**同包的代码才能造它**。这条可见性把「谁能包装这个目录」限制在索引包内部，与它服务的「上下文感知索引」这件内部机制一致。

`Arrays` 是唯一导入的工具类，`IOException` 只在签名里出现——**整个类没有自己的异常处理**。它不捕获、不包装、不转换，把内层的 IO 错误原样向上抛。

<figure class="wiki-viz" data-viz="os-f39-bucketed-directory-pass-through" data-kind="matrix-grid" data-title="一个方法改动、其余全部透传"></figure>


### 为什么覆写方法必须是 `listAll`

`Directory` 上还有 `listAll` 之外的一些「列举」接口（比如按文件后缀过滤或按状态过滤的变体）。这段代码只覆写了最基础的那个——**因为只有它会把子目录条目暴露出来**。

这也意味着：若上层调用了某个「带过滤条件」的列举方法，**子目录条目可能又被看见**。这条限制由父类的实现方式决定，本类并没有覆盖所有列举路径。

### 三个注解表达三种承诺

同目录那四个文件各自带一个注解，含义各不同：`@ExperimentalApi`（校验器）表示接口可能变；`@PublicApi(since = "3.6.0")`（摄入消息与分片指针）表示对外承诺稳定；而目录包装类没有任何注解，只靠 Javadoc 说明用途。

**注解在这里承担的是「我承诺多久不变」这件事**，而不是功能标记。读代码时先看注解，就知道这个类型的稳定性预期。

`CHILD_DIRECTORY_PREFIX` 若挪到别处（比如索引设置里可配），这条约定就变成可观测的配置——但**前缀一旦可配，就必须与创建子目录的那段代码共享同一个可配值**，否则会出现「创建时用 A、过滤时用 B」的静默错位。当前写成 `static final` 常量，代价是不能改，收益是不可能错位。

四个文件的规模都在三十到五十行之间：目录包装 35 行、校验器 27 行、消息 21 行、分片指针 44 行。**同目录里还有一批百行以上的类，而这四个之所以短，是因为它们各自只承担一件事**——包装一事、契约一事、数据载体一事。

再补一句关于 `Message<T>` 的泛型：载荷类型由实现方选定，接口不限制它是字节、映射还是 JSON 文本。**把载荷形状留给实现，是这类「摄入协议」接口的常规选择**，因为不同数据源给出的内容形态本就不同。
## 怎么实现的

### `FilterDirectory` 的默认转发是这里的支点

`FilterDirectory` 的每个方法都是 `return in.xxx(...)`。于是子类**不覆写就等于不改**——这条默认行为让「只想改一处」成为一件低成本的事：写一个类、覆写一个方法，其余零代码。

对比另一种做法：继承 `Directory` 并实现所有方法。那样每个方法都要自己写转发，**一处写错就会在别处出问题**，而且新增方法时还得记得补。`FilterDirectory` 把这个负担消掉了。

代价是**透传的语义可能被误读**：读这里代码的人看到 `BucketedCompositeDirectory`，容易以为它整体上改变了目录行为，实际上它只改变了「列全部」这一件事。**命名里没有「ListFiltering」之类的提示**，只有注释与那个被覆写的方法本身说明了范围。

### `IOException` 只声明不处理

`listAll()` 声明 `throws IOException`。为什么读一个名字列表会失败？因为它最终要落到文件系统调用上，而 `super.listAll()` 会抛。**本类没有把它包成自己的异常类型**，于是调用方拿到的错误与原目录完全一致。

这条「原样传递」是有意的：包装类若引入自己的异常类型，就会迫使所有调用方为「这个目录被包装过」这件事写分支。**保持异常面不变，是包装透明性的一部分。**

<figure class="wiki-viz" data-viz="os-f39-ingestion-pointer-contract" data-kind="layer-graph" data-title="接口契约：四个方法与一个常量"></figure>


这段代码的实现只有一行流式管道。**它的长度与复杂度不成比例**——真正需要理解的是「为什么只改这一个方法」以及「前缀这个约定能撑多久」，而不是那三行 Java。这也是本页把大半篇幅放在机制与边界上的原因。
## 一次操作里数据怎么变

设内层目录里有四个条目：`_0.cfs`、`_0.cfe`、`temp_12`、`temp_12/_0.cfs`。

`super.listAll()` 返回四项（**最后一个是否真的出现在清单里取决于内层实现**——这正是 `distinct` 与过滤要处理的不确定性）。流处理：`_0.cfs` 不以 `temp_` 开头留下；`_0.cfe` 留下；`temp_12` 被丢弃；`temp_12/_0.cfs` 也被丢弃（它同样以 `temp_` 开头）。

结果 `["_0.cfs", "_0.cfe"]`。**上层看到的是一个「干净」的文件集合。**

再假设目录里有个正常文件叫 `temp_settings.json`——**它也会被丢掉**。这不是 bug，而是前缀约定的直接后果：**名字以 `temp_` 开头就意味着「不要出现在清单里」**。

`createOutput("temp_x")` 会照样成功（父类透传），`deleteFile("temp_x")` 也照样成功。**过滤只发生在「列全部」这一处**，写入与删除完全不受影响。于是「创建了但列不出来」是这套设计的正常状态，而不是异常。

再看去重的必要性：若内层返回 `["_0.cfs", "_0.cfs"]`，`distinct` 会把它变成一项。若不写 `distinct`，上层按清单逐个打开文件就会打开两次。

最后看两个接口契约的实际形态。`IndexCreationValidator` 只有一个 `validate(MapperService, IndexSettings)`，注释说明它「在映射合并之后被调用，索引创建时与每次映射更新时都会触发」，并明确**用抛 `IllegalArgumentException` 来表达拒绝**——异常类型就是协议。`IngestionShardPointer` 提供常量 `OFFSET_FIELD = "_offset"` 与四个方法（序列化、转字符串、造点字段、造范围查询），**四个方法分别对应「存储」「日志」「写入索引」「恢复时按范围扫」四种用途**——接口把「一个指针需要能做什么」写全了。


第六个场景是「子目录里有多个文件」：`temp_12/_0.cfs`、`temp_12/_0.cfe` 都在内层清单里出现。由于两者都以 `temp_` 开头，两条都被过滤掉。**过滤是逐条目判前缀，不是判「第一个条目是不是目录」**——这一点让嵌套子目录的每个文件都能被剔除，不必递归。

第七个场景是「清单为空」：内层没有任何文件时，`super.listAll()` 返回空数组，流的过滤与去重都在空流上跑，`toArray` 得到空数组。**空目录不会因为包装而变成 `null`**，这条保证由 `toArray` 自然给出。
## 关键取舍

- **只覆写 `listAll()`，其余靠父类透传。** 改动面最小；代价是类名不提示「只改了列目录」。
- **用命名前缀代替类型标记。** 零开销识别；代价是任何以 `temp_` 开头的文件都会消失。
- **过滤之后还要 `distinct`。** 覆盖底层不保证唯一的现实；代价是每项多一次比较。
- **不引入自己的异常类型。** 异常面与内层一致；代价是调用方无法从异常反推「这里被包装过」。
- **两个接口用签名与注释表达协议。** 约束写在类型上；代价是「抛哪个异常表示拒绝」只能靠注释传达。


五条取舍的共同点是**把改动面压到一个方法**。前缀约定、去重、异常透传、`protected` 构造、单一覆写——每一处都在避免「顺手改了别处」。代价是这个类的名字没有提示它的改动范围，读代码的人必须看那一个方法才知道它做了什么。
## 边界与常见误解

- **前缀不是保留字，只是约定。** 任何以 `temp_` 开头的文件都不会出现在清单里。
- **过滤只影响列全部。** 写入与删除照常透传，「创建了却列不出来」是正常状态。
- **`listAll()` 不处理也不转换 IO 异常。** 原样抛给调用方。
- **构造函数是 `protected`。** 只有同包代码能包装这个目录。
- **`IndexCreationValidator` 用 `IllegalArgumentException` 表示拒绝。** 异常类型就是协议，不是返回值。

- **只覆写了最基础的列举方法。** 带过滤条件的列举变体可能仍会看见子目录条目。
- **过滤逐条目判前缀，不递归。** 子目录里每个文件各自被一条条剔掉。
- **空目录返回空数组而非 `null`。** 流在空输入上收集得到空数组。
- **注解表达的是稳定性承诺。** `ExperimentalApi` 与 `PublicApi(since=...)` 是两种不同的承诺强度。
- **前缀若改为可配置，必须与创建侧共享同一个值。** 两侧不一致会静默漏过滤。
- **四个文件都是三十到五十行。** 短是因为各自只承担一件事，而非简化。
- **`Message` 的泛型载荷由实现方决定。** 接口只约定「有一个载荷与一个时间戳」。
## 源码落点

- [前缀常量与构造](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/index/BucketedCompositeDirectory.java#L13-L21)：`CHILD_DIRECTORY_PREFIX = "temp_"`、`protected` 构造只转发给 `super(in)`。
- [唯一的覆写](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/index/BucketedCompositeDirectory.java#L23-L35)：`Arrays.stream(super.listAll())` 的 `filter` / `distinct` / `toArray` 三步与 `throws IOException`。
- [索引创建校验器的契约](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/index/IndexCreationValidator.java#L10-L27)：`@ExperimentalApi`、单一 `validate` 方法、注释里「抛 `IllegalArgumentException` 以拒绝」。
- [摄入分片指针的四个能力](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/index/IngestionShardPointer.java#L12-L51)：`OFFSET_FIELD`、`serialize`、`asString`、`asPointField`、`newRangeQueryGreaterThan` 与 `Comparable` 约束。
- [摄入消息的最小接口](/D:/opensource-repos/search/opensearch/server/src/main/java/org/opensearch/index/Message.java#L8-L21)：`getPayload` 与 `getTimestamp` 两个方法、`@PublicApi(since = "3.6.0")`。

## 参考

- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)：`server/src/main/java/org/opensearch/index/` 下的 `BucketedCompositeDirectory.java`、`IndexCreationValidator.java`、`IngestionShardPointer.java`、`Message.java`，本页所有符号的出处。
- [Lucene `FilterDirectory` 文档](https://lucene.apache.org/core/9_0_0/core/org/apache/lucene/store/FilterDirectory.html)：本页只用它确认「包装目录的每个方法默认转发到内层」这一语义。

## 与主核 / AI 的关系

这是「用最小改动面改变一处行为」的一个具体做法：继承转发型包装、只覆写一个方法、用一个命名约定代替类型标记。需要记住的三条边界是——前缀不是保留字因此任何同名文件都会消失、过滤只影响列全部而不影响写删、以及包装类保持异常面不变。把第一条当成「只有目录会被过滤」，就会在排查一个「明明创建了却读不到」的问题时走错方向。

---
project: solr
feature: cluster-node-lock-and-blockcache-store-interfaces
title: "Solr 三个各只有一个或几个方法的接口：cluster.Node（只有 getName）、cloud.DistributedLock（waitUntilAcquired/release/isAcquired/getLockId/isMirroringLock 五个方法）、blockcache.Store（takeBuffer(int)/putBuffer(byte[]) 借还缓冲）；都没有默认实现，是纯接口"
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/cluster/Node.java
    symbols: [Node, String, getName]
  - path: solr/core/src/java/org/apache/solr/cloud/DistributedLock.java
    symbols: [DistributedLock, waitUntilAcquired, release, isAcquired, getLockId, isMirroringLock]
  - path: solr/core/src/java/org/apache/solr/blockcache/Store.java
    symbols: [Store, byte, takeBuffer, putBuffer, bufferSize, buffer]
---

# Solr 三个各只有一个或几个方法的接口：cluster.Node（只有 getName）、cloud.DistributedLock（waitUntilAcquired/release/isAcquired/getLockId/isMirroringLock 五个方法）、blockcache.Store（takeBuffer(int)/putBuffer(byte[]) 借还缓冲）；都没有默认实现，是纯接口

## 先讲个场景

Solr 里有一批**「抽象掉实现」的接口**：集群里的节点、跨节点的锁、块缓存里的缓冲区池。 **它们各自只声明几个方法**——**具体怎么做交给实现类。** **这一页看其中三个最小的**：`Node`（在 `cluster` 包）、`DistributedLock`（在 `cloud` 包）、`Store`（在 `blockcache` 包）。


**先看这三个接口为什么放在一起**：**它们都很小、都只有方法**——**于是**本页可以放一起说。

**一句话**：**Node 是名字、DistributedLock 是锁、Store 是缓冲区池**——**三个各管一件事。**

**它们的实现分在别的文件**——**本页只读接口。**

**它们在 Solr 的代码里是「边角接口」**——**本页的意义是把它们列出来、说清各有什么方法。**

**再补一层**：**它们都被别的组件引用**——**本页不推断被谁引用，只看接口本身。**

**最后一句**：**这三个接口都是「只有方法」的抽象**——**没有任何实现代码**。

**它们在 Solr 里**——**一个在集群、一个在云、一个在块缓存**。

**最后**：**这一页不涉及任何算法、只看类型定义**。
## 一句话职责

- **`Node`**：只有一个方法 `String getName()`。 注释说它是「SolrCloud 集群里一个节点或服务器的表示」。
- **`DistributedLock`**：五个方法的接口——`void waitUntilAcquired()`、`void release()`、`boolean isAcquired()`、`String getLockId()`、`boolean isMirroringLock()`。 注释说它是「可跨集群节点使用的锁」。
- **`Store`**：两个方法——`byte[] takeBuffer(int bufferSize)` 与 `void putBuffer(byte[] buffer)`。 带 `@lucene.experimental`。

## 机制是什么

### `Node`：一个名字

```
public interface Node {
  String getName();
}
```

**只有 `getName()`**——**于是**这一个接口的全部职责就是「能报出自己的名字」。 **于是**别的代码拿到一个 `Node` 只能做这一件事。 **「注释说它代表集群里的一个节点或服务器」**——**于是**它是「节点」这个概念的抽象。

### `DistributedLock`：五个方法

```
public interface DistributedLock {
  void waitUntilAcquired();
  void release();
  boolean isAcquired();
  String getLockId();
  boolean isMirroringLock();
}
```

**这五个方法分四类**：

1. **等**：`waitUntilAcquired()`——等到拿到锁。
2. **还**：`release()`——释放。
3. **问**：`isAcquired()`（拿到没）、`isMirroringLock()`（是不是镜像锁）。
4. **要标识**：`getLockId()`——锁的 id。

**于是**「跨节点」的锁在调用方眼里就是这五个动作。 **「`isMirroringLock()`」**——**于是**锁有「镜像锁」这种类型（注释没说是什么，本页只按方法名说）。

### `Store`：借与还

```
public interface Store {
  byte[] takeBuffer(int bufferSize);
  void putBuffer(byte[] buffer);
}
```

**`takeBuffer(int bufferSize)` 返回 `byte[]`**——**借一块指定大小的缓冲区**。 **`putBuffer(byte[] buffer)` 返回 `void`**——**还回去**。 **于是**它是「缓冲池」的抽象：**没有 `new`、只有借还**。

**`@lucene.experimental`**——**于是**这是一个「实验性」的接口。

<figure class="wiki-viz" data-viz="solr-f35-three-small-interfaces" data-kind="flow-chart" data-title="Solr 的三个小接口：Node、DistributedLock、Store"></figure>

<figure class="wiki-viz" data-viz="solr-f35-method-table" data-kind="matrix-grid" data-title="三个接口的方法表：谁有几种方法"></figure>

### 谁实现它们（本页顺带查到的）

**`BufferStore implements Store`**——**于是**它是 `Store` 的一个实现。 **`ZkDistributedLock implements DistributedLock`**——**且它是 `abstract class`**。 **于是**锁有「ZooKeeper 相关的抽象类」做实现。 **`Node` 的实现本页没查到**（搜索只在接口里看到）。

## 数据结构长什么样

### `Node` 一方法

**没有字段、没有常量。** **于是**它只是一个「能报名字」的约定。

### `DistributedLock` 五方法

**两个 `void`、两个「问」的 `boolean`、一个 `String`。** **于是**「等 / 放 / 问 / 要标识」。

### `Store` 二方法

**方法的参数与返回值都是数组**：`int` 进、`byte[]` 出；`byte[]` 进、无出。 **于是**它处理的是字节缓冲区。 **「`byte[]` 是一个引用类型」**——**于是**「还回去」交出去的是同一块。 **但如果实现里是复制、本页不推断。** **「`bufferSize`」**——**于是**借的时候能指定大小。

### 三个包

- `org.apache.solr.cluster.node`——`Node` 在 `cluster`。
- `org.apache.solr.cloud`——`DistributedLock` 在 `cloud`。
- `org.apache.solr.blockcache`——`Store` 在 `blockcache`。

**于是**「集群 / 云 / 块缓存」三个不同的功能区。


**三个接口都不带字段**——**于是**它们只是「方法的集合」。

**`Node` 那个 `getName` 返回 `String`**——**于是**「节点」的名字是一个字符串。

**`DistributedLock` 的 `getLockId` 也返回 `String`**——**于是**锁的身份也是字符串。

**`Store` 的两个方法都用 `byte[]`**——**于是**缓冲区就是字节数组。

**读这一节时注意：** **它们没有常量、没有内部类**——**于是**完全没有需要单独列的成员。

**还有一点**：**`DistributedLock` 的五个方法都没有参数（`getLockId` 也一样）**——**于是**「锁的身份」是对象自己知道的。

**而 `Store` 的 `putBuffer` 参数是 `byte[]`**——**于是**还回去的必须是一个字节数组。

**这几个接口的成员全是方法**——**于是**它们的「形状」就是方法签名。

**`DistributedLock` 里 `isAcquired` 与 `isMirroringLock` 都返回 `boolean`**——**于是**两个「问」的方法都是是非判断。

**`Store.takeBuffer` 的 `bufferSize` 是 `int`**——**于是**大小是一个整数。

**这一节到这里**——**三个接口都列完了**。

**下面看它们的调用里数据怎么动**。

**换个角度：三个接口的方法数分别是 1、5、2。**

**`Node` 只有 1 个方法**——**于是**它是三个里最小的。

**`DistributedLock` 有 5 个**——**于是**它是三个里方法最多的。

**`Store` 有 2 个**——**于是**它是「一借一还」。

**那个包名 `org.apache.solr.blockcache`**——**于是** `Store` 是「块缓存」那一块用的。

**读完这一节**：**三个接口的方法数 1、5、2，参数与返回类型全是 `String`、`boolean`、`int`、`byte[]`**。

**没有一个接口带泛型**——**于是**它们不是泛化的容器、而是具体的抽象。

**再补一句**：**三个接口都没有 `throws` 声明**——**于是**「异常」这件事没在签名里写。

**也没有常数**——**于是**方法里出现的字面量（如大小）由调用方给。

**这三种返回类型（字符串、布尔、字节数组）之外没有别的**——**于是**它们不带自定义的对象类型。

**于是**「节点只给名字」这条就成立、且名字之外没有别的可拿。
## 怎么实现的

### 为什么是接口而不是类

**要能换实现**——**于是**调用方只认接口、不认具体类。 **于是**「同一份调用代码」可以在不同实现上跑。

### 为什么 `Node` 只有一个方法

**抽象到最小**——**于是**「节点」在调用方眼里就只是「一个名字」。 **于是**不用知道它连着哪个节点、接口是什么。

### 为什么 `DistributedLock` 分开「等」与「问」

**`waitUntilAcquired` 会阻塞、`isAcquired` 只问不阻塞**——**于是**调用方可以选「等」还是「试」。 **于是**两种用法都支持。

### 为什么 `Store` 只有「借与还」

**缓存的缓冲区要复用**——**于是**不每块都 `new`。 **于是**「借一块、用完还」——**本页不推断实现是不是池化的**。

### 本页不展开的

**`BufferStore` 与 `ZkDistributedLock` 的实现**、**谁用 `Node` 接口**——**本页都没读。**


**三个文件都没有任何实现**——**于是**「怎么实现」这一节只能是「为什么这样设计」。

**第一条**：**接口是为了解耦调用方与实现**——**于是**调用方只依赖方法。

**第二条**：**`DistributedLock` 把「等」与「问」分成两个方法**——**于是**调用方可以选择阻塞或非阻塞。

**第三条**：**`Store` 只给借还两个操作**——**于是**池化的细节留在实现里。

**还有那条 `@lucene.experimental`**——**于是**「Store 这个接口还在实验」。

**它的 javadoc 只有这一行**——**于是**接口本身没写更多说明。

**这一节再补一句**：**这三个接口都在 `org.apache.solr` 的包里**——**于是**它们都是 Solr 内部的抽象。

**而实现类分别在不同文件里**——**于是**「接口一处、实现多处」。

**「实现」这一节到此**：**三个接口都是纯声明**。

**它们的实现（`BufferStore`、`ZkDistributedLock`）在别的文件里**——**本页不展开。**

**这一节没有别的内容了**。

**`Node` 的那个接口位于 `cluster` 包**——**于是**它与「集群」有关。

**`DistributedLock` 在 `cloud` 包**——**于是**它与「SolrCloud」有关。

**这一节再说一次 `Store` 的那个注解**——**`@lucene.experimental` 表示接口还在变。**
## 一次操作里数据怎么变

**一个 `Node` 值**：`node.getName()` → 返回一个 `String`。 **于是**这就是它对外的全部。

**拿到一个 `DistributedLock`**：`waitUntilAcquired()` 阻塞到拿到 → `isAcquired()` 变 `true` → 用完 `release()`。 **`getLockId()`** → 返回它的 id 串。 **`isMirroringLock()`** → 返回一个布尔。

**拿到一个 `Store`**：`takeBuffer(1024)` → 返回一个 `byte[]`。 **用完**：`putBuffer(buf)` → 还回去。 **于是**「借 → 用 → 还」。


**下面把三个接口各自的一次调用摆出来。**

**先看 `Node`**：**它只报名字**，**没有别的操作**——**于是**看到 `Node` 这个类型、调用方就只能拿到一个名字。

**再看 `DistributedLock` 的等待路径**：**调 `waitUntilAcquired()`**——**它会阻塞到拿到锁**；**然后 `isAcquired()` 返回 `true`**；**用完 `release()`**。

**再看 `Store` 的借还**：**`takeBuffer(1024)` 返回一个 1024 字节的数组**；**用完 `putBuffer(buf)` 交回**。

**于是**三个接口分别对应「读名字」「等锁」「借还缓冲」三种操作。

**还有一种用法**：**只想知道有没有拿到、不想阻塞**——**于是**调 `isAcquired()`。

**于是**这两种「问锁状态」的方式可以按需选：**等（阻塞）或问（立刻返回）**。

**再看 `Store` 的「还」**：**`putBuffer` 没有返回值**——**于是**调用方不能从返回值知道成功与否。

**下面这个例子说明「等」的含义**：**如果锁正被别人拿着、`waitUntilAcquired()` 就一直等**——**直到能拿才返回**。

**而 `isAcquired()` 是「现在拿到没」**——**于是**它在没拿到时立刻返回 `false`。

**`getLockId()` 返回锁的字符串 id**——**于是**可以拿它去别的日志或比较。

**`isMirroringLock()` 返回布尔**——**于是**「是不是镜像锁」是个是非题。

**再看一个 `Store` 的典型循环**：**借一块、往里面写字节、用、还回去**——**于是**「内存池」的用法就是这样。

**而 `Node` 的调用最简单**：**只有一个 `getName`。**

**下面再走一遍 `Store`**：**若借的是 4096 字节**——**返回的是长度 4096 的字节数组**（本页按 `bufferSize` 的字面说）。

**于是**「大小由调用方决定」。

**注意 `isAcquired` 与 `isMirroringLock` 这两问**——**于是**它们不该有副作用。

**而 `waitUntilAcquired` 会阻塞**——**于是**它「等」的语义里含等待。

**下面这几种「问锁」的返回都是布尔**——**于是**调用方可以拿来做 `if`。

**`getLockId` 的字符串**——**于是**它可以出现在日志、或者作为别的键。

**没有 `throws` 意味着「异常未被声明」**——**本页不推断实现里会不会抛。**

**于是「一次操作」只描述正常路径。**
## 关键取舍

- **三个都是接口。** 能换实现；代价是「要多看实现类才知道怎么做」。
- **`Node` 只一个方法。** 抽象最小；代价是「信息少」。
- **`DistributedLock` 五个方法。** 等与问分开；代价是「调用方要自己选」。
- **`Store` 用字节数组。** 不绑死类型；代价是「调用方自己转」。
- **`Store` 带 `@lucene.experimental`。** 标明不稳定；代价是「可能变」。
- **`ZkDistributedLock` 是抽象类。** 可以有共性实现；代价是「继承受限（Java 单继承）」。
- **三个接口分属三个包。** 按功能分；代价是「要 import 三个地方」。


**把锁抽象成接口**——**于是**可以用不同后端；**代价是**实现（如 ZooKeeper 的那个）要自己处理。

**把缓冲区抽象成接口**——**于是**可以有不同实现；**代价是**调用方要自己管借还时机。

**三个接口都很短**——**于是**读它们很快；**代价是**信息少、要看实现。

**每个接口都很薄**——**于是**理解它们只要看方法名和类型就够了。

**没有再多的取舍**——**三个接口都很小、没什么可权衡的，看完就懂。**

**它们各自的意义在于「给调用方一个稳定的名字」，而不是写死某个实现类。**

**三个接口都不带默认方法**——**于是**实现类必须全部实现。

**这里的取舍主要就是「抽象多少」**——**三个接口各自只抽象最小的一组方法。**

**到这里，这一页的取舍也说完了**——**接口都很小、意图都很清楚。**

**一句话总括**：**这三个接口都是「为解耦而生的极简约定」。**

**另外一句**：**这三个接口并没有提供 `default` 方法**——**于是**实现类不能「只实现一部分」。

**这样比「带默认实现」更严格、也更简单。**

**另外那两个语言里的接口没有默认实现，全靠实现类各自写。**

**于是**这三个接口都很干净。
## 边界与常见误解

- **`Node` 只有一个方法。** 就是 `getName()`。
- **`DistributedLock` 的 `waitUntilAcquired` 与 `isAcquired` 是两回事。** 一个阻塞、一个只问。
- **`Store` 带 `@lucene.experimental`。** 不保证稳定。
- **`takeBuffer` 的参数是大小、返回字节数组。** 不是返回一个对象。
- **`Node` 的实现本页没查到。** 只看了接口。

- **`Node` 的名字是字符串。** 不是别的类型。
- **`waitUntilAcquired` 会阻塞。** `isAcquired` 不会。
- **`Store` 借的是字节数组。** 不是对象。
- **只问不阻塞。** `isAcquired` 立刻返回。
- **`putBuffer` 没有返回值。** 调用方看不到成功与否。
- **`waitUntilAcquired` 拿不到就一直等。** 这是「等」方法的语义。
- **`getLockId` 是字符串。** 用来区分不同的锁。
- **`isMirroringLock` 是布尔。** 是个是非判断。
- **`Store` 的典型用法是借、用、还。** 三步。
- **`Node` 只有一个 getName。** 没有别的操作。
- **借多大由调用方说。** 通过 `bufferSize` 传进去。
- **`takeBuffer` 的返回是字节数组。** 它的长度按大小说。
- **「问」的方法不该阻塞。** 按方法名说。
- **`waitUntilAcquired` 会等待。** 它名字里就写着 wait 那个词，且返回值 void。
- **`isAcquired` 不会等。** 它只是问一问。
- **这三个接口都不带泛型。** 方法签名里也没泛型参数。
- **`getLockId` 返回的串可用来作键。** 它是字符串。
- **签名里没有 throws。** 三个接口都没有。
- **异常的行为本页不推断。** 只看声明。
- **三个接口都不声明异常。** 于是方法里也不写 throws。
- **方法的返回类型只有三种。** 字符串、布尔、字节数组。
## 源码落点

- [`Node` 接口](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/cluster/Node.java#L19-L21)：`public interface Node { String getName(); }`。
- [`DistributedLock` 的五个方法](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/cloud/DistributedLock.java#L20-L26)：`void waitUntilAcquired(); void release(); boolean isAcquired(); String getLockId(); boolean isMirroringLock();`。
- [`Store` 的两个方法](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/blockcache/Store.java#L21-L24)：`byte[] takeBuffer(int bufferSize); void putBuffer(byte[] buffer);`。

## 参考

- [Apache Solr 源码仓库](https://github.com/apache/solr)：`solr/core/src/java/org/apache/solr/cluster/Node.java`、`cloud/DistributedLock.java`、`blockcache/Store.java`，本页所有符号的出处。
- [Apache ZooKeeper](https://zookeeper.apache.org/)：`ZkDistributedLock` 这个名字表明它与 ZooKeeper 有关（本页只按名字说）。

## 与主核 / AI 的关系

这一页是 Solr 三个最小的接口：`Node` 只有 `getName()`；`DistributedLock` 有五个方法（等、放、两个布尔判断、一个 id）；`Store` 只有借与还缓冲两个方法。需要记住三条边界——`waitUntilAcquired` 与 `isAcquired` 是阻塞与只问两回事、`Store` 带 `@lucene.experimental`、以及 `Node` 的实现本页没查到。

---
project: solr
feature: block-cache-key-and-unit-enum
title: "一个可变键靠「放进缓存前先克隆」维持不变性：手写的散列与相等、继承来的浅克隆，以及一个把展示串直接当字段的计量单位枚举"
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/blockcache/BlockCacheKey.java
    symbols: [BlockCacheKey, block, file, path, getPath, setPath, getBlock, getFile, setBlock, setFile, hashCode, equals, clone, Objects]
  - path: solr/core/src/java/org/apache/solr/blockcache/BlockCacheLocation.java
    symbols: [BlockCacheLocation, block, bankId, lastAccess, accesses, removed, touch, getLastAccess, getNumberOfAccesses, isRemoved, setRemoved, AtomicBoolean, SuppressForbidden, currentTimeMillis]
  - path: solr/core/src/java/org/apache/solr/metrics/otel/OtelUnit.java
    symbols: [OtelUnit, NANOSECONDS, MICROSECONDS, MILLISECONDS, SECONDS, MINUTES, HOURS, DAYS, BYTES, KILOBYTES, MEGABYTES, GIGABYTES, symbol, getSymbol, toString]
---

# 一个可变键靠「放进缓存前先克隆」维持不变性：手写的散列与相等、继承来的浅克隆，以及一个把展示串直接当字段的计量单位枚举

## 先讲个场景

块缓存以「哪个文件的第几块」为键。键要放进一个哈希表，**而哈希表要求键在停留期间不变**（否则散列值变了、就再也找不到那一项）。

麻烦在于这个键的三个字段都可以被改（有 `setBlock`、`setFile`、`setPath`）——**而它们是公开可写的**。

`BlockCacheKey` 的应对不是把它们变成不可变，而是**约定「放进缓存前先克隆一份」**：调用方可以继续复用自己那个可变的键，缓存里存的是独立的一份。


第二层麻烦在**访问计量**。缓存要报「某个块被访问了多少次」，而这块数据也被多处共享。若访问次数只是一个普通 `long`，两个线程同时递增就会丢一次。

代码的答案不是给所有字段都加原子性，而是**只给真正跨线程的那个标记一个 `AtomicBoolean`**——其余字段的读写都被约定为单线程。

第三层是**单位**：指标要带单位串，而单位串的写法有一套标准（UCUM）。把单位做成枚举、每个取值带一个符号串，于是「带单位的度量」在类型上就绑定了合法单位。
## 一句话职责

`BlockCacheKey` 三个字段（`long block`、`int file`、`String path`）加手写的 `hashCode`/`equals`，以及一个走 `super.clone()` 的 `clone()`。`BlockCacheLocation` 是缓存位置的可变记录（银行号、块号、最后访问时间、访问次数、移除标记）。`OtelUnit` 是一个把计量单位符号存进字段的枚举。

## 机制是什么

### 散列是老式的 31 累加

```
@Override
public int hashCode() {
  final int prime = 31;
  int result = 1;
  result = prime * result + (int) (block ^ (block >>> 32));
  result = prime * result + file;
  result = prime * result + ((path == null) ? 0 : path.hashCode());
  return result;
}
```

这段代码是 IDE 生成的常见形状，但里面有**三处值得逐一说明**：

1. **`block ^ (block >>> 32)`**——`long` 占 64 位，而散列是 `int`。这条把高低 32 位异或起来，**让高位也参与散列**。若不这样写（直接 `(int) block`），一串只有高位不同的块号会得到相同散列。
2. **`result = prime * result + ...`**——经典的 31 乘累加。选 31 是因为它是奇素数且 `31 * i == (i << 5) - i` 可被优化成移位。
3. **`path == null ? 0 : path.hashCode()`**——空路径按 0 处理。**于是「路径为 null」与「路径 hashCode 恰为 0」在散列上无区别**——但 `equals` 里用 `Objects.equals` 会把它们区分开：散列相同是允许的（碰撞），相等才是判定。

**这三点是手写散列里最容易漏的**：漏了高位异或会碰撞严重、漏了空安全会空指针、漏了质数会分布不均。

<figure class="wiki-viz" data-viz="solr-f31-key-hash-equals-clone" data-kind="flow-chart" data-title="一个可变键的三条规矩"></figure>

### `equals` 的三段结构

```
if (this == obj) return true;
if (!(obj instanceof BlockCacheKey other)) return false;
return block == other.block && file == other.file && Objects.equals(path, other.path);
```

**第一段是引用相等快路径**：同一个对象必然相等，不必逐字段比。**第二段同时做「类型检查」与「模式匹配声明」**——`instanceof` 的模式匹配（Java 16+）让 `other` 在这一行就被绑定为 `BlockCacheKey`，省掉一次强制转换。

**第三段用 `Objects.equals` 比较可空的 `path`**——空安全，且「两个都是 null」判为相等。

注意 `instanceof` 而不是 `getClass() == obj.getClass()`：**子类的键与父类的键在字段相同时会被判为相等**。这条选择（常见但值得记）意味着若有人继承 `BlockCacheKey` 并加了字段，`equals` 会忽略那个新字段。

### 克隆来的浅拷贝

```
@Override
public BlockCacheKey clone() {
  try {
    return (BlockCacheKey) super.clone();
  } catch (CloneNotSupportedException e) {
    throw new RuntimeException(e);
  }
}
```

**三个字段全是不可变值**（`long`、`int`、`String`），于是浅拷贝就够了——**没有可变引用字段需要深拷**。

那句 `throw new RuntimeException(e)` 是「`CloneNotSupportedException` 在实现 `Cloneable` 的类上不可能发生」的常规处理：**接住受检异常、包成运行期异常**。若某天这个类不实现 `Cloneable` 了，创建时就 `getClass()`——不会走到这里。

**克隆的用途在 `BlockCache` 那一侧**：插入缓存时先 `key.clone()`，于是调用方之后改自己的键不会影响缓存里的那一个。**这是「可变键」唯一的防守——而它是约定而不是类型强制。**


把这三处放在一起看，这一页的主题是**「让一个对象在手手相传时保持可靠」**：哈希表里的键靠克隆、位置对象靠「只有标记字段跨线程」、单位枚举靠不可变。
## 数据结构长什么样

### `BlockCacheLocation` 的五个字段各管一件事

| 字段 | 类型 | 作用 |
|---|---|---|
| `block` | `int` | 银行内的块号（**与键里的 blockId 无关**——注释明说） |
| `bankId` | `int` | 第几个银行 |
| `lastAccess` | `long` | 最后一次访问的毫秒时间戳 |
| `accesses` | `long` | 访问次数，**初值 -1** |
| `removed` | `AtomicBoolean` | 移除标记 |

两个细节值得展开：

**`accesses` 初值是 `-1` 而不是 `0`。** 构造器调一次 `touch()`，那次把 `accesses` 从 `-1` 加到 `0`。**所以「刚建好的位置访问次数是 0」**——若初值是 0、再 `touch()` 就是 1，含义变成「访问过一次」。

**`removed` 是 `AtomicBoolean` 而其它字段不是。** 这条选择说明**只有 `removed` 会被跨线程读写**——它由「释放」路径置位、由「读」路径查询。于是它需要原子性，而其余字段只在单线程（分配路径或该条目的使用线程）上动。

### `touch()` 的注解本身是一条信息

```
@SuppressForbidden(reason = "Need currentTimeMillis, only used by unused getLastAccess")
public void touch() {
  lastAccess = System.currentTimeMillis();
  accesses++;
}
```

**这个 `@SuppressForbidden` 注解的理由栏写了两件事**：这条代码需要 `currentTimeMillis`；它「只被未使用的 `getLastAccess` 用」。

**「unused」这个词是注释作者的判断**——意味着在写代码的人看来 `getLastAccess` 已经没人调了，但 `touch()` 仍在。于是每次 `touch()` 都要算一次时间戳、写一个没人读的字段。**这条注明让它可被重新审视；若删掉注释，没人会知道这两个写是多余的。**

<figure class="wiki-viz" data-viz="solr-f31-location-accesses-offset" data-kind="matrix-grid" data-title="初值负一与一次构造期自增"></figure>

### `OtelUnit` 是一个只有 symbol 字段的枚举

```
public enum OtelUnit {
  NANOSECONDS("ns"), MICROSECONDS("us"), MILLISECONDS("ms"), SECONDS("s"),
  MINUTES("min"), HOURS("h"), DAYS("d"),
  BYTES("By"), KILOBYTES("kBy"), MEGABYTES("MBy"), GIGABYTES("GBy");
  ...
  @Override public String toString() { return symbol; }
}
```

**十一个取值分两组：七个时间单位、四个字节单位。** 符号遵循 UCUM（类文档说的「based on UCUM」）——**注意字节用的是 `By` 而不是常见的 `B`**（`kB` 在 UCUM 里是「千比特」）。

这条细节很重要：**若照常见的 `B` 写，计量系统会把「字节」理解成别的**。类文档引了 UCUM 正是为了解释为什么不是大家习惯的写法。

**`toString()` 被覆写成返回符号**，于是把它塞进一个度量记录时，字符串自动是 `ns`/`By` 这类——调用方不必写 `unit.getSymbol()`。


### 为什么三个类的可变性处理各不相同

`BlockCacheKey` 的字段都是普通字段、有 setter——**它本质是一个可变的记录**。沿用这个形态是因为构造键的代码是「先 new、再逐个 set」的写法，而不是一次性构造。

`BlockCacheLocation` 也一样有 setter（`setBlock`、`setBankId`），但**它多了一个 `AtomicBoolean removed`**。这条混合形态（普通字段 + 一个原子字段）说明「哪些字段被跨线程访问」这件事在代码里是靠字段类型表达的。

`OtelUnit` 的字段是 `private final String symbol`——**枚举常量天然不可变**，于是它不需要任何并发处理。**三个类的可变性处理各不相同，正是因为它们被共享的方式各不相同。**
## 怎么实现的

### 三个类的「可变性」各不相同

这一页的三个类对可变性给了三种答案：

| 类 | 可变性处理 | 怎么保证安全 |
|---|---|---|
| `BlockCacheKey` | 字段可写 + `clone()` | **靠调用方约定「放进缓存前克隆」** |
| `BlockCacheLocation` | 字段可写 + 只有 `removed` 原子 | **靠「除标记外只单线程读写」** |
| `OtelUnit` | 完全不可变 | **靠 `enum` + `final` 字段** |

**三种说法对应三种被共享的范围**：键被放进一个跨线程的哈希表、位置对象被「分配线程写、使用线程读」、枚举常量天生全局唯一。

### `BlockCacheLocation` 的注释说清了一个易混点

字段 `block` 与 `BlockCacheKey` 的字段 `block` 同名但**语义不同**——注释明说：「This has no relationship to the blockId in BlockCacheKey」。

**两条「块号」一条是文件内的块序号（长整数）、一条是银行内存块的槽位号（整数）**。它们出现在同一个缓存流程里，若看代码的人以为是同一个值就会算错偏移。注释把它写成「没有关系」是这条最容易错的地方的防护。


`BlockCacheKey` 没有无参构造器——**它的字段靠默认零值起步、再逐个 set**。这条「零值 + setter」的构造方式对 `block=0` 这种合法值有歧义（无法区分「没设」与「设为 0」），但它们都会被正常使用。

`BlockCacheLocation` 的 `setBlock` 与 `setBankId` 没有做任何范围检查——**数值超出银行容量不会被发现**。这条交给调用的「找空位」代码去保证。
## 一次操作里数据怎么变

设一次缓存插入。调用方有一个 `BlockCacheKey`，设了 `block=7`、`file=3`、`path="/idx/a"`。调 `cache.put(key.clone(), location)`：`clone()` 走 `super.clone()` 得到一个字段拷贝的新对象；**那个新对象被放进哈希表**。

之后调用方改自己的键（`setBlock(8)`）。**缓存里那个键仍是 `block=7`**——因为它是独立的一份。查找时用 `block=7` 能找到；用 `block=8` 找不到。

**若某处忘了 `clone()`、直接 `put(key, location)`**：调用方之后改键，缓存里那个键的值也变了——**而哈希桶位置是按旧散列算的**，于是这个条目再也查不到（散列不匹配了）。**这是「可变键放进哈希表」最经典的失效方式**，而这份代码唯一的防线是调用方导向记得克隆。

再看 `BlockCacheLocation` 的一次访问：新建时构造器调 `touch()`，`accesses` 从 `-1` 变成 `0`。之后每次命中调一次 `touch()`，`accesses` 加一。**所以「第一次命中之后是 1」**——若某处把 `getNumberOfAccesses()` 当作「命中次数+1」会差一。

最后看 `OtelUnit` 的一次使用：某条度量记录要带单位，直接记 `OtelUnit.BYTES`，写出去时 `toString()` 产出 `By`。**这条串是 UCUM 的字节符号**——若下游按「B 是字节、b 是比特」的常见约定去解读，反而会读错。


第六个场景是「两个线程同时递增 `accesses`」：`accesses++` 不是原子操作（读—改—写三步），于是两个并发调用可能各自读到同一个旧值、各加一、写回同一个新值——**丢一次计数**。

这条风险是真实存在的，而代码没有处理它（`accesses` 是普通 `long`）。**这与 `removed` 被做成 `AtomicBoolean` 形成对比**——说明作者判断 `accesses` 只在单线程上被读写（大概是分配它的那个线程）。

第七个场景是「`equals` 比较两个引用相同」：第一行 `if (this == obj) return true;` 直接返回，**不逐字段比**。这条在「同一个对象反复比较」时省时间。

第八个场景是「条目被移除」：某处调 `setRemoved(true)`——它是 `AtomicBoolean` 的 `set`，于是**其它线程立刻能看到这个标记**。之后读者可以先查 `isRemoved()` 再决定要不要继续用那个位置。

**顺序上「先置标记、后释放槽位」是关键**——若反过来（先释放、后置标记），读者有可能在两者之间读到「已释放但未标记」的位置。
## 关键取舍

- **键可变 + 克隆后入表。** 调用方省事；代价是「忘克隆」没有类型层面的防护。
- **手写散列而不是自动生成。** 可控（高位异或）；代价是每次改字段要同步改三处。
- **`instanceof` 而不是 `getClass()`。** 允许子类与父类互等；代价是子类新增字段被忽略。
- **浅克隆。** 字段都是不可变值、够用；代价是将来加可变字段会变成缺陷。
- **`removed` 用 `AtomicBoolean`，其余字段不用。** 只对真正跨线程的字段付代价；代价是「哪个字段是原子的」要靠 `removed` 的类型去读。
- **`accesses` 初值 -1。** 刚建好是 0；代价是每次 `touch()` 都要写一个「未使用字段」。
- **`OtelUnit.toString` 返回符号。** 调用方不必取符号；代价是「枚举名」与「展示值」不同，日志里看到的是 `By`。
- **字节用 `By` 不用 `B`。** 符合 UCUM；代价是与多数人的直觉相反。


七条取舍的共同背景是**这是 Lucene 层的实验性代码**（两个类都带 `@lucene.experimental` 标注）。于是它可以在性能与防护之间偏向性能——克隆要两次分配、散列要手写、并发只保护真正需要的字段。
## 边界与常见误解

- **键的三个字段都可写，靠「入表前克隆」这一约定。** 忘克隆会让条目再也查不到。
- **`block` 在键与位置里语义不同。** 一条是文件内块号，一条是银行内槽位。
- **`accesses` 初值 -1，构造时 `touch()` 后为 0。** 别当「命中次数+1」。
- **`instanceof` 让子类与父类可判等。** 子类新增字段被忽略。
- **`OtelUnit` 的字节符号是 `By` 不是 `B`。** UCUM 里 `b` 是比特。
- **`touch()` 写的 `lastAccess` 可能没人读。** 注解的理由栏自认它只被「未使用的 getter」用。
- **克隆抛的 `RuntimeException` 是兜底。** 实现了 `Cloneable` 就不会走到。

- **`accesses++` 不是原子的。** 若真被多线程并发递增会丢计数；代码假定它单线程。
- **`BlockCacheKey` 与 `BlockCacheLocation` 都有 setter。** 它们是可变记录，安全靠调用方约定。
- **`equals` 的引用快路径先短路。** 同一个对象直接相等，不逐字段比。
- **`hashCode` 对空路径与 `hashCode()` 为 0 的路径算出同值。** 碰撞由 `equals` 区分。
- **标记要先置位、槽位后释放。** 反过来的顺序会让读者看到「已释放但未标记」。
- **`BlockCacheLocation` 的 setter 不做范围检查。** 越界数值要靠调用方保证。
- **`setRemoved` 是原子的。** `AtomicBoolean.set` 让其它线程立刻可见。
- **`BlockCacheKey` 与 `BlockCacheLocation` 都带实验性标注。** `@lucene.experimental` 说明它们不是稳定接口。
## 源码落点

- [三个字段与六个访问器](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/blockcache/BlockCacheKey.java#L25-L50)：`long block`、`int file`、`String path` 与各自的 getter/setter。
- [手写散列的三处要点](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/blockcache/BlockCacheKey.java#L52-L60)：`prime = 31`、`block ^ (block >>> 32)` 的高低位合并、`path == null ? 0 : path.hashCode()`。
- [`equals` 的三段](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/blockcache/BlockCacheKey.java#L62-L67)：引用快路径、`instanceof BlockCacheKey other` 的模式匹配、`Objects.equals(path, other.path)`。
- [走 `super.clone` 的浅拷贝](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/blockcache/BlockCacheKey.java#L69-L77)：`CloneNotSupportedException` 被包成 `RuntimeException`。
- [位置对象的五个字段与初值](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/blockcache/BlockCacheLocation.java#L24-L31)：`accesses = -1`、`AtomicBoolean removed`、构造器调 `touch()`。
- [块号的「没有关系」注释](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/blockcache/BlockCacheLocation.java#L36-L48)：`setBlock`/`getBlock` 上那两句「has no relationship to the blockId in BlockCacheKey」。
- [`touch` 的注解理由](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/blockcache/BlockCacheLocation.java#L58-L66)：`@SuppressForbidden(reason = "Need currentTimeMillis, only used by unused getLastAccess")`、时间戳赋值与 `accesses++`。
- [十一个计量单位](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/metrics/otel/OtelUnit.java#L24-L40)：七个时间单位与四个 `By` 后缀的字节单位。
- [`toString` 返回符号](/D:/opensource-repos/search/solr/solr/core/src/java/org/apache/solr/metrics/otel/OtelUnit.java#L42-L53)：`symbol` 字段、`getSymbol()` 与 `@Override toString()`。

## 参考

- [Solr 源码仓库](https://github.com/apache/solr)：`solr/core/src/java/org/apache/solr/blockcache/BlockCacheKey.java`、`BlockCacheLocation.java` 与 `metrics/otel/OtelUnit.java`，本页所有符号的出处。
- [UCUM 单位代码](https://ucum.org/ucum)：本页只用它确认「字节记为 `By`、`b` 表示比特」这条约定。

## 与主核 / AI 的关系

这是「在哈希表里放可变对象」的一组应对：入表前克隆、手写散列的三处要点、以及一个只有标记字段是原子的位置对象。需要记住的三条边界是——克隆是约定不是强制、`accesses` 初值 -1 且构造时自增、以及 `By` 与 `B` 的不直觉。把第一条忽略，会在一次「改了键之后」的查找里看到一个凭空消失的缓存条目。

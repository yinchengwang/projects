---
project: vespa
feature: document-id
title: DocumentId：文档身份串与全局 id 缓存
page_type: feature
schema_version: 2
refs:
  - path: document/src/main/java/com/yahoo/document/DocumentId.java
    symbols: [DocumentId, IdString, GlobalId, getGlobalId, createFromSerialized, getScheme, onSerialize, onDeserialize, hasDocType, getDocType, setId, clone]
  - path: document/src/main/java/com/yahoo/document/GlobalId.java
    symbols: [GlobalId, LENGTH, getRawId, toBucketId, compareTo, serialize]
  - path: document/src/main/java/com/yahoo/document/idstring/IdString.java
    symbols: [IdString, MAX_LENGTH, MAX_LENGTH_EXCEPT_NAMESPACE_SPECIFIC, createIdString, createIdStringLessStrict, createFromSerialized, validateTextString, validateNoZeroBytes, parseAndCreate, getLocation, toUtf8]
  - path: document/src/main/java/com/yahoo/document/idstring/IdIdString.java
    symbols: [IdIdString, makeLocation, getLocation, getSchemeSpecific, SIZE_OF_ID_AND_3_COLONS]
  - path: document/src/main/java/com/yahoo/document/serialization/VespaDocumentSerializer6.java
    symbols: [VespaDocumentSerializer6, write]
  - path: document/src/main/java/com/yahoo/document/serialization/VespaDocumentDeserializer6.java
    symbols: [VespaDocumentDeserializer6, readDocumentId]
---

# DocumentId：文档身份串与全局 id 缓存

## 先讲个场景

你在喂数据代码里给一篇文档声明身份：`new DocumentId("id:music:artist::http://music.example/1")`。这串看起来只是个普通字符串，但它同时承担三个完全不同的职责。第一，它是文档的**对外名字**，客户端按它查、按它删、按它更新，改一个字符就是另一篇文档。第二，它要被**分发系统**翻译成一个 64 位的桶号，决定这篇文档落在哪个内容节点的哪个 bucket 里。第三，它要被**序列化**成字节流在网络与磁盘之间流转，且已经存下去的旧串必须能原样读回——哪怕那个串按今天的规则看是"非法"的。

这三件事在源码里被拆成了两个对象、两条路径。`DocumentId` 里只有两个字段：一个是 `IdString` 类型的身份串 `id`，一个是初始为 `null` 的 `GlobalId globalId`。身份串负责"叫什么"和"怎么读回"，全局 id 负责"算成什么哈希"。两者分开存，且后者**第一次用到才计算**。于是出现一个很反直觉的现象：你构造出一个 `DocumentId`、反复序列化它、比较它、拿它当键，全程都没有算过 MD5；只有当你第一次调 `getGlobalId()`，才把身份串喂给 MD5 和 location 拼出 12 字节，然后写回缓存。之后再调，直接复用同一个字节数组。

更微妙的是"字符串合法性"有两套口径。构造新文档时走 `IdString.createIdString`，它校验总长度上限、逐码点检查是不是合法文本字符；而从协议或磁盘读回一个已经存过的 id 时走 `DocumentId.createFromSerialized` → `IdString.createFromSerialized`，后者**只禁止 0x0 字节**，其余字符一概放行。源码注释写得很直白：这样做是为了"已经喂进去的文档能被反序列化"。这一页就把 `DocumentId` 的身份串与全局 id 缓存讲清楚，重点放在"为什么要分两件东西存"和"为什么读写两条路径的校验宽严不同"。

<figure class="wiki-viz" data-viz="vespa-docid-field-layout" data-kind="struct-layout" data-title="DocumentId 的字段布局：id 是 IdString、globalId 初始为 null 且按需计算"></figure>

## 一句话职责

`DocumentId` 用一个 `IdString id` 保存文档身份串、用一个初始为 `null` 的 `GlobalId globalId` 缓存按需计算的 12 字节全局 id：`getGlobalId()` 首次调用才 `new GlobalId(id)` 并写回缓存，后续直接返回 `globalId.getRawId()`；构造路径用 `IdString.createIdString` 做长度与字符校验，反序列化路径用 `createFromSerialized` 只禁 0x0 字节，让已存旧串能被读回。

## 机制是什么

### 两个字段、两种职责，刻意分开存

`DocumentId` 的全部状态只有两行：`private IdString id;` 和 `private GlobalId globalId = null;`。`id` 是身份本身，`globalId` 是它的哈希派生值。这个布局把"文档叫什么"与"文档在哈希空间里落在哪"分成了两件事，也把两者的成本分开了：身份串总是存在，全局 id 只在有人要分桶时才算。

为什么值得分开？因为绝大多数 `DocumentId` 的一生都不会用到全局 id。客户端拿它做 `equals`/`hashCode`/`compareTo`（三者都只基于 `id`），拿它当消息里的 docId 字段，拿它去 `DocumentType` 里取文档类型——这些操作全都不需要 MD5。如果构造时就顺手算好 12 字节，每一篇只读不写的文档都要白付一次 MD5。懒缓存把这笔成本推迟到真正分桶的那一刻，而且只付一次。

### `getGlobalId()` 是唯一的计算入口

`getGlobalId()` 的实现只有四行：`if (globalId == null) globalId = new GlobalId(id); return globalId.getRawId();`。这就是全部缓存逻辑——没有锁、没有 volatile、没有双重检查。它把"算不算"和"复用不复算"压缩在一个 null 判断里。代价是这个方法不是线程安全的：两个线程同时第一次调用，可能各算出一个 `GlobalId`，后写的覆盖先写的。但因为 `GlobalId` 是纯函数式派生（同样的 `id` 永远算出同样的字节），两个线程算出的字节内容完全一致，竞态只会浪费一次 MD5，不会产生错误结果。这是"用不可变性换掉锁"的典型写法。

`GlobalId` 自己是按契约不可变的（源码注释明确写了 "immutable by contract - not enforcable due to exposing the raw byte array"）：`getRawId()` 直接把内部 `byte[] raw` 返回出去，调用方理论上可以改它，但约定不许改。`DocumentId` 缓存了这个 `GlobalId`，也就缓存了那个字节数组——这是为什么 `getGlobalId()` 每次都返回同一个引用。

### 全局 id 的 12 字节怎么拼出来

`GlobalId(IdString id)` 构造函数是理解"身份串怎么变成哈希"的关键。它先对 `id.toUtf8().wrap().array()` 算 MD5，取 16 字节摘要；然后建一个长度 `LENGTH = 12` 的字节数组：前 4 字节来自 `id.getLocation()`（按小端逐字节填入），后 8 字节来自 MD5 摘要的第 4 到第 11 字节。`LENGTH` 的注释强调它必须和 C++ 侧的常量对齐——这是 Java 容器侧与 C++ proton 核之间关于"全局 id 多长"的硬契约。

`id.getLocation()` 又是从哪来的？`IdIdString` 在解析 `id:namespace:type:<keyValues>:<localId>` 时处理 `keyValues`：`n=<数字>` 就把这个数字当 location，`g=<组名>` 就把组名做 MD5 取前 8 字节当 location，两者都没有就用 `localId` 做 MD5 取前 8 字节（`makeLocation`）。所以location 这一项本身就是可定制的：默认从身份串尾部派生，但喂数据方可以显式用 `n=` 或 `g=` 指定，从而控制文档在桶空间的粗粒度分布。

`GlobalId.toBucketId()` 则是反过来用这 12 字节：前 4 字节拼回 location、后 8 字节拼回 md5，组成 `rawBucketId`，最后 `new BucketId(58, rawBucketId)`——注意这里用的位数是 58，不是 64，因为 `BucketId` 的高 6 位要留给 used-bits 计数（见 f09）。这一行是 `DocumentId` 与分桶系统之间的桥：身份串经过 `GlobalId` 变成 12 字节，再经过 `toBucketId` 变成带 58 位标识的桶键。

### 两条校验路径：新串严、旧串宽

`IdString` 提供三个静态工厂，宽严各不同：

- `createIdString(String)`：先查 `id.length() > MAX_LENGTH` 抛错，再 `validateTextString` 逐码点检查是不是合法文本字符（非法码点抛"Contains illegal code point 0x..."），最后 `parseAndCreate`。这是**喂新文档**的正规路径。
- `createIdStringLessStrict(String)`：标注 `@Beta`，跳过长度检查但仍 `validateTextString`，注释说它用于"创建非法 id"的测试与特殊场景。
- `createFromSerialized(String)`：只调 `validateNoZeroBytes`，逐码点检查有没有 0x0，其余字符全部放行。这是**读回已存文档**的路径。

`DocumentId` 自己又加了一道长度检查：构造函数 `DocumentId(String id)` 在 `IdString.createIdString` 之后再查一次 `id.length() > IdString.MAX_LENGTH` 抛"Document id of length N is longer than the max M"。这道检查其实是冗余的——`createIdString` 内部已经查过同样的条件——但它的错误消息带上了具体的长度数字，排障时更友好。这是个值得注意的细节：**同一个约束在两层各写一遍，不是为了功能，而是为了更好的错误信息**。

`MAX_LENGTH = 0x10000`（65536），`MAX_LENGTH_EXCEPT_NAMESPACE_SPECIFIC = 0xff00`（65280）。后者用于限制身份串里"名字空间特有部分"之前的那一段——`IdIdString` 构造时检查 `namespace.length() + type.length() + keyValues.length()` 是否超过 `MAX_LENGTH_EXCEPT_NAMESPACE_SPECIFIC - SIZE_OF_ID_AND_3_COLONS`，其中 `SIZE_OF_ID_AND_3_COLONS = 5`（"id:::" 的长度）。这些常量不是随手定的：身份串要被编码成 16 位长度前缀，65536 正是无符号 16 位的上限减一，留出一个偏移量。

### 它不解决什么

`DocumentId` 不管文档内容，不管文档类型校验（那是 `DocumentType` 的事），也不管文档存在哪里（那是 `BucketId`/分布系统的事）。它只回答一个问题："这篇文档叫什么，以及这个名字在哈希空间里对应哪个 12 字节"。`getDocType()` / `hasDocType()` 只是把问题转发给 `id`，不做任何额外判断。

`compareTo`、`equals`、`hashCode` 全都只基于 `id.toString()` 或 `id` 本身，**不碰 `globalId`**。所以两个 `DocumentId` 只要身份串相同就相等，哪怕一个算过全局 id、一个没算。缓存字段不参与身份语义——这是对的，因为全局 id 是派生值，不可能独立于身份串而变化。

## 数据结构长什么样

### DocumentId 的两个字段与默认值

```java
public class DocumentId extends Identifiable {
    private IdString id;
    private GlobalId globalId = null;
}
```

`id` 没有默认值，必须由构造函数赋值；`globalId` 显式初始化为 `null`，这是懒计算的开关。`DocumentId` 继承 `Identifiable`——这是 vespa 序列化框架里带 class id 的基类，`DocumentId` 没有重写 class id，靠自己的 `onSerialize`/`onDeserialize` 处理序列化。

三个构造函数对应三种入口：`DocumentId(Deserializer buf)` 直接调 `deserialize(buf)`（读回二进制）；`DocumentId(String id)` 走严格的 `createIdString` 加长度检查（喂新串）；`DocumentId(IdString id)` 直接接收已解析的 `IdString`（内部复用）。`createFromSerialized(String)` 是静态工厂，专门给"已存旧串"用。

### `clone()` 是浅拷贝

`clone()` 只有一行 `return (DocumentId)super.clone();`。`Identifiable` 的 `clone()` 走 `Object.clone()` 的浅拷贝语义，所以克隆出来的 `DocumentId` 与原对象共享同一个 `IdString` 引用和同一个 `GlobalId` 引用（如果原对象已经算过）。因为两者都被当成不可变对象使用，浅拷贝是安全的——这是"不可变性让浅拷贝够用"的又一个体现。

### IdString 的字段布局

`IdString` 是抽象类，持有三个 `final` 字段：`Scheme scheme`（目前只有 `id` 一个枚举值）、`String namespace`、`String namespaceSpecific`，外加一个可变的 `Utf8String cache` 用于缓存 `toString()`/`toUtf8()` 的结果。它也懒缓存——`cache` 初始为 `null`，第一次 `toString()` 时 `createToString()` 拼出 `scheme + ':' + namespace + ':' + getSchemeSpecific() + namespaceSpecific`。

`IdIdString` 是它的唯一具体子类（scheme=`id`），额外持有 `type`、`group`、`location`、`hasGroup`、`hasNumber` 五个字段。`getSchemeSpecific()` 按这几个字段拼出 `type:keyValues:` 段落：有 `g=` 就拼 `type:g=<group>:`，有 `n=` 就拼 `type:n=<location>:`，否则拼 `type::`。这意味着 `id:ns:type::local` 与 `id:ns:type:n=123:local` 是**不同的身份串**，哪怕它们的 location 恰好都派生自 `local`——身份串的相等判断基于字符串，不看派生出来的 location。

<figure class="wiki-viz" data-viz="vespa-docid-globalid-trace" data-kind="trace-path" data-title="一篇文档从 id 串到算出 GlobalId 的轨迹：首次调用才计算并写回缓存"></figure>

### GlobalId 的字节布局

`GlobalId` 只有一个字段 `private final byte[] raw`，长度固定 `LENGTH = 12`。这 12 字节的分工是：

| 字节区间 | 来源 | 作用 |
|---|---|---|
| `raw[0..3]` | `id.getLocation()` 的小端四字节 | 粗粒度分桶键（location），可由 `n=`/`g=` 显式指定 |
| `raw[4..11]` | MD5 摘要的第 4 到第 11 字节 | 细粒度区分，避免同 location 的文档挤进一个桶 |

`GlobalId(Deserializer buf)` 从字节流直接读 12 字节（`buf.getBytes(null, LENGTH)`），用于把已经算好的全局 id 读回，不再从身份串重算。`serialize(Serializer buf)` 把这 12 字节写出去。`compareTo` 逐字节比较（但只取低 4 位 `0xF & raw[i]`，这是个历史遗留的怪异实现——它只比较每个字节的低半字节，高位被忽略；源码就是这么写的，不要以为看错了）。

### 序列化形态：身份串加一个终止零字节

`VespaDocumentSerializer6.write(DocumentId id)` 只有两行：`put(null, id.getScheme().toUtf8().getBytes())` 写出身份串的 UTF-8 字节，`putByte(null, (byte) 0)` 写一个零字节作为终止符。所以磁盘/网络上的 docId 是"变长 UTF-8 + 0x00"，不是定长结构。

对应的 `VespaDocumentDeserializer6.readDocumentId()` 读一个以零结尾的字符串，包成 `Utf8String`，再调 `DocumentId.createFromSerialized(uri.toString())` 走宽口径校验。这里能看到"为什么反序列化必须放宽字符校验"的物理原因：序列化写的是原始 UTF-8 字节，任何能被 `Utf8String` 读回的串都可能已经躺在磁盘上；如果读回时用 `createIdString` 的严口径，一个历史上写进去的、含今天被视为非法码点的旧串就会让整篇文档读不出来。

## 怎么实现的

### 第一步：构造时先把字符串解析成 IdString

`DocumentId(String id)` 第一句是 `this.id = IdString.createIdString(Objects.requireNonNull(id))`。`Objects.requireNonNull` 把 `null` 挡在门外（抛 `NullPointerException`），`createIdString` 依次做长度检查、文本字符校验、语法解析。`parseAndCreate` 按冒号切分：先找 scheme 冒号，scheme 必须是 `"id"`，否则抛"Unknown id scheme"；再找 namespace 冒号，namespace 不能为空；然后找 type 冒号与 keyValues 冒号，缺任一个都抛对应的"missing"错误；最后把 `namespaceSpecific` 部分（最后一个冒号之后的所有内容）连同前三段交给 `new IdIdString(...)`。

`DocumentId` 随后又查一次 `id.length() > IdString.MAX_LENGTH`——如前所述这是冗余的第二道，只为错误消息带数字。构造函数结束时，`id` 已经是一个结构化的 `IdIdString`，`globalId` 仍是 `null`。

### 第二步：`getGlobalId()` 的懒计算与写回

`public byte[] getGlobalId()` 是整页最核心的四行。它先判 `globalId == null`：为真就 `globalId = new GlobalId(id)`，把计算结果**写回字段**；然后 `return globalId.getRawId()`。写回这一步是缓存的全部——没有它，每次调用都要重算 MD5。

这里有个容易漏看的细节：返回的是 `globalId.getRawId()`，即内部字节数组本身，不是副本。所以调用方拿到的引用就是缓存里的那个数组。`GlobalId` 的不可变性契约（`getRawId()` 的注释"MUST NOT be modified"）正是为了让这种共享安全。如果调用方违规改了字节，缓存就被污染，后续所有拿到同一引用的调用方都会看到被改的值——这是把性能置于防御之上的设计选择。

### 第三步：`GlobalId(IdString)` 拼出 12 字节

构造函数先 `byte[] raw = MD5.md5.get().digest(id.toUtf8().wrap().array())`——`MD5.md5` 是一个 `ThreadLocal`，包着 `MessageDigest` 实例，避免每次新建摘要器。`id.toUtf8()` 返回 `Utf8String`，`.wrap()` 把它包成可 `array()` 的缓冲，喂给 MD5。然后 `long location = id.getLocation()`。接下来两个循环：第一个循环 `i` 从 0 到 3，把 location 按 `location >> (8 * i) & 0xFF` 逐字节填进 `raw[i]`（小端）；第二个循环 `i` 从 4 到 11，把 MD5 摘要的对应字节填进 `raw[i]`。结果是一个 12 字节的 `byte[]`，前 4 字节 location、后 8 字节 MD5。

`IdIdString.getLocation()` 返回构造时算好的 `location` 字段。这个字段在 `IdIdString` 构造函数末尾决定：如果 keyValues 里没有 `n=` 也没有 `g=`，就 `location = makeLocation(localId)`。`makeLocation(String s)` 对 `Utf8.toBytes(s)` 做 MD5，取前 8 字节按小端拼成一个 `long`。所以同一个 `localId` 在 `id:ns:type::local` 和 `id:ns:type:n=42:local` 里会派生出不同的 location——前者是 `makeLocation("local")`，后者是 42——尽管两者的身份串只差几个字符。

### 第四步：`toBucketId()` 把 12 字节变成桶键

`GlobalId.toBucketId()` 是全局 id 的下游消费者。它先从 `raw[0..3]` 按小端拼回 `location`（每字节先 `& 0xFF` 再左移，源码注释花了一大段解释 Java 的 byte 是带符号的、移位会符号扩展，所以必须显式转成 `long` 再掩码），再从 `raw[4..11]` 拼回一个 `long md5`。然后 `long rawBucketId = (md5 & 0xFFFFFFFF00000000L) | location`——取 MD5 的高 32 位与 location 的低 32 位拼成 64 位。最后 `return new BucketId(58, rawBucketId)`：58 是 used-bits，余下 58 位才是标识。这个函数把 `DocumentId` 与下一页的 `BucketId` 接了起来，是"身份串 → 全局 id → 桶键"这条链的最后一环。

### 第五步：序列化走 DocumentWriter，否则退化成字符串

`DocumentId.onSerialize(Serializer target)` 分两路：如果 `target instanceof DocumentWriter`，强转后调 `((DocumentWriter)target).write(this)`，走前面说的"变长 UTF-8 + 0x00"格式；否则 `target.put(null, id.toString())`，只写一个字符串，没有终止字节。这条分支让 `DocumentId` 既能进 vespa 的文档序列化框架，也能进通用的 `Identifiable` 序列化器——两种格式的差别只有那个终止零字节。

`onDeserialize` 同样分两路：`DocumentReader` 走 `id = ((DocumentReader)data).readDocumentId().getScheme()`（借道 `readDocumentId()` 的宽口径解析），否则 `id = IdString.createFromSerialized(data.getString(null))`（直接对读到的字符串做宽口径校验）。注意两路都会**只设置 `id`，不重置 `globalId`**——如果反序列化发生在一个已经算过全局 id 的 `DocumentId` 对象上（比如复用对象），旧的 `globalId` 会留下来，与新 `id` 不匹配。正常流程里反序列化总是写入新对象，所以这个隐患不会触发，但源码确实没有防御它。

### 第六步：宽严两条路径的校验细节

`validateTextString` 用 `Text.isValidTextString(id)` 检查，失败时调 `Text.validateTextString(id).getAsInt()` 拿到第一个非法码点，拼进错误消息"Unparseable id '...': Contains illegal code point 0x..."。`validateNoZeroBytes` 只是遍历 `id.codePointAt(i)`，遇到 0 就抛"Contains illegal zero byte code point"。两者放行的字符集差别很大：严路径拒绝所有非文本码点（控制字符、孤立代理项等），宽路径只拒绝 NUL。这就是为什么历史上写进去的"含今天视为非法字符"的旧 id 仍能被读回——它们的字节里没有 NUL，宽路径就放行。

`parseAndCreate` 在宽路径下也会跑，所以哪怕是旧串，仍必须满足基本的语法结构（有 scheme 冒号、namespace 非空、scheme 是 `id`）。也就是说"放宽"只是放宽**字符**，不放宽**结构**。一个结构本身就坏的串（比如没有冒号）即使走 `createFromSerialized` 也会抛"Scheme missing"。

### 第七步：身份语义只认 id，不认 globalId

`equals` 是 `o instanceof DocumentId && id.equals(((DocumentId)o).id)`，`hashCode` 是 `id.hashCode()`，`compareTo` 是 `id.toString().compareTo(cmp.id.toString())`。三个方法都只依赖 `id`，`globalId` 完全不参与。这样设计保证了"缓存算不算过"不影响身份语义：一个刚构造、还没算全局 id 的 `DocumentId`，与一个已经算过并缓存的同类对象，在任何基于身份的操作里都表现一致。`hasDocType()`/`getDocType()` 也只是 `id.hasDocType()`/`id.getDocType()` 的转发。

<figure class="wiki-viz" data-viz="vespa-docid-reject-fork" data-kind="flow-chart" data-title="构造严校验与反序列化宽校验的两条拒绝分叉"></figure>

## 一次操作里数据怎么变

拿一个身份串 `id:music:artist:g=rock:track-42` 走完整条链，看 `id`、`location`、`globalId` 三个状态怎么演变：

| 步 | 动作 | `id` | `location` | `globalId` |
|---|---|---|---|---|
| 0 | `new DocumentId(str)` 入口 | 原始字符串 | — | `null` |
| 1 | `createIdString` 校验长度与字符 | 原始字符串 | — | `null` |
| 2 | `parseAndCreate` 切分 | `IdIdString(ns=music,type=artist,kv=g=rock,local=track-42)` | — | `null` |
| 3 | `IdIdString` 构造解析 keyValues | 同上 | `makeLocation("rock")` | `null` |
| 4 | 文档装配、序列化、分发 | `getScheme().toUtf8()` + `0x00` | 不参与 | `null`（尚未算） |
| 5 | 某节点首次 `getGlobalId()` | 同上 | 同上 | 新 `GlobalId(id)`：前 4 字节 location、后 8 字节 MD5 |
| 6 | 再次 `getGlobalId()` | 同上 | 同上 | 直接复用，`getRawId()` 返回同一引用 |
| 7 | `toBucketId()` | 不参与 | 拼回前 4 字节 | 产出 `BucketId(58, rawBucketId)` |

最关键的是第 4 步到第 5 步之间那段窗口：文档已经被序列化、分发、装进内容节点，`globalId` 一直是 `null`。很多文档一辈子都停在这个状态——它们被按身份串查询、返回、删除，从没被分桶计算过。只有当一个操作真的需要哈希空间的位置（比如写入 bucket 数据库、跨节点归并），才会触发第 5 步。

第 5 步的 MD5 输入值得单独看：`id.toUtf8()` 用的是缓存的 `Utf8String`，它的内容与第 2 步解析出的结构化字段拼出来的字符串完全一致——`getSchemeSpecific()` 拼出 `artist:g=rock:`，加上 `id:` + `music:` + `track-42`，还原成原始串。所以 MD5 是对**规范化后的身份串**算的，而不是对调用方传进来的原始字符串对象算的；只要语义相同（`n=42` 写法不同但 location 相同），派生出的字节就一致。

### 两个并发调用同时触发首次计算

设想两个线程同时在第 5 步调 `getGlobalId()`，都看到 `globalId == null`，都执行 `new GlobalId(id)`。结果是两个 `GlobalId` 对象，各自含一份内容相同的 12 字节数组；两次赋值中后一次覆盖前一次。因为派生是纯函数，两个数组逐字节相同，所以任何线程拿到的 `getRawId()` 内容都正确——唯一损失是一次多余的 MD5。这是"无锁 + 不可变派生值"能成立的前提：计算必须是确定性的，且结果对象在使用中不被修改。

### 宽口径读回一个历史旧串

再走一条对照路径：磁盘上躺着一个旧串，其中含一个今天 `Text.isValidTextString` 会拒绝的控制字符（但不含 0x0）。读回时 `readDocumentId()` 把它读成 `Utf8String`，交给 `createFromSerialized` → `validateNoZeroBytes`：逐码点扫一遍，没有 0x0，放行；`parseAndCreate` 按冒号切分，结构完好，构造 `IdIdString`。整篇文档成功读回。如果这里误用了 `createIdString`，`validateTextString` 会在那个控制字符上抛"Contains illegal code point"，导致一条历史数据变成不可读——这正是宽口径存在的理由。

## 关键取舍

**懒缓存 vs 构造期计算。** 选懒缓存，省掉绝大多数从不分桶的文档的 MD5 开销；代价是 `getGlobalId()` 第一次调用有不可预测的延迟，且不是线程安全的（靠派生确定性兜底）。如果选构造期算好，行为更可预测、天然线程安全，但每篇文档都要付一次 MD5，哪怕它只被读一次就删掉。vespa 的负载里"文档被反复按 id 读写但从不分桶"很常见，所以懒缓存划算。

**身份串自带结构 vs 只存原始字符串。** `IdString`/`IdIdString` 把串拆成 scheme、namespace、type、keyValues、localId 五个部分，还要解析 `n=`/`g=`；代价是构造时的解析成本和一套复杂的语法规则。收益是 `getDocType()`、`getLocation()` 这些都能 O(1) 返回，不必每次重新切字符串；而且 location 可以显式指定，让喂数据方能控制桶分布。

**读写两条校验口径。** 严路径保证新写的 id 是干净文本，宽路径保证历史数据可读回。代价是同一个"合法性"概念有了两套标准，排障时要先弄清这条 id 是写进来的还是读出来的。收益是向前兼容——存储格式一旦落盘就不能因为校验规则收紧而失效。这是所有长期演进的存储系统都要面对的取舍：**读要宽容，写要严格**。

**缓存字段不参与身份语义。** `equals`/`hashCode`/`compareTo` 只认 `id`。收益是缓存状态不影响对象身份，浅拷贝安全；代价是 `getRawId()` 暴露可变数组，靠契约而非类型系统保证不被改。

## 边界与常见误解

**误解一：以为 `globalId` 在构造时就算了。** 不是。`private GlobalId globalId = null` 是显式初值，只有 `getGlobalId()` 首次调用才 `new GlobalId(id)` 写回。构造、序列化、比较、取文档类型全程不碰它。

**误解二：以为 `getGlobalId()` 每次返回新数组。** 不是。首次计算后写回字段，之后 `return globalId.getRawId()` 返回的是缓存里的同一个 `byte[]` 引用。这也是为什么 `GlobalId` 靠契约要求调用方不得修改它。

**误解三：以为构造和反序列化用同一套字符校验。** 不是。构造走 `IdString.createIdString` → `validateTextString`（拒绝所有非法码点并查长度上限），反序列化走 `createFromSerialized` → `validateNoZeroBytes`（只禁 0x0）。后者是为了让已存旧串能读回。

**误解四：以为宽口径等于不校验。** 不是。`createFromSerialized` 仍然要 `parseAndCreate`：scheme 缺失、namespace 为空、scheme 不是 `id`、keyValues 段过长，这些结构错误照样抛。放宽的只是"字符是不是合法文本"，不是"结构对不对"。

**误解五：以为 `DocumentId(String)` 里的长度检查是必要的。** 严格说是冗余的——`IdString.createIdString` 内部已经查过 `MAX_LENGTH`。`DocumentId` 再查一遍只是为了错误消息里带上具体长度数字（"of length N is longer than the max M"），方便排障。

**误解六：以为 `equals`/`hashCode` 依赖全局 id。** 不依赖。三者都只基于 `id`。所以算过全局 id 和没算过的两个对象，只要身份串相同就相等。

**误解七：以为 `toBucketId()` 用的是 64 位。** 不是。`new BucketId(58, rawBucketId)` 用的是 58 位——高 6 位留给 `BucketId` 的 used-bits 计数。传给 `BucketId` 的 `rawBucketId` 虽然是个 64 位 `long`，但构造时会被按 58 位解释。

**误解八：以为 `GlobalId.compareTo` 按字节全值比较。** 不是。它只比较每个字节的低 4 位（`0xF & raw[i]`），高半字节被忽略。这是源码里的实际写法，比较结果与直觉不符，但它是历史实现，不要当成 bug 自行"修正"理解。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `document/src/main/java/com/yahoo/document/DocumentId.java` | `DocumentId` | 两个字段、三个构造函数、身份语义三方法 |
| `document/src/main/java/com/yahoo/document/DocumentId.java` | `getGlobalId` | 懒计算并写回 `globalId` 缓存 |
| `document/src/main/java/com/yahoo/document/DocumentId.java` | `createFromSerialized` | 宽口径静态工厂，读回旧串 |
| `document/src/main/java/com/yahoo/document/GlobalId.java` | `GlobalId` | 12 字节全局 id 的拼装与 `toBucketId` |
| `document/src/main/java/com/yahoo/document/GlobalId.java` | `LENGTH` | 全局 id 固定 12 字节，与 C++ 侧对齐 |
| `document/src/main/java/com/yahoo/document/idstring/IdString.java` | `MAX_LENGTH` | 身份串长度上限 0x10000 |
| `document/src/main/java/com/yahoo/document/idstring/IdString.java` | `createIdString` | 严口径：长度 + 文本字符 + 语法校验 |
| `document/src/main/java/com/yahoo/document/idstring/IdString.java` | `validateNoZeroBytes` | 宽口径：只禁 0x0 字节 |
| `document/src/main/java/com/yahoo/document/idstring/IdIdString.java` | `makeLocation` | 从字符串 MD5 出 8 字节 location |
| `document/src/main/java/com/yahoo/document/serialization/VespaDocumentSerializer6.java` | `write` | 写身份串 UTF-8 加一个终止零字节 |
| `document/src/main/java/com/yahoo/document/serialization/VespaDocumentDeserializer6.java` | `readDocumentId` | 读零结尾串并走宽口径解析 |

## 参考

- [Vespa 官方文档：Document IDs](https://docs.vespa.ai/en/documents.html)：文档身份串的写法、`n=`/`g=` key/value 语法与 location 语义。
- [Vespa 源码仓库：document 模块](https://github.com/vespa-engine/vespa/tree/master/document)：`DocumentId` / `IdString` / `GlobalId` 与序列化器。
- [Vespa 官方文档：Proton 文档元数据](https://docs.vespa.ai/en/proton.html#document-metastore)：全局 id 在内容节点里如何映射到 lid。

## 与主核 / AI 的关系

主核把文档身份与内部物理位置分开存（对外稳定 id、对内紧凑 lid，经 gid→lid 映射），Vespa 用 `DocumentId` 的 `IdString` + 懒缓存 `GlobalId` 达到类似分离：对外是可读的身份串，对内是 12 字节哈希与 58 位桶键。三条工程启示：

1. **稳定对外 id 与派生内部 id 要分开存，且派生要懒。** 身份串总在，哈希只在分桶时算。给 agent 设计文档模型时，不要把"名字"和"位置"塞进同一个字段，否则改位置就得改名字。

2. **读宽容、写严格。** 构造用严校验、反序列化用宽校验，让历史上写入的旧数据永远可读。任何会被长期持久化的格式，读路径都要比写路径宽容一档，否则收紧规则会让老数据变成不可读。

3. **纯函数派生值可以无锁缓存。** `getGlobalId()` 没有锁，靠"同样输入永远算出同样字节"和"结果不可变"两个前提保证竞态无害。这类缓存适合 agent 系统里那些昂贵的确定性计算（哈希、嵌入摘要），但前提必须显式写进契约，否则某天有人让派生值依赖可变状态，竞态就会变成真 bug。

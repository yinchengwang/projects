---
project: vespa
feature: bucket-id-space
title: BucketId与BucketSpace：分桶键的位布局与命名空间
page_type: feature
schema_version: 2
refs:
  - path: document/src/main/java/com/yahoo/document/BucketId.java
    symbols: [BucketId, COUNT_BITS, getUsedBits, getId, withoutCountBits, getRawId, contains, usedMask]
  - path: document/src/main/java/com/yahoo/document/BucketIdFactory.java
    symbols: [BucketIdFactory, getBucketId, getGidContribution, locationMask, gidMask, initialCount, getLocationBitCount]
  - path: document/src/vespa/document/bucket/bucketid.h
    symbols: [BucketId, CountBits, maxNumBits, minNumBits, validUsedBits, getUsedBits, getId, stripUnused, bucketIdToKey]
  - path: document/src/vespa/document/bucket/bucketspace.h
    symbols: [BucketSpace, getId, valid, placeHolder, invalid, hash]
  - path: document/src/vespa/document/bucket/bucket.h
    symbols: [Bucket, getBucketSpace, getBucketId, hash]
  - path: document/src/vespa/document/bucket/fixed_bucket_spaces.h
    symbols: [FixedBucketSpaces, default_space, global_space, from_string, to_string, UnknownBucketSpaceException]
---

# BucketId与BucketSpace：分桶键的位布局与命名空间

## 先讲个场景

一篇文档写进 Vespa 内容集群之前，先要回答两个看似简单的问题：它属于哪个 bucket，以及这个 bucket 属于哪个"空间"。第一个问题的答案叫 `BucketId`，第二个叫 `BucketSpace`。代码里常见的误解是把这两件事混成一个概念——毕竟很多系统里"分片号"一个整数就够了。Vespa 偏偏用两个独立的东西：`BucketId` 是一个 64 位整数，最高 6 位记录"实际用了多少位"，剩下 58 位才是真正的桶标识；`BucketSpace` 又是一个独立的 64 位整数，用来把默认分布和全局分布分隔开。

设想你有一篇 id 为 `id:music:artist::track-42` 的文档。分发节点先把它变成 12 字节全局 id，再经 `BucketIdFactory.getBucketId` 拼出一个 `BucketId`。这个 64 位值的高 6 位写着 58（表示低 58 位有效），低 32 位来自文档 id 的 location，中间 26 位来自全局 id 的 MD5 派生。紧接着，同一个桶键还要和 `BucketSpace` 配对：默认空间用 `FixedBucketSpaces.default_space()`，全局空间用 `FixedBucketSpaces.global_space()`。两个空间里的同号 bucket 互不相干——一个是普通文档的家，一个是全局聚合数据的家。

为什么值得这么麻烦？因为 bucket 会分裂。一开始一个 bucket 用较少的位，文档多了就把它劈成两半：used-bits 加一，标识多一位。如果位数和标识挤在同一个整数字段里而没有显式计数，分裂之后就没法判断"这个更细的桶是不是属于原来那个粗桶"。把 used-bits 放在最高 6 位、其余放标识，`getUsedBits()` 一次右移就拿到计数，`contains()` 按位前缀一比就知道归属。这一页就把这套位布局、分裂的粒度变化，以及空间维度的隔离讲透。

<figure class="wiki-viz" data-viz="vespa-bucketid-bit-layout" data-kind="struct-layout" data-title="BucketId 的 64 位布局：6 位 used-bits 与 58 位标识"></figure>

## 一句话职责

`BucketId` 把"用了几位"和"桶标识位"塞进同一个 64 位整数：最高 6 位是 used-bits 计数（`COUNT_BITS = 6`），其余 58 位是标识；`BucketSpace` 是另一个独立的 64 位命名空间标识（0 表示非法、1 是默认空间、2 是全局空间）；两者配对成 `Bucket` 才是完整定位，空间维与桶键维互不干扰。

## 机制是什么

### 一个 64 位值同时装计数与标识

`BucketId` 的注释把布局写得很清楚：内部是 64 位表示，最高 6 位是一个 0 到 58 的数字，表示其余多少位在用；59 及以上非法。低 32 位是 location，可被文档 id 的 scheme 覆盖，当作第一层的排序依据；剩下的 28 位是从 MD5 派生的 GID 位，用来把同 location 的文档再分开。注意 32 + 26 + 6 = 64，但注释里说的是 28 位 GID——那是历史注释的粗略说法，实际工厂默认用 26 位 GID。

 Java 侧 `BucketId` 的构造函数 `BucketId(int usedBits, long id)` 是这个布局的直接实现：先 `long usedMask = ((long) usedBits) << (64 - COUNT_BITS)`，把计数挪到最高 6 位；再 `id <<= COUNT_BITS; id >>>= COUNT_BITS`，把传入值的高 6 位清掉；最后 `this.id = id | usedMask`。三步合起来，就是一个"计数在顶、标识在下"的干净布局。`getUsedBits()` 是 `(int) (id >>> (64 - COUNT_BITS))`，一次无符号右移就取回计数。

### 计数不是装饰，它决定标识的有效宽度

`used-bits` 不是元数据，它直接参与"哪些位算数"。`getId()` 先用 `notUsed = 64 - getUsedBits()` 造一个只保留低 used-bits 位的掩码 `usedMask`，再造一个保留最高 6 位的 `countMask`，然后 `return id & (usedMask | countMask)`。也就是说，返回值里除了计数位，只有低 used-bits 位被留下——其余高位即使有垃圾也被抹掉。`withoutCountBits()` 则是 `id & usedMask[getUsedBits()]`，连计数位也不要，只留纯标识。

静态块里预计算的 `usedMask` 数组长度是 59，下标 0 到 58，值依次是 0、1、3、7……即"低 n 位全 1"的掩码，n 正是下标。`getUsedBits()` 的右移恰好落在 0 到 58 区间，可以直接拿它当数组下标，不用再做边界检查。这是一个用空间换时间的小优化：掩码一次算好，后面每次 `withoutCountBits()` 只是一次数组查表加按位与。这里的 `usedMask` 与构造参数里的局部同名变量 `usedMask` 是两回事：前者是全类共享的表，后者只是把 usedBits 挪到高 6 位时用的临时值，读源码时不要混淆两个同名对象。

字符串构造 `BucketId(String serialized)` 是第三种入口：它只接受形如 `BucketId(0x…)` 的串，逐字符解析十六进制，解析完立刻检查 `getUsedBits() == 0`，为 0 就抛"no countbits are set"。这条路径让桶键可以跨进程以文本形式传递（日志、管理 API、测试快照），同时在入口处挡住"计数没设置"的坏值。`toString()` 是它的逆：`Long.toHexString(getId())` 前面补零到 16 位，包成 `BucketId(0x…)`。`compareTo` 则分两段比——先无符号右移 32 位比高半，相等再比低 32 位——和 `equals`（只比 `getId()`）的口径一致：未用位不参与身份。

### contains 是位前缀判定，不是数值大小比较

`contains(BucketId id)` 的逻辑只有三行：先 `if (id.getUsedBits() < getUsedBits()) return false`——更粗的桶不可能包含更细的桶；然后 `BucketId copy = new BucketId(getUsedBits(), id.getRawId())`，把对方按自己的位数截断；最后 `return copy.getId() == getId()`。这一步的语义是：如果对方在用位数较少时和本桶的标识完全相同，那它就是本桶的子桶。

C++ 侧 `document/src/vespa/document/bucket/bucketid.h` 里的 `contains` 实现一模一样：`BucketId copy(getUsedBits(), id.getRawId()); return (copy.getId() == getId());`。两边保持逐字一致，是因为 Java 容器侧和 C++ proton 核必须对"桶归属"有完全相同的判定，否则同一个 bucket 在两端会被判给不同的父桶。`stripUnused()` 是同一思想的另一面：它用 `BucketId(getUsedBits(), getId())` 造一个把未用位清零的版本，专门用来做这种"忽略未用位"的比较。

### BucketSpace 是完全独立的另一维

C++ `BucketSpace` 类只有一个私有字段 `Type _id`，其中 `using Type = uint64_t`。它提供 `getId()`、`valid()`（等价于 `_id != 0`）、`operator<`、`operator==`，以及给哈希容器用的 `struct hash`。两个特殊静态值：`invalid()` 返回 `BucketSpace(0)`，`placeHolder()` 返回 `BucketSpace(1)`。名字里的"placeHolder"是历史遗留——注释说它是在把 `BucketSpace` 接入 API 的过程中临时用的占位值。

`FixedBucketSpaces` 是把整数空间 id 映射到人可读名字的小仓库：`default_space()` 是 `BucketSpace(1)`，`global_space()` 是 `BucketSpace(2)`，`from_string("default")` / `from_string("global")` 做反向解析，其他名字抛 `UnknownBucketSpaceException`。源码里的 `static_assert` 把三者钉死：placeHolder 不等于 invalid，default 等于 placeHolder，global 不等于 default。这些断言是编译期的契约，说明空间 id 的取值不是随便定的，而是被遗留映射锁住了。

### 完整的 Bucket 是二元组，不是单个数

`Bucket` 类持有两个字段：`BucketSpace _bucketSpace` 和 `BucketId _bucketId`。它的 `operator<` 先比空间，空间相同再比桶号；`operator==` 要求两者都相等。`hash` 用 `std::hash_combine` 的公式把桶号哈希和空间哈希组合：`hash1 ^ (hash2 + 0x9e3779b9 + (hash1 << 6) + (hash1 >> 2))`。这套组合保证了不同空间里的同号 bucket 落在哈希表的不同位置——这正是"空间隔离"在数据结构层面的落点。

值得注意的是：Java 的 `BucketId` 类自己**不带**空间字段，`DocumentId` 到 `BucketId` 的转换（经 `GlobalId.toBucketId()` 或 `BucketIdFactory.getBucketId()`）只产出桶键。`BucketSpace` 的配对发生在 C++ 侧的消息与存储路径上。所以"一个桶在哪"要分两层回答：Java 容器算出桶键，C++ 核把它和空间拼成 `Bucket`。

<figure class="wiki-viz" data-viz="vespa-bucketid-used-bits-scale" data-kind="space-scale" data-title="used-bits 从 1 增长到 58 时桶划分粒度的变化"></figure>

## 数据结构长什么样

### Java BucketId 的字段与预计算表

```java
public class BucketId implements Comparable<BucketId> {
    public static final int COUNT_BITS = 6;
    private long id = 0;
    private final static long[] usedMask;

    static {
        usedMask = new long[59];
        long val = 0;
        for (int i = 0; i < usedMask.length; ++i) {
            usedMask[i] = val;
            val = (val << 1) | 1;
        }
    }
}
```

`COUNT_BITS = 6` 是硬编码常量，决定了 64 位里有 6 位给计数、58 位给标识。`usedMask` 是 `final static`，在类加载时一次性填好 59 个掩码。默认构造 `BucketId()` 得到 `id = 0`，注释明确说它表示无效桶 id——这也是为什么字符串反序列化构造里要检查 `getUsedBits() == 0` 并抛异常：计数为 0 的桶键没有意义。

### C++ BucketId 的布局常量与掩码表

C++ `bucketid.h` 用 `enum { CountBits = 6 }` 表达同一个常量，并派生出 `static constexpr uint32_t maxNumBits = (8 * sizeof(Type) - CountBits)`（即 58）与 `minNumBits = 1`。`validUsedBits(usedBits)` 判定 `usedBits >= 1 && usedBits <= 58`。私有静态数组 `_usedMasks` 和 `_stripMasks` 各 59 项，由 `initialize()` 在进程启动时通过 `fillUsedMasks` / `fillStripMasks` 填好；C++ 侧用文件作用域的 `Initialize _initializeUsedMasks` 对象在构造时自动调用，与 Java 的静态块是同一思路的两种语言写法。

C++ 还提供 Java 侧没有的辅助能力：`bucketIdToKey(Type id)` 把桶标识按位反转（`reverse` 用一组掩码做位交换再 `__builtin_bswap64`），只把最高位的计数留在原处，这样 B+树里相邻的桶会排在一起；`keyToBucketId` 是逆运算。`getBit(uint32_t n)` 可以按反向序号取某一位。这些都是给存储侧的 bucket 数据库做有序遍历用的，Java 容器侧不需要，所以不存在对应方法。序列化更直接：`operator<<` / `operator>>` 把整个 `_id` 当 64 位整数读写，没有任何压缩或变长编码。

### BucketSpace 与 Bucket 的字段排布

```cpp
class BucketSpace {
public:
    using Type = uint64_t;
    constexpr Type getId() const noexcept { return _id; }
    constexpr bool valid() const noexcept { return (_id != 0); }
    static constexpr BucketSpace placeHolder() noexcept { return BucketSpace(1); }
    static constexpr BucketSpace invalid() noexcept { return BucketSpace(0); }
private:
    Type _id;
};

class Bucket {
    BucketSpace _bucketSpace;
    BucketId    _bucketId;
};
```

`BucketSpace` 是只有 8 字节的轻量值类型，`Bucket` 是 16 字节（两个 64 位值）。它们都大量用 `constexpr` 和 `noexcept`，说明设计上把它们当不可变标量用，而不是带生命周期的实体。

### 一张布局总览表

| 字段 / 区间 | 所属类型 | 位宽 | 含义 |
|---|---|---|---|
| 位 63–58 | `BucketId` | 6 | used-bits 计数，0–58 有效 |
| 位 57–32 | `BucketId` | 26 | GID 派生位（工厂默认） |
| 位 31–0 | `BucketId` | 32 | location，可显式指定 |
| `_id` | `BucketSpace` | 64 | 空间标识，0 非法 / 1 默认 / 2 全局 |
| `_bucketSpace` + `_bucketId` | `Bucket` | 128 | 完整桶定位 |

因为 `BucketId` 与 `BucketSpace` 都是"值类型"——没有指针、没有虚函数、只有定长的整数字段——它们可以被整块拷进消息缓冲区、整块作为 `std::map` 的键、整块作为哈希表的键。`Bucket::hash` 先分别算出 `BucketId::hash()` 和 `BucketSpace::hash()`，再用 `hash_combine` 的经典公式 `hash1 ^ (hash2 + 0x9e3779b9 + (hash1 << 6) + (hash1 >> 2))` 混成一个 `size_t`。这个公式来自 boost 的 `hash_combine` 提案，好处是对两个输入都敏感：只变空间或只变桶号，混出来的值都会大不一样。C++ 侧 `BucketId::hash` 用的是 `xxhash::xxh3_64(bucketId.getId())`，注意它喂进去的是 `getId()`（已截掉未用位），不是 `getRawId()`——所以"标识相同但 used-bits 不同"的两个桶键哈希值相同，这与 `operator==` 只比 `getId()` 的口径一致。

Java 侧的选择略有不同：`BucketId.hashCode()` 直接返回 `(int) id`，把 64 位砍成 32 位。`equals()` 也比 `getId()`，所以哈希值和相等判定在这里并不完全自洽——两个相等的对象（`getId()` 相同但高 6 位计数不同）会有不同的哈希码。这在 Java 的 `HashMap` 契约下是个隐患，但因为实际使用中同一批桶键的计数都来自同一个工厂、高度一致，这个边界很少被触发。读源码时要知道这是实现现状，不要当成理想范例去模仿。

<figure class="wiki-viz" data-viz="vespa-bucketspace-id-matrix" data-kind="matrix-grid" data-title="BucketSpace 与 BucketId 两维组成的归属矩阵"></figure>

## 怎么实现的

### 第一步：工厂把文档身份拼成初始桶键

`BucketIdFactory` 有三个可配置量：`locationBits`、`gidBits`、`countBits`，默认构造是 `(32, 26, 6)`。构造函数里算出三样东西：`initialCount = 58L << (64 - countBits)`，即把 58 这个初始 used-bits 挪到最高 6 位；`locationMask` 是低 `locationBits` 位全 1；`gidMask` 是把"去掉 location 位和 count 位之后的那段"挪到正确位置后的掩码。源码注释强调：正因为这些位数可配置，桶 id 不能凭空生成，必须由工厂造。

`getBucketId(DocumentId doc)` 先拿 `doc.getScheme().getLocation()` 得到 location，再拿 `doc.getGlobalId()` 得到 12 字节全局 id。`getGidContribution(byte[] gid)` 把 `gid[4..11]` 这 8 字节按反向顺序拼成一个 64 位整数（注意源码用 `gid[15 - i]`，i 从 4 到 11，也就是取数组第 11 到第 4 字节），然后和 `gidMask` 相与。最后 `new BucketId(64 - BucketId.COUNT_BITS, initialCount | (gidMask & gidContribution) | (locationMask & location))`——58 位 used-bits、location 在低 32 位、GID 位在中间 26 位。

C++ `BucketIdFactory.getBucketId` 做的是同一件事，但用 `memcpy(&gid, id.getGlobalId().get() + 4, sizeof(gid))` 一次拷出 8 字节，省掉 Java 的循环。两边都从全局 id 的第 4 字节开始取，正好对应 `GlobalId` 前 4 字节是 location、后 8 字节是 MD5 的布局。这再次说明"身份串 → 全局 id → 桶键"是一条跨语言的硬契约。

### 第二步：分裂就是加大 used-bits

一个桶用 58 位标识时，所有文档按完整的 location+GID 散开。若某个桶太热，系统把它"分裂"成两个：used-bits 从 58 加大（在更细的配置下，从更小的初值往上加），标识多出一位，原本一个桶的文档按这一位分成两半。因为计数就在最高 6 位，`setUsedBits(uint32_t used)` 只需四步：`usedCount <<= availBits`（availBits = 58），`_id <<= CountBits; _id >>= CountBits`（清掉旧计数），`_id |= usedCount`。位布局让"改计数"变成一次纯位运算，不用动标识本身。

`validUsedBits` 把上限钉在 58，下限钉在 1。上限来自 64 - 6，没法再大；下限 1 的注释指向"见上文"，意思是 0 位标识没有区分能力。Java 侧的字符串构造专门检查 `getUsedBits() == 0` 并抛异常，C++ 侧用 `valid()` 做同样的检查，只是方式不同。

### 第三步：contains 用"截断再比"实现前缀包含

`contains(BucketId id)` 的精妙处在 `new BucketId(getUsedBits(), id.getRawId())`：这个构造会把对方的高 6 位替换为自己的 used-bits，同时把第 6 位以上的标识位清零。于是"对方的前 used-bits 位是否等于我的标识"这个问题，被归约成"截断后的 `getId()` 是否等于我的 `getId()`"。如果对方用的位比我少，第一步就返回 false——一个粗桶不可能是细桶的子桶。

这个判定不依赖数值大小，只依赖位前缀。这也是为什么 C++ 侧要把桶号按位反转再做数据库键：反转后，共享前缀的桶在数值上相邻，范围查询可以一次扫完一个子树。`bucketIdToKey` 里 `usedCountLSB = id >> maxNumBits` 把计数挪到最低 6 位，其余位反转，正是为了这个目的。

### 第四步：空间维靠 Bucket 二元组落地

`Bucket` 的构造 `Bucket(BucketSpace bucketSpace, BucketId bucketId)` 只是把两个值存进字段，没有任何校验。`valid()` 概念只存在于 `BucketSpace` 一侧，`BucketId` 自己用 `getUsedBits()` 是否为 0 判无效。真正把空间维用起来的是比较与哈希：`operator<` 先比空间再比桶号，`hash` 把两维组合。于是 `std::map<Bucket, …>` 和 `std::unordered_map<Bucket, …>` 都能天然按空间分组——默认空间和全局空间的同号桶在容器里是两个不同键。

`FixedBucketSpaces.from_string` / `to_string` 是配置到运行时的桥：部署配置文件里写 "default" 或 "global"，解析时变成 `BucketSpace(1)` / `BucketSpace(2)`；反过来打日志时变回名字。任何别的名字都会抛 `UnknownBucketSpaceException`，源码注释把这个行为的后置条件写得很清楚：返回的 space 只有在名字恰好是那两个之一时 `valid()` 才为真。

### 第五步：C++ 与 Java 双实现必须同步

`BucketId` 的位布局在 Java `document` 模块和 C++ `document` 模块各有一份，`COUNT_BITS` / `CountBits` 都是 6，`maxNumBits` / 数组长度都是 58/59，`contains` 的实现逐字相同。这种"双实现"不是重复，而是跨端契约：Java 容器负责计算并下发，C++ 内容节点负责存储与查询，两端对同一个 64 位值的解释必须一致，否则 feeding 时的桶归属和查询时的桶归属会错位。`GlobalId.LENGTH = 12` 的注释也强调过要与 C++ 侧对齐，是同一类约束。

## 一次操作里数据怎么变

拿文档 `id:music:artist::track-42` 从身份串走到一个完整 `Bucket`，看每一阶段两个维度各自的状态：

| 步 | 动作 | `BucketId.id` 的变化 | `BucketSpace` |
|---|---|---|---|
| 0 | 文档身份串解析 | — | 尚未涉及 |
| 1 | `getGlobalId()` 算出 12 字节 | 还没生成 | 尚未涉及 |
| 2 | `BucketIdFactory.getBucketId` | 拼出 `initialCount | gidContribution | location` | 尚未涉及 |
| 3 | `BucketId(58, raw)` 构造 | 高 6 位写 58、低 58 位写标识 | 尚未涉及 |
| 4 | 分发节点决定空间 | 不变 | `default_space()` = `BucketSpace(1)` |
| 5 | 组成 `Bucket` | 作为 `_bucketId` 存入 | 作为 `_bucketSpace` 存入 |
| 6 | 桶太热触发分裂 | `setUsedBits(59)`（若配置允许） | 不变 |
| 7 | `contains` 判定子桶 | 按位前缀比较 | 先比空间是否相同 |

关键在于第 2 步到第 4 步：`BucketId` 先算出桶键，这时它还不带空间信息；空间是分发节点根据文档类型或部署配置另加的一维。第 6 步的分裂只动 `BucketId` 的计数字段，不碰 `BucketSpace`——这说明两个维度的生命周期是解耦的：桶键会因数据量变化而分裂，空间归属在部署期就定了。

把第 2 步的位拼装再拆细一点看：`initialCount` 是 `58L << 58`，也就是把十进制 58（二进制 111010）放到最高 6 位；`location` 的低 32 位来自文档 id 的 `n=` 参数或 `makeLocation` 派生；`gidContribution` 是 MD5 后 8 字节按反向序拼出的 64 位值，与 `gidMask` 相与后只留中间 26 位。三块各占各的位段，用一次按位或合成 64 位——没有任何算术进位会把一段的值带到另一段，这正是掩码分区的好处。之后 `BucketId(58, raw)` 的构造会把 raw 的高 6 位清掉再写回 58，等于给拼好的值盖上一个"确认章"：这一刻起，它才是一个合法的、自描述位宽的桶键。

第 7 步的 `contains` 判定还依赖一个隐含前提：调用双方的 `getUsedBits()` 都在 1 到 58 的合法区间。若某个桶键来自反序列化且未检查合法性，一个计数为 0 或 60 的值会让 `new BucketId(getUsedBits(), …)` 的掩码查表越界。这条防线在 Java 侧靠字符串构造的检查、在 C++ 侧靠 `valid()`，上层拿到桶键后通常不会再重复校验——所以入口处的检查不是可省的装饰，而是整个前缀判定能安全运行的前提。

再看一个对照场景：全局空间里也有一个 `getId()` 等于 `0x…1234` 的桶。它在 `Bucket` 的 `operator<` 里排在默认空间的所有桶之后（因为 `BucketSpace(2) > BucketSpace(1)`），在哈希容器里落在完全不同的桶位。即便两个桶的 64 位标识一模一样，`Bucket::operator==` 也会返回 false。这就是"同号不同空间互不相干"的物理实现。

## 关键取舍

**把计数塞进同一个整数，而不是用结构体存两个字段。** 好处是 `BucketId` 可以直接当 `uint64_t` 序列化、比较、哈希，存储侧的 B+树键和消息协议不用为一个桶多带一个字段；代价是最高 6 位不能再当标识用，有效位从 64 降到 58，且每次取标识都要掩码。对需要存几亿个桶键的系统，这 8 字节的节省和一次按位与的代价是划算的。

**used-bits 上限 58 而非 64。** 6 位计数能表示 0 到 63，但源码把有效范围限制在 1 到 58。原因是 64 位已经被计数占了 6 位，剩下只有 58 位可用；59 以上的计数值虽然能塞进 6 位，却没有对应的标识位，属于非法状态。用 `validUsedBits` 显式挡住，比让上层拿到一个"计数 60 但只有 58 位标识"的怪值要安全。

**空间维独立成一个 64 位值，而不是复用桶键的高位。** 好处是两个空间可以用同一套 `BucketId` 生成逻辑，不必为全局分布重新算一遍哈希；而且空间 id 的取值（0/1/2）被 `static_assert` 钉死，遗留映射不会漂移。代价是每个 `Bucket` 多 8 字节，且所有比较和哈希都要多处理一维。Vespa 显然认为"隔离的正确性"比 8 字节更值钱。

**Java 与 C++ 各写一份相同逻辑。** 代价是两处代码要同步维护，任何一边改了位布局都会造成跨端不一致；收益是 Java 容器侧和 C++ 核侧各自独立演进，不必共享一个跨语言的公共库。`contains` 的逐字相同、`LENGTH = 12` 的注释、`static_assert` 的空间值锁定，都是为这个"双实现契约"加的护栏。

## 边界与常见误解

**误解一：以为 `getUsedBits()` 返回的是桶的个数。** 不是。它返回的是"用了多少位标识"，取值 1 到 58，是一个位宽而不是数量。

**误解二：以为 `BucketId(0x…)` 里的高 6 位可以随便填。** 不行。字符串构造会检查 `getUsedBits() == 0` 并抛 `IllegalArgumentException`，C++ 侧 `validUsedBits` 还额外把上限卡在 58。高 6 位填 59 以上在 Java 字符串构造里不会立刻报错，但 `valid()` 会判它非法，后续按 59 位掩码访问数组会越界。

**误解三：以为 `getId()` 会保留传入值的所有 64 位。** 不会。它用 `usedMask | countMask` 掩码，只保留最高 6 位和低 used-bits 位，中间那些"未用位"被清零。这正是 `stripUnused()` 能用于前缀比较的前提。

**误解四：以为 `contains()` 比较的是两个 64 位整数的大小。** 不是。它先比 used-bits（对方更少直接返回 false），再把对方截断到自己的位数后比 `getId()`。这是一个位前缀判定，与数值大小无关。

**误解五：以为 `BucketSpace(0)` 是一个正常空间。** 不是。`invalid()` 返回 0，`valid()` 要求 `_id != 0`。默认空间是 1，全局空间是 2，0 专门留给"尚未初始化/非法"的语义。

**误解六：以为 Java 的 `BucketId` 自带空间字段。** 不带。Java 侧 `BucketId` 只有 `private long id`，空间配对在 C++ 的 `Bucket` 二元组里完成。这是跨端职责划分，不是遗漏。

**误解七：以为 `gidMask` 是从全局 id 的某一段直接抄过来的。** 不是。`getGidContribution` 先按反向字节序把 `gid[4..11]` 拼成 64 位，再和工厂预计算的 `gidMask` 相与，只保留中间 26 位。location 和 GID 各有自己的掩码，互不覆盖。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `document/src/main/java/com/yahoo/document/BucketId.java` | `COUNT_BITS` / `getUsedBits` | 高 6 位计数与一次右移取值 |
| `document/src/main/java/com/yahoo/document/BucketId.java` | `getId` / `withoutCountBits` | 按 used-bits 掩码截掉未用位 |
| `document/src/main/java/com/yahoo/document/BucketId.java` | `contains` | 截断后比较的位前缀包含 |
| `document/src/main/java/com/yahoo/document/BucketIdFactory.java` | `getBucketId` / `getGidContribution` | location 与 GID 位的拼装 |
| `document/src/vespa/document/bucket/bucketid.h` | `maxNumBits` / `validUsedBits` | C++ 侧 58 位上限与合法性 |
| `document/src/vespa/document/bucket/bucketid.h` | `bucketIdToKey` | 位反转让相关桶在数据库里相邻 |
| `document/src/vespa/document/bucket/bucketspace.h` | `BucketSpace` | 独立 64 位空间标识与 `hash` |
| `document/src/vespa/document/bucket/bucket.h` | `Bucket` | 空间与桶号的二元组比较和哈希 |
| `document/src/vespa/document/bucket/fixed_bucket_spaces.h` | `FixedBucketSpaces` | 默认/全局空间的名字映射 |

## 参考

- [Vespa 官方文档：bucket 与分布](https://docs.vespa.ai/en/reference/buckets.html)：bucket 分裂、分布位与内容节点归属的运维视角。
- [Vespa 源码：document/bucket 目录](https://github.com/vespa-engine/vespa/tree/master/document/src/vespa/document/bucket)：`BucketId` / `BucketSpace` / `Bucket` 的 C++ 定义。
- [Vespa 官方文档：Proton 引擎与 bucket 数据库](https://docs.vespa.ai/en/proton.html)：bucket 在内容节点里如何落盘与迁移。

## 与主核 / AI 的关系

主核（多模态数据库内核）用 shard id 表示数据归属，Vespa 用 `Bucket` 二元组表达同样的意图，但有两点额外启示：

1. **一个定位键里可以同时装"粒度"和"值"。** `BucketId` 把 used-bits 放在最高 6 位，让粒度成为键的一部分，分裂只需改一个字段。给 agent 设计可分裂的分片键时，把"当前深度"编码进键本身，比另存一个深度字段再到处传要省心得多。

2. **隔离维度要独立于标识维度。** `BucketSpace` 和 `BucketId` 各自独立生成、独立演进，最后在 `Bucket` 里配对。任何多租户或多域系统都该这么切：租户 id 不要混进业务主键，否则换租户就得换主键。

3. **跨端共享的位布局要靠断言和双实现守住。** `COUNT_BITS`/`CountBits` 都是 6、`contains` 逐字相同、`static_assert` 钉死空间值——这些不是冗余，而是分布式系统里"同一份数据两种解释"的防线。agent 系统里若客户端和服务端各算一次哈希，也该把这类常量与判定做成显式契约并加编译期检查。

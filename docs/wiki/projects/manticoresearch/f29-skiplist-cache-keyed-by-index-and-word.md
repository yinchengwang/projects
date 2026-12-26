---
project: manticoresearch
feature: skiplist-cache-keyed-by-index-and-word
title: "跳表缓存的两段式键：索引用 CRC32 打底、词号接着算；一个全局单例加五个空转包装，以及按索引清除的谓词删除"
page_type: feature
schema_version: 2
refs:
  - path: src/skip_cache.cpp
    symbols: [SkipCacheUtil_t, GetHash, Equal, GetSize, Reset, SkipCache_c, ClearByIndexId, ClearAll, Init, Done, Get, m_pSkipCache, InitSkipCache, ShutdownSkipCache]
---

# 跳表缓存的两段式键：索引用 CRC32 打底、词号接着算；一个全局单例加五个空转包装，以及按索引清除的谓词删除

## 先讲个场景

倒排链表的跳表（skiplist）是从磁盘上按块读出来的：给定一个词项，读它的跳表数据、解压成可用于跳跃的结构，这一步不便宜。而同一次查询里同一个词项可能被反复用到——于是需要一个缓存，键是「哪个索引的哪个词」。

问题在于键有两段：索引 id（64 位）与词号（同样的宽整型）。哈希要把两段合成一个 `DWORD`，而且要避免「把两个 32 位值异或一下」这种会让相邻组合撞车的做法。另一个问题是缓存的生命周期：它必须是一个全局单例，因为它服务所有索引与所有查询线程；而**删索引时要能只清掉那个索引的条目**。


还有一个场景决定了很多实现细节：跳表缓存的数据量不确定。某个词的倒排可能只有几条文档（跳表几字节），也可能有几百万条（跳表几十 KB）。于是「按条目数限流」和「按字节数限流」会给出很不一样的淘汰行为。
## 一句话职责

`skip_cache.cpp` 定义跳表缓存的键、它的哈希与等值、值的尺寸与释放，然后把这一切接到一个 `LRUCache_T` 上形成 `SkipCache_c`，最后提供一组自由的静态函数（`InitSkipCache` / `ShutdownSkipCache` / 以及 `SkipCache::` 命名空间下的五个操作）——这五个操作**在缓存未启用时全部安静地返回**。

## 机制是什么

### 哈希是「接着算」，不是「拼起来再算」

`SkipCacheUtil_t::GetHash` 只有两行：

```
DWORD uCRC32 = sphCRC32 ( &tKey.m_iIndexId, sizeof ( tKey.m_iIndexId ) );
return sphCRC32 ( &tKey.m_tWordId, sizeof ( tKey.m_tWordId ), uCRC32 );
```

第一步把 `m_iIndexId` 单独的字节算成 CRC32；第二步**把它当作初始值**，再算 `m_tWordId` 的字节。第二个参数是长度、第三个是「带上一次的结果」。

这就是 CRC32 的**可续算**性质：`crc(a) `然后 `crc(b, crc(a))` 等于 `crc(a||b)`。于是合成哈希不需要先拼一个 16 字节的缓冲，也不需要再做一次混合——**两段直接串起来算**。

对比常见的「异或」做法：`a ^ b` 会让 `(1, 2)` 与 `(2, 1)` 撞成同一个哈希，且 `(x, x)` 恒为 0。CRC32 续算则不会——它带着前一段的全 32 位状态进入下一段。

`Equal` 是 `a == b`，而 `operator==` 在文件开头定义：比 `m_iIndexId` 与 `m_tWordId` 两段。**哈希只用一次 CRC 续算，等值则逐段比**——两者对键的两个分量都是「都要用到」的。

<figure class="wiki-viz" data-viz="manticore-f29-skipcache-key-hash" data-kind="flow-chart" data-title="两段键的两步 CRC32 续算"></figure>

### 值的尺寸与释放写在同一处

`GetSize(SkipData_t* pValue)` 返回 `pValue ? pValue->m_dSkiplist.GetLengthBytes() : 0`——缓存按**跳表数据的字节数**计费，不是按对象大小。`Reset(SkipData_t*& pValue)` 是 `SafeDelete ( pValue )`——把引用传进去并置空。

**尺寸与释放成对放在同一个工具结构里**，因为它们必须一致：若尺寸按字节算而释放时只释放对象外壳，缓存的容量账就会与实际占用脱节；`SafeDelete` 把指针置空，防止同一个值被两次计入。

`GetSize` 对空指针返回 0——那就是「这个条目占 0 字节」。这让「插入一个空值」在容量账上是免费的，但也意味着**空值不会被容量挤出去**，只能被 LRU 的条目数上限淘汰。


两个缓存动作——「找到就复用」与「找不到就建」——合起来决定了跳表只有一次解压代价。这在一次查询里对同一个词项反复扫描的场景下差别很大：`(a OR b) AND (a OR c)` 这样的表达式里 `a` 会被扫多遍，缓存的第二次命中直接省掉一次块读加解压。

把三件事排在一起看：键的分段、哈希的续算、值的字节计费。三者服务同一个目标——**让「这次和上次是不是同一个词的跳表」这个判断既便宜又准确**。
## 数据结构长什么样

### 键两段、值一指针、工具四函数

| 成员 | 形态 | 作用 |
|---|---|---|
| `SkipCacheKey_t::m_iIndexId` | `int64_t` | 索引标识 |
| `SkipCacheKey_t::m_tWordId` | 宽整型 | 词标识 |
| `SkipCacheUtil_t::GetHash` | `static DWORD(SkipCacheKey_t)` | 两步 CRC32 续算 |
| `SkipCacheUtil_t::Equal` | `static bool(a, b)` | 转调 `operator==` |
| `SkipCacheUtil_t::GetSize` | `static DWORD(SkipData_t*)` | 跳表字节数，空值为 0 |
| `SkipCacheUtil_t::Reset` | `static void(SkipData_t*&)` | `SafeDelete` 并置空 |
| `SkipCache_c::m_pSkipCache` | `static SkipCache_c*` | 全局唯一实例 |

`SkipCache_c` 继承 `LRUCache_T<SkipCacheKey_t, SkipData_t*, SkipCacheUtil_t>`，并用 `using BASE::BASE` 把基类构造引入自己的作用域——**于是它不需要自己写构造函数**，`new SkipCache_c(iCacheSize)` 直接调到基类那个接受容量的构造。

它只额外加了两个方法：`ClearByIndexId(iIndexId)` 与 `ClearAll()`，都调基类的 `Delete(谓词)`。**这是「缓存框架提供谓词删除、业务侧只表达谓词」的形态**：框架不必知道什么是索引 id。

<figure class="wiki-viz" data-viz="manticore-f29-skipcache-shape" data-kind="layer-graph" data-title="键值工具与 LRU 基类的接法"></figure>


`SkipData_t` 本身只被当成「一个指针」看待：缓存不知道它的内部结构，只通过工具结构问两个问题——占多少字节、怎么释放。**把这两件事抽成静态函数而不是放在值的类型上**，让缓存框架与业务类型彻底解耦：换一种值类型只需要换工具结构的实现。

`LRUCache_T` 的模板参数顺序是「键、值、工具」，工具结构里四个静态函数名被约定死。这条约定是隐式的——源码里没有接口声明它们，只有 `LRUCache_T` 的模板去调。于是**加一个新的缓存类型，必须猜对函数签名**，这是一处典型的「靠约定而非契约」的接法。

### 为什么键用两段而不是一个 64 位值

理论上可以把 `m_iIndexId` 与 `m_tWordId` 拼成一个 128 位整数——但那要求两者都恰好 64 位且不浪费。更实用的是保留两个独立字段：它们**语义上就是两件事**，比较时逐段比、哈希时分两段算，都不需要额外的编码约定。

代价是键结构比单个整数大；收益是调试时一眼能看出是哪个索引的哪个词。这条取舍在缓存这种「出问题就要查」的组件里通常是值得的。

另一个细节：`GetHash` 返回 `DWORD`（32 位）而键的两段都是更宽的类型。于是哈希空间只有 32 位——**哈希碰撞是必然的**，但碰撞不等于误命中，因为 `Equal` 还在握手。哈希只负责把条目摊到桶里，等值负责最终判定。

`SkipCache_c` 继承基类但**没有覆写任何虚方法**——它只加两个清除方法。于是「缓存行为」完全由基类决定：淘汰顺序、命中后是否提升、容量超限时淘汰几条，都在 `LRUCache_T` 里。这也解释了为什么它叫 `SkipCache_c` 而不是「跳表优先队列」之类的名字：它就是一个通用 LRU，只是键值类型特殊。
## 怎么实现的

### 一个全局单例，懒建、可缺席

`Init(iCacheSize)` 只有两行：`assert ( !m_pSkipCache )` 之后 `if ( iCacheSize > 0 ) m_pSkipCache = new SkipCache_c ( iCacheSize )`。

**容量为 0 或负数时不建实例**——于是「缓存被禁用」这件事不是靠一个布尔标志，而是靠**指针为 null**。这条选择让后面五个包装函数全部只需判空一次。

`Done()` 是 `SafeDelete ( m_pSkipCache )`，把静态指针置回 null。于是 `Shutdown` 之后再次 `Init` 是合法的——但 `Init` 里的 `assert(!m_pSkipCache)` 会在**重复初始化**时触发。也就是说「可缺席」但不「可重入」。

### 五个包装函数：判空之后转调

`SkipCache::Find` / `Add` / `Release` / `ClearByIndexId` / `ClearAll` 五个自由函数形状完全一致：取 `SkipCache_c::Get()`，非空就转调，空就返回「什么都没发生」。

`Find` 与 `Add` 在未启用时返回 `false`——**于是「缓存未启用」与「未命中」在返回值上不可区分**。调用方因此必须自己处理未命中，而不能指望缓存告诉他「我没在工作」。

`Release` 与两个 `Clear` 是 `void`，未启用时就是什么都不做。

`SkipCache::Add(tKey, pData)` 的 `pData` 是裸指针 `SkipData_t*`——**所有权转移给缓存**。若 `Add` 在未启用时返回 `false`，调用方必须自己释放这个指针，否则就漏了。这是这组接口最容易出错的地方：**返回 `false` 不代表「数据没被接管」还是「被接管但插入失败」，得看缓存是否启用**。

<figure class="wiki-viz" data-viz="manticore-f29-skipcache-wrapper-passthrough" data-kind="state-diff" data-title="五个包装函数在未启用时的三种返回"></figure>

### 按索引清除是一个闭包谓词

`SkipCache_c::ClearByIndexId` 的实现是一行：

```
BASE::Delete ( [iIndexId] ( const SkipCacheKey_t & tKey ) { return tKey.m_iIndexId == iIndexId; } );
```

lambda 捕获 `iIndexId` 按值，返回「这一条是不是属于那个索引」。`ClearAll()` 则用 `[](const SkipCacheKey_t&) { return true; }`——**「全部清除」不是框架的特殊方法，而是「谓词恒真」这个退化情形**。这条写法让两种清除走同一条代码路径，也保证了「清除」在遍历与释放上的一致性。


两个自由函数 `InitSkipCache` 与 `ShutdownSkipCache` 只是转调静态方法，它们存在的原因是**给外部调用方一个不需要看见 `SkipCache_c` 这个名字的入口**。于是头文件里可以只暴露两个函数与一个命名空间，而不暴露缓存类的定义。
## 一次操作里数据怎么变

设缓存容量设为非零，索引 A 与 B 各有一个词项需要跳表。

第一次查询索引 A 的词 `w1`：`Find({A, w1}, pData)` 判空通过、转调基类 `Find`，未命中返回 `false`。调用方自己去读盘、解压出 `SkipData_t*`，调 `Add({A, w1}, pData)`——哈希算成 `crc(w1, crc(A))`，插入成功返回 `true`，`pData` 的所有权交给缓存，容量账上加 `m_dSkiplist.GetLengthBytes()`。

第二次查询同一个词：`Find` 命中，返回 `true` 与指针，**不再读盘**。LRU 把这条挪到最近使用端。

现在有人加了一个同名的词到索引 B：`Find({B, w1})` 用的是不同的哈希——因为第一段 CRC32 用的是 `B` 而不是 `A`。**两个索引的同名词项在缓存里是两个独立条目，不会互相命中**。

索引 A 被删除：业务侧调 `SkipCache::ClearByIndexId(A)`，非空则转调 `ClearByIndexId`，`Delete` 用谓词遍历所有条目，凡是 `m_iIndexId == A` 的都被 `Reset`（`SafeDelete` 并置空），容量账相应减少。索引 B 的条目一个都没动。

最后关停缓存：`ShutdownSkipCache()` → `Done()` → `SafeDelete(m_pSkipCache)`。此后任何 `Find` 都判空失败返回 `false`，`Add` 返回 `false`——**此时调用方若拿到 `false` 就必须自己释放 `pData`**，否则那块跳表数据就漏了。

再看一个容量账的细节：若某个词项的词条极短、`GetLengthBytes()` 只几字节，缓存可能容纳非常多条目——**LRU 的淘汰由容量与条目数双重约束，而单条占用可能远小于一个对象的固定开销**。这是按字节计费的固有偏差。


第六个场景是「命中但值已被清除」：某次查询拿到 `pData` 之后，另一个线程删了这个索引，`ClearByIndexId` 把条目连同值一起 `SafeDelete` 了。此时**手上有指针的调用方看到的是悬垂指针**——缓存的清除没有引用计数，也不通知持有者。这条限制由调用方保证：拿到指针后不能跨索引删除使用。

第七个场景与容量账有关：插入一个 `GetLengthBytes()` 很大的跳表时，容量可能立刻超限，LRU 会连续淘汰多条旧条目来腾位置。**一次 `Add` 可能引发多次淘汰**，而且被淘汰的值会被 `Reset` 释放——这意味着调用方传进去的指针若与某个被淘汰的条目恰好是同一块内存，就会双释放。这条风险由「一个值只被 `Add` 一次」这条隐含约定兜住。
## 关键取舍

- **键的两段用 CRC32 续算，不用异或。** 带全状态进入第二段，避免对称撞车；代价是必须依赖 CRC32 的可续算性质。
- **值的尺寸按跳表字节数、不按对象大小。** 容量账贴近真实内存；代价是忽略了对象外壳的固定开销。
- **未启用用空指针表达，不用布尔标志。** 五个包装只需判空一次；代价是 `Find`/`Add` 的 `false` 混淆了「未启用」与「未命中」。
- **清除用谓词删除。** 框架不必知道索引是什么；代价是每次都遍历全表，即使只想清一个索引。
- **`Init` 有 `assert(!m_pSkipCache)`。** 防重复初始化；代价是不能在没有 `Shutdown` 的情况下重配容量。


五条取舍都在回答同一个问题的不同侧面：**「缓存失败时怎么办」**。键的哈希要够散、容量账要贴近真实、未启用要有确定的返回、清除要能找到删除对象、以及初始化要有确定的边界。
## 边界与常见误解

- **`Add` 返回 `false` 时所有权没转移。** 缓存未启用或插入失败，调用方必须自己释放 `pData`。
- **`Find` 的 `false` 不区分「未启用」与「未命中」。** 两者在返回值上完全一样。
- **`ClearByIndexId` 遍历全表。** 谓词删除没有索引辅助，代价与条目总数成正比。
- **`Init(0)` 不建实例，但也不会报错。** 「容量为 0」就是「禁用缓存」。
- **空值的尺寸算 0。** 空指针占 0 字节，不会被容量挤出去，只能被条目数上限淘汰。

- **工具结构的四个静态函数没有接口声明。** 只有 `LRUCache_T` 的模板去调，加新缓存类型时必须自己对齐签名。
- **清除不通知持有者。** 拿到值指针的调用方若跨索引删除使用，会看到悬垂指针。
- **哈希只有 32 位，碰撞必然。** 碰撞由 `Equal` 兜住，不构成误命中。
- **一次 `Add` 可能触发多次淘汰。** 大跳表插入时容量超限会连淘汰多条，被淘汰值随即释放。
- **`SkipCache_c` 不覆写基类任何行为。** 淘汰顺序与容量策略全由 `LRUCache_T` 决定，它只额外加了两个清除方法。
- **一个值只应被 `Add` 一次。** 否则容量淘汰时的释放可能与另一条条目指向同一块内存而双释放。
## 源码落点

- [键的相等与哈希](/D:/opensource-repos/search/manticoresearch/src/skip_cache.cpp#L16-L30)：`operator==` 的两段比较、`GetHash` 的两步 CRC32 续算与 `sphCRC32` 的第三参数。
- [尺寸与释放](/D:/opensource-repos/search/manticoresearch/src/skip_cache.cpp#L32-L35)：`GetSize` 的空值返回 0、`Reset` 的引用参数与 `SafeDelete`。
- [缓存类与两处清除](/D:/opensource-repos/search/manticoresearch/src/skip_cache.cpp#L38-L50)：`LRUCache_T` 的模板参数、`using BASE::BASE`、两个 `Delete(谓词)` 的写法。
- [单例的建立与销毁](/D:/opensource-repos/search/manticoresearch/src/skip_cache.cpp#L52-L75)：静态指针、`assert(!m_pSkipCache)`、`iCacheSize > 0` 才建、`Done` 的 `SafeDelete`。
- [五个判空包装](/D:/opensource-repos/search/manticoresearch/src/skip_cache.cpp#L77-L115)：`InitSkipCache`/`ShutdownSkipCache` 两个自由函数、`SkipCache::` 下五个函数的三种未启用返回。

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)：`src/skip_cache.cpp` 与 `src/skip_cache.h`，本页所有符号的出处。
- [CRC 的可续算性质（zlib `crc32` 文档）](https://zlib.net/manual.html)：本页只用它确认「把上一段的结果作为初始值继续计算等价于拼接后计算」这一点。

## 与主核 / AI 的关系

这是「给一个框架缓存接上领域键」的最小实现：键的两段用可续算的校验和串起来、尺寸按真实载荷计费、未启用用空指针而非标志、清除用谓词而不是专用方法。需要记住的三条边界是——`Find` 与 `Add` 的 `false` 都无法区分「没启用」与「没成功」、`Add` 失败时指针没被接管、以及按索引清除要遍历全表。忽略第一条会把「缓存没开」误判成「这个词语料里没有」，从而在排查时走错方向。

---
project: postgres
feature: syscache
page_type: feature
schema_version: 2
refs:
  - path: src/backend/utils/cache/syscache.c
    symbols: [SearchSysCache, InitCatalogCache, ReleaseSysCache]
  - path: src/backend/utils/cache/catcache.c
    symbols: [SearchCatCache, InitCatCache]
---

# 系统缓存

<figure class="wiki-viz" data-viz="postgres-g02-syscache" data-kind="flow-chart" data-title="系统缓存 syscache"></figure>

## 一句话职责


syscache 是每个后端进程私有的 catalog 元组缓存；它按目录索引键查表，命中就返回缓存内的元组，避免每次读 `pg_class`、`pg_type` 这类高频系统表都真正扫描页面。

按索引键缓存系统目录行的进程内缓存：把 SysCache 枚举映射为 catcache，负责查表、装载、引用计数与按哈希值作废。

## 先讲个场景


做一次 `SELECT * FROM t`，规划器要打开表 `t`、知道它的列类型、找到 `pg_class` 里的那一行；解析一个函数调用又要查 `pg_proc`，类型转换要查 `pg_cast`……这些系统目录行在一条查询里可能会被读成百上千次，每次都用索引去堆里找是很大的浪费。PostgreSQL 的 `syscache` 就是干这个的：它是一个**进程内**的、按索引键查询系统目录行的缓存。

使用它的接口很直接：`SearchSysCache1(RELOID, ObjectIdGetDatum(oid))` 返回 `pg_class` 里那个 OID 对应的元组，`ReleaseSysCache` 还回去；`SearchSysCache` 的其它变体支持多列键、列表键。如果用 `search_path` 查名字，会用 `RELNAMENSP` 这类「(名字, 命名空间)」的键。

但它有几个和 MVCC 数据缓存不一样的特点，值得先记住：它**不共享**（每个 backend 各自维护一份内存条目），**不与快照绑定**（目录行是准静态的，靠失效消息而不是可见性判断来保持最新），而且**不实现复杂的缓存算法** —— 它只是给一组预声明的 `catcache`（每个对应一个目录关系、一个索引、固定数量的键列）提供了统一的入口。本页就沿着「一个查询怎么命中、未命中怎么读回来、何时作废」这条线索，讲清 syscache 与其底层 `catcache` 的工作方式。

## 数据结构长什么样


### `SysCache[]`：枚举到目录关系的映射

`syscache.h` 里有一个 `SysCacheIdentifier` 枚举（`RELOID`、`RELNAMENSP`、`ATTNAME`、`PROCOID`、…），每个值对应 `syscache.c` 里 `SysCache[]` 数组的一项。每一项记录这个缓存绑定的目录关系 OID、它使用的索引 OID、以及键的列数（1~4 列）。这一份「声明」是静态的：`InitCatalogCache` 会校验它，并在启动时按这些声明建立运行期的 `CatCache`。另外，初始化时还会把「syscache 涉及的关系 OID」与「syscache 用到的索引 OID」收集成两张排序数组（`SysCacheRelationOid`、`SysCacheSupportingRelOid`），供关系级失效消息做二分查找。

### `CatCache`：一个运行期的缓存对象

每个 `CatCache` 有 `cc_reloid`/`cc_indexoid`（它绑定的目录与索引）、`cc_nkeys`（键数）、`cc_keyno[]`（每个键对应索引里的第几列）、`cc_nbuckets`（桶数，2 的幂）与 `cc_bucket`（桶头数组，`dlist_head`）。还有一个 `cc_tupdesc`（缓存元组的行描述，用于构造/复制条目）和一个 `cc_lbucket`（列表查询用的桶，首次需要时才分配）。所有 `CatCache` 用 `cc_next`/`cc_prev` 挂在全局的 `CatCacheHeader` 链表上。

### `CatCTup`：一条缓存条目

`CatCTup` 里最要紧的是：`ct_hash`（键的哈希值）、键的值（内联存放，按 `cc_nkeys` 固定）、`ct_tup`/`ct_mintuple`（缓存的元组，反 toast 后复制到缓存内存里的副本）、`ct_refcount`（引用计数）、`ct_flags`（正条目 / 无效 / 正在构建）、以及链入桶表和 `CatCList` 的指针。**负条目**（`CCTUP_NEG`）是一种特殊的条目：它没有真实元组，只用来记录「以这个键查不到行」，以免同一次查询里反复去目录里空扫。

### `CatCList`：多行列表查询的结果缓存

当查询的键不是唯一键（比如按 `pg_index.indrelid` 查一个表的所有索引，或者按 `pg_attribute.attrelid` 查所有列），syscache 会返回一组元组而不是一个。这时底层的对象是 `CatCList`：`cc_nkeys` 相同的键被缓存成一个 `CatCList`，它是一组指向 `CatCTup` 的指针数组（`members[]`），按索引键排序的顺序存放。`CatCList` 里的每个成员被缓存「共享持有」（引用计数由列表负责），所以在列表有效期间成员不会被释放；本列表被失效时报废并释放其成员。查列表的函数是 `SearchSysCacheList`，它计算哈希后先找 `CatCache` 的 `cc_lbucket`（列表桶，第一次用时才分配），命中就返回一个 `CatCList` 引用，未命中则用索引扫出所有匹配行、建列表。

### `buckets` 与哈希、以及条目内联的键

`CatCTup` 里键值（一或多个 `Datum`，再加上类型的长度/是否传值）是**内联**在条目后面的，而不是另分配一块内存；`ct_hash` 存的是键的哈希。桶数在初始化时定为 2 的幂，桶内是双向链表 `dlist_head`（所以命中时把条目移到桶首只需 O(1)）。为什么桶数固定不变？因为 syscache 的条目数相对有限（目录行数量级），并且每个缓存需要多大桶在编译期就约定了。系统还提供 `InitCatCache` 时的 `nbuckets`（来自各目录声明），以及 `CatCacheInvalidate` 里遍历整个桶链的做法。

## 机制是什么



syscache 本身不实现缓存算法，它只是把 `syscache.h` 里的枚举 ID 映射到一组预先声明的 `catcache`：每个 catcache 绑定一个 catalog 关系 OID、一个索引 OID、固定数量的键列与初始桶数。`InitCatalogCache` 按枚举逐个 `InitCatCache`，同时把涉及的目录关系 OID 及其索引 OID 收集成两个有序数组，供后续失效判定做二分查找。

缓存内容是**本进程内存中的 `CatCTup`**，不是共享的，也不与 MVCC 快照绑定：`SearchCatCache` 命中时返回缓存副本并加引用计数，未命中时用目录索引做一次 `systable_beginscan` 把行读回并插入缓存，查不到则放入**负条目**以避免反复扫空。缓存条目只有在失效消息到达或重建缓存时才作废；缓存值本身不可被调用者修改。

本页只讲按索引键的命中、装载、引用计数与条目作废路径。失效消息如何产生、在 shared inval 队列里如何传输、以及各对象语义如何落到本地缓存，属于另一页；relcache 是另一套关系级缓存，也不在本文范围。

在「查」的层面，syscache 暴露的是 `SearchSysCache` 系列：单键到四键的定长版本（`SearchSysCache1..4`）、任意键数的 `SearchSysCache`、以及先建键再用键查询的 `SearchSysCachePrepare`/`SearchSysCache` 变体。它们都只是把枚举 ID 换成 `SysCache[cacheId]`，然后交给通用的 `SearchCatCache`。未命中时的装载同样统一：用这个缓存绑定的目录索引按模板 scan key 扫一次，把结果或「无结果」放进缓存。这种「所有目录缓存走同一条代码路径」的设计，让引用计数、ResourceOwner 登记、作废处理只需要写一遍。

在「查」的层面，syscache 暴露的是 `SearchSysCache` 系列：单键到四键的定长版本（`SearchSysCache1..4`）、任意键数的 `SearchSysCache`、以及先建键再用键查询的 `SearchSysCachePrepare`/`SearchSysCache` 变体。它们都只是把枚举 ID 换成 `SysCache[cacheId]`，然后交给通用的 `SearchCatCache`。未命中时的装载同样统一：用这个缓存绑定的目录索引按模板 scan key 扫一次，把结果或「无结果」放进缓存。这种「所有目录缓存走同一条代码路径」的设计，让引用计数、ResourceOwner 登记、作废处理只需要写一遍。

这种「按需装载 + 引用计数 + 失效消息」的组合，让 syscache 在正常情况下的典型路径变得极短：一次哈希、一次桶内比较、一次引用计数自增。只有当缓存里没有这个键时，才会真正打开目录、走一次索引扫描。系统启动早期或者 `cache` 尚未初始化时，`SearchCatCache` 会走一个更朴素的分支（直接扫描目录而不建条目），保证在初始化顺序靠前的代码里也能读目录。

## 怎么实现的



1. `InitCatalogCache` 是纯内存初始化：断言每个枚举的 reloid/indoid 已填、`nbuckets` 为 2 的幂，逐个 `InitCatCache`；再对 `SysCacheRelationOid` 与 `SysCacheSupportingRelOid`（目录关系 + 对应索引）排序去重，使关系级失效消息能以二分判断“这个 OID 是否影响 syscache”。源码还断言 syscache 绑定的关系不满足 `RelationInvalidatesSnapshotsOnly`。
2. `InitCatCache` 在 `CacheMemoryContext` 中分配 `CatCache`，按 cacheline 对齐并清零，分配 `nbuckets` 个 dlist 桶头，`cc_lbucket` 延迟到第一次列表查询才分配；记录 `cc_reloid`、`cc_indexoid`、`cc_nkeys`、`cc_keyno[]`，但**不打开关系**。每个新 cache 挂进全局 `CatCacheHeader` 的 slist 链，桶数不足时按倍增加倍 rehash。
3. `SearchSysCache`/`SearchSysCache1..4` 只是把 ID 换成 `SysCache[cacheId]` 并断言键数与调用形态匹配，然后转调 `SearchCatCache`；后者的 `SearchCatCacheInternal` 先用 `CatalogCacheComputeHashValue` 计算键哈希，取桶后遍历，跳过 `dead` 条目、先比哈希再逐键比较，命中就 `dlist_move_head` 把它移到桶首以加速后续热点访问。
4. 命中且为正条目时，先 `ResourceOwnerEnlarge` 再 `refcount++` 并 `ResourceOwnerRememberCatCacheRef`，然后返回元组指针；命中为负条目则直接返回 NULL 而不加引用。这一引用计数是调用方必须配对的：`ReleaseSysCache`/`ReleaseCatCache` 递减并撤销 ResourceOwner 记录，计数归零且条目已 dead 才真正摘除。
5. 未命中进入 `SearchCatCacheMiss`：`table_open` 目标 catalog，拷贝模板 scan key 并填入本次参数，用 `systable_beginscan`（是否可用索引由 `IndexScanOK` 决定）扫一行，交给 `CatalogCacheCreateEntry` 反 toast 后建条目。若建条目期间因 `AcceptInvalidationMessages` 导致该行已过期，函数丢弃本轮并**重新扫描**，以免返回过期条目。
6. 若扫描无结果：bootstrap 模式直接返回 NULL（此时失效机制尚未建立，负条目无人清理）；正常模式则建立键值正确、其余列为 null 的负条目，并把条目引用计数留为 0，不返回给调用方。
7. 条目作废由 `CatCacheInvalidate` 接收“哈希值”粒度的事件：先把这个 cache 的所有 `CatCList` 标记 dead 或摘除，再在对应桶内把哈希相同的正/负条目 dead 化或摘除，并标记正在构建中的条目。源码明确不按 TID 匹配，因为 `VACUUM FULL` 可能让事件排队后才处理的元组换了 TID；代价是可能因哈希碰撞误伤无关条目。

实现中的一个细节是 `CatalogCacheCreateEntry` 在复制目录元组时会先把它「反 toast」：`pg_class` 等目录的某些列（如 `reloptions`、`relpartbound`）可能被 toast，而缓存里要的是可直接读的值，所以建条目时用 `heap_copytuple` 复制并把外部存储的列解出来。这也解释了为什么调用者拿到的缓存元组**不能修改**：它属于缓存，所有进程共用同一份状态（尽管是每个进程各一份）。另外，当 `SearchCatCacheMiss` 建条目时若 `AcceptInvalidationMessages` 引起并发失效、导致刚读到的行其实已过期，会检测到并重扫 —— 这是防止「装进缓存的是过期值」的必要一环。

实现中的一个细节是 `CatalogCacheCreateEntry` 在复制目录元组时会先把它「反 toast」：`pg_class` 等目录的某些列（如 `reloptions`、`relpartbound`）可能被 toast，而缓存里要的是可直接读的值，所以建条目时用 `heap_copytuple` 复制并把外部存储的列解出来。这也解释了为什么调用者拿到的缓存元组**不能修改**：它属于缓存，所有进程共用同一份状态（尽管是每个进程各一份）。另外，当 `SearchCatCacheMiss` 建条目时若 `AcceptInvalidationMessages` 引起并发失效、导致刚读到的行其实已过期，会检测到并重扫 —— 这是防止「装进缓存的是过期值」的必要一环。

代码结构上，`catcache.c` 把「通用缓存机制」与「系统目录」解耦：它并不知道自己缓存的是哪个具体的目录，只通过 `CatCache` 里的 reloid/indexoid/keyno 和 `cc_tupdesc` 工作；`syscache.c` 则只是一张「编号 → 目录/索引」的静态表和一组薄包装。这让同一套机制也能被 `CatCList` 以及别的地方复用。初始化时对 `SysCacheRelationOid` 与 `SysCacheSupportingRelOid` 排序，是另一个值得注意的小设计：失效消息到达时，判断一个关系 OID 是否影响 syscache 只需二分查找，而不是遍历所有缓存。

## 一次操作里数据怎么变



以 `SearchSysCache1(RELOID, oid)` 查 `pg_class` 一行为例。

首先，键的值（一个 `Datum`，这里是 OID）被算成哈希值，对桶数取模后进入对应的桶链表。遍历时跳过 dead 条目，先比较哈希值，再调用该键的相等函数逐键比较。命中一个正条目：调用者拿到的引用计数加一（并且这个引用被登记到当前进程的 ResourceOwner 上，以便事务结束时自动释放），条目被移到桶首（便于下次更快命中），然后函数返回缓存的 `HeapTuple`。

未命中则进入 `SearchCatCacheMiss`。它先把目标目录打开（`table_open`），用缓存的扫描描述模板填上本次的键值，调 `systable_beginscan` 走目录的索引扫一行，得到的行经 `CatalogCacheCreateEntry` 反 toast 成元组副本放进内存；如果扫描不到任何行，正常模式下会建立一个负条目（记录这个键没有匹配），并直接返回 NULL。在扫描与建条目的过程中，如果收到失效消息导致这个条目已经过期，源码会把本轮结果丢弃并重新扫描，保证不返回过期的值。

当被缓存过的目录行更新或删除时，会产生失效消息。它们由本地进程在处理消息时（`AcceptInvalidationMessages`）转成对各个 `CatCache` 的通知。`CatCacheInvalidate` 收到的是一个「哈希值」而非「行位置」：它把该缓存的所有列表条目作废，再在对应桶里把哈希相同的条目标记为 dead，正在构建的条目也会被标记。被标记的条目若仍有引用计数，就先留在桶里等引用归零后真正摘除；此后对同一键的查询会重新未命中并去目录读最新行。

接着看**引用计数**在这条路径上如何变化。未命中并从目录读到行后，`CatalogCacheCreateEntry` 创建的条目有两种「持有者」：缓存本身持有一份（所以即使调用者释放了，条目仍在桶里等待下次命中），调用者持有一份（返回的元组指针对应的引用）。调用者用完调 `ReleaseSysCache`，引用减一，此刻若条目已被失效标记为 dead，就被真正摘掉并释放；否则留在桶里。如果调用者在事务中途报错退出，`ResourceOwner` 会替它释放所有登记的引用，避免条目永不过期地被「引用」着。

### 失效到达之后，同一次查询里再查会发生什么

假设某条语句在解析阶段查了一次 `pg_class` 的 `relcache` 行并把它留在 syscache 里；随后同一个事务里一条 `ALTER TABLE` 修改了这个目录行（通过 `CatalogTupleUpdate` 写堆并同步索引），并发出失效消息。当本地进程处理这条失效消息时，`CatCacheInvalidate` 会把对应哈希的条目标记为 dead。若之前那次查询返回的引用已经释放（引用计数为 0），条目会被立即从桶里摘掉；如果还被某个上层结构引用着，就先留在桶里等它释放。下一次同样的 `SearchSysCache1` 会先遍历桶、遇到 dead 条目就跳过，于是「未命中」，重新打开目录、走索引读出最新的行，并把新条目装进缓存。整个过程里调用者看到的接口不变，也无需知道缓存里发生了什么。

## 边界与常见误解


- **误解：syscache 是共享的。** 不是，它是每个进程各自维护的内存缓存；别的进程对目录的修改通过失效消息通知到本进程，而不是共享一份数据。
- **误解：命中 syscache 也要检查 MVCC 可见性。** 不检查。系统目录行是准静态的，缓存条目的时效靠失效消息保证；刚从目录读回时用的是当前的事务快照，但缓存以后就与快照无关。
- **误解：syscache 缓存所有目录查询。** 它只覆盖 `syscache.h` 里枚举的那类「按索引键」的查询，而且一个键对应一个固定索引；按非唯一键得到多行走的是 `CatCList`（列表缓存）。
- **误解：失效应该按行的物理位置（TID）精确匹配。** 源码刻意按哈希值匹配，因为 `VACUUM FULL` 一类的重写可能让事件排队后才处理的行换了 TID；代价是哈希碰撞时会误伤别的条目，但那些条目下次查询会重新装载。
- **边界**：失效消息怎样产生、如何在共享队列里传输、各对象语义（关系、类型、函数）怎样映射成具体的失效事件，属于缓存失效那一页；关系的整份元数据如何缓存是 relcache 的事，不是本页。

## 关键取舍

- 源码事实：`InitCatCache` 只分配结构、不打开目录关系，真正装载延迟到第一次查询。架构推论：进程启动只付结构分配成本，冷门 catcache 永不读目录；若在初始化阶段一次性打开并预读全部缓存，启动快路径的 I/O 与 relcache 递归风险都会上升。
- 源码事实：命中按哈希值比较，而失效也按哈希值而非 TID 匹配，源码注释说明这是为了避开 `VACUUM FULL` 后 TID 已变导致失效落空。架构推论：接受哈希碰撞带来的“误失效”，换取失效事件与物理位置解耦；改成按 TID 匹配会精确但可能在重写后失效不到目标，留下脏条目。
- 源码事实：负条目只在非 bootstrap 模式建立，且引用计数保持 0；`SearchCatCacheMiss` 在建条目期间若检测到过期会整轮重扫。架构推论：负缓存把“不存在”这一高频结果也变成 O(1) 命中，代价是必须有可靠失效来清理；重扫逻辑接受偶发重复扫描，以免把一个已经失效的副本返回给调用者。
- 源码事实：每个 `SearchCatCache` 命中都要 `refcount++` 并登记到 `CurrentResourceOwner`，`ReleaseSysCache` 必须配对。架构推论：用资源跟踪器兜住异常路径下的漏释放，代价是每次查找多一次 ResourceOwner 记账；若不做引用计数，失效时就无法安全摘除仍被调用者持有的条目。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/utils/cache/syscache.c` | `InitCatalogCache` | 按枚举建立全部 catcache，并把目录/索引 OID 汇总成可二分查找的集合。 |
| `src/backend/utils/cache/syscache.c` | `SearchSysCache` | 把 syscache ID 解析成 `CatCache`，校验键数后转调通用查找。 |
| `src/backend/utils/cache/syscache.c` | `ReleaseSysCache` | 递减条目引用计数并撤销 ResourceOwner 记账，使条目可被安全回收。 |
| `src/backend/utils/cache/catcache.c` | `InitCatCache` | 分配缓存结构、桶头与键列定义，延迟关系打开与列表桶分配。 |
| `src/backend/utils/cache/catcache.c` | `SearchCatCache` | 哈希定位与桶内比较的命中路径，未命中转交目录扫描与条目建立。 |

- `src/backend/utils/cache/syscache.c`：`InitCatalogCache`、`SearchSysCache`、`SearchSysCache1`…、`ReleaseSysCache`。
- `src/backend/utils/cache/catcache.c`：`InitCatCache`、`SearchCatCache`、`SearchCatCacheInternal`、`SearchCatCacheMiss`、`CatalogCacheCreateEntry`、`CatCacheInvalidate`、`ReleaseCatCache`。
- `src/include/utils/syscache.h`：`SysCacheIdentifier` 枚举。
- `src/include/utils/catcache.h`：`CatCache`、`CatCTup`、`CatCList` 结构。

## 与主核 / AI 的关系


主核的元数据缓存不采用“每进程一份 catcache + 按目录索引键负缓存”的模型。可借鉴的是把“元数据只读副本 + 引用计数 + 显式失效”三者成组设计；不要把 syscache 命中等同于事务快照可见性，也不要把它描述成跨进程共享缓存。

系统目录的读取几乎贯穿整个后端：解析、规划、执行、权限检查都要查 `pg_class`、`pg_attribute`、`pg_proc` 等。syscache 因此是「元数据热路径」上的关键性能设施，也是理解缓存失效、资源所有者（ResourceOwner）等机制的入门案例。对自研内核的启发是：元数据如果也当作表存，就需要一个按主键/唯一键的进程内缓存，并配上一套「谁改了、通知谁、如何作废」的机制 —— 这正是本页与失效页要一起读的原因。

## 参考



- [PostgreSQL 文档：系统目录](https://www.postgresql.org/docs/current/catalogs.html) —— 说明 syscache 缓存的系统目录表角色。
- [PostgreSQL 官方源码：catcache 实现](https://github.com/postgres/postgres/blob/master/src/backend/utils/cache/catcache.c) —— 支撑桶结构、负条目与条目作废逻辑。

- [PostgreSQL 源码：syscache.c](https://github.com/postgres/postgres/blob/master/src/backend/utils/cache/syscache.c)
- [PostgreSQL 源码：catcache.c](https://github.com/postgres/postgres/blob/master/src/backend/utils/cache/catcache.c)
- [PostgreSQL 文档：系统目录](https://www.postgresql.org/docs/current/catalogs.html)

- [PostgreSQL 源码：syscache.c](https://github.com/postgres/postgres/blob/master/src/backend/utils/cache/syscache.c)
- [PostgreSQL 源码：catcache.c](https://github.com/postgres/postgres/blob/master/src/backend/utils/cache/catcache.c)
- [PostgreSQL 源码：catcache.h](https://github.com/postgres/postgres/blob/master/src/include/utils/catcache.h)


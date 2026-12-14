---
project: sonic
feature: collection-bucket-object
title: collection/bucket/object：两层命名空间与借用式对象标识
page_type: feature
schema_version: 2
refs:
  - path: core/src/store/types.rs
    symbols: [StoreItemPart, StoreObjectOid, StoreObjectIid, StoreTermHash, StoreItemBuilder, from_depth_3, into_compact]
  - path: core/src/store/kv/keys.rs
    symbols: [KvStoreKey, META_TO_VALUE, TERM_TO_IIDS, OID_TO_IID, IID_TO_OID, IID_TO_TERMS, into_prefix, StoreMetaKey]
  - path: core/src/store/kv/mod.rs
    symbols: [KvStore, KvStoreActionReadOnly, KvStoreActionReadWrite, access_read_only, get_oid_to_iid, get_iid_to_oid, get_term_to_iids]
  - path: core/src/store/kv/pool.rs
    symbols: [KvStorePool, KvStoreId, acquire, from_atom]
  - path: core/src/store/fst/mod.rs
    symbols: [FstStore, lookup_begins_, lookup_typos_, push_word, pop_word, suggest_words]
  - path: core/src/store/fst/pool.rs
    symbols: [FstStorePool, FstStoreId, from_parts, store_path]
---

# collection/bucket/object：两层命名空间与借用式对象标识

## 先讲个场景

你接手一个给多个租户提供搜索的服务，需求看起来很简单：不同租户的数据要隔开，同一个租户里可以按业务 id 取回结果。你准备把 Sonic 嵌进来，第一件事是搞清楚「我该把租户放在哪一层」。

文档告诉你有 `collection`、`bucket`、`object` 三个词。你会很自然地猜：这是三级目录，collection 下挂 bucket，bucket 下挂 object，每层一个文件夹。于是你写了三个字符串准备开三张「表」，甚至打算给每个 object 建一个文件。等你读进 `core/src/store/` 才发现完全不是这样：磁盘上只有两套东西——每个 collection 一个 RocksDB 数据库目录，每个 collection+bucket 一个 FST 词图文件。object 根本没有自己的文件，它只是 9 字节键里的一段哈希。

更微妙的是，你传进去的 collection 名、bucket 名、object 名，在实现里从头到尾都是**借来的字符串切片**，不是被复制进某个结构体拥有的字符串。`StoreItemPart` 包着的就是一个 `&str`，生命周期参数 `'a` 一直跟着它。这意味着你不能把这些标识随便塞进一个要活得比调用栈更久的地方——编译期就会拦下你。而一旦它们真的落盘，留下的又只是 32 位哈希，原字符串只在一个反向映射的值里还能找到。

这一页讲的就是这套看似绕的安排：**为什么是两层存储、三层命名，为什么标识借用而不拥有，以及为什么调用方拿到 OID 之后还要绕一趟内部 IID**。这三件事决定了 Sonic 的租户隔离边界在哪、哪些数据能取回、哪些只活在哈希里。

## 一句话职责

`collection/bucket/object` 是 Sonic 对调用方暴露的三级命名契约：collection 决定打开哪份 RocksDB 与哪组 FST，bucket 是 collection 内部的第二层逻辑分区（在 KV 里编码进键的 4 字节段，在 FST 里对应一个独立文件），object 是 bucket 内由调用方给出的业务 id；三级名字都用 `StoreItemPart` 这一层借用式 `&str` 包装承载，经 `into_compact` 压成 u32 后参与寻址。

## 机制是什么

### 三级命名与两级存储句柄

先要把「命名层级」和「存储层级」分开看，否则永远读不懂这套代码。

命名上是三级：`from_depth_1` 只收 collection，`from_depth_2` 收 collection 与 bucket，`from_depth_3` 再收一个 object，返回一个 `StoreObjectOid`。这个 depth 命名不是随意的——它正好对应三种调用场景：只操作 collection 元数据时用一级，打开某个桶的存储时用二级，具体写入或查询一个对象时用三级。

存储上只有两级句柄。`KvStorePool::acquire` 用 `KvStoreId::from_part(collection)` 建 id，`KvStoreId` 里只有一个 `collection_hash`，也就是说**一个 collection 只打开一个 RocksDB**。bucket 不会让 KV 多开一个库。而 `FstStorePool::acquire` 用 `FstStoreId::from_parts(collection, bucket)` 建 id，`FstStoreId` 里有两个哈希字段，**每个 bucket 对应一个独立的 FST 文件**。

于是「bucket 是第二层」这句话有了具体的物理含义：在 KV 侧，它是 9 字节键中间那 4 个字节；在 FST 侧，它是文件名的一部分。两侧都靠同一个 `into_compact` 哈希把字符串名字变成 u32，这才对得上。

### 借用式包装：StoreItemPart 做了什么、没做什么

`StoreItemPart<'a>` 的定义只有一个字段：`&'a str`。它不分配、不复制、不拥有。构造时 `from_str` 只做两件校验：长度落在 1 到 128 之间，且全部是 ASCII。任何不满足的名字分别变成 `InvalidCollection`、`InvalidBucket`、`InvalidObject`——错误类型是三选一，告诉你哪一级没通过校验，但不告诉你原字符串是什么。

`StoreObjectOid<'a>` 是 `StoreItemPart<'a>` 的透明包装，`StoreObjectIid` 与 `StoreTermHash` 则直接是 `u32` 的透明包装。也就是说「调用方给的对象 id」「内部自增的对象号」「词项哈希」三者在类型系统里被区分开，但运行期都退化成一个字符串切片或一个整数。这种区分是零成本的：`repr(transparent)` 与宏生成的包装让它们可以直接转换，不需要运行时检查。

真正把字符串变成整数的是 `into_compact`：它用固定种子 0 的 `XxHash32` 把字节写进哈希器，取 `finish()` 的低 32 位。同一个函数同时服务 collection 名、bucket 名、object 名——所以 `KvStoreId::from_atom`、`KvStoreKey::make` 里的 bucket 段、OID 映射的 route 段，用的都是同一套哈希口径。

### 9 字节键：五种关系挤在一张定长键里

KV 侧的核心是一个定长数组 `KvStoreKey([u8; 9])`，布局写在注释里：`[idx<1B> | bucket<4B> | route<4B>]`。首字节是关系类型，中间四字节是 bucket 哈希的小端表示，末四字节是 route——根据关系不同，route 可能是词项哈希、OID 哈希、IID 或元数据枚举值。

五种 `idx` 常量把这五种关系分开：`META_TO_VALUE`（0）、`TERM_TO_IIDS`（1）、`OID_TO_IID`（2）、`IID_TO_OID`（3）、`IID_TO_TERMS`（4）。`StoreMetaKey` 的 `IIDIncr` 与 `ObjectCount` 只是 route 段取 0 和 1 的两个值，共用同一张键空间。

`into_prefix` 取前 5 字节 `[idx | bucket]`，这是整桶扫描与清空的抓手：只要固定住关系类型与 bucket，就能用前缀区间把所有属于这个桶的键一次性圈出来。文件顶部的 `TODO(major)` 写着「把 bucket 挪到前面」，说明当前布局里 bucket 排在 idx 之后还有改进余地——但注释同时警告「不要改现有值，只能加新值」，因为改了就等于让所有旧键失效。

### 搜索为什么要同时查两处

写入时，词项关系 `TERM_TO_IIDS` 进 KV，词表本身进 FST；查询时，前缀补全和纠错走 FST 的 `lookup_begins_`、`lookup_typos_`、`suggest_words` 找候选词，拿到词后再用 KV 的 `get_term_to_iids` 取 IID 列表，最后用 `get_iid_to_oid` 换回调用方的 object id。

这两条路必须都走：只看 FST 你知道有哪些词，但不知道哪些对象含这个词；只看 KV 你有一堆哈希键，但没法做「输一半就出结果」的前缀提示。bucket 之所以要同时编码进两处，正是为了让这两条路在区间上对齐——同一个 bucket 的 KV 键前缀和 FST 文件名，来自同一个 `into_compact(bucket)`。

<figure class="wiki-viz" data-viz="sonic-coll-obj-layer" data-kind="layer-graph" data-title="collection → bucket → object 的三级命名，与 KV/FST 两级存储句柄的对应关系"></figure>

## 数据结构长什么样

### 一级：字符串包装的尺寸与校验

| 类型 | 真实字段 | 尺寸 | 校验 |
|---|---|---|---|
| `StoreItemPart<'a>` | `&'a str` | 一个胖指针（数据指针 + 长度） | 长度 1..=128 且 ASCII |
| `StoreObjectOid<'a>` | 包一个 `StoreItemPart<'a>` | 同上（透明） | 由内层 `StoreItemPart` 校验 |
| `StoreObjectIid` | `u32` | 4 字节 | `repr(transparent)` |
| `StoreTermHash` | `u32` | 4 字节 | `repr(transparent)` |

`StoreItemPart` 的 128 字节上限非常关键：它保证任何一级名字哈希前的输入都很短，哈希计算是常数成本；但 128 也意味着超长的业务 id 会被直接拒绝，不会静默截断。`StoreTermHash` 的注释特别提醒要用 `NoopU32HasherBuilder`，因为这些值已经被 xxHash 哈希过一次，再哈希一遍既浪费又没必要。

### 二级：9 字节键的逐段排布

```text
字节偏移 :  0        1  2  3  4    5  6  7  8
字段     : [idx]    [ bucket 4B ]  [ route 4B ]
示例 idx : 2 = OID_TO_IID，route = oid.into_compact()
```

`KvStoreKey::make` 把 bucket 与 route 都转成 `to_le_bytes()`，拼成数组。注意 bucket 段放的是 `bucket.into_compact()` 而不是 bucket 字符串本身——字符串只在构造 `StoreItemPart` 时短暂存在，进键之前就被压成 u32。route 段则依关系而变：`meta_to_value` 放 `StoreMetaKey::as_u32()`，`term_to_iids` 放词项哈希，`oid_to_iid` 放 OID 哈希，`iid_to_oid` 与 `iid_to_terms` 放内部 IID。

`into_prefix()` 只取前五字节，丢掉 route。这正是「清空一个桶」能用一个前缀区间完成的原因，也是「同一 OID 放不同 bucket 不冲突」的原因——route 相同不要紧，bucket 段不同就是不同的键。

### 三级：两套池的 id 形状不同

`KvStoreId` 只有一个 `collection_hash`，`KvStorePool` 的池按它缓存 `Arc<KvStore>`。`FstStoreId` 有 `collection_hash` 与 `bucket_hash` 两个字段，`FstStorePool` 的 `graph_pool` 按它缓存 `Arc<FstStore>`。

FST 的落盘路径也跟着这两段走：`collection_path` 是配置路径下以 collection 哈希的十六进制命名的一层目录，`store_path` 再拼上 bucket 哈希的十六进制加扩展名。一个 collection 目录里有多少个 `.fst` 文件，就有多少个 bucket——`count_collection_buckets` 就是靠数目录里以 FST 扩展名结尾的文件来统计的。

<figure class="wiki-viz" data-viz="sonic-coll-obj-part" data-kind="struct-layout" data-title="StoreItemPart 的借用切片、三种 u32 透明包装，以及 into_compact 的哈希去向"></figure>

### 访问视图：bucket 绑定到一次调用而不是一个句柄

`KvStoreActionReadOnly<'a>` 与 `KvStoreActionReadWrite<'a>` 各只有两个字段：`bucket: StoreItemPart<'a>` 和 `store: &'a KvStore`。`access_read_only(bucket)` 与 `access_read_write` 把 bucket 绑到这次访问上，返回一个临时视图。

这个设计把「按 collection 打开的库」和「按 bucket 分区的逻辑」拆得很干净：库句柄长期复用，bucket 只在单次调用里出现。读方法如 `get_oid_to_iid`、`get_iid_to_oid`、`get_term_to_iids`、`get_iid_to_terms` 全挂在这个临时视图上，内部再用 `KvStoreKey` 把 bucket 编进键。

### 一个 bucket 同时挂两套存储

把上面几层叠起来：`FstStorePool::acquire` 按 collection+bucket 拿到的 `FstStore`，其 `pending` 集合分 push 与 pop 两路；`KvStorePool::acquire` 按 collection 拿到的 `KvStore`，其 `iid_incr_per_bucket` 缓存按 bucket 分桶记 IID 自增。同一对 (collection, bucket) 于是同时对应一个 FST 词图和一个 KV 视图。这套双写是 Sonic 能既给前缀补全又给对象命中的前提，也是它最难保持一致的地方。

### 三层命名的错误分支与默认值

三级构造还有一处值得记进结构表：`from_depth_1` 只返回一个 `StoreItemPart`，用于只认 collection 的场景；`from_depth_2` 返回两个切片；`from_depth_3` 的第三项已经被换成 `StoreObjectOid`。错误类型 `StoreItemError` 只有三种取值，分别对应哪一级没通过校验，判定顺序是 collection → bucket → object，先失败的先返回。它不携带原字符串，所以调用方拿到的错误信息只能定位到层级，不能定位到具体哪个名字违规。这也是为什么 `bucket()` 这个便捷函数直接 `unwrap()`——它只接受 `&'static str`，用的都是编译期写死的内置桶名，运行时构造的用户数据必须走 `from_depth_*` 的错误分支。

从尺寸角度看，一个 `StoreItemPart` 不比一个 `&str` 大，`StoreObjectIid`、`StoreTermHash` 都只有 4 字节，五种键关系拼出的定长数组也只有 9 字节。这套结构的设计目标非常明确：让「命名」停留在调用栈上，让「寻址」压缩成定长的字节，中间不留任何需要分配或垃圾回收的对象。

<figure class="wiki-viz" data-viz="sonic-coll-obj-stores" data-kind="graph-relate" data-title="一个 collection+bucket 如何同时关联 KV 视图与 FST 词图，两条查询路径在哪汇合"></figure>

## 怎么实现的

### 第一步：按 depth 校验名字，不碰存储

`StoreItemBuilder::from_depth_1/2/3` 是唯一的入口。三级版本依次调 `StoreItemPart::from_str`，任一失败就返回对应的错误，且短路——collection 不合法时不会去校验 bucket。它返回的 object 已经被转成 `StoreObjectOid`，而 collection 与 bucket 仍是 `StoreItemPart`。这个类型差异在后面很方便：OID 需要参与 `oid_to_iid` 的哈希，而 collection/bucket 需要 `into_prefix` 的前缀能力，两者用不同包装可以避免误用。

### 第二步：collection 哈希决定库句柄

`KvStorePool::acquire` 先 `KvStoreId::from_part(collection)`，再在池里查 `KvStoreId`。命中就 `proceed_acquire_cache` 刷新 `last_used` 并返回 `Arc<KvStore>`；未命中才走 `proceed_acquire_open`，用 `KvStoreId::store_path` 定位目录并打开 RocksDB。

`FstStorePool::acquire` 同理但 id 多一段：它先 `FstStoreId::from_parts(collection, bucket)`，再在 `graph_pool` 里查。未命中时 `open` 有个值得注意的分支——如果磁盘上 FST 文件不存在，它不会报错，而是用 `fst::Set::from_iter` 造一个空图，等后续 consolidate 任务再填充。这就是为什么新桶第一次查询不会失败，只是返回空结果。

### 第三步：OID 哈希变成 route，写进 9 字节键

`KvStoreKey::oid_to_iid(bucket, oid)` 调 `Self::make(OID_TO_IID, bucket, oid.into_compact())`。OID 字符串在这里第二次被哈希：第一次是 `from_str` 时只校验不哈希，第二次是 `into_compact` 真正算 xxHash32。得到的 u32 填进末四字节，和 bucket 段拼成 9 字节键，值是一个内部自增的 `StoreObjectIid`。

反向的 `IID_TO_OID` 键用 IID 做 route，值是原始 OID 字符串——这就是「原文只活在值里」的含义。查询末端 `get_iid_to_oid` 返回 `Option<String>`，靠它把内部编号换回调用方认识的业务 id。

### 第四步：词项与对象通过 IID 表连接

`TERM_TO_IIDS` 把词项哈希映到一组 IID，`IID_TO_TERMS` 把 IID 映回一组词项哈希。两条映射让「查词得对象」和「删对象时摘词」都能在 KV 内完成。`StoreMetaKey` 的 `ObjectCount` 与 `IIDIncr` 则记录每桶的对象数与下一个 IID，都在同一个 9 字节键空间里，只是 route 取固定小整数。

### 第五步：FST 侧只认词，不认对象

`FstStore` 的 `push_word` 与 `pop_word` 不直接改磁盘文件，而是把词放进 `pending` 的 push/pop 集合；`consolidate_item` 才把旧 FST 与待合并集合归并成临时图，最后 `fs::rename` 原子替换永久文件。所以 FST 里根本没有 object 概念——它只有词。object 的命中信息全在 KV 里。

### 第六步：查询把两条路接起来

一次前缀查询的形状是：`FstStorePool::acquire(collection, bucket)` 拿到该桶的词图，`lookup_begins_` 或 `lookup_typos_` 吐出候选词；对每个词，`KvStoreActionReadOnly::get_term_to_iids` 拿 IID 列表；再 `get_iid_to_oid` 换成调用方 id。bucket 在这一整条链上始终不变，靠它保证 FST 与 KV 查的是同一个逻辑分区。

## 一次操作里数据怎么变

设 collection 名 `c:main`、bucket 名 `tenant:42`、object 名 `doc:1001`，词项是 `search`。看一次写入和一次查询各自留下什么。

| 步 | 动作 | 留下的东西 |
|---|---|---|
| 1 | `from_depth_3` 校验三级名字 | 三个借用切片，没有分配，没有落盘 |
| 2 | `into_compact(collection/bucket/object)` | 三个 u32：库目录名、桶键段、OID route |
| 3 | `KvStorePool::acquire` | 一个 RocksDB 句柄（若首次则新建目录） |
| 4 | `FstStorePool::acquire` | 一个 FST 句柄（若无文件则空图） |
| 5 | 写 `OID_TO_IID` 键 | 键 = idx 2 + bucket 哈希 + OID 哈希；值 = 新 IID |
| 6 | 写 `TERM_TO_IIDS` 键 | 键 = idx 1 + bucket 哈希 + 词哈希；值追加该 IID |
| 7 | `push_word("search")` | 词进 pending.push，盘上 FST 暂未变 |
| 8 | consolidate | 临时图 rename 成永久 FST，词才真正可见于前缀查询 |
| 9 | 查询 `sea` | FST `lookup_begins_` 命中 `search` → KV `get_term_to_iids` → `get_iid_to_oid` → `doc:1001` |

### 同一个 OID 放进另一个 bucket

把 `doc:1001` 改放进 `tenant:43`，OID 哈希不变，但 `KvStoreKey` 的 bucket 段变了，`FstStoreId` 的 bucket_hash 也变了。于是两条查路都落到另一组键与另一个文件上，互相看不见。隔离不是靠一个 `WHERE tenant = ?` 条件，而是靠寻址本身——这是这页最该记住的一点。

注意这里没有任何「检查租户权限」的代码。Sonic 不知道什么是租户，它只知道 bucket 哈希。调用方如果漏传 bucket、或者把两个租户的名字映射到同一个 bucket 哈希，隔离立刻消失。换句话说，安全边界由调用约定守着，不在存储层；这与主核用 catalog、xid 显式记录边界的做法形成鲜明对照。

### 第 7 步与第 8 步之间的窗口

写入流程里最容易被误解的是「词什么时候可搜」。第 7 步 `push_word` 只把词放进 pending.push 集合，此时 RocksDB 里的倒排键已经写好、FST 文件却还是旧的。若调用方在这时立刻发起前缀查询，FST 侧看不到新词，于是即使 KV 侧有它的 IID 列表，也不会有人来取——查询结果是空。只有 consolidate 把临时图 rename 成永久文件并关掉旧句柄后，这个词才进入前缀与纠错的候选集。

这个窗口不是一个 bug，而是 Sonic 的编译期取舍：FST 不可变，只能在后台整图重写。代价是「写入成功」与「可搜索」不是同一时刻。运维视角上，这在高频写入的桶里会表现成「明明写进去了却搜不到」，而日志里只有一条 consolidate 的 info，两者之间没有直接因果提示。自审时也要特别注意：别把 pending 集合当成已经落盘的词表。

### 哈希碰撞时发生什么

`into_compact` 是 32 位哈希。两个不同的 object 名若算出同一 route，又在同一 bucket 下，`OID_TO_IID` 键就完全相同，后写覆盖先写。实现里没有二次校验原字符串是否相等——`StoreObjectOid` 只包着哈希前的切片，但写键时已经被换成了 u32。这是一个真实存在的边界，不是理论顾虑；使用方应避免把大量对象塞进同一 bucket 并依赖超长相似 id 做区分。

## 关键取舍

### 借用而非拥有：零分配换生命周期约束

`StoreItemPart<'a>` 直接包 `&str`，省掉每次调用的分配，也让 `from_depth_3` 的三级校验几乎零成本。代价是这些包装不能离开借用的作用域——`FstStorePool` 的注释明确说它不能泛型化到生命周期，因为开线程会要求 `'static`。所以池的 id 一律存 u32 哈希而不是字符串，把生命周期问题在边界上切断。

### 32 位哈希压缩：定长键换碰撞面

9 字节定长键让 RocksDB 的前缀扫描、区间清空、内存估全都简单可控，`into_prefix` 只取 5 字节就能圈住整个桶。代价是 collection/bucket/object 的名字都不再可逆：FST 路径只剩十六进制哈希，KV 键里只留下 route 哈希。OID 原文靠 `IID_TO_OID` 的值保住，但 collection 与 bucket 的原名在盘上没有回程票。

### KV 按 collection、FST 按 bucket：复用换一致性风险

KV 每 collection 只开一个 RocksDB，句柄能长命复用；FST 每 bucket 一个文件，重建与替换都能局部化。代价是两侧更新不在同一事务里：`push_word` 因超限时返回 `false`，KV 的 posting 照写，于是这个词在倒排里却不在词表里，前缀与纠错静默查不到。这套设计选择用「各自可独立重建」换掉了「两侧强一致」。

### 定长 idx 在 bucket 之前：向后兼容换扫描便利

关系类型放首字节、bucket 放中间，好处是 `into_prefix` 一段就能同时锁定关系与桶。坏处是「同一个桶的所有关系」不构成连续前缀，清空时要按五种 idx 分别扫，代码里 `batch_erase_bucket` 正是这么做的。文件顶部的 `TODO(major)` 想改顺序，但注释同时禁止改现有值——这个取舍被冻结在格式里，只能靠未来大版本迁移。

## 边界与常见误解

**误解一：以为三级命名对应三级存储。** 实际只有两级存储句柄：KV 一个 collection 一个库，FST 一个 collection+bucket 一个文件。object 没有自己的文件，它只是 9 字节键里的 route 哈希，反向原文存在 `IID_TO_OID` 的值里。

**误解二：以为 `StoreItemPart` 会复制字符串。** 它只包一个 `&'a str`，从不分配。`from_str` 只校验长度 1..=128 与 ASCII，`from_depth_3` 返回的三样东西全都借自调用方的输入。想把标识存进长生命周期结构，必须自己转成拥有型字符串或 u32 哈希。

**误解三：以为 bucket 是磁盘目录。** 在 KV 侧它只是键的第 1–4 字节（小端哈希），在同一个 RocksDB 里与其它 bucket 共处；只有 FST 侧才按 bucket 分文件。`count_collection_buckets` 数的是 FST 文件，不是目录。

**误解四：以为 `into_compact` 是唯一 id。** 它是固定种子 0 的 xxHash32 低 32 位，存在碰撞可能。同 bucket 下两个 OID 碰撞会让 `OID_TO_IID` 键相同，后写覆盖先写，且没有原字符串比对兜底。

**误解五：以为 `FstStorePool::acquire` 打开失败会报错。** 若目标 FST 文件不存在，`open` 会造一个空 `fst::Set` 返回成功，直到 consolidate 才填词。新桶的第一次前缀查询返回空，不代表写入失败。

**误解六：以为 KV 与 FST 一起更新。** `push_word` 只进 pending 集合，超限会返回 `false` 而 KV 照写；两侧没有跨存储事务，词在倒排却不在词表是可能的真实状态。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `core/src/store/types.rs` | `StoreItemPart` | 借用的 `&str` 包装、长度与 ASCII 校验、`into_compact` |
| `core/src/store/types.rs` | `StoreObjectOid` / `StoreObjectIid` / `StoreTermHash` | 三种 u32/切片透明包装，类型上区分 OID、IID、词哈希 |
| `core/src/store/types.rs` | `StoreItemBuilder` | `from_depth_1/2/3` 三级构造与分派错误 |
| `core/src/store/kv/keys.rs` | `KvStoreKey` | 9 字节键布局、`make` 与 `into_prefix` |
| `core/src/store/kv/keys.rs` | `META_TO_VALUE` / `TERM_TO_IIDS` / `OID_TO_IID` / `IID_TO_OID` / `IID_TO_TERMS` | 五种关系类型常量 |
| `core/src/store/kv/mod.rs` | `KvStoreActionReadOnly` | bucket 绑定到单次访问的视图 |
| `core/src/store/kv/mod.rs` | `get_oid_to_iid` / `get_iid_to_oid` / `get_term_to_iids` | 对象标识与词项之间的 KV 读写 |
| `core/src/store/kv/pool.rs` | `KvStoreId` / `KvStorePool` | 按 collection 打开与缓存 RocksDB |
| `core/src/store/fst/mod.rs` | `FstStore` | 词图、`push_word` / `pop_word`、前缀与纠错查询 |
| `core/src/store/fst/pool.rs` | `FstStorePool` / `FstStoreId` | 按 collection+bucket 打开与缓存 FST |

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：`core/src/store/` 下 types、kv、fst 三个目录，本页所有符号的出处。
- [Sonic 内部实现说明 INNER_WORKINGS.md](https://github.com/valeriansaliou/sonic/blob/master/INNER_WORKINGS.md)：为什么只存 id 不存文档，以及词图与 postings 的分工。
- [RocksDB Prefix Seek 文档](https://github.com/facebook/rocksdb/wiki/Prefix-Seek)：`into_prefix`  Five-byte 前缀区间为何能支撑整桶扫描。
- [fst crate 文档](https://docs.rs/fst/latest/fst/)：不可变有限状态转换器与 `SetBuilder`、`Set::from_path` 的语义。

## 与主核 / AI 的关系

主核 `engine/db/` 的全文模态把「文档 id」「词项」「倒排」「词表」放在同一套 catalog 与 WAL 下，Sonic 把它们拆到两级存储、三层命名里。对照这一页，五条工程启示：

1. **命名层级不等于存储层级。** Sonic 的三层命名只对应两级句柄，object 不是一级存储。给 agent 设计资源模型时，先问「哪一层真的能独立打开、独立重建」，别把逻辑分区误做成物理分区。

2. **借用能省分配，但会把生命周期推到边界上。** `StoreItemPart` 零分配，代价是池的 id 只能存 u32 哈希。给 agent 写库时，如果标识要跨调用存活，必须在入口就决定转成拥有型还是哈希，不能让借用 leaks 到缓存层。

3. **哈希压缩是不可逆的取舍。** 9 字节键让扫描极快，但 collection/bucket 原名在盘上没有回程。任何依赖「从存储反推原始配置」的功能（审计、迁移、人工排障）都要在写入时另存一份显式映射。

4. **跨存储双写必须声明一致性边界。** FST 与 KV 各自更新，超限时的 `false` 返回值被忽略就造成静默不一致。让 agent 生成这类代码时，应把「哪一步失败会导致哪一侧多余/缺失」写进错误消息，而不是只记一条 warn 日志。

5. **碰撞边界要显性化。** 32 位 route 的碰撞不是理论问题。若上层用业务 id 当主键，要么校验原文、要么换更大哈希空间、要么在文档里明确「同桶内 id 需足够分散」——这比事后排查覆盖问题便宜得多。

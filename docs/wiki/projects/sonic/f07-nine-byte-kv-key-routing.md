---
project: sonic
feature: nine-byte-kv-key-routing
title: 九字节 KV 键的五类路由：1 字节 idx、4 字节 bucket、4 字节 route
page_type: feature
schema_version: 2
refs:
  - path: core/src/store/kv/keys.rs
    symbols: [KvStoreKey, StoreMetaKey, META_TO_VALUE, TERM_TO_IIDS, OID_TO_IID, IID_TO_OID, IID_TO_TERMS, into_prefix, make]
  - path: core/src/store/types.rs
    symbols: [StoreObjectIid, StoreObjectOid, StoreTermHash, StoreItemPart, STORE_ITEM_PART_LEN_MIN, STORE_ITEM_PART_LEN_MAX, into_compact]
  - path: core/src/store/kv/mod.rs
    symbols: [KvStoreActionReadOnly, KvStoreActionReadWrite, get_meta_to_value, get_term_to_iids, get_oid_to_iid, get_iid_to_oid, get_iid_to_terms, batch_erase_bucket]
  - path: core/src/util/hash.rs
    symbols: [NoopU32HasherBuilder]
  - path: core/src/executor/push.rs
    symbols: [push, set_oid_to_iid, set_iid_to_oid, add_term_to_iids, set_iid_to_terms]
---

# 九字节 KV 键的五类路由：1 字节 idx、4 字节 bucket、4 字节 route

## 先讲个场景

你要给 Sonic 加一种新键——比如「记录每个词最近一次被查的时间」。第一反应是在 `keys.rs` 里加一个常量，把 `META_TO_VALUE` 从 0 改成 1、把后面的都往后挪一位。改完编译通过、单测也过（因为单测里的期望字节数组是你一起改的），上线后却发现所有老数据都查不出来了：`QUERY` 返回空，`COUNT` 显示 0，`POP` 什么也删不掉。原因很简单：磁盘上几百万个 9 字节键的首字节还是旧值，你把 `TERM_TO_IIDS` 的标识从 1 改成 2，等于把「词→IID 列表」全都认成了「OID→IID」。

源码在这个文件顶部写了一条醒目的警告：`// WARN: Don't update values here, it would break the index! Only add new cases.`。五个 idx 值 0..4 不是可随意重排的枚举，而是**已经写进磁盘的格式**。它们和 4 字节 bucket、4 字节 route 一起，把 Sonic 全部的倒排关系压进一个定长 9 字节二进制键里。这个设计让键的比较、前缀扫描、区间删除都变成定长字节操作，代价是格式一旦发布就几乎不能改。

这一页把这 9 个字节从布局、常量、构造、使用到删除逐层拆开：为什么 bucket 用 `u32` 哈希、为什么 route 也必须是 4 字节、五种键如何通过共享前 5 字节的前缀做整桶删除，以及为什么注释里还留着一条 `TODO(major): Change index structure so bucket comes first`。

## 一句话职责

`KvStoreKey([u8; 9])` 用 `[idx<1B> | bucket<4B> | route<4B>]` 表达五种关系：元数据到值、词哈希到 IID 列表、OID 到 IID、IID 到 OID、IID 到词条列表；idx 是 `keys.rs` 里从 0 到 4 的固定常量（禁止 renumber），bucket 与 route 都是小端序 `u32`，`into_prefix` 取前 5 字节供整桶区间删除使用。

## 机制是什么

### 五种关系，一族键

Sonic 只存 id 映射，不存文档。这决定了它的 KV 层只需要表达五种关系，全都靠首字节区分：

| idx | 常量 | 关系 | route 字段装什么 | 值装什么 |
|---|---|---|---|---|
| 0 | `META_TO_VALUE` | 元数据 → 值 | `StoreMetaKey`（0=IIDIncr，1=ObjectCount） | 4 字节计数或字符串 |
| 1 | `TERM_TO_IIDS` | 词哈希 → IID 列表 | `StoreTermHash`（词经 xxHash32 的 u32） | 编码后的 u32 列表 |
| 2 | `OID_TO_IID` | 外部对象 id → 内部 IID | `StoreObjectOid` 压成的 u32 | 4 字节 IID |
| 3 | `IID_TO_OID` | 内部 IID → 外部对象 id | IID（u32） | 原始 OID 字符串 |
| 4 | `IID_TO_TERMS` | IID → 词条列表 | IID（u32） | 词哈希的 u32 列表 |

注意 idx=2 与 idx=3 互为反向映射，idx=1 与 idx=4 也互为反向：前者让 `PUSH`/`POP` 能从 OID 找到内部 id、再找到它的全部词；后者让查询能按词找到候选 IID。idx=0 是桶级的两个计数器。五种关系覆盖了「查、写、删、统计」全部路径，没有第六种。

### 定长 9 字节的三个好处

`KvStoreKey` 是 `#[repr(transparent)]` 包着一个 `[u8; 9]`。`make` 函数把三个部分直接写进定长数组：`idx` 占 1 字节，`bucket.into_compact().to_le_bytes()` 占 4 字节，`route.to_le_bytes()` 占 4 字节。定长带来三点：其一，键的比较与排序是纯字节序，RocksDB 不需要解析就能做前缀扫描；其二，route 的 4 字节上限天然约束了所有 id 与哈希必须是 `u32`，让整个系统里没有变长 id；其三，整桶删除可以用「前 5 字节相同、后 4 字节从 0 到 255」的区间表达。

<figure class="wiki-viz" data-viz="sonic-kvkey-nine-byte-layout" data-kind="struct-layout" data-title="KvStoreKey 的 1 字节 idx 加 4 字节 bucket 加 4 字节 route：三段都用小端序"</figure>

### idx 值不可变，只能追加

`constants` 模块里五个常量全部标 `pub(in crate::store::kv)`，紧挨着那句 WARN。同样的警告在 `StoreMetaKey::as_u32` 里又出现一次——元数据的两个值 0/1 也写进了桶前缀，同样不能改。所以这条格式有两个不可变层级：外层五个 idx 值，内层 `META_TO_VALUE` 的两个 meta 值。想加新键类型只能追加新 idx（比如 5），不能复用或重排旧值；想加新元数据只能追加新 meta 值。

### bucket 是 collection 级哈希，不是桶名

这里的 `bucket` 参数是 `StoreItemPart`，它经 `into_compact()` 用 xxHash32（seed 0）压成 `u32`。注意 Sonic 的命名空间是 collection/bucket/object 三层，但 KV 键里的 bucket 字段实际装的是「collection 的哈希」——每个 collection 一个 RocksDB 数据库文件，键里的 4 字节 bucket 用来在同一 DB 内再分桶。这点从 `KvStorePool` 的 `KvStoreId::from_part(collection)` 可以印证：池按 collection 分库，键按 bucket 字段分桶。

### route 的四种含义共用 4 字节

route 字段的 4 字节在不同 idx 下含义不同：元数据里是 meta 枚举（只用 0/1），词键里是 `StoreTermHash`，OID 键里是 OID 的紧凑哈希，IID 键里是内部递增 id。它们都是 `u32`，因为 `StoreTermHash`、`StoreObjectIid` 都是 `#[repr(transparent)]` 包 `u32`，`StoreObjectOid` 也通过 `into_compact()` 得到 `u32`。这种「一个宽度、多种语义」的做法让 `make` 只需要一个签名，但读者必须结合 idx 才知道 route 是什么。

### 前 5 字节的前缀是删除的抓手

`into_prefix(self) -> [u8; 5]` 取键的前 5 字节（idx + bucket），丢掉后 4 字节 route。`batch_erase_bucket` 为五种 idx 各造一个「dummy route 键」（route 填 0 或空），取它们的前缀，然后对每个前缀构造 start（后 4 字节全 0）与 end（后 4 字节全 255）两个键，用 `batch.delete_range(start, end)` 删除，再补一个 `batch.delete(end)`——因为 RocksDB 的 end key 是排他的，区间最高键不会被 `delete_range` 删掉。最后清掉 `iid_incr_per_bucket` 缓存。

<figure class="wiki-viz" data-viz="sonic-kvkey-five-route-values" data-kind="array-segments" data-title="META_TO_VALUE 到 IID_TO_TERMS 五个索引值：只用 0 到 4 区分键类型，不能 renumber"></figure>

## 数据结构长什么样

### 键的三个字段与字节宽度

```rust
#[derive(Clone, Copy, PartialEq, Eq)]
#[repr(transparent)]
pub(super) struct KvStoreKey([u8; 9]);
```

| 字段 | 字节区间 | 宽度 | 编码 | 内容 |
|---|---|---|---|---|
| `idx` | `[0]` | 1 B | 直接 `u8` | 0..4 的五种键类型常量 |
| `bucket` | `[1..5]` | 4 B | `bucket.into_compact().to_le_bytes()` | collection/bucket 的 xxHash32 |
| `route` | `[5..9]` | 4 B | `route.to_le_bytes()` | meta 枚举 / 词哈希 / OID 哈希 / IID |

`make` 的实现把两个 `u32` 分别解成 `[b0,b1,b2,b3]` 与 `[r0,r1,r2,r3]`，按 `[idx, b0, b1, b2, b3, r0, r1, r2, r3]` 拼成 9 字节。小端序意味着 route=1 存成 `[1,0,0,0]`，route=20 存成 `[20,0,0,0]`——单测 `it_keys_iid_to_terms` 正是用这两个值验证字节布局。

### 五个 idx 常量的确切值

`constants` 模块里：

```rust
pub(in crate::store::kv) const META_TO_VALUE: u8 = 0;
pub(in crate::store::kv) const TERM_TO_IIDS: u8 = 1;
pub(in crate::store::kv) const OID_TO_IID: u8 = 2;
pub(in crate::store::kv) const IID_TO_OID: u8 = 3;
pub(in crate::store::kv) const IID_TO_TERMS: u8 = 4;
```

五个构造函数 `meta_to_value`、`term_to_iids`、`oid_to_iid`、`iid_to_oid`、`iid_to_terms` 只是把各自的 route 转成 u32 再调 `make`。`meta_to_value` 的 route 来自 `meta.as_u32()`，`term_to_iids` 来自 `term_hash.into()`，`oid_to_iid` 来自 `oid.into_compact()`，两个 IID 键来自 `iid.into()`。五个构造函数与五个常量一一对应，没有任何一个省略 idx。

### 单测里的确切字节

`keys.rs` 的测试给出了完整样本，这些值直接来自源码，可用来验证任何实现：

| 测试 | 输入 | 9 字节结果 |
|---|---|---|
| `it_keys_meta_to_value` | bucket="bucket:1", IIDIncr | `[0, 108, 244, 29, 93, 0, 0, 0, 0]` |
| `it_keys_term_to_iids` | bucket="bucket:2", hash=772137347 | `[1, 50, 220, 166, 65, 131, 225, 5, 46]` |
| `it_keys_oid_to_iid` | bucket="bucket:3", oid="conversation:6501e83a" | `[2, 171, 194, 213, 57, 31, 156, 118, 213]` |
| `it_keys_iid_to_oid` | bucket="bucket:4", iid=10292198 | `[3, 105, 12, 54, 147, 230, 11, 157, 0]` |
| `it_keys_iid_to_terms` | bucket="bucket:5", iid=20 | `[4, 137, 142, 73, 67, 20, 0, 0, 0]` |

`it_formats_key` 还验证了 `Display` ：`term_to_iids(bucket:6, 72137347)` 显示成 `'1:71198b49:44cba83' [1, 73, 139, 25, 113, 131, 186, 76, 4]`。这里 bucket 的 4 字节按小端读回是 `0x71198b49`，route 是 `0x044cba83`，都用十六进制打印——调试时看的是这三个逻辑值，不是原始字节数组。

### meta 层的两个值

`StoreMetaKey` 只有 `IIDIncr` 与 `ObjectCount` 两个枚举值，`as_u32()` 分别返回 0 和 1，旁边同样有「不要改值」的警告。`IIDIncr` 是桶内已分配的内部 id 计数，`ObjectCount` 是桶内对象数；它们通过 `META_TO_VALUE` 键存取。`get_object_count` 还有一个针对 v1.10.0 的兼容修复：发现计数为负或大于 `IIDIncr + 1` 时用后者覆盖并写回——这个修复之所以可能，正是因为两个计数共用同一个 idx 前缀，能被一起扫描与对照。

### 三个 u32 包装类型

`StoreObjectIid`、`StoreTermHash` 都是 `#[repr(transparent)]` 包 `u32`，`StoreObjectOid` 包一个 `StoreItemPart`。`StoreTermHash::from(&str)` 用 XxHash32（seed 0）对词做哈希，`StoreItemPart::into_compact()` 用同样的哈希器对桶名或 OID 做哈希。两者都提示调用方使用 `NoopU32HasherBuilder`——因为值本身已经是均匀哈希过的 u32，再哈希一次是浪费。`KvStore.iid_incr_per_bucket` 这个缓存就用 `HashMap<u32, …, NoopU32HasherBuilder>`，注释说基准测试里有约 23% 吞吐提升。

### 五种键的读写函数归属

`KvStoreActionReadOnly` 暴露五个 get：`get_meta_to_value`、`get_term_to_iids`、`get_oid_to_iid`、`get_iid_to_oid`、`get_iid_to_terms`。`KvStoreActionReadWrite` 暴露对应的 `set_*`、`add_*`、`delete_*`。`PUSH` 一次会同时写 idx=0（对象计数、IID 递增）、idx=2（OID→IID）、idx=3（IID→OID）、idx=1（词→IIDs）、idx=4（IID→词条）——五个 idx 在一次 WriteBatch 里全被触碰。这解释了为什么五种关系必须并存：删一个对象时要从 idx=2 找到 IID、从 idx=4 找到它的所有词、再对每个词改 idx=1 的列表，缺一不可。

再把五类键按读写方向重排一遍会更清楚：索引侧只有 idx=1 是「查询热路径」，因为 `QUERY` 的每一轮打分都要从词哈希取 IID 列表；idx=2/3/4 是「写入与删除热路径」，只在这些对象增删时被触碰；idx=0 横跨两者，查询用它算 IDF、写入用它分配 IID。这种冷热分化解释了为什么 Sonic 用同一个 merge operator 就能覆盖所有关系——热路径的 idx=1 用前插去重的操作数，冷路径的 idx=0 用带符号累加，靠值编码区分，而不是靠不同的键类型。理解这一点，才能明白首字节 idx 不只是类型标签，更是把不同访问模式安排进同一份 LSM 树的手段。

<figure class="wiki-viz" data-viz="sonic-kvkey-prefix-states" data-kind="state-diff" data-title="同一个 9 字节前缀配不同 route 的三种状态：固定长度怎样防止五类键互相覆盖"></figure>

## 怎么实现的

### 第一步：构造只走 `make` 一个入口

五个构造函数没有一个是自己拼字节的，全部委托给 `make(idx, bucket, route)`。这是格式正确性的关键：`make` 是唯一决定「idx 在前、bucket 居中、route 在后、全用小端」的地方。`KvStoreKey::from([u8; 9])` 也存在，但只在测试与 `batch_erase_bucket` 里用来手工构造 start/end 区间键——它绕过了 `make`，直接给原始字节，因为区间键的 route 需要填 0 或 255 这种 `make` 语义之外的值。

### 第二步：bucket 与 route 的小端编码

`make` 里 `let [b0, b1, b2, b3] = bucket.into_compact().to_le_bytes()` 与 `let [r0, r1, r2, r3] = route.to_le_bytes()`。小端序保证数值递增时字节从最低位开始变，这对区间扫描很关键：`batch_erase_bucket` 用 route 全 0 到全 255 覆盖一个前缀下的所有键，无论小端还是大端，全 0 与全 255 都是区间边界，所以删除逻辑本身与端序无关；但单测里期望的具体字节数组与端序绑定，改端序会让所有既有索引的 route 解释错乱。

### 第三步：`into_prefix` 把 9 字节截成 5 字节

`into_prefix` 的实现是 `fn into_prefix(self) -> [u8; 5] { [self.0[0], self.0[1], self.0[2], self.0[3], self.0[4]] }`——直接取前 5 个字节。这个函数是 `pub(super)`，只在 `store::kv` 模块内可见，供 `batch_erase_bucket` 使用。它把「idx + bucket」这一段单独拿出来，意味着同一类关系、同一个桶的所有键共享这 5 字节前缀，route 的变化只影响后 4 字节。这正是定长键能做区间删除的前提。

### 第四步：整桶删除的五前缀循环

`batch_erase_bucket` 先用五个构造函数造出 dummy 键（route 分别填 IIDIncr=0、词哈希=0、空 OID、IID=0、IID=0），取它们的前缀组成 `key_prefixes` 数组。然后对每个前缀：

1. 造 start 键：前 5 字节 = 前缀，后 4 字节全 0。
2. 造 end 键：前 5 字节 = 前缀，后 4 字节全 255。
3. `batch.delete_range(&start, &end)` 删除区间。
4. `batch.delete(&end)` 补删最高键（RocksDB end 排他）。
5. `self.write(batch)` 提交，失败则日志并继续下一个前缀。

循环结束再 `iid_incr_per_bucket.write().unwrap().remove(&bucket.into_compact())` 清缓存。五类键各删一遍，加起来覆盖桶内全部数据。注意这里没有跨前缀的原子性——五次 `write` 是分开提交的，中途崩溃会留下部分删除的桶。

### 第五步：`PUSH` 如何用五类键

`Executor::push` 的完整流程把五类键串起来：先 `lock_read_access` 拿 KV 与 FST 的读锁，acquire KV store 与 FST store，取 `access_read_write(bucket)` 视图。然后解析 OID 到 IID：若 OID 已存在（idx=2 命中），复用旧 IID；否则 `get_new_iid` 递增 idx=0 的计数，并同时 `set_oid_to_iid`（idx=2）与 `set_iid_to_oid`（idx=3）写双向映射。接着对每个词：`push_word` 进 FST 词表，`add_term_to_iids`（idx=1）把 IID 前插进词的列表。最后写 idx=4 的 IID→词条：`assume_new && is_new` 时用 `set_iid_to_terms` 覆盖，否则用 `add_iid_to_terms` 累加。一次 PUSH 把五类键里的四类写了（元数据、OID 映射两个、两个倒排方向），IID→OID 也写了，实际是全部五类。

### 第六步：`QUERY` 如何用五类键

`Executor::search` 从词出发：对每个 token 算 `StoreTermHash`，用 `get_term_to_iids`（idx=1）拿候选 IID 列表，算 IDF 与打分；精确匹配不足时用 FST 找前缀/错字词，再对每个后备词调一次 `get_term_to_iids`；最后用 `get_iid_to_oid`（idx=3）把选中的 IID 翻译回用户可读的 OID 返回。`QUERY` 只读 idx=1 与 idx=3 两类键，加上 idx=0 的 `get_object_count` 用于 IDF。五类键里它只用三类。

### 第七步：`POP` 如何用五类键做反向删除

`Executor::pop` 是最复杂的路径：从 OID 出发，`get_oid_to_iid`（idx=2）拿 IID，`get_iid_to_terms`（idx=4）拿该对象的所有词哈希；对每个词调 `get_term_to_iids`（idx=1）看还有没有别的 IID 引用它——若只剩这一个对象，就 `delete_term_to_iids` 整个删掉这个词键，否则 `set_term_to_iids` 写回去掉该 IID 的列表；最后删 idx=2、idx=3、idx=4 三个映射键，并 `add_object_count(-1)` 改 idx=0。一次 POP 触及全部五类键，验证了它们是一个互相咬合的整体。

### 第八步：Display 与 Debug 的分工

`Display` 把 9 字节按逻辑值打印成 `'{idx}:{bucket:x}:{route:x}' {bytes:?}`，其中 bucket 与 route 用 `u32::from_le_bytes` 读回再以十六进制显示，方便人对照配置里的哈希值。`Debug` 则直接打印原始 `[u8; 9]` 数组。两者服务于不同调试场景：日志里用 `Display` 看「哪个桶、哪个 route」，单测断言里用 `Debug` 看精确字节。

### 第九步：`repr(transparent)` 与零成本包装

`KvStoreKey` 和三个 u32 包装类型都用 `#[repr(transparent)]`，承诺内存布局与内部字段完全一致。`AsRef<[u8]>` 让 `KvStoreKey` 能直接喂给 RocksDB 的 `get`/`put`/`delete_range`（它们接受 `AsRef<[u8]>` 的键）。从 `StoreItemPart` 到 `KvStoreKey` 没有分配，`make` 只是栈上拼一个 9 字节数组——这是「每个 id 映射只用一个固定键」在性能上的兑现。

### 第十步：为什么 bucket 在前是条 TODO

文件开头 `// TODO(major): Change index structure so bucket comes first.` 说明当前布局 `[idx | bucket | route]` 有个已知缺陷：同一桶的五类键被 idx 分隔在五个不相邻的前缀区间里，想按桶做整体扫描要发五次区间查询。若改成 `[bucket | idx | route]`，同一桶的所有键会连续排列，桶级操作（删除、迁移、统计）能一次扫完。但这是 major 级不兼容改动——会改变所有键的字节序，必须整体重建索引。这条 TODO 与「idx 值不能改」的 WARN 一起，勾画出这个格式的两难：已经发布就不能动，但当前布局的桶 locality 确实不好。

### 第十一步：五类键与 FST 词表的分工

需要强调 KV 键不存词本身——词存进每桶一张 FST 图，`TERM_TO_IIDS` 的 route 是词的 xxHash32 而不是词文本。所以 KV 侧只有定长键，FST 侧承担变长的词与前缀/纠错查询。五类键里 idx=1 是唯一与词相关的，但它只存哈希，不存词；`QUERY` 从 FST 拿到候选词后再算哈希去 KV 查列表。两侧靠「同一个词用同一个 XxHash32」对齐——这也是为什么归一规则改变必须重建索引：同一个词的哈希会变，FST 里的词与 KV 里的 route 就对不上了。

<figure class="wiki-viz" data-viz="sonic-kvkey-five-relations" data-kind="graph-relate" data-title="五类键构成的双向映射图：OID↔IID、词→IID、IID→词与元数据"></figure>

## 一次操作里数据怎么变

拿一次 `PUSH "messages" "user:1" "chat:1" "hello world"` 看五类键怎么变化，假设 bucket 哈希为 `B`、OID 哈希为 `O`、词哈希为 `H(hello)` 与 `H(world)`、新 IID 为 42：

| 步 | 键（idx:bucket:route） | 操作 | 值 |
|---|---|---|---|
| 0 | `0:B:0`（IIDIncr） | merge +1 | 41 → 42 |
| 1 | `2:B:O`（OID→IID） | put | 42 |
| 2 | `3:B:42`（IID→OID） | put | "chat:1" |
| 3 | `1:B:H(hello)` | merge IID | [42] |
| 4 | `1:B:H(world)` | merge IID | [42] |
| 5 | `4:B:42`（IID→词条） | put | [H(hello), H(world)] |
| 6 | `0:B:1`（ObjectCount） | merge +1 | 若对象新增则 +1 |

注意第 0 步与第 6 步都是 idx=0 的元数据键，只是 route 不同（IIDIncr=0、ObjectCount=1）——它们共享前 5 字节，靠 route 区分。第 3、4 步是同一个 idx=1 前缀下的两个不同词键，前 5 字节相同、route 不同。

还要看写入的原子性边界：这七步合并进同一个 `WriteBatch`，经一次 `do_write` 提交。因此对象映射、倒排、元数据要么一起可见，要么都不见——不存在「OID→IID 写了但 IID→词条没写」的中间态。但 `push_word` 写 FST 是在 batch 之外单独进行的：它返回 `false`（词数或字节超限时）时 FST 里不一定有这个词，而 KV 的倒排照写不误。于是同一个 PUSH 之后，KV 里 idx=1 有该词的 route，FST 词表里却没有对应词——`QUERY` 的精确匹配能查到，前缀与纠错却查不到。这条「半边存在」的窗口不是键设计的问题，而是 KV 与 FST 两套存储没有跨存储事务的必然结果。

### 同一前缀下的三类键为何不冲突

| 键 | idx | bucket | route | 与谁共享前缀 |
|---|---|---|---|---|
| `0:B:0` | 0 | B | 0 | 与 `0:B:1` 共享 5 字节 |
| `1:B:H(hello)` | 1 | B | H(hello) | 与所有词键共享 5 字节 |
| `2:B:O` | 2 | B | O | 与所有 OID 键共享 5 字节 |
| `3:B:42` | 3 | B | 42 | 与所有 IID→OID 键共享 5 字节 |
| `4:B:42` | 4 | B | 42 | 与所有 IID→词条键共享 5 字节 |

最后一列揭示了一个重要事实：idx=3 与 idx=4 的 route 都是 42，但首字节不同（3 vs 4），所以是两个完全不同的键。这正是「同一段前缀配不同 route 就是不同键」的含义——idx 提供了第一层隔离，route 提供第二层。即使两个 IID 相关键的 bucket 与 route 完全一样，idx 的一个字节差也足以让它们落在 RocksDB 键空间的不同区域，绝不互相覆盖。

### POP 时的键消失顺序

一次 POP 会按相反顺序拆掉这些键：先从 `2:B:O` 读到 IID=42，从 `4:B:42` 读到词列表；对每个词检查 `1:B:H(...)` 是否还有别的 IID，没有就 `delete` 整个词键、有就写回剩余列表；然后 `delete 2:B:O`、`3:B:42`、`4:B:42`；最后 `0:B:1` 的 ObjectCount -1。整个过程里 `0:B:0`（IIDIncr）**不回退**——内部 id 只增不减，避免复用导致的历史数据串味。这是定长键设计里一个刻意的「不可逆」选择。

## 关键取舍

### 取舍一：固定 9 字节 vs 变长可读键

定长让比较、前缀扫描、区间删除都是纯字节操作，且天然把 id 约束成 u32；代价是可读性差（调试要靠 `Display` 反解），且所有 id 被 32 位上限锁死。Sonic 定位是轻量 id 索引，u32 足够，这个取舍成立。

### 取舍二：五种关系挤在一个键空间 vs 五个独立列族

RocksDB 支持列族，理论上每种关系一个列族更清晰。Sonic 选择用首字节 idx 在同一键空间里逻辑分区，换来的是打开一个 DB、一套合并算子、一次 WriteBatch 覆盖全部关系；代价是列族级别的 compaction/统计能力用不上，且五类键的边界只活在注释里，没有类型系统保障。

### 取舍三：idx 值固定 vs 可重排

固定值让已发布索引永不失效，代价是「只能追加不能重排」，即使当前布局的桶 locality 不理想也只能挂 TODO。这是存储格式的典型锁定：一旦写进磁盘，常量就从代码变成了协议。

### 取舍四：bucket 哈希成 u32 vs 保存原名

`into_compact()` 把任意 ASCII 桶名压成 u32，让键定长；代价是哈希碰撞时两个不同桶会共用同一段键空间（虽然概率极低），且桶名本身不能从键里反解。Sonic 把桶名存在别处（collection 目录名等），键里只留哈希。

### 取舍五：`delete_range` 五次提交 vs 一次原子清空

`batch_erase_bucket` 对每个前缀单独 `write`，五次提交没有跨前缀事务；中途崩溃会留下部分删除的桶。代价是弱一致性，换来的是实现简单、每次提交的 batch 不会过大。对「清空一个桶」这种运维操作，Sonic 接受这个窗口。

## 边界与常见误解

**误解一：以为五个 idx 值可以重排。** `keys.rs` 顶部 WARN 明说改值会破坏索引；它们是磁盘格式的一部分，只能追加新值（如 5），不能改 0..4。

**误解二：以为 `StoreMetaKey` 的两个值也能改。** `as_u32` 里 IIDIncr=0、ObjectCount=1 同样带「不要改值」警告，它们参与 `META_TO_VALUE` 键的 route，改了会让元数据读错。

**误解三：以为 bucket 字段存的是 bucket 名字。** 它存的是 `StoreItemPart::into_compact()` 的 xxHash32 结果，一个 u32；桶名本身不在键里。

**误解四：以为 route 在所有键里都是 IID。** route 的含义随 idx 变：元数据里是 meta 枚举，词键里是词哈希，OID 键里是 OID 哈希，只有两个 IID 键里才是内部 id。

**误解五：以为 idx=3 和 idx=4 的键会冲突。** 它们的 route 可能都是同一个 IID，但首字节 3 与 4 不同，是两个完全不同的键，分别存 IID→OID 与 IID→词条。

**误解六：以为整桶删除是一次原子操作。** `batch_erase_bucket` 对五个前缀各提交一次 `write`，没有跨前缀事务；崩溃时会留下部分删除状态。

**误解七：以为 key 的 end 键会被 `delete_range` 删掉。** RocksDB 的 end key 排他，所以代码额外补了一次 `batch.delete(&end)` 才覆盖最高键。

**误解八：以为词文本存在 KV 键里。** KV 只存词的 xxHash32 作为 route，词文本存在 FST 图里；两侧靠同一个哈希函数对齐。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `core/src/store/kv/keys.rs` | `KvStoreKey` | `[u8; 9]` 的定长键，`#[repr(transparent)]` |
| `core/src/store/kv/keys.rs` | `META_TO_VALUE` 等五个常量 | 0..4 的 idx 值，禁止 renumber |
| `core/src/store/kv/keys.rs` | `make` | 唯一的字节拼装入口，小端序 |
| `core/src/store/kv/keys.rs` | `into_prefix` | 取前 5 字节供区间删除 |
| `core/src/store/kv/keys.rs` | `StoreMetaKey` | 元数据的两个 route 值 0/1 |
| `core/src/store/types.rs` | `StoreTermHash` | 词的 xxHash32，`#[repr(transparent)]` u32 |
| `core/src/store/types.rs` | `StoreItemPart` | `into_compact()` 把桶名压成 u32 |
| `core/src/util/hash.rs` | `NoopU32HasherBuilder` | 已哈希 u32 的免二次哈希器 |
| `core/src/store/kv/mod.rs` | `batch_erase_bucket` | 五前缀的 delete_range + 补删 end |
| `core/src/executor/push.rs` | `push` | 一次写入如何触碰五类键 |

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：`KvStoreKey`、`StoreMetaKey`、各 store 类型的出处。
- [Sonic INNER_WORKINGS.md](https://github.com/valeriansaliou/sonic/blob/master/INNER_WORKINGS.md)：「只存 id 映射」这一战略选择与键空间设计的背景。
- [RocksDB DeleteRange 文档](https://github.com/facebook/rocksdb/wiki/DeleteRange)：区间删除的 end key 排他语义。
- [xxHash 官方文档](https://github.com/Cyan4973/xxHash)：XxHash32（seed 0）的哈希语义，对应 `into_compact()` 与 `StoreTermHash`。
- [Rust `to_le_bytes` 文档](https://doc.rust-lang.org/std/primitive.u32.html#method.to_le_bytes)：小端序编码，对应 `make` 的两个 u32。

## 与主核 / AI 的关系

主核（`engine/db/`）把字典区与倒排区的边界写成段头字段、可查询可校验；Sonic 把五种关系压进一个 9 字节键、边界只活在常量与注释里。五条工程启示：

1. **格式常量一旦落盘就是协议。** 五个 idx 值、两个 meta 值都带「不要改」警告；给 agent 设计持久化格式时，应把这类常量标成不可变并配套迁移方案，而不是当成可重排的枚举。
2. **定长键的收益与锁定并存。** 9 字节换来了纯字节比较与区间删除，也锁死了 u32 id 与当前字段顺序；`bucket comes first` 的 TODO 说明这种锁定会长期存在。
3. **一个字节的隔离比约定更可靠。** idx=3 与 idx=4 即使 bucket、route 全同也不会覆盖，靠的是首字节差异；把「哪种关系」编码进键本身，比靠命名空间约定更安全。
4. **跨区间的操作要显式声明原子性边界。** 五次 `delete_range` 分开提交，崩溃会留下半删的桶；这类窗口至少要在文档里写明「不对齐是可能的」。
5. **哈希键要与原值存一起可反解。** 桶名与词文本不在键里，调试与迁移都要靠外部数据对照；给 agent 的键设计应保留一条从哈希回到语义值的路径。

---
project: sonic
feature: kv-index-key-schema
title: 9 字节键与 OID/IID 双映射
page_type: feature
schema_version: 1
refs:
  - path: core/src/store/kv/keys.rs
    symbols: [KvStoreKey, StoreMetaKey, META_TO_VALUE, TERM_TO_IIDS, OID_TO_IID, IID_TO_OID, IID_TO_TERMS, into_prefix, IIDIncr, ObjectCount, as_u32]
  - path: core/src/store/types.rs
    symbols: [StoreItemPart, StoreObjectIid, StoreObjectOid, StoreTermHash, StoreItemBuilder, STORE_ITEM_PART_LEN_MAX, STORE_ITEM_PART_LEN_MIN, into_compact, from_depth_3]
  - path: core/src/util/hash.rs
    symbols: [NoopU32HasherBuilder]
---
## 一句话职责

`KvStoreKey` 把「桶 + 关系类型 + 目标」压成一个 9 字节定长二进制键，让整份倒排索引就是 RocksDB 里的五个 idx 前缀加若干 u32；`StoreObjectIid` / `StoreTermHash` / `StoreItemPart` 三个包装类型负责保证 id 与词在写入前已经压成 u32。

## 机制是什么

Sonic 的索引没有 schema、没有表、没有列。一个桶（bucket）在磁盘上就是同一个 RocksDB 实例（一个 collection 一个实例），桶内的全部关系被编码成**统一形状的键**加不同语义的值：

```
[idx<1B> | bucket<4B> | route<4B>]
```

`idx` 只有五个合法值，写死在 `core::store::kv::keys::constants` 里，且带一条醒目告警「Don't update values here, it would break the index! Only add new cases」：

- `META_TO_VALUE = 0`：桶级标量。`route` 再细分为 `StoreMetaKey::IIDIncr = 0` 与 `ObjectCount = 1`，值分别是 u32 与 i32 计数器。
- `TERM_TO_IIDS = 1`：词 → 对象 id 数组，`route` 是词的 xxHash32。
- `OID_TO_IID = 2`：用户给的对象 id → 紧凑 id，`route` 是 OID 的 xxHash32。
- `IID_TO_OID = 3`：紧凑 id → 用户 id 字符串，`route` 是 IID 本身。
- `IID_TO_TERMS = 4`：紧凑 id → 它命中的全部词哈希，`route` 是 IID 本身。

于是「查某个词命中了哪些对象」是 `get([1, bucket, hash(term)])`；「删掉某个对象」要先拿 `IID_TO_TERMS` 才有反向词表——正向和反向各存一份，这就是双映射的意义。

id 宽度是刻意的：`StoreObjectIid(u32)`、`StoreTermHash(u32)`、`StoreItemPart::into_compact() -> u32`。三者都用 **xxHash32 seed 0**，`StoreTermHash::from(&str)` 与 `StoreItemPart::into_compact` 各自实现同一算法。`types.rs` 里对 `StoreTermHash` 有一条关键注释：用它当 map 键时必须配 `NoopU32HasherBuilder`，因为**值已经是哈希，再哈希一遍纯属浪费**。

## 怎么实现的

`KvStoreKey::make` 是唯一的编码点：把 bucket 的 u32 与 route 的 u32 各 `to_le_bytes()` 拆成四字节，再拼上 idx，得到 `[u8; 9]`。`KvStoreKey` 是 `#[repr(transparent)]` 的 newtype，`AsRef<[u8]>` 直接借用那九个字节，所以传进 RocksDB 不产生拷贝。`into_prefix` 只取前五字节 `[idx, b0..b3]`，专门用于「删整桶」时的 `delete_range`（`batch_erase_bucket` 用它拼区间起止）。

包装类型的构造受控：`StoreItemPart` 的 `from_str` 私有，只能通过 `StoreItemBuilder::from_depth_1/2/3` 进来，校验条件是 `STORE_ITEM_PART_LEN_MIN = 1` 到 `STORE_ITEM_PART_LEN_MAX = 128` 字节且**必须是 ASCII**。这条 ASCII 限制的直接后果是「中文 collection 名会被拒」，错误经 `StoreItemError::InvalidCollection` 冒泡成 `invalid_argument`。`from_depth_3` 一次返回 `(collection, bucket, StoreObjectOid)`，把三层校验合并成一次 `match`，错误优先级固定为 collection → bucket → object。

`store/types.rs` 里还有一个 `impl_u32_wrapper_utils!` 宏，为每个 u32 newtype 生成 `From<u32>` / `From<T> for u32` / `From<&T> for u32` 与 Debug，且 `into_inner` 被标成 `pub(super)`——注释解释这是为了「让调用点可 grep，构造统一走 `From`」。

值的编码同样只有两个函数：`encode_u32_list_mapped` 把 `ExactSizeIterator<Item: Into<u32>>` 逐项 `to_le_bytes` 拼成 `Vec<u8>`，预分配 `decoded.len() * 4`（注释记录这是相对零容量的「50% 性能提升」）；`decode_u32_list_mapped` 反过来按 `chunks(4)` 解，任何一段不是恰好 4 字节就整条返回 `Err(())`。**列表里没有长度前缀、没有元素个数、没有校验和**——值的长度除以 4 就是元素个数，这个约定意味着「多一个字节就整条解不出来」，而错误只折成 `Err(())`，上层只能把它当成「读失败」处理。

键的编码有测试兜底：`keys.rs` 末尾的 `it_keys_meta_to_value` / `it_keys_term_to_iids` / `it_keys_oid_to_iid` / `it_keys_iid_to_oid` / `it_keys_iid_to_terms` 把每条键的九个字节写成字面量断言。这类「字节级金标准测试」是这个模块唯一的兼容性保护——它同时锁住了**哈希算法的输出**：测试里 `"bucket:2"` 必须算出 `[50, 220, 166, 65]`，所以换 xxHash 版本或改 seed 会让测试立刻红。

## 关键取舍

**源码事实：** 键长恒为 9 字节、id 恒为 u32，全部由 `KvStoreKey::make` 与三个 `Into<u32>` 实现钉死；idx 常量带「只能加不能改」告警；`STORE_ITEM_PART_LEN_MAX = 128` 且强制 ASCII；`StoreTermHash` 的注释明确要求配 `NoopU32HasherBuilder`。`keys.rs` 开头还有一条 `TODO(major)` 承认「bucket 应该排在 index 前面」——现有布局下要按桶扫全部关系是反的。

**架构推论：** 「一个键形状打通五种关系」让所有读写都退化成一次 `get` 或一次前缀区间扫，没有二级索引维护、没有 join；代价是**关系类型变成键的首字节**，新增一种关系就需要占用一个新的 idx 值，而 idx 是 1 字节，上限 256 种。

**架构推论：** 双映射（OID→IID 与 IID→OID）让删除与分页都能双向走通，代价是每次 `push` 新建对象要多写两条键；而 `IID_TO_TERMS` 让「删对象」不必扫全库，代价是每个对象多存一份词表，**同一个词表在 `TERM_TO_IIDS` 里已经存了一份反向的**。

**架构推论：** 用哈希当键意味着**丢弃了词的字面量**——想看「库里到底有哪些词」只能去 FST（`LIST` 命令正是走 FST），从 KV 侧永远查不回原始词面。哈希碰撞在这个设计里是静默合并：两个不同词撞到同一 hash 会共享同一个 posting 列表，Sonic 没有碰撞检测。

**架构推论：** 「集合」是目录级隔离，「桶」是键内隔离，两层不是同一种机制。一个集合对应一个独立的 RocksDB 实例（独立目录、独立选项、独立 flush 周期），而桶只是键里的四个字节——因此 `FLUSHC` 要删目录、`FLUSHB` 只删键区间，两条路径的成本与原子性完全不同。这也解释了为什么 `KvStorePool` 的键是 `KvStoreId`（集合哈希）而 `KvStore` 的内部动作都带 `bucket` 参数：**池为集合服务，动作为桶服务**。

**架构推论：** `StoreItemPart` 强制 ASCII 且限长 128，把「集合名/桶名/对象名」的合法性收在一处；但它们**都不是唯一标识**——真正定位一个桶的是 `into_compact()` 的 xxHash32。于是「名字合法」与「名字不撞」是两件事：两个不同但都合法的名字完全可能算出同一个 u32，此时它们共享同一份键空间。这个风险在 32 位哈希与单实例规模下可忽略，但它是**设计里唯一的命名冲突来源**，且没有任何日志能发现它。

**而有一处主核明显更强：** 主核 `engine/db/` 的目录（catalog）把「有哪些表、每张表有哪些列、类型是什么」登记成可查询的元数据，页与段的边界也是显式字段（`FtSegment` 的 `dict_start` / `post_start`）；Sonic 的 idx 常量只存在于源码注释里，运行期没有任何地方能告诉运维「这个桶用了哪几种关系、各有多少条键」——一旦 idx 值写错，唯一的现象是索引静默失效。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `core/src/store/kv/keys.rs` | `KvStoreKey` / `make` | 唯一的 9 字节键编码点 |
| `core/src/store/kv/keys.rs` | `META_TO_VALUE` / `TERM_TO_IIDS` / `OID_TO_IID` / `IID_TO_OID` / `IID_TO_TERMS` | 五种关系类型的 idx 常量（带禁改告警） |
| `core/src/store/kv/keys.rs` | `StoreMetaKey` / `as_u32` | 桶级标量的 route 细分（IIDIncr / ObjectCount） |
| `core/src/store/kv/keys.rs` | `into_prefix` | 取前五字节，供整桶区间删使用 |
| `core/src/store/types.rs` | `StoreItemPart` | 桶/集合/对象名的定长校验与 u32 压缩 |
| `core/src/store/types.rs` | `StoreItemBuilder` / `from_depth_3` | 一/二/三层参数校验的合并入口 |
| `core/src/store/types.rs` | `StoreObjectIid` / `StoreTermHash` | u32 宽度 id 与词哈希的透明包装 |
| `core/src/store/types.rs` | `into_compact` | xxHash32 seed 0 压缩 |
| `core/src/store/types.rs` | `STORE_ITEM_PART_LEN_MAX` / `STORE_ITEM_PART_LEN_MIN` | 名字长度 1–128 字节且必须 ASCII |
| `core/src/util/hash.rs` | `NoopU32HasherBuilder` | 已哈希值的零成本 map 键 |

## 参考

- [Sonic 内部实现说明 INNER_WORKINGS.md](https://github.com/valeriansaliou/sonic/blob/master/INNER_WORKINGS.md)
- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)
- [xxHash 官方算法说明](https://github.com/Cyan4973/xxHash)
- [RocksDB 键值接口文档](https://github.com/facebook/rocksdb/wiki/Basic-Operations)

## 与主核 / AI 的关系

主核（`engine/db/`）把「有哪些数据、边界在哪」做成可查询的元数据；Sonic 把这一切压进一个 9 字节键的首字节。

**「idx 首字节即关系类型」对应主核的 catalog 表登记。** 主核的目录视图能回答「这张表有哪些列、类型是什么、索引建在哪些列上」，是可查的；Sonic 的五个 idx 值只写在 `keys.rs` 的注释里，运行期无法枚举，也**没有任何版本号标记这些键属于哪个索引格式**。一旦 idx 语义改动，旧数据只能整体重建。

**「双映射 + 反向词表」对应主核的 B-tree 与反向指针。** 主核靠 B-tree 的双向遍历加 tombstone 就能完成删除；Sonic 必须自己维护 `OID_TO_IID` / `IID_TO_OID` / `IID_TO_TERMS` 三份冗余才能让删除可行，任何一份缺失都会让 `POP` 失效。

**「u32 id 与哈希当键」对应主核的显式类型宽度。** 主核把 `doc_count` / `total_len` 这类字段宽度写进段头并注明理由；Sonic 用 u32 换存储密度，代价是**每桶对象数上限约 42 亿且哈希碰撞静默合并**，两者都不提供碰撞检测。

**「ASCII 限制」对应主核的字符集声明。** 主核把字符集写在表定义里，可查可验；Sonic 只在 `StoreItemPart::from_str` 里拒绝非 ASCII，错误经 `InvalidCollection` 冒泡——客户端只能从错误文本推断。

对 agent 工程最直接的五条启示：其一，**键布局一旦上线就是格式契约**，要像 Sonic 那样把「只能加不能改」写成注释并配字节级金标准测试；其二，**关系类型进键首字节前先确认够用**——1 字节 256 种听起来够，但没有版本位就无法演化；其三，**冗余映射是删除能力的代价**，设计写入路径时就要把反向索引算进写放大；其四，**哈希当键要有碰撞策略**，哪怕只是记录一条碰撞计数；其五，**元数据要么可查询要么别声称它是元数据**，注释里的常量表对运维等于不存在。

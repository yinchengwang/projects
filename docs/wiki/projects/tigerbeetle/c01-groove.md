---
project: tigerbeetle
feature: groove
title: Groove 自动生成对象树与索引树
page_type: feature
schema_version: 1
refs:
  - path: src/lsm/groove.zig
    symbols: [GrooveType, ObjectTreeHelperType, UniqueKeyTreeType, IndexTreeType]
---
## 一句话职责

`GrooveType` 根据一个对象结构体自动生成「主对象树 + 唯一键树 + 二级索引树」这一族 LSM 树，并把 tombstone 编码进时间戳位。

## 机制是什么

`src/lsm/groove.zig` 第 136 行注释定义：「A Groove is a collection of LSM trees auto generated for fields on a struct type as well as custom derived fields from said struct type」。也就是说开发者只声明 `Account` / `Transfer` 这样的结构体和要索引的字段，Groove 就生成对应的树——**索引定义与对象定义同源，避免手写树与结构体漂移**。

三个关键工厂：

- `ObjectTreeHelperType(Object)`（第 25 行）：assert `Object` 必须有 `timestamp: u64` 字段；`key_from_value(value) = value.timestamp & ~tombstone_bit`，`tombstone_bit = 1 << 63`，`tombstone(value) = (timestamp & tombstone_bit) != 0`，`tombstone_from_key(timestamp)` 返回一个全零初始化的对象，只把 `timestamp | tombstone_bit` 写进去。**墓碑是一个 timestamp 最高位置 1 的全零对象**。
- `UniqueKeyTreeType(Storage, Field, table_value_count_max)`（第 52 行）：用 `UniqueKeyType(IndexType(Field))` 做键，`TableType(... .general)` 建表，返回 `TreeType(Table, Storage)`。
- `IndexTreeType(Storage, Field, ...)`（第 73 行）：用 `CompositeKeyType(IndexType(Field))`，`TableType(..., .secondary_index)`，同样返回 `TreeType`。

`IndexType(Field)` 把索引字段归一化成 `void` / `u64` / `u128`，enum 按 tag 位宽归类，`comptime` 块断言 `IndexType(u64) == u64`、`IndexType(u65) == u128` 等边界。

## 怎么实现的

**主对象树按时间戳排序。** `key_from_value` 直接取 `timestamp` 并清掉最高位，因此对象在主树里天然按创建时间有序——这与 `clock.zig` 的「时间戳是合成主键」设计对接：**集群时钟分配的时间戳直接决定 LSM 的物理顺序**。

**二级索引两种形态。** 唯一键树用 `UniqueKeyType` 处理一对一映射（如 account.id → 对象）；二级索引树用 `CompositeKeyType` 处理一对多（如 account 上的 transfer 列表），键里包含主时间戳以保证唯一。两者都通过 `TableType` 的 `.general` / `.secondary_index` 标签区分表类型，让 manifest 和 compaction 能区别对待。

**Groove 的 options 契约。** `GrooveType(Storage, Object, options)` 的 doc 注释列出 options 字段：`ids: { .tree = u16 }`（每棵树稳定且 forest 内唯一的 id）、`batch_value_count_max: { .field = usize }`（每表每批的最大 value 数）、`primary_key: [:0]const u8`（必须是 `timestamp` 或某个 unique key）、`primary_key_orphaned: bool`（是否存「无对象主键」防止复用，仅当主键不是 timestamp 时可设 true）。这些在编译期被 `ForestType` 读取来生成注册表。

**缓存与查找路径。** 源码里 `get(groove: *const Groove, key: PrimaryKey) ObjectCacheResult`（840 行）先查 `groove.prefetch_keys`，再查 `groove.objects_cache`；`prefetch_keys.get()` 的多次调用对应不同 `prefetch_key`（id/索引字段）的批量预取。注释与 `cache_map.zig` 配合把热点对象常驻内存，冷路径才下探 LSM 树。

## 关键取舍

**源码事实：** `src/lsm/groove.zig`（2013 行）`ObjectTreeHelperType` 在 25 行（`tombstone_bit = 1 << (64-1)`，`tombstone_from_key` 造全零对象）；`UniqueKeyTreeType` 在 52 行用 `.general`，`IndexTreeType` 在 73 行用 `.secondary_index`；`IndexType` 的 comptime 断言在 118-134 行；`GrooveType` 在 138 行，doc 注释列出 ids / batch_value_count_max / primary_key / primary_key_orphaned；`get` 在 840 行先查 prefetch/cache。

**架构推论：** 「索引树从结构体字段生成」把 schema 与索引定义统一到一个编译期源，杜绝手写不同步。

**架构推论：** 「tombstone 编码进 timestamp 最高位」省掉独立的删除标记字段，但牺牲了 1 bit 时间戳精度。

**架构推论：** 「主键必须是 timestamp 或 unique key」把对象缓存的键空间限定为可比较、可复用的值。

**架构推论：** 「orphaned 主键可配置」允许无对象的键占位防复用，代价是额外的键存储。

而有一处主核明显更强：**`engine/db/` 的 B-tree 二级索引可以用 `CREATE INDEX` 动态创建，`pg_index.indisvalid` 可查构建状态**；TigerBeetle 的树集合在编译期固定，新增索引要改代码重编译——换来了零运行时元数据开销，却牺牲了在线 DDL 能力。

对 agent 工程最直接的价值有五条。其一，**「索引从数据结构生成」**：agent 的检索字段应从 schema 自动生成而非手维护。其二，**「删除标记复用现有字段位」**：在紧凑数据里用高位编码状态。其三，**「主键约束编译期校验」**：agent 存储的 key 必须来自受控集合。其四，**「预取缓存分层」**：先查热点缓存再下探慢存储。其五，**「编译期固定 vs 在线可变」**：明确选择后者还是前者，不要两头不靠。
## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/lsm/groove.zig` | `GrooveType` | 对象→树族编译期工厂（2013 行文件） |
| `src/lsm/groove.zig` | `ObjectTreeHelperType` | 主树键与 tombstone 位编码 |
| `src/lsm/groove.zig` | `UniqueKeyTreeType` | 唯一键树（.general 表） |
| `src/lsm/groove.zig` | `IndexTreeType` | 二级索引树（.secondary_index 表） |

## 参考

- [TigerBeetle 源码仓库](https://github.com/tigerbeetle/tigerbeetle)
- [TigerBeetle 数据模型文档](https://tigerbeetle.com/docs/internals/data-model)
- [PostgreSQL 索引文档](https://www.postgresql.org/docs/current/indexes.html)

## 与主核 / AI 的关系

**与 PostgreSQL 的对照：** 主核 `engine/db/` 的 B-tree 二级索引靠 `CREATE INDEX` 动态建立，`pg_index.indisvalid` / `pg_index.indisready` 标记构建状态；TigerBeetle 的树集合由 `GrooveType` 在编译期固化，tombstone 是 timestamp 最高位的全零对象，靠 `snapshot_min/snapshot_max` 控制可见性。PG 的 MVCC 用 `xmin/xmax` 隐藏死元组，TigerBeetle 用 tombstone 位 + compaction 丢弃。

**对 agent 工程的启示：** 其一，检索字段从 schema 自动生成避免漂移；其二，用现有字段高位编码状态以节省空间；其三，存储 key 来自受控集合并编译期校验；其四，分层预取缓存降低慢存储访问；其五，明确选择编译期固定还是在线可变，不要两头不靠。

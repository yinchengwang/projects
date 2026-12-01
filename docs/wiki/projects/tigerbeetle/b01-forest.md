---
project: tigerbeetle
feature: forest
title: Forest 多棵树共享表池
page_type: feature
schema_version: 1
refs:
  - path: src/lsm/forest.zig
    symbols: [ForestType, TreeInfo, tree_info_for_id, table_count_max]
---
## 一句话职责

`Forest` 把多个 `Groove` 自动生成的 LSM 树注册成一个共享 table 池，并统一编排 compaction、manifest 恢复与表范围校验。

## 机制是什么

`src/lsm/forest.zig` 的 `ForestType(_Storage, groove_cfg)` 是一个编译期工厂（第 30 行）：它从 `groove_cfg` 的字段里读出所有 `Groove` 类型，构造出 `_Grooves`（一个按字段名聚合的结构体类型和 `_GroovesOptions`），然后为每棵 LSM 树生成 `TreeInfo`。`TreeInfo` 定义在 62-68 行，字段是 `Tree: type` / `tree_name` / `tree_id: u16` / `groove_name` / `groove_tree: union(enum) { objects, ids, indexes: []const u8 }`。

**编译期生成完整的树注册表。** `_tree_infos` 是一个 comptime 块：对每个 groove，先加入它的 `ObjectTree`（主对象树，tree id 取 `Groove.config.ids.timestamp`），再遍历 `Groove.IndexTrees` 加入每棵索引树（tree id 取 `Groove.config.ids.<field>`）。随后做三件事：求 `tree_id_min`、按 id 排序填入 `tree_infos_sorted`、用 `BitSetType` 断言 `tree_infos_set.full()`——**即 tree id 必须连续无空洞**。最后把名字/值喂给 `@Enum(u16, .exhaustive, &names, &values)` 生成 `_TreeID` 枚举，注释说明「Individual trees use u16 to store their own id, to avoid dependency on the entire forest」，需要时用 `tree_id_cast` 转换。

**共享 table 池。** `table_count_max = @import("tree.zig").table_count_max`。注释解释设计：「a single tree should be able to use all the tables in the forest, so the table_count_max of the forest is equal to the table_count_max of a single tree」——**池的上界按单棵树能吃满所有表来算**，这限制了表总数但对任意树都安全。

## 怎么实现的

**按 id 找树。** `tree_info_for_id(comptime tree_id: TreeID)` 用 `tree_infos[@intFromEnum(tree_id) - tree_id_range.min]` 直接索引，并 assert `tree_info.tree_id == @intFromEnum(tree_id)`。`tree_for_id(forest, tree_id)` 再用 `tree_info.groove_name` 从 `forest.grooves` 取 groove，按 `groove_tree` 的 union 标签返回 `&groove.objects` / `&groove.ids` / `&@field(groove.indexes, index_name)`——**编译期把树 id 映射到具体的字段引用，运行时没有查表开销**。

**表存在性校验。** `contains_table(forest, table)` 先 `tree_id_cast(table.tree_id)` 得到枚举，取到对应树，再用 `Tree.Manifest.TreeTableInfo.decode(table)` 解码，遍历 `tree.manifest.levels` 查找。找到时 assert 五个字段一致：`checksum` / `address` / `key_min` / `key_max` / `snapshot_min`，并允许 `tree_table.snapshot_max <= level_table.table_info.snapshot_max`——**快照上界可以更大，表示已有新版本覆盖**。

**manifest 恢复的双策略。** `verify_table_extents()` 用 `manifest_log.table_extents` 反查每张活跃表是否有 extent，并统计 `tables_count == table_extents.count()`。紧随其后的注释给出从 superblock manifest 重建 level 的两种等价策略：①按时间正序遍历 insert/update/remove；②逆序遍历并跳过已见过的表——「The manifest levels constructed by each strategy are identical」。这是恢复正确性的交叉验证点。

**compaction 编排依赖。** 文件顶部导入 `compaction.zig` 的 `ResourcePoolType`、`snapshot_min_for_table_output`、`compaction_op_min`、`compaction_block_count_beat_min`、`compaction_input_tables_max`——Forest 负责把 compaction 的节拍、资源池、快照边界接进整个树池，而具体归并逻辑在 Compaction 里。
## 关键取舍

**源码事实：** `src/lsm/forest.zig`（1107 行）`ForestType` 在 30 行，`TreeInfo` 在 62 行；comptime 块 `_tree_infos`（73-116 行）对每个 groove 加入 ObjectTree 与所有 IndexTrees，用 `BitSetType` 断言 tree id 无空洞；`table_count_max` 在 28 行，注释原话 "a single tree should be able to use all the tables in the forest"；`tree_info_for_id` 在 854 行；`contains_table` 在 892 行并断言 checksum/address/key_min/key_max/snapshot_min 五项一致；manifest 恢复双策略的注释在 941-949 行。

**架构推论：** 「编译期生成树注册表」把 tree id 的唯一性和连续性变成编译错误，而不是运行时故障。

**架构推论：** 「森林表池上界 = 单树上界」简化了容量规划，代价是单棵树理论上能吃满全部表时其它树无余量。

**架构推论：** 「快照上界只比较 <=」承认同一张表可有新旧版本共存，这是 MVCC 快照读的基础。

**架构推论：** 「双策略重建 manifest 等价」是可验证的恢复设计——两种独立算法给出同一结果才可信。

而有一处主核明显更强：**`engine/db/` 的 B-tree 索引有 `pg_index.indisvalid` / `pg_index.indisready` 这类可查询的构建状态**；TigerBeetle 的 Forest 在源码里靠 `assert` 与 `verify_table_extents` 保证一致性，但缺少 SQL 级视图让运维看到「哪张表在哪个 level、快照范围多少」——诊断要读源码和 trace。

对 agent 工程最直接的价值有五条。其一，**「注册表编译期生成」**：agent 的工具能力清单应在启动期枚举并校验唯一性。其二，**「快照上界用 <=」**：多版本状态要允许旧版本滞后。其三，**「双策略交叉验证」**：关键恢复逻辑用两种独立算法互证。其四，**「池容量按最坏单消费者算」**：共享资源池的上界要明确定义。其五，**「id 连续无空洞」**：枚举值连续让数组索引 O(1) 且可断言。
## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/lsm/forest.zig` | `ForestType` | 森林编译期工厂（1107 行） |
| `src/lsm/forest.zig` | `TreeInfo` | 树的编译期元数据（type/id/归属） |
| `src/lsm/forest.zig` | `tree_info_for_id` | id → 树信息 O(1) 映射 |
| `src/lsm/forest.zig` | `table_count_max` | 森林共享表池上界 |

## 参考

- [TigerBeetle 源码仓库](https://github.com/tigerbeetle/tigerbeetle)
- [TigerBeetle 内部文档：LSM](https://tigerbeetle.com/docs/internals/lsm)
- [PostgreSQL 系统目录：pg_index](https://www.postgresql.org/docs/current/catalog-pg-index.html)

## 与主核 / AI 的关系

**与 PostgreSQL 的对照：** 主核 `engine/db/` 的 B-tree 索引是**每表一棵、页面通过 buffer pool 共享**；TigerBeetle 的 Forest 是**多棵 LSM 树共享一个 table 池**，树 id 编译期连续编码，表在 level 间移动由 compaction 驱动。PG 用 `pg_index.indisvalid` 表示索引可查询状态，Forest 用 `snapshot_min/snapshot_max` 表示表对哪些快照可见——前者是离散状态位，后者是连续版本区间。

**对 agent 工程的启示：** 其一，能力注册表在启动期编译/枚举并校验唯一性；其二，多版本状态允许旧版本滞后（`<=` 语义）；其三，关键恢复逻辑用两种独立算法互证；其四，共享池容量按最坏单消费者定义；其五，id 连续让数组索引与断言都便宜。

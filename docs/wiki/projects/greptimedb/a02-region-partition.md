---
project: greptimedb
feature: region-partition
title: Region 与多维分区
page_type: feature
schema_version: 1
refs:
  - path: src/mito2/src/region.rs
    symbols: [MitoRegion, MitoRegionRef, RegionLeaderState]
  - path: src/partition/src/partition.rs
    symbols: [PartitionRule, PartitionBound, RegionMask]
  - path: src/partition/src/multi_dim.rs
    symbols: [MultiDimPartitionRule]
---
## 一句话职责

`MitoRegion` 是 GreptimeDB 存储层里**最小的可独立读写单元**，它把一个 region 的版本控制、SST 访问层、manifest 上下文、文件清理器、WAL provider 与统计计数收成一个对象；`PartitionRule` 则是**「一行数据该进哪个 region」的判定器**，它把分区表达式编译成 region number 的映射。两者合起来回答了时序库最核心的两个问题：**数据落在哪**、**这份数据现在是什么版本**。`MitoRegion` 不管 SQL、不管计划、不管跨节点副本；`PartitionRule` 不碰 I/O、不碰存储格式，甚至不需要知道 region 在哪个节点上——它只做表达式求值。

## 机制是什么

**`MitoRegion` 是一份「单写多读」的元数据+运行时状态聚合。** 它的文档注释直接写明了并发规则：`Writing and reading a region follow a single-writer-multi-reader rule` —— 只有该 region 所属 worker 线程能改元数据，多个读线程可以读某个具体 `version`。字段印证了这一点：`version_control: VersionControlRef` 是版本控制器（注释强调「必须在 region manifest manager 的写锁内更新版本控制」）、`access_layer: AccessLayerRef` 管 SST 的读写与删除、`manifest_ctx: ManifestContextRef` 维护 manifest、`file_purger: FilePurgerRef` 负责物理删文件、`provider: Provider` 是 log store 的本地化视图，还有 `last_flush_millis` / `last_schedule_compaction_millis` 两个原子时间戳、`topic_latest_entry_id` 与 `region_stats`。

`topic_latest_entry_id` 的注释值得单读：它记录「自上次 flush 以来 topic 的最新 entry id」，**只用于远程 WAL 剪枝**——区间 `[flushed_entry_id, topic_latest_entry_id]` 内没有属于本 region 的 WAL entry，所以可以剪到这个位置。这是「共享 WAL + 多 region」模型下必须付出的记账成本。

**`RegionLeaderState` 是一个显式的状态机。** 变体包括 `Writable`、`Staging`、`EnteringStaging`、`EndingStaging`、`Altering`、`Dropping`、`Truncating`、`Editing`、`Downgrading`，每个变体的注释都写了「写入会不会被 stall」。`RegionRoleState` 再把它包成 `Leader(state) | Follower`，并给出 `can_replay_tails()`：只有 `Writable` / `Altering` / `Editing` 的 leader 才能重放 pending tail。

**`PartitionRule` 是一个只有两个必需方法的 trait。** `partition_columns()` 给出允许参与分区的列；`find_region(values) -> Result<RegionNumber>` 按分区值找 region；`split_record_batch(&RecordBatch) -> HashMap<RegionNumber, RegionMask>` 把一个 batch 切成「每个 region 该拿哪些行」。`RegionMask` 只是 `BooleanArray` + `selected_rows` 的薄封装，提供 `select_all()` / `select_none()` / `selected_rows()`。`PartitionEvalContext` 则描述「求值时的额外输入从哪来」：`FromPayload`（直接从数据里读）与 `WithTableId { table_id }`（外部给一个 table id 覆盖 payload 里的 `__table_id`）。

**`MultiDimPartitionRule` 是主要实现。** 它的结构是 `partition_columns` + `name_to_index`（列名到下标，便于快速查）+ `regions: Vec<RegionNumber>`（与 `exprs` 等长）+ `exprs: Vec<PartitionExpr>` + `physical_expr_cache: RwLock<PhysicalExprCache>` + `eval_context`。注释点出了它与 RANGE 分区的区别：RANGE 是单维规则，多维规则**对每一列分别求值**。`PartitionExpr` 用的算子是 `RestrictedOp`，只有 `Eq / NotEq / Lt / LtEq / Gt / GtEq / And / Or` 八个——这是有意收窄的算子集，`try_from_parser` 遇到其它算子直接返回 `None`。

## 怎么实现的

**版本是 copy-on-write 的不可变快照。** `region/version.rs` 的模块注释给了读数据的正确顺序：先取 `Version`，再取 last sequence；原因是「在两步之间数据可能被 flush/compact 掉，旧 sequence 的数据会变不可见」。`VersionControl` 内部只有一个 `RwLock<VersionControlData>`，`VersionControlData` 含 `version`、`last_sequence`、`committed_sequence`、`last_entry_id`、`is_dropped`。更新序列号一律用 `max()` 单调推进（`update_last_sequence`、`set_committed_sequence`、`set_sequence_and_entry_id`），所以序列号只会前进不会回退。

**分区求值有缓存层。** `MultiDimPartitionRule` 的 `physical_expr_cache` 是 `RwLock<PhysicalExprCache>`，注释说明它缓存「物理表达式」；`PhysicalPartitionExprs` 一侧还提到 hash 维度（`iceberg_hash`）每个 batch 只算一次再追加到输入里，`exprs` 读结果而不是逐谓词重算 hash。`PartitionBound` 的 `Value` 变体标着 `Deprecated since 0.9.0`、`MaxValue` 标着 `Deprecated since 0.15.0`，只有 `Expr(PartitionExpr)` 是现行形态——这是「把分区从值域改成表达式域」留下的兼容痕迹。

**行级切分走 `RowSplitter`。** 它持一个 `PartitionRuleRef`，`split(rows)` 的三条早退分支很关键：空 rows 返回空 map；`partition_columns().is_empty()` 直接把整批放进 region 0；否则构造 `SplitReadRowHelper`，用 `col_name_to_idx` 把分区列名映射成行内下标，再逐行求 region。

**batch 级切分走 `split_record_batch`。** 返回的是 `HashMap<RegionNumber, RegionMask>`，注释明确「没有行命中的 region 可能不出现在结果里」——所以调用方不能假设 map 覆盖了全部 region。

**region 角色变更用「转移表」而不是 if 链。** `MitoRegion` 同一文件里有一个 `RegionRole` → `RegionRoleState` 的匹配表，返回 `RoleTransition::To(...)` / `Keep` / `Refuse` 三种结果；`DowngradingLeader` 对 `Writable | Staging` 放行、对 `EnteringStaging` 等中间态拒绝。`StagingLeader` 只有一条 `RegionRole::StagingLeader => RoleTransition::Keep`，注释写「Staging 只能通过它自己的工作流进入」。

## 关键取舍

**源码事实：** `MitoRegion` 的字段里同时存在 `version_control`、`access_layer`、`manifest_ctx`、`file_purger` 四个「各自能改磁盘」的组件；`region/version.rs` 的模块注释明说读数据要先取 `Version` 再取 sequence；`RegionLeaderState` 有 9 个变体且逐一标注写入是否被 stall；`RestrictedOp` 只有 8 个算子，其余返回 `None`；`PartitionBound::Value` 与 `MaxValue` 已被标注 deprecated；`MultiDimPartitionRule` 的 `physical_expr_cache` 与 hash 维度「每批只算一次」是显式的优化记账。

**架构推论：**
- **「单写多读」靠线程归属而非锁类型保证。** `MitoRegion` 的并发正确性建立在「只有属主 worker 线程会改元数据」这条纪律上，`VersionControl` 里的 `RwLock` 只是最后一道护栏。这意味着**任何绕过 worker 直接改 region 的代码都能编译通过、也多半能跑通，但在高并发下会悄悄破坏版本单调性**。
- **版本是 copy-on-write 快照，读侧永远拿一个自洽的旧视图。** 这与主核的 MVCC 快照在效果上相近，但代价不同：mito2 靠「换 `Arc<Version>`」，主核靠「保留旧版本行 + 可见性判断」。前者的旧数据必须还在磁盘上（所以删除要等 file purger 走完引用计数），后者的旧数据在堆页里。
- **分区算子集刻意收窄到 8 个。** 这是为了让 `partition/src/overlap.rs` 能对两个表达式做**可判定**的重叠判断（而不是采样估算）。算子集每多一个，重叠判定就要多写一套规则——所以「不支持 `IN`」不是遗漏，而是为了让裁剪保持可判定。
- **`PartitionBound` 从值域迁到表达式域。** `Value` 与 `MaxValue` 的 deprecated 标记说明：早期分区是「枚举边界值」，现在分区是「一组表达式」，`MultiDimPartitionRule` 的 `regions` 与 `exprs` 等长就是这个模型的直接体现。
- **region 角色转移用返回 `Refuse` 的表，而不是靠调用方判断。** 把这个判断收在 region 一侧，才能保证「任何路径进来的降级请求都走同一张表」。

**而有一处主核明显更强：** 主核 `engine/db/` 的分区（modality）与分片是**编译期与建表期就固定、且由 `tools/check_deps.sh` 的依赖方向门禁保护**的——`catalog/catalog.c` 里的分片信息与 `storage/pager.c` 的页归属是同一条链路，改一处会被门禁拦下。mito2 的分区规则是**运行期可变的**（`ALTER TABLE` 能改分区表达式，`RemapManifestsRequest` 能重映射 region），因此正确性只能靠 `partition/src/checker.rs` 与 `collider.rs` 的运行期校验来保证，没有静态门禁兜底。另一处更硬的差距是 MVCC：主核的可见性判断集中在 `txn/` 里一个地方，mito2 的可见性分散在 `region/version.rs` 的 `committed_sequence`、`flush.rs` 的 `merge_and_dedup`、`read/` 的 `dedup` 三条路径上，agent 想回答「这条数据什么时候能被查到」需要读三个文件。

## 源码落点

- `src/mito2/src/region.rs` —— `MitoRegion` 全字段与文档注释、`RegionLeaderState` 九个变体、`RegionRoleState` 与 `can_replay_tails`、`RegionRole` → `RoleTransition` 的转移表、`parse_partition_expr`。
- `src/mito2/src/region/version.rs` —— 模块注释里的读数据两步顺序、`VersionControl` 的 `RwLock<VersionControlData>` 与 `set_sequence_and_entry_id` / `freeze_mutable`。
- `src/partition/src/partition.rs` —— `PartitionRule` trait、`PartitionEvalContext`、`RegionMask`、`PartitionBound` 的 deprecated 变体。
- `src/partition/src/multi_dim.rs` —— `MultiDimPartitionRule` 字段与 `try_new` 的 `check_exprs` 开关、`PhysicalPartitionExprs` 的 hash 记账。
- `src/partition/src/expr.rs` —— `RestrictedOp` 的 8 个算子与 `try_from_parser` 的 `Option` 返回。
- `src/partition/src/splitter.rs` —— `RowSplitter::split` 的三条早退分支与 `SplitReadRowHelper`。

## 参考

- [GreptimeDB 官方文档：表分区](https://docs.greptime.com/user-guide/concepts/data-model)
- [RFC：多维分区规则](https://github.com/GreptimeTeam/greptimedb/blob/main/docs/rfcs/2024-02-21-multi-dimension-partition-rule/rfc.md)
- [GreptimeDB 源码仓库](https://github.com/GreptimeTeam/greptimedb)

## 与主核 / AI 的关系

对照主核 `engine/db/` 的分层与分区实现，这一页给出五条 agent 工程启示：

1. **「单写多读」必须写成文档注释 + 类型形状，而不是只写在提交信息里。** `MitoRegion` 用「只有属主 worker 能改」的注释 + `version_control` 的写锁提示把纪律固定下来。主核的 `latch_lock()/latch_unlock()` 是显式锁，agent 改代码时能看到；mito2 的纪律如果只活在注释里，agent 很容易写出绕过 worker 的「小优化」。
2. **状态机应该是一张返回 `Refuse` 的表，而不是一串 `if`。** `RoleTransition` 的三值返回让非法转移显式失败。主核 `db/` 里若有「只能在某状态下调用的函数」，同样应返回错误码而非静默降级。
3. **分区算子集要按下游能力收窄，而不是按 SQL 标准收窄。** `RestrictedOp` 只留 8 个，是因为 `partition/src/overlap.rs` 要能判定重叠。agent 设计 DSL 时若先按标准铺全算子，裁剪逻辑就会退化成采样近似。
4. **切分函数的「不覆盖全部 region」必须写进注释。** `split_record_batch` 的注释说明空 region 可能不出现在 map 里，调用方因此必须自己补。主核的 `db_query_*` 若返回「稀疏」结果集，同样要在头文件里写明，否则 agent 会写出「遍历返回 map 当全集」的 bug。
5. **deprecated 字段是模型演进的化石，别复用。** `PartitionBound::Value` 的 deprecated 标记配合 `serde` 的默认值，才能让旧 manifest 继续可读。主核若要改 catalog 结构，也应该「加新字段 + 保留旧字段反序列化」，而不是原地改语义。

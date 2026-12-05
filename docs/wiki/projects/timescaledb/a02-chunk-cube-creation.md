---
project: timescaledb
feature: chunk-cube-creation
title: Chunk 的超立方体切分与建表
page_type: feature
schema_version: 1
refs:
  - path: src/chunk.c
    symbols: [chunk_collision_resolve, do_dimension_alignment, do_collision_resolution, get_next_chunk_id, chunk_choose_table_name, chunk_create_object, chunk_scan_ctx_init, ts_chunk_create_table, chunk_set_replica_identity]
  - path: src/chunk.h
    symbols: [ts_chunk_create_base, ts_chunk_find_or_create_without_cuts, ts_chunk_get_by_id]
  - path: src/chunk_index.c
    symbols: [ts_chunk_index_create_all]
  - path: src/partition_chunk.c
    symbols: [ts_partition_chunk_prepare_attributes]
  - path: src/partitioning.c
    symbols: [ts_get_partition_hash, ts_get_partition_for_key]
---
## 一句话职责

把「一行数据落在哪个 chunk」算成一个候选超立方体，与所有既有 chunk 逐维求交后裁小，再物化成一张真实物理表并把元数据写进 catalog。

## 机制是什么

chunk 的创建是 TimescaleDB 里最容易写错的一段，因为它要同时满足三个互相拉扯的要求：**切片不能重叠**（否则一行会落进两个 chunk）、**对齐维不能错位**（否则按时间范围扫描会漏数据）、**已存在的切片要复用**（否则 `dimension_slice` 表会无限膨胀）。

`chunk.c` 用四个结构体把这件事拆开：`Hypercube` 是候选超立方体（每维一个 `DimensionSlice`），`ChunkScanCtx` 是一次碰撞扫描的上下文（含 `Hypertable`、`Point`、候选 `Hypercube`），`CollisionInfo` 记录最终是否找到冲突，`ChunkStub` 是从扫描里读回来的「部分 chunk」——它只带在冲突维上匹配的那些切片，未必每维都有。

「部分 chunk」这个概念是理解全段代码的钥匙。扫描用 `chunk_scan_ctx_init` 打开，用 `chunk_collision_scan` 按候选超立方体的切片去查 `dimension_slice` 表（`ts_dimension_slice_collision_scan_limit`），拿到的是「至少在一维上与我重叠」的 chunk 集合。这些 chunk 的 `cube` 里可能缺维，所以代码里到处用 `ts_hypercube_get_slice_by_dimension_id(stub->cube, dim->fd.id)` 而不是数组下标——注释明确写「The stub might not have a slice for each dimension, so we cannot use array indexing」。

对齐（alignment）与碰撞（collision）是两件不同的事，代码把它们分成两道连续扫描：

- `do_dimension_alignment` 处理**对齐维**（`dim->fd.aligned`）。对齐的含义是「每个 chunk 的时间切片起点必须是间隔的整数倍」，这样按时间范围查询时 chunk 边界整齐、可以整块跳过。所以即便一个 stub 与候选立方体并非完全碰撞，只要在某个对齐维上重叠，也要裁一刀。
- `do_collision_resolution` 处理**完全碰撞**。它先检查 `stub->cube->num_slices != space->num_dimensions`，维数不全直接 `CHUNK_IGNORED`——因为部分 chunk 说明只在一部分维上撞了，不属于「同一切片空间已被占用」。

`chunk_collision_resolve` 把两道扫描串起来，注释解释了顺序的理由：「We perform alignment first as that might actually resolve chunk collisions.」——对齐裁切有可能顺手把碰撞也解掉，所以先对齐再判碰撞是省事而非随意的。

还有一条更早的优化藏在注释里：「Note that slice reuse (case 1) happens already when calculating the tentative hypercube for the chunk, and is thus already performed once reaching this function.」也就是说，候选立方体在算出来的时候就已经尽量复用了既有切片（按坐标查已存在的 `dimension_slice`），到这里只需要处理「新切片与老切片重叠」这一种情况。

## 怎么实现的

入口链是 `ts_chunk_create_table` → `ts_chunk_find_or_create_without_cuts` → 算立方体 → `chunk_collision_resolve` → `chunk_create_object` → 建表 + 写 catalog。名字里的 `without_cuts` 是历史包袱：裁切已经挪到 `chunk_collision_resolve` 里统一做。

id 分配很直接：`get_next_chunk_id()` 调 `ts_catalog_table_next_seq_id(catalog, CHUNK)`，注释没有多余解释——chunk id 是 catalog 序列，不是 PG 的 Oid。命名则由 `chunk_choose_table_name` 决定：没给显式表名时用 `psprintf("%s_%d_chunk", prefix, chunk_id)`，其中 `prefix` 来自 `ht->fd.associated_table_prefix`，并检查 `strlen(name) >= NAMEDATALEN` 就报 `ERRCODE_NAME_TOO_LONG`——这个检查是必要的，因为超表前缀由用户指定，接上 id 后很容易超 63 字符。

`chunk_create_object` 只做三件事：`ts_chunk_create_base(chunk_id)` 造一个空壳，填 `hypertable_id`，挂上 `cube` 和 `hypertable_relid`。它刻意**不**做任何 DDL——注释写「The chunk object is then used to create the actual chunk table and update the metadata separately」，把「描述」和「建表」分开。

真正建表在 `ts_chunk_create_table` 之后：`set_attoptions` 把超表上的列级选项（`ALTER TABLE ... ALTER COLUMN SET attribute_option` 与 `SET STATISTICS`）逐列复制到 chunk，并且显式跳过 `pg_attver`（注释「Skip the attribute version, it is maintained by PostgreSQL」）；`chunk_create_table_constraints` 补上维度约束；`ts_chunk_index_create_all` 把超表上的每个索引在 chunk 上重建一遍；`chunk_set_replica_identity` 让 chunk 的 `relreplident` 与主表一致——它在发现 `REPLICA_IDENTITY_INDEX` 时会用 `RelationGetReplicaIndex(ht_rel)` 而不是直接读 `rd_replidindex`，注释说是为了保证在任何 relcache 失效之后索引列表都已加载。

闭维（哈希分区）走另一套：`ts_get_partition_for_key` / `ts_get_partition_hash` 把值映射到 `[0, num_slices)` 的槽位，`ts_partition_chunk_prepare_attributes` 在建 chunk 前准备分区属性。闭维的切片是一次性预算好的，所以不需要 collisions 那套动态裁切。

还有一处细节：`prepare_cube_slices_for_chunk` 会把 `cube->slices[i]->fd.id` 清零、把 `fd.chunk_id` 设成新 id。清零的意义是「这些切片要么是新插入的，要么已经被别的 chunk 复用过，不能沿用旧 id」——切片与 chunk 是多对多关系，靠 `dimension_slice_id` 关联，而不是谁拥有谁。

## 关键取舍

**源码事实：** `src/chunk.c` 里 `chunk_collision_resolve` 的注释写「We perform alignment first as that might actually resolve chunk collisions.」；`do_dimension_alignment` 里有注释「The stub might not have a slice for each dimension, so we cannot use array indexing」；`do_collision_resolution` 的第一句判断是 `stub->cube->num_slices != space->num_dimensions || !ts_hypercubes_collide(...)` 就返回 `CHUNK_IGNORED`，并在每次裁切后重查 `ts_hypercubes_collide`，注释「Redo the collision check after each cut since cutting in one dimension might have resolved the collision in another」；`chunk_choose_table_name` 里有 `strlen(name) >= NAMEDATALEN` 的长度检查。

**架构推论：** 把「候选立方体 → 裁切 → 建表」拆成两个阶段，是为了让**裁切失败不产生任何物理副作用**。chunk 表一旦建出来就是一张真表，重命名、删表、复制索引都贵；先算完最终立方体再建表，等于把「最可能出错的计算」放在「最贵的操作」前面。

**架构推论：** `ChunkStub`（部分切片）这个中间表示是在为「按维独立匹配」付代价：扫描只能按单维建索引，跨维多维精确匹配在 SQL 层做不到，所以必须「先粗查再逐维细判」。这也解释了为什么代码里到处按 dimension id 查切片而不是按下标。

**架构推论：** chunk 表名带 chunk id（`_hyper_2_1_chunk` 形态）是个有意的选择：它让表名全局稳定、可推导，不随大小写折叠或重命名变化；代价是表名对人类不友好，且 `NAMEDATALEN` 限制会限制用户指定的前缀长度。

**架构推论：** 索引在 chunk 上重建（`ts_chunk_index_create_all`）而不是共享，是 PG 分区模型逼出来的：每个 chunk 是独立 `Relation`，索引不能跨表复用。这带来「N 个 chunk × M 个索引」的 catalog 膨胀，也是 TimescaleDB 在大 chunk 数下 catalog 开销显著的原因之一。

**而有一处主核明显更强：** 分块边界是自描述且可审计的。。 主核 `engine/db/` 的时序模态把分区目录写成 `ts_dir` 里的显式条目（`ts_dir_get` / `ts_dir_count` / `ts_dir_update`），窗口区间与所属文件一一对应，`ts_prune` 直接读它做裁剪；TimescaleDB 的「哪一片属于哪个 chunk」散落在 `dimension_slice.chunk_id` 与 `chunk_constraint` 两处，想知道一个 chunk 的完整边界得 join 三张表——审计一个 chunk 的真实覆盖范围比主核麻烦。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/chunk.c` | `chunk_collision_resolve` | 对齐扫描 + 碰撞扫描的串行入口 |
| `src/chunk.c` | `do_dimension_alignment` | 对齐维上的裁切 |
| `src/chunk.c` | `do_collision_resolution` | 全维碰撞上的裁切，每刀后重判 |
| `src/chunk.c` | `chunk_scan_ctx_init` | 打开一次碰撞扫描上下文 |
| `src/chunk.c` | `get_next_chunk_id` | 从 catalog 序列取 chunk id |
| `src/chunk.c` | `chunk_choose_table_name` | `prefix_id_chunk` 命名 + `NAMEDATALEN` 检查 |
| `src/chunk.c` | `chunk_create_object` | 由立方体造 Chunk 空壳（不做 DDL） |
| `src/chunk.c` | `ts_chunk_create_table` | 物化成物理表 |
| `src/chunk.c` | `chunk_set_replica_identity` | chunk 复制主表的 replica identity |
| `src/chunk.h` | `ts_chunk_create_base` | Chunk 结构体分配 |
| `src/chunk.h` | `ts_chunk_find_or_create_without_cuts` | 建 chunk 主入口 |
| `src/chunk.h` | `ts_chunk_get_by_id` | 按 id 取 Chunk |
| `src/chunk_index.c` | `ts_chunk_index_create_all` | 在 chunk 上重建超表的全部索引 |
| `src/partition_chunk.c` | `ts_partition_chunk_prepare_attributes` | 闭维分区的列属性准备 |
| `src/partitioning.c` | `ts_get_partition_hash` / `ts_get_partition_for_key` | 哈希闭维的槽位映射 |

## 参考

- [TimescaleDB 源码：chunk.c](https://github.com/timescale/timescaledb/blob/main/src/chunk.c)
- [TimescaleDB 源码：hypercube.c](https://github.com/timescale/timescaledb/blob/main/src/hypercube.c)
- [TimescaleDB 官方文档：Chunks](https://docs.timescale.com/use-timescale/latest/hypertables/about-hypertables/)
- [TimescaleDB 官方文档：create_hypertable 与分区配置](https://docs.timescale.com/api/latest/hypertable/create_hypertable/)

## 与主核 / AI 的关系

**扩展式时序 vs 自研内核，这一段差别最典型：谁决定「一块数据放在哪」。**

TimescaleDB 的 chunk 是**真实的 PostgreSQL 表**。它有 `Oid`、有 `relfilenode`、能被 `VACUUM`、能被 `pg_dump`、能被任何 PG 工具看见；代价是每建一个 chunk 要写一堆 catalog（`pg_class`、`pg_attribute`、`pg_index`、`pg_constraint` 加上 TimescaleDB 自己的 `chunk`、`dimension_slice`、`chunk_constraint`），并且所有这些写都在**用户事务里**——建 chunk 的开销直接计入插入延迟。所以代码里处处是「先算清楚、再少写」的策略：`chunk_create_object` 不做 DDL、`without_cuts` 把裁切挪走、`prepare_cube_slices_for_chunk` 一次性把切片 id 处理完。

主核 `engine/db/` 的时序分区是**目录条目**而不是表。`ts_dir` 里一条记录就代表一个分区（带窗口与文件指针），建分区不需要碰系统表、不需要重建索引，`ts_am_insert` 直接按窗口找到分区写入。代价是分区不能单独 `SELECT`、不能单独 `VACUUM`、没有独立的权限粒度——它只是存储层的分段。

**这个取舍的分界线是「SQL 可见性」。** TimescaleDB 选了「chunk 是表」，于是继承了 PG 的一切（权限、复制、VACUUM、统计、外键、触发器）但也继承了它们的成本；主核选了「分区是存储概念」，于是写路径极轻但查询/运维面要自己补。

第二处差别在**切分算法**。TimescaleDB 的 `do_collision_resolution` 是「逐维裁、每裁一刀重判一次碰撞」，最坏情况是 O(维数²) 次求交；它必须这么写，因为切片会随数据增长而动态细分。主核的 `ts_prune` 只做「窗口是否相交」的单维判断，因为它的分区窗口是单调递增预分配、不会细分。

第三处差别在**索引**。TimescaleDB 每个 chunk 都要 `ts_chunk_index_create_all` 重建索引；主核的分区共享同一套 B-tree（`index/btree.c`），不需要按分区重建——省了大量 catalog 与空间，代价是不支持「某些分区单独不建索引」。

对 agent 工程的启示有五条。其一，**把最贵的操作放在最可信的计算之后**：先算最终边界再建表。其二，**中间表示要允许「部分信息」**：`ChunkStub` 的缺维设计避免了为完整信息付代价。其三，**加一个单调的安全阀**：`NAMEDATALEN` 检查、id 序列、`Assert(chunk_id > 0)` 这类断言比事后排错便宜得多。其四，**「复用」比「新建」优先**：切片复用、属性复制、索引复制都是为了避免同一份元数据出现两个真相。其五，**想清楚对象是「表」还是「目录条目」**——这个决定会传导到权限、备份、监控、成本模型的每一处。

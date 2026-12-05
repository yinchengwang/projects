---
project: timescaledb
feature: hyperspace-dimension
title: Hyperspace 与 N 维分区空间
page_type: feature
schema_version: 1
refs:
  - path: src/dimension.h
    symbols: [Hyperspace, Dimension, DimensionSlice, DimensionType, DIMENSION_TYPE_OPEN, DIMENSION_TYPE_CLOSED, DEFAULT_CHUNK_TIME_INTERVAL, HYPERSPACE_SIZE, POINT_SIZE, Point]
  - path: src/dimension.c
    symbols: [ts_hyperspace_calculate_point, ts_dimension_calculate_default_slice, calculate_open_range_default, calculate_closed_range_default, hyperspace_create, ts_point_create]
  - path: src/dimension_slice.c
    symbols: [ts_dimension_slice_create, ts_dimension_slices_collide, ts_dimension_slice_cut, ts_dimension_slice_scan_iterator_create]
  - path: src/hypercube.c
    symbols: [ts_hypercube_calculate_from_point, ts_hypercubes_collide, ts_hypercube_get_slice_by_dimension_id]
  - path: src/hypertable.c
    symbols: [ts_hypertable_create_from_info, hypertable_insert, ts_hypertable_get_by_id]
  - path: src/hypertable.h
    symbols: [Hypertable, FormData_hypertable]
---
## 一句话职责

用 `Hyperspace` 描述一张超表在若干维上的切分方式，并把任意一行数据算成一个 `Point`，再映射到每一维上唯一的 `DimensionSlice`。

## 机制是什么

TimescaleDB 不发明新的存储引擎，它发明的是**「一张逻辑表 + 一套分区坐标系」**。坐标系就是 `Hyperspace`：`dimension.h` 里的结构体只有 `hypertable_id`、`num_dimensions` 和一个柔性数组 `dimensions`，配套的 `HYPERSPACE_SIZE(num_dimensions)` 宏按 `sizeof(Hyperspace) + sizeof(Dimension) * num_dimensions` 一次算完大小。这张表有多少维，就在分配时定死，之后不再变——`ts_hypertable_set_num_dimensions` 是唯一的改法，且只在建表流程里调用。

每一维是 `Dimension`，它包着一个 `FormData_dimension` 目录元组。维有两种本质不同的类型，由 `DimensionType` 枚举区分：`DIMENSION_TYPE_OPEN` 是「开区间」，只由宽度 `interval_length` 定义，切片按需生成——时间维就是这一类；`DIMENSION_TYPE_CLOSED` 是「闭区间」，必须先把整段范围切成固定数量的 `num_slices` 份，哈希分区的空间维属于这一类。枚举里还有 `DIMENSION_TYPE_STATS` 与 `DIMENSION_TYPE_ANY`：前者用于「非分区列但记录了 chunk 级统计」的伪维（配合 `chunk_column_stats`），后者只是查询时的通配。头文件里给了两个宏 `IS_OPEN_DIMENSION` 与 `IS_CLOSED_DIMENSION`，全仓的判断都走它们，不直接比较枚举——这是把「维度种类的语义」收在一处的做法。

切片是 `DimensionSlice`：`{dimension_id, range_start, range_end}` 三元组，两端都是闭的 int64。之所以统一成 int64，是因为 TimescaleDB 把 timestamp、date、int2/int4/int8、uuid 全部映射到内部 int64 表示上（`IS_VALID_OPEN_DIM_TYPE` 就是这三类类型的并集判断），于是「按时间切」和「按整数切」共用同一套比较、求交、切分代码。

坐标系里有三个尺寸宏值得注意。`DEFAULT_CHUNK_TIME_INTERVAL` 定义为 `USECS_PER_DAY * 7`，注释直接写 `/* 7 days */`——时间维默认一周一个 chunk。整数维没有全局默认，而是按类型给三档：`DEFAULT_SMALLINT_INTERVAL` 10000、`DEFAULT_INT_INTERVAL` 100000、`DEFAULT_BIGINT_INTERVAL` 1000000。这三个数字不是随意的：它们保证默认切片数量级相近，不会让 int2 维切出几百万个 chunk。`POINT_SIZE(cardinality)` 则是 `Point` 的变长分配尺寸，`Point` 本身只有 `int16 cardinality` 加柔性数组 `coordinates`。

## 怎么实现的

建表入口是 `ts_hypertable_create_from_info`，它把「把普通表变成超表」写成一串防守检查，顺序本身就是设计：

先做 `if_not_exists` 的快速返回（`ts_is_hypertable` 一次判断，注释写「quick exit in the easy if-not-exists case to avoid all locking」），再查属主，然后 `table_open(table_relid, AccessExclusiveLock)` 拿排他锁，注释解释了为什么必须是 `AccessExclusiveLock` 而不是更弱的锁：它要能和自身冲突、和 `RowExclusive` 冲突（阻止并发插入），又要覆盖数据迁移里的 `TRUNCATE`，否则会出现锁升级从而可能死锁。拿到锁之后**重新检查一遍**是否已是超表——这是典型的「锁前乐观、锁后复验」。

接着是一串「哪些表不能当超表」的判断：`RELKIND_PARTITIONED_TABLE` 需要 `ts_guc_enable_partitioned_hypertables` 打开，且错误信息里明说「It is not possible to turn partitioned tables into hypertables」；不能是 publication 成员；不能带不支持的约束；非空表必须显式 `migrate_data => true`；继承表、临时表、带 rule 的表一律拒绝。这些检查全部通过后才写目录：`hypertable_insert` 落一行 `_timescaledb_catalog.hypertable`，维数按 `DIMENSION_INFO_IS_SET(closed_dim_info) ? 2 : 1` 决定；然后从缓存里取回 `Hypertable`，调 `ts_dimension_add_from_info` 把维写进 `_timescaledb_catalog.dimension`；再刷新缓存、验证既有索引、挂表空间、建默认索引，最后如果表里有数据就 `timescaledb_move_from_table_to_chunks` 搬进 chunk。

切片计算分两条路，都收在 `ts_dimension_calculate_default_slice` 里，按 `IS_OPEN_DIMENSION` 分派。开维走 `calculate_open_range_default`：正数时 `range_start = (value / interval_length) * interval_length`，然后加 `dim_end - range_start < interval_length` 的溢出保护，溢出就把 `range_end` 拉到 `DIMENSION_SLICE_MAXVALUE`；负数时先算 `range_end = ((value + 1) / interval_length) * interval_length`（注意 `+1`，因为区间两端都闭，要把边界值归到前一片），再做下溢保护。这段代码把「整数除法的截断方向」和「闭区间端点归属」两个坑都显式写出来了。

闭维走 `calculate_closed_range_default`：`interval = calculate_closed_range_interval(dim)`，`last_start = interval * (num_slices - 1)`；`value >= last_start` 时把余量全塞进最后一片（`range_end = DIMENSION_SLICE_MAXVALUE`，注释「put overflow from integer-division errors in last range」）；最后一句 `if (0 == range_start) range_start = DIMENSION_SLICE_MINVALUE;` 让第一片向下吞掉所有负值。

单个 `Point` 到切片的映射由 `ts_hyperspace_calculate_point` 完成，它按维序逐维取值、调 `ts_dimension_calculate_default_slice`，攒成一个 `Hypercube`（`ts_hypercube_calculate_from_point`）。碰撞判断则成对出现：`ts_dimension_slices_collide` 判断两片是否重叠，`ts_hypercubes_collide` 判断两个超立方体是否在**所有**维上都重叠；`ts_dimension_slice_cut` 则是把一片按给定坐标裁掉一段，它是 chunk 切分的核心操作。

还有一个容易被忽略的约束：`ts_hypercube_get_slice_by_dimension_id` 存在的原因，是 stub（扫描得到的部分 chunk）里的 `cube` **不保证每一维都有切片**，所以不能用数组下标访问，必须按 dimension id 查。

## 关键取舍

**源码事实：** `src/dimension.h` 里 `DEFAULT_CHUNK_TIME_INTERVAL` 定义为 `(USECS_PER_DAY * 7)` 并注释 `/* 7 days */`；`HYPERSPACE_SIZE` 与 `POINT_SIZE` 都是「结构体头 + 柔性数组」的手算尺寸；`DimensionType` 只有四个取值，其中 `DIMENSION_TYPE_STATS` 专供 `chunk_column_stats` 这类伪维；`calculate_closed_range_default` 里有一句 `if (0 == range_start) range_start = DIMENSION_SLICE_MINVALUE;` 和一行注释 `/* put overflow from integer-division errors in last range */`；`ts_hypertable_create_from_info` 里 `table_open(table_relid, AccessExclusiveLock)` 上方有整整一段注释解释为何不能降级锁级别。

**源码事实：** 时间维与空间维共用一套闭区间 int64 切片，区别只在「切片是否预先生成」：开维按需生成、可无限延伸，闭维必须先定死 `num_slices`。

**架构推论：** 用 int64 统一所有可分区类型，是拿「类型表达力」换「算法复用」——比较、求交、切分、索引查找只写一份。代价是类型信息必须靠 `Dimension.fd.column_type` 之外的东西记住，`ts_time_get_min` / `ts_time_get_max` 这类函数成了必须有的一层适配。

**架构推论：** 把「一张表切成多少片」做成**目录里的数据**而不是内存结构，意味着重启后分区布局完全从 catalog 重建；`hypertable` + `dimension` + `dimension_slice` + `chunk` 四张表就是全部真相。这让崩溃恢复免费，但每次规划查询都要走一遍 catalog 扫描或缓存。

**架构推论：** 默认 chunk 间隔取「一周」是按「单 chunk 索引能装进内存」倒推的经验值，而不是按行数或字节数自适应。`ts_stats` 子系统后来补了自适应（`chunk_sizing_func`），但默认值始终是一周——保守的默认值对扩展来说比激进的自适应更重要。

**而有一处主核明显更强：** 分区元数据的可查询性。。 主核 `engine/db/` 的时序模态（`src/modalities/ts/`）自带 `db_ts_part_count`、`db_ts_partition` 与 `ts_prune_part_info` 这组接口，分区窗口与行数是能被直接读出来的公开事实；TimescaleDB 的 `DimensionSlice` 虽然信息更全，却只能通过 `_timescaledb_catalog` 内部表或 `show_chunks` 间接观察，缺一层「分区布局健康度」的自查面。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/dimension.h` | `Hyperspace` / `Dimension` / `DimensionSlice` | 分区坐标系的三层结构体 |
| `src/dimension.h` | `DIMENSION_TYPE_OPEN` / `DIMENSION_TYPE_CLOSED` | 开维（按需生成切片）与闭维（预切固定片数） |
| `src/dimension.h` | `DEFAULT_CHUNK_TIME_INTERVAL` | 时间维默认一周一 chunk |
| `src/dimension.h` | `HYPERSPACE_SIZE` / `POINT_SIZE` | 柔性数组的手算分配尺寸 |
| `src/dimension.c` | `calculate_open_range_default` | 开维切片计算，含上下溢保护 |
| `src/dimension.c` | `calculate_closed_range_default` | 闭维切片计算，余量塞最后一片 |
| `src/dimension.c` | `ts_dimension_calculate_default_slice` | 按维类型分派到上面两支 |
| `src/dimension.c` | `ts_hyperspace_calculate_point` | 行 → N 维点 |
| `src/dimension_slice.c` | `ts_dimension_slice_create` / `ts_dimension_slice_cut` | 切片创建与裁切 |
| `src/dimension_slice.c` | `ts_dimension_slices_collide` | 单维求交 |
| `src/hypercube.c` | `ts_hypercube_calculate_from_point` | 点 → 各维切片组合 |
| `src/hypercube.c` | `ts_hypercubes_collide` | 全维求交（chunk 碰撞判定） |
| `src/hypercube.c` | `ts_hypercube_get_slice_by_dimension_id` | 部分 chunk 的按维取切片 |
| `src/hypertable.c` | `ts_hypertable_create_from_info` | 建超表的完整检查与目录写入 |
| `src/hypertable.c` | `hypertable_insert` | 写 `_timescaledb_catalog.hypertable` |

## 参考

- [TimescaleDB 源码：dimension.h](https://github.com/timescale/timescaledb/blob/main/src/dimension.h)
- [TimescaleDB 源码：dimension_slice.c](https://github.com/timescale/timescaledb/blob/main/src/dimension_slice.c)
- [TimescaleDB 官方文档：Hypertables](https://docs.timescale.com/use-timescale/latest/hypertables/)
- [TimescaleDB 官方文档：About hypertables and chunks](https://docs.timescale.com/use-timescale/latest/hypertables/about-hypertables/)

## 与主核 / AI 的关系

**扩展式时序 vs 自研内核，第一层差别在「坐标系归谁管」。** TimescaleDB 的 `Hyperspace` 是 PostgreSQL catalog 里的四张表（`hypertable` / `dimension` / `dimension_slice` / `chunk`），它必须寄生在 PG 的 `Relation`、`Oid`、`HeapTuple`、`Snapshot` 之上——所有切片查找都要走 `ts_scan_iterator` 和 MVCC 快照。主核 `engine/db/` 的时序模态是**自持的**：`src/modalities/ts/ts_dir.c` 自己维护分区目录 `ts_dir`，`ts_prune.c` 直接用 `ts_store_part_info` 读窗口，不经过 SQL 层。前者换来「分区元数据天然事务化、天然有权限检查」，代价是每次分区查找都可能触发一次 catalog 索引扫描；后者换来「裁剪路径上没有 SQL 开销」，代价是分区目录的一致性得自己用 WAL 保证（`ts_dir_wal`）。

**第二层差别在「切分算法在哪一层」。** TimescaleDB 的切片是**闭区间 int64 三元组**，切分是一维一维裁（`ts_dimension_slice_cut`），碰撞是全维求交（`ts_hypercubes_collide`），这套抽象支持任意维数与哈希闭维，代价是「切一个 chunk 可能要切很多刀」（`do_collision_resolution` 里每切一刀都要重算一次碰撞）。主核的时序分区是**时间窗口 + TTL**，`ts_prune` 只做「窗口是否相交」的单维判断，`ts_ttl_expire` 整分区回收——表达能力弱得多，但单维判断的复杂度是常数。

**第三层差别在「默认值从哪来」。** TimescaleDB 默认一周一 chunk 是硬编码常量，自适应要另配 `chunk_sizing_func`；主核的 `ts_seal` 采用「封窗」模型，分区大小由写入节奏决定而非预设宽度。前者可预测、可解释，后者不需要用户调参但边界不透明。

对 agent 工程的启示有五条。其一，**把「空间」和「空间里的对象」分成两层建模**（`Hyperspace` vs `Hypercube`），比直接把分区规则塞进表定义更耐改。其二，**类型统一到最小公倍数**（这里是一切转 int64）能省掉大量重复代码，但必须同时提供 min/max/加法这类适配函数。其三，**加锁后必须复验前置条件**——`table_open(AccessExclusiveLock)` 之后重新 `ts_is_hypertable` 是廉价且必要的纪律。其四，**默认值宁保守不激进**：一周一 chunk 错了只是慢，自适应错了可能让元数据爆炸。其五，**给分区布局留一个可查询面**：主核的 `db_ts_part_count` 比 TimescaleDB 的纯 catalog 观察更利于 agent 自诊断。

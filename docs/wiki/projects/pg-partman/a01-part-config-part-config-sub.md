---
project: pg_partman
feature: part-config-part-config-sub
title: part_config 与 part_config_sub 的配置字段布局
page_type: feature
schema_version: 2
refs:
  - path: sql/tables/tables.sql
    symbols: [part_config, part_config_sub, part_config_sub_sub_parent_fkey, part_config_type_idx, check_epoch_type]
  - path: sql/functions/create_partition.sql
    symbols: [create_partition, sub_control, sub_maintenance_role]
  - path: sql/functions/create_sub_partition.sql
    symbols: [create_sub_partition, sub_default_table, sub_control_not_null]
  - path: sql/functions/check_subpart_sameconfig.sql
    symbols: [check_subpart_sameconfig, sub_maintenance_order, sub_control_not_null]
  - path: sql/functions/create_partition_time.sql
    symbols: [create_partition_time, sub_retention_keep_table, retention_keep_publication]
  - path: sql/functions/run_maintenance.sql
    symbols: [v_tables_list_sql, maintenance_order, automatic_maintenance]
---

# part_config 与 part_config_sub 的配置字段布局

## 先讲个场景

你接手一套已经在跑的分区库。业务方抱怨"上个月的数据查不到"，你去翻子表，发现 `orders_2026_09` 确实在，但里面空空如也——数据全堆在 `orders_default` 里。你要回答的问题不是"哪个函数坏了"，而是"这套分区集的配置到底是什么样"：间隔是几天、预留几张、保留多久、控制列是哪一列、附加约束列有没有设、默认表的数据要不要算进判断。

在旧的继承式分区时代，这些答案分散在触发器、视图、外键和一堆命名约定里，你得读三条 DDL 才能拼出完整策略。pg_partman 的做法是把它们全部收进一张表：一行 = 一个分区集，一列 = 一个策略维度。于是上面那个问题变成一句 `SELECT * FROM partman.part_config WHERE parent_table = 'public.orders'`。**运维的第一反应从"去读代码"变成"去读配置行"，这是这两张表存在的全部理由。**

但只有一张表是不够的。分区套分区时（按周分区，每个子表再按 `tenant_id` 分），每个子表都需要一套自己的间隔与保留期；如果把这些策略也塞进 `part_config`，那么"一个分区集"这个概念就有两个不同的粒度混在同一张表里，`WHERE parent_table = ...` 再也说不清你要找的是哪一层。pg_partman 的答案是**第二张表 + 一条外键**：`part_config` 记录主分区集，`part_config_sub` 记录"某个分区集的孩子们该怎么分"，用 `sub_parent` 指回 `part_config.parent_table`。

这一页讲的就是这两张表的字段布局：31 列和 28 列分别承担什么，为什么列名是机械的 `sub_` 前缀，为什么那个外键晚绑到事务结束才校验，以及**每一列到底由谁写、什么时候写**。最后一点是这一页真正的重点——pg_partman 的 31 个字段不是同一时刻被写好的，它们分成四批，来自四个不同的代码位置，其中有两列任何函数都不会替你写。

## 一句话职责

`part_config` 是分区集的唯一真身表：主键 `parent_table`（形如 `schema.table` 的文本）标定一个分区集，其余 30 列把"按什么分、分多粗、预建几张、留多久、附加哪些约束、维护顺序、当前是否在被撤销"全部写成数据，**并额外承载四个运行时标志位**；`part_config_sub` 是它的从表，主键 `sub_parent` 同时就是外键，28 列里 25 列是 `part_config` 同名列加 `sub_` 前缀的镜像，另加 3 列只在子分区语义下存在。

## 机制是什么

### 它解决什么

三个具体问题，每一个都对应一类真实事故：

1. **策略必须可查询、可审计、可批量改**。如果间隔、预建数、保留期散落在函数参数和命名约定里，那么"把这 40 个分区集全部改成预建 8 张"就只能写脚本解析表名。进了表之后它是一句 `UPDATE ... SET premake = 8`，而且改完立刻能被下一次 `run_maintenance()` 读到——维护函数启动时读的是表的当前内容，不是创建时固化的参数。
2. **运维对象和执行对象必须解耦**。`create_partition()` 的参数有十七个，全塞进一个调用里既难读也难复用。表把"一次性输入"变成"持久状态"：创建时写进去的那 15 列从此不再需要人记，后续的创建、回收、约束、回填全部从表里取值。这是"参数即配置、配置即数据"的直接收益。
3. **子分区必须有自己的策略，但不能是第二套语法**。`part_config_sub` 用机械的 `sub_` 前缀镜像 `part_config` 的列名，好处是**一个分区的配置语义在多一层嵌套后仍然一眼可读**：`retention` 和 `sub_retention` 是同一件事的两个层级，不需要查文档确认它们是不是同一套取值规则。代价是列名冗长，收益是映射关系不需要记忆。

### 它不解决什么

四条明确的边界：

- **不保证配置与磁盘现实一致**。表里写 `partition_interval = '1 day'`，不代表子表边界真的是一天；子表边界存在 `pg_class.relpartbound` 里，`show_partition_info()` 要去反解那段文本才能拿到真实起止值。配置是**意图**，目录是**事实**，两者可能因为手工 DDL 而分叉。
- **不约束"配置是否合理"**。`premake` 只有 `> 0` 这一条检查，`retention` 完全没有任何检查（它是 `text`，靠运行时 `::interval` 或 `::bigint` 转换时才可能失败）。一张配置行可以完全语法合法而语义荒谬，比如保留期比预建窗口还短，结果是刚建出来的子表下一轮就被回收。
- **不记录历史**。一行配置只有当前值，没有版本、没有审计、没有"谁在什么时候把 premake 从 4 改成 8"。要看历史只能靠 `pg_jobmon` 这类外部扩展，或者数据库自身的日志。
- **不负责把自己的变更传播到已存在的子表**。改 `retention` 之后，已经建好的子表不会重算边界；改 `constraint_cols` 之后，已有子表的约束要等 `apply_constraints()` 下次跑到才会更新。表是状态的权威，但不是触发器。

### 上下游是谁

- **上游**：`create_parent()` 与 `create_partition()` 是写入主入口（前者只是后者的向后兼容别名，逐参数转发）；`create_sub_partition()` 与 `create_sub_parent()` 负责写子配置，且**先写 `part_config_sub` 再写 `part_config`**。
- **下游**：`run_maintenance()` 一次性把整表扫成一份快照（只取 `automatic_maintenance = 'on'` 且 `undo_in_progress = false` 的行，按 `maintenance_order` 升序、NULL 排最后）；`create_partition_time()` 与 `create_partition_id()` 反查配置来决定子表边界；`drop_partition_time()` 与 `drop_partition_id()` 反查 `retention` 系列来决定回收动作。
- **邻居**：`pg_catalog` 的 `pg_class` / `pg_partitioned_table` / `pg_inherits` 是"事实来源"，配置表只存意图；`pg_jobmon`（可选）挂在这条链上做审计。

<figure class="wiki-viz" data-viz="pgpartman-config-struct" data-kind="struct-layout" data-title="两张配置表的 31 列与 28 列按声明顺序排布：哪列必填、哪列有默认、哪列是 sub_ 前缀镜像"></figure>

## 数据结构长什么样

### part_config 的 31 列

列顺序本身就是信息：**必填的策略核心在最前，可选的调优项在中间，运行时状态压在最后**。`parent_table` 是第一列也是主键，类型 `text`，取值必须是 `schema.table` 两段式——`create_partition()` 开头就用 `string_to_array` 检查段数，一段报"必须带 schema 限定"，三段报"不支持名字里带句点"。所以主键不是 `regclass` 而是文本，代价是类型安全靠函数校验，收益是这张表可以被 `pg_dump` 原样搬走、重建后仍然有效。

17 个 `NOT NULL`，16 个带 `DEFAULT`，两个数字并不重合：带默认值的 16 列里有 3 列（`inherit_privileges`、`detach_before_drop`、`maintenance_role`）是可空的，而 17 个必填列里有 13 列自带默认值。交叉下来，**真正"必须由调用方给出"的只有 `parent_table`、`control`、`partition_interval`、`partition_type` 这四列**——其余必填项都有兜底。这个设计让最常见的 `create_parent('public.orders', 'created_at', '1 day')` 三参数调用能成立，而不是强迫你填十七个参数（`partition_type` 也有默认值 `'range'`，但它是函数参数默认，不是列默认）。

| 组 | 列 | 谁写 |
|---|---|---|
| 身份 | `parent_table`（主键）、`control` | `create_partition()` 的 `INSERT` |
| 分法 | `partition_interval`、`partition_type`、`epoch`、`time_encoder`、`time_decoder`、`datetime_string`、`date_trunc_interval` | 同一个 `INSERT`，其中 `datetime_string` 由 `calculate_time_partition_info()` 算出来 |
| 节奏 | `premake`、`infinite_time_partitions`、`automatic_maintenance`、`maintenance_order` | 同一个 `INSERT` |
| 保留 | `retention`、`retention_schema`、`retention_keep_table`、`retention_keep_index`、`retention_keep_publication`、`detach_before_drop` | 混合：`retention` 与 `retention_keep_index` 只能手改 |
| 属性与约束 | `template_table`、`inherit_privileges`、`constraint_cols`、`constraint_valid`、`optimize_constraint`、`jobmon` | 同一个 `INSERT`，或子配置回写 |
| 运行时 | `sub_partition_set_full`、`undo_in_progress`、`maintenance_last_run`、`async_partitioning_in_progress` | `run_maintenance()`、`undo_partition()`、`partition_data_async()` |

表里"保留"那一组是整张表最不对称的地方，后面"手工两列"一节会专门讲：**`retention` 和 `retention_keep_index` 这两列，没有任何函数写过它们**。它们只出现在 `dump_partitioned_table_definition()` 生成的 `UPDATE` 模板字符串里——也就是说，pg_partman 期望你手写 SQL 去设这两项，然后它把这两项原样抄进"可重放的配置导出"。（`retention` 会被 `drop_partition_time()` 读来做保留期判定，但"读"不等于"写"：那行 `SELECT ... retention::interval` 只取值，不改表。）

### part_config_sub 的 28 列

`part_config_sub` 的形状是**机械镜像**：把 `part_config` 的列名加上 `sub_` 前缀。31 列里 25 列有镜像，剩下 6 列没有——`parent_table`（改名成 `sub_parent`）、`datetime_string`（子表后缀由父集算）、`sub_partition_set_full`、`undo_in_progress`、`maintenance_last_run`、`async_partitioning_in_progress`（这四列是运行时状态，只属于父集）。

反方向看，`part_config_sub` 有 3 列在 `part_config` 里没有对应物：

- `sub_parent`——主键兼外键，语义是"这个配置管的是哪一层"。
- `sub_default_table`——子分区集要不要建默认表。父集里这个信息不在配置表里，而是通过 `parent_table` 反查目录看默认表存不存在。
- `sub_control_not_null`——建子分区集时要不要强制控制列 `NOT NULL`。父集是 `create_partition()` 的一个参数，不落表。

后两列的存在说明镜像并不完整：**有些参数只在"创建那一刻"有意义，父集不落表，子集却必须落表**，因为子集的创建是延后发生的——父集每建一张新子表，`create_partition_time()` 都要拿这张表的配置去建下一层，此时原始调用参数早就没了，只能从表里取。

必填情况同样更宽松：28 列里 14 个 `NOT NULL`，而且 `sub_parent` 反而不是 `NOT NULL`（它靠主键隐式保证非空）。这是 PostgreSQL 的常规写法，读表定义时容易误判成"外键列可以为空"。

### 五个后置约束，每个都在两张表上各来一遍

`tables.sql` 的结构是"先建表、再建视图与函数、最后补约束"，原因是**约束里要调用 PL/pgSQL 函数，函数必须先存在**。于是两张表定义完之后，中间隔了一个 `table_privs` 视图和三个检查函数，才被追加了五对约束：

1. **两条跨列 CHECK**（各一对）：`control_constraint_col_chk` 用 `(constraint_cols @> ARRAY[control]) <> true` 禁止控制列同时出现在附加约束列里——否则 `apply_constraints()` 会给控制列再加一遍 min/max 检查，与声明式分区自带的边界检查重复，白白增加规划开销。`retention_schema_not_empty_chk` 挡的是 `retention_schema <> ''`。
2. **三条值域 CHECK**（各一对）：`check_automatic_maintenance_value()` 限定 `on` / `off`（刻意用 `text` 而不是 `boolean`，注释写明是为了将来能加新值）；`check_epoch_type()` 限定 `none` / `seconds` / `milliseconds` / `microseconds` / `nanoseconds` 五档；`check_partition_type()` 限定 `range` / `list`，源码里那行注释写着"Allow hash in future update"。三个函数都是 `IMMUTABLE`，所以可以被 CHECK 直接调用——这一点很关键，`IMMUTABLE` 不是性能修饰，而是**让函数能进约束的前提**。

两批加起来是五对、十条约束，每一条都在 `part_config` 与 `part_config_sub` 上各写一遍。这个"成对"不是冗余，而是因为两张表的列名不同（`retention_schema` 与 `sub_retention_schema`），函数不能直接复用同一行 DDL；但也正因为是逐字复制的两份，**它们之间没有任何机制保证同步**——加了一条新约束却只写父表那边，门禁查不出来。

`retention_schema_not_empty_chk` 有个必须说清的细节：`NULL <> ''` 的结果是 `NULL`，而 CHECK 只在结果为 `false` 时拒绝。所以这条约束只管住了"写空字符串"这一种错误，**留 `NULL` 是合法的**。它不是"retention_schema 必须有值"的检查，写成后者会让人以为默认配置有错。

<figure class="wiki-viz" data-viz="pgpartman-config-relate" data-kind="graph-relate" data-title="part_config、part_config_sub 与两级分区集的拥有关系：sub_parent 既是主键也是延迟外键"></figure>

### 外键的四个修饰词各挡什么

`part_config_sub` 的外键定义是这一页里最值得逐词读的一行：

```sql
CONSTRAINT part_config_sub_sub_parent_fkey
  FOREIGN KEY (sub_parent) REFERENCES @extschema@.part_config (parent_table)
  ON DELETE CASCADE ON UPDATE CASCADE
  DEFERRABLE INITIALLY DEFERRED
```

四个修饰词分别对应四件事：

- **`ON DELETE CASCADE`**：删掉 `part_config` 的一行，它的子配置跟着没。这保证了"主配置没了、子配置还在"这种孤儿状态在库里不可能长期存在。`config_cleanup()` 与两个 `drop_partition_*()` 都依赖这一点，它们的注释直接写着"should cascade due to FK"。
- **`ON UPDATE CASCADE`**：`parent_table` 改名（虽然实际没人这么干）会带着子配置一起改。这一条更像防御性设计。
- **`DEFERRABLE INITIALLY DEFERRED`**：外键推迟到事务结束才校验。理由在表定义上方的注释里写着——`create_parent()` 与 `create_sub_parent()` **先往 `part_config_sub` 插行，之后才往 `part_config` 插行**。如果外键立刻校验，第一次插入就会失败。`create_sub_partition()` 的实际顺序印证了这一点：它先 `INSERT INTO part_config_sub`，再进循环、逐个子表调用 `create_partition()`（那才会写 `part_config`）。
- **主键 = 外键列**：`sub_parent` 同时是主键和外键，于是 `part_config` 与 `part_config_sub` 是**一对一**关系，不是一对多。一个分区集最多一条子配置，"同一层配两套不同的子分区策略"这件事在结构上就被禁止了。

最后一条推论很重要：**"兄弟必须同配置"这条规则不是外键保证的**。如果按一对多设计，兄弟表各持一条子配置，差异是合法的；正因为设计成了一对一，兄弟表只能共享同一行 `part_config_sub`——但那是"它们查询同一行"的结果，不是约束。所以真的存在不一致时（比如子父表被手工建出来、`part_config_sub` 被手工改过），库层面察觉不到。这就是 `check_subpart_sameconfig()` 存在的理由，它的注释承认得相当直白：本来想做约束或触发器，但要么把报错推迟到不可预测的下一次写、要么禁止将来更新配置，最后只能做成一个"维护时一定会跑"的函数式检查。

## 怎么实现的

### 第一步：create_partition 用 15 列把一行写进去

`create_partition()` 里有两个 `INSERT INTO part_config`，分别属于时间分支与 ID 分支。时间分支写 15 列，ID 分支写 11 列——差的那 4 列是 `epoch`、`time_encoder`、`time_decoder`、`datetime_string`，它们只在时间/编码器语义下有意义（严格说 `epoch` 在 ID 分支也可能有时间含义，但纯 ID 分区不写它，靠列默认值 `'none'` 兜住）。

两个 `INSERT` 的位置也值得注意：**它们都写在"算好边界"之后、"建子表"之前**。时间分支先算出 `v_base_timestamp` 并把预建区间拼成数组，然后才插配置行，最后调 `create_partition_time()`。这个顺序意味着 `create_partition_time()` 一进去就能反查到刚写的那行配置——它开头那句 `SELECT ... FROM part_config WHERE parent_table = ...` 如果查不到，会直接 `RAISE EXCEPTION 'no config found for'`。**配置行是子表创建的前置条件，不是结果**。

写入的 15 列里有一列是函数算出来的而不是传进来的：`datetime_string`。它由 `calculate_time_partition_info()` 按间隔与起始时间算出后缀格式（比如按天分区得到 `YYYY_MM_DD`），然后随 `INSERT` 落表。落表之后它就成了"历史决定"——以后所有子表都按这个格式命名，改它等于改变命名约定，会和已存在的子表名打架。

### 第二步：子配置先写，主配置后写

`create_sub_partition()` 的执行顺序是这一页里最反直觉的一处。它先拿 `part_config` 里的父集配置做校验，函数开头就查 `WHERE parent_table = p_top_parent`，查不到直接 `RAISE EXCEPTION 'Cannot subpartition a table that is not managed by pg_partman already'`；校验过 `p_declarative_check = 'yes'` 的破坏性闸门之后，它做的第一件写操作不是建任何表，而是：

```sql
INSERT INTO @extschema@.part_config_sub (
    sub_parent, sub_control, sub_time_encoder, sub_time_decoder
    , sub_partition_interval, sub_partition_type, sub_default_table
    , sub_constraint_cols, sub_premake, sub_automatic_maintenance
    , sub_epoch, sub_jobmon, sub_template_table
    , sub_date_trunc_interval, sub_control_not_null)
```

15 列，其中包括两个"只有子配置才有"的 `sub_default_table` 与 `sub_control_not_null`。而**此时"下一层"的主配置行还不存在**——`p_top_parent` 那一层的主配置早就在，但循环体里逐个改造成分区表的那些子表，它们自己的 `part_config` 行要等 `create_partition()` 被调用才写出来。这就是外键必须 `DEFERRABLE INITIALLY DEFERRED` 的实际场景：子配置先指向一个"即将成为父集"的表名，主配置要等到同一事务里后面才补上。

同样的"子先父后"也发生在 `create_partition()` 内部，只是更隐蔽：兄弟配置复制那段 `INSERT INTO part_config_sub` 在文件第 283 行，而它自己的两个 `INSERT INTO part_config` 在第 376 行与第 530 行——**先写子配置、后写主配置，是这两个函数共同遵循的顺序，不是某一段的偶然**。

为什么要抢在前面写？因为**子表的创建过程会反过来读这份配置**。循环体里把每个既有子表改造成分区表（`relkind <> 'p'` 时先 `DROP TABLE` 再重建，破坏性，所以函数要求显式传 `p_declarative_check = 'yes'`），重建过程中调 `create_partition_id()` 或 `create_partition_time()`，而这两个函数在 `CREATE TABLE ... PARTITION BY` 那一步要查 `part_config_sub` 决定用 `RANGE` 还是 `LIST`。配置不在，子分区类型就无从得知。注释把这层因果写在插入语句上方："Add the given parameters to the part_config_sub table **first** in case create_partition_* functions are called below"。

### 第三步：子父表建好后回写 11 列

当 `p_parent_table` 自己也有一行 `part_config_sub`（即它同时是下一层的父集）时，`create_partition_time()` 与 `create_partition_id()` 会在每建完一张子表之后，对该子表刚写入的配置行执行一段 11 列的 `UPDATE`：

```
retention_schema, retention_keep_table, optimize_constraint
, infinite_time_partitions, inherit_privileges, constraint_valid
, ignore_default_data, maintenance_order, retention_keep_publication
, detach_before_drop, maintenance_role
```

这 11 列的共同点是：**它们在 `part_config` 里是"父集策略"，但在子分区语境下应当继承子配置的值**。也就是说，一个分区集一旦被嵌套，它的这 11 项策略由上一层说了算，而不是由它自己创建时传的参数说了算。回写里有一条 `WHERE parent_table = v_parent_schema||'.'||v_partition_name`，注意这里用的是 `v_partition_name`——**被更新的是刚建出来的那张子表所在的分区集行，也就是"下一层的父集"**，不是当前正在维护的父集。

`retention` 与 `retention_keep_index` 没有出现在这 11 列里，这一点值得停一下：回写清单里明明有 `retention_schema`、`retention_keep_table`、`retention_keep_publication` 三个保留期相关的列，唯独漏掉"保留多久"本身和"要不要留索引"。而兄弟复制清单（23 列）里 `sub_retention` 与 `sub_retention_keep_index` 都在。所以这不是"子层不配保留期"，而是**子层的保留期被复制给了兄弟，却没有回写给自己**——下一层的父集在这两项上仍然是列默认值（`NULL` 与 `true`），要么靠人工 `UPDATE`，要么等它自己作为父集被 `create_partition()` 以参数形式重新配一遍。源码在这里没有任何注释解释取舍，读代码时不该替它编一个理由，只能把现象记准。

顺带看清这组清单的规模：这份"回写清单"在时间版与 ID 版两个文件里各有一份（11 列，完全相同），`create_partition()` 的兄弟复制清单一份（23 列），`check_subpart_sameconfig()` 的返回列一份（25 列），`dump_partitioned_table_definition()` 的导出清单一份（15 列）。五处列清单分散在四个文件里，源码注释反复强调它们"必须保持一致"——**这是一组靠注释维持的一致性，不是一个被代码强制的单一事实来源**。

### 第四步：兄弟配置复制是 23 列，不是 25 列

`create_partition()` 里还有一段容易被跳过的逻辑：当一个新建的子父表有兄弟也处于子分区集里时，它会把兄弟的 `part_config_sub` 配置复制一份给自己。这段 `SELECT DISTINCT ... LIMIT 1` 取了 23 列，随后 `INSERT INTO part_config_sub` 原样写入。

23 与 `check_subpart_sameconfig()` 返回的 25 列之间差两列：`sub_maintenance_order` 和 `sub_control_not_null`。后果是具体的——**新加入的子父表在这两项上拿到的是列默认值，而不是兄弟表里配好的值**（`sub_maintenance_order` 默认 `NULL`，即"排在有值的后面且无序"；`sub_control_not_null` 默认 `true`，即"强制控制列非空"）。如果上一层的 `sub_maintenance_order` 被设成了具体数字，这个新兄弟不会继承它，维护顺序会悄悄错位。

这里没有任何注释说这是有意为之，而复制语句上方的注释恰恰在说"这些列清单必须在多处保持一致"。所以读这段代码时不该假设两份清单的差异是设计，**它更像是"要求人工同步的多处清单"这个设计本身的必然产物**——这类清单每多一处，漏一列的概率就多一分。

### 第五步：运行时四列，谁在什么条件下写

四个运行时列各有一个唯一的写入者：

- `maintenance_last_run`——`run_maintenance()` 在每条处理完的路径上都写 `clock_timestamp()`：正常建表后、以及两条提前 `CONTINUE` 的跳过路径（子分区集已满、集为空且无预建需求）。所以它有两个用途：监控"维护有没有在跑"，以及被外部系统用来判断"这一轮到底动没动过这个集"。
- `undo_in_progress`——`undo_partition()` 把数据搬回并删掉子表的过程中置真，`run_maintenance()` 的扫描条件 `undo_in_progress = false` 会把这一行整体滤掉，循环体里还有第二道 `CONTINUE WHEN v_row.undo_in_progress` 兜底。这是"维护与撤销互斥"的唯一实现手段：**没有锁，只有一个布尔位**。撤销成功结束后那一行配置被 `DELETE` 掉（连级联删子配置），所以这个布尔位不需要有人复位。
- `sub_partition_set_full`——`run_maintenance()` 在算出"子分区集的最后一张子表已经建出来了"时置真（时间版与 ID 版各一处），此后该集只更新时间戳就 `CONTINUE`。它的存在是为了让"成千上万个已经长满的子分区集"不拖慢每轮维护。
- `async_partitioning_in_progress`——`partition_data_async()` 写入目标子表的最小时间戳文本，某张子表的数据搬完就置 `NULL`。非 `NULL` 期间该集的所有常规维护被跳过，并留一条 WARNING。

四列的共同特征是**它们都不是策略，而是状态**：人可以改，但改了会破坏状态机。`sub_partition_set_full` 尤其危险——手工置真等于让这个集永久退出自动维护，而**没有任何代码路径把它改回假**（`undo_partition()` 会整行删掉配置，但那是另一回事）。

### 第六步：手工两列与那份可重放的导出

`retention` 与 `retention_keep_index` 在任何函数里都没有被写过。全仓唯一带这两列的 `UPDATE` 出现在 `dump_partitioned_table_definition()` 生成的字符串里：

```
UPDATE @extschema@.part_config SET
    optimize_constraint = %s, retention = %L, retention_schema = %L
  , retention_keep_index = %L, retention_keep_table = %L
  , infinite_time_partitions = %L, datetime_string = %L
  , sub_partition_set_full = %L, inherit_privileges = %L
  , constraint_valid = %L, ignore_default_data = %L
  , maintenance_order = %L, retention_keep_publication = %L
  , detach_before_drop = %L, maintenance_role = %L
WHERE parent_table = %L;
```

这个函数返回两段可执行 SQL：一段 `SELECT create_partition(...)`（把创建参数还原），一段上面这个 `UPDATE`（把创建参数覆盖不到的那些列补上）。两段合起来才是一次完整的配置重建。**这个"两段式"本身就是证据**：`create_partition()` 的参数面覆盖不了全部 31 列，差集必须靠一条 `UPDATE` 补，而补的那条 `UPDATE` 就是官方承认的"这些列得手工设"。

顺着这条线索还能数清一件事：`create_partition()` 的 `INSERT` 覆盖 15 列，子配置回写 11 列，运行时状态 4 列，手工 2 列——**四组之和是 32，比 31 多 1 列，多出来的是 `inherit_privileges`：它既在创建时写入，也在回写清单里**。这个"多出来的一列"不是数错，而是唯一一处"创建时能给、上层也能覆盖"的双写列。这个划分不是文档约定，而是从代码里数出来的——**它就是这张表的真实生命周期**。

<figure class="wiki-viz" data-viz="pgpartman-config-writes" data-kind="step-machine" data-title="一行 part_config 的六段写入：INSERT 十五列、子配置回写十一列、运行时四列、手工两列"></figure>

## 一次操作里数据怎么变

拿一次嵌套建集走完：空库里全新安装 pg_partman 5.5.1，先执行 `create_parent('public.orders', 'created_at', '1 day')`，再执行 `create_sub_partition('public.orders', 'tenant_id', '1000', p_declarative_check := 'yes')`。为了看清四批写入，把时间轴按"哪一行被改"来标。

| 步 | 谁在动 | 动作 | `part_config` 行 | `part_config_sub` 行 |
|---|---|---|---|---|
| 0 | 起点 | 两张表都是空的 | 无 | 无 |
| 1 | `create_partition` | 算边界、拼预建数组 | 无 | 无 |
| 2 | `create_partition` | 时间分支 `INSERT` 15 列 | 1 行，`parent_table='public.orders'`，`premake=4`，`datetime_string` 已算出 | 无 |
| 3 | `create_partition_time` | 建 5 张日表并挂接 | 不动 | 无 |
| 4 | `create_sub_partition` | 先 `INSERT` 15 列子配置 | 不动 | 1 行，`sub_parent='public.orders'`，`sub_default_table=true` |
| 5 | `create_sub_partition` | 循环把 5 张子表改造成分区表并重建 | 每建一层新增一行（子父表的配置） | 不动 |
| 6 | `create_partition_time` | 每建完一层，回写 11 列 | 新增的那行被 `UPDATE`：`retention_schema`、`maintenance_order` 等改由子配置决定 | 不动 |
| 7 | `run_maintenance` | 扫描 + 预建 + 回收 | `maintenance_last_run` 被写成当前时间 | 只读 |
| 8 | 人工 | `UPDATE ... SET retention = '30 days'` | `retention` 首次有值 | 只读 |
| 9 | 人工 | 备份前 `dump_partitioned_table_definition()` | 只读，输出两段可重放 SQL | 只读 |

四点值得留意。

**第一，第 2 步之后到第 4 步之前，`part_config` 里那一行的 31 列中有 16 列还是默认值。** `retention`、`retention_schema`、`constraint_cols`、`optimize_constraint`、`maintenance_order` 等等都不在时间分支的 15 列里。这不是漏写，而是这些列本来就该"要么由子配置回写、要么由人工设"。

**第二，第 4 步是整个流程里唯一一次"外键指向尚不存在的行"。** 此时 `sub_parent = 'public.orders'` 指向的行确实存在（第 2 步就写了），所以其实不违反外键——真正"子先于父"的场景发生在 `create_parent()` 与 `create_sub_parent()` 的组合里：新子父表的主配置还没写，子配置先写。这也是为什么外键延迟必须存在，即使这一条具体路径用不上它。

**第三，第 6 步改的是"另一行"。** 回写的 `WHERE` 条件用 `v_partition_name`（刚建出来的那张子表），所以被更新的是子父表自己的配置行，而不是 `parent_table = 'public.orders'` 的顶层行。读这段代码时如果误以为在更新当前父集，会得出"顶层配置被覆盖了"的错误结论。

**第四，第 8 步是这一页唯一一个"必须有人的操作"的步骤。** 不设 `retention`，这套分区集永远不回收任何子表；`retention` 的默认值是 `NULL`，而 `NULL` 的语义是"保留全部"。这一点经常被误解成"默认保留 30 天"——那个 `30` 是 `optimize_constraint` 的默认值，不是保留期。

### 为什么必填项只有四个而 NOT NULL 有十七个

四个（`parent_table`、`control`、`partition_interval`、`partition_type`）和十七个之间差的那 13 个，全部有 `DEFAULT`。这个差额是**有意的可省略性**：`NOT NULL` 表达的是"这一列在业务上永远必须有值"，`DEFAULT` 表达的是"默认值在绝大多数场景下正确"。两者叠加，结果是"调用方可以不填，但表里不会出现空值"。

对比一下那两个真正没有默认值的必填列：`parent_table` 和 `control` 无法有合理默认（一个是身份，一个是数据列名），`partition_interval` 与 `partition_type` 虽然有默认值 `'range'`，但间隔没有默认——因为"多久一张表"是业务决策，pg_partman 不肯替你猜。

### 为什么 sub_ 前缀是机械的而不是语义化的

镜像命名（`retention` → `sub_retention`）的代价是列名长、在宽表里难对齐；收益是**跨层查找不需要记忆映射表**。如果改成语义命名（父层叫 `retention`、子层叫 `child_retention_policy`），那么每一处"从子配置取一个值写回父配置"的代码都要额外确认一次两个名字是不是同一件事——而这类代码在 `create_partition_time` / `create_partition_id` 里各有 11 处，全都是 `parent_col = v_row.sub_parent_col` 的形式。

机械前缀让这些赋值行变成可机械生成的：(去掉 `sub_` 就是目标列名)。所以它不只是命名风格，**它是那 11 列回写代码能被人工核对的前提**。反过来说，一旦有人加了列却只加一边，机械性就断了——`sub_default_table` 与 `sub_control_not_null` 正是两个"只加一边"的例外，它们也是唯二需要人工记住"这列没有父层对应物"的地方。

## 关键取舍

### 取舍一：配置进表，而不是进函数参数或 GUC

代价是**每一次维护都要读表**。`run_maintenance()` 每轮把符合条件的行整表扫一遍，`create_partition_time()` 每建一张子表都要重查一次配置行。分区集上千时，这些读会被放大成可观的目录访问量——这也是为什么 `run_maintenance_proc()` 要逐集提交、为什么 `maintenance_order` 要存在（控制谁先跑，避免长时间持锁）。

换成把策略写进 GUC 或扩展参数会怎样：改一个集要改全局设置，多租户场景直接不可用；而且 GUC 是 `PGC_POSTMASTER`/`PGC_SIGHUP` 级的话，改一次要重启或重载。**用每轮多读一次表的代价，换掉"改配置要动集群"的代价**，对一个"几十到几千个分区集各自不同策略"的扩展来说，这笔交易没有第二种选择。

### 取舍二：主键用 text 而不是 regclass

代价是**类型安全全靠函数校验**。`parent_table` 是 `text`，你可以往里插 `'orders'`（不带 schema）、插 `'a.b.c'`（三段）、甚至插一个根本不存在的表名，表层面一个都拦不住。这些检查全在 `create_partition()` 开头几十行里，绕过函数直接 `INSERT` 就能造出非法行。

换成 `regclass` 会怎样：非法名字插不进去，表名改名会自动跟随，引用完整性免费获得。但 `regclass` 是 OID 的文本表示，`pg_dump` 出来的值依赖 OID、跨库恢复会失效；而 `part_config` 是被 `pg_extension_config_dump` 注册为"配置数据"的，它的内容需要能被搬到另一个库。**用类型安全换可搬运性**，这是这两张表作为"配置"而不是"目录"的必然结果。

### 取舍三：一对一子配置，而不是一对多

代价是**兄弟表无法持有不同策略**。`sub_parent` 既是主键又是外键，一个分区集最多一条子配置，所有兄弟共享同一份。想给某个兄弟单独设更短的保留期，做不到——只能手工去改那一行的 `part_config`。

换成一对多（`(sub_parent, sub_grandparent)` 复合主键）会怎样：每个兄弟各持一份，灵活性拉满。但"兄弟必须同配置"这条业务规则就失去了结构支撑，而它其实是 pg_partman 的核心假设之一——`create_partition_time()` 建新子表时要决定"这一层该怎么分"，如果兄弟各不相同，它得先找到"自己是哪个兄弟"才能取配置，而"自己是哪个兄弟"这件事在新建的那一刻还不确定。**用灵活性换掉一个不确定的查找**，这也解释了为什么 `check_subpart_sameconfig()` 要做成"运行时检查"而不是"结构保证"：结构上已经不允许一对多了，剩下的不一致只可能来自手工改表。

### 取舍四：五个文件各存一份列清单

代价是**漏一列没人会立刻发现**。`create_partition_time` 的 11 列回写、`create_partition_id` 的 11 列回写、`create_partition` 的 23 列兄弟复制、`check_subpart_sameconfig` 的 25 列返回、`dump_partitioned_table_definition` 的 15 列导出，五份清单彼此独立，全靠注释里那句"这些列必须保持一致"约束。我们已经看到 23 与 25 就差了两列。

换成把清单收敛到一个视图或一个函数（比如让其他四处都从 `check_subpart_sameconfig()` 的返回类型派生）会怎样：改动只有一处，但 PL/pgSQL 里没有"从一个函数的 `RETURNS TABLE` 生成另一个函数的列清单"这种机制，只能靠动态 SQL 拼列名，可读性和调试体验都会显著下降。**用可读性换掉一致性保证**，这是纯 SQL 扩展在表达力上的真实上限。

## 边界与常见误解

**误解一：以为 `retention` 有默认保留期。** 它的默认值是 `NULL`，语义是"永不回收"。表里唯一那个 `30` 属于 `optimize_constraint`（附加约束从最新子表往回数多少张开始加），跟保留期毫无关系。看到 `optimize_constraint int NOT NULL DEFAULT 30` 就以为"默认留 30 天"是最常见的一处误读，后果是分区表无限增长而没人发现。

**误解二：以为 `sub_parent` 是 `NOT NULL`。** 它在表定义里没有 `NOT NULL` 标记，非空是靠主键隐式保证的。反过来说，`part_config_sub` 里 14 个显式 `NOT NULL` 中不含 `sub_parent`，如果按"列出的 NOT NULL 才算必填"去读，会以为这一列可以为空。

**误解三：以为外键会立刻拦住"子配置先写"。** 不会。`DEFERRABLE INITIALLY DEFERRED` 让校验推迟到事务结束，所以 `create_sub_partition()` 可以先把 `sub_parent` 指向一个尚不存在的主配置，只要同一个事务内后面补上就行。把这句话倒过来理解（以为外键立刻生效）会得出"`create_sub_partition()` 的顺序是 bug"的错误结论——它恰恰是这个修饰词存在的理由。

**误解四：以为 `retention_schema_not_empty_chk` 要求 `retention_schema` 非空。** 它只挡 `''`，`NULL` 完全合法（`NULL <> ''` 求值为 `NULL`，CHECK 只拒绝 `false`）。真正的语义是"如果你填了，就别填空串"。

**误解五：以为 `premake` 可以设 0。** `CHECK (premake > 0)` 是硬约束，`0` 会被直接拒绝。想让"不预建"生效，只能用 `infinite_time_partitions = false`（时间集在无新数据时不建新表）或把 `automatic_maintenance` 关掉，而不是把 `premake` 归零。

**误解六：以为"兄弟配置必须一致"是数据库保证的。** 一对一结构只能保证"兄弟查的是同一行"，管不住有人手工改这一行、或者手工给某个子父表插了 `part_config` 却没有对应的 `part_config_sub`。真正的一致性检查是 `check_subpart_sameconfig()`，它在 `run_maintenance()` 里被逐集调用，返回超过一行就 `RAISE EXCEPTION`。**它是运行期检查，不是结构约束**，源码注释承认本来想做约束或触发器但做不到。

**误解七：以为 `part_config` 的 31 列都会被 `create_partition()` 写好。** 它只写 15 列；11 列由子配置在"建出下一层"时回写；4 列是运行时状态；剩下 `retention` 与 `retention_keep_index` **没有任何函数写**，只能手工 `UPDATE`。这也是 `dump_partitioned_table_definition()` 必须返回"一段 `create_partition()` + 一段 `UPDATE`"两段 SQL 的原因。

**误解八：以为 `config_cleanup()` 的两条 `DELETE` 各管一半。** 默认参数下它先删 `part_config`（`p_config_table = true`），外键 `ON DELETE CASCADE` 已经把 `part_config_sub` 那一行一起删了；随后那条 `DELETE FROM part_config_sub` 拿到 `ROW_COUNT = 0`，于是打出"没找到子配置"的 NOTICE。**两条 NOTICE 里后一条的措辞会让人以为子配置残留了**，实际上它早就被级联清掉了。

**误解九：以为子配置里的 `sub_retention` 会自动变成子层的 `retention`。** 11 列回写清单里没有 `retention`，也没有 `retention_keep_index`。子层的保留期需要人另外设一遍，否则子父表沿用列默认值 `NULL`（永不回收）。这是"五份清单靠人工同步"这个设计最直接的后果之一。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `sql/tables/tables.sql` | `part_config` | 31 列的声明顺序、17 个 NOT NULL、16 个 DEFAULT、主键 `parent_table` |
| `sql/tables/tables.sql` | `part_config_sub` | 28 列的 `sub_` 镜像、14 个 NOT NULL、三个无父层对应的列 |
| `sql/tables/tables.sql` | `part_config_sub_sub_parent_fkey` | 主键兼外键、双 `CASCADE`、`DEFERRABLE INITIALLY DEFERRED` |
| `sql/tables/tables.sql` | `part_config_type_idx` | `partition_type` 上的普通索引，供按类型筛集 |
| `sql/tables/tables.sql` | `check_epoch_type` | 五档 epoch 值域的 `IMMUTABLE` 检查函数，被 CHECK 直接调用 |
| `sql/functions/create_partition.sql` | `create_partition` | 两个 `INSERT` 写 15 / 11 列；23 列兄弟配置复制 |
| `sql/functions/create_partition.sql` | `sub_control` | 兄弟复制清单与子配置列名镜像的对照点 |
| `sql/functions/create_partition.sql` | `sub_maintenance_role` | 复制清单里排在最后的一列，5.5.0 新增 |
| `sql/functions/create_sub_partition.sql` | `create_sub_partition` | 先写 15 列子配置、再逐个重建子表；`p_declarative_check` 破坏性闸门 |
| `sql/functions/create_sub_partition.sql` | `sub_default_table` | 只在子层存在的列之一 |
| `sql/functions/create_sub_partition.sql` | `sub_control_not_null` | 只在子层存在的列之一 |
| `sql/functions/check_subpart_sameconfig.sql` | `check_subpart_sameconfig` | 25 列返回、兄弟一致性运行期检查 |
| `sql/functions/check_subpart_sameconfig.sql` | `sub_maintenance_order` | 25 列里有、23 列复制清单里没有的两列之一 |
| `sql/functions/create_partition_time.sql` | `create_partition_time` | 建完子父表后回写 11 列到 `part_config` |
| `sql/functions/create_partition_time.sql` | `sub_retention_keep_table` | 回写清单里的保留期分支列 |
| `sql/functions/create_partition_time.sql` | `retention_keep_publication` | 回写清单里的发布相关列（5.1.0 随 `maintenance_order` 一起加） |
| `sql/functions/run_maintenance.sql` | `v_tables_list_sql` | 拼出快照 SQL：只取 `on` 且未撤销，按 `maintenance_order` 升序 NULL 最后 |
| `sql/functions/run_maintenance.sql` | `maintenance_order` | 维护顺序列，同时是排序键 |
| `sql/functions/run_maintenance.sql` | `automatic_maintenance` | `on` / `off` 的扫描过滤条件 |

## 参考

- [pg_partman 源码仓库](https://github.com/pgpartman/pg_partman)：本文所有符号的出处，`sql/tables/` 与 `sql/functions/` 两个目录覆盖整条配置读写链。
- [pg_partman 官方文档 doc/pg_partman.md](https://github.com/pgpartman/pg_partman/blob/main/doc/pg_partman.md)：`part_config` 与 `part_config_sub` 的逐列说明，与本文的字段分组逐条对得上；`retention` 的 NULL 语义、`optimize_constraint` 的 30 都在这里。
- [PostgreSQL 文档：Table Partitioning](https://www.postgresql.org/docs/current/ddl-partitioning.html)：声明式分区的 `ATTACH PARTITION`、`relpartbound` 与默认分区的官方语义，解释了为什么"配置"与"目录"是两套事实。
- [PostgreSQL 文档：CREATE TABLE 的约束一节](https://www.postgresql.org/docs/current/sql-createtable.html)：`DEFERRABLE INITIALLY DEFERRED` 与 `ON DELETE CASCADE` 的精确定义，是本文解释外键四个修饰词的依据。
- [PostgreSQL 文档：pg_dump 与扩展配置表](https://www.postgresql.org/docs/current/app-pgdump.html)：`pg_extension_config_dump` 的语义——为什么 `part_config` 的数据会被导出而表结构不会。

## 与主核 / AI 的关系

主核的元数据管理走的是"系统目录 + 内部结构体"，没有一张"把一个逻辑对象的全部策略写成一行"的配置表。对照这一页，五条工程启示：

1. **配置表的列顺序应当反映写入时机，而不只是逻辑分组。** 这里前 17 列是创建时写的、中间 11 列是上层回写的、最后 4 列是运行时状态、另有 2 列只能手工设。把这个顺序写进 DDL，读者扫一眼就知道"哪些列在 CREATE 之后不会再变"。给 agent 设计配置表时，如果顺序按字母排或按字母表分组，这个信息就永久丢失了。
2. **"先写子、后写父"这种顺序必须在代码里显式表达，并配一条约束兜住。** 这里靠 `DEFERRABLE INITIALLY DEFERRED` 让顺序合法，靠注释说明为什么。反过来，如果顺序违反直觉却没有约束许可，agent 会"顺手改成正序"，然后在一个不常走的路径上炸掉。
3. **同一份列清单出现五处，就该预期它一定会不同步。** 23 与 25 的差异就是现成的证据。给 agent 生成这类代码时，要么把清单收敛到一个可派生的事实来源，要么在每处旁边写一条"改动时必须同步哪几处"的清单——只写一句"必须保持一致"是不够的。
4. **默认值就是策略，必须写进文档而不是只写进 DDL。** `retention` 默认 `NULL`（永不回收）与"默认保留 30 天"之间的误解，会让一个分区表在无人察觉的情况下无限增长。**让 agent 生成配置 schema 时，要求它为每个默认值写出"这个默认值意味着什么行为"**，而不只是默认值本身。
5. **运行期检查要能替代结构约束，并且要有一个"一定会跑到"的调用点。** `check_subpart_sameconfig()` 之所以有效，不是因为它是好设计，而是因为它被挂进了 `run_maintenance()` 的必经路径。任何"本该是约束但做不成约束"的检查，都必须同时回答"谁在什么时候一定会调用它"，否则它就是一段没人执行的注释。

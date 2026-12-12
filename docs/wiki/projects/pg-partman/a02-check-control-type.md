---
project: pg_partman
feature: check-control-type
title: check_control_type 的四类控制列判定
page_type: feature
schema_version: 2
refs:
  - path: sql/functions/check_control_type.sql
    symbols: [check_control_type, general_type, exact_type, typname]
  - path: sql/functions/create_partition.sql
    symbols: [v_control_type, v_control_exact_type, v_id_interval]
  - path: sql/functions/create_partition_time.sql
    symbols: [v_control_type, v_time_encoder]
  - path: sql/functions/run_maintenance.sql
    symbols: [v_partition_expression, v_exact_control_type]
  - path: sql/functions/show_partition_info.sql
    symbols: [v_exact_control_type, child_start_id]
  - path: sql/functions/drop_partition_time.sql
    symbols: [v_control_type, v_time_encoder]
---

# check_control_type 的四类控制列判定

## 先讲个场景

有人拿着一套跑得好好的时间分区集来问：能不能把控制列从 `created_at timestamptz` 换成 `tenant_code char(6)`？他的理由是"反正是按前缀切的，字符串也一样"。你在 `psql` 里敲一句 `ALTER TABLE orders ALTER COLUMN created_at TYPE char(6)`，然后跑一次维护，分区不再长了，日志里只有一条 WARNING。真正的问题不是"换类型失败了"，而是**这套分区集在换类型的那一刻就永久退出了自动维护**：类型判定返回空值，维护函数在条件分叉处什么都没匹配到，于是安静地跳过。

第二个场景更常见。你按文档写 `create_parent('public.orders', 'id', '1000')`，报错说控制列类型不支持，可你明明记得 `id` 是 `bigserial`。直到你 `\d orders` 才看见那一列是 `numeric(20,0)` —— 它属于"能被 pg_partman 当 ID 用"的那一类，但你的 `1000` 间隔在另一处被 `::bigint` 强转，两处规则不是同一套。

这两个场景指向同一个东西：pg_partman 在**建集那一刻**要回答一个必须先答的问题——"这一列属于哪种数据"，因为它后面所有的行为（间隔怎么解析、子表边界怎么算、排序怎么排、保留期怎么回解）都按这个答案分叉。`check_control_type()` 就是那个答案的唯一出处，一行 SQL，四次系统目录 join，一条 `CASE`，四个取值，其余一切都是空。

## 一句话职责

`check_control_type(p_parent_schema text, p_parent_tablename text, p_control text)` 用三个文本参数去系统目录里定位"某张表的某一列"，把它的 `pg_type.typname` 归成 `time` / `id` / `text` / `uuid` 四类之一，同时把原始 `typname` 一并返回；**认不出的类型返回空值而不是抛错**，把"要不要拒绝"的决定权留给 21 个调用点。它是 `STABLE` 的纯读函数，不写任何表，也不缓存结果。

## 机制是什么

### 它解决什么

三个具体问题，每个都对应一类真实事故。

1. **四分法让"同一串间隔参数"有了确定含义**。`create_parent` 的 `p_interval` 是 `text`：写 `'1 day'` 还是 `'1000'`，语法上都合法。pg_partman 不对这串文本做语法嗅探，而是先问控制列属于哪一类，再决定把它 cast 成什么——时间/文本/UUID 三类走 `::interval`，纯整数类走 `::bigint`。**类型判定是间隔解析的前置条件**，两者不是两条独立规则。
2. **判定必须在运行时做，因为列类型会变**。`part_config` 里存的是 `control`（列名文本），没有"控制列类型"这一列。这个省略是刻意的：`ALTER TABLE ... ALTER COLUMN ... TYPE` 之后，下一次维护重新查目录就能拿到新类型，不存在"配置里记的还是老类型"这种陈旧状态。代价是每次都要读目录，收益是配置永远不会与目录分叉。
3. **认不出 ≠ 报错**。函数本身只回答"是什么"，不说"行不行"。同一种空值返回，在 `create_partition` 里变成"只支持整数/数值/日期时间/特殊编码文本"的异常，在 `show_partitions` 里变成排序分支落空，在 `drop_partition_time` 里则可能被静默放过。**把拒绝权下放给调用方**，让同一个探测函数能同时服务建集、维护、展示、回收四条路径。

### 它不解决什么

四条边界，都是刻意不做的：

- **不校验控制列存在与否**。列不存在时函数返回零行，调用方的 `SELECT ... INTO` 把变量留成空值，与"列存在但类型不认识"得到的结果**完全一样**。想区分这两件事只能靠调用方另查一次目录——`create_partition` 就是这么干的，它先用一次 `pg_attribute` 查询判断 `attnotnull`，查不到就直接报"控制列不存在"。
- **不校验控制列是不是分区键**。这活由 `create_partition` 的第二次目录查询承担：它把 `pg_partitioned_table.partattrs` 展开成 `attnum`，再取出声明的分区键列名与类型，与控制列参数和 `exact_type` 逐字比对。也就是说"类型对不对"和"是不是分区键"是两次独立查目录，不是一次。
- **不做类型归一化**。它看的是 `pg_attribute.atttypid` 直接指向的那个 `pg_type` 行，不追 `typbasetype`。域类型（`CREATE DOMAIN ... AS timestamptz`）的 `typname` 是域名本身，不在任何白名单里，于是被判成不认识。数组类型同理：`int4[]` 的 `typname` 是 `_int4`。
- **不做兼容性判断**。`numeric` 与 `int8` 同属 `id` 类，但一个有无标度、一个没有；一个的边界值在 `relpartbound` 里带引号格式不同，一个不带。函数把它们归成同一类就收工了，差异全部留给下游的 `exact_type` 分支去处理。

### 上下游是谁

- **上游（调用方）**：`create_partition()`、`create_partition_time()`、`create_partition_id()` 在建集链上各调一次；`run_maintenance()` 在每轮维护的每个分区集上调一次；`drop_partition_time()`、`drop_partition_id()`、`partition_data_time()`、`partition_data_id()`、`partition_data_proc()`、`partition_data_async()`、`undo_partition()`、`apply_constraints()`、`reapply_constraints_proc()`、`partition_gap_fill()`、`show_partitions()`、`show_partition_name()`、`show_partition_info()`、`check_subpartition_limits()`、`create_sub_partition()` 在各自入口处各调一次。
- **数据来源**：`pg_catalog` 的 `pg_type`、`pg_attribute`、`pg_class`、`pg_namespace` 四张表。没有自己的缓存表，没有 GUC，没有配置项。
- **下游**：`part_config.partition_interval` 这同一个 `text` 列，会被两类下游按不同方式读取——时间路径写 `partition_interval::interval`，ID 路径写 `partition_interval::bigint`。**哪一类控制列，决定这一列被读成哪种类型。**

<figure class="wiki-viz" data-viz="pgpartman-control-type-matrix" data-kind="matrix-grid" data-title="typname 与四类 general_type 的映射格：哪些类型名落在格子里，哪些落在格子外返回空值"></figure>

## 数据结构长什么样

### 函数签名：三个 text 进，两个 text 出

签名只有一行，但三处细节值得停一下：

```sql
CREATE FUNCTION @extschema@.check_control_type(
    p_parent_schema text, p_parent_tablename text, p_control text
) RETURNS TABLE (general_type text, exact_type text)
    LANGUAGE sql STABLE
    SET search_path = @extschema@, pg_catalog, pg_temp
```

第一，**两个返回值都是 `text`，不是枚举也不是 `char`**。`general_type` 的取值集合实际上只有四个（加上空值），但类型层面没有任何约束——任何调用方如果愿意，都可以把 `general_type` 与任意字符串比较，编译器不会拦。这就是为什么 21 个调用点里出现了五种不同写法的守卫：**契约只在文档和约定里，不在类型系统里**。

第二，**返回的是 `TABLE`，不是标量**。于是调用方必须写 `SELECT general_type INTO v_control_type FROM check_control_type(...)`，而不是 `v_control_type := check_control_type(...)`。这个形态带来一个容易被忽略的后果：如果函数返回零行，`SELECT ... INTO` 不报错，只把变量留成空值；如果它返回多行，`SELECT ... INTO` 会取第一行而不报错（严格说 PL/pgSQL 的 `SELECT INTO` 在返回多行时取第一行）。

第三，**`STABLE` 而不是 `IMMUTABLE`**。这一点与同目录下另外两个检查函数形成鲜明对照：`check_epoch_type()` 与 `check_partition_type()` 都是 `IMMUTABLE` 的，因为它们只对入参字符串做集合判断，所以能被 `CHECK` 约束直接调用。`check_control_type()` 读系统目录，目录内容随 DDL 变化，所以只能是 `STABLE`——**它也因此永远不能出现在 `CHECK` 约束或索引表达式里**。这不是风格选择，是"读目录"这件事的硬性后果。

### 那条 CASE 就是全部映射表

整个判定逻辑就是一条没有 `ELSE` 的 `CASE`：

| 类别 | `typname` 落在里面的类型 | 数量 |
|---|---|---|
| `time` | `timestamptz`、`timestamp`、`date` | 3 |
| `id` | `int2`、`int4`、`int8`、`numeric` | 4 |
| `text` | `text`、`varchar` | 2 |
| `uuid` | `uuid` | 1 |

十一个类型名，四个格子，**没有 `ELSE` 分支**。SQL 的 `CASE` 在无匹配且无 `ELSE` 时求值为空，这就是"认不出就返回空"的全部实现——不需要额外的 `NULL` 字面量，也不需要 `RAISE`。

反过来说，这张表是**白名单**，不是黑名单：不在格子里的类型名一律等价。这意味着被拒绝的清单长得没有边界，而被接受的清单只有十一项。下面这些"看起来应该行"的类型名都在格子外：

- `bpchar`（也就是 `char(n)`）——只有 `text` 与 `varchar` 在 `text` 类里，定长字符不在。
- `real`、`float4`、`float8`、`double precision`——四类里没有任何浮点类型。
- `int4range`、`int8range`、`tstzrange`——范围类型。
- `_int4`、`_text`——数组类型的 `typname` 带下划线前缀。
- `citext`——扩展提供的类型，`typname` 是 `citext`。
- 任何域类型的名字——不追 `typbasetype`。
- `jsonb`、`boolean`、`bytea`、`interval`、`money`、`oid`——全部落在格子外。

`numeric` 出现在 `id` 格里这件事，值得单独记一笔：在 3.0.0 时代的同名函数里，`id` 格里只有 `int2`、`int4`、`int8` 三项。`numeric` 是后来加的，加完之后下游的 `show_partition_info()` 专门增了一条 `trunc(...)::numeric::bigint` 的分支，注释写明"cast to numeric then trunc to get rid of decimal without rounding"。**同一个类别里塞进标度不同的两种类型，代价一定会在下游以分支形式出现。**

### 一条 SQL 的四次 join 与三个 name 强转

函数体只有一条 `SELECT`，形状是"四表 join + 三个 `WHERE` 等值 + 一个 `CASE`"：

```
FROM pg_catalog.pg_type t
JOIN pg_catalog.pg_attribute a ON t.oid = a.atttypid
JOIN pg_catalog.pg_class c ON a.attrelid = c.oid
JOIN pg_catalog.pg_namespace n ON c.relnamespace = n.oid
WHERE n.nspname = p_parent_schema::name
AND c.relname = p_parent_tablename::name
AND a.attname = p_control::name
```

四点：

1. **路径是"从类型反查回列"**，不是"从列正查类型"。起点是 `pg_type`，用 `atttypid` 连回 `pg_attribute`，再用 `attrelid` 连到 `pg_class`，最后用 `relnamespace` 连到 `pg_namespace`。这个方向对结果没影响，但它解释了为什么读代码时第一个 `FROM` 是类型表——**判定的是"这个 OID 属于哪一类"，列只是用来定位这个 OID 的**。
2. **三个参数都被强转成 `name`**。`::name` 是 PostgreSQL 用来表示标识符的定长 63 字节类型，与 `pg_class`、`pg_namespace`、`pg_attribute` 里那三列的存储类型一致。不加这个强转，等值比较会走 `text = name` 的隐式转换，虽然结果相同，但比较会退化成函数调用而不能充分利用索引。**加 `::name` 是让这三个等值条件走目录索引的关键**。
3. **三级定位，缺一不可**。schema、表名、列名三条件同时命中才算找到。这条设计直接回答了一个常见担心：两张表都有 `id` 列，一张 `int8` 一张 `uuid`，判定会不会串？不会，因为 `relname` 与 `nspname` 已经在 `WHERE` 里定死了是哪一张表，`attname` 只在这一张表的属性行里匹配。
4. **没有 `attnum > 0` 过滤，也没有 `relkind` 过滤**。前者无害——系统列的 `attnum` 是负数，但 PostgreSQL 不允许用户列与系统列同名；被删掉的列在 `pg_attribute` 里留下的是占位行（`attisdropped` 为真、名字已被改写成占位形式），不会与真实列名相同。后者意味着这个函数对视图、索引、序列的列也能给出分类——它不是"分区表专用"的探测，而是一个通用的目录探测。**"能分类"与"能分区"是两件事，函数只做前者。**

<figure class="wiki-viz" data-viz="pgpartman-control-type-flow" data-kind="flow-chart" data-title="控制列从参数到四类结果的分叉：目录命中、CASE 命中、空值返回三条出口"></figure>

## 怎么实现的

### 第一步：为什么类型不存表，而每次现查

`part_config` 有 31 列，其中身份列叫 `control`（`text NOT NULL`），存的是列名。**没有 `control_type` 这一列**，也没有 `exact_control_type`。这个省略值得写清楚：

如果加一列 `control_type`，那么建集时算一次、写进表，之后所有路径读表即可，省掉每轮维护的目录查询。代价是这一列必须与真实的列类型永远同步——`ALTER TABLE ... ALTER COLUMN ... TYPE` 之后没有任何机制会去更新它，于是配置里记的是 `time`、实际列已经是 `char(6)`，维护继续按时间语义走，产出的是错误的子表边界而不是一条清晰的报错。

现查的代价是每次多一次目录访问。一个分区集一轮维护只查一次，而目录查询命中 `pg_class` 的 `(relname, relnamespace)` 唯一索引与 `pg_attribute` 的 `(attrelid, attname)` 索引，量级远小于维护本身要做的建表与 `ATTACH`。**用一次索引查找换掉一类静默错误，这笔交易在这个场景下没有第二种选择。**

### 第二步：三个参数先被强转成 name

`p_parent_schema::name`、`p_parent_tablename::name`、`p_control::name` 这三个强转各自挡一类问题：

- `name` 是 63 字节定长标识符类型，超过 63 字节的入参在这里被**截断**而不是报错。所以传入一个 80 字符的"列名"，实际参与比较的是前 63 字节——它几乎一定匹配不上，于是函数返回空值，调用方报"类型不支持"。这是一个把"名字太长"伪装成"类型不对"的路径，排查时容易走偏。
- 强转发生在 `WHERE` 里而不是函数入口，所以三个参数**在传入时不做任何校验**。传空字符串、传带点号的三段名、传大写名，都会原样进 `WHERE`：空字符串匹配不到任何 `nspname`；三段名匹配不到任何 `relname`；大写名不会像普通 SQL 标识符那样被折叠成小写，因为折叠发生在解析阶段，而这里的入参是运行时的文本值。**调用方必须自己保证传入的是小写、两段、已拆分的裸名字。**

这也解释了为什么 21 个调用点全都是先自己把 `parent_table` 用 `split_part` 拆成 schema 与表名两段，再把裸名字传进来——`check_control_type` 不接受 `schema.table` 形式。

### 第三步：四类判定决定 interval 被 cast 成什么

这是四类判定最直接、也最少被讲到的后果。`create_partition()` 里在拿到 `v_control_type` 之后立刻分叉：

```
IF v_control_type IN ('time', 'text', 'uuid') OR (v_control_type = 'id' AND p_epoch <> 'none') THEN
    v_time_interval := p_interval::interval;
    IF v_time_interval < '1 second'::interval THEN ...
```

```
IF v_control_type = 'id' AND p_epoch = 'none' THEN
    v_id_interval := p_interval::bigint;
    IF v_id_interval < 2 AND p_type != 'list' THEN ...
```

同一串 `'1000'`，走上面那条分支会被 `::interval` 解析成"1000 秒"，走下面那条分支会被 `::bigint` 解析成"每张表 1000 个 ID"。**判定的第一后果不是"能不能用"，而是"这串参数该怎么读"。** 反过来，`'1 day'::bigint` 会直接抛出无效输入语法错误，而 `'1000'::interval` 在 PostgreSQL 里是可解析的（数字加单位省略时的行为随版本有差异，但至少不会在所有情况下立刻失败）——所以走错分支不一定会报错，可能只是安静地分错。

两个分支还各带一条数值下限，而且它们**不是同一个数**：

| 分支 | 下限 | 违反时的异常 |
|---|---|---|
| 时间类（`::interval`） | 1 秒 | `Partitioning interval must be 1 second or greater` |
| 整数类（`::bigint`） | 2，且 `p_type != 'list'` | `Interval for range partitioning must be greater than or equal to 2` |

整数类的下限说明了一件事：**`range` 分区下"每张一个 ID"是不允许的**，因为 `FROM (n) TO (n+1)` 的写法与 `IN (n)` 表达同样的东西却多占一个边界值。想单值一张表，必须显式写 `p_type := 'list'`，此时下限不生效。

### 第四步：id + epoch 被判成"时间"，而不是"整数时间"

四类里没有"整数时间"这一类，但这个组合真实存在：控制列是 `int8`，存的是 Unix 秒。它落在 `id` 格里，可它的间隔必须是 `'1 day'` 而不是 `'86400'`。pg-partman 的处理是**在类型之外再叠一个 `epoch` 标志**，两者合起来决定分支：

- `id` + `epoch = 'none'` → 纯整数分区，间隔 `::bigint`，子表后缀是数字。
- `id` + `epoch <> 'none'` → 走时间分区路径，间隔 `::interval`，子表后缀是时间串，边界值在计算时用 `to_timestamp(控制列)` 包一层。
- `time` / `text` / `uuid` → 一定是时间路径，`epoch` 必须保持 `'none'`。

`create_partition` 对最后一条做了硬校验：`p_epoch <> 'none' AND v_control_type <> 'id'` 直接抛 `p_epoch can only be used with an integer based control column`。也就是说 **`epoch` 是 `id` 类的专属修饰词**，`time` 类不需要它（本来就是时间），`text`/`uuid` 也不需要它（它们用编码器函数换时间）。

最干净的一处证据在 `check_subpartition_limits()` 里：它拿到顶层控制列类型后，直接做了一次归一化——

```
IF v_top_control_type = 'id' AND v_top_epoch <> 'none' THEN
    v_top_control_type := 'time';
```

**`id` + epoch 在这一步被显式改名成 `time`**，因为接下来的分支要按"边界是时间还是数字"来选，而不是按"列类型是整数还是时间戳"来选。这条归一化是理解四类判定的钥匙：**`general_type` 是"列类型分类"，而程序真正需要的是"边界语义分类"，两者在 `id` + epoch 这个组合上分开了，于是必须补一次显式转换。**

### 第五步：exact_type 的四个下游

`exact_type` 就是原始 `typname`，它的四个用途都建立在"同类内部还有差异"这个事实之上：

1. **与声明的分区键类型逐字比对**。`create_partition` 把 `p_control` 与控制列的 `exact_type`，跟 `pg_partitioned_table.partattrs` 反查出来的列名与类型做**两组逐字相等**比较，不等就抛 `Control column and type given in arguments (..., ...) does not match the control column and type of the given partition set (..., ...)`。这一条挡住的是"控制列参数指向了同一张表里的另一列"，因为仅靠"类型属于四类之一"是挡不住的——同一张表里两列都是 `int8` 完全可能。
2. **`int` 家族与 `numeric` 的两种边界反解**。`show_partition_info()` 按 `exact_type` 分叉：`int8`/`int4`/`int2` 走"去引号后直接 `::bigint`"，`numeric` 走"去引号后 `::numeric` 再 `trunc` 再 `::bigint`"。注释说明了去的那个引号为什么必须去——不同整数类型在 `relpartbound` 里的引号风格不一致，`bigint` 的边界值带引号，`int` 的不带。
3. **`show_partitions()` 的 `ORDER BY` cast 类型**。它在拼动态 SQL 时把 `exact_type` 直接拼进 `ORDER BY` 里的 cast：`::text )::%s`。也就是说子表排序用的 cast 目标类型**来自系统目录的返回值**，而不是硬编码的 `bigint`。
4. **报错信息里的人类可读类型名**。`create_partition` 的类型拒绝异常把 `exact_type` 拼进消息，于是 `Supplied column is of type jsonb` 这种话能直接告诉运维"是哪一列不对、它是什么类型"，而不只是"类型不对"。

顺带一个诚实观察：`run_maintenance` 也 `SELECT general_type, exact_type INTO` 了两个变量，但 `v_exact_control_type` 在整个函数里**只出现在一条 `RAISE DEBUG` 里**，没有参与任何分支。它取了、记了日志，然后没用上。

### 第六步：21 个调用点，五种守卫写法

把 `sql/functions/` 与 `sql/procedures/` 下所有 `check_control_type` 调用数一遍：21 处（`create_partition` 与 `create_sub_partition` 各两处，其余各一处）。21 处里只有 4 处取了两列（`create_partition`、`run_maintenance`、`show_partitions`、`show_partition_info`），其余 17 处只取 `general_type`。

守卫写法至少有五种，差异不只是措辞：

| 写法 | 代表函数 | 判据 |
|---|---|---|
| 只 reject 非时间 | `create_partition_time`、`partition_data_time` | `<> 'time'` 之后再看 `id`+`epoch` 与 `text`/`uuid`+`time_encoder` |
| 只 reject 非整数 | `create_partition_id` 之外 | `<> 'id'` 一条 |
| 整数 + 排除 epoch | `partition_data_id` | `<> 'id'` **或** `id` 且 `epoch <> 'none'` |
| 只 reject 非整数（不排除 epoch） | `drop_partition_id` | `<> 'id'` 一条，`epoch` 不参与 |
| 完全不做类型守卫 | `apply_constraints`、`reapply_constraints_proc`、`partition_gap_fill`（部分） | 取到值后直接往下走，按 `general_type` 走 `IF`/`ELSIF` |

第一列与第四列的差异是实质性的：**`partition_data_id` 拒绝 `id` + epoch，`drop_partition_id` 不拒绝。** 后者在拿到 `id` 且 `epoch <> 'none'` 的集合时，会按纯整数语义去算保留期——`retention::bigint` 而不是 `retention::interval`。正常路径上不会撞上，因为 `run_maintenance` 已经把 `id` + epoch 的集合分派给了 `drop_partition_time`；但直接调用 `drop_partition_id(sys.argv)` 这类绕过维护的入口时，这层差异就露出来了。**同一个探测函数被 21 处复用，而"哪种类型算合法"这个判断被复制了 21 次——这是这一页最值得记住的结构性事实。**

### 第七步：NULL 怎么穿过守卫

守卫写法的差异之上，还有一层更隐蔽的东西：**这些 `IF` 条件在 `general_type` 为空时的三值逻辑结果**。以 `create_partition_time` 那条最长的为例：

```
IF (v_control_type = 'id' AND v_epoch = 'none')
   OR v_control_type NOT IN ('text', 'id', 'uuid')
   OR (v_control_type IN ('text', 'uuid') AND v_time_encoder IS NULL)
THEN RAISE EXCEPTION ...
```

三个子条件里，每一个在 `v_control_type` 为空时都求值为 `NULL`（`NULL = 'id'` 是 `NULL`，`NULL NOT IN (...)` 是 `NULL`，`NULL IN (...) AND ...` 也是 `NULL`），三者 `OR` 起来仍是 `NULL`。而 `IF NULL THEN` **不执行分支**。结果是：**一个认不出的控制列类型，能穿过这条看起来最严的守卫**，随后掉进函数体里按时间语义继续执行。

这条路径正常走不到，因为 `create_partition` 在建集时已经把不认识的类型拒了，`part_config` 里不可能出现这种集合——除非有人手工 `INSERT` 一行配置、或者把已有集合的控制列 `ALTER` 成了不认识类型。第二种情况恰恰是"先讲个场景"里那个事故：**类型被改坏之后，维护不会在类型判定处停下，它会继续往下走，然后在某个更靠后的步骤上以一条不相关的错误结束。** `run_maintenance` 的 `EXCEPTION WHEN OTHERS` 把那条错误吞成一条 WARNING，并把 `maintenance_last_run` 置回 `NULL`——于是现象就是"维护不再推进，也没有明显报错"。

### 第八步：一次失败要经过多少次判定才报错

把 `create_partition` 里与类型相关的校验按执行顺序排开，能看到失败点是分散的：

1. `pg_class` + `pg_namespace` 查父表存不存在，查不到抛 `Unable to find given parent table in system catalogs`。
2. `pg_attribute` 查控制列的 `attnotnull`，查不到抛 `Control column given (%) for parent table (%) does not exist`——**这是唯一一处能把"列不存在"与"类型不认识"区分开的地方**。
3. 同一次查询顺手校验 `attnotnull`：控制列可空且 `p_control_not_null` 为真（默认就是真）时抛 `must be set to NOT NULL`。
4. `check_control_type` 拿类型，空值抛"只支持整数、数值、日期时间或特殊编码文本"并带上 `exact_type`。
5. `p_epoch <> 'none'` 且类型不是 `id` → 抛 `p_epoch can only be used with an integer based control column`。
6. `check_partition_type(p_type)` 校验 `range`/`list`。
7. 又一次 `pg_attribute` + `pg_partitioned_table` 查询，把声明的分区键列名与类型跟入参逐字比对。
8. 最后一段 `IF` 把三类组合关系一次说清：只有四个取值之一才放行；`text`/`uuid` 必须同时给编码器与解码器；非 `text`/`uuid` 必须两个都不给。

**第 2 步与第 4 步的分工是关键**：前者管"有没有这一列"，后者管"这一列能不能用"。两次查询都打 `pg_attribute`，条件几乎一样，只是取的列不同——这处重复不是性能问题（目录查询有缓存），而是把两类错误消息分开的代价。

<figure class="wiki-viz" data-viz="pgpartman-control-type-trace" data-kind="trace-path" data-title="控制列名从参数到系统目录再到返回值的轨迹：三级定位、CASE 命中、以及空值出口"></figure>

## 一次操作里数据怎么变

拿三次建集尝试走一遍：空库里已有 `public.orders`（`created_at timestamptz`、`tenant_code char(6)`、`payload jsonb`、`amount numeric(12,2)`），对它分别用四列做控制列。

| 步 | 谁在动 | 传入控制列 | `check_control_type` 返回 | 结果 |
|---|---|---|---|---|
| 0 | 起点 | —— | —— | `part_config` 空 |
| 1 | `create_partition` | `created_at` | `time` / `timestamptz` | 进时间分支，`'1 day'::interval`，建 5 张日表，`part_config` 新增一行 |
| 2 | `create_partition` | `tenant_code` | 空 / `bpchar` | 抛"只支持整数、数值、日期时间或特殊编码文本"，`part_config` 仍是一行 |
| 3 | `create_partition` | `payload` | 空 / `jsonb` | 同上，异常消息里带 `jsonb` |
| 4 | `create_partition` | `amount` | `id` / `numeric` | 进整数分支，`'1000'::bigint`，`partition_interval` 落表为文本 `1000` |
| 5 | 人工 | `ALTER TABLE orders ALTER COLUMN created_at TYPE char(6)` | —— | 目录里 `created_at` 的 `typname` 变成 `bpchar`；`part_config` 一行没变 |
| 6 | `run_maintenance` | `created_at` | 空 / `bpchar` | 时间分支条件求值为 `NULL`，不进；ID 分支条件也是 `NULL`，不进；两者都跳过，只写 `maintenance_last_run` |
| 7 | `drop_partition_time`（被维护调用） | `created_at` | 空 / `bpchar` | 外层 `<> 'time'` 为真，内层三条件全是 `NULL`，`IF NULL` 不执行 → **不抛错**，继续按时间语义往下走 |

四点值得留意。

**第一，第 2 步与第 3 步的异常消息一样，但触发位置不同。** 两列的 `exact_type` 都非空，说明列存在、只是类型不认识，于是都走到同一条异常。真正的"列不存在"是另一条消息，它在更早的一次 `attnotnull` 查询里就被拦下了。**排查时先看消息里带没带类型名**：带了说明列在、类型不对；没带（或写 `NULL`）说明列名都没对上。

**第二，`numeric` 那一步的间隔是 `'1000'`，不是 `'1 day'`。** 同一个 `p_interval` 参数在不同控制列上被解释成完全不同的东西。这就是为什么"把控制列类型从 `timestamptz` 改成 `numeric`"绝不是一次纯 DDL 操作——`partition_interval` 那一列的文本内容仍然在，但读它的 cast 换了，原本 `'1 day'` 会被 `::bigint` 直接拒绝。**类型变了，配置行里那串文本的含义跟着变，而没有任何东西提示你这一点。**

**第三，第 5 步到第 6 步之间，`part_config` 一行都没变。** 配置与目录分叉了，而配置侧完全不知道。这是"类型不存表"设计的另一面：好处是不会陈旧，坏处是**没有地方能发现这种分叉**。想发现它只能主动跑一次 `SELECT * FROM partman.check_control_type('public','orders','created_at')` 看返回空不空。

**第四，第 7 步是最反直觉的一步。** 一个本该在类型判定处就停下的调用，因为三值逻辑而继续执行。它不是 bug 报告里的那种"崩溃"，而是"用错误的语义继续工作"——比崩溃更难查。

### 为什么是四类而不是三类或五类

三类（时间/整数/其它）不够，因为 `text` 与 `uuid` 在编码器语义上虽然同类（都要 `time_encoder` + `time_decoder`），但在下游的边界反解方式不同：`show_partition_info` 里 `time` 直接 `::timestamptz`，`text`/`uuid` 要走 `time_decoder` 函数，`id` + epoch 要走 `to_timestamp` 加除数。这三条路径的代码是并列的 `ELSIF`，分类数就是代码分支数。

五类（再把 `text` 与 `uuid` 拆开）没必要，因为两者的处理在每一处都写在同一个条件里：`v_control_type IN ('text', 'uuid')` 这八个字符在多个文件里反复出现。**分类粒度只要细到"下游需要分叉的地方"，再细就是给守卫条件加长度。**

### 为什么判定结果不能是布尔

四个取值看起来可以压成两个布尔（"是时间吗"、"是整数吗"），省掉字符串比较。但没有这么做，原因是**同一处代码经常要同时处理多种类型**：`BEGIN` 里那段 `IF v_control_type IN ('time','text','uuid') OR (v_control_type = 'id' AND p_epoch <> 'none')` 就是在表达"凡是边界语义为时间的"。压成布尔之后，这个条件会变成"是时间 or 是文本 or 是 UUID or (是整数 and epoch 非空)"的位组合，可读性反而下降。**字符串枚举的代价是比较慢，收益是条件表达式能照着语义念出来。**

## 关键取舍

### 取舍一：类型不缓存，每次问系统目录

代价是每条路径都要多一次目录 join。`run_maintenance` 一轮要为每个分区集查一次，1000 个集就是 1000 次；`create_partition`、`create_sub_partition` 在建集链上会各查一两次，嵌套建集时按层数翻倍。这些查询本身很便宜（命中 `pg_class` 与 `pg_attribute` 的索引），但它们把"类型判定"这件事**固定在运行时**，于是任何想在不连库的情况下推断行为的尝试（比如写静态分析工具、生成离线文档）都必须自己复制一份映射表。

换成存表会怎样：`part_config` 加一列 `control_type`，维护时直接读，零目录访问。但 `ALTER TABLE ... ALTER COLUMN ... TYPE` 是 PostgreSQL 里最常见的运维操作之一（换时间精度、换 ID 类型、迁到 `numeric`），任何一次都会让缓存值失真，而失真的表现是"按老类型继续分表"而不是报错。**用每轮一次索引查找，换掉一整类静默错误。**

### 取舍二：白名单而不是黑名单

代价是**被接受的类型集合被写死成十一项**，任何"看起来该行"的类型都被拒：`char(n)`、浮点、数组、域、`citext`、`jsonb`。想支持一种新类型，必须改这个 `CASE`，改完还要检查下游十几处是否都能处理它——`numeric` 的加入就带了 `show_partition_info` 的一条新分支。

换成黑名单（"除了这些之外都行"）会怎样：新类型自动可用，扩展成本低。但下游每一处都假设"这四类各自的行为"，一个没被验证过的新类型会在某条 `ELSIF` 里落空，触发"Unexpected code path"这类内部错误——**错误会从"建集时明确拒绝"退化成"运行到一半内部状态不一致"**。对一个要长年无人值守跑维护的扩展来说，前者远好于后者。

### 取舍三：SQL 函数而不是 plpgsql

代价是**无法在函数内部做多步判断**：不能先判"列存在吗"再判"类型是什么"，只能一条 `SELECT` 把答案一次取出；想区分"零行"与"类型不认识"必须由调用方再查一次目录（`create_partition` 就是这么干的，它先查 `attnotnull`）。也不能在函数里 `RAISE`，所以"认不出"只能表达成空值。

换成 plpgsql 会怎样：可以 `SELECT ... INTO` 后 `IF NOT FOUND` 判断零行、可以抛出带上下文的异常、可以把"列不存在"与"类型不认识"分成两条消息。代价是每次调用都要进 plpgsql 解释器，并且这个函数在 21 处被调用（其中维护热路径上每集一次）。**用"函数体必须一条 SQL"的限制，换掉热路径上的解释器开销。**

### 取舍四：`STABLE` 而不是 `IMMUTABLE`

代价是**它永远不能进 `CHECK` 约束、不能建表达式索引、不能被查询规划器常量折叠**。作为对照，同目录的 `check_epoch_type` 与 `check_partition_type` 都是 `IMMUTABLE` 的，它们真的被 `CHECK` 约束直接调用了——`part_config.epoch` 与 `partition_type` 两列的值域就是这么守住的。

`check_control_type` 做不到同样的事，因为它的结果依赖目录内容，而目录内容在同一个语句执行期间也可能被 DDL 改变。想让"控制列类型合法"变成一条 `CHECK`，就得把类型存进表（取舍一），环形依赖。**所以这个校验永远只能落在函数体里，而函数体里的校验永远可能被绕过——这正是第七步那条空值路径存在的前提。**

## 边界与常见误解

**误解一：以为四类是 `id` / `time` / `time-custom` / `none`。** 不是。当前版本的 `general_type` 四类是 `time` / `id` / `text` / `uuid`。`time-custom` 是 4.x 时代 `partition_type` 的一个取值（在旧升级脚本里还能看到 `IF v_partition_type = 'time-custom'`），5.x 的 `check_partition_type` 只接受 `range` 与 `list`，这个取值已经不存在了。`none` 更不是类别——它是 `epoch` 列的取值之一（另外四档是 `seconds` / `milliseconds` / `microseconds` / `nanoseconds`）。把这三个词混成一类，会得出"文本分区集属于 time-custom"这种完全对不上的结论。

**误解二：以为 `numeric` 不能按 ID 分区。** 能，它在 `id` 格里。但它的间隔仍必须是整数文本（`'1000'` 可以，`'0.5'` 不行），因为下游要 `::bigint`；边界反解时会对 `numeric` 边界值做 `trunc` 而不是四舍五入，注释写明"get rid of decimal without rounding"。**"支持 numeric"支持的是列类型，不是小数间隔。**

**误解三：以为 `char(n)` 与 `varchar` 同类。** `varchar` 在 `text` 格里，`char(n)` 的 `typname` 是 `bpchar`，不在任何格里，直接被拒。`citext` 同样被拒——扩展装出来的类型对它来说只是一个陌生的 `typname`。

**误解四：以为域类型会自动按基类型判定。** 不会。函数看的是 `atttypid` 直接指向的那个 `pg_type` 行，不追 `typbasetype`。`CREATE DOMAIN ts AS timestamptz` 之后用它做控制列，`typname` 是 `ts`，判定返回空值。想用域类型，只能把域展开成基类型。

**误解五：以为"列不存在"和"类型不支持"会得到不同的返回值。** 返回值一样，都是空。区别只在调用方：`create_partition` 在调判定之前先用另一次 `pg_attribute` 查询（读 `attnotnull`）兜住了"列不存在"，所以它能把两条消息分开；而直接调 `check_control_type()` 的人拿到的永远只是一个空值。

**误解六：以为空值会让调用方立刻报错。** 不一定。`create_partition_time`、`partition_data_time`、`drop_partition_time` 这几处的守卫条件是"三种不合法情形 `OR` 起来就抛错"，而 `NULL OR NULL OR NULL` 仍是 `NULL`，`IF NULL THEN` 不执行——**空值可以从这三条守卫底下穿过去**。真正会立刻拒绝的是 `create_partition`（显式 `IF v_control_type IS NULL THEN RAISE`）与 `create_partition_id` / `drop_partition_id` / `partition_data_id`（`<> 'id'` 对空值求值为 `NULL` 也不抛，但它们的下游会因为没有匹配分支而落空）。

**误解七：以为加了 `epoch` 就是"第四类"。** 不是。`epoch` 是叠在 `id` 类上的修饰词，而且只允许配 `id`：`p_epoch <> 'none'` 配上非 `id` 类型会直接抛 `p_epoch can only be used with an integer based control column`。`check_subpartition_limits` 里那句 `IF v_top_control_type = 'id' AND v_top_epoch <> 'none' THEN v_top_control_type := 'time'` 才是它的真实地位——**一个把"整数时间"归一成"时间"的补丁，不是第五个类别。**

**误解八：以为控制列类型只在建集时判一次。** 每轮维护、每次建子表、每次展示分区、每次回收都会重新判。好处是类型改了能立刻反映；坏处是类型改坏之后，**维护会在类型判定处静默跳过**（时间与 ID 两个分支的条件都求值为 `NULL`），只写一个 `maintenance_last_run`，不报错。要发现它只能主动查一次目录。

**误解九：以为 21 个调用点的守卫是同一套规则。** 至少五种写法，而且在"`id` + epoch 该不该拒"这一点上不一致：`partition_data_id` 拒绝它，`drop_partition_id` 不拒绝。正常路径上撞不到，因为维护已经把这类集合分派给了时间版本；直接调用回收函数时就会按纯整数语义算保留期。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `sql/functions/check_control_type.sql` | `check_control_type` | 函数签名、`LANGUAGE sql STABLE`、固定的 `search_path` |
| `sql/functions/check_control_type.sql` | `general_type` | 四类取值的第一列返回，空值表示认不出 |
| `sql/functions/check_control_type.sql` | `exact_type` | 原始 `typname`，下游四种用法的输入 |
| `sql/functions/check_control_type.sql` | `typname` | `CASE` 的被判表达式，四格映射的唯一来源 |
| `sql/functions/create_partition.sql` | `v_control_type` | 建集时唯一一次全类判定，决定走时间分支还是整数分支 |
| `sql/functions/create_partition.sql` | `v_control_exact_type` | 与声明的分区键列名与类型逐字比对 |
| `sql/functions/create_partition.sql` | `v_id_interval` | 只有 `id` 且 `epoch = 'none'` 才走的 `::bigint` |
| `sql/functions/create_partition_time.sql` | `v_control_type` | "reject 非时间"那一类守卫的最长写法 |
| `sql/functions/create_partition_time.sql` | `v_time_encoder` | `text`/`uuid` 的放行条件之一 |
| `sql/functions/run_maintenance.sql` | `v_partition_expression` | `id` + epoch 的 `to_timestamp` 包装按档位分叉 |
| `sql/functions/run_maintenance.sql` | `v_exact_control_type` | 取了却只进 `RAISE DEBUG`，说明建集后它确实闲置 |
| `sql/functions/show_partition_info.sql` | `v_exact_control_type` | `int` 家族与 `numeric` 的两种边界反解 |
| `sql/functions/show_partition_info.sql` | `child_start_id` | 反解结果，`numeric` 分支多做一次 `trunc` |
| `sql/functions/drop_partition_time.sql` | `v_control_type` | "无条件拒绝 `text`/`uuid`"那一类守卫 |
| `sql/functions/check_subpartition_limits.sql` | `v_top_control_type` | `id` + epoch 被显式归一成 `time` 的那一行 |

## 参考

- [pg_partman 源码仓库](https://github.com/pgpartman/pg_partman)：`sql/functions/check_control_type.sql` 是全文的出处，四类映射与四次 join 都在这一条 SQL 里。
- [pg_partman 官方文档](https://github.com/pgpartman/pg_partman/blob/main/doc/pg_partman.md)：`p_control` 的原文"Must be a time, integer, text or uuid based column"，以及 `text`/`uuid` 必须配编码器与解码器的说明。
- [PostgreSQL 文档：系统目录](https://www.postgresql.org/docs/current/catalogs.html)：`pg_type`、`pg_attribute`、`pg_class`、`pg_namespace` 四张表的列语义，是理解那四个 join 与 `atttypid` 指向关系的基础。
- [PostgreSQL 文档：系统目录中类型与属性](https://www.postgresql.org/docs/current/catalog-pg-type.html)：`typname` 与 `typbasetype` 的区别，解释了为什么域类型不会被自动展开。
- [PostgreSQL 文档：函数易变性分类](https://www.postgresql.org/docs/current/xfunc-volatility.html)：`STABLE` 与 `IMMUTABLE` 的语义差别，是"这个函数为什么不能进 CHECK 约束"的权威依据。
- [PostgreSQL 文档：CREATE DOMAIN](https://www.postgresql.org/docs/current/sql-createdomain.html)：域类型在目录中的表示方式，对应"误解四"。

## 与主核 / AI 的关系

主核没有"表由哪个列切成几段"的概念，也没有"控制列类型决定了参数怎么解释"这类隐式契约。对照这一页，五条工程启示：

1. **枚举型的分类结果不要用布尔压缩。** `general_type` 四个字符串看起来浪费，但每一处使用它的条件都能照着语义念出来。给 agent 设计内部状态时，如果过早压成位标志，下一个维护者就要在脑子里展开位运算才能读懂分支。
2. **"探测函数返回空值 + 调用方决定拒绝"比"探测函数自己抛错"更灵活，但必须配一条规则：每一处 `IF` 都要显式写出空值分支。** 这里的 21 处调用点里有几处靠三值逻辑"恰好"没抛错，行为正确纯属巧合。让 agent 生成这类守卫时，条件里应该带 `IS NULL` 或 `IS DISTINCT FROM`，不要依赖 `NULL` 在 `OR` 链里的传染性。
3. **把"类型判定"与"类型归一化"分成两步，比在判定里加特例清楚。** `id` + epoch 的组合先被判成 `id`，再在需要边界语义的地方显式改成 `time`。这个两步写法比在 `CASE` 里加第五个类别更容易核对。
4. **白名单的每一项都要在下游找到对应的分支。** `numeric` 一进 `id` 格，`show_partition_info` 就多了一条 `trunc` 分支。给 agent 加"支持一种新类型"时，正确的检查项不是"判定函数改了吗"，而是"下游每一处按类型分叉的 `ELSIF` 都覆盖了吗"。
5. **可以运行时重算的东西，不要缓存成配置。** 缓存的前提是有一套同步机制；没有同步机制的缓存，坏掉的时候表现出来的不是报错而是错误行为。让 agent 设计配置表时，"这一列能不能从别处算出来"应该是一个必答问题——能算出来的答案，存进去就是给自己埋一条静默失败路径。

---
project: pgroonga
feature: pgroonga-handler
title: pgroonga_handler 与索引访问方法注册
page_type: feature
schema_version: 2
refs:
  - path: src/pgroonga.c
    symbols: [pgroonga_handler, PGrnIndexIsPGroonga, _PG_init, pgroonga_validate]
  - path: src/pgroonga.h
    symbols: [PGRN_N_STRATEGIES, PGrnMatchStrategyNumber, PGrnSimilarDistanceConditionStrategyV2Number, PGrnIndexIsPGroonga]
  - path: src/pgrn-options.c
    symbols: [PGrnInitializeOptions, pgroonga_options, PGrnOptions]
  - path: src/pgrn-compatible.h
    symbols: [PGRN_SUPPORT_PARALLEL_INDEX_BUILD, PGRN_SUPPORT_AMTRANSLATE_ROUTINE]
  - path: src/pgrn-check.h
    symbols: [PGrnCheckRC, PGrnGrnRCToPGErrorCode]
  - path: data/pgroonga.sql
    symbols: [pgroonga_handler, index_am_handler]
---

# pgroonga_handler 与索引访问方法注册

## 先讲个场景

你在一个内容站上做搜索。表里有三百万篇文章，用户输入一个词，你希望它按相关度排好序返回前二十条。用 `LIKE '%词%'` 你一定试过，结果是全表扫一遍、几秒钟起步、还排不出相关度——因为 `LIKE` 只能回答"里面有没有这个子串"，它不知道哪一篇更相关，也不知道日文和中文该从哪里切词。

于是你装上 pgroonga，照着文档写下这一行：

```sql
CREATE INDEX pgroonga_content_index ON articles USING pgroonga (content);
```

索引建好了，接下来 `WHERE content &@~ '搜索词'` 一瞬间返回，`ORDER BY pgroonga_score(tableoid, ctid) DESC` 也真的把最相关的排在了前面。整个过程里你没有写一行 C 代码、没有调过一次 Groonga 的 API，甚至连 `CREATE EXTENSION` 之后库是怎么接进来的都没关心过。

但 PostgreSQL 凭什么知道 `USING pgroonga` 这五个字该交给谁处理？它并不认识 pgroonga。内核只认识一套固定形状的回调表：你怎么建索引、怎么插一行、怎么开始一次扫描、怎么取下一条、怎么估算代价、怎么解析索引选项——一共二十几个函数指针。任何一个扩展想变成一种"索引访问方法"（access method，下文简称 AM），唯一要做的就是把这张表填满，然后让那五个字能查到这张表。

这一页讲的就是这条入口链：`data/pgroonga.sql` 里的一句 `CREATE ACCESS METHOD`，如何在内核里长出一条 `pg_am` 目录项；这条目录项指向 C 函数 `pgroonga_handler`，而这个函数用二十来行赋值把 `IndexAmRoutine` 填好；随后每一次 `CREATE INDEX`、每一次 `WHERE`、每一次 `VACUUM`，内核都从这份被缓存起来的结构体里取对应的函数指针去调用。

看懂之后你会明白三件看起来很奇怪的事：为什么 pgroonga 明明声明了 `amcanunique = true`，建唯一索引却会被拒绝；为什么 `pgroonga_validate` 这个回调什么都不检查，直接 `return true`；以及为什么判断"这个索引是不是 pgroonga 的索引"时，代码比较的不是名字也不是 OID，而是 `aminsert` 这一个函数指针的地址。

## 一句话职责

`pgroonga_handler` 是 pgroonga 向 PostgreSQL 交付 AM 实现的唯一出口：它 `makeNode` 出一份零初始化的 `IndexAmRoutine`，填上 19 个能力位（`amstrategies = PGRN_N_STRATEGIES`、`amcanunique`、`amcanmulticol`、`amcanorderbyop` 等）与 22 个回调指针（`ambuild` → `pgroonga_build`、`aminsert` → `pgroonga_insert`、`ambeginscan` → `pgroonga_beginscan`、`amgettuple` → `pgroonga_gettuple`、`amoptions` → `pgroonga_options` 等），交给内核的 `GetIndexAmRoutine` 一次性取走并挂到索引关系的 `rd_indam` 上；而这条通路的第一环，是扩展脚本里 `CREATE ACCESS METHOD pgroonga TYPE INDEX HANDLER pgroonga_handler` 写进 `pg_am` 的那一行。

## 机制是什么

### 它解决什么

三个具体问题，每一个都是"扩展想变成索引"绕不过去的坎：

1. **把"索引"这个抽象从内核里让出来**。在 PostgreSQL 9.6 之前，索引访问方法是编译进内核的硬编码：btree、hash、gist、gin、spgist、brin 各有一份 `amxxxhandler()`，想加第七种只能改内核源码重新编译。9.6 引入 `CREATE ACCESS METHOD` 与 `pg_am` 目录项之后，"一种索引"退化成"一个返回 `IndexAmRoutine` 的函数"，扩展装进来就能注册。**pgroonga 能作为一个普通扩展存在，前提就是这条抽象已经存在**——它不需要内核认识 Groonga，只需要内核认识函数指针。

2. **让优化器和执行器用同一种方式对待所有索引**。`amcostestimate` 决定这个索引贵不贵、优化器要不要选它；`ambeginscan` / `amrescan` / `amgettuple` / `amendscan` 是执行器的四段式；`ambuild` / `ambuildempty` 负责建索引；`ambulkdelete` / `amvacuumcleanup` 负责清理。这些名字对 pgroonga 和对 btree 完全一样，所以 `EXPLAIN`、并行扫描、`VACUUM`、`REINDEX`、`CLUSTER` 这些上层路径**一行代码都不用为 pgroonga 特判**。

3. **把"能力"和"实现"分开声明**。`amcanorder`、`amcanmulticol`、`amsearcharray`、`amcanparallel` 这些布尔位不参与实际调用，它们是给内核做**前置判定**用的：不支持多列的 AM 在 `CREATE INDEX` 阶段就被拦住，不支持并行的 AM 不会被排进并行计划。pgroonga 把这些位几乎全填 `true`，等于声明"我能吃下 PostgreSQL 索引的所有常规用法"，代价是每个 `true` 背后都得有真实实现撑着——第 6 步会看到 `amcanunique` 就是那个没撑住的例子。

### 它不解决什么

四条边界，都是读这页时最容易越界的地方：

- **不负责 Groonga 那边的初始化**。`pgroonga_handler` 只填结构体，它既不 `grn_init` 也不打开数据库。那些事在 `_PG_init` 里：`grn_init()`、`grn_thread_set_get_limit_func`、`grn_set_segv_handler`、`grn_ctx_init`、`PGrnInitializeBuffers`、`PGrnInitializeCustomScan`、最后 `PGrnInitializeOptions`。两个函数的分工很清楚：**`_PG_init` 管"库活着"，`pgroonga_handler` 管"库对内核长什么样"**。
- **不负责建表、建 sources 表、建词典**。`CREATE INDEX USING pgroonga` 真正落地时走的是 `pgroonga_build`，它才会去建 Groonga 的 sources 表与词典。handler 只是把 `ambuild` 指向它，自己一行 Groonga 调用都没有。
- **不是每建一次索引就调一次**。`pgroonga_handler` 的返回值被 relcache 缓存进 `rd_indam`，同一个索引的整个生命周期里只调一次；同一个后端里访问同一个索引也不会重调。所以 handler 里不能放"每次扫描都要做一次"的逻辑——它跑的次数比你想象的少得多。
- **不做权限校验**。`CREATE ACCESS METHOD` 要求超级用户（内核 `CreateAccessMethod` 里明确写着 `Must be superuser to create an access method.`），`CREATE OPERATOR CLASS` 也要求超级用户。这些检查全在内核侧，pgroonga 的 handler 里没有任何一行权限代码。

### 上下游是谁

- **上游**：`data/pgroonga.sql` 里 `CREATE FUNCTION pgroonga_handler(internal) RETURNS index_am_handler AS 'MODULE_PATHNAME', 'pgroonga_handler' LANGUAGE C;` 建出 SQL 层函数，紧接的 `CREATE ACCESS METHOD pgroonga TYPE INDEX HANDLER pgroonga_handler;` 把它的 OID 写进 `pg_am.amhandler`。`index_am_handler` 是伪类型，它的输出函数 `index_am_handler_out` 让这个返回值不可能被 SQL 层当普通值使用（只在 C 层有意义）。
- **下游**：内核 `GetIndexAmRoutine(Oid amhandler)` 用 `OidFunctionCall0` 调这个函数，拿到 `Datum` 转成 `const IndexAmRoutine *`，再用 `IsA(routine, IndexAmRoutine)` 校验 tag，最后 `Assert` 十一个必需回调非空。校验通过后，`InitIndexAmRoutine` 把它挂到 `relation->rd_indam`。
- **邻居**：`PGRN_N_STRATEGIES`（定义在 `src/pgroonga.h`）是策略号上界，运维层面表现为 31 个 `CREATE OPERATOR CLASS ... USING pgroonga`；`pgrn-options.c` 的 `PGrnInitializeOptions` 注册 reloption 种类，`pgroonga_options` 负责把 `WITH (tokenizer=...)` 解析成 `PGrnOptions`。

<figure class="wiki-viz" data-viz="pgroonga-am-layers" data-kind="arch-layers" data-title="pgroonga_handler 只是三层之间的一张契约：SQL 目录项、C 层回调表、Groonga 对象各在哪一层"></figure>

## 数据结构长什么样

### IndexAmRoutine 被切成两段

这个结构体定义在内核的 `access/amapi.h`，是 pgroonga 与 PostgreSQL 之间唯一的契约面。它有两段，顺序固定：

第一段是**属性段**，从 `NodeTag type` 开始，到 `Oid amkeytype` 结束，共约 20 个字段，全是 `uint16` / `bool` / `uint8` / `Oid`。这一段不参与调用，只被内核读来做判定：`amstrategies` 决定算子号合法上界，`amcanunique` 决定 `CREATE UNIQUE INDEX` 放不放行，`amcanmulticol` 决定多列索引放不放行，`amcaninclude` 决定 `INCLUDE` 子句放不放行。

第二段是**接口段**，从 `ambuild` 到 `amtranslatestrategy`，全是函数指针。这一段有三十多个槽位，但只有十一个被 `GetIndexAmRoutine` 断言为非空：`ambuild`、`ambuildempty`、`aminsert`、`ambulkdelete`、`amvacuumcleanup`、`amcostestimate`、`amoptions`、`amvalidate`、`ambeginscan`、`amrescan`、`amendscan`。其余槽位可以留空，留空即表示"这个 AM 不支持这项能力"。

pgroonga 的赋值分布很有信息量：**属性段填了 19 条，接口段填了 22 条**（其中 `ammarkpos` 与 `amrestrpos` 是显式写 `NULL`，等于主动声明"我不做 mark/restore"，因为 Groonga 的搜索结果是物化的、可以随时回跳）。剩下的槽位——`amoptsprocnum`、`amcanhash`、`amconsistentequality`、`amconsistentordering`、`aminsertcleanup`、`amgettreeheight`、`amproperty`、`amadjustmembers`、`amsummarizing`——一条都没写。

### 为什么可以不写那九个槽位

因为 `makeNode` 不是 `palloc` 而是 `palloc0`：内核的 `newNode` 里明确写着 `result = (Node *) palloc0(size);`，然后把 `type` 填成 `T_IndexAmRoutine`。所以 handler 里 `IndexAmRoutine *routine = makeNode(IndexAmRoutine);` 一执行，整块内存已经是零，`false` 和 `NULL` 都到位了。

这件事不是风格问题，它决定了 handler 的写法：**只需要写"我要打开的能力"，不需要写"我要关闭的能力"**。加一个新版本内核时，如果它新增了一个布尔位而语义是"默认不支持"，pgroonga 一个字都不用改就自动是"不支持"；只有当新版本默认语义反过来时才会出问题——所以这种零初始化约定本身就是一种向后兼容策略。

顺带一个副作用：`makeNode` 分配在**当前内存上下文**里。`InitIndexAmRoutine` 在调 handler 之前特意 `MemoryContextSwitchTo(relation->rd_indexcxt)`，注释解释了原因——"我们以前规定 amhandler 返回 palloc 出来的结构体，现在推荐返回静态结构体，但为了不彻底打断老的外部 AM，就让 handler 在索引关系自己的上下文里跑"。pgroonga 用的是 `makeNode` 而非静态结构体，所以它正好落在被兼容的那一侧：**这块内存跟着索引关系活，索引关系关掉就释放**。

### 那 49 个策略号

`routine->amstrategies = PGRN_N_STRATEGIES;` 这一句最容易读错。`PGRN_N_STRATEGIES` 名字里有 `N`（个数），但它的定义是：

```c
#define PGRN_N_STRATEGIES PGrnSimilarDistanceConditionStrategyV2Number
```

而 `PGrnSimilarDistanceConditionStrategyV2Number` 的值是 49。也就是说这个宏的语义是**最大策略号**，不是策略个数。原因在内核：`CREATE OPERATOR CLASS` 时 `maxOpNumber = amroutine->amstrategies;`，然后拿每个 `OPERATOR n` 里的 n 去和它比，超了报 `invalid operator number`。所以 `amstrategies` 的真实含义是"合法算子号的上界"，填"个数"反而会漏掉最后几个。

`src/pgroonga.h` 里这一串宏是 pgroonga 的算子账本，号段可以分成三段读：

| 号段 | 含义 | 代表 |
|---|---|---|
| 1–11 | v1 老算子，与 btree 号段对齐 | `PGrnLessStrategyNumber` = 1、`PGrnMatchStrategyNumber` = 8（`%%`）、`PGrnQueryStrategyNumber` = 9（`@@`） |
| 12–41 | v2 算子，`&@` 系列与 `&@~` 系列 | `PGrnMatchStrategyV2Number` = 12、`PGrnQueryStrategyV2Number` = 28、`PGrnEqualStrategyV2Number` = 38 |
| 42–49 | 带 `pgroonga_condition` 的算子 | `PGrnMatchConditionStrategyV2Number` = 42、`PGrnSimilarDistanceConditionStrategyV2Number` = 49（`<&@*>`） |

中间还夹着一批标了 `Deprecated` 的号（13、14、19、24、25、26、27），它们对应的算子已经废弃，但**号不能删也不能复用**——因为号写进了用户数据库里的 `pg_opclass` 目录，删掉号等于让老集群升级后 opclass 校验直接失败。这也是 31 个 opclass 里还留着 `OPERATOR 13 &?`（注释写着 `For backward compatibility`）的原因。

### 一次扫描的状态挂在 opaque 上

handler 自己不持有状态，它交付的是**回调**，而回调的状态挂在别处。执行器给每个索引扫描准备一个 `scan->opaque`，pgroonga 在 `pgroonga_beginscan` 里 `malloc` 一块 `PGrnScanOpaqueData` 塞进去。这个结构体是"一次扫描"的全部家当：

```c
typedef struct PGrnScanOpaqueData
{
	Relation index;
	MemoryContext memoryContext;
	Oid dataTableID;
	grn_obj *sourcesTable;
	grn_obj *sourcesCtidColumn;
	grn_obj *ctidResolveTable;
	grn_obj minBorderValue;
	grn_obj maxBorderValue;
	grn_obj *searched;
	grn_obj *sorted;
	grn_obj *targetTable;
	grn_obj *indexCursor;
	grn_table_cursor *tableCursor;
	grn_obj *ctidAccessor;
	grn_obj *scoreAccessor;
	grn_id currentID;
	grn_obj canReturns;
	dlist_node node;
	slist_head primaryKeyColumns;
	grn_obj *scoreTargetRecords;
} PGrnScanOpaqueData;
```

三个字段段值得单独看。**第一段是"检索产物"**：`searched` 是 Groonga 搜索出来的结果表，`sorted` 是排序后的版本，`targetTable` 是最终取数的目标表。三者是流水线关系，每一步都可能为空（比如没有 `ORDER BY` 就不建 `sorted`）。**第二段是"取值通道"**：`ctidAccessor` 把 Groonga 记录 ID 映射回 PostgreSQL 的 ctid，`scoreAccessor` 取相关度分数，`currentID` 是游标位置。**第三段是"资源管理"**：`memoryContext` 是这次扫描专属的内存上下文，`node` 把这块 opaque 挂进全局链表 `PGrnScanOpaques`。

最后那个 `dlist_node node` 是整页里最容易被忽略、但最关键的字段：**它让所有活跃的 opaque 串成一条链**。`_PG_init` 里 `RegisterResourceReleaseCallback(PGrnReleaseScanOpaques, NULL)` 把链表的清理挂到了事务结束的回调上，所以即使查询中途报错、`pgroonga_endscan` 没被调到，这块内存也不会漏。

<figure class="wiki-viz" data-viz="pgroonga-amroutine-fields" data-kind="struct-layout" data-title="IndexAmRoutine 的属性段与接口段：哪些槽位 pgroonga 填了，哪些留零"></figure>

## 怎么实现的

### 第一步：SQL 脚本里的两行注册

整条链的起点在 `data/pgroonga.sql`，一处 `DROP` 加两句 `CREATE`：

```sql
DROP ACCESS METHOD IF EXISTS pgroonga CASCADE;
CREATE FUNCTION pgroonga_handler(internal)
	RETURNS index_am_handler
	AS 'MODULE_PATHNAME', 'pgroonga_handler'
	LANGUAGE C;
CREATE ACCESS METHOD pgroonga
	TYPE INDEX
	HANDLER pgroonga_handler;
```

三件事按顺序发生。`DROP ... CASCADE` 是为了让 `CREATE EXTENSION` 可以重入——如果库里已经有一个同名 AM（比如从旧版本升级上来），先拆掉，连带依赖它的 opclass 一起拆，后面会重建。`CREATE FUNCTION` 建出一个 C 函数，`'MODULE_PATHNAME'` 会被 `pgroonga.control` 里的 `module_pathname = '$libdir/pgroonga'` 替换，指向真正编译出来的动态库。`CREATE ACCESS METHOD` 往 `pg_am` 写一条：名字 `pgroonga`、类型 `AMTYPE_INDEX`、处理函数 OID 指向刚建的函数。

`RETURNS index_am_handler` 用的是伪类型（`pg_type.dat` 里 OID 325，`typtype = 'p'`）。它的输入/输出函数是 `pseudotypes.c` 里由 `PSEUDOTYPE_DUMMY_IO_FUNCS(index_am_handler)` 生成的桩函数，两个都直接 `ereport(ERROR, "cannot accept a value of type %s")` / `"cannot display a value of type %s"`——**这个类型在 SQL 层完全不可进出**：拿不到字面量，也没法存进表，连 `SELECT` 出来都会报错。

这条约束是真的被用上的：`amcmds.c` 的 `lookup_am_handler_func` 要求 handler 函数**恰好一个 `internal` 参数**（`LookupFuncName(handler_name, 1, funcargtypes, false)`，`funcargtypes[0] = INTERNALOID`），并且返回值必须**精确等于** `INDEX_AM_HANDLEROID`，否则报 `function %s must return type index_am_handler`。所以伪类型在这里起的是双向门禁的作用：**它挡住了 SQL 层的误用，同时给了内核一个可以严格核对的签名**——handler 的返回值不是数据，是内核内部对象地址，绝不该出现在任何 SQL 表达式里。

`data/pgroonga--1.2.3--2.0.0.sql` 里的升级脚本包了一层 `DO LANGUAGE plpgsql`，逻辑更绕：先 `EXECUTE 'DROP ACCESS METHOD IF EXISTS pgroonga'`，再建函数、建 AM；如果撞上 `dependent_objects_still_exist`（有对象还依赖着这个 AM），就退而求其次——只建函数，然后直接 `UPDATE pg_catalog.pg_am SET amhandler = 'pgroonga_handler' WHERE amname = 'pgroonga'`。**这是从"没有 pg_am 目录项的旧内核"迁移过来时唯一可行的路子**：AM 的壳子是内核预置的，扩展只能改它的处理函数指向。

### 第二步：内核怎么把 routine 拿到手

`GetIndexAmRoutine` 短得可以整段读完：

```c
	datum = OidFunctionCall0(amhandler);
	routine = (const IndexAmRoutine *) DatumGetPointer(datum);

	if (routine == NULL || !IsA(routine, IndexAmRoutine))
		elog(ERROR, "index access method handler function %u did not return an IndexAmRoutine struct",
			 amhandler);
```

`OidFunctionCall0` 是"按函数 OID 调零参数函数"的通用入口，它内部完成 `fmgr` 查表与调用——对 C 函数就是一次指针跳转，对 SQL/PL 函数则要起执行器。这里能安全地用它，注释给的理由很硬："如果 amhandler 是内建函数，这条路径不涉及任何目录访问，因此可以安全地用来给系统目录建索引时用"——`relcache.c` 正是依赖这一点。

`IsA` 校验的是 `NodeTag`。`makeNode(IndexAmRoutine)` 把 `type` 填成 `T_IndexAmRoutine`，所以这一关过得很自然；但如果有人手写一个静态结构体却忘了设 tag，这里会直接报错。紧接着那十一个 `Assert` 只在 assertion 打开的构建里生效，生产构建里它们是空的——**这是内核的选择：信任 AM 提供者，用断言在开发期兜底**。

### 第三步：handler 函数体逐段看

函数体从 `makeNode` 开始，按属性段、接口段两批赋值，最后 `PG_RETURN_POINTER(routine)`。属性段里有几条值得单独说：

`amcanorderbyop = true` 是 pgroonga 的立身之本。它的意思是"我支持 `ORDER BY 算子(列)`"——也就是 `ORDER BY content <&@*> '词'`、`ORDER BY pgroonga_score(...)` 这类"按算子结果排序"。没有这一位，全文检索就只能先取回全部命中再排序，`ORDER BY ... LIMIT 20` 会退化成全量。`amcanorder = true` 则是另一回事：它说的是"支持 `ORDER BY 列`"，靠 opclass 里 1–5 号算子实现。31 个 opclass 里有 12 个完整写了 `OPERATOR 1 <, OPERATOR 2 <=, OPERATOR 3 =, OPERATOR 4 >=, OPERATOR 5 >` 这五条——`pgroonga_varchar_ops`、`pgroonga_bool_ops`、`pgroonga_int2_ops` / `int4` / `int8`、`pgroonga_float4_ops` / `float8`、`pgroonga_timestamp_ops`、`pgroonga_timestamptz_ops`、`pgroonga_uuid_ops`，外加 `pgroonga_text_term_search_ops_v2` 与 `pgroonga_varchar_term_search_ops_v2`。纯全文检索的那些 opclass（`pgroonga_text_full_text_search_ops`）反而只有 6/7/8/9/12/13/28 这些检索号，不参与"按列排序"。还有一个半残的 `pgroonga_int4_array_ops`，只写了 `OPERATOR 3 =`——数组只能等值比较，没有全序。

`amoptionalkey = true` 表示"不要求第一个索引列必须有约束"。全文检索的典型查询是 `WHERE content &@~ '词'`，这里 `content` 就是第一列，约束存在；但 `WHERE TRUE` 这种不带任何约束的扫描 pgroonga 也接受，所以填 `true`。

`amsearcharray = true` 对应 `IN (...)`。执行器把 `col IN (a, b, c)` 表达成 `ScalarArrayOpExpr`，交给 AM 的 `amsearcharray` 能力位。pgroonga 把它翻译成 Groonga 的 OR 表达式，一次检索搞定，不走 N 次扫描。

`amsearchnulls = false` 是个明确的"我不做"：`IS NULL` / `IS NOT NULL` 不能靠 pgroonga 索引加速，因为 Groonga 的索引列里没有"SQL NULL"这个概念（未写入就是没值，与 NULL 不等价）。

`amstorage = false`、`amkeytype = InvalidOid` 两句在讲同一件事：**索引里存的数据类型就是列的类型，不做替换**。对比 gin 就明白了——gin 的 `amstorage = true`，因为它在索引里存的是 `tsvector` 这类"索引专用类型"而不是原列类型；`amkeytype = InvalidOid` 表示"我支持多种键类型"，gin 则把它填成 `text` 之类。

`amparallelvacuumoptions = VACUUM_OPTION_PARALLEL_BULKDEL` 只开了一位：允许并行 `ambulkdelete`，不开并行 cleanup。理由是 pgroonga 的清理动作大头在 Groonga 侧，分给多个 worker 没有收益。

### 第四步：接口段的三个必需组

22 条赋值可以按用途分三组读。

**建索引组**：`ambuild = pgroonga_build`（扫堆表建索引）、`ambuildempty = pgroonga_buildempty`（给 `UNLOGGED` 表建空索引）、`ambulkdelete`（删失效项）、`amvacuumcleanup`（收尾统计）。这四个名字对任何 AM 都一样，区别全在实现里。

**扫描组**：`ambeginscan` → `amrescan` → `amgettuple` / `amgetbitmap` → `amendscan`。`amgettuple` 与 `amgetbitmap` **两个都填了**（内核 `amapi.h` 里这两个槽位的注释都标着 `can be NULL`）：填了 `amgetbitmap` 意味着执行器可以对 pgroonga 索引做 bitmap index scan（适合命中很多行的场景），填了 `amgettuple` 意味着也可以做普通 index scan（适合 `LIMIT 20` 这种只要少量行的场景）。两个都填，优化器就能按代价二选一。对照内核自带的六个 AM：nbtree、gist、hash、spgist 都是两个都填，只有 gin 与 brin 是纯 bitmap（`amgettuple = NULL`）——所以"两个都填"在这套接口里是主流做法，不是特例。

**规划组**：`amcostestimate`、`amoptions`、`amvalidate`、`ambuildphasename`、`amcanreturn`，外加上并行三件套。这一组不参与"取数据"，但决定了有没有机会被选中、`EXPLAIN` 里显示什么、`CREATE INDEX` 的进度条怎么走。

`ambuildphasename` 是 pgroonga 用得最"显眼"的一个：

```c
	switch (phrase)
	{
	case PROGRESS_CREATEIDX_SUBPHASE_INITIALIZE:
		return "initializing";
	case PROGRESS_PGROONGA_PHASE_IMPORT:
		return "importing";
	...
```

`pgroonga.c` 顶部定义了 `PROGRESS_PGROONGA_PHASE_*` 一组子阶段号（2–8）：`IMPORT`、`INDEX`、`INDEX_LOAD`、`INDEX_COMMIT`、`DONE`、`INDEX_VECTORIZE`、`INDEX_CLUSTER`。但 `pgroonga_buildphrasename` 的 `switch` 只覆盖前五个 —— `INDEX_VECTORIZE`（7）与 `INDEX_CLUSTER`（8）虽然在 `PGrnBuildCallback` 里会通过 `pgstat_progress_update_param(PROGRESS_CREATEIDX_SUBPHASE, ...)` 更新子阶段号，名字却落到 `default` 分支返回 `NULL`。

回调的消费点在视图定义里：`pg_stat_progress_create_index` 的 `phase` 列在 `param10 = 2` 那一支写的是

```sql
'building index' || COALESCE((': ' || pg_indexam_progress_phasename(S.param9::oid, S.param11)), '')
```

也就是说这个回调的返回值**不替换 `building index`，而是拼在它后面**。所以大表上 `CREATE INDEX` 的 `phase` 会显示成 `building index: importing` → `building index: indexing` → … → `building index: indexing (committing)`，最后落到 `building index: done`；向量化与聚类两个子阶段则只剩 `building index`（`NULL` 被 `COALESCE` 吃掉）。**这是把内部阶段暴露给运维的最便宜方式：不新增视图、不改协议，只填一个返回字符串的回调** —— 而它没覆盖全这件事，也顺带说明这类回调的维护成本就是"加了阶段号别忘了加 case"。

### 第五步：relcache 把 routine 缓存起来

`InitIndexAmRoutine` 是整条链里最容易被跳过、但最影响理解的一段：

```c
	oldctx = MemoryContextSwitchTo(relation->rd_indexcxt);
	relation->rd_indam = GetIndexAmRoutine(relation->rd_amhandler);
	MemoryContextSwitchTo(oldctx);
```

两件事同时发生。**一是缓存**：`rd_indam` 挂在 `Relation` 上，而 `Relation` 由 relcache 管理，所以一次 `pgroonga_handler` 调用能服务整个会话里对该索引的所有访问，索引被 DDL 变更触发 relcache 失效时才重新取。**二是内存归属**：`rd_indexcxt` 是索引关系专属的上下文，缓存在它里面的结构体跟着关系一起释放，不会漏到 `CacheMemoryContext` 里长期占着。

这解释了一个实践问题：为什么 handler 里不能有"每次都改全局状态"的逻辑。它跑的次数等于"这个索引在这个后端里被 relcache 初始化了几次"，而不是"被扫描了几次"。想让某个东西每次扫描都刷新，得挂到 `pgroonga_beginscan` 或 `pgroonga_rescan` 里——`PGrnScanOpaqueReinit` 就是为此存在的。

### 第六步：CREATE INDEX 时的四道门

`CREATE INDEX` 走到 AM 之前，已经在 `indexcmds.c` 里过了四道检查，每一道都读 handler 填的属性位：

```c
	if (stmt->unique && !stmt->iswithoutoverlaps && !amRoutine->amcanunique)
		ereport(ERROR, ... "does not support unique indexes");
	if (stmt->indexIncludingParams != NIL && !amRoutine->amcaninclude)
		ereport(ERROR, ... "does not support included columns");
	if (numberOfKeyAttributes > 1 && !amRoutine->amcanmulticol)
		ereport(ERROR, ... "does not support multicolumn indexes");
	if (exclusion && amRoutine->amgettuple == NULL)
		ereport(ERROR, ... "does not support exclusion constraints");
```

四道门分别对应 `amcanunique`、`amcaninclude`、`amcanmulticol` 三位和 `amgettuple` 一个指针。注意第四道的写法：**它不看某个布尔位，直接看 `amgettuple` 是否为 NULL**。这是因为"能不能做排除约束"等价于"能不能按顺序逐条取值"，而这件事没有单独的属性位，只能用接口是否实现来推断。

pgroonga 这四道门全过：`amcanunique`、`amcaninclude`、`amcanmulticol` 都是 `true`，`amgettuple` 非空。所以 `CREATE UNIQUE INDEX ... USING pgroonga` 在这一步**不会被拦住**——它会在更后面被拦住，见下一节。

### 第七步：唯一索引的两道检查

这是本页最值得记住的一处不一致。handler 里写着：

```c
	routine->amcanunique = true;
```

而 `pgroonga_build` 开头写着：

```c
	if (indexInfo->ii_Unique)
		PGrnCheckRC(GRN_FUNCTION_NOT_IMPLEMENTED,
					"%s unique index isn't supported",
					tag);
```

**声明"支持唯一索引"，实现里直接报错。** 这两句放在一起看像是自相矛盾，但拆开看各有各的用途。

`amcanunique` 在内核里只被三处读：`indexcmds.c` 建索引前的统一检查（`if (stmt->unique && !amRoutine->amcanunique) ereport(ERROR, ...)`）、`tablecmds.c` 里把它设成 `REPLICA IDENTITY` 的门槛（`(!indexRel->rd_indam->amcanunique || !indexRel->rd_index->indisunique)` 就报 "cannot use non-unique index as replica identity"）、以及 `amutils.c` 里给 `pg_index_column_has_property` 之类的属性查询返回 `can_unique`。**它不决定插入时由谁做唯一性检查**——那件事在内核里看的是索引自己的 `pg_index.indisunique` 与 `indimmediate`（`execIndexing.c` 里 `UNIQUE_CHECK_NO` / `PARTIAL` / `YES` 三档就是按这两项选的），与 AM 的能力位无关。

所以这个 `true` 的真实效果是：**让 `CREATE UNIQUE INDEX ... USING pgroonga` 通过 `indexcmds.c` 那道统一检查，进入 `pgroonga_build`**，然后在 `pgroonga_build` 里被明确拒绝。为什么不在 `indexcmds.c` 就让它失败？因为两者的报错信息差别很大——能力位填 `false` 时用户看到的是内核的通用文案 `access method "pgroonga" does not support unique indexes`，看不出 pgroonga 是"没实现"还是"实现了但这次不适用"；填 `true` 之后用户看到的是 `pgroonga: [build] unique index isn't supported`，一眼知道是扩展主动拒绝。

代价是这份"主动拒绝"只在一个入口生效。`pgroonga_insert` 的签名里确实收了 `IndexUniqueCheck checkUnique`，但函数体从头到尾没用过它——**如果哪天 `pgroonga_build` 里那道检查被绕过或漏掉**（比如通过某种不走 `ambuild` 的路径建出唯一索引），插入端不会替你检查重复，唯一性就静默失效了。所以这个 `true` 本质上是一份"靠 build 阶段单点拦截"的承诺，而不是一份有实现支撑的能力声明。

结果是：`CREATE UNIQUE INDEX ... USING pgroonga` 的失败点不在 `indexcmds.c` 那条统一报错（那句会告诉你"这种方式不支持唯一索引"），而在 `pgroonga_build` 里的 `GRN_FUNCTION_NOT_IMPLEMENTED`——错误码走 `PGrnGrnRCToPGErrorCode` 映射成 `ERRCODE_FEATURE_NOT_SUPPORTED`，报错文本是 `pgroonga: [build] unique index isn't supported`。**同一件事，报错文案不一样，排查方向就完全不同**。

### 第八步：amoptions 与 reloptions 的两段式

`routine->amoptions = pgroonga_options;` 这一条把索引选项接到内核。两段式是这样分工的：

**第一段在 `_PG_init` 里**：`PGrnInitializeOptions` 先 `PGrnReloptionKind = add_reloption_kind();` 申请一个 reloption 种类（`add_reloption_kind` 返回一个尚未被任何 AM 使用的编号），然后连调 18 次 `add_string_reloption` / `add_bool_reloption` / `add_int_reloption`，把 `tokenizer`、`tokenizer_mapping`、`normalizer`、`token_filters`、`plugins`、`lexicon_type`、`normalizers`、`normalizers_mapping`、`index_flags_mapping`、`lexicon_flags_mapping`、`model`、`n_gpu_layers`、`passage_prefix`、`query_prefix` 等名字登记成"合法的 reloption"，并各自绑定校验函数（`PGrnOptionValidateTokenizer` 之类）与 `ShareUpdateExclusiveLock`。

**第二段在 `pgroonga_options` 里**：接一个 `relopt_parse_elt optionsMap[]`，18 项，每项三列——名字、`RELOPT_TYPE_STRING` / `RELOPT_TYPE_BOOL` / `RELOPT_TYPE_INT`、`offsetof(PGrnOptions, xxxOffset)`——然后一次性 `build_reloptions(reloptions, validate, PGrnReloptionKind, sizeof(PGrnOptions), optionsMap, lengthof(optionsMap));`。

`offsetof` 这一列是这套机制的核心：`build_reloptions` 内部把字符串塞进 `bytea` 的尾部数据区，然后把**偏移量**写回 `PGrnOptions` 结构体的对应 `int` 字段。所以 `PGrnOptions` 里那一堆 `int xxxOffset` 存的不是指针，是"这个字符串在本结构体尾部数据区的偏移"。这也解释了它为什么以 `int32 vl_len_` 开头——它整体是一个 varlena（变长）对象，会被塞进 `rd_options`。

两段必须都做，少一段就坏。只做第一段：选项名合法但 `pgroonga_options` 不认识，`WITH (...)` 里的值会被静默忽略。只做第二段：`optionsMap` 里写了名字，但没有 `add_reloption_kind` 登记，`build_reloptions` 找不到匹配的定义，`WITH (...)` 直接报"无法识别的参数"。

### 第九步：版本分叉全在接口签名上

handler 里两处 `#ifdef`，都在接口段：

```c
#ifdef PGRN_SUPPORT_PARALLEL_INDEX_BUILD
	routine->amcanbuildparallel = true;
#endif
```

```c
#ifdef PGRN_SUPPORT_AMTRANSLATE_ROUTINE
	routine->amtranslatecmptype = pgroonga_translatecmptype;
	routine->amtranslatestrategy = pgroonga_translatestrategy;
#endif
```

这两个宏在 `pgrn-compatible.h` 里按 `PG_VERSION_NUM` 定义：`PGRN_SUPPORT_PARALLEL_INDEX_BUILD` 要 17 以上，`PGRN_SUPPORT_AMTRANSLATE_ROUTINE` 要 18 以上。真正的麻烦不在属性位，在**函数签名的漂移**：

```c
static Size
#if PG_VERSION_NUM >= 180000
pgroonga_estimateparallelscan(Relation indexRelation, int nkeys, int norderbys)
#elif PG_VERSION_NUM >= 170000
pgroonga_estimateparallelscan(int nkeys, int norderbys)
#else
pgroonga_estimateparallelscan(void)
#endif
```

同一个回调，三个版本三种参数列表。`pgroonga_handler` 里赋值那一行 `routine->amestimateparallelscan = pgroonga_estimateparallelscan;` 一个字都不用改，因为函数指针类型由内核头文件里的 typedef 决定，编译期按版本选好——**这也是为什么这类兼容代码只能写成 `#if` 包住函数定义，而不能在赋值处做文章**。

`pgroonga_translatestrategy` 是 pgroonga 唯一一处"新旧算子体系互译"的代码：

```c
	switch (strategy)
	{
	case PGrnLessStrategyNumber:
		return COMPARE_LT;
	...
	default:
		return COMPARE_INVALID;
	}
```

只翻了 1–5 这五个与 btree 对齐的比较算子，`&@`、`&@~`、`<&@*>` 这些 Groonga 特有算子一律返回 `COMPARE_INVALID`。这个取舍是对的：`amtranslate` 的用途是让内核能用统一的比较语义去推理（比如 `a > b AND b > c` 能不能推 `a > c`），而全文检索的"大于"没有这种传递性可言，翻出来反而会误导优化器。

### 第十步：怎么判断"这是我的索引"

链尾还有一个小函数：

```c
bool
PGrnIndexIsPGroonga(Relation index)
{
	if (!index->rd_indam)
		return false;
	return index->rd_indam->aminsert == pgroonga_insert;
}
```

它比较的是**函数指针的地址**，既不是 AM 名字也不是 AM 的 OID。这个写法有两个好处。**第一，零目录访问**：`rd_indam` 已经在 relcache 里，比一次 `pg_am` 查名字快得多，而全仓有 13 处调用它——`pgrn-wal.c` 里 9 处，`pgrn-custom-scan.c`、`pgrn-sequential-search.c`、`pgrn-query-expand.c`、`pgrn-list-broken-indexes.c` 各一处，调用频率不低。**第二，它自动覆盖了 AM 名字被改掉的情况**：如果哪天有人把 `pgroonga` 这个 AM 改名，函数指针不会变，判断依然正确。

代价是它依赖一个隐含不变量：**`pgroonga_insert` 这个函数地址在整个进程里唯一**。如果哪天有人给另一个 AM 也填了 `aminsert = pgroonga_insert`，这个判断就会误判。所以 `pgroonga_insert` 是 `static` 的——它不需要导出，也就不会被别的编译单元误用。

### 第十一步：_PG_init 与 handler 的分工

两个函数都在 `src/pgroonga.c`，但职责完全分开。`_PG_init` 干的是"把 Groonga 这个 C 库拉起来并接进 PostgreSQL 的进程模型"：

```c
	if (!PGrnInitialized)
	{
		PGrnInitialized = true;
		PGrnInitializeVariables();          /* 20 个 pgroonga.* GUC */
		grn_thread_set_get_limit_func(PGrnGetThreadLimit, NULL);
		rc = grn_init();
		grn_set_segv_handler();
		grn_set_abrt_handler();
		if (IsUnderPostmaster) { /* ShmemInitStruct("PGrnProcessSharedData") */ }
		before_shmem_exit(PGrnBeforeShmemExit, 0);
		RegisterResourceReleaseCallback(PGrnReleaseScanOpaques, NULL);
		RegisterResourceReleaseCallback(PGrnReleaseSequentialSearch, NULL);
		rc = grn_ctx_init(ctx, 0);
		...
		PGrnInitializeCustomScan();         /* set_rel_pathlist_hook */
		PGrnEnsureDatabase();
		PGrnInitializeOptions();            /* 18 个 reloption */
		PGrnBaseInitialized = true;
	}
```

`PGrnInitialized` 是"只跑一次"的闸门，`PGrnBaseInitialized` 是"跑成功了吗"的标记——两个布尔量的区别很重要：前者防重入，后者防"初始化到一半失败后又被人当成已初始化"。函数尾部那段就是为后者准备的：

```c
	if (!PGrnBaseInitialized)
		PGrnCheckRC(GRN_UNKNOWN_ERROR,
					"already tried to initialize and failed");
```

`PGrnEnsureDatabase()` 在函数里出现两次（一次在初始化块内、一次在块外），因为它自己带幂等判断：`if (grn_ctx_db(ctx)) return;`。而它内部还有一层守卫 `if (!OidIsValid(MyDatabaseId)) return;`——**因为 `_PG_init` 被调用的时机可能早到 `MyDatabaseId` 还没定**。`pgroonga_build_copy_source_parallel_main` 里那句注释把这件事说得很直白："`MyDatabaseId` isn't initialized yet when `_PG_Init()` is called."——并行建索引的 worker 是 `fork` 出来的新进程，它自己会走一遍库加载，而那时数据库身份还没建立，所以只能先返回，等真正要用时再补。

分工的边界因此很清楚：**`_PG_init` 保证"库在、上下文在、GUC 在、reloption 种类在"；`pgroonga_handler` 保证"内核知道该调哪些函数"**。前者失败是 `GRN_UNKNOWN_ERROR` 级的致命错，后者失败是 `IsA` 校验失败。

### 第十二步：amvalidate 为什么直接返回 true

`pgroonga_validate` 整个函数体就一句 `return true;`。这个回调的用途是让 AM 在 `CREATE OPERATOR CLASS` 之后检查 opclass 的定义是否自洽——比如"算子 6 声明的类型与函数签名对不对得上"。pgroonga 不做这个检查，原因有两层：

**表层原因**：pgroonga 的 opclass 是扩展脚本自己写的，用户几乎不会自己建（31 个 opclass 已经把常用类型全覆盖了）。检查的价值主要给"第三方基于这个 AM 建 opclass"的场景，而这个场景在 pgroonga 上不存在。

**深层原因**：真要检查，得把 49 个策略号各自的左/右类型与对应函数签名逐条核一遍，这张表维护成本极高，而它拦下的问题在 `CREATE INDEX` 或第一次查询时同样会暴露——只是暴露得晚一点、报错难懂一点。**这是一次"少写五百行校验，换取报错位置后移"的取舍**，不是遗漏。真出现了 opclass 定义错乱，`pgroonga_build` 里的 `PGrnGetType` / `PGrnPGTypeToGrnType` 会在建索引阶段报出来。

<figure class="wiki-viz" data-viz="pgroonga-am-dispatch" data-kind="flow-chart" data-title="从 pg_am 目录项到 rd_indam：CREATE INDEX 的四道检查在哪一步读 handler 的属性位"></figure>

## 一次操作里数据怎么变

拿一次完整的新库场景走完：空集群，`CREATE EXTENSION pgroonga;`，然后 `CREATE INDEX ... USING pgroonga (content)`，再执行一次 `WHERE content &@~ '词'`。

| 步 | 谁在动 | 动作 | 关键状态 |
|---|---|---|---|
| 0 | 起点 | 扩展还没装 | `pg_am` 里没有名为 `pgroonga` 的行 |
| 1 | 会话 | `CREATE FUNCTION pgroonga_handler(internal)` | 语言校验器 `dlopen` 动态库，`_PG_init` 首次跑完 |
| 2 | 会话 | `CREATE ACCESS METHOD pgroonga TYPE INDEX HANDLER pgroonga_handler` | `pg_am` 多一行，`amhandler` 指向该函数 OID |
| 3 | 会话 | 31 条 `CREATE OPERATOR CLASS ... USING pgroonga` | 每条都要先过 `maxOpNumber = amstrategies` 的上界检查 |
| 4 | 会话 | `CREATE INDEX ... USING pgroonga` 解析 | `GetIndexAmRoutine(amhandler)` 第一次调 `pgroonga_handler` |
| 5 | handler | `makeNode(IndexAmRoutine)` + 19 条属性赋值 | 一块全零结构体，能力位全部就位 |
| 6 | handler | 22 条接口赋值 | `ambuild` → `pgroonga_build` 等指针填好 |
| 7 | 内核 | `IsA` 校验 + 十一个 `Assert` | 必需回调齐全，routine 合法 |
| 8 | 内核 | `indexcmds.c` 四道门 | `unique` / `INCLUDE` / 多列 / 排除约束逐条放行 |
| 9 | 内核 | `InitIndexAmRoutine` 切到 `rd_indexcxt` | `relation->rd_indam` 指向这块内存 |
| 10 | 内核 | 调 `amoptions` | `pgroonga_options` 把 `WITH (...)` 解析成 `rd_options` |
| 11 | 内核 | 调 `ambuild` | `pgroonga_build` 建 sources 表与词典（`ii_Unique` 在此被拒） |
| 12 | 会话 | `WHERE content &@~ '词'` 规划 | `amcostestimate` 给代价；Groonga 特有算子时填 0 以优选 |
| 13 | 会话 | 执行器开扫 | `ambeginscan` → `malloc` 一块 `PGrnScanOpaqueData` 挂到 `scan->opaque` |
| 14 | 执行器 | 传条件 | `amrescan` → `PGrnScanOpaqueReinit` 清空上一次的 `searched` / `sorted` |
| 15 | 执行器 | 取行 | `amgettuple` 或 `amgetbitmap`（二选一，看代价） |
| 16 | 执行器 | 收尾 | `amendscan` → `PGrnScanOpaqueFin` + `MemoryContextDelete` |
| 17 | 事务结束 | 资源释放回调 | `PGrnReleaseScanOpaques` 兜底清理残留的 opaque |

四点值得留意。**第一，第 4 步和第 12 步不是各调一次 handler**：第 4 步得到的 routine 被缓存在 `rd_indam` 里，第 12 步直接用。这也是为什么 handler 里不能有"每次都要做"的副作用。

**第二，第 8 步和第 11 步是两道独立的唯一索引检查**。第 8 步看 `amcanunique`（值为 `true`，放行），第 11 步看 `ii_Unique`（为真则报错）。**同一个 `CREATE UNIQUE INDEX`，一个检查放过它，另一个检查拒绝它**，这就是第 7 节讲的那处不一致在时间线上的位置。

**第三，第 5 步那块内存的归属由第 9 步决定**。如果 `InitIndexAmRoutine` 没有先切到 `rd_indexcxt`，`makeNode` 会分配在调用者的上下文里（往往是 `PortalContext` 或 `TopMemoryContext`），routine 要么随查询结束被释放而留下悬空 `rd_indam`，要么永久泄漏。**那一行 `MemoryContextSwitchTo` 不是优化，是正确性**。

**第四，第 13 到 16 步之间 `PGrnNScanOpaques` 的计数在变**。`beginscan` 里 `dlist_push_head` 加一，`endscan` 里 `dlist_delete` 减一，`pgroonga_insert` 里有一句 `if (PGrnNScanOpaques == 0) PGrnEnsureLatestDB();`——**用"当前有没有活跃扫描"来决定能不能重置 Groonga 数据库映射**。这个耦合的注释解释了原因：带 `WHERE` 的 `UPDATE` 会同时有扫描和插入，如果插入路径里把数据库 unmap 了，扫描持有的 `grn_obj` 就全成了野指针。

## 关键取舍

### 取舍一：能力位几乎全填 true，而不是按实现能力保守声明

代价是：每一个 `true` 都是一份对用户的承诺，而其中 `amcanunique` 这个承诺并没有兑现——它在 `pgroonga_build` 里被显式拒绝，用户拿到的是一个"建唯一索引失败"的运行时错误，而不是建索引前的清晰提示。

为什么还要这么填：`amcanunique` 只有三个消费点（`CREATE INDEX` 的统一前置检查、`REPLICA IDENTITY` 的门槛、`pg_index_column_has_property` 之类的属性查询），**它不管插入时的重复判断**——那由索引自身的 `indisunique` / `indimmediate` 决定，与 AM 能力位无关。所以填 `true` 换来的不是插入性能，而是**"让唯一索引请求能走到 `pgroonga_build`，由扩展自己用更具体的话拒绝"**。若填 `false`，用户拿到的是内核的通用文案，反而分不清是"这个 AM 压根没打算支持"还是"这次的具体场景不适用"。**用一个能力位的名义声明换来一条更可读的报错，代价是这份拒绝只有一个拦截点，`pgroonga_insert` 里的 `checkUnique` 参数从头到尾没被用过。**

### 取舍二：返回 palloc 出来的结构体，而不是静态结构体

代价是每次 relcache 初始化都要 `palloc0` 一份新的（虽然一个索引在一个后端里通常只初始化一次），并且这块内存必须由 `rd_indexcxt` 托住，handler 里不能假设"这是我的全局单例"。

为什么不用静态结构体：内核注释说得很清楚，早期规定 amhandler 返回 palloc 出来的结构体，后来推荐静态的，但为了兼容老 AM 保留了两条路。静态结构体的好处是零分配、天然单例；坏处是**如果哪天需要按索引变异（比如按 reloption 关掉某个能力位），静态结构体就做不到了**。pgroonga 目前不需要变异，但它选了 palloc 这条路，也就默认接受了"未来可以在 handler 里读 reloption 做分叉"这个自由度。

### 取舍三：用函数指针地址做类型判断，而不是查 pg_am

代价是这份判断依赖"`pgroonga_insert` 地址唯一"这个隐含不变量，而且它判的是"`aminsert` 是不是我"，不是"这个 AM 叫不叫 pgroonga"——两个不同的 AM 只要共享同一个 `aminsert` 就会被混为一谈。

为什么这么选：`PGrnIndexIsPGroonga` 在 WAL、custom scan、顺序检索、query_expand、broken index 列表五条路径里被调了 13 次，每次都要回答"这个 Relation 是不是我的"。查 `pg_am` 要一次 syscache 查找加一次字符串比较，用 `rd_indam->aminsert` 只要一次指针比较且 `rd_indam` 已在 relcache 里。**把一次目录查找换成一次指针比较，在一个高频判据上是很划算的交易**，代价是必须靠 `static` 关键字把这个不变量焊死。

## 边界与常见误解

**误解一：以为 `amcanunique = true` 就能建唯一索引。** 不能。`amcanunique` 只让 `indexcmds.c` 那道统一检查放行，真正的拒绝在 `pgroonga_build` 的 `if (indexInfo->ii_Unique)` 分支，报 `pgroonga: [build] unique index isn't supported`。所以排查"为什么建不了唯一索引"时，看到 `access method "pgroonga" does not support unique indexes` 说明是版本更旧、能力位还是 `false`；看到 `[build] unique index isn't supported` 说明能力位已经是 `true`，拒绝发生在 build 阶段。

**误解二：以为 handler 每次扫描都会被调用。** 不会。返回值被缓存在 `relation->rd_indam` 里，一个索引在一个后端里只在 relcache 初始化时调一次。想让某件事"每次扫描都发生"，必须挂到 `pgroonga_beginscan` / `pgroonga_rescan` 上——`PGrnScanOpaqueReinit` 就是那个"每次重扫都清一遍"的位置，`pgroonga_rescan` 里先 `MemoryContextReset(so->memoryContext)` 再调它。

**误解三：以为 `amvalidate` 会检查 opclass 定义对不对。** 不会，`pgroonga_validate` 直接 `return true`。opclass 里的算子号只需满足"不超过 `amstrategies`"这个上界（超出报 `invalid operator number`），左/右类型与函数签名的匹配**没有任何 AM 侧校验**。写错类型的 opclass 会一路装进目录，直到第一次 `CREATE INDEX` 或第一次查询才炸。

**误解四：以为 `PGRN_N_STRATEGIES` 是策略个数。** 它是**最大策略号**（值为 49，来自 `PGrnSimilarDistanceConditionStrategyV2Number`）。因为 `amsupport` / `amstrategies` 在内核里的用途是"合法编号的上界"，`maxOpNumber = amroutine->amstrategies;` 之后拿每个 `OPERATOR n` 的 n 去比。填"个数"会让最后几个号被判非法——虽然在本例里 49 恰好也是"用到的最大号"，两种理解暂时不冲突，但语义必须按上界记。

**误解五：以为 `pgroonga_handler` 需要 `shared_preload_libraries`。** 不需要。它是普通 SQL 函数，`CREATE EXTENSION` 时由语言校验器按需加载动态库并跑 `_PG_init`，之后每个会话用过 pgroonga 就带着这个库。真正需要预加载的是"要在 postmaster 阶段注册常驻进程"那一类扩展（比如 pg_cron），pgroonga 只需要 WAL 资源管理器在特定场景下介入，走的是另一套机制。

**误解六：以为 `amcaninclude = true` 意味着 `INCLUDE` 列能加速 index-only scan。** 相关性有，但不能直接推。`pgroonga_canreturn` 会逐个属性检查：只要索引里任一属性对应的表列是 nullable，或者该属性是 `jsonb` 类型，或者该列走的是前缀检索索引（`PGrnIsForPrefixSearchIndex`），就直接 `can_return = false`，整个索引失去 index-only scan 资格。逐列检查全过之后还有最后一道：`PGrnIndexStatusGetMaxRecordSize(index) < PGRN_INDEX_ONLY_SCAN_THRESHOLD_SIZE`（即 Groonga 的 `INDEX_SIZE_MASK * 0.9`）——记录太大也放弃。所以 `amcaninclude` 只决定"能不能建带 INCLUDE 的索引"，能不能真的只读索引还要看这份逐列加一条总闸的检查。

**误解七：以为 `_PG_init` 和 `pgroonga_handler` 是同一层的两个入口，随便哪个都能初始化。** 分工是硬的：`_PG_init` 负责 `grn_init`、上下文、GUC、reloption 种类、custom scan hook、资源释放回调；`pgroonga_handler` 只填一张函数指针表，一行 Groonga 调用都没有。反过来也不能把 `_PG_init` 里的事搬到 handler 里——handler 可能在 relcache 初始化时才跑，而 `_PG_init` 必须早于第一次 Groonga 调用，两者时机不同。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/pgroonga.c` | `pgroonga_handler` | 全页主角：`makeNode` + 19 条属性 + 22 条接口赋值 |
| `src/pgroonga.c` | `PGrnIndexIsPGroonga` | 用 `rd_indam->aminsert` 指针比较判断索引归属 |
| `src/pgroonga.c` | `_PG_init` | 两个布尔闸门、Groonga 初始化、reloption 种类注册 |
| `src/pgroonga.c` | `pgroonga_validate` | `amvalidate` 回调恒返回 true，不做 opclass 校验 |
| `src/pgroonga.c` | `PGrnScanOpaqueData` | 一次扫描的全部状态，`dlist_node` 挂进全局链表 |
| `src/pgroonga.h` | `PGRN_N_STRATEGIES` | 策略号上界 = 49，喂给 `amstrategies` |
| `src/pgroonga.h` | `PGrnMatchStrategyNumber` | 号段起点：1–5 对齐 btree，8 是 `%%` |
| `src/pgroonga.h` | `PGrnSimilarDistanceConditionStrategyV2Number` | 号段终点 49，决定 `PGRN_N_STRATEGIES` 的值 |
| `src/pgrn-options.c` | `PGrnInitializeOptions` | `add_reloption_kind` + 18 个 reloption 登记 |
| `src/pgrn-options.c` | `pgroonga_options` | 18 项 `relopt_parse_elt` + `build_reloptions` |
| `src/pgrn-options.c` | `PGrnOptions` | varlena 头部 + 一串 `xxxOffset`，被塞进 `rd_options` |
| `src/pgrn-compatible.h` | `PGRN_SUPPORT_PARALLEL_INDEX_BUILD` | 17 以上才开 `amcanbuildparallel` |
| `src/pgrn-compatible.h` | `PGRN_SUPPORT_AMTRANSLATE_ROUTINE` | 18 以上才开两个 `amtranslate*` 回调 |
| `src/pgrn-check.h` | `PGrnCheckRC` | handler 报错路径：`GRN_FUNCTION_NOT_IMPLEMENTED` → ERROR |
| `src/pgrn-check.h` | `PGrnGrnRCToPGErrorCode` | Groonga 返回码到 SQLSTATE 的映射表 |
| `data/pgroonga.sql` | `pgroonga_handler` | `CREATE FUNCTION ... RETURNS index_am_handler` |
| `data/pgroonga.sql` | `index_am_handler` | 伪类型，保证 handler 返回值不出现在 SQL 层 |

## 参考

- [pgroonga 官方仓库](https://github.com/pgroonga/pgroonga)：本文所有符号的出处，`src/pgroonga.c` 的 `pgroonga_handler` 与 `data/pgroonga.sql` 的注册语句覆盖整条链。
- [PostgreSQL 文档：Index Access Method Interface](https://www.postgresql.org/docs/current/indexam.html)：`IndexAmRoutine` 每个字段的官方语义，以及"必需回调"清单的权威说明。
- [PostgreSQL 文档：CREATE ACCESS METHOD](https://www.postgresql.org/docs/current/sql-createaccessmethod.html)：`amhandler` 的签名要求与"必须是超级用户"的约束。
- [PostgreSQL 文档：Index Access Method Functions](https://www.postgresql.org/docs/current/index-functions.html)：`ambuild`、`aminsert`、`amgettuple` 等回调的精确签名与调用约定。
- [Groonga 官方文档](https://groonga.org/docs/)：`grn_obj`、`grn_table_cursor` 与搜索/排序结果表的语义，解释了 `PGrnScanOpaqueData` 里那些字段为什么是 Groonga 对象。

## 与主核 / AI 的关系

主核目前没有"外部可插拔的索引访问方法"这一层：索引类型是编译期确定的枚举，能力靠 `switch` 分支而不是函数指针表。对照这一页，五条工程启示：

1. **把"能力声明"和"实现"分开，是让扩展点可判定的前提。** `IndexAmRoutine` 的属性段让内核能在建索引阶段就拒掉不支持的能力，而不是等执行到一半崩。任何插件式设计都该有这么一段"纯声明的布尔位"——它让上层可以在不动实现的情况下做前置判定。
2. **零初始化的结构体是一种向后兼容策略。** `makeNode` → `palloc0` 意味着新增字段默认"不支持"，老扩展不用改。给协议加字段时选零值语义，比选"必须显式关闭"的语义对生态友好得多。
3. **能力位撒谎的代价会被推迟，但不会消失。** `amcanunique = true` 换来插入路径的性能，代价是错误从 DDL 阶段推到 build 阶段，报错文案也从"不支持唯一索引"变成 `[build] unique index isn't supported`。声明与实现不一致时，**一定要让两处报错文案都能指向同一个根因**，否则排查会绕远路。
4. **热路径判据优先用指针比较，但必须用 `static` 焊死不变量。** `PGrnIndexIsPGroonga` 用 `aminsert` 地址判断归属，省掉了一次目录查找，前提是那个地址唯一。这类优化的正确性完全依赖"没人把它导出给别人填"，一旦导出就成了隐患。
5. **回调的签名漂移只能靠 `#if` 包住定义处。** `pgroonga_estimateparallelscan` 三个版本三种参数列表，赋值那一行却不动。设计跨版本兼容层时，把 `#if` 集中在"函数定义"而不是"调用点"，是唯一能长期维护的写法。

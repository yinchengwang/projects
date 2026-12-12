---
project: pglogical
feature: topic02
title: 本地节点与三个默认复制集
page_type: feature
schema_version: 2
refs:
  - path: pglogical_functions.c
    symbols: [pglogical_create_node, pglogical_create_replication_set, pglogical_replicate_ddl_command]
  - path: pglogical_repset.h
    symbols: [PGLogicalRepSet, PGLogicalTableRepInfo, DEFAULT_REPSET_NAME, DEFAULT_INSONLY_REPSET_NAME, DDL_SQL_REPSET_NAME]
  - path: pglogical_repset.c
    symbols: [create_replication_set, alter_replication_set, get_replication_sets, get_table_replication_info, get_table_replication_sets]
  - path: pglogical--2.4.8.sql
    symbols: [pglogical.replication_set, pglogical.replication_set_table, pglogical.replicate_ddl_command]
  - path: pglogical_output_plugin.c
    symbols: [pglogical_change_filter]
  - path: pglogical_node.c
    symbols: [create_local_node]
---

# 本地节点与三个默认复制集

## 先讲个场景

你在一个全新的库上敲了第一句配置命令：`SELECT pglogical.create_node('node_a', 'host=10.1.2.3 dbname=app')`。返回一个 OID，看起来风平浪静。然后你顺手查一下目录：

```
SELECT set_name, replicate_insert, replicate_update, replicate_delete, replicate_truncate
FROM pglogical.replication_set;
```

三行。`default` 四个 `t`；`default_insert_only` 是 `t f f t`；`ddl_sql` 是 `t f f f`。

第一次看到这三行的人通常会连着冒出三个疑问。**第一个**：我只建了一个节点，为什么冒出三个复制集？我并没有要求任何一个。**第二个**：`default_insert_only` 名字里只有"只插"，可它的 `replicate_truncate` 明明是 `t`——既然只插，为什么允许清空整表？**第三个**：`ddl_sql` 名字里带 SQL，说明它运的是语句，可它的 `replicate_insert` 也是 `t`，而 `replicate_update`、`replicate_delete` 是 `f`——一条 DDL 语句凭什么算"插入"？

这三个疑问指向同一件事：**这三个集不是三个功能开关，而是三套"怎么把变更塞进复制流"的通道定义**，四个布尔只是这套通道定义被压进目录表之后的形状。`default_insert_only` 放开 truncate，是因为清空整表不需要主键，而它要服务的正是那些没有主键的表；`ddl_sql` 只留 insert，是因为 DDL 文本根本不以行变更的形式出现——它被写进一张叫 `pglogical.queue` 的普通表，然后**作为那条 queue 行的 INSERT 被解码出来**。名字里的 "sql" 指的是载荷是 SQL 文本，不是指复制动作是 SQL。

这一页讲的是这三行从哪来、四个布尔各自管什么、以及为什么它们的取值恰好是现在这样。关于 `local_node` 那张表"一库一行"怎么维持、节点与接口怎么分表建模，前一页已经讲透，这里只在必须提到顺序的地方带一句。

## 一句话职责

`pglogical.create_node` 在同一个事务里先建节点与接口，再**按硬编码的四个布尔连续调用三次 `create_replication_set`**，写入 `default`（四类全放行）、`default_insert_only`（只放行 insert 与 truncate）、`ddl_sql`（只放行 insert），最后才写本地节点那一行——三个默认集是"注册即得"的通道预置，不是按需懒建的。

## 机制是什么

### 它解决什么

三个具体问题，每个都对应一类真实表：

1. **有主键的表要能被完整复制。** 这是 `default` 的全部职责：insert、update、delete、truncate 四个布尔全开。绝大多数业务表放这里。它同时也是"默认"这个名字的由来——SQL 层 `create_replication_set` 的四个参数默认值就是 `true`，所以手工建一个集时什么都不填，得到的就是一个 `default` 的翻版。

2. **没有主键的表也得能复制一部分。** 逻辑复制的 update/delete 必须能唯一定位到某一行，定位靠副本标识索引（通常是主键）。一张没有主键的表放到 `default` 里，只要它进了集，`replication_set_add_table` 当场就会拒绝：

   ```
   table does not have PRIMARY KEY and given replication set is configured to
   replicate UPDATEs and/or DELETEs
   ```

   hint 写着 `Add a PRIMARY KEY to the table`。可是有些表你改不了——日志表、第三方同步进来的宽表、历史遗留的流水表。它们需要的其实只有"新行流过去"，不需要"更新和删除也流过去"。于是 `default_insert_only` 关掉 update 与 delete，把这类表接住。

   注意它**没有**关掉 truncate。这不是疏忽：truncate 是整表操作，不需要定位任何一行，因此不需要主键；而一张只插的表如果在上游被清空了，下游不同步清空就会永久性偏斜。**允许插入的表，就必须允许它被清空**——这两个布尔在这里是同一条语义的两半。

3. **DDL 要有自己的车道。** 行的变更走逻辑解码的元组流，DDL 没有元组。pglogical 的办法是：`pglogical.replicate_ddl_command('ALTER TABLE ...')` 把 SQL 文本**当成一行写进 `pglogical.queue` 表**，同时在本库执行这条 SQL。这一行本身是一次普通的 INSERT，于是它会正常进入逻辑解码流；输出插件在处理到 queue 表时会走一条专门的判定分支。`ddl_sql` 只留 `replicate_insert = true`，正是因为这条车道上唯一会出现的东西就是"往 queue 表插一行"。关掉 update/delete/truncate，等于声明这条车道只承运插入类消息。

### 它不解决什么

四条边界，越早认清越省事：

- **不是权限控制**。关掉某个布尔不会让任何人失去对表的操作权，它只决定"这次变更要不要进复制流"。上游照样可以 `DELETE`，只是下游看不到。
- **不是表级开关**。四个布尔挂在**集**上，而一张表可以同时属于多个集；输出插件是按"订阅的集列表"合并出该表的有效开关的（详见下文 `get_table_replication_info`）。所以你不能在 `default` 里对某一张表单独关掉 delete——要做这件事，是把那张表移出 `default`、改放进 `default_insert_only`。
- **不保证订阅两端一致**。订阅只记集名列表（`sub_replication_sets`），它不会核对上游是否真的有这些名字。名字对不上，要等 walsender 启动、输出插件去查集的时候才报 `replication set ... not found`。
- **不校验"集里能放什么"以外的东西**。`ddl_sql` 这个名字没有任何特殊含义——如果你愿意，可以把一张普通业务表加进 `ddl_sql`，它会因为只放行 insert 而只复制插入。名字是约定，不是机制。

### 上下游是谁

- **上游**：`pglogical.create_node`（唯一的自动创建点）与 `pglogical.create_replication_set`（手工建集）、`alter_replication_set`（改布尔）、`drop_replication_set`（删集，连带删掉集里的表与序列）。
- **下游**：输出插件启动时按 `pglogical.replication_set_names` 启动参数把名字解析成结构体列表，此后每一条变更都要过 `pglogical_change_filter`；`pglogical.pglogical_node_info()` 则把这个节点的全部集名拼成字符串报给上游，供对端排查。
- **邻居**：`replication_set_table`（集与表的成员关系，带列清单与行过滤）、`pglogical.queue`（DDL 与 TRUNCATE 的消息载体）、`pglogical.depend`（成员关系对表与过滤表达式列的依赖登记）。

<figure class="wiki-viz" data-viz="pglogical-repset-matrix" data-kind="matrix-grid" data-title="三个默认集 × 四个 DML 布尔的放行矩阵：哪些格是 t，以及每一格为什么必须这样"></figure>

## 数据结构长什么样

### 目录里就一行，七个字段

`replication_set` 表是这套机制的全部持久状态：

| 列 | 类型 | 约束/默认 | 含义 |
|---|---|---|---|
| `set_id` | `oid` | 主键 | `hash({set_nodeid, hash(set_name)})` |
| `set_nodeid` | `oid` | 非空 | 集归属的节点，不设外键 |
| `set_name` | `name` | 非空 | 集名，最长 63 字节 |
| `replicate_insert` | `boolean` | `DEFAULT true` | 插入是否进流 |
| `replicate_update` | `boolean` | `DEFAULT true` | 更新是否进流 |
| `replicate_delete` | `boolean` | `DEFAULT true` | 删除是否进流 |
| `replicate_truncate` | `boolean` | `DEFAULT true` | 清空是否进流 |
| （表级） | | `UNIQUE (set_nodeid, set_name)` | 同名集只在同一节点内互斥 |

两点值得停下来看。

**第一，`set_nodeid` 没有外键。** 它只是一个裸 `oid`。所以 `pglogical.drop_node` 必须自己去调 `drop_node_replication_sets(node->id)` 把该节点的集全部扫掉——数据库不会替你做级联。少了这一步，库里会留下永远没人引用、也永远不会被清理的孤儿集。

**第二，四个布尔的默认值全是 `true`。** 这看起来是"宽松默认"，实际上是一个陷阱式的默认：任何一次"忘了传参数"的建集，都会得到一个全放行的集。三个默认集里有**两个**恰恰不是全放行，所以它们**不能**靠 SQL 层的默认值生成——必须由 C 代码显式赋值。

### 内存里是二十四个字节，四个布尔只占四字节

`PGLogicalRepSet` 是目录行的镜像：

```c
typedef struct PGLogicalRepSet
{
	Oid			id;
	Oid			nodeid;
	char	   *name;
	bool		replicate_insert;
	bool		replicate_update;
	bool		replicate_delete;
	bool		replicate_truncate;
} PGLogicalRepSet;
```

按 LP64 数一遍：`id` 在 0–3，`nodeid` 在 4–7，`name` 指针需要 8 字节对齐所以 8–15，四个 `bool` 各占 1 字节落在 16–19，尾部补到 24 字节。**四个布尔一共只占 4 个字节**，比一个指针还小。这不是巧合——它们本来就是一个 4 位掩码，只是被拆成四个字段以便逐字段可读、可 `heap_modify_tuple` 逐列更新。

严格说，`PGLogicalRepSet` 里存的不是"这次变更怎么处理"，而是"这个集合允许什么"。真正的判定发生在另一个更小的结构体上：

```c
typedef struct PGLogicalTableRepInfo
{
	Oid				reloid;
	bool			isvalid;
	bool			replicate_insert;
	bool			replicate_update;
	bool			replicate_delete;
	Bitmapset	   *att_list;
	List		   *row_filter;
} PGLogicalTableRepInfo;
```

这里只有**三个** DML 布尔——`truncate` 不在其中。这是一个容易被忽略但非常重要的不对称：**truncate 没有表级开关，只有集级开关**。理由是 truncate 不产生行变更，它根本不经过 `pglogical_change_filter` 那个按 `change->action` 分派的 `switch`；它走的是另一条路（下一节展开）。所以表级信息结构体里根本不需要那个字段。

`att_list` 与 `row_filter` 是另外两个维度（列裁剪、行过滤），它们和四个 DML 布尔是正交的——一篇讲某张表"复制哪些列"，一篇讲"复制哪些动作"。

<figure class="wiki-viz" data-viz="pglogical-repset-merge" data-kind="struct-layout" data-title="集级四个布尔与表级三个布尔的合并：一张表属于两个集时有效开关怎么算"></figure>

### 三个名字是宏，不是目录数据

三个默认集的**名字**在头文件里是宏：

```c
#define DEFAULT_REPSET_NAME "default"
#define DEFAULT_INSONLY_REPSET_NAME "default_insert_only"
#define DDL_SQL_REPSET_NAME "ddl_sql"
```

这三个宏在 C 代码里一共出现六次：三条 `#define` 本身、`pglogical_create_node` 里的三次赋值、以及 `pglogical_replicate_ddl_command` 那个 `PG_NARGS() < 2` 回退分支里的一次。**SQL 层那些 `'{default,default_insert_only,ddl_sql}'` 与 `'{ddl_sql}'` 默认参数是另写的字面量，并不引用这三个宏**——所以改宏不会连带改 SQL 层的函数默认值，两者是两份独立的真相。`pglogical_create_subscriber` 命令行工具里也硬编码着同一个字符串。

**这意味着"默认集"这个概念完全靠代码维持，目录里没有任何标记说"这行是默认集"。** 你可以 `drop_replication_set('default')`，也可以 `alter_replication_set('default', ..., false, ...)` 把它改成只插——数据库不会拦，之后的建节点也不会因为你删了 `default` 而修补什么。名字只是名字。

## 怎么实现的

### 第一步：三段赋值，逐字硬编码

`pglogical_create_node` 在建完接口之后，连着写三段几乎一模一样的赋值：

```c
	repset.id = InvalidOid;
	repset.nodeid = node.id;
	repset.name = DEFAULT_REPSET_NAME;
	repset.replicate_insert = true;
	repset.replicate_update = true;
	repset.replicate_delete = true;
	repset.replicate_truncate = true;
	create_replication_set(&repset);

	repset.id = InvalidOid;
	repset.nodeid = node.id;
	repset.name = DEFAULT_INSONLY_REPSET_NAME;
	repset.replicate_insert = true;
	repset.replicate_update = false;
	repset.replicate_delete = false;
	repset.replicate_truncate = true;
	create_replication_set(&repset);

	repset.id = InvalidOid;
	repset.nodeid = node.id;
	repset.name = DDL_SQL_REPSET_NAME;
	repset.replicate_insert = true;
	repset.replicate_update = false;
	repset.replicate_delete = false;
	repset.replicate_truncate = false;
	create_replication_set(&repset);
```

有一个**必须逐字段重写**的细节：那个 `repset` 是栈上变量，三段之间不清零。第二段把 `replicate_update` 和 `replicate_delete` 设成 `false` 之后，第三段又把它们**再写一遍** `false`——看着冗余，其实是必须的：如果第三段省略这两行，它会继承第二段留下的 `false`（正好对），但 `replicate_truncate` 会继承第二段的 `true`（就错了）。C 里没有"局部重新初始化"，所以唯一安全的写法是每次都把七个字段全写一遍。**这四行不是啰嗦，是把"未初始化继承"这个隐患显式消掉。**

还要注意 `repset.id = InvalidOid` 的三次重复：它让 `create_replication_set` 走"自己算哈希"的分支。如果漏掉这一行，第二次调用会拿着上一次生成的 id 原样使用，于是三个集挤在同一个 `set_id` 上，第二个就直接撞主键了。

### 第二步：create_replication_set 两道守卫，然后一次插行

函数开头是两个检查：

```c
	if (strlen(repset->name) == 0)
		ereport(ERROR, ... "replication set name cannot be empty");

	if (get_replication_set_by_name(repset->nodeid, repset->name, true) != NULL)
		elog(ERROR, "replication set %s already exists", repset->name);
```

第一道挡空名字——`name` 类型本身允许空串，而空串会让 `hash_any(name, strlen(name))` 去哈希一个零长度缓冲区，算出来是一个固定的值。第二道挡重名，`missing_ok = true` 是因为"不存在"才是正常情况。这两道合起来保证：同一个节点下，三行必然是不同的名字、不同的 id。

然后算 id 并写行：

```c
	if (repset->id == InvalidOid)
	{
		uint32	hashinput[2];

		hashinput[0] = repset->nodeid;
		hashinput[1] = DatumGetUInt32(hash_any((const unsigned char *) repset->name,
											   strlen(repset->name)));

		repset->id = DatumGetUInt32(hash_any((const unsigned char *) hashinput,
											 (int) sizeof(hashinput)));
	}
```

`hash({nodeid, hash(name)})` 这个双层哈希和接口 id 的算法**逐字相同**。为什么可以共用一套算法？因为两者的语义都是"(父对象, 名字)这个二元组的确定性投影"。集挂在节点下，接口也挂在节点下，父对象的 id 就是天然的命名空间分隔符。于是 `default` 这个集名在任何库里都算出同一个 `set_name` 哈希，但只有在同一个节点下才会算出同一个 `set_id`——两个库各自的 `default` 集 id 不同，因为它们属于不同的节点。**这恰好是想要的**：集是节点私有的，不该跨库对齐。

写行为 `table_openrv(..., RowExclusiveLock)`、`heap_form_tuple`、`CatalogTupleInsert`、`CommandCounterIncrement`。没有 `pglogical_subscription_changed`。

### 第三步：为什么建集不通知工作进程

对比一下同一批目录写函数：`create_node` 结尾调 `pglogical_subscription_changed(InvalidOid, false)`；`create_replication_set` 结尾**只有** `CommandCounterIncrement()`。

这不是漏了。**新建一个空集不会改变任何正在运行的复制行为**：集里一张表都没有，输出插件按集名解析出来的结构体虽然多了一条，但 `get_table_replication_info` 遍历的是 `replication_set_table` 的成员行，空集贡献零条。既然运行中的 apply worker 与 walsender 手里的东西一个字都不用变，杀进程或叫醒 supervisor 都是纯浪费。

`alter_replication_set` 则是另一种情况——它改的是正在生效的布尔，但它的收尾同样没有 `pglogical_subscription_changed`。为什么？因为**输出的过滤是在 walsender 里逐条判定的**，而 walsender 通过一条更精确的通道拿到更新：`replication_set` 表本身是 `user_catalog_table`，对它的 UPDATE 会作为一次变更出现在逻辑解码流里，输出插件在 `pglogical_change_filter` 里有一个专门分支处理"我正在用的集被改了"：

```c
			if (rs->id == replicated_set->id)
			{
				if (change->action == REORDER_BUFFER_CHANGE_DELETE)
					elog(ERROR, "replication set ... used by this connection was deleted, existing");

				rs->replicate_insert = replicated_set->replicate_insert;
				rs->replicate_update = replicated_set->replicate_update;
				rs->replicate_delete = replicated_set->replicate_delete;
				rs->replicate_truncate = replicated_set->replicate_truncate;

				return false;
			}
```

也就是说，**集的布尔更新是"数据驱动"的，不是"信号驱动"的**：改布尔的 UPDATE 自己就是复制流里的一条消息，walsender 读到它就把内存里的缓存改掉，顺便返回 `false` 表示"这条元组本身不要往下传"。这个设计的美妙之处在于它天然按 LSN 有序——上游在 LSN 100 关掉 delete，下游在 100 之后的 delete 才会被滤掉，100 之前的照常过去，两端对"什么时候开始生效"没有分歧。而 `kill` 进程那套信号机制做不到这种有序性。

删集走的是另一条路：`replication_set` 那行的 DELETE 会让正在用它连接直接 `elog(ERROR)`，让重连逻辑去处理。

### 第四步：alter 之前先问一遍主键

把 `default_insert_only` 里某张无主键表的集改回全放行是常见的手滑。`alter_replication_set` 拦住了它：

```c
	if (repset->replicate_update || repset->replicate_delete)
	{
		...
		while (HeapTupleIsValid(tablestup = systable_getnext(tablesscan)))
		{
			...
			if (targetrel->rd_indexvalid == 0)
				RelationGetIndexList(targetrel);
			if (!OidIsValid(targetrel->rd_replidindex) &&
				(repset->replicate_update || repset->replicate_delete))
				ereport(ERROR, ... "replication set %s cannot be altered to "
						"replicate UPDATEs or DELETEs because it "
						"contains tables without PRIMARY KEY");
		}
	}
```

在**改成允许 update/delete 的那一刻**，把集里所有表扫一遍，任何一张没有副本标识索引的表都会让整条 `alter` 失败。注意 `rd_indexvalid == 0` 时先调 `RelationGetIndexList` 把索引清单填上——`rd_replidindex` 是个缓存字段，不主动填就永远是 0，那道检查会变成恒真。

这条校验与 `replication_set_add_table` 里那道是**同一个判据的两个时间点**：加表时查一次（防止把无主键表放进需要主键的集），改集时查一次（防止把已有无主键表的集改成需要主键）。两道都不可省，因为 `add_table` 之后表可以丢主键、主键也可以后加。

### 第五步：truncate 根本不进 change_filter

这是三个集里最容易被误解的一环。`pglogical_change_filter` 的分派长这样：

```c
	switch (change->action)
	{
		case REORDER_BUFFER_CHANGE_INSERT:
			if (!tblinfo->replicate_insert)
				return false;
			break;
		case REORDER_BUFFER_CHANGE_UPDATE:
			if (!tblinfo->replicate_update)
				return false;
			break;
		case REORDER_BUFFER_CHANGE_DELETE:
			if (!tblinfo->replicate_delete)
				return false;
		default:
			elog(ERROR, "Unhandled reorder buffer change type %d", ...);
	}
```

三个分支，没有 truncate。因为逻辑解码的 reorder buffer 里**没有 `TRUNCATE` 这种变更类型**——PostgreSQL 的 `TRUNCATE` 不产生行级 WAL 记录。

pglogical 的替代方案是一条三步链：加表进集时顺手给表挂一个 `AFTER TRUNCATE` 触发器（`create_truncate_trigger`）；触发器函数把被清空的表 oid 记进一个 `TopTransactionContext` 里的链表（挂在这个上下文是为了让它活过触发器调用本身）；`ProcessUtility` 钩子在 `TruncateStmt` 执行完之后立刻调 `pglogical_finish_truncate`，逐表查出它属于哪些集，然后 `queue_message` 往 `pglogical.queue` 里写一条 `message_type = 'T'` 的消息：

```c
		repsets = get_table_replication_sets(local_node->node->id, reloid);

		if (list_length(repsets))
		{
			...
			queue_message(repset_names, GetUserId(),
						  QUEUE_COMMAND_TYPE_TRUNCATE, json.data);
		}
```

**于是 truncate 最终也是以"queue 表的一行 INSERT"的形式进入复制流的。** 消费侧在 queue 表的特例分支里判：

```c
					if (strcmp(queue_set, rs->name) == 0 &&
						(q->message_type != QUEUE_COMMAND_TYPE_TRUNCATE ||
						 rs->replicate_truncate))
						return true;
```

两个条件：消息上写的集名必须在**本连接订阅的集列表**里（`rs` 是遍历 `data->replication_sets` 得到的），并且如果这条消息是 TRUNCATE，订阅的那个集还得 `replicate_truncate` 为真。这就解释了两件事：为什么 `PGLogicalTableRepInfo` 里没有 truncate 字段（判定发生在集级）、以及为什么 `default_insert_only` 的 `replicate_truncate` 必须是 `t`（否则无主键表被清空的事件会被它自己的集挡掉，而 `default` 又因为表不在里面帮不上忙）。

### 第六步：ddl_sql 的载荷是一次 INSERT

`pglogical.replicate_ddl_command` 的默认集参数是 `'{ddl_sql}'`：

```c
	if (PG_NARGS() < 2)
		replication_sets = list_make1(DDL_SQL_REPSET_NAME);
	else
	{
		ArrayType  *rep_set_names = PG_GETARG_ARRAYTYPE_P(1);
		replication_sets = textarray_to_list(rep_set_names);
	}

	/* Validate replication sets. */
	foreach(lc, replication_sets)
	{
		char   *setname = lfirst(lc);
		(void) get_replication_set_by_name(node->node->id, setname, false);
	}
```

`PG_NARGS() < 2` 是给 1.1 之前版本留的兼容分支——那时函数只有一个参数，等价于"就用 `ddl_sql`"。然后逐个名字在本节点下查一遍，查不到直接报错（`missing_ok = false`）。这一步很重要：它把"集名写错"的失败提前到了调用 `replicate_ddl_command` 的那一刻。

接着把 SQL 文本 JSON 转义、`queue_message` 写一行、然后才在本库执行这条 SQL：

```c
	initStringInfo(&cmd);
	escape_json(&cmd, query);

	queue_message(replication_sets, GetUserId(),
				  QUEUE_COMMAND_TYPE_SQL, cmd.data);
	...
	in_pglogical_replicate_ddl_command = true;
	pglogical_execute_sql_command(query, GetUserNameFromId(GetUserId(), false), false);
	in_pglogical_replicate_ddl_command = false;
```

`in_pglogical_replicate_ddl_command` 这个全局布尔的作用是防止递归：这条 SQL 在本库执行时可能又触发别的 DDL 钩子，钩子看到这个标志就不再排队一次。执行与本库提交在同一个事务里，所以"下游收到 DDL"与"上游 DDL 生效"是原子的。

消费侧仍然是 queue 表特例。那里还有一个更宽的兜底：

```c
			/* No replication set means global message, those are always
			 * replicated, but excluding TRUNCATE. */
			if (q->replication_sets == NULL &&
				q->message_type != QUEUE_COMMAND_TYPE_TRUNCATE)
				return true;
```

`replication_sets` 为 NULL 的消息是"全局消息"，**不检查任何集，无条件放行**（TRUNCATE 除外）。所以哪怕一个订阅一个集都没订，全局消息照样会过来。这是 `ddl_sql` 之外的第二条 DDL 车道，也是一个容易被忘掉的口子。

### 第七步：一张表属于两个集时取并集

订阅可以同时订多个集（默认就订三个），一张表也可以同时在多个集里。有效开关怎么算？`get_table_replication_info` 逐个成员行、逐个订阅集做**逻辑或**：

```c
			if (t->setid == repset->id)
			{
				/* Update the action filter. */
				if (repset->replicate_insert)
					entry->replicate_insert = true;
				if (repset->replicate_update)
					entry->replicate_update = true;
				if (repset->replicate_delete)
					entry->replicate_delete = true;
```

只置真，从不置假。也就是说**并集语义**：表在 `default`（全开）与 `default_insert_only`（只插）里各有一份成员记录时，有效开关是全开——`default` 那一份已经把三个布尔都置真了。所以"把表同时加进两个集"不会产生任何交叉限制，只会产生更宽的放行。

这条语义有个直接推论：**想让一张表少复制，不是"加进一个更严的集"，而是"从宽的集里移出去"。** 把无主键表同时放进 `default` 与 `default_insert_only`，`add_table` 在加进 `default` 那一步就报错了，你根本到不了并集那一步。

## 一次操作里数据怎么变

拿一次从零开始的注册，外加一条 DDL，看目录怎么长出来。假设节点名 `node_a`，`node.id = 0x1a2b3c4d`，接口 `if_id = 0x9f001122`。

| 步 | 动作 | `replication_set` | `replication_set_table` | `pglogical.queue` |
|---|---|---|---|---|
| 0 | 起点：扩展已装，未建节点 | 0 行 | 0 行 | 0 行 |
| 1 | `create_node` 查名、算 id、插行 | 未动 | 未动 | 未动 |
| 2 | `create_node_interface` 插接口行 | 未动 | 未动 | 未动 |
| 3 | 建 `default`：`set_id = hash(0x1a2b3c4d, 'default')` | 1 行，四布尔全 t | 未动 | 未动 |
| 4 | 建 `default_insert_only` | 2 行，t f f t | 未动 | 未动 |
| 5 | 建 `ddl_sql` | 3 行，t f f f | 未动 | 未动 |
| 6 | `create_local_node(node.id, if_id)` | 未动（3 行） | 未动 | 未动 |
| 7 | 提交：`subscriptions_changed` 唤醒 supervisor | 已持久，3 行 | 未动 | 未动 |
| 8 | `replication_set_add_table('default', 'public.orders')` | 未动 | 1 行，`orders` | 未动 |
| 9 | 同一条 SQL 里挂上 `AFTER TRUNCATE` 触发器 | 未动 | 未动 | 未动 |
| 10 | `replicate_ddl_command('ALTER TABLE orders ADD COLUMN note text')` | 未动 | 未动 | 1 行，`message_type = 'Q'`，集名 `{ddl_sql}` |
| 11 | 提交：上游 DDL 已生效，queue 行进入解码流 | 未动 | 未动 | 已持久 |

三点值得留意。

**第一，第 3 到第 5 步之间，`set_nodeid` 三行完全相同。** 三个集全都是这个节点的，没有"全局集"这种东西。`replicate_ddl_command` 里那句 `get_replication_set_by_name(node->node->id, setname, false)` 就是在这个命名空间里查名字——所以一个从未建过节点的库，或者一个只是作为订阅源被登记进来的远端节点（`create_subscription` 走 `create_node` 建的那条记录），都没有这三个集。

**第二，第 7 步的唤醒来自第 1 步，不来自第 3–5 步。** `create_node` 结尾调了 `pglogical_subscription_changed(InvalidOid, false)`，而三次 `create_replication_set` 一次都没调。整串操作只产生一次唤醒，且是在事务提交时。

**第三，第 10 步写进 `queue` 的那种行，在第 11 步之后的解码流里表现为一次 INSERT。** 一个订阅了 `ddl_sql` 的 apply worker 收到的是一条"往 `pglogical.queue` 插入"的变更，然后由自己的 apply 逻辑把 `message` 里那串 SQL 取出来执行。`ddl_sql` 的 `replicate_insert = true` 就服务于这一条路径；它的另外三个布尔全假，是因为这条车道上永远不会出现 UPDATE、DELETE 或 TRUNCATE 类型的 queue 消息。

<figure class="wiki-viz" data-viz="pglogical-repset-create-order" data-kind="step-machine" data-title="pglogical_create_node 的七步写入顺序：三行集夹在接口与本地节点之间"></figure>

<figure class="wiki-viz" data-viz="pglogical-repset-ddl-route" data-kind="trace-path" data-title="一条 replicate_ddl_command 从 SQL 文本到下游 apply 的完整路径"></figure>

### 为什么三个集不能合并成一个带模式的集

设想把三个集压成一个 `default`，再给每张表加一列"允许哪些动作"。看起来更省目录行：一张表一行，四个布尔跟着表走。

代价立刻出现：**订阅是按集名订阅的，不是按表订阅的。** 一个下游只想拿 `ddl_sql`（比如它只关心结构变更，不关心数据），它需要的是一个可以按名字引用的对象。压成一个集之后，"只要 DDL"这件事就没有名字可写了。`sub_replication_sets` 是个 `text[]`，它引用的是名字；名字必须指向一个"一组动作 + 一组表"的组合。

反过来，如果把四个布尔挪到表级完全自由，那么"哪些表允许 update"这件事就没有统一的描述，运维无法回答"我这个下游到底会看到哪些动作"。集是**策略单元**，表是**成员**，两者分开才能让"订同一个策略"成为可能。

### 为什么 truncate 的开关只在集级

如果给表级也加一个 `replicate_truncate`，会发生什么：一张表在 `default` 里允许 truncate、在 `default_insert_only` 里不允许，于是同一次 `TRUNCATE` 要按集分别判断——可 `TRUNCATE` 是**一条语句清空整张表**，它不产生"每行"的粒度，也没有"部分清空"的语义。按集分开判会得到一个荒谬的结果：下游的表被清空了，但某个集的成员关系认为自己没同意这次清空。

所以这里选了更简单的规则：truncate 的放行判断只看"订阅的集里有没有一个允许 truncate 且这张表在里面"。只要有一个允许，清空就流过去。**用"至少一个集同意"换掉"逐集表态"这件无法表达的事。**

### 为什么默认集在 C 里硬编码而不是靠 SQL 默认值

SQL 层 `create_replication_set` 的四个参数默认全是 `true`，所以"什么都不填"得到的是 `default` 的形状。那为什么不直接用 `SELECT create_replication_set('default')` 这类 SQL 语句来建三个集，而要写二十一行 C？

两个原因。**其一，`create_replication_set` 是 C 函数，SQL 层没有"循环建三个集"的能力**——要在 SQL 里做就得写一个 `DO` 块，而 `DO` 块里的每一步都是一个子事务边界之外的东西，失败回滚的粒度会变。**其二，也是更关键的：默认集的四个布尔是扩展的行为契约，不该由 SQL 层的参数默认值决定。** 如果哪天有人把 `create_replication_set` 的参数默认值改成 `false`（比如为了"安全默认"），靠参数默认值生成的 `default` 集就会悄悄变成全关，而 C 里显式赋值的那三个不受影响。**把契约写在调用方，就不会被被调用方的默认值漂移带走。**

## 关键取舍

### 取舍一：三个固定的集，而不是"按需建集"

代价是每个节点无条件多三行目录记录、三个 `set_id` 哈希、以及三次 `CatalogTupleInsert`。哪怕这个库一张表都不复制、只作为纯订阅端存在，这三行照样会写。而且删掉它们不会让功能变好——`create_node` 之后再手工 `drop_replication_set('default')`，下次谁想用 `default` 就得自己重建，且新名字必须避开已占用的哈希空间。

换成"按需懒建"会怎样：`create_replication_set` 在第一次被引用时自动创建。省了三行，但引入一个隐蔽的时序问题——懒建意味着"集的创建时刻"取决于第一次有人引用它，而这个时刻可能是一个 walsender 正在解码的过程中。**用三行固定开销，换掉"策略对象的生命周期取决于引用时机"这件事。**

### 取舍二：订阅只存集名，不存集 id

`sub_replication_sets` 是 `text[]`。代价很直接：改名就等于断链。`alter_replication_set` 不允许改名字（`replaces[Anum_repset_name - 1] = false`，名字列压根不在可改集合里），所以"改集名"只能删了重建——而重建之后所有订阅里那个旧名字都成了悬空引用，要等 walsender 启动才发现。

换成存 `oid[]` 会怎样：改名自动生效，但**跨库引用就崩了**。订阅是记录在订阅端的，而集是记录在发布端的；两端的 `set_id` 是各自按自己的 `nodeid` 算的，本来就不相等。如果订阅端存的是发布端的 oid，那它得先想办法知道那个值（多一次 RPC），而且这个值在发布端重建集之后会失效。**用"名字可能悬空"换掉"跨库 id 必须同步"**，对一个两端目录各自独立的系统，这笔交易是必然的。

### 取舍三：默认集不带任何"不可删"标记

代价是 `default` 可以被删、被改、被加进任意表。删掉之后系统不会自愈，也不会在下次 `create_node` 时补回来（那个库已经有本地节点了，`create_node` 直接报错）。这确实是一个可以造成长期不一致的状态。

换成"默认集受保护"（比如在名字上做特殊判断，或者记一个 `is_builtin` 列）会怎样：多一列、多一条判断、多一个升级时要处理的兼容问题；而收益只是防住一次误操作。源码选择不防——它把三个集当成"注册时预置的一份方便"，不当成"不可变的系统对象"。**用"用户可以把自己搞坏"换掉"系统对象与用户对象的双轨制"。**

### 取舍四：集级布尔用数据流传播，不用信号传播

代价是"改布尔"这件事生效的时刻由 LSN 决定，运维改完之后无法从"命令返回"推断"下游从哪条变更开始按新规则处理"。如果下游落后很多，新旧规则的切换点会离命令执行时刻很远。

换成 `pglogical_subscription_changed` 那套（登记事务回调、提交时 `kill` worker）会怎样：生效立刻、边界清楚。但那套机制对"改一个布尔"是过重的——它会让 apply worker 重启，重连、重新协商槽位、重新算一遍该同步哪些表。**用"生效点由 LSN 隐式确定"换掉"每改一个布尔就重启一次 worker"**，对一个可能被频繁微调的策略对象，这个选择是对的。

## 边界与常见误解

**误解一：以为三个默认集是 `create_node` 建的。** 三个集是 `pglogical.create_node`（SQL 入口）建的，不是 `create_node`（C 函数）建的。`create_subscription` 在登记远端节点时也调 `create_node`，但那条路径上**一个集都不会建**——它只要一条身份记录和一条接口记录。所以订阅端的库里，作为源被登记的那些远端节点下面集数量是零。

**误解二：以为 `default_insert_only` 只复制插入所以也不复制清空。** 恰恰相反，它的 `replicate_truncate` 是 `t`。只插的表在上游被 `TRUNCATE` 之后，下游如果不同步清空就会累积出一堆上游已经不存在的数据，而且是**永久性**的偏斜——没有任何后续变更会来修正它。所以"允许插入"与"允许清空"在这里是绑定的。真正的取舍在别处：`default_insert_only` 关掉的是需要主键的 update 与 delete。

**误解三：以为 `ddl_sql` 的 `replicate_insert = true` 是笔误。** 它是这条通道的全部机制所在。DDL 在本库被 JSON 转义后写成 `pglogical.queue` 的一行，那一行本身就是 INSERT，输出插件靠"关系是 queue 表"这个特例认出它。`ddl_sql` 的另外三个布尔全假，是因为这条车道上不会出现 UPDATE/DELETE/TRUNCATE 类型的消息。

**误解四：以为一个订阅订了 `ddl_sql` 才会收到 DDL。** 不一定。`pglogical.queue` 里 `replication_sets` 为 NULL 的消息是全局消息，判定分支对它是**无条件放行**的（只排除 TRUNCATE 类型）。所以哪怕一个集都没订，全局 DDL 消息照样会到达。反过来，`replicate_ddl_command` 默认写的是 `{ddl_sql}`，那种消息才需要订阅里包含 `ddl_sql` 才过得去。

**误解五：以为关掉 `replicate_delete` 会让 `DELETE` 报错。** 不会。上游的 `DELETE` 照常执行、照常写 WAL、照常被解码，只是在 `pglogical_change_filter` 那一步被返回 `false`，于是不进复制流。下游看不到这次删除，仅此而已。这意味着**上游与下游的数据会出现分歧，而系统不会告诉你**——这是逻辑复制的固有代价，不是 pglogical 的缺陷。

**误解六：以为 `alter_replication_set` 可以改集名。** 不能。`replaces` 数组里 `id`、`name`、`nodeid` 三列都被显式设成 `false`，只有四个布尔列会被写回。所以"改集名"唯一的路是删了重建，而重建会让所有订阅里的旧名字悬空。同理，集的归属节点也不能改。

**误解七：以为集里的表可以随便加。** 加表时有两道限制：`UNLOGGED` 与 `TEMP` 表直接拒绝（`RelationNeedsWAL` 为假）；无主键表加进 `replicate_update` 或 `replicate_delete` 为真的集会拒绝，hint 是 `Add a PRIMARY KEY to the table`。所以 `default` 这个集实际上只接受有副本标识的表——这也是为什么无主键表必须走 `default_insert_only`。

**误解八：以为一张表只能属于一个集。** 可以属于任意多个，`replication_set_table` 的主键是 `(set_id, set_reloid)`，只保证"同一张表在同一集里不重复"。有效开关取**并集**，所以同时加进两个集只会更宽、不会更严。想让一张表少复制，唯一的办法是把它从宽的那个集里移出去。

**误解九：以为 truncate 也会经过 `pglogical_change_filter` 的 `switch`。** 那个 `switch` 只有 insert、update、delete 三个分支，`default` 分支直接 `elog(ERROR, "Unhandled reorder buffer change type")`。truncate 走的是"触发器 → 事务级链表 → `queue_message` 写一条 `T` 类型消息 → queue 表特例分支"这条完全不同的路，判定用的也是集级布尔而不是表级。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `pglogical_functions.c` | `pglogical_create_node` | 一次事务里建节点、接口、三个默认集、本地节点；二十一行逐字段赋值（三段各七行）就在此处 |
| `pglogical_functions.c` | `pglogical_create_replication_set` | 手工建集入口，四个布尔直接取 SQL 参数 |
| `pglogical_functions.c` | `pglogical_replicate_ddl_command` | 校验集名存在于本节点、JSON 转义、写 queue 行、本地执行 |
| `pglogical_functions.c` | `pglogical_queue_truncate` | `AFTER TRUNCATE` 触发器，把被清空的表 oid 记进 `TopTransactionContext` 里的链表 |
| `pglogical_repset.h` | `PGLogicalRepSet` | 集的内存镜像：id、nodeid、name、四个布尔 |
| `pglogical_repset.h` | `PGLogicalTableRepInfo` | 表级有效开关，只有三个布尔加列位图与行过滤 |
| `pglogical_repset.h` | `DEFAULT_REPSET_NAME` | `default` 的宏定义，C 侧唯一的字面量来源 |
| `pglogical_repset.h` | `DEFAULT_INSONLY_REPSET_NAME` | `default_insert_only` 的宏定义 |
| `pglogical_repset.h` | `DDL_SQL_REPSET_NAME` | `ddl_sql` 的宏定义，也是 `replicate_ddl_command` 的默认集 |
| `pglogical_repset.c` | `create_replication_set` | 空名与重名两道守卫、`hash({nodeid, hash(name)})` 算 id、插行 |
| `pglogical_repset.c` | `alter_replication_set` | 改四布尔前扫集内表，无主键则拒绝；名字与归属列不可改 |
| `pglogical_repset.c` | `get_replication_sets` | 按 (nodeid, name) 逐个查，`missing_ok` 决定缺集是否报错 |
| `pglogical_repset.c` | `get_table_replication_info` | 多个集的开关取并集，合并列位图与行过滤 |
| `pglogical_repset.c` | `get_table_replication_sets` | truncate 收尾时反查"这张表属于哪些集" |
| `pglogical--2.4.8.sql` | `pglogical.replication_set` | 七列目录表，四布尔 `DEFAULT true`，`UNIQUE (set_nodeid, set_name)` |
| `pglogical--2.4.8.sql` | `pglogical.replication_set_table` | 成员关系表，主键 `(set_id, set_reloid)`，带列清单与行过滤 |
| `pglogical--2.4.8.sql` | `pglogical.replicate_ddl_command` | 函数声明，默认集参数就是 `'{ddl_sql}'` |
| `pglogical_output_plugin.c` | `pglogical_change_filter` | 按 `change->action` 分派三个 DML 布尔；queue 表特例判集名与 truncate 布尔 |
| `pglogical_node.c` | `create_local_node` | 三行集写完之后才调用的最后一步，把本库绑成"节点 + 接口" |

## 参考

- [pglogical 官方仓库](https://github.com/2ndQuadrant/pglogical)：本文所有符号的出处。三个默认集的硬编码在 `pglogical_functions.c` 的 `pglogical_create_node`，消费侧的开关判定在 `pglogical_output_plugin.c` 的 `pglogical_change_filter`。
- [pglogical 文档：Replication sets 一节](https://github.com/2ndQuadrant/pglogical/blob/REL2_x_STABLE/docs/README.md)：原文写着 "There are three preexisting replication sets named default, default_insert_only and ddl_sql"，并明确 `default_insert_only` "only replicates INSERTs and is meant for tables that don't have primary key"，`ddl_sql` "is defined to replicate schema changes specified by `pglogical.replicate_ddl_command`"。
- [PostgreSQL 文档：Logical Decoding](https://www.postgresql.org/docs/current/logicaldecoding.html)：解释为什么逻辑解码没有 `TRUNCATE` 这种变更类型，从而说明 pglogical 为什么要用触发器加队列表来搬运清空事件。
- [PostgreSQL 文档：CREATE TABLE ... WITH (user_catalog_table)](https://www.postgresql.org/docs/current/sql-createtable.html)：`replication_set` 与 `replication_set_table` 都带这个存储选项，解释了为什么"改一个集布尔"这件事本身也会出现在解码流里，从而成为 walsender 的缓存更新通道。

## 与主核 / AI 的关系

主核的配置系统目前是"一份 JSON 里写全所有开关"，没有"策略单元"这一层。对照这一页，四条工程启示：

1. **策略要能被命名，才能被引用。** `sub_replication_sets` 是 `text[]`，订阅引用的是名字而不是字段值。任何"让下游选择行为"的设计，都必须先给那组行为起一个名字——否则下游只能逐个字段地复制一遍配置，而每次上游调整策略，所有下游都得跟着改。
2. **默认值放在调用方，不放在被调用方。** 三个默认集在 C 里显式赋四个布尔，而不是依赖 `create_replication_set` 的参数默认值。这样即使函数签名改了默认值，扩展的行为契约也不动。配置系统里同理：契约性的默认值应该写在使用它的那处代码里，函数签名的默认值只适合"调用方不在意"的场景。
3. **"合并多个策略"必须定义清楚是并集还是交集。** 这里选了并集（`if (repset->replicate_update) entry->replicate_update = true;`），于是"多加一个集只会更宽"。如果换成交集，同样的多集成员关系会变成互相限制，而那种语义在多下游拓扑里几乎无法推理。选一种、写进文档、别让调用点各自决定。
4. **有些动作没有"行"这个粒度，别硬塞进行级开关。** truncate 被移出表级布尔、改走触发器加消息队列，正是因为"清空整张表"无法表达成"逐行的允许与否"。给 agent 的动作系统设计权限时也会撞上同一件事：批量操作（清空、重建、迁移）没有单条粒度，把它们塞进同一条粒度化开关里，只会得到"部分允许"这种无法执行的结论。

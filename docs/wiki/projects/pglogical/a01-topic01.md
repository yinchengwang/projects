---
project: pglogical
feature: topic01
title: 节点与接口目录的建模
page_type: feature
schema_version: 2
refs:
  - path: pglogical_node.h
    symbols: [PGLogicalNode, PGlogicalInterface, PGLogicalLocalNode, create_node, create_node_interface, create_local_node, get_local_node]
  - path: pglogical_node.c
    symbols: [create_node, create_node_interface, create_local_node, get_local_node, get_node_by_name, drop_node_interfaces]
  - path: pglogical_functions.c
    symbols: [pglogical_create_node, pglogical_create_subscription, pglogical_alter_node_add_interface, pglogical_alter_node_drop_interface, pglogical_alter_subscription_interface]
  - path: pglogical--2.4.8.sql
    symbols: [pglogical.node, pglogical.node_interface, pglogical.local_node, user_catalog_table]
  - path: pglogical_worker.c
    symbols: [pglogical_subscription_changed]
  - path: pglogical_rpc.c
    symbols: [pglogical_remote_node_info]
---

# 节点与接口目录的建模

## 先讲个场景

你在两个机房各放一个 PostgreSQL，用 pglogical 做逻辑复制。第一天很顺：在 A 上 `SELECT pglogical.create_node('node_a', 'host=a dbname=app')`，在 B 上建 `node_b` 指向 A 的 DSN，再 `create_subscription`，数据就流起来了。这套配置会被写进运维脚本、写进 Ansible、写进交接文档，然后一年不动。

然后 A 的机器要迁机房，IP 从 `10.1.2.3` 换成 `10.9.8.7`。运维改了什么？如果按最朴素的想法，应该是"改一下节点记录的连接串"。可 pglogical 里根本没有 `alter_node_dsn()` 这个函数——你能动的只有 `alter_node_add_interface()` 和 `alter_node_drop_interface()`。于是问题来了：**为什么"改一个连接串"要拆成"加一个、切换过去、再删掉旧的"三步？** 直接 `UPDATE pglogical.node SET dsn = ...` 为什么不行？

答案藏在建模方式里。pglogical 把"这是一个谁"和"怎么连上它"拆成了两张表：`pglogical.node` 只存 `node_id` 和 `node_name`，`pglogical.node_interface` 存 `if_id`、`if_name`、`if_nodeid`、`if_dsn`。一个节点可以挂多个接口，一个接口只属于一个节点。订阅不直接记 DSN，它记的是"用哪个接口去连源节点"——`sub_origin_if` 是一个指向 `node_interface(if_id)` 的外键。

拆开之后，"换 DSN"这件事的性质变了。它不是修改一个已有对象的属性，而是**给同一个身份增加一条新的连接方式，然后把引用从旧连接方式挪到新的，最后退役旧的**。节点身份（`node_id`）从头到尾没变，订阅的 `sub_origin`（源节点）也没变，变的只有"走哪条路"这个指针。于是换机房不会让订阅被重建，不会让复制槽重新协商，也不会让两边对"我是谁"的认知出现分歧。

这一页讲的就是这四张表（`node`、`node_interface`、`local_node`、`subscription`）怎么拼出一套节点目录，以及 C 代码那一侧对应的三个结构体：`PGLogicalNode`、`PGlogicalInterface`、`PGLogicalLocalNode`。看完你会明白三件事：为什么节点 id 是名字的哈希而不是自增序列，为什么本地节点只存两个指针却够用，以及为什么删接口之前必须先让订阅松手。

## 一句话职责

`create_node` 把"节点名"哈希成 `Oid` 写进 `pglogical.node`；`create_node_interface` 再拿这个 `node_id` 和接口名算出 `if_id`，连同 DSN 一起写进 `pglogical.node_interface`；`create_local_node` 用一行 `pglogical.local_node` 把本库的身份绑成"一个节点 + 一个接口"的二元组——**节点是身份，接口是连接方式，本地节点是这两者的当前绑定**，三者分开存，改连接方式不动身份。

## 机制是什么

### 它解决什么

三个具体问题，每一个都在运维现场发生过：

1. **同一个远端库会被反复写进配置**。如果订阅表里直接存 DSN，那"三个库都从 A 订阅"就意味着三条一模一样的连接串，换机房要改三处，漏一处就有一条链路连到已经不存在的 IP。抽出 `node_interface` 之后，DSN 只出现一次，订阅记的是接口 id。改一个接口，所有引用它的订阅一起跟上；不想动已有接口，就新加一个再挪过去。

2. **"这是谁"和"怎么连上它"的变化频率差一个数量级**。节点名（`node_a`）基本是终身的，IP 和端口一年可能变几次。把两者放进同一行，就意味着每次网络变更都要动身份那一列，而身份列被四张表当外键引用。拆表之后，身份行是只读的，连接方式行是可增删的——**变化频率不同的字段不该躺在同一行里**，这是这一页最直接的建模结论。

3. **本地身份必须是"一次性声明"的**。`pglogical.local_node` 只存一行，代码靠"进门先查、有就报错"维持这个不变量，写入还额外上 `AccessExclusiveLock` 把判定与插入串行化。它存在的意义是回答"我这个库在拓扑里是谁"，而这个答案一旦确立就不该漂移。没有这张表，`create_subscription` 就无从知道"我这一端该用哪个 DSN 去连自己"（源码里确实要用本地接口的 DSN 反向连一次做校验）。

### 它不解决什么

四条边界，越早认清越省事：

- **不提供改 DSN 的原子接口**。没有 `alter_node_dsn`，`drop_node_interface` 也不允许删掉仍被订阅引用的接口。想换连接串只有一条路：加新接口 → `alter_subscription_interface` 把订阅挪过去 → 删旧接口。这是设计选择，不是功能缺失。
- **不做跨库的唯一性保证**。`node` 表是每库一份的普通表（虽然是 `user_catalog_table`），两个库各自建 `node_a` 不会互相冲突，也不需要冲突——一个库只关心自己拓扑里的那些节点。
- **不校验 DSN 是否可用**。`create_node` 只把字符串写进表，连不连得上要等 `create_subscription`：它真的去连一次（普通连接 + 复制连接 + 本地回连），连不上就报错回滚。所以"建节点成功"不代表"这个 DSN 是对的"。
- **不接管复制槽**。槽名是订阅创建时按 `pgl_<库名哈希>_<节点名哈希>_<订阅名哈希>` 生成的，存进 `subscription.sub_slot_name`。节点目录只提供身份与连接串，槽的生命周期归订阅管。

### 上下游是谁

- **上游**：SQL 层的四个函数。`pglogical.create_node(node_name, dsn)` 包了"建节点 + 建同名接口 + 建三个默认复制集 + 声明本地节点"这一整串；`alter_node_add_interface` 与 `alter_node_drop_interface` 管接口的增删；`alter_subscription_interface` 管订阅指向。
- **下游**：`pglogical_worker.c` 的 `pglogical_subscription_changed`。目录一改，这个函数登记一个事务回调，提交时唤醒 supervisor 与 manager，让工作进程按新目录重新算一遍该起哪些进程。
- **邻居**：`pglogical_repset.c` 的复制集表也用同一套哈希 id 手法（`hash(nodeid, hash(name))`），`pglogical_rpc.c` 的 `pglogical_remote_node_info` 则在建订阅时从远端把 `node_id`/`node_name` 拉回来复用。

<figure class="wiki-viz" data-viz="pglogical-node-owners" data-kind="graph-relate" data-title="节点、接口与本地节点三者的拥有关系：local_node 只持有两个指针"></figure>

## 数据结构长什么样

### 两个内存结构体：16 字节与 32 字节

C 侧的结构体极小，而且刻意和行为对齐——`PGLogicalNode` 只有身份，`PGlogicalInterface` 只有"身份 + 归属 + 连接串"：

```c
typedef struct PGLogicalNode
{
	Oid			id;
	char	   *name;
} PGLogicalNode;

typedef struct PGlogicalInterface
{
	Oid				id;
	const char	   *name;
	Oid				nodeid;
	const char	   *dsn;
} PGlogicalInterface;
```

按 LP64 对齐规则数一遍，第一个结构体是 16 字节：`id` 占 0–3，`name` 是指针需要 8 字节对齐，所以 4–7 是 padding，指针落在 8–15。第二个是 32 字节：`id` 在 0–3，`name` 在 8–15（4–7 是 padding），`nodeid` 在 16–19，`dsn` 需要 8 字节对齐所以 20–23 又是 padding，指针落在 24–31。

两处 padding 一共 8 字节，正好等于说：**`Oid` 是 4 字节而指针是 8 字节，把这个结构体塞进两次 4 字节空洞里**。三个结构体加起来 64 字节，其中 12 字节是对齐空洞（第一个 4 字节、第二个 8 字节、第三个没有）。这不影响正确性，但影响一件事——如果有人想按字节 memcpy 比较两个接口是否相同，`memcpy(&originif, existingif, sizeof(PGlogicalInterface))` 会把 padding 里的垃圾一起复制过去，指针比较只能逐字段做。

`PGLogicalLocalNode` 更极端，只有两个指针：

```c
typedef struct PGLogicalLocalNode
{
	PGLogicalNode	*node;
	PGlogicalInterface *node_if;
} PGLogicalLocalNode;
```

它不存 id、不存名字、不存 DSN，只存两个"已经解析好的指针"。这不是省空间，是**把解析责任收进一个函数**：`get_local_node` 读完 `local_node` 那一行拿到两个 Oid，立刻各查一次 `get_node` 与 `get_node_interface`，把指针填好返回。调用方拿到结构体之后，`local_node->node->id` 和 `local_node->node_if->dsn` 都是现成的，再也不用自己拼 SQL 去 join。

### 目录元组：定长头 + 变长尾巴

磁盘上那张表长这样（来自扩展的安装脚本）：

| 表 | 列 | 类型 | 约束 |
|---|---|---|---|
| `pglogical.node` | `node_id` | `oid` | 主键 |
| | `node_name` | `name` | 唯一 |
| `pglogical.node_interface` | `if_id` | `oid` | 主键 |
| | `if_name` | `name` | 默认与节点同名 |
| | `if_nodeid` | `oid` | 外键指向 `node(node_id)` |
| | `if_dsn` | `text` | |
| | （表级约束） | | `UNIQUE (if_nodeid, if_name)` |
| `pglogical.local_node` | `node_id` | `oid` | 主键 + 外键指向 `node` |
| | `node_local_interface` | `oid` | 外键指向 `node_interface(if_id)` |

注意 `local_node` 的主键是 `node_id`——它保证**同一个节点只能被绑一次**，但并不阻止插入第二行指向另一个节点。真正的"一个库只有一行"是**代码里维持的不变量**，不在数据库约束里：`create_local_node` 进门先查一次 `get_local_node(false, true)`，有就 `elog(ERROR, "current database is already configured as pglogical node")`，而 `get_local_node` 自己也是无键全表扫描、只取第一行。**用一条更早、更可读的错误覆盖一条更晚、更难懂的约束冲突**，这是整套代码里反复出现的风格。

这个设计是有来历的：1.0.0 的安装脚本里确实有一句 `CREATE UNIQUE INDEX local_node_onlyone ON pglogical.local_node ((true))`——用表达式索引把"只能一行"钉死在数据库层。1.2.1 的升级脚本把它 `DROP INDEX` 掉了，此后这条不变量只剩代码一层。所以如果有人手工 `INSERT` 两行，数据库不会拦；`get_local_node` 会安静地返回第一行，而第二行永远读不到。

C 侧对应两个"元组影子结构体"，它们不是用来 palloc 的，而是用来 `GETSTRUCT` 强转的：

```c
typedef struct NodeInterfaceTuple
{
	Oid			if_id;
	NameData	if_name;
	Oid			if_nodeid;
	text		if_dsn;
} NodeInterfaceTuple;
```

`NameData` 是 64 字节定长数组，所以前三个字段加名字一共 4+64+4 = 72 字节，全部定长，`GETSTRUCT` 拿到元组首地址之后逐字段读偏移是对的。真正的机关在最后一个字段：`text` 被**内联声明**成结构体成员，而 `text` 的定义是"4 字节长度头 + 弹性数组"，所以元组里那 4 个字节就是 varlena 的长度头，DSN 的字节紧跟在后面。这就是为什么取值代码写的是 `pstrdup(text_to_cstring(&iftup->if_dsn))`——传进去的是元组内部的地址，不是解引用出来的指针。**如果把 `if_dsn` 换成 `text *`，这个结构体就不能再强转了**，因为那 8 个字节存的会是另一个地址，而元组里根本没有那个地址。

还有一个读代码时容易困惑的细节：`pglogical_node.c` 里写着 `#define Natts_node 4`，可 `node` 表只有两列。栈上那个 `Datum values[Natts_node]` 于是多出两个没人写的槽位。这不会出错——`heap_form_tuple` 是按元组的 `tupDesc->natts`（也就是真实的 2）去读数组前两项的，多出来的槽位从不被触碰。它是**表结构演化后没跟着改的宏**，看到它别以为 `node` 还有两列被漏写了。

<figure class="wiki-viz" data-viz="pglogical-node-structs" data-kind="struct-layout" data-title="PGLogicalNode 与 PGlogicalInterface 的字段排布：8 字节 padding 塞在两次 Oid 之后"></figure>

### 三种 id 都是哈希，不是序列

这是整套目录最反直觉的一点：三张表的主键都不是序列，而是把名字（或名字加父 id）喂给 `hash_any` 算出来的：

| 对象 | id 的算法 | 谁写进去的 |
|---|---|---|
| 节点 | `hash_any(node_name, strlen)` | `create_node`，仅当 `node->id == InvalidOid` |
| 接口 | `hash_any({nodeid, hash_any(if_name)})` | `create_node_interface`，仅当 `id == InvalidOid` |
| 复制集 | `hash_any({nodeid, hash_any(set_name)})` | `create_replication_set`，同样的判空 |

那句"仅当 `id == InvalidOid`"是全部的关键。它让同一个函数有两种行为：`pglogical_create_node` 把 `node.id` 显式置成 `InvalidOid`（栈上那个结构体本身是未初始化的，只填了这两个字段），于是现算哈希；`pglogical_create_subscription` 传进来的是从远端查回来的真实 id，于是原样保留。**同一个 `create_node`，一头是"给我生成一个身份"，另一头是"把这个身份照原样记下来"**，区别只在入参是不是 `InvalidOid`。

这也解释了"订阅两端 `node_id` 相同"这件事：远端 `pglogical_node_info()` 返回它自己的 `node_id`，订阅端把它连同 `node_name` 一起落进本地 `node` 表，没有重新哈希。所以同一条订阅的 `sub_origin` 与源库 `local_node.node_id` 是同一个数字——排查问题时这个等式非常好用，它不成立就说明有人手工改过目录。

代价也很明确：哈希会碰撞。两个不同名字算出同一个 32 位值时，插入会在主键上失败，报的是一条看起来莫名其妙的唯一约束冲突，而不是"名字冲突"。源码只在 `create_node` 里查了名字重复，没有处理 id 碰撞——这条防线留给了数据库。

## 怎么实现的

### 第一步：pglogical_create_node 包住四件事

SQL 层只有一个入口：

```c
	node.id = InvalidOid;
	node.name = node_name;
	create_node(&node);

	nodeif.id = InvalidOid;
	nodeif.name = node.name;
	nodeif.nodeid = node.id;
	nodeif.dsn = node_dsn;
	create_node_interface(&nodeif);
```

三行赋值 + 一次调用之后，`node.id` 已经被 `create_node` **回填**了。这是这一页最需要记住的实现细节：`create_node` 的签名是 `void create_node(PGLogicalNode *node)`，参数不是 `const`，因为它的职责之一就是"分配 id 并写回调用方的结构体"。所以"先建节点再建接口"不是代码风格，而是**数据依赖**——接口行里的 `if_nodeid` 必须是那个已经生成出来的 id，而 id 在 `create_node` 返回之前还不存在。

同一个函数接下来还建三个复制集（`default` 全开、`default_insert_only` 只留 insert 和 truncate、`ddl_sql` 只留 insert），最后 `create_local_node(node.id, nodeif.id)` 把本库绑上去。四件事在同一个事务里，任何一步失败整串回滚——不会留下"节点在、接口没在"的半截状态。

<figure class="wiki-viz" data-viz="pglogical-node-create-flow" data-kind="flow-chart" data-title="create_node 到 create_node_interface 的先后分叉：id 回填是两者的唯一连接点"></figure>

### 第二步：create_node 先查名、再算 id、再插行

函数体前两段都是守卫：

```c
	if (get_node_by_name(node->name, true) != NULL)
		elog(ERROR, "node %s already exists", node->name);

	if (node->id == InvalidOid)
		node->id =
			DatumGetUInt32(hash_any((const unsigned char *) node->name,
									strlen(node->name)));
```

`get_node_by_name(name, true)` 的第二个参数是 `missing_ok`，传 `true` 表示"查不到返回 NULL 而不是报错"——这是全套目录函数统一的约定：**调用方要自己决定缺了算不算错**。这里传 `true`，因为"不存在"是正常情况（要建的就是它）。

然后 `makeRangeVar(EXTENSION_NAME, CATALOG_NODE, -1)` 拼出 `pglogical.node` 这个 RangeVar，`table_openrv` 拿 `RowExclusiveLock`（够用：这是普通的插入/删除，不改变表结构）。接着 `heap_form_tuple` 组元组、`CatalogTupleInsert` 插入、`CommandCounterIncrement` 让同一函数里后续的扫描能看到这一行，最后 `pglogical_subscription_changed(InvalidOid, false)`。

那次调用的两个参数都值得看：`InvalidOid` 表示"没有具体哪条订阅要处理"，`false` 表示"不要杀工作进程，只是通知一声"。它的实际效果是登记一个事务提交回调，提交时把 `PGLogicalCtx->subscriptions_changed` 置真并唤醒 supervisor——**新建一个节点不会立刻影响任何订阅，但 supervisor 需要重新扫一遍目录**，因为它要决定管理器进程该不该起。

### 第三步：create_node_interface 用父 id 再算一次哈希

接口 id 的算法比节点多一层：

```c
		uint32	hashinput[2];

		hashinput[0] = nodeif->nodeid;
		hashinput[1] = DatumGetUInt32(hash_any((const unsigned char *) nodeif->name,
											   strlen(nodeif->name)));

		nodeif->id = DatumGetUInt32(hash_any((const unsigned char *) hashinput,
											 (int) sizeof(hashinput)));
```

把一个 4 字节的 `nodeid` 和一个 4 字节的名字哈希拼成 8 字节数组，再整体哈希一次。这等价于"用 (节点, 接口名) 这个二元组做键"，好处是**接口 id 天然全局稳定**：同一个节点上的同名接口在任何库、任何时间算出来都是同一个值，不需要先查表才知道它该是多少。

注意这里**没有**做名字重复检查。同节点下重名接口会撞 `UNIQUE (if_nodeid, if_name)`，但源码把这件事完全交给约束；而 `alter_node_add_interface` 这层包装函数倒是查了一次（`get_node_interface_by_name` 命中就报"already has interface named"）。所以走 SQL 入口能拿到友好报错，直接调 C 函数则只能看到约束冲突——两层的检查并不重复，也不冗余，是"对外友好、对内省事"的分工。

### 第四步：create_local_node 用排他锁声明身份

`local_node` 那一行数据的写入走的是 `AccessExclusiveLock`，比另外两张表的 `RowExclusiveLock` 重得多：

```c
	rel = table_openrv(rv, AccessExclusiveLock);

	/* TODO: better error message */
	if (get_local_node(false, true))
		elog(ERROR, "current database is already configured as pglogical node");
```

为什么需要排他锁：这是一个"只能写一次"的判定，两个并发事务同时读到"还没有本地节点"，就会双双插入。行级锁挡不住这种情况（还没有行可锁），唯一可靠的办法是对表加排他锁，把"判空 + 插入"这段串行化。源码里那句 `TODO: better error message` 说明作者对报错文案不满意，但对锁的选择是清楚的。

`drop_local_node` 用同一把锁，并且**不加条件**——`systable_beginscan(rel, 0, true, NULL, 0, NULL)` 传 0 个键就是全表扫，取第一行就删，省掉拼键的代码。

### 第五步：get_local_node 在锁与解析之间做选择

同一个读函数被两种调用方式共用，靠 `for_update` 一个参数切换：

```c
	rel = table_openrv_extended(rv, for_update ?
							   ShareUpdateExclusiveLock : RowExclusiveLock,
							   true);
```

`ShareUpdateExclusiveLock` 是"我要拿这个身份去做需要串行化的动作"（比如建订阅）时用的；普通的只读查询用 `RowExclusiveLock`。第三个参数 `true` 是 `missing_ok`，让"这张表还不存在"（扩展刚装、还没建节点）不报错，而是安静返回 NULL——所以 `get_local_node(false, true)` 在没建节点的库上是可以安全调用的。

函数末尾的两行才是它的真正价值：

```c
	res->node = get_node(nodeid);
	res->node_if = get_node_interface(nodeifid);
```

两个 Oid 分别换成两个完整结构体。这两个查询是两次独立的表扫描，**不在一个快照之外做任何额外一致性保证**——它们跑在同一个事务快照里，所以看到的是同一个时间点的目录。这个细节在上层很重要：`create_subscription` 会拿 `localnode->node_if->dsn` 去回连自己，如果两次查询之间目录被改，回连的 DSN 就会指向一个刚刚被删掉的接口。

### 第六步：建订阅时把远端身份原样搬过来

`pglogical_create_subscription` 的头几件事是连接与取身份：

```c
	conn = pglogical_connect(provider_dsn, sub_name, "create");
	pglogical_remote_node_info(conn, &origin.id, &origin.name, NULL, NULL, NULL);
	PQfinish(conn);
```

`pglogical_remote_node_info` 就是 `SELECT node_id, node_name, sysid, dbname, replication_sets FROM pglogical.pglogical_node_info()`，并且顺手做了两条校验：远端一行都没有就报"the remote database is not configured as a pglogical node"，多于一行则报"multiple nodes configured"。**这两条都是防御性检查**，因为 `pglogical_node_info()` 本身只返回一条记录（它内部走 `get_local_node(false, false)`，无键全表扫、只取第一行）；`PQntuples > 1` 这条在当前代码里永远不成立，留着是为了防"以后有人把它改成 SETOF"这类演化。

拿到 `origin.id` 与 `origin.name` 之后，本地目录要么新建、要么复用：

```c
	existing_origin = get_node_by_name(origin.name, true);

	if (!existing_origin)
	{
		create_node(&origin);
		...
		create_node_interface(&originif);
	}
	else
	{
		existingif = get_node_interface_by_name(origin.id, origin.name, false);
		if (strcmp(existingif->dsn, provider_dsn) != 0)
			ereport(ERROR, ...);
		memcpy(&originif, existingif, sizeof(PGlogicalInterface));
	}
```

分支里那句 `strcmp` 是整套建模的守门人：**同一个节点名，不允许出现两个不同的 DSN**。如果运维把 `provider_dsn` 从一个 IP 改成另一个，而本地已经有这个节点的记录，这里直接报错"points to existing node ... with different dsn"。想换连接串，就只能走"加接口再切换"那条路。

### 第七步：加接口与切订阅是两次独立的目录写

`alter_node_add_interface` 很短：查节点（`get_node_by_name(node_name, false)`，找不到直接报错）、查同名接口（有就报错）、然后 `create_node_interface`。它刻意**只加不改**——没有 `UPDATE node_interface SET if_dsn` 这样的路径。

切换订阅指向则由另一个函数完成：

```c
	new_if = get_node_interface_by_name(sub->origin->id, if_name, false);

	if (new_if->id == sub->origin_if->id)
		PG_RETURN_BOOL(false);

	sub->origin_if = new_if;
	alter_subscription(sub);
```

那句"接口 id 相同就返回 false"是有意的：**幂等的切换不该产生一次目录更新**，更不该触发一次工作进程重启。返回 `bool` 的语义因此是"这次调用有没有真的改变什么"，而不是"成功与否"——失败会 `ereport(ERROR)`，根本走不到返回值。

### 第八步：删接口前要求订阅先松手

`alter_node_drop_interface` 里有一段容易被跳过的循环：

```c
	other_subs = get_node_subscriptions(node->id, true);
	foreach (lc, other_subs)
	{
		PGLogicalSubscription  *sub = (PGLogicalSubscription *) lfirst(lc);
		if (oldif->id == sub->origin_if->id)
			ereport(ERROR, ...);
	}
```

`get_node_subscriptions(node->id, true)` 的第二个参数是 `origin`——传 `true` 表示"查这个节点作为源的那些订阅"。于是这段检查只覆盖 `sub_origin_if`，**不覆盖 `sub_target_if`**。这不是漏洞：订阅端的接口不会被别的库引用，而且 `subscription` 表上那两条外键（`sub_origin_if` 与 `sub_target_if` 都 `REFERENCES node_interface(if_id)`）会在提交时把漏网的情况挡住，只是报错从"有订阅在用"变成了一条外键冲突。

三层防线叠在一起：源码给友好提示，约束做最后兜底，而 `drop_node_interfaces(nodeid)` 这个"按节点批量删接口"的版本则连提示都没有——它直接 `while (systable_getnext(scan)) simple_heap_delete(...)`，靠外键在提交时把违规的整串操作打断。

### 第九步：所有目录写的收尾都是同一个信号

回头看这四张表的写函数，收尾几乎逐字相同：`CommandCounterIncrement()`，然后（订阅相关的）`pglogical_subscription_changed(...)`。这个函数本身只有十几行：

```c
	if (!xact_cb_installed)
	{
		RegisterXactCallback(signal_worker_xact_callback, NULL);
		xact_cb_installed = true;
	}
	...
	xacthook_signal_workers = true;
```

`RegisterXactCallback` 只在**第一次**调用时登记，之后靠一个静态布尔量跳过——目录操作很频繁，每次 `RegisterXactCallback` 都会往回调链上挂一个重复项，那是纯浪费。真正的唤醒发生在提交时：`signal_worker_xact_callback` 拿排他锁，按 `signal_workers` 里登记的 `(subid, kill)` 逐条处理——`kill` 为真就 `kill(pid, SIGTERM)` 干掉对应的工作进程，为假就置 `sync_pending` 并 `SetLatch`，最后把 supervisor 也叫一遍。

用事务回调而不是立即唤醒，是为了**让工作进程看不到未提交的目录**。如果插入节点后立刻叫醒 manager，manager 在自己的快照里可能还读不到那一行，于是白跑一趟。

## 一次操作里数据怎么变

拿一次完整的"迁机房"走完：集群里已有 `node_a`（`node_id = 0x1a2b3c4d`，接口 `node_a` 的 `if_id = 0x9f001122`，DSN 指向 `10.1.2.3`），一条订阅 `sub1` 的 `sub_origin_if` 指向 `0x9f001122`。现在执行两步：`alter_node_add_interface('node_a', 'node_a_new', 'host=10.9.8.7 ...')`，再 `alter_subscription_interface('sub1', 'node_a_new')`。

| 步 | 动作 | `node` | `node_interface` | `subscription` |
|---|---|---|---|---|
| 0 | 起点 | 1 行 `0x1a2b3c4d` / `node_a` | 1 行 `0x9f001122` / `10.1.2.3` | 1 行，`sub_origin_if = 0x9f001122` |
| 1 | `alter_node_add_interface` 查节点 | 未动 | 未动 | 未动 |
| 2 | 查同名接口（无冲突） | 未动 | 未动 | 未动 |
| 3 | 算 `if_id = hash(0x1a2b3c4d, 'node_a_new')` | 未动 | 未动 | 未动 |
| 4 | 插接口行 | 未动 | 2 行，新行 `10.9.8.7` | 未动 |
| 5 | 提交：唤醒 supervisor | 未动 | 已持久 | 未动 |
| 6 | `alter_subscription_interface` 取新接口 | 未动 | 未动 | 未动 |
| 7 | `sub->origin_if = new_if` | 未动 | 未动 | 未动（内存里改了） |
| 8 | `alter_subscription` 改元组 | 未动 | 未动 | `sub_origin_if` 改成新接口 id |
| 9 | 提交：`kill = true` | 未动 | 未动 | 已持久，旧 apply worker 被 SIGTERM |
| 10 | 收尾：`alter_node_drop_interface('node_a','node_a')` | 未动 | 回到 1 行 | 未动 |

三点值得留意。

**第一，第 0 步到第 10 步之间，`node` 表一个字节都没变。** 节点身份、节点名、`node_id` 全程不动——这正是"换 DSN 不等于重建节点"的字节级证据。所有变化都发生在"连接方式"和"指向哪个连接方式"这两处。

**第二，第 4 步到第 8 步之间，订阅还指着旧接口。** 这段窗口里 `node_interface` 有两行，两行都合法，订阅仍在用旧的那条。这种"两个接口并存"的中间态是有意允许的——它让切换可以跨事务、可以做回滚：如果第 8 步失败，旧接口还在，订阅原封不动，运维只需要把新加的那行删掉。

**第三，`kill = true` 只对订阅相关的改动生效。** 第 9 步把 apply worker 杀掉，是因为它手里的 DSN 已经过期了；而第 4 步那次接口插入**不会**触发杀进程——`alter_node_add_interface` 根本没调 `pglogical_subscription_changed`。一个新接口在没人引用它之前，对运行中的复制毫无影响，所以连通知都省了。

<figure class="wiki-viz" data-viz="pglogical-node-dsn-diff" data-kind="state-diff" data-title="同节点加新接口再切订阅前后的目录记录：node 行不动，sub_origin_if 换了指向"></figure>

### 为什么 id 是名字的哈希而不是序列

序列有一个致命问题：**它依赖"谁先插入"这个历史事实**。库 A 先建 `node_a` 拿到 id 1，库 B 先建 `node_b` 拿到 id 1，然后两边互相建订阅——同一个 id 1 在两边指向不同节点，`sub_origin` 的语义直接崩掉。

哈希把 id 变成了名字的函数：`node_a` 在任何库、任何时间都算出同一个值。于是"订阅端的 `sub_origin` 与源端的 `local_node.node_id` 相等"成为一个可验证的等式，跨库对齐不需要任何全局分配器。现在回头看第六步那句"`origin.id` 原样保留"，就能明白它为什么重要——如果订阅端重新哈希一次，等式仍然成立（因为哈希是确定的），但一旦远端因为历史原因 id 与名字哈希不一致（比如早期版本手工插入过数据），重新哈希就会把这份历史抹掉，导致两边对不上。**保留远端给的 id，等于保留"源端说了算"这条权威链**。

代价是碰撞。32 位空间里，几百个节点撞上的概率可以忽略，但源码没有对碰撞做任何友好处理——撞了就是主键冲突。这是一个明确的取舍：**用"极小概率的诡异报错"换掉"跨库分配器的复杂度"**。

### 为什么本地节点要存成"两个指针"而不是一个 id

`local_node` 表里当然存的是两个 Oid（`node_id` 与 `node_local_interface`），但 `PGLogicalLocalNode` 结构体存的是两个已经解析好的指针。这个不对称是有意的：

如果结构体只存 id，那么每个用到本地身份的地方都要自己调 `get_node` 和 `get_node_interface`，一共至少五六个调用点（建订阅、删订阅、`pglogical_node_info`、`show_repset_table_info`……）。任何一处忘了查、或者只查了一半，就会拿到一个"节点在但接口为空"的半成品。把解析收进 `get_local_node` 之后，**"本地节点一定带着一个可用接口"变成了类型层面的事实**——拿到了非 NULL 的 `local_node`，就一定拿得到 `local_node->node_if->dsn`。

代价是每次读本地节点都要多两次表扫描。这是刻意的：`pglogical_node.c` 文件头的 `TODO: caching` 说明作者知道这里可以加缓存，但没加。目录读频率远低于复制数据流，两次索引扫描的成本在噪声里。

### 为什么删接口要检查订阅而不是级联删除

设想 `drop_node_interface` 直接级联删掉订阅，会怎样：一条订阅消失了，它对应的复制槽还留在源库上，源库的 WAL 继续被这个槽钉住，几小时后磁盘满。**"删连接方式"和"删复制关系"是两件严重程度完全不同的事**，把它们耦合成一个级联动作，等于让一次误操作产生一个跨机器的、几小时后才发作的故障。

所以这里选了最保守的做法：有订阅在用就报错，并在 hint 里明确写出"change the subscription interface first"。运维必须先显式地把订阅挪走，再删接口——**多一步操作，换掉一次不可见的资源泄漏**。

## 关键取舍

### 取舍一：三张表分存，而不是一张宽表

代价是每次要拿"本地节点 + 它的 DSN"都得两次表扫描，且没有缓存（源码里那句 `TODO: caching` 就是这笔欠账）。跨表 JOIN 也写不出来——目录函数全是 `systable_beginscan` 手工拼键，没有一条 SQL 能一次取全。

换成一张表（`node(node_id, node_name, dsn)`）会怎样：读路径少一次扫描，但"一个节点多个接口"这个能力就没有了，而它恰恰是换 DSN 的全部前提。要支持多接口，就得在单表里放数组或者在订阅里存 DSN——前者让"按接口 id 引用"退化成正则匹配，后者让 DSN 重新变成多副本。**用两次索引扫描换掉"连接方式只能有一份"这个限制**，对一个目标是"跨机房迁移不重建订阅"的扩展，这笔交易是划算的。

### 取舍二：id 用哈希，放弃自增序列

代价是碰撞时只能报主键冲突，错误信息对用户毫无提示价值；而且 id 与"创建顺序"完全脱钩，`ORDER BY node_id` 得不到任何有意义的顺序。

换成序列会怎样：id 可读（1、2、3），但跨库对不齐——同一个名字在两个库拿到不同 id，订阅端的 `sub_origin` 与源端 `local_node` 就不再是同一个数字，`pglogical_node_info()` 拉回来的 id 也没法直接落库。**用一次极小概率的诡异报错，换掉"每个库都要维护一份 id 映射表"的复杂度**。

### 取舍三：不给"改 DSN"提供原子接口

代价是运维要记三步（加接口、切订阅、删旧接口），而且中间必须存在"两个接口并存"的窗口。脚本写错顺序就会卡在 `cannot drop interface ... because subscription ... is using it`。

换成一条 `UPDATE node_interface SET if_dsn = ...` 会怎样：改完立刻生效，但**所有引用这个接口的订阅会在下一次重连时静默换到新地址**。如果新地址是错的，故障出现在几小时后的重连时刻，而不是改配置的那一刻——排查要跨越两个时间点。反过来，"加新接口再切换"这个流程强制运维在切换的瞬间验证新地址可用（切换会杀 worker、触发重连），**故障被提前到操作现场**。这是运维友好性上的选择，不是实现上做不到。

### 取舍四：目录变更靠事务回调通知，而不是立即唤醒

代价是新建节点后 supervisor 要等到事务提交才动作，如果事务很长（比如一个大事务里顺手建了节点），唤醒会被推迟到事务结束。

换成写完就 `SetLatch` 会怎样：被唤醒的 manager 在自己的快照里读不到那行未提交的目录，于是白跑一趟；更糟的是它可能基于旧目录算出一份"该起哪些 worker"的清单，然后在事务提交前就照着执行——**读到了不存在的目录状态**。用 `RegisterXactCallback` 把唤醒钉在提交点，等于让"目录可见"与"目录生效"成为同一时刻。

## 边界与常见误解

**误解一：以为 `create_node` 会校验 DSN。** 不会。它只把字符串写进 `node_interface.if_dsn`，一个字符都不解析。真正的连接校验发生在 `create_subscription`：它连三次（普通连接读远端 node info、复制连接、用本地接口的 DSN 回连自己），任何一次失败整条订阅回滚。所以"建节点成功"只证明字符串存进去了。

**误解二：以为节点 id 是自增的，或者以为可以手工指定。** 不指定时它是名字的 32 位哈希，所以同一个名字在任何库算出来都一样；`node.id != InvalidOid` 时函数原样保留调用方给的值——这正是订阅端复用远端 id 的机制。反过来说，**名字改了 id 不会跟着改**（没有 rename 路径），想让 id 变只能删了重建，而删节点要求先删掉所有相关订阅。

**误解三：以为有 `alter_node_dsn()` 这种函数。** 没有。SQL 层只有 `alter_node_add_interface` 与 `alter_node_drop_interface`。想换连接串：加新接口 → `alter_subscription_interface` 把订阅挪过去 → 删旧接口。直接 `UPDATE pglogical.node_interface SET if_dsn = ...` 在数据库层面确实能执行，但它绕过了订阅切换与 worker 重启，运行中的 apply worker 会继续用旧 DSN，直到下次重启才"突然"换地址。

**误解四：以为删接口会级联删订阅。** 不会，而且是硬拦。`alter_node_drop_interface` 检查该节点作为源的所有订阅，只要有 `sub->origin_if->id` 等于待删接口就报错并 hint "change the subscription interface first"。另外还有一层：`subscription` 表上 `sub_origin_if` 与 `sub_target_if` 都外键指向 `node_interface(if_id)`，走 `drop_node_interfaces(nodeid)` 这条批量路径时靠外键在提交阶段兜底。**源码检查只覆盖源侧，目标侧靠约束**，这是两层防线的分工。

**误解五：以为一个库可以声明多个本地节点。** 实际上代码会拦，但**不是靠数据库约束**。`local_node` 的主键是 `node_id`，它只能保证同一个节点不被绑两次；1.0.0 时代那句 `CREATE UNIQUE INDEX local_node_onlyone ON pglogical.local_node ((true))` 才是"只能一行"的硬保证，而它在 1.2.1 的升级脚本里被 `DROP INDEX` 掉了。此后这条不变量只剩代码一层：`create_local_node` 进门先查 `get_local_node(false, true)`，有就报 "current database is already configured as pglogical node"，并用 `AccessExclusiveLock` 把"判空 + 插入"串行化——否则两个并发事务必然双双读到空表。

**误解六：以为 `pglogical.node_interface` 的每一行都能删。** 不对。删之前得确认两件事：有没有订阅把它当源接口（源码检查），以及有没有订阅把它当目标接口（外键检查）。反过来，**新建接口永远安全**——`alter_node_add_interface` 连 `pglogical_subscription_changed` 都不调，一个没人引用的接口对正在跑的复制完全不产生影响。

**误解七：以为 `Natts_node = 4` 意味着 `node` 表有四列。** 实际安装脚本里只有 `node_id` 和 `node_name` 两列，`Natts_node` 是表结构演化后留下的旧宏。栈上那个 `Datum values[4]` 的后两个槽位从不被写，`heap_form_tuple` 也不会读它们。看到这个数字别去 SQL 脚本里找另外两列——找不到。

**误解八：以为订阅端的 `sub_origin` 是本地重新生成的。** 不是。`pglogical_remote_node_info` 从远端把 `node_id` 拉回来，`create_node` 因为入参不是 `InvalidOid` 而原样保留。所以一条订阅的 `sub_origin` 应该等于源库 `local_node.node_id`——**这个等式可以用来验证目录没被人手工改过**。它不成立，就说明有人的写入路径绕过了 `create_node`。

**误解九：以为 `node_interface.if_name` 可以随便起。** 在 `create_node` 这条路径里它被固定成与节点同名（源码注释写着 "default same as node name"），而 `alter_node_add_interface` 允许另起名字。真正的约束是 `UNIQUE (if_nodeid, if_name)`——同节点下不能重名，跨节点可以。所以"每个节点都有一个与自身同名的默认接口"是一个**约定**，不是数据库保证的不变量：删掉默认接口、只留别的名字，表里完全合法。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `pglogical_node.h` | `PGLogicalNode` | 内存中的节点身份：id 加名字指针，16 字节 |
| `pglogical_node.h` | `PGlogicalInterface` | 内存中的接口：id、名字、归属 nodeid、DSN，32 字节 |
| `pglogical_node.h` | `PGLogicalLocalNode` | 本地身份，只存两个已解析指针 |
| `pglogical_node.c` | `create_node` | 查名、按名字哈希生成 id、插 `node` 行、通知 supervisor |
| `pglogical_node.c` | `create_node_interface` | 用 (nodeid, 名字哈希) 二次哈希生成 if_id，插接口行 |
| `pglogical_node.c` | `create_local_node` | 排他锁下写本地节点绑定，进门先查是否已有 |
| `pglogical_node.c` | `get_local_node` | 两个 Oid 解析成两个完整结构体，按需加 `ShareUpdateExclusiveLock` |
| `pglogical_node.c` | `get_node_by_name` | `missing_ok` 约定的典型形态，全套目录函数共用 |
| `pglogical_node.c` | `drop_node_interfaces` | 按节点批量删接口，无提示，靠外键兜底 |
| `pglogical_functions.c` | `pglogical_create_node` | 一条 SQL 里建节点、接口、三个默认复制集、本地绑定 |
| `pglogical_functions.c` | `pglogical_create_subscription` | 拉远端身份、复用或新建节点、拒绝 DSN 不一致 |
| `pglogical_functions.c` | `pglogical_alter_node_add_interface` | 只加不改，重名即报错 |
| `pglogical_functions.c` | `pglogical_alter_node_drop_interface` | 删前检查该节点作为源的订阅是否还在用 |
| `pglogical_functions.c` | `pglogical_alter_subscription_interface` | 把 `sub_origin_if` 挪到新接口，同 id 返回 false |
| `pglogical--2.4.8.sql` | `pglogical.node` | 两列定长身份表，`node_name` 唯一 |
| `pglogical--2.4.8.sql` | `pglogical.node_interface` | 四列接口表，`UNIQUE (if_nodeid, if_name)` |
| `pglogical--2.4.8.sql` | `pglogical.local_node` | 主键 `node_id`，一库一行的不变量由代码维持 |
| `pglogical--2.4.8.sql` | `user_catalog_table` | 目录表的存储选项，让逻辑解码保留历史版本 |
| `pglogical_worker.c` | `pglogical_subscription_changed` | 登记事务回调，提交时唤醒 supervisor 与 manager |
| `pglogical_rpc.c` | `pglogical_remote_node_info` | 查远端 `pglogical_node_info()`，为空即报"未配置为节点" |

## 参考

- [pglogical 官方仓库](https://github.com/2ndQuadrant/pglogical)：本文所有符号的出处，`pglogical_node.c` 与 `pglogical_functions.c` 覆盖整条目录写入路径。
- [pglogical 文档：Node management 一节](https://github.com/2ndQuadrant/pglogical/blob/REL2_x_STABLE/docs/README.md)：`create_node`、`drop_node`、`alter_node_add_interface`、`alter_node_drop_interface` 四个函数的用户侧语义，其中那句 "This interface allows adding alternative interfaces with different connection strings to an existing node" 就是本文三步换 DSN 流程的官方依据。
- [PostgreSQL 文档：Logical Decoding](https://www.postgresql.org/docs/current/logicaldecoding.html)：`user_catalog_table` 的官方定义与"为什么解码需要保留目录的历史版本"。
- [PostgreSQL 文档：Database Page Layout](https://www.postgresql.org/docs/current/storage-page-layout.html)：元组布局约定，解释了 `NodeInterfaceTuple` 为什么能把内联 `text` 直接强转出来，以及 `GETSTRUCT` 依赖的定长前缀规则。

## 与主核 / AI 的关系

主核的拓扑配置目前是"一份 JSON 里写全所有节点与连接串"，没有身份与连接方式的分层。对照这一页，四条工程启示：

1. **变化频率不同的字段不要躺在同一行里。** 这里的 `node`（终身不变）与 `node_interface`（一年变几次）拆表，换来的是"改连接串不动身份"这条不变量。给 agent 设计配置结构时，先按"多久变一次"分组，再按"谁引用谁"建外键——反过来做，任何高频变更都会变成一次跨表迁移。
2. **id 应该是内容的函数，而不是分配顺序的函数。** 名字哈希让跨库对齐不需要分配器。生成式 agent 写"给对象分配 id"的代码时默认会写自增，而在多副本场景里自增意味着必须有一个权威分配者——如果没有，就必须选一个确定性的算法。
3. **"只加不改"比"原地修改"更容易回滚。** 换 DSN 走的是"加接口 → 切换 → 删旧"，任何一步失败都能停在一致状态。这个模式对所有"改引用的指向"类需求都适用，代价是要容忍一个短暂的"新旧并存"窗口。
4. **通知要钉在提交点。** 目录写完立刻唤醒其他进程，被唤醒者可能在旧快照里读不到新行。`RegisterXactCallback` 用一个回调把"可见"和"生效"对齐，这是任何跨进程配置分发都该照抄的一条。

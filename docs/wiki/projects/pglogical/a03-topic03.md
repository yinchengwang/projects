---
project: pglogical
feature: topic03
title: 订阅创建与复制集重叠检查
page_type: feature
schema_version: 2
refs:
  - path: pglogical_functions.c
    symbols: [pglogical_create_subscription, pglogical_drop_subscription, pglogical_node_info, pglogical_gen_slot_name]
  - path: pglogical_node.h
    symbols: [PGLogicalSubscription]
  - path: pglogical_node.c
    symbols: [create_subscription, get_node_subscriptions, validate_subscription_name]
  - path: pglogical_rpc.c
    symbols: [pglogical_remote_node_info, pglogical_drop_remote_slot]
  - path: pglogical--2.4.8.sql
    symbols: [pglogical.subscription, pglogical.local_sync_status, pglogical.create_subscription]
  - path: pglogical_sync.c
    symbols: [create_local_sync_status]
---

# 订阅创建与复制集重叠检查

## 先讲个场景

你在订阅端敲下这条命令：

```
SELECT pglogical.create_subscription(
    'sub_a', 'host=10.1.2.3 dbname=app', '{default}', false, true);
```

它可能以四种方式结束，而这四种结束方式的**报错时机**很不一样。

第一种：`could not connect to the postgresql server: ...`。一次网络往返就死了，本地目录一个字节都没写。

第二种：`could not connect to the postgresql server in replication mode: ...`。注意多了 `in replication mode` 四个字——普通连接已经通了，说明密码、库名、pg_hba 的 `host` 行都没问题，栽在了另一条路上：上游没允许这个库做逻辑复制（`wal_level` 不是 `logical`，或者 pg_hba 那行只给了 `database` 没给 `replication`）。

第三种：`the remote database is not configured as a pglogical node.`。两条连接都通了，但上游那个库没装扩展、或者装了却没 `create_node`。

第四种最容易被忽略：`existing subscription "sub_a_old" to node "node_a" already subscribes to replication set "default"`。**这不是连接问题，也不是权限问题，而是你自己家里的账没算清**——你在这个库上早就建过一条指向上游 `node_a` 的订阅，它已经订了 `default`，现在你又想订一次。

而假如你把 `10.1.2.3` 换成另一台上游 `10.1.2.4`，同样订 `{default}`，**命令会成功**。两个上游都有叫 `default` 的集，名字一模一样，却互不冲突。

这三个现象指向同一件事：**订阅创建把"能不能连"和"该不该许"分成两段，前一段问网络与上游身份，后一段只在本地的订阅目录里做一次名字比对；而这次比对的作用域是"同一个上游节点"。** 这一页讲的就是这条命令从参数到目录行的完整路径，以及那次比对为什么长成现在这个样子。

前一页讲的是本地节点与三个默认复制集的建模，节点与接口的三张表怎么分工在更前面那页讲过，这里只在必须提到远端节点登记的地方带一句。

## 一句话职责

`pglogical.create_subscription` 依次做四件事：用三种连接把"上游可写、可复制、本地能回连"验通，把上游自报的节点身份在本地登记（或复用已有记录并核对 DSN），在"本库对该上游的全部已有订阅"里查一遍集名重叠，最后一次性写出一条 `pglogical.subscription` 行和一条 `pglogical.local_sync_status` 行。

## 机制是什么

### 它解决什么

三个具体问题。

**第一，它解决"我怎么知道连的是对的那台库"。** 运维手里只有一串 DSN。DSN 能连上，不代表连上的是他以为的那个节点——中间可能有 pgpool、可能有 DNS 指向了另一套环境。pglogical 的做法是**不问 DSN，问上游自己**：连上之后执行 `SELECT node_id, node_name, sysid, dbname, replication_sets FROM pglogical.pglogical_node_info()`，让上游把"我是谁"报回来。本地记的是这个自报身份，而不是 DSN 里的地址。同一条 DSN 明天指向另一个库，本地记录的仍然是原来那个节点名，下次建订阅时 DSN 比对就会报错。

**第二，它解决"建订阅前能不能提前知道会失败"。** 订阅失败最贵的形态是"建成功了，但 apply worker 起不来"。所以这条命令在**写任何目录行之前**把三条连接都试一遍：普通连接（同步 worker 会用它在两端搬数据）、replication 连接（apply worker 会用它开流复制）、本地连接（同步 worker 还要连回本库写数据）。三条都通才继续。失败停在最早一步，不写半条订阅。

**第三，它解决"同一个上游的两个订阅会不会抢同一批变更"。** 这是重叠检查的全部目的。假设上游 `node_a` 有 `default` 与 `default_insert_only` 两个集，你在订阅端建了两条订阅：`sub_1` 订 `{default}`，`sub_2` 也订 `{default}`。两条订阅各自建一个复制槽、各起一个 apply worker，同一张表的同一次 INSERT 会被解码两遍、在本地插入两次——第二遍撞主键。重叠检查在**建第二条订阅的那一刻**就把这条路堵死。

### 它不解决什么

**不校验集名在上游是否存在。** 这条最反直觉：`create_subscription` 从头到尾没有调用 `get_replication_set_by_name`。它只读本地的 `subscription` 表做名字比对，从不去上游查"你真有这个集吗"。所以 `'{typo_set}'` 会建订阅成功，一路到 apply worker 启动、walsender 解析启动参数时才报 `replication set "typo_set" not found`。这是有意的：建订阅时多一次上游查询，就多一个"上游暂时不可达则无法建订阅"的失败面，而这个错误晚一点报并不会更贵。

**不保证本地的订阅记录与上游的集变化同步。** 上游把 `default` 删了、改名了、改成只插了，本地的 `sub_replication_sets` 一个字都不会变。订阅存的是名字，不是契约。

**不做权限校验。** 三次连接用的是 DSN 里的身份，pglogical 不检查这个身份有没有读那些表的权限。权限不够会等到解码或 apply 时才炸。

**不阻止"两条订阅分别订不同集、但两个集里有同一张表"。** 重叠检查比的是**集名**，不是集里的表。表 `orders` 同时在 `default` 与 `analytics` 里，你建两条订阅分别订这两个集，检查会放过——而这确实会造成同一行的双重应用。这是名字级比对换来的代价，后面「关键取舍」里展开。

### 上下游是谁

- **上游**：`pglogical.create_subscription`（唯一的建订阅入口），以及 `alter_subscription_add_replication_set` / `alter_subscription_remove_replication_set`（建完之后改集清单）。前者走完整重叠检查，后者**不检查**——`alter_subscription_add_replication_set` 只在本条订阅的集列表里查重，不跨订阅查。
- **下游**：`pglogical.subscription` 那一行是后续一切的种子。manager 扫到它（`sub_enabled` 为真）就拉起 apply worker；apply worker 用 `sub_slot_name` 去上游开流、用 `sub_replication_sets` 当输出插件的启动参数；同步 worker 用同一个集清单去上游查该搬哪些表。
- **邻居**：`pglogical.node` 与 `pglogical.node_interface`（远端身份登记）、`pglogical.local_sync_status`（同步状态机的起点）、`pglogical.replication_set`（本页只按名字读它，前一页讲它的建模）。

<figure class="wiki-viz" data-viz="pglogical-sub-connect-chain" data-kind="flow-chart" data-title="创建订阅前的三次连接校验：三种失败停在三个不同位置，都发生在写目录之前"></figure>

## 数据结构长什么样

### 目录行：十二列，四个外键，两处可空

`pglogical.subscription` 是这套机制的全部持久状态：

| 列 | 类型 | 约束/默认 | 含义 |
|---|---|---|---|
| `sub_id` | `oid` | 主键 | `hash_any(sub_name)`，只跟名字有关 |
| `sub_name` | `name` | `NOT NULL UNIQUE` | 订阅名，同时是复制连接的 `application_name` 前缀 |
| `sub_origin` | `oid` | `NOT NULL` 外键 → `node` | 上游节点 id |
| `sub_target` | `oid` | `NOT NULL` 外键 → `node` | 本地节点 id |
| `sub_origin_if` | `oid` | `NOT NULL` 外键 → `node_interface` | 上游接口 id |
| `sub_target_if` | `oid` | `NOT NULL` 外键 → `node_interface` | 本地接口 id |
| `sub_enabled` | `boolean` | `NOT NULL DEFAULT true` | manager 是否该拉起 worker |
| `sub_slot_name` | `name` | `NOT NULL` | 上游复制槽名，创建时就算好 |
| `sub_replication_sets` | `text[]` | 可空 | 订哪些集；空数组会被写成 NULL |
| `sub_forward_origins` | `text[]` | 可空 | 转发哪些源；同理 |
| `sub_apply_delay` | `interval` | `NOT NULL DEFAULT '0'` | 延迟回放 |
| `sub_force_text_transfer` | `boolean` | `NOT NULL DEFAULT 'f'` | 强制文本传输 |

三处值得停下来看。

**第一，四个外键全部指向本地已有行。** 这与 `replication_set.set_nodeid` 那个裸 `oid` 形成鲜明对比：集的归属节点是裸 id、没有外键，所以 `drop_node` 必须自己扫集；而订阅的四个 id 都是真外键，删节点时数据库会先拦——`pglogical_drop_node` 里那句"still has subscriptions associated with it"是人写的友好提示，真正兜底的是外键。

**第二，`sub_id` 的哈希输入只有名字。** 节点 id 是 `hash(name)`、接口 id 是 `hash(nodeid, name)`、集 id 是 `hash(nodeid, hash(name))`，都是"父对象 + 名字"的二元投影；唯独订阅 id 是 `hash_any(sub->name, strlen(sub->name))`——**不含任何父对象**。因为订阅表是**每个库一张、名字全库唯一**（`sub_name` 上有 UNIQUE），它的命名空间本来就是整个库，不需要再挂父 id 来分隔。这也意味着同一个订阅名在两个库里算出同一个 `sub_id`——而这没有害处，因为 `sub_id` 从不跨库使用。

**第三，`text[]` 两列可空，而空数组会被写成 NULL。** `create_subscription` 里写的是 `if (list_length(...) > 0) 转数组; else nulls[i] = true;`。这不是省字节，而是**语义区分**：NULL 表示"这个字段没设"，空数组表示"设了但是空的"。消费侧对两者的处理不同——比如 `pglogical.show_subscription_status` 把 NULL 与空数组都显示成空，但输出插件拿启动参数时，NULL 意味着"用默认的三个集"，空数组意味着"一个都不订"。

### 内存里：十一个字段，五个是字符串

`PGLogicalSubscription` 是目录行的镜像，但**字段数与列数不一致**：目录十二列，结构体十一个成员——因为它不存 `sub_id` 之外的两处冗余，而是把四个 `oid` 换成了四个**指针**：

```c
typedef struct PGLogicalSubscription
{
	Oid			id;
	char	   *name;
	PGLogicalNode	   *origin;
   	PGLogicalNode	   *target;
	PGlogicalInterface *origin_if;
	PGlogicalInterface *target_if;
	bool		enabled;
	Interval   *apply_delay;
	char	   *slot_name;
	List	   *replication_sets;
	List	   *forward_origins;
	bool		force_text_transfer;
} PGLogicalSubscription;
```

`origin` 与 `target` 是 `PGLogicalNode *`，各自只带 `id` 与 `name` 两个字段。`origin_if` 与 `target_if` 是 `PGlogicalInterface *`，带 `id`、`name`、`nodeid`、`dsn`。**两个节点指针与两个接口指针是冗余的**：从 `origin_if->nodeid` 能推出 `origin->id`，反过来从 `origin->id` 能扫出它的接口。冗余的代价是 `subscription_fromtuple` 里多四次目录扫描（`get_node` 两次、`get_node_interface` 两次），换来的是调用点不必自己拼。

按 LP64 数一遍：`id` 在 0–3，`name` 指针 8–15，四个指针 16–47，`enabled` 48，补到 56 让 `apply_delay` 对齐，`apply_delay` 56–63，`slot_name` 64–71，两个 `List *` 72–87，`force_text_transfer` 88，尾部补到 96 字节。**十一个字段里有五个是指针**——这个结构体几乎全是"引用"，真正的值只有一个 `oid`、一个 `bool`、一个 `bool`。

`replication_sets` 与 `forward_origins` 是 `List *`，元素是 `char *`。目录里是 `text[]`，进内存后变成 List，靠 `textarray_to_list` 转换：

```c
	deconstruct_array(textarray, TEXTOID, -1, false, 'i',
					  &elems, NULL, &nelems);
	for (i = 0; i < nelems; i++)
		res = lappend(res, TextDatumGetCString(elems[i]));
```

注意 `nelems == 0` 时直接 `return NIL`——空数组与 NULL 在内存里**塌缩成同一个值**（`NIL`）。所以那处 NULL 与空数组的区分只在**写**的时候存在，读出来就分不清了。这是一个真实的单向信息丢失。

### 同步状态：一张表管两级

订阅建成之后紧接着写 `pglogical.local_sync_status`，它用同一张表表达两个层级：

| 列 | 类型 | 约束 | 含义 |
|---|---|---|---|
| `sync_kind` | `"char"` | `CHECK IN ('i','s','d','f')` | 这次同步要做什么 |
| `sync_subid` | `oid` | 外键 → `subscription` | 属于哪条订阅 |
| `sync_nspname` | `name` | 可空 | 表级同步时的 schema；订阅级为 NULL |
| `sync_relname` | `name` | 可空 | 表级同步时的表名；订阅级为 NULL |
| `sync_status` | `"char"` | `NOT NULL` | 状态机的当前状态 |
| `sync_statuslsn` | `pg_lsn` | `NOT NULL` | 这次状态变更对应的上游位点 |
| （表级） | | `UNIQUE (sync_subid, sync_nspname, sync_relname)` | 同一条订阅下同一张表只一行 |

**订阅级与表级共用一张表**，靠 `nspname` / `relname` 是否为 NULL 区分。建订阅时写的那一行两列都是 NULL。

这里有一个容易被当成 bug 的细节：**那道 UNIQUE 约束对订阅级记录是失效的**。SQL 里 NULL 与 NULL 不相等，所以 `(subid, NULL, NULL)` 这样的行在唯一索引看来互不冲突，可以插进任意多行。约束只保证"同一条订阅下同一张表不重复"。订阅级那行的唯一性完全靠代码约定——`create_local_sync_status` 在 `create_subscription` 之后的固定位置调一次。



## 怎么实现的

### 第零步：本地必须先是一个节点，而且这一步顺手上了锁

函数第一句不是连接，是查本地身份：

```c
	/* Check that this is actually a node. */
	localnode = get_local_node(true, false);
```

两个参数分别是 `for_update` 与 `missing_ok`。传 `true, false` 的效果有两层。

**第一层是语义**：本地库没建过节点就直接报 `local pglogical node not found`，连网络的边都还没碰。所以"在订阅端建订阅"这件事的前提是"订阅端自己也是一个 pglogical 节点"这个看起来反直觉但必须成立的事实（同步 worker 要连回本库写数据，apply worker 的起点也要落在一个节点上）。

**第二层是锁**：`get_local_node` 在 `for_update` 为真时用 `table_openrv_extended(rv, ShareUpdateExclusiveLock, true)` 打开 `pglogical.local_node`，关闭时用的锁级别是 `NoLock`——也就是**把锁留到事务结束**。`ShareUpdateExclusiveLock` 在 PostgreSQL 的锁矩阵里与**它自己冲突**：两个并发事务不能同时持有。于是同一个库上两条并发的 `create_subscription` 会在这一句上排队，后面那次重叠检查一定看得见前一次已经提交的订阅行。

这一条不是注释里写明的设计，而是锁级别选择带来的推论，但它恰好补上了后面要讲的"检查与插入之间的空隙"。

### 第一步：普通连接只用来问身份，问完就断

```c
	conn = pglogical_connect(provider_dsn, sub_name, "create");
	pglogical_remote_node_info(conn, &origin.id, &origin.name, NULL, NULL, NULL);
	PQfinish(conn);
```

`pglogical_connect` 是 `pglogical_connect_base(..., replication = false)` 的薄封装。那个 base 函数把所有连接参数写死成一份清单：

```c
	keys[i] = "application_name";
	if (suffix)
		vals[i] = 拼成 "<shorten_hash(appname, NAMEDATALEN - strlen(suffix) - 2)>_<suffix>";
	keys[i] = "connect_timeout";   vals[i] = "30";
	keys[i] = "keepalives";        vals[i] = "1";
	keys[i] = "keepalives_idle";   vals[i] = "20";
	keys[i] = "keepalives_interval"; vals[i] = "20";
	keys[i] = "keepalives_count";  vals[i] = "5";
	keys[i] = "replication";       vals[i] = replication ? "database" : NULL;
```

三个结论。**其一，三次连接共用同一个 `application_name` 前缀**——`sub_name` 被 `shorten_hash` 截到 `NAMEDATALEN - 6` 再拼上 `_create`，所以你在上游的 `pg_stat_activity` 里看到的是 `sub_a_create`。订阅名正是靠这个字段在上游可观测的，`docs` 里说它"can also be used in `synchronous_standby_names`"说的就是这件事。

**其二，连接超时是 30 秒且不可配。** 上游网段不通时，这条命令会卡 30 秒才报错，而不是立刻。建订阅是个交互操作，30 秒是可接受的；但如果你在批量脚本里循环建订阅，一次失联就是 30 秒乘以次数。

**其三，`replication` 参数是三次连接与普通连接的唯一差异。** 非复制模式下这个 key 的 value 是 NULL，`PQconnectdbParams` 会忽略它；复制模式下它是字符串 `"database"`，对应 libpq 的"逻辑复制连接"——只在这个模式下才能发 `CREATE_REPLICATION_SLOT` 与 `START_REPLICATION`。

拿到连接后，`pglogical_remote_node_info` 只发一条查询：

```c
	res = PQexec(conn, "SELECT node_id, node_name, sysid, dbname, replication_sets FROM pglogical.pglogical_node_info()");
	if (PQntuples(res) == 0)
		elog(ERROR, "the remote database is not configured as a pglogical node.\n");
	if (PQntuples(res) > 1)
		elog(ERROR, "the remote database has multiple nodes configured. ...");
```

第二道检查在当前代码里**永远不成立**：`pglogical_node_info()` 内部走 `get_local_node(false, false)`，无键全表扫、只取第一行，所以返回值恒为一行。留着它是防御性的——万一以后有人把它改成 `SETOF`，这里会先炸，而不是让 `PQgetvalue(res, 0, ...)` 拿到不确定的那一行。

顺便注意：这次查询带走了五个字段，但调用点只取了前两个（`&origin.id, &origin.name`），后三个传 NULL。`sysid`、`dbname`、`replication_sets` 在这个函数里都拿得到，却在建订阅这条路径上用不上——它们服务于别的调用点（比如 `pglogical_create_subscriber` 那个命令行工具要核对系统标识符）。

<figure class="wiki-viz" data-viz="pglogical-sub-identity-roundtrip" data-kind="sequence-diagram" data-title="从本地会话到上游取身份再回本地落库：一次建订阅只有一次真正问上游的查询"></figure>

### 第二步：replication 模式单独再试一遍

```c
	conn = pglogical_connect_replica(provider_dsn, sub_name, "create");
	PQfinish(conn);
```

这条连接**什么都不做**，连上就断。它的唯一作用是验证"上游允许这个库以逻辑复制身份接入"。

为什么必须单独试？因为 PostgreSQL 的 pg_hba 里 `database` 与 `replication` 是两种不同的连接类型。一个只写了 `host all all ... md5` 的配置，普通连接通、复制连接被拒。而复制连接的失败**不会**在普通连接上暴露出来。等到 apply worker 启动时才发现，就是"订阅建成功了但从来不工作"——那是最难排查的形态，因为目录里一切正常。

还要注意 `replication=database` 这个取值的含义：它让这条连接在 walsender 里运行，同时**可以访问数据库**（而不只是集群级）。pglogical 需要前者（要发 `START_REPLICATION`）也需要后者（要查 `pglogical.replication_set` 之类目录决定发什么）。

### 第三步：本地连接也要试，而且用的是本节点的 DSN

```c
	conn = pglogical_connect(localnode->node_if->dsn, sub_name, "create");
	PQfinish(conn);
```

第三条连接连的是**自己**，用的 DSN 是 `localnode->node_if->dsn`——就是建本地节点时写进 `node_interface` 的那一串，不是当前会话的连接串。

为什么自己连自己也要验？因为初始同步阶段的同步 worker 是**独立进程**，它要同时连上游（搬数据出来）和本地（写数据进去），两条都是 libpq 连接。如果本地节点的 DSN 写成了一个连不上的地址（比如 `localhost` 在容器里解析不到、或者端口写错），建订阅时不会有任何感觉，直到同步 worker 起来才发现连不回自己。

注意这三次连接的顺序不是随意的：**先远端普通、再远端复制、最后本地**。前两条都指向上游，失败信息里能明确说是"哪个上游的哪种模式"；第三条指向本地，失败信息里只有 DSN——所以放在最后，前面两条通过之后再看它，排查时能立刻区分"上游问题"与"我自己的 DSN 问题"。

### 第四步：远端节点记录用远端自己的 oid，不用本地哈希

三次连接验完，才开始碰目录。第一件事是查远端节点是否已经登记过：

```c
	existing_origin = get_node_by_name(origin.name, true);

	if (!existing_origin)
	{
		create_node(&origin);

		originif.id = InvalidOid;
		originif.name = origin.name;
		originif.nodeid = origin.id;
		originif.dsn = provider_dsn;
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

两处细节值得逐字看。

**其一，`create_node(&origin)` 里的 `origin.id` 已经被 `pglogical_remote_node_info` 填好了**——它来自上游的 `node_id` 列。而 `create_node` 内部的逻辑是 `if (node->id == InvalidOid) node->id = hash_any(name)`；这里 `id` 不是 `InvalidOid`，所以哈希分支根本不会走。**本地记的远端节点 id 就是远端自己的 id**，不是本地按名字算出来的。

这个选择有实际后果：上游的 `node_id` 本身也是 `hash_any(node_name)`（它自己 `create_node` 时算的），所以两端的值本来就相同——但那是**巧合**，不是保证。如果上游是用 `pglogical_create_subscriber` 之类的工具建的、或者手工往 `pglogical.node` 里插过行，那个 id 可以是任意值。这种情况下本地照样照抄，于是同一个节点名在两端的 `node_id` 一致、而"本地的 `hash(name)`"与它不一致。**先取远端值、缺失才本地算**，这个优先级让 id 在两端的对应关系尽量保持。

**其二，DSN 比对是这段代码里唯一一处硬拦截。** 同一个节点名不允许挂两个不同 DSN。想换连接串，唯一的路是 `alter_node_add_interface`（新加一个接口）再 `alter_subscription_interface`（把订阅切过去）——a01 讲过这两步为什么必须是两次独立的目录写。这里的 `strcmp` 是那条规则在"建订阅"入口上的体现。

### 第五步：重叠检查是一个三重循环，作用域是"同一上游"

现在可以看这一页的主角了：

```c
	replication_sets = textarray_to_list(rep_set_names);
	other_subs = get_node_subscriptions(originif.nodeid, true);
	foreach (lc, other_subs)
	{
		PGLogicalSubscription  *esub = (PGLogicalSubscription *) lfirst(lc);
		foreach (esetcell, esub->replication_sets)
		{
			char	   *existingset = lfirst(esetcell);
			foreach (nsetcell, replication_sets)
			{
				char	   *newset = lfirst(nsetcell);
				if (strcmp(newset, existingset) == 0)
					ereport(ERROR, ...);
			}
		}
	}
```

四件事必须看清。

**第一，扫描键是 `sub_origin`，不是 `sub_target`。** `get_node_subscriptions(nodeid, origin)` 在 `origin` 为真时用 `Anum_sub_origin` 做 `ScanKeyInit`，也就是"找出本库里所有上游为该节点的订阅"。传进去的是 `originif.nodeid`——注意在"复用"分支里 `originif` 是 `memcpy` 自 `existingif` 的，而 `existingif` 的 `nodeid` 是 `origin.id`；在"新建"分支里也是 `origin.id`。两条路殊途同归：**都用远端的节点 id 做扫描键**。

**第二，`other_subs` 里包含"和这次要建的一模一样的那条"吗？** 不包含——同名的订阅还没建出来。但它的兄弟会在：如果你已经有一条 `sub_1` 指向上游 `node_a` 且订了 `default`，那么再建 `sub_2` 也订 `default`，就会命中。

**第三，比较是纯字符串比较，没有大小写折叠、没有长度校验。** 集的 `set_name` 是 `name` 类型，写入时已经按 `name` 的规则截断到 63 字节；`sub_replication_sets` 是 `text[]`，元素是 `text`，可以比 63 字节长。所以理论上你可以订一个 100 字节的集名——它永远匹配不上任何真实集，重叠检查也永远放行。这是"不校验上游存在性"的另一面。

**第四，报错信息里的细节**：`errmsg("existing subscription \"%s\" to node \"%s\" already subscribes to replication set \"%s\"", esub->name, origin.name, newset)`。三个占位分别是**已有订阅名**、**远端节点名**、**冲突的集名**。这是运维最需要的一组信息：它直接告诉你"去把哪条订阅处理掉"。

<figure class="wiki-viz" data-viz="pglogical-sub-overlap-matrix" data-kind="matrix-grid" data-title="已有订阅 × 新订阅的集名冲突格：只有同一上游节点才可能冲突"></figure>

### 第六步：为什么不能靠数据库约束来兜这件事

源码里那段注释写得比大多数设计文档都清楚：

```
	 * Note that we can't use exclusion constraints as we use the
	 * subscriptions table in same manner as system catalog.
```

展开一下：要表达"同一 origin 下集名不得重复"，最自然的写法是给 `(sub_origin, repset_name)` 建唯一索引，但 `sub_replication_sets` 是**数组列**，一条订阅行里有多个集名。要在数据库层面表达，需要把数组拆成行——也就是把订阅的集清单拆成一张独立的 `subscription_replication_set` 子表，再在 `(sub_id, set_name)` 上加唯一约束、在 `(sub_origin, set_name)` 上加唯一索引。

而这会撞上另一个约束：**`pglogical.subscription` 被当系统目录用**。它是 `user_catalog_table` 吗？不是——带 `user_catalog_table=true` 的是 `pglogical.node`、`replication_set`、`replication_set_table` 那几张，订阅表不在其中。注释里的 "same manner as system catalog" 说的是使用方式而不是存储选项：`create_subscription` / `alter_subscription` / `drop_subscription` 都是直接 `table_openrv` + `CatalogTupleInsert` / `CatalogTupleUpdate` / `simple_heap_delete`，绕过 executor、绕过后继触发器。在这种写法下，任何额外约束都得由调用方提前保证；而如果把集清单拆成子表，每次改集都要多一次目录写、多一个需要维护的原子性边界。

于是选了最笨的路：**一次三重循环，在应用层比完再插。** 代价写在代码形状里——`O(已有订阅数 × 每条集数 × 新集数)`，且没有索引可用（`get_node_subscriptions` 的 `systable_beginscan` 传的索引 oid 是 0，走顺序扫）。收益是集清单保持为一行数组，改集只需一次 `heap_modify_tuple`。

### 第七步：把十一个字段一次性填满，槽名当场算

过了重叠检查，才轮到构造结构体：

```c
	targetif.id = localnode->node_if->id;
	targetif.nodeid = localnode->node->id;
	sub.id = InvalidOid;
	sub.name = sub_name;
	sub.origin_if = &originif;
	sub.target_if = &targetif;
	sub.replication_sets = replication_sets;
	sub.forward_origins = textarray_to_list(forward_origin_names);
	sub.enabled = true;
	gen_slot_name(&slot_name, get_database_name(MyDatabaseId), origin.name, sub_name);
	sub.slot_name = pstrdup(NameStr(slot_name));
	sub.apply_delay = apply_delay;
	sub.force_text_transfer = force_text_transfer;
```

三个观察。

**第一，`targetif` 是栈上临时拼出来的**，只填了两个字段（`id` 与 `nodeid`）。注释也承认："Note for now we don't care much about the target interface so we fake it here to be invalid."——它之所以不需要 `name` 与 `dsn`，是因为 `create_subscription` 落库时只读 `target_if->nodeid` 与 `target_if->id` 两个字段。填一半的结构体在这个调用路径上是够的，但它不是"一个完整的接口"，任何后续拿它去读 `dsn` 的代码都会读到栈垃圾。

**第二，`sub.enabled = true` 是硬编码的。** 建订阅不给你"建好但先别启"的选项；要那个效果只能建完之后 `alter_subscription_disable`。

**第三，`gen_slot_name` 在这里被调用，三段各自 `shorten_hash(..., 16)`：**

```c
	snprintf(NameStr(*slot_name), NAMEDATALEN, "pgl_%s_%s_%s",
			 shorten_hash(dbname, 16),
			 shorten_hash(provider_node, 16),
			 shorten_hash(subscription_name, 16));
	for (cp = NameStr(*slot_name); *cp; cp++)
		if (不是小写字母/数字/下划线) *cp = '_';
```

槽名是 `pgl_<本地库名>_<上游节点名>_<订阅名>`，三段各截到 16 字节（`shorten_hash` 在超长时保留前 8 字节 + 8 位十六进制哈希）。最后那个循环把非法字符全替换成下划线——因为 PostgreSQL 的复制槽名只接受 `[a-z0-9_]`，而库名与节点名可以是任意标识符。**这个替换是单向的**：两个不同的订阅名如果只在被替换的字符上不同，会生成同一个槽名，然后第二个订阅会在 `CREATE_REPLICATION_SLOT` 时撞上"槽已存在"。

### 第八步：create_subscription 的三道守卫与一次插行

`sub` 填好之后交给目录层：

```c
void
create_subscription(PGLogicalSubscription *sub)
{
	validate_subscription_name(sub->name);

	if (get_subscription_by_name(sub->name, true) != NULL)
		elog(ERROR, "subscription %s already exists", sub->name);

	if (sub->id == InvalidOid)
		sub->id = DatumGetObjectId(hash_any((const unsigned char *) sub->name, strlen(sub->name)));
```

第一道 `validate_subscription_name` 检查三件事：非空、长度小于 `NAMEDATALEN`、**只允许小写字母、数字与下划线**。hint 写得很明确："Subscription names may only contain lower case letters, numbers, and the underscore character."

**这道检查的位置值得注意：它在三次网络往返之后。** 也就是说 `create_subscription('Sub-A', ...)` 这个名字非法的调用，会先花三次连接把上游问一遍、可能还会把远端节点登记进本地目录，最后才在写订阅行时报"contains invalid character"。前面那些步骤都在同一个事务里，失败会一起回滚——但**网络往返的时间已经花掉了**。这是"校验放在真正需要它的地方"的代价：名字只有在要落库时才需要合法，所以校验就放在了落库函数里，而不是 SQL 入口。

第二道查重名走 `sub_name` 上的 UNIQUE 索引（`Anum_sub_name` + `F_NAMEEQ`），`missing_ok = true` 因为"不存在"才是正常情况。第三道算 id——只有 `InvalidOid` 才算，所以这里和 `create_node` 是同一套模式。

然后是一次 `heap_form_tuple` + `CatalogTupleInsert`，十二列逐个填。两个 `text[]` 列按前面说的"非空才转、空则 NULL"处理。收尾：

```c
	CommandCounterIncrement();
	pglogical_subscription_changed(sub->id, true);
```

**注意第二个参数是 `true`。** 对比 `create_node` 收尾时的 `pglogical_subscription_changed(InvalidOid, false)`：节点创建传的是"无效 subid + 不 kill"，订阅创建传的是"有效 subid + kill"。

但这里有个容易误读的地方：**新建订阅时那个 `kill` 其实是空转的。** 事务回调 `signal_worker_xact_callback` 里的逻辑是 `w = pglogical_apply_find(MyDatabaseId, item->subid); if (item->kill) pglogical_worker_kill(w);`——而 `pglogical_worker_kill` 第一句是 `if (pglogical_worker_running(worker))`，`worker` 为 NULL 时直接返回。刚刚建出来的订阅还没有 apply worker，`pglogical_apply_find` 找不到槽位，于是这个 `kill` 什么也不做。

真正让新订阅被拉起来的是同一段回调里的另外两行：

```c
		PGLogicalCtx->subscriptions_changed = true;
		w = pglogical_manager_find(MyDatabaseId);
		if (pglogical_worker_running(w))
			SetLatch(&w->proc->procLatch);
```

`subscriptions_changed` 这个标志让 manager 下一轮重新扫订阅目录，`SetLatch` 把它从等待里叫醒。**所以"kill=true"在建订阅这条路径上是个不生效的参数，真正起作用的是 refresh 通道。** 这个参数在 `alter_subscription`（同样传 `true`）那里才有意义——那条路径上 apply worker 通常正在跑，需要被踢掉重来。

### 第九步：同一事务里写下同步状态

`create_subscription` 返回之后立刻写状态行：

```c
	memset(&sync, 0, sizeof(PGLogicalSyncStatus));
	if (sync_structure && sync_data)
		sync.kind = SYNC_KIND_FULL;        /* 'f' */
	else if (sync_structure)
		sync.kind = SYNC_KIND_STRUCTURE;   /* 's' */
	else if (sync_data)
		sync.kind = SYNC_KIND_DATA;        /* 'd' */
	else
		sync.kind = SYNC_KIND_INIT;        /* 'i' */

	sync.subid = sub.id;
	sync.status = SYNC_STATUS_INIT;        /* 'i' */
	create_local_sync_status(&sync);
```

`kind` 是"这次要做什么"的四选一，两个布尔参数的全组合正好对应四个取值。`status` 固定从 `'i'`（`SYNC_STATUS_INIT`，"请求同步"）起步。

关键在 `memset(&sync, 0, ...)`：它把 `nspname` 与 `relname` 两个 `NameData` 清成空串，而 `create_local_sync_status` 里判的正是 `if (sync->nspname.data[0])`——空串就写 NULL。**"订阅级记录"这个身份是靠 `memset` 造出来的**，不是靠显式的"这是一条订阅级记录"标志位。任何漏掉 `memset` 的调用都会带着栈垃圾进 `NameData`，然后被当成表级记录。

还要注意 `sync_statuslsn` 这一列是 `NOT NULL`，而 `memset` 之后它是 0——`LSNGetDatum(0)` 写成 `0/0`。这是一条真实的位点值（表示"还没开始"），不是一个占位符。

### 第十步：为什么要写 local_sync_status 而不是只写订阅行

订阅行说的是"我要从这个上游拉这些集"，状态行说的是"同步进行到哪了"。两者分开的理由是**它们的生命周期不同**：

- 订阅行从建到删，全程一行。
- 状态行会**先增后减**：初始同步阶段，每张要同步的表都会插一行表级记录（`nspname` / `relname` 非空），同步完再删；订阅级那一行贯穿始终。

如果把它们合成一行（比如在订阅行上加几个状态列），表级同步就没有地方记录了——一张订阅可能要同步几千张表，每张都要有独立的状态与位点。

`local_sync_status` 上的 `sync_statuslsn` 是这套协调的核心：同步 worker 在拿到快照之后把当时的上游位点记下来，apply worker 从那个位点开始接流，两边靠这个 LSN 对齐。这一页只讲到它被创建出来为止，状态机怎么流转在讲初始同步那一页。

### 第十一步：建完之后，上游怎么知道有这么个下游

建订阅的过程中，本地从来没有往上游写过任何东西——三次连接都是只读的。那么上游怎么知道该往哪个槽发数据？

答案是**它不需要知道**。上游的 walsender 是被动的：apply worker 起来之后，拿着 `sub_slot_name` 去上游执行 `CREATE_REPLICATION_SLOT`，再发 `START_REPLICATION` 并带上 `sub_replication_sets` 作为输出插件的启动参数。上游此时才第一次知道这个订阅的存在。

这也解释了 `pglogical.pglogical_node_info()` 里那个 `replication_sets` 字段的用途：它把**本节点全部集名**拼成一个字符串报给调用方（`stringlist_to_identifierstr`），供人对端排查"你那边到底有哪些集"。但它报的是**本节点的集清单**，不是"哪些集被订走了"——订阅关系完全记在订阅端。

于是有一个自然的推论：**上游可以删掉一个正在被订阅的集**，上游不会知道；下游的 apply worker 会在下一次启动时发现 `replication set ... not found`。整套机制里没有"反向登记"。

## 一次操作里数据怎么变

假设订阅端已建好节点 `node_b`（`node_id = 0x77aa0011`，接口 `if_id = 0x77aa2200`），上游 `node_a` 的 `node_id = 0x1a2b3c4d`。执行 `create_subscription('sub_a', 'host=10.1.2.3 dbname=app', '{default}', false, true)`。

| 步 | 动作 | `node` | `node_interface` | `subscription` | `local_sync_status` |
|---|---|---|---|---|---|
| 0 | 起点 | 1 行（本地） | 1 行（本地） | 0 行 | 0 行 |
| 1 | `get_local_node(true, false)` 拿 `ShareUpdateExclusiveLock` | 未动 | 未动 | 未动 | 未动 |
| 2 | 普通连接 → 上游报回 `0x1a2b3c4d` / `node_a` | 未动 | 未动 | 未动 | 未动 |
| 3 | replication 连接试通后断开 | 未动 | 未动 | 未动 | 未动 |
| 4 | 本地连接试通后断开 | 未动 | 未动 | 未动 | 未动 |
| 5 | `get_node_by_name('node_a')` 未命中，`create_node` 插行 | 2 行 | 未动 | 未动 | 未动 |
| 6 | `create_node_interface` 插接口，id 由 `hash(0x1a2b3c4d, 'node_a')` 算 | 2 行 | 2 行 | 未动 | 未动 |
| 7 | 重叠检查：扫 `sub_origin = 0x1a2b3c4d` 的订阅，零条 | 未动 | 未动 | 0 行 | 未动 |
| 8 | `gen_slot_name` 得 `pgl_app_node_a_sub_a` | 未动 | 未动 | 未动 | 未动 |
| 9 | `create_subscription`：`sub_id = hash('sub_a')`，插 12 列 | 未动 | 未动 | 1 行 | 未动 |
| 10 | `create_local_sync_status`：`kind = 'd'`、`status = 'i'`、两列 NULL | 未动 | 未动 | 1 行 | 1 行 |
| 11 | 提交：`subscriptions_changed = true`，叫醒 manager | 已持久 | 已持久 | 已持久 | 已持久 |
| 12 | manager 扫到 `sub_enabled` 为真，拉起 apply worker | 未动 | 未动 | 未动 | 未动 |
| 13 | apply worker 上游 `CREATE_REPLICATION_SLOT pgl_app_node_a_sub_a` | 未动 | 未动 | 未动 | 未动 |

四点值得留意。

**第一，第 5 步的 `node.id` 来自上游，不是本地算的。** 如果上游的 `node_id` 恰好等于 `hash('node_a')`（正常建节点时就是这样），你看不出区别；但如果上游是别的方式建的节点，本地记的仍然是上游那个值。这个差别只在你手工查目录时才会显形。

**第二，第 6 步的接口 id 才是本地算的。** `create_node_interface` 里的逻辑是 `hash({nodeid, hash(if_name)})`——它用 `nodeid`（可能是上游来的任意值）与 `if_name`（这里等于节点名）做双层哈希。所以**接口 id 在两端的对应关系没有保证**，而节点 id 有。这是一个不对称，只有在你做跨库目录比对时才会撞上。

**第三，第 9 步到第 10 步之间没有 `CommandCounterIncrement`。** `create_subscription` 内部自己调了一次 CCI（在写行之后），所以 `create_local_sync_status` 能看见刚插的订阅行——它有一个外键指向 `subscription(sub_id)`，不自增命令计数器的话外键检查会失败。

**第四，第 13 步发生在一个完全不同的进程里。** 前面十二步都在你那个会话的事务里，第 13 步是 manager 拉起的新 apply worker。中间隔着一次事务提交 + 一次 latch 唤醒 + 一次目录扫描。**如果这三步里任何一步出错（比如 manager 没在跑、`max_worker_processes` 用完了），订阅会安静地躺在目录里不工作**——`pglogical.show_subscription_status` 会告诉你 `status` 不是 `ongoing`，但那已经是事后了。

### 重叠检查为什么只比集名，不比集里的表

一张表可以同时在多个集里（a02 讲过这是成员关系而不是归属关系）。如果两条订阅分别订集 A 与集 B，而表 `orders` 同时在 A 与 B 里，重叠检查会放过——因为 A ≠ B。结果是 `orders` 的每一次变更会被两个 apply worker 各应用一遍。

这是不是一个明显的漏洞？看实际用法就知道它为什么不值得修。pglogical 的订阅模型隐含一个假设：**一个订阅端对一个上游只需要一条订阅**。多条订阅指向上游通常是为了"分工"——比如 `sub_fast` 订高频表、`sub_slow` 订低频表并在 `apply_delay` 上错开。在这种用法下，两个订阅的集清单被设计成互斥的，而"表同时在两个集里"本身就是一个建模错误——它意味着你在集层面就没想清楚这张表归谁。

真的要在代码里堵这个洞，就得把检查从"名字级"下沉到"表级"：建订阅时去上游查每个集里的全部表，与本库已有订阅的集做交集。那需要一次跨库查询、需要处理"上游暂时不可达"、还需要在每次 `replication_set_add_table` 时反查"有没有别的订阅也订了这张表"。**用一次跨库查询换掉一个建模错误，不划算。**

### 失败回滚时目录会回到哪一步

会在同一事务里一起回滚，但有一个例外值得知道：**三次网络连接不产生本地状态，但上游可能已经产生了状态。** 具体说，第 1 到第 4 步都是只读的，回滚干净。第 5、6 步写本地目录，回滚干净。第 9、10 步写本地目录，回滚干净。

上游在这个阶段**完全没被改过**——复制槽要到 apply worker 起来才建。所以建订阅失败不会在上游留下需要清理的孤儿槽。这是一个很好的性质，它意味着"建订阅失败 → 直接重试"总是安全的。

真正会留下上游状态的是 `drop_subscription`：它会尽力去上游 `pg_drop_replication_slot`，但那一步被 `PG_TRY` 包着，失败只 `elog(WARNING)`——注释写着"we can't fail here since we can't assume that the remote node is still reachable or even alive"。所以**上游失联时删订阅，会在上游留下一个孤儿槽**，而本地记录已经没了。那个槽会一直持有 WAL，直到有人手工删掉。这是这套设计里最需要运维记住的一件事。

## 关键取舍

### 取舍一：重叠检查只看集名，不看集里的表

放弃的是"表级唯一性"。两条订阅可以订两个不同的集，而两个集共享同一张表，于是同一行变更被应用两次。系统不会报错。

换成表级检查会怎样：建订阅时要去上游查每个集的成员表（`pg_logical_get_remote_repset_tables` 那条路已经存在，初始同步就在用它），然后与本地已有订阅的集做交集。代价是三次连接变四次、多一次"上游不可达则无法建订阅"的失败面、以及每次 `replication_set_add_table` 都要反向检查"这张表有没有被别的订阅订走"——而那是一个在源端做的操作，它根本不知道有哪些下游存在。

**用"建模错误不会被拦住"换掉"建订阅依赖上游可查询、加表依赖下游清单"。** 在一个"下游清单完全记在下游、上游对此一无所知"的架构里，这是唯一自洽的选择。

### 取舍二：不用唯一约束兜重叠，用一次三重循环

放弃的是数据库层面的保证。重叠检查与实际插入之间有一段空隙：检查完之后、插入之前，如果另一个会话插了一条冲突的订阅，两边都会成功。

这段空隙被第零步的 `ShareUpdateExclusiveLock` 意外堵住了——它让同库的 `create_subscription` 串行化。但这是锁级别选择的副产品，不是显式设计：注释里没有一句说"我们要靠这把锁保证重叠检查的原子性"。假如哪天有人把 `get_local_node(true, false)` 改成 `get_local_node(false, false)`（比如为了减少锁竞争），串行性就没了，而重叠检查看起来还是对的。

换成子表 + 唯一索引会怎样：并发安全由数据库保证，代码里那个三重循环可以删掉。代价是集清单从一行数组变成 N 行、每次改集要多一次目录写、`textarray_to_list` 那套读写代码全要重写、以及订阅行与子表行之间多出一个"必须同时更新"的原子性边界。**用"依赖一把不为这个目的而加的锁"换掉"把一行数组拆成关系表"。**

### 取舍三：建订阅不做上游集名存在性校验

放弃的是"早早报错"。`'{defualt}'` 这种拼写错误会建订阅成功，一路到 apply worker 启动才炸。

换成建订阅时校验会怎样：多一次上游查询（`SELECT ... FROM pglogical.replication_set WHERE set_name = ANY(...)`），多一个失败面。而且这次校验**只能在建订阅那一刻成立**——上游明天删掉这个集，本地记录还是不会变。所以它挡住的只是"建订阅这一瞬间的拼写错误"，挡不住"集后来被删"这个更常见的场景。

**用"错字晚一点报"换掉"建订阅多一次远端依赖"。** 而"集后来被删"这个场景本来就需要 apply worker 每次启动时自己查一遍，那道检查是不可省的——既然它已经在那儿了，建订阅时再查一次只是重复。

### 取舍四：订阅名限制成小写字母数字下划线

放弃的是表达力。`sub-order-2024`、`Sub_A`、`sub.a` 全都不行，只能 `sub_a`。

理由是它同时要当复制槽名的一部分、当 `application_name`、当上游 `pg_stat_replication` 里的可见标识。`validate_subscription_name` 的注释直说了："We impose same validation rules as replication slot name validation does." 而复制槽名的字符集是硬约束（`[a-z0-9_]`）。

换成"名字随意、生成槽名时转义"会怎样：转换必然不单射，两个不同的订阅名可能映射到同一个槽名——前面讲过 `gen_slot_name` 最后那个替换循环就是这种单向映射。**用"订阅名不能有连字符"换掉"两个订阅悄悄共用一个槽"。**

## 边界与常见误解

**误解一：以为重叠检查是"同一张表不能被两条订阅订"。** 不是。它比的是**集名**，而且只在**同一个上游节点**范围内比。两条订阅分别订 `{default}` 与 `{analytics}`，即使两个集共享同一张表，检查也放行。

**误解二：以为两个不同的上游不能有同名集。** 可以。检查的扫描键是 `sub_origin`，所以 `sub_1 → node_a 的 default` 与 `sub_2 → node_b 的 default` 互不冲突。集的命名空间是节点私有的（前一页讲过 `set_id` 是 `hash({nodeid, hash(name)})`），订阅的冲突判断也严格按这个命名空间走。

**误解三：以为重叠检查会同时检查"集里有没有无主键表"。** 不会。那是 `replication_set_add_table` 与 `alter_replication_set` 的职责，发生在源端。建订阅这条路径完全不碰表，只碰集名。

**误解四：以为 `create_subscription` 会去上游确认这些集存在。** 不会。整条路径上对上游只有一次查询——`pglogical_node_info()`，取节点身份。集名从头到尾没离开过本地。写错集名的报错发生在 apply worker 启动时（`replication set ... not found`），不在建订阅时。

**误解五：以为订阅名非法会立刻报错。** 不会。`validate_subscription_name` 在 `create_subscription`（目录写函数）里，而那个函数在三次网络连接、远端节点登记、重叠检查之后才被调用。所以 `create_subscription('Sub-A', ...)` 会先把上游问三遍、再把远端节点写进本地目录，最后才报"contains invalid character"——整个事务回滚，但那几次网络往返已经花掉了。

**误解六：以为 `pglogical_subscription_changed(sub->id, true)` 里的 `true` 会杀掉什么。** 新建订阅时它是空转的：该 subid 还没有 apply worker，`pglogical_apply_find` 返回 NULL，`pglogical_worker_kill(NULL)` 直接返回。真正让新订阅被拉起来的是同一个事务回调里置的 `subscriptions_changed = true` 与对 manager 的 `SetLatch`。这个参数在 `alter_subscription` 那条路径上才有实际作用。

**误解七：以为 `alter_subscription_add_replication_set` 也会做重叠检查。** 不会。它只在本条订阅自己的集列表里查重（命中就返回 `false`，不报错），完全不看别的订阅。所以你可以先建 `sub_1` 订 `{default}`，再对 `sub_2` 执行 `add_replication_set('sub_2', 'default')`，两条订阅就都订了 `default` 而没有任何拦截。重叠检查只守住"创建"这一个入口。

**误解八：以为订阅行会记录"上游现在有哪些集"。** 不会。`sub_replication_sets` 是建订阅时你传进来的那份清单的原样副本，此后永不刷新。`pglogical_node_info()` 报的 `replication_sets` 是**本节点**的集清单，不是订阅关系。整套机制里没有反向登记：上游不知道谁订了它。

**误解九：以为 `local_sync_status` 的唯一约束能防住重复的订阅级记录。** 不能。订阅级那行的 `nspname` 与 `relname` 都是 NULL，而 SQL 里 NULL 与 NULL 不相等，所以 `UNIQUE (sync_subid, sync_nspname, sync_relname)` 对这类行不起作用。约束只保证表级记录不重复。订阅级记录的唯一性靠"`create_local_sync_status` 只在一个固定位置被调一次"这个代码约定。

**误解十：以为建订阅失败会在上游留下复制槽。** 不会。复制槽要等 apply worker 起来、拿 `sub_slot_name` 去上游 `CREATE_REPLICATION_SLOT` 时才创建，而那已经是一个独立进程、在事务提交之后。反过来，**删订阅时上游失联会留下孤儿槽**——那一步只 `elog(WARNING)`，本地记录照删。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `pglogical_functions.c` | `pglogical_create_subscription` | SQL 入口：拿本地节点锁、三次连接、登记远端、重叠检查、填 `sub`、算槽名、写订阅与状态 |
| `pglogical_functions.c` | `pglogical_drop_subscription` | 反面路径：删状态行、删订阅、最后一个订阅消失时连远端节点一起删、尽力删上游槽 |
| `pglogical_functions.c` | `pglogical_node_info` | 上游自报身份：`node_id`、`node_name`、`sysid`、`dbname`、全部集名 |
| `pglogical_functions.c` | `pglogical_gen_slot_name` | 槽名三段哈希与非法字符替换 |
| `pglogical_node.h` | `PGLogicalSubscription` | 十一个字段的订阅内存镜像，四个指针代替四个 oid |
| `pglogical_node.c` | `create_subscription` | 三道守卫（名字、重名、算 id）、`heap_form_tuple` 写十二列、收尾 `subscription_changed(subid, true)` |
| `pglogical_node.c` | `get_node_subscriptions` | 重叠检查的扫描器，按 `sub_origin` 或 `sub_target` 全表顺序扫 |
| `pglogical_node.c` | `validate_subscription_name` | 非空、长度、只允许 `[a-z0-9_]`——因为要当槽名的一部分 |
| `pglogical_rpc.c` | `pglogical_remote_node_info` | 单条 `PQexec` 取上游身份，零行与多行两道防御检查 |
| `pglogical_rpc.c` | `pglogical_drop_remote_slot` | 尽力删上游槽，失败转 WARNING |
| `pglogical--2.4.8.sql` | `pglogical.subscription` | 十二列目录表，四个外键、`sub_name` 唯一、两个 `text[]` 可空 |
| `pglogical--2.4.8.sql` | `pglogical.local_sync_status` | 订阅级与表级共用的状态表，`UNIQUE` 三列里两列可空 |
| `pglogical--2.4.8.sql` | `pglogical.create_subscription` | 函数声明，八个参数与各自的默认值 |
| `pglogical_sync.c` | `create_local_sync_status` | 靠 `NameData` 首字节是否为零决定写 NULL，从而造出"订阅级记录" |

## 参考

- [pglogical 官方仓库](https://github.com/2ndQuadrant/pglogical)：本文所有符号的出处。三次连接校验与重叠循环在 `pglogical_functions.c` 的 `pglogical_create_subscription`，订阅行的写宏在 `pglogical_node.c` 的 `create_subscription`。
- [pglogical 文档：Subscription management](https://github.com/2ndQuadrant/pglogical/blob/REL2_x_STABLE/docs/README.md)：列出八个参数的默认值，并说明 `replication_sets` "these must already exist, default is `{default,default_insert_only,ddl_sql}`"——注意"must already exist"是使用约束，不是建订阅时的校验。
- [PostgreSQL 文档：显式锁](https://www.postgresql.org/docs/current/explicit-locking.html)：`ShareUpdateExclusiveLock` 与自身的冲突关系是本文"第零步顺手上了锁"一节的依据。
- [PostgreSQL 文档：逻辑复制槽](https://www.postgresql.org/docs/current/logicaldecoding-explanation.html)：解释复制槽为什么需要 `replication=database` 连接、以及槽名的字符集限制从哪里来。

## 与主核 / AI 的关系

主核的配置系统目前是"一份配置里写全所有连接与开关"，没有"订阅关系"这一层。对照这一页，四条工程启示：

1. **外部标识要问对端，不要从本地参数推。** 上游的节点 id 与名字是从 `pglogical_node_info()` 问回来的，不是从 DSN 里解析的。任何"我要连一个外部系统"的设计，都应让对端自报身份、本地记那个身份，而不是记地址——地址会漂移，身份不会。
2. **检查与插入之间的空隙，要么用约束堵，要么显式承认它靠什么堵。** 这里的重叠检查是"先查后插"，中间的空隙被一把为别的目的加的锁意外堵住了。这类"意外安全"最危险：它看起来对、也确实对，但没有任何注释或测试在守护它。改动那段锁的级别时，没人会想到重叠检查。
3. **校验要放在需要它的那一层，但要接受失败顺序变差。** 订阅名校验放在目录写函数里，因为它只有在落库时才需要合法；代价是非法名字要等三次网络往返之后才报错。这是个合理的取舍，但它必须被写进文档——否则运维会以为"报错晚"是个 bug。
4. **同一件事的两个层级，共用一张表要有明确的区分手段。** `local_sync_status` 用"两列是否为 NULL"区分订阅级与表级，而 NULL 恰好让唯一约束失效。给 agent 的状态机设计表结构时同理：用可空列表达层级，会让所有基于该列的唯一性/外键约束在"层级记录"上静默失效。

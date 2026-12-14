---
project: lancedb
feature: namespace-pushdown
title: Namespace 数据库与下推：同一份 API，两条执行路径
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/database/namespace.rs
    symbols: [LanceNamespaceDatabase, pushdown_operations, connect_with_new_table_config, table_freshness, create_table, open_table]
  - path: rust/lancedb/src/table.rs
    symbols: [NativeTable, pushdown_operations, scan_order_is_deterministic, query_snapshot, create_from_namespace, open_from_namespace]
  - path: python/python/lancedb/namespace.py
    symbols: [LanceNamespaceDBConnection, _query_to_namespace_request, _execute_server_side_query, _data_to_arrow_ipc, _builds_namespace_natively]
  - path: python/python/lancedb/table.py
    symbols: [_should_push_down_query_table, _requires_local_namespace_execution, LanceTable]
---

# Namespace 数据库与下推：同一份 API，两条执行路径

## 先讲个场景

一个团队把表迁到企业版的命名空间服务上，应用代码一行没改：还是 `connect(...)` 拿到连接，还是 `create_table` 写数据，还是 `search(...).limit(10)` 查询。运维在后台打开了一个开关，把 `QueryTable` 加进连接的下推操作集合。第二天同一段查询不再从对象存储拉数据到客户端算，而是把查询描述发给命名空间服务端，服务端算完把 Arrow 结果传回来。开发者拿到的还是同一种表句柄、还是同一个 `RecordBatchReader`，但执行地点悄悄换了。

问题随之而来：开启下推之后，哪些查询会真的走服务端？如果查询里带了 `order_by` 或 `scan_in_order(True)`，会发生什么？服务端下推既然省掉了数据搬运，是不是连网络请求都省了？如果查询钉住了某个快照版本，下推还能用吗？更根本的是，`create_table` 的下推和 `query` 的下推是不是同一套机制？

这一页只讲 lancedb 自己实现的这一层：连接怎么持有下推操作集合、一份查询怎么被翻译成服务端请求、哪些查询形态会强制回退到本地、以及回退为什么要求客户端有存储访问权。Lance 内核里的索引与扫描实现是 git 依赖，不在仓内，不在这里展开。

<figure class="wiki-viz" data-viz="lancedb-namespace-pushdown-layers" data-kind="arch-layers" data-title="同一份表 API 在开启下推后从本地执行切换到命名空间服务端执行的两条路径分层"></figure>

## 一句话职责

`LanceNamespaceDatabase` 用一个 `HashSet<NamespaceClientPushdownOperation>` 记住哪些操作下放给命名空间服务，并把集合传给每张 `NativeTable`：查询在客户端先过一遍「是否需要本地执行」的判定，能下推的用 `_query_to_namespace_request` 翻译成 `QueryTableRequest` 交给 `namespace_client.query_table()`，结果以 Arrow IPC 回传；不能下推的（显式排序、按序扫描、钉住版本、子查询过滤等）退回本地扫描，因此客户端必须保有表的存储访问权。结果形态在两条路径上保持一致。

## 机制是什么

### 下推是一个集合，不是一个布尔开关

`LanceNamespaceDatabase` 的字段里有一项 `pushdown_operations: HashSet<NamespaceClientPushdownOperation>`。它在 `from_namespace_client` 与 `connect_with_new_table_config` 里由构造参数传入，在 `create_table` / `open_table` 里通过 `create_from_namespace` / `open_from_namespace` 原样交给原生表。Python 侧的 `LanceNamespaceDBConnection.__init__` 则接收一个字符串列表 `namespace_client_pushdown_operations`，转成 `set` 后同时下发给 Rust 内层连接和表句柄。

这套设计有两个 consequence。第一，下推是按操作类型逐项开启的——源码文档列出的值是 `QueryTable` 与 `CreateTable` 两个，默认空集合意味着全部本地执行。第二，集合一旦进入连接就跟着每张表走，`LanceTable` 在自己的状态里也存一份 `_pushdown_operations`，并在 `serialize` / `restore` 时带上，所以序列化后恢复的表句柄不会丢掉下推配置。

值得注意的是 Python 侧还有一条「路由到 Rust」的旁路：`_route_pushdown_to_rust` 在内层连接存在或命名空间实现是 `dir`/`rest` 时为 true，此时 `QueryTable` 下推交给 Rust 的读新鲜度上下文提供器处理，不走 Python 的 `urllib3` 直连路径。这不是第三种执行地点，而是同一类下推在绑定层的两种发起方式。

### 下推查询：翻译请求、IPC 往返、还原_reader

Python 侧的下推链路写得非常直白。`_query_to_namespace_request(table_id, query)` 先把 LanceDB 的 `Query` 对象拆成一份 `QueryTableRequest`：向量字段按单向量或多向量装进 `QueryTableRequestVector`，列选择装进 `QueryTableRequestColumns`，全文检索按字符串或结构化查询装进 `QueryTableRequestFullTextQuery`，`k` 缺省取 10、纯扫描查询取 `_MAX_QUERY_K`（2^31−1），`filter`、`prefilter`、`offset`、`ef`、`nprobes`、`refine_factor` 等一一落到同名字段。`maximum_nprobes == 0` 这个「无上界」哨兵值走 `model_copy(update=...)` 原样透传，绕开生成模型对 0 的拒绝。

真正执行只有两行：`ipc_bytes = namespace_client.query_table(request)`，然后 `_arrow_ipc_to_record_batch_reader(ipc_bytes)` 把它还原成 `pa.RecordBatchReader`。所谓「结果形态保持一致」就落在这里——下推路径返回的 reader 与本地路径的 reader 是同一个类型，上层查询构建器不需要分叉。

这里也能看清「下推只省数据搬运、不省协议」：请求仍然是一次跨进程/跨网络的 `query_table` 调用，响应仍然是一段 Arrow IPC 字节流，序列化和反序列化一分不少。省掉的是把整表数据从存储侧读到客户端再过滤/检索的那部分 IO，而不是请求往返本身。

### 本地回退：一张写得很具体的清单

下推不是无条件可用。`_requires_local_namespace_execution(query, table)` 把查询形态逐项对照，命中任一条就本地执行：过滤条件是 SQL 子查询（走 `_uses_sql_subquery_filter`）、带了 `take_offsets` 或 `take_row_ids`、原生表上只给 `with_row_address` 而无向量/全文检索、给了 `search_effort` 或 `approx_mode`、非空 `order_by`、`scan_in_order is True`、纯全文检索的 `fast_search`、全文检索的 `wand_factor` 不是默认的 1.0、以及混合检索里兄弟分支设下的 `_force_local_namespace` 哨兵。

这份清单不是凭感觉写的，每条都对应「服务端请求里没有这个字段」或「服务端没法保证这个语义」。最典型的是 `order_by`：`QueryTableRequest` 没有 order 字段，如果把带排序的查询推下去，服务端会按自己的顺序返回 Top-K，结果就错了，所以宁可在客户端拿全量候选再排。`scan_in_order(True)` 同理，它是本地 manifest 顺序的保证，请求里没有对应字段。

Rust 侧有对称的约束。`NativeTable::query_snapshot()` 在拿到查询快照后会主动 `pushdown_operations.remove(&NamespaceClientPushdownOperation::QueryTable)`——因为 `QueryTable` 请求不携带 revision，钉住版本的查询无法表达给服务端，只能本地执行。`scan_order_is_deterministic()` 也专门判定：有 namespace 客户端、开了 `QueryTable`、且不是分支/时间旅行句柄时，扫描顺序不再确定，返回 false。这两处是为了让上层知道「下推句柄的语义已经和本地句柄不同」，而不是假装一致。

### CreateTable 的下推：声明表再写数据

`CreateTable` 的下推与查询完全不同形。Rust 的 `LanceNamespaceDatabase::create_table` 先按 `namespace_path + name` 组成 `table_id`，再根据 `CreateTableMode` 分三种处理：`Create` 直接往下走；`Overwrite` 先 `describe_table` 拿已有表位置；`ExistOk` 先 describe 并检查 `is_only_declared`——只有声明而没有数据的表要继续走创建，真正落地的表则打开它并比对 schema，不一致报 `Error::Schema`。

随后调用 `namespace.declare_table(...)` 拿到表的物理 `location`、初始 `storage_options` 和 `managed_versioning`。声明冲突时（表已存在）再 describe 一次：只有同时具备 version 和 schema 才算真正已存在，否则视为「声明了但没写入」，继续创建。写参数里的存储选项按「命名空间返回的优先、调用方自带的保留」合并，并用 `LayeredStorageOptionsProvider` 做分层回填；若 `managed_versioning` 为真，还会装一个 `ExternalManifestCommitHandler`。最后 `NativeTable::create_from_namespace` 创建表并挂上新鲜度句柄。

Python 侧的 `CreateTable` 下推是另一条实现：`_data_to_arrow_ipc` 把数据序列化成 Arrow IPC 字节，走 `namespace.create_table()` 在服务端建表。两条路的差异在 `_route_pushdown_to_rust` 上体现——原生 Rust 连接把建表下推交给内层，纯 Python 命名空间客户端才走 IPC 上传。无论哪条路，下推建表都以「服务端/命名空间先声明或创建表」为核心，而不是客户端直接写目录。

### 新鲜度基线让下推后的读仍然知道自己读到什么

`LanceNamespaceDatabase` 有一项 `freshness_baselines`，在 `connect_with_new_table_config` 里通过 `ReadFreshnessContextProvider` 装进命名空间客户端构造流程。`table_freshness(namespace_path, name)` 把路径各段加上表名，用 `delimiter`（默认 `$`，可由 `delimiter` 属性覆盖）拼成 key，给每张表建 `TableFreshness` 句柄。这样即便查询在服务端执行，本地连接仍能按同一把 key 追踪读新鲜度——读一致性档位（`Strong` / `Eventual` / `Manual`）由 `read_consistency()` 按间隔返回，和是否下推无关。

<figure class="wiki-viz" data-viz="lancedb-namespace-pushdown-sequence" data-kind="sequence-diagram" data-title="一次下推查询从客户端翻译请求到命名空间服务再以 Arrow IPC 回传的往返"></figure>

## 数据结构长什么样

理解下推的关键不是看接口，而是看状态存在哪里。连接、表句柄、查询构建器三层各持有一份和下推有关的数据：连接层决定「允许下推哪些操作」，表句柄层决定「这个具体句柄能不能下推」，查询构建器层决定「这一次查询该不该下推」。三层依次收窄，任何一层不满足就退回本地。把这三份状态分开看，才不会误以为「开了下推就全局生效」。

### 两端各自持有的下推状态

| 位置 | 字段 | 类型 | 作用 |
|---|---|---|---|
| `LanceNamespaceDatabase`（Rust） | `pushdown_operations` | `HashSet<NamespaceClientPushdownOperation>` | 连接的下推白名单，建表/打开表时下传 |
| `NativeTable`（Rust） | `pushdown_operations` / `namespace_client` | 集合 / `Option<Arc<dyn LanceNamespace>>` | 仅当 `QueryTable` 在集合中时才保存客户端引用 |
| `LanceNamespaceDBConnection`（Python） | `_namespace_client_pushdown_operations` | `set[str]` | 由列表去重而来，序列化进 `serialize()` |
| `LanceNamespaceDBConnection`（Python） | `_route_pushdown_to_rust` | `bool` | 决定查询下推走 Rust 内层还是 Python 直连 |
| `LanceTable`（Python） | `_pushdown_operations` / `_force_local_namespace` | `set` / `bool` | 表级下推配置与混合检索的回退哨兵 |

`NativeTable` 只在该操作确实被允许时才保留 `namespace_client` 引用：源码里 `stored_namespace_client = if pushdown_operations.contains(QueryTable) { Some(namespace_client) } else { None }`。也就是说集合不只是「查表时的判定条件」，还直接决定了表句柄里有没有可用的命名空间客户端。这一点很关键：集合与客户端引用是同时存在的，取走其中一个，下推就不成立。反过来看 Python 侧的 `LanceTable`，它把集合和路由标志都存进实例状态，`serialize()` 会把它们写进 JSON，`restore()` 再读回来——所以下推配置是可以跨会话保存的，而不是一次连接里的临时选择。

### 回退判定的输入来自查询对象本身

`_requires_local_namespace_execution` 读的是 `Query` 对象上的字段，不读连接配置。这让判定可以脱离具体的命名空间客户端单独测试，也让同一份查询在不同连接上有不同走向成为可能。它的输入大致分三类：一是「请求模型没有对应字段」的参数，如 `order_by`、`scan_in_order`、`search_effort`、`approx_mode`；二是「本地专有语义」，如 `take_offsets`、`take_row_ids`、SQL 子查询过滤；三是「混合检索的协同标志」，如 `_force_local_namespace`。第三类尤其值得说明：两路混合检索共享一份子查询快照，如果其中一路的全文检索因为 `wand_factor` 必须本地执行，另一路向量检索也会被标记 `_force_local_namespace`，从而保证两路读到同一个快照，不会出现一份来自服务端、一份来自本地的错位结果。

### QueryTableRequest 的字段映射

`_query_to_namespace_request` 构造的请求按来源分组如下，只有非 None 的字段才会出现在请求里。

| 请求字段 | 来源 | 备注 |
|---|---|---|
| `id` | `namespace_path + [table_name]` | 服务端用来定位表 |
| `k` | `query.limit` | 缺省 10；纯扫描查询用 `_MAX_QUERY_K` |
| `vector` | `query.vector` | 单向量 / 多向量两形态，必填但可空 |
| `vector_column` / `filter` / `prefilter` | 同名 Query 字段 | `prefilter = not query.postfilter` |
| `full_text_query` | `query.full_text_query` | 字符串查询或结构化 Match/Phrase/MultiMatch |
| `columns` | `query.columns` | dict 映射到 `column_aliases`，list 映射到 `column_names` |
| `offset` / `with_row_id` / `ef` / `nprobes` | 同名 Query 字段 | 有则透传 |
| `minimum_nprobes` / `maximum_nprobes` / `refine_factor` | 同名 Query 字段 | 0 哨兵走 `model_copy` 绕过校验 |
| `lower_bound` / `upper_bound` / `bypass_vector_index` / `fast_search` / `distance_type` | 同名 Query 字段 | 有则透传 |

请求里**没有** `order_by`、没有 `scan_in_order`、没有 `search_effort`、没有 `wand_factor`——这正是回退清单里那几条的来源。

### 建表下推的中间对象

Rust 建表路径里流转的是 `DeclareTableRequest` / `DescribeTableRequest` 与它们响应的 `location`、`storage_options`、`managed_versioning`；写参数是 `lance::dataset::WriteParams`，经 `apply_new_table_config` 叠加 `data_storage_version`、`enable_v2_manifest_paths`、`enable_stable_row_ids`，再经 `merge_storage_options` 和 `LayeredStorageOptionsProvider` 处理凭据。Python 侧则是 `Query`/`QueryTableRequest` 与 Arrow IPC 字节。两条路最后都交回一个 `LanceTable` / `Arc<dyn BaseTable>`，调用方看到的句柄类型不变。

<figure class="wiki-viz" data-viz="lancedb-namespace-pushdown-fallback" data-kind="flow-chart" data-title="查询在客户端判定是否可下推的分叉：命中本地专有语义就回退并要求存储访问权"></figure>

## 怎么实现的

### 第一步：连接把集合传下去

`LanceNamespaceDatabase::from_namespace_client` 与 `connect_with_new_table_config` 把 `namespace_client_pushdown_operations` 原样存进结构。两个构造函数的差别只是前者接收已建好的客户端，后者自己用 `ConnectBuilder::new(ns_impl)` 加属性、装读新鲜度上下文提供器再 `connect()`。无论哪条，集合都成为连接的永久配置。

Python 侧 `LanceNamespaceDBConnection.__init__` 把字符串列表转成 set，计算 `_route_pushdown_to_rust = _inner is not None or _builds_namespace_natively(namespace_client_impl, namespace_client_properties)`，然后把集合和路由标志一并传给每张 `LanceTable`。

### 第二步：表句柄决定自己能不能下推

Rust 的 `NativeTable::open_from_namespace` / `create_from_namespace` 在构造时检查集合：含 `QueryTable` 才把 `namespace_client` 存进表；否则表句柄里根本没有命名空间客户端。Python 的 `LanceTable` 则在 `_should_push_down_query_table(namespace_client, pushdown_operations)` 里判断 `namespace_client is not None and "QueryTable" in pushdown_operations`，两个条件缺一不可。

### 第三步：每次查询先过回退判定

能下推只是前提，还不是充分条件。`_requires_local_namespace_execution` 对查询逐项检查，命中任一条就走本地。这个判定发生在执行前，不依赖服务端报错——因为错误语义（丢掉排序、丢掉版本钉住）不会被服务端察觉，只能在客户端拦下。Rust 侧则在 `query_snapshot()` 里主动移除 `QueryTable`，把钉住版本的查询锁在本地。

### 第四步：翻译与执行

通过判定后，`_query_to_namespace_request` 把 Query 拆成请求；`_execute_server_side_query` 调 `namespace_client.query_table(request)` 拿到 IPC 字节，再用 `pa.ipc.open_file` 逐批取出并包成 `RecordBatchReader`。注意这里读的是 IPC file 格式（`open_file`），不是流格式——写入端 `_data_to_arrow_ipc` 用的是 `new_stream`，两者针对不同用途：建表上传用流，查询结果用文件。

### 第五步：结果形态对齐

无论走哪条路径，上层拿到的都是 `RecordBatchReader`/表句柄。`LanceTable` 的查询构建器不需要为下推写一套新 API；`to_arrow()` 这类入口里有一句判断——能下推且不路由到 Rust 时，用 `_execute_query(Query())` 走服务端，否则 `LOOP.run(self._table.to_arrow())` 走本地。分支只在这一层，不扩散到查询 DSL。

### 第六步：新鲜度与一致性不受下推影响

`table_freshness` 用 delimiter 拼接路径段与表名作为 key，`ReadFreshnessContextProvider` 把这个基线装进命名空间客户端。`read_consistency()` 按 `read_consistency_interval` 返回三档：None 为 `Manual`、零间隔为 `Strong`、正间隔为 `Eventual`。下推改变了查询在哪里执行，但没有改变「读多新鲜」这个由连接层决定的策略。

## 一次操作里数据怎么变

下推是句柄级配置，不是查询级配置；但每一次查询仍会在执行前重新做一次「能不能推」的判定。看清这一点，才能理解为什么两条路径能共用同一个 Query 对象、为什么同一次连接上先后两次查询可能落在不同地点。下面按一次完整的连接—建表—查询—回退过程列出客户端与服务端各自的状态变化，重点不在返回值，而在「哪一步开始有请求跨进程、哪一步又没有」。

| 步 | 动作 | 客户端状态 | 服务端/存储状态 | 结果形态 |
|---|---|---|---|---|
| 0 | 连接构造，集合含 `QueryTable` | `pushdown_operations={QueryTable}` | 尚未发生 | 无 |
| 1 | `open_table` | 表句柄持有 namespace_client | namespace 记录被读取 | `NativeTable` / `LanceTable` |
| 2 | `search(q).limit(10)`，无本地专有语义 | 构造 `QueryTableRequest(id, k=10, vector=...)` | `query_table` 执行检索 | IPC 字节回传 |
| 3 | 客户端还原 | `open_file` 逐批读 | 服务端已完成 | `RecordBatchReader` |
| 4 | 同一查询加 `order_by` | 判定命中本地 | 服务端未收到请求 | 本地扫描 + 排序 |
| 5 | `query_snapshot()` 钉住版本 | 集合移除 `QueryTable` | 服务端未收到请求 | 本地快照查询 |
| 6 | `create_table` 下推 | 数据转 Arrow IPC 或声明表 | `declare_table`/`create_table` 先落元数据 | 新表句柄 |

第 2 步与第 4 步的输入只差一个 `order_by`，但执行地点完全不同。第 5 步则说明下推是句柄级配置而不是查询级配置：一旦取了查询快照，句柄上的 `QueryTable` 就被移除，之后所有查询都在本地，直到重新打开句柄。

第 6 步的建表路径里，`Overwrite` 模式会先 `describe_table`；`ExistOk` 模式会检查 `is_only_declared`；声明冲突时还会再 describe 一次区分「只有声明」与「真正存在」。这些往返都属于建表下推的一部分——它并不是「把数据 POST 过去就完事」。

这里还有一个隐藏的状态变化值得单独记一笔：第 5 步之后，句柄上的 `QueryTable` 被移除是**不可逆**的，因为 `query_snapshot()` 返回的是一个新句柄，原句柄仍然保留集合。也就是说，钉住版本的那次查询不会影响原表句柄的后续查询；被移除的只是那个临时快照句柄。读代码时容易误以为「钉过一次版本，这张表以后都不能下推了」，实际并非如此——这是快照句柄与主干句柄的区别，也是 `scan_order_is_deterministic()` 只对主干可下推句柄返回 false 的原因。

另一个容易混的点是「存储访问权」的含义。回退到本地的查询需要客户端能直接打开表的数据文件，这和下推时客户端只需连上命名空间服务是两种部署形态。所以开启下推并不意味着客户端可以完全脱离存储——只有当所有查询都可下推时才成立；一旦有 `order_by` 这类查询混进来，客户端仍要保留存储访问能力。

## 关键取舍

### 取舍一：按操作类型下推，而不是整体开关

`HashSet<NamespaceClientPushdownOperation>` 让 `QueryTable` 与 `CreateTable` 独立开启，代价是两套下推路径的实现完全不同形：查询翻译成请求走 IPC，建表要声明表、合并存储选项、可能装外部 manifest 提交处理器。统一的是入口集合，不是内部机制。

### 取舍二：回退判定宁严勿松

`_requires_local_namespace_execution` 列了十多条必须本地执行的形态，包括 `wand_factor != 1.0`、`_force_local_namespace` 这种很细的条件。代价是很多看似普通的查询也会退回本地、客户端仍要能访问存储；换来的是不会因为服务端请求缺少字段而悄悄返回错误结果。尤其 `order_by` 和钉住版本这两类，错了也不会报错，只能在客户端拦。

### 取舍三：下推不省协议，只省数据搬运

查询仍是完整的请求/响应往返，结果是 Arrow IPC 字节流。省掉的是「把存储里的数据拉到客户端再算」的那部分。这个取舍决定了下推适合数据量大、过滤/检索选择性高的场景；对很小的表，本地执行反而少一次序列化。

### 取舍四：把路由选择留在绑定层

`_route_pushdown_to_rust` 让同为 `QueryTable` 的下推有两种发起方式：原生 Rust 连接走读新鲜度上下文提供器，纯 Python 客户端走 urllib3 直连。好处是两种部署形态共用一套 API；代价是排查「下推到底走哪条路」时，必须同时看集合和路由标志。

### 取舍五：新鲜度基线独立于下推

`TableFreshness` 与 delimiter 拼接的 key 在连接层维护，不随查询执行地点变化。这样下推与一致性是两个正交维度：可以强一致 + 下推，也可以最终一致 + 本地执行。代价是这套基线必须与服务端发送的 `object_id` 拼接规则一致，否则新鲜度追踪会落空——源码注释明确要求按 delimiter 拼表 ID 各段。

## 边界与常见误解

**误解一：以为开了 `QueryTable` 下推，所有查询都不碰本地存储。** 错了。带 `order_by`、`scan_in_order(True)`、子查询过滤、`search_effort`、`approx_mode`、非默认 `wand_factor`、`take_offsets`/`take_row_ids` 等形态都会回退本地，客户端必须有存储访问权。

**误解二：以为下推省掉了网络往返。** 它只省数据搬运，不省协议：请求是 `query_table(request)`，响应是 Arrow IPC 字节，序列化/反序列化照样发生。

**误解三：以为钉住版本的查询也能下推。** `query_snapshot()` 会主动移除 `QueryTable`，因为请求不携带 revision；`scan_order_is_deterministic()` 也把可下推的主干句柄标成顺序不确定。

**误解四：以为 `CreateTable` 下推就是把 Arrow IPC POST 到服务端。** Rust 路径里要先 `declare_table` 或 `describe_table`，合并存储选项，必要时装 `ExternalManifestCommitHandler`，再由 `create_from_namespace` 建表；Python 路径才用 `_data_to_arrow_ipc` 上传，而且只在纯客户端连接上走。

**误解五：以为 `namespace_client` 一存在就能下推。** `LanceTable` 要求 `namespace_client is not None` 且 `"QueryTable" in pushdown_operations` 两个条件同时成立；Rust 的 `NativeTable` 同样只在集合含该操作时才保存客户端引用。

**误解六：以为 `maximum_nprobes=0` 会被模型校验拒绝。** `_query_to_namespace_request` 专门用 `model_copy(update=...)` 绕过生成模型的校验，让这个「无上界」哨兵值原样传到接收端。

**误解七：以为下推改变了结果类型。** 两条路最终都返回 `RecordBatchReader`/表句柄；差异只在执行地点，不在返回形态。

**误解八：以为下推与读一致性耦合。** `read_consistency()` 按间隔返回 `Manual`/`Strong`/`Eventual`，与是否下推无关；新鲜度基线由连接层独立维护。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/lancedb/src/database/namespace.rs` | `LanceNamespaceDatabase` | 持有下推集合与新鲜度基线的数据库实现 |
| `rust/lancedb/src/database/namespace.rs` | `connect_with_new_table_config` | 构造命名空间客户端并装读新鲜度提供器 |
| `rust/lancedb/src/database/namespace.rs` | `table_freshness` | 按 delimiter 拼 key 建每表新鲜度句柄 |
| `rust/lancedb/src/database/namespace.rs` | `create_table` / `open_table` | 三种建表模式、声明表、存储选项合并 |
| `rust/lancedb/src/table.rs` | `NativeTable` | 原生表持有下推集合与可选 namespace 客户端 |
| `rust/lancedb/src/table.rs` | `scan_order_is_deterministic` | 可下推主干句柄标为顺序不确定 |
| `rust/lancedb/src/table.rs` | `query_snapshot` | 钉住版本时移除 `QueryTable` 下推 |
| `python/python/lancedb/namespace.py` | `LanceNamespaceDBConnection` | Python 连接持有下推集合与路由标志 |
| `python/python/lancedb/namespace.py` | `_query_to_namespace_request` | 把 Query 翻译成 QueryTableRequest |
| `python/python/lancedb/namespace.py` | `_execute_server_side_query` | `query_table` + IPC 还原 reader |
| `python/python/lancedb/namespace.py` | `_data_to_arrow_ipc` | 建表下推时的数据 IPC 序列化 |
| `python/python/lancedb/table.py` | `_should_push_down_query_table` | 客户端下推的两个前提条件 |
| `python/python/lancedb/table.py` | `_requires_local_namespace_execution` | 必须本地执行的查询形态清单 |
| `python/python/lancedb/table.py` | `LanceTable` | 表级下推状态与查询入口分支 |

## 参考

- [LanceDB 官方仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/database/namespace.rs`、`table.rs`、`python/python/lancedb/namespace.py`、`table.py`，本页所有符号的出处。
- [LanceDB 命名空间与下推文档](https://docs.lancedb.com/)：命名空间连接、服务端查询与存储访问要求的用户侧说明。
- [Apache Arrow IPC 文档](https://arrow.apache.org/docs/python/ipc.html)：`new_stream` / `open_file` 与 `RecordBatchReader` 的形态说明。
- [lance-namespace 项目](https://github.com/lancedb/lance-namespace)：`QueryTableRequest` 与 `LanceNamespace` 客户端的接口定义（外部依赖，不在本仓内）。

## 与主核 / AI 的关系

主核里「同一个 API 两种执行地点」并不常见，这里的做法给 agent 系统设计三条启示：

1. **下推白名单要显式可枚举。** 用集合而不是布尔开关，让 `QueryTable` 与 `CreateTable` 独立演进；给 agent 生成工具调用时，也应列出可下推的操作集合，而不是一个 `pushdown: true`。
2. **回退条件要写在客户端，不能指望服务端报错。** 丢排序、丢版本钉住这类语义错误服务端不会察觉；让 agent 生成查询翻译器时，应把「不可表达的参数」清单放在翻译前，而不是翻译后校验。
3. **结果形态对齐是下推可用的前提。** 两条路径都返回 `RecordBatchReader`，上层才无需分叉；设计 agent 的多后端执行时，统一返回契约比统一调用契约更重要。

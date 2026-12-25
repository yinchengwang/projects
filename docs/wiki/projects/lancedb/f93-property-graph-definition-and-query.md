---
project: lancedb
feature: property-graph-definition-and-query
title: "属性图目录与 SQL 图查询：行仍住在表里，定义只描述怎么读"
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/graph.rs
    symbols: [PropertyGraphDefinition, NodeTable, EdgeTable, Endpoint, EndpointReference, PropertyGraphDescription, from_json, to_json, test_a_definition_is_the_sql_pgq_shape, test_a_description_carries_its_definition_at_the_top_level, test_local_databases_refuse_property_graphs]
  - path: rust/lancedb/src/connection.rs
    symbols: [Connection, create_property_graph, describe_property_graph, drop_property_graph, list_property_graphs]
  - path: rust/lancedb/src/remote/db.rs
    symbols: [RemoteDatabase, build_property_graph_identifier, build_compound_identifier, create_property_graph, describe_property_graph, drop_property_graph_async, list_property_graphs, test_create_property_graph_posts_the_definition_and_returns_the_resolved_one, test_describe_and_drop_address_the_property_graph_in_the_path, test_drop_property_graph_waits_for_the_cleanup_job, test_drop_property_graph_rejects_an_unexpected_response, test_a_missing_property_graph_reports_not_found]
  - path: rust/lancedb/src/utils/mod.rs
    symbols: [validate_namespace, validate_property_graph_name, validate_property_graph_reference, MAX_PROPERTY_GRAPH_NAME_CHARS, validate_view_or_namespace_or_secret]
  - path: rust/lancedb/src/listing.rs
    symbols: [Listing, ListingOptions, ListingPage, next_page, page_token, num_page_results]
  - path: python/python/lancedb/graph.py
    symbols: [NodeTable, Endpoint, EdgeTable, PropertyGraphDescription, _definition_json, _description_from_json, _properties_to_json, _node_table_to_json, _edge_table_to_json, _endpoint_to_json, _node_table_from_json, _edge_table_from_json, _endpoint_from_json, AsyncPropertyGraph, PropertyGraph]
  - path: python/python/lancedb/db.py
    symbols: [create_property_graph, open_property_graph, drop_property_graph, list_property_graphs]
  - path: python/python/tests/test_remote_db.py
    symbols: [_property_graph_handler, test_async_property_graph_handles, test_a_missing_property_graph_is_not_found, test_a_property_graph_takes_node_and_edge_tables, test_local_connections_refuse_property_graphs]
---

# 属性图目录与 SQL 图查询

## 先讲个场景

团队已经把人员资料与关系记录分别保存为两张表。一个检索任务想用 SQL 语句说“从某个人出发，经过 KNOWS 到达另一个 Person”。数据库不需要把已有表重新导入成一个新的图表示；它可以记录“这个表有哪一种标签、哪一列标识节点、边表的源列与目的列引用哪个节点键”，随后由 SQL 图查询读取当时存在的行。这对检索系统很有价值：向量正文、文档元数据和用于关系判断的身份列仍可以留在各自的普通表里。

本页讲的是这份**定义与目录接口**。从创建请求到返回 `PropertyGraphDescription`，可以确认实际序列化的字段、谁负责报错、分页如何继续，以及删除图为何不意味着删除表。本页核到的 SDK 接口和源码注释把读取动作交由 SQL `GRAPH_TABLE`；没有在本页核到服务端的模式解析、遍历算法或执行保证。

## 一句话职责

`PropertyGraphDefinition` 把节点表的键与标签、边表的源端和目的端引用编成可传输的 JSON。远端 `Connection` 以 HTTP 创建、描述、分页列出和删除命名空间里的图定义，并把创建时服务解析后的属性列表返回给调用者。查询属于服务侧的 SQL 执行；`PropertyGraph` 可以被用来查看或删除定义，却不能代替查询结果入口。

## 机制是什么

### 目录记录和源行分开

`PropertyGraphDefinition` 告诉数据库解析器哪些普通表构成图以及应按哪列关联。节点往往来自同一张人员表，边的两端指向同一节点键；这是源码构造 `social()` 的常用形状，不是把节点对象抄写到另一个存储。源表每一行是某标签节点的载体，边表每一行由两个端列表达一条边。列名为 `src_id`、`dst_id` 并不重要；重要的是端点的 `column` 与 `references` 里指定的实际表列。

两种问题不要混在一起：定义了同名的标签、列与键会影响服务如何检查映射；而一个已经创建的模式是否对后来某条边求值成功、是否存在循环或如何选择路径，取决于 SQL 查询与运行时的源表。定义文件里的自引用可以表示有效的关系形态，不能解释成自循环或图执行结果。两个端引用相同的人表不会使关系变成无限递归，源码 `PropertyGraphDefinition` 没有嵌入执行中的节点栈。

### 未指定属性与空列表不是同一件事

`NodeTable` 和 `EdgeTable` 的 `properties` 是可选的。省略表示所有字段；明确列出时只暴露所给属性。这与前面 `lancedb-g71-pgraph-properties` 的字段差异一致，但本页还强调**创建返回可能已把默认解析成具体列名**。服务给出已解析的 `PropertyGraphDescription`，所以看到的 `Some(Vec<String>)` 可能是决定后的结果，不必然逐字等于原先的省略写法。节点键仍属于这个结果，边的两个端列也是属性集合的一部分；不能把“只选择某个描述字段”推成“删掉边上身份列或把节点键当普通可忽略列”。

如果请求传空向量来选属性，它表达的是显式选择“没有这些属性”，不是省略。能否满足、该怎么报错是服务验证范畴；客户端 `_properties_to_json` 只检查分支，不把空列表自动改为 accepted default。空对象别名之类的源表细节也不应仅据 JSON 反推，早期 JSON 中必需的 `nodes` 与可选 `edges` 是结构要求，不表示已经设计好完整的图 schema 优化建议。

## 数据结构长什么样

### 定义段、端点段和结果段

| 结构 | 字段与层次 | 对读取的意义 |
|---|---|---|
| `PropertyGraphDefinition` | `nodes: Vec<NodeTable>`；`edges: Vec<EdgeTable>` | 普通表上的节点、边登记；`edges` 无此键可用默认空序列，但 `nodes` 必须可反序列化 |
| `NodeTable` | `table`、`key`、`label`、可选 `properties` | 表名只引用定义命名空间里的表，键列给节点身份，标签是图中类型名 |
| `EdgeTable` | `table`、`label`、`source`、`destination`、可选 `properties` | 一条边的两个端都可分别引用，可以指向不同节点表 |
| `Endpoint`、`EndpointReference` | 端对象上是 `column`；引用对象上是 `table`、`column` | 分清边表中的值列与它要匹配的节点表的列 |
| `PropertyGraphDescription` | `name`、`namespace_path`、展开后的 `definition` | 名字属于图命名空间，不占表名空间；最后一项按顶层 `nodes`、`edges` 展开` |

#### 两对表例如何映射到同一个定义

为了把列的角色落实到位，取名称为 `social` 的图。节点表可以有两行，分别带 `person_id=p1`、`person_id=p2`；边表只有一行，`src_id=p1`、`dst_id=p2`。定义中的节点项写明 `table=person`、`key=person_id`、`label=Person`，边项写明 `table=knows`、`label=KNOWS`。边端不是直接保存 `p1` 和 `p2`，而是保存 `src_id`、`dst_id` 这两个**列名**，并另写所引用的节点表 `person` 与节点列 `person_id`。定义用独立的 `source` 和 `destination` 区分这两个端列；**边表普通行中的数据仍然存在，图定义并不新建一份边数据存储**。查询是否按关系方向遍历、能走几步，仍要由服务支持的 SQL 方言决定。

此处特意把标签名与物理列名分开。节点行携带的标签是定义声明的 `Person`，而不是只能从表名反推出标签；边项也把物理表 `knows` 和标签 `KNOWS` 分成两个字段。若另有一种边类型引用不同的节点表，仍可以在定义段给出两个各自的 `EndpointReference`；本页不据此断言服务已支持任意跨库关系。示例的 `p1`、`p2` 是解释用数据值，与源码 JSON 样例中提供的表名、键名和列名不是同一种层级的证据。

#### 分页状态自己的四个部分

列表接口返回的对象还显式区分当前续传位置、是否完成和尚未被取出的名称缓存。`Listing` 内部的 `items` 是按一页准备的迭代器，`seen_tokens` 是当前会话已看过的非空令牌集合，`pending` 保存正在轮询的取得下一页的 future，`done` 则决定下一轮是否继续发请求。正常流消费要的是名称，按需跨过只带令牌的空页；直接调用 `next_page` 多了一点控制，可以如实看到空页。最终页的令牌为空，通常意味着这个列表轮次结束，但已经抓到的项目仍可能留在缓存里。因此应用记录的是“是否读完、已消费几项、续传令牌”，而不能用分页结束和没有更多缓存的名称来推演目录删除。

Rust 的 `PropertyGraphDescription` 通过 `#[serde(flatten)]` 将定义并入顶层。它的 JSON 是图名、命名空间、`nodes` 与 `edges` 的结构，不是 `{ "graph": { "definition": ... } }` 再多剥一层。`to_json` 把该描述写为字符串，`from_json` 则用于定义形状。`PropertyGraphDescription` 并不随源表变化自动更新；它是数据库在开启描述时报告的内容。这里的准确措辞是“返回记录中的属性”，不是“适当范围内所有对象都支持任意模式变更后立即生效”。

## 怎么实现的

### 1. Python 用具名记录组织请求，而不是把值截断为字符串

`lancedb.graph` 的 `NodeTable`、`EdgeTable`、`Endpoint` 和 `PropertyGraphDescription` 都是具名数据记录，三个输入类标为 frozen。序列化辅助函数按列出的显式结构来输出；`_definition_json` 先把两个序列转成列表，再逐个核对节点是 `NodeTable`、边是 `EdgeTable`，否则在发请求前抛 `TypeError`。同一层接收函数把这些记录恢复为 Python 类型，列表输出成新列表，避免把远端整体 JSON 交给调用者随便猜键名。

`_properties_to_json` 不把 `None` 当作空数组填入正文。传入字符串则发出专门类型错误，避免一个列名字符串被逐字符当作列名集合。`_endpoint_to_json` 确认端点是 `Endpoint`，再解包两元引用。源码测试使用 `replace(...)` 构造这些类的错误形状，并在没有请求的情况下断言失败。这属于最基本的接线保护，不能比作完整远程模式编译器。

### 2. 名字规则与 URL 地址在提交前处理

`build_property_graph_identifier` 先调用 `validate_property_graph_name`，再合并命名空间组件。空命名空间用图名本身，非空把每级接成 `$` 分隔的前缀，调用测试可看到路径代码里实际出现 `analytics$social` 的形式。其上一级 `build_compound_identifier` 会检查命名空间；图名字符集与长度规则由共同的名字校验函数处理，这与只用于表名的 `validate_table_name` 不同。

Python `db.py` 的远端创建先构造名称、路径句柄，再将 JSON 提交；打开是构造对象后再 `describe()`。因此打开先验证目录条目是否存在，而不是先得到可以自由读的图靠对象。测试对请求方法与返回对象作约定，不表示客户端自行搜查桶里文件。网络权限、命名冲突、缺少所引用的表或列等问题，由实际请求与服务解析来拒收。本地连接默认方法返回不支持；Rust 和 Python 测试覆盖该边界以区分“支持目录形状”与“嵌入式可以运行图”。

### 3. 分页方法只给名称，分页令牌逐次推进

`list_property_graphs` 把命名空间与可选的 `page_token`、`page_limit` 转为列表请求，响应再封装成 `ListingPage`。`Listing` 的可检状态包括缓存的结果、轮次令牌集合、当前选项和是否结束。这个结构并非开放式图遍历，也不是预先列出全部对象的快照；它重复使用既有惰性列表机制。

节点与令牌的规则值得按实际代码理解。列表在被 poll 或调用 `next_page` 前不发请求。`next_page` 可返回带令牌的空页；普通 item 的那条流在内部跳过空页。抓取下一页时先更新令牌，即使还有当前页的缓存；想记下继续位置，应先消耗 `num_page_results`，否则恢复可能跳过这些缓存。响应已经出现最终页时令牌为 None，即使本页尚有未吃完的项；空字符串按终止处理。重复非空令牌会导致失败而非无限循环。这里讲得清楚的是名称目录，图定义必须对列出的名称单独描述。

### 4. 创建只提交定义，属性集由服务解析

`RemoteDatabase::create_property_graph` 按图 id 创建场景把该定义直接发送到 `/v1/property_graph/{graph_id}/create`。远端单测响应模拟了节点选择 `name`、边省略 properties 的原请求，以及返回节点包括 `person_id`、边包含 `src_id`、`dst_id`、`since` 的 RESOLVED 对象。测试先核对传入的正文不会把括号组件和名字一并塞进 body，再核对返回值已经带上服务解析结果。这个核验说明是描述对象的形状，而非要求客户端图查询引擎在本地重新做投影。

REST 路由是实查的对象：`RemoteDatabase::create_property_graph` 发送创建请求；`describe_property_graph` 使用同一 graph id 的 describe 路径并提交空 JSON，返回命名空间和定义的组合。`drop_property_graph` 先取异步删除句柄再等待；`list_property_graphs` 用 GET 请求指定命名空间，将名称、可选令牌和每页上限交给服务。目录查询与图查询可以经过不同通道：若处理图时出现 SQL 提交问题，返回的描述并不代表图执行器能扩大所有能力。

### 5. 删去的是目录记录，接口明确区分空、异步与未知

`RemoteDatabase::drop_property_graph_async` 看服务返回的 HTTP 状态：普通完成返回本地已完成 Job；接受异步清理需要响应正文含有效 `job_id`，再用通用 `RemoteJob` 查作业。空 id、缺 id 或不在约定范围的响应，不应当做空成功。服务返回的不存在的图则保留 404 和对应资源信息，供调用判明是不存在而非批量定义非法。同步删除返回时可能仅确认目录定义删除，不能自动推出后续物理对象已经全部回收。

外部接口的帮助文字把删除描述为删除图定义，同时声明源节点和边表保持不变。`drop_graph` 或 SQL DDL 这项一般操作的知识不要直接替换成本库已验证的方法名，本库实际是 `drop_property_graph` 及异步变体；`TRUNCATE` 一般表控制和删除一条边，也不是同一个生命周期对象。同名图重用时，须考虑已发出的查询、暂时记录的定义和所在命名空间，而不是只看桌面显示未标出。

### 6. 查询可执行什么不由本地定义类代做

Python 文档把 `AsyncPropertyGraph` 定义为可描述的一个命名空间图句柄；描述方法取回 `PropertyGraphDescription`，没有把客户端组织点转换为本地图对象。Rust 注释同样说明 `GRAPH_TABLE` 是 SQL 接口，没有行结果型图句柄。这里可以确认概念性调用方式，但未逐项核对查询文法的全部分支，故不给出自己的参数映射或返回列设计。查询可引用已建立的定义，但匹配、向后方向、路径长度、可变步长、过滤与投影的细节应以当时服务方言为准。

也正因此，这里不把属性图的边界泛化成向量检索。最近邻查询能找相似文档，再由图定义决定相连源行，是应用可以组合的两个不同操作；是否可用一个图 SQL 融合、能在哪些步骤依赖向量索引下推，需要另看真实查询计划。本仓已查的定义校验、传输和目录清理没有建立那张联表计划，它们也没有告诉你结果行数与索引大小之间的关系。

### 7. 用身份、范围和现状三种问题核对目录

问对象身份，应同时记录图名、命名空间和表的范围；同名的图可以在不同命名空间出现，查询的搜索名称如果带入不同默认路径，**应先验证地址再发执行请求**。源码的辅助验证函数分别检查命名空间与图名，图句柄亦可保留名称和路径。不要把目录名相等或同源表相等等同于图身份相等。具体 SQL 写法和字段引用方式要随服务支持而定，本页没有据此建立另一个可查询的图存储系统。

问结果范围，应检查创建响应或描述是定义，还是查询的批数据；`nodes` 为描述物件不能当节点数据行，建图空描述不表示源表空。问现状，应把服务活动定义、响应版本和时间与自己拥有的表快照同时考虑，避免由删除调用断言数据已清空。这三类观察也解释了为何源码强调没有自己的图数据副本，却不因此一举否定仅由服务端创建图的任何物理索引。

## 一次操作里数据怎么变

设想用户平台已存在一行节点表记录 `(p1, Ada)` 和一行边表记录 `(src_id=p1, dst_id=p2, since=2024)`。当请求提交给远端创建目录时，应用请求先被构造成带 `Person`、`KNOWS` 名称及两张表之间引用关系的 JSON。通过本地形状检查后，网络只带定义出客户端。服务据定义检查这些名称、表与列的关系，并在响应中记录实际解析的属性集合。这期间，示例节点与边是原本的普通表数据；图定义记录了怎样找到它们，并未因此把完整行重写为另一份从属存储。

之后拿图名做一次 SQL 图查询时，查询通过 SQL 执行接口引用图的名字和路径，由服务按当时的数据读懂图。返回内容若在应用侧记录，应称为这次查询结果，不能反向写回节点的定义属性，也不能认为节点的 `name` 被改为另一个值就会更新创建时保存的 `Person` 标签声明。如果图上再查不到记录，需要区分定义未被解析、图中匹配未产生行、源表行改变、所有相关表被移动或查询语法不兼容，而不能都称为“目录丢失”。

用一张包含 `p1→p2` 的示例表对照，应用在创建时拿到的内容是描述定义与属性列表，不是两行节点和一行边。查询某次没有回传 `p2`，可能与查询过滤器或服务可执行的形式有关，也可能与创建之后关系已经独立变化有关。若删掉 `social` 定义，应用的节点与边表仍可原地读取和加上自己的更新；把定义名重新绑定到不同源表属于新的目录设置。应用保留的旧描述只是旧响应的副本，不能强制服务器上的图跟随它，也不能要求已撤销的定义保证旧查询可重放。

删除动作又是一个请求：目录管理服务可以立即确认无须清理，或者发回异步 job_id，由客户端跟踪。成功删除目录记录也不会连带删除原始关系行，因此 `person` 和 `knows` 仍有自己独立的元数据与版本更新。同步外部系统应保留两次操作的对象身份，不要把清理完成写成已撤回关系数据。

<figure class="wiki-viz" data-viz="lancedb-g72-graph-mapping" data-kind="graph-relate" data-title="两张普通源表如何构成属性图：节点身份、边端点与声明属性"></figure>

## 关键取舍

- **目录轻，查询依赖服务。** 不必把每张表复制成图数据库的物理节点与边，原表可保留向量与业务字段；代价是图能力与 SQL、服务版本、命名空间以及源的可用性绑定。仅看到本地 `PropertyGraph` 实例存在，不能假定本地查询也具备。

- **可选属性与解析结果分开。** 服务决定缺省列、身份列的暴露后，调用者可以读实际集合，比自己解路径更稳定。记录的 frozen 同样只表示 Python 内数据形态不可变，不负责跟踪后续服务定义或单个源行的变化。

- **异步删除依赖回执，无假造回滚。** 202 加有 job_id 才成为可以观察的工作，且 404 对存在性判断有用。此部分的建设收益是调用方不阻塞，代价是应用必须处理删除 pending 的窗口；已有查询是否成功并不由删除结果补回证据。

- **无长期图查询句柄。** SDK 暴露描述对象并不把运行中查询计划、边游标等固定下来。调用者应保存图名与命名空间、所用 SQL 的边界和查询结果自身的追溯信息，而非假设句柄会跨目录变化保持一切。查询执行仍是服务侧动态操作，本页也没有宣称一个未实现的本地递归算法。

## 边界与常见误解

**“属性图定义存在，就代表客户端已能完成任意 SQL/PGQ 图功能。”** 本页核到的 Rust 接口只说明目录定义和 REST 生命周期；SQL 注释把图查询留给远端。仓库的 JSON 解包测试与调用桩不证明服务端的功能或任意遍历的可用性。本页说明公开 SDK 的边界；没有逐项审计外部服务源码。

**“创建时没给 properties，就表示没有节点值和边值可供 SQL 读。”** 省略 attributes 是默认所有列；返回的描述把解析后的显式列表加起来。它是演示服务响应形状的说明，不是给任意源表写入改属性声明。`Graph description` 本身只是读过后的资料，针对某次查询的无结果仍应追查查询条件和源表状态。

**“删掉图会级联删掉两张表；列表没返回更多，就是图已被删除。”** `drop_property_graph` 文档明确不碰源表，分页参数是单请求上限，不保证一次拉完全部结果。调用方应继续读 token 或正确推进后恢复，并在 `describe` 取定义。删除的异步清理只处理目录那个对象，不能用它替代普通的表 drop 或回收行为。

**“图中标识的节点、边与行都自动有完整性约束。”** 定义表达引用列与目标键，不把本地序列化成功等价于主键唯一、外键已验证或属性数据类型已全通过。表名和列名出现在 JSON 也不保证已存的对象或后续的字段改变对此前定义继续有效。检查类型、查询语义和生命周期需要各自的证据层，本页没有从定义模式推出统一的物理事务保证。

## 源码落点

- [属性图模型与序列化校验](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/graph.rs#L1-L177)、[JSON 样例、描述顶层编码及本地不支持测试](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/graph.rs#L179-L281)。
- [Rust 公共目录调用](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/connection.rs#L1228-L1358)、[名称和命名空间校验](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/utils/mod.rs#L144-L235)。
- [REST 地址与请求](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/db.rs#L702-L708)、[完整目录方法](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/db.rs#L1188-L1283)、[解析属性与删除契约测试](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/db.rs#L5259-L5454)。
- [惰性分页对象](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/listing.rs#L15-L187)、[Python 图记录与句柄](/D:/opensource-repos/vector/lancedb/python/python/lancedb/graph.py#L28-L256)、[Python 异步目录](/D:/opensource-repos/vector/lancedb/python/python/lancedb/db.py#L4632-L4691)。
- [实际请求形状与类型拒绝测试](/D:/opensource-repos/vector/lancedb/python/python/tests/test_remote_db.py#L8100-L8191)。

## 参考

- [LanceDB 仓库](https://github.com/lancedb/lancedb)：本页的目录与 SQL 契约来自本机检出的 Rust、Python 实现。
- [PostgreSQL 递归查询文档](https://www.postgresql.org/docs/current/queries-with.html)：用于辨识普通表关系与路径计算的区别；不等于 LanceDB 的语法或能力对照表。

## 与主核 / AI 的关系

向量召回可以找到一组相关文档，再借由图的声明读取或查询其中已知的引用关系；存储关系与产生检索候选是可拆开的职责。这对 AI 应用很重要：模型看到的“相邻对象”有时需要新鲜源表中的事实，属性定义提供名字和键引用，却没有替你生成引用、证明召回相关性或自动刷新模型缓存。本文说明在可运行 SQL 的服务上如何把普通表组织成图，以及如何追溯或删除其目录身份；不把图查询本身变成本地可执行代码，也不把未核实的路径语法当成模型能依赖的前提。

<figure class="wiki-viz" data-viz="lancedb-g72-graph-validation-and-drop" data-kind="flow-chart" data-title="属性图定义校验、服务核验与删除回执：本地与网络两侧的边界"></figure>

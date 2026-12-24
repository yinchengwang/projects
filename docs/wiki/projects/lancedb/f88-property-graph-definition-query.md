---
project: lancedb
feature: property-graph-definition-query
title: "属性图定义与图查询：登记节点表、边表，查询时通过 SQL GRAPH_TABLE 读取"
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/graph.rs
    symbols: [PropertyGraphDefinition, NodeTable, EdgeTable, Endpoint, EndpointReference, PropertyGraphDescription, from_json, to_json, test_a_definition_is_the_sql_pgq_shape, test_local_databases_refuse_property_graphs]
  - path: rust/lancedb/src/connection.rs
    symbols: [Connection, create_property_graph, describe_property_graph, list_property_graphs, drop_property_graph]
  - path: rust/lancedb/src/remote/db.rs
    symbols: [build_property_graph_identifier, create_property_graph, describe_property_graph, drop_property_graph_async, list_property_graphs, build_compound_identifier]
  - path: rust/lancedb/src/remote/db.rs
    symbols: [RemoteDatabase, test_create_property_graph_posts_the_definition_and_returns_the_resolved_one]
---

# 属性图定义与图查询

## 先讲个场景

团队可能将原有关系数据逐步登记成图，查询每个客户与供应商代表的合作链。业务需核实标签和属性名称按登记的解释，不靠列名碰巧一致。此页的图定义只为已有表命名结构；查询与源数据读取仍由远端服务承接，描述接口不产生永久图结果集。

现有数据库里已经存了 `person`、`company`、`knows`、`works_at` 等普通表。团队想按图模型查「某个用户认识的人所在公司的员工」，但不想把同一批记录重新导入一个专用图库，维护两套主数据。这里定义的属性图只是已有表的结构说明：谁是节点键、节点用什么标签、边指向哪些键。调用者登记定义之后再通过 SQL `GRAPH_TABLE` 查询，解析、关联与行结果仍在所接入的服务上完成。

查询路径与普通逻辑视图不同：后者保存一条 SQL，属性图的定义则是结构化的节点、边数组，显式记录目标表、键列和端点。调用者不需先造一张物理节点对象表再导入图定义，也不为另一种查询语法保存独立行副本。下面的分析以当前版本的 Rust 声明和远端请求为准，并区分创建时验证、实际查询及服务未在本仓库实现的部分。

## 一句话职责

`PropertyGraphDefinition` 通过 `nodes` 与 `edges` 指定已有表和键列，`NodeTable`、`EdgeTable` 及 `Endpoint` 记录标签、属性投影和引用端点；`create_property_graph` / `describe_property_graph` 建立或取回描述，图查询使用 SQL `GRAPH_TABLE`，读取时按表实际内容计算。

## 机制是什么

### 包的包装与远端响应的区别

### 表是数据载体，图定义只使用它们的字段

<figure class="wiki-viz" data-viz="lancedb-g71-pgraph-relations" data-kind="graph-relate" data-title="属性图按标签把节点表和边表连到同一键命名空间"></figure>

`graph.rs` 明确属性图不持有自己的行。节点表每行对应一个带标签的节点，边表每行对应两个已有节点间的有向边。值是属性，不会因为定义了标签而复制成图表中的节点记录。定义里的边 `KNOWS` 的源与目标列两个端点都指定目标节点表与键列；查询能否返回它们由实际表和 SQL 引擎的连接评价。当前 Rust 模型没有把这些表在写入时变成一张独立的遍历存储，也没有为每个命名边自动构造新图索引。

语境中的关系图不只是「表里有字符串相似/列类型名相同」。节点和边表通过图定义明确登记到同一个 namespace；定义引用已有表名和键名。服务完成当前检查后才接受定义，因此不能在节点表或列不存在时先存一条后世可修复的登记。正规路径先从连接传入图名与定义，取得 `PropertyGraphDescription`；服务响应用于确认哪些节点、边及属性经过解析。

### 不是把所有列一律暴露为业务属性

<figure class="wiki-viz" data-viz="lancedb-g71-pgraph-properties" data-kind="state-diff" data-title="省略 properties 与指定列表：默认全列物为属性，创建描述保留实际解析"></figure>

`NodeTable::properties` 与 `EdgeTable::properties` 可以选部分列；在构造器里省略是 `None`，不是空数组。其约定为列取用时缺失字段代表全部列，空数组不代表全列。创建后的描述要把服务解析到的实际属性集填到 `properties`，并包括键/端点在它们之中。一个图中普通业务资料可作为属性但同时有身份列；没有统一要求把它们改成不同字段。被显式排除的列可能仍在源表但不可按图属性引用，也不能误会成从原表进删除。

### 端点设计分析：引用必须指向同图表

`Endpoint::new(column, table, key)` 建立 `EndpointReference { table, column: key }`。边表的 `source` 与 `destination` 各是一个端点；同一个 `Endpoint` 类型用于源端和目标端，可以根据业务分别引用同一张或不同节点表，边的方向由它在 `EdgeTable` 中所处字段决定。连接与遍历规则由执行器处理，不要将端点误解成宿主程序的语言类型。只声明源列的值对应哪张表哪一个键列；定义与下文结构本身不提供外键约束或数据校验过程。节点键可以为非整数，源码没有把端点 `column` 强限为 `u32` 或主整数列，但必须按服务所支持字段类型与查询语法验证。注册时要求引用在该图中有效；如果边指另一张节点表，它必须登记，只有普通表还存在并不等同于在本图可见。

## 数据结构长什么样

### 定义内的节点、边与起点

`PropertyGraphDefinition` 只有 `nodes: Vec<NodeTable>`、`edges: Vec<EdgeTable>`，两者 `Serialize`/`Deserialize` 可直接与 JSON 映射相互转换。节点表需要 `table`、`key`、`label` 和可选 `properties: Option<Vec<String>>`，边表用 `table`、`label`、`source: Endpoint`、`destination: Endpoint` 与同样的 `properties`。标签是图形元素类别，源表和键则指定身份；以同一表的两个节点身份为例，结构应使用相等名称与键才能说明同样身份。表名与节点值不是同一数据，连接需要由运行查询的引擎从这些键列读取。

一个端点有 `column: String` 及 `references: EndpointReference`。`EndpointReference` 只剩 `table: String` 与 `column: String`，表达边引用节点表那个名字的键列而不保存键数量。`NodeTable::new` 和 `EdgeTable::new` 不传可选属性时采用默认全列语义，`properties` 通过链式方法替换为指定列表。边端点在 `EdgeTable::properties` 的缺省解析中也应回指其在图结构中的身份，而并非把它当普通未登记列遗漏。

### 图的描述与读入

`PropertyGraphDescription` 在 JSON 中把节点、边放在顶层，没有另设一个“图行集”成员供调用者写入。它的定义字段能够往返，本地不负责把其还原成数据库里已注册的对象。这使外部 JSON 描述顶层同时有普通图名、目录位置和节点、边列表，不把节点数据另行藏到行表中。`namespace_path` 在序列化时映射字段名为 `namespace`；读取时 `#[serde(default)]` 允许缺失并在 Rust 侧设为空。`to_json` 将整个描述序列化，经 `from_json` 可以重构原样的定义，不会自己添加或预筛联接结果。`PropertyGraphDefinition::from_json` 接收的是定义，顶层必须带 `nodes`；`{"edges": []}` 缺节点列表会被拒绝，`{"nodes": []}` 不补边而是得到两空向量。

属性图定义以 JSON 来表达节点与边的元数据，不是 SQL 查询的结果批。读取结果另由 SQL 引擎按查询生成；本页按实测的字段与转换说明结构，不假定客户端能推知未知的遍历引擎算法。

### 连接方式：服务配置完备并且真实存在

图生命周期函数都在 Connection：`create_property_graph(name, &definition, namespace_path)`、`describe_property_graph`、`drop_property_graph` 和 `list_property_graphs`。客户端做名字和路径检查，然后交付默认 `Database` 实现；嵌入数据库的默认实现是 `NotSupported`，包括列表与描述。这个边界经 `test_local_databases_refuse_property_graphs` 用普通临时本地库实际断言，不依赖刚才看到它「没把图变量放进结构」。远端客户端会调用配置好的服务能力；没有配置的回退不能假称已建立或查询能成功，任何普通本地检查也不算一次远端注册验证。

## 怎么实现的

### 入口与结构构建

`Connection::create_property_graph` 把名称、图定义引用、目录路径交给内部数据库实现；`describe_property_graph` 同样先经校验再请求。`drop_property_graph` 删除目录登记，不删所引用的源表；`list_property_graphs` 以命名空间分页读取名称。介绍句里的 API 是已有表上的形状登记，结构定义可使用链式构造器，也可解析 JSON。没有从表中猜测外键关系的默认行为，因为视图或表可以同列同名；图查询语义需要调用者给出端点表/键说明。

### 远端创建与描述：结构化 POST

`RemoteDatabase::create_property_graph` 先 `build_property_graph_identifier` 组装在 URL 里的对象标识，再以 HTTP POST 向 `/v1/property_graph/<graph_id>/create` 发送 JSON 定义。成功解析的描述需经 `check_response`，不能将 HTTP 成功但返回体拼错了的状态当作可用定义。`describe_property_graph` 用原定义目标和命名空间向 `/describe` 发一个独立空型请求，不扫数据。`list_property_graphs` 对应命名空间目录下的 `/property_graph/list`，处理 `page_token` 与 `page_limit`，返回 `ListingPage`。名字只在声明时校验不是对整段 JSON 内部所有标识关系的端到端验证；后者由实际服务解析回应。

`test_create_property_graph_posts_the_definition_and_returns_the_resolved_one` 检查创建正通过该路径携带 JSON；描述主体的业务资料明确是服务返回，不能由客户端根据做请求就自行补算。服务可能拒绝键类型不匹配引用、缺失表、键对应不上同图节点表等无效定义；这里的结构反序列化只保证字段编码可读，真正定义是否有效仍要认响应。错误消息覆盖哪些情况则属请求与远端契约，不能由一个结构体字段名推断所有边界。

### 名称、目录位置和路径分段

客户端 `validate_property_graph_reference` 分别检查名称与 namespace。远端图的 ID 由名字和 namespace 组成，`build_compound_identifier` 用美元符号串接命名空间、再追加名称；未限定对象仅由名称构成。注释强调，校验保证允许的字符对 URL 是安全的，因此在这一层不靠随意百分号编码路径。名称中的特殊字符、namespace 路径深浅以及数据库当前名称需满足远端资源标识规则，不因就发生在客户端连接便隐式转换到别处。相同名称在不同 namespace 中可以有不同图定义，客户端查询图时一并指定范围。

### 删除与列表的对象模型

远端创建和描述是返回 `PropertyGraphDescription` 的 HTTP JSON 操作，不是表刷新但它是服务级对象。删除端由 `/drop` 返回：无对象绑定名称时 `200 OK` 直接生成完成 Job，有效受理的异步作业由 `202 Accepted` 和必需 `job_id` 产生；非预期状态或需要 job_id 却缺失会报错。`drop_property_graph` 等待目录对象删除完成，不能保持的则是其不依赖命令取消而扭转正在执行的后台删除。源表仍然可用；图名字从登记中消去就是不再以该名称查定义，不要将普通表保存的数据当成可以连带删。

### 查询边界：契约连接服务端

Rust 图模块描述查询通过 `GRAPH_TABLE` 使用图，成图计算读取运行时记录：不是把自己物化在查询开始时的 `person` 或 `knows` 当作一个永久快照。SQL 解析、谓词与路径模式、标签与属性访问等规则需要由对应服务的 SQL/PGQ 实现支持。本仓库提供了名字、节点边形状和属性的明确入口，没有提供本地 SQL/PGQ 编译器，也没有用客户端代码模拟图遍历。实现者不能因为签名存在便编造某个 HNSW、图分区或边自反的遍历语义；也不应将图查结果类比为向量近邻排名的数据结构。

## 一次操作里数据怎么变

以一个示例定义带 `Person` 标签的 `person` 节点表、`Company` 标签的 `company` 节点表，以及有向的 `KNOWS`、`WORKS_AT` 边表。边 `KNOWS` 可引用源与目标都为 Person；`WORKS_AT` 可以从 Person 源指向 Company 目标。准备注册时把键列、两类端点和可选属性填入定义。客户端校验名与范围，经服务创建后取得说明。若省略节点 `properties`，服务返回补全后的列名，实际列表可能在描述的键值或源数据中看见；这不是图写入行数据的步骤。

查询之前，先在普通业务表里保持新数据。若源新增 `person` 行和一条指向其的边，并没有为图本身另写一张节点副本或边副本；图定义仍是同一组表引用。下一次通过 SQL `GRAPH_TABLE` 查询时，服务按它本次看到的可读表记录来解析定义和模式。新源数据进入是否可见取决于引擎及访问事务边界，不由客户端上的对象是否被调用改变。创建描述只返回名称、namespace 及定义中的属性集合，不会包含每次查询的结果行。

如果创建时省略属性后来填成解析结果，描述中的 `properties` 已改为例如 `["person_id", "name"]`。这是一项元数据规范化：调用者因此能知道实际暴露哪些列；不表示 `person` 表中别的列已经被删，也不表示某条关系边已经计算出来。客户端结构测试主要核验名称、namespace 和服务返回的已解析定义；另外，本地 `from_json` 能解析图定义并不意味着远端接受它，也不能创走绕过嵌入库的不支持；实际创建响应才反馈服务端做成的定义。换节点或边属性范围、或改端点目标需提交匹配的定义和经过授权生命周期，不是仅改一个本地查询条件。若远端拒绝图定义，说明无定义的图对象可按名称列出；失败与权限拒绝不会因只读 description 成功就证明其确已创建。

## 关键取舍

- **登记已有表，换复用数据。** 无须双写图库即可让读出关系定义，节省了一份复制数据和独立同步通道；通过服务端图查询求出的边和路径所需计算仍会消耗相应资源，不能默认免费。要变更表数据，用原表写入路径；图定义可以继续被目录列举与描述，但这不替源表做一致性检查。
- **明确端点，换可解释归属。** 边两端指明节点表和键，而不是靠同名或类型猜目标；同值在不同标签/节点表不自动合并。错过节点或键将晚到失败，因此定义周期中的校验和回读描述重要。
- **结构化定义配 SQL 投影，换工具间传递。** 节点、边、端点及其可选属性可以序列化，方便业务构建；实际图查询语义以远端 `GRAPH_TABLE` 能力为准。Rust 结构的存在既不意味每种后端都能使用它，也不意味着前向兼容能保证新属性/新语法在旧服务上有效。

## 边界与常见误解

- **“定义可以把相同标签的同名列自动视作已匹配的外键，不需要服务校验。”** 端点要显式表、键，且应属于同一图。客户端结构反序列化不会做源表验证，服务的创建响应才是真实解析结果；不存在边不意味着这个键已在远端配套存储。
- **“属性漏填或填空都是选全列。”** 字段缺席是 `None` 才采用默认全列；空列表是显式空集而非默认。创建描述还会给出该图定义真正解析出的属性列表，含身份列，不能用它反推其他未暴露属性已被删。
- **“在本地创建 `Connection` 也可拥有这组图操作。”** 嵌入式库接口明确不支持，拒绝由 `Database` 默认实现发出；远端则调用 HTTP 接口。此限制针对属性图操作，与其他本地查询能力分开判断。
- **“创建成功就意味着指定源行都存在或从此永不改变。”** 登记确认的是服务接受图定义、解析其对象和属性，不是把所有源键值逐一做外键核验。源数据后来越界、自引用或字段演化，查询须以实际数据与引擎规则为准；客户端不会缓存旧行阻止这些变化。

## 源码落点

- `rust/lancedb/src/graph.rs`：`PropertyGraphDefinition`、`NodeTable`、`EdgeTable`、`Endpoint`、`EndpointReference`、`PropertyGraphDescription`，JSON 形状及本地拒绝对照测试。
- `rust/lancedb/src/connection.rs`：`create_property_graph`、`describe_property_graph`、`drop_property_graph`、`list_property_graphs` 对图对象的入口和 SQL 查询说明。
- `rust/lancedb/src/remote/db.rs`：`build_property_graph_identifier`、创建/描述的 POST、删除状态及分页列表。
- `rust/lancedb/src/remote/db.rs`：`test_create_property_graph_posts_the_definition_and_returns_the_resolved_one`，验证 HTTP 定义发送和服务返回解析。

## 参考

- [LanceDB 属性图定义与描述结构](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/graph.rs)：节点、边、端点及 JSON 编解码。
- [LanceDB 连接对象：属性图入口](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/connection.rs)：创建图定义、查询说明和删除。
- [LanceDB 远端图管理请求](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/remote/db.rs)：创建、描述、列表与异步删除。

## 与主核 / AI 的关系

模型进行检索、证据归纳前，可以把文档、段落、作者或引用关系登记成节点和边表，让 SQL 图查询按明确关系取回来源。但图中边是否代表真关系、是否据源删除或重连要在元数据和查询版本里受限；图查询不是向量集合的索引，也不会自动把推测关系变成检索结果，生成文本中的关联仍需按实际查询结果核对。


---
project: lancedb
feature: logical-view-definition-only
title: "只保存定义的视图：读取时规划源表，不自动刷新或持有行"
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/view.rs
    symbols: [ViewDescription]
  - path: rust/lancedb/src/connection.rs
    symbols: [Connection, create_view, describe_view, list_views, drop_view_async, CreateViewBuilder]
  - path: rust/lancedb/src/connection/create_view.rs
    symbols: [CreateViewBuilder, exist_ok, execute]
  - path: rust/lancedb/src/remote/sql/view.rs
    symbols: [ViewDefinition, view_definition, created_view_definition, SqlClient, create_view, describe_view, list_views]
  - path: rust/lancedb/src/remote/db.rs
    symbols: [RemoteDatabase, create_view, describe_view, drop_view_async, list_views]
  - path: rust/lancedb/src/utils/mod.rs
    symbols: [validate_view_name, validate_view_reference, validate_namespace, MAX_VIEW_NAME_CHARS, MAX_NAMESPACE_COMPONENTS]
  - path: rust/lancedb/src/remote/sql_test.rs
    symbols: [view_create_and_describe_return_metadata_through_sql]
---

# 只保存定义的视图

## 先讲个场景

分析团队在文档库上定义 `live_docs`：从原始文档表只选出已发布正文，并预先定义拼接后的摘要字段。业务通常希望读完就能看到刚上传的记录，而不是等调度任务再刷新这份派生表。这也和上一类物化视图相反：后者保存已经求出的值，前者只存「该怎么求」，每次打开按当时的数据规划。团队会为它命名、设命名空间，还会查自己的定义有没有被继承的错误默认数据库或命名空间改变。

只读 SQL 视图时可能先入为主地认为它是一张表，能写入或像物化表一样在后台更新。这个实现明确不持有它的物化行：没有后续刷新步骤，取得视图描述的接口也不是打开可写表的入口。源列被删、定义引用一张不存在的表或跨数据库引用权限缺失，问题可能到真正读取时才暴露。以下分析远程定义生命周期，并标明嵌入库当前不支持此组操作的源码边界。

## 一句话职责

`Connection::create_view` 将定义 SQL 连同解析结果的 schema 存入目录，`ViewDescription` 记录规则、解析默认位置及创建时的 schema；真正的读取通过 SQL 按名规划，不产出持续保存行的 `Table`。`describe_view` 查的是确认后定义与已记录 schema，不重新执行源读取。

## 机制是什么

### 定义、结果和源码是不同的对象

<figure class="wiki-viz" data-viz="lancedb-g71-logical-view-relations" data-kind="graph-relate" data-title="命名视图只引用源表定义；SQL 读取时才算出本次行"></figure>

`view.rs` 描述的是「数据库保存的命名查询，每次读时规划」。定义不是当前源的副本，也不是一个缓存的查询快照。物化视图有物化行和刷新；这里查定义只是查目录中的命名语句与 schema，通过 SQL 读取才会产生查询结果。这两个层不能把「看了 schema」误记为「已经验证数据可读」。

`Connection::create_view` 在远程实现里通过查询通道发送 `CREATE VIEW`，等待对象作业终态后解析返回的定义和 schema。入口本身可以先用 `create_view` 描述一个视图，并不要求先打开一个普通的 LanceDB `Table`。源码模块的注释还明确没有指向真实行的 `open_view` 普通表句柄；视图不是可任意使用常规行写入功能的表别名。若源名拼写正确而在数据层有过滤/派生规则，输出 shape 是在创建时被首次解析，行结果留待每读求出。

### 同名存在时是拒绝还是忽略

<figure class="wiki-viz" data-viz="lancedb-g71-logical-view-create-flow" data-kind="flow-chart" data-title="创建或已存在：保留定义、报错或禁止嵌入库操作的不同分支"></figure>

`CreateViewBuilder` 默认 `exist_ok: false`。同名对象存在时调用方要收到错误；只有 `exist_ok(true)` 才在远端发 `CREATE VIEW IF NOT EXISTS`，该操作返回既有定义和 schema 而不替换。换定义需要先把旧名删掉再创建，顺序执行各自授权；名称被占时不会悄悄改原语句。嵌入库在这一组 `Database` 操作上返回 `NotSupported`，不是老客户端也能凭函数签名假定本地保证。

定义解析可能立即拒绝：对远程创建一旦服务返回无法解码的 metadata，就要报告，而不是当成 schema 为空。创建成功返回 `ViewDescription` 是对这次记录的解析，`describe_view` 再经 `DESCRIBE VIEW` 回查指定名称。创建的返回 schema 是创建当时的输出合同，此接口不会在你后来改表后自动更新描述。真正读 SQL 查询时重新规划，新字段可能产生新的解析结果或者失败，本接口并不在描述里提供一条自动保持更新的事实表。

### 默认解析位置属于查询定义

未限定的表名不能只看读者连接了哪个数据库或当前在哪个命名空间。`ViewDescription.default_database: String` 和 `default_namespace_path: Vec<String>` 保存定义时的名字上下文。视图在另一个位置被访问时仍读定义所指的数据，不会被读者的 session 换掉对象；引用问题时把路径比较清楚，而不是猜同名表。已限定名称的数据库/命名空间也保存在源语句中，此处默认项是针对未限定名的解析规则。

建立描述时先恢复 Arrow schema 对象，再读它 metadata 内的两个 defaults 字符串。注意这个默认上下文存在于返回的 Arrow schema 的 metadata 内，**不是视图自己行中的本字段恰好回填了值**。丢失 metadata 文档就使定义无法还原默认位置，不能自己用查看视图名称的临时命名空间补上。它没有保存永久的额外源行版本；查询时按当前可读的表和权限解析。

### 没有自动刷新与持续物化行

<figure class="wiki-viz" data-viz="lancedb-g71-logical-view-read-diff" data-kind="state-diff" data-title="同一命名查询遇到源变化与元数据变化的不同边界"></figure>

本模块不定义刷新调用，也不产生一份独立保存的物化行。`drop_view` 的注释把视图定义为不持有自己行的对象：删除定义不会删到它的表。完成时先确认目录登记已移除，物理存储的清理是另外的过程。`drop_view_async` 返回 SQL 查询作业，提交成功不代表该作业已经完成，也不能把其等待取消理解成一个在途读取会自动回滚。不同源表的后续更新继续保留，只需要业务按新源重新执行读 SQL。

普通表描述时缓存的字段不能用来证明当前每一行的内容相同。视图的表定义是名称与源对象关系；对源在多个表、嵌套对象或跨数据库的复杂引用时，逐个从对应连接/命名空间取得实际权限。源读完后当前结果按 SQL 引擎的计划产出，是否能够采用过滤下推、统计或并行执行是时点相关的优化，不是缓存行。本页不引入某个额外的本地 SQL 解析或改写内核。

### 连续性验证：schema、默认与源可以分离

源码的 remote SQL 测试给 `view_create_and_describe_return_metadata_through_sql` 一份含 `name` 与默认数据库、命名空间的 schema JSON。`create_view` 先带若存在选项发送创建查询，`describe_view` 收到权威的单行描述，再比较创建和描述的 `ViewDescription`。测试里第二次 `create_view(...).exist_ok(true)` 的语句有不同的替换投影，返回却依旧与首次描述的原文、输出 schema 一致。这不是在验证同名视图会被覆盖，恰好相反：不能返回「忽略」成功后误把新查询或新 schema 写回。

## 数据结构长什么样

### 对外描述有哪些字段

`ViewDescription` 包含 `name`（视图在所属范围内的名字）、`namespace_path`（路径）、`query`（数据库存储的来源 SQL）、`default_database`（未限定名的数据库上下文）、`default_namespace_path`（同目标的命名空间路径）、`schema: SchemaRef`（创建时解析出来的列和类型）。这些字段分别回答「叫谁」「放在哪里」「查询是什么」「从哪里解析」「当时的形状是什么」。它保护的是名称、解析规则和输出形状；真正返回源数据要在随后执行 SQL 查询时产生。

名字对后续操作的表述要与 `ViewDescription` 一致。`default_namespace_path` 数组保存拆分后的路径，在解析默认字符串时 `$` 是段分隔符，而字面 `public` 单独视为空根路径。若 API 没有传到 namespace，就不能用读取者自己的默认设置补上。源句中的已限定名继续保留在 `query`，由所选数据库 SQL 引擎按定义解析，客户端只记录、不重写成另一种方言。

### 远端元数据往返

<figure class="wiki-viz" data-viz="lancedb-g71-logical-view-metadata" data-kind="struct-layout" data-title="描述视图：服务返回的定义与 Arrow schema 转换为公开描述"></figure>

远端 `ViewDefinition` 私有结构包含 `name: String`、`namespace: Vec<String>`、`query: String`、`default_database: String`、`default_namespace: Vec<String>`、`schema: JsonArrowSchema`。`into_description` 将 JSON Arrow schema 转为 Arrow `SchemaRef`，收集为 `ViewDescription`。对创建响应，`created_view_definition` 把批内 name/query/schema 三个对应列读到字符串或 JSON，必为一行；否则报错，不尝试取第一行就能创建。创建和描述都通过这个对象定义或描述转换路径，所以返回结构是同一事实来源。

读取描述时，私有 `ViewMetadata` 仅承接名称、来源 SQL、JSON schema，独立于描述字段的默认词。`view_definition` 将名称信息重新放进描述，并从 schema metadata 取 `lancedb::view::default_db` 和 `lancedb::view::default_namespace`。前者缺了即有错；后者会按 `$` 分开各段，字面 `public` 映射到空路径。这是定义编码使用的路径分隔约定，不是定义一条要访问的物理路径。它不是由本地目录自动猜出来的，不能在读描述时用本进程的命名空间重新补齐。已有 `namespace` 参数原样作为查询目标的视图目录路径回填到 `namespace_path`。这些转换都被实际测试用的 metadata JSON 约束。

### 名称与访问范围

`validate_view_reference` 先对 `namespace_path` 和 `name` 做校验，再调服务。`validate_namespace` 限制最多十个组件，单个组件长度和允许字符走共同校验器；字段名约束与表中其它对象分开，视图名上限为一百二十八个字符。名称不能因为能放进 SQL 就被视作安全标识：远程构造 `CREATE VIEW` 时以 SQL 标识符引用名称，发送的描述查询、删除语句也依该路径校验。结构化查询上下文提供默认命名空间，不能将用户传进来的路径直接拼作 SQL 片段。视图名中非法字符、为空路径组件或名称超限会在相应调用处拒绝。

## 怎么实现的

### 外层入口统一，底层实现有边界

`Connection::create_view` 收集连接内部实现、名称、SQL 和命名空间，生成 `CreateViewBuilder`。Builder 的 `execute` 先再做名称引用检查，再调用数据库实现的 `create_view`。`IntoFuture` 实际将 `execute` 异步化；调用方写 `.await` 或 `.execute().await` 是这条实现路径的表现。布尔选项被带入数据库实现，默认绝不替换同名已存在对象。

`Connection::describe_view` 先校验引用，再查询内部实现。远端 `RemoteDatabase` 在 `create_view` 直接转入其 SQL client，其他独立列举、读取和删除也有对应入口。嵌入数据库中 `create_view`、`describe_view`、`drop_view`、`drop_view_async`、`list_views` 都在 `Database` 默认实现上返回 `NotSupported`，这些不是格式警告后自动退化成某个本地副本。不能为了验证本页而凭这句话声称所有后端都不支持；远端 SQL 才是可读通的这一套。

### 查询通道如何创建

`SqlClient::create_view` 先把 `if_not_exists` 拼在语法关键字上：`exist_ok` 才是 `IF NOT EXISTS`，不是设置一个数据库选项。此 SQL 发送 `ExecuteQueryRequest`，携带目标 namespace 作为默认上下文，不含自定义查参数。`object_job` 接收结果批，再提取三列必须各为一行的定义；换错误 schema 或无返回值都不能当普通空视图。作业只完成创建与元数据解析后转换描述，它不物化视图的每次读。该处的引用 `quote_identifier` 处理名称语法，校验发生在之前，不能把这两层替代。

### 读描述如何形成默认上下文

描述远端走 `DESCRIBE VIEW <名称> FORMAT JSON`，`object_job` 的函数处理服务返回。`description(batches)` 转换为描述轴向的一行对象；`view_definition` 将 `ViewMetadata` 的 schema JSON 转为 schema 对象，默认元数据才可用。若缺默认数据库或命名空间，以缺字段的 `Error::Runtime` 明确失败；不能因 `describe_view` 不返回源数据而忽略这种定义问题。案例响应里的 `lancedb::view::default_db=db` 与 `lancedb::view::default_namespace=team` 对应最终可比较的默认值，实际远端返回包含更多其他 metadata 的情况应交给 schema 对象保留，不在这段额外丢弃。

### 为什么创建和描述在测试里相同

Mock SQL 服务对创建返回 name、query、schema 三个结果列；描述则走单独的 JSON 响应。同名且传入不同替换投影的 `exist_ok(true)` 创建，预期仍得到既有元数据。测试里服务 mock 对后两种情况直接给相应响应，以隔离客户端接线，并不由客户端自己忽略本地请求；调用者仍需确认服务端的 `IF NOT EXISTS` 语义。断言记录三条语句依次为创建、带该选项的创建、描述，并核验名称、类型、namespace 与回读的原始 SQL 未变。客户端负责校验和转换；不能把名字相同就认为定义已经被替换。

### 取列表与删除分别建模

`list_views` 的返回是名单流，定义通过 `describe_view` 独立读取。`list_views(&namespace_path, options)` 先验证 namespace 再转给数据库；请求由此调用列举实现，实际远端 SQL 客户端会通过服务列名并分分页。它不把名单中的每个字符串当完整定义，也不要求本地创建某个 Table 才可列举。分页遇到错误应终止列举，不能拿已收到页当作定义全集；若名字拼错，在查询名字里找定义是错误的定位方式。

`drop_view_async` 构造 `DROP VIEW` 并交给查询作业通道，原来引用的源数据表保留。`drop_view` 会等待作业确认目录移除；异步调用态可能已受理却尚未结束，不能由调用返回推断目录不可见。如果取消的是作业等待，并不自动回滚服务端已经执行的操作。完成目录移除与物理清理是不同阶段，视图定义无须成为这些存储块的保留版本才继续存在。

### 从定义到读时求值

每次 SQL 使用这个名称时，由远端 SQL 服务解释语句及其所在命名空间。`ViewDescription.query` 记录给客户端用于展示或核查的文本，`default_namespace_path` 是未限定标识符的解释上下文；读端执行引擎是否选择取旧行、以何种计划取当前行，由其到执行时间的数据源状态决定。此库没有另写一个每次必须按当前客户端默认库重新解析的循环，也不能保证重查快照揭示正在并发的写入事务。

## 一次操作里数据怎么变

以下是远程逻辑视图的职责推演，不以本机 `NotSupported` 的场景假称已执行。目录中原有未保存结果行的 `live_docs`，源 `docs` 的读取结果在开始时是两行合格文档：`a`、`b`。第一次查询 `live_docs` 可以返回这两行；源后续更新为一条有效新文件 `c`、移除 `b` 的合格条件，目录的视图 `query`、schema 与名字不需要有对应版本写入。第二次读取按更新后的源求值，于是可能两行换为一个行；这表示的查询更新，不是后台把一个物化行版本替换掉。两查询都只在各自执行产生结果。

若同一期间另一种事件改变目录，例如创建时重名但 `exist_ok(true)`，服务返回原定义，即使传入的 SQL 想选取不同列。客户端解析描述时得到原来 schema，无法把调用时的新参数当成生效状态。此时无法以同名假设新视图已经存在；改名、先删除再创建，或者换用的源说明与查询路径，都需要操作者的明确动作与权限。源难点在这里没有自动刷新助手。

如源移除 `b` 选择依赖的列，目录已存 schema 还可能仍有一行旧输出字段，下次读取计划若无法解析会报错，描述仍能返回已记录字段。其他错误如权限不足、源表达失败也是真正的读取问题。此外，执行 `SELECT 1` 成功只能说明读者连接及这条常量表达式可以工作，不会验证逻辑视图里的表名和字段。要确认视图可读，应在对应命名空间按视图名运行业务查询；需要固定结果作证据时，还应记录同一个读出的批次或版本。不应该用姓名或目录项是否存在代替查询成功。

若被 `drop_view` 删掉，名称将不再被目录解析；原数据表仍可单独查询，原来视图的结果不作为行保留。若源源被删，不能期待依赖它的名字自动消失并释放读者对视图的访问。若只删视图的生产消费者一方，物理回收或已取出的结果客户端持有与否不由这次目录删除决定。

## 关键取舍

- **每次动态求值，换及时反映源。** 没有持久化结果可当缓存快照，读性能受实际查询、调度与源规模影响；不需要控制刷新，也不是刷新结果可追查。需要某一行集固定必须用物化或查询生命周期，由业务决定保留。
- **创建时验证 schema，换一致性命名合同。** 初始规划和默认库/命名空间记录有助于后续使用，但不会承诺所有未来源变化都保持同 schema。源一步步演化，允许视图可读结果随源变；要稳定结构，就要用检验或重建规则。
- **拒绝方式分判，换可预测授权。** 同名创建默认失败，`exist_ok` 不替换旧定义；删除只是对象目录变化。清单和描述读目录可以分次查询，跨调用看到的变化需要接受并重新确认。

## 边界与常见误解

- **“普通视图有行并会在后台刷新。”** 本实现是只存定义，读取由当前源规划；物化视图才存行。不要调用未声明的 `open_view` 或刷新入口访问它的结果，公开 Rust 接口是为描述、列举和删除而设，针对源数据查询可用 SQL。
- **“`exist_ok(true)` 会先查定义是否还能匹配，匹配失败退回新建。”** 它只是对重名创建选择不报错、不替换，保留旧定义原样；服务返回的是旧定义。把旧服务同名结构当管理版本的话更难发现；错误或后来 schema 改变了，应用仍需查实际描述。
- **“描述的默认库就是连接当前库。”** 保存的是创建时解析未限定名的定义上下文，查看者位置或当前 session 的默认路径不能覆盖它。删定义不改源表；描述的 schema 也不等于那一刻缓存的数据或当前所有源结果。
- **“本地有 `create_view` 函数就意味着和远端相同能力。”** 远端有查询能力和对象权限要求，本仓库嵌入实现该操作明确拒绝。生成的客户端绑定、数据库实现、SQL 服务能力和运行环境分别判断，不能从文档签名推断每种部署都可用。

## 源码落点

- `rust/lancedb/src/view.rs`：`ViewDescription` 的字段、只保存定义与读取时规划的模块契约。
- `rust/lancedb/src/connection.rs`：`create_view`、`describe_view`、`list_views`、`drop_view_async`；`connection/create_view.rs`：`CreateViewBuilder`、`exist_ok` 和异步执行。
- `rust/lancedb/src/remote/sql/view.rs`：`SqlClient::create_view`、`created_view_definition`、`view_definition`、`describe_view`；`remote/db.rs`：远端调用。
- `rust/lancedb/src/utils/mod.rs`：`validate_view_name`、`validate_view_reference`、`validate_namespace`。
- `rust/lancedb/src/remote/sql_test.rs`：`view_create_and_describe_return_metadata_through_sql` 的对象定义和创建描述回读。

## 参考

- [LanceDB 视图模块源码](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/view.rs)：保存定义的定义和 `ViewDescription` 字段。
- [LanceDB 视图 SQL 客户端](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/remote/sql/view.rs)：创建、描述与命名默认路径。
- [LanceDB 视图创建连接入口](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/connection.rs)：视图生命周期、删除与目录查询。

## 与主核 / AI 的关系

对实时抽取或 AI 增强来说，逻辑视图可在读取时对当前表做受服务支持的投影与选择，而不重复保存一份向量或摘要。它不保证每次模型上下文调用时服务恰好选到同一快照，也不保证与查询同生命周期内的源写入一致；应用应另取同一查询的结果数据用于需要的版本校验。它是对数据定义的组织方式，不等价于重新训练、嵌入更新或任意地物化结果的责任。


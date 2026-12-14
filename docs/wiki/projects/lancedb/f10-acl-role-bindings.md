---
project: lancedb
feature: acl-role-bindings
title: ACL 授权与角色绑定：一条三元组如何决定谁能读哪张表
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/authz/api.rs
    symbols: [AccessControlEntry, AccessControlEntryRequest, RoleBinding, RoleBindingRequest, Authorization, PrincipalInfo, GroupInfo]
  - path: rust/lancedb/src/authz/object.rs
    symbols: [Object, NamespacePath, DatabaseObject, NamespaceObject, TableObject]
  - path: rust/lancedb/src/authz/privilege.rs
    symbols: [Privilege, valid_for_system, valid_for_database, valid_for_namespace, valid_for_table, is_write]
  - path: rust/lancedb/src/authz/subject.rs
    symbols: [Subject, SubjectKind, validate_principal, validate_role_member, from_canonical]
  - path: rust/lancedb/src/remote/authz.rs
    symbols: [RemoteAuthorization, post, read]
  - path: python/python/lancedb/authz.py
    symbols: [AsyncAuthorization, Authorization, Subject, Object, Privilege, _pages]
---

# ACL 授权与角色绑定：一条三元组如何决定谁能读哪张表

## 先讲个场景

一个数据分析平台把 LanceDB 企业版当作后端，里面有十几个数据库、上百张表。新来的分析师需要读 `analytics` 库里 `public` 命名空间下的 `events` 表，但不能改、更不能删；实习生要能往 `staging` 库建表，但不能碰生产库；运维要能看谁被授了什么权。如果每类人都在每个表上手工配置，很快就会变成一张无法维护的授权网——有人离职了忘撤权，有人转岗留下了本不该有的写权限。

LanceDB 的授权面把这件事拆成两层。第一层是细粒度的 ACL：一条授权就是「哪个主体、在哪个对象上、有什么权限」的三元组，比如「主体 `r:reader` 在 `table:analytics/public$events` 上有 `SELECT`」。第二层是角色绑定：先把 `SELECT` 这样的权限授予一个角色，再把角色绑到主体或组上，主体就通过角色继承到权限。要查「这个人到底能做什么」时，不必逐条翻 ACL，而是先解析出他的规范身份，再找出他直接持有的角色和通过组继承的角色，最后展开成权限集合。

这里有一条特别重要的边界：名字解析与权限判定都在服务端完成。客户端发上去的是选择器——`P:张三` 这样的名字、`G:Engineering` 这样的组名、或者 `a:` 开头的 API key 选择器；是服务端把它们解析成规范 ID、判断名字是否歧义、决定最终给不给权限。客户端只负责把请求拼成合法形态、对本地能判的错提前判掉。这样设计的好处是身份提供者的变化不需要客户端发版，代价是很多错误只有请求打过去才会浮现。

Lance 内核是 git 依赖不在本仓，这一页只写到授权请求结构、客户端校验与 REST 交接处，不编造服务端如何存储 ACL、如何缓存判定结果，也不碰量化、IVF、HNSW 内核。

<figure class="wiki-viz" data-viz="lancedb-acl-entry-layout" data-kind="struct-layout" data-title="授权条目的对象、主体、权限三元组布局：一条授权只表达谁在什么对象上有什么权限"></figure>

## 一句话职责

`authz` 模块把「主体—对象—权限」三元组与「主体—角色」绑定建模成可序列化请求，由 `RemoteAuthorization` 送到服务端的 `/admin/authz/*` 路由；客户端负责选择器形态校验、分页遍历与敏感值不落日志，名字解析与权限判定交给服务端。

## 机制是什么

授权能力通过一个 catalog 拿到，`Authorization` trait 定义了八个动作：列举 ACL、增删 ACL、列举与增删角色绑定、查询主体、查询组。这些动作与数据库选择无关，是部署级的（deployment-wide）。Rust 侧的实现 `RemoteAuthorization` 把每个动作映射成一次 POST 到 `/admin/authz/{route}`，Python 侧 `AsyncAuthorization` 用 `_lancedb.AuthorizationClient` 发请求，同步 `Authorization` 再把异步迭代包一层 `LOOP.run`。三层形态不同，语义一致。

先看三个基本类型。`Subject` 是一个不可变选择器，有六种已知形态：规范主体 ID 用 `p:` 前缀，身份提供者的主体名用 `P:`，组 ID 用 `g:`，组名用 `G:`，LanceDB 自己管理的角色用 `r:`，API key 选择器用 `a:`。前缀是有意义的：ID 稳定，名字必须在服务端无歧义地解析；`a:` 选的是「持有这个 key 的主体」，而不是「发起请求的调用者」。第七种 `Unknown` 保留新服务端发来的未知规范串，可以原样传回去。对象侧 `Object` 是一个枚举，含数据库、命名空间、表、视图、密钥、函数、存储集成等变体，字符串形态如 `table:tenant/db:public$events`；名字里的分隔符由构造器负责转义，调用方不该自己拼。权限侧 `Privilege` 有十五个已知变体，也保留未知名字；每个权限带一组 `valid_for_*` 方法，标明它能挂在哪些对象类型上。

授权的三元组落在 `AccessControlEntryRequest`：主体、对象、权限各一个字段。返回给调用方的 `AccessControlEntry` 里主体已经是规范形态（用 `Subject::deserialize_canonical` 解析），并附一个可选的显示名。角色绑定则是 `RoleBindingRequest`：主体加角色名；返回的 `RoleBinding` 同样是规范主体加角色名。注意角色不能嵌套——`RoleBindingRequest::new` 与 `validate` 都调用 `validate_role_member`，一旦主体是 `Role` 就拒绝，错误消息明确写着「角色不能成为其他角色的成员」。

权限与角色的区别是理解这套 API 的关键。ACL 是「直接给某主体在某对象上一条权限」，写操作需要对象上的 `OWNERSHIP`；角色绑定是「给某主体一个角色」，写操作需要系统上的 `OPERATE`，而且是幂等的。组成员关系来自身份提供者，只读：API 只能读（`get_group` 返回组成员与直接角色），不能写。一个主体最终的有效角色既包括直接绑给它的，也包括通过组继承的——`get_principal` 返回的 `PrincipalInfo` 同时给出组列表与有效角色列表，而 `get_group` 返回的 `GroupInfo` 给出成员列表与直接角色列表。这就是「组只读不写」的来处：组由外部身份系统维护，LanceDB 只消费它的成员关系。

<figure class="wiki-viz" data-viz="lancedb-acl-privilege-matrix" data-kind="matrix-grid" data-title="对象类型与可授予权限的对应矩阵：库、表、命名空间允许的权限集合各不相同"></figure>

## 数据结构长什么样

这一层的数据可以分成四组：选择器（`Subject` / `Object`）、权限（`Privilege`）、授权条目与绑定（`AccessControlEntry` / `RoleBinding`）、以及身份查询结果（`PrincipalInfo` / `GroupInfo`）。它们共同的原则是「请求里能含秘密，表示里必须脱敏」。

### Subject：带前缀的选择器

| 前缀 | 种类 | 含义 |
|---|---|---|
| `p:` | `PrincipalId` | 身份提供者的规范主体 ID，稳定 |
| `P:` | `PrincipalName` | 主体名，服务端须无歧义解析 |
| `g:` | `GroupId` | 规范组 ID |
| `G:` | `GroupName` | 组名，服务端须无歧义解析 |
| `r:` | `Role` | LanceDB 管理的角色名，不带前缀传入 |
| `a:` | `PrincipalApiKey` | 持有该 key 的主体 |
| 无已知前缀 | `Unknown` | 未知规范串，原样保留与回传 |

`Subject` 的 `Debug` 与 `Display` 实现会对 API key 显示 `<redacted>`，而 `to_wire` 与序列化会原样输出密钥以便传输——源码刻意标注这两者不能记日志。`from_canonical` 只接受 `PrincipalId`、`GroupId`、`Role` 与 `Unknown`，拒绝名字选择器和密钥选择器，所以服务端返回的规范主体不会把秘密带回来。三个校验方法各管一件事：`validate_principal` 接受三种主体选择器，`validate_group` 接受两种组选择器，`validate_role_member` 只拒绝 `Role` 本身。

### Object：用构造器而不是拼字符串

`Object` 枚举列出数据库、命名空间、表等变体，对应的 `DatabaseObject` / `NamespaceObject` / `TableObject` 各自带数据库名与命名空间路径。命名空间路径 `NamespacePath` 有显式规则：`new(vec![])` 得到默认路径，`from_component` 取单个组件，以 `public` 开头就不能有多段，段内字符只限字母数字、点、短横线、下划线。构造器与 `Display` / `Deserialize` 保证 `tenant/db:public$events` 这种字符串能被正确切开，测试里专门验证了 `table:db:ns` 这样的错误写法会被拒绝。因此用户侧应优先用 `Object::table(...)`、`Object::database(...)` 这类构造器，而不是自己拼字面量。

### Privilege：十五个已知权限与一个未知兜底

`Privilege` 的已知变体按声明顺序编号为 0 到 14：`Ownership`、`Usage`、`Select`、`Insert`、`Update`、`Delete`、`CreateDatabase`、`CreateNamespace`、`CreateTable`、`CreateMaterializedView`、`CreateView`、`CreateSecret`、`CreateFunction`、`Operate`、`CreateStorageIntegration`。数字别名 `PRIVILEGE0` 到 `PRIVILEGE14` 解析到对应权限，未分配的号码保留为 `Unknown`，含义由服务端决定。`is_write` 把 `Usage`、`Select`、`Operate` 判为读，其余（含未知）保守判为写。每个 `valid_for_*` 方法给出一个对象类型上的许可集合：`valid_for_table` 只认 `Ownership` / `Select` / `Insert` / `Update` / `Delete` / `Unknown`，所以「在表上建索引」这种权限根本不在可授予范围里；`valid_for_namespace` 则认各种 `Create*`，这就是为什么创建表与创建密钥的权限要挂在命名空间上而不是表上。

### 授权条目与身份视图

`AccessControlEntryRequest` 是写入形态，主体可以是 ID、名字或 API key；`AccessControlEntry` 是列举返回的形态，主体已规范并附显示名。`ListAccessControlEntriesRequest` 可按对象与主体过滤，也带 `continuation_token` 与 `max_results`；`max_results` 数的是「存储的主体/对象对」，不是展开后的权限条目，服务端上限 100。角色绑定一侧有 `RoleBindingRequest` 与 `RoleBinding`，`ListRoleBindingsRequest` 可按主体与角色过滤，同样分页且不展开组成员关系。`PrincipalInfo` 带主体 ID、可选名字、组列表与有效角色；`GroupInfo` 带组 ID、可选名字、成员列表与直接角色。这两个结构都不含任何凭据。

<figure class="wiki-viz" data-viz="lancedb-acl-decision-trace" data-kind="trace-path" data-title="一次权限判定从主体解析到权限展开的轨迹：先规范身份，再匹配角色，最后展开权限"></figure>

## 怎么实现的

### 第一步：拿到授权面

Rust 侧从 catalog 拿到 `authz()`，它返回一个 `Arc<dyn Authorization>`；`RemoteAuthorization` 由远端数据库构造，持有 REST 客户端。Python 侧从 `Catalog.authz` 拿到 `AsyncAuthorization` 或同步包装。这一切与当前选中的数据库无关，因为授权是部署级的：角色绑定、主体查询都作用于整个部署，而不是某座库。

### 第二步：本地校验先于网络

所有写请求都先在本地校验形态。`RoleBindingRequest::new` 与 `validate` 拒绝角色作为成员；`GetPrincipalRequest::validate` 要求主体选择器是三种主体之一；`GetGroupRequest::validate` 要求组选择器是两种组之一；`ListRoleBindingsRequest::validate` 则检查过滤用的主体是否合法。这些校验在服务端的 `RemoteAuthorization` 里还会再做一次——它的注释明确说，结构对象可能带着非法名字构造出来，所以先序列化成 JSON，把校验错误留在本地。

### 第三步：序列化发往固定路由

`RemoteAuthorization::post` 把请求序列化成 JSON，POST 到 `/admin/authz/{route}`。八个动作对应八条路由：`acl/list`、`acl/add`、`acl/delete`、`role_binding/list`、`role_binding/add`、`role_binding/delete`、`principal`、`group`。读取动作通过 `read` 再解析 JSON 成目标类型。这里有一条安全纪律写在注释里：每个主体选择器都可能含秘密，所以请求体绝不记日志，并且歧义响应之后绝不重放 ACL 变更——`send_suppressing_body` 正是为这一点服务的。

### 第四步：写 ACL 的权限与冲突语义

`add_acl` 需要对象上的 `OWNERSHIP`，重复授予返回 HTTP 409；授予 `OWNERSHIP` 会把所有权从原持有者转走。`delete_acl` 同样需要 `OWNERSHIP`，撤销不存在的授予返回 HTTP 404，而 `OWNERSHIP` 本身不能被删除。这些是服务端错误，客户端原样保留状态码与请求 ID，不做本地改写。`Authorization` trait 的注释还写明：ACL 写操作在歧义传输失败后不得重放——因为「可能已经成功」时重试会拿到 409，无法安全判断。

### 第五步：角色绑定是幂等的

`add_role_binding` 与 `delete_role_binding` 都需要系统上的 `OPERATE`，而且都是幂等的：重复绑定不报错，重复解绑也不报错。这与 ACL 写形成鲜明对比——ACL 的重复授予是 409，删除不存在的是 404。原因在于语义不同：ACL 是一条可数的授权记录，重复意味着冲突；角色绑定更像一个集合成员关系，设置与清除都是「确保状态」。accept 的主体必须是主体或组，角色不能嵌套，否则在 `validate_role_member` 就被挡下。

### 第六步：列表的分页与循环检测

Python 的 `_pages` 方法统一处理四种列表。每轮把 `max_results` 设为 `_PAGE_SIZE`（100）或剩余额度，发请求、逐条 yield；响应里的 `continuation_token` 若为空就结束，若与上一次相同则抛「repeated continuation token」错误。这个检测很关键：分页游标不前进意味着服务端或网络出了问题，否则调用方会陷在死循环里。`limit` 跨页累计，`limit=0` 不发请求，负数或非整数在本地就被 `_limit` 拒绝。列表不保证一致快照——迭代过程中数据可能变化，文档把这一点说得很清楚。

### 第七步：同步包装如何工作

`Authorization` 是 `AsyncAuthorization` 的同步外观。列表方法返回 `_sync_iter(...)`，它在一个生成器里反复调用 `LOOP.run(_next(iterator))`，捕获 `StopAsyncIteration` 结束，并在 `finally` 里 `LOOP.run(close())` 关闭异步迭代器。写方法直接 `LOOP.run` 对应协程。这样同一套语义既能在 async 代码里用，也能在普通脚本里用，代价是同步路径依赖一个后台事件循环 `LOOP`。

### 第八步：权限判定的分层轨迹

把一次「谁能读这张表」的判定拆开看：客户端先按选择器形态构造 `Subject`（比如 `P:张三`），服务端把它解析成规范 ID 并判定是否歧义；接着查这个主体直接持有的角色与通过组继承的角色——组由身份提供者维护，客户端只读不改；再把角色展开成权限集合；最后与对象上的 ACL 比对，`SELECT` 通过、`INSERT` 不通过。客户端不参与这四步中的任何一步判定，只负责把请求描述清楚。这就是「名字解析与判定由服务端负责」的完整含义：客户端看到的是结构与结果，不是规则本身。

以上八步就是一次授权从构造到判定的完整链路：本地校验形态、序列化上路、服务端解析名字、按权限集合判定、结果按规范身份返回。

## 一次操作里数据怎么变

下表把「授予读权」与「通过角色批量授权」两条路径拆开，看每一步里客户端、服务端与身份提供者各自发生了什么。

| 步 | 动作 | 客户端本地 | 服务端 | 身份提供者 |
|---|---|---|---|---|
| 0 | 构造选择器 | `Subject::principal_name` 生成 `P:` 前缀 | 未联系 | 未联系 |
| 1 | 构造对象 | `Object::table` 拼出 `table:db/ns$name` | 未联系 | 未联系 |
| 2 | `add_acl(SELECT)` | 本地校验，序列化后 POST | 查 `OWNERSHIP`，重复则 409 | 未联系 |
| 3 | `list_acls` | 按页请求，`limit` 累计 | 返回规范主体与权限条目 | 未联系 |
| 4 | `get_principal` | 本地校验主体选择器 | 解析名字，返回组与有效角色 | 提供组成员关系 |
| 5 | `add_role_binding` | 校验主体非角色，POST | 要求系统 `OPERATE`，幂等写入 | 未联系 |
| 6 | 主体下次请求 | 不再参与 | 解析身份→匹配角色→展开权限→比对 ACL | 组关系可能已更新 |
| 7 | `delete_acl` | 本地校验，POST | 要求 `OWNERSHIP`，缺失则 404 | 未联系 |

第 2 步与第 7 步说明 ACL 写是「有状态、不可重放」的：重复与缺失各自报错，歧义失败后不能重试。第 5 步说明角色绑定是「设状态、可重复」的：同一种操作做两次没有副作用。第 4 步是唯一会读到身份提供者的地方——组关系来自外部系统，LanceDB 只读取不修改。第 6 步把四层判定放在一起看：规范身份、角色匹配、权限展开、对象比对，全都发生在服务端，客户端只收到「允许或拒绝」的结果。

再看两种写操作在网络层的差异。`add_acl` 走 `acl/add` 路由，请求体序列化后立刻发出，服务端用对象上的 `OWNERSHIP` 把关；因为响应可能是歧义的（请求已到达但回包丢了），客户端在不确定时绝不重放——重放要么拿到 409，要么在所有权已转移的情况下造成误判。`add_role_binding` 走 `role_binding/add`，本地先过 `validate_role_member`，服务端要求系统 `OPERATE`，即便重放也只是把同一条绑定再设一次，结果不变。这两种「重试安全性」的差别不是实现细节，而是写进了 trait 注释的契约：调用方有权知道哪些动作可以安全地重试。

列表路径则完全是另一类行为。`list_acls` 与 `list_role_bindings` 都不会一次拿全，而是按 100 一页翻，翻到游标不再前进为止。每翻一页，服务端看到的都可能是变化后的数据，所以文档明确不承诺一致快照。调用方若需要「某一刻的完整授权表」，必须在应用层自己冻结；API 给的是「逐条、可提前停止、可检测游标异常」的流，而不是一个静态数组。

## 关键取舍

### 取舍一：细粒度 ACL 与角色绑定分管两层

好处是少量角色就能覆盖大量主体，同时又保留在具体对象上直接授一条权限的能力；代价是判定链变长——要同时看直接 ACL 与角色展开后的权限，排障时得多查一步。把「批量授权」与「对象特例」分开，是这套 API 最基本的组织原则。

### 取舍二：名字解析完全交给服务端

好处是身份提供者的变化不影响客户端，名字歧义有统一的判定处；代价是很多错误（不存在、歧义、未配置、不可用）只在请求打过去才浮现，客户端只能挡住形态错误。源码用 ID 与名字两套前缀把「稳定」与「需解析」显式区分开，就是把这条取舍写进了类型。

### 取舍三：敏感选择器不进日志、不重放写

好处是 `a:` 前缀的 API key 选择器不会因为一次调试日志泄露；代价是排障时请求体不可用，只能靠服务端返回的请求 ID 关联。对 ACL 变更不重放则牺牲了一点可用性，换来「歧义失败后不会造成重复授权」的确定性。

### 取舍四：权限有效性在本地用白名单方法判定

`valid_for_table` / `valid_for_namespace` 这些方法是纯本地的静态判断，好处是把「表上不能建库」这类错误挡在提交前；代价是方法集合必须与服务端保持一致，新增对象类型时客户端要跟着更新。未知权限被保守地当作对任何对象都合法、且一律算写，宁可多问服务端也不静默放行。

### 取舍五：组关系只读

好处是身份提供者保持唯一事实源，不会出现「LanceDB 里说你在组里、公司目录里说你不在」的分裂；代价是想临时给某人组权限必须去身份系统改，不能在数据库侧走捷径。`get_group` 只能读成员与直接角色，没有任何写组成员的方法。

## 边界与常见误解

**误解一：以为角色可以嵌套。** `RoleBindingRequest::new` 与 `validate` 都调用 `validate_role_member`，主体一旦是 `Role` 就拒绝，错误消息明确写着角色不能成为其他角色的成员。

**误解二：以为 ACL 写和角色绑定写都是幂等的。** 恰好相反：ACL 重复授予返回 409、撤销不存在的返回 404、所有权不能删除；只有角色绑定的增删是幂等的。

**误解三：以为客户端会解析 `P:张三` 这样的名字。** 客户端只构造与校验选择器形态，名字解析、歧义判定与权限判定都在服务端；ID 与名字的两套前缀正是为了区分「稳定」与「需解析」。

**误解四：以为可以在 LanceDB 里改组成员。** 组成员关系来自身份提供者，`get_group` 只读成员与直接角色，没有任何写组关系的方法；能写的是主体/组与角色之间的绑定。

**误解五：以为 `max_results` 数的是展开后的权限条目。** 它数的是存储的主体/对象对，一个对可能在响应里展开成多条 `AccessControlEntry`；服务端把上限压到 100。

**误解六：以为不同权限能挂到任何对象上。** `Privilege` 为每个对象类型提供 `valid_for_*` 白名单：`SELECT` 不能挂到数据库，`CREATE_TABLE` 不能挂到表；未知权限虽然对所有对象都返回合法，但一律被当作写权限保守处理。

**误解七：以为 API key 选择器会在日志里露出来。** `Subject` 的 `Debug` 与 `Display` 对它显示 `<redacted>`，只有 `to_wire` 与序列化原样输出以便传输；请求体本身也不记日志。

**误解八：以为分页列表是一致快照。** 文档明确说迭代不提供一致快照，数据可能在页与页之间变化；游标重复会被 `_pages` 主动检测并报错，避免死循环。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/lancedb/src/authz/api.rs` | `AccessControlEntry` | 规范主体、对象、权限的三元组 |
| `rust/lancedb/src/authz/api.rs` | `Authorization` | 八个部署级授权动作 |
| `rust/lancedb/src/authz/object.rs` | `Object` | 数据库/命名空间/表等对象枚举 |
| `rust/lancedb/src/authz/privilege.rs` | `Privilege` | 十五个已知权限与对象白名单 |
| `rust/lancedb/src/authz/subject.rs` | `Subject` | 带前缀选择器，敏感值脱敏 |
| `rust/lancedb/src/remote/authz.rs` | `RemoteAuthorization` | POST 到 `/admin/authz/*`，不记请求体 |
| `python/python/lancedb/authz.py` | `AsyncAuthorization` | 分页遍历与同步包装 |

## 参考

- [LanceDB 官方仓库](https://github.com/lancedb/lancedb)：`rust/lancedb/src/authz/` 与 `remote/authz.rs`，本页所有符号的出处。
- [LanceDB 文档：Authorization](https://docs.lancedb.com/)：部署级授权、角色与对象的用户侧说明。
- [NIST RBAC 标准](https://csrc.nist.gov/projects/role-based-access-control)：角色、权限与主体分离的通用模型背景。

## 与主核 / AI 的关系

主核里「选择器与规范身份分离」「敏感值不进日志」「外部事实源只读」三条纪律，在这一页都有对应物，给 agent 系统设计三条启示。

1. **用带前缀的选择器区分稳定 ID 与需解析的名字。** agent 的权限配置里，用户 ID、组名、角色名应当像 `p:` / `G:` / `r:` 一样一眼可分，避免把「需要服务端解析的显示名」误当成稳定标识持久化。
2. **幂等写与非幂等写要分开标记。** ACL 的重复授予是冲突、角色绑定的重复设置是无害的；给 agent 设计工具调用时，应让重试安全的动作与不安全的动作在接口上就可区分，而不是靠调用方记忆。
3. **组成员关系尊重外部事实源。** agent 的权限继承若来自企业目录，就只读不写；需要临时授权时走角色绑定而不是伪造组成员，避免两处事实源相互矛盾。

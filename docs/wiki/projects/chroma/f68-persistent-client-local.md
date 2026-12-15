---
project: chroma
feature: persistent-client-local
title: PersistentClient 本地嵌入式客户端：把 System 拉进本进程
page_type: feature
schema_version: 2
refs:
  - path: chromadb/__init__.py
    symbols: [PersistentClient, EphemeralClient, HttpClient, RustClient]
  - path: chromadb/api/client.py
    symbols: [Client, _require_http_conditional_transactions, close, _server]
  - path: chromadb/api/shared_system_client.py
    symbols: [SharedSystemClient, _create_system_if_not_exists, _get_identifier_from_settings, _release_system]
  - path: chromadb/config.py
    symbols: [System, Settings, instance, start]
  - path: chromadb/api/rust.py
    symbols: [RustBindingsAPI, get_tenant, get_database, heartbeat]
  - path: chromadb/api/models/Collection.py
    symbols: [Collection, add, query, get]
---

# PersistentClient 本地嵌入式客户端：把 System 拉进本进程

## 先讲个场景

你在笔记本上写一个 RAG 原型，还没有服务器，也不想为了调试先起一个 HTTP 服务再配端口。你只想 `import chromadb`，指定一个本地目录，拿到一个能 `create_collection`、`add`、`query` 的对象，然后把文档灌进去看效果。Chroma 给的答案就是 `chromadb.PersistentClient(path="./chroma_db")`：一行调用返回一个 `ClientAPI`，它的用法与远程 `HttpClient` 拿到的对象几乎一模一样——同样的 `Collection`、同样的 `add`/`query`/`get`、同样的 metadata 过滤。区别藏在里面：PersistentClient 没有走网络，它在**当前 Python 进程里**装配出一整套 System 组件图，底层用 Rust 绑定把数据写到 `persist_directory` 指向的目录，重启进程后再从同一目录恢复。

这里有一个必须先纠正的直觉：清单把 PersistentClient 描述成"把服务端进程拉起在本机进程里"。严格按源码看，并没有一个独立的服务端进程被启动——没有监听端口、没有 gRPC/HTTP server 被拉起、没有 axum 路由注册。真正被"拉起"的是一个 `chromadb.config.System` 对象：它按 `chroma_api_impl` 这个设置解析出具体的 `ServerAPI` 实现（默认是 `chromadb.api.rust.RustBindingsAPI`），实例化需要的组件，用依赖拓扑排序后逐个 `start()`。也就是说，本地模式与远程模式的差异被压缩进了一次"装配"：换实现只需要换 `Settings` 里的 `chroma_api_impl`，上层的 `Collection` 接口一个字都不用改。这正是这一页最值得讲清的事实——**共用接口不是靠继承同一份业务代码，而是靠同一份 `Client` 门面 + 可替换的 `ServerAPI` 实现**。

这一页要讲四件事：PersistentClient 这个构造函数到底改了哪些设置、`Client` 门面如何借 `SharedSystemClient` 管理共享的 System 生命周期、抽象类型 `ServerAPI` 怎么在 `System.instance` 里被解析成 Rust 实现，以及本地模式在能力上的硬边界（比如条件事务不可用）。三张图分别从参数取舍、指向关系与操作前后状态三个角度切入，帮读者把"看起来只是传了个 path"这件事拆开成可追踪的装配链。

## 一句话职责

`PersistentClient` 把 `Settings` 的 `persist_directory` 设为给定路径、`is_persistent` 置为真，再交给 `Client` 门面；门面通过 `SharedSystemClient` 复用或新建一台进程内 `System`，由 `System.instance(ServerAPI)` 按 `chroma_api_impl` 解析出本地实现，从而让调用方用与远程完全相同的 `Collection` 接口访问磁盘上的数据。

## 机制是什么

### 构造函数只是 settings 的一次改写

`PersistentClient` 定义在 `chromadb/__init__.py`，它本身不是类，而是一个返回 `ClientAPI` 的工厂函数。函数签名四个参数：`path` 默认 `"./chroma"`、`settings` 可选、`tenant` 与 `database` 默认取 `DEFAULT_TENANT`/`DEFAULT_DATABASE`。它做的核心动作只有两行：把 `settings.persist_directory` 设成 `str(path)`，把 `settings.is_persistent` 设成 `True`。随后把 `tenant`、`database` 强制转成字符串，最后 `return ClientCreator(tenant=..., database=..., settings=...)`。这里的 `ClientCreator` 是 `chromadb.api.client.Client` 在模块顶部的别名导入。也就是说，PersistentClient 没有自己的类层次，没有专属的方法表，它把一个普通 `Client` 用不同的 `Settings` 配置出来而已。理解这点，就理解了"本地与远程共用 Collection 接口"的第一层原因：它们返回的是同一个 `Client` 类型。

### 与三个兄弟工厂的对照

同一个文件里还有三个工厂可作为对照。`EphemeralClient` 只把 `is_persistent` 设为 `False`，不设持久化目录，于是 `SharedSystemClient` 给它的标识是字符串 `"ephemeral"`，数据只活在当前进程内存。`RustClient` 明确把 `chroma_api_impl` 设成 `chromadb.api.rust.RustBindingsAPI`，并按 `path is not None` 决定 `is_persistent`。`HttpClient` 则把 `chroma_api_impl` 设成 `chromadb.api.fastapi.FastAPI`，并校验 settings 里已有的 host/port 与参数冲突时抛 `ValueError`，避免两处配置打架。四个工厂最后**都**落到同一个 `ClientCreator`。PersistentClient 的特殊之处只在于：它不显式写 `chroma_api_impl`，于是沿用 `Settings` 的默认值 `chromadb.api.rust.RustBindingsAPI`；它也不设 host/port，因为它根本不走 HTTP。把这四个工厂并排看，"配置驱动实现替换"这条设计主线就非常清楚。

<figure class="wiki-viz" data-viz="chroma-pc-curve" data-kind="curve-plot" data-title="PersistentClient 的 path 与 is_persistent 两个旋钮在两个指标上的取舍"></figure>

### Client 门面：一切请求的单一入口

`chromadb.api.client.Client` 继承 `SharedSystemClient` 与 `ClientAPI`。它持有两个字段：`_server: ServerAPI` 是真正执行操作的后端，`_admin_client: AdminAPI` 用来校验租户与数据库是否存在。构造时先把 `tenant`/`database` 记到自身，然后 `self._server = self._system.instance(ServerAPI)` 取出后端，接着 `get_user_identity()` 拿身份、`maybe_set_tenant_and_database()` 把身份与用户传参合并，创建 `AdminClient.from_system(self._system)` 并调用 `_validate_tenant_database` 确认租户/库存在，最后提交一条 `ClientStartEvent` 遥测。所有业务方法——`list_collections`、`create_collection`、`_add`、`_query`、`_get`——都是把参数转发给 `self._server`，自己不做存储也不做计算。这就解释了网络细节为什么不外泄：`Client` 这层门面对本地实现与 HTTP 实现是同一份代码，差异全在 `_server` 指向谁。

## 怎么实现的

### 抽象类型解析：ServerAPI 怎么变成 RustBindingsAPI

`System.instance(type)` 是这套装配的关键。它先检查 `inspect.isabstract(type)`；`ServerAPI` 是抽象基类，于是用 `get_fqn(type)` 拿到全限定名，在 `_abstract_type_keys` 里查到对应设置键 `chroma_api_impl`，再用 `settings.require(key)` 取出具体实现的全限定名字符串，交给 `get_class(fqn, type)` 动态加载成类。随后按类做缓存：如果 `type not in self._instances`，就 `impl = type(self)` 实例化并放进字典；如果此时 System 已经在运行，还会立刻 `impl.start()`。对 PersistentClient 来说，`chroma_api_impl` 是默认的 `chromadb.api.rust.RustBindingsAPI`，于是 `_server` 最终是这个本地类，它内部持有 Rust 绑定，把记录写进 `persist_directory`。`HttpClient` 走同一条 `instance()` 路径，只是解析出的是 `FastAPI`，后者再用 `httpx.Client` 发网络请求。两条路在 `instance()` 处汇合，这是"换实现不改客户端代码"的技术核心。

### 引用计数：多个客户端如何共用一个 System

`SharedSystemClient` 用三个类变量管理共享资源：`_identifier_to_system` 把标识映射到 System、`_identifier_to_refcount` 记录引用数、`_refcount_lock` 保护并发。`__init__` 先用 `_get_identifier_from_settings` 算出标识——对于 Rust/Segment 实现，若 `is_persistent` 为真就用 `persist_directory` 当标识，否则用 `"ephemeral"`；对于 FastAPI/AsyncFastAPI 实现，则每次生成一个新的 `uuid4`，因为 HTTP 客户端的配置（如 auth token）各不相同、不能共享。算出标识后调 `_create_system_if_not_exists`：不存在就 `System(settings)`、装 `ProductTelemetryClient`、装 `ServerAPI`、`new_system.start()`；已存在则要求 `previous_system.settings == settings`，否则抛 `ValueError`。最后 `_increment_refcount` 加一。这套机制让"两个 PersistentClient 指向同一路径"复用同一台 System 与同一份 SQLite 锁，避免文件锁冲突。

<figure class="wiki-viz" data-viz="chroma-pc-relate" data-kind="graph-relate" data-title="PersistentClient 构造链上的对象指向关系：谁持有谁、边上是哪个字段"></figure>

### close 与幂等：本地模式为什么要显式关闭

`Client.close()` 的文档明确点出 PersistentClient 的特殊性：关闭最后一个共享 System 的客户端会 `system.stop()` 释放数据库连接等资源，"这对 PersistentClient 尤其重要，可以避免 SQLite 文件锁问题"。实现上它是幂等的——`_closed` 为真直接返回；否则先释放内部 admin client 的引用（它创建时也加了一次引用计数），再释放自己的引用，`_release_system` 在计数降到零时把 System 从字典弹出并 `stop()`。`Client` 还实现了上下文管理器：`__enter__` 返回自身，`__exit__` 调 `close()`。所以推荐写法是 `with chromadb.PersistentClient(path=...) as client:`，异常路径也能正确释放锁。这一点在纯 HTTP 客户端上没那么敏感，但本地模式若不关，进程结束前 SQLite 文件可能一直被占用。

### 能力边界：本地模式拿不到什么

`Client._require_http_conditional_transactions` 是一个直白的边界守卫：它检查 `self._system.settings.chroma_server_http_port is None`，若为空就抛 `NotImplementedError("Conditional transactions are only supported when connecting to a Chroma server via HttpClient.")`。条件事务（f65）依赖前端的 OCC 与日志位点，需要一个真正的服务端，本地嵌入式 Rust 实现不提供，所以门面直接拒绝。这提醒读者：接口方法签名在 `ClientAPI` 上是一致的，但底层能力按实现分层—— PersistentClient 能 add/query/get，却不在条件事务的支持矩阵里。把它与 f67 里"本地通道的 `RustBindings`/`SegmentAPI` 不实现索引状态"对照，可以看到同一条规律：抽象接口存在，不等于所有部署形态都实现了它。

### System.start：依赖拓扑决定启动顺序

`System.start()` 先 `super().start()` 把 `_running` 置真，然后 `for component in self.components(): component.start()`。`components()` 用 `graphlib.TopologicalSorter` 对 `_instances` 里的每个组件按 `dependencies()` 建边，返回 `static_order()`，保证被依赖的组件先启动。这意味着"拉起本地系统"不是简单的 new 一个对象，而是按依赖顺序把遥测、ServerAPI 及其下游组件逐个点亮；又因为 `instance()` 在 `_running` 为真时会对新实例立即 `start()`，构造之后再取组件也不会漏启。这条顺序对本地模式尤其重要——Rust 绑定要等它的存储依赖就绪后才能真正接受写入。

### 从 Collection 到磁盘：读写路径怎么闭合

用户真正调用的是 `chromadb.api.models.Collection.Collection`，它通过 `CollectionCommon` 做参数校验（如 `_validate_and_prepare_add_request`、`_validate_and_prepare_query_request`），然后把校验后的请求交给 `client._add`、`client._query` 等。这里的 `client` 就是 `Client` 门面的 `_server`，即本地的 `RustBindingsAPI`。`RustBindingsAPI` 继承 `ServerAPI`，实现 `get_tenant`、`get_database`、`heartbeat`、`create_collection`、`add`、`query` 等方法，内部通过 Rust 绑定把操作落到 `persist_directory`。所以从 `collection.add(...)` 到磁盘写入，链路上只有"Collection 校验 → Client 门面转发 → RustBindingsAPI 执行"三跳，没有任何网络栈。`query` 同理，返回的结果经 `Collection` 反序列化成 `QueryResult`。这条闭合路径是"本地调试不用起服务"的实质：省掉的不是某个优化，而是整层 HTTP/gRPC 序列化与网络 I/O。

### 为什么 persist_directory 同时是标识与存储位置

`_get_identifier_from_settings` 对 Rust/Segment 实现取 `settings.persist_directory` 当 System 标识，这不是巧合。同一个目录必须对应同一台 System，否则两个客户端各建一台 System 去抢同一个 SQLite 文件，必然触发锁冲突。把目录当标识，等于用"数据物理位置"作为共享单元的天然边界：路径相同就复用、路径不同就隔离。反过来，`is_persistent=False` 时标识统一为 `"ephemeral"`，所有内存客户端共享一台 System——这也是为什么内存模式下不同客户端能看到彼此写入的数据。标识策略把"数据放在哪"与"谁来管这份数据"绑成同一个键，是引用计数能正确工作的前提。

### 与分布式模式的同构点

把本地链路和分布式链路并排，能发现它们在抽象层完全同构：两条路都是 `Client` 门面 → `ClientAPI`/`ServerAPI` 抽象 → 具体实现 → 存储。分布式把 `ServerAPI` 解析成 `FastAPI`，后者把每个方法翻译成 HTTP 请求发给前端服务（f69 的主题）；本地把它解析成 `RustBindingsAPI`，后者直接调 Rust 绑定。上层的 `Collection`、`CollectionCommon` 的校验逻辑、`QueryResult`/`GetResult` 的返回结构，两边共用同一份源码。这套同构不是偶然，而是 `chroma_api_impl` 这个设置键被设计成"实现选择开关"的结果——它让一份 Python 客户端代码覆盖从单机嵌入式到多进程集群的全部部署形态。理解这一点，就等于理解了 chroma Python 客户端的整体架构。

### 一句话串起整条链

把 PersistentClient 的全部动作串成一句：工厂改写 settings → `Client.__init__` 经 `SharedSystemClient` 拿到以目录为标识的共享 System → `System.instance(ServerAPI)` 按 `chroma_api_impl` 解析出 `RustBindingsAPI` 并 `start` → `Collection` 的每次 add/query 经门面转发给这个本地实现落到磁盘 → `close()` 在最后一个引用离开时 `stop()` 释放文件锁。每一跳都是可以单独回源码核对的事实，没有任何一步是"魔法"。

<figure class="wiki-viz" data-viz="chroma-pc-diff" data-kind="state-diff" data-title="PersistentClient 构造前后与 close 前后三个关键状态的逐字段差异"></figure>

### 为什么值得单独写一页

本地客户端常被当成"简化版"草草带过，但它恰恰是理解 chroma 客户端架构最省力的入口：没有网络、没有部署拓扑，所有抽象解析与组件装配都摊在进程内，读者能一眼看到 `ServerAPI` 这个抽象边界的真实作用。把这一页吃透，再看 f69 的 HttpClient 与 f70 的 AsyncClient，就只是"把同一个 `instance()` 解析结果换成另一份实现"而已。

### 一条不该被忽略的暗线：设置对象是可变共享的

回看四个工厂会发现一个共同的写法：它们都先做 `if settings is None: settings = Settings()`，然后**原地**改写这个 settings 对象的字段。这意味着如果用户把一个 `Settings` 实例显式传给两个不同的工厂，第二个工厂会看到第一个工厂改写过的字段。举例说，先用 `PersistentClient(path="./a", settings=s)`，再用 `HttpClient(host="x", settings=s)`，后者会看到 `is_persistent=True`、`persist_directory="./a"` 仍然成立——虽然它改了 `chroma_api_impl` 与 host/port，但残留的持久化字段并不会被清掉。反过来，`HttpClient` 里有一段显式校验：如果 settings 中已有的 host 与参数不一致就抛 `ValueError`，这是为了防止两处配置打架。理解"settings 是被原地改写的共享对象"这条暗线，就能解释为什么 `_create_system_if_not_exists`  insists `previous_system.settings == settings` 而非只比较标识——它要保证复用 System 时整份配置一致，而不只是路径一致。

## 数据结构长什么样

### Settings：实现的路由表

`chromadb.config.Settings` 是整条装配链的路由表。`chroma_api_impl` 默认是 `chromadb.api.rust.RustBindingsAPI`，它决定 `System.instance(ServerAPI)` 解析出谁；`is_persistent` 与 `persist_directory` 决定标识与数据落点；`chroma_memory_limit_bytes`、`chroma_server_nofile` 等是通用运行参数。`PersistentClient` 只触碰其中两个字段，其余沿用默认。值得注意的是 `chroma_server_host`/`chroma_server_http_port` 在本地模式下保持默认，这正是 `_require_http_conditional_transactions` 判断"是否 HTTP"的依据——不需要额外标志位，端口是否为空就是答案。

### System：组件容器与生命周期

`System` 继承 `Component`，持有 `settings` 与 `_instances: Dict[Type[Component], Component]`。它是组件单例注册表：每种组件类型最多一个实例，按类型做键。`instance()` 负责解析抽象类型、惰性实例化、`_running` 时补启动；`components()` 用拓扑排序给出依赖顺序；`start()`/`stop()` 分别按正向与逆序启停。`Component` 基类提供 `require`、`dependencies`、`start`、`stop`、`reset_state`，其中 `start` 幂等（只把 `_running` 置真）。把 System 想成"进程内的小型服务容器"，就不会奇怪为什么它需要一个标识和一个引用计数——它本质上是一个需要被共享和回收的资源池。

### SharedSystemClient 的三张表

`_identifier_to_system`、`_identifier_to_refcount`、`_refcount_lock` 三张类变量构成共享层。第一张是资源本身，第二张是"还有多少客户端在用"，第三张保证多线程构造时不重复创建或漏计数。`_release_system` 把"减引用 + 计数为零时停系统"合并成一个操作，避免 `Client.close()` 与构造失败异常路径各写一遍。这组数据结构很小，却是"多客户端安全共享本地 SQLite"的全部保障。标识的字符串形态也值得注意：Rust/Segment 实现下它是目录路径（如 `"./demo"`），内存模式是固定字符串 `"ephemeral"`，HTTP 模式是 `uuid4` 字符串——三种形态决定了三种截然不同的共享粒度。

### Client 门面的字段

`Client` 的关键字段是 `_server: ServerAPI`、`_admin_client: AdminAPI`、`tenant`、`database`、`_closed`。`_server` 是所有业务调用的落点，`_admin_client` 只在构造与 `set_tenant`/`set_database` 时用来校验身份，`_closed` 保证 close 幂等。`AdminClient` 自己也是 `SharedSystemClient` 的子类，构造时同样加一次引用——这就是 close 里要先释放 admin 引用的原因。字段少而职责单一，是门面模式干净的实现。

### RustBindingsAPI：本地后端

`chromadb.api.rust.RustBindingsAPI` 继承 `ServerAPI`，是本地模式的实际执行者。它实现 `heartbeat`、`get_tenant`、`get_database`、`create_collection` 等一整套方法，内部把调用桥接到 Rust 侧。`get_tenant`/`get_database` 供门面在构造期校验租户与库存在；`heartbeat` 返回纳秒时间戳，与远程 FastAPI 的心跳语义一致。因为它是"进程内"实现，所有方法都不经过网络，异常直接是 Python 异常而不是 HTTP 状态码——这与 f69 的 `BaseHTTPClient._raise_chroma_error` 形成对照。作为实现层的边界，它把 Rust 侧的段、集合与目录能力映射到 `ServerAPI` 的每个方法，而这份方法表与 `FastAPI` 完全一致——这正是抽象接口能同时容纳本地与远程两个实现的结构基础。

<figure class="wiki-viz" data-viz="chroma-pc-layout" data-kind="array-segments" data-title="PersistentClient 构造链按执行阶段切成的连续分段与偏移"></figure>

## 一次操作里数据怎么变

设用户执行 `client = chromadb.PersistentClient(path="./demo")`，随后创建集合、写入几篇文档、再查询，最后关闭客户端。把这条最普通的路径拆开看，每一步都对应源码里一个可定位的动作。

第一步，工厂把 `settings.persist_directory` 写成 `"./demo"`，`is_persistent` 写成 `True`，`chroma_api_impl` 维持默认 `chromadb.api.rust.RustBindingsAPI`。此时还没有任何对象被创建，只是一次配置改写。若传入的 settings 之前被别的客户端改过 host/port，这里不会清理——PersistentClient 不碰网络字段，这些残留字段会让 `_require_http_conditional_transactions` 误判，属于调用方要避免的用法。

第二步，`Client.__init__` 调 `SharedSystemClient.__init__`：`_get_identifier_from_settings` 看到 `chroma_api_impl` 是 Rust 实现且 `is_persistent=True`，返回标识 `"./demo"`。`_create_system_if_not_exists` 发现字典里没有这个键，于是 `new_system = System(settings)`，装入字典，依次 `instance(ProductTelemetryClient)`、`instance(ServerAPI)`，最后 `new_system.start()` 按拓扑顺序启动组件。`_increment_refcount("./demo")` 把引用数记为 1。

第三步，`Client` 主体继续：`self._server = self._system.instance(ServerAPI)` 拿到已创建并启动的 `RustBindingsAPI` 实例。因为 System 已在运行，`instance()` 若遇到尚未实例化的组件会立即补 `start()`。`get_user_identity()` 从本地实现拿身份，`maybe_set_tenant_and_database()` 合并配置，`AdminClient.from_system()` 再建一个 admin 客户端并加一次引用，`_validate_tenant_database()` 用 `get_tenant`/`get_database` 确认默认租户与库存在。任何一步失败，异常处理器都会释放已加的引用，避免 System 泄漏。

第四步，用户 `collection = client.create_collection("docs")`。`Client.create_collection` 把请求转发给 `self._server.create_collection`，本地 Rust 实现在 `"./demo"` 目录下建出集合与段文件，返回集合模型；`Client` 把它包装成 `Collection` 对象。随后的 `collection.add(...)` 经 `CollectionCommon._validate_and_prepare_add_request` 校验 ids/embeddings/documents，再由 `Client._add` 转发给 Rust 实现写盘。整个过程中没有 socket、没有序列化成 HTTP body——`orjson` 只在 f69 的 HTTP 客户端里出现。

第五步，`client.close()`：`_closed` 置真，先 `_release_system(admin_identifier)` 把 admin 引用减掉，再 `_release_system("./demo")` 把自己的引用减掉。引用归零，`System` 从 `_identifier_to_system` 弹出并 `stop()`，逆序停掉所有组件，SQLite 文件锁释放。若此时另有一个指向 `"./demo"` 的客户端还活着，引用数仍大于零，System 不停——这正是"多客户端安全共享"的语义。

最后补一步"重启之后"的视角：进程退出、所有引用归零、System 停止后，下一次再用同一 `path` 调 PersistentClient，`_create_system_if_not_exists` 会发现字典里没有该标识，重新建一台 System；`RustBindingsAPI` 打开 `"./demo"` 目录，之前 `add` 写进去的集合与记录还在——这正是 `is_persistent=True` 与内存模式的分水岭。内存模式下同一段流程在进程退出后数据消失，因为标识 `"ephemeral"` 对应的 System 随进程一起终结，没有目录可供恢复。

再看两个失败分支。若用户传了一个已被别的客户端用不同 settings 创建的路径，`_create_system_if_not_exists` 检测到 `previous_system.settings != settings` 会抛 `ValueError`，防止两个配置不一致的 System 抢占同一目录。若用户调用条件事务相关方法，`_require_http_conditional_transactions` 看到 `chroma_server_http_port is None`，抛 `NotImplementedError` 告知只有 HttpClient 支持——本地模式的能力边界以异常形式显式暴露，而不是静默失败。

## 关键取舍

**配置驱动而非子类分化**：PersistentClient 不是 `Client` 的子类，只是用不同 settings 配出来的 `Client`。好处是本地与远程共用全部门面代码，坏处是能力差异只能靠运行时守卫（如条件事务的 `NotImplementedError`）表达，IDE 的静态类型看不出某个方法在本地不可用。

**目录即标识**：用 `persist_directory` 当 System 标识，天然把"数据位置"与"共享边界"对齐，避免两个 System 抢同一 SQLite 文件；代价是 settings 必须完全一致才能复用，否则 `ValueError`，对动态构造配置的场景不够灵活。

**引用计数管理生命周期**：多客户端共享一台 System，最后一个离开者负责 `stop()`。这让上下文管理器可以嵌套使用，代价是调用方必须记得 `close()`——忘了关，锁可能一直占用到进程结束。

**抽象解析集中在 instance()**：`ServerAPI` 到具体实现的解析只在 `System.instance` 一处发生，换实现只需改 `chroma_api_impl`。这让一份客户端代码覆盖全部部署形态，代价是依赖关系在运行时才确定，排障时要先看 settings 才能知道 `_server` 到底是谁。

**不设 HTTP 字段**：PersistentClient 完全不碰 host/port，使"端口是否为空"成为判断是否 HTTP 的单一依据。简洁，但也意味着残留的 HTTP settings 不会被自动清理，调用方复用 settings 对象时要自己留意。

**门面不做业务**：`Client` 只转发与校验身份，不碰存储与计算。职责单一让实现可替换，代价是多一层间接——追一次 add 要跨 Collection、Client、RustBindingsAPI 三跳才能落到磁盘。

## 边界与常见误解

- **误解：PersistentClient 会在本机起一个服务端进程。** 源码里没有监听端口、没有 axum/gRPC server 被启动；被"拉起"的只是进程内的 `System` 组件图与 `RustBindingsAPI`。
- **误解：PersistentClient 是 Client 的子类，有一套专属方法。** 它是一个返回 `ClientAPI` 的工厂函数，内部只改 settings，最后 `return ClientCreator(...)`。
- **误解：本地模式也能用条件事务。** `Client._require_http_conditional_transactions` 在 `chroma_server_http_port is None` 时直接抛 `NotImplementedError`，明确只有 HttpClient 支持。
- **误解：两个指向同一目录的 PersistentClient 各自建一台 System。** 标识就是 `persist_directory`，`_create_system_if_not_exists` 会复用同一台，并用引用计数管理生命周期。
- **误解：不 close 也没关系，反正进程结束就释放。** `Client.close()` 文档明确说本地模式要显式关闭以避免 SQLite 文件锁问题；推荐用 `with` 上下文管理器。
- **误解：PersistentClient 会设置 chroma_api_impl。** 它只设 `persist_directory` 与 `is_persistent`，`chroma_api_impl` 沿用 `Settings` 默认的 Rust 实现。
- **误解：本地与远程的 Collection 方法签名不同。** 两者返回同一个 `Client` 门面、同一份 `Collection` 类，方法签名完全一致，差异只在 `_server` 指向谁。
- **误解：EphemeralClient 与 PersistentClient 返回不同类型。** 两者都返回 `Client`，区别只在 `is_persistent` 与标识（前者 `"ephemeral"`、后者目录路径）。
- **误解：System.instance 总是返回新实例。** 它按类型缓存到 `_instances`，同类型只建一次；抽象类型先按 `chroma_api_impl` 解析成具体类再做缓存键。

## 源码落点

| 关心什么 | 去哪看 |
|---|---|
| PersistentClient 工厂的 settings 改写 | `chromadb/__init__.py` 的 `PersistentClient` |
| 四个客户端工厂的对照 | `chromadb/__init__.py` 的 `EphemeralClient`、`RustClient`、`HttpClient` |
| Client 门面的构造与转发 | `chromadb/api/client.py` 的 `Client` |
| 条件事务能力守卫 | `chromadb/api/client.py` 的 `_require_http_conditional_transactions` |
| 共享 System 与引用计数 | `chromadb/api/shared_system_client.py` 的 `SharedSystemClient` |
| 抽象类型解析与组件启停 | `chromadb/config.py` 的 `System` |
| 本地后端实现 | `chromadb/api/rust.py` 的 `RustBindingsAPI` |
| 用户侧集合接口 | `chromadb/api/models/Collection.py` 的 `Collection` |

## 参考

- [Chroma Python 客户端源码](https://github.com/chroma-core/chroma/tree/main/chromadb/api)
- [Chroma 文档：本地与服务器客户端](https://docs.trychroma.com/docs/run-chroma/persistent-client)
- [Chroma 架构概览](https://docs.trychroma.com/docs/overview/architecture)

## 与主核 / AI 的关系

对 RAG 开发者而言，PersistentClient 是门槛最低的入口：单机原型、Notebook 实验、离线评测都能只靠一个本地目录跑通。它与远程模式共用 `Collection` 接口这一事实，让"从本地迁到集群"在应用代码层面几乎零成本——把构造调用从 `PersistentClient(path=...)` 换成 `HttpClient(host=..., port=...)`，后面的 add/query 代码原封不动。代价是本地模式拿不到条件事务等依赖服务端的能力，也不适合多机共享数据。理解这条边界，才能在原型阶段用它加速迭代、在生产阶段及时切到服务端而不踩能力差异的坑。

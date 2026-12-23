---
project: lancedb
feature: remote-table-handle-dispatch
title: 远端表句柄与方法分派
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/remote/db.rs
    symbols: [RemoteDatabase, open_table, create_table, list_tables, server_info]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [RemoteTable, BaseTable, send, snapshot_read_state, execute_query, submit_create_index]
  - path: rust/lancedb/src/remote/client.rs
    symbols: [HttpSend, check_response, send]
  - path: rust/lancedb/src/table.rs
    symbols: [BaseTable, NativeTable, scan_order_is_deterministic]
---

# 远端表句柄与方法分派

## 先讲个场景

同一个查询程序既能打开本地数据库，也会连接托管服务。创建、列举、查询和读模式都是熟悉的方法；仅把地址换成远端后，结果背后却跑着不同的存储和 HTTP 客户端。第一节所说的“接口相同”不能保证每种选项都能原样发送。没有专门给远端另写一套查询构造 API，是因为 `BaseTable` 和 `Database` 把调用方认为一致的能力抽到共同接口上。

但“接口相同”不表示每种选项都能原样发送。远端数据库可能能列出表、写数据并创建索引，也有只对本地 Lance 数据集有意义的选项、尚未加入的服务端能力和由当前认证与配置决定的 SQL 子能力。阅读此页，要看三层：调用者持有的能力接口；`RemoteDatabase`、`RemoteTable` 怎样装配一个方法请求；以及哪些错误在入口直接拒绝，哪些来自服务器响应和客户端能力检测。

## 一句话职责

让本地与远端实现同一组数据库和表能力，在远端适配器中把方法和对象转成 REST 请求，同时保留返回类型、句柄身份和各自的拒绝语义。

## 机制是什么

`Database` 定义数据库级动作，`BaseTable` 定义表级动作，它们接收 Rust 的值对象或 builder。`Arc<dyn BaseTable>` 允许调用者持有具体类型被抹去的表引用；`RemoteDatabase::open_table` 和 `create_table` 返回这种引用。它不是一张缓存数据集，也不是某种远端 URL 包装。`NativeTable` 和 `RemoteTable<S: HttpSend>` 都实现该接口。在本地，后者以外的实现使用 Lance 数据集及其查询设施；在远端，`RemoteTable` 持有一个 `RestfulLanceDbClient<S>`，并通过 HTTP 与服务端协作。

适配器还负责**方法选择**：哪个调用直接复用通用发送逻辑，哪个先做局部参数校验，哪个先请求描述或提交作业。与“哪里执行 Lance 算法”是不同问题。本仓可见的 remote 类型提供了管理层的大量路由；服务端可能不在本仓中部署或实现，不能拿客户端文件名断言服务端每个接口的实现手段。同样，查询通常收到作为更上层类型传入的查询对象；不要把概念上的“查询分发”扩写成 `BaseTable` 上有 `query` 方法。

## 数据结构长什么样

先从调用者持有的 `Arc<dyn BaseTable>` 看。内部可能是包着 Lance 数据集的 `NativeTable`，也可能是实现泛型发送参数的 `RemoteTable<S>`。不同具体值共享匹配的方法，方法签名的 `Result` 则把通知留在这一层返回类型中。数据库侧同理：`Database for RemoteDatabase<S>` 是实际 trait 实现块，但读一致性、目录操作和 SQL 相关能力并非只有一把钥匙。

`RemoteTable` 的结构体里可区分四组字段：

- **身份和路由**：`client`、`db_name`、`name`、`namespace: Vec<String>`、`identifier: String`。ID 不能简单理解为未编码的展示名称；命名空间和名称的分派、安全性由构建出的标识处理。
- **版本和视图**：`version: Arc<RwLock<Option<u64>>>`、`branch: Option<String>`、`expected_query_snapshot: Option<String>`，另有一个 `location` 字段。这些字段参与哪些请求的构造，不是靠字段名猜出来。
- **能力与缓存**：`server_version: ServerVersion`、`sql_client: Option<SqlClient>`、`schema_cache`、`blob_ranges_supported`、`blob_locations_supported`。命名空间路径同时影响列表所在的位置、名称组装的标识和后续响应的归属。这些字段只在相应请求构造中使用，分支选择与版本钉住不是同一个无条件的查询筛选器。缓存中的数值只是响应或先前请求所得的元信息，不能替代本次处理输入和执行检查。

`server_version` 用来决定某些可选协议能否走，不应与一次查询目标的 `version` 混成一个数字。`sql_client` 的存在影响哪些 SQL 相关方法可达，也是能力拒绝的分支。后两个原子布尔从成功描述响应更新，属于可由服务端选择的协议；有 schema 缓存，也不意味着有同名表的权威存在性缓存。业务结果如 `OpenTableRequest` 和 `CreateTableRequest` 是解析后的调用输入，不是 HTTP 报文本身；同样，方法返回的 `IndexConfig` 要经适配器按协议解释，远程协议 JSON 字段和客户端结构不可一一按名字对齐。清楚这些结构各自的角色，才能判断一个拒绝到底发生在输入封装、能力判定还是服务器执行阶段。
- **一致性**：`freshness: Arc<Mutex<FreshnessState>>`。它在不同请求间共享同一句柄时间线，写回和 checkout 的规则由另一页展开，不属于远程方法的网址表。

`RemoteDatabase` 持有 `client`、`sql_client`、`table_cache` 和版本等状态。`table_cache` 中可查到版本；`open_table` 却明确注释每次打开都要有自己的 checkout、模式缓存和新鲜度状态，缓存命中不能把旧 `RemoteTable` 对象整个复给调用者，而是新建适配器。泛型 `S: HttpSend` 可替换发送器；`RestfulLanceDbClient::send` 返回 `(request_id, Response)`，由方法适配器继续调用 `check_response` 或 `RequestResultExt` 的错误转换。

## 怎么实现的

### 一是共性留在 trait，具体差异落在适配器

表调用通过 `BaseTable` 取表名、命名空间、版本、`query_snapshot` 和写入方法；同一入口可以承载本地和远端句柄。例如 `RemoteTable` 的 `analyze_plan_is_remote()` 返回 `true`，与 `NativeTable` 返回的 `false` 不同，查询计划诊断需要知道哪边解释分析结果。默认能力也可以体系化拒绝，比如 `BaseTable` 的 `prewarm_data_async` 默认返回 `NotSupported`，消息说该作业仅支持远端；这既是不同实现的差异，也提醒读者：“接口有名称”不自动等价于“每个目标都能执行”。

### 二是 Database 方法有多种出口，不只是直接路由

`RemoteDatabase::list_tables` 从请求 `id` 取命名空间切片，通过 `namespace_identifier` 生成标识，拼 `/v1/namespace/{}/table/list`。设置 `limit` 与 `page_token` 时把参数放入 query，发送后 `check_response`、解析服务器版本并读 JSON。返回 `ListTablesResponse` 之前，还逐一验证能构造表标识，把“键路径”和获取的版本放入 `table_cache`。因此路由不在一个底层万能 `send_rpc` 里按名字查字典；每个接口把字段如何展示成 HTTP 的动作写清。

`RemoteDatabase::create_table` 分两步。第一，先在请求入口检查 `write_options.lance_write_params` 的显式限制，尤其指出 `initial_bases` 与 `allow_external_blob_outside_bases`；再检查通用 `write_options`、`location`、`namespace_client`。分析源码可见注释说明这是为了防止服务器静默采用另一套格式或忽略数据放置意图。随后才读取 `request.data.schema()`、用 `create_body(request.data.scan_as_stream()).await?` 构造上传体、拼名称与 mode。校验不接受为什么某些值是 `Some`，所以“选对所有后端支持参数”也不应保证原样远传。

### 三是 open_table 校验先于任何访问，再从证书式响应装配新句柄

`RemoteDatabase::open_table` 对 `index_cache_size`、`lance_read_params`、`location`、`namespace_client`、`managed_versioning` 中已提供的选项逐一报 `Error::NotSupported`，并指名字段。源码特意在 table_cache 查找前做这一步，已存在的缓存不是绕过本句柄参数的借口。通过后构造 identifier、cache_key，按缓存是否命中选支路：两边都发 `POST /v1/table/{identifier}/describe/`，但准备与消费不同。

命中分支带 `{}` JSON 请求、走 `send_with_retry`，专拿响应头更新的协议能力；版本取缓存里的值。未命中分支不带同样的空 JSON、确认存在之后解析版本，先复制描述头再把响应体转文本，交给 `seed_schema` 预热模型；若创建标识/表标识不符协议，照样会在响应检查中失败。某版本缓存存在也不能省去 describe：响应仍要解释，被其他连接删除后的表也不该因为旧缓存继续给出看似有效的新句柄。表名查询、克隆和创建等分支在各自的版本一致/存在性规则下写缓存。两类 describe 都走 `handle_table_not_found` 与 `check_response`，结果类型从这一层扩展出来，错误不是用字符串拼装判断。

### 四是读查询有专属的请求路径，表句柄固定了选择

`RemoteTable::snapshot_read_state` 在读 `version` 后在块内取状态与新鲜度快照。`execute_query` 先对某些多向量情形做校验，构造目标 `/v1/table/{identifier}/query/`，按 `Accept` 偏好流式 Arrow，把查询选项作为 JSON 内容和请求头传送。它按确定的选择组装 `AnyQuery` 对应的请求体，调用公共 `send_with_freshness` 与 `read_arrow_response`；若是一个请求对应多个独立向量，就从同一查询装配出多个请求并发得流。分派不仅决定打哪一个 URL，也决定响应应该被理解为箭头流还是作业、JSON 或其他对象。

`RemoteTable::send` 从同一状态取 `snapshot_freshness_headers`，`send_with_freshness` 挂头后按布尔开关选择重试。表级 `create_index` 与 `create_index_async` 都经过 `submit_create_index`；同步入口只丢弃返回的作业信息并转成 `()`，异步入口包装服务端 job id，另有一种完成后的 `Job::new_done()` 兜底。它们不等于本地同步 `create_index` 一定立即构建完成。“异步”在名字上的差别落实到返回值，亦由测试设计与上层等待逻辑决定，浏览器或 Rust 调用者都不能仅靠函数是 async 推断无人等待。

### 五是能力检查与端点存在性决定拒绝形式

`check_response` 先看成功状态才继续返回响应；非 2xx 时尽量读响应文本，把状态与文本合成 `Error::Http`，保留请求号和远端元数据。表句柄的专用检查可能把已知表不存在响应映射为 `TableNotFound`；schema 相关的失败还会触发缓存处理。这与“方法不支持持续能力”不同。`server_info` 请求 `/v1/server/info`，只有它处理 `check_response` 返回的 `Error::Http` 中 `status_code: Some(StatusCode::NOT_FOUND)` 并映射为 `NotSupported`，指出服务需要新版本；`list_gpu_classes` 同理处理其 404。其余状态仍传播为 HTTP 错误，因此相同 404 在不同能力探测方法不能一概解释成服务器不实现，也不适合被上层一律当网络暂时故障。

`namespace_client` 的 `Result<Arc<dyn LanceNamespace>>` 也不是一个永久设置。它的局部实现会依配置与 `sql_client` 返回不同命名空间适配；材料目录中服务端接口存在，调用客户端仍可能因为没配 SQL 而在此报 `NotSupported`。调用方看到“某个方法支持”的文档，不等于每个组合都走同条路径。需要按方法、选项和当前能力三方面核对。

### 六是从作业提交、整理和重命名等分支看“分派”的落点

远端写入的 `add` 先获取新鲜度快照，整理扫描流并入专有执行路径；数据流失败或需要处理部分写入时另有出错和后段重试语义，不因为它挂在 `BaseTable::add` 下就能和本地写原子地互换。`merge_insert` 规范化过滤并检查可变，再把请求制作成参数走与写入相同的流式执行器。`update`、`delete` 各取各自的响应和版本；`list_indices`、`index_stats` 返回按目录协议解释后的配置或统计数据。这里一幅方法列表不能代替每个方法的检查规则，尤其是能否重试、接受哪些源字段，和是否属于写请求无关。

普通请求可以搭 `send_with_retry`，也有一些方法为避免错误包装或特殊幂等/控制流不走普通重试，比如检查注释说明 LSM 运维路由关闭 transport 重试让控制循环自己读状态。客户端可依 `server_version` 和能力选择请求的形态，特征没有开启时不暗示对端会实现此项。查询对象已经交给 `execute_query` 之后，仍由同一个 `RemoteTable` 发请求；显式改变句柄的版本或分支属于另一类操作。`open_table` 的缓存命中也不会使返回类型从远端接口改成 Lance 数据集的直接引用。

### 七是诊断才是真正的执行侧差异之一

`NativeTable::scan_order_is_deterministic` 注释很具体：本地扫描通常按一个数据集版本中的分片顺序取值，但主分支句柄在配置了 `namespace_client` 且支持 `QueryTable` 下推、又不限定版本/分支时，查询可能交给命名空间服务端，而请求本身不带顺序，于是返回不能声称同种扫描顺序。这种分支与上面 RemoteDatabase 的 `location` 拒绝看似不相关，但它们都说明同一个高层方法之后可能经过不同执行者在云端。

对于诊断，适配器能告诉你调用过哪条方法、是否请求成功、返回过哪类工作 ID。若一次方法被改写成查询作业或别的独立请求，客户端层的 `request_id` 也只是那一 HTTP 交换的标识，不能自动当作业 ID 或 Lance 数据版本；能力的兼容性则应该查看分派处、响应头或领域返回值，而不是只数 URL。后端在实现 `BaseTable` 或 `Database` 时须对能力显式拒绝，已在这里写出的 `NotSupported` 分支是示例，也保留了服务升级后的可修性。

## 一次操作里数据怎么变

拿“打开一个已经列出过的表”走查。调用者交出 `OpenTableRequest`；起初只有调用者对象与名称，没有可查询的 RemoteTable。`RemoteDatabase::open_table` 检查本地选项，若有 `location` 就算目录里同名存在也只返回拒绝，不进缓存和网络。

检查通过以后，构造 identifier 与 cache_key，读数据库自有的 `table_cache`。已有版本不是最终句柄：仍然发出 describe，得到实际响应和协议头，再新建 RemoteTable，把版本传给构造位置并写入模式/能力。表不存在或是未鉴权等其他错误按分支处理；没有成功的表禁止用缓存里的数字伪造可执行句柄。未命中时，同一入口接收 describe 响应，以版本和模式建立对象，并缓存在数据库里；后续若这个句柄执行一次查询，表自己的版本锁/新鲜度决定请求内容，而数据库缓存不会替换该对象。

缓存命中路径省下的是一次版本获取，不是整个 describe；没有命中路径还要把描述体作为可能可用的 schema 数据交给句柄，并登记解析出的版本。两条路径都应在成功响应后才发布可用的句柄，调用方最后拿到一个新对象。

再取远端表执行操作：上层调用 `table.add(...)` 或表级索引入口，方法名字有多种，最终不是把同一个 Rust `BaseTable` trait 对象发过网络。远端实现把输入构造为协议数据或作业，发送方法在已有客户端上获得 `(request_id, Response)`；某个结果成功转换为 `AddResult`、`IndexConfig` 等领域值，错误转换依方法语境而异。需要稍后检查的作业是带 id 的句柄，不是刚才那次 POST 的请求对象本身。

若索引作业尚需等待，上层再向这份句柄查询状态或结果。这份句柄和上面 handle 持有同一个表对象的句柄含义也不同：前者描述服务端工作，后者描述对表的后续操作。若某操作失败，不会因为已登记版本、已有模式或成功交出过数据流，就替调用方自动重发一整次请求。分派的价值恰恰在这里：每种调用保留自己的成功返回值、失败类别和后续执行的轮廓，而非把所有情况用一个通用网络布尔结果抹平。

## 关键取舍

- **共享 trait、独立适配**：上层查询与模式代码不必理解 HTTP，代价是不同后端有检查差异、每增加能力都要校验实现和文档。
- **提前拒绝不可表达的选项**：`open_table` 与 `create_table` 对本地参数给明确 `NotSupported`，不静默丢失位置或格式意图；代价是同样参数跨后端不完全可移植。
- **缓存每个打开的版本元数据却不复用句柄**：可省去重复取版本，但同一次打开仍发生 describe，每句柄另有状态。可避免把一次检查结果错误当成永远存在。
- **返回作业或流而非假装持续等待**：同步包装和异步作业的返回值不同，更便于控制等待与取消；调用者必须按返回类型处理，而非统一只看“调用结束”。

## 边界与常见误解

- **“远端表不支持某东西”不是按名称一眼分类。** `open_table` 有自己的支持选项拒绝，其余方法各自核对能力，没有一条可用于全部方法的规则。

- **同名接口不意味着所有后端支持同一组选项。** 本页判断依据不是语言绑定或路由表的宣传语，而是实际 Rust 方法与错误分支。`open_table` 有自己的支持选项拒绝，`create_table` 也接受相当多参数，并上传数据、规定写入模式；新能力会随服务端版本变动。本页判断依据不是 Python、REST 代码的注释口号，而是实际 Rust 方法与错误分支。- **其他响应余下语义仍需细看。** `list_tables` 返回分页对象，不能按旧版的任意列表理解；`check_response` 默认抛 `Http`，严重程度不等于所有失败都只能原样终止。

- **“特定 404 映射”不覆盖全部调用。** 若未核对某方法的分支，不得把所有 404 当 `NotSupported`，也不得把所有 HTTP 异常先重试再报告。

不要把本仓的 `HttpSend` 当成服务器实现或一个可绕过授权、重放的捷径。它是发送抽象；检查响应、解析业务对象、管理能力仍发生在调用所对应的适配器中。本章没有打开 Lance 依赖的源码去推导远端内核内部实现，也不能承诺一次同步、异步方法调用等于某一跨机器的原子事务，或等价于本地表每一个顺序与错误边界。

## 源码落点

- `rust/lancedb/src/database.rs`：`Database`，命名空间、表查询和请求类型的接口。
- `rust/lancedb/src/table.rs`：`BaseTable`、默认拒绝与 `NativeTable` 的功能入口。
- `rust/lancedb/src/remote/db.rs`：`RemoteDatabase` 的 `Database` 实现及 `open_table`、`create_table`、`list_tables`、`server_info`。
- `rust/lancedb/src/remote/table.rs`：`RemoteTable`、`BaseTable` 实现、通用发送、读快照、查询和索引分发。
- `rust/lancedb/src/remote/client.rs`：`HttpSend`、`RestfulLanceDbClient::send`、`check_response`、请求结果转换。

<figure class="wiki-viz" data-viz="lancedb-remote-facade-layers" data-kind="arch-layers" data-title="一层能力接口，两条实现路线：本地表与远端表"></figure>
<figure class="wiki-viz" data-viz="lancedb-remote-method-matrix" data-kind="matrix-grid" data-title="表方法、后端实现与远端分发：从同一个调用入口向外看"></figure>
<figure class="wiki-viz" data-viz="lancedb-remote-reject-flow" data-kind="flow-chart" data-title="open_table 的本地选项拒绝与响应分流"></figure>

## 参考

- [LanceDB Rust 文档](https://docs.rs/lancedb/)：可查阅公开 trait 与 builder 签名，以本仓修订为准。
- [LanceDB 仓库](https://github.com/lancedb/lancedb)：与本章相对路径对应。
- [Lance 格式仓库](https://github.com/lance-format/lance)：Lance 内核与领域数据类型的上游，不在当前本地源码根中。

## 与主核 / AI 的关系

数据库句柄把“本机文件还是远端服务”隔离在接口后面；AI 应用可以围绕 `BaseTable` 编排召回、重排和诊断，不用复制两套业务入口。边界透明度仍然重要：同一个向量查询能否下推、某个 job 怎样等待、写选项是否可表达，都不能因为共用接口而忽略。对主核的启示不是照搬 HTTP 客户端，而是把共享能力与特定实现的拒绝明确分层；仅用类型相同来宣称一致性承诺完全一致，会误导使用方。

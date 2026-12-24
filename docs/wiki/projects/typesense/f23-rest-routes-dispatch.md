---
project: typesense
feature: rest-routes-dispatch
title: "REST 路由表与请求分发：h2o 接入、路由读写判定、正文依赖鉴权与回包线程"
page_type: feature
schema_version: 2
refs:
  - path: src/main/typesense_server.cpp
    symbols: [master_server_routes, post_import_documents, get_search, post_create_collection, post_multi_search, post_snapshot]
  - path: src/http_server.cpp
    symbols: [catch_all_handler, is_write_request, async_req_cb, process_request, get, post, put, patch, del, find_route, get_route, stream_response, on_stream_response_message, defer_processing, on_deferred_process_request]
  - path: include/http_server.h
    symbols: [deferred_req_res_t, async_req_res_t, HttpServer, STREAM_RESPONSE_MESSAGE, set_auth_handler, process_request]
  - path: src/core_api.cpp
    symbols: [handle_authentication, get_collections_for_auth, post_create_collection, patch_update_collection, post_import_documents, get_search, post_multi_search, get_health, post_health, get_stats_json, get_export_documents, post_snapshot]
  - path: include/http_data.h
    symbols: [ROUTE_CODES, http_res, http_req, AUTH_HEADER, get_status_reason]
  - path: src/raft_server.cpp
    symbols: [write, write_to_leader, on_apply]
---

# REST 路由表与请求分发

## 先讲个场景

应用发来搜索、导入和创建集合的 HTTP 请求。它们可能带不同的方法、路径参数与正文，有些结果只需处理一次，有些很长，连接断开时仍可能有后台工作。若只见「路由表」会以为地址匹配后就调用一个 handler 返回 JSON；实际在路径查表前后，程序还做就绪判断、读认证、组装参数、区分立即响应与分段输入，以及将处理交给不同的线程/服务。

本页以 `typesense_server.cpp` 中注册的路由和 `http_server.cpp` 到 `core_api.cpp` 的实际分派为轴。清单描述里一些说法需要纠正：**并非所有 POST 都等待应用完成、不是每个路由的 handler 返回 bool 就意味着响应已经写完、也不是路由查到之后就统一鉴权。** 并在台账里区分提交、应用与回包三种边界。本页展示这一接口分发如何达到处理器，以及哪些承诺必须留给实际业务实现。

## 一句话职责

`HttpServer::catch_all_handler` 将 H2O 事件转成可查找的路由动作，核对读/写就绪、取路径和键、必要时读完正文并调用 `handle_authentication`。`process_request` 选择写通道或线程池来调用业务，`async_req`、`async_res` 和原生 `h2o` 生成器决定输入/输出如何分段；它们不替代复制、索引持久化和最终应用保证。

## 机制是什么

### 路由登记、路径参数、方法与实际意义

<figure class="wiki-viz" data-viz="typesense-g15-route-methods-grid" data-kind="matrix-grid" data-title="按 HTTP 动作与路径看路由，语义仍由实际处理函数确定"></figure>

`master_server_routes` 在主服务进程的 `run_server` 前装好映射。`server->get/post/put/patch/del` 接受路径、handler 与两个 bool，通常来自接口默认值；这些辅助方法拼出 `route_path`，分别写入按顺序匹配的向量及按哈希取用的表。实际 handler 的函数指针、路由的 HTTP 方法和路径共同构成分发上下文。不能把 handler 的 `action`、请求方法和是否只读 API 看成一个枚举，尤其 `/operations` 在 `is_write_request` 中作为允许例外。

例如 `/collections/:collection/documents/search` 是 GET；`/multi_search` 是 POST；搜索和统计走读取入口；相同前缀 `/documents` 的 POST 可以表示新增，DELETE 可表示按谓词删；`/documents/:id` 的 PATCH 才是局部文档更新。用户想改集合属性不能误用这些文档路径。静态的 aliases、presets、overrides、synonyms 都是各自的路由与元数据操作，不与文档同义。`master_server_routes` 的来源是生产主入口的显式函数，不是从某个 SDK 的产品列表猜测出来的。

### 静态匹配与页面内注册并非只靠相同哈希

先按方法、路径、动作和后端能力理解登记，再看下面的匹配流程。

`find_route(path_parts, http_method, &rpath)` 顺序遍历 `route_hash_to_path`，过滤节点数量与方法的相等条件，再检查路径字面相同或以冒号开头代表参数。返回命中的哈希与指针；`get_route` 通过 `route_hash_to_path_map` 按哈希查处理器。注册代码先构造 `route_path` 及其哈希再写入；具体哈希编排若提供同一个前缀与通配形式，仍须保证已有注册没有覆盖。处理器通过 `found_rpath->handler` 使用，`route_hash` 后续也会进入 `get_collection_name`、异步路由恢复等位置。

这段逻辑是普通线性查找而非把动态路径转成正则或先验的树。参数段会经 `url_decode` 写入以参数名去掉冒号为键的 `query_map`，之后供目标集合等业务使用。路径分段、查询串解析与 handler 收到的字段互相依赖，但不意味着查询中的任意值都可以覆盖路径/认证目标或授权对象；例如 POST 路由携带的 search 等方式取决于 handler。

### 先在 HTTP 层分类，再判断到没有到可以执行

<figure class="wiki-viz" data-viz="typesense-g15-request-flow" data-kind="flow-chart" data-title="接入、路由、准入、认证、输入与调用五个位置"></figure>

`HttpServer::on_accept` 使用 `h2o_accept`，`run` 进入事件循环。请求到来时 `catch_all_handler` 先验证路径非空并提取方法、去除 query、收集访问计数，按配置写访问日志；CORS 会加 origin 头，OPTIONS 预检可由它提前答复。创建集合、多项查询、集合删除及文档更新都要按具体操作解释，暂不能仅用一种错误码涵盖它们的响应行为。该层分发决定是否进入处理器，不替业务实现计算文档规则或确定资源状态。**具体实现 `core_api.cpp` 的 `handle_authentication`** 才能看出哪些路由要在正文后就授权。

对 collections 或大部分别的资源，先看 `needs_readiness_check` 是否适用，读看 `is_read_caught_up`，写看 `is_write_caught_up`，不满足则 503。健康、debug、统计、metrics、sequence、operations、config 在前一条检查中除外；`operations` 也不是仅靠 GET 才有例外。再提取参数和处理其鉴权之前，有路由差、正文没收到、权限条件不只是“有 key”等不同条件。原路由、auth、实际提交应是独立的观测，不应只从方法名推断它们。

### 两种流的开关

<figure class="wiki-viz" data-viz="typesense-g15-async-response-diff" data-kind="state-diff" data-title="业务是否返回与响应是否已完结不同，生成为空和请求已离开需分别处理"></figure>

`http_req` 区分“整个正文就在这一次到达”以及只在后面继续请求的 chun​​ked/streamed body。后者先调用处理器传部分 input，安装 h2o 的写回调；在已经达到处理窗口或收到结束标记时再次处理此 request。`async_req_cb` 拼入现有 body 并记长度，结合路由的 `async_req` 决定能否提前执行，`last_chunk_aggregate` 标记这次是不是数据的最后一段。这套标志与“有了某文档行是否算结束”、是否最后写出一条业务结果，不应混淆。

普通 POST 或读路由也可能收到大输入，关闭流式前反复缓冲直到末段或生成一个处理器调用。真正的流式导入常被多次调用，处理器得决定跨批修整、完成 JSON line 及回包进度；流式导入可以把一个请求分成多个执行时刻，每次推进一步生成进度回包；不保证每个到达的字节立即成为一条文档。相反 `async_res` 独立声明 handler 之后响应发送策略，导出可以让响应还没结束就返回额外批次，不因此攀上 Raft 写路由。`curl` 老版本使用 HTTP/2 调用导入的路径还在代码中检查 UA/版本，有明确的 400，不由这次接口描述省略。

### 取动作、候选项与合法 JSON 不能互为授权

<figure class="wiki-viz" data-viz="typesense-g15-auth-collection-extract" data-kind="flow-chart" data-title="鉴权目标如何来自路径、完整正文与嵌入凭据"></figure>

普通路由若从路径取到 `collection`，用一个 `collection_key_t` 和 key 去认证。若没有，则向 `handle_authentication` 保留空名和当前 key，再由匹配器判断是否可通行；不等于直接通过。健康路由的通过分支绕开了文档鉴权，但其他管理资源按具体 actions。

`post_create_collection` 的目标名才在正文里，所以 `get_collections_for_auth` 单独解析其 JSON 名字。`post_multi_search` 要在 body 完整时匹配多个子请求，先在 `process_request` 调用鉴权；有 `preset` 时采用已保存的预设或请求体构造查询；每个子项可以有独立的 `collection`，还有可能单独的 `x-typesense-api-key`，缺省继承则也要正确解释；授权后，嵌入参数准备为逐项列表，一级不是只验证一个集合就放行其它集合。

这给出方法名/handler 的“类型”与 `path` 或附加 JSON 的依赖顺序：正文越晚到，可验证目标越晚齐；内部配置能成目标不代表外面一条 key 通过了别的 action。因此应用 `401/403` 及 `404` 不能都归类为解析错，也不能因能列出名字就落实所有写权。

## 数据结构长什么样

### HTTP 请求不是单独的一串正文

`http_req` 内保存 `http_method`、`path_without_query`、`route_hash`、`params`、`embedded_params_vec`、`body` 和请求流相关大小/标志；`_req` 指原本 h2o 请求，可由生命周期事件中断，有 `data`、`start_ts`、`defer_timer` 等用于后续转交或重放工作。**查询、路由参数与嵌入鉴权值均有各自归属**：路径段被解码后加进参数，头中的鉴权值不是自动进普通 params；普通搜索检索目标与允许的字段来自何处，按注册和解析确定。`log_index` 让重放中的回调与日志位点有联系，不是一个 JSON 的字段计数器。请求在某线程还没完成，并不保证用户在原连接里还能一直看到这些中间状态；实际能否写回由 `http_res` 的生命周期协调。

`http_res` 有状态码、正文、content type、`final`、`is_alive`、生成器指针以及与等待者配合的 mutex / condition_variable / ready。`set_200`、`set_201` 或可增补的 set 可更新状态；一个业务处理返回 false 可能伴随错误状态，也可能之前已显式发送。`final` 和 `last_chunk_aggregate` **并不属于同一个状态机**：前者是响应阶段，后者是输入尾段；实际异步发送器还要结合原请求是否有异步输入、路由设置和 HTTP 版本确认 `is_req_early_exit`。异步请求让发送站知道按数据段继续，而普通处理则可能在一批内容准备好后直接交回包。发送端对这些条件的选择会改变调用与终止的处理，不代表自己创建了持久日志。

### 三种转交对象保持不同所有权

`async_req_res_t` 保留 `shared_ptr` 给 req/res，并持有独立 `res_state` 取代跨线程竞争后直接改原 h2o 对象。其 `destroy_after_use` 明确生成此消息包是否需由收到消息后释放；构建时若原对象已死或没有生成器，就不过早假写回原生请求。`deferred_req_res_t` 持请求、response 与 server，用在延后准备调用的定时事件中，`defer_processing_t` 包含等待时长并可交给消息分发者。不同包装均有拆包释放点，不能仅凭都叫 async 指针就随用处相互替换。

内存中的 `stream_response_state_t` 由 h2o 请求、响应模式与复制后的正文组成；完整定义在外部或依赖中，本页按可见的构造及发送读取它使用到的字段。图里把实际 4xx/5xx 看作响应代码，但不是所有异步回调都提供同一种终态。对笔误或过期生成器在日志里的存在，仅能说明原处理路径分支，不等于已调用原生发送。

## 怎么实现的

### 注册表配置的影响及不存在的通用 dispatch 表

主程序装载路由时路由没有额外列出贯穿所有动作的 `post_document` 统一规则；每个条目明确给函数指针和流选项。导入路由注册时真的把 `async_req`、`async_res` 都设真，导出一般返回多段数据和异步回包；像创建和普通搜索保持默认标志。有些核心动作函数并未在主入口路由出现，不能据此称其已对外暴露。要扩口需注册及适配对应路由参数与权限，而不是添加一个只存在定义的处理函数名即可。

普通动作的 `handler` 可能是类型不同、但共享 `http_req`/`http_res` 入参的函数。调度无需根据路径名重新猜测动作；只要已解析的数据交给正确的指针。但是不同具体实现的初始化先后，服务启动中或直接测试调用的状态并未被当成生产主入口。这里先只覆盖当前 master 表，附属数据源或其它版本差别需单看集成。

### 分派写读不只是一条 if/else 注释

`process_request` 中先处理 `multi_search` 的正文授权；然后用 `is_write_request` 判定目的。明显写方法除 GET 外一般算写，尤其集合文档创建/drop；多搜索和 operations 被单独列入例外。这里的 `write` 是走 Raft 复制和状态应用，**读是否可看到最新或有没有副本、多搜索信息来自哪个统计窗口，又是另一层**。不能以健康路径绕过就绪检查推论其背后不读取服务状态。

`replication_state->write(request,response)` 在入口还判断是否为 leader，写内存或拒绝/重定向的流程由 `raft_server.cpp` 完成；正例是它把写提交给 `braft::Task` 后由 `on_apply` 调度，但具体的同步返回和字段索引完成不等价。非写处理启动 app 线程池：取实际 `rpath->handler` 调用，结果可另由消息发回。**接收与调度所在的 H2O 线程、执行应用的线程池、后台复制与字段索引工作应分别看；**不能把同一个 HTTP 回包当作各层事务共同完成。

### `handle_authentication` 和 `auth_key_matches` 边界

本地 `handle_authentication` 调 `get_collections_for_auth` 得到 `collections` 与 `embedded_params_vec`。如果两个列表的长度不同，会记录错误并返回失败；否则以实际 route 的动作和 key 核验，最后以布尔回传。`auth_key_matches` 的管理实现在其他专项，页只引它在分发链的位置，不把带一个 key 的请求统一当管理员，也不过早推断可能未读部分的管理矩阵细节。

`get_collections_for_auth` 为创建集合读取正文，为多搜索读取预设或子请求并把每项 key 放进去。嵌套对象不满足时可能留空记录但长度对齐；不是一个 malformed body 都能进入业务。凭据缺省用传入的 key，路径集合在内部不能从外层一段未授权的 JSON 里**随意**覆盖。这条流程只有从明确的认证处理读到。`post_create_collection` 另走 `create_collection`，能够返回一条主记录摘要；授权阶段能分析出名字，只是实际建表前的条件，不能当集合已经存在。

### 接收正文、拼接、进展与重复调用

`catch_all_handler` 先设 `req->write_req.cb=async_req_cb`、保存 generator、推进部分实体。回调将这次到达的 byte 拼到 `request->body`，计入实际 chunk_len；H2O 2 的小回调往往需要累积到 stream window 才可触发处理器，HTTP 1 路径也会按条件申请继续；`is_end_stream` 使此次输入可被处理。无更多输入就继续凑，流式则会依 `async_req` 多轮调用 handler。`async_req_cb` 自己只是准备与转发，不保证每个字节都被一个业务记录消费；导入 handler 才对换行、记录边界和待处理片段负责。

退包是在业务线程和 HTTP 写线程间共享相同的响应对象，所以 `http_res` 有 mutex，通知等待者避免原对象已经释放时仍唤醒。`stream_response` 除普通输出状态，还覆盖早退出、空元素非终态让 generator 继续、是否请求开始。它并不是所有结果的持久化入口。真正等待来自 `http_res` 条件变量与 req notify 的显式协作，业务返回真不把网络写和复制应用变成同一原子过程。

### 响应终止的条件与读错误如何呈现

一个返回 bool 的 handler 说 false，可能是非法正文时的 `res->set_400`，也可能是响应的状态用 set 后先返回，再由业务给最终 body。像 `post_import_documents` 会亲自调用 `stream_response` 传出已切好的多批结果；普通处理则由调度代码在 `!rpath->async_res` 时封装消息，把结果交出。错误可能在真实 HTTP 层提前 400、真正的路由没有核验成功引起的 401、就绪检查引起的 503，或在异步路由控制中的业务码。只看一个代码无法知道哪一个阶段阻断；应当按网络层记录对应。

`on_stream_response_message` 在响应仍存活时发送；若请求已结束或生成器已释放，则唤醒可能仍在等待的请求与响应，避免向已经失效的原生对象硬写。这个分支与拒绝一个非法字段、发出业务错误回包不是同一种错误。

### 不同请求返回不正确时如何划分原因

读搜索可返回没有结果或业务错误，这不等于 HTTP 路由未找到或没有正确方法；如果响应已经给出某页 JSON，这并不说明先前发出的所有写入都已应用或可供后续事务读取。创建集合时，不能仅凭键已由客户端发出，就认定目标名称解析成功或写入已持久保存。

某项删除若在查找文档或切入集合时出错，需要依据调用的位置解释这是路由失败、入参失败还是实际业务失败。`get_export_documents` 则读文档并逐步多次回包，即使一次大片数据还在输送，回包头已可建立。流式回包状态码未必给出之后所有行是否成功读取，网络中途断开也是不同证据。

### 延时常与消息、复制写之间的分工

`defer_processing` 对已有定时器会解除，安排回调把 handler 交线程池；如果事件循环已退出则标死并通知，避免消息长期等待。此机制是延迟控制，非自动将写操作变成 durable 后台。回消息 `on_request_proceed_message` 若原 req 已结束会唤醒/通知，否则请求更多输入；与 `on_stream_response_message` 方向不同，一个是读下一段，一个是发回包。不要用已接收的数量去判已成功写入或全部导出。

先说路由与事件、再观察输入和操作参数，最后才判断可以返回什么。仅 `handler` 名有某动作，不能省去连接层或排队状态的边界。业务实现应当让调用者看到其承诺的响应，而代码中不同的具体 handler 各自决定实际 status/body；一致性的更高要求还须在相对这些异步事件的版本策略下验证。

## 一次操作里数据怎么变

拿一条已授权的 GET 文档搜索说明。套接字把完整 HTTP 输入送来，捕获处理先解析方法路径与查询并提出 route_hash：GET `/collections/<名字>/documents/search` 命中对应读搜索，不从 POST 集合同字的动作试错。查询权限对象后构造请求交给线程池，搜索处理把文字、范围等查询条件送下层；如果存在合理调用参数，得到页结果及 took，一路只回给客户端。没有权的人则得到鉴权被拒，无论有能力从路径猜出集合名；如果节点尚未达到对应门槛，可能先由 503 提示；不能再把它当故障只有搜索语句解析错误。有权限与目标可用，也只是开始实际业务查询，不能承诺若干结果的稳定排名或写入可见性。

导入走另一条。开始时 HTTP 客户端把一组记录以多行JSON呈现在流中，当前到达的字节可能尚未攒够调用窗口。分派最终把请求送复制写入口，提交后应用日志才触发文档创建和更多索引处理，一个正在等待结果的客户端可能先收到分批已处理情况，未能解析的条目有独立状态和错误。它不像 GET 搜索直接返回已查出的某个页，也不能把一次输入段收到、或整个 HTTP 响应处理完成，都直接等同持久保存和字段索引全部就绪。它更符合单一请求关联多个分块、回告也未全部成功的过程。

对于导出或大结果，即使开头若干行在客户端已经可见，断流也可能发生于后续分片。业务判定 `final` 与断网释放在不同层，不能用简短的 200 头把传输判为完整。开发调用要分别保留行的前缀与结束情况，并把数量缺失当未知，而不是给自己补零。不同操作如何分段、何时结束，还取决于具体 handler 与实际进出口通道，不由一份统一的服务菜单提前代答。

## 关键取舍

- **单线程事件循环做接收与发送调度，线程池执行业务。** 请求正文、长搜索和流式传输可以逐步处理，不必在接收事件中完成所有计算；代价是跨线程共享响应、请求已死检查、消息包所有权及原生 generator 需要单独维护。普通读取是相关线程池，写有复制通道，不同功能并不共享同一个并发队列。
- **读/写是否先做就绪检查强调实时性，保留明确例外。** 普通读写能在版本基准未达门槛时拒绝，管理或健康监测仍可报告状态。某个写方法名看起来轻松并不会因此走普通读取，贴上 operations 也会改其分类；使用者需要自有重试和观测区分 HTTP 错误与业务结果，而不能靠笼统统计。
- **完整正文定时授权与流式输入，换趁早处理或精确目标。** 普通路由可从路径定位目标，创建与多搜索不得不看内容；大正文可以分片提前进入处理又不丢上下文。代价是授权时机、EOF、错位参数和流式回包各有状态，字段返回或某一包 success 不能盖过没有读到完整界限时的缺失结论。

## 边界与常见误解

- **“每个 POST 都提交 Raft 并等全部索引写完，GET 总是从强一致已应用快照读。”** `is_write_request` 对写入及读的判定是有例外的（尤其是健康、指标、operations 和多重搜索），业务处理也非自动等于一个事务。方法、路由行为和执行状态应分别看；HTTP 响应存在不等于后台事务和副本全都达到。
- **“统一鉴权先看 URL，handler 返回 true 就说明响应已经发完了。”** 创建名字和多搜索正文是授权依据，不能跳过正文，也不可只验第一个子请求。返回 bool 与异步输出独立，错误已写回时也可能返回 false；`async_req`、`async_res`、输入尾段和响应终态不是一枚旗。
- **“路径段匹配有通配，任意方法与不存在的处理器也能叫到文档索引。”** `find_route` 检查同段数、同方法和参数通配，失败时在 HTTP 层返回未找到。其次仍可能因就绪、鉴权、结构或内容失败，不能看到路由存在就认为所有请求都可执行。
- **“多处都能叫异步，延时对象、回包对象、请求流与重建任务应能任意替换线程。”** `deferred_req_res_t` 衍生定时事件、回包搬出 `res_state`、请求通过 `on_request_proceed_message` 续读是不同方向；复制日志/批处理和字段写入也有各自阶段。生命周期结束可能使发送跳过或触发等待者释放，不意味着已经完成了承诺的写。

## 源码落点

- `src/main/typesense_server.cpp`：`master_server_routes` 的注册方法、路由和输入/响应 flags；`src/http_server.cpp`：`catch_all_handler`、`find_route`、`is_write_request`、`async_req_cb`、`process_request`、`stream_response`、消息分发及响应包装。
- `include/http_server.h` 与 `include/http_data.h`：`deferred_req_res_t`、`async_req_res_t`、`HttpServer`、`ROUTE_CODES`、`http_req`/`http_res` 与字段；外部库的完整类型未假定可从本地头补全。
- `src/core_api.cpp`：`handle_authentication`、`get_collections_for_auth`、`post_create_collection`、导入与搜索、导出、健康与统计；`src/raft_server.cpp`：普通写入口到应用、跟随者转发，有三方边界。

## 参考

- [Typesense 主服务路由表](https://github.com/typesense/typesense/blob/main/src/main/typesense_server.cpp)：各资源、动态路径与流选项。
- [Typesense HTTP 分派、认证时机和回包](https://github.com/typesense/typesense/blob/main/src/http_server.cpp)：接收、就绪、请求进出与流式协议。
- [Typesense API 处理入口](https://github.com/typesense/typesense/blob/main/src/core_api.cpp)：权限目标提取、创建、搜索、导入和导出处理。
- [Typesense Raft 写入口](https://github.com/typesense/typesense/blob/main/src/raft_server.cpp)：写导向 leader、提交日志和 apply 边界的直接路径。

## 与主核 / AI 的关系

应用和模型通常以文本 JSON 结果接入检索服务，REST 层整合了正文打包、鉴权与回传。不能因第一块结果返回就给模型补一整组未确认的命中，需保留连接结束、错误结构、异步工作状态并验证输入文档。前者是协议可用，后者才是检索可信度和存储可见证据，不宜混成一句「调用生成检索工具接口」。


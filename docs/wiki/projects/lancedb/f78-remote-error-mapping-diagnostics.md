---
project: lancedb
feature: remote-error-mapping-diagnostics
title: 远端错误映射与诊断信息
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/error.rs
    symbols: [Error, HttpErrorDetails, RemoteResourceIdentity, RemoteErrorMetadata, HttpErrorSource, JobFailure, parse_flight_resource_identity, status_code, http_error_details, remote_error_metadata]
  - path: rust/lancedb/src/remote/client.rs
    symbols: [RestfulLanceDbClient, check_response, send_logging, send_suppressing_body, log_request, redact_sensitive_headers, extract_request_id, RequestResultExt]
  - path: rust/lancedb/src/remote/retry.rs
    symbols: [RetryCounter, RetryConfig]
  - path: rust/lancedb/src/remote/sql.rs
    symbols: [sql_status_error, sql_flight_error, sql_error, cancellation_status_is_ambiguous]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [handle_table_not_found, should_invalidate_cache_for_status]
  - path: rust/lancedb/src/remote/db.rs
    symbols: [server_info, open_job, cancel_job]
  - path: python/src/error.rs
    symbols: [infer_error, http_from_rust_error, new_py_http_error, new_py_sql_error, new_py_sql_resource_error, sql_has_resource_error, grpc_code_to_http_status, is_transport_error]
  - path: python/python/lancedb/remote/errors.py
    symbols: [HttpError, SqlError, _http_error_class, ConflictError, AlreadyExistsError, SqlColumnNotFoundError, TableNotFoundError, RetryError]
---

# 远端错误映射与诊断信息

## 先讲个场景

一次对远端集群的调用失败了。调用方想知道三件事：这是不是自己写错了参数、是不是权限不够、是不是服务暂时不可用；如果要找服务端日志，该报哪个请求编号；有没有留下敏感信息被写进日志或塞进错误消息。客户端的三层代码各自回答其中一段。传输层把 HTTP 响应、状态码和响应头收下来，生成一个保留原始状态的错误；这一层不按消息猜意思，而是把服务端通过头字段送来的分类与关联编号单独保存。再往上，`remote/table.rs`、`remote/job.rs`、`remote/sql.rs` 这些调用方按自己和这个接口的协议，把其中一部分翻成专门的错误变体，比如表不存在、作业不存在、SQL 失败。最后，`python/src/error.rs` 与 `lancedb/remote/errors.py` 按状态码与机器可读的错误码再挑出 Python 里的具体异常类。理解了这三段，才能看懂为什么同一个 404 有时是 `TableNotFound`，有时只是一般 HTTP 错误；也才能理解，排障靠的是编号、状态码和结构化字段，而不是从消息文本里猜。

<figure class="wiki-viz" data-viz="lancedb-error-trace-path" data-kind="trace-path" data-title="一次失败请求的错误信息生成轨迹"></figure>

## 一句话职责

把一个远端调用失败的原始状态保存成可编程查询的结构——HTTP 状态码、请求编号、服务端错误码、资源身份、作业编号与服务端构建信息——并让每个调用点决定要不要把它翻成更具体的错误变体；日志与错误文本在离开客户端之前先对敏感请求头做标记，不靠删改错误来兜底。

## 机制是什么

`Error` 是一个集中定义全部失败形态的枚举。和远端诊断有关的是四个变体：`Http` 保存传输层的一切，带请求编号、可选状态码与一个错误来源；`Retry` 是重试耗尽后的包装，同样带状态码和请求编号；`Sql` 保留 gRPC 状态码与服务端元数据；`JobFailed` 携带 `JobFailure`，其 `source` 可能是上面任一个。另外 `TableNotFound` 与 `JobNotFound` 把原始的 `Http` 错误放在 `source` 里，而不是另起一套字段。于是判断“这个错误有没有状态码”“有没有服务端分类”时，不能只看最外层变体，要顺着 `source` 往下找，`status_code`、`remote_error_metadata` 就是做这件事的两个方法。

客户端把“诊断”分成两层：一层是语义，出现在变体类型和 Python 异常类上；另一层是相关性，留在字段里。相关性字段在 Rust 侧统一收进 `RemoteErrorMetadata`，被 `Error::remote_error_metadata` 暴露；HTTP 通道从响应头解析，Flight 通道从 gRPC 状态的元数据里解析。请求编号不属于这两个通道的服务端字段，它是客户端为每一次请求生成的：HTTP 在 `extract_request_id` 里处理，Flight 在 `SqlClientInner` 与 `stream.rs` 里每个动作单独 `Uuid::new_v4()`。

日志这一侧单独由 `LogRequest` 与 `redact_sensitive_headers` 负责：在打印之前把 `authorization`、`proxy-authorization`、`cookie`、`set-cookie`、`x-api-key` 这些头标记为敏感，这样调试输出里的 `Debug` 呈现只显示 `Sensitive`。这个机制并不抹掉响应体里的内容，也不改写错误文本。

## 数据结构长什么样

`RemoteErrorMetadata` 有五个字段，全部是可选：`server: Option<ServerBuildInfo>`、`error_code: Option<String>`、`job_id: Option<String>`、`job_request_id: Option<String>`、`resource: Option<RemoteResourceIdentity>`。字段注释写得很清楚：服务端没有提供就是缺席，诊断文本永远不被用来推断错误码或作业身份。`HttpErrorDetails` 是另一套结构化信息：`error_code`、`resource_kind`、`resource_name`、`namespace_path`。它只能从响应体里可靠的 JSON 解析出来，老服务端不返回它时 `http_error_details()` 直接给 `None`。`RemoteResourceIdentity` 是 `kind`、`name`、`namespace_path` 三元组，Flight 通道通过它告诉客户端哪个资源出了问题。

| 对象 | 从哪里来 | 包含什么 | 谁会读 |
|---|---|---|---|
| `RemoteErrorMetadata` | HTTP 响应头或 Flight 状态元数据 | 构建信息、错误码、作业与请求编号、资源身份 | Rust 的 `remote_error_metadata()`、Python 转换器 |
| `HttpErrorDetails` | 响应体 JSON（可缺） | 错误码与资源的三个字段 | `http_error_details()`、Python 转换器 |
| `RemoteResourceIdentity` | Flight 的 base64 编码 JSON 头 | 资源类型、名称、命名空间 | Python 的 SQL 资源异常 |
| `JobFailure` | `JobFailed` 里的失败载荷 | 阶段、消息、traceback、可重试、SQL 作业编号、来源 | 作业等待者与 Python 异常 |

这几层之间靠引用而不是复制连在一起。`HttpErrorSource` 内部同时握着解析后的消息、可选的 `HttpErrorDetails` 与已经整理好的 `RemoteErrorMetadata`；它被放进盒装的错误来源里随 `Error::Http` 一起移动。`TableNotFound` 与 `JobNotFound` 不定义自己的状态码字段，只把那个 `Http` 错误整个放进入口的来源位置；要读状态码时由方法沿着来源找下去。`JobFailure` 的来源是共享的 `Arc<Error>`，因为同一个失败可能交给多个等待者，错误本身又不能按值复制，注释说明这样失败可以共享同一份来源。表中每个对象都只回答自己那一栏的问题：元数据管“去哪里查、是哪一类”，细节管“具体是哪个资源”，失败载荷管“这个作业怎么失败的”，谁都不企图把另外两层的内容吞进来。

HTTP 响应头到 `RemoteErrorMetadata` 的映射是固定的五个文件名：`x-lancedb-server-build` 里放一段 JSON，能解析才变成 `ServerBuildInfo`；`x-lancedb-error-code` 直接作 `error_code`；`x-lancedb-sql-job-id` 作 `job_id`；`x-job-request-id` 作 `job_request_id`，它与 `x-request-id` 不是同一个东西；`x-lancedb-resource` 是 URL 安全、无填充的 base64，解码成 JSON 后得到 `FlightResourceIdentity`。Flight 通道的对应头里，构建信息换成了二进制头 `x-lancedb-server-build-bin`，其余四个名字相同但走 gRPC 元数据的字符串或二进制接口。

这些字段在结构里互相独立，一个缺席不影响另一个。`from_headers` 取头时对每个名子单独做到“取出来、能当字符串就用、否则忽略”，任何一个解析失败都不会让整个错误构造失败；`sql_status_error` 里的 `header` 闭包还多过滤了空字符串，空值等于没给。`HttpErrorDetails` 与它并排放着，是为了区分两种来路：前者来自响应头，后者来自响应体 JSON；同一个错误可能只有其中一处有值。两层里的错误码如果都有，Python 转换器优先采用元数据里的那份；细节里的资源标识则一份也没有时由元数据里的 `resource` 顶上。

<figure class="wiki-viz" data-viz="lancedb-error-struct-layout" data-kind="struct-layout" data-title="远端错误的结构：编号、状态码与消息各自在哪"></figure>

## 怎么实现的

### 一是 `Error` 枚举把远端失败分成四种形状

`Error::Http` 是传输层通用形态，带 `source`、`request_id`、`status_code`。状态码允许缺席，因为连接失败没有响应，响应成功而解码失败也没有状态码。`Error::Retry` 与它类似，但多了三类失败计数与三类上限，显示文本把它们全部列出来。`Error::Sql` 是 Flight SQL 专用形态，带 `message`、`request_id`、`grpc_code: i32` 与一个盒装的 `RemoteErrorMetadata`，显示时把消息和请求编号拼成一行。`Error::TableNotFound` 与 `Error::JobNotFound` 只有名字和来源；它们的圆括号里拼的是来源错误的描述，而来源本身就是上面的 `Http`，所以调用方可以一路回溯到原始状态码。

### 二是 `status_code` 与 `remote_error_metadata` 顺着来源链找

`Error::status_code` 对 `Http` 与 `Retry` 直接返回各自的状态码；对 `TableNotFound` 与 `JobNotFound` 把来源里的 `Http` 找出来转交；对 `JobFailed` 则看 `failure.source` 是否还留着错误。其它变体返回 `None`。`remote_error_metadata` 的处理更宽：`Http` 从 `HttpErrorSource` 取元数据，`Retry` 递归来源，`TableNotFound` 与 `JobNotFound` 从来源取，`JobFailed` 走失败里的来源，`Sql` 直接返回其中的元数据。`http_error_details` 只认 `Http` 与 `Retry`，对由 404 翻出来的 `TableNotFound` 不穿透，因为那条路径上的细节另有去处：Python 转换器在处理表不存在时自己再查一次源错误。

### 三是 HTTP 响应失败时的组装顺序

`RestfulLanceDbClient::check_response` 先看状态是否成功，是就原样放行。不成功时用 `response.headers()` 调一次 `RemoteErrorMetadata::from_headers`，这步必须在读出响应体之前完成，因为 `response.text()` 会把头一起消耗掉。然后尝试取文本：取到了就以“状态行加正文”为初稿交给 `HttpErrorSource::new`，取不到就只以状态行描述实例化。最后包进 `Error::Http`，带上调用方传进来的 `request_id` 和刚记下的状态码。`RequestResultExt::err_to_http` 用于 `reqwest::Result`：这一类没有“响应”，因此状态码从 `err.status()` 取、常常为空。

`HttpErrorSource::new` 的内部次序值得画出来。它先用 JSON 解析响应体；如果解析出带 `resource` 的形状，就生成 `HttpErrorDetails`。缺失的 `server` 会尝试从 JSON 的 `"server"` 字段补上。如果来自响应头的 `error_code` 已经存在，消息主体改用 JSON 里的 `"error"` 字段，否则沿用传入的状态行加全文。最后若拿到了构建信息，就把 `[server: …]` 缀到消息末尾。老服务端的响应体没有这些结构时，细节为空，消息保留原始文本——这正是单测 `check_response_keeps_legacy_body_as_generic_http_error` 保护的行为。

### 四是请求编号怎么产生与保留

普通 HTTP 路径里 `send_logging` 先调用 `extract_request_id`：请求头集合里已经有 `x-request-id` 就沿用，否则生成一个 v4 UUID 并写回去。日志打印、每次重放以及最后返回给调用方的编号都是这一个值。`send_with_retry` 在进入循环前把带编号的请求构建出来取出编号，循环里每次重放都 `set_request_id` 回同一个值，所以重试多次后看到的所有日志与 `Retry` 错误里的请求编号相同。Flight SQL 的路径不同：每个动作（提交、轮询状态、打开端点、取消）分别生成一个 v4 UUID，没有跨动作复用；客户端在响应头里的 `x-lancedb-sql-job-id` 或错误元数据的 `job_request_id` 才是服务端侧用来关联那一次执行的编号。

### 五是在失败之前先把敏感头标成不可打印

`redact_sensitive_headers` 遍历一个固定名单：`authorization`、`proxy-authorization`、`cookie`、`set-cookie`、`x-api-key`。命中后并不删除头，只把它标为敏感——`HeaderValue` 被 `set_sensitive(true)` 之后，`Debug` 打印只输出 `Sensitive`，而请求发送时值不变。`default_headers` 构造静态头时就给 `x-api-key` 调用了 `set_sensitive(true)`，并在末尾对整份头集合再调用一次这个函数；`send_logging` 在请求已加好动态头后也调用它；`send_with_retry` 的每一次重放都会走到这里。`log_request` 在 `Debug` 级别下打印请求，因而依赖这个标记来决定能不能打印 401 响应带走的鉴权凭证；`send_suppressing_body` 则连请求体都不进入日志。要注意这与 `RemoteErrorMetadata` 无关：错误文本里的服务端消息原样保留，`normalize` 不做任何过滤。

### 六是重试包装往返用的是最后一次失败

`RetryCounter::check_out_of_retries` 在任意一类计数达到上限时构造 `Error::Retry`，把最后一次失败的 `source` 与从中取出的状态码放进去。`increment_from_error` 只对 `Error::Http` 里的 `reqwest::Error` 分类：连接错误计连接，超时、读体、解码错误计读，其余计请求。因此重试耗尽后调用方可以同时看到“试了几次”和最后一次响应的状态码，也可以顺着来源拿到结构化细节。Flight SQL 侧的轮询不在这个计数器里：`poll_continuation` 对超时与 `DeadlineExceeded`、`Unavailable` 两类状态按读重试预算自行循环，最后一次性转成 `sql_status_error` 或超时文本。

### 七是 HTTP 与 Flight 两条通道各自怎样读服务端分类

HTTP 的五个元数据头都由 `RemoteErrorMetadata::from_headers` 读取，无法当字符串的忽略，资源身份必须 base64 解码再 JSON 反序列化成功才生效。Flight 的 `sql_status_error` 不读响应头，因为这里没有 HTTP 响应对象；它从 `tonic::Status::metadata` 里按名字取值，二进制构建信息单独走 `get_bin("x-lancedb-server-build-bin")`。两者把结果填进同一个 `RemoteErrorMetadata` 结构，于是 Python 侧不需要知道错误原来源自哪条通道。

### 八是恢复后的错误变体与 Python 类的分派

Python 侧先看 Rust 变体，再在几个变体内部细化。`infer_error` 把 `Http` 变成 `lancedb.remote.errors.HttpError`，传进去的 message 在服务端已给 `error_code` 时采用源错误的 `to_string()`（即不含外层 “Http error: (request_id=…)” 前缀的那个），否则用整个错误的文本。`TableNotFound` 先检查来源：如果有结构化细节或元数据里的错误码，走 `HttpError` 及其子类，否则退回固定的 `TableNotFoundError`；`JobFailed` 若其来源是 `Sql`，先把那个 SQL 错误构造出来再设成异常的 `__cause__`。`Sql` 则直接交给 `new_py_sql_error`。

`HttpError.__new__` 看四个输入决定具体类：有错误码时，400 的 `column_not_found` 与 `schema_mismatch` 分别落到 `ColumnNotFoundError` 与 `SchemaMismatchError`；404 的 `table_not_found`、`reference_not_found` 落到 `TableNotFoundError` 与 `ReferenceNotFoundError`；`already_exists` 无论状态码都落到 `AlreadyExistsError`；409 落到 `ConflictError`；错误码为 `not_found` 且带资源类型时，再按 `secret`、`function`、`namespace` 挑出对应的未找到类。其它组合仍旧是 `HttpError`。`SqlError` 只在同时满足 gRPC 状态码与错误码的已知对子时才细分成 SQL 专属子类：3 配 `column_not_found` 或 `schema_mismatch`、5 配 `table_not_found` 或 `reference_not_found`；代码注释与文档都写明消息文本从不参与选类。

<figure class="wiki-viz" data-viz="lancedb-error-status-matrix" data-kind="matrix-grid" data-title="状态码与错误码决定客户端异常类别"></figure>

### 九是 Python 侧怎样保留跨边界的诊断字段

`new_py_http_error` 在元数据与细节两处都能取到错误码时，优先用元数据里的 `error_code`。资源三字段从细节里取。传输错误布尔值由 `is_transport_error` 沿着来源链寻找 `reqwest::Error`，只要命中连接、超时、请求构建、读体或解码中的任何一种就为真；它被单独保留是因为仅凭状态码为空无法区分“传输层失败”和“格式错误的作业响应”。此外 `job_id` 与 `job_request_id` 也从元数据透传，作业在隔离的 SQL 工作进程中执行时，这两个编号对定位是哪次执行、由谁负责很重要。

SQL 侧还有一条特定的路。`sql_has_resource_error` 要求元数据里同时有 `resource`，并且 gRPC 码与错误码是 `not_found` 配 5 或 `already_exists` 配 6。命中时不构造 `SqlError`，而是调用 `HttpError` 的构造器，把 gRPC 码通过 `grpc_code_to_http_status` 换成可展示的状态数字：3 换 400、5 换 404、6 换 409、7 换 403、9 换 400、12 换 501，其它码不换；同时把资源三字段一起传进去。因此 `FunctionNotFoundError`、`NamespaceNotFoundError` 这类类在 SQL 通道上也可能出现，而它们的 `error_code`、`status_code` 是客户端换算的等价形式，不是服务端发过 HTTP 响应。

### 十是调用方按协议选择的额外分类

传输层统一，不代表每一层都只看状态码。`remote/db.rs` 里的 `server_info` 把 `GET /v1/server/info` 的 404 翻成 `NotSupported` 并注明“需要更新的服务端”；`open_job` 把描述接口的 404 翻成 `JobNotFound`；`cancel_job` 把 404 当成假而不当成错误。`remote/job.rs` 里的 API 调用在请求成功但响应体不合形状时，构造的是请求编号清楚、状态码为空的 `Error::Http`，消息写明缺什么，比如“job retry response omitted the successor job_id”。建表路径与 blob 路径还有文本级判据，例如 400 且正文含 “already exists” 才归为已存在，否则变成 `InvalidInput`；预签名读取则把 401、403 视为“链接过期”。实现中还出现 `not idempotent and 5xx` 这类按幂等性收集问题的位置，同样的状态码在不同接口上是否算可重试，要看该接口的注释与测试。

## 一次操作里数据怎么变

设想调用方发起的是一次会返回 404 的结构化资源错误。**发送前**：请求头集合已完成静态头与动态头的合并，鉴权头被标成敏感；未带请求编号的会先得到一个新编号，带着编号日志被包装成“发送请求并带请求编号”。**收到响应**：`check_response` 读状态码为 404，此时还没读响应体，因此它先从头里读出 `x-lancedb-error-code`、`x-lancedb-server-build`、`x-job-request-id` 等元数据。**读出正文**：`text()` 消耗响应；JSON 解析成功后 `HttpErrorSource::new` 提取资源细节，并从正文补上缺失的构建信息、用 `error` 字段作更精简的消息。**形成错误**：`Error::Http` 带上原始请求编号、状态码 404 与这个来源；如果调用方是打开表或打开作业，这个错误会被装进 `TableNotFound` 或 `JobNotFound` 的来源里。**向上报告**：代码调用 `status_code()` 时穿透外层拿到 404；调 `remote_error_metadata()` 拿到完整的元数据；调 `http_error_details()` 拿到资源细节。**出 Python 边界**：`infer_error` 把状态码、错误码、资源字段、请求与作业编号作为参数传给 `HttpError` 的构造器，`__new__` 按错误码选子类，例如错误码为 `not_found` 且资源类型是 `function` 时变成函数未找到异常。**之后**：调用方拿着异常里的 `request_id` 去服务端日志里对号，用 `resource_name` 与自己发的请求核对，整个过程消息文本只是附带品。

如果是 Flight SQL 失败，顺序类似但字段来源不同：`sql_status_error` 从 gRPC 状态里取出二进制构建信息并把它塞进消息，把状态码原值放到 `grpc_code`，把四个字符串元数据填进 `RemoteErrorMetadata`，再组装成 `Error::Sql`。Python 转换时若发现资源身份加匹配的 `not_found`，就把 `grpc_code` 映射成可读的 404 放进 `HttpError` 子类的状态码属性，`grpc_code` 本身不进入这个分支的构造函数。若还有作业编号，Rust 侧会改用 `JobFailed` 包装：`failure` 里放消息与 `sql_job_id`，`source` 指向那份 `Sql` 错误；Python 侧先造 `JobFailedError`，再把由同一份 `Sql` 构造出的 SQL 异常挂到 `__cause__` 上，于是外层带作业编号、内层带当前请求与资源细节。

这三条路径最后都落到同一个检查清单上：先看是否终止类错误（`TableNotFound`、`JobNotFound`、`NotSupported`、`JobFailed`、`JobCancelled`），再看结构化的分类字段，最后才看消息文本。凡是服务端没有给出的字段，在错误对象上都保持为空，调用方不应假装从别处推出来；凡是客户端换算出来的（例如 Python SQL 资源异常里的 HTTP 风格状态码），文档与注释里都注明是换算值而不是响应。

## 关键取舍

- **只按状态码和机器可读错误码分类，不解析消息文本。** 好处是描述性消息随便改都不会改变客户端类型；代价是老服务端没有错误码时只能停在宽泛的 `HttpError`，细节得去正文里看。
- **相关性字段单独放，缺席就是缺席。** 元数据里每个字段都可选，没有服务端喂它就不编造。代价是调用方要么自己判断 `None`，要么像 Python 侧那样在细节与头两处都找。
- **重试不换编号。** HTTP 通道整组重放沿用同一个请求编号，排障时服务端能把多个尝试串起来；代价是不能用编号区分同一逻辑调用的第几次重放。Flight SQL 反过来给每个动作一个新编号，服务端关联要用 `x-request-id` 之外的 `job_request_id`。
- **Flight 的 gRPC 码只是保留，不做跨协议转换。** Rust 侧 `Error::Sql` 的 `grpc_code` 是原值；只有 Python 侧在把错误升级成 HTTP 风格的资源异常时才用一张小表换算，映射有限，其它码保持为空状态码。
- **敏感头只标不删。** 好处是请求照常发送、日志里的 Debug 又不会漏出密钥；代价是这个保护只覆盖固定名单和 `Debug` 呈现，响应体里如果本身回显了密钥，错误消息照样带着。
- **细节靠来源链穿透，不给每个外层变体复制一遍。** 同一个 404 既可能是 `Http` 也可能是 `TableNotFound`，调用方要用统一方法读字段；代价是 `http_error_details` 这类只认部分变体的读取器在翻型之后会给出 `None`，Python 侧因此单独处理了表不存在分支。

## 边界与常见误解

- **“状态码到错误类一一对应”不对。** `check_response` 对任何不成功状态都先给 `Error::Http`；把它变成 `TableNotFound`、`JobNotFound` 还是 `NotSupported` 是各调用点的事，例如 `server_info` 的 404 变成不支持，而 SQL 的 gRPC NotFound 只是保留在 `Sql` 里。
- **“请求编号就是作业编号”不对。** `x-request-id` 由客户端在 `extract_request_id` 里生成；`x-job-request-id` 是从服务端元数据里读出的、隔离 SQL 工作进程实际执行的请求；`job_id` 是作业编号。三者名字都带 request 或 job，含义与来源各不相同。
- **“`RemoteErrorMetadata` 独占全部细节”不对。** 命名空间路径、资源名称、资源类型只在 `HttpErrorDetails`（HTTP）或 `RemoteResourceIdentity`（Flight）里；元数据只有资源整体。两者的错误码来源也不同。
- **“敏感头被删除或替换”不对。** `redact_sensitive_headers` 只是调用 `set_sensitive(true)`，让 `Debug` 呈现隐藏值；HTTP 客户端发出去的头没有变。它也不作用在错误消息或响应体上。
- **“所有错误都靠 `to_string()` 分类”不对。** Rust 的方法与 Python 的 `__new__` 读的是枚举变体、`grpc_code`、`error_code`、`resource_kind` 与 `status_code`；测试明示消息文本不参与选类，极少数调用点的文本判断（如建表的 “already exists”）是局部例外，不是通用规则。
- **“Flight 的 SQL 资源异常状态码来自 HTTP 响应”不准确。** `grpc_code_to_http_status` 只是换算：3→400、5→404、6→409、7→403、9→400、12→501，其余返回空；而且只有 `sql_has_resource_error` 同时看到 `resource` 与两种已知错误码组合之一时才会走这条路，否则就是普通 `SqlError`。
- **“`x-lancedb-resource` 可以当普通字符串读”不对。** 它是 base64 编码的 JSON，解码或反序列化任一失败，资源身份就是 `None`，并不会抛出错误拖垮主错误。

## 源码落点

- [error.rs](<D:/opensource-repos/vector/lancedb/rust/lancedb/src/error.rs>)：`Error` 枚举中的 `Http`、`Retry`、`Sql`、`JobFailed`，`HttpErrorDetails`、`RemoteResourceIdentity`、`RemoteErrorMetadata`、`HttpErrorSource`、`JobFailure`、`parse_flight_resource_identity`、`status_code`、`http_error_details`、`remote_error_metadata`。
- [remote/client.rs](<D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/client.rs>)：`check_response`、`send_logging`、`send_with_retry`、`send_suppressing_body`、`log_request`、`extract_request_id`、`redact_sensitive_headers`、`RequestResultExt`。
- [remote/sql.rs](<D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/sql.rs>)：`sql_status_error`、`sql_flight_error`、`sql_error`、`poll_continuation`、`cancellation_status_is_ambiguous`。
- [remote/table.rs](<D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table.rs>) 与 [remote/db.rs](<D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/db.rs>)：`handle_table_not_found`、`should_invalidate_cache_for_status`、`server_info`、`open_job`、`cancel_job` 等按调用点吸收错误的例子。
- [python/src/error.rs](<D:/opensource-repos/vector/lancedb/python/src/error.rs>) 与 [remote/errors.py](<D:/opensource-repos/vector/lancedb/python/python/lancedb/remote/errors.py>)：`infer_error`、`new_py_http_error`、`new_py_sql_error`、`new_py_sql_resource_error`、`sql_has_resource_error`、`grpc_code_to_http_status`、`is_transport_error`、`_http_error_class` 以及各个异常类。

## 参考

- [RFC 7807：Problem Details for HTTP APIs](https://datatracker.ietf.org/doc/html/rfc7807)：结构化 HTTP 错误响应的通用背景，本仓的服务端自定义错误码放在 JSON 正文与头字段里。
- [gRPC 状态码](https://grpc.github.io/grpc/core/md_doc_statuscodes.html)：`Error::Sql` 保留 `grpc_code` 并据此在 Python 侧细分的依据。

## 与主核 / AI 的关系

远端错误是向量检索系统对外接触最多的一处接口：越依赖嵌入服务与远端计算，越需要让失败有可编程的内容，而不只是一句描述。这里的三层设计把“发生了什么”交给调用点按协议判断，把“能否重试”交给配置与状态码，把“到哪里查”交给请求编号与作业编号。对 AI 应用来说，建索引、刷新嵌入这些长任务的失败可能来自模型提供方、也可能来自集群侧，客户端只能告诉你它收到的分类与构建版本；远端构建信息让你知道是哪个服务端版本在报错，而不是由客户端推测原因。本地存储的 Lance 内核错误另有自己的变体，本页不涉及它的阈值与布局。

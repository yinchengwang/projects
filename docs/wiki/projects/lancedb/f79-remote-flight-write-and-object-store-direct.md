---
project: lancedb
feature: remote-flight-write-and-object-store-direct
title: 远端数据通道：上传预算、http 交接与对象存储直读
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/remote/table/insert.rs
    symbols: [RemoteWriteExec, WriteOp, WriteResult, stream_as_http_body, send_multipart_chunked, send_one_part]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [RemoteTable, add, add_single_partition, execute_multipart_inserts, fetch_blobs, fetch_blob_ranges]
  - path: rust/lancedb/src/remote/sql.rs
    symbols: [FlightClient, FlightRecordBatchStream, open_result_endpoint]
  - path: rust/lancedb/src/remote/client.rs
    symbols: [DEFAULT_BLOB_PRESIGN_THRESHOLD_BYTES, send_object_store, OBJECT_STORE_MAX_ATTEMPTS]
  - path: rust/lancedb/src/remote/table/blobs.rs
    symbols: [BlobLocationItem, PresignedBlobRangeRequester, fetch_blobs_locations_batch, fetch_blob_ranges_mixed, TableBlobRangeRequester, direct_read]
  - path: rust/lancedb/src/remote/storage_integration.rs
    symbols: [create_sql]
---

# 远端数据通道：上传预算、http 交接与对象存储直读

## 先讲个场景

开发者让一批多模态文档进入远端表。文本与向量走 `add`，附件留在对象存储，随后用 blob 区间接口按页取图。一轮排查里，大家最容易把“数据没有全经过服务器”说成“Arrow Flight 直写”。事实上，这份源码的写入执行计划把记录编码成 Arrow IPC 字节流发往 HTTP 端点；Flight 的 `do_get` 在 SQL 查询侧，不是上传的替代品。附件直读则有一套独立的可信位置发现协议，直连时客户端也不再携带企业版凭据。

理解这条链要从两个视角看：读取一个查询是否返回完整文件，还是先拿指针再取内容；观察一次传输的字节由谁发送、请求如何结束、谁决定回退。远端表同时给出答案，而本地对象存储镜像改的是下一层的写入包装器，并不在同一个开关里。

这也是排查权限问题的入口。表连接上已配置对象存储凭证，并不意味着每段 blob 数据都要从开发者的机器开始经过控制服务转发；真正决定读取去向的，是服务端给出的位置和客户端对区间、快照、版本的检查。反过来，业务客户端拿到了预签名地址，也不意味着它以后不再需要连接服务。地址会到期，位置可能重新解析，代理路径也可能承载读取。排查时先记录是查询描述符还是完整附件落进了内存，再核对得到的位置是否与所选版本一致，最后才看对象存储返回了哪一段字节；不要把“桶里有文件”与“这张表当前查询能看到它”当成同一个事实。

<figure class="wiki-viz" data-viz="lancedb-g68-upload-read-paths" data-kind="cache-hierarchy" data-title="按用途拆开的传输层级：从控制请求到数据字节"></figure>

## 一句话职责

这一组入口负责把检索请求与附件字节分开：远端表用 REST 控制面、Arrow IPC 写入计划和 blob 位置解析连接数据；承租对象存储直读的只有经服务端确认的位置与有效区间；`storage_integration.rs` 生成存储集成管理的 SQL，而非本地桶凭证签发器。 Flight 负责 SQL 结果的数据通道，镜像包装器负责同进程文件写入的第二落地。

## 机制是什么

### 上传执行计划不等于 Flight 服务

`RemoteWriteExec` 的 `WriteOp` 区分插入和合并插入。单请求流式插入经 `/v1/table/{id}/insert/`；分支写入可带 `branch` 查询参数。`stream_as_http_body` 把上游 `RecordBatch` 流写入 `StreamWriter`，用 `LZ4_FRAME` 压缩并产出可被 `reqwest::Body::wrap_stream` 消费的字节块。`/sql` 的 `FlightClient::do_get` 返回 `FlightRecordBatchStream`，走的是查询结果解码。共享 Arrow 数据载体、独立生命周期，不可据前者推断有客户端 Flight 写入 API。

### 两端边界的协议差异

写入的服务器确认是 `AddResult` 或 `MergeResult`，结果槽由 `RemoteWriteExec::execute` 填入，向下游只产零计数批。SQL 产生的流由查询句柄管理，可以取消、续拉或交接给作业。附件是先选题记录再取字节：默认的 SQL/DataFusion 读模式只暴露描述符；`fetch_blobs` 才是返回已取回二进制数组的接口。要在查询后取附件，既要保留 row id 或 SQL 描述符的来源，也要把解析到的位置与原来版本对上。

### 三层预算，不是同一个阈值

**上传预算。** 单段输入先拆成小批供编码；分片模式的切分以压缩后的 IPC 字节数及 `max_duration` 判断。多段与单请求的选择在 `add` 已经发生，不由客户端下载的阈值决定。

**直读预算。** `ClientConfig` 默认 `blob_presign_threshold_bytes` 等于 `DEFAULT_BLOB_PRESIGN_THRESHOLD_BYTES`，即 32 MiB；它按一次逻辑 blob 或一次逻辑区间的长度比较。超过单次直连读取的分块边界，内部仍可拆成多个物理 Range。

**打包预算。** `BlobOptions` 中的内联门槛、专用文件门槛和打包文件大小门槛随字段元数据交给 Lance 写入内核。它们作用在归档布局，与远端 HTTP 的选择无关。内核的实际打包实现不在本仓，不能把一个业务直读阈值直接等同于内联阈值。

### 直读的连接隔离与回退

`send_object_store` 用独立 `object_store_client` 向位置响应给出的 URL 做 GET，附标准 `Range`。该客户端不加载企业版认证头；响应仍须通过位置解析时要求的快照核对，并验证状态、范围与长度。位置服务暂时不可用与对象访问失败要分开处理，不能把两者混成同一条 503 回退。另有请求信号量，响应体完全读完后才释放许可，多个句柄共用流量预算。

## 数据结构长什么样

### 写入侧：计划持有操作，结果留在槽中

`RemoteWriteExec` 中有执行去向 `identifier`、`table_name`、`client`、`freshness`、输入 `Arc<dyn ExecutionPlan>`、`op: WriteOp`、`result: Arc<Mutex<Option<WriteResult>>>`、`metrics`、`upload_id`、`tracker`、`branch`，以及字节与时长预算。`WriteOp::Insert { overwrite }` 只决定插入的覆盖模式；`WriteOp::MergeInsert { query, timeout }` 将合并条件带进同一 HTTP 流计划。`WriteResult` 是 `Add` 或 `Merge` 的互斥结果包装。字段之间没有“对象存储签名”一格；签名属于 blob 读请求的另一套对象。

`PartRequestCtx` 汇集多段上传中不变的请求上下文：客户端、新鲜度、标识、表名、会话 `upload_id`、分支与覆盖标记。变化的 `part_id` 标识一份待暂存内容，`PartRequestCtx` 的每次请求只是暂存动作，完成另发请求。`error_tx` 与 `error_rx` 的单次通道则保存被 HTTP 包络遮住的上游执行错误。

### 直读侧：位置项与请求状态是分开的结构

| 结构 | 保存的内容 | 阅读时要注意 |
|---|---|---|
| `BlobLocationItem` | `Presigned` 的来源索引、偏移、尺寸；`Inline` 的尺寸与 base64；`Proxy` 的尺寸 | 这是传输计划，不是直接含全部外链的存储描述符 |
| `BlobLocationSource` | 签名 URL、可选过期秒数、本地退休标记 | 同一位置可以有多行共用；服端响应不保证附带过期时间 |
| `ResolvedBlobLocations` | `sources`、每行对应的 `items`、版本及可选身份 | 行数组允许 `None`，不能只遍历有值行丢掉位置 |
| `BlobLocationCache` | 以作用域和 row id 为键的缓存项 | 作用域含表、列、分支、版本、快照与表头摘要 |
| `CachedBlobLocation` | 来源共享引用、偏移、大小、身份 | 缓存与选定快照绑定，不能拿来重签到别的表版本 |
| `PresignedBlobState` | `Presigned { source, base_offset }`、`Inline { bytes }`、`Proxy` | 一次刷新可改变传输方式而不改变逻辑区间 |
| `PresignedBlobRangeRequester` | 位置上下文、row id、逻辑尺寸、门槛、代理回退、状态锁和刷新锁 | 逻辑字节区间和对象物理区间之间需加来源偏移 |
| `BlobRangeResponse` | 请求编号、HTTP 响应和可选许可 | 读完整响应体才结束该请求占用的连接额度 |

来源的 URL 不是普通接口里的任意下载地址。位置项只声明了 `source_index`，`resolved.sources[source_index]` 才取到来源；偏移先用来定位行在对象里的概况，再从逻辑范围计算真实 `Range`。代码用受检加法处理起点和终点，然后检查逻辑区间没有跨过 blob 的 `size`。响应 `Content-Range` 再核对物理起点、终点和对象总长，避免把别的行切片交给调用方。

### 归档描述符与传输项不要混为一个 Rust 结构

`blob.rs` 中 `BlobDescriptor` 含 `kind`、`position`、`size`、`blob_id`、`blob_uri` 与 `BlobDescriptorSource`，属于 SQL 结果可重开的快照载体；`BlobLocationItem` 是远端取数中间层的枚举。二者都能定位附件，但前者给列与快照，后者给已授权的传输，通过不同入口消费。`BlobFile` 是外层的可寻址接口，实际封装原生 `lance::dataset::BlobFile` 或 `RemoteBlobFile`。

## 怎么实现的

### 1. 上传先回答“一个请求能否装下”

`RemoteTable::add` 对可窥视的输入用首块字节密度估算大小；超过多段写条件的阈值或无法估算就选多段。多分区也会走多段，服务端不支持多段时则退回单请求路径。在计划真正执行前，预处理层会做 schema 对齐、必要时拒绝 NaN 并安装进度跟踪。这条分支围绕的是单次 HTTP 的体积与并发，并未创建 Flight 连接。

### 2. 真假流式对应的缓冲责任

单请求写入 `stream_as_http_body` 每取得一批就编码并交出缓冲；HTTP 层按背压拉取，内存上限不是简单的输入总行数。分片 `send_one_part` 则需要把当前片完整编成可重发字节，重试才能发送完全相同的 body。它用 `writer.write` 试探预算，超出就回滚并留下当前批给下一片，必要时重新切分一个过大的首批。`max_duration` 只看载荷准备过程中经过的时间，不等于 HTTP 往返上限。不要把这两套内存模型套在查询结果或 blob 区间上。

### 3. 上传提交与声明式可重放

每个暂存片获固定 `part_id`，失败若满足重试条件，就重送同 id、同字节，而不是新建一份逻辑数据。全部暂存后才 `complete_multipart_write`，完成请求不自动重发；响应丢失时结果可能不明。`abort_multipart_write` 是出错后的清理，不是用户事务回滚。此路径中的暂存复用与原子提交由服务端按会话实现，仓内客户端只负责请求顺序和结果分类，不能在下文给出服务端提交文件细节。

### 4. Flight 是查询和后续维护的出口

调用经 `open_result_endpoint` 对 `FlightClient::do_get` 设置读超时，得到 `FlightRecordBatchStream`，再按通用流协议取 Arrow 批次。SQL 维护也可能经 Flight 执行，返回的仍是查询结果、状态或描述，不表示数据能用同一 RPC 写回。图中把“读结果的 Flight”“传字节的 HTTP IPC”“向对象存储取字节的 Range”拆开，是为了不把调用结果误当写入能力。

### 5. blob 位置只有在合适时才会被询问

`fetch_blobs_via_locations` 把请求的 row id 切成最多 `MAX_FETCH_BLOBS_ROW_IDS` 个一组；每块向位置解析器请求。`is_blob_locations_unavailable` 识别 503，这个分支返回 `Ok(None)`，让上层走普通取数；其他 HTTP 或解码错误不应被一概当成“不支持”。拿到版本后校验同一读快照，拿到身份后还要在同一批后续解析里维持一致。返回的 `items` 是逐行结果，`None` 对应空值，不会被静默移出批次；代理结果也必须在原来的索引归位。

### 6. 一次取回可同时混合三种位置

`fetch_blobs_locations_batch` 为每行预留结果槽，把 null、内联、预签名且达到阈值的值、其余代理项分类。预签名直取包进 `PresignedBlobRangeRequester`，`read_blob_range(0..size, ...)` 仍然看过阈值；因此不是选为直读就一定直接出网。内联 base64 先解码后再核对声明尺寸。代理项另发请求，最后按原输入索引装回 `LargeBinaryBuilder`；并发完成顺序不能改变返回顺序。

### 7. 直接请求的前置条件

`direct_read` 取得服务器设置的共享 blob 并发许可，对 `base_offset` 做受检加法，将逻辑起止变成物理起止；调用 `send_object_store`。`send_object_store` 在已有过期秒数且已过期时不发请求；连接层只对超时或连接中断做有限次重试，且受读/连接重试配置开关限制，默认值为两次尝试。该方法只重试建立到完整头部的阶段，响应体由调用方读完。401 或 403 在 blob 层被记为可刷新过期，其他非 206 是错误；这个分类并不意味着所有存储提供商的 403 都只表示签名过期。

### 8. Range 如何拼回逻辑数据

`validate_physical_content_range` 把 HTTP 的 Range 拆成三段：物理起点、含终点、对象总长。它和逻辑起止、基础偏移、原始 blob 大小比较。返回 200 全文件不能满足分片契约，返回的 206 范围不符也是错误。`read_blob_body` 用分块读取，发现多出、少于预期或中途失败就报错；`BlobRangeResponse` 释放许可发生在读取结束或响应对象被丢弃之后。单段恢复与重新定位可避免让另一种快照的内容混入。更新后重读的实现应保持这些可观测契约。

### 9. 大请求拆成物理片段，不拆散逻辑结果

`PresignedBlobRangeRequester::read_direct` 对超过 `DIRECT_RANGE_PART_SIZE` 的读取划分为片段，各段写进同一输出 `Vec` 的独立切片；`buffer_unordered(object_store_read_parallelism)` 限制在跑任务数，而结果落在哪个切片由下标固定。整段预分配 `<addressable memory` 受 `try_reserve_exact` 检查；并非一边收所有块一边再多存一份被拼接的完整返回。每个片请求仍走共享信号量，所以一个分区内的并行度同时受两个上界。

### 10. 刷新不是换表的借口

`read_blob_range` 有更细的拼接规则：交付前，传递给它的小区间可能重新走代理；达到门槛才进入状态机。它可能看到 `Proxy`、`Inline` 或 `Presigned`。临过期前 `BLOB_PRESIGN_REFRESH_SKEW` 提前刷新；`refresh` 用互斥锁串行化，并比较原 `Arc<BlobLocationSource>`，以免多次并发失败都各自覆盖新结果。返回的位置大小、基础偏移若与旧的到位信息不等，直接判成快照不可解释，而不是静默接受新的指示。若刷新仍只有旧指针就退到我们已经访问到的 URL 代理。正常响应丢失到期标记时，无法给一个正确的提前量，这就是“可选过期”字段的实际后果。

### 11. 失效装在两个层级

传输层的 401/403 可以触发刷新，但原路 206、范围响应和 body 检查仍必须过。服务端解析器返回暂时不可用时，原 `PresignedBlobRangeRequester::refresh` 将共享状态改为 `Proxy` 并返回，使已打开的句柄仍能读；这不会自动把只读一切的对象搬到客户端。收尾时应使用新定位仍对得上的字节偏移；另一个进程改了布局，而服务器不能提供旧快照，就不应期待固定 URL 能自动修复。仓内回归 `direct_blob_file_refreshes_expired_url_once` 覆盖一次刷新，`direct_blob_file_refresh_is_single_shot` 约束不可无限重试。

### 12. 混合区间和批量取数的流量分流

`fetch_blob_ranges_mixed` 也按逻辑长度与位置分类，但要核对 `row_id` 对应对象尺寸，用 `request.offset.checked_add(request.length)` 求终点，再和对象尺寸比较；零长度不会为了空区间去向对象存储发请求。代理 `fetch_blob_ranges_proxy` 用总字节预算与行数预算分块：同类预算按剩余区间切细，并在下一块用续接方式拼接同一逻辑值。代理取数若识别到服务端“总 blob 字节超限”的专用 400，会二分 row id，单行还不能放进去才转向文件读取路径。不能把任何 400 都解释成字节上限。

### 13. 已有整文件句柄与位置计划分离

整 blob 直读在 `fetch_blobs` 中合并字节；可寻址句柄则由 `RemoteBlobFile` 管理游标与读前缓冲。它的构造保留尺寸、版本、范围请求器和关闭通知；`read_range` 不移动游标，验证空区间与越界后发出请求，关闭可使等待取消。顺序 `read_up_to_locked` 在缓存前缀不够时按 `buffer_size` 多取一段，拼接后推进游标；服务端读失败时不应把游标当作已经前移。`close` 释放缓存并唤醒等待，不强行中断别的读者持有的切片。权限和解析后台应分别归类，本页不展开句柄寻址的遍历策略。

### 14. 由控制面发起存储集成的 SQL

`remote::storage_integration::create_sql` 接收 `CreateStorageIntegrationRequest`、名称和命名空间；对象名和字符串均按 SQL 引号转义，密钥通过 `SecretReference` 编码为引用，如 `create_sql` 中 S3 的 `STORAGE_AWS_ROLE_ARN` 或成对的密钥引用字段。`create_sql` 的可见机制是语法与凭证互斥检查，例如 Hugging Face 不能混入 AWS、GCP 等选项，Azure 访问密钥和三件套客户端凭证只能选一种。此模块没有访问桶的建立连接或给客户端返回直传地址的回调。存储集成属于服务端控制的框架；客户端实际走的仍是上面列出的通道。

## 一次操作里数据怎么变

设想一次查询返回一页目录，其中一行指向 40 MiB 附件，另两位属于一个 20 MiB 的逻辑 blob，各取 2 MiB。SQL 查询默认只产生该行的位置性描述：列、分支、版本、提交时间与行引用，不物化 40 MiB 内容。服务端适当地允许位置解析时，前端把三个 row id 送入相应取数接口。响应给一个逻辑 blob 两行的偏移和大小，可共用一个带时效的源。

按默认 32 MiB 比较：40 MiB 的那个整 blob 走直接读取，内部按 16 MiB 切片。负责拼装的 `read_direct` 为每个物理片分配一个目标切片，发出多个带各自起止边界的 Range 请求，允许先完成的片等待后完成的片；这里只有一份逻辑结果缓冲。两个 2 MiB 区间都在门槛以下，走服务和代理的 `fetch_blob_ranges_chunk`，不因其载体原本很大就在区间层面强行直取。整个批可能还含 200 字节的内联图，其 base64 直接解码；没有值的位置留 null。输出按调用者给定顺序装配，而执行时并行任务先后可以不同。

如果某直取片先收到 403 而签名尚无可用刷新，状态机重解析一次；如果已经没有可用位置计划，则状态变为代理，下一次读取从对应控制接口取。原响应体仍必须凑齐。服务暂不提供位置时，普通整 blob 访问仍可经代理成功，所以这并不等于“附件不可用”。另一次写入从 10 MiB 到 65 MiB，可能跨过上传多段的选择条件。前一情形是一个较大的 HTTP 请求体；后一情形会先暂存多个逻辑片，再发完成请求让整份新增数据可见。分片的重放单位是片，提交单位却是整个会话。两道独立门限定下这条路径：字节预算决定编码内容如何切割，结果回执决定表读到的是旧版本还是新版本。对象存储位置解析是否支持，不会替这张表确认插入完成；blob 刷新后能读到几张片段，也不能替代上传会话的提交记录。

<figure class="wiki-viz" data-viz="lancedb-g68-blob-range-budget" data-kind="flow-chart" data-title="读延迟预算怎样决定直连或代理：以默认值作示意"></figure>

## 关键取舍

- **基础传输复用 Arrow，控制协议不混用。** 保留 DataFusion 流式批次与 Flight 的查询语言，比强造一个 Flight 写入接口更贴近已有执行计划；代价是客户端要分别理解上传多段的提交和 SQL 句柄。
- **校验先于相信。** 外链的 URL 不直接当普通资源；控制面提供位置、快照与有限授权，客户端在内存层校验偏移、尺寸与身份。降低误读旧对象的概率，但增加一次解析与元数据检查。
- **突发大数据走直读，小范围继续代理。** 逻辑区间比源对象的存储布局更接近用户意图；用户只读少量页不必因整个对象大而搬运整个文件。代价是两个传输路径以及它们的错误分类。
- **字节量、并发量和请求次数是三种预算。** 信号量约束在途请求，并行度约束算子同时发出的任务，64 MiB 之类的 chunk 上限约束代理请求大小；任意一个不构成全链路内存总上界。
- **服务端控制权利保留。** 若授权位置与续取机制不存在，降级优先保持可读而不是绕过权限。镜像、直读与写入重放分别有三种责任，不可拿一张“一致性”标签概括。

## 边界与常见误解

**“写入也经 Arrow Flight”无源码依据。** 仓内实际写入是 `RemoteWriteExec` 的 HTTP IPC；Flight 的可见调用是 SQL 查询与维护结果流。存储集成亦不等同于客户端直写，服务端相关实现不在仓内，不能推断它的桶上传流程。

**“超阈值永远直接读”不准确。** 还需位置解析成功、项允许直读、版本及身份一致，以及区间长度确实达到门槛。直读 503 或 URL 过期有回退、刷新或错误分支，不能等价为跳过授权。

**“直读需要把 S3 密钥交给企业版客户端”恰好相反。** 客户端提交的是带 Range 的签名 URL 请求，专用 `object_store_client` 不带企业凭据；然而它仍依赖企业版读取的授权与刷新，不能说独立凭据、无需服务器。

**“所有小 blob 都能一次直接取回”属于过度泛化。** list 内 blob 被有意的行地址校验拒绝，单项 row id 不能指向列表里的一个元素；默认 SQL 读取暴露描述符还可能用于另一类可重开句柄。支持范围看具体 API，不由存储载体名称决定。

**“对象存储”单独回答不了提交问题。** 客户端请求和回执描述暂存、完成及错误分类，表何时出现版本由该路径的完成结果决定；服务端 URL、签名校验、上传暂存生命周期和提交文件的具体实现没有随这份源码提供。服务端集成管理对象的声明，也不等于把这些无形机制的实现放在仓里。

**服务端集成不等于客户端凭证签发器。** `storage_integration.rs` 的可见动作是生成 `CREATE STORAGE INTEGRATION` 声明及验证引用，随后是否后台签发、如何刷新、服务如何映射对象位置，不在本仓范围，不能当成客户端直传算法。

**“移动所有文件至对象存储再读回”不是这一机制。** 支持和验证的是按版本限定、具备相应能力的附件取数；默认查询可只剩描述符。解析器失联也不意味着文件消失，代理仍能承担受支持的小范围和回落访问。大对象的整次直读不是无限内存读取，仍按物理片段、并发许可和最终缓冲计算成本。

**“未全部读回说明代理丢了数据”不对。** 服务端 chunk、客户端多段请求和长度错误校验是三层不同措施；`Content-Range`、206 状态与成果顺序都可暴露错配，最终结果不能把拼错的字节当成成功。对象存储权限错误是否可刷新，由这条路径返回的信号决定；这里不能借其他系统的 403 文案推断语义。

<figure class="wiki-viz" data-viz="lancedb-g68-transport-state-diff" data-kind="state-diff" data-title="协议修正后的直读与代理凭据／快照责任差异"></figure>

## 源码落点

- [insert.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table/insert.rs)：`RemoteWriteExec`、`WriteOp`、`stream_as_http_body`、`send_multipart_chunked`、`send_one_part`。从这里确认上传协议和重放语义。
- [remote/table.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table.rs)：`add`、`add_single_partition`、`execute_multipart_inserts` 及 `fetch_blobs`、`fetch_blob_ranges` 的公开入口。
- [remote/sql.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/sql.rs)：`FlightClient`、`FlightRecordBatchStream`、`open_result_endpoint`，是 Flight 位于读结果端的证据。
- [remote/table/blobs.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table/blobs.rs)：`BlobLocationItem`、`fetch_blobs_locations_batch`、`fetch_blob_ranges_mixed`、`PresignedBlobRangeRequester`；含刷新、物理范围和混合回退分支。
- [remote/client.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/client.rs)：`DEFAULT_BLOB_PRESIGN_THRESHOLD_BYTES`、`send_object_store`、`OBJECT_STORE_MAX_ATTEMPTS`；独立对象存储客户端与有限重试。
- [remote/storage_integration.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/storage_integration.rs)：`create_sql` 核对声明和密钥引用，未混入推测的服务端实现。

## 参考

- [RFC 9110：Range 与 Content-Range](https://www.rfc-editor.org/rfc/rfc9110.html#name-range)：HTTP 部分内容的请求、响应和范围单位。
- [Apache Arrow Flight 协议](https://arrow.apache.org/docs/format/Flight.html)：客户端与服务端 RPC 的主语；与本题中读取结果流对应。
- [RFC 9110：413 Content Too Large](https://www.rfc-editor.org/rfc/rfc9110.html#name-413-content-too-large)：理解请求载荷大小限制的协议语义，不替代服务端的具体校验。

## 与主核 / AI 的关系

多模态检索常用“标签与向量在表里、原文件按需取回”的结构。图文重排看到的是片段摘要和图片描述符，真正展示原图时才拉一个文件，成本随展示量增长而不是随附件总量增长。图像或音频批量入库由上传流传递，服务端的暂存限制与客户端的单次请求预算要分别处理。若企业租户要求数据面共享服务通用限流，应由连接配置决定，而不应把每个功能都变成独立的无界读取器。表版本、句柄版本和 blob 自有快照决定能否混合引用不同时期的结果；多模态管线也应把这些作为可追溯的数据契约，而不仅优化传输距离。

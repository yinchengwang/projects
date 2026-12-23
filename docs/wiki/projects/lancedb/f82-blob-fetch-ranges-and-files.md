---
project: lancedb
feature: blob-fetch-ranges-and-files
title: Blob 取数：整列、区间与文件句柄
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table.rs
    symbols: [fetch_blobs, fetch_blob_ranges, fetch_blob_files, take_blob_files, open_blob_file, optimize, optimize_full, optimize_prune_before, compact_async, cleanup_async]
  - path: rust/lancedb/src/blob.rs
    symbols: [BlobRangeRequest, BlobFile, take_blobs_aligned, take_blob_ranges_aligned, take_blob_files_aligned, take_blob_files_by_offsets, ensure_all_row_ids_resolved, ensure_blob_column, ensure_blob_v2_column, reject_list_blob_column]
  - path: rust/lancedb/src/remote/table/blobs.rs
    symbols: [RemoteBlobFile, fetch_blobs_impl, fetch_blob_ranges_impl, fetch_blob_ranges_mixed, fetch_blob_ranges_proxy, fetch_blob_ranges_legacy, fetch_blob_files_impl, take_blob_files_impl, open_blob_file_impl, PresignedBlobRangeRequester, TableBlobRangeRequester, MAX_FETCH_BLOBS_ROW_IDS, MAX_FETCH_BLOB_RANGE_BYTES]
  - path: python/python/lancedb/_blob.py
    symbols: [BlobFile, _validate_blob_buffer_size, _hit_row_ids, _normalize_blob_row_ids, _query_snapshot_for_blob_fetch]
  - path: python/python/lancedb/table.py
    symbols: [fetch_blob_ranges, fetch_blob_files, take_blob_files, open_blob_file, open_blob_files]
---

# Blob 取数：整列、区间与文件句柄

## 先讲个场景

一张票据表存了缩略图、PDF 全文和扫描原件。检索引擎只返回几百万字节中的一小段预览，用户点击后再打开整份文件。接口若假定每取一条记录都要把附件全读进内存，那么扫描一行页眉需要先搬回整份原件；若把所有东西都切成一字节一字节的小请求，网络往返又会压过真正的传输成本。本篇关注的不是怎样写入 Blob 列，而是已经拿到行标识以后，怎样合理决定读多少、分几次读，以及何时只管拿句柄。

在示例里，`fetch_blobs` 是显式批量取字节；`fetch_blob_ranges` 是每个请求带起点和长度；`fetch_blob_files` 先交回可继续取数的文件句柄；`open_blob_file` 从上一页讲过的 SQL 描述符重新打开。同一张表有本地和远端两条实现，接口同名、结果对齐方式相近，但读源与错误传播不同。另一个容易混淆的前提是：这里的 `BlobRangeRequest.offset` 从逻辑附件的起点算，与实物文件内偏移、行号或快照位置都不是一回事。

<figure class="wiki-viz" data-viz="lancedb-g611-blob-fetch-sequence" data-kind="sequence-diagram" data-title="按行标识取得可读句柄：描述符与元数据确定身份，读取时再搬字节"></figure>

## 一句话职责

这一组接口把定位和搬运拆成两层：查询先交出标的行的标识、版本或描述符来源；调用方再按整份、指定区间或可寻址文件取内容。本地 Rust 入口把任务交给 `Dataset` 提供的取数器并整理输出，远端入口则在同一版本下协商批量区间路由或打开延迟读的 `RemoteBlobFile`。Python 的 `BlobFile` 简单转交这类可读、可寻址对象，并在说明中区分可选的行位置和行标识。

## 机制是什么

### 一次全取，不等于扫描结果中所有附件都被取回

推理检索可能先从 `select`、`limit` 或数据库过滤得到候选，再明确调用取数接口。这样若要十份原件，取数范围是这十个 `row_ids`，不是最初参与检索的全部行。但这只约束显式批量接口；查询本身选择 `blob_mode='bytes'` 时，Python 会在查询结果成形后，使用命中行标识把投影中的 Blob 列替换为二进制。因此普通投影选择、后续批量取数和查询内物化是三个不同时间点，不能互相代替来证明某次查询不触碰正文。

批量的返回列是 Arrow `LargeBinary` 数组，不是 Blob 描述符数组。输出与原请求等长、同序；合法的 NULL 附件占 NULL 槽，合法空附件占一个空的非 NULL 槽。远端的整取实现还专门处理单条大附件超出整取接口限制的情况：若只含这一条仍被拒绝，它通过文件入口分段取得再拼成一个元素；多条时先把工作切小，在拆批开始前固定版本。这样的重分片是传输策略，不会多出一行或少掉一个 NULL。

### 区间是每一行的局部地址

`BlobRangeRequest` 只有 `row_id`、`offset` 与 `length` 三个无符号整数，构造器分别是请求的字段，单位是字节。文档规定区间相对于该条逻辑 Blob 的开头，并非底层打包文件里的绝对偏移；长度为零可表达空切片，NULL 行的非零长度也仍保留 NULL。请求可以重复、乱序，或对同一条 Blob 指定互不重叠的两个区间，结果按请求位置复制这些语义。若同一行跨两个块，不能用请求序号当文件内块号。

本地 `take_blob_ranges_aligned` 把三个值原样装入依赖的 `LanceBlobRangeRequest`，交给有行标识的读取器并启用保序，再检查取回条数和构造 Arrow。客户端能核验的是协议信封：例如远端先把 `offset + length` 做 `u64` 溢出检查，再用服务端确认的长度检查上界。LanceDB 源码没有把 Lance 自己的读块大小、邻近请求合并或去重算法带进仓库；不能把某一存储实现的 I/O 策略反推成所有接口的固定行为。

<figure class="wiki-viz" data-viz="lancedb-g611-blob-fetch-trace" data-kind="trace-path" data-title="一次远端区间读：从原始请求到分块信封，保持位置与快照"></figure>

### 句柄在什么时刻搬字节

`BlobFile` 是 Rust 包封可以 `read`、`seek`、`tell`、`read_range`、`read_ranges` 的内部文件对象；本地与远端分别放在不同枚举成员里。Python 的 `BlobFile` 继承 `io.RawIOBase`，实现可读和可寻址；`read_range`、`read_ranges` 不复用顺序游标，多个内部句柄即使对应相同位置也不会串游标。文件类说明明确：打开句柄不读取正文，字节在 `read`、`read1`、`read_range` 或 `read_ranges` 时到达。要慢速下载就用文件路径，因为整取 RFC 的终点仍把全部结果放在内存。

远端 `RemoteBlobFile::read_range` 有大小记录和独立的锁定游标；`read` 令游标推进，寻址读不依赖当前游标。关闭通过标志位与通知唤醒取消等待中的读，同时清掉缓存字节块，不要求排队等待一个仍在读的调用释放游标锁。更底层的网络连接是否立即完全释放，要区分句柄状态、请求许可与传输完成；本仓可证明的是关闭或丢弃并非按底层物理文件描述符的简单计数。

<figure class="wiki-viz" data-viz="lancedb-g611-blob-fetch-collection" data-kind="collection-state" data-title="批量请求中的空值、句柄与正文各自变化，关闭不依赖删除表行"></figure>

## 数据结构长什么样

### 批量请求与返回保持一致的三条线

| 对象 | 内容 | 关系到一次取数 |
|---|---|---|
| `BlobRangeRequest` | `row_id: u64`、`offset: u64`、`length: u64` | 一个元素是一份逻辑附件的一个切片，不是区间开闭对 |
| `LargeBinaryArray` | 按请求顺序的二进制槽、变长偏移与有效性位图 | 二进制载荷替代整份附件或单个切片；NULL 与空值分开 |
| 行标识列表 | 整取和文件入口接收 `&[u64]` | 行标识用来定位当前表或所绑定快照里的行；把位置序号代入会指向错误对象 |
| `offsets` | 文件入口接收 `&[u64]` | 是零基可见行位置，按输入顺序打开，同号不同句柄有独立游标 |

Rust 的 `BlobFile` 外层不是数据文件本身的裸路径，它是包住两种内部实现的对象：Lance 提供可寻址的文件对象，或者本仓的 `RemoteBlobFile` 包着 HTTP Range 请求器。本地 `position()`、`data_path()`、`kind()` 可返回底层布局信息；对远端句柄，这三个方法返回 `None`，因为服务端不把存储布局和路径交给客户端。两端的 `size()` 是逻辑附件大小而不是物理文件长度，`read_range()` 的返回值是所要求的字节块，不携带新的表 schema。

句柄不代表服务端始终保留同一个活动连接；它保留的是可再次定位、核对版本和请求字节所需的条件。版本过期，网络范围接口失效或附件被清理，仍可能让原本成功的句柄读失败。

### 快照和刷新同时被句柄持有

Python 的 `_BlobRowIdSelection` 含 `row_ids`、可选 `version` 与 `snapshot_identity`。`_query_snapshot_for_blob_fetch` 查看命中 Arrow 表的两种元数据键：既无 `lancedb:query_version` 也无 `lancedb:query_snapshot` 的普通列表或旧客户端结果，沿该入口的当前快照语义读；只有一项或值不可信，则显式拒绝。远端 Rust 文件还要分开记录快照读状态、查询身份和是否必须核对版本回声，避免把服务端当前版本误当作文件自己开始读取时的版本。

| 远端包装 | 可确认的结构 | 在流程里的角色 |
|---|---|---|
| `RemoteBlobFile` | `requester`、大小为字节的 `size`、`version`、关闭标志、游标与缓存块 | 文件层负责关闭、寻址和冲突控制 |
| `TableBlobRangeRequester` | 请求路径、版本与分支、快照身份、外部来源信息、新鲜度共享状态 | 认证范围请求把逻辑区间变成 HTTP Range |
| `PresignedBlobRangeRequester` | 定位上下文、当前来源、请求器、逻辑大小、代理备用路径 | 大区间直接读取，并能刷新短时链接或用代理兜底 |
| `BlobAccumulator` | 按原始请求组织输出，可接收一段请求的后续分片 | 替代“发一次就得回一个完整元素”的假设 |

## 怎么实现的

### 1. 本地先确定适宜的读取范围

只取附件头部时，先通过 `search().with_row_id(True)` 或 SQL 得到 `_rowid`，再只把这批标识传给所需接口，不用把整列 Blob 先读回来再切。`take_blobs_aligned` 在查询前调用 `ensure_blob_column` 检查名称存在、属于 Blob 且可按行标识访问。内层列表里的 Blob 即使字段名存在，也不在这一契约内，因为单一行地址不能指定第几个元素。旧 Blob v1 仍能通过行引用取，但依赖描述符重开的入口另要求 Blob v2。

非空列表先拿回一批 payload；若读取完发现数量与原请求不同，`ensure_all_row_ids_resolved` 会走诊断分支。依赖里若有删除感知行标识索引，可据此得到缺失地址；否则用片段号与行内偏移算物理地址，再检查片段是否存在、越出物理行数或落入删除向量。缺行错误最多取几个不同标识作为示踪例，而非输出完整丢失名单。这个诊断发生在读操作失败后，不是每次正常查询都重新验证整表。

### 2. 回查确切身份，不修改用户的浏览版本

`open_native_blob_file` 先验证描述符来源，按分支找实际 URI，核对表路径后签出相应版本；签出后还会比较提交时间戳与列性质，再选取对应行。这个签出作用在副本数据集上，不移动调用者当前 `Dataset`。`open_blob_file_impl` 的远端路径则用同样的描述符来源配一个版本固定、标为新鲜度固定的读取状态，请求外部来源时连源提交信息与 `row_is_address` 都按需传入。打开并没有换用表目录里的最新文件长度。

对于 `take_blob_files`，本地 `take_blob_files_by_offsets` 先拒绝 Realtime/MemWAL，然后以同一数据集统计可见行并检查所有位置；位置按可见行算，不能直接拿压缩前编码到行标识里的数字代替。诊断用于解释为什么某个旧位置今天不再指向同一附件。远端对应入口也是先把唯一位置排序去重，用查询换取 `ROW_OFFSET`、`ROW_ID` 和描述符大小，再检查不存在的偏移和重复标识，只有所有位置对齐后才组织句柄。因此物化结果有顺序性要求，分批去描述符在前，处理网络读在后。

### 3. 整列是一份完整语义，不是复制字段位

`take_blobs_aligned` 调 `read_blobs(column)`，带行标识并保序执行；不是将需要的内容字段直接当 SQL 描述符拿回来。它把每项 `Some(data)` 追加成二进制值，把 `None` 追加为 NULL。`fetch_blob_ranges` 走独立的 `read_blob_ranges` 请求器，调用方不会先拿整份 Blob 再在客户端切片。两者在空输入时都直接返回空数组，不为了证明协议支持而访问远端；远端实现常在入口先检查空请求、路径或重分片边界，使本地和集群不会因没有内容要读而失败。

远端 `fetch_blobs_impl` 优先选择服务端已宣告可用的定位方案，若定位服务返回 503 才回退到整取代理路径；已经发出的其他错误不换成另一个协议掩盖。整取代理路径收到字节上限错误且只剩一行时，使用文件接口拿全长并显式原样转成一个 Arrow 二进制元素；多条则二分排队。这解释了为什么成功物化一份特别大的单件也能发生，而调用者表面只传了一个标识。

### 4. 区间读先校验，再选协议

远端 `fetch_blob_ranges_impl` 任何路径前先做整数溢出检查。有批量范围能力的服务走新协议；老服务用 `fetch_blob_files_with_route` 得到文件再逐项 `read_range`，并直接拼接回原有槽位。这里对旧服务调用也没有先起完整 Blob 的字节对象供整取，而是把它作为访问方式限制。

新协议也分路：若服务宣告可解析直接位置且至少一个请求长度达到客户端的直接读门槛，先只为达门槛的请求解析位置，小的全部走代理。定位返回当行 NULL，则该页槽是 NULL；位置可以直读时，逐请求检查区间终点是否超出服务端给定的逻辑大小；长度为零则直接记空字符串，不为它取内容。即使请求越过尾部但是长度为零，也不能以为零长度永远免检。它和需要读取的区间同样要满足 `offset + length` 的界限。

混合路径将直读和小读分别取得后，以最初索引写回。直读请求存在但该行定位结果意外缺席，这是输入不一致或未解析，而不是可以编个空值顶上。最终先核算总字节容量能扣掉地址空间溢出，构造有序输出，NULL 和缺失实际字节分别追踪。代理返回的每一槽也保留 null 位，不能把短响应当成后面请求为空。

### 5. 代理区间拆成有预算的信封

`fetch_blob_ranges_proxy` 在等待发送前按 1024 个范围与 64 MiB 请求预算切分；这两个数字可在 `MAX_FETCH_BLOBS_ROW_IDS` 与 `MAX_FETCH_BLOB_RANGE_BYTES` 中核对。超大的单个范围会拆成多段，每段起始是原起点加已处理量；跨批的后续结果由累加器合并，不伪造额外输出行。若长请求是 NULL，首次响应看到 NULL 就收束处理，避免为一个空值制造任意多的空段。这里的分批量与 Python `buffer_size`、数据库行块、存储物理块均不同。

`fetch_blob_ranges_chunk` 每次取得共享请求许可，POST 到 `fetch_blob_ranges` 路径，携带列、版本、分支和范围；已有查询身份还带 `x-lancedb-query-snapshot`。版本回声是判断服务端有没有遵守快照的一部分，不能自己补一个外推版本。代码先检查查询身份，接着要求流式内容的类型与带 `value` 的 `LargeBinary` schema，按累积行数和字节预算读批，超过请求数量或预算都算异常响应。取消请求会释放该次许可，许可不是全局串行读锁，更不能和单独文件的游标锁混为一谈。

### 6. 大读可以短时直连，链接不是永久定位

`fetch_blob_ranges_mixed` 把请求分至定位直读与代理两组。直读部分并发受 `BLOB_REQUEST_CONCURRENCY` 限制，随后代理部分回填，输出顺序不按谁先完成决定。请求器若命中行内字节，只从已经获得的字节取分片；命中代理位置走认证路径；命中预签名来源则依链接快照执行范围读。定位路径记录的是来源编号、实物基址、长度；服务端返回的来源表与行记录分离，防止某个下标越界却拿来拼另一个文件。

`PresignedBlobRangeRequester` 当前状态可为来源链接、行内字节或代理。大范围读完前，若链接到期在即，可以主动刷新；只从源响应得知到期是反应式刷新。刷新锁与状态读的组合避免多个读者重复淘汰同一代链接；对已经换了来源的同伴重新核对不再刷新，用一次刷新应对并发临界点。重解析还检查同一版本下的逻辑大小和实物起点，变化不是用新策略默默继续。失败连接可退化到服务，但不能因重试就回退成引用另一个版本。这个设计只限于服务端提供直接位置的合适布局与门槛，不是客户端拿到任意 URL 都能无鉴权读。

### 7. 延迟句柄也要找对对象和字节范围

`fetch_blob_files_impl` 以表和行标识查询定位或尺寸，按行序组织 `RemoteBlobFile`，批量外析缺失行时沿用整批拒绝策略。`take_blob_files_impl` 先按位置查得标识和大小，再给多个句柄分配同一快照与身份，但不能共用可变游标。每次 `read_range` 对源对象验证越界、在锁外进行 I/O，再按关闭通知决定是否返回，关闭之后读失败不改变原快照定位。调用方应把句柄视为需要显式结束的资源，而不是对表行设置永久访问权。

HTTP `TableBlobRangeRequester::request_range` 把半开区间 `start..end` 转换到闭区间 `bytes=start-(end-1)` 的头；零长度不发出空头，因为文件层已经提前返回空字节。元数据探测则用 HEAD；普通范围查询带固定版本与分支、必要时外部源身份与提交时间。遇到 416，普通范围会按失败处理，但 `RangeRequestMode::SizeProbe` 保留它作为外部对象长度的探测结果，例如尺寸未记录且零值的 kind 要由这一步才能知道有没有空文件。Python 的 `read1` 至多触发一次底层读，与 `read` 的整套基类适配不同，控制随机访问时应选择明确的读写接口。

### 8. 顺序读缓存支持游标，显式分片不走同一策略

Python 文档的 `buffer_size` 默认是 512 KiB，零关闭顺序预取；改变值会丢弃尚未使用的预取、不搬游标，`read_range` 和 `read_ranges` 直接读取而绕过这块缓存，参数为负数会拒绝。这里的字节数按绑定 `_validate_blob_buffer_size` 核验，不能把零解释为禁用文件。`RemoteBlobFile::read` 还判断缓存前缀与待读剩余长度的比例，避免仅为复用少量前缀而把整份长尾部一起复制。一次显式发范围与反复顺序读都会返回真实字节，但请求次数、内存峰值与解析消耗不由该参数完全控制。

### 9. 物化把有效数据放内存，句柄把问题推到调用方

如果程序只展示每份文件的前 4 KiB，保持并发有限，取得句柄后立即读取、关闭，就能使任务工作集接近预览字节而非扫描到的所有原件之和。要求随机页读取时，多范围接口和寻址方法可以跳读；需要给一个很慢的下游消费时，单文件顺序读加有界预取更具约束。基本 API 不替你决定这些：`open_blob_files` 在 Python 是边迭代边打开，前面的非 NULL 句柄未关闭会一直留到对象释放，不能以为外层循环一前进就全关了。

### 10. 读取结束仍要核对终态

无论原计划直连、代理或经文件兜底，最终必须核对响应足以填满所有原请求，不仅检查首个响应。输出空、短缺、连接断开、解析错误都不能悄悄留 NULL。Python 在收到的副作用之后才看版本回声不够，Rust 代码在解码前先核对并锁住首份身份；后续分片必须一致。只有服务端发出明确的兼容拒绝或定位可用返回 503，才走定义好的兼容回退路径、保留预算与版本信息，不把权限拒绝当服务假装有旧接口。

## 一次操作里数据怎么变

设想命中行标识 `[30, 20, 10]`，请求依次是行三十的 `[6,11)`、行二十的前一个字节、行十的前三个字节。若行二十为 NULL，则应返回该位置 NULL，而不是取原底层旧字节。若这里走具有批量范围能力的新协议，客户端先确认无溢出，再向服务端询问包含版本和分支的范围；服务端读取到快照的字节之后再交 Arrow 流。各段真实字节进入对应位置，整批完成后返回一个携带三个元素的 `LargeBinaryArray`。如果要求页眉而不需要其余部分，在 Rust 句柄上用 `read_range`，就用另一组区间结果表达。

另一条路是要求三个句柄，输入是两个不同文件位置，其中一个缺失附件。打开阶段只组织大小、定位和读取器；返回的列表中该位置为 `None`，其他位置可寻址。若选择排头一段，读操作才发出范围 I/O；再寻址到别的字节不应悄悄冲掉前一个游标。调用方只要一份读取结果，应物化该切面，而非把几十个句柄一直留在工作集中。访问出错时同样整个批次不给半套，不能把失败误写成短数组按索引继续用。

第三次是保存查询描述符。查得的描述符是返回行里的定位，并不是表列的直接二进制内容。`open_blob_file` 取得描述符中版本绑定和行来源，不改变当前表选的版本；随后长文件从头顺序读、随机寻址，均以同版正文为准。曾保留的路径和版本能否继续访问还取决于旧快照和文件是否被清理，`prune` 删除旧版本之后，持有过协议地址不赋予重建历史数据的权利。因此“拿到句柄之后不立即读完”延长的不止应用内存占用，也延长了源版本必须存续的时间。

<figure class="wiki-viz" data-viz="lancedb-g611-blob-fetch-errors" data-kind="flow-chart" data-title="缺失标识、错误范围与响应异常：哪些情况不能以空值代替"></figure>

## 关键取舍

- **用命中数限定显式读取，减少不必要荷载。** 全量扫描、但只显示十张缩略图时，十个预览比整张表附件更轻。代价是必须保存标识，并在查询和取数之间维持可用快照。标识跨紧凑合并是否稳定，取决于表是否启用稳定行标识，不能以存在 `_rowid` 字段作这种保证。
- **区间把选择粒度下推给附件读取器。** 可以只读原件的页眉、页脚与局部页，不必让业务自己把完整附件读到 Python 切片。代价是每次定位或字节记录都有边界检查，缓存与寻址权限需要明确；并非所有命中区间都会触发同一套缓存或路由。
- **文件句柄用资源生命周期换少搬载荷。** 仅需要部分原件时可延迟并限量读取，但句柄仍依靠表快照、网络和认证，调用方要负责关闭。把多个文件都打开后再逐份顺序读完也会长期保留堆叠状态；关闭句柄也不等于撤销管理员可以清理它来源版本的权力。
- **批量吞吐与失败确定性冲突时，宁拒整批。** 批量低的进程开销与网络效率有价值，若某一项缺失而返回少了一项，其他结果转成 NULL 就可能误为附件缺失、丢掉地址对齐。正确指向必须是确定的，或请示具体错误。
- **协议优化不能改变语义。** 并行直读、可重试链接、回退代理与版本锁定共存在同一个接口下。快于纯代理的路由，如果回退时换了版本或把错误当空二进制，就不值得保留。

## 边界与常见误解

**“整个 `fetch_blobs` 也能在内存只留被消费的前几块，因此够大附件又何须句柄？”** 错。整取结果包含全部所需载荷；对超大单件改走文件分段属于内部完成一个完整返回值的手段，不是流式内存界的替代。超大附件只读一页用范围接口，逐段读取用句柄。

**“偏移越界会自动截到文件尾；少一行就给空值，之后仍返回其它元素。”** 本地 Getter 的文档、远端范围协议和 Rust `RemoteBlobFile` 都明确区分，NULL 附件产生 NULL，合法空区间给空字符串，缺失或删除行、远超附件和算术溢出按错误返回。不同函数引用的服务端 400 信息可能以不同错误类别呈现，判定时不能只猜 HTTP 响应是否成功。

**“能给出预签名地址，是否意味着读到别的版本也无妨？”** 不能。预签名只改访问路径，不改变快照检查；链接刷新仍要核对同一逻辑尺寸和基址，且只读范围请求的兼容回退不会授权重试有副作用的写入。

**“`buffer_size` 数值越大，任何随机访问都会一次预取并更快。”** 这里只控制顺序预读，显式范围绕过该缓存。对常量 0 也不能说必须禁止，客户端校验不允许负数，实际允许零来关闭预读。

**“远端文件关闭就立即同步取消整个底层连接，或者只是丢弃一个 Python 对象就好。”** 先分清传输中的读、尚未消费的缓存、应用句柄。源码里的 `close` 做的是状态标记、通知及清缓存，不阻止已经开始的一段 I/O 使用自己已获得的字节；这是把响应等待尽快还给调用者。释放对象可能最终触发清理，但标准用法通过上下文管理显式关闭，且文件自己关闭不代表该版本可以立即被 prune。

**“LanceDB 在客户端把多个小范围合并成大范围，再按物理块对齐。”** 本仓可追的是输入被分封到 64 MiB 预算、1024 个范围、按路由拆批、并发和重新拼装，以及 Lance 依赖提供区间取数器。仅凭本仓不能得出多个不连续区间已被客户端合并或物理块大小固定；文件读写底层由依赖实现，正文不替它编造。

## 源码落点

- 对外入口：[table.rs 的 Blob 取数段](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table.rs#L1595-L1756)、[本地实现](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table.rs#L4943-L4981)。
- 原生取数与错误：[blob.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/blob.rs#L340-L378) 的区间结构；[L650-L890](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/blob.rs#L650-L890) 的校验、诊断、对齐和位置入口。
- Python 行为：[table.py](/D:/opensource-repos/vector/lancedb/python/python/lancedb/table.py#L3033-L3189)；[BlobFile](/D:/opensource-repos/vector/lancedb/python/python/lancedb/_blob.py#L98-L197)；[行标识与查询快照](/D:/opensource-repos/vector/lancedb/python/python/lancedb/_blob.py#L404-L461)。
- 远端实现：[blobs.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table/blobs.rs#L1415-L1473) 的直读请求器；[L1524-L1613](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table/blobs.rs#L1524-L1613) 的整取；[L1957-L2468](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table/blobs.rs#L1957-L2468) 的批量范围与协商；[L2502-L2922](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table/blobs.rs#L2502-L2922) 的句柄与描述符。
- 测试记录：[顺序、NULL 与空区间](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table/blobs.rs#L4485-L4556)；[缺失与无效范围](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table/blobs.rs#L4559-L4595)；[旧协议按 1024 分封并维持身份](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table/blobs.rs#L4598-L4658)。

## 参考

- [Apache Arrow 列式格式](https://arrow.apache.org/docs/format/Columnar.html)：变长二进制偏移、NULL 位图与 IPC，帮助区分有效空串和缺失值。
- [Lance 格式仓库](https://github.com/lance-format/lance)：原生取数、Blob 编码和快照签出由依赖定义；本篇不复制其未展开的内部实现。
- [HTTP Range Requests](https://www.rfc-editor.org/rfc/rfc9110)：范围头与 416 响应；远端文件在实际代码里区分请求与探测。

## 与主核 / AI 的关系

RAG 的召回结果可以只带文件标识或短摘要，等应用决定要引用哪一条之后，再取附件头部、授权页或完整的可传文件。与向量生成一起运行时，控制流量的是 API 到手的数据形状：如果助手只是想判断扫描件是否可读，一般先读一个受控小范围，再把必要证据交给下游；如果下游要全文，取完整字节并非免费。多个范围合在一起取得后，也仍是调用员的实际材料，不由模型在推理中声称已读过的文件代替。保留版本和记录读取失败，有助于复核引用，但清理策略仍决定这份历史还能保留多久。

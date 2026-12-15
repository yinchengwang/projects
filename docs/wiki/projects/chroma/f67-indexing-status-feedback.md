---
project: chroma
feature: indexing-status-feedback
title: IndexStatus 索引状态反馈：用位点差告诉你索引追到哪了
page_type: feature
schema_version: 2
refs:
  - path: rust/types/src/api_types.rs
    symbols: [IndexStatusResponse, IndexStatusError]
  - path: rust/frontend/src/server.rs
    symbols: [indexing_status, collection_index_status]
  - path: rust/frontend/src/impls/service_based_frontend.rs
    symbols: [indexing_status, scout_logs]
  - path: rust/chroma/src/collection.rs
    symbols: [get_indexing_status]
  - path: chromadb/api/fastapi.py
    symbols: [_get_indexing_status]
  - path: chromadb/api/types.py
    symbols: [IndexingStatus]
  - path: chromadb/test/api/test_indexing_status.py
    symbols: [test_indexing_status_empty_collection, test_indexing_status_after_add, test_indexing_status_batch_progression]
---

# IndexStatus 索引状态反馈：用位点差告诉你索引追到哪了

## 先讲个场景

一个集合刚建好，应用立刻灌进去一万条向量，然后马上发查询，期望新向量出现在结果里。与此同时，后台的 compaction 还没把这一万条写进 HNSW 索引。如果查询只看已经建好的段，这批新数据就会"消失"；但如果查询每次都全表扫描日志，又完全放弃了索引带来的加速。调用方需要一个答案：**现在到底有多少操作已经被索引、还有多少在队列里等着追？** Chroma 把这个答案做成一个只读接口 `get_indexing_status`：它不触发索引、不阻塞写入，只返回一个 progression——索引追平了多少、还差多少、整体进度是多少。

这个接口的返回值看似朴素，只有四个字段：`num_indexed_ops`、`num_unindexed_ops`、`total_ops` 与 `op_indexing_progress`。但它的算法完全建立在 chroma 的核心事实上——**日志位点就是索引进度的刻度**。集合的 `log_position` 表示已经合拢进索引的位点，`scout_logs` 侦察到的上界表示当前日志末尾，两者的差就是尚未索引的操作数。这里没有任何"索引线程上报完成度"的回调，也没有维护一张独立的状态表；进度是从两个已有的位点现算出来的。

这一页要讲清楚四件事：四个字段各自代表什么、为什么 `scout_logs` 必须在拿到集合之后才调用、进度为 0 或 1 时分别意味着什么，以及为什么"刚建的集合立刻查询也能返回结果"这件事并不是靠这个接口，而是靠查询路径自身的扫描兜底——状态反馈只是把兜底的必要性量化给你看。三张图分别从集合状态、判定矩阵与逐步状态变化三个角度切入。

## 一句话职责

`IndexStatusResponse` 用集合 `log_position` 与 `scout_logs` 侦察到的日志上界之差，报告已索引操作数、未索引操作数与 `op_indexing_progress`；它让调用方量化"索引还差多少没追上"，而查询的即时可见性由独立的日志扫描兜底机制保证。

## 机制是什么

### 一个只读接口，从前端到客户端的三段路

`indexing_status` 的 HTTP 端点位于 `/api/v2/tenants/{tenant}/databases/{database}/collections/{collection_id}/indexing_status`，是 GET 请求。前端 `server.rs` 里的 `indexing_status` handler 先累加 `collection_index_status` 计数器、打一条结构化 tracing、过 scorecard 限流，然后以 `AuthzAction::Count` 鉴权，建一个 `CollectionReadContext` 计量上下文，最后把 tenant、database_name 与 collection_id 交给 frontend 的 `indexing_status`。Rust 客户端的 `ChromaCollection::get_indexing_status` 用 `send::<(), IndexStatusResponse>` 发一个 `Method::GET` 到 `indexing_status` 路径；Python 的 `FastAPI._get_indexing_status` 则 GET 同一个相对路径并把 JSON 组装成 `IndexingStatus` dataclass。三端共用同一份四字段结构，没有额外状态。

### 进度是两个位点相减，不是索引线程上报

frontend 的 `indexing_status` 算法只有几行：先从目录缓存取集合，把 `collection.log_position` 转成 `u64` 作为 `num_indexed_ops`（负值会报内部错误）；然后调 `log_client.scout_logs(..., 0)` 拿日志上界，`saturating_sub(1)` 后作为 `enumeration_offset`，也就是 `total_ops`；未索引数 `num_unindexed_ops = total_ops.saturating_sub(num_indexed_ops)`；进度 `op_indexing_progress = total_ops == 0 ? 1.0 : num_indexed_ops / total_ops`。源码注释特意强调 `scout_logs` 必须在"拿到集合 + compaction offset 之后"调用，才能给出**严格保守**的未索引估计——如果顺序反了，侦察到的上界可能落后于刚提交的写，进度会被高估。

<figure class="wiki-viz" data-viz="chroma-is-state" data-kind="collection-state" data-title="一个集合被查询时索引状态与日志位点此刻的实际分布"></figure>

### 为什么侦察位点要减一

`scout_logs` 返回的是"下一个将被插入的位点"，而不是"最后一条已存在的操作"。所以 frontend 对它做 `saturating_sub(1)`，把这个"下一个空位"换成"当前最后一位"。源码注释写明这与 `log-service/src/lib.rs` 里的 `get_enum_offset_on_server` 用同一套逻辑。`saturating_sub` 的作用是：空集合侦察结果是 0，减一不能变成 -1 或 u64 下溢，于是停在 0，正好对应"零条操作"。这个细节决定了空集合的进度是 1.0 而不是 0.0 或 NaN——`test_indexing_status_empty_collection` 明确断言空集合的 `op_indexing_progress == 1.0`。

### 四个字段的不变式

四个字段之间有几条永远成立的关系：`num_indexed_ops + num_unindexed_ops` 在位点没倒退时等于 `total_ops`（`saturating_sub` 保证不会出负数）；`op_indexing_progress` 恒在 0.0 到 1.0 之间（`test_indexing_status_field_types` 断言这一点）；`total_ops == 0` 时进度定义为 1.0，表示"没有待索引工作"这个完备状态。后端用 u64 存三个计数、f32 存进度，Python dataclass 用 int 与 float 对应。注意 `num_indexed_ops` 数的是记录级的日志位点，而不是用户调用次数——`test_indexing_status_batch_progression` 里 2000 条记录对应 `total_ops = 2000`。

<figure class="wiki-viz" data-viz="chroma-is-matrix" data-kind="matrix-grid" data-title="索引状态的四个字段在空集合、追赶中与追平三种取值组合下的判定"></figure>

### 刚建的集合为什么立刻能查：扫描兜底不是状态接口做的

这是最容易误解的地方。`get_indexing_status` 只**报告**索引落后多少，它不参与查询结果的生成。刚写入的向量之所以立刻可见，是因为查询编排器在段内 HNSW 搜索之外，还会走一条"拉未合拢日志并物化"的路径：以 `collection.log_position` 为起点拉取日志，把同一 id 的多次操作折叠成物化记录，再作为第三路与段内候选归并。f49 的 `FetchLog`、`f48` 的三路归并讲的就是这件事。索引状态的用途是让调用方能解释"为什么这次查询慢了"——当 `num_unindexed_ops` 很大时，查询要扫描的日志多，延迟自然上升；当进度回到 1.0，查询几乎全部走索引。它是可观测性信号，不是可见性开关。

### 状态是即时快照，不是订阅

`indexing_status` 每次调用都重新取集合、重新侦察日志，不缓存、不订阅。连续两次调用之间若发生了写入或 compaction，数值就会变。`test_indexing_status_batch_progression` 观察的就是这个演进：一批写入后进度先掉到 0.0，随着 compaction 逐步推进到 0.5，最后回到 1.0。`test_indexing_status_concurrent_progress_variation` 更进一步——并发写入下多次采样会看到不同进度值，但都落在合法区间。理解"这是一次现算的快照"，就不会把它当成单调计数器来用。

<figure class="wiki-viz" data-viz="chroma-is-steps" data-kind="step-machine" data-title="一次写入到索引追平的四个状态推进步骤"></figure>

## 数据结构长什么样

### IndexStatusResponse：四个字段的最小结构

`rust/types/src/api_types.rs` 里的 `IndexStatusResponse` 派生 `Serialize`、`Deserialize`、`Debug` 与 utoipa 的 `ToSchema`，四个 pub 字段依次是 `op_indexing_progress: f32`、`num_unindexed_ops: u64`、`num_indexed_ops: u64`、`total_ops: u64`。它是纯数据载体的反面——没有任何方法，没有状态，每次请求现造一个。Python 侧 `chromadb/api/types.py` 的 `IndexingStatus` dataclass 是它的镜像：三个 int 加一个 float，字段名逐字对应。Rust 客户端 `chroma/src/types.rs` 把 `IndexStatusResponse` 与 `IndexStatusError` 一起 re-export，客户端直接拿到同一个类型。

### IndexStatusError：只有两种失败

`IndexStatusError` 有两个变体：`NotFound(String)` 表示集合不存在，映射到 gRPC 的 `NotFound`；`Internal(Box<dyn ChromaError>)` 包装其他错误，包括 `log_position` 无法转成 u64 的内部错误与 `scout_logs` 的传输错误。它实现了 `From<GetCollectionError>`：目录查询的 NotFound 原样转成 NotFound，其他转成 Internal。这条转换让前端的 `?` 运算符能直接把目录错误冒泡成索引状态错误。错误面这么窄，是因为这个接口只有"取集合"和"侦察日志"两步可能失败——它不解析 where、不做 embedding、不写任何状态，所以没有配额、维度、并发冲突那一大类错误。

### 三端调用链的形态

Rust 客户端 `get_indexing_status(&self)` 调 `self.send::<(), IndexStatusResponse>(true, "indexing_status", "indexing_status", Method::GET, None)`，第一个参数 `true` 表示只读请求——正因为是只读，它不需要运维配置事务能力或日志实现支持。Python 侧从 `Collection.get_indexing_status()` 到 `FastAPI._get_indexing_status`，最终 GET `/tenants/{tenant}/databases/{database}/collections/{id}/indexing_status` 并把 JSON 四字段填进 dataclass；`AsyncCollection` 有对应的异步版本。前端 handler 则把鉴权、计量、限流裹在真正计算之外。三端的字段名完全一致，所以进度数值在 Python、Rust、HTTP JSON 里都是同一份，不需要任何字段映射。

### 能力边界：本地通道不支持

值得写进"数据结构"层面的一个事实是：并非所有客户端实现都能产出这个结构。`chromadb/api/rust.py` 的 `RustBindings._get_indexing_status` 与 `chromadb/api/segment.py` 的 `SegmentAPI._get_indexing_status` 都直接抛 `NotImplementedError("Indexing status is not implemented for Local Chroma/SegmentAPI")`。也就是说 `IndexingStatusResponse` 这四字段只在连接集群前端时才有值；本地嵌入式模式根本不实现这个端点。这与条件事务（f65）的"租户 × 日志实现"门控是同类边界——接口存在不等于所有部署形态都支持，调用方要按通道判断。

### 状态快照与调用方式

`IndexingStatusResponse` 派生 utoipa 的 `ToSchema`，所以它会进 OpenAPI 文档，前端 handler 的 `#[utoipa::path]` 把这个结构挂在 200 响应体上。`IndexStatusError` 不进 schema，只通过 HTTP 状态码表达。结构上没有任何缓存字段——没有 timestamp、没有 version、没有 ETag——这从侧面印证它是"每次现算"的快照：如果它想表达"这个进度是哪个时刻的"，就必须额外带一个字段，而它没有。调用方拿到的永远是"此刻"的位点差。

## 怎么实现的

### 前端 handler 的六步外壳

`indexing_status` handler 本身不参与计算，它的职责是治理：计数、tracing、scorecard 限流、以 Count 权限鉴权、建 `CollectionReadContext` 计量上下文并 `start_request`，最后把身份校验后的 tenant/database/collection 交给 frontend。这条外壳与其他读接口（count/get）同构，说明索引状态被视为一次普通的只读目录+日志访问，走同一套治理管线。

### frontend 的四步计算

`indexing_status` 方法里：取集合 → `log_position` 转 u64 → `scout_logs(..., 0).saturating_sub(1)` → 三个减法与一个除法。顺序是硬约束：Wait 注释明确要求先取集合再侦察，保证估计保守。`saturating_sub` 在两处使用：侦察位点减一防下溢，总数减已索引数防负数。进度除法前判 `total_ops == 0`，避免除零。整个方法最后 `finish_request` 结束计量，返回 `IndexStatusResponse`。

### 保守估计的语义

所谓"严格保守"是指：返回的未索引数**不会小于真实值**。因为先取集合快照再侦察，任何在取快照之后新写入的操作都会被算进 `total_ops` 但还不在 `num_indexed_ops` 里，于是未索引数只会偏大不会偏小。对调用方来说，偏大是安全的——它会让你更倾向于走扫描兜底，不会漏掉新数据。

### 单位：一条记录一个位点，不是一次 API 调用

`num_indexed_ops` 来自 `collection.log_position`，`total_ops` 来自日志上界。`test_indexing_status_batch_progression` 给了权威口径：两批各 1000 条 add 之后，`total_ops = 2000`，允许的中间状态是 `num_indexed_ops` 为 0、1000、2000，对应进度 0.0、0.5、1.0。也就是说位点按**记录**推进，而不是按 API 调用次数——1000 条一批占 1000 个位点。把"ops"理解成"用户调用次数"会off-by-many：一次 add 一千条，进度不会只推进 1/1000，而是完整推进 1000。这个口径让进度直接反映记录级的索引覆盖率，代价是 `total_ops` 会随批量写入迅速变大。

### 空集合与并发的边界

空集合 `total_ops == 0`，进度定义为 1.0，未索引数为 0。一次 add 之后若尚未 compaction，`num_indexed_ops` 仍是 0 而 `total_ops` 变成 1，进度掉到 0.0——测试对此有明确断言。并发写入下，两次侦察之间可能夹进新写，进度值会波动，但不变式始终成立。这些边界都被 `test_indexing_status.py` 的若干用例覆盖。

### 与查询正确性的关系

索引状态不参与查询决策——worker 不知道这个接口的存在。查询的即时可见性靠拉取未合拢日志实现（f49/FetchLog + f48/三路归并）。因此"进度 0.0 但查询仍返回新数据"是正常状态，不是 bug。状态接口的价值是解释延迟来源与判断 compaction 是否跟上写入节奏。

## 一次操作里数据怎么变

设集合初始 `log_position = 0`，日志里也没有操作。第一次调用 `get_indexing_status`：`num_indexed_ops = 0`，`scout_logs` 返回 0（下一个插入位点），`saturating_sub(1)` 得 0，`total_ops = 0`，进度按定义取 1.0，未索引数 0。

应用一次 `add` 写入 1 条向量，日志记录一条，位点推进到 1，但 `collection.log_position` 还没动（尚未 compaction）。此时调用状态接口：`num_indexed_ops = 0`、`total_ops = 1`、`num_unindexed_ops = 1`、`op_indexing_progress = 0.0`。这个 0.0 不是"系统坏了"，而是"这条记录还没合拢进索引"。查询这条向量依然能返回——因为查询编排器以 `log_position = 0` 为起点拉到那条日志并物化。

后台 compaction 完成后，集合的 `log_position` 推进到 1，向量写进段内 HNSW。再次调用状态接口：`num_indexed_ops = 1`、`total_ops = 1`、`num_unindexed_ops = 0`、进度 1.0。若中间又写入一批 1000 条让 `total_ops` 到 1001，而 `log_position` 只到 1，则 `num_indexed_ops = 1`、`num_unindexed_ops = 1000`、进度 ≈ 0.001——这正是 `test_indexing_status_batch_progression` 那样按记录推进的中间态，测试允许的三档是 0/1000/2000 条已索引对应的 0.0/0.5/1.0。

走两个失败分支：若 tenant 不存在或集合已被删，目录查询返回 `GetCollectionError::NotFound`，`From` 实现把它转成 `IndexStatusError::NotFound`，前端映射为 HTTP 404，`test_indexing_status_not_found` 对此有断言（错误信息里含 not found / does not exist / soft deleted 之一）。若 `log_position` 因数据损坏变成负数，`try_into::<u64>` 失败，frontend 构造一个带 `tonic::Status::internal` 的 `IndexStatusError::Internal`，前端映射为 500。因为算法只有取集合和侦察两步，失败面也就这两类——没有配额超限、没有维度不符、没有并发冲突，这些属于写路径的错误在这里根本不会发生。

再看并发写入下的快照序列。设 T0 时集合 `log_position = 100`、`scout_logs` 上界 100，进度 1.0；在 handler 取完集合之后、侦察之前，另一个客户端追加了 50 条记录，上界变成 150。handler 这轮算出的 `num_indexed_ops = 100`、`total_ops = 149`（上界 150 减一）、未索引 49、进度约 0.67——注意它把"取集合之后才发生"的写也算进了待索引量，这正是保守性的体现：调用方看到 0.67，会预期查询还要扫描约 49 条日志。下一轮调用取到新的 `log_position`（若 compaction 已推进）或同样的值，进度随之上升或保持。`test_indexing_status_concurrent_progress_variation` 反复采样并发写入下的状态，得到的进度值会不同，但全部落在 [0.0, 1.0] 且满足字段不变式——这说明即时快照可能有噪声，却不会出现自相矛盾的数字。

## 关键取舍

**位点差而非计数器**：不维护独立的进度表，直接用 `log_position` 与日志上界相减，状态永远与底层一致，代价是进度以记录级位点为单位，不直接等于向量条数的绝对进度。

**先取集合、后侦察的顺序**：这是保守性的来源。反过来先侦察再取集合，侦察结果可能落后于随后读到的集合写入，未索引数会被低估——而低估意味着调用方误以为索引已追平，从而对延迟异常毫无准备。多报一点没关系，少报会误导。

**用 saturating_sub 而非普通减法**：两处减法都可能在边界上得到负数（空集合侦察 0 减一，或日志位点倒退），u64 下溢会变成天文数字。饱和减法把它们钳在 0，让"没有待办"和"已经追平"都归结到同一个稳定状态。

**不进查询决策**：worker 的编排器不知道状态接口的存在，扫描兜底是它自己的逻辑。把可观测性与正确性路径解耦，状态接口可以自由演进（加字段、改算法）而不影响查询结果。

**保守优先**：先取集合再侦察，宁可高估未索引数，也不漏报；调用方据此偏向扫描兜底，正确性优先于进度数字的精确。

**只读可观测**：状态接口完全不参与查询决策，也不触发 compaction；它把"查询为什么慢"解释给你，但不改变查询结果。好处是职责单一，代价是调用方不能靠它优化查询路径。

**空集合进度 1.0**：把"没有待办工作"定义为完成，与直觉可能相反，但符合"进度=已完成/总量"在总量为零时的极限语义，且被测试固化。

## 边界与常见误解

- **误解：`num_indexed_ops` 是已索引的向量条数。** 它数的是记录级日志位点；在测试口径下 2000 条记录对应 `total_ops = 2000`，但它不是用户调用次数。
- **误解：只有 HTTP 通道能查索引状态。** Rust 客户端 `get_indexing_status` 与 Python 的 FastAPI 通道都可以；但本地嵌入式通道的 `RustBindings` 与 `SegmentAPI` 对 `_get_indexing_status` 直接抛 `NotImplementedError`。
- **误解：进度 0.0 表示查询查不到新数据。** 查询走日志扫描兜底，新数据照样可见；0.0 只说明索引还没追上。
- **误解：这个接口会触发或加速 compaction。** 它是纯只读快照，不写任何状态。
- **误解：空集合进度应该是 0.0。** 源码与测试都定义为 1.0——没有待索引工作就算完成。
- **误解：多次调用会看到单调上升的进度。** 并发写入会让进度回落；它是即时快照，不是单调计数器。
- **误解：前端用它决定是否扫描日志。** worker 完全不知道这个接口；扫描兜底是查询编排自身的逻辑。
- **误解：进度为 1.0 就表示索引文件一定已经落盘到对象存储。** 它只表示 `log_position` 追平了侦察上界；`log_position` 的推进来自 compaction 完成，与段文件的持久化是两个时刻。
- **误解：`num_unindexed_ops` 是精确的待索引记录数。** 它是保守估计，写入并发时会高估（正因如此才安全）；不要在容量规划里把它当精确值。
- **误解：空集合的 1.0 与追平后的 1.0 是两种不同状态。** 从字段上无法区分——两者都是 `total_ops` 与 `num_indexed_ops` 相等的结果，这是结构刻意保持简单的代价。

## 源码落点

| 关心什么 | 去哪看 |
|---|---|
| 四字段结构 | `rust/types/src/api_types.rs` 的 `IndexStatusResponse` |
| HTTP 端点与鉴权计量 | `rust/frontend/src/server.rs` 的 `indexing_status` |
| 位点差算法 | `rust/frontend/src/impls/service_based_frontend.rs` 的 `indexing_status` |
| Rust 客户端封装 | `rust/chroma/src/collection.rs` 的 `get_indexing_status` |
| Python 客户端封装 | `chromadb/api/fastapi.py` 的 `_get_indexing_status` |
| 行为契约测试 | `chromadb/test/api/test_indexing_status.py` |

## 参考

- [Chroma GitHub 仓库](https://github.com/chroma-core/chroma)
- [Chroma 文档：集合操作](https://docs.trychroma.com/docs/collections/collections)
- [Chroma Python API 源码](https://github.com/chroma-core/chroma/blob/main/chromadb/api/fastapi.py)

## 与主核 / AI 的关系

对 RAG 应用而言，索引状态是把"写入可见"与"索引已建"之间那段时间差显式化的可观测信号。刚灌入大量文档后，查询会同时走索引段和日志扫描，延迟高于稳态；调用方可以用 `op_indexing_progress` 判断什么时候进入稳态，再决定是否放开流量或调整 compaction 节奏。它不是正确性开关——Chroma 靠日志扫描兜底保证新写入立即可查——但它让"为什么这批查询慢"有了可解释的量化依据。

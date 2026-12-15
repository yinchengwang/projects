---
project: qdrant
feature: remote-graph-quantized-source
title: 远程索引建图：只把量化码流给索引服务
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/index/hnsw_index/hnsw/build/remote_steps.rs
    symbols: [build_args, worth_remote, RemoteBuildArgs]
  - path: lib/segment/src/index/hnsw_index/hnsw/build/remote_builder.rs
    symbols: [RemoteBuilder, RemoteState, build_remotely, OnFailure, RETRY_BACKOFF, MAX_RETRY_BACKOFF]
  - path: lib/segment/src/index/hnsw_index/remote/wire.rs
    symbols: [VectorSource, RemoteGraphParams, RemoteQuantization, QuantizerParameters]
  - path: lib/segment/src/vector_storage/quantized/quantized_vectors/remote.rs
    symbols: [remote_quantization, remote_code, RemoteQuantizedBuilder, builds_from_codes]
  - path: lib/segment/src/index/hnsw_index/remote/registry.rs
    symbols: [read_vectors, READ_CHUNK_BYTES, bytes_served]
  - path: lib/segment/src/index/hnsw_index/remote/executor.rs
    symbols: [read_quantized, build_requested_graph, WireGraph]
  - path: lib/segment/src/index/hnsw_index/remote/mod.rs
    symbols: [OnFailure, RemoteIndexingConfig, TaskSubmission]
---

# 远程索引建图：只把量化码流给索引服务

## 先讲个场景

一个集合要建 HNSW 图。本地节点算力有限，而集群里有一台共享的索引服务，可能带 GPU。qdrant 允许把这次建图外包出去：核心侧提交一个任务，索引服务按同一套图构建器建出图，再把图回传、由核心装进段里。但有个绕不开的问题——索引服务要打分才能建图，打分要向量。把原始浮点向量跨节点传过去，带宽和存储都要按 512 字节一条算，代价不小。

如果这段向量已经做了量化，而且量化方式支持"只用码打分"（标量、二值、Turbo），核心侧就可以只把短码流过去。`VectorSource::Quantized` 就是这条路径：核心用 `QuantizedVectors::remote_code` 逐点取码，经 `ReadVectors` 分块流给索引器；索引器用码和 `RemoteQuantization` 携带的编码参数重建一份内存量化存储，再跑同一个 `build_requested_graph` 建图。原始向量一个字节都不传。乘积量化是例外——它的查询要从原始向量编码，所以走 `VectorSource::Storage`。

外包也可能失败：索引器不可达、任务被拒、租约过期、上传的图校验不过。`OnFailure` 决定怎么办——`Local` 立刻本地重建，`Retry` 按退避重试几次再本地重建。这一页从任务提交、码流、图回传三段时序出发，拆到传原始向量与传量化码的体积账、失败回退的分叉判定，以及"为什么同一个图构建器能在两边复用"。

<figure class="wiki-viz" data-viz="qdrant-remote-submit-roundtrip" data-kind="sequence-diagram" data-title="核心提交任务到索引器回传图的三段往返：提交、流码、收图"></figure>

## 一句话职责

远程索引建图把 HNSW 建图外包给索引服务：核心侧按 `build_args` 判定资格，用 `VectorSource::Quantized` 只把量化码经 `ReadVectors` 流给索引器；索引器按 `RemoteGraphParams` 装配量化存储并跑同一个 `build_requested_graph` 建图回传；失败时按 `OnFailure` 退回本地 `cpu` 构建器重建。

## 机制是什么

### 它解决什么

**第一，把建图算力外包，同时保住带宽。** `RemoteIndexer` 让共享索引服务（可能有 GPU）承担建图；`VectorSource::Quantized` 让量化段只传码不传原始向量，带宽按码长付。两者叠加，才让"远程建图"既快又省。

**第二，复用同一个图构建器。** 核心侧的 `GraphBuilder` 与索引器侧的 `executor` 都调 `build_requested_graph`——索引器用码重建的量化存储喂给它，和本地用原始向量建图走的是同一套算法。这样远程图的形状和本地图一致，不存在"两套实现结果不同"的问题。

**第三，把失败变成可处理的分支。** `TaskSubmission` 带租约与格式版本；`OnFailure` 与 `max_retries` 把"失败后怎么办"显式化。远程失败不是一个致命错误，而是退回本地构建的触发条件——用户最终仍然拿到图。

### 它不解决什么

- **不外包多向量。** `build_args` 明确对 `multivector_config.is_some()` 返回 None，多向量图在本地建。
- **不外包小数据。** `worth_remote` 要求 `vector_bytes >= min_index_size_bytes`，小库走本地更划算。
- **不传原始向量给 PQ 量化源。** 乘积量化的查询要从原向量编码，故 `remote_quantization()` 对 PQ 返回 None，走 `VectorSource::Storage`。
- **不直接给索引器图边。** 核心只传参数与向量/码，图由索引器自己建；核心不接受"半成品图"。
- **不保证一定成功。** 任务可能被拒、租约可能过期、图可能校验不过；这些都有对应的回退路径。

### 上下游是谁

- **入口**：`HNSWIndex::build` 在构建期调 `remote_steps::build_args`，判定是否值得远程。
- **核心侧**：`RemoteBuilder` 注册任务、提交、等图、重试或回退；`registry::read_vectors` 按 `VectorSource` 提供码或原始向量字节。
- **索引器侧**：`executor::read_quantized` 用 `RemoteQuantizedBuilder` 把码流重建为 `QuantizedVectors`，再跑 `build_requested_graph` 建图，封装成 `WireGraph` 上传。
- **回退**：本地 `GraphBuilder`（`cpu`）在 `RemoteState::FellBack` 时接手，连 payload 块一起建。

## 数据结构长什么样

### VectorSource：两种数据形态的枚举

`VectorSource` 有两个变体：`Storage` 表示经 `ReadVectors` 传存储原生字节（float32 原样、float16/uint8 原样、Turbo 存储已编码），是无损的；`Quantized` 表示传量化码，按 `RemoteGraphParams::quantization` 解释。注释明确 `Quantized` 用于"建图只靠码打分"的量化（标量、二值、Turbo），索引器建出的图与本地一致，只是字节数少一截。

### RemoteGraphParams：索引器的建图说明书

`RemoteGraphParams` 带 `vector_name`、`dim`、`datatype`、`distance`、`multivector_config`、`index: RemoteIndexParams`、`point_count`、`vector_representation`、`vector_source`、`quantization`、`has_payload_blocks`、`max_block_wait`。它是传输无关的——gRPC 层负责与 protobuf 互转。注释强调：任务把"要建什么索引、参数多少"先交给入口点，入口点可以在任何数据移动前拒绝它不建或建不了那么大的索引。

### RemoteQuantization 与 QuantizerParameters

`RemoteQuantization` 由 `config: QuantizationConfig` 与 `parameters: QuantizerParameters` 组成。后者是 `Scalar(ScalarParameters)`、`Binary(BinaryParameters)`、`Turbo(TurboParameters)` 三选一——PQ 不在其中。`remote_quantization()` 对 Scalar/Binary/Turbo 的 Ram/Mmap/Chunked 各变体返回对应参数，对全部 PQ 与多向量变体返回 None。`RemoteQuantizedBuilder::new` 还会校验 config 与 parameters 匹配，不匹配报服务错误。

### RemoteIndexingConfig：外包策略的四组参数

`RemoteIndexingConfig` 带 `min_index_size_bytes`（D11，低于此值不外包）、`min_healing_coverage`（D12，旧图覆盖率低于此值就重建而非本地修补）、`heartbeat_timeout`（运行任务租约）、`queue_timeout`（排队任务租约）、`on_failure`、`max_retries`、`max_block_wait`。租约分开是因为"排队中的任务没人心跳"——不能用同一个超时判。

### RemoteBuilder 的状态机

`RemoteBuilder` 有 `RemoteState::Pending`、`Built`、`FellBack` 三态，持有本地 `cpu: GraphBuilder` 作为回退。它把每次尝试共享的东西放进 `Prepared`：`params`、`deleted` 位图、`counter` 进度计数、`first` 第一次提交结果。`attempts` 按 `OnFailure::Local` 为 1、`OnFailure::Retry` 为 `1 + max_retries` 计算。

### WireGraph 与图格式版本

`GRAPH_FORMAT_VERSION_V1` 是核心能读的图格式版本，`SUPPORTED_GRAPH_FORMAT_VERSIONS` 随任务发出，索引器必须用其中之一回答。版本化让索引器升级时可以渐进：核心在读侧保留旧格式，直到没有索引器再发旧版。这是跨节点协议的基本纪律——先把格式当契约，再谈数据。

### deleted 位图与点偏移空间

`params.point_count` 是段内点偏移的总数（含已删点），范围 `0..point_count`。准备阶段构造 `deleted` 位图：默认全 true，再把 `local.points` 里要建索引的点清成 false。`ReadVectors` 对删除点返回空条目，索引器据此跳过——但点偏移本身仍占位，保证两端对"第几个点"的理解一致。索引器侧还会为每个点建一个 `InMemoryIdTracker`，把 `0..point_count` 映射成点 ID，让图边里的邻居引用不需要额外的外部 ID 转换。这套"偏移空间一致、删除靠位图"的约定，是两端能复用同一构建器的前提。

### payload 块的流式准备

`RemoteGraphParams.has_payload_blocks` 告诉索引器是否会收到 payload 块。核心在提交第一个任务后才并行准备块，由 `BlockStream` 经 `ReadPayloadBlocks` 长轮询流式发出；索引器建主图的同时 consume 这些块。这样"准备块"与"建主图"重叠，避免先攒齐所有块再开始建图的串行等待。`max_block_wait` 规定索引器等下一块的最长时间，超过就判任务失败——防止核心卡在准备阶段时索引器无限等下去。

<figure class="wiki-viz" data-viz="qdrant-remote-code-vs-raw-size" data-kind="state-diff" data-title="传原始向量与传量化码的体积差异：一条向量 512 字节 vs 一条码 32 字节"></figure>

## 怎么实现的

### 第一步：判定是否值得远程

`build_args` 先拿 `remote_indexer()`，取 `RemoteVectorLayout`，算 `vector_bytes = total × dim × element_size`。`worth_remote` 比 `min_index_size_bytes`。多向量直接返回 None。然后决定数据源：`builds_from_codes` 闭包验证段内量化能否纯靠码打分，能则 `remote_quantization()` 取出参数，源设为 `VectorSource::Quantized`；否则源设为 `VectorSource::Storage`。

### 第二步：准备任务并首次提交

`RemoteBuilder::start` 调 `params` 把本地构建参数（HNSW 的 m/m0/ef_construct/entry_points_num、payload 块参数、主图算法）装进 `RemoteGraphParams`，构造 `deleted` 位图与进度计数，用 `submit_attempt` 立刻发第一次提交。`first` 保留这次结果，避免重复提交。

### 第三步：索引器取任务并流码

索引器用 `GetTask` 拿到任务后反复调 `ReadVectors`。`registry::read_vectors` 按 `vector_source` 分派：`Storage` 分支从 vector_storage 取 `vector_bytes_opt`；`Quantized` 分支从 quantized_vectors 取 `remote_code(point)`。空条目表示该点无向量或不参与建图。每次读取按 `READ_CHUNK_BYTES` 封顶，返回的 `next` 偏移告诉索引器从哪继续。

### 第四步：索引器重建量化存储

`executor::read_quantized` 发现 `vector_source == Quantized` 时，用 `RemoteQuantization` 造 `RemoteQuantizedBuilder`——它按 `QuantizerParameters` 与 config 重建 `vector_parameters`，算出 `code_size`，把每条码 `push` 进一个内存 `QuantizedRamStorageBuilder`。`finish` 按参数分派回 ScalarRam/BinaryRam/TQRam，得到 `QuantizedVectors`。索引器还显式校验 `builds_from_codes(0)`，防止量化方式其实需要原向量却走错分支。

### 第五步：复用同一个图构建器建图

索引器调 `build_requested_graph`，传入重建出的量化存储、删除位图、id tracker 与 payload 块读者。图构建器和本地是同一份代码——区别只是打分时用的是量化存储。建完的 `GraphLayersBuilder` 被封装成 `WireGraph`，附上格式版本上传。核心侧 `handle.wait` 收到 `TaskOutcome::Graph` 后调 `into_graph_layers_builder` 还原，放进 `cpu` 的图里。

### 第六步：失败按 OnFailure 分叉

`build_remotely` 的循环按 `attempts` 跑。`SubmitError::Transient` 直接进下一轮；`SubmitError::Permanent` 立刻 break 回退。`TaskOutcome::Failed`/`Rejected` 记指标后继续或 break——"图被拒"立刻 break，因为重传同样数据只会再建出无效图。`QueueTimeout`/`LeaseExpired` 取消任务并可能重试。每次重试前有退避 `RETRY_BACKOFF × 2^(attempt-1)`，封顶 `MAX_RETRY_BACKOFF`。

### 第七步：本地回退接手

循环结束返回 `Ok(None)` 表示远程不可用，外层 `cpu` 构建器接手，连主图和 payload 块一起本地建。`RemoteState::FellBack` 记下这个状态。用户看到的结果仍是完整图——只是建图发生在本地、慢一些。这正是"外包失败也能按时产出索引"的全部含义。

### 第八步：旧图覆盖率的本地修补

若段已有旧图，`heals_locally` 比较 `old_index.coverage(point_count)` 与 `min_healing_coverage`。覆盖够高就本地修补旧图（`kept_local_for_healing`），覆盖太低则远程从头建（`remote_over_healing`），因为修补一张只覆盖少量点的图成本接近全建。这是远程与本地之外的第三条路——用旧图加速。

<figure class="wiki-viz" data-viz="qdrant-remote-fallback-fork" data-kind="flow-chart" data-title="拼装失败时回退本地建的分叉判定：永久拒绝、图被拒立即回退，瞬时错误按退避重试"></figure>

## 一次操作里数据怎么变

一次"标量量化段远程建图成功"的数据流：

| 步 | 动作 | 数据状态 | 结果 |
|---|---|---|---|
| 0 | `build_args` 判定 | `vector_bytes` 达标、非多向量、码可打分 | 源定为 Quantized |
| 1 | 提交任务 | `TaskSubmission` 带参数与租约入队 | 任务待取 |
| 2 | `ReadVectors` 流码 | 核心逐块发 `remote_code(point)` | 索引器收码 |
| 3 | 重建量化存储 | `RemoteQuantizedBuilder` 装出 ScalarRam | 索引器可打分 |
| 4 | `build_requested_graph` | 用码建主图与 payload 块图 | 图就绪 |
| 5 | 上传 `WireGraph` | 带格式版本的图回传 | 核心收图 |
| 6 | `into_graph_layers_builder` | 图装入段的图槽 | 段有了 HNSW 图 |

第 2 步是这条链的核心：传的是每点一条的短码，不是原始向量。第 3 步把码变回可打分的存储，第 4 步复用本地同款构建器。第 6 步之后，段的行为和不远程建图的段没有区别——图已经在那了。

### 换成 PQ 或原始段

若量化是 PQ，`remote_quantization()` 返回 None，`build_args` 把源设为 `Storage`。`ReadVectors` 的 `Storage` 分支传存储原生字节，索引器用 `read_storage` 重建浮点存储建图——图一样，但带宽按原始向量付。若段根本没有量化，同理走 Storage。也就是说，远程建图与量化码传输是两个正交开关：可以远程但传原始向量，也可以本地建但用量化打分。

### 失败时的数据流

若任务在第 1 步被永久拒绝，循环 break 返回 None，`cpu` 用原始向量（或量化存储，取决于本地配置）重建。若第 2 步码流中途 token 被撤销，`read_vectors` 报权限错误，索引器 `fail`，核心收到 `TaskOutcome::Failed`，按 `OnFailure` 决定是否重试。无论哪条路，段最终都有图——只是路径不同。

### 取消与租约 Revocation

重试或本地回退前，核心会 `indexer.cancel(task_id, token)` 并丢弃 handle。丢弃 handle 会撤销 token——下一次心跳拿到 `CANCEL`，索引器停止工作。这一步很重要：排队中的旧任务可能还在某处等着，若不撤销 token，它可能在新任务之外偷偷完成并上传一张没人要的图。`queue_deadline` 让核心放弃无人认领的任务，token 撤销则让服务端真正停下它。

### 从索引器看一次任务的全生命周期

索引器的视角与核心互补：`GetTask` 拿参数 → 按 `ReadVectors` 分块读码或向量 → 按 `ReadPayloadBlocks` 长轮询收块 → 周期性 `heartbeat` 上报进度并确认租约 → 用 `build_requested_graph` 建图 → `upload(WireGraph)` 或 `fail(reason)`。每一步都可能在 token 被撤销后立即失败。这个视角解释了为什么核心侧要区分"瞬时错误"和"图被拒"——前者可能只是索引器短暂不可达，后者说明这次任务的数据本身有问题。

## 关键取舍

**传码 vs 传原始向量。** 码体积小、可纯码打分，但只有 Scalar/Binary/Turbo 支持；PQ 必须传原向量。`remote_quantization()` 对 PQ 返回 None 是这条边界的守卫。

**复用图构建器 vs 两套实现。** 索引器重建量化存储后跑同一个 `build_requested_graph`，换来远程图与本地图形状一致；代价是索引器也要具备重建量化存储的能力。

**租约分离 vs 一刀切。** `queue_timeout` 与 `heartbeat_timeout` 分开，因为排队任务不心跳；换来排队不会被误杀，代价是两个超时都要配。

**立即回退 vs 重试。** `Permanent` 拒绝与图被拒立刻本地建，`Transient` 与租约过期才重试；省掉注定失败的重试，代价是策略分支更多。

## 边界与常见误解

- **以为远程一定传原始向量。** 不是。量化段且码可打分时走 `VectorSource::Quantized`，只传码；PQ 或无量化才传原始字节。
- **以为 PQ 也能只传码。** 不能。`remote_quantization()` 对全部 PQ 变体返回 None，因为 PQ 查询要从原向量编码。
- **以为多向量也能外包。** 不能。多向量比较要打所有子向量对，成本太高，`build_args` 对它直接返回 None。
- **以为小库也值得远程。** 不值得。`worth_remote` 用 `min_index_size_bytes` 卡住小库。
- **以为索引器收到的是完整段。** 不是。它只收 `RemoteGraphParams` 与向量/码流，自己重建存储、自己建图；核心传参数不传图。
- **以为失败就是报错给用户。** 不是。远程失败触发 `OnFailure` 回退，本地构建器接手，用户仍拿到图。
- **以为排队任务也心跳。** 不。`queue_timeout` 专门管排队期，运行期才靠 `heartbeat_timeout`，两者不能混用。
- **以为旧图一定本地修补。** 不一定。覆盖率低于 `min_healing_coverage` 时反而远程从头建，修补少量点的图并不划算。
- **以为取消任务就够了。** 不够。核心还要丢弃 handle 撤销 token，否则排队中的旧任务可能在别处偷偷完成并上传没人要的图。
- **以为 payload 块要先攒齐才建图。** 不。核心提交首个任务后才并行准备块、流式发出；索引器建主图的同时 consume，两者重叠省掉串行等待。

## 源码落点

下表把本文关键符号落到真实文件。读码顺序建议：`remote_steps.rs` 看资格判定，看 `wire.rs` 的参数结构，再看 `remote_builder.rs` 的提交与回退循环，最后跨到 `registry.rs` 与 `executor.rs` 看码流两端。`remote.rs` 是"码从哪来、怎么还原"的枢纽。

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/index/hnsw_index/hnsw/build/remote_steps.rs` | `build_args` / `worth_remote` | 资格判定与数据源选择 |
| `lib/segment/src/index/hnsw_index/hnsw/build/remote_builder.rs` | `RemoteBuilder` / `build_remotely` | 提交、等待、重试、回退的状态机 |
| `lib/segment/src/index/hnsw_index/remote/wire.rs` | `VectorSource` / `RemoteGraphParams` | 传输无关的图构建说明书 |
| `lib/segment/src/vector_storage/quantized/quantized_vectors/remote.rs` | `remote_code` / `RemoteQuantizedBuilder` | 码的取出与索引器侧重建成存储 |
| `lib/segment/src/index/hnsw_index/remote/registry.rs` | `read_vectors` | ReadVectors 按源分派与分块 |
| `lib/segment/src/index/hnsw_index/remote/executor.rs` | `read_quantized` / `build_requested_graph` | 索引器重建与复用图构建器 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`hnsw_index/remote/` 与 `hnsw/build/remote_*.rs` 的直接出处。
- [Qdrant HNSW 与量化文档](https://qdrant.tech/documentation/concepts/indexing/)：图索引与量化配置的用户侧说明。

## 与主核 / AI 的关系

主核（`engine/db/`）若要把重计算外包、同时压低跨节点带宽，这一页提供五条可迁移经验。

1. **先判资格再外包。** `worth_remote` 按数据量、多向量、码可打分三道关筛选；给 agent 写任务卸载时，把"值不值得外包"做成显式判定，别一上来就传数据。
2. **可传输的最小表示。** 只传码不传原向量，索引器按参数重建存储；给 agent 设计跨节点协议时，传"重建所需的参数 + 压缩表示"而非完整对象。
3. **协议先版本化。** `GRAPH_FORMAT_VERSION_V1` 随任务发出，读侧保留旧格式；给 agent 写节点间契约时，先把格式当版本化接口。
4. **失败是分支不是异常。** `OnFailure` 让远程失败显式回退本地；给 agent 写分布式流程时，把"失败后怎么办"写成配置，而不是靠调用方 catch。
5. **复用同一套核心算法。** 索引器重建存储后跑同一个构建器；给 agent 设计双端计算时，让两端共享算法内核，只替换数据入口。

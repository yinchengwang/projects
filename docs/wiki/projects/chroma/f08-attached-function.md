---
project: chroma
feature: attached-function
title: AttachedFunction 附加函数挂载：从 AttachFunctionRequest 到日志位点续跑
page_type: feature
schema_version: 2
refs:
  - path: rust/types/src/api_types.rs
    symbols: [AttachFunctionRequest, AttachedFunctionInfo, AttachFunctionResponse, AttachedFunctionApiResponse, from_attached_function]
  - path: rust/frontend/src/server.rs
    symbols: [attach_function, get_attached_function, add_attached_function_input, AttachFunctionRequest]
  - path: rust/frontend/src/impls/service_based_frontend.rs
    symbols: [attach_function, create_attached_function_with_backfill, ensure_function_attachment_allowed, min_records_for_invocation]
  - path: rust/frontend-core/src/attached_function_ops.rs
    symbols: [create_attached_function_with_backfill, create_attached_function, add_attached_function_input, BackfillFn]
  - path: rust/types/src/task.rs
    symbols: [AttachedFunction, completion_offset, input_collection_id, output_collection_id, is_async]
  - path: rust/worker/src/execution/orchestration/attached_function_orchestrator.rs
    symbols: [AttachedFunctionOrchestrator, AttachedFunctionOrchestratorResponse, queued_compaction_offset, resolve_pulled_log_offset, FunctionContext]
  - path: rust/worker/src/execution/orchestration/function_execution.rs
    symbols: [FunctionContext, FunctionExecutionProgress, FunctionInputCollectionData, has_reached_queue_frontier]
---

# AttachedFunction 附加函数挂载：从 AttachFunctionRequest 到日志位点续跑

## 先讲个场景

开发者有一个不断写入的记录集合，希望每次写入后自动把新记录统计到另一个输出集合里。他不会自己写一个后台轮询任务反复扫描「哪些记录还没处理」，而是调 `attach_function` 把一个函数挂到输入集合上：给出函数标识 `function_id`、输出集合名 `output_collection`、挂载名 `name` 与任意参数 `params`。从此以后，输入集合每产生一段日志，系统就自动跑一次函数，把结果写进输出集合。

关键问题不是「怎么跑一次函数」，而是「跑到哪儿了」。函数执行与客户端写入解耦：写入先落到日志，函数由另一条执行链消费日志；如果执行节点重启、队列里堆着过期工作项、或者日志片段已被压缩回收，函数不能从头重跑，也不能跳过没处理过的记录。Chroma 的答案是一个持久化的 `completion_offset`：它记录在 `AttachedFunction` 上，随每次成功执行推进，下一次执行从这里接着读。这一页就沿 `AttachFunctionRequest` → 门面 → 共享创建逻辑 → worker 编排器这条线，讲清楚挂载配置怎么建立、函数任务怎么被创建、以及位点怎么成为续跑锚点。

需要提醒的是，选题清单里把四张图的「为什么」都写成同一句「从而理解为什么附加函数能跟随日志位置断点续跑」，这不足以指导画分镜。真正该回答的是三个不同问题：挂载动作位于系统哪一层、一次调用实际越过哪些组件、位点字段在每步被改成什么。本文三张图分别回答这三个问题。

## 一句话职责

`AttachFunctionRequest` 把「挂哪个函数、写到哪个输出集合、带什么参数」送进前端，前端用共享创建逻辑做幂等建挂载并塞入回填日志，`AttachedFunctionOrchestrator` 再按 `completion_offset` 从输入集合日志取未处理记录、执行函数并把完成位点推进。

## 机制是什么

### 挂载请求是一个瘦 DTO

`AttachFunctionRequest` 定义在 `rust/types/src/api_types.rs`，只有四个字段：`name`、`function_id`、`output_collection` 与 `params`。`name` 上有 `#[validate(length(min = 1))]`，`params` 缺省是一个空 JSON 对象。`try_new` 只是构造后跑 `validate`，不做任何业务判断。它刻意不携带位点信息——位点是系统内部状态，不是客户端可指定的参数。若客户端能指定 `completion_offset`，就可以让函数跳过数据或重复处理历史记录。

### 挂载被建模为一条持久记录

`AttachedFunction`（`rust/types/src/task.rs`）才是真正的领域对象。它有 `id`、`name`、`function_id`、`input_collection_id`、`output_collection_name`、延迟填充的 `output_collection_id`、`params`、租户与库名，以及决定续跑语义的 `completion_offset` 与 `min_records_for_invocation`。还有几个 `#[serde(skip, default)]` 的运行期字段：`last_run`、`is_deleted`、`is_async`、`failure_count`。也就是说「这个挂载是不是异步」「它是不是已软删」并不写进持久化 JSON，而是由 sysdb/工作队列在运行期重建。

### 创建是幂等的两到三步流程

`frontend-core/src/attached_function_ops.rs` 把「建挂载 + 可选回填 + 标记完成」收敛成共享流程。`create_attached_function` 先调 sysdb 的 `create_attached_function`，注释明确这个 RPC 是幂等的——已存在时返回 `created = false`；随后无论新建还是复用，都调 `finish_attached_function_creation` 把输出 schema 交给 `finish_create_attached_function`，让一个未完成的挂载转为 ready。`retry_transient` 包裹的是幂等单元，因此重试安全。

### 回填用假记录触发一次压缩周期

`create_attached_function_with_backfill` 是为「挂到已有数据的集合」准备的。它在 `created = true` 时按输入集合维度生成 `num_backfill_records` 条 `Operation::BackfillFn` 记录推入日志，强迫系统走一轮压缩，让函数有机会处理挂载前就已存在的记录。若挂载已存在，回填与 finish 都被跳过——这正是幂等的另一半含义：重试不会产生成倍的假记录。

### 执行侧是一条组件编排链

worker 侧没有「函数服务」这样的单体，而是 `AttachedFunctionOrchestrator` 用 `GetAttachedFunctionOperator`、`GetCollectionAndSegmentsOperator`、`MaterializeLogOperator`、`QueueFunctionOperator`、`ExecuteAttachedFunctionOperator` 串成任务图。`FunctionContext` 保存这次执行的挂载身份、输入进度与同步/异步标志；`AttachedFunctionOrchestratorResponse` 的 `Success` 变体把 `materialized_output`、`output_collection_info` 与 `function_context` 一起交回，后续提交逻辑再据此推进位点。

<figure class="wiki-viz" data-viz="chroma-af-arch-layers" data-kind="arch-layers" data-title="附加函数挂载的分层位置：HTTP DTO、前端门面、共享创建逻辑、worker 编排器与持久化 sysdb"></figure>

## 数据结构长什么样

### AttachFunctionRequest 的字段契约

```rust
pub struct AttachFunctionRequest {
    pub name: String,
    pub function_id: String,
    pub output_collection: String,
    #[serde(default = "default_empty_json_object")]
    pub params: serde_json::Value,
}
```

### 请求字段的序列化细节

`params` 上的 `#[serde(default = "default_empty_json_object")]` 值得单独说：客户端可以不带这个字段，反序列化时得到一个空 JSON 对象而不是 `null`。这让所有函数实现都能无条件读 `params` 里的键，不必先判空——代价是「没有参数」与「显式空对象」在请求层不可区分。对挂载接口来说这个区分没有意义，所以是合理的简化。

`function_id` 用字符串而非 UUID 类型，是因为它先要过 `ensure_function_attachment_allowed` 的白名单门控——白名单按字符串名字匹配，`Uuid` 类型反而要在门控前先解析一次，把「格式错误」与「不在白名单」两种失败混在一起。保持字符串让门控先跑，解析留到共享创建逻辑里，错误信息更精确。

`function_id` 是字符串而不是 UUID 类型，因为前端要先把它交给 `ensure_function_attachment_allowed` 做白名单式门控，再交给共享创建逻辑。返回体 `AttachFunctionResponse` 只含 `AttachedFunctionInfo { id, name, function_name }` 与 `created` 布尔；它不暴露 `completion_offset`。查询路径的 `AttachedFunctionApiResponse` 才通过 `from_attached_function` 把内部 `AttachedFunction` 映射出来，并把 `function_id` UUID 翻译成 `function_name`（如 `FUNCTION_RECORD_COUNTER_NAME`、`FUNCTION_HTTP_GENERATE_NAME`），同时带上 `completion_offset` 与 `min_records_for_invocation`。

### AttachedFunction 的持久字段与运行期字段

`AttachedFunction` 的两类字段要分开看。`completion_offset` 是持久的，决定下次从哪里续读；`min_records_for_invocation` 也是持久的，表示「攒够多少条新记录才值得再跑一次」。相反，`is_async`、`failure_count`、`last_run`、`is_deleted` 都带 `#[serde(skip, default)]`，反序列化后由 sysdb 与客户状态补齐。把运行期标志排除在序列化之外，避免客户端伪造「异步」「已删除」这些只应由服务端判定的状态。

### FunctionContext 与进度条目

```rust
pub struct FunctionContext {
    pub attached_function_id: AttachedFunctionUuid,
    pub function_id: Uuid,
    pub input_progress: Vec<FunctionExecutionProgress>,
    pub is_async: bool,
    pub attached_function: AttachedFunction,
}
pub struct FunctionExecutionProgress {
    pub input_collection_id: CollectionUuid,
    pub updated_completion_offset: u64,
}
```

`input_progress` 是向量而不是单个数字，因为异步函数允许挂多个输入集合：每次执行会为每个输入集合产生一条进度，最后按每条的 `updated_completion_offset` 提交。`FunctionInputCollectionData` 则把某个输入集合的 `collection_info`、物化后的 `materialized_log_data` 与该集合上解析出的挂载列表绑在一起，是编排器处理多输入时的最小单元。

### 两个位点辅助量

`attached_function_orchestrator.rs` 里的 `resolve_pulled_log_offset(is_for_backfill, pulled_log_offset, collection_log_position)` 是理解续跑的关键：回填场景返回集合当前的 `collection_log_position`，常规场景返回拉日志得到的 `pulled_log_offset`。`queued_compaction_offset` 直接返回输入集合的 `pulled_log_offset`。前者决定「这次从哪开始处理」，后者决定「入队的工作项声称处理到哪」——两者同名不同义，混淆会导致队列位点与日志位点错位。

### 错误变体表达的能力边界

`AttachedFunctionOrchestratorError` 里几个变体很说明问题：`NoAttachedFunction` 映射成 `NotFound`；`OutputCollectionIdNotSet` 与 `FunctionContextNotSet` 是内部不变量破坏；`WorkQueueUnavailable` 明确写成「这是节点属性，不是集合属性」并映射为 `Unavailable`——同一个挂载在当前 compactor 上没有 WorkQueue 客户端，换个节点或重启后就能做。这条注释纠正了「挂载失败即集合配置错误」的直觉。

## 怎么实现的

### 第一步：HTTP 层接收并计数

`frontend/src/server.rs` 的 `attach_function` handler 是 axum 路由 `POST /api/v2/tenants/{tenant}/databases/{database}/collections/{collection_id}/functions/attach`。它先给 `server.metrics.attach_function` 计数器加一，随后把 `AttachFunctionRequest` 与路径里的租户、库、集合一起向下传。这里不做函数白名单判断，也不构造输出 schema——handler 的职责只有鉴权、计量与参数转发。同文件还有 `get_attached_function` 与 `add_attached_function_input` 两条读/改路径，分别对应查询挂载状态与给既有异步挂载添加新输入集合。

### 第二步：鉴权与集合范围校验

handler 调 `authenticate_and_authorize`，传入 `AuthzAction` 对应的函数操作与 `AuthzResource { tenant, database, collection }`。随后门面用 `get_cached_collection_for_tenant` 取输入集合，这一步内部会跑 `validate_collection_scope`：如果集合不属于请求租户，返回错误，挂载根本不会被创建。清单里提到的跨租户测试 `attached_function_paths_reject_collection_from_other_tenant` 正是覆盖这条路径——它证明附加函数的三条入口（attach、get、add_input）都没有绕过集合归属校验。

### 第三步：函数标识的门控

门面调 `ensure_function_attachment_allowed(&function_id, self.allow_reset)`。它的实现很短：当 `function_name == FUNCTION_COUNT_TO_FILE_ASYNC_NAME` 且 `allow_reset` 为 false 时返回 `AttachFunctionError::NotAllowed`，其它函数一律放行。这不是权限系统，而是「带副作用的内部函数只在测试/重置模式开放」的开关。把它放在门面而不是 handler，是为了让 `foundation-api` 的 `/init` 路径也复用同一份判断，避免两个入口出现策略漂移。

### 第四步：输出集合 schema 被现场构造

门面没有让客户端传输出 schema，而是直接 `Schema::new_default(KnnIndex::Hnsw)`。源码注释给出原因：Go coordinator 的 `FinishCreateAttachedFunction` 硬编码了 hnsw-distributed 向量段，所以输出集合必须使用 HNSW。这是典型的「上游约束反向决定入口参数」——请求体里没有这个字段，因为它根本不可选。若未来 coordinator 支持其它索引，这里会成为第一个要改的点。

### 第五步：幂等建挂载

门面把名字、函数标识、输入集合 UUID、输出集合名、参数、租户、库名、`self.min_records_for_invocation`、刚构造的 schema、输入集合对象与固定的回填条数 `250` 交给 `create_attached_function_with_backfill`。共享逻辑先调 sysdb 的 `create_attached_function`；注释写明该 RPC 幂等，已存在返回 `created = false`。看到 `created == false` 时函数立刻返回 `(id, false)`，既不回填也不 finish——这保证重复挂载请求不会堆积假记录。

### 第六步：回填记录如何触发第一轮执行

新建成功后，共享逻辑从输入集合的 `dimension` 取维度（缺省 1），生成一条全零embedding，按 `num_backfill_records` 复制成 `OperationRecord`，`operation` 字段设为 `Operation::BackfillFn`，再经 `log.push_logs` 推入输入集合日志。这一步的语义是「用日志里的假记录制造一次压缩边界」：worker 看到这批日志就会启动一次附加函数编排，从而让挂载前的历史数据被函数看到。回填条数是门面写死传入的 250，源码里留有 TODO 表示将来应可配置或改成独立 RPC。

### 第七步：finish 把挂载标记为可用

回填之后，`create_attached_function_with_backfill` 序列化输出 schema，调 `finish_create_attached_function(id, schema_str)`。非回填版本 `create_attached_function` 也走同一个 `finish_attached_function_creation`，只是没有假记录。注释说得很清楚：已存在的未完成挂载会在这里「resume its finish operation」。因此重启或重试不会留下一个永远处于 building 状态的挂载；幂等单元是「create + finish」，回填只在新建分支插入。

### 第八步：worker 侧解析挂载列表

执行链从 `GetAttachedFunctionOperator` 开始：它拿到输入集合上解析出的挂载列表。编排器的 `GetAttachedFunctionOutput` handler 若发现列表为空就走 `finish_no_attached_function`；否则按 `is_async` 分成同步与异步两组。这里有两道不变量：fn-consumer 模式要求恰好一个挂载；普通模式最多一个同步加一个异步。违反时不是降级执行，而是 `InvariantViolation` 终止——「多于一个」意味着无法确定该把输出写到哪里。

### 第九步：同步与异步的分叉

同步挂载直接 `set_function_context` 后走 `dispatch_function_execution`。异步挂载若当前节点不是 fn-consumer，则检查 `output_context.work_queue_client`：存在时用 `QueueFunctionOperator` 把 `QueueFunctionInput` 投递出去，入参里的位点来自 `queued_compaction_offset`（即 `pulled_log_offset`）与挂载当前的 `completion_offset`；不存在时返回 `WorkQueueUnavailable`，并明确这是节点能力而非集合错误。这个分叉解释了为什么同一份挂载配置在不同节点上的行为不同。

### 第十步：物化日志再执行函数

`materialize_log` 把 `Chunk<LogRecord>` 交给 `MaterializeLogOperator`，得到 `MaterializeLogOutput` 列表。编排器随后用 `ExecuteAttachedFunctionOperator` 执行函数，输出仍是日志记录，再由 `finish_success` 把输出物化到输出集合。注意写入目标不是输入集合：`output_context` 是从挂载的 `output_collection_id` 取集合与段信息构造的，因此函数结果天然隔离在另一个集合里，不会污染触发它的记录流。

### 第十一步：位点推进与队列完成确认

函数成功后，`FunctionExecutionProgress` 携带 `updated_completion_offset`；`FunctionExecutionContext` 用 `has_reached_queue_frontier(completion_offset, queue_compaction_offset)` 判断「当前完成位点是否已追上入队时的前沿」，避免过期队列项让系统加载一次昂贵回填后又丢弃。fn-consumer 通过 `FinishAsyncWorkOperator` 提交 `FinishAsyncWorkItem`，把新位点写回工作队列；同步路径则由 `AdvanceAttachedFunctionError` 对应的提交步骤更新 sysdb 上的挂载位点。位点因此是一条单调向前的游标，而不是每次重新计算的结果。

### 第十二步：压缩回收受挂载位点约束

`garbage_collector` 目录里的 `fetch_min_attached_function_completion_offset` 会取集合上所有挂载的最小 `completion_offset`，`compute_versions_to_delete_from_graph` 用它作为版本删除地板。含义是：即使某段日志已被压缩成索引，只要还有挂载没处理到那个位点，对应的版本就不能删。这把「附加函数跟随日志位置断点续跑」从执行细节上升成了 GC 约束——函数没跑完，日志就不能消失。

<figure class="wiki-viz" data-viz="chroma-af-trace-path" data-kind="trace-path" data-title="一次 attach_function 调用的真实轨迹：越过门面、共享创建逻辑与回填日志，跳过函数执行编排"></figure>

## 一次操作里数据怎么变

以「第一次给已有 1000 条记录的集合挂载 record_counter」为例，只看六个量：`created`、`completion_offset`、输入集合日志尾部、回填条数、函数执行起点、GC 地板。

| 步 | 动作 | 关键字段变化 | 结果 |
|---|---|---|---|
| 1 | `attach_function` 收到请求 | `params = {}`，四字段 DTO | 计数加一，进入鉴权 |
| 2 | 门面取输入集合并门控 | `output_collection_id` 尚未就绪 | 门控通过，构造 HNSW schema |
| 3 | sysdb 建挂载 | `created = true`，`completion_offset = 0` | 挂载记录落库，状态未完成 |
| 4 | 推入 250 条 `Operation::BackfillFn` | 输入集合日志尾部前进 | 制造一次压缩边界 |
| 5 | `finish_create_attached_function` | 输出 schema 写入挂载 | 挂载 ready，可被 worker 解析 |
| 6 | 编排器执行函数 | `completion_offset` 推进到已处理位点 | GC 地板随之上移 |

第 4 步常被误读成「回填把历史数据复制进输出集合」。实际不是：它只是往输入日志追加假记录，触发压缩周期；真正处理历史数据的是随后的函数执行。若挂载已存在（`created = false`），第 4、5 步都被跳过，位点和既有进度保持不变。

### 位点为什么会「跟随日志位置」而不是跟随记录 ID

日志位点是一条连续游标，记录 ID 可能重复、被删除或无序。`resolve_pulled_log_offset` 在回填时选 `collection_log_position`，常规时选 `pulled_log_offset`，本质都是「一个可以比较大小的单调数」。因此判断「是否处理完」只需比较 `completion_offset >= queue_compaction_offset`，不需要对记录集合求差集。这也是为什么挂在日志上的函数能做断点续跑：断点是一个整数，而不是一份已处理 ID 集合。

### 多输入集合时位点如何汇总

异步挂载可以添加多个输入集合。`add_attached_function_input` 先取回既有挂载，若 `is_async` 为 false 就直接拒绝「多个输入集合只支持异步挂载」；随后把新集合 ID 交给 sysdb 的 `add_attached_function_input`。执行时每个输入集合各自产生一条 `FunctionExecutionProgress`，`input_progress` 向量汇总后统一提交。这里没有「所有输入共用一个位点」的简化——那会让某个慢输入拖住其他输入的进度记账。

### 重启后的行为

挂载状态在 sysdb，位点在 `AttachedFunction.completion_offset`，运行期标志在 work queue 侧重建。因此 compactor 重启后，新实例只要重新拉到挂载与位点，就能从原处继续；若当前节点没有 WorkQueue 客户端，异步函数只会返回 `WorkQueueUnavailable`，不会把挂载标记为失败或删除。这是「节点能力失败」与「集合状态失败」的明确分离。

<figure class="wiki-viz" data-viz="chroma-af-step-machine" data-kind="step-machine" data-title="挂载位点的逐步推进：每一步改了哪个字段，以及 GC 地板如何跟着上移" ></figure>

## 关键取舍

### 幂等 create 换来了安全重试

`create_attached_function` 明确依赖 sysdb RPC 的幂等性，`retry_transient` 才能安全包裹整段。代价是调用方必须接受 `created = false` 分支「什么也不做」，不能指望重复请求能刷新参数或重新回填。想改参数需要 detach 后重建，而不是再 attach 一次。

### 回填用假记录而不是直接扫历史

推 `Operation::BackfillFn` 假记录复用既有日志—压缩—执行链，避免为挂载单独写一套历史扫描器。代价是日志里会出现语义上为空的记录，且回填条数目前写死 250；GC 与位点推进必须能正确处理这类记录，不能把它们当普通写入计数。

### 同步直跑、异步入队

同步函数在 compactor 内直接执行，链路短、结果可见；异步函数依赖 WorkQueue 客户端，换来跨节点调度与失败重试，但引入「节点没有队列客户端」这一新的失败态。`WorkQueueUnavailable` 用 `Unavailable` 而不是 `Internal`，让调用方知道换个节点可能就成功。

### 位点持久化在挂载而非执行器

位点是 `AttachedFunction` 的字段，执行器本身无状态。这让重启、换节点、多副本都安全，代价是每次执行都要与 sysdb/work queue 交互确认位点，不能只在内存里累加。

## 边界与常见误解

- **`AttachFunctionRequest` 不带 `completion_offset`。** 位点是内部状态，客户端不能指定，否则可以跳过或重复处理历史。
- **`created = false` 不是失败。** 它表示挂载已存在，共享逻辑会跳过回填与 finish，保留原位点。
- **回填不是把历史数据写进输出集合。** `Operation::BackfillFn` 只是触发压缩周期的假记录，真实处理在函数执行阶段。
- **输出 schema 不由客户端决定。** 门面现场用 `Schema::new_default(KnnIndex::Hnsw)`，因为下游 coordinator 硬编码 HNSW。
- **多个输入集合只支持异步挂载。** `add_attached_function_input` 对同步挂载直接返回 `InvalidArgument`。
- **fn-consumer 模式要求恰好一个挂载。** 多于一个会触发 `InvariantViolation`，而不是随机选一个执行。
- **`WorkQueueUnavailable` 是节点问题。** 它的注释明确说这是节点属性，不是集合属性；换 compactor 或重启后可能可用。
- **`is_async` 不写进序列化 JSON。** 它带 `#[serde(skip, default)]`，由运行期上下文重建。
- **`completion_offset` 是单调游标。** 判断完成用 `>=` 比较队列前沿，不靠已处理 ID 集合。
- **`queued_compaction_offset` 与回填起点不同。** 前者取 `pulled_log_offset`，后者由 `resolve_pulled_log_offset` 选 `collection_log_position`。
- **GC 地板受挂载位点约束。** 有挂载没追上的版本不能从图里删掉，否则函数会丢输入。
- ** attach 命令与 detach 是两条不同路径。** detach 走软删除再加宽限期 GC，不是把挂载记录立刻抹掉。
- **`AttachedFunctionApiResponse` 才暴露位点。** `AttachFunctionResponse` 只回 id、name、function_name 与 created。
- **函数标识门控只在两个入口生效。** `ensure_function_attachment_allowed` 只拦 `FUNCTION_COUNT_TO_FILE_ASYNC_NAME` 且仅在 `allow_reset` 为 false 时。
- **执行输出写输出集合。** 物化用的是挂载的 `output_collection_id`，不会回写触发它的输入集合。

## 源码落点

| 文件 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/types/src/api_types.rs` | `AttachFunctionRequest`、`AttachFunctionResponse`、`AttachedFunctionApiResponse` | 请求 DTO、建挂载响应与含位点的查询响应 |
| `rust/frontend/src/server.rs` | `attach_function`、`get_attached_function`、`add_attached_function_input` | 三条 HTTP 入口与计数 |
| `rust/frontend/src/impls/service_based_frontend.rs` | `attach_function`、`ensure_function_attachment_allowed` | 门控、HNSW schema 与回填参数注入 |
| `rust/frontend-core/src/attached_function_ops.rs` | `create_attached_function_with_backfill`、`create_attached_function` | 幂等建挂载、回填假记录与 finish |
| `rust/types/src/task.rs` | `AttachedFunction`、`completion_offset`、`FunctionExecutionProgress` | 挂载领域对象与进度字段 |
| `rust/worker/src/execution/orchestration/attached_function_orchestrator.rs` | `AttachedFunctionOrchestrator`、`resolve_pulled_log_offset` | 任务编排、同步异步分叉与位点解析 |
| `rust/worker/src/execution/orchestration/function_execution.rs` | `FunctionContext`、`has_reached_queue_frontier` | 进度汇总与过期队列项裁剪 |

## 参考

- [Chroma 官方仓库：attached function 前端实现](https://github.com/chroma-core/chroma/tree/main/rust/frontend-core/src)：共享创建逻辑与幂等 finish 流程。
- [Chroma 官方仓库：worker 附加函数编排器](https://github.com/chroma-core/chroma/tree/main/rust/worker/src/execution/orchestration)：任务图、位点推进与 WorkQueue 分叉。
- [Chroma 官方文档：集合与函数挂载](https://docs.trychroma.com/)：面向用户的 attach_function 使用说明。
- [Apache Arrow：列式内存布局](https://arrow.apache.org/docs/python/memory.html)：理解日志片段物化时的批量记录布局。

## 与主核 / AI 的关系

**其一，把副作用建模成日志消费者而不是触发器。** 主核的触发器在事务内同步执行，Chroma 的附加函数则由独立编排器消费日志位点。对 agent 系统而言，长耗时副作用更适合后者：可重试、可暂停、可按位点续跑。

**其二，进度要是可比较的整数。** `completion_offset` 让「跑到哪了」变成一个可比较、可持久化的数。agent 工作流应同样避免用「已处理任务 ID 集合」表达进度，否则断点恢复要付集合差集的代价。

**其三，节点能力失败与资源状态失败要分开。** `WorkQueueUnavailable` 映射 `Unavailable` 而不是 `Internal`，让调用方知道可以换节点重试。agent 工具编排也应区分「这个任务本身错了」与「当前 worker 不具备执行能力」。

**其四，幂等是重试的前提。** create RPC 幂等才让 `retry_transient` 安全；回填只在 `created = true` 分支插入，避免重试放大副作用。给 agent 设计的工具接口默认应可重入。

**其五，后台维护要尊重未完成消费者的水位。** GC 用最小 `completion_offset` 作为地板，等价于主核的复制槽或消费组水位。agent 系统的日志清理同样要问「还有谁没读完」，而不是只问「磁盘满没满」。

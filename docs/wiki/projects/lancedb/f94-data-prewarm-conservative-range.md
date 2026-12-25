---
project: lancedb
feature: data-prewarm-conservative-range
title: "数据预热：输入快照的预览、另一个提交快照与可单独追踪的作业终态"
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/prewarm.rs
    symbols: [PrewarmDataOptions, PrewarmDataPlan, PrewarmPruningSummary, PrewarmDataResult, parameters, concurrency, result_preserves_zero_partial_and_unknown_measurements, local_table_rejects_durable_data_prewarm]
  - path: rust/lancedb/src/remote/table/prewarm.rs
    symbols: [statement, plan, map_error, map_explain_error, bound_values_are_never_rendered_into_sql, quotes_paths_branch_and_filter_without_changing_options, rejects_invalid_inputs_before_submission, preview_requires_one_versioned_typed_payload, preview_maps_old_explain_format_errors_without_masking_auth_or_filters, compatibility_errors_preserve_permission_and_predicate_diagnostics]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [prewarm_data_async, prewarm_data, explain_prewarm_data, prewarm_index, test_prewarm_data_requires_sql_without_rest_fallback]
  - path: rust/lancedb/src/remote/table/receipt.rs
    symbols: [JobReceipt, accept, invalid]
  - path: rust/lancedb/src/remote/sql/receipt.rs
    symbols: [ReceiptRow, read, job_id, column]
  - path: rust/lancedb/src/remote/sql.rs
    symbols: [execute_prewarm, execute, PREWARM_AZURE_HINT_CAPABILITY]
  - path: rust/lancedb/src/remote/job.rs
    symbols: [JobState, INITIAL_POLL_INTERVAL, MAX_POLL_INTERVAL, ReportedFailure]
  - path: rust/lancedb/src/job.rs
    symbols: [Job, JobInner, JobCache, wait, refresh, wait_with_options]
  - path: python/python/lancedb/prewarm.py
    symbols: [PrewarmDataResult, PrewarmPruningSummary, PrewarmDataPlan, from_json]
  - path: python/python/lancedb/remote/table.py
    symbols: [prewarm_data, explain_prewarm_data, prewarm_data_async]
---

# 数据预热：输入快照的预览、另一个提交快照与可单独追踪的作业终态

## 先讲个场景

新开放一项检索服务时，常见故障不是第一轮最近邻算法算错，而是第一次读冷列很慢。若读的是少量重复出现的向量、正文或元数据，可以让服务先按其物理布局预热这些数据。调用者希望指定列，也希望在真正发起读取前做一次计划：哪些片段能被证明不需要，哪些区间还要读。另一方面，耗时的大表预热不应阻塞发起者，调用后应保存一个可追踪的作业身份，稍后取报告。

本页把这条路径拆成三个对象：解释查询所得的结构化范围、真正预热提交的过程与回执，以及作业终态的报告。它们不能用一句话“发一个带过滤的 SQL 就得到结果”概括。SQL 里的条件在纯预热任务中是保守剪枝依据，不是普通行读取的结果集；报告统计的是部分执行器读取的覆盖，也不是每个客户端此刻都能命中的保证。

<figure class="wiki-viz" data-viz="lancedb-g72-prewarm-history" data-kind="step-machine" data-title="预览所用版本与提交、终态的来源逻辑相区分"></figure>

## 一句话职责

`PrewarmDataOptions` 收集列、谓词、参数与并发度，提交端把它们整理成 SQL `PREWARM`；`explain_prewarm_data` 则只取版本化预览。服务接收请求后执行预热，并交回 `job_id` 与 `table_version`；客户端专门检查这两个回执字段，包装成 `Job<PrewarmDataResult>`。作业状态由通用接口查询，结果中缺报的指标一直保留为空，不能从片段数或文件大小补齐。

## 机制是什么

### 一次解释，不是一次预约

预览只要求服务规划当前选择范围，返回计划编号、表源版本、显示文本与剪枝摘要。计划的片段计数和行区间数描述服务故意放宽或选中的候选物理范围。若数据已经改变、元数据支持过的剪枝消失，或索引与覆盖信息产生另一个计划，后续正式预热没有必要重现预览。调用者可以对比预览与终态的版本，跟踪实际所处快照，但不能把对预览的任何调用当作已经占据那些数据。

这种保守方法的意义是减少无用读取。例如知道某片的数据元都满足已被谓词排除的条件，服务可以跳过。如果一个分区只有少数行的值与谓词相容、但该区间跨过阈值，按照当前元数据可能只留区间或保留整片，这不改变具体查询对谓词的解释。预热不负责精化哪些业务行应返回，也没有在提交后向调用者返还一个普通行扫描结果。

### 热身结果如何跨越作业生命周期

发起调用立即将网络请求交给兼容的 SQL 执行端。服务受理后要回传工作身份；即使请求应答中途丢失，服务端的作业仍可能已经开始。源码因此先检查返回的流是否真的有一个有效身份再构造句柄；看到唯一数据行就不继续拿，同样会漏掉流后面多余行。回执最后仍要以完整读取确认。对真正的预热回执，还要检查同一行里存在非空 `UInt64` 表版本，不是把 SQL 文本、显示计划或空的作业字段误当完成。

拿回 `Job<PrewarmDataResult>` 只代表客户端取得追踪对象；`wait` 才等待到终态并解码预期结果。服务方可能还有返回失败、取消等；调用端的等待超时或句柄被丢弃也不成为取消动作。保存的作业身份不是客户端内存中的状态；临时显示进度不是持久保证。若发起时网络响应丢失，源码提醒须先查已有作业再决定是否重试，不应凭看不到 job id 就无条件重发预热。

## 数据结构长什么样

### 选项、参数行与请求的边界

| 字段或对象 | 类型和关键形状 | 具体约束与读取方式 |
|---|---|---|
| `PrewarmDataOptions.columns` | `Vec<String>` | 默认空，表示全列；可包含经 Lance 字段路径解析的嵌套列。文本投影以合法引用表达路径分量，不直接当作不受控 SQL 片段 |
| `filter` | `Option<String>` | SQL 谓词单表达式，空白和带额外尾随词会被拒；用于保守剪枝，不是交付查询过滤结果 |
| `parameters` | `Option<RecordBatch>` | 可选但要求同时提供 filter；恰好一行，列 i 可绑定 `$<i+1>`，也可按范围名绑定。请求随 SQL 发送，不回渲染值进入语句 |
| `concurrency` | `Option<u32>` | 省略沿用服务器默认；`Some(0)` 被本地检查拒绝，正值表示给每个执行器的预热并发上限，而非客户端本轮 goroutine 个数 |
| `PrewarmDataPlan` | `table_version: u64`、`plan: String`、`pruning: PrewarmPruningSummary` | 只读预览的类型化对象；整段计划字符串用于显示，不要解析它来替代强类型摘要 |
| `PrewarmPruningSummary` | `mode`、`input_fragments`、`selected_fragments`、`pruned_fragments`、`selected_row_ranges`、`fallback_reason` | 前三项由服务细分；行区间与回退原因可缺失，模式是字符串，测试故意保留未来模式名 |
| `PrewarmDataResult` | `table_version`、目标/完成/部分执行器数和所选分片数、完成区间数与读字节 | 成功终态回传报告，多个值可缺失；要记录已知的零、有效部分和未知三类，不能统一成零 |

预览计划、提交回执和终态结果是三个协议，不能拿同一个版本字段互相替代。`format_version` 是结果编码版本，当前为一，不是表编号。如果给预览版本 2 或缺少计划段，当前客户端可以拒绝读取，而“未来可能增加字段”不等于可以任意替换现有格式。未知的 `pruning.mode` 是字符串中可容纳的新的模式值，并不取消其他必需数据和编号的检查。

#### 审计一条进度与结果时先检查数据单位

仿真只用于解释字段，输入可设为六个候选物理分片，每组由执行器读取。假设报告的目标执行器数是三，已完成数是二，其中一个是局部成功，另一个是达到该执行器完整终态。应用写三个计数时，区分“没有轮到”“已经完成但只读一部分”和“完成且没有标记部分”的语义，不可直接乘除得出总读取进度。报告所选的片段数描述作业覆盖过的选片，完成区间数是另一项工作量；只看到分片增删并不等于读出多少字节。

同时给结果一个可缺失的 `bytes_read`。旧执行器没有送回这一项时，结果保留未知，而不是在可见目标、部分和读取计数都正常时把缺失字节填零。若该值最后被送回，它仍只表示被接受的服务统计，不是持久存储占用、对象去重后的缓存总量或下一次查询的成本。结果对应的 `table_version` 还须与跟踪的作业规范核对，从预览计划拿到的表版本只能追溯那次预览，不能拿它与后来别的作业的读取字节直接相乘下结论。字段所描述的观测关系，比给这些数字画一条虚构时间轴更接近代码实际报出的证据。

## 怎么实现的

### 1. 客户端先拒绝歧义选项，再生成 SQL

`remote::table::prewarm::statement` 先拒绝零并发；随后检查绑定值是否伴随谓词及是否恰为一行。给两行数据并不存在“按每行分别去重”的语义。没有填写过滤条件时，参数没有消费的位置，因此在提交前报错。非空过滤交给 SQL 解析器：先解析一个表达式，再要求读到结束令牌。测试还拒绝只有残缺谓词或带分号后的额外指令。解析后没有剩余令牌才说明整段是包含一条表达式的输入，并非发送后由客户端自行执行它。

共用转义将表名、路径分量和分支作为 SQL 标识符或字符串常量。`attrs.score` 通过路径解析器分成两层；用反引号包起的带点的单段名作为一个属性名保留，不误拆为嵌套。规范后重复字段会去重，空集产生 `*`。设置仅在给出有值的选项时加进 `WITH`；没有分支或并发时不伪造覆盖值。参数绑定值不进 SQL，它们继续作为带类型的 `RecordBatch` 随执行请求发送；请求语句中的调试输出不会把绑定值的正文渲染出来。

### 2. 类型化解析预览：同一批、同一行和编号

`prewarm::plan` 先遍历所有批累计行数，只有总数为一时从那一行读 `plan_type` 与 `plan` 字符串。预检要求类型标记 `logical_plan` 且载荷不是空值，JSON 再解到类型化结构。结构里的版本单独核对，表版本是整数，三个片段计数也必须读到，行区间计数或回退原因可以不存在。负值、编码错误、未知版本或整体多于一行都会让格式解析失败；名称 `pruning.mode` 却允许未来字符串。测试显式放入未来字段和未来模式，也构造空响应与两个单行批来验证。

上游解释兼容错误与解码错误分开处理。`map_explain_error` 根据 gRPC 状态及诊断组合识别服务尚不理解 JSON 解释格式的情形；它把消息压为不支持并保留原请求标识，同时建议支持该格式的新服务。权限拒绝或确实是过滤表达式语法有错，也可能具有相同状态码，代码要求更具体的文字条件。不能说这项解析意味着整个服务器已通过查询执行兼容检查，也不能把一个有效计划当作作业已成功。解析器只认本客户端能读取的结构。

### 3. 提交入口、回执与远端兼容边界

远端 `prewarm_data_async` 先检查表句柄的 `version` 锁。已经签出到某个历史版本的句柄受拒绝，要求先 `checkout_latest` 选择当前分支；分支本身存在不是错误，它仍把分支写进请求设置。本地表也会回不支持；测试确认没有 SQL 客户端时，预热直接失败且没有回退 REST。入主路径通过 `sql_client.execute_prewarm`，而不是随手用通用执行来承接没有能力判断的工作。

`execute_prewarm` 在总体超时预算内准备请求，并要求命名空间路径合法或添加请求头。若请求头带 Azure 存储账户提示，它会在真正发送执行请求前，以 FlightInfo 探测服务是否回宣告 `PREWARM_AZURE_HINT_CAPABILITY` 为真。不可请求时返回不支持，明确不发出执行请求。没有这个提示时不为此多查能力。这解释为什么同一预热可用性也依通路和所带选项相关，不能用“数据库会自己处理”略过。

服务受理和把业务结果交回客户端不是同一处。`JobReceipt::Prewarm.accept` 将查询结果交给 `ReceiptRow::read`，后者扫描到流末累计行数，只有在唯一一行且在第一次遇到该单行时保存那张记录，最后仍旧检查总数为一。接着 `job_id` 必须为非空非纯空白字符串，表版本列必须被解成可空的 `UInt64Array`，首项还要非空；读到版本值并不需要两次网络往返。检查通过后才构造 `RemoteJob` 与泛型句柄；不足时明示工作可能已提交、重发前应查作业。没有对该句柄强行立即补发一遍。这些是请求/回执边界，不能由故事推成一条串行 SQL 连接包办所有等待。

### 4. 取消或等待不会把预热变成一次普通行读取

文档说明 `Job::wait` 等待并取得服务报告的预热结果，不把等待超时当作作业失败。`Job` 的 `wait_with_options` 注释也明确被丢弃的等待 future 不会取消后台操作；可在同一句柄重新等待。文档把它与保存 ID 后 `Connection::open_job` 联系起来，便于另一次请求追踪作业。状态或完整记录由独立作业接口取，不应依赖最初 SQL 响应在内存中保留。`JobCache` 和 `JobInner` 是客户端缓存与句柄，它不宣称各主机缓存具有相同驻留快照。

预热结果可以延续同一业务作业身份，但网络响应和客户端缓存并非同一保活机制。提交请求回执正常后仍可能只得到失败的终态；等待端超时不代表服务端把作业标为失败，更不意味着读取取消。一条对重试的要求，是在响应未知时把已提交可能纳入判断；它没有赋予普通 HTTP 请求端保证幂等的能力。

### 5. 读完每个字段的三个值：有数字、明确部分、没报

`PrewarmDataResult` 的目标数是所有应扫的执行器，完成数是终态已服务过的，部分是一个已完成的子集。只看已完成为正并不能推出每块读全；若 `executors_partial` 为 1，读量可以是只读一段后的部分报告，也可因缓存压力而结束。`ranges_completed` 确定为零与 `bytes_read` 未报告不同。`result_preserves_zero_partial_and_unknown_measurements` 构造了部分执行器为 1、完成区间为 0、读字节缺失的混合输出检查，以保留这些区别。

报告统计的是服务返回的读取量。预先选中哪些区间，不能确定最终命中率，更不能确定经过多个执行器排重后的缓存占用。缓存容量与驻留受实际运行环境影响，具体调度过程不在本页的保证范围内。

### 6. 把可能剪枝与可运行、可比较分开

这份可证明的安全剪枝不应从本案推断所有服务模式。作为前提，假设三片的元数据分别给出第一片至少大于门槛、第二片范围跨门槛、第三片证据不足；因此在只允许按证据排除的话，只能确定排除第一片。第二、三片可作为预览候选，不能被当作普通查询的精确命中。讲授片段数只是例子，不声称本仓库实际出现了这三片，也不能仅凭服务自报的 `mode` 就推导其内部读取过程。

与筛选能力和缓存命中是两条不同保证。客户端在确定发起工作前早已完成本地校验，后续服务可用性、环境部署以及是否支持最新的 PREWARM 仍是运行时。源码的 `map_error` 只有等价能确认的语法缺源或未知选项返回兼容性错误；参数拒绝、权限以及传输失败走各自类型。保留原服务诊断能区分本地拼错与服务器版本太旧。解析成功也不是权限或执行故障消失。

### 7. 粒度和时间边界要求以真实版本对比

预览给出的输入片集和最终结果选片可以不同，因为正式任务会独立选择当时快照。执行期间有人追加、压缩或更换索引元数据，快照、证据覆盖和作业最终范围可能进一步变化。作业报告记录的是预热动作的观测；要比较选中范围，先核对各自版本。如果它们来自不同快照，选片计数变化不能直接解释为任务执行好坏；应用要评估预热前后的收益，还须回到业务执行的统计。

## 一次操作里数据怎么变

假设有物理片段甲、乙、丙。预览在当前元数据里只对甲有充分证据排除，则对象表现为 `input_fragments=3`、`selected_fragments=2`、`pruned_fragments=1`，以及一个源表版本和可读计划；这些是带具名标签的候选范围。这里的片是讲解例，不表示本仓库默认输出这一组合。预览不改分片，也不生成服务作业。若某次新快照没有相同证据，不能把旧计划当强制预留，服务可能覆盖更广候选或仍有部分剪枝成立。旧预览证据只能用于追溯；作业是否采用同样范围要以实际快照检查和执行报告为准。

当应用决定开始预热，SQL 请求发送到服务，并保留可选的列甚至谓词参数。服务正常工作后回一行的业务回执，其中有有效的身份和表版本；本地拿到包装后的 Job 句柄，状态/结果缓存的不同部分此时也可能还是空的，即使原提交里已有一个读数。接下来可以通过 HTTP 作业查询取得进度或终态。有限次等待耗时只影响观察者；若等待超时，作业可能还好着。终态返回结果时，执行器读字节可以为未知，明确的部分工作仍是已知事实，但占比难以反推出唯一的缓存驻留量。

<figure class="wiki-viz" data-viz="lancedb-g72-prewarm-result-states" data-kind="array-segments" data-title="作业报告：已知零值、局部完成和未知测量分别记录"></figure>

用户之后重执行相同列的正常检索，新的观测是正常查询往返、是否复用缓存和命中延迟。预热报告不能回写为这些结果；如果查询本身改变了目标列、承担了别的过滤或者更换分支，应重新确认目标。被缓存的是物理数据，不是把被淘汰的数据持久保留的证据。对这样要求的追踪，保留提供作业的源表版本与结果，并将上下文交给后续监控，而不是把成功提交的空声明算作一次可预测的读取收益。


## 关键取舍

- **不送入实际行的过滤换取保守剪枝。** 服务凭元数据可能避免大量物理读取，调用者却必须接受候选可以多过实际匹配的行。若业务真实目标是要取回满足条件的条目，需要普通查询这一层，不要把预热的选片数当精确统计。

- **身份和来源必须回传，查询可以另开作业通道。** 返回句柄需要等回执唯一性与值的检查，这些检查可能比直接接受首个包更繁琐；换来的是不把空数据误认为已提交、丢失等待不误杀后台。失败或未明时重发可能重复工作的风险，因此恢复应可见可查。

- **未知时宁缺勿猜。** 使用 `Option` 的字段是未来或不同 worker 支持范围的接缝；较新的客户端与旧 worker 互操作时不会因更新就得到伪造零读数。它给监控留出未知状态，也需要调用者分别处理，不能无差别求和。

- **不承诺持续的缓存驻留。** 预热只有读取提示和对某些范围的执行报告；对相同的负载可以提供可能收益。若把提高缓存命中写成任务必然结果，就得跨服务缓存策略、驱逐、冷却和节点组成作本仓未证实的承诺；这里选择忠实展示观测值和方法边界。

## 边界与常见误解

**“本地 SQL 生成正确且计划解析成功，所以任意服务上都会执行。”** 本地检查会把明显不合法的并发、参数形态和一条表达式拒掉；实际执行还需 Flight SQL 及兼容服务、正确的权限和可用数据。`map_error` 与 `map_explain_error` 分别处理提交与预览遇到的支持性旧服务，保留其他失败的诊断。不能把一条正常语法错误冒充升级建议；`test_prewarm_data_requires_sql_without_rest_fallback` 则拒绝凭空降级到另一条 REST 通路。

**“`WHERE quality > $minimum` 在 PREWARM 中就是仅算符合条件的行。”** 参数帮助文档明确说这是保守元数据剪枝范围；选定分片或物理区间不是普通扫描的精确结果行。被选中的片内可能存在不匹配值，未选中的业务记录无法凭预热范围用于否定普通查询。如果要用过滤做业务投影评估，应依据那一业务的执行与结果，而不用这一页的候选计数替代。

**“0 个已完成区间就是零读取；缺字节数与未做工作等价。”** 报告中的执行器完成表示存在终态记录，可能只有局部工作。字段把缺失字节数与明确零区间分开，也保留已知零的明确结果。即使字节有数字，它只衡量报告中的读量，不可由部分目标数外推为所有节点已把数据缓存在内存。

**“把预览交出的范围保留为上界，随后由这份计划驱动同一批对象。”** 预览没有预约删除或作业；预热提交自行选择快照，发生变化时范围可能增加或减少。本仓库暴露的接口不把预热定义成对源表的原子事务，也不把预览和后续提交固定到同一个快照。评估服务端的缓存行为，应另外查看实际查询证据。

## 源码落点

- [选项、预览、结果模型及本地表边界](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/prewarm.rs#L1-L194)、[SQL 生成、解释解码和兼容测试](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table/prewarm.rs#L1-L363)。
- [远端预热提交、预览和索引预热](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table.rs#L5100-L5212)、[专用执行和 Azure 存储提示探测](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/sql.rs#L243-L290)。
- [回执通用入口](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table/receipt.rs#L15-L71)、[单行流读取](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/sql/receipt.rs#L10-L59)、[作业句柄的文档与缓存](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/job.rs#L290-L315)、[等待解析与超时边界](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/job.rs#L945-L985)。
- [Python 包装与字段](/D:/opensource-repos/vector/lancedb/python/python/lancedb/prewarm.py#L1-L75)、[Python 表入口](/D:/opensource-repos/vector/lancedb/python/python/lancedb/remote/table.py#L1525-L1607)。

## 参考

- [LanceDB 仓库](https://github.com/lancedb/lancedb)：预热协议、客户端校验与作业句柄的实际本机源码。
- [Lance 仓库](https://github.com/lance-format/lance)：为字段路径等底层格式解读提供依赖边界；本页不复述其离线缓存算法。

## 与主核 / AI 的关系

向量或正文数据首次加载的延迟会影响嵌入检索服务的启动与扩缩容；指定常访问列预热是为这类负载提前安排的提示。它不生成嵌入、不调用重排模型，也不给任何一行标注相关性。模型上线、检索请求和源表维护会改变实际计算覆盖，调用促预热的批次应保留源版本和返回指标以解释环境变化。没有报告字节时不补零，某次局部预热成功也不等于所有查询都会命中；真正给用户的回答仍应以它们所读到的版本和结果为准。

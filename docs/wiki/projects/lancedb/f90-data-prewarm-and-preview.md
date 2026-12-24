---
project: lancedb
feature: data-prewarm-and-preview
title: "数据预热与预览：保守元数据剪枝、SQL PREWARM 作业和报告口径"
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/prewarm.rs
    symbols: [PrewarmDataOptions, PrewarmDataPlan, PrewarmPruningSummary, PrewarmDataResult, result_preserves_zero_partial_and_unknown_measurements, local_table_rejects_durable_data_prewarm]
  - path: rust/lancedb/src/table.rs
    symbols: [PrewarmDataOptions, prewarm_data, prewarm_data_async, explain_prewarm_data, prewarm_index]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [prewarm_data, prewarm_data_async, explain_prewarm_data, test_prewarm_data_requires_sql_without_rest_fallback]
  - path: rust/lancedb/src/remote/table/prewarm.rs
    symbols: [statement, plan, map_error, map_explain_error, preview_maps_old_explain_format_errors_without_masking_auth_or_filters]
---

# 数据预热与预览

## 先讲个场景

一份长期检索的文档表经常只取正文列，偶尔也涉及向量列，而存储中还有很少查询的附件列。服务刚启动时，第一次查需要到远端存储读希望使用的数据，延迟较高。开发者希望根据「哪些列常用」先做一轮读取，让缓存提前装好；如果表很大，他还会问能否先在真正搬运前估计哪些片段会被选中。`prewarm_data_async` 正是此类远端数据预热的入口，`explain_prewarm_data` 是只读预览，两者不是同一轮工作。

这里的预热不是建索引，更不是把命中的业务行复制回客户端。它选择缓存读取目标，按照元数据范围由服务端执行加载。对带过滤条件的查询，预热只对可保守证明不在范围内的片或行做剪枝。若数据改过或当前服务只支持旧协议，预览计划与真正提交可以有不同结果。下文沿 Rust 客户端到 SQL 通道展开，区分选列和谓词语义、实际等待的作业、结果报告中未知的工作量和物理缓存的上限承诺。

## 一句话职责

`PrewarmDataOptions` 描述表列选择、可选保守谓词、绑定参数与每个执行器的并发度；`prewarm_data_async` 通过 Flight SQL 提交预热作业并跟踪它，`explain_prewarm_data` 仅取当前分支快照的结构化计划。`PrewarmDataPlan` 报告候选，`PrewarmDataResult` 报告执行面积与不完整测量，二者都不负责保证后续查询的命中率。

## 机制是什么

### 先选范围，再决定搬多少

<figure class="wiki-viz" data-viz="lancedb-g71-prewarm-columns-flow" data-kind="cache-hierarchy" data-title="对象存储里的列数据经服务范围与执行器读取进入缓存，不是载入成表行"></figure>

`PrewarmDataOptions::new` 提供默认服务设置与全列预热；`columns` 接受 Lance 字段路径，包含嵌套路径如 `attrs.score`，空列表也等价于全选。`filter` 是给保守元数据剪枝使用的单个谓词，`statement` 将其放在 SQL `WHERE` 中。这里的 SELECT projection 是服务帮客户端表达「要预热的列」，不是客户端拉回来显示结果的物化查询；`PREWARM` 是执行语义。声明过滤可以排除一定范围，却不会替调用者执行一次精确普通行匹配。

因此，看到的选中片数、行区间或读取字节数不能解释为业务查询预计会命中的精确条数。`PrewarmPruningSummary` 特意将 `selected_row_ranges` 标为候选物理区间，并对不可证明给出 `fallback_reason`；`mode` 可宽泛为无筛选、常量、范围或全量兜底，但未来服务器可报告额外值，不能把当前若干样例当封闭枚举。可以证明没有候选时跳过对应部分；不能通过精确逐行匹配排除的业务记录可能仍会在候选区间内。它不会为了消除这一部分风险而重新规划成任意精确的业务结果集。

### 结构化预览与持久作业的关系

<figure class="wiki-viz" data-viz="lancedb-g71-prewarm-preview-steps" data-kind="step-machine" data-title="预览只读元数据，独立提交才启动预热作业与收集执行报告"></figure>

`explain_prewarm_data` 在当前远程表句柄上发出 `EXPLAIN (FORMAT JSON) PREWARM ...` 并等待查询视图读完其描述批，再解析为本机 `PrewarmDataPlan`。在这一步没有向服务提交持久预热 Job；`PrewarmDataPlan.table_version` 表示该预览具体采用的源版本，`plan` 字符串供人读，机器核对应以 `pruning` 和版本的强类型字段为准。预览的计划不能被后续调用重用为预留的候选范围；正式提交自己选择快照。源经过 compaction 或索引元数据改变，后续范围可能不同，所以二者应在同一版本假设下比较，遇到变化应重新看预览。

正式 `prewarm_data_async` 返回 `Job<PrewarmDataResult>`。调用只等作业被受理，收到的是跟踪句柄，不是已经完成的数据加载；保存 `Job::id`，之后可通过 `Connection::open_job` 取回，`wait` 或 `refresh` 也只更新该作业观察，不取消实际后端过程。`Job::wait` 结果是服务回传的 `PrewarmDataResult`，不是输入定义或计划字符串。`wait` 被丢弃、超时或用户不再等，不意味着服务已经停机或数据已经全读。

## 数据结构长什么样

### 输入选项与默认值

| 字段 | 形态与含义 | 常见误解 |
|---|---|---|
| `columns` | `Vec<String>`；空表示全列，项目用字段路径可包含嵌套 | 只影响向缓存提出的目标，不改变表 schema，不保证所有底层文件都实际驻留 |
| `filter` | 可选单个 SQL 谓词，用于**保守剪枝元数据** | 没有执行行过滤，不可据此声称没选中的业务行不满足查询结果 |
| `parameters` | 可选带类型的一行 `RecordBatch`；列 i 绑定 `$<i + 1>`，非数字列名也可绑定 `$name` | 不能用两行就当作每行单独数值自动映射，客户端要求恰一行 |
| `concurrency` | 正的全执行器并发请求，不传用服务器默认 | 0 被拒绝，不是设成串行；作业配额和实际调度仍需服务器确认 |

`statement` 要求设置参数时必须同时有 filter，防止发出无消费位置的参数；过滤器不可为纯空白，需能解析成一条表达式的完整输入，不能带尾随分号再夹别的指令。并发值是 `Some(0)` 直接非法，正值的集群调度效果和界限由服务解释。列路径由 Lance 的字段路径解析器解读，分别按 SQL 标识符引用并组合；重复规范化后的路径可在客户端消除，空列集合见用例为 `*`。这些都只是提交文本和校验，不能臆测读取自己写的每个字节的物理缓存布局。

### 只读预览：候选范围与证明

`PrewarmDataPlan` 是数据类，包含 `table_version: u64`、`plan: String` 与 `pruning: PrewarmPruningSummary`。该汇总的 `mode: String` 保存命名证明方式，`input_fragments`、`selected_fragments`、`pruned_fragments` 三个整数描述将片段分为有依据排除的部分；按定义计层次来自元数据证明，不能从数字把未在候选中的实际匹配条目一笔结算。`selected_row_ranges: Option<u64>` 是候选物理区间数量，已知为 None 时不可换成零；`fallback_reason: Option<String>` 是为何无法做更强剪枝的说明。此项对象只说明预览快照，不是后来作业的计数记录。

远端 SQL 需要把预览包在 `format_version` 编号的信封中，当前解析接受编号一。这个编号是客户端解析预览结果的版本，不是表的版本，也不是各个预处理计划的版本。客户端验证批数为一，须有整批相加只一行，找到字符串 `plan` 且值非空；格式错误、结构缺失、版本不认识都失败。不会因为返回的是「一条文本计划」就把它存成无结构说明，更不会绕过有检测的其他错误。

### 实际结果：同一组字段的三个时间面

`PrewarmDataResult` 包含可空 `executors_targeted`、`executors_completed`、`executors_partial`，以及 `fragments_selected`、`ranges_completed`、`bytes_read`；另外始终有 `table_version`。`executors_targeted` 是服务报告的被执行器目标数，`executors_completed` 是达到成功或部分终态的执行器数，`executors_partial` 是其中做过部分预热的子集。空值代表该旧工作进程没测出、未报告或当前结果不知，不是零。数值零则可以是确定没有完成某个量，两者在测试 `result_preserves_zero_partial_and_unknown_measurements` 中被区别保存：预览批里给 `executors_partial=1`、`ranges_completed=0`、缺 `bytes_read`，解析不能把它写成三个零或失败。

报告的字节数是这项作业报告读入的字节，不是最终缓存占用、用户请求成本或数据持久占用。一行区的成功作业结果可能由多个执行器部分完成；完成状态不能自动等同全数据在每台主机、每个时刻都命中。多个执行器共享缓存时，服务如何分片去重是其实现。库与 SQL 的协议保留的是 observed partial 而非每个请求的 SLA。

## 怎么实现的

### 表句柄、历史版本与原生边界

`Table::prewarm_data` 将旧接口的 `Option<Vec<String>>` 包成新的选项，空或 None 均映射为列列表空，调用异步接口后立即返回，不在这里等服务预热完成。本地表的 `prewarm_data`/`prewarm_data_async` 与 `explain_prewarm_data` 都通过底层表收回不支持，`local_table_rejects_durable_data_prewarm` 以内存表实证成功返回的是 `Error::NotSupported`，并没有假装作业已在本地调度器执行。即使连接对象本机能访问对象存储，远端服务协议才是这里的运行通道。

远程表有历史版本时，异步提交和预览均先检查 `self.version`。存在明确 pinned 版本即返回 `NotSupported`，文案说明需要切到当前分支来预热或预览。当前分支本身要保留，提交将 `branch` 嵌进 SQL 的 `WITH` 选项；不是随意拿 branch 名称当文件路径拼到某对象存储。源版本随服务某次提交确定，表句柄当前分支的引用代表选择哪个对象域，不意味着自己会跟踪之后的版本。

### SQL 语句如何生成

`prewarm::statement` 将可选分支或并发度映射成 `PREWARM WITH (...)`；列由 `parse_field_path` 转成路径组件再逐个用 SQL 标识引用，零列投影 `*`，否则逗号分隔；表名作 SQL 标识符引用，过滤谓词嵌入 WHERE。字符串生成不经过客户端本地 SQL 执行；SQL 与 Flight SQL 是服务接受和运行的边界。`parameters` 继续作为 `RecordBatch` 随请求发出，而不是替换 `$name` 或拼接值到字符串里，这能保留类型并避免把用户输入当成 SQL 代码。

例如，客户端表达式示意可为 `PREWARM WITH (concurrency = 4) AS SELECT payload FROM items WHERE quality > $minimum`，同时发送一个含 `minimum` 值的一行列存储。此 SQL 是传出的示例，不是对这页的虚构服务承诺。空 filter 会报错而非能写出无效 WHERE；只有参数、没有 filter 也在提交之前被拦下。远程表的历史版本检查与本地选项错误发生在发请求之前；服务可能另行拒绝语法或权限，两者不归成同一个升级错误。

### 提交通道没有伪造的备用回退

远程 `prewarm_data_async` 先构造语句，取表所持有 SQL 客户端，若没有 Flight SQL endpoint 则报数据预热需该端点及兼容服务。这个客户端存在并不足以保证支持 PREWARM。`execute_prewarm` 收到 Query/提交结果后，通过 `JobReceipt::Prewarm.accept` 作为作业受理凭证交回泛型 Job。真实完成和 `PrewarmDataResult` 解码由后续状态续跑负责，可记录于服务；接口的等待操作不是提交 webhook 成功级别的确认。

`remote::table::prewarm::map_error` 在主 SQL 错误中识别明确表示服务不支持的缺 PREWARM 语法、非法 prewarm 选项或 `Unimplemented`，或其深层失败原因。遇到无法支持的服务器应当告知需要兼容 SQL PREWARM 的服务、升级服务并使用 Flight SQL，并保留原服务错误。它没有删除预算或列选项、拿 REST 调一个含相同名字的方法重演，也不把鉴权、筛选求值等其他拒绝全部变成 NotSupported。`test_prewarm_data_requires_sql_without_rest_fallback` 的注释使用例验证没有 SQL 时不发别路请求。

### 旧服务预览错误怎样分辨

`map_explain_error` 专门识别更老的服务器把 JSON 传给兼容他人查询的计划器，错误文字包含 invalid explain format 与 got JSON，而这发生于 gRPC Internal 或 InvalidArgument。不能只看 gRPC 码，因为权限或语法拒绝也可以有这些码。它只转换这种确认的旧格式错误，保留内部已有 NotSupported 的提示再覆写其可见文本，说明需要支持 `EXPLAIN (FORMAT JSON) PREWARM` 的服务，另附原诊断。对于真正不同的问题，例如权限被拒、过滤表达式不正确、结果数据格式无效，不应把其改述为需要升级。

`plan` 解码则使用结构化列中的 `format_version` 标签和主计划值，不依据把文本改为小写再搜单词的方式。它要求处理全部批并检查恰有一行，避免把多个计划的之一当成后的唯一计划。预览响应若有效而为全量兜底，也会照实表示，不会在遇到 fallback `mode` 时消耗一个虚构的已剪枝数。

### 提交与预览不一致时如何评价

预览把当时的已有索引和 metadata 放入计划，正式 `PREWARM` 是另一个提交并会自行取当前快照，可能把其他写入、compaction 或索引元数据的新状态纳入。因此预览 `input_fragments` 与之后结果 `fragments_selected` 的差额不是成绩真伪，也不能证明操作员在更晚了来做当然应仍选中同样片。用 `table_version` 核对对应版本，若需求为压缩前后联合比较应取相符时点，否则接受可能升级所选范围。

实际选择结果、执行进度和切片读取由服务端按计划决定，客户端不自行下载列、不自己计算缓存命中与驱逐。作业没有报告读取字节时，不能从所选片的大小和调度数量反推唯一值；同一物理区间还可以在多执行器的加载任务中出现，所以任务里的读取量与底层去重后的缓存占用不是同一指标。查询等待及实际收益要回到后续执行环境测量，无法从一次预热的计数推断。这里的回退指服务对无元数据证据时放宽为全量目标，而不是把缺少 PREWARM 能力的旧服务交给 REST 重试。部分执行器报告缺失也不能由客户端填零。

## 一次操作里数据怎么变

以下均是远端流程示例。开始表处于可读当前分支，有两个片：F1 有向量与 payload 等列，F2 有另一片段；预览时计划显示 `table_version=42`，如果谓词元数据证据得出排除 F2，则 `input_fragments=2`、`selected_fragments=1`、`pruned_fragments=1`，候选 `selected_row_ranges` 是 `Some(2)`；若不能证实，也可 `full_warm_fallback` 且选中两个。此例中运行计划的目标确定范围后，不会把向服务查询搬运转换成一次业务行扫描。

提交用相同的列与条件发出 PREWARM。服务在受理后返回带作业标识的 Job；若实际提交在版本 43 上读到已压缩的布局，而不是形成预览时的 42，则其报告会对应新的版本号。调度会按已提交的预热请求执行实际加载，不能直接把客户端持有的旧计划对象当作正在执行的任务。尚未读取完时 `state` 可能还在运行，取得句柄仅说明作业可被追踪；已经部分执行并不表示后续可以安全再投递整份执行。

走完时服务返回一页记录，例如报告目标两个执行器、其中一个完成已报告 partial；`executors_completed` 是 Some(2)，不代表两个都全满足，若另一也无完整报告且 `executors_targeted` 只在旧任务未知就仍为 None，`bytes_read` 缺失则仍为 None。另一次作业 `ranges_completed=0`，是明确零而非未知；若部分执行器有报告但已终态，使用者核对汇总字段和每行状态以决定是否需要再排程。`fragments_selected` 是作业实际报告的目标片段数，不等于返回的 `rows`；表经过修改，读写后续查询看到新源，不代表这份历史结果中的字节仍对应当前阵列。

删除表或更换分支后，预热使用过的对象可能已不再被新查询访问。报告中的 `bytes_read` 不是对未来等待时间或缓存命中的保证，实测效果仍要回到查询和运行环境。后续预览针对新的快照；同一物理区间也可能在不同执行器重复参与加载，因此报告字节是任务记录，不等于去重后一份全表缓存大小。

### 查询负载与报告口径

业务查询每次还是用自己的过滤与计划，预热不保证缓存会留给下一位请求者。开发者可以控制选哪些列、在哪个当前分支上调度和服务允许的并发，但不能靠计划字段指定所有物理缓存节点。

<figure class="wiki-viz" data-viz="lancedb-g71-prewarm-range-result" data-kind="space-scale" data-title="范围、执行器、字节与业务记录的计数各自成立"></figure>

## 关键取舍

- **提前耗费读与缓存，换高复用查询更少的冷启动。** 预先读取只对重复访问同列有收益；一次性全表预热，尤其大向量或大对象列，有大量前置读却未必复用。先前预热指标无需承诺正收益倍数，对象缓存淘汰、不同节点和表源总量都影响效果。
- **用保守证明剪枝，换预览稳定性。** 选中的是元数据可证明必须考虑的片，不是精确业务匹配；没有可证明信息时退全量仍正确。未知字节、未知执行器计报告与真实零分开，可能多读一些以换取不误跳过。
- **严格依赖 SQL 协议而不做假回退。** 遇到不支持的服务器/选项显式报告缺少兼容，而不是丢弃偏好转 REST 来产生含混成功。连接要求、预览控制、等待与权限由不同层处理；这增加了解释边界，不保证某后端能给预期预热效果。

## 边界与常见误解

- **“预览会帮业务流程执行一遍，实际提交能沿用它的快照和结论。”** 预览是只读且不提交预热作业；它是当快照的元数据计划，可能不同于执行取到的输入。后续执行应各自核实版本，不拿预览所报字节当实际作业的数字。
- **“PREWARM 的筛选等于把命中行填进内存，所以能省掉业务查询里的筛选。”** 筛选只用来保守跳过能证的片和物理区间；不能精筛或不能证伪的选区可能包含不满足条件的行。结果里的字节、区间数、报告片段数也都是对应指标，不是返回的数据记录行或缓存存储账单。
- **“服务不支持就是客户端 REST 兜底；Job 一返回就已经搬完。”** 缺少 Flight SQL、PREWARM 预览或选项不受兼容实现支持，会显式报错；而非删设置改用别的协议。受理、终态成功、各执行器部分完成和所有节点缓存已就绪也各自带有不同条件。
- **“引用表版本固定就会重跑预览，同是 `Some(0)` 一定等于没工作量。”** 当前分支预览/提交会各自选快照，历史固定版本调用恰好被拒绝而非支持。完成执行器数可以 Some 同时 completed 是零，且 `executors_partial` 和 bytes 为 None 表示报告未测；不能展开成相互替代的一组恒定数字。缓存行为与后续查询损耗还依赖执行环境。

## 源码落点

- `rust/lancedb/src/table/prewarm.rs`：`PrewarmDataOptions`、`PrewarmDataPlan`、`PrewarmPruningSummary`、`PrewarmDataResult` 与保留未知/零的测试。
- `rust/lancedb/src/table.rs`：`prewarm_data_async`、`prewarm_data`、`explain_prewarm_data`，准入与资源/权限说明。
- `rust/lancedb/src/remote/table/prewarm.rs`：`statement`、`plan`、`map_error`、`map_explain_error`，语法、预览解码和服务能力归类；后文同目录 preview 的错误不误遮鉴权测试。
- `rust/lancedb/src/remote/table.rs`：`prewarm_data_async`、`explain_prewarm_data` 的版本拒绝、SQL 提交与作业句柄接线。

## 参考

- [LanceDB 数据预热选项与结果](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/prewarm.rs)：计划、剪枝证据与 incomplete measurements。
- [LanceDB 预热 SQL 编码](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/remote/table/prewarm.rs)：语句生成、预览解码、错误分类与兼容边界。
- [LanceDB 远端表预热与预览入口](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/remote/table.rs)：提交、检查版本和等待查询通道。

## 与主核 / AI 的关系

嵌入及重排常用的大向量列、正文列、chunking 文本列在大量请求之间共享，预热可能把第一次远程读的冷启动摊开；它不会提升可检索集合的完整度或替模型执行计算。要保留指标与证据时，关联报告的快照、执行器完成以及缓存环境，不把一次预热字节数等同模型实际处理的证量；若不同表或格式改变了列与键，旧缓存命中不是验证依据。


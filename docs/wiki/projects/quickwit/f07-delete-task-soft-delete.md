---
project: quickwit
feature: delete-task-soft-delete
title: DeleteTask 的软删除与清理：先记任务，再由 janitor 两阶段重写 split
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-janitor/src/actors/delete_task_planner.rs
    symbols: [DeleteTaskPlanner, send_delete_operations, partition_splits_by_deletes, get_relevant_stale_splits, NUM_STALE_SPLITS_TO_FETCH, ongoing_delete_operations_inventory]
  - path: quickwit/quickwit-janitor/src/actors/delete_task_pipeline.rs
    symbols: [DeleteTaskPipeline, DeleteTaskPipelineState]
  - path: quickwit/quickwit-indexing/src/actors/merge_executor.rs
    symbols: [process_delete_and_merge, MergeOperationType]
  - path: quickwit/quickwit-proto/protos/quickwit/metastore.proto
    symbols: [DeleteTask, LastDeleteOpstamp, UpdateSplitsDeleteOpstamp, ListStaleSplits]
  - path: quickwit/quickwit-metastore/src/split_metadata.rs
    symbols: [Split, delete_opstamp]
---

# DeleteTask 的软删除与清理：先记任务，再由 janitor 两阶段重写 split

## 先讲个场景

你要删除索引里 `tenant_id = acme` 的所有文档。如果这是可变索引，你可能会想「直接把匹配的文档从文件里抹掉」。但 quickwit 的 split 是不可变文件，不能原地改。你发出删除请求，得到的不是一个「已删 N 条」的回执，而是一条 `DeleteTask` 记录——它带着一个单调递增的 `opstamp` 被写进 metastore，此时索引里的 split 一个字节都没变，查询仍然能搜到那些文档。

之后后台的 janitor 服务轮询：它发现某些 split 的 `delete_opstamp` 落后于最新的删除任务，于是把它们挑出来，检查每个 split 是否真的包含待删文档，只对命中的 split 发起一次「删除 + 合并」任务，生成一个新 split 替换旧的。最后旧 split 被标记为待删除，由 GC 清理。**删除请求与数据变化之间隔着一次后台重写**——这就是软删除。

这一页讲清楚这套两阶段流程：删除任务怎么记 opstamp、split 的 `delete_opstamp` 怎么追踪进度、janitor 怎么筛掉不需要重写的 split、以及为什么删除期间查询仍可能看见旧数据。读完你会明白：为什么 quickwit 敢说删除是「可恢复的」——在 janitor 完成之前，一切都可以回滚，因为物理数据根本没动。

## 一句话职责

删除请求被写成带单调 `opstamp` 的 `DeleteTask`；janitor 的 `DeleteTaskPlanner` 轮询最新 opstamp 与落后 split，按查询条件与时间范围筛出真正需要处理的 split，把「无匹配文档」的 split 直接推进 `delete_opstamp`、把「有匹配」的交给 `MergeExecutor` 做 `DeleteAndMerge` 重写；新 split 发布后旧 split 才进入删除与 GC 流程。

## 机制是什么

### 两阶段：记录意图，再执行物理重写

protobuf 注释把机制写得非常清楚。第一阶段：`CreateDeleteTask` 给任务分配一个在索引级别唯一且单调递增的 opstamp。第二阶段：当任务在某个 split 上执行完（匹配文档被移除），把该 split 的 `delete_opstamp` 更新成任务的 opstamp，标记它「已追上这个删除任务」。若之后又有新任务，split 的 `delete_opstamp` 就会落后，janitor 据此知道还要继续处理。新建的 split 会以当时最新的删除 opstamp 初始化，避免重复执行历史删除。

### DeleteTaskPlanner 的轮询循环

`send_delete_operations` 是一个循环：先取 `LastDeleteOpstampRequest` 得到最新 opstamp，再用 `ListStaleSplitsRequest`（`delete_opstamp < last`、`num_splits = 1000`）拿一批落后 split。若列表空就跳出；否则按删除任务与 split 元数据筛出需要重写的与不需要的。循环直到没有 stale split 为止——一次 tick 可能处理多批。

### 三层筛选，避免不必要的重写

`partition_splits_by_deletes` 对每个 stale split 做三级判断：

1. **任务列表**：`ListDeleteTasksRequest` 从 split 的 `delete_opstamp` 起列出待处理任务。
2. **元数据级过滤**：用 `extract_time_range` 取删除查询的时间范围、`extract_tags_from_query` 取标签条件，`split_time_range_filter` 与 `split_tag_filter` 快速判断这个 split 在元数据层面是否可能命中。若没有任何任务在元数据层面匹配，直接归为「无删除」。
3. **文档级验证**：`has_split_docs_to_delete` 在 split 上跑一次 leaf 搜索，确认真的有文档命中。只有确认命中的才归为「有删除」，去做重写。

这三层是有代价梯度的：元数据过滤是纯内存比较，文档级验证要读 split 索引。把便宜的过滤放前面，避免为每个 split 都跑搜索。

### 无命中的 split 只推进 opstamp

对「无删除」的 split，planner 不需要重写它——直接发 `UpdateSplitsDeleteOpstampRequest` 把它的 `delete_opstamp` 推到最新值，并记进 metastore。这几条 split 的正文一字未动，只是元数据里的水位线前进了。这是软删除里最关键的效率点：绝大多数 split 与某个删除条件无关，它们不该付出重写代价。

### 有命中的 split 走 DeleteAndMerge

对「有删除」的 split，planner 用 `MergeOperation::new_delete_and_merge_operation` 构造合并任务，经 `MergeExecutor.process_delete_and_merge` 执行。后者重新列出删除任务、打开 split 的 tantivy 目录、在合并时应用删除、生成新 split。新 split 的 `SplitAttrs.delete_opstamp` 设为本批任务中的最大 opstamp，`replaced_split_ids` 记录被替换的旧 split。若所有文档都被删光（合并后无 segment），直接 `MarkSplitsForDeletion` 把旧 split 标记删除，不产生空 split。

<figure class="wiki-viz" data-viz="quickwit-delete-task-soft-delete-sequence" data-kind="sequence-diagram" data-title="删除任务在 metastore 与 janitor 之间的往返时序"></figure>

### 它不解决什么

- **不立即生效。** 删除任务写入后到 janitor 执行前，查询仍可能命中待删文档。这是最终一致性，不是强一致。
- **不原地修改 split。** 所有物理变更通过生成新 split 实现，旧 split 保留到 GC。
- **不无限重试。** `ongoing_delete_operations_inventory` 跟踪正在执行的操作，避免同一 split 被重复调度——失败的任务由 actor 重启策略处理。
- **不保证单条删除的原子可见。** 一批 split 被逐个重写，查询可能在中间状态看到「部分 split 已删、部分未删」。

### 上下游是谁

- **上游**：`CreateDeleteTask` RPC 把删除查询写成任务；metastore 分配 opstamp。
- **核心**：`DeleteTaskPlanner` 轮询与筛选；`DeleteTaskPipeline` 用 supervisor 管理 planner 与 executor 两个 actor。
- **下游**：`MergeExecutor` 重写 split；`MarkSplitsForDeletion` 与 GC 清理旧 split。

## 数据结构长什么样

### DeleteTask 与 LastDeleteOpstamp

protobuf 里 `DeleteTask` 有 `create_timestamp` 与 `opstamp` 字段；`LastDeleteOpstamp` 只含一个 `last_delete_opstamp`，是索引级的删除水位线。`UpdateSplitsDeleteOpstamp` 带 `split_ids` 与目标 `delete_opstamp`，一次可推进多条 split 的水位。`ListStaleSplits` 带 `delete_opstamp`（阈值）与 `num_splits`（批大小），返回 `delete_opstamp < 阈值` 的 split。

### Split 的 delete_opstamp

`SplitMetadata.delete_opstamp` 记录这个 split 已经应用到哪个删除任务。新 split 以当前最新 opstamp 初始化；执行完删除后更新为所执行任务的最大 opstamp。它是「删除进度」在 split 上的镜像——与 `DeleteTask.opstamp` 比较就能判断是否落后。

`Split` 结构本身把可变与不可变两部分分开：`split_state`、`update_timestamp`、`publish_timestamp` 是可变的，`#[serde(flatten)]` 展开的 `split_metadata` 是不可变的。删除进度 opstamp 属于可变部分——它在 split 生命周期里会被推进多次，而 split 的 `num_docs`、`footer_offsets` 等一旦发布就不再变。把进度与不可变数据分开，让「推进水位」不需要重写 split 正文，这正是软删除在数据结构层的体现。

### ListDeleteTasksRequest 的起点

`ListDeleteTasksRequest::new(index_uid, split.delete_opstamp)` 用 split 的水位作为 `opstamp_start`，只返回比它更新的任务。这让 planner 与 executor 都能只关心「这个 split 还没处理过的删除」——历史任务不会被重复拉取。请求里的 `opstamp_start` 是开区间起点：恰好等于水位 的任务视为已处理，不再返回。这个细节与「水位 = 已应用到哪个任务」的语义严格配套。

### ongoing 操作的 inventory

`DeleteTaskPlanner` 持有一个 `ongoing_delete_operations_inventory`，跟踪正在执行的 `MergeOperation`。`get_relevant_stale_splits` 会过滤掉已在 inventory 里的 split（通过比较 `operation.splits.first().split_id()`），避免重复调度同一个 split。这是 actor 层面的去重——metastore 的 stale 列表可能连续多次返回同一个 split，直到它的 `delete_opstamp` 被推进。注意注释里那个 `unwrap()`：它假定一个 delete operation 只对一个 split 操作（`an operation is on one split`）——这与普通 merge 可对多个 split 操作不同，是删除操作的特例。

### 时间范围与时间裁剪

`extract_time_range` 从删除查询的 `start_timestamp`/`end_timestamp` 取出范围，`split_time_range_filter` 拿它与 `SplitMetadata.time_range` 比较：若两者不相交，这个 split 不可能含待删文档，直接跳过。这个过滤之所以可靠，是因为 split 的 `time_range` 在 `create_split_metadata` 里被保守地「向下取整起点、向上取整终点」——保证范围内的每一秒都被覆盖，不会因为截断而漏掉边界文档。删除过滤复用了搜索侧的时间裁剪逻辑，两边共享同一套语义。

### split_tag_filter 与标签裁剪

`extract_tags_from_query` 从查询 AST 里抽出标签条件（如 `tenant_id=acme` 这种 partition/tag 字段），`split_tag_filter` 检查 split 元数据里的 `tags`（`SplitMetadata.tags: BTreeSet<String>`，元素是 `{field_name}:{field_value}` 形式的唯一标签值）。若 split 的标签与删除条件完全不相交，也可跳过。标签过滤与时间过滤一样是元数据级的快速判断——它们共同构成「文档级验证」之前的廉价闸门。两道闸门都不读 split 正文，因此在 metastore 查询与元数据反序列化后即可完成。

### 两阶段的状态跃迁

| 阶段 | DeleteTask | split.delete_opstamp | split 文件 |
|---|---|---|---|
| 创建任务 | opstamp=N 写入 | 不变（<N） | 不变 |
| janitor 筛出 | 列出任务 | 落后于 N | 不变 |
| 无命中 | — | 推进到 N | 不变 |
| 有命中 → 重写 | — | 新 split 记为 N | 生成新 split，旧待删 |
| GC | — | — | 旧 split 被清理 |

<figure class="wiki-viz" data-viz="quickwit-delete-task-soft-delete-diff" data-kind="state-diff" data-title="删除任务从创建到完成的字段变化"></figure>

## 怎么实现的

### 第一步：创建任务，分配 opstamp

`CreateDeleteTask` 把 `DeleteQuery`（含查询 AST、时间范围等）写进 metastore，分配一个索引内单调递增的 opstamp。此刻 split 与查询都不变——任务只是「待办事项」。protobuf 注释强调 opstamp 必须唯一且单调，否则基于水位的进度追踪会失效。

### 第二步：DeleteTaskService 为每个索引拉起 pipeline

`DeleteTaskService` 周期性 `UpdatePipelines`，为每个索引维护一个 `DeleteTaskPipeline`。pipeline 用 supervisor 包住 `DeleteTaskPlanner` 与 `MergeExecutor` 两个子 actor——planner 负责决策，executor 负责干活。某个子 actor 临时失败由 supervisor 重启，不会让整条删除链消失。

### 第三步：planner 轮询最新 opstamp 与 stale split

`send_delete_operations` 先查 `last_delete_opstamp`，再按 `ListStaleSplitsRequest`（阈值 = 最新 opstamp，批量 = 1000）拿一批。同时过滤掉 inventory 中正在处理的 split。若 stale 列表为空就退出本轮；否则进入筛选。循环结构保证一轮 tick 能处理超过 1000 个 split——每次循环都重新取最新 opstamp，因此若在删除过程中又有新任务写入，本轮循环会自然把它纳入下一批，不需要等下一次定时触发。这也是「循环直到没有 stale」比「固定处理一批」更稳健的地方。

时间戳字段的取值来自 `IndexMetadata.doc_mapping.timestamp_field`——若索引没配时间戳字段，时间范围过滤就不可用，删除只能依赖标签过滤与文档级验证。这个细节把删除能力间接绑定到映射配置：想让 janitor 高效跳过无关 split，索引必须声明 timestamp field。

### 第四步：三级筛选

对每个 stale split，先列任务、再用时间范围与标签做元数据级过滤、最后用 leaf 搜索验证文档级命中。三层都落在 `partition_splits_by_deletes` 里。源码注释坦白说查询校验的 TODO——当前 `serde_json::from_str(&query_ast)` 用 expect，坏查询会 panic，这是待改进点。

### 第五步：分流处理

无命中的 split 收集 `split_ids`，一次 `UpdateSplitsDeleteOpstamp` 推进水位——没有文件重写。有命中的 split 逐个构造 `MergeOperation::new_delete_and_merge_operation`，track 进 inventory，再 `schedule_merge` 交给 executor。inventory 的 gauge 指标记录正在进行的删除操作数。

### 第六步：executor 重写 split

`process_delete_and_merge` 重新列出该 split 的删除任务（防止任务在执行期间变化）、打开 tantivy 目录、在 `merge_split_directories` 里应用删除合并，生成新 split。新 split 的 `SplitAttrs` 带着 `last_delete_opstamp`、`replaced_split_ids = [old_split_id]`，且继承 `partition_id`、`doc_mapping_uid` 等属性。若合并后无 segment（全删光），直接标记旧 split 删除，不产出空 split。

### 第七步：发布与清理

新 split 经正常的 upload/publish 流程进入 metastore，旧 split 被 `MarkSplitsForDeletion` 标记，最后由 GC 从存储与 metastore 一起清理。整个过程中新 split 的 `delete_opstamp` 已追上任务，不会再被 janitor 处理。

### metastore 与 janitor 的职责边界

值得强调的是 metastore 在这个流程里只做两件事：记录删除任务（带 opstamp）、更新 split 的 `delete_opstamp` 与状态。它不执行删除、不读 split 正文、也不决定哪些 split 需要重写——这些全在 janitor 侧。接口划分非常干净：`CreateDeleteTask`、`ListDeleteTasks`、`LastDeleteOpstamp`、`ListStaleSplits`、`UpdateSplitsDeleteOpstamp`、`MarkSplitsForDeletion` 这一组 RPC 覆盖了全部状态变更，janitor 只是按「读状态 → 做决定 → 写状态」的循环调用它们。这种边界让 metastore 可以是文件后端或 Postgres 后端而不影响删除逻辑——两张后端实现的是同一组 RPC，janitor 不关心持久化细节。

### opstamp 与 checkpoint 的区别

索引元数据里同时有 checkpoint（摄取位点）与删除 opstamp（删除水位），两者都是「进度水位」但管的是不同流水线。checkpoint 按 source 分区记录「数据读到哪了」，由索引管道推进；删除 opstamp 记录「删除应用到哪了」，由 janitor 推进。新 split 发布时会带上当时的 checkpoint 位点，也会带上最新的删除 opstamp——前者描述数据的来源进度，后者描述数据已经过哪些删除规则。混淆两者会导致「重放摄取数据时重复应用删除」这类错误：正确的语义是删除任务只对水位之前的文档生效，之后新建的 split 生来就带着最新水位，不必重跑历史删除。

### num_splits 批大小的影响

`NUM_STALE_SPLITS_TO_FETCH = 1000` 不是一个可调配置，而是代码常量。它直接影响两件事：一轮 `send_delete_operations` 循环向 metastore 取多少 stale split，以及一次 tick 能处理多少个 split。批大则单轮网络/反序列化开销小，但内存里同时持有更多 split 元数据；批小则反之。1000 这个数量对多数索引够用——若有上万个 stale split，循环会分十轮，每轮重新取最新 opstamp，所以中途新写入的删除任务也会被纳入。这个「循环 + 固定批大小」的模式在 quickwit 的后台任务里反复出现，是「有界内存 + 最终一致」的典型写法。

### 删除与合并的交互

`DeleteAndMerge` 与普通 `Merge` 共用 `MergeExecutor` 与 `merge_split_directories`。区别只在传入的 `delete_tasks` 是否为空：普通合并传空 vec，删除合并传该 split 待处理的任务列表。`merge_split_directories` 里两者走同一个 tantivy 合并器，后者额外在合并时跳过命中删除查询的文档。这种复用带来一个好处：删除重写同时也是一次合并——新 split 的 `num_merge_ops` 增加、物理布局被整理，不只是「把删掉的文档抹掉」。所以软删除的执行成本虽然高，但产出的 split 与一次普通合并等价，不浪费这次重写。

### executor 里的删除合并细节

`process_delete_and_merge` 在打开目录后先重新 `list_delete_tasks(split.delete_opstamp)`——这一步不是多余的：planner 筛选时看到的任务列表，可能与 executor 真正执行时不同（期间有新任务写入，或旧任务被撤销）。重新拉取后取 `max(delete_task.opstamp)` 作为新 split 的水位，保证「已应用的最新任务」精确反映执行时的状态。若此刻列表为空，函数打一条 warn 并返回 `None`——planner 的决策已过期，本轮不做事比做错事安全。

真正的应用发生在 `merge_split_directories`：它把待删任务传给 tantivy 侧的合并逻辑，在重写段时跳过命中查询的文档。这个目录是 `ControlledDirectory`，带 kill switch 与 progress——actor 被优雅关停时能中断合并，不会留下半写的 split。合并完成后 `open_index` 打开新索引，并检查 `searchable_segments()`：若为空（所有文档都被删掉），直接 `MarkSplitsForDeletion` 旧 split 并返回 `None`，不产出一个空 split 占元数据。

### 新 split 的属性继承

`process_delete_and_merge` 构造的 `SplitAttrs` 里，`node_id`、`index_uid`、`source_id`、`doc_mapping_uid`、`partition_id`、`num_merge_ops` 全部从旧 split 继承，只有 `split_id` 换成新的 `merge_split_id`、`delete_opstamp` 推进到最新、`replaced_split_ids` 指向旧 split。这套继承规则保证新 split 与原 split 在查询规划里等价——同样的映射、同样的分区、同样的来源节点，只是内容少了被删的文档。`uncompressed_docs_size_in_bytes` 按 `num_docs` 比例缩放（`num_docs_new * 原字节数 / 原 num_docs`），让空间估算与实际文档数一致。

### 删除期间查询看到什么

从用户视角，删除的可见性取决于查询命中哪些 split。若查询只涉及一个正在重写的 split A，在 A' 发布前，A 仍可搜索——待删文档还在。A' 发布后，A 被标记删除，查询切到 A'，文档消失。若查询涉及多个 split，可能出现「部分已删、部分未删」的中间态——这是软删除的最终一致性，不是 bug。调用方若要「删除已完成」的语义，必须等所有相关 split 的 `delete_opstamp` 追上任务 opstamp；janitor 没有提供「等所有 split 同步」的同步 API，这是异步删除模型的固有边界。

### 时间范围与标签过滤的元数据依据

`split_time_range_filter` 与 `split_tag_filter` 之所以敢在元数据层就排除 split，是因为 split 的 `time_range` 与 `tags` 在发布时就固定了。`create_split_metadata` 里时间范围被保守处理：起点用 `div_euclid` 向下取整、终点用 `div_ceil` 向上取整，确保覆盖每一篇文档的秒级边界——源码注释举例：若文档在 1.9 秒，终点截断成 1 秒会让「按时间倒序、最差命中 1.5 秒」的查询错误跳过该 split。删除过滤复用同一份 `time_range`，因此继承了这个保守性：宁可多检查一个 split，也不漏掉该删的文档。

标签来自 `SplitMetadata.tags: BTreeSet<String>`，元素是 `{field_name}:{field_value}` 形式。`extract_tags_from_query` 从删除查询 AST 里抽出相同形式的标签条件，两边按集合相交判断。若 split 的标签集合与删除条件完全不相交，可以断定没有命中文档。这两道过滤都不读 split 正文，只比较元数据——这就是「三级筛选」前两级廉价的原因。

### 文档级验证的 leaf 搜索

`has_split_docs_to_delete` 对每个通过元数据过滤的 split 跑一次 leaf 搜索：把删除查询翻译成 tantivy 查询，在该 split 上执行，看是否至少命中一篇文档。这步要读 split 索引，是三级筛选里最贵的，但只对少数候选 split 做。它的结果直接决定 split 进「重写」还是「只推进水位」——判断错了要么漏删、要么白重写整个 split。源码用 leaf 搜索而非简单扫描，是因为删除查询可能含复杂条件（范围、布尔组合），只有搜索引擎能正确判定。

### 整个流程为什么是幂等的

软删除流程在多个点都做了幂等设计。水位推进：`UpdateSplitsDeleteOpstamp` 把 split 的水位设为最新 opstamp，重复设置无副作用。inventory 去重：正在执行的 split 不会被重复调度。新 split 继承最新水位：不会因重启再执行历史删除。全删光的 split 被 `MarkSplitsForDeletion` 标记：重复标记也不会重复 GC。这些设计让 janitor 在任何时刻崩溃、重启后都能从持久化状态继续——不需要额外的事务日志来记录「删到哪了」，`delete_opstamp` 一个字段就够了。

### actor 监督与失败恢复

`DeleteTaskPipeline` 用 supervisor 包住 planner 与 executor 两个子 actor。若 executor 因临时 I/O 错误失败，supervisor 重启它；inventory 里的 `MergeOperation` 在上一个 executor 失败后如何清理，取决于 actor 状态重置——源码注释说重启时「配置保留、运行态重置」，于是失败的 operation 不再占用 inventory，下一轮 planner 会重新调度同一个 split。幂等性在这里再次发挥作用：重写一个已部分处理的 split，结果仍是「删掉匹配文档的新 split」，不会因重试产生重复数据。

<figure class="wiki-viz" data-viz="quickwit-delete-task-soft-delete-flow" data-kind="flow-chart" data-title="按查询条件删除时的 split 重写分支"></figure>

## 一次操作里数据怎么变

索引有 3 个 split，它们的 `delete_opstamp` 都是 5。用户创建删除任务，opstamp=6，条件 `tenant_id=acme`：

| 步 | 对象 | delete_opstamp | 说明 |
|---|---|---|---|
| 0 | 3 个 split | 5,5,5 | 删除前 |
| 1 | DeleteTask | opstamp=6 | 任务写入，split 不变 |
| 2 | planner 轮询 | last=6，stale=3 个 | 全部落后 |
| 3 | 筛选 | split A 命中，B/C 不命中 | 时间/标签 + 文档验证 |
| 4 | B/C 推进 | 6,6 | 只更新元数据 |
| 5 | A 重写 | 新 split A' (opstamp=6) | 删掉匹配文档，新文件 |
| 6 | 发布与 GC | A' 可见，A 标记删除 | 查询只看 A' |

第 4 步与第 5 步之间有个可见性窗口：B/C 已推进水位、A 还没重写完，此时查询 A 仍能看到 acme 文档。删除的最终一致就此体现——任务写入不等于数据消失，只有 A' 发布后 A 中的文档才真正不可见。

### 水位推进的幂等性

同一个删除任务 opstamp=6 可能被 planner 多轮看到（split 还没处理完）。inventory 保证同一 split 不会被重复调度；一旦 split 的 `delete_opstamp` 推进到 6，它就不再出现在 stale 列表里。即便某轮推进后进程崩溃，下一轮读到的仍是最新状态——水位是持久化的进度，不是内存标志。这就是软删除「可恢复」的基础：任何时刻重启，janitor 都能从不完整的水位处继续。

### 两批 stale split 的边界

`NUM_STALE_SPLITS_TO_FETCH = 1000` 意味着一次 metastore 查询最多返回 1000 个 stale split。若有 2500 个，planner 的循环会分三轮：每轮处理一批、推进水位，再重新查询。第二批可能包含上一轮已处理但水位尚未生效的 split——inventory 与持久化的水位共同防止重复。这个设计也意味着删除大索引时 latency 与 split 数成正比，但不会一次把内存撑满：批大小是硬上限，每轮处理的中间结果在循环末尾即可释放。

### 一条删除任务对应多个 split

一个删除条件可能命中索引里许多 split，每个都会被单独构造 `DeleteAndMerge` 操作。这些操作可并行执行（经 `schedule_merge` 分发到不同的 merge executor），互不依赖——它们各自读自己的 split、各自推进水位。最终一致性在这里表现为「不同 split 在不同时刻完成删除」，查询可能在这段窗口里看到部分数据已删、部分未删。若要「删除完成」的强语义，调用方必须等所有相关 split 的水位都追上任务 opstamp。

### 为什么新 split 继承最新水位

`process_delete_and_merge` 构造新 split 时把 `delete_opstamp` 设为本批任务的最大 opstamp。若忘了这一步，新 split 会以旧水位出生，janitor 下一轮又会对它执行一遍同样的删除——虽是幂等操作，但白白付出重写代价。继承水位让「已处理的删除」随新 split 一起延续。

## 关键取舍

**两阶段 vs 原地删除。** 软删除让 split 保持不可变，代价是删除延迟与磁盘峰值（新旧 split 短暂共存）。换来的是「删除请求本身极轻、可随时回滚、崩溃后从水位恢复」——这与不可变段架构一脉相承。

**三级筛选 vs 直接重写所有 stale split。** 元数据级过滤与文档级验证增加了 planner 的复杂度，但避免了对海量无关 split 做昂贵重写。删除条件往往只命中少数 split，这个筛选是必要的成本投入。

**水位追踪 vs 逐任务标记。** 用单个 `delete_opstamp` 表示「处理到哪」，比每条任务维护完成列表省空间；代价是无法表达「任务 5 完成但任务 4 没完成」——好在 opstamp 单调，这个状态不会出现。

## 边界与常见误解

**误解一：以为删除请求返回时数据已消失。** 没有。它只写入一条 DeleteTask，物理删除要等 janitor 异步完成。查询在中间窗口仍可能命中待删文档。

**误解二：以为所有 stale split 都会被重写。** 不是。元数据过滤 + 文档验证后，不命中的 split 只推进 `delete_opstamp`，正文不动。

**误解三：以为 `delete_opstamp` 是任务数。** 它是任务 opstamp 的值，单调但不连续；用于比较先后，不用于计数。

**误解四：以为新 split 会重新执行所有历史删除。** 不会。它继承最新 `delete_opstamp`，表示历史删除已应用；只处理之后的新任务。

**误解五：以为全删光会留下一个空 split。** 不会。`process_delete_and_merge` 发现无 segment 时直接标记旧 split 删除，不产出空 split。

**误解六：以为 `ListStaleSplits` 一次返回所有落后 split。** 它受 `num_splits = 1000` 限制；`send_delete_operations` 用循环处理多批，直到没有 stale 为止。

**误解七：以为删除任务之间可以乱序完成。** 不会。opstamp 单调递增且水位只前进，意味着一个 split 不可能「先处理任务 6、再回头处理任务 5」。即使 executor 并行处理多个 split，每个 split 内部的水位推进都是单调的。

**误解八：以为 `DeleteTaskPipeline` 自己执行重写。** 不是。它只是 supervisor，把 `DeleteTaskPlanner`（决策）与 `MergeExecutor`（执行）两个子 actor 包起来。重写实际发生在 executor 里，planner 只负责筛选与调度。重启时配置保留、运行态重置，由 supervisor 决定从哪里继续。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `quickwit/quickwit-janitor/src/actors/delete_task_planner.rs` | `send_delete_operations` | 轮询与筛选主循环 |
| 同上 | `partition_splits_by_deletes` | 三级筛选分流 |
| 同上 | `ongoing_delete_operations_inventory` | 正在执行的操作去重 |
| `quickwit/quickwit-janitor/src/actors/delete_task_pipeline.rs` | `DeleteTaskPipeline` | planner 与 executor 的监督者 |
| `quickwit/quickwit-indexing/src/actors/merge_executor.rs` | `process_delete_and_merge` | 应用删除并重写 split |
| `quickwit/quickwit-proto/protos/quickwit/metastore.proto` | `DeleteTask` | 任务与水位消息定义 |

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit-janitor` 与 metastore.proto 的删除机制。
- [Quickwit 文档：删除](https://quickwit.io/docs/reference/rest-api#delete-documents)：删除 API 的异步语义。
- [metastore.proto 注释](https://github.com/quickwit-oss/quickwit/blob/main/quickwit/quickwit-proto/protos/quickwit/metastore.proto)：opstamp 水位机制的设计说明。

## 与主核 / AI 的关系

主核用 MVCC + WAL 支撑原地删除与事务可见性；quickwit 用不可变 split + 删除任务水位实现最终一致。三条启示：

1. **让「意图」与「执行」分离。** DeleteTask 只记录意图，janitor 异步执行；这使删除请求轻量、可恢复，代价是延迟可见。AI 系统里的批量数据清理也应采用类似的意图日志。
2. **用单一水位追踪进度。** `delete_opstamp` 一个字段回答「处理到哪」，比任务完成表简单；单调性保证了水位不会出现乱序。
3. **筛选要按代价分层。** 元数据过滤 → 文档验证 → 昂贵重写，便宜的先做。给 agent 设计批处理管道时，这种代价梯度能省下大量无效工作。

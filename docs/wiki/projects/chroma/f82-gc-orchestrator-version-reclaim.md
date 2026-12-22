---
project: chroma
feature: gc-orchestrator-version-reclaim
title: GarbageCollectorOrchestrator：沿版本图标记、引用计数并用两路删除回执收口
page_type: feature
schema_version: 2
refs:
  - path: rust/garbage_collector/src/garbage_collector_orchestrator_v2.rs
    symbols: [GarbageCollectorOrchestrator, GarbageCollectorResponse, handle_list_files_at_version_output, compute_collections_to_garbage_collect, try_start_delete_versions_at_sysdb_operator, handle_delete_versions_output]
  - path: rust/garbage_collector/src/operators/compute_versions_to_delete_from_graph.rs
    symbols: [ComputeVersionsToDeleteOperator, CollectionVersionAction]
  - path: rust/garbage_collector/src/operators/delete_unused_files.rs
    symbols: [DeleteUnusedFilesOperator]
---

# GarbageCollectorOrchestrator：沿版本图标记、引用计数并用两路删除回执收口

## 先讲个场景

一个集合每分钟合拢一次，最新两版还要留作写入并发时的前像，三天前那些已经不再被读取的版本也还躺在对象存储里。回收服务不能凭年龄就删目录：旧版和现版可能共用大量块文件，两个集合分叉以后也可能共用索引文件。`GarbageCollectorOrchestrator` 的输入只是 `collection_id`，工作却横跨这组分叉集合和版本历史：先得到版本图，再把每个版本判为 `Keep` 或 `Delete`；列出涉及版本的文件，按 `Keep` 加一、`Delete` 先补零，两个动作绑在一起，最终只删除计数仍为零的路径。随后还要等文件删除、日志回收这两路回执都回来，才删除系统目录中的版本记录。

这里的“版本”是合拢产生的版本文件中的版本号，不是 WAL3 日志片段。清单说“沿 VersionGraph 算出无人引用的版本和文件后成批删除”。前半句是真实结构，后半句要更精确：**版本先由年龄、保留数及附加函数进度判定并由目录标删；文件则由 `Keep` 和 `Delete` 两个集合上的引用计数决定。** 而且文件算子拿到最终仍然无引用的交集集合，日志算子拿的是按集合算出的截断下界，二者不是同一个删除任务。源码里还保留了先标记、后删数据的顺序，`try_start_delete_versions_at_sysdb_operator` 必须等两路 `Some(output)` 才发下一轮任务。

<figure class="wiki-viz" data-viz="chroma-gc4-stages" data-kind="sequence-diagram" data-title="回收一气呵成：版本图、进度、标删、两路删除与最终收口"></figure>

## 一句话职责

该编排器以单个 `collection_id` 为起点，组织版本图构建与附加函数进度查询，获取可硬的软删集合及待删版本，向 SysDB 标记版本，机读这些版本的段文件并累计引用，向存储、日志发出两类回收，最后在收到双回执后按集合依赖的逆拓扑序完成软删集合的硬删，并返回一个携带已处理版本数、文件数及状态的 `GarbageCollectorResponse`。

## 机制是什么

### 启动一条回收：输入最少，受控顺序最长

`GarbageCollectorOrchestrator` 实现 `Orchestrator`，构造参数有版本文件定位、可选的谱系文件定位、两个截止时刻、`SysDb`、`Storage`、`Log`、`RootManager` 等。`new` 把图、版本文件表及三个 `Option<Output>` 都留作空值，计数为 0。`on_start` 为自己发送 `ConstructVersionGraphRequest`；处理器建新的 `ConstructVersionGraphOrchestrator` 并 `run`，收到的不是后台随便一跑的图，而是结果表和图同时装入本状态的 `version_files`、`graph`。同一个结果表的集合键用来查哪些软删集合能进入 gc。此处的图构建是子编排器，文件列表和删除则是分布式的 `TaskMessage` 回执，避免边等结果边错过控制状态。

### 两条进度线汇入候选版本计算

版本图返回后立刻请求 `FetchMinAttachedFunctionCompletionOffsetOperator`。只有这个回执进来，才拿已保存的图和 `build_version_log_positions(&self.version_files)` 构造 `ComputeVersionsToDeleteInput`，查询 `ComputeVersionsToDeleteOperator`。该算子使用 `Topo` 遍历，先收 `Alive` 的 `(版本号, created_at)`，忽略历史中已为 `Deleted` 的节点；非软删集合除同时满足“从最新往旧数的索引不小于最小保留量”和“时间严格早于 `cutoff_time`”外都保持 `Keep`。附加函数若有 `min_completion_offset`，在版本号到日志位置的映射中取不超过它的最近版本，**所有不小于该版本的节点都要保护**，代码特意指出只保护一个节点并不够。软删集合另以集合的存在状态决定版本动作，不套用存续集合的保留规则。

### 标删之前先落意向

结果为空时直接结束；否则保存 `versions_to_delete_output`，`build_versions_to_mark` 只取动作是 `Delete` 的版本，跳过空集合，并读取各集合 `collection_info_immutable` 组装目录标记。`mark_version_for_deletion` 先于文件读取。于是即便之后一个文件列表任务失败，目录中仍有“这些版本正在回收”的意向，而不是等存储删完再凭空记住。这一步只标记，后续真正移除目录项有独立条件。

### 用有界的在途文件列表换成可汇总的计数

针对每个 `(collection_id, version)` 创建 `OneshotMessageReceiver`、包装 `ListFilesAtVersionsOperator` 发给 `dispatcher`，在自己的 `async move` 里等 `rx.await`，外层的 `buffer_unordered(self.max_concurrent_list_files_operations_per_collection)` 限制并发。收到一个输出就立即交由 `handle_list_files_at_version_output`。对于空路径，用图中一个入度为零的节点作为根，唯一候选入口是 `.find` 找到的第一条路径；沿 `astar` 路径逐节点查看历史，检查段是否有文件路径。分叉链或跨集合路径出现缺失信息会报 `InvariantViolation`，不是把空列表当正常空闲。

### 计数为什么要给“删”那一边也补零

`handle_list_files_at_version_output` 对 `Keep` 调用 `merge(FilePathRefCountSet::from_set(file_paths, 1))`，对 `Delete` 用同构造但初始值是 0。`Keep` 先写入，导致只存在已删版本的文件有一项初值 0；`Delete` 先写入，后续 `Keep` 的 `merge` 加一。两者都来后，计数大于零表示存活一侧占用，计数是零表示只在待删一侧出现。不要把“被删除的每个版本的所有文件”直接发给存储引擎，那会连仍被保留版本共用的文件也扫掉。

<figure class="wiki-viz" data-viz="chroma-gc4-counts" data-kind="array-segments" data-title="版本路径怎样落进引用计数：先到先得，Keep 加一，Delete 补零"></figure>

### 两路删除和两路回执

文件列表结束后，依次发送 `DeleteUnusedLogsOperator` 与 `DeleteUnusedFilesOperator`。日志算子的输入有 `collections_to_destroy` 和 `collections_to_garbage_collect`；后者从待删动作表中查 `Keep` 项，取版本号最小的且具有 `collection_info_mutable` 的版本，将其 `current_log_position` 转正后加一，得到每个集合的最小保留日志位点。它不以文件已经被删作为输入条件。文件算子的输入则只有 `unused_s3_files`；其模式由 `cleanup_mode` 控制。两条结果曾被分别记为 `delete_unused_log_output` 和 `delete_unused_file_output`，先到的一边只是存下来，不会单独触发目录删除。

### 终局的逆序硬删

两路都有结果，再检查 `DryRunV2`。该模式在此用零计数、状态为默认值的响应结束；普通文件算子在该模式只是不执行存储动作，不能据此说版本一定被删除。非 dry-run 累加 `output.num_files_deleted`，再由删动作表重组按集合分桶的 `VersionListForCollection`，每个有删除版本的集合发一件 `DeleteVersionsAtSysDbOperator` 任务，并把 `num_pending_tasks` 加上集合数。每次 `DeleteVersionsAtSysDbOutput` 回来自减；降到零对集合图逆转的 `toposort` 遍历，软删集合只有它的所有可达子集合都包含于待硬删集合，才能进入 `finish_collection_deletion` 队列。最终响应除删除计数外还有状态字段，读代码和运行观测不要只盯 `num_files_deleted`。

## 数据结构长什么样

### 一个协调对象如何把回执接在同一个缺口上

`GarbageCollectorOrchestrator` 是 `ComponentHandler` 风格的状态持有者：接收任务消息时修改自己，随后根据新的选项决定是否发下一步任务。它与无状态的 `Operator` 不同，同名方法 `handle_compute_versions_to_delete_output` 既有业务动作，又承担流程分支；终局 `terminate_with_result` 使用的 `result_channel` 是构造时预留、由运行框架交给它的一次性返回通道。`context` 负责调度和取消，`system` 是任务运行所需的服务环境；这些是执行设施。领域数据仍由 `version_files`、`graph`、`file_ref_counts` 以及三份结果表表示，不能把整个对象当作只读缓存。

版本文件和图同时留在内存，是因为它们的用途不同：图便于从根沿前向边找路径、逆转集合依赖、再次检查不变量；版本文件则能直接按版本号取到 `segment_info`、可变目录与保留日志位置。输入定位字符串不是每次回调重新写一遍的参数，它只在建图时参与。软件清单里提到的 `lineage_file_path: Option<String>` 说明不是所有图入口都有谱系路径；无谱系时不能由此凭空获得分叉邻接边。构造后把 `graph` 设为 `None` 是阶段性空状态，不是“空图”。

### 让值进入表之前先确定两个维度

版本候选的输出是对集合和版本编号的二维索引：先按集合分类，再对版本存入 `CollectionVersionAction`。如果它只记整条回收任务里需要删的版本号，来自分叉 A 和 B 的同号版本就无法分别处理；如果它输出文件集合，就没有地方先给已删版本立零，后面的存储文件交集也不会正确。`build_versions_to_mark` 和 `try_start_delete_versions_at_sysdb_operator` 都从这张映射里筛 `Delete`，前者产生本次标删的目录请求，后者产生终局目录移除任务。`Keep` 并没有从表中丢掉，还用在日志下界查找，文件列表也是对整张动作表取键历数。

`FilePathRefCountSet` 实际是分开的两类路径。`blocks` 按 prefix 再按块 UUID 索引，最后输出时借用 `BlockManager::format_key`；`other` 按字符串路径索引，收稀疏索引文件、HNSW 等非块路径。调用者通过 `from_set` 制造只含这次回执条目的临时计数，`merge` 按路径累加，`as_set(0)` 只保留计数不超过阈值的路径。`FilePathRefCountSet::len()` 统计两个容器中不同路径的数量，供删除占比的 debug 输出。这里的零是读出的数值，不是对象释放的回执；`FilePaths` 是版本中列出的字符串，星图也不是一只全局 `HashSet<String>`。

### 删除算子的输入和输出各自能证明什么

文件算子只有 `storage`、`cleanup_mode` 和 `tenant_id`；它的输入为同名的 `unused_s3_files: FilePathSet`，返回值仅是 `num_files_deleted`。真正已被删的表并不随输出交还给编排器，数字来自输入长度。日志算子则自己持有 `enabled`、`mode`、`logs`、区域拓扑和危险覆盖开关，输入分为待硬删的集合集合与最低日志位置映射两类；这些集合本身没有文件路径。两路都活的标志是各自 `Option` 已经装入成功输出，`try_start_delete_versions_at_sysdb_operator` 在本轮并不读日志算子的实际截断量。

`num_files_deleted` 与 `num_versions_deleted` 是 `u32`，`num_pending_tasks` 是在途任务计数，最大并发列表项则是 `usize`。成功响应可整体用 `Default` 建立，它还有 deprecated 的 `deletion_list: Vec<String>`，当前流程里不往这份旧 v1 字段填路径，不能拿它当审计日志。GC 自己的 `GarbageCollectorError` 与各子算子的错误分类型保存：文件对象已经不存在和真正的存储故障可走不同待遇；不是所有变体都会中断整轮，有的只影响计划数量的可信程度。

### 数据边界在图中来回切换

<figure class="wiki-viz" data-viz="chroma-gc4-boundaries" data-kind="arch-layers" data-title="GC 编排与下层职责：图和时间给判定，联集给路径，双回执才结算"></figure>

图、时间、路径、删除命令在这条流程里逐层下沉，但报告和判断又逐层上返。把“查询文件有哪些”与“删到哪一步”放在同一条边上，容易误以为一旦存储删完就顺手删目录；实际触发目录移除的是两类结果都已回来。这种返回结构决定了由上层组合容错，而不是让对象存储自行决定版本是否该消失。

## 怎么实现的

### 控制状态、数据状态与报告计数是三个口径

控制状态由三个输出 `Option` 和 `num_pending_tasks` 构成，方便推迟下一阶段；业务状态是 `version_files`、选版本的映射与 `file_ref_counts`；报告状态是响应里的删除计数和单次输入的 `collection_id`。这三者并不一一同步：文件任务已发，文件输出还没回时，计数尚未更新；文件输出先回而日志输出未回时，目录删除可能已经开始，而响应还无法发出。`handle_compute_versions_to_delete_output` 在入参为空时返回 0，不建一张空引用表。`try_start_delete_versions_at_sysdb_operator` 在日志/文件两路都齐后累计文件计数，再从选版本结果提取删动作；若没有删版本，也提前完成响应。它统计的是本次提交的集合任务，不是全部分叉集合已删文件总数。理解失败派发时要把控制状态和报告状态分开看：已到达的回执可能已计入，但后续回执不会按成功路径生成。

### 空路径不是“这一版没有资源”的同义词

`handle_list_files_at_version_output` 先检查动作是否真的属于输出中的版本与集合，否则报错，状态不会给未知版本默配 `Keep`。空路径的检查只作为防御路径：从图找 `Incoming` 为空的首个根，`astar` 到该节点；每个节点都从版本文件取自己的历史，跳过 `0`，遇到目标版本再验证 `segment_compaction_info` 非空且每一段都有路径。代码说明初始版本可能没合拢，而中间的 no-op 合拢可以没文件，但**一旦祖先链出现过有文件版本，后面的本研究节点就不应再次为空**。它用 `skip_while` 跳过前导无路径，再找后继无路径，一旦有就返回不变量错误。固定分支链的根选择虽简单，遇到来自谱系的多路入边时，这个“一个根、一条路”的做法本身也解释了为何代码对不满足假定的图并非一般性的全祖先检查。

### 谁的目录能直接删，靠图而不是请求的先后

目录阶段不只接收待删版本，还参考 `soft_deleted_collections_to_gc`。它来自子图返回的全部集合，按软删时刻与 `collection_soft_delete_absolute_cutoff_time` 筛选，不是所有历史版本都删的分叉孩子。终局从 `version_graph_to_collection_dependency_graph` 取得集合图，用 `toposort`，再 `.rev()` 从下游向上游走；对每个软删集合从它自己出发做 `dijkstra`，所有按依赖边可达的集合也必须在该软删集合里。如果有下游仍存活或以别的原因未满足条件，就跳过 `finish_collection_deletion`。这防止硬删父母条目的同时还有活的孩子声称自己继承它；注释说明这种做法也依赖 lineage 没有缺边，不把缺一条谱系边当作可容忍的数据损坏。

### 三类删除任务的“完成”定义并不相同

版本图的缺失父节点可能标为 `Deleted`，计算时忽略它们的历史时间；这不等于文件清单证明资源已经被删。文件算子把若干路径交给 `Storage`；在真实删除模式中 `delete_many` 的错误只记日志而不使整轮失败，源注释说上次崩溃前可能已删或改名，不应让一次已不存在的文件拖垮整轮。它返回 `num_files_deleted` 等于**输入收集路径的条数**，而非存储层确认每个对象都成功消失的统计。因此即使名字拼作 deleted，读观测时应该区分**计划删除条目数**和确认已注销的对象数。类似地，目录阶段的 `num_versions_deleted` 加的是回执所含条数，调度器不以它单独判断是否最后成功。

### 日志下界是保留版本的属性，不是全局最老游标

`compute_collections_to_garbage_collect` 遍历选版本表，要求有版本文件，再沿历史查找动作表是 `Keep` 且存在 `collection_info_mutable` 的项。对日志位置做 `try_into::<u64>()` 转换，只保留非负值，然后按版本号取最小，不按时间或文件交集取最小；日志保留下界 `LogPosition::from_offset(min_compaction_log_offset) + 1u64`。若这个集合无一个保存有目录可变信息的保留版本，就跳过日志截断；不是用 `version_absolute_cutoff_time` 直接换算日志位置。代码把这个下界交给日志算子，真正的截断安全仍依赖 `DeleteUnusedLogsOperator`，不能把这里的配置下界当作操作者已经得到删除结果。

### 干跑、重名与幂等要看边界

文件算子的 `DryRunV2` 不执行实际存储动作，而返回输入大小；编排器仍只在删除回执齐时结束，并且有专门的 dry-run 响应分支。`Rename` 有 `get_rename_path` 与逐项 rename，重定向特别出现 `AlreadyExists` 和 `NotFound`；`DeleteV2` 每 1000 条为一组请求，组内错误会逐项记录。源码中用 `buffer_unordered(100)` 并发改名，但批量请求顺序提交。它对应一个可重入的回收过程：版本标删、文件部分已删、目录已完成，这些并不产生单一原子事务可一起回滚。事后重试必须能处理已处理对象；审计也要把意图落盘、执行请求和删除回执按阶段分别追溯，不能把一次失败当作所有动作都未执行。

## 一次操作里数据怎么变

假设待收集集合 A 有一个仍存续的子集合 B；A 的历史为 v1、v2、v3，B 为 v0。版本判定假设 v1 为 `Delete`，v2、v3 为 `Keep`。图首先得到三个 A 节点和一个 B 节点，带 A→后续版本和分叉边。附加函数进度到达后，判定表是 `{A:{1:Delete,2:Keep,3:Keep}, B:{0:Keep}}`。SysDB 的标删请求只包含 A@1；此时还没有物理删除。

文件列表用三个并发槽位同时读取 A@1、A@2、A@3、B@0 的输出。假设文件路径集合 A@1 为 `{x,y}`、A@2 为 `{y,z}`、A@3 为 `{y,z}`、B@0 为 `{z}`。A@1 先到，引用表先是 `{x:0,y:0}`；A@2 到达后 `{x:0,y:1,z:0}`；A@3 到达仍是 `{x:0,y:1,z:0}`；B@0 最后补 `z:0` 并给 `z` 加一，得到 `{x:0,y:1,z:1}`。这不是手工执行假想删文件，而是**每个 `handle_list_files_at_version_output` 在该动作下对 `file_ref_counts.merge` 的累积结果**。因为每条路径先有一条零引用记录，后有存活版本便加一，最终 `as_set(0)` 是 `{x}`。

随后若日志和文件输出依次回来，两个 Option 从 `None` 先后变 `Some`，只有第二个到达时 `try_start_delete_versions_at_sysdb_operator` 才读到文件输出数、统计要删的版本并发出按集合分组的目录任务。文件删除回执的 `num_files_deleted` 为 1，编排器 `num_files_deleted` 变成 1，等待目录回执；日志的截断下界来自 A 最早的 `Keep` 版本的可变目录信息，不能用版本 v1 的位置替代。目录回执计一个版本，任务计数逐渐减到零，终局检查 B 仍存续，所以 A 即使软删也不能硬删。响应能有文件删除计数，同时不表示已现场删了日志、每个对象都确认消失，或硬删分叉父母。

如果一条列表任务失败，已经入库的零和正计数不会还原为初始表；`try_next` 返回该错误后，删除阶段无法照常开始。恢复时，新一轮应重新从版本图读取意图、从目录再核对哪些版本还待处理，并重新建立这一轮关联文件。不能把一个失败的请求当作“还没有尝试删过”，因为更早到达的回执可能对应已执行完的存储操作；也不能把失败断点当成一致快照，因为版本标记已经独立落盘。这是这套分步协作相对单个物理事务付出的代价，也是它能被分段观察和重试的前提。

## 关键取舍

**先标记、再删除、最后清目录。** 这能把“旧读者可能还拿着前像”转成可观察的中间态，让后续重试不必猜哪些资源本来有意图删除。代价是需要处理中间态和回执重复，不能靠一个两阶段锁保证一切动作原子。

**引用表把动作映射到整数而不用图直接删文件。** 一条 `file_path` 在不同集合、版本中有多重来源，`Keep` 与 `Delete` 都完整喂进同一张表才能保交集。只需删零计数，但程序要先把相关保留版本的文件全部列出来。版本多会放大列表量和存储请求量，不是一个对象的写时引用或记录锁。

**并发受控而阶段有界。** 列表异步发出、并发数可配，路由逐件取输出，避免把跨集合的所有大清单一次性囤在内存。同为等待回执，日志与文件是两个独立的 `Option`，互不代替，只有都回来才开目录移除阶段。

**失败分打点。** 子图拼接和文件列表出错通常经 `ok_or_terminate` 错误收尾；文件删除一侧特意容忍部分存储错误。好处是回收具备重试容错，坏处是“这一轮报成功”不等于“无残留”，需要依据存储错误日志、目录最终状态及尚未完成的步骤复核。

## 边界与常见误解

- **不是每次 GC 都必然回收。** 空版本判定、全部是 `Keep`、目录达到目的后无删除项都能使本轮没有可删版本；返回 0 只是对于当前选定集合及本轮动作，不等于已经在别处没有废弃文件。
- **`Delete` 不是“这个版本的每个文件都删”。** `file_ref_counts` 要跨 `Keep` 和 `Delete`；文件在旧版删除但存活新版仍有引用时，计数不为零。只列要清空的那个版本做删除是另一种危险算法。
- **本文件不是 `ComputeUnusedFilesOperator`。** 这里按 `Keep`/`Delete` 给路径计数，用 `ListFilesAtVersionsOperator` 和 `FilePaths`；另有 `operators/compute_unused_files.rs` 按版本号的相邻对和老段到新段的差集计算，并被 `DeleteVersionsAtSysDbOperator` 使用。不要以选题里的“计算未用文件”描述，把两处同一个 GC 流程画成一个算子。
- **`num_files_deleted` 不是压测吞吐或已核销对象数。** 文件算子的返回值直接是输入集合长度，而存储错误可以在删除中仅记日志；目录计数同样依赖回执，两者的准确语义来自输出与接收处理代码。
- **“pending”与预算不是同一个东西。** 文件列表的并发是 `buffer_unordered` 的限流参数，`num_pending_tasks` 对应最后一轮目录任务数。回执一到就自减，不能拿它测文件 I/O 队列长度。

## 源码落点

| 关心什么 | 去哪看 |
|---|---|
| 字段、构造和四类回执 | `rust/garbage_collector/src/garbage_collector_orchestrator_v2.rs` 的 `GarbageCollectorOrchestrator`，第 60–200 行及 1083–1240 行 |
| 版本保护、cutoff 与最低日志下界 | `rust/garbage_collector/src/operators/compute_versions_to_delete_from_graph.rs` 的 `run`，第 65–198 行；日志下界在同编排器第 584–636 行 |
| 空路径防御、引用累计与合并次序 | `rust/garbage_collector/src/garbage_collector_orchestrator_v2.rs` 第 638–874 行；计数别名与 `merge` 在 `rust/garbage_collector/src/types.rs` 第 133–211 行 |
| 两个删除算子及逆拓扑收口 | 前者见 `operators/delete_unused_files.rs` 与 `delete_unused_logs.rs`；硬删在编排器 `handle_delete_versions_output`，第 996–1079 行 |

## 参考

- [GarbageCollectorOrchestrator 第二版实现](https://github.com/chroma-core/chroma/blob/main/rust/garbage_collector/src/garbage_collector_orchestrator_v2.rs)
- [DeleteUnusedFilesOperator](https://github.com/chroma-core/chroma/blob/main/rust/garbage_collector/src/operators/delete_unused_files.rs)

## 与主核 / AI 的关系

向量应用的检索质量、存储成本和写入并发保护都建立在历史版本可回退、历史文件只能回收一次上。这个编排器的作用是把分叉集合里的“谁还活着”与物理存储的“哪些路径有人引用”连接起来；它不参与距离打分，也不改写查询结果。对 AI 应用而言，反复更新嵌入而不无限耗存储，靠的是这一串可观察的中间态和可重试的分步清理，而不是让索引服务在每次覆盖时顺手把旧文件删掉。

---
project: chroma
feature: version-graph-lineage-build
title: VersionGraph 构建：从当前版本文件和谱系出发，拼出分叉历史图
page_type: feature
schema_version: 2
refs:
  - path: rust/garbage_collector/src/construct_version_graph_orchestrator.rs
    symbols: [ConstructVersionGraphOrchestrator, finish_if_no_pending_tasks, VersionDependency, ConstructVersionGraphResponse, ConstructVersionGraphError]
  - path: rust/garbage_collector/src/garbage_collector_orchestrator_v2.rs
    symbols: [handle_construct_version_graph_request, handle_list_files_at_version_output]
  - path: rust/garbage_collector/src/operators/compute_versions_to_delete_from_graph.rs
    symbols: [ComputeVersionsToDeleteInput, ComputeVersionsToDeleteOperator]
  - path: rust/garbage_collector/src/types.rs
    symbols: [VersionGraphNode, VersionStatus, VersionGraph, version_graph_to_collection_dependency_graph]
  - path: idl/chromadb/proto/coordinator.proto
    symbols: [CollectionVersionFile, CollectionVersionHistory, CollectionLineageFile, CollectionVersionDependency]
---

# VersionGraph 构建：从当前版本文件和谱系出发，拼出分叉历史图

## 先讲个场景

集合 B 是从 A 的旧版本分叉的，A 自己又合拢了好几次。用户在 B 上更新一条记录时，GC 需要看到新旧两侧谁还存在、谁可能只残留了历史。只拿到 B 的版本文件，还是不知道这条链从哪里伸出；只拿到一对分叉坐标，也不知道 A 在源头之外还有多少版本。`ConstructVersionGraphOrchestrator` 因此把初始版本文件、可选的谱系文件以及为邻接集合查出的版本文件定位放在同一轮收集。读的是历史的“谁从哪里来”，输出是一张能用于保留判断和路径检查的图。

清单说它“顺着 lineage 文件把所有版本连成图，GC 靠这张图判断引用关系”。这要精确到几件事：**谱系给的是跨集合的分叉边，不是每一段文件清单；图里的版本不等于文件；GC 还从版本文件合并各版本的路径才决定哪些文件仍然有引用。** 一张图若只记住源版本，却没有给目标集合的 `v0` 留节点，后来检查根路径或排下游集合顺序就会缺坐标。源码的处理正是先给每批历史编号，再补齐谱系中出现而未在拉回历史里直接出现的版本，最后建立两类边。

<figure class="wiki-viz" data-viz="chroma-vgraph-lineage" data-kind="timeline-gantt" data-title="建图逻辑进程：派发读取、查跨集合文件路径、拼图之前的交集"></figure>

## 一句话职责

`ConstructVersionGraphOrchestrator` 负责读入当前集合版本文件与可选谱系，按谱系发现邻接集合并通过 `SysDb` 批量定位、再经 `Storage` 取回版本文件，把跨集合来源—目标对与各自历史合成连通的 `VersionGraph`，同时返回可供后续阶段复用的版本文件表。

## 机制是什么

### 两件初始任务：版本文件是基底，谱系是发现邻接的入口

`initial_tasks` 首先包装 `FetchVersionFileOperator` 和 `FetchVersionFileInput(self.version_file_path.clone(), self.storage.clone())`，准备 `self.num_pending_tasks = tasks.len()`。仅当 `lineage_file_path` 为 `Some` 才追加 `FetchLineageFileOperator`。版本文件读取用 `Storage::get` 的 `StorageRequestPriority::P0`；用 prost 解出 `CollectionVersionFile` 后，以 `collection_info_immutable.collection_id` 解析集合身份，并返回装着 `Arc` 的 `FetchVersionFileOutput`。身份是文件内固定的信息，不靠路径字符串猜 UUID。`FetchVersionFileError` 把读取、解码和缺少身份形成各自的分支，外层另有对应包装。

谱系任务由 `FetchLineageFileOperator` 负责，读取指定对象并解成 `CollectionLineageFile`，输出直接包它的 `FetchLineageFileOutput(pub CollectionLineageFile)`。长度不等同于集合数量：同一集合可能多次出现，一个依赖只有源集合身份、源版本号和目标集合身份三字段，**没有单独的目标版本号字段**。这里的读法和普通任务都携带取消令牌，失败由 `TaskResult` 的通知回到编排器，而不是文件读取器自行推进流程。

### 谱系回执做什么：去重集合，批量拿定位再逐份读取

`Handler<TaskResult<FetchLineageFileOutput, …>>` 遍历 `output.0.dependencies`，逐条转 `CollectionUuid` 和 `i64`，压入 `version_dependencies`。它收集的不是“待删集合”，而是所有不在当前集合的源/目标 ID，放进 `HashSet<CollectionUuid>`。集合集合非空就为 `num_pending_tasks` 加一，包装一个 `GetVersionFilePathsOperator` 派发。那个算子调 `batch_get_collection_version_file_paths`，输出 `HashMap<CollectionUuid, String>`：这一步是目录定位，尚未读到对方的所有历史。

定位回执被处理器拿来逐条发 `FetchVersionFileOperator`，先用 `output.0.len()` 增加待收件数，再遍历 `output.0.values()`。`FetchVersionFileOutput` 的每个成功回执按 `collection_id` 插进 `version_files`，替换同名项后减一。若路径查询出错，处理路径调用 `terminate_with_result`，不继续用不完整的集合表拼图。若没有其他集合，`GetVersionFilePathsOperator` 可不派发，但不能忘记先减掉谱系本身的在途数。

<figure class="wiki-viz" data-viz="chroma-vgraph-flow" data-kind="cache-hierarchy" data-title="同一张图在目录、对象存储和编排进程里的位置"></figure>

### 拼图前如何归类：历史先判可读状态，谱系再补占位

`finish_if_no_pending_tasks` 仅在 `num_pending_tasks == 0` 时执行。遍历 `version_files`，对每个有 `version_history` 的条目读 `versions`，把 `version` 与 `VersionStatus::Alive { created_at }` 归入该集合的向量。时间来自 `created_at_secs` 的 `DateTime::from_timestamp(..., 0)`，不合法时含 `InvalidTimestamp` 的错误结束，不会用当前时间顶替。历史中没有的源版本，或缺少的目标 `0`，都会补为 `Deleted`。因此“谱系中出现，但当前集合文件里已经没有”有可能产出一个已删标记节点，而不是验证失败或者直接忽略那条依赖。

补齐以后每个集合向量按版本号升序排列，给每个版本加一个 `VersionGraphNode`；若前一个节点存在则从前一个到下一个加空权边。随后遍历 `version_dependencies`，按 `collection_id == source_collection_id && version == source_collection_version` 找到来源，按 `target_collection_id && version == 0` 找到目标，加源到目标的边。找不到会报 `ExpectedNodeNotFound`。因源和目标都基于有编号的节点，结构是分叉可汇聚的有向图，不是以集合名称为节点的图。

### 最后两道防线：连通性和返回契约

图至少得在当前集合与所有已列分叉之间连通。`petgraph::algo::connected_components(&graph)` 表达全图连通性；如果 `components != 1`，报 `InvariantViolation` 并附加实际分量数。它能拦住“部分版本没有和主线接上”，但它不是所有表读取、所有边指向、所有状态时间合法性的万能验证器；结果一并保留 `version_files` 与 `graph`。编排器完成时解出集合键用于后续软删判定，再保存整张图和版本表，并申请附加函数完成偏移任务。

### 图之后：三条消费路径，不等于本次一定做文件删除

GC 主流程拿到图后，在 `FetchMinAttachedFunctionCompletionOffsetOutput` 回来后构造 `ComputeVersionsToDeleteInput`，图被告知 cutoff、最小保留数、软删集合和受保护下界，判定 Alive 节点是否仍要保留。它还提供一个真实的路径消费示例：`handle_list_files_at_version_output` 在文件列表为空时从图谱查找首个入度为零的节点，用 `astar` 找路线，按之前读回的历史检查空文件防御条件。硬删集合时 `version_graph_to_collection_dependency_graph` 仅保留跨集合边，后续逆拓扑删除可防止仍有活下游时硬删父母。图构建模块自己没有在这个文件调用三种消费；它只构造、检查并交付。

## 数据结构长什么样

`ConstructVersionGraphOrchestrator` 自己保存 `context`、`result_channel`、`storage`、`sysdb`、`collection_id`、`version_file_path`、`lineage_file_path`、`database_name`、`version_dependencies: Vec<VersionDependency>`、`version_files: HashMap<CollectionUuid, Arc<CollectionVersionFile>>` 与 `num_pending_tasks: usize`。输入定位字符串用于第一个读取任务；依赖的源/目标集合 UUID 是流程后续定位的基础。`Arc` 在表里共享只读版本文件，`SysDb` 负责为外部流程维护集合目录与版本定位，编排器读回这些文件得到的版本号来构建节点；它不从历史数组位置推算原系统里分配过哪些版本号。

`VersionDependency` 是三字段的值：`source_collection_id`、`source_collection_version: i64`、`target_collection_id`。protobuf 的源版本为 `uint64`，编排期转成有符号版本号；类型不同的字段意味着读回上游时需意识到这个转换。`CollectionLineageFile` 只装有重复的依赖，非每个版本的全部资源。`VersionGraphNode` 有 `collection_id`、`version: i64`、`status: VersionStatus`；状态二选一：`Alive { created_at }` 或没有存储时间字段的 `Deleted`。节点记录的是身份与版本号，不直接持有文件数组；`CollectionVersionFile` 内 `version_history` 则嵌套版本列表及每个版本的段信息、可变封面与 `marked_for_deletion`。

`VersionGraph` 别名是 `petgraph::graph::DiGraph<VersionGraphNode, ()>`，边没有附带文件或时间权重。`ConstructVersionGraphResponse` 直接包含 `version_files` 与 `graph` 两字段；图里点一次查找就能拿身份与版本，表则能拿该版本的属性。`ConstructVersionGraphError` 区分 Channel、Result、Panic、Aborted、读取三类资源文件的储藏/解码/目录异常、UUID 解析、时间解析、缺节点和不变量。它继承 `ChromaError`，Aborted 保持中止分类，读取错误透传其 code，时间错归 `InvalidArgument`；未知目标或缺节点在源码里属于内部错。

### 图比版本历史少了一个维度

把单份集合历史看成一张以“版本号”为键的表，每项除了创建时间，还挂着段信息、可变状态以及版本文件名。编完图后，这张表被脱水成许多 `VersionGraphNode`；节点不携带段内文件清单。图的邻接关系另存，所以读一条历史里的版本文件时，需要以同集合对应节点为参照，而不是把文件属性拷进边权。后续判断文件归属，仍要回头查 `version_files`，查的动作由编排器提供，图本身没有平台存储句柄。返回中的两份数据都覆及所有查到的集合，但它们既不是两套拥独立写权限的数据，也不保证来自同一个原子快照。

### 图之外还有一张文件表，谁决定谁该删除？

`VersionGraph` 只保留版本的身体和血缘，不写块 UUID、存储前缀或向量数列。某个来源版本有两个分叉时，图中用两条出边表示继承；一边继续存活，不靠这两个箭头直接让每条边都加一文件引用。实际路径是要从 `segment_info` 及段压缩信息列出的资源，再汇入 `FilePathRefCountSet`。因而本图的真正作用是把待删版本、待留版本的集合和祖先关系摆在同一个对象里，并在不变量异常时退出。读图不要推导“祖先占用的文件，因此所有子孙都加一个数”；共享是由文件路径交集决定的，反过来，即使两个目标都把同一路径列为引用，只要源节点没有那个文件，也不能在图里凭空创造这项占用。

<figure class="wiki-viz" data-viz="chroma-vgraph-scale" data-kind="space-scale" data-title="版本图扩展时结构数的增长：节点、边和集合的查找对象"></figure>

## 怎么实现的

### 先历史后边：历史是节点事实，边是拓扑关系

源码先为每集合准备 `(version, VersionStatus)` 列表，之后实施编号排序并加邻边。利用编号排序让同链低版本到高版本多一条空权有向边；新加入的同集合版本不会凭空改变其他集合上的节点键。版本文件以集合标识作外层归属，后续的节点插入保留这份身份，过滤依赖看 `collection_id` 不是版本文本。对同一组版本出现重复编号的输入，`Vec<(i64, VersionStatus)>` 不会先据此去重，每个项都可以变成节点；图中同一集合可以有多次同号节点，所以把 `(集合, 版本号)` 当全局唯一键并非本构建器的显式承诺。下游在尊重无重复版本的前提上按版本排序、定位与保护，重复输入需要另行核实，而不是从图成功返戻就推断它已被规范化。

### 查路径的集合并不重复，少打的对象不等于多余状态

收集 `collection_ids_to_fetch_version_files` 时用 `HashSet`，一个集合出现在多次来源或目标，只需要目录分别给它一个当前版本文件路径。后续 `HashMap<CollectionUuid, Arc<CollectionVersionFile>>` 同样按集合键装一次完整版本历史，所以一个多代分叉不需要每个分叉坐标都重新保存一份 A 历史。拉回的历史中仍然可能已经带某个 Deleted 节点；历史表、动作标记与“本次查到了文件”是三回事。查询只找 `SysDb` 已知的当前定位，不能用它们来删除留存版本，也不把查到的路径数量当成图节点数量。

### 读路径并非锁住对象存储的一次全量快照

编排流程当时有两路启动，追加查询由谱系触发，各自在到达后新增计数。快速回来的结果能先入表，谱系回执有多个阶段，而计数请允许有在途列表回执与定位回执；每个处理器只扣属于自己的那一项。这个协议并不是把一个已经结束的回执重复计数。若看两种分叉版本文件返回的先后，`version_files` 按集合键覆盖，不能解释成同集合不同版本互相覆盖，因为文件本身已把版本历史聚合在一起。若 `GetVersionFilePathsOperator` 的输出为空而同路径已经查过，处理器对路径表逐项添加零个读取任务，再减自己的一个待办。`finish_if_no_pending_tasks` 也因 DB 的最多一次查询不是每依赖一项而不会提前完成。

### 无谱系、空列表和缺历史时的不同结果

若请求没有 `lineage_file_path`，第一版的 `version_files` 只有当前集合，结果只有当前集合的版本节点和相邻边。`history` 无条目或 `versions: []`，当前集合可对应空图；`connected_components` 对空图的值与有一个上游来源的分叉显然不同，因此成功返回不代表存在可删除的数据。源码对底层 `version_file.version_history` 用 `if let Some` 收集 Alive，缺字段不会由这里直接报 `Missing`，而缺可变信息是后面消费时的风险。防线是在返回两步之后有明确的不变量，不能把每个只有编号的记录当成有效可删资源。

### 跨集合的同一图不是文件所有权数据库

`version_graph_to_collection_dependency_graph` 遍历 `VersionGraph`；每条跨集合边从源集合到目标集合入一张 `DiGraphMap`，同集合相邻边在此过滤。这样硬删一套集合之前，可以对聚合后集合图做逆拓扑和可达性检查。边是图里的事实，不等于 A@k 与 B@k 一定有同一块文件。块或索引文件是否共享，取决于版本段列明的路径，文件引用集合要靠后续 `ListFilesAtVersionsOperator` 与 `FilePathRefCountSet`。把图当作用来跳过文件读取的索引不会达到本模块承诺；把传递共享写成未经验证的前提也不合源码。

## 一次操作里数据怎么变

取无意重复的示例：A 历史有 `[v0 Alive, v1 Alive]`，B 有 `[v0 Alive]`，C 有 `[v0 Alive, v1 Alive]`。当前请求给 A 的版本文件定位，谱系依赖 `(A,1)→B` 和 `(A,1)→C`；在该例每个版本文件里 `v0`、`v1` 为 Alive。派发阶段 `num_pending_tasks=2`；假定谱系先回，收集两个既不是 A 的邻接 ID，最后只发一件 `GetVersionFilePathsOperator`，待收件变 3。目录返回 B、C 两条路径，加 2，两个 `FetchVersionFileOperator` 推出；当各自的回执回来，`version_files` 成为 `{A,B,C}`，计数随之递减。先后顺序只改变哪一路先入表，不改变已到完成的资格。

零待办后按 A、B、C 的历史造出五节点：`A@0 Alive → A@1 Alive`，`B@0 Alive`，`C@0 Alive → C@1 Alive`。对两条依赖添加 A@1→B@0、A@1→C@0。五节点共六边，连通分量检查为 1。若修改场景成 A 的历史文件里已经找不到 A@1，那 A@1 转为 `Deleted` 占位，仍会给它连接源与目标；如果谱系引用的目标 B 的当前文件没有 B@0，才会补 B@0 为 Deleted。日志式增加版本不是此函数的工作：它只是读取和转化历史表中的版本状态。

若随后进入这种分叉下的下一轮处理，图也能用来发现还不能被移除的父母：流程将同集合的每条邻边跳过，只保留跨集合边。在上面这个例子里，从源集合到两个目标的对应边会保留；若恰有两个目标都可记为待硬删、而 A 本身已经软删且通过时间门槛，逆拓扑的次序会先处理目标再检查源。反之某个目标仍在服务，当前处理会依据每个集合、而不是依据旧版本号决定是否把 A 排除。图上版本号的删与留和集合是否硬删，在同一份表示中并存，因此实际观察 GC 的输出时要留意它讨论了哪一个对象。空文件检查若正在读 C@1，沿根到 C@1 路径会找有路径和无路径序列；判定图包含元素不只是画出来的箭头。硬删分叉父母时流程过滤掉所有同集合版本边，只余 A→B、A→C，用反向拓扑先 B 再 C 才轮到 A。若 B 的版本仍 Alive 且未列入待硬删，A 不能因为旧版本被判 Delete 就把父母移除。图所给的只是这个约束的坐标，具体文件是否消失还要看真正的文件回收阶段。

## 关键取舍

**先攒版本再统一检查。** `version_files` 与延迟发的任务保证拼图基于一致相关系列，而分叉的边和占位节点一起成形；代价是任一路读取崩溃都会让整轮失败，没有残缺结果可继续用。要恢复就重新构建并核对源文件。

**把边与属性分开持有。** 图适合排序、连通性、路径与跨集合推断；单独版本表适合查段和可变目录。权重全为单元 `()` 表示这类图关注拓扑，并不携带文件大小或时间距离。两种结构可以互相查询，但内存占用随总版本数增长，不能宣称只靠逐个集合分别判断就等价于全图根路径检查。

**未知信息先占位。** 谱系源和目标未见可读历史时插入 Deleted 节点，可以让一次已记录分叉仍接得上。它没有证明过去一定生成过 `{目标}@0` 以外的哪一版，也不替代资源审计；缺失到无法找到节点就返回错误，刻意不留一条悬边。

## 边界与常见误解

- **“lineage 决定所有引用”不准确。** lineage 是发现跨集合分叉和提供有向边的输入，各条本地链从版本文件历史构建，文件引用计数靠后续列出路径。`ComputeVersionsToDeleteOperator` 在图节点上按 Alive、年龄等选版本；软删集合在调用前已由 GC 主流程另行查询。
- **分叉边不指向任务已指定的目标版本。** protobuf 只有源 `source_collection_version`，目标得看 `target_collection_id`，代码用固定的 `version == 0` 找目标。不能从 正式定义的谱系消息 名补一个 `target_collection_version` 字段。
- **`connected_components == 1` 不表示无分叉。** 连通只看是否能走到，不要求单链。树形的分叉汇合连接仍然只为一个分量；版本号可重复跨集合，源码也不把无向连通性当成无环证明。
- **构建阶段不直接删文件也不刷向量。** 读取版本的历史、生成节点和边不调用索引构建和存储删除。给 GC 的返回值是一份表与图，删哪版、删哪些零引用文件是另外几个算子的事。
- **大集合不是按对象字节缓存。** 此实现只保留必要的历史元数据与图，没有按 RAM 预算淘汰或让版本图替代对象存储的机制。对象的序列化字节数与图的中文/类型数据结构占用不能直接画成同一个刻度。

## 源码落点

- `rust/garbage_collector/src/construct_version_graph_orchestrator.rs`：`initial_tasks`（171–205 行）、`finish_if_no_pending_tasks`（217–365 行）、三个 `Handler`（369–532 行）与含分叉的 `test_graph_with_lineage`。
- `rust/garbage_collector/src/operators/fetch_lineage_file.rs`、`fetch_version_file.rs`、`get_version_file_paths.rs`：三个读取端，分别得到谱系、版本文件及其目录定位。
- `rust/garbage_collector/src/types.rs`：`VersionStatus`、`VersionGraphNode`、`VersionGraph` 与集合依赖投影。
- `idl/chromadb/proto/coordinator.proto`：`CollectionVersionFile`、`CollectionVersionHistory`、`CollectionLineageFile`、`CollectionVersionDependency` 的字段定义。

## 参考

- [ConstructVersionGraphOrchestrator 实现](https://github.com/chroma-core/chroma/blob/main/rust/garbage_collector/src/construct_version_graph_orchestrator.rs)
- [Chroma 的版本与谱系消息定义](https://github.com/chroma-core/chroma/blob/main/idl/chromadb/proto/coordinator.proto)

## 与主核 / AI 的关系

向量数据会被反复合拢与分叉，存储能删掉的旧文件由仍存活的历史共同决定。这张图把集合间继承和版本先后变成可遍历的基础设施，帮助 GC 不将别的集合仍在使用的路径误判为独占。它不执行语义检索，也不提供向量的距离；AI 应用关心的数据结构仍是相近向量和更新后的召回，而本篇是支持这些数据长期安全回收的目录与拓扑层。

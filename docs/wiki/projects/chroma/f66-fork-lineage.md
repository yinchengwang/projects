---
project: chroma
feature: fork-lineage
title: Fork 与版本谱系 lineage：分叉不复制数据，删除沿谱系判引用
page_type: feature
schema_version: 2
refs:
  - path: rust/segment/src/version_file.rs
    symbols: [VersionFileManager, VersionFileType, fetch, upload, suffix]
  - path: idl/chromadb/proto/coordinator.proto
    symbols: [CollectionLineageFile, CollectionVersionDependency, source_collection_id, source_collection_version, target_collection_id]
  - path: go/pkg/sysdb/coordinator/table_catalog.go
    symbols: [ForkCollection, getLineageFile, hardDeleteCollection, softDeleteCollection]
  - path: go/pkg/sysdb/metastore/s3/impl.go
    symbols: [GetLineageFile, PutLineageFile, GetLineageFilePath]
  - path: rust/frontend/src/impls/service_based_frontend.rs
    symbols: [retryable_fork, fork_collection, fork_logs]
  - path: rust/garbage_collector/src/garbage_collector_orchestrator_v2.rs
    symbols: [handle_delete_versions_output]
  - path: rust/garbage_collector/src/construct_version_graph_orchestrator.rs
    symbols: [ConstructVersionGraphOrchestrator, version_dependencies]
---

# Fork 与版本谱系 lineage：分叉不复制数据，删除沿谱系判引用

## 先讲个场景

一个集合已经积了三十个版本、几千个段文件。产品要给它做一次实验性改造，希望新集合拥有和原集合完全一样的起点，但此后的写入互不影响。最朴素的做法是把所有段文件复制一份再用新 UUID 注册——代价是对象存储里立刻多出几倍字节，而且复制期间的写入要停下来。Chroma 的 fork 走的是另一条路：新集合拿到自己的 UUID，但它的段 `FilePaths` 直接沿用源集合的那一份，日志从源集合复制一段位点区间；两份集合从同一份不可变文件起步，此后各自追加，谁也不改对方的文件。

这就带出一个生命周期问题：当其中一个集合被删时，那些共享的文件能不能回收？如果只看"这个集合的版本文件引用了哪些路径"，删掉一个集合就会把兄弟集合仍在读的文件一起回收。所以 Chroma 把分叉关系单独记在一份 `CollectionLineageFile` 里：每条 `CollectionVersionDependency` 写清"哪个目标集合从哪个源集合的第几版分叉出来"。删除判定沿这张谱系往下看——只要下游还有存活的分叉集合，源集合就不能硬删；GC 还会把谱系边变成版本图上的跨集合依赖，先按拓扑序删子再删父。

这一页讲的是这条链：fork 时日志位点怎样复制、目录怎样建出新集合却共享文件路径、谱系文件怎样被追加和改写、删除与 GC 怎样沿谱系判引用。要特别澄清一点：所谓"父版本指针"并不在版本文件里——`CollectionVersionFile` 没有 parent 字段，跨集合的方向信息全部落在独立的 lineage 文件里。

## 一句话职责

Fork 用 `ForkCollection` 在目录里建一个共享源集合段文件路径的新集合，用 `CollectionLineageFile` 的 `CollectionVersionDependency` 记录"谁从谁的第几版分叉"；删除与 GC 沿这条谱系判断下游是否还活着，从而避免回收兄弟集合仍在引用的文件。

## 机制是什么

### fork 分两步：先复制日志，再建目录

Rust frontend 的 `retryable_fork` 把分叉拆成两个远端调用。它先在 `CollectionUuid::new()` 生成目标 UUID，然后从缓存取源集合拿 CMEK，调 `log_client.fork_logs` 把源集合的日志复制到目标 UUID 名下，拿回 `compaction_offset` 与 `enumeration_offset` 两个位点；随后才调 `sysdb_client.fork_collection`，把这两个位点连同源/目标身份交给目录服务建集合。这个顺序很关键：日志先就位，目录再登记，避免目录已经能看到新集合但日志还没复制完的空窗。整个 `fork_collection` 用退避策略重试 `FailedPrecondition` 与 `Unknown`——前者正是位点竞态时目录给出的拒绝。

### 目录里：新 UUID、新段 ID，旧文件路径

Go 侧的 `ForkCollection` 在事务里完成目录变更。它先解析出 root collection：如果源集合已有 `RootCollectionId` 就用它，否则源集合自己就是根；随后按"先集合、后根集合"的固定顺序加锁，避免与硬删除路径死锁。它从源集合取配置、schema、维度、metadata、log position 与统计值，创建新集合行，并把 `RootCollectionId` 指向根。段的处理最能体现"不复制数据"：每个源段都生成一个 `newSegmentID`，但 `FilePaths` 直接复用源段的那一份，同时把这些路径注册进新段的 flush 记录。于是两个集合的段身份不同，却指向同一批不可变文件。

`ForkCollection` 还会校验位点一致性：源集合当前的 `LogPosition` 必须落在分叉时拿到的 compaction offset 与 enumeration offset 之间，否则报 `ErrCollectionLogPositionStale`。这条校验堵的是删除线段注释里描述的竞态：fork 日志之后源集合又写了数据并完成 compaction，如果目录仍按旧位点登记，新集合的下一次追加会从错误位置开始，数据会丢。

### 谱系文件：一条依赖边一个分叉

分叉关系写进 root 集合的 lineage 文件。`getLineageFile` 在路径为空时返回一个空依赖列表，否则从 S3 取回 protobuf 并反序列化。`ForkCollection` 追加一条 `CollectionVersionDependency`：`SourceCollectionId` 是源集合，`SourceCollectionVersion` 是源集合当时的版本，`TargetCollectionId` 是新集合。追加前有防御性上限 `len(dependencies) > 1000000` 报 `ErrCollectionTooManyFork`。写回时生成一个 UUIDv7 文件名，经 `PutLineageFile` 以新对象上传，再把 root 集合的 `LineageFileName` 用 `UpdateCollectionLineageFilePath` 指过去——谱系文件本身也是不可变的，每次变更写一个新对象。

<figure class="wiki-viz" data-viz="chroma-fork-timeline" data-kind="timeline-gantt" data-title="fork 日志复制、目录建集合与谱系追加的时间重叠"></figure>

### 删除判定：按谱系拦住"还有下游"的源集合

硬删除路径 `hardDeleteCollection` 有一个专门的分支：如果被删集合是分叉出来的，就找到它的 root collection，取出 lineage 文件并遍历依赖。若发现任何依赖的 `SourceCollectionId` 等于待删集合，直接报 `cannot delete a collection that is still listed as a source of another collection`——因为删掉它会在谱系图上留下断边。否则把 `TargetCollectionId` 等于待删集合的依赖删掉，写回一份新的 lineage 文件，再删除集合行、metadata 与段。注意它只移除"以被删集合为目标"的边，保留它作为源的边以外的一切——这条不对称正是"子可以删、父不能在有子时删"的落地。

GC v2 走得更远。`handle_delete_versions_output` 在所有版本删除任务完成后，把版本图转成集合依赖图并拓扑排序，然后按逆序（子在前、父在后）处理软删除集合。对每个候选，它用 Dijkstra 遍历所有后代，只有所有子集合也都已软删除，才把它放进硬删除列表。源码注释写得很直白：只要下游还有存活的 fork，就不能硬删，否则谱系图会断。这比目录层"源集合不能直接删"更严格——它连删除顺序都管了。

### GC 把 lineage 变成图上的跨集合边

`ConstructVersionGraphOrchestrator` 同时取版本文件与（若存在）lineage 文件。它先为每个 `(collection_id, version)` 建 `VersionGraphNode`，再按集合内版本号连边；随后把每条 lineage dependency 变成一条跨集合边：源端是 `(source_collection_id, source_collection_version)`，目标端是 `(target_collection_id, 0)`。如果 lineage 提到的源版本在版本文件里已经不存在，就补一个 `VersionStatus::Deleted` 节点——"已被物理删掉的版本仍被下游引用"这件事因此是图上可见的，不会被静默忽略。f29 讲过这套引用计数如何算出无人引用的文件；这里补的是它跨集合的那一半输入。

<figure class="wiki-viz" data-viz="chroma-fork-space" data-kind="space-scale" data-title="fork 前后版本文件与段文件的空间占用对比"></figure>

### 谁持有什么：共享与独占的边界

把所有权摊开看：版本文件按集合各自一份，记录各自每版由哪些文件构成；lineage 文件由 root 集合持有，记录所有分叉边；段文件路径在 fork 时共享，此后各集合 compaction 会产生各自的新文件。日志位点区间各自一份，源集合继续往后写，新集合从复制来的位点继续。CMEK 从源集合的 schema 复制到 forked log。这四个层次里只有"段文件路径"是真正按引用共享的重资产，其余都是轻量元数据——这正是 fork 能在秒级完成、不产生数据复制的原因。

<figure class="wiki-viz" data-viz="chroma-fork-cache" data-kind="cache-hierarchy" data-title="fork 涉及的元数据和文件在缓存与存储层级间的位置"></figure>

## 数据结构长什么样

### CollectionLineageFile 与 CollectionVersionDependency

`coordinator.proto` 里 `CollectionLineageFile` 只有一个字段：`repeated CollectionVersionDependency dependencies`。每条依赖三个字段：`string source_collection_id`（被分叉的源集合）、`uint64 source_collection_version`（源集合第几版）、`string target_collection_id`（分叉出来的新集合）。注意方向：source 是父，target 是子；lineage 里没有"父版本指针"这种字段，版本之间的先后由版本文件里的有序数组隐式表达，把两件事分开记正是设计的关键。

### CollectionVersionFile：fork 的"起点账本"

fork 时登记的 `source_collection_version` 指向源集合的某一个版本，而这个版本的实际内容由源集合的 `CollectionVersionFile` 定义。该文件由 `collection_info_immutable`（tenant/database/集合名/维度/创建时间，创建时冻结、改名不更新）与 `version_history.versions` 组成。每条 `CollectionVersionInfo` 带 `version`、`segment_info`（其下 `FlushSegmentCompactionInfo.segment_id` 与按文件类型分组的 `file_paths`）、`created_at_secs`、`version_change_reason`（当前只有 `VERSION_CHANGE_REASON_DATA_COMPACTION` 一个取值）、`version_file_name` 与 `marked_for_deletion`。`VersionFileType` 的三种后缀 `flush`/`gc_mark`/`gc_delete` 写进文件名，路径由 `VersionFileManager` 生成。这份文件与 lineage 的分工是：前者回答"某集合某版由哪些文件构成"，后者回答"哪个集合从哪个源的哪一版分叉出来"。GC 把两者拼起来，才知道一条共享文件路径被多少集合的多少版本引用。

### Collection 上的两个路径字段

`rust/types/src/collection.rs` 里 `Collection` 带 `version_file_path: Option<String>` 与 `lineage_file_path: Option<String>`。只有 root 集合（发生过 fork 的源集合或其根）才有 lineage 路径；普通集合为 None。`CollectionToGcInfo` 也带一个 `optional string lineage_file_path`，供 GC 找到谱系文件。`ForkCollection` 创建的新集合继承 `RootCollectionId`，因此它虽然自己没有 lineage 文件，也能沿 root 找到整棵谱系。`go/pkg/sysdb/metastore/s3/impl.go` 里 `GetLineageFilePath` 按 `tenant/{tenant}/database/{db}/collection/{root}/{filename}` 的规则拼出对象键，`GetLineageFile` 取回字节后 `proto.Unmarshal` 成 `CollectionLineageFile`，`PutLineageFile` 反向序列化并上传，日志里带上 `numForks = len(dependencies)`——这个计数就是谱系当前的分叉条数。

### ForkCollectionRequest 与两个位点

`ForkCollectionRequest` 携带 tenant、database、源集合 ID 与目标名字。`fork_logs` 返回的不是单个位点，而是一对：`compaction_offset` 与 `enumeration_offset`。目录侧 `ForkCollection` 用这两个值做一致性校验，并要求源集合当前 `LogPosition` 落在两者之间；创建的新集合 `LogPosition` 直接沿用源集合的值。理解这两个位点，才能理解为什么 fork 不需要重灌数据：新集合的日志从复制来的区间继续，未压缩段文件则共享源集合的那一份，两者合起来正好构成一个完整的起点快照。`ForkCollectionPayload` 在 HTTP 侧只带目标名字，源集合 ID 与身份来自路径，因此目标 UUID 完全由前端生成，不在重试单元外复用——这正是 f10 已讲过的"目标 UUID 在重试单元外生成"的纪律。

### 版本文件不含父指针

`CollectionVersionFile` 由 `collection_info_immutable` 与 `version_history` 两块构成，后者是 `repeated CollectionVersionInfo versions`。每个版本记 version、segment_info、created_at_secs 等，但没有 parent 字段。fork 时的"起点版本"只出现在 lineage 依赖的 `source_collection_version` 里。把这条事实记牢，就不会在讲 fork 时编出一个不存在的 parent_version。

## 怎么实现的

### 一次 fork 的调用顺序

前端 `fork_collection` 包一层重试，真正工作在 `retryable_fork`：生成目标 UUID → 取源集合 CMEK → `fork_logs` 复制日志区间 → `sysdb_client.fork_collection` 建目录 → 目录里校验位点、建集合与段、追加 lineage 边 → 更新目录缓存 → 提交 `CollectionFork` 计量事件。每个阶段失败都由退避策略按错误码决定重试或放弃。

### 目录事务里的锁顺序

`ForkCollection` 与 `hardDeleteCollection` 共用一条纪律：先锁集合、再锁它的根集合，两处注释都写明顺序必须完全一致，否则死锁。这是分布式目录里最容易被忽略的细节——单看一处代码不会发现约束，只有两处对照才看得出。

### 段路径的复用方式

新段拿到 `newSegmentID`，但 `FilePaths` 与源段相同，并额外注册一份 flush 记录。这样两个集合在目录层是独立的段实体，在存储层指向同一批不可变文件；任何一方的 compaction 只写新文件，不会覆盖共享文件。

### lineage 的不可变更新

每次 fork 或删除都读旧 lineage，生成一个 UUIDv7 文件名，上传为新 S3 对象，再用 `UpdateCollectionLineageFilePath` 把 root 集合的指针原子地挪过去。这个模式与版本文件一致：文件一旦写下就不改，变更靠新对象加指针移动完成。

### 删除时的引用检查

目录层检查"待删集合是否还是别人的 source"，是就拒绝。GC 层再做一次拓扑排序与后代遍历，只有所有后代都已软删除才允许硬删，且按逆拓扑序先子后父。两层检查覆盖同步删除与后台回收两条路径。

### 图上补Deleted节点

lineage 提到的源版本若已从版本文件里消失，`ConstructVersionGraphOrchestrator` 补一个 `VersionStatus::Deleted` 节点。这让"引用了一个已被回收的版本"成为图上可见的状态，而不是被当作脏数据丢掉。

## 一次操作里数据怎么变

设源集合 S 处于版本 7，有 12 个段文件路径。调用 fork 后：日志服务为目标 T 复制出一段 [200, 300] 的位点区间；目录建出集合 T（指向 root=S），12 个新段 ID 各自沿用 S 的 12 条文件路径；root 的 lineage 文件从空列表变成一条 `(source=S, version=7, target=T)`。此刻 S 与 T 的查询都能看到同一份初始数据，但后续写入互不干扰。

若随后 fork T 得到 U，root 仍是 S，lineage 变成两条边：`(S,7,T)` 与 `(T,?,U)`。现在删除 T：目录层硬删除路径发现 T 是 U 的 source，直接报 `cannot delete a collection that is still listed as a source of another collection`；软删除则可以通过，只是把 T 标记为已删除但仍留在谱系里。删除 U 成功，lineage 移除以 U 为 target 的边；待 U 的版本也被 GC 回收后，T 才进入可硬删列表。GC 侧此时还会把版本图转成集合依赖图并拓扑排序，只有 T 的所有后代都已软删除才真正硬删，且顺序是先子后父。整个过程中 S 的段文件路径始终没有被复制，也没有因为 T/U 的删除而被误回收。

再看一个失败分支：fork 日志已经复制到 [200,300]，但在目录事务提交前，源集合 S 又写了一批数据并完成 compaction，`LogPosition` 推进到 400。此时目录侧 `ForkCollection` 校验发现 `SourceCollectionLogEnumerationOffset(300) < latestSourceCompactionOffset(400)`，报 `ErrCollectionLogPositionStale`，事务回滚，不会建出那个"日志缺了一段"的新集合。前端 `fork_collection` 把这个 `FailedPrecondition` 当作可重试错误，退避后从头再 fork 一次日志——这正是"日志先、目录后"两步顺序配合重试策略兜住竞态的完整闭环。

最后看一次跨多代的删除：S→T→U 三代都在，U 先被硬删，lineage 只移除 `(T,?,U)` 这一条边，`(S,7,T)` 保留。随后对 T 做 GC：版本图里 T 的版本节点通过跨集合边连到 S 的第 7 版，迭代拓扑序把 T 排在 S 之前；如果 T 的所有版本都已软删除而 S 还活着，T 被硬删，S 段文件继续被 S 自己引用，不会被回收。反过来若 S 先被请求硬删，即便它的版本都过期，只要 T 仍存活，目录层就会拒绝——这条不对称保证了谱系树永远没有断边。

## 关键取舍

**共享文件路径而非复制**：fork 秒级完成、零数据拷贝，代价是删除判定必须沿谱系做引用检查，不能按单集合独立回收。

**lineage 与版本文件分离**：版本文件管"每版由哪些文件构成"，lineage 管"谁从谁分叉"，职责单一；代价是 GC 要把两份文件拼成一张图。

**不可变文件 + 指针移动**：lineage 每次变更写新对象，避免并发读写撕裂；代价是 S3 上会累积历史 lineage 对象。

**目录层与 GC 层双重删除检查**：目录挡住同步硬删，GC 管后台回收顺序，覆盖两条路径；代价是两处都要维护锁顺序与拓扑规则。

## 边界与常见误解

- **误解：版本文件里有 parent_version 字段。** 没有。跨集合方向信息只在 lineage 的 `CollectionVersionDependency` 里。
- **误解：fork 会复制段文件。** 新段 ID 沿用源段 `FilePaths`，共享的是同一批不可变文件。
- **误解：任何集合都能被硬删。** 只要它还是别人的 source，目录直接拒绝；GC 还要求所有后代都已软删除。
- **误解：lineage 是原地改写的。** 每次变更生成一个 UUIDv7 新对象，root 集合的指针原子移动。
- **误解：fork 后的新集合有自己的 lineage 文件。** 它继承 root 集合；lineage 文件挂在 root 上，普通集合的 `lineage_file_path` 为 None。
- **误解：Spanner 形态也有 lineage 文件。** `rust-sysdb/src/spanner.rs` 明确没有该列，`lineage_file_path` 返回 None；谱系能力依赖支持该字段的目录后端。
- **误解：fork 出的新集合一开始有自己的段数据。** 它只是复用源集合的不可变文件路径；此后各自的 compaction 才产生各自的新文件，因此"删一个集合不会删掉另一个的数据"靠的是共享文件 + 谱系引用检查，而不是各存一份。
- **误解：只要软删除就能清掉谱系边。** 硬删除路径才会改写 lineage 并移除以被删集合为 target 的依赖；软删除只标记集合状态，GC 还要等所有后代都软删除后才按逆拓扑序硬删。

## 源码落点

| 关心什么 | 去哪看 |
|---|---|
| 版本文件读写与路径生成 | `rust/segment/src/version_file.rs` 的 `VersionFileManager` |
| 谱系 protobuf 结构 | `idl/chromadb/proto/coordinator.proto` 的 `CollectionLineageFile` |
| 目录侧 fork 与删除 | `go/pkg/sysdb/coordinator/table_catalog.go` 的 `ForkCollection` / `hardDeleteCollection` |
| lineage 对象的 S3 读写 | `go/pkg/sysdb/metastore/s3/impl.go` 的 `GetLineageFile` / `PutLineageFile` |
| 前端 fork 两步调用 | `rust/frontend/src/impls/service_based_frontend.rs` 的 `retryable_fork` |
| GC 的删除顺序 | `rust/garbage_collector/src/garbage_collector_orchestrator_v2.rs` 的 `handle_delete_versions_output` |

## 参考

- [Chroma GitHub 仓库](https://github.com/chroma-core/chroma)
- [Chroma 文档：集合与分叉](https://docs.trychroma.com/docs/collections/collections)
- [Chroma coordinator.proto 定义](https://github.com/chroma-core/chroma/blob/main/idl/chromadb/proto/coordinator.proto)

## 与主核 / AI 的关系

Fork 让 RAG 应用能对一个成熟集合做无损分支：保留全部索引与向量文件作为起点，在新分支上试不同的元数据策略或切分参数，而源集合继续服务线上查询。谱系文件保证分支不会因源集合的清理而被误删数据——这对"实验分支长期留存、主集合持续迭代"的场景尤其重要。理解"共享的是不可变文件、独立的是位点与版本账本"，就能判断什么时候用 fork 省空间、什么时候该直接建新集合灌数据。

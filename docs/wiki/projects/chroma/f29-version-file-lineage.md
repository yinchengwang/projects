---
project: chroma
feature: version-file-lineage
title: VersionFile 版本文件与谱系：每个版本记下它由哪些文件构成
page_type: feature
schema_version: 2
refs:
  - path: rust/segment/src/version_file.rs
    symbols: [VersionFileManager, VersionFileType, fetch, upload, generate_file_path, validate, suffix]
  - path: idl/chromadb/proto/coordinator.proto
    symbols: [CollectionVersionFile, CollectionInfoImmutable, CollectionVersionHistory, CollectionVersionInfo, CollectionSegmentInfo, FlushSegmentCompactionInfo, CollectionLineageFile, CollectionVersionDependency]
  - path: rust/garbage_collector/src/operators/compute_versions_to_delete.rs
    symbols: [ComputeVersionsToDeleteOperator, ComputeVersionsToDeleteInput, ComputeVersionsToDeleteOutput, marked_for_deletion, oldest_version_to_keep]
  - path: rust/garbage_collector/src/operators/list_files_at_version.rs
    symbols: [ListFilesAtVersionsOperator, ListFilesAtVersionInput, ListFilesAtVersionOutput, FilePathSet, VersionNotFound]
  - path: rust/garbage_collector/src/operators/compute_unused_files.rs
    symbols: [ComputeUnusedFilesOperator, compute_unused_between_successive_versions, compute_unused_files, VersionFileMissingContent]
  - path: rust/garbage_collector/src/construct_version_graph_orchestrator.rs
    symbols: [ConstructVersionGraphOrchestrator, version_dependencies, VersionGraphNode, VersionStatus]
  - path: rust/garbage_collector/src/types.rs
    symbols: [VersionGraph, VersionGraphNode, VersionStatus, FilePathRefCountSet, version_graph_to_collection_dependency_graph]
---

# VersionFile 版本文件与谱系：每个版本记下它由哪些文件构成

## 先讲个场景

一个集合被反复 compact，仓库里堆了一堆 HNSW 段文件、稀疏索引块和布隆过滤器文件。运维把 GC 的保留窗口从「保留最近 5 个版本」放宽到「保留最近 3 个」，期望删掉两个老版本、省下一批对象存储费用。问题是：这「两个老版本」到底占用了哪些文件？某个 blockfile 的两千个块，是否同时被一个保留版本引用着？如果这时又有一个 fork 出来的子集合在读源集合第 7 版的文件，直接按「最老版本_paths - 次老版本_paths」做差集删，会不会把子集合正在用的文件删掉？

Chroma 的回答不在「扫一遍对象存储看谁还在」，而在每个版本写一份 `CollectionVersionFile`：它是一份 protobuf，含两块内容——创建时冻结的 `CollectionInfoImmutable`，以及一条 `CollectionVersionHistory`，后者按版本升序记录每个版本的 `segment_compaction_info`（每个段的 `file_paths` 映射）。要删除旧版本时，GC 先把每个版本列出的文件展开成 `FilePathSet`，再按引用计数累加上去：出现次数降为 0 的路径才是可回收的。分叉集合的关系另由 `CollectionLineageFile` 记录，把「谁从谁的第几版分叉出来」变成谱系边，避免误删下游仍在依赖的文件。

这一页讲的是这套账本长什么样、谁来写、谁来校验，以及「删除旧版本能准确算出哪些文件已无人引用」这个能力到底建立在哪些字段上。注意一个容易被清单带着走的事实：`CollectionVersionFile` 里**没有**一个叫「父版本」的字段。版本之间的先后关系是靠 `versions` 数组的顺序和连续版本号隐式表达的，跨集合的分叉谱系则放在独立的 `CollectionLineageFile` 里。把这两件事分开记，正是这套设计的关键。

## 一句话职责

`VersionFileManager` 是版本文件的读写门面：它用 `fetch` 从 `collection.version_file_path` 取回并解码 `CollectionVersionFile`，用 `upload` 编码后写回存储，用 `generate_file_path` 按 `tenant/{tenant}/database/{db}/collection/{id}/versionfiles/{version:06d}_{uuid}_{suffix}` 生成路径，用 `validate` 校验集合 ID、版本号与段文件列表的自洽性。版本文件本身是一份「按版本列出构成文件」的清单——GC 用它做引用计数，fork 谱系用独立的 `CollectionLineageFile` 里的 `CollectionVersionDependency` 表达。

## 机制是什么

### 两份 protobuf，职责分开

`coordinator.proto` 里，`CollectionVersionFile` 只有两个字段：`collection_info_immutable`（字段号 1）和 `version_history`（字段号 2）。前者是创建时冻结的元数据：tenant_id、database_id、database_name、is_deleted、dimension、collection_id、collection_name、collection_creation_secs。注意注释明说 database_name 与 collection_name 是「创建时的名字」，改名后不更新——这份文件追求的是可追溯，不是当前态。

`CollectionVersionHistory` 里是一个 `repeated CollectionVersionInfo versions`。每个 `CollectionVersionInfo` 含 version、segment_info、collection_info_mutable、created_at_secs、version_change_reason、version_file_name、marked_for_deletion。注释里有一条硬约束：「Currently, new versions are ONLY created by data compaction」——截至这份代码，版本变更的唯一来源是 compaction，`VersionChangeReason` 枚举也只有 `VERSION_CHANGE_REASON_DATA_COMPACTION = 0` 一个取值。所谓「回滚」因此不是随时给任意写操作打快照，而是回到某次压缩留下的那个版本。

`segment_info` 是 `CollectionSegmentInfo`，里面是 `repeated FlushSegmentCompactionInfo segment_compaction_info`。每条 `FlushSegmentCompactionInfo` 有 `segment_id` 和一个 `map<string, FilePaths> file_paths`，键是文件类型（例如 `hnsw_index`、`sparse_index`、`bloom_filter`、量化 SPANN 的质心文件类型），值是路径列表。这张映射就是「这个版本由哪些文件构成」的权威答案。

### 版本间的关系：有序数组加连续版本号，没有 parent 字段

`versions` 是一个数组，GC 在 `compute_versions_to_delete` 里从后往前遍历它找「最老必须保留的版本」——也就是说「谁在谁之后」靠数组顺序，`version` 字段提供数值大小。代码里找不到父版本字段（无论叫 parent_version 还是 previous_version）；把「父版本」写进版本文件是不符合源码的。真正带方向、带来源版本的依赖边在 `CollectionLineageFile`：它的每条 `CollectionVersionDependency` 含 `source_collection_id`（被分叉的源集合）、`source_collection_version`（源集合的第几版）、`target_collection_id`（分叉出来的新集合）。

这两份文件被 GC 分开消费：`ConstructVersionGraphOrchestrator` 先从所有版本文件里给每个 `(collection_id, version)` 建一个 `VersionGraphNode`，再按集合内版本号排序连边；随后把 lineage 里的每条 dependency 变成一条跨集合边——源端是 `(source_collection_id, source_collection_version)`，目标端是 `(target_collection_id, 0)`。如果 lineage 提到某个源版本在版本文件里已经不存在，就补一个 `VersionStatus::Deleted` 节点。这一步让「一个已经被物理删掉的版本仍被下游引用」这件事在图上是可见的，而不是被悄悄忽略。

### 写路径：谁生成路径、谁校验

`VersionFileType` 是个三值枚举，`suffix()` 分别返回 `flush`、`gc_mark`、`gc_delete`。`generate_file_path` 把 version_id 格式化成 6 位十进制，再拼一个随机 UUID 和后缀。所以文件名本身编码了三件事：版本号、这次写是谁触发的（compaction / GC 标记 / GC 删除）、以及一个全局唯一串。`fetch` 从 `collection.version_file_path` 读字节、`CollectionVersionFile::decode` 解码，然后立刻 `validate`：集合 ID 必须匹配，database_name 非空时必须匹配，version_history 必须存在且最后一个版本的 version 等于期望版本。

`validate` 里有一个容易被当成 bug 的细节：它用 `seen_paths` 检查「从第二个版本开始，每个版本都要有 segment_info 与 file_paths」，但 `file_paths` 只在「曾经见过非空」之后才要求非空。也就是说最早的版本允许空文件列表——这符合「版本 0 还没 compact 过」的实际情形。另一个细节是 database_name 为空时**跳过**校验，源码注释写明「Versionfiles seem to avoid populating its database_name field」。

### 读路径：引用计数如何得出「无人引用」

GC v2 在 `GarbageCollectorOrchestrator` 里维护一个 `file_ref_counts: FilePathRefCountSet`。流程大致是：

1. `ComputeVersionsToDeleteOperator` 两遍扫描版本历史。第一遍从后往前数出 `min_versions_to_keep` 个「唯一版本」，记下 `oldest_version_to_keep`；第二遍把版本号低于它、且 `created_at_secs` 早于 cutoff、且 version 不为 0 的版本标记为 `marked_for_deletion`。
2. 对「要保留的版本」和「要删的版本」分别调用 `ListFilesAtVersionsOperator`，把每个版本的 `segment_compaction_info.file_paths` 展开成 `FilePathSet`。`list_files_at_version.rs` 对不同类型分开处理：`hnsw_index` 路径借 `Segment::extract_prefix_and_id` 拿出前缀与 UUID，再对 `FILES` 里每个 HNSW 文件用 `HnswIndexProvider::format_key` 展开成多个 S3 key；量化 SPANN 质心用 `USearchIndex::format_storage_key`；`USER_ID_BLOOM_FILTER` 是单个扁平文件直接收下；其余当稀疏索引，借 `RootManager::get_all_block_ids` 展开成块列表。`buffer_unordered(100)` 限制了并发展开数。
3. 每个版本的 `FilePathSet` 用 `FilePathRefCountSet::from_set(..., 1)` 或 `(..., 0)` 累加——保留版本给计数 1，待删版本给计数 0，然后 `merge`。`as_set(0)` 只留下计数为 0 的路径，即「只被待删版本引用、没有任何保留版本引用」的文件。
4. 对相邻两个版本，`ComputeUnusedFilesOperator::compute_unused_between_successive_versions` 还会按文件类型做差集：HNSW 与量化 SPANN 文件从旧版本一侧直接展开成待回收 key（新版本会换新的索引 UUID），布隆过滤器文件旧版直接算 unused，普通稀疏索引文件则真的做集合差。

`FilePathRefCountSet` 把路径分成 `blocks`（prefix -> block_uuid -> count）与 `other`（普通路径 -> count）两张表，是为了让稀疏索引的块也能按 (prefix, block_id) 粒度计数，而不是只看整条路径字符串。这就是「删除旧版本时能准确算出哪些文件已无人引用」的实际算法：不是比对一个 parent 指针，而是把所有版本的构成文件都摊平、按版本存活状态加权计数。

### 谱系与回滚

`CollectionLineageFile` 不记录文件内容，只记录分叉边。GC 把版本图转成 `version_graph_to_collection_dependency_graph` 后做拓扑排序；源码注释明确：只要下游还有分叉集合存活，就不能硬删源集合——因为那会在谱系图上留下断边。这里的「回滚」能力同样来自版本文件：`version_to_restore` 指定的版本在版本历史里能找到，它的 `segment_info` 列出了该版本的全部构成文件，所以可以把集合指向那一版的文件集合。回滚不需要复制数据，只需要重新指向一组已经存在（或已被 GC 判定为仍被保留版本引用）的文件。

<figure class="wiki-viz" data-viz="chroma-vf-lineage-graph" data-kind="graph-relate" data-title="版本文件、版本图与分叉谱系：谁指向谁"></figure>

## 数据结构长什么样

### `CollectionVersionFile` 的字段表

| 字段 | proto 字段号 | 类型 | 作用 |
|---|---|---|---|
| `collection_info_immutable` | 1 | `CollectionInfoImmutable` | 创建时冻结的身份与维度信息 |
| `version_history` | 2 | `CollectionVersionHistory` | 按版本升序的 `versions` 数组 |

`CollectionInfoImmutable` 的 8 个字段：`tenant_id`、`database_id`、`database_name`、`is_deleted`、`dimension`、`collection_id`、`collection_name`、`collection_creation_secs`。其中 `database_name` 与 `collection_name` 带「创建时快照、改名不更新」的注释——这让版本文件在集合改名后仍能被追溯。

`CollectionVersionInfo` 的 7 个字段：`version`（i64）、`segment_info`、`collection_info_mutable`、`created_at_secs`、`version_change_reason`、`version_file_name`、`marked_for_deletion`。`collection_info_mutable` 里有 `current_log_position`、`current_collection_version`、`updated_at_secs`、`last_compaction_time_secs`、`dimension`，是对「这一版当时的可变状态」的快照。注意 proto 注释：两次 compaction 之间对这部分信息的多次更新不会体现在版本历史里。

### 文件类型到实际 S3 key 的展开规则

`FlushSegmentCompactionInfo.file_paths` 的键是文件类型字符串，值是一组路径。GC 展开时按类型分路：

| 文件类型 | 展开方式 | 代码里的常量/函数 |
|---|---|---|
| `hnsw_index` / `HNSW_PATH` | 从路径取前缀与 UUID，对 `FILES` 中每个文件名用 `HnswIndexProvider::format_key` 展开多个 key | `Segment::extract_prefix_and_id`、`FILES` |
| `QUANTIZED_SPANN_RAW_CENTROID` / `QUANTIZED_SPANN_QUANTIZED_CENTROID` | 取前缀与 UUID，生成单个 usearch 索引 key | `USearchIndex::format_storage_key` |
| `USER_ID_BLOOM_FILTER` | 单条扁平路径，直接收下 | 无额外展开 |
| 其他（稀疏索引） | 取前缀与 UUID，先收稀疏索引 key，再用 `get_all_block_ids` 展开块 | `RootManager::get_storage_key`、`RootManager::get_all_block_ids` |

`HNSW_PATH` 与字符串 `"hnsw_index"` 在代码里都被识别，是为了兼容新旧两种写法。稀疏索引展开时若遇到 `StorageError::NotFound`，代码当作「已经删过」处理、返回空块列表，不会让整次 GC 失败。

### `FilePathRefCountSet` 的两张表

| 表 | 键 | 值 | 为什么分开 |
|---|---|---|---|
| `blocks` | `(prefix, block_uuid)` | `usize` 引用计数 | 稀疏索引以块为最小可删单位，同一块可被多版本共享 |
| `other` | 完整路径字符串 | `usize` 引用计数 | HNSW 文件、布隆文件、usearch 文件是整文件粒度的 |

`as_set(max_ref_count)` 把计数 `<= max_ref_count` 的项挑出来组成 `FilePathSet`；GC 最终调用的是 `as_set(0)`。`merge` 把两张表逐项相加，这一步是把「保留版本给 1、待删版本给 0」累加成最终计数的关键。分开两张表的实际收益在于：稀疏索引的一个逻辑段往往对应成百上千个块，若把每个块拼成完整路径字符串再计数，既浪费内存又无法区分「同一块被不同前缀的段引用」的情形；按 `(prefix, block_uuid)` 做键，可以让同一块在不同版本里精确累加，输出时再用 `BlockManager::format_key` 还原成对象存储键。代价是 `FilePathSet` 的 `iter` 需要把两张表分别遍历再串联，调用方拿到的顺序不稳定，因此 GC 在断言阶段通常先排序再比较。

### `CollectionLineageFile` 的字段表

分叉谱系与版本文件分开存储，结构极简：`CollectionLineageFile` 只有一个 `repeated CollectionVersionDependency dependencies` 字段；每条 dependency 三个字段——`source_collection_id`（被分叉的源集合 UUID 字符串）、`source_collection_version`（源集合的第几版，uint64）、`target_collection_id`（分叉出来的目标集合 UUID）。它不记录任何文件路径，也不记录时间戳，只表达「目标集合的第 0 版源自源集合的某一版」这一次关系。GC 建图时把它读成跨集合边：源端定位到 `(source_collection_id, source_collection_version)` 节点，目标端定位到 `(target_collection_id, version 0)` 节点；若这些节点在版本文件里不存在，就补成 `VersionStatus::Deleted` 节点。字段虽少，却是「下游还有分叉集合存活时不能硬删源集合」这条约束的唯一数据来源。

### 版本文件路径的构成

`generate_file_path` 产出的路径形如：

```
tenant/{tenant_id}/database/{database_id}/collection/{collection_id}/versionfiles/{version_id:06d}_{uuid}_{suffix}
```

`suffix` 由 `VersionFileType` 决定：`Compaction` 是 `flush`，`GarbageCollectionMark` 是 `gc_mark`，`GarbageCollectionDelete` 是 `gc_delete`。UUID 是新生成的，所以同一个版本号可以有多个不同文件名的版本文件（例如一次 flush 加后续两次 GC 标记），它们各自是一份完整的 `CollectionVersionFile` 快照。

<figure class="wiki-viz" data-viz="chroma-vf-file-layout" data-kind="struct-layout" data-title="CollectionVersionFile 的 protobuf 字段与版本文件路径排布"></figure>

## 怎么实现的

### 第一步：compaction 产出版本与文件清单

一次 compaction 结束时，flush 请求（`FlushCollectionCompactionRequest`）里带着 `segment_compaction_info`——每条含 `segment_id` 与 `map<string, FilePaths>`。sysdb 把这些映射到 `CollectionVersionInfo.segment_info` 后写进版本文件。这一步决定了后文所有 GC 逻辑的输入形态：**版本文件不做「哪个文件由哪条日志产生」的记录，只记录「这一版由哪些文件构成」**。因此 GC 的视角是版本粒度的，不是日志位点粒度的。

`version_change_reason` 只有 `VERSION_CHANGE_REASON_DATA_COMPACTION` 一个枚举值，代码注释也承认将来可能扩展DDL、恢复等原因。所以读到 `version_change_reason == 0` 时不必奇怪——它不是「未知原因」，而是当前唯一的合法值。

### 第二步：`VersionFileManager::fetch` 把路径、解码、校验绑在一起

`fetch` 的第一步不是发 IO，而是检查 `collection.version_file_path` 是否存在且非空；两者不满足都返回 `VersionFileError::InvalidPath`。随后 `storage.get(path, GetOptions::default())`、`CollectionVersionFile::decode`，接着调用 `validate(&version_file, collection, version.into())`。把校验放在 fetch 里，意味着凡是走这条门面拿版本文件的调用方——compaction 校验、GC 的 `FetchVersionFileOperator`——都会自动得到同一套约束，不必各自记得校验。

`validate` 的校验项按失败代价从低到高排列：先查 `collection_info_immutable` 存在，再查集合 ID 匹配、database_name（非空时）匹配，再查 `version_history` 存在。然后才进入版本列表遍历：`versions` 为空时打 warn 后直接 `Ok(())`——这是个重要的宽容点，版本数为 0 的初始文件不会让门面崩掉；`versions.len() > 1` 时检查每个非首版都有 `segment_info` 且段列表非空，并用 `seen_paths` 保证出现第一个非空 `file_paths` 之后不再允许空列表；最后 `last_version == expected_version`。

### 第三步：`upload` 的校验和 `fetch` 不一样

`upload` 先单独检查 `collection_info_immutable` 存在且 ID 与集合匹配，再调 `validate(version_file, collection, new_version_id)`。区别是：注释写明「For upload, we don't know the expected version yet, so we'll validate structure and collection ID match only」——但代码实际上传了 `new_version_id` 给 validate，所以最终仍会校验最后版本等于 `new_version_id`。`fetch` 用的是集合自身的 `collection.version`，`upload` 用的是调用方显式传的 `new_version_id`，这是两者的实质差异。

`upload` 不生成路径，它接收调用方算好的 `version_file_path` 字符串；路径生成是 `generate_file_path` 的职责。这条分工让同一份版本文件可以以不同后缀（flush / gc_mark / gc_delete）写多次。`encode_to_vec` 之后用 `storage.put_bytes(path, content, PutOptions::default())` 写入；源码里没有 ETag/CAS 参数，所以同一路径重复上传是覆盖写，一致性依赖路径里的唯一 UUID 和调用方对 version_id 的推进。

### 第四步：`ComputeVersionsToDeleteOperator` 的两遍扫描

第一遍 `for version in versions.iter().rev()`，用 `last_version` 去重（同一版本号可能出现多条记录），每遇到一个新的版本号就 `unique_versions_seen += 1`，并把它记为 `oldest_version_to_keep`，数到 `min_versions_to_keep` 就 `break`。第二遍从头扫，三重跳过条件：version 为 0 跳过；`version >= oldest_version_to_keep` 跳过；`created_at_secs >= cutoff_time.timestamp()` 跳过。剩下的打 `marked_for_deletion = true`，收进 `versions_to_delete.versions`。

这里有三个值得记的边界：其一，version 0 永远不删，即使它比 cutoff 还老；其二，判定「旧」同时看版本号和创建时间，两个条件必须都满足，只满足其一会保留；其三，去重靠 `last_version`，而 `last_version` 只在遍历到新版本号时更新——所以重复版本号的记录会一起被保留或一起被标记，不会被拆开。

### 第五步：从版本到文件——`ListFilesAtVersionsOperator`

`list_files_at_version.rs` 的 `run` 先确认 `collection_info_immutable.collection_id` 能解析成 `CollectionUuid`，再在 `version_history.versions` 里 `find(|v| v.version == input.version)`；找不到返回 `VersionNotFound(version)`。找到之后对每个 `segment_compaction_info.file_paths` 按类型分路展开，复杂度最高的分支是稀疏索引：先 `insert_path` 稀疏索引 key，把 `(sparse_index_uuid, prefix)` 收进 `HashMap`，再用 `futures::stream::iter(...).buffer_unordered(100)` 并发调 `RootManager::get_all_block_ids`，把返回的每个 block_id 用 `insert_block(prefix, block_id)` 登记。

`FilePathSet::iter` 在输出时把 `blocks` 里的 `(prefix, block_id)` 用 `BlockManager::format_key` 还原成完整 key，再链上 `other` 里的路径。因此调用方看到的是统一的「逻辑文件 key 列表」，不必关心它来自块表还是直接路径。

### 第六步：引用计数收口

GC orchestrator 在收到每个版本的 `ListFilesAtVersionOutput` 后，根据这个版本属于「保留集」还是「删除集」分别调用 `FilePathRefCountSet::from_set(file_paths, 1)` 和 `from_set(file_paths, 0)`，再 `merge` 进 `file_ref_counts`。所有版本处理完后 `as_set(0)` 得到最终删除集。这个算法的正确性建立在两个前提上：每个版本的 `file_paths` 必须完整（漏记一个文件就会让它的计数偏低、被误删），且每个版本的计数权重必须一致（保留版本全给 1，待删版本全给 0）。`validate` 的「首版之后每个版本必须有 file_paths」正是在守第一个前提。

`compute_unused_between_successive_versions` 是对上述机制的补充：它只比较相邻两个版本，对 HNSW、量化质心、布隆这三类「每次 compaction 都换文件」的类型，直接把旧版文件算作 unused，而不依赖计数。其中布隆过滤器的注释写得很直白：「Bloom filter is a single flat file (not a sparse index). The older version's file is unconditionally unused.」

### 第七步：谱系图防止误删

`ConstructVersionGraphOrchestrator` 在拿到版本文件后，若 `lineage_file_path` 存在就并发取 `CollectionLineageFile`，把每条 `CollectionVersionDependency` 收进 `version_dependencies`。建图时先为每个集合的每个版本建 `VersionGraphNode`（状态为 `Alive`），再把 lineage 中提及但版本文件里已不存在的 `(source_collection_id, source_collection_version)` 补成 `Deleted` 节点，目标集合补一个 version 0 的 `Deleted` 节点。随后按版本号连集合内边、按 dependency 连跨集合边。

`version_graph_to_collection_dependency_graph` 忽略集合内部边（同一 collection_id 的边不加入集合依赖图），只保留跨集合边并去重。GC 在最终硬删集合前对这张集合依赖图做拓扑排序；只要下游还有存活分叉集合，就不允许把源集合彻底删掉。这是「谱系」在回收决策里真正发挥作用的地方——不是用来算单个文件的引用计数，而是用来决定整个集合能不能删。

### 第八步：为什么清单里的「父版本字段」不成立

清单把这张图描述成「让读者看到 VersionFile 里指向父版本与构成文件的字段在哪个条件处分成几条路」。回到源码：`CollectionVersionFile` 与 `CollectionVersionInfo` 里都没有指向父版本的字段；「父版本」的语义在单集合内由数组顺序与版本号承担，跨集合则由 `CollectionLineageFile` 的 dependency 承担。所以正确的画法不是画一个 `parent_version -> self` 的指针分支，而是画「版本文件 → 文件集合 → 引用计数」和「版本文件 + lineage → 版本图 → 集合依赖图」两条并行的路径。本页三张图按源码实际结构重画，没有照抄清单的字段假设。

<figure class="wiki-viz" data-viz="chroma-vf-gc-pipeline" data-kind="flow-chart" data-title="GC 从版本文件到删除集：标记版本、展开文件、引用计数归零的分叉"></figure>

## 一次操作里数据怎么变

设一个集合有 4 个版本，版本文件里的 `versions` 为 `[v1, v2, v3, v4]`，`min_versions_to_keep = 2`，cutoff 落在 v2 创建之前。各版本的 `file_paths` 如下：v1 有块 A、B；v2 有块 B、C；v3 有块 C、D；v4 有块 D。

| 步 | 动作 | `oldest_version_to_keep` | `marked_for_deletion` | 引用计数变化 |
|---|---|---|---|---|
| 0 | 取回版本文件并 validate | — | — | 空 |
| 1 | 第一遍：从 v4 往前数 2 个唯一版本 | v3 | — | 空 |
| 2 | 第二遍：v1、v2 早于 v3 且早于 cutoff | v3 | v1, v2 | 空 |
| 3 | 展开 v4（保留）的 [D] | v3 | v1, v2 | D=1 |
| 4 | 展开 v3（保留）的 [C, D] | v3 | v1, v2 | C=1, D=2 |
| 5 | 展开 v2（删除）的 [B, C] | v3 | v1, v2 | B=0, C=1, D=2 |
| 6 | 展开 v1（删除）的 [A, B] | v3 | v1, v2 | A=0, B=0, C=1, D=2 |
| 7 | `as_set(0)` | v3 | v1, v2 | 删除集 = {A, B} |

块 C 是这套算法的核心案例：它同时出现在保留版本 v3 和删除版本 v2 里，最终计数是 1，不会被删。块 B 只出现在两个待删版本里，计数是 0，被删。如果只做「待删版本的并集减去保留版本的并集」，结果恰好也是 {A, B}——但引用计数法在版本更多、有重复路径、有块级共享时更稳，因为它天然处理多重集合。

### 时间窗口与去重带来的两个细节

第一遍扫描用 `last_version` 去重。假设版本文件里因为历史原因有两条 `version = 3` 的记录，第一遍从后往前遇到第一条 v3 时 `unique_versions_seen = 1`，`last_version = Some(3)`；紧接着遇到第二条 v3，`last_version` 相同，不计数。所以重复的 v3 不会被当作两个「保留名额」。第二遍扫描时两条 v3 都满足 `version >= oldest_version_to_keep`，都会被保留——标记是在记录粒度上做的，去重只影响阈值的计算。

cutoff 的语义是「创建时间早于 cutoff 才可能删」。`version.created_at_secs >= input.cutoff_time.timestamp()` 会保留，等于也保留。所以一个恰好在 cutoff 那一刻创建的版本不会被删——边界是闭区间保留。

### 一次 `fetch` 的失败路径

`VersionFileManager::fetch` 可能在四处失败，错误类型不同：`version_file_path` 缺失或为空给 `InvalidPath`；存储读取失败给 `Storage`；protobuf 解码失败给 `Decode`；validate 失败给 `MissingCollectionInfo` 或 `ValidationFailed(String)`。GC 的 `FetchVersionFileOperator` 把这几种错误分别转成 `StorageError`、`ParseError`、`MissingCollectionId`、`InvalidUuid`——上层看到的是「取不到 / 解不开 / 没有身份」三类，而不是具体的字符串。`ValidationFailed` 在 `FetchVersionFileOperator` 里被归到 `ParseError`（代码里 `?` 从 `VersionFileError` 转到 `FetchVersionFileError` 的路径需要逐项看实现，但 `VersionFileError` 确实带 `ValidationFailed` 变体），排障时要回到版本文件本身看是哪个字段不匹配。

## 关键取舍

### 取舍一：版本文件自包含，而不是增量日志

每份 `CollectionVersionFile` 都带完整的 `version_history`，不记录「相对上一版改了什么」。好处是取一个文件就能回答「这个集合有哪些版本、每版用了哪些文件」，GC 不必沿父链回溯；坏处是版本越多文件越大，每次 compaction 都要重写整份历史。源码选择自包含，把成本放在写入侧（对象存储 PUT 一个完整 protobuf），换读取侧的一次性加载。

### 取舍二：文件清单按「构成」记，不按「增量」记

`segment_compaction_info.file_paths` 列的是这一版实际拥有的全部文件，不是「这一版新增了什么」。这让引用计数变得直接：把每个保留版本的文件集合并起来做权重 1，待删版本做权重 0，计数为 0 即无人引用。代价是每次 compaction 都要把上一版仍在用的文件再列一遍——`compute_unused_between_successive_versions` 里对 HNSW 文件「旧版直接算 unused、不比对新版」的写法，正是对这种重复记录的一种修正。

### 取舍三：谱系单独一份文件，不塞进版本文件

`CollectionLineageFile` 与 `CollectionVersionFile` 分开存，前者只记 `(source_collection_id, source_collection_version, target_collection_id)` 三元组。好处是 fork 关系变化时不需要重写所有版本文件；坏处是 GC 必须同时取两份文件、处理「lineage 提到但版本文件里没有」的悬空引用。源码为此专门写了 `VersionStatus::Deleted` 节点来补图——承认悬空是常态，而不是当成错误拒绝服务。

### 取舍四：validate 宽容初始态，严格后续态

`versions` 为空只 warn 后返回 Ok，第一个版本允许空 `file_paths`，从第二个版本起才要求每段有文件。这是为了让「刚建的集合还没 compact」这一真实状态能过校验。代价是门面并不能保证每份版本文件都有可回收信息——GC 仍需在 `list_files_at_version` 里对空列表做正确处理。用「对初始态宽容」换掉了「所有文件都必须立刻可算」，符合集合生命周期的实际。

### 取舍五：路径里带随机 UUID，而不是覆盖固定文件名

`generate_file_path` 每次生成一个 `Uuid::new_v4()` 拼进文件名，同时由 version_id 和 suffix 提供语义。好处是 flush、gc_mark、gc_delete 三种写可以并存，同一版本的多份快照互不覆盖；坏处是对象存储里会出现多个同版本号的版本文件，读方必须靠 `collection.version_file_path` 指向正确的那一份。这个设计把「哪份是当前版本文件」的责任交给集合元数据，而不是存储层的命名约定。

## 边界与常见误解

**误解一：以为 `CollectionVersionFile` 里有 `parent_version` 字段。** 没有。字段只有 `collection_info_immutable` 与 `version_history`。单集合内的版本先后靠 `versions` 数组顺序和 `version` 数值表达，跨集合的分叉靠 `CollectionLineageFile` 的 `CollectionVersionDependency`。清单里「指向父版本的字段」是把谱系图的边误当成了版本文件的字段。

**误解二：以为 `version_change_reason` 有多种取值。** 枚举里只有 `VERSION_CHANGE_REASON_DATA_COMPACTION = 0`，注释明说「Currently, new versions are ONLY created by data compaction」。读到 0 不是缺省值，而是当前唯一合法值。

**误解三：以为 `validate` 会拒绝 `versions` 为空的版本文件。** 不会。代码打一条 warn 后直接返回 `Ok(())`。第一个版本允许 `segment_compaction_info` 为空、`file_paths` 为空——这是给「尚未 compact 的初始集合」留的合法态。

**误解四：以为 `validate` 会严格校验 database_name。** 只有 `collection_info.database_name` 非空时才比对；源码注释承认版本文件常常不填这个字段，空串时直接跳过。集合 ID 则是无条件比对。

**误解五：以为 HNSW 文件在版本文件里存的是完整 S3 key 列表。** 不是。`hnsw_index` 类型下存的是段路径，`list_files_at_version` 会 `extract_prefix_and_id` 取出前缀和 UUID，再对 `FILES` 里每个文件名用 `HnswIndexProvider::format_key` 展开成多个 key。版本文件里的路径是「索引标识」，不是可直接删除的对象键。

**误解六：以为布隆过滤器文件也要做新旧版本差集。** 不需要。`compute_unused_between_successive_versions` 明确把 `USER_ID_BLOOM_FILTER` 的旧版文件无条件算 unused，因为它是单个扁平文件、每次 compaction 都会换新的。`list_files_at_version` 也直接收下路径，不展开成块。

**误解七：以为 `upload` 会自己决定写到哪个路径。** 不会。它接收 `version_file_path: &str`，路径由调用方通过 `generate_file_path` 生成。这一点和 `fetch` 从 `collection.version_file_path` 读路径是对称的——路径永远来自集合元数据或调用方，不在 manager 内部推导。

**误解八：以为 GC 直接按「最老版本的文件」删除。** 不是。它把所有版本的文件展开成 `FilePathRefCountSet`，保留版本权重 1、待删版本权重 0，`merge` 后 `as_set(0)` 才是删除集。一个被保留版本和待删版本同时引用的块，计数是 1，会留下。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `rust/segment/src/version_file.rs` | `VersionFileManager` | 版本文件读写门面：`fetch` / `upload` / `generate_file_path` / `validate` |
| `rust/segment/src/version_file.rs` | `VersionFileType` | 三种后缀：`flush` / `gc_mark` / `gc_delete` |
| `idl/chromadb/proto/coordinator.proto` | `CollectionVersionFile` | 版本文件的 protobuf 根结构 |
| `idl/chromadb/proto/coordinator.proto` | `CollectionVersionInfo` | 单版本记录：version、segment_info、marked_for_deletion 等 |
| `idl/chromadb/proto/coordinator.proto` | `CollectionLineageFile` | 分叉谱系：`CollectionVersionDependency` 列表 |
| `rust/garbage_collector/src/operators/compute_versions_to_delete.rs` | `ComputeVersionsToDeleteOperator` | 两遍扫描标记待删版本 |
| `rust/garbage_collector/src/operators/list_files_at_version.rs` | `ListFilesAtVersionsOperator` | 把版本的文件清单展开成 `FilePathSet` |
| `rust/garbage_collector/src/operators/compute_unused_files.rs` | `ComputeUnusedFilesOperator` | 相邻版本按文件类型做差集 |
| `rust/garbage_collector/src/construct_version_graph_orchestrator.rs` | `ConstructVersionGraphOrchestrator` | 合并版本文件与 lineage 建版本图 |
| `rust/garbage_collector/src/types.rs` | `FilePathRefCountSet` | 引用计数表：`blocks` 与 `other` |
| `rust/garbage_collector/src/types.rs` | `VersionGraph` | 版本图与集合依赖图的类型定义 |

## 参考

- [Chroma 源码仓库](https://github.com/chroma-core/chroma)：`rust/segment/src/version_file.rs`、`idl/chromadb/proto/coordinator.proto` 与 `rust/garbage_collector/` 全部算子，本页符号出处。
- [Chroma 官方文档： garbage collection](https://docs.trychroma.com/docs/production/garbage-collection)：版本保留窗口与回收策略的产品侧说明。
- [Protocol Buffers 编码规范](https://protobuf.dev/programming-guides/encoding/)：`CollectionVersionFile` 使用的 protobuf 编码与字段号语义。
- [petgraph DiGraph 文档](https://docs.rs/petgraph/latest/petgraph/graph/struct.DiGraph.html)：`VersionGraph` 底层有向图的实现。

## 与主核 / AI 的关系

主核的 catalog 用系统表记录对象依赖关系，事务提交时同步更新；Chroma 的版本文件更像一份「按版本打印出来的账单」，GC 之后才按引用计数结算。五条工程启示：

1. **把「构成」写成清单，而不是写成增量。** 一份自包含的版本文件让读取方一次加载就能算引用计数，不必沿父链回溯。给 agent 设计可回滚状态时，完整快照比增量日志更容易正确推理。
2. **跨实体关系要单独建模。** `CollectionLineageFile` 不混进 `CollectionVersionFile`，让 fork 关系独立演进；代价是 GC 要处理悬空引用。把「对象内部历史」与「对象之间关系」分开，是控制复杂度的有效切分。
3. **悬空引用应当是合法状态。** `VersionStatus::Deleted` 节点承认 lineage 提到的版本可能已经不在版本文件里。给 agent 写图算法时，要显式表示「已知但已删除」，而不是把它当错误中断。
4. **引用计数要落到最小可共享单位。** `FilePathRefCountSet` 把稀疏索引拆到块粒度，HNSW 拆到文件粒度。共享粒度过粗会误删，过细会让账本膨胀——选哪个取决于实际共享模式。
5. **校验要对初始态宽容、对后续态严格。** `versions` 为空只 warn、首版允许空文件列表，是从集合生命周期出发的取舍。把「尚未开始」和「开始后出错」区分开，才能让门面既可用又可查。

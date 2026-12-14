---
project: qdrant
feature: delete-version
title: 点删除与版本戳：软删除标记、版本递增与 Loaded 集合
page_type: feature
schema_version: 2
refs:
  - path: lib/shard/src/update/points/delete.rs
    symbols: [delete_points, delete_points_by_filter, DELETION_BATCH_SIZE]
  - path: lib/segment/src/segment/entry.rs
    symbols: [delete_point, point_version]
  - path: lib/segment/src/segment/segment_ops.rs
    symbols: [delete_point_internal, handle_point_version, handle_point_version_and_failure, bump_segment_version]
  - path: lib/segment/src/id_tracker/mutable_id_tracker/mod.rs
    symbols: [drop, drop_internal, set_internal_version, internal_version]
  - path: lib/segment/src/id_tracker/id_tracker_base/trait_def.rs
    symbols: [DELETED_POINT_VERSION]
  - path: lib/segment/src/id_tracker/delete_versions/mod.rs
    symbols: [DeleteVersioning, DeleteGating]
  - path: lib/segment/src/id_tracker/point_mappings.rs
    symbols: [is_deleted_point, deleted, set_link]
  - path: lib/collection/src/collection_manager/optimizers/vacuum_optimizer.rs
    symbols: [VacuumOptimizer]
---

# 点删除与版本戳：软删除标记、版本递增与 Loaded 集合

## 先讲个场景

你调用 `DELETE /collections/docs/points`，body 里只有一个 id 列表：`[42]`。客户端返回成功，你再去 `retrieve` id=42，确实查不到了。看起来删除就是「把这条数据抹掉」。

但如果你这时候去看集合的磁盘目录，会发现那个点的向量字节还躺在 mmap 文件里，payload 行也还在，甚至 HNSW 图的邻居表里可能还留着指向它的边。你可能会疑惑：删除到底做了什么？为什么磁盘占用没有立刻下降？更微妙的是，如果你紧接着又用同一个 id=42 写回一个新点，然后系统崩溃、重启重放 WAL——重放会先遇到那条删除、再遇到那条重写，凭什么确定最后生效的是重写而不是删除？

还有第三个问题。qdrant 是分片副本制，同一个点可能在多个段里各有一份拷贝（原始段、优化产生的新段、代理段）。删除如果只在「当前可见的那一份」上打标记，其他段里的旧拷贝会不会在某个优化完成后重新冒出来？

这一页把删除这条路从 `delete_points` 拆到段内的 `delete_point_internal`，讲清一件事：qdrant 的删除是**软删除**——在 id tracker 的删除位图里置位、把该行版本戳设成特殊值，向量与 payload 物理数据留着，等后台优化器回收；「删后重写谁生效」由版本号比较决定；「所有副本都被删」靠的是删除遍历所有段、而不走只定位最新副本的 `apply_points`。

## 一句话职责

点删除是一次带版本号的逻辑删除：`delete_points` 对 id 列表按 512 个一批、遍历所有段的所有拷贝，逐段调 `delete_point(op_num, id)`；段内在版本检查通过后执行 `delete_point_internal`，用 `id_tracker.drop_internal` 把外部 id 映射摘掉、把内部行的版本戳设成 `DELETED_POINT_VERSION`（0），清掉 payload，但**不删向量**；读路径靠 id tracker 的删除位图把该行挡在结果之外，物理回收交给 `VacuumOptimizer` 重建段时完成。

## 机制是什么

### 删除是软删除，不是物理擦除

`delete_point_internal` 里有一段被注释掉的代码，是理解整个机制的关键。它原本把删除传播到所有向量存储（`vector_storage.delete_vector(internal_id)`），现在被禁用，注释解释了原因：把点删除传播到向量删除「有时会让向量数据丢失，因为无法控制段 flush 的顺序」。取而代之的是：id tracker 记删除、payload 被清空、向量原样留着。

这就是软删除的核心取舍。物理删除需要同时改 id 映射、payload、向量、HNSW 图、量化码等多份结构，任何一份先落盘、另一份还没落盘的中间态都可能让数据要么「删了一半」要么「误删活数据」。qdrant 选择只改**一个权威结构**——id tracker 的删除位图——把物理清理推迟到后台优化器。读者在任何时刻看到的活点集合，都由这一份位图与版本戳决定，而不是由「向量字节是否还在」决定。

`delete_point_internal` 对追加型删除段（`is_append_only_delete()`）更激进：连 payload 都不清，只调 `id_tracker.drop_internal(internal_id, op_num)` 打 tombstone，注释写明保持 on-disk 结构纯追加，payload 行与字段索引条目留在原处，读者通过 id tracker 的 `deleted_point_bitslice` 过滤掉。这是软删除在最严格场景下的极简形态：只动一处，其余一概不动。

### 删除位图与 `DELETED_POINT_VERSION`

`IdTracker` 里每点有两个概念：外部 id 到内部行号的映射（`PointMappings`），以及每个内部行号的版本戳（`internal_to_version`）。删除同时动这两处：

- `mappings.drop(external_id)` 把外部 id 的映射摘掉，并在 `deleted` 位图里把该内部行号置位。
- `set_internal_version(internal_id, DELETED_POINT_VERSION)` 把该行的版本戳设成常量 0。

`DELETED_POINT_VERSION = 0` 定义在 `id_tracker_base/trait_def.rs`，注释把它当作「这是删除版本，而不是『没有版本』」——也就是说版本 0 是一个合法的、有语义的值，代表「这个行号是删除态」，而不是「这个行号没被写过」。版本存储文件（`versions_storage.rs`）也按这个约定处理零值空缺。

`is_deleted_point(offset)` 的实现很直接：位图里查这一位，越界一律返回 `true`（`if key >= deleted.len() { return true; }`）——不存在的行号被当作已删除，这是保守的安全默认值。读路径大量使用 `filter_deferred_and_deleted`、`deleted_point_bitslice()` 来把已删行挡住。

<figure class="wiki-viz" data-viz="qdrant-delete-version-state" data-kind="collection-state" data-title="删除这一刻段内的状态：删除位图置位、行版本戳归零为 DELETED_POINT_VERSION、向量与 payload 物理仍在"></figure>

### 删除要打到所有副本，而不是只打最新那份

Upsert 走 `apply_points_with_conditional_replace`，它会先用 `find_points_to_update_and_delete` 找出每个 id 的最新版本所在段，删除旧版本后只在目标段写入。删除**不能**这么做。`delete_points` 的注释写明它直接遍历所有段（`Iterates all segments directly (rather than going through apply_points)`），目的是确保一个点的所有拷贝都被删掉——包括「最新版本在可追加段里被延迟、旧版本还在已优化段里」这种情况。如果只删最新那份，优化合并后旧拷贝可能重新变成可见。

遍历按 `DELETION_BATCH_SIZE = 512` 分批：外层按 id 分块，内层对每个段、每个 id 调 `write_segment.delete_point(op_num, id)`，返回 `true` 表示这次真的删到了一个存在的点，累加进 `total_deleted_points`。一批删完再下一批，避免一次锁住太多段太久。

这个「删所有副本」的语义也解释了删除的返回值：一个 id 在三个段里各有拷贝时，删除会计数为 3。如果一次删除一个都没命中（比如 filter 解析后点集为空），就调 `bump_max_segment_version_overwrite(op_num)` 把段版本抬到该序号——注释说明这是为了让 WAL 能确认这条空操作，否则恢复时反复重放这些 no-op 会拖慢启动。

### 版本戳决定「删后重写谁生效」

`handle_point_version` 是所有点级操作的统一版本闸门。它先看该行号当前版本是否大于 `op_num`，大于就返回 `Ok(false)` 跳过——这让重放已经应用过的操作成为空操作。执行成功后 `bump_segment_version(op_num)`，并对受影响行号 `set_internal_version(internal_id, op_num)`。

删除与重写同 id 时，生效规则完全由这个比较决定。假设删除的操作序号是 100、重写是 101：删除把行 7 的版本设为 0（删除态），重写写完后把行版本设为 101。恢复时无论先重放哪条——先重放 101 再重放 100，版本 100 小于当前 101 会被跳过；先重放 100 再重放 101，重写照常执行。两种顺序结果一致。

这里有个容易混淆的细节：删除把版本设成 0，而 0 比任何正常操作号都小。这是否意味着「删除后重放任何旧操作都会生效」？不会——因为删除把**外部 id 的映射摘掉了**，旧操作按 id 找不到内部行号（`internal_id_with_behavior` 返回 `None`），`delete_point` 直接返回 `Ok(false)`，`upsert` 则走「新点」分支分配到新行号。版本比较配合映射摘除，两者一起构成「删除挡住所有旧版本」的保障。

### 读路径如何看不见已删点

删除后点「查不到」，靠的是读路径的过滤，不是数据消失。`Segment::has_point` 用 `internal_id_with_behavior(point_id, DeferredBehavior::WithDeferred)` 找映射——删除后映射已摘，返回 `None`，于是 `has_point` 为假。`read_filtered` 等遍历路径则靠 `iter_internal_with_behavior` 与 `filter_deferred_and_deleted` 把删除位、deferred 位、shadowed 位挡住。打分路径（`score_point` / `RawScorer`）也按内部行号取向量，但对已删行会跳过。

所以「删除后仍占内存」与「删除后查不到」是同一套机制的两面：位图挡住可见性，物理数据留给优化器。这也意味着删除一个巨大的向量并不会立刻释放内存——想立刻回收得触发优化。

### 后台优化器真正回收物理数据

`VacuumOptimizer` 专门找「软删除比例高」的段重建。它的注释写明：段创建后随着点/向量被软删，索引逐渐破碎、存储浪费，优化器挑最糟的段重建索引、压缩存储。重建时只把还活着的内部行号写进新段，已删行的向量、payload、图节点因此被物理丢弃。

这是删除链路的最后一步，也是异步的一步：删除操作本身只改 id tracker 与 payload，不做物理回收；回收发生在后台、由阈值触发、以换段的形式完成。理解这一点，就能回答开头那个磁盘占用问题——删除不会立刻缩盘，等优化器跑完才会。

### 物理删除与逻辑删除的边界

严格说，向量存储里也有 `delete_vector` 这类物理删除接口，但 `delete_point_internal` 刻意不调用它（那段被注释）。向量删除更多用于「向量的逻辑删除标记」场景（例如 `delete_vector` 操作只删某一点的某一路具名向量），而不是点删除。点删除走的是 id tracker 这一条独立通路。两条通路在优化器重建时殊途同归：都体现为「新段里不再包含这些行」。

<figure class="wiki-viz" data-viz="qdrant-delete-rewrite-version" data-kind="step-machine" data-title="删后重写同 id 时高版本最后生效的推进：映射摘除、版本归零、重写分配新行号、重放按版本跳过旧操作"></figure>

## 数据结构长什么样

### 点映射表的删除字段

`PointMappings` 里与删除相关的字段：

| 字段 | 作用 |
|---|---|
| `internal_to_external` | 内部行号 → 外部 id，删除后该槽位被 tombstone |
| `external_to_internal`（active / deferred 两张） | 外部 id → 内部行号，删除后对应项被摘掉 |
| `deleted`（BitSlice） | 每个内部行号的删除位，`is_deleted_point` 查它 |
| `shadowed`（BitSlice） | deferred 写遮蔽的 active 行号，读路径区分处理 |
| `deferred_internal_id` | 延迟点的分界水位，高于它的行号是 deferred |

删除只置 `deleted` 位与摘映射，不动 `internal_to_external` 的向量槽位（它仍指向物理行）。`deleted_point_bitslice()` 返回位图引用，供读路径批量过滤。

### 版本数组与删除哨兵

`MutableIdTracker.internal_to_version` 是按内部行号索引的 `Vec<SeqNumberType>`。删除的落点是把该行设成 `DELETED_POINT_VERSION (0)`。`set_internal_version` 会在行号超出当前长度时 resize，补的默认值正是 0——所以「未写的行」与「已删除的行」在版本数组里都是 0，区别在于删除位图：位图置位才是删除，位图没置位的 0 表示该行还没被任何操作写过。这个区分在优化器校验里很重要（检查「有映射但无版本」的行）。

### 删除的两个版本模式

`DeleteVersioning` 枚举有两个取值：

| 取值 | 行为 | 用途 |
|---|---|---|
| `Unversioned`（默认） | 可追加映射日志写普通删除项；不可变/磁盘段在删除掩码里置位 | 常规部署 |
| `Versioned` | 可追加映射日志写带版本删除项；不可变/磁盘段追加到删除日志，掩码不动 | serverless，follower 按版本 gate 删除 |

`DeleteVersioning::from_feature_flags()` 根据 `versioned_deletes` 特性开关选择。删不掉的日志项由 `DeleteLogEntry { version }` 记录，读端用 `DeleteGating` 决定何时应用：`Immediate` 是读到就应用（写者自己的查找），`Held { gate }` 是「版本不高于 gate 的删除立即应用、更高的暂缓」——被暂缓的点仍可见、保留自己的版本。这是 serverless 场景里 follower 不能领先主节点应用删除的机制，与常规部署的「删除立即对所有副本生效」形成对照。

`DeleteLogEntry` 的写入者还区分了删除发生在哪类段：可追加映射日志把删除写成普通项或带版本项，不可变段与磁盘段则要么在 stored deleted mask 里置位（Unversioned）、要么追加到独立的 delete log 文件（Versioned）。选择哪种格式直接影响读端能否在快照恢复时还原删除状态——mask 是稠密位图，随段文件一起持久化；delete log 是追加日志，要与段版本配合 gating 才能解释。同一套 `is_deleted_point` 接口把两种存储介质统一起来，上层读路径完全不感知删除项到底来自位图还是日志。

### 数据结构小节里的这张图

下图把删除前后的同一行并排：删除位从 0 变 1、行版本从 100 变成删除操作号、外部映射被摘掉，而向量字节与 payload 行照样留在原处。它把「可见性变了、物理数据没变」这件事压在一屏里。

<figure class="wiki-viz" data-viz="qdrant-delete-visible-vs-physical" data-kind="state-diff" data-title="删除前与删除后同点的差异：位图置位让点从检索结果消失，向量与 payload 物理数据仍在直到优化器重建"></figure>

## 怎么实现的

删除这条链路横跨 shard 的分派层、段的执行层、id tracker 的记录层与优化器的回收层。下面十二步按调用顺序展开：先看删除操作怎么进 WAL、怎么分派、怎么遍历所有段，再钻进段内看版本闸门与 `delete_point_internal` 到底改了哪几处，最后看落盘格式、恢复重放、filter 边界与后台回收。每一步都能在源码里找到对应的函数，而不是靠「删除就是抹掉一行」这种直觉补全。

### 第一步：`process_point_operation` 分派删除

`PointOperations` 的 `DeletePoints { ids }` 与 `DeletePointsByFilter(filter)` 两个变体都进 `process_point_operation`。前者调 `delete_points(segments, op_num, &ids)`，后者先按 filter 在每段收集点 id、处理 deferred 边界，再批量删。两者最终都汇到 `delete_point(op_num, id)` 这个段级接口。删除走的同样是「先 WAL 后段」那条链——`op_num` 由 WAL 写入产生，与 Upsert 共用同一套序号机制。

### 第二步：按批遍历所有段

`delete_points` 的双层循环是它和 Upsert 最大的结构差别。外层 `ids.chunks(DELETION_BATCH_SIZE)` 按 512 分批，内层 `for (_segment_id, segment) in segments.iter()` 对每一段拿写锁，逐个 id 调 `write_segment.delete_point`。一个点若在多个段都有拷贝，每段都会各删一次、各计一次。这个「全段扫描」是有意的性能代价——删除比 Upsert 更贵，因为它要保证没有残留副本。

`delete_points_by_filter` 多一层复杂度：它先用 `read_filtered(... DeferredBehavior::WithDeferred)` 在每段收集命中点，若存在 deferred 点，还要调 `deferred_points_to_exclude_by_filter` 判断「最新版本是 deferred 且不匹配过滤器」的情况——这时要跳过删除、交给优化期的去重处理，否则会删掉一个其实还活着的点。然后它把命中的 id 扩展到「所有含该点的段」，确保删全。

### 第三步：段内 `delete_point` 先做版本检查

`Segment::delete_point`（在 `segment/entry.rs`）先用 `internal_id_with_behavior(point_id, DeferredBehavior::WithDeferred)` 找内部行号，找不到就返回 `Ok(false)`（点不存在，删除是空操作）——这正是「删两次第二次返回 false」的来源。找到则包进 `handle_point_version_and_failure(op_num, point_id, Some(internal_id), ...)`，闭包里调 `segment.delete_point_internal(internal_id, Some(op_num))`。

`handle_point_version_and_failure` 先看段的 `error_status`：若之前有未恢复的服务错误且失败版本小于当前 `op_num`，报「Not recovered from previous error」拒绝执行；同一 id 的重试则被允许。然后 `handle_point_version` 做版本比较——若该行当前版本高于 `op_num` 就跳过，否则执行闭包、`bump_segment_version(op_num)` 抬段版本，并对闭包返回的内部行号调用 `set_internal_version(internal_id, op_num)`。删除闭包返回 `(true, Some(internal_id))`，所以版本最终会写到受影响的行上。

这里有个细节值得停一下：`delete_point_internal` 通过 `drop_internal` 把版本设为 `DELETED_POINT_VERSION(0)`，随后 `handle_point_version` 的 `set_internal_version(internal_id, op_num)` 会把同一行版本写成删除的操作号。二者不矛盾——`drop_internal` 的 0 是「这个行号进入删除态」的初始标记，`handle_point_version` 的 `op_num` 是「这次操作推进到这里」的最终版本。删除行最终携带的是删除操作号，而不是 0；0 只用于映射表 resize 补空、以及删除日志里的哨兵语义。这一点如果读漏了，会误以为删除后行版本一定是 0。

### 第四步：`delete_point_internal` 改哪几处

这是删除的实际落地函数。它分两条路：

- **append-only 删除段**：`is_append_only_delete()` 为真时，只调 `id_tracker.borrow_mut().drop_internal(internal_id, op_num)` 打 tombstone，payload 与字段索引都不动。注释明确：保持磁盘结构纯追加，读路径通过 `deleted_point_bitslice` 过滤。
- **普通段**：先 `payload_index.clear_payload(internal_id)` 清 payload，再 `id_tracker.drop_internal(internal_id, op_num)`，最后 `version_tracker.set_payload(op_num)` 给 payload 存储盖版本戳。向量删除那段被注释掉，不执行。

两条路的共同点是：`drop_internal` 是唯一的「点已删除」权威记录。`drop_internal` 先按内部行号找到外部 id（`mappings.external_id(internal_id)`），调 `mappings.drop(external_id)` 摘映射并记录删除变更，再 `set_internal_version(internal_id, DELETED_POINT_VERSION)`。摘映射让按 id 的查找失败，置版本让按行号的旧操作被版本比较挡住——两道锁一起上。

### 第五步：读路径的三重过滤

删除后，读路径靠三层过滤让已删点不可见：

1. **映射层**：`internal_id_with_behavior` 找不到外部 id 的映射，直接返回 `None`。`has_point`、`retrieve`、`vector` 等按 id 的读取都走这条。
2. **位图层**：遍历类操作用 `iter_internal_with_behavior` 与 `deleted_point_bitslice`，跳过 `is_deleted_point(offset)` 为真的行。
3. **版本层**：`handle_point_version` 的比较让低版本操作对已删行无效；`point_version` 返回的行版本供分片层去重时判断新旧。

`PointMappings::iter_internal_with_behavior` 还处理 deferred：无 cutoff 时返回全部内部 id，有 cutoff 时 `take_while(id < cutoff)`；`WithDeferred` 模式还会过滤 `shadowed` 位。删除位与这些位的组合由读行为枚举（`DeferredBehavior::VisibleOnly` / `WithDeferred`）统一控制。版本层还承担一项分片职责：`point_versions` 批量取出每个 id 的版本，供分片层在多段持有同一 id 时判断哪一份最新——删除后的行版本参与这个判断，避免旧拷贝在去重时压过新写入。三重过滤合起来，保证「删除后的行在任何读路径上都不会作为活点返回」。

### 第六步：删除与 Upsert 在同 id 上的交互

`find_points_to_update_and_delete`（被 Upsert 的 `apply_points` 调用）会找出每个 id 的最新版本所在段，并返回一个 `to_delete` 列表——那些持有旧版本拷贝的段。Upsert 前先 `delete_points_from_segments` 把这些旧拷贝删掉，再写新点。这段逻辑的注释说明原因：更新一个旧版本会抬高它的版本，可能让它看起来比最新版本还「新」，破坏去重判定。

删除操作本身不走这条路（它要删所有版本），但重写会用到它。所以「删后重写」的完整过程是：删除把 id 的所有拷贝都标记删除；重写时 `apply_points` 再确认没有遗留旧拷贝、在目标段写入新点、抬版本到新操作号。读者若在这两步之间查询，看到的只有删除态；两步都完成后看到新点。

### 第七步：优化器回收物理数据

`VacuumOptimizer` 找出软删除点比例超过阈值的段，重建一个新段，只搬运还活着的内部行号。重建过程中，已删行的向量被丢弃、payload 行不搬运、id 映射只保留活行、HNSW 图按活行重新构建。旧段完成后被换掉，磁盘文件随之回收。

这一步是删除「真正释放空间」的时刻，它是异步、后台、按阈值触发的。理解这一点就能准确回答「删除后磁盘为什么没变小」：删除只改可见性，回收要等优化器。想强制回收得显式触发优化或等待阈值达标。

### 第八步：serverless 的带版本删除与 gating

常规部署里删除立即生效；`DeleteVersioning::Versioned` 下，删除项带版本写进删除日志，读端按 `DeleteGating` 决定是否应用。`Held { gate }` 模式下，版本高于 gate 的删除被暂缓（`held`），被删的点仍可见、保留自己的版本；等一个 gate 足够高的版本到来，暂缓的删除才被释放。这是 serverless follower 不能越过主节点应用删除的保证——否则 follower 会先于主节点把点藏起来，造成读写不一致。`DeleteGating::Immediate` 则是写者自己的视角，读到删除就应用。

这套机制与常规版共享同一个 `DELETED_POINT_VERSION` 常量与同一套 id tracker 结构，差别只在「删除项的落盘格式」与「读端何时应用」。写页时不要把 serverless 的 gating 当成常规部署行为——它需要 `versioned_deletes` 特性开关才启用。

### 第九步：版本数组的落盘格式与提交标记

行版本不只是内存里的 `Vec`，它有一份持久化文件 `mutable_id_tracker.versions`。`versions_storage.rs` 把这份文件定义成「每个内部行号一个 `u64`，第 n 项落在 `n * VERSION_ELEMENT_SIZE`」的稠密数组。文件长度本身就是提交标记：read-only follower 与 `MutableIdTracker::open` 重放映射日志时，把落在这个长度以内的槽位视为已提交。因此这个文件**绝不能预分配到超出已写数据的范围**——否则没写过的槽位会被当成已提交。

文件增长时跳过的槽位用 0 填充，而 0 读作 `DELETED_POINT_VERSION`，不是「没有版本」——注释专门引了 PR #11633 说明这一点。换句话说，版本 0 在格式层被明确赋予了「删除态/占位态」的语义，这是删除哨兵值能安全复用的前提。`heal_versions_tail` 还处理崩溃遗留：如果文件尾有不足一个槽位的残字节（写一半崩了），直接截掉——这些字节不属于任何已提交槽位，截掉不会丢数据；不截则会让后面写入的每一项都错位。这是删除/版本持久化在字节层面的崩溃安全保证。

`write_version_changes` 把一批版本变更写进文件时，要求按内部 id 排序（`BTreeMap` 保证），每个变更 seek 到 `internal_id * VERSION_ELEMENT_SIZE` 的位置写一个 `u64`。它特意自己维护 `position` 而不是每次调 `stream_position()`——后者会触发一次 seek 并连带 flush 缓冲，批量写时开销很大。只有当相邻变更之间有空洞才真的 seek，否则顺序写下去。写完全部再 `flush` + `sync_all`。这个细节说明版本号不是随便记一下：它是崩溃恢复时要重放的关键状态，落盘路径有明确的顺序、对齐与 fsync 契约。

### 第十步：删除操作如何进 WAL 与恢复

删除与 Upsert 共用同一条「先 WAL 后段」的提交链。`PointOperations::DeletePoints { ids }` 和 `DeletePointsByFilter(filter)` 被封进 `CollectionUpdateOperations`，由 `LocalShard::submit_update` 写 WAL 拿到 `op_num`，再经 `append_and_dispatch` 投递 worker；worker 侧由 `CollectionUpdater::apply` 分派到 `process_point_operation` 的删除分支。所以删除携带的操作号与 Upsert 来自同一个单调序列，这正是「删后重写靠版本比较定序」的前提——两条操作必须在同一序号空间里可比。

恢复时 `LocalShard` 用 `wal.read_range` 按序读回 `(op_num, update)`，调 `CollectionUpdater::replay` 重放。删除操作重放时和其他点操作一样走 `handle_point_version` 的版本闸门：若该行已有更高版本，跳过；否则重新执行 `delete_point_internal`。由于删除是幂等的（第二次删返回 false、零命中抬段版本确认），重放一条已应用的删除不会产生副作用。

### 第十一步：filter 删除里的 deferred 边界

按过滤器删除比按 id 删除多一道判断。`deferred_points_to_exclude_by_filter` 处理这样一个陷阱：某个点的**最新版本**在可追加段里处于 deferred 状态、且不匹配过滤器，但它的**旧版本**在已优化段里匹配过滤器。如果只看「旧版本匹配」就删，会把一个其实还活着的点错删掉。

这个函数的做法是两遍扫描：第一遍在过滤器命中的各段里，用 `point_version` 找出每个点的最大版本；第二遍遍历所有段，若某段有 deferred 点、且该点的版本高于最大命中版本、又确实是 deferred（`point_is_deferred`），就把它加进 `to_exclude`。这些被排除的点不删，交给优化期的去重处理。这体现了删除机制与 deferred 点、段优化的联动——「删哪个版本」不是简单的集合运算，而是要看每个 id 在所有段里的最新状态。

`select_excluded_by_filter_ids`（条件 Upsert 也用它）是同一族逻辑的另一面：它构造一个「不匹配 filter 且 id 在候选集中」的反向过滤器，用 `points_by_filter` 收集结果。删除按 filter 与 Upsert 按条件共用这一批 helper，区别只在「排除集」怎么算——删除要用 deferred 版本判断防止误删，条件写入只按过滤结果筛。两条路径都体现出 qdrant 的一个共识：**带条件的写不能只信单段的局部视图，必须跨段汇总每个 id 的最新版本**。

### 第十二步：删除与其他点操作共用错误状态

`delete_point` 把实际操作包在 `handle_point_version_and_failure` 里，因此它和 Upsert 共享同一套段级错误状态管理。若段此前因某个错误进入 `SegmentFailedState`，且失败版本小于当前删除操作的 `op_num`，删除会被拒并报「Not recovered from previous error」——避免带病写入；若删除成功且错误状态记录的 `point_id` 与此一致，错误被清除、日志记「Recovered from error」。

这意味着删除不只是「改位图」，它还参与段的健康状态推进：一次针对同 id 的成功删除可以修复之前该 id 的失败状态，而一次带错误的删除会让后续更高版本的操作全部被挡住，直到修复。这与 f03 里 Upsert 的错误收口是同一套机制——点删除、点写入、payload 更新共用 `handle_point_version_and_failure` 这个闸门，只是各自传入不同的闭包。

### 小结：删除链路的五处状态分工

把这一节走过的路收束一下。删除在五个地方各留下一道痕迹，各自服务不同消费者：外部 id 映射被摘掉，让按 id 的查找找不到点；`deleted` 位图置位，让遍历类读路径跳过该行；行版本被推进到删除操作号，让低版本的重放操作被比较挡住；payload 索引被清空（普通段）或原样保留（追加段），由 id tracker 位图统一过滤；WAL 里的删除记录带 `op_num`，让恢复能按同一序号空间重放。五处都改完，点才「删干净」。物理回收不在其中——那是优化器稍后的工作。

这五处分工也解释了为什么删除看起来「只做了一点点」却又「什么都挡住了」：可见性判定集中在 id tracker，其余结构只需配合而不必立刻物理变更。软删除的力量正在于此——它把一个分布式多结构的一致性问题，压缩成了一个权威结构的原子变更加一个后台回收任务。

## 一次操作里数据怎么变

拿 id=42 的一个点走一遍删除与重写。它在段 3 有一个拷贝（内部行号 7），payload 里有 `title=A`，向量是 `text=[1,1,1,1]`。

| 步 | 动作 | 外部映射 | deleted 位[7] | 行 7 版本 | 可见 | 物理数据 |
|---|---|---|---|---|---|---|
| 0 | 删除前 | 42→7 | 0 | 100 | 是 | 向量 + payload 都在 |
| 1 | delete_points(op=101) | 42→7 | 0 | 100 | 是 | 同上 |
| 2 | drop_internal(7) | 已摘除 | 1 | 101（删除操作号） | 否 | 向量仍在，payload 已清 |
| 3 | retrieve(42) | 找不到 | 1 | 101 | 否 | 同上 |
| 4 | upsert(42, op=102) | 42→8（新行） | 行 7 仍为 1 | 行 8=102 | 行 8 可见 | 行 7 物理数据仍在 |
| 5 | 崩溃重放 101、102 | — | — | — | 行 8 可见 | 按版本跳过 101 |
| 6 | VacuumOptimizer 重建 | 只留 42→8 | 行 7 消失 | — | 行 8 可见 | 行 7 物理数据被丢弃 |

这张表把「可见性」与「物理存在」拆成两列：第 2 步之后可见列就变成了「否」，但物理数据列一直等到第 6 步才变化。两者之间隔着的正是后台优化器——这也是生产环境里删除大量点后磁盘空间不会立即下降的原因。若你要立刻回收，必须让优化器跑完；单纯等待删除请求返回是不够的。

第 2 步有个容易读错的地方：`drop_internal` 内部先把行版本设为 `DELETED_POINT_VERSION(0)`，随后 `handle_point_version` 用删除操作号 101 覆盖它。所以表里记的是 101，而不是 0。0 出现在映射表 resize 补空与删除日志哨兵场景，不是删除完成后行版本的最终值。

第 4 步里重写分配了新行号 8——因为删除已经把 42→7 的映射摘掉了，`upsert` 找不到内部行号，走「新点」分支。行 7 的向量字节还在文件里，但没有任何外部映射指向它，deleted 位仍为 1，读者永远看不到它，直到优化器重建把它丢掉。

### 反复删除的返回值

第 3 步之后再调一次 `delete_points([42])`：`delete_point` 用 `internal_id_with_behavior` 找 42 的映射，找不到，返回 `Ok(false)`。所以第二次删除不增加 `total_deleted_points`；如果整批一个都没删到，会 `bump_max_segment_version_overwrite(op_num)` 让 WAL 确认。删除是幂等的——这正是 `SegmentEntry` trait 文档要求「所有操作幂等」的体现。

### 崩溃恢复的重放顺序

第 5 步是关键。假设重放先遇到重写 102：它写新行 8、版本 101；再遇到删除 101：`delete_point(42)` 找到映射 42→8，`handle_point_version` 看到行 8 的版本 102 大于 101，跳过删除——重写生效。反过来先重放删除 101 再重放重写 102：删除摘掉 42 的映射，重写作为新点写入行 8、版本 102——仍是重写生效。两种顺序结果一致，因为「最新版本胜出」由版本号比较保证，与到达顺序无关。

## 关键取舍

### 软删除换安全性，代价是空间延迟回收

只改 id tracker 一处，避免「向量、payload、图、索引多份结构同时改」的中间态导致数据丢失或半删。代价是物理空间不会立刻释放，读者要理解「不可见」与「不存在」是两回事。这是数据库里经典的 tombstone 取舍。

### 删所有副本换一致性，代价是删除更贵

删除遍历所有段的所有拷贝，而不是只删最新版本所在段。这保证优化合并后不会有旧拷贝复活，代价是删除操作的段访问量比 Upsert 大——一个点多处存在时会各删一次。

### 版本 0 作删除哨兵，但要与操作号区分

`DELETED_POINT_VERSION = 0` 给「删除态」一个固定标记，简单可靠；但实际删除完成后行版本会被 `handle_point_version` 写成删除操作号，0 主要用于 resize 补空与日志哨兵。把两者混为一谈会导致「删除后行版本应该是 0 还是 101」这类误判。

### 带版本删除换 serverless 安全，代价是格式分叉

`DeleteVersioning::Versioned` 让 follower 按 gate 暂缓删除，避免领先主节点藏数据；代价是删除项格式与旧 reader 不兼容（注释明说旧版本 reader 解析不了 versioned 删除），且需要特性开关。常规部署保持 `Unversioned`，删除立即生效、格式简单。

## 边界与常见误解

**误解一：以为删除会立刻释放磁盘空间。** 不会。删除只置删除位、摘映射、清 payload（普通段），向量字节与 HNSW 图节点原样留着，直到 `VacuumOptimizer` 重建段才物理回收。

**误解二：以为删除后行版本一定是 `DELETED_POINT_VERSION(0)`。** 不完全。`drop_internal` 内部确实先写 0，但 `handle_point_version` 随后用删除操作号覆盖它。0 更多是哨兵与 resize 默认值；删除完成的行携带的是删除操作号。

**误解三：以为删除走 `apply_points` 只删最新副本。** 相反，`delete_points` 直接遍历所有段，确保每个拷贝都被删——这是为了避免旧拷贝在优化后复活。Upsert 才用 `apply_points` 只定位最新版本。

**误解四：以为删两次第二次会报错。** 不会。第二次找不到映射，`delete_point` 返回 `Ok(false)`，是幂等的空操作。整批零命中时会抬段版本让 WAL 确认，而不是报错。

**误解五：以为带版本删除是默认行为。** 不是。`DeleteVersioning::Unversioned` 是默认，常规部署删除立即生效；`Versioned` 要 `versioned_deletes` 特性开关，主要给 serverless follower 按 gate 暂缓删除用，且旧 reader 解析不了它的格式。

**误解六：以为删除后重写同 id 会复用原内部行号。** 不一定。删除摘掉了外部映射，重写按 id 找不到行号，通常分配新行号（如行 7→行 8）。旧行号的数据成为孤儿，靠优化器回收。

**误解七：以为「向量还在」意味着「还能被搜到」。** 不是。搜索结果由 id tracker 的删除位与映射决定，向量字节是否还在不影响可见性。这也是为什么「删除后仍占内存」和「删除后查不到」能同时成立。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/shard/src/update/points/delete.rs` | `delete_points` | 按 512 分批遍历所有段删所有副本 |
| `lib/segment/src/segment/entry.rs` | `delete_point` | 段级删除入口，找不到映射返回 false |
| `lib/segment/src/segment/segment_ops.rs` | `delete_point_internal` | 清 payload、摘映射，刻意不删向量 |
| `lib/segment/src/segment/segment_ops.rs` | `handle_point_version` | 版本比较、抬段版本、写行版本 |
| `lib/segment/src/id_tracker/mutable_id_tracker/mod.rs` | `drop_internal` | 摘映射并设 `DELETED_POINT_VERSION` |
| `lib/segment/src/id_tracker/id_tracker_base/trait_def.rs` | `DELETED_POINT_VERSION` | 删除版本哨兵，值为 0 |
| `lib/segment/src/id_tracker/delete_versions/mod.rs` | `DeleteVersioning` / `DeleteGating` | 带版本删除与读端 gating |
| `lib/segment/src/id_tracker/point_mappings.rs` | `is_deleted_point` | 删除位图查询，越界视为已删 |
| `lib/collection/src/collection_manager/optimizers/vacuum_optimizer.rs` | `VacuumOptimizer` | 回收软删除点的物理数据 |

## 参考

- [qdrant 官方仓库](https://github.com/qdrant/qdrant)：`delete_point_internal`、`drop_internal`、`VacuumOptimizer` 与删除版本相关的源码出处。
- [qdrant 文档：Points - Delete](https://qdrant.tech/documentation/points/)：按 id 与按过滤器删除的请求格式与返回值语义。
- [qdrant 文档：Optimization](https://qdrant.tech/documentation/concepts/optimizations/)：软删除点如何由后台优化器回收、阈值如何配置。

## 与主核 / AI 的关系

主核同样用删除标记加后台清理管理记录生命周期，对照这一页有五条启示：

1. **只改一处权威结构，换崩溃安全。** qdrant 的删除只动 id tracker，向量与 payload 留给优化器。给 agent 设计删除时，让「可见性」集中在一个结构里，比同时改多份存储更稳。
2. **原子写与延迟回收要分开。** 删除的原子性来自单一位图置位，空间回收是异步的。把这两件事耦合会让删除要么慢、要么产生半删状态。
3. **最新版本胜出要靠可比较的版本号，而不是到达顺序。** 删后重写在任意重放顺序下结果一致，因为版本比较兜底。agent 的异步补偿/重放场景应让每条记录自带新旧标记。
4. **哨兵值与真实值要分清。** `DELETED_POINT_VERSION=0` 是哨兵，实际删除行的版本是操作号。设计状态编码时要明确「哪个值只作标记、哪个值是真值」，否则排障时会误判状态。
5. **「不可见」不等于「不存在」。** 删除后向量仍占内存、仍可能出现在文件里，只有优化器跑完才回收。对 agent 来说，暴露给用户的可见性与占用资源的物理状态是两回事，监控指标要分别呈现。

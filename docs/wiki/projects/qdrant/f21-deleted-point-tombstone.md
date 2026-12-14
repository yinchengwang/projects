---
project: qdrant
feature: deleted-point-tombstone
title: 已删除点占位：删除后行内容如何处置
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/segment/segment_ops.rs
    symbols: [delete_point_internal, handle_point_version, is_append_only_delete]
  - path: lib/segment/src/id_tracker/mutable_id_tracker/mod.rs
    symbols: [drop_internal, DELETED_POINT_VERSION]
  - path: lib/segment/src/id_tracker/id_tracker_base/point_mappings_ref.rs
    symbols: [filter_deferred_and_deleted, visible_scan_masks]
  - path: lib/segment/src/vector_storage/prefill_deleted.rs
    symbols: [fill_dense, prefill_deleted_entries]
  - path: lib/segment/src/vector_storage/vector_storage_base.rs
    symbols: [is_deleted_vector, deleted_vector_bitslice, delete_vector]
  - path: lib/shard/src/optimizers/vacuum_optimizer.rs
    symbols: [VacuumOptimizer, littered_ratio_segment, littered_vectors_index_ratio]
---

# 已删除点占位：删除后行内容如何处置

## 先讲个场景

你对一个已经灌了几百万向量的集合执行 Delete，删掉其中几万条。直觉上你会以为「删掉」等于「把这些向量从文件里抹掉、把后面的行往前挪」。但如果你打开段目录看那些 mmap 文件，会发现向量字节还在、行号还在，payload 的字段段也还在——删掉的点像一排空座位：编号没变，坐的人走了。查询确实再也查不到它们，可磁盘一点没省。

这不是 qdrant 偷懒，而是刻意的选择。向量文件、倒排索引与 HNSW 图都是按内部行号组织的大块连续结构，把中间一行挖空会让后面所有行的编号失效，图的邻居表、payload 索引的 posting list、id 映射全部要跟着重写。一次删除做这种搬移，代价与重建整个段相当。于是删除被拆成两件事：**逻辑上立刻不可见**（id 映射摘链、删除位图置位、版本戳归零），**物理上留给后台优化器慢慢清理**（vacuum 优化器重建段时把死行丢掉）。这一页讲删除这一刻段内到底改了什么、为什么向量字节不擦反而用零值占位、读路径靠哪两道闸门挡住已删行，以及优化器用什么比例判据决定「这个段值得重建」。

## 一句话职责

删除一个点时，`delete_point_internal` 走 `handle_point_version` 的版本校验后，调 id tracker 的 `drop_internal` 摘掉外部 id 到内部行号的映射并把该行版本置为 `DELETED_POINT_VERSION`（0），同时删除位图置位；向量行、payload 行与图节点都原地保留（向量文件的空洞在加载时由 `prefill_deleted` 用零向量补齐占位），读路径靠 `filter_deferred_and_deleted` 的删除位图与版本戳双重挡住已删行，物理清理由 `VacuumOptimizer` 在删除比例越过阈值时重建段完成。

## 机制是什么

### 删除是一次「标记」，不是一次「擦除」

`Segment::delete_point` 先用 `internal_id_with_behavior(point_id, WithDeferred)` 拿到点的最新内部行号（这里刻意用 `WithDeferred`，因为要删的是最新版本，不能删一个被遮蔽的旧 active 头）。拿不到就返回 `false`，表示点本来不存在。拿到后进入 `handle_point_version_and_failure`，它先检查段是否处于失败状态、需要恢复才能重试，再交给 `handle_point_version`：如果行上当前版本比这次操作的版本还高，说明已经有更新的写入，直接跳过；否则执行删除闭包，最后推进段版本并把新版本写回 id tracker。

真正动手的是 `delete_point_internal`。它先根据 `is_append_only_delete()` 分两条路：追加删除模式下只调 `drop_internal`，payload 行、字段索引 posting 全部原地不动，靠读路径的删除位图过滤；普通模式下则先 `clear_payload(internal_id)` 清 payload，再 `drop_internal` 摘映射、置版本。值得注意的是**向量删除被显式注释掉了**：源码里 `vector_storage.delete_vector(internal_id)` 那几行成了注释，理由是「之前把点删除传播到向量删除，结果有时会丢向量数据，因为控制不了段 flush 的先后顺序」。这一段历史注释是理解「为什么不擦文件」最直接的证据——不删向量不是没想到，而是踩过数据丢失的坑后主动关掉的。

### 行号是全局坐标，挖空会让所有对齐失效

一个段里，向量存储、HNSW 图、payload 索引、id 映射四份结构都用同一个内部行号（`PointOffsetType`）互相引用：向量文件第 N 行对应 id tracker 的第 N 个映射槽、图的第 N 个节点、payload 索引里 posting list 的第 N 项。这个对齐是段内所有随机访问的基石。如果在第 N 行删除时把后面的行往前挪，四个结构里的 N 之后所有引用都要同步改写——图邻居边、倒排表项、版本数组一个都不能漏。这不仅昂贵，而且在 mmap 文件上是原地改写，崩溃一致性很难保证。

保留占位让行号成为永不复用的坐标：删除只把第 N 行标记为死，之后写入的新点拿到新的、更大的行号。行号 monotonic 增长这个性质，正是上一页 `deferred_internal_id` 水位线能成立的前提——如果行号会被回收重用，水位线划分的「前/后」就会错乱。

### 向量行填空：用零向量占位，而不是留着旧字节

删除后向量文件里第 N 行的字节怎么处理？源码给出的答案是「填成无效的零向量」。`prefill_deleted.rs` 的注释写得很清楚：给存储追加 `count` 个删除占位，占位内容无关紧要，因为每一项都会被标记为 deleted，所以直接用对应维度、对应元素类型的零向量。它的 `fill_dense` 构造 `vec![T::default(); dim]` 作为占位，通过 `update_from` 一次性写入并标记为 deleted。

这条填空逻辑用在两个场景：一是 `prefill_vector_storage` 在加载段时，发现 id tracker 的点数比向量存储里的向量数多（常见于「给已有段新增一个命名向量」，新向量没有那批点的字节），就补齐零向量并置删除位；二是从别的段批量搬运点（分片迁移、CoW 搬移）时，某些槽位在源段已被删除，目标段仍需为每个行号准备一个槽，于是用零向量占位。占位向量的值不参与任何距离计算——`is_deleted_vector(key)` 为真的行在扫描前就被过滤掉了，所以零值纯粹是为了让「第 N 行有 dim 个元素」这个物理布局保持成立。

<figure class="wiki-viz" data-viz="qdrant-deleted-tombstone-layout" data-kind="struct-layout" data-title="删除行在向量文件中的占位：行号槽位保留、向量字节换成零值、删除位与版本槽标记死亡"></figure>

### 删除位图是可见性的第一道闸门

每个 id tracker 维护一份 `deleted` 位图（`deleted_point_bitslice()` 返回 `&BitSlice`），`is_deleted_point(internal_id)` 就是查这一位。`PointMappingsRefEnum::filter_deferred_and_deleted` 把位图与延迟水位线合在一起过滤：没有水位线时，过滤条件是「删除位未置 + 未被延迟头遮蔽」；有水位线且行为是 `VisibleOnly` 时，过滤条件是「行号 < cutoff + 删除位未置」。也就是说，删掉的行和延迟的行走的是同一个过滤出口，都是在「枚举内部行号」这一层被统一挡掉，而不是在每个查询算子内部各写一遍。

`visible_scan_masks` 是同一语义的位图批量版本：它返回「水位线、删除位图、遮蔽位图」三个掩码，让全范围扫描按词（word）批量收割活跃行，而不是逐点判断。HNSW 搜索的候选过滤、payload 索引的 posting 遍历都走这套掩码——删除点在进入距离计算之前就被剔除，所以向量字节是什么根本不会被读到。

### 版本戳是第二道闸门，专管「删后重写」的时序

光有删除位图还不够，因为删除之后同一个 id 可能被重新写入。qdrant 的版本戳（WAL 序号）在这里充当第二道闸门：删除时 `drop_internal` 把该行版本置成 `DELETED_POINT_VERSION`（常量值 0），注释特意说明「版本为 0 不代表这个点一定被删了」——它有别的用途，但删除一定用它。删后重写走 `handle_point_version`：如果重写操作的版本低于当前行版本就跳过。删除把版本归零，恰好像是「把这一行的时钟清零」，让任何更新的写入都能生效，而旧版本的操作在重放时因为版本更低被跳过。

这就是 f04 里讲过的「删后重写靠高版本生效」与这一页的交叉点：删除位图管「现在可见不可见」，版本戳管「重放时谁生效」。两道闸门缺一不可——只看位图会让删后重写的新版本也被挡住，只看版本会让被删的行在扫描时漏出来。

## 数据结构长什么样

### 删除牵动的四份结构

| 结构 | 删除时的变化 | 是否擦除内容 |
|---|---|---|
| id 映射（外部→内部 BTreeMap） | `drop_internal` 摘掉映射，标签从 active/deferred 轨移除 | 映射项删除，行号槽保留 |
| id tracker 版本槽 | `set_internal_version(internal_id, DELETED_POINT_VERSION)` | 归零为 0 |
| id tracker 删除位图 | 对应行置 1，`deleted_point_count` 加一 | 位图置位 |
| 向量存储 | 普通模式不碰；补点时 `prefill_deleted` 填零向量占位 | 不擦旧字节或填零 |
| payload 存储与字段索引 | 普通模式 `clear_payload`；追加删除模式原地不动 | 追加模式保留 |
| HNSW 图 | 不删除节点，靠位图在搜索时跳过 | 图结构不动 |

这张表解释了一个常见困惑：为什么删了几万点、向量文件大小纹丝不动。因为向量文件与图文件在删除路径上根本没有被打开写入——它们只在优化器重建段时被重新生成。

### 删除位图与向量删除位图是两回事

id tracker 有 `deleted_point_bitslice()`，向量存储也有 `deleted_vector_bitslice()`（`VectorStorageEnum` 对每种存储实现分派）。前者记「点被删」，后者记「向量被删」，后者服务于 `delete_vector` 这种只删某个命名向量的操作——一个点有多个命名向量时，可以只让其中一路向量失效而不删点本身。点删除路径上，源码把「传播到向量删除」的代码注释掉了，所以两者通常各自独立。读路径按点取向量时，`is_deleted_vector(point_offset)` 为真的向量会被当作缺失处理。

`available_point_count()` 的默认实现是 `total_point_count() - deleted_point_count()`，`deleted_point_count()` 由 id tracker 统计删除位数。「删掉的点还占 total」这件事直接体现在这里：`is_empty` 用 `total_point_count() == 0` 判断，所以一个只有墓碑的段不算空——这关系到恢复时是否保留它的版本信息。

### 追加删除模式的两条路

`delete_point_internal` 用 `is_append_only_delete()` 分流。追加删除模式下，它只调 `drop_internal`，payload 行与字段索引 posting 全部不动，靠删除位图过滤，版本 tracker 也不推进；普通模式则多一步 `clear_payload` 和一次 `version_tracker.set_payload(op_num)`。两条路都最终调用 `drop_internal` 完成三件事：从映射里摘除外链、把删除变更压进 `pending_mappings`（追加段要落盘的增量）、把版本槽置为 `DELETED_POINT_VERSION`。追加模式的存在说明「墓碑化」本身也能保持文件追加写，不需要随机改写。

### 一个删除位图位对应三个计数视角

| 计数 | 含义 | 删除点是否计入 |
|---|---|---|
| `total_point_count` | 映射表里的槽位总数 | 计入 |
| `deleted_point_count` | 删除位图中置位的数量 | 就是它 |
| `available_point_count` | 总数减删除数 | 排除 |

代理段再叠一层：`ProxySegment` 维护 `deleted_deferred_count`，把代理侧删掉的延迟点与冻结段内的删除数合起来，在 `available_point_count_without_deferred` 里用 `saturating_sub` 扣掉。这些计数是下一页 `available_point_count` 系列的来源——删除比例正是从这些数算出来的。

<figure class="wiki-viz" data-viz="qdrant-deleted-bitmap-state" data-kind="collection-state" data-title="删除位图此刻标记的死行集合：位图置位即不可见，而向量与 payload 物理仍在"></figure>

## 怎么实现的

### 第一步：删前先定位最新版本，而不是任意版本

`Segment::delete_point` 用 `WithDeferred` 语义取内部行号，是为了处理「同一个外部 id 既有 active 头又有延迟头」的情况。如果按 `VisibleOnly` 取，会拿到老的 active 行，删掉它却留下延迟区里的新版本——用户以为删了，优化后新版本又冒出来。源码用 `WithDeferred` 保证删的是头部最新的那一行。这是删除与上一页延迟机制的直接交叉点。

### 第二步：版本校验挡住乱序重放

`handle_point_version` 检查当前行版本是否大于操作版本，大于就返回 `Ok(false)` 跳过。这个判断让 WAL 重放、副本同步带来的乱序操作不会把新数据覆盖成旧的。删除闭包执行成功后，`bump_segment_version` 推进段版本，再把新版本写回内部行——删除写回的是 `DELETED_POINT_VERSION`，等于 0。

### 第三步：drop_internal 完成摘链、记账与归零

`drop_internal` 三步走：先从映射中取出外部 id 并 `mappings.drop(external_id)` 摘除外链；把删除变更压入 `pending_mappings` 的锁保护的队列，供追加段 flush 落盘；最后 `set_internal_version(internal_id, DELETED_POINT_VERSION)` 归零版本。若这个行号落在延迟区，`drop` 还会同步更新 `deferred_deleted_count`，有双重删除保护。至此逻辑删除完成，点在查询里立刻消失。

### 第四步：普通模式清 payload，向量不动

非追加模式下，`delete_point_internal` 先 `payload_index.borrow_mut().clear_payload(internal_id)` 清 payload 与字段索引，再走删除，最后 `version_tracker.set_payload(op_num)`。向量存储这一步完全不碰——那段被注释掉的 `delete_vector` 传播就是证据。追加删除模式连 payload 都不清，靠位图过滤让所有附属结构原地保留。

### 第五步：读路径用两套掩码挡住死行

`filter_deferred_and_deleted` 对逐点遍历的迭代器应用删除位图与遮蔽位图；`visible_scan_masks` 对全范围扫描返回词级掩码。HNSW 搜索的候选过滤、payload 索引的 posting 遍历、Retrieve 按行读取都经过这两套掩码之一。删除行的向量字节即使还在文件里，也不会进入距离计算——这就是「标记即可见性」的完整闭环。

### 第六步：加载与搬运时用零向量补洞

`prefill_vector_storage` 在段加载时发现点数多于向量数，调 `prefill_deleted_entries(point_count)` 补删除位；向量侧由 `prefill_deleted.rs` 的 `fill_dense` / `fill_turbo` 等函数按存储类型填零向量。批量搬运（分片传输、CoW）时，`segment_constructor/batched_reader.rs` 也用同样的占位逻辑给源段已删除的槽准备目标槽。填空是物理布局的补齐，不改变逻辑可见性——那些槽的删除位仍然是置位的。

### 第七步：vacuum 优化器决定何时物理回收

`VacuumOptimizer` 用两个判据找最该重建的段。`littered_ratio_segment` 算点级比例 `deleted_point_count / total_point_count`，要求总点数不小于 `min_vectors_number` 且比例大于 `deleted_threshold`。`littered_vectors_index_ratio` 算向量索引级比例：对每个已建索引的命名向量，取 `indexed_vector_count - available_vector_count` 作为索引里的删除数，除以 `indexed_vector_count`，取所有向量里最坏的一个，同样要求删除数达标且比例过阈值。两条判据分别照顾「点被删得多」和「某些命名向量的索引被删得空」两种情形。被选中的段交给优化器重建，死行才真正从新文件里消失。

<figure class="wiki-viz" data-viz="qdrant-deleted-vacuum-curve" data-kind="curve-plot" data-title="删除比例升高时的段有效率与 vacuum 触发阈值：越 littered 的段越值得重建"></figure>

## 一次操作里数据怎么变

拿一个有 4 个点的段（行号 0–3，点 B 在行号 1）执行删除，再看真空重建。

| 步 | 动作 | 行号 1 映射 | 行号 1 版本 | 删除位 | 向量字节 | 查询可见 |
|---|---|---|---|---|---|---|
| 0 | 删除前 | ext B → 1 | 100 | 0 | 原值 | 可见 |
| 1 | `delete_point` 定位行号 1 | 不变 | 100 | 0 | 原值 | 可见 |
| 2 | 版本校验（100 ≤ op 101） | 不变 | 100 | 0 | 原值 | 可见 |
| 3 | `drop_internal` 摘映射 | 映射已删 | 0 | 1 | 原值 | 不可见 |
| 4 | `clear_payload`（普通模式） | — | 0 | 1 | 原值 | 不可见 |
| 5 | 读路径过滤 | — | 0 | 1 | 不被读取 | 不可见 |
| 6 | 删后重写 B（版本 102） | 新映射 → 行号 1 | 102 | 0 | 新值 | 可见 |
| 7 | vacuum 选中并重建 | 新映射 → 新行号 | 102 | 0 | 新值 | 可见 |

第 3 步是分水岭：映射一摘、位一置，点就从所有查询里消失，而向量字节和 payload 的字段段还留在原地。注意删除位图与版本槽是同时被改写的：位图让当下的所有读路径立刻跳过这一行，版本归零则保证 WAL 重放、副本同步带来的旧操作不会再把墓碑「救活」。两道闸门一个管现在、一个管重放时序，缺任何一道都会在特定时序下让已删数据重新出现。

第 6 步展示了版本闸门的妙处——重写 B 因为删除时版本归零，新版本 102 顺利生效，点重新可见。这里有个容易被忽略的细节：追加段里重写通常会分配一个全新的、更大的行号，老墓碑行继续留着；而 version tracker 会记录这次写入的新版本，读路径按外部 id 解析时拿到的是新行，老墓碑行只是永远不再被引用。也就是说「删后重写」并不是把墓碑原地复活，而是另起一行、让新版本在解析时胜出。

第 7 步里只有 vacuum 重建才会真正丢弃死行；在此之前，文件里始终躺着墓碑。重建过程会把所有活行重新紧凑地写进新段，老墓碑行占用的空间才被释放——这也是「删除不立即省磁盘」的根本原因。

### 追加删除模式与普通模式的差异

| 项目 | 追加删除模式 | 普通模式 |
|---|---|---|
| payload 行 | 保留 | `clear_payload` 清除 |
| 字段索引 posting | 保留 | 同步清除 |
| version_tracker | 不推进 | `set_payload(op_num)` |
| 版本槽 | 归零 | 归零 |
| 删除位 | 置位 | 置位 |
| 可见性 | 位图过滤 | 位图 + payload 清除 |

两条路的一致性在于：无论哪条，逻辑可见性都靠删除位图与版本槽，物理数据的清理都推迟到优化器。差异只在「附属结构要不要当场清」——追加模式连清都不做，换取纯追加写。

## 关键取舍

### 取舍一：墓碑代替物理删除，换回行号稳定

物理删除会破坏「向量、图、payload、映射四份结构共用行号」的对齐，牵一发动全身。墓碑方案让行号永不复用，删除变成 O(1) 的位图置位与映射摘链。代价是磁盘空间与索引规模短期不减，删除越多越浪费——这正是 vacuum 优化器存在的理由。

### 取舍二：向量填零占位，而不是留旧字节

留旧字节也可以（反正不会被读到），但 `prefill_deleted` 选择填对应类型的零向量，让「每个行号都有 dim 个元素」这个物理布局在任何存储类型下都成立，避免某些实现读到未初始化内存或不定长残片。代价是补洞时要真的写一遍零值，批量导入中途有额外写入开销。

### 取舍三：不传播点删到向量删

源码注释明确说这是踩过坑后的回退：传播删除时因为控制不了 flush 顺序会丢向量数据。关掉传播让点删除与向量删除解耦，安全性上升，代价是 `delete_vector` 这种「只删某一路命名向量」的能力与点删除不再自动联动，调用方要显式使用。

### 取舍四：删除比例双判据

点级比例与向量索引级比例分别覆盖「整个段删得多」和「某个命名向量索引删得空」。只用一个会漏掉多命名向量场景里局部索引退化的情况。代价是判据变复杂，排障时要先确定是哪一条触发的。

## 边界与常见误解

**误解一：以为删除会把向量从文件里抹掉。** 不会。普通模式下 `delete_vector` 的传播被注释掉了，向量字节原地保留；追加删除模式连 payload 都不清。真正移除死行发生在 vacuum 重建段时。

**误解二：以为删除位为 1 就永远不可见。** 删后重写同一个 id 会分配新行号（或复用归零版本的槽）并写入新数据，新版本胜过归零的删除版本，点重新可见。删除位挡的是旧行，不是这个 id 的生命周期。

**误解三：以为 `DELETED_POINT_VERSION`（0）表示这个点一定被删了。** 源码注释明确说「版本为 0 不代表点一定被删」。它是删除时写入的哨兵值，但别的地方也可能出现 0，判断删除要看删除位图而不是版本值。

**误解四：以为 id tracker 的删除位图与向量存储的删除位图是一回事。** 不是。前者管点的可见性，后者管单个命名向量的可见性，向量存储对每种 `VectorStorageEnum` 变体各自实现 `is_deleted_vector`。点删除默认不触碰后者。

**误解五：以为占位向量会被算进搜索结果。** 不会。占位行的删除位已置位，`filter_deferred_and_deleted` / `visible_scan_masks` 在进入距离计算前就把它剔除了，零向量的数值不参与任何相似度计算。

**误解六：以为只有删除点才会产生死行。** 给已有段新增命名向量时，那批点在新向量里没有字节，`prefill_vector_storage` 也会补删除位与零向量；分片搬运时源段已删的槽同样产生占位。死行不只来自 Delete 操作。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/segment/segment_ops.rs` | `delete_point_internal` | 删除主体：分流追加模式、清 payload、摘链 |
| `lib/segment/src/segment/segment_ops.rs` | `handle_point_version` | 版本校验：低版本操作被跳过 |
| `lib/segment/src/id_tracker/mutable_id_tracker/mod.rs` | `drop_internal` | 摘映射、压删除变更、版本归零 |
| `lib/segment/src/id_tracker/id_tracker_base/trait_def.rs` | `DELETED_POINT_VERSION` | 删除时写入的零版本哨兵 |
| `lib/segment/src/id_tracker/id_tracker_base/point_mappings_ref.rs` | `filter_deferred_and_deleted` | 删除位与遮蔽位的逐点过滤出口 |
| `lib/segment/src/vector_storage/prefill_deleted.rs` | `fill_dense` | 用零向量补删除槽的物理占位 |
| `lib/segment/src/vector_storage/vector_storage_base.rs` | `is_deleted_vector` | 单向量删除位查询 |
| `lib/shard/src/optimizers/vacuum_optimizer.rs` | `littered_ratio_segment` | 点级删除比例判据 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`delete_point_internal`、`drop_internal`、`prefill_deleted` 与真空优化器的出处。
- [Qdrant 存储概念文档](https://qdrant.tech/documentation/concepts/storage/)：段、向量存储与优化重建的背景。
- [Qdrant 官方文档：优化器](https://qdrant.tech/documentation/guides/optimize/)：删除比例阈值与真空优化的触发条件。
- [HNSW 论文](https://arxiv.org/abs/1603.09320)：为什么删除节点在图索引里代价高昂，通常靠掩码跳过。

## 与主核 / AI 的关系

主核（`engine/db/`）同样要在「删除要快」与「行号/页内偏移要稳定」之间取舍，这一页有五条经验。

1. **墓碑是删除的常见正确解。** 把「不可见」与「物理回收」拆开，让删除 O(1)、回收批量化。给 agent 设计删除路径时，默认先考虑墓碑，而不是就地擦除与搬移。

2. **别让删除传播成一堆连锁改写。** qdrant 关掉点删到向量删的传播，是因为控制不了 flush 顺序会丢数据。给 agent 写级联删除时，要问清每一级写入的持久化顺序有没有保证。

3. **占位值只要布局合法就行。** 零向量占位不是为了「算一个合理的距离」，而是为了让定长布局永远成立。给 agent 写补洞逻辑时，明确区分「内容有意义」与「内容无关、只为对齐」两种占位。

4. **可见性要用多道闸门共同表达。** 删除位图管当下、版本戳管重放时序。任何单一闸门都有盲区——给 agent 设计软删除时要同时考虑「现在读不到」与「将来重放不复活」。

5. **物理回收要有明确判据。** `deleted_threshold` 与 `min_vectors_number` 双判据让 vacuum 不盲目跑。给 agent 写后台清理任务时，把「何时值得做」写成可观测的比例，而不是定时乱跑。

---
project: qdrant
feature: deferred-internal-id
title: 延迟点水位线：未建图的点先写入后对读隐藏
page_type: feature
schema_version: 2
refs:
  - path: lib/common/common/src/types.rs
    symbols: [DeferredBehavior, VisibleOnly, WithDeferred, with_deferred_points]
  - path: lib/segment/src/id_tracker/point_mappings.rs
    symbols: [PointMappings, internal_id_with_behavior, iter_internal_with_behavior, deferred_deleted_count]
  - path: lib/segment/src/segment/read_view/deferred.rs
    symbols: [deferred_point_count, has_deferred_points, point_is_deferred, available_point_count_without_deferred]
  - path: lib/shard/src/optimizers/config.rs
    symbols: [get_deferred_points_threshold_bytes]
  - path: lib/shard/src/optimizers/indexing_optimizer.rs
    symbols: [IndexingOptimizer]
  - path: lib/shard/src/optimize.rs
    symbols: [deduplicate_points, deferred_point_ids]
---

# 延迟点水位线：未建图的点先写入后对读隐藏

## 先讲个场景

你给一个集合打开 `prevent_unoptimized`，然后一次性灌进几十万条向量。这个开关的意图是「别让后台优化在导入过程中反复重建索引」——每次重建都要把可追加段冻结成代理、新建临时段、合并，导入期间反复做这件事代价很高。但关闭优化立刻带来一个副作用：新写入的点全都落进可追加段的裸存储里，没有 HNSW 图。此时如果查询照常扫这些点，一次搜索就从「沿图走几十步」退化成「线性扫几十万条向量」，延迟直接爆掉。

qdrant 的解法不是「禁止写入」也不是「边写边建图」，而是给可追加段划一条**内部行号水位线** `deferred_internal_id`：水位线之前的点正常可读、已被索引覆盖；水位线之后的点照常写进向量存储、payload 和 id 映射，但对普通查询路径**暂不可见**。等后台优化终于跑起来、把这个段连同新点一起建成带 HNSW 图的只读段时，这些点才被「放出」。这一页讲这条水位线是怎么划的、读路径按什么规则跳过水位之后的点、优化器又是怎么知道「这个段有延迟点、必须建图」的，以及为什么隐藏是「按行号区间」而不是「逐点打标记」。

## 一句话职责

`deferred_internal_id` 是可追加段上的一个 `Option<PointOffsetType>` 水位线：内部行号大于等于它的点属于延迟点，写入照常落盘，但 `DeferredBehavior::VisibleOnly` 的读路径按行号把它们挡在结果外；`DeferredBehavior::WithDeferred` 的优化与迁移路径则能看到最新版本的点，用于建图、搬移和去重。水位线由 `get_deferred_points_threshold_bytes` 按索引阈值推导，优化器发现 `has_deferred_points()` 为真时强制为这个段建 HNSW 索引，优化完成后由 `deduplicate_points` 清掉旧版本。

## 机制是什么

### 水位线是一条行号边界，不是每个点的属性

`deferred_internal_id` 的类型是 `Option<PointOffsetType>`，`PointOffsetType` 是段内向量行号（u32）。它表达的是「从这一行开始往后都是延迟点」，而不是「这些点被标了 deferred 位」。判断某个点是否延迟，靠的是拿它的内部行号和水位线比大小：`point_is_deferred` 的实现先取 `deferred_internal_id()`，再用 `WithDeferred` 语义拿到该点在映射里的最新内部行号，最后判定 `appendable_flag && internal_id >= deferred_from`。

这个设计的关键收益是**读路径不需要逐点检查标记**：`iter_internal_with_behavior` 在 `VisibleOnly` 且存在水位线时，用 `iter_internal().take_while(|&id| id < cutoff)` 一行就切掉了所有延迟行。行号本身是递增分配的，所以「晚写入的点行号更大」是天然成立的不变式，水位线正好卡在导入开始的那一刻。代价是延迟状态绑死在物理行号上，只有可追加段才有意义——只读段的行号已经稳定、图也建好了，所以源码明确写着「Non-appendable segments always return `false`」。

### `DeferredBehavior` 是读路径的眼镜，不是点上的状态

`DeferredBehavior` 在 `lib/common/common/src/types.rs` 里只有两个变体：`VisibleOnly` 与 `WithDeferred`。前者是查询路径默认，只暴露每个外部 id 的可见版本、隐藏延迟变更与水位线之后的新插入；后者供优化器和迁移路径使用，暴露每个外部 id 的最新版本（可能落在延迟区），调用方自己按外部 id 去重。

两者对同一份映射的差别集中体现在 `apply` 方法上：`VisibleOnly.apply(cutoff)` 原样保留水位线，让下游按行号过滤；`WithDeferred.apply(cutoff)` 直接返回 `None`，等于关掉水位线过滤，让延迟行流过去。`with_deferred_points()` 则是一个布尔判断，供映射内部决定走哪条遍历分支。换句话说，**同一份磁盘数据在不同读者眼里呈现不同版本**，切换的开关是每次调用传进去的行为参数，而不是改写点上的字段。

### 双轨映射让同一个外部 id 同时有「旧版」和「延迟新版」

如果一个点在水位线之前已有一个可见版本，导入期间又对同一个外部 id 写了一条新版本，那么新版本会落到延迟区。这时 id 映射里同一个外部 id 会同时存在两个内部行号：`PointMappings` 为此维护了 active 轨（`external_to_internal_num_deferred` 之外那一套）和 deferred 轨（`external_to_internal_num_deferred`、`external_to_internal_uuid_deferred`）两张 BTreeMap，外加一个 `shadowed` 位图标记「这个 active 行号被延迟头遮蔽了」。

这样，`VisibleOnly` 读者看到的仍是老的 active 版本（延迟变更尚未生效），`WithDeferred` 读者拿到的是延迟头（最新版本），且遍历时用 `shadowed` 位图把被遮蔽的 active 行号剔掉，保证每个外部 id 只出现一次。`internal_id_with_behavior` 就是这套双轨语义的查询入口：按行为参数决定读 active 头还是延迟头。源码注释把这件事讲得很直白——延迟写在图建好前不能对普通读者生效，否则查询会读到「有 id、无索引」的新版本。

### 删除在延迟区里也要单独记账

延迟点仍然可以被删除。`PointMappings` 额外维护 `deferred_deleted_count`，表示水位线及以上被置删除位的槽位数，并随删除/恢复增量更新，这样算可见延迟点数时不必重扫位图。`SegmentReadView::deferred_point_count` 的公式是 `total_point_count - deferred_internal_id - deferred_deleted_count`：`has_deferred_points` 只看 `total_point_count > deferred_from`，即使延迟点全被删了也可能为真（源码特意注明这个反直觉之处）。代理段又叠了一层 `deleted_deferred_count`，在 `available_point_count_without_deferred` 里用 `saturating_sub` 扣掉代理侧删掉的延迟点。

### 阈值从哪里来：索引阈值加一个防膨胀上限

水位线不是随便挑的字节数，它由 `get_deferred_points_threshold_bytes` 推导。该函数只有在 `prevent_unoptimized == Some(true)` 时才返回 `Some`，否则返回 `None`（不启用延迟）。启用时基准是 `indexing_threshold_kb * BYTES_IN_KB`，但如果配置了 `max_segment_size_kb` 且大于 0，且索引阈值不是 `usize::MAX`（禁用索引的哨兵），就把阈值钳到 `min(indexing_threshold_kb, max_segment_size_kb)`。注释解释得很清楚：一个段一旦越过阈值就会持续延迟点直到优化，若不钳制，它可能长到超过段大小上限。禁用索引时阈值保持 `usize::MAX`，不动它。

<figure class="wiki-viz" data-viz="qdrant-deferred-cutoff-layout" data-kind="struct-layout" data-title="可追加段内按内部行号排布的延迟水位线：水位线之前可读、之后先写后藏"></figure>

## 数据结构长什么样

### 水位线落在哪些结构上

| 结构/字段 | 位置 | 作用 |
|---|---|---|
| `deferred_internal_id: Option<PointOffsetType>` | id 映射与段配置 | 水位线本体，`None` 表示没有延迟区 |
| `shadowed` 位图 | `PointMappings` | 标记 active 行号被延迟头遮蔽，`WithDeferred` 遍历时剔除 |
| `external_to_internal_num_deferred` / `external_to_internal_uuid_deferred` | `PointMappings` | 延迟轨映射：数值 id 与 UUID 各一张 BTreeMap |
| `deferred_deleted_count` | `PointMappings` | 水位线及以上已删除槽位数，增量维护 |
| `appendable_flag` | 段视图 | 只有可追加段才判定点为延迟 |

水位线在段加载时传给 id tracker：`segment_constructor_base` 的 `id_tracker.rs` 把 `deferred_internal_id` 交给 `MutableIdTracker::open`，`load_segment` 与建段路径都接收这个参数。映射在反序列化时会按水位线把外部映射拆成 active/deferred 两轨，并重建 `shadowed` 位图——持久化格式本身没变，拆轨是打开时按水位线算出来的。

### 双轨映射的三个组成部分

`PointMappings` 源码里，active 头与延迟头分别落在两套 BTreeMap：`external_to_internal_num_deferred`、`external_to_internal_uuid_deferred` 专存延迟轨（数值 id 与 UUID 各一张），active 轨则是另外两张对应的映射。加上 `shadowed` 位图，三者配合表达「同一个外部 id 的两个版本谁生效」：`shadowed` 在某个 active 行号上置位，表示它的外部 id 已有一个延迟头，普通读者不该再看到这个旧的 active 行。

`internal_id_with_behavior` 按行为参数决定读哪条轨：`VisibleOnly` 只查 active 头，`WithDeferred` 优先查延迟头、没有再回落到 active 头。源码注释举的例子很直观——cutoff 设为 5，先在行号 2 写 active、再在行号 7 写 deferred，那么 `VisibleOnly` 拿到 2，`WithDeferred` 拿到 7。`drop` 一个点时两条轨都要摘除，避免延迟头被删后旧 active 变成孤儿。

### `deferred_deleted_count` 为什么单独维护

延迟点被删除时，删除位图照常置位，但「水位线及以上有多少删除位」如果每次都扫描位图会随段增大而变贵。因此 `PointMappings` 维护 `deferred_deleted_count`：切水位线时用 `count_ones()` 统计一次，之后每次在延迟区置删除位就加一、从墓碑恢复就减一。测试 `deferred_deleted_count_matches_deleted_bits` 专门断言这个增量账与直接扫描位图的结果一致。代理段再叠一层 `deleted_deferred_count`，两者相加才得到「整个 holder 视角下删掉的延迟点数」。

### `DeferredBehavior` 的 apply 规则

`lib/common/common/src/types.rs` 里 `DeferredBehavior::apply` 只有两条分支：`VisibleOnly` 原样返回传入的 `deferred_internal_id`（保留水位线供下游过滤），`WithDeferred` 恒返回 `None`（关掉水位线，让延迟行流过去）。`with_deferred_points()` 则是 `matches!(self, WithDeferred)`，供映射和遍历函数决定走双轨合并还是单轨。这两个方法合起来就是「同一份数据两种读者」的全部开关逻辑，不改动任何点本身。

### 三种「点数」各自 excludes 什么

| 方法 | 口径 | 延迟点是否计入 |
|---|---|---|
| `available_point_count` | 排除软删除点 | **计入**延迟点 |
| `deferred_point_count` | 未删除的延迟点数 | 就是它自己 |
| `available_point_count_without_deferred` | `available_point_count - deferred_point_count` | **排除**延迟点 |

`is_empty` 用的是 `total_point_count() == 0`，注释明确「哪怕点全被删了也不算空」，因为删除版本在恢复时可能重要。这与「延迟点不算可用」是两套口径，混用会得出「段里有延迟点但 `is_empty` 为 false」这种看似矛盾、实则正确的结果。

<figure class="wiki-viz" data-viz="qdrant-deferred-promote-steps" data-kind="step-machine" data-title="新点从落入水位线之后、到优化建图后被放出：写入与可见被拆成两步"></figure>

## 怎么实现的

### 写入侧：点照常落盘，行号越过水位线就进入隐藏区

延迟不是「推迟写」，而是「推迟可见」。upsert 走正常的 WAL 与段写入路径，向量、payload、版本戳都真实写进可追加段，id 映射按新行号链接。当 `get_deferred_points_threshold_bytes` 算出的阈值生效时，段配置带上水位线，新建或加载的 id tracker 以这个水位线拆轨；一旦新点的内部行号 `>= cutoff`，它就进 deferred 轨，普通查询的 active 轨看不到它。对同一个外部 id 的重复写入会遮蔽旧 active 行号，而不是覆盖它——旧版本留着，等优化时再按版本去重。

### 读侧：按行号切一刀，而不是逐点打标记

`VisibleOnly` 路径的核心在 `iter_internal_with_behavior`：有水位线时 `take_while(|&id| id < cutoff)`，一行截断所有延迟行；`internal_id_with_behavior` 只返回 active 头；`read_range`、`read_filtered`、`retrieve` 等入口统一带 `deferred_behavior` 参数。因为 id 遍历是有序的，这个截断是 O(1) 的边界判断加上遍历本身的成本，没有额外的位图扫描。读侧拿到的老版本与磁盘上真实的「最新一行」可以不一致，这正是延迟语义想要的：图没建好之前，不把新版本暴露给查询。

### 优化器侧：有延迟点就必须建图

`IndexingOptimizer` 在 `check_condition` 里先取 `has_deferred_points = segment.has_deferred_points()`，然后对每个命名向量算 `is_big_for_index`、`is_big_for_mmap`；只要 `optimize_for_index || optimize_for_mmap || has_deferred_points` 任一成立就返回 `true`。这条逻辑很关键：**即使段还没到索引阈值，只要有延迟点，就要被优化成带 HNSW 图的新段**，否则延迟点永远没有机会变成可见。优化器注释直接写了这件事：有延迟点时要建 HNSW 索引才能把它们提升出来。

### 建段侧：临时段和新段都继承同一条水位线

`SegmentOptimizer::temp_segment` 与 `optimized_segment_builder` 相关路径都从 `threshold_config().deferred_internal_id` 取值，传给 `build_segment`。也就是说，优化过程里新建的临时段、代理背后的新段，都带着同一条水位线——在优化完成、延迟点被真正提升之前，它们不会突然对 `VisibleOnly` 读者可见。优化构建阶段 `SegmentBuilder` 用 `WithDeferred` 解析点，把每个外部 id 的最新版本搬进新段；这里的 `debug_assert!(false, "...points were resolved with merged_points")` 说明构建器预期所有点已在合并阶段解析完， dedup 守卫只是兜底。

### 放出侧：优化换段后按版本去重

`optimize.rs` 在换段之后做一件专门针对延迟点的事：从各代理收集 `deferred_point_ids()` 去重成集合，按 100 个一批调 `deduplicate_points`。注释说明这批点「在优化后大多会变得可见」，所以要把它们在优化段里的旧版本删掉；也存在优化后仍是延迟状态的情况，去重逻辑同样覆盖——只删更老的版本。配合 `register_segment_drop` 把代理删除注册成 post-flush 动作，保证 WAL 在代理保护的水位被刷盘追上之前不会确认过头，重启时能重放删除。这一步是「先写后放」的收口：新版本随新段可见，老版本被清掉，段回到无延迟状态。

<figure class="wiki-viz" data-viz="qdrant-deferred-read-fork" data-kind="flow-chart" data-title="读请求按行号与行为参数分流：水位线之前的点放行、之后的点对 VisibleOnly 跳过"></figure>

## 一次操作里数据怎么变

拿一个可追加段（行号 0、1、2 已建图可读），水位线设为 3，随后导入两个点（行号 3、4），再看优化结果。

读侧与写侧在这一段里的分工也有值得展开的地方：写侧只负责把行写进向量存储、payload 和 id 映射，它从不检查「这个行号是否越过了水位线」——越线只是事后的判定结果，不是写入时的一道关卡。这意味着导入路径的代码完全不需要知道延迟机制的存在，水位线对写入是透明的。真正的分支发生在读取入口：每个读方法签名里都带一个 `deferred_behavior` 参数，由上层决定这次调用是普通查询还是优化器/迁移。普通查询默认 `VisibleOnly`，优化搬移显式传 `WithDeferred`。同一个段、同一份磁盘文件，因为传入的行为不同，呈现出两个不同的点集合——这套设计把「可见性策略」变成了调用参数，而不是段的状态位。

| 步 | 动作 | 行号 0–2 | 行号 3–4 | `VisibleOnly` 可见 | `WithDeferred` 可见 |
|---|---|---|---|---|---|
| 0 | 设水位线 = 3 | 已建图可读 | 空 | 3 个老点 | 3 个老点 |
| 1 | 导入点 A、B | 不变 | 写入行号 3、4 | 仍 3 个 | 5 个 |
| 2 | 对行号 1 的同 id 再写一次 | 行号 1 被遮蔽 | 新版本在行号 4 | 仍看行号 1 | 看行号 4 |
| 3 | 优化器看到 `has_deferred_points` | — | — | 仍 3 个 | 选这个段优化 |
| 4 | 建带 HNSW 的新段、换段 | — | 搬入新段 | 切换后 5 个 | 5 个 |
| 5 | `deduplicate_points` | 行号 1 老版本删除 | 最新版本保留 | 5 个 | 5 个 |

第 1、2 步是延迟语义最直观的地方：磁盘上已经有 5 行甚至 6 行数据，但 `VisibleOnly` 读者始终只看到 3 个老点。第 3 步的 `has_deferred_points` 只看「总点数是否越过水位线」，即使延迟点全被删也可能为真，因此优化器会偏保守地选这个段。第 5 步之后，段里留下的是每个外部 id 的最新版本，水位线失去意义，新段成为普通只读段。

### 两种行为在同一份数据上的差异

`WithDeferred` 读者拿到的是「最新版本」，但它必须自己做按外部 id 去重：双轨映射里同一个 id 可能同时有 active 头和延迟头，`shadowed` 位图正是为这一去重服务的。`VisibleOnly` 读者不需要去重——它只走 active 轨，天然每个 id 一次。这解释了为什么查询路径默认 `VisibleOnly`（便宜、结果稳定），而迁移与优化路径显式传 `WithDeferred`（要看到全部在途变更，宁可多付去重成本）。

## 关键取舍

### 取舍一：先写后放，而不是边写边建图

边写边建图会让每次导入都被优化器打断，冻结段、建代理、合并，代价高昂。延迟方案让写入全速落盘，只在后台优化时一次性建图。代价是这段时间内新数据查不到——这对「批量导入后再查」的场景可接受，对「写入即可见」的场景则要求把 `prevent_unoptimized` 关掉。

### 取舍二：按行号隐藏，而不是按点标记

按行号切一刀让读路径的过滤退化成一次边界比较，不需要给每个点维护可见性位。代价是延迟状态与物理布局强绑定：只有 appendable 段能承载延迟区，段一旦转成只读、行号重排，水位线就不再适用。这也解释了为什么 `point_is_deferred` 要同时检查 `appendable_flag`。

### 取舍三：同一份数据两种读者，而不是复制两份

双轨映射 + 行为参数让优化器看到最新版本、查询看到稳定旧版本，不必为了「建图期间的可见性」复制一份数据。代价是映射结构复杂：两张延迟 BTreeMap、一个 `shadowed` 位图、`deferred_deleted_count` 增量账，任一处更新遗漏都会让两种读者看到不自洽的状态。

### 取舍四：阈值钳到段大小上限

延迟阈值默认等于索引阈值，但 `get_deferred_points_threshold_bytes` 用 `min(indexing_threshold_kb, max_segment_size_kb)` 钳制，防止持续延迟的段无限膨胀。代价是当段大小上限低于索引阈值时，延迟会更早触发，后台优化更频繁——这是用更多优化换空间上限的确定性。

## 边界与常见误解

**误解一：以为延迟点没写进磁盘。** 恰恰相反，向量、payload、版本戳都正常落盘，只是对 `VisibleOnly` 读路径隐藏。真正推迟的是「可见性」和「建图」，不是写入。

**误解二：以为 `available_point_count` 会排除延迟点。** 不会。它只排除软删除点，延迟点计入其中；要排除延迟点得用 `available_point_count_without_deferred`，公式是可用点数减去 `deferred_point_count`。

**误解三：以为延迟点全被删了就没有延迟点了。** `has_deferred_points` 只看 `total_point_count > deferred_from`，与删除无关，源码明确注明「deferred point can be deleted and this function would still return `true`」。所以优化器仍可能选中这个段。

**误解四：以为水位线对只读段也生效。** 不生效。`point_is_deferred` 要求 `appendable_flag` 为真，只读段的行号已稳定、图已建好，源码注释写明非可追加段恒返回 `false`。

**误解五：以为 `WithDeferred` 会替调用方去重。** 它只是放开水位线、让延迟头流过来；同一个外部 id 的 active 头与延迟头都可能出现在遍历里，调用方要靠 `shadowed` 位图或 `deduplicate_points` 自己消重。

**误解六：以为水位线一旦设定就永远固定。** 它是优化器阈值派生的结果，随 `prevent_unoptimized`、`indexing_threshold_kb` 与 `max_segment_size_kb` 变化；`get_deferred_points_threshold_bytes` 在 `prevent_unoptimized != Some(true)` 时直接返回 `None`，也就是整个延迟机制没启用。

**误解七：以为 `deferred_internal_id` 是 segment.json 里手填的字段。** 它作为参数传给加载与建段函数，由优化器阈值推导，不是集合配置里由用户直接声明的项。源码里 `load_segment`、`build_segment`、`SegmentOptimizer::temp_segment` 都把它当外部传入参数接收。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/common/common/src/types.rs` | `DeferredBehavior` | 两种读者行为，`apply` 决定水位线是否生效 |
| `lib/segment/src/id_tracker/point_mappings.rs` | `PointMappings` | 双轨映射、shadowed 位图、延迟删除计数 |
| `lib/segment/src/segment/read_view/deferred.rs` | `deferred_point_count` | 由行数、水位线与删除数推出可见延迟点数 |
| `lib/shard/src/optimizers/config.rs` | `get_deferred_points_threshold_bytes` | 由 `prevent_unoptimized` 与段大小上限推导水位线 |
| `lib/shard/src/optimizers/indexing_optimizer.rs` | `IndexingOptimizer` | 有延迟点即强制建图 |
| `lib/shard/src/optimize.rs` | `deduplicate_points` | 换段后清掉延迟点的老版本 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`DeferredBehavior`、`PointMappings`、`get_deferred_points_threshold_bytes` 与索引优化器的出处。
- [Qdrant 优化与段文档](https://qdrant.tech/documentation/concepts/storage/)：段优化、HNSW 索引构建与可追加段的背景。
- [HNSW 论文](https://arxiv.org/abs/1603.09320)：图索引构建为什么不能与高频写入同路进行。
- [Rust `Option::take_while` 语义](https://doc.rust-lang.org/std/iter/trait.Iterator.html#method.take_while)：按行号截断延迟区的遍历原理。

## 与主核 / AI 的关系

主核（`engine/db/`）的批量导入同样面临「边写边建索引太慢」的困境，这一页有五条可迁移的经验。

1. **把「写入」和「可见」拆成两步。** 让 bulk load 全速落盘，再用一次后台构建统一提升可见性，比在写入路径上反复重建索引便宜得多。给 agent 设计导入通道时，要明确一个「数据开始可见」的提交点。

2. **能用区间边界就不用逐项标记。** 行号水位线让读路径的过滤变成一次比较，状态维护成本远低于给每个点打位。凡是「按时间/顺序分批生效」的场景，都值得先考虑区间方案。

3. **同一份数据可以有多种读者视图。** 查询要稳定旧版本、优化器要最新在途变更，用显式的行为参数切换，而不是复制数据或污染点上状态。这要求每种视图的去重责任写清楚。

4. **派生计数要增量维护并单独记账。** `deferred_deleted_count`、`shadowed` 位图都是为了避免每次重扫位图。给 agent 写计数逻辑时，能增量的就不要每次全量算，但要为「计数与底层状态不一致」留断言。

5. **阈值要有上限钳制。** 延迟阈值若不钳到段大小上限，持续导入的段会无限膨胀。任何「累积到阈值再处理」的策略都要回答「处理前它最大能有多大」。

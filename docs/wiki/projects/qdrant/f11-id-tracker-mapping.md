---
project: qdrant
feature: id-tracker-mapping
title: 外部 ID 到内部行号：id_tracker 双向映射表与版本槽
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/id_tracker/point_mappings.rs
    symbols: [PointMappings, PointIdType, internal_id_with_behavior, external_id, set_link, drop, internal_to_external, external_to_internal_num, external_to_internal_uuid, deferred_internal_id, shadowed, is_deleted_point]
  - path: lib/segment/src/id_tracker/id_tracker_base/trait_def.rs
    symbols: [IdTracker, IdTrackerRead, DELETED_POINT_VERSION, resolve_external_ids, internal_version, external_ids_batch, point_mappings]
  - path: lib/segment/src/id_tracker/mutable_id_tracker/mod.rs
    symbols: [MutableIdTracker, set_internal_version, set_link, drop_internal, internal_to_version, mapping_flusher, versions_flusher]
  - path: lib/segment/src/id_tracker/mutable_id_tracker/versions_storage.rs
    symbols: [VERSION_ELEMENT_SIZE, store_version_changes, load_versions, heal_versions_tail]
  - path: lib/segment/src/id_tracker/mutable_id_tracker/change.rs
    symbols: [MappingChange, MappingChangeType, DeleteVersioned]
  - path: lib/segment/src/id_tracker/mod.rs
    symbols: [MergedPointId, for_each_unique_point]
---

# 外部 ID 到内部行号：id_tracker 双向映射表与版本槽

## 先讲个场景

你通过 REST 写了一个点，`id` 是字符串形式的 UUID `"9b7a…"`，向量 128 维，payload 带一个 `city` 字段。第二天你用同一个 UUID 去取这个点，又用它做一次带 `city == "北京"` 过滤的搜索。客户端全程只认这个 UUID，它甚至不知道内部发生了什么。但 qdrant 的向量存储、payload 存储、HNSW 图都不存 UUID——它们只认一个自增的 `PointOffsetType`，也就是「内部行号」。

把用户给的外部 ID 翻译成内部行号，再把查询结果里的内部行号翻译回外部 ID，这件事由段的 `IdTracker` 承担。它不是一张表，而是**两张方向相反的表加一份版本数组**：`external_to_internal_num` / `external_to_internal_uuid` 负责正查，`internal_to_external` 负责反查，`internal_to_version` 按行号存每个点的最新操作序号。删除时，这三份结构都不会被立刻清空——正查表被摘掉、反查槽被 tombstone、版本槽被写成 `DELETED_POINT_VERSION`（值为 0），但物理数据和旧槽位都留在原地，等优化器回收。

这里有四个问题值得拆开讲。第一，为什么正查要用两张 `BTreeMap`（数字 ID 与 UUID 分开），反查却是一个 `Vec`？第二，为什么删除后不直接抹掉整行，而要留一个「悬空」的槽？第三，`u64::MAX` 这个哨兵值与 `deleted` 位图各管什么？第四，当段的写入Tile 跨过 `deferred_internal_id` 阈值时，同一外部 ID 怎么同时存在 active 与 deferred 两个头，读路径又怎么只挑最新那个？这一页就把这套「双向映射 + 版本槽 + 延迟可见」的机制拆干净。

<figure class="wiki-viz" data-viz="qdrant-id-tracker-bidirectional-graph" data-kind="graph-relate" data-title="外部 ID 与内部行号的正查/反查双向映射：两张 BTreeMap 与一个 Vec 互相指向"></figure>

## 一句话职责

`IdTracker` 把用户侧的 `PointIdType`（`NumId(u64)` 或 `Uuid`）翻译成段内的 `PointOffsetType`，也就是向量、payload 与图共用的内部行号，并从内部行号反查回外部 ID，同时按行号维护 `internal_to_version` 版本数组。这一层是段内所有读路径的公共入口：取点要先拿行号、搜索结果要翻回外部 ID、过滤条件里的 ID 列表也要先翻译，任何一次 ID 解析都要经过它。

写面上，`PointMappings` 用两张按类型分开的 `BTreeMap` 做正查、用一个 `Vec<PointIdType>` 做数组下标直达的反查，用 `deleted` 位图标记软删除，用 `shadowed` 位图处理 active/deferred 双头。读面上，`IdTrackerRead` 提供 `internal_id_with_behavior`、`external_id`、`resolve_external_ids` 等方法，把「外部→内部」「内部→外部」两个方向以及批量与单个两种粒度统一成一层接口；写能力单独放在 `IdTracker` 上，只读视图拿不到写入方法。版本数组 `internal_to_version` 与映射表配合，构成「有映射、有版本、有墓碑」的三重状态：删除就是在这三份结构上先做逻辑标记，把物理回收推迟给优化器。

## 机制是什么

### 两张表反向指：正查靠 BTreeMap，反查靠 Vec 下标

`PointMappings` 的正查字段是四张映射：`external_to_internal_num`、`external_to_internal_uuid` 是 active 头，`external_to_internal_num_deferred`、`external_to_internal_uuid_deferred` 是 deferred 头。数字 ID 与 UUID 分开存，是因为 `PointIdType` 本身就是 `NumId(u64) | Uuid(Uuid)` 的枚举，两种键类型无法塞进同一张 `BTreeMap`——分开之后每次正查只查一张表，不需要在键上包一层枚举做比较。`internal_id_active` 按 `match external_id` 分支，数字走 `external_to_internal_num.get(num)`，UUID 走 `external_to_internal_uuid.get(uuid)`，都是对数级查找。

反查方向是 `internal_to_external: Vec<PointIdType>`。这是一个按内部行号索引的**稠密数组**：第 `n` 个槽存第 `n` 号行对应的外部 ID。为什么反查不用哈希表而用数组？因为向量存储、payload 存储与 HNSW 图都按内部行号连续寻址，给定一个行号，必须在常数时间拿到它对应的外部 ID 用于返回结果——数组下标就是最直接的一次内存访问，没有哈希计算、没有冲突链。`IdTrackerRead::external_id` 的实现先查 `deleted` 位图，再从 `internal_to_external` 取槽，两步都是 O(1)。

两个方向的分工因此非常清楚：**取点（外部→内部）走树，返回 ID（内部→外部）走数组**。同一份数据存两遍，是为了让两个方向的访问复杂度都降到最低，代价是写入时要同时维护两张结构，一致性靠 `set_link` 一次调用保证。

### 版本数组按行号存，与映射表一起构成「带的映射」

`MutableIdTracker` 除了 `mappings: PointMappings`，还有 `internal_to_version: Vec<SeqNumberType>`。它和 `internal_to_external` 一样是按内部行号索引的稠密数组：`set_internal_version(internal_id, version)` 先把数组 `resize` 到 `internal_id + 1`（新槽填 0），再写入版本。落盘时，版本文件的布局是「每槽 8 字节，第 `n` 号行在第 `n * VERSION_ELEMENT_SIZE` 字节处」——文件长度本身就是提交标记，半截的尾部被 `heal_versions_tail` 截掉，因为那一槽从没被算作已提交。

`DELETED_POINT_VERSION` 是 0，源码注释特别说明「被赋予这个版本的点不一定被删除」——因为版本数组的新槽默认就是 0。删除点会把对应版本槽写成 0，但一个从未写入过的槽也是 0；区分「没用过」和「删过」靠的是映射表里有没有链接，以及 `deleted` 位图的对应位。

### 删除先摘链接、竖墓碑，物理槽留待回收

`PointMappings::drop(external_id)` 做四件事：从 active 与 deferred 两张正查表里都移除该外部 ID（一个被 shadow 的点会同时占两个头，所以两边都要摘）；把反查数组对应槽写成 `PointIdType::NumId(u64::MAX)` 哨兵；调 `tombstone_slot` 把 `deleted` 位图对应位置 1；返回原来 active 头优先的行号。注意这里**没有缩短 `internal_to_external` 数组**——哨兵值与 `deleted` 位图一起标记这个槽已失效，但行号本身仍然占用着数组下标。这正是「删除后映射表保留」的字面意思：行号不会被回收再利用，因为向量存储与图里那个槽可能还躺着数据，复用行号会让旧数据串到新点上。

`u64::MAX` 哨兵和 `deleted` 位图各司其职：哨兵填在反查数组里，保证即使有人绕过位图直接读槽，也不会得到一个合法的外部 ID（任何真实 NumId 都不会是 `u64::MAX`）；`deleted` 位图则是批量判断与统计的入口——`is_deleted_point`、`deleted_point_count`、`sample_ids` 的采样过滤都读它，位图比逐个检查哨兵快得多。

上层 `MutableIdTracker::drop` 再加上版本维度：`mappings.drop(external_id)` 拿到行号后，`set_internal_version(internal_id, DELETED_POINT_VERSION)` 把版本槽清零，同时把 `MappingChange::DeleteVersioned(external_id, version)` 追加进 `pending_mappings`，等 flush 时落盘。版本清零的意义是：即便物理数据还在，任何带版本检查的读路径都会认为这一行已经失效——这就是「悬空行号在清理前如何被版本挡住」。

<figure class="wiki-viz" data-viz="qdrant-id-tracker-struct-layout" data-kind="struct-layout" data-title="内存映射表按行存外部 ID 的存储布局：Vec 一行一槽与版本数组并排"></figure>

### deferred 阈值：同一外部 ID 的 active 头与 deferred 头

这是这套映射里最容易读错的一层。`PointMappings` 有 `deferred_internal_id: Option<PointOffsetType>`，含义是「内部行号 ≥ 这个阈值的点是延迟可见的」。它只出现在可追加段上，来自 `load_profile` 的 `segment_deferred_internal_id` 计算。同一外部 ID 可以同时拥有 active 头（行号 < 阈值）和 deferred 头（行号 ≥ 阈值）——比如一个点先写进可追加段拿到行号 5，随后又有一条更新写到行号 17（≥ 阈值），这时两张表里都有这个外部 ID 的条目。

`shadowed: BitVec` 就在这种情况下给 active 头打标：`new` 构造时遍历 deferred 表的键，若 active 表里也有同一个键，就把 active 行号对应的 `shadowed` 位置 1。读路径 `internal_id_with_behavior` 按 `DeferredBehavior` 分两种语义：`VisibleOnly` 只返回 active 头（查询路径看不到延迟写入），`WithDeferred` 优先返回 deferred 头（拿到最新写入），并靠 `shadowed` 位在遍历时跳过被遮蔽的 active 头，保证同一个外部 ID 只产出一次。这是 qdrant 在「不阻断写入的前提下保证读一致性」的关键：延迟可见的点在跟随者视图里暂时不可见，但一旦切换行为参数，最新版本立刻可取。

### 为什么删除要留槽：与优化器的协作

`for_each_unique_point` 在段合并时遍历多个段的所有 id tracker，把同一个外部 ID 的各份副本按版本取最高者，合成一个 `MergedPointId` 交给 `segment_builder`。源码注释写得很直白：若最高版本的副本是墓碑（`is_deleted = true`），就不产出这个点——否则优化过程中源段上新增的删除会被「复活」。而「没有版本的点」（flush 被打断）也被丢弃。这套逻辑的前提正是「删除后旧槽仍带着版本与墓碑标记存在」：优化器是唯一有机会真正回收这些行号的地方，在那之前，墓碑与版本 0 一直挡着读路径。

## 数据结构长什么样

### `PointMappings` 的字段全景

| 字段 | 类型 | 方向/作用 |
|---|---|---|
| `deleted` | `BitVec` | 按行号标记软删除；长度可与反查数组不等（长者多余位忽略，短者视为已删） |
| `internal_to_external` | `Vec<PointIdType>` | 反查：行号 → 外部 ID，数组下标直达；删除槽写 `NumId(u64::MAX)` |
| `external_to_internal_num` | `BTreeMap<u64, PointOffsetType>` | 正查 active：数字外部 ID → 行号 |
| `external_to_internal_uuid` | `BTreeMap<Uuid, PointOffsetType>` | 正查 active：UUID → 行号 |
| `external_to_internal_num_deferred` | `BTreeMap<u64, PointOffsetType>` | 正查 deferred：延迟可见的数字 ID 头 |
| `external_to_internal_uuid_deferred` | `BTreeMap<Uuid, PointOffsetType>` | 正查 deferred：延迟可见的 UUID 头 |
| `shadowed` | `BitVec` | active 行号的外部 ID 同时有 deferred 头时置位，读时跳过旧头 |
| `deferred_internal_id` | `Option<PointOffsetType>` | 行号分界线；≥ 此值的点延迟可见，只读段为 `None` |
| `deferred_deleted_count` | `usize` | 阈值以上的删除数增量维护，避免每次重扫 `deleted` 位图 |

`available_point_count` 把四张正查表的长度相加——被 shadow 的外部 ID 贡献两个槽，与它实际占着的两个非墓碑行号一致。`total_point_count` 包含软删点，`deleted_point_count` 用总数减去可用数。这一套计数口径贯穿段与集合的统计接口。

### `IdTracker` / `IdTrackerRead` 两层的接口切分

`IdTrackerRead` 是只读面：负责翻译与查询——`internal_id_with_behavior`（外部→内部，带 deferred 语义）、`external_id`（内部→外部）、`resolve_external_ids`（批量正查，回调流出）、`external_ids_batch`（批量反查）、`internal_version` / `internal_versions_batch`（版本）、`point_mappings`（迭代入口）、`is_deleted_point`、`sample_ids`（带种子随机采样，保证搜索结果不因采样抖动）。`IdTracker` 继承它，加上写入面：`set_link`、`drop`、`drop_internal`、`set_internal_version`、`mapping_flusher` / `versions_flusher`、`fix_inconsistencies`。

这个切分在后续 f13 还会登场——段的 `ReadSegmentEntry` / `SegmentEntry` 三层 trait 也是同样的思路：**只读能力是写能力的超集约束，写能力单独一层，调用方按能力选择接口**。读路径拿到 `&dyn IdTrackerRead` 就不可能误调写入方法，这是编译期保证，不是运行时检查。

### 版本文件的布局与提交标记

版本文件 `mutable_id_tracker.versions` 是稠密数组：每槽 `VERSION_ELEMENT_SIZE`（8 字节，`SeqNumberType` 的宽度），第 `n` 号行在第 `n * 8` 字节处。源码注释强调文件长度就是提交标记——绝不能预分配超前写入，否则读端与 `MutableIdTracker::open` 会把未写完整的槽当作已提交。扩容时跳过的槽填 0，读出来是 `DELETED_POINT_VERSION` 而不是「无版本」。`heal_versions_tail` 把不是 8 整数倍的尾部截掉：被截掉的是没人算作已提交的半截条目，留着只会把后续所有条目错位。

### 映射变更日志的编码

`MutableIdTracker` 不把 `PointMappings` 整表回写，而是把每次变更记成 `MappingChange` 追加进 `pending_mappings`，flush 时 `store_mapping_changes` 落盘。`MappingChange` 有六种编码：`InsertNum`、`InsertUuid`、`DeleteNum`、`DeleteUuid`、`DeleteNumVersioned`、`DeleteUuidVersioned`，对应 `MappingChangeType` 的 1–6 字节标签。带 `Versioned` 后缀的变体来自 `DeleteVersioned`，它带着删除操作的版本号，只有「门控删除」的跟随者才关心，其他参与者把它当普通删除。加载时 `load_mappings` 重放日志、按外部 ID 去重，只保留最新版本——日志因此可能无限增长，靠优化器 vacuum 段落时重置。

<figure class="wiki-viz" data-viz="qdrant-id-tracker-delete-tombstone-state" data-kind="state-diff" data-title="删除前后映射表的两种状态：活槽、墓碑槽与哨兵值"></figure>

## 怎么实现的

### 第一步：正查——`resolve_external_ids` 一次遍历批量翻译

读路径从不直接摸 `external_to_internal_*` 表，而是调 `IdTrackerRead::resolve_external_ids`：它接收一个外部 ID 迭代器与一个 `DeferredBehavior`，逐个调 `internal_id_with_behavior`，翻译成功的就把 `(外部 ID, 内部行号)` 喂进回调，找不到的直接跳过、不触发回调。这个「批量进 / 回调出」的形状让调用方零中间分配：向量检索把 ID 流翻成行号、payload 过滤把条件里的 ID 列表翻成 bitset、分段更新把批次里的 ID 翻成槽位，全都走同一个入口。`IdTrackerEnum` 与 `ReadOnlyIdTrackerEnum` 这两个枚举把四种实现（mutable / immutable / in-memory / disk）的 `resolve_external_ids` 统一分派，调用方不需要知道自己面对的是哪种 tracker。

### 第二步：反查——`external_id` 先查墓碑再取数组槽

`PointMappings::external_id(internal_id)` 只有三行：先 `deleted.get(internal_id)?` 判断该行是否已删（返回 `None` 表示行号越界或已删），再从 `internal_to_external.get(internal_id as usize)` 取槽并转成 `PointIdType`。带 `?` 的位图访问同时处理了越界——行号超出 `deleted` 长度时 `get` 返回 `None`，函数直接结束。批量版 `external_ids_batch` 在内存 tracker 上走 `default_external_ids_batch`，逐个调单查并跳过找不到的；磁盘 resident tracker 则流水化批量读并传播存储错误，但语义一致：删除与未知行都被跳过，交付顺序不保证，调用方按行号配对。

### 第三步：写入——`set_link` 同时更新双向表

`MutableIdTracker::set_link(external_id, internal_id)` 把调用转发给 `self.mappings.set_link`，同时把 `MappingChange::Insert(external_id, internal_id)` 追加进 `pending_mappings`。`PointMappings::set_link` 必须在内存里同时维护正查表和反查数组：在对应的 `BTreeMap` 里插入（或覆盖）外部 ID → 行号，把 `internal_to_external` 扩到能容纳该行号并把槽写成外部 ID，清掉该槽的 `deleted` 位（若之前是墓碑则 `revive_slot`），并处理 deferred/shadow 位。一次调用覆盖全部结构，是双向一致性的唯一写入口——上层没有任何路径能只更新一边。

### 第四步：删除——摘链、竖碑、清版本、记日志

`MutableIdTracker::drop` 的顺序是：先 `mappings.drop(external_id)` 拿到行号（它可能同时摘掉 active 与 deferred 两个头），再把 `delete_change(external_id, version)` 追加进 `pending_mappings`，最后若拿到行号就 `set_internal_version(internal_id, DELETED_POINT_VERSION)`。`drop_internal` 是同一逻辑的按行号版本：先从反查槽拿到外部 ID、再走一遍 `drop`，即使映射不存在也照样把版本槽清零。注意 `set_internal_version` 会顺便把变更记进 `pending_versions`（一个 `BTreeMap<行号, 版本>`），flush 时与映射日志分别落盘——源码注释明确要求映射 flusher 先于版本 flusher，因为加载时版本的存在是提交标记，顺序反了会让恢复看到「有版本没映射」的中间态。

### 第五步：flush——两份日志分别落盘，失败回滚文件长度

`mapping_flusher` 把 `pending_mappings` 的变更克隆出来，在闭包里 `store_mapping_changes` 写 `mutable_id_tracker.mappings`；写失败时把文件截断回 `mappings_expected_len`（加载时初始化、每次成功 flush 后累加），保证不留半截记录。成功后再 `reconcile_persisted_mapping_changes` 从 pending 里移除已落盘的变更。`versions_flusher` 同理写版本文件并 reconcile 已落盘的版本。两份 flusher 都是 `IsAliveLock` 保护的闭包——段已关闭时 `lock_if_alive` 返回 None，闭包直接成功返回而不写文件。

### 第六步：加载——版本先读、映射后重放、修复不一致

`MutableIdTracker::open` 先判断两个文件是否存在：有映射没版本时打warn（假设靠 WAL 恢复），有版本没映射时 `debug_assert!(false)` 并打 error（存储可能损坏）。加载顺序是**版本先读**（重放映射时需要知道哪些行号有版本），再 `load_mappings` 重放变更日志去重。之后 `IdTracker::fix_inconsistencies` 扫一遍：有版本但没映射的行号返回给调用方清理存储，有映射但没版本的外部 ID 直接 `drop`（假设插入被打断、WAL 会重放）。这套修复让崩溃恢复后的映射与版本总能自洽——`id_tracker` 能容忍半写入，但不会把半写入暴露给读路径。

### 第七步：段合并时的去重与墓碑过滤

`for_each_unique_point` 遍历所有源段的 id tracker，对每个外部 ID 调 `point_mappings().iter_from(None)` 迭代、取 `internal_version` 与 `is_deleted_point`。它没有版本（flush 被打断）的点被丢弃；同一外部 ID 在多段有副本时按版本选最高者，最高者若是墓碑就整个跳过。`MergedPointId` 带着 `external_id`、`tracker_index`、`internal_id`、`version`、`is_deleted` 五个字段交给 `segment_builder`——优化器据此决定哪些点真正被搬进新段。这一步是「删除留槽」的最终回报：墓碑一直留到合并才被消化，读路径在那之前靠版本 0 与 `deleted` 位双重拦截。

## 一次操作里数据怎么变

拿一个新建的可追加段，写点 `id = 42`（数字）与 `id = "9b7a…"`（UUID），再删掉 42，看四份结构怎么变：

| 步 | 动作 | 正查表 | 反查数组槽 | `deleted` 位 | 版本槽 |
|---|---|---|---|---|---|
| 0 | 新段 | 四张表空 | 空 | 空 | 空 |
| 1 | 写 42 → 行号 0 | `num[42] = 0` | `[0] = NumId(42)` | bit0 = false | `[0] = v1` |
| 2 | 写 UUID → 行号 1 | `uuid[9b7a…] = 1` | `[1] = Uuid(9b7a…)` | bit1 = false | `[1] = v2` |
| 3 | 删 42 | 移除 `num[42]` | `[0] = NumId(u64::MAX)` | bit0 = true | `[0] = 0` |
| 4 | 优化器合并 | 墓碑点不产出 | 行号 0 不再复制 | — | — |

第 3 步之后，正查 `resolve_external_ids([42])` 返回空（表里没键了），反查 `external_id(0)` 返回 `None`（`deleted` 位拦截），但行号 0 在数组里还占着位置——向量存储第 0 行、HNSW 图第 0 个节点、payload 第 0 行都还在，只是没有任何读路径会经过它们。值得注意的是删除这一步的四份结构更新不是原子的：先把正查键摘掉，再把反查槽填成哨兵、竖墓碑，最后才把版本槽清零。中间任何一步崩溃都由加载期的 `fix_inconsistencies` 兜底——「有映射没版本」的条目会被主动 drop，「有版本没映射」的行号被返回给调用方清理存储，所以恢复之后不会留下一个既能正查又没版本的矛盾状态。

版本值在这一串动作里也各有含义：第 1、2 步写入的是操作序号 v1、v2，代表这两行各自的最新修改；第 3 步把行号 0 的版本写成 0，与「从未写过的新槽」取同一个值，靠墓碑位区分。等优化器跑到第 4 步，`for_each_unique_point` 发现 42 在各段的最高版本副本是墓碑，就整个跳过，新段里不再为它分配行号——旧行号随旧段一起被丢弃，这才是物理空间真正回收的时刻。

### 三种查询的翻译路径差异

- **按 ID 取点**（`retrieve`）：`lookup_internal_id` 调 `internal_id_with_behavior(id, DeferredBehavior::WithDeferred)`，直接拿行号去向量/payload 存储取数据；`WithDeferred` 保证即便点在延迟区也能取到。
- **带过滤搜索**：过滤条件里的外部 ID 列表经 `resolve_external_ids` 批量翻成行号集合，再与 bitset 求交；`VisibleOnly` 让查询看不到未提交的延迟写入。
- **返回结果**：搜索拿到的是内部行号数组，段层用 `external_id` 逐个翻回外部 ID 填进结果——这一步先查墓碑位，所以刚删掉的点不会被「复活」到结果里。

### `u64::MAX` 哨兵的边界

反查数组的新槽默认值就是 `NumId(u64::MAX)`（`reserve_slot` 扩容时填哨兵并把 `deleted` 位置 1）。这意味着「未分配」与「已删除」在数组槽上长得一样，区别只在 `deleted` 位与有没有正查链接。删除时把槽写回哨兵，是为了防止任何绕过位图的直接读取拿到旧的合法 ID——比如某个 bug 忽略了墓碑判断，它最多拿到一个不可能的 `u64::MAX`，不会把错误数据返回给错误的用户。

## 关键取舍

### 取舍一：双向存储换两个方向的 O(1)/O(log n)

只存一张正查表也能反查——遍历全表找出值等于目标行号的键，但那是一次全扫。只存反查数组也能正查——线性扫描找相等槽，同样不可接受。qdrant 选择把每份映射存两遍：正查 BTreeMap（O(log n)）+ 反查数组（O(1)）。代价是 `set_link` / `drop` 必须同时维护两边，一致性完全靠代码纪律；收益是两个最热的翻译方向都降到最低复杂度。这是一个典型的「写复杂换读简单」取舍——向量库读多写少，方向选得合理。

### 取舍二：软删除 + 版本，而不是就地物理删除

删除不缩数组、不清向量槽、不删图节点，只摘链+竖碑+版本清零。如果立即物理删除，就要同步改动向量存储、图邻接表、payload 索引三个结构，还得处理并发读看到半删状态。软删除把删除变成 O(1) 的几位操作，物理清理推迟到优化器批量做，且墓碑与版本 0 双重保证不会误读。代价是空间不会立刻回收、数组可能因历史删除而稀疏——这正是 vacuum 优化器存在的理由。

### 取舍三：deferred 双头 + shadow 位，而不是阻塞写入

可追加段允许「写入先落、读不可见」：新写入拿到的行号 ≥ `deferred_internal_id`，在 `VisibleOnly` 模式下对查询隐藏，`WithDeferred` 模式下才可见。同一外部 ID 因此可以有两个头，靠 `shadowed` 位在读遍历里去重。如果改成写入必须等所有跟随者确认才能可见，延迟会随副本数线性上升。qdrant 的取舍是让读视图自己选择语义——查询用 `VisibleOnly` 保持稳定，内部点操作用 `WithDeferred` 拿最新值。

### 取舍四：变更日志追加而非整表回写

映射变更以 `MappingChange` 日志追加落盘，加载时重放去重，而不是每次 flush 重写整张表。追加写是顺序 IO，比随机改写 BTreeMap 的持久化便宜得多；代价是日志无限增长，必须靠优化器重置。这个取舍与 WAL 的思路一脉相承：**把随机写变成顺序写，把压缩推给后台**。

## 边界与常见误解

**误解一：以为 `internal_to_external` 是紧凑数组。** 它不是——删除的槽写 `NumId(u64::MAX)` 但不缩短数组，行号一旦分配就永不复用。数组长度是「历史最高行号 + 1」，不是当前活点数。

**误解二：以为 `DELETED_POINT_VERSION == 0` 意味着「版本 0 的点一定被删」。** 源码明确注释反过来不成立：新扩容的版本槽默认就是 0，没写过的点也是 0。判断删除要看 `deleted` 位与正查链接，不是只看版本值。

**误解三：以为删除会把向量与图里的对应行也清掉。** 不会。删除只动 id_tracker 的三份结构，物理数据留给优化器。行号 0 的向量、图节点、payload 都在原处，只是没有读路径会引用它。

**误解四：以为 UUID 与数字 ID 共用一张正查表。** 它们分开存于 `external_to_internal_num` 与 `external_to_internal_uuid`，因为键类型不同，无法统一为一个 `BTreeMap` 的键而不加枚举包装。这是为了查找路径少一层 match 而付出的字段冗余。

**误解五：以为 `deferred_internal_id` 只影响写入。** 它同时影响读：`VisibleOnly` 会隐藏 ≥ 阈值的行，`WithDeferred` 会优先取 deferred 头。同一外部 ID 的双头靠 `shadowed` 位去重，否则一次遍历可能把同一个外部 ID 产出两次。

**误解六：以为 `IdTracker` 是单实现。** 它有四种实现（mutable / immutable / in-memory / disk-resident），通过 `IdTrackerEnum` / `ReadOnlyIdTrackerEnum` 枚举分派；只读视图还有各自的 `read_only` 变体。上层只对 trait 编程，不关心落在哪种实现上。

**误解七：以为映射与版本一起落盘。** 它们分成两份文件、两个 flusher，且映射必须先 flush。加载顺序也是版本先读、映射后重放，因为版本文件的长度是提交标记——顺序反了会让恢复看到不一致状态。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/id_tracker/point_mappings.rs` | `PointMappings` | 双向映射的全部字段与正/反查方法 |
| `lib/segment/src/id_tracker/point_mappings.rs` | `internal_id_with_behavior` | 按 deferred 语义正查内部行号 |
| `lib/segment/src/id_tracker/point_mappings.rs` | `external_id` | 先查墓碑位再数组下标反查 |
| `lib/segment/src/id_tracker/point_mappings.rs` | `drop` / `tombstone_slot` | 摘双头、写哨兵、竖墓碑 |
| `lib/segment/src/id_tracker/point_mappings.rs` | `set_link` | 双向表唯一写入口 |
| `lib/segment/src/id_tracker/id_tracker_base/trait_def.rs` | `IdTracker` / `IdTrackerRead` | 写/读两层接口与 `DELETED_POINT_VERSION` |
| `lib/segment/src/id_tracker/id_tracker_base/trait_def.rs` | `resolve_external_ids` | 批量正查的统一入口 |
| `lib/segment/src/id_tracker/mutable_id_tracker/mod.rs` | `MutableIdTracker` | 可追加段的映射实现、pending 日志与两份 flusher |
| `lib/segment/src/id_tracker/mutable_id_tracker/versions_storage.rs` | `VERSION_ELEMENT_SIZE` | 版本文件 8 字节/槽的稠密布局 |
| `lib/segment/src/id_tracker/mutable_id_tracker/change.rs` | `MappingChange` | 六种映射变更编码 |
| `lib/segment/src/id_tracker/mod.rs` | `for_each_unique_point` | 段合并时按版本去重与墓碑过滤 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`lib/segment/src/id_tracker/` 下双向映射、版本槽与删除门控的全部实现。
- [Qdrant 文档：Points](https://qdrant.tech/documentation/concepts/points/)：外部点 ID（整数/UUID）与向量、payload 的关系，以及点操作的 API 语义。
- [Qdrant 文档：Optimization](https://qdrant.tech/documentation/concepts/optimizations/)：段优化与 vacuum 如何回收软删除留下的物理空间。
- [Rust BTreeMap 文档](https://doc.rust-lang.org/std/collections/struct.BTreeMap.html)：正查表选择有序映射而非哈希表的依据（范围迭代 `iter_from` 是分段去重的基础）。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）用「行号 → 元组」的堆表布局，外部主键靠 B-tree 二级索引翻译；qdrant 的 id_tracker 把这件事做成了段内的双向映射，五条工程启示：

1. **读多写少的库值得为翻译存两份。** BTreeMap 正查 + Vec 反查是典型的「用写入一致性换读复杂度」——agent 的检索栈里，凡是高频的 ID↔行号翻译，都该先量一下两个方向的访问频次再决定存几份。

2. **软删除 + 版本是异步回收的前提。** 删除只写墓碑与版本，物理清理交给后台优化器；agent 的缓存/索引若支持并发读写，也应把「逻辑失效」与「物理回收」拆成两步，中间用版本挡住误读。

3. **延迟可见让写入不被读阻塞。** `deferred_internal_id` + `VisibleOnly` / `WithDeferred` 把一致性选择权交给读方；agent 的异步任务状态同样可以让「内部可见」与「对外可见」分两级，而不是让所有读者等最慢的副本。

4. **日志追加优于整表回写。** 映射变更以编码日志落盘、加载重放去重，把随机写变成顺序写；agent 持久化状态变更时，事件溯源式的追加日志通常比整状态快照更抗压。

5. **提交标记要显式。** 版本文件长度即提交水位、半截尾部被截掉——agent 写自己的一致性文件时，也要定义「什么算已提交」，别让部分写入被当成完整状态读回去。

---
project: qdrant
feature: bool-index-bitmap
title: 布尔字段索引：BoolIndex 位图真假分流
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/index/field_index/bool_index/mod.rs
    symbols: [BoolIndex, BoolIndexRead, BoolConditionChecker, trues_flags, falses_flags, indexed_count, trues_count, falses_count]
  - path: lib/segment/src/index/field_index/bool_index/read_ops.rs
    symbols: [BoolIndexRead, filter, estimate_cardinality, for_each_payload_block, check_values_any, values_is_empty, for_each_value_map, value_retriever]
  - path: lib/segment/src/index/field_index/bool_index/mutable_bool_index/mod.rs
    symbols: [MutableBoolIndex, Storage, TRUES_DIRNAME, FALSES_DIRNAME]
  - path: lib/segment/src/index/field_index/bool_index/mutable_bool_index/lifecycle.rs
    symbols: [MutableBoolIndex, set_or_insert, add_many, remove_point, ValueIndexer]
  - path: lib/segment/src/index/field_index/bool_index/read_only_bool_index/mod.rs
    symbols: [ReadOnlyBoolIndex, BoolCounts, derive_counts, refresh_counts]
  - path: lib/segment/src/common/flags/roaring_flags.rs
    symbols: [RoaringFlags, RoaringFlagsRead]
---

# 布尔字段索引：BoolIndex 位图真假分流

## 先讲个场景

一个商品集合里每条点都带一个布尔字段 `in_stock`，表示是否有货；另一个字段 `is_verified` 表示卖家是否认证。用户界面上有两个复选框："只看有货"和"只看认证卖家"。如果数据库对每次过滤都把全部点的 payload 读出来、逐个把布尔值取出来比一遍，一百万个点就要做一百万次 JSON 解析与比较——哪怕绝大多数点根本不满足条件，代价照样付了。

布尔字段只有两种取值，这给索引提供了一个别的字段类型没有的机会：把点按真假切成两个集合，各自存成一张位图。查"真"就直接取真值位图，查"假"就直接取假值位图，都不用逐点比。两张位图在概念上互补——有布尔值的点至少出现在其中一张里，多值数组取值的点甚至可以两张都在。qdrant 的 `BoolIndex` 正是这么做的：它把布尔字段拆成 `trues` 与 `falses` 两张 Roaring 位图，把一次过滤变成一次位图迭代。

为什么这个简化值得单独做成一个索引类型？因为布尔是值域最小的标量字段：整数要分档、字符串要建词表、地理要分桶，而布尔只有两个取值，位图天然就是完整表示。任意一次布尔等值查询，答案不是"从一堆候选里筛"，而是"把某一个集合整个取出来"，连二次校验都省了。这一点直接决定了后面所有设计——基数估计可以精确，payload block 只切两块，facet 的取值数固定为二。理解这一页的关键，是理解"布尔索引为什么这么省"：值域只有两个，位图只有两张，查询既不用分档也不用估选区间，命中数就是位图的基数，结果集就是位图的迭代序列。剩下的复杂度都在"怎么写、怎么改、怎么在只读段上懒加载"：写入要同时维护三个计数，只读段要延迟物化位图并用 `OnceLock` 缓存派生计数，重载时还要区分计数是否已物化走不同的刷新路径。这些工程量换来的，是高频布尔过滤字段上从"逐点读 payload"到"一次位图迭代"的跨越。

<figure class="wiki-viz" data-viz="qdrant-bool-index-trues-falses-layout" data-kind="struct-layout" data-title="真假两张位图并列存放的字段布局图"></figure>

## 一句话职责

布尔字段建 `BoolIndex` 后把点按是否有真值、是否有假值分别记进 `trues_flags` 与 `falses_flags` 两张 Roaring 位图：`filter` 对布尔 `Match::Value` 直接取对应位图迭代返回，`estimate_cardinality` 直接返回该位图计数，`condition_checker` 把"查真/查假"变成一次位图包含判断。

## 机制是什么

### 它解决什么

**第一，把布尔过滤降成位图直取。** `read_ops::filter` 只处理一种条件形态：`Match::Value(MatchValue { value: ValueVariants::Bool(value) })`。条件为真就调 `idx.trues_flags().get_bitmap()`，为假就调 `idx.falses_flags().get_bitmap()`，然后把位图里的每个置位项转成 `PointOffsetType` 迭代器返回。这里没有逐点取值比较，也没有范围分档——布尔值的取值集合只有两个，两张位图就是完整答案。其他形态（字符串、整数、`MatchAny`、`MatchExcept`、`MatchText`、`MatchPhrase` 等）一律返回 `None`，表示布尔索引接不了这种条件，交给别的路径。

**第二，统一三种索引变体的读接口。** `BoolIndexRead` trait 只要求实现者提供四个东西：`trues_flags()`、`falses_flags()`、`indexed_count()` 与 `telemetry_index_type()`。其余读取方法全部是 trait 上的默认实现，由这四项推导出来：`check_values_any`（按 is_true 查其中一张位图）、`values_is_empty`（两张都不置位才算空）、`get_point_values`（返回该点有哪些布尔值）、`for_each_value_map`（先遍历假位图再遍历真位图）、`for_each_count_per_value`（带 deferred 水位线时按区间基数统计）。`BoolIndex` 枚举有两个变体 `Mutable` 与 `Immutable`，都实现同一套读接口，调用方不需要知道底层是哪种。

**第三，基数估计是精确的。** `estimate_cardinality` 对布尔等值条件直接取 `trues_count()` 或 `falses_count()`，包成 `CardinalityEstimation::exact(count)`，再挂上 `PrimaryCondition::Condition` 作为候选来源承诺。这跟数值范围的区间估计、文本的采样估计形成鲜明对照：布尔只有两个桶，每个桶的点数就是精确命中数，不必夹逼上下界。

### 它不解决什么

- **不做逐点通用判定。** 布尔索引只接受 `Match::Value` 包布尔值这一种条件；`is_empty`、`is_null`、范围、地理、文本条件都不走它，虽然索引结构本身能回答"某点有没有布尔值"。
- **不把点分成互斥两堆。** 一个点可以同时出现在真、假两张位图里——数组值 `[true, false]` 会让两张图的对应位都置位。`indexed_count` 用的是并集基数 `trues.union_len(falses)`，不是两张计数相加。
- **不存原始 JSON 值。** 索引里只有位图与计数，原始布尔值仍在 payload 存储里；要回显字段值得去 payload 取，位图只回答"在不在集合里"。
- **不替无索引字段加速。** 字段没建布尔索引时，条件走逐点校验路径，跟位图无关。
- **不把只读段的位图常驻内存。** `ReadOnlyBoolIndex` 的位图是首次使用时才物化的，打开索引本身不扫文件。

### 上下游是谁

- **类型与分派**：`bool_index/mod.rs` 定义 `BoolIndex` 枚举，把 `trues_flags`/`falses_flags`/`indexed_count` 分派到 `MutableBoolIndex` 或 `ImmutableBoolIndex`；`BoolIndexRead` 是共享读骨架。
- **读操作**：`bool_index/read_ops.rs` 放四个自由函数 `filter`、`estimate_cardinality`、`for_each_payload_block`、`condition_checker`，它们写成 `&impl BoolIndexRead` 上的泛型函数而不是 trait 方法，为的是不与 `PayloadFieldIndexRead` 的方法名撞车。
- **可变索引**：`mutable_bool_index/mod.rs` 定义 `Storage<MmapFile>` 持有两张 `RoaringFlags<MmapFile>`，目录常量是 `TRUES_DIRNAME = "trues"` 与 `FALSES_DIRNAME = "falses"`。
- **只读索引**：`read_only_bool_index/mod.rs` 用 `ReadOnlyFlags<S>` 持有两张位图后端，配一个 `OnceLock<BoolCounts>` 缓存派生计数。
- **位图底座**：`common/flags/roaring_flags.rs` 的 `RoaringFlags` 是可增长、可持久化的位图容器，`RoaringFlagsRead` 是它的只读面。

<figure class="wiki-viz" data-viz="qdrant-bool-index-true-false-complement" data-kind="state-diff" data-title="查真条件命中集合与查假条件互补关系图"></figure>

## 数据结构长什么样

### BoolIndex：两变体共一副骨架

`BoolIndex` 是个二值枚举：`Mutable(MutableBoolIndex)` 与 `Immutable(ImmutableBoolIndex)`，各自实现 `BoolIndexRead`。`trues_flags()` 与 `falses_flags()` 的返回类型是关联类型 `Self::Flags`，要求实现 `RoaringFlagsRead`。`MutableBoolIndex` 用 `RoaringFlags<MmapFile>`，`ReadOnlyBoolIndex` 用 `ReadOnlyFlags<S>`。由于关联类型抽象掉了具体后端，读操作那套自由函数对两种后端一视同仁。

`indexed_count()` 在可变变体里读的是写路径预先维护的字段；在只读变体里则通过派生两张位图得到 `trues.union_len(falses)`——这正是"至少有一个布尔值"的点数。两种实现语义一致，代价不同：可变索引把计数放在结构体里 O(1) 返回；只读索引第一次要物化两张位图来算，之后用 `OnceLock` 缓存。

### MutableBoolIndex：两张位图加三个计数

`MutableBoolIndex` 的字段是 `base_dir`、`indexed_count`、`trues_count`、`falses_count` 与 `storage: Storage<MmapFile>`。`Storage` 里并排放着 `trues_flags` 与 `falses_flags` 两张 `RoaringFlags<MmapFile>`。打开时 `open_or_create` 分别在 `path/trues` 与 `path/falses` 两个子目录上 `RoaringFlags::open_or_create`，然后用 `count_trues()` 取两张位图的基数，再用 `trues.union_len(falses)` 求并集基数，一次性把三个计数初始化好。

`MutableBoolIndex::open` 用 `falses` 目录是否存在来判断索引是否已在盘上：不存在且 `create_if_missing` 为假就返回 `None`。这是一个约定：两张位图必须一起存在，缺一张就是损坏。只读变体把这一点写得更死——`open_inconsistent_storage_errors` 测试分别删掉 `trues` 或 `falses` 目录，断言打开必定报错，而不是静默退化成"空的布尔索引"。

### RoaringFlags：位图加可增长的文件后端

`RoaringFlags<S>` 内部有三样东西：`storage: FlagsStorage<S>`（持久化位图，可动态增长）、`bitmap: RoaringBitmap`（内存中的真值位图）、`len: usize`（含尾部假值的总长度）。`RoaringFlagsRead` 上 `get(index)` 就是 `bitmap.contains(index)`，`iter_trues()` 返回位图的迭代器，`iter_falses()` 则在 `0..len` 上过滤 `!bitmap.contains(i)`——源码注释里明确记着"可以做一个利用位图的自定义假值迭代器"作为潜在优化，但目前就是逐点过滤。

`ram_usage_bytes()` 只在位图已物化时返回其序列化大小；`populate()` 与 `clear_cache()` 默认空操作，让保留磁盘页缓存的后端去覆盖。这意味着只读变体在没人查之前，位图不占内存——懒加载是真实存在的，不是注释里的口号。

### ReadOnlyBoolIndex：懒物化与计数缓存

`ReadOnlyBoolIndex<S>` 的字段是 `_base_dir`、`storage: ReadOnlyStorage<S>` 与 `counts: OnceLock<BoolCounts>`。`ReadOnlyStorage` 持有两张 `ReadOnlyFlags<S>`。`BoolCounts` 有三个数：`indexed`（并集）、`trues`、`falses`。`counts()` 在缓存缺失时调 `derive_counts`，它同时物化两张位图、算并集与各自长度，然后 `get_or_init` 写回缓存。

这个设计把"打开索引"与"第一次查询"彻底分开：`open` 只读文件元数据与最小映射，不扫位图；第一次 `count_indexed_points()` 才触发一次全文件扫描。源码测试 `open_does_not_materialize_bitmaps` 直接断言打开后 `bitmap_if_materialized()` 为 `None`、`ram_usage_bytes()` 为 0、`counts.get()` 为 `None`，第一次计数调用后三者才全部就位。`LiveReload` 在文件被追加后重开位图后端：计数已物化就原地刷新（`refresh_counts`），没物化就不强制扫描——加载成本低与查询延迟之间的取舍写得很清楚。

<figure class="wiki-viz" data-viz="qdrant-bool-index-no-index-scan-fork" data-kind="flow-chart" data-title="未建Bool索引时布尔条件走全扫分叉图"></figure>

## 怎么实现的

### 第一步：等值条件的位图直取

`read_ops::filter` 的全部逻辑就是一次模式匹配：命中 `Match::Value` 且值是 `ValueVariants::Bool(value)` 时，按 value 选 `trues_flags` 或 `falses_flags`，调 `get_bitmap()` 拿到位图，用 `iter()` 产出置位点，并包一层 `measure_hw_fraction(HwMetric::PayloadIndexIoRead, u8::BITS as usize)` 记一次 IO 计量。每个置位项转成 `PointOffsetType` 后直接交给调用方——这就是全部过滤逻辑，没有二次校验，因为位图里的位置就是答案。其他条件形态落到 `_ => Ok(None)`，表示本索引不接。

### 第二步：基数估计走精确计数

`estimate_cardinality` 与 `filter` 共享同一套条件识别：布尔等值命中时取 `trues_count()` 或 `falses_count()`，包成 `CardinalityEstimation::exact(count)`，并用 `with_primary_clause(PrimaryCondition::Condition(...))` 挂上"这个条件本身可当作候选来源"的承诺。这里不调用 `estimate_multi_value_selection_cardinality` 那套多值折算，也不返回上下界区间——两个桶、各自精确计数，估选不需要近似。

### 第三步：condition_checker 的逐点形态

`condition_checker` 为布尔等值条件造一个 `BoolConditionChecker`，字段是 `idx` 与 `is_true`。它的 `check(point_id)` 调 `check_values_any(point_id, is_true)`：真查真位图、假查假位图，本质是一次位图包含判断。`check_batched` 走 `default_check_batched`，把批量点逐个交给 `check`。这套 checker 服务于"过滤前置到图搜索候选"的路径——图搜索每碰到一个候选点，就用 checker 问一句"这个点满足布尔条件吗"，满足才让它进候选集。

### 第四步：写入时的三位计数维护

`ValueIndexer for MutableBoolIndex` 的 `add_many` 先扫一遍值列表：只要有一个 `true` 就 `has_true = true`，只要有一个 `false` 就 `has_false = true`，然后调 `set_or_insert(id, has_true, has_false)`。`get_value` 用 `as_bool()`——只有真正的 JSON 布尔才算，数字 1、字符串 "true" 都不算。`remove_point` 直接 `set_or_insert(id, false, false)`，把两张位图对应位都清掉。

`set_or_insert` 是核心：它先取两张位图的旧值 `prev_true`/`prev_false`，再写入新值，得到四个量的变化——`was_indexed = prev_true || prev_false`、`is_indexed = has_true || has_false`、两个位各自的前后状态。然后按四组 `match` 增量维护三个计数：并集基数、真数、假数。所有更新都是 `+1`/`saturating_sub(1)`，不重新扫位图。一个点从"无值"变成 `[true, false]`，`indexed_count`、`trues_count`、`falses_count` 各加一；从 `[true, false]` 删掉，三者各减一。

### 第五步：三个计数的语义分离

`indexed_count` 是"至少有一个布尔值的点数"，也就是 `|trues ∪ falses|`，用于 `count_indexed_points()` 与 facet 决策；`trues_count`/`falses_count` 分别是两张位图的基数，用于等值过滤的精确估计与 payload block 切分。三者不能混用：数组值点同时贡献两个位计数但只贡献一个并集计数。源码注释与只读变体的 `derive_counts` 都用 `trues.union_len(falses)` 明确表达"并集"语义。

### 第六步：payload block 只切两块

`for_each_payload_block` 对布尔字段最多产出两个块：先 `handle_block(trues_count, true, key)`，再 `handle_block(falses_count, false, key)`。只有基数超过 `threshold` 的块才会产出 `PayloadBlockCondition { condition: FieldCondition::new_match(key, Match::from(value)), cardinality }`。这服务于带过滤建图的分块策略：优化器可以按"真"或"假"把一个大字段切成两个子条件分别建索引。布尔字段天然只有两块，比数值字段的直方图分档简单得多。

### 第七步：facet 与值检索

`FacetIndex for BoolIndex` 的 `unique_values_count()` 固定返回 2——源码注释说得很直白：布尔字段最多两个不同值，这个上界足够 facet 策略判断"基数是否远超用户 limit"，不必真去算。`for_points_values` 对每个点用 `get_point_values` 取出真/假列表，包成 `FacetValueRef::Bool` 交给回调。`value_retriever` 在构造期就物化两张位图（因为回调是逐点调用、不能中途失败），返回一个闭包：按 point_id 查两张位图，拼出 `MultiValue<Value>`。把可能失败的扫描提到构造期，是这里的关键取舍。

### 第八步：只读变体的懒与刷新

`ReadOnlyBoolIndex::counts()` 用 `OnceLock` 缓存派生计数，第一次访问才物化两张位图并算出 `BoolCounts`。`live_reload` 拿到写入侧的新增/删除点偏移后：若计数已物化，就重开位图后端并 `refresh_counts` 重算；若未物化，就只更新后端句柄，把扫描推迟到真正有人查的时候。`open` 与 `preopen` 分离：`preopen` 负责把位图文件排进预取池，`open` 只读句柄——源码测试通过"预取后删掉文件、只靠预取池里的句柄仍能查到结果"来验证这条路径确实生效。

## 一次操作里数据怎么变

### 从建索引到第一次查询的完整链路

理解一次布尔过滤，最好把它放回从建索引开始的全生命周期里看。字段声明为 `BoolIndexParams` 后，段构造期为这个字段在段目录下开出 `trues` 与 `falses` 两个子目录，各建一张空的 `RoaringFlags<MmapFile>`：内存里是空的 `RoaringBitmap`，磁盘上还没有真正的位图文件，`len` 从 0 开始。此时三个计数全是 0，`indexed_count` 为 0。

随后每写入一个点，`set_or_insert` 就在两张位图上做一次"设旧值、取新值、算差值"的四象限判断：旧状态与新状态各有真、假两位，组合出 16 种变化，但归纳起来只有"并集是否从无到有/从有到无"与各"位是否翻转"这几类，用三个 `match` 增量维护计数。写路径不重新扫位图——这是 uint 计数能 O(1) 读的前提。攒够一批后 `flusher()` 把两张位图的缓冲刷到各自文件，写入才算落盘。

等到优化器把这个段变成只读形态，`ReadOnlyBoolIndex` 接手：打开时只读两个子目录的文件句柄，`counts` 还是空的 `OnceLock`。第一个查询请求进来，若先走基数估计，`counts()` 才物化两张位图、算出并集与各自长度并缓存；若先走 `filter`，则只物化被查的那一张位图。`LiveReload` 在后续增量写入后重开文件句柄：已经物化的一侧就按新位图刷新计数，没物化的一侧保持未物化——选择推迟，不为了维持状态去付一次没人要的扫描。

把这条链路串起来，就能解释为什么布尔索引的"实现"章节不长却仍然完整：值域只有两个让查询侧极简，复杂度集中在写入的计数维护与只读段的懒加载节奏上。下面按具体动作拆开看每一步数据怎么变。

### 写入一个有布尔值的点

用户 upsert 一条 `{ "in_stock": true }` → `ValueIndexer::get_value` 用 `as_bool()` 取出 `true` → `add_many(id, vec![true])` 算出 `has_true = true, has_false = false` → `set_or_insert` 把真位图第 id 位置位、假位图该位清零，并把 `indexed_count`、`trues_count` 各加一、假数不变 → `flusher()` 返回闭包，调用时依次刷两张位图的文件。

### 写入一个多值布尔数组

payload 字段是 `[true, false]` → `add_many` 扫一遍同时得到 `has_true` 与 `has_false` 都为真 → `set_or_insert` 把两张位图同一位置位 → `indexed_count` 加一（这是同一个点），`trues_count` 与 `falses_count` 各加一（这是两个计数维度）。此后查真、查假都会返回这个点。

### 查真的过滤

请求 `match: { value: true }` → `filter` 认出布尔等值 → 取 `trues_flags().get_bitmap()` → 迭代所有置位点作为候选 → 每个候选点交给打分。假值位图完全不读；查假同理。整个过程没有 JSON 解析，也没有逐点比较。

### 删除一个点

用户删点 → `remove_point(id)` → `set_or_insert(id, false, false)` 把两张位图对应位都清掉 → 三个计数各减一（前提是原状态确实置了位）。只读段走的是另一条路：删除只更新外部删除位图，索引文件本身不变，重载时由调用方把权威删除集传进来清空对应位。

### 空值与非法值怎么办

payload 是 `null`、数字或字符串 → `get_value` 用 `as_bool()` 返回 `None` → 该点不进任何一张位图，`indexed_count` 不加。如果用户查 `is_empty`，布尔索引的 `condition_checker` 返回 `None`（它只接等值），但 `values_is_empty` 默认实现能回答"两张位图都不置位即为空"——这个能力由别的 checker 路径使用，而不是布尔等值的 checker。

## 关键取舍

**两张位图 vs 一张三态表。** 真假两张位图让查真、查假都是一次位图迭代，代价是数组值点会在两张图里各占一位，`indexed_count` 必须用并集算，不能简单相加。用一点计数复杂度换两个 O(1) 的查询路径。

**预维护计数 vs 每次现算。** `MutableBoolIndex` 把三个计数写在结构体字段里，写入时按增量维护，读时 O(1) 返回；`ReadOnlyBoolIndex` 把计数放进 `OnceLock`，第一次查时物化两张位图现算并缓存。前者省读、多写；后者省打开、延迟首次查询成本。

**自由函数 vs trait 方法。** `filter`/`estimate_cardinality` 等写成 `&impl BoolIndexRead` 上的自由函数，而不是 trait 默认方法，专门为了避开与 `PayloadFieldIndexRead` 同名方法的冲突。这是 Rust 里"同名不同trait"的典型规避手法，代价是读接口与操作函数分散在两个位置。

**精确估计 vs 通用估选。** 布尔等值直接返回精确基数，不喂 `estimate_multi_value_selection_cardinality` 折算。值域只有两个时，精确计数比近似估计更便宜也更准；这套简化只在布尔索引里成立。

## 边界与常见误解

- **以为真假位图互斥。** 不互斥。`[true, false]` 这样的数组值让同一点在两张位图里都置位，`indexed_count` 用并集 `union_len` 而不是相加。
- **以为布尔索引能接 `is_empty`。** 不能。`condition_checker` 只认 `Match::Value` 包布尔值，其他形态返回 `None`；`values_is_empty` 虽能回答空值问题，但走的是另一条 checker 路径。
- **以为数字 1 或字符串 "true" 会被当布尔值索引。** 不会。`get_value` 用 `as_bool()`，只认真正的 JSON 布尔，其他类型不进索引。
- **以为只读索引打开时就把位图读进内存。** 不是。`ReadOnlyBoolIndex` 位图懒物化，`open` 后 `ram_usage_bytes()` 为 0，第一次计数或查询才触发扫描。
- **以为 `trues_count + falses_count` 就是有值的点数。** 不是。数组值点会同时贡献两个计数，`count_indexed_points()` 用的是并集基数。
- **以为字段没建索引也能走位图。** 不能。布尔条件在没有 `BoolIndex` 的字段上走逐点校验路径，与位图无关。
- **以为两个计数和一个并集计数可以随意互换。** 不能。`for_each_payload_block` 用各自计数切块，`count_indexed_points` 用并集，语义不同。
- **以为只读索引缺一张位图文件还能工作。** 不会。`open_inconsistent_storage_errors` 测试确认缺 `trues` 或缺 `falses` 目录都直接报错退出，而不是静默退化成"空索引"——两张位图必须成对存在是这类索引的硬约定。
- **以为 `for_each_value_map` 会按值域顺序枚举。** 它会先遍历假位图再遍历真位图，顺序固定；`for_values_map` 则只遍历请求的真假值。`iter_values` 只探测两张位图是否非空，返回 `[false, true]` 里实际存在的那些值——这不是点集，而是"这个字段出现过哪些布尔值"的列表。
- **以为 `ram_usage_bytes` 在打开后就有值。** 对只读变体不是。位图未物化时它返回 0，只有第一次查询或计数触发扫描后才反映真实内存占用；`populate`/`clear_cache` 默认空操作，把磁盘页缓存的管理留给具体后端。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/index/field_index/bool_index/mod.rs` | `BoolIndex` / `BoolIndexRead` / `BoolConditionChecker` | 两变体枚举、共享读骨架与逐点 checker |
| `lib/segment/src/index/field_index/bool_index/read_ops.rs` | `filter` / `estimate_cardinality` / `for_each_payload_block` / `value_retriever` | 位图直取、精确估计、两块切分与值检索 |
| `lib/segment/src/index/field_index/bool_index/mutable_bool_index/mod.rs` | `MutableBoolIndex` / `Storage` / `TRUES_DIRNAME` / `FALSES_DIRNAME` | 两张位图与目录常量 |
| `lib/segment/src/index/field_index/bool_index/mutable_bool_index/lifecycle.rs` | `set_or_insert` / `add_many` / `remove_point` / `ValueIndexer` | 写入时的三位计数增量维护 |
| `lib/segment/src/index/field_index/bool_index/read_only_bool_index/mod.rs` | `ReadOnlyBoolIndex` / `BoolCounts` / `derive_counts` / `refresh_counts` | 懒物化、计数缓存与重载刷新 |
| `lib/segment/src/common/flags/roaring_flags.rs` | `RoaringFlags` / `RoaringFlagsRead` | 位图容器与只读面 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`bool_index/` 目录与 `roaring_flags.rs` 的直接出处。
- [Qdrant 过滤文档](https://qdrant.tech/documentation/concepts/filtering/)：布尔字段索引与 match 条件的用户侧写法。
- [RoaringBitmap 原理](https://roaringbitmap.org/)：压缩位图的数据结构背景。

## 与主核 / AI 的关系

主核（`engine/db/`）若要给 agent 的元数据检索加布尔过滤，这一页给出四条可迁移经验。

1. **小值域字段优先位图分流。** 只有两种取值的字段拆两张位图，查询就是一次位图迭代，比逐点比较省一个数量级。
2. **多值点要分清"值计数"与"点计数"。** 一个点同时有真有假时，两个位计数各加一、并集点计数只加一；混用会让估计与 facet 决策出错。
3. **懒加载要配计数缓存。** 只读索引把位图物化推迟到首次查询，并用 `OnceLock` 缓存派生计数，重载时只刷新已缓存的部分，不让"打开"变慢。
4. **拒绝形态要显式列出。** 布尔索引只接布尔等值，其他条件形态明确返回 `None` 交给别处处理——把能力边界写在代码里，比默默给错结果安全得多。

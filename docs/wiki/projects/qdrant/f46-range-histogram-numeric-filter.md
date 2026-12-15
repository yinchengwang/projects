---
project: qdrant
feature: range-histogram-numeric-filter
title: 数值范围过滤：Range 与 Histogram 直方图估选
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/index/field_index/numeric_index/query.rs
    symbols: [range_cardinality, filter, estimate_cardinality, for_each_payload_block, condition_checker]
  - path: lib/segment/src/index/field_index/histogram.rs
    symbols: [Histogram, Counts, estimate, current_bucket_size, get_range_by_size]
  - path: lib/segment/src/index/field_index/numeric_index/numeric_index_read.rs
    symbols: [NumericIndexRead, values_range, values_range_size, get_histogram]
  - path: lib/segment/src/index/field_index/numeric_index/lifecycle.rs
    symbols: [HISTOGRAM_MAX_BUCKET_SIZE, HISTOGRAM_PRECISION]
  - path: lib/segment/src/index/field_index/numeric_point.rs
    symbols: [Point, Numericable]
  - path: lib/segment/src/index/field_index/stat_tools.rs
    symbols: [estimate_multi_value_selection_cardinality]
---

# 数值范围过滤：Range 与 Histogram 直方图估选

## 先讲个场景

一点云盘里的文档带着 `year` 字段，用户查 `year >= 2020 && year <= 2023`。如果 `year` 建了整数索引，qdrant 不会把全库点一个个读出来比大小——它把这条 `Range` 翻译成索引有序键上的一段区间，直接从 `NumericIndex` 里取命中区间的点 offset。但"取区间"之前还有一步容易被忽略：查询优化器要先知道"这条范围大概命中多少个点"，才能决定先查哪个条件、要不要批量预取。这个估计来自同一份索引里维护的 `Histogram`——它把数值轴切成若干档，每档记着边界与两侧计数，范围查询拿它做一次分段估算。

于是同一个范围条件在索引里走两条路：`estimate_cardinality` 用 `Histogram::estimate` 给出 `min/exp/max` 的命中量估计，`filter` 用 `values_range` 在有序键上取真实候选点。范围越宽，跨过的档越多，估计累加的计数越大、取出的点也越多——宽到覆盖整个值域时，范围过滤就退化成"几乎全集"，等于白过滤。理解直方图的分档、估选与区间取点三件事，才能解释"为什么范围查询比等值查询慢，以及为什么放宽范围反而拖慢搜索"。

<figure class="wiki-viz" data-viz="qdrant-range-histogram-segments" data-kind="array-segments" data-title="数值区间在索引有序键中切档存放的分段布局"></figure>

## 一句话职责

数值字段建索引后，`Range` 条件由 `NumericIndex` 服务：`Histogram` 把值轴分档估出命中量的 `min/exp/max`，`values_range` 在有序键上取真实候选点，`RangeConditionChecker` 对剩余候选做精确校验——范围越宽，跨档越多、命中位图越大、查询越慢。

## 机制是什么

### 它解决什么

**第一，把范围比较变成有序键的一次区间扫描。** 数值索引把 `(值, 点 offset)` 组成 `Point<T>` 存进有序容器（`BTreeSet` 或 mmap 的有序段）。`gte/gt` 给出下界、`lte/lt` 给出上界，`filter` 转成 `Bound<Point<T>>` 后调 `values_range`，直接拿到落在区间里的点 offset，不必逐点读 payload。

**第二，用直方图给出廉价的命中估计。** `Histogram::estimate` 在两端边界之间按档累加计数，用区间覆盖比例插值出命中值数，返回 `(min, exp, max)` 三元组。这个估计喂给 `OptimizedFilter::ordered_by_estimations`，决定 must/should 侧谁先查，也决定命中集多大。

**第三，支持多值与日期。** 一个点可以在同一字段有多个数值（`point_to_values`），估计时用 `estimate_multi_value_selection_cardinality` 把"命中的值数"折算成"命中的点数"。日期与 UUID 范围先转成整数（`T::from_u128(timestamp)`），复用同一套数值索引，不另起一套结构。

### 它不解决什么

- **不做精确计数。** `Histogram::estimate` 是插值估计，档内按线性比例推算，只有 `min/exp/max` 区间，不是精确命中数。
- **不替用户挑范围。** `Range` 的四个边界由用户给出，索引只负责翻译与执行。
- **不加速非数值字段。** keyword 字段的 `MapIndex` 无法服务 `Range`；`new_index_with_type` 里类型对不上会报错。
- **不保证估计等于结果。** 倾斜分布下某档特别满，线性插值会偏；估计用于排序与决策，真实候选集由 `values_range` 决定。
- **不减少宽范围的代价。** 覆盖范围越大，取出的点越多；范围宽到接近全集时，索引与全扫差别不大。

### 上下游是谁

- **建索引**：`IndexSelector::new_index` 对 integer/float/datetime schema 调 `numeric_new`，生成 `NumericIndex`；mutable 变体用 `Histogram::new(HISTOGRAM_MAX_BUCKET_SIZE, HISTOGRAM_PRECISION)` 建空直方图。
- **写入**：`add_to_map`/`remove_from_map` 在改有序键的同时调 `histogram.insert`/`histogram.remove`，直方图与键集合始终同步。
- **查询**：`query.rs` 的 `range_cardinality`（估）、`filter`（取点）、`condition_checker`（精确校验）、`for_each_payload_block`（按直方图切块）四个函数共用 `NumericIndexRead` 接口。
- **落盘**：直方图存成 `histogram_config.json` + `histogram_borders.bin`，`on_disk_numeric_index` 打开时 `Histogram::open` 读回。

<figure class="wiki-viz" data-viz="qdrant-range-histogram-state" data-kind="collection-state" data-title="Histogram 各档计数的此刻分布：倾斜档决定估计偏差"></figure>

## 数据结构长什么样

### Point<T>：值与 offset 组成一个可比较键

`numeric_point.rs` 定义 `Point<T> { val: T, idx: PointOffsetType, _padding }`，`#[repr(C, packed)]` 并派生 `bytemuck::Pod`。`Ord` 按 `(val, idx)` 比较——值相同再按点 offset 排，让有序容器里每个键唯一。`Point::new(val, idx)` 是唯一构造入口。这个结构是有序键与位图的基础：范围查询就是把值界转成 `Point::new(bound, MIN/MAX)` 两个边界。

### Histogram：边界到计数的 BTreeMap

`Histogram<T>` 有 `max_bucket_size`、`precision`、`total_count`、`borders: BTreeMap<Point<T>, Counts>`。`Counts { left, right }` 记着某边界左侧与右侧的条目数。构造时 `precision` 必须落在 (0,1)，常量 `HISTOGRAM_PRECISION = 0.01`、`HISTOGRAM_MAX_BUCKET_SIZE = 10000`。`current_bucket_size()` 算 `total_count * precision` 再 `clamp(MIN_BUCKET_SIZE=10, max_bucket_size)`——档大小随总量增长但有上下限。

### 档的动态维护

`insert`/`remove` 接收新值与左右邻居查找闭包，在有序的 `borders` 上决定移动哪个边界还是新增一个边界。核心约束是让相邻边界之间的值数不超过 `current_bucket_size()`：插入后某档超了就移动边界或再插一条边界，删除后相邻两档都能合并就合并。注释里用 `...|..x....|...` 这类示意画出边界移动。这让直方图档数随数据量温和增长，而非每个值一档。

### 范围估计的三元组

`estimate(from, to)` 把边界转成 `Point` 的 INCLUDED/EXCLUDED 形态，取区间两端的相邻边界，再对每对相邻边界算 `(b.val - a.val)` 的净值跨度与 `(to.min(b.val) - from.max(a.val))` 的覆盖跨度，`covered_frac` 乘该档 `a_count.right` 加一得到 `estimate`。`min_estimate` 只在完全覆盖时才给 `a_count.right+1`，否则 0；`max_estimate` 总是 `a_count.right+1`。最后把所有档的结果按 `(min, exp, max)` 分别累加。零长度范围直接返回满覆盖（`right+1`），空档命中返回 `(1,1,1)`。

### 多值折算

`estimate_multi_value_selection_cardinality(total_points, total_values, selected_values_count)` 假设每个点平均有 `total_values/total_points` 个值，用阶乘对数近似算"某个点至少有一个值被选中的概率"，再乘总点数。这是把"命中的值数"折算成"命中的点数"的关键——一个点多个值时，命中值数会高估点数，这个函数把它压回合理区间。

### values_range 与 values_range_size

`values_range(start_bound, end_bound)` 在有序键上返回区间内的点 offset 迭代器；immutable 变体用预计算的排序容器做 `O(log n)` 边界搜索，`values_range_size` 返回 `iterator.end_index - iterator.start_index`。`RangeConditionChecker` 则持有 `typed_range`，对单个点调 `check_values_any(point_id, |value| typed_range.check_range(*value))` 做精确校验——取候选与精确校验是两条互补路径。

### 数值索引的三种存储变体

同一个 `NumericIndex<T,P>` 背后有 mutable、immutable、on-disk 三种 `NumericIndexInner`：mutable 用 `BTreeSet<Point<T>>` + `point_to_values`，支持增删改；immutable 用预排序的 `NumericKeySortedVec` 与载入堆的直方图，只读；on-disk 把有序键放 mmap、直方图单独存两文件。三者都实现 `NumericIndexRead`，所以 `query.rs` 里的估选、取点、切块、校验函数一份代码通用。换段类型时变的是存储变体，`Range` 的语义不变。

### 直方图的落盘文件

`Histogram::save` 写两个文件：`histogram_config.json` 存 `max_bucket_size/precision/total_count`，`histogram_borders.bin` 用 bincode 存 `Vec<(Point<T>, Counts)>`。`open` 时读回并 `collect()` 成 `BTreeMap`。`preopen` 提供后台预取入口，`immutable_files` 只列 config 文件——因为只读段的 borders 已并入 mmap 段。这份分档状态是"估计不用重算直方图"的物理基础。

<figure class="wiki-viz" data-viz="qdrant-range-width-state-diff" data-kind="state-diff" data-title="窄范围与宽范围命中集合大小差异"></figure>

## 怎么实现的

### 第一步：拿到范围并转成索引类型

`filter`/`range_cardinality`/`condition_checker` 都先处理 `RangeInterface`：`Float(float_range)` 走 `T::from_f64_range(*float_range)`，`DateTime(datetime_range)` 走 `datetime_range.map(|dt| T::from_u128(dt.timestamp() as u128))`。`T::from_f64_range` 对整数类型把边界朝"远离命中集"的方向取整，保留浮点比较语义。统一成 `Range<T>` 后，整数、浮点、日期、UUID 都走同一套数值逻辑。

### 第二步：把边界变成有序键的范围

`range_cardinality` 里 `lbound` 取 `lte → Included`、`lt → Excluded`、无则 `Unbounded`；`gbound` 取 `gte → Included`、`gt → Excluded`、无则 `Unbounded`。`filter` 则调 `.as_index_key_bounds()` 得到同样的 `Bound<Point<T>>`。`check_boundaries` 先校验起止合法：起点大于终点、或起止相等且都 Excluded 时返回空结果，避免 `map.range` panic。

### 第三步：直方图估出命中量

`index.get_histogram().estimate(gbound, lbound)` 返回 `(min, exp, max)`。`range_cardinality` 把它转成 `CardinalityEstimation`：先算 `total_values = index.total_unique_values_count()`，`expected_min` 用 `min_estimation/max_values_per_point` 与 `min_estimation - (total_values - points_count)` 等下界夹逼，`expected_max = min(points_count, max_estimation)`，`exp` 交给 `estimate_multi_value_selection_cardinality(points_count, total_values, histogram_exp)` 折算，最后夹在 `[expected_min, expected_max]` 之间。`max_values_per_point == 0` 时直接返回 `exact(0)`。

### 第四步：给估计挂上主条件

`estimate_cardinality` 对 `range` 字段调用 `range_cardinality`，再往 `primary_clauses` 塞 `PrimaryCondition::Condition(FieldCondition)`。主条件是"可以直接从索引取候选点"的承诺：优化器拿到这一步的估计后，既知道命中量，也知道这条条件可以变成候选点来源。`match` 分支里 UUID 字符串也可解析成整数走 `estimate_points` 的精确估计，但普通字符串 Match 不适合数值索引。

### 第五步：从有序键取真实候选

`filter` 用 `index.values_range(start_bound, end_bound)` 拿点迭代器；mutable 变体直接 `map.range((start_bound, end_bound)).map(|point| point.idx)`，immutable/mmap 变体用预计算排序容器做边界搜索。这是"位图"的实际来源——命中区间里的每个 `(值, offset)` 键贡献一个点 offset，等价于一段区间位图。范围越宽，跨过的键越多，迭代器产出越多。

### 第六步：精确校验兜底

主条件给出的候选点还要过其余条件。`RangeConditionChecker::check` 用 `check_values_any(point_id, |v| typed_range.check_range(*v))` 精确判某点的每个值是否落在范围里——直方图估计可能有偏差，但候选点本身是精确取出的，校验只处理多值点等边界情况。`ConditionCheckerEnum` 把各索引的 checker 统一枚举，`reads_cold_index` 决定是否批量预取。

### 第七步：按直方图切 payload 块

`for_each_payload_block` 用 `get_range_by_size(lower_bound, effective_threshold/2)` 在直方图上找"装够多少个值"的边界，把数值轴切成至少 `threshold` 大小的块，每块生成一条 `PayloadBlockCondition { condition: FieldCondition::new_range(...), cardinality: range_cardinality(...).exp }`。这让优化器能按基数把范围条件拆成若干块，配合 HNSW 的 payload 块做过滤感知建图。

### 第八步：估不准时的后果

直方图是分段线性估计：档内按覆盖比例插值。若分布极度倾斜（某档挤了大量相同值），插值会偏离真实命中数，`exp` 随之偏差。`OptimizedFilter::ordered_by_estimations` 用 `exp/total` 当 passing 值排 must/should 侧，估计偏了顺序就可能选错；`CardinalityEstimation` 的 `min/max` 区间提供了一定的容错上界。这是"估选不准时搜索策略回退"的根源：优化器依赖估计做决策，估计不可靠时只能退回更保守的路径。

### 第九步：写入时同步直方图

mutable 索引的 `add_to_map` 在把 `Point<T>` 插进 `BTreeSet` 后调 `histogram.insert(val, left_neighbor, right_neighbor)`；`remove_from_map` 对称调 `histogram.remove`。直方图"只处理唯一值"，因此 insert/remove 用 `(值, offset)` 键去重。`immutable_numeric_index` 加载已有文件时按相同逻辑重建直方图，`on_disk` 变体在 `save` 时把直方图写到两个文件。查询侧看到的始终是同步过的分档状态。

### 第十步：范围放宽为何等于白过滤

想象 `year >= 1900 && year <= 2100` 覆盖了全部文档年份：估计 `exp` 接近 `points_count`，`values_range` 几乎取出所有点，`primary_clauses` 虽然挂着索引条件，实际没有收窄集合。优化器发现 passing 接近 1，`by_rejection` 把这一侧排到最后；最终等价于全库参与打分。这就是"范围放宽等于白过滤"的机制解释——索引还在走，但已经失去筛选意义。

## 一次操作里数据怎么变

### 一次范围查询的执行

请求带 `Range{gte:2020, lte:2023}` → `estimate_cardinality` 把边界转成 `Point` 区间、`Histogram::estimate` 估出命中量、`primary_clauses` 挂上条件 → 优化器按估计决定先查哪侧 → `filter` 在有序键上 `values_range` 取出候选点 → 其余条件用 `RangeConditionChecker` 精确校验 → 命中集交给 scorer 打分。

### 插入一条带新数值的点

用户写入 `year=2024` 的点 → `add_to_map` 把 `Point{val:2024, idx}` 插进有序键 → `histogram.insert` 看 2024 落在哪两档之间，若该档超过 `current_bucket_size` 就移动边界或加档 → `total_count` 加一。之后 `year>=2020` 的估计会包含这个新值所在的档。

### 删除一个点

`remove_from_map` 从有序键移除该点的所有值 → `histogram.remove` 找左右邻居，某档计数归零就合并边界，否则减一。删除点位图由 id_tracker 维护，索引侧按 offset 移除键，直方图随之收缩。

### 范围从窄放宽

`gte=2023,lte=2023` 时估计只跨一两档、命中集很小；放宽到 `gte=2010,lte=2030` 时跨过几乎全部档，`exp` 逼近总点数，`values_range` 取出的点接近全集。同一个查询因范围放宽从"高选择性过滤"变成"几乎不过滤"，延迟反而上升——这是范围过滤最反直觉的成本模型。

### 一次带 Range 的查询里估计如何改变顺序

请求同时带 `year>=2020`（Range）与 `city==Berlin`（Match）：`estimate_field_condition` 对 Range 走 `Histogram::estimate` 得 `exp≈小`，对 Match 走 MapIndex 得精确命中量。两者折算成 `passing=exp/total` 后，`OptimizedFilter::ordered_by_estimations` 比较 must 侧与 should 侧的 rank，把选择性更强的条件放前面先筛。若直方图因倾斜档高估了 Range 的 exp，排序可能翻转——这就是"估选不准时搜索策略回退"的具体表现。

### 多值点的范围判定

一个点的 `tags_years` 同时有 `[2019, 2022, 2025]`，查询 `year>=2020 && year<=2023`：`values_range` 在有序键上只取到 `Point{2022, idx}` 这个键，同一个 `idx` 只贡献一次候选；随后的 `RangeConditionChecker::check` 用 `check_values_any` 遍历该点全部值，`check_range` 命中 2022 即返回 true。估计侧 `estimate_multi_value_selection_cardinality` 则把"命中值数"折算成"命中点数"，避免一个多点被多算。取候选、精确校验、估计折算三者分别处理多值的不同侧面。

### 段从可写切到只读时的直方图

mutable 段的直方图随每次 `add_to_map` 增量维护；当索引优化把它换成 immutable 段时，直方图要么从内存结构序列化进 `histogram_config.json` 与 `histogram_borders.bin`，要么在建段时按同一批有序键重新 `insert` 出来。无论哪条路，`Histogram::open` 读回的 `borders` 与 `total_count` 必须与键集合一致，否则 `estimate` 会给出偏离的估计。段换型前后同一个 Range 条件的命中集合应当完全相同——变的是取候选的速度，不是结果。

## 关键取舍

**分档估计 vs 精确计数。** `Histogram` 用 BTreeMap 记边界与两侧计数，插入删除 O(log n)、估计按档插值；代价是倾斜分布下估计偏差，只能给 `min/exp/max` 区间而非精确值。

**有序键取点 vs 逐点比较。** `values_range` 一次区间扫描取出候选点，比逐点读 payload 比大小快；代价是要维护有序结构（mutable 用 `BTreeSet`，immutable 用排序容器），写入有 O(log n) 成本。

**多值折算 vs 简单命中数。** `estimate_multi_value_selection_cardinality` 用概率模型把"命中值数"折算成"命中点数"，避免多值点被重复计数；代价是引入阶乘对数近似与"每点平均 X 值"的假设。

**宽范围兜底 vs 强行收窄。** 索引对宽范围仍照常返回候选，不强行截断结果；代价是宽范围时几乎不省事，但只要语义需要就必须返回正确全集。

## 边界与常见误解

- **以为 Histogram 存的是每个值的精确计数。** 不。它存边界与 `Counts{left,right}`，档大小由 `precision` 与 `total_count` 动态决定，档内命中按覆盖比例插值。
- **以为 `estimate` 给出的是精确命中点数。** 不。它给 `(min, exp, max)` 三元组，倾斜分布下 `exp` 会偏；真实候选集由 `values_range` 精确取。
- **以为范围越宽索引越快。** 相反。范围越宽跨档越多、命中点越多，宽到覆盖值域时等于不过滤。
- **以为日期范围要另建一套索引。** 不。日期转成时间戳整数走同一套 `NumericIndex`，UUID 范围也转 `u128` 复用它。
- **以为一个点多个值会被重复计为多个命中点。** 不。`estimate_multi_value_selection_cardinality` 把命中值数折算成命中点数；`Point{val,idx}` 的 `idx` 让同一值的多个点仍可区分。
- **以为 `values_range` 的候选点还要逐点判范围。** 主条件候选已精确落在区间内；`RangeConditionChecker` 的精确校验主要处理多值点等边界，不是重新做粗筛。
- **以为 `is_principal`/`is_tenant` 是范围过滤参数。** 不。它们是 `IntegerIndexParams` 上的优化开关（principal 表示"多数过滤请求都会带上这个键"，影响存储组织；tenant 字段在建图时触发 `BlockSkip::for_field` 的分块策略），不参与 `Range` 的值比较。
- **以为空范围会 panic。** 不会。`check_boundaries` 先判起点>终点或相等且都 Excluded，`filter` 返回空迭代器，`estimate` 返回 `(0,0,0)`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/index/field_index/numeric_index/query.rs` | `range_cardinality` / `filter` / `estimate_cardinality` | 范围估选、区间取点与主条件 |
| `lib/segment/src/index/field_index/numeric_index/query.rs` | `for_each_payload_block` / `condition_checker` | 直方图切块与精确校验 |
| `lib/segment/src/index/field_index/histogram.rs` | `Histogram` / `Counts` / `estimate` | 分档、计数与区间估计 |
| `lib/segment/src/index/field_index/numeric_index/numeric_index_read.rs` | `NumericIndexRead` / `values_range` / `values_range_size` | 统一读接口与区间扫描 |
| `lib/segment/src/index/field_index/numeric_index/lifecycle.rs` | `HISTOGRAM_MAX_BUCKET_SIZE` / `HISTOGRAM_PRECISION` | 档大小上下限与精度常量 |
| `lib/segment/src/index/field_index/numeric_point.rs` | `Point` / `Numericable` | 有序键结构与数值转换 |
| `lib/segment/src/index/field_index/stat_tools.rs` | `estimate_multi_value_selection_cardinality` | 多值命中折算点数 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`query.rs`、`histogram.rs`、`numeric_index_read.rs` 的直接出处。
- [Qdrant 过滤文档](https://qdrant.tech/documentation/concepts/filtering/)：Range 条件与 payload 索引的用户侧说明。

## 与主核 / AI 的关系

主核（`engine/db/`）若要给 agent 的时序记忆做范围检索，这一页给出四条可迁移经验。

1. **数值用有序键 + 直方图。** 有序键负责精确取候选，直方图负责廉价估计，两者分工让"先估后取"成为可能。
2. **估计要给区间而非单点。** `min/exp/max` 让优化器知道估计的不确定性，倾斜分布下不至于把错误估计当精确值。
3. **多值字段要折算点数。** 命中值数不等于命中点数，用概率模型把前者压回后者，避免估计膨胀。
4. **范围选择性要提醒用户。** 宽范围等于白过滤，文档与工具层面应提示"范围越窄越省"，这比任何索引优化都直接。

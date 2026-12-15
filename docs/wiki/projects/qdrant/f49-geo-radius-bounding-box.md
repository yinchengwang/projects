---
project: qdrant
feature: geo-radius-bounding-box
title: 地理过滤：GeoRadius 与 GeoBoundingBox
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/index/field_index/geo_hash.rs
    symbols: [GeoHash, GeoHashRaw, circle_hashes, rectangle_hashes, create_hashes, common_hash_prefix, geo_hash_to_box, check_circle_intersection, encode_max_precision]
  - path: lib/segment/src/index/field_index/geo_index/read_ops.rs
    symbols: [GeoIndexRead, filter, estimate_cardinality, match_cardinality, for_each_payload_block, GeoConditionChecker]
  - path: lib/segment/src/index/field_index/geo_index/mod.rs
    symbols: [GeoIndex, GEO_QUERY_MAX_REGION, InMemoryGeoIndex]
  - path: lib/segment/src/index/field_index/geo_index/mutable_geo_index/inner.rs
    symbols: [InMemoryGeoIndex, points_per_hash, values_per_hash, points_map, point_to_values]
  - path: lib/segment/src/types.rs
    symbols: [GeoPoint, GeoRadius, GeoBoundingBox, CheckGeoPoint]
---

# 地理过滤：GeoRadius 与 GeoBoundingBox

## 先讲个场景

一个本地生活集合里每条点都带一个 `{lat, lon}` 的地理坐标。用户在地图上拖出一个圆："找这家店周围三公里内的餐厅"，或者框一个矩形："看这个行政区里的所有充电桩"。如果数据库把每个点的经纬度读出来、逐个算球面距离再筛，一百万个点就是一百万次 Haversine 计算，绝大多数根本不在附近的点也被算了一遍。

qdrant 的做法是先把地理坐标编码成 GeoHash 字符串，再按字符串前缀分桶存索引。查询时不在全库上算距离，而是先把圆或矩形翻译成"要覆盖哪些 GeoHash 桶"，只从这些桶里取候选点，桶外点连磁盘页都不会被读。桶内的点才做精确的距离比较——因为一个桶覆盖的是一块矩形区域，圆形边界附近必然有"桶沾了边但点其实在圆外"的情况。理解这段"粗筛桶、精判点"的两段式，才能解释为什么地理查询既不像全扫那么慢，也不像等值查询那么快。

<figure class="wiki-viz" data-viz="qdrant-geohash-cover-matrix" data-kind="matrix-grid" data-title="圆形与矩形查询覆盖 GeoHash 网格桶的对照矩阵"></figure>

## 一句话职责

地理字段建 `GeoIndex` 后按 GeoHash 分桶：`circle_hashes`/`rectangle_hashes` 把圆或矩形翻译成一组桶前缀，`GeoIndexRead::iterator` 只取这些桶的候选点，桶内再用 `GeoRadius::check_point`/`GeoBoundingBox::check_point` 做精确判定——桶外点不读磁盘页。

## 机制是什么

### 它解决什么

**第一，把"附近"查询变成前缀桶查找。** 经纬度编码成 GeoHash 字符串（最长 12 位，约定约 6 平方厘米），字符串前缀对应一块矩形区域。`InMemoryGeoIndex` 用 `BTreeMap<GeoHash, usize>` 记每个前缀桶的点数与值数，用 `points_map` 记每个桶到点偏移的集合。查询只要拿到要覆盖的桶前缀列表，就能按前缀取出候选点。

**第二，把范围翻译成"刚好覆盖"的桶集合。** `circle_hashes` 与 `rectangle_hashes` 都用 `create_hashes`：从 GeoHash 精度 0 开始逐档加密，取"桶数不超过 `GEO_QUERY_MAX_REGION` 的最粗一档"。`GEO_QUERY_MAX_REGION = 12` 是上限——桶数超过 12 就退回上一档更粗的前缀，用更少的桶覆盖更大的区域，代价是桶内要多判一些点。

**第三，两段判定保证正确性。** 桶是矩形，圆是圆形，矩形桶与圆相交不代表桶内每个点都在圆内。`filter` 先用 `iterator(geo_hashes)` 取候选，再对每个点调 `check_values_any(point, |p| condition.check_point(p))` 精确判。圆的精确判定还有一次廉价拒绝：先算纬度方向的球面距离，超过半径就直接 false，省掉一次完整 Haversine。

### 它不解决什么

- **不做"几何精确索引"。** 桶是 GeoHash 矩形，圆形和多边形查询都要先覆盖一片桶再精判；桶边界上的点必然被多读。
- **不直接读桶外点。** 这是设计目标而非附加优化：`iterator` 只按给定的前缀取点，桶外点的页根本不进 IO。
- **不保证桶数恒定。** 桶数由精度自适应决定，最多 12 个；范围越大、跨越的桶越多时精度下降，桶内候选变多。
- **不存点的原始经纬度在桶键里。** 桶键是编码后的 `GeoHash`，精确判定用的经纬度存在 `point_to_values` 或 mmap 的值存储里，两者按点偏移对齐。
- **不替用户选 GeoHash 精度。** 精度由 `create_hashes` 按上限自动选，用户只给圆或矩形。

### 上下游是谁

- **类型定义**：`types.rs` 定义 `GeoPoint`、`GeoRadius { center, radius }`、`GeoBoundingBox { top_left, bottom_right }` 与 `CheckGeoPoint` trait。
- **编码**：`geo_hash.rs` 定义 `GeoHash(u64)` 打包格式、`encode_max_precision`、`circle_hashes`、`rectangle_hashes`、`common_hash_prefix`、`geo_hash_to_box`。
- **索引读**：`read_ops.rs` 定义 `GeoIndexRead` trait，`filter`、`estimate_cardinality`、`match_cardinality`、`for_each_payload_block` 四个自由函数基于它实现。
- **三种变体**：`GeoIndex` 枚举有 `Mutable`/`Immutable`/`OnDisk` 三种，`GeoIndexRead` 为它们提供统一读接口；`OnDisk` 变体读 mmap，`is_cold()` 为真，走批量预取路径。

<figure class="wiki-viz" data-viz="qdrant-geohash-segments" data-kind="array-segments" data-title="GeoHash 字符串的前缀分段存放与相邻区域的编码聚拢"></figure>

## 数据结构长什么样

### GeoHash：把字符串压进 64 位

`GeoHash(u64)` 是 base32 字符串的打包表示：每个字符占 5 位，长度占低 4 位（`MAX_LEN = 12`，`LEN_MASK = 0b1111`），5×12+4=64 位刚好放满。字符按反序存放以保持字典序（注释用 `dr5ruj447` 的位布局示意）。`GeoHashRaw(pub u64)` 是它的 `bytemuck::Pod` 孪生兄弟，用于序列化/反序列化——它可能包含非法位模式，`normalize()` 把长度字段之外的位清掉。`BASE32` 字母表是 `0123456789bcdefghjkmnpqrstuvwxyz`。

打包成 `u64` 的直接好处是可以 `Ord`/`Hash`/`Copy`，直接当 `BTreeMap` 的键、按前缀排序。前缀操作 `truncate(precision)` 把字符串截到指定长度，`starts_with` 判前缀关系—— rectangles 覆盖了 `common_hash_prefix` 用逐字符比较找一组哈希的最长公共前缀。

### InMemoryGeoIndex：四张表一起维护

`InMemoryGeoIndex` 有四张核心表：`points_per_hash: BTreeMap<GeoHash, usize>`（每个桶多少点）、`values_per_hash: BTreeMap<GeoHash, usize>`（每个桶多少值）、`points_map: BTreeMap<GeoHash, AHashSet<PointOffsetType>>`（每个桶有哪些点）、`point_to_values: Vec<Vec<GeoPoint>>`（按点偏移存的坐标）。还有 `points_count`/`points_values_count`/`max_values_per_point` 三个计数。

写入时 `add_many_geo_points` 对每个坐标用 `encode_max_precision` 编成 12 位哈希，然后按每个前缀长度逐级更新四张表——源码注释的示意 `{ "d":10, "dr":10, "dr5":4, ... }` 正是"一个点的哈希在每个前缀层都加一"。删除时 `remove_point` 用 `decrement_hash_value_counts` 对每个值减计数，再用 `removed_geo_hashes` 去重后只对每个唯一哈希更新按点计数的表——注释明确说这是为了避免重复坐标导致计数漂移。

### 三种变体的落盘

`GeoIndex` 枚举有 `Mutable`（内存 `InMemoryGeoIndex` + `Blobstore`，可写）、`Immutable`（载入堆的只读格式）、`OnDisk`（直接读 mmap 的只读格式）。`OnDiskGeoIndex` 的落盘文件包括 `counts_per_hash.bin`、`points_map.bin`、`points_map_ids.bin`、`deleted.bin` 与统计文件；`points_map.bin` 存 `(hash, ids_start, ids_end)`，`points_map_ids.bin` 存按前缀聚拢的点偏移数组——源码注释画了 `(ABC,10,20)|(ABD,20,40)` 指向 `1,8,10,18,...` 的布局图。运行时删除只更新内存位图、`flusher` 是空操作，重载时要用 `id_tracker.deleted_point_bitslice()` 重新提供权威删除集。

### GeoRadius 与 GeoBoundingBox

`GeoRadius { center: GeoPoint, radius: OrderedFloat<f64> }`，半径单位是米。`CheckGeoPoint::check_point` 先做一次廉价拒绝：算纬度方向的球面距离 `lat_distance`，乘 `(1 - 1e-9)` 后若已 ≥ 半径就返回 false（留浮点余量避免误拒边界点）；否则才用 `Haversine.distance` 算完整球面距离 `< radius`。

`GeoBoundingBox { top_left, bottom_right }` 用经纬度矩形判：经度方向若 `top_left.lon > bottom_right.lon` 说明跨反经线，判定改成 `lon > top_left.lon || lon < bottom_right.lon`；纬度方向是 `bottom_right.lat < lat < top_left.lat`。两者都严格不等号，边界点不算命中。

### GeohashBoundingBox：查询范围的四角表示

`GeohashBoundingBox` 是查询范围与桶覆盖之间的中间结构，四个字段是 `north_west`、`south_west`、`south_east`、`north_east`，每个都是一个 `GeoHash`。`circle_hashes` 与 `rectangle_hashes` 都先把输入范围转成这个结构，再调它的 `geohash_regions(precision, max_regions)` 逐行扫描覆盖桶。`south_east` 标了 `#[cfg_attr(not(test), expect(dead_code))]`——它只为对称性保留，不参与计算。

切面还有两个球面修正函数。`sphere_lon` 把超出 `[-180,180)` 的经度绕回另一侧（`181 → -179`），`sphere_lat` 把超界纬度钳到 `±90 ± 1e-12`。`sphere_neighbor` 借这两个修正跨球极或反经线找相邻桶：它先 `decode` 出桶中心与误差半径，按方向偏移两倍误差后重新 `encode`。所以矩形跨反经线时，桶覆盖不会在经度边界处断裂——这是"范围到桶"这一层专门处理的球面积分边界。

<figure class="wiki-viz" data-viz="qdrant-geo-radius-trace" data-kind="trace-path" data-title="半径查询逐桶读页、桶内精确判距的轨迹路径"></figure>

## 怎么实现的

### 第一步：GeoHash 编码与前缀分段

`encode_max_precision(lon, lat)` 用 `geohash::encode` 编到 12 位，转成 `GeoHash`。写入索引时，一个点的 12 位哈希会按每个前缀长度（1..12）逐级插入 `points_per_hash`/`values_per_hash`/`points_map`——这样查任意前缀长度的桶都能 O(1) 拿到计数与点集。`points_map` 的值用 `AHashSet` 去重，保证同一坐标的点在不同前缀层都只记一次。

### 第二步：圆查询的桶覆盖

`circle_hashes(circle, max_regions)` 先算圆的外接矩形 `minimum_bounding_rectangle_for_circle`，转成 `GeohashBoundingBox`，再调 `create_hashes`。`mapping_fn` 对每个精度先算矩形覆盖的桶（最多 `max_regions` 个），再用 `check_circle_intersection` 过滤掉与圆不相交的桶——它用桶的 `decode_bbox` 算包围盒中心与半对角线，若 `半对角线 + radius > 中心到圆心的距离` 则保留。`create_hashes` 从精度 0 到 12 逐个试，取最后一个 `Some` 的结果（精度越粗桶越大、桶数越少），于是得到"在 12 桶上限内最精细的一组桶"。

### 第三步：矩形查询的桶覆盖

`rectangle_hashes(rectangle, max_regions)` 更直接：把矩形转成 `GeohashBoundingBox`，`mapping_fn` 对每个精度调 `geohash_regions(precision, max_regions)`，再由 `create_hashes` 选最精细的一档。`geohash_regions` 从西北角的桶走到东北角、逐行扫描到南边界，`seen` 超过 `max_regions` 就返回 `None` 让 `create_hashes` 退回上一档。矩形查询不做相交过滤——矩形本身就是桶覆盖的形状，只是边界上会多覆盖一点。

### 第四步：filter 的两段判定

`read_ops::filter` 对三种条件各走一支。`geo_bounding_box` 分支：`rectangle_hashes` 得桶列表 → `geo.iterator(geo_hashes)` 取候选点 → 每点 `check_values_any` 用 `check_point` 精确判。`geo_radius` 分支完全相同，只把 `rectangle_hashes` 换成 `circle_hashes`、`check_point` 换成半径判定。`geo_polygon` 分支用 `polygon_hashes` 与多边形转换后的 checker。三支共享同一个骨架：先按桶取候选，再逐点精判。

### 第五步：iterator 的去重责任

`GeoIndexRead::iterator(values: Vec<GeoHash>)` 的注释明确：一个点可能落在多个桶前缀里，迭代器可能重复产出同一偏移，"需要唯一性的调用方自己去重"。`filter` 用 `iterator(...).filter(check)` 返回的是可能重复的迭代器——重复点不影响"是否存在"的语义（打分侧会按点偏移处理），但调用方若要点集唯一必须自己收 `AHashSet`。这是一个有意把去重成本留给调用方的设计。

### 第六步：基数的区间估计

`estimate_cardinality` 先算桶列表，再调 `match_cardinality`：取最长公共前缀 `common_hash_prefix(values)`，用它拿到总数与总价值数；对每个桶求点数累加 `sum`、记录单桶最大 `maximum_per_hash`。`min` 用 `max(sum/max_values_per_point, total_values - total_points, maximum_per_hash)` 夹逼，`max = min(sum, total_points)`，`exp` 交给 `estimate_multi_value_selection_cardinality(total_points, total_values, sum)` 把"命中的值数"折算成"命中的点数"。估计最后挂上 `PrimaryCondition::Condition(FieldCondition)` 作为候选来源承诺。

### 第七步：按桶切 payload 块

`for_each_payload_block` 用 `large_hashes(threshold)` 找点数超过阈值的桶，`large_regions` 按 `b.cmp(a)` 排序（最小的在前），然后跳过已被更粗前缀包含的桶（`current_region.starts_with(region)` 判前缀关系），剩下的每个桶用 `geo_hash_to_box` 转成一个 `GeoBoundingBox` 条件，产出 `PayloadBlockCondition { condition, cardinality: size }`。这让优化器能按桶把大地理范围切成若干块，服务带过滤建图的分块策略。

### 第八步：条件 checker 与冷索引批量预取

`condition_checker` 对 `geo_radius`/`geo_bounding_box`/`geo_polygon` 分别建 `GeoConditionChecker`。它实现 `ConditionChecker`：`check` 走 `check_values_any`，`check_batched` 走 `for_each_matching_value`，配合 `Partitioner` 一次判一批点——让 OnDisk 变体能重叠一批 mmap 读取。`ConditionCheckerEnum::reads_cold_index` 对地理索引看 `index().is_cold()`，OnDisk 变体为真时 `OptimizedFilter::into_matches` 会走 `CHECK_BATCH_SIZE=1024` 的批量收集路径。

### 第九步：精度上限的两难

`create_hashes` 的循环 `take_while(|hashes| hashes.is_some())` 遇到第一个 `None`（桶数超上限）就停，取上一档结果。这带来一个明确的两难：精度粗 → 桶少、读页少，但每桶覆盖面积大、桶内要精判的点多；精度细 → 桶多、读页多，但每桶点少。`GEO_QUERY_MAX_REGION=12` 就是把这两端折中——大范围查询强制用粗桶，因而"半径越大，桶内精判越多"，这是半径查询比矩形查询更容易多读点的根源。

### 第十步：删除与重载的一致性

`OnDiskGeoIndex` 的 `flusher` 是空操作，运行时删除只更新内存 `deleted` 位图，不落盘。重载时必须通过 `open(..., deleted_points, ...)` 重新传入权威删除集（通常来自 `id_tracker.deleted_point_bitslice()`），否则已删点会重新出现。这是"不可变索引 + 外部删除位图"的取舍：写路径干净（索引文件永不改写），代价是删除状态必须由调用方在每次打开时提供。

## 一次操作里数据怎么变

### 一次半径查询的执行

请求 `geo_radius{center, radius:3000}` → `circle_hashes` 算外接矩形、逐精度挑出最多 12 个与圆相交的桶 → `GeoIndexRead::iterator(hashes)` 从 `points_map` 或 mmap 按桶前缀取候选 → 每点 `check_values_any` 用半径的 `check_point` 先做纬度廉价拒绝、再算 Haversine 精确判 → 命中点交给打分。桶外点从不进入候选。

### 一次矩形查询的执行

请求 `geo_bounding_box{top_left, bottom_right}` → `rectangle_hashes` 逐精度覆盖矩形、取最精细且不超 12 桶的一档 → `iterator` 按桶前缀从 `points_map` 或 mmap 取候选 → 每点用 `check_point` 判 `top_left.lon < lon < bottom_right.lon` 与纬度区间（跨反经线时用或运算，`sphere_lon` 保证桶覆盖不裂）→ 命中点进入打分。矩形边界严格不等号，正好压在边上的点不命中。

### 写入一个带坐标的点

用户 upsert 一条带 `{lat, lon}` 的点 → `ValueIndexer::get_value` 从 JSON 对象取出 lon/lat → `GeoPoint::new` 校验范围 → `add_many_geo_points` 编成 12 位哈希，按每个前缀更新 `points_per_hash`/`values_per_hash`/`points_map`，坐标本体存进 `point_to_values` → 计数 `points_count` 加一。若是不可变段，则 builder 先把点攒在内存的 `InMemoryGeoIndex`，`finalize` 时一次性写出 mmap 文件。

### 半径放大的代价

半径从 500 米放大到 20 公里：外接矩形变大，同一精度下桶数超过 12，`create_hashes` 被迫退回更粗的前缀。桶数可能仍是 12 个，但每个桶覆盖的面积大得多，`iterator` 取出的候选点数成倍增长，`check_point` 的精判次数随之上涨——这就是为什么半径越大，地理查询退化得越明显。粗桶还让更多"桶沾边但点在圆外"的候选进入精判，二次放大第二段成本。

### 删除一个点后的再查询

用户删除某点 → OnDisk 变体只在内存 `deleted` 位图里置位 → 当下查询的 `iterator`/`check_values_any` 已按位图跳过它。段重载后若调用方忘记传 `deleted_point_bitslice()`，位图丢失，这个点会重新出现在候选里——所以删除集是"重载必须重新提供"的外部状态，不是索引文件的一部分。

### 一次跨反经线的矩形

矩形的 `top_left.lon = 170`、`bottom_right.lon = -170`：经度判定走 `lon > 170 || lon < -170`，覆盖的是反经线附近的一条带。`GeohashBoundingBox::try_from` 在编码时会处理球面溢出（`sphere_lon`/`sphere_lat`），保证桶覆盖不因经度跨界而断裂——这是普通矩形判定之外的特殊分支。

## 关键取舍

**GeoHash 分桶 vs 逐点算距离。** 分桶用前缀 O(1) 取候选、桶外点不读页；代价是桶边界附近要多判一些点，且大范围查询被 12 桶上限逼到粗精度。用"一些桶内精判"换掉"绝大多数点的距离计算"。

**打包 u64 vs 存字符串。** `GeoHash(u64)` 把 12 字符压进 8 字节，可 `Ord`/`Hash`/`Copy`，直接做 `BTreeMap` 键；代价是不能直接当字符串打印，需要 `Display`/`EcoString` 转回，还要 `GeoHashRaw` 处理序列化的非法位模式。

**不可变 mmap + 外部删除位图 vs 可变索引。** OnDisk 变体的索引文件一次写好永不改写，运行时删除只动内存位图；代价是重载必须由调用方重新提供权威删除集，`flusher` 是空操作。

**自适应精度 vs 固定精度。** `create_hashes` 按 12 桶上限自动选最精细的一档，用户不用调参；代价是精度随范围跳变，同一形状在不同尺度下桶粒度不同，估计与延迟也随之起伏。

## 边界与常见误解

- **以为地理查询直接算每个点的距离。** 不。先按 GeoHash 桶取候选，桶外点不读；只有桶内点才做 Haversine 精判。
- **以为圆圈覆盖的桶里每个点都命中。** 不。桶是矩形，圆是圆形，边界上的桶里有点在圆外；`check_point` 就是为这一步准备的精判。
- **以为 `common_hash_prefix` 是查询用的。** 不。它只服务基数估计：先找一组桶的最长公共前缀，用它拿到总点数与总价值数，再折算区间；真正的查询覆盖走 `geohash_regions`。
- **以为桶数固定不变。** 不。`create_hashes` 从精度 0 到 12 自适应，取不超过 12 桶的最精细一档；范围越大桶越粗、桶内点越多。
- **以为矩形边界上的点算命中。** 不算。`check_point` 用严格不等号（`top_left.lon < lon < bottom_right.lon`），正好在边上的点被排除。
- **以为 `GeoHash` 存的是字符串。** 不。它是压进 `u64` 的打包值（5 位/字符 + 4 位长度），`GeoHashRaw` 才是序列化用的 Pod 表示。
- **以为 `iterator` 给出的点不会重复。** 会。一个点可能落进多个桶前缀，注释明确让调用方自己去重。
- **以为 OnDisk 索引的删除会写盘。** 不会。`flusher` 是空操作，删除只在内存位图，重载必须重传 `deleted_points`。
- **以为半径查询和矩形查询代价一样。** 不一样。圆要过滤"桶与圆不相交"的桶、还要逐点算 Haversine；矩形只判经纬度区间。半径越大越吃亏。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/index/field_index/geo_hash.rs` | `GeoHash` / `GeoHashRaw` / `encode_max_precision` | 打包编码、序列化表示与最高精度编码 |
| `lib/segment/src/index/field_index/geo_hash.rs` | `circle_hashes` / `rectangle_hashes` / `create_hashes` / `check_circle_intersection` | 范围到桶的翻译、精度自适应与圆相交过滤 |
| `lib/segment/src/index/field_index/geo_hash.rs` | `common_hash_prefix` / `geo_hash_to_box` | 最长公共前缀与桶转矩形 |
| `lib/segment/src/index/field_index/geo_index/read_ops.rs` | `GeoIndexRead` / `filter` / `estimate_cardinality` | 统一读接口、两段判定与基数估计 |
| `lib/segment/src/index/field_index/geo_index/read_ops.rs` | `match_cardinality` / `for_each_payload_block` / `GeoConditionChecker` | 桶基数区间、分块与批量 checker |
| `lib/segment/src/index/field_index/geo_index/mod.rs` | `GeoIndex` / `GEO_QUERY_MAX_REGION` | 三种变体枚举与桶数上限 |
| `lib/segment/src/index/field_index/geo_index/mutable_geo_index/inner.rs` | `InMemoryGeoIndex` / `points_per_hash` / `points_map` / `point_to_values` | 前缀分桶的四张内存表 |
| `lib/segment/src/types.rs` | `GeoPoint` / `GeoRadius` / `GeoBoundingBox` / `CheckGeoPoint` | 坐标与范围类型、精确判定 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`geo_hash.rs`、`geo_index/read_ops.rs`、`mutable_geo_index/inner.rs` 的直接出处。
- [Qdrant 地理过滤文档](https://qdrant.tech/documentation/concepts/filtering/#geo-filtering)：GeoRadius 与 GeoBoundingBox 的用户侧写法说明。
- [GeoHash 原理](https://en.wikipedia.org/wiki/Geohash)：base32 编码与前缀区域划分的背景。

## 与主核 / AI 的关系

主核（`engine/db/`）若要给 agent 的位置感知检索提供地理过滤，这一页给出四条可迁移经验。

1. **空间查询先分桶再精判。** 用 GeoHash 之类的空间填充编码把二维范围变成前缀桶查找，桶外数据不读；桶内保留精确判定兜住边界误差。
2. **范围到桶要设上限。** 桶数无上限会让大范围查询读爆磁盘；`GEO_QUERY_MAX_REGION=12` 把精度与桶数折中，代价写在桶内精判里。
3. **不可变索引配外部删除位图。** 写路径干净、文件永不改写，但重载时必须重传权威删除集——这个契约要在接口层写清楚，否则删过的数据会复活。
4. **估计与基数要分位。** 多值点的"命中值数"不等于"命中点数"，`estimate_multi_value_selection_cardinality` 把前者折算成后者；任何多值字段的地理/数值估计都该有这一步。

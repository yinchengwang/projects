---
project: qdrant
feature: condition-match-hasid-isempty-nested
title: 等值与成员过滤：Match 与 HasId 与 IsEmpty 与 Nested
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/types.rs
    symbols: [Condition, FieldCondition, Match, HasIdCondition, IsEmptyCondition, IsNullCondition, NestedCondition, SliceCondition, HasVectorCondition, Slice, slice_point_id_hash, HAS_ID_CONDITION_ARC_THRESHOLD]
  - path: lib/segment/src/payload_storage/query_checker.rs
    symbols: [check_payload, check_filter, check_field_condition, check_is_empty_condition, check_is_null_condition, select_nested_indexes]
  - path: lib/segment/src/payload_storage/condition_checker.rs
    symbols: [ValueChecker, check_is_empty, check_is_null]
  - path: lib/segment/src/index/struct_payload_index/read_view/filtering.rs
    symbols: [condition_cardinality, query_field, estimate_field_condition]
---

# 等值与成员过滤：Match 与 HasId 与 IsEmpty 与 Nested

## 先讲个场景

一个电商集合里每条点都带 payload：`city` 是字符串、`price` 是整数、`tags` 是字符串数组、还有对象数组字段（存评论，每条评论对象里有 rating 和 author 字段）。运营在后台点了几个筛选器，于是查询里同时出现好几种完全不同的条件：`city == "Berlin"` 要按等值找、`id in [...]` 要按一组点标识找、`tags == null` 要找没有标签的点、评论数组里要有评分大于四的评论。这些条件长得完全不一样，但在 qdrant 里它们被塞进同一个 `Filter`，交给同一套判定逻辑逐条求值。

让人困惑的是它们的"命中范围"根本不在一个维度上：等值比的是字段的值，成员判定比的是点自己的外部 id，空值判定看的是字段存不存在，嵌套判定则钻进数组里的每个对象再跑一遍子查询。新手最容易踩的坑是把 `is_empty` 和 `is_null` 当成同一个东西，或者以为 `HasId` 也是"某个字段的值等于这些 id"。理解这一页的关键，是先看清楚 `Condition` 这层枚举把每种判定分开装在哪个变体里，以及它们最后怎样汇到同一个布尔判断上。

<figure class="wiki-viz" data-viz="qdrant-condition-variants-matrix" data-kind="matrix-grid" data-title="Condition 各变体与判定对象、取值来源、索引可用性的对照矩阵"></figure>

## 一句话职责

`Condition` 是 qdrant 过滤条件的总入口：字段条件（`FieldCondition` 里的 `match` 等）判"值"，`HasId` 判"点标识是否在一组里"，`IsEmpty`/`IsNull` 判"字段是否缺失或为 null"，`Nested` 判"数组里是否有一个对象满足子查询"，`Slice` 按确定性切片，`HasVector` 判向量名是否存在；它们最终都被 `check_payload` 收拢成一个逐点的真或假。

## 机制是什么

### 它解决什么

**第一，把异构条件统一成一种可组合的判定。** 用户侧的过滤需求千差万别——等值、集合成员、空值、嵌套、切片、向量存在性——如果每种条件各走一条查询路径，优化器就无法把它们放进同一个 `must`/`should`/`must_not` 里排序。`Condition` 枚举用一层 tagged 容器把这些变体并列，让 `check_filter` 能用同一套四侧逻辑处理任何条件组合。

**第二，区分"字段的值"与"点自身的属性"。** `Field` 条件从 payload 里取值再比；`HasId`、`Slice`、`HasVector` 根本不读 payload——它们分别查 id_tracker 的外部 id 映射、对外部 id 做哈希取模、查向量存储里该名字的向量是否被删除。这条分界是理解选型的前提：`HasId` 里的那组数字是点标识，不是任何字段的值。

**第三，把"没有值"这件事表达清楚。** `IsEmpty` 和 `IsNull` 是两个独立变体，分别回答"字段缺失或数组为空"与"字段值为 null"。它们既能写成 `Condition::IsEmpty` 这种顶层变体，也能写成 `FieldCondition` 里的 `is_empty`/`is_null` 字段，两条写法最后落到同一个判定函数。

### 它不解决什么

- **不做范围与地理判定。** `Range`、`GeoRadius`、`GeoBoundingBox` 属于 `FieldCondition` 的其他字段，由数值索引与地理索引服务，不在本页这几种等值/成员/空值条件的范围里。
- **不替用户建索引。** `Match` 的字符串等值可以由 `MapIndex` 加速，但 `HasId` 走 id_tracker、`IsEmpty` 走 null 索引或 payload，条件本身只描述语义，不承诺走哪条物理路径。
- **不在嵌套里支持点标识与向量判定。** `check_payload` 递归进嵌套对象时，给 `HasId` 传的是 `None` id_tracker、给 `HasVector` 传的是空映射，源码注释明确写着这两类检查在嵌套字段里不支持。
- **不做模糊匹配的索引保证。** `Match::Substring` 的注释指出它没有键序边界可借，无论哪个索引服务它都要看遍该字段的每个不同值。

### 上下游是谁

- **类型定义**：`types.rs` 定义 `Condition`、`FieldCondition`、`Match` 以及各个条件结构体，`serde(untagged)` 决定用户 JSON 落到哪个变体。
- **逐点判定**：`payload_storage/query_checker.rs` 的 `check_payload` 按变体分派，`condition_checker.rs` 的 `ValueChecker` 实现 `Match` 与 `FieldCondition` 的值级比较。
- **估计与候选**：`struct_payload_index/read_view/filtering.rs` 的 `condition_cardinality` 把条件转成 `CardinalityEstimation`，`query_field` 把主条件变成候选点迭代器。
- **索引侧**：有索引的字段通过 `FieldIndexRead` 的 `special_check_condition`/`filter`/`estimate_cardinality` 参与，无索引时回落到 payload 实算。

<figure class="wiki-viz" data-viz="qdrant-hasid-allowed-set-state" data-kind="collection-state" data-title="HasId 的允许点标识集合此刻装了哪些 id，以及解析后的内部偏移候选"></figure>

## 数据结构长什么样

### Condition：十个变体，八个来自用户

`Condition` 用 `serde(untagged)` 定义，用户可写出的变体有八个：`Field(FieldCondition)`、`IsEmpty`、`IsNull`、`HasId`、`HasVector`、`Slice`、`Nested`、`Filter`（递归过滤器）。另外两个带 `#[serde(skip)]`：`CustomIdChecker` 是内部闭包判定，`ResolvedPoints` 是某个段已经算好、供一批搜索共享的结果集。untagged 意味着反序列化会按顺序尝试每个变体，谁先匹配上就用谁——这也是为什么各条件结构体的字段互不重叠，否则会产生歧义。

`FieldCondition` 自身有八个可选字段：`key`、`match`、`range`、`geo_bounding_box`、`geo_radius`、`geo_polygon`、`values_count`、`is_empty`、`is_null`。它们彼此是"或"的关系——`ValueChecker::check_match` 把每个字段依次试一遍，任一命中即为真。这解释了为什么一条 `FieldCondition` 一般只填一个判定字段：填多个等于把它们并起来。

### Match：八个成员，等值是其中一个

`Match` 是从 `MatchInterface` 转出来的 `untagged` 枚举，共八个变体：`Value`（标量等值）、`Text`、`TextAny`、`Phrase`、`Prefix`、`Substring`、`Any`（成员属于一个列表）、`Except`（成员不属于一个列表）。构造入口是 `Match::new_value`、`new_text`、`new_prefix`、`new_substring`、`new_any`、`new_except` 等一组方法。

`Match::Value` 只接受三种配对：布尔对布尔、字符串对字符串、数字对整数（走 `as_i64`）。字符串与数字不会互转，布尔也不会当 0/1。`Any` 与 `Except` 的成员列表用 `AnyVariants::Strings` 或 `AnyVariants::Integers` 承载，判定里有个 `INDEXSET_ITER_THRESHOLD` 阈值：列表短时逐个 `iter().any`，长时直接 `contains`，避免在长列表上做线性扫描。

### HasIdCondition：大集合用 Arc 共用

`HasIdCondition` 只有一个字段 `has_id`，类型是 `MaybeArc<AHashSet<PointIdType>>`。`From<AHashSet<PointIdType>>` 实现里有个常量 `HAS_ID_CONDITION_ARC_THRESHOLD = 1000`：超过一千个点标识就把它包进 `Arc`，否则直接持有集合。注释给出的理由是过滤会被频繁克隆，大集合用 `Arc` 能降低克隆成本与内存放大。它的 `Hash` 实现用 `unordered_hash_unique` 对集合元素做与顺序无关的哈希，保证同一组 id 在不同插入顺序下哈希一致。

### IsEmpty 与 IsNull：两套结构体，两条写法

`IsEmptyCondition { is_empty: PayloadField }` 与 `IsNullCondition { is_null: PayloadField }` 是两个独立结构体，都能从 `JsonPath` 直接 `From` 出来。同一语义还能写进 `FieldCondition.is_empty`（`Option<bool>`）或 `FieldCondition.is_null`（`Option<bool>`）。`bool` 参数允许反写：`is_empty: false` 表示"字段非空"，`is_null: false` 表示"字段值不为 null"。

判定本体是两个小函数。`check_is_empty` 按 JSON 值类型分支：`Value::Null` 返回 `is_empty` 本身（字段取值落在 null 上时视为空），`Bool`/`Number`/`String`/`Object` 返回 `!is_empty`（有具体值就不空），`Value::Array` 用 `array.is_empty() == is_empty`。`check_is_null` 的差异在数组：`array.iter().any(|x| x.is_null()) == is_null`，即数组里只要有一个 null 元素就算"含 null"，而不是看数组本身。

### Slice 与 HasVector：不看 payload 的两个变体

`Slice { total: NonZeroU32, index: u32 }` 把点标识空间切成 `total` 个互不相交的片，判定式是 `slice_point_id_hash(id) % total == index`。`slice_point_id_hash` 用零密钥的 SipHash-2-4：数字 id 写八字节小端，UUID 写十六个 RFC 4122 字节。注释特别说明这是公开 API 契约，客户端可以在本地复算，因此绝不能改。`HasVectorCondition` 只包一个 `VectorNameBuf`，判定时查向量存储里这个名下的向量是否被删除。

### Nested：数组元素各自跑一遍子查询

`Nested { key, filter }` 持有键与一个完整 `Filter`。`NestedCondition::array_key` 会在键尾补上 `[]`（若还没有），把用户写的评论数组键变成带 `[]` 的路径，让路径指向数组元素。`check_payload` 对嵌套路径取到的每个值筛出 `as_object()`，再对每个对象递归调用 `check_payload`，子查询里任何一个对象命中就算命中。

<figure class="wiki-viz" data-viz="qdrant-isempty-field-fork" data-kind="flow-chart" data-title="IsEmpty 按字段缺失与字段有值分叉，并与 IsNull 的判定分道"></figure>

## 怎么实现的

### 第一步：从 Filter 拆出四侧

`check_filter` 把一条 `Filter` 依次拆成 `should`、`min_should`、`must`、`must_not` 四侧并做逻辑与：should 至少一条命中（空则真）、min_should 命中数达到 `min_count`、must 全部命中、must_not 全部不命中。`check_condition` 是分派中枢：`Condition::Filter` 递归回 `check_filter`，其余九个变体统一交给传入的 checker 闭包。这个结构是后续所有条件判定的公共外壳。

### 第二步：逐点取值后按变体分派

`check_payload` 接收一个惰性取 payload 的闭包、可选的 id_tracker、向量存储映射、query、点偏移与字段索引映射。它构造的 checker 闭包就是这一步的分派表：`Field` 走 `check_field_condition`，`IsEmpty`/`IsNull` 走各自的检查函数，`HasId` 先 `external_id(point_id)` 再查集合，`HasVector` 查存储是否删了向量，`Slice` 对外部 id 调 `slice.check`，`Nested` 走递归，`ResolvedPoints` 查结果集是否含该点。最后把闭包交给 `check_filter`，四侧逻辑在此收口。

### 第三步：Match 的值级比较

`ValueChecker` trait 把"一个 payload 值是否命中"抽象成 `check_match`/`check`/`check_empty`。`FieldCondition::_check` 遇到 `Value::Array` 时对元素做 `any`，标量则直接比。`Match::check_match` 对八个变体各走一支：`Value` 按类型配对比相等，`Any`/`Except` 按阈值选迭代或哈希查找，`Prefix`/`Substring` 分别用 `starts_with`/`contains`，`Text`/`Phrase`/`TextAny` 走未索引的文本匹配函数。类型对不上时一律返回 false，不做隐式转换。

### 第四步：空值与缺失的精确区分

这是最容易写错的一步。`FieldCondition::check` 先看 `values_count`，再看 `is_empty`，再看 `is_null`，都不是才走 `_check`。字段取值列表为空时，`check_field_condition` 直接返回 `field_condition.check_empty()`：普通 match 返回 false，`is_empty: true` 返回 true，`is_null: false` 返回 `!false` 即 true。反过来，字段有值时 `check_is_empty` 对 `Value::Null` 返回 `is_empty` 本身——也就是说"字段存在但值为 null"在 `is_empty: true` 下也命中，这一点与"数组为空"分支并列，理解了它就理解了空值条件与等值条件的根本区别。

### 第五步：HasId 的估计与候选解析

`condition_cardinality` 处理 `HasId` 时，把集合里的外部 id 交给 `id_tracker.resolve_external_ids` 解析成内部偏移，然后 `sort_unstable` 按偏移排序——注释说明这是为了同分点的顺序确定，并让存储读取顺序连续。估计值 `min=exp=max=解析出的点数`，主条件是 `PrimaryCondition::Ids(ResolvedHasId { point_ids, resolved_point_offsets })`。查询侧 `query_field` 遇到这个主条件就直接返回偏移迭代器，不必逐点判 id 成员关系。这正是"小集合用 HasId"的底气：集合多大就只解析多少个点。

### 第六步：IsEmpty 与 IsNull 的代价估计

`condition_cardinality` 对顶层 `IsEmpty`/`IsNull` 先构造一个 `FieldCondition::new_is_empty(key, true)` 或 `new_is_null(key, true)`，再调 `estimate_field_condition` 问字段索引；字段没建 null 索引时回落到 `CardinalityEstimation::unknown(available_points)`，给 `min=0, exp=总数一半, max=总数` 的宽区间。也就是说空值条件能不能估准，取决于该字段有没有 null 索引，而不是条件本身。

### 第七步：嵌套的路径前缀与递归

`Nested` 判定时先取 `nested.array_key()`（键尾补 `[]`），用 `select_nested_indexes` 按路径前缀挑出可用的嵌套字段索引，再对 `get_value` 取到的每个对象值递归 `check_payload`。递归时特意传 `None` 的 id_tracker 与空的向量映射，于是子查询里的 `HasId`/`HasVector` 都不成立。多层嵌套就靠 `JsonPath::extend_or_new` 逐层拼完整路径，估计侧 `estimate_nested_cardinality` 也沿同一条路径走。

### 第八步：Slice 的确定性切片

`Slice::check` 对每个点算 `slice_point_id_hash(id) % total == index`。因为哈希是零密钥 SipHash 且对 id 的规范字节编码固定，同一 id 在任意查询、任意段、任意平台上都落在同一片；不同 `total` 的切片彼此相关（比如 `total:4` 的 0 片是 `total:2` 的 0 片的子集），这让小样本能被包含在大样本里。`condition_cardinality` 给Slice 的估计是 `exp = available_points / total`，且没有主条件——它无法像 `HasId` 那样给出候选偏移列表。

### 第九步：HasVector 看的是向量存在性

`check_payload` 对 `HasVector` 先按名字查 `vector_storages`，找不到就 false；找到就 `!is_deleted_vector(point_id)`，即该点在这条具名向量槽位上有未被删除的向量。估计侧 `condition_cardinality` 用 `available_vector_count()` 给出精确计数，并挂上 `PrimaryCondition::HasVector`。这条条件与 payload 完全无关，是"点多模态能力"层面的过滤。

### 第十步：有索引与无索引的两条落点

`check_field_condition` 先取字段值；值为空走 `check_empty`，有值时若传进来的 `field_indexes` 里该字段有索引，就对每个值依次问索引的 `special_check_condition`，任一索引给出结论就不再看其他索引，索引都没结论才回落到 `field_condition.check(p)` 实算；完全没有索引时直接对字段值做 `any(check)`。同一条 `Match` 条件，在有 MapIndex 的段上走倒排取候选，在无索引段上逐值比较，语义一致而成本不同。

## 一次操作里数据怎么变

### 一次混合条件的查询

请求带 `city==Berlin`（Field/Match）、`id in [1,5,9]`（HasId）、`is_empty: tags`（IsEmpty）：`check_filter` 拆四侧 → `HasId` 先把三个外部 id 解析成内部偏移并排序，形成精确候选 → `query_field` 给出偏移迭代器 → 每个候选用 `check_payload` 判 `city` 的 match 与 `tags` 的空值 → 都成立的点进入打分。点标识条件先把候选从全库收窄到三个点，另外两条条件只需在这三个点上验证。

### 一个点的字段从有值变成缺失

用户删除某点的 `tags` 字段：payload storage 里该键消失。下一次 `is_empty: tags` 查询读到的取值列表为空，`check_field_condition` 走 `check_empty` 返回 true，这个点进入结果；而 `city==Berlin` 这类 match 的 `check_empty` 返回 false，同一点被挡掉。字段缺失对空值条件是命中、对等值条件是不命中——这就是两条路径在同一触点上的分野。

### 一个点的数组里出现 null

`tags` 从 `["a"]` 变成 `["a", null]`：`is_null: tags` 的 `check_is_null` 对数组执行 `any(is_null)`，现在是 true；`is_empty: tags` 对数组看 `array.is_empty()`，仍然 false。也就是说"含 null 元素"既不改变"数组非空"，又让空值判定与 null 判定给出不同答案——数组的多值语义在这里体现得最直接。

### HasId 集合从小变大

集合从 3 个 id 涨到 2000 个：`From<AHashSet>` 在跨过 `HAS_ID_CONDITION_ARC_THRESHOLD=1000` 时把持有方式从直接集合切成 `Arc`，之后克隆过滤器只复制一个原子引用。候选解析仍按集合大小线性进行，集合越大越接近"枚举这些点而不是扫全库"——这也是 HasId 适合小集合、集合大到接近全集时反而不划算的边界。

### 一次嵌套过滤

查评论数组里有评分大于四的评论的点：`Nested.array_key()` 得到带 `[]` 的数组路径，`get_value` 把评论数组取出来，逐个元素筛出对象，每个对象递归跑 `rating > 4` 的子查询。只要有一个评论对象满足，点在嵌套条件上就算命中。子查询里若混进 `HasId`，它拿到 `None` id_tracker，恒不成立——这是源码里明确不支持的组合。

### 切片采样的一次查询

`Slice { total: 10, index: 3 }` 作为 must 条件：每个可见点按外部 id 算 SipHash 再取模，只有落在第 3 片的点通过。估计侧给出 `exp = 可用点数 / 10`，没有主条件，所以不能像 HasId 那样只枚举候选，仍要逐点算一次哈希。好处是结果稳定可复现，且 `total:20` 的同一 index 片会落在 `total:10` 对应片内部，便于逐级采样。

## 关键取舍

**顶层变体 vs 字段内选项。** `IsEmpty`/`IsNull` 既有顶层 `Condition` 变体，又能作为 `FieldCondition` 的布尔字段，两条写法落到同一个判定函数；代价是同一语义有两个表达入口，读者需要知道它们等价。换来的是 JSON 写法灵活，既能写 `{"is_empty": "field"}` 也能写 `{"key": "field", "is_empty": true}`。

**untagged 解析 vs 显式标签。** `Condition` 和 `Match` 都用 `serde(untagged)`，用户写起来直观，代价是变体字段必须互不重叠、且解析要按顺序试。这也是为什么八个 `Condition` 变体各自有独一无二的字段结构。

**集合成员走 id_tracker vs 走 payload。** `HasId` 查外部 id 映射而不是字段值，换来"按点标识精确定位候选"的能力；代价是它与"字段值等于这些 id"毫无关系，用户容易混淆。

**嵌套递归 vs 扁平路径。** `Nested` 允许对数组对象跑任意子查询，表达力强；代价是每层递归都要重新取 payload、重挑索引，且点标识与向量判定在嵌套里被禁掉，属于有意的收窄。

## 边界与常见误解

- **以为 `HasId` 里的数字是某字段的值。** 不是。它查的是点的外部 id（`id_tracker.external_id`），与 payload 字段无关；想按字段值找要用 `FieldCondition.match`。
- **以为 `IsEmpty` 和 `IsNull` 是一回事。** 不是。前者看字段缺失或数组为空，后者看值是 null 或数组含 null；数组 `[]` 对 `is_empty:true` 命中、对 `is_null:true` 不命中，数组 `[null]` 反过来。
- **以为字段缺失会让所有等值条件都不命中。** 大体对，但有例外：`values_count`、`is_empty: true`、`is_null: false` 在 `check_empty` 里会命中缺失字段，普通 match 才返回 false。
- **以为嵌套子查询里也能用 `HasId` 和 `HasVector`。** 不能。递归时传的是 `None` id_tracker 与空向量映射，源码注释明确说这两类检查不支持。
- **以为 `Match` 会把字符串数字互转。** 不会。`Value` 分支只在同类型间比较，数字走 `as_i64`，类型不符直接 false。
- **以为 `Substring` 有索引加速。** 没有。它的注释指出没有键序边界可利用，只能看遍字段的每个不同值。
- **以为大 `HasId` 集合克隆很贵。** 超过 `HAS_ID_CONDITION_ARC_THRESHOLD=1000` 后 `MaybeArc` 把它包成 `Arc`，克隆只增引用计数；小于阈值才直接持有集合，这正是按"克隆频率高"的使用模式做的优化。
- **以为 `Slice` 能给出候选点列表。** 不能。它的估计没有主条件，只能逐点算哈希判定；`HasId` 才有 `PrimaryCondition::Ids` 候选，两者在"能不能只枚举候选"这一点上根本不同。
- **以为 `Slice` 的片在不同条件下互相独立。** 不。哈希无盐且固定，`total:4` 的第 0 片是 `total:2` 第 0 片的子集，这种相关性让小样本能被包含在大样本里，是刻意保留的采样性质。
- **以为一条 `FieldCondition` 里能填多个判定。** 语法能填，但 `ValueChecker::check_match` 把它们按"或"依次试，任一命中即为真；实际使用应只填一个判定字段，否则语义从"与"意外变成"或"。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/types.rs` | `Condition` / `FieldCondition` / `Match` | 条件总入口、字段条件与八种匹配成员 |
| `lib/segment/src/types.rs` | `HasIdCondition` / `HAS_ID_CONDITION_ARC_THRESHOLD` | 点标识集合与大集合 Arc 阈值 |
| `lib/segment/src/types.rs` | `IsEmptyCondition` / `IsNullCondition` / `NestedCondition` | 空值、null 与嵌套条件结构 |
| `lib/segment/src/types.rs` | `Slice` / `slice_point_id_hash` / `HasVectorCondition` | 确定性切片、零密钥哈希与向量存在条件 |
| `lib/segment/src/payload_storage/query_checker.rs` | `check_payload` / `check_filter` | 逐点分派与四侧逻辑收口 |
| `lib/segment/src/payload_storage/query_checker.rs` | `check_field_condition` / `check_is_empty_condition` / `check_is_null_condition` / `select_nested_indexes` | 字段取值、空值判定与嵌套路径前缀 |
| `lib/segment/src/payload_storage/condition_checker.rs` | `ValueChecker` / `check_is_empty` / `check_is_null` | 值级比较与空值/null 的类型分支 |
| `lib/segment/src/index/struct_payload_index/read_view/filtering.rs` | `condition_cardinality` / `query_field` / `estimate_field_condition` | 条件估计、候选解析与字段索引估算 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`types.rs`、`query_checker.rs`、`condition_checker.rs`、`filtering.rs` 的直接出处。
- [Qdrant 过滤文档](https://qdrant.tech/documentation/concepts/filtering/)：Match、HasId、IsEmpty、IsNull、Nested 各条件的用户侧写法说明。

## 与主核 / AI 的关系

主核（`engine/db/`）若要给 agent 的属性检索提供过滤，这一页给出四条可迁移经验。

1. **条件要分层建模。** 把"字段的值"与"点自身的属性"分成不同变体，比塞进一个大结构更清晰，也让各自选择不同的加速路径。
2. **缺失值语义要显式。** `is_empty` 与 `is_null` 分开、布尔参数可反写，把"没有值"这件事表达得足够细，避免用 `null` 一个概念糊过去。
3. **大集合用共享持有。** `HasIdCondition` 的 Arc 阈值是"过滤被频繁克隆"这一使用模式的直接优化，任何会被大量复制的条件对象都该考虑这事。
4. **嵌套要收敛能力。** 递归子查询里禁掉点标识与向量判定，用能力收窄换实现简单；设计嵌套过滤时先想清楚哪些条件在下层仍有意义。

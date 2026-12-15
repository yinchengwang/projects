---
project: qdrant
feature: nested-subobject-filter
title: 嵌套过滤：Nested 子对象条件
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/types.rs
    symbols: [Nested, NestedCondition, array_key, raw_key, filter]
  - path: lib/segment/src/payload_storage/query_checker.rs
    symbols: [check_payload, select_nested_indexes, check_filter]
  - path: lib/segment/src/index/struct_payload_index/read_view/nested.rs
    symbols: [NestedElementChecker, nested_element_checker, element_filter, element_conditions, element_field_checker]
  - path: lib/segment/src/index/field_index/nested_index/mod.rs
    symbols: [NestedFieldIndex, NestedInnerIndex, NestedConditionChecker, filter, to_points_estimation, add_point]
  - path: lib/segment/src/index/field_index/nested_index/element_map/mod.rs
    symbols: [ElementMapRead, ElementMap, ElementOffsetType, point_elements, element_point, element_position]
  - path: lib/segment/src/index/field_index/nested_index/element_condition_checker.rs
    symbols: [ElementConditionChecker, with_input_map, own_map]
---

# 嵌套过滤：Nested 子对象条件

## 先讲个场景

一个商品集合里每条点代表一件商品，payload 里带一个 `offers` 数组，每个元素是一个子对象，写着 `{price, seller, currency}`。用户想找"有任意一个报价低于 100 元而且卖家已认证"的商品。这里的关键在于：条件是对子对象数组里的**某一个元素**成立的，而不是对点本身成立。商品 A 可能有三个报价，前两个又贵又没认证，第三个便宜且认证——它应该命中。如果把 `offers[].price` 当成一个普通的多值字段查"有任何一个价格低于 100"，再把 `offers[].seller` 当另一个多值字段查"有任何一个认证卖家"，两条件的命中可能落在**不同的报价元素**上，结果就错了。

qdrant 的 `Nested` 条件正是为避免这种错配而生：它把子对象数组当作一组"虚拟点"，子条件在每个子对象上独立求值，只要**同一个子对象**满足全部子条件，中心点就算命中。更进一步，如果 `offers[].price` 和 `offers[].seller` 都建了按元素索引（per-element index），整个判定可以完全在索引上做——连 payload 都不用读。`NestedFieldIndex` 就是这种"按数组元素建索引、对外仍表现为点索引"的包装层。理解这一页，要抓住两件事：一是"子对象借中心点的行号寄生、用元素偏移各自求值"，二是"任一子对象命中即放行中心点"的局部匹配语义。

<figure class="wiki-viz" data-viz="qdrant-nested-element-pointer-graph" data-kind="graph-relate" data-title="中心点到子对象虚拟点的指向关系图"></figure>

## 一句话职责

`Nested` 条件（`NestedCondition { nested: Nested { key, filter } }`）把子对象数组当虚拟点查：`array_key()` 给 key 补上 `[]`，逐元素跑子 `filter`，任一元素满足即中心点命中；当子条件的每个字段都有 per-element 索引时，`NestedElementChecker` 只用索引就能回答，否则回退到逐元素读 payload。

## 机制是什么

### 它解决什么

**第一，把"同一个子对象满足多个条件"变成可表达的语义。** `Nested { key, filter }` 的 `key` 指向子对象数组（如 `offers`），`filter` 是对数组每个元素求值的子过滤。`NestedCondition::array_key()` 会在 key 没有 `[]` 时补上，转成 `offers[]` 这种数组路径。这样表达的是：存在一个元素，它满足 `filter` 的全部条件——而不是"各字段分别有某个元素满足"。源码 doc 明确写了 "a point matches if any of its elements does"。

**第二，给数组元素建独立索引，又不新开点表。** `NestedFieldIndex` 包装一个普通字段索引 `inner` 和一份 `element_map`。`inner` 按**元素偏移**（`ElementOffsetType = u32`）存值，而不是按点行号；`element_map` 维护"点 → 它的元素偏移列表"以及反向的"元素偏移 → 所属点"。对外，`NestedFieldIndex` 仍然是 `PayloadFieldIndexRead`：读方法把元素偏移翻译成点行号，结果跟扁平索引一致。所以子对象不需要各自成为真正的点，只是借中心点的行号寄生在索引里。

**第三，双路径回答：索引快路径与 payload 回退。** `StructPayloadIndexReadView::nested_element_checker` 尝试把子过滤的每个条件都转成 per-element 索引上的 checker（`element_filter`/`element_conditions`）；只要有一个条件转不了（比如更深一层嵌套、或字段没建索引）就返回 `None`，调用方回退到 `query_checker::check_payload` 的逐元素 payload 校验。快路径里所有 checker 共享同一份 `input_map` 的元素偏移，通过 `ElementConditionChecker::with_input_map` 把输入偏移翻译成各自索引的偏移，从而能在同一个 `OptimizedFilter` 里合取。

### 它不解决什么

- **不支持对嵌套字段做 HasId / HasVector 检查。** `query_checker::check_payload` 处理 `Condition::Nested` 分支时，递归调用的 `id_tracker` 传 `None`、`vector_storages` 传空 map——源码注释写明 "HasId check in nested fields is not supported"、"HasVector check in nested fields is not supported"。
- **不支持任意深度的嵌套。** `element_conditions` 遇到 `Condition::Nested(_)` 直接返回 `None`，即 per-element 索引只对一层数组生效；更深一层必须回退到 payload 校验。
- **不把子对象变成真正的点。** 子对象没有独立的 point id、向量或版本戳；它们只有索引内的元素偏移，归属由 `element_map` 决定。
- **不保证父条件与子条件同元素时都能走快路径。** `values_count` 条件在 `element_field_checker` 里被显式拒绝（"No index counts values"），因为索引无法回答"哪些元素没有值"。
- **不新开一张点表或 payload 存储。** 嵌套索引只增加一份元素映射与按元素的字段索引，payload 本体仍是中心点那一份 JSON。

### 上下游是谁

- **条件类型**：`types.rs` 定义 `Nested`、`NestedCondition` 及 `array_key()`/`raw_key()`/`filter()`；`Condition::Nested` 是 `Condition` 枚举的一个变体。
- **payload 回退路径**：`payload_storage/query_checker.rs` 的 `check_payload` 对 `Condition::Nested` 逐元素递归；`select_nested_indexes` 按 `nested_path` 前缀挑选字段索引。
- **索引快路径**：`struct_payload_index/read_view/nested.rs` 的 `nested_element_checker`/`element_filter`/`element_conditions`/`element_field_checker` 把子过滤转成元素偏移上的 `OptimizedFilter`。
- **元素级索引**：`index/field_index/nested_index/mod.rs` 的 `NestedFieldIndex` 是包装层，`NestedConditionChecker` 实现"任一元素命中即可"。
- **映射层**：`nested_index/element_map/mod.rs` 的 `ElementMapRead`/`ElementMap` 管理点 ↔ 元素偏移双向映射；`element_condition_checker.rs` 的 `ElementConditionChecker` 负责跨索引偏移翻译。

<figure class="wiki-viz" data-viz="qdrant-nested-element-collection-state" data-kind="collection-state" data-title="某中心点下子对象此刻集合的状态图景"></figure>

## 数据结构长什么样

### Nested 与 NestedCondition

`Nested` 只有两个字段：`key: PayloadKeyType` 指向子对象数组，`filter: Filter` 是对每个元素求值的子过滤，二者都带 `#[validate(nested)]`。`NestedCondition` 是包了一层 `Nested` 的容器——源码注释说这是为绕开 untagged enum 的限制。它提供四个方法：`raw_key()` 返回原始 key；`array_key()` 调 `raw_key().array_key()`，在 key 没有 `[]` 时补上，让 `offers` 和 `offers[]` 等价；`filter()` 返回内部子过滤；`new()` 是构造器。用户侧写 `{"nested": {"key": "offers", "filter": {...}}}` 就会反序列化成这个结构。

### ElementOffsetType 与 ElementMap

`ElementOffsetType = u32` 是一个元素在**某个索引内部**的偏移。源码特别强调：元素偏移只属于它自己的索引，同一数组的不同索引可能按不同顺序布局；能跨索引稳定标识一个元素的是"(点行号, 在数组中的位置)"这对坐标。`ElementMapRead` trait 定义必需的读方法：`point_elements(point)` 返回该点元素偏移的有序列表；`element_point(element)` 反查所属点；`points_upper_bound`/`elements_count`/`max_elements_per_point` 给估计提供上界；`indexed_points()` 给不可变映射返回建索引时的点上界。默认方法 `element_position(element)` 用 `element_point` 加 `point_elements` 里的位置算出坐标，`element_at(point, position)` 则从坐标反查偏移。

`ElementMap` 枚举有两个变体：`Mutable(MutableElementMap)` 允许点增删元素，`Immutable(ImmutableElementMap)` 在建索引时固定元素区间。不可变映射把点映射到连续区间 `{start, len}`，可变映射存任意偏移列表。`ElementMapBuilder::add(point, count)` 在建索引期顺序分配偏移，`NO_POINT = PointOffsetType::MAX` 用作"无主"哨兵。元素映射与内层索引分别落盘，`storage_dir` 在索引目录名后加 `-elements` 后缀。

### NestedFieldIndex：包着 inner 的点级外观

`NestedFieldIndex<I, M>` 持有四个字段：`array_key`（如 `offers[]`）、`relative_path`（如 `price`，从数组 key 剥出来的相对路径）、`element_map: M`、`inner: I`（按元素偏移存的字段索引），外加 `indexed_points` 计数。`new()` 用 `field.strip_prefix(&array_key)` 算相对路径——字段必须落在数组元素内部，否则报错。`inner` 可以是任意 `NestedInnerIndex`（数值、布尔、全文等），`NestedFieldIndex` 只要求它能给出数值视图、facet 视图与完整索引类型。

对外，`filter` 把内层按元素偏移的结果经过 `element_map.element_point` 翻译成点行号，并用 `BitVec` 去重（同一元素的多个命中可能归属同一点）；`estimate_cardinality` 通过 `to_points_estimation` 把"命中的元素数"折算成"命中的点数"，用到 `max_elements_per_point` 和 `estimate_multi_value_selection_cardinality`；`condition_checker` 把内层 checker 包进 `NestedConditionChecker`——它 `check(point)` 时遍历该点所有元素，任一元素的内层 checker 为真就返回真。

### 两条查询路径的分工

payload 回退路径 `check_payload` 在 `Condition::Nested(nested)` 分支里：取 `nested.array_key()`，用 `select_nested_indexes` 按路径前缀挑字段索引，然后从 payload 里 `get_value(&nested_path)` 取出数组，过滤出 object 元素，对每个元素递归调 `check_payload`（子调用不传 id_tracker 与向量存储），`any` 聚合。快路径 `nested_element_checker` 则完全不读 payload：把子过滤转成元素偏移上的 `OptimizedFilter`，由 `NestedElementChecker.check(point)` 遍历 `input_map.point_elements(point)` 逐元素判定。两条路径的语义一致——都是"任一元素满足"，只是代价不同。

<figure class="wiki-viz" data-viz="qdrant-nested-one-vs-all-element-diff" data-kind="state-diff" data-title="子条件命中单个与全部子对象时中心选入差异"></figure>

## 怎么实现的

### 第一步：确定数组路径与相对路径

`NestedCondition::array_key()` 用 `raw_key().array_key()` 保证 key 带 `[]`。`NestedFieldIndex` 建索引时，`field.strip_prefix(&array_key)` 得到 `relative_path`——例如字段 `offers[].price`、数组 key `offers[]`，相对路径就是 `price`。写入时对每个子对象用 `relative_path.value_get(object)` 取出实际值；查询时 `element_field_checker` 用 `array_key.extend(key)` 拼回完整路径 `offers[].price`，据此找到 `field_indexes` 里的索引。

### 第二步：建索引时分配元素偏移

`NestedFieldIndexBuilder::add_point(point, values)` 先 `nested_elements(values)` 过滤出数组里的 object 元素（非对象值被跳过，与过滤时的枚举方式一致），再用 `ElementMapBuilder::add(point, elements.len())` 给这个点分配一段连续偏移。然后对每个元素调 `relative_path.value_get(object)` 取值、交给 `inner.add_point(element, &values)` 按元素偏移写值。若这个点有任何元素带值，`indexed_points` 加一。`finalize()` 时创建 `ElementMap` 并调 `NestedFieldIndex::new` 组装。

### 第三步：写入时的增量维护

可变索引 `NestedFieldIndex::add_point` 先 `element_map.assign(point, elements.len())` 拿到本次更新前后该点的元素偏移 `ElementUpdate { old, new }`。`old` 里被丢掉的偏移（`dropped()`）用 `inner.remove_point` 清掉；`new` 里每个偏移用 `inner.add_point(element, &values)` 写入新值或 `remove_point` 清空。最后用 `has_values(old)` 与 `has_values(new)` 的前后对比增量维护 `indexed_points`。`remove_point(point)` 则清空该点所有元素的索引值、把元素数置零。这套增量更新保证元素偏移与索引内容始终对齐。

### 第四步：快路径的条件转换

`nested_element_checker` 先取 `nested.array_key()`，调 `element_filter(&array_key, nested.filter(), &mut input_map)`。`element_filter` 对 `should`/`min_should`/`must`/`must_not` 四侧逐一调 `element_conditions` 转换——任一条件转不了就返回 `None`。`element_conditions` 把 `FieldCondition`、`IsEmpty`、`IsNull`、`Filter`（递归）转成 checker；`HasId`/`HasVector`/`Slice`/`CustomIdChecker`/`ResolvedPoints` 转成 `MATCH_NONE` 常量 checker（因为子对象没有 id 和向量可查）；`Condition::Nested`（更深嵌套）返回 `None` 触发回退。每个可转条件经 `element_field_checker` 找到索引，再把 checker 的第一个索引映射设为 `input_map`（共享偏移基准）。

### 第五步：跨索引的偏移翻译

每个 per-element 索引有自己的偏移布局，所以 `ElementConditionChecker` 在 `check(input_element)` 时：若 `input_map` 与 `own_map` 是同一份映射就直接查；否则先用 `element_position(input_element)` 把输入偏移翻译成"(点, 位置)"，再用 `own_map.element_at(point, position)` 翻成本索引的偏移，最后才调内层 checker。这保证多个字段条件虽然来自不同索引，却都作用在**同一个子对象**上——这正是 Nested 语义的核心。

### 第六步：flusher 的顺序约束

`NestedFieldIndex::flusher` 先刷 `inner` 再刷 `element_map`——源码注释解释：若先刷映射，就会出现"索引知道某个元素偏移、但映射还解析不到它"的窗口，那个偏移永远无法被归属到点。顺序在这里是正确性约束，不是性能偏好。`wipe` 则同时清掉内层索引与元素映射。

### 第七步：估计的元素到点折算

`to_points_estimation` 把内层对元素的估计折算成对点的估计。`max` 被 `points`（`indexed_points.min(elements)`）夹住，`min` 用 `div_ceil(map.max_elements_per_point())` 折算——一个点最多有 N 个元素，所以命中 M 个元素至少涉及 `ceil(M/N)` 个点。`exp` 用 `estimate_multi_value_selection_cardinality(points, elements, exp.min(elements))` 按"元素随机分布到点"的假设折算。所有结果再 `clamp(min, max)` 保证区间合法。

## 一次操作里数据怎么变

### 一条 Nested 查询从入口到结果的完整链路

把一次嵌套过滤放进全生命周期里看，才能理解各层怎么接力。建索引阶段，字段 `offers[].price` 声明为嵌套索引后，建造器为它开一个内层数值索引和一份元素映射：`ElementMapBuilder` 按点递增顺序给每个中心点的每个子对象分配连续偏移，`inner.add_point(element, [price])` 把价格写到偏移上，`indexed_points` 记录有多少中心点至少有一个带值的子对象。`finalize()` 时元素映射落盘到索引目录旁加 `-elements` 后缀的目录，内层索引与映射分别成为只读形态。查询阶段，请求带着 `Condition::Nested` 进来：读视图先试着走快路径——`nested_element_checker` 把子过滤的每个条件换成元素偏移上的 checker；若全部可换，`NestedElementChecker` 对每个候选中心点遍历它的元素偏移，用共享 `input_map` 的 `OptimizedFilter` 判定；任一元素通过即该点入选。若子过滤含更深嵌套、字段无索引或带 `values_count`，快路径返回 `None`，落到 `check_payload` 逐元素读 payload。写入阶段，点被修改时 `element_map.assign` 算出新旧偏移差，旧偏移清值、新偏移写值，元素映射与内层索引按"先索引后映射"顺序刷盘。下面按具体动作拆开。

### 写入一个带子对象数组的点

用户 upsert 一条 `{offers: [{price:80, seller:"A"}, {price:150, seller:"B"}]}` → 数组 key `offers[]` 下抽两个 object 元素 → `ElementMapBuilder` 给点分配偏移 0、1 → `inner.add_point(0, [80])`、`inner.add_point(1, [150])` 按元素写值 → `indexed_points` 加一 → 刷盘时先刷 inner 再刷元素映射。若用 `NestedFieldIndex::add_point` 的增量路径，`assign` 会返回新旧偏移，旧偏移先清、新偏移再写。

### 一个 Nested 查询的执行（快路径）

请求 `nested:{ key:"offers", filter:{ must:[ {key:"price", range:{lt:100}}, {key:"seller", match:{value:"A"}} ] } }` → `nested_element_checker` 把两个字段条件分别转成 `price` 索引与 `seller` 索引上的 checker，共享 `input_map` → `NestedElementChecker.check(point)` 遍历该点的元素偏移，对每个偏移用 `OptimizedFilter` 判"同元素既便宜又是 A 卖家" → 任一元素通过就返回真 → 中心点入选。payload 一次都不读。

### 一个 Nested 查询的执行（回退路径）

如果子条件里有更深的 `Nested`，或某个字段没建索引 → `element_filter` 返回 `None` → 走 `check_payload`：`get_value("offers[]")` 取出数组 → 过滤出 object → 对每个元素递归跑 `check_payload`（不传 id_tracker 与向量存储）→ `any` 聚合。语义仍是"任一元素满足"，代价是读 payload、逐元素解析。

### 修改一个点的子对象数组

用户把点从两个报价改成三个 → `element_map.assign` 返回旧偏移 `[0,1]`、新偏移 `[2,3,4]`（可变映射会重新分配）→ `dropped()` 给出被丢弃的旧偏移，`inner.remove_point` 清空它们 → 新偏移逐个 `inner.add_point` 写入新值 → `indexed_points` 按前后是否有值决定是否增减。元素偏移变了，但"(点, 位置)"这组坐标保持稳定，跨索引的条件合取仍成立。

### 不同的子条件命中不同元素

商品有两个报价：`{price:50, seller:"B"}` 与 `{price:200, seller:"A"}`。查"price<100 且 seller=A"时，便宜的是第二个元素、认证的是第一个元素——没有**同一个**元素同时满足，中心点不命中。`ElementConditionChecker` 把两个条件都翻译到同一元素的偏移上再合取，正是为了避免把不同元素的命中错误合并。这就是 Nested 比"两个独立多值字段过滤"更严格的地方。

## 关键取舍

**per-element 索引 vs 扁平多值索引。** 扁平索引把 `offers[].price` 与 `offers[].seller` 各存一份多值集合，查两个条件时无法保证落在同一元素；per-element 索引按元素偏移存值，条件合取天然对齐到同一子对象。代价是多了元素映射层与跨索引偏移翻译。

**快路径 vs payload 回退。** 子条件全都可转（字段有索引、无更深嵌套、无 `values_count`）时走索引快路径，不读 payload；任何一环转不了就整体回退到逐元素校验。明确的能力边界让"能快就快、不能快就不猜"成为硬规则。

**元素偏移 vs (点, 位置) 坐标。** 偏移是索引内部的高效句柄，但不跨索引稳定；"(点, 位置)"跨索引稳定但要经 `point_elements` 查找。`ElementConditionChecker` 每次跨索引判定都做一次"偏移 → 坐标 → 偏移"的翻译，用一次查找换条件对齐的正确性。

**任一命中即放行 vs 全部命中才放行。** Nested 取 `any` 语义：一个子对象满足即选中中心点。这比等值过滤宽松，但正是"找有某个报价满足条件的商品"这个需求的准确表达。

## 边界与常见误解

- **以为 Nested 条件是对点本身求值。** 不是。它是逐子对象元素求值，任一元素满足即中心点入选；子对象只是借中心点行号寄生的虚拟点。
- **以为两个字段分别命中不同元素也能让点入选。** 不能。`ElementConditionChecker` 把条件都翻译到同一元素偏移上合取，跨元素的命中不算——这正是 Nested 与两个独立多值字段过滤的区别。
- **以为嵌套字段支持 HasId / HasVector。** 不支持。`check_payload` 的 Nested 分支传 `None` 与空 map，源码注释明确这两个检查在嵌套字段里不生效。
- **以为可以任意深度嵌套。** 不能。`element_conditions` 遇到 `Condition::Nested(_)` 返回 `None`，快路径不支持更深一层，只能回退 payload 校验。
- **以为 `offers` 和 `offers[]` 是不同字段。** 不是。`NestedCondition::array_key()` 自动补 `[]`，两种写法指向同一数组路径。
- **以为建了 per-element 索引就能回答 `values_count`。** 不能。`element_field_checker` 显式拒绝 `values_count`，因为索引不记录"没有值"的元素。
- **以为元素偏移能跨索引直接比较。** 不能。每个索引独立布局偏移，必须经 `element_position`/`element_at` 走"(点, 位置)"坐标翻译。
- **以为刷盘顺序无所谓。** 不是。`flusher` 必须先刷 inner 再刷 element_map，否则会出现索引认识、映射却不认识的孤儿偏移。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/types.rs` | `Nested` / `NestedCondition` / `array_key` | 条件类型、数组路径补全与子过滤 |
| `lib/segment/src/payload_storage/query_checker.rs` | `check_payload` / `select_nested_indexes` | payload 回退路径与嵌套索引挑选 |
| `lib/segment/src/index/struct_payload_index/read_view/nested.rs` | `NestedElementChecker` / `nested_element_checker` / `element_filter` / `element_conditions` | 索引快路径的条件转换与逐元素判定 |
| `lib/segment/src/index/field_index/nested_index/mod.rs` | `NestedFieldIndex` / `NestedConditionChecker` / `filter` / `to_points_estimation` | 元素级索引包装、点级外观与估计折算 |
| `lib/segment/src/index/field_index/nested_index/element_map/mod.rs` | `ElementMapRead` / `ElementMap` / `ElementOffsetType` / `point_elements` | 点 ↔ 元素偏移双向映射与稳定坐标 |
| `lib/segment/src/index/field_index/nested_index/element_condition_checker.rs` | `ElementConditionChecker` / `with_input_map` | 跨索引偏移翻译与条件对齐 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`nested_index/`、`read_view/nested.rs` 与 `query_checker.rs` 的直接出处。
- [Qdrant 嵌套过滤文档](https://qdrant.tech/documentation/concepts/filtering/#nested-filter)：Nested 条件的用户侧写法与语义说明。
- [嵌套对象过滤设计](https://www.elastic.co/guide/en/elasticsearch/reference/current/nested.html)：per-element 索引避免跨元素错配的背景对照。

## 与主核 / AI 的关系

主核（`engine/db/`）若要给 agent 的结构化元数据（如多组报价、多条属性）提供嵌套过滤，这一页给出四条可迁移经验。

1. **条件要落在同一子对象上。** 多字段子条件必须翻译到同一元素的偏移再合取，否则"便宜"和"认证"落在不同元素会给出错误结果——这是 Nested 语义不可退让的核心。
2. **能走索引就别读 payload。** 只要子条件全被 per-element 索引覆盖就走快路径，任一环缺失就明确回退，能力边界写进代码，不在快路径里猜答案。
3. **稳定坐标 + 局部句柄并用。** 跨索引用"(点, 位置)"稳定坐标对齐，索引内部用元素偏移高效存取，两者间的翻译层是正确性的关键接缝。
4. **刷盘顺序是正确性约束。** 先刷内层索引再刷元素映射，避免出现"索引认识、映射不认识"的孤儿元素——顺序不能只按性能随意调整。

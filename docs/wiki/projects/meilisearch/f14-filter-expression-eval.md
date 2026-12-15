---
project: meilisearch
feature: filter-expression-eval
title: 过滤表达式的解析与求值：两棵树、三次剪枝与位图集合运算
page_type: feature
schema_version: 2
refs:
  - path: crates/filter-parser/src/lib.rs
    symbols: [parse_filter, FilterCondition, Token, fids, token_at_depth, MAX_FILTER_DEPTH]
  - path: crates/milli/src/search/facet/filter/parser.rs
    symbols: [Filter, from_json, parse_filter_array, from_array, from_str, use_contains_operator, use_vector_filter]
  - path: crates/milli/src/search/facet/filter/index_filter.rs
    symbols: [IndexFilter, from_filter, evaluate, inner_evaluate, evaluate_operator, explore_facet_levels, generate_filter_error]
  - path: crates/milli/src/search/facet/filter/value_bounds.rs
    symbols: [ValueBounds, evaluate_equal, to_str_bounds]
  - path: crates/milli/src/filterable_attributes_rules.rs
    symbols: [matching_features, filtered_matching_patterns, FilterableAttributesFeatures, is_filterable, is_filterable_comparison]
  - path: crates/index-scheduler/src/filter.rs
    symbols: [parse_filter, parse_filter_array, check_filter_experimental_features]
---

# 过滤表达式的解析与求值：两棵树、三次剪枝与位图集合运算

## 先讲个场景

用户在电商站点的搜索框里输入「无线耳机」，再勾选「品牌等于 Sony」「价格在 200 到 800 之间」「评分不低于 4」，最后加上一句「排除翻新」。这四项意图到了服务端不是一个查询，而是一段过滤字符串：`brand = "Sony" AND price 200 TO 800 AND rating >= 4 AND NOT tags = "refurbished"`。引擎要做的第一件事不是去翻倒排表，而是把这段字符流拆成一棵有优先级的条件树——`AND` 的优先级高于 `OR`，括号可以改变结合顺序，`NOT` 只作用于紧跟的那一项。拆完之后，树里的字段名还是字符串 token、值还带着原文片段，还不能直接查库；于是引擎把它翻译成第二棵同构的 `IndexFilterCondition` 树（把外键过滤这类节点交给回调展开成本引擎能求值的形态），再逐节点求值：此时字段名经 `fields_ids_map` 查出字段号、值经 `ValueBounds` 归一化成字符串边界或浮点数边界，再去查分面库得到文档位图，最后用集合的交、并、差把各节点结果合成一个候选集。这个候选集与文本查询得到的候选集求交，才是真正进入排序的文档。理解这条链的关键，是看清它刻意维持了两棵形态不同的树，以及三处让计算提前收手的剪枝：字段不可过滤的整树拒绝、算子不被该字段允许的局部拒绝、以及 AND 分支里位图变空就停。

## 一句话职责

把用户写的过滤串解析成 `FilterCondition` 文本树，翻译成字段号层的 `IndexFilter`，校验字段与算子的可过滤性后逐节点求值成 `RoaringBitmap`，再用交并差合成候选文档集合。

## 机制是什么

### 两棵树，两个世界

过滤链路刻意分成两个阶段。第一阶段产出的 `FilterCondition` 活在「文本世界」：它的 `Token` 持有原始字段名字符串、值字符串以及这些片段在原串里的位置区间，目的是把输入解析成一棵结构正确的树，并在报错时指回原串的具体片段。第二阶段产出的 `IndexFilterCondition` 活在「字段号世界」：字段已被解析成字段号加可选的路径后缀，值已被归一化，节点变体也更贴近存储层的读法。两棵树的节点种类大体对应——`Not`、`Condition`、`In`、`Or`、`And` 两边都有，再加地理半径、地理包围盒、地理多边形、向量存在这几类特殊节点。分开的好处是：解析阶段不必认识索引配置，求值阶段不必再碰字符串文法；坏语法在入口就被挡住，坏配置在求值时才被挡住，两者的错误码与错误文案各自独立。

### 两个同名不同值的深度上限

源码里有两个 `MAX_FILTER_DEPTH`，数值并不相同。`crates/filter-parser/src/lib.rs` 里是 150，管的是解析期递归下降的括号层数；`crates/milli/src/search/facet/filter/mod.rs` 里是 2000，管的是求值期遍历条件树字段的深度（`fids` 与 `token_at_depth`）。同名不同值不是笔误：解析器用较小的上限挡住构造期的栈爆炸，求值侧用较大的上限覆盖 AND 数组被摊平后的树宽。`Filter::from_str` 与 `Filter::from_array` 在构造完条件树后都会调 `token_at_depth(MAX_FILTER_DEPTH)` 复查一次，超限就返回 `FilterError::TooDeep`。

### 求值是一次自顶向下的集合归约

`IndexFilter::evaluate` 先把索引的过滤字段规则读出来一次，然后对整棵树扫一遍字段，发现任一字段不匹配任何可过滤规则就立即返回 `AttributeNotFilterable`。通过后才进入 `inner_evaluate`：每个叶子节点按算子查 facet 库拿到一个位图，内部的 `And`、`Or`、`Not` 节点把子位图做交、并、差。关键优化是 `universe_hint`——父节点把当前候选位图传给子节点，子节点只在候选范围内查库；AND 分支还会在位图变空时直接返回，不再计算后续子条件。

<figure class="wiki-viz" data-viz="meilisearch-filter-expression-eval-tree" data-kind="tree-ops" data-title="过滤串解析成 FilterCondition 条件树的节点形状与优先级"></figure>

## 数据结构长什么样

### FilterCondition：文本树的六种主要节点

`FilterCondition` 是 `filter-parser`  crate 定义的枚举，主要变体有：`Not(Box<Self>)` 表示逻辑取反；`Condition { fid, op }` 表示「某字段满足某算子」，`op` 又细分大于、大于等于、小于、小于等于、等于、不等于、`IS NULL`、`IS EMPTY`、`EXISTS`、`BETWEEN`、`CONTAINS`、`STARTS WITH` 等；`In { fid, els }` 表示字段取值落在集合里；`Or(Vec<Self>)` 与 `And(Vec<Self>)` 是可变长的逻辑组合；此外还有 `GeoLowerThan`、`GeoBoundingBox`、`GeoPolygon`、`VectorExists` 与 `Foreign`。每个 `Token` 还带一个 `OwnedSpan`，持有原串的共享指针与片段区间，这样错误能精确指回「第几个字符开始写错了」。

### Filter 与 IndexFilter：两层门面

`Filter` 是文本层的门面结构，内部只包一个 `condition: FilterCondition`。它提供三种构造入口：`from_json` 接 JSON 值，字符串走 `from_str`，数组走 `parse_filter_array`；`from_array` 接已经分好组的字符串迭代器；`from_str` 接单条表达式。`IndexFilter` 是字段号层的门面，内部包一个 `IndexFilterCondition`，提供 `from_filter` 完成翻译、`evaluate` 完成求值，以及 `BitAnd`/`BitOr` 运算符重载，方便把外部过滤与内部过滤合成一棵树。两个门面都刻意只暴露少量方法，把节点细节藏在枚举里。

### 数组语义：外层 AND、内层 OR

JSON 数组形式的过滤有一个容易记错的语义。`parse_filter_array` 遍历数组：元素是字符串就作为 AND 的一项；元素是数组则先把它内部的字符串组成 OR 的一组。也就是说 `["brand = Sony", ["rating >= 4", "rating >= 5"]]` 等价于 `brand = Sony AND (rating >= 4 OR rating >= 5)`。`from_array` 在组装时做了两处规约：OR 组里只剩一个条件就不包 `Or` 节点，整个 AND 里只剩一个条件就不包 `And` 节点——这让「只有一个条件」的常见情形不产生多余的树层。

### IndexFilterCondition：字段号世界的节点

翻译后的节点里，字段名仍是 `Token`，字段号要到求值时才由 `fields_ids_map` 查出；`Condition { fid, op }` 与 `In { fid, els }` 是最常用的两类；`Not` 包一个子节点；`Or`/`And` 包子节点数组；`GeoLowerThan { point, radius, resolution }` 把半径与可选精度分开存；`GeoBoundingBox` 存右上与左下两个点；`GeoPolygon` 存点序列；`VectorExists` 存嵌入器名与向量子过滤类型。`IndexFilter::from_filter` 接受一个 `on_foreign_filter` 回调来处理它自身不认识的外键条件——把「翻译不认识的节点」变成显式的扩展点，而不是静默丢弃。

### 分面索引键：求值的落点

求值真正读的是两类分面库：`facet_id_string_docids` 与 `facet_id_f64_docids`。它们的键是 `FacetGroupKey { field_id, level, left_bound }`，值是 `FacetGroupValue { bitmap }`。字符串比较用归一化后的字符串做边界，数值比较用有限浮点数做边界，`explore_facet_levels` 负责在分层键上逐层扫描。相等查询走 `evaluate_equal`：它分别取 level 为 0 的字符串键与数值键，把两个位图求并。包含查询走 `Finder::new` 在字符串键上做子串匹配，再把命中的位图 `union` 起来。

### 可过滤规则：一位一组开关

`FilterableAttributesFeatures` 把一个字段允许的过滤能力拆成若干独立开关：`is_filterable`、`is_filterable_equality`、`is_filterable_comparison`、`is_filterable_empty`、`is_filterable_null`、`is_filterable_exists`。`matching_features` 拿字段名去匹配 `filterable_attributes_rules` 列表，返回第一条命中的规则及其开关集合；`filtered_matching_patterns` 则在报错时列出「哪些模式是可过滤的」，让用户知道该改设置而不是改查询。这套结构让「字段能否比较」「能否判空」这类细粒度授权成为可能，而不是只有一个全局的可过滤布尔值。

<figure class="wiki-viz" data-viz="meilisearch-filter-expression-eval-machine" data-kind="step-machine" data-title="inner_evaluate 逐节点求位图并在 AND 分支短路的推进步骤"></figure>

## 怎么实现的

### 入口两道关：JSON 形态与实验特性

过滤串进入引擎前先过两道关。第一道在 `crates/index-scheduler/src/filter.rs` 的 `parse_filter`：它看 JSON 值的形态，字符串交给 `Filter::from_str`，数组交给 `parse_filter_array`，其他类型直接构造 `InvalidFilterExpression`，说明期望的是 `String` 或 `Array`。第二道是 `check_filter_experimental_features`：解析出的 `Filter` 会被检查是否用了 `CONTAINS` 算子、外键过滤、分片过滤、片段过滤——每一种都对应一个实验特性开关，没开就返回 `FeatureNotEnabled`，并把触发的 `Token` 指回原串。这两道关都在任务层与路由层完成，保证引擎拿到的 `Filter` 已经是语法正确且特性允许的。

### Filter::from_json 的三态分派

`Filter::from_json` 是 milli 侧的统一入口。它匹配传入的 `Value`：字符串走 `Self::from_str`，数组走 `Self::parse_filter_array`，其余类型报错。值得注意的是它返回 `Result<Option<Self>>`——空表达式会返回 `None` 而不是错误，这意味着「用户没写过滤」与「用户写了个空串」在下游被合并成同一状态，`perform_search` 拿到的 `Option<IndexFilter>` 为 `None` 时就不下传任何过滤条件。这种三态设计让「可选过滤」在类型层面就表达清楚，不需要额外约定。

### parse_filter_array 的外 AND 内 OR 摊平

数组解析把嵌套结构摊平成一棵树。`parse_filter_array` 对每个元素分类：字符串压进 `ands` 的 `Either::Right`，数组则先把内部元素全部验证为字符串、压进 `ors`，再作为 `Either::Left` 压进 `ands`。随后 `from_array` 对每个 `Either::Left` 组：逐个 `from_str`，把得到的条件收进 `ors`，长度为零就跳过、为一就取唯一元素、大于一才包成 `FilterCondition::Or`。`Either::Right` 的单个字符串直接成为 AND 的一项。最后如果 `ands` 为空返回 `None`，只有一项就取该节点，多项才包 `And`。这段逻辑把「用户友好的数组语法」与「引擎内部的树结构」之间的转换集中在一处，避免每个调用点各写一遍。

### 两处深度复查

`from_str` 与 `from_array` 在返回前都做同一件事：对构造出的条件树调 `token_at_depth(MAX_FILTER_DEPTH)`，若找到超限的 token 就返回 `FilterError::TooDeep`。解析器内部虽然已有 150 的括号深度上限，但求值侧的深度以 2000 为准，所以需要按后者再复查一次——数组摊平可能把原本不深的结构拉宽，也可能是别的上游构造路径绕过了解析器的检查。两处复查共用同一套 `token_at_depth` 遍历，保证「哪一层超了」能指回具体的 token。

### FilterCondition 到 IndexFilterCondition 的翻译

`IndexFilter::from_filter` 把文本树递归翻译成字段号树：对每个 `Condition { fid, op }`、`In { fid, els }`、`VectorExists` 与三个地理节点直接保留 token 与算子，对 `Not`、`And`、`Or` 递归翻译子节点（源码里是 `IndexFilterCondition::from_filter_condition`，实现在 `crates/filter-parser/src/lib.rs`）。翻译过程接受一个 `on_foreign_filter` 回调：文本树里的 `Foreign { fid, op }` 不是本引擎能直接求值的节点，回调负责把它展开成引擎认识的 `IndexFilterCondition`；`from_filter_without_foreign` 传进去的是一个总返回错误的闭包，于是遇到外键条件就把它原样退回给调用方，由上层决定怎么处理（比如联邦搜索把这些文档交给外部索引）。

### evaluate 的前置扫场：整树字段校验

`IndexFilter::evaluate` 不急着求值，而是先做一次整树扫描。它调 `index.filterable_attributes_rules(rtxn)` 把规则读出一次，然后对 `self.condition.fids(MAX_FILTER_DEPTH)` 产出的每个字段 token 逐个检查：字段名匹配某条过滤规则且该规则的 `is_filterable()` 为真就放过，保留字段 `_vectors` 与 `_shard` 也放过，否则返回 `AttributeNotFilterable`，并附上 `filtered_matching_patterns` 算出的可过滤模式列表。这次扫场的意义是：一个字段不可过滤时立即报错，而不是等求值到那个节点才报错——用户能一次看到完整的拒绝原因，不会遇到「查了半天才发现某个 AND 分支的字段没授权」的半截结果。

### evaluate_operator：先查算子白名单，再算位图

每个叶子条件最终进入 `evaluate_operator`。它做的第一件事是按 `Condition` 变体查对应开关：大于、大于等于、小于、小于等于、`BETWEEN` 要求 `is_filterable_comparison()`，`IS EMPTY` 要求 `is_filterable_empty()`，`IS NULL` 要求 `is_filterable_null()`，`EXISTS` 要求 `is_filterable_exists()`，相等与不等要求 `is_filterable_equality()`。任一不满足就调 `generate_filter_error`，错误里带字段名、允许的算子列表、实际算子与规则索引 `rule_index`——规则索引告诉用户是过滤规则列表里的第几条在起作用。这个白名单检查发生在归一化之前，属于「配置层拒绝」，与后面「查不到值返回空集」的「数据层空结果」是两回事。

### ValueBounds 八态：把算子变成边界

通过白名单后，`ValueBounds::new` 把 `Condition` 归约成八种形态之一。`Range` 用于各种大小比较与 `BETWEEN`，它同时带字符串边界与可选数值边界；`FieldIsEmpty`、`FieldIsNull`、`FieldExists` 分别对应 `IS EMPTY`、`IS NULL`、`EXISTS`；`Equal` 与 `NotEqual` 带归一化字符串与可选数值；`Contains` 与 `StartsWith` 带归一化词。以 `GreaterThan` 为例：数值侧把值解析成有限浮点并设下界为排除、上界为 `f64::MAX`，字符串侧把归一化值设为排除下界、上界无界。把算子先归一成边界，后续取值逻辑就只需处理「扫一个区间」这一种形态，不必为每个算子写分支。

### 双库取值与相等查询的合并

`ValueBounds::Range` 分支会分别在数值库与字符串库上调用 `explore_facet_levels`，把两边结果并进同一个输出位图——这是为了支持混合类型字段，比如「价格」既可能是数字也可能是字符串。`ValueBounds::Equal` 走 `evaluate_equal`：它用 `FacetGroupKey { field_id, level: 0, left_bound: &normalized }` 查字符串库，再用数值键查数值库，两个位图求并。`NotEqual` 则先用 `evaluate_equal` 算出相等集合，再从 `index.documents_ids(rtxn)` 全集中减掉。这个「相等=两库并集，不等=全集减相等」的写法，让混合类型字段的语义保持一致，不需要用户声明字段的实际类型。

### explore_facet_levels 的前置边界剪枝

`explore_facet_levels` 在真正扫库前先比较边界：如果 `Included(l)` 与 `Included(r)` 满足 `l > r`、或者 `Included(l)` 与 `Excluded(r)` 满足 `l >= r`、或者两侧都排除且 `l >= r`、或者左排除右包含且 `l >= r`，就直接返回空结果，不碰数据库。这是第三段剪枝里的第一处——用边界比较代替一次注定为空的区间扫描。真正扫库时它调 `find_docids_of_facet_within_bounds`，把 `universe_hint` 透传下去，让扫描只在候选文档范围内收集位。

### STARTS WITH 的边界技巧

`ValueBounds::StartsWith` 的实现很巧：把「`STARTS WITH baba`」改写成「`baba <= value < babb`」——把归一化串的最后一个字节加一作为排除上界，用 `find_docids_of_facet_within_bounds` 扫这个半开区间。若前缀为空则直接返回该字段的存在文档位图；若最后一个字节是 `u8::MAX`（非法 UTF-8 字节，正常到不了这里）则记录一条告警并返回空集。`CONTAINS` 则不同，它用 `Finder::new` 在 level 0 的字符串键上逐个子串匹配，把命中键的位图 `union` 起来。两种前缀/包含语义共用同一批分面键，但算法一个是区间扫描、一个是逐键匹配，代价差别很大。

### inner_evaluate 的递归骨架

`inner_evaluate` 是求值的中枢。它开头先看 `universe_hint` 是否为空，为空就直接返回空位图——这是第三段剪枝的入口守卫。随后按节点变体分派：`Not` 先求子节点，再从 `universe_hint` 或全集中减掉；`In` 先把每个元素转成相等算子求位图再 `union`；`Condition` 查字段号与规则后调 `evaluate_operator`；`Or` 把子节点结果 `union`；`And` 逐个求交并在位图变空时提前返回；`VectorExists` 走向量过滤分支；地理节点走各自的专用分支。所有分支都共享同一个 `universe_hint`，保证子节点的计算范围不会比父节点更宽。

### And 分支的短路与 hint 传递

`And` 是性能关键。它先取第一个子条件求值得到初始位图，然后遍历剩余子条件：每轮先检查当前位图是否已空，空就立即返回；否则把当前位图作为 `universe_hint` 传给下一个子条件的 `inner_evaluate`，再把结果与原位图求交。源码里留了一条 TODO，指出这里的求交可能做了两遍——因为子节点内部已经用 hint 收窄过，外层又 `&=` 一次。这个细节说明「用 hint 收窄」与「外层求交」在语义上重复，但作者为了保证正确性暂时保留了两道。对用户来说，效果是：越严格的前置条件越能省掉后续子条件的扫描成本，所以把选择性强的条件写在 AND 前面是有收益的。

### Or 与 Not 的集合语义

`Or` 分支最简单：对每个子条件递归求值，然后把结果全部 `union`。它没有短路——只要有一个子节点没算完就不能确定并集，所以必须全部计算。`Not` 分支先求子节点选中集，再从 `universe_hint`（若有）或全集 `index.documents_ids(rtxn)` 中减掉。这里体现了 `universe_hint` 的另一层作用：它不只是一个优化提示，而是定义了「全集」的边界——在有上游候选时，取反只在候选范围内取反，不会把候选外的文档重新放进来。这一点对「过滤与文本查询求交」的组合语义至关重要。

### 地理与向量条件的旁路

地理条件不走分面库。`GeoLowerThan` 先解析点与半径、校验经纬度范围与精度（默认 125，合法区间 3 到 1000），然后分别看 `_geo` 与 `_geojson` 是否启用：前者用 `geo_rtree` 的 `nearest_neighbor_iter` 从查询点向外取距离内的点，后者用 `cellulite.in_circle` 按精度扫 cell，两条结果求并。`GeoBoundingBox` 被改写成两个 `BETWEEN` 条件在 `_geo.lat` 与 `_geo.lng` 上求值，跨经度时拆成「底部到 180」与「-180 到顶部」两段再求并；`GeoPolygon` 则用 `cellulite.in_shape` 扫多边形。`VectorExists` 交给 `super::vector::evaluate` 处理，把向量存在性过滤从标量位图逻辑里彻底隔离出去。

### 错误生成：把规则索引带进报错

`generate_filter_error` 统一构造算子不允许的错误。它先读索引的字段名映射，把字段号反查回字段名，然后组装 `UserError::FilterOperatorNotAllowed`，其中 `allowed_operators` 由 `features.allowed_filter_operators()` 生成、`operator` 是实际算子的字符串、`rule_index` 是命中的过滤规则序号。这个错误与前面 `evaluate` 的 `AttributeNotFilterable` 形成对照：前者说「字段可过滤但这个算子不行」，后者说「字段根本没声明可过滤」。两者都带可操作的提示——前者列出允许算子，后者列出可过滤模式——让用户知道下一步该改查询还是改设置。

<figure class="wiki-viz" data-viz="meilisearch-filter-expression-eval-deny" data-kind="flow-chart" data-title="字段未声明可过滤或算子不被允许时的拒绝分支"></figure>

## 一次操作里数据怎么变

看一个具体索引上的一次过滤求值。索引 `books` 声明了 `genre`、`price`、`rating`、`tags` 四个可过滤字段，其中 `price` 只允许比较，`genre` 只允许相等，`tags` 允许相等与判空。

**请求一：合法的复合过滤。** 表达式 `genre = "sci-fi" AND price 200 TO 800 AND NOT tags = "refurbished"`。`parse_filter` 把它解析成 `FilterCondition::And`，含三个子节点：一个相等条件、一个 `BETWEEN` 条件、一个 `Not`。`IndexFilter::from_filter` 递归翻译成 `IndexFilterCondition` 的 `And`，`ValueBounds::new` 在求值时才把值归一化：`"sci-fi"` 去引号变 `sci-fi`，`200`/`800` 解析成浮点。`evaluate` 先扫 `fids`，四个字段都通过可过滤检查。`inner_evaluate` 进入 `And`：先算 `genre = sci-fi`，`evaluate_equal` 在字符串库取 level 0 键拿到位图 A（假设 1200 篇）；把 A 作为 hint 算 `price BETWEEN 200 800`，`ValueBounds::Range` 两边扫库得位图 B，与 A 求交得 C（假设 300 篇）；C 非空，继续算 `NOT tags = refurbished`，先求 `tags = refurbished` 的位图 D，再从 hint C 中减掉，得 E（假设 280 篇）。最终返回的 E 就是这次过滤的候选集。三个子条件里，后两个都只在前一个收窄后的范围内计算。

**请求二：字段未声明可过滤。** 表达式改成 `author = "Alice"`，但 `author` 没在过滤设置里。`parse_filter` 照样解析成功，语法没有任何问题；`from_filter` 也能翻译（字段号留到求值时才查）。到 `evaluate` 的扫场阶段，`fids` 产出 `author`，`matching_features` 返回 `None`，立即返回 `AttributeNotFilterable`，错误里附上 `genre`/`price`/`rating`/`tags` 这些可过滤模式。注意这次拒绝发生在求值之前，引擎没有读任何分面库。

**请求三：算子不被该字段允许。** 表达式 `genre 200 TO 800`。语法正确、字段可过滤，但 `genre` 的规则只允许相等。`evaluate` 扫场通过（字段整体是可过滤的），到 `evaluate_operator` 看到 `Condition::Between`，查 `is_filterable_comparison()` 为假，返回 `FilterOperatorNotAllowed`，错误里 `allowed_operators` 列出「=」「IN」「IS EMPTY」等，`rule_index` 指出是第几条规则在生效。这是配置层的拒绝，不是「查不到值」——即使库里恰好有 `genre` 的字符串值，也不会拿去做范围比较。

**请求四：值为空集。** 表达式 `genre = "nonexistent"`。字段与算子都合法，`evaluate_equal` 用键 `{field_id: genre, level: 0, left_bound: "nonexistent"}` 查字符串库，没命中，返回空位图。`And` 分支若后面还有条件，会在下一轮检测到位图为空而提前返回。空集是正常结果，不是错误——它与「字段没声明可过滤」「算子不允许」是完全不同的三条出口。

再看 hint 的实际影响。请求一里若把 `NOT tags = refurbished` 放到 AND 最前面，它会在全集上先求 D 再取反，得到一个很大的位图；后面两个条件仍要在这个大位图上扫描，省不了多少。而按原顺序，前两个高选择性条件先把候选压到 300 篇，最后一步只在这 300 篇里排除。这就是 `And` 分支把当前位图当 `universe_hint` 下传的实际收益——条件书写顺序在这个引擎里是有性能含义的。

## 关键取舍

### 两棵树 vs. 一棵树

维持 `FilterCondition` 与 `IndexFilterCondition` 两棵树，代价是翻译代码要覆盖所有节点变体、新增一种过滤语法要改两处。收益是解析期不依赖索引配置：同一个 `Filter` 可以在没有打开索引的路由层构造完、检查完实验特性，再交给引擎翻译。如果只有一棵树，解析函数就得读索引设置、查字段号，路由层与引擎层的边界会糊掉。两棵树也让错误更精确——语法错误指回原串片段，配置错误指回字段号与规则索引。

### 扫场校验 vs. 惰性校验

`evaluate` 选择在开始时一次扫完所有字段，而不是等求值到那个节点才校验。代价是多一次树遍历；收益是错误更完整——用户一次就知道哪个字段没声明，而不是「查了一半才报错」。对 agent 调用来说这点尤其重要：一次返回全部非法字段，比逐个试错省好几轮往返。

### 数值与字符串双库 vs. 单一类型库

相等查询同时查字符串库与数值库再求并，让混合类型字段不需要用户声明类型。代价是每次相等查询要做两次库查找，且「数字 200」与「字符串 "200"」会被视为同一个值。这个取舍偏向易用性：Meilisearch 的字段类型本来就是推断的，强让用户声明类型会破坏开箱即用的体验。

### 短路的收益与非确定性

AND 分支的空集短路节省了大量扫描，但也意味着「相同查询在不同数据分布下扫描量不同」。对可观测性来说这是个缺陷——没有直接的计数器说明「第几个条件把候选清空了」。源码里那条关于双重求交的 TODO 也说明，正确性优先于极致性能：作者宁可多算一次，也不愿在 hint 语义上冒险。

## 边界与常见误解

**误解一：以为过滤字段名会在翻译时立刻变成字段号、原样查库。** 不是。文本树的 `fid` 一直是 `Token`，`IndexFilterCondition` 也保留 token；字段号要到求值时才经 `fields_ids_map` 查出并编进 `FacetGroupKey`，原字段名只在报错时通过反查恢复。

**误解二：以为数组过滤的外层是 OR。** 恰好相反。`parse_filter_array` 里字符串是 AND 的一项，内层数组才是一组 OR。写 `["a = 1", "b = 2"]` 是「a 且 b」，不是「a 或 b」。

**误解三：以为字段可过滤就什么算子都能用。** 不对。`FilterableAttributesFeatures` 把相等、比较、判空、判空值、存在拆成独立开关；`genre` 可以只允许相等而不允许 `BETWEEN`，这时会返回 `FilterOperatorNotAllowed` 而不是空结果。

**误解四：以为值查不到会报错。** 不会。查不到值返回空位图，是合法结果。只有字段没声明可过滤、算子不允许、语法错误或深度超限才报错。

**误解五：以为 `NOT` 会在全集上取反。** 有 `universe_hint` 时不是——它只在父节点传下来的候选范围内取反。这保证「过滤与文本查询求交」时，取反不会把候选外的文档重新放进来。

**误解六：以为两个 `MAX_FILTER_DEPTH` 是重复定义。** 不是。解析器的是 150（括号深度），求值侧的是 2000（字段遍历深度），数值不同、用途不同，构造后还要按后者复查一次。

**误解七：以为 `CONTAINS` 和 `STARTS WITH` 走同一条索引路径。** 不是。`STARTS WITH` 被改写成半开区间走 `find_docids_of_facet_within_bounds`；`CONTAINS` 用 `Finder` 在字符串键上逐个子串匹配再 `union`。两者代价差别很大。

**误解八：以为地理过滤和标量过滤共用分面库。** 不共用。地理走 `geo_rtree` 或 `cellulite`，包围盒还会被改写成 `_geo.lat`/`_geo.lng` 的 `BETWEEN` 条件；向量存在性走独立的向量过滤分支。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/filter-parser/src/lib.rs` | `parse_filter` / `FilterCondition` / `Token` | 文本树文法、节点变体与原串片段 |
| `crates/milli/src/search/facet/filter/parser.rs` | `Filter` / `from_json` / `parse_filter_array` / `from_array` | JSON 分派、数组摊平与深度复查 |
| `crates/milli/src/search/facet/filter/index_filter.rs` | `IndexFilter` / `evaluate` / `inner_evaluate` / `evaluate_operator` | 字段号树、整树校验、位图归约与算子白名单 |
| `crates/milli/src/search/facet/filter/value_bounds.rs` | `ValueBounds` / `evaluate_equal` | 算子归一成边界、双库相等合并 |
| `crates/milli/src/filterable_attributes_rules.rs` | `matching_features` / `filtered_matching_patterns` / `FilterableAttributesFeatures` | 可过滤规则匹配与细粒度算子开关 |
| `crates/index-scheduler/src/filter.rs` | `parse_filter` / `check_filter_experimental_features` | 入口形态校验与实验特性开关 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/filter-parser` 的文法定义与 `crates/milli/src/search/facet/filter` 的求值链。
- [Meilisearch 官方文档：过滤](https://www.meilisearch.com/docs/reference/api/filter)：过滤串的对外语法与数组语义。
- [RoaringBitmap 官方文档](https://github.com/RoaringBitmap/roaring-rs)：位图交并差与 `MultiOps` 的实现。
- [Meilisearch 官方文档：过滤字段设置](https://www.meilisearch.com/docs/reference/api/settings#filterable-attributes)：可过滤字段与细粒度算子开关的配置方式。

## 与主核 / AI 的关系

主核 `engine/db/` 的过滤是「解析成谓词树后直接对行求值」，meilisearch 的过滤是「解析成条件树后翻译成字段号树，再对分面位图做集合运算」。三条做法对 agent 工程可以直接借用。

1. **把「语法正确」与「配置允许」分成两道关。** `check_filter_experimental_features` 与 `evaluate` 的字段扫场分别挡住「用了没开的特性」和「字段没声明可过滤」。agent 暴露工具调用参数时，同样应先校验参数形态，再校验参数值是否符合当前索引/租户的配置，两处错误码分开，便于上层决定是改参数还是改配置。
2. **用 hint 把上游选择性传递给下游。** `And` 分支把当前位图作为 `universe_hint` 下传，让后续条件只在候选范围内扫描。agent 做多步检索时，也应把前一步的候选集显式传给后一步，而不是每步都从头全量扫描——这既是性能优化，也是语义边界（比如 `NOT` 只在候选内取反）。
3. **错误要可操作。** `AttributeNotFilterable` 附上可过滤模式列表，`FilterOperatorNotAllowed` 附上允许算子列表与规则索引。给 agent 的错误返回也同样应该带「该怎么改」，而不是只说「参数错了」——这样 agent 能在下一轮自动修正，不必把错误原样抛给用户。

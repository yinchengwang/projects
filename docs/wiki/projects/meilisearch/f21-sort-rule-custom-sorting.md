---
project: meilisearch
feature: sort-rule-custom-sorting
title: Sort 规则与自定义排序：可排序字段的列式值、按值分桶下钻与不可排序时的拒绝分支
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/search/new/sort.rs
    symbols: [Sort, start_iteration, next_bucket, end_iteration, must_redact]
  - path: crates/milli/src/search/new/mod.rs
    symbols: [check_sort_criteria, resolve_sort_criteria, Criterion]
  - path: crates/milli/src/search/facet/facet_sort_ascending.rs
    symbols: [ascending_facet_sort, AscendingFacetSort, get_first_facet_value, get_highest_level]
  - path: crates/milli/src/search/facet/facet_sort_descending.rs
    symbols: [descending_facet_sort, DescendingFacetSort, get_last_facet_value]
  - path: crates/milli/src/error.rs
    symbols: [InvalidSearchSortableAttribute, SortRankingRuleMissing]
  - path: crates/milli/src/lib.rs
    symbols: [is_faceted, is_faceted_by]
---

# Sort 规则与自定义排序：可排序字段的列式值、按值分桶下钻与不可排序时的拒绝分支

## 先讲个场景

你在做一个商品搜索。用户在搜索框里敲「耳机」，同时希望「价格从低到高」排列。如果引擎只按相关性排序，用户看到的会是「最相关的耳机」，而不是「最便宜的耳机」——这两件事经常不是一回事。Meilisearch 给的方案是把排序拆成两个阶段：先用 Words、Typo、Proximity 这些规则把「耳机」相关的文档筛出来并分好桶，再让 Sort 规则在每个桶里按 `price` 字段的值重新排一遍。开发者只要把 `price` 声明进 `sortable_fields`，请求里带上 `sort=["price:asc"]`，就能把相关性桶内部改成价格顺序。

但这里藏着两个容易踩的坑。第一，不是任何字段都能拿来排序：字段必须先声明成可排序，且 `rankingRules` 列表里必须包含 `sort` 这条规则，否则引擎会在入口直接报错——一个是 `UserError::InvalidSearchSortableAttribute`，另一个是 `UserError::SortRankingRuleMissing`。第二，Sort 规则并不是「把所有命中文档拉出来按价格排个序」这么简单：它面对的是一个由上游规则切出来的 universe，且必须在 `next_bucket` 里一次吐出一个「相同价格值」的桶，再交给后续规则细分。没有价格值的文档也不会被丢掉，而是被收进最后一个值为 `serde_json::Value::Null` 的兜底桶。

更关键的是性能：如果每次排序都要把每篇文档的 JSON 反序列化再取字段，价格排序会随候选数线性放大。milli 的做法是让写路径把可排序字段的值预先铺成列式索引——`facet_id_f64_docids` 存数值、`facet_id_string_docids` 存字符串，键是「字段号 + 分组层级 + 值」，值是与该值对应的文档位图。查询期只需按键顺序遍历这张列，就得到按值排好的文档桶。这一页就把 Sort 规则从字段声明校验、列式值索引、分桶下钻一路讲到同分文档的顺序怎么定。

## 一句话职责

`Sort` 规则在上游规则切出的 candidate 位图上，按声明过的可排序字段的值分桶：升序或降序遍历 `facet_id_f64_docids` / `facet_id_string_docids` 两张列式库，每次吐出一个「值相同」的文档桶并附上 `ScoreDetails::Sort`，桶内候选与当前 universe 求交；字段值缺失的文档由最后一个 `Value::Null` 桶兜底，字段没声明可排序或 `sort` 规则没配置则在查询入口被 `check_sort_criteria` 拒绝。

## 机制是什么

### 它解决什么

**第一，把「业务排序」变成规则链上的一环。** Sort 不是一个独立的排序 API，而是实现了 `RankingRule` trait 的一条规则。它的 `id()` 返回 `RankingRuleId::Asc(field_name)` 或 `RankingRuleId::Desc(field_name)`，由 `resolve_sort_criteria` 根据请求里的 `AscDesc` 决定塞进规则链的哪一段。因为规则链是有序漏斗，Sort 只能重排「走到它这里」的候选——它改变的是同一个相关性档位内部的次序，不会把低相关的便宜商品顶到高相关商品前面。

**第二，用列式索引把排序变成顺序扫描。** 可排序字段的值在写期被抽进 facet 库，键按「字段号 + 层级 + 值」排列。查询期 `start_iteration` 拿 `field_id` 对 `facet_id_f64_docids` 和 `facet_id_string_docids` 各建一个有序迭代器，升序用 `ascending_facet_sort`、降序用 `descending_facet_sort`。这两个迭代器按值顺序产出 `(文档位图, 值字节)` 对，Sort 只要 `chain` 起来逐个吐桶即可，不需要在查询期对候选做比较排序。

**第三，多值字段与嵌套字段有确定语义。** 一篇文档在某字段上可能有多个值（比如颜色既是 blue 又是 red），`ascending_facet_sort` 的文档注释说明：文档一旦作为某个值的桶被返回，就不再出现在后面的桶里。嵌套字段通过 `is_faceted_by` 匹配——声明 `dog` 就能让 `dog.race` 这类子字段被认为是可排序的，判定条件是「字段以声明值开头且后面没有字符或恰好是点号」。

### 它不解决什么

- **不跨相关性档位排序。** Sort 只重排当前 universe；Words、Typo 切出的更高档位仍然排在前面。想让价格完全主导，得把 `sort` 规则挪到规则链更靠前的位置。
- **不给没有该字段的文档排序。** 这些文档在 facet 库里没有对应的键，不会出现在任何值桶里，最终由 `next_bucket` 的兜底分支以 `Value::Null` 一次性返回，顺序不定。
- **不做多字段的字典序比较。** 每声明一个 `AscDesc` 就插入一个独立的 `Sort` 规则实例，多个字段是「先按第一个字段分桶、再在每个桶里按第二个字段分桶」的漏斗式叠加，不是一次比较多个键。
- **不负责地理排序。** `Member::Geo` 走的是 `GeoSort` 规则，Sort 只处理 `Member::Field` 分支。
- **不做字段值的脱敏。** `must_redact` 只决定分数详情里的 `value` 要不要打码（`redacted: true`），不影响排序本身。

### 上下游是谁

- **上游**：`check_sort_criteria` 在 `execute_search` 之前校验配置；`resolve_sort_criteria` 把请求里的排序字段转成规则链上的 `Sort` 实例。facet 库的列式值由 `FacetedDocidsExtractor` 在文档入库时写就，`match_faceted_field` 把 `filterable_attributes` 与 `sortable_fields` 一起判定。
- **下游**：Sort 切出的值桶继续交给规则链后面的规则（Attribute、Exactness、Proximity 等）细分；`ScoreDetails::Sort` 汇入 `Rank::merge` 时按设计文档「sort 不参与打分」的规则处理，排序效果体现在次序而非 ranking score 数值。
- **邻居**：`GeoSort`、`VectorSort` 与 `Distinct` 都是同层的规则；`Distinct` 尤其会影响 Sort 的 universe——规则源码注释承认，两次 `next_bucket` 调用之间 universe 可能因 distinct 而缩小，当前实现没有据此重新裁剪迭代桶，属于已知的性能改进点。

<figure class="wiki-viz" data-viz="meilisearch-sort-column-segments" data-kind="array-segments" data-title="facet_id_f64_docids 的列式值排布：字段号、层级、值与文档位图"></figure>

## 数据结构长什么样

### Sort 规则自身的六个字段

`crates/milli/src/search/new/sort.rs` 里 `Sort<'ctx, Query>` 持有六个字段：`field_name: String` 是字段名；`field_id: Option<FieldId>` 是从 `FieldsIdsMap` 查出的数字 ID，查不到时为 `None`；`is_ascending: bool` 决定方向；`original_query: Option<Query>` 保存父规则传来的查询；`iter: Option<RankingRuleOutputIterWrapper<'ctx, Query>>` 是本次迭代的值桶迭代器；`must_redact: bool` 标记值要不要在分数详情里打码。

`Sort::new` 在构造时做两件事：查 `field_id`，以及调 `must_redact`——后者取索引的 `displayed_fields`，若该字段不在显示字段列表里就返回 `true`，于是排序值以 `redacted: true` 出现在结果详情中。这个设计让「按隐藏字段排序」成为可能：用户可以按一个不返回的字段排序，而结果里只显示打码后的值。

### 列式库：facet_id_f64_docids 与 facet_id_string_docids

排序值存在两张库里，都在 `crates/milli/src/index.rs` 声明：`facet_id_f64_docids` 存数值，`facet_id_string_docids` 存字符串。Sort 在 `start_iteration` 里把它们 `remap_key_type::<FacetGroupKeyCodec<BytesRefCodec>>()`，把键统一成按字节比较的组键。键由三部分组成：字段号 `field_id`、分组层级 `level`、左边界 `left_bound`（也就是值本身）；值是 `FacetGroupValue { size, bitmap }`，`bitmap` 是共用该值的文档位图。

分层（`level`）的存在是为了加速范围查询：最高层一个组覆盖整段值域，往下的层把值域切成更细的段。`ascending_facet_sort` 用 `get_highest_level` 找出层级上界，用 `get_first_facet_value` 找出起始值，构造 `FacetGroupKey { field_id, level: highest_level, left_bound: first_bound }`，再从 `db.range(rtxn, &(first_key..))` 开始顺序扫。`descending_facet_sort` 对称地用 `get_last_facet_value` 与 `db.rev_range(rtxn, &(first_key..=last_key))` 反向扫。

### 迭代器的栈状态

`AscendingFacetSort` 内部持有一个 `stack: Vec<(RoaringBitmap, iter)>`。每项是一层分组的「剩余候选文档位图 + 该层的数据库迭代器」。当某一层返回一组文档时，迭代器把这组文档从父层候选里扣掉，保证一篇文档只被吐出一次。这就是「多值字段文档不重复出现」的实现机制——文档注释里那个 `colour` 数组的例子说明：同时有 blue 与 red 的文档只在其最小值的组里返回一次。

`DescendingFacetSort` 的栈多带一个 `Bound<&[u8]>` 上界，用 `Bound::Included(last_bound)` 记录反向扫描的起点边界。两者都返回 `Result<(RoaringBitmap, &'t [u8])>`：位图是这一组的文档，字节切片是值的原始编码，由 Sort 的 `number_iter` / `string_iter` 分别解成 `serde_json::Value::Number` 与 `serde_json::Value::String`。

### 分数详情：ScoreDetails::Sort

`crates/milli/src/score_details.rs` 里的 `Sort` 结构体是 `ScoreDetails` 的一个变体，字段有 `field_name: String`、`ascending: bool`、`redacted: bool`、`value: serde_json::Value`。`value` 在值桶里是具体的值（数字或字符串），在兜底桶里是 `serde_json::Value::Null`。`redacted` 来自 `must_redact`，让隐藏字段的排序值以打码形式出现在结果里。注意设计文档明确了「sort/geoSort 不参与 ranking score 折算」，所以这个详情结构主要是可解释性输出，不是打分输入。

### 请求侧校验的两种错误

`crates/milli/src/error.rs` 定义两个与排序相关的 `UserError`：`SortRankingRuleMissing` 表示请求用了 sort 但 `rankingRules` 里没有 `sort` 这条规则；`InvalidSearchSortableAttribute { field, valid_fields, hidden_fields }` 表示排序字段没有声明为可排序，错误里带上有效字段与隐藏字段清单方便用户改配置。`check_sort_criteria` 在查询入口先查规则缺失、再逐字段查声明，两道门都过才进引擎。

<figure class="wiki-viz" data-viz="meilisearch-sort-value-buckets-machine" data-kind="step-machine" data-title="Sort 从取列值到吐出值桶、再到兜底 Null 桶的分步过程"></figure>

## 怎么实现的

### 第一步：入口校验——规则要在，字段要声明

`check_sort_criteria` 接收 `sort_criteria: Option<&Vec<AscDesc>>`。为空直接返回 `Ok(())`，表示没用排序。非空时第一道门是 `ctx.index.criteria(ctx.txn)?.contains(&Criterion::Sort)`，不含就返回 `UserError::SortRankingRuleMissing`。第二道门取 `ctx.index.sortable_fields(ctx.txn)?`，逐个 `AscDesc` 用 `asc_desc.member()` 分派：`Member::Field(field)` 若 `!is_faceted(field, &sortable_fields)`，先调 `remove_hidden_fields` 把字段拆成可见与隐藏两份，再返回 `InvalidSearchSortableAttribute`；`Member::Geo(_)` 则检查 `sortable_fields` 是否包含 `RESERVED_GEO_FIELD_NAME`，不含报同样的错误但字段名填 `_geo`。

`is_faceted` 在 `crates/milli/src/lib.rs` 里是 `is_faceted_by` 的包装：对每个声明的 facet 判 `field.starts_with(facet) && field[facet.len()..].chars().next().is_none_or(|c| c == '.')`。这意味着声明 `dog` 后，`dog`、`dog.race`、`dog.race.bouvier` 都可排序，但 `chien` 不匹配声明的 `chat`，因为要求以声明值开头且后面是点号或结束。

### 第二步：把请求字段编译成规则实例

`resolve_sort_criteria` 遍历 `sort_criteria`，对每个 `AscDesc::Asc(Member::Field(field_name))` 与 `AscDesc::Desc(Member::Field(field_name))` 各造一个 `Sort::new(ctx.index, ctx.txn, ctx.fields_ids_map, field_name, is_ascending)?` 并压进 `ranking_rules`。同名字段用 `sorted_fields: &mut HashSet<String>` 去重——先出现的方向生效，后面的同字段被跳过；`sort` 规则本身也用 `sort` 布尔量保证 `resolve_sort_criteria` 只被调用一次。`Member::Geo` 分支则造 `GeoSort`。这一步把声明式的排序请求翻译成了规则链上的一串具体规则。

### 第三步：构造期决定打码

`Sort::new` 调 `must_redact(index, rtxn, &field_name)`：若 `index.displayed_fields(rtxn)?` 为 `None`（没设显示字段）返回 `false`；否则返回 `!displayed_fields.contains(&field_name)`。这里用的是 `displayed_fields` 而不是 `sortable_fields`——能否排序与是否显示是两个独立维度。`must_redact` 在 `start_iteration` 里被闭包捕获，写进每个桶的 `ScoreDetails::Sort.redacted`。

### 第四步：start_iteration 建两条值迭代器

`start_iteration` 先判 `field_id`。为 `None`（字段在 FieldsIdsMap 里查不到）时，`iter` 设成空迭代器，整个规则没有桶可吐，最后只会走兜底分支。为 `Some(field_id)` 时，分别 remap 数值库与字符串库，按 `is_ascending` 分派到 `ascending_facet_sort` 或 `descending_facet_sort`；两个迭代器都传 `parent_candidates.clone()`，让值桶一开始就限制在上游候选里。

数值迭代器用 `OrderedF64Codec::bytes_decode(bytes).expect("some number")` 再经 `serde_json::Number::from_f64(...).expect("too big float")` 转成 JSON 数字；字符串迭代器用 `StrRefCodec::bytes_decode(bytes).expect("some string").to_owned()` 转成 JSON 字符串。这里两个 `expect` 是有意的：键来自 facet 库，编码类型在写期已经确定，解不出来属于索引损坏，宁可 panic 也不静默产出错误值。

### 第五步：chain 两条迭代器并封装桶

`number_iter.chain(string_iter)` 后统一 map 成 `RankingRuleOutput`：携带父查询 `query_graph.clone()`、`candidates: docids`，以及 `ScoreDetails::Sort { field_name, ascending, redacted, value }`。数值桶排在字符串桶前面——这是一条实现细节，语义上同一字段同时含数值和字符串时，数值类型的值先出。封装好的迭代器存进 `self.iter`，父查询存进 `self.original_query`。`start_iteration` 不取第一个桶，只备好迭代器；真正的产出在 `next_bucket`。

### 第六步：next_bucket 求交与兜底

`next_bucket` 取 `self.iter.as_mut().unwrap()`，若还有下一个桶，就把 `bucket.candidates &= universe`——因为两次 `next_bucket` 之间 universe 可能变了（上游规则继续切桶、或 `Distinct` 移除了文档），必须在吐出前按当前 universe 再裁一次。迭代器耗尽时返回兜底桶：`query` 是 `original_query`，`candidates` 是 `universe.clone()`，`value` 是 `serde_json::Value::Null`。这个兜底保证「没有该字段值的文档」不会凭空消失，只是排在所有有值桶之后。

### 第七步：end_iteration 清理状态

`end_iteration` 把 `original_query` 与 `iter` 都置 `None`。Sort 不持有跨迭代的状态——每次 `start_iteration` 都会用新的父候选重建迭代器。这与图规则家族（Words、Typo、Proximity）不同：图规则在 `start_iteration` 建图、`next_bucket` 沿图下钻，状态是累积的；Sort 只是消费一个预先排好序的值列表。

### 第八步：升序与降序遍历的栈推进

`ascending_facet_sort` 的 `next` 方法（在 `impl Iterator for AscendingFacetSort` 里）用 `'outer` 循环从 `stack.last_mut()` 取当前层的文档位图与数据库迭代器。它逐条读 `FacetGroupKey { level, left_bound, field_id }` 与 `FacetGroupValue { size: group_size, mut bitmap }`，先校验 `field_id == self.field_id`（不符说明越过了当前字段，返回 `None` 结束）；若当前层的 `documents_ids` 已空就弹栈进入上一层。降序版用 `rev_range` 与 `Bound::Included(last_bound)` 做镜像推进。两个迭代器的共同目标是：按值顺序、一次一组、不重复地吐出文档位图。

### 第九步：写期把可排序字段铺成列

`FacetedDocidsExtractor::extract_document_change` 在每次文档变更时，用 `match_faceted_field(field_name, filterable_attributes, sortable_fields, asc_desc_fields, distinct_field)` 决定哪些字段要抽成 facet 值。可排序字段、升序降序专用字段、可过滤字段、去重字段共用同一条抽取路径，经 `DelAddFacetValue::insert_del` / `insert_add` 写进 del/add 两路缓存，最后归并进 `facet_id_string_docids` 与 `facet_id_f64_docids`。这就是为什么查询期排序能只读列式库——值在入库那一刻就已经按字段号排好，排序不需要回到原始 JSON。

### 第十步：同分文档的顺序从哪来

Sort 产出的桶内，文档按「哪个值先被迭代器吐出」排列，而值顺序由 facet 键的字节序决定（数值用 `OrderedF64Codec` 编码保证浮点可比）。同一值桶内的文档顺序由位图里的文档号决定，不是相关性——Sort 规则把相关性桶整个重排成了值顺序。如果同一值下还有后续规则（比如 Proximity），那些规则会在值桶内继续细分；如果没有，位图里的文档号顺序就是最终顺序。这是「按价格排序后，同价商品顺序不稳定」的根源——要稳定次序得再加一个排序字段作为次级规则。

<figure class="wiki-viz" data-viz="meilisearch-sort-config-deny-flow" data-kind="flow-chart" data-title="sort 请求的两道入口校验：规则缺失与字段未声明的拒绝分支"></figure>

## 一次操作里数据怎么变

看一次具体搜索。索引里有四篇商品文档：`id=1 {price: 30, name: "耳机A"}`、`id=2 {price: 10, name: "耳机B"}`、`id=3 {price: 30, name: "耳机C"}`、`id=4 {name: "耳机D"}`（没有 `price`）。请求是 `q="耳机"`，`sort=["price:asc"]`，`rankingRules` 包含 `words`、`sort`、`proximity`。`price` 已声明进 `sortable_fields`。

**写期。** `FacetedDocidsExtractor` 把 `price` 的值按文档抽进 `facet_id_f64_docids`：`(fid=price, level, 10) → {2}`、`(fid=price, level, 30) → {1, 3}`。`id=4` 没写任何键。

**入口校验。** `check_sort_criteria` 先确认 `rankingRules` 含 `Criterion::Sort`，再用 `is_faceted("price", sortable_fields)` 确认声明存在。两道门都过，进引擎。

**规则编译。** `resolve_sort_criteria` 见 `AscDesc::Asc(Member::Field("price"))`，造 `Sort::new(..., "price", true)`。`must_redact` 查 `displayed_fields`：若 `price` 在显示列表里，得 `false`。

**Words 先切桶。** 四篇文档都命中「耳机」，进同一个最高相关性桶，universe 是 `{1,2,3,4}`。这个 universe 传给 Sort。

**Sort 建迭代器。** `field_id` 查到，`ascending_facet_sort` 从 `facet_id_f64_docids` 按值升序建迭代器；`facet_id_string_docids` 里 `price` 没值，迭代器为空。两个 chain 起来。

**吐桶。** 第一个 `next_bucket` 取值 10 的桶，位图 `{2}`，与 universe 求交后还是 `{2}`，附 `ScoreDetails::Sort { value: 10 }`。第二个取值 30 的桶 `{1,3}`。第三个迭代器耗尽，兜底桶 `value: Null`、candidates `{4}`。三个桶拼起来的顺序是 `2 → 1,3 → 4`。

**后续规则。** Proximity 在每个值桶里再看「耳机」的位置邻近度；`id=1` 与 `id=3` 若邻近度不同，桶内顺序会被细分。但 `id=2` 永远排在它们前面——Sort 的档位高于 Proximity。

**换成降序。** 请求改 `price:desc`，`descending_facet_sort` 用 `get_last_facet_value` 与 `rev_range` 反向扫，桶顺序变成 30 → 10 → Null，结果 `1,3 → 2 → 4`。

**换成未声明字段。** 若请求改成 `sort=["rating:desc"]` 而 `rating` 不在 `sortable_fields`，`is_faceted` 返回 false，`check_sort_criteria` 直接返回 `InvalidSearchSortableAttribute`，请求在进引擎前被拒，带 `valid_fields` 让用户知道该声明哪些字段。

**换成规则缺失。** 若 `rankingRules` 里删掉 `sort` 但仍传 `sort` 参数，第一道门就返回 `SortRankingRuleMissing`——不会静默忽略排序参数。这是刻意的严格：用户显式要求了排序，引擎不能假装没看见。

**换成两个排序字段。** 若请求是 `sort=["price:asc","rating:desc"]`，`resolve_sort_criteria` 会造两个 `Sort` 实例压进规则链。它们不是「一次比较两列」，而是漏斗式叠加：第一个实例先把 universe 按价格切成 10、30、Null 三桶，第二个实例再在每一桶内部按 rating 继续切。于是 30 这一桶里的 `id=1`、`id=3` 会因为 rating 值不同而被再次分出先后，而不是停留在文档号顺序。同名字段则被 `sorted_fields` 这个 `HashSet` 去重——先出现的方向生效，后面的同字段声明被 `continue` 跳过。

**两次吐桶之间 universe 变了怎么办。** `Sort` 的 `next_bucket` 每次都执行 `bucket.candidates &= universe`：当前面的规则（尤其是 `Distinct`）在两次调用之间从 universe 里移走了文档，这一行保证吐出的桶不含已被剔除的 id。源码注释承认这是已知的性能改进点而非正确性缺陷——迭代器仍会把已剔除文档所在的整组解出来，只是求交后丢掉，没有据此跳过后续组的读取。

**多值字段只出现一次。** 假想文档里 `colour` 同时有 blue 与 red，`ascending_facet_sort` 的文档注释说明它只在 blue 那一组返回该文档——一位文档一旦被某个值组吐出，就不会再在后面的值组出现。这是 `AscendingFacetSort` 栈里「把已返回文档从父候选扣掉」的直接结果：排序不会让一篇文档在结果里出现两遍。

## 关键取舍

### 值桶 vs 全量重排

Sort 用 facet 库按值分桶而不是对候选做比较排序。收益是排序成本与「不同值的数量」相关，而非与候选数成对数关系，且能天然支持后续规则在桶内细分。代价是同值文档内部没有相关性次序——「按价格排序后同价商品谁在前」由文档号决定。这是把「稳定排序」的责任推给了业务层（加次级排序字段）。

### 严格校验 vs 宽容降级

`check_sort_criteria` 对没声明的字段和缺失的规则都直接报错，而不是忽略排序参数返回相关性结果。收益是用户配置错误能立刻发现；代价是动态场景下（比如用户随便传字段）需要在调用侧先做字段白名单过滤。Meilisearch 选择把正确性放在便利性前面——搜索结果顺序错了很难被用户察觉，报错反而更安全。

### 列式预计算 vs 查询期取值

可排序字段的值在写期就被抽进 facet 库，查询期只读排好序的列。收益是排序快、与过滤复用同一套库；代价是每次调整 `sortable_fields` 都要触发后台重索引，且多存一份列式数据。对搜索「写少读多」的负载，这是正确的取舍。

### 兜底 Null 桶 vs 丢弃无值文档

没有该字段值的文档被收进 `Value::Null` 桶而不是从结果里删掉。收益是排序不改变召回——用户搜「耳机」不会因为有篇文档没填价格就看不到它；代价是这些文档的次序不稳定（位图顺序）。这与 Proximity 的兜底边是同一种设计哲学：排名规则只调整顺序，不裁剪集合。

### 打码值 vs 直接隐藏

`must_redact` 选择把隐藏字段的排序值以 `redacted: true` 的形式保留在结果详情里，而不是完全不输出。收益是调用方还能看到「这篇文档是按什么值排的」的轮廓，便于调试；代价是分数详情里出现一个被脱敏的占位值，需要前端理解 `redacted` 语义。

## 边界与常见误解

**误解一：以为 Sort 会把所有命中文档按价格重排。** 它只在当前 universe 内重排；更高相关性档位的文档不会被便宜的低相关文档顶替。要让价格完全主导，必须把 `sort` 挪到规则链更前面。

**误解二：以为任何字段都能排序。** 不行。字段必须声明进 `sortable_fields`，且 `rankingRules` 里要有 `sort`，否则分别报 `InvalidSearchSortableAttribute` 与 `SortRankingRuleMissing`。

**误解三：以为嵌套字段要单独声明。** 不必。`is_faceted_by` 让声明 `dog` 覆盖 `dog.race`、`dog.race.bouvier` 等子路径——但 `chien` 不匹配 `chat`，因为要求后面是点号或结束。

**误解四：以为没有排序值的文档会被过滤掉。** 不会。它们进最后一个 `Value::Null` 桶，排在所有有值桶之后，但仍然会出现在结果里。

**误解五：以为 `sort` 参数会被算进 ranking score。** 不会。设计文档明确 sort 不参与 `Rank::merge`；`ScoreDetails::Sort` 是可解释性详情，不是打分输入。

**误解六：以为同值文档会按相关性排。** 不会。同值桶内的顺序由位图里的文档号决定。想要稳定次序得加第二个排序字段，让 Sort 规则再切一层桶。

**误解七：以为数值和字符串值混在一起时按某种统一顺序排。** 实现上 `number_iter.chain(string_iter)` 让数值桶整体先于字符串桶，这是编码层的分派结果，不是用户可配置的规则。

**误解八：以为排序值在查询期从文档 JSON 里取。** 不是。值在写期由 `FacetedDocidsExtractor` 抽进 `facet_id_f64_docids` / `facet_id_string_docids`，查询期只读列式库。`sortable_fields` 改动会触发重索引正是这个原因。

**误解九：以为 `redacted: true` 表示排序失败。** 它只表示字段不在 `displayed_fields` 里，值在结果详情中打了码，排序本身照常生效。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/milli/src/search/new/sort.rs` | `Sort` / `start_iteration` / `next_bucket` / `end_iteration` / `must_redact` | 规则主体：建值迭代器、吐桶求交、兜底 Null 桶、打码判定 |
| `crates/milli/src/search/new/mod.rs` | `check_sort_criteria` / `resolve_sort_criteria` / `Criterion` | 两道入口校验与请求字段到规则实例的编译 |
| `crates/milli/src/search/facet/facet_sort_ascending.rs` | `ascending_facet_sort` / `AscendingFacetSort` / `get_first_facet_value` / `get_highest_level` | 升序值迭代器的栈推进与起始边界 |
| `crates/milli/src/search/facet/facet_sort_descending.rs` | `descending_facet_sort` / `DescendingFacetSort` / `get_last_facet_value` | 降序值迭代器的反向扫描与上界 |
| `crates/milli/src/error.rs` | `InvalidSearchSortableAttribute` / `SortRankingRuleMissing` | 字段未声明与规则缺失两类用户错误 |
| `crates/milli/src/lib.rs` | `is_faceted` / `is_faceted_by` | 嵌套字段的可排序判定 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/milli/src/search/new/sort.rs` 与 `crates/milli/src/search/facet/facet_sort_ascending.rs` 是本页所有符号的出处。
- [Meilisearch 官方文档：排序与 sortableAttributes](https://www.meilisearch.com/docs/reference/api/settings#sortable-attributes)：可排序字段声明与 `sort` 排名规则的配置说明。
- [Meilisearch 官方文档：自定义排序](https://www.meilisearch.com/docs/learn/fine_tuning_results/sorting)：请求里 `sort` 参数的用法与多字段排序语义。

## 与主核 / AI 的关系

主核 `engine/db/` 的排序按 BM25 单公式给出闭式分数，没有「声明可排序字段后按列重排」这条通路；meilisearch 把排序做成规则链上的可插拔规则，并把值预算到写期列式索引。三点对 agent 工程尤其值得借用。

1. **把「业务排序」建成可插拔的规则，而不是硬编码进相关性公式。** Sort 实现统一 trait、按配置顺序插入规则链，用户可以调序或移除。agent 设计排序管线时，同样应让「相关性」「业务权重」「时间衰减」各自成为独立环节，而不是揉成一个不可分解的分数。

2. **把校验前置并给出可操作的错误信息。** `check_sort_criteria` 把「字段没声明」「规则没配置」两类错误在入口拦下，还附上有效字段清单。agent 生成带配置驱动的检索服务时，也应在请求入口做白名单校验并回传「可以改成什么」，而不是让错误配置静默产出错误顺序。

3. **预计算列式值 + 兜底桶，换取可控延迟与不丢召回。** 值在写期铺列、查询期顺序扫描，无值文档由 Null 桶兜底——这套组合让排序既快又不改变结果集合。agent 在需要按结构化字段重排候选时，也应把「排序键预计算」与「缺失值不剔除」作为默认设计，而不是查询期回源、缺值即丢。

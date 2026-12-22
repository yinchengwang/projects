---
project: meilisearch
feature: distinct-dedup-field
title: Distinct 去重：distinctAttribute 的 best 先到、excluded 位图与多处重复应用
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/search/new/distinct.rs
    symbols: [DistinctOutput, apply_distinct_rule, distinct_single_docid, facet_value_docids, facet_number_values, facet_string_values, facet_values_prefix_key, distinct_fid]
  - path: crates/milli/src/search/new/bucket_sort.rs
    symbols: [bucket_sort, maybe_add_to_results, distinct_single_docid, apply_distinct_rule]
  - path: crates/milli/src/search/mod.rs
    symbols: [Search, resolve_query, merge_partial_results, execute_single_search]
  - path: crates/milli/src/search/hybrid.rs
    symbols: [ScoreWithRatioResult, merge, distinct_single_docid]
  - path: crates/milli/src/index.rs
    symbols: [distinct_field, put_distinct_field, delete_distinct_field, DISTINCT_FIELD_KEY]
  - path: crates/meilisearch-types/src/settings.rs
    symbols: [Settings, distinct_attribute]
  - path: crates/meilisearch/src/search/mod.rs
    symbols: [SearchQuery, prepare_search, perform_search]
---

# Distinct 去重：distinctAttribute 的 best 先到、excluded 位图与多处重复应用

## 先讲个场景

你在做一个商品聚合搜索：同一个型号（`sku`）有三条记录，分别来自三个商家、描述和属性略有差异。你希望结果里每个 `sku` 只出现一条，于是设了 `filterableAttributes: ["sku"]`、`distinctAttribute: "sku"`。

结果是：每个 `sku` 确实只出现一次。但你又发现两件事。第一件，留下的那条不一定是「相关度最高」的：同一 `sku` 的三条里，如果它们在排名规则下落入不同桶，先被遍历到的那个桶里的那篇会留下，后面桶里的同 `sku` 文档直接消失；若它们本来就在同一个桶里，留下的则是内部 docid 最小的那篇，而不是分数最高的。第二件，你在请求里临时传 `distinct: "brand"` 想覆盖索引设置，却返回了 `invalid_search_distinct`——必须先在 `filterableAttributes` 里也把 `brand` 声明为可过滤，覆盖才生效。

更微妙的是那次混合检索：同样的 `distinctAttribute` 设置，最后结果里某一 `sku` 留下的竟是向量路那篇。原因并不难猜——`distinct` 的去重并不是一个「在最后把结果列表扫一遍」的过滤器；它在 `bucket_sort` 的每一桶落袋时、在 `hybrid` 两路归并时、在动态规则的 `merge_partial_results` 时各自被应用一次，每次都是「谁先到谁赢」。这一页把这条链路从 `distinctField` 的设置解析讲到那三处独立的 `distinct_fid`。

## 一句话职责

`distinct` 去重让结果集中同一字段值的文档只保留最先被遍历到的那一篇：`bucket_sort` 在桶落袋时用 `apply_distinct_rule` 保留每值的首个候选、把同值的全部文档并从 `all_candidates`/后续规则的 universe 里扣掉；`hybrid::merge` 与 `merge_partial_results` 各自再调 `distinct_single_docid`，用 `excluded_documents`/`indistinct` 位图做同样的「先到保留」。

## 机制是什么

### 先到保留，不是按分保留

`apply_distinct_rule` 的核心是 `for docid in candidates { if excluded.contains(docid) { continue; } distinct_single_docid(..., docid, &mut excluded)?; remaining.try_push(docid)... }`。`candidates` 是 `RoaringBitmap`，迭代顺序是 docid 升序，所以**同一个桶内**哪篇留下只取决于内部文档号——不是分数。跨桶时，哪个桶先被 `bucket_sort` 落袋，桶内那篇就成为该值的「首见」。`tests/distinct.rs` 的模块注释把规则写成三条：不返回重复值；每个值只出现「按搜索规则最好的那篇」；没有去重字段值的文档不受去重约束。

### 一是「同值全量」，不是「同桶全量」

`distinct_single_docid` 对一篇文档的每个值查倒排：字符串值走 `facet_id_string_docids`，数值走 `facet_id_f64_docids`，按 `FacetGroupKey { field_id, level: 0, left_bound: 值 }` 取回该值的位图后整体 `|=` 进 `excluded`。所以被吸收的不只是当前桶里那几篇，而是**全索引**中所有拥有该值的文档——库里有 50 篇 `sku=K7`，一篇被收录后另外 49 篇在后续任何桶里都会被 `excluded.contains` 拦掉。

### 无值文档不受约束

对没有该字段值的文档，`facet_string_values` 与 `facet_number_values` 都返回空迭代器，`excluded` 不增长，它自己自然通过 `contains` 检查进 `remaining`。所以多个缺失值的文档能全部留在结果里，`verify_distinct` 的辅助函数正是对 `"__does_not_exist__"` 跳过唯一性断言。

没有该字段值的文档为什么能重复，换一层说：测试数据里 `letter` 缺失的文档在 `collect_field_values` 里读出 `"__does_not_exist__"` 这个占位串；`verify_distinct` 对它显式 `continue`，因为去重只约束「字段确实存在且有值」的文档。这个约定与 `apply_distinct_rule` 的文档注释一致——「if the field does not exist, it is considered unique」。「字段不存在」有两种含义都在这里体现：字段映射里找不到时整条去重停用；字段映射里有它但某篇文档没填值时，只有那篇文档不去重。

### 字段必须可过滤

`crates/milli/src/search/mod.rs` 的 `Search::execute` 在开头就检查 `self.distinct`：字段必须在 `filterable_attributes_rules` 里匹配为 `is_filterable()`，否则构造 `UserError::InvalidDistinctAttribute`（HTTP 映射为 `invalid_search_distinct`）。`distinct_fid` 则更宽松：字段名不在 `fields_ids_map` 里时返回 `None`，去重静默关闭——前者是显式请求错误的路径，后者是「字段名根本不存在」的退化路径。索引级 `distinct_attribute` 设置在 `crates/meilisearch-types/src/settings.rs` 的 `Settings` 里是 `Setting<String>`，写入 main 库的 `DISTINCT_FIELD_KEY`（读写走 `distinct_field` / `put_distinct_field` / `delete_distinct_field`）。

为什么把校验放在 `execute` 而不是 `distinct_fid`：校验需要拿到 `filterable_attributes_rules`（`index.filterable_attributes_rules(ctx.txn)?`）并使用 `matching_features` 计算 `valid_patterns` 与 `hidden_patterns` 来构造错误详情，而 `distinct_fid` 是个轻量函数、被四处调用，每次重复算这些太重。因此请求级校验只在 `execute` 的最前面做一次，后面各层只拿已经校验过的字段名去解析 `FieldId`。

### excluded 不只减桶，还减后续规则

`maybe_add_to_results` 里拿到 `DistinctOutput { remaining, excluded }` 之后：`remaining` 进入结果收集，`excluded` 被从**每一个** `ranking_rule_universes`（包括还没遍历到的下层规则）与 `all_candidates` 里减去。这意味着被去重判定排除的文档不会在后续规则里被再次切成候选，估算总数用的 `all_candidates` 也随之变小。`maybe_add_to_results` 在末尾执行 `*all_candidates |= &candidates`——先用参数 `candidates`（全体）后减 `excluded`，所以最终 `all_candidates` 是「减完被吸收的」那个集合。

<figure class="wiki-viz" data-viz="meilisearch-distinct-dedup-field-resolve-flow" data-kind="flow-chart" data-title="distinct 字段解析：查询 distinct 覆盖索引 distinctAttribute，可过滤校验失败则拒绝"></figure>

## 数据结构长什么样

### DistinctOutput 两张位图

`crates/milli/src/search/new/distinct.rs` 的 `pub struct DistinctOutput { remaining: RoaringBitmap, excluded: RoaringBitmap }`。`remaining` 文档注释定义为「from candidates, kept one element for each distinct value inside the given field; if the field does not exist, considered unique」；`excluded` 是「all docids that contain a value for the given field that occurs in the given candidates」。两者互斥且并集覆盖输入候选（不含无值文档的特殊路径下）。它只是返回值，函数本身无状态。

### FacetGroupKey 与两份倒排数据库

`facet_value_docids` 查询的键是 `FacetGroupKey { field_id, level: 0, left_bound: facet_value }`——`level` 写死 0 表示只取逐值的叶子桶，不取分级聚合桶。字符串与数值分属两个数据库：`index.facet_id_string_docids`（值类型 `Str`）与 `index.facet_id_f64_docids`（值类型 `BytesRef`）。`distinct_single_docid` 对两个数据库各循环一次，把命中的位图 OR 进 `excluded`。

`level: 0` 这一点值得单独说明：facet 倒排库在 `facet_id_string_docids` 与 `facet_id_f64_docids` 里以「层级」组织同一字段的值分布——高层是分组桶（区间），低层是具体值。去重查的是「某个确切值有哪些文档」，因此必须取 `level: 0` 的精确桶；高层聚合桶的位图会包含一整段区间的文档，用错了会把不相干的文档也吸收进去。这也解释了为什么 `facet_value_docids` 走的是 `Database<FacetGroupKeyCodec<BytesRefCodec>, FacetGroupValueCodec>` 的 `.get(...)` 点查，而不是前缀扫描。

### 从文档反查到值：前缀键

`facet_number_values(docid, field_id, index, txn)` 与 `facet_string_values(...)` 都是「给定字段号与文档号、取该文档在该字段的全部值」的前缀迭代器：键由 `facet_values_prefix_key(field_id, docid)` 生成——`distinct.to_be_bytes()` 与 `id.to_be_bytes()` 拼成 6 字节前缀（`FID_SIZE = 2`、`DOCID_SIZE = 4`），在大端字节序下 `prefix_iter` 就能连续命中同一文档同一字段的所有值。一个字段可以有多个值（数组或重复），所以是迭代器而不是单值。

函数签名里这两个迭代器的类型也用到了 `FieldDocIdFacetCodec<BytesRefCodec>` 之类的复合 codec：数值库用 `BytesRefCodec`，字符串库用 `Str`。同一篇文档若 `letter` 字段出现多次（或在数组中多值），`facet_string_values` 会返回多个条目，`distinct_single_docid` 的 `for` 循环会把每个值的位图都 `|=` 进 `excluded`——这是数组字段去重比单值文档更「重」的原因，也是模块注释里注明「数组 + distinct 已知不正确」的背景。

### 配置侧：请求字段与索引设置

请求侧 `SearchQuery.distinct: Option<String>`（deserr 校验 `InvalidSearchDistinct`），`prepare_search` 里 `if let Some(distinct) = &query.distinct { search.distinct(distinct.clone()); }`；milli 的 `Search.distinct: Option<String>` 由 setter `distinct` 写入。索引侧 `distinct_field(rtxn) -> heed::Result<Option<&str>>` 读 `main_key::DISTINCT_FIELD_KEY`，`put_distinct_field(wtxn, distinct_field)` 写、`delete_distinct_field` 删。

请求级字段与索引级字段的优先级也容易记混：`SearchQuery.distinct` 是 `Option<String>`，`prepare_search` 只在 `Some` 时调 `search.distinct(...)`；所以「请求未带 distinct」等价于「沿用索引的 distinctAttribute」，「请求带了 distinct: null」同样是 `None`——HTTP 层的 `deserr` 把它反序列化为 `None`。若请求想「临时关闭」索引级设置，没有专门的空串语义；`distinct: ""` 会作为字段名去查 `fields_ids_map`，找不到就返回 `None`（关闭）。显式请求一个真实字段名才会覆盖索引设置。

### 三个调用方各自的状态位图

`bucket_sort` 不用状态位图，每次 `apply_distinct_rule` 是一次性函数返回两张位图；`hybrid::ScoreWithRatioResult::merge` 用 `excluded_documents: RoaringBitmap` 跨两路累积；`Search::merge_partial_results` 用 `indistinct: RoaringBitmap` 跨多个 `partial_results` 累积。三者语义相同，都是「已见同值的全部文档号」。

<figure class="wiki-viz" data-viz="meilisearch-distinct-dedup-field-three-layers-graph" data-kind="graph-relate" data-title="去重的四层调用关系：bucket_sort 落袋、hybrid 归并、动态规则汇总"></figure>

## 怎么实现的

### 第一步：execute 入口的可过滤校验

`crates/milli/src/search/mod.rs` 的 `Search::execute` 开头：`if let Some(distinct) = &self.distinct { let filterable_fields = ctx.index.filterable_attributes_rules(ctx.txn)?; let matched_rule = matching_features(distinct, &filterable_fields); ... if !is_filterable { return Err(Error::UserError(UserError::InvalidDistinctAttribute { field: distinct.clone(), valid_patterns, hidden_patterns, matching_rule_index })) } }`。这一段只对「请求显式带 distinct」做，即不校验索引级 `distinct_attribute`——后者是配置时由设置校验负责的。

### 第二步：distinct_fid 的优先序

`distinct_fid(query_distinct_field, index, rtxn, fields_ids_map)`：先 `match query_distinct_field { Some(d) => Some(d), None => index.distinct_field(rtxn)? }`，拿到字段名后再 `fields_ids_map.id(field)` 得 `Option<FieldId>`。查询级 distinct 覆盖索引级 distinctAttribute。如果字段名在 schema 里找不到，返回 `None`——后续所有去重分支都因 `distinct_fid == None` 而整段跳过。

### 第三步：bucket_sort 入口解析一次

`bucket_sort` 开头 `let distinct_fid = distinct_fid(distinct, ctx.index, ctx.txn, ctx.fields_ids_map)?;`。它同时用于两处：空 `ranking_rules` 分支的早返回（`if ranking_rules.is_empty() { if let Some(distinct_fid) = distinct_fid { 逐个 docid 调 distinct_single_docid ... } }`）——此时没有排序规则，按 universe 的位图序去重；以及正常路径里作为参数传入 `maybe_add_to_results`。

### 第四步：桶落袋里的 apply_distinct_rule

`maybe_add_to_results` 第一句就是 `let candidates = if let Some(distinct_fid) = distinct_fid { let DistinctOutput { remaining, excluded } = apply_distinct_rule(ctx, distinct_fid, &candidates)?; for universe in ranking_rule_universes.iter_mut() { *universe -= &excluded; } *all_candidates -= &excluded; remaining } else { candidates.clone() };`。之后 `*all_candidates |= &candidates`、`distinct.is_empty()` 检查、按 `cur_offset`/`from` 做 offset 跳过，最后 `valid_docids.extend_from_slice(&candidates)` 与 `valid_scores.extend(repeat_n(ranking_rule_scores.to_owned(), candidates.len()))`。注意 offset 的跳过是在去重后做的——去重掉的文档不占 offset 名额。

### 第五步：distinct_single_docid 的两个倒排库

`distinct_single_docid(index, txn, field_id, docid, excluded)`：先 `for item in facet_string_values(docid, field_id, index, txn)? { let ((_, _, facet_value), _) = item?; if let Some(facet_docids) = facet_value_docids(index.facet_id_string_docids.remap_types(), txn, field_id, facet_value)? { *excluded |= facet_docids; } }`；再对 `facet_number_values` 与 `index.facet_id_f64_docids` 做同样处理。每个值都做一次 `level: 0` 的点查，命中位图就 OR 进 `excluded`。

### 第六步：空排名规则下的特例路径

`bucket_sort` 里 `if ranking_rules.is_empty()`：若有 `distinct_fid`，遍历 `universe` 的 docid，遇 `excluded.contains(docid)` 跳过，否则 `distinct_single_docid` 扩展 excluded 并 `results.push(docid)`；`all_candidates = universe - &excluded` 后再 `extend(results)`——把被保留的结果加回候选估算，然后 `drain(..from)` 丢掉 offset 前面的部分。这条分支与正常路径等价但写得更直接，对应测试 `test_distinct_placeholder_no_ranking_rules`。

### 第七步：hybrid 的两路归并去重

`crates/milli/src/search/hybrid.rs` 的 `ScoreWithRatioResult::merge` 开头 `let distinct_fid = distinct_fid(distinct, index, rtxn, fields_ids_map)?;`；`let mut excluded_documents = pinned_doc_ids.clone();`。归并循环里对每篇 `docid`：`if !excluded_documents.insert(docid) { return None; }`（首次见到返回 true 才会继续）；若 `Some(distinct_fid)` 再调 `distinct_single_docid(index, rtxn, distinct_fid, docid, &mut excluded_documents)`。归并顺序是 `compare_scores(left, right).is_ge()` 的「大分先出」——分数高的那路先到，因此混合检索下「最优文档」由加权分数比较决定。

### 第八步：merge_partial_results 的再次去重

`crates/milli/src/search/mod.rs` 的 `merge_partial_results` 用于动态规则（`Scale`）把搜索拆成多个 `PartialSearchResult` 后的合并。它先 `candidates = MultiOps::union(partial_results.iter().map(|(r, _)| &r.candidates))`，再 `let distinct_fid = distinct_fid(self.distinct.as_deref(), ctx.index, ctx.txn, ctx.fields_ids_map)?`；`indistinct: RoaringBitmap` 在遍历 `organic_it` 时逐个 id 判断 `indistinct.contains(id)` → 跳过，否则 `distinct_single_docid` 扩展。最后 `candidates -= &indistinct`，再把 `pins` 里的文档插回 `candidates`。注释写明「also reapplies distinct because any sharded application must happen here again」。

### 第九步：pin 的去重豁免

`merge_partial_results` 末尾：`for PinDoc { id, .. } in &pins { candidates.insert(*id); }`，注释写着「pinned docs are always in candidates ... pinned docs could be indistinct docs, we decide to always pin them anyway」。去重与固定位置冲突时 pin 优先——被 pin 的文档无论其去重值是否已出现，都会出现在结果里。`hybrid` 的 `merge` 也先提取 pins 再按分数归并，最后 `merge_pins_into_page` 把 pin 插回页内。

### 第十步：merge_partial_results 的 distinct 与 offset/limit 顺序

`merge_partial_results` 里 `distinct_single_docid` 在 `kmerge_by` 的 `filter_map` 里逐条调用，结果的 `skip(self.offset).take(self.limit)` 在其之后——去重发生在暂存阶段、切片发生在暂存之后。这与 `bucket_sort` 里「offset 跳过去重结果」不同序：bucket_sort 是先算 `from - cur_offset` 再切，merge_partial_results 是全部去重后再 `itertools::merge_join_by` 按 pin 位置与 `rank` 跳过。两条路径都保证 `pins` 与去重冲突时 pin 不被过滤。

### 第十一步：与评分策略的交互

`ScoringStrategy` 对去重的影响体现在「先到」的桶大小：`Detailed` 下桶切得细，`Skip` 下如果 `next_bucket.candidates.len() <= 1` 会提前收下整桶，导致同一 `distinct` 值的多篇文档可能被并进同一个桶，`apply_distinct_rule` 只在桶内按 docid 序取首个——留下的是内部 docid 最小的而不是「分数最高的」。源码在 `bucket_sort` 的 Skip 分支注释承认优化不一定正确。

<figure class="wiki-viz" data-viz="meilisearch-distinct-dedup-field-buckets-machine" data-kind="step-machine" data-title="distinctAttribute=letter 时的一轮桶排序：first-in 保留、excluded 扩展、同值后到者被跳过"></figure>

## 一次操作里数据怎么变

索引有 9 篇文档：`letter=A` 的 id0、id1、id3、id5（分数各异），另有 id2 `B`、id4 `C`、id6 没有 `letter` 字段。搜索 `distinct: "letter"`、默认排名规则。

**入口。** `Search::execute` 检查 `letter` 在 `filterable_attributes_rules` 里、可过滤。`distinct_fid` 读到 `letter` 的 `FieldId`。

**排序与桶。** 默认排名规则把候选切成若干桶——假设 id0 与 id2 都命中全部词落进第一桶 `{0, 2}`，id1、id3 在只命中一半词的桶 `{1, 3, 5}`，id4 在第三桶，id6 在末尾。

**第一桶 maybe_add_to_results。** `apply_distinct_rule(ctx, letter, {0,2})`：遍历 docid 0 → 不在 excluded，`distinct_single_docid` 查 `letter="A"` 的 `facet_id_string_docids` 位图得 `{0,1,3,5}`，`excluded = {0,1,3,5}`，`remaining = {0}`。下一个 docid 2 → 不在 excluded，查 `letter="B"` 得 `{2}`，`excluded = {0,1,2,3,5}`，`remaining = {0,2}`。此后 `*universe -= excluded`、`*all_candidates -= excluded`；桶内两篇分别留下一个值，于是 A 的代表是 id0。

**第二桶更微妙。** `candidates = {1,3,5}`：id1 的 `excluded.contains(1)` 为真，直接跳过；id3、id5 同样被跳过。整桶在 `apply_distinct_rule` 之后 `remaining` 为空——这一桶的文档全部被之前的 A 吸收。`maybe_add_to_results` 末尾处理 `candidates.is_empty()` 时早返回，不追加任何文档。所以 A 只留下 id0；即使 id1、id3、id5 的分数可能更高、或者它们在别的规则下更好，也不改变先到顺序。

**没有 letter 的文档。** 遇到 id6（若它在某个桶里）：`facet_string_values` 与 `facet_number_values` 都空，excluded 不变，id6 进 remaining——它被保留。多个无值文档也全部保留。

**带 offset 的分页。** 若 `from = 1`（跳过 1 篇）：第一桶 `cur_offset = 0 < from = 1`，`apply_distinct_rule` 后 remaining `{0,2}` 正好跨过 1，`from - cur_offset = 1`，`split_at(1)` 丢掉 `{0}`，留下 `{2}` 作为本页首条。可见去重先做、offset 后切——跳过的那个名额是去重后的名额，不是原始文档数。

**混合检索。** 若同时给 `hybrid: { semanticRatio: 0.5 }`，`execute_hybrid` 分别拿关键词结果与向量结果。两路各自有候选分数；`ScoreWithRatioResult::merge` 用 `excluded_documents` 跨两路记录已见同值文档。假设某 `sku=K7` 在向量路得分更高的那篇 id7' 与关键词路的 id7 同时出现，归并按 `compare_scores` 加权比较：加权分高的先出，先到的那篇保留。关键词路的 id7 再到时 `excluded_documents.contains(7)` 已为真而被过滤——混合下「谁先到」由加权分数定。

**动态规则。** 若 `dynamicSearchRules` 把搜索按 `Scale` 拆成多个 `partial_results`，`merge_partial_results` 同样先看 `indistinct.contains(id)` 跳过，否则扩展；`pinned` 文档即使与其他文档同值也强制保留在 `candidates` 里。

**把同一 `letter` 的 4 条并进同一个桶时会发生什么。** 如果 id0、id1、id3、id5 都命中全部查询词、都落在第一个桶里，`apply_distinct_rule` 只遍历一次 `{0,1,3,5}`：docid 0 不在 excluded，被收录进 remaining，`distinct_single_docid` 把 A 的所有文档 `{0,1,3,5}` 并进 excluded；随后 docid 1、3、5 全被 `excluded.contains` 拦住。最终 `remaining = {0}`——桶里四篇只留一篇，且留下的是 docid 最小者。`valid_docids` 只追加 id0，`valid_scores` 只追加一次深拷贝的明细；`excluded` 的 `{0,1,3,5}` 在之后的 `ranking_rule_universes` 减法里让 id1、3、5 不再出现在下层规则的候选里，`all_candidates` 也少了这四个号里未被保留的三个。

**如果同一个值先出现在不同桶。** 假设 id3 的分数比 id0 高、落进更靠前的桶：第一桶就只含 id3，`apply_distinct_rule` 把 A 的 `{0,1,3,5}` 并进 excluded 且 `remaining = {3}`。后续桶里的 id0、id1、id5 都会因 `excluded.contains` 被跳过。所以「哪个文档代表 A」在跨桶场景里由排名规则的桶序决定，同桶内才由 docid 定——这正是源码注释所说的「best document (according to the search rules)」与实现细节的差别所在。

## 关键取舍

### 为什么「先到」而不是「分数最高」

`apply_distinct_rule` 只做位图遍历与集合运算，没有为每个去重值维护「当前最佳文档」的堆或映射。好处是成本低——只需一张 `excluded` 位图与两次倒排点查；代价是「最佳」只对排序规则的先后负责，**桶内的次序由 docid 决定而非相关性**。在多数排序场景里同一桶内文档的相关性本来就相同（同一分数档），所以这个取舍影响很小；只有依赖精确分数位次的地方才会暴露。

### 为什么每次桶都要重算，而不是最后统一去重

`maybe_add_to_results` 对每个桶调用 `apply_distinct_rule`——即使前面桶已经吸收了一批 `excluded`。看似重复，但 `bucket_sort` 无法预知后续桶会带来哪些候选，最终列表是流式产生的；只能「每桶落袋时立即去重，并立刻缩减后续 universe」。`hybrid` 与 `merge_partial_results` 处理的是本轮去重语义下互相独立的局部结果，只能各自再跑一次同样的逻辑。源码注释把这叫「any sharded application must happen here again」。

### 为什么字段必须是 filterable

去重本质要按「字段值」查文档集合，而这正是 facet 过滤索引（`facet_id_string_docids`、`facet_id_f64_docids`）的职责——即「可过滤字段」才有值的倒排。把 `distinct` 限定在 `filterableAttributes` 里，复用过滤索引而不另建一套「去重索引」；代价是用户想临时按某字段去重时必须先声明 `filterableAttributes`，否则 `invalid_search_distinct`。

### 为什么用位图而不用哈希表

`excluded` / `excluded_documents` / `indistinct` 都是 `RoaringBitmap`，判断 `contains(docid)` 是 O(1) 且内存随文档数压得很紧；与 `universe`/`all_candidates` 的差集运算也是位图运算。这使「去重排除」能直接并进桶排序的 universe 算术里成为一次位减。

### 已知的取舍：数组字段与 exhaustive_number_hits

`tests/distinct.rs` 模块注释坦承两处未测/已知不正确的地方：`distinct + exhaustive_nbr_hits` 的组合、以及 `distinct` 字段为数组的情况。数组值意味着同一篇文档对多个值各贡献一次 `distinct_single_docid` 的「同值集合」，一篇含 `["A","B"]` 的文档与分别含 A、B 的两篇会互相吸收；`apply_distinct_rule` 的现行实现没有把「多值文档」与「单值文档」区别处理。`exhaustive_number_hits` 在 `execute_search` 末尾对 `all_candidates` 再做 `apply_distinct_rule`，与桶内已去重过的集合叠加时也可能与预期计数有偏差。

## 边界与常见误解

**误解一：去重会保留分数最高的一篇。** 不一定。`apply_distinct_rule` 按 `RoaringBitmap` 的 docid 升序遍历，同一桶内第一个遇到的文档被留在 `remaining`，其余被跳过。只有跨桶时，「哪个桶先落袋」才代表排名规则的偏好。

**误解二：`distinctAttribute` 设了就要在 `filterableAttributes` 里。** 设置在 `Settings` 里由单独校验；请求里显式传 `distinct` 时 `Search::execute` 才去查 `filterable_attributes_rules` 并在字段不可过滤时报 `InvalidDistinctAttribute`。两者是两套入口。

**误解三：没有该字段值的文档会被去掉。** 不会。无值的文档不被 `distinct_single_docid` 加入 `excluded`，因此全都保留。

**误解四：只在一处去重。** 去重代码在 `bucket_sort::maybe_add_to_results`、`bucket_sort` 的空规则分支、`hybrid::ScoreWithRatioResult::merge`、`Search::merge_partial_results` 四处出现，各自 `distinct_fid` 解析。混合或动态规则下四层会交错运行。

**误解五：pin 与去重冲突时去重优先。** `merge_partial_results` 注释明说 pinned docs 即使 indistinct 也「always pin them anyway」，并把 pin 插回 `candidates`；`hybrid::merge` 也先提取 `PinDoc` 再归并。

**误解六：`distinct` 只作用于最终结果列表。** `apply_distinct_rule` 返回的 `excluded` 会被从每个还没遍历的 `ranking_rule_universes`（含下层规则）与 `all_candidates` 里减去——它影响后续规则能看到的候选与估算总数，不只是最后截断列表。

**误解七：桶内去重与 offset 无关。** `maybe_add_to_results` 先 `apply_distinct_rule` 再处理 `cur_offset/from`：offset 跳过的是「去重后」的名额；被吸收的同值文档不占名额。

**误解八：`distinct` 字段必须是字符串。** 数值字段也支持：`distinct_single_docid` 同时查 `facet_id_string_docids` 与 `facet_id_f64_docids`，`facet_value_docids` 用 `FacetGroupKey { field_id, level: 0, left_bound }` 对两种倒排库用同一函数（泛型于 codec）。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/milli/src/search/new/distinct.rs` | `DistinctOutput` / `apply_distinct_rule` / `distinct_single_docid` / `facet_value_docids` / `distinct_fid` | 桶内去重、同值全量扩展、字段解析 |
| `crates/milli/src/search/new/bucket_sort.rs` | `maybe_add_to_results` / `bucket_sort` | 桶落袋处调用去重、减去 excluded、空规则分支 |
| `crates/milli/src/search/mod.rs` | `execute` / `merge_partial_results` | 可过滤校验、动态规则汇总时再应用 distinct |
| `crates/milli/src/search/hybrid.rs` | `ScoreWithRatioResult::merge` | 混检两路归并时用 `excluded_documents` 去重 |
| `crates/milli/src/index.rs` | `distinct_field` / `put_distinct_field` / `delete_distinct_field` | 索引级 distinctAttribute 的读写 |
| `crates/meilisearch-types/src/settings.rs` | `Settings.distinct_attribute` | 设置里的 `Setting<String>` 形态 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/milli/src/search/new/distinct.rs`、`crates/milli/src/search/new/bucket_sort.rs`、`crates/milli/src/search/new/tests/distinct.rs` 是本文断言与符号的出处。
- [Meilisearch 官方文档：distinct attribute](https://www.meilisearch.com/docs/learn/relevancy/distinct_attribute)：`distinctAttribute` 设置的语义与「每个字段值只保留一篇」的对外说明。
- [Meilisearch 官方文档：搜索参数](https://www.meilisearch.com/docs/reference/api/search)：请求里的 `distinct` 参数及 `invalid_search_distinct` 错误的条件。

## 与主核 / AI 的关系

主核 `engine/db/` 的检索没有一个「按某字段去重」的内置维度；meilisearch 把去重做成 `bucket_sort` 的桶级后处理并用一张 `excluded` 位图表达。对 agent 的检索与 RAG 工程有三点可借鉴。

1. **去重语义要写清「谁留下」。** `apply_distinct_rule` 的注释明说「keeps one element for each distinct value」，测试模块的注释写成「the best document (according to the search rules)」——而实现上同桶内是 docid 最小者。agent 召回多路结果做按 URL 或文档 ID 去重时，应显式规定「取分数最高」还是「先到保留」，并在代码里实现那个还没写进文档的 tie-break，别把 O(1) 位图查找误当相关性保证。

2. **用位图做「已见」集合，省内存也便于并进布尔运算。** `excluded`/`indistinct` 都是 `RoaringBitmap`，既能 `contains` 判重，又能与 `universe`、`all_candidates` 做差集。agent 做结果合并时用紧凑整数集合做「已见文档」，把排除直接并进候选集合的运算，而不是事后在最后一步过滤列表。

3. **每一层分片合并都要重新去重。** `merge_partial_results` 的注释「any sharded application must happen here again」提醒：动态规则或分片把一次搜索拆成多个局部结果后，全局去重必须在汇总处再跑一次；且 pin/固定位置这类「强制保留」要有明示的优先级（源码里是 pin 优先）。agent 设计分片检索或并行子查询后合并时，同样要把「去重在哪一层、谁覆盖谁」写进契约而不是隐式依赖调用顺序。

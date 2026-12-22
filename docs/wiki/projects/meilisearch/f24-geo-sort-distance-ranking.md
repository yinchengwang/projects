---
project: meilisearch
feature: geo-sort-distance-ranking
title: 地理排序与距离：RTree 最近邻缓存、haversine 距离归桶与 _geoDistance 展示字段
page_type: feature
schema_version: 2
refs:
  - path: crates/milli/src/search/new/geo_sort.rs
    symbols: [GeoSort, GeoSortParameter, fill_buffer, start_iteration, next_bucket, end_iteration]
  - path: crates/milli/src/documents/geo_sort.rs
    symbols: [GeoSortParameter, GeoSortStrategy, use_rtree, cache_size, fill_cache, next_bucket, geo_value, opposite_of, facet_number_values]
  - path: crates/milli/src/lib.rs
    symbols: [distance_between_two_points, lat_lng_to_xyz, GeoPoint, is_faceted]
  - path: crates/milli/src/score_details.rs
    symbols: [GeoSort, distance, partial_cmp, ScoreDetails]
  - path: crates/milli/src/index.rs
    symbols: [geo_rtree, put_geo_rtree, delete_geo_rtree, geo_faceted_documents_ids]
  - path: crates/milli/src/search/new/mod.rs
    symbols: [resolve_sort_criteria, get_ranking_rules_for_query_graph_search, check_sort_criteria, execute_search]
  - path: crates/meilisearch/src/search/mod.rs
    symbols: [prepare_search, insert_geo_distance, extract_geo_value, SearchQuery]
---

# 地理排序与距离：RTree 最近邻缓存、haversine 距离归桶与 _geoDistance 展示字段

## 先讲个场景

你在做一个「附近门店」页面。用户点了定位，前端发来 `sort: ["_geoPoint(31.23,121.47):asc"]`，希望最近的三家店排前面。Query 结果显示，最前面几条的 `_geoDistance` 是 12、48、90——单位是米，越远数值越大；可你打开 `_rankingScore` 一看，这些文档的分数并不随着距离单调减小，甚至完全一样。再往下翻，会出现一批没有 `_geoDistance` 的文档：它们排在所有有坐标的文档之后，但并没有消失。

更奇怪的事情发生在你给同一查询加上第二排序键 `sort: ["_geoPoint(...):asc", "score:desc"]`。同一栋楼里的三家店距离相同（同一个 `lat`/`lng`），本以为第二键会决定它们的先后，可结果里的顺序看起来只是按文档号。换到 `desc`，第二键又「恢复」了作用。而如果你把检索词也加上，只有命中词的文档才进入地理排序——没命中的店根本不出现在结果里。

这些现象都出自同一条规则：`GeoSort`。它不是一个「按距离给文档打分」的打分器，而是一条和其它排名规则一样、按轮次吐出候选桶的规则。这一页从「坐标怎么变成距离」讲到「缓存为什么会有两条取数路径」，再讲「桶何时成形、同距离为什么被拆开、无坐标的文档去了哪里」。

## 一句话职责

`GeoSort` 是一条 `RankingRule`：它在候选集上与索引里的地理位图求交，借助 `GeoSortParameter`（策略、桶上限、距离误差）按与目标点的球面距离把候选归成有序的桶，每个桶带一个 `ScoreDetails::GeoSort { target_point, ascending, value }`；距离值本身只用于比较与展示，不参与 `global_score` 的混进制折叠。

## 机制是什么

### 两条路：RTree 最近邻 vs 逐点 haversine

`crates/milli/src/documents/geo_sort.rs` 的 `GeoSortStrategy` 有三个变体：`AlwaysIterative(usize)`、`AlwaysRtree(usize)`、`Dynamic(usize)`，参数都是「缓存大小」。`use_rtree(candidates)` 是唯一的分岔口：前两者恒定地选迭代或 RTree，`Dynamic(i)` 当候选数 ≥ i 时选 RTree。默认 `GeoSortStrategy::Dynamic(1000)`，`GeoSortParameter::default()` 里另外两项是 `max_bucket_size: 1000` 与 `distance_error_margin: 1.0`。

`fill_cache` 拿到这两条路之一后，把候选按「离目标点的距离」填进 `cached_sorted_docids: VecDeque<(u32, [f64;2])>`，取满 `strategy.cache_size()` 条就停。`next_bucket` 只消费这个队列，不再关心它由谁产出——这是策略可替换的边界。

### RTree 路径：球面 xyz 与对跖点

`crates/milli/src/lib.rs` 的 `GeoPoint` 是 `rstar::primitives::GeomWithData<[f64;3], (DocumentId, [f64;2])>`：几何点是三维笛卡尔坐标，附带数据是文档号与原始经纬度。`lat_lng_to_xyz(coord)` 把 `[lat, lng]` 先转弧度，再算 `x = lat.cos()*lng.cos()`、`y = lat.cos()*lng.sin()`、`z = lat.sin()`——这就是球面单位向量。RTree 的 `nearest_neighbor_iter(&point)` 在三维空间里做最近邻枚举，距离比较变成了欧氏距离，比每次算大圆距离便宜得多。

`ascending` 时用 `lat_lng_to_xyz(&target_point)` 当查询点，命中候选就 `push_back`；`descending` 时改用 `opposite_of(target_point)`——`opposite_of` 把纬度取反，经度大于 0 减 180、否则加 180，得到对跖点——再 `push_front`。这样取到的顺序是「离对跖点越近的越远」，反向压栈后弹出时就成了「离目标点最远在前」。

### 迭代路径：缓存键排序

迭代版本先对每个候选 id 调 `geo_value(id, lat, lng, index, txn)` 取 `[lat, lng]`，然后 `documents.sort_by_cached_key(|(_, p)| distance_between_two_points(&target_point, p) as usize)`——注意距离被 `as usize` 取整后才参与排序，并且源码注释提醒「两次点之间距离计算很贵所以缓存结果」。这条路径是 O(n) 次 haversine + O(n log² n) 的缓存键排序（`sort_by_cached_key` 对每个元素只算一次键）。代价是内存里要装下全部候选的坐标，换来不依赖索引里的 RTree。

### 距离函数：haversine 与「米」

`distance_between_two_points(a, b)` 在 `lib.rs` 里实现为 `geoutils::Location::new(a[0], a[1]).haversine_distance_to(&b).meters()`，返回 f64 米数。它接收 `[lat, lng]` 顺序（纬度在前）。这个函数同时被三处使用：迭代路径排序、RTree 填充后的 `next_bucket` 距离比较、以及展示层 `insert_geo_distance` 写 `_geoDistance`。三处用的是同一个函数，所以迭代与 RTree 的最终顺序才有可能被测试断言为完全一致。

### 归桶：误差带与上限

`crates/milli/src/documents/geo_sort.rs` 的 `next_bucket` 每次循环从队首（asc）或队尾（desc）取一个 `(id, [lat,lng])`，先与 `geo_candidates & universe` 求交，若命中就算 `distance = distance_between_two_points(&target_point, &point)`。第一个点成为基准 `current_distance = Some((point, distance))`；后续点若 `(bucket_distance - distance).abs() > parameter.distance_error_margin` 就 `put_back` 回去并返回当前桶，否则并入当前桶。`current_bucket.len() == parameter.max_bucket_size` 时也立即返回。返回的代表点是**桶里第一个点**的坐标，即 `Some(point0)` 或 `Some(point)`——同一个桶里所有文档共享这个代表点在 `ScoreDetails::GeoSort.value` 里，所以一条桶内的文档明细里 `value` 完全相同。

### 没有坐标时的兜底桶

`next_bucket` 开头若 `geo_candidates & universe` 为空，直接返回 `(universe.clone(), None)`——所有剩余候选归入一个 `value: None` 的桶。缓存耗尽且候选也用完，同样返回 `(universe.clone(), None)`。`ScoreDetails::GeoSort::partial_cmp` 把 `None` 距离排在 `Some` 之前（对 asc 而言）、自证兜底桶落在所有有坐标桶之后。这与 snapshots 里 no-geo 文档的 `value: None` 一致。

### 与其它排名规则的关系

`crates/milli/src/search/new/mod.rs` 的 `resolve_sort_criteria` 在 `Criterion::Sort` 被遍历到时，把用户请求的每个 `AscDesc` 依次变成一条规则：`Asc(Member::Field(name))` → `Sort::new(..., true)`；`Asc(Member::Geo(point))` → 先取 `index.geo_faceted_documents_ids(txn)?` 再 `GeoSort::new(geo_param, geo_faceted_docids, point, true)`。`geo_sorted` 标志保证一个查询只建一条地理规则。同一个 `resolve_sort_criteria` 也用于 `Asc`/`Desc` 这类自定义规则路径——也就是说地理排序可以和字段排序自由组合成有序的规则链。

### 建索引一侧：RTree 与地理位图从哪来

`crates/milli/src/index.rs` 的 `geo_rtree` 从 `main` 库的 `GEO_RTREE_KEY` 读 `SerdeBincode<RTree<GeoPoint>>`；`put_geo_rtree` 写入、`delete_geo_rtree` 删除；`geo_faceted_documents_ids` 读独立的位图键。写入路径在 `update/new/merger.rs` 的 `merge_and_send_rtree`：对每批 GeoExtractorData 冻结后先 `remove(removed)` 再 `insert(inserted)`，同时维护 faceted 位图，最后 bincode 序列化进临时文件并 mmap。这就是查询时 `fill_cache` 能拿到「带坐标的文档 RTree」的来源——RTree 不是查询时临时建的，而是随索引一起持久化的。

<figure class="wiki-viz" data-viz="meilisearch-geo-sort-coordinate-distance-layout" data-kind="struct-layout" data-title="坐标到距离：_geo.lat/lng → geo_value → lat_lng_to_xyz → haversine → _geoDistance"></figure>

## 数据结构长什么样

### GeoSort<Q> 的全部字段

`crates/milli/src/search/new/geo_sort.rs` 的 `GeoSort<Q: RankingRuleQueryTrait>` 有九个字段：`query: Option<Q>`（每轮迭代时记下的查询）、`strategy: GeoSortStrategy`、`ascending: bool`、`point: [f64; 2]`（目标点 `[lat,lng]`）、`field_ids: Option<[u16; 2]>`（`_geo.lat` 与 `_geo.lng` 的字段号）、`rtree: Option<RTree<GeoPoint>>`（懒加载缓存）、`cached_sorted_docids: VecDeque<(u32, [f64; 2])>`（队首最近/最远）、`geo_candidates: RoaringBitmap`（索引里带 `_geo` 的文档号）、`max_bucket_size: u64`、`distance_error_margin: f64`。`query` 是 `Option` 是因为规则在迭代间隙里没有当前查询；`rtree` 是 `Option` 是为了避免 `AlwaysIterative` 或小集合时也把整个 RTree 进内存。

### GeoSortParameter 三件套

`GeoSortParameter { strategy: GeoSortStrategy, max_bucket_size: u64, distance_error_margin: f64 }`。默认值分别是 `Dynamic(1000)`、`1000`、`1.0`。这三个字段在 `Search::new` 里由 `GeoSortParameter::default()` 初始化，然后整块传给 `execute_search`/`execute_vector_search`；`crates/milli/src/search/mod.rs` 暴露了两个 `#[cfg(test)]` 的 setter：`geo_sort_strategy` 与 `geo_max_bucket_size`——测试用它们切换策略并断言两条路径结果一致；`distance_error_margin` 没有 setter，只能用默认值。

参数怎么流进规则也值得点明：`Search::new` 把 `GeoSortParameter::default()` 存进 `self.geo_param`，`execute_single_search` 把它沿 `execute_search(..., self.geo_param, ...)` 传进 `new::mod` 的 `get_ranking_rules_for_query_graph_search`，再经 `resolve_sort_criteria` 传给 `GeoSort::new`。也就是说 `GeoSortParameter` 是「一次搜索」级别的配置，所有由这次搜索的 `sort_criteria` 造出的 `GeoSort` 规则共享同一组 `strategy`/`max_bucket_size`/`distance_error_margin`——测试里 `geo_max_bucket_size(2)` 改的是 `self.geo_param`，所有地理排序一起受影响。

### GeoSort 分数结构

`crates/milli/src/score_details.rs` 的 `GeoSort { target_point: [f64; 2], ascending: bool, value: Option<[f64;2]> }`。`distance()` 用 `distance_between_two_points(&self.target_point, &value)` 现算距离。手写的 `PartialOrd`：方向不同直接 `None`；两边都是 `None` 距离则 `Equal`；`None` 对 `Some` 判 `Less`、`Some` 对 `None` 判 `Greater`；`Some` 之间比 f64 距离，`ascending` 时 `order.reverse()` 让更小距离成为更大值，`descending` 原序。

### 排序规则链里的位置

在默认排名链（`words`、`typo`、`proximity`、`attribute`、`sort`、`exactness`）里，`sort` 被 `resolve_sort_criteria` 展开成若干条目：字段升/降序各自建 `Sort`，`_geoPoint` 建 `GeoSort`。`check_sort_criteria` 在做之前先校验：`Criterion::Sort` 必须出现在索引 `criteria` 里，否则 `SortRankingRuleMissing`；`Member::Geo(_)` 必须要求 `sortable_fields` 包含 `RESERVED_GEO_FIELD_NAME`（即 `_geo`），否则 `InvalidSearchSortableAttribute`。`resolve_sort_criteria` 的 `geo_sorted` 布尔量防止同一查询出现两条地理规则。

排序与过滤在入口处的分工也在此处定型：`prepare_search` 把 `filter` 交给 `milli::Search` 的 `filtered_universe` 先求值成候选位图，把 `sort` 交给 `sort_criteria` 变成规则链。`GeoSort` 收到的 universe 因此已经是过滤后的集合；它自己的 `geo_candidates` 是另一张独立的地理位图，两者求交才得到一个桶的候选。这种「过滤先收、排序再切」的次序让「只看浦东、按离人民广场远近排」这类组合查询不需要地理索引感知过滤条件。

### 直方图：桶内文档的三种归类

同一个 `GeoSort` 规则返回的桶有且只有三种：**距离桶**（`value: Some(pt)`，桶内文档到目标点距离差在 `distance_error_margin` 内）、**上限截断桶**（同样是 `Some(pt)`，但桶在 `max_bucket_size` 处被切断，包含距离跨度可超过 margin 的文档）、**兜底桶**（`value: None`，无 `_geo` 的剩余 universe）。三类桶的 `ScoreDetails::GeoSort` 形态一致，差别只体现在 `value` 是否为 `None` 与桶里文档的距离分布，消费方无法从明细本身区分「这是一个同距离桶」还是「一个被截断的桶」——这正是它只用于展示与比较、不作为解释性证据的原因。

### GeoSort 规则的迭代生命周期

一条 `RankingRule` 的生命周期是 `start_iteration → next_bucket* → end_iteration`。对 `GeoSort`：`start_iteration` 设置 `query`、必要时预填缓存；`next_bucket` 每调用一次返回一个桶，直到 `None` 或返回兜底桶；`end_iteration` 清 `query` 与 `cached_sorted_docids`，但**刻意不清 `rtree`**（源码注释：`we do not reset the rtree here, it could be used in a next iteration`）——同一查询里若因后续规则把同一个 GeoSort 规则反复迭代（例如父规则给出多个待细分的 universe），已加载的 RTree 可以复用，省掉第二次从 `GEO_RTREE_KEY` 反序列化的开销。`query` 在每个桶里被克隆进 `RankingRuleOutput.query`，供下游规则当作「当前这个桶的查询上下文」。

<figure class="wiki-viz" data-viz="meilisearch-geo-sort-strategy-rtree-choice" data-kind="flow-chart" data-title="fill_cache 的三条策略分支：AlwaysIterative、AlwaysRtree、Dynamic(i) 在候选数阈值处的分岔"></figure>

## 怎么实现的

### 第一步：create 规则时的字段检查

`resolve_sort_criteria` 在 `Criterion::Sort` 对应的 `AscDesc` 上分派：`Asc(Member::Geo(point))` 先调 `ctx.index.geo_faceted_documents_ids(ctx.txn)?`，再 `GeoSort::new(geo_param, geo_faceted_docids, point, true)`；`Desc` 分支传 `false`。`GeoSort::new` 解构 `GeoSortParameter { strategy, max_bucket_size, distance_error_margin }`，把 `geo_faceted_docids` 存进 `geo_candidates`，`point` 存进目标点，`field_ids`/`rtree`/`cached_sorted_docids` 都初始化为空。

### 第二步：start_iteration 取字段号并预填缓存

`start_iteration` 先 `assert!(self.query.is_none())` 防止同一条规则同时跑两轮；设 `self.query = Some(query.clone())`；算 `geo_candidates = &self.geo_candidates & universe`，为空就直接返回（没有地理候选）。否则从 `ctx.fields_ids_map.id(RESERVED_GEO_LAT_FIELD_NAME)` 取 `_geo.lat` 字段号，`id(RESERVED_GEO_LNG_FIELD_NAME)` 取 `_geo.lng` 字段号——取不到就 `expect` panic，因为地理候选文档一定应有这两个字段映射。接着 `self.fill_buffer(ctx, &geo_candidates)` 调 `crate::documents::geo_sort::fill_cache`。

### 第三步：fill_cache 选路

在 `crates/milli/src/documents/geo_sort.rs` 里：`strategy.use_rtree(geo_candidates.len() as usize)` 决定是否用 RTree。若用，先看 `self.rtree` 是否已经缓存，否则 `index.geo_rtree(txn)?.expect("geo candidates but no rtree")` 读 `GEO_RTREE_KEY` 的 bincode 并 `insert` 进 `Option`。然后按 `ascending` 分支：升序 `lat_lng_to_xyz(&target_point)` 做迭代，对 `point.data.0`（文档号）查 `geo_candidates.contains`，命中就 `push_back(point.data)`；降序用 `opposite_of(target_point)` 再 `push_front`。两条都在 `cached_sorted_docids.len() >= cache_size` 时 `break`。

### 第四步：fill_cache 的迭代分支

若不选 RTree：从 `field_ids` 里解构 `[lat, lng]`，对 `geo_candidates.iter()` 的每个文档号调 `geo_value(id, lat, lng, index, txn)`，把 `(id, [lat,lng])` 收集进 `Vec`，然后 `sort_by_cached_key(|(_, p)| distance_between_two_points(&target_point, p) as usize)`，最后 `cached_sorted_docids.extend(documents)`。注意迭代分支没有取满 cache_size 就停的逻辑——它把全部候选都排进队列；`cache_size` 只在 RTree 分支里用于截断。

### 第五步：next_bucket 的取点与归桶

`geo_sort.rs::next_bucket` 委托给 `documents::geo_sort::next_bucket`：先算 `geo_candidates = geo_candidates & universe`；定义 `next` 与 `put_back` 两个闭包（升序取队首/还队首、降序取队尾/还队尾）；维护 `current_bucket: RoaringBitmap` 与 `current_distance: Option<([f64;2], f64)>`。`loop` 里每次 `next` 出一个点，跳过已不在 `geo_candidates` 里的（被前面的桶移走的）；算出 `distance`；有基准时比较差值，超出 margin 就把点还回队列并返回当前桶；无基准时设基准；每加入一个点都会 `current_bucket.insert(id)` 与 `geo_candidates.remove(id)`；桶长到 `max_bucket_size` 也直接返回。

### 第六步：队列耗尽时的重填与终止

若 `next` 返回 `None`（队列耗尽），就再次调 `fill_cache` 用剩余 `geo_candidates` 重填；如果填完还是空——候选也耗尽了——若已有 `current_distance` 则返回当前这桶，否则返回 `(universe.clone(), None)`。这个「不断重填」的结构让 RTree 策略可以在 `cache_size` 比候选少时以批为单位迭代最近邻，而不必一次枚举全部。

### 第七步：包装成 RankingRuleOutput

`crates/milli/src/search/new/geo_sort.rs` 的 `next_bucket` 拿到 `Option<(RoaringBitmap, Option<[f64;2]>)>` 后 `.map` 成 `RankingRuleOutput { query, candidates, score: ScoreDetails::GeoSort(score_details::GeoSort { target_point: self.point, ascending: self.ascending, value: point }) }`。注意 `value: point` 是**桶的代表点**（桶里第一个点的坐标），整个桶共享；这与 `bucket_sort` 把 `ranking_rule_scores` 深拷贝给桶内每篇文档的行为吻合。

### 第八步：ScoreDetails 的排序语义

`score_details::GeoSort::partial_cmp` 的方向判断先用 `if self.ascending != other.ascending { return None; }`：两个规则一升一降不可比（联邦合并时会回退到剩余组计数）。`distance()` 为 `None` 表示无坐标：`(None, None)` 相等、`(None, Some(_))` 更小、`(Some(_), None)` 更大——升序时无坐标文档排在有坐标之后。`Some` 之间的比较在 `ascending` 时反向，使距离更小者得更大序。这就是「为什么无坐标文档排最后」在比较器层面的依据。

### 第九步：与字段排序共处一条规则链

`resolve_sort_criteria` 按 `sort_criteria: Option<Vec<AscDesc>>` 的次序逐条 `push` 规则；`geo_sorted` 只是一个防重复的开关，并不禁止在它前后插入 `Sort`。所以 `["_geoPoint(...):asc", "score:desc"]` 会变成「GeoSort 规则 → Sort(score, desc) 规则」。`bucket_sort` 拿到 GeoSort 的桶后，若桶未达到 `max_bucket_size`/未被 `length` 截断，就把这桶的候选交给下一层 `Sort` 规则按 `score` 分桶——这是「同距离文档按第二键排序」的机制；一旦 GeoSort 的桶被 `max_bucket_size` 强行切小（例如两条同距离文档落在不同的桶里），第二层规则只能各自在很窄的桶里排序，来自后一个 GeoSort 桶的文档整体排在前面那桶之后。

### 第十步：insert_geo_distance 展示字段

`crates/meilisearch/src/search/mod.rs` 的 `insert_geo_distance(sorts, document)` 用 `lazy_static` 正则 `_geoPoint\(\s*([[:digit:].\-]+)\s*,\s*([[:digit:].\-]+)\s*\)` 从 `sort` 字符串里找到第一个地理排序的坐标；从文档里取 `document.get("_geo")`，若解析出 lat/lng 就 `distance_between_two_points(&base, &[lat, lng])` 写 `document.insert("_geoDistance", json!(distance.round() as usize))`。它在 `HitMaker::make_hit` 里被调用——也就是说 `_geoDistance` 是「展示层按响应文档坐标再算一遍」，与桶排序内部 `value` 无关。

### 第十一步：GeoSort 与 hybrid 的交互

`compare_scores` 在混合检索的两路归并里遇到 `ScoreValue::GeoSort(left/right)` 时直接比较：`GeoSort::partial_cmp` 返回的 `Order`，相等就继续下一段，不等就决定先后。这条分支在排序值域与 GeoSort 方向上已经由 `ScoreDetails::score_values` 归一化。`ScoreDetails::global_score` 对 `GeoSort` 返回 `None`（不参与混进制折叠），所以 `_rankingScore` 不随距离变化——这解释了「排序靠前但分数不变」的现象。

### 第十二步：GeoSort 与过滤

地理过滤（`_geoRadius`、`_geoBoundingBox`）走的是 `IndexFilterCondition` 与 `index.cellulite.in_circle/in_shape`，在 `filtered_universe` 阶段就先把候选缩到半径/边界内。`GeoSort` 再在缩过的 universe 上与 `geo_candidates` 求交。两者独立：可以只用排序不设过滤，也可以只过滤不排序；也可以两者都加——`filtered_universe` 先按位图收，`GeoSort` 再在留下的文档上比距离。

### 第十三步：有无字段的文档分流

`geo_faceted_documents_ids` 只包含带 `_geo` 的被索引文档。`GeoSort` 只在它们之中分桶；`universe` 里不带 `_geo` 的文档从未进入任何一个以具体坐标为代表的桶，直到缓存与候选都耗尽才一并落入 `(universe, None)` 兜底桶——也就是 snapshots 里那一串 `value: None` 的文档。所以「无坐标文档」不是被过滤掉，而是没有任何地理次序、排在所有有坐标文档之后的尾部。

<figure class="wiki-viz" data-viz="meilisearch-geo-sort-sorted-cache-machine" data-kind="step-machine" data-title="GeoSort::next_bucket 的六步：取点、定基准、比误差带、归桶、吐桶、耗尽重填与兜底"></figure>

## 一次操作里数据怎么变

索引里有 11 篇文档，带坐标的 6 篇：id 0 `(0,0)`、id 1 `(1,1)`、id 2 `(2,-1)`、id 3 `(-2,-2)`、id 4 `(3,5)`、id 5 `(6,-5)`；另有 5 篇无 `_geo`。查询 `sort: ["_geoPoint(0,0):asc"]`、`ScoringStrategy::Detailed`。这与 `tests/geo_sort.rs` 的 `test_geo_sort` 一致，断言的 asc 顺序是 `[0, 1, 2, 3, 4, 5, 6, 8, 7, 10, 9]`。

**入口。** `prepare_search` 把 `sort` 字符串解析成 `AscDesc::Asc(Member::Geo([0.0, 0.0]))`，`resolve_sort_criteria` 取出 `geo_faceted_documents_ids` 位图 `{0,1,2,3,4,5}` 造 `GeoSort`。

**start_iteration。** `geo_candidates = {0,1,2,3,4,5} & universe = {0..5}`。取 `_geo.lat`、`_geo.lng` 字段号并 `fill_cache`：假设 `Dynamic(1000)` 默认，候选仅 6 < 1000 走迭代分支。`geo_value` 逐个读出 6 个坐标，`sort_by_cached_key` 按 haversine 距离从近到远排成队列 `[0(0,0), 1(1,1), 2(2,-1), 3(-2,-2), 4(3,5), 5(6,-5)]`。

**第一次 next_bucket。** 取队首 id 0，基准 `current_distance = (([0,0]), 0.0)`，桶 `{0}`；下一 id 1 距离约 157 km，差远超 `margin = 1.0`，`put_back` 放回并返回桶 `{0}`，附 `ScoreDetails::GeoSort{target_point:[0,0], ascending:true, value: Some([0,0])}`。`bucket_sort` 浅层收下这桶的分数，`maybe_add_to_results` 把 `{0}` 写进 `valid_docids` 并深拷贝明细。接下来每桶单一文档，直到 id 5 也被消费。

**缓存耗尽与兜底。** 队列空，`fill_cache` 拿剩余 `geo_candidates`——此时已在上面的桶里被 `remove` 完——重填为空，返回 `(universe, None)`，`value: None` 的桶收下 `{6, 8, 7, 10, 9}`（顺序按位图迭代得出的内部 docid）。这五个文档的明细 `value` 全是 `None`。

**desc。** 同一批文档换 `Desc`：`GeoSort::new(..., false)`，迭代时按距离升序排但 `next` 改为 `pop_back`，所以弹出的顺序是距离从远到近 `[5,4,3,2,1,0]`，兜底桶仍 `{6, 8, 7, 10, 9}`。断言的 desc 顺序 `[5, 4, 3, 2, 1, 0, 6, 8, 7, 10, 9]`。倒序路径不改变兜底桶：没有 `_geo` 的文档在两向排序里都排在有坐标文档之后，只是它们彼此之间的次序仍是位图序。

**再加第二键。** `sort: ["_geoPoint(0,0):asc", "score:desc"]`：六篇 id 6..11 同在 `(2,2)` 距离 314 km、score 分别 10..5。GeoSort 对同距离（在 margin 内）把它们并进同一个桶（`ScoreDetails::GeoSort.value` 都为 `[2,2]`）；`bucket_sort` 继续下钻到 `Sort(score, desc)`，在同一桶内按 score 排成 `6,7,8,9,10,11`。若把 `max_bucket_size` 调到 2，GeoSort 的桶会在两篇后被强制切断：每两篇落进一个独立的桶，第二键 `Sort` 只能在各自的两篇内生效，测试注释明确指出此时「不应期待后续规则仍成立，也不应期待两种策略桶内顺序完全一致」。

**展示。** `make_hit` 的 `insert_geo_distance` 对每篇回应文档用正则在 `sort` 串里找到 `(0,0)`，`document.get("_geo")` 解析出坐标后用同一个 haversine 算距离，`.round() as usize` 写 `_geoDistance`。id 0 得 0，id 1 得约 157249（米）。没有 `_geo` 的 5 篇不写这个字段。

**把 `_geoDistance` 与 `_rankingScore` 摆在一起看。** 同一份响应里，有坐标的文档 `_geoDistance` 各不相同（0、157249、约 248687、约 314455……），但若用 `showRankingScore=true` 取分，它们的分只取决于词法规则是否参与、以及 `global_score` 的折叠——`GeoSort` 在 `ScoreDetails::rank()` 里返回 `None`，不贡献任何分。所以「近的不一定分高」不是 bug，而是这一层的设计：地理只负责次序，相关度规则只负责可折算进标量的那部分证据。若你希望「只有半径内的结果被返回」，应在 `filter` 里写 `_geoRadius(...)`，而不是用 `rankingScoreThreshold`。

**缓存重填小节。** RTree 策略下若候选数大于 `cache_size`，`fill_cache` 先只取最近的那段；`next_bucket` 把逐个桶的候选从 `geo_candidates` 移除，当队列耗尽时再对剩余候选重填。这条「按批取最近邻」的路径与迭代分支「一次排完」不同，所以 `Dynamic(1000)` 才需要在候选数过阈值时切到 RTree——候选不多时全量排序更简单，候选多时逐点 haversine 的计算量不可接受。测试用 `AlwaysRtree(2)` 与 `AlwaysIterative(2)` 在同样的小集合上强制触发「cache_size=2 的重填」，断言两条路给出的 `documents_ids` 与 `document_scores` 逐项相等。

## 关键取舍

### 为什么提供两套策略而不是只留 RTree

RTree 需要索引里持久化的 `GEO_RTREE_KEY` 且首次读取把 bincode 解成内存 `RTree<GeoPoint>`；对少量候选，建/载入 RTree 的开销可能比直接逐点算 haversine 大，于是 `Dynamic(1000)` 在候选数小的时候选迭代。代价是代码有两条路要保证一致——`tests/geo_sort.rs` 的 `execute_iterative_and_rtree_returns_the_same` 就是为此存在的回归测试。RTree 还有一处微妙之处：`fill_cache` 在 RTree 分支里从 `geo_candidates` 里枚举最近邻并最多取 `cache_size` 条，队列耗尽后再以剩余候选重填，多批之间的截断由 `cache_size` 决定，而不是一次性全量排序。

### 为什么是 haversine 而不是地理坐标直接做欧氏距离

经纬度是角度不是长度：在赤道一度经度约 111 km，在高纬急剧缩小。直接对 `[lat,lng]` 做差会得到错误的「近」。RTree 路径把经纬度转到球面 xyz 上，三维欧氏距离在球面上对应大圆弦长——同序于大圆弧长；而 bucket 内部与展示距离仍用 `geoutils` 的 haversine 米数。两种度量在球面上同序，但对跖点附近弦长与大圆弧长并非线性，所以桶的「代表点」用的是实际坐标，而非 xyz 投影值。

### 为什么用误差带而不是浮点相等

`distance_error_margin` 默认 1.0 米。GPS 定位误差与球面浮点计算误差会让两个理论上同点或几乎同点的文档算出略有不同的距离；若要求 `f64` 精确相等才并桶，同栋楼的门店可能被拆进不同桶而无法用后排规则区分。误差带把「相差 1 米以内」视为同距离。代价是：它把「距离略不同的文档」也合并进同一桶，使排在后面的规则（如 `score:desc`）有机会改变它们的相对顺序。`max_bucket_size` 又反过来限制单个桶不至于无限膨胀。

### 为什么 `GeoSort` 的 `value` 是代表点而不是每文档自己的距离

桶内每篇文档共享同一份 `ScoreDetails::GeoSort.value`。这样做让 `bucket_sort` 可以像其它规则一样把整段 `ranking_rule_scores` 深拷贝给桶内每篇文档——明细是「桶的属性」。真实每篇的距离只在展示层 `_geoDistance` 逐文档重算，作为响应字段；因此同一桶内文档的 `_geoDistance` 可能彼此略不同，但 `_rankingScoreDetails` 里 `value` 相同。

### 为什么 `_rankingScore` 不随距离变化

`ScoreDetails::rank_or_value` 对 `GeoSort` 返回 `RankOrValue::GeoSort`，`global_score` 的 filter 只保留 `Rank`；所以 `GeoSort` 只影响次序、不影响 `_rankingScore`。这避免「相关度分被距离污染」，但也意味着不能拿 `_rankingScore` 做「多远以内」的过滤——那要用 `_geoRadius` 过滤，而不是看分数。

## 边界与常见误解

**误解一：`_geoDistance` 决定排序。** 排序时桶内归桶依据是 `next_bucket` 里的 `distance_between_two_points` 算出的 f64 米数与 `distance_error_margin`；`_geoDistance` 是 `insert_geo_distance` 事后对响应文档按 `sort` 字符串再算一次并 `round` 到整数米的展示字段。两者同源（同一 haversine），但 `_geoDistance` 不参与排序。

**误解二：同距离的文档一定按之后规则排序。** 只有当它们落在同一个 GeoSort 桶里、且桶没有被 `max_bucket_size` 强制切断、也没有被 `length` 截断时，后续规则才在这同一桶上生效。`test_geo_sort_reached_max_bucket_size` 的注释直说：桶达上限时不应期待后续规则仍生效。

**误解三：没有 `_geo` 的文档会被过滤掉。** 不会。它们在 `geo_faceted_documents_ids` 之外，GeoSort 的所有有坐标桶都不含它们；直到队列与候选耗尽，`next_bucket` 返回 `(universe.clone(), None)` 把剩余文档全部收进 `value: None` 的兜底桶，排在所有有坐标桶之后。

**误解四：`geo_sorted` 允许一个查询里写多个 `_geoPoint`。** `resolve_sort_criteria` 用 `geo_sorted` 去重，第二条 `Member::Geo` 会被跳过——只有一个地理排序生效。`desc` 与 `asc` 同时写也只留先出现的那条。

**误解五：未声明 `_geo` 可排序也能用 `_geoPoint`。** `check_sort_criteria` 检查 `sortable_fields.contains(RESERVED_GEO_FIELD_NAME)`，否则 `InvalidSearchSortableAttribute`；而 `Criterion::Sort` 不在索引 `criteria` 里则 `SortRankingRuleMissing`。两者是不同错误。

**误解六：`GeoSortStrategy` 是查询参数。** 在 `crates/milli/src/search/mod.rs` 里 `geo_sort_strategy` 与 `geo_max_bucket_size` 两个 setter 都标了 `#[cfg(test)]`；HTTP 的 `SearchQuery` 没有对应字段，线上默认走 `GeoSortParameter::default()`（`Dynamic(1000)`、`max_bucket_size=1000`、`distance_error_margin=1.0`）。想调整策略只能改引擎。

**误解七：RTree 的 `nearest_neighbor_iter` 返回的是 haversine 排序。** 它比较的是转换后的三维 xyz 欧氏距离；球面弦长在球面上与弧长同序，所以对「最近邻」的次序一致，但具体数值不是米。展示与归桶的米数用 `distance_between_two_points` 重算。

**误解八：地理过滤与地理排序是一回事。** `_geoRadius`/`_geoBoundingBox` 走 `IndexFilterCondition`，在 `filtered_universe` 阶段先缩候选（用 `index.cellulite`）；`_geoPoint` 是排序规则，在候选上按距离分桶。可以单用任一个或同时用。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `crates/milli/src/search/new/geo_sort.rs` | `GeoSort` / `start_iteration` / `next_bucket` / `end_iteration` | 规则的包装：取字段号、预填缓存、产出 `ScoreDetails::GeoSort` |
| `crates/milli/src/documents/geo_sort.rs` | `GeoSortParameter` / `GeoSortStrategy` / `fill_cache` / `next_bucket` / `geo_value` / `opposite_of` | 策略分岔、RTree 与迭代两条取数路径、误差带归桶、兜底 |
| `crates/milli/src/lib.rs` | `distance_between_two_points` / `lat_lng_to_xyz` / `GeoPoint` | haversine 米数、经纬度到球面 xyz、RTree 几何点类型 |
| `crates/milli/src/score_details.rs` | `GeoSort` / `distance` / `partial_cmp` | 桶代表的分数结构与比较（`None` 最远、升序反向） |
| `crates/milli/src/index.rs` | `geo_rtree` / `put_geo_rtree` / `geo_faceted_documents_ids` | 持久化的 RTree 与地理位图读取 |
| `crates/milli/src/update/new/merger.rs` | `merge_and_send_rtree` | 写入端增量维护 RTree 与 faceted 位图 |
| `crates/milli/src/search/new/mod.rs` | `resolve_sort_criteria` / `check_sort_criteria` | `_geoPoint` 解析成 `GeoSort` 规则、可排序校验 |
| `crates/meilisearch/src/search/mod.rs` | `insert_geo_distance` / `extract_geo_value` | 展示层按查询点重算 `_geoDistance` |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/milli/src/search/new/geo_sort.rs`、`crates/milli/src/documents/geo_sort.rs`、`crates/milli/src/search/new/tests/geo_sort.rs` 是本页符号与断言的出处。
- [Meilisearch 官方文档：地理搜索](https://www.meilisearch.com/docs/learn/filtering_and_sorting/geosearch)：`_geoPoint(lat,lng):asc|desc` 的请求写法、`_geoDistance` 字段与 `_geo` 字段格式。
- [Meilisearch 官方文档：排序](https://www.meilisearch.com/docs/learn/filtering_and_sorting/sort_search_results)：`sort` 参数与 `sortableAttributes` 的声明要求。

## 与主核 / AI 的关系

主核 `engine/db/` 的检索没有内建地理排序；meilisearch 把地理距离做成一条与词法规则同构的「分桶规则」，并让持久化 RTree 与逐点距离两条路对同一结果互相校验。对 agent 工程有三点直接启发。

1. **策略可替换，输出要同构。** `GeoSortStrategy` 在 `Dynamic(1000)` 处从逐点 haversine 切到 RTree 最近邻，但两者都产出同一个 `VecDeque<(u32,[f64;2])>`，测试用 `iterative_ids == rtree_ids` 断言顺序与分数一致。agent 设计多路召回或近邻检索时，把「昂贵但通用」与「依赖预建索引」的两条实现收敛到同一输出类型，才能在数据量跨过阈值时无缝切换。

2. **近似与容差要显式化。** RTree 的球面 xyz 欧氏距离、`distance_error_margin` 的 1 米误差带、`max_bucket_size` 的桶上限，三个「近似」都写进了参数与注释而不是埋在逻辑里。agent 做地理或向量近邻时也应把「误差容忍多少、桶最多多大」做成可调参数并注明对后续排序的影响。

3. **展示字段与排序依据分离。** `_geoDistance` 是响应层用同一 haversine 重算的整数米，排序用的是 f64 距离加误差带；`_rankingScore` 不含地理项。agent 组装结果卡片时若要按距离过滤，应走 `_geoRadius` 这类过滤而不是拿 `_rankingScore` 阈值——不要把展示值当排序键，也不要把排序键当展示值。

---
project: qdrant
feature: plain-payload-full-scan
title: PlainPayloadIndex 全扫过滤：无索引退化路径
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/index/plain_payload_index.rs
    symbols: [PlainPayloadIndex, PlainFilterContext, query_points, estimate_cardinality]
  - path: lib/segment/src/payload_storage/query_checker.rs
    symbols: [SimpleConditionChecker, check_filter, check_condition, check_payload]
  - path: lib/segment/src/index/query_optimization/optimized_filter.rs
    symbols: [OptimizedFilter, CHECK_BATCH_SIZE, from_checker, ordered_by_estimations]
  - path: lib/segment/src/index/query_optimization/clause_order.rs
    symbols: [ClauseOrder, by_rejection]
  - path: lib/segment/src/index/condition_checker.rs
    symbols: [ConditionCheckerEnum, reads_cold_index]
---

# PlainPayloadIndex 全扫过滤：无索引退化路径

## 先讲个场景

一个刚建起来的小段里写进了几百条点，每条带 `city`、`price`、`tags` 这些 payload，但谁都没声明字段索引。用户发来条件 `city == "Berlin" && price >= 100`：数据库没有 `city` 的 MapIndex，也没有 `price` 的 NumericIndex，唯一可靠的做法就是把段内所有可见点过一遍——对每个点读 payload、检查两个条件，不满足的直接挡掉，满足的才进入打分。这就是 `PlainPayloadIndex` 的工作：它不建任何字段索引，靠逐点校验把不合格点过滤在打分之前。

小段里这很划算：省掉了建索引的时间与磁盘，更新点 payload 时没有索引要同步维护。但数据量涨上去以后，这条路径的成本几乎随点数线性增长——每个候选点都要读一次 payload 再判条件，而带索引的路径可以只从 `MapIndex`/`NumericIndex` 取候选点，把绝大多数不相干的点根本不读。理解这条退化路径，才能真正看懂"给字段建索引"的价值：它不是让过滤"能跑"，而是让过滤从"扫全部点"变成"只扫命中的点"。

<figure class="wiki-viz" data-viz="qdrant-plain-payload-trace-path" data-kind="trace-path" data-title="逐点校验 Condition 挡掉不合格点的轨迹"></figure>

## 一句话职责

`PlainPayloadIndex` 是"不建字段索引"的 `PayloadIndex` 实现：它用 `query_points` 枚举 id_tracker 里的全部可见点、逐点交给 `PlainFilterContext`/`SimpleConditionChecker` 判定 Filter，在打分之前挡掉不合格点；估计器一律返回未知区间（0、总数一半、总数），适合更新频繁但点数少的段。

它不是"简化版索引"，而是"索引的缺席"：没有 `field_indexes`，没有任何位图与有序键，只有一份 `PayloadConfig` 记着用户声明过什么。因此它的快只体现在写入与更新侧——改一条 payload 不需要同步任何结构；查询侧付出的代价是把每个点都读一遍。理解这一点，才能把"小段该不该建索引"看成一个按段大小切换结构的决策，而不是一个布尔开关。

## 机制是什么

### 它解决什么

**第一，让小段零索引成本地支持过滤。** 注释写得很直白："does not really indexes anything"，用于"small segments, which are easier to keep simple for faster updates, rather than spend time for index re-building"。写点、改 payload 时不必维护任何附加结构，代价全部留给查询。

**第二，把过滤前移到打分之前。** `query_points` 返回的点是已经通过 Filter 的 `PointOffsetType` 集合。向量检索拿到这个集合后只打分这些点，而不是先对全库打分再筛——这对 HNSW 遍历同样重要，因为 `iter_filtered_points_first` 让图搜索优先拿到满足过滤的点。

**第三，保留完整的条件语义。** `PlainFilterContext::check` 转给 `SimpleConditionChecker::check`，后者调用 `check_payload` 并传入 `check_filter`，能处理 `Field`、`IsEmpty`、`IsNull`、`HasId`、`HasVector`、`Slice`、`Nested`、`CustomIdChecker`、`ResolvedPoints` 全部条件变体。有索引的字段索引只能处理自己擅长的条件类型，plain 路径则什么都能判——这是它"灵活"的含义。

### 它不解决什么

- **不加速。** `estimate_cardinality` 返回 `min=0, exp=available/2, max=available`，`indexed_points` 永远返回 0，`materialization_cost` 返回可用点总数——它明说没有任何可复用的索引信息。
- **不维护位图。** `for_each_payload_block` 是空操作，`numeric_index_for`/`facet_index_for` 返回 `None`，`score_bm25` 返回空，`formula_scorer` 直接报"Formula scoring is not supported by PlainPayloadIndex"。
- **不持久化 payload。** `get_payload`/`set_payload`/`overwrite_payload`/`clear_payload`/`flusher` 全是 `unreachable!()`，payload 本身由 `PayloadStorage` 负责；plain 索引只读它来判条件。
- **不适合大段。** 点数翻倍，逐点读 payload 与判条件的次数也翻倍，没有索引侧的分摊。
- **不是无脑全扫。** 条件判定有 `must`/`should`/`must_not` 的顺序优化，还有冷索引批量预取；只是候选点集合没有收窄。

### 上下游是谁

- **持有者**：测试夹具 `create_plain_payload_index` 用 `SimpleConditionChecker` + `IdTracker` + `PlainPayloadIndex::open` 构造 plain 索引，用于对照带索引的 `StructPayloadIndex`。
- **输入**：`id_tracker.point_mappings().iter_internal_visible()` 提供全部可见点 offset，`filter_context` 提供判定函数。
- **判定**：`SimpleConditionChecker::check` → `check_payload(..., &IndexesMap::new(), ...)` → `check_filter` → `check_condition`，按条件类型分支取值判定。
- **优化**：`OptimizedFilter::from_checker` 把 plain checker 包成一个 must 条件；`ordered_by_estimations` 用未知估计排序；`check`/`check_batched` 决定逐点短路顺序与批量大小。

<figure class="wiki-viz" data-viz="qdrant-plain-payload-step-machine" data-kind="step-machine" data-title="校验器按 must / should / must_not 推进的步骤"></figure>

## 数据结构长什么样

### PlainPayloadIndex：四个字段

`PlainPayloadIndex` 只有 `condition_checker: Arc<SimpleConditionChecker>`、`id_tracker: Arc<AtomicRefCell<IdTrackerEnum>>`、`config: PayloadConfig`、`path: PathBuf`。`open` 创建目录、加载（或默认初始化）`PayloadConfig`，若配置文件不存在则 `save_config`。它与 `StructPayloadIndex` 最大的结构差异是没有 `field_indexes: IndexesMap`——这就是"无索引"的物理证据。

### PlainFilterContext：把 Filter 包成 checker

`PlainFilterContext<'a>` 持有 `condition_checker: Arc<SimpleConditionChecker>` 与 `filter: &'a Filter`。它实现 `ConditionChecker`：`check(point_id)` 直接调 `condition_checker.check(point_id, filter)`；`check_batched` 用 `default_check_batched` 批量转发。前者是逐点短路路径，后者给冷存储的批量预取留了口子。

### SimpleConditionChecker：test-only 的全能判器

`SimpleConditionChecker` 带 `#[cfg(feature = "testing")]`——它只在测试构建中启用。持有 `payload_storage`、`id_tracker`、`vector_storages`、`empty_payload`。`check` 里先把 payload 惰性读进 `RefCell<Option<OwnedPayloadRef>>`（同一点在一次判定中只解引用一次），再调 `check_payload(..., id_tracker, vector_storages, query, point_id, &IndexesMap::new())`。传空 `IndexesMap` 意味着"没有字段索引可用"，所有条件都落到 payload 上实算。

### Filter 的四侧结构

`check_filter` 把 Filter 拆成 `should`、`min_should`、`must`、`must_not` 四侧：`should` 至少一条命中（空则真），`min_should` 命中数 ≥ `min_count`，`must` 全部命中，`must_not` 全部不命中。`Condition::Filter` 递归调用 `check_filter`，其余变体交给外部 checker。`OptimizedFilter` 把这四侧各自包成 `ConditionCheckerEnum`，并额外维护一个 `order: Option<ClauseOrder>`。

### OptimizedFilter 与 CHECK_BATCH_SIZE

`OptimizedFilter` 有 `should`、`min_should`、`min_should_count`、`must`、`must_not`、`order` 六个字段。`CHECK_BATCH_SIZE = 1024` 是 `check_batched` 的批量大小——源码注释说"足够大，让磁盘索引能重叠一次批次的读取"。`from_checker` 把一个 checker 放进 `must`，其他侧留空——plain 路径就是这样把 `PlainFilterContext` 装进统一优化器的。

### ClauseOrder：按淘汰效率排序

`ClauseOrder` 是 `MustFirst`/`ShouldFirst` 二元枚举。`by_rejection(must, should)` 算每侧 `conditions / (1 - passing)` 作为 rank，rank 小的一侧先查——"conditions 是按成本，passing 是通过比例，1-passing 是淘汰比例"。一侧没有条件时 rank 为 0（先查）；一侧淘汰不了任何点（passing=1）时 rank 无穷（最后查）。

### 已删点的处理：可见点枚举而非位图

plain 路径没有 `deleted_point_bitslice()` 参数，也不给索引构造器跳过 tombstone——它靠 `iter_internal_visible()` 在枚举阶段就把已删除点排除。也就是说，删除点从不会进入 `try_filter` 的判定循环，省掉一次无谓的 payload 读取。这与带字段索引的段不同：只读索引重建时要拿删除点位图主动跳过已删点，可追加索引则在 `remove_point` 时增量维护。两种路径对"已删点"的处理时机不同，但结果一致——plain 把成本放在枚举，索引把成本放在构建与更新。

### 为什么没有 field_indexes

`StructPayloadIndex` 的 `field_indexes: IndexesMap` 是字段名到 `Vec<FieldIndex>` 的映射，查询侧靠它把 `FieldCondition` 变成候选点迭代器。`PlainPayloadIndex` 完全没有这个字段——它的 `filter_context` 只构造一个 `ConditionCheckerEnum::Plain`，里面只有 `filter` 引用与 `SimpleConditionChecker`。没有映射表，就没有"按字段取候选"的捷径；`check_field_condition` 收到空 `IndexesMap` 后，对每个字段值只能走 `field_condition.check(p)`。这就是"全扫"在数据结构的物理层面的含义。

### 配置为何仍被保留

`PlainPayloadIndex::open` 加载 `PayloadConfig`，`set_indexed`/`drop_index` 会写/删 schema。这看似多余，实则为段的换型服务：当段小、用 plain 实现时，用户声明的字段 schema 已记录在配置里；等段优化器把它换成 `StructPayloadIndex` 段时，加载阶段能直接按这份 schema 调 `IndexSelector::new_index` 生成真正的 `FieldIndex`。没有这份配置，换型就丢了用户意图。换句话说，plain 索引记的是"将来该建什么索引"，而不是"现在能用什么索引"。

## 怎么实现的

### 第一步：打开 plain 索引

`PlainPayloadIndex::open` 创建索引目录，读 `PayloadConfig::get_config_path(path)`：文件存在就 `PayloadConfig::load`，否则 `PayloadConfig::default()`。构造完若配置文件不存在则 `save_config`。注意 plain 索引有配置——它记录用户声明的 schema 与索引类型，只是从不用这些索引加速查询；这让一个段从 plain 切到 struct 时 schema 不会丢。

### 第二步：estimate_cardinality 返回未知估计

`estimate_cardinality` 完全不看 Query：`available_points = id_tracker.available_point_count()`，返回 `CardinalityEstimation { primary_clauses: vec![], min: 0, exp: available/2, max: available }`。这与 `CardinalityEstimation::unknown(total)` 的口径一致——plain 索引对"条件会命中多少点"没有任何知识，只能给一个宽泛区间。这个估计会喂给 `OptimizedFilter::ordered_by_estimations`，影响 must/should 侧的排序，但不会收窄候选集合。

### 第三步：query_points 枚举全部可见点

`query_points(filter, is_stopped)` 先 `filter_context(filter)` 得到 `OptimizedFilter`，借出 `id_tracker`，取 `point_mappings().iter_internal_visible()`，然后 `stop_if(is_stopped).try_filter(|id| filter_context.check(*id)).collect()`。这是 plain 路径的主循环：点一个一个来，每个过一次完整 Filter 判定，通过才收下；`stop_if` 让取消信号能打断长查询。

### 第四步：iter_filtered_points_first 支持限量提前停

`iter_filtered_points_first(filter, query_cardinality, is_stopped, deferred_behavior, first)` 与 `query_points` 相似，但枚举用 `iter_internal_with_behavior(deferred_behavior)`，并在 `try_filter` 后 `.take(first.unwrap_or(usize::MAX))`。因为它持有 `Arc<AtomicRefCell<_>>`，借用是局部的，所以先把匹配点 `collect` 成 `Vec` 再返回迭代器，让结果与借用解绑。这条接口服务于"先要 first 个满足过滤的点"的图搜索场景。

### 第五步：PlainFilterContext::check 转到 SimpleConditionChecker

`filter_context` 把 `OptimizedFilter::from_checker(ConditionCheckerEnum::Plain(PlainFilterContext { filter, condition_checker }))` 包好。`check(point_id)` 的实现只有一行：`condition_checker.check(point_id, filter)`。`SimpleConditionChecker::check` 里惰性解引用 payload——`InMemory` 用 `payload_ptr`、`Mmap` 用 `get`、`IoUring` 用 `get`（Linux），读到的是 `OwnedPayloadRef`，读不到就用 `empty_payload` 兜底。这一步是"逐点读 payload"的实际发生处。

### 第六步：check_payload 按条件类型分支

`check_payload` 对每个 `Condition` 分派：`Field` 条件走 `check_field_condition`，后者先 `payload.get_value(&field_condition.key)` 取值，字段为空走 `field_condition.check_empty()`，有值时若传了 `IndexesMap` 且字段有索引则先问 `special_check_condition`，否则逐值 `field_condition.check(p)`。`IsEmpty`/`IsNull` 走 `check_is_empty_condition`/`check_is_null_condition`，`HasId` 查 id_tracker 的外部 id 映射，`HasVector` 查 vector_storages，`Slice` 用外部 id 判区间，`CustomIdChecker` 调闭包，`ResolvedPoints` 直接 `contains`。plain 路径传的是空 `IndexesMap`，所以 `Field` 条件永远落到 payload 实算。

### 第七步：四侧条件依次求值

`check_filter` 依次执行 `check_should && check_min_should && check_must && check_must_not`。`should` 用 `any`，空则真；`min_should` 用 `filter(...).take(min_count).count() == min_count`，达到门槛就停；`must` 用 `all`；`must_not` 用 `!check_condition` + `all`——任一命中就假。这是最朴素的短路顺序，适合"绝大多数条件互斥"的场景。

### 第八步：OptimizedFilter 重排求值顺序

`OptimizedFilter::check` 读 `self.order`（默认 `ShouldFirst`）：`ShouldFirst` 先 `check_should_side` 再 `check_must_side`，`MustFirst` 反过来。`check_should_side` 里 `should` 用 `try_any` 短路，`min_should` 只遍历到凑够 `min_count` 条；`check_must_side` 里 `must` 一条不满足就假，`must_not` 一条命中就假。plain 路径虽然不走索引，但短路能省掉相当一部分条件的求值。

### 第九步：ordered_by_estimations 用估计定顺序

`ordered_by_estimations` 把四侧估计折算成 `passing = exp/total`。`must` 侧 `passing = share(must) * share(must_not)`，`should` 侧 `passing = share(should) * min_should_passing`（`min_should_count==0` 时按 1.0，等于不设门槛）。再算 `conditions = must.len()+must_not.len()` 与 `should.len()+min_should_conditions`，最后交给 `ClauseOrder::by_rejection`。plain 路径给的是未知估计（exp=total/2），所以 share 大约 0.5，排序意义有限；但同一套逻辑在有索引字段的段上会变得很关键。

### 第十步：批量校验与冷索引预取

`OptimizedFilter::into_matches` 先看 `reads_cold_index()`：若条件读冷磁盘索引，走 `collect_matches` 把 id 按 `CHECK_BATCH_SIZE=1024` 分批，`check_batched(ids, Select::Matches, Rest::Discard)` 后把命中项拼起来——批量让磁盘索引能预取一批读取。否则走 `ids.filter(check_infallible)` 惰性逐点判。`ConditionCheckerEnum::reads_cold_index` 对 plain、常量、bool、null、全文索引返回 false，对地理/数值/映射索引看 `index().is_cold()`——plain 路径本身不冷，所以不用批量预取。

### 第十一步：分数在过滤之后

`query_points` 与 `iter_filtered_points_first` 返回的都是经过 Filter 的 `PointOffsetType` 迭代器，不包含任何分数。分数由 scorer 在这之后计算；`PlainPayloadIndex::score_bm25` 返回空向量、`formula_scorer` 报不支持——plain 路径既没有全文倒排也没有公式评分数据，只负责"给一个点的条件是否成立"这一个判断题。

### 第十二步：索引类型切换时的迁移

`apply_index`/`set_indexed` 在 plain 索引里几乎空转：`set_indexed` 只把 schema 写进 `PayloadConfig`（`apply_index(..., vec![])`），`drop_index` 从配置移除，`build_index` 返回 `AlreadyBuilt`，`indexed_points` 返回 0。换句话说：在 plain 段上"建索引"只是记账。真正的结构生成发生在段优化器把 plain 段换成 `StructPayloadIndex` 段时——这也是为什么"声明了索引查询没立刻变快"：段的物理类型没变之前，查询仍走逐点校验。

## 一次操作里数据怎么变

### 一次无索引查询的执行

请求带 `Filter{city=Berlin, price>=100}` → `PlainPayloadIndex::filter_context` 用 `from_checker` 把它包成 must 条件 → `query_points` 拿全部可见点 → 每点 `PlainFilterContext::check` → `SimpleConditionChecker::check` 惰性读 payload → `check_payload(..., &IndexesMap::new(), ...)` → `check_filter` 的四侧判定 → 不满足的点 `try_filter` 丢弃 → 命中点交给 scorer。整个过程只读 payload，不读任何索引结构。

### 一个点从满足条件到不满足

用户把点的 `city` 从 Berlin 改成 Paris：payload storage 更新，plain 索引没有任何结构要改。下一次查询再判 `city==Berlin` 时，这个点读到的 payload 已是 Paris，直接被 `check_must_side` 挡掉。这正是 plain 路径"更新快"的来源：没有倒排表或有序键需要同步。

### 点数从千级涨到百万级

千级点时逐点扫只是几千次 payload 读取，可以接受；百万级点时同一个查询变成百万次读取与判定，延迟近线性上涨。这时段优化器应当把它换成带 `StructPayloadIndex` 的段，`city` 的 MapIndex 与 `price` 的 NumericIndex 建好后，同一条件变成"取两个索引候选集求交"，不再逐点读 payload。这是"该建索引的规模拐点"。

<figure class="wiki-viz" data-viz="qdrant-plain-payload-cost-curve" data-kind="curve-plot" data-title="数据量增长时全扫过滤耗时上升曲线"></figure>

### 取消查询

长查询跑到一半收到 `is_stopped` 信号：`query_points` 的 `stop_if(is_stopped)` 让迭代器提前终止；`iter_filtered_points_first` 同样 `stop_if`。已经判过的点不会回滚，但不会继续消耗 CPU——这是大段 plain 路径查询能被中断的关键。

### 一次带 should 的查询

请求换成 `{should: [city==Berlin, city==Paris], must: [price>=100]}`：无索引时 `OptimizedFilter` 把整条 Filter 装进一个 `ConditionCheckerEnum::Plain`。`check_should_side` 用 `try_any` 依次判两个城市条件，第一个命中就停；`check_must_side` 再判价格。因为 plain 的估计是未知值，`ordered_by_estimations` 算出的两侧 share 都接近 0.5，`ClauseOrder::by_rejection` 的排序意义有限——这是"没有索引就没有精准估计"的直接后果：过滤逻辑正确，但优化器失去了一个重要的决策依据。

### 从 plain 段切到带索引段

段优化器决定把小段换成 struct 段：`create_segment` 按 schema 构造 `StructPayloadIndex::open`，后者加载 `PayloadConfig`、`load_all_fields` 逐字段调 `IndexSelector::new_index` 生成 `FieldIndex` 数组。切换后同一条 `city==Berlin && price>=100` 不再逐点读 payload：`query_field` 从 `KeywordIndex` 取 Berlin 的点迭代器、从 `IntIndex` 取区间候选，交集再交给剩余条件校验。用户的 schema 在 plain 段就记录好了，换型时直接拿来建索引——这也是为什么"声明了索引但段没换型时查询仍慢"。

### 一次取消后重建的段

段在构建途中被取消或崩溃：plain 段没有索引文件要恢复，下次打开只需 `PayloadConfig`（或默认空配置）；带索引段则要在加载时核对 `PayloadFieldSchemaWithIndexType.types`，缺文件的字段记 `rebuild` 走后台重建。plain 路径在这方面的简单是双刃剑：恢复快、没有损坏的索引结构，但每次查询都重新付全扫成本。

## 关键取舍

**零建索引成本 vs 查询逐点扫。** plain 路径省去索引构建与维护，点写入、payload 更新都是最轻的；代价是每次过滤都要读 payload 判条件，成本与点数成正比。段小的时候前者划算，段大以后后者压倒一切。

**万能条件判定 vs 无候选收窄。** `SimpleConditionChecker` 能判全部条件变体，包括索引结构不擅长的 `HasVector`、`Slice`、`CustomIdChecker`；代价是没有任何一种条件能直接吐候选点，必须逐点过。

**未知估计 vs 精准排序。** `estimate_cardinality` 给 0 / 总数一半 / 总数，`ordered_by_estimations` 拿它排 must/should 顺序几乎是盲人摸象；好处是不需要任何索引统计，代价是优化空间有限。

**批量校验 vs 惰性逐点。** `reads_cold_index` 为真时按 1024 一批收集，让冷索引重叠读取；否则惰性 filter 省内存。plain 路径不冷，走惰性路径，省掉了批次缓冲但也没有预取收益。

## 边界与常见误解

- **以为 PlainPayloadIndex 完全不管 schema。** 不。它有 `PayloadConfig`，`set_indexed`/`drop_index` 会记录或删除 schema，只是 `apply_index` 传空的索引列表，不用它加速。
- **以为 "plain" 表示过滤很简单所以很快。** 正相反。快只发生在小段；大段逐点读 payload 的成本接近线性增长，必须靠段换型到带索引结构。
- **以为 plain 路径不能处理复合过滤。** 能。`OptimizedFilter` 支持 `must`/`should`/`min_should`/`must_not` 的全部组合，`ClauseOrder::by_rejection` 还会按估计排求值顺序；它只是不能从索引取候选点。
- **以为过滤在打分之后。** 不。`query_points` 返回的已是过滤后的点集，scorer 只对这些点打分；plain 路径是把不合格点挡在打分之前。
- **以为 plain 路径支持 BM25 与公式评分。** 不。`score_bm25` 返回空，`formula_scorer` 报 "Formula scoring is not supported by PlainPayloadIndex"。全文与公式评分只有带相应索引的结构能做。
- **以为 `estimate_cardinality` 的 exp=total/2 是统计值。** 不是。它是 `CardinalityEstimation::unknown` 的固定启发式，plain 索引对命中比例没有任何观测。
- **以为批量校验 1024 是 plain 路径专用。** 不。`CHECK_BATCH_SIZE=1024` 在 `OptimizedFilter` 里统一定义，主要为冷磁盘索引预取服务；plain checker 的 `reads_cold_index()` 是 false，实际走惰性逐点路径。
- **以为 `get_payload`/`set_payload` 会在 plain 索引里读写。** 不会。这些方法是 `unreachable!()`，payload 归 `PayloadStorage` 管；plain 索引只借 payload 来判条件。
- **以为已删点也要逐点判一次再排除。** 不。`iter_internal_visible()` 在枚举阶段就跳过 tombstone，已删点根本不进判定循环；带索引段才需要在建索引时拿删除位图主动跳过。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/index/plain_payload_index.rs` | `PlainPayloadIndex` / `query_points` | 全扫主循环与估算 |
| `lib/segment/src/index/plain_payload_index.rs` | `PlainFilterContext` / `estimate_cardinality` | checker 包装与未知估计 |
| `lib/segment/src/payload_storage/query_checker.rs` | `SimpleConditionChecker` / `check_filter` / `check_condition` / `check_payload` | 逐点条件判定 |
| `lib/segment/src/index/query_optimization/optimized_filter.rs` | `OptimizedFilter` / `CHECK_BATCH_SIZE` / `from_checker` | 四侧优化、批量与惰性路径 |
| `lib/segment/src/index/query_optimization/clause_order.rs` | `ClauseOrder` / `by_rejection` | 求值顺序选择 |
| `lib/segment/src/index/condition_checker.rs` | `ConditionCheckerEnum` / `reads_cold_index` | 统一 checker 枚举与冷索引判定 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`plain_payload_index.rs`、`query_checker.rs`、`optimized_filter.rs` 的直接出处。
- [Qdrant 过滤文档](https://qdrant.tech/documentation/concepts/filtering/)：Filter 条件与 must/should/must_not 语义的用户侧说明。

## 与主核 / AI 的关系

主核（`engine/db/`）若给 agent 的属性检索提供过滤，这一页给出四条可迁移经验。

1. **小数据先别建索引。** 像 `PlainPayloadIndex` 那样保留一条逐点校验路径，省去索引构建与同步；等规模越过拐点再换结构。
2. **过滤前置于打分。** 先把不合格点挡掉，再对候选打分，避免"全库打分后再筛"的浪费。
3. **保留万能判定路径。** 即使有字段索引，也要能处理索引不擅长的条件；传空索引表、逐值实算是可靠的兜底。
4. **短路与批量都要有。** `must`/`should` 按估计排顺序减少求值次数，冷存储按批次预取；这两件事与"有没有索引"正交，任何过滤实现都该具备。

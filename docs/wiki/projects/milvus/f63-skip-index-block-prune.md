---
project: milvus
feature: skip-index-block-prune
title: SkipIndex：跳过不匹配块的粗粒度索引
page_type: feature
schema_version: 2
refs:
  - path: internal/core/src/index/SkipIndex.h
    symbols: [SkipIndex, FieldSkipMetricsView, CanSkipUnaryRange, CanSkipBinaryRange, CanSkipInQuery, FromProvider, Precheck, MetricsAt, IsAllowedType, LoadSkipSource, ResolveField]
  - path: internal/core/src/index/SkipIndex.cpp
    symbols: [MetricsAt, ResolveField, defaultFieldChunkMetrics]
  - path: internal/core/src/index/skipindex_stats/SkipIndexStats.h
    symbols: [FieldChunkMetrics, RangeShouldSkip, PreparedInQuery, SkipIndexStatsBuilder, FloatFieldChunkMetrics, IntFieldChunkMetrics, StringFieldChunkMetrics, BooleanFieldChunkMetrics, NoneFieldChunkMetrics, NullState]
  - path: internal/core/src/index/FieldChunkMetricsProvider.h
    symbols: [SkipMetricsList, FieldChunkMetricsProvider, GetSkipMetrics, GetSkipMetricsList]
  - path: internal/core/src/exec/expression/TermExpr.cpp
    symbols: [CanSkipSegment, skip_view_, GetSkipIndexQuery, cached_bits_]
---

# SkipIndex：跳过不匹配块的粗粒度索引

## 先讲个场景

假设你在上亿行的集合上查 `age > 90`，而数据被切成一个个块（chunk）存放在 sealed 段里。暴力做法是逐行比较：把每个块的每一行的 age 都读出来、和 90 比一次，一亿行就是一亿次比较，还要付出把整块列数据从页缓存或对象存储换入内存的成本。但如果你在建块时顺手记下"这一块 age 的最小值是 18、最大值是 65"，那么查询一到，你只看这两个边界就断定：这个块里绝不可能有 age > 90 的行，整块可以连数据都不读就跳过。这就是 SkipIndex 做的事——它不告诉你"哪一行命中"，只回答"这一块有没有必要看"，用一次极便宜的边界判断换掉一整块的逐行扫描。

Milvus 里承担这件事的核心在 `internal/core/src/index/SkipIndex.h` 与 `internal/core/src/index/skipindex_stats/SkipIndexStats.h`：前者是查询侧的使用入口 `SkipIndex` 与 `FieldSkipMetricsView`，后者定义"每块记什么统计"的 `FieldChunkMetrics` 家族和判定函数 `RangeShouldSkip`。它与前面几页讲过的 Sorted、Inverted 标量索引是两条路：Sorted/Inverted 为等值或范围查询建立了可定位的结构，命中后给出候选行；SkipIndex 不建行级结构，只在块级做"剪枝"，让本来要扫的块直接不入扫描集。两者叠加时，SkipIndex 是扫描前的第一道闸门。

需要先纠正清单选题里一处会引起误解的措辞——"按块维护值范围粗筛，查询整块跳过不合范围的段块"里"段块"容易让人以为跳过的粒度是 segment。源码里真正的剪枝粒度是 **chunk（缓存单元）**，`chunk_id` 索引到 `SkipMetricsList` 里的一个 `FieldChunkMetrics`；"整段跳过"是上层 `PhyTermFilterExpr::CanSkipSegment` 在"段内每个块都判为可跳"时的进一步合并结果。本页按这个真实粒度讲，把块级判定与段级合并分开描述。

<figure class="wiki-viz" data-viz="milvus-skip-range-grid" data-kind="matrix-grid" data-title="块值域与查询范围的相交判定格"></figure>

## 一句话职责

`SkipIndex` 把字段绑定到持有每块统计的 `FieldChunkMetricsProvider`，`FieldSkipMetricsView` 在一次表达式里解析出该字段的 metrics 列表；此后每个块只需一次 `CanSkipUnaryRange` / `CanSkipBinaryRange` / `CanSkipInQuery` 边界判断，就能决定这一块是整块跳过还是交给表达式逐行验证。

## 机制是什么

### 它只做剪枝，不做定位

SkipIndex 的输出是一个布尔判断——`can_skip` 为真表示"这一块可以整个跳过"，为假表示"不知道，照常扫描"。它永远不返回命中的行号，也不缩小块内的候选集。这个定位决定了它的成本模型：每块只存少量元数据，判断时只查边界，因此单块成本极低；但它的收益也有限——只有在查询范围与块值域确实不相交时才省下整块扫描，一旦相交，块内仍要走原有的逐行路径。它和 f61 的 Sorted、f62 的 Inverted 是互补关系：后者负责把"要扫的块"里的命中行快速找出来，前者负责让"不必扫的块"根本不进入这条链路。

### 统计挂在块上，由 provider 提供

每块的统计由 `FieldChunkMetricsProvider` 这个窄接口给出。它有两个方法：`GetSkipMetrics(chunk_id)` 按块号返回一份 `FieldChunkMetrics` 指针，是必须实现的原始契约；`GetSkipMetricsList()` 是可选快路径，一次返回整个 `SkipMetricsList`，让调用方按 `chunk_id` 直接索引。返回三态各有含义：返回 `std::nullopt` 表示这个 provider 不提供列表，视图就退回逐块调用 `GetSkipMetrics`；返回空指针表示"支持列表但这个字段没有统计"，此时视图永不剪枝也永不回调；返回一个列表则进入最快路径。这套设计让 Parquet 列代、Vortex 列代、Milvus 原生统计都能以同一个接口接入，而不要求查询侧知道统计来自哪种文件格式。

### 字段绑定与列代保持一致

`SkipIndex` 维护一张 `FieldId -> shared_ptr<FieldChunkMetricsProvider>` 的映射，用 `std::shared_mutex` 保护，通过 `LoadSkipSource` 绑定、`Erase` 解绑、`ResolveField` 解析、`Clone` 复制。注释特别强调：Storage V2 的 footer 统计与它描述的 row-group/cell 布局住在同一个列代（column generation）里，所以把 provider 本身当作源保存，能防止统计和布局被各自独立替换。重新绑定一个字段（列被替换）会丢掉旧列代的源，而一个没有统计的源就是 fail open。字段级便利方法 `CanSkipUnaryRange<T>(field_id, ...)` 每次调用都重新解析字段，注释明确它们不适合逐 cell 的热路径——热路径要先用 `ResolveField` 拿到视图再复用。

## 数据结构长什么样

### FieldSkipMetricsView 是查询侧的视图

`FieldSkipMetricsView` 持有一个 `owner_`（共享的 provider）、一个指向 `SkipMetricsList` 的裸指针 `list_`，以及一个 `per_chunk_fallback_` 标志。`FromProvider` 是它的构造入口：传入 provider 后调用一次 `GetSkipMetricsList()`，据三态决定后续走列表索引还是逐块回退。`HasMetrics()` 判断这份视图到底有没有可用统计——未绑定（owner 为空）、或已知列表为空且不支持逐块回退时返回假。`MetricsAt(chunk_id)` 是内部取值点：列表路径下先检查 `chunk_id >= 0` 且小于列表长度、且该项非空，否则回退到共享的 `defaultFieldChunkMetrics`；逐块回退路径下调用 `owner_->GetSkipMetrics(chunk_id)`，为空同样落到默认对象。关键不变量是 `MetricsAt` **永不返回空指针**，所以后续判定代码不必处理 null。它还持 `owner_` 的目的，是让列表指针指向的内存随 provider 一起存活——注释要求调用方把 chunk 布局与数据绑定到同一列代，由读请求租约保护这个绑定在执行期不被替换。

<figure class="wiki-viz" data-viz="milvus-skip-meta-scale" data-kind="space-scale" data-title="每块统计元数据相对块数据的体量"></figure>

### FieldChunkMetrics 家族按类型分化

`FieldChunkMetrics` 是抽象基类，带三个公共元数据：`has_value_`（是否有可用统计）、`null_state_`（Unknown / NoNulls / SomeNulls / AllNulls 四态）、`cell_size_`（用 `cachinglayer::ResourceUsage` 记的每 cell 字节数，由 `CellByteSize` / `SetCellSize` 读写）。`HasUsableStats()` 直接返回 `has_value_`。子类按字段类型分化：

- `NoneFieldChunkMetrics`：没有统计，所有 `CanSkip*`、`CanSkipIn` 都返回假，是 fail-open 的哨兵。
- `BooleanFieldChunkMetrics`：记 `has_true_` / `has_false_`，`CanSkipIn` 仅当查询的布尔值集合里没有一个可能出现在块中时才真。
- `FloatFieldChunkMetrics<T>` / `IntFieldChunkMetrics<T>`：记 `min_` / `max_`；整型的还可带一个 `bloom_filter_`，等值时先用布隆过滤器排除。
- `StringFieldChunkMetrics`：记字符串 `min_` / `max_`，可带 `bloom_filter_`（整串等值）和 `ngram_bloom_filter_`（InnerMatch / PrefixMatch / PostfixMatch，要求串长不小于 `DEFAULT_SKIPINDEX_MIN_NGRAM_LENGTH`）。

`Metrics` 是一个 `variant`，覆盖 bool、各宽度整数、float/double、string/string_view；查询侧把字面量装进 `Metrics` 传进来，统计侧用 `std::holds_alternative<T>` 校验类型一致——类型不符一律返回假（保守，不剪枝）。

### PreparedInQuery 预计算查询边界

`PreparedInQuery` 持一份 `values_`（IN 列表，元素为 `Metrics`）和一个可选的 `bounds_`（`std::pair<Metrics, Metrics>`）。它存在的意义是把"从 IN 列表算 min/max"这件事从每个块的判断里提出来，只做一次。`FloatFieldChunkMetrics::CanSkipPreparedIn` 若发现 `bounds_` 有值，就直接走 `CanSkipBinaryRange(bounds->first, bounds->second, true, true)` 做区间判定；否则才退回逐值 `CanSkipIn`。`IntFieldChunkMetrics` 与 `StringFieldChunkMetrics` 也有同样的分支——有 bounds 且没有 bloom 时用区间判定。字符串版 `CanSkipIn` 的注释里专门指出一个坑：不能用 `string_view::empty()` 当"未设置"的哨兵，因为空串 `""` 是合法查询值，否则 `IN("", "zzz")` 会被错误收缩成 `["zzz","zzz"]` 而误剪一个值域跨 `["","b"]` 的块。

### SkipIndexStatsBuilder 负责造统计

`SkipIndexStatsBuilder` 有两个 `Build` 重载：一个吃 Parquet 的 `parquet::Statistics`（footer 统计），一个吃 Arrow 的 `RecordBatch` 列表（逐列扫描）。内部 `metricsInfo<T>` 汇总 total_rows、null_count、min、max、contains_true/false、`unique_values_` 与 `ngram_values_`。`ProcessFieldMetrics` 在读 Parquet 时有一条重要防线：INT8/INT16 在 Parquet 里物理存成 INT32，若 footer 损坏或缺注解导致值超出 T 的范围，直接返回 `std::nullopt` 降级为 NONE 统计，而不是窄化转换把合法范围变成错误剪枝。`LoadMetrics` 按类型组装对应的 metrics 子类，`WithNullState` 用 `NullStateFromCounts` 把 null 比例落到四态之一，`enable_bloom_filter_` 开关决定是否为整型/字符串构建布隆过滤器。

## 怎么实现的

### 一次块级判定的完整路径

以 `UnaryExpr` 的范围过滤为例：表达式在初始化时通过 `GetFieldSkipMetrics` 拿到一个 `FieldSkipMetricsView` 并存为 `skip_view_`；执行到每个块时调用 `skip_view_.CanSkipUnaryRange<T>(chunk_id, expr_type, val)`。视图内部先 `MetricsAt(chunk_id)` 拿到该块 metrics，再走 `Precheck`：`Precheck` 有两条元数据级短路——若 `GetNullState()` 是 `AllNulls`，直接返回真（整块可跳，因为全空块对任何比较都不可能命中）；若 `!HasUsableStats()`，直接返回假（fail open）。两者都不命中才返回 `std::nullopt`，交给具体 metrics 的 `CanSkipUnaryRange`。这条顺序被注释明确：AllNulls 优先于缺失边界，未知/缺失统计一律 fail open。

### 边界判定收敛到一个函数

所有数值型的单值范围判定都收敛到 `RangeShouldSkip(value, lower_bound, upper_bound, op_type)`：

- Equal：值大于上界或小于下界时跳过。
- LessThan：值小于等于下界时跳过（块里的最小值都不比查询值小，没有比它更小的）。
- LessEqual：值小于下界时跳过。
- GreaterThan：值大于等于上界时跳过。
- GreaterEqual：值大于上界时跳过。

双值区间版 `RangeShouldSkip(lower_val, upper_val, lower_bound, upper_bound, lower_inclusive, upper_inclusive)` 根据开闭组合精确选择四个不等号之一：例如双闭区间用 `lower_val > upper_bound || upper_val < lower_bound`，双开区间用 `lower_val >= upper_bound || upper_val <= lower_bound`。这些不等号是"块值域与查询范围不相交"的严格数学表达——写成 `<=` 还是 `<` 直接决定边界相等时会不会误剪，是这类代码最容易出错的地方。

### 整型的布隆过滤器快路径

`IntFieldChunkMetrics::CanSkipUnaryRange` 在 `op_type == Equal` 且 `bloom_filter_` 存在时，不走 min/max 比较，而是 `bloom_filter_->Test(typed_val 的字节)`：测试为假（一定不存在）才跳过，为真（可能存在）则保守不跳。布隆过滤器有假阳性无假阴性，正好符合剪枝"宁可多扫不可错跳"的要求。`CanSkipIn` 在有 bloom 时对每个查询值逐个 Test，只要有一个 Test 为真就不跳；无 bloom 时才把 IN 列表收成 min/max 走区间判定。`CanSkipPreparedIn` 进一步：无 bloom 且有 bounds 时直接用区间，省掉逐值扫。

### 字符串的 ngram 匹配剪枝

`StringFieldChunkMetrics::CanSkipUnaryRange` 对 PrefixMatch / InnerMatch / PostfixMatch 有一条专门路径：当 `ngram_bloom_filter_` 存在且查询串长度不小于 `DEFAULT_SKIPINDEX_MIN_NGRAM_LENGTH` 时，用 `ExtractNgrams` 把查询串切成 ngram 集合，只要有一个 ngram 在块级 ngram 布隆里 Test 为假，就断定整块不可能匹配、直接跳过。短于阈值的串不走这条路（ngram 太短没有区分度），退回不剪枝。Equal 分支同理：有整串 bloom 用 bloom，没有才用字典序 min/max 的 `RangeShouldSkip`。

### 从块级跳过到整段跳过

`PhyTermFilterExpr` 展示了 SkipIndex 的两个使用层次。逐块层：执行时对每个 `chunk_id` 调 `skip_view_.CanSkipInQuery(chunk_id, skip_query)`，其中 `skip_query` 由 `GetSkipIndexQuery<T>()` 预先构造，把 IN 字面量批量转成 `PreparedInQuery`。整段层：`CanSkipSegment<T>()` 先把 IN 值收成 min/max，然后遍历所有 `num_data_chunk_` 个块，只有当**每个块**都被 `CanSkipBinaryRange` 判为可跳时，才把 `cached_bits_` 全量置 false、`cached_bits_inited_ = true`，并只对 `SegmentType::Sealed` 段返回真——等于在主键缓存初始化之前就把整个段排除。段是 growing 时不做这个合并，因为 growing 段的块统计不稳定。这种"逐块剪枝 + 整段短路"的两级结构，是 SkipIndex 成本优势的来源。

### 类型白名单与 fail-open 纪律

`skipindex_detail::IsAllowedType` 定义谁能用：`isAllowedType` 覆盖 integral、floating point、`std::string`、`std::string_view`，`isDisabledType` 排除 `milvus::Json` 与 `bool`，`value = allowed && !disabled`；`in_value = allowed`（bool 的 IN 由布尔 metrics 单独支持）。视图里有一组 SFINAE 重载：允许类型走真实判定，不允许类型直接返回假。`FieldSkipMetricsView` 的注释还列出三种 fail-open 场景——未绑定字段、缺失列表、越界块号、provider 返回 null——全部落到共享 `defaultFieldChunkMetrics`（一个 `NoneFieldChunkMetrics`），它对所有询问都答"不能跳"。这套纪律保证 SkipIndex 永远不产生假阴性：最坏情况只是没优化，绝不漏掉本该命中的行。

<figure class="wiki-viz" data-viz="milvus-skip-skip-fork" data-kind="flow-chart" data-title="块级判定不合直接跳过的分支"></figure>

## 一次操作里数据怎么变

拿一次 `age > 90` 的 sealed 段查询走一遍。第一帧，初始化：表达式从段拿到 age 字段的 `FieldSkipMetricsView`，`FromProvider` 调用一次 `GetSkipMetricsList()`，发现 provider 提供列表，于是 `list_` 指向 age 列的每块统计数组，`per_chunk_fallback_` 为假。第二帧，准备查询值：把 90 装进 `Metrics`，`op_type` 记为 GreaterThan，这个值在整个表达式生命周期里只构造一次。

第三帧，进入第一个块。`MetricsAt(0)` 按块号从列表取出该块的 `FloatFieldChunkMetrics`：`has_value_` 真，`null_state_` 为 NoNulls，`min_ = 18`、`max_ = 65`。`Precheck` 两道短路都不命中（既非 AllNulls 又有统计），进入 `CanSkipUnaryRange`；`std::holds_alternative<float>` 通过，调 `RangeShouldSkip(90.0, 18.0, 65.0, GreaterThan)`，命中 `value >= upper_bound`（90 >= 65），返回真。块被整块跳过——这一帧里没有读任何一行的 age。

第四帧，进入第二个块，min=70、max=120。`RangeShouldSkip(90, 70, 120, GreaterThan)` 中 `90 >= 120` 为假，返回假：这一块不能跳，表达式照常在块内逐行比较，把满足 `age > 90` 的行写进结果位图。第五帧，若换一个场景——主键 IN 查询且 `CanSkipSegment` 发现所有块都可跳——则 `cached_bits_` 被一次性写成全 false，整个段的扫描被短路。

第六帧，换成主键 `IN (101, 205)` 的等值查询。表达式先由 `GetSkipIndexQuery<T>()` 把两个字面量转成 `PreparedInQuery`，内部 `values_` 装两个 `Metrics`，`bounds_` 记下 min=101 / max=205，这份结果在所有块之间复用、只算一次。若该字段的整型统计带 `bloom_filter_`，每个块先对 101 与 205 各做一次 `Test`：只要有一个测试为真（可能存在），就判定"不能跳"、照常逐行验；只有两个都测为假，才整块跳过。布隆的假阳性在这里只带来多扫，不会漏掉真的命中行。

第七帧，遇到一个 `AllNulls` 的块。`Precheck` 在第一道短路里读到 `GetNullState() == AllNulls`，直接返回真——全空块对任何比较都不可能命中，连 min/max 都不用查就跳过。这与"统计缺失"的块形成对照：后者的 `HasUsableStats()` 为假，`Precheck` 返回假、fail open、照常扫描。两种返回都是布尔，但一个来自"确定可以跳"，一个来自"不敢跳"，方向相反。

第八帧，字段被替换或删除。`LoadSkipSource` / `Erase` 改动字段映射时都持写锁，`Clone` 时持读锁复制 provider 指针；视图通过 `owner_` 继续持有旧列代的统计内存，请求租约保证它在本次执行结束前不被回收，所以正在跑的查询不会看到"统计和布局错代"。整个过程里，SkipIndex 自身不改变任何行数据——它只决定哪些块的数据根本不被读取，命中行的产出仍由表达式与上层扫描负责。

## 关键取舍

**元数据精度 vs 元数据体积。** 每块多记 min/max、布隆、ngram 布隆，剪枝能力更强，但 `cell_size_` 更大、构建更慢。源码用 `enable_bloom_filter_` 把这部分做成可选：关掉时整型/字符串只留 min/max，块元数据压到两个边界值，构建快但等值查询只能靠范围排除；打开时等值查询几乎能秒排不存在的键。

**fail open vs 激进剪枝。** 遇到未知统计、类型不符、越界块号，一律"不能跳"。代价是这些情况下优化失效、退回全扫；收益是绝不会错跳一行，正确性永远成立。这是索引类代码不可妥协的底线——假阳性（多扫）只是慢，假阴性（漏行）是错误结果。

**一次解析 vs 逐块调用。** `GetSkipMetricsList()` 让视图一次拿到列表、后续按 `chunk_id` 索引；`GetSkipMetrics(chunk_id)` 则是老契约的逐块回退。列表路径快，但要求 provider 在一次调用里交出整列统计并承诺生命周期；逐块路径慢一点，却让最小 producer 只实现一个方法也能接入。三态返回值把"不支持列表""支持但无统计""支持且有"区分开，避免把"没有统计"误当成"逐块再问问"。

**段级合并只给 sealed。** `CanSkipSegment` 只在 `SegmentType::Sealed` 时把全块可跳合并成整段短路；growing 段统计还在变，不做这个合并。这是稳定性与收益之间的权衡——牺牲 growing 段的一次短路机会，换取不被中间态统计误导。

## 边界与常见误解

- **误解一：SkipIndex 剪枝的粒度是 segment。** 不是。基本粒度是 chunk，`chunk_id` 索引 `SkipMetricsList`；整段跳过只是 `CanSkipSegment` 在"所有块都可跳且段为 Sealed"时的进一步合并，是叠加在块级之上的优化。
- **误解二：SkipIndex 会返回命中行或缩小块内候选。** 不会。它只回答"整块能不能跳"，返回布尔；块一旦判定不能跳，就交给表达式逐行验证，SkipIndex 不参与块内定位。
- **误解三：统计缺失时会保守地跳过。** 恰恰相反。未绑定字段、空列表、越界块号、provider 返回 null，全部落到 `NoneFieldChunkMetrics`，对所有询问回答"不能跳"（fail open）。SkipIndex 只有假阳性没有假阴性。
- **误解四：等值查询一定用 min/max 比较。** 不一定。整型/字符串有 `bloom_filter_` 时，Equal 走布隆 Test；有假阳性无假阴性，测试为真只是"可能存在"，仍要逐行验。字符串模式匹配还有独立的 ngram 布隆路径。
- **误解五：null 块一定有值域统计。** 不一定。`Precheck` 里 `AllNulls` 状态独立于 `HasUsableStats()`，全空块没有 min/max 也会被跳过；null 状态四态（Unknown/NoNulls/SomeNulls/AllNulls）与边界可用性是两套正交信息。
- **误解六：bool 和 Json 字段走数值范围剪枝。** 不走。`IsAllowedType` 把 `milvus::Json` 与 `bool` 列入 disabled，数值范围判定对它们返回假；bool 的 IN 剪枝由 `BooleanFieldChunkMetrics` 用 has_true/has_false 单独处理。
- **误解七：bounds 与逐值 IN 判定结果总是一样。** 对无 bloom 的数值型，把 IN 列表收成 min/max 再判区间，与逐值判定等价（因为值域单调）；但对字符串要小心空串哨兵问题，源码专门避免了用空 `string_view` 当"未设置"。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/core/src/index/SkipIndex.h` | `SkipIndex` / `FieldSkipMetricsView` / `Precheck` | 字段绑定、视图解析、fail-open 短路与块级判定入口 |
| `internal/core/src/index/SkipIndex.cpp` | `MetricsAt` / `defaultFieldChunkMetrics` | 块统计取值与永不为空的默认哨兵 |
| `internal/core/src/index/skipindex_stats/SkipIndexStats.h` | `FieldChunkMetrics` / `RangeShouldSkip` / `SkipIndexStatsBuilder` | 统计家族、边界判定函数与统计构建 |
| `internal/core/src/index/FieldChunkMetricsProvider.h` | `FieldChunkMetricsProvider` / `SkipMetricsList` | 统计提供接口与三态快路径 |
| `internal/core/src/exec/expression/TermExpr.cpp` | `CanSkipSegment` / `GetSkipIndexQuery` | 逐块 IN 剪枝与整段短路 |

## 参考

- [Milvus 源码：SkipIndex.h](https://github.com/milvus-io/milvus/blob/master/internal/core/src/index/SkipIndex.h)：查询侧视图、fail-open 短路与块级判定入口。
- [Milvus 源码：SkipIndexStats.h](https://github.com/milvus-io/milvus/blob/master/internal/core/src/index/skipindex_stats/SkipIndexStats.h)：统计类型家族、`RangeShouldSkip` 与构建器。
- [Milvus 源码：FieldChunkMetricsProvider.h](https://github.com/milvus-io/milvus/blob/master/internal/core/src/index/FieldChunkMetricsProvider.h)：统计提供接口与列表快路径三态约定。

## 与主核 / AI 的关系

主核（`engine/db/`）的段级 zone map（min/max 摘要）与这里的 SkipIndex 是同一类思想：在扫描前用极小的元数据把确定不可能命中的块排除掉，都属于"粗粒度剪枝"而非"精确定位"。

1. **剪枝与定位分层。** SkipIndex 只管"要不要扫这块"，命中交给 Sorted/Inverted 或逐行验证；主核的 zone map 与索引扫描也是前后两级，职责分离让各自成本模型独立可控。
2. **fail open 是正确性底线。** 未知统计一律"不能跳"，对应主核对 NULL 摘要的保守处理——宁可多扫，不可漏行。
3. **块统计与列代绑定。** provider 与它描述的布局住在同一个列代，靠共享所有权和读租约保证一致；主核的页摘要与页版本也有同样的"摘要不能与数据错代"约束。
4. **边界不等号要逐字校对。** `RangeShouldSkip` 里 `<=` 与 `<` 的差别决定边界相等时是否误剪，这类细节回源码逐条确认，是把文档写准的关键，AI 生成时尤其容易在这里出软错。
5. **不照抄清单措辞。** 清单写"段块"，实仓剪枝粒度是 chunk、整段跳过是 Sealed 段的二级合并；回源码确认后再落笔，才能区分"基本机制"与"叠加优化"。

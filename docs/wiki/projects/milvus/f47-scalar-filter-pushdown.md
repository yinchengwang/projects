---
project: milvus
feature: scalar-filter-pushdown
title: 标量过滤表达式：谓词下推到段扫描，无效行不进距离计算
page_type: feature
schema_version: 2
refs:
  - path: internal/core/src/exec/operator/FilterBitsNode.cpp
    symbols: [ConvertPredicateToFilteredBitset, PhyFilterBitsNode, GetOutput, CanExecuteAllAtOnce, null_rejecting, need_process_rows_, ExprResCacheManager, WaitPrefetch]
  - path: internal/core/src/exec/expression/ConjunctExpr.cpp
    symbols: [PhyConjunctFilterExpr, Eval, input_order_, ThreeValuedLogicOp, BuildActiveBitmap, SkipFollowingExprs, set_bitmap_input, is_and_]
  - path: internal/core/src/exec/expression/Expr.cpp
    symbols: [ReorderConjunctExpr, numeric_expr, indexed_expr, string_expr, membership_expr, json_expr, compare_expr, Reorder]
  - path: internal/core/src/exec/expression/Expr.h
    symbols: [CanUseSkipFilter, SkipChunkFn, FieldSkipMetricsView, FilterType, ExprSet]
  - path: internal/core/src/exec/expression/BinaryRangeExpr.cpp
    symbols: [PhyBinaryRangeFilterExpr, Eval, ExecRangeVisitorImpl, bitmap_input]
  - path: internal/featureusage/counters.go
    symbols: [FeatureFilterPathScalarIndex, FeatureFilterPathBruteForce, FeatureExprCacheHit]
---

# 标量过滤表达式：谓词下推到段扫描，无效行不进距离计算

## 先讲个场景

你对一个一亿行的集合发起带条件的相似搜索：`color = 'red' AND price < 100`，topk=10。如果先算完一亿行到查询向量的距离、再挑出满足条件的行，那是灾难——距离计算是最贵的操作。正确的做法是**先在标量列上算出哪些行满足条件，得到一张位图，再让向量搜索只碰这张位图里标记的行**。

Milvus 把这件事做成一条独立的执行算子链：`PhyFilterBitsNode` 在段内求值表达式树，产出一个"被排除行"的 `TargetBitmap`；所有条件用 `AND`/`OR` 组合成 `PhyConjunctFilterExpr`，它按代价把子条件重排，并在 AND 链里遇到"当前没有一行还活着"时直接短路跳过后续子条件；产出位图后交给向量搜索，搜索路径把它当作 `BitsetView` 过滤掉无效行。到这里有三个关键问题：条件树怎么排顺序才最省？NULL/UNKNOWN 怎么处置？位图算完之后，如果一行都不剩，搜索路径能不能完全跳过距离计算？这一页按源码逐段回答。

## 一句话职责

`PhyFilterBitsNode` 把用户谓词编译成表达式树并在段上求值，产出"排除行"位图；`PhyConjunctFilterExpr` 按 `ReorderConjunctExpr` 给出的代价顺序逐子条件求值、用 `BuildActiveBitmap` 做 AND 短路、跳过后续子树；向量搜索拿到位图后只扫描命中行，位图为空则直接返回，不做任何距离计算。

## 机制是什么

### 三个执行层次的职责切分

标量过滤不是一段函数，而是三层各管一件事。

**表达式层**是 `PhyConjunctFilterExpr`（`ConjunctExpr.cpp`）与各种叶子表达式（`PhyBinaryRangeFilterExpr`、`PhyUnaryRangeFilterExpr`、`PhyBloomFilterExpr` 等）。它只负责"对当前批次的行求值，产出布尔向量"，并维护三值逻辑（TRUE/FALSE/UNKNOWN）与行级掩码传递。

**算子层**是 `PhyFilterBitsNode`（`FilterBitsNode.cpp`）。它把表达式求值包装成一个执行算子：接收输入批、驱动 `ExprSet::Eval`、把结果布尔向量转成"排除行"位图、处理缓存与可观测性。它还负责把 UNKNOWN 折叠进排除集合。

**搜索层**是上一页讲的 `SearchOnSealed` / `SearchOnGrowing` / `SearchOnIndex`。它拿到位图（`BitsetView`），在扫段时跳过被排除的行。两层之间通过 `GetOutput` 产出的 `RowVector` 传递位图——**过滤不是"搜完再筛"，而是"先筛出位图再搜"**。

### 位图方向：1 表示"排除"，不是"命中"

`ConvertPredicateToFilteredBitset` 的注释写得非常明确：`FilterBitsNode` 输出的是 *filtered-row bitset*，**1 表示被排除**。SQL 语义下谓词只有在"确定为 TRUE"时才通过，所以 UNKNOWN/NULL 必须和 FALSE 一起被排除。

实现上分两条路：`valid.all()` 为真（没有无效行）时直接 `data.flip()` 返回 true——把"谓词为假"翻转成"排除为真"，走的是免拷贝快路径；否则先 `data.inplace_and(valid, size)` 把有效位与谓词结果相与，再 `data.flip()`，最后 `valid.set()` 把 valid 位图复位。也就是说，**命中行 = 位图中为 0 的位**，这与很多系统"1 表示命中"的位图相反。读图或对接时若把方向搞反，结果会完全颠倒。

### 表达式重排：最廉价的先算

`ReorderConjunctExpr`（`Expr.cpp`）在计划优化阶段对 AND  conj 的子表达式排序。它把每个子条件按类型分桶：`numeric_expr`、`indexed_expr`（段上已有索引的列）、`string_expr`、`membership_expr`（bloom_match / roaring_match）、`light_conjunct_expr`、`other_expr`、`array_expr`、`str_like_expr`、`array_like_expr`、`json_expr`、`json_like_expr`、`heavy_conjunct_expr`、`compare_expr`。

最终的 `reorder` 顺序是：命名空间列 → 数值列（"fastest to evaluate"）→ 有索引的列 → 字符串列 → 成员探测 → 轻量 conj → 其他 → 数组 → 字符串 LIKE → 数组 LIKE → JSON → JSON LIKE → 重量 conj → 两列比较（最贵）。注释直言"expensive to evaluate"的 JSON 排在后面，"most expensive, comparing two columns"的 `compare_expr` 排最后。这个顺序不是按用户书写顺序，也不是随机——**按"每行求值代价"从低到高**，让廉价条件先把行剪掉，昂贵条件只需在幸存行上算。

### 短路与三值逻辑

`PhyConjunctFilterExpr::Eval` 逐子条件求值。第一个条件的结果直接作为 `result`；之后每个用 `ThreeValuedLogicOp::And`（或 `Or`）与已有结果合并。每轮结束用 `BuildActiveBitmap` 根据合并结果造一张"仍活跃行"位图，与父级掩码相与后检查 `active_rows.none()`——一旦没有任何行还活着，就 `SkipFollowingExprs(i+1)` 并 return，后续昂贵子条件根本不会执行。

`EvalCtx` 的 `bitmap_input` 是跨子条件的行级掩码：跳过后续表达式时通过 `folly::makeGuard` 恢复父级持有的位图，保证不污染上层。构造 `ExprSet` 时传入 `null_rejecting=true`，让 conjunction 把 UNKNOWN 行尽早从活跃集合剔除——因为 `PhyFilterBitsNode` 本来就会把 UNKNOWN 折叠进排除集合，两者语义一致。

### 整批一次执行与逐批循环

`PhyFilterBitsNode::GetOutput` 有两条执行路径。`exprs_->CanExecuteAllAtOnce()` 为真时走快路径：设 `SetExecuteAllAtOnce()`，一次 `Eval` 产出整个位图，就地 `flip`，跳过逐批 append 与拷贝。否则走循环：while (`num_processed_rows_ < need_process_rows_`) 反复 `Eval`，把每批的位图与 valid 位 `append` 起来，最后统一 `ConvertPredicateToFilteredBitset`。快路径的触发条件是"所有表达式都能整批执行"，例如 `AlwaysTrueExpr`、`ColumnExpr`、`CompareExpr` 各自实现了 `CanExecuteAllAtOnce`。

### 位图缓存的两阶段复用

`ExprResCacheManager` 是进程级缓存，键是 `(segment_id, FilterBitsNode 签名 + 动态过滤上下文)`。`GetOutput` 开头尝试读缓存：只有 sealed 段、开了 expr cache、cache key 非空、快照具备缓存身份时才命中。两阶段搜索里，Stage 1 算出的位图被缓存，Stage 2 直接复用（命中时打 `FeatureBit::ExprCacheHit`）。写入发生在计算完成后，`v.result` 与 `v.valid_result` 都 clone 一份放进缓存。注意 `bloom_match` 子树被判定为不可缓存（ToString 的精简键无法区分不同的 filter blob），含它的谓词整棵都不缓存——这个"不可缓存向上传播"的规则避免了错误复用别人的位图。

<figure class="wiki-viz" data-viz="milvus-filter-tree-eval" data-kind="tree-ops" data-title="过滤表达式树在段上的求值路径：按代价排序、AND 短路、跳过子树"></figure>

## 数据结构长什么样

### 排除位图与有效位图

`PhyFilterBitsNode::GetOutput` 里有两个 `TargetBitmap`：`bitset`（谓词结果，翻转后成为排除位图）与 `valid_bitset`（有效行位图）。两者等长，都是 `need_process_rows_`——即 `query_context_->get_active_count()`。返回的 `ColumnVector` 同时携带这两个位图：`std::make_shared<ColumnVector>(std::move(bitset), std::move(valid_bitset))`。下游据此既知道"哪些行被过滤"，也知道"哪些行是 NULL/无效"。

`ConvertPredicateToFilteredBitset(data, valid, size)` 对这两个视图做原地变换：无无效行时只 flip data；有无效行时 `data.inplace_and(valid, size)` 再 flip，并把 valid 全部置位（复位，因为排除信息已经合并进 data）。`valid.all()` 这个判断本身就是一条快路径——绝大多数不含 nullable 字段的集合都走它。

### 子条件桶与 reorder 向量

`ReorderConjunctExpr` 声明了 13 个 `std::vector<size_t>` 桶，每个存子条件在 `inputs_` 里的下标。它遍历输入，按 `input->name()`、列数据类型、是否 `IsSource()`、是否 `HasIndex()` 把条件放进不同桶。特殊处理包括：GIS 拆分的 coarse 节点放进 `indexed_expr`（早跑，用 R-Tree 位图剪枝）、refine 节点放进 `heavy_conjunct_expr`（晚跑，只精修幸存行）；`namespace` 列条件被单独挑出来放最前；`PhyBloomFilterExpr`/`PhyRoaringFilterExpr` 放进 `membership_expr`（无索引、每行一次哈希/二分，成本近似字符串比较，必须排在数值与索引条件之后）。最后按固定顺序把所有桶拼接进 `reorder`，`AssertInfo(reorder.size() == expected_size)` 校验不漏项，再 `expr->Reorder(reorder)` 写回。

### ExprSet 与批量执行开关

`ExprSet`（`Expr.h`）持有表达式列表与 `null_rejecting` 标志，提供 `Eval`、`WaitPrefetch`、`CanExecuteAllAtOnce`、`SetExecuteAllAtOnce`。`CanUseSkipFilter(is_nullable, null_rejecting)` 是一个 constexpr 判定：**只有消费者把 UNKNOWN 当 FALSE 处理（null_rejecting=true），才允许跳过 nullable chunk**，否则（比如在 NOT 下面）必须正常求值——注释明确警告了这条约束。`SkipChunkFn` 类型刻画了按 chunk 的跳过判定，签名 `(FieldSkipMetricsView&, int64_t chunk_id) -> bool`：字段的 skip view 只解析一次，实现按 chunk_id 索引，不重复查字段。

### 三值逻辑与活跃位图

`ThreeValuedLogicOp::And/Or` 对两个 `ColumnVector` 做三值逻辑合并。`BuildActiveBitmap(all_flat_result)` 从合并结果造出"仍活跃行"位图，供短路判断和下一个子条件使用。`FilterType` 枚举只有 `sequential` 与 `random` 两种访问方式，表达式据此决定是按顺序扫还是按偏移随机取。

### 执行算子的内部状态

`PhyFilterBitsNode` 持有几个关键成员，决定了它的驱动节奏。`input_` 是 `AddInput` 接收的输入批（它可能不承载真实数据，因为过滤的输入主要是段列）；`need_process_rows_` 在构造时定死为 `query_context_->get_active_count()`；`num_processed_rows_` 从 0 开始，逐批累加或在快路径里一次设为 `col_vec_size`。`AllInputProcessed()` 比较二者相等就算完成，`IsFinished()` 直接转发它。`enable_expr_cache_` 与 `expr_cache_key_` 是缓存开关与键，`query_context_`、`operator_context_` 提供执行上下文。这套状态很薄——算子本身不存位图，位图在 `GetOutput` 里现算现返（或现取缓存），生命周期交给返回的 `RowVector`。

### 缓存条目的三元组

`ExprResCacheManager::Value` 装三样东西：`result`（排除位图的 clone）、`valid_result`（有效位图的 clone，可空）、`active_count`（算这张位图时的可见行数）。`Get` 时要求 `cached.result->size() == need_process_rows_` 才算命中——**active_count 不一致会导致位图长度不匹配，缓存直接作废**。这让"同一段、同一谓词但不同可见行数"的两阶段搜索不会误用旧位图。键是 `ExprCacheHelper::MakeKey(cache_segment, snapshot, expr_cache_key_)`，把段、快照与谓词签名绑在一起，任何一维变化都落到不同键上。

<figure class="wiki-viz" data-viz="milvus-filter-bitmap-state" data-kind="collection-state" data-title="扫段时谓词命中位图的逐批累积与翻转状态"></figure>

## 怎么实现的

### 第一步：谓词被编译成表达式树并挂到段上

用户的 `WHERE` 条件经 parser 与 plan 层编译成表达式树：`AND`/`OR` 节点是 `PhyConjunctFilterExpr`，叶子是各类 `Phy*FilterExpr`。`PhyFilterBitsNode` 的构造函数接收 `plan::FilterBitsNode`，把 `filter->filter()` 放进 `ExprSet`。构造时显式传 `/*null_rejecting=*/true`，并记下 `need_process_rows_ = query_context_->get_active_count()` 与 `num_processed_rows_ = 0`。表达式层与算子层由此绑定：算子只管驱动，语义在表达式树里。

### 第二步：优化阶段按代价重排 conj 子条件

`OptimizeCompiledExprs` 调用 `ReorderConjunctExpr`。它先 `SplitFuseGISConjunct` 把同列几何谓词拆成 coarse+refine 两个节点（coarse 进 `indexed_expr` 早跑，refine 进 `heavy_conjunct_expr` 晚跑），然后按上一节的分桶规则把每个子条件归类。对 LIKE 子条件还有批量 ngram 优化：AND conj 中有多个可用 ngram 索引的 LIKE 时，记录 `like_indices`，运行时创建 `PhyLikeConjunctExpr` 合并算，`reorder` 里为它预留 `inputs.size()` 这个位置。排序完成后 `expr->Reorder(reorder)` 把新顺序写回 `input_order_`。注意注释明确不递归进 `PhyLogicalUnaryExpr`（NOT）——GIS 拆分的 all-ones valid 在 NOT 下会把 null 几何行错误地选进来，所以重排遇到 NOT 就停。

### 第三步：构造期按缓存资格决定 key

`PhyFilterBitsNode` 构造时若 `get_enable_expr_cache()` 为真，会检查表达式树里每个表达式 `IsCacheable()`。只要有一个不可缓存（典型是 `bloom_match` 子树，其精简 ToString 键无法区分不同 filter blob），整棵树就放弃缓存——这个"向上传播"是正确性关键。全部可缓存时才用 `BuildExprCacheKey` 造键：`filter.ToString()` 加上（若有 TTL 字段）`entity_ttl_field` 与 `entity_ttl_physical_time_us`。TTL 参与键是因为 TTL 过滤结果随时间变化，不能跨时间点复用。

### 第四步：GetOutput 先查缓存，命中就直接返回

`GetOutput` 开头做取消检查，再算 `can_use_cache`：需要 `enable_expr_cache_`、key 非空、`ExprCacheHelper::HasCacheIdentity(segment, snapshot)`、段类型是 `Sealed`、`ExprResCacheManager::IsEnabled()` 五个条件同时成立。命中时用 `ExprCacheHelper::MakeKey` 造完整键，`Get` 出 `cached`，要求 `cached.result` 非空且 `size == need_process_rows_`，然后 clone 结果与 valid 位图包成 `RowVector` 返回，并打 `FeatureBit::ExprCacheHit`。两阶段搜索的 Stage 2 就是这样省掉重复标量计算的。

### 第五步：未命中时先等预取，再计时求值

`exprs_->WaitPrefetch()` 等待异步预取完成（列数据提前加载到内存，与求值重叠）。之后记录 `scalar_start`，`EvalCtx eval_ctx` 准备好求值上下文。若开了 trace，`AutoSpan` 会记下 `input_rows`、`segment_id`、`cache_hit`、`prefetch_wait_us`、`passed_rows`、`filter_scalar_work_us` 等属性——`passed_rows` 用 `filtered.size() - filtered.count()` 算出，因为位图里 1 是排除，0 才是通过。这段可观测性代码是理解"位图方向"的直接证据。

### 第六步：快路径——CanExecuteAllAtOnce 一次算完整张位图

`exprs_->CanExecuteAllAtOnce()` 为真时，`GetOutput` 打事件 `expr_execute_all_at_once`，设 `SetExecuteAllAtOnce()`，一次 `exprs_->Eval(0, 1, true, eval_ctx, results_)`。`AssertInfo(results_.size() == 1 && results_[0] != nullptr)` 校验结果唯一，`dynamic_pointer_cast<ColumnVector>` 后断言 `IsBitmap()`。取 `TargetBitmapView view` 与 `valid_view`，直接 `ConvertPredicateToFilteredBitset` 就地翻转，`num_processed_rows_ = col_vec_size`，再断言 `col_vec_size == need_process_rows_`。整条路径没有 append、没有临时位图拷贝，是最省的执行形态。

### 第七步：慢路径——逐批 Eval 并 append 位图

不能整批执行时，进入 while 循环：`exprs_->Eval(0, 1, true, eval_ctx, results_)` 每次产出一个位图 `ColumnVector`，把它的数据视图 `append` 进 `bitset`、valid 视图 `append` 进 `valid_bitset`，累加 `num_processed_rows_`。循环结束后用 `ConvertPredicateToFilteredBitset(bitset_view, valid_bitset_view, bitset.size())` 统一翻转，并断言两个位图长度都等于 `need_process_rows_`。这条路径为需要分批的表达式（例如受 batch size 限制的操作）保留了通用性。

### 第八步：ConjunctExpr 逐子条件求值与 AND 短路

`PhyConjunctFilterExpr::Eval` 是短路的核心。`input_order_` 若为空就初始化成自然顺序（0..n-1）。第一个子条件求值后直接成为 `result` 并 `take_bitmap_input()` 保存父级掩码（guard 负责恢复）；之后每个子条件的结果用 `ThreeValuedLogicOp::And`（或 `Or`）合并进 result。合并后若 `i == last_eval_pos`（最后一个要执行的条件），直接 break——它不需要再做 skip 判断。否则 `BuildActiveBitmap(all_flat_result)` 造活跃位图，与继承掩码相与；`active_rows.none()` 为真时 `SkipFollowingExprs(i+1)` 并 return——**这就是"先算最廉价的，无行存活就跳过昂贵子树"的落地点**。否则 `context.set_bitmap_input(active_rows)` 把活跃行传给下一个子条件，让叶子表达式只在幸存行上算。

### 第九步：叶子表达式用 bitmap_input 限制求值范围

`PhyBinaryRangeFilterExpr::Eval`（`BinaryRangeExpr.cpp`）一进来 `WaitPrefetch()`，按列数据类型 `switch` 到 `ExecRangeVisitorImpl<int32_t>` / `<float>` / `<std::string_view>` 等具体实现。它读 `context.get_offset_input()` 判断是否按偏移取数，并在求值过程中用 `context.get_bitmap_input()`（`bitmap_input`）作为行级掩码——这正是 conj 传下来的活跃位图。所以 AND 链里后算的条件只在前面条件留下的行上求值，不是在全段上重算一遍。

### 第十步：UNKNOWN 折叠与 null_rejecting 的一致性

`PhyFilterBitsNode` 构造时传 `null_rejecting=true`，`PhyConjunctFilterExpr` 据此在活跃集合里尽早丢弃 UNKNOWN 行。最终 `ConvertPredicateToFilteredBitset` 又把 valid 位与谓词结果相与后翻转，确保 NULL/UNKNOWN 行被计入"排除"。两处配合保证 SQL 三值语义：只有确定 TRUE 的行才通过，NULL 与 FALSE 都不进向量搜索。这也是为什么 `CanUseSkipFilter` 只在 null_rejecting 时才允许跳过 nullable chunk——否则 NOT 下的 NULL 语义会被跳过破坏。

### 第十一步：位图交给搜索层，空集直接返回

产出的 `RowVector` 里的排除位图被转成 `BitsetView` 交给向量搜索。在 `SearchOnIndex` 里，如果 `active_count == 0` 就 `FillEmptySearchResult` 直接返回；`SearchOnGrowing` 与 `SearchOnSealedColumn` 也有同样的"可见行数为 0 则填空结果"分支。当过滤位图排除掉所有行时，搜索层无需做任何距离计算——这正是"无效行不进距离计算"的最终兑现。`SearchOnIndex` 还会对位图做 `set_require_id_boundary(true)` 并要求 knowhere 尊重 ID 边界，保证过滤与可见性边界叠加后不会扫到冻结边界之后的行。

### 第十二步：可观测性与特征记账

整条链路埋了三类观测点：trace span（`PhyFilterBitsNode::Execute`、`PhyConjunctFilterExpr::Eval`，带 `passed_rows`、`filter_scalar_work_us` 等属性）；Prometheus 直方图 `internal_core_search_latency_scalar` 记录标量计算耗时（毫秒）；feature flag（`FeatureFilterPathScalarIndex`、`FeatureFilterPathBruteForce` 标记过滤走的是标量索引还是暴力路径，`FeatureExprCacheHit` 标记位图缓存命中）。这些记账让"过滤到底走了哪条路、省了多少"可以被事后解释，而不是只有最终结果。

<figure class="wiki-viz" data-viz="milvus-filter-search-order" data-kind="flow-chart" data-title="谓词求值先得位图再搜向量：位图为空直接返回，零距离计算"></figure>

## 一次操作里数据怎么变

一次 `color = 'red' AND price < 100` 的查询，段内 8 行数据形态如下：

1. **重排**：优化期把 `price < 100`（数值列）排到 `color = 'red'`（字符串列）之前，因为数值条件更廉价。执行顺序变成先 price 后 color。
2. **第一个条件**：`price < 100` 对 8 行求值，得到布尔向量 `[T,F,T,F,T,T,F,T]`，valid 全 true。`BuildActiveBitmap` 得到活跃行 `{0,2,4,5,7}`，`active_rows.none()` 为 false，把这张位图写进 `bitmap_input`。
3. **第二个条件**：`color = 'red'` 只在 `{0,2,4,5,7}` 上求值，得到 `[T,F,T,T,F]`，与前一个结果 And 后活跃行变成 `{0,2,4}`。这是最后一个条件，break，不再做 skip 判断。
4. **翻转**：`ConvertPredicateToFilteredBitset` 把"命中位图"翻转成"排除位图"：行 1、3、5、6、7 被排除（位=1），行 0、2、4 通过（位=0）。
5. **交给搜索**：位图转成 `BitsetView` 传给 `SearchOnIndex`。搜索只在 0、2、4 三行上算距离，其余 5 行的距离计算完全跳过。
6. **空集分支对照**：若第一步的条件把所有行都排除，`active_rows.none()` 为真，`SkipFollowingExprs` 跳过 color 条件；最终排除位图全 1，搜索层 `FillEmptySearchResult` 返回空结果，**一次距离都没算**。

值得注意的是第 2、3 步的"活跃行传递"：第二个条件不是对 8 行全算，而是用 `bitmap_input` 把范围缩到 5 行。条件越廉价、越靠前，后面昂贵条件要算的行就越少——这就是 `ReorderConjunctExpr` 按代价排序的全部收益。

再补一处容易被忽略的形态变化：位图在链路里换了三种含义。表达式层产出的是"谓词为 TRUE"的命中位图（1=命中）；`ConvertPredicateToFilteredBitset` 之后变成"排除位图"（1=排除）；到了 `BitsetView` 交给搜索层时，knowhere 侧用的是"这个 ID 是否被过滤掉"的语义，恰好与排除位图同向。三次变换里只有第二次是显式 flip，前两次是语义重解释——排障时若把"命中"与"排除"混为一谈，会以为过滤结果整体反了。

缓存维度也值得单独看一遍。两阶段搜索里，Stage 1 为 `(segment_id=42, 谓词签名, snapshot)` 算出一张位图并放入 `ExprResCacheManager`，`active_count=8`。Stage 2 若可见行数仍是 8，读缓存直接返回；若期间有新行写入，`need_process_rows_` 变成 10，`cached.result->size() != need_process_rows_` 成立，缓存作废重算。TTL 字段参与谓词签名意味着"带 TTL 的查询"在不同物理时间下落到不同键——时间不再是可变上下文，而是键的一部分。这套设计把"什么时候能复用过滤结果"完全交给键的构造，执行路径只需 `Get`/`Put`。

最后看短路对昂贵条件的实际节省。假设 conj 里有四个条件：数值 `price < 100`（每行约几次比较）、索引列 `status IN (...)`（走位图索引）、字符串 `color = 'red'`（逐字符比较）、JSON `attrs['x'] > 5`（每行解析 JSON）。重排后顺序就是这四个。第一段数值条件先在 8 行上算，把活跃行砍到 5；索引条件在 5 行上取位图并集，砍到 3；字符串条件在 3 行上算，砍到 2；JSON 条件只在 2 行上解析——相比按书写顺序让 JSON 在 8 行上全算，解析次数从 8 降到 2。若某个中间条件把活跃行砍到 0，`SkipFollowingExprs` 连后面那次 JSON 解析都省掉。

## 关键取舍

**排除位图而非命中位图。** 1 表示"排除"，可以直接作为 knowhere 的过滤位图使用，省一次取反；代价是语义反直觉，`passed_rows = size - count()` 这类换算要处处小心。

**按代价分桶重排，而非用户书写顺序。** `ReorderConjunctExpr` 硬编码了 14 档优先级（数值 → 索引 → 字符串 → 成员探测 → … → 两列比较）。收益是廉价条件先剪枝；代价是这套优先级是经验规则，新增表达式类型必须手动归桶，且 NOT 子树不参与重排。

**短路 + 三值逻辑。** `BuildActiveBitmap` 后 `none()` 就跳过后续子树，昂贵条件在空集上完全不算；代价是要维护 `bitmap_input` 的传递与 guard 恢复，逻辑复杂。

**整批一次执行的快路径。** `CanExecuteAllAtOnce` 时一次 Eval 就地翻转，省掉逐批 append；代价是每个表达式都要实现并正确回答这个能力查询。

**缓存向上传播的保守策略。** 任一子表达式不可缓存就整棵树放弃缓存。收益是绝不会因精简键冲突而错误复用位图；代价是含 `bloom_match` 的谓词永远无法享受两阶段缓存。

## 边界与常见误解

**误解一：以为位图里 1 表示"命中"。** 恰恰相反，`ConvertPredicateToFilteredBitset` 输出的是排除位图，1 表示被排除；UNKNOWN/NULL 和 FALSE 一起被排除。通过行数要算 `size - count()`。

**误解二：以为 AND 条件按用户书写顺序算。** `ReorderConjunctExpr` 在优化期按代价重排：数值列最快、索引列次之、JSON 与两列比较最慢。书写顺序不影响实际执行顺序。

**误解三：以为短路只是"结果假就停"。** 它基于 `BuildActiveBitmap` 的活跃行位图：`active_rows.none()` 才跳。部分行仍活跃时继续算，但通过 `bitmap_input` 只在幸存行上求值。

**误解四：以为每个条件都在全段上重算。** `EvalCtx` 的 `bitmap_input` 把前一个条件的活跃行传给下一个条件，后续叶子表达式只在幸存行上算——这是"谓词下推"的实质。

**误解五：以为位图排除了无关行，搜索还会"顺便"算距离。** 搜索层用 `active_count == 0`、`FillEmptySearchResult` 等分支在空集时直接返回，不发生任何距离计算。位图也带 `set_require_id_boundary(true)`，与 MVCC 可见边界叠加。

**误解六：以为 NULL 行会进入搜索。** `null_rejecting=true` 让 conj 尽早丢弃 UNKNOWN，`ConvertPredicateToFilteredBitset` 又把 valid 位相与后翻转，NULL 被计入排除集合。

**误解七：以为含 bloom_match 的谓词也能享受位图缓存。** 不行。`IsCacheable()` 检查会让不可缓存向上传播，整棵树放弃缓存——因为 bloom filter 的精简 ToString 键无法区分不同 filter blob，复用会出错。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/core/src/exec/operator/FilterBitsNode.cpp` | `PhyFilterBitsNode` / `GetOutput` | 算子驱动求值、快/慢两条路径、缓存读写 |
| `internal/core/src/exec/operator/FilterBitsNode.cpp` | `ConvertPredicateToFilteredBitset` | 谓词位图翻转为排除位图、UNKNOWN 折叠 |
| `internal/core/src/exec/expression/ConjunctExpr.cpp` | `PhyConjunctFilterExpr::Eval` | 按 input_order 求值、三值合并、AND 短路 |
| `internal/core/src/exec/expression/Expr.cpp` | `ReorderConjunctExpr` | 按代价分桶重排子条件 |
| `internal/core/src/exec/expression/Expr.h` | `CanUseSkipFilter` / `SkipChunkFn` | nullable chunk 跳过判定与按 chunk 跳过接口 |
| `internal/core/src/exec/expression/BinaryRangeExpr.cpp` | `PhyBinaryRangeFilterExpr` | 叶子范围求值，用 bitmap_input 限行 |
| `internal/featureusage/counters.go` | `FeatureFilterPathScalarIndex` / `FeatureExprCacheHit` | 过滤路径与缓存命中的特征记账 |

## 参考

- [Milvus 源码：exec/expression](https://github.com/milvus-io/milvus/tree/master/internal/core/src/exec/expression)：表达式树、 conj 重排与三值逻辑的实现。
- [Milvus 源码：FilterBitsNode](https://github.com/milvus-io/milvus/blob/master/internal/core/src/exec/operator/FilterBitsNode.cpp)：谓词到位图的算子实现与缓存策略。
- [Milvus 过滤表达式文档](https://milvus.io/docs/boolean.md)：用户侧布尔表达式与 NULL 语义。
- [Milvus 标量索引文档](https://milvus.io/docs/index-scalar.md)：哪些标量条件能走索引加速过滤。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）的 WHERE 过滤在 executor 里逐行判断，向量距离同样是最后才算；Milvus 把过滤独立成"先算位图、再喂搜索"的两段式，并用代价重排与短路把标量阶段压到最省。五条工程启示：

1. **把最贵的操作放到最后。** 距离计算最贵，所以一切过滤都在它之前完成，且过滤内部还按代价排序。给 agent 设计多阶段管线时，应显式排出代价序，而不是按声明顺序执行。
2. **空集要能零成本贯穿到底。** `active_rows.none()` 短路与搜索层空集返回配合，让"一行都不剩"从过滤到搜索全程不做无用功。管线里每一级都应识别"空输入"并快速退出。
3. **位图方向要统一。** 排除位图与命中位图混用是经典 bug 源。接口层应显式命名（filtered vs selected），并在换算点写清公式。
4. **缓存要保守传播不可缓存性。** 一棵表达式树里只要有一个子树不可缓存，整棵树就不缓存。宁可少缓存，也不能因键冲突错误复用别人的结果。
5. **可观测性要解释"省在哪"。** `passed_rows`、`filter_scalar_work_us`、feature flag 让"过滤走了哪条路、省了多少计算"可事后解释。给 agent 的检索链路也应记录每次剪枝的规模与耗时，而不只是最终结果。

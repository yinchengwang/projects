---
project: qdrant
feature: formula-score-and-order-by-rescore
title: Formula 与 OrderBy 重评分：改写分数或域值，分别对待召回范围
page_type: feature
schema_version: 2
refs:
  - path: lib/shard/src/query/formula.rs
    symbols: [FormulaInternal, ExpressionInternal, parse_and_convert, parse_non_empty_operands]
  - path: lib/segment/src/index/query_optimization/rescore_formula/parsed_formula.rs
    symbols: [ParsedFormula, ParsedExpression, VariableId, DecayKind, decay_params_to_lambda]
  - path: lib/segment/src/index/query_optimization/rescore_formula/formula_scorer.rs
    symbols: [FormulaScorer, score, eval_expression, get_parsed_payload_value, exp_decay, gauss_decay, linear_decay]
  - path: lib/segment/src/segment/read_view/formula_rescore.rs
    symbols: [do_rescore_with_formula, rescore_with_formula, resolve_external_ids, k_largest]
  - path: lib/collection/src/collection_manager/segments_searcher/rescore.rs
    symbols: [rescore_with_formula, BatchResultAggregator, update_point_versions, into_topk]
  - path: lib/collection/src/shards/local_shard/query.rs
    symbols: [rescore, rescore_with_formula, filter_with_sources_ids, recurse_prefetch]
  - path: lib/shard/src/query/planned_query.rs
    symbols: [RescoreParams, RescoreStages, leaf_source_from_scoring_query, leaf_fetches]
  - path: lib/shard/src/query/mod.rs
    symbols: [ScoringQuery, query_result_order]
  - path: lib/segment/src/data_types/order_by.rs
    symbols: [OrderBy, OrderByInterface, StartFrom, Direction, as_range_from, OrderValue]
  - path: lib/collection/src/shards/local_shard/scroll.rs
    symbols: [internal_scroll_by_field, read_ordered_filtered, kmerge_by, scroll_records]
  - path: lib/segment/src/segment/read_view/order_by.rs
    symbols: [read_ordered_filtered, filtered_read_by_value_stream, filtered_read_by_index_ordered, MissingRangeIndexForOrderBy]
---

# Formula 与 OrderBy：在召回的题目上另打一次分

## 先讲个场景

用户要买一本离同城书店近、最近的更新且比较热门的参考书。纯内容相似度能筛选出讲解对应的题目，却不能完全按价格、距离或新鲜程度重排，也不一定知道哪项加权后应夺冠。也许他先有一个语义召回的范围，再用距离衰减与评分字段加权；也可能已有前置查询过滤出候选，这次只需把它按价格数值排。只要前置已经确定了商品集合，换一套权重只改变这组商品的先后，不能在没有候选的线上增加条目。Formula 负责对已得到的点代入表达式，返回重算后的分数，适合把多路特征合成一个可比较量。OrderBy 则是直接读数值字段排序：可以交给顶层查询按域值取点，也可以作为有前置召回的重评分。两件事同属查询排序，却不是一个统一的“公式”：按字段重排不会把价格或日期偷偷塞进相似度得分。

## 一句话职责

Formula 解析原式、预取分值、点字段和条件，逐候选计算有限的新 `score`，在新的分数上重新取页。OrderBy 把域值分为整数、小数以及带日期或起点范围的选项，通过可读的数值索引返回 `(OrderValue, id)` 的定序，其最终 `score` 不是用域值直接替换那套距离比较规则。两者都可在 `ScoringQuery` 树里作为重评分节点，但约束与输出数据不同：Formula 校验非空前置，OrderBy 可以作为独立叶子无前置直接查询，也可以对预取的 ID 重排。

## 机制是什么

### Formula 先定范围，再改分

`Formula` 的查询值是一棵表达式树，预取产生 `prefetches_results: Vec<Vec<ScoredPoint>>`，例如一个向量召回得到八十个点，公式里可以取其中一路的 `$score[0]`。它对给定候选应用字段变换、衰减、算术和布尔条件；只给公式重算时没有新向量检索。前置查询的深度、过滤、召回数和性能决定能看见哪些候选。根公式可以配合过滤，但过滤不是用算式制造新点。公式的最终输出始终是新分数降序，若原分是余弦相似度，通常可直接以它作为先验，加入另一项时仍要调整正负号或权重。若原查询是欧氏距离，原数字越小越好，公式不能凭空切换成降序损失偏好；把原分乘负一再加常数，才把它放进统一的“数值越大越好”的评分域。

### 规则是程序，不是可以随意解释的公式字符串

`FormulaInternal` 由结构化的 `formula: ExpressionInternal` 与 `defaults: HashMap<String, Value>` 组成。它先逐层解析并检查：数字常量、普通变量、条件、地理距离、时间、数学运算和衰减。`ParsedFormula` 把表达式存成 `ParsedExpression`，从内部变量字符串解析成 `VariableId::Score`、`VariableId::Payload` 或 `VariableId::Condition` 等类别，同时预存 `payload_vars`、`conditions` 和默认值映射。对于分片、副本与重传，构造的是可序列化的表达式表示；排序与检查不靠为每个点重新执行一份任意的远端脚本。多项公式对运算个数也明确处理：`sum` 与 `mult` 有自然的空和零与空积一，`max` 与 `min` 没有可自发假定的总赢家，`parse_non_empty_operands` 拒绝零个单选获胜项的操作数。

### 默认值不是把缺失变成万能数字

`VariableId::Score` 缺该预取位置时先看声明默认，再落到内置零分；`VariableId::Payload` 的解析先取有效值，没有才查 defaults。若该键存在却无法转成所需数字或日期，不会默认自动替代这个不兼容的实际值。由 `get_parsed_payload_value` 判断时，把缺失与类型不兼容区别开。未声明且缺失的字段可能引发 `VariableTypeError`，而不是含义含糊的零贡献。条件变量为真时给一、假时零。地理距离从请求原点经 Haversine 到点里携带的坐标；若携带多个点，取最小的那一个到原点的距离。这不是把所有坐标平均成一个中心。时间比较有独立路径，它先转成秒浮点，供连续值衰减或运算用。

### 两类原点，按距离绝对值衰减

`ParsedExpression::decay_params_to_lambda` 将 `midpoint`、`scale` 默认化为半和单倍尺度，得到一个 `lambda`。具体选择是线性一减半再除尺度；指数对半取自然对数除尺度；高斯对半取自然对数除尺度的平方。到目标点来处距离为零时三类结果都是一。距目标为尺度大小时，默认指数与高斯到中点是半，线性也为半，之后曲线形状不同。`FormulaScorer::eval_expression` 对 `Decay` 把表达式内的距离 `x` 和目标 `target` 求值，缺目标则零。源码 `exp_decay` 用差的绝对值，`gauss_decay` 用差平方也让符号消失，`linear_decay` 是 `(-lambda * diff + 1).max(0)`，因此由较远返回回去不会固定为负奖励。源码有线性衰减分支并检查中点范围，讨论热度受距离影响时别将指数衰减写成“越远仍然越小、无限趋零”而不说明线性会被下限截为有限零；边界不是精确统计误差，只是该式的结果。

### 一切计算完仍须能进入有限项排序

原始运算用双精度 `f64`，最终转成 `f32` 并要求 `is_finite()`。有表达式中间值不是有限的，或转为 `f32` 后溢出，会报错，乘零等短路仍先行；对除法先考虑分子是否零，再考虑分母零与 `by_zero_default`，没有可用的零除默认值且结果无界则报错。`sqrt`、幂、对数等也检查结果是否可排序，条件警报会先停下来由上层返回失败，不把损坏的数与正常分排成看似成功的榜。因此分数必须明确是越小越好还是越大越好时，不能拿“数字就能比”应付它。

## 数据结构长什么样

公式的外壳 `FormulaInternal` 只存原表达式与字符串为键的默认表；解析后的 `ParsedFormula` 则存 `payload_vars: HashSet<JsonPath>`、`conditions: Vec<Condition>`、`defaults: HashMap<VariableId, Value>` 和根的 `ParsedExpression`。条件列表里的下标就是条件变量身份，而不是条件的布尔结果；求值才变为一或零。表达式变体区分 `Constant`、`Variable`、`GeoDistance`、`Datetime`，以及 `Mult`、`Sum`、`Max`、`Min`、`Div`、`Neg`、`Sqrt`、`Pow`、`Exp`、`Log10`、`Ln`、`Acosh`、`Abs`、`Decay`。注意 `Exp` 是数学运算中的指数结果，`Decay` 才是以距离为参数、输出受形状约束的衰减器。`Decay` 保留种类 `DecayKind::{Lin, Gauss, Exp}`、输入子式、可选目标子式和一个已经装成 `OrderedFloat` 的 `lambda`。它把原来是中点与尺度两个参数的理由，压缩为运行时每个候选不再重复预算的常量。该字段存的是算好的参数，不是每个候选的已计算值；相同的表达式树与默认表也可以用于后续点。

重评分时一个 `FormulaContext` 同时带公式、每条预取的结果、目标 `limit`、可选阈值和停止标记。点代价并不是一个扁平数组；运行结束交付的 `score` 和 `order_value` 也各自成列，消费端按字段名取，不把序值再送入原向量距离公式。`FormulaScorer.prefetches_scores` 是每一个预取路各自从内部点偏移映射到原分数的哈希表数组。某路没有某点不能从另一个分数列表借一个数，只能沿自己所属的默认规则处理。`defaults` 仍是按 `VariableId` 分开的，所以预取值与用户字段不同名，不会共用一份默认。最终的 `ScoredPoint` 再带新 `score`、点 ID、版本和负载选择；它不保存公式的 AST，也不返回所有原候选的未选中分数。

OrderBy 有两个输入外观：`OrderByInterface::Key(JsonPath)` 与 `OrderByInterface::Struct(OrderBy)`。前者规范化后只有键，方向默认为升序且不指定域起点。结构中的 `direction: Option<Direction>`、`start_from: Option<StartFrom>` 可缺省；`StartFrom` 有整数、小数、日期三种。`Direction::Asc` 从 `gte` 开范围，`Direction::Desc` 从 `lte` 开范围；升序的默认边缘是 `OrderValue::MIN`，降序而是 `OrderValue::MAX`。这里 `MAX` 使用 `f64::NAN` 作为哨兵值，不能把这个常量当作可比较的自然数字背诵；它先用于表示未定义的边界，真实分页要由运行的读取路径规定。返回的序值，`OrderValue::Int(IntPayloadType)` 和 `OrderValue::Float(FloatPayloadType)` 是可以比较的数值，用专门比较处理整数与浮点，而不是把所有来源先粗略塞进普通浮点序。数值既可以表示域值本身，也可以用整数时间戳承载日期；一旦只在输出里看到数字，不补上请求字段就不能定它是价格还是时间。

## 怎么实现的

### 一个方程项背后的数据路由

转换入口 `TryFrom<FormulaInternal> for ParsedFormula` 交给 `parse_and_convert` 递归处理表达式。变量字符串在 `VariableId` 边界变成后端可寻址身份；`Payload` 被加入去重集合，`GeoDistance` 会记录要取坐标的路径，`DatetimeKey` 也记入字段依赖。条件在解析时按出现顺序压入 `conditions`，返回叶子是 `Condition(id)`。解析也完成 `decay_params_to_lambda` 的数值校验和折叠，尺度必须大于零，线性中点包含端点但指数和高斯不含零或一。若某些参数在解析时非法，不会等到已经取回全部候选最后才失败。这里记录的是解析阶段拼装的任务数据，而非把数学式都提前算成某个固定常数。默认映射的键在构造时也按变量身份格式解析，不可将错误的默认变量名留在表中。嵌套运算的所有操作数递归转换，条件错误和分片重传中的表达式序列化仍保留它们的类型与结构。

对每个点，`FormulaScorer::eval_expression` 是 Operator 到数学的对应物：`Sum` 从零累计，`Mult` 从一相乘；`Max` 从负无穷、`Min` 从正无穷取值，递归合并零项的处理不能产生无限结果。`Div` 先左后右，分子零直接给零，即使右式零也如此；分母零且有默认值就用该项，否则尝试除法并要求有限。`Pow` 以 `base_value.powf(exponent_value)`，`Sqrt`、`Exp`、`Log10`、`Ln`、`Acosh` 对超出实域的结果走非有限错误。`Abs`、取负在相应项合法后改变符号或幅度。许多点反复使用同一公式时复用这个 scorer 的字段和闭包，不必每个点均从请求 JSON 重新遍历类型。公式的表达式语法不因点不同而变化，点的变量取值才变化。

### 字段读取跟着索引走，而不是随意转字符串

建立 `FormulaScorer` 的路径在 `payload_index.formula_scorer(...)`：传入已经算好的 `prefetches_scores`，由索引组装 `payload_retrievers` 和条件检查器。`get_payload_value` 先调用对应路径的读取闭包，把零值作为缺失，一个值保留本身，多个值组成数组交给后续类型判定。数字变量按 `as_f64` 读，非数字会变成字段类型错误；地理点则是标量数值数组 `[lon, lat]` 或嵌套的坐标列表，Haversine 返回该点所有存储坐标中离来源最近的距离；日期以实际存储、索引支持的格式解释。这段代码不把任意存储对象直接映射为数字，它只接受解析器已经声明其字段形状的使用方式。

字段默认或条件检查也不是全库无过滤扫描。`VariableId::Score` 查对应的 `prefetches_scores[prefetch_idx]` 的 `PointOffsetType`；`ConditionCheckerEnum` 针对点偏移检查条件；多值路径通过读取闭包取存储视图。调用方在 `FormulaScorer::new` 已经把公式选项装好，重评分只见解析后的树和按点可取的数据。不同段、各层子句的结果必须在同一物理执行视图内对得上，错误类型的读取、被删除的外部 ID 不存在或预取已不可见，不会被公式凭空补成正常命中。

### 外部编号单点对应哪个段，不能想当然

`do_rescore_with_formula` 将预取结果先按外部 ID 建分路分数表，再用 `resolve_external_ids` 把外键消解为**当前段的内部偏移**，只取 `DeferredBehavior::VisibleOnly`。这是 Reading 点上下文的一步重要对齐：一个预取响应拿到的是全局的分数，不是段内偏移；一个段中没有该其外键就跳过，不能把另一段的偏移直接用于此段。`points_to_rescore` 对这一段涉及的所有路去重，每个可见内部偏移只需算一次公式，而每路分表仍分别保留；某点多路都有原分时，求值可取多处 `score[i]`，不是把多路合并成一个隐含加和。随后 scorer 只对这些候选遇错处理、阈值检查并用 `k_largest` 选出本段至多当前限额的新分数。

同一物理段版本有多仓副本或同点多个预选版本，后续需要按版本消重。`SegmentReadView::rescore_with_formula` 通过 `process_search_result` 返回携带原外键与版本的结果，默认新的 payload 和向量不在此处再取一遍，而是由上层输出提醒。集合 `SegmentsSearcher::rescore_with_formula` 用 `BatchResultAggregator` 接收各段，`update_point_versions` 看版本，`update_batch_results` 完成同批归并，最终 `into_topk` 留下全局名次。段的局部热门前缀过期或被同一点旧版本覆盖，合并时才能得回正确答案。计算并重排可以分别在段中并发做，不是因为合并只需拼接列表。

### 原始召回仍受它自己的代价限制

公式之前的叶子不是看不到的“全库点列表”。`leaf_source_from_scoring_query` 在无前置公式时返回不可用的错误，前置各层的 `limit` 决定候入口大小，最终输出 `limit` 限制目标页。计划里的 `limit` 在必要时加入 `offset`，再交给筛选层，最终集合的 `intermediates_to_final_list` 才执行对应偏移。同样的读操作中，向量叶子可能返回 ANN 的最初近似列表；提高更深一层的公式限额，不保证重评分目标能遍历全部相关点。把「字段必大于几」作为独立过滤再加给底层召回，比事后再用高负值乘零或低分常量让公式把点挤出去更明确，也可让原索引早点识别范围。

### 重评分不是四次取回同一段数据

`LocalShard::rescore` 在处理 `Formula` 分支时，直接把调用的 `formula, sources, limit, score_threshold, timeout` 转为 `rescore_with_formula`。context 收集各 source 后，`SegmentsSearcher::rescore_with_formula` 先取得各段读取任务，每段 `rescore_with_formula` 只处理能解析的可见候选。旧的 `score` 作为本次重评分的输入字段，不是新表达式里的常数；读取的 payload 字段为公式提供额外输入，并且可以单独作为缺省值来源。根查询的用户 `with_payload` 决定最终返回哪些字段，不是哪些字段能参与读值计算。`with_vector` 同样在输出和调度层进行选择，由调用方声明期望；不能把返回负载的开关误解成公式不能读字段的权限限制。

如果对已预取的点重新排列，用的 `OrderBy` 也是重评分分支。`LocalShard::rescore` 用 `filter_with_sources_ids` 从多个上游命中合并所有外部 ID，写成 `HasId` 必需条件，再构造一个 `ScrollOrder::ByField(order_by)` 的内层查询。它同时 `limit` 指定结果上限、`with_payload: false` 与 `with_vector: false`。因此它有字段索引直接扫描，仍有这层外部 ID 限制确保只在候选集合里 Pick，不是绕过前置再排全库；最后得分再变回交付层想要的数据，不能拿无向量返回当用户漏取向量。

### OrderBy 的域值不是隐含的分数

`ScoringQuery::OrderBy` 桥接到 `ByField`。`lib/segment/src/segment/read_view/order_by.rs` 的 `read_ordered_filtered` 首先要求 `numeric_index_for(order_by.key)`，缺失时返回 `MissingRangeIndexForOrderBy`。所以单独说“按任意字段排序”不严：纯文本关键字或未建适类数值索引的字段不算这种可执行 OrderBy。读取入口按过滤是否为空和预估成本选择：无过滤直接走值流；有过滤在满足 `should_pre_filter` 时从满足过滤的候选取各点数值排序，否则沿数值域流过滤点。过滤并非只在查询构造时验证一次，能证明外键可见后仍要与当前点可见性相合。

`filtered_read_by_value_stream` 从 `stream_range(&order_by.as_range())` 起读，逆序需要时反转范围方向。`deferred_behavior` 判断哪些内部偏移在当前读视图可见，并行过滤时还要验证用户条件。`take(limit)` 截的是满足过滤且能换出外键的候选值；它不是读取全部数值后再一次性排序，而是值索引范围本身给定了顺序。域中有重复标签或多个值如何裁成点唯一页面，交给同片与集合的合并逻辑。过滤必须满足，不是数值落在起点范围就自动通过全部用户条件。

### 看筛选路线上的排序和去重

另一边 `filtered_read_by_index_ordered` 先用用户过滤点流，再从每个点取 `get_ordering_values(internal_id)`。同一多值点可以出现多个 `(值, 点)`，并在范围筛选后按升序不小于起点或降序不大于起点处理。后续要求外部点 ID，保留适合本次方向的 top。这样两个方案的取舍不只是是否预先把过滤结果变成 bitmap：顺序扫值一次拿到有界切片，可能需要有多值的提条和过滤器探测；按过滤点读值并 buffering top，可能需要为每个最终名次读取多个候选值。多值情况下一条点可能以多个值出现在中间迭代，不能把中间命中数量当最终点数。

`Direction::Asc` 映射为 `Order::SmallBetter`，`Direction::Desc` 映射为 `Order::LargeBetter`，并由 `StartFrom::as_range` 建立起始范围。公共 `direction()` 缺省是 `Asc`；只给一个字段 `key` 就按升序，不意味着热度或更新时间常用降序。默认起点取尽头的边界，指定相等值时范围包含等号。`start_from` 用于顶层字段排序的起点，不是设定的分页读取长度；若改成普通 Query 对已预取结果的重评分，新请求仅产生符合这层范围的候选。

### 片内只取一部分，片间不能照抄局部榜单

<figure class="wiki-viz" data-viz="qdrant-formula-recompute-steps" data-kind="step-machine" data-title="Formula：先拿候选，再代入表达式重新取页"></figure>

`LocalShard::internal_scroll_by_field` 从所有段读取带顺序值的局部结果。每段接收相同目标上限，可能各回自己的前缀，集内再按下行或上行方向进行有序归并 `kmerge_by`，按相同项做 `dedup`，最后取全局 `limit`。它给每个交付的记录填 `order_value = Some(value)`，用户可以看到后方值排序凭据；再次去重不允许单段重复的同点造成最终多出一条。各段可与不同源分数列表相加、把不同源的上限抵扣，但最终还是只返回一页域值前缀。更新同一外部 ID 的不同版本仍需处理，不应该以两项相同值就丢掉所有关于版本的信息。

对无前置的普通 Query，`leaf_source_from_scoring_query` 把 OrderBy 变成内层 scroll；`RootPlan` 的 `leaf_fetches` 为这一个 OrderBy 选真，由叶子把负载和向量取一次，与普通向量搜索叶子先只取分再上层补取的路径不同。当它是重评分时，真正先取得的是上游命中，再由这层取域值排；不在这里调向量打分。这个复用保证最后可见结果的排序列与实际字段值一致，不新增 stored vector，也不改变数值字段本身。

### 把真实前后的一页并排看

<figure class="wiki-viz" data-viz="qdrant-order-by-rank-diff" data-kind="state-diff" data-title="同一组点：按原排名的前两项，与 OrderBy 价格升序的前两项"></figure>

假设前置查询得到四件商品，原序是 `A=0.92、B=0.88、C=0.79、D=0.74`，payload 的 `price` 分别是 `B=21、C=49、A=68、D=99`。要让用户在前置 Query 的重评分里换看价廉价品，参数应给 `OrderBy` 的键 `price`、方向升序。得到的点序为 `B、C、A、D`，可带 `order_value=21` 等域值。若只看顶一条复杂度，另有 `C` 原排名第三却在价榜第二，`B` 从第二升到第一；他已在原有召回命中集合中，不是新向量找来的结果。若只对纯向量搜索链式加 Formula，它不做这次字段便宜排序，必须选相应的打分节点或在另一阶段构造。这里的 `score` 不应冒充新的余弦分，显示时应以 `order_value` 及名称区分为主。

若同一批点要按价格降序，只需改 `direction`。若域值升序但用 `start_from=50`，范围排除 21 与 49，不能把 B、C 在前页已看到的行继续拿来凑本页名额。多一份起点枚举用于边界，若价格内总共有同一 ID 的多个数值副本，合并页时不能把一条点重复输出两次。若索引使用非兼容方向或 complex 数值，在请求准备阶段应得到明确错误，不能悄悄退回按主键排序。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="qdrant-formula-decay-curve" data-kind="curve-plot" data-title="Decay 的距离响应：中点与尺度一起决定形状"></figure>

以三个前置候选中 baseline 余弦分分别为 `0.90、0.80、0.70`，每点给出到目标距离 `0、1、2`，其他条件项相同。公式为原分乘单位系数距离衰减加零偏置，三个点的输入原分、距离和系数都作为只读量，最后重写为一份新的 `(score,id)` 表，并没有改某个 payload 的距离或原来三路分数缓存。按默认中点半个、尺度一，指数衰减随距离为 `1、e^-1、e^-2`，乘积近似为 `0.900、0.294、0.095`；高斯衰减为 `1、e^-1、e^-4`，近似 `0.900、0.294、0.013`。第三条的距离因子不是越远越小就必定只有指数那样，下一次如果使用不同输入点或新参数，必须重算而非前后相加；算出的有限值通过段截取与版本合并后才在最终页上显示。

这些数字仅为公式输出的示例，不表示某次对真实数据测量的结果。列出为什么距离到 1 只乘一个因子不会线性减少原余弦分：乘的是系数。此例三路线（原始、衰减和加上内容分后的总分）分别去除了本来在不同项里的尺度，Formula 可控制的是已有数据，而不是去改写旧的预取分数；若没有重新运行那个向量召回，新的 `limit` 也不等于把冷门新点搬进候选窗。类似的公式多级路由允许先取粗召回、再按单个条件得参数、最后在深度限额上选总名次，若只在叶子阶段过滤，排序调整也无法从不见的候选创造收益。

如果是 `OrderBy`，这次数据变动更明显，域值可能打乱原本按距离升序的整段，而且可能使 `C` 的价值在排序层输出，而原来的 `with_vector` 被暂时关闭。读取每段都在用同一个 `Direction` 反转索引，但在用户要求升序的路径，先取整点域值范围才做过滤的路线可能会读多个被判过滤的索引槽位。没被选中的 `D` 在 filter 后可打印但仍被 `limit=2` 裁掉；只给最后前两条取负载不能作为性价比最高全库的证明，因为全体还未进入现货。若后续重跑拥有不同前置、新插入价格较低的另一个点，另一条比较结果也会变，不能将某个上轮已选中的价格永固成一条双键索引。

## 关键取舍

Formula 的特点在于把用户或业务排序约定编译成表达式，用预取结果打分。保留下来的优势是可复用 scorer、按字段读取查询、表达式可序列化给分片、并以统一阈值和名次定义落地；代价是召回之后才计分，前置没给的候选拿不到第二次机会。OrderBy 用数值范围读取，不计算每点一大堆算术，更快地给出可解释的域值顺序，但受字段索引支持、起点范围、方向与读取策略约束。若需要保证在有限时间内寻找所有结果，提前过滤或前置更多候选是另一个成本选择，不能用公式数值换掉召回精度。

这段结构对实现分离也有启发：字段到值可以彼此独立变换；条件值本身不加权；分数处理与可选阈值在同层；数值范围与排序可进入索引的迭代。最值得警惕的是把「统一的最终评分域」和「保留原域值的排序」混成一个 JSON 字段。公式可以在文档中将欧氏距离取负以适配更大的分更好，最终索引 OrderBy 则交付价格或时间作为序值；两种结果既不可没有转换地混作分数模型输入，也不能将最终降序默认施加给向量距离。生产端要按原字义解释，尤其在把召回结果接入重排序或推荐特征时，必须保留方向与来源。

## 边界与常见误解

- **一页不表示全量召回**：Formula 在 `limit` 范围内计算，且要求有可见候选。默认只要前置是自己的 vector搜索，就已经继承了算法本身可能不精确的候选集。即使公式零偏差在数学上全库最优，没进入前面的结果也排不到本页。
- **返回的 `score` 不一定相同方向**：源码对 `ScoringQuery::Formula` 固定最终 `LargeBetter`，不是对原距离天然适用。使用欧氏距离时，在公式中取负并按需要的权重加入；阈值也应与公式输出比较。OrderBy 的不同在于 `direction` 映射成小更好或大更好，输出还带 `order_value`；大值并不总“赢”。
- **计算衰减不等于时间自动流动**：同类参数或目标影响值，明确时间作为输入时，得考虑该次调用给定的时间或字段值，无采样时刻的自然值。地理距离也不等于直线近就总能推荐，目标是否固定、多坐标取最近，组合权重均需写清。
- **用了字段不代表把它默认成向量负载**：重评分可内部取某字段读值，但最终输出 `with_payload`、`with_vector` 由用户选项决定。重评分层通常只回分数与外键，负载回读另走；OrderBy 作为递归重评分不会将全向量都拿回内存。
- **过滤器、阈值与公式莫混同**：前置过滤筛用户 JsonPath，阈值按新公式值判定；给条件变量赋一或零需要实际条件求值。给公式加一个 `score >= 0` 条件与用 `score_threshold` 不是同一个作用时机；被零系公式压低的点可能到不了本页，却不会从低层召回中消失。Formula 和 OrderBy 都没有实现 Facet 那种一个值对应多少点。
- **OrderBy 有合理的责任限制**：需要数值索引，可处理标量数值/日期输入，文本需按其索引适用性判断，不可假设任意属性可排序；多层预取子句与顶层分数是不同节点。源码不让 Formula 无前置，调用者不能用根 `limit` 或 `score` 参数自己补齐前置，必须在前面明确提供可执行子查询。

## 源码落点

起手看 `lib/shard/src/query/formula.rs` 的 `FormulaInternal` 到 `ParsedFormula`，再看 `lib/segment/src/index/query_optimization/rescore_formula/parsed_formula.rs` 里公式指数与变量类型；枚个真实点的递归过程在 `rescore_formula/formula_scorer.rs`、候选可见性和阈值在 `lib/segment/src/segment/read_view/formula_rescore.rs`。跨片归并由 `lib/collection/src/collection_manager/segments_searcher/rescore.rs` 的 `BatchResultAggregator` 汇总。OrderBy 的字段索引与范围决策在 `lib/segment/src/segment/read_view/order_by.rs`，片内归并在 `lib/collection/src/shards/local_shard/scroll.rs`；`lib/shard/src/query/planned_query.rs` 决定公式要有前置，OrderBy 能在叶子或重评分使用。两者的方向约定归 `lib/shard/src/query/mod.rs` 的 `query_result_order`。

## 参考

- [公式与表达式](https://qdrant.tech/documentation/concepts/hybrid-queries/#formula-queries)：看业务接口如何安排子查询、变量和衰减；客户端示例不能替代当前段内实现细节。
- [结果排序](https://qdrant.tech/documentation/concepts/search/)：可对照向量搜索排序及服务的行为说明。本页关于字段类型、`order_value` 与合并的说明以已追踪源码为准。
- 本地源码 `lib/segment/src/data_types/order_by.rs` 有 `Direction`、`OrderBy` 和 `OrderValue` 的类型定义；`lib/collection/src/collection/query.rs` 则把偏移与页裁掉放在集合更外层。页内曲线使用 `Decay` 的实际公式自己生成；其余矩阵、步骤、前后序为机制演示，不构成实测时延或召回率数据。

## 与主核 / AI 的关系

RAG 若先相似度取若干记忆，再用新鲜度、置信度、来源权重做后端公式，可以将两项放在可解释同一评分域中；还要记住前置返回多少才让公式可能看到它。主核值得保留的是公式类型预处理、每点有限实数检查、可见点对齐与版本合并；OrderBy 则适合字段有无索引的双层设计，避免纯字符串的任意排序伪装为有序数值扫描。面向模型，应在提示中显式给出最终分从哪项、原分是否经过取负或衰减，以及排序是否只见部分库。不要让模型把重排结果当作重新召回，也不要将数值字段的顺序当作相似度高低。

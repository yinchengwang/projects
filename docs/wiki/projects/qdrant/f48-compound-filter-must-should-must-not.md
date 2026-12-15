---
project: qdrant
feature: compound-filter-must-should-must-not
title: 复合过滤：must 与 should 与 must_not 逻辑
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/payload_storage/query_checker.rs
    symbols: [check_filter, check_should, check_min_should, check_must, check_must_not, check_condition]
  - path: lib/segment/src/index/query_optimization/optimized_filter.rs
    symbols: [OptimizedFilter, ConditionChecker, CHECK_BATCH_SIZE, ordered_by_estimations, check_should_side, check_must_side, select_must_side, select_should_side, into_matches]
  - path: lib/segment/src/index/query_optimization/clause_order.rs
    symbols: [ClauseOrder, Side, by_rejection]
  - path: lib/segment/src/index/query_estimator.rs
    symbols: [estimate_filter, combine_must_estimations, combine_should_estimations, invert_estimation, estimate_must_not, expected_should_estimation]
  - path: lib/segment/src/index/struct_payload_index/read_view/optimizer.rs
    symbols: [optimize_filter, convert_conditions, optimize_must, optimize_must_not]
---

# 复合过滤：must 与 should 与 must_not 逻辑

## 先讲个场景

一条查询请求里塞了三组条件：`must` 里放着 `city==Berlin` 和 `price>=100`，`should` 里放着 `tag==vip` 或 `tag==new`，`must_not` 里放着 `status==banned`。用户的心智模型很简单：城市对、价格够、至少有一个标签、并且没被封禁。但数据库真正执行时面对的问题是：条件有两组是"必须都满足"，一组是"至少一个满足"，一组是"一个都不能满足"，它们的淘汰能力天差地别——`status==banned` 可能只命中 1% 的点，用它先筛能一下砍掉绝大多数候选；`tag==vip or new` 可能命中 60%，几乎不淘汰什么。

如果按用户书写顺序逐条判，先判命中 60% 的 should，等于对几乎所有点都白跑一遍高淘汰率的 must_not。qdrant 的做法是先把每条条件估出命中量，再把四侧折成"成本/淘汰率"的排序，先跑淘汰效率最高的那一侧。更关键的是，底层批量判定路径里，条件不是逐个返回布尔，而是把一批点按命中情况重新分区——`must` 与 `must_not` 先把不匹配的移到尾部，`should` 再在存活的这一段里筛。看到"过滤器归结为集合的交、并、差"这句话，才真正理解复合过滤为什么快。

<figure class="wiki-viz" data-viz="qdrant-compound-step-machine" data-kind="step-machine" data-title="四侧条件先交后差再并的批量分区推进"></figure>

## 一句话职责

`Filter` 以 `must` 全满足、`should` 至少一满足、`must_not` 全不满足、`min_should` 达到门槛四侧组合；`OptimizedFilter` 用估计把两侧排好序，逐点路径走短路布尔、批量路径走"把命中项移到数组前段"的分区，把复合过滤落成集合的交、并、差。

## 机制是什么

### 它解决什么

**第一，把四种逻辑语义收进一个结构。** `Filter` 有四个可选字段：`should`、`min_should`、`must`、`must_not`。`check_filter` 对它们做逻辑与：should 侧"至少一条命中"（空则真）、min_should 侧"命中数达到 min_count"、must 侧"全部命中"、must_not 侧"全部不命中"。四种看似不同的语义，最后都塌缩成一个布尔判断，因此可以任意嵌套——`Condition::Filter` 递归回 `check_filter`，让复合条件里还能嵌复合条件。

**第二，让淘汰效率决定求值顺序。** 侧与侧之间不是按书写顺序，而是按 `ClauseOrder::by_rejection` 算出的 rank 排：rank = 条件数 / (1 - passing)。条件数是成本，passing 是通过比例，1-passing 是淘汰比例。淘汰得多、条件又少的那一侧 rank 低，先跑。一侧没有条件时 rank=0 先跑；一侧淘汰不了任何点（passing=1）时 rank 无穷，最后跑。

**第三，把逐点判定和批量判定统一到同一套结构。** `OptimizedFilter` 既实现单点的 `check`（短路布尔），也实现批量的 `check_batched`（按命中分区数组）。前者省内存、适合惰性拉取；后者让冷磁盘索引能一次预取一批读取。同一条 Filter 在两条路径上语义一致，只是执行形态不同。

### 它不解决什么

- **不保证四侧的顺序固定。** must 先还是 should 先，由估计决定；书写顺序只影响条件数组内部的短路次序。
- **不做真正的位图对象。** qdrant 没有为过滤物化一张 `BitSlice`；所谓"位运算"是对一批点 ID 的分区与过滤，语义等价但实现是数组分区而非按位与。
- **不替用户保证估计准确。** rank 依赖 `CardinalityEstimation.exp/total`，估计偏差会让顺序选错；`min/max` 区间提供容错，但不消除偏差。
- **不改变最终命中集合。** 排序、短路、批量只是成本优化，任何一条路径下同一条 Filter 的命中点集合必须完全相同——源码有专门的测试验证这一点。
- **不在 must_not 里支持所有条件。** 空 `should` 表示"无约束"而不是"空析取"，`min_should` 达到门槛即停，这些细节让"逻辑代数"不能生搬硬套。

### 上下游是谁

- **入口**：`optimize_filter` 把四条侧条件逐一转成 checker 与估计，最后组装 `OptimizedFilter` 并调用 `ordered_by_estimations` 定序。
- **估计**：`estimate_filter` 把四侧估计折叠成一个整条 Filter 的 `CardinalityEstimation`，供优化器选择主条件与搜索策略。
- **执行**：`OptimizedFilter::into_matches` 决定走批量 `collect_matches` 还是惰性逐点 `filter`；`check_batched` 按 `select_must_side`/`select_should_side` 分区。
- **无索引兜底**：`PlainPayloadIndex` 也用 `OptimizedFilter::from_checker` 把整条 Filter 包进 must 侧，走同一套短路逻辑，只是没有索引估计可用。

<figure class="wiki-viz" data-viz="qdrant-compound-bitmap-graph" data-kind="graph-relate" data-title="四侧条件集合经交并差合成最终结果的关系图谱"></figure>

## 数据结构长什么样

### Filter：四侧可选条件

`Filter` 结构有四个字段：`should: Option<Vec<Condition>>`、`min_should: Option<MinShould>`、`must: Option<Vec<Condition>>`、`must_not: Option<Vec<Condition>>`。`MinShould { conditions, min_count }` 要求至少 `min_count` 条命中。四条都是 `Option`，空或 None 表示"这一侧无约束"。这种形态让 `must` 全满足、`should` 至少一满足、`must_not` 全不满足、`min_should` 达门槛四种语义能并列存放，且每侧内部都是 `Vec<Condition>`，可以继续嵌套 `Condition::Filter`。

### OptimizedFilter：checker 数组加一个顺序决策

`OptimizedFilter` 有六个字段：四个 checker 数组（`should`、`min_should`、`must`、`must_not`）、`min_should_count` 与 `order: Option<ClauseOrder>`。`from_checker` 把一个 checker 塞进 `must`、其余留空，是给 plain 全扫和单条件场景用的入口。`order` 初始为 None：逐点 `check` 默认 `ShouldFirst`，批量 `check_batched` 默认 `MustFirst`——这个不对称是刻意设置的安全默认，直到 `ordered_by_estimations` 用真实估计覆盖它。

### CheckItem 与分区：批量判定的载体

`check_batched` 接收 `&mut [K] where K: CheckItem`，`Partitioner` 提供 `iter()`/`write()`/`finish()`：先拿到一批点项，判定后把命中与未命中的项分别写到数组的不同段，`finish` 返回命中数 `n`。于是"must 先筛"就变成：对整批 `all_of(must, ids, Matches)` 把满足 must 的挪到前 `n` 个，再 `all_of(must_not, &mut ids[..n], NonMatches)` 在前 `n` 个里挖掉 must_not 命中者。数组前段始终是"存活集合"，每一步只收缩这一段——这就是交、差运算的物理形态。

### ClauseOrder 与 Side：排序的输入

`ClauseOrder` 只有 `MustFirst`/`ShouldFirst` 两个变体。`Side { conditions: usize, passing: f64 }` 描述一侧：条件数是成本，passing 是估计的通过比例。`by_rejection` 对两侧算 rank，rank 小者先跑。注意 `passing` 在算 rank 前会 `clamp(0,1)`，避免越界；`conditions == 0` 直接返回 rank 0，保证"没有条件的一侧"排在最前（等价于无约束，先跑也无害）。

### CardinalityEstimation：区间化的命中估计

每条条件与每侧都产出 `CardinalityEstimation { primary_clauses, min, exp, max }`。组合规则是带区间估计的代数：`combine_must_estimations` 用概率乘积算 exp、`min = max(0, Σmin_i - (n-1)*total)`、`max = min(max_i)`；`combine_should_estimations` 用 `1 - Π(1-p_i)` 算 exp、`min = max(min_i)`、`max = min(Σmax_i, total)`；`invert_estimation` 把 must_not 的估计取反（`min = total - max`、`exp = total - exp`、`max = total - min`）。整条 Filter 的四侧估计再经一次 `combine_must_estimations` 折叠。

`primary_clauses` 是"这条条件能直接从索引取候选"的承诺。must 侧合并时只保留估计最小那条条件的 `primary_clauses`（最省的那条候选来源），should 侧合并时只要有一条分支没有主条件就把整侧主条件清空——因为无法对"取一部分候选"的并集做可靠承诺。这条差异决定了优化器能否把复合条件变成候选点来源：must 常能给出一条主条件，should 常常给不出。

### MinShould 与门槛语义

`MinShould { conditions, min_count }` 把"至少 N 条命中"表达成结构。它是连接"任一"（should）与"全部"（must）的桥梁：`min_count=1` 等价于 should、`min_count=conditions.len()` 等价于 must、`min_count=0` 等价于无约束。估计侧 `combine_min_should_estimations` 枚举所有长度为 `min_count` 的条件组合，对每组先算交集估计，再把这些交集按 should 规则并起来——注释里的例子是四个条件取 2，展开成六对交集的并集。当 `min_count` 超过条件数时直接返回精确 0，避免病态的组合分配。

### 条件到 checker 的两种转换形态

`convert_conditions` 把每条条件转成 `ConditionCheckerEnum` 与估计，但转换有两种形态：普通条件变成 checker（逐点或批量判定），而在给了 `MaterializationHint`、条件不是主条件且读Posting 更便宜时，字段条件的倒排表会被预先读成一个 `PointSet`。这个 `PointSet` 之后作为 `ConditionCheckerEnum::Points` 参与批量运算。于是"位图交并差"在更激进的路径上接近字面意义：预先物化的点集参与 `union_sets`，与逐点 checker 共享同一套 CheckItem 分区接口。这是复合过滤在"预读候选"与"逐点判定"之间的又一个取舍点。

<figure class="wiki-viz" data-viz="qdrant-compound-hit-diff" data-kind="state-diff" data-title="只加 must 与再加 must_not 时命中集合的差异"></figure>

## 怎么实现的

### 第一步：把四条侧条件转成 checker 与估计

`optimize_filter` 是总装入口。它依次调 `optimize_should`、`optimize_min_should`、`optimize_must`、`optimize_must_not`，每条都返回 `(Vec<ConditionCheckerEnum>, CardinalityEstimation)`。空的 should 直接返回空数组与 `exact(total)`——注释明确"Empty should => match every point"，这是空析取被当作无约束的关键决定。`Condition::Filter` 的嵌套条件在这一步会递归 `optimize_filter`，产出一个 `ConditionCheckerEnum::Filter(optimized_filter)` 作为 checker。每条条件的估计来自 `condition_cardinality`，可由字段索引给出，也可能回落到 unknown。

### 第二步：用估计给两侧排 rank

`ordered_by_estimations` 把四条估计折成两侧：`must_side.conditions = must.len() + must_not.len()`、`passing = share(must) * share(must_not)`；`should_side.conditions = should.len() + min_should_conditions`、`passing = share(should) * min_should_passing`（`min_should_count==0` 时按 1.0，等于不设门槛）。`share = exp/total`。两侧交给 `ClauseOrder::by_rejection`，结果写进 `order`。这一步不改变任何条件，只决定哪一侧先跑。

### 第三步：rank 的代价模型

`by_rejection` 的 rank = `conditions / (1 - passing)`：条件数是每个点要付的判定成本，`1-passing` 是淘汰比例。一个 must 只淘汰 1%（passing 0.99）时 rank = 1/0.01 = 100，很贵；一个 should 两条条件淘汰 98%（passing 0.02）时 rank = 2/0.98 ≈ 2，便宜，于是 should 先跑。源码测试覆盖了三个场景：选择性强的 must 先、选择性强的 should 先、一条淘汰 30% 的条件优于十条合计淘汰 95% 的条件——后者说明 rank 同时考虑条件数量与淘汰率，不是单纯看淘汰率。

### 第四步：整条 Filter 的估计折叠

`estimate_filter` 对四侧分别估计（must→`combine_must_estimations`、should→`combine_should_estimations`、min_should→`combine_min_should_estimations`、must_not→`estimate_must_not`），再把四条侧估计一起 `combine_must_estimations` 折叠成最终结果。`estimate_must_not` 先把每条条件估计 `invert_estimation` 取反，再按 must 规则合并；`combine_min_should_estimations` 枚举所有 `min_count` 组合，对每组算交集估计，再按 should 规则并起来。这套代数让"复合过滤的命中量"可被索引优化器拿去决定是否走某条主条件。

### 第五步：逐点短路路径

`ConditionChecker::check` 读 `order`（默认 `ShouldFirst`）：ShouldFirst 先 `check_should_side` 再 `check_must_side`，MustFirst 反之，中间用 `&&` 短路。`check_should_side` 里 should 用 `try_any`（一条命中就停）、min_should 只遍历到凑够 `min_count`；`check_must_side` 里 must 一条不满足就假、must_not 一条命中就假。短路让"先淘汰多的那一侧"直接省掉后半侧大量判定：如果 should 已经否掉一个点，must 侧根本不看。

### 第六步：批量分区路径的 must 侧

`check_batched` 的 `Select::Matches` 分支先按 order 选侧。`MustFirst` 时 `n = select_must_side(ids, rest)`：内部 `all_of(must, …)` 把满足所有 must 的点移到数组前段，`all_of(must_not, &mut ids[..n], NonMatches)` 在前段里把 must_not 命中者移到尾部。注意 must_not 的语义是"全部不命中"，在批量路径里表现为在前段存活集合上做一次差集——从结果集合里挖掉命中排除条件的点。每一步只收缩前段，后段是已被淘汰的点。

### 第七步：批量分区路径的 should 侧

`select_should_side` 在 must 侧存活的前段上继续筛：`any_of(should, …)` 把至少一条 should 命中的点移到更前的位置（空 should 跳过，等价于无约束），`at_least(min_should, …)` 再按 `min_should_count` 门槛筛一遍。两个侧函数按 order 串联，前一段始终是"同时满足已跑过的侧"的集合。源码注释把这条链路写成 `must ∩ must_not ∩ should ∩ min_should`——集合代数在这里是字面意义上的数组分区。

### 第八步：非命中集合的对偶路径

`Select::NonMatches` 分支是对偶：`¬must ∪ ¬must_not ∪ ¬should ∪ ¬min_should`。它先用 `any_of(must, NonMatches)` 把 must 不满足的点收进来，再 `any_of(must_not, Matches)` 把 must_not 命中者追加，接着对 should 用 `all_of(…, NonMatches)`（全部 should 都不命中才进非命中集），最后 `at_least` 用阈值 `(min_should.len()+1).saturating_sub(min_count)` 收尾。这条路径服务"取不满足过滤的点"的场景，与 hits 路径共享同一套分区原语，只是选择条件取反。

### 第九步：批量与惰性的分流

`into_matches` 先看 `reads_cold_index()`：若任一条件读冷磁盘索引，走 `collect_matches`，按 `CHECK_BATCH_SIZE=1024` 分批，`check_batched` 一次判一批让磁盘索引能重叠预取；否则走 `ids.filter(check_infallible)` 惰性逐点。`first` 参数让收集达到上限就停。两条路径的语义由同一个 `check`/`check_batched` 保证一致——源码用 `collect_matches_agrees_with_check` 测试专门比对二者结果，这正是"复合过滤正确性"的守门测试。

### 第十步：短路顺序在 plain 路径上也生效

`PlainPayloadIndex` 没有索引估计，`from_checker` 把整条 Filter 装进一个 must checker，`order` 留 None，`check` 默认 ShouldFirst。于是即使无索引，四侧仍按 should→must 的顺序短路，`try_any` 与 `all`/`any` 依旧省掉部分条件求值。区别只在优化器拿不到估计，`ordered_by_estimations` 无从排 rank——复合逻辑正确，但"按淘汰率排序"这一层优化缺席。这是"有索引才有精准排序"的直接后果。

### 第十一步：嵌套 Filter 的递归合成

`Condition::Filter(filter)` 在 `check_condition` 里递归回 `check_filter`，在 `optimize_filter` 里递归成 `ConditionCheckerEnum::Filter(optimized_filter)`，在 `estimate_filter` 里递归估计。三层递归共享同一个四侧规则：一条嵌在 must 里的复合条件，其真假就是内层四条侧的合成结果，再作为外层 must 的一条参与判定。这让"复合条件的复合条件"无需任何特殊处理——递归本身就是组合性的来源。

### 第十二步：为什么归结为交并差

把两步连起来看：must 全满足是各 must 条件的交集，must_not 全不满足是全集减去各排除条件的并集，should 至少一是各 should 条件的并集，四侧之间再取交集。批量分区路径直接实现了这套代数——`all_of`/`any_of`/`at_least` 三个原语分别对应"交""并""门槛并"，`NonMatches` 选择对应"差"。逐点路径的布尔短路则是这套代数在单个点上的求值。两种视角是同一件事：复合过滤不是一堆 if，而是集合运算在点与批两个粒度上的实现。

## 一次操作里数据怎么变

### 一次四侧齐全的查询

请求 `must:[city=Berlin,price>=100], should:[tag=vip,tag=new], must_not:[status=banned]`：`optimize_filter` 估出四侧命中量 → `by_rejection` 定序（假设 must_not 最省，MustFirst）→ `into_matches` 按是否读冷索引分流 → 批量时 `select_must_side` 先把 city 与 price 都满足的点移到前段，再挖掉 status=banned 者 → `select_should_side` 在前段里留下有 vip 或 new 标签者 → 前段点交给打分。四步之后前段就是最终命中集合。

### 从只写 must 到加上 must_not

只有 `must:[city=Berlin]` 时，命中集合是 Berlin 的点集。加上 `must_not:[status=banned]` 后，命中集合从 Berlin 点集里挖掉被封禁者——结果只会变小，代价却主要不在"多判一条条件"，而在 must_not 的淘汰率：如果 banned 只占 1%，这一步几乎不省钱；如果 banned 占 90%，把它排到最前能先砍掉九成点。差集的成本取决于被挖掉多少。

### 从 should 到 min_should

`should:[a,b]` 是两个条件的并集；`min_should:{conditions:[a,b,c],min_count:2}` 是"至少两条命中"的门槛并集，估计上枚举所有两两交集再合并。`min_count` 等于条件数时等价于 must，`min_count` 为 0 时等价于无约束（`share` 按 1.0、`passing` 不打折）。同一套四侧框架覆盖了从"任一"到"全部"的整个谱系。

### 一条 should 命中后的短路

逐点路径下，若 ShouldFirst 且 should 第一条 `tag==vip` 就命中，`try_any` 立即返回 true，第二条 should 不再判；接着进 must 侧。若 must 第一条 `city==Berlin` 不满足，`all` 立即返回 false，后面的 price 与 must_not 全不判。一个点在最理想情况下只判两条条件就被放行或淘汰——这就是"淘汰效率决定顺序"在单点上的收益。

### 估计偏差翻转顺序

假设直方图高估了 `price>=100` 的通过率（passing 从 0.1 被估成 0.9），它的 rank 从 1/0.9≈1.1 变成 1/0.1=10，优化器可能把 should 提到前面先跑。命中集合不变，但每个点平均要判的条件数变了——查询延迟因此波动。这是"估计不准时搜索策略回退"在复合过滤这一层的具体表现。

### 冷索引下的一次批量判定

条件里有一条读 mmap 地理索引，`reads_cold_index()` 为真：`collect_matches` 取 1024 个点一批，`check_batched` 里 `for_each_matching_value` 让索引批量预取这批点的地理值，分区后把命中者收进结果，再取下一批。相比逐点判，磁盘读取被重叠；相比一次性收集全部命中，内存只占一批加结果。批量大小 1024 的取舍正是"足够大以重叠一次批次读取"。

## 关键取舍

**逐点短路 vs 批量分区。** 逐点 `check` 用 `&&` 短路，省条件求值、省内存；批量 `check_batched` 用数组分区，让冷索引重叠预取。两者由 `reads_cold_index` 分流，语义由测试保证一致。

**书写顺序 vs 估计顺序。** 按书写顺序执行简单可预测，却可能先跑淘汰最少的条件；`by_rejection` 用 `conditions/(1-passing)` 换来提高平均淘汰效率，代价是依赖估计质量，估计偏了顺序就可能错。

**空 should 当无约束 vs 空析取。** 把空 should 解释为"匹配所有点"而非"什么都不匹配"，让 `Filter::new_must(...)` 这类只填 must 的构造符合直觉；代价是逻辑代数的严格语义被打破，读者必须知道这个例外。

**区间估计 vs 单点估计。** `CardinalityEstimation` 带 `min/exp/max`，组合规则保留区间，让优化器知道估计的不确定性；代价是代数比简单乘法复杂——must 的 min 要用 `Σmin - (n-1)*total` 夹逼，should 的 max 要截断到 total。

## 边界与常见误解

- **以为过滤会物化一张位图。** 不。qdrant 用一批点 ID 的数组分区实现交并差，`all_of`/`any_of`/`at_least` 把命中项移到前段；没有单独的 `BitSlice` 过滤位图对象。
- **以为 must 一定先于 should。** 不。`ClauseOrder` 由 `by_rejection` 按估计决定；逐点路径默认 `ShouldFirst`、批量路径默认 `MustFirst`，都只是 `order=None` 时的安全默认。
- **以为空 should 是不匹配任何点。** 相反。空 should 表示"无约束、匹配所有点"，`optimize_should` 对它返回 `exact(total)`；这是为了让只填 must 的 Filter 语义直观。
- **以为 must_not 是"must 的取反"。** 不。must_not 是一组"一个都不能命中"的排除条件；`estimate_must_not` 用 `invert_estimation` 取反的是每条条件的命中估计，最终仍按 must 规则合并。
- **以为批量与逐点可能给出不同结果。** 不该。源码有 `collect_matches_agrees_with_check` 测试专门比对二者；若不一致就是 bug，不是允许的浮动。
- **以为 min_should 的门槛效应被忽略。** 不。`select_should_side` 用 `at_least` 实现门槛，`estimate` 侧枚举所有 `min_count` 组合求并；`min_count=0` 才退化为无约束。
- **以为 `CHECK_BATCH_SIZE=1024` 是过滤的时刻表。** 不。它只在 `reads_cold_index()` 为真时用于批量预取；热索引与 plain 路径走惰性逐点，根本不分组。
- **以为嵌套 Filter 会特殊处理。** 不。`Condition::Filter` 在判定、优化、估计三层都递归调用同一套四侧逻辑，组合性来自递归本身。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/segment/src/payload_storage/query_checker.rs` | `check_filter` / `check_condition` | 四侧逻辑与条件递归分派 |
| `lib/segment/src/payload_storage/query_checker.rs` | `check_should` / `check_min_should` / `check_must` / `check_must_not` | 四种逻辑语义的朴素实现 |
| `lib/segment/src/index/query_optimization/optimized_filter.rs` | `OptimizedFilter` / `ordered_by_estimations` / `into_matches` | checker 组装、排序决策、批量/惰性分流 |
| `lib/segment/src/index/query_optimization/optimized_filter.rs` | `check_should_side` / `check_must_side` / `select_must_side` / `select_should_side` | 短路与数组分区两条执行路径 |
| `lib/segment/src/index/query_optimization/clause_order.rs` | `ClauseOrder` / `Side` / `by_rejection` | rank 代价模型与求值顺序 |
| `lib/segment/src/index/query_estimator.rs` | `estimate_filter` / `combine_must_estimations` / `combine_should_estimations` / `invert_estimation` | 四侧估计代数与整条 Filter 折叠 |
| `lib/segment/src/index/struct_payload_index/read_view/optimizer.rs` | `optimize_filter` / `convert_conditions` | 条件到 checker+估计的转换与总装 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`query_checker.rs`、`optimized_filter.rs`、`clause_order.rs`、`query_estimator.rs` 的直接出处。
- [Qdrant 过滤文档](https://qdrant.tech/documentation/concepts/filtering/)：must/should/must_not 四侧语义与嵌套过滤的用户侧说明。

## 与主核 / AI 的关系

主核（`engine/db/`）若要给 agent 的条件检索提供复合过滤，这一页给出四条可迁移经验。

1. **四侧逻辑统一成一种结构。** must/should/must_not/min_should 收进同一 Filter、递归嵌套，比让每种逻辑各走一条路径更好组合，也让优化器有统一的排序入口。
2. **求值顺序交给代价模型。** `conditions/(1-passing)` 同时考虑成本与淘汰率，比固定顺序更省；但要把估计的不确定性保留在区间里，避免把偏差当精确值。
3. **短路与批量都要有。** 热路径逐点短路省条件求值，冷路径批量分区让索引预取；两者共享语义、用测试守住一致性。
4. **把过滤看成集合运算。** 交、并、差、门槛并这套代数既是实现（数组分区）也是心智模型（结果集合），让复合过滤的正确性可推理，而不是一堆 if 的堆砌。

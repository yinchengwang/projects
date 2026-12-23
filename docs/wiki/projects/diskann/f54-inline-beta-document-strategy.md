---
project: diskann
feature: inline-beta-document-strategy
title: 内联 Beta 文档策略：外层放缩并筛选结果，内层算分数与决定导航
page_type: feature
schema_version: 2
refs:
  - path: diskann-label-filter/src/inline_beta_search/inline_beta_filter.rs
    symbols: [InlineBetaStrategy, InlineBetaComputer, apply, FilterResults, search_accessor, default_post_processor, post_process]
  - path: diskann-label-filter/src/inline_beta_search/encoded_document_accessor.rs
    symbols: [EncodedDocumentAccessor, attributes_for, start_point_distances, expand_beam]
  - path: diskann-label-filter/src/inline_beta_search/predicate_evaluator.rs
    symbols: [PredicateEvaluator, visit_and, visit_or, visit_terminal]
  - path: diskann-label-filter/src/query.rs
    symbols: [FilteredQuery, new]
  - path: diskann-label-filter/src/traits/attribute_accessor.rs
    symbols: [AttributeAccessor, visit_labels_of_point]
  - path: diskann-label-filter/src/encoded_attribute_provider/document_provider.rs
    symbols: [DocumentProvider, inner_provider, attribute_store]
  - path: diskann/src/graph/glue.rs
    symbols: [SearchStrategy, DefaultPostProcessor, SearchPostProcess, SearchPostProcessStep]
---
# 内联 Beta 文档策略：外层放缩并筛选结果，内层算分数与决定导航

<figure class="wiki-viz" data-viz="diskann-f54-nest-layers" data-kind="arch-layers" data-title="InlineBetaStrategy 套在搜索、文档供给与后处理周围的层级"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f54-nest-layers.html" title="InlineBetaStrategy 套在搜索、文档供给与后处理周围的层级" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 先讲个场景

开发者已有按向量找近邻的搜索策略，又想按属性引导搜索，还想不让不合规的记录出现在最后结果里。一个通用做法是给底层图搜索一次性换一套实现；另一种是保留原来的算距、访问判定和出队机制，只在它外侧批阅传来的分数与输出。`diskann-label-filter` 的 `InlineBetaStrategy<Strategy>` 描述的就是后一种组合。它的名字容易让人联想到内核中控制过滤决策的 `InlineFilterSearch`，但两者不是同一类型。设想客服检索只向已经签过保密协议的员工显示知识库条目，既希望算法在靠近匹配内容时方向对，也想在最后交付前去掉误入的普通条目。下面围绕真实的文档提供器、Roaring 属性和过滤查询展开，观察过程中的分数与输出分别发生什么变化，也核对清单说的无谓词捷径是否真的存在。

## 一句话职责

内层负责图导航、算分和出队，外层把其重复使用的操作夹在进入队列以及交付之前。外层不保存一个跑完后删除非匹配候选的独立工作集；两端处理各有自己的目标。历史导航轨迹仍然是内层任务的一部分，它在遇到匹配点后怎样更新优先队列，也仍然受同一队列容量和前沿规则控制。理解职责时要看两个实际接口：`search_accessor` 修改计算路径，`default_post_processor` 决定默认如何输出。

## 机制是什么

内层普通处理与标签属性处理是两股可拼的线路。`InlineBetaStrategy` 的 `SearchStrategy` 实现覆盖 `DocumentProvider<DP, RoaringAttributeStore<DP::InternalId>>` 与 `&FilteredQuery<Q>`。`search_accessor` 先取出内层提供器与向量查询，建立内层访问器；再借属性访问器与编码映射构造 `EncodedDocumentAccessor`。后者在起点距离与邻点距离回调时查属性并调分。另一条 `DefaultPostProcessor` 派生链返回 `FilterResults<Strategy::Processor>`，交付前对候选重新求值，最后交给内层处理器。这两套机制合起来才是这里的属性偏向加结果保证。

一个需要留心的边界是后处理并不负责原样接受底层提上来的所有 id。它可以删除不匹配项，但既不会重新计算向量距离，也不会将已达成的偏好自动写成搜索结果。若内层本身也有后处理，它会在上述结果筛选之后运行。因此最优排序与白的匹配集合可以一起看，但谁负责排名、谁负责准入，要分别顺着调用链找。

### 不是所有外层错误都同等处理

标签编码不匹配、查询原语不受某策略支持等可能先使绑定失败；搜索回调出现属性集合缺失时，会沿返回的 `ANNError` 报出；只有表达式求值返回错误时，`InlineBetaComputer::apply` 记警告并将原分数交回去。后处理读标签失败会直接使输出失败。这种分流合理解释了为什么不能用一个笼统的“忽略坏数据”概念描述整个包装。工程上若要求任何标签读取失败都不影响候选排名，还需要专门的容错需求和无标签点测试。

## 数据结构长什么样

外层策略的两个业务字段是 inner 与 beta。绑定后的 `EncodedDocumentAccessor<IA>` 留了内层访问器、编码属性访问器和计算器；候选刚开始排序时，这里还没有一个为整张图准备好的布尔数组。`InlineBetaComputer` 使用已经编码的表达式与 `f32`；同一个表达式要在打分和输出各求值一次。后处理器 `FilterResults<IPP>` 单独留 `Strategy::Processor`，以及以编码属性访问器读取 `Cow<'_, RoaringTreemap>` 的通道。文档层通过 `attribute_accessor()` 给出借用或拥有的集合表示；并不把这个通用集合视图硬编码为某一种标签类型。

`FilteredQuery` 的两个字段是 `query` 和 `filter_expr`，把向量查询与属性约束放在一个对象里，这避免一个包装器靠线程局部变量传标签条件。内层拿到 `query.query()`，外层以原始 `ASTExpr` 创建编码表达式。绑定后的编码表达式使用提供器带来的映射；它不是把表达式留到后处理时再由标签字典临时翻译。两个阶段读的是这种编码真值，且都可读到错误。实际上过滤匹配的真值还要经 `PredicateEvaluator` 对集合求值，而不是单据位图里某个键存在来判定整个合取表达式。

编码对象 `EncodedFilterExpr` 的关键字段是 `ast_id_expr`。`new` 从 `AttributeEncoder` 的共享读写锁借出映射，让 `ASTLabelIdMapper` 处理原始语法；编码失败可以在绑定查询时返回，不延后到拿到某个候选才检查。得到的树以 `PredicateEvaluator` 接到的集合作叶节点判定，合取遇到第一个假值就返回，析取遇到第一个真值就返回，正反会向上汇总。该返回值只说明这一套表达式与这份集合是否匹配；标签映射更新如何和并发查询交错，仍属于供给器与锁边界，不能从树的不可变字段直接导出。

与之配合的搜索暂存是 `SearchScratch`：`best` 存邻居队列，`visited` 记录已发现编号，`beam_nodes` 是一轮待展开的前沿。异步过滤实现使用的核心仍能是这套结构，不因加了一层标签就换成一张独立结果表。`expand_beam` 所见的 `ids` 是内层选择出来的，并非查询端写入的属性集合；调分之后上层做自己的插队、决定后继前沿和停止。文档访问器不能看到还未交给它的候选，因此结果筛选也无须把非匹配项从整个优先队列提前清掉；二者共用搜索暂存，却不共享“合格”标签这个含义。

<figure class="wiki-viz" data-viz="diskann-f54-expand-seq" data-kind="sequence-diagram" data-title="一次展开中，文档访问器怎么把内层回调再送回上层"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f54-expand-seq.html" title="一次展开中，文档访问器怎么把内层回调再送回上层" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 绑定的是文档提供器，而不是另一张标签字典

`InlineBetaStrategy` 的类型实现中，`DP` 是底层向量供给，`RoaringAttributeStore<DP::InternalId>` 是对应的 Roaring 属性存储。`search_accessor` 把 `provider.inner_provider()` 与 `query.query()` 传给 `Strategy`。内层只会收到用户的原始向量查询，不承担解析这个复合查询；它算出的编号与文档上的 id 共享一层文档供给的类型约束。外层通过 `attribute_store().attribute_accessor()` 读取，并把映射交给 `EncodedFilterExpr::new`。这里的映射是编译表达式的输入，不是每次读取分数时都重新注册字符串标签。

### 靠泛型维持内层独立，不引入新的搜索内核

组合可成立是因为 `Strategy` 仍须满足针对内层查询与提供器的 `SearchStrategy` 约定，其访问器可满足 `HasId`。外层把访问器关联类型换为 `EncodedDocumentAccessor<Strategy::SearchAccessor>`，不复制内层方法逻辑。真正的算法代码（用什么数据结构管前沿、何时停止）由内层提供。因此不能把包装当成“任何值都行”的接口：要满足这组提供器、查询借用和错误转换条件。它也不是要求每个非文档提供器都实现一套模板，而是说明这一版本提供的包装范围。

### 起点先收集，再逐条读属性

起点访问方法先委托内层 `start_point_distances`，所有回调和距离放进一个临时 `pairs`，等异步调用完成再遍历。每个 id 调 `attributes_for`；回调把 `(id, Cow)` 交给 `computer.apply(distance, &set)`，最终才把折后的数发回上层。这个顺序保证读到集合时不存在一个“回调还没运行就已被覆盖”的借用问题。集合只在当前处理期间只读，不需要把整张 Roaring 位图拷成独立数组。起点集合本身由内层返回，外层并不从位图新建或者扩充搜索入口。

### 展开时两批分数，应用仍然讲究位置

`expand_beam` 把 `ids`、`pred` 与内层算分回调一起交给内层，内层按自己的规则判重、算距并填入 `pairs`。内层全部返回后，外层按回调收到的条目找属性、求表达式的布尔结果，再发出折扣分数。一致的 id 仍用于把分数送入后续选择的队列，标签不成为新的队列键。访问谓词和标签谓词接在不同的位置：前者管理邻点是否已经见过，后者留意是否要给予奖励。批量缓存是这次调用的临时缓冲；源码既没有固定在每轮共享同一个缓存，也没有为每个 id 预先算好整套结果再交给内层。

### 同一表达式，两种调用环境

`InlineBetaComputer::apply` 当次新建 `PredicateEvaluator` 阅读属性集合，再执行编码表达式。若返回 true，将距离乘 `beta_value`；false 和错误的原始距离原样返回。失败分支写警告，因此这个“读标签失败”的表达层不会直接把一次展开中断为错误。然而，点位根本没有标签集合时，`attributes_for` 会先返回错误，外层 `expand_beam` 用问号传播，并非所有属性问题都走静默透传。两件行为不能混写：表达式求值失败返回原始分数，拿不到集合则可能是配置数据错误。

### 写回输出前的二次判定

`InlineBetaStrategy` 的默认处理器类型是 `FilterResults<Strategy::Processor>`。`FilterResults::post_process` 逐个看输入候选，再通过文档访问器读同一 `filter_expr`，只有表达式为真才会放进局部 `filtered_candidates`，之后调用 `inner_post_processor.post_process`，把清理过的迭代器传给下游。源码的注释直言缓存性能还有改进空间，因为这里没有把属性跟随邻点一起预先携带。它不会把折扣因子用在结果后处理的数值判断上：此处关注的是真值，而不是算一个更小的分数。

### “没挂谓词”在源码里不是自动直通

基准配套代码常见另一种 `BetaFilter`，其标签源可以被构造为全不匹配的位图，使所有数原样透传。`InlineBetaStrategy` 本身却固定接受带 `ASTExpr` 的 `FilteredQuery` 并把它编码送给 `EncodedDocumentAccessor`，没有像 `Option<EncodedFilterExpr>` 这样专门跳过读集合与求值的路径。用空允许集合作为示例的数据，也只能得到布尔表达式的结果，不代表实现绕过这些步骤。组合减少的是复制搜索代码的维护负担，而不是每种参数状态下都执行相同的分支数量。

<figure class="wiki-viz" data-viz="diskann-f54-pass-flow" data-kind="flow-chart" data-title="无谓词的清单预期与源码分叉：结果和打分都仍查文档属性"></figure>
<iframe class="wiki-viz-frame" src="_viz/diskann-f54-pass-flow.html" title="无谓词的清单预期与源码分叉：结果和打分都仍查文档属性" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一次操作里数据怎么变

假定其他条件固定，某个起点原始距离为 12，beta=0.5：它的标签位图含表达式所需的编码标签时，评分回调发 6；不含时保持 12。一步展开若返回原始分 10，位于集合中则发 5。两者待入队之前，都不会把属性一同送进普通邻居对象。搜索过程中，只要某点的分数低，就可能被安排为前沿，但不意味着它会在输出时留下；非匹配项可以引导路径，然后由 `FilterResults` 移出结果列表。把代码写成有序图例更容易看清：“是标签源，就进结果”被拆成了两次独立判断。

输出端可以集中说清楚：候选 A 匹配、B 不匹配、C 匹配。处理循环读完三者的标签集合后，局部列表留下 A、C；B 被移出，A、C 按**原候选分数**传给内层处理器。图搜索时得到的折扣并没有因为这一步变成无界搜索：原先反复拨给匹配点的偏置仍在队列中发挥过作用。后处理读不到某个候选的标签则返回错误，而不是悄悄丢掉那个点，因此服务不能把它误认成精确且容错的过滤结果。

每次新查询开始时，策略绑定产生自己的文档访问器，若干展开共享这轮中的编码表达式；候选的标签集合按需读取，不由外层记成一份永久真值。所以若搜索时长超过了一次发布属性更新的时长，同一次搜索的前后结果理论上可观察到不同状态；缓存位图或锁范围并不是本策略声明的保证。在服务端要证明结果权限有效，就还应在交付时核对实际可见版本，而不是把 beta 折扣视为令牌。源里关于结果后处理计算性能的注释也提醒读者：这里强调了职责拆分，并不表示已经消除了属性读取开销。

## 关键取舍

这层的收益主要是复用。内层可以保留不同的前沿管理和展开方式，只需保持搜索策略接口；属性表达式也留在文档层，不让通用图索引认识每个属性集合的类别。代价是把距离的生成与修正之间拉开一个异步边界，用暂存计算，并在交付前再读一次。两次标签读取如果中间修改属性，可能得到不同状态，因此只能由上游供给保证一个明确的查询可见性，不能只凭一次搜索宣称看到了完整快照。工程上若用户需要强一致性，应明确它由版本服务提供，而不是由 beta 的力度保证。

## 边界与常见误解

- **不只是套上任意策略。** 这里的实现针对 `DocumentProvider<DP, RoaringAttributeStore<DP::InternalId>>` 与 `FilteredQuery`，要求有属性访问器、内层 `IntoUsize` 等条件。需要适配自己的提供器，不能说任意枚举或量化距离图只要把策略放进来就足够了，也不能删去内层所需的访问器约束。
- **内联 Beta 不等同于 `InlineFilterSearch`。** 本页是标签包中的搜索策略；`diskann` 核心的 `InlineFilterSearch` 处理过滤导航和自适应 L。两者共享过滤、导航的一般术语，但源码没有把 `InlineBetaStrategy` 定义为 `InlineFilterSearch` 的委托器，也没有列出它自动触发自适应 L 的配置。
- **箭头上的过滤，不是输入列表上的预过滤。** `FilterResults` 等内层返回再检查。原始输入、起点由谁提供不由此替代验证；输入候选集合为空时不会凭空补给候选。若要构造特定准入策略，仍要看搜索器如何将它组合。
- **“未挂谓词就直通”是按清单字面理解，不符合这份实现。** 这里没有 all-match 的位图跳过构建器或访问器读取的专门分支；只有表达式结果真时才折分的事实，不能被解读为一个全局快速路径保证。

## 源码落点

`diskann-label-filter/src/inline_beta_search/inline_beta_filter.rs` 定义策略、计算器、结果过滤；同模块的 `encoded_document_accessor.rs` 读属性和处理异步回调，`predicate_evaluator.rs` 的 `visit_and`、`visit_or`、`visit_terminal` 决定布尔值。`diskann-label-filter/src/query.rs` 定义向量与表达式并存，属性适配与返回集合的约定在 `diskann-label-filter/src/traits/attribute_accessor.rs` 的 `AttributeAccessor`。策略接口的返回处理器边界由 `diskann/src/graph/glue.rs` 约定，包装器自身没有另设查询存储或另一套索引。

## 参考

- [DiskANN 上游仓库](https://github.com/microsoft/DiskANN)：按 Rust workspace 的 `diskann-label-filter` 模块核对。
- [Rust 异步编程](https://rust-lang.github.io/async-book/)：理解先收集异步回调，再用局部缓冲计算的次序。

## 与主核 / AI 的关系

AI 检索里“仅检索有权限且质量足够高的文档”如果需要在导航中体现偏好，与本层思路相近，但准入条件还要由服务端确权。主核 `engine/db/` 若借鉴，应将规约判定的结果、查询参数和属性版本一起记录，并确定读取失败是拒绝还是重试。过滤真值是业务边界，beta 只是鼓励走入某类点的偏好。用上这一层可以减少自定义策略的重复实现，但不能代替权限校验、一致性和结果统计。

对服务端而言，还可以用两个观测值讲清成本：匹配点数与总访问点数，不能把 `cmps` 当成匹配计数。若使用异步回调日志，应区分拿到标签、完成表达式判定、最终输出这三步。主核若给查询增加属性版本，版本至少要贯穿这两个属性判定边界，不能仅附在返回记录上。AI 检索场景下，这能减少“搜索阶段用旧偏好、交付阶段用新权限”之间的解释盲区。本页不声称该策略已做这种版本控制，而是把实现现有的组合接缝与要补的保护讲清。

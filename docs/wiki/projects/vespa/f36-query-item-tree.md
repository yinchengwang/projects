---
project: vespa
feature: query-item-tree
title: 查询项树：And、Or与弱与的求值
page_type: feature
schema_version: 2
refs:
  - path: container-search/src/main/java/com/yahoo/prelude/query/Item.java
    symbols: [Item, getItemType, toProtobuf, clone]
  - path: container-search/src/main/java/com/yahoo/prelude/query/CompositeItem.java
    symbols: [CompositeItem, subitems, addItem, adding, getItemIterator, ensureNotInSubtree]
  - path: container-search/src/main/java/com/yahoo/prelude/query/AndItem.java
    symbols: [AndItem, ItemType, toProtobuf, ItemAnd]
  - path: container-search/src/main/java/com/yahoo/prelude/query/NotItem.java
    symbols: [NotItem, addNegativeItem, getPositiveItem, negativeItems, TrueItem]
  - path: container-search/src/main/java/com/yahoo/prelude/query/WeakAndItem.java
    symbols: [WeakAndItem, targetHits, defaultTargetHits, resolveTargetHits, toProtobuf]
  - path: searchcore/src/vespa/searchcore/proton/matching/blueprintbuilder.cpp
    symbols: [BlueprintBuilderVisitor, visit, buildIntermediate, buildWeakAnd, buildChildren, ProtonAnd, ProtonOr, ProtonWeakAnd]
  - path: searchlib/src/vespa/searchlib/queryeval/intermediate_blueprints.cpp
    symbols: [AndBlueprint, OrBlueprint, WeakAndBlueprint, combine, createIntermediateSearch, sort]
  - path: searchlib/src/vespa/searchlib/queryeval/andsearch.cpp
    symbols: [AndSearch, create, get_hits, or_hits_into, and_hits_into, offerFilterToChildren]
---

# 查询项树：And、Or与弱与的求值

## 先讲个场景

你在 YQL 里写 `where title contains "wireless" and body contains "charging"`，容器把这串文本解析成一棵树：根是 `AndItem`，两个孩子是词项。到了内容节点，这棵树不再以 Java 对象存在，而是被反序列化成 C++ 节点树，再由 `BlueprintBuilderVisitor` 逐节点改写成一棵 `Blueprint` 计划树——`AndItem` 变成 `AndBlueprint`，词项变成倒排迭代器。求值从最底层开始：每个词项迭代器吐出自己命中的文档集合，父节点按连接符合并——And 取交、Or 取并、Not 取差。同一批词项，光把根从 And 换成 Or，返回的文档集合就完全不同；词项一个没动，结果却天差地别。更反直觉的是 WeakAnd：它一开始像 Or（命中一个子项就够），随着看到的命中越来越多，逐渐变得像 And。这一页沿着「Java 项树 → protobuf → C++ 节点树 → Blueprint → 迭代器」这条链，把树的形状如何决定求值次数与结果讲透。这条链跨了容器与内容两个进程、五种表示形态，但树的拓扑从头到尾不变——变的只是每个节点的承载类型。抓住这一点，就能理解为什么查询改写只需换根、而调优往往只动一两个连接符。

## 一句话职责

查询项树把与、或、非、带权项组织成一棵可遍历的树：容器侧用 `CompositeItem` 系列构造并序列化它，内容侧用 `BlueprintBuilderVisitor` 把每个节点改写成对应的 `Blueprint`，求值自底向上——叶子出命中集，父节点按语义合并，WeakAnd 按权重累积到目标命中数。

## 机制是什么

### 项树有两个世界：容器侧的对象与核侧的蓝图

同一棵查询树在管线两端有两种形态。容器侧是 Java 对象：`Item` 是抽象基类，`CompositeItem` 持有 `List<Item> subitems`，`AndItem`/`OrItem`/`NotItem` 都继承它，`WeakAndItem` 继承 `NonReducibleCompositeItem`。这些对象负责构造、改写与序列化——`toProtobuf` 把 `AndItem` 写成 `ItemAnd`、`WeakAndItem` 写成 `ItemWeakAnd` 并带上 `targetNumHits`。内容节点侧是 C++：反序列化得到 `ProtonAnd`/`ProtonOr`/`ProtonWeakAnd` 等节点，再由 visitor 改写成 `AndBlueprint`/`OrBlueprint`/`WeakAndBlueprint`。「求值」发生在 C++ 侧，但「树的形状」在 Java 侧就已经定好——这就是「查询调优动的是树形不是词」的结构基础。

### 叶子先出命中集，父节点再合并

求值严格自底向上。每个词项叶子对应一个倒排迭代器，能吐出命中该词的文档 id 序列。`AndSearch` 的 `get_hits` 用 `TermwiseHelper::andChildren` 把所有孩子的命中集按位与；`or_hits_into` 则按位或。也就是说，父节点不重新扫描倒排表——它拿的是孩子已经算出来的集合，做的是集合运算。树的深度决定合并次数，分支的代价决定要读几次倒排：And 的第一个孩子通常选最稀疏的（代价最低），随后每个孩子都要 seek 到当前候选文档，命中集不断收缩。

### 三种连接符的合并语义完全不同

`AndBlueprint::combine` 返回 `min(data)`——命中估计取所有孩子的最小值，因为交集不可能比最小的集合还大；`OrBlueprint::combine` 返回 `sat_sum(data, get_docid_limit())`，即饱和加法（不超过文档总数），因为并集是各集合之和的上界。`sort` 也不同：And 用 `AndFlow::sort` 按代价排、让最便宜的先求值，还会 `reorder_for_extra_strictness`；Or 用 `OrFlow::sort`，非代价排序时用 `TieredGreaterEstimate`。WeakAnd 的 `sort` 干脆是空实现，注释写「顺序必须和 `_weights` 保持一致」——因为权重与孩子一一对应，重排会错位。

### Not 是「正项减负项」

`NotItem` 的语义和 And/Or 不同：第一个孩子是正项，其余都是负项。`addNegativeItem` 在没有任何孩子时先 `insertTrueFirstItem()`——补一个 `TrueItem`（匹配所有文档），再把负项加进去。`getPositiveItem` 在没有孩子时也返回 `new TrueItem()`。C++ 侧对应 `AndNotBlueprint`（`visit(ProtonAndNot& n) { buildIntermediate(new AndNotBlueprint(n.elementwise), n); }`），`andnotsearch.cpp` 里 `doSeek` 先让第一个孩子 seek，再用后续孩子在候选上做排除。理解「第一个孩子是全集」这一点，才能解释为什么 `!foo` 这样的纯否定查询也能返回结果。

### WeakAnd 是按权重累积的 n-of-m

`WeakAndItem` 的类注释说它「表现得像 Or，除非返回很多命中，那时就开始更像 And；也可以看成 n-of-m 操作符，n 起初是 1，随命中增多逐渐涨到 m」。它持有 `Integer targetHits`（默认 `defaultTargetHits = 100`）与 `totalTargetHits`，`resolveTargetHits` 的优先级是：显式 `targetHits` → 按内容节点份额折算的 `totalTargetHits` → 默认 100。C++ 侧 `WeakAndBlueprint` 持有 `_n`、`_weights`、`_scores`（`WeakAndPriorityQueue`，按 n 建堆）、`_stop_word_strategy` 与 `_matching_phase`；`addTerm(bp, weight)` 同时加孩子与权重。`createIntermediateSearch` 把每个孩子连同权重和命中估计打包成 `WeakAndSearch::Terms`，调 `WeakAndSearch::create(...)` 并传 scorer（`Bm25TermFrequencyScorer`）。`always_needs_unpack` 返回 true——WeakAnd 必须解包每篇命中的特征。

### 它不解决什么

项树本身不做打分排序、不做分页、不做超时控制——那些在 `Query` 的其他段（f35）。`CompositeItem.addItem` 只做结构校验：`Validator.ensureNotNull`、不能加自己、不能加 `RootItem`、不能加 `PureWeightedItem`，`ensureNotInSubtree` 防止成环，然后 `item.setParent(this)`。它不检查「And 的孩子是不是该按代价排序」——那是 C++ 侧 `Blueprint.sort` 的事；也不做查询改写（那是容器 Searcher 链的事，如 `NormalizingSearcher` 整体换根）。树的语义在叶子与连接符，改写与优化是另外两层。

<figure class="wiki-viz" data-viz="vespa-item-tree-ops" data-kind="tree-ops" data-title="查询项树从叶子命中到父节点合并的求值过程"></figure>

## 数据结构长什么样

### Item 与 CompositeItem：树的骨架

`Item` 是抽象基类，声明 `getItemType()`、`getName()`、`toProtobuf(SerializationContext)`、`clone()` 等契约。`CompositeItem` 持 `private List<Item> subitems = new ArrayList<>(4)`——初始容量 4，暗示典型查询的孩子数不多。`getItemIterator()`/`items()` 提供遍历，`addItem(int index, Item)` 支持按下标插入，`getItem(int)` 取孩子。`adding(Item)` 是统一入口：非空、非自身、非 `RootItem`、非 `PureWeightedItem`，若孩子是 `CompositeItem` 还要 `ensureNotInSubtree` 防环，最后 `setParent(this)` 建立双向链接。`ensureNotInSubtree` 沿 `getParent()` 一路往上走到根，若发现目标节点在路径上就抛 `IllegalArgumentException("... would create a cycle")`。

### AndItem / OrItem / NotItem：三种 CompositeItem

`AndItem` 与 `OrItem` 很薄：只覆写 `getItemType()`（返回 `ItemType.AND`/`OR`）、`getName()`（"AND"/"OR"）与 `toProtobuf`。`AndItem.toProtobuf` 建 `ItemAnd.newBuilder()`，遍历 `items()` 逐个 `child.toProtobuf(context)` 加进 `children`，再包成 `QueryTreeItem.setItemAnd`。`OrItem` 结构对称。`NotItem` 多一层语义：第一个孩子是正项、其余是负项，`negativeItems()` 返回 `items().subList(1, getItemCount())`，`getPositiveItem()` 在无孩子时返回 `TrueItem`。这三者共同构成「与 / 或 / 非」三件套。

### WeakAndItem：不可约复合节点

`WeakAndItem extends NonReducibleCompositeItem`——「不可约」意味着它不会像 And/Or 那样在优化时被合并或吸收。字段：`Integer targetHits`、`Integer totalTargetHits`，都是可空（`null` 表示没设）。构造器有多组兼容重载（带 `unusedIndex` 的已废弃，Vespa 9 会删）。`getN()` 在 `targetHits != null && > 0` 时返回它，否则返回 `defaultTargetHits`——这是老 API 的兼容路径。`nIsExplicit()` 判断目标命中数是否被显式设置。`toProtobuf` 写 `ItemWeakAnd`，`setIndex("")`、`setTargetNumHits(resolveTargetHits(context))`，逐个加孩子。`resolveTargetHits` 的三优先级（显式 / 按份额折算 / 默认 100）是理解分布式 WeakAnd 的关键：`totalTargetHits` 是全集群目标，每个内容节点按自己的份额折算。

### Blueprint 侧：AndBlueprint / OrBlueprint / WeakAndBlueprint

`intermediate_blueprints.h` 里，`AndBlueprint` 与 `OrBlueprint` 继承 `IntermediateBlueprint`，都 `supports_termwise_children()`（返回 true），都实现 `calculate_flow_stats`、`combine`、`exposeFields`、`optimize_self`、`get_replacement`、`sort`、`createIntermediateSearch`、`createFilterSearchImpl`。`WeakAndBlueprint` 多了私有字段 `_scores`（`unique_ptr<WeakAndPriorityQueue>`）、`_n`、`_stop_word_strategy`、`_weights`、`_matching_phase`，并提供 `addTerm(Blueprint::UP, uint32_t weight)`——加孩子与加权重是同一个动作，这保证了二者下标对齐。

### 迭代器侧：AndSearch 与它的变体

`AndSearch::create(children, strict, unpackInfo)` 按 strict 与 unpack 需求选择实现：strict 且全解包用 `AndSearchStrict<FullUnpack>`，strict 且空解包用 `AndSearchStrict<NoUnpack>`，其余用 `AndSearchNoStrict<...>`。`AndSearchStrict` 的 `doSeek` 先对所有孩子 `doSeek(docid)`，失败时 `advance` 用 `std::max(firstChild.getDocId()+1, failedChild.getDocId())` 推进——严格模式让所有孩子都对齐到同一个候选文档，非严格模式允许孩子各自跳到自己的下一个命中。`AndSearch` 还提供 `get_hits`（位与）、`or_hits_into`、`and_hits_into`、`offerFilterToChildren`（把过滤器依次递给每个孩子），以及元素 id 的交集运算。

### 容器基类 MultiSearch 与解包信息

`AndSearch`/`OrSearch` 都继承 `MultiSearch`，它持有 `Children`（子迭代器向量）并提供 `getChildren()`、`seek` 循环与 `offerFilterToChildren` 的公共骨架——And 与 Or 的差别集中在「怎么判定一个 docid 是命中」这一处。`UnpackInfo` 则记录哪些孩子需要在命中时解包 match data：`FullUnpack::unpack` 对所有孩子调 `doUnpack`，`SelectiveUnpack::unpack` 用 `_unpackInfo.each(...)` 只解包被标记的孩子，`needUnpack(index)` 决定某个位置是否需要。这个结构解释了为什么 And/Or 的 `supports_termwise_children()` 都返回 true 却仍要按 unpack 需求分派实现——termwise 求值把若干叶子合并成一个子进程，只有真正参与打分的字段才值得解包，其余文档在 `UnpackInfo` 里被直接跳过。`AndBlueprint::createIntermediateSearch` 先 `calculateUnpackInfo(md)` 再决定走 termwise 还是普通路径，正是把「谁需要特征」提前算好，避免求值时逐文档判断。

<figure class="wiki-viz" data-viz="vespa-item-tree-semantics" data-kind="matrix-grid" data-title="逻辑节点与合并语义、命中估计的对应矩阵"></figure>

## 怎么实现的

### 第一站：容器侧构造树

用户在查询里写 `and`/`or`/`and not`/`weakAnd`，`YqlParser`（或文本查询解析器）造出对应的 `Item` 对象：`AndItem`/`OrItem`/`NotItem`/`WeakAndItem`，叶子是 `WordItem`/`NumberTermItem` 等。`CompositeItem.addItem` 把孩子挂进 `subitems` 并设父指针，核心校验集中在 `adding`：非空、非自身、非 `RootItem`、非 `PureWeightedItem`，`ensureNotInSubtree` 防环。`QueryTree extends RootItem`，构造时 `super(root)` 把真正的语义根放进位置 0。此时树的形状已经确定，后面所有层只是遍历它。

### 第二站：改写器动的是树形，不是词

容器 Searcher 链上的改写器整体换根，不逐叶修改。`NormalizingSearcher` 用 `tree.setRoot(rootItems.get(0))`，`StemmingSearcher` 用 `tree.setRoot(newRoot)`，`WeakAndReplacementSearcher` 用 `setRoot(replaceOrItems(root, hits))`，`QueryTree.withRank(Item)` 则建一个 `RankItem`、把当前根与给定项都加进去、再 `setRoot(result)`。这些都是 O(1) 的根替换——树形一变，后续求值路径就变，而词项对象本身可能一个都没改。这正是「查询调优动的是树形」的机械原因。

### 第三站：toProtobuf 把树序列化

`QueryTree.toProtobuf` 把根写进 protobuf，每个 `Item` 的 `toProtobuf(SerializationContext)` 分支写自己的消息类型：`AndItem` → `ItemAnd`（孩子递归写入 `children`），`WeakAndItem` → `ItemWeakAnd`（额外写 `index=""` 与 `targetNumHits=resolveTargetHits(context)`）。到这里，Java 对象形态的树变成一段可跨节点传输的字节——`targetHits` 这样的参数随树一起走，不需要另开通道。

### 第四站：内容节点反序列化成 C++ 节点树

`MatchTools` 收到 protobuf 后调 `_query.buildTree(queryTree, location, viewResolver, indexEnv)`（`match_tools.cpp` 的 trace 写 "Deserialize and build query tree"）。`Query::buildTree` 造出 `ProtonNodeTypes` 的节点树，然后跑几个 visitor：`ResolveViewVisitor` 解析每个词项的 view，`NeedsRankingVisitor` 判断是否需要 ranking（`visit(ProtonNodeTypes::WeakAnd&)`、`WandTerm`、`NearestNeighborTerm`、`SparseTensorWandTerm` 都会把 `_needs_ranking` 置 true——WeakAnd 需要打分才能排序候选），`MatchDataReserveVisitor` 预留 match data 槽位。这一层不改树的逻辑形状，只填运行期信息。

### 第五站：BlueprintBuilderVisitor 逐节点改写成计划树

`Query::make_blueprint` 调 `BlueprintBuilder::build(requestContext, *_query_tree, ...)`。其内部的 `BlueprintBuilderVisitor` 对每个节点类型分派：`visit(ProtonAnd&)` → `buildIntermediate(new AndBlueprint(), n)`；`visit(ProtonOr&)` → `OrBlueprint`；`visit(ProtonAndNot&)` → `AndNotBlueprint(n.elementwise)`；`visit(ProtonWeakAnd&)` → `buildWeakAnd(n)`；`visit(ProtonTrue&)` → `AlwaysTrueBlueprint`；`visit(ProtonFalse&)` → `EmptyBlueprint`；所有词项 → `buildTerm(n)`，后者通过 `_context.getIndexes().createBlueprint(...)` 造叶子蓝图，并用 `n.setDocumentFrequency(...)` 回填文档频率。`buildIntermediate` 先 `buildChildren(*blueprint, n.getChildren())` 递归造孩子，再挂在父节点上——树的形状在改写中保持不变，每个节点换成了可优化、可生成迭代器的蓝图。

### 第六站：WeakAnd 的特殊构建

`buildWeakAnd(ProtonWeakAnd& n)` 遍历孩子节点，把每个孩子按权重加进 `WeakAndBlueprint`：`wand->addTerm(build(_requestContext, *node, ...), weight)`。权重要么来自节点、要么来自默认，C++ 侧 `WeakAndBlueprint::addTerm` 把蓝图与 `_weights` 同步 push——顺序一致性由 `sort()` 空实现来保证。构造期 `_scores = WeakAndPriorityQueue::createHeap(n, thread_safe)`，按目标命中数 n 建堆，堆里保存当前最好的 n 个候选分数。这是 WeakAnd「按权重累积到 n」的数据基础。

### 第七站：命中估计与排序在 Blueprint 层完成

`AndBlueprint::calculate_flow_stats` 用 `AndFlow::estimate_of(get_children())` 估计命中量，`combine` 取 `min(data)`；`OrBlueprint` 用 `OrFlow::estimate_of` 与 `sat_sum`。`optimize_self(FIRST)` 阶段 And 会把嵌套的 And 孩子拍平（`while (child->childCnt() > 0) addChild(child->removeLastChild())`）、移除 `asAlwaysTrue()` 的孩子；Or 则拍平 Or 孩子、移除空估计孩子。`get_replacement()` 在只剩一个孩子时把它提上来。`sort()` 按 flow 或 estimate 排序，And 还会为 extra strictness 重排前三个孩子——这些优化改变了求值顺序（也就是读倒排的次数），但不改变语义结果。

### 第八站：createIntermediateSearch 生成迭代器

`AndBlueprint::createIntermediateSearch` 先算 `UnpackInfo`，若 `should_do_termwise_eval` 为真就用 `TermwiseBlueprintHelper` 把 termwise 孩子打包成一个 `AndSearch`，再 `helper.insert_termwise` 插回；否则直接 `AndSearch::create(sub_searches, strict(), unpack_info)`。最后 `search->estimate(getState().estimate().estHits)` 把估计写进迭代器。`OrBlueprint` 对称地生成 `OrSearch`。这一层把「计划树」变成「可 seek 的迭代器树」——后面的求值就是在这棵迭代器树上推进 docid。

### 第九站：And 的 seek 如何收缩集合

`AndSearchStrict::doSeek` 让所有孩子 `doSeek(docid)`；若有孩子失败，`advance<doSeekOnly>` 用 `std::max(firstChild.getDocId()+1, children[failedChildIndex]->getDocId())` 把第一个孩子推进到「失败孩子之后」的位置，再重新逐个 seek。循环直到所有孩子在同一个 docid 上命中，或某个孩子到末尾。非严格模式只让第一个孩子 seek、其余孩子用 `seek(nextId)` 各自跳跃。这个差异解释了为什么「叶子顺序」影响代价：第一个孩子选得好（命中少），后面要 seek 的次数就少。`get_hits(begin_id)` 走位运算路径 `TermwiseHelper::andChildren`，用于过滤器合并等场景。

### 第十站：Or 的 seek 如何扩张集合

`OrSearch::doSeek` 的逻辑是取所有孩子当前 docid 的最小值作为候选；若某孩子在候选上命中就推进；所有孩子都越过候选时返回该候选为命中。与 And 相反，Or 的孩子顺序对结果没有影响（并集可交换），但代价排序仍影响提前终止——`OrBlueprint::sort` 用 `OrFlow::sort` 把命中多的放前面。`combine` 用饱和加法 `sat_sum`，保证估计不超过 `get_docid_limit()`。

### 第十一站：WeakAnd 的累积与提升

`WeakAndBlueprint::createIntermediateSearch` 把每个孩子的迭代器、权重、命中估计装进 `WeakAndSearch::Terms`，建 `wand::MatchParams`（含 `_scores`、`_stop_word_strategy`、`DEFAULT_PARALLEL_WAND_SCORES_ADJUST_FREQUENCY`、docid_limit），再 `WeakAndSearch::create(terms, innerParams, Bm25TermFrequencyScorer, _n, strict(), readonly_scores_heap)`。`readonly_scores_heap` 由 `_matching_phase != FIRST_PHASE` 决定——第一阶段的堆可写（继续累积），后续阶段只读。求值时每个候选文档累加命中子项的权重，分数进最小堆；堆满 n 后只有分数超过堆顶的文档才能进入。这就是「几个词项命中就够」的动态阈值：n 越小越像 Or，n 越大越像 And。`set_matching_phase` 与 `always_needs_unpack` 保证 WeakAnd 的结果带着排序特征进入后续排序阶段。

### 第十二站：同一批叶子换连接符，结果如何变

设叶子 A 命中 `{1,2,3,4}`、叶子 B 命中 `{3,4,5,6}`。And 的交集是 `{3,4}`——两次倒排遍历，命中集从 A 的 4 条收缩到 2 条；Or 的并集是 `{1,2,3,4,5,6}`——6 条；Not（A 为正、B 为负）是 `{1,2}`——先取 A 再排除 B 的命中；WeakAnd（n=100、权重各 1）在文档不足 100 时几乎返回并集，随着命中累积，只有同时命中两个词项的文档（`{3,4}`）分数最高、稳居堆顶。四个结果来自完全相同的两个叶子——差别只在根节点是什么。树形决定的不只是「集合怎么合并」，还包括「要 seek 多少次」「是否需要 unpack 特征」「能否提前停」。

### 第十三站：从项树到命中集的完整一次

一次查询走完：`Query` 里的 `Model.queryTree` 是 Java 项树 → `toProtobuf` 序列化 → 内容节点 `buildTree` 反序列化为 C++ 节点树 → visitor 填 view/ranking/match data 信息 → `BlueprintBuilderVisitor` 改写成蓝图树（And/Or/WeakAnd/叶子）→ `optimize_self` 拍平与排序 → `createIntermediateSearch` 生成迭代器树（`AndSearch`/`OrSearch`/`WeakAndSearch`）→ 逐 docid `seek`/`doSeek` 产出命中集 → 上层 `collect` 与排序。每一步都保持树的拓扑，只是换了一种表示。Tuning 这棵树时，改连接符比改词项影响更大——因为连接符决定的是整条求值路径。

<figure class="wiki-viz" data-viz="vespa-item-tree-diff" data-kind="state-diff" data-title="同一叶子集合换连接符后的命中集差异"></figure>

## 一次操作里数据怎么变

### 构造期：两词一树

设查询 `and(title contains "wireless")(body contains "charging")`。解析后根是 `AndItem`，两个孩子是 `WordItem`。`CompositeItem.addItem` 给每个孩子设 `parent = andItem`，`subitems` 列表为 `[wireless, charging]`。`QueryTree` 的位置 0 是这个 AndItem。此时没有任何命中集，树只是结构。

### 序列化期：树变成 protobuf

`toProtobuf` 递归写出 `QueryTreeItem`，根是 `itemAnd`，`children` 两项各是词项消息。WeakAnd 若出现，会额外带 `targetNumHits=100`（默认）或用户显式值。这棵树被下发到各内容节点。`ClusterSearcher` 在 clone 前主动 `getQueryTree()` 一次，保证只解析序列化一次。

### 反序列化期：protobuf 变成 C++ 节点树

内容节点 `buildTree` 造出 `ProtonAnd` 节点，两个 `ProtonStringTerm` 孩子。`ResolveViewVisitor` 把词项的字段映射到实际索引 view；`NeedsRankingVisitor` 判断这个查询不需要 ranking（And + 普通词项）；`MatchDataReserveVisitor` 给词项预留 match data 位置。树的拓扑没变。

### 计划期：节点树变成蓝图树

`BlueprintBuilderVisitor.visit(ProtonAnd&)` 建 `AndBlueprint`，`buildChildren` 递归为每个词项建叶子蓝图。`AndBlueprint::combine` 算出命中估计取两孩子最小值；`optimize_self` 没有可拍平的嵌套 And；`sort` 按代价把稀疏词项排前。若根节点换成 `OrItem`，这里就变成 `OrBlueprint`、`combine` 用饱和加法；换成 `WeakAndItem`，就走 `buildWeakAnd` 带权重建堆。

### 求值期：docid 在迭代器树上推进

`AndSearchStrict` 从 docid=1 开始：第一个孩子 seek 到 1（假设命中），第二个孩子 seek 到 1（未命中，推进到 3）；`advance` 把第一个孩子推到 3，它命中；两个孩子都在 3 命中 → 输出 3。继续到 4 命中、5 时第二个孩子到 6、第一个到 6 未命中……最终输出 `{3,4}`。若根是 Or，`OrSearch` 输出两个孩子的并集 `{1,2,3,4,5,6}`；若根是 WeakAnd，每个文档累加命中权重进堆，最终堆顶是 `{3,4}`。命中集差异完全来自根节点语义。

### 回收期：统计与特征上传

`AndSearch::estimate` 把预先算好的命中估计写进迭代器，`WeakAndBlueprint::always_needs_unpack` 保证命中文档的特征被解包上传，供 `Ranking` 阶段打分。整条链里，树的每个节点都被访问一次（构造蓝图）、每个孩子都被 seek 若干次（求值）——「树的形状直接决定要读几次倒排」这句话，就是指这两处访问次数。

### 一次完整求值的形状复盘

把上面四段连起来看：构造期定下根是 And、叶是两个词项；序列化期把这棵树变成 protobuf 的 `itemAnd + children`；反序列化期在内容节点长出 `ProtonAnd + ProtonStringTerm`，visitor 给词项填好 view、预留 match data；计划期 `BlueprintBuilderVisitor` 把它改写成 `AndBlueprint` 加两个叶子蓝图，`combine` 算出估计、`sort` 排好顺序；求值期 `AndSearchStrict` 逐 docid 推进，输出 `{3,4}`。叶子始终是那两个词，根始终是那个 And，变的只是承载类型。若构造期把根换成 OrItem，后面三步会分别产出 `itemOr`、`ProtonOr`、`OrBlueprint`、`OrSearch`，最终返回 `{1,2,3,4,5,6}`——一次调优的全部差异，就藏在构造期那个根节点的选择里。

## 关键取舍

**树形 vs 词项**：改连接符能彻底改变结果集合与求值代价，改词项只改变叶子命中集。调优时优先看树形——And 的代价排序、WeakAnd 的 n、是否需要 unpack，都比换一个同义词影响大。

**严格 vs 非严格 seek**：`AndSearchStrict` 让所有孩子对齐到同一 docid，语义严格但 seek 次数多；非严格模式让孩子各自跳跃，省 seek 但要求调用方处理不对齐。选哪种由 `strict()` 与 unpack 需求决定，是代价与正确性的直接兑换。

**Or 的可交换性 vs And 的顺序敏感**：Or 的并集与孩子顺序无关，排序只影响终止快慢；And 的交集虽可交换，但 seek 次数高度依赖第一个孩子的稀疏度——所以 `AndFlow::sort` 会精心安排顺序。

**WeakAnd 的 n-of-m 弹性**：n 小召回高、像 Or，打分成本低但可能带回弱相关文档；n 大更接近 And、精度高但扫描更多。默认 100 是经验值，`totalTargetHits` 的份额折算让分布式场景能按节点规模分配目标。

**拍平优化 vs 语义保真**：`optimize_self` 把嵌套 And/Or 拍平、移除恒真/空孩子，减少节点开销；但 WeakAnd 是 `NonReducibleCompositeItem`，不参与这类归并——从而提高权重与孩子的一一对应。

## 边界与常见误解

- **以为 And/Or  Conn 的合并等于重新扫倒排，实际是集合运算。** 叶子迭代器算出命中集后，父节点用 `TermwiseHelper::andChildren` 位与、`or_hits_into` 位或，不再回扫倒排表。代价主要在叶子的 seek 上，所以「读几次倒排」由孩子在树中的位置与严格模式决定。

- **以为 And 的孩子顺序无关，实际 seek 次数高度依赖顺序。** `AndBlueprint::sort` 用 `AndFlow::sort` 把低代价孩子排前，还会为 extra strictness 重排。换顺序不改结果集合，但会显著改执行时间。

- **以为 Not 就是「取反」，实际是「正项减负项」且正项默认是全集。** `NotItem` 第一个孩子是正项、其余是负项；只有负项时 `addNegativeItem` 会先插一个 `TrueItem`。C++ 侧对应 `AndNotBlueprint`，在候选上做排除而非全局取反。

- **以为 WeakAnd 的 targetHits 就是全局返回数，实际按内容节点份额折算。** `resolveTargetHits` 优先用显式 `targetHits`，其次是 `context.contentShareOf(totalTargetHits)`，最后才是默认 100。分布式查询里每个节点的目标是按份额算出来的。

- **以为 WeakAnd 会重排孩子，实际 `sort` 是空实现。** 注释写「顺序必须和 `_weights` 保持一致」——权重与孩子按下标对齐，重排会让权重错配。这是 WeakAnd 与 And/Or 在优化上的一个硬区别。

- **以为 `optimize_self` 会合并所有同型节点，实际 WeakAnd 不参与。** `WeakAndItem extends NonReducibleCompositeItem`，And/Or 的拍平逻辑不会碰它。拍平只发生在 `AndBlueprint`/`OrBlueprint` 的 FIRST pass。

- **以为树的求值是自顶向下分发，实际是自底向上汇总。** 叶子先出命中集，父节点再合并。Blueprint 的 `combine`（min / sat_sum）也是自底向上算估计——根拿不到孩子结果就无法决定排序与提前停策略。

- **以为 `getItemType()` 决定语义，实际它只是序列化/分派标签。** 真正的合并语义在 C++ 侧 `AndBlueprint::combine`/`createIntermediateSearch` 与迭代器 `AndSearch::doSeek`。Java 侧的 `ItemType.AND` 只是让 visitor 知道该建哪种蓝图。

## 源码落点

| 落点 | 文件 | 作用 |
|---|---|---|
| 树的骨架与防环 | `container-search/src/main/java/com/yahoo/prelude/query/Item.java` / `CompositeItem.java` | `subitems`、`adding`、`ensureNotInSubtree` |
| 与 / 或 / 非节点 | `container-search/src/main/java/com/yahoo/prelude/query/AndItem.java` / `OrItem.java` / `NotItem.java` | `toProtobuf`、`addNegativeItem`、`getPositiveItem` |
| 弱与节点 | `container-search/src/main/java/com/yahoo/prelude/query/WeakAndItem.java` | `targetHits`、`resolveTargetHits` |
| 反序列化与 visitor | `searchcore/src/vespa/searchcore/proton/matching/query.cpp` | `buildTree`、`make_blueprint` |
| 蓝图构建 | `searchcore/src/vespa/searchcore/proton/matching/blueprintbuilder.cpp` | `BlueprintBuilderVisitor::visit`、`buildWeakAnd` |
| 合并语义 | `searchlib/src/vespa/searchlib/queryeval/intermediate_blueprints.cpp` | `combine`、`sort`、`createIntermediateSearch` |
| 迭代器求值 | `searchlib/src/vespa/searchlib/queryeval/andsearch.cpp` / `andsearchstrict.h` | `AndSearch::create`、`doSeek`、`advance` |

## 参考

- [Vespa 文档：查询语言中的布尔与弱与操作符](https://docs.vespa.ai/en/query-language.html)
- [Vespa 文档：weakAnd 与 targetHits](https://docs.vespa.ai/en/using-wand-with-vespa.html)
- [Vespa 源码：intermediate_blueprints.cpp](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/queryeval/intermediate_blueprints.cpp)

## 与主核 / AI 的关系

查询项树是 f35 的 `Query.model.queryTree` 里那棵树，也是 f38 RankProfile 排序前的召回阶段：叶子决定「哪些文档可能被召回」，连接符决定「怎么合并这些召回」，WeakAnd 的权重与 n 决定「按什么标准保留候选」。在 AI 检索与 RAG 场景里，用户查询往往同时包含关键词叶子、向量近邻叶子与过滤条件——它们被 And/Or/WeakAnd 组织成树，树形直接决定召回集合大小与倒排访问次数。理解「同一批叶子换连接符结果就变」，才能在召回不足时判断该调树形（改连接符、调 n）还是调叶子（换词、换向量），而不是盲目改配置。

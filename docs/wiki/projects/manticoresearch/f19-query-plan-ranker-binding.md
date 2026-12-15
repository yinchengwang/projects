---
project: manticoresearch
feature: query-plan-ranker-binding
title: 查询计划与 ranker 的绑定：XQNode_t 树、ISphQword/ISphRanker 分工与 BSON explain
page_type: feature
schema_version: 2
refs:
  - path: src/sphinxquery/sphinxquery.h
    symbols: [XQNode_t, XQKeyword_t, XQLimitSpec_t, XQOperator_e, SPH_QUERY_AND, SPH_QUERY_PHRASE]
  - path: src/sphinxquery/xqparser.cpp
    symbols: [sphParseExtendedQuery, XQParser_t]
  - path: src/sphinxsearch.h
    symbols: [ISphQword, ISphQwordSetup, ISphRanker, sphCreateRanker, QwordScan_c]
  - path: src/sphinxsearch.cpp
    symbols: [ExtNode_i, ExtRanker_c, RankerSettings_t, sphCreateRanker, Estimate]
  - path: src/sphinxsearch.cpp
    symbols: [BuildPlanBson, CreateKeywordBson, sphExplainQuery, QueryProfile_c, BuildResult]
  - path: src/sphinxsearch.cpp
    symbols: [RenderKeywordNode, RenderPlainBsonPlan, RenderBsonPlan, sphXQNodeToStr]
---

# 查询计划与 ranker 的绑定：XQNode_t 树、ISphQword/ISphRanker 分工与 BSON explain

## 先讲个场景

用户写一条 `SELECT * FROM t WHERE MATCH('hello world @title_database')`，引擎要在一张索引上给出按相关性排序的结果。这条字符串背后发生了三件彼此独立又顺序依赖的事：**先把查询文本解析成一棵 `XQNode_t` 树（词节点与 AND/OR/PHRASE 等操作符节点），节点上挂着字段/zone 限制；再为这棵树选一个 ranker（`sphCreateRanker` 按 `m_eRanker` 分派到 `ExtRanker_State_T` / `ExtRanker_WeightSum_c` / `ExtRanker_None` 等具体类），ranker 内部把每个词节点变成一个 `ISphQword` 去倒排里召回命中；最后把这些节点渲染成 BSON 计划，让 `explain` 能逐节点看到「这一步是什么、带哪些选项、限制在哪些字段」。** 理解这三段的分界，才能解释「为什么复杂查询能递归求值」「为什么召回与排序是两个对象」「为什么 explain 能定位慢查询」。先立一个源码事实：**每条查询实际上有三棵树——解析树（原始解析产物）、变换树（含星号扩展与形态变化）、求值树（ranker 内部带关键词缓存与优化）——源码注释明确写着 `tXQ.m_pRoot` 是变换树、`m_pRoot` 是求值树；BSON plan 渲染的是变换树。**

## 一句话职责

`sphParseExtendedQuery` 把查询文本解析成 `XQNode_t` 树并打上 `XQLimitSpec_t` 限制；`sphCreateRanker` 按查询的 ranking 模式选一个 `ISphRanker` 实现类，`ExtNode_i::Create` 把树的每个词节点编译成 `ISphQword` 负责召回、ranker 负责把命中流转成打分；`BuildPlanBson` 递归地把节点树渲染成带 `type`/`options`/`children` 的 BSON 计划，`RenderKeywordNode` 展开每个关键词的 querypos/boost/标志。

## 机制是什么

### 三段流水线：解析 → 绑定 ranker → 渲染计划

查询入口拿到 SphinxQL/JSON 里的 `MATCH(...)` 字符串，交给 `sphParseExtendedQuery`（`src/sphinxquery/xqparser.cpp`）解析成 `XQQuery_t`，其 `m_pRoot` 是根节点。此后引擎做两件事：一是调 `sphCreateRanker` 为这棵树选 ranker 并建求值树；二是若 profile 请求了 plan（`QueryProfile_c::BuildResult` 的 `m_eNeedPlan` 不是 `ENONE`），调 `::BuildPlanBson` 把树写成 BSON。这两件事用同一棵树、但目的不同：ranker 消费它做召回与打分，plan 渲染器消费它做可解释输出。**它们共享输入却不共享状态**——这也是 explain 不改变查询结果的原因。

### 查询树是双形态节点

`XQNode_t` 有两种形态，由 `m_dWords`（词列表）与 `m_dChildren`（子节点列表）是否为空区分：词节点持有若干 `XQKeyword_t`，操作符节点持有子节点。`XQLimitSpec_t m_dSpec` 挂在每个节点上，记录字段掩码、zone 列表与 `m_bZoneSpan`；`m_iOpArg` 存操作符参数（proximity 距离、quorum 计数），`m_iAtomPos` 存词位置覆盖。节点有 `m_iMagicHash` 与 `m_iFuzzyHash` 两个缓存哈希——词与子节点都是私有的、只能通过 `WithWord` / `WithChildren` 等会 `Rehash()` 的接口改，**保证哈希永不过期**，从而能复用相同子树。

<figure class="wiki-viz" data-viz="manticoresearch-plan-xqnode-tree" data-kind="tree-ops" data-title="XQNode_t 查询树：AND/OR/PHRASE 节点的双形态" data-steps="5"></figure>

### 召回与排序是两个对象

`ISphQword`（词查询器，`src/sphinxsearch.h`）代表一个词在索引上的召回器：它持有 `m_sWord` / `m_sDictWord` / `m_uWordID`、`m_iDocs` / `m_iHits`（词表统计）、`m_pSkipData`（跳表），并提供 `AdvanceTo` / `GetNextDoc` / `GetNextHit` / `SeekHitlist` 等游标接口。`ISphRanker`（`src/sphinxsearch.h`）代表排序器：提供 `GetMatches` / `GetMatchesBuffer` / `CountDocs` / `Reset` / `Estimate`。**分工是「qword 从倒排里吐命中、ranker 把命中流折叠成带分数的 match」**——ranker 内部用 `ExtNode_i` 树把多个 qword 组合（AND 求交、OR 求并、PHRASE 检查位置），最后按 ranking 模式算分。这个分工让召回策略（磁盘/RT/缓存）与打分策略（BM25/proximity/wordcount）可以独立替换。

### ranker 由 ranking 模式分派

`sphCreateRanker`（`src/sphinxsearch.cpp`）是一个大 `switch (tQuerySettings.m_eRanker)`：`SPH_RANK_PROXIMITY_BM25` 按是否有 payload、是否单词、是否有重复词分别造 `ExtRanker_State_T<RankerState_ProximityPayload_fn...>` / `ExtRanker_WeightSum_c<WITH_BM25>` / `ExtRanker_State_T<RankerState_Proximity_fn...>`；`SPH_RANK_BM25` 造 `ExtRanker_WeightSum_c<WITH_BM25>`；`SPH_RANK_NONE` 造 `ExtRanker_None_c`；`SPH_RANK_WORDCOUNT` / `SPH_RANK_MATCHANY` / `SPH_RANK_FIELDMASK` / `SPH_RANK_SPH04` 各造对应的 `ExtRanker_State_T<...>`。造 ranker 前还有两个前置决策：`QcacheFind` 看能否走查询缓存（命中就 `QcacheRanker`）、`bWindows` 看能否走窗口计数快路径（`m_eRanker==SPH_RANK_NONE` 且无 zone、无 zonelist）。**「选哪个 ranker」不是运行时逐命中判断，而是查询开始前的分派。**

### BSON plan 是树的可解释展开

`BuildPlanBson`（`src/sphinxsearch.cpp`）递归遍历 `XQNode_t`：对每个节点 `AddString(SZ_TYPE, sphXQNodeToStr(pNode))` 写入类型串（由 `sphXQNodeToStr` 把 `SPH_QUERY_*` 操作符转成名字），`XQNodeGetExtraBson` 写额外属性，`AddAccessSpecsBson` 写字段/zone 限制；若节点既有孩子又有词，打 `SZ_VIRTUALLY_PLAIN` 标志；叶子节点的词经 `CreateKeywordBson` 写成带 `SZ_WORD` / `SZ_QUERYPOS` / `SZ_BOOST` 等字段的对象，非叶子节点递归写 `SZ_CHILDREN`。`sphExplainQuery` 造一个 `bson::Root_c` 包住 `BuildPlanBson`，`QueryProfile_c::BuildResult` 把结果存进 `m_dPlan`。**plan 与 ranker 的分叉点就在这里：同一棵树，一条去打分、一条去渲染。**

## 数据结构长什么样

### XQNode_t：私有词与子节点 + 两个哈希

`XQNode_t` 把 `m_dWords`（`CSphVector<XQKeyword_t>`）与 `m_dChildren`（`CSphVector<XQNode_t*>`）私有化，只通过 `dWords()` / `dChildren()` 只读访问、通过 `WithWord` / `WithChildren` 等修改（内部 `Rehash()`）。`m_iMagicHash` 是「精确结构哈希」，`m_iFuzzyHash` 是「模糊哈希」（忽略某些差异）。`XQKeyword_t` 存一个词的 `m_sWord`、querypos、boost、`m_bExpanded` / `m_bMorphed` / `m_bRegex` 等标志。这个布局的用意是：**查询树可能被 `sphOptimizeBoolean` 重写、`sphMarkCommonSubtrees` 标记公共子树，哈希必须跟着结构变，所以把修改口收紧到会重算哈希的少数方法里。**

<figure class="wiki-viz" data-viz="manticoresearch-plan-qword-ranker" data-kind="graph-relate" data-title="ISphQword 与 ISphRanker 的协作关系" data-steps="5"></figure>

### ISphQword：召回器的字段与游标

`ISphQword`（`src/sphinxsearch.h`）的字段分三组：解析期设置的 `m_sWord` / `m_sDictWord` / `m_uWordID` / `m_iTermPos` / `m_iAtomPos` / `m_fBoost` / `m_bExpanded` / `m_bExcluded`；`QwordSetup` 设置的 `m_iDocs` / `m_iHits` / `m_bHasHitlist` / `m_pSkipData`；迭代期状态 `m_dQwordFields` / `m_uMatchHits` / `m_iHitlistPos`。虚方法 `GetNextDoc` / `GetNextHit` / `AdvanceTo` / `SeekHitlist` 定义召回协议，`CollectHitMask` / `Reset` 做辅助。`QwordScan_c` 是一个特殊实现——它不查倒排，而是顺序扫 RowID（用于 `MATCH_ALL` 之类场景）。**这些字段把「一个词在索引里的全部召回状态」封装在一个对象里，ranker 只通过虚接口消费它。**

### ISphRanker：排序器的最小接口

`ISphRanker`（继承 `ISphExtra`）只暴露 `GetMatches` / `GetMatchesBuffer` / `CountDocs` / `Reset` / `Estimate` 等少数方法。`ExtRanker_c` 是实现主体，持有 `m_dMatches[MAX_BLOCK_DOCS]` 匹配缓冲、`m_pRoot`（求值树根，`std::unique_ptr<QueryNode_i>`）、`m_pDocsRoot`（文档能力节点）、`m_pIndex` / `m_pCtx` 等。`RankerSettings_t` 是造 ranker 的配置：`m_bRowidLimits` / `m_bSkipQCache` / `m_bCollectHits` / `m_tBoundaries` / `m_bOrWindows` / `m_bAndWindows`。**接口很小、实现很多**——这正是「排序策略可替换」的结构前提。

### BSON plan 的字段层次

`BuildPlanBson` 写出的每个节点对象有：`SZ_TYPE`（节点类型串）、额外属性（`XQNodeGetExtraBson`）、访问限制（`AddAccessSpecsBson` 写字段掩码与 zone）、可选 `SZ_VIRTUALLY_PLAIN`、`SZ_CHILDREN`（子节点或词对象数组）。每个词对象由 `CreateKeywordBson` 写：`SZ_WORD`、`SZ_QUERYPOS`、`SZ_BOOST`、`SZ_EXCLUDED` / `SZ_EXPANDED` / `SZ_FIELD_START` / `SZ_FIELD_END` / `SZ_MORPHED` / `SZ_REGEX` 等布尔标志。`RenderPlainBsonPlan` 与 `RenderKeywordNode` 把这套 BSON 渲染成文本 explain，`RenderDotBsonPlan` / `RenderKeywordNodeDot` 渲染成 DOT 图。**plan 是一棵结构化对象，文本与 DOT 只是它的两种展示。**

### 操作符节点的参数：m_iOpArg 与 m_iAtomPos

操作符节点不只存孩子，`m_iOpArg` 记录操作符的参数——PHRASE / NEAR 的接近距离、QUORUM 的「至少命中几个词」阈值都放在这里；`m_iAtomPos` 是词位置的覆盖值，主要给扩展出来的词节点用（让扩展词沿用原词的位置）。`m_bVirtuallyPlain` 标记「既有孩子又有词」的特殊节点（扩展后的节点常见），`m_bNotWeighted` 标记「扩展出来但为空、不参与加权」的词节点，`m_bPercentOp` 标记百分比操作符。这些标志在 `BuildPlanBson` 里有对应输出：`SZ_VIRTUALLY_PLAIN` 直接写进 plan，`CreateKeywordBson` 把词的 boosted / morphed / expanded 状态写成布尔字段。**逻辑节点的每个标志都能在 plan 里找到投影，这正是 explain 可解释的基础。**

### XQQuery_t：整棵树的容器

`XQQuery_t` 除 `m_pRoot` 外还持有全查询共用的 `m_dZones`（zone 名字符串表）与几个布尔：`m_bNeedSZlist`（是否需要 zonespanlist）、`m_bSingleWord`（是否只有一个词）、`m_bEmpty`。`CloneXQQuery` 复制时 `m_dZones` 直接拷、`m_pRoot` 走 `Clone()`。把 zone 表放在查询级而不是节点级，是因为一个查询的所有 zone 限制共享同一份名字表、节点里只存下标——这与 f17 的 zone 机制一脉相承。**树的容器与树的节点分开，让「全查询状态」和「单节点状态」各归其位**：`XQQuery_t` 管共用表与标志，`XQNode_t` 管局部结构与哈希。

## 怎么实现的

### 第一步：解析成查询树

`sphParseExtendedQuery` 驱动 `XQParser_t` 把扩展查询语法的文本解析成 `XQQuery_t`。解析过程中词被收进词节点的 `m_dWords`，操作符（`AND` / `OR` / `PHRASE` / `NEAR` / `NOT` 等 `XQOperator_e` 值）生成带 `m_dChildren` 的内部节点；`@字段` 与 `ZONE:` 语法转成节点 `m_dSpec` 里的字段掩码与 zone 列表。`GetZoneIndex` 把 zone 名换成全查询共用的下标。节点构造后 `Rehash()` 算出 `m_iMagicHash` / `m_iFuzzyHash`。**解析产物是一棵带限制与哈希的树，还没有任何索引访问。**

### 第二步：树的变换与优化

解析树之后还有变换树：`sphOptimizeBoolean` 做布尔化简（消掉冗余 NOT、合并嵌套同操作符等），`sphMarkCommonSubtrees` 标记公共子树以便复用，`TransformPhraseBased` 处理短语。这些变换都靠 `XQNode_t` 的 `WithChildren` / `WithWords` 接口改结构并自动重算哈希。源码注释把这条链讲得很清楚：**三条树里 `tXQ.m_pRoot`（传给 ranker 的）是变换树**，它已经不是解析器刚吐出的原始形态，但仍是逻辑查询树，不是最终的求值树。

### 第三步：选 ranker

`sphCreateRanker` 先构造 `RankerSettings_t`：从查询上下文拷 `m_bSkipQCache`，按环境变量 `MANTICORE_WINDOW_OR` 与「磁盘 qword + rank=none + 无 zone + 无 zonelist」决定 `m_bOrWindows` / `m_bAndWindows`，按 `@rowid` 过滤决定 `m_bRowidLimits` 与边界。接着 `QcacheFind` 查缓存，命中走 `QcacheRanker` 直接返回。否则进入 `switch (m_eRanker)`，按模式与 Query 特征（单词、payload、重复词）造具体 `ExtRanker` 子类。**这一步的输出是一个 `std::unique_ptr<ISphRanker>`，已经绑定好了这条查询的排序策略。**

### 第四步：建求值树——从逻辑节点到 qword

具体 ranker 的构造函数（如 `ExtRanker_c`）调 `ExtNode_i::Create(tXQ.m_pRoot, tSetup, bUseBM25, pBounds)`，把逻辑查询树编译成求值树 `m_pRoot`。这一步里每个词节点变成一个 `ISphQword`（经 `ISphQwordSetup 的 QwordSpawn` 从索引创建具体 qword），每个操作符变成一个 `ExtNode_i` 组合节点（AND 节点求交、OR 节点求并、PHRASE 节点查位置）。`m_pDocsRoot = m_pRoot->GetDocsNode()` 取出「文档能力」视图，`SetCollectHits()` 打开命中收集。若开启窗口计数（`m_bOrWindows` / `m_bAndWindows`），会先造 `CreateWindowOrCountNode` / `CreateWindowAndCountNode`。**逻辑树与求值树节点一一对应但类型完全不同：前者是 `XQNode_t`，后者是 `QueryNode_i` / `ExtNode_i`。**

### 第五步：qword 召回与 ranker 打分的协作

执行时，`ISphRanker::Reset(tSetup)` 重置状态，然后 ranker 反复从求值树取下一批匹配。`ISphQword` 的游标（`AdvanceTo` 把词定位到某 RowID、`GetNextDoc` 取下一个文档、`GetNextHit` 取位置、`SeekHitlist` 跳命中位置）负责从倒排里吐命中；`ExtNode_i` 组合节点把多个 qword 的命中流做与/或/短语判定；ranker 用 `RankerState_*_fn` 状态函子累加分数，把命中折成 `CSphMatch` 写进 `m_dMatches`。`ISphRanker 的 Estimate(iTotalDocs)` 提供代价估计（文档数、term 数、cost）供上层决策。**整个协作是「qword 只管召回、ExtNode 只管组合、ranker 只管打分」的三层分工。**

### 第六步：BSON plan 的递归构建

若 profile 请求 plan，`QueryProfile_c::BuildResult` 造 `bson::Root_c tPlan(m_dPlan)` 并调 `::BuildPlanBson(tPlan, pRoot, &tSchema, &dZones)`。`BuildPlanBson` 对每个节点：`AddString(SZ_TYPE, sphXQNodeToStr(pNode).cstr())`——`sphXQNodeToStr` 把 `pNode->GetOp()` 在 `SPH_QUERY_AND` 到 `SPH_QUERY_TOTAL` 之间的操作符转成类型名；`XQNodeGetExtraBson` 写 nodepos、quorum 等额外属性；`AddAccessSpecsBson` 写字段掩码与 zone 限制。若 `dChildren()` 与 `dWords()` 都非空，写 `SZ_VIRTUALLY_PLAIN=true`。叶子节点用 `StartMixedVec(SZ_CHILDREN)` 为每个 `XQKeyword_t` 建对象、`CreateKeywordBson` 写词属性；非叶子节点为每个孩子递归 `BuildPlanBson`。**plan 树与查询树同构，每个节点展开成带类型的 BSON 对象。**

### 第七步：plan 渲染成 explain 文本与 DOT

<figure class="wiki-viz" data-viz="manticoresearch-plan-bson-render-seq" data-kind="sequence-diagram" data-title="RenderKeywordNode 到 BSON plan 的输出"></figure>

`sphExplainQuery` 是计划入口：造 `CSphVector<BYTE> dPlan`、`bson::Root_c tPlan(dPlan)`、`BuildPlanBson(tPlan, pNode, pSchema, pZones)`，返回 BSON 字节。`RenderBsonPlan` 按 `bDot` 分派到 `RenderDotBsonPlan` 或 `RenderPlainBsonPlan`。`RenderPlainBsonPlan` 递归渲染：先 `RenderKeywordNode` 尝试把节点当词节点渲染（`KEYWORD(word, querypos=N, boost=..., excluded, expanded, ...)`），不是词节点就渲染 `SZ_TYPE` 加 `SZ_OPTIONS` 与字段/zone 限制，再递归 `SZ_CHILDREN`。`RenderKeywordNodeDot` / `RenderDotBsonNodePlan` 走 DOT 版本，输出 Graphviz 的 `shape=record` 节点。**explain 能定位慢查询，靠的是 plan 逐节点展开类型、选项与限制**——哪个节点是 `PHRASE`、带了哪些 op、限制在哪些字段，一目了然。

### 第八步：三条树的关系与边界

ranker 构造里的注释是关键：「1) parsed tree 2) transformed tree 3) evaluation tree」。`tXQ.m_pRoot` 是第 2 条（变换树），传给 ranker 与 plan 渲染器；`m_pRoot`（ranker 内部）是第 3 条（求值树）。BSON plan 渲染的是第 2 条，不是第 3 条——**explain 展示的是「引擎打算怎么执行」，不是「求值树内部每个缓存节点」**。这个边界很重要：plan 里看到的是逻辑节点与词，看不到 qword 的命中游标状态或 ExtNode 的缓存细节。理解这一点，才不会误以为 explain 能直接看到倒排层的每一步 I/O。

### 解析树的构造细节：词、操作符与位置

`sphParseExtendedQuery` 不是一次性把文本变成树，而是先产出「原始解析树」再交给后续 pass 变换。`XQParser_t` 在解析时把每个词的 `m_sWord`、`querypos`、`boost` 收进 `XQKeyword_t`，词的原子位置 `m_iAtomPos` 决定 PHRASE / NEAR 的相邻判定；操作符节点则按 `XQOperator_e` 分类——`SPH_QUERY_AND`、`SPH_QUERY_OR`、`SPH_QUERY_MAYBE`、`SPH_QUERY_NOT`、`SPH_QUERY_PHRASE`、`SPH_QUERY_QUORUM` 等，`dNames` 数组给每个操作符一个可读名字（plan 的 `sphXQNodeToStr` 正是用它）。`m_iOpArg` 在不同操作符下含义不同：PHRASE 是接近距离，QUORUM 是计数阈值，`m_bPercentOp` 为真时按百分比算（源码里 `floor(1.0/100.0 * m_iOpArg * iQwords + 0.5)`）。**一个节点字段在不同操作符下承担不同语义，是这套树紧凑但难读的根源**。

### 变换 pass 怎样改写这棵树

原始解析树要过几道变换才成为传给 ranker 的变换树：`sphOptimizeBoolean` 做布尔化简，`TransformPhraseBased` 处理短语相关转换，`sphMarkCommonSubtrees` 标记公共子树。这些 pass 都通过 `XQNode_t` 的 `WithChildren` / `WithWords` / `ResetChildren` 等接口改结构，每次修改都触发 `Rehash()` 重算 `m_iMagicHash` / `m_iFuzzyHash`。哈希的作用是让「结构相同的子树」能被识别为同一份——`sphMarkCommonSubtrees` 两遍重排后把公共子树移到合适位置，求值时可以只算一次。**变换树是「优化后的逻辑查询」，它仍然是 `XQNode_t` 树，只是结构与原始解析不同**；plan 渲染的正是这棵树，所以 explain 展示的是优化后的形态，而非用户原始写法。

### 字段与 zone 限制怎样挂到节点上

`XQLimitSpec_t` 是节点上的限制容器：字段掩码 `m_dFieldMask`（`FieldMask_t`）、最大字段位置 `m_iFieldMaxPos`、zone 下标列表 `m_dZones`、`m_bZoneSpan`。`SetFieldSpec` 设置字段掩码与 maxpos，`SetZoneSpec` 设置 zone 列表与 span 标志，`Hash` 把字段掩码、maxpos、zone 字节依次喂进 FNV。父节点的限制会通过 `XQNode_t::SetZoneSpec` 递归下发到子节点——`ZONE:(h1) aaa bbb` 才能同时约束两个词。这些限制在 plan 里由 `AddAccessSpecsBson` 写进节点对象，在求值树里则变成 qword 的字段掩码与 zone checker。**同一份限制在三处有不同表达**：树上是 `XQLimitSpec_t`、plan 上是 BSON 字段、求值树上是 qword 掩码与 `ISphZoneCheck`——这是「同一概念在不同层有不同实现」的又一例。

### sphCreateRanker 的前置决策细节

进入 `switch (m_eRanker)` 前，`sphCreateRanker` 做了四件影响后续的事。其一，`RankerSettings_t` 从查询上下文拷 `m_bSkipQCache`，决定要不要查缓存。其二，`bWindows` 需要同时满足「磁盘 qword、`m_eRanker==SPH_RANK_NONE`、无 zone、无 zonelist」四个条件，再叠加环境变量 `MANTICORE_WINDOW_OR`（默认开），决定 `m_bOrWindows` / `m_bAndWindows`——这是 rank=none 查询的窗口计数快路径。其三，`@rowid` 过滤存在时设 `m_bRowidLimits` 并 `GetRowIdFilter` 取边界，让需要立即填充文档的 ranker（如 payload 节点）知道范围。其四，`QcacheFind` 命中就直接 `QcacheRanker` 返回，连求值树都不建。**这些决策都基于查询级信息，不需要看任何命中数据**。

### ranker 子类的选择矩阵

`switch` 里每个 `SPH_RANK_*` 模式对应一到四个候选子类，选择依据是 payload 是否存在、是否单词、是否有重复词：`SPH_RANK_PROXIMITY_BM25` 在「有 payload」时用 `ExtRanker_State_T<RankerState_ProximityPayload_fn<true>, true>`，「单词」时用 `ExtRanker_WeightSum_c<WITH_BM25>`，「有重复词」时用带 `HANDLE_DUPES=true` 的 `ExtRanker_State_T`，否则用普通 proximity 状态；`SPH_RANK_BM25` 用 `ExtRanker_WeightSum_c<WITH_BM25>`；`SPH_RANK_NONE` 用 `ExtRanker_None_c`；`SPH_RANK_WORDCOUNT` / `MATCHANY` / `FIELDMASK` / `SPH04` 各用对应的 `ExtRanker_State_T<RankerState_*_fn, ...>`。expr 与 export 场景还有 `ExtRanker_Expr_T` / `ExtRanker_Export_T`（继承 `ExtRanker_State_T`）。**「选哪个类」是查询开始前的最后一次策略决策，之后热路径上只剩状态累加**。这也意味着新增一种 ranking 模式主要是加一个 `switch` 分支与一个状态函子，不必动 qword 与 ExtNode 层。

### 求值树里 ExtNode_i 的几种形态

`ExtNode_i::Create` 把逻辑树的每个词节点变成 term 求值节点、每个操作符变成组合节点，另有 hitless、window、count 等变体。`CreateTermNode` / `CreateHitlessNode` 分别处理普通词与无 hitlist 的词；窗口计数快路径走 `CreateWindowOrCountNode` / `CreateWindowAndCountNode`；`GetDocsNode()` 取出「只产出文档、不算分」的视图，让 count 类查询绕过打分。`m_pDocsRoot` 与 `SetCollectHits()` 决定是否收集命中（snippet 需要命中位置，纯计数不需要）。**求值树与逻辑树同构但节点类型完全不同**——前者是 `QueryNode_i` / `ExtNode_i` 体系，绑定了真实的 qword 游标与状态函子；后者是 `XQNode_t` 体系，只表达逻辑结构。这条分界是理解「为什么 explain 看不到游标细节」的关键。

### qword 的 spawn 与 setup 分工

`ISphQwordSetup` 提供 `QwordSpawn(const XQKeyword_t&)` / `QwordSetup(ISphQword*)` / `ScanSpawn(int)` 三个工厂方法，具体索引（磁盘、RT、分布式远端）各自实现，产出对应的 qword 子类。`ISphQword` 的字段分三阶段填充：`m_sWord` / `m_sDictWord` / `m_uWordID` 由查询解析器设置，`m_iDocs` / `m_iHits` / `m_pSkipData` 由 `QwordSetup` 从词表填入，`m_dQwordFields` / `m_iHitlistPos` 是迭代期状态。ranker 只通过虚接口（`AdvanceTo` / `GetNextDoc` / `GetNextHit` / `SeekHitlist`）消费 qword，不知道它背后是磁盘倒排、RT 内存段还是远端分片。**工厂接口把「词怎么查」封装在索引层，ranker 只认「吐命中的游标」**——这是召回策略能独立替换的结构前提。

### 打分状态函子怎样累加

`ExtRanker_State_T<STATE, USE_BM25>` 把具体打分逻辑放进 `RankerState_*_fn` 模板参数：`RankerState_Proximity_fn<true,true>` 算 proximity + BM25 且处理重复词，`RankerState_Wordcount_fn` 只数字数，`RankerState_MatchAny_fn` 任意词命中即可，`RankerState_Fieldmask_fn` 产出字段掩码，`RankerState_ProximityBM25Exact_T<true>` 处理顶层精确匹配。每次从求值树取到一批匹配，ranker 用状态函子对每条命中累加（BM25 的 IDF、proximity 的距离衰减、字段权重等），写进 `m_dMatches` 缓冲。状态函子是编译期模板参数——**打分逻辑在编译期就特化进类里，运行期没有虚调用开销**。这与表达式 `ISphExpr` 的虚调用形成对照：表达式按节点类型动态分派，ranker 按查询模式静态特化。

### BSON 构建的两条入口与快照语义

`sphExplainQuery` 与 `QueryProfile_c::BuildResult` 都调 `::BuildPlanBson`，但入口条件不同。`sphExplainQuery` 由 `sphExplainQuery` 类 SQL（`EXPLAIN`）直接调用，总是生成 plan；`BuildResult` 先看 `m_eNeedPlan`，`PLAN_FLAVOUR::ENONE` 时直接返回，否则重置 `m_dPlan` 再生成。**两条入口生成的是同一形态的 BSON**：`bson::Root_c` 包住 `BuildPlanBson` 的递归结果，`QueryProfile_c` 把它存进自己的 `m_dPlan` 字节向量。因为 plan 在变换树稳定之后才渲染，它是一份「快照」——后续 ranker 建求值树、qword 召回都不会改它。这条快照语义解释了为什么 explain 可以在不执行查询的情况下单独跑，也解释了为什么它看不到物理执行细节。

### 渲染层的文本与 DOT 双输出

`RenderBsonPlan` 按 `bDot` 分派：`bDot=true` 走 `RenderDotBsonPlan`，输出 Graphviz 的 `digraph`（每节点 `[shape=record,style=filled label="..."]`，边用节点编号连接）；否则走 `RenderPlainBsonPlan`，输出缩进文本。两者的词节点分别由 `RenderKeywordNodeDot` 与 `RenderKeywordNode` 处理，都是先检查 `SZ_WORD` 是否存在、存在就把词当叶子渲染（`KEYWORD(...)` 或 record label），否则渲染 `SZ_TYPE` + `SZ_OPTIONS` + 访问限制再递归。还有 `RenderBsonPlanBrief` / `RenderPlainBsonPlan` 的 brief 变体（不带 zone、不换行）用于日志。`RenderKeywordNode` 展开的字段相当丰富：`querypos`、`excluded`、`expanded`、`field_start`、`field_end`、`morphed`、`regex`，以及不等于 1.0 时才输出的 `boost`——**plan 能定位慢查询，正是靠这些逐词标志把「这个词是扩展来的、带 boost、限制在某字段」这类信息显式展开**。渲染层只读 BSON、不碰查询树或 ranker，它是纯粹的输出适配：同一份 plan 可以喂给文本 explain、DOT 可视化、JSON 输出三个下游，而三者的差异只在渲染层，不触及计划本身。

### 三条树各有一套身份标识

为了避免把三棵树混为一谈，可以看它们各自的「身份」是什么。逻辑树的节点靠 `m_iMagicHash` / `m_iFuzzyHash` 辨识结构相同性，公共子树标记与去重都基于此；求值树的节点靠指针身份与 `QueryNode_i` 的具体类型辨识，qword 靠自己的 `m_uWordID` 与 `m_iAtomPos` 对应到一个词；plan 的节点靠 BSON 对象里的 `SZ_TYPE` 字符串与 `SZ_CHILDREN` 层级辨识。三套标识互不通约：**逻辑树的哈希不会出现在求值树里，求值的 qword ID 也不会出现在 plan 里**。这正是「三段流水线彼此解耦」在数据结构层面的体现——每段只保留自己需要的身份信息，跨段靠位置与对应关系而非共享 ID。理解这一点，就不会在 explain 里去找 qword 的 wordID（找不到），也不会指望逻辑树的哈希能直接定位物理执行节点。

## 一次操作里数据怎么变

以 `MATCH('hello world @title_database')`（ranker=proximity_bm25）为例：

1. **解析**：`sphParseExtendedQuery` 产出 `XQQuery_t`，根节点 `m_pRoot` 是一个 AND 操作符节点，两个孩子是词节点 `hello`、`world`，`database` 词节点带 `m_dSpec` 的 title 字段限制；各节点算出哈希。
2. **变换**：`sphOptimizeBoolean` 化简布尔结构、`sphMarkCommonSubtrees` 标记可复用子树，得到变换树 `tXQ.m_pRoot`。
3. **选 ranker**：`sphCreateRanker` 看 `m_eRanker=SPH_RANK_PROXIMITY_BM25`、非单词、无 payload，造 `ExtRanker_State_T<RankerState_Proximity_fn<...>, true>`；`QcacheFind` 未命中，`bWindows` 为 false。
4. **建求值树**：`ExtNode_i::Create` 把每个词节点变成 `ISphQword`（`hello` / `world` / `database` 各一个 qword），AND 节点变成组合求值节点，`database` 的 qword 带 title 字段掩码。
5. **召回与打分**：qword 从倒排吐命中，AND 节点求交，ranker 用 proximity+BM25 状态函子算分，命中折成 `CSphMatch` 进 `m_dMatches`。
6. **渲染 plan**：`QueryProfile_c::BuildResult` 调 `BuildPlanBson`，把变换树写成 BSON——根节点 type=AND，孩子是三个词对象，`database` 带 `field_mask=title`；`RenderPlainBsonPlan` 展开成 explain 文本。

贯穿六步的不变量是：**变换树是共享输入，ranker 与 plan 各自消费、互不改对方状态**。变体也很清楚：缓存命中时 ranker 走 `QcacheRanker` 跳过建树；rank=none 且满足条件时走窗口计数快路径；DOT 模式把同一棵 plan 渲染成 Graphviz 而非文本。

再看一次「三个对象」在第六步之后各自持有什么，边界会更清晰。解析/变换树由 `XQQuery_t` 持有，是一棵 `XQNode_t` 逻辑树，带字段/zone 限制与哈希，可被 `sphOptimizeBoolean` 反复改写；求值树由 ranker 的 `m_pRoot` 持有，是一棵 `QueryNode_i` / `ExtNode_i` 树，节点里绑定了实际的 `ISphQword` 游标与命中收集状态，一旦建成不再改结构；BSON plan 由 `QueryProfile_c 的 m_dPlan` 持有，是一串字节，表达的是变换树的展开。**三份数据互不引用对方的可变部分**：plan 不引用求值树的 qword，求值树不引用 plan 的 BSON 节点，`XQNode_t` 的 `Rehash()` 改写也不会波及已生成的 plan（plan 是改完之后才渲染的快照）。这条「快照式 explain」的纪律解释了为什么 explain 开销与查询执行解耦——可以在不跑查询的情况下只生成 plan，也可以在跑查询时按需生成。

把换 ranker 的情形单独看一遍也很重要。`sphCreateRanker` 的 `switch` 根据 `m_eRanker`、单词数、payload、重复词等条件选具体类——`SPH_RANK_PROXIMITY_BM25` 可能落到 `ExtRanker_State_T<RankerState_ProximityPayload_fn<true>, true>`、`ExtRanker_WeightSum_c<WITH_BM25>` 或另外两个 `ExtRanker_State_T<RankerState_Proximity_fn<...>>` 分支；`SPH_RANK_NONE` 落到 `ExtRanker_None_c`。**这些选择都发生在建求值树之前，逐命中的打分路径上没有任何 ranker 模式判断**。这也意味着 tune ranking 模式（改 `m_eRanker`）改变的是「造哪个 ranker 对象」，而不是「给现有 ranker 加一个 if 分支」——这是「查询前分派」与「逐命中判断」两条路线的本质区别。

把三段流水线并排看会更清楚：解析段是「文本 → XQParser_t → XQQuery_t 变换树（带限制与哈希）」；绑定段是「变换树 → sphCreateRanker 选类 → ExtNode_i::Create → 求值树（qword + 组合节点 + ranker 状态函子）」；渲染段是「变换树 → BuildPlanBson → BSON plan → 文本/DOT explain」。三段的分叉点都在变换树：**同一棵树既是打分输入又是 explain 输入，但 explain 不碰求值树、不影响结果**。这正是「可解释执行计划」在系统里的位置——它是树的旁支渲染，不是打分路径的旁路输出。

## 关键取舍

**双形态节点 + 私有化 + 哈希 vs 裸结构。** `XQNode_t` 把词与子节点私有化、修改统一走会 `Rehash()` 的接口，代价是每次改结构要重算哈希；收益是公共子树标记与去重能安全引用哈希，不怕结构悄悄变质。

**qword/ranker 分离 vs 单体搜索器。** 召回器 `ISphQword` 与排序器 `ISphRanker` 分成两个对象，代价是多一层虚接口与组合树；收益是召回策略（磁盘/RT/缓存/scan）与打分策略（BM25/proximity/none）可独立组合，新增 ranking 模式不必改召回代码。

**查询前分派 ranker vs 逐命中判断。** `sphCreateRanker` 在查询开始前 `switch` 定下具体类，代价是分支代码多、每种模式一个子类；收益是热路径上没有模式判断，逐命中只做状态函子累加。

**BSON 中间表示 vs 直接渲染文本。** plan 先构造成 BSON 再渲染成文本/DOT，代价是多一层对象构建；收益是文本与 DOT 共用同一棵树，且 BSON 可被程序解析（`explain json`），展示层只是渲染差异。

**渲染变换树而非求值树。** explain 展示逻辑节点而非内部求值节点，代价是看不到 qword 游标/缓存细节；收益是 plan 稳定、可读、与查询语法对应，且不泄露执行层优化的实现细节。

## 边界与常见误解

- **以为 explain 展示的是求值树，其实 `BuildPlanBson` 渲染的是变换树 `tXQ.m_pRoot`**：看不到 qword 游标与 ExtNode 缓存状态。
- **以为查询树是单一节点类型，其实 `XQNode_t` 有词节点（持 `m_dWords`）与操作符节点（持 `m_dChildren`）双形态**。
- **以为节点的词/子节点能随便改，其实它们私有，改必须走 `WithWord` / `WithChildren` 等会 `Rehash()` 的接口**：否则哈希会过期。
- **以为召回和排序是一个对象，其实 `ISphQword` 负责吐命中、`ISphRanker` 负责折叠命中打分**，中间由 `ExtNode_i` 组合。
- **以为 ranking 模式在打分时判断，其实 `sphCreateRanker` 在查询开始前就 `switch` 定下具体 ranker 类**。
- **以为 plam 只有文本一种形态，其实先构 BSON 再渲染成文本 `RenderPlainBsonPlan` 或 DOT `RenderDotBsonPlan`**。
- **以为 `QwordScan_c` 也查倒排，其实它是顺序扫 RowID 的特殊 qword**（用于无索引召回场景）。
- **以为 `ZONESPAN` 之类限制不在 plan 里，其实 `AddAccessSpecsBson` 会把字段掩码与 zone 限制写进节点**。
- **以为 `VIRTUALLY_PLAIN` 是笔误，其实它是「节点既有孩子又有词」时的真实标志位**。
- **以为 plan 会改变查询结果，其实它是变换树的旁支渲染，`BuildResult` 只写 `m_dPlan`、不碰 ranker 状态**。
- **以为 explain 能看到 qword 的 I/O 细节，其实 plan 只到逻辑节点与词这一层，物理游标状态不在 plan 里**。
- **以为改 ranking 模式是给打分循环加分支，其实 `sphCreateRanker` 在查询前就按 `m_eRanker` 造好不同的 ranker 子类**。
- **以为 plan 与查询树实时联动，其实 `BuildResult` 生成的是变换树改写完成后的快照，后续 `Rehash()` 不影响已生成的 plan**。

## 源码落点

查询树结构在 `src/sphinxquery/sphinxquery.h`：`XQNode_t`（`m_dWords` / `m_dChildren` / `m_iMagicHash` / `m_iFuzzyHash` / `m_dSpec` / `m_iOpArg`）、`XQKeyword_t`、`XQLimitSpec_t`、`XQOperator_e` 与 `SPH_QUERY_AND` / `SPH_QUERY_PHRASE`。解析在 `src/sphinxquery/xqparser.cpp` 的 `sphParseExtendedQuery` / `XQParser_t`。召回与排序接口在 `src/sphinxsearch.h`：`ISphQword`（游标协议）、`ISphQwordSetup`、`ISphRanker`、`sphCreateRanker` 声明、`QwordScan_c`。ranker 与求值树在 `src/sphinxsearch.cpp`：`ExtNode_i::Create`、`ExtRanker_c`、`RankerSettings_t`、`sphCreateRanker` 的 `switch`、`ISphRanker 的 Estimate`。计划渲染在 `src/sphinxsearch.cpp`：`BuildPlanBson` / `CreateKeywordBson` / `sphExplainQuery` / `QueryProfile_c::BuildResult` / `sphXQNodeToStr` / `RenderKeywordNode` / `RenderPlainBsonPlan` / `RenderBsonPlan` / `RenderDotBsonPlan`。三条树的注释在 `ExtRanker_c` 构造函数里。

## 参考

- [Manticore 官方手册：查询优化与 explain](https://manual.manticoresearch.com/Searching/Query_optimization)
- [Manticore 官方手册：ranker 与排名模式](https://manual.manticoresearch.com/Searching/Ranking)
- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)

## 与主核 / AI 的关系

这一页对应「把一次请求编译成可执行的算子树，并让执行与可解释性共享同一份计划」这个通用模式：Manticore 的变换树既是 ranker 的输入，也是 explain 的输入——**同一份计划，一条路去执行，一条路去渲染**。这与编译器的 IR（中间表示）思想一致：IR 既喂给后端生成代码，也喂给调试器输出可读形式。对 agent 系统来说，这很像「把用户请求解析成工具调用 DAG，既拿去执行，也拿去生成一段可审计的计划说明」：执行与解释共用同一棵树，能避免「说的和做的不一致」。要记住它的边界：**explain 渲染的是逻辑计划，不是物理执行细节**——它告诉你「打算怎么查」，不告诉你「每个倒排游标读了多少字节」。这与真正的物理 profile（`QueryProfile_c` 的分阶段耗时）是互补的两套信息。与主核 `engine/db/` 相比，后者把 plan 与执行绑定在 `query/exec_explain.c` / `exec_cost.c`，能输出代价与走哪个索引；Manticore 把 plan 独立成一份 BSON 树、由 ranker 另行分派，换取了「plan 与打分解耦、可 JSON 可 DOT」的灵活性，代价是要靠 `sphXQNodeToStr` 等一层转换才能把节点映射回可读语义。

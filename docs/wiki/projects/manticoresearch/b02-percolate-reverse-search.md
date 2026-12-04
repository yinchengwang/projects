---
project: manticoresearch
feature: percolate-reverse-search
title: percolate 的查询池与段级剪枝
page_type: feature
schema_version: 1
refs:
  - path: src/sphinxpq.h
    symbols: [PercolateIndex_i, PercolateMatchContext_t, PercolateQwordSetup_c, SegmentReject_t, StoredQueryDesc_t, PercolateQueryArgs_t]
  - path: src/sphinxpq.cpp
    symbols: [PercolateIndex_c, DoMatchDocuments, QueryGetTerms, QueryGetRejects, MatchingWork, EarlyReject]
---
## 一句话职责

普通检索是「给查询、找文档」，percolate 反过来是「给文档、找查询」；本页讲存储查询怎么被解析成可复用的树、匹配时怎么按查询并行，以及如何用一张词 ID 表加两个布隆过滤器在整段层面否掉绝大多数不可能是候选的查询。

## 机制是什么

**percolate 把索引的语义整个翻过来。** 一个 percolate 表里存的不是文档，而是**查询**：每行是一个待命中的查询（`StoredQuery_i` / `StoredQueryDesc_t`）。喂进来一篇文档时，系统返回「哪些存储查询命中了这篇文档」。这在工程上对应告警规则、订阅推送、风控规则这类场景。

**`PercolateIndex_i` 是 `RtIndex_i` 的子类**，`IsPQ()` 返回真。这意味着它复用了 RT 索引的全部存储结构（B01 页讲的五块紧凑向量），只是把「行」的含义从文档改成查询。它额外声明两个动作：`MatchDocuments( RtAccum_t*, PercolateMatchResult_t& )`（拿一批待查文档去撞查询池）与 `CreateQuery( PercolateQueryArgs_t&, CSphString& )`（把一个查询参数包编译成可执行的存储查询）。

**`PercolateQueryArgs_t` 是「怎么描述一个查询」的参数包**：可选的全文本串 `m_sQuery`、标签串 `m_sTags`、一组 `CSphFilterSettings` 过滤条件与对应的 `FilterTreeItem_t` 布尔树、`m_iQUID`（查询唯一 ID）、`m_bQL`（是否按 QL 语法解释）、`m_bReplace`。**注意过滤条件与全文本串是并列的两套条件，不是一个 AST 里的两个节点**——这决定了后续剪枝要分别处理「有词的查询」与「只有过滤的查询」。

**匹配的核心不是「逐查询跑一遍」，而是「先整段剪枝，再对幸存者并行」。** 剪枝的数据结构是 `SegmentReject_t`，它由 `SegmentGetRejects` 从一个段里扫出来，包含五个成员：`m_dTerms`（段里出现过的所有词的 FNV64 哈希，去重排序）、`m_dWilds`（段级布隆过滤器）、`m_dPerDocTerms`（每行一个哈希向量）、`m_dPerDocWilds`（每行一段布隆）、`m_iRows`（行数）。

**布隆过滤器的参数是写死的常量。** `PERCOLATE_BLOOM_WILD_COUNT = 32`（每段 32 个 `uint64_t` 字）、`BLOOM_HASHES_COUNT = 2`（两个哈希函数）、`BLOOM_NGRAM_0 = 2` 与 `BLOOM_NGRAM_1 = 4`（两种 n-gram 长度）、`PERCOLATE_BLOOM_SIZE = 32*2 = 64` 个 `uint64_t`。`BloomGenTraits_t` 与 `BloomCheckTraits_t` 是同一套 `BuildBloom` 的两种 trait——**生成时按位或，检查时按位与后比相等**，检查侧还带一个 `m_bSame` 短路标志，一旦某一位不满足就停止后续计算。

**剪枝的判据分三层，逐层放松。** `SegmentReject_t::Filter` 的第一层是「这个查询是不是只有纯词项」——复杂查询（OR/NOT 组合）立刻放行不剪；第二层是「段级词表 + 段级布隆」，用 `TermsReject`（二分查找式逐词匹配）与 `WildsReject`（逐字位与）判定；第三层是「行级词表 + 行级布隆」，只有当段级判不出结论时才逐行试。**三层意味着剪枝成本随「越难判定的查询」递增，而绝大多数查询在第一或第二层就被否掉。**

**「只有纯词项」这个标志是查询侧算出来的。** `DoQueryGetRejects` 递归遍历 `XQNode_t`：只要遇到非 `SPH_QUERY_AND`/`SPH_QUERY_ANDNOT` 的节点，就把 `bOnlyTerms` 置假；遇到 `SPH_QUERY_NOT` 直接不往下走；对 AND-NOT 只走第 0 个子节点（因为 NOT 子树里的词不构成必要条件）。**这段递归是整个剪枝正确性的地基：一旦标志判错，就会把本该命中的查询剪掉，结果是漏报而不是慢。**

## 怎么实现的

**第一步，段级剪枝数据一次性建好。** `SegmentGetRejects( pSeg, bBuildInfix, bUtf8, eHitless )` 用 `RtWordReader_c`（关键词词典格式，采样点 `PERCOLATE_WORDS_PER_CP = 128`）遍历段的词区。对每个词：`sphFNV64` 算出哈希塞进 `m_dTerms`；若 `bBuildInfix` 为真，用 `BLOOM_NGRAM_0` 与 `BLOOM_NGRAM_1` 各建一份布隆；若段行数大于 1（`bMultiDocs`），再用 `RtDocReader_c` 展开该词的文档串，把词哈希塞进对应行的 `m_dPerDocTerms[tRowID]`，并把同一份 n-gram 写进行级布隆。**收尾时 `m_dTerms.Uniq()` 与逐行 `Uniq()` 让后续二分查找成立。**

**第二步，查询侧的剪枝数据也一次性建好。** `DoQueryGetRejects` 遍历查询树的词：普通词走 `pDict->GetWordID`（若 `m_bMorphed` 已置位则走 `GetWordIDNonStemmed` 避免二次词干化），得到词 ID 非零就 `dRejectTerms.Add( sphFNV64( sTmp ) )`；带星号的通配词要先扫一遍找出最长连续非通配片段（`sInfix` 与 `iInfixLen`），再为两份布隆各建一次，并把该片段存进 `dSuffixes`。**注意这里同时保留了「词 ID」与「FNV64 哈希」两套标识：布隆用哈希，词表也用哈希**，而实际匹配时 `PercolateQwordSetup_c` 才用词 ID 去查段。

**第三步，两层判定的顺序被显式排序。** `SegmentReject_t::Filter` 里先算 `bTermsRejected`，并且有一条不显然的规则：如果 `bTermsRejected` 为真而通配侧判不出结论（`!m_dWilds.GetLength() || !pStored->m_dRejectWilds.GetLength()`），**直接返回真（拒绝）而不看通配侧**——因为一个 AND 查询只要有一个必要词不在段里，就必然不命中，通配条件再宽松也救不回来。反方向不成立，所以通配失败但词表通过时还要继续查行级。

**第四步，行级判定是两个 for 循环。** 词侧：遍历 `m_dPerDocTerms` 的每一行，任一行能通过 `TermsReject` 就 `break`，否则计数；全部行都不通过才认定拒绝。通配侧：外层循环 `for ( int i=0; i<m_iRows && iRowsPassed==0; i++ )`，内层对 `pStored->m_dSuffixes` 逐个 `BuildBloom` 重算 n-gram 再 `IterateNext()`，一旦某个后缀不通过就 `break` 内层。**这里的开销是「行数 × 后缀数 × n-gram 数」，所以只在段级判不出结论时才走。**

**第五步，剪枝之后是并行匹配。** `PercolateIndex_c::DoMatchDocuments` 的做法值得逐句看：先 `SegmentGetRejects` 拿整段剪枝数据（`bBuildInfix` 由「最小中缀长度 > 0 或最小前缀长度 > 0」决定），再 `GetStored()` 拿查询快照数组 `dStored`，`iJobs = dStored.GetLength()`；查询数为 0 直接返回。然后构造 `ClonableCtx_T<PqMatchContextRef_t, PqMatchContextClone_t, Threads::ECONTEXT::UNORDERED> dCtx`，用 `Dispatcher::Make` 建分发器，`dCtx.LimitConcurrency( pDispatcher->GetConcurrency() )` 限制并发，最后 `Coro::ExecuteN( dCtx.Concurrency( iJobs ), ... )` 起协程。**每个协程先 `MakeSource()`、`FetchTask( iJob )`，然后在一个 `while(true)` 里 `MatchingWork( dStored[iJob], *tCtx.m_pMatchCtx )`，每轮结束 `ThrottleAndKeepCrashQuery()` 让出并保活崩溃现场。**

**第六步，栈深是被显式检查的。** `MatchingWork` 的三段式：若当前栈剩余够（`iMyStackSize >= iQueryStack`）直接调 `MatchingWorkAction`；否则若全局最大栈够就 `Threads::Coro::Continue( iQueryStack, ... )` 换到一个更大的协程栈上跑；再不够就报错「PQ requires %d bytes of stack (%d + %d), but only %d available」并把 `m_iQueriesFailed` 加一。**这是一个把「递归解析可能爆栈」变成「可诊断失败」的显式设计**，`StoredQuery_t::m_iStackRequired` 是在查询入库时就算好的（`CalcNecessaryStack`）。

**第七步，单查询的匹配体**（`MatchingWorkAction`）先做一次剪枝复查（`tMatchCtx.m_tReject.Filter( pStored, tMatchCtx.m_bUtf8 )`），然后 `FakeRL_t _ ( pSeg->m_tLock )` 加一个「设计上不需要真锁」的假读锁（注释明说 `that is s-t by design, don't need real lock`），再 `CreateFilters` 装过滤上下文。之后按 `m_bGetDocs` 与 `IsFullscan()` 两个正交维度选四条路径之一：`FullScanCollectingDocs`、`FullscanWithoutDocs`、`FtMatchingCollectingDocs`、`FtMatchingWithoutDocs`。命中就追加一个 `PercolateQueryDesc`（QUID + 可选查询文本/标签/过滤器 QL 文本）。

**第八步，结果合并是并发的。** 各协程的 `PercolateMatchContext_t*` 被收集成 `CSphVector`，交给 `PercolateMergeResults` 统一合并计数、去重与诊断信息（`Warner_c m_sMessages`），最后逐个 `SafeDelete`。**每个上下文各自持有一份独立的 `CSphQueryContext` 与 `PercolateQwordSetup_c`**，所以合并阶段不需要加锁。

## 关键取舍

**源码事实：** `src/sphinxpq.h` 里 `PercolateIndex_i : public RtIndex_i` 只新增两个纯虚函数 `MatchDocuments` 与 `CreateQuery`，并覆写 `IsPQ()` 返回真；`SegmentReject_t` 的成员是 `m_dTerms`/`m_dWilds`/`m_dPerDocTerms`/`m_dPerDocWilds`/`m_iRows`。`src/sphinxpq.cpp` 里 `PERCOLATE_BLOOM_SIZE = PERCOLATE_BLOOM_WILD_COUNT * BLOOM_HASHES_COUNT`、`PERCOLATE_WORDS_PER_CP = 128`；`DoQueryGetRejects` 的递归里 `bool bOnlyTerms` 遇到非 AND/ANDNOT 就置假，`SPH_QUERY_ANDNOT` 只递归 `iCount=1`；`SegmentReject_t::Filter` 的第一句是 `if ( !pStored->m_bOnlyTerms ) return false;`；`MatchingWork` 里对栈的三段判据写在同一个函数内。`src/sphinxrt.h` 里 `PERCOLATE_BLOOM_WILD_COUNT = 32`、`BLOOM_HASHES_COUNT = 2`、`BLOOM_NGRAM_0 = 2`、`BLOOM_NGRAM_1 = 4`；`BloomCheckTraits_t` 的 `IterateNext()` 返回 `m_bSame`。

**架构推论：** 「复用 RT 段存查询」让 percolate 免费拿到全部存储能力（更新、删除、合并、binlog 恢复），**代价是「查询」与「文档」共享同一套行式布局，查询特有的结构（过滤器树、QUID、标签）只能塞进属性区**，序列化时得自己造 `SaveStoredQuery`/`LoadStoredQuery` 一对函数（源码里还留着 `LoadStoredQueryV6`，说明这套格式已经演进过）。

**架构推论：** 「`bOnlyTerms` 判错就漏报」意味着这条剪枝是**正确性敏感**而不是性能敏感的。它只对 AND/ANDNOT 组合的纯词项查询生效，其它一律放行——这个保守选择是对的，因为漏报在 percolate 场景（告警、风控）是不可接受的，而多跑几条查询只是慢。

**架构推论：** 「三层判定」把成本压到「绝大多数查询在第一层就走」：段级词表二分是 O(log n)，段级布隆是 O(1) 位操作，行级才是有循环的。**但第三层的内层循环会重算 n-gram 布隆**（`BuildBloom` 对每个后缀都跑一遍），这是明确的重复计算，换来的是不用为每个查询缓存布隆展开结果——一处「省内存换 CPU」的取舍。

**架构推论：** 「并行粒度是查询数」让并发度天然随查询池大小伸缩，`LimitConcurrency` 只是封顶；但**如果查询池很小而文档很多，这套并行就完全用不上**——`MatchDocuments` 一次只处理一个段，段内的文档是顺序喂的。

**架构推论：** 「显式栈深检查 + 换栈重试」把「复杂查询可能爆栈」从崩溃变成一条可读错误。这是把 C++ 递归的风险工程化的范例：**先算需要多少，再判当前够不够，最后选一条能跑的路**。

**而有一处主核明显更强：「反向检索的剪枝效果可度量」。** 主核 `engine/db/src/modalities/ft/ft_index.c` 与 `ft_scan.c` 把索引扫描的页级 effort 暴露给 `query/exec_explain.c`；Manticore 的 `PercolateMatchResult_t` 只统计 `m_iQueriesMatched`、`m_iQueriesFailed`、`m_iEarlyOutQueries`、`m_iOnlyTerms`、`m_tmTotal` 与逐查询微秒数，**它能告诉你「剪掉了多少」，但答不出「为什么这条查询没被剪掉」**——没有一处记录是词表命中、布隆命中还是行级才通过。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/sphinxpq.h` | `PercolateIndex_i` | percolate 索引抽象，`RtIndex_i` 子类 |
| `src/sphinxpq.h` | `SegmentReject_t` | 段级 + 行级剪枝数据 |
| `src/sphinxpq.h` | `StoredQueryDesc_t` | 一个存储查询的描述 |
| `src/sphinxpq.h` | `PercolateQueryArgs_t` | 查询入库的参数包 |
| `src/sphinxpq.h` | `PercolateMatchContext_t` | 单个协程的匹配上下文 |
| `src/sphinxpq.h` | `PercolateQwordSetup_c` | 复用的查询词装配器 |
| `src/sphinxpq.cpp` | `PercolateIndex_c` | percolate 实现类 |
| `src/sphinxpq.cpp` | `DoMatchDocuments` | 段级剪枝 + 按查询并行 |
| `src/sphinxpq.cpp` | `QueryGetTerms` | 查询树 → 词 ID 表 |
| `src/sphinxpq.cpp` | `QueryGetRejects` | 查询树 → 哈希词表 + 布隆 + 后缀 |
| `src/sphinxpq.cpp` | `MatchingWork` | 栈深检查与分派 |
| `src/sphinxpq.cpp` | `EarlyReject` | 单个查询的快速否掉 |
| `src/sphinxrt.h` | `BuildBloom` | 两种 n-gram 布隆生成/检查（trait 化） |
| `src/sphinxrt.h` | `PERCOLATE_BLOOM_WILD_COUNT` | 32，每份布隆的字数 |

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)
- [Manticore 官方文档：Percolate 查询](https://manual.manticoresearch.com/Searching/Percolate_query)
- [Manticore 官方文档：CALL PQ 语句](https://manual.manticoresearch.com/Searching/Percolate_query#CALL-PQ)
- [布隆过滤器原始论文（Bloom, 1970）](https://dl.acm.org/doi/10.1145/362686.362692)

## 与主核 / AI 的关系

percolate 的「查询池 + 整段剪枝」在主核（`engine/db/`）里没有直接对应物，但它的两个子机制与主核的同名能力构成有趣对照。

**其一，倒排的复用方式。** Manticore 的 percolate 直接复用 `RtSegment_t` 五块向量，把「查询」当「文档」存；主核的全文模态（`modalities/ft/ft_index.c`、`ft_segment.c`）把索引与行存储分层，任何模态都能挂接。**前者靠类型继承复用，后者靠 access method 接口复用**。

**其二，集合成员判定。** percolate 用「FNV64 哈希数组 + 二分」判「这个必要词在段里吗」，用布隆判「这个 n-gram 片段可能出现吗」；主核的 `index/btree_search.c` 用 B 树做精确成员判定，`modalities/ft/ft_index_view.c` 用视图做可见性过滤。**前者的判定是概率性 + 精确性的组合，后者是纯精确的**。

**其三，并行粒度。** percolate 按查询数起协程，每个协程独立持有一份 `CSphQueryContext`；主核的 `query/exec.c` 按算子流水线并行，`query/exec_batch.c` 做批处理。**前者是「任务并行」，后者是「数据/流水线并行」**。

**其四，栈安全。** percolate 显式算 `m_iStackRequired` 并在不够时换栈；主核的 `query/parser.c` 与 `parser_stmt.c` 是手写递归下降，靠 `query/lexer.c` 的深度计数兜底。**两者都在与递归的风险作斗争，手法不同**。

**其五，失败可见性。** percolate 有 `m_iQueriesFailed` 与 `Warner_c` 收集诊断，主核有 `common/error.c` 的错误码与 `query/exec_explain.c` 的执行解释。**前者能给「哪条查询失败了」，后者能给「这一步行了几页」**。

**而有一处主核明显更强：「结构化的执行上下文可查询」。** 主核的 `query/exec_internal.h` 让每个算子暴露输入输出与代价，`exec_explain.c` 把它渲染成可读计划；percolate 的 `PercolateMatchResult_t` 只有计数与耗时，**要定位「为什么这条查询没被剪枝」必须加日志重跑**，这正是 agent 在调试长链路任务时最缺的那种内省能力。

**对 agent 工程的 5 条启示：**

1. **反向索引值得为高频场景专门建一份。** 与其每次遍历全部规则，不如把规则拆成「必要条件集合」预先索引；`m_dTerms` 就是一份「必要条件倒排」。
2. **剪枝必须保守到不会漏。** `bOnlyTerms` 只在确定的情况下放行剪枝，其它一律不剪。agent 的缓存与短路逻辑也该有同样的「不确定就走全路径」原则。
3. **分层成本：便宜的先跑。** 位操作 → 二分 → 循环，这个顺序让平均成本接近最便宜那层。agent 的前置校验也该按代价排序。
4. **概率结构要标清「哪一侧会错」。** 布隆只会假阳性不会假阴性，所以「布隆不过 → 一定不在」是安全方向；把这条方向写进代码注释与文档，能避免后人把判据用反。
5. **把资源上限做成可诊断错误。** percolate 的「栈不够」不是崩溃而是带数字的错误消息；agent 的每一步都该在超限时报告「需要多少、现有多少」，而不是静默降级。

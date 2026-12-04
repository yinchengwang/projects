---
project: manticoresearch
feature: query-tree-and-protocol
title: 查询树、布尔重写与两种协议入口
page_type: feature
schema_version: 1
refs:
  - path: src/sphinxquery/sphinxquery.h
    symbols: [XQKeyword_t, XQOperator_e, XQNode_t, QueryParser_i, sphOptimizeBoolean, sphMarkCommonSubtrees, TransformPhraseBased]
  - path: src/sphinxquery/xqparser.cpp
    symbols: [XQParser_t, sphParseExtendedQuery]
  - path: src/sphinxquery/transformation.cpp
    symbols: [sphOptimizeBoolean]
  - path: src/sphinxql.y
    symbols: [SqlParser_c, TOK_IDENT, TOK_CONST_INT]
  - path: src/searchdsql.h
    symbols: [SqlNode_t, SqlStmt_e, STMT_SELECT, StrList_e]
  - path: src/searchdhttp.cpp
    symbols: [HttpRequestParser_c, HttpHandler_c, HttpBuildReply, EHTTP_STATUS]
---
## 一句话职责

从一句查询文本到一个可执行的算子树，中间隔着「解析成 XQ 树、按字段与 zone 打限制、再做布尔重写」三步；本页讲这三步各自做什么，以及 SphinxQL 与 HTTP 两条入口如何汇到同一处。

## 机制是什么

**XQ 树是 Manticore 的查询中间表示，节点只有两种形态。** `XQNode_t` 的注释写得很直白：「plain nodes are just an atom；non-plain nodes are a logical function over children nodes」。所以一个节点要么持一个 `CSphVector<XQKeyword_t> m_dWords`，要么持一个 `CSphVector<XQNode_t*> m_dChildren`，不会同时持有——`IsEmpty()` 里那句 `assert ( m_dWords.IsEmpty() || m_dChildren.IsEmpty() )` 就是这条不变式的运行时检查。

**操作符是 15 个值的枚举。** `XQOperator_e` 依次是 `SPH_QUERY_AND`、`OR`、`MAYBE`、`NOT`、`ANDNOT`、`BEFORE`、`PHRASE`、`PROXIMITY`、`QUORUM`、`NEAR`、`NOTNEAR`、`SENTENCE`、`PARAGRAPH`、`NULL`、`SCAN`，`SPH_QUERY_TOTAL` 收尾。配套还有一个 `XQOperatorNameSz` 的内联函数，用 `std::array<const char*, SPH_QUERY_TOTAL>` 给每个操作符一个人话名字。**`MAYBE` 是 Manticore 特有的一档：命中了加分、没命中也算通过**，这是「软条件」的表达方式。

**关键词携带的信息远不止文本。** `XQKeyword_t` 有 `m_sWord`、`m_iAtomPos`（词元在原子里的位置）、`m_iSkippedBefore`（因为混合字符而被跳过的位置数）、两个可变布尔 `m_bFieldStart` / `m_bFieldEnd`（必须出现在字段开头/结尾）、`m_fBoost`（IDF 的乘数）、以及四个 `mutable` 标志位 `m_bExpanded` / `m_bExcluded` / `m_bMorphed` / `m_bRegex` 与一个 `m_iBlendedGroup`。**`mutable` 在这四个标志上是刻意的：树的遍历常以 const 引用传入，但这些标志是「这一趟遍历算出来的」而不是「节点本身的属性」。**

**字段与 zone 的限制被单独抽成一个结构。** `XQLimitSpec_t` 有 `m_bFieldSpec`（是否已显式设过）、`m_dFieldMask`（`FieldMask_t` 位掩码）、`m_iFieldMaxPos`（字段内最大位置）、`m_dZones`（zone 索引向量）、`m_bZoneSpan`（是否要求命中落在同一个 span 里）。它有完整的「默认构造 = 全字段」逻辑（构造体里 `m_dFieldMask.SetAll()`）、拷贝构造、移动构造（用 `Swap` 实现）、赋值（拷贝交换惯用法）以及一个 `Hash()` 供缓存键使用。**这套「默认全集 + 显式收窄」的语义与 B01 页的段剪枝是同一形。**

**两个哈希是缓存的钥匙。** `XQNode_t` 有 `mutable uint64_t m_iMagicHash` 与 `mutable uint64_t m_iFuzzyHash`。注释解释后者：「a hash value is equal for proximity and phrase nodes with similar keywords」——**即模糊哈希把 PHRASE 与 PROXIMITY 视为同一族**。为了保证缓存不过期，节点提供了 `WithWord`/`WithWords`/`WithChild`/`WithChildren`/`WithChild` 一族「改完自动 `Rehash()`」的方法，以及一个 `AddDirtyWord` 给「刚出生、还没算过哈希」的节点用。`Rehash()` 的实现是「自己两个 hash 清零，然后递归通知父节点」。

**布尔重写的入口只有一个函数。** `sphOptimizeBoolean( XQNode_t** ppRoot, const ISphKeywordsStat* pKeywords )`，实现在 `transformation.cpp`，内部构造 `CSphTransformation qInfo( ppRoot, pKeywords )` 再 `qInfo.Transform()`。这套重写由一组 `transform_*.cpp` 文件分担：`transform_commonkeywords`、`transform_commonnot`、`transform_commonornot`、`transform_commonsubterm`、`transform_commoncompoundnot`、`transform_commonandnotfactor`、`transform_excessandnot`、`transform_andnotnotnot`、`transform_hungoperand`、`transform_phrase`。**从文件名就能读出这一族规则在做的事：把 `A OR B` 里两边共有的子项提出来、把 `NOT NOT NOT` 化简、把悬空操作数清掉。**

## 怎么实现的

**第一步，解析器是一个 bison 生成的类加一个包装函数。** `src/sphinxquery/xqparser.cpp` 里定义 `class XQParser_t : public XQParseHelper_c`，并把 `yyerror( XQParser_t*, const char* )` 与 `yyparse( XQParser_t* )` 声明成 friend——**bison 生成的 parser 直接把 `XQParser_t*` 当状态机上下文用**。对外的入口是两个重载的 `sphParseExtendedQuery( XQQuery_t&, const char* sQuery, const CSphQuery* pQuery, ... )`，一个带 `QueryExecutionSettings_t`，一个不带（内部转发）。`xqparser.h` 的注释还提醒「parsed tree might be NULL (eg. if query was empty)」，以及为什么参数这么多：「a) we do not always have an actual real index class, and b) might need to tweak stuff even we do」。

**第二步，`QueryParser_i` 是解析器的抽象层。** `ParseQuery` 是一个非虚的公共包装：它先按需对整串查询施加 `ISphFieldFilter`（注释说明「the plain one filters the whole query, the JSON one filters only text values, so field names in JSON keys stay intact」），再调纯虚的 `ParseQuery( ..., const QueryExecutionSettings_t&, ... )`。同层还有两个 `IsFullscan` 重载：`tQuery.m_sQuery.IsEmpty()` 或 `!tQuery.m_bWasFullText`。**「先过滤再加标记」这个顺序让 `m_bWasFullText` 能区分「本来就是空的」与「过滤后变成空的」。**

**第三步，解析结果是一个 `XQQuery_t` 而非裸树。** 它带 `m_sParseError` / `m_sParseWarning`（错误与警告分家）、`m_dZones`（这次查询里出现过的 zone 名）、`m_pRoot`、`m_bNeedSZlist`、`m_bSingleWord`、`m_bEmpty`、`m_bWasFullText`、`m_bNeedPhraseTransform`。**7 个标志位说明「解析成功」远不是终点**，下游要根据这些标志决定要不要做后处理。

**第四步，布尔重写发生在解析之后、执行之前。** `sphOptimizeBoolean` 全部逻辑都委托给 `CSphTransformation`。`transformation.cpp` 里 `CleanupSubtree` 的两步很关键：先 `SubtreeRemoveEmpty( pNode )`，若成立直接 return；否则 `CompositeFixup( pNode, ppRoot )`，后者在「节点被删」时会 `*ppRoot = pChild` 或 `SafeDelete( pNode )`。**递归重写的正确性完全压在这两个辅助函数上**：清理空子树、修正父指针、必要时替换根。

**第五步，十条重写规则各自独立成文件。** 命名是 `transform_<触发条件><动作>.cpp`。其中 `transform_phrase.cpp` 里 `TransformPhraseBased` 的签名带 `CSphString& sError, CSphString& sWarning`，说明它可能失败也可能只是警告；它对自己的子节点递归调用，形成自底向上的遍历。`src/sphinxquery/sphinxquery.h` 里还留了一个 `SetExpansionPhraseLimit( iMaxVariants, bExpansionPhraseWarning )`——**短语展开有上限，超限则降级为警告而不是失败**。

**第六步，公共子树标记是为缓存服务的。** `sphMarkCommonSubtrees( int iXQ, const XQQuery_t* pXQ )` 的流程：先构造两个 `RevealCommon_t`（分别针对 `SPH_QUERY_AND` 与 `SPH_QUERY_OR`）做「把公共部分提出来」的结构重排；再用 `XqTreeComparator_t` 与 `CSubtreeHash` 遍历所有树做 `FlagCommonSubtrees`；然后给每个被标记的子树分配一个 `m_iOrder`（从 0 递增）；最后 `SignCommonSubtrees` 把标记写回原树；**返回的是被标记子树的总数**。`XqTreeComparator_t::IsEqual` 的快速失败是三连判：两个指针非空、`GetHash()` 相等、`GetOp()` 相等，任一不成立立即返回假——**因为哈希比较比逐词比较便宜几个数量级**。

**第七步，SphinxQL 走 bison 文法。** `src/sphinxql.y` 的头部声明是 `%lex-param { SqlParser_c* pParser }`、`%parse-param { SqlParser_c* pParser }`、`%pure-parser`、`%error-verbose`，并列出 token：`TOK_IDENT`、`TOK_BACKIDENT`、`TOK_ATIDENT`、`TOK_CONST_INT`（编号 260）、`TOK_CONST_FLOAT`（261）、`TOK_CONST_MVA`（262，注释「not a real token, only placeholder」）、`TOK_QUOTED_STRING`（263）、`TOK_NULL`（473）、`TOK_USERVAR`、`TOK_SYSVAR`、`TOK_CONST_STRINGS`（269，同样是 placeholder）、`TOK_BAD_NUMERIC`、`TOK_SUBKEY`、`TOK_BACKTICKED_SUBKEY`、`TOK_DOT_NUMBER`、`TOK_MANTICORE_DOT`、`TOK_SYSTEM`。**`%pure-parser` 意味着没有全局状态、所有上下文都从 `SqlParser_c*` 走——这是多连接并发的前提。**

**第八步，语句种类是一个大枚举。** `src/searchdsql.h` 的 `SqlStmt_e` 从 `STMT_PARSE_ERROR`、`STMT_DUMMY` 开始，依次是 `STMT_SELECT`、`STMT_INSERT`、`STMT_REPLACE`、`STMT_DELETE`、`STMT_SHOW_WARNINGS`、`STMT_SHOW_STATUS`、`STMT_SHOW_META`、`STMT_SET`、`STMT_BEGIN`、`STMT_COMMIT`、`STMT_ROLLBACK`、`STMT_CALL`、`STMT_DESCRIBE`、`STMT_SHOW_TABLES`、`STMT_CREATE_TABLE`、`STMT_CREATE_TABLE_LIKE`、`STMT_DROP_TABLE`、`STMT_DROP_CACHE`、`STMT_SHOW_CREATE_TABLE`、`STMT_UPDATE`、`STMT_CREATE_FUNCTION`、`STMT_DROP_FUNCTION`、`STMT_ATTACH_INDEX`、`STMT_FLUSH_RTINDEX`、`STMT_FLUSH_RAMCHUNK`、`STMT_SHOW_VARIABLES`、`STMT_TRUNCATE_RTINDEX` 等。配套的 `SqlNode_t` 是「语法树节点」：`m_iStart`/`m_iEnd` 是原串切片（`end` 是开区间）、`m_iType` 是 token 类型、`m_fValue`/`m_uValue`/`m_bFloat`/`m_bNegative` 是数值、`m_iValues`/`m_iGroupLens` 是「值向量索引」，注释点明「filter values vector (idx of vec stored in the parser)」——**节点本身不持有值数组，只存索引，真正的值存在解析器里**。

**第九步，HTTP 是一条表驱动的前端。** `src/searchdhttp.cpp` 里 `static Endpoint_t g_dEndpoints[(size_t)EHTTP_ENDPOINT::TOTAL]` 是一张「现代名 + 兼容名」二元组表：`index.html`、`sql`、`search`/`json/search`、`index`/`json/index`、`create`/`json/create`、`insert`/`json/insert`、`replace`/`json/replace`、`update`/`json/update`、`delete`/`json/delete`、`bulk`/`json/bulk`、`pq`/`json/pq`、`cli`、`cli_json`、`_bulk`/`_bulk/`、`token`。`StrToHttpEndpoint` 先特判 `PQ`（用 `Begins` 而非相等，因为 PQ 端点允许路径后缀），再线性扫表。**解析器是 `HttpRequestParser_c`，它内部挂一组 `http_parser` 的 C 回调（`cbParserUrl`、`cbParserHeaderField`、`cbParserHeaderValue`、`cbMessageBegin`、`cbMessageComplete`、`cbParserBody`、`cbMessageStatus`）**——即用成熟库做协议解析，自己只做字段归档。响应侧由 `HttpBuildReply` / `HttpBuildReplyHead` / `HttpErrorReply` 三个函数负责，状态码是 `EHTTP_STATUS`。

**第十步，两条入口在语句层汇合。** HTTP 的 `sql` 端点把 body 交给同一套 `SqlParser_c`/`SqlStmt_e` 处理，`search`/`json/search` 等端点则直接把 JSON 转成 `CSphQuery`。**所以「两种协议」只在最外层分叉，从 `SqlStmt_t` 往下就是同一条路径。**

## 关键取舍

**源码事实：** `src/sphinxquery/sphinxquery.h` 里 `XQNode_t` 的 `m_dWords` 与 `m_dChildren` 都在 `private:` 段，注释写着「Private to keep hashes valid」，外部只能通过 `WithWord`/`WithWords`/`WithChild`/`WithChildren`/`ResetWords`/`ResetChildren`/`AddNewChild`/`RemoveChild` 这些「改完 `Rehash()`」的方法操作；`AddDirtyWord` 的注释是「add word without invalidating hashes. OK for fresh (new-born) nodes」。`XQNode_t::Check` 在 debug 下断言「empty leaves must be removed from the final tree; empty root is allowed」以及「words are only allowed in these node types」（AND/OR/PHRASE/PROXIMITY/QUORUM）。`XQOperator_e` 有 15 个值。`src/sphinxquery/common_subtree.cpp` 的 `XqTreeComparator_t::IsEqual` 前三句是 `!pNode1 || !pNode2 || pNode1->GetHash()!=pNode2->GetHash() || pNode1->GetOp()!=pNode2->GetOp()`。`src/sphinxql.y` 有 `%pure-parser` 与 `%error-verbose`。`src/searchdhttp.cpp` 的端点表有 15 项，其中 `_bulk` 的第二名带尾斜杠。`transformation.cpp` 里 `CleanupSubtree` 先 `SubtreeRemoveEmpty` 再 `CompositeFixup`。

**架构推论：** 「把 `m_dWords`/`m_dChildren` 设为私有、只经 `With*` 方法改」是把缓存一致性编码进类型系统。代价是**每次要批量改词都得传 lambda**（`WithWords( std::function<void(CSphVector<XQKeyword_t>&)> )`），有一定开销与可读性损失，但换来「哈希永不过期」这条强保证。

**架构推论：** 「`mutable` 的四个词标志位」意味着同一棵树在不同的分析上下文里会留下不同痕迹。这在单线程解析里无害，**但如果同一棵树被两个线程同时遍历并写标志，就是数据竞争**——源码选择接受这个风险，因为它假设「树在解析期独占」。

**架构推论：** 「十条独立的重写规则文件」让每条规则的触发条件与动作可以单独读、单独测、单独关掉，**代价是规则之间的交互只能靠遍历顺序隐式保证**。`ISphKeywordsStat*` 参数说明某些规则需要词频统计才能决定是否划算——即重写不全是语义等价变换，有些是代价驱动的。

**架构推论：** 「`%pure-parser` + 所有上下文走 `SqlParser_c*`」是并发可用的前提，但也意味着**解析器的所有中间状态都挂在那个对象上，一旦有人在两个线程间共享一个 `SqlParser_c`，就会静默出错**。

**架构推论：** 「端点表用 `Begins` 特判 PQ」说明 URL 路由的匹配语义并不统一：多数端点是精确相等，PQ 是前缀匹配。这类「一个例外」的路由规则是 bug 的温床，但它换来的是 `/json/pq/<查询名>/_search` 这类 RESTful 路径可用。

**架构推论：** 「`SqlNode_t` 只存索引不存值」把语法树做成了极轻的 POD（十几个 int/float 字段），**代价是节点的语义依赖解析器的生命周期**，不能单独持久化或跨进程传递。

**而有一处主核明显更强：「查询计划是可读、可解释、可回归的产物」。** 主核 `engine/db/src/query/exec_explain.c` 与 `exec_cost.c` 把「这条查询会走哪个索引、预计多少行、每步代价多少」输出成结构化文本，`test/unit/test_cbo.c` 与 `test_query.c` 对计划形状做断言；Manticore 的 `XQNode_t` 树只用于执行，**除了 `sphReconstructNode` 能把树还原成查询串之外，没有一处能把「重写前后发生了什么」呈现出来**——`sphOptimizeBoolean` 的调试输出只在 `XQDEBUG_STAT` 编译开关下才打印统计。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/sphinxquery/sphinxquery.h` | `XQKeyword_t` | 带位置、boost、标志位的关键词 |
| `src/sphinxquery/sphinxquery.h` | `XQOperator_e` | 15 种查询操作符 |
| `src/sphinxquery/sphinxquery.h` | `XQNode_t` | 查询树节点（词 or 子节点） |
| `src/sphinxquery/sphinxquery.h` | `QueryParser_i` | 解析器抽象与字段过滤包装 |
| `src/sphinxquery/sphinxquery.h` | `sphOptimizeBoolean` | 布尔重写入口 |
| `src/sphinxquery/sphinxquery.h` | `sphMarkCommonSubtrees` | 公共子树标记以复用缓存 |
| `src/sphinxquery/sphinxquery.h` | `TransformPhraseBased` | 短语相关的重写 |
| `src/sphinxquery/xqparser.cpp` | `XQParser_t` | bison 生成的扩展查询解析器 |
| `src/sphinxquery/xqparser.cpp` | `sphParseExtendedQuery` | 对外解析入口（两个重载） |
| `src/sphinxquery/transformation.cpp` | `sphOptimizeBoolean` | 委托给 `CSphTransformation::Transform` |
| `src/sphinxquery/common_subtree.cpp` | `XqTreeComparator_t` | 三连快速失败的树相等判定 |
| `src/sphinxql.y` | `SqlParser_c` | 纯解析器的上下文对象 |
| `src/sphinxql.y` | `TOK_IDENT` | 标识符 token |
| `src/sphinxql.y` | `TOK_CONST_INT` | 整型常量 token |
| `src/searchdsql.h` | `SqlNode_t` | 轻量语法树节点（切片 + 索引） |
| `src/searchdsql.h` | `SqlStmt_e` | 语句种类大枚举 |
| `src/searchdsql.h` | `STMT_SELECT` | 查询语句 |
| `src/searchdsql.h` | `StrList_e` | 字符串列表过滤的三种语义 |
| `src/searchdhttp.cpp` | `HttpRequestParser_c` | HTTP 请求分字段 |
| `src/searchdhttp.cpp` | `HttpHandler_c` | HTTP 端点分派与响应 |
| `src/searchdhttp.cpp` | `HttpBuildReply` | 响应组装 |
| `src/searchdhttp.cpp` | `EHTTP_STATUS` | 状态码枚举 |

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)
- [Manticore 官方文档：全文搜索语法](https://manual.manticoresearch.com/Searching/Full_text_matching/Basic_usage)
- [Manticore 官方文档：SphinxQL 语句](https://manual.manticoresearch.com/Searching/Full_text_matching/Operators)
- [Manticore 官方文档：HTTP JSON 接口](https://manual.manticoresearch.com/Connecting_to_the_server/HTTP)
- [Bison 手册：纯解析器](https://www.gnu.org/software/bison/manual/html_node/Pure-Parsers.html)

## 与主核 / AI 的关系

查询解析与协议入口是「用户意图 → 执行计划」的第一跳。Manticore 与主核（`engine/db/`）在这一层的**中间表示与可解释性**差别最大。

**其一，中间表示。** Manticore 的 XQ 树是双形态节点（词 或 子节点），操作符语义丰富（PHRASE、PROXIMITY、QUORUM、MAYBE 等全文特有）；主核的 `query/parser.c` + `parser_stmt.c` 产出的是关系代数式的算子树，全文则通过 `modalities/ft` 的 access method 作为叶子接入。**前者是全文原生的树，后者是关系原生 + 全文可插拔**。

**其二，重写。** Manticore 有十条独立的 `transform_*.cpp` 规则，由 `CSphTransformation` 统一驱动，且部分规则需要 `ISphKeywordsStat` 才能判断是否划算；主核的 `query/exec_cost.c` 做基于统计的代价重排，没有「语义等价重写」这一层。**前者偏语义化简，后者偏代价选择**。

**其三，缓存键。** Manticore 给节点算两个哈希（`m_iMagicHash` / `m_iFuzzyHash`），后者把 PHRASE 与 PROXIMITY 归一，并用私有封装保证哈希永不过期；主核的查询缓存键来自 SQL 文本规范化 + 参数绑定，**是文本级而非结构级**。

**其四，协议入口。** Manticore 有 SQL 文本、HTTP JSON、传统 SphinxAPI 二进制三条入口，HTTP 侧有一张 15 项的端点表把现代名与兼容名并列；主核的 `query/lexer.c` 只有 SQL 一条入口，`db.h` 提供 C API。**前者的协议面宽得多，也背了更多兼容包袱（`searchdhttpcompat.cpp` 专门做 Elasticsearch 兼容）**。

**其五，并发模型。** Manticore 用 `%pure-parser` 保证解析器无全局状态，请求上下文挂在 `SqlParser_c` 上；主核的 `query/exec.c` 把解析与执行分离，执行侧靠 `txn/txn.c` 的显式 xid。**前者靠「每连接一个解析器对象」，后者靠「解析与执行分离 + 显式事务」**。

**而有一处主核明显更强：「解析结果与计划可回归」。** 主核能用 `EXPLAIN` 输出计划、用 `test_cbo.c`/`test_query.c` 断言计划形状，改动优化器时能立刻看到哪些查询的计划变了；Manticore 的重写结果无法直接输出，`sphReconstructNode` 只能还原成查询串，**「这次重写把树改成了什么」只能靠加临时打印或读 `XQDEBUG_STAT` 编译分支**。

**对 agent 工程的 5 条启示：**

1. **中间表示要能表达「软条件」。** `SPH_QUERY_MAYBE` 让「命中加分、不命中不淘汰」有了一等表达；agent 的检索/召回环节也需要这种可降级条件，而不是非黑即白的过滤。
2. **缓存一致性用类型系统兜住。** 把可变字段设为私有、只经「改完自动重算」的方法修改，比在每处调用点提醒自己 `Rehash()` 可靠得多。
3. **重写规则一条一文件。** 命名带触发条件的独立文件让「这条规则什么时候生效」不需要读实现就能猜；agent 的提示词补丁、响应改写也该维持这种粒度。
4. **纯解析器是并发的门票。** `%pure-parser` 这条纪律值得照搬到任何自研解析器：所有状态走显式上下文，别用全局变量。
5. **协议入口要在最外层收口。** 十五个 HTTP 端点最后都汇到 `SqlStmt_t`，这是「多入口单内核」的正确形状；agent 的多通道输入也该在归一化后走同一条执行路径。

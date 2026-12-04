---
project: manticoresearch
feature: secondary-index-daemon
title: 二级索引容器与 daemon 的表登记
page_type: feature
schema_version: 1
refs:
  - path: src/secondaryindex.h
    symbols: [SIContainer_c, RowidIterator_i, CreateSecondaryIndexIterator, SelectIterators, CreateIteratorIntersect, CreateIndexBuilder]
  - path: src/secondarylib.h
    symbols: [InitSecondary, CreateSecondaryIndex, SIDefault_e, GetSecondaryVersionStr]
  - path: src/searchdaemon.h
    symbols: [ServedDesc_t, ServedIndex_c, SearchdCommandV_e, SPHINXQL_PORT]
  - path: src/searchdaemon.cpp
    symbols: [ServedDesc_t]
---
## 一句话职责

过滤条件不该靠扫全表来满足，所以每个属性可以配一棵外部二级索引；本页讲这棵索引怎么被包进 `SIContainer_c`、查询期怎么变成「一串 rowid 迭代器求交」，以及 daemon 用什么结构登记一张表的身份与可写性。

## 机制是什么

**二级索引是一个可插拔的外部库，不在本仓里。** `src/secondarylib.h` 是它的全部接触面：`InitSecondary( sError )` / `ShutdownSecondary()` 管生命周期，`GetSecondaryVersionStr()` 报告版本，`IsSecondaryLibLoaded()` 报告是否可用，`CreateSecondaryIndex( szFile, bMmap, sError )` 打开一份已有的索引，`CreateSecondaryIndexBuilder( tSchema, iMemoryLimit, sFile, iBufferSize, sError )` 建新的，`CheckSecondaryIndexStorage( sFile, uNumRows, fnError, fnProgress )` 校验。**这些函数都返回原始指针或 `std::unique_ptr`，类型来自 `secondary/secondary.h` 与 `secondary/builder.h`——本仓的 tarball 里没有这两个头（`.gitmodules` 只登记了 `mcl` 一个子模块），说明二级索引是编译期外挂依赖。**

**`SIDefault_e` 是三档默认策略：`DISABLED`、`ENABLED`、`FORCE`。** 配套 `SetSecondaryIndexDefault` / `GetSecondaryIndexDefault` 与 `SetSIBlockCacheSize( uSize )` / `GetSIBlockCacheSize()`——**后一对说明二级索引有自己的块缓存，可以单独调容量**。

**`SIContainer_c` 是「一张表的所有二级索引」的容器。** 它的私有结构是 `struct IndexInfo_t { std::unique_ptr<SI::Index_i> m_pIndex; CSphFixedVector<AttrType_t> m_dAttrTypes; }` 的向量——**每个 `IndexInfo_t` 是一份索引文件加一份「属性名 → 属性类型」的有序数组**，注释点明「sorted by name; json keys get their column type per chunk」。公开接口分三组：生命周期（`Load`/`Drop`/`UpdateFilename`/`Reset`/`ClearCache`）、查询（`CreateIterators`、`CalcCount`、`GetNumIterators`、`GetCountDistinct`、`IsEnabled`、`GetAttrType`、`GetIndexAttrInfo`、`ColumnUpdated`）、以及重头戏 `CreateSecondaryIndexIterator`。

**`RowidIterator_i` 是统一的行号来源抽象。** 六个纯虚函数：`HintRowID( RowID_t )`（给一个下界提示，返回是否还有内容）、`GetNextRowIdBlock( RowIdBlock_t& )`（取一批，`RowIdBlock_t` 就是 `VecTraits_T<RowID_t>`）、`GetNumProcessed()`、`SetCutoff( int )`、`WasCutoffHit()`、`AddDesc( CSphVector<IteratorDesc_t>& )`。**最后那个 `AddDesc` 是给 `EXPLAIN` 一类输出用的**——迭代器必须能自报「我是哪个属性、用了哪种索引」。

**两种组合由两个工厂函数造。** `CreateIteratorIntersect` 与 `CreateIteratorWrapper` 都接受一个可选的 `RowIdBoundaries_t*`，有边界就实例化 `RowidIterator_Intersect_T<RowidIterator_i,true>`，没有就 `false`——**`ROWID_LIMITS` 这个布尔模板参数就是「要不要在每次推进时做边界截断」**，它把「有没有 `@rowid` 过滤」这个运行期事实编码进编译期分支。

**交集算法假设迭代器按选择性排序。** `RowidIterator_Intersect_T::GetNextRowIdBlock` 的注释写得明确：「we assume that iterators are sorted from most selective to least selective」。算法是**「以第一路为基准、其它路往前追、追过头就回头拉第一路」的重复推进**：先取 `*tFirst.m_pRowID` 作为 `tMaxRowID`，逐路 `RewindTo( tMaxRowID )`，若某一路落点大于 `tMaxRowID` 就把第一路 `RewindTo` 到新的更大值、并把循环索引 `i` 归零重新扫。**归零重扫保证了「新上界成立」之后所有路都要重新校验**——这是交集正确性的关键，也是最容易写错的地方。

**选择用哪种索引是一个代价搜索，不是一个规则。** `SelectIterators( const SelectIteratorCtx_t&, float& fBestCost, StrVec_t& dWarnings )` 返回一个 `CSphVector<SecondaryIndexInfo_t>`，每个元素带 `m_dCapabilities`（可用能力集合）、`m_eType`、`m_eForce`、`m_iRsetEstimate`、`m_bUsable` 等。函数体先给每个过滤器塞一个 `SecondaryIndexType_e::FILTER` 的默认能力；**没有直方图就直接返回**（并把 hint 请求变成警告「index has no histograms; secondary indexes are unavailable」）；**有 OR 过滤器树也直接返回**（警告「secondary indexes are not available when using the OR operator between filters」）；然后依次 `FetchHistogramInfo`、`MarkAvailableLookup`、`MarkAvailableSI`、`MarkAvailableAnalyzers`，最后**枚举所有能力组合**，为每种组合建一个 `CostEstimate_i` 算代价，取最小者。

## 怎么实现的

**第一步，容器加载与文件名跟踪。** `SIContainer_c::Load( sFile, bMmap, sError )` 打开一份二级索引文件，`Drop` 删除，`UpdateFilename( sOldFile, sNewFile )` 在整表改名时同步内部记录。`IsEmpty()` 只判 `m_dIndexes.IsEmpty()`，`Reset()` 清空。**「文件名要能被外部改」这一点很关键**：整表改名（A01 页的 `TryRename`）会连带改 `.spidx` 文件，容器必须跟着更新。

**第二步，属性类型表是为了「按名找类型」。** `AttrType_t` 只有 `m_sName` 与 `m_eType`，`m_dAttrTypes` 按名有序，所以 `GetAttrType` 用一次 `std::lower_bound` 加一次相等比较就能定位。**注释里那句「json keys get their column type per chunk」说明同一个属性名在不同 chunk 里可能有不同类型**——这是 JSON 属性动态类型的必然结果，也让「类型」不能作为表级常量。

**第三步，能力枚举与代价比较。** `SecondaryIndexInfo_t` 里 `m_dCapabilities` 是一个 `CSphVector<SecondaryIndexType_e>`，初值是 `{FILTER}`（总是可用），后续 `MarkAvailable*` 往里追加。`SelectIterators` 用一个 `NextSet( dCapabilities, dSIInfo )` 做「所有属性的能力组合笛卡尔积」的枚举，对每组 `CreateCostEstimate( dSIInfo, tCtx, iCutoff )` 算 `fCost`，留最优。**`NextSet` 返回假表示组合枚举完，这就是它的退出条件。**

**第四步，cutoff（提前终止）有两条互相独立的限制。** 在 `SelectIterators` 里，`int iCutoff = dSIInfo.GetLength() > 1 ? -1 : tCtx.m_iCutoff;`——**多个过滤器时不用 cutoff**。在 `CreateSecondaryIndexIterator` 里又判一次：`int iNumIterators = dSIInfo.count_of( []( auto & tSI ){ return tSI.m_eType!=SecondaryIndexType_e::NONE; } ); if ( iNumIterators > 1 ) iCutoff = -1;`——**多个非 NONE 迭代器时也不用 cutoff**。两处判据的对象不同（过滤器个数 vs 迭代器个数），但意图一致：**cutoff 的语义是「够了就停」，只有在「结果集只由一路决定」时才合法。**

**第五步，行边界（`@rowid`）是一条特殊路径。** `GetRowIdFilter( dFilters, uTotalDocs, tRowidBounds )` 在过滤器向量里找 `m_sAttrName=="@rowid"` 的那一个，找到就 `GetFilterRowIdBoundaries` 算出边界并返回指针。**`@rowid` 被当作一个普通属性名参与过滤，但它的取值来自 rowid 本身而不是属性池**，这是「系统列复用属性机制」的做法。

**第六步，交集迭代器的状态机。** `IteratorState_T` 有 `m_pRowID`（当前指针）、`m_pRowIDMax`（块尾指针）、`WarmupDocs()`（首次填充）、`RewindTo( tRowID )`（推进到下界）、`Stop()`。**「指针 + 块尾」的表示让「一批取出来、逐个推进」不需要额外索引变量**，热路径上少一次间接。`GetNextRowIdBlock` 里的 `Min( BASE::m_dCollected.GetLength()-1, m_iRowsLeft )` 把「缓冲区还没满」与「cutoff 还没到」两个上限合成一次取小。

**第七步，结果返回复用同一个函数。** `ReturnIteratorResult( pRowID, pRowIdStart, dRowIdBlock )` 被交集、并集、包装三类迭代器共用：它把 `dRowIdBlock` 的视图指向 `[pRowIdStart, pRowID)`，返回是否非空。**这是一个「写指针传进来、出参给切片」的老派 C++ 接口，好处是零分配。**

**第八步，容器级查询有三个专门入口。** `GetNumIterators( tFilter )` 返回某过滤器能生成几路；`CalcCount( uCount, tFilter, uMaxValues, sError )` 直接算计数（**不用取行号，只数**）；`GetCountDistinct( sAttr )` 数某属性的不同值个数。**这三个都是「能不算行号就不算」的捷径**，说明二级索引不只会产 rowid，也能直接回统计量。

**第九步，建索引侧有两条工厂。** `CreateIndexBuilder( iMemoryLimit, tSchema, tSIAttrs, sFile, iBufferSize, sError )` 与 `CreateIndexBuilder( iMemoryLimit, tSchema, sFile, dAttrs, iBufferSize, sError )`：前者收一个 `CSphBitvec&`（哪些属性要建），后者收一个 `CSphVector<PlainOrColumnar_t>&`（显式列清单）。`BuildStoreSI( tRowID, pRow, pPool, dIterators, dAttrs, pBuilder, dTmp )` 是逐行的投喂函数，**它同时收 `pRow`（行式）与 `pPool`（blob 池），说明一个属性的值可能来自两处**。

**第十步，daemon 侧用 `ServedDesc_t` 登记表。** 它的字段很少：`IndexType_e m_eType`（`PLAIN`/`RT`/`PERCOLATE`/`DISTR`）、`m_sIndexPath`、`m_sGlobalIDFPath`、`m_dKilllistTargets`、`m_sCluster`、`MutableIndexSettings_c m_tSettings`。**注意它不持有索引对象本身**——索引在 `ServedIndex_c` 的 `RunningIndex_c` 里，`ServedDesc_t` 只描述「这张表是什么」。六个静态判定函数是它的真正内容：`IsMutable`（RT 或 PERCOLATE）、`IsLocal`（mutable 或 PLAIN）、`IsCluster`（`m_sCluster` 非空）、`IsSelectable`（FT 或 PERCOLATE）、`IsFT`（PLAIN/RT/DISTR）。**这些判定都先判指针非空**，注释解释「statics instead of members below used to simultaneously check pointer for null also」——**用静态函数换取「顺手判空」这一次机会**。

**第十一步，`ServedIndex_c` 才是「可被 serve 的索引」。** 它继承 `ServedDesc_t`，追加 `mutable int64_t m_iMass`（注释「relative weight (by access speed) of the index」）与一个 `SharedPtr_t<Threads::Coro::ReadTableLock_c> m_pTableLock`。构造函数私有，只能经 `MakeServedIndex()` 造；注释写「no manual deletion; lifetime managed by AddRef/Release()」。**`m_iMass` 的存在意味着 daemon 会按「访问速度」给表排序，用于选择执行顺序或副本偏好。**

## 关键取舍

**源码事实：** `src/secondaryindex.h` 里 `RowidIterator_i` 有六个纯虚函数；`SIContainer_c` 的私有 `IndexInfo_t` 由 `std::unique_ptr<SI::Index_i>` 与 `CSphFixedVector<AttrType_t>` 组成，`m_dAttrTypes` 的注释是「sorted by name; json keys get their column type per chunk」。`src/secondarylib.h` 的 `SIDefault_e` 三个取值 `DISABLED`/`ENABLED`/`FORCE`。`src/secondaryindex.cpp` 的 `SelectIterators` 里两处提前 return 各自带条件与警告文案（「index has no histograms; secondary indexes are unavailable」与「secondary indexes are not available when using the OR operator between filters」）；`CreateSecondaryIndexIterator` 里 `if ( iNumIterators > 1 ) iCutoff = -1;`。`RowidIterator_Intersect_T::AdvanceIterators` 在「某一路落点大于当前下界」时把循环变量 `i = 0` 重置。`src/searchdaemon.h` 的 `ServedDesc_t` 有六个静态判定函数，注释「statics instead of members below used to simultaneously check pointer for null also」；`ServedIndex_c` 的构造函数私有且 `~ServedIndex_c() override = default;`、注释「no manual deletion; lifetime managed by AddRef/Release()」；`SPHINXQL_PORT = 9306`、`SPHINXAPI_PORT = 9312`、`SPH_MIN_PACKET_SIZE = 128*1024`、`SPH_MAX_PACKET_SIZE = 128*1024*1024`。

**架构推论：** 「二级索引是外挂库」让索引实现可以独立演进甚至替换，**代价是本仓看不到实现细节，「为什么不走索引」这类问题只能从 `SelectIterators` 的警告与 `CostEstimate_i` 的返回值反推**。tarball 里缺 `secondary/secondary.h` 也意味着任何人想读通这条路都必须先拿到那个依赖。

**架构推论：** 「代价搜索替代规则匹配」让「用哪个索引」成为数据驱动决策：能力集合 × 直方图 × 选择性估计。**但它的正确性完全依赖直方图存在**——没有直方图就整体退化为顺序过滤，且只在用户显式给了 hint 时才会收到「索引不可用」的警告。**静默降级 + 仅在 hint 时报错**，是一处可观测性缺口。

**架构推论：** 「两处 cutoff 限制」暴露了一个真实的语义张力：cutoff 本质是「结果够了就停」，而**多路求交时「够了」无法在单路上判断**（某一路的前 100 行可能全被其它路否掉）。所以作者选择「多路就完全不 cutoff」，宁可多算。这是保守但正确的取舍。

**架构推论：** 「交集算法靠 `i = 0` 重置」是这类多路归并的经典写法，**但它把「所有路必须重新对齐」这条不变式压在一个下标赋值上**。读这段代码的人必须识别出「为什么要归零」，否则会以为这是笔误而删掉。

**架构推论：** 「`ServedDesc_t` 用静态函数判类型」把「指针是否为空」与「类型是否匹配」合成一次调用。**代价是这些判定不能被虚函数覆写**，任何新的索引类型都要改这里而不是在自己的类里声明能力。

**架构推论：** 「`ServedIndex_c` 只能经 `MakeServedIndex` 造、析构私有」是强生命周期约束，**配合 `m_pTableLock` 与 `m_iMass`，说明 daemon 对表的访问需要「先按质量排序、再拿表锁、再交给 hazard pointer」三步**。

**而有一处主核明显更强：「索引选择与统计有完整的系统视图」。** 主核的 `engine/db/src/spi/registry.c` 登记每种 access method，`query/exec_cost.c` 按统计估代价，`exec_explain.c` 把「选了哪个索引、为什么」输出给用户，`catalog_stats.c` 让统计量本身可查；Manticore 的二级索引选择只通过 `IteratorDesc_t`（`AddDesc` 填的「属性名 + 索引类型」）间接暴露，**「备选方案各是多少代价」完全没有出口**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/secondaryindex.h` | `RowidIterator_i` | 行号迭代器抽象（6 个动作） |
| `src/secondaryindex.h` | `SIContainer_c` | 一张表的全部二级索引容器 |
| `src/secondaryindex.h` | `SelectIterators` | 能力组合 × 代价，选出最优方案 |
| `src/secondaryindex.h` | `CreateSecondaryIndexIterator` | 按选定方案造迭代器 |
| `src/secondaryindex.h` | `CreateIteratorIntersect` | 造交集迭代器（带/不带行边界） |
| `src/secondaryindex.h` | `CreateIndexBuilder` | 建索引的两个重载 |
| `src/secondarylib.h` | `InitSecondary` | 外挂库初始化 |
| `src/secondarylib.h` | `CreateSecondaryIndex` | 打开一份已有二级索引 |
| `src/secondarylib.h` | `SIDefault_e` | 三档默认策略 |
| `src/secondarylib.h` | `GetSecondaryVersionStr` | 报告库版本 |
| `src/searchdaemon.h` | `ServedDesc_t` | 表的身份、类型、设置、集群归属 |
| `src/searchdaemon.h` | `ServedIndex_c` | 可被 serve 的索引（含锁与质量） |
| `src/searchdaemon.h` | `SearchdCommandV_e` | 二进制 API 的命令版本号 |
| `src/searchdaemon.h` | `SPHINXQL_PORT` | 9306，MySQL 协议端口 |

## 参考

- [Manticore Search 源码仓库](https://github.com/manticoresoftware/manticoresearch)
- [Manticore 官方文档：二级索引](https://manual.manticoresearch.com/Creating_a_table/NLP_and_tokenization/Secondary_indexes)
- [Manticore 官方文档：SHOW TABLE STATUS](https://manual.manticoresearch.com/Searching/Show#SHOW-TABLE-STATUS)
- [Manticore 官方文档：index hints](https://manual.manticoresearch.com/Searching/Options#INDEX_HINTS)

## 与主核 / AI 的关系

「用辅助索引替代全表过滤」是关系库与搜索引擎的共同话题，Manticore 与主核（`engine/db/`）的差别在**索引放在哪里、以及选择过程能不能被看见**。

**其一，索引归属。** Manticore 的二级索引是独立文件（`.spidx`/`.spjidx`）由一个外挂库管理，容器只管名字与类型；主核的索引是 `spi/index_am.h` 定义的 access method，`spi/registry.c` 注册并在 `spi/table_opener.c` 里随表打开。**前者是「文件 + 外挂库」，后者是「接口 + 注册表」**。

**其二，迭代器协议。** Manticore 的 `RowidIterator_i` 只认 rowid，六动作固定；主核的 `spi/index_am.h` 提供 `index_am` 扫描接口，可返回任意列组合。**前者的协议更窄（只 service 过滤），后者的协议更宽（能产行）**。

**其三，选择策略。** Manticore 枚举能力组合、逐个算代价，两处提前退出（无直方图、有 OR 树）；主核的 `query/exec_cost.c` 与 `test/unit/test_cbo.c` 把选择过程与断言都写进测试。**前者靠运行期枚举，后者靠可断言的代价模型**。

**其四，统计依赖。** Manticore 的 `m_bHasHistograms` 为假时索引功能整体不可用，直方图存在 `.sphi` 文件里；主核的统计在 `catalog/catalog_stats.c` 里随 catalog 维护，`ANALYZE` 可刷新。**前者的统计是独立文件、后者是 catalog 的一部分**。

**其五，表的登记。** Manticore 的 `ServedDesc_t` 轻（只有类型、路径、集群、设置），索引对象另挂；主核的 `catalog/catalog.c` 把表的定义、索引、状态全写进同一条记录。**前者把「描述」与「对象」分开，后者把「描述」当权威**。

**而有一处主核明显更强：「选路决策与统计可查、可选、可对比」。** 主核能回答「这个查询有几个候选索引、各自代价多少、为什么选了这个」，因为 `exec_explain.c` 与 `exec_cost.c` 把中间量都算出来并输出了；Manticore 的 `SelectIterators` 只把最优的 `fBestCost` 通过出参交出去，**中间的所有候选代价在函数返回时就丢了，除非改代码加日志**。

**对 agent 工程的 5 条启示：**

1. **辅助结构应可插拔。** 二级索引作为外挂库，让「用不同的索引实现」成为部署选择而非代码分支；agent 的记忆、缓存、向量索引也该走接口而非内联实现。
2. **窄协议更好维护。** `RowidIterator_i` 只服务「过滤」这一件事，六个方法就够；把协议设计得刚好覆盖用途，比设计成通用行源更省心。
3. **提前退出的条件要带理由输出。** `SelectIterators` 两处 return 都配了具体警告文案，这让用户能自行修正（建直方图、去掉 OR）；agent 的降级路径也该返回「为什么降级」。
4. **代价搜索要有可比较的输出。** 只返回最优解而不返回候选代价，等于把可解释性丢了；agent 的规划器至少该保留 top-3 备选与各自分数。
5. **生命周期靠引用计数而不是约定。** `ServedIndex_c` 私有构造 + 私有析构 + `MakeServedIndex()` 工厂，让「谁在持有表」这件事没有歧义；agent 的资源对象也该禁止裸 new/delete。

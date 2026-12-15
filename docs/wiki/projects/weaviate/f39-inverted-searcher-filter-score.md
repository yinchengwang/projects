---
project: weaviate
feature: inverted-searcher-filter-score
title: 倒排搜索器：过滤与打分与候选生成
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/inverted/searcher.go
    symbols: [Searcher, DocIDs, DocIDsLimited, docIDs, Objects, objectsByDocID, IsDenyList]
  - path: adapters/repos/db/inverted/searcher_doc_bitmap.go
    symbols: [docBitmapInvertedSet, docBitmapInvertedRoaringSet, docBitmapInvertedRoaringSetRange, docBitmapInvertedMap, docBitmapGeo]
  - path: adapters/repos/db/inverted/prop_value_pairs.go
    symbols: [propValuePair, resolveDocIDs, resolveDocIDsAndOr, resolveDocIDsNot, processDocIDs, mergeDocIDs]
  - path: adapters/repos/db/inverted/bm25_searcher.go
    symbols: [BM25F, wand, wandFromStats, createTerm, getTopKObjects]
  - path: adapters/repos/db/shard_read.go
    symbols: [buildAllowList, ObjectVectorSearch, ObjectList, ObjectByID]
  - path: adapters/repos/db/helpers/allow_list.go
    symbols: [AllowList, BitmapAllowList, NewAllowListCloseableFromBitmap, AllowListIterator]
---

# 倒排搜索器：过滤与打分与候选生成

## 先讲个场景

你在 Weaviate 里查「2024 年发布、分类是数据库、标题含 vector 的对象，按相关性取前 10」。这看起来是一次查询，实际在 shard 内部被切成两件互不相干的事。第一件是**过滤**：`category = database`、`year >= 2024`、`title contains vector` 三个条件分别在倒排桶/位图桶里查出命中 docID，AND 起来得到一份候选位图。第二件是**打分**：把这份候选作为 `filterDocIds` 交给 BM25Searcher，它只在候选范围内给「vector 相关」算分、排序、取前 10。如果查询只带 `where` 过滤、不带关键词排序，`Searcher.Objects` 干脆不碰 BM25——候选位图直接变成对象迭代器，按 docID 回读对象就返回了。

这个拆分带来的收益很直接：过滤阶段用位图集合运算把候选从几十万压到几千，BM25 打分就只在那几千条上进行；如果反过来先给全库打分再过滤，几十万次 BM25 计算全部白做。Weaviate 把过滤产物统一成 `helpers.AllowList`（底层 `BitmapAllowList` 包一个 `*sroar.Bitmap`），它既服务纯过滤查询、也作为向量搜索和 BM25 的共同候选集，还在同一条链路上支撑 deny list、嵌套过滤、带 limit 的提前退出。这一页从 `DocIDs` 入手，逐层拆开「过滤出候选位图 → 对候选打分 → 无排序时跳过打分」这条主干。

<figure class="wiki-viz" data-viz="weaviate-inv-searcher-two-stage-seq" data-kind="sequence-diagram" data-title="过滤先出候选位图、BM25 再对候选打分的两阶段时序"></figure>

## 一句话职责

`Searcher.DocIDs` 把 `filters.LocalFilter` 解析成 `propValuePair` 表达式树、逐叶从倒排桶取 docID 位图、按 AND/OR/NOT 归并并兜底反转 deny list，产出 `helpers.AllowList`；随后 `BM25F` 把这份 allow list 当 `filterDocIds` 传给 `wand`/`wandBlock`，`createTerm` 在建词项迭代器时用 `filterDocIds` 限制候选，打分只在允许集合上进行；纯过滤查询则走 `Searcher.Objects`，从 allow list 拿迭代器直接回读对象、完全不打分。

## 机制是什么

### 它解决什么

**第一，把过滤与打分解耦成两个阶段。** `shard_read.go` 的对象搜索路径很直白：先 `searcher.DocIDs(ctx, filters, ...)` 拿 allow list，若 `keywordRanking == nil` 且 `filters != nil`，就调 `Searcher.Objects` 用 allow list 的迭代器回读对象——没有 BM25 什么事；只有 `keywordRanking != nil` 时，才把同一份 allow list 作为 `filterDocIds` 喂给 `BM25F`。两条路径共用同一个候选生成器，但打分阶段按需启用。

**第二，用位图而不是 docID 列表做中间表示。** `docBitmap` 只持有一个 `*sroar.Bitmap`、`isDenyList` 标记与 `release` 回填函数。AND/OR/NOT 归并直接做位运算（`And`/`Or`/`AndNot` 的并发版本），几千到几十万 docID 的集合运算在压缩位图上完成，比逐条切片合并快得多。`BitmapAllowList` 只是给位图套一层 `AllowList` 接口（`Contains`/`Iterator`/`Close` 等），让下游向量索引与 BM25 统一消费。

**第三，把 deny list 一次性反转。** 某些算子（`NotEqual`、`ContainsNone`、geo 外等）的叶节点返回 `isDenyList = true` 的位图——位图里存的是「被排除的 docID」。`docIDs` 在返回前检查这个标记，若为 deny list 就从池里取一个全集位图、对它做 `AndNotConc(denyBitmap)`，把结果作为 allow list 返回；这样嵌套 OR 的多层反转被压到最外层一次，避免反复反转。

### 它不解决什么

- **不决定对象最终顺序（无排序时）。** 纯过滤路径的对象顺序由 allow list 迭代器决定（底层位图的 docID 升序）；带 sort 时另走 `LSMSorter.SortDocIDs` 按属性排序。
- **不算 BM25 分。** 倒排搜索器只产候选；分数由 `BM25Searcher` 的 `wand`/`wandBlock` 算，两者通过 `filterDocIds` 接口对接。
- **不在过滤阶段做 Top-K 截断。** `DocIDs` 故意不限 limit（源码注释：若 limit=1 就传给后续向量搜索，向量搜索永远只能看到第一个元素，不论它距离多远）；只有 `DocIDsLimited` 与带 limit 的 `docBitmap` 叶节点会按 cardinality 提前退出。
- **不替向量搜索决定候选质量。** 过滤后的 allow list 交给 HNSW/Flat 时，向量索引仍需在这个子集里做近邻；allow list 缩小了搜索空间，但不保证召回的语义质量。

### 上下游是谁

- **上游**：`Shard.ObjectList` 与 `Shard.ObjectVectorSearch` 的 `filters` 参数；`Aggregator` 的 `buildAllowList` 也走同一套 `Searcher.DocIDs`。
- **表达式层**：`extractPropValuePair` 把 `filters.Root` 解析成 `propValuePair` 树——叶节点带 `prop`/`operator`/`value`，内部节点是 AND/OR/NOT 加 children；嵌套属性、contains 批处理、geo 各有专门分支。
- **桶层**：`docBitmap` 按 bucket 的 `Strategy()` 分派到 `docBitmapInvertedSet`（SetCollection）、`docBitmapInvertedRoaringSet`、`docBitmapInvertedRoaringSetRange`、`docBitmapInvertedMap`（MapCollection/Inverted）与 `docBitmapGeo`（外部 geo 索引）。
- **下游**：`helpers.AllowList` 同时被 BM25 的 `createTerm`、`hnsw.SearchByVector`（带 allow list 的过滤近邻）和对象回读路径消费。

<figure class="wiki-viz" data-viz="weaviate-inv-searcher-candidates-bitmap" data-kind="collection-state" data-title="候选位图此刻包含的 docID 集合与 deny list 状态"></figure>

## 数据结构长什么样

### `propValuePair`：过滤表达式树的节点

`resolveDocIDs` 是一棵表达式树的递归求值器。叶判定依次是：`containsKeys.Len() > 0` 走批处理 contains；`nested.isWithinRootSubtree` 走嵌套子树；`operator == ContainsNone && nested.relPath != ""` 走专门的 contains-none；`nested.isNested` 走嵌套文档 ID 解析；`operator.OnValue()` 走 `fetchDocIDs` 取叶子位图。内部节点按 `AND`/`OR`/`NOT` 分派：0 或 1 个子节点有特判，`NOT` 只有一个孩子，`AND`/`OR` 交给 `resolveDocIDsAndOr` 并发解析并归并。每个内部节点的 `limit` 传 0（不限），源码注释解释：若每个子过滤各自按 limit 截断，合并后可能不足 limit 条。

### `docBitmap` 与 `isDenyList`

`docBitmap` 的三个字段：`docIDs *sroar.Bitmap`、`isDenyList bool`、`release func()`。`newUninitializedDocBitmap()` 返回零值，供行读取器把首个结果位图直接塞进来；`newDocBitmap()` 返回一个空位图加 noop release。行读取器的 `readFn` 回调把每行的 docID 位图 `OrConc` 进 `out.docIDs`，一旦 cardinality 达到 limit 就返回 false 提前停止读取。`rr.isDenyList` 来自行读取器——`NotEqual` 之类的算子在读行时标记 deny，结果位图里存的是被排除的 docID。

### 五种策略的分派

`docBitmap` 先判 `WithinGeoRange` 走 `docBitmapGeo`，再按 `b.Strategy()` 分派：

| 桶策略 | 处理函数 | 特点 |
|---|---|---|
| `StrategySetCollection` | `docBitmapInvertedSet` | `RowReader` 按值行读 Set 桶 |
| `StrategyRoaringSet` | `docBitmapInvertedRoaringSet` | `RowReaderRoaringSet`，原生位图行 |
| `StrategyRoaringSetRange` | `docBitmapInvertedRoaringSetRange` | `ReaderRoaringSetRange.Read` 按区间读，value 必须 8 字节 |
| `StrategyMapCollection` / `StrategyInverted` | `docBitmapInvertedMap` | `RowReaderFrequency`，带词频的倒排 Map 桶 |
| 其它 | 报错「neither filterable nor searchable nor rangeable」 | 不支持的桶策略 |

前四种都用同一个 `readFn` 形态：首行直接接管返回的位图与 release，后续行 `OrConc` 合并并释放；`limit > 0` 时按 cardinality 提前退出。`docBitmapInvertedRoaringSetRange` 是例外——`ReaderRoaringSetRange.Read(ctx, binary.BigEndian.Uint64(pv.value), pv.operator)` 一次返回区间位图与 release，不需要逐行合并。

### 行读取器怎么把桶里的字节变成位图

不同策略的桶在磁盘上存 docID 的方式不同，行读取器负责把它们统一成 `*sroar.Bitmap`。`RowReader`（SetCollection 策略）的 `transformToBitmap` 收到的是 `[][]byte`，每个元素是一个 8 字节 docID，用 `binary.LittleEndian.Uint64` 逐个解出再 `Set` 进位图。`RowReaderFrequency`（MapCollection / Inverted 策略）收到的是 `[]lsmkv.MapPair`，每个 pair 的 `Key` 才是 docID，`Value` 里的词频被明确忽略——源码注释写明「frequency 只用于 BM25，纯过滤用不到」。这里还有一处版本兼容：`shardVersion < 2` 的旧 shard 用 `LittleEndian` 解 `pair.Key`，v2 及以上用 `BigEndian`；字节序搞反会把 docID 解成天文数字，过滤结果全空。`equalHelper` 在读 Map 桶时还传了 `MapListSkipPropertyLengths()`，连属性长度都不加载——过滤阶段只要 docID，把解码成本压到最低。

### `AllowList` 接口与位图所有权

`helpers.AllowList` 有 `Close`/`Insert`/`Contains`/`DeepCopy`/`WrapOnWrite`/`Slice`/`IsEmpty`/`Len`/`Min`/`Max`/`Size`/`Truncate`/`Iterator`/`LimitedIterator` 一整组方法。`NewAllowListCloseableFromBitmap(bm, release)` 把位图与 release 回调一起装进 `BitmapAllowList`，`Close()` 触发 release 把池化位图归还。`Shard.ObjectList` 与 `ObjectVectorSearch` 都 `defer allowList.Close()`——位图来自 `bitmapFactory` 池，不还会污染后续查询。`WrapOnWrite` 返回 `wrappedAllowList`，让需要临时增删候选的路径不碰原bitmap。

### 候选怎样流进两段下游

纯过滤路径上，`Searcher.Objects` 拿到 allow list 后直接调 `allowList.Iterator()` 得到 `bitmapAllowListIterator`——它按位图里 docID 升序逐个 `Next()`，`Stop()` 只是占位（位图的生命周期由 `Close()` 统一管）；带排序时则换成 `sliceDocIDsIterator`，由 `LSMSorter` 先把排序结果算成切片。BM25 路径上，`createTerm` 用 `filterDocIds.Contains(docID)` 拦掉不在候选里的帖子；块路径 `createBlockTerm` 把 allow list 传进 `bucket.CreateDiskTerm`，后者构造 `SegmentBlockMax` 时用 `filterContains` / `advanceOnTombstoneOrFilter` 让游标只在允许的 docID 上推进。两条下游消费的是同一个 `BitmapAllowList` 实例，谁都不复制候选——这也是为什么 `Close()` 必须放在两阶段都结束之后。

### BM25 侧的候选接入点

`BM25F` 的签名 `BM25F(ctx, filterDocIds helpers.AllowList, className, limit, keywordRanking, additional)` 第一件事是校验查询属性都有 searchable index，随后按 `USE_BLOCKMAX_WAND` 环境变量选 `wand` 或 `wandBlock`。两者都把 `filterDocIds` 一路传到 `createTerm`/`createBlockTerm`，后者在取倒排帖子时用它过滤 docID——这就是「过滤与打分是两个独立阶段」的接缝：倒排搜索器产出 allow list，BM25Searcher 只在 allow list 允许的 docID 上累加分数。

<figure class="wiki-viz" data-viz="weaviate-inv-searcher-filter-only-flow" data-kind="flow-chart" data-title="纯过滤查询与带 BM25 打分查询的路径分叉"></figure>

## 怎么实现的

### 第 1 步：从 filter 到表达式树

`docIDs` 先 `extractPropValuePair(ctx, filter.Root, className)`，把 `filters.LocalFilter` 转成 `propValuePair` 树。`resolveDocIDs` 按优先级分派到批处理 contains、嵌套子树、contains-none、嵌套取值、普通叶取值，内部节点则递归到 `resolveDocIDsAndOr` / `resolveDocIDsNot`。慢查询日志在这个边界记 `build_allow_list_resolve_len`（叶或子个数）与 `build_allow_list_resolve_took`，方便定位是过滤树太大还是桶读取太慢。

### 第 2 步：叶节点从桶里取位图

`fetchDocIDs` → `readFromBucket` 找到属性对应的 LSM bucket，交给 `docBitmap`。后者先判 geo 算子走外部索引，再按策略分派。以 `docBitmapInvertedRoaringSet` 为例：`RowReaderRoaringSet` 用 `pv.value` 与 `pv.operator` 逐行读，`readFn` 首行接管位图，后续行 `OrConc(ids, mergeConc)` 合并；`mergeConc` 来自 `concurrency.BudgetFromCtxCapped(ctx, concurrency.SROAR_MERGE)`，让并发度受全局预算约束。`limit > 0` 时每合一行就查 cardinality，够了就停止——这是过滤阶段唯一的提前退出。

### 第 3 步：AND/OR/NOT 归并

`resolveDocIDsAndOr` 把 `limit` 强制设为 0，起一个 `dbmCh` 通道让子进程并发解析子过滤，同时一个 goroutine 跑 `processDocIDs(maxN, operator, dbmCh, resultCh, mergeConc)` 边收边并：AND 对位图取交、OR 取并。`maxN = 32` 是每批归并的子结果数，`mergeConc` 同样受预算约束。若 `outerConcurrencyLimit <= 1`，主 goroutine 顺序解析子节点；否则用 error group 并发，任一子失败就取消兄弟。`resolveDocIDsNot` 解析唯一子过滤后直接翻转 `dbm.isDenyList = !dbm.isDenyList`——注意它并不立即算全集差，翻转留到最外层统一处理。

### 第 4 步：deny list 一次反转

`docIDs` 拿到 `dbm` 后检查 `dbm.isDenyList`：为真就从 `bitmapFactory.GetBitmap()` 借一个全集位图，`universe.AndNotConc(dbm.docIDs, mergeConc)` 做差，释放原 `dbm`，返回包装成 allow list 的 `universe`；为假则直接把 `dbm.docIDs` 包装成 allow list。源码注释明确「invert once at the end ... to avoid multiple inversions in case of nested ORs」——嵌套 NOT/OR 可以产生多层 deny 标记，逐层反转既慢又容易出错，最后统一做一次。

### 第 5 步：纯过滤路径——拿到候选就直接回读对象

`Searcher.Objects` 先 `s.docIDs(...)` 拿 allow list 并 `defer allowList.Close()`，慢查询日志记 `build_allow_list_took` 与 `allow_list_doc_ids_count`。随后分叉：`len(sort) > 0` 时调 `LSMSorter.SortDocIDs(ctx, limit, sort, allowList, className)` 按属性排序，结果转成 `sliceDocIDsIterator`；否则直接用 `allowList.Iterator()`。最后 `objectsByDocID` 从 `ObjectsBucketLSM` 取 bucket，`storobj.DecodeByDocID` 沿迭代器批量解码，遇到 `res == nil`（墓碑/已删）就把 docID 收进 `deletedIds` 并跳过。`limit <= 0` 时被兜底成 `DefaultQueryMaximumResults`，防止无界迭代——这条路径从头到尾没有 BM25 打分。

### 第 6 步：带关键词路径——候选进入 BM25 打分

`ObjectList` 在 `keywordRanking != nil` 时先查 shard 版本（<2 直接报不支持 BM25），若还有 `filters` 就走 `inverted.NewSearcher(...).DocIDs(...)` 生成 `filterDocIds`，再构造 `BM25Searcher` 调 `BM25F(ctx, filterDocIds, className, limit, *keywordRanking, additional)`。`BM25F` 把 allow list 原样往下传到 `wand`/`wandBlock`，慢查询日志还会记 `kwd_filter_size = filterDocIds.Len()`，让运维看到过滤把候选压到多小。

### 第 7 步：BM25 如何用 allow list 限候选

非块路径 `createTerm` 对每个查询词从倒排桶取帖子，遇到不在 `filterDocIds` 里的 docID 直接跳过；块路径 `createBlockTerm` 把 allow list 传到 `bucket.CreateDiskTerm`，后者为每个段构造 `SegmentBlockMax` 时用 `filterDocIds` 做 `filterContains`/`advanceOnTombstoneOrFilter`，上界与打分都只在允许集合里推进。两条路径的最终结果一致：过滤不参与分数公式，只决定「哪些 docID 有资格进入打分与 Top-K」。这也是为什么 `BM25F` 在 `filterDocIds.IsEmpty()` 时可以直接返回空——候选为空，打分无从谈起。

### 第 8 步：向量搜索路径复用同一份 allow list

`ObjectVectorSearch` 先 `Admit(ctx, TimesGOMAXPROCS(2))` 拿查询预算，若带 `filters` 就 `buildAllowList(ctx, filters, additional)`（内部还是 `Searcher.DocIDs`），把结果存进 `allowList` 并记 `filters_ids_matched`。随后按 target vector 并发：`AcquireVectorIndex` 取索引、`ForTarget` 取每目标参数，根据 `limit < 0`（按距离）与否调用 `SearchByVectorDistance` 或 `SearchByVector`，两者都把 `allowList` 传进去——HNSW/Flat 在过滤子集里做近邻。`allowList.Close()` 用 `defer` 放在函数末尾，保证所有并发搜索结束后才归还位图。

### 第 9 步：候选位图的生命周期

从 `bitmapFactory.GetBitmap()` 借出的位图经过 `docBitmap` 的 `OrConc` 合并、`AllowList` 包装、BM25/向量消费，最后由 `Close()` 归还。中间任何 `WrapOnWrite` 产生的副本也是借的，用完同样要放。`Objects`/`ObjectList`/`ObjectVectorSearch` 三条路径都在拿到 allow list 后立即 `defer Close()`——这是位图池化纪律的核心：候选生成与打分是两个阶段，但所有权贯穿两阶段，谁生成谁负责释放。

## 一次操作里数据怎么变

一次带过滤 + BM25 的查询：`category = database AND year >= 2024`，关键词「vector」，集合共 100000 个对象：

| 阶段 | 数据形态 | 关键点 |
|---|---|---|
| 解析 | `propValuePair` 树：AND(category, year) | `docIDs` 把 LocalFilter 拆成两叶一内部节点 |
| 叶 1 | `docBitmap{category=database 的 8000 个 docID}` | `docBitmapInvertedMap` 从 Map 桶逐行 OrConc |
| 叶 2 | `docBitmap{year>=2024 的 6000 个 docID}` | `docBitmapInvertedRoaringSetRange` 按区间读 |
| 合并 | `docBitmap{交集 2000 个 docID}` | `resolveDocIDsAndOr` 的 `processDocIDs` 做位图 AND |
| 包装 | `BitmapAllowList{Bm: 2000 个 docID, release}` | `isDenyList` 为假，无需反转全集 |
| 打分 | `BM25F(filterDocIds=2000 条)` | `createTerm` 跳过不在 allow list 的帖子 |
| 返回 | Top-10 对象 + 分数 | 打分次数从 100000 压到约 2000 |

### limit 为什么不往过滤树里传

`extractPropValuePair` 之后 `docIDs(ctx, filter, className, 0)` 把 limit 固定为 0——源码注释举了一个反例：用户设 limit=1 且后续接向量搜索，若过滤阶段只保留 1 条，向量搜索永远只能看到那一条，无论它离查询向量多远。所以过滤要「全量候选」，截断留给下游打分/排序阶段。`DocIDsLimited` 虽提供 limit 参数，但那是给确实需要提前收窄的场景（如批量删除按 limit 找候选），不是默认查询路径。

### deny list 的代价在哪

`NotEqual`/`ContainsNone` 这类算子返回的位图存的是「被排除者」。若一个查询是 `NOT (category=database OR year>=2024)`，嵌套 OR 内部可能产生多层 deny 标记；`resolveDocIDsNot` 每层只翻转布尔，不碰位图内容。到了 `docIDs` 最外层，一次 `AndNotConc` 就把「全集减去被排除者」算出来。代价是借一个全集位图的内存（几万 docID 的压缩位图），换来的是逻辑简化——中间层完全不用关心自己是 allow 还是 deny。

### 桶策略与过滤速度

`StrategyRoaringSet`/`StrategyRoaringSetRange` 原生存位图，过滤几乎是零解码的位运算；`StrategySetCollection`/`StrategyMapCollection` 存的是键值对，需要 `RowReader` 逐行读出来再 `OrConc`。这也是为什么过滤字段推荐用能走 Roaring 的索引策略——同一份 `where` 条件，底层策略不同，候选生成成本差一个数量级。

### 慢查询日志的可观测性

过滤阶段记 `build_allow_list_took`、`allow_list_doc_ids_count`、叶节点的 `prop`/`operator`/`value`/`count`/`failed`/`strategy`；BM25 阶段记 `kwd_filter_size`、`kwd_method`、`kwd_time`；向量阶段记 `filters_build_allow_list_took`、`filters_ids_matched`。三组日志串起来，就能回答「过滤花了多久、压到多少候选、打分用了哪条路、总共多久」——这是 Weaviate 在缺少统一系统视图时，靠注解日志提供的最小可观测性。

## 关键取舍

**位图 versus docID 列表。** 位图让集合运算变成位操作，代价是稠密区间的内存占用与 `sroar` 压缩/解压的 CPU；docID 列表更直观但 AND/OR 归并要逐条合并。Weaviate 选位图，并用池化（`bitmapFactory` + `release`）把分配成本摊薄。

**过滤不限 limit versus 提前退出。** 默认路径不截断以防下游向量搜索失真，但叶节点 `limit > 0` 时按 cardinality 提前停读——把「全局不截断」与「单叶早停」放在两层，兼顾正确性与极端大候选的性能。

**deny 一次反转 versus 逐层处理。** 把 isDenyList 当标记向下传递、最外层统一反转，简化嵌套逻辑，代价是一次全集位图借用与差集运算。

**过滤与打分分离 versus  fused 单阶段。** 两阶段让 BM25 与向量搜索共享同一份候选，代价是要维护 allow list 的生命周期（Close 纪律）与两套接口（倒排搜索器产候选、BM25/向量消费候选）。

## 边界与常见误解

**误解一：以为过滤会直接调用 BM25 打分。** 纯过滤查询走 `Searcher.Objects`，只回读对象；只有 `keywordRanking != nil` 时 `ObjectList` 才把 allow list 交给 `BM25F`。过滤与打分是两个独立阶段。

**误解二：以为 allow list 是 docID 切片。** 它是 `BitmapAllowList` 包一个 `*sroar.Bitmap`，AND/OR 走位运算，迭代器是 `bitmapAllowListIterator` 而非切片遍历。

**误解三：以为 NOT 算子立即算全集差。** `resolveDocIDsNot` 只翻转 `isDenyList` 标记，真正的 `AndNotConc` 在 `docIDs` 最外层只做一次。

**误解四：以为过滤会按查询 limit 截断候选。** `docIDs` 固定 limit=0；若提前截到 limit=1，后续向量搜索只能看到那一条，不论距离远近。

**误解五：以为所有桶策略走同一条位图路径。** `docBitmap` 按 `Strategy()` 分派五种处理函数，geo 另走外部索引；不支持的策略直接报错。

**误解六：以为过滤后的 allow list 用完就扔。** 它来自 `bitmapFactory` 池，`Objects`/`ObjectVectorSearch` 都 `defer Close()` 归还；不还会污染后续查询。

**误解七：以为 BM25 会把过滤条件写进分数公式。** 过滤只限制哪些 docID 有资格打分，`idf`/`tf`/长度归一公式里没有过滤项；过滤前后分数公式完全一致。

**误解八：以为 `DocIDsLimited` 是默认查询入口。** 默认 `DocIDs`/`docIDs` 不设 limit；`DocIDsLimited` 是给需要提前收窄的特殊路径用的。

**误解九：以为 `docBitmap` 的 `release` 总是 noop。** `newDocBitmap()` 用 noop，但行读取器首行接管位图会带来真实 release；`docIDs` 反转 deny list 时也会调 `dbm.release()` 先还原位图再借全集位图。

**误解十：以为嵌套过滤的每层都按自己的 limit 截断。** `resolveDocIDsAndOr` 强制 limit=0 并注释说明：否则每层各自截断，合并后可能不足 limit 条。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `adapters/repos/db/inverted/searcher.go` | `DocIDs` / `docIDs` | 过滤入口：产 allow list、统一反转 deny list |
| `adapters/repos/db/inverted/searcher.go` | `Objects` / `objectsByDocID` | 纯过滤路径：候选迭代器 → 对象回读 |
| `adapters/repos/db/inverted/prop_value_pairs.go` | `resolveDocIDs` / `resolveDocIDsAndOr` | 表达式树递归求值、AND/OR 并发归并 |
| `adapters/repos/db/inverted/searcher_doc_bitmap.go` | `docBitmapInvertedSet` 等 | 五种桶策略的位图生成与 limit 早停 |
| `adapters/repos/db/inverted/bm25_searcher.go` | `BM25F` / `createTerm` | 拿 allow list 只在候选上打分 |
| `adapters/repos/db/shard_read.go` | `buildAllowList` / `ObjectVectorSearch` | 过滤候选在 BM25 与向量路径的共用 |
| `adapters/repos/db/helpers/allow_list.go` | `BitmapAllowList` | 位图包装成 AllowList 接口与池化释放 |

## 参考

- [Weaviate 文档：过滤（where filters）](https://docs.weaviate.io/weaviate/search/filters)：从用户视角看 where 表达式、算子与嵌套过滤语义。
- [Weaviate 源码：inverted searcher](https://github.com/weaviate/weaviate/tree/main/adapters/repos/db/inverted)：`Searcher`、`propValuePair` 与位图归并的权威实现。
- [RoaringBitmap 论文与实现](https://roaringbitmap.org/)：压缩位图的集合运算与 Weaviate 使用的 sroar 变体背景。

## 与主核 / AI 的关系

「先过滤出候选、再对候选打分」是检索系统的通用两阶段骨架：过滤用便宜的集合运算缩小空间，打分用昂贵的模型在小区间里精排。给 AI 应用设计时有三条直接启示：其一，候选集合要用支持高效集合运算的表示（位图、倒排、向量索引的 allow list），别用逐条列表；其二，过滤与打分解耦后能共享给多条下游（BM25、HNSW、聚合），但必须显式管理中间表示的所有权（这里的 `Close()` 纪律）；其三，何时截断是个语义决策——默认不截断是为了不破坏向量搜索的召回，把 limit 放在下游打分阶段才安全。主核的索引扫描与过滤下推同样是这套思路，差别只在 Weaviate 用位图、主核用元组可见性与索引条件。

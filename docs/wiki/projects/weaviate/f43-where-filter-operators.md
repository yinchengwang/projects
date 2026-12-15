---
project: weaviate
feature: where-filter-operators
title: 过滤器：WhereFilter 操作符与嵌套逻辑
page_type: feature
schema_version: 2
refs:
  - path: entities/models/where_filter.go
    symbols: [WhereFilter, Operands, Operator, Path, ValueText, ValueInt]
  - path: entities/filters/filters.go
    symbols: [Operator, OnValue, OperatorAnd, OperatorOr, OperatorNot, ContainsAny, ContainsAll, ContainsNone, LocalFilter, Value]
  - path: adapters/repos/db/inverted/searcher.go
    symbols: [Searcher, DocIDs, DocIDsLimited, docIDs, extractPropValuePair]
  - path: adapters/repos/db/inverted/prop_value_pairs.go
    symbols: [propValuePair, resolveDocIDs, resolveDocIDsAndOr, resolveDocIDsNot, fetchDocIDs, readFromBucket, getBucketName, processDocIDs]
  - path: adapters/repos/db/inverted/searcher_doc_bitmap.go
    symbols: [docBitmap, docBitmapInvertedRoaringSet, docBitmapInvertedSet, docBitmapInvertedMap, docBitmapGeo]
  - path: adapters/repos/db/helpers/allow_list.go
    symbols: [AllowList, BitmapAllowList, NewAllowListCloseableFromBitmap]
  - path: adapters/repos/db/shard_read.go
    symbols: [buildAllowList, ObjectVectorSearch]
---

# 过滤器：WhereFilter 操作符与嵌套逻辑

## 先讲个场景

你在 Weaviate 里写一条看起来很普通的过滤：`where: {operator: And, operands: [{path: ["year"], operator: GreaterThan, valueInt: 2020}, {path: ["category"], operator: Equal, valueText: "AI"}]}`。你预期它先挑出 2020 年以后的文档、再挑出分类是 AI 的文档、然后取交集。引擎确实这么做了，但它并不是"逐条文档判断两个条件"——它把 `year > 2020` 求成一枚位图、把 `category == "AI"` 求成另一枚位图，然后在位图上做 `And`。你换一个 `Or`，它做位图 `Or`；你在外面再套一层 `Not`，它不立刻取反，而是翻一个 `isDenyList` 标记，等整棵树求完再统一反转一次。

三件事会让你意外。第一，`And`/`Or`/`Not` 和 `Equal`/`GreaterThan` 不是同一类东西：前者是逻辑组合，没有自己的值；后者是叶子条件，必须落到某个属性的倒排桶上。源码用 `Operator.OnValue()` 把这两类分开，走完全不同的分支。第二，比较操作符并不总走同一种桶：`year > 2020` 走的是 `RoaringSetRange` 桶，`category == "AI"` 走的是 filterable 桶；如果属性只开了 `indexSearchable` 而没开 `indexFilterable`，等值会回退到 searchable 桶。第三，如果你过滤的属性压根没建索引，查询不是"慢慢扫一遍"，而是直接报错 `bucket for prop X not found - is it indexed?`——这一点和很多数据库的"回退全表扫"直觉相反。这一页沿 `WhereFilter` → `LocalFilter` → `propValuePair` 求值树，把过滤到底怎么变成候选位图讲清楚。

<figure class="wiki-viz" data-viz="weaviate-wherefilter-eval-tree" data-kind="tree-ops" data-title="嵌套 And/Or/Not 过滤表达式逐层求值为位图"></figure>

## 一句话职责

`WhereFilter` 是 wire 层的过滤树（每个节点带 `Operator`、`Path`、`Operands` 与某种 `Value*`），它被解析成内部的 `filters.LocalFilter` → `propValuePair` 求值树；`inverted.Searcher.DocIDs` 对这棵树做后序遍历：叶子的值条件从对应 LSM 倒排桶读出 docID 位图，`And`/`Or` 把子位图按批归并，`Not` 只翻转 `isDenyList` 标记，最后统一反转成 `helpers.AllowList`（底层 `BitmapAllowList`）交给向量或倒排搜索当白名单。

## 机制是什么

### 它解决什么

**第一，把"过滤"这件事从逐条判断变成集合运算。** 如果按文档逐条求值，一百万条文档每个条件都要扫一遍，`And`/`Or` 的嵌套会让成本线性叠加。Weaviate 的做法是把每个叶子条件直接映射成一枚 docID 位图——倒排索引里"值 → docID 集合"本来就是现成的，读出来就是位图——然后组合条件变成位图的与/或/差。压缩位图（sroar）让这些运算在内存里非常便宜，这也是 `helpers.AllowList` 底层必须是位图而不是 `[]uint64` 的原因。

**第二，把嵌套逻辑表达成树而不是扁平列表。** `WhereFilter` 的每个节点都可以有 `Operands []*WhereFilter`，`And`/`Or` 的节点把子节点挂在 `Operands` 下，`Not` 只有一个子节点。这种递归结构让" `(A>1 OR B<2) AND NOT C==3` "这类表达式自然对应一棵树。内部 `propValuePair` 保留了同样的树形（`children []*propValuePair`），因此求值就是一次后序遍历：先算孩子，再合并。

**第三，把"允许"和"拒绝"统一成一种中间表示。** `Not` 并不真的把位图取反——那样需要知道全集，代价高且在多租户/分片下全集边界模糊。源码的做法是给 `docBitmap` 加一个 `isDenyList` 布尔：`Not` 只是 `dbm.isDenyList = !dbm.isDenyList`。它们像标记一样在树里传播，`And`/`Or` 合并时按 De Morgan 定律处理四种组合，直到 `Searcher.docIDs` 的最后一步才用 `universe.AndNotConc(dbm.docIDs, ...)` 一次性反转成真正的允许位图。源码注释明确说这是"invert once at the end"，避免嵌套 `Not` 反复反转。

### 它不解决什么

**不为没有索引的属性提供扫描兜底。** `readFromBucket` 在 `getBucketName()` 返回空字符串或桶不存在时直接报错。也就是说过滤性能差异的来源不是"快路 vs 扫描慢路"，而是"不同索引桶策略 vs 直接拒绝"。想让某属性可过滤，必须在模式里打开 `indexFilterable`（或 `indexRangeable` / `indexSearchable`）并重建索引。

**不保证 `Not` 的结果一定高效。** `Not` 最终要构造全集再做差集（bitmap 的 `AndNotConc`），全集的大小与分片数据量相关。窄条件套 `Not` 会得到一枚几乎覆盖全集的允许位图——此时后续向量搜索的候选池反而很大。

**不把 limit 下推到每个子树。** `resolveDocIDsAndOr` 显式把子条件的 limit 设为 0（无限制），注释写明原因：若每个子条件各自截断到 limit，合并后可能不足 limit 条。只有叶子 `fetchDocIDs` 才把 limit 传给桶读取，用于提前停止。

### 上下游是谁

- **入口**：GraphQL 的 `common_filters` 与 REST/gRPC 的 where 解析把 `models.WhereFilter` 转成 `filters.LocalFilter`（`Root *Clause`），放进 `dto.GetParams.Filters`。
- **构建**：`Searcher.extractPropValuePair` 做类型分派的树构建，把 `Clause` 转成 `propValuePair`，并为每个节点标注 `hasFilterableIndex` / `hasRangeableIndex` / `hasSearchableIndex`。
- **求值**：`propValuePair.resolveDocIDs` 递归求位图，`docBitmap` / `processDocIDs` / `mergeDocIDs` 负责归并。
- **下游**：`Searcher.DocIDs` 把最终位图包成 `helpers.AllowList`，由 `Shard.buildAllowList` 交给 `ObjectVectorSearch`（f41）或倒排搜索的候选生成（f39）。

<figure class="wiki-viz" data-viz="weaviate-wherefilter-bitmap-state" data-kind="collection-state" data-title="过滤求值中间位图的集合状态变化"></figure>

## 数据结构长什么样

### `WhereFilter`：wire 层的递归节点

`entities/models/where_filter.go` 里 `WhereFilter` 的关键字段是 `Operands []*WhereFilter`（子节点）、`Operator string`（枚举值：`And`/`Or`/`Equal`/`Like`/`NotEqual`/`GreaterThan`/`GreaterThanEqual`/`LessThan`/`LessThanEqual`/`WithinGeoRange`/`IsNull`/`ContainsAny`/`ContainsAll`/`ContainsNone`/`Not`）以及一组按类型分列的 `Value*` 字段：`ValueText`、`ValueInt`、`ValueNumber`、`ValueBoolean`、`ValueDate`、`ValueGeoRange`，各有对应的数组版本。Swagger 无法表达"一种值类型"的联合，所以源码用十几个互斥字段并存——解析时只填其中一个。`Validate()` 只校验 `Operands` 递归合法、`Operator` 在枚举内、geo range 合法；值的类型一致性在更深一层处理。

### `filters.Operator` 与 `OnValue()` 的分类

内部枚举 `filters.Operator` 用 `iota + 1` 从 1 开始编号，包含全部 15 个操作符。`OnValue()` 是最重要的方法：它返回 `true` 的只有十一类"值操作符"（六个比较/等值、`WithinGeoRange`、`Like`、`IsNull`、三个 Contains），返回 `false` 的只有 `Or`/`And`/`Not` 三个逻辑操作符。这个布尔直接决定 `resolveDocIDs` 走哪条路：`OnValue()` 为真就 `fetchDocIDs` 从桶里读位图，为假就按 `children` 数量走 `resolveDocIDsAndOr` 或 `resolveDocIDsNot`。`IsContains()` 再单独把三个 Contains 挑出来，用于批量键路由。

### `propValuePair`：内部求值树的节点

`adapters/repos/db/inverted/prop_value_pairs.go` 的 `propValuePair` 字段包括 `prop`（属性名）、`operator`、`value []byte`（预编码的倒排键）、`children []*propValuePair`、`hasFilterableIndex` / `hasSearchableIndex` / `hasRangeableIndex` 三个索引能力标记、`nested`（嵌套对象路径信息）、`Class`（模式引用）以及 `containsKeys`（批量 Contains 的预编码键列表）。`value` 是 `[]byte` 而不是 `interface{}`，因为倒排桶的键就是字节串——等值比较在构建期就把值编码成桶键，求值期直接拿它去读。geo 过滤是唯一例外，走 `valueGeoRange`。

### `docBitmap` 与 `isDenyList`

`docBitmap` 持有一枚 `*sroar.Bitmap`、`release` 释放函数与 `isDenyList` 标记。允许列表与拒绝列表用同一个结构表示，靠标记区分。`Searcher.docIDs` 的最后一步是关键：`if dbm.isDenyList`，就从 bitmapFactory 借一枚全集位图，做 `universe.AndNotConc(dbm.docIDs, ...)` 得到真正的允许集，然后释放原位图；否则直接把 `dbm.docIDs` 包成 `NewAllowListCloseableFromBitmap`。这个"延迟一次反转"的设计既省掉了子树反复取全集的开销，也让嵌套 `Not` 的 De Morgan 化简只需翻标记。

### `helpers.AllowList` 接口

`AllowList` 暴露 `Insert`、`Contains`、`Iterator`、`Len`、`Min`、`Max`、`Truncate`、`Close` 等方法；默认实现 `BitmapAllowList` 把 `Bm *sroar.Bitmap` 公开出来，注释说明这是为了让关键词检索能直接与别的位图求交。过滤求值结束时交出的就是这么一个对象，它的生命周期由 `release` 回调管理，`Shard.ObjectVectorSearch` 在所有分片搜索完成后调 `allowList.Close()`。

### `Value` 的反序列化规范化

`entities/filters` 的 `Value` 除了 `Value interface{}` 与 `Type schema.DataType`，还藏着一个 `containsKeys containsKeysCache` 缓存字段，注释写明"只有 Contains 把多个值变成键，其它操作符每个分片编码一个键"。它的 `UnmarshalJSON` 会在反序列化时做类型修正：JSON 数字一律先解成 `float64`，若 `Type` 是 `DataTypeInt` 就转成整数——否则从 wire 来的 `valueInt: 2020` 会以浮点形态流进桶键编码，和写入时用整数编码的键对不上。这个细节说明"值的类型"不只在 `WhereFilter` 的字段名里表达，还要靠 `Type` 字段在反序列化后重新对齐。

<figure class="wiki-viz" data-viz="weaviate-wherefilter-index-routing" data-kind="flow-chart" data-title="操作符按属性索引能力选择倒排桶、回退桶或报错"></figure>

## 怎么实现的

### 第 1 步：从 Clause 构建求值树

`Searcher.extractPropValuePair` 是入口：它先 `getClass` 拿模式，再把 `Clause` 交给 `buildPropValuePair` 按类型分派构建，最后做一次后序遍历，把同根子树在 `And` 节点处归组。构建期就为每个节点填好三个索引能力标记：filterable 来自 `HasFilterableIndex(prop)`（并在 `isFallbackToSearchable()` 为真时关掉），rangeable 来自 `s.hasUsableRangeableIndex(prop)`，searchable 来自 `HasSearchableIndex(prop)`。若三者全无，`buildPropValuePair` 直接拒绝——这是"没有索引就报错"的第一道闸。

### 第 2 步：后序遍历求值

`docIDs` 调 `pv.resolveDocIDs(ctx, s, 0)`。它先查 context 是否取消，然后依次判断：带 `containsKeys` 走批量 Contains 快路；`nested.isWithinRootSubtree` 走嵌套子树求值；`nested.isNested` 且是 `IsNull` 或值操作符走嵌套分支；否则 `operator.OnValue()` 为真就 `fetchDocIDs`。逻辑操作符按子节点数分派：0 个报错、`And`/`Or` 1 个直接透传子节点结果、多个走 `resolveDocIDsAndOr`、`Not` 恰好 1 个走 `resolveDocIDsNot`。

### 第 3 步：叶子条件读倒排桶

`fetchDocIDs` 转 `readFromBucket`。它先对几个特殊内部属性做前置校验：属性长度需 `IndexPropertyLength`、`IsNull` 需 `IndexNullState`、时间戳需 `IndexTimestamps`，没开就在查询期报错。然后 `getBucketName()` 按能力与操作符选桶：rangeable 且操作符是四个比较符就选 rangeable 桶；filterable 选普通倒排桶；再回退到 rangeable 桶处理 `Equal`/`NotEqual`；searchable 作为最后回退；全都没有返回空串，由 `readFromBucket` 报 `bucket for prop X not found - is it indexed?`。geo 操作符是例外：桶可以为 nil，因为 geo 走外部二级索引。

### 第 4 步：按桶策略读位图

`Searcher.docBitmap` 按桶的 LSM 策略分派读取：`StrategySetCollection` → `docBitmapInvertedSet`，`StrategyRoaringSet` → `docBitmapInvertedRoaringSet`，`StrategyRoaringSetRange` → `docBitmapInvertedRoaringSetRange`，`StrategyMapCollection` 与 `StrategyInverted` → `docBitmapInvertedMap`，`WithinGeoRange` → `docBitmapGeo`。以 `docBitmapInvertedRoaringSet` 为例，它用 `RowReaderRoaringSet` 按预编码的 `pv.value` 逐行读，第一枚位图直接接管、后续用 `OrConc` 并发并集；传了 limit 时，位图基数达到 limit 就提前停。慢查询日志在这里记录 `prop`、`operator`、`value`（截断到 `LogMaxStringChars`）、`count` 与策略名。

### 第 5 步：And/Or 的批量归并

`resolveDocIDsAndOr` 用两个 channel：`dbmCh` 缓冲最多 32 个子结果，`resultCh` 收归并结果。子条件按预算并行求值（预算 ≤1 时退化成主 goroutine 串行），每个子结果送进 `dbmCh`；另起一个 goroutine 跑 `processDocIDs`，它按 32 个一批把位图喂给 `mergeDocIDs`。归并函数在 `And`/`Or` 下结合 `isDenyList` 按 De Morgan 定律选择 `And`/`Or`/`AndNot`——源码注释列了四种组合：两个 deny 的 `And` 变成 `!(A or B)`、两个 deny 的 `Or` 变成 `!(A and B)`、一 deny 一 allow 分别变成 `B.AndNot(A)` 与 `denylist A.AndNot(B)`。

### 第 6 步：Not 只翻标记

`resolveDocIDsNot` 先要求恰好一个子节点，求出子位图后只做 `dbm.isDenyList = !dbm.isDenyList`，不分配新位图、不算全集。这意味着连续两层 `Not` 会把标记翻回去，等价于没有 `Not`——这正是逻辑上 correct 的结果，而且代价只是两次布尔翻转。真正的取反被推迟到 `docIDs` 的最后一步，那里才借全集做 `AndNotConc`。

### 第 7 步：构建 AllowList 并释放

`docIDs` 拿到最终 `docBitmap` 后，按 `isDenyList` 决定是否反转，然后 `helpers.NewAllowListCloseableFromBitmap(docIDs, release)` 把位图与释放回调包成 `AllowList`。`Shard.buildAllowList` 拿到它后还要串上 `WithTokenizationResolver` 与 `WithBatchedContainsEnabled` 两个配置，再交给向量搜索或倒排搜索；用完由调用方 `Close()`。这条释放链很重要：位图可能来自 bitmapFactory 的池，不归还会导致后续查询借不到位图。

### 第 8 步：limit 与预算的处理

`DocIDs` 与 `DocIDsLimited` 的差别只在是否给 `docIDs` 传 limit：前者传 0（不限），后者传 `max(0, limit)`。源码注释给了理由：若把 limit 传给嵌套子条件，每个子条件各自截断，合并后可能不足 limit 条。注释还举了极端例子——用户设 limit=1 又跟一次向量搜索，若 allowList 先被截到 1 条，向量搜索就没有意义了。并发预算通过 `concurrency.CtxWithBudgetIfAbsent(ctx, GOMAXPROCSx2)` 注入，归并阶段再用 `BudgetFromCtxCapped(ctx, SROAR_MERGE)` 限制并度。

## 一次操作里数据怎么变

一次 `(year > 2020) AND NOT (category == "AI")`、`limit = 10` 的过滤：

| 阶段 | 数据结构 | 关键点 |
|---|---|---|
| wire | `WhereFilter{Operator:"And", Operands:[year条件, Not节点]}` | 树形，值字段互斥 |
| 内部 | `LocalFilter{Root: Clause{Operator:OperatorAnd, Operands:[...]}}` | 逻辑与值操作符分流 |
| 求值树 | `propValuePair{operator:And, children:[叶子, Not节点]}` | 节点带索引能力标记 |
| 左子树 | `docBitmap{year>2020 的 docID 位图, isDenyList:false}` | rangeable 桶读出 |
| 右子树 | `docBitmap{category==AI 位图, isDenyList:true}` | Not 只翻标记 |
| 归并 | `left.AndNot(right)` → allowlist | De Morgan 化简 |
| 结果 | `BitmapAllowList{Bm: 允许集}` | 交给向量/倒排搜索 |

### 为什么 Not 不立即取反

假设全集有一百万条，`category == "AI"` 命中十万条。`Not` 若立即取反就要构造九十万条的允许位图；在嵌套 `And`/`Or` 里，这个大位图还要参与多次归并。源码选择只翻 `isDenyList` 标记，让 `And`/`Or` 在合并时按 De Morgan 定律处理，直到最后才用一次 `AndNotConc` 得到允许集。两次 `Not` 相消也只花两次布尔翻转。这是"延迟计算 + 代数化简"在过滤求值里的直接应用。

### 两个条件走不同桶的速度差

`year > 2020` 走 `RoaringSetRange` 桶——它把 docID→数值反转成"按位分桶的位图"，区间查询靠位剪枝；`category == "AI"` 走 filterable 的 `RoaringSet`/`Set`/`Map` 桶——直接按键读 docID 列表。两者都是位图快路，但底层 LSM 策略不同，读放大与内存占用不同。真正的"慢"出现在属性没建索引时：查询直接报错而不是扫描，用户必须改模式重建索引。理解这一点，才不会把"同条件速度差"误归因为"有无扫描兜底"。

### 一个被 limit 坑过的边界

`resolveDocIDsAndOr` 把子条件的 limit 强制设为 0。假设 `A` 命中 5 条、`B` 命中 7 条、`limit=10`，`A OR B` 应该有 12 条候选（去重后可能少些）。若把 limit=10 下推给每个子树，`A` 得到 5 条、`B` 得到 7 条，合并后仍不足 10 条就被截断——分页结果会凭空变少。源码注释用这个场景解释了为什么嵌套过滤必须"先算全、再截断"。

### 从位图到最终结果的完整时序

把上面几步连起来看：`Shard.buildAllowList` 拿到 `AllowList` 后，先调 `WithTokenizationResolver`（把属性分词方式传给 Contains 的键编码）与 `WithBatchedContainsEnabled`（决定是否走批量 Contains 快路），再交给 `ObjectVectorSearch`。后者把位图传进 `SearchByVector`：位图小到 `flatSearchCutoff` 以下就遍历位图候选暴力打分，否则在 HNSW 图上按位图过滤邻居。搜索完成后 `allowList.Close()` 释放位图。整条链路里，过滤只求值一次、结果被向量搜索与后续的倒排打分共用——这也是 f39 里"过滤先出候选位图、打分只对候选做"的同一份机制，区别只在于 f43 讲的是位图怎么算出来，f39 讲的是算出来后怎么被消费。

## 关键取舍

**位图而非逐条判断。** 用 sroar 压缩位图承载候选集，集合运算在内存里完成；代价是必须为每个可过滤属性预先建倒排桶，未建索引直接报错。

**Not 延迟反转。** 用 `isDenyList` 标记配合 De Morgan 合并，避免子树反复构造全集；代价是 `docBitmap` 多一个状态维度，合并函数要处理四种 allow/deny 组合。

**子树 limit 强制为 0。** 保证嵌套过滤的合并结果完整；代价是子条件可能读出比最终 limit 多得多的候选，靠 sroar 的低内存占用消化。

**按桶策略分派读取。** 同一个操作符在不同 LSM 桶上走不同 reader，充分利用每种策略的物理布局；代价是 `docBitmap` 里有一个按策略分派的 switch，新增策略要同步扩展。

## 边界与常见误解

**误解一：以为没有索引的属性会被"扫描兜底"。** 源码在 `getBucketName()` 返回空或桶不存在时直接报 `bucket for prop X not found - is it indexed?`，不扫描。

**误解二：以为 `Not` 会立刻把结果位图取反。** 它只翻 `isDenyList` 标记，真正取反推迟到 `docIDs` 最后一步的 `AndNotConc`，中间按 De Morgan 定律合并。

**误解三：以为 `And`/`Or` 和 `Equal`/`GreaterThan` 是同类操作符。** `OnValue()` 把它们分成两类：逻辑操作符走树合并，值操作符走桶读取。

**误解四：以为比较符和等值符走同一种桶。** `GreaterThan` 等四个比较符优先走 rangeable 桶；`Equal`/`NotEqual` 在没有 filterable 时也能回退到 rangeable；只有 filterable 才走普通倒排桶。

**误解五：以为 limit 会下推到每个子条件。** `resolveDocIDsAndOr` 显式把子条件 limit 设为 0，避免合并后不足 limit 条。

**误解六：以为 `WithinGeoRange` 和其他操作符一样读倒排桶。** 它走 `docBitmapGeo` 外部二级索引，且允许桶为 nil。

**误解七：以为 `WhereFilter` 的十几个 `Value*` 字段可以同时填。** Swagger 无法表达联合类型，解析时只填一个；填多个的语义未在源码里定义。

**误解八：以为 `ContainsAny`/`All`/`None` 逐值发查询。** 带 `containsKeys` 的叶子走 `fetchContainsBatch`，把所有键折叠进一次一致视图读取，并且用预算控制 fold 并发。

**误解九：以为过滤结果一定会变小。** `Not` 一个窄条件会得到接近全集的允许位图，后续向量搜索的候选池反而很大。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `entities/models/where_filter.go` | `WhereFilter` / `Operands` | wire 层递归过滤树 |
| `entities/filters/filters.go` | `Operator` / `OnValue` | 逻辑与值操作符的分类 |
| `adapters/repos/db/inverted/searcher.go` | `DocIDs` / `docIDs` / `extractPropValuePair` | 树构建与求值入口、末尾反转 |
| `adapters/repos/db/inverted/prop_value_pairs.go` | `resolveDocIDs` / `resolveDocIDsAndOr` / `resolveDocIDsNot` | 后序遍历、And/Or 归并、Not 翻标记 |
| `adapters/repos/db/inverted/prop_value_pairs.go` | `getBucketName` / `readFromBucket` | 按索引能力选桶，无索引报错 |
| `adapters/repos/db/inverted/searcher_doc_bitmap.go` | `docBitmap` / `docBitmapInvertedRoaringSet` | 按 LSM 策略读位图 |
| `adapters/repos/db/helpers/allow_list.go` | `AllowList` / `BitmapAllowList` | 最终候选位图白名单 |
| `adapters/repos/db/shard_read.go` | `buildAllowList` | 把过滤位图接入分片搜索 |

## 参考

- [Weaviate 文档：where filters](https://docs.weaviate.io/weaviate/search/filters)：从用户视角看 Operator、Path 与嵌套 operands 的写法。
- [Roaring Bitmap 论文：Consistently faster and smaller compressed bitmaps](https://arxiv.org/abs/1603.07486)：sroar 位图集合运算高效的原因。
- [Weaviate 源码：inverted searcher](https://github.com/weaviate/weaviate/tree/main/adapters/repos/db/inverted)：`propValuePair` 求值树的权威实现。

## 与主核 / AI 的关系

过滤是 agent 检索里最常见的"结构化约束"：时间范围、租户、标签、权限都要在召回阶段就生效。这一页给 AI 工程三条可迁移经验。其一，**把约束变成集合而不是谓词**——先求出 docID 位图再让向量搜索只在位图内游走，是过滤向量检索的主流骨架，主核的多模态检索也遵循这个模式。其二，**逻辑运算可以用代数化简推迟物化**——`Not` 只翻标记、最后统一反转，说明"先标记后计算"能把嵌套逻辑的成本压到一次全集差集，适合在多层权限过滤里复用。其三，**索引能力要在写入前规划**——Weaviate 对未索引属性直接报错而非扫描兜底，提醒系统设计者把"哪些字段可过滤"当作模式的一部分，而不是查询时碰运气；agent 在构造过滤条件时应先确认字段已建索引，否则查询会直接失败。

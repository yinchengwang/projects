---
project: weaviate
feature: nested-object-search
title: 嵌套对象搜索：嵌套属性的倒排与递归规划
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/inverted/objects_nested.go
    symbols: [HasNestedFilterableIndex, HasNestedSearchableIndex, HasNestedRangeableIndex, HasAnyNestedInvertedIndex, collectNestedIndexConfig, nestedIndexConfig, analyzeNestedProp]
  - path: adapters/repos/db/inverted/nested/keys.go
    symbols: [ValueKey, PathPrefix, IdxKey, IdxKeyPrefix, hashSize]
  - path: adapters/repos/db/inverted/nested/bitmap.go
    symbols: [Encode, DecodeRootIdx, DecodeLeafIdx, DecodeDocID, MaskRootLeaf, BitmapOps, CrossLeafCopresenceAll, AndAllMaskLeaf]
  - path: adapters/repos/db/inverted/searcher_nested.go
    symbols: [extractNestedProp, buildNestedFilterPair, buildNestedTextFilterPair, FindLeaf, ParseIndexedPath]
  - path: adapters/repos/db/inverted/prop_value_pairs_nested.go
    symbols: [nestedInfo, isNested, isWithinRootSubtree, arrayIndices, resolveNestedSubtree, resolveNestedSubtreeGroup, fetchNestedDocIDs, MaskRootLeaf, CrossLeafCopresenceAll]
  - path: adapters/repos/db/inverted/searcher_nested_plan_recursive.go
    symbols: [recPlanNode, recGroupNode, recSplitNode, recOrNode, recNotNode, recPlanBuilder, buildPlan, naturalLCA, buildOrAtScope, buildNotAtScope]
  - path: adapters/repos/db/inverted/searcher.go
    symbols: [extractPropValuePair, buildPropValuePair, NestedFilteringEnabled, NestedFilteringDisabledError]
---

# 嵌套对象搜索：嵌套属性的倒排与递归规划

## 先讲个场景

你在 Weaviate 里存了一类 `Company` 对象，其中 `addresses` 是 `object[]`，每个地址里又有 `city`、`postcode` 与 `tires[].width` 这类子属性。你想查"存在某一个地址，它的城市是 Berlin 且邮编是 10115"——注意这里的关键不是"某地址城市是 Berlin、另一个地址邮编是 10115"，而是**同一个地址元素**同时满足两个条件。如果按顶层属性那样把 `city=Berlin` 和 `postcode=10115` 各求一枚 docID 位图再相交，凡是有两个不同地址分别满足一个条件的公司也会被召回，结果就错了。

Weaviate 的嵌套过滤用一套"位置感知"的办法解决这个问题。写入时，分析器不再给每个属性生成"词 → docID 集合"，而是给每个嵌套路径生成 `hash12(path) + 分析值` 作键、值是一组 64 位位置编码：`root_idx(14) | leaf_idx(14) | docID(36)`，其中 root_idx 是顶层数组里的第几个元素，leaf_idx 是该元素内部深度优先编号的子位置。查询时，`extractNestedProp` 沿点分路径找到叶属性、把值编码成同样的键，读回位置位图；`resolveNestedSubtree` 把"同一元素内 AND"的条件分组，经递归规划器 `recPlanBuilder` 生成以 `recGroupNode`/`recSplitNode` 为主的计划树（`recOrNode`/`recNotNode` 目前只在单测构造验证，生产 planner 尚未产出），执行器在位置位图上做"同 root、同 leaf"的运算，最后用 `MaskRootLeaf` 把 root 与 leaf 位清零，只剩 docID。整条链路比普通过滤多了一层"位置"维度，也多了一次"先内层命中、再回填外层对象"的两遍走。这一页就沿写入与查询两条线，把这条链路逐段拆开。

## 一句话职责

嵌套对象搜索把 `object`/`object[]` 属性的每个叶路径单独建倒排描述符（键为 `hash12(path)+值`，值为 `root|leaf|docID` 位置位图），查询时由 `Searcher.extractNestedProp` 递归解析点分/带 `[N]` 下标的路径、`recPlanBuilder` 按最近公共祖先把条件编成位置感知的递归计划，执行器先在位置上求同元素命中、再由 `MaskRootLeaf` 回填成外层 docID 位图交给上层搜索。

## 机制是什么

### 它解决什么

**第一，解决"同一元素内 AND"与"跨元素 AND"的区别。** 顶层过滤的位图只有 docID 一个维度，两个条件相交就是"这篇文档同时含两个值"。嵌套数组里文档含多个元素，必须区分"同一元素同时满足"和"不同元素各满足一个"。源码用位置编码里的 root_idx 与 leaf_idx 保留元素边界：`AndAllMaskLeaf` 把两枚位置位图先按 leaf 位掩码求交，过滤掉不同 leaf 的组合；`CrossLeafCopresenceAll` 则做更宽松的 (root,docID) 共现判断，容忍同一元素内不同子 leaf 的命中。这两种运算的并存在 `BitmapOps` 里，正是为了处理"同一对象元素内、不同子路径"的相关性。

**第二，让每个嵌套叶路径拥有独立的倒排描述符。** `collectNestedIndexConfig` 深度遍历 `NestedProperty` 树，为每个原始类型叶子产出一条 `nestedIndexConfig{filterable, searchable, rangeable}`；`analyzeNestedProp` 调 `invnested.AssignPositions` 为每个值分配 root/leaf 位置，再经 `analyzeNestedValue` 写成 `NestedValue`。键由 `hashKey(path, analyzedValue)` 生成——12 字节 xxh3-128 截断前缀加分析值，既避免长路径占桶键，又把不同路径的值隔开。源码注释给了碰撞概率估算：10^10 个不同路径下约有 10^-12 的生日碰撞概率，对真实模式规模有充足余量。

**第三，把递归规划与执行分离。** `propValuePair` 树里，叶子节点带 `nestedInfo{isNested:true, relPath:"..."}`，同一根属性下的相关条件被包进 `isWithinRootSubtree:true` 的 AND 组节点。`recPlanBuilder.buildPlan` 把这些节点编成四类计划节点：`recGroupNode`（在某个 LCA 范围内做同元素 AND）、`recSplitNode`（按数组下标拆分分支）、`recOrNode`、`recNotNode`。计划节点带 `lcaPath()`，执行时知道"在哪一层元素范围内比较位置"。这种"先规划成树、再执行树"的两遍走让 `arr[N]` 下标约束、NOT 提升、多 token 文本 AND 都能在同一套节点类型里表达。

### 它不解决什么

**不是默认开启的能力。** `NestedFilteringEnabled()` 由环境变量 `EnvNestedFilteringPreview` 控制，明确标记为 preview；写入侧 `objects.go` 与查询侧 `searcher.go` 都先查这个开关，关闭时写入静默跳过嵌套分析、查询直接返回 `NestedFilteringDisabledError()`。测试文件普遍在 `init()` 里设该环境变量，说明它尚未进入默认路径。任何依赖此机制的页都必须注明开关，不能当成无条件可用。

**不提供完整的 ANY/ALL/NONE 量词。** `fetchNestedIsNull` 的注释明确写：在显式量词落地之前，最接近"全称"的查询只有 `<prop> IS NULL`（根属性本身为空，文档级语义）；子属性的 IsNull 走"逐元素严格存在"的语义。也就是说，"所有地址都在 Berlin"这类查询在当前实现里无法用一句过滤表达——这是个重要的能力边界，不能把"任意元素满足"误当成"全部元素满足"。

**不对嵌套读应用用户 limit。** `fetchNestedDocIDs` 与 `resolveNestedSubtree` 的注释都强调：位置位图是 `(root|leaf|docID)` 元组，基数不是文档数，若在桶读时按位置数截断会提前短路、返回比请求更少的文档。用户 limit 只在 `MaskRootLeaf` 之后由外层迭代器（`DocIDsLimited → LimitedIterator`、`Objects → objectsByDocID`）施加。这是嵌套路径与普通倒排路径在 limit 处理上的关键差异。

**目前只完整支持 filterable 叶子。** `extractNestedProp` 只检查 `schema.IsNestedFilterable(leaf)`，rangeable/searchable 的嵌套过滤还是 TODO；`objects.go` 里也有 TODO 说嵌套写路径绕过了顶层 `indexFilterable`/`indexSearchable` 设置。所以"嵌套属性单独建倒排描述符"目前专指 filterable 描述符，别顺手声称支持嵌套 BM25 或范围查询。

### 上下游是谁

- **写入侧**：`Analyzer.Object` → `analyzeProps` 遇到 `object`/`object[]` 且开关打开时调 `analyzeNestedProp`（`objects.go` 的 `Preview gate`），产出 `[]NestedProperty`；`AssignPositions` 分配 root/leaf 位置；`objects.go` 把值写进 `BucketNestedValueFromPropNameLSM`、`_idx`、`_exists` 三类桶。
- **查询侧**：GraphQL where 的点分路径（可带 `[N]`）经 `Searcher.extractPropValuePair` → `buildPropValuePair` → `extractNestedProp`；解析出的 `propValuePair` 树交给 `resolveDocIDs` 的 `isNested` / `isWithinRootSubtree` 分支。
- **执行侧**：`resolveNestedSubtreeGroup` → `buildRecGroupExecutor` 生成 `recPlanNode` + 执行器；位图运算集中在 `nested.BitmapOps`，所有中间位图都带 `release()` 回调归还池缓冲。
- **出口侧**：`MaskRootLeaf` 后得到的 `docBitmap` 包成 `helpers.AllowList`，交给向量/倒排搜索；与 f43 的普通过滤汇合在同一条下游链路上。

<figure class="wiki-viz" data-viz="weaviate-nested-recursive-tree" data-kind="tree-ops" data-title="嵌套查询从外层路径拆解到内层递归规划再回填的树形推进"></figure>

## 数据结构长什么样

### 位置编码：一个 uint64 装三层坐标

`inverted/nested/bitmap.go` 用 64 位位置值：`root_idx(14) | leaf_idx(14) | docID(36)`，对应 `rootShift=50`、`leafShift=36`、`rootMask=0x3FFF`、`leafMask=0x3FFF`、`docMask=0x0000000FFFFFFFFF`。ROOT 与 LEAF 都是 1 起算（0 保留/非法），单对象视为只有一个元素的隐式数组（root_idx 恒为 1）。`Encode` 把三个字段按位宽掩码后打包，`DecodeRootIdx`/`DecodeLeafIdx`/`DecodeDocID` 分别解出三段。这个布局是整个"同一元素内 AND"的物理基础：位置相同意味着同一个 root 的同一个 leaf，位置不同就是不同元素或不同子位置。

### 桶键：hash12(path) + 值

`nested/keys.go` 的 `hashSize=12`，用 xxh3-128 的高 96 位做路径前缀。`ValueKey(path, analyzedValue)` 生成值桶键；`IdxKey(path, index)` 生成 `_idx` 元数据键（`hash12("_idx."+path) + BE16(index)`）；`ExistsKey` 同构地生成 `_exists` 键；`PathPrefix(path)` 只取前缀，供 `RowReaderRoaringSet` 按前缀扫描某路径下的全部条目。注释特别提醒 `IdxKeyPrefix` 对空路径的处理：根 LCA 迭代必须用 `IdxKeyPrefix("")` 而不是 `PathPrefix("_idx.")`，否则 Seek 落点与第一轮 HasPrefix 检查对不上，会漏掉所有条目。这是个很具体的实现坑，说明"路径不存在直接空返回"的背后还有前缀匹配的细节。

### `nestedInfo`：叶子与组节点的互斥标记

`prop_value_pairs_nested.go` 的 `nestedInfo` 有五个字段：`isNested`（叶子）、`relPath`（相对顶层属性的点分路径）、`isWithinRootSubtree`（同一根属性下的相关 AND 组）、`childrenFromTokenization`（多 token 文本产生的复合 AND）、`arrayIndices`（`arr[N]` 位置约束）。源码注释明确：`isNested` 与 `isWithinRootSubtree` 互斥——节点要么是叶子，要么是组，不会两者都是。叶子节点的 `prop` 是顶层属性名，`value` 是不带前缀的裸编码值，读出的位图含位置、需 strip 成 docID；组节点的所有子条件都要按位置做"同一元素"解析。

### 四类递归计划节点

`searcher_nested_plan_recursive.go` 定义 `recPlanNode` 接口，实现有四：`recGroupNode`（字段只有 `lca`/`here`/`subs`，在某个 LCA 范围内做同元素 AND）、`recSplitNode`（`lca` + `branches []recSplitBranch`，按数组下标拆分支）、`recOrNode`、`recNotNode`。前两者由 planner 实际产出；源码注释明确 `recOrNode` 与 `recNotNode` 目前"Not yet produced by the planner in production"，只由单元测试构造验证——所以别声称生产路径会生成这两类节点。`recPlanBuilder.buildPlan` 根据节点类型分派：`buildGroup` 处理同元素 AND，`buildOrAtScope`/`buildNotAtScope` 是 OR/NOT 的构建入口，`naturalLCA` 找出条件路径的最近公共祖先，`groupNeedsIdxLoop` 判断组是否需要按数组下标循环。`describePlan`/`describeLines` 方法能对计划树做文本描述，便于测试断言（集成测试里大量用 `describePlan` 输出对比预期结构）。这张计划树就是"递归规划"一词的实体：它把一棵 `propValuePair` 树翻译成一棵知道"在哪层元素上比较"的执行树。

### `BitmapOps`：池化的位置位图运算

`nested.BitmapOps` 把 `AndAll`、`AndNot`、`MaskLeaf`、`MaskRootLeaf`、`AndAllMaskLeaf`、`MaskLeafAnd`、`OrAll`、`CrossLeafCopresenceAll` 全部做成"返回结果位图 + release 回调"的形态，缓冲来自 `roaringset.BitmapBufPool`。注释说明动机：中间位图在热路径上不逃逸到堆，能显著降低 GC 压力。`IntersectsMaskedLeaf` 提供零分配的预检查——先判断条件是否可能在同一元素内共现，再决定要不要跑完整的逐元素求交。这些位图运算是"内层命中"的算术核心，外层对象只是最后 `MaskRootLeaf` 的结果。

<figure class="wiki-viz" data-viz="weaviate-nested-backfill-sequence" data-kind="sequence-diagram" data-title="内层位置命中先产出、外层对象位图后回填的跨层时序"></figure>

## 怎么实现的

### 第 1 步：写入时给每个叶路径分配位置

`analyzeNestedProp` 先 `HasAnyNestedInvertedIndex(prop)` 确认有任意嵌套索引配置，再 `invnested.AssignPositions(prop, value)` 对值做深度优先遍历：`walkObject` 处理对象元素、`walkNestedArray` 处理数组元素、标量数组元素各自获得 leaf_idx、有后代的对象元素继承后代位置。`collectNestedIndexConfig` 从模式侧得到每个叶路径的索引开关，`analyzeNestedValue` 按叶子的分词器把值切成分析项。最终 `NestedProperty{Values, Idx, Exists}` 把值与元数据交给写入路径落进三类桶。没有开关时 `objects.go` 静默跳过——这也是自审时要分清"机制存在"与"默认启用"的地方。

### 第 2 步：查询时沿路径解析到叶属性

`extractNestedProp` 用 `filnested.ParseIndexedPath(path)` 把 `addresses[1].city` 这样的路径拆成干净段与 `arr[N]` 下标数组；`FindLeaf(cleanRelSegs, prop.NestedProperties)` 沿模式树找到叶 `NestedProperty`，找不到就报 `nested path ...: ...`。`IsNull` 走专门的 `buildNestedIsNullPair`；其余按叶子类型分派：文本走 `buildNestedTextFilterPair`（按 tokenization 分词、可能 ASCII folding，多 token 产生多个 `propValuePair` 再做同元素 AND），原始类型走 `buildNestedPrimitiveFilterPair`。每个叶子 Pair 都带 `nestedInfo{isNested:true, relPath, arrayIndices}`，值编码成桶键时不含路径前缀（前缀由键生成函数加）。

### 第 3 步：把同根条件分组、按操作符分派

`resolveDocIDs` 遇到 `nested.isWithinRootSubtree` 走 `resolveNestedSubtree`，遇到 `nested.isNested` 且是 IsNull 或值操作符走嵌套分支。`resolveNestedSubtree` 先按操作符分派：OR/NOT/ContainsAny 直接走单组快路径（ planner 在 `buildOrAtScope`/`buildNotAtScope` 内部处理每子的 `arr[N]`）；AND 则 `groupChildrenByArrayIndicesKey` 按数组下标兼容性分组。零组报 `no condition groups`；一组走 `resolveNestedSubtreeGroup`；多组时若全部是根级约束就 `resolveMultiGroupDocIDLevelAnd`（各组独立求 docID 再 AND），否则 `resolveMultiGroupRootDocIDAnd`（各组保留 root+docID 位置，用 `CrossLeafCopresenceAll` 保证同一根元素包含每组各一个命中）。

### 第 4 步：递归规划器生成执行树

`resolveGroupRaw` 调 `buildRecGroupExecutor`，后者用 `recPlanBuilder.buildPlan` 把孩子编成计划节点。`buildGroup` 在同一 LCA 范围内收拢条件，`naturalLCA` 找路径的最近公共祖先，`buildOrAtScope`/`buildNotAtScope` 是 OR/NOT 在正确 Scope 上的构建入口，`groupNeedsIdxLoop` 决定要不要按数组下标逐个位置求值。计划节点带 `lcaPath()`，执行器据此知道比较的是哪个元素层。这一步是"两遍走"的第一遍：只规划，不真正读桶算分。

### 第 5 步：执行器在位置位图上求同元素命中

执行器对每组孩子读出各自的位置位图（键由 `ValueKey(path, value)` 生成，用 `PathPrefix` 定位），然后按计划节点做运算：同 leaf 的 AND 用 `AndAllMaskLeaf`（先零 leaf 位求交得到 root+doc 再收紧），跨 leaf 但同 root 的 AND 用 `CrossLeafCopresenceAll`，OR 用 `OrAll`，NOT 用 `AndNot` 配合 `_exists` 全集。所有中间位图都带 release 回调，用完归还池。`IntersectsMaskedLeaf` 在昂贵求交前做零分配预筛。注意"位置位图基数 ≠ 文档数"的不变式贯穿整个执行过程——任何在 strip 之前按基数截断的写法都会算错。

### 第 6 步：MaskRootLeaf 回填外层 docID

`resolveNestedSubtreeGroup` 把执行器产出的 raw 位置位图交给 `MaskRootLeaf`，清零 root 与 leaf 位，得到纯 docID 位图，包成 `docBitmap` 返回。`fetchNestedDocIDs` 走同样路径处理单叶条件。到这一步，嵌套查询的结果与普通倒排过滤的结果形态完全一致——都是 docID 位图，都可以包成 `helpers.AllowList` 交给向量或倒排搜索。外层对象不需要"展开"每个元素的属性，它只关心哪些对象命中；"先查内层命中、再回填外层对象"的两遍走到此闭环。

### 第 7 步：路径不存在时的空返回

`FindLeaf` 找不到叶属性时返回 `nested path ...: ...` 错误——这是"路径在模式里不存在"的情形，查询直接失败而不是空结果。但"路径存在、某对象没有该元素"是另一种情形：`_exists` 元数据位图里没有对应位置，`fetchNestedIsNull` 的 vacuous 分支（LCA 处无元素）返回空结果表示该文档不匹配，`MaskRootLeaf` 得到空 docID 位图后自然不进入 allowlist。源码把"模式路径不存在（报错）"与"对象内元素不存在（空命中）"分成两条路，第三张图专门画这个分叉——别把两者混成"路径不存在直接空返回不报错"。

<figure class="wiki-viz" data-viz="weaviate-nested-missing-path-flow" data-kind="flow-chart" data-title="模式路径不存在报错与对象内元素缺失空命中的分叉"></figure>

### 第 8 步：IsNull 的两条规则

`fetchNestedIsNull` 的源码注释把 IsNull 分成两条语义完全不同的规则，值得单独走一遍。规则一：当 `relPath == ""`，即对被嵌套的根属性本身做 IsNull，这是一个文档级问题——"这篇文档根本没有任何 addresses 元素"，没有逐元素的解释。它读 `_exists` 元数据里该属性根的位图，剥成 docID 后带 `isDenyList=true` 返回，让外层 machinery 在文档全集上做一次反转。规则二：当 `relPath != ""`，即对子属性做 IsNull，走逐元素的严格存在语义（scope-aware IsNull）。它把"operand 在自然 LCA 处不存在"物化成 `universe(_exists.{operandLCA}) AndNot operand(_exists.{relPath})`，两者都受 pin 限制，结果是 operand LCA 这一层的正位图，再剥成 docID，返回时 `isDenyList=false`。关键在 vacuous 情形：若某文档在 LCA 处压根没有元素，结果为空，该文档不匹配——源码明确写"Vacuous case (no elements at LCA for a doc) → empty result → doc does not match"。`IsNull` 的反面 `IsNotNull` 是这两条规则的存在对偶，直接返回字段存在的 position allowlist。源码还注明：在显式 ANY/ALL/NONE 量词落地之前，最接近"全称"的查询只有根属性 `<prop> IS NULL`，它是文档级的，不是"所有元素都为空"。

### 第 9 步：多组 AND 的两条合并路径

`resolveNestedSubtree` 对 AND 操作符调 `groupChildrenByArrayIndicesKey` 把孩子按 `arr[N]` 兼容性分组后，可能产生多组，此时有两条合并路径，选错就会算错。第一条 `resolveMultiGroupDocIDLevelAnd`：当 `allRootConstrained` 为真，即所有组都显式 targeting 不同的根元素，各组彼此独立——它逐组调 `resolveNestedSubtreeGroup` 得到纯 docID，再用 `mergeBitmapsAndOrWithDenyList` 按 `OperatorAnd` 归并。函数用 `succeeded` 标志配合 `defer`，任一分组失败就释放已经申请的第一枚位图，避免池缓冲泄漏。第二条 `resolveMultiGroupRootDocIDAnd`：当各组在中间层有冲突的 `arr[N]` 约束或没有公共中间 LCA 时，不同组的叶子在构造上就不相交，直接对纯 docID 求 And 会得到空集。它改为逐组走 `resolveGroupRaw` 保留 raw 位置位图，用 `CrossLeafCopresenceAll(rawBitmaps)` 做 `(root, docID)` 共现判断——容忍叶子差异，只要求同一个根元素里每组各有一个命中——再 `MaskRootLeaf` 剥成 docID。源码注释用"leaf-zeroed (root, doc) co-presence check"精确描述这一步：它保留了那些根元素里每组都达标的位置，即使命中落在不同子叶子上。

### 第 10 步：递归规划的 scope 决策

`recPlanBuilder` 不只是把节点翻一遍，它要做一串 scope 决策。`naturalLCA(pv)` 取一个孩子条件路径的自然最近公共祖先，`deepestCommonLCA(paths)` 在多路径间求最深公共祖先，`buildGroup` 据此确定组节点在哪个元素层收拢。`needsWrappingGroup(scope, sub)` 与 `groupSubtreeNeedsOuterScope(g)` 判断子计划是否需要再包一层外层 scope——源码注释解释这是为了处理"子计划的 LCA 比父 scope 浅"的情况。`hasDuplicateHerePaths(g)` 检测同组里是否有重复 here 路径，重复时要拆分支。`pathTerminalIsScalarArray(props, path)` 判断路径末端是不是标量数组，决定 `groupNeedsIdxLoop(g)` 要不要按数组下标逐个位置循环。`constraintAtScope(scope, indices)` 检查某层是否存在 `arr[N]` 约束，`lastIntermediateObjectArray(path)` 与 `nextObjectArrayAfter(scope, path)` 定位循环中最后一个中间对象数组与下一个数组层的边界。`liftArrayIndicesFromOperand(pv)` 则在 NOT/OR 里把下标约束向上提升，保证取反或求并的下标作用域正确。这些决策的输出就是 `recGroupNode`/`recSplitNode` 上的 `lca` 与 `branches`——执行器拿到计划后不需要再做 scope 推导，只需按 `lcaPath()` 在对应元素层套用位图运算。这正是一遍规划、一遍执行的价值：把复杂的层数推理集中做一次，执行期只做机械的位运算。

### 第 11 步：位图运算与池化细节

执行期的所有算术集中在 `nested.BitmapOps`，每个方法都返回 `(bitmap, release)`，缓冲来自 `roaringset.BitmapBufPool`。`AndAll(raws, maxConcurrency)` 克隆第一枚作累加器，逐枚 `AndConc`，并在运行中的交集变空时提前退出——源码注释明确"further ANDs cannot change the result"。`OrAll` 反过来先找出字节数最大的那枚克隆为累加器，再把其余 `OrConc` 折进去，避免从空缓冲反复增长；注释里还留了 TODO，说缓冲大小与是否按大小排序折叠仍需按实际 workload profile。`AndAllMaskLeaf` 把每枚 raw 先按 `zeroLeafBits` 掩码、求交得到 rootDoc 位图，同样在变空时提前退出。`MaskLeafAnd(rawA, rawB)` 用一个融合操作 `sroar.MaskedAndToBuf` 代替"先 And 再 MaskLeaf"两步，省一次中间位图。`IntersectsMaskedLeaf(rootDoc, raw)` 做零分配预筛，在昂贵求交前先判断 rootDoc 与 raw 在零 leaf 位后是否共现。`AndNot(base, subtract, ...)` 克隆 base 再 `AndNotConc`，用于把 NotEqual 物化成"全集 减 denylist"。这些位图只在 strip 之前是 `(root|leaf|docID)` 元组，`MaskRootLeaf` 之后才是纯 docID——任何在 strip 前把基数当文档数的做法（limit 截断、排序、计数）都会算错，这也是 `fetchNestedDocIDs` 特意不接 limit 参数的原因。

### 第 12 步：执行器的三条求值快/慢路径

`recExecutor.evalGroup` 拿到一个 `recGroupNode` 后不是无脑逐元素循环，而是先做三条路径的判定，这是嵌套执行器里最容易被忽略的一层优化。第一条：`canUseRawAndAll(g)` 为真或 `g.lca == ""` 时直接走 `evalGroupRoot`，在根 scope 上做一次 raw AndAll——适用于条件本来就落在文档根、不需要元素级循环的情形。第二条：`collectFlatSubtree(g)` 判定子树是否满足"扁平"条件，满足则走 `evalFlatRawAndAll`。源码列了五条 bail 条件：props 为空（没有模式就无法识别标量数组路径）、任何 `recSplitNode`（`arr[N]` 必须逐元素）、重复的 here 路径（标量数组每个元素占独立 leaf，重复路径无法在同一 leaf 上求 And）、任何组的 `subs ≥ 2`（兄弟子数组落在不同 leaf 且无继承桥）、以及根以下有超过一个组携带 here 条件（两个窄 leaf 在不同子路径上组合会失败）。第三条：前两条都不满足才 `runIdxLoopRecursive`，按数组下标逐元素求值——这是最慢但最通用的一条路。理解这三岔，才能解释为什么同一份嵌套条件在不同模式形状下速度差很大：扁平链走一次位图求交，带下标约束的走逐元素循环。源码注释把每条 bail 的原因写得极细（甚至区分"常规标量在 Phase-3 继承下可共享 leaf"与"标量数组元素各占 leaf"），这正说明性能优化与语义正确在这里是同一个问题的两面。

### 第 13 步：split 分支与"路径不存在"的运行时兜底

`recSplitNode` 对应 `arr[N]` 下标约束，`evalSplit` 对每条分支调 `evalSplitBranch`：它用 `IdxKey(lcaPath, br.index)` 读 `_idx` 元数据，与父 scope 求交得到分支 scope，再递归求值分支计划。这里有个很容易被当作"路径不存在直接空返回"的兜底：`idxK.IsEmpty()` 或 `branchScope.IsEmpty()` 时，`evalSplitBranch` 调 `bitmapOps.NewEmpty(64)` 返回一枚空位图——也就是说，`[N]` 指向的元素在这个对象里不存在，不是报错，而是该分支产出空结果、从上层的 Or/And 语义自然消化。这与第 7 步的 `FindLeaf` 模式路径不存在（规划期直接报 `nested path ...`）形成对照：模式里没有这条属性是错误，对象里没有这个下标元素是空命中。多分支合并时，`evalSplit` 用 `succeeded` 标志与 `defer` 保证失败路径上释放所有已产生的分支位图；单分支直接透传；非根多分支用 `CrossLeafCopresenceAll` 保留"(root, doc) 在每条 pin 切片里都有命中"的位置；根级多分支走 `andBranchesAtDocID`，先把每支 `MaskRootLeaf` 成纯 docID 再 And。源码注释把"不同分支的叶子在构造上不相交、所以要用共现而不是直接 raw And"的理由写得很清楚——这是 `arr[N]` 查询能同时正确处理"同一根元素的不同下标"的关键。

## 一次操作里数据怎么变

一次 `addresses[1].city = "Berlin" AND addresses[1].postcode = "10115"` 查询（`addresses` 是 `object[]`）：

| 阶段 | 数据结构 | 关键点 |
|---|---|---|
| 写入 | `NestedValue{Values: [ValueKey("addresses.city","Berlin") → pos]}` | pos = Encode(root=2, leaf=…, docID) |
| 解析 | `propValuePair{nested:{isNested:true, relPath:"city", arrayIndices:[1]}}` | 点分路径 + `[N]` 下标 |
| 分组 | `isWithinRootSubtree:true` AND 组，两叶同元素 | `groupChildrenByArrayIndicesKey` 归一到 root=1 |
| 规划 | `recGroupNode{lca:"addresses", here:[city,postcode]}` | 递归规划第一遍 |
| 执行 | `AndAllMaskLeaf(posCity, posPostcode)` → rootDoc 位图 | 零 leaf 位求交，保证同一元素 |
| 回填 | `MaskRootLeaf` → docID 位图 → `AllowList` | 外层对象只看 docID |
| 下游 | 向量/倒排搜索在 allowlist 内召回 | 与 f43 普通过滤同构 |

### 为什么必须"同一元素"

假设 docID=7 有两个地址：地址 0 城市 Berlin、地址 1 邮编 10115。若只按 docID 求交，两个条件各命中 docID=7，AND 后 7 留下——但客户要的是"某一个地址同时满足"，这条记录不该召回。位置编码让 Berlin 命中落在 `(root=1, leaf=…, doc=7)`，10115 落在 `(root=2, leaf=…, doc=7)`，`AndAllMaskLeaf` 先按 leaf 位求交：root 不同 → 不共现 → 不命中。这就是嵌套过滤比顶层过滤多一层位置维度的直接原因。

### `[N]` 下标如何收窄到指定元素

`arr[N]` 语法经 `ParseIndexedPath` 变成 `arrayIndices`（`ArrayIndex{RelPath, Index}`，0 起算）。`restrictByNestedIdx` 把位置位图限制到指定数组元素；规划侧 `liftArrayIndicesFromOperand` 在 NOT/OR 里提升下标约束，`constraintAtScope` 判断某层是否有下标约束，`lastIntermediateObjectArray` 找最后一个中间对象数组层决定循环边界。多组下标互不兼容时，`resolveMultiGroupRootDocIDAnd` 用 `(root,docID)` 共现而非严格位置相等，避免"不同元素的不同子路径"被误判为同一元素。

### 位图池与 release 链

`BitmapOps` 的每个方法返回 `(bitmap, release)`，调用方必须调 release。`resolveMultiGroupRootDocIDAnd` 用 `succeeded` 标志与 `defer` 在失败路径上释放所有已申请的位图，`resolveNestedSubtreeGroup` 对 raw 位图 `defer rawRelease()`。这不是微优化：嵌套一次查询会产生几十枚中间位图，都从池里借、不归还会让后续查询借不到缓冲，退化成频繁分配。理解这条 release 链，才明白为什么嵌套执行器代码里到处是 `defer` 与 `succeeded` 标志。

### 从模式到结果的完整往返

把上面几行连起来看：写入期 `analyzeNestedProp` 为每个叶路径分配位置、写进值桶与 `_idx`/`_exists` 元数据桶；查询期 `extractNestedProp` 从点分路径反查叶属性与索引能力，`resolveNestedSubtree` 按操作符分组，`recPlanBuilder` 把组编成知道 LCA 的计划节点，执行器在位置位图上做同元素运算，`MaskRootLeaf` 把结果压回 docID。整条链路里最关键的不变量是"位置基数不等于文档数"——它同时解释了为什么不能提前按 limit 截断、为什么 `AndAllMaskLeaf` 要先零 leaf 位、以及为什么位图运算集中在 `nested.BitmapOps` 而不是复用普通过滤的 `docBitmap`。看懂这个往返，"嵌套查询为什么要两遍走"就不再是一句口号，而是写入与查询两端对称设计的结果。

## 关键取舍

**位置维度换正确性。** 用 64 位位置编码保留 root/leaf 边界，换来"同一元素内 AND"的正确语义；代价是位图基数不等于文档数，所有 limit/基数判断都必须延后到 `MaskRootLeaf` 之后。

**hash12 路径前缀。** 12 字节 xxh3 前缀把长路径压成定长键、隔开不同路径；代价是 4 字节额外桶键开销与极低但非零的碰撞概率（源码给出 10^-12 量级估算），且属于向后不兼容的磁盘格式变更（preview 阶段落地所以安全）。

**规划与执行分离。** `recPlanBuilder` 先产树、执行器再算位图，让 LCA、下标循环、NOT 提升有统一表达；代价是两遍走与四类计划节点的复杂度，`describePlan` 这类调试工具成了维护必需。

**池化位图。** 所有中间位图从 `BitmapBufPool` 借还，降低 GC 压力；代价是 release 回调必须全链路正确传递，漏一次归还就会污染后续查询的内存池。

## 边界与常见误解

**误解一：以为嵌套过滤默认可用。** 它由 `EnvNestedFilteringPreview` 环境变量控制，关闭时写入跳过、查询返回 `NestedFilteringDisabledError()`；测试普遍在 `init()` 里手动打开。

**误解二：以为嵌套过滤支持 rangeable/searchable。** `extractNestedProp` 只检查 `IsNestedFilterable`；范围与可搜索索引是源码里的 TODO。

**误解三：以为两个条件各命中一个对象就算命中。** 位置编码保证必须同一 root 元素（必要时同一 leaf）共现，`AndAllMaskLeaf`/`CrossLeafCopresenceAll` 就是干这个的。

**误解四：以为位置位图的基数就是文档数。** `(root|leaf|docID)` 元组里一个文档可贡献多个位置；limit 只能在 `MaskRootLeaf` 之后施加。

**误解五：以为"模式路径不存在"和"对象无此元素"都返回空结果。** 前者 `FindLeaf` 报错，后者 `_exists` 无命中产出空位图、文档不匹配——两条路不同。

**误解六：以为 IsNull 是"全部元素为空"。** 子属性 IsNull 走逐元素严格存在语义；源码注释说显式 ANY/ALL/NONE 量词落地前，只有根属性 `<prop> IS NULL` 近似全称（文档级）。

**误解七：以为 `isNested` 与 `isWithinRootSubtree` 可同时为真。** 源码注释明说二者互斥，节点要么是叶子要么是组。

**误解八：以为 `_idx` 路径前缀可以随便拼。** 根 LCA 迭代必须用 `IdxKeyPrefix("")`，不能用 `PathPrefix("_idx.")`，否则 Seek 与 HasPrefix 对不上、漏掉全部条目。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `adapters/repos/db/inverted/objects_nested.go` | `analyzeNestedProp` / `HasAnyNestedInvertedIndex` | 写入侧嵌套分析与索引配置收集 |
| `adapters/repos/db/inverted/nested/keys.go` | `ValueKey` / `IdxKey` / `PathPrefix` | 嵌套桶键的 hash12 前缀方案 |
| `adapters/repos/db/inverted/nested/bitmap.go` | `Encode` / `MaskRootLeaf` / `CrossLeafCopresenceAll` | 位置编码与位置位图运算 |
| `adapters/repos/db/inverted/searcher_nested.go` | `extractNestedProp` / `buildNestedTextFilterPair` | 点分路径解析与叶子 Pair 构建 |
| `adapters/repos/db/inverted/prop_value_pairs_nested.go` | `nestedInfo` / `resolveNestedSubtree` | 叶子/组标记与分组求值 |
| `adapters/repos/db/inverted/searcher_nested_plan_recursive.go` | `recPlanBuilder` / `recGroupNode` | 递归计划树的构建 |
| `adapters/repos/db/inverted/searcher.go` | `extractPropValuePair` / `NestedFilteringEnabled` | 查询入口与 preview 开关 |

## 参考

- [Weaviate 文档：嵌套对象过滤](https://docs.weaviate.io/weaviate/search/filters)：从用户视角看点分路径与嵌套属性的写法。
- [Weaviate 源码：inverted/nested](https://github.com/weaviate/weaviate/tree/main/adapters/repos/db/inverted/nested)：位置编码与位图运算的权威实现。
- [Roaring Bitmap 论文](https://arxiv.org/abs/1603.07486)：`sroar` 位图与掩码集合运算高效的原理。

## 与主核 / AI 的关系

嵌套过滤在 agent 检索里对应"结构化对象内的组合约束"：商品的一个规格元素同时满足价格与品牌、日志的一条事件同时满足类型与来源。这一页给 AI 工程三条可迁移经验。其一，**给数组元素显式的坐标**——位置编码让"同一元素内 AND"变成位图掩码运算，比逐条对象判断高效且可组合；主核处理复合类型时同样需要元素级身份。其二，**复杂查询先规划再执行**——`recPlanBuilder` 把 LCA、`arr[N]`、NOT 提升统一成四类节点，让语义不同的约束在同一执行器里求值，适合 agent 把自然语言约束翻译成结构化计划。其三，**能力边界要写明**——preview 开关、只支持 filterable、无 ANY/ALL/NONE 量词都是源码事实， agent 在构造嵌套过滤前应先确认这些开关与语义，而不是默认"嵌套属性都能查"。

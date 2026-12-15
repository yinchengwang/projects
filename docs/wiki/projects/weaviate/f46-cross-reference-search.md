---
project: weaviate
feature: cross-reference-search
title: 跨引用搜索：引用过滤与反向索引
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/inverted/searcher.go
    symbols: [extractPropValuePair, extractReferenceFilter, extractReferenceCount, onRefProp, Searcher]
  - path: adapters/repos/db/inverted/searcher_ref_filter.go
    symbols: [refFilterExtractor, ClassSearcher, Do, paramsForNestedRequest, innerFilter, fetchIDs, resultsToPropValuePairs, emptyPropValuePair, chainedIDsToPropValuePair, idsToPropValuePairs, validate]
  - path: adapters/repos/db/inverted/objects.go
    symbols: [extendPropertiesWithReference, analyzeRefProp, analyzeRefPropCount]
  - path: adapters/repos/db/inverted/analyzer.go
    symbols: [Ref, RefCount, Countable]
  - path: entities/schema/crossref/bulk_builder.go
    symbols: [BulkBuilder, NewBulkBuilderWithEstimates, ClassAndID, LegacyIDOnly]
  - path: usecases/schema/namespacing/resolver.go
    symbols: [StripQualification, QualifyRefTarget]
  - path: adapters/repos/db/search.go
    symbols: [SparseObjectSearch, getTotalLimit, IsRefOrigin]
---

# 跨引用搜索：引用过滤与反向索引

## 先讲个场景

你在 Weaviate 里存了 `Article`（文章）与 `Category`（分类）两个集合，文章通过 `hasCategory` 引用分类。现在你要查"所有被标记为热门分类的文章"。手里只有目标分类的属性条件（比如 `name == "AI"`），没有文章的任何条件——从文章这一侧出发根本没有可过滤的属性。直觉上你会以为引擎维护了一张"分类 → 文章列表"的反向索引，沿它一步就能拿到来源文章。但翻遍 `inverted` 包也找不到这样一条反向边：源码里真正的做法是**两跳查询**。第一跳，用 `refFilterExtractor.paramsForNestedRequest` 构造一个针对 `Category` 类的子查询，按 `name == "AI"` 搜出命中的分类 UUID；第二跳，把这些 UUID 拼成 beacon 字符串（`weaviate://localhost/Category/<uuid>`），回过来在 `Article.hasCategory` 的倒排桶里查"引用值等于这些 beacon 的文章"，命中的文章就是答案。

这一页与 f03 的分工是：f03 讲的是"引用展开 + 反向过滤"整条链路的概览，这里聚焦反向过滤这条两跳路径的实现细节——子查询怎么构造、beacon 怎么拼、命中数怎么影响条件树、为什么"反向索引"在源码里并不存在。先把这一点说清，才不会把"引用过滤的加速"归功于一条不存在的数据结构。

## 一句话职责

跨引用搜索把"按被引用对象属性过滤来源对象"翻译成两跳：`Searcher.extractReferenceFilter` 交给 `refFilterExtractor`，先对目标类做一次子查询拿到命中 `(ClassName, UUID)`，再用 `BulkBuilder` 拼出新旧格式的 beacon 值，生成来源类引用属性上的 `OperatorOr` 条件树（`propValuePair`），由倒排桶完成匹配；源码没有独立的反向索引结构，"反向"是查询语义而不是存储结构。

## 机制是什么

### 它解决什么

**第一，让"反向"查询不需要反向边。** 引用写入时，来源对象只存指向目标的 beacon 字符串；如果再维护一张"目标 → 来源"的反向索引，每次加引用都要改两端，还要处理删除目标的同步。Weaviate 的选择是：反向查询时先搜目标、再拿目标 beacon 回查来源的引用倒排桶。两跳换来了写入端的简单——加引用只改来源对象一个字段。

**第二，把目标侧的过滤条件完整下推。** `refFilterExtractor.innerFilter()` 把调用方的 `filter.Operator`、`filter.On.Child`、`filter.Value` 原样包成一份 `LocalFilter`，目标类用 `filter.On.Child.Class.String()` 指定。也就是说，用户在 where 里写的 `hasCategory: {operator: Equal, path: ["Category", "name"], valueText: "AI"}` 里的内层条件会变成对 `Category` 类的一次真查询，语义与普通查询一致，不是简化版的ID查找。

**第三，为兼容旧数据同时生成两种 beacon。** `idsToPropValuePairs` 为每个目标 ID 造两个 `propValuePair`：一个用 `bb.ClassAndID(shortClass, id)` 的新格式（带短类名），一个用 `bb.LegacyIDOnly(id)` 的旧格式（不带类名）。因为老版本写入的 beacon 不带类名，只匹配一种格式会漏掉历史数据。两种值用 `OperatorOr` 串起来，全部命中都能召回。

### 它不解决什么

**没有一条存下来的反向边。** 标题里的"反向索引"是用户的查询视角；源码里只有引用倒排桶里存的 beacon 字符串（`Analyzer.Ref` 直接取 `ref.Beacon` 的字节）与引用条数（`Analyzer.RefCount`）。所谓"反查"是"先搜目标、再回来源桶查"的两跳，不是沿一条反向边走。这正是 f03 已经核过的事实，这里再强调一次是因为选题图3原本画的是"反向索引 vs 全扫描"，与源码不符。

**不保证命中数小。** `Do` 在 `len(ids) > GetQueryMaximumResults()` 时打 `Warnf`：`nested_reference_results` 激增可能造成性能退化甚至 OOM。命中越多，`chainedIDsToPropValuePair` 生成的 OR 链越长（每个 ID 两个分支），而且要构造大量 beacon 字符串。`QUERY_NESTED_CROSS_REFERENCE_LIMIT`（默认 100000）就是给这个子查询设的上限。

**不跨请求缓存目标搜索结果。** 每次跨引用过滤都会重新执行一次目标类子查询，命中 ID 不会缓存；`BulkBuilder` 只是让这次构造 beacon 字符串的过程少分配内存，不是缓存。

### 上下游是谁

- **入口**：GraphQL where 中路径含引用属性且段数大于 1（如 `["hasCategory", "Category", "name"]`）时，`Searcher.extractPropValuePair` 检测到 `s.onRefProp(property) && len(props) != 1`，转 `extractReferenceFilter`。
- **存储侧**：`Analyzer.Ref` / `RefCount` 在写入期把 beacon 字符串与引用条数写进引用属性的倒排桶；`extendPropertiesWithReference` 保证即使引用为空也写一条 `MetaCount`，让"引用数 = 0"可被过滤。
- **工具侧**：`crossref.BulkBuilder` 批量拼 beacon，`namespacing.StripQualification` 把命名空间限定的类名还原成存储时的短名。
- **出口**：`refFilterExtractor.Do` 交出的 `propValuePair` 汇入 `resolveDocIDs` 的普通求值链，最终包成 `helpers.AllowList` 交给向量/倒排搜索。

<figure class="wiki-viz" data-viz="weaviate-crossref-bidirectional" data-kind="graph-relate" data-title="正向引用边与反向两跳查询的双向关系图"></figure>

## 数据结构长什么样

### 引用在倒排桶里存什么

`extendPropertiesWithReference` 对引用属性产出两条 `Property`：一条由 `analyzeRefPropCount` 生成、名字是 `helpers.MetaCountProp(prop.Name)`、值来自 `Analyzer.RefCount`（引用条数）；一条由 `analyzeRefProp` 生成、名字就是属性名、值来自 `Analyzer.Ref`（每条引用的 beacon 字节）。即使引用数组为空，也显式写一条 MetaCount=0——注释说这是为了能索引"ref not set"。所以引用倒排桶里存的是 beacon 字符串与计数，不是目标 docID；这一点直接决定了反向查询必须先拿到 beacon 才能回查。

### `refFilterExtractor` 的字段

`entities` 侧的 `refFilterExtractor` 有七个字段：`logger`、`classSearcher`（只需 `Search` 与 `GetQueryMaximumResults` 两个方法）、`filter`、`class`、`property`、`tenant`、`limit`。`newRefFilterExtractor` 由 `extractReferenceFilter` 构造，把 `Searcher` 的 `tenant` 与 `nestedCrossRefLimit` 传进去。`ClassSearcher` 接口刻意收得很窄，便于测试时用假实现替换。

### `classUUIDPair` 与 beacon 构造

`fetchIDs` 把子查询结果的每个 `search.Result` 压成 `classUUIDPair{class, id}`。`chainedIDsToPropValuePair` 先取 `HasFilterableIndex`/`HasSearchableIndex`/`HasRangeableIndex`，再用 `idsToPropValuePairs` 为每个 ID 造两个值。`NewBulkBuilderWithEstimates(len(ids)*2, exampleShortClass, 1.25)` 预分配一块缓冲，按"前缀长度 + 类名估算长度 + UUID 长度"估算总大小；`ClassAndID` 逐个写 `weaviate://localhost/` + 短类名 + `/` + UUID 字符，`LegacyIDOnly` 写前缀 + UUID。缓冲不够时 `fallbackWithClassName`/`fallbackWithoutClassName` 用 `fmt.Sprintf` 兜底——注释说明这是为生成数十万 beacon 的场景省分配。

### 子查询的参数

`paramsForNestedRequest` 构造的 `dto.GetParams` 有几个关键点：`Filters` 是 `innerFilter()`（内层条件）、`ClassName` 是 `filter.On.Child.Class.String()`、`Pagination` 是 `Offset: 0, Limit: int(r.limit)`（可用 `QUERY_NESTED_CROSS_REFERENCE_LIMIT` 调）、`AdditionalProperties.ReferenceQuery = true`（标记为子查询，跳过根查询的 limit 截断检查）、`Tenant` 透传、`IsRefOrigin = true`。`DB.SparseObjectSearch` 对 `IsRefOrigin` 有特殊处理：若被搜索类不是多租户分区而来源类开了多租户，就把 tenant 清空以免校验失败。

### `Analyzer.Ref` 与 `RefCount` 的产出

`analyzer.go` 的 `Ref(in models.MultipleRef)` 直接遍历引用列表，把每个 `SingleRef.Beacon` 的字节装成一条 `Countable{Data: []byte(ref.Beacon)}`；`RefCount` 则只产出一条值为引用条数的 `Countable`。两者的差别正好对应两条桶：前者让"引用值等于某个 beacon"可被倒排命中，后者让"引用条数"可被等值/范围过滤。`analyzeRefProp` 与 `analyzeRefPropCount` 分别把它们包成 `Property`，继承来源属性自身的 filterable/searchable/rangeable 标记——也就是说，引用属性能否被过滤取决于模式里给它开了什么索引，反向查询用的仍是同一套倒排基础设施，没有专属的"反向描述符"。

### `BulkBuilder` 为什么值得单独做一个类型

反向过滤里为每个命中 ID 拼 beacon 字符串，命中数大时（源码注释说数十万）逐次 `fmt.Sprintf` 会分配大量临时对象。`BulkBuilder` 在构造期就按 `expectedCount * (prefix长度 + 类名估算长度 + 36)` 一次预分配 `byteops.ReadWriter` 缓冲，`ClassAndID` 与 `LegacyIDOnly` 直接往缓冲里写字节：先写 `weaviate://localhost/` 前缀，再（新格式）写短类名与斜杠，最后逐 rune 写 UUID（源码注释说明 UUID 保证 ASCII，逐字节转写无额外分配）。只有缓冲不够时才回落到 `fmt.Sprintf` 的 fallback。这个类型只服务一个目的：把"构造 propValuePair 的 beacon 值"这件事从 O(N) 次分配压到近似 O(1) 次。

<figure class="wiki-viz" data-viz="weaviate-crossref-two-hop-trace" data-kind="trace-path" data-title="按目标属性过滤时经过目标搜索与 beacon 回查的两跳轨迹"></figure>

## 怎么实现的

### 第 1 步：判断是不是跨引用过滤

`extractPropValuePair` 先取属性名与剩余路径段。`s.onRefProp(property)` 用 `schema.IsRefDataType(property.DataType)` 判断属性是不是引用类型；若是且 `len(props) != 1`（路径不止引用属性名本身，还带了目标类与属性），走 `extractReferenceFilter`。如果路径只有一段引用属性名，则是普通路径；若值的类型是 `DataTypeInt`，走 `extractReferenceCount` 查引用条数，走的是 `MetaCount` 那条完全不同的路径。

### 第 2 步：校验路径并要求奇数段

`Do` 第一步 `validate()` 检查 `len(r.filter.On.Slice()) % 2 == 1`：路径必须是奇数段（引用属性、目标类、目标属性交替，形如 `hasCategory/Category/name` 共三段）。偶数段直接报 `path must have an odd number of segments`。这是两跳查询对路径形状的最低约束。

### 第 3 步：执行目标类子查询

`fetchIDs` 用 `paramsForNestedRequest()` 拿参数，调 `classSearcher.Search(ctx, params)`。这里传的是调用方原始 ctx——`extractReferenceFilter` 的注释解释：嵌套查询要继承父级已持有的 admission grant（re-entrancy），否则会以新 acquirer 身份重新进入准入，在节点预算饱和时造成永久等待。返回的 `[]search.Result` 被压成 `[]classUUIDPair`，只保留类名与 UUID。命中数超 `GetQueryMaximumResults()` 时打 Warning。

### 第 4 步：根据命中数生成条件树

`resultsToPropValuePairs` 三路分派：0 个命中返回 `emptyPropValuePair`（`value=nil` 的 Equal 条件，来源侧自然匹配不上，等于空结果）；1 个命中走 `backwardCompatibleIDToPropValuePair`（其实也转给 chained 路径）；多个命中走 `chainedIDsToPropValuePair`，产出一棵 `OperatorOr` 树。每个 ID 生成新旧两种 beacon 值，OR 链长度是命中数的两倍——这就是"命中越多越慢"的具体来源。

### 第 5 步：回到来源类做桶匹配

生成的 `propValuePair` 带着来源引用属性名 `r.property.Name`、`hasFilterableIndex`/`hasSearchableIndex`/`hasRangeableIndex` 标记与 `OperatorEqual`/`OperatorOr`。它汇入普通 `resolveDocIDs` 求值：`fetchDocIDs` 按这些标记选桶、按 beacon 字符串读 docID 位图。注意 beacon 构造时用 `namespacing.StripQualification(id.class)` 取短类名——写入时 `QualifyRefTarget` 存的是短名，若不 strip，拼出的 beacon 与桶里的值对不上，一条也匹配不到。

### 第 6 步：引用计数与零引用

若用户过滤的是引用**数量**（路径只有引用属性名、值类型是 int），`extractReferenceCount` 走另一条路：`MetaCountProp(prop.Name)` 作属性名，要求 `HasFilterableIndexMetaCount && HasAnyInvertedIndex(prop)` 等标记齐全，否则报缺索引错误。因为写入期即使没有引用也写了 MetaCount=0，"没有任何引用的文章"能被直接过滤命中，而不需要遍历 postings 判断"没有条目"。

## 一次操作里数据怎么变

一次 `Article.hasCategory` 按 `Category.name == "AI"` 过滤：

| 阶段 | 数据结构 | 关键点 |
|---|---|---|
| 写入 | `Property{Name:"hasCategory", Items:[beacon 字符串]}` + `Property{Name:"metaCount.hasCategory", Items:[1]}` | 引用存 beacon，不是 docID |
| 路径 | `["hasCategory","Category","name"]` | 奇数段，引用/类/属性交替 |
| 子查询 | `dto.GetParams{ClassName:"Category", Filters: name==AI, Limit:nestedCrossRefLimit, IsRefOrigin:true}` | 目标类上真查询 |
| 命中 | `[]classUUIDPair{{"Category", uuid1}, …}` | 只有 ID，没有属性 |
| 拼值 | `BulkBuilder.ClassAndID` + `LegacyIDOnly` | 每个 ID 两种 beacon |
| 回查 | `propValuePair{prop:"hasCategory", op:Or, children:[...]}` | 来源类倒排桶匹配 beacon |
| 结果 | 命中文章的 docID 位图 → AllowList | 与普通过滤同构 |

### 为什么两跳不等于全扫描

假如没有目标类搜索这一步，要找"被热门分类标记的文章"只能逐篇来源对象展开引用、再判断目标属性——那是 O(来源数量) 的扫描。两跳路径把第一跳交给目标类的属性倒排（`name == "AI"` 直接出命中 ID），第二跳在来源类的引用倒排桶里按 beacon 直接定位。第三张图对比的就是这条"定向回查"与"逐来源对象全扫描"的差别：省下的是对每条来源对象展开引用的代价。要注意这不是"反向索引"带来的——`f03` 已核过源码没有反向边结构，加速来自两侧各自的倒排桶。

### 为什么 ctx 必须原样透传

`extractReferenceFilter` 的注释写得很具体：如果给嵌套搜索传一个新的 `context.Background()`，节点上已经持有的 admission grant 不会被继承，嵌套搜索会以"新申请者"的身份重新进入准入队列；在节点预算已经饱和时，外层查询正占着一个 grant 等待子查询，子查询又排不上队，形成永久的 admission wedge。透传 ctx 让 grant 与 deadline、取消信号一起沿调用链传播——这不只是"超时控制"，更是准入层的可重入契约。任何在查询里套查询的实现都要检查这一点。

### 空结果的两条路

反向过滤产生空结果有两个完全不同的来源。其一是目标类子查询零命中：`resultsToPropValuePairs` 走 `emptyPropValuePair`，产出 `value=nil` 的 `OperatorEqual` 条件，来源倒排桶自然匹配不上。其二是命中存在但来源对象没有相应 beacon——`resolveDocIDs` 读出空 docID 位图。两者最终都汇成空 AllowList，但排查时含义不同：前者说明目标类里没有满足条件的对象，后者说明来源与目标之间没有引用边。把两者混成"反向索引没查到"会掩盖真正的语义。

### 命名空间短名的坑

`AddObjectReference` 写入时 `QualifyRefTarget` 返回 `(qualified, short)`，存储 beacon 用的是 `short`。反向查询里 `idsToPropValuePairs` 用 `exampleShortClass := namespacing.StripQualification(ids[0].class)` 取短类名估算与构造 beacon。若误用带命名空间前缀的限定名，`bb.ClassAndID` 拼出的字符串与桶里的短名 beacon 永不相等，结果为空却查不出原因。这是源码注释专门标注的实现坑。

<figure class="wiki-viz" data-viz="weaviate-crossref-lookup-diff" data-kind="state-diff" data-title="两跳定向回查与逐来源对象全扫描找来源的代价差异"></figure>

## 关键取舍

**两跳换写入简单。** 不维护反向边，加引用只改来源对象；代价是每次反向查询都要先搜目标类，命中多时 OR 链翻倍、警告阈值就是这条代价的报警器。

**新旧 beacon 双值兼容。** 每个 ID 造两种值让老数据无需迁移即可查到；代价是 OR 链长度翻倍，源码注释标注"应在确认再无无类名 beacon 后移除"。

**引用计数独立成桶。** MetaCount 即使零引用也写入，让"引用数=0"可直接过滤；代价是每次引用写入多写一条 Property。

**ctx 透传保准入。** 子查询继承父级的 admission grant，避免节点饱和时的永久等待；代价是 `refFilterExtractor` 必须层层传 ctx，不能随手 `context.Background()`。

## 边界与常见误解

**误解一：以为源码有反向索引结构。** 没有。`refFilterExtractor` 是先搜目标类拿 ID、再拼 beacon 回查来源引用倒排桶的两跳查询。

**误解二：以为引用倒排桶存目标 docID。** 存的是 beacon 字符串（`Analyzer.Ref`）与引用条数（`Analyzer.RefCount`），docID 只属于对象自身身份。

**误解三：以为目标类子查询可以换 context。** `extractReferenceFilter` 明确要求透传调用方 ctx，换 `Background()` 会在节点预算饱和时造成 admission wedge。

**误解四：以为零引用靠"没有 postings"表达。** `extendPropertiesWithReference` 显式写一条 MetaCount=0，过滤走 `extractReferenceCount`。

**误解五：以为 beacon 可以用限定类名拼。** 必须用 `StripQualification` 取短名；存储时写的是短名，限定名拼出的 beacon 匹配不上。

**误解六：以为 `QUERY_NESTED_CROSS_REFERENCE_LIMIT` 限制展开深度。** 它限制的是目标类子查询的命中条数（`Pagination.Limit`），不是 `... on` 的嵌套层数。

**误解七：以为反向过滤结果会缓存。** 每次查询都重新执行目标类子查询，`BulkBuilder` 只省构造 beacon 的内存分配，不是缓存。

**误解八：以为空结果只有一种来源。** 目标类子查询零命中走 `emptyPropValuePair`（`value=nil` 的 Equal 条件），命中存在但来源没有对应 beacon 则读出空位图——两者都汇成空 AllowList，但一个说明目标侧没符合条件的对象，一个说明两侧没有引用边，排查时不能混为一谈。

**误解九：以为 `MetaCount` 桶和 beacon 桶可以互换。** `Analyzer.RefCount` 产出的是引用条数一条记录，`Analyzer.Ref` 产出的是每条 beacon 字符串；"引用数=0"只能靠 MetaCount=0 命中，不能靠"beacon 桶为空"来表达。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `adapters/repos/db/inverted/searcher.go` | `extractReferenceFilter` / `onRefProp` | 识别引用过滤并分派 |
| `adapters/repos/db/inverted/searcher_ref_filter.go` | `refFilterExtractor` / `Do` | 两跳查询的主体 |
| `adapters/repos/db/inverted/objects.go` | `extendPropertiesWithReference` | 引用写入倒排：beacon 与计数 |
| `entities/schema/crossref/bulk_builder.go` | `BulkBuilder` / `ClassAndID` | 批量拼新旧 beacon 值 |
| `usecases/schema/namespacing/resolver.go` | `StripQualification` | 限定类名还原为存储短名 |
| `adapters/repos/db/search.go` | `SparseObjectSearch` / `IsRefOrigin` | 子查询的租户处理 |

## 参考

- [Weaviate 文档：跨引用过滤](https://docs.weaviate.io/weaviate/search/filters)：用户视角的 where filter 写法。
- [Weaviate 源码：inverted 包](https://github.com/weaviate/weaviate/tree/main/adapters/repos/db/inverted)：`refFilterExtractor` 与引用倒排的权威实现。
- [Weaviate 文档：数据模型引用](https://docs.weaviate.io/weaviate/model/data/cross-references)：beacon 的结构与写入语义。

## 与主核 / AI 的关系

跨引用过滤在 agent 检索里对应"按关联实体属性反查主实体"：找"被某高信誉作者引用的论文"、找"打了某标签的工单"。这一页给 AI 工程三条可迁移经验。其一，**反向查询不一定需要反向边**——两跳查询把复杂度放在查询侧，写入只改一端，适合读写比悬殊的关联场景；主核处理外键时也可借鉴这种"以查代存"的思路。其二，**关联键的表示要一以贯之**——beacon 新旧格式、限定名 vs 短名的坑说明：写入与查询必须用同一套键生成规则，否则静默零命中；agent 在拼装关联过滤条件前应确认底层实际存的键形态。其三，**子查询的上下文要透传**——ctx 继承的不只是超时，还有准入授权，换成新 context 会在饱和节点上死锁；这一点对任何"查询里套查询"的 agent 工具链都成立。

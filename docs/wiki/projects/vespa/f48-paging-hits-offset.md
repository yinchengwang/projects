---
project: vespa
feature: paging-hits-offset
title: 分页截断：hits与offset的请求语义
page_type: feature
schema_version: 2
refs:
  - path: container-search/src/main/java/com/yahoo/search/Query.java
    symbols: [Query, hits, offset, getHits, getOffset, setHits, setOffset, setWindow, serializeSortingAndLimits]
  - path: container-search/src/main/java/com/yahoo/search/result/HitGroup.java
    symbols: [HitGroup, trim, ensureSorted, handleRemovedHit, isAuxiliary]
  - path: container-search/src/main/java/com/yahoo/prelude/cluster/ClusterSearcher.java
    symbols: [ClusterSearcher, perSchemaSearch, wantOffset, wantHits, useHits, rerankHits]
  - path: container-search/src/main/java/com/yahoo/search/dispatch/rpc/ProtobufSerialization.java
    symbols: [ProtobufSerialization, createSearchRequestBuilder, setHits, setOffset]
  - path: container-search/src/main/java/com/yahoo/search/handler/SearchHandler.java
    symbols: [SearchHandler, validateQuery, maxHits, maxOffset]
  - path: container-search/src/main/java/com/yahoo/search/query/properties/DefaultProperties.java
    symbols: [DefaultProperties, MAX_HITS, MAX_OFFSET]
  - path: container-search/src/main/java/com/yahoo/prelude/searcher/FieldCollapsingSearcher.java
    symbols: [FieldCollapsingSearcher, wantedHits, hitsToRequest]
  - path: container-search/src/main/java/com/yahoo/search/query/properties/QueryProperties.java
    symbols: [QueryProperties, GetterSetter, asInteger]
---

# 分页截断：hits与offset的请求语义

## 先讲个场景

你调用搜索 API，带上 `hits=20&offset=40`，想看第 3 页结果。直觉上以为后端"直接跳到第 41 条、取 20 条返回"，实际并没有这样的随机访问。Vespa 的做法是：容器把 `hits` 与 `offset` 收进 `Query` 的标量字段，内容节点收到的请求里带着"取 offset+hits 个候选"的窗口大小与起点，先按排序攒够整个窗口，再由容器用 `HitGroup.trim(offset, hits)` 切出你要的那一页。这里的代价很直观：`offset=40, hits=20` 要让核内保留 60 个候选而不是 20 个；`offset=10000` 就要保留一万零二十个——深分页慢的根源不在"翻页"这个动作，而在"前面垫了多少候选"。这一页拆开 `Query` 上这两个字段的写入与校验、protobuf 请求里窗口怎么表达、`HitGroup.trim` 怎么按序号切片、全局相位与字段折叠这类 Searcher 为什么会临时改写窗口，以及命中不足一页时为什么返回短页而不是报错。读懂之后你会明白，分页在 Vespa 里不是一个独立的"翻页算子"，而是贯穿请求组装、核内收集、结果归并三段的窗口契约。

## 一句话职责

`hits` 与 `offset` 定义返回窗口：`Query` 存这两个整数并校验非负，`SearchHandler` 用 `maxHits`/`maxOffset` 拒超限，protobuf 请求把窗口下发到内容节点，容器最终用 `HitGroup.trim(offset, hits)` 从攒好的候选数组里切出该页返回。

## 机制是什么

### 两个字段与三条写入路径

`Query` 把 `offset` 与 `hits` 做成一等公民字段：`private int offset = 0`、`private int hits = 10`。`getOffset()`/`getHits()` 直接读，`setOffset(int)`/`setHits(int)` 在参数小于 0 时抛 `IllegalArgumentException`，`setWindow(offset, hits)` 是同时设两者的便捷方法。参数进入请求的路径有三条：HTTP 参数经 `QueryProperties` 的 `GetterSetter.of(Query::getHits, v -> query.setHits(asInteger(v,10)))` 写回字段；query profile 提供缺省；Searcher 直接调 setter 改写。三条路径都落到同一对字段上——这正是 f35 讲的"属性链与字段靠 setFieldsFrom 同步"的具体体现。

### 请求侧的边界校验

`SearchHandler.validateQuery` 在真正执行前读 `DefaultProperties.MAX_HITS`（缺省 400）与 `MAX_OFFSET`（缺省 1000）：`query.getHits() > maxHits` 或 `query.getOffset() > maxOffset` 都返回一条带错误消息的 Result，查询不下发。注意这是配置上限而非硬编码，`query profile` 可以调高。负数在 setter 就被拒，正的超限在 handler 被拒——两道校验分处不同层：字段自保与请求准入。

### 下发：窗口大小与起点分两个字段

`ProtobufSerialization.createSearchRequestBuilder(Query query, int hits, String nodeId, double contentShare, double requestTimeout)` 写 `setHits(hits).setOffset(query.getOffset())`。这里的 `hits` 是实参、不一定等于 `query.getHits()`——分发器按节点与阶段传入不同的取数数。内容节点拿到的是一对整数，按"从第 offset 个开始、保留到 offset+hits"的窗口收集候选。当 `Model.ESTIMATE` 为真时 `setHits(0)`，只估算不取结果。窗口不是"跳过前 N 条不读"，而是"多读 N 条再丢掉前 N 条"——这是理解深分页代价的关键。

### 切页发生在容器：HitGroup.trim

`HitGroup.trim(int offset, int numHits)` 先 `updateHits()` 与 `ensureSorted()`——必须先把候选按排序确定下来，才能按序号切。它算 `highBound = numHits + offset`，若 `offset == 0` 且 `hits.size() <= highBound` 就直接返回（无需裁剪）。否则遍历 `hits`，用 `currentIndex` 只数具体命中（`isAuxiliary()` 的辅助命中如错误信息不计数、原样保留），把下标落在 `[offset, highBound)` 之外的 `handleRemovedHit(hit)` 丢掉，区间内的进新列表。切页在结果回到容器后做，内容节点不必知道最终页边界。

### 全局相位会临时改写窗口

`ClusterSearcher.perSchemaSearch` 是窗口改写的典型：若启用全局相位，`useHits = Math.max(wantOffset + wantHits, rerankCount)`，然后 `query.setOffset(0); query.setHits(useHits)`——把起点归零、把取数放大到"页尾与重排数取大者"，让容器能拿到足够的候选做跨节点重排。重排后 `result.hits().trim(wantOffset, wantHits)` 切回用户要的页，再把 `query.setOffset(wantOffset); query.setHits(wantHits)` 恢复。这是一次"窗口扩张—切页—复原"的完整往返，说明分页参数在链中是会被中间 Searcher 临时改写的运行状态，而不是一路不变的常量。

### 字段折叠也会放大窗口

`FieldCollapsingSearcher.search` 算 `wantedHits = query.getOffset() + query.getHits()`，折叠前先按 `(wantedHits + 1) * extraFactor` 请求更多候选：`hitsToRequest = ceil(...)`。折叠会删掉同字段的重复项，所以必须多取一些才够凑满一页；多轮查询还不够就把 `hitsToRequest` 再乘 `extraFactor`。最后统一 `result.hits().trim(query.getOffset(), query.getHits())` 切页。这解释了"为什么核内要保留的候选数常常大于 hits"——中间处理会消耗候选，分页窗口要按最宽处算。

<figure class="wiki-viz" data-viz="vespa-paging-window-segments" data-kind="array-segments" data-title="候选数组按请求窗口切页的布局图：offset 之前垫的候选被裁掉，只留 hits 个返回"></figure>

## 数据结构长什么样

### Query 上的分页字段

| 字段 | 类型 | 缺省 | setter 约束 | 读取者 |
|---|---|---|---|---|
| `offset` | `int` | 0 | `offset < 0` 抛异常 | `getOffset()`、protobuf 序列化、各 Searcher |
| `hits` | `int` | 10 | `hits < 0` 抛异常 | `getHits()`、分发器、窗口计算 |

两个字段都是私有的基本类型，靠访问器读写；`setWindow(int,int)` 把两次校验合并成一步。`QueryProperties` 的 accessor 表把属性名 `hits`/`offset` 映射到这对 getter/setter，`asInteger(value, default)` 在解析失败时用缺省值（`hits=10`、`offset=0`）——所以请求里写一个非法字符串不会抛异常，而是回落到缺省。字段的"未设置"与"显式设为缺省值"在 `Query` 对象上不可区分，两者都是同一个整数；要区分只能看原始 request map 里有没有这个键。

### 结果侧的 HitGroup 数组

`HitGroup` 持 `ListenableArrayList<Hit> hits`，切页时新建 `new ListenableArrayList<>(numHits)` 作为结果容器。遍历原数组时分两类：辅助命中（`hit.isAuxiliary()`，如错误信息与全局命中数占位）无条件保留、不占下标；具体命中才推进 `currentIndex`。`highBound = offset + numHits`，下标 `< offset` 或 `>= highBound` 的走 `handleRemovedHit(hit)`，区间内的进新列表。切完把 listeners 从旧列表搬到新列表，并更新 `unmodifiableHits` 视图。`ensureSorted()` 保证切的是"排序后的前 N 条"而不是收集顺序——这一点在并行收集时尤其重要：各分片回传的顺序不代表全局排序。

### 三条上限与它们的层级

| 上限 | 缺省 | 施加位置 | 违反后果 |
|---|---|---|---|
| `hits >= 0` / `offset >= 0` | — | `Query.setHits/setOffset` | 构造期抛 `IllegalArgumentException` |
| `maxHits` | 400 | `SearchHandler.validateQuery` | 返回非法查询错误，不下发 |
| `maxOffset` | 1000 | `SearchHandler.validateQuery` | 返回非法查询错误，不下发 |

三者分属不同层：字段 setter 保护对象不变量，handler 上限保护集群不被超大窗口拖垮，两者都可配置。注意 `maxHits` 缺省 400 远大于 `hits` 缺省 10——它是天花板而不是目标值。

字段与属性链的分工在这里尤其清楚：`hits`、`offset` 既是 `Query` 的字段、也是属性链里的键，两条访问路径指向同一个整数。`QueryProperties` 的 accessor 负责把属性值写回字段，`Searcher` 走 getter/setter 直接读写字段。若某 Searcher 只 `query.properties().set("offset", 50)` 而不调 `setOffset(50)`，字段仍是旧值——因为 accessor 只在 `setFieldsFrom` 那一遍统一同步，而不是在每次属性写入时实时联动。理解这条同步边界，才能解释为什么改分页参数要走 setter 而不是直接塞属性。

### protobuf 请求里的窗口字段

`SearchProtocol.SearchRequest` 有独立的 `hits` 与 `offset` 两个 int 字段，`createSearchRequestBuilder` 把 `query.getOffset()` 原样写进去，`hits` 用实参传入。`Model.ESTIMATE` 为真时 `setHits(0)`——只做命中估算。`GroupingExecutor.hasGroupingList` 时还会塞入分组配置，分组结果另有自己的 offset 机制（`OffsetContinuation`），与这里的主结果窗口是两回事。序列化时 `yqlRepresentation(true)` 把窗口写成 `limit (hits+offset) offset offset`——这是人可读形态，protobuf 里则是两个独立整数。

### 窗口在各层的形态对照

| 层 | 形态 | 谁改它 |
|---|---|---|
| HTTP/query profile | `hits`/`offset` 参数 | 请求方、profile 默认值 |
| Query 对象 | `int hits`、`int offset` 字段 | `QueryProperties` accessor、Searcher setter |
| protobuf 请求 | `SearchRequest.hits`、`SearchRequest.offset` | 分发器（按阶段传 hits） |
| 内容节点 | 收集上限 `offset+hits` | 排序堆/hitcollector |
| 容器结果 | `HitGroup.trim(offset, hits)` | `ClusterSearcher`、折叠 Searcher 等 |

<figure class="wiki-viz" data-viz="vespa-paging-depth-curve" data-kind="curve-plot" data-title="offset 放大时核内要保留的候选数曲线：窗口固定但起点后移，保留量线性增长"></figure>

## 怎么实现的

### 第一步：请求参数落进字段

`Query.init` 把 request map 灌进属性链后，`setFieldsFrom` 按 `argumentType` 的字段顺序把属性值写回对象。`QueryProperties.createPropertySetterMap` 里 `map.put(Query.OFFSET, GetterSetter.of(Query::getOffset, v -> query.setOffset(asInteger(v,0))))` 与 `Query.HITS` 的同构条目负责类型转换：字符串转成整数，解析失败用缺省。`setHits` 与 `setOffset` 各自拒绝负数——这是对象层的不变量，与 handler 层的上限校验互补。

### 第二步：handler 拒超限

`SearchHandler.validateQuery` 先 `DefaultProperties.requireNotPresentIn(query.getRequestMap())` 拒绝某些只能来自 profile 的属性，再读 `maxHits`/`maxOffset`。`query.getHits() > maxHits` 报"'N hits requested, configured limit: M'"，`query.getOffset() > maxOffset` 报"'Offset of N requested, configured limit: M'"。两条都返回带错误消息的 Result 而不是抛异常——错误以查询结果的形式回给调用方，链继续执行但不会下发真正搜索。上限来自属性链，因此可按租户调。

### 第三步：YQL 表达窗口

`Query.serializeSortingAndLimits(boolean includeHitsAndOffset)` 把窗口拼进 YQL：`offset != 0` 就写 `limit (hits+offset) offset offset`，否则 `hits != 10`（非默认）才写 `limit hits`。注意这里 `limit` 的语义是"取到哪一条"而非"取几条"——offset 非零时 limit 是页尾位置。这条 YQL 与序列化的查询树一起下发，是 f35 讲过的四段参数重新汇成一条字符串的过程。

### 第四步：protobuf 下发起点与数量

`ProtobufSerialization.createSearchRequestBuilder` 把 `setHits(hits)` 与 `setOffset(query.getOffset())` 写进 `SearchRequest`。分发器可传不同于 `query.getHits()` 的 hits：例如向各节点请求更多候选以便归并。内容节点按这对值构造 hitcollector：保留从第 offset 条开始的 hits 条。核内并没有"跳过前 offset 条不读"的优化——前面那些候选照样要被收集、排序，只是最终不返回。这就是深分页的成本来源。

### 第五步：内容节点攒候选、容器归并

各内容节点独立搜索并按本地窗口截断，返回候选给容器归并。归并按分数合并成全局有序列表，此时列表长度是归并后的窗口（可能大于用户要的 hits，因为全局相位或折叠要多取）。`HitGroup.ensureSorted()` 在 trim 前调用，保证按分数序而非到达序切页——这是并行搜索正确性的前提。

### 第六步：trim 按序号切片

`HitGroup.trim(offset, numHits)` 是最终切页点。`updateHits()` 刷新具体命中数，`ensureSorted()` 排序，`highBound = numHits + offset`。若 `offset == 0` 且 `hits.size() <= highBound`，无需裁剪直接返回。否则遍历：辅助命中原样进新列表且不推进 `currentIndex`；具体命中若下标在窗口外就 `handleRemovedHit`，在窗口内就保留。这段逻辑让"命中不足"自然得到短页——数组遍历完也没有足够的下标，新列表里就是实际有的那些，不补空、不报错。

### 第七步：全局相位的窗口扩张与复原

`ClusterSearcher.perSchemaSearch` 在启用全局相位时把窗口改写：`useHits = Math.max(wantOffset + wantHits, rerankCount)`，`setOffset(0)`、`setHits(useHits)`。这样内容节点返回从 0 开始的足够多候选，容器 `globalPhaseRanker.rerankHits` 跨节点重排后才能切出正确页。切页 `result.hits().trim(wantOffset, wantHits)` 之后，把 `query.setOffset(wantOffset)`、`setHits(wantHits)` 复原——因为同一个 Query 对象可能还要给别的 schema 搜索用（per-schema 循环里每轮都要原始窗口）。`validateNoSorting` 先检查：全局相位与显式排序互斥，有显式排序就不启用这条路径。

### 第八步：字段折叠的多轮放大

`FieldCollapsingSearcher` 在折叠场景下算 `wantedHits = offset + hits`，按 `ceil((wantedHits+1)*extraFactor)` 请求。每轮用 `search(query.clone(), nextOffset, hitsToRequest)` 取一段、折叠、累计到全局 result；若折叠后不够一页就把 `hitsToRequest` 乘 `extraFactor` 再取一轮，最多 `maxQueries` 轮。`resultSource.getTotalHitCount() < hitsToRequest + nextOffset` 表示下游没更多命中，停止。最后 `result.hits().trim(query.getOffset(), query.getHits())` 切页。这是"中间处理消耗候选→放大窗口"的完整例子。

### 第九步：短页与越界

命中数不足 `offset + hits` 时，`trim` 遍历完数组只保留实际存在的窗口内命中，结果比请求少。若 `offset` 大于总命中数，窗口 `[offset, offset+hits)` 与所有下标都不相交，返回空页——这就是"分页越界不报错只给空"的源码根据。空页不是错误，因为结果是合法查询结果：调用方用 `totalHitCount` 判断是否越界，而不是靠异常。

### 第十步：辅助命中不占页位

`trim` 里 `hit.isAuxiliary()` 的命中（错误信息、分组占位等）无条件保留且不推进 `currentIndex`。这保证一页里的"20 条"指的是 20 条真实文档，不会被辅助条目挤占。它也让 `trim` 在重复调用时行为稳定：辅助条目不参与计数，具体命中才计。

### 第十一步：谁在什么时候读这两个字段

`Query.getHits()/getOffset()` 的读取者遍布各层：`ClusterSearcher` 读原始窗口并临时改写；`ProtobufSerialization` 读 offset 下发；`FieldCollapsingSearcher` 读窗口算放大数；`SearchHandler` 读上限校验；`StatisticsSearcher` 把 `hits+offset` 记成指标；`BlendingSearcher`、`FederationSearcher`、`UniqueGroupingSearcher` 等按自己的语义改窗口。理解"分页是会到处被读写的运行状态"，才能解释为什么同一请求的窗口在链中会被多次改写又复原。

<figure class="wiki-viz" data-viz="vespa-paging-short-page-fork" data-kind="flow-chart" data-title="命中不足一页时的短页返回分叉图：offset 大于命中数返回空页，不足则给短页"></figure>

### 它不解决什么

它不做持久化游标——`offset` 是整数起点，不是快照书签；翻页之间若索引变更，结果可能重复或漏掉。它不做随机访问——前面垫的候选照样要收集排序。它不决定排序——排序在内容节点与全局相位完成，trim 只是按已排好的序号切。它也不限制分组结果的 offset——分组有独立的 `OffsetContinuation`。它管的是"窗口expressed 为一个起点加一个数量，并在各层保持一致"。

### 上下游是谁

- **上游**：HTTP 请求参数、query profile、Searcher setter 写 `hits`/`offset`。
- **校验**：`SearchHandler.validateQuery` 按 `maxHits`/`maxOffset` 准入。
- **下发**：`ProtobufSerialization` 写 `SearchRequest.hits/offset`，内容节点按窗口收集。
- **归并**：容器归并各节点候选，`ClusterSearcher`、`FieldCollapsingSearcher` 等按需放大窗口。
- **切页**：`HitGroup.trim(offset, hits)` 产出最终页。

## 一次操作里数据怎么变

看一次 `hits=20&offset=40` 的请求从进入到返回，窗口数据经历的旅程。

1. **参数解析**：`Query.init` 把 request map 灌进属性链，`setFieldsFrom` 按 `argumentType` 写回：`Query.hits=20`、`Query.offset=40`。setter 校验两者非负，通过。
2. **准入校验**：`SearchHandler.validateQuery` 读 `maxHits=400`、`maxOffset=1000`，20<400、40<1000，放行。若 offset=2000 就会返回"Offset of 2000 requested, configured limit: 1000"的错误 Result。
3. **YQL 表达**：`serializeSortingAndLimits` 拼出 `limit 60 offset 40`——limit 是页尾位置 60，不是返回条数 20。
4. **protobuf 下发**：`createSearchRequestBuilder` 写 `SearchRequest(hits=60, offset=40)`（这里 hits 实参为 60，即原本的 offset+hits）。内容节点按窗口收集：从第 41 条起、保留 60 条候选到第 100 条。实际实现里节点保留的是窗口内的候选，前面 40 条照样读倒排、照样打分，只是最终不返回。
5. **全局相位改写**：若选中 profile 有 global-phase，`ClusterSearcher.perSchemaSearch` 算 `useHits=max(60, rerankCount=50)=60`，`setOffset(0)`、`setHits(60)`，让内容节点从 0 开始给足 60 条。`rerankHits` 跨节点重排 50 条。
6. **切页**：`result.hits().trim(40, 20)`——`ensureSorted()` 按分数排好，`highBound=60`，下标 0–39 的被丢，40–59 的 20 条保留。然后 `query.setOffset(40)`、`setHits(20)` 复原。
7. **返回**：调用方拿到 20 条第 3 页结果，`totalHitCount` 反映全局命中总数。若总命中只有 50 条，窗口 `[40,60)` 只有 10 条落进去，返回短页 10 条——不报错。
8. **越界**：若总命中 30 条、offset=40，窗口与所有下标都不相交，`trim` 遍历后新列表里只有辅助命中（若有），返回空页。调用方看 `totalHitCount=30` 就知道越界了。

整段旅程里窗口经历了三次形态变化：字段层的 `hits=20/offset=40` → 下发与核内收集的 `hits=60/offset=40`（页尾 60）→ 返回层的 `trim(40,20)` 切出 20 条。三个数字对应三个不同阶段，读源码时不能把它们当成同一个"窗口大小"。

### 请求里没写分页参数时

若 URL 只有 `?query=text`，`Query` 用字段初值 `hits=10`、`offset=0`。`QueryProperties` 的 accessor 缺省值（`asInteger(v,10)` 与 `asInteger(v,0)`）与字段初值一致，两条路径不冲突。`serializeSortingAndLimits` 因 offset=0、hits 是默认 10 而完全不写 `limit` 子句——内容节点用自己的默认窗口收集。所以"没写分页"不是"返回 0 条"，而是"按缺省 10 条第一页"。这与显式写 `hits=10&offset=0` 在结果上等价，只是请求字符串里少了 `limit` 片段。

### 与 targetHits、rerankCount 的区别

分页的 `hits` 决定"返回多少条"，`offset` 决定"从第几条开始返回"；它们作用于最终可见结果。而 f31/f32 的 `targetHits` 决定图搜索探索多深、f45 的 `rerankCount` 决定次相位重排多少候选——这些是内部预算，不直接等于返回条数。一条查询可以同时带 `hits=10`、图搜索 `targetHits=100`、次相位 `rerankCount=50`：内部为召回与精排保留上百候选，最终只返回 10 条。把这几类"数字"混为一谈，是调分页与延迟时最常见的误判。

这条链最值得记住的是**窗口的三处放大与一次收缩**：下发时 hits 实参常是 offset+hits；全局相位时再与 rerankCount 取大；折叠时按 extraFactor 放大；最终由 trim 一次切回用户要的 hits。窗口在链中是弹性的，只有返回那一刻才定型。

### offset 翻倍的代价

把 `hits=20` 固定、`offset` 从 0 加到 1000，核内要保留的候选从 20 涨到 1020——约 51 倍。这些候选都要参与收集与排序，延迟近似线性增长。这就是深分页慢的原因，也是 `maxOffset` 缺省只有 1000 的用意：防止一个请求把保留量放大到不可控。要遍历更深的结果，正确做法是用排序键做 cursor（`field > lastSeen` 的条件查询），而不是加 offset。

## 关键取舍

**起点+数量 vs 游标。** `offset` 整数直观、易实现，但前面垫的候选照样要读，深分页昂贵且翻页间索引变更会导致重复/漏项。游标能规避这些问题，但表达复杂、要排序键支持。Vespa 选前者做通用分页，把游标留给有需求的场景自行实现。

**核内多取 vs 容器多取。** 让内容节点按 offset+hits 收集、容器 trim，好处是节点实现简单（只认窗口），代价是跨节点传输了最终不返回的候选。`totalTargetHits` 与重排数会进一步放大传输量——这是分布式检索的固有开销。

**临时改写 vs 固定窗口。** 全局相位与折叠 Searcher 改写窗口，让中间处理有足够候选；代价是窗口在链中是弹性的，调试时要跟踪每次改写与复原。`perSchemaSearch` 的"改写—切页—复原"三段式是这种设计的典型形态。

**短页/空页 vs 报错。** 命中不足就给短页、越界给空页，与"越界报错"相比对调用方更友好：分页是正常查询，不是异常操作。判断越界的责任交给 `totalHitCount`。

**辅助命中不计数。** 错误信息等辅助命中不占页位，保证"20 条"是 20 条真实文档；代价是 trim 要区分两类命中、多一层分支。

## 边界与常见误解

- **以为 offset 让核内跳过前 N 条不读，其实前面垫的候选照样收集排序**：`SearchRequest` 只带起点与数量，没有"跳过"语义，深分页因此慢。
- **以为 `hits` 就是核内保留数，其实 `offset+hits` 才是窗口大小**：`FieldCollapsingSearcher.wantedHits = offset + hits`，全局相位还与 rerankCount 取大。
- **以为 trim 按收集顺序切页，其实它先 `ensureSorted()`**：并行收集的顺序不代表全局排序，切页必须在排序后。
- **以为分页越界会报错，其实 `trim` 遍历完只给空页**：窗口与所有下标不相交就是空结果，不是错误。
- **以为命中不足时会自动补满，其实返回的是短页**：数组里有多少窗口内命中就返多少。
- **以为 `maxOffset=1000` 是硬限制，其实它来自属性链、可被 query profile 覆盖**：它是缺省天花板，不是常量。
- **以为全局相位时窗口不变，其实 `perSchemaSearch` 会 `setOffset(0)` 并放大 hits，切页后再复原**：同一 Query 在链中被临时改写。
- **以为辅助命中占页位，其实 `isAuxiliary()` 的命中无条件保留且不推进下标**：一页的条数只数具体文档。
- **以为 YQL 的 `limit N` 是取 N 条，其实 offset 非零时它写的是页尾位置 `hits+offset`**：protobuf 里才是两个独立整数。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `container-search/src/main/java/com/yahoo/search/Query.java` | `setHits` / `setOffset` / `setWindow` | 窗口字段的存取与非负校验 |
| `container-search/src/main/java/com/yahoo/search/handler/SearchHandler.java` | `validateQuery` | maxHits/maxOffset 请求准入 |
| `container-search/src/main/java/com/yahoo/search/dispatch/rpc/ProtobufSerialization.java` | `createSearchRequestBuilder` | 窗口下发到内容节点 |
| `container-search/src/main/java/com/yahoo/search/result/HitGroup.java` | `trim` / `ensureSorted` | 最终按序号切页与短页返回 |
| `container-search/src/main/java/com/yahoo/prelude/cluster/ClusterSearcher.java` | `perSchemaSearch` | 全局相位的窗口扩张、切页与复原 |
| `container-search/src/main/java/com/yahoo/prelude/searcher/FieldCollapsingSearcher.java` | `wantedHits` | 折叠场景的多轮窗口放大 |

## 参考

- [Vespa 文档：Query API](https://docs.vespa.ai/en/query-api.html)：`hits`、`offset` 参数语义与分页示例。
- [Vespa 文档：Query profile reference](https://docs.vespa.ai/en/reference/query-profile-reference.html)：`maxHits`、`maxOffset` 的限制配置。
- [Vespa 源码：HitGroup.java](https://github.com/vespa-engine/vespa/blob/master/container-search/src/main/java/com/yahoo/search/result/HitGroup.java)：trim 的切片逻辑与辅助命中保留规则。

## 与主核 / AI 的关系

分页窗口是"一个简单参数如何贯穿多层"的范例，五条工程启示如下。

1. **翻页代价要如实暴露。** `offset+hits` 决定核内保留量，深分页线性变贵。给 agent 设计分页接口时，要么明确告诉调用方代价，要么直接提供游标——别让"offset"伪装成廉价的随机访问。
2. **窗口在链中是弹性状态。** 全局相位、折叠等中间处理会放大窗口再复原。给 agent 设计可改写请求时，要把"临时改写—复原"做成成对的操作（像 `perSchemaSearch` 那样），否则后续步骤会读到被污染的窗口。
3. **排序是切页的前提。** `trim` 前必须 `ensureSorted()`——并行收集的顺序不可信。给 agent 做结果归并时，先确定全局顺序，再做任何基于位置的截断。
4. **边界情况优先返回合法结果。** 短页与空页而不是异常，把"是否越界"的判断交给 `totalHitCount`。给 agent 设计 API 时，正常边界用正常结果表达，异常只留给真正的错误。
5. **默认值与上限要分层。** `hits=10` 是默认体验，`maxHits=400`/`maxOffset=1000` 是集群保护，来自可配置的属性链。给 agent 做参数治理时，把"体验默认值"与"系统保护上限"分开，才能按租户调节而不改代码。

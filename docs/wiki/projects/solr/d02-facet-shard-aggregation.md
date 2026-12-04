---
project: solr
feature: facet-shard-aggregation
title: 分面计数的分片聚合与补偿
page_type: feature
schema_version: 1
refs:
  - path: solr/core/src/java/org/apache/solr/handler/component/FacetComponent.java
    symbols: [FacetComponent, process, getFacetCounts, modifyRequestForFieldFacets, finishStage]
  - path: solr/core/src/java/org/apache/solr/request/SimpleFacets.java
    symbols: [SimpleFacets, getTermCounts, selectFacetMethod, FacetMethod, getFacetFieldCounts]
  - path: solr/core/src/java/org/apache/solr/handler/component/RangeFacetProcessor.java
    symbols: [RangeFacetProcessor, getFacetRangeCounts]
  - path: solr/core/src/java/org/apache/solr/handler/component/PivotFacetProcessor.java
    symbols: [PivotFacetProcessor, process]
  - path: solr/core/src/java/org/apache/solr/search/facet/FacetModule.java
    symbols: [FacetModule, COMPONENT_NAME]
---
## 一句话职责

`FacetComponent` 把 `facet.field` / `facet.range` / `facet.pivot` 翻成各分片的子请求，用 overrequest 与 refine 两套补偿把「分片各自 top-N 合并后不是全局 top-N」这个误差压到可接受，再由 `finishStage` 拼成最终计数。

## 机制是什么

`FacetComponent` 是 `SearchComponent` 的子类，因此继承「prepare / process / distributedProcess / handleResponses / modifyRequest / finishStage」整套钩子。本地 `process` 只做一件事：`SimpleFacets f = newSimpleFacets(rb.req, rb.getResults().docSet, params, rb);` 然后 `rb.rsp.add(FACET_COUNTS_KEY, counts)`。真正的计算在 `SimpleFacets.getFacetFieldCounts` 与 `getTermCounts`。

`SimpleFacets` 里有一个 `FacetMethod` 枚举，四个值 `ENUM`、`FC`、`FCS`、`UIF` 对应四种计数法：`ENUM` 逐 term 用 filterCache 求交集、`FCS` 逐段计数再合并、`FC` 走全局 ord 计数、`UIF` 走 uninverted field。这是本页最核心的取舍点：**没有一种方法对所有字段都快**。四种方法在 `getTermCounts` 的 `switch` 里是四条完全独立的实现——`ENUM` 分支断言 `TrieField.getMainValuePrefix(ft) == null`，`FCS` 分支断言 `ft.isPointField() || !multiToken`，说明这个 `switch` 的前置条件已经被 `selectFacetMethod` 保证过，这里只做 `assert` 而不是重复判断。

字段级过滤器是另一条独立的维度。`newBytesRefFilter` 把 `facet.contains`（含大小写选项）、`facet.matches`（正则）、`facet.excludeTerms` 三个参数合成为一个 `Predicate<BytesRef>`，用 `Predicate.and()` 链起来；无过滤时返回 null。这些过滤器只在文本型路径生效——`FCS` 的数值分支会显式抛错：「BytesRef term filters (facet.matches, facet.contains, facet.excludeTerms) are not supported on numeric types」，同样 `facet.prefix` 在数值类型上也抛错。

分片侧误差的来源写在 `modifyRequestForFieldFacets` 的注释里。它给出三条推理：按 index 序且 `minCount == 0` 时无需 overrequest 也无需 refine；`minCount == 1` 时无需 overrequest 但需要 refine；`minCount > 1` 时可以把分片 mincount 降到 `ceil(minCount / nShards)`，因为「if minCount=10 and we have 3 shards, then at least one shard must have a count of 4 for the term」——但注释同时警告：除非 `limit == -1`，否则这样可能生成过短的列表，因为「each shard could produce a list of top 10, but some of those could fail to make it into the combined list」。

## 怎么实现的

第一跳是方法选择，在 `SimpleFacets.selectFacetMethod(field, method, mincount)`。优先级从硬到软：`type.isPointField()` 直接返回 `FCS`（注释 "Only FCS is supported for PointFields for now"）；用户没指定时，`BoolField` 且（已索引或没有 docValues）用 `ENUM`，数值类型且非多值用 `FCS`（理由是「the per-segment approach is optimal for numeric field types since there are no global ords to merge」），其余用 `FC`。再往下三条纠偏：`FC` + 数值 + 非多值 → `FCS`；`UIF` + 无 docValues + `mincount == 0` → 降级（因为 UIF 的桶来自结果集里实际出现的值，看不到不在结果集里的值）；`UIF` 且 `!field.isUninvertible()` → 降级。最后 `ENUM` 遇 `TrieField.getMainValuePrefix(type) != null` 也降级，`FCS` 遇 multiToken 字段退 `FC`。

第二跳是分片请求改写。`modifyRequestForFieldFacets` 对每个 `DistribFieldFacet dff` 先 `sreq.params.remove(paramStart + FacetParams.FACET_MINCOUNT)` 与 `remove(... FACET_OFFSET)`（**分片侧不受 offset 影响**），再算 `dff.initialLimit`：若按 count 排序且 `limit > 0`，就 `doOverRequestMath(initialLimit, overrequestRatio, overrequestCount)`。`doOverRequestMath` 的实现只有三行：`int adjustedLimit = (int) (limit * ratio) + count; return Math.max(limit, adjustedLimit);`，注释说「if the user chooses a ratio < 1, we allow it and don't 'bottom out' at the original limit until *after* we've also added the count」。默认值来自 params 读取处：`FACET_OVERREQUEST_RATIO` 缺省 `1.5`、`FACET_OVERREQUEST_COUNT` 缺省 `10`、`FACET_LIMIT` 缺省 `100`、`FACET_OFFSET` 缺省 `0`。

第三跳是 range 的例外。`modifyRequestForRangeFacets` 只做一件事：对每个 range 字段 `sreq.params.set("f." + field + ".facet.mincount", "0")` —— **range 分面在分片侧必须 mincount=0**，否则「某分片里计数为 0 的桶」会缺失，合并后区间就断了。

第四跳是 refine 补偿。当 `dff.needRefinements` 为真时，`handleResponses` 里为「真正需要精确值的那些 term」再造一条 `ShardRequest`：`purpose |= ShardRequest.PURPOSE_REFINE_FACETS`、`params.set(CommonParams.ROWS, "0")`（不要文档）、`removeMainFacetTypeParams` 去掉主分面类型参数，然后 `rb.addRequest(this, shardsRefineRequest)`。pivot 同理，用 `PURPOSE_REFINE_PIVOT_FACETS`。

第五跳是合并。`finishStage` 里先 `if (!rb.doFacets || rb.getStage() != ResponseBuilder.STAGE_GET_FIELDS) return;` —— 注释说等 `STAGE_GET_FIELDS` 是为了让 result 先存进响应，「for aesthetics」。然后按 `dff.sort` 分三支：`FACET_SORT_COUNT` 时用 `countSorted` 数组（必要时 `getCountSorted()` 重算），`FACET_SORT_INDEX` 时用 `getLexSorted()`，其它值 fallback 到 lex。按 count 排序时按 `offset` 到 `min(offset+limit, len)` 切片并在 `counts[i].count < dff.minCount` 处 `break`；按 index 排序时遍历全部再按 offset/limit 取。

## 关键取舍

**源码事实：** `selectFacetMethod` 对 `isPointField()` 直接返回 `FCS`；`FacetParams.FACET_OVERREQUEST_RATIO` 缺省 `1.5`、`FACET_OVERREQUEST_COUNT` 缺省 `10`、`FACET_LIMIT` 缺省 `100`；`doOverRequestMath` 返回 `Math.max(limit, (int)(limit * ratio) + count)`；`modifyRequestForRangeFacets` 硬设 `facet.mincount = "0"`；`modifyRequestForFieldFacets` 把分片 mincount 设为 `Math.ceil((double) dff.minCount / rb.slices.length)`；`finishStage` 的守卫是 `rb.getStage() != ResponseBuilder.STAGE_GET_FIELDS`；`FacetModule.COMPONENT_NAME = "facet_module"`（JSON Facet 是另一个组件，与 `FacetComponent` 并存）。

**架构推论：** 四种计数法不是「新旧替代」而是「按字段形态并存」，说明计数代价与字段的索引形态强相关；把它做成运行时选择而不是配置项，等于接受「同一份 schema 里不同字段走不同代码路径」。

**架构推论：** overrequest 是「用多余计算换准确率」的近似手段，refine 是「发现不够再补一次」的精确兜底；两者叠加形成「先便宜地估、再为可疑项付费」的两段式，代价是多一轮网络往返。

**架构推论：** 分片侧强制 `offset=0` 与 range 的 `mincount=0` 都是「把协调节点的语义推到分片」——分片不负责裁剪，只负责给出足够的信息，裁剪统一在 `finishStage` 做。这让合并逻辑只有一处，但分片要传更多数据。

**架构推论：** 点树字段上还有一条静默纠偏：`mincount <= 0` 且 `ft.isPointField()` 时把 `mincount` 抬到 1，并往响应头 `warnings` 里塞一句 "Raising facet.mincount from N to 1, because field X is Points-based."，注释指向 SOLR-10033 与 SOLR-11174。选择「自动抬高 + 告警」而不是直接报错，说明这个限制是已知的实现短板，作者宁愿牺牲语义精确也要让请求跑通。

**架构推论：** 四种计数法各自带着不同的功能缺口（数值类型不支持 prefix、不支持 BytesRef 过滤），这些限制写在 `switch` 分支里而不是集中在 `selectFacetMethod` 的校验点，于是「能不能用」要靠读四个分支才能推断出来。

**架构推论：** `PivotFacetProcessor` 与 `RangeFacetProcessor` 都 `extends SimpleFacets`，说明「嵌套分面」与「区间分面」是同一套基座上的两种变形，而不是独立子系统；继承带来的复用很实在（过滤器、参数解析、debug 都能共享），代价是三个类共用一份可变状态，改基类要同时验证三条路径。

**架构推论：** 老分面（`FacetComponent`）与 JSON Facet（`FacetModule`，`COMPONENT_NAME = "facet_module"`）作为两个并列组件共存，说明这套 API 经历过一次未完成的换代——新接口的流式管道没有替掉旧的四方法分派，两套合并逻辑与服务端代码同时维护。

**而有一处主核明显更强：** 主核 `engine/db/` 的聚合走 `src/query/` 的执行算子，在单进程内对已定位的页做计数，不存在「分片近似」问题；Solr 的分面必须处理 overrequest/refine 这套补偿，**根本原因是它把数据切到了多个分片、又没有全局字典**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/handler/component/FacetComponent.java` | `FacetComponent` | 分面组件的装配与调度入口 |
| `solr/core/src/java/org/apache/solr/handler/component/FacetComponent.java` | `process` | 本地路径：new SimpleFacets 并写 counts |
| `solr/core/src/java/org/apache/solr/handler/component/FacetComponent.java` | `getFacetCounts` | 按 query/field/range/interval/heatmap 顺序取数 |
| `solr/core/src/java/org/apache/solr/handler/component/FacetComponent.java` | `modifyRequestForFieldFacets` | overrequest 与分片 mincount 的改写点 |
| `solr/core/src/java/org/apache/solr/handler/component/FacetComponent.java` | `finishStage` | 等 GET_FIELDS 后统一合并与裁剪 |
| `solr/core/src/java/org/apache/solr/request/SimpleFacets.java` | `SimpleFacets` | 单节点分面计数的实现主体 |
| `solr/core/src/java/org/apache/solr/request/SimpleFacets.java` | `getTermCounts` | 逐字段按选定方法求计数 |
| `solr/core/src/java/org/apache/solr/request/SimpleFacets.java` | `selectFacetMethod` | enum/fcs/fc/uif 四选一的判据 |
| `solr/core/src/java/org/apache/solr/request/SimpleFacets.java` | `FacetMethod` | 四种计数法的枚举 |
| `solr/core/src/java/org/apache/solr/request/SimpleFacets.java` | `getFacetFieldCounts` | 多字段并发分面的调度 |
| `solr/core/src/java/org/apache/solr/handler/component/RangeFacetProcessor.java` | `getFacetRangeCounts` | 区间分面，docValues 与普通两条实现 |
| `solr/core/src/java/org/apache/solr/handler/component/PivotFacetProcessor.java` | `process` | 嵌套 pivot 分面与 refine 路径解码 |
| `solr/core/src/java/org/apache/solr/search/facet/FacetModule.java` | `FacetModule` | JSON Facet 的独立组件，与旧分面并存 |

## 参考

- [Solr 传统分面参考](https://solr.apache.org/guide/solr/latest/query-guide/faceting.html)
- [Solr JSON Facet API](https://solr.apache.org/guide/solr/latest/query-guide/json-facet-api.html)
- [Solr 分布式分面与 refine](https://solr.apache.org/guide/solr/latest/query-guide/distributed-search.html)
- [Apache Solr 源码仓库](https://github.com/apache/solr)

## 与主核 / AI 的关系

对照主核 `engine/db/`：那边的聚合在单进程里对已定位的记录做计数，没有「分片近似」；这边因为数据被切到多分片、又没有全局字典，必须引入 overrequest 与 refine。两者都在处理「分而治之后怎么准确合并」，主核靠不切，Solr 靠补偿。

**其一，近似先于精确。** overrequest 用 `limit * 1.5 + 10` 猜一个足够大的候选集，只在可疑项上再付费 refine。agent 的候选召回（检索、rerank）也该是「先粗召一大块、再对头部精排」，而不是一上来就全量精算。

**其二，把裁剪统一到一层。** 分片 `offset=0`、mincount 放宽，裁剪全在 `finishStage`。agent 的多源结果合并也应各自返回足量候选、由合并层唯一切片，避免各源自行截断导致漏项。

**其三，不该省的地方别省。** `modifyRequestForRangeFacets` 硬把 `mincount` 设 0，因为区间断了就没法合并。agent 的中间结果若参与后续拼接，就必须保留完整边界，不能中途做"看起来更精简"的过滤。

**其四，方法选择要按数据形态。** 四种计数法对应不同的字段形态，选错就慢一个量级。agent 的检索策略（关键词 / 向量 / 混合）同样应按数据形态选，而不是一套打天下。

**其五，默认值决定体感。** `limit` 缺省 100、`ratio` 缺省 1.5、`count` 缺省 10 共同定义了「默认多准、默认多贵」。agent 的默认参数同样要当作产品决策来看待。

**而有一处主核明显更强：** 主核可以在单进程内做全局精确聚合（`src/query/` 的算子直接扫已定位的数据），误差为零；Solr 的分布式分面永远带着「可能缺项」的风险，只能靠 refine 事后补救，**没有"一次给出精确全局结果"的模式**。

---
project: fastgpt
feature: dataset-search
title: 知识库多路召回与融合精排
page_type: feature
schema_version: 1
refs:
  - path: packages/service/core/dataset/search/index.ts
    symbols: [defaultSearchDatasetData]
  - path: packages/service/core/dataset/search/defaultRecall/index.ts
    symbols: [searchDatasetData]
---
## 一句话职责

把用户问题扩展成多路查询，分别走文本向量、全文、图片 caption 与图片向量召回，再加权融合、精排与预算裁剪，输出可溯源的候选块。

## 机制是什么

`defaultSearchDatasetData` 是统一入口，docstring 说明「入口层负责搜索前置编排：文本 query extension、rerank query 生成，以及后续搜索方式分发。当前只接入默认召回实现，调用方不直接依赖具体 recall 目录」。它先把 `textQueries` trim/filter/join，套一层 `withDatasetSearchPerf`（记录 `queryChars`、`searchMode`、`usingReRank`、`usingExtension`、各模型与向量计数），然后 `datasetSearchQueryExtension` 生成 `searchQueries`、`reRankQuery`、`aiExtensionResult`——**同义词装饰只扫用户原始问题**（注释：`props.textQueries` 是扩展前的输入，扩展模型生成的同义词与装饰语义无关）。

真正的召回在 `searchDatasetData`，其 docstring 把链路概括为「补充 query -> 多路召回 -> 分组融合 -> 精排/过滤 -> 输出格式化」五步，并强调几个反直觉选择：

- 图片先经 VLM 生成 caption，caption 变成一条普通文本 query，所以即使 embedding 不支持图片也有文本检索路径；
- 任一图片处理失败只丢弃该图片路径，不影响其他 query；
- rerank 只作用于用户文本召回，避免文本 rerank 误杀视觉相似结果；
- 内部图片 key 在返回前才替换为预览 URL，避免动态 URL 干扰中间去重与融合。

**权重设计是核心**：文本侧用 `embeddingWeight`（默认 0.5）融合 embedding 与 full-text：权重 `embeddingWeight` 给 embedding、`1 - embeddingWeight` 给全文；图片侧 caption 权重 0.3、原始图片向量权重 0.7；最后文本侧与图片侧用 RRF 风格融合——纯图片搜索时图片权重 1，图文混合时文本权重 1、图片 0.7。

## 怎么实现的

入口 `defaultSearchDatasetData` 用 `withDatasetSearchPerf` 包裹整个流程；`fetchVectorCount` 回调走 `getVectorCount({ teamId, datasetId }, { notifyDatasetCounted: false })`，避免重复通知。结果里 `queryExtensionResult` 只在 `aiExtensionResult` 存在时输出，携带 llmModel/requestId/秒数/token/embedding token 等完整账单信息。

`searchDatasetData` 第一步 `getImageCaptionQueries({ vlmModel, imageQueries, ... })` 只在有 VLM 与图片时执行，结果 `imageCaptionResult` 回传工作流计费。第二步 `countRecallLimit(searchMode)` 决定 embedding/full-text 候选数，三种模式（embedding/full-text/mixed）都走同一个 `multiQueryRecall`，便于统一集合范围。返回的六类结果是：文本 embedding、caption embedding、图片向量、文本全文、caption 全文、embedding tokens。

第三步在语义来源内融合：`concatWeightedRecallLists` 分别合并文本 embedding/全文与 caption embedding/全文，并给文本候选标注 `retrievalRank`（重排前序号）。仅当开启 rerank 且 `RETRIEVAL_RESULTS_LIMIT > 0` 时，取 `textRecallResults.slice(0, retrievalLimit)` 作为 `retrievalResults` 快照——注释解释「仅用于日志详情对比召回与重排。仅重排开启时产出，避免未开启重排时切了切片又没人用」。

第四步 `reRankSearchResults({ usingReRank, textRecallResults, rerankModel, query: reRankQuery, rerankWeight, rerankCandidateNum })` 只处理文本。第五步合并图片侧（caption 0.3 + 图片向量 0.7）再与文本侧按是否有文本 query 决定权重。最后统一 `removeDuplicateSearchResults`、`filterSearchResultsByScore`（`similarity` 阈值）、`filterDatasetDataByMaxTokens`（`limit` token 预算）、`attachSynonymMappingsToSearchResults`、`formatDatasetDataValues` 格式化输出。每个阶段之间都有 `if (stopSignal?.aborted) return buildAbortedSearchResponse(...)`，保留已产生的 token 统计但不返回半成品结果。

## 关键取舍

**源码事实：** `packages/service/core/dataset/search/index.ts`（90 行）docstring「调用方不直接依赖具体 recall 目录」；第 65 行注释「同义词装饰只扫『用户原始问题』」。`packages/service/core/dataset/search/defaultRecall/index.ts`（316 行）docstring 列出五步链路，并明确「rerank 只作用于用户文本召回，避免文本 rerank 误伤视觉相似结果」「只在返回前把 chunk 内容里的内部图片 key 替换为预览 URL」；第 161 行文本侧 `concatWeightedRecallLists` 用 `embeddingWeight`/`1 - embeddingWeight`；第 214-219 行 caption 0.3 / 图片向量 0.7；第 224-230 行文本与图片侧按 `hasTextQuery` 决定 1/0.7 权重。

**架构推论：** 「图片先转 caption」让不支持图片向量的模型仍能召回图片相关内容——用能力降级换覆盖范围。

**架构推论：** 「rerank 只作用于文本」是领域知识驱动的约束：文本语义打分不能评价视觉相似度。

**架构推论：** 「融合后才替换预览 URL」把不稳定引用推迟到最后一刻，保证去重键稳定。

**架构推论：** 每阶段检查 `stopSignal` 并返回带 token 统计的空结果，兼顾取消响应性与账单准确性。

而有一处主核明显更强：**召回路径的可解释性**。`retrievalResults` 快照只在开启 rerank 且配置 `RETRIEVAL_RESULTS_LIMIT > 0` 时产出，平时无法回答「这个候选为什么排第一」；PG 的 `EXPLAIN ANALYZE` 能展示每个算子的行数、耗时与过滤条件。**「排序理由要可查询」是主核更强的方向。**

对 agent 工程最直接的价值有五条。其一，**「多路召回 + 加权融合」**：agent 检索不要只依赖单一通路。其二，**「能力降级路径」**：模型不支持多模态时用 caption 兜底。其三，**「领域感知的精排范围」**：rerank 只作用于语义可比的候选。其四，**「不稳定引用延迟注入」**：去重后再加动态 URL。其五，**「取消时保留账单」**：取消不等于零成本。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `packages/service/core/dataset/search/index.ts` | `defaultSearchDatasetData` | 搜索入口与 query 扩展（90 行） |
| `packages/service/core/dataset/search/defaultRecall/index.ts` | `searchDatasetData` | 多路召回与融合精排（316 行） |

## 参考

- [FastGPT 知识库搜索入口](https://github.com/labring/FastGPT/blob/main/packages/service/core/dataset/search/index.ts)
- [FastGPT 默认召回实现](https://github.com/labring/FastGPT/blob/main/packages/service/core/dataset/search/defaultRecall/index.ts)
- [Reciprocal Rank Fusion 论文](https://plg.uwaterloo.ca/~gvcormac/cormacksigir09-rrf.pdf)
- [PostgreSQL EXPLAIN ANALYZE 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

FastGPT 的多路召回与主核（多模态数据库内核）在「**多个索引/通路如何合并成一个可信结果**」这个问题上同构——PG 的 BitmapAnd/BitmapOr 与并行计划合并就是答案。

**「embedding + full-text 加权融合」在主核里有精确对应：PG 的 `BitmapOr`。** 多个索引的候选位图合并后统一回表；FastGPT 用 `concatWeightedRecallLists` 合并两路候选。但 PG 的位图合并是确定性的，FastGPT 的权重是启发式配置。

**「caption 0.3 / 图片向量 0.7」在主核里有对照：PG 的 `enable_indexscan` / `enable_seqscan` 成本因子。** 都是用可调权重表达对不同通路的信任度。

**「rerank 只作用于文本」在主核里有对应：算子下推的能力约束。** 只有支持该操作的索引/数据类型才能参与相应算子，PG 会跳过不支持的路径。

**「预览 URL 延迟注入」在主核里有对照：TOAST 的延迟解压。** 只在最终输出时把压缩表示转成用户可见值，中间处理保持稳定表示。

**「取消时保留 token 统计」在主核里有对照：PG 的 `EXPLAIN ANALYZE` 在语句取消前收集的统计。** 部分执行也有成本，观测要覆盖非成功路径。

而有一处成熟度差距值得警惕：**FastGPT 的融合权重是静态配置、快照有环境变量开关，缺少「为什么这个候选胜出」的通用解释；PG 的 `EXPLAIN ANALYZE` 把每个算子的行数、循环次数与耗时都暴露出来**。**「结果要可解释」是 agent 检索与数据库内核的共同课题。**

对 agent 工程最直接的价值有五条。其一，**「多路召回」**：不要押注单一检索通路。其二，**「能力降级」**：多模态不可用时用文本描述兜底。其三，**「领域感知精排」**：只对语义可比的候选重排。其四，**「延迟注入不稳定引用」**：去重后再加动态 URL。其五，**「取消也计费」**：中断路径保留成本统计。

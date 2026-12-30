---
project: meilisearch
page_type: overview
display_name: Meilisearch
repo: https://github.com/meilisearch/meilisearch
license: NOASSERTION
language: Rust
stars: 59965
stars_as_of: 2026-11-23
refs:
  - path: crates/milli/src/index.rs
    symbols: [Index, db_name, NUMBER_OF_DBS, word_docids, documents]
  - path: crates/milli/src/score_details.rs
    symbols: [ScoreDetails, Rank, merge, global_score]
  - path: crates/index-scheduler/src/lib.rs
    symbols: [IndexScheduler, TickOutcome, register]
---
## 一句话职责

「开箱即用的全文搜索」——把检索拆成 LMDB 上的一组倒排库（milli）、一条任务队列驱动的增量索引流水线（index-scheduler），以及一层按 ranking rules 逐层切桶的打分模型。

## 机制是什么

**Meilisearch 的核心不是某一篇论文的实现，而是「把倒排拆成一组各有职责的 KV 库」这个结构性决定。** 盘点的 1755 个文件、约 52.67 万行里，`crates/milli` 476 文件 10.29 万行是检索内核（src 463 文件 10.04 万行：search 212 文件 3.57 万行、update 147 文件 3.62 万行、vector 20 文件 1.07 万行），`crates/index-scheduler` 280 文件 3.72 万行是调度内核（scheduler 216 文件 2.43 万行、queue 38 文件 0.53 万行），`crates/meilisearch` 517 文件 13.26 万行里 9.69 万行是集成测试，`crates/dump` 110 文件 4.29 万行负责可迁移快照，`crates/filter-parser` 54 文件 0.32 万行独立解析过滤语法。

**三个独有机制面**：

- **倒排库族即索引**：`Index` 结构体里 27 个数据库（`NUMBER_OF_DBS = 27 + Cellulite::nb_dbs()`）各承担一种关系，posting 一律是条件压缩的 RoaringBitmap，`CboRoaringBitmapCodec` 的 `THRESHOLD = 7` 让「字节长度」同时充当编码格式标识。
- **查询词派生集**：一个查询词先按字数切成 0/1/2 typo 三档（默认阈值 5 与 9），再用 Levenshtein DFA 在前缀 FST 上扫候选，收成 `NTypoTermSubset`（All / Subset / Nothing）三态子集。
- **排序规则链与桶递归**：`RankingRule::next_bucket` 把候选集切成有序桶并把「收窄后的查询」交给子规则，`bucket_sort` 用显式栈深度优先下钻，`Rank::merge` 把秩序列折成 0..1 的 ranking score。

## 怎么实现的

本文按 5 个机制域、10 篇机制页组织：A 倒排与 id 映射、B 分词与查询词派生、C 排序规则与打分、D 过滤与 facet 计数、E 任务调度与增量索引。

**A 组讲「数据怎么躺」。** `a01-inverted-index-databases` 讲 27 个库的分工、复合键编码与长度即格式；`a02-fid-docid-mapping` 讲三级 id（外部主键 / 字段名 / 批次局部号）与字段号耗尽的 `checked_add(1)`。

**B 组讲「词怎么来」。** `b01-tokenization-languages` 讲 `DocumentTokenizer` 按硬分隔符加 `MAX_DISTANCE = 8` 拉位置、语言规则「首个命中即生效」；`b02-typo-prefix-derivations` 讲 typo 预算按字数分段、`build_dfa` 三档自动机、`compute_fully_if_needed` 的惰性断言与 1000/150/50 三个候选上限。

**C 组讲「顺序怎么定」。** `c01-ranking-rules` 讲七条默认规则（`Sort` 夹在 `AttributeRank` 与 `WordPosition` 之间）、`next_bucket` 的 universe 不变量与只取一页的 `max_len_to_evaluate`；`c02-ranking-score` 讲 `Rank::merge` 的混合进制折算、sort/geoSort 不参与打分、`Skipped` 折算成 0 分。

**D 组讲「条件怎么选」。** `d01-filter-expression` 讲 nom 递归下降（`parse_filter` 用 `eof` 强制吃完）与 `FilterCondition` 到 `IndexFilter` 的两棵树；`d02-facet-distribution` 讲 `FacetGroupKey{field_id, level, left_bound}` 的分层键、`LevelEntry` 的堆序遍历与 3000 阈值的双路径。

**E 组讲「写怎么排」。** `e01-index-scheduler-tasks` 讲 `register` 的三道门（40% 水位、失败清理、唤醒）、`TickOutcome` 三态与 `catch_unwind` 包住 tick；`e02-incremental-indexing-pipeline` 讲 grenad 外部排序、`ChunkAccumulator` 攒组与 `merge_cbo_bitmaps` 的增量归并公式。

**盘点范围**：1755 文件 / 52.67 万行；`crates/meilisearch` 13.26 万行、`crates/milli` 10.29 万行、`crates/index-scheduler` 3.72 万行、`crates/dump` 4.29 万行、`crates/meilisearch-types` 1.05 万行、`crates/filter-parser` 0.32 万行；另有 `external-crates` 85 文件 1.21 万行与 `workloads` 28 文件 0.76 万行。源码锚点 `meilisearch@本地 codeload tarball`（无 git 元数据）。

- **v2 新增**：[`f01-schema-field-id-allocation.md`](f01-schema-field-id-allocation.md) —— 字段 ID 分配：名字压缩成 u16、删除留空洞与并发分配
- **v2 新增**：[`f02-external-internal-docid-mapping.md`](f02-external-internal-docid-mapping.md) —— 文档 ID 映射：业务主键换 u32、空洞号复用与映射位图同事务提交

- **v2 新增**：[`f05-settings-configurable-fields.md`](f05-settings-configurable-fields.md) —— Settings 三态、异步 task 与按字段判定的后台重索引

- **v2 新增**：[`f06-field-distribution-stats.md`](f06-field-distribution-stats.md) —— 字段分布：BTreeMap 计数、delta 累计与全量重算

- **v2 新增**：[`f07-inverted-index-batch-extract-merge.md`](f07-inverted-index-batch-extract-merge.md) —— 倒排批量抽取：五张缓存、DelAdd 增量与有序归并写库

- **v2 新增**：[`f04-document-extract-writeback.md`](f04-document-extract-writeback.md) —— 文档提取写回：一次导入拆成词项、facet、地理、向量多路增量，先抽取后归并再写库

- **v2 新增**：[`f08-fst-dictionary.md`](f08-fst-dictionary.md) —— 词项字典与 FST：前缀共享状态、按字节走状态查词，查不到直接返回空位图

- **v2 新增**：[`f09-roaring-bitmap.md`](f09-roaring-bitmap.md) —— 文档位图 Roaring 编码：桶/容器层次、按 7 元素阈值条件压缩、位图交并差

- **v2 新增**：[`f11-search-param-parsing.md`](f11-search-param-parsing.md) —— 搜索参数解析：SearchQuery 宽表、占位查询与查询图分派

- **v2 新增**：[`f12-query-graph-terms.md`](f12-query-graph-terms.md) —— 查询图与词项连接：节点、边、ngram 捷径与简化

- **v2 新增**：[`f13-prefix-exact-match.md`](f13-prefix-exact-match.md) —— 前缀与精确匹配：前缀派生与 exactness 三档桶排

- **v2 新增**：[`f14-filter-expression-eval.md`](f14-filter-expression-eval.md) —— 过滤表达式解析与求值：文本树到字段号树、算子白名单与位图集合归约

- **v2 新增**：[`f15-synonyms-stopwords.md`](f15-synonyms-stopwords.md) —— 同义词与停用词：派生集合里的同义短语与两侧一致的虚词过滤

- **v2 新增**：[`f16-match-strategy-tolerance.md`](f16-match-strategy-tolerance.md) —— 匹配策略与容错等级：删词成本、图简化与按词长分级的编辑距离预算

- **v2 新增**：[`f17-ranking-rules-pipeline-funnel.md`](f17-ranking-rules-pipeline-funnel.md) —— 排名规则管线与漏斗：规则切桶、父桶查询下传与凑够一页就停

- **v2 新增**：[`f18-words-rule-query-term-matching.md`](f18-words-rule-query-term-matching.md) —— Words 规则：命中词数分桶、匹配策略编译成删词成本与子图下传

- **v2 新增**：[`f19-typo-rule-edit-distance-tolerance.md`](f19-typo-rule-edit-distance-tolerance.md) —— Typo 规则：编辑距离自动机派生错拼词、按词长分档与容错分桶

- **v2 新增**：[`f20-proximity-rule-adjacency-position.md`](f20-proximity-rule-adjacency-position.md) —— Proximity 规则：位置距离有界量化、词对距离索引与按成本分桶

- **v2 新增**：[`f21-sort-rule-custom-sorting.md`](f21-sort-rule-custom-sorting.md) —— Sort 规则：可排序字段列式值、按值分桶下钻与两道配置校验

- **v2 新增**：[`f22-exactness-exact-attributes.md`](f22-exactness-exact-attributes.md) —— Exactness 与精确属性：字段级三档桶、词级精确边与 exactAttributes 分组

- **v2 新增**：[`f23-ranking-score-normalization.md`](f23-ranking-score-normalization.md) —— 排序分与 ranking score 归一：局部 Rank、混进制 Rank::merge 与 `_rankingScore` 导出

- **v2 新增**：[`f24-geo-sort-distance-ranking.md`](f24-geo-sort-distance-ranking.md) —— 地理排序与距离：RTree 最近邻缓存、haversine 距离归桶与 `_geoDistance` 展示字段

- **v2 新增**：[`f25-distinct-dedup-field.md`](f25-distinct-dedup-field.md) —— Distinct 去重：distinctAttribute 的 best 先到、excluded 位图与多处重复应用

- **v2 新增**：[`f26-async-task-autobatching.md`](f26-async-task-autobatching.md) —— 异步任务与自动批：索引内合批、停止原因、提交、部分失败与已保存批次

- **v2 新增**：[`f27-task-status-progress.md`](f27-task-status-progress.md) —— 任务状态与进度：TaskView 字段、内存覆盖、任务查询与管理、清理与业务数据边界

- **v2 新增**：[`f28-snapshot-dump-consistency.md`](f28-snapshot-dump-consistency.md) —— 快照与转储的一致性：副本目录、待办文件、Dump 导出与导入重建的边界

- **v2 新增**：[`f29-tenant-token-isolation.md`](f29-tenant-token-isolation.md) —— 租户令牌与范围隔离：Bearer 策略、签章规则、Key 范围合取与派生内容的调用点

- **v2 新增**：[`f30-service-startup-options.md`](f30-service-startup-options.md) —— 服务配置与启动：TOML／环境／命令行优先级、参数转换、启动限制和后台定时

- **v2 新增**：[`f31-prometheus-metrics.md`](f31-prometheus-metrics.md) —— Prometheus 指标与监控：HTTP 直方图、取样 gauge、批次窗口与搜索许可

- **v2 新增**：[`f32-swap-indexes.md`](f32-swap-indexes.md) —— 索引交换与改名：名称到 UUID 的映射、历史任务替换、统一提交与 rename 分支
- **v2 新增**：[`f42-autobatch-primary-key-guard.md`](f42-autobatch-primary-key-guard.md) —— 自动批的主键守卫：未指定、待定与明确名称的三层约束，以及冲突时为何断开批次
- **v2 新增**：[`f43-file-store-temp-then-persist.md`](f43-file-store-temp-then-persist.md) —— 更新文件的两段生命：临时名写入、改名落位、点开头即未完成的目录约定
- **v2 新增**：[`f44-roaring-bitmap-length-codecs.md`](f44-roaring-bitmap-length-codecs.md) —— 位图长度三解码器：平铺除法、容器逐个累加、按字节长度反推编码方式
- **v2 新增**：[`f45-refcell-yield-and-rayon-init.md`](f45-refcell-yield-and-rayon-init.md) —— 借用失败的礼让循环与三个出口、并行初始化的一次错误收敛、两种错误的两种寿命
- **v2 新增**：[`f46-permissive-json-pointer-contained-in-and-array-descend.md`](f46-permissive-json-pointer-contained-in-and-array-descend.md) —— 宽松路径的整查与按点拆后缀、两头都算包含的剪枝、数组透明与下标栈、更新文件的临时落盘约定
- **v2 新增**：[`f47-routes-macro-path-attribute-proxy.md`](f47-routes-macro-path-attribute-proxy.md) —— 属性宏的三条拒绝与原样代理、按函数名生成结构体、请求体三分支
- **v2 新增**：[`f48-build-info-describe-tag-classification.md`](f48-build-info-describe-tag-classification.md) —— 四种标签归类与三条解析规则、option_env 九个缺值路、build.rs 的 vergen 与 MEILI_NO_VERGEN
- **v2 新增**：[`f49-setting-maps-defaults-and-enabled-flags.md`](f49-setting-maps-defaults-and-enabled-flags.md) —— 排序表的星号兜底与两条补键路径、两张布尔开关的默认值差异、外键整组替换与权重映射的 None 与零
- **v2 新增**：[`f50-uuid-codec-and-ureq-config-wrapper.md`](f50-uuid-codec-and-ureq-config-wrapper.md) —— 16 字节键的 heed 编解码器（借出去不复制）、ureq 配置的新类型包装（Deref + 按策略建 Agent + prepare）
- **v2 新增**：[`f51-facet-values-sort-and-ips-policy.md`](f51-facet-values-sort-and-ips-policy.md) —— FacetValuesSort 三变体与 OrderBy 双向 From；ExternalRequestResolver 先内层解析再逐个 check_socket_addr，一个不行就 BadUri
- **v2 新增**：[`f52-dump-v2-response-error-and-meta-shapes.md`](f52-dump-v2-response-error-and-meta-shapes.md) —— dump reader v2 的两个小文件：ResponseError（驼峰、code 跳过 serde、测试才 Serialize）与 IndexUuid／DumpMeta
- **v2 新增**：[`f53-dump-error-enum.md`](f53-dump-error-enum.md) —— dump crate 的 Error 枚举：五个变体（三个 transparent+from），错误码只有 Io 转发原码、其余都是 Internal
- **v2 新增**：[`f54-heed-codecs-fst-set-ref-obkv.md`](f54-heed-codecs-fst-set-ref-obkv.md) —— milli 的四个 heed 编解码器：FstSet / StrRef / BytesRef / Obkv
- **v2 新增**：[`f33-flatten-json-path-collision.md`](f33-flatten-json-path-collision.md) —— 嵌套 JSON 扁平化：两遍收集再补位、路径碰撞并成数组、数组层级压平面对象层级保留
- **v2 新增**：[`f55-federated-weighted-scores-compare.md`](f55-federated-weighted-scores-compare.md) —— Meilisearch 的加权分比较：先比迭代器、None 退全局分
- **v2 新增**：[`f56-community-network-stubs.md`](f56-community-network-stubs.md) —— Meilisearch 社区版 Network：shards 恒 None、sharding 恒 false
- **v2 新增**：[`f57-asc-desc-member-and-error-mapping.md`](f57-asc-desc-member-and-error-mapping.md) —— Meilisearch 的 asc_desc：Member 两种目标、AscDesc 拆方向、AscDescError 到两种六变体错误

## 关键取舍

**源码事实：** 倒排被拆成库族而非索引树 —— `crates/milli/src/index.rs` 的 `Index` 持有 27 个数据库并写死 `NUMBER_OF_DBS = 27 + Cellulite::nb_dbs()`，`CboRoaringBitmapCodec` 的 `THRESHOLD = 7` 让字节长度同时决定编码方式。排序不是算总分 —— `crates/milli/src/search/new/bucket_sort.rs` 的 `max_len_to_evaluate` 在默认路径上只等于 `length`，够一页就停。写路径全异步 —— `crates/index-scheduler/src/lib.rs` 的 `TASK_SCHEDULER_SIZE_THRESHOLD_PERCENT_INT = 40` 与三态 `TickOutcome` 界定了队列行为。增量更新是集合运算 —— `crates/milli/src/update/new/merger.rs` 的 `merge_cbo_bitmaps` 用 `(&current - (&del - &add)) | (add - del)` 一步算出新位图。

**架构推论：** 「一种关系一个库 + 复合维度编进键」让查询侧全部退化成前缀区间读，代价是库数被常量钉死、增删一类倒排要同改两处，且没有任何元数据声明「这些库属于哪个索引版本」。

**架构推论：** 「切桶而非打分排序」让规则之间能传递收窄后的查询，代价是每条规则都要自守「桶内 universe 是父桶子集」这条不变量，写错就是静默少结果。

**架构推论：** 「写全异步 + 模糊匹配有预算」把可观测性与可复现性一起降级：前者靠任务状态轮询，后者靠 1000/150/50 三道候选上限，截断即不确定性。

**而有一处主核明显更强：** 主核 `engine/db/` 把这五件事都做成了可查询、可回退的结构 —— catalog 目录视图、WAL 的 redo/undo、段的显式四步时序（标 MERGING → 写新段 → 标 DEAD → 回收页）、页池按连续块发放、以及 `FtSegment` 的 `page_reads` 这类直接度量；meilisearch 的执行路径与存储边界基本只靠命名约定维系，崩溃后也只能靠任务状态与 `main` 库里的版本键兜底。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `crates/milli/src/index.rs` | `Index` / `db_name` / `NUMBER_OF_DBS` | 索引即环境加 27 个倒排库 |
| `crates/milli/src/heed_codec/mod.rs` | `CboRoaringBitmapCodec` | 长度即格式的条件位图编码 |
| `crates/milli/src/fields_ids_map.rs` | `FieldsIdsMap` | 字段名到 u16 字段号的双向映射 |
| `crates/milli/src/update/new/extract/searchable/tokenize_document.rs` | `DocumentTokenizer` | 分词与跨句位置代价 |
| `crates/milli/src/search/new/query_term/compute_derivations.rs` | `compute_fully_if_needed` | typo 与前缀派生的惰性门 |
| `crates/milli/src/search/new/bucket_sort.rs` | `bucket_sort` | 深度优先切桶与分页取数 |
| `crates/milli/src/score_details.rs` | `Rank` / `merge` | 混合进制折算成 0..1 分 |
| `crates/filter-parser/src/lib.rs` | `parse_filter` | 过滤文法与文本层条件树 |
| `crates/milli/src/search/facet/facet_distribution.rs` | `FacetDistribution` | facet 计数的双路径与三档排序 |
| `crates/index-scheduler/src/scheduler/mod.rs` | `Scheduler` / `tick` | 六步状态迁移与结局分支 |
| `crates/milli/src/update/new/merger.rs` | `merge_cbo_bitmaps` | del/add 增量归并公式 |

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)
- [Meilisearch 官方文档](https://www.meilisearch.com/docs)
- [Meilisearch 博客：桶排序如何工作](https://www.meilisearch.com/blog/bucket-sort)
- [charabia：多语言分词库](https://github.com/meilisearch/charabia)
- [grenad：外部排序与归并库](https://github.com/meilisearch/grenad)
- [heed：LMDB 的 Rust 封装](https://github.com/meilisearch/heed)

## 与主核 / AI 的关系

Meilisearch 与主核（`engine/db/`）是两套把「搜索」塞进 KV 存储的不同答案：前者把倒排铺成一组库，后者把全文做成一个带段结构的模态。

**「27 个库的分工」对应主核 `ft_segment` 的字典区与倒排区。** 主核用段头字段（`doc_count` / `total_len` / `dict_start` / `post_start`）显式声明边界，可校验、可回收；Meilisearch 用 `db_name` 的命名约定维系边界，没有任何字段声明归属。**差别在主核的边界是数据，Meilisearch 的边界是名字。**

**「桶排序」对应主核的 BM25 单公式排序。** 主核 `ft_bm25_score` 是闭式的、可对照 TF-IDF 基准验算的；Meilisearch 的排序分是七条规则折叠出的混合进制比值，没有闭式表达，也没有「关掉索引后应得同样顺序」的基准实现。

**「任务队列」对应主核的事务与 WAL。** 主核一次写入的成败由提交点决定，崩溃从 WAL 重放；Meilisearch 的持久化对象是任务，数据变更发生在 tick 里，崩溃后重放的是任务状态。

**「增量 del/add 改写」对应主核的不可变段合并。** 主核删除只打 tombstone、合并时才物理丢弃，因此老段在合并前始终可读；Meilisearch 直接改写旧位图，删除立即生效且不可回退。

**「40% 水位」对应主核的 pager 分配失败。** 主核在事务内因空间不足失败并回滚；Meilisearch 提前拒绝写入但豁免删除与取消任务。

对 agent 工程最直接的五条启示：其一，**把「边界」写成数据而不是命名约定**——主核的段头字段就是范本；其二，**打分公式要么能闭式写出，要么必须有一条无索引基准**；其三，**增量更新的「既删又加」项必须显式**，漏掉就是误删；其四，**降级与不确定性要出现在返回值里**，`degraded`、`Skipped` 都比注释可靠；其五，**上限要么是类型宽度、要么是单点常量**，`u16` 字段号与 `THRESHOLD = 7` 是同一种工程审慎。

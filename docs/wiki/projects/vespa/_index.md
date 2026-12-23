---
project: vespa
page_type: overview
display_name: Vespa
repo: https://github.com/vespa-engine/vespa
license: Apache-2.0
language: Java
stars: 7196
stars_as_of: 2026-11-23
schema_version: 1
refs:
  - path: searchlib/src/vespa/searchlib/queryeval/blueprint.h
    symbols: [Blueprint, HitEstimate]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index.h
    symbols: [HnswIndex, search_layer]
  - path: searchlib/src/vespa/searchlib/features/bm25_feature.cpp
    symbols: [Bm25Executor, Bm25Blueprint]
  - path: config-model/src/main/java/com/yahoo/config/model/ConfigModelRepo.java
    symbols: [ConfigModelRepo, topologicalSort]
---
## 一句话职责

Vespa 是大规模实时搜索与向量检索平台：把文档建模、查询规划、近似最近邻、全文打分、张量表达式、容器编排、配置部署与分布存储串成一套可组合的引擎。

## 机制是什么

本组选出的 10 个机制都能在源码里逐行验证，覆盖一条完整链路：**文档进入（A）→ 查询计划与 ANN 召回（B）→ 打分与排序（C）→ 表达式与容器编排（D）→ 配置与分布存储（E）**。

三个独有面值得先点出来。其一，**`Blueprint` 是带命中估计与代价等级的迭代器工厂树**，不是直接的搜索迭代器；`WeakAndBlueprint` / `RankBlueprint` 都是可优化的中间节点，先优化排序再生成迭代器。其二，**HNSW 与 BM25 两种召回并存**：`HnswIndex` 实现分层小世界图，单写多读无锁、generation tracking、deadline 与过滤优先；`Bm25Executor` 在 docid 上直接按词频/字段长度/IDF 算分，数据缺失时降级。其三，**配置模型与内容节点分布**：`ConfigModelRepo` 用依赖图 + 拓扑排序把 services.xml 变成配置生产树，`BTreeBucketDatabase` 用单写多读 B+树维护 bucket 副本元数据。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：**A 文档与本地索引（2 篇）、B 查询计划与近似最近邻（2 篇）、C 排序框架与全文打分（2 篇）、D 张量表达式与容器查询（2 篇）、E 配置部署与分布存储（2 篇）**。

**A 组讲「文档进入」。** 文档类型那一篇讲 **`DocumentType` 以 `StructDataType contentStructType` 定义结构、以 `inherits` 表达继承**，*`Document` 的 `internalSetId` 拒绝类型不匹配的文档 ID*，*`getSerializedSize` 真写一遍、`getApproxSize` 固定 4096*。元数据存储那一篇讲 **`DocumentMetaStore` 同时实现四个接口**，*正向 lid→元数据用 `TypeStableVectorBase` 直接寻址、反向 gid→lid 用 B 树*，*单一写迭代器 + generation 回收支撑单写多读*。

**B 组讲「召回计划」。** 蓝图那一篇讲 **`Blueprint` 的 `HitEstimate` / `State` 位域 / `cost_tier`**，*线程局部 `bind_opts` 控制规划期排序*，*`WeakAndBlueprint` 把 `_n` / `_weights` / `StopWordStrategy` 建成节点状态*。HNSW 那一篇讲 **从入口层逐层 `find_nearest_in_layer`、第 0 层 `search_layer`**，*`exploration_slack` 与 `deadline->is_missed()` 控制召回/延迟*，*`ReachabilityResult` 量化删点后的图可达性*。

**C 组讲「打分排序」。** BM25 那一篇讲 **`Bm25Executor::execute` 的分子/分母公式与 `degraded_score` 降级**，*`QueryTerm` 把 IDF 预乘进 `idf_mul_k1_plus_one`*，*`label:` 参数让打分只作用于带标签的词*。排名程序那一篇讲 **`RankProgram` 的 `LazyValue` 惰性求值与 setup 期常量折叠**，*五个独立 resolver 分别服务初排/精排/match/summary/dump*，*`SortSelection` 与 `MutateOperation` 把策略做成配置*。

**D 组讲「表达式与容器」。** 张量表达式那一篇讲 **`Function` AST → `TensorFunction` 中间表示 → `InterpretedFunction::Instruction` 三级 IR**，*`Child::set()` 支持自底向上原地优化*，*`SymbolExtractor` 是排名框架的语法扩展点*。容器查询那一篇讲 **`Searcher` 责任链的五种角色共用 `search(Query, Execution)`**，*`SearchChain` 构造后不可变、同名 searcher 取最高版本*，*`StreamingVisitor` 把查询树序列化成 protobuf 交给 searchvisitor 插件*。

**E 组讲「部署与分布」。** 配置模型那一篇讲 **`ConfigModelRepo` 从 services.xml 解析 XML id、由 registry 找 builders**，*`ModelGraphBuilder.topologicalSort()` 决定构建顺序*，*先 earlyProvisioning 再 doBuildModels，最后 prepare*。存储分布那一篇讲 **`BTreeBucketDatabase` 的无锁单写多读 B+树与 `(gc_timestamp << 32) | array_ref` 复合键**，*读必须持 `acquire_read_guard`*，*`BucketOwnershipCalculator` 用 super bucket 缓存优化顺序遍历*。

**盘点范围**：codeload tarball 共 **22684 文件 / 约 349 万行**，其中 Java 8212 文件约 100 万行、C++ 4076 文件约 66 万行、头文件 3585 个约 25 万行。主要分区：`searchlib/` 38 万行、`vespalib/` 31 万行、`config-model/` 20 万行、`container-search/` 19 万行、`searchcore/` 14 万行、`storage/` 11 万行、`document/` 10 万行、`eval/` 5 万行。源码锚点 `vespa@codeload-tarball`（无 .git，refs 指向该 tarball 的真实源码路径）。`--src-prefix` 用逗号分隔多前缀：document/searchcore/searchlib/eval/container-search/config-model/storage。

- **v2 新增**：[`f75-embed-expression.md`](f75-embed-expression.md) —— EmbedExpression 的张量形状、模型调用、上下文与动态批处理
- **v2 新增**：[`f76-ngram-expression.md`](f76-ngram-expression.md) —— NGramExpression 的区间标注、简单/完整表示与语言学切分边界
- **v2 新增**：[`f77-tokenize-expression.md`](f77-tokenize-expression.md) —— TokenizeExpression 的语言参数、词项标注、词干选择与错误边界
- **v2 新增**：[`f01-schema.md`](f01-schema.md) —— Schema 持有的五张表与 .sd 的三端约束，以及 rank-profile 跨 schema 注册的两套键口径

- **v2 新增**：[`f02-sd-document-type.md`](f02-sd-document-type.md) —— SDDocumentType 的字段表、结构展开与声明期/运行期分界

- **v2 新增**：[`f03-document-type.md`](f03-document-type.md) —— 运行期 DocumentType 的注册冻结、两条查字段路径与造文档时序

- **v2 新增**：[`f04-sdfield.md`](f04-sdfield.md) —— SDField 的索引/属性开关集合、派生期校验分叉与三种声明组合

- **v2 新增**：[`f05-document-assembly.md`](f05-document-assembly.md) —— 文档构造、按字段 ID 落槽、类型错配拒绝与序列化落盘

- **v2 新增**：[`f06-field-value-family.md`](f06-field-value-family.md) —— FieldValue 值类分层、字段类型匹配矩阵与语言词元指向关系

- **v2 新增**：[`f07-tensor-cross-end-bridge.md`](f07-tensor-cross-end-bridge.md) —— TensorFieldValue 跨端桥接、带类型头序列化与维度错配整体拒绝

- **v2 新增**：[`f11-fieldsets.md`](f11-fieldsets.md) —— FieldSets 的名字清单与内置集/用户集两张表、继承覆盖与部署期校验

- **v2 新增**：[`f12-imported-fields.md`](f12-imported-fields.md) —— ImportedFields 的三元组解析、属性字段强校验与跨类型取数的多跳代价

- **v2 新增**：[`f13-schema-parser-jj.md`](f13-schema-parser-jj.md) —— SchemaParser.jj 的记号归约、嵌套字符流回退与语法/语义两条报错路径

- **v2 新增**：[`f09-bucket-id-space.md`](f09-bucket-id-space.md) —— BucketId 的 6 位计数+58 位标识布局、分裂与前缀包含判定，以及 BucketSpace 的独立命名空间维

- **v2 新增**：[`f10-document-update.md`](f10-document-update.md) —— DocumentUpdate 的两类增量更新容器、字段路径编译与树上应用、单字段原子与整次不原子的边界

- **v2 新增**：[`f14-index-schema.md`](f14-index-schema.md) —— IndexSchema 的声明到 posting 三段装配、类型展平与属性字段跳过分叉

- **v2 新增**：[`f15-attribute-fields.md`](f15-attribute-fields.md) —— 属性清单的两张 map 汇总、复杂字段拆列与类型到列编码的映射

- **v2 新增**：[`f16-attribute-type.md`](f16-attribute-type.md) —— Attribute 的类型/多值声明、单值与多值存储对比及配置期校验分叉

- **v2 新增**：[`f17-multi-value-attribute.md`](f17-multi-value-attribute.md) —— 多值属性按文档分段的值+权重布局、权重阈值过滤与改权重整段重算

- **v2 新增**：[`f18-derived-processor-pipeline.md`](f18-derived-processor-pipeline.md) —— 处理器固定顺序、共享可变 Schema、校验排变换之后与异常即终止的管线语义

- **v2 新增**：[`f19-hnsw-index-params.md`](f19-hnsw-index-params.md) —— 三项图参数的可选声明、overrideFrom 默认继承与留空/设零之别，以及 Java 到 C++ 的传递链

- **v2 新增**：[`f20-compound-field-index.md`](f20-compound-field-index.md) —— 数组与结构体字段展开成叶子索引的两维规则与不支持叶子的派生期拒绝

- **v2 新增**：[`f21-document-type-repo.md`](f21-document-type-repo.md) —— 文档类型注册表的双表映射、按名查类型时序与不可变快照的持有关系

- **v2 新增**：[`f22-derived-configuration.md`](f22-derived-configuration.md) —— 派生配置的汇总门面、按依赖装配与统一校验、经 producer 树分发的整包成败边界

- **v2 新增**：[`f23-text-attribute-dual.md`](f23-text-attribute-dual.md) —— 同字段的文本通道与属性通道分工：倒排与列存各存一份、双开付两份存储

- **v2 新增**：[`f24-field-language.md`](f24-field-language.md) —— 字段语言设置：set_language 写上下文、tokenize 按语言规则切词、未设语言回落英语

- **v2 新增**：[`f25-hnsw-single-multi.md`](f25-hnsw-single-multi.md) —— HnswIndex 双型：SINGLE 恒等映射一文档一节点、MULTI 受管映射一文档多节点，共用同一套图算法

- **v2 新增**：[`f26-hnsw-graph-levels-links.md`](f26-hnsw-graph-levels-links.md) —— HnswGraph 的层数组与邻接链表双存储、缓冲分段与入口原子量

- **v2 新增**：[`f27-hnsw-index-config.md`](f27-hnsw-index-config.md) —— HnswIndexConfig 五字段的定义、工厂装配与两阶段门槛分叉

- **v2 新增**：[`f28-hnsw-insert-connect-prune.md`](f28-hnsw-insert-connect-prune.md) —— 插入建图：逐层探索候选、启发式选边、connect_new_node 三段式双向连边与邻居收缩

- **v2 新增**：[`f29-hnsw-remove-reconnect.md`](f29-hnsw-remove-reconnect.md) —— 图移除与连通修复：remove_node 逐层拆边、换入口，mutual_reconnect 有预算补边

- **v2 新增**：[`f30-nearest-neighbor-item.md`](f30-nearest-neighbor-item.md) —— NearestNeighborItem 只存字段名与张量名、序列化下发，核内按名字取张量走图搜索与拒绝分叉

- **v2 新增**：[`f31-target-hits.md`](f31-target-hits.md) —— targetHits 从注解到 resolveTargetHits、按内容份额摊与保底，驱动 perform_top_k 的探索深度与距离停止判据

- **v2 新增**：[`f32-multi-node-hits.md`](f32-multi-node-hits.md) —— totalTargetHits 按 contentShare 两轮摊到各节点、minTargetHits 托住小分片，校验器拒互斥口径

- **v2 新增**：[`f33-approximate-slack.md`](f33-approximate-slack.md) —— 近似阈值管精确回退、explorationSlack 放宽动态距离门槛、放大系数封顶，三者改变图搜索路径与召回边界

- **v2 新增**：[`f34-nn-index-factory.md`](f34-nn-index-factory.md) —— DefaultNearestNeighborIndexFactory 按参数选型造图、m 值的三处分派与派生期拒绝闸门

- **v2 新增**：[`f35-query-request.md`](f35-query-request.md) —— Query 四段字段布局、init 拆包时序与缺省/显式的属性链优先级

- **v2 新增**：[`f36-query-item-tree.md`](f36-query-item-tree.md) —— 项树自底向上求值：And取交/Or取并/Not取差/WeakAnd按权重累积，换树形即换结果

- **v2 新增**：[`f37-filter-first.md`](f37-filter-first.md) —— 强过滤向量查询的先过滤后探索路径：两到三跳收集可见邻居，省距离计算但可能损失召回

- **v2 新增**：[`f38-distance-threshold.md`](f38-distance-threshold.md) —— 距离阈值与 k 截断两道闸：换算、动态堆、相位恢复与返回数不足的成因

- **v2 新增**：[`f39-global-filter.md`](f39-global-filter.md) —— 全局过滤器白名单：四种实现、位图生成与图搜索中挡结果不挡导航的可见性约束

- **v2 新增**：[`f40-weakand-threshold-targets.md`](f40-weakand-threshold-targets.md) —— WeakAnd 的动态阈值与探索目标：分数堆回写、按份额折算与扫描量兑换

- **v2 新增**：[`f41-dotproduct-item.md`](f41-dotproduct-item.md) —— DotProductItem：词到整数的权重映射、queryeval 左堆推进与 raw score 累加、匹配项与排序项语义分叉

- **v2 新增**：[`f42-phrase-near-positions.md`](f42-phrase-near-positions.md) —— 短语与近邻位置项：posting 位置序列严格对齐、Near 优先队列滑动窗口与负项排除

- **v2 新增**：[`f43-prefix-range-filters.md`](f43-prefix-range-filters.md) —— 前缀字典区间定位、范围开闭四项一致、集合压成属性倒排，选错项即退化扫描

- **v2 新增**：[`f44-ranking-profile-selection.md`](f44-ranking-profile-selection.md) —— Ranking 的 profile 名校验与查询期参数两条通道、请求优先回落、内容节点对候选分相算分

- **v2 新增**：[`f45-rankprofile-three-phases.md`](f45-rankprofile-three-phases.md) —— RankProfile 三段表达式与三段重排数的分段布局、候选逐段收窄的相位求值、match-phase 两道部署校验与降级

- **v2 新增**：[`f46-rankfeatures-value-table.md`](f46-rankfeatures-value-table.md) —— RankFeatures 的 LinkedHashMap 值表、单格张量降值、query/美元前缀搬移与二进制编码

- **v2 新增**：[`f47-query-canonicalizer-shape.md`](f47-query-canonicalizer-shape.md) —— QueryCanonicalizer 孩子优先的五步改写、同型拍平与不可约禁区、形状收敛与节点上限

- **v2 新增**：[`f48-paging-hits-offset.md`](f48-paging-hits-offset.md) —— hits/offset 窗口字段与上限校验、protobuf 下发、HitGroup.trim 切页、深分页代价与短页空页

- **v2 新增**：[`f49-shard-hit-merge.md`](f49-shard-hit-merge.md) —— 两层并行的分片结果归并、TopK 概率截断、双指针按序合并去重与全局窗口切页

- **v2 新增**：[`f50-search-chain-execution.md`](f50-search-chain-execution.md) —— 链规格的继承/排除/版本求交、依赖拓扑排序与 Execution 的游标推进、短路的语义与性能

- **v2 新增**：[`f51-query-profile-freeze-variants.md`](f51-query-profile-freeze-variants.md) —— QueryProfile 三块内容、级联冻结与只读共享、变体特异性选择与编译期摊平

- **v2 新增**：[`f52-tensor-type.md`](f52-tensor-type.md) —— TensorType 的维度表、三种标签、派生子类型与类型串解析三道闸

- **v2 新增**：[`f53-tensor-type-parser.md`](f53-tensor-type-parser.md) —— TensorTypeParser 的类型串逐段解析、三类报错分叉与成功失败状态差异

- **v2 新增**：[`f54-tensor-address.md`](f54-tensor-address.md) —— TensorAddress 的稠密下标换算、部分地址圈子空间与地址粒度差异

- **v2 新增**：[`f55-indexed-tensor.md`](f55-indexed-tensor.md) —— IndexedTensor 的行优先格子数组、地址折下标原地读写与稠密/稀疏取舍

- **v2 新增**：[`f56-join.md`](f56-join.md) —— Join 的五路算法分派、共同维度标签对齐、独有维度展开与结果规模乘积

- **v2 新增**：[`f57-concat.md`](f57-concat.md) —— Concat 的目标维度相加、缺轴补 unitTensor、稠密/稀疏两条拼接路径与偏移规则

- **v2 新增**：[`f58-reduce.md`](f58-reduce.md) —— Reduce 的三条求值路径、七个聚合器与结果类型推导

- **v2 新增**：[`f59-map.md`](f59-map.md) —— Map 的逐格 applyAsDouble、类型只抬不换形与 MapSubspaces 分界

- **v2 新增**：[`f60-rename.md`](f60-rename.md) —— Rename 的维度改名、丢维校验与零拷贝 withType 路径
- **v2 新增**：[`f61-distance-calculator.md`](f61-distance-calculator.md) —— DistanceCalculator 按属性度量绑定距离函数，逐候选求内部距离并换算 raw score
- **v2 新增**：[内存段与磁盘段包装：同一检索接口的两种实现与预热](f74-index-wrappers.md) —— 查询蓝图接不同载体，导出、重开与预热以独立对象和引用边界交接
- **v2 新增**：[IndexManager：内存段与磁盘段的统一管理](f73-index-manager.md) —— 用源选择器隔离不同来源的同文档版本，刷盘、融合与预热各有提交边界
- **v2 新增**：[DocumentDB：文档数据库与子数据库组织](f72-document-db.md) —— 固定三类子库角色、组合写入视图与刷盘入口，按配置差异替换内部组件
- **v2 新增**：[SummaryExpression 与摘要读取：返回内容如何从独立文档路径取回](f71-summary-expression-storage.md)
- **v2 新增**：[IndexExpression 与 AttributeExpression：三个输出算子在落点前的统一写入](f70-output-expression-destinations.md) —— 共用 `OutputExpression.doExecute` 写入；角色派生和物理存储不在叶子节点
- **v2 新增**：[LowerCase 与 Normalize：索引和查询为何要用同一套字符串变换](f69-text-case-normalization.md) —— 大小写与重音去除是不同步骤，NFD accentDrop 不等于 NFKC
- **v2 新增**：[JoinExpression：遍历数组并以分隔符拼成一个字符串](f68-join-expression.md) —— 先追加、后有继才写分隔符；声明类型与运行时对象和输出字段的分工
- **v2 新增**：[ToTensorExpression：用数组下标追加张量维度](f67-to-tensor-expression.md) —— 张量或数值数组增维，映射与索引、值类型和空数组边界
- **v2 新增**：[ScriptParser：索引语言的解析入口与表达式树执行](f63-script-parser.md) —— 三类解析入口把脚本构为表达式树；发布校验、上下文中执行与更新适配路径
- **v2 新增**：[`f62-tensor-expression-ranking.md`](f62-tensor-expression-ranking.md) —— 排序表达式里的 join/reduce/map 嵌套：setup 类型推导与选路、解释器的指令与求值栈
- **v2 新增**：[`f65-execution-context.md`](f65-execution-context.md) —— ExecutionContext 的当前值、命名变量表与 clear_state 边界，每文档一份；三个字段槽与类型表/值表的区分
- **v2 新增**：[`f66-attribute-expression.md`](f66-attribute-expression.md) —— AttributeExpression 与 OutputExpression：写字段、类型硬约束与 SDField 的属性派生

## 关键取舍

**Vespa 最重要的取舍是「规划与执行分层」。** `Blueprint` 把代价决策放在昂贵迭代器创建之前；`RankProgram` 把依赖图编译成惰性程序；`TensorFunction` 把 AST 编译成指令——**三层都遵循「先规划、后执行」**。

**第二个取舍是「单写多读 + 代际回收」。** HNSW、`DocumentMetaStore`、`BTreeBucketDatabase` 三处都把并发收敛为单写、读并发，靠 generation / read guard 保证安全——**用纪律换掉锁的开销**。

**第三个取舍是「在线可调的质量旋钮」。** `exploration_slack`、`deadline`、`filter_first_exploration`、`visitInconsistentBuckets(true)` 都说明**召回率与一致性是可调的，不是绝对的**。

**第四个取舍是「策略配置化」。** `RankSetup` 把退化/多样性/软超时做成字段，`ConfigModelRepo` 把整个系统拓扑做成模型图——**可部署、可 A/B、可重建**。

**与主核（多模态数据库内核）的关系**：两者在「计划树 vs 逻辑树」「generation vs MVCC」「可调近似 vs planner 开关」「配置生产树 vs catalog」「bucket 分布 vs shard 管理」五个问题上同构，但成熟度差距明显。**主核有 `EXPLAIN ANALYZE`、`pg_settings.source`、`pg_locks`、`pg_stat_activity.wait_event_type` 与 WAL 重放；Vespa 的执行画像、配置来源、等待视图与索引变更日志都不可查询**——这四点值得主核继续坚持。

**与 AI 工程的关系**：这 10 个机制对 agent 系统直接有用。其一，**复杂检索先规划再执行**。其二，**内部紧凑 ID 与对外稳定 ID 分离**。其三，**打分特征要可降级、可解释**。其四，**责任链要不可变且可审计**。其五，**索引写操作要可重放**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `document/src/main/java/com/yahoo/document/DocumentType.java` | `DocumentType` | 文档类型与继承 |
| `searchcore/src/vespa/searchcore/proton/documentmetastore/documentmetastore.h` | `DocumentMetaStore` | lid/gid 双向映射 |
| `searchlib/src/vespa/searchlib/queryeval/blueprint.h` | `Blueprint` | 查询蓝图计划树 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.h` | `HnswIndex` | 近似最近邻索引 |
| `searchlib/src/vespa/searchlib/features/bm25_feature.cpp` | `Bm25Executor` | BM25 打分 |
| `searchlib/src/vespa/searchlib/fef/rank_program.h` | `RankProgram` | 惰性排名程序 |
| `eval/src/vespa/eval/eval/tensor_function.h` | `TensorFunction` | 张量函数 IR |
| `container-search/src/main/java/com/yahoo/search/Searcher.java` | `Searcher` | 责任链抽象 |
| `config-model/src/main/java/com/yahoo/config/model/ConfigModelRepo.java` | `ConfigModelRepo` | 配置模型仓库 |
| `storage/src/vespa/storage/bucketdb/btree_bucket_database.h` | `BTreeBucketDatabase` | bucket 副本数据库 |

## 参考

- [Vespa 源码仓库](https://github.com/vespa-engine/vespa)
- [Vespa 官方文档](https://docs.vespa.ai/)
- [Vespa 架构与 Proton 引擎](https://docs.vespa.ai/en/proton.html)
- [HNSW 原始论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)

## 与主核 / AI 的关系

十篇机制页与主核（多模态数据库内核）在五个核心问题上给出同构答案，但成熟度差距明显——**这五个同构点恰好是本组 10 篇机制页的骨架**。

**其一，计划树 vs 逻辑树。** `Blueprint` 的 `HitEstimate` / `cost_tier` 对应主核 planner 的行数估算与 `EXPLAIN` cost；`RankProgram` 的特征 DAG 对应执行算子树——**声明式依赖、命令式执行**。

**其二，世代 vs MVCC。** HNSW、`DocumentMetaStore`、`BTreeBucketDatabase` 都用 generation / read guard 让读写并存；主核用 MVCC 快照与 VACUUM——**读者代际决定回收边界**。

**其三，可调近似 vs planner 开关。** `exploration_slack` / `deadline` / `filter_first_exploration` 对应主核 `enable_seqscan` 等 GUC——**策略可切换但要限作用域**。

**其四，配置生产树 vs catalog。** `ConfigModelRepo` 用 `topologicalSort` 从 services.xml 建树；主核 catalog 用系统表描述对象——**配置要有确定的构建顺序与来源**。

**其五，bucket 分布 vs shard 管理。** `BTreeBucketDatabase` 的单写多读 B+树与主核 shard 元数据同构——**分布元数据要高效范围查询且并发安全**。

**但有一处成熟度差距值得主核与 agent 特别警惕：「执行画像、配置来源、等待关系、变更日志要能查询」。** 主核有 `EXPLAIN ANALYZE`、`pg_settings.source`、`pg_locks` / `pg_stat_activity.wait_event_type`、WAL 重放；Vespa 虽然用 OTel span 与 `ReachabilityResult` 做诊断，**但没有把它们做成可查询的产品化视图**。

**对 AI 工程，这十条机制直接可用。** 其一，**规划与执行分层**。其二，**内外 ID 分离**。其三，**打分降级与可解释**。其四，**不可变责任链 + 审计**。其五，**索引写操作可重放**。其六，**超时下沉到最内层循环**。其七，**配置来源可查询**。
- **v2 新增**：[f78-document-db-reconfig.md](f78-document-db-reconfig.md) —— 文档库重配置的准备结果、主线程提交与应用边界。
- **v2 新增**：[f79-tensor-attribute.md](f79-tensor-attribute.md) —— TensorAttribute 的引用向量、数据存储、可选近邻图与代际回收。
- **v2 新增**：[f80-dense-tensor-attribute.md](f80-dense-tensor-attribute.md) —— DenseTensorStore 的格宽、对齐、EntryRef 定位、代际保持与回收。
- **v2 新增**：[f81-direct-tensor-attribute.md](f81-direct-tensor-attribute.md) —— 直接张量属性的智能指针存储、对象与细胞视图、空值标记及压缩。
- **v2 新增**：[f82-attribute-header.md](f82-attribute-header.md) —— 属性头的标签映射、关闭补写、类型门控与 HNSW 图复用边界。
- **v2 新增**：[f83-tensor-distance-calculation.md](f83-tensor-distance-calculation.md) —— 张量距离的查询绑定、指标与量化工厂、最近子空间及原始分。
- **v2 新增**：[f84-distribution.md](f84-distribution.md) —— Distribution 的确定性种子、分组副本预算、节点评分与扩缩容边界。
- **v2 新增**：[f85-cluster-state.md](f85-cluster-state.md) —— ClusterState 的节点视图、版本快照、广播激活与路由保护。
- **v2 新增**：[f86-content-cluster.md](f86-content-cluster.md) —— ContentCluster 的节点角色账本、编排代际与安全停机判断。
- **v2 新增**：[f87-bucket-migration.md](f87-bucket-migration.md) —— 桶迁移的合并参与者、只读源副本、独立删除与副本数门槛。
- **v2 新增**：[f88-search-cluster.md](f88-search-cluster.md) —— SearchCluster 的文档数据库派生、搜索节点分组登记与容器侧分片调度。
- **v2 新增**：[f89-document-protocol.md](f89-document-protocol.md) —— DocumentProtocol 的消息和回执、分布器路由的版本与重试，以及内容副本确认。
- **v2 新增**：[f90-cluster-reconfiguration.md](f90-cluster-reconfiguration.md) —— 集群重配置的待处理状态、版本激活屏障与桶表过渡读视图。
- **v2 新增**：[f91-config-model-derivation.md](f91-config-model-derivation.md) —— 应用包解析为模型树，配置生产者按地址装配值，以及 schema 派生边界的说明。
- **v2 新增**：[f92-config-model-pipeline.md](f92-config-model-pipeline.md) —— 准备的模型结果、动作清单和链与查询档案的配置交付边界。
- **v2 新增**：[f93-storage-node-ownership.md](f93-storage-node-ownership.md) —— 存储节点状态、分发器归属、副本账本与挂起操作取消的边界。
- **v2 新增**：[f94-search-chain-assembly.md](f94-search-chain-assembly.md) —— 搜索器、链和查询档案的注册，以及处理器按请求选择链与推进执行的边界。

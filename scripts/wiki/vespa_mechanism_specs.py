# -*- coding: utf-8 -*-
"""Vespa 机制清单：10 条源码可验证的核心机制。

盘点范围：codeload tarball 共 22684 文件 / 约 349 万行，其中 Java 8212 文件
约 100 万行、C++ 4076 文件约 66 万行、头文件 3585 个约 25 万行。主要分区：
`searchlib/` 32 万行、`vespalib/` 31 万行、`config-model/` 20 万行、
`container-search/` 19 万行、`searchcore/` 14 万行、`storage/` 11 万行、
`document/` 10 万行、`eval/` 5 万行。Java 源码前缀以 `src/` 为主
（`container-search/src` 1214 文件 17.5 万行、`config-model/src` 1072 文件
13.7 万行），C++ 源码按 `searchlib/src` / `searchcore/src` / `eval/src` /
`storage/src` 分布。refs.path 必须带这些顶层前缀；src-prefix 传多前缀。

项目定位：Vespa 是大规模实时搜索 / 向量检索平台，把「召回 → 打分 → 排序 →
摘要 → 分发」做成一套可组合的引擎。三个独有机制面：

- **查询中间的 Blueprint 计划树**：`Blueprint` 不是直接迭代器，而是带命中
  估计、字段规格、cost tier 的迭代器工厂树；WeakAnd / Rank / Near 都是
  可优化的中间节点，先优化排序再 `create*Search` 生成迭代器。
- **HNSW 与 BM25 两种 ANN/全文召回并存**：`HnswIndex` 实现分层小世界图，
  支持单写多读无锁、generation tracking、过滤优先与 deadline；
  `Bm25Executor` 在 docid 上直接算 `num_occs` / 字段长度 / IDF，缺失
  interleaved 数据时用 `degraded_score` 降级。
- **配置模型 + 内容节点存储**：`ConfigModelRepo` 用 `ModelGraphBuilder` +
  拓扑排序把 services.xml 变成 config producer 树；`DocumentMetaStore`
  用 lid/gid 双向映射管理本地文档，`BTreeBucketDatabase` 用单写多读 B+树
  管 bucket 分布。

源码锚点：`vespa@codeload-tarball`（`.cache/repos/vespa`，无 .git，
refs 均指向该 tarball 的真实源码路径）。
"""

GROUP_ORDER = [
    "A-文档与本地索引",
    "B-查询计划与近似最近邻",
    "C-排序框架与全文打分",
    "D-张量表达式与容器查询",
    "E-配置部署与分布存储",
]

MECHANISM_SPECS = [
    # ============ A-文档与本地索引 ============
    {
        "feature_group": "A-文档与本地索引",
        "feature": "document-model",
        "title": "文档类型与序列化模型",
        "page_file": "a01-document-model.md",
        "boundary": "负责定义文档的类型系统、字段绑定与序列化；"
                    "不负责文档在磁盘上的存储布局，不负责查询执行。",
        "refs": [
            {"path": "document/src/main/java/com/yahoo/document/DocumentType.java",
             "symbols": ["DocumentType", "StructDataType", "fieldSets", "inherits", "contentStruct", "isValueCompatible"]},
            {"path": "document/src/main/java/com/yahoo/document/Document.java",
             "symbols": ["Document", "docId", "SERIALIZED_VERSION", "getSerializedSize", "internalSetId"]},
        ],
    },
    {
        "feature_group": "A-文档与本地索引",
        "feature": "document-meta-store",
        "title": "本地文档 ID 与元数据存储",
        "page_file": "a02-document-meta-store.md",
        "boundary": "负责维护内容节点本地 lid 到全局 gid 的双向映射与元数据；"
                    "不负责文档 JSON 解析，不负责跨节点 bucket 分布决策。",
        "refs": [
            {"path": "searchcore/src/vespa/searchcore/proton/documentmetastore/documentmetastore.h",
             "symbols": ["DocumentMetaStore", "GidToLidMapKey", "LidGidKeyComparator",
                         "LidAllocator", "MetadataStore", "RawDocumentMetadata", "getFreeLid"]},
        ],
    },

    # ============ B-查询计划与近似最近邻 ============
    {
        "feature_group": "B-查询计划与近似最近邻",
        "feature": "blueprint-queryeval",
        "title": "查询蓝图计划树",
        "page_file": "b01-blueprint-queryeval.md",
        "boundary": "负责把查询树变成带命中估计与代价的迭代器工厂计划，并优化排序；"
                    "不负责真正的打分公式，不负责网络分发。",
        "refs": [
            {"path": "searchlib/src/vespa/searchlib/queryeval/blueprint.h",
             "symbols": ["Blueprint", "HitEstimate", "OptimizePass", "State",
                         "FieldSpecBaseList", "GlobalFilterLimits"]},
            {"path": "searchlib/src/vespa/searchlib/queryeval/intermediate_blueprints.h",
             "symbols": ["AndBlueprint", "OrBlueprint", "WeakAndBlueprint", "RankBlueprint",
                         "NearBlueprint", "IntermediateBlueprint"]},
        ],
    },
    {
        "feature_group": "B-查询计划与近似最近邻",
        "feature": "hnsw-approx-nn",
        "title": "HNSW 近似最近邻索引",
        "page_file": "b02-hnsw-approx-nn.md",
        "boundary": "负责分层小世界图的构建、搜索、删除与内存回收；"
                    "不负责 BM25 全文打分，不负责 tensor 表达式解析。",
        "refs": [
            {"path": "searchlib/src/vespa/searchlib/tensor/hnsw_index.h",
             "symbols": ["HnswIndex", "NearestNeighborIndex", "search_layer", "find_top_k",
                         "select_neighbors_heuristic", "PreparedAddDoc", "GlobalFilterWrapper",
                         "ReachabilityResult", "HnswIndexConfig"]},
            {"path": "searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp",
             "symbols": ["search_layer", "find_nearest_in_layer", "top_k_by_docid",
                         "select_neighbors_heuristic"]},
        ],
    },

    # ============ C-排序框架与全文打分 ============
    {
        "feature_group": "C-排序框架与全文打分",
        "feature": "bm25",
        "title": "BM25 全文打分特征",
        "page_file": "c01-bm25.md",
        "boundary": "负责把一个索引字段的 BM25 分数接进特征框架；"
                    "不负责倒排表的构建，不负责 ANN 图搜索。",
        "refs": [
            {"path": "searchlib/src/vespa/searchlib/features/bm25_feature.cpp",
             "symbols": ["Bm25Executor", "Bm25Blueprint", "add_term_fields", "degraded_score",
                         "default_k1_param", "default_b_param", "idf_mul_k1_plus_one"]},
            {"path": "searchlib/src/vespa/searchlib/features/bm25_utils.h",
             "symbols": ["Bm25Utils", "QueryTerm", "calculate_inverse_document_frequency",
                         "get_inverse_document_frequency", "lookup_param"]},
            {"path": "searchlib/src/vespa/searchlib/features/bm25_utils.cpp",
             "symbols": ["calculate_inverse_document_frequency", "log", "fallback"]},
        ],
    },
    {
        "feature_group": "C-排序框架与全文打分",
        "feature": "rank-program",
        "title": "分阶段排名程序与依赖解析",
        "page_file": "c02-rank-program.md",
        "boundary": "负责把命名特征依赖图编译成惰性执行的特征程序，并组织初排/精排阶段；"
                    "不负责单个特征的算法，不负责查询解析。",
        "refs": [
            {"path": "searchlib/src/vespa/searchlib/fef/rank_program.h",
             "symbols": ["RankProgram", "BlueprintResolver", "get_seeds", "get_all_features",
                         "LazyValue", "FeatureResolver", "setup"]},
            {"path": "searchlib/src/vespa/searchlib/fef/ranksetup.h",
             "symbols": ["RankSetup", "SortSelection", "MutateOperation",
                         "_first_phase_resolver", "_second_phase_resolver", "configure"]},
        ],
    },

    # ============ D-张量表达式与容器查询 ============
    {
        "feature_group": "D-张量表达式与容器查询",
        "feature": "tensor-expression",
        "title": "张量表达式的编译与求值",
        "page_file": "d01-tensor-expression.md",
        "boundary": "负责把表达式 AST 转成张量函数中间表示并编译成指令；"
                    "不负责排名特征的注册，不负责 query 字符串解析。",
        "refs": [
            {"path": "eval/src/vespa/eval/eval/tensor_function.h",
             "symbols": ["TensorFunction", "reduce", "join", "compile_self",
                         "ValueBuilderFactory", "push_children"]},
            {"path": "eval/src/vespa/eval/eval/function.h",
             "symbols": ["Function", "parse", "dump", "num_params", "unwrap"]},
            {"path": "eval/src/vespa/eval/eval/value_type.h",
             "symbols": ["ValueType", "reduce", "cell_type", "dimensions"]},
        ],
    },
    {
        "feature_group": "D-张量表达式与容器查询",
        "feature": "container-query",
        "title": "容器搜索链与流式搜索",
        "page_file": "d02-container-query.md",
        "boundary": "负责在容器层用责任链编排 Searcher，并把流式搜索参数传给内容集群；"
                    "不负责底层索引的倒排/向量计算，不负责内容节点磁盘布局。",
        "refs": [
            {"path": "container-search/src/main/java/com/yahoo/search/Searcher.java",
             "symbols": ["Searcher", "search", "fill", "ensureFilled", "Execution", "getIdString"]},
            {"path": "container-search/src/main/java/com/yahoo/search/searchchain/SearchChain.java",
             "symbols": ["SearchChain", "searchers", "Chain", "Phase", "ComponentId"]},
            {"path": "container-search/src/main/java/com/yahoo/vespa/streamingvisitors/StreamingVisitor.java",
             "symbols": ["StreamingVisitor", "VisitorDataHandler", "VisitorParameters",
                         "MAX_BUCKETS_PER_VISITOR", "setVisitorLibrary", "setMaxBucketsPerVisitor"]},
        ],
    },

    # ============ E-配置部署与分布存储 ============
    {
        "feature_group": "E-配置部署与分布存储",
        "feature": "config-model",
        "title": "配置模型的构建与部署",
        "page_file": "e01-config-model.md",
        "boundary": "负责把 services.xml 解析成有依赖顺序的 config producer 树；"
                    "不负责配置服务器之间的复制协议，不负责节点上的运行时索引。",
        "refs": [
            {"path": "config-model/src/main/java/com/yahoo/config/model/ConfigModel.java",
             "symbols": ["ConfigModel", "initialize", "prepare", "isServing", "ConfigModelContext"]},
            {"path": "config-model/src/main/java/com/yahoo/config/model/ConfigModelRepo.java",
             "symbols": ["ConfigModelRepo", "readConfigModels", "doBuildModels",
                         "prepareConfigModels", "ModelGraphBuilder", "topologicalSort"]},
            {"path": "config-model/src/main/java/com/yahoo/config/model/builder/xml/ConfigModelBuilder.java",
             "symbols": ["ConfigModelBuilder", "handlesElements", "doBuild", "collectAllocationRequests"]},
        ],
    },
    {
        "feature_group": "E-配置部署与分布存储",
        "feature": "storage-distribution",
        "title": "Bucket 数据库与分布决策",
        "page_file": "e02-storage-distribution.md",
        "boundary": "负责 distributor 侧的 bucket 元数据与归属判定；"
                    "不负责内容节点上的文档元数据，不负责查询打分。",
        "refs": [
            {"path": "storage/src/vespa/storage/bucketdb/btree_bucket_database.h",
             "symbols": ["BTreeBucketDatabase", "BucketDatabase", "acquire_read_guard",
                         "getAppropriateBucket", "process_update"]},
            {"path": "storage/src/vespa/storage/distributor/bucket_ownership_calculator.h",
             "symbols": ["BucketOwnershipCalculator", "this_distributor_owns_bucket",
                         "ClusterState", "Distribution"]},
        ],
    },
]

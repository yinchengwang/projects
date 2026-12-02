# -*- coding: utf-8 -*-
"""weaviate 机制清单（开源向量数据库，Go）。

盘点范围：`.cache/repos/weaviate` 共 6239 文件、约 165.1 万行 Go
（`adapters/` 81.2 万行、`usecases/` 23.4 万行、`entities/` 8.2 万行、
`modules/` 9.7 万行、`cluster/` 9.9 万行）。存储核心在 `adapters/repos/db/`
（1511 文件 / 56.8 万行，其中 `vector/` 472 文件、`lsmkv/` 299 文件）。

项目定位：** schema/tenant 多租户 + LSM 对象存储 + 倒排索引 +
向量索引（HNSW/Flat/Dynamic）+ 模块插件 + GraphQL/REST API 一体化**。
数据路径为 DB → Index → Shard → Store：
一个 Index 对应一个 class，Shard 持有 LSM Store、倒排索引与向量索引。

三个独有机制面：
- **同一 shard 内对象/属性/倒排/向量多套存储共存**：`lsmkv` 六种策略
  （`StrategyReplace` / `StrategyInverted` / `StrategyRoaringSet`...），
  写前经 WAL（commitlogger）落盘，memtable 刷成 segment。
- **向量索引三态并存**：HNSW 图索引（含 PQ/SQ/BQ/RQ 量化）、Flat 暴力索引、
  Dynamic 在阈值到达后用持久状态机 flat→HNSW 升级，且区分 `upgraded` /
  `upgrading` 两套元数据命名空间防中断污染。
- **检索层融合**：BM25（BlockMax WAND + 传统 WAND 双路径）、
  混合检索（RRF ranked / relative score fusion）、GraphQL 动态 schema 由
  模块 Provider 注入参数，Aggregator 复用相同倒排桶。

源码锚点：`weaviate`（codeload tarball，`.cache/repos/weaviate`，未 git 检出）。
"""

GROUP_ORDER = [
    "A-对象与索引存储",
    "B-向量索引与量化",
    "C-全文与混合检索",
    "D-多租户与分布式",
    "E-接口与模块",
]

MECHANISM_SPECS = [
    # ============ A-对象与索引存储 ============
    {
        "feature_group": "A-对象与索引存储",
        "feature": "lsmkv-store",
        "title": "LSM 存储与索引桶",
        "page_file": "a01-lsmkv-store.md",
        "boundary": "负责 shard 内对象/属性/倒排数据的分桶存储与 WAL 恢复；"
                    "不负责向量图索引、不负责查询编排。",
        "refs": [
            {"path": "adapters/repos/db/lsmkv/store.go",
             "symbols": ["Store", "AcquireBucketForRead", "AcquireBucketConsistentViewForRead"]},
            {"path": "adapters/repos/db/lsmkv/bucket.go",
             "symbols": ["Bucket", "flushAndSwitchMu", "lifetimeLock"]},
            {"path": "adapters/repos/db/lsmkv/strategies.go",
             "symbols": ["StrategyReplace", "StrategyInverted", "StrategyRoaringSet", "DefaultSearchableStrategy"]},
            {"path": "adapters/repos/db/lsmkv/commitlogger.go",
             "symbols": ["memtableCommitLogger", "lazyCommitLogger", "walPath"]},
        ],
    },
    {
        "feature_group": "A-对象与索引存储",
        "feature": "object-analysis",
        "title": "对象编码与属性分析",
        "page_file": "a02-object-analysis.md",
        "boundary": "负责对象二进制编码与属性到倒排词项的分析；"
                    "不负责索引文件布局、不负责 BM25 打分。",
        "refs": [
            {"path": "entities/storobj/storage_object.go",
             "symbols": ["Object", "FromObject", "FromBinaryDisk", "ObjectsByDocID"]},
            {"path": "adapters/repos/db/inverted/objects.go",
             "symbols": ["analyzeProps", "analyzeValue", "HasSearchableIndex"]},
            {"path": "adapters/repos/db/inverted/analyzer.go",
             "symbols": ["Countable", "Property", "PropertyOverlay", "DedupItems"]},
        ],
    },

    # ============ B-向量索引与量化 ============
    {
        "feature_group": "B-向量索引与量化",
        "feature": "hnsw-graph",
        "title": "HNSW 图索引",
        "page_file": "b01-hnsw-graph.md",
        "boundary": "负责 HNSW 图的插入、邻居裁剪与搜索参数；"
                    "不负责磁盘对象编码、不负责 BM25。",
        "refs": [
            {"path": "adapters/repos/db/vector/hnsw/index.go",
             "symbols": ["hnsw", "entryPointID", "flatSearchCutoff"]},
            {"path": "adapters/repos/db/vector/hnsw/insert.go",
             "symbols": ["AddBatch", "ValidateBeforeInsert", "checkAndCompress"]},
            {"path": "adapters/repos/db/vector/hnsw/heuristic.go",
             "symbols": ["selectNeighborsHeuristic"]},
        ],
    },
    {
        "feature_group": "B-向量索引与量化",
        "feature": "quantization-dynamic",
        "title": "向量量化与动态升级",
        "page_file": "b02-quantization-dynamic.md",
        "boundary": "负责 PQ/SQ 等量化编码与 Flat→HNSW 的持久升级状态机；"
                    "不负责图遍历、不负责对象存储。",
        "refs": [
            {"path": "adapters/repos/db/vector/compressionhelpers/product_quantization.go",
             "symbols": ["ProductQuantizer", "DistanceLookUpTable", "PrecomputeTable", "LookUp"]},
            {"path": "adapters/repos/db/vector/compressionhelpers/scalar_quantization.go",
             "symbols": ["ScalarQuantizer", "NewScalarQuantizer", "DistanceBetweenCompressedVectors"]},
            {"path": "adapters/repos/db/vector/flat/index.go",
             "symbols": ["flat", "ShouldUpgrade", "AlreadyIndexed"]},
            {"path": "adapters/repos/db/vector/dynamic/index.go",
             "symbols": ["dynamic", "upgradableIndexer", "TryUpgrading", "verdictUpgraded", "upgradingMarkerKey"]},
        ],
    },

    # ============ C-全文与混合检索 ============
    {
        "feature_group": "C-全文与混合检索",
        "feature": "bm25-wand",
        "title": "BM25 全文检索",
        "page_file": "c01-bm25-wand.md",
        "boundary": "负责 BM25F 打分与 BlockMax WAND/传统 WAND 双路径；"
                    "不负责向量索引、不负责融合排序。",
        "refs": [
            {"path": "adapters/repos/db/inverted/bm25_searcher.go",
             "symbols": ["BM25Searcher", "BM25F", "generateQueryTermsAndStats", "queryStats", "pinnedSearchableBuckets"]},
            {"path": "adapters/repos/db/inverted/bm25_searcher_block.go",
             "symbols": ["wandBlock", "createBlockTerm", "SegmentBlockMax"]},
            {"path": "adapters/repos/db/inverted/new_prop_length_tracker.go",
             "symbols": ["JsonShardMetaData"]},
        ],
    },
    {
        "feature_group": "C-全文与混合检索",
        "feature": "hybrid-fusion",
        "title": "混合检索与融合",
        "page_file": "c02-hybrid-fusion.md",
        "boundary": "负责稠密/稀疏双路检索与 RRF/相对分数融合；"
                    "不负责底层 BM25 或 HNSW 实现。",
        "refs": [
            {"path": "usecases/traverser/hybrid/searcher.go",
             "symbols": ["Search", "HybridCombiner", "performFusion", "Params", "postProcFunc"]},
            {"path": "usecases/traverser/hybrid/hybrid_fusion.go",
             "symbols": ["FusionRanked", "FusionRelativeScore"]},
            {"path": "usecases/traverser/explorer_hybrid.go",
             "symbols": ["sparseSearch", "denseSearch"]},
        ],
    },

    # ============ D-多租户与分布式 ============
    {
        "feature_group": "D-多租户与分布式",
        "feature": "tenant-sharding",
        "title": "多租户与分片状态",
        "page_file": "d01-tenant-sharding.md",
        "boundary": "负责租户生命周期与物理分片/副本映射；"
                    "不负责对象编码、不负责跨节点写协议。",
        "refs": [
            {"path": "usecases/schema/tenant.go",
             "symbols": ["AddTenants", "validateTenants", "GetConsistentTenants"]},
            {"path": "usecases/sharding/state.go",
             "symbols": ["State", "Physical", "InitState", "Shard", "ValidateShardNames", "AdjustReplicas"]},
            {"path": "usecases/schema/handler.go",
             "symbols": ["Handler", "GetConsistentSchema"]},
        ],
    },
    {
        "feature_group": "D-多租户与分布式",
        "feature": "replication-wal-queue",
        "title": "复制协调与异步队列",
        "page_file": "d02-replication-wal-queue.md",
        "boundary": "负责两阶段复制协调与磁盘持久化的异步任务队列；"
                    "不负责分片哈希映射、不负责查询融合。",
        "refs": [
            {"path": "usecases/replica/coordinator.go",
             "symbols": ["coordinator", "NewWriteCoordinator", "NewReadCoordinator", "broadcast", "commitAll", "Pull"]},
            {"path": "adapters/repos/db/queue/queue.go",
             "symbols": ["DiskQueue", "Push", "DequeueBatch", "chunkFilePattern"]},
            {"path": "adapters/repos/db/queue/scheduler.go",
             "symbols": ["Scheduler", "Schedule", "dispatchQueue", "compressTasks"]},
            {"path": "adapters/repos/db/queue/worker.go",
             "symbols": ["Worker", "isPermanent"]},
        ],
    },

    # ============ E-接口与模块 ============
    {
        "feature_group": "E-接口与模块",
        "feature": "api-modules",
        "title": "GraphQL/REST 与模块系统",
        "page_file": "e01-api-modules.md",
        "boundary": "负责 GraphQL schema 构建、REST 启动装配与模块化扩展；"
                    "不负责底层索引与检索。",
        "refs": [
            {"path": "adapters/handlers/graphql/schema.go",
             "symbols": ["Build", "Resolve", "GraphQL"]},
            {"path": "usecases/modules/modules.go",
             "symbols": ["Provider", "Register", "Init", "GetArguments"]},
            {"path": "adapters/handlers/rest/configure_api.go",
             "symbols": ["MakeAppState", "registerModules"]},
        ],
    },
    {
        "feature_group": "E-接口与模块",
        "feature": "aggregation-filters",
        "title": "聚合与过滤器",
        "page_file": "e02-aggregation-filters.md",
        "boundary": "负责按过滤器做统计聚合与跨 shard 合并；"
                    "不负责对象编码、不负责 GraphQL 解析。",
        "refs": [
            {"path": "adapters/repos/db/aggregator/aggregator.go",
             "symbols": ["Aggregator", "Do", "vectorIndex", "propLenTracker"]},
            {"path": "entities/filters/filters.go",
             "symbols": ["LocalFilter", "Clause", "Operator", "Value"]},
        ],
    },
]

# -*- coding: utf-8 -*-
"""qdrant 机制清单（向量数据库，Rust）。

盘点范围：`.cache/repos/qdrant`（浅克隆，commit `0e7061a`，2771 文件）。
Rust 源码 2193 个 `.rs`，约 63 万行；`lib/` 2061 文件/约 59.4 万行，
`src/` 131 文件/约 3.55 万行；其余为 openapi spec、proto、配置与测试。
`lib/` 下有 segment / collection / shard / storage / wal / sparse /
quantization / api 等 19 个 crate，正好对应一次请求从 API 到磁盘的全链路。

qdrant 是一个「面向向量的独立搜索引擎」，它的价值在于把一条向量查询
从 REST/gRPC 入口一直压到磁盘上的分段图索引，每一层都有自己的取舍：

- **存储与索引面**：`HNSWIndex` 把向量存储、量化向量、payload 索引与
  HNSW 图组装成一个 segment；`GraphLayersBase` 提供常规 beam search 与
  ACORN-1 两种单图层搜索；`GraphLayersBuilder` 用 `ready_list` 位图支持
  并行建图并估算子图连通性。
- **量化面**：`EncodedVectorsU8`（int8 标量量化，带 offset/alpha/multiplier
  校准）、`EncodedVectorsPQ`（256 质心乘积量化 + LUT）、`EncodedVectorsBin`
  （1/1.5/2 bit 二值量化）三种编码共存于 `lib/quantization`。
- **过滤与稀疏面**：`StructPayloadIndex` 把字段索引挂到 segment 上，
  `OptimizedFilter` 按基数估计决定先查哪一侧、`reads_cold_index` 决定是否
  批量预取；稀疏向量走 `InvertedIndex` + `PostingList` 倒排表。
- **分布式面**：`HashRingRouter` 在 resharding 时维护 old/new 双环，
  `ReplicaSetState` 用 `ReplicaState` 枚举表达 Active/Dead/Partial/Listener
  等十种副本状态，`RaftMessageBroker` 把 Raft 消息按 peer 分队列发送；
  `Wal` 用 8 字节头 + CRC32C + 8 字节对齐记录做分片追加日志。
- **集合与优化面**：`State` 是集合的持久化状态（config/shards/transfers），
  `MergeOptimizer` 按贪心分批合并小 segment，`SegmentOptimizer` 是优化器
  的公共骨架；入口是 `src/actix/api/` 的 REST 与 `src/tonic/api/` 的 gRPC。

源码锚点：`qdrant@0e7061a`（`.cache/repos/qdrant`，Bump version to 1.20.3）。
"""

GROUP_ORDER = [
    "A-存储与索引",
    "B-量化与度量",
    "C-过滤与稀疏",
    "D-分布式与持久化",
    "E-集合与服务",
]

MECHANISM_SPECS = [
    # ============ A-存储与索引 ============
    {
        "feature_group": "A-存储与索引",
        "feature": "hnsw-index",
        "title": "HNSW 图索引与图层搜索",
        "page_file": "a01-hnsw-index.md",
        "boundary": "负责 HNSW 分层图的构建与 beam 搜索；不负责向量存储介质的分配、不负责量化编码。",
        "refs": [
            {"path": "lib/segment/src/index/hnsw_index/hnsw.rs",
             "symbols": ["HNSWIndex", "HnswIndexOpenArgs", "SINGLE_THREADED_HNSW_BUILD_THRESHOLD"]},
            {"path": "lib/segment/src/index/hnsw_index/graph_layers.rs",
             "symbols": ["GraphLayersBase", "search_on_level", "SearchAlgorithm"]},
            {"path": "lib/segment/src/index/hnsw_index/graph_layers_builder.rs",
             "symbols": ["GraphLayersBuilder", "subgraph_connectivity"]},
        ],
    },
    {
        "feature_group": "A-存储与索引",
        "feature": "segment-storage",
        "title": "Segment 存储抽象与可追加边界",
        "page_file": "a02-segment-storage.md",
        "boundary": "负责 segment 的读写 trait 分层与向量存储枚举；不负责分片调度、不负责图的构建算法。",
        "refs": [
            {"path": "lib/segment/src/entry/entry_point.rs",
             "symbols": ["ReadSegmentEntry", "NonAppendableSegmentEntry", "SegmentEntry"]},
            {"path": "lib/segment/src/vector_storage/vector_storage_base.rs",
             "symbols": ["VectorStorageRead", "VectorStorage", "VectorStorageEnum"]},
        ],
    },

    # ============ B-量化与度量 ============
    {
        "feature_group": "B-量化与度量",
        "feature": "quantization",
        "title": "标量/乘积/二值量化",
        "page_file": "b01-quantization.md",
        "boundary": "负责把浮点向量编码成紧凑表示并校准回分数；不负责索引图结构、不负责距离度量的 SIMD 实现。",
        "refs": [
            {"path": "lib/quantization/src/encoded_vectors_u8.rs",
             "symbols": ["EncodedVectorsU8", "ScalarParameters", "encode_value"]},
            {"path": "lib/quantization/src/encoded_vectors_pq.rs",
             "symbols": ["EncodedVectorsPQ", "CENTROIDS_COUNT"]},
            {"path": "lib/quantization/src/encoded_vectors_binary.rs",
             "symbols": ["EncodedVectorsBin", "Encoding"]},
        ],
    },
    {
        "feature_group": "B-量化与度量",
        "feature": "distance-metric",
        "title": "距离度量与 SIMD 分派",
        "page_file": "b02-distance-metric.md",
        "boundary": "负责距离函数的 trait 定义与按 CPU 特性选择实现；不负责量化编码、不负责图遍历。",
        "refs": [
            {"path": "lib/segment/src/spaces/metric.rs",
             "symbols": ["Metric", "MetricPostProcessing"]},
            {"path": "lib/segment/src/spaces/simple.rs",
             "symbols": ["EuclidMetric", "CosineMetric", "MIN_DIM_SIZE_AVX"]},
        ],
    },

    # ============ C-过滤与稀疏 ============
    {
        "feature_group": "C-过滤与稀疏",
        "feature": "payload-filter",
        "title": "Payload 索引与过滤计划",
        "page_file": "c01-payload-filter.md",
        "boundary": "负责按字段索引筛选点并按基数估计排列条件；不负责向量打分、不负责稀疏倒排表。",
        "refs": [
            {"path": "lib/segment/src/index/struct_payload_index/mod.rs",
             "symbols": ["StructPayloadIndex"]},
            {"path": "lib/segment/src/index/query_optimization/optimized_filter.rs",
             "symbols": ["OptimizedFilter", "CHECK_BATCH_SIZE", "ordered_by_estimations"]},
            {"path": "lib/segment/src/index/query_optimization/clause_order.rs",
             "symbols": ["ClauseOrder", "by_rejection"]},
        ],
    },
    {
        "feature_group": "C-过滤与稀疏",
        "feature": "sparse-inverted-index",
        "title": "稀疏向量与倒排索引",
        "page_file": "c02-sparse-inverted-index.md",
        "boundary": "负责稀疏向量的 posting list 构建与批量取倒排链表；不负责稠密向量索引、不负责 payload 过滤。",
        "refs": [
            {"path": "lib/sparse/src/index/inverted_index/mod.rs",
             "symbols": ["InvertedIndex", "INDEX_FILE_NAME", "get_batch"]},
            {"path": "lib/sparse/src/index/posting_list.rs",
             "symbols": ["PostingList"]},
        ],
    },

    # ============ D-分布式与持久化 ============
    {
        "feature_group": "D-分布式与持久化",
        "feature": "shard-replica-consensus",
        "title": "Shard 路由、副本状态与 Raft 共识",
        "page_file": "d01-shard-replica-consensus.md",
        "boundary": "负责点 to shard 的路由、副本状态机与 Raft 消息传递；不负责单机 segment 内部、不负责 WAL 文件格式。",
        "refs": [
            {"path": "lib/collection/src/hash_ring.rs",
             "symbols": ["HashRingRouter", "HASH_RING_SHARD_SCALE", "start_resharding"]},
            {"path": "lib/collection/src/shards/replica_set/replica_set_state.rs",
             "symbols": ["ReplicaSetState", "ReplicaState"]},
            {"path": "src/consensus.rs", "symbols": ["RaftMessageBroker"]},
        ],
    },
    {
        "feature_group": "D-分布式与持久化",
        "feature": "wal",
        "title": "分片预写日志与分段格式",
        "page_file": "d02-wal.md",
        "boundary": "负责追加日志的分段文件格式与记录序列化；不负责共识排序、不负责 segment 合并策略。",
        "refs": [
            {"path": "lib/wal/src/lib.rs", "symbols": ["Wal", "WalOptions"]},
            {"path": "lib/wal/src/segment.rs", "symbols": ["SEGMENT_MAGIC", "CRC_LEN"]},
            {"path": "lib/shard/src/wal.rs", "symbols": ["SerdeWal", "INCREASED_RETENTION_FACTOR"]},
        ],
    },

    # ============ E-集合与服务 ============
    {
        "feature_group": "E-集合与服务",
        "feature": "collection-optimize",
        "title": "集合状态与 Segment 合并优化",
        "page_file": "e01-collection-optimize.md",
        "boundary": "负责集合持久化状态与 segment 合并/索引优化调度；不负责单次查询解析、不负责副本转移的共识提交。",
        "refs": [
            {"path": "lib/collection/src/collection_state.rs", "symbols": ["State", "ShardInfo"]},
            {"path": "lib/collection/src/collection_manager/optimizers/merge_optimizer.rs",
             "symbols": ["MergeOptimizer"]},
            {"path": "lib/shard/src/optimizers/segment_optimizer.rs",
             "symbols": ["SegmentOptimizer", "OptimizationPlanner"]},
        ],
    },
    {
        "feature_group": "E-集合与服务",
        "feature": "api-layer",
        "title": "REST 与 gRPC 服务入口",
        "page_file": "e02-api-layer.md",
        "boundary": "负责 HTTP/gRPC 请求解析、校验与转发到 Dispatcher；不负责集合内部查询执行、不负责存储格式。",
        "refs": [
            {"path": "src/actix/api/query_api.rs", "symbols": ["query_points"]},
            {"path": "src/tonic/api/points_api.rs", "symbols": ["Points", "query"]},
            {"path": "lib/api/src/grpc/validate.rs", "symbols": ["validate", "ValidationErrors"]},
        ],
    },
]

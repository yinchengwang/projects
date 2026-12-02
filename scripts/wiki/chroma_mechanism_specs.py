# -*- coding: utf-8 -*-
"""chroma 机制清单（向量数据库，Rust + Python 混合架构）。

盘点范围：仓内 1173 个代码文件、约 44.7 万行（含测试/Go/IDL）。主线分布：
`rust/` 927 个文件——worker 118 文件/4.5 万行、wal3 80 文件/3.55 万行、
types 46 文件/3.51 万行、index 58 文件/3.08 万行、segment 17 文件/2.4 万行、
foundation-api 64 文件/2.17 万行、frontend 29 文件/1.82 万行；
`chromadb/` Python 包——api 21 文件/1.6 万行、utils 50 文件/0.71 万行。
源码锚点：chroma@本地 codeload tarball（`.cache/repos/chroma`，无 .git 元数据）。

项目定位：Chroma 是「以开发者体验为先」的开源向量数据库。它的价值在于
**把写入路径拆成 Rust worker 执行的算子图（operator/orchestrator）**，
**把日志做成对象存储上的不可变 fragment + manifest（WAL3）**，
**把索引做成可缓存、可分叉、可后台压缩的 HNSW/SPANN 组件**，
**并把 Python `chromadb` 客户端做成同一套 ServerAPI 的多后端门面**。

三个独有机制面：
1. **WAL3 的对象存储日志**：`LogWriter` 的 epoch/争用重试语义 + `write_quorum`
   仲裁写 + 三阶段 GC，日志不是本地文件而是 S3 上的 parquet fragment。
2. **算子图驱动的 worker**：`WorkerServer` 持有 dispatcher、log、sysdb、
   blockfile/hnsw/spann 三类 provider，检索走 `knn_hnsw`/`knn_log`/`knn_merge`
   的分路算子，写入走 `apply_log_to_segment_writer`。
3. **Embedding function 注册协议**：`EmbeddingFunction` Protocol + 全局
   `known_embedding_functions` 注册表 + `build_from_config` 反序列化，
   让嵌入模型成为可序列化进集合配置的可插拔组件。

GROUP_ORDER = ["A-服务与 API", "B-WAL3 写前日志", "C-向量索引", "D-Segment 与数据模型", "E-Python 客户端"]。
每组恰好 2 篇，共 10 篇。
"""

GROUP_ORDER = [
    "A-服务与 API",
    "B-WAL3 写前日志",
    "C-向量索引",
    "D-Segment 与数据模型",
    "E-Python 客户端",
]

MECHANISM_SPECS = [
    # ============ A-服务与 API ============
    {
        "feature_group": "A-服务与 API",
        "feature": "worker-service",
        "title": "Rust Worker 查询服务",
        "page_file": "a01-worker-service.md",
        "boundary": "负责按 gRPC 暴露查询/写入算子并装配 dispatcher、log、provider；"
                    "不负责 HTTP 路由、不负责索引算法本身。",
        "refs": [
            {"path": "rust/worker/src/lib.rs",
             "symbols": ["query_service_entrypoint", "WorkerServer", "compaction_service_entrypoint", "CONFIG_PATH_ENV_VAR"]},
            {"path": "rust/worker/src/server.rs",
             "symbols": ["WorkerServer", "run", "try_from_config"]},
        ],
    },
    {
        "feature_group": "A-服务与 API",
        "feature": "frontend-api",
        "title": "Frontend HTTP API 服务",
        "page_file": "a02-frontend-api.md",
        "boundary": "负责 v2 REST 路由、鉴权/配额与转发到后端执行层；"
                    "不负责算子执行、不负责向量索引。",
        "refs": [
            {"path": "rust/frontend/src/lib.rs",
             "symbols": ["FrontendServer", "Frontend", "FrontendConfig", "ScorecardRule"]},
            {"path": "rust/frontend/src/server.rs",
             "symbols": ["FrontendServer", "Frontend", "service", "create_collection", "collection_add"]},
        ],
    },

    # ============ B-WAL3 写前日志 ============
    {
        "feature_group": "B-WAL3 写前日志",
        "feature": "wal3-log",
        "title": "WAL3 追加写与读取日志",
        "page_file": "b01-wal3-log.md",
        "boundary": "负责对象存储上日志的 epoch 写入、争用恢复与按 limit 扫描；"
                    "不负责压缩调度、不负责垃圾回收。",
        "refs": [
            {"path": "rust/wal3/src/writer.rs",
             "symbols": ["LogWriter", "EpochWriter", "append", "OnceLogWriter", "open_or_initialize", "ensure_open"]},
            {"path": "rust/wal3/src/reader.rs",
             "symbols": ["LogReader", "scan_from_manifest", "Limits", "scan"]},
            {"path": "rust/wal3/src/lib.rs",
             "symbols": ["Manifest", "Fragment", "LogPosition"]},
        ],
    },
    {
        "feature_group": "B-WAL3 写前日志",
        "feature": "wal3-gc",
        "title": "WAL3 垃圾回收与仲裁写",
        "page_file": "b02-wal3-gc.md",
        "boundary": "负责日志垃圾的三阶段回收、游标管理与多副本仲裁；"
                    "不负责 append 热路径、不负责快照读取。",
        "refs": [
            {"path": "rust/wal3/src/gc.rs",
             "symbols": ["GarbageCollector", "GarbageCollectionState", "ScrubError"]},
            {"path": "rust/wal3/src/quorum_writer.rs",
             "symbols": ["write_quorum"]},
            {"path": "rust/wal3/src/cursors.rs",
             "symbols": ["CursorStore", "INTRINSIC_CURSOR", "CursorWitness"]},
        ],
    },

    # ============ C-向量索引 ============
    {
        "feature_group": "C-向量索引",
        "feature": "hnsw",
        "title": "HNSW 向量索引与缓存分叉",
        "page_file": "c01-hnsw.md",
        "boundary": "负责 HNSW 索引的持久化头解析、参数与按集合缓存/分叉；"
                    "不负责 SPANN 分区、不负责写日志。",
        "refs": [
            {"path": "rust/index/src/hnsw.rs",
             "symbols": ["HnswIndex", "HnswIndexConfig", "parse_persisted_hnsw_dim", "DEFAULT_MAX_ELEMENTS"]},
            {"path": "rust/index/src/hnsw_provider.rs",
             "symbols": ["HnswIndexProvider", "HnswIndex", "HnswIndexFlusher", "try_from_config"]},
        ],
    },
    {
        "feature_group": "C-向量索引",
        "feature": "spann",
        "title": "SPANN 分区索引与回收上下文",
        "page_file": "c02-spann.md",
        "boundary": "负责 SPANN 的分块 posting 与 HNSW 回收上下文的配置装配；"
                    "不负责纯 HNSW 索引、不负责 segment 写入器。",
        "refs": [
            {"path": "rust/index/src/spann/types.rs",
             "symbols": ["GarbageCollectionContext", "SpannMetrics", "VersionsMapInner", "HnswGarbageCollectionContext"]},
            {"path": "rust/segment/src/spann_provider.rs",
             "symbols": ["SpannProvider", "HnswIndexProvider", "BlockfileProvider", "SpannProviderConfig"]},
        ],
    },

    # ============ D-Segment 与数据模型 ============
    {
        "feature_group": "D-Segment 与数据模型",
        "feature": "segment-writer",
        "title": "Segment 写入器与 commit",
        "page_file": "d01-segment-writer.md",
        "boundary": "负责把物化日志写入 metadata/record blockfile 并提交刷盘；"
                    "不负责日志读取、不负责索引检索。",
        "refs": [
            {"path": "rust/segment/src/blockfile_metadata.rs",
             "symbols": ["MetadataSegmentWriter", "MetadataSegmentFlusher", "BlockfileMetadata", "commit"]},
            {"path": "rust/segment/src/blockfile_record.rs",
             "symbols": ["RecordSegmentWriter", "RecordSegmentFlusher", "BlockfileRecord", "commit"]},
        ],
    },
    {
        "feature_group": "D-Segment 与数据模型",
        "feature": "collection-model",
        "title": "集合与租户数据模型",
        "page_file": "d02-collection-model.md",
        "boundary": "负责 collection/tenant/database 的类型定义与索引配置路由；"
                    "不负责持久化实现、不负责 HTTP 路由。",
        "refs": [
            {"path": "rust/types/src/collection.rs",
             "symbols": ["CollectionUuid", "Collection"]},
            {"path": "rust/types/src/collection_configuration.rs",
             "symbols": ["CollectionConfiguration", "HnswConfiguration", "SpannConfiguration"]},
            {"path": "rust/types/src/tenant.rs", "symbols": ["Tenant"]},
            {"path": "rust/types/src/database_name.rs", "symbols": ["DatabaseName"]},
        ],
    },

    # ============ E-Python 客户端 ============
    {
        "feature_group": "E-Python 客户端",
        "feature": "python-client",
        "title": "Python 客户端分层与共享系统",
        "page_file": "e01-python-client.md",
        "boundary": "负责 Client/AdminClient 门面与共享 System 的生命周期；"
                    "不负责服务端算子、不负责索引配置解析。",
        "refs": [
            {"path": "chromadb/api/client.py",
             "symbols": ["Client", "HttpClient", "PersistentClient", "create_collection", "SharedSystemClient", "AdminClient"]},
            {"path": "chromadb/api/async_client.py",
             "symbols": ["AsyncClient", "AsyncClientAPI"]},
            {"path": "chromadb/api/fastapi.py", "symbols": ["FastAPI"]},
            {"path": "chromadb/api/segment.py", "symbols": ["SegmentAPI"]},
        ],
    },
    {
        "feature_group": "E-Python 客户端",
        "feature": "embedding-function",
        "title": "Embedding Function 注册与配置还原",
        "page_file": "e02-embedding-function.md",
        "boundary": "负责嵌入函数协议、全局注册表与从集合配置反序列化；"
                    "不负责调用模型、不负责向量索引。",
        "refs": [
            {"path": "chromadb/utils/embedding_functions/__init__.py",
             "symbols": ["known_embedding_functions", "register_embedding_function", "config_to_embedding_function", "register_sparse_embedding_function"]},
            {"path": "chromadb/api/types.py",
             "symbols": ["EmbeddingFunction", "validate_embedding_function"]},
            {"path": "chromadb/api/collection_configuration.py",
             "symbols": ["CollectionConfiguration", "known_embedding_functions", "validate_embedding_function_config_is_safe"]},
        ],
    },
]

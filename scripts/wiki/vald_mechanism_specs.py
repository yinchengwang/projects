# -*- coding: utf-8 -*-
"""vald 机制清单（云原生分布式向量搜索引擎）。

盘点范围：Go 源码 1572 文件、约 66.8 万行；internal/ 910 文件 30.8 万行
（core/algorithm 图索引、net/grpc 传输、db 存储、k8s 集成），
pkg/ 466 文件 22.2 万行（agent/core 的 NGT/Faiss 服务、gateway/lb 聚合、
gateway/filter 与 mirror、discoverer/k8s、index/job 与 manager/index、
agent/sidecar 备份恢复）；apis/ 52 文件 10.7 万行为 gRPC 生成代码，不入页。
src-prefix = internal,pkg。

项目定位：Vald 是「云原生、可水平扩展的分布式 ANN 向量搜索引擎」，
以 agent 为索引执行单元、gateway 为请求分发与结果聚合层、discoverer 从 K8s
watch 节点/ Pod 拓扑、sidecar 负责索引落盘到对象存储。

三个独有机制面：
1. NGT 图索引与 vqueue 的「先删后插、时间戳最新者胜」增量建图，
   以及 Faiss 的 IVFPQ 训练/量化与 zstd+gob 压缩链；
2. LB 的「searchSubsetCount + quorum + 两波 BroadCastSlice 回退」搜索聚合，
   四种 Aggregator（标准堆/配对堆/切片/池化切片）与 NaN 等级保护；
3. sidecar observer/restorer 的「metadata 前后 stat 校验 + tar 管道」备份，
   「索引生成与上传解耦、失败不提交部分对象」的一致性协议。

源码锚点：vald@v1.8.1（.cache/repos/vald，codeload tarball，versions/VALD_VERSION）。
"""

GROUP_ORDER = [
    "A-索引后端",
    "B-网关与负载均衡",
    "C-索引管理与作业",
    "D-发现与元数据",
    "E-数据通路增强",
]

MECHANISM_SPECS = [
    # ============ A-索引后端 ============
    {
        "feature_group": "A-索引后端",
        "feature": "ngt-index",
        "title": "NGT 图索引与增量建图",
        "page_file": "a01-ngt-index.md",
        "boundary": "负责 NGT 图索引的 CGO 封装、vqueue 增量提交与建图；"
                    "不负责 gRPC 请求接入、不负责备份上传。",
        "refs": [
            {"path": "internal/core/algorithm/ngt/ngt.go",
             "symbols": ["NGT", "searchInto", "SearchValidatedInto", "stackSearchResultCap",
                         "GetGraphStatistics", "singleflight"]},
            {"path": "pkg/agent/core/ngt/service/ngt.go",
             "symbols": ["CreateIndex", "createIndexLocked", "backupBroken", "needsBackup",
                         "moveAndSwitchSavedData", "coreFastPath", "vq"]},
        ],
    },
    {
        "feature_group": "A-索引后端",
        "feature": "faiss-index",
        "title": "Faiss 量化索引与向量压缩",
        "page_file": "a02-faiss-index.md",
        "boundary": "负责 Faiss IVFPQ 索引的训练、增删查与 zstd/gob 压缩；"
                    "不负责 NGT 图索引、不负责网关分发。",
        "refs": [
            {"path": "internal/core/algorithm/faiss/faiss.go",
             "symbols": ["Faiss", "Train", "Add", "Search", "toSearchResult", "IVFPQ",
                         "InnerProduct", "HasNaNOrInf"]},
            {"path": "pkg/agent/core/faiss/service/faiss.go",
             "symbols": ["CreateIndex", "resetTrainState", "saveIndex", "moveAndSwitchSavedData"]},
            {"path": "internal/compress/zstd.go",
             "symbols": ["Compressor", "CompressVector", "DecompressVector", "NewZstd"]},
        ],
    },

    # ============ B-网关与负载均衡 ============
    {
        "feature_group": "B-网关与负载均衡",
        "feature": "search-aggregation",
        "title": "搜索聚合与法定人数",
        "page_file": "b01-search-aggregation.md",
        "boundary": "负责多 agent 搜索结果合并、quorum 提前终止与子集回退；"
                    "不负责 agent 内部建图、不负责索引持久化。",
        "refs": [
            {"path": "pkg/gateway/lb/handler/grpc/aggregation.go",
             "symbols": ["Aggregator", "aggregationSearch", "executeSearchBroadcast",
                         "searchSubsetCount", "searchQuorum", "newPairingHeap",
                         "DistPayload", "rankable"]},
            {"path": "pkg/gateway/lb/handler/grpc/search.go",
             "symbols": ["selectAggregator", "calculateNum", "doSearch", "prepareSearch"]},
        ],
    },
    {
        "feature_group": "B-网关与负载均衡",
        "feature": "gateway-broadcast",
        "title": "网关广播与镜像同步",
        "page_file": "b02-gateway-broadcast.md",
        "boundary": "负责 gRPC 目标地址管理与广播/多播执行，以及 mirror 的镜像注册；"
                    "不负责结果排序、不负责索引创建。",
        "refs": [
            {"path": "pkg/gateway/lb/service/gateway.go",
             "symbols": ["Gateway", "BroadCast", "BroadCastSlice", "DoMulti",
                         "NextRotateOffset", "BroadCastKind", "broadCastWith"]},
            {"path": "pkg/gateway/mirror/service/mirror.go",
             "symbols": ["Mirror", "registers", "Connect", "isSelfMirrorAddr",
                         "connectedOtherMirrorAddrs"]},
        ],
    },

    # ============ C-索引管理与作业 ============
    {
        "feature_group": "C-索引管理与作业",
        "feature": "index-manager",
        "title": "索引管理器的周期调度",
        "page_file": "c01-index-manager.md",
        "boundary": "负责按周期/阈值触发 CreateIndex 与 SaveIndex；"
                    "不负责 agent 内部建图算法、不负责 K8s 发现。",
        "refs": [
            {"path": "pkg/manager/index/service/indexer.go",
             "symbols": ["Indexer", "createIndex", "saveIndex", "saveOnTick",
                         "loadInfos", "IsIndexing"]},
            {"path": "pkg/manager/index/usecase/indexer.go",
             "symbols": ["run", "Start"]},
        ],
    },
    {
        "feature_group": "C-索引管理与作业",
        "feature": "index-job",
        "title": "索引作业与副本校正",
        "page_file": "c02-index-job.md",
        "boundary": "负责独立创建/保存作业与副本数校正（多余/短缺/时间戳）；"
                    "不负责网关请求分发、不负责 sidecar 备份。",
        "refs": [
            {"path": "pkg/index/job/creation/service/indexer.go",
             "symbols": ["Indexer", "doCreateIndex", "OrderedRangeConcurrent"]},
            {"path": "pkg/index/job/correction/service/corrector.go",
             "symbols": ["Corrector", "correctTimestamp", "correctOversupply",
                         "correctShortage", "loadReplicaInfo"]},
            {"path": "pkg/index/job/internal/targets/targets.go",
             "symbols": ["New", "Record", "Err"]},
        ],
    },

    # ============ D-发现与元数据 ============
    {
        "feature_group": "D-发现与元数据",
        "feature": "discoverer",
        "title": "K8s 节点与 Pod 发现",
        "page_file": "d01-discoverer.md",
        "boundary": "负责 watch K8s 资源并构建节点/Pod 快照供网关选址；"
                    "不负责 gRPC 广播、不负责索引持久化。",
        "refs": [
            {"path": "pkg/discoverer/k8s/service/discover.go",
             "symbols": ["Discoverer", "refreshSnapshots", "GetPods", "GetNodes",
                         "byMemoryUsage", "listControllers"]},
            {"path": "pkg/discoverer/k8s/service/watch.go",
             "symbols": ["listSyncController", "syncOnReconcile", "podEntries", "nodeEntries"]},
        ],
    },
    {
        "feature_group": "D-发现与元数据",
        "feature": "metadata-store",
        "title": "元数据与多后端存储适配",
        "page_file": "d02-metadata-store.md",
        "boundary": "负责 agent 索引元数据 JSON 落盘与 KVS/NoSQL 后端适配；"
                    "不负责向量图构建、不负责网关聚合。",
        "refs": [
            {"path": "pkg/agent/internal/metadata/metadata.go",
             "symbols": ["Metadata", "Load", "Store", "syncDir", "NGT", "Faiss"]},
            {"path": "internal/db/kvs/redis/redis.go",
             "symbols": ["Connector", "newClusterClient", "Connect"]},
            {"path": "internal/db/nosql/cassandra/cassandra.go",
             "symbols": ["Cassandra", "Select", "Batch", "Query"]},
        ],
    },

    # ============ E-数据通路增强 ============
    {
        "feature_group": "E-数据通路增强",
        "feature": "sidecar-backup",
        "title": "Sidecar 备份与恢复一致性",
        "page_file": "e01-sidecar-backup.md",
        "boundary": "负责把 agent 索引目录流式打包上传并在重启前恢复；"
                    "不负责索引创建、不负责请求分发。",
        "refs": [
            {"path": "pkg/agent/sidecar/service/observer/observer.go",
             "symbols": ["observer", "backup", "indexDir", "errSaveInProgress",
                         "isValidMetadata", "startBackupLoop"]},
            {"path": "pkg/agent/sidecar/service/restorer/restorer.go",
             "symbols": ["Restorer", "restore", "startRestore"]},
        ],
    },
    {
        "feature_group": "E-数据通路增强",
        "feature": "filter-pipeline",
        "title": "过滤链与有界并行",
        "page_file": "e02-filter-pipeline.md",
        "boundary": "负责 ingress/egress 过滤链调用与 errgroup 有界并行；"
                    "不负责 ANN 搜索算法、不负责对象存储。",
        "refs": [
            {"path": "pkg/gateway/filter/handler/grpc/handler.go",
             "symbols": ["filterSearchVector", "filterSearchDistances", "filterAddrs",
                         "vectorizerAddr"]},
            {"path": "internal/sync/errgroup/group.go",
             "symbols": ["Group", "NewBoundedFanOut", "SetLimit", "TryGo", "Wait"]},
        ],
    },
]

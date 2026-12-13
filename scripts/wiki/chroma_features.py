# -*- coding: utf-8 -*-
"""chroma 的特性清单与图规划（wiki v2）。

**这份文件与 pgvector_features.py 同域但零条目复用**：pgvector 盘的是
「向量当作 SQL 类型加两种索引访问方法」，chroma 盘的是一套完整的分布式
向量数据库系统——前端服务、基于 WAL3 的可复制日志、把记录/元数据/向量拆段
存储的 Segment 与 Blockfile、HNSW 与 SPANN 两种向量索引加量化与稀疏/全文
索引、worker 里的查询编排、以及 Python 与 Rust 两套客户端。它的难点不在
单一算法，而在版本、位点与段之间的引用关系：日志位点决定查询时效、版本
文件决定回收边界、清单决定读路径能走多远。

源码锚点（实测自 D:\\opensource-repos\\vector\\chroma）：
  rust/wal3/src/lib.rs                                   1,762 行 —— WAL3 公开接口与类型总表
  rust/wal3/src/manifest.rs                              2,033 行 —— Manifest 与快照指针
  rust/wal3/src/reader.rs                                3,987 行 —— LogReader 扫描读取
  rust/wal3/src/writer.rs                                2,085 行 —— 追加与批写入上层
  rust/wal3/src/cursors.rs                                 311 行 —— Cursor 与 CursorStore
  rust/wal3/src/gc.rs                                    1,025 行 —— 片段回收状态机
  rust/wal3/src/quorum_writer.rs                           326 行 —— 法定副本写入
  rust/log-service/src/lib.rs                            8,637 行 —— LogService 服务实现
  idl/chromadb/proto/logservice.proto                      277 行 —— PushLogs/PullLogs 契约
  rust/frontend/src/server.rs                            4,475 行 —— Frontend HTTP 路由
  rust/frontend/src/impls/service_based_frontend.rs      5,994 行 —— 服务转发实现
  rust/worker/src/server.rs                              1,490 行 —— QueryService 服务端
  rust/worker/src/execution/orchestration/compact.rs     5,296 行 —— 合拢编排全流程
  rust/worker/src/execution/orchestration/log_fetch_orchestrator.rs 1,402 行 —— 拉日志补齐
  rust/worker/src/execution/operators/filter.rs          2,066 行 —— 过滤算子
  rust/worker/src/compactor/scheduler.rs                 1,755 行 —— 合拢调度
  rust/segment/src/types.rs                              3,108 行 —— 三类段类型定义
  rust/segment/src/blockfile_record.rs                   2,539 行 —— 记录段读写
  rust/segment/src/blockfile_metadata.rs                 5,683 行 —— 元数据段读写
  rust/segment/src/version_file.rs                         866 行 —— 版本文件与谱系
  rust/segment/src/distributed_hnsw.rs                     502 行 —— 分布式 HNSW 段
  rust/segment/src/distributed_spann.rs                  1,288 行 —— 分布式 SPANN 段
  rust/blockstore/src/arrow/blockfile.rs                 3,041 行 —— Arrow 列式块存储
  rust/blockstore/src/arrow/ordered_blockfile_writer.rs 1,174 行 —— 有序块写入
  rust/index/src/hnsw.rs                                   411 行 —— HNSW 配置与索引
  rust/index/src/hnsw_provider.rs                          817 行 —— HNSW 提供者
  rust/index/src/spann/types.rs                          5,418 行 —— SPANN 类型与分区
  rust/index/src/quantization/single_bit.rs                902 行 —— 单比特量化
  rust/index/src/sparse/maxscore.rs                      1,325 行 —— MaxScore 打分
  rust/index/src/fulltext/types.rs                       1,309 行 —— 全文索引类型
  rust/sysdb/src/sysdb.rs                                3,433 行 —— SysDb 目录服务
  rust/garbage_collector/src/garbage_collector_orchestrator_v2.rs 1,931 行 —— GC 编排
  rust/garbage_collector/src/construct_version_graph_orchestrator.rs 801 行 —— 版本图构建
  rust/storage/src/lib.rs                                  621 行 —— Storage 抽象
  rust/storage/src/s3.rs                                 2,120 行 —— S3Storage 实现
  rust/distance/src/types.rs                               492 行 —— DistanceFunction 分派
  chromadb/api/client.py                                   875 行 —— Python 客户端实现
  chromadb/api/models/Collection.py                        681 行 —— Collection 接口
  chromadb/utils/embedding_functions/__init__.py           311 行 —— EmbeddingFunction 基类
  rust/chroma/src/collection.rs                          2,708 行 —— Rust 客户端集合
  repo_scale.py --show chroma 登记 386,644 行 / 1,006 文件 / T3-大档。

**与同域前序项目的对照（源码核对）**：
  - pgvector 的向量是 PG 的 varlena 值加索引访问方法；chroma 的向量落在
    Blockfile 列式段里、由 worker 编排搜索，没有 SQL 排序键这一层。
  - faiss 盘的是 C++ 独立索引内核的训练与搜索；chroma 的 HNSW/SPANN 是
    服务里的分片索引，构建走段、查询走编排合并，不是单机 Index 对象。
  - leveldb 盘的是单机 LSM 的写路径；chroma 的合拢确实把小段并大段，但
    底座是 WAL3 加对象存储、靠版本文件管引用，与 LSM 不是同一套机制。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几
张图。清单与日志位点、合拢与版本回收、条件写与附加函数跨多文件、多次状态
跃迁、失败模式多，列深页；其余单文件机制列标准页。
"""

# 深页白名单：跨多文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "ServiceBasedFrontend 转发到后端服务",
    "条件写 OCC 与 PushLogsCondition",
    "AttachedFunction 附加函数挂载",
    "Manifest 清单与 SnapshotPointer",
    "LogReader 从 Manifest 扫描读取",
    "Writer 追加与 BatchManager 批处理",
    "Cursor 游标与 INTRINSIC_CURSOR",
    "write_quorum 多副本法定写入",
    "WAL3 Garbage 与 GarbageCollector",
    "ReplicatedFragmentManager 复制管理",
    "RecordSegmentWriter 与记录段刷盘",
    "VersionFile 版本文件与谱系",
    "DistributedHNSWSegmentWriter 分布式写入",
    "HnswIndexProvider 构建与加载",
    "Spann 分区与 PostingList",
    "QuantizedSpann 中心搜索与量化",
    "MaxScore 稀疏打分剪枝",
    "KnnOrchestrator 多查询并行分支",
    "FilterOrchestrator 过滤先行",
    "LogFetchOrchestrator 日志拉取补齐",
    "ApplyLogsOrchestrator 应用日志到段",
    "SqliteSysDb 本地目录存储",
    "Shard 分片与 CollectionAndSegments",
    "ConditionalTransaction 条件事务",
    "PersistentClient 本地嵌入式客户端",
    "EmbeddingFunction 抽象接口",
    "Compaction Scheduler 调度策略",
    "CompactOrchestrator 段合并执行",
    "GarbageCollectorOrchestrator 版本回收",
    "VersionGraph 构建与 lineage 追溯",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [
    ("A 服务与 API 面", [
        ("Frontend HTTP 路由与心跳接口",
         "运维用 axum 路由调用健康检查与 HeartbeatResponse，前端据此判断服务是否存活并发现节点",
         [
          ("struct-layout", "Frontend的存储结构排布",
           "让读者看到server.rs 里 Router 的 get/post/patch 路由表与 HeartbeatResponse 的返回字段的字段顺序与类型宽度，从而理解为什么探活请求不经过业务计量也能独立返回"),
          ("tree-ops", "Frontend上的遍历过程",
           "让读者看到server.rs 里 Router 的 get/post/patch 路由表与 HeartbeatResponse 的返回字段沿结构逐层推进时访问过的节点，从而理解为什么探活请求不经过业务计量也能独立返回"),
          ("flow-chart", "Frontend的分叉流程",
           "让读者看到server.rs 里 Router 的 get/post/patch 路由表与 HeartbeatResponse 的返回字段在哪个条件处分成几条路，从而理解为什么探活请求不经过业务计量也能独立返回"),
         ]),

        ("ServiceBasedFrontend 转发到后端服务",
         "开发者调用读写接口时 Frontend 把请求翻译成 gRPC 发给 QueryService、SysDb 与 LogService，而不是自己存数据",
         [
          ("array-segments", "ServiceBasedFrontend的分段布局",
           "让读者看到service_based_frontend.rs 中 ServiceBasedFrontend 向下游三个服务发请求的方法集合被切成的连续分段与偏移，从而理解为什么前端层可以替换为内存实现而不改接口契约"),
          ("layer-graph", "ServiceBasedFrontend在各层上的副本",
           "让读者看到同一份service_based_frontend.rs 中 ServiceBasedFrontend 向下游三个服务发请求的方法集合在不同层各存一份的差异，从而理解为什么前端层可以替换为内存实现而不改接口契约"),
          ("trace-path", "ServiceBasedFrontend的一次实际轨迹",
           "让读者看到一次真实调用沿service_based_frontend.rs 中 ServiceBasedFrontend 向下游三个服务发请求的方法集合走过的点与跳过的点，从而理解为什么前端层可以替换为内存实现而不改接口契约"),
          ("matrix-grid", "ServiceBasedFrontend的判定矩阵",
           "让读者看到service_based_frontend.rs 中 ServiceBasedFrontend 向下游三个服务发请求的方法集合的每个条件组合落在真格还是假格，从而理解为什么前端层可以替换为内存实现而不改接口契约"),
         ]),

        ("Worker QueryService 查询服务入口",
         "查询最终落到 Worker 的 QueryService 上执行，编排器在那里把过滤、扫描与合并串成流水线",
         [
          ("space-scale", "Worker的空间占用对比",
           "让读者看到worker/server.rs 里 QueryService 的 handler 与它启动的编排任务在不同规模下占用的字节或条目比例，从而理解为什么一次 query 会在 worker 里展开成多条并行任务"),
          ("arch-layers", "Worker所在的架构层次",
           "让读者看到worker/server.rs 里 QueryService 的 handler 与它启动的编排任务处在系统哪一层、依赖方向朝哪，从而理解为什么一次 query 会在 worker 里展开成多条并行任务"),
          ("sequence-diagram", "Worker的跨组件时序",
           "让读者看到worker/server.rs 里 QueryService 的 handler 与它启动的编排任务在几个组件之间往返的顺序，从而理解为什么一次 query 会在 worker 里展开成多条并行任务"),
         ]),

        ("LogService PushLogs 与 PullLogs 接口",
         "写入方把 OperationRecord 推给日志服务、合拢方按位点拉取，logservice.proto 定义了这组 gRPC 契约",
         [
          ("matrix-grid", "LogService的判定矩阵",
           "让读者看到PushLogsRequest、PullLogsRequest 与 PushLogsCondition 三个消息在 logservice.proto 里的字段的每个条件组合落在真格还是假格，从而理解为什么写入与读取可以在不同进程里靠位点对齐"),
          ("cache-hierarchy", "LogService在缓存层级间的搬运",
           "让读者看到PushLogsRequest、PullLogsRequest 与 PushLogsCondition 三个消息在 logservice.proto 里的字段从内存到对象存储逐级下沉的位置，从而理解为什么写入与读取可以在不同进程里靠位点对齐"),
          ("timeline-gantt", "LogService的时间重叠",
           "让读者看到围绕PushLogsRequest、PullLogsRequest 与 PushLogsCondition 三个消息在 logservice.proto 里的字段的几条工作线在时间轴上如何重叠，从而理解为什么写入与读取可以在不同进程里靠位点对齐"),
         ]),

        ("条件写 OCC 与 PushLogsCondition",
         "并发写入同一集合时靠 OccReadToken 与 PushLogsCondition 做乐观校验，冲突时整批拒绝而不是覆盖",
         [
          ("graph-relate", "条件写的指向关系",
           "让读者看到PushLogsCondition 携带的预期位点与 OccReadToken 在写入时被比对的位置指向谁、被谁持有，从而理解为什么两个客户端同时写不会静默互相覆盖"),
          ("step-machine", "条件写的逐步状态变化",
           "让读者看到PushLogsCondition 携带的预期位点与 OccReadToken 在写入时被比对的位置每推进一步改了哪个字段，从而理解为什么两个客户端同时写不会静默互相覆盖"),
          ("collection-state", "条件写此刻的集合状态",
           "让读者看到PushLogsCondition 携带的预期位点与 OccReadToken 在写入时被比对的位置此刻实际装着哪些元素，从而理解为什么两个客户端同时写不会静默互相覆盖"),
          ("layer-graph", "条件写在各层上的副本",
           "让读者看到同一份PushLogsCondition 携带的预期位点与 OccReadToken 在写入时被比对的位置在不同层各存一份的差异，从而理解为什么两个客户端同时写不会静默互相覆盖"),
         ]),

        ("Quota 与 Metering 配额计量",
         "租户发请求前先经 quota 检查、Metering 按读写动作记账，超额请求在进入执行前就被挡下",
         [
          ("tree-ops", "Quota上的遍历过程",
           "让读者看到quota/mod.rs 的检查函数与 StartRequest、ReadAction、WriteAction 的计量点沿结构逐层推进时访问过的节点，从而理解为什么超限租户的请求不会占用 worker 的执行资源"),
          ("state-diff", "Quota操作前后对比",
           "让读者看到操作前后quota/mod.rs 的检查函数与 StartRequest、ReadAction、WriteAction 的计量点逐字节的差异，从而理解为什么超限租户的请求不会占用 worker 的执行资源"),
          ("curve-plot", "Quota随参数变化的取舍",
           "让读者看到quota/mod.rs 的检查函数与 StartRequest、ReadAction、WriteAction 的计量点随参数增大时的两侧指标如何互相让步，从而理解为什么超限租户的请求不会占用 worker 的执行资源"),
         ]),

        ("租户与数据库身份校验",
         "每个请求都带 Tenant 与 Database 名，前端先校验身份与命名再把请求路由到对应集合",
         [
          ("layer-graph", "租户与数据库身份校验在各层上的副本",
           "让读者看到同一份validate_name 与 Tenant、DatabaseName 在请求路径上的校验顺序在不同层各存一份的差异，从而理解为什么跨租户读写会在入口处被拒绝"),
          ("flow-chart", "租户与数据库身份校验的分叉流程",
           "让读者看到validate_name 与 Tenant、DatabaseName 在请求路径上的校验顺序在哪个条件处分成几条路，从而理解为什么跨租户读写会在入口处被拒绝"),
          ("struct-layout", "租户与数据库身份校验的存储结构排布",
           "让读者看到validate_name 与 Tenant、DatabaseName 在请求路径上的校验顺序的字段顺序与类型宽度，从而理解为什么跨租户读写会在入口处被拒绝"),
         ]),

        ("AttachedFunction 附加函数挂载",
         "开发者把一个函数挂到集合上，之后每次写入都触发它执行，AttachedFunction 记录挂载配置与进度",
         [
          ("arch-layers", "AttachedFunction所在的架构层次",
           "让读者看到AttachFunctionRequest 到 attached_function_orchestrator.rs 里函数任务的创建路径处在系统哪一层、依赖方向朝哪，从而理解为什么附加函数能跟随日志位置断点续跑"),
          ("trace-path", "AttachedFunction的一次实际轨迹",
           "让读者看到一次真实调用沿AttachFunctionRequest 到 attached_function_orchestrator.rs 里函数任务的创建路径走过的点与跳过的点，从而理解为什么附加函数能跟随日志位置断点续跑"),
          ("array-segments", "AttachedFunction的分段布局",
           "让读者看到AttachFunctionRequest 到 attached_function_orchestrator.rs 里函数任务的创建路径被切成的连续分段与偏移，从而理解为什么附加函数能跟随日志位置断点续跑"),
          ("step-machine", "AttachedFunction的逐步状态变化",
           "让读者看到AttachFunctionRequest 到 attached_function_orchestrator.rs 里函数任务的创建路径每推进一步改了哪个字段，从而理解为什么附加函数能跟随日志位置断点续跑"),
         ]),

        ("Search、Get、Count 三类读请求分派",
         "前端按操作类型把请求分成 SearchRequest、GetRequest、CountRequest 三条读路径分别送进对应编排器",
         [
          ("cache-hierarchy", "Search、Get、Count在缓存层级间的搬运",
           "让读者看到server.rs 中三种请求结构体被分派到不同 handler 的位置从内存到对象存储逐级下沉的位置，从而理解为什么计数查询不必走向量搜索的整条链"),
          ("sequence-diagram", "Search、Get、Count的跨组件时序",
           "让读者看到server.rs 中三种请求结构体被分派到不同 handler 的位置在几个组件之间往返的顺序，从而理解为什么计数查询不必走向量搜索的整条链"),
          ("space-scale", "Search、Get、Count的空间占用对比",
           "让读者看到server.rs 中三种请求结构体被分派到不同 handler 的位置在不同规模下占用的字节或条目比例，从而理解为什么计数查询不必走向量搜索的整条链"),
         ]),

        ("ForkCollection 集合分叉",
         "开发者从已有集合分叉出一个新集合，ForkLogsRequest 把原集合日志复制为新集合的起点而不是重灌数据",
         [
          ("step-machine", "ForkCollection的逐步状态变化",
           "让读者看到fork 时新集合的日志位点如何从源集合尾部接续每推进一步改了哪个字段，从而理解为什么分叉能瞬间得到一份独立副本"),
          ("timeline-gantt", "ForkCollection的时间重叠",
           "让读者看到围绕fork 时新集合的日志位点如何从源集合尾部接续的几条工作线在时间轴上如何重叠，从而理解为什么分叉能瞬间得到一份独立副本"),
          ("matrix-grid", "ForkCollection的判定矩阵",
           "让读者看到fork 时新集合的日志位点如何从源集合尾部接续的每个条件组合落在真格还是假格，从而理解为什么分叉能瞬间得到一份独立副本"),
         ]),

    ]),

    ("B WAL3 日志与游标", [
        ("Manifest 清单与 SnapshotPointer",
         "WAL3 用 Manifest 记录全部 Fragment 的边界，SnapshotPointer 指向最近快照，读方只读清单就能定位任意位点",
         [
          ("state-diff", "Manifest操作前后对比",
           "让读者看到操作前后Manifest 与 Snapshot、SnapshotPointer 三者的字段和指向关系逐字节的差异，从而理解为什么读日志不需要遍历对象存储里的全部片段文件"),
          ("collection-state", "Manifest此刻的集合状态",
           "让读者看到Manifest 与 Snapshot、SnapshotPointer 三者的字段和指向关系此刻实际装着哪些元素，从而理解为什么读日志不需要遍历对象存储里的全部片段文件"),
          ("graph-relate", "Manifest的指向关系",
           "让读者看到Manifest 与 Snapshot、SnapshotPointer 三者的字段和指向关系指向谁、被谁持有，从而理解为什么读日志不需要遍历对象存储里的全部片段文件"),
          ("trace-path", "Manifest的一次实际轨迹",
           "让读者看到一次真实调用沿Manifest 与 Snapshot、SnapshotPointer 三者的字段和指向关系走过的点与跳过的点，从而理解为什么读日志不需要遍历对象存储里的全部片段文件"),
         ]),

        ("Fragment 分片与 FragmentSeqNo 顺序",
         "日志被切成带 FragmentUuid 的片段并按 FragmentSeqNo 编号，写入顺序就等于编号顺序",
         [
          ("flow-chart", "Fragment的分叉流程",
           "让读者看到FragmentSeqNo 与 FragmentUuid 在片段命名中的编号方式在哪个条件处分成几条路，从而理解为什么片段可以乱序到达却仍能按序拼接"),
          ("curve-plot", "Fragment随参数变化的取舍",
           "让读者看到FragmentSeqNo 与 FragmentUuid 在片段命名中的编号方式随参数增大时的两侧指标如何互相让步，从而理解为什么片段可以乱序到达却仍能按序拼接"),
          ("tree-ops", "Fragment上的遍历过程",
           "让读者看到FragmentSeqNo 与 FragmentUuid 在片段命名中的编号方式沿结构逐层推进时访问过的节点，从而理解为什么片段可以乱序到达却仍能按序拼接"),
         ]),

        ("LogReader 从 Manifest 扫描读取",
         "LogReader 按清单从指定位点 scan_from_manifest 扫出连续记录，读到哪算哪并返回下一位点",
         [
          ("trace-path", "LogReader的一次实际轨迹",
           "让读者看到一次真实调用沿scan_from_manifest 的起始位点参数与 Limits 上限如何决定返回条数走过的点与跳过的点，从而理解为什么拉日志既能续读又不会一次读爆内存"),
          ("struct-layout", "LogReader的存储结构排布",
           "让读者看到scan_from_manifest 的起始位点参数与 Limits 上限如何决定返回条数的字段顺序与类型宽度，从而理解为什么拉日志既能续读又不会一次读爆内存"),
          ("layer-graph", "LogReader在各层上的副本",
           "让读者看到同一份scan_from_manifest 的起始位点参数与 Limits 上限如何决定返回条数在不同层各存一份的差异，从而理解为什么拉日志既能续读又不会一次读爆内存"),
          ("timeline-gantt", "LogReader的时间重叠",
           "让读者看到围绕scan_from_manifest 的起始位点参数与 Limits 上限如何决定返回条数的几条工作线在时间轴上如何重叠，从而理解为什么拉日志既能续读又不会一次读爆内存"),
         ]),

        ("Writer 追加与 BatchManager 批处理",
         "写入方经 BatchManager 把多条记录攒成一批再落盘成片段，单条 append 的延迟被摊薄",
         [
          ("sequence-diagram", "Writer的跨组件时序",
           "让读者看到AppendWork 与 BatchManager 把零散 append 合成一个 Fragment 的聚合点在几个组件之间往返的顺序，从而理解为什么高频小写入不会在对象存储上留下碎片"),
          ("array-segments", "Writer的分段布局",
           "让读者看到AppendWork 与 BatchManager 把零散 append 合成一个 Fragment 的聚合点被切成的连续分段与偏移，从而理解为什么高频小写入不会在对象存储上留下碎片"),
          ("arch-layers", "Writer所在的架构层次",
           "让读者看到AppendWork 与 BatchManager 把零散 append 合成一个 Fragment 的聚合点处在系统哪一层、依赖方向朝哪，从而理解为什么高频小写入不会在对象存储上留下碎片"),
          ("collection-state", "Writer此刻的集合状态",
           "让读者看到AppendWork 与 BatchManager 把零散 append 合成一个 Fragment 的聚合点此刻实际装着哪些元素，从而理解为什么高频小写入不会在对象存储上留下碎片"),
         ]),

        ("Cursor 游标与 INTRINSIC_CURSOR",
         "每个消费方用 CursorName 命名自己的游标存在 CursorStore 里，INTRINSIC_CURSOR 是系统内建的那条",
         [
          ("timeline-gantt", "Cursor的时间重叠",
           "让读者看到围绕Cursor、CursorName 与 CursorStore 三者命名和存储的对应的几条工作线在时间轴上如何重叠，从而理解为什么多个消费方能各自记住自己的日志位点互不干扰"),
          ("space-scale", "Cursor的空间占用对比",
           "让读者看到Cursor、CursorName 与 CursorStore 三者命名和存储的对应在不同规模下占用的字节或条目比例，从而理解为什么多个消费方能各自记住自己的日志位点互不干扰"),
          ("cache-hierarchy", "Cursor在缓存层级间的搬运",
           "让读者看到Cursor、CursorName 与 CursorStore 三者命名和存储的对应从内存到对象存储逐级下沉的位置，从而理解为什么多个消费方能各自记住自己的日志位点互不干扰"),
          ("curve-plot", "Cursor随参数变化的取舍",
           "让读者看到Cursor、CursorName 与 CursorStore 三者命名和存储的对应随参数增大时的两侧指标如何互相让步，从而理解为什么多个消费方能各自记住自己的日志位点互不干扰"),
         ]),

        ("write_quorum 多副本法定写入",
         "片段先写到多个副本，用 write_quorum 等齐法定数量才算落盘，少数副本故障不丢数据",
         [
          ("collection-state", "write_quorum此刻的集合状态",
           "让读者看到write_quorum 等待的法定副本数与失败时的重试路径此刻实际装着哪些元素，从而理解为什么一个副本宕机时写入仍能成功返回"),
          ("matrix-grid", "write_quorum的判定矩阵",
           "让读者看到write_quorum 等待的法定副本数与失败时的重试路径的每个条件组合落在真格还是假格，从而理解为什么一个副本宕机时写入仍能成功返回"),
          ("step-machine", "write_quorum的逐步状态变化",
           "让读者看到write_quorum 等待的法定副本数与失败时的重试路径每推进一步改了哪个字段，从而理解为什么一个副本宕机时写入仍能成功返回"),
          ("struct-layout", "write_quorum的存储结构排布",
           "让读者看到write_quorum 等待的法定副本数与失败时的重试路径的字段顺序与类型宽度，从而理解为什么一个副本宕机时写入仍能成功返回"),
         ]),

        ("WAL3 Garbage 与 GarbageCollector",
         "超过所有游标位点的旧片段被 GarbageCollector 判为 Garbage 后删除，清单随之更新",
         [
          ("curve-plot", "WAL3随参数变化的取舍",
           "让读者看到GarbageCollectionState 如何从游标最小值推出可删片段集合随参数增大时的两侧指标如何互相让步，从而理解为什么日志不会随时间无限堆积"),
          ("graph-relate", "WAL3的指向关系",
           "让读者看到GarbageCollectionState 如何从游标最小值推出可删片段集合指向谁、被谁持有，从而理解为什么日志不会随时间无限堆积"),
          ("state-diff", "WAL3操作前后对比",
           "让读者看到操作前后GarbageCollectionState 如何从游标最小值推出可删片段集合逐字节的差异，从而理解为什么日志不会随时间无限堆积"),
          ("array-segments", "WAL3的分段布局",
           "让读者看到GarbageCollectionState 如何从游标最小值推出可删片段集合被切成的连续分段与偏移，从而理解为什么日志不会随时间无限堆积"),
         ]),

        ("ExponentialBackoff 退避重试",
         "对象存储限流或冲突时按指数退避重试，避免所有写入方同时重试把存储压垮",
         [
          ("struct-layout", "ExponentialBackoff的存储结构排布",
           "让读者看到ExponentialBackoff 的退避步长序列与封顶值的字段顺序与类型宽度，从而理解为什么短时抖动不会演变成重试风暴"),
          ("tree-ops", "ExponentialBackoff上的遍历过程",
           "让读者看到ExponentialBackoff 的退避步长序列与封顶值沿结构逐层推进时访问过的节点，从而理解为什么短时抖动不会演变成重试风暴"),
          ("flow-chart", "ExponentialBackoff的分叉流程",
           "让读者看到ExponentialBackoff 的退避步长序列与封顶值在哪个条件处分成几条路，从而理解为什么短时抖动不会演变成重试风暴"),
         ]),

        ("SnapshotCache 快照缓存",
         "最近的 Snapshot 被缓存起来，反复读清单时不必每次重新拉取和解析整份 Manifest",
         [
          ("array-segments", "SnapshotCache的分段布局",
           "让读者看到SnapshotCache 里缓存的快照指针与失效条件被切成的连续分段与偏移，从而理解为什么热读路径的清单解析开销能被省掉"),
          ("layer-graph", "SnapshotCache在各层上的副本",
           "让读者看到同一份SnapshotCache 里缓存的快照指针与失效条件在不同层各存一份的差异，从而理解为什么热读路径的清单解析开销能被省掉"),
          ("trace-path", "SnapshotCache的一次实际轨迹",
           "让读者看到一次真实调用沿SnapshotCache 里缓存的快照指针与失效条件走过的点与跳过的点，从而理解为什么热读路径的清单解析开销能被省掉"),
         ]),

        ("FragmentManager 与 ManifestManager 工厂接口",
         "上层通过 FragmentManagerFactory、ManifestManagerFactory 拿到具体管理器，S3 与复制实现可以互换",
         [
          ("space-scale", "FragmentManager的空间占用对比",
           "让读者看到interfaces/mod.rs 里两组 Factory 与 Consumer、Publisher 接口的划分在不同规模下占用的字节或条目比例，从而理解为什么测试能注入假存储而生产代码不用改"),
          ("arch-layers", "FragmentManager所在的架构层次",
           "让读者看到interfaces/mod.rs 里两组 Factory 与 Consumer、Publisher 接口的划分处在系统哪一层、依赖方向朝哪，从而理解为什么测试能注入假存储而生产代码不用改"),
          ("sequence-diagram", "FragmentManager的跨组件时序",
           "让读者看到interfaces/mod.rs 里两组 Factory 与 Consumer、Publisher 接口的划分在几个组件之间往返的顺序，从而理解为什么测试能注入假存储而生产代码不用改"),
         ]),

        ("S3FragmentUploader 与 S3FragmentPuller 传输",
         "片段在对象存储与本地之间经 Uploader 与 Puller 搬运，ManifestReader 负责读清单头部",
         [
          ("matrix-grid", "S3FragmentUploader的判定矩阵",
           "让读者看到S3FragmentUploader 上传路径与 S3FragmentPuller 下载路径的键命名的每个条件组合落在真格还是假格，从而理解为什么片段文件在存储上能被唯一定位"),
          ("cache-hierarchy", "S3FragmentUploader在缓存层级间的搬运",
           "让读者看到S3FragmentUploader 上传路径与 S3FragmentPuller 下载路径的键命名从内存到对象存储逐级下沉的位置，从而理解为什么片段文件在存储上能被唯一定位"),
          ("timeline-gantt", "S3FragmentUploader的时间重叠",
           "让读者看到围绕S3FragmentUploader 上传路径与 S3FragmentPuller 下载路径的键命名的几条工作线在时间轴上如何重叠，从而理解为什么片段文件在存储上能被唯一定位"),
         ]),

        ("ReplicatedFragmentManager 复制管理",
         "复制模式下 ReplicatedFragmentManagerFactory 统管多副本的片段上传与清单发布",
         [
          ("graph-relate", "ReplicatedFragmentManager的指向关系",
           "让读者看到ReplicatedFragmentManagerFactory 与 StorageWrapper 的职责分工指向谁、被谁持有，从而理解为什么多副本一致性只在这一层收口"),
          ("step-machine", "ReplicatedFragmentManager的逐步状态变化",
           "让读者看到ReplicatedFragmentManagerFactory 与 StorageWrapper 的职责分工每推进一步改了哪个字段，从而理解为什么多副本一致性只在这一层收口"),
          ("collection-state", "ReplicatedFragmentManager此刻的集合状态",
           "让读者看到ReplicatedFragmentManagerFactory 与 StorageWrapper 的职责分工此刻实际装着哪些元素，从而理解为什么多副本一致性只在这一层收口"),
          ("layer-graph", "ReplicatedFragmentManager在各层上的副本",
           "让读者看到同一份ReplicatedFragmentManagerFactory 与 StorageWrapper 的职责分工在不同层各存一份的差异，从而理解为什么多副本一致性只在这一层收口"),
         ]),

    ]),

    ("C Segment 与 Blockfile 存储", [
        ("Record、Metadata、Vector 三类 Segment",
         "一条记录的向量、文档与元数据被拆进三类 Segment 分开存，读哪部分只碰哪个段",
         [
          ("tree-ops", "Record、Metadata、Vector上的遍历过程",
           "让读者看到segment/types.rs 中 SegmentType 枚举给三类段的划分沿结构逐层推进时访问过的节点，从而理解为什么只查元数据时不必读向量数据"),
          ("state-diff", "Record、Metadata、Vector操作前后对比",
           "让读者看到操作前后segment/types.rs 中 SegmentType 枚举给三类段的划分逐字节的差异，从而理解为什么只查元数据时不必读向量数据"),
          ("curve-plot", "Record、Metadata、Vector随参数变化的取舍",
           "让读者看到segment/types.rs 中 SegmentType 枚举给三类段的划分随参数增大时的两侧指标如何互相让步，从而理解为什么只查元数据时不必读向量数据"),
         ]),

        ("RecordSegmentWriter 与记录段刷盘",
         "合拢后的记录经 RecordSegmentWriter 写成不可变记录段，写满即封闭不再修改",
         [
          ("layer-graph", "RecordSegmentWriter在各层上的副本",
           "让读者看到同一份RecordSegmentWriter 与 RecordSegmentFlusher 的先后交接在不同层各存一份的差异，从而理解为什么已封闭段能被任意多读者并发读"),
          ("flow-chart", "RecordSegmentWriter的分叉流程",
           "让读者看到RecordSegmentWriter 与 RecordSegmentFlusher 的先后交接在哪个条件处分成几条路，从而理解为什么已封闭段能被任意多读者并发读"),
          ("struct-layout", "RecordSegmentWriter的存储结构排布",
           "让读者看到RecordSegmentWriter 与 RecordSegmentFlusher 的先后交接的字段顺序与类型宽度，从而理解为什么已封闭段能被任意多读者并发读"),
          ("cache-hierarchy", "RecordSegmentWriter在缓存层级间的搬运",
           "让读者看到RecordSegmentWriter 与 RecordSegmentFlusher 的先后交接从内存到对象存储逐级下沉的位置，从而理解为什么已封闭段能被任意多读者并发读"),
         ]),

        ("MetadataSegmentWriter 元数据段",
         "元数据的键值对单独写成段并可按 key 查找，更新走新增版本而不是原地改",
         [
          ("arch-layers", "MetadataSegmentWriter所在的架构层次",
           "让读者看到MetadataSegmentWriter 与 MetadataSegmentReader 的读写接口处在系统哪一层、依赖方向朝哪，从而理解为什么元数据更新需要再写一段而不是改旧段"),
          ("trace-path", "MetadataSegmentWriter的一次实际轨迹",
           "让读者看到一次真实调用沿MetadataSegmentWriter 与 MetadataSegmentReader 的读写接口走过的点与跳过的点，从而理解为什么元数据更新需要再写一段而不是改旧段"),
          ("array-segments", "MetadataSegmentWriter的分段布局",
           "让读者看到MetadataSegmentWriter 与 MetadataSegmentReader 的读写接口被切成的连续分段与偏移，从而理解为什么元数据更新需要再写一段而不是改旧段"),
         ]),

        ("Arrow Blockfile 列式块存储",
         "段的底层是 Arrow 列式 Blockfile，同一列连续存放便于按列扫描与向量化读取",
         [
          ("cache-hierarchy", "Arrow在缓存层级间的搬运",
           "让读者看到blockfile.rs 中 ArrowBlockfileReader 按列取数的路径从内存到对象存储逐级下沉的位置，从而理解为什么列扫描比逐行读取同样的字节少很多"),
          ("sequence-diagram", "Arrow的跨组件时序",
           "让读者看到blockfile.rs 中 ArrowBlockfileReader 按列取数的路径在几个组件之间往返的顺序，从而理解为什么列扫描比逐行读取同样的字节少很多"),
          ("space-scale", "Arrow的空间占用对比",
           "让读者看到blockfile.rs 中 ArrowBlockfileReader 按列取数的路径在不同规模下占用的字节或条目比例，从而理解为什么列扫描比逐行读取同样的字节少很多"),
         ]),

        ("OrderedBlockfileWriter 有序块写入",
         "需要按键有序的段由 OrderedBlockfileWriter 保证块内与块间键序，查找可走二分",
         [
          ("step-machine", "OrderedBlockfileWriter的逐步状态变化",
           "让读者看到OrderedBlockfileWriter 写入时维护的块间键序边界每推进一步改了哪个字段，从而理解为什么有序段的点查比无序段少读很多块"),
          ("timeline-gantt", "OrderedBlockfileWriter的时间重叠",
           "让读者看到围绕OrderedBlockfileWriter 写入时维护的块间键序边界的几条工作线在时间轴上如何重叠，从而理解为什么有序段的点查比无序段少读很多块"),
          ("matrix-grid", "OrderedBlockfileWriter的判定矩阵",
           "让读者看到OrderedBlockfileWriter 写入时维护的块间键序边界的每个条件组合落在真格还是假格，从而理解为什么有序段的点查比无序段少读很多块"),
         ]),

        ("BlockfileProvider 读取提供者",
         "上层通过 BlockfileProvider 拿文件读取器，不直接依赖本地文件还是对象存储的差别",
         [
          ("state-diff", "BlockfileProvider操作前后对比",
           "让读者看到操作前后BlockfileProvider 接口把本地与远程读取统一成同一调用逐字节的差异，从而理解为什么同一套查询代码能在本地与分布式两种部署跑"),
          ("collection-state", "BlockfileProvider此刻的集合状态",
           "让读者看到BlockfileProvider 接口把本地与远程读取统一成同一调用此刻实际装着哪些元素，从而理解为什么同一套查询代码能在本地与分布式两种部署跑"),
          ("graph-relate", "BlockfileProvider的指向关系",
           "让读者看到BlockfileProvider 接口把本地与远程读取统一成同一调用指向谁、被谁持有，从而理解为什么同一套查询代码能在本地与分布式两种部署跑"),
         ]),

        ("VersionFile 版本文件与谱系",
         "每个段版本写一份 VersionFile 记录它由哪些文件和上级版本构成，回滚与回收都靠它追溯",
         [
          ("flow-chart", "VersionFile的分叉流程",
           "让读者看到VersionFile 里指向父版本与构成文件的字段在哪个条件处分成几条路，从而理解为什么删除旧版本时能准确算出哪些文件已无人引用"),
          ("curve-plot", "VersionFile随参数变化的取舍",
           "让读者看到VersionFile 里指向父版本与构成文件的字段随参数增大时的两侧指标如何互相让步，从而理解为什么删除旧版本时能准确算出哪些文件已无人引用"),
          ("tree-ops", "VersionFile上的遍历过程",
           "让读者看到VersionFile 里指向父版本与构成文件的字段沿结构逐层推进时访问过的节点，从而理解为什么删除旧版本时能准确算出哪些文件已无人引用"),
          ("sequence-diagram", "VersionFile的跨组件时序",
           "让读者看到VersionFile 里指向父版本与构成文件的字段在几个组件之间往返的顺序，从而理解为什么删除旧版本时能准确算出哪些文件已无人引用"),
         ]),

        ("BloomFilterManager 布隆预检",
         "点查前先用 BloomFilter 判断 key 是否可能存在，不在集合里就直接跳过整段读取",
         [
          ("trace-path", "BloomFilterManager的一次实际轨迹",
           "让读者看到一次真实调用沿BloomFilterManager 生成过滤器与查询时命中的判定点走过的点与跳过的点，从而理解为什么不存在的 key 不会白白读一整段"),
          ("struct-layout", "BloomFilterManager的存储结构排布",
           "让读者看到BloomFilterManager 生成过滤器与查询时命中的判定点的字段顺序与类型宽度，从而理解为什么不存在的 key 不会白白读一整段"),
          ("layer-graph", "BloomFilterManager在各层上的副本",
           "让读者看到同一份BloomFilterManager 生成过滤器与查询时命中的判定点在不同层各存一份的差异，从而理解为什么不存在的 key 不会白白读一整段"),
         ]),

        ("LocalSegmentManager 本地段管理",
         "本地模式下 LocalSegmentManager 把段文件落到本地磁盘并维护其生命周期，不需要对象存储",
         [
          ("sequence-diagram", "LocalSegmentManager的跨组件时序",
           "让读者看到LocalSegmentManager 管理本地段文件的创建与删除路径在几个组件之间往返的顺序，从而理解为什么单机嵌入式模式不需要任何远程存储"),
          ("array-segments", "LocalSegmentManager的分段布局",
           "让读者看到LocalSegmentManager 管理本地段文件的创建与删除路径被切成的连续分段与偏移，从而理解为什么单机嵌入式模式不需要任何远程存储"),
          ("arch-layers", "LocalSegmentManager所在的架构层次",
           "让读者看到LocalSegmentManager 管理本地段文件的创建与删除路径处在系统哪一层、依赖方向朝哪，从而理解为什么单机嵌入式模式不需要任何远程存储"),
         ]),

        ("DistributedHNSWSegmentWriter 分布式写入",
         "分布式模式下 DistributedHNSWSegmentWriter 把向量写成可被多个 worker 分片读取的段",
         [
          ("timeline-gantt", "DistributedHNSWSegmentWriter的时间重叠",
           "让读者看到围绕DistributedHNSWSegmentWriter 写出的段如何被各 worker 分片打开的几条工作线在时间轴上如何重叠，从而理解为什么同一段能被多台机器并行扫描"),
          ("space-scale", "DistributedHNSWSegmentWriter的空间占用对比",
           "让读者看到DistributedHNSWSegmentWriter 写出的段如何被各 worker 分片打开在不同规模下占用的字节或条目比例，从而理解为什么同一段能被多台机器并行扫描"),
          ("cache-hierarchy", "DistributedHNSWSegmentWriter在缓存层级间的搬运",
           "让读者看到DistributedHNSWSegmentWriter 写出的段如何被各 worker 分片打开从内存到对象存储逐级下沉的位置，从而理解为什么同一段能被多台机器并行扫描"),
          ("curve-plot", "DistributedHNSWSegmentWriter随参数变化的取舍",
           "让读者看到DistributedHNSWSegmentWriter 写出的段如何被各 worker 分片打开随参数增大时的两侧指标如何互相让步，从而理解为什么同一段能被多台机器并行扫描"),
         ]),

        ("SegmentUuid 与 Shard 路由",
         "每个 Segment 带 SegmentUuid 并归属某个 Shard，路由层据此决定哪台机器负责哪段数据",
         [
          ("collection-state", "SegmentUuid此刻的集合状态",
           "让读者看到SegmentUuid 在 sysdb 记录与 worker 执行计划之间的传递此刻实际装着哪些元素，从而理解为什么扩容时只需迁移部分 Shard 而不是整库"),
          ("matrix-grid", "SegmentUuid的判定矩阵",
           "让读者看到SegmentUuid 在 sysdb 记录与 worker 执行计划之间的传递的每个条件组合落在真格还是假格，从而理解为什么扩容时只需迁移部分 Shard 而不是整库"),
          ("step-machine", "SegmentUuid的逐步状态变化",
           "让读者看到SegmentUuid 在 sysdb 记录与 worker 执行计划之间的传递每推进一步改了哪个字段，从而理解为什么扩容时只需迁移部分 Shard 而不是整库"),
         ]),

    ]),

    ("D 向量索引 HNSW、SPANN 与量化", [
        ("HnswIndexConfig 参数三件套",
         "建 HNSW 索引时用 HnswIndexConfig 指定 m、ef_construction、ef_search 三个参数决定图密度与搜索宽度",
         [
          ("curve-plot", "HnswIndexConfig随参数变化的取舍",
           "让读者看到HnswIndexConfig 中 m、ef_construction、ef_search、random_seed 四个字段随参数增大时的两侧指标如何互相让步，从而理解为什么同一个集合换组参数就要重建索引"),
          ("graph-relate", "HnswIndexConfig的指向关系",
           "让读者看到HnswIndexConfig 中 m、ef_construction、ef_search、random_seed 四个字段指向谁、被谁持有，从而理解为什么同一个集合换组参数就要重建索引"),
          ("state-diff", "HnswIndexConfig操作前后对比",
           "让读者看到操作前后HnswIndexConfig 中 m、ef_construction、ef_search、random_seed 四个字段逐字节的差异，从而理解为什么同一个集合换组参数就要重建索引"),
         ]),

        ("HnswIndexProvider 构建与加载",
         "HnswIndexProvider 负责按段构建索引并在查询时加载已持久化的图，构建与查询共用同一提供者",
         [
          ("struct-layout", "HnswIndexProvider的存储结构排布",
           "让读者看到hnsw_provider.rs 中从段数据建图再落盘的流程的字段顺序与类型宽度，从而理解为什么小段不必建图而大段必须建"),
          ("tree-ops", "HnswIndexProvider上的遍历过程",
           "让读者看到hnsw_provider.rs 中从段数据建图再落盘的流程沿结构逐层推进时访问过的节点，从而理解为什么小段不必建图而大段必须建"),
          ("flow-chart", "HnswIndexProvider的分叉流程",
           "让读者看到hnsw_provider.rs 中从段数据建图再落盘的流程在哪个条件处分成几条路，从而理解为什么小段不必建图而大段必须建"),
          ("space-scale", "HnswIndexProvider的空间占用对比",
           "让读者看到hnsw_provider.rs 中从段数据建图再落盘的流程在不同规模下占用的字节或条目比例，从而理解为什么小段不必建图而大段必须建"),
         ]),

        ("DEFAULT_MAX_ELEMENTS 小索引直存",
         "元素少于 DEFAULT_MAX_ELEMENTS 时索引不建图、直接线性扫描，省掉建图成本",
         [
          ("array-segments", "DEFAULT_MAX_ELEMENTS的分段布局",
           "让读者看到DEFAULT_MAX_ELEMENTS=100 这个阈值在构建路径上的分叉点被切成的连续分段与偏移，从而理解为什么小集合的查询不走图而走暴力扫描"),
          ("layer-graph", "DEFAULT_MAX_ELEMENTS在各层上的副本",
           "让读者看到同一份DEFAULT_MAX_ELEMENTS=100 这个阈值在构建路径上的分叉点在不同层各存一份的差异，从而理解为什么小集合的查询不走图而走暴力扫描"),
          ("trace-path", "DEFAULT_MAX_ELEMENTS的一次实际轨迹",
           "让读者看到一次真实调用沿DEFAULT_MAX_ELEMENTS=100 这个阈值在构建路径上的分叉点走过的点与跳过的点，从而理解为什么小集合的查询不走图而走暴力扫描"),
         ]),

        ("分布式 HNSW 分片查询合并",
         "向量分布在多个段上时每段各自搜出候选，再按距离合并成全局最近邻",
         [
          ("space-scale", "分布式的空间占用对比",
           "让读者看到每段返回的候选集在合并处按距离截断到 k 的过程在不同规模下占用的字节或条目比例，从而理解为什么分段越多召回越难保证一致"),
          ("arch-layers", "分布式所在的架构层次",
           "让读者看到每段返回的候选集在合并处按距离截断到 k 的过程处在系统哪一层、依赖方向朝哪，从而理解为什么分段越多召回越难保证一致"),
          ("sequence-diagram", "分布式的跨组件时序",
           "让读者看到每段返回的候选集在合并处按距离截断到 k 的过程在几个组件之间往返的顺序，从而理解为什么分段越多召回越难保证一致"),
         ]),

        ("Spann 分区与 PostingList",
         "SPANN 先把向量聚类成分区，每区存一份 PostingList，查询只打开最近的几个区",
         [
          ("matrix-grid", "Spann的判定矩阵",
           "让读者看到spann/types.rs 中分区中心与 PostingList 的对应结构的每个条件组合落在真格还是假格，从而理解为什么亿级向量不用扫全部数据也能找到候选"),
          ("cache-hierarchy", "Spann在缓存层级间的搬运",
           "让读者看到spann/types.rs 中分区中心与 PostingList 的对应结构从内存到对象存储逐级下沉的位置，从而理解为什么亿级向量不用扫全部数据也能找到候选"),
          ("timeline-gantt", "Spann的时间重叠",
           "让读者看到围绕spann/types.rs 中分区中心与 PostingList 的对应结构的几条工作线在时间轴上如何重叠，从而理解为什么亿级向量不用扫全部数据也能找到候选"),
          ("tree-ops", "Spann上的遍历过程",
           "让读者看到spann/types.rs 中分区中心与 PostingList 的对应结构沿结构逐层推进时访问过的节点，从而理解为什么亿级向量不用扫全部数据也能找到候选"),
         ]),

        ("QuantizedSpann 中心搜索与量化",
         "QuantizedSpann 把区内向量单比特量化压缩，查询时先搜中心再在压缩数据上做粗排",
         [
          ("graph-relate", "QuantizedSpann的指向关系",
           "让读者看到quantized_spann 的中心搜索结果如何决定要打开哪些量化簇指向谁、被谁持有，从而理解为什么量化粗排能把打开的簇数量压下去"),
          ("step-machine", "QuantizedSpann的逐步状态变化",
           "让读者看到quantized_spann 的中心搜索结果如何决定要打开哪些量化簇每推进一步改了哪个字段，从而理解为什么量化粗排能把打开的簇数量压下去"),
          ("collection-state", "QuantizedSpann此刻的集合状态",
           "让读者看到quantized_spann 的中心搜索结果如何决定要打开哪些量化簇此刻实际装着哪些元素，从而理解为什么量化粗排能把打开的簇数量压下去"),
          ("layer-graph", "QuantizedSpann在各层上的副本",
           "让读者看到同一份quantized_spann 的中心搜索结果如何决定要打开哪些量化簇在不同层各存一份的差异，从而理解为什么量化粗排能把打开的簇数量压下去"),
         ]),

        ("单比特与多比特量化",
         "长向量被逐比特压成紧凑编码，单比特最省空间、多比特精度更高，存盘与算距离的成本随位数涨",
         [
          ("tree-ops", "单比特与多比特量化上的遍历过程",
           "让读者看到single_bit.rs 与 multi_bit.rs 两种编码的位数与字节数对应沿结构逐层推进时访问过的节点，从而理解为什么量化位数是空间与召回之间最直接的旋钮"),
          ("state-diff", "单比特与多比特量化操作前后对比",
           "让读者看到操作前后single_bit.rs 与 multi_bit.rs 两种编码的位数与字节数对应逐字节的差异，从而理解为什么量化位数是空间与召回之间最直接的旋钮"),
          ("curve-plot", "单比特与多比特量化随参数变化的取舍",
           "让读者看到single_bit.rs 与 multi_bit.rs 两种编码的位数与字节数对应随参数增大时的两侧指标如何互相让步，从而理解为什么量化位数是空间与召回之间最直接的旋钮"),
         ]),

        ("Spann FastWriter 快速建段",
         "大批量导入时 FastWriter 用流水化方式构建 SPANN 段，避免逐条插入的随机写",
         [
          ("layer-graph", "Spann在各层上的副本",
           "让读者看到同一份fast_writer.rs 中批量写入与分区分配的流水线分工在不同层各存一份的差异，从而理解为什么批量导入比逐条 upsert 快一个量级"),
          ("flow-chart", "Spann的分叉流程",
           "让读者看到fast_writer.rs 中批量写入与分区分配的流水线分工在哪个条件处分成几条路，从而理解为什么批量导入比逐条 upsert 快一个量级"),
          ("struct-layout", "Spann的存储结构排布",
           "让读者看到fast_writer.rs 中批量写入与分区分配的流水线分工的字段顺序与类型宽度，从而理解为什么批量导入比逐条 upsert 快一个量级"),
         ]),

        ("SparseIndexWriter 稀疏索引构建",
         "稀疏向量经 SparseIndexWriter 按维度建成倒排，查询只访问查询非零维度涉及的列表",
         [
          ("arch-layers", "SparseIndexWriter所在的架构层次",
           "让读者看到SparseIndexWriter 把每维非零项写进对应列表的路径处在系统哪一层、依赖方向朝哪，从而理解为什么稀疏查询的代价由非零项数决定而不是总维度"),
          ("trace-path", "SparseIndexWriter的一次实际轨迹",
           "让读者看到一次真实调用沿SparseIndexWriter 把每维非零项写进对应列表的路径走过的点与跳过的点，从而理解为什么稀疏查询的代价由非零项数决定而不是总维度"),
          ("array-segments", "SparseIndexWriter的分段布局",
           "让读者看到SparseIndexWriter 把每维非零项写进对应列表的路径被切成的连续分段与偏移，从而理解为什么稀疏查询的代价由非零项数决定而不是总维度"),
         ]),

        ("MaxScore 稀疏打分剪枝",
         "MaxScore 用每维最大贡献预先给文档排上限，把不可能进前 k 的文档整批跳过",
         [
          ("cache-hierarchy", "MaxScore在缓存层级间的搬运",
           "让读者看到maxscore.rs 中上界计算与提前终止的判定条件从内存到对象存储逐级下沉的位置，从而理解为什么打分不必算完所有候选文档"),
          ("sequence-diagram", "MaxScore的跨组件时序",
           "让读者看到maxscore.rs 中上界计算与提前终止的判定条件在几个组件之间往返的顺序，从而理解为什么打分不必算完所有候选文档"),
          ("space-scale", "MaxScore的空间占用对比",
           "让读者看到maxscore.rs 中上界计算与提前终止的判定条件在不同规模下占用的字节或条目比例，从而理解为什么打分不必算完所有候选文档"),
          ("state-diff", "MaxScore操作前后对比",
           "让读者看到操作前后maxscore.rs 中上界计算与提前终止的判定条件逐字节的差异，从而理解为什么打分不必算完所有候选文档"),
         ]),

        ("FullText Bitmap 与 Tokenizer 分词",
         "全文索引用 Tokenizer 把文档切成词元建成 BitmapIndex，查询按词集合做交并运算",
         [
          ("step-machine", "FullText的逐步状态变化",
           "让读者看到tokenizer.rs 切词与 bitmap_index.rs 建位图的对应每推进一步改了哪个字段，从而理解为什么全文检索和向量检索是两套完全不同的索引"),
          ("timeline-gantt", "FullText的时间重叠",
           "让读者看到围绕tokenizer.rs 切词与 bitmap_index.rs 建位图的对应的几条工作线在时间轴上如何重叠，从而理解为什么全文检索和向量检索是两套完全不同的索引"),
          ("matrix-grid", "FullText的判定矩阵",
           "让读者看到tokenizer.rs 切词与 bitmap_index.rs 建位图的对应的每个条件组合落在真格还是假格，从而理解为什么全文检索和向量检索是两套完全不同的索引"),
         ]),

        ("DistanceFunction 距离与 SIMD 分派",
         "欧氏、余弦、内积三种距离由 DistanceFunction 统一，x86 与 ARM 上分别走 AVX 与 NEON 内核",
         [
          ("state-diff", "DistanceFunction操作前后对比",
           "让读者看到操作前后distance/types.rs 中 DistanceFunction 枚举到各 SIMD 实现的分派逐字节的差异，从而理解为什么同一套打分代码在不同 CPU 上结果一致而速度不同"),
          ("collection-state", "DistanceFunction此刻的集合状态",
           "让读者看到distance/types.rs 中 DistanceFunction 枚举到各 SIMD 实现的分派此刻实际装着哪些元素，从而理解为什么同一套打分代码在不同 CPU 上结果一致而速度不同"),
          ("graph-relate", "DistanceFunction的指向关系",
           "让读者看到distance/types.rs 中 DistanceFunction 枚举到各 SIMD 实现的分派指向谁、被谁持有，从而理解为什么同一套打分代码在不同 CPU 上结果一致而速度不同"),
         ]),

    ]),

    ("E 查询执行编排", [
        ("KnnOrchestrator 多查询并行分支",
         "一次 query 传多个向量时 KnnOrchestrator 给每个向量开一条独立分支并行搜索再汇合",
         [
          ("flow-chart", "KnnOrchestrator的分叉流程",
           "让读者看到knn.rs 里 FilterOrchestrator 之后按向量数分叉的分支数在哪个条件处分成几条路，从而理解为什么批量查询的总延迟接近单条查询"),
          ("curve-plot", "KnnOrchestrator随参数变化的取舍",
           "让读者看到knn.rs 里 FilterOrchestrator 之后按向量数分叉的分支数随参数增大时的两侧指标如何互相让步，从而理解为什么批量查询的总延迟接近单条查询"),
          ("tree-ops", "KnnOrchestrator上的遍历过程",
           "让读者看到knn.rs 里 FilterOrchestrator 之后按向量数分叉的分支数沿结构逐层推进时访问过的节点，从而理解为什么批量查询的总延迟接近单条查询"),
          ("sequence-diagram", "KnnOrchestrator的跨组件时序",
           "让读者看到knn.rs 里 FilterOrchestrator 之后按向量数分叉的分支数在几个组件之间往返的顺序，从而理解为什么批量查询的总延迟接近单条查询"),
         ]),

        ("FilterOrchestrator 过滤先行",
         "带 where 条件的查询先用 FilterOrchestrator 算出满足条件的记录集，向量搜索只在子集里进行",
         [
          ("trace-path", "FilterOrchestrator的一次实际轨迹",
           "让读者看到一次真实调用沿filter.rs 算出的合格记录集合如何传给每个 Knn 分支走过的点与跳过的点，从而理解为什么先过滤能避免搜到再丢弃的浪费"),
          ("struct-layout", "FilterOrchestrator的存储结构排布",
           "让读者看到filter.rs 算出的合格记录集合如何传给每个 Knn 分支的字段顺序与类型宽度，从而理解为什么先过滤能避免搜到再丢弃的浪费"),
          ("layer-graph", "FilterOrchestrator在各层上的副本",
           "让读者看到同一份filter.rs 算出的合格记录集合如何传给每个 Knn 分支在不同层各存一份的差异，从而理解为什么先过滤能避免搜到再丢弃的浪费"),
          ("timeline-gantt", "FilterOrchestrator的时间重叠",
           "让读者看到围绕filter.rs 算出的合格记录集合如何传给每个 Knn 分支的几条工作线在时间轴上如何重叠，从而理解为什么先过滤能避免搜到再丢弃的浪费"),
         ]),

        ("KnnHnsw、KnnLog、KnnMerge 三路合并",
         "段内向量、日志里未合拢的向量各搜一路候选，由 KnnMerge 按距离合并截断",
         [
          ("sequence-diagram", "KnnHnsw、KnnLog、KnnMerge的跨组件时序",
           "让读者看到knn_merge.rs 合并三路候选并截到 k 的比较过程在几个组件之间往返的顺序，从而理解为什么刚写入未合拢的数据也能立刻被查到"),
          ("array-segments", "KnnHnsw、KnnLog、KnnMerge的分段布局",
           "让读者看到knn_merge.rs 合并三路候选并截到 k 的比较过程被切成的连续分段与偏移，从而理解为什么刚写入未合拢的数据也能立刻被查到"),
          ("arch-layers", "KnnHnsw、KnnLog、KnnMerge所在的架构层次",
           "让读者看到knn_merge.rs 合并三路候选并截到 k 的比较过程处在系统哪一层、依赖方向朝哪，从而理解为什么刚写入未合拢的数据也能立刻被查到"),
         ]),

        ("LogFetchOrchestrator 日志拉取补齐",
         "查询前先按位点把没合拢的日志拉齐，保证结果包含最新写入而不是只含旧段数据",
         [
          ("timeline-gantt", "LogFetchOrchestrator的时间重叠",
           "让读者看到围绕log_fetch_orchestrator.rs 按 collection 位点批量拉日志的范围计算的几条工作线在时间轴上如何重叠，从而理解为什么查询的时效性靠拉日志的进度而非段更新"),
          ("space-scale", "LogFetchOrchestrator的空间占用对比",
           "让读者看到log_fetch_orchestrator.rs 按 collection 位点批量拉日志的范围计算在不同规模下占用的字节或条目比例，从而理解为什么查询的时效性靠拉日志的进度而非段更新"),
          ("cache-hierarchy", "LogFetchOrchestrator在缓存层级间的搬运",
           "让读者看到log_fetch_orchestrator.rs 按 collection 位点批量拉日志的范围计算从内存到对象存储逐级下沉的位置，从而理解为什么查询的时效性靠拉日志的进度而非段更新"),
          ("curve-plot", "LogFetchOrchestrator随参数变化的取舍",
           "让读者看到log_fetch_orchestrator.rs 按 collection 位点批量拉日志的范围计算随参数增大时的两侧指标如何互相让步，从而理解为什么查询的时效性靠拉日志的进度而非段更新"),
         ]),

        ("Rank 与 RankedGroupBy 排序分组",
         "多路结果与分组查询先由 Rank 按分数排序、再由 RankedGroupBy 按分组各取前列",
         [
          ("collection-state", "Rank此刻的集合状态",
           "让读者看到rank.rs 的排序键与 ranked_group_by.rs 的分组截断点此刻实际装着哪些元素，从而理解为什么分组查询每组条数可以不一致"),
          ("matrix-grid", "Rank的判定矩阵",
           "让读者看到rank.rs 的排序键与 ranked_group_by.rs 的分组截断点的每个条件组合落在真格还是假格，从而理解为什么分组查询每组条数可以不一致"),
          ("step-machine", "Rank的逐步状态变化",
           "让读者看到rank.rs 的排序键与 ranked_group_by.rs 的分组截断点每推进一步改了哪个字段，从而理解为什么分组查询每组条数可以不一致"),
         ]),

        ("IDF 加权全文打分",
         "全文查询结果按词频 IDF 加权重新排序，高频无区分度的词贡献被压低",
         [
          ("curve-plot", "IDF随参数变化的取舍",
           "让读者看到idf.rs 中 IDF 权重如何乘进每个词元的得分随参数增大时的两侧指标如何互相让步，从而理解为什么常见词扎堆的文档不会排到最前"),
          ("graph-relate", "IDF的指向关系",
           "让读者看到idf.rs 中 IDF 权重如何乘进每个词元的得分指向谁、被谁持有，从而理解为什么常见词扎堆的文档不会排到最前"),
          ("state-diff", "IDF操作前后对比",
           "让读者看到操作前后idf.rs 中 IDF 权重如何乘进每个词元的得分逐字节的差异，从而理解为什么常见词扎堆的文档不会排到最前"),
         ]),

        ("CountRecords 计数执行",
         "计数查询直接数满足条件的记录，CountOrchestrator 绕开向量搜索整条链",
         [
          ("struct-layout", "CountRecords的存储结构排布",
           "让读者看到count_records.rs 遍历时只数元数据不碰向量的路径的字段顺序与类型宽度，从而理解为什么计数比取数据便宜得多"),
          ("tree-ops", "CountRecords上的遍历过程",
           "让读者看到count_records.rs 遍历时只数元数据不碰向量的路径沿结构逐层推进时访问过的节点，从而理解为什么计数比取数据便宜得多"),
          ("flow-chart", "CountRecords的分叉流程",
           "让读者看到count_records.rs 遍历时只数元数据不碰向量的路径在哪个条件处分成几条路，从而理解为什么计数比取数据便宜得多"),
         ]),

        ("GetOrchestrator 点查与投影",
         "按 id 的点查走 GetOrchestrator 并按请求的字段投影返回，缺失字段返回空而不是整条",
         [
          ("array-segments", "GetOrchestrator的分段布局",
           "让读者看到get.rs 与 projection.rs 中投影字段的选择点被切成的连续分段与偏移，从而理解为什么点查不必读整个记录段"),
          ("layer-graph", "GetOrchestrator在各层上的副本",
           "让读者看到同一份get.rs 与 projection.rs 中投影字段的选择点在不同层各存一份的差异，从而理解为什么点查不必读整个记录段"),
          ("trace-path", "GetOrchestrator的一次实际轨迹",
           "让读者看到一次真实调用沿get.rs 与 projection.rs 中投影字段的选择点走过的点与跳过的点，从而理解为什么点查不必读整个记录段"),
         ]),

        ("PrefetchSegment 段预取",
         "查询开始前按执行计划把即将读的段预取到本地，避免搜索中途等远程拉取",
         [
          ("space-scale", "PrefetchSegment的空间占用对比",
           "让读者看到prefetch_segment.rs 按计划批量拉段的清单构成在不同规模下占用的字节或条目比例，从而理解为什么预取能把读延迟从关键路径上挪走"),
          ("arch-layers", "PrefetchSegment所在的架构层次",
           "让读者看到prefetch_segment.rs 按计划批量拉段的清单构成处在系统哪一层、依赖方向朝哪，从而理解为什么预取能把读延迟从关键路径上挪走"),
          ("sequence-diagram", "PrefetchSegment的跨组件时序",
           "让读者看到prefetch_segment.rs 按计划批量拉段的清单构成在几个组件之间往返的顺序，从而理解为什么预取能把读延迟从关键路径上挪走"),
         ]),

        ("FetchLog 与 MaterializeLogs 物化",
         "FetchLog 取回原始日志记录，MaterializeLogs 把它变成可查询的段内记录形态",
         [
          ("matrix-grid", "FetchLog的判定矩阵",
           "让读者看到fetch_log.rs 与 materialize_logs.rs 两步之间的数据形态变化的每个条件组合落在真格还是假格，从而理解为什么日志记录不能直接拿去做向量搜索"),
          ("cache-hierarchy", "FetchLog在缓存层级间的搬运",
           "让读者看到fetch_log.rs 与 materialize_logs.rs 两步之间的数据形态变化从内存到对象存储逐级下沉的位置，从而理解为什么日志记录不能直接拿去做向量搜索"),
          ("timeline-gantt", "FetchLog的时间重叠",
           "让读者看到围绕fetch_log.rs 与 materialize_logs.rs 两步之间的数据形态变化的几条工作线在时间轴上如何重叠，从而理解为什么日志记录不能直接拿去做向量搜索"),
         ]),

        ("ApplyLogsOrchestrator 应用日志到段",
         "合拢时 ApplyLogsOrchestrator 把日志逐条应用到段写出新段，旧段保留供回滚",
         [
          ("graph-relate", "ApplyLogsOrchestrator的指向关系",
           "让读者看到apply_logs_orchestrator.rs 按位点顺序应用日志的推进指向谁、被谁持有，从而理解为什么合拢中途失败不会损坏正在被读的旧段"),
          ("step-machine", "ApplyLogsOrchestrator的逐步状态变化",
           "让读者看到apply_logs_orchestrator.rs 按位点顺序应用日志的推进每推进一步改了哪个字段，从而理解为什么合拢中途失败不会损坏正在被读的旧段"),
          ("collection-state", "ApplyLogsOrchestrator此刻的集合状态",
           "让读者看到apply_logs_orchestrator.rs 按位点顺序应用日志的推进此刻实际装着哪些元素，从而理解为什么合拢中途失败不会损坏正在被读的旧段"),
          ("layer-graph", "ApplyLogsOrchestrator在各层上的副本",
           "让读者看到同一份apply_logs_orchestrator.rs 按位点顺序应用日志的推进在不同层各存一份的差异，从而理解为什么合拢中途失败不会损坏正在被读的旧段"),
         ]),

    ]),

    ("F 集合、目录与文档模型", [
        ("Tenant、Database、Collection 三级命名",
         "用户数据按租户、数据库、集合三层组织，SysDb 的表结构正是这三层的映射",
         [
          ("tree-ops", "Tenant、Database、Collection上的遍历过程",
           "让读者看到sysdb.rs 中三层表的建表与层级字段沿结构逐层推进时访问过的节点，从而理解为什么删除数据库要连带处理它下面所有集合"),
          ("state-diff", "Tenant、Database、Collection操作前后对比",
           "让读者看到操作前后sysdb.rs 中三层表的建表与层级字段逐字节的差异，从而理解为什么删除数据库要连带处理它下面所有集合"),
          ("curve-plot", "Tenant、Database、Collection随参数变化的取舍",
           "让读者看到sysdb.rs 中三层表的建表与层级字段随参数增大时的两侧指标如何互相让步，从而理解为什么删除数据库要连带处理它下面所有集合"),
         ]),

        ("CollectionUuid 与 SegmentUuid 身份",
         "集合与段都用 Uuid 标识，名字改了身份不变，引用靠 Uuid 而不是名字",
         [
          ("layer-graph", "CollectionUuid在各层上的副本",
           "让读者看到同一份CollectionUuid 与 SegmentUuid 在 sysdb 与段文件间的传递在不同层各存一份的差异，从而理解为什么集合改名不影响已有段的引用"),
          ("flow-chart", "CollectionUuid的分叉流程",
           "让读者看到CollectionUuid 与 SegmentUuid 在 sysdb 与段文件间的传递在哪个条件处分成几条路，从而理解为什么集合改名不影响已有段的引用"),
          ("struct-layout", "CollectionUuid的存储结构排布",
           "让读者看到CollectionUuid 与 SegmentUuid 在 sysdb 与段文件间的传递的字段顺序与类型宽度，从而理解为什么集合改名不影响已有段的引用"),
         ]),

        ("Schema 与 CollectionConfiguration",
         "集合创建时定 Schema 说明字段类型、CollectionConfiguration 定索引与距离配置，两者都存进目录",
         [
          ("arch-layers", "Schema所在的架构层次",
           "让读者看到Schema 与 CollectionConfiguration 在创建集合时被写入 SysDb 的位置处在系统哪一层、依赖方向朝哪，从而理解为什么查询时能知道哪种距离该用哪套配置"),
          ("trace-path", "Schema的一次实际轨迹",
           "让读者看到一次真实调用沿Schema 与 CollectionConfiguration 在创建集合时被写入 SysDb 的位置走过的点与跳过的点，从而理解为什么查询时能知道哪种距离该用哪套配置"),
          ("array-segments", "Schema的分段布局",
           "让读者看到Schema 与 CollectionConfiguration 在创建集合时被写入 SysDb 的位置被切成的连续分段与偏移，从而理解为什么查询时能知道哪种距离该用哪套配置"),
         ]),

        ("MetadataValue 元数据值类型",
         "元数据值只有字符串、数字、布尔等几种 MetadataValue，过滤条件按类型比较",
         [
          ("cache-hierarchy", "MetadataValue在缓存层级间的搬运",
           "让读者看到MetadataValue 枚举的变体与过滤比较的对应从内存到对象存储逐级下沉的位置，从而理解为什么把数字写成字符串会导致过滤查不到"),
          ("sequence-diagram", "MetadataValue的跨组件时序",
           "让读者看到MetadataValue 枚举的变体与过滤比较的对应在几个组件之间往返的顺序，从而理解为什么把数字写成字符串会导致过滤查不到"),
          ("space-scale", "MetadataValue的空间占用对比",
           "让读者看到MetadataValue 枚举的变体与过滤比较的对应在不同规模下占用的字节或条目比例，从而理解为什么把数字写成字符串会导致过滤查不到"),
         ]),

        ("DataRecord 文档记录模型",
         "一条 DataRecord 装着 id、向量、文档与元数据的全部字段，是段落盘的基本单位",
         [
          ("step-machine", "DataRecord的逐步状态变化",
           "让读者看到DataRecord 的字段划分与落盘时的分段落点每推进一步改了哪个字段，从而理解为什么一条记录的各部分会落进不同的段"),
          ("timeline-gantt", "DataRecord的时间重叠",
           "让读者看到围绕DataRecord 的字段划分与落盘时的分段落点的几条工作线在时间轴上如何重叠，从而理解为什么一条记录的各部分会落进不同的段"),
          ("matrix-grid", "DataRecord的判定矩阵",
           "让读者看到DataRecord 的字段划分与落盘时的分段落点的每个条件组合落在真格还是假格，从而理解为什么一条记录的各部分会落进不同的段"),
         ]),

        ("OperationRecord 操作语义",
         "LogRecord 里包着 OperationRecord，区分新增、更新、删除操作，消费方据此决定动作",
         [
          ("state-diff", "OperationRecord操作前后对比",
           "让读者看到操作前后OperationRecord 的操作变体与段应用时的分支逐字节的差异，从而理解为什么删除一条记录不需要先读出它原来的向量"),
          ("collection-state", "OperationRecord此刻的集合状态",
           "让读者看到OperationRecord 的操作变体与段应用时的分支此刻实际装着哪些元素，从而理解为什么删除一条记录不需要先读出它原来的向量"),
          ("graph-relate", "OperationRecord的指向关系",
           "让读者看到OperationRecord 的操作变体与段应用时的分支指向谁、被谁持有，从而理解为什么删除一条记录不需要先读出它原来的向量"),
         ]),

        ("SqliteSysDb 本地目录存储",
         "单机版用 SqliteSysDb 把租户、数据库、集合与段表存在本地 SQLite 里，迁移脚本管着表演进",
         [
          ("flow-chart", "SqliteSysDb的分叉流程",
           "让读者看到sqlite.rs 的表结构与 migrations/ 下 sysdb 的迁移步数在哪个条件处分成几条路，从而理解为什么本地版的目录不需要起一个独立服务"),
          ("curve-plot", "SqliteSysDb随参数变化的取舍",
           "让读者看到sqlite.rs 的表结构与 migrations/ 下 sysdb 的迁移步数随参数增大时的两侧指标如何互相让步，从而理解为什么本地版的目录不需要起一个独立服务"),
          ("tree-ops", "SqliteSysDb上的遍历过程",
           "让读者看到sqlite.rs 的表结构与 migrations/ 下 sysdb 的迁移步数沿结构逐层推进时访问过的节点，从而理解为什么本地版的目录不需要起一个独立服务"),
          ("sequence-diagram", "SqliteSysDb的跨组件时序",
           "让读者看到sqlite.rs 的表结构与 migrations/ 下 sysdb 的迁移步数在几个组件之间往返的顺序，从而理解为什么本地版的目录不需要起一个独立服务"),
         ]),

        ("Shard 分片与 CollectionAndSegments",
         "一个集合的数据散在多个 Shard 上，CollectionAndSegmentsWithTtl 记录当前该查哪些段",
         [
          ("trace-path", "Shard的一次实际轨迹",
           "让读者看到一次真实调用沿集合到多个 Shard 上段清单的组装点走过的点与跳过的点，从而理解为什么查一个集合要先问目录却不能只问一个段"),
          ("struct-layout", "Shard的存储结构排布",
           "让读者看到集合到多个 Shard 上段清单的组装点的字段顺序与类型宽度，从而理解为什么查一个集合要先问目录却不能只问一个段"),
          ("layer-graph", "Shard在各层上的副本",
           "让读者看到同一份集合到多个 Shard 上段清单的组装点在不同层各存一份的差异，从而理解为什么查一个集合要先问目录却不能只问一个段"),
          ("timeline-gantt", "Shard的时间重叠",
           "让读者看到围绕集合到多个 Shard 上段清单的组装点的几条工作线在时间轴上如何重叠，从而理解为什么查一个集合要先问目录却不能只问一个段"),
         ]),

        ("ConditionalTransaction 条件事务",
         "ConditionalTransaction 把一组读写打包成事务，条件不满足整批回滚，Python 与 Rust 两端都有实现",
         [
          ("sequence-diagram", "ConditionalTransaction的跨组件时序",
           "让读者看到conditional_transaction.rs 中事务步骤的预读与提交分界在几个组件之间往返的顺序，从而理解为什么先读后写的逻辑能靠事务保证一致"),
          ("array-segments", "ConditionalTransaction的分段布局",
           "让读者看到conditional_transaction.rs 中事务步骤的预读与提交分界被切成的连续分段与偏移，从而理解为什么先读后写的逻辑能靠事务保证一致"),
          ("arch-layers", "ConditionalTransaction所在的架构层次",
           "让读者看到conditional_transaction.rs 中事务步骤的预读与提交分界处在系统哪一层、依赖方向朝哪，从而理解为什么先读后写的逻辑能靠事务保证一致"),
          ("collection-state", "ConditionalTransaction此刻的集合状态",
           "让读者看到conditional_transaction.rs 中事务步骤的预读与提交分界此刻实际装着哪些元素，从而理解为什么先读后写的逻辑能靠事务保证一致"),
         ]),

        ("Fork 与版本谱系 lineage",
         "ForkCollection 后新旧集合共享 lineage 向上的版本文件，删除判定要沿谱系判断引用",
         [
          ("timeline-gantt", "Fork的时间重叠",
           "让读者看到围绕version_file.rs 记录的父版本指针如何串起谱系的几条工作线在时间轴上如何重叠，从而理解为什么共享数据的集合删一个不会删掉另一个的数据"),
          ("space-scale", "Fork的空间占用对比",
           "让读者看到version_file.rs 记录的父版本指针如何串起谱系在不同规模下占用的字节或条目比例，从而理解为什么共享数据的集合删一个不会删掉另一个的数据"),
          ("cache-hierarchy", "Fork在缓存层级间的搬运",
           "让读者看到version_file.rs 记录的父版本指针如何串起谱系从内存到对象存储逐级下沉的位置，从而理解为什么共享数据的集合删一个不会删掉另一个的数据"),
         ]),

        ("IndexStatus 索引状态反馈",
         "IndexStatusResponse 告诉调用方索引建到哪一步了，未建完时查询走扫描兜底",
         [
          ("collection-state", "IndexStatus此刻的集合状态",
           "让读者看到索引状态在前端到 worker 的查询路径上被读取的位置此刻实际装着哪些元素，从而理解为什么刚建的集合立刻查询也能返回结果"),
          ("matrix-grid", "IndexStatus的判定矩阵",
           "让读者看到索引状态在前端到 worker 的查询路径上被读取的位置的每个条件组合落在真格还是假格，从而理解为什么刚建的集合立刻查询也能返回结果"),
          ("step-machine", "IndexStatus的逐步状态变化",
           "让读者看到索引状态在前端到 worker 的查询路径上被读取的位置每推进一步改了哪个字段，从而理解为什么刚建的集合立刻查询也能返回结果"),
         ]),

    ]),

    ("G Python 客户端与 EmbeddingFunction", [
        ("PersistentClient 本地嵌入式客户端",
         "PersistentClient 把服务端进程拉起在本机进程里，本地调试不用另外起服务",
         [
          ("curve-plot", "PersistentClient随参数变化的取舍",
           "让读者看到client.py 中 PersistentClient 的构造与本地系统启动点随参数增大时的两侧指标如何互相让步，从而理解为什么本地与远程两种模式共用同一套 Collection 接口"),
          ("graph-relate", "PersistentClient的指向关系",
           "让读者看到client.py 中 PersistentClient 的构造与本地系统启动点指向谁、被谁持有，从而理解为什么本地与远程两种模式共用同一套 Collection 接口"),
          ("state-diff", "PersistentClient操作前后对比",
           "让读者看到操作前后client.py 中 PersistentClient 的构造与本地系统启动点逐字节的差异，从而理解为什么本地与远程两种模式共用同一套 Collection 接口"),
          ("array-segments", "PersistentClient的分段布局",
           "让读者看到client.py 中 PersistentClient 的构造与本地系统启动点被切成的连续分段与偏移，从而理解为什么本地与远程两种模式共用同一套 Collection 接口"),
         ]),

        ("HttpClient 远程客户端",
         "HttpClient 把 Collection 的每个方法翻译成 HTTP 请求发给 FastAPI 服务端，网络细节不外泄",
         [
          ("struct-layout", "HttpClient的存储结构排布",
           "让读者看到base_http_client.py 与 client.py 之间请求构造的分工的字段顺序与类型宽度，从而理解为什么换服务端实现时客户端代码一行不用改"),
          ("tree-ops", "HttpClient上的遍历过程",
           "让读者看到base_http_client.py 与 client.py 之间请求构造的分工沿结构逐层推进时访问过的节点，从而理解为什么换服务端实现时客户端代码一行不用改"),
          ("flow-chart", "HttpClient的分叉流程",
           "让读者看到base_http_client.py 与 client.py 之间请求构造的分工在哪个条件处分成几条路，从而理解为什么换服务端实现时客户端代码一行不用改"),
         ]),

        ("AsyncClient 异步客户端",
         "AsyncClient 用 asyncio 提供整套异步接口，批量并发查询时省去线程开销",
         [
          ("array-segments", "AsyncClient的分段布局",
           "让读者看到async_client.py 中异步方法的等待点与结果汇合点被切成的连续分段与偏移，从而理解为什么异步版适合一次发很多条查询的场景"),
          ("layer-graph", "AsyncClient在各层上的副本",
           "让读者看到同一份async_client.py 中异步方法的等待点与结果汇合点在不同层各存一份的差异，从而理解为什么异步版适合一次发很多条查询的场景"),
          ("trace-path", "AsyncClient的一次实际轨迹",
           "让读者看到一次真实调用沿async_client.py 中异步方法的等待点与结果汇合点走过的点与跳过的点，从而理解为什么异步版适合一次发很多条查询的场景"),
         ]),

        ("Collection 同步集合 API",
         "Collection.add、upsert、query、get、delete 构成用户真正用的同步接口，参数在 CollectionCommon 里校验",
         [
          ("space-scale", "Collection的空间占用对比",
           "让读者看到Collection.py 五个方法的参数校验在 CollectionCommon 里的落点在不同规模下占用的字节或条目比例，从而理解为什么非法参数在发请求前就被拦下"),
          ("arch-layers", "Collection所在的架构层次",
           "让读者看到Collection.py 五个方法的参数校验在 CollectionCommon 里的落点处在系统哪一层、依赖方向朝哪，从而理解为什么非法参数在发请求前就被拦下"),
          ("sequence-diagram", "Collection的跨组件时序",
           "让读者看到Collection.py 五个方法的参数校验在 CollectionCommon 里的落点在几个组件之间往返的顺序，从而理解为什么非法参数在发请求前就被拦下"),
         ]),

        ("AsyncCollection 异步集合 API",
         "AsyncCollection 把同步接口全部异步化，与同步版共用校验与序列化逻辑只换执行方式",
         [
          ("matrix-grid", "AsyncCollection的判定矩阵",
           "让读者看到AsyncCollection.py 每个方法与同步版对应的异步点的每个条件组合落在真格还是假格，从而理解为什么同一套业务代码只换客户端类就能异步化"),
          ("cache-hierarchy", "AsyncCollection在缓存层级间的搬运",
           "让读者看到AsyncCollection.py 每个方法与同步版对应的异步点从内存到对象存储逐级下沉的位置，从而理解为什么同一套业务代码只换客户端类就能异步化"),
          ("timeline-gantt", "AsyncCollection的时间重叠",
           "让读者看到围绕AsyncCollection.py 每个方法与同步版对应的异步点的几条工作线在时间轴上如何重叠，从而理解为什么同一套业务代码只换客户端类就能异步化"),
         ]),

        ("EmbeddingFunction 抽象接口",
         "EmbeddingFunction 定义文本到向量的统一接口，用户自定义函数与内置函数走同一调用约定",
         [
          ("graph-relate", "EmbeddingFunction的指向关系",
           "让读者看到embedding_functions/__init__.py 里 EmbeddingFunction 基类的方法签名指向谁、被谁持有，从而理解为什么换模型时业务代码不用改"),
          ("step-machine", "EmbeddingFunction的逐步状态变化",
           "让读者看到embedding_functions/__init__.py 里 EmbeddingFunction 基类的方法签名每推进一步改了哪个字段，从而理解为什么换模型时业务代码不用改"),
          ("collection-state", "EmbeddingFunction此刻的集合状态",
           "让读者看到embedding_functions/__init__.py 里 EmbeddingFunction 基类的方法签名此刻实际装着哪些元素，从而理解为什么换模型时业务代码不用改"),
          ("layer-graph", "EmbeddingFunction在各层上的副本",
           "让读者看到同一份embedding_functions/__init__.py 里 EmbeddingFunction 基类的方法签名在不同层各存一份的差异，从而理解为什么换模型时业务代码不用改"),
         ]),

        ("DefaultEmbeddingFunction 默认模型",
         "默认用 ONNX 的 MiniLM 模型把文本编码成向量，离线可用不依赖外部服务",
         [
          ("tree-ops", "DefaultEmbeddingFunction上的遍历过程",
           "让读者看到onnx_mini_lm_l6_v2.py 的模型加载与推理调用点沿结构逐层推进时访问过的节点，从而理解为什么第一次调用要等模型下载完才有结果"),
          ("state-diff", "DefaultEmbeddingFunction操作前后对比",
           "让读者看到操作前后onnx_mini_lm_l6_v2.py 的模型加载与推理调用点逐字节的差异，从而理解为什么第一次调用要等模型下载完才有结果"),
          ("curve-plot", "DefaultEmbeddingFunction随参数变化的取舍",
           "让读者看到onnx_mini_lm_l6_v2.py 的模型加载与推理调用点随参数增大时的两侧指标如何互相让步，从而理解为什么第一次调用要等模型下载完才有结果"),
         ]),

        ("外部模型 EmbeddingFunction 家族",
         "OpenAI、Cohere、Jina 等厂商函数各自封装其 API 并统一成 EmbeddingFunction 接口输出向量",
         [
          ("layer-graph", "外部模型在各层上的副本",
           "让读者看到同一份各厂商 embedding function 文件里请求构造与向量解析的共同形状在不同层各存一份的差异，从而理解为什么接入新厂商只要新写一个函数类"),
          ("flow-chart", "外部模型的分叉流程",
           "让读者看到各厂商 embedding function 文件里请求构造与向量解析的共同形状在哪个条件处分成几条路，从而理解为什么接入新厂商只要新写一个函数类"),
          ("struct-layout", "外部模型的存储结构排布",
           "让读者看到各厂商 embedding function 文件里请求构造与向量解析的共同形状的字段顺序与类型宽度，从而理解为什么接入新厂商只要新写一个函数类"),
         ]),

        ("BM25 EmbeddingFunction 稀疏嵌入",
         "BM25 函数把文本变成稀疏向量走稀疏索引，适合关键词型检索而非语义检索",
         [
          ("arch-layers", "BM25所在的架构层次",
           "让读者看到bm25_embedding_function.py 的分词与词频编码路径处在系统哪一层、依赖方向朝哪，从而理解为什么 BM25 结果适合灌进 SparseIndexWriter 建的索引"),
          ("trace-path", "BM25的一次实际轨迹",
           "让读者看到一次真实调用沿bm25_embedding_function.py 的分词与词频编码路径走过的点与跳过的点，从而理解为什么 BM25 结果适合灌进 SparseIndexWriter 建的索引"),
          ("array-segments", "BM25的分段布局",
           "让读者看到bm25_embedding_function.py 的分词与词频编码路径被切成的连续分段与偏移，从而理解为什么 BM25 结果适合灌进 SparseIndexWriter 建的索引"),
         ]),

        ("Rust 绑定客户端",
         "chromadb 的 Rust 绑定把 Python 对象映射到 Rust 的 Collection，本地模式直接调 Rust 内核",
         [
          ("cache-hierarchy", "Rust在缓存层级间的搬运",
           "让读者看到api/rust.py 里 Python 集合方法到 Rust 方法的映射表从内存到对象存储逐级下沉的位置，从而理解为什么本地模式比走 HTTP 快一截"),
          ("sequence-diagram", "Rust的跨组件时序",
           "让读者看到api/rust.py 里 Python 集合方法到 Rust 方法的映射表在几个组件之间往返的顺序，从而理解为什么本地模式比走 HTTP 快一截"),
          ("space-scale", "Rust的空间占用对比",
           "让读者看到api/rust.py 里 Python 集合方法到 Rust 方法的映射表在不同规模下占用的字节或条目比例，从而理解为什么本地模式比走 HTTP 快一截"),
         ]),

        ("Rust chroma 客户端库",
         "rust/chroma 的 Collection 与 HttpClient 是 Rust 侧用户直接使用的客户端，含 bm25 与 ollama 等 embed 实现",
         [
          ("step-machine", "Rust的逐步状态变化",
           "让读者看到rust/chroma/src/collection.rs 里 add、query 等方法对服务端的调用每推进一步改了哪个字段，从而理解为什么 Rust 程序不需要绕 Python 层就能用 Chroma"),
          ("timeline-gantt", "Rust的时间重叠",
           "让读者看到围绕rust/chroma/src/collection.rs 里 add、query 等方法对服务端的调用的几条工作线在时间轴上如何重叠，从而理解为什么 Rust 程序不需要绕 Python 层就能用 Chroma"),
          ("matrix-grid", "Rust的判定矩阵",
           "让读者看到rust/chroma/src/collection.rs 里 add、query 等方法对服务端的调用的每个条件组合落在真格还是假格，从而理解为什么 Rust 程序不需要绕 Python 层就能用 Chroma"),
         ]),

    ]),

    ("H 合拢调度、GC 与存储底座", [
        ("Compaction Scheduler 调度策略",
         "Compaction 调度决定哪些集合先合拢、一次合多大规模，SchedulerTask 与策略两层配合排队",
         [
          ("state-diff", "Compaction操作前后对比",
           "让读者看到操作前后scheduler.rs 的任务队列与 scheduler_policy.rs 的挑选规则逐字节的差异，从而理解为什么多个集合同时变更时不会互相饿死"),
          ("collection-state", "Compaction此刻的集合状态",
           "让读者看到scheduler.rs 的任务队列与 scheduler_policy.rs 的挑选规则此刻实际装着哪些元素，从而理解为什么多个集合同时变更时不会互相饿死"),
          ("graph-relate", "Compaction的指向关系",
           "让读者看到scheduler.rs 的任务队列与 scheduler_policy.rs 的挑选规则指向谁、被谁持有，从而理解为什么多个集合同时变更时不会互相饿死"),
          ("trace-path", "Compaction的一次实际轨迹",
           "让读者看到一次真实调用沿scheduler.rs 的任务队列与 scheduler_policy.rs 的挑选规则走过的点与跳过的点，从而理解为什么多个集合同时变更时不会互相饿死"),
         ]),

        ("CompactOrchestrator 段合并执行",
         "CompactOrchestrator 读旧段加新日志、写出新段再更新目录，5296 行的单文件管着全流程",
         [
          ("flow-chart", "CompactOrchestrator的分叉流程",
           "让读者看到compact.rs 中旧段读取、新段写出、目录切换的三段推进在哪个条件处分成几条路，从而理解为什么合拢期间查询读到的始终是完整版本"),
          ("curve-plot", "CompactOrchestrator随参数变化的取舍",
           "让读者看到compact.rs 中旧段读取、新段写出、目录切换的三段推进随参数增大时的两侧指标如何互相让步，从而理解为什么合拢期间查询读到的始终是完整版本"),
          ("tree-ops", "CompactOrchestrator上的遍历过程",
           "让读者看到compact.rs 中旧段读取、新段写出、目录切换的三段推进沿结构逐层推进时访问过的节点，从而理解为什么合拢期间查询读到的始终是完整版本"),
          ("sequence-diagram", "CompactOrchestrator的跨组件时序",
           "让读者看到compact.rs 中旧段读取、新段写出、目录切换的三段推进在几个组件之间往返的顺序，从而理解为什么合拢期间查询读到的始终是完整版本"),
         ]),

        ("LocalCompactionManager 本地合拢",
         "本地模式的 LocalCompactionManager 在进程内定期合拢小段，不需要 compactor 服务进程",
         [
          ("trace-path", "LocalCompactionManager的一次实际轨迹",
           "让读者看到一次真实调用沿local_compaction_manager.rs 的合拢触发条件与执行点走过的点与跳过的点，从而理解为什么本地小段不会无限堆积"),
          ("struct-layout", "LocalCompactionManager的存储结构排布",
           "让读者看到local_compaction_manager.rs 的合拢触发条件与执行点的字段顺序与类型宽度，从而理解为什么本地小段不会无限堆积"),
          ("layer-graph", "LocalCompactionManager在各层上的副本",
           "让读者看到同一份local_compaction_manager.rs 的合拢触发条件与执行点在不同层各存一份的差异，从而理解为什么本地小段不会无限堆积"),
         ]),

        ("GarbageCollectorOrchestrator 版本回收",
         "新版 GC 编排沿 VersionGraph 算出无人引用的版本和文件后成批删除，1931 行管全流程",
         [
          ("sequence-diagram", "GarbageCollectorOrchestrator的跨组件时序",
           "让读者看到garbage_collector_orchestrator_v2.rs 从版本图到删除批的推进在几个组件之间往返的顺序，从而理解为什么误删正在被读的版本在算法上被挡住"),
          ("array-segments", "GarbageCollectorOrchestrator的分段布局",
           "让读者看到garbage_collector_orchestrator_v2.rs 从版本图到删除批的推进被切成的连续分段与偏移，从而理解为什么误删正在被读的版本在算法上被挡住"),
          ("arch-layers", "GarbageCollectorOrchestrator所在的架构层次",
           "让读者看到garbage_collector_orchestrator_v2.rs 从版本图到删除批的推进处在系统哪一层、依赖方向朝哪，从而理解为什么误删正在被读的版本在算法上被挡住"),
          ("collection-state", "GarbageCollectorOrchestrator此刻的集合状态",
           "让读者看到garbage_collector_orchestrator_v2.rs 从版本图到删除批的推进此刻实际装着哪些元素，从而理解为什么误删正在被读的版本在算法上被挡住"),
         ]),

        ("VersionGraph 构建与 lineage 追溯",
         "ConstructVersionGraph 顺着 lineage 文件把所有版本连成图，GC 靠这张图判断引用关系",
         [
          ("timeline-gantt", "VersionGraph的时间重叠",
           "让读者看到围绕construct_version_graph_orchestrator.rs 拼图的遍历边界的几条工作线在时间轴上如何重叠，从而理解为什么分叉集合之间共享的文件不会被误删"),
          ("space-scale", "VersionGraph的空间占用对比",
           "让读者看到construct_version_graph_orchestrator.rs 拼图的遍历边界在不同规模下占用的字节或条目比例，从而理解为什么分叉集合之间共享的文件不会被误删"),
          ("cache-hierarchy", "VersionGraph在缓存层级间的搬运",
           "让读者看到construct_version_graph_orchestrator.rs 拼图的遍历边界从内存到对象存储逐级下沉的位置，从而理解为什么分叉集合之间共享的文件不会被误删"),
          ("curve-plot", "VersionGraph随参数变化的取舍",
           "让读者看到construct_version_graph_orchestrator.rs 拼图的遍历边界随参数增大时的两侧指标如何互相让步，从而理解为什么分叉集合之间共享的文件不会被误删"),
         ]),

        ("ComputeUnusedFiles 未用文件计算",
         "回收前先算出哪些文件已无版本引用，ComputeUnusedFiles 与 DeleteUnusedFiles 分算与删两步",
         [
          ("collection-state", "ComputeUnusedFiles此刻的集合状态",
           "让读者看到compute_unused_files.rs 算出的未用集合传给删除算子的形状此刻实际装着哪些元素，从而理解为什么计算与删除分开才能审计删了哪些文件"),
          ("matrix-grid", "ComputeUnusedFiles的判定矩阵",
           "让读者看到compute_unused_files.rs 算出的未用集合传给删除算子的形状的每个条件组合落在真格还是假格，从而理解为什么计算与删除分开才能审计删了哪些文件"),
          ("step-machine", "ComputeUnusedFiles的逐步状态变化",
           "让读者看到compute_unused_files.rs 算出的未用集合传给删除算子的形状每推进一步改了哪个字段，从而理解为什么计算与删除分开才能审计删了哪些文件"),
         ]),

        ("TruncateDirtyLog 与脏日志清理",
         "崩溃后留下的脏日志段要截断或清除，TruncateDirtyLog 按游标位置把脏尾切干净",
         [
          ("curve-plot", "TruncateDirtyLog随参数变化的取舍",
           "让读者看到truncate_dirty_log.rs 按位点截断的边界计算随参数增大时的两侧指标如何互相让步，从而理解为什么崩溃恢复后日志尾部不会把新写入读乱"),
          ("graph-relate", "TruncateDirtyLog的指向关系",
           "让读者看到truncate_dirty_log.rs 按位点截断的边界计算指向谁、被谁持有，从而理解为什么崩溃恢复后日志尾部不会把新写入读乱"),
          ("state-diff", "TruncateDirtyLog操作前后对比",
           "让读者看到操作前后truncate_dirty_log.rs 按位点截断的边界计算逐字节的差异，从而理解为什么崩溃恢复后日志尾部不会把新写入读乱"),
         ]),

        ("ObjectStorage 与 S3Storage 对象存储",
         "ObjectStorage 抽象统一本地与 S3，S3Storage 用桶加前缀的键存段、清单与片段",
         [
          ("struct-layout", "ObjectStorage的存储结构排布",
           "让读者看到storage/lib.rs 的 Storage trait 与 s3.rs 中键的命名规则的字段顺序与类型宽度，从而理解为什么换存储后端时上层代码不用动"),
          ("tree-ops", "ObjectStorage上的遍历过程",
           "让读者看到storage/lib.rs 的 Storage trait 与 s3.rs 中键的命名规则沿结构逐层推进时访问过的节点，从而理解为什么换存储后端时上层代码不用动"),
          ("flow-chart", "ObjectStorage的分叉流程",
           "让读者看到storage/lib.rs 的 Storage trait 与 s3.rs 中键的命名规则在哪个条件处分成几条路，从而理解为什么换存储后端时上层代码不用动"),
         ]),

        ("AdmissionControlledS3 准入控制",
         "访问 S3 前先经准入控制排队限流，避免多租户突发流量把对象存储打爆",
         [
          ("array-segments", "AdmissionControlledS3的分段布局",
           "让读者看到admissioncontrolleds3.rs 的准入判定与排队点被切成的连续分段与偏移，从而理解为什么限流点放在存储入口而不是业务层"),
          ("layer-graph", "AdmissionControlledS3在各层上的副本",
           "让读者看到同一份admissioncontrolleds3.rs 的准入判定与排队点在不同层各存一份的差异，从而理解为什么限流点放在存储入口而不是业务层"),
          ("trace-path", "AdmissionControlledS3的一次实际轨迹",
           "让读者看到一次真实调用沿admissioncontrolleds3.rs 的准入判定与排队点走过的点与跳过的点，从而理解为什么限流点放在存储入口而不是业务层"),
         ]),

        ("Foyer Cache 缓存层",
         "Foyer Cache 以 CacheConfig 统一内存与磁盘缓存，热点段与清单的读取先查缓存",
         [
          ("space-scale", "Foyer的空间占用对比",
           "让读者看到cache/lib.rs 的 CacheConfig 与 foyer.rs 的淘汰策略在不同规模下占用的字节或条目比例，从而理解为什么热数据反复读不每次都回对象存储"),
          ("arch-layers", "Foyer所在的架构层次",
           "让读者看到cache/lib.rs 的 CacheConfig 与 foyer.rs 的淘汰策略处在系统哪一层、依赖方向朝哪，从而理解为什么热数据反复读不每次都回对象存储"),
          ("sequence-diagram", "Foyer的跨组件时序",
           "让读者看到cache/lib.rs 的 CacheConfig 与 foyer.rs 的淘汰策略在几个组件之间往返的顺序，从而理解为什么热数据反复读不每次都回对象存储"),
         ]),

        ("LocalStorage 与 SqliteLog 本地底座",
         "本地模式用 LocalStorage 存文件、SqliteLog 与内存日志顶替 WAL3，接口与分布式版保持一致",
         [
          ("matrix-grid", "LocalStorage的判定矩阵",
           "让读者看到local.rs 的文件读写与 sqlite_log.rs 的日志表结构的每个条件组合落在真格还是假格，从而理解为什么本地测试能不启任何服务跑通全流程"),
          ("cache-hierarchy", "LocalStorage在缓存层级间的搬运",
           "让读者看到local.rs 的文件读写与 sqlite_log.rs 的日志表结构从内存到对象存储逐级下沉的位置，从而理解为什么本地测试能不启任何服务跑通全流程"),
          ("timeline-gantt", "LocalStorage的时间重叠",
           "让读者看到围绕local.rs 的文件读写与 sqlite_log.rs 的日志表结构的几条工作线在时间轴上如何重叠，从而理解为什么本地测试能不启任何服务跑通全流程"),
         ]),

    ]),

]


def totals():
    pages = figs = deep = 0
    for _, items in GROUPS:
        for feat, cap, figlist in items:
            pages += 1
            figs += len(figlist)
            if feat in DEEP:
                deep += 1
    std = pages - deep
    return dict(pages=pages, figs=figs, deep=deep, std=std,
                words=deep * 6800 + std * 4500)


if __name__ == "__main__":
    t = totals()
    print(f"特性 {t['pages']} 条 → 页 {t['pages']}")
    print(f"图 {t['figs']} 张，平均 {t['figs']/t['pages']:.1f}")
    print(f"深页 {t['deep']} / 标准 {t['std']}")
    print(f"正文约 {t['words']:,} 字")
    print()
    for name, items in GROUPS:
        n = sum(len(f) for _, _, f in items)
        print(f"  {name:<20}{len(items):>3} 页 {n:>3} 图  {n/len(items):.1f} 图/页")

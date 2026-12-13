# -*- coding: utf-8 -*-
"""vald 的特性清单与图规划（wiki v2）。

vald（vdaas/vald）是 Go 写的云原生分布式向量搜索引擎。它不是一个库，而是一组
gRPC 微服务：gateway（lb / mirror / filter）接客请求并广播，discoverer 从 K8s
watch 出 Pod/Node 拓扑并维护连接池，agent 分两族（core/ngt 与 core/faiss）各自
持有索引，manager/index 按 ticker 驱动 agent 建索引与存索引，index/job/* 是
K8s Job 形态的一次性作业（创建、保存、删除、纠偏、导出、读副本轮转），
sidecar 与 initcontainer 负责把索引目录打包进对象存储再恢复回来。卡点集中在：
广播的「转发多少 k、几个 agent 算够、失败了回退到哪一波」，agent 侧 vqueue 的
「先删后插、时间戳新者胜」增量提交，建索引与存索引之间的锁与状态机，sidecar
备份「前后 stat 元数据、失败不提交半截对象」的一致性协议，以及 gRPC 连接池
与熔断/退避组成的容错链。

源码锚点（路径相对源码根 D:\\opensource-repos\\vector\\vald，行数 2026-12 实测）：
  pkg/gateway/lb/handler/grpc/aggregation.go 1-1196 行 —— 聚合器、quorum 与两波子集回退
  pkg/gateway/lb/handler/grpc/search.go 1-412 行 —— Search/SearchByID 装配与聚合器选择
  pkg/gateway/lb/handler/grpc/pairing_heap.go 1-131 行 —— 配对堆最小/最大合并与成对归并
  pkg/gateway/lb/handler/grpc/object.go 1-573 行 —— broadcastFirst 首个命中即取消
  pkg/gateway/lb/handler/grpc/update.go 1-500 行 —— Update 广播与副本补齐
  pkg/gateway/lb/handler/grpc/index.go 1-451 行 —— 索引信息聚合与直方图合并
  pkg/gateway/lb/handler/grpc/insert.go 1-253 行 —— Insert 的 DoMulti 与部分失败汇总
  pkg/gateway/lb/service/gateway.go 1-452 行 —— BroadCast/BroadCastSlice/DoMulti 执行体
  pkg/gateway/lb/usecase/vald.go 1-242 行 —— 网关进程装配与 discoverer 客户端
  pkg/gateway/mirror/service/mirror.go 1-460 行 —— 镜像目标注册与连接
  pkg/gateway/mirror/service/discovery.go 1-442 行 —— MirrorTarget CRD 同步
  pkg/gateway/mirror/handler/grpc/handler.go 1-2185 行 —— 镜像网关 RPC 家族与冲突改写
  pkg/gateway/filter/handler/grpc/handler.go 1-2054 行 —— ingress/egress 过滤器与向量化
  internal/client/v1/client/filter/internal/dyntarget/pool.go 1-191 行 —— 请求派生目标的引用计数池
  internal/client/v1/client/filter/ingress/client.go 1-288 行 —— ingress 过滤器客户端
  pkg/discoverer/k8s/service/discover.go 1-582 行 —— 快照刷新与 Pods/Nodes/Services 查询
  pkg/discoverer/k8s/service/conversion.go 1-263 行 —— Pod/Node/NodeMetrics 转换
  pkg/discoverer/k8s/service/watch.go 1-113 行 —— list reconciler 的同步入口
  pkg/discoverer/k8s/handler/grpc/handler.go 1-319 行 —— discoverer gRPC 与 singleflight
  internal/client/v1/client/discoverer/discover.go 1-465 行 —— 客户端侧地址池与 DNS 发现
  pkg/manager/index/service/indexer.go 1-410 行 —— 四个 ticker 驱动建/存索引
  pkg/index/job/correction/service/corrector.go 1-802 行 —— 副本纠偏三类动作
  pkg/index/job/creation/service/indexer.go 1-214 行 —— CreateIndex 作业
  pkg/index/job/save/service/indexer.go 1-206 行 —— SaveIndex 作业
  pkg/index/job/deletion/service/deleter.go 1-217 行 —— 删除索引作业
  pkg/index/job/readreplica/rotate/service/rotator.go 1-450 行 —— 读副本快照与 PVC 轮转
  pkg/index/operator/service/operator.go 1-352 行 —— 轮转 Job 的协调控制器
  pkg/agent/core/ngt/service/ngt.go 1-2496 行 —— NGT agent 服务全生命周期
  pkg/agent/core/ngt/handler/grpc/search.go 1-379 行 —— agent 侧错误到状态码映射
  pkg/agent/core/ngt/handler/grpc/index.go 1-237 行 —— CreateIndex/SaveIndex/IndexInfo
  pkg/agent/core/ngt/handler/grpc/flush.go 1-80 行 —— Flush 触发索引重建
  pkg/agent/internal/vqueue/queue.go 1-389 行 —— 插入/删除双队列与时间戳比较
  pkg/agent/internal/kvs/kvs.go 1-294 行 —— uuid 与 oid 双向映射分片
  pkg/agent/internal/memstore/data_manager.go 1-248 行 —— Exists/GetObject/ListObject 组合视图
  internal/core/algorithm/ngt/ngt.go 1-1623 行 —— NGT CAPI 封装与图统计
  internal/core/algorithm/faiss/faiss.go 1-327 行 —— Faiss CAPI 封装与 IVFPQ 方法选择
  pkg/agent/core/faiss/service/faiss.go 1-1597 行 —— Faiss agent 服务与训练/加向量缓冲
  pkg/agent/sidecar/service/observer/observer.go 1-715 行 —— 索引目录监听与 tar 备份
  pkg/agent/sidecar/service/restorer/restorer.go 1-337 行 —— 启动时恢复索引
  pkg/agent/sidecar/service/storage/storage.go 1-216 行 —— 对象存储与压缩编码链
  pkg/agent/sidecar/usecase/initcontainer/initcontainer.go 1-194 行 —— initcontainer 模式装配
  internal/net/grpc/client.go 1-2321 行 —— 多目标客户端与扇形广播
  internal/net/grpc/pool/pool.go 1-1103 行 —— 连接池槽位、健康检查与重连
  internal/net/grpc/stream.go 1-482 行 —— 双向流处理
  internal/net/grpc/codec.go 1-166 行 —— 自定义 CodecV2 与缓冲池
  internal/net/grpc/status/status.go 1-830 行 —— 状态包装与错误详情
  internal/net/grpc/errdetails/errdetails.go 1-462 行 —— 请求/资源/调试详情
  internal/circuitbreaker/breaker.go 1-195 行 —— 三态熔断与半开探测
  internal/backoff/backoff.go 1-271 行 —— 指数退避与抖动
  internal/servers/server/server.go 1-543 行 —— gRPC/REST/健康检查服务器
  internal/servers/starter/starter.go 1-246 行 —— 多服务器装配
  internal/observability/metrics/agent/core/ngt/ngt.go 1-1085 行 —— agent NGT 指标
  internal/db/kvs/redis/redis.go 1-308 行 —— Redis 键值客户端
  internal/db/rdb/mysql/mysql.go 1-521 行 —— MySQL 向量与 IP 表
  internal/db/nosql/cassandra/cassandra.go 1-374 行 —— Cassandra 会话与语句构造
  internal/k8s/reconciler/list.go 1-222 行 —— 泛型列表协调器
  pkg/operator/vald/service/reconciler.go 1-432 行 —— ValdOperatorRelease 阶段推进
  internal/worker/worker.go 1-270 行 —— 任务循环与并发上限
  internal/sync/errgroup/worker.go 1-636 行 —— 工作池扇出与槽位停放

repo_scale 实测：268,408 行 / 979 文件 → T3-大，清单区间 70–110 页。
本清单 90 条，分组 10 组（每组 ≥3 条），深页 31 条（约 34%），图 271 张（平均 3.0）。

**与同域前序项目的对照（源码核对）**：
  - vald 自己封装了 Faiss，所以本清单里出现的 `Faiss`（接口）、`IVFPQ`（vald 的
    methodType 常量）、`Add`/`Train`/`Remove`（vald 的 Faiss 接口方法）都是 vald
    源码里的自有名字；faiss 上游的类名（IndexIVF、IndexFlat、ProductQuantizer 等）
    不是 vald 的类型，清单不写、门禁也禁用，避免把「封装」写成「同一个库」。
  - vald 没有 LSM 段合并、没有 Raft 复制、没有 SQL 索引访问方法：它的持久化单元
    是「agent 进程内的图索引 + sidecar 打到对象存储的 tar 包」，副本一致性靠
    correction 作业事后纠偏而不是写时共识。清单不混入这些他库机制。
  - NGT 是 vald 依赖的外部图索引库，但 vald 侧写了自己的 CAPI 封装
    （internal/core/algorithm/ngt 的 NGT 接口与 SearchValidatedInto/InsertCommit/
    GetGraphStatistics），本清单只盘 vald 的封装层与调用契约，不盘 NGT 内部图算法。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字。搜索广播与
聚合、子集回退与 quorum、agent 的建索引/存索引状态机、sidecar 备份一致性、
gRPC 连接池与容错链跨多文件、状态跃迁多，列深页；其余单文件机制列标准页。
"""

# 深页白名单：跨多文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    # A 网关广播与聚合
    "Search广播聚合全流程",
    "searchSubsetCount子集路由与两波回退",
    "searchQuorum法定人数提前终止",
    "配对堆聚合器与堆内成对归并",
    "BroadCast写路径的固定目标集",
    # B 服务发现
    "K8s watch到四张快照表的刷新",
    "四张快照表的查询语义与拷贝边界",
    # C 索引管理与作业
    "Indexer四个ticker的建索引与存索引节奏",
    "correction纠偏作业总览",
    "correctShortage补齐缺失副本",
    "correctOversupply裁掉多余副本",
    "correctTimestamp按时间戳纠偏",
    "readreplica轮转的快照与PVC切换",
    # D Agent 服务
    "NGT agent服务的启动与自动索引ticker",
    "bidi双向映射的分片与时间戳更新",
    "CreateIndex的删除相与插入相",
    "saveIndex多路并发落盘",
    "copy-on-write切换与目录交换",
    # E NGT 封装
    "NGT的CGO封装与Capi调用",
    "searchInto零拷贝结果复用与栈缓冲",
    # F Faiss 封装
    "Faiss训练门槛与minPointsPerCentroid",
    "searchK上界钳制与Cint回绕防护",
    "Faiss的SaveIndex与kvs落盘",
    # G Sidecar
    "backup的tar管道与metadata前后stat",
    "initcontainer的restorer恢复流程",
    # H 过滤器与元数据
    "ingress过滤器向量化与改写",
    "dyntarget请求派生目标的引用计数",
    # I gRPC 传输
    "gRPC多目标客户端与扇形广播",
    "双向流处理与并发上限",
    "熔断三态与半开探测",
    # J 平台
    "ValdOperatorRelease的阶段推进",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A Gateway广播与聚合", [
        ("Search广播聚合全流程",
         "开发者调 Search 只发一次请求，网关把转发后的 k 广播给全部 agent，边收边合并成全局 Top-k 返回",
         [("sequence-diagram", "网关到多agent的广播与结果回流时序图",
            "让读者看到一次请求拆成 N 次并发 RPC、结果回到同一个聚合器，从而理解网关为什么是无状态扇出层"),
          ("flow-chart", "prepareSearch到finalizeAggregationResponse的分叉流程图",
            "让读者看到配置校验、聚合器选择、广播、收尾四段各挡哪类错误，从而理解一个失败请求在哪一步被定型"),
          ("arch-layers", "lb网关在客户端与agent之间的分层位置图",
            "让读者看到 lb 只管分发与合并、建索引在 agent，从而理解扩容时该加哪一层")]),

        ("searchSubsetCount子集路由与两波回退",
         "运维把副本数调到 2 以上后，搜索只打部分 agent，缺结果时再补打剩下那一波",
         [("flow-chart", "subsetCount判定与第二波READ_PRIMARY回退的分叉图",
            "让读者看到第一波缺结果才触发回退、够用就提前收工，从而理解副本数为什么能换来延迟下降"),
          ("timeline-gantt", "两波广播在时间轴上的先后与重叠",
            "让读者看到第二波在 off+count 处接上轮转偏移、不与第一波重复，从而理解补打为什么不会重复计权"),
          ("state-diff", "子集路由与全量广播两种模式的请求量差异",
            "让读者看到 agents-replica+1 与 agents 两种目标集，从而理解比值 ratio 一旦给了为什么就退回全量")]),

        ("searchQuorum法定人数提前终止",
         "网关凑够 quorum 个 agent 的应答就取消剩下的调用，慢 agent 不再把整次搜索拖到超时",
         [("flow-chart", "answered达到quorum后取消广播上下文的流程分叉",
            "让读者看到计满才 cancel、被取消的不算失败，从而理解提前终止为什么不会把慢 agent 记成错误"),
          ("step-machine", "grace定时器启动到bcancel触发的状态推进",
            "让读者看到计时到点才断、期间结果继续入聚合器，从而理解宽限期与 quorum 的配合"),
          ("curve-plot", "quorum阈值变化时延迟与召回覆盖的取舍曲线",
            "让读者看到阈值越低越快但覆盖越窄，从而理解它为什么默认按副本数推而不是拍脑袋")]),

        ("标准聚合器与距离上界剪枝",
         "网关用有序结果数组 + 原子距离上界，把明显进不了 Top-k 的应答整包丢掉，不必逐条比较",
         [("struct-layout", "valdStdAggr的字段布局与maxDist的原子位表示",
            "让读者看到距离以 Float64bits 存在 atomic.Uint64 里、seen 表与结果切片分离，从而理解无锁快筛怎么做到"),
          ("array-segments", "结果数组二分插入时元素搬移的分段图",
            "让读者看到新候选从插入点后移一位、尾部被截断，从而理解有序数组为什么比全排序便宜"),
          ("state-diff", "一次Send前后结果数组与上界的变化对比",
            "让读者看到要么整包被拒、要么只改插入点附近几格，从而理解大多数应答只做一次比较")]),

        ("配对堆聚合器与堆内成对归并",
         "开发者选 PairingHeap 聚合算法时，网关改用数组式配对堆维护 Top-k，插入摊还代价更低",
         [("tree-ops", "配对堆节点的父子合并路径图",
            "让读者看到 min/max 合并只改两个索引、成对归并自底向上，从而理解数组式堆为什么不需要指针"),
          ("struct-layout", "pairingNode数组与root索引的布局",
            "让读者看到节点用 int32 索引互指、root 为空时取哨兵值，从而理解堆状态为什么能整体复用"),
          ("collection-state", "堆内此刻的Top-k与待归并根列表状态",
            "让读者看到结果数与节点数在填充前后的差异，从而理解filled标志为什么要单独一个原子位")]),

        ("切片与池化切片聚合器",
         "开发者按 RPC 特点在四种聚合算法里切换，切片类实现先全部收进数组、到收尾时才去重排序截断",
         [("matrix-grid", "四种聚合算法与适用场景的对照矩阵",
            "让读者看到 ConcurrentQueue/SortSlice/SortPoolSlice/PairingHeap 各占一格，从而理解selectAggregator为什么只按枚举分派"),
          ("cache-hierarchy", "池化切片在对象池与结果数组之间的流转层级",
            "让读者看到切片借出、填满、清空后归还三段，从而理解高 QPS 下分配次数怎么被压下来"),
          ("space-scale", "结果预分配上限maxAggrPrealloc的空间占比",
            "让读者看到 num 再大也只预分配 4096 格，从而理解超大 num 为什么不会一次吃掉几个 GB"),
          ("step-machine", "Send只追加到Result才去重排序的推进",
            "让读者看到收的时候不做有序插入、只在最后做一次稳定排序，从而理解它为什么用 O(n log n) 换更简单的写入路径")]),

        ("calculateNum按ratio放大转发k",
         "开发者给一个 ratio，网关按副本占比把转发 k 放大，让每个 agent 多回一点以弥补合并损失",
         [("curve-plot", "ratio从0到1时转发k与最终Top-k的关系曲线",
            "让读者看到 ratio=0 退化到最小覆盖、ratio=1 接近全量，从而理解它是在延迟与召回之间调旋钮"),
          ("matrix-grid", "副本数与agent数组合下的最小覆盖格",
            "让读者看到 replica/agents 决定下界、ratio 只在下界之上加码，从而理解转发 k 为什么永远不会小于下界"),
          ("flow-chart", "ratio缺省与显式给出时的计算分叉",
            "让读者看到缺省时按副本比直接取整、给了才插值，从而理解不填 ratio 也能工作但召回偏低")]),

        ("BroadCast写路径的固定目标集",
         "写请求广播前先把 agent 目标列表拍下来，中途掉出发现列表的 agent 也算失败，避免写以为成功",
         [("step-machine", "写广播从取目标到汇总未达目标的推进过程",
            "让读者看到目标集在广播前固定、跑完后比对未达者，从而理解为什么掉队 agent 会被判成 Unavailable"),
          ("flow-chart", "读广播与写广播在错误处理上的分叉",
            "让读者看到读只挑首个错误、写要枚举每个未达地址，从而理解两条路径为什么不能共用一套汇总"),
          ("trace-path", "一次写广播中某个agent被跳过时的轨迹",
            "让读者看到无连接或熔断打开时回调根本没跑，从而理解未达清单是补出来的而不是收出来的")]),

        ("DoMulti多播与轮转偏移",
         "网关对写操作只要求打到 replica 个 agent，用轮转起点把负载摊开，一次不够再补一遍",
         [("flow-chart", "DoMulti首轮与补打的流程分叉图",
            "让读者看到首轮够数就返回、不够按已访问集合补打，从而理解为什么不用等全部 agent"),
          ("step-machine", "NextRotateOffset在多次请求间的偏移推进",
            "让读者看到偏移每次加一取模、总数为 1 时恒为 0，从而理解轮转起点怎么把写压力摊平"),
          ("matrix-grid", "num与agents大小关系下的实际扇出格",
            "让读者看到 num 被夹到 [0, len(addrs)] 区间，从而理解配错 replica 时扇出会静默收敛")]),

        ("broadcastFirst首个命中即取消",
         "Exists 与 GetObject 这类读只需要一份答案，网关命中第一个就取消其余调用",
         [("sequence-diagram", "broadcastFirst命中后取消剩余目标的时序图",
            "让读者看到命中即 Swap 标志并 cancel、其余回调看到 ctx 结束就退出，从而理解读为什么不用等最慢的"),
          ("flow-chart", "probeCover开启时先打覆盖子集再补剩余的分叉",
            "让读者看到覆盖波没命中才进补打波，从而理解副本间隙里的对象为什么仍能被找到"),
          ("state-diff", "命中前后hasHit与hitVal的变化对比",
            "让读者看到只有第一个命中会写结果、后续命中被丢弃，从而理解为什么不需要加锁保护结果")]),

        ("SearchByID回退到向量检索",
         "开发者用 uuid 搜索时，网关先取向量走普通向量检索，取不到才退回 agent 侧 SearchByID",
         [("flow-chart", "getObject失败后回退SearchByID的流程分叉",
            "让读者看到取向量失败、超时被跳过、其余走应急回退三条路，从而理解回退为什么只在这种错误上生效"),
          ("sequence-diagram", "SearchByID请求在网关与agent间的两次往返",
            "让读者看到先 GetObject 再 Search，失败再补一次 SearchByID，从而理解多一跳换来的是结果一致性"),
          ("state-diff", "两条路径返回结果的召回与精度差异对比",
            "让读者看到回退路径精度不等价、只在应急时用，从而理解代码里为什么要写明降级")]),

        ("Update的删后插入与副本补齐",
         "更新向量时网关先按同一时间戳删掉旧值、再用时间戳加一插入新值，副本不足时补插到其余 agent",
         [("step-machine", "取旧值比对、删旧、插入新、补副本四步推进",
            "让读者看到插入必须比删除晚一纳秒才不会被 vqueue 丢弃，从而理解时间戳加一不是随手写的"),
          ("flow-chart", "balanced与disableBalancedUpdate两条分叉",
            "让读者看到平衡模式会补插到未更新的 agent、关闭时只广播一次，从而理解两种语义的代价差别"),
          ("state-diff", "更新前后同一uuid在agent侧的时间戳与oid对比",
            "让读者看到 oid 换了、时间戳抬升、旧 oid 变成待删，从而理解更新为什么不是原地改")]),

        ("网关写路径的部分失败汇总",
         "一次 Insert 打到部分 agent 成功、部分已存在时，网关把两类结果分开统计再决定返回码",
         [("matrix-grid", "成功/已存在/其他错误三类目标与返回码的对应矩阵",
            "让读者看到全已存在才返回 AlreadyExists、混进其他错误就报 Internal，从而理解返回码是按目标集算的"),
          ("collection-state", "insertState里locs与errByTarget此刻装了什么",
            "让读者看到成功地址进 locs、失败进 map，从而理解汇总为什么只按地址去重"),
          ("flow-chart", "跳过严格存在性检查后的转发请求构造分叉",
            "让读者看到需要时另造一份带时间戳的请求、绝不改写调用方对象，从而理解并发下为什么不能原地改请求")]),
    ]),

    ("B Discoverer与服务发现", [
        ("K8s watch到四张快照表的刷新",
         "运维只声明要发现哪个 namespace，discoverer 自己 watch Pod/Node 并在每个 tick 重建四张快照",
         [("step-machine", "refreshSnapshots从watch状态到四张快照发布的推进",
            "让读者看到每 tick 全量重建、排序完再整体替换指针，从而理解读请求为什么永远看到一致快照"),
          ("arch-layers", "K8s API到discoverer到gateway客户端的层次图",
            "让读者看到 watch 事件只改内存状态、四张快照只在 tick 统一发布，从而理解服务发现为什么不直接打 API"),
          ("timeline-gantt", "四张快照并行构建与排序在时间轴上的重叠",
            "让读者看到三组互不共享底层数组、可并发原地排序，从而理解并发排序为什么不会互相踩")]),

        ("四张快照表的查询语义与拷贝边界",
         "开发者按 node、namespace、name 任意组合过滤 Pods，discoverer 走对应的那一张快照表而不是全表扫",
         [("struct-layout", "podsByNode/podsByNamespace/podsByName三层map的布局",
            "让读者看到同一份 Pod 指针被多张表共享索引，从而理解为什么要分表而不是一张全量表"),
          ("flow-chart", "node与namespace同时给定时走哪张表的判定分叉",
            "让读者看到先按 node 收窄再按 namespace 收窄，从而理解组合过滤为什么不用合并临时 map"),
          ("state-diff", "共享快照与响应专用拷贝的差异对比",
            "让读者看到响应里剥掉嵌套 node 列表只改拷贝，从而理解共享快照为什么不会被请求改坏")]),

        ("byMemoryUsage按内存排序",
         "返回的 Pod/Node 列表按内存占用排序，调度侧看到的第一条就是最吃紧的那个",
         [("collection-state", "排序后列表里内存占用字段的分布",
            "让读者看到排序键取自 metrics 的 usage 而非 request，从而理解没有 metrics 时为什么顺序不变"),
          ("curve-plot", "内存占用分布与排序位置的关系曲线",
            "让读者看到长尾 Pod 被排到最前，从而理解这个顺序是给运维看热点而不是给负载均衡用"),
          ("flow-chart", "metrics缺失与命名空间不匹配时的丢弃分叉",
            "让读者看到同名不同 namespace 的 metrics 不被挂上，从而理解全 namespace 发现下为什么不会串数据")]),

        ("responsePod响应专用拷贝与递归剥离",
         "discoverer 返回 Pod 列表时会剥掉每个 Pod 里嵌套的 Node 详情，避免响应体积随规模爆炸",
         [("struct-layout", "Info_Pod与嵌套Info_Node的字段布局",
            "让读者看到 Pod 里带 Node 指针、Node 里又带 Pods 列表，从而理解不加剥离会递归放大"),
          ("step-machine", "从快照指针到响应拷贝再到剥离嵌套的推进",
            "让读者看到拷贝先发生、剥离只动拷贝，从而理解共享快照为什么保持原样"),
          ("space-scale", "剥离前后响应体里 node 部分占的体积比例",
            "让读者看到嵌套部分在大规模集群里占大头，从而理解这层剥离不是洁癖而是必要")]),

        ("discoverer gRPC与singleflight合并",
         "多个网关同时问同一批 Pod 时，discoverer 按请求键合并，同键的并发请求只构造一次响应",
         [("sequence-diagram", "并发请求经singleflight合并的时序图",
            "让读者看到同 key 只跑一次响应构造、其余挂起等同一份结果，从而理解高并发发现为什么不放大快照读取与序列化开销"),
          ("matrix-grid", "Pods/Nodes/Services三个RPC与singleflight键的对应矩阵",
            "让读者看到每个 RPC 各有自己的键构造，从而理解为什么不共用一把锁"),
          ("flow-chart", "请求参数非法与缓存未就绪时的错误分叉",
            "让读者看到 ErrInvalidDiscoveryCache 与 NotFound 分开返回，从而理解客户端该重试还是该报错")]),

        ("客户端侧地址池与DNS发现",
         "gateway 侧客户端自己维护 agent 地址池，K8s 发现不可用时还能退回 DNS 解析",
         [("arch-layers", "discoverer服务与客户端地址池的分层依赖图",
            "让读者看到客户端既吃 discoverer 结果也吃 DNS，从而理解发现链路为什么要两条"),
          ("step-machine", "discover到compare再到connect/disconnect的推进",
            "让读者看到先比对新旧地址集再增删连接，从而理解地址池为什么不会整池重建"),
          ("state-diff", "地址集变化前后的连接集合对比",
            "让读者看到旧地址被摘连接、新地址建池，从而理解滚动发布时为什么不会丢全部连接")]),

        ("Pod与Node的CRD转换层",
         "开发者看到的是 vald 自己的 Pod 视图，转换层把 K8s 原生对象与 metrics 拼成这套结构",
         [("matrix-grid", "K8s字段与Info_Pod字段的映射矩阵",
            "让读者看到 capacity/remaining 被折成 limit/request，从而理解为什么保留字段名与含义不同"),
          ("struct-layout", "Pod/Node/NodeMetrics三个中间结构体的字段布局",
            "让读者看到中间结构只留后续要用的字段，从而理解转换层为什么不直接透传 K8s 对象"),
          ("flow-chart", "状态相位索引器的分叉与跳过规则",
            "让读者看到相位索引只用于筛选、不参与响应，从而理解字段索引与视图为什么分开")]),
    ]),

    ("C IndexManager与索引作业", [
        ("Indexer四个ticker的建索引与存索引节奏",
         "运维只配四个周期与两个上限，index-manager 就按节奏对所有 agent 建索引、存索引",
         [("timeline-gantt", "四个ticker在一个周期内的触发与重叠",
            "让读者看到普通/强制两条建索引与两条存索引错开触发，从而理解为什么要有强制那一档"),
          ("flow-chart", "createIndex低水位跳过与强制触发的分叉",
            "让读者看到 uncommitted 不足就跳过、强制档不看水位，从而理解低峰期为什么不做无用建图"),
          ("step-machine", "saveOnTick加锁失败后重置ticker的推进",
            "让读者看到拿不到锁时 force 档改短重试而不是排队，从而理解 goroutine 为什么不会堆起来")]),

        ("minUncommitted低水位跳过",
         "agent 未提交向量太少时 index-manager 不建索引，避免为几条向量重建整张图",
         [("curve-plot", "minUncommitted取值与建索引次数、索引新鲜度的取舍曲线",
            "让读者看到阈值调高则建图变少但陈旧窗口变长，从而理解这个参数是在省 CPU 与保新鲜之间选"),
          ("matrix-grid", "各agent的uncommitted与跳过判定的格",
            "让读者看到判定按 agent 逐个算而非全局，从而理解为什么部分 agent 会被跳过"),
          ("state-diff", "跳过前后indexInfos快照的差异",
            "让读者看到跳过不改快照、下一轮再读最新，从而理解判定为什么每次都要先 loadInfos")]),

        ("shouldSaveList待存队列",
         "建索引失败的 agent 也会进待存队列，下一轮存索引时再试一次，避免这一代索引白建",
         [("collection-state", "shouldSaveList里此刻排队的agent地址集合",
            "让读者看到成功的与失败的都会被记，从而理解存索引为什么不只看成功名单"),
          ("flow-chart", "CreateIndex返回FailedPrecondition与其他错误的分叉",
            "让读者看到前置条件不满足算跳过、其他错误才入队并上报，从而理解两种错误为什么区别对待"),
          ("trace-path", "一次建索引失败后到下一轮存索引的轨迹",
            "让读者看到地址留在队列里直到存成功，从而理解为什么不会因为一次失败丢掉一代索引")]),

        ("creation索引创建作业",
         "运维用 K8s Job 触发一次性全量建索引，Job 逐 agent 调 CreateIndex 并汇总失败",
         [("sequence-diagram", "creation job遍历agent的时序图",
            "让读者看到作业按地址有序推进、单个失败不打断整体，从而理解批处理为什么不 fail-fast"),
          ("flow-chart", "StartClient失败与单agent失败的处置分叉",
            "让读者看到连接层失败直接退出、单点失败只记录，从而理解作业退出码的含义"),
          ("matrix-grid", "agent状态与作业动作的对应矩阵",
            "让读者看到已索引、未提交、正在存盘各走哪条路，从而理解作业为什么要先看状态再动手")]),

        ("save索引保存作业",
         "运维用 Job 把所有 agent 的索引强制落盘并上传，用于停机前或发布前保一手",
         [("sequence-diagram", "save job到agent SaveIndex的时序图",
            "让读者看到作业逐个 agent 触发、agent 内部再决定是否真的写盘，从而理解作业本身不是搬运者"),
          ("flow-chart", "force与非force两条路径的分叉",
            "让读者看到非 force 会被 agent 侧的代数去重挡掉，从而理解为什么停机前要用 force"),
          ("state-diff", "保存前后agent侧lastNocie与磁盘文件的差异",
            "让读者看到代数没变就整段跳过、变了才写三份文件，从而理解空转保存为什么几乎免费")]),

        ("deletion索引删除作业",
         "运维给一个 index id，删除作业在所有 agent 上把它移除，前置条件不满足的 agent 直接跳过算成功",
         [("flow-chart", "FailedPrecondition、NotFound、其他错误三条跳过与上报分叉",
            "让读者看到前两种只记日志不算失败，从而理解作业为什么能在状态不一致时仍然收敛"),
          ("matrix-grid", "agent返回码与作业动作的对应矩阵",
            "让读者看到跳过与失败分开记，从而理解退出码只反映真正没删掉的那些"),
          ("collection-state", "outcomes里每个agent的处置结果",
            "让读者看到按地址记录成功与失败，从而理解最后汇总为什么要走 outcomes 而不是只看 error")]),

        ("correction纠偏作业总览",
         "副本间出现多余、缺失、时间戳不一致时，correction 作业按 agent 顺序逐 id 对齐三方数据",
         [("sequence-diagram", "correction作业StreamListObject到三类纠偏的时序图",
            "让读者看到先按 stored+uncommitted 排序 agent、再流式读 id、再逐类处置，从而理解纠偏为什么是离线批处理"),
          ("flow-chart", "replicas为空、跳过部分、全部读全三条分叉",
            "让读者看到走到最后一个 agent 时只剩补副本一条路，从而理解 shortage 与 oversupply 的分界"),
          ("collection-state", "checkedList与failures在此刻装了哪些id",
            "让读者看到已检 id 集合与超限丢弃计数分离，从而理解大规模纠偏为什么不会把内存吃穿")]),

        ("correctShortage补齐缺失副本",
         "某个 id 只存在于部分 agent 时，纠偏作业把它补写到缺它的那些 agent 上",
         [("flow-chart", "diff大于零才补写的判定分叉",
            "让读者看到缺几个补几个、补完才记账，从而理解为什么会按 replica-1 算差额"),
          ("sequence-diagram", "从源agent读向量到目标agent插入的时序",
            "让读者看到向量直接搬运不带原时间戳、时间戳单独设，从而理解补副本为什么要保序"),
          ("state-diff", "补写前后目标agent的stored与uncommitted对比",
            "让读者看到 stored 增加、uncommitted 也短暂增加，从而理解补写要经过一次建索引才真生效")]),

        ("correctOversupply裁掉多余副本",
         "某个 id 在超过 replica 个 agent 上都有时，纠偏作业按时间戳裁掉旧的那几份",
         [("flow-chart", "oversupply判定与保留哪一份的分叉",
            "让读者看到保留最新时间戳、其余删除，从而理解重复副本为什么要按时间裁而不是按地址裁"),
          ("matrix-grid", "found与skipped集合组合下的处置矩阵",
            "让读者看到两者都非空才裁、只有 skipped 时不动，从而理解部分可见时为什么放弃纠偏"),
          ("trace-path", "一个多余副本被删除的完整轨迹",
            "让读者看到先按地址分组、再比时间戳、再发 Remove，从而理解重复数据是怎么被收敛掉的")]),

        ("correctTimestamp按时间戳纠偏",
         "同一 id 在多个 agent 上时间戳不一致时，纠偏作业把最新那份覆盖到落后的 agent",
         [("step-machine", "从取最新对象到覆盖落后副本的推进",
            "让读者看到先确定 latest 与 latestAgent 再决定方向，从而理解覆盖为什么不会来回震荡"),
          ("state-diff", "两个agent上同一id的时间戳前后对比",
            "让读者看到旧的被新的覆盖、时间戳随之抬升，从而理解 update 为什么比 delete+insert 更稳"),
          ("flow-chart", "本agent已是最新与不是最新两条分叉",
            "让读者看到本 agent 最新就只往外推、否则先拉再推，从而理解方向判定为什么必须先做")]),

        ("exportation导出作业",
         "运维想把全库向量导出到外部存储时，导出作业流式读对象并按时间戳去重后落外部 KV",
         [("sequence-diagram", "StreamListObject到外部KV写入的时序图",
            "让读者看到流式接收、按 id 分片加锁、取旧再比时间戳再写，从而理解全库导出为什么能边读边写"),
          ("flow-chart", "已存向量更新与更旧两条分叉",
            "让读者看到只有更新的才覆盖、旧的丢弃，从而理解多副本同时流出时结果为什么确定"),
          ("struct-layout", "按id哈希分片的64把锁与外部KV的布局",
            "让读者看到不同 id 并行、同一 id 串行，从而理解为什么不用一把全局锁")]),

        ("readreplica轮转的快照与PVC切换",
         "读副本的索引靠 volume snapshot 轮转换新，轮转作业建快照、建 PVC、改 Deployment、删旧卷",
         [("step-machine", "rotate四步推进与每步失败的回滚点",
            "让读者看到建 PVC 失败删快照、改 Deployment 失败删两者，从而理解每一步为什么都要有回滚"),
          ("flow-chart", "回滚上下文与父上下文的分离分叉",
            "让读者看到回滚用 WithoutCancel 派生，从而理解兄弟任务失败为什么不能把回滚也打断"),
          ("struct-layout", "VolumeSnapshot与PVC的属主引用布局",
            "让读者看到两者都挂到 Deployment 上，从而理解删 Deployment 为什么能带走残留资源")]),

        ("轮转Job的协调与并发上限",
         "index operator 监听 Pod 注解，发现需要轮转就建 Job，并用并发上限避免同时换太多副本",
         [("sequence-diagram", "podOnReconcile到建Job或requeue的时序图",
            "让读者看到注解比对、并发判定、建 Job 三步，从而理解为什么需要 requeue 而不是阻塞"),
          ("matrix-grid", "agent注解与readreplica注解的一致性格",
            "让读者看到注解不匹配才需要轮转，从而理解幂等靠什么保证"),
          ("flow-chart", "并发满与并发未满时的分叉",
            "让读者看到满则延后重排、未满才建 Job，从而理解滚动替换为什么不会同时打满存储")]),
    ]),

    ("D Agent服务与增量提交", [
        ("NGT agent服务的启动与自动索引ticker",
         "agent 起来后自己按 ticker 决定何时建索引、何时存索引，不需要外部一直催",
         [("timeline-gantt", "建索引ticker、存索引ticker与上限档的时间轴重叠",
            "让读者看到三条 ticker 各自独立、上限档兜底，从而理解为什么两个周期要配成倍数关系"),
          ("flow-chart", "vqueue长度达到alen才建索引的判定分叉",
            "让读者看到不到阈值就空转一轮、到了才真建图，从而理解自动索引为什么能自适应写入速率"),
          ("step-machine", "初始延迟到首次建索引的状态推进",
            "让读者看到启动先等一段再开始，从而理解重启风暴下为什么不会同一秒全在建图")]),

        ("vqueue插入删除双队列",
         "写请求先入内存队列就算返回，真正的建图与删除由后台按队列消费，读写彻底解耦",
         [("struct-layout", "vqueue里il与dl两个sync.Map的布局",
            "让读者看到插入队列存向量、删除队列只存时间戳，从而理解删除为什么比插入省内存"),
          ("collection-state", "两个队列此刻各自的条目与计数",
            "让读者看到 IVQLen/DVQLen 分开计数，从而理解建索引为什么要两者都看"),
          ("flow-chart", "PushInsert遇到更新删除时间戳时的分叉",
            "让读者看到删除比插入新就丢弃插入，从而理解为什么删除能压住迟到的插入")]),

        ("newest-wins时间戳胜负判定",
         "同一 uuid 反复更新时，agent 按时间戳决定谁赢，旧时间戳的插入与删除都被丢弃",
         [("curve-plot", "时间戳先后与最终生效操作的关系曲线",
            "让读者看到时间轴越靠右越优先，从而理解乱序到达时结果为什么仍然确定"),
          ("matrix-grid", "插入时间戳与删除时间戳大小关系的判定矩阵",
            "让读者看到四种大小关系各自的保留与丢弃，从而理解代码里两处比较分别在防什么"),
          ("state-diff", "一次过期插入被丢弃前后的kvs与队列状态",
            "让读者看到 kvs 指向没变、队列没进新条目，从而理解幂等为什么靠时间戳而不是去重表")]),

        ("bidi双向映射的分片与时间戳更新",
         "agent 要在 uuid 与内部 oid 之间双向查，映射表按哈希分片并同时存时间戳",
         [("struct-layout", "bidi里uoShard与ouShard双向分片的结构布局",
            "让读者看到正向与反向各一套分片、同一把锁保护，从而理解双向查为什么不用两次哈希"),
          ("step-machine", "Set写入正反两张表并带时间戳的推进",
            "让读者看到先写正向再写反向、失败要回退，从而理解部分写入为什么要避免"),
          ("flow-chart", "SetTimestamp发现旧时间戳时的分叉",
            "让读者看到时间戳不变或更旧就不改，从而理解时间戳更新为什么是幂等的")]),

        ("memstore组合视图与陈旧队列清理",
         "Exists 与 GetObject 要同时看 kvs 与两个队列，memstore 把三处状态拼成一份一致视图",
         [("flow-chart", "插入队列命中、kvs命中、删除时间戳更新三条分叉",
            "让读者看到先看插入队列再看 kvs、删除比插入新就当作不存在，从而理解已提交与未提交为什么要分两级"),
          ("state-diff", "dropStaleQueued清理前后的队列状态对比",
            "让读者看到删除时间戳更新的队列条目被摘掉，从而理解陈旧插入为什么会自动消失"),
          ("sequence-diagram", "GetObject在插入队列与kvs之间的取数时序",
            "让读者看到队列有就直接返回、没有才回落到 kvs 再按 oid 取向量，从而理解读路径为什么能保持低延迟")]),

        ("CreateIndex的删除相与插入相",
         "一次建索引先消费删除队列再消费插入队列，两个相位之间还要查一次上下文，避免半套生效",
         [("step-machine", "删除相到插入相的推进与上下文中断点",
            "让读者看到删除相跑完才进插入相、ctx 断了就不进，从而理解半套操作为什么会留下孤儿 oid"),
          ("flow-chart", "删除相已应用但插入相被跳过的分叉",
            "让读者看到此时仍然继续完成本轮并计数，从而理解为什么不能直接返回错误"),
          ("collection-state", "两个相位跑完后addVecs与fmap的状态",
            "让读者看到待训练缓冲与失败映射各自清空，从而理解下一轮建图从哪里接上")]),

        ("saveIndex多路并发落盘",
         "存索引时 kvs、失败映射、索引本体三路并发写，最后再原子写元数据并切换目录",
         [("timeline-gantt", "三路并发写与最后元数据写的时序重叠",
            "让读者看到三路并行、元数据殿后，从而理解元数据为什么能当提交标记"),
          ("flow-chart", "代数未变时的整段跳过分叉",
            "让读者看到 nocie 没变就直接返回、失败要回滚代数，从而理解并发保存为什么不会重复写"),
          ("struct-layout", "落盘目录里kvs/时间戳/索引/元数据四类文件布局",
            "让读者看到四份文件的写入顺序与用途，从而理解只缺一份时为什么算未提交")]),

        ("copy-on-write切换与目录交换",
         "开启写时复制后，存索引写到临时目录再整体换过去，读侧不会看到写了一半的索引",
         [("step-machine", "写临时目录到原子交换的推进过程",
            "让读者看到旧目录先挪到备用路径、临时目录再挪到正式路径、最后重建新临时目录，从而理解读侧为什么永远看到完整目录"),
          ("state-diff", "交换前后path与oldPath指针的变化",
            "让读者看到正式路径换成新目录、旧的留在备用路径等下一轮覆盖，从而理解回滚为什么只是再挪回来"),
          ("cache-hierarchy", "内存索引、页缓存与持久卷之间的数据层级",
            "让读者看到索引在内存、文件在卷上，从而理解切换操作为什么要考虑落盘完成")]),

        ("Flush与索引重建",
         "运维调 Flush 时 agent 丢掉 kvs 与索引文件、重建一个空索引，用于彻底清场",
         [("step-machine", "RegenerateIndexes从等待空闲到换新实例的推进",
            "让读者看到先等不建不存、再删 kvs 与目录、再新建实例，从而理解顺序为什么不能乱"),
          ("flow-chart", "只读副本与正在存盘两条拒绝分叉",
            "让读者看到两种状态都返回 Aborted，从而理解 Flush 为什么不是随时能做"),
          ("state-diff", "重建前后agent内core实例与统计的对比",
            "让读者看到旧实例被 Close、统计重新加载，从而理解在飞请求为什么会被安全收尾")]),

        ("read replica只读拒绝写",
         "读副本上任何写操作都直接返回错误，保护它只承担查询",
         [("matrix-grid", "写类RPC与只读副本的拒绝矩阵",
            "让读者看到建索引、增删改、Flush 全被拒，从而理解读副本为什么能安心只读"),
          ("flow-chart", "只读与可写两条分叉上的守卫位置",
            "让读者看到守卫在服务层而不是 handler 层，从而理解为什么绕不过去"),
          ("state-diff", "同一请求在两种副本上的返回差异",
            "让读者看到一个是写成功一个是 Aborted，从而理解网关为什么会把失败计入汇总")]),

        ("agent侧错误到状态码映射",
         "agent 把正在建索引、正在刷新、维度不符、向量含 NaN 等错误翻成不同的 gRPC 状态码",
         [("matrix-grid", "内部错误与gRPC状态码的对应矩阵",
            "让读者看到 Aborted/InvalidArgument/FailedPrecondition 各管一类，从而理解客户端该重试还是改参数"),
          ("flow-chart", "按错误类型逐条判定的分叉流程",
            "让读者看到先判上下文、再判状态冲突、再判数据问题，从而理解判定顺序为什么决定返回码"),
          ("trace-path", "一个维度错误从core返回到span记录的轨迹",
            "让读者看到错误被包装两次、span 记一次状态，从而理解排查时该看哪一层")]),

        ("agent Upsert的先读后写",
         "Upsert 先试着取旧向量判断该插入还是该更新，取不到才走插入，全程带存在性校验开关",
         [("flow-chart", "取旧向量成功、NotFound、其他错误三条分叉",
            "让读者看到 NotFound 走插入、其他错误直接返回，从而理解为什么要区分这两种失败"),
          ("sequence-diagram", "Upsert在网关与agent间的判定与写入时序",
            "让读者看到一次请求可能变成 Get 加 Insert 或 Get 加 Update，从而理解它为什么比 Insert 贵"),
          ("state-diff", "插入路径与更新路径对kvs与队列的影响对比",
            "让读者看到插入进插入队列、更新也要进插入队列，从而理解更新为什么不是原地改")]),
    ]),

    ("E NGT索引封装与图统计", [
        ("NGT的CGO封装与Capi调用",
         "开发者用 Go 接口操作 NGT，封装层把 C 结构体句柄、错误码与结果集都收进 Go 侧",
         [("arch-layers", "Go接口到Capi到NGT库的分层调用图",
            "让读者看到三层的边界与谁持有句柄，从而理解换 NGT 版本时改动落在哪一层"),
          ("flow-chart", "索引已关闭、结果为空、结果超容量三条错误分叉",
            "让读者看到关闭后不再传空句柄给 C，从而理解为什么不会直接段错误"),
          ("struct-layout", "ngt结构体里句柄、维度、线程池等字段布局",
            "让读者看到 C 句柄与 Go 侧配置并存，从而理解一次索引请求要读哪几个字段")]),

        ("NGT错误缓冲池借用归还",
         "每次调 C 都要一个错误结构体，封装层用池子复用，避免高频 RPC 下不停分配",
         [("cache-hierarchy", "错误缓冲在池、借用者与C层之间的流转层级",
            "让读者看到借出、用完、归还三段，从而理解池上限与并发借用数的关系"),
          ("step-machine", "借不到时新建、归还时判重的推进",
            "让读者看到池空就 new、归还前 CAS 标记已销毁，从而理解为什么不会重复释放"),
          ("curve-plot", "并发数与错误缓冲分配次数的关系曲线",
            "让读者看到并发平稳后分配几乎归零，从而理解这层池化换来的是什么")]),

        ("searchInto零拷贝结果复用与栈缓冲",
         "高频搜索时封装层先把结果收进调用方给的缓冲，64 条以内走栈数组，超出才换成 C 侧堆结果集",
         [("array-segments", "结果缓冲按capacity切给一次搜索的分段布局",
            "让读者看到长度由 C 侧返回、容量由调用方给，从而理解为什么会有容量不足只报总数不拷结果的分支"),
          ("flow-chart", "size超过64走栈数组还是走searchSlow的两条分叉",
            "让读者看到阈值一过就换成堆分配并要显式释放，从而理解高频小查询为什么几乎不碰堆"),
          ("state-diff", "一次搜索前后缓冲内容与长度的变化",
            "让读者看到旧内容被覆写、长度重置，从而理解复用前必须清空")]),

        ("GetGraphStatistics图统计",
         "运维想看图健康度时取一次统计，封装层把 C 结构体摊平成几十个字段的 Go 结构",
         [("struct-layout", "GraphStatistics里度数分布与分位数字段的布局",
            "让读者看到中位数、众数、方差、直方图并列，从而理解这些字段各自回答哪个问题"),
          ("matrix-grid", "度数统计与节点/边计数的对应矩阵",
            "让读者看到入度与出度分开统计，从而理解图退化时该看哪一组"),
          ("flow-chart", "并发取统计时singleflight合并的分叉",
            "让读者看到同一时刻只算一次、其余等结果，从而理解重统计为什么不会打满 CPU")]),

        ("索引属性Property透传",
         "运维查 IndexProperty 时能拿到 NGT 侧真实的建图参数，而不是 vald 配置文件的回显",
         [("matrix-grid", "vald配置项与NGT属性字段的映射矩阵",
            "让读者看到 edge size、epsilon、线程池各从哪来，从而理解配置与生效值的差别"),
          ("flow-chart", "属性读取失败与空值的分叉",
            "让读者看到拿不到就报错而不是给默认值，从而理解为什么不伪装成功"),
          ("state-diff", "改配置前后Property的回显差异",
            "让读者看到有的字段要重建索引才变，从而理解热更新为什么不覆盖全部参数")]),

        ("BulkInsert分块与提交语义",
         "批量写入时开发者选 BulkInsert 或 BulkInsertCommit，前者只存不建、后者存完立刻建",
         [("flow-chart", "两种批量接口在是否触发建图上的分叉",
            "让读者看到所存与所建是两步，从而理解为什么批量导入要用不带 Commit 的那个"),
          ("array-segments", "bulkInsertChunkSize把大批次切块的布局",
            "让读者看到一次 RPC 内部按块推进，从而理解超大请求为什么不会被内存放大"),
          ("state-diff", "两种接口返回后agent侧索引代数与队列的差异",
            "让读者看到代数不变与代数加一，从而理解什么时候该在最后统一建一次")]),

        ("LinearSearch精确对照",
         "开发者可以用 LinearSearch 走全扫描做精确对照，量化图索引的召回损失",
         [("flow-chart", "线性搜索与图搜索的分派分叉",
            "让读者看到同一个 C 入口按 linear 标志分叉，从而理解精确模式不需要额外索引结构"),
          ("curve-plot", "epsilon放宽时图搜索耗时与召回向线性搜索靠拢的曲线",
            "让读者看到 epsilon 越大越接近精确，从而理解它是在换延迟"),
          ("matrix-grid", "size与结果数的对应矩阵",
            "让读者看到要几条给几条、库空时返回空，从而理解精确模式为什么也要处理空库")]),
    ]),

    ("F Faiss索引封装与训练", [
        ("Faiss的CGO封装与IVFPQ方法选择",
         "开发者用 Go 接口建 Faiss 索引，封装层按 methodType 选 IVFPQ 或二值索引并透传度量类型",
         [("arch-layers", "Go的Faiss接口到Capi到faiss库的分层图",
            "让读者看到 vald 只暴露七个方法，从而理解它的封装面比上游库窄得多"),
          ("matrix-grid", "methodType与度量类型的组合格",
            "让读者看到 IVFPQ 与二值各支持哪些度量，从而理解配错组合为什么会构造失败"),
          ("struct-layout", "faiss结构体里nlist/m/nbitsPerIdx字段布局",
            "让读者看到三个整型参数决定索引形态，从而理解为什么改它们必须重建索引")]),

        ("Faiss训练门槛与minPointsPerCentroid",
         "Faiss 要先训练才能加向量，vald 用「最大聚类数乘以每个聚类最少点数」当门槛自动决定何时训练",
         [("curve-plot", "累计向量数与训练门槛的关系曲线",
            "让读者看到门槛由 nlist 与 m 推出来，从而理解为什么参数越大越晚开始训练"),
          ("flow-chart", "未训练就缓存、够门槛才训练、训练完才加向量三条分叉",
            "让读者看到缓冲期向量先躺着，从而理解写入为什么不阻塞在建图上"),
          ("step-machine", "isTrained从false到true的推进与addVecs清空",
            "让读者看到训练成功才置真、加完才清缓冲，从而理解失败后为什么要能重试")]),

        ("addVecs缓冲与removeBuffered",
         "训练前写入的向量堆在缓冲里，删除时要能从缓冲里摘掉，否则会加进无主标签",
         [("array-segments", "addVecs平铺向量与addIds一一对应的分段布局",
            "让读者看到第 i 个 id 对应 dim 宽的一段，从而理解 swap-remove 怎么搬数据"),
          ("step-machine", "swap-remove把末尾元素搬到被删位置的推进",
            "让读者看到先换 id 再搬向量最后缩长度，从而理解为什么只改三处"),
          ("state-diff", "删除缓冲命中与未命中两种结果对比",
            "让读者看到命中就摘掉、未命中交给底层 Remove，从而理解两条删除路径的分界")]),

        ("searchK上界钳制与Cint回绕防护",
         "客户端给的 k 可能极大，封装层把它钳到索引规模与 int32 上界，并给 nprobe 兜一个默认值，避免一次分配炸掉内存",
         [("curve-plot", "请求k与实分配k的关系曲线",
            "让读者看到超过索引规模后恒定不变，从而理解为什么钳制不会改变结果"),
          ("flow-chart", "k超上界与库为空两条分叉",
            "让读者看到库空时按 1 算、其余按索引规模算，从而理解边界值怎么定"),
          ("matrix-grid", "k、索引规模、nq三者组合下的分配格",
            "让读者看到分配量是三者乘积，从而理解 k 为什么必须钳；同时看到 nprobe 取 0 时被抬到 1，从而理解探几个聚类桶是每次查询的最低开销")]),

        ("Faiss的SaveIndex与kvs落盘",
         "存索引时 Faiss 要把索引文件与 kvs 快照、训练状态一起写到目录，再切目录",
         [("timeline-gantt", "索引写、kvs写、元数据写在时间轴上的顺序",
            "让读者看到三份文件先后完成才切目录，从而理解缺一份为什么算未提交"),
          ("flow-chart", "kvs为空与不为空两条落盘分叉",
            "让读者看到空 kvs 跳过写文件，从而理解空索引的保存为什么几乎免费"),
          ("struct-layout", "Faiss索引目录里索引文件、kvs与时间戳文件的布局",
            "让读者看到与 NGT 目录结构对齐，从而理解 sidecar 为什么能一套备份逻辑覆盖两族")]),

        ("Faiss的CreateIndex两阶段",
         "Faiss 建索引同样先消费删除队列再消费插入队列，但插入要经过训练门槛才能落到索引",
         [("step-machine", "删除相、缓冲、训练、加向量四步推进",
            "让读者看到四个阶段各自的前置条件，从而理解一次建索引为什么可能只走前半段"),
          ("flow-chart", "训练未完成时跳过加向量但保留缓冲的分叉",
            "让读者看到缓冲不清空、下一轮继续，从而理解为什么小批量写不会卡住建图"),
          ("matrix-grid", "上下文已结束、已训练、缓冲非空的组合格",
            "让读者看到三种条件下各自的动作，从而理解提前返回与继续完成的分界")]),

        ("Faiss与NGT的接口对照",
         "两族 agent 对上层暴露同一套服务方法，运维换索引后端不需要改编排",
         [("matrix-grid", "两族agent在服务方法上的对照矩阵",
            "让读者看到只有 CreateIndex 签名不同、其余一致，从而理解上层为什么能无感切换"),
          ("arch-layers", "共享接口与两族实现的分层图",
            "让读者看到 NGT 有 InsertCommit 而 Faiss 没有，从而理解差异为什么被收敛在服务层"),
          ("state-diff", "同一批请求在两族agent上产生的落盘差异",
            "让读者看到文件形态不同、元数据结构统一，从而理解备份侧为什么只认目录")]),
    ]),

    ("G Sidecar备份与恢复", [
        ("sidecar observer监听索引目录",
         "索引一落盘 sidecar 就发现并触发备份，运维不用自己写定时任务打包",
         [("flow-chart", "文件写入事件、定时ticker、关闭前兜底三条触发分叉",
            "让读者看到三条路都汇到同一个备份请求，从而理解为什么不会漏掉最后一次落盘"),
          ("step-machine", "从watch目录到发起备份请求的推进",
            "让读者看到先判是不是元数据文件再决定备份，从而理解目录里哪些变化值得打包"),
          ("timeline-gantt", "写入、备份、下一次写入在时间轴上的间隔",
            "让读者看到备份是异步后台跑、不阻塞写，从而理解它为什么不会拖慢 agent")]),

        ("backup的tar管道与metadata前后stat",
         "备份时先记元数据修改时间、打包目录、再比一次，期间有文件变新就整次失败",
         [("sequence-diagram", "stat、tar管道、上传三段时序",
            "让读者看到 pipe 把打包与上传接起来、失败先取消再关 writer，从而理解半截对象怎么被避免"),
          ("flow-chart", "文件比元数据新、元数据校验失败两条拒绝分叉",
            "让读者看到两种检查各挡一类并发写，从而理解为什么一次检查不够"),
          ("state-diff", "备份前后对象存储里对象的存在与完整性对比",
            "让读者看到失败不提交、成功才覆盖上一份，从而理解最后一份好备份为什么不会丢")]),

        ("storage抽象与压缩编码链",
         "备份写对象存储前可选做压缩，gob/gzip/lz4/zstd 四选一，读写两侧要对称",
         [("arch-layers", "storage抽象到S3与cloudstorage两种实现的分层图",
            "让读者看到上层只依赖 Reader/Writer，从而理解换存储为什么不用改备份逻辑"),
          ("flow-chart", "压缩算法为空与四选一的分叉",
            "让读者看到留空就不套压缩层，从而理解读写两侧为什么必须同配"),
          ("cache-hierarchy", "tar流经压缩器再到对象存储writer的层级",
            "让读者看到字节流单向流动、错误沿管道回传，从而理解关 writer 为什么等于提交")]),

        ("initcontainer的restorer恢复流程",
         "Pod 启动前 initcontainer 先从对象存储拉回索引，agent 起来时索引已经在盘上",
         [("sequence-diagram", "initcontainer从拉取到解包到交给agent的时序",
            "让读者看到恢复在 agent 启动之前完成，从而理解 readiness 为什么能准"),
          ("flow-chart", "对象不存在、解包失败、成功三条分叉",
            "让读者看到不存在算正常空启动，从而理解首次部署为什么不会卡住"),
          ("step-machine", "restore带退避重试的推进",
            "让读者看到失败按退避再来、成功才返回，从而理解冷启动为什么能扛住对象存储抖动")]),

        ("backup hook生命周期",
         "备份前后可以挂 hook，让使用方在打包前做准备、打包后做收尾",
         [("sequence-diagram", "BeforeProcess到打包再到AfterProcess的时序",
            "让读者看到前置 hook 能换掉上下文、后置 hook 在备份收尾时跑，从而理解扩展点为什么成对存在"),
          ("flow-chart", "前置hook报错与备份本身失败两条中止分叉",
            "让读者看到前置失败整次备份不开始、后置失败会影响结果，从而理解两类失败为什么分开处理"),
          ("matrix-grid", "hook阶段与能做的事的对应矩阵",
            "让读者看到前置能改上下文、后置只能观察结果，从而理解两种签名为什么要不一样")]),

        ("blobstorage构造S3与cloudstorage",
         "同一份配置可以选原生 S3 或通用云存储 URL，sidecar 按类型构造对应的桶",
         [("flow-chart", "存储类型判定的分叉与非法类型报错",
            "让读者看到两种实现各自构造 session 与 urlopener，从而理解配置错为什么立刻失败"),
          ("arch-layers", "blobstorage到桶实现再到SDK的分层图",
            "让读者看到中间还有一层桶接口，从而理解上层为什么不感知签名与分片"),
          ("matrix-grid", "存储类型与必填配置项的对应矩阵",
            "让读者看到 S3 要 session、cloudstorage 要 URL，从而理解两套配置为什么不能混填")]),

        ("sidecar关闭前最终备份",
         "Pod 被删或重启时 sidecar 在停止阶段盯着元数据事件与写入静默期，安静下来才打最后一次包",
         [("step-machine", "PreStop到最终备份到退出的推进",
            "让读者看到停止阶段先等写入静默再备份再关存储，从而理解滚动发布为什么不会丢最新索引"),
          ("flow-chart", "元数据事件到达与静默超时两条触发分叉",
            "让读者看到两条路都汇到同一个 backup，从而理解为什么不用轮询目录"),
          ("timeline-gantt", "关闭信号、静默窗口、备份、进程退出四者在时间轴上的先后",
            "让读者看到退出被推迟到备份结束，从而理解停机时间怎么估")]),
    ]),

    ("H Filter网关与元数据存储", [
        ("ingress过滤器向量化与改写",
         "开发者传原始对象而不是向量，filter 网关先调向量化服务把对象变成向量再转发",
         [("sequence-diagram", "filter网关到向量化服务再到lb网关的时序",
            "让读者看到向量在网关侧生成、后续链路只认向量，从而理解接入层与检索层怎么解耦"),
          ("flow-chart", "目标是空向量、过滤器不可用、向量化失败三条分叉",
            "让读者看到不可用返回 Unavailable、失败返回 Internal，从而理解客户端该重试还是该改请求"),
          ("state-diff", "改写前后请求体里vector字段的差异",
            "让读者看到原对象被换成向量、其余字段保留，从而理解为什么调用方还能带配置")]),

        ("egress过滤器距离改写",
         "检索结果返回前 filter 网关逐条过 egress 过滤器，把距离改成业务侧想要的分数",
         [("array-segments", "结果数组逐条改写与释放目标的分段图",
            "让读者看到每条结果都要过一次远程调用、结束时才统一释放目标，从而理解改写为什么是逐条而不是整批"),
          ("flow-chart", "没有配置过滤器时直接放行的分叉",
            "让读者看到零配置就零开销，从而理解这条链路为什么默认不拖慢检索"),
          ("sequence-diagram", "结果逐条过过滤器的时序与连接复用",
            "让读者看到连接从动态池借出再归还，从而理解高并发下为什么不会每次重连")]),

        ("dyntarget请求派生目标的引用计数",
         "过滤器地址可以由请求临时指定，网关按引用计数管理这些临时连接，用完延后断开",
         [("struct-layout", "Pool里dyn映射与dynamicTarget的字段布局",
            "让读者看到引用计数、代号与延迟断开定时器三者齐全，从而理解临时连接怎么不泄漏"),
          ("step-machine", "Acquire加引用到Release调度断开的推进",
            "让读者看到借出取消待断开、归零才排定时器，从而理解为什么不会断开还在用的连接"),
          ("timeline-gantt", "空闲超时窗口内多次借还在时间轴上的重叠",
            "让读者看到窗口内的再次借会撤销断开，从而理解频繁请求下连接为什么保持热")]),

        ("filter网关的RPC家族",
         "filter 网关对检索、写入、对象读取都提供带过滤的版本，且各自有流式与批量形态",
         [("matrix-grid", "RPC家族与是否带Object前缀的对照矩阵",
            "让读者看到 Search 与 SearchObject 分开两套，从而理解向量化只发生在 Object 那一套"),
          ("arch-layers", "filter网关与lb网关的串联层次",
            "让读者看到 filter 在前、lb 在后，从而理解为什么过滤失败不必进检索"),
          ("flow-chart", "流式与批量两条路径在错误处理上的分叉",
            "让读者看到流式按条回错、批量整体回错，从而理解客户端该怎么选")]),

        ("Redis键值客户端",
         "元数据可以放 Redis，客户端按配置在单机、哨兵、集群三种拓扑里选一种建连，并可挂调用钩子",
         [("arch-layers", "kvs接口到Redis实现的分层图",
            "让读者看到上层只认 Get/Set/Delete 等动作，从而理解换 bbolt 为什么不用改编排"),
          ("flow-chart", "单机、哨兵、集群三种拓扑的构造分叉",
            "让读者看到哨兵走 failover 客户端、集群走 cluster 客户端，从而理解同一份配置为什么能覆盖三种部署"),
          ("struct-layout", "Redis客户端里连接、钩子与集群槽函数的字段布局",
            "让读者看到钩子挂在调用链上、槽函数可外部注入，从而理解指标与追踪是怎么接进来的")]),

        ("bbolt与pogreb嵌入式键值",
         "单机部署时元数据可以落本地文件，bbolt 走桶加事务、pogreb 走追加式数据文件，各有一套实现",
         [("matrix-grid", "两种嵌入式引擎在读写语义上的对照矩阵",
            "让读者看到 bbolt 的桶事务与 pogreb 的追加写各占一格，从而理解为什么提供两种而不是一种"),
          ("cache-hierarchy", "数据文件与页缓存之间的层级",
            "让读者看到读写经引擎缓冲、落盘时机由引擎决定，从而理解两种实现的延迟特征差异"),
          ("flow-chart", "打开时创建桶与直接打开数据文件两条分叉",
            "让读者看到 bbolt 要先建桶、pogreb 打开即用，从而理解首次启动为什么不用预建文件")]),

        ("Cassandra与MySQL后端实现",
         "元数据后端除了键值与嵌入式引擎，仓库里还留了 Cassandra 与 MySQL 两套实现：配置层把一份 yaml 翻成会话/连接选项",
         [("matrix-grid", "两种后端支持的操作对照矩阵",
            "让读者看到 MySQL 多了向量表与 pod IP 表、Cassandra 多了语句构造器，从而理解两者面向的表结构不同"),
          ("flow-chart", "配置Bind到Opts再到客户端构造的两段分叉",
            "让读者看到 yaml 先被 Bind 填默认再被翻成选项，从而理解改配置为什么不用改代码"),
          ("struct-layout", "语句构造器与参数绑定的字段布局",
            "让读者看到列名与值分开传、事务里成对写两张表，从而理解为什么能复用同一套构造器")]),

        ("metadata文件原子写",
         "agent 落盘时把元数据单独写成一份文件，先写临时、同步内容、再改名，读到的要么旧要么新",
         [("step-machine", "写临时文件、同步内容、改名、同步目录的推进",
            "让读者看到改名才是提交点、目录同步失败只记警告，从而理解掉电后为什么会回落到旧元数据而不是坏文件"),
          ("flow-chart", "加载时文件缺失与内容非法两条分叉",
            "让读者看到缺失按空处理、非法按损坏处理，从而理解 agent 为什么要备份坏索引"),
          ("state-diff", "写元数据前后目录里条目与文件大小的变化",
            "让读者看到旧文件被改名替换、目录 mtime 变化，从而理解 sidecar 为什么盯 mtime")]),
    ]),

    ("I gRPC传输与服务器", [
        ("gRPC多目标客户端与扇形广播",
         "网关一个客户端对象管住所有 agent 连接，按地址并发扇出并汇总每个目标的错误",
         [("arch-layers", "客户端到连接池到单连接的层次图",
            "让读者看到地址级错误与连接级错误在不同层收口，从而理解汇总为什么能按地址归类"),
          ("flow-chart", "批量扇出与逐个有序遍历两条路径的分叉",
            "让读者看到批量走槽位、有序走队列，从而理解两种遍历为什么语义不同"),
          ("sequence-diagram", "一次RangeConcurrent在多个连接上的并发时序",
            "让读者看到并发度受控、单目标失败不影响其他，从而理解扇出为什么不会雪崩")]),

        ("连接池槽位与健康重连",
         "每条目标地址对应一组连接槽位，探活失败就换槽，避免一次抖动打挂整条链路",
         [("struct-layout", "pool里slots原子指针数组与poolConn的布局",
            "让读者看到槽位是原子指针、状态由 watch 维护，从而理解无锁取连接怎么做到"),
          ("step-machine", "从取健康连接到发现不健康再到重连的推进",
            "让读者看到不健康会触发 refresh、失败则退避，从而理解抖动时为什么只影响一条槽"),
          ("curve-plot", "池大小与并发吞吐、内存占用的取舍曲线",
            "让读者看到池越大越扛并发也越占资源，从而理解默认大小是怎么来的")]),

        ("RangeConcurrent与RangeSliceConcurrent",
         "广播时可以选择打全部目标，也可以只打从某个偏移开始的若干目标，后者是子集路由的基础",
         [("array-segments", "addrs数组按offset与count切片的分段图",
            "让读者看到切片会跨界回绕，从而理解轮转偏移为什么能均摊"),
          ("flow-chart", "特征为读副本客户端时退回全量的分叉",
            "让读者看到读副本客户端不按 pod IP 匹配，从而理解为什么这里要放弃切片"),
          ("matrix-grid", "count、len(addrs)、offset的组合格",
            "让读者看到 count 被夹到不超过总数、offset 取模，从而理解越界参数怎么收敛")]),

        ("自定义CodecV2与缓冲池",
         "高吞吐场景下序列化本身是开销，vald 注册自己的 codec 并按大小分级复用缓冲",
         [("cache-hierarchy", "分级缓冲池到编解码到网络写出的层级",
            "让读者看到缓冲按尺寸档位借还，从而理解消息大小分布为什么影响命中率"),
          ("flow-chart", "支持自定义编码的消息与回落到通用codec的分叉",
            "让读者看到只有部分消息走快路径，从而理解兼容性怎么保"),
          ("struct-layout", "Codec结构里fallback与池的字段布局",
            "让读者看到快路径与兜底路径并存，从而理解为什么能逐步铺开")]),

        ("双向流处理与并发上限",
         "流式接口上客户端可以边发边收，服务端按条并发处理并保序回写",
         [("sequence-diagram", "流上收发与并发处理的时序",
            "让读者看到读一条起一个任务、结果按序写出，从而理解流式为什么比批量省连接"),
          ("timeline-gantt", "多个流任务的并发窗口与上限",
            "让读者看到并发受信号量约束、超出则等待，从而理解背压从哪里来"),
          ("flow-chart", "客户端半关闭与上下文结束两条分叉",
            "让读者看到半关闭只是不再收新条目，从而理解收尾为什么能优雅")]),

        ("状态包装与错误详情",
         "每个 RPC 的错误都带请求 id、资源类型与字段违规说明，客户端能直接定位是哪个参数错",
         [("struct-layout", "Status里详情链的结构布局",
            "让读者看到 RequestInfo/ResourceInfo/BadRequest 三类详情并列，从而理解错误体为什么这么大"),
          ("flow-chart", "按错误类型选包装函数的分叉",
            "让读者看到包装函数与 gRPC 码一一对应，从而理解为什么不用手写码值"),
          ("matrix-grid", "错误场景与详情组合的对照矩阵",
            "让读者看到维度错带字段违规、不可达带资源信息，从而理解排查时该看哪一段")]),

        ("熔断三态与半开探测",
         "某个 agent 连续失败到阈值就熔断，之后按超时切到半开、只放一半请求试探，成功率够才全开",
         [("step-machine", "关闭到打开再到半开最后回归关闭的状态推进",
            "让读者看到打开有到期时间、半开按样本数与错误率决定去留，从而理解它为什么能自愈"),
          ("curve-plot", "错误率阈值与样本数对熔断触发时机的取舍曲线",
            "让读者看到阈值越低越敏感也越易误熔，从而理解最小采样数为什么必须配"),
          ("matrix-grid", "关闭态、打开态与半开态各自的判定条件格",
            "让读者看到关闭与半开用两套 Tripper、打开态直接拒绝，从而理解为什么要两套阈值；同时看到半开按调用序号的奇偶拒掉一半，从而理解试探流量怎么被限流")]),

        ("退避重试与抖动",
         "失败重试不是固定间隔，而是按因子放大并加抖动，避免所有客户端同时重试",
         [("curve-plot", "重试次数与等待时长的指数上升曲线",
            "让读者看到等待按因子增长并封顶，从而理解上限参数的作用"),
          ("flow-chart", "上下文提前结束与达到最大重试两条退出分叉",
            "让读者看到 ctx 优先于重试次数，从而理解超时为什么能压住重试"),
          ("timeline-gantt", "多个客户端带抖动的重试时刻分布",
            "让读者看到抖动把重试摊开，从而理解为什么要随机而非严格指数")]),
    ]),

    ("J 平台配置可观测与Operator", [
        ("配置加载与Bind默认值",
         "每个服务读自己的 yaml，缺项由 Bind 填默认值，配错在启动期就报错而不是运行期",
         [("flow-chart", "读取失败、Bind失败、校验失败三条启动期分叉",
            "让读者看到三类错误都在启动前抛出，从而理解为什么不用运行期兜底"),
          ("struct-layout", "配置结构里内联GlobalConfig与各段配置的布局",
            "让读者看到全局段被内联、各服务段并列，从而理解一份文件怎么服务多个进程"),
          ("matrix-grid", "配置项与生效层的对照矩阵",
            "让读者看到有的项要重启、有的能热更，从而理解哪些改动需要滚动发布")]),

        ("starter多服务器装配",
         "一个进程可以同时开 gRPC、REST、健康检查与指标端口，starter 负责按配置拼起来",
         [("arch-layers", "starter到各类服务器的装配层次图",
            "让读者看到每类服务器各自注册 handler 与拦截器，从而理解端口是怎么分出来的"),
          ("sequence-diagram", "启动到各服务器ListenAndServe再到优雅关闭的时序",
            "让读者看到关闭顺序与服务依赖一致，从而理解为什么先关入口再关依赖"),
          ("flow-chart", "某种模式未配置时跳过的分叉",
            "让读者看到缺配置就不起对应端口，从而理解最小部署能省掉哪些")]),

        ("OTLP可观测导出",
         "服务和 agent 都把指标与追踪按 OTLP 导出，采集侧不需要埋点适配",
         [("arch-layers", "指标注册到view再到exporter的分层图",
            "让读者看到采集与导出分离，从而理解换后端为什么不改业务代码"),
          ("flow-chart", "未启用可观测时的空实现分叉",
            "让读者看到关闭时走空对象，从而理解为什么关掉不拖性能"),
          ("timeline-gantt", "周期性导出与业务线程的时间轴关系",
            "让读者看到导出在后台周期跑，从而理解它对延迟的影响面")]),

        ("metrics view与内存分布",
         "运维能按 agent、网关、索引作业分别看指标，指标定义按组件分文件注册",
         [("matrix-grid", "指标组与组件目录的对照矩阵",
            "让读者看到 agent/core/ngt 与 gateway/lb 各有自己的指标文件，从而理解扩展指标的落点"),
          ("struct-layout", "View定义里名称、描述与聚合的布局",
            "让读者看到分位数与直方图靠 view 描述，从而理解同一指标为什么能有多种视图"),
          ("curve-plot", "直方图桶边界与观测分布的关系曲线",
            "让读者看到桶边界选偏了分位数就不准，从而理解桶为什么按业务量级定")]),

        ("worker任务循环与并发上限",
         "后台任务走统一 worker：任务先进带缓冲的队列，循环按并发上限取出去跑，报错只上报不中断循环",
         [("step-machine", "从占并发槽到取队列入队任务再到释放槽的推进",
            "让读者看到槽位先占后取，从而理解为什么不会超发；同时看到队列长度连试几次仍取不到就报 ErrJobFuncNotFound，从而理解空队列为什么不会无限等"),
          ("flow-chart", "任务报错与队列关闭两条分叉",
            "让读者看到报错只发错误通道、循环继续，从而理解单个任务失败为什么不拖垮整批"),
          ("timeline-gantt", "并发上限内多个任务的重叠与等待",
            "让读者看到满槽时循环阻塞在取槽，从而理解背压怎么形成")]),

        ("errgroup工作池扇出",
         "批量广播时用工作池把任务派到固定数量的槽上跑，避免为每个目标起一个 goroutine",
         [("arch-layers", "FanOut到分片到槽位的层次图",
            "让读者看到任务按位分配到槽、槽内串行，从而理解 goroutine 数为什么可控"),
          ("step-machine", "槽位停放与回收器唤醒的推进",
            "让读者看到空闲槽被标记停放、有活再唤醒，从而理解空闲期开销为什么低"),
          ("curve-plot", "槽数与扇出规模对总耗时的影响曲线",
            "让读者看到槽太少排队、太多抢核，从而理解默认并发怎么定")]),

        ("ValdOperatorRelease的阶段推进",
         "运维声明一个 ValdOperatorRelease，operator 按阶段判断集群与子资源是否就绪再推进",
         [("step-machine", "从等待集群创建到等待子资源再到完成的推进",
            "让读者看到每个阶段独立判定、失败回退到上一阶段，从而理解状态机为什么可重入"),
          ("flow-chart", "阶段就绪、未就绪、失败三条分叉",
            "让读者看到未就绪只 requeue 不算失败，从而理解为什么不把慢当错"),
          ("matrix-grid", "阶段与Condition类型的对照矩阵",
            "让读者看到条件类型与阶段同名，从而理解 kubectl 看到的进度从哪来")]),

        ("泛型协调器与字段索引",
         "discoverer 与 operator 复用同一套泛型协调器，只换资源类型、字段索引函数与重排间隔",
         [("arch-layers", "泛型列表协调器与对象协调器的分层图",
            "让读者看到两者共用基类、差异靠选项注入，从而理解新增一种资源要写多少代码"),
          ("flow-chart", "列表型把所有事件映射成同一个请求、对象型按对象逐个触发的分叉",
            "让读者看到列表型只让队列合并出一次全量 List，从而理解为什么不做成每个对象一次协调"),
          ("struct-layout", "协调器选项里namespace、labels、字段索引与三个重排间隔的布局",
            "让读者看到过滤条件与重排间隔全在选项里，从而理解为什么不用改协调器本体")]),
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
        print(f"  {name:<28}{len(items):>3} 页 {n:>3} 图  {n/len(items):.1f} 图/页")

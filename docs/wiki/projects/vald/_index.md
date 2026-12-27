---
project: vald
page_type: overview
display_name: Vald
repo: https://github.com/vdaas/vald
license: Apache-2.0
language: Go
stars: 1736
stars_as_of: 2026-11-23
refs:
  - path: internal/core/algorithm/ngt/ngt.go
    symbols: [NGT, searchInto, SearchValidatedInto]
  - path: pkg/gateway/lb/handler/grpc/aggregation.go
    symbols: [Aggregator, aggregationSearch, executeSearchBroadcast]
  - path: pkg/agent/sidecar/service/observer/observer.go
    symbols: [observer, backup, indexDir]
---
## 一句话职责

云原生分布式向量搜索引擎：agent 管图索引，gateway 管分发聚合，discoverer 从 K8s 找节点，sidecar 管备份恢复。

## 机制是什么

**Vald 的价值在「把 ANN 搜索拆成完全解耦的四层」**：**索引执行层（agent）**、**请求接入与合并层（gateway/lb、filter、mirror）**、**集群拓扑层（discoverer + K8s）**、**生命周期层（index manager / index job / sidecar）**。

**第一个独有面是「agent 索引后端的双实现」**：**NGT 图索引与 Faiss IVFPQ 量化索引共享同一个 gRPC 服务形状**（`Insert`/`Search`/`CreateIndex`/`SaveIndex`），**换后端不改网关**。NGT 侧用 vqueue 把「先删后插」的增量提交按时间戳最新者胜应用到图，**并支持 copy-on-write 保存与损坏索引备份轮转**。

**第二个独有面是「搜索聚合的法定人数与两波广播」**：**`searchSubsetCount` 先只问 `agents - replica + 1` 个 agent**，**结果不够或失败才回退到剩余地址**；**quorum 达成后 grace 期取消其余调用**。**四种 Aggregator**（标准堆 / 配对堆 / 切片 / 池化切片）可按负载切换。

**第三个独有面是「sidecar 备份的一致性协议」**：**备份前后两次 `os.Stat(metadata.json)` 比较**（ SameFile + ModTime + Size），**tar 写入经 io.Pipe 流式上传**，**失败先取消 writer context 再 Close，绝不把部分对象提交覆盖上一次好备份**。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：

**A 索引后端（2 篇）**、**B 网关与负载均衡（2 篇）**、**C 索引管理与作业（2 篇）**、**D 发现与元数据（2 篇）**、**E 数据通路增强（2 篇）**。

**A 组讲「向量怎么变成索引」。** NGT 那一篇讲 **`searchInto` 的栈上固定数组快路径**（`stackSearchResultCap`）、**`GetGraphStatistics` 用 singleflight 合并并发统计请求**、**`createIndexLocked` 的 RangePopDelete → RangePopInsert → core.CreateIndex 三段式**与**时间戳最新者胜**。Faiss 那一篇讲 **`Train`/`Add`/`Search` 的 CGO 边界校验**、`toSearchResult` 遇 `-1` 标签停止、**IVFPQ + InnerProduct/L2**、**zstd 包 gob 的两级压缩**。

**B 组讲「请求怎么分发与合并」。** 搜索聚合那一篇讲 **`aggregationSearch` 的 quorum 提前取消与 grace 定时器**、**`searchSubsetCount` 子集广播 + `BroadCastSlice` 回退**、**`DistPayload` 用 float64 排序且 `rankable` 跳过 NaN**、**四种 Aggregator 的 `Send`/`Result` 契约**。网关广播那一篇讲 **`BroadCast`/`DoMulti`/`NextRotateOffset` 地址轮转**、`broadCastWith` 的回调与 carrier 池化、**mirror 的 `registers` 注册与自地址过滤**。

**C 组讲「索引生命周期谁触发」。** 索引管理器那一篇讲 **四个 ticker（普通/强制 CreateIndex、普通/强制 SaveIndex）**、`saveOnTick` 的 `mu.TryLock` 让强制保存快速重试、**loadInfos 刷新未提交计数**。索引作业那一篇讲 **独立 job 的 `doCreateIndex` 通过 `OrderedRangeConcurrent` 并发打 agent**、**corrector 的 oversupply/shortage/timestamp 三类副本校正**与 targets 汇总。

**D 组讲「集群状态从哪来」。** Discoverer 那一篇讲 **`refreshSnapshots` 每 tick 重建四类快照并三个 goroutine 并行排序**、**`responseNode`/`responsePod` 只读浅拷贝避免并发写共享切片**。元数据那一篇讲 **`Store` 的临时文件 + rename + syncDir 原子落盘**、**Redis 集群客户端与 Cassandra Query/Select/Batch 适配**。

**E 组讲「数据通路增强」。** Sidecar 备份那一篇讲 **metadata 前后 stat 防混合索引代次**、**errSaveInProgress 检测仍在保存的文件**、**restorer 的 tar-slip 路径逃逸防护与失败清理**。过滤链那一篇讲 **ingress/egress 目标地址合并与 `filterAddrs`**、**errgroup 信号量的有界 fan-out、`limit==1` 时内联执行**。

- **v2 新增**：[`f01-search.md`](f01-search.md) —— Search 广播聚合全流程：num 按副本覆盖率缩成 fnum、两波 BroadCastSlice 与四种聚合器的合并时机
- **v2 新增**：[`f02-search-subset-fallback.md`](f02-search-subset-fallback.md) —— 子集路由与两波回退：首波 agents-replica+1、缺口才用 READ_PRIMARY 补波、三套错误分类各管一段
- **v2 新增**：[`f03-search-quorum-early-stop.md`](f03-search-quorum-early-stop.md) —— 法定人数提前终止：answered 计满才挂 grace 定时器、只取消广播子 context、取消不算失败
- **v2 新增**：[`f04-std-aggregator-distance-bound.md`](f04-std-aggregator-distance-bound.md) —— 标准聚合器：有序结果数组 + Float64bits 原子上界、锁外整包剪枝、二分插入搬移

- **v2 新增**：[`f05-pairing-heap-merge.md`](f05-pairing-heap-merge.md) —— 配对堆聚合器：数组式左孩子右兄弟堆、换根加成对归并、filled 原子位把快筛挡在锁外

- **v2 新增**：[`f06-slice-pool-aggregator.md`](f06-slice-pool-aggregator.md) —— 切片与池化切片聚合器：Send 只追加、Result 才 dedupSortByID 稳定排序截断，池化版本借还切片

- **v2 新增**：[`f07-calculate-num-ratio.md`](f07-calculate-num-ratio.md) —— calculateNum 按 ratio 调转发 k：覆盖率下界 ceil(num×replica/agents)、ratio 插值减一、缺省与显式零分叉
- **v2 新增**：[`f08-bcwrite-fixed-targets.md`](f08-bcwrite-fixed-targets.md) —— 写广播固定目标集：入口拍 targets、callback 记 ran、收尾给未达地址补 Unavailable，读写汇总分家
- **v2 新增**：[`f09-domulti-rotate-offset.md`](f09-domulti-rotate-offset.md) —— DoMulti 多播与轮转偏移：num 夹到 [0,agents]、NextRotateOffset 轮转起点、首轮并发不够再顺序补打
- **v2 新增**：[`f10-broadcast-first-hit-cancel.md`](f10-broadcast-first-hit-cancel.md) —— broadcastFirst 首个命中即取消：hasHit.Swap 抢写权并 cancel 其余、覆盖两波用 READ_PRIMARY 补间隙、结果无锁单写者

- **v2 新增**：[`f11-search-by-id-fallback.md`](f11-search-by-id-fallback.md) —— SearchByID 回退：先 getObject 取向量走普通 Search，取不到且请求仍活着才退回 agent 侧 SearchByID

- **v2 新增**：[`f12-update-delete-then-insert.md`](f12-update-delete-then-insert.md) —— Update 删后插入：同一时间戳删旧、加一插新压住删除队列、副本不足时 DoMulti 补插

- **v2 新增**：[`f13-insert-partial-failure-summary.md`](f13-insert-partial-failure-summary.md) —— 写路径部分失败汇总：成功与已存在都进 locs、错误按目标记入 map，按落点数决定成功或部分写

- **v2 新增**：[`f14-snapshot-refresh-watch.md`](f14-snapshot-refresh-watch.md) —— K8s watch 到四张快照表：内部 sync.Map 收事件、每 tick 全量重建并并发排序后原子发布，读请求永远看到一致快照

- **v2 新增**：[`f15-snapshot-query-copy-boundary.md`](f15-snapshot-query-copy-boundary.md) —— 四张快照表的查询语义：node/namespace/name 组合过滤逐级收窄走对应索引，responsePod/responseNode 响应专用拷贝隔离共享快照

- **v2 新增**：[`f16-by-memory-usage-sort.md`](f16-by-memory-usage-sort.md) —— byMemoryUsage 按 metrics usage 升序：三 goroutine 并发排序三张快照、metrics 缺失与命名空间不匹配时零值丢弃、客户端按同键跨节点轮转

- **v2 新增**：[`f17-response-pod-strip-nodes.md`](f17-response-pod-strip-nodes.md) —— responsePod 响应专用拷贝：leaf 共享、嵌套切断，stripResponsePodNodes 只在 node 作用域剥离

- **v2 新增**：[`f18-discoverer-singleflight.md`](f18-discoverer-singleflight.md) —— discoverer gRPC singleflight：按请求键合并同键并发、shared 才 CloneVT、错误分三类返回

- **v2 新增**：[`f90-grpc-range-concurrent-scope.md`](f90-grpc-range-concurrent-scope.md) —— RangeConcurrent 与 RangeSliceConcurrent：快照或地址环窗、单并发与中间限额分支，等待和取消不被当作远端提交回执
- **v2 新增**：[`f19-client-address-pool-dns.md`](f19-client-address-pool-dns.md) —— 客户端地址池：discoverer 主路径 + DNS 回退，atomic 池整体发布，disconnectOldAddrs 差量增删连接

- **v2 新增**：[`f20-indexer-tickers.md`](f20-indexer-tickers.md) —— Indexer 四 ticker 节奏：普通/强制建索引与存索引双档错峰，TryLock 失败短重试

- **v2 新增**：[`f21-min-uncommitted-skip.md`](f21-min-uncommitted-skip.md) —— minUncommitted 低水位跳过：建索引前先 loadInfos 刷新快照，逐 agent 比阈值，跳过的 agent 不建也不入队

- **v2 新增**：[`f22-should-save-list.md`](f22-should-save-list.md) —— shouldSaveList 待存队列：失败也入队、LoadAndDelete 出队、失败重排队，强制档全量覆盖
- **v2 新增**：[`f23-creation-index-job.md`](f23-creation-index-job.md) —— creation 索引创建作业：Job 逐 agent 打 CreateIndex，FailedPrecondition 跳过，Outcomes 汇总未达与失败
- **v2 新增**：[`f24-save-index-job.md`](f24-save-index-job.md) —— save 索引保存作业：Job 发空 payload 全量触发，agent 用 nocie/lastNocie 代数去重与失败回滚决定是否写盘
- **v2 新增**：[`f25-deletion-index-job.md`](f25-deletion-index-job.md) —— deletion 索引删除作业：按 ID 全集群 Remove，FailedPrecondition 与 NotFound 算跳过，账本汇总真实失败

- **v2 新增**：[`f26-correction-index-job.md`](f26-correction-index-job.md) —— correction 纠偏作业总览：按 agent 顺序流式读 id，对齐时间戳与副本数

- **v2 新增**：[`f27-shortage-replica-correction.md`](f27-shortage-replica-correction.md) —— correctShortage 补齐缺失副本：按差额往缺它的 agent 搬运向量，时间戳单独设

## 关键取舍

**Vald 最重要的取舍是「agent 后端可插拔、网关不感知索引算法」。** NGT 与 Faiss 实现同一服务接口，**换后端只换二进制与配置**。

**第二个取舍是「可用性优先于严格一致性」。** quorum 达成即可提前返回，**部分 agent 失败只记指标不阻塞整体结果**——**这是搜索系统对延迟的妥协**。

**第三个取舍是「持久化与上传解耦」。** sidecar 用管道边打包边传，**失败不覆盖上次好备份**，**用一次额外 stat 换一致性**。

**第四个取舍是「共享快照只读、写时复制」。** discoverer 发布快照后只读，**读请求拿浅拷贝**，**避免读写锁热路径**。

**与主核（多模态数据库内核）的关系**：**两者在「索引状态可见性」「配置来源可追溯」「执行路径可观测」「副作用原子性」「并行与背压」五个问题上同构**，*但成熟度差距明显*。**PG 有 `pg_index.indisvalid`、`pg_settings.source`、`EXPLAIN ANALYZE`、`VACUUM FULL`、`pg_locks`，vald 只有 metrics 与分散的日志**——**「系统当前处于什么状态、为什么这样、跑了什么」要能查询，是主核值得坚持的方向**。

**与 AI 工程的关系**：**agent 系统可直接借鉴五条**。*其一，**「后端可插拔」**——*检索器实现与编排解耦*。*其二，**「quorum + 提前终止」**——*多模型/多检索器投票要能容忍慢节点*。*其三，**「有界并行与背压」**——*errgroup 信号量限制 fan-out*。*其四，**「备份一致性窗口校验」**——*长事务导出要校验源未变*。*其五，**「输入验证前置」**——*NaN/Inf 在 CGO 边界前拦截*。

- **v2 新增**：[`f28-oversupply-replica-correction.md`](f28-oversupply-replica-correction.md) —— correctOversupply 裁多余副本：按地址顺序删、成功或 NotFound 才 diff++，删够即停不按时间戳挑

- **v2 新增**：[`f29-replica-correction-admission.md`](f29-replica-correction-admission.md) —— 副本纠偏准入：found、skipped、读取失败与主副本进度，先判证据再做纠偏

- **v2 新增**：[`f30-freshness-timestamp-correction.md`](f30-freshness-timestamp-correction.md) —— 时间戳纠偏：回源读最新对象，定向调用 UpdateTimestamp，按代理实际队列状态检查版本

- **v2 新增**：[`f31-exportation-stream-dedup.md`](f31-exportation-stream-dedup.md) —— exportation 导出作业：流式接收多副本，按 ID 分片加锁并只保留较新时间戳

- **v2 新增**：[`f32-readreplica-rotate.md`](f32-readreplica-rotate.md) —— readreplica 轮转：从快照派生新 PVC，重写 Deployment，再清理旧卷

- **v2 新增**：[`f33-rotation-job-operator.md`](f33-rotation-job-operator.md) —— 轮转作业协调器：按注解发现缺口，去重、限额再创建 Job

- **v2 新增**：[`f34-ngt-start-auto-index.md`](f34-ngt-start-auto-index.md) —— NGT 服务启动：随机延迟后的四路 ticker 与自动索引水位

- **v2 新增**：[`f35-vqueue-dual-queue.md`](f35-vqueue-dual-queue.md) —— vqueue 插入删除双队列：写请求先进两个内存队列，建图时才真正落地

- **v2 新增**：[`f36-newest-wins-timestamp.md`](f36-newest-wins-timestamp.md) —— newest-wins 时间戳判定：同一 uuid 的插入与删除谁新谁赢

- **v2 新增**：[`f37-bidi-sharded-mapping.md`](f37-bidi-sharded-mapping.md) —— bidi 双向映射：512 分片的 uuid↔oid 两张表，单把分片锁与时间戳更新
- **v2 新增**：[`f38-memstore-composite-view.md`](f38-memstore-composite-view.md) —— memstore 组合视图：把 kvs、插入队列与删除队列读成一份可见性判断

- **v2 新增**：[`f39-create-index-two-phases.md`](f39-create-index-two-phases.md) —— CreateIndex 的删除相与插入相：先消费墓碑，再插入，取消时保留可继续的边界

- **v2 新增**：[`f40-save-index-parallel-persistence.md`](f40-save-index-parallel-persistence.md) —— saveIndex 多路并发落盘：三路数据写完再提交元数据，按代次去重并在失败时回滚记录

- **v2 新增**：[`f41-copy-on-write-switch.md`](f41-copy-on-write-switch.md) —— Copy-on-Write 切换与目录交换：新索引写进临时目录后再改名，失败靠旧目录回滚

- **v2 新增**：[`f42-flush-and-regenerate.md`](f42-flush-and-regenerate.md) —— Flush 与索引重建：RegenerateIndexes 关掉内存映射、清掉磁盘目录、换上一个全新的 NGT 实例

- **v2 新增**：[`f43-read-replica-rejects-write.md`](f43-read-replica-rejects-write.md) —— read replica 只读拒绝：CreateIndex / SaveIndex / Flush 在服务层拒绝，其余写路径没有这道守卫

- **v2 新增**：[`f44-agent-grpc-search-error-mapping.md`](f44-agent-grpc-search-error-mapping.md) —— agent 搜索错误分类：Aborted 是索引状态，Internal 不限于 NGT 核心

- **v2 新增**：[`f45-agent-upsert-exists-then-write.md`](f45-agent-upsert-exists-then-write.md) —— agent Upsert 的先探后写：Exists 返回布尔值，路由、并发与时间戳各自决定结果
- **v2 新增**：[`f46-ngt-cgo-capi-boundary.md`](f46-ngt-cgo-capi-boundary.md) —— NGT 的 Cgo 边界：Go 的 ngt 管句柄与缓冲，CAPI 管图索引和对象存储
- **v2 新增**：[`f47-ngt-error-buffer-pool.md`](f47-ngt-error-buffer-pool.md) —— NGT 错误对象池：`epool` 借用、读出并清空，再归还；错误对象的销毁与池限制分开理解
- **v2 新增**：[`f48-search-into-buffer-stack.md`](f48-search-into-buffer-stack.md) —— NGT 检索复用：64 格内联数值数组、慢路结果集与调用方缓冲的边界，以及 agent 结果池的容量限制
- **v2 新增**：[`f49-ngt-graph-statistics.md`](f49-ngt-graph-statistics.md) —— NGT 图统计：度数分布与规模字段、singleflight 并发取数，以及 agent 缓存和网关合并的时效与口径
- **v2 新增**：[`f50-ngt-index-property.md`](f50-ngt-index-property.md) —— IndexProperty：读已加载图而非回显配置，区分空字符串与缺值，以及按实例归集
- **v2 新增**：[`f51-ngt-bulk-insert-commit.md`](f51-ngt-bulk-insert-commit.md) —— BulkInsert：按成功数分块建图并保存，核心返回值不是事务回执，区别于 agent 待建图队列
- **v2 新增**：[`f52-ngt-linear-search.md`](f52-ngt-linear-search.md) —— LinearSearch 精确对照：共同 C 包装按标志分派，区分空库与零结果，复用缓冲，召回须同版本实测
- **v2 新增**：[`f53-faiss-cgo-ivfpq.md`](f53-faiss-cgo-ivfpq.md) —— Faiss 的 Cgo 封装：窄接口、CAPI 方法分派、度量透传差异与句柄所有权
- **v2 新增**：[`f54-faiss-training-threshold.md`](f54-faiss-training-threshold.md) —— Faiss 训练门槛：max(nlist, 2^m)×39，首次 Train、失败保留与清理
- **v2 新增**：[`f55-faiss-add-buffer-swap.md`](f55-faiss-add-buffer-swap.md) —— addVecs 缓冲与 removeBuffered：分段对应、尾部交换、未命中才调底层 Remove
- **v2 新增**：[`f56-faiss-search-k-bounds.md`](f56-faiss-search-k-bounds.md) —— searchK 上界钳制：min(k, max(n,1), MaxInt32)，空库按 1 算，nprobe 零值补一
- **v2 新增**：[`f57-faiss-save-persist.md`](f57-faiss-save-persist.md) —— SaveIndex 落盘：索引与双 KVS 并发写出、metadata 后写、COW 下切目录才提交
- **v2 新增**：[`f58-faiss-create-index-gate.md`](f58-faiss-create-index-gate.md) —— CreateIndex 四段推进：删除、缓冲、训练门槛 max(nlist,2^m)×39、Add 清空；小批量只暂存
- **v2 新增**：[`f59-faiss-ngt-interface.md`](f59-faiss-ngt-interface.md) —— Faiss 与 NGT 接口对照：同一组 RPC 名下 handler 能力、入参翻译、错误映射与落盘布局的差异
- **v2 新增**：[`f60-sidecar-observer.md`](f60-sidecar-observer.md) —— sidecar observer：按 metadata.json 事件与定时检查触发备份，通道容量 1，关闭前另有兜底
- **v2 新增**：[`f61-backup-tar-pipeline.md`](f61-backup-tar-pipeline.md) —— backup 的 tar 管道：遍历前记元数据 stat，打包后比对；失败先取消写入器上下文，成功才 Close 提交
- **v2 新增**：[`f62-storage-abstraction-compression.md`](f62-storage-abstraction-compression.md) —— storage 抽象与压缩编码链：Reader/Writer 只谈流，默认 gzip，gob/gzip/lz4/zstd 四选一，读写两侧同配
- **v2 新增**：[`f63-initcontainer-restorer-restore.md`](f63-initcontainer-restorer-restore.md) —— initcontainer 的 restorer 恢复流程：先拉流解包到 watch_dir，失败清理本次写入并按退避重试，结束后自 SIGTERM 放行主容器
- **v2 新增**：[`f64-backup-hook-lifecycle.md`](f64-backup-hook-lifecycle.md) —— backup hook 生命周期：BeforeProcess 可替换上下文并中止备份主体，AfterProcess 只在 Close 成功后读结果，失败不撤销已提交对象
- **v2 新增**：[`f92-benchmark-recall-ledger-independent.md`](f92-benchmark-recall-ledger-independent.md) —— Benchmark Job 召回率：可选线性对照、双侧响应槽、有效前缀与去重命中
- **v2 新增**：[`f93-faiss-negative-label-prefix-result.md`](f93-faiss-negative-label-prefix-result.md) —— Faiss 搜索结果转换：在首个负标签处截取 Go 输出前缀，区分空结果与调用失败
- **v2 新增**：[`f94-recall-calc-prefix-membership.md`](f94-recall-calc-prefix-membership.md) —— 共享集合召回：有限前缀、参照 ID 映射、命中删除与条目分母
- **v2 新增**：[`f95-compress-vector-stream-two-interfaces.md`](f95-compress-vector-stream-two-interfaces.md) —— 向量压缩的四条实现：gob 在前压缩在后，字节接口必须显式收尾，流接口在关闭时合并两段责任
- **v2 新增**：[`f96-io-copier-ctx-wrappers.md`](f96-io-copier-ctx-wrappers.md) —— io 包装：拷贝先问整体转移能力、缓冲池化与容量门槛、上下文只查取消且在关闭时强制释放底层
- **v2 新增**：[`f97-generic-pool-victim-two-ring-chain.md`](f97-generic-pool-victim-two-ring-chain.md) —— 泛型对象池：private 槽、无锁环形队列的两端所有权、GC 两轮 victim 老化与清理链串联
- **v2 新增**：[`f98-thin-wrapper-packages-parse-semantics.md`](f98-thin-wrapper-packages-parse-semantics.md) —— 极薄收拢包：空串零值语义、errors.Join 两层错误、ParseWithDefault 的空串修正、类型别名与构造函数转发
- **v2 新增**：[`f99-compress-four-methods-two-uses.md`](f99-compress-four-methods-two-uses.md) —— 压缩接口四个方法的两类用法、默认选项在前、lz4 的 -1 映射、零拷贝向量判等
- **v2 新增**：[`f100-cache-duration-options-and-gache-factory.md`](f100-cache-duration-options-and-gache-factory.md) —— 函数式选项的三条静默退回规则、检查周期多一道非正校验、只认 gache 的类型枚举与唯一会报错的构造分支
- **v2 新增**：[`f101-vald-client-conn-cache-and-options.md`](f101-vald-client-conn-cache-and-options.md) —— ConnCache 的三支（空连接给哑客户端、命中不建、LoadOrCompute）与插入时的清理；WithAddrs 是追加、WithClient 非空才覆盖
- **v2 新增**：[`f103-circuitbreaker-tripper-rate.md`](f103-circuitbreaker-tripper-rate.md) —— 熔断跳闸条件：Tripper 接口、TripperFunc 适配器、NewRateTripper 按失败比例（fails+successes <= min 先不跳，否则 float32 比例 >= rate）；附 State 枚举与 String 的 default
- **v2 新增**：[`f64-backup-hook-lifecycle.md`](f64-backup-hook-lifecycle.md) —— backup 钩子生命周期：BeforeProcess 可替换上下文并短路整次备份，AfterProcess 只在写入器 Close 成功后运行、拿完整 Bytes 与时间，失败无法回滚已提交对象
- **v2 新增**：[`f113-sidecar-usecase-dispatch-and-backup-hook.md`](f113-sidecar-usecase-dispatch-and-backup-hook.md) —— sidecar 顶层 New 按 Mode 分派（INITCONTAINER / 兜底）与 BackupInfo、Hook 两钩子
- **v2 新增**：[`f114-config-client-meta-bind.md`](f114-config-client-meta-bind.md) —— config 的 Client 与 Meta 两段：Bind 里 nil 就 new、字符串走 GetActualValue、Host 非空就 JoinHostPort 进 Addrs
- **v2 新增**：[`f100-zstd-encoder-level-option.md`](f100-zstd-encoder-level-option.md) —— Vald 的 zstd.WithEncoderLevel：把 int 级别转成 zstd 选项
- **v2 新增**：[`f101-zstd-option-defaults.md`](f101-zstd-option-defaults.md) —— Vald 的 zstd_option.go：默认 gob 与级别 3、两个选项工厂
- **v2 新增**：[`f102-backup-manager-bind.md`](f102-backup-manager-bind.md) —— Vald 的 BackupManager.Bind：Client 有就 Bind、没有就 newGRPCClientConfig

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/core/algorithm/ngt/ngt.go` | `NGT` / `searchInto` | 图索引核心与快路径 |
| `internal/core/algorithm/faiss/faiss.go` | `Faiss` / `Train` / `toSearchResult` | 量化索引核心 |
| `pkg/gateway/lb/handler/grpc/aggregation.go` | `Aggregator` / `aggregationSearch` | 搜索聚合与 quorum |
| `pkg/gateway/lb/service/gateway.go` | `BroadCast` / `DoMulti` | 广播执行层 |
| `pkg/manager/index/service/indexer.go` | `createIndex` / `saveOnTick` | 周期调度 |
| `pkg/index/job/correction/service/corrector.go` | `correctShortage` / `correctOversupply` | 副本校正 |
| `pkg/discoverer/k8s/service/discover.go` | `refreshSnapshots` / `GetPods` | K8s 拓扑快照 |
| `pkg/agent/internal/metadata/metadata.go` | `Store` / `Load` | 原子元数据落盘 |
| `pkg/agent/sidecar/service/observer/observer.go` | `backup` / `indexDir` | 一致性备份 |
| `internal/sync/errgroup/group.go` | `SetLimit` / `TryGo` | 有界并行 |

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)
- [Vald 官方文档](https://vald.vdaas.org/)
- [NGT 图索引论文（arXiv:1607.00613）](https://arxiv.org/abs/1607.00613)
- [Faiss 论文（arXiv:1704.08384）](https://arxiv.org/abs/1704.08384)

## 与主核 / AI 的关系

Vald 与主核（多模态数据库内核）在五个核心问题上给出同构答案，但成熟度差距明显——这五个同构点恰好是本组 10 篇机制页的骨架。

**其一，索引状态可见性。** NGT 的 `IsIndexing`/`IsSaving`/`IsFlushing` 与 PG 的 `pg_index.indisvalid`/`pg_stat_activity.wait_event_type` 同构——「索引当前处于什么状态要能查」。

**其二，配置来源可追溯。** Vald 的 Helm values → config struct → functional option 三层同步，与 PG 的 `postgresql.conf` + `ALTER SYSTEM` + `pg_settings.source` 同构——「配置来自哪一层要能追溯」。

**其三，执行路径可观测。** quorum 决策与 Aggregator 选择只有 metrics/日志，与 `EXPLAIN ANALYZE` 的执行路径展示同构但弱得多。

**其四，副作用原子性。** metadata `Store` 的临时文件 + rename + syncDir，与 PG 的 WAL + `VACUUM FULL`/TOAST 的原子替换同构——「发布要原子、崩溃不留半成品」。

**其五，并行与背压。** errgroup 信号量 + `limit==1` 内联执行，与 PG 的并行 Hash Join worker 预算与 `pg_locks` 同构。

**但有一处成熟度差距值得警惕：「生命周期、配置来源、执行路径要能查询」。** PG 有 `pg_index.indisvalid`、`pg_settings.source`、`EXPLAIN ANALYZE`，vald 三者都只有日志与指标，没有统一查询面。

**对 AI 工程，五条机制直接可用。** 其一，「后端可插拔」：检索器实现与编排解耦。其二，「quorum + 提前终止」：多检索器投票容忍慢节点。其三，「有界并行与背压」：限制 agent fan-out。其四，「备份一致性窗口校验」：长导出要校验源未变。其五，「输入验证前置」：NaN/Inf 在 CGO 边界前拦截。

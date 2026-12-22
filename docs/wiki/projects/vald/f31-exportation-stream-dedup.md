---
project: vald
feature: exportation-stream-dedup
title: exportation 导出作业：流式接收多副本，按 ID 分片加锁并只保留较新时间戳
page_type: feature
schema_version: 2
refs:
  - path: pkg/index/job/exportation/service/exporter.go
    symbols: [Exporter, export, New, Start, doExportIndex, finalize, PreStop, storedVector, vmus, isUpsertVector]
  - path: pkg/index/job/exportation/service/options.go
    symbols: [WithStreamListConcurrency, WithIndexPath, WithKVSSyncInterval, WithKVSCompactionInterval, WithGateway]
  - path: pkg/index/job/exportation/usecase/exportation.go
    symbols: [run, New, Start, PreStop, SIGTERM]
  - path: internal/db/kvs/pogreb/pogreb.go
    symbols: [DB, New, Get, Set, Close]
  - path: pkg/agent/internal/memstore/data_manager.go
    symbols: [ListObjectFunc, GetObject]
  - path: internal/config/index_exporter.go
    symbols: [IndexExporter, Bind]
  - path: apis/grpc/v1/payload/payload.pb.go
    symbols: [Object_List_Request, Object_Vector, MarshalVT, UnmarshalVT]
---

# exportation 导出作业：流式接收多副本，按 ID 分片加锁并只保留较新时间戳

## 先讲个场景

运维想拿到全部向量的离线副本，既不希望先捞回一个由同一主键多份副本组成的列表，也不想在导出进程内常驻整张索引。导出作业向网关请求对象流，每收到一条就投给有界工作池；多个地址发来的同一个 ID 可能乱序到达。落盘前的旧值和新值不能交错比较，否则旧版本可能在后一个回调里覆盖新版本。当前实现用本地存储保存已接收对象，用按 ID 的锁保护“读旧值、辨别是否更新、写新值”这一步。这里的去重属于这次导出的选址与落盘，不是 `correctTimestamp` 的时间对齐，也不会把结果反向写回 agent。

## 一句话职责

`doExportIndex` 通过网关 `StreamListObject` 接收向量，把有效对象交由有界工作池；每个回调按 ID 的字符串哈希取锁，读本地 pogreb 中旧对象的序列化字节并较时间戳，只有首次到达或更大版本才写回。成功后关闭本地库并向自身发停止信号，供离线消费。

## 机制是什么

### 接收不只发生在落盘前

作业先从 `gateway.StreamListObject` 得到结果流，再自循环 `stream.Recv()`。只有向量非空且 ID 非空的响应才进入 `eg.Go`。工作池的限制决定有多少落盘任务被推进，但接收循环不一次收全再批处理。一个任务尚未完成，可能已经有其他 ID 的任务被接受；同一 ID 的下一条响应也要自己取到对应锁，因此存储中可能交替遇到不同版本的副本。

### 目的库不是远端集群的镜像

`New` 在 `indexPath` 下建立带 Unix 秒时间戳后缀的库名，通过 `pogreb.New` 打开。这是导出作业的写入目的地，独立于各 agent 的值和内存索引。客户端只读，最终输出是本地键值库中的二进制数据；本段代码没有给远端调用改对象、创建索引或同步写回的 RPC。

### 只靠最新时间戳做裁决

成功取出的 `storedBinary` 用 `UnmarshalVT` 恢复旧 `Object_Vector`；本地写入的数据则是对新对象 `MarshalVT` 的结果。是否写入由 `!ok || storedObjVec.GetTimestamp() < objVec.GetTimestamp()` 决定。首次到达允许时间戳为零的对象直接作为候选；已有条目时严格更大两种情况直接更新，相等或更旧不写。这一判断与远端按删除标记判断可见性不同，导出层没有另外过滤尚未提交的对象，也不查 grace 或删除时间是否比对象更新。

<figure class="wiki-viz" data-viz="vald-export-stream-sequence" data-kind="sequence-diagram" data-title="流式导出：一个 ID 从接收、分片加锁到本地写入"></figure>

## 数据结构长什么样

`export` 持有 `gateway vc.Client` 与 `storedVector pogreb.DB`，以及 `indexPath`、`streamListConcurrency`、两项后台周期。`storedVector` 的键是字符串 ID，值是被 `MarshalVT` 编成的字节；读出仍需 `UnmarshalVT`，不是一个随时可以直接按字段读取的 Go 对象表。它没有单独的时间戳列。比较新时间的工作就是先读旧字节并解码，再读取请求里的时间；写入连整个向量一起编码落库。

锁区是 `vmus [64]sync.Mutex`，另有 `vseed = maphash.MakeSeed()`。每条有效响应以 `maphash.String(vseed,id)` 加锁，再以 `% uint64(len(vmus))` 选择槽。换言之，映射到同一锁槽的 ID 都可能互相等待，不只是同一个 ID；不同槽则没有共同的这条锁。这里分的是运行期间的互斥，不是把不同 ID 分进 64 个库，也没有把某个 ID 独占存到某个数据库实例。实例创建时的 `vseed` 仅服务于本次导出过程。

`eg` 有 `streamListConcurrency` 上界，`errs` 留着局部接收、发送错误。每个 worker 至多贡献一个发送侧错误，外层接收充其量一条，因此容量以二倍并发数作预估：`streamListConcurrency*recvSendOps`。这个预估不限制实际错误积累；接收返回之前错误可能已因池中任务失败而被补入。

## 怎么实现的

### 边界处的流创建与取消

`doExportIndex` 先建立可取消的 `errgroup`，再在其子上下文 `egctx` 上派生 `context.WithCancelCause`。最终 `stream.Recv` 使用这个可取消上下文，而客户端同时带 `grpc.WaitForReady(true)`。当某个工作池发送出错时，导致 `egctx` 被取消，流也因相同祖先收到取消；外层收到终止返回值后不乱把它当作成功读完。如果错误发生在真正接收流时，例如网络流结束前出现异常，则外层记录错误并最终收束。读到预期 `io.EOF` 不记错误，而是走收尾；空响应或无效 ID 的响应被略去。

### 池内锁住读、比较、写整个序列

回调取得 `res.GetVector()`，按 ID 选出 `vmu` 并锁定；解锁由 defer 绑定。随后 `storedVector.Get` 找已有字节；无条目返回 false，非空错误直接返回，不被当成写成功。若有字节，先解码。只有决定更新才把新向量 `MarshalVT` 编码并 `Set`。`Set` 必须成功才继续；任何读写错误成为当前任务的结果，而不是伪装写入的缓存失败。锁跨越了读旧条目到写新条目的全段，所以两个同槽任务无法把它们各自的旧值交错写入。

<figure class="wiki-viz" data-viz="vald-export-version-flow" data-kind="flow-chart" data-title="本地去重：首次到达、较新覆盖、旧版本与失败分支"></figure>

### 并发、错误与最终状态

读取若干条对象不要求彼此按到达次序排队；任务数有上界，但不同锁槽可以并发执行本地读写。对同一个 ID 已写入 90 后，晚到时间 80 会读出 90、解码、比较后不写入。若 80 先到达，90 之后到达时就会覆盖，所以多个副本的任意网络到达次序能收敛到该次观察到的大版本，而不是到最后一个报文。等价时间不覆盖，内容未知时不从中任选新值。

<figure class="wiki-viz" data-viz="vald-export-shard-layout" data-kind="struct-layout" data-title="64 槽 ID 互斥区与私有持久 KV 的布局"></figure>

### 收尾时要看多个错误源

当读取结束时 `finalize` 调用 `eg.Wait()` 等任务收束，把等待结果中的错误也加入列表；再用 `errors.RemoveDuplicates` 和 `errors.Join` 合并。非空时解析为错误状态、记录 span，最后返回给 `Start`。本地写入是否成功不被仅有的读流结束状态覆盖：任务归还的错误在最终等待时被回收，不能只看本地库是否非空。

## 一次操作里数据怎么变

设本地库还空，一次流中的同 ID `a` 会先后得到时间戳 80 与 70。先到 80 的回调进工作池后按 `a` 定位并加锁，本地 `Get` 返回未命中，所以把 80 的向量编码写入。70 的回调可能已在外层被接收，但必须拿同一个锁；等前者解锁后再读库，解码看到 80；因为 80 不小于 70，不执行写。即使两者中间混入 ID `b`，`b` 若命中另一槽可以并行，本地状态和锁归属由实参 `a` 决定，不依赖 worker 的到达先后。

若先 70、后 80，首次写入 70，第二次命中旧值且 70 小于 80，随后把完整 80 对象覆盖到 `a` 键。两次均在函数返回时释放锁。数据库里表现是一条键的已存字节被替换，而不是保留两条副本。再收到同一 ID 的 80 只会读已存字节和比较，不空转写。若首次的写入失败，库中可能没有 `a`；同时错误在 `errs` 或 `eg.Wait()` 返回中留下，不能在最终报告时把空库误认为本来没有对象。

若两个不同 ID 落到同一槽，它们不一定存在版本冲突，但会共享互斥顺序；若槽不同，该数组不阻止它们并行。这个例子只说明一次接收期裁决。结束后没有第二个协调阶段再对本地数据做时间戳合并：最终采用已经逐步维护的可比较值。

## 关键取舍

**边读边落盘，不拿单个巨型内存切片。** 每个有效对象作为任务交给有限并发，写后即成为本地存储候选。吞吐与内存由并发设置和本地引擎限制；源码不承诺并发数等于内存估计值，也不是读全一个分片才吐出结果。

**窄粒度互斥而不是一把总锁。** 64 个槽允许多数无关 ID 并行，以共享槽偶发阻塞换成本地读写状态更简单。哈希种子在对象创建时生成，不把桶选择与写入顺序绑定到可预测的外部排序；公平性仍不保证，锁是否恰好均衡不影响正确性。

**最新时间更具确定性，但不提供事务全貌。** 在特定的已观察集合内，任何写入顺序都会被时间更大的过来覆盖，较小者不会倒写。它无法检测“新时间戳、旧内容”的反常；时间相等也不判断向量内容。本地写入的临界区锁着该槽，而非让每次写入对多副本做分布式共识；导出库中对象数与各 agent 可见对象构成不同。

## 边界与常见误解

- **本地去重不等于精确集群一致快照。** 异步流可跨过一轮写入；已接收的较早值也可能在这次写入尚未发生时更新。目标时间是收下来的版本，不是某个全局事务时间线。代码不保存动态快照水印，因此需一致时点的业务应额外控制更新。
- **只比较时间，不另看删除、合并或提交状态。** 远端实际的 `ListObject` 有自己的可见性准备；导出回调收到的向量只要非空且 ID 非空就能进入时间筛选。它不会补写已读到的旧删除 wins 判据，也不对本地库执行 TODO 或删除前旧条目的清理。
- **64 把锁不是 64 个存储文件、线程或固定一致性分段。** 它们保护任务内读、解码、比较和写，两个 ID 也可能碰撞，同槽中的不同 ID 会按实际执行先后互等。哈希槽不是按 ID 的前缀划分，也不是让单键独占存储区域。
- **预算是并发与开销边界，不是可存键总数。** 超过并发数的响应可以等锁、等任务释放；`errs` 的容量也只是避免常见情况反复扩容。错误只在结束时统一返回，不保证每个接收错误都能独立重试。
- **持久库不等于已经启动了全量集群备份。** 该作业的确落盘，但 `PreStop` 用 `Close(false)` 保留数据，库名带时间后缀且实际基础路径是 `indexPath`；不要把该本地路径当作 agent sidecar 的压缩对象存储馈送。
- **完成不靠声称消费全部对象。** `io.EOF` 结束、接收失败、工作池失败或取消进入收尾的路径分别保留。忽略无效响应、任务池上的并发限制以及导出结束后的库文件都是需要结合日志、事件状态判断的。

## 源码落点

| 位置 | 符号和含义 |
|---|---|
| `pkg/index/job/exportation/service/exporter.go` 65–94 | `New` 建目录、初始化本地 pogreb |
| 同文件 131–175 | `doExportIndex` 建池、流上下文与 64 槽锁 |
| 同文件 178–252 | `finalize` 收束、`Recv` 错误处理和锁内比较 |
| 同文件 268–269 | `PreStop` 关闭但不删最终本地库 |
| `pkg/agent/internal/memstore/data_manager.go` 80–117 | `ListObjectFunc` 的视图来源，用来划清接收端与导出端 |
| `internal/db/kvs/pogreb/pogreb.go` 69–85、123–136 | `Set`、`Get` 及 `Close(remove)` |

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)
- [Vald 官方文档](https://vald.vdaas.org/docs/)
- 同项目的[时间戳对齐](<f30-freshness-timestamp-correction.md>)：这是对远端对象的窄修改，不是把本地最新结果写回。
- [gRPC Go 客户端流](https://grpc.io/docs/languages/go/basics/#server-streaming-rpc)：说明一次响应流与取消的上下文关系。

## 与主核 / AI 的关系

对主核与 AI 检索资料归档都有用的，是把“取得多份数据”和“输出一份确定版本”分层。导出时不同 ID 可独立并行，但同 ID 必须在可比较的读改写窗口内串行；这种互斥比重排整个数据流可控。主核若做离线建索引或迁移，可把输出契约写成首次可见值加严格版本更新，并分别追踪局部错误，而不是假设流的结束就是全局快照。大模型应用的缓存批次也类似：多来源重复键需明确取舍，时间较新不是内容正确性的证明，解码或写入失败更不能静默作为已收集。

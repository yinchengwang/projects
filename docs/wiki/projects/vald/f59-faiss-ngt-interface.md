---
project: vald
feature: faiss-ngt-interface
title: Faiss 与 NGT 接口对照：同形状 RPC 下的实现差异
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/core/faiss/handler/grpc/handler.go
    symbols: [Server, New, newLocation]
  - path: pkg/agent/core/ngt/handler/grpc/handler.go
    symbols: [Server, New, newLocation]
  - path: pkg/agent/core/faiss/handler/grpc/index.go
    symbols: [CreateIndex, SaveIndex, CreateAndSaveIndex, IndexInfo]
  - path: pkg/agent/core/ngt/handler/grpc/index.go
    symbols: [CreateIndex, SaveIndex, CreateAndSaveIndex, IndexInfo, IndexDetail, IndexStatisticsDetail, IndexProperty]
  - path: pkg/agent/core/faiss/handler/grpc/search.go
    symbols: [Search, SearchByID, StreamSearch, MultiSearch]
  - path: pkg/agent/core/ngt/handler/grpc/search.go
    symbols: [Search, SearchByID]
  - path: pkg/agent/core/faiss/handler/grpc/linear_search.go
    symbols: [LinearSearch, LinearSearchByID]
  - path: pkg/agent/core/faiss/handler/grpc/flush.go
    symbols: [Flush]
  - path: pkg/agent/core/faiss/handler/grpc/object.go
    symbols: [Exists, GetObject]
  - path: pkg/agent/core/ngt/handler/grpc/flush.go
    symbols: [Flush]
  - path: pkg/agent/core/faiss/service/faiss.go
    symbols: [faiss, saveIndex, saveKVS, CreateIndex, CreateAndSaveIndex, SaveIndex, Search, Exists, GetObject, UpdateTimestamp, ListObjectFunc, IsIndexing, moveAndSwitchSavedData]
  - path: pkg/agent/core/ngt/service/ngt.go
    symbols: [ngt, prepareFolders, initNGT, saveIndex, SaveIndex, CreateIndex, CreateAndSaveIndex, SearchValidated, SearchByID, UpdateTimestamp, IsIndexing]
  - path: pkg/agent/internal/metadata/metadata.go
    symbols: [Metadata, NGT, Faiss, Store, Load, AgentMetadataFileName]
---
# Faiss 与 NGT 接口对照：同形状 RPC 下的实现差异

## 先讲个场景

运维要把一个实验集群从图索引换成量化索引。网关仍然把请求交给地址表里的 agent；写入叫 `Insert`，触发建图叫 `CreateIndex`，查询叫 `Search`。但把 YAML 中的类型从 NGT 改成 Faiss 后，实际发生的并不只是换一个算法函数：一个按 `nprobe` 控制扫描，另一个还认 `epsilon`、`radius` 和 `edgeSize`；一个要跨过训练门槛才把内存缓冲加入索引，另一个使用时间戳合并的更新队列。更麻烦的是，对象服务里两族都实现了 `Exists`，但只有 NGT 把 `GetObject` 接到业务；索引服务的 `CreateIndex` 在 Faiss 侧不读 `pool_size`，错误映射也比 NGT 少一档。如果照着 NGT 的调用脚本打 Faiss 集群，可能会遇到“服务接口里明明有这个方法，代理却告诉你没实现”。本页从两族 handler 源码出发，分别看公共调用面、服务内部差异，以及落盘和恢复的共同约定。运维所说的“无感”主要指编排入口的形状，不能扩大为能力、性能或恢复语义完全等价。

## 一句话职责

两族 agent 都通过 `Server` 同时实现 `agent.AgentServer` 与 `vald.Server` 的契约，把相同形状的 RPC 名称分派给自己的服务对象；索引控制、检索配置翻译、支持范围以及持久化均由 Faiss 或 NGT 分别承担。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f59-faiss-ngt-interface-matrix" data-kind="matrix-grid" data-title="两族 agent 的 RPC 对照：方法名相同与实现不同是两张表"></figure>

第一层是协议面。Faiss、NGT 各自的 `handler/grpc/handler.go` 都声明 `Server` 嵌有两个服务接口；其结构体又分别嵌 `agent.UnimplementedAgentServer` 与 `vald.UnimplementedValdServer`。嵌入不是声明“已实现业务”，只让尚未写直接方法的 RPC 有统一种失败基线。因此，仓库有相应方法的原型、`service` 对象也有这个 Go 方法，甚至 handler 文件里写了同名函数，都要再往下看函数体。只有函数体调用服务、做参数翻译与错误映射，才是直接可达的业务入口；转发到 `Unimplemented...` 的条目应标为不支持，而非零结果。

第二层是控制面。两族都有 `CreateIndex`、`SaveIndex`、`CreateAndSaveIndex`、`IndexInfo`。它们名字一致，下层签名却已经不同。Faiss 的 gRPC `CreateIndex` 忽略请求中的值，调用 `s.faiss.CreateIndex(ctx)`；NGT 则取 `c.GetPoolSize()`，把并发池大小传给服务。`CreateAndSaveIndex` 在 Faiss 侧同样不读 `pool_size`，NGT 侧照传，并在空工作等错误时做相同类别的状态包装。`SaveIndex` 只有一个上下文，真正的门槛发生在服务内部，它既可能持久化一个代次，也可能因没有新工作、内存模式或还没有训练过而不写出新文件。`IndexInfo` 都返回存储计数、未提交计数和 `Indexing` / `Saving` 标志，但接收对象和计数实现不同，且 `Stored` 不等于已训练、搜索命中或磁盘已落盘数。

第三层是查询与对象面。共同实现的 `Search` 在 handler 把输入送到核心前有维度和数值检查；Faiss 传 `GetNum`、`GetNprobe`、单查询数量 1 与向量，NGT 传 `GetNum`、`GetEpsilon`、`GetRadius`、`GetEdgeSize`。配置字段存在不代表所有后端都以同一参数控制它。Faiss 的 `SearchByID`、流式搜索、批量搜索和线性搜索是明确的未实现转发；`LinearSearch` 两侧虽然都受同一个公共服务契约约束，只有 NGT 在这份 handler 中把请求接到图/线性查询路径。对象侧两族都直接实现了 `Exists`，它依赖内存映射与待提交队列，既不是代理访问文件存在性，也不是已经可搜索的证明；但 Faiss 的 `GetObject` 与 `StreamGetObject` 在 gRPC 层返回未实现。不能因为 `faiss` 的 Go service 有 `GetObject`，就把它列作外部可用的 agent RPC。维护侧的 `Flush` 也一样，NGT 已接 `RegenerateIndexes`，Faiss 仍明确标着待实现。选择不同二进制与改内部方法是两回事。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="vald-f59-faiss-ngt-interface-layers" data-kind="arch-layers" data-title="公共 RPC 契约、各族 handler、服务与落盘之间的职责分层"></figure>

两边的响应位置结构相似：有后端服务对象、节点名称、IP，以及用于填充 `payload.Object_Location` 的节点身份。NGT 的结构体还出现 `resourceName`、`ips`、`eg`、`streamConcurrency` 等本地调度或身份字段；Faiss 的 `Server` 更窄，`newLocation` 直接填节点名、UUID 与 IP。这些数据只在各自 handler 内解释，客户端收到的是相同形状的 protobuf 位置，并不意味着两个服务共享一个有虚拟表的对象。

服务层换成了两个不同的 Go 接口。Faiss 的接口含带时间戳的插入与删除、`UpdateTimestamp`、`NumberOfCreateIndexExecution` 一类控制方法；NGT 的接口则有 `SearchValidated`、`LinearSearchValidated`、`RegenerateIndexes` 和 `CreateIndex` 的 `poolSize` 参数。Faiss 的持久化对象是 `faiss` 结构及关联的队列、训练缓冲和映射；NGT 的持久化对象是 `ngt` 结构及其 `core`、`vq`、`kvs` 与保存代次。两族都保留了“接受写”和“可读状态”的区分，但各层承载不同：队列、训练缓冲、双向映射与已提交索引不是同一容器。读 `faiss` 与 `ngt` 的结构体字段时，先找哪种容器持有向量、哪种持有标签与 UUID。`faiss` 中未加核心的条目可从 `addVecs` 与 `addIds` 找到，`kvs` 则保留 UUID 到内部标签及时间戳的对应；`ngt` 的 `core` 是图索引，`vq` 是待处理更新的队列、`kvs` 是映射。相同的 `Exists` 入口可以读这两个视图，而 `Search` 阅读的核心状态在训练或提交之后才变化。

两族都把维度、索引和保存状态与分片映射绑定在自己的服务生命周期内，且都有 `indexing`、`saving` 等标志；这些同名标志由各自代码维护，并不由同一个调度器填写。映射自增编号是内部标签，不是允许调用方跨后端复用索引文件的协议标识。读 `IndexInfo` 的 sentinel 与位标志，最好同时看是不是内存模式、是否有待训练缓冲或尚未保存的新代次，否则一个看似平静的成功响应容易被误读成已经稳定。

外部协议把多种信息压成有限的成功或失败响应。`IndexInfo` 返回 `Stored`、`Uncommitted`、`Indexing`、`Saving` 四格；NGT 的 `IndexDetail`、`IndexStatistics`、`IndexStatisticsDetail`、`IndexProperty` 提供额外回包；Faiss 没有这些直接 handler。它们同样不能证明 Faiss 的磁盘上没有额外信息，只能说明这版公共 service 表不提供它们。对于运维可依赖的能力，应分别记录控制方法、搜索参数和读对象能力，不能把“同属仓库的 index API 集合”当成任意后端都能调的同构 API。

## 怎么实现的

### 找到真正的实现入口

读 `handler/grpc` 的每个文件时，先看 `func (s *server)` 后面的函数体。Faiss 的 `SearchByID` 与 `LinearSearch` 只是一行 `s.UnimplementedSearchServer...`，所以它们在支持表上属于未接业务的占位。NGT 的 `Search` 直接把 `req.GetConfig()` 中图查询参数送进 `s.ngt.SearchValidated`，而 `SearchByID` 调 `s.ngt.SearchByID`；二者不是对同一个签名简单改名。`Insert` 在 Faiss 先校验向量后调用 `InsertWithTime`，NGT 则有自己的 `insertValidated`。因此，两族在同一服务外观下用了不同的函数命名、检查顺序和错误包装，下一层不会因为公共入口叫 `Search` 就合并。

### 通过控制面观察不同推进方式

Faiss 的 `CreateIndex` 没有 `poolSize` 参数，它先处理删除与待加入的缓冲；NGT 的版本带 `poolSize`，还受 `ErrFlushingIsInProgress` 的影响。`CreateAndSaveIndex` 两侧都将空索引视为无需建图的前置条件异常，而 Faiss 用 `ErrUncommittedIndexNotFound` 直接判空，NGT 的 handler 另外区分 Flush、取消与超时并分别改成 `Aborted`、`Canceled` 或 `DeadlineExceeded`。同一类操作在两族对外都具有“先建再存”的名字，但调用方读错误时必须考虑后端 handler 的映射；不该只凭 `Internal` 断定是底层 C API 失败。

### 用保存参数判断成功的含义

`SaveIndex` 在 Faiss 检查内部代次及 `isTrained`，通过后才进入 `saveIndex`；NGT 在非内存模式也看代次与 `lastNocie`，但它的调用不要求经过 Faiss 特有的训练门槛。两者都可以在无新工作时返回成功。进入持久化主体后，Faiss 写 `faiss.index`、映射与 metadata；NGT 写核心决定的多件索引文件、映射与 metadata。它们都靠最后写入元数据补全目录；Copy-on-Write（CoW）目录切换又是保存成功后的另一段，层面在 `moveAndSwitchSavedData` 各自代码中。同名的 helper 是类比而非共享实现。

### 判断指标方法的覆盖面

`IndexInfo` 是两族 handler 都接收的统计入口。Faiss 将 `Len()`、两个队列长度和原子标志填给 protobuf；NGT 做了相同的四项组装，另可回图统计和属性。这里的计数属于各自运行时，不能拿来判断另外一族的可用功能。调用 `IndexInfo` 不等待建索引、也不会枚举每个文件。在 Faiss 有训练缓冲但尚未进入核心的期间，`Uncommitted` 也不包括那个只存在于训练缓冲里的数量；两侧 `IsIndexing` 的覆盖条件更要看实际服务路径。只有成功的文件保存，以及观察者实际读到有效 metadata，才分别意味着磁盘代次和备份触发向前推进。

只看方法名就写能力表，容易把 Faiss 的 `Exists` 推广到整个对象面。两族都把 `Exists` 接到 `memstore`，但 `GetObject`、`StreamGetObject` 在 Faiss 的 handler 里明确是未实现转发，只有 NGT 读出了向量。因此“对象读取可用”只对 NGT 成立，不能因为有一个同名方法就替 Faiss 承诺。

### 将线性查询与普通查询区分

普通 `Search` 在两族都有业务处理；Faiss 的 `LinearSearch` 与 `LinearSearchByID` 却是 Unimplemented，不能把它写成两族都支持的精确查询。NGT 在同文件中实现 `LinearSearch`，`LinearSearchByID` 另有方法，流式和批量变体由具体的接收者承接。普通搜索可能经过图、近似量化或扫描到次要近邻，不能仅由名称推定结果；线性检索在对应实现里则从另一条核心方法路走。运维切换后端时，应按查询入口测召回和精度，而不是把 NGT 的 RPC 名当作 Faiss 的保证。

### 用“存在”状态理解对象与搜索的差别

两族都直接回应 `Exists`，但它汇入的是 `memstore` 的内存视图，不通过 C API 查询图。这条路径允许一个已进入队列的 UUID 先被看到；Faiss 的未训练缓冲、NGT 尚未合并的队列都可能造成“存在但搜索尚未看见”。这点在切换后端时尤其值得核对，因为用户程序常常把 `Exists` 成功当插入完全可见的代理；它实际回答的是 UUID 到当前内部记录是否还能从可读内存中定位。因此两族方法表的相似性只在入口层，状态语义还需各自读实现。

### 为何后端选择留在服务层

共同的服务形状为编排提供稳定调用面，但后端独有的选参、错误差异和只能部分实现的方法留在具体 handler 与服务。把 `GetObject` 或 Flush 的协调硬塞进公共最小集合，会让不同的存储、重建与持久化能力被迫伪装；拆成完全不相关的服务则会使基本读写的管理逻辑复制。当前的具体接口既能复用调用形式，也保留了诸如 metadata 布局和模型命名等各自路径；代价是某些方法表面看起来统一，实际调用失败方式并不相同。

### 混用能力表时要查的几处

图见“共享接口与两族实现的分层”时，不要把图上的例示额外接口写成完备清单。Faiss 的 `ListObjectFunc` 服务方法并不等同于 gRPC `ListObject` 的业务入口，NGT 的 `UpdateTimestamp` 也不能反过来证明 Faiss 的 gRPC 有同名实现。流式和批量的 Many 接口逐文件读，只把实际有请求处理的列作可用。Pg 等噪声标识不属于本仓库接口；状态转换、失败返回和阶段推进，仍须分别回到具体方法后才能声明。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="vald-f59-faiss-ngt-interface-disk-diff" data-kind="state-diff" data-title="同一次成功保存落盘：Faiss 与 NGT 的文件组成和 metadata 形状"></figure>

设想两个 agent 各自写了一个可进入索引的向量，并分别完成了保存。Faiss 的 `saveIndex` 先选活动目录或 CoW 临时目录。若映射非空，`saveKVS` 在不可取消的遍历上下文里抓取一个一致快照，写出 `faiss-meta.kvsdb` 与 `faiss-timestamp.kvsdb`，中间累计实际条数 `kvsLen`。核心的 `SaveIndexWithPath` 另写 `faiss.index`；有失败记录时还会写 invalid 文件。主要并发任务都成功结束后，才向目录写 `metadata.json`，其中 `Faiss.IndexCount` 来自上面计到的映射条数。不是 `uncommitted` 数，也不是 C 核心自己报告的 `ntotal`。

NGT 在 `saveIndex` 中也抓映射和时间的快照，再写 `ngt-meta.kvsdb` 与 `ngt-timestamp.kvsdb`。它会在写文件前清理 invalid 索引条目，实际数据归档由核心的 `SaveIndexWithPath(path)` 负责；核心这次返回的具体文件名是另一套格式，不能假设由一个 NGT 模板同时生成两族算法文件。成功后写的是 `metadata.json` 的 `NGT.IndexCount`。两个服务都能准备 `origin` 目录；Faiss 开 CoW 时启动就把 `path` 整理为 `output/origin`，旧目录由 `moveAndSwitchSavedData` 摆到 `backup` 再启新临时路径，NGT 则有它自己的目录准备与失败恢复。这里落盘的是本地 agent 的活动目录或其写入目标，不是 sidecar 直接替换对象库的最后一个上传对象。

如果 finally 保存成功，sidecar 通过已有 `metadata.json` 的名称与有效性决定触发。它对目录做归档，而不会辨识 Faiss 核心写出的文件或 NGT 核心写出的图。`Store` 共用临时 `.tmp` 后改名的方式，只帮助发布单个元数据文件的完整内容；并不代表索引文件与两个 KVS 被原子地合在一起。因此，读取另一套文件、或者在失败的尝试之后直接运行另一后端，都不属于接口切换过程的一部分。成功到达切换目录这一步后，才谈把活动后端目录交给对应 agent 的加载代码。

替换一台 agent 技术上需要准备它自己的后端数据，并为其选择正确启动路径；只需要在控制面上替换对象行为时，可采用另一套服务层实现。实际切换往往涉及发布、恢复与版本排查，而不是靠同一个 RPC 名就能从 NGT 文件变出 Faiss 可用索引。读备份目录的人应看 `metadata.json` 中的后端指针和 `IsInvalid`，同时看实际核心文件，不能只因两个名字都叫 `metadata` 就把别的后端的恢复路径算作已支持。

## 关键取舍

- **共用 RPC 形状，单留后端细节。** `CreateIndex` 的 `poolSize` 和 Search 的图参数不是已经统一的东西；公共协议让 probe 选择后端，开销是调用方仍要识别实际能力与错误。网关按地址表选择 agent，同一个调用方要的是“写入、建索引、查询、保存”这四个动作，而各后端用不同参数、不同阈值完成它们，所以把差异关在 handler 与服务里，比在协议上强行抹平更省事。
- **控制面同名不等于同步执行。** `SaveIndex`、`IndexInfo` 等提供方便的统一概念，但写入返回在队列层，索引构建是有门槛和锁的独立步骤，看不到训练完成就不能按“保存一定有新盘”处理。把 `CreateIndex` 当成同步建图会让调用方在返回后立刻查询，命中率仍然偏低，这正是需要提示调用方的地方。
- **部分能力明确标为未实现。** Faiss 的线性查询、Flush 与对象导出接口并不假装对等；舍弃表面全覆盖，避免代理把不存在的能力当成空结果。代价是运维脚本不能假定同一组方法处处可用，必须在切换前跑一遍能力探测。
- **归档只依赖约定的目录。** sidecar 可归档两套不同布局，代价是它不知道内部索引语意；恢复检测与备份观察仍必须对应各自文件的约束。备份侧因此只把目录整体搬走，不解释里面的 `faiss.index` 或 NGT 的图文件。

## 边界与常见误解

- **“只有 `CreateIndex` 签名不同”不成立。** `CreateIndex` 的 poolSize 是服务层关键差异，但 `Search` 图参数、handler 的线性/批量、对象读、Flush、扩展统计数据都不同。gRPC 声明上的统一与 Go 内部调用签名要分开。
- **有队列不等于搜索命中。** `Exists` 查内存视图，Faiss 小批量可能还在训练缓冲，NGT 也可能尚未建图。三种判断分别是对象有无、已提交存储、检索可见，不能拿一个指标替代其他两个。
- **能生成索引文件不代表能保存每个写。** 没有训练过、内存模式、空未提交工作，或没有新代次时 `SaveIndex` 可以成功返回而未写出新代次。保存的成功响应不承担“最新业务写入必然已到盘”的承诺。
- **文件形似不等于交叉兼容。** 同名类型和近似 JSON 只帮助理解恢复边界；各自核心与加载入口真正接受不同后端数据。备份回放的保险也不是跨二进制兼容。
- **图是节选。** manifest 与正文只选读过的、能确认符号的条目；任何未经 handlers 读到的批量或流式未实现转发，不自动推定两个后端都支持。

## 源码落点

| 路径与符号 | 对照重点 |
| --- | --- |
| `faiss/handler/grpc/handler.go`、`ngt/handler/grpc/handler.go` 的 `Server` | 两族嵌入相同的服务原型，具体后端字段独立 |
| `faiss/handler/grpc/index.go`、`ngt/handler/grpc/index.go` | `CreateIndex` 参差、错误对应、`IndexInfo` 装配、扩展统计 |
| `faiss/handler/grpc/search.go`、`faiss/handler/grpc/linear_search.go` | 普通查询有接业务、按 ID/线性方法有占位、Nuance 配置读取 |
| `faiss/handler/grpc/object.go`、`faiss/handler/grpc/flush.go` | 只 `Exists` 有接业务，`GetObject`、`Flush` 不列通用支持 |
| `ngt/handler/grpc/flush.go`、`ngt/handler/grpc/object.go` | Flush 接重建，NGT 对象与时间戳读取不同 |
| `faiss/service/faiss.go`、`ngt/service/ngt.go` 的 `saveIndex` 与 `moveAndSwitchSavedData` | 各自文件名、成功前最后提交 metadata、CoW 目录回滚 |
| `pkg/agent/internal/metadata/metadata.go` 的 `Store` | 两个后端的元数据发布与 JSON 形状 |

## 参考

- [两族 handler 的公共服务结构](https://github.com/vdaas/vald/blob/master/pkg/agent/core/faiss/handler/grpc/handler.go)
- [Faiss 索引控制入口](https://github.com/vdaas/vald/blob/master/pkg/agent/core/faiss/handler/grpc/index.go)
- [NGT 索引控制入口](https://github.com/vdaas/vald/blob/master/pkg/agent/core/ngt/handler/grpc/index.go)
- [Faiss 保存与快照](https://github.com/vdaas/vald/blob/master/pkg/agent/core/faiss/service/faiss.go)
- [NGT 保存与快照](https://github.com/vdaas/vald/blob/master/pkg/agent/core/ngt/service/ngt.go)
- [agent 元数据格式与原子写入](https://github.com/vdaas/vald/blob/master/pkg/agent/internal/metadata/metadata.go)
- [Faiss 线性搜索的未实现转发](https://github.com/vdaas/vald/blob/master/pkg/agent/core/faiss/handler/grpc/linear_search.go)
- [Faiss 对象接口：只有 Exists 接了业务](https://github.com/vdaas/vald/blob/master/pkg/agent/core/faiss/handler/grpc/object.go)
- [NGT 对象与时间戳读取](https://github.com/vdaas/vald/blob/master/pkg/agent/core/ngt/handler/grpc/object.go)

## 与主核 / AI 的关系

检索引擎若做成插件，稳定的消费契约与各插件的真实能力清单应该同时存在。该对照可以用于 RAG 或 AI 向量库的适配器设计：上层只依赖公共写入、查询与控制动作；训练门槛、过滤条件、额外诊断与重建入口由后端能力对象管理。路由和监控应区分索引入队、已训练和磁盘可恢复，不能因为响应结构只有几个字段，就把较晚发生的状态压成同一个成功。主核与 AI 工程还可借用保存时的“元数据最后写、不同后端各自读回”来设计可观测的树状数据布局；真正可靠的跨代保护仍须由具体协议完成。

---
project: milvus
feature: schema-change-version-alignment
title: Schema 变更消息与版本对齐
page_type: feature
schema_version: 2
refs:
  - path: internal/rootcoord/ddl_callbacks_alter_collection_schema.go
    symbols: [broadcastAlterCollectionSchema, broadcastAlterCollectionSchemaAdd, broadcastAlterCollectionSchemaDrop]
  - path: internal/streamingnode/server/wal/interceptors/shard/shard_interceptor.go
    symbols: [handleSchemaChange, handleAlterCollection, handleCreateSegment]
  - path: internal/streamingnode/server/wal/interceptors/shard/shards/shard_manager_segment.go
    symbols: [FlushAndFenceSegmentAllocUntil]
  - path: pkg/streaming/util/message/messageutil/query_mvcc.go
    symbols: [AdvancesQueryTransformMVCC]
  - path: internal/streamingnode/server/wal/vchannel/view.go
    symbols: [VChannelView, ObserveSchemaChangeMessageV2, ObserveAlterCollectionMessageV2, GetSchemaLocked, restoreSegmentSchema]
  - path: internal/streamingnode/server/wal/vchannel/schema.go
    symbols: [GetSchemaVersion, canonicalReadSchemaLocked]
  - path: internal/streamingnode/server/wal/vchannel/schema_gc.go
    symbols: [SchemaCleanupPlan, MarkSchemaCleanupPersisted]
  - path: internal/streamingnode/server/wal/adaptor/schema.go
    symbols: [GetCollectionSchema, getWriteSchema]
  - path: internal/streamingnode/server/wal/vchannel/growingruntime/dispatch.go
    symbols: [dispatchMessage]
  - path: internal/streamingnode/server/wal/vchannel/growingruntime/segment.go
    symbols: [growingSegment, applyInsert, ensureCSegment]
  - path: internal/streamingnode/server/wal/vchannel/queryresource/runtime.go
    symbols: [CheckWriteSchemaVersion]
---

# Schema 变更消息与版本对齐

## 先讲个场景

用户先写入向量和一个标签，随后为集合加了一个可空字段。查询服务还保留着变更前的时间视图，写入端已准备按新字段收下请求。这两者都不一定立刻使用同一个 Schema。若让旧段的解析入口随最新的全集合定义立刻改掉，已存列可能被错读，也容易把老查询里没有的列误当成可选的缺失列。实现把四件事分开：逻辑版本号、记录变更的日志、每段分配时的编码版本、查询视图捕获的读取版本。老查询先前提交的保证时间不能将它想读的旧列改成现在的新结构；而后来的写入能够在新段使用新定义。源码并不要求所有节点在同一刻开始切换，只要各自按明确的边界选用定义，再把落后的可等待与已经不可取区分开。

## 一句话职责

Schema 变更是由协调者产生并在数据流中传播的元数据事件。这段实现为每个加入变更的描述和槽位记录历史版本，借助封段边界与前后顺序，让新段使用新定义，旧段保留旧编码，查询则在自己声明的历史版本读取。版本号在这里是记录以什么列布局解析数据的身份，不是网络协议号，也不是查询每返回一列就增长的计数器。

## 机制是什么

### 经典广播与现代流式写入

`Core.broadcastAlterCollectionSchema` 在取得集合级广播后，分派到添加或删除分支。变更被编码为带 `UpdateMask`、`CollectionId` 与更新结构的 `AlterCollectionMessage` 广播到集合的 `VirtualChannelNames`。它不是各查询节点各自向目录轮询最新一张表，也不把整张集合的旧列在每一次查询重做。另一个 `SchemaChangeMessage` 是独立的消息种类，代码中定义为类型零等标识与专门 Schema 的处理，不能仅因两侧字段相似就互当替换。

### 发送前先有明确的新旧边界

`shardInterceptor.handleAlterCollection` 调用 `shardManager.AlterCollection`，状态检查和旧段隔离在同一协同区域进行；返回的 `FlushedSegmentIds` 被写进消息头后才 `appendOp`。`handleSchemaChange` 也先调用 `FlushAndFenceSegmentAllocUntil`，把返回编号填进头。普通属性更新也会使用同一个变更类型，但只有实际改 Schema 的描述才会触发对应重建及封段。索取变更历史、校验读布局和控制真实写入边界由不同层次处理；把一次改描述符的请求想成全节点同时换布局，会跳过消息与发布顺序。

### 慢观察者的回落点

流式控制路径要求事先可了解该变更版本。新定义不会默默重写已使用的编码版本，也不会因为收不到实时通知而自动让日志永远等下去。它从已保存的材料恢复 VChannel 的历史、用写入侧声称的版本来校验，再落到不可变段和已持久数据版本的边界。读查询侧的查询版本需要按自己所属的时点选择定义；不满足前置条件时，服务应报告尚未就绪或不可用，而不是默认拿最大版本当近似值返回。

## 数据结构长什么样

| 对象 | 关键字段 | 在版本对齐中的分工 |
|---|---|---|
| `CollectionSchema` | `Version`、字段清单、`Functions` 与相关属性 | 描述字段、索引和行为定义；增加、删除、编码属性变化才会改变布局，版本零也是真正值 |
| `AlterCollectionMessageHeader` | `DbId`、`CollectionId`、`UpdateMask`、`CacheExpirations`、`FlushedSegmentIds`、`DroppedFieldIds` | 指定集合、更新范围、缓存失效、封存输出和级联动作；不是每种更新都换 Schema |
| `AlterCollectionMessageUpdates` | `Schema` 等受变更范围约束的更新 | 新定义从主体输入；`ApplyCollectionSchemaUpdates` 根据当前对象和掩码算有效结果 |
| `VChannelWALView` | `Schema`、`WriteSchema`、`LoadInfoVersion`、`PartitionIDs`、`SegmentSnapshot` | 读与分配用的边界分开；同一份查询快照还带段、分区和必要索引 |
| `VChannelMeta.CollectionInfo.Schemas` | 各 `CollectionSchemaOfVChannel` 的 `Schema`、`State`、`CheckpointTimeTick` | 每 VChannel 的版本历史；尚可读取、规范化和可清除是不同状态 |
| `SegmentAssignmentMeta` 与快照条目 | `SchemaVersion`、分配的创建时间；恢复快照带对应编码定义 | 给增长段和沉默段提供各自的列启用依据，不能总指向最新定义 |
| `QueryViewMeta` | `SchemaVersion`、版本化的数据与装载身份 | 查询捕获的选择；返回哪个读取定义是逐视图决定，不是看写端最新状态 |
| `CollectionSchemaOfVChannel` 的清理标记 | `VCHANNEL_SCHEMA_STATE_DROPPED` 等 | 仅能把未受保留依据保护的版本移出可用历史；与集合整体 drop 不是一回事 |

这些对象的差别不只是一个名字里的版本后缀。`CollectionSchema` 是字段、函数和属性一起构成的实际定义，字段编号与列布局需要一同考虑；编号表示字段身份，不代表当前仍存在可读的数据列。`AlterCollectionMessageHeader` 的更新掩码和 `FlushedSegmentIds` 又来自不同阶段：前者指定本次描述改变了什么，后者由写入拦截记下需隔离的旧段。`DroppedFieldIds` 用来通知后续维护工作，而不是旧段文件的清理清单。

VChannel 历史中的每个 `CollectionSchemaOfVChannel` 同时带定义、清理状态和时间，查询可以凭时间或精确版本选择，正常但已进入清理状态的项目却不能继续当作可用定义。`VChannelWALView` 里的读定义与写定义在字段上分别出现，段快照另有固定编码身份，查询元数据又保留它自己捕获版本和装载身份。只有把这些关系放在一起，才能明白为什么同一条变更产生多个状态，而有些读取还可以继续用被更新的节点已经不再用于写入的定义。数据文件、索引与统计也有自己的版本，但并非所有条目都仅由 Schema 号码命中，还存在装载配置与数据版本约束。

## 怎么实现的

### 第一步：产生逻辑版本并随更新广播

`broadcastAlterCollectionSchemaAdd` 由请求解析规划并校验新字段和函数。添加结构数组的子字段需要先确定对象路径，不能让重复名字或不合法的父字段混进新定义。完成校验后，针对有效更新构造原型并赋新的 `Version`。`broadcastAlterCollectionSchemaDrop` 走独立的移除规则，某些删除需先等待 `waitUntilSchemaDropReady` 判断可以执行；不能将增加与删除当作相同条件。删除不只把字段从列表里拿走，还可能在头部的 `DroppedFieldIds` 记录供确认回调级联处理索引。版本号记录字段布局身份，不承担各节点进度计数或消息调度序号的作用。

有些改动覆盖属性、分析器或集合设置。`AlterCollectionField` 的构造代码在相应条件成立时递增版本，函数或其它更新也按变更种类产生相应内容。区别在于实际改动是否影响字段或索引定义，而不只是接口名叫 Alter。只更新名称或读取参数，不应在每层为了追新而重写编码版本。重放与历史防护也更具体：这类改变不为数据安排新布局，却仍可能影响函数资源或缓存。必须连同多个更新描述和变化属性一起判断。



### 第二步：先在写入口封住边界

`handleAlterCollection` 先让 shard manager 做原子性的隔离与内存写入定义，命令返回 `FlushedSegmentIds` 且仅在非空时写入头；`handleSchemaChange` 则在该处直接取得需要冻结的分配并更新其 `FlushedSegmentIds`。普通新插入不能向已封旧段继续分配，后者按旧编码版本继续服务此前快照。共享方法名为 `FlushAndFenceSegmentAllocUntil`，它必须检查集合存在、归并分区，必要之处还要等在途异步刷盘成为有结果的任务，而不只是从一段内存地址列表里删掉对象。

在 `appendOp` 失败时，内存更新和实际持久日志可能不一致，因此这正是局部写侧需要处理提交与重放的关键位置；源码不是把内存变更成功等同于业务成功。重试和重启后的状态检查，会把已应用 Schema 的边界与日志版本交叉确认，防止同一变更在重新分发后把演化表推进两次。保证的是这一受控入口的兼容与顺序，不是用一把锁保护所有观察者都同一毫秒换成新布局。

### 第三步：VChannel 观察并计算新版本

`VChannelView.ObserveSchemaChangeMessageV2` 与 `ObserveAlterCollectionMessageV2` 分别接受专门的完整 Schema 与带有更新描述的 Alter。观察是否允许更新依赖单调水位、通道正常且未关闭。对描述更新，代码会从前一项读范围计算新定义再附加至历史表，并记消息时间和状态，标脏等待快照保存。`hasSchemaVersionLocked` 对同一时间和同一内容的历史项防止简单重复追加；真正的新版本不因已有其他版本号就自动跳过。

`messageutil.AdvancesQueryTransformMVCC` 对 Alter 先查询 `IsSchemaChange` 来检查它是否确实改变 Schema，才把它归入推进查询转换前沿的消息。这会与仅仅插入或未提交事务体不同：一个发布性边界即使没有删除载荷，也可能必须让已观察的顺序到达，再允许下一阶段的查询前后关系成立。实现不要简单用 `MessageTypeAlterCollection` 一刀切断言每个属性修改都增长 Schema，也勿忽略改变有效 Schema 的事件在变换日志中的作用。

### 第四步：读视图选定哪个版本而不是追逐最新

`GetSchemaVersion` 和 `GetSchemaLocked` 按查询或编码身份选版本。前者允许精确指定版本，要求通道已正常，且已观察到足够版本；若严格版本没有且保存的最大版本还小于请求，是“尚未观察”且仍可等待。若最大版本已超过它而历史没有，则是不可再提供，不能把“更前面都已经较大”当作能退回某旧版本。源码专门处理迁移前多重语义使用同一版本号的规范化，并保留了该兼容边界。

`GetSchemaLocked` 追到比给定时间更晚的版本时也逐条回溯，遇到已经移出的项就返回未找到，不能跨过明显删除而后用更早版本冒充。传入系统时间零时有查询当前历史最大版本的语义，但精确版本的零是真实零的定义，两端不能混淆。读侧捕获最终用与 `Version` 一致的定义建立 `VChannelWALView`；查询 runtime 的模块会检查捕获的布局，因此只拿到另外一批请求的新版本并不足以改变已有查询快照。

### 第五步：写入与查询各有自己的就绪条件

`growingruntime` 自己的 `writeSchema` 是在受序列化 WAL 路径上已经应用的写入定义，`WriteSchemaVersion` 返回它。`dispatchMessage` 处理 Alter 时，先由底层 collection 更新 Schema，再在自保存游标上把 `writeSchema` 设成这次输入，哪怕能够调用的底层更新已经没有新布局，也不能让读取该游标一直停在旧版。新增长段分配时复制这份编码 Schema；旧增长的 `encodingSchema` 并不随之变。测试明确表明，集合更新到一版之后，旧增长段仍保留上一版，新的才拿到新枚举。

分配给新段的头也携带当前 Schema 版本，`handleCreateSegment` 从快照取得并写入头。写事务和 `CreateSegment` 的先后由入口顺序协调，旧段已隔离与段头记录共同决定边界，不是未来新插入每条都在消息体里复制整份全景场清单。节点装载段时用该段的编码版本恢复布局；已封沉默段甚至需要一个保留的精确旧定义，缺失会报告数据完整性问题。

### 第六步：读取与写 Schema 是两个角色

`walAdaptorImpl.GetCollectionSchema` 处理面向节点的查询。需要当前写入定义时走 shard manager 的 write schema；历史请求则通过恢复模块取得准确版本。它先检查这是主 WAL 且可以工作，再读取快照。`QueryRuntime.CheckWriteSchemaVersion` 在应用屏障后检查各个关心写入的模块是否到达足够版本，低于要求返回服务未就绪，避免把读侧可以先捕获旧 Schema 误认为它已经有新布局能够写入。

同理，`readSchemas` 池为多个捕获点共享对应 Schema 的稀缺资源，各视图的 load-version 还决定数据、索引是否适用；取旧基础时不把最新写入版本一起提升。代价是要在装载优化中多维护几个身份，但能防止一种隐藏错误：后台先以新版本算布局，再修改已有段的引用字段，最后旧查询发现列消失或类型不同。正确时不等待读取停止，而是某个版本到达自己一致的基础才继续。

### 第七步：建新、删列不要求重排已有二进制布局

`createSegment` 头把版本随分配固定，后续写盘器使用 `growingSegment.encodingSchema`，把读入的插入转换到它的列。`applyInsert` 对缺列有明确的跳读与告警，而不是让旧段无声切到最新定义。对于刷盘，`flushPack` 中也有自己的 `Schema`，用来解释该包的对象路径、列、特征和统计。将它写成新集合版本的副本可能误按不存在的列解包，版本号不是在文件完成时临时选择的参数。

删除列与添加列不能按一种全量重写操作看待。旧段文件仍可包含旧列，查询知道读哪版时就不需要假装那些列在新 Schema 中。要求新读版本看到的数据文件、旧段和索引由查询计划分别处理，新增列为空或不填与旧行缺值语义不是改变旧段的列数据。不同服务可能在更晚版本形成已删数据的可见视图，但要求对应索引和清单完成，所以单看新 Schema 的字段名单还不足以宣布某些列已物理消失。

### 第八步：版本对齐靠保存边界和引用，不靠全节点心跳

`queryresource` 的构建调度在不同视图的读、装载与数据版本上设定依赖。已有查询资源引用会绑定其捕获定义，最后的旧版本引用释放后，管理器才会推进自己的回收边界。`SchemaCleanupPlan` 先按发布的 WAL 重放底线保留所需版本，也保留仍在使用的段创建时定义；对旧段要结合其真正的 `SchemaVersion`。因此旧版本可能不再用于新写入，却仍为新旧段决定解析或支撑尚未结束的读取。

它先给不再可达且不受保留依据保护的正常历史标上清理状态，并把持久化结果放到另一轮才删。只迁移本身带有 schema 信息的脏快照，不能拿本次未保存检查点当回收依据。`MarkSchemaCleanupPersisted` 只按已捕获的身份移走已保存的标记，避免并发的增加定义被误删。这里所谓版本“齐整”是有条件的前缀和引用守卫：一些节点已观察最新，另一些正在追赶旧版本，回收端根据真实最旧引用决定哪些资源可退。并没有一条全局原子时钟把所有人同步停下。

### 第九步：恢复与其他节点走相同历史但不同进度

调用者可通过 `SchemaChange` 或携带定义的 `AlterCollection` 进入历史。VChannel 恢复持久化出通道定义，段按各自的版本挑选，尤其旧型仅由 DataCoord 拥有的沉默段，创建时间不能当作它一定是已有分配时间的依据，必须以存储的 `SchemaVersion` 为准。此处 `restoreSegmentSchema` 的注释直指这一易错点。后到节点的读版本可能滞后，但读到的输入会指明准确定义，不必先经过一个未保存的最新指针再猜回去。

恢复和观察的重复追加都用同一个 `hasSchemaVersionLocked` 检查同一时间与内容的历史项；同一次演化的有界序列也不应仅因其来历是恢复就无限重复追加。正常多节点、慢启动和归档后的旧段需要同一套约束，否则一页只写消息广播会忽略数据能否读。面向多时间点和重启观测的恢复材料也要一起保留；不适用的版本条件导致明确错误，比读到被改写的未知列名更容易检查和修复。

### 第十步：缓存与 DDL 的回调不是另一份编码版本

头部的 `CacheExpirations` 指明有些缓存事实需要在变更后失效，但失效时机和存储布局抢占是不同问题。因此改变描述时，可以在节点先收到尚未改变的段索引缓存，随后按各自身份处理；不能为旧请求把全体的索引缓存强制清掉。`DroppedFieldIds` 则汇入回调，索引清理如有级联要求须完成自己的更新和发布，不要把从某段删除参数当作所有这些维护目标已结束。

关于所有 Schema 变化的设计来自代码的现实限制：每次都为全体重写已有列会增加与用户查询无关的写放大，而保持旧段让列表随增长演化需要更多精确的历史和清理控制。新版本必须与对应的插入分配、删除可见性相互匹配，数据被读还是被删取决于定义和前述段自身的版本。这样的设计牺牲了“只有一个最新字段清单”的简单，用具体的版本存储和就绪检查换来可解释的兼容窗口。排查不同时间的列错误，应同时对照捕获定义、段编码、精确可用条件和读索引版本，而不止比较协调者当前的 `CollectionSchema.Version`。

## 一次操作里数据怎么变

考虑时刻十的查询 Q10 已捕获旧版定义，旧段 A 以该版列结构存在。时刻二十的更新仅添加一个可空字段后成为新版。RootCoord 构造带掩码的更新并广播；VChannel 接收它时把封存范围固定在边界前，先前插入归旧段，随后分配的新段 B 拿新定义。新的数据写进 B 时以新列布局储存，而 Q10 继续可读 A 的旧列与有限的新增范围；它不会突然把 B 的字段栏当自己已有的固定位置。

若某节点先看到查询读版本，并未把写入前沿追到二十，它在这里无需虚报已能按新版接写。等到观察到变更并推进自己独立的写游标，新分配才使用该版本。旧段不是立即关掉旧列：已经在列文件中的内容，即使某次查询要求记录较晚，也由段和计划决定如何组合这些列，而不是把旧字节当场理解为另一版。若新字段要求统计和过滤，对应的统计文件或索引也可能在稍晚的版本才由后台完成；这个过程中可以明确读到数据布局正确的响应，却不能据此假定任意列的最新索引都已加载，其他数据版本仍可能只对较早对象是正确范围。

再看另一个节点，它可能已经看到提交和新版写入，却发现历史中原来用于读取的旧版已清理；对精确旧版的请求得到不可用，与尚无最新版本的暂时等待指向不同处理。正常可用参考与清理完成之间的中间过程，也要以引用释放和重放底线为依据，而不是把“消费位点已过某条消息”当作可以丢掉所有旧对象。于是同一个集群里既有已按新版接写的位置，又有按旧版服务的历史查询，这是版本选择与进度分离的结果，而不是两个节点分别使用了不经过校验的新旧数据库结构。

## 关键取舍

将编码版本钉在段上，能让读取器和新增 Schema 分步发布；这让一次修改不必冻结所有查询或重写全体数据文件。代价是系统要保留并选择很多版本、识别每一种正确编码，以及处理函数、索引和统计对布局的依赖。若硬使得每个查询都使用最新版本，会获得较少版本表，却需要查询等停或退避，并可能迫已有列重排。现行实现选择保留段和读版本的边界，而不是在变更瞬间全量更新。

广播里的头部足以指定新操作，却不能单独证明所有节点已有就绪的索引和视图。把多副本的观察、写入路径、查询准备绑定到不同身份，使一个节点可以提前服务写入预备，另一个节点仍读旧版本。这个分工有利吞吐，但也让排查必须对比对象类型。历史保持与回收增加存储，而带版本的可靠恢复和旧段兼容是它的理由；让变更的参与工作都归到同一个事务也不现实，需要为每个外部请求与内部异步任务说明完成发生在哪一层。

## 边界与常见误解

- “字段变更随消息下发”要按代码写。集合的 Schema 添加、删除、改属性通过有版本的更新消息传到 VChannel；`SchemaChangeMessage` 也是单独类型。并非所有 `AlterCollection` 的属性编辑都会递增并替换编码版本，不能把所有节点改成轮询最新 Schema 或写成完全一致的瞬时切换。
- 版本对齐不是所有节点必须同一版本以后才视作成功。各路工作在已观察消息、写游标、段编码、查询读版本上可以谁先谁后；发消息成功不表示所有索引和视图均就绪。读侧未达到写要求会按相应服务错误报告，回收也需要引用和重放底线，不该为了快而强行驱逐旧版本。
- 新 Schema 不会把已经写完的旧列当场重新解释。版本零是有效编码，而且精确查询与“当前历史版本”不同；迁来版本缺失时不能用一个已有人读得通的同名历史结构默认批准。删除还涉及索引级联及对象存储，新列清单不等于物理文件立刻清理。
- 节点层之间使用的 Schema 版本号、消息协议版本和以时间表示的数据可见版并非同一个标尺。能在查询时看到某个新字段，也不能据此断言全部旧段按该版编码，或者不读取其他数据版本就能做全库陈旧索引清理。

## 源码落点

写端从 `internal/rootcoord/ddl_callbacks_alter_collection_schema.go` 的 `broadcastAlterCollectionSchema` 起读，观察 WAL 的 `internal/streamingnode/server/wal/interceptors/shard/shard_interceptor.go` 中 `handleAlterCollection` 的封段与头填入。版本历史和精确查询看 `wal/vchannel/view.go` 的 `GetSchemaLocked`、`ObserveAlterCollectionMessageV2` 和 `wal/vchannel/schema.go`；当前写入与历史版本的取用看 `wal/adaptor/schema.go`。编码、读视图、清理分别看 `wal/vchannel/growingruntime/dispatch.go`、`queryresource/runtime.go` 的 `CheckWriteSchemaVersion` 和 `vchannel/schema_gc.go`。

## 参考

[Schema 变更广播](https://github.com/milvus-io/milvus/blob/master/internal/rootcoord/ddl_callbacks_alter_collection_schema.go)、[WAL 变更拦截与段版本头](https://github.com/milvus-io/milvus/blob/master/internal/streamingnode/server/wal/interceptors/shard/shard_interceptor.go)、[VChannel 历史与精确版本查询](https://github.com/milvus-io/milvus/blob/master/internal/streamingnode/server/wal/vchannel/view.go)、[写入游标更新与段编码](https://github.com/milvus-io/milvus/blob/master/internal/streamingnode/server/wal/vchannel/growingruntime/dispatch.go)、[依赖引用和版本回收](https://github.com/milvus-io/milvus/blob/master/internal/streamingnode/server/wal/vchannel/schema_gc.go)。按本机源码核对。

## 与主核 / AI 的关系

向量索引和相似度计算可以继续使用自己的数据布局与读版本；变更消息在内部传递时不需要把旧索引作废或让另一台 AI 模型参与判断。对知识库应用，新增嵌入列、附加的可空标量字段和开分析器都可能改变写入模型适配器，但哪套应在何时生效要看实际表结构、已捕获查询和写入路径。已经生成的文本或向量不会由 Schema 变更自动重算，不能因为新请求带较大字段编号就跳到别的嵌入空间。新的在线过滤若另有专门大小的索引，还需要等待其构建；它属于查询计划和服务就绪，不是这封字段列表消息只需广播一次就能自动完成的服务端特效。

<figure class="wiki-viz" data-viz="milvus-f89-alter-version-map" data-kind="graph-relate" data-title="变更消息到各节点版本切换的广播图"></figure>

<figure class="wiki-viz" data-viz="milvus-f89-read-write-layout-diff" data-kind="state-diff" data-title="同一个消息对象由不同观察者按版本读取"></figure>

<figure class="wiki-viz" data-viz="milvus-f89-version-wait-route" data-kind="flow-chart" data-title="读到未观察版本与历史不可用不是同一条分支"></figure>

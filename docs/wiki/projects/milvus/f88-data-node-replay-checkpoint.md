---
project: milvus
feature: data-node-replay-checkpoint
title: 消费者位点与重放恢复
page_type: feature
schema_version: 2
refs:
  - path: internal/streamingnode/server/wal/recovery/recovery_storage_impl.go
    symbols: [RecoverRecoveryStorage, installCheckpoint, runLiveScanner, consumeDirtySnapshot]
  - path: internal/streamingnode/server/wal/recovery/recovery_stream.go
    symbols: [runBoundedRecovery, buildInitialRecoverySnapshot, buildIdempotencySnapshots]
  - path: internal/streamingnode/server/wal/recovery/recovery_persisted.go
    symbols: [recoverRecoveryInfoFromMeta, vchannelMetaMap, segmentAssignmentMetaMap, validateRecoveredViewMeta, newSummaryManager]
  - path: internal/streamingnode/server/wal/walview/types.go
    symbols: [VChannelWALView, VisibleSegmentSnapshot, VisibleSegment, FlushedSegment]
  - path: internal/streamingnode/server/wal/vchannel/growingruntime/segment.go
    symbols: [growingSegment, applyInsert, ensureCSegment]
  - path: internal/streamingnode/server/wal/vchannel/queryresource/manager.go
    symbols: [Manager, retainsReadBaseLocked]
  - path: internal/streamingnode/server/wal/idempotencyview/retention.go
    symbols: [RetentionConfig, LoadRetentionConfig]
---

# 消费者位点与重放恢复

## 先讲个场景

流式节点在写完一批数据、还没把全部状态保存下来的间隙重启。业务不希望已上传列文件又丢失，也不希望把上个进程已经接过的日志再当成一遍全新的插入。内存索引、段清单、已确认位置和待确认消息分布在不同的持久材料里，数字未必一致。恢复过程必须让已经保存的数据文件先可读，再对未完成日志做有界回放，最后把新视图交给实时消费。此处讲当前 StreamingNode 的 WAL 恢复，它重建写侧记录、读视图和有效范围，再恢复消费。传统的数据节点经消息中间件消费、由消费者组保存消费进度的说法作为历史背景，不是本页所依据的完整实现。真实的问题是同时回答两个：从哪个已有位置读，已经存在的持久数据能确认多少范围；没追到恢复屏障前，谁可以请调用者看到这份数据。

## 一句话职责

恢复层的职责是在进程重建时，用持久恢复材料形成可追溯的起点，重放真实 WAL 以补齐有界前缀，再统一继续观察实时记录。恢复检查点、事务前缀、模块进度和启动屏障各有不同边界。、事务前缀、模块进度和启动屏障的集合。消费者不是在重启后从零复制所有记录；数据文件、分类的删除日志以及幂等缓存各按自己有效范围加载或补读。

## 机制是什么

### 持久开始是一份恢复快照

`RecoverRecoveryStorage` 接受调用者给出的 `WALCheckpoint`。它先用该检查点和通道信息建立存储对象，调用 `recoverRecoveryInfoFromMeta` 从目录读虚拟通道、段分配、摘要以及必要的历史 Schema，再做范围与版本检查。并非只读一个数字。持久快照可能包括已经写入对象存储的包和待发布的清单，以及已经观察到、还需要再次接收的操作。检查点中的 `MessageID` 给读取与续播以锚点；`TimeTick` 是相应恢复前沿，控制元数据还要另存自己的重放边界。

### 恢复扫描的起点和终点

`runBoundedRecovery` 用 `StartCheckpoint` 建流，传 `RecoveryBarrier` 为给定的启动消息，并要求切换物理 WAL 时停下踩过的窗口。它不根据内存刚见过的尾部构造一套虚拟位点。不过 `TimeTick` 高于恢复检查点的记录才进入普通观察；`TxnTombstones.Observe` 与底层事务拼装必须先看到有需要的旧片段。源码专门说明，较早的事务分片可能组成一个最后提交在检查点之后的完整事务，因此过滤必须放在拼装并排序之后。屏障必须同一 WAL、同样的时间与消息身份，不是只认时间戳。没有在屏障前收缩到有效范围的结果不算恢复完成。

### 每个模块处理自己的那部分

读取有界前缀不等于在进程里复制全部数据库。写侧按段聚合已有分配、段内持久范围与需要增加的条目；删除根据转换日志补充；幂等摘要保留近期网络重试事实，离开 TTL 与容量的旧事实不参与本次承诺。观察者还会向旧查询版本遵守引用释放的边界，因此最新 Schema 与现有读视图并不共享一个随意更新的游标。恢复使用这些模块的机制，而不是让所有参与者重复解释每条记录的同一份字节。

## 数据结构长什么样

| 结构 | 主要成员 | 恢复时解决的问题 |
|---|---|---|
| `WALCheckpoint` | `MessageID`、`TimeTick`，以及版本标记、复制相关进展 | 有界重放的锚点；独立控制位置可能领先普通检查点 |
| `RecoverySnapshot` | 恢复检查点、`RecoveryBarrier`、`WritePathRecovery`、事务缓冲区与墓碑、摘要恢复 | 收集最大已知状态，给需要重新明确由哪套运行时接管的事实提供材料 |
| `VChannelWALView` | 集合和通道、读写的前沿、读/写 Schema、`VisibleSegmentSnapshot`、`TransformLogStream` | 捕获一个版本的可见段、文件位置、删除重放流，而不是一份无版本的全局抄本 |
| `VisibleSegment` 与 `FlushedSegment` | 分配元数据、封存或刷盘位置、版本、持久资源与消息；单独一张不可查的已刷段表 | 待服务段和仅用于幂等跳过者分开，避免改回增长段 |
| `RecoveryTailSnapshot` | `RecoveryTailBytes`、`BlockingBytes`、`PublishLagBytes` | 当前恢复缓冲、阻塞积压和尚未发布的字节；不是实际全库大小 |
| `RetentionConfig` | `TTL`、`MaxSize`、`MinCount` 的语义 | 受保留窗口约束的恢复事实不是可以无限重演的既得承诺，`MinCount` 还是实时偏好 |

不同的持久材料并不保证同时看到同一批全部数据。`WALCheckpoint` 把消息位置与时间放在一起，才能定位和过滤；只有时间不足以证明读取的锚点，只有末条消息也不能表示启动只等待它。`RecoverySnapshot` 汇总的是初始写侧的恢复材料，在其中有通道、段、摘要及事务上下文，使系统知道该按哪套语义继续；其中每一块仍受相应的可应用前沿限制。

`VChannelWALView` 把读 Schema 与写入分配和编码的 Schema 分列。前者服务确定的读视图，后者由当前分配边界决定；看不见这条分离，就容易把已经刷到文件的老段强行按照最新字段重排。视图里的 `VisibleSegmentSnapshot` 记录可服务段及其数据版本，段条目还带持久资源与可能留在日志中的数据。公开的 `FlushedSegment` 标签只是历史重放中的幂等记号，不能被拿来找增长数据或替换搜索段。查询资源因此在发放读版本时持有对应的文件、Schema 和索引资源；恢复推进再快，也不会越过仍旧被保留的版本释放它。表里没有永久的单指针能代替这些各自负责的数据对象，这就是结构分层的必要性。

## 怎么实现的

### 第一步：已经拥有的元数据先弄清楚

`recoverRecoveryInfoFromMeta` 读取 VChannel 和段分配两组列表，在检查重复键后建立内存表。同时新建摘要管理器，调用其中 `walsummary.Manager` 的恢复入口，并读取旧恢复材料。此时只取得恢复起点，并不意味着已承诺每条持久记录都有可用文件。校验说明当前基线、旧版本和持久格式是否相容；保存与重放之间的缺口只能根据源码的解释规则处理，不能用“新程序理解所有旧文件”跳过格式核对。

恢复目录能够与对象文件分开保存。`WALRecoverySnapshot` 包含段元数据、VChannel 状态、删除和缓存所需的摘要；恢复据此知道某段清单或其删除证据在哪些位置。对于仍处增长或已经结束而没来得及记下一个检查点的对象，文件或分配信息决定该重建到哪里。恢复的主要任务不是猜测孤立文件是否有效，而是将能验证的证据接入确定的段与范围。

### 第二步：有界窗口由屏障收束

`runBoundedRecovery` 利用由位置启动的恢复流。从流取消息，先让事务墓碑和事务拼接查看所有相关输入，再做时间过滤；有新的数据才发到恢复存储的 `observeMessage`。当物理 WAL 切换点对应另一个 WAL 时，严格确认边界值递增并换到下一段恢复流，保持同一启动屏障。它不能因为一种底层日志不适应新连接，就把剩余缺口说成自己的恢复已经完成。

遇到取消、读错、无意提前结束的流时，需要向启动者报告。若消息或组装后的提交还不符合条件，回溯读入较早分片也不在该处丢弃。此处读出的屏障是启动阶段有限的前缀；其达到之后不再用同一个有界循环扫描整个运行期，而是继续让当前流实时观察。后续仍在源中的记录，不属于上个进程崩溃前的无尽增长。

### 第三步：初始状态如何变成可衔接的运行时

到底后调用 `buildInitialRecoverySnapshot`，在其中附上屏障、事务缓冲和墓碑与幂等的恢复结果。这个快照是构造后续运行所需的数据关系，不是先直接让所有查询看到它。`RecoverRecoveryStorage` 在后台持久化、回收、实时扫描开始前，先通过回调安装恢复视图、报告可用前缀；如果回调传入 `WithQueryViewRecovery`，注册的是待使用版本引用。

这个安装次序不是装饰。读视图可能还持有旧版本的 segment、schema 与索引资源；若先运行回收并移掉它们，重建的读视图可能没有依据。新节点的查询所得必须来自这些视图的绑定。先创建恢复记录，再推进消费与回收；能够取到文件，并不保证还能保留上一次请求的查询版本。实际完成范围，既有启动回调，也受查询节点对本版本的装载与保证时间约束。

### 第四步：把摘要和幂等请求从日志恢复

幂等恢复并不把所有历史请求无限记住。`buildIdempotencySnapshots` 从资源恢复信息中选出受 `RetentionConfig` 限制的最近有效事实；`TTL` 与 `MaxSize` 是保留范围，`MinCount` 只会在实时缓存容量上影响最低保留数量，恢复源码注释明确不把它当硬性保底承诺。一个请求的重试在有效期内可以命中恢复的提交事实，这避免盲目再试再次插入同主键；不能用这套缓存保证某次永久无重复，也不能借此承诺消费者指针失效仍可以永久重试。

WAL 扫描还有自己的 `TxnTombstones`，它用于判断同一个事务是否已到某提交或能够被合入。摘要持久化面对的则是可验证的事务与幂等结果。两个表都不是将消息原文从 WAL 删除的必要充分条件：内存中的还原和持久保存，靠群集的脏状态保存及后续可截断点相结合。恢复副本不会把每项生产客户端的临时缓存当作公共状态。

### 第五步：幂等已经完成的段不让重放再长一次

恢复视图中的 `VisibleSegment` 和 `FlushedSegment` 告诉运行时两类不同任务。普通可见段要按持久元数据加载已有插入文件，再查看是否还有增量数据；解析持久范围时，文件含行或所在版本是检查依据。已经刷盘的段只剩用于让迟到消息不重复的对照，不是把它再加入搜索。`growingruntime` 的 `applyInsert` 使用段的 `encodingSchema`，并可从 `replaySkipThrough`、文件对应的持久水位和完成标志剪掉已经完全由持久数据覆盖的记录。

这里说的不重算，不等于不论版本一律忽略所有数据。`MaterializeInsertRequest` 可在纯文本或相似日志中补出函数字段，`TransferInsertMsgToInsertRecord` 只向段能解释的列转换，然后 `Insert` 到增长引擎。对于已经处于完成状态又遇到超范围时间，代码给出过期封口错误，而不是把它当新数据追加。这是恢复为什么需要持久段信息，而不能只按某一次指纹式去重的原因。

### 第六步：从恢复扫描接到实时观察

真实模式不是永远由启动循环推着它走。恢复达到屏障后，`RecoverRecoveryStorage` 启动保持打开的 `runLiveScanner`，已有恢复结果先登记为当前资源，之后继续把新日志和应用送进运行时。读侧的异步构建会捕获快照，再把捕获后的事件传给同一个视图，从而让快照与后续增量按顺序接续，而不是在装载旧数据期间漏掉新插入。

`observeModulesMessage` 将模块推进与消费边界联系起来；另有查询屏障这类不需要删除负载的消息，可以推进可观察转换范围。日志读取进度、模块已应用范围和摘要保存点不是同一条线。实时消息可以已经读到，但某段依赖对象装载完成后才可作为保证读取；反过来，退出的旧进程无法读取日志不代表这一步只能从头重新加载全部段。恢复要能暂停观察、建立视图并持续接管。

### 第七步：持续保存让它下次不必都重来

恢复目标不是只在启动时正确一次。`consumeDirtySnapshot` 冻结包含检查点的脏状态，取当前已完成进度、摘要覆盖和恢复尾部，抵抗保存窗口内变化；后台把清单或段状态及摘要写入恢复存储。新快照持久化之后才让检查点前进。当只完成了一小部分时，下次就仍需从旧区域重放；当状态尚在内存里，已经上传的文件也可能通过恢复对账重新挂回，而不是变成另一个已存在用户段。

因此一个看起来更短的重放时间，并不由“启动很快”单独决定：上次把多少数据写文件、多少元数据已经落盘、上次等到哪个保存边界、这次保留的日志还有多长，都影响恢复工作量。`recoveryTailController` 和积压指标可以在恢复与后台推进之间作速率调整，不会把未完成的段提交变成已经持久。用它们排查停顿，需要看阻断字节和发布积压，而不是只盯库里的最新时间戳。

### 第八步：删除与新建段走它们自己的恢复账本

新版冷读不把所有记录压成一种列末状态。`TransformLogStream` 为删除回放选择日志和单调区间，仍不能覆盖的删除送至相关段；实时与恢复使用相同类型的输入流，但使用不同的稳定起点。`VisibleSegmentSnapshot` 同时包含增长段和 `FlushedSegment`，是因为删除可能需要知道哪些段已经被提交或哪些版本仍未公开。`Only applyGrowing` 与 `applyTransform` 不是一项许可，插入消息存在也可能已经推进另一条前端，不能把所有未处理消息都按同一个差集排入。

恢复的删除、清空、Schema 和查询边界有自己的数据类型。有些页把 `QueryBarrierEvent` 称为恢复或持久边界，但源码在这个类型上明确注释它只是一个按序应用的 VChannel 时间屏障，没有数据，也不证明恢复持久化或日志保存；不能拿来替换检查点。读取延迟和桩模块在恢复中可能以卡住旧水位为代价，保证旧视图仍可读，不能只为降低恢复时间强行清掉它。

### 第九步：未能恢复时保留原因和位置

流提前关闭、事务不完整、读取返回错误、缺少必要历史 Schema、冲突的恢复元数据都会影响从哪继续或能否继续。只将空集合当成功会与“不需要恢复大量数据”混为一谈。`validateRecoveredViewMeta` 可以在确认旧格式后归一化可解释的默认项；无法验证的历史来源和明显损坏仍要报错。`recoverQueryViews`、重启后是否可从已持久化摘录追到屏障，都要在装载真实查询视图前判断；否则后来才发现错误只能给用户随机失败。

开源代码中也有 `RecoveryBarrier`、`LastConfirmedMessageID`、查询可见时间与内存推进位置等适合对比的数值；恢复文档不能自行承诺“重新启动从最后一个 Ack 永久无损续读”。源码真正重复观察旧事务、恢复未保存的幂等前缀，并分别处理格式、摘要、读视图和历史内核资源，目的正是避免启动瞬间将过期和不完整的范围误当全量。原清单把它概称为数据节点从位点续读，方向上有对的一面，却漏掉了现代流式组件及其分层状态。

### 第十步：为什么恢复不必等于全量重建

全量从零扫描会扔掉已有对象及摘要并非恢复程序目标。此实现区分已经确认保存在对象文件的字段与只存在内存的记录；前者加载到查询所需的段，后者需新的日志覆盖，查询为不同版本持有所需引用。对象文件与日志会在同一段时间里各有不同的完成度，允许“已上传尚未提交”“已提交尚未建成索引”“后来版本已存在而旧查询仍合法读旧段”。理解这些差异可解释为什么不重不漏需要多处证据协同。

`RecoveryTailBytes`、阻断字节和发布积压提供的是待重放痕迹的规模。消费进度前移可减少下次重放，而装索引、登记视图、客户端上线时间不在一个位点数里。排查一句“不可见”应先确认是否屏障已到、文件是否可用、对应版本和查询索引是否就绪，再看本节点的加载。回放过程当然可以再次快速走完条件满足的增量，它并不免费。只把恢复时长归因于机器慢，会漏掉恢复范围不匹配或参考状态保存落后这两个关键原因。

## 一次操作里数据怎么变

假设旧快照已在某条持久数据文件的边界内保存了段 8 的前若干插入；WAL 还留着创建段 8 的消息、之后的分片和携带删除的转换日志。新进程有检查点和恢复元数据。它先按段视图读取已有文件，真实数据段按持久范围加载，读查询也会被登记在相应版本上，不会将增长段的查询随意接到一个“只有名字”的对象。

随后恢复流按 WAL 顺序观察。段 8 的插入分配到自己的段，旧边界内的文件记录已经提供的数据不重复插入，尚未在持久范围中的增量按段应用。若存在某事务的几个片段，恢复器先把它们拼成完整提交再过滤这个提交的推进，不能简单地只放行每一个时间足够大的片段。删除则用转换日志流对覆盖到的段生效；缺少需要处理的范围不能绕过报错。每个模块已走过的前缀可能不一样，这正使它们保存各自的游标。

恢复追到指定的 `RecoveryBarrier` 时冻结运行输入，构造可供新读版本绑定的状态；这时同一个 WAL 又被打开以观察后继。之后还有同业务主键的后一次提交，它走实时路径，不会替代旧段的跳读边界。若中途读到超出当前保留范围的空缺，错误使这次启动停在未完成；此前发布或已写入文件的段仍然存在，不能把这些成果清空来当成重新建库。修复应针对保留的日志资源或确定的格式、元数据冲突，再让恢复重新读足该前缀。恢复成功所换来的也不是一个不可改变的数据库时间，而是以启动屏障为界的稳定状态与继续读的能力；后来每一批写入和删除也不能跳过自己的段持久化或查询版本规则。测试这一过程时，单独看“程序启动时间”会漏掉实际要重放多少以及有多少引用和版本需要加载。可靠的解释应同时给出文件边界、日志前缀、屏障、日程之外的后继和可见性要求。

## 关键取舍

以现有文件为起点，可以把启动成本放在实际仍需重放的窗口上，并保留对短期重试的明确结果。代价是恢复小于一个完整数据库事务日志的快照不一致问题：清单、游标、Schema 与删除范围有多重版本，持久化滞后会扩大需要追补的范围。启动边界保证稳定的前缀，却不提供每个请求都有固定等待秒数；日志积压、数据文件加载和查询可见性仍然是不同工作。

让每模块有独立进度可复用增量语义，又让观察拼接和内容过滤难以随意简化。需要完整事务就不能先按时间剪掉巨大消息的旧提交部分，需要段幂等就不能把已刷段重新视作增长段，需要旧查询视图就不能提前把它依赖的旧 Schema 清理。保留证据增加空间和保存开销，换来可解释重启与定位。如果不加范围地承诺永久续读、全量去重，会和源码明确声明的最小 Retention、可读日志窗口及已持久对象的恢复规则冲突。这里真正获得的是这些条件下可恢复、可检验和可校准的系统。

## 边界与常见误解

- 清单把消费者位点理解为数据节点重启后从可靠位置继续读，源码要保留这一方向，但不能说重启永远自动从头无损。`WALCheckpoint`、原始日志的保留、恢复屏障和已保存快照彼此依赖；环境把之前必须重放的范围删去之后，不会因进程能重启就凭空找回它。
- 原清单所谓“不重不漏”不能当成跨越崩溃、重试和保留窗口的永远精准一次。`applyInsert` 通过源时间与持久范围跳过已经属于文件的增量，在线事务缓冲负责自己的门槛；摘要仅活在被配置限制的窗口。缓存过期的同一客户端重试不保证识别为旧请求，由服务或应用层另设约束。
- 不应当把日志已读到最新当成已刷完对应的对象。恢复期间文件先加载、删除可能稍后应用，读视图组装有各自的前沿。`QueryBarrierEvent` 只诠释一个应用边界，不是提交和日志保留的共用标尺。
- 数据节点的概念并非此页唯一可能的底层部署。这里追踪的是当前 StreamingNode 的恢复存储与 WAL，数据协调者的段元数据会配合创建、发布和历史版本；不能把它硬解释成每个旧数据节点在 etcd 存一个消费位点。

## 源码落点

从 `internal/streamingnode/server/wal/recovery/recovery_storage_impl.go` 的 `RecoverRecoveryStorage` 和 `recovery_stream.go` 的 `runBoundedRecovery` 读起，前者连接回调与模块，后者拼装和屏障判断。持久元数据恢复见 `recovery_persisted.go` 的 `recoverRecoveryInfoFromMeta`，摘要窗口见 `wal/idempotencyview/retention.go`。读视图的实际材料见 `wal/walview/types.go` 的 `VChannelWALView`；执行文件剪枝和增量见 `vchannel/growingruntime/segment.go` 的 `applyInsert`、`ensureCSegment`。恢复期查询引用的专注边界见 `vchannel/queryresource/manager.go` 与 `query_barrier.go` 的 `observeQueryBarriers`。

## 参考

[恢复到实时扫描的入口](https://github.com/milvus-io/milvus/blob/master/internal/streamingnode/server/wal/recovery/recovery_storage_impl.go)、[有界恢复与完整事务前缀](https://github.com/milvus-io/milvus/blob/master/internal/streamingnode/server/wal/recovery/recovery_stream.go)、[持久恢复信息](https://github.com/milvus-io/milvus/blob/master/internal/streamingnode/server/wal/recovery/recovery_persisted.go)、[带持久数据与增量的读视图](https://github.com/milvus-io/milvus/blob/master/internal/streamingnode/server/wal/walview/types.go)、[幂等恢复窗口](https://github.com/milvus-io/milvus/blob/master/internal/streamingnode/server/wal/idempotencyview/retention.go)。

## 与主核 / AI 的关系

向量检索可以从恢复后的增长段和已装文件继续工作；已持久索引范围不要求由恢复循环重新计算所有相似性。AI 服务的知识库若在导入途中重启，应该先确认业务提交是否在已持久恢复范围、是否仍有受保留约束的动态字段，以及查询请求使用了什么保证。已提交的向量数据可能已经存在于对象文件，内存或缓存的暂时消失属于另一种恢复。系统重试同一批昂贵嵌入生成时，应由业务幂等键和适配层承担策略，后端的摘要缓存在有效条件下帮助去重，却不是可无限追溯的模型调用日志。

<figure class="wiki-viz" data-viz="milvus-f88-replay-boundary" data-kind="collection-state" data-title="已确认位置与待追范围不是同一个数"></figure>

<figure class="wiki-viz" data-viz="milvus-f88-replay-route" data-kind="trace-path" data-title="重放的接缝：加载旧文，沿边界补新读"></figure>

<figure class="wiki-viz" data-viz="milvus-f88-recovery-branch" data-kind="flow-chart" data-title="恢复读不到所需前缀：检查证据，而非假定全量复制"></figure>

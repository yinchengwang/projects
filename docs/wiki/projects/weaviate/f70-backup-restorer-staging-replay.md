---
project: weaviate
feature: backup-restorer-staging-replay
title: 恢复 Restorer：从备份清单拉齐文件、暂存验收与经 Raft 应用
page_type: feature
schema_version: 2
refs:
  - path: usecases/backup/restorer.go
    symbols: [restorer, stagedDirs, startRestore, restoreAll, restoreOne, validate, validateNodeMeta, restoreStatusMap]
  - path: usecases/backup/restore_plan.go
    symbols: [classSource, classPlan, restorePlan, buildFanoutPlan, resolveShardSource, filterClassDescriptor, restoreFanout, restoreOneFanout, expandParticipantsForDedupe]
  - path: usecases/backup/handler.go
    symbols: [Handler, OnCanCommit, OnCommit]
  - path: usecases/backup/backend.go
    symbols: [fileWriter, Write, prepare, fetch, finalize, validateStagedClassDir, readAndUnzipChunk, validateIncrementalRefs, RestoreClassDir, chunkKey]
  - path: usecases/backup/zip.go
    symbols: [unzip, NewUnzip, ReadChunk, copyFile]
  - path: usecases/backup/coordinator.go
    symbols: [Restore, commit, restoreClasses, restoreRolesAndUsers, releaseSlotOnPanic]
  - path: cluster/schema/manager.go
    symbols: [SchemaManager, RestoreClass, apply]
  - path: entities/backup/descriptor.go
    symbols: [BackupDescriptor, ShardDescriptor, ClassDescriptor, IncrementalBackupInfos, IncrementalBackupInfo, FillFileInfo, compressionTypeOrGZIP]
---

# 恢复 Restorer：从备份清单拉齐文件、暂存验收与经 Raft 应用

## 先讲个场景

磁盘坏了，团队准备把 `orders` 从对象存储还原到新集群。备份清单知道哪些类必须有，但 archive 里也有更早的基础备份：本次只是没有重写那个庞大的旧分片文件，并非把每个对象当作一条独立日志去重做操作。恢复执行器需要按描述把新包与基础链的过去包拉回来，在临时位置组合出可加载的文件目录；协调器等待节点材料和回执齐备，再由 schema 层把结果应用到新集群。

这中间有三次不同的变化：对象存储字节下载到了暂存；Raft 选择该节点要加载恢复的类和分片；查询才按实际情况命中。只看到 `SUCCESS`、只看“文件已经移动”，或把基础备份的 chunk 搬运说成通篇重放 WAL，都会少掉一层。本页沿着普通恢复路径，顺路解释副本去重时的多源拼装。

<figure class="wiki-viz" data-viz="weaviate-restorer-progress-machine" data-kind="step-machine" data-title="恢复推进：暂存、转齐、应用和终态不可混为一谈"></figure>

## 一句话职责

`usecases/backup` 的 `restorer` 为每个分配的分片读取备份描述中的归档 chunk，流式解包到类暂存目录；`fileWriter.finalize` 做目录验收，`coordinator.restoreClasses` 逐类经 `SchemaManager.RestoreClass` 应用。`RestoreClassDir` 只在本机采纳暂存索引目录，真正让配置属于集群要通过 Raft 的状态和应用流程；二者都被调用不等于可直接把其中任何一步说成全集群事务。

## 机制是什么

### 描述符决定拉什么，不是盲扫整个对象存储

[Handler.OnCanCommit](https://github.com/weaviate/weaviate/blob/main/usecases/backup/handler.go) 在恢复分支先解析源节点前缀与目标节点命名，再检查节点描述。普通恢复由 `restorer.validate` 调 `validateNodeMeta`，核对本次 ID、是否为成功备份、版本与去重标记是否一致，校验增量引用。`write files` 按 `Chunks` 和引用里的 `ChunkKeys` 下载，不把一个桶内所有看似合适的包都拿来用。

`IncrementalBackupInfo` 的名字容易误导：在本层，增量意味着本次跳过了基础备份已有的**文件**。引用指出基础备份 ID、文件与可以取回的多个 chunk key。`fetch` 调用 `ReadFromOtherBackup` 按那些键读取，不查询该文件在基础备份里被改动的业务记录，也不是调用某个 WAL replay 接口。基础对象或索引是否持续存在，体现在这些被引用的归档是否可取。

### 下载、解压和拼接是流上的组合

`readAndUnzipChunk` 由 `NewUnzip` 建 `io.Pipe`，后端读线程把 gzip、zstd 或无压缩的字节写给写端，读取端用 tar reader 解条目并写出到暂存目录。下载端和解压端两根执行线通过管道交汇，避免先把整个归档落成一个额外的大临时包。出现流错误时，读取方能出错，`readAndUnzipChunk` 会关闭管道并等待读取线程退出，传播双方错误。

`copyFile` 对 tar 的分片元数据有专门偏移处理，多个部分可以在正确位置上合成一个文件。`fillFileInfo` 或产出的 `BigFilesChunk` 等描述让普通文件列表、大文件分包和基础备份的引用能连起来。恢复依据描述而不是猜哪块就应覆盖哪块；公共实现也不承诺对每份原文件托管端重新计算一段独立哈希。

### 暂存验收不是全量数据完整性证明

`finalize` 必要时对剥离命名空间后的索引目录改名，再调 `validateStagedClassDir`。这个函数检查类暂存目录顶层是否只有期望的索引目录与暂存标记；它拒绝多出的条目并尝试清理；`RestoreClassDir` 会再次检查采纳时的目录内容。流式读取失败、路径异常或结构不合规都能阻断暂存路径，但该层没有用校验和去复核对象记录、向量图邻居或所有 LSMKV 段的一致性。因此下面把“哪些检查会拒”与“坏字节怎么被发现”分开。

<figure class="wiki-viz" data-viz="weaviate-restorer-integrity-branch" data-kind="flow-chart" data-title="从字节流失败到目录验收：两种不同的恢复拦截"></figure>

### 资格、转齐与服务视图是三层

`OnCanCommit` 只是返回本次预约，恢复实际工作由 `startRestore` 启动异步协程，`waitForCoordinator` 放行后才调用文件工作。协调器的 `commit` 收集状态，失败节点会影响进入应用的资格；恢复用部分容错枚举状态，但进入 `Finalizing` 仍要求汇总为 `Transferred`。`RestoreClassDir` 可能搬走已有索引目录，而后 schema 事务仍可失败；所以应用和可见性要单独看。

<figure class="wiki-viz" data-viz="weaviate-restorer-visibility-diff" data-kind="state-diff" data-title="暂存完成不意味着新的集合已经可查"></figure>

## 数据结构长什么样

### 节点与类：一次恢复需理解的两张描述

`BackupDescriptor` 包含节点、ID、版本、状态、`Classes []ClassDescriptor`、压缩信息、身份快照及基础信息。`ClassDescriptor` 把 `Name`、`BackupID`、`Shards`、`ShardingState`、`Schema`、`Aliases` 与 `Chunks map[int32][]string` 放在一起；`Chunks` 以整数编号索引待取 chunk 的分片名集合。`Schema` 和别名是恢复基础设施的代表，不是普通对象属性表。`Shards` 中的 `ShardDescriptor` 有名字、节点、自有文件列表、`BigFilesChunk`、`IncrementalBackupInfo` 与潜在的历史字段。

`BigFilesChunk` 值为 `BigFileInfo`，记录 `ChunkKeys`、大小和修改时间；成对大文件可跨 chunk，客户端因此要合并偏移而不是把每块当作独立文件。`IncrementalBackupInfos.FilesPerBackup` 是基础备份 ID 到一组 `IncrementalBackupInfo` 的映射；每项包含文件与 chunk 列表。`TotalSize` 与 `NumFilesSkipped` 被注释为计算备份大小时用，不作为恢复必需项。`FillFileInfo` 比对基础备份中文件的大小与修改时间，相似就填引用，否则当作本次要打包的文件。

`stagedDirs` 逐次记录已经将要写入的目录，锁保护切片，之后的 `list` 返回拷贝以便清理。`fileWriter` 将 `destDir`、`tempDir`、`sourcer`、`backend`、并发池、日志与 `attemptID` 放在一起；暂存目录里的标记文件内容就是这次尝试的 ID，所以回调错误清理时能区分其他尝试的目录。代号不是分片自己的持久状态，只是这一恢复尝试的存放凭据。`movedFiles` 也仅是由这个 writer 准备的字段，不应据此假定已经对所有目标的分片完成替换。

### 恢复计划：每个目标节点依赖多个来源时把分片裁清楚

`restorePlan` 存 `classes` 与同一压缩类型，内部每个 `classPlan` 存类名、`sources`；一个 `classSource` 含源节点名、该来源的 `nodeStore` 和裁剪后的类描述。`filterClassDescriptor` 保留分配分片的 ShardDescriptor 及它们有关联的 chunk 条目。源码提醒 chunk 编号是逐来源的，不能跨来源去重拼表；所以每个 `IncrementalBackupInfo` 里的 `ChunkKeys` 是完整对象键，而 `Chunks` 的编号在具体来源的 fetch 中才转成类路径。

`expandParticipantsForDedupe` 从归档分片的 `BelongsToNodes` 枚举参与者；把 `SourceNodes`、`SchemaSourceNode`、`DedupeReplicas` 填回本次主请求，检查节点映射无两旧节点落到同一目标。节点和 schema 描述遗漏都可能提前形成错误。这不是用 `NodeMapping` 猜测谁会拉哪个文件，而是源份额来确定每台目标机器要拼哪些分片。

### 文件层与可见性层之间少了一张永不妥协的事务表

`unzip` 保存目的根、压缩读取器、tar 读取器与管道，`NewUnzip` 返回读端工具和可给后端写的 `io.Writer`。文件位置只是暂存路径，不是目录尺度的全局事务日志。`RestoreClassDir` 返回给 Raft 使用的函数，它在指定数据根下找暂存类目录、按小写名确定索引目录、移动它，并忽略持久标记、合法检查后拒绝不合规外来项；最后对该类试图删掉残留。它不在这里编辑业务记录，也不是独立数据库维护命令。

## 怎么实现的

### 资格校验：从全局选择缩小到节点可读的文件

外层 `Scheduler.Restore` 决定恢复选择与全局要求，协调器解析要用的节点。节点 [OnCanCommit](https://github.com/weaviate/weaviate/blob/main/usecases/backup/handler.go) 根据 `NodeMapping` 调 `originalNodeName`，拿旧节点名做读取前缀而不是沿用迁移后名字。普通路径 `validate` 读对应对象存储里的节点描述，`validateNodeMeta` 检查它确为请求、显示 `Success`、版本可恢复，只有达到要求的版本标记才允许去重描述。之后 `validateIncrementalRefs` 检查基础 ID 和 chunk 键是否指向合规位置，`validateNodeMeta` 也复查增量引用。描述截断或不合规不会因为下载线程有空就开始被当成完整数据。

普通路径要求本次并非被设计成单副本归档的 thin descriptor；要还原去重包，协调器必须走展开参与节点和 fanout 规划。只读一个指定源的薄包往往没有别的归档存在那里，`Handler` 对此直接报错。但节点描述的判断并不是全文哈希校验；成功字节的真实性与这一段的关系，只能够讲到能验证什么。

### 协调器的准备：先把文件资格和协调槽分开

[coordinator.Restore](https://github.com/weaviate/weaviate/blob/main/usecases/backup/coordinator.go) 每次生成空尝试编号时设 UUID，先用对象存储里的取消状态检查是否已经 Cancelling，避免重置别的工作占用的槽。随后自己的 `lastOp.renew` 取槽，重置 `Participants`，准备本轮描述。去重包先展开源节点和确认可解析，再 `canCommit` 发起预约；成功后状态变 `Transferring`，写全局 `GlobalRestoreFile` 供立即查询，再派发执行。这个所谓初始写使状态可定位，不保证所有内容已经恢复。

`commit` 恢复模式用 `toleratePartialFailure=true`。源码里它允许先观察参与者完整回报，而不因个别节点早期失败就立即停掉对全部回执的汇总；最终会合并取消与失败原因，不能据此推出一定可做完整应用。只有描述达到 `Transferred` 才从该条件进入 `Finalizing`。进入 Finalizing 之前还读取存储取消标志，并用槽标记检视本机取消；最终应用期间则不同，默认外部取消须等应用完成结果，源码用 Finalizing 的持久阶段阻拦切换。

### 节点预约与放行：先登记尝试，再运行恢复工作

`restorer.startRestore` 在槽里已有同 ID 的取消阶段时返回等待错误；调用 `lastOp.renew` 若发现别的工作占用就直接报错。占据后设置 `waitingForCoordinatorToCommit`，用 `stagedDirs` 建本地凭证，后台函数先 `waitForCoordinator` 等到匹配的确认或错误。超时便记录失败，不会无限期等待挂接的协调器。确认之后建立取消上下文，按传入的 `work` 去执行恢复；任务终结更新 `restoreStatusMap` 并重置槽。

直接恢复的 `work` 是 `restoreAll`；去重于 `Handler.OnCanCommit` 中先由 `buildFanoutPlan` 读各源元数据，再 `restoreFanout`。两种实现殊途同归：以目标节点为单位枚举源；由 writer 处理取包、解包或位置检查。`AttemptID` 和 `restoreStatusMap` 用于让暂存清理和状态查询区分本轮尝试。节点槽重回空闲不凭时间自动，进程重启后也不能读取所有 contexts 和通道作为现在的预约。

### 暂存位置：每个类先清自己，再经 writer 读入

`restoreAll` 先看上下文的取消，每个类前再检查；每类 `restoreOne` 新建 writer，注入 CPU 比例、已记录暂存器的回调以及本次尝试编号。`restoreOneFanout` 对无普通分片可读的参与者也会调用 `prepare`：源码解释道，若上一轮废弃目录仍留下，后续 `RestoreClassDir` 可能误采它。因此不能以“这个节点没有要拉的文件”为理由，让任何旧暂存目录一直留给 Raft。

`prepare` 在 `os.RemoveAll(classTempDir)` 之前通知回调记录，随后重建类目录和暂存标记；即使清理目录时只成功了一部分，再次失败时上层仍有机会识别其凭据。执行目录名按命名空间剥离后的 `materializedName` 构造，它要和 schema 应用时查找的名称相合；对象存储的常量键则仍依据归档原类名。`Write` 遇到无分片描述时直接返回，fanout 则在 `prepare` 后检查预期分片为零。选择合理的空类目录有协调背景，但不能把省略取包当作拥有缺省分片数据。

### `fetch` 的并发：不只拉本包，还拉离本次存档的基础 chunk

普通 `fetch` 为读取任务创建有取消传播的 ErrorGroup，限额为 `fw.GoPoolSize`。先循环 `desc.Chunks`，用 `chunkKey(desc.Name,k)` 造 key，`store.Read` 从本次节点前缀读来；随后遍历各分片 `IncrementalBackupInfo.FilesPerBackup`、每个备份 ID 下的若干记录和 `ChunkKeys`，调到 `ReadFromOtherBackup`。普通分片数据与基础备份来源有先后提交，但组一直运行到等待结束；并发有限额不等于传完一块才启动下一块。

去重 fanout 的 `fetch` 每次指着一个 source 的 `nodeStore`，按它被分配的 `Shards` 复现普通路径。类级循环按源顺序调用，多个源的结果都落到同一类暂存根。某些文件块能跨源共存，前提是描述与文件偏移正确；不把 `chunk-0` 的语义在不同节点之间合并。协调器对备份的描述选择与交接不改变这条恢复管道。

### 从流到磁盘：tar 偏移、错误传播与收尾

`NewUnzip` 的读端在 `ReadChunk` 内选择 gzip、zstd 或直接 tar。对每个 tar header，先经 `diskio.SanitizeFilePathJoin` 限定目录，遇目录就创建，普通文件才调用 `copyFile`；溢出或损坏的文件内容触发读错误。`readAndUnzipChunk` 下载端把数据 pipe 给解压端，等双方汇报，保留真实错误；解压提前 EOF 时，关闭读端使上游解除阻塞。这里的后台读取来自归档流既有格式，不是一个业务 WAL 记录号序列。

最后 `finalize` 检查最终目录条目；所有取包、目录或无分片路径仍要经过它。恢复迁移记录属于这一个源会读、应用重启维护的另一观察点：`restoreOne` 调 `AdoptRestoredMigrationRecords`，让节点映射后的记录归属于目标节点，避免已迁移索引按旧节点满足不了本地检查。这就是为何节点映射关键在 **node-meta 的旧前缀、归档文件本身、目标应用后的关于索引** 三面，而不仅是一改 MAP。

### 完整性界限：格式、目录与业务一致性的不同

`validateNodeMeta` 对描述和引用做静态检查；`readAndUnzipChunk` 检查实际读、解与写；`validateStagedClassDir` 检查暂存条目范围。这些条件通过时，能说保存到要求的目录里并有正确的形状与名称，不能单凭它们断言所有索引在任意损坏模式下能恢复。解压流的误码是否报错取决于具体编码与解析、被发现的字段；代码没有对所有源文件建立一套额外的以内容哈希约束的验收协议。没有此协议并不等于随意接受明显坏文件；也不意味着当调用报错时用户原集群的数据图已经被清空。

### 应用：目录采纳可以错，集群状态回执也不因此变成磁盘总账

`RestoreClassDir` 按类名去暂存根找目录，不存在就返回成功，这是低层接口的幂等风格，不是凭它宣称该参与节点有所有分片。存在时先读条目、降小写核对目标目录，然后对目标目录调用 `os.Rename`；规范标记被忽略、多余文件被拒绝；收尾 `defer` 尝试删整个类暂存资料，移动失败也会报告。部署、卷、目录背景决定是否进而失败。这个接口只挪局部暂存，未给出跨节点一起回滚旧目录的承诺。

协调器 `restoreClasses` 仅在 `Finalizing` 时迭代所选类调用 `c.schema.RestoreClass`。`Raft.RestoreClass` 把类和分片状态序列化为 RPC 命令；各节点应用时，[SchemaManager.RestoreClass](https://github.com/weaviate/weaviate/blob/main/cluster/schema/manager.go) 解构请求与状态，在 `db.RestoreClassDir` 尝试采纳目录，记录错误后仍继续 apply，最后更新 schema 以及向 DB 添加类。不能漏看源码的“仍有后续应用”行为，尤其当采纳失败时可能出现配置与磁盘材料阶段不一致的情况。应用成功的集合由该类命令的最终结果和后续查询决定。

### 身份恢复、全局终态与取消的先后

类恢复迭代结束，协调器另行 `restoreRolesAndUsers`，按该次选项与实际成立的服务组装角色/用户 blob，通常由角色适配器一次 Raft 恢复应用。类恢复失败仍可能继续处理身份恢复，这是源码分开处理的结果，不是全量恢复事务保证。只有状态还留在 Finalizing 时才写入 Success。随后对外发布并对 `GlobalRestoreFile` 写 `PutMeta`，在应用后不允许随机抢到 CancelRestore 写相反终态。

失败或取消时，`startRestore` 的 defer 将错误收录到 `restoreStatusMap`，对 `stagedDirs` 记录的路径按标记尝试清掉；目录属于另一尝试则保留。只有暂存里的目录仍归本次，这不包括已经挪到线上路径的旧/新文件。若全局元数据写入失败，协调器的错误日志和本地状态是另一个观察点；不可把恢复完成和进度落盘成功当成同件。全局 `Transferred`、节点 `Success`、恢复命令成功各自表述前述不同对象的不同事实。

## 一次操作里数据怎么变

先看单普通备份的两片。假设 A 在本地已经建好，worker 执行 `prepare`，先删掉旧的 `transferring/Orders` 并重建、写入 `attemptID`。它从此次备份取 chunk-0，再沿 ShardDescriptor 里的引用取 base-01 的 chunk-7。gzip 与 tar 流边下载边写文件，成功后 `validateStagedClassDir` 看见唯一的 `orders/` 与暂存标记；本次节点才向协调器回报成功并带自己的 `Success` 文件描述符（这里不是把旧元数据改掉，节点会保存本轮该节点的 `backup.json`）。另一片仍缺块时，整体协作者不能因为这边的局部完成从 Transferring 跳到可应用。

进入应用阶段，协调器要拿到的不是一串刚完成校验的临时目录名，而是 Raft 将使用并执行的结果。比如新集群先应用 A：SchemaManager 尝试将 `transferring/Orders/orders/` 的索引目录移到数据根下的 `orders/`，并删除暂存根；如果该移动和后续 apply 成功，查询新类时才有正常路由可服务其数据。此时 B 还在等待或失败，并未因 A 的目录发生移动而顺便写入。协调器必须继续逐类应用和身份恢复，从结果写入总体终态；不能只是打一个表示已换文件的标记。

失败演示选“本地 B 的额外文件”：`validateStagedClassDir` 发现 B 的额外条目时会尝试清理并返回错误；失败后节点走错误清理，但其它节点已经达成的暂存状态可能让协调器进入应用，其它类 A 可能在 B 的失败传播到总状态之前就已经被挪到线上目录了。若在 Raft 的应用阶段 A 先移动成功，后续 schema apply 却报错，则“恢复的事务失败”仍不能抹除这次本地目录副作用。B 的暂存回收、A 的目标文件留存、协调器写 Failed 可以并存。该机制更需要全局恢复前可回退的条件和可核查的目录证据，而不应仅靠进程内一卷临时目录替换现场数据。

再看增量文件这一个底层变化：如果基础包中已有某文件，本次备份只记录原 ID 与它的块键，执行现场无须复制旧对象再写业务日志。恢复时 `ReadFromOtherBackup` 把原块读出后，仍按相同的临时偏移写进索引目录；若要还原到新集群，那个 BaseBackupID 对应的文档与 chunk 本身必须可访问。只在本地留存一个“之前备份成功”的状态而没把对应包保存在可取位置，不能让这张引用变成可读磁盘数据。多个基础 ID 在同一映射里出现时，读取地址逐一保留，不会只取排序第一项；最终的状态复验看完整清单的结果。

## 关键取舍

- **流式拼装降低额外磁盘峰值，换来多线同步与错误传播。** 读后端、解压缩、写 tar 条目同时发生；需要取消、管道关闭与记录收尾。它不是先读完整大包再一次性原子安装。
- **按清单选用文件，不给所有基础备份逐条重做业务写。** 基础链减少重新上传未改文件；代价是状态接收方必须保留所需历史件及偏移/描述。超过一份基础备份可能参与，不能用最新增量 ID 单独推断全部依赖已存在。
- **暂存目录便于缺少依赖时延迟应用。** 先拉齐再执行 Raft 的 schema 调度，可避免一部分没有材料时的过早上线；代价是磁盘留有额外一份文件和类间进度差异。业务是否整个恢复成功要特定最终 stage 判断。
- **检查清单正确性与局部规则，不虚称所有内容哈希。** 读流、结构、引用和最终 schema 回执分别有用，但不能替代全层数据库一致性验收；在运维上要为目标磁盘和源归档另外保留恰当保护。

## 边界与常见误解

- **纠正选题清单**：这里没有“拉回文件后先重放 backup 之外尚未归档的 WAL”。`IncrementalBackupInfo` 是跳过的文件所对应的基础备份**归档块**引用，`ReadFromOtherBackup` 取那些目标对象存储块。恢复不会凭本地 leftover WAL 回放未提交业务；普通启动的 WAL 恢复另属主存储层。
- **不都是“坏了就拒绝整份集群”**：解析或引用检查失败，会阻断该节点本轮暂存，且协调器要满足转齐才能正常进应用。这不意味着进入应用以后任何异常都被提前检测到，或所有已成功节点随着一个失败节点回滚。恢复的 commit 使用部分容错枚举，不是所有错误都在第一处终止，最后结果仍可能 Failed。
- **“全量切流”是状态转换与逐项命令，不是全部类同一瞬间开放**：从暂存读到可查询，需 Raft 应用这类及必要的服务配置。进入 Finalizing 会拦截普通取消，而逐类执行中各成功、失败和磁盘目录采纳有先后差异。
- **节点回执 `Success` 时常是节点传输完成而非 CLI 查询合同**：server metadata 的成功和其他 actor 使用的 schema 应用必须分开；同时注意 `GlobalRestoreFile` 与 `backup.json` 文件名。已有指标数值不改变协议状态，观察进度要看具体阶段和文件。
- **局部暂存清理不是全量删除**：`RestoreClassDir` 删除的是待采纳根下的材料，`stagedDirs` 的错误清理也只移除尝试匹配的暂存。已采用的目标索引、既有其它索引、对象存储的原包与协调器已收集的失败说明各有归属。

## 源码落点

- [Restorer 与预检](https://github.com/weaviate/weaviate/blob/main/usecases/backup/restorer.go)：`validate`、`validateNodeMeta`、`startRestore`、`restoreAll`、`restoreOne`。
- [多来源恢复规划](https://github.com/weaviate/weaviate/blob/main/usecases/backup/restore_plan.go)：`buildFanoutPlan`、`filterClassDescriptor`、`restoreFanout`。
- [文件写入与采纳](https://github.com/weaviate/weaviate/blob/main/usecases/backup/backend.go)：`prepare`、`fetch`、`validateStagedClassDir`、`RestoreClassDir`；[解压实现](https://github.com/weaviate/weaviate/blob/main/usecases/backup/zip.go)。
- [协调与应用](https://github.com/weaviate/weaviate/blob/main/usecases/backup/coordinator.go)：`Restore`、`commit`、`restoreClasses`、`restoreRolesAndUsers`；[节点提交路径](https://github.com/weaviate/weaviate/blob/main/cluster/schema/manager.go)。

## 参考

- [Weaviate 官方文档：备份与恢复](https://weaviate.io/developers/weaviate/configuration/backups)
- [Weaviate 源码：恢复协调器](https://github.com/weaviate/weaviate/blob/main/usecases/backup/coordinator.go)
- [Weaviate 源码：节点暂存写入器](https://github.com/weaviate/weaviate/blob/main/usecases/backup/backend.go)
- [相邻页：分布式备份 Coordinator](f68-distributed-backup-coordinator.md)

## 与主核 / AI 的关系

对一个同时持有向量、属性倒排、对象和队列文件的检索系统，恢复不是“导入一份新的 embeddings CSV”。不同文件被拆成片段，基础包提供未变内容；一起拼回根目录才可能被索引加载。机器学习应用若定期沉淀 RAG 知识库，需保证新节点能得到基础链与当前增量的共同依赖，不能仅复制最后的索引描述。页内的暂存与验收思路提示我们：在对外暴露新的检索服务前，先留存可加载的一致资料，再让协调层完成发布。具体实现仍不能用数据副本足够作为所有故障情形的保证；日志记录重放、数据库事务、业务内容质量检测和 schema 应用各有门槛，真正可靠的生产运维要三层都能被验证。

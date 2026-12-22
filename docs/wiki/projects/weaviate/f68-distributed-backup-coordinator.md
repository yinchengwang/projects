---
project: weaviate
feature: distributed-backup-coordinator
title: 分布式备份 Coordinator：预约、冻结副本与各节点的完成回执
page_type: feature
schema_version: 2
refs:
  - path: usecases/backup/coordinator.go
    symbols: [canCommit, commit, commitAll, queryAll, abortAll, publishStatus, OnStatus, isFinalStatus, groupByShard]
  - path: usecases/backup/coordinator_dedupe.go
    symbols: [DedupePlan, projectDesignations, verifyDesignatedCoverage]
  - path: usecases/backup/scheduler.go
    symbols: [Scheduler, NewScheduler, Backup, BackupStatus, CleanupUnfinishedBackups]
  - path: usecases/backup/backupper.go
    symbols: [backupper, OnStatus, backup, publishFailure]
  - path: usecases/backup/handler.go
    symbols: [Handler, OnCanCommit, OnCommit, OnAbort, OnStatus, BackupRequest]
  - path: usecases/backup/shard.go
    symbols: [backupStat, renew, reset, setFailed, rememberedFailure, waitForCoordinator, withCancellation, OnCommit, OnAbort]
  - path: usecases/backup/transport.go
    symbols: [client, Request, CanCommitResponse, StatusRequest, StatusResponse]
  - path: usecases/backup/backend.go
    symbols: [objectStore, putMeta, coordStore, nodeStore, uploader, all, classUpload, complete, submitClass, uploadShard, processShard, compress, releaseIndexes]
  - path: entities/backup/descriptor.go
    symbols: [DistributedBackupDescriptor, NodeDescriptor]
  - path: entities/backup/status.go
    symbols: [Status, Started, Transferring, Transferred, Finalizing, Success, Cancelling, Cancelled, Failed]
  - path: adapters/repos/db/backup.go
    symbols: [Backupable, BackupDescriptors, descriptor, descriptorWithHardlinks, backupShardWithHardlinks, ReleaseBackup]
  - path: adapters/repos/db/shard_backup.go
    symbols: [HaltForTransfer, CreateBackupSnapshot, ListBackupFiles, resumeMaintenanceCycles]
---

# 分布式备份 Coordinator：预约、冻结副本与各节点的完成回执

## 先讲个场景

一个集合有三个分片，数据分布在多台节点上。用户发起一个名为 `orders-01` 的备份。最直接的想法是把所有机器同时拉进一个事务，冻结全部数据库直到上传完成。但数据归属会变化、网络会超时，而压缩打包又可能很慢，在线请求不可能全程等待。Weaviate 的 `coordinator` 把这项工作拆成若干节点可以各自执行的任务：先给每台参与节点留一段有期限的资格，等所有回执满足条件，才发出执行指令；之后定期查每台节点自己的传输结果，最后把各节点送回的结果合入一份全局记录。还有一层由 `backupper` 执行：节点收到指令后才开始构造分片的本地快照、打包并上传。混淆这两层，很容易把“协调器返回已接受”错当成“系统已经备份”；也会错把协调器发出的 `Abort` 说成所有节点磁盘上的数据与阶段性结果都会立刻删除。

<figure class="wiki-viz" data-viz="weaviate-backup-coord-steps" data-kind="step-machine" data-title="从接单到终态：全局协调与节点传输各有状态"></figure>

## 一句话职责

`usecases/backup` 的 `Scheduler` 做授权、选类与创建 coordinator 槽；`coordinator.Backup` 将节点应负责的类分组，做预约、发送与回执汇总，并用对象存储里的分布式描述记录状态。`Handler.OnCanCommit` 把节点预约转成 `backupper.backup`，收到符合本次尝试的 `OnCommit` 后由 `uploader.all` 冻结与生成分片视图、打包、上传及整理元数据。各节点传输的完成由协调器轮询收集，而不是协调器逐块指挥每一次文件 IO。

## 机制是什么

### 接单：协调器不是原始分片文件的搬运工

用户请求先经过 `Scheduler.Backup`。它检查后端模块、授权与 `BackupRequest` 的包含和排除规则，调用后端 `Initialize`，构造 `Request` 交给 `backupper.Backup`。这里先登记正在进行的备份、配置压缩、处理选择集合，再准备全局描述。后端在每一次请求里可选覆盖存储桶或路径，不能把同 ID 在某个存储位置的记录当成所有位置的唯一记录。既有备份设备或条目返回错误、或后端初始化失败，在 Reservation 发出前即可失败；这时可以真正说还没开展节点传输，而不能沿用这个说法解释传输主体的所有失败。

### 成团名单来自分片归属，不来自每台机自报

`groupByShard` 得到的 `nodeMap` 以节点为主键，值是 `NodeDescriptor` 及其分担的类名。对每个选定类，它查询分片选择器；对每台包含的节点，把该类追加到该节点的 `Classes`，排除 `leader` 的常规收集分支。**随后无条件给 `leader` 一份所选全部类的克隆列表**，即使它没有查到本地数据。这既允许没有本地数据的节点保留类列表占位，也确保集群成员信息由协调器掌握。多个类可以包含同一节点；没有按对象 UUID 或分片数另造一个平均切法。后续 `canCommit` 按这个映射逐节点发送，选择器返回的副本节点都会出现在候选里。副本去重则单独从指定清单中选择承担归档的节点，常规的分片归属枚举不能直接推出哪些副本不需要上传。

### 两段式资格：有回执与有足够时限不是同一件事

`canCommit` 用并发 RPC 查询所有参与者。成功应答要提供非零的 `Timeout`，表示预约在一段时间内仍对它有效。请求带 `Duration`，参与者会把它压到 `maxBooking(false)` 以内，响应把这个有效期限送回。协调器记录最早失效时刻 `commitBy` 与相应节点，而不会拿自己最长的预算当作每人实际都同意。所有应答都成功以后，还要求离最早到期仍有 `_CommitDispatchMargin`；不满足就中止，防止一个早确认节点在协调器尚未发 `Commit` 前就离开。期间的错误会使 `g.Wait()` 失败，并调用 `abortAll` 通知已经确认的节点；它不是反复要求暂时失败的节点把最早期限一再延长。

### 「冻结」发生在哪一层：不是全集群 Suspend

收到协调器执行信号后，节点的 `uploader.all` 才开始。`DB.BackupDescriptors` 逐类建立视图，`Index.descriptorWithHardlinks` 为各分片调用 `Shard.CreateBackupSnapshot`。在活跃分片上，`HaltForTransfer` 暂停维护压缩、维护周期，准备向量队列和索引并刷出内存表；`ListBackupFiles` 在不同索引、队列和几何组件中取齐这份文件清单。它还把队列的活动块封口，避免枚举与拷贝时文件形态还在改变。随后以硬链接和其他受控的复制方式写入 staging。**上下文的暂停寿命主要是枚举和建立本地视图，不是整段上传时间**：代码注释说明拷贝开始后即可恢复压缩；如压缩会替换旧文件，硬链接的 staged 名字仍指向旧 inode，不会等网络是否慢慢上传。

### 终局判定：全部应回执的分片都成功才拼完整报告

协调器的 `commitAll` 先对参与者发执行 RPC；`queryAll` 按轮查询。已成功、失败或取消的节点会从待观察的 `nodes` 映射删除，而返回的状态仍写回 `Participants`。若与节点连接错误，它不会立即给出永久失败：超过 `timeoutNodeDown` 才把该节点标为失败或取消，以便短暂的查询超时后有重看机会。备份创建在 `commit` 里走不容忍部分失败的分支；只要 `nFailures` 增长就会打开发出范围内已确认节点统一的 `AbortRequest`，最后根据各参与者状态汇总。恢复操作传入 `toleratePartialFailure=true`，是另一个流程，不把它作为备份制作允许缺片的先例。

### 节点回执 ≠ 整个逻辑备份已经完成

单节点 `uploader.all` 给上传池提交类和分片，类内所有分片作业都成功完成后才会进入最终节点描述。`classUpload.complete` 检查 `shardsDone` 是否等于该类描述的分片数；缺一份的分片列表不会进入要回报给协调器的类报告。无类错误且预期类都到齐、选定的用户和角色快照也成功写入该节点最终元数据之后，节点 Backend `PutMeta` 才形成完整回执。协调器要再把这些节点级结果与全局状态合并，成功与否还受部署模式约束。因而“这个分片压缩完成”“这个节点文件已完成”“全局 SUCCESS”是不同粒度，不能互相替代。

<figure class="wiki-viz" data-viz="weaviate-backup-coord-sequence" data-kind="sequence-diagram" data-title="预约、发放指令、轮询结果的协作时序"></figure>

## 数据结构长什么样

### 三种报告：全局描述、节点描述、分片描述

`DistributedBackupDescriptor` 由 `coordinator` 记录和分析，字段含 `StartedAt`、`CompletedAt`、`ID`、`Nodes`、`Status`、`Leader`、`Version`、`ServerVersion`、`Error`、`PreCompressionSizeBytes`、`CompressionType`、`BaseBackupID`、`Users`、`Roles`。`Nodes` 是节点名到 `NodeDescriptor` 的映射，后者记录该节点被分配的 `Classes`、自己的 `Status`、`Error` 与 `PreCompressionSizeBytes`。这些字段里面没有调用者提供的总字节数实测进度，也没有分片文件已经上传了多少个的统一百分比；报告里出现的时间或大小是描述与统计，而不是一个与每个存储请求实时同步的进度账本。

节点自己的 `BackupDescriptor` 含 `Classes []ClassDescriptor`、压缩类型、可选的基础备份信息、角色与用户快照、错误和状态。类描述里有名字、备份 ID、`Shards []*ShardDescriptor` 和 `Chunks` 映射；`Chunks` 按整数 chunk 编号收集一组分片名。后续分片报告含文件列表、大小、staging 元数据和增量恢复需要的引用；这些细节由下载端和实际类恢复使用，不等于协调器已经逐个读过其正文。全局 `Nodes` 用来判断派遣及最终汇总，节点自己回报的多个类再由上层审核；单靠一个全局 `SUCCESS` 字符串没有说明所有原始文件都已逐一比对。

`Status` 的取值是 `Started`、`Transferring`、`Transferred`、`Finalizing`、`Success`、`Cancelling`、`Cancelled`、`Failed`，对应字符串包含 `STARTED`、`TRANSFERRING`、`TRANSFERRED`、`FINALIZING`、`SUCCESS`、`CANCELLING`、`CANCELED`、`FAILED`。`Finalizing` 主要出现在恢复应用阶段；不是每一份备份制作都要经过的枚举状态。`Success` 的条件要分成制作汇总、节点元数据上传成功和对象存储终态发布来看。

### 两个运行状态对象：槽和参与表

协调器 `coordinator` 持有 `selector`、`client`、`schema`、`log`、`nodeResolver`、`backends`、角色恢复适配与规划器；适配器在制作或恢复某个角色为空，是构建依赖拆分，而不是文件类型定义。它的状态包含 `Participants map[string]participantStatus`、`descriptor *backup.DistributedBackupDescriptor` 和嵌入的 `shardSyncChan`。`participantStatus` 的 `Status`、`LastTime`、`Reason` 用来表示已知参与者状态和上一次收到回答的时间；存在 map 并不说明已经提交或完成，当前待查的集合另由 `commit` 的局部 `nodes` 映射维护，查询到成功、失败或取消就把对应节点从该映射移除。超时配置有 `timeoutNodeDown`、`timeoutQueryStatus`、`timeoutNextRound` 等，与实际查询时使用的 `context.WithTimeout` 和轮询退避配套。

嵌入的 `backupStat` 在锁下保存正在占用的 `reqState`：`ID`、`AttemptID`、`Path`、`OverrideBucket`、`OverridePath`、`Status`、`Err`、`CancelRequested` 等。`renew` 只有在槽空闲时填新状态；同 ID 后继尝试使用新的 `AttemptID`，以隔离迟到的中止或提交独占操作。`reset` 在当场错误退出后把槽清掉；`rememberedFailure` 只在原槽释放后、后端没有可读终态时通过内存保留失败结论。它不是文件，也不能在进程重启后当作依旧可查询的持久结果。

### 传输层：只交换结构化请求与回执

`client` 只有 `CanCommit`、`Commit`、`Status`、`Abort` 四组协调调用。`Request` 带 `Method`、`ID`、`AttemptID`、`Backend`、`Bucket`、`Path`、`Classes`、`Users`/`Roles`、压缩信息与去重计划等；`CanCommitResponse` 返回 `Timeout`、`Err`、`ErrKind` 与 `DedupeHonored`；`StatusRequest` 确定要查哪一个制作操作；`StatusResponse` 返回状态与错误，不附带文件流。`AbortRequest` 复用 `StatusRequest` 形状。真正的压缩输出通过 `objectStore.Write` 送后端，元数据通过 `putMeta` 序列化 JSON 后用 `PutObject` 传，后端对象客户端与协调状态汇总两套接口分别存在。

### 节点端：邮箱、本地快照、分片作业的三组对象

一个节点的 `Handler` 同时有 `backupper` 和 `restorer`。预约阶段 `backupper.backup` 设 `waitingForCoordinatorToCommit`，启动等待函数 `waitForCoordinator`，普通执行激活前只是持有资格；`shardSyncChan.coordChan` 传递 `StatusRequest` 与 `AbortRequest`，回调按 ID 以及尝试号码过滤。`CreateBackupSnapshot` 的参数是 `sd` 和 `shardStaging`，分片的 `HaltForTransfer` 准备后，`ListBackupFiles` 读元数据并合并存储、向量索引、队列、几何索引清单，`sd.FillFileInfo` 记录文件大小。staging 中的只读文件可以用硬链接，易变文件单独处理，后续上传读的是本地稳定名下的内容。

`uploader.all` 从 `BackupDescriptors` 收类描述后，为每个类建 `classUpload`。它用 `pending` 记录尚未回哪家分片作业，`mu` 保护类描述与 chunk 收集，`lastChunk` 协调多个分片的 chunk 编号，`shardsDone` 统计已经成功完成上传作业的分片。`complete` 将一个类变为可汇总与否；`finish` 在最后一个作业回归后执行一次，可释放该类的 staging 与备份引用。这里的结构是类内收束，不是“所有节点只要有一个成功就能替别的节点签收”。

### 预定与超时的数值为何相互约束

`_TimeoutCanCommit` 为 30 秒，`_TimeoutDedupeRestoreCanCommit` 为 120 秒，`_BookingPeriod` 为 20 秒，`_CommitDispatchMargin` 为 5 秒。`canCommit` 取传入超时与相应上限较小值，并在自己的请求上下文中以该超时等待；`booking = timeout + _BookingPeriod` 发给参与者。节点按原请求和 `maxBooking` 使用更短失效上限；协调器最终以各响应里的最早到期时间记账。这次预约的作用是请求方的准备窗口，**不是**整个文件上传的 RPC 死线；后端初始化即使慢，注释也明确说明传输层不会按这个预订长度强制截断它。超时与资格足以解释为什么“最晚确认要多方对齐”，但不能据此猜测“上传超过多少秒会必然失败”。

## 怎么实现的

### 请求层：决定这是什么、由谁来做

`Scheduler.Backup` 在入口授权后解析 `Include` 与 `Exclude` 的组合。显式列出的类授权与后续状态查询的授权路径不是同一个函数，但都要在调度层决定可做的操作。它从后端供应器里创建 `coordStore`，校验选择、检查所选基础链能否用于恢复，再检查 `DedupeReplicas` 的许可门槛。授权先于去重许可检查，避免未授权客户端借错误知道节点是否装了受许可的功能。本次只用协调网内调用与对象存储，不靠 Raft 提交每一次文件上传。通过校验后调用后端 `Initialize`，再调用 `backupper.Backup`，这次同步调用只等待准备与交付阶段，返回 `BackupCreateResponse` 中的起初状态；后台真正上传要等异步协程与节点状态推进，不在此处等所有字节完成。

### 规划：在选择屏障之内准备好要发的内容

`coordinator.Backup` 在 `lastOp.renew` 抢占槽位后检查压缩级别。普通压缩级别的映射由 `CompressionTypeFromLevel` 选择 `GZIP`、`ZSTD` 或 `NONE`，无法解析直接解槽返回错误。副本去重由 `dedupePlanner.PlanDesignatedShards` 在收敛预算内规划：把每类分片指定的归档节点与界限值拷贝进全局描述，再用 `projectDesignations` 按参考的副本归属筛选，给每个节点发送与之有关的条目。是否真采用去重包看 `DedupeEffective` 与有效指定数量，基础链已去重时后面的备份仍沿用兼容版本。

规划之后，在开始联系参与节点前再检查取消；这是在计划阻塞期间到达的取消通知被兑现的位置。随后 `canCommit` 才投入预约，成功写全局初始元数据，之后才启动处理函数。规划中的预算、选项校验、订阅槽位和写初态都是真实先后步骤，不是汇总完成时才补齐的装饰字段。失败且尚未把工作交给可自行清理的异步阶段时，槽通过 `lastOp.reset` 释放；若进程或同步段抛出异常，`releaseSlotOnPanic` 会尝试释放或避免重复改已交出的异步工作。并发发起不能只靠后一个请求检查到相同 `ID` 才被拦截：`renew` 会在任何别的工作仍占槽时拒绝，即使它用的是另一个名字。

### 参与的预约：先领位，但不等于已开始快照

节点 `Handler.OnCanCommit` 先看请求方法。制作分支先在存储中准备本节点后端，调用 `Sourcer.Backupable` 检本机硬链接支持、目标类存在性以及活跃重索引阻断；如果此关失败就不会做预约。`backupper.backup` 再次 `renew` 本地槽，设置等待标志并返回 `CanCommitResponse`，其中 `Timeout = min(req.Duration, maxBooking(false))`。已经在这里排队的 goroutine 会等待；正常一直等到 `OnCommit` 被处理或有效期结束时退出。`OnCommit` 确认 ID 后还要比对非空尝试 ID；如果已占用的槽属于另一次尝试，就拒绝旧指令，不能用一个迟到请求启动目前这支尝试。`OnAbort` 对同一个当前尝试发取消信号，对异尝试忽略，对没有当前该 ID 的节点可作幂等成功返回。

此处的常见阅读错误是把“参与节点后来一直没有收到 commit”理解为参与者始终没有任何活动。实际它在预约后已经等候；超时后自己 `publishFailure`，返回给预约调用方在第一轮不包含这个未来错误，而是后续状态看到它结束。节点也在 `waitForCoordinator` 超时时主动结束半预约，不能靠 coordinator 无限期的 memory 记录或一个旧 RPC 连接一直撑着。这个双层时序是为了挡住网络延迟与执行错位，也让请求者尽早收到无法继续的反馈。

### 协调器汇总：短板在哪里，回执何时算齐

`commitAll` 遍历 `nodes` 构造并发调用组，实际 `g.SetLimit(16)`，并通过每个 goroutine 的减计数器关闭错误通道。错误被收成参与者失败或取消原因，再从待观察集移除；返回的 `nFailures` 计入这一批失败的节点。若局部发送失败，成功收到指令的别节点可能继续上传，因此后续采用 `queryAll` 轮询，清理并不等同于没有远程工作。`queryAll` 的统一查询预算由 `timeoutQueryStatus` 设置，为 5 秒。

协调器的轮询首轮是 100ms，逐次双倍至 `timeoutNextRound` 10 秒，结合时序代码先等待再查询，`Participants` 中的 `LastTime` 只在真正收到无错状态时刷新。首个应答失败的节点，可能过一会儿恢复；长期联系不上才以 `timeoutNodeDown` 7 分钟触发超时失败。最终，`commit` 根据每个 `p.Status` 判断，有取消优先、失败留下理由，且任何非成功都不能抹成总体成功；该制作函数最后将 `CompletedAt` 写入自己的描述，返回成功的节点元数据供调用方累计大小。这并不意味着在这七分钟里状态条会增长，真正在线看到的更多是 Started、排队或传输的状态及其连接是否还在。

### 在节点上，冻结、上传、收尾和释放不是同一个门槛

`Shard.HaltForTransfer` 在多 shard 消费共享时用 `haltForTransferCount` 记住挂起层次，只有首次挂起和最后一次恢复才操作维护周期；每次成功准备都会刷内存表，因为其他挂起者恢复后新增的写入也要纳入本次视图。它会拒绝进行中的重索引或可能改写图的结构性操作；首次挂起时暂停压缩，刷向量队列、准备索引，封住队列文件，再刷 LSMKV。建立本地材料后可以恢复维护，后续上传读取已隔离的 staging。

在 `backupper.backup` 的后台函数中，收到提交后先构架上传器、基础链和本次节点描述，然后调用 `uploader.all`。上传器共享一个节点内分片工作池，池数受备份配置预算影响；并发不等于类内缺一允许交差。每个完整分片经 `processShard` 压缩，可能拆为一个或多个 `chunkShards`，编号写回共享的 `lastChunk`。`compress` 用 `NewZip` 和写入的流处理、将读端交给 `backend.Write`，有边写边上传的管道，并不是全部压缩完成后才一次性提交。类内每个分片成功后把状态和大小写回，再执行 `finish` 释放本地材料。`backupDescriptors` 的失败或有错误类会使 `uploader.all` 退出；defer 排干后台，默认路径先从生产者、池和 release 依序退出，随后写含失败原因的元数据并返回。

### 回收只保护读取，不等回执被复制后再删

`Index.descriptorWithHardlinks` 在结束或出错时清理 staging 目录并重置备份状态。有效上传路径只看所有已启动作业的回执：`uploader.all` 的 `releaseIndexes` 有可能多次执行，但后台读取与释放次序要保证 stage 仍供读。`ReleaseBackup` 删除的是本地上传使用的 staging（不是删原始用户数据库，也不代表对象存储上传记录也删除），并重试未完成的维护恢复。某类有分片未报完成，不把此类加入最终描述，避免仅凭部分 shard 的信息就进入成功汇总。还应看到还有另一层：协调器汇总的日期和大小、节点文件元数据的上传、以及终态指示字段是三个信号点。本地 stage 释放得早，可能在网络上传结束之前就开始；恢复后才运行完的维护周期也不会被全局成功状态倒回。对释放失败的检查应看 `retryIncompleteResume` 以及该索引的 `lastBackup` 是否解除，不能只以某个清理调用返回作为全部回收成功的证明。

### 终态发布和客户端看到什么

制作协调器的异步函数调用 `commit` 时 `deferFinalPublish=true`。它要先将描述（包括成功、失败或取消的结果）通过 `cstore.PutMeta` 写入对象存储，再 `publishStatus` 把终态给 `OnStatus`。此顺序防止内存槽先让客户端看到成功而对象存储内仍不可读，例如写全局报告失败或只是延迟。若失败，已有 `lastOp.rememberedFailure` 可覆盖仍不是终态的对象存储状态，避免同步返回 `Failure` 的线程不再计时却留下查询看似“忙碌”的空壳。若连接正常，`OnStatus` 先读当前槽；读槽的匹配范围包含 ID、后端路径和存储覆盖值。不是内存起的那一份则从全局描述读，报 `Path`、`StartedAt`、`CompletedAt`、`Status`、`Err`、`BaseBackupID`，`Size` 源字段是上压缩前字节转换为 GiB 的值。重启后在创建适配函数里另有的 `CleanupUnfinishedBackups` 会把仍完成不明确或带“might be down”的条目改成取消，并写回启动清理结果下记录的标记；这里不继续当旧 coordinator 在运行。

### 除了把包拼齐，还要证明确实有人保管该分片

启用副本去重时，普通成功汇总之后还有一个 `verifyDesignatedCoverage` 检查。协调器从去重计划里遍历指定的归档节点，并查看 `nodeMetas`，必要时重新读指定节点的备份描述；若某个指定分片不在该节点回执的类描述里，就不能当作其他副本已经不必归档它，全局切到失败并保存原因。这里不仅核回执是否存在，还核在设计里被指定归档的分片是否真的能在对应报告找到。旧节点不支持去重时，`CanCommit` 返回的 `DedupeHonored` 标志不足会令协调器拒绝，不能把旧节点的普通全副本回复当作单副本指定归档成功。

### 取消和失败成功后，谁负责收拾

`Backupper.all` 通过 `withCancellation` 派生上下文，监听到对应 ID 的 `AbortRequest` 时取消读写与压缩；其阶段失败按是否取消归类。协调器汇总时同时处理来自参与状态的 `Cancelled` 和 `Failed`，并再读取自己已记录的用户取消信号。`backupStat` 的取消是终态，后到的普通状态不能覆盖它；可以反复尝试，但不能只清槽把一份事实上已等待中止的 RPC 当成不存在。尤其应把结果的状态机和底层可写数据分开：协调器的 `Abort` 不直接 `rm` 所有上传的 chunk；它会传递停止信号，可能留下部分对象。描述里的取消/失败表示未形成可接受的完整结果，不表示所有工作都没有发生过，也不是分布式事务回滚到初态。

<figure class="wiki-viz" data-viz="weaviate-backup-coord-partial-flow" data-kind="flow-chart" data-title="部分成功为何不能签收整份备份"></figure>

## 一次操作里数据怎么变

有一个三节点例子。全局界面接受带有 `ID` 的备份后，节点的类分担先变成本次请求的成员表。例如 A 节点被赋予一个类，B 有一个类，C 是新加入的节点：`groupByShard` 仍可能赋予 leader 所有选定类而不是给空节点删除掉。这个分配表先只是本地规划；`canCommit` 成功应答后才形成 `nodes` 这张准予执行映射，早到的回执也记录了最早预约期限。预留与满员检查通过，协调器把可共享初态写到对象存储；在此之前节点可能只是等待，没有产生任何真实上传的 chunk。发送后，节点得到的 `StatusRequest` 使之继续，协调器手里的待完成集合仍是所有已提交的参与者，而参与者状态表会持续变化。

比如 A 先报告成功，B 还在传输，此时成功项离开待查集合，除此之外待观察中仍有 B。协调器可能还会轮询 C 的失败或取消状态。B 后来的成功没有再等待 A 重新上传，因为 A 已经取得自己带完整类与分片的节点回执；B 成功将补齐另一份节点材料。若 C 先传了一些 chunk、后来被网络或存储弄成不可完成的错误，协调器看到这次非成功之后会停下工作轮询、向上层打包失败，并由 `abortAll` 对仍相关节点发取消通知。A 已上传完成的对象不会因此被删除，C 的部分对象可能已留在后端。最后由总体汇总统一对外写入失败原因，不能把这里的软件协作简单陈述为严格的 ACID 回滚。

再看另一个只在单节点内失败的小例子：B 有两份分片，第一份成功，第二份还在打包。第一份可以已写出去，`shardsDone` 此时只为 1，不能令 `complete()` 通过。第二份失败后，`uploader.all` 取消轮询、退出生产者和上传池，清理 staging；在节点错误路径的末段才产生错误元数据。协调器若已经查询到 B 的旧状态，会再次查并最终得知失败，不会拿中间的第一份当整个 B 完成。即使 B 在节点级回执上传阶段自身失败，其他为成功的状态也不能悄悄让全局成为 `SUCCESS`；`commit` 在最后轮询或节点失败运行时仍汇总原因，`OnStatus` 的同步槽和一个持久的后端描述存在两个读面。

新建的对象目录最后分成可读的分布与子集：全局 `backup_config.json` 的名称由 `GlobalBackupFile` 给出，各节点在它自己的备份路径写 `backup.json`，chunk 由 `backend.Write` 落到对应类名和编号。读取全局时只解析一个映射，不算已完成全部恢复；真正的恢复要拿到格式版本、压缩、节点元数据、基础链等再装配。本例若开启副本去重，还要在每个指定节点描述里找到设计给它的分片；没有实际人员或回执覆盖它则在最后切换成失败。因此「三份都返回 Success」是必要的协作回执条件，但不是绕过指定分片覆盖环节的许可。

## 关键取舍

- **先预约再执行**。节点先承诺一段有效期，协调器知道可用集合后才发统一的执行信号；能拒绝、能清理半预约，又不用全局锁一直握着数据库。代价是需要处理旧尝试、网络迟到和最短承诺末期。
- **冻结本地而不是冻结整个上传过程**。枚举时强制维护暂停、收尾刷盘，拿到稳定的 stage 即恢复；慢网络不必拖住整个集群。换来的是本地恢复、长期维护以及快照复用要严格分开。
- **批次之间并行，报告按完整集合生效**。节点间可以查多台，一台节点内也可有多个分片包并行；但节点内 `complete` 检查类内全体，协调器拒绝无保留以缺片成功。它牺牲最小工作量和局部容错，换取“不把骨架当整份备份”的条件。
- **状态持久化与实际材料分开**。写全局终态有单独顺序，查询读槽或后端；槽丢失或将某次操作记为失败，并不是删除 chunk。某次清楚记录的失败在重启后未必能由内存槽重读；后端与本地批量清理条件也不是由一次聚合返回统一控制。

## 边界与常见误解

- **不是事务性两阶段提交的原子快照**。挂起维护、暂停与刷盘限制各节点在自己的窗口采集文件。协调器的预约与汇总从逻辑上逐步收齐，不会使多个独立分片在同一精确时间点切开。故障后已有 chunk 或 staging 可能留下，取消不是回滚所有物理输出。
- **不是只保存每条记录的最新值代替完整分片备份**。类内上传构建多文件地址，里面有 LSMKV 文件、向量索引、几何索引或队列等实际可恢复材料。恢复还要检查格式版本、基础链、压缩与副本设计；开启副本去重时，文件须通过多节点索取。普通集合合并、只写业务对象文本不能恢复这些结构。
- **协调器的状态条不是字节进度条。** 它主要是阶段和回执轮询，不计算已上传字节占比。节点回执在最后汇总时贡献压缩前大小等值；`Transferring` 或 `Started` 不能推出剩余时间或文件完成数。查询状态的超时也不等于单次上传的限时。
- **硬链接仍需要本机能力**。`Backupable` 探测硬链接支持，缺能力会在预约层直接拒绝；即使对象存储不在本机，节点仍需本地阶段材料。冻结队列和索引也可能被活跃重索引、结构性向量操作拒绝，不能把拒绝当普通忙等或当成已经留下备份。
- **没有在所有节点上的永恒预约**。预约超过确认有效期时会退出；轮询可以忽略未达到超时阈值的连接失败后再查，长期失联到 `timeoutNodeDown` 才判失败。启动清理也会把不完整记录改为取消，不能从轮询或本地超时断言这些已持久化成另一份元数据。

## 源码落点

- `usecases/backup/coordinator.go`：`Backup` 的规划与派出、`canCommit`、`onCommit` 背后的汇总，以及 `OnStatus` 读槽和对象存储。
- `usecases/backup/backupper.go`、`backend.go`：节点执行 `all`、分片压缩及类完整检查，与对象存储 `putMeta` 的致底。
- `usecases/backup/handler.go`、`shard.go`、`transport.go`：预约响应、请求 ID/Attempt 过滤，槽内的取消和失败保留。
- `adapters/repos/db/shard_backup.go`、`backup.go`：分片冻结、向量索引准备、stage 与释放。
- `usecases/backup/coordinator_dedupe.go`：副本去重规划和 `verifyDesignatedCoverage`。

## 参考

- 源码 [分布式备份协调器](https://github.com/weaviate/weaviate/blob/main/usecases/backup/coordinator.go)
- 源码 [节点端上传器](https://github.com/weaviate/weaviate/blob/main/usecases/backup/backend.go)
- 源码 [分片备份准备：冻结与本地暂存](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/shard_backup.go)
- 源码 [分片文件清单与本地暂存](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/shard_backup.go)
- 源码 [备份请求与重试的过滤](https://github.com/weaviate/weaviate/blob/main/usecases/backup/shard.go)

## 与主核 / AI 的关系

多模态索引若同时有 embedding、文本倒排、几何索引和持久队列，备份的难点不仅在于把若干文件压缩打包，还要在持续写入时让队列里已生效的向量与参考关系一并进入视图。可借鉴的思路是先在本地把材料稳定到独立路径，再按节点做相当长的传输；把有期限的执行预约、节点回执和数据库终态分别建模；以缺片集合的严格验收取代乐观拼接。若要获得跨节点同一时刻的完整快照，还需要本级没提供的额外协调手段；如果重试谨慎，则要保存尝试编号并防旧请求取消新一次工作。尤其不要把“备份一份向量索引的文件”同样应用到线上 RAG 的“更新一份内容”上；增量链、只读与恢复都各有边界。


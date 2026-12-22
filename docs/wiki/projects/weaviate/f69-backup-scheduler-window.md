---
project: weaviate
feature: backup-scheduler-window
title: 备份请求调度 Scheduler：授权、预检、单槽互斥与预算参数
page_type: feature
schema_version: 2
refs:
  - path: usecases/backup/scheduler.go
    symbols: [Scheduler, NewScheduler, Backup, Restore, dedupeGate, validateBackupRequest, CleanupUnfinishedBackups]
  - path: usecases/backup/coordinator.go
    symbols: [coordinator, Backup, Restore, canCommit, commit, releaseSlotOnPanic]
  - path: usecases/backup/handler.go
    symbols: [BackupRequest, OnCanCommit]
  - path: usecases/backup/shard.go
    symbols: [backupStat, renew, reset, cancelIfInFlight]
  - path: usecases/backup/backend.go
    symbols: [routinePoolSize, fileWriter, fetch, DefaultCPUPercentage, maxCPUPercentage]
  - path: usecases/backup/transport.go
    symbols: [Request]
---

# 备份请求调度 Scheduler：授权、预检、单槽互斥与预算参数

## 先讲个场景

夜里两点，数据平台给 `orders-2026-12-23` 发起备份，审单系统同时发来另一份报表归档。值班同事想知道：第二个请求会不会先放进队列，等早高峰过去再运行？如果第一个 ID 没传完，又被授权用户取消，取消消息如何处理？真正需要这份归档的也可能是故障恢复：此前只在没有用户写入的时段留过文件副本，现在需要让 schema 选择、节点传输以及结果回执重新对得上。

取回的数据也可能作为恢复或另一个业务日期的来源使用。把这些动作都叫作调度，并不能说明被挂载了何种权限、何时真的占用执行资源。[Scheduler](https://github.com/weaviate/weaviate/blob/main/usecases/backup/scheduler.go)。它的工作是接单：在入口检查权限、选择哪些类及身份快照、确定存储位置和后端条件，再把 [Request](https://github.com/weaviate/weaviate/blob/main/usecases/backup/transport.go) 交给负责协调的组件。它没有名为备份窗口的配置或运行一个跨时段收集任务的队列。协调器确实有同一时刻只接受一份本地操作的准入槽，但另一 ID 到来时返回的是占用错误，并不是被延迟执行。下面的操作时间轴是事件示意，不表示真实备份会按那些刻度完成。

<figure class="wiki-viz" data-viz="weaviate-backup-scheduler-slot-lanes" data-kind="timeline-gantt" data-title="单槽互斥：请求的到达、拒绝与释放"></figure>

## 一句话职责

`Scheduler.Backup` 和 `Scheduler.Restore` 做权限与请求门槛，将已经解析的配置变成分派给 `backupper` 或 `restorer` 的 `Request`；两个 `coordinator` 按方法分别承担规划、预约、执行与回收。调度层没有时间窗判断；CPU 工作预算可影响节点下载阶段，但不是由调度器指定“夜间多少并发”的承诺。

## 机制是什么

### 从入口先决定能否操作

`Backup` 对显式 `Include` 先行使 `CREATE` 权限。`validateBackupRequest` 处理包含和排除的组合：同时提供两组列表是错误，最终选择还须满足按类授权。不能把“请求传了 ID”当成已经获得写对象或读取整个集合的权利。[Restore](https://github.com/weaviate/weaviate/blob/main/usecases/backup/scheduler.go) 则在授权后校验全局恢复描述符、取得 schema 和身份快照，并在分派之前检查命名空间与目标类信息。

### 读取与写入不是同一个周期

后端对象按本次 `Backend`、可选 `Bucket`、`Path` 与 `ID` 定位，创建与恢复有自己的协调边界。`Backup` 校验之后才检查 `dedupeReplicas` 的 `dedupeGate`，使未获授权者不能借特定许可错误探测能力。取得 `coordStore` 并调用 `Initialize` 后，外层才构造正式请求；同步返回的是创建调用的响应，不是整个多节点传输已经成功。

### 嵌套的配额：没有一个总开关管所有执行

节点上传器会给分片作业建池；[fileWriter](https://github.com/weaviate/weaviate/blob/main/usecases/backup/backend.go) 的 `fetch` 给每个类的解压和读取组设置 `SetLimit(fw.GoPoolSize)`。`routinePoolSize` 用 CPU 数量、百分比、默认值、上限和最小为 1 的规则算数。它不能当作持续线上时延仿真；需求清单里“增大并发必然加速备份且线性抬高线上延迟”的曲线没有实测量测支撑，故图改为可切换输入的实际函数模型。

<figure class="wiki-viz" data-viz="weaviate-backup-scheduler-pool-budget" data-kind="curve-plot" data-title="并发预算：CPU 比例如何计算下载 worker 数"></figure>

### 准入发生在协调器，而不是来单登记

[backupStat](https://github.com/weaviate/weaviate/blob/main/usecases/backup/shard.go) 的 `renew` 保存 `ID`、`AttemptID`、`Path` 以及覆盖位置等信息。`OnCommit` 与 `OnAbort` 在节点端对非空且不相同的尝试编号拒绝提交或忽略中止，避免迟到请求控制新的尝试；`cancelIfInFlight` 在协调器端则按非空 ID 给当前状态置取消标志，实际状态要等结果落盘。不同 ID 到来时若仍有占用则返回忙错误。这里的槽是当前活动状态，不是按到达时间排队、按窗口认领的持久集合。分布式协调器要再加预约、节点回执与状态回读，不能将本地单槽描述成跨集群单一串行队列。

## 数据结构长什么样

`Scheduler` 保存 `authorizer`、`backupper` 与 `restorer`，并持有 `backends`、`schema`、`userLister`、`roleLister`、`staticAPIKeyUsers` 等依赖。它没有 `windowStart`、`windowEnd`、备份请求积压列表、延时队列或调度优先级的字段。`NewScheduler` 创建两组协调器与依赖；备份正确的去重能力由传入制造协调器的 `dedupePlanner` 和许可模式约束，恢复不继承这项创建限制。

`BackupRequest` 同时承载创建与恢复参数。创建使用 `ID`、`Backend`、`Include`、`Exclude`、`Compression`、可选后端 `Bucket` / `Path`、`BaseBackupID`、`DedupeReplicas`；恢复又使用 `NodeMapping`、`UserRestoreOption`、`RbacRestoreOption` 等。[Request](https://github.com/weaviate/weaviate/blob/main/usecases/backup/transport.go) 是网络侧构造体，包含 `Method`、ID、目标类、后端、位置、压缩和计划资源。恢复用节点映射反查备份时节点前缀；有效类及身份快照、位置和权限由这几层按各自职责持有。

`backupStat` 的 `reqState` 保存了当前尝试，字段包含路径、ID、尝试标识、状态、错误、取消标记、时间等；`OnStatus` 从内存读当前槽，或退回对象存储的全局描述。槽内存不存储每个 chunk 的持久上传进度。`releaseSlotOnPanic` 在协调器中对同步调用移交阶段作保护；`reset` 清掉槽，清理活跃进程的正常控制流与服务重启后恢复是两件不同的事。

### 后端描述符与所见状态

对象存储里的全局描述包含节点分担、状态和错误，具体节点的 `BackupDescriptor` 才说明类、分片、身份快照与压缩信息。Scheduler 的返回值把这些信息转换成调用方看到的响应，不表示全局每个对象都经过外层检查。恢复预检读取的是一份持久描述；协调槽记录的是节点上的尝试，两种来源的可信度与可读范围不同。

恢复入口若收到多个用户与角色选项，会先判断是否跳过，再针对要采用的快照合并和替换动态用户角色。它选择哪些身份内容参与校验，并保留可选刷新闭包；这些材料的去向取决于运行中组件是否存在。它们不是 `Scheduler` 字段中另一个永不消失的任务表。服务重启后的启动清理则只依据已启用的后端可列出的对象，不会补造内存中已丢失的预约。

### 恢复与结果查询所用的小结构

`Status` 返回路径、开始/完成时间、状态、错误、体积数值和基础备份标识。体积来自描述的压缩前字节，用于说明而不是在线速率表；暂停下载也不会被折算成一个无误差的用户进度。恢复状态读取时先看匹配的内存位置，再通过存储或保存的状态回答。节点上的 `restoreStatusMap` 留着单节点结果快照，应由协调器及 RAFT 的最终数据来确认集群整体变化，不能仅靠单个节点的遗留记录。

`CPUPercentage` 是比例，不是“最多同时几份备份”。这个比例约束节点分片恢复的下载任务组，不是创建时统一限制备份数量。具体池大小由 `routinePoolSize` 计算：0 以 `DefaultCPUPercentage` 替代，超过 `maxCPUPercentage` 裁到上限；整数结果小于 1 时使用 1。普通恢复与基础链引用的 `readAndUnzipChunk` 都挂在该组；每个类的读取组、协调器的 RPC 组与 RPC 轮的节点数各有自己的流程和参数。从算术公式能解释并发上限，不能推导它如何影响实际在线 IO 或传输吞吐。

## 怎么实现的

### 授权与列表校验

`Backup` 开始计时并打印一次操作计数，先复制用户显式传入的 `Include`，再交给 `authorizer.Authorize`；源码直接警告权限构造会原地大写列表，复用原输入会污染后续响应与选择。读取存储位置之前不跑较重的许可检查；有请求不可用后端、目标选择无实际类或与正在进行的结构变化冲突时，就在这里提前处理。处理顺序本身也是契约的组成部分。

### 拆分包含、排除和运行约束

`validateBackupRequest` 不只检查长度。`Include` 与 `Exclude` 不能同时包含值；选择以后还要通过 `authorizeBackupClasses` / `permittedBackupResources` 的类权限边界。默认选实际静态或已有类时，与操作可用性、用户角色名称解析及重索引状态可能需要查询其他组件。不能把进入这个函数想成“只要输入 ID 不重复就通过”。错误类型会传给调用方，权限失败与请求内容不可处理不混合成一个泛用失败。

### 后端初始化在准入之前

外层拿到 `coordStore`，先确认后端模块与参数，处理可能的去重许可门槛，再调用 `Backend.Initialize`。这段属于同步请求处理；后端初始化可能是网络操作，也可能失败并返回 `ErrUnprocessable`。只有外层成功才构造 `Request` 并投递协调器；同步返回的是创建调用的响应，所以不能把初始化失败理解成存在一份将来会自行启动的待办备份。另一方面，协调器完成规划、预约和同步交付之后，文件上传等异步活动需要看其返回的状态，外层返回不等于它们都结束。

### 槽内互斥、尝试隔离与释放

`coordinator.Backup` 在 `lastOp.renew` 抢到槽后才做规划；`restorer.startRestore` 在节点侧也使用 `renew`，拒绝另一个正在执行的恢复。当前状态可以处在发送请求、取消中、完成或失败等阶段。`AttemptID` 用于下层控制关联，节点 `waitForCoordinator` 只比较 ID 收止信令，不能声称每处都做了尝试过滤。隔离规则要按发信和收信的实际代码解释。

`reset` 将当前槽放回空，随后新的操作可占槽。`CleanupUnfinishedBackups` 属于启动清理，遍历已启用后备，将不完整制作状态改成 `Cancelled` 并尝试写全局对象。它处理的是历史记录，不负责重跑队列，也不承诺把每个已上传 chunk 清掉。

### 去重能力是外层的另一道门

`dedupeReplicas` 是创建时的可选策略，非默认。许可为关时 `dedupeGate` 明确不允许；许可开启但规划器缺失也直接失败；许可策略门不满足则返回许可要求错误。恢复不经过这个创建门槛，源码注释还指出申请去重备份的能力不是仅凭恢复权限就能替代的。在其他提交或权限步骤通过之后才处理，目的是不让错误成为存在性的侧信道；这也说明“失效时所有策略都退化成普通备份”不是实现，错误会返回，需要用户明确处理请求。

### 恢复侧的预检先于节点分配

[Recovery 入口](https://github.com/weaviate/weaviate/blob/main/usecases/backup/scheduler.go) 保存验证后得到的全局描述符。`fetchSchema` 提取各快照，`SkipUsers`、`SkipRoles` 影响身份信息的实际应用，`rbac.MergeSnapshots` 与动态用户替换逻辑建立在角色选项与可用服务寄存器之上。`validateShardNames` 和命名空间检查在派单前排除明显不兼容的恢复。`restorer.Restore` 负责跨面的选择，外层同步返回失败在返回对象里打印相应原因；不能以为所有恢复检查都发生在每个分片文件下载完成之后。

### 定时调度与后台秒表的边界

调度器函数名里没有隐式定时：调用由外部 API 或应用触发，源码不做每天固定时刻自我唤醒。备份使用的定时要求不是这里硬编码的，不能把对象 TTL 的 `OBJECTS_TTL_DELETE_SCHEDULE` 或另一个子系统定时器搬到这里。`Scheduler` 也不承担对象存储全量清扫：启动清理只在初始化路径由配置接入调用；它不是常规失败重试或阻塞后的唤醒信号。

### 取消、查询与存储结果各有权限

`cancelIfInFlight` 只对符合当前槽的操作生效；取消操作可查授权并对照协调器中的 ID/位置。在协调流程中，`Abort` 取消可能进入文件读取、解压缩与上传，状态是内存如何对外给出的另一个问题。创建方一旦异步交出，协调器仍要等各节点回报，收到所有成功才满足它的完整阶段条件；错误/取消时也须根据描述符说明结果。`BackupStatus` 不是读“是否存在排队文件”，它读活动或存储状态，不会因把未知状态解释为“已排期”而凭空使用过往状态充数。

### 预算靠参数算值，不靠等待窗口

`fileWriter.WithPoolPercentage` 改变 `GoPoolSize`；创建协调器时收到 CPU 配置，下载调用把其传给 writer。`fetch` 每次并发提交受组的额度限制；压缩解压仍在进程内消耗 CPU 和磁盘，并未因设置百分比变成独立备份执行器。所谓停在高负载时段，只能由外部业务和调度习惯避免，当前层没有监测系统查询延迟或在窗口外蓄积请求的条件分支。因此图中将请求校验后的正常/拒绝边界画出来，而不是画一个不存在的“尚未开窗等待”节点。

<figure class="wiki-viz" data-viz="weaviate-backup-scheduler-auth-flow" data-kind="flow-chart" data-title="Backup 校验路径中的权限拒绝与交付边界"></figure>

## 一次操作里数据怎么变

假设运行中的节点空闲，A 的创建请求先通过授权、类选择和存储初始化。协调器把它的 ID 写到内存槽中，伴随位置与状态；此时仍未保证任何一份打包流水已对外上传。节点回执以后台进展更新；在协调器拥有槽的期间，B 带着另一个 ID 来，调用仍可验证它自己的权限和参数，若要在同一协调器上争槽，则因为当前槽已有 A 而返回忙错误。参数无法处理也会以正常错误失败，不会写入等待集合。A 释放槽后，新请求必须由调用者重新发起，没有唤醒 B 的后台步骤。

对存储与内存做对照：协调器可能已把本次进展记到全局备份描述，另一节点会通过状态回执观察，但槽中 `Participants`、本地 `lastOp` 与存储描述不是同一份数据。取消同一个活跃尝试时，`CancelRequested` 给操作打上标记，异步流程检查它并据此中断；底层任务真正结束以后才发最终状态。终态记录之后不应再有新一轮工作借用该旧结果，清理或写终态也不会自动撤销已经上传的 chunk。

另一个很小的例子是同一报告需要恢复两个类。外层先收集全局清单，再让协调器处理预备、预约和恢复阶段。预备期间各类的暂存文件是节点本地工作的材料，还不代表 schema 已将所有类切到服务视图；各节点恢复结果齐备后，协调器进入应用或按失败处理。`Finalizing` 使得对默认类型的外部取消被拒绝，避免状态写到磁盘时又给出一份相反的取消指示；此后是否所有类应用成功，要看逐个类返回与共同描述。两个类一成一败也可能写进同一份终态错误，恢复类并不因先成功的那一个而提前让别的类自动宣布结束。它验证“调度”与“执行”之间的缝，而不把外层请求授权、后端初始化、RPC 配额和文件调度混成一条按时钟增长的进度线。

## 关键取舍

- **准入比自动排队更简单明确**：同协调器重复占用直接返回错，不替用户猜测重试时间，也不保存一个会偷偷跨窗口运行的待办；代价是调用方处理失败、重试与命名冲突，节点间也需上层区分。
- **用最终确认取代凭一次写入声称成功**：协调器根据参与状态、全局描述和异步结果决定后续，适合跨节点的长任务；本地 `lastOp` 能及时供后端查询，却不是对的分布式结果账本。
- **只把确实存在的预算当作配置**：CPU 并发按硬件计算，不承诺即时的业务 IO 优先级；未知服务负载和网络、磁盘情况无法靠静态百分比算出。
- **授权先于许可能力探测**：避免把服务配置泄露成越权可读信息；用户需要在权限与启用条件都满足后处理拒绝，而不是先拿到一个失败任务以后再问能否执行。

## 边界与常见误解

- **纠正选题清单**：本页不是“按备份窗口在后台把任务错峰执行”的调度器。`Scheduler` 的命名和职责容易让人想到 cron，但源码 `Backup` 没有维护窗口、队列和等待窗外的状态元素；三个可视化的参数函数及互斥演进只是用来解释实际实现，不是虚构线上 IO 曲线。
- **没有跨节点的一个队列或全局共额**：每个协调器有独立槽，两个不同节点可以各接受一份本地工作。上层全局状态与下层节点工作也需分别解释，不应说任何时刻整个集群只能完成一种备份。
- **`ErrUnprocessable` 不是“稍后重试”的同义词**：不可用后端、输入矛盾、结构改动的阻碍都可能直接拒绝；许可拒绝更在权限之后。分布式任务的预约超时是另一阶段约束，不是窗口延迟。
- **恢复和备份不共享同一条准入规则**：初始化规则、许可策略及 deadline 有分支，但请求要实事求是说明哪个函数在检查。不能笼统的说所有写入/恢复都拥有同样选项。
- **进度拍照、取消与回收不相等**：状态被查到时来源可能是内存或后端，取消信令不会等价地删除所有历史对象；异步完成、预留失败和后续存储补救都可能留下可观察的阶段性材料。

## 源码落点

- [调度层入口与权限校验](https://github.com/weaviate/weaviate/blob/main/usecases/backup/scheduler.go)：`Scheduler`、`Backup`、`Restore`、`validateBackupRequest` 与清理。
- [协调器的等待与结果](https://github.com/weaviate/weaviate/blob/main/usecases/backup/coordinator.go)：`Backup`、`Restore`、`canCommit`、`commit`。
- [节点入口](https://github.com/weaviate/weaviate/blob/main/usecases/backup/handler.go)：`BackupRequest` 与 `OnCanCommit`；[尝试槽](https://github.com/weaviate/weaviate/blob/main/usecases/backup/shard.go) 的 `renew`、`reset`、`cancelIfInFlight`。
- [预算与下载并发](https://github.com/weaviate/weaviate/blob/main/usecases/backup/backend.go)：`routinePoolSize`、`fileWriter`、`fetch`。

## 参考

- [Weaviate 官方文档：备份与恢复](https://weaviate.io/developers/weaviate/configuration/backups)
- [备份调度器源码](https://github.com/weaviate/weaviate/blob/main/usecases/backup/scheduler.go)
- [跨面备份 API 后缀](https://github.com/weaviate/weaviate/blob/main/adapters/handlers/rest/operations/backups/backups_create.go)
- [本库相邻页：分布式备份 Coordinator](f68-distributed-backup-coordinator.md)

## 与主核 / AI 的关系

AI 应用常把向量文档、对象属性和索引文件放在同一套集群中，保存在线查询的体验不等于夜间让所有副本全开归档。这里给检索系统设计者的启发是：先把授权选择、快照准备、资源预算与成批解析拆开，在用并发时公开其真正限制。若 AI 平台需要业务备份窗口，就必须在调用本层之外建业务计划、可观察队列、重试去重和限流承托；那份计划也不是本页源码里已有而没有画出来的机制。这里把“调度”区分为一条可证实的规则：入口层检查调用资格与请求是否可处理，真正的协调器另占单次工作槽。于是第二个请求不会静默订阅第一份请求的结果，也无需等待不存在的形状来决定能否处理。其他松耦合事项也同样要有归属：外部定时器可以发起请求，但不会更改进口层的检查；节点的池可以按比例算预算，却不能替代数据库上线时的负载观察；对象到期删除则另有时钟、批删和可见性规则。

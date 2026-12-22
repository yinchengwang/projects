---
project: vald
feature: rotation-job-operator
title: 轮转作业协调器：按注解发现缺口，去重、限额再创建 Job
page_type: feature
schema_version: 2
refs:
  - path: pkg/index/operator/service/operator.go
    symbols: [operator, New, Start, podOnReconcile, reconcileRotatorJob, needsRotation, createRotationJobOrRequeue, ensureJobConcurrency, createRequired, createSkipped, requeueRequired]
  - path: pkg/index/operator/service/options.go
    symbols: [WithRotationJobConcurrency, WithReadReplicaEnabled, WithReadReplicaLabelKey, WithK8sClient, defaultOpts]
  - path: pkg/index/operator/usecase/operator.go
    symbols: [run, New, Start]
  - path: internal/config/index_operator.go
    symbols: [IndexOperator, IndexJobTemplates]
  - path: internal/k8s/vald/annotations.go
    symbols: [TimeFormat, LastTimeSaveIndexTimestampAnnotationsKey, LastTimeSnapshotTimestampAnnotationsKey]
  - path: internal/k8s/reconciler/object.go
    symbols: [NewObjectReconciler, WithObjectOnError, WithObjectMaxConcurrentReconciles]
---

# 轮转作业协调器：按注解发现缺口，去重、限额再创建 Job

## 先讲个场景

只读副本常驻，不值得每次快照一变就永久再跑一个作业。索引 operator 关注 agent Pod，通过两类时间注解比较“这次是否已经轮转过”。对确实需要换卷的副本先查已有轮转 Job：目标相同就不重复创建，名额满则稍后重新协调。真正创建时，它只取作业模板并加上目标副本的标识，不调用 gRPC 建图，也不由这份协调器直接执行快照。并发上限在协调端的可观察职责是限制**未结束的轮转 Job 数量**，不是从代码中保证某个时刻恰好会有多少个 Pod 在写存储。

从运维角度看，一个新 Pod 事件先遇到本地选择条件，再经过列表查询，最后才可能产生一份 Job。某个目标已经有一个未结束的作业，名额不为空也不能再补一份；某个目标还没出现，其他目标却占满名额，则这次协调不能阻塞在一个等待循环里。后续观察需要区别“已存在，没人需要再提交”和“现在没有名额，下回也许能提交”。题目的最后一层还涉及对时间注解可信度的约束：读数正确只决定一次待处理信号，不会使底层对象操作、重试或 Pod 调度自动变成跨 API 的原子步骤。

## 一句话职责

启用的 `podOnReconcile` 调用 `reconcileRotatorJob`：用 Pod 索引标签匹配 Deployment，再比较时间注解；需要时由 `ensureJobConcurrency` 判断 `createSkipped`、`requeueRequired` 或 `createRequired`，最后基于模板创建带目标注解的 Job。

## 机制是什么

### 只对选中的 agent Pod 建立协调入口

`New` 用命名空间和 `app` 标签筛 `isAgent`，再以谓词交给对象协调器。`readReplicaEnabled` 关闭时 `podOnReconcile` 直接返回空结果；开启并不代替 Pod 标签过滤。`reconcileRotatorJob` 先读取 Pod 的 `PodIndexLabel`，注意它并不从 Deployment 的人工修改目标注解推出目标 ID。再用 `readReplicaLabelKey` 匹配同命名空间的 Deployment，从中取第一项作为时间基线。返回的错误可让协调器安排重入；不是未经检查就填出一个空目标再提交 Job。

### 先有保存时间，再判是否落后

`needsRotation` 读取 agent 的 `LastTimeSaveIndexTimestampAnnotationsKey`，未出现就返回不轮转，不把“没保存过”当成零时间。存在时按 `vald.TimeFormat` 解析，格式错误返回错误，不启用任何伪造的默认值。对于 `.Pod` 上的 `.Annotations` 与取出的 `.Deployment` 的 `.Annotations`，这里读取的是 Pod 与 Deployment 外层元数据，而非 Deployment 的 Pod 模板注解。Deployment 有快照时间也解析，严格在保存时间之后则跳过轮转；不大于保存时间或缺快照注解则走入创建链。因此相等不是“已经落后”。

### 判据可重复，不等于资源操作全幂等

检测成功只回答当前快照落后；同一个 Pod 可能因状态变更再被送入协调。去重使用作业模板注解里的目标副本 ID，`PodIndexLabel` 可能从 Pods 改成 Deployment 的名字，两者不总是相同。单次执行先查并发、后去重；先判到上限就返回重入，不能再凭后一步判断“其实已有本目标 Job”。源码明确把这个非原子性留给默认的单协调并发约束。读取、判定与创建不是跨集群事务。

例如，同一刻两个副本都刚刚收到更新通知。准备动作只做比较，不向另一个副本写入任何标志。这时看已有任务数量判断各自是否可以提交；拆开数量阈值与目标值，能解释为什么一个协调入口需要多次观察 Kubernetes 状态，为什么未结束的空闲窗口仍占有名额。源码中的三种结果不是操作结果本身：创建请求成功仅表示新建了这一份 Job，尚未说明副本文件正在落盘或轮转的四步已执行。

## 数据结构长什么样

`operator` 持有通用 `client`、`deployments` 和 `jobs` 两个资源客户端，以及基础 `rotatorJob`。协调入口通过参数和选项注入 namespace、rotatorName、目标注解键、标签键、`rotationJobConcurrency` 与 `readReplicaEnabled`。并发检查的结果用 `jobReconcileResult` 枚举表示：创建、因已有目标而跳过、因名额而重入。Pod 的标签与注解是来源；目标 Deployment 的注解是基线；已存在 Job 的 `.Spec.Template.Annotations` 则是判重依据，三者有不同位置，不应混成一份期望资源。

模板是 `IndexJobTemplates.Rotate`，不是其他三类作业模板。每次真正提交时先 `DeepCopy` 再改模板注解；外层 `.ObjectMeta = k8s.ObjectMeta{GenerateName: ..., Namespace: ...}` 换成命名前缀与命名空间。递交的是 Job 的模板内容与边界信息，没有在算子端另起轮转 goroutine；常规 Job 控制器决定创建 Pod 及如何重试。

观察一份已存在的作业，首先落到它的名字、命名空间和控制器条件，然后再判断它是不是可再次使用的轮转实例。计数是资源状态：`Active`、`Succeeded` 和 `Failed` 会随生命周期变化，不能因为它们看起来等于某项容量而替代其他字段。判断入口是否会执行还要看 `readReplicaEnabled`；配置这个布尔位、创建服务实例和控制器实际回调是三件事。通过用例创建的 `run` 持有这个 operator，只决定服务的启动与停止；状态从 Kubernetes 查询而来，并非先从服务器内存估算出一个副本总数。

另一个差异是资源用途。这里用 `deployments` 读取已命名的只读副本的 Deployment 基线，用 `jobs` 写新的轮转作业。之前讨论的轮转器有快照、声明和 Deployment 三个写入客户端，因为它在执行替换；当前协调器拿到的 `rotatorJob` 是作业内容，不是已经挂载到某个卷的模板。看到相同的前缀标签和目标 ID，也仍需检查注入的位置：它们分别处于不同的资源类型，不能用同名键代替字节内容。

同一个键在这张表里承担不同作用：保存时间是 Pod 注解，快照时间是 Deployment 注解，作业模板中的目标键则用于新建与去重，而不是给时间键赋上相同的值。协调循环并未自建一个以副本 ID 为键的任务字典；每次候选创建重新读取作业列表，临时列表只在本次执行存在。换一份读到的状态，就已经足够改变分支，不需要上一个回调发出指令才能进入下一个状态。配置项可以控制上界和目标范围，但不会把列表内部的数据变成持久变量。

<figure class="wiki-viz" data-viz="vald-opv2-annotations" data-kind="matrix-grid" data-title="两种时间注解的比较，与三个协调结果各自的触发条件"></figure>

## 怎么实现的

### 入口过滤、匹配和错误返回

`New` 的 `WithObjectOnError` 只挂日志回调，`WithObjectForOptions` 才附加 `isAgent` 谓词；因此“监听目标”与“失败如何处理”是两处配置。控制器的协调并发与重选主由基础层提供；这个服务没有另行设置协调并发上限。配置关开关时，它不会装出空结果发 Job。

`reconcileRotatorJob` 遇到 Pod 没有索引标签就返回 `false, nil`。查 Deployment 时有错误向上返回；零项是一个业务错误。取回的对象传进 `needsRotation`，判为无需轮转直接结束。只有在 `needsRotation` 返回真之后，才查已有作业。方案没有要求 Deployment 真的已进入某种可执行状态或先等目标看起来空闲；旧卷是否精确实为该快照也留给上一页的轮转服务与集群语义。

### 时间字段、错误和“不要求轮转”的区别

`needsRotation` 对缺少保存注解与格式错误分别处理；没有快照注解不会直接判为需要轮转，也不同于当下能确认它落后。它把两个时间当作有顺序的信号：若快照时间严格较新，意味着做出快照后再保存的索引更新，不纳入当前换卷；若快照不晚于保存（包括相同）才返回真。这里并没有比较 Pod、Deployment 的 `Generation` 或创建时间，也没有把作业的入参注解自动当成现存快照的标记。错误路径是返回错误，创建路径是返回真，作者不应把它们合并成一条“注解不匹配”。

若 Pod 刚刚新建并且没有保存时间，可能出现随后保存时间给齐才进入下一轮的安排；在前一轮里，返回成功且不再做额外操作。若错误的字符串在之后被更正，协调器可再次收到 Pod 更新并重新读注解。此处的区分是源码语义，不是一项处理策略建议。

### 同一目标作业的占位与拒绝重复

`ensureJobConcurrency` 用 app 等值筛选同命名空间 `rotatorName` 的 Job，而不是把配置下来的所有 Job 都纳入限额。先尝试去掉不再计入的项，再判上限，再看每个剩下的作业里有没有一个目标注解等于本 Pod 的索引。同一目标存在就返回 `createSkipped`；没有就进入候选创建，即使当前没有活跃 Pod。已成功的作业不会因状态看起来不出错而长期阻塞下一次轮转；它必须被识别为完成项或带真终态条件。

用 `Spec.Template.Annotations` 而非 `job.Status` 作为去重字段。模板允许为空，缺目标键时直接不参与比较；找不到完全相同的字符串才会走到创建。已经完成并移除的作业不参与内存或清单占位，后续一次轮转可以重新建；因此“模板是重复目标”与“已有一个可再次利用的任务实例”不同。外层名是生成前缀形式，去重不是按上一次这个名字，也没有保存一个只属于该目标的映射表。

### 并发名额包含刚建与正在退避的作业

`app` 等值与命名空间共用的过滤器选出一族任务之后，去掉结束项：`Active` 为零且 `Succeeded` 大于零，或条件列表中存在 `JobComplete`、`JobFailed`，且状态是 `CoreConditionTrue`。仅看失败计数不足以识别结束，因为 `OnFailure` 重试的 Job 可以暂时没有活跃 Pod 而有失败次数；刚创建的作业也可以三个计数都为零。这两个窗口仍然占协调名额，否则再次列出时可能产生同目标重复作业。

删除了处理终态项之后，对剩下的列表判 `len >= int(enum.five)`，即 `len(jobList.Items) >= int(o.rotationJobConcurrency)`，返回 `requeueRequired`。于是限额为一时，在重试窗口下即使没有活跃 Pod，也不会因为“看起来闲着”就创建。该判断只看协调侧那一类未结束任务，没有看 Pod 的真实 CPU 使用、存储吞吐、进度百分比或每 CPU 配额。达到上限时不是同步在函数里等待，而是让上层返回 `Requeue: true`。

`rotationJobConcurrency` 默认是一，选项允许正整数，零被拒绝。这个上界是算子进程内管理的一道门；不能用一次列表看到的对象数量替代已经发生在集群中的实际执行量，例如别人直接提交、历史终态还未清除或对象刚更新但状态延迟。上限是编排层对作业生命周期的节流，而不是磁盘 IO 限速器。

### 只有判定为可创建才做 DeepCopy

`podOnReconcile` 把 `reconcileRotatorJob` 的布尔重入状态原样放进 `k8s.Result.Requeue`。只有 `createRequired` 才进入真正新建。把基础 Job 深拷贝后，以本次索引填充 Pod 模板的目标注解；注解字段为空时先初始化映射，最后写入生成名称前缀与命名空间，交给 `jobs.Create`。创建 API 成功才返回 `false, nil`，失败则把 API 错误包装后返回，不把失败误当成资源已存在。

由于 `.ObjectMeta` 覆盖而保留了 Job 的 `.Spec`，提交多个目标时不会把前一个目标的注解写回共享的模板；这一点偏向避免协调器只改变本地对象却最后提交的不是本目标的 Job。它同时意味着，若模板外层另有标签依赖，需要在理解这次任务身份时再核对，不能仅凭临时对象上的所有字段都被保留。图中的单个目标只是幂等身份的线索，不是执行中的共享内存变量或取代控制器状态锁。

<figure class="wiki-viz" data-viz="vald-opv2-sequence" data-kind="sequence-diagram" data-title="从 Pod 事件到提交 Job：两次读取和三个返回点"></figure>

### 重入不是阻塞，也不是重新排队到固定延期

`requeueRequired` 的返回经过 `podOnReconcile` 显式设置为 `.Requeue`，并未设置 `.RequeueAfter`，源码注释让调用框架安排退避。它不是阻塞协调器直到 Job 完成的循环，也没有在服务里自设一个固定时间表决定下一秒调用。列表读失败、匹配失败、创建失败都从函数返回；一次运行结果可能发进控制器的错误通道。这与 `createSkipped` 的“已有同目标”和 `requeueRequired` 的“名额已满”目的不同。

所以同一目标被占住时，新 Pod 事件并不必让它排队；入口重新协调一看已有目标就跳过。另一种副本遇到名额不足，会返回等后续协调，直到已有作业从待计集合中释放名额或发生对象状态更新。没有在此分支上主动删除已完成的目标 Job，也没有向集群声明按比例降速策略。重入的时机与退避由外部控制器的实现决定，不应表述为精确的秒级重试频率或所有副本逐个立刻建任务。

### 预算、去重和并发判据之间的缺口

`ensureJobConcurrency` 上方注释承认它无法处理并发调用，依赖 `MaxConcurrentReconciles=1`。这里的列表、项比较与新建跨越多次 API 操作，不共享一个可以扣减的原子配额。两个协调者同时读完列表时可能都发现未满；主选配置与命名前缀不能代替集群幂等键。作业控制器虽然可协调 Pod 执行，却不能自动猜此处目标注释的去重含义。因而可把本题理解成**通常一次协调下维护的去重和限额协议**，不是适合无约束多写入者的通用并发租约。

`Requeue` 本身也没有重跑一项已经创建的交易，它只是让控制器重新观察。框架错误处理、业务返回值和模板生成错误应区别记录。配好 label 后真正派生的 Job 还须由控制器创建，模板里的参数进入副本服务；上一页的快照切换与清理也不由这里替代。检查边界要分辨两个生命周期层次在各自领域里怎样完成工作。

## 一次操作里数据怎么变

从触发输入开始，已有对象和新的协调结果不会同时改变。第一轮在一个 Pod 带有索引标签时，先确定同标签 Deployment，再把保存和快照时间转换为时间先后变量。这里没有保存到数据库，也没有在局部把某条历史作业直接划成终态。若保存时间较大，便跨过“无需轮转”分支；若很快被另一个事件更新成新的时间，后续观察可以反向前进，并不存在由旧一次成功轮转拿到的永久豁免。错误读取也不会悄悄给某个字节数组填入初始日期。

设一个 agent 的保存注解为时刻 12:00，Deployment 的快照注解为 11:50。不带索引标签的 Pod 不进入匹配；有标签时，从标签匹配的 Deployment 中取第一项，判断保存时间在快照之后，因此需要轮转。已存在一族同前缀的未结束作业中，若其中本目标占一个位置就跳过，后发 Pod 事件看到同样具有该标识而无需新建；若不存在且列表长度尚小于上界，就复制基础模板，将模板的注解键设置成该目标，Job 的新生对象出现在集群里。

若列表有多个匹配对象，只能说最终比较的是当前选中的那一份。资源字段、标签值与时间数值共同组成判断输入；只有判断为需要创建后才向 `.jobs.Create` 发请求。新 Job 成功建立，注解确实已写入它内部的 Pod 模板；若失败就没有形成可被此流程提交的那一份成功新建对象。新建对象再进入集群的调度与 Job 状态汇报周期，这些更新会留给之后的协调观察，不需要这条处理回调手动把自己持有的列表再写一次。

随后这一 Job 进入 `OnFailure` 重试窗口。即使此时活跃数没有增长，它没有真终态条件，不应首先从待计列表中移除；限额满时请求得到延迟重排，不是并发未满后就立即新建。假如状态被 API 写入真 `Complete` 条件，下一次列表处理就会过滤它。作业对象可以仍留在集群历史中，但再次遇到已变化的保存、快照时间，同目标就能重新得到创建机会。这个过滤改变的是协调器配额与去重视图，不是物理删除历史 Job。

如果 Deployment 快照时刻改成 12:01，则当下不进入并发和创建链；它保留在集群中的只有一个较早轮转作业也不改变“本轮跳过”的判定。下一次保存注解到达更晚的时刻，才可以再次比较。若读取 Deployment 失败，没有足够信息判断新旧，不能把不完整读取当成 11:50 和 12:00 已知，并把它计成成功轮转。

<figure class="wiki-viz" data-viz="vald-opv2-concurrency" data-kind="flow-chart" data-title="已有目标、名额已满、可创建与 API 失败：不把四种情况混成一个分支"></figure>

## 关键取舍

**用两类时间推进，而不是持续扫描索引内容。** 协调只看明确的保存、快照注解，成本低而依赖注解准确。没有保存注解先退出，对陈旧或格式错误的值返回可达的错误；代码未检查快照对象真实性，不能单靠这两条信号断定卷内容已一致。

**去重和量控分开表达。** 重复目标跳过多创建，满额另行重入。代价是单次检查内先限额再比目标，已有自己作业但额度满会先进重入分支；调用规模较大时，默认单协调者成为必要约束。

**创建 Job 与运行 Job 分开。** 服务控制申请数量，不保证替换过程中的存储负载始终均匀。把未结束和退避窗口留在预算里，保护持续替换的间隔；实际执行结果仍看 Job 与 Pod。

## 边界与常见误解

- **缺快照注解不是落后，缺保存注解也不是零时间。** 一个是缺失而继续向前判定，另一个直接不轮转；任一个已存在但解析失败报错。严格 `.After` 避开相等即重复创建，不能改成简单的字符串大小或“设置越多越更新”。
- **“并发”不是当前运行 Pod 个数。** 列表以命名空间和前缀标签选 Job，终态条件或有成功计数的零活跃 Job 才剔除；刚创建与重试退避窗口保留，可能是保守占位。运行器没有 IO 限速和额外的精确比例调节。
- **预算不能代替分布式幂等。** 函数先滤掉结束项、再限额、再去重、最后异步创建，不是一次 List 与 Create 的原子操作。注释假设单并发协调，没有以 Service 名或 Job 前缀在集群侧取得唯一的创建键。
- **清单中 `Requeue` 表示稍后再看，不表示立即自动等到空闲。** 服务未设置重入延迟而交给基础框架；fail 创建不会声称作业存在。
- **时间顺序不是上一份快照的真实性证明。** `needsRotation` 只读两个注解，未读快照内容、卷的创建成功条件或副本挂载；对相等值和更晚快照都跳过。另有 Pod 缺少保存时间就不启动，所以用“两个注解不一致就创建”解释错误。协调器对已有任务有保守后果，也没有把任何未完成但无 Pod 的任务自动清掉；完整的容量与幂等分析必须结合它对终态的筛选。

## 源码落点

`pkg/index/operator/service/operator.go` 174–254 行有入口和时间比较；257–352 行有创建、配额与去重。`pkg/index/operator/service/options.go` 的 `WithRotationJobConcurrency` 拒绝零；`usecase/operator.go` 传入模板和选项；`internal/k8s/vald/annotations.go` 定义这两个时间键与 RFC3339Nano；基础协调器 `internal/k8s/reconciler/object.go` 与 `base.go` 提供重排及默认并发设置。

## 参考

- [Vald](https://vald.vdaas.org/docs/)
- [Kubernetes Job 的状态](https://kubernetes.io/docs/concepts/workloads/controllers/job/#job-status)
- [Kubernetes labels 与 selectors](https://kubernetes.io/docs/concepts/overview/working-with-objects/labels/)
- 同项目的[轮转的快照与 PVC 切换](<f32-readreplica-rotate.md>)、[index-manager 周期驱动](<f20-indexer-tickers.md>)与[只读副本写保护](<f45-read-replica-write-reject.md>)。

## 与主核 / AI 的关系

主核面对背景维护作业时，可把“指出要补什么”“去重”“限总量”“真正执行”分别负责，日志与排障就能定位是哪层。AI 资料库的重新索引也有类似设计：保存完成时间作本地依据，轮转完成通常不是同一个提交事件。这个协调器可参考的是把未结束的作业留在预算中、已经完成的按终态释放名额；应再利用的则是幂等任务接入与可观测进度，而不是把已经入队当成已经给出答案。

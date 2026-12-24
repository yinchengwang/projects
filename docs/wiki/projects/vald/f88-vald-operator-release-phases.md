---
project: vald
feature: vald-operator-release-phases
title: "ValdOperatorRelease 的阶段推进：按条件入站检查，按结果推进或回退状态"
page_type: feature
schema_version: 2
refs:
  - path: pkg/operator/vald/service/reconciler.go
    symbols: [resourceController, NewReconciler, For, Owns, Reconcile, reconcileValdOperatorRelease, reconcilePhase, syncPhase, rollback, advance, phases, checkClusters, vrsReady]
  - path: pkg/operator/vald/service/phase.go
    symbols: [phaseWaitForClusterCreate, phaseWaitForCreateVrs, phaseCompleted, result, phase, phases, condition]
  - path: internal/k8s/vald/operator/api/v1/valdoperatorrelease_types.go
    symbols: [ValdOperatorReleaseSpec, ValdOperatorReleaseInfra, NodePools, ValdOperatorReleaseStatus, ValdOperatorRelease, ValdOperatorReleaseList]
  - path: pkg/operator/vald/service/rules.go
    symbols: [resolveAgentNodePool, agentPvSize]
  - path: pkg/operator/vald/service/options.go
    symbols: [defaultOpts]
  - path: pkg/operator/vald/config/config.go
    symbols: [Config, Load]
  - path: pkg/operator/vald/service/reconciler_test.go
    symbols: [TestReconciler_Reconcile_RequeueRules, TestReconciler_FailedPhaseRollsBackLaterConditions]
---

# ValdOperatorRelease 的阶段推进

## 先讲个场景

一份集群内的发布声明想要等待基础设施资料具备，再生成和同步下层发布对象，最后在状态中标为完成。外部资源可能还没出现，API 写入可能出错，一个早就记成成功的阶段也可能因新观察没过。如果只凭上一次检查的布尔值继续往下一步走，此时还要核对具体条件、回排间隔和实际资源，不能只凭某个完成标记判断系统是否已恢复。

vald 的 `ValdOperatorRelease` 控制器为这条过程定义少而明确的自定义阶段。阶段以 conditions 的 Type 标识，Phase 和 Progress 提供另一视角的进度。虽然有三个命名阶段，它并非只给一个计数器加一：构建错误、等待型 Unknown、检查 False、子资源消失，以及 requeue 设置都有不同处理。状态回退也不等于撤销资源，不能把控制器的“rollback”从函数名误读成数据库事务。

## 一句话职责

`internal/k8s/reconciler` 里的 `reconciler` 按控制器请求取出 `ValdOperatorRelease`，遍历与阶段对应的 conditions。它用 builder 和 Syncer 同步所需对象、检查就绪，更新状态，再按错误或等待设置决定本轮是否 requeue。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f88-pipeline" data-kind="arch-layers" data-title="期望规格、集群对象与状态条件分离，推进由构建、同步和就绪检查连接"></figure>

`pkg/operator/vald/service` 是控制器实现，文件内有主要方法 `Reconcile`、`reconcileValdOperatorRelease` 与 `phase.go` 中的三阶段常量。WaitingClusterCreate 主要检查集群输入和 Ready 信息，WaitingCreateVrs 构建并同步 ValdRelease 等对象且回读判断，Completed 是无 build/check 的终态。Phase 以外的 conditions 是具体判断；若条件齐全且 True，推进方法可给后续阶段播种一个条件，让之后的持有者继续检查。

具体负责资源部署的 builder 和下层的发布资源不是本函数创建的长期运行进程。Syncer 处理 desired objects，发布资源最终如何管理 Pod、服务或节点资源由相应控制器或 Kubernetes 机制负责。因此状态的到达不使这些组件自动继承一致的执行时刻：可能已有对象更新，而这道检查还在进行；可能 spec 又变了，而当前检查依据仍是上一轮读到的对象。重入和重新观察，是推进这一设计的一部分。

`NewReconciler` 先为已有 manager scheme 登记客户端、ValdOperatorRelease、ValdRelease 等类型，再建 resource client。登记错误有日志；构造原生客户端失败时把错误存进 initErr，再由 Reconcile 的行为报告，原因在于控制器接口没有返回错误的构造签名。构造后不意味着所有阶段的 resources 已经部署。manager 的 worker 数和限次由控制入口配置，它们不替代各轮的 requeue 策略。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="vald-f88-nodes" data-kind="struct-layout" data-title="规格与状态的结构：Infrastructure、VectorEngine、阶段条件和进度"></figure>

自定义资源有 Spec 和 Status 两块。`ValdOperatorReleaseSpec` 中 Infrastructure 是一组对象，元素含 Role、Type、Active、Clusters、NodePools，指让哪类角色关联到哪些集群结构。Cluster的ID与Name是期望的具体标识，缺少标识并不证明资源同步从未尝试，可能先在这一组等待。NodePools 是 general、agent 类型的 NodePool，保存资源及 Replicas；规则对专用 agent 缺失或副本数零可退回 general，若两者都没能从用户传来的数据得到对应量，也能返回空规格。**有 NodePool 这个字段不等于所有集群节点都已被创建或可供调度。**

VectorEngine 的 `Vald` 有 Defaults、Agent、Indexer、Gateway、Discoverer 与 Overlay。例如 Agent 内有 NGT 设置、持久卷相关选项，Indexer 内有调度和暂停等字段，Gateway 内有 Ingress 资料。它们是声明式输入；builder 可以按这些值构建不同 ValdRelease，但共享的集群规则与模板决定如何叠加到最终对象。读取 Spec 字段不能直接等同查看一个运行中的索引、模型或 Pod。资源数量语法无效或轻微不匹配也不代表此控制器将替你发起全部手工检查。

`ValdOperatorReleaseStatus` 有 Conditions、Phase 和 Progress。一条 condition 的 Type 对应阶段名，Status 为 True、False 或 Unknown，Reason 和 Message 是辅助解释。`Total` 由 `len(ps)−1` 定，因为 Completed 不是工作步骤；`Completed` 以最新/初始给定进度有关下标呈现。阶段名字与条件名共用，但条件可能不止一条；只读 Phase 而忽略其它条件，可能漏掉后面过期 True 或一个阶段等待的状态。Progress 被源码当作状态值，不是集群操作原子账本。

配置把回退、等待、成功重排及同步与匹配的开关传进 runtime Config。它们是 operator 的配置，不是每个 CR 的 spec。不能因为 API 上看到 success 字段为空就断定该次等待没有安排；Reconcile 另有 waiting 默认三秒。本文不把任何特定部署的 Chart 默认值包含在此现象中，尤其 on_error 的层级还受配置生成与实际返回方式影响。

### Conditions 在实际对象里何时写入

`phases` 每轮从读取的规格重新构造，并把解析到的节点池资格带进闭包。条件类型确认当前进入哪个阶段，却不拥有集群对象本身。`UpsertCondition` 在状态为新写入或改变时替换该阶段的条目；状态和解释不变，源码中的这项函数不会再写。返回结果分别处理进行中、成功和失败，外层最终以一次 status 更新体现。由用户读取的快乐路径和失败、等待可能共享同一个条件字段，所以不能仅以字段存在就认定这次顺利完成。更多状态细节来自消息和 reason 的区别。

### 各项资源规则不在 CR 的读取器内执行

NodePool 的规则可由业务服务另外调用 `agentPvSize`，根据内存和比例计算卷容量再取最小值或到达整 Gi；这不是每个 CR 中所有存储量字段都按同一规则直接修改。AgentPodsPerNode 与匹配开关在创建 objects 的 builder 和节点池解析中有位置，K8s 调度或所需节点容量不因此直接确认存在。将 Spec 同时当作部署执行账与最终性能结果，会把对同一个字段的读取与资源实际创建混为一谈。

## 怎么实现的

### 阶段表与当前条件从哪里来

<figure class="wiki-viz" data-viz="vald-f88-stage" data-kind="step-machine" data-title="按 Conditions 推进：初次写 Progressing，通过再推进，失败回退到出错位置"></figure>

`phases(cr,capability)` 每次处理重新生成表。它以闭包持有本次 CR、配置与已解析的节点池信息。两阶段主要动作的构造也在这里安排：首阶段 `checkClusters` 只能检查现有声明和 cluster 达标信息，本方法并不创建远端集群；VRS 阶段保存本次 build 的 items，检查过程使用它们再做回读。因为不同阶段可访问自己上次已构建的对象，表不能当作彼此毫无关联的纯常量。

没有 Conditions 时，代码将 Phase 设为首阶段名，插入 Progressing，随后返回，暂不执行首个实际 build。已有 Conditions 时，逐项取 Type，按表查下标；未知 Type 被警告并跳过，终态无 build/check 直接跳过。执行中某个阶段 `reconcilePhase` 仅对失败的调用记录 False 或等待的 Unknown 后返回，随后 rollback。只有在遍历结束且所有相关阶段达 True 的情况下，才可能 `advance` 给下一个阶段写名称、Progress 及新 Seed 条件。初次填表时依赖的条件与循环内的执行不同，不能描述为每次都同时检查所有对象。

`checkClusters` 首先拒绝完全没有 infrastructure 配置的情况，以 Failed；只 Active 的条目参与检查。Active 条目无集群列报失败；有 Active 但集群标识缺失则 Pending。没有任何 Active 项时也 Pending，说明等待至少一个启用条目。这些分支可能基于 spec 的当前内容，并与 builder 以后跳过 inactive 条目的行为相协调。cluster 有合法 ID/Name 只能解释为这两项资格满足，不是网络、索引或存储服务已经可提供搜索。下层 readiness 由各构建器的检查和控制器后续处理分别负责。

### 构建目标与同步，并不等于只有 Apply

VRS阶段由builder返回资源items。若得到空items则报错，有意不交给Syncer，因为空desired可能被理解为要清理原有托管对象。Infrastructure全部inactive、过滤后无可匹配节点，都是可能产生空集合的情形。拆除部署应通过明确删除或期望缩减完成，而不能依赖一次没有匹配的渲染。这里的检查避免把不完整的观察变成清除，也不会凭空构建对象。

`resource.Syncer.Sync` 持有创建、更新、清理托管对象的逻辑，使用 owner references 和 generation 等标记。相同阶段的一个 build 产生多个对象；部分已写出后再遇错，汇报的局面已不是内存中只有一组未应用 items。Sync之后，VRS 的 `vrsReady` 又逐个读取本次构建的 items：忽略 NotFound 后可能是 Progressing，其它读错可为 Failed。这跟 Sync 本身成功具有不同结果；有时资源已经写进集群而就绪检查没通过，有时回读仍无对象却尚未宣布失败，只能等待重试。外层等待与错误区分正是在保留这类区别。

### 拒绝把 Unknown 当普通失败

`phase.condition` 把 result 的 status、reason、message 变成 Condition；未指定消息才使用该阶段默认 message。Progressing 与 Pending 都是 Unknown，但它们的 Reason 不同。checkClusters miss 时给出 Pending，vrsReady NotFound 等路径可给 Progressing。条件更新 `UpsertCondition` 和一般 SetStatusCondition 不同：该项 Status、Reason 或 Message 变化时替换并设新时间；三者完全一致时不重写。rollback 时使用另一个 SetStatusCondition 的语义，对后项为 True 才将其降为 Progressing。不能由所有条件更新都推断每次都会写时间戳。

`reconcilePhase` 在 Sync 或 Build fail 时把当前项写 False 并返回错误；无检查函数而阶段成功结束则照常。check 返回 Unknown 时返回带 `errPhaseWaiting` 的错误，False 为另一个处理错误；**这个错误是内层用来区分类别的信号，不是所有错误都可供外层用同一速度重试。** Syncer 或 builder 错误可以带很长的原因链，wrapper 保留上下文；rollback 会因任一返回错误发生，但根据 False/Unknown 条件，用户能分辨这次是等待还是明显失败。

### Reconcile 的四种外层结果

<figure class="wiki-viz" data-viz="vald-f88-requeue" data-kind="flow-chart" data-title="Reconcile 的四种返回路径：NotFound、等待、失败和成功"></figure>

`Reconcile` 先查 r.initErr，若不为空即带错返回。取对象时，NotFound 通过 IgnoreNotFound 识别：配置 not_found 大于零则返回固定 RequeueAfter 并 nil error；否则当前返回空 Result 和 nil。其他读取错误直接返回，让控制器运行时按其重试机制安排。源码里的重排并不是承诺该对象已存在、也非在当前 Reconcile 同步创建缺失的 CR。

reconcileValdOperatorRelease 错误若是等待归类 `errors.Is(err,errPhaseWaiting)`，返回 RequeueAfter=`waitingRequeueInterval()` 且 err=nil。该等待时长在有 success 配置时取 success，没有则用三秒，不是看 on_error。若当前是普通失败，on_error>0时返回仅带固定 RequeueAfter、err取消掉的结果；源码注释指出同时返回非 nil 错误会招致运行时忽略指定间隔而走默认限速。on_error 未配置就交回原 err。 **协议是这一层有意吃掉错误，固定重排时调用这种返回值不算成功完成。**

正常回合 success>0 时也返回固定 RequeueAfter，否则返回空 Result、nil。这按源码措辞用于让已完成对象继续被周期性检查；它不是动辄理解为“只有一次最终成功”。是否某个后继资源变更、再次 requeue 或另一个 controller 创建新工作，要分别依据该观察知识。此处的四个周期都是循环控制策略，真实队列兼有上下文结束、请求调入、其它重入事件；底层对象数量和业务可用状态需要通过它自己的资源、请求和观测来核对。

### rollback 与实际改动之间的距离

<figure class="wiki-viz" data-viz="vald-f88-rollback" data-kind="sequence-diagram" data-title="Sync 先改变集群对象，再形成条件结果；rollback 只回写本地状态"></figure>

进入 `reconcileValdOperatorRelease` 会保存原 Status 的深拷贝。成功或失败返回时，按语义深比较判断 Status 是否变化。变化才调用 UpdateStatus；更新失败时和原处理错误 Join。Status 通常在独立子资源，不由每份 desired 内容来覆盖。若原始处理本就带错，更新它仍然执行一次，便于看到失败结果。状态更新偶尔可能报版本冲突之类，由外层普通错误或它的固定错误重排策略接续，丧失干净写入不等于上次实际资源修改不存在。

`rollback(ps,idx,cr)` 把 Progress.Completed设为出错下标，对后续条件中 Status 为 True 的项改设为 Progressing。错误条件的自身位置已经由 Upsert 写好；对不应有的后续成功作降级，使早期失败和后项成功不并读。 **它没有删除或对先前同步对象调用 Sync 回滚、回放一份原模板，或在另一处记下每次集群写入。** 所以状态看起来退回到某阶段，不代表云端已恢复成旧部署。下次调用的可用资源为新一轮读到的对象、当前 spec 及 builder 输出，它们可能包含上一轮已 apply 的对象；重复调用的状态更新不同于所有对外修改均撤销。

## 一次操作里数据怎么变

例如 Configured CR 尚无 Conditions。一次 Reconcile 会以 init 状态写出首阶段的 Progressing，若 Active 集群数据不足，首阶段就可能 Pending；这些修改由 defer 写 status。外层识别等待并返回定时的 nil error。假定经过后继观察条件有了合法的集群项，下一次首阶段迈到 True，推进写 WaitingCreateVrs 的 Progressing 条件。该阶段构建 items，通过 Syncer 写可能多个目标对象，再回读；某对象一时 NotFound 是等待，不先宣告下游已经成功。条件、结果与下一次 requeue 的关系需一起看，而没有把同一个 Reconcile 全自动跑完所有阶段。

若检查中发现已经构建的对象不存在，VRS阶段会是等待；若回读报非 NotFound 错误，则是失败。这和查看对象已经存在不同，不能据此认定远程业务服务已经完成启动。试图用对象的创建数替代条件状态，会漏掉这些分支，也看不到上层是否只是暂时未确认完成。

假设随后检查/构建路径得到普通失败，当前项成为 False 并返回 err。rollback 把进度值移回该下标，把先前真实但已不可依赖的后项 True 降为 Progressing；更新 Status 可能会失败并与业务/观察错一起返回。此时上层是否固定间隔再请求取决于 on_error。即使已经 apply 的对象仍在、或读取 transient 尚未取得结果，这次更新可能失败，它和原始错误可合并返回。下层可能还有对象留在此前版本，所以下一次进入时仍须按当前规格和回读结果构建、恢复检查。遇到已经在旧条件中仍为Progressing的阶段，须重新观测、可能重试构建同步，再依据 Ready 判断，不把“patch成功”自动当整组就绪。

若还要核对完成是否意味着节点容量已经调够，应在实际部署对象的观测中继续查找，若还需确认节点的容量、调度资格与应用健康，也应在下层对象和实际请求的观测中核对，而不是仅凭本页的进度数值。

## 关键取舍

- **用多条 Conditions 记录阶段，而不只用数值进度条。** 方便说明哪个阶段卡住、是外部未提供资料还是读写错误。代价是要保持和核对若干状态与消息，不能把 Progress.Completed 简单当成功条数或已部署节点数；用户的读法应与该字段的语义对齐。
- **把未知状态中的等待区别于真错误。** Progressing/Pending 保留 Unknown，而非急迫重写 False；外层等待默认与错误处理不同。这提供合理的等待节奏；若观察不能持续，它也不能凭退避成为确定性恢复。成功定时刷新可以重验失效条件，避免一终态永久乐观。
- **只同步本次 target，回退不把集群撤销混进普通失败。** 对象同步通过单独能力，保留上次已经做的动作，再从状态与规格继续。这允许原地修复和重入，不等于以事务保存全部删除/更新历史。会延迟清理的对象与条文仍由下层所有权、管理规则决定。
- **空集合可能意味着匹配不到，而并非用户想删除全部。** 若筛选后无可匹配对象，删除现有部署的后果可能很严重，因此控制器拒绝对空列表调用同步；正常的显式缩容仍由资源管理路径处理。这一保护的区别在于完整性尚未确认。

## 边界与常见误解

- **“条件为 True 或者 Completed，就永远是集群健康、向量召回达标的证明”不成立。** 条件在观测阶段更新。可成功读回的对象和下一轮的另一情形还可能冲突，Spec变动或子资源被删除造成老条件不再是当前依据。即便部署存在，索引统计质量、副本语义、数据持久性不是这个状态字符串的全量验证。
- **“三个命名阶段每次都会按一样顺序逐项 build，一旦 Completed就无工作”不成立。** 首轮只给首阶段 seeding；后续执行受 conditions 顺序和真实检查决定。终态被跳过，但先前完成阶段在一些变化后会重新检查。处理错误只 rollback 后续 True，不会凭新状态自动反向清单。
- **“rollback 把集群资源还原到出错前的版本”不成立。** 它修改阶段进度和 condition，不调用已同步对象的逆操作，不改原 spec，也没有资源全局事务。它保护的是用户读到的成功结论不早于失败阶段，写入是否已经发生需要看集群与业务状态。
- **“失败、等待与正常完成的回合使用同一种重试方法”不成立。** Unknown 的等待会按 success 或三秒；普通失败配置 on_error 时返回固定、nil error；没配才返回原 err。成功后的固定重排也可能有明确时间值；这些返回值含义应在各自分支读，不把时间大小当业务成败。
- **“所有 requeue 都是立即执行或由本控制器负责创建缺失对象”不成立。** NotFound是一个独立返回值，配置 not_found 只表示再次排队而非已创建；Return的时间界线由运行时/队列并结合取消与其他事件观察。一轮变更过对象，下一轮可再次请求，不是同一时刻无限循环。
- **“Syncer.Sync 成功即vrsReady成功，vrsReady没读到对象一定是false”不成立。** Syncer的创建更新与回读是分开的，回读NotFound可以是Progressing等待，其它读取错误可能是 Failed。已经改变的对象不因 check 失败被 rollBack 撤回，若返回失败应按结果和再次处理继续看。
- **“合并所有目标对象就是一个事务、列表无匹配可以直接按空集合清理”不成立。** build返回空在VRS phase被拒绝，Sync托管操作也不是事务内能撤掉之前所有写入。想拆除部署需要明确的删除或期望缩减等管理方式；不能用状态回滚代替 Kubernetes 的真实资源生命周期。
- **“CR里的 Resources 可直接说明所有节点配额、调度和网络已成立，状态中的步数是个等价承诺”不成立。** 结构含资源名和数量、NodePool、角色等输入，通用可解析也不表示容量一定够。来源结构、规则回退、builder 和实际平台条件逐层决定可部署性，本页不把示意图当集群性能或请求时延的模型。

## 源码落点

| 路径与符号 | 关联 |
| --- | --- |
| `pkg/operator/vald/service/reconciler.go` 的 `reconcileValdOperatorRelease`、`phases`、`checkClusters`、`vrsReady` | 条件遍历、三个阶段的构建/检查及回读 |
| 同文件 `Reconcile`、`reconcilePhase`、`syncPhase`、`rollback`、`advance` | 返回策略、失败与等待分类、状态回退 |
| `pkg/operator/vald/service/phase.go` 的 `result`、`phase`、`phases.index` | 条件结果、终端判断和阶段序号 |
| `internal/k8s/vald/operator/api/v1/valdoperatorrelease_types.go` 的 `ValdOperatorReleaseSpec`、`ValdOperatorReleaseStatus` | CR Spec、状态和阶段储存 |
| `pkg/operator/vald/service/rules.go` 的 `resolveAgentNodePool`、`agentPvSize` | agent节点池回退、存储容量规则 |
| `pkg/operator/vald/config/config.go` 的 `Config`、`Load` | 回排和基础设施规则实际配置来源 |
| `pkg/operator/vald/service/reconciler_test.go` 的 `TestReconciler_Reconcile_RequeueRules`、`TestReconciler_FailedPhaseRollsBackLaterConditions` | 等待/失败模型的返回与后项降级例 |

## 参考

- [OperatorRelease 的阶段控制器实现](https://github.com/vdaas/vald/blob/master/pkg/operator/vald/service/reconciler.go)
- [阶段名和 Condition 结果](https://github.com/vdaas/vald/blob/master/pkg/operator/vald/service/phase.go)
- [ValdOperatorRelease 的 Spec 与 Status](https://github.com/vdaas/vald/blob/master/internal/k8s/vald/operator/api/v1/valdoperatorrelease_types.go)
- [Operator设置到运行配置](https://github.com/vdaas/vald/blob/master/pkg/operator/vald/config/config.go)

## 与主核 / AI 的关系

把向量服务交给控制器时，部署完成和业务可用须分开：有没有想要的推理或索引服务、它能否访问数据、当下回答是否可靠各有证据。这里的 Conditions 与 Progress 是衔接和观测的推进界面，不承担模型质量记录，也不代替各区数据落盘。可迁移的是等待和失败的分层、条件审察与重入、资源变更与报告变更有自己的时序。为 AI 任务编排试验或批处理平台时也要像此控制器一样区分暂时找不到运行对象和真正错误，且不要把状态中写着回滚误作已恢复外部资源。
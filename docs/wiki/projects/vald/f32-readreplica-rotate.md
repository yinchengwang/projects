---
project: vald
feature: readreplica-rotate
title: readreplica 轮转：从快照派生新 PVC，重写 Deployment，再清理旧卷
page_type: feature
schema_version: 2
refs:
  - path: pkg/index/job/readreplica/rotate/service/rotator.go
    symbols: [rotator, subProcess, New, Start, rotate, rollbackContext, createSnapshot, createPVC, deleteOld, updateDeployment, mountedClaimName, getNewBaseName, withReplicaID, parseReplicaID]
  - path: pkg/index/job/readreplica/rotate/service/options.go
    symbols: [WithNamespace, WithVolumeName, WithReadReplicaLabelKey, defaultOpts]
  - path: pkg/index/job/readreplica/rotate/usecase/rotate.go
    symbols: [run, New, Start, SIGTERM]
  - path: pkg/index/job/readreplica/rotate/config/config.go
    symbols: [Data, ReadReplicaRotate]
  - path: internal/config/readreplica_rotate.go
    symbols: [ReadReplicaRotate]
  - path: internal/k8s/resource/client.go
    symbols: [Create, Update, DeleteAndWait, defaultWaitTimeout]
  - path: internal/k8s/vald/annotations.go
    symbols: [TimeFormat, LastTimeSnapshotTimestampAnnotationsKey]
---

# readreplica 轮转：从快照派生新 PVC，重写 Deployment，再清理旧卷

## 先讲个场景

只读副本要拿到一份新的索引，但它的 Deployment 一直挂着一个 PVC。直接把文件复制进去会碰到读写等待，直接把旧卷删掉又可能让 Pod 无法启动。32 号作业选择换卷：读取一次快照，从快照建立新的声明，把 `volumeName` 对应的模板挂载改指向新声明，最后删除不再挂载的旧资源。四个动作之间每一步都会新建 Kubernetes 对象，下一步却可能失败；失败后不该让刚建的快照和声明留在集群里。尤其是同一个 Job 正在轮转多个副本，另一份副本失败会取消共享上下文，正需要清理的那份不能因此提前放弃。业务运维可以把这个过程想成给固定的挂载位置换一套卷对象，而不是把整套集群一起重新部署。仍然需要分清切换是否真的提交成功、旧卷是否真的被删掉，以及共享的失败有没有结束作业。下面追踪的对象是快照、声明和 Deployment 本身，不是卷里的向量。

## 一句话职责

`rotator` 按副本标识选出 Deployment 与带相同标签的快照、PVC，由 `subProcess.rotate` 串行完成建快照、建 PVC、改挂卷及清理旧对象；创建失败时反向删除本次新建的资源，并用独立的超时上下文保护撤销动作。

## 机制是什么

### 从对象名找到待替换卷

默认标签键是 `vald-readreplica-id`，卷名是 `vald-agent-ngt-readreplica-pvc`；命名空间、标签键、卷名和副本标识来自配置与功能选项。`New` 初始化三个资源客户端，并为每个标识构造子过程。`parseReplicaID` 分出两种输入：普通标识按逗号切分；`rotate-all` 则先列出带该标签键的 Deployment，按出现的标签值构造子过程，图纸中没有副本时报错。因此，这里没有逐个先把磁盘文件复制一遍的循环，也没有改变只读副本的读取权限。

### 先建新对象，再执行切换

`createSnapshot` 列出并取第一项旧快照，深拷贝它作为保留的旧引用，再以旧名称的时间部分为基础拼出新名字。新快照保持原标签与 Spec，并把加载的 Deployment 写入属主引用。`createPVC` 同样返回新旧两个声明；它尽可能从 Deployment 模板里找到实际挂载的声明，从候选列表中找同名且没有删除时间戳的那只，找不到才保留列表第一项。新的 `DataSource.Name` 指向本次快照，其余访问方式、资源、存储类等从选中的模板复制过来。它没有等 PVC 变成可挂载状态，随后即更新 Deployment。

### 切换可回写，成功后才删旧

`updateDeployment` 在模板加典型的重启注解，在 Deployment 自身记录快照时间，把匹配卷名的 PVC 引用改成新声明。找不到可改写的卷会直接报错，避免改了其他东西还把实际挂载的旧卷删掉。更新调用成功以后才到 `deleteOld`，先删旧快照，再删旧 PVC，两路错误合并。它不等所有 Pod 完成重新调度才动手删卷，这就是这套流程的资源顺序。

<figure class="wiki-viz" data-viz="vald-rotatev2-steps" data-kind="step-machine" data-title="轮转四步：建快照、派生 PVC、重写挂载、清旧资源，以及各步的清理分支"></figure>

## 数据结构长什么样

`rotator` 保存三个 `*resource.Client`，分别针对 `VolumeSnapshot`、`PersistentVolumeClaim` 和 `Deployment`；同时保存 namespace、volumeName、readReplicaLabelKey 与子过程切片。`subProcess` 复用客户端，携带 selector、replicaID、listOpts。构造给子过程的列表选项同时限定命名空间及标签值，所以它既用来查对象，也传给删除等待。子过程没有为并发准备独立的锁，但是启动时在各自的错误组分支里并发执行。

快照与 PVC 的新对象都附有 `OwnerReferences`，每一项的 `APIVersion` 是 `apps/v1`、`Kind` 是 `Deployment`，用本次读取到的名称和 UID 填写，且 `Controller` 为真。它们不是对旧快照的引用，也不是指向对端的属主链；两者共同选同一个 Deployment 当属主。PVC 的 `DataSource` 才是引用新快照的位置。这两类引用方向不同：属主引用负责 Kubernetes 清理整个 Deployment 时连带回收，DataSource 负责声明所绑定的卷来源。一次删除仍要遵守集群用的垃圾回收与卷保护规则，不能保证解除挂载与清理发生在同一个瞬时。

保留的 `oldSnap`、`oldPvc` 是 `DeepCopy`。新建对象的名称是 `getNewBaseName` 加副本标识得到的词干，再拼 Unix 秒；标识由 `withReplicaID` 补在末尾。名称使用原对象克隆的标签，但没有直接克隆旧对象的完整属主或卷规格来覆盖上面专门填写的字段。这里展示的是对象的引用关系，不要求把整个索引字节放进一个 Kubernetes 清单。沿着从对象到控制器的关联可以看出：模板卷里放的是 PVC 名称，PVC 的来源块里放的是快照名称，它们都不是一个向量主键，也不与这里的副本标签一一对应。对象标签决定这次轮转如何找到家族，具体的名称和 UID 决定引用指向哪一台资源；只有当前 Deployment 模板里那个 `volumeName` 对应的挂载，才能在更新时换成新的声明。若用同一个卷名维护两套对象，部署侧真正读取的是模板中的卷定义。删除时要先有资源可以写回，再让它失去挂载，而不是只关闭某处标签。

检查新快照和新 PVC 的标签时，会看到它们仍保留所选旧对象的标签，于是它们也会进入该副本标签对应的列表。区分这两代的不是标签值，而是带副本标识前缀、加秒数的对象名称。代码传给清理的也是保存的旧对象名，显式删除不是把标签命中的全部对象都删除。源码不把同一副本的多个候选变成一张有序账本：如果候选里有尚未清完的旧对象，简单以第一项代表旧对象就可能选错。PVC 优先匹配当前模板的引用并用删除时间戳排掉正在退出的对象；快照没有对应的模板指针，所以快照的选择规则与 PVC 并不对称。这也是为什么不能从界面显示的一代标签推断哪份卷一定是本次被替换的卷。

<figure class="wiki-viz" data-viz="vald-rotatev2-owners" data-kind="struct-layout" data-title="新快照与新 PVC 的属主引用，与 PVC DataSource 的来源引用"></figure>

## 怎么实现的

### 选择对象与保留替换依据

`getDeployment` 用子过程的列表选项读取，空列表返回没有匹配标签的 Deployment 错误。随后创建快照，创建器对同样条件下的快照列表取第一个元素。它不验证这个旧快照确实就是 Deployment 当前挂载的来源，因此“拿到第一个带标签快照”和“找到实际挂载 PVC”是两条各自成立的规则。没有快照、没有 PVC、名称无法还原出有效词干或创建 API 报错，都会停在切换之前。关闭步骤没有新建声明或改动 Deployment，不需要按后面的撤销链去删它们；保留的旧资源也不会被当作新建资源来删。

这条边界影响对象命名的理解。`getNewBaseName` 假设旧名已经带时间戳；最后一个以连字符切出的片段长度为一时，它当作初次轮转而未去掉任何后缀。多字符的标识会撞上这个假设，所以 `withReplicaID` 再检查词干是否带有 `-副本标识-`，缺少时补回。十号或更大的副本可能在初次转动时被误当作带时间戳名，这正是该补丁处理的情况。它没有穷举集群中其他同形名称可以造成的冲突，只围绕这里约定的副本编号修补。

### 快照创建与声明派生各自有失败点

`createSnapshot` 先列表，再构造新对象；列表返回的是列表中的对象指针，旧快照通过 `DeepCopy` 与它分开。创建调用一旦返回错误，它就返回失败，后面没有可删的“本次成功新建声明”。它复制旧快照 `Spec`，但没有等到快照进入成功就绪状态；若后面启动新 Pod 的控制器端仍受快照内容可用性的约束，这段作业并不代它等待。调用没有用已试猜的创建结果判断成功，而是依据实际返回。

`createPVC` 在读取旧声明之后以新建对象的名称拼 Unix 秒。模板中 `DataSource` 的 Kind、APIGroup 从旧对象复制，只有 Name 换成本次快照；若旧模板根本没有这个字段，读取 `cur.Spec.DataSource.Kind` 的代码不会恢复一份默认引用。它复制访问方式、资源及存储类，却没有照搬所有可能存在的声明规格字段。理解这里的“从快照派生”应限于代码构造出的这个对象，不要把仓库中的整套存储驱动承诺成这里已经逐字原样保留。PVC 建好后，就是下一步改写 Deployment 的实参来源。

创建 PVC 失败时，新快照已经成功建立。`rotate` 在子上下文上准备删除，失败的返回值先保留，删快照失败用 `errors.Join` 合入。若清理本身已被调用方取消，失败的原始错误仍然没丢。清理成功也不意味着轮转成功：这个分支仍把建声明失败返回给上层。清理若没有成功，也不能把对象描述成已被删净；后续排查应同时看原始错误与删除等待结果。

### 改写 Deployment 是最后一道提交门

`updateDeployment` 参数里的 `newPVC` 是字符串名，`snapshotTime` 来自新快照的 `CreationTimestamp.Time`。发生切换时，模板里的 `restartedAt` 使用 UTC 的 RFC3339，不包含这里的纳秒时间格式；Deployment 元数据则存快照时间。卷循环在本地改写读取出的 Deployment 对象，找到所需卷名且带 PVC 来源才把 `ClaimName` 换掉。找不到卷时还没有向 API 发起更新，但前面的快照和 PVC 已经建好，所以仍要执行同一套删除。

改写完成后立即调用 `deployments.Update`。这个调用返回成功后，`rotate` 转到删旧，并不等待新的 Pod 或声明就绪。它也没有为每个新对象另写一遍全量状态回读：作业所依赖的是新建调用、更新调用以及删除等待的返回。更新失败时，先用独立删除上下文删新 PVC，再删新快照；两个错误都合并入原错误。这里撤销的“两者”是两个新资源，不是删除刚读取出的 Deployment；旧挂载没有被这次失败的更新换成新卷。

<figure class="wiki-viz" data-viz="vald-rotatev2-context" data-kind="flow-chart" data-title="共享子上下文取消后，谁还能完成撤销？谁还能完成撤销？"></figure>

### 让撤销不跟随兄弟失败

`Start` 用错误组运行每个子过程；子过程使用共享的 `ectx`。错误组会在这条上下文上传播取消：如果副本甲失败，副本乙正在运行的新建、列表或更新调用也可能结束。若乙已经留下新资源，需要反向删除，删除的上下文却还附在已取消的 `ectx` 上，就可能还没发出实际删除请求就立即返回取消错误。`rollbackContext` 调用 `context.WithoutCancel` 再设置五分钟超时，取消解绑但 value 保留，让观察追踪等上下文携带信息还能传过去。

取消“继承自谁”与超时“有限多久”不是同一个约束。释放父取消让清理不再由错误的旁观者提前决定结束，并不意味着可以无限等：`rollbackTimeout` 明确设成 `5 * time.Minute`，与资源客户端的默认等待预算对齐。`DeleteAndWait` 使用传入上下文建立 watch，再发出删除，等待匹配该对象名称的删除事件；所以传一个已取消上下文可以看出问题会发生在哪里。`WithoutCancel` 帮这里的撤销避开同组的取消传播，不代表其他 APIServer 调用不再受网络、鉴权、连接关闭等异常影响，也不让反向清理在超时后自动重试。

`deleteOld` 也经过同样派生。成功更新后的旧对象同样需要删除，但若关闭流程被兄弟的错误取消，先删旧快照可能先返回取消，这时仍继续尝试删除旧 PVC，再把错误合并返回。两处清理都把两个对象各自的结果汇在一起。跑在错误组里的单个子过程不能假定成功路径只有它一个，不能把独立上下文误读成建立一个没有共享取消的新集群，更不会取消兄弟过程。正因如此，“结束得报错”和“没有留下自己新建的对象”是两条分别观察的结论，后者还需删除操作实际成功。

### 名称、卷与清理事件的一致性

`getNewBaseName`、`withReplicaID` 仅处理名称字符串；生成对象时同时保留旧标签，把新 PVC 的来源指向新快照的名字。`mountedClaimName` 按配置的 `volumeName` 查 Deployment 模板卷，只有 `PersistentVolumeClaim` 非空才提取引用。它在同名且没有删除截止时间的对象上收窄选择的依据是实际挂载主体，不是简单取列表里第一个。另有删除时间戳的旧资源即使还在，也不能因自己的标签相同被误认为当前替换对象。因为列表筛选与这些额外条件不同，理解目录时要把“有哪些带标签对象”和“哪个对象是此轮旧卷”区分开。

删除通过对象名称过滤事件。通用资源客户端的 watch 仅按列表选项筛选，同标签会看到其他同名类事件，因此 `DeleteAndWait` 只确认被请求的那个对象。对旧快照和旧 PVC 分别走这条路径，避免另一个新对象的消失把旧对象的等待提前结束。将这一步看作具体对象的清理确认比泛泛称为“清掉这个副本”准确。若删除后没有在预算内收到对应事件，返回错误也不取消已发出的删除意图；再次执行得到的结果还受标签下现有状态影响。

### 在整份作业中的边界

用例在启动时创建轮转器，把运行挂进错误组，并在该分支结束后向自身发送 `SIGTERM`，不是由这段服务代码逐个起停 agent。三个客户端资源共享，子过程列表和功能选项在启动前确定；这里未设一个轮转并发上限，所有子过程由同一个错误组启动。它不调度通用索引管理器下一次建图或存盘，也不创建 Pod 来代替 Deployment 控制器完成推出。理解四步流程和清理顺序后，再把这些对象与读写路径相连，才不会把一次声明 surrogate 当成存储数据版本的全局保证。

<figure class="wiki-viz" data-viz="vald-rotatev2-lifecycle" data-kind="arch-layers" data-title="从配置选副本，到对象编排和清理；这是一次快照切换作业"></figure>

## 一次操作里数据怎么变

以下时间线对应数据在 Kubernetes 对象中的变化，不是向量的原地更新。开始时，`vald-agent-ngt-readreplica-pvc` 挂在 Deployment 的模板卷上；集群中有一个带标签的快照。读出的 Deployment、快照和 PVC 是输入对象，成功后，新快照出现，接着一个新的声明以它作为来源出现。此时 Deployment 的挂载引用仍指向旧卷，两套对象并存，才进入更新步骤。更新成功后模板卷换指，旧声明仍可被读取，直到清理请求完成。旧快照先删，旧声明随后删；最后可观察到的引用是 Deployment 指向新卷，不再由这份代码保留指向旧卷。

假设在更新 Deployment 时收到拒绝。读出的挂载仍表明这把轮转是“旧到新”，但成功的快照和 PVC 尚无成功的卷切换指向它们。错误路径为两者分别发删除，所以新对象的新增被尝试撤销，而 Deployment 没被改成会挂新 PVC 的状态。如果删 PVC 或删快照失败，哪怕一个已被成功删除，结果都不等于“全部回滚成功”；返回值会保留这些失败的组合。若在创建 PVC 时已经失败，新快照是唯一需要反向删除的本次产物。

再假设 Deployment 更新已经成功，接下来作业的上下文因并行副本的错误而被取消。内存里和集群里的切换已完成；不能让取消截断旧快照和旧声明的清理尝试。独立取消预算让 `deleteOld` 可以继续等到对应删除事件；若其中一项超时或失败，另一项仍被尝试。最后作业可能报告失败，但状态已不再是失败更新分支下“Deployment 还挂旧卷”的样子。作业退出与否，不能替代核实此刻 Deployment 指向哪个声明。还要看新对象是否已经进入可挂载状态；这里返回的是更新调用结果，接管这个 Deployment 的控制器随后才按模板推进，旧卷的删除确认并不等同于所有旧 Pod 已退出运行。排查时要分别观察挂载引用、声明和快照的删除，再决定是否需要重试，而不能只凭退出码选择一个结论。

## 关键取舍

**整卷替换而不在原卷里慢慢改。** 从快照得到新声明，再利用 Deployment 更新让其重挂卷，把旧对象推出观察到的挂载引用。资源来回增删要依赖集群的状态与回收策略；作业不保证重新挂载完成再退出，也不让旧卷在更新返回之前就消失。

**清理优先于封包清理失败。** 新建失败时，保留最初错误并将撤销的每个错误加入，切换后则不受兄弟取消妨碍。取消隔离加有限超时比单纯保留父上下文更适合反向清理，但清理本身依然可能失败。

**名称补丁和对象选择都只按实际规则工作。** 副本标识前缀处理的是它读到的命名、标签和实际模板卷；它不是通用的跨副本事务或无限期唯一名字服务。

## 边界与常见误解

- 轮转不是复制字节到同一个卷。这里实际执行的是 Kubernetes 对象的创建、模板改写、属主引用与删除；只读约束不等于写入路径上的实时数据刷新。
- 建 PVC 失败只删本次新快照；更新失败才清理本次新 PVC 和新快照。撤销不会删 Deployment，也不保证两个删除都成功。成功后 `deleteOld` 的顺序是旧快照再旧 PVC，两个调用都会被尝试。
- 属主引用指向 Deployment 的 UID 是垃圾回收的候选依据，不是快照与声明两对象互指。具体如何回收由集群控制器决定，不能把删 Deployment 理解成此函数主动删每个资源。
- `context.WithoutCancel` 不会让撤销必然成功；它剥离取消传播、保留值，另有五分钟期限，并仍会返回已出现或超时的错误。资源等待按 `DeleteAndWait` 使用删除事件确认。
- `getDeployment`、旧快照及若干列表都取第一项。新 PVC 在可找到实际挂载项时优先该项，但不保证在旧快照列表里也挑到实际挂载源；代码不能推导出“任何副本都能无等待滚动”。
- 失败时取消的传播只解决清理请求的取消来源，并不抹除创建错误和另一个删除错误。旧卷删除失败还会留下可见对象，它可能再次被标签列表读入；失败后的作业也不能用来证明整个集群已经回到同一代数。版本变化以资源切换和清理结果为准，不是以该次调用送了几个请求为准。

<figure class="wiki-viz" data-viz="vald-rotatev2-state" data-kind="state-diff" data-title="正常成功、更新失败回滚、成功更新后清旧时的对象表"></figure>

## 源码落点

| 位置 | 符号 |
|---|---|
| `pkg/index/job/readreplica/rotate/service/rotator.go` 34–42、113–137 | 超时常量、`Start` 与并发子过程 |
| 同文件 154–219 | `rotate` 四步、失败清理、`deleteOld` 与 `rollbackContext` |
| 同文件 221–327 | `createSnapshot`、`createPVC` 与属主引用 |
| 同文件 331–450 | 模板卷查找、`updateDeployment`、名称修补与副本选择 |
| `pkg/index/job/readreplica/rotate/service/options.go` 19–43 | 默认配置及功能选项 |
| `internal/k8s/resource/client.go` 127–143、211–254 | 创建、更新及按名称等待删除 |

## 参考

- [Vald 仓库](https://github.com/vdaas/vald)
- [Vald 文档](https://vald.vdaas.org/docs/)
- [Go context: WithoutCancel](https://pkg.go.dev/context#WithoutCancel)
- [Kubernetes owner references 与垃圾回收](https://kubernetes.io/docs/concepts/overview/working-with-objects/owners-dependents/)
- [Kubernetes VolumeSnapshot](https://kubernetes.io/docs/concepts/storage/volume-snapshots/)
- 同项目的[Indexer 周期](<f20-indexer-tickers.md>)与[exportation 导出作业](<f31-exportation-stream-dedup.md>)。

## 与主核 / AI 的关系

主核处理在线副本和扩容时，可以把“生成新副本”与“移除旧副本”拆为两个可观察状态，避免把一次资源改名误当成事务提交。AI 检索服务若靠快照刷新离线资料，也需区分快照还在生成、新的卷已声明和流量已经切过去的情况。本例的教训是回滚与清理要有自己的期限并分别报告，对外仍要依据实际挂载和试点结果说明切换完成；知识版本号或快照生成成功不是在线服务已查询新内容的证明。

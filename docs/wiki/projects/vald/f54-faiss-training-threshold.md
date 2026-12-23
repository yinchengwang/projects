---
project: vald
feature: faiss-training-threshold
title: Faiss 训练门槛：缓冲攒够样本才训练，训练完才把同批向量加入索引
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/core/faiss/service/faiss.go
    symbols: [minPointsPerCentroid, CreateIndex, removeBuffered, resetTrainState, waitLoad, Train, GetTrainSize]
  - path: pkg/agent/core/faiss/service/faiss_test.go
    symbols: [Test_faiss_trainState_concurrentReaders, Test_faiss_waitLoad, Test_faiss_resetTrainState, blockingTrainCore, stubCore]
  - path: internal/core/algorithm/faiss/faiss.go
    symbols: [Train, Add, faiss]
  - path: internal/core/algorithm/faiss/Capi.cpp
    symbols: [faiss_train_ivfpq, faiss_add_ivfpq, faiss_add_binaryivf]
  - path: pkg/agent/internal/vqueue/queue.go
    symbols: [PushInsert, RangePopInsert, RangePopDelete, IVQLen, DVQLen]
  - path: pkg/agent/core/faiss/service/option.go
    symbols: [WithAutoIndexDurationLimit, WithAutoIndexLength, WithAutoIndexCheckDuration]
  - path: internal/config/faiss.go
    symbols: [Faiss]
---
# Faiss 训练门槛：缓冲攒够样本才训练，训练完才把同批向量加入索引

## 先讲个场景

一看到“39”，就以为线上要攒 39 条才训练。把 nlist=100、m=8 放进本页的公式，实际要 9984 条才跨过初次训练门槛。本地用极小的 nlist 与 m 来验证代码，几十条也可能成功；生产保持同一套逻辑，只变了配置门限与样本量，在线表现便不同。阅读时请先分清配置值、门槛计算与真正存进缓冲的条目数，它们不是同一个常量，也不能只凭一次超时断言训练次数。

另一个易误判点是把 `isTrained` 当作“上一轮刚训过”。恢复已有索引时它也可为真，下一次低量写入会直接加入核心，不经过新训练。支撑这两个例子的就是下面三件事：有效条目数是否够、过去是否已有训练状态、本次是否成功加入。理解门槛后，再看写入为何能提前返回。写盘仍可能等下一次保存周期，两者不要用一个成功通知代替。

## 一句话职责

Faiss 服务由 `CreateIndex` 把已提交的写入放入本地缓冲，以 `max(nlist, 2^m)` 乘以 `minPointsPerCentroid` 判断是否首次调用核心训练；同一轮在训练成功后才有资格把缓冲里的向量通过 `Add` 加索。门槛决定尝试的时点，不决定训练一定成功，也不是每批写入都要重新训练。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-faiss-train-gates" data-kind="flow-chart" data-title="缓冲非空、样本够门槛、已有训练状态三条分叉"></figure>

**写入先到别处。** 服务 `Insert` 核验 UUID 与存在性后，经 `PushInsert` 进入队列。它不直接调用 `core.Add`。`CreateIndex` 从队列消费时再把有效向量追加进 `addVecs`，把标签追加进 `addIds`，并同步 `kvs` 与编号计数。热路径之所以能返回，不是 C 训练被优化掉，而是“接收写入”和“构建索引”由不同入口承担。队列中的未提交项与缓冲里的待加项属于两个位置。

**门槛来自两个显式参数。** 服务创建时从配置保存 `nlist` 与 `m`，源文件将 `minPointsPerCentroid` 定为 39，旁边的注释援引 Faiss 聚类 FAQ 与 `Clustering.cpp`。建索引插入阶段结束，先算 `max(nlist, 2^m)`，再比较缓冲中的 `len(addVecs)/dim` 与 `max*39`。没有另开一个数值阈值配置覆盖这里，也不读取当前的倒排桶数再决定。默认核心选项中 `nlist=100, m=8` 时，`2^8` 大于 100，因此阈值是 256×39，即 9984 条。

**训练与应用不是同一动作。** 首次达门槛才调用 `f.core.Train(len(addVecs)/dim, addVecs)`。返回成功后才把 `isTrained` 置真，记录这轮训练的向量数。随后才是 `f.core.Add(...)`。对已有训练状态的索引，即使缓冲小于 39 或多条，也可以直接满足后半条件；对任何叠加训练的误解，都应该先区分它是否已有成功结果或从磁盘恢复的有效索引。这里不是说每次低门槛都自动训练，也不是说越过首次训练之后无界地累积训练样本。

<figure class="wiki-viz" data-viz="vald-faiss-train-curve" data-kind="curve-plot" data-title="示例参数下的台阶：门槛是离散步数不是线性比例"></figure>

<figure class="wiki-viz" data-viz="vald-faiss-train-state" data-kind="step-machine" data-title="训练状态、失败回退与加索后缓冲清理"></figure>

三个条件对应三种可见行为：缓冲非空但再次门槛未达则等待，门限达标且没有训练成功则尝试训练，具备训练状态则该次不必重新训练。不能把门槛常量描述为每次队列触发都必须成功的条件。

## 数据结构长什么样

| 结构或字段 | 保存什么 | 与门槛的关系 |
| --- | --- | --- |
| `addVecs []float32` 与 `addIds []int64` | 本轮从插入队列取出、准备训加的数据 | 缓冲中向量数用 float 长度除以 `dim`，不是用 `len(addIds)` 猜 |
| `addLen atomic.Int64` | 用原子操作镜像待加缓冲条数 | 锁外初筛可读它；实际每帧仍按 `len(addVecs)` 比较，不能当成训练完成标志 |
| `isTrained atomic.Bool` | 服务层“此索引已有可加索基础”的状态 | 够阈值阻止重复 Train；成功 Add 后才清缓冲 |
| `trainSize atomic.Int64` | 最近成功训练时的样本数 | `GetTrainSize` 可边训练边读，初始可为 0；它是本轮样本量，不是门槛 |
| `nlist int`、`m int` | 从配置保存的每桶数与子量化器数 | 服务计算 max 的输入，不把配置里的 `M` 同图算法的邻居数混为一谈 |
| `dim int` | 每条向量的 float 数 | 将原始向量池折成训练/加索条目数，也决定阈值计数单位 |
| `cimu sync.Mutex` | 串行 `CreateIndex` 与相关缓冲访问的锁 | 防止阈值判定、训练状态和清理被另一轮建索引同步插入 |
| `nocie atomic.Uint64`、`icnt uint64` | 已完成索引轮次与已分配编号计数 | 便于看状态推进；并不说每次调用都会 Train 或产生新索引 |

缓冲区 [60,64] 的范围里发生了什么？结构里同时有 `lim` 与 `alen`。前者由 `WithAutoIndexDurationLimit` 写入，后者由 `WithAutoIndexLength` 写入，分别进入强制定时 CreateAndSave 与检查周期里按队列长度触发的分支；它们不是首次训练门槛。另一个误读由源码中的 `len(addVecs)/f.dim` 引起。分母是服务保存的 `dim`，不是缓冲切片内每个值都可独立作一个样本；添入 C 之前，NaN/Inf 在这条路线上被拒绝，所以缺标签或长度失配不会靠训练帮它补齐。作为读视角，`Train` 收到的是连续 float 切片与条数，`Add` 还要接收一一对应的标签；训练并不会给尚未接收的查询分配编号。有一处边界需要单独澄清。队列长度 `vq.IVQLen()` 可以触发“去跑一次 CreateIndex”，但真正 Train 计的是从队列搬到 `addVecs` 的缓冲向量条数。前一个数包括本轮即将处理的写入以及上次退出的未提交项；它到过 `alen` 不等于自动训练门槛已到，持续删除或取消时更不等于这些条目都会变成样本。门槛常量只决定 Train 分支的启用时刻，不是样本最终能搜到的上限或质量下界。

## 怎么实现的

### 先消费队列，再判断要不要训练

下面七个小节分别给出入口、阈值快照、失败位置、加入清理、恢复、调度与并发读的源码依据，它们共同构成一次训练门槛机制。

`CreateIndex` 先观察 `vq.IVQLen() + vq.DVQLen() + addLen`，以及 `ctx.Err()`；若有未提交内容，等待已有 indexing/saving 状态，再持 `cimu` 重新统计。此路径只将删除相作为第一段，按时间上限遍历待处理的删除；删除命中映射后，如对象在缓冲中，`removeBuffered` 返回真就摘出缓冲，不再调底层 `Remove`。因此训练样本不是只有“上轮没训完的数量”，还要排除本轮删除真正命中的标签，并在插入阶段剔除陈旧插入与非有限值。

对读到的新插入向量，队列回调在 newest-wins 规则下判时间戳、拒绝 NaN/Inf，通过才把 float 追加到 `addVecs`，分配 `f.icnt` 的标签进 `addIds`，登记 `kvs` 并递增编号。若 UUID 原来指向一个未擦除的旧对象，服务还会尝试从缓冲摘旧标签或从底层移除，使同一次切换不留下被替换的缓冲条目。每条向量都在进入训练判断前已经完成这段转换，不是直接把队列的底层容器手交给 C。

### 插入尾部的阈值快照

遍历结束后，代码读当前缓冲得到实际样本量，计算 max 与门槛。它不把所有到达队列的条目都计入历史训练数，也不跨轮永久累加一个训练池。只有首次或尚未练成的状态才有机会训；当判定为模块门槛已满时，传给 Train 的必须是本次成功的宽批量，标签数组并不随这次训练调用。若成功，把训练状态更新到真，并记录数量。之后才可以进入应用段。中途有失败调用，队列输出与缓冲究竟派生了什么必须看失败点，不能只看外层包不包装 error。

### 训成但还没加索的失败空间

源码中的训练成功赋值在 `Train` 成功之后；之后才读 `isTrained` 决定是否执行 Add。相加时如果 `core.Add` 返回错误，`CreateIndex` 返回而不清 `addVecs`、`addIds` 与 `addLen`。所以代码允许走到的情形是“训练状态已真、缓冲还没被清”，下一次插入阶段后即使不满足训练门槛，仍能尝试应用这批复用向量。已加入 C 的条目能否与第几个 ID 对齐则要视底层失败语义，源码没有为一次部分写入承诺事务回滚，不能断言下次 `Add` 总是安全地重放。

相反，`isTrained.Store(true)` 位于 `Train` 调用成功返回之后；若这里返回错误，不会执行该赋值，因而缓冲保留、下次可重试训练。`Train` 的底层 C 分支会捕获异常并返回失败，但训练是一个原地修改的 C++ 对象；异常返回本身并不提供“对象已恢复训练前状态”的保证。下次重试是保留的重试路径，并不等于已证明任意异常后能保证重新训练成功。对这种失败应同时看上游对象状态与重试结果，而不能把失败时缓冲尚在宣传成完整崩溃恢复设计。

### 向量校验的尾门

`core.Add` 的 Go 桥先校验维数、标签长度、非有限值，然后在写锁内调 C 的加索分支。因此在上游成功和本地清理之间可以看到一次状态窗口：底层已经含这些编号，但 `addLen` 还没有回零；下一轮建索引要等已有状态结束并取得 `cimu`，不是无锁重入同一个清理段。清理后 `addVecs`/`addIds` 为 nil，`removeBuffered` 面对零长缓冲不再命中。这个顺序与单纯“训练完即清”不同，正是重试和成功提交分界所要说明的地方。

### 从已有索引进入门槛分支

`waitLoad` 在成功负载后把 `isTrained` 标为真，磁盘中的索引不需要经缓冲再训练。`initFaiss` 在新建核心的恢复分支调用 `resetTrainState`，把状态和编号计数都重设，避免把旧对象状态强加到新对象上。首个启动找不到可装载索引时，同样会把核心重建为空索引再走训练路径；持久的本地目录为空和正在读取失败并不是同一个结论。相关测试覆盖 waitLoad 成功、失败、超时以及初始化重置，不能把注入的读取逻辑等同于真实启动时的全部文件条件。

### 队列操纵与压力调度

`Start` 在 ticker 触发时查看本次未提交总数，其中 `addLen` 是缓冲的另一个可读面。`alen==0` 或 `dur==0` 时 New 会标设 `dcd`，使 Start 直接不启动该循环；这时自动 ticker 不会替你训练，服务层也没有拿到自动检查。`lim` 定时器会在预定时长到达后触发 `CreateAndSaveIndex`，强制请求走的仍是 CreateIndex 再保存，不会绕过舒适的阈值门槛。检查的时长、长度和总限时都控制“何时来敲门”，样本数与 `isTrained` 才控制“门内是否 Train 以及是否 Add”。

### 并发读看到什么

首训成功前，`GetTrainSize` 与 `SaveIndex` 读的是原子字段；`CreateIndex` 在 `cimu` 下改它们。测试 `Test_faiss_trainState_concurrentReaders` 用一个 Train 会停住的 stub，让并发读和一次被取消的 CreateIndex/SaveIndex 在训练进行中发生。它容许读者观察到旧值 0 或成功后的新值，要求结束后状态为真、记录样本数、缓冲已清空。这把防止 Go 数据竞争的边界展示了，但不把边界的时点变成“每次收到的同一时刻都立即可观测”。

## 一次操作里数据怎么变

本页数据流可以缩小为一个二乘二的可复算例子：假设新索引 `nlist=1,m=1,dim=2`，首次训练门槛是 2×39=78 条。先写 77 条，走 CreateIndex 后，插入队列的条目进入 `addVecs` 与 `addIds`，两数组的长度分别是 154 个 float 与 77 个 int64。此时布尔还是假，77 小于 78，调用还没跨到 Train；`addLen` 镜像 77。再写一条，队列在下一轮被消费后，计数 78，满足阈值。先 Train，成功置真并记录样本数 78，再 Add。返回成功后两块缓冲都变空，`addLen=0`，编号计数已经增加，不能随缓冲一起退回零。

另一种变法是只写 77 并训练一次，但这次 Train 失败。此时缓冲还在、状态假、`trainSize` 未改写，本轮直接返回；下一轮这时新写入与旧缓冲可一起达到门槛再尝试。假如训练成功而 Add 失败，状态为真、缓冲仍存在，下轮只有一条新写入也进入应用分支。清理发生在 Add 成功返回之后，不是函数开头，也不是 Train 一结束。若在门槛将到的这一批里有删除，先前已入缓冲的条目先被摘掉，删除后的数量可能不足；若删除需要底层处理而未命中缓冲，它并不把待加计数反向增加。

索引由成功加载进入这个流程，它一开始就可走应用分支：2 条新写入也能 Add。这里还要注意保存与创建并非同一步：保存有自己的周期与待持久化条件，不改变本轮待加计数；即使缓冲里已经有内容，也不意味着本轮的 Add 已经完成。若本轮没有训练而是恢复了旧索引，再查询也不会改变本地训练的标记。若首次初始化重建了冷核心，则会重置为假、编号从零，必须另等样本。换成查询调用，此时只读取索引的已有可见条目，不消费缓冲、不增加训练状态。这些顺序对应训练的输入、状态更新与提交边界。不要把某次只完成删除的调用当成整个持久化阶段结束；真正完成过的创建会留下对应轮次计数，后续保存再决定是否将当前可持久化状态写进磁盘。

## 关键取舍

- **延迟应用换批量构建。** 写入接口不承诺单条立即出现在 C 索引；训练和 Add 集中在后台。小集群测安全门槛可能需要先准备足够的有效向量及合适参数。
- **固定下界换可预测。** 39 是服务选择器的常数，不是数学上每个向量分布都能训练成功的保证。减少门槛会在某些数据上更早尝试，却增加低样本 Warn 或失败的可能；这里是源码的常数，不声称已经改动了上游默认。
- **只首训一次换后续写入效率。** 训练是聚类的昂贵步骤；成功后小批直接加索，不代表样本演化会自动重训，压缩码精度与代表性仍需另行衡量。
- **成功后才清换可重试。** 加索前不移交责任，代价是失败或并发窗口需要更谨慎分析，收益是正常失败不会丢掉已经送来却未入核心的原始缓冲。

## 边界与常见误解

- **门槛不是强制上限或一次成功声明。** `max` 不是 nlist 与 2^m 相加，而是取二者较大者；算出的数值仅是新索引尝试 Train 的触发下界。有人直接拿图算法的 M 解释 `2^M`，会混淆索引组织参数与图连接数。源码的这个常数抽样自聚类约束，并非对每个分布保证不会出现聚类警告，也不是搜索召回率目标。
- **有训练状态不等于刚训练过本批。** 恢复成功的索引、已成功首训的索引都直接走应用；低于首训门槛也不会被回退。代码没有承诺周期性重训，也没有承诺回滚一次部分 Add。
- **写入成功不等于可搜。** 同步 insert 列队或加索缓冲都可能晚于 ACK；锁定或取消后如有已完成删除，本函数甚至可能只结束删除部分而跳过插入，下一轮再接手。应用判定不是提交隔离，而是根据已检查的回调和状态执行的动作。
- **标量配置不能替代真实数据分布。** `minPointsPerCentroid=39` 与 `nlist/m` 能算出数目，却不会预先告诉你该批是否呈合理聚类结构，或经过码化后的检索是否够准。对训练样本规模、错误和后续命中，要求助于源码行为与受控评估两部分证据。

## 源码落点

| 符号或路径 | 在本文中的位置 |
| --- | --- |
| `pkg/agent/core/faiss/service/faiss.go`：`minPointsPerCentroid`、`CreateIndex` | 39 与 `max(nlist, 2^m)`、训练和加索的顺序 |
| `pkg/agent/core/faiss/service/faiss.go`：`removeBuffered`、`resetTrainState`、`waitLoad` | 训练样本处理、恢复/重置状态 |
| `internal/core/algorithm/faiss/faiss.go`：`Train`、`Add` | 向量检查、原生调用的返回值边界 |
| `internal/core/algorithm/faiss/Capi.cpp`：`faiss_train_ivfpq`、`faiss_add_ivfpq`、`faiss_add_binaryivf` | 方法分支捕获异常并转发 Train/Add |
| `pkg/agent/core/faiss/service/faiss_test.go`：`Test_faiss_trainState_concurrentReaders` | 阻塞 Train 时的并发读及最终清空 |

## 参考

- [Faiss 服务实现](https://github.com/vdaas/vald/blob/master/pkg/agent/core/faiss/service/faiss.go) 与 [并发训练状态测试](https://github.com/vdaas/vald/blob/master/pkg/agent/core/faiss/service/faiss_test.go)
- [Faiss 核心 Go 桥](https://github.com/vdaas/vald/blob/master/internal/core/algorithm/faiss/faiss.go) 与 [CAPI 实现](https://github.com/vdaas/vald/blob/master/internal/core/algorithm/faiss/Capi.cpp)
- [Faiss 聚类告警 FAQ](https://github.com/facebookresearch/faiss/wiki/FAQ#can-i-ignore-warning-clustering-xxx-points-to-yyy-centroids)

## 与主核 / AI 的关系

训练门槛让在线应用不必在每条记录到来时重建索引，但 RAG 或召回评估仍应确认新文档是否已经完成加索。测试和运维可以把排队、待加缓冲区、训练成功、加入成功分开收集，再判断召回缺失是否来自尚未建索引。图中的台阶与流程只对应服务条件和源码顺序；要估计召回率、压缩损失或训练时长，应在相同数据分布下测量当前索引的成功训练与加入后的实际查询效果，而不是把 39 当作质量保证。

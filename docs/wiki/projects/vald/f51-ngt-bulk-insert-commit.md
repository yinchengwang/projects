---
project: vald
feature: ngt-bulk-insert-commit
title: BulkInsert 的分块不是提交：核心循环、保存回执与 agent 待建图队列
page_type: feature
schema_version: 2
refs:
  - path: internal/core/algorithm/ngt/ngt.go
    symbols: [BulkInsert, BulkInsertCommit, CreateAndSaveIndex, CreateIndex, SaveIndex, Insert]
  - path: internal/core/algorithm/ngt/option.go
    symbols: [WithBulkInsertChunkSize, defaultOptions]
  - path: pkg/agent/core/ngt/service/ngt.go
    symbols: [initNGT, insert, CreateIndex, createIndexLocked, saveIndex, NumberOfCreateIndexExecution, InsertVQueueBufferLen, Close]
  - path: pkg/agent/internal/vqueue/queue.go
    symbols: [PushInsert, PushDelete]
  - path: pkg/agent/core/ngt/config/config.go
    symbols: [Data]
  - path: pkg/agent/core/ngt/handler/grpc/index.go
    symbols: [IndexDetail]
---
# BulkInsert 的分块不是提交：核心循环、保存回执与 agent 待建图队列

## 先讲个场景

导入程序拿着几万个向量准备灌入一个新建的索引。开发者想在一次导入里减少重复建图，于是寻找批量接口。`BulkInsertCommit` 这个名字很像数据库事务的提交，但名字不能决定保证：它究竟等所有记录都存好再建一次，还是中途每满一块就建图？如果中途失败，有没有办法收回先前已经生效的写入？它返回的错误切片又能否当成逐项确定的成功集合？批量导入后的第一条检索还受收集、构图和保存各自完成状态影响，仅看调用名称或成功条目数量，都无法回答对象是否在线可用、是否能经重读恢复。本页沿着 Cgo 的高层封装看，并在关键处切回 agent 服务，因为二者同名的是建图步骤，存储位置和待建图队列却不是同一层对象。先决定要放的层，再读批大小与返回值，才不会把下一块或下一次自动调度排错。

## 一句话职责

核心 `BulkInsert` 逐条写 NGT 存储对象并返回成功 ID、失败错误两个切片；`BulkInsertCommit` 额外在累积成功数达到阈值时调用 `CreateAndSaveIndex`。它是分块的建图与保存循环，不是原子事务，也不是只把请求发给 agent 的服务入口。

## 机制是什么

### 两条入口共用 Insert，提交点不同

两条函数首先按 `len(vecs)` 构造两个接收切片，然后遍历原来的二维数组，输入本身就是已经构造的一系列向量。失败条目进入错误切片，成功 ID 进入 ID 切片。无 Commit 的版本没有建图或保存调用，适合由调用者先收集对象，再在选定的位置提交。有 Commit 的版本记录自上一轮以来成功的插入数，满足阈值后调用 `CreateAndSaveIndex`，还处理循环末尾不足一整块的余量。`Bulk` 指调用形态，不指底层一次 C 批量调用；每项背后的 NGT 写入和建图仍有独立边界。两条函数都不返回完整已提交范围，也没有事务句柄可供二次确认。

### 这里的提交并不跨越 Go 层与 agent 层

高层 NGT 的 `Insert` 调 `ngt_insert_index_as_float`，写 C 侧对象区，并返回对象 ID。服务层的 `ngt.insert` 则从 UUID 是否非空、Exists 检查和 `vq.PushInsert` 开始；服务批量灌入走自己的队列和建图入口。两者中各自命名的 Index、Save、Commit 应按本页区分；本页发现的 agent gRPC 路由和 proto 没有同名批量 RPC，普通 Insert/MultiInsert 并不委派给核心 `BulkInsertCommit`。即便程序具备核心方法，也不能因此假设标准 RPC 接受一个可选的 Commit 布尔值。

### 阈值是判断建图的节点

`bulkInsertChunkSize` 只在 `BulkInsertCommit` 的逐项循环中用于阈值判断。这里不需要先等 RPC 结束才在 C 层逐块处理：一旦进入这次已经构造好的核心调用，就在循环中顺序写对象，每个满块触发一次建图及保存尝试。末尾的成功余量不等于已写满一块，但仍有一次显式的收尾调用。它不会把所有 NGT 内部页都固定到同样大小，也不涉及传输分帧：阈值取自在当前调用成功插回的条目数，而不是请求里原始条目的索引。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="vald-bulk-threshold-segments" data-kind="array-segments" data-title="BulkInsertCommit 的阈值计数：成功、失败与余量分开"></figure>

`vecs [][]float32` 是输入批次，每个外层元素是一维向量。两个返回值切片都是值语义：`ids []uint` 是底层成功返回的对象 ID，`errs []error` 是失败尝试或建图保存失败累积的错误。两者并非用一个 `nil` 错误占位来对应输入位置。失败错误里的包装文本记录输入下标和失败时的 ID，不是成功 ID 切片的一项；需要定位一次错误时，就从该包装消息读位置，不要把成功 ID 有序就当作索引下标。两块切片都按遍历顺序追加，它们描述调用结果，并不直接描述当前图、数据磁盘或服务队列的完整状态。

| 状态 | 入口内如何记录 | 对下一项的影响 |
| --- | --- | --- |
| 单条 Insert 成功 | 追加 ID，使用返回的对象 ID | Commit 版成功计数加一，可能达到阈值 |
| 单条 Insert 失败 | 追加带输入位置和当时 ID 的错误，不追加成功 ID | 不会凑满阈值；循环继续看下一输入 |
| 成功数来到阈值 | Commit 版调用整段 CreateAndSaveIndex，不论返回是什么都重置本调用计数器 | 这个块已经提交过；失败后再成功的新插入属于下一轮 |
| 末尾成功数未满 | 返回前若本调用尚有成功计数，就调用 CreateAndSaveIndex | 再末尾收尾一次，不用等后续别的调用凑数 |
| 末尾成功数已满 | 上一块刚落过计数器，残留为零 | 不再为同一行重复调用收尾 |
| 建图或保存某一步出错 | 把该错误追加到 errs；调用方没有回滚编号、也没有调用错误回执归还记录 | 存在失败后部分尝试已改变状态的可能，不能宣称整批撤回 |

这里有两个容易混淆的粒度：一个输入位置在一次尝试里失败，仍要增加输入下标；已经得到 C 返回的 ID 的条目则进入成功返回，但不代表已存盘。服务层 `vqueue` 又以 UUID 为键，可能更新同键最新队列项、合并未处理插入，所以其队列长度不能直接解释为核心返回切片长度。前后两层的数字应在日志里分别标名字。风险随之而来：每一个成功对象 ID 都可能在某条后续构造路径里失败，单独重试一条错误不足以证明旧块的索引已完整建立。这些成功 ID 也只是对象位置，不能代替原始 UUID 到向量的应用记录；改变阈值或底层构造方式后，不要用返回长度反推仍需删除的输入数。

## 怎么实现的

<figure class="wiki-viz" data-viz="vald-bulk-commit-fork" data-kind="flow-chart" data-title="两条核心批量入口：只存储，和按阈值分段建图保存"></figure>

### 默认阈值从哪里进入

核心 `defaultOptions` 声明 `WithBulkInsertChunkSize(100)`。服务 `initNGT` 向 `core.New` 传入 `core.WithBulkInsertChunkSize(cfg.BulkInsertChunkSize)`；选项接受非负数，将 `n.bulkInsertChunkSize` 设为传入值。它不是 X 字节的请求上限，也不会基于每行维度自动调大或调小。检查 options 与填入核心是配置目标；得在 Cgo 包装上调用这组方法，才不会只修改了一个闲置设置。若想在导入前确认值，读核心选项的来源与当前构建方法，不按 agent 进程的 auto index length 或同时写线程数量猜出批量分块阈值。

### 无 Commit 的循环停在哪

`BulkInsert` 对每条向量调用核心 `Insert` 并把结果交给对应接收切片；首次建图不会在这里发生。`Insert` 的 C 调用写的是对象存储，注释要求调用者通过 CreateIndex 建立索引、再 SaveIndex，向量才可搜索并可持久化。即使对象已经在 C 存储里，未建图时的具体可见性还受校验与查询路径限定，不应用这个接口证明任一在线读已经可见。只存版本不会在返回前触发本函数自己的末尾收尾。

### Commit 版如何推进一轮

`BulkInsertCommit` 一般把自上次重置起的成功写入计数写在 `idx`。成功写入之后 `idx` 增加，达到阈值就执行 `CreateAndSaveIndex(poolSize)`；这里不论成功或失败，调用返回后都把 `idx` 重置为零。若失败，块内已插入的对象尚在核心，之前进入本块的项并未在这个函数内删除或回滚，调用者能读到错误并不可以把“此次调用返回了”推断为这一块可搜索且已完整保存。下一条成功插入不会把失败前的那批重新凑起来；它从新计数开始等待下一块，或由最终余量收尾。

### CreateAndSaveIndex 是两件带早停的事

核心 `CreateAndSaveIndex` 先调用 `CreateIndex(poolSize)`，只有它成功才调用 `SaveIndex`。`CreateIndex` 拿到单独的互斥与读写锁，把调用交给 `ngt_create_index`；`SaveIndex` 在非内存模式下再用 `ngt_save_index`。因此建图失败时还没走到保存；保存失败时建图调用已经结束，但不能据此反向认定磁盘保存成功。内存模式下的 `saveIndex` 方法跳过 C 保存。提交函数把这个顺序压成一行，却不应让读者以为两个 C 调用在同一个原子作用域内。

### 阈值零附近的源码边界

选项只拒绝负数，因此可以观察到 `size == 0` 通过配置层。Commit 循环在成功把 `idx` 加到一之后才测试 `idx >= n.bulkInsertChunkSize`，所以零不能令每次简单写入自动提交；本函数实际呈现出满一便提交的边界。想改变分块次数，应选正确正阈值并知道重复建图的代价。还要区分未给池大小与给一个值：核心 `CreateAndSaveIndex` 直接透传 `poolSize` 到 CreateIndex，后者的零值用自身默认池大小，但外层并没有在此额外查找服务默认值。不要把 `poolSize` 当作 `bulkInsertChunkSize`。

### 成功后重置计数，而非扣掉失败数

单条失败时，`i` 仍是这次遍历的输入位置，不会从下标中挖掉失败项；`idx` 只在成功插入处加一。若阈值为四，先成功两条、失败两条、再成功两条，本轮的第四项成功也会触发提交，条目总数并不是判断依据。失败后的下一项可能继续成功，因而一次请求可以触发不止一轮，每次将 `idx` 置零是软件循环自己的记账，不是对核心已有图的全局重置。如果在块触发前有其他代码并发对同一底层图写对象，这不构成这里的计数器，也不自动成为本循环的批次。`Insert` 会给 C 调用取锁，防的是同时进行的内存操作，不是给整个批量循环包住 C 写锁，序列化单次 C 调用并不构成多次自动原子执行。把恢复与并发策略建立在函数实际持锁范围上。

### 错误返回并非完整恢复计划

`BulkInsert` 单条错误携带下标；`BulkInsertCommit` 的单条插入错误也这样处理，而它建图或保存失败则直接把该错误加入切片，没有额外包上哪一块的下标。原输入切片中每个可重试项目，与这次调用前的旧状态，都要由调用者从自己的数据和日志另行对照；返回值两块切片只反映本次尝试。尤其调用者拿到的成功 ID 也并非只有已经建图的那部分：在块内写成功但建图失败的项，仍可能在这两个返回值中被看得像成功。

### 余量会收口，不会等在下一批

在循环结束处，`BulkInsertCommit` 只看自己的 `idx > 0`，便调用一次 CreateAndSaveIndex。这使单个请求末尾不足阈值的那几条也会被建图，而不是临时留着等下一次外部导入来凑。阈值检查时计数已重置的块不会再次由尾段重调；若尾段提交失败，也记录并返回。无 Commit 的版本则没有这个“余量收尾”的约定，两者不是只改一两个名字而已。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="vald-bulk-agent-state-diff" data-kind="state-diff" data-title="同一批量名在 agent 中意味着什么：待建队列、建图代次与持久化"></figure>

考虑一个新进程正在进行批量导入。若调用者显式使用核心无 Commit 方法，并在其中第 N 条收到成功，这一步改变的是核心对象区并追加 ID；服务自动索引计数、Go 的 vqueue、待持久化代次都不属于这个核心调用本身的变化。开另一个 goroutine 存储图、重建同样不凭空增加服务 `nocie`：它不是所有 C 建图的共享计数器。若另一条路径走服务 `CreateIndex`，只有建图成功走到计数位置才推进代次，且消费队列项与保存另有自己的动作。

对比 agent 的普通 Insert：服务 `insert` 把时间戳和向量压入 `vq`，不会在这里直接改写底层图。调用者返回后可以查明细：Stored 来自 KVS 长度，Uncommitted 加上插、删两个队列长度；`Indexing` 与 `Saving` 是从服务原子状态读出的标志。一个待建队列项既不代表该 UUID 已可在图上检索，也不是已落盘。它若被 `PushInsert` 的同键较新项替代，队列可能仍是一个未提交项；因此该长度是未处理 key 数，不能等同输入向量总数或必定完成的写入次数。

服务 `CreateIndex` 检查待建队列，当有插入创建循环时同一时刻仅有进入执行段的主调用；其他并发调用可能等待并用内部取消条件离开。进入 `createIndexLocked` 后消费删除和插入到 `kvs`、核心对象和图，再增加 `nocie`；若建图失败，未推进代次也不代表已把先前的队列变更撤回。保存路径比较待保存代次，已经保存到相同代次的写入可能被去重；失败时会恢复其去重记录。一个进程内的待存计数不能覆盖另一批尚未进入这个计数体系的核心写对象。因此同一份服务明细里的建图代次，不能替代对核心对象、磁盘保存与未提交队列的分层观察。对于核心层面的无 Commit，没有这张 agent 队列状态图；两者的关系需要用实际 API 层来标注。

## 关键取舍

逐条写对象与按块建图保存的循环让失败范围较小，也允许调用者自己选择何时把插入集中建成图。代价是中途块成功时已经占有对象和索引空间，不能靠返回一个错误恢复成整批全成功或全失败的简单故事。阈值过低，增加建图保存次数；过高时，一个块的错误会影响更多尚未成功提交的记录，且一次调用中再等待也不自动撤回之前的块。与只存不建相比，如果任务是先尽量灌入、后统一建一次，核心层应选无 Commit 版本，并负责之后的显式建图及保存。

保存耗时是提交成本的一部分，不是仅 C 索引构造的耗时。`CreateAndSaveIndex` 会保存到 C 层既有索引路径，内存模式跳过保存；agent 另外管理跨代次持久化及刷盘，不能将本页的 C 保存当成 K8s 协调或副本一致性完成。性能调参也应分清阈值与并发池：阈值决定循环什么时候触发提交，poolSize 是传给底层 CreateIndex 的配额参数，不决定成功计数的粒度。

## 边界与常见误解

- 原文方向说前一个只存、后一个存完立刻建。更精确是后者每满阈值就建图并尝试保存，最后未满的也收尾；既非只在整个请求结束建一次，也非每条都立即可搜。它是 Go 核心接口的批量循环，不是具事务名的 RPC 或必有的唯一入口。
- 阈值计数是成功的 Insert 次数，不是 `len(vecs)`、字节数或 net 包帧数。输入已经以二维数组存在内存中，本页不把它说成零拷贝、流式切数据库页或限制整个请求内存的实现。
- `ids` 和 `errs` 是并行的追加集合，不是一个等长的 Value/Error 数组。二者都成功非空时，分别看每项内容；核心错误内有位置和当时的 ID，建图错误不必带这些字段。
- CreateAndSaveIndex 的顺序、错误早停和分块的重置，均不等于事务 commit。失败后看操作日志、队列、代次及实际对象重放状态，不要直接假定已成功块都被撤回。
- 在标准 agent 接口上没有看到直接暴露的 BulkInsert 入口。服务写入走未提交队列，核心才有这组按成功数驱动建图保存的批量函数；核对所处层级和可访问的接口后再选导入方案。

## 源码落点

| 路径与符号 | 用途 |
| --- | --- |
| `internal/core/algorithm/ngt/ngt.go`：`BulkInsert`、`BulkInsertCommit`、`CreateAndSaveIndex` | 多条目循环、失败收集、按成功数分块及尾段重置 |
| `internal/core/algorithm/ngt/ngt.go`：`Insert`、`CreateIndex`、`saveIndex` | 逐条存储对象；图创建与存储保存的执行边界 |
| `internal/core/algorithm/ngt/option.go`：`WithBulkInsertChunkSize`、`defaultOptions` | 阈值写入核心对象及其默认值 |
| `pkg/agent/core/ngt/service/ngt.go`：`initNGT`、`insert`、`createIndexLocked`、`saveIndex` | 把 core 选项接入 agent；实际队列与代次推进 |
| `pkg/agent/internal/vqueue/queue.go`：`PushInsert`、`PushDelete` | 服务侧未处理操作如何按 UUID 压入映射 |
| `pkg/agent/core/ngt/handler/grpc/index.go`：`IndexDetail` | 从可读服务状态观察已存储和未提交项，区分两类标志 |

## 参考

- [核心 NGT 批量实现](https://github.com/vdaas/vald/blob/master/internal/core/algorithm/ngt/ngt.go)：读取 `BulkInsert` 与 `BulkInsertCommit` 之间的实际差异，以及 Insert/CreateAndSaveIndex 的依赖。
- [核心批量阈值选项](https://github.com/vdaas/vald/blob/master/internal/core/algorithm/ngt/option.go)：`WithBulkInsertChunkSize` 和 `defaultOptions`。
- [agent 初始化和索引队列](https://github.com/vdaas/vald/blob/master/pkg/agent/core/ngt/service/ngt.go)：`initNGT`、CreateIndex 与 SaveIndex 的服务层分界。
- [服务索引进度样例](https://github.com/vdaas/vald/blob/master/pkg/agent/core/ngt/handler/grpc/index.go)：`IndexDetail` 的字段组装。

## 与主核 / AI 的关系

一次检索召回的是向量距离，批量导入不会带来在线 RAG 问答或模型推理；它决定知识向量何时成为可用的索引组成部分。系统发现“导入已执行但没搜到”时，先用明细和配置区分只是对象已存、操作仍在队列、图中已建但未保存这几种状态。若用列表或应用写日志记录计划检索的证据，还应区分核心返回的 ID 和 agent 接口的 UUID。批量选择的收益不是对每条结果语义质量的优化，而是权衡建图与保存次数；若要衡量召回损失，须用同一查询集比较实际可查询的图与线性扫描，不把两批导入的不同完成状态误当质量差异。

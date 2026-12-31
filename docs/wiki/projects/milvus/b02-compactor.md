---
project: milvus
feature: compactor
title: 压缩任务基类
page_type: feature
schema_version: 2
refs:
  - path: ./internal/datanode/compactor/compactor.go
    symbols: [compactor]
---

<figure class="wiki-viz" data-viz="milvus-b02-compactor" data-kind="flow-chart" data-title="Milvus 压缩任务基类：Compactor 接口的九个方法与 executor 记账"></figure>

## 一句话职责

`internal/datanode/compactor/compactor.go` 用 `package compactor` 声明压缩任务的统一接口 `Compactor`：只有 `Complete`、`Compact`、`Stop` 与五个身份/资源查询方法，让 L0、mix、clustering、schema-bump 等具体任务都能被同一个执行器调度。

## 机制是什么

这一页的主体不是某个 struct，而是“压缩任务的契约面”。文件正文只有 37 行：包声明、三个 import（`datapb`、`indexpb`、`typeutil`）、一行 `//go:generate mockery`、以及 `Compactor` 接口。`package compactor` 这个包名本身就是 spec 中 `compactor` 符号的命中点，它也是 mockery 生成的 `MockCompactor` 所在的包。

接口的九个方法分成三组。生命周期组是 `Complete()`、`Compact()`、`Stop()`：`Compact` 返回 `*datapb.CompactionPlanResult` 与 `error`，说明任务执行的结果既有“计划级结果对象”也有“流程级错误”。身份组是 `GetPlanID()`、`GetCollection()`、`GetChannelName()`、`GetCompactionType()`，分别对应 `typeutil.UniqueID`、channel 字符串与 `datapb.CompactionType`。资源组是 `GetSlotUsage()` 与 `GetStorageConfig()`。

关键点在于**接口不含 `Start`**。真正启动由 `executor.Start(ctx)` 的循环从 `taskCh` 取出任务，再交给 `GetExecPool()` 执行；任务对象只需要被创建、入队、执行、完成。`Complete()` 的语义是“可以回收了”，而不是“开始”。`Stop()` 与 `Complete()` 成对出现，让 executor 在取消排队任务时既能通知任务结束，又不会悬住。

### 为什么窄接口

四种压缩策略共享一个执行器与一套 slot 与 resource 记账 —— 代价是任务类型只能靠 GetCompactionType 分派。

### 为什么 Complete 与 Stop 成对

Complete 的语义是「可以回收了」，Stop 是让任务结束 —— 一对方法把「结束」与「回收」说清楚。

### 为什么入队就记账

资源是 按 DataCoord 的估算 —— 提前占住才能拒绝超额的任务；出队时按账释放，避免两次算结果不同。

### 为什么执行器做兼容

接口保持窄：老 datacoord 不知道 slot usage 就传 0 —— 执行器兜底，任务实现不必关心。

### 为什么不用每任务自带的生命周期

Complete 与 Stop 的语义由执行器统一解释 —— 避免每个任务自定义回收。

### 为什么 mock 要在同包

同包内替换任务，测试不改导入边界 —— Go 的 mock 惯例。

### 为什么窄接口对测试友好

MockCompactor 是自动生成的 —— 用 mock 任务测执行器的记账与取消逻辑，不必起真实压缩。

## 怎么实现的

`executor.Enqueue(task Compactor, resource taskcommon.Resource)` 是接口与调度器的接缝。它在锁内先检查 `stopped` 通道，用 `GetPlanID()` 去重，重复计划返回 `merr.WrapErrDuplicatedCompactionTask()`；随后累加 `usingSlots += getTaskSlotUsage(task)`、`usingResource = usingResource.Add(resource)`，并把 `taskState{queuedAt, compactor, state: executing, resource}` 放入 map。出锁后再投递到 `taskCh`，失败则返回 `context.Canceled`。

`getTaskSlotUsage` 展示了接口兼容策略：先取 `task.GetSlotUsage()`；若小于等于 0（旧 datacoord 或异常请求），按 `GetCompactionType()` 回落到 `ClusteringCompactionSlotUsage`、`MixCompactionSlotUsage`、`L0DeleteCompactionSlotUsage`、`BumpSchemaVersionCompactionSlotUsage`，并打印 `illegal task slot usage, change it to a default value`。这让接口保持窄，同时把兼容逻辑集中在执行器。

`completeTask` 从结果里取状态：`CompactionPlanResult.State` 为 `unknown` 时改写为 `completed`，否则保留结果状态；结果为 nil 则标 `failed`。释放资源时源码注释写着“Release exactly what enqueue booked, never a re-derived value”，随后调用 `task.compactor.Complete()`。`cancelQueued` 在取消时对每个仍带 `queuedAt` 的任务调用 `completeTask(id, nil)`，让等待中的计划以失败结束而不是永久悬挂。

`Start` 用 `context.AfterFunc(ctx, e.cancelQueued)` 兜住取消，主循环把任务提交给 `GetExecPool()`。`executeTask` 在锁内读 `queuedAt` 并清零，同时观测排队延迟指标，避免同一计划被重复执行。

### 输出的形态

Compact 返回 *datapb.CompactionPlanResult 与 error —— 结果既有计划级结果对象也有流程级错误。

### 为什么压缩任务需要身份方法

执行器按 GetPlanID() 去重、按 GetCompactionType() 分派、按 GetSlotUsage() 记账 —— 身份方法都是调度要用的。

### 探针：排队延迟

queuedAt 的差值是排队时间 —— executeTask 清零之前观测它。

### 为什么用编译期断言

var _ Compactor = (*LevelZeroCompactionTask)(nil) —— 四种任务的实现类型对不上会编译失败。

## 关键取舍

**源码事实：** `internal/datanode/compactor/compactor.go`（37 行）只有 `package compactor`、`//go:generate mockery --name=Compactor --structname=MockCompactor ... --inpackage` 与 `type Compactor interface` 的九个方法；`l0_compactor.go` 用 `var _ Compactor = (*LevelZeroCompactionTask)(nil)`、`mix_compactor.go`、`clustering_compactor.go`、`bump_schema_version_compactor.go` 同样做编译期断言。`executor.go` 的 `Enqueue` 注释写“books resource — DataCoord's cpu/memory estimate for this plan”。

**架构推论：**

- 窄接口让四种压缩策略共享一个执行器与一套 slot/resource 记账，代价是任务类型只能靠 `GetCompactionType` 分派。
- 生命周期与身份分离，`Complete`/`Stop` 语义由 executors 统一解释，避免每个任务自定义回收。
- 资源在入队时记账、完成时释放，禁止重新推导，避免计费漂移。
- mock 生成放在同包内（`--inpackage`），测试可直接替换任务而不改变导入边界。

而有一处主核明显更强：`engine/db/` 的后台任务能通过 `pg_stat_activity` 与 `pg_stat_progress_vacuum` 暴露阶段与进度；这里只暴露 slot 数和排队延迟指标，任务内部阶段要靠 OTel span 追。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `internal/datanode/compactor/compactor.go` | `compactor` | 包名与 mock 生成归属，声明压缩任务契约 |
| `internal/datanode/compactor/executor.go` | `executor.Enqueue` | 接口入队、去重与资源记账 |
| `internal/datanode/compactor/executor.go` | `getTaskSlotUsage` | 按类型回退默认 slot |
| `internal/datanode/compactor/pool.go` | `GetExecPool` | 压缩执行线程池与动态扩容 |

## 参考

- [Milvus compactor 接口源码](https://github.com/milvus-io/milvus/blob/master/internal/datanode/compactor/compactor.go)
- [Milvus compaction 设计文档目录](https://github.com/milvus-io/milvus/tree/master/docs/design-docs)
- [Milvus compaction 用户文档](https://milvus.io/docs/compaction.md)

## 与主核 / AI 的关系

`Compactor` 契约对应 `engine/db/` 的后台维护任务（VACUUM、checkpoint、页整理）：都是“长任务 + 资源预算 + 可取消”三件套。主核把这些任务的阶段写进共享内存统计，任何会话都能 `SELECT` 到进度；这里靠接口方法 `GetSlotUsage` 与执行器 map 记账。

`Enqueue` 的去重与 slot 记账类似主核的 `pg_locks`/advisory lock：同一计划不能被两个 worker 并行执行。`Start` 的 `context.AfterFunc` 取消排队任务，等价于主核在 postmaster 关闭时回滚未开始的后台 worker。

给 agent 的启示：

1. 先把“任务”定义成窄接口，再让不同策略实现同一生命周期。
2. 资源在入队时按外部估算记账，完成时按同一值释放，不做二次推导。
3. 取消路径要能把排队任务显式失败，否则恢复流程会等一个永远不来的结果。
4. 兼容旧请求的默认值集中在一处，并留下 warn 级日志便于审计。
5. 用编译期断言 `var _ T = (*Impl)(nil)` 保证实现不被重构悄悄破坏。

## 先讲个场景

### 场景一：压缩任务的契约面

compactor.go 只有 37 行：包声明、三个 import 与一行 //go:generate mockery，加上 Compactor 接口 —— 压缩任务的契约就是这样一副窄接口。

### 场景二：生命周期、身份、资源三组

Complete、Compact、Stop 管生命周期；GetPlanID 等管身份；GetSlotUsage 与 GetStorageConfig 管资源 —— 九方法分成三组。

### 场景三：接口里没有 Start

真正启动由 executor.Start(ctx) 的循环从 taskCh 取出任务再交给 GetExecPool() —— 任务对象只需被创建、入队、执行、完成。

### 场景四：同类任务共用一个执行器

L0、mix、clustering、schema-bump 四种具体任务都实现同一接口，由同一个 executor 调度 —— 编译期断言保证。

### 场景五：入队就在记账

Enqueue 注释写 books resource — DataCoord's cpu/memory estimate for this plan —— 资源在入队时已经按 DataCoord 的估算记上。

### 场景六：排队延迟指标

executeTask 在锁内读 queuedAt 并清零，同时观测排队延迟 —— 排队多久能看指标知道。

### 场景七：取消也要结案

cancelQueued 对仍带 queuedAt 的任务调 completeTask(id, nil) —— 等待中的计划以失败结束，不是永久悬挂。

### 场景八：结果对象的两层

Compact 的结果是计划级对象加流程级错误 —— 失败在哪一层要能区分。

## 数据结构长什么样

### Compactor 接口的九个方法

生命周期：Complete()、Compact()（返回 *datapb.CompactionPlanResult 与 error）、Stop()；身份：GetPlanID()（typeutil.UniqueID）、GetCollection()、GetChannelName()、GetCompactionType()（datapb.CompactionType）；资源：GetSlotUsage()、GetStorageConfig()。

### 编译期断言

l0_compactor.go 用 var _ Compactor = (*LevelZeroCompactionTask)(nil)，mix_compactor.go、clustering_compactor.go、bump_schema_version_compactor.go 同样做断言 —— 实现类型对不上会编译失败。

### taskState 与 map 里的记录

taskState{queuedAt, compactor, state: executing, resource} —— Enqueue 时放进 map，供执行器按状态查询。

### 记账的累加器

usingSlots 与 usingResource 两个成员 —— 入队时累加、完成时释放，书得与销账要对得上。

### MockCompactor

//go:generate mockery --name=Compactor --structname=MockCompactor ... --inpackage —— mock 生成在同包内，测试可直接替换任务而不改变导入边界。

### 资源上限与字段

usingSlots 是 slot 用量、usingResource 是资源用量（两个成员在 executor 上）。

### 包 compactor 与 mock

package compactor 本身就是 spec 中 compactor 符号的命中点 —— 它也是 MockCompactor 所在的包。

### 三个 import 的用途

datapb（CompactionPlanResult、CompactionType、CompactionPlan）、indexpb、typeutil（UniqueID）—— 接口签名里出现的类型。

### taskState 的 queuedAt

queuedAt 是入队时间：非零表示还在排队；executeTask 读它并清零 —— 也就表示「开始执行了」。

### 状态与 resource 字段

taskState 里 state 初值为 executing（入队即视为任务）、resource 是入队时记的 resource —— completeTask 用同一个值释放。

### 四种 slot usage 常量

ClusteringCompactionSlotUsage、MixCompactionSlotUsage、L0DeleteCompactionSlotUsage、BumpSchemaVersionCompactionSlotUsage —— 回落时按 CompactionType 取。

### usingSlots 与 usingResource 的类型

usingSlots 是 int（slot 数），usingResource 是 resource 对象（可 Add）—— 两者都在 Enqueue 中增减。

### resource 的形状

resource 是 taskcommon.Resource：入队时从 DataCoord 估算里来、出队成功时原样释放 —— 不重新推导。

### 任务的状态机

taskState 里的 state 字段：入队置 executing；completeTask 把它改为完成 —— 状态由执行器改。

### CompactionType 的取值

datapb.CompactionType 是枚举：Clustering、Mix、L0Delete、BumpSchemaVersion 等 —— 决定回落时的 slot usage。

### CompactionPlanResult 的 State 枚举

State 有 unknown 与 completed 等值 —— completeTask 把 unknown 改成 completed。

### 三个身份方法的返回

GetPlanID() 是 typeutil.UniqueID（int64）、GetChannelName() 是字符串、GetCollection() 是段所属集合标识。

### StorageConfig

GetStorageConfig() 返回 *storage.Config 之类的存储配置 —— 任务自己实现给执行器用。

### executor 的结构

执行器的成员：taskCh（队列）、stopped（停止信号）、map（在途任务）、usingSlots 与 usingResource —— 全靠这几个。

### Compact 的签名

Compact() (*datapb.CompactionPlanResult, error) —— 一次调用产出一个计划结果或一个错误。

### map 的键

map 的键是 plan id（typeutil.UniqueID），值是 taskState —— 按计划 ID 定位任务。

### stopped 通道

stopped 是通道（channel）：关闭即表示执行器停止 —— 入队先查它。

### taskCh 的类型

taskCh 承载 Compactor —— 执行池从这里取任务。


### 接口设计的小结

九个方法分三组，实现借由编译期断言挂到接口上 —— 一个短的接口撑起一整类任务。


### explorer 外的类型

typeutil 里的 UniqueID 与 channel 名都是任务的身份 —— 执行器按它们查 map、按它回收资源。

### 计划与任务的区别

CompactionPlan 是计划、Compactor 是任务的实现 —— 计划经由 executor 调度成任务。


### 方法的边界

并非每个方法都要实现者去查表：GetPlanID、GetCompactionType 这些说身份与类型，实现者给常量或字段即可 —— 最轻的一段。


### 为什么接口不返回指标

指标由执行器侧观测（排队延迟、slot 使用）—— 接口只管任务本身，不掺监控字段。


### 三种角色的划分

计划（Plan）由 DataCoord 产生，任务（Compactor）由执行器持有，执行器（executor）负责调度 —— 三者分清才不会混。


### 接口九个方法的排序

从生命的开始到结束：Compact 做活、Complete 收尾、Stop 止步 —— 其余六个是描述。


### 接口方法的注释

每个方法一行注释在源码里 —— 说明参数与返回。

## 一次操作里数据怎么变

### 一次 Enqueue

锁内先检查 stopped 通道；用 GetPlanID() 去重，重复计划返回 merr.WrapErrDuplicatedCompactionTask()；累加 usingSlots += getTaskSlotUsage(task) 与 usingResource = usingResource.Add(resource)；把 taskState 放进 map。出锁后再投递到 taskCh，失败返回 context.Canceled。

### 一次 getTaskSlotUsage

先取 task.GetSlotUsage()；若小于等于 0 按 GetCompactionType() 回落到 ClusteringCompactionSlotUsage、MixCompactionSlotUsage、L0DeleteCompactionSlotUsage、BumpSchemaVersionCompactionSlotUsage，并打印 illegal task slot usage, change it to a default value。

### 一次 completeTask

CompactionPlanResult.State 为 unknown 时改写为 completed、否则保留；结果为 nil 则标 failed；释放资源按入队时记的账（never a re-derived value），再调 task.compactor.Complete()。

### 一次 cancelQueued

对每个仍带 queuedAt 的任务调 completeTask(id, nil) —— 等待中的计划以失败结束而不是永久悬挂。

### 一次 Start 与 executeTask

Start 用 context.AfterFunc(ctx, e.cancelQueued) 兜住取消；主循环把任务提交给 GetExecPool()；executeTask 在锁内读 queuedAt 并清零，同时观测排队延迟指标。

### 一次去重

GetPlanID() 是去重键：已在 map 里的计划再入队直接报重复错误 —— 同一个 plan 不会跑两次。

### 一次 stopped 的检查

Enqueue 在锁内检查 stopped 通道 —— 执行器已停止就不再接受新任务。

### 一次投递失败

out of lock 后投递到 taskCh 失败返回 context.Canceled —— 任务已入 map 但没进队列。

### 一次 completeTask 的 nil 结果

结果为 nil 标 failed —— 与 State 为 unknown 的改写是两条不同路径。

### 一次 map 的写入

把 taskState 放进 map：plan id 为键 —— 之后 completeTask 按它找账。

### 一次 completeTask 的释放顺序

先算完成状态（改写 unknown、nil 标 failed），再释放资源、调 Complete() —— 先定状态再回收。

### 一次 AfterFunc 的触发

context 取消时 AfterFunc 调 cancelQueued —— 取消路径与正常路径共用 completeTask。

### 一次 executeTask 的锁

读 queuedAt 并清零在锁内做 —— 避免两个 goroutine 同时认领同一个任务。

### 一次 Enqueue 的锁保护范围

stopped 检查、去重、记账、写 map 都在锁内；投递 taskCh 在锁外 —— 避免持锁阻塞。

### 一次任务的四个状态

创建 → 入队（queuedAt 记录）→ 执行（queuedAt 清零）→ 完成（completeTask）—— 这就是任务的一生。

### 一次重复计划的报错

merr.WrapErrDuplicatedCompactionTask() 返回的是「重复的压缩任务」—— 调用方可据此忽略重试。

### 一次取消排队

context 取消时 cancelQueued 遍历 map，对每个带 queuedAt 的调 completeTask(id, nil) —— 全部以失败结束。

### 一次 GetSlotUsage 的取值

GetSlotUsage 由任务实现返回：正数表示要几个 slot —— 小于等于 0 才走回落。

### 一次 executor 启动的三件事

配 AfterFunc、开主循环、把任务丢给 ExecPool —— 启动阶段就这么简单。

## 边界与常见误解

- 「Compactor 接口有 Start」：没有，只有 Complete、Compact、Stop 与五个查询方法 —— 启动由 executor 做。
- 「Complete 是开始」：语义是「可以回收了」—— 它和 Stop 成对出现，让取消排队任务时通知结束而不悬住。
- 「计划重复入队也能跑」：Enqueue 按 GetPlanID() 去重，重复计划返回 merr.WrapErrDuplicatedCompactionTask()。
- 「slot usage 必须自己算」：GetSlotUsage() 传 0 或负值时执行器按 CompactionType 回落默认值，并打日志提醒。
- 「资源可以完成时重新推导」：注释写明 Release exactly what enqueue booked, never a re-derived value —— 不能重新算。
- 「State 为 unknown 会卡住」：unknown 会被改写为 completed —— 否则计划永远等不到结束。
- 「结果 nil 就是成功」：结果为 nil 直接标 failed。
- 「mock 要另起一个包」：mockery 用 --inpackage，MockCompactor 与 Compactor 在同一包。
- 「Stop 之后任务会自己结束」：Stop 是让任务在取消时被通知结束；entry 由 executor 负责调度。

- 粒度不在这一页：compactor.go 只是接口，L0 与 mix 的真实逻辑在各自的 compactor 文件里。
- 没有 storage config 的默认：GetStorageConfig() 由任务实现给 —— 执行器只传不算。

- 指标：排队延迟是 executeTask 观测的（queuedAt 差值）—— 调优时看这个。
- 执行器池：GetExecPool() 决定任务在哪跑 —— 接口不暴露池本身。

- package 名就是符号：spec 里的 compactor 指的是这个包，spec 里也可能指接口 Compactor —— 两个同名。
- 入队与出队不配对的风险：投递失败后 map 里已有条目 —— 需要 completeTask 清掉。

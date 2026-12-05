---
project: tdengine
feature: stream-tmq
title: 主题订阅与流任务
page_type: feature
schema_version: 1
refs:
  - path: source/libs/new-stream/src/streamRunner.c
    symbols: [stRunnerTaskDeploy, stRunnerOutputBlock, streamDoNotification]
  - path: source/libs/new-stream/src/streamCheckpoint.c
    symbols: [streamWriteCheckPoint, streamReadCheckPoint, streamSyncAllCheckpoints]
  - path: source/dnode/vnode/src/tq/tqScan.c
    symbols: [tqScanData, tqReaderOpen, tqNextBlockInWal]
  - path: source/dnode/vnode/src/tq/tqMeta.c
    symbols: [tqMetaSaveOffset, tqMetaGetOffset, tqMetaSaveHandle]
---
## 一句话职责

两条相关但独立的机制共用一个基础设施（`tq`）：**主题订阅（TMQ）**把 WAL 里的写入按主题重新派发给外部消费者，并保存消费位点；**流任务（stream）**在 vnode 内部持续执行查询并把结果写回另一张表。两者都靠「从 WAL 某个位置开始回放」工作，都不参与主数据落盘。

## 机制是什么

**两者都以 WAL 为数据源。** `tqReaderOpen` 打开一个 WAL 读者，`tqNextBlockInWal` 从当前位置读下一块数据。**这是「WAL 既是恢复日志又是变更流」的双重用途** —— 对订阅者来说，WAL 是一个可回放的追加日志；对恢复来说，它是重做的依据。**共用一份数据避免了「为订阅再写一份日志」的开销**，代价是 WAL 的保留期决定了订阅能回溯多远。

**消费位点是一等对象。** `tqMetaSaveOffset` / `tqMetaGetOffset` 把「这个消费者读到哪了」持久化；`tqMetaSaveHandle` 保存订阅句柄（含过滤条件与映射关系）。**位点必须持久化**，否则消费者重启后无法续读，只能从头来或丢数据。

**`tqScanData` 是订阅侧的取数入口。** 入参有「句柄」（含过滤与列映射）、「请求」（含位点与批量大小），输出一个 `SMqDataRsp`。**它是「拉」模型**：消费者主动请求，服务端按位点返回一批。**拉而非推，让消费者控制节奏**，避免慢消费者被服务端缓冲区拖垮。

**流任务在 vnode 内部跑查询。** `stRunnerTaskDeploy` 部署一个流任务（含 SQL、触发条件、输出目标），`stRunnerOutputBlock` 把计算结果写出。**它不经过客户端** —— 任务由服务端自己驱动，数据在 vnode 内部从 WAL 流到计算再到写回。

**流的触发方式是「按窗口推进」。** `streamDoNotification` 的参数是 `(startWinIdx, endWinIdx)`（窗口索引区间），说明流的语义是「当时间窗口闭合时触发计算」。**这与 SQL 的 `INTERVAL` 窗口对齐**：数据写入触发窗口推进，窗口关闭时才计算并输出。

**有两种通知模式。** `streamDoNotificationCurrentWins` 与 `streamDoNotification1For1` —— 前者是「当前窗口胜出」（同窗口多次触发只保留最后一次），后者是「一对一」（每次输入都产生输出）。**模式差异对应不同的语义需求**：聚合类需要「窗口内最终值」，映射类需要「逐条转发」。

**检查点让流任务可恢复。** `streamWriteCheckPoint(streamId, data, dataLen)` 把流任务的状态（已处理到哪个 WAL 位置、窗口进度）落盘，`streamReadCheckPoint` 读回，`streamSyncAllCheckpoints` 同步到副本集（入参是 `SEpSet`，即 endpoint set）。**检查点与 WAL 位点的组合决定了「重启后从哪继续」**。

## 怎么实现的

**订阅的完整路径**：创建主题（绑定某张表或某个超级表的过滤条件）→ `tqMetaSaveHandle` 持久化订阅句柄 → 消费者 `poll` 请求带位点 → `tqScanData` → `tqReaderOpen` + `tqNextBlockInWal` 从 WAL 读 → 按句柄里的过滤与列映射变换 → 返回 `SMqDataRsp` 含新位点 → 消费者处理完再 poll 下一位点。

**位点的构造是「WAL 版本号 + 时间戳 + 偏移」。** `STqOffsetVal` 不是简单的一个数字，因为它要能定位到「某个版本内的某个位置」。**只用版本号不够**（一个版本可能包含多行），只用时间戳也不够（同毫秒多行）。

**`tqScanData` 内部要处理「位点已过期」的情况。** 若请求的位点早于 WAL 的 `appliedVer`（日志已被回收），服务端无法满足 —— 只能返回错误让消费者重置到最早可用位点。**这是「WAL 保留期」对订阅语义的硬约束**，也是所有基于日志的订阅系统的共同问题。

**流任务的执行是「WAL 回放 + 查询 + 写入」的循环。** 每个流任务维护一个「已处理到的 WAL 位点」，每次触发时从该位点读到当前最新，喂给内部的查询执行器，结果通过 `stRunnerOutputBlock` 写回目标表。**写回目标表意味着流任务的输出也是一次普通写入**，会再进 WAL —— 这意味着「流任务链」可以级联（一个流的输出是另一个流的输入）。

**检查点同步到副本集。** `streamSyncAllCheckpoints(epSet)` 把检查点写到 `epSet` 里的所有节点，保证主备切换后新主有正确的起点。**若不同步，切换后新主可能重复处理或漏处理**。

**流任务的状态包含「窗口进度」，不只是 WAL 位点。** 一个 `INTERVAL(1m)` 的流任务在执行时，当前窗口可能只填了一半数据。这份「半成品状态」必须进检查点，否则重启后这个窗口的计算会错。**这是流任务比订阅复杂的地方**：订阅只需记位点，流任务还要记中间聚合状态。

**`stRunnerTaskDeploy` 支持「任务更新」。** 若同一个流任务被重新部署（改 SQL 或改输出目标），需要保留已处理的位点以便继续 —— 否则会重算历史。**这个「部署即热更新」的能力让流任务的迭代不需要停机**。

## 关键取舍

**源码事实：** `tqReaderOpen` / `tqNextBlockInWal` 直接从 WAL 读；`tqMetaSaveOffset` / `tqMetaGetOffset` 持久化消费位点、`tqMetaSaveHandle` 保存订阅句柄；`tqScanData` 是拉模型取数入口，入参含位点与批量大小；`stRunnerTaskDeploy` 部署流任务、`stRunnerOutputBlock` 写出结果、`streamDoNotification` 按窗口索引区间触发；两种通知模式 `streamDoNotificationCurrentWins` 与 `streamDoNotification1For1`；`streamWriteCheckPoint` / `streamReadCheckPoint` / `streamSyncAllCheckpoints(epSet)` 是检查点三件套。

**架构推论：**

- **「WAL 兼作变更流」省掉了双写，但把「订阅能回溯多久」绑死在了 WAL 保留策略上。** Kafka 的做法是独立的日志存储，可配置任意保留期；TDengine 复用 WAL，保留期由 `appliedVer` 与磁盘配额共同决定。**代价是订阅者必须跟得上 WAL 回收速度**，跟不上就会丢位点。
- **拉模型让消费者控速，但服务端要处理「位点过期」。** 推模型下服务端可以主动丢弃慢消费者；拉模型下服务端只能返回错误。**「位点过期」这个错误必须能被消费者正确处理**（重置到位点），否则该消费者永久卡住。
- **两种通知模式对应两类语义，不能合并。** 「当前窗口胜出」适合聚合（每窗口一份最终结果），「一对一」适合映射（每条输入一条输出）。**若只有一种模式，要么聚合产生重复结果，要么映射丢失中间值**。
- **流任务的状态比订阅复杂，因为它有「窗口内的中间态」。** 检查点必须包含聚合的中间结果（如 sum 的当前累加值），否则重启后该窗口要从头算 —— 而 WAL 可能已经回收了该窗口的数据。**这是「有状态流处理」的固有难题**，Flink 用状态后端解决，TDengine 用检查点解决。
- **流输出写回表意味着可以级联，但也意味着循环风险。** 若流 A 的输出被流 B 消费、流 B 的输出又被流 A 消费，就形成死循环。**系统必须有机制检测或限制级联深度**，否则会无限放大写入。
- **检查点同步到所有副本是保证主备一致的必要条件。** 若只写本地，切换后新主的位点可能落后或超前。**代价是每次检查点都要等全部副本确认**，这在高延迟网络下会拖慢流任务。

**而有一处主核明显更强：** 主核 `engine/db/` 的 WAL 只服务一个目的（崩溃恢复），语义单一：`wal_append_xid` 落盘、重放时按 xid 顺序重做。TDengine 让同一份 WAL 同时承担「恢复依据」与「变更流数据源」两个角色，**必须同时满足两种消费模式的需求**（恢复要严格顺序、订阅要可回溯任意位点），这让 WAL 的保留策略、位点表示、回收时机都变得复杂。**同一个「这条日志还有没有用」的问题，在主核里只看「是否已 checkpoint」，在 TDengine 里还要看「有没有订阅者还停在那个位点」**。主核之所以简单，是因为它不需要对外提供变更流；若要做 CDC，同样会面临「保留期与消费者进度如何权衡」的同一道题。这是「一份数据多种用途」的普遍代价。

## 源码落点

- `source/libs/new-stream/src/streamRunner.c` —— 流任务执行。`stRunnerTaskDeploy`（部署/热更新）、`stRunnerOutputBlock`（输出一块结果）、`streamDoNotification`（按窗口区间触发）、`streamDoNotificationCurrentWins` 与 `streamDoNotification1For1`（两种模式）。
- `source/libs/new-stream/src/streamCheckpoint.c` —— 检查点。`streamWriteCheckPoint`（写本地）、`streamReadCheckPoint`（读回）、`streamSyncAllCheckpoints`（同步到 `SEpSet` 副本集）。
- `source/dnode/vnode/src/tq/tqScan.c` —— 订阅取数。`tqScanData`（拉模型入口，含位点与批量）、`tqReaderOpen`（打开 WAL 读者）、`tqNextBlockInWal`（读下一块，可带列映射与伪列表达式）。
- `source/dnode/vnode/src/tq/tqMeta.c` —— 订阅元数据。`tqMetaSaveOffset` / `tqMetaGetOffset`（位点持久化）、`tqMetaSaveHandle`（句柄持久化）。
- 相关结构：`source/dnode/vnode/src/tq/tq.h`（`STqHandle` / `STqOffsetVal` 定义）、`source/libs/new-stream/inc/streamRunner.h`（`SStreamRunnerTask` 定义）。

## 参考

- [TDengine 官方文档](https://docs.tdengine.com/)
- [TDengine 数据订阅（TMQ）](https://docs.tdengine.com/tdengine-reference/sql-manual/data-subscription/)
- [TDengine 流计算](https://docs.tdengine.com/tdengine-reference/sql-manual/stream/)
- [TDengine GitHub 仓库](https://github.com/taosdata/TDengine)

## 与主核 / AI 的关系

主核 `engine/db/` 与 TDengine 的订阅/流任务代表两种「变更数据捕获」的实现。对照两者，给 agent 五条工程启示：

1. **先问「WAL 是一份用途还是多份用途」。** 主核只用于恢复；TDengine 兼作订阅数据源。**每增加一种用途，保留策略与回收时机就要多满足一组约束**。若要给主核加 CDC，必须先明确「消费者跟不上时怎么办」。
2. **拉模型让消费者控速，但服务端要能表达「位点过期」。** 这个错误必须存在且可恢复（重置位点）。**主核若有任何「按位点读日志」的接口，同样需要这个错误码**，而不是静默返回空。
3. **有状态流处理必须有检查点，且要包含中间态。** 「窗口内已累加多少」这类状态若不进检查点，重启后该窗口的结果就错了。**主核若引入触发器或物化视图刷新，同样要持久化「刷新到哪」与「当前未完成的聚合」**。
4. **通知模式要有两种：当前值胜出与逐条转发。** 聚合需要前者，映射需要后者。**合并成一种会导致要么重复要么丢失**。
5. **流任务级联要有深度限制。** 输出写回表意味着可级联，但也可能成环。**主核若支持「写入触发的连锁动作」（如触发器），必须限制递归深度**。

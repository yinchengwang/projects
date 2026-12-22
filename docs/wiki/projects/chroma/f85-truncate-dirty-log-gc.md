---
project: chroma
feature: truncate-dirty-log-gc
title: TruncateDirtyLog：按成员与游标清理脏日志，而不是截断字节前缀
page_type: feature
schema_version: 2
refs:
  - path: rust/garbage_collector/src/operators/truncate_dirty_log.rs
    symbols: [TruncateDirtyLogOperator, TruncateDirtyLogError, DirtyLogGcOutcome, collect_dirty_logs, collect_member, DIRTY_LOG_GC_CONCURRENCY]
  - path: rust/log/src/grpc_log.rs
    symbols: [dirty_log_members, garbage_collect_phase2_for_dirty_log]
  - path: rust/log-service/src/lib.rs
    symbols: [MarkDirty, DirtyMarker]
  - path: rust/wal3/src/writer.rs
    symbols: [garbage_collection_cutoff, garbage_collect_phase2_update_manifest, garbage_collect_phase3_delete_garbage]
  - path: rust/wal3/src/gc.rs
    symbols: [Garbage, GarbageCollectionState]
---

# TruncateDirtyLog：按成员与游标清理脏日志，而不是截断字节前缀

## 先讲个场景

有一台合拢调度控制台，写来新日志时把自己的“哪些集合有新数据”记在独立流水上。这份流水就是这个特性所说的脏日志。它保存的是调度用的快标签，不是集合正文，也不是另一份可供查询的向量索引。现在控制台重启，临时消息可能早已消失，但对象存储里那几段历史仍在。新进程不会因为上次任务未提交，就把这些旧段一条一条地继续执行。

需要做的事情有两面：一方面，在仍有 owner 的时候定期回收已经不在千年虫日期的旧消息；另一方面，**停掉的 owner 不意味着它的存储对象自动消失**。本页遵循源码中的真实命名：`TruncateDirtyLogOperator` 虽然叫截断，逻辑却不在记录中间找一个字节位置切掉后半段。它检查每个当前成员的独立 WAL3 脏日志，按游标确定可回收边界，再请拥有该日志的 LogService 更新或移除自己清单里的旧引用，成功后再删除被认定的旧对象。

先注一件事：**“截止位置”是保留的位置，不是可删游标的原值。** 下面三图分别展示分段门槛、拥有者控制流，以及清单和对象的不同步，说明为什么崩溃后要删的是已脱离引用的历史段，而不能用新写入覆盖旧尾部。图中偏移是注释用的小整数示例，不是实际故障追踪得到的数字。

<figure class="wiki-viz" data-viz="chroma-dirty-gc-cutoff-ranges" data-kind="curve-plot" data-title="候选位置对分段范围的台阶：保留门槛与块终点的关系"></figure>

## 一句话职责

`TruncateDirtyLogOperator` 枚举当前 `dirty_log_members()` 快照，为每个成员打开名为 `dirty-{member_id}` 的独立日志，用 `GarbageCollector` 的计算阶段找旧段，经该成员自己的第二阶段入口移走引用，最后按边界删除。空成员表直接延迟；无游标、刚加入尚未初始化属于跳过；本成员失败而其余完成，整体报 `PartialFailure`。整个操作处理的是旧调度记录，而不是把活跃脏日志从末尾砍掉。

## 机制是什么

### 成员身份、物理日志和 GC 权限分开

`TruncateDirtyLogOperator` 只有两个字段：`storage: Storage` 和 `logs: Log`。前者用于打开该成员的片段和清单，后者用于拿成员列表以及发出离带操作请求。`run` 忽略空元组输入，从 `logs.dirty_log_members()` 取名字，随后每个名字调用 `collect_member`。因此 operator 不是直接把更新写进 `self.storage`；它为此日志构造的 `GarbageCollector` 退场后，第二阶段参与方由 `logs.garbage_collect_phase2_for_dirty_log(&member_id)` 表示。这一分工是请求跨进程的前提，也是接下来分析权限和故障的出发点。

在 grpc 变体里，成员表来自 `client_assigner.member_ids()`，命令位于 `LogToCollect::DirtyLog(member_id)`。客户端特意使用原始 `LogServiceClient`，按 StatefulSet 的成员 ID 解析服务地址；这条请求并不经集合分配器去找负责某个集合的日志服务器。服务端必须定位到自己那份脏日志，并要求 host 等于 `self.config.my_member_id`。跨成员或该实例未配置 dirty log 会被拒绝。因此，成员表里仍出现一个名字，不等于这个实例现在拥有写任何脏日志清单的权限。

<figure class="wiki-viz" data-viz="chroma-dirty-gc-owners" data-kind="graph-relate" data-title="三份名单不是同一件东西：快照成员、服务拥有者与盘上残留"></figure>

### 不把新发现的对象当作新垃圾

`collect_member` 用 `LogWriterOptions::default()` 和 `LogReaderOptions::default()` 创建 S3 工厂，把脏日志名 `format!("dirty-{member_id}")` 作为独立前缀。`GarbageCollector::open` 对这条日志加载发布器和清单管理器，进入允许 GC 的只读与过期操作。此处打开的目录代表该成员的一整条脏日志；调用之间以 `member_id` 维系身份。打开遇 `UninitializedLog`，视为新成员还没来得及初始化，返回 `Skipped`；其他打开失败继续向上。这段判断位于 getter 之后、创建实际 GC 计划之前，不会把临时实例的空状态填成一个成员。

随后用 `GarbageCollectionOptions::default()` 调用 `garbage_collect_phase1_compute_garbage(&options, None)`。由于这里没有传入 `keep_at_least`，WAL3 自己通过 `garbage_collection_cutoff` 枚举同前缀的游标，以及清单后端的 intrinsic 游标。在各已存在游标的位置中取最小值，也就是最先还未过线的消费位置。若游标集合为空，这里返回 `NoSuchCursor`，而不是“可以删光”；operator 把这一情况转为 `Skipped`。其中每个列出的游标读取得到 `None` 时，底层却会返回 `LogContentionFailure`，并不是一律忽略。不能把它读成“任意枚举失败都静默继续”。

阶段一先尝试从持久化的 `gc/GARBAGE` 接续已有计划，必要时才计算新计划。启用 or 情况下不能仅凭游标最小就推断有一段段已经消失：实际删除还要有持久化计划、清单更新和阶段三验证。脏日志回收复用了已有 WAL3 两阶段握手，没有单独设计一种“截断运算符”去擦表。

### 用节点范围平衡回收量与保护窗口

`LogPosition` 的截止值先由 `garbage_collection_cutoff()` 给出，调用方若提供 `keep_at_least` 则取二者更小者，使更保护的一个生效。阶段一的 `Garbage::new` 检查每个快照和片段范围：区间终点 `limit <= first_to_keep` 归进可拆移的历史对象；跨越门槛的 snapshot 进入替换处理，而非整张丢弃。门槛位于范围右边界时需要注意，不能把它说成“超过了某条记录”就准备删除整个活跃块。`Garbage` 还记录替换后快照及预算的集合校验和 `setsum_to_discard`，由 `Garbage::new` 核对分项与总计平衡。序列片段的编号在相应分支还检查连续性，出现空隙不能解释成少看了几页就可以删。UUID 片段由单独的确定范围语义管理，“存储里有对象”并不等于“这次计划确认它是孤立垃圾”。因此首图按累计计数展示 cutoff 的分段效果，并不表示实际物理对象数。

WAL3 释放已有旧 plan 时还会核对它与当前 manifest 是否仍适用。`garbage_collect_phase1_compute_garbage` 在并发推进导致持久化计划陈旧时有重置和重新计算步骤；超过限定次数返回 `LogContentionFailure`。clean 状态下有内容要回收则生成 `GarbageCollectionState`，其里保存 `(Garbage, ETag)` generation 以及 `collected_uuids` 的正面确认。没有待回收的工作，阶段一返回无状态，外层立即 `Skipped`，不联系 owner。

## 数据结构长什么样

### 回收对象在阶段一返回的，不是一段待写入的新日志

`DirtyLogGcOutcome` 是非公开枚举，只有 `Collected` 和 `Skipped`。它让批量调度在成功和“无事可做”之间保留区分；`PartialFailure { failed, total }` 则是集中在执行的只剩上层能看到的另一种结论。`Log::InMemory` 和 `Log::Sqlite` 的 `dirty_log_members` 是空列表；本地内存并不因为能持有一个 `Log` 就自动能参与集群脏日志清扫。user 请求里给 `InMemory` 的 phase 2 返回 `Ok(())` 也不能看成它能独立完成清单发布。

`GarbageCollector` 同时带片段管理器工厂、清单管理器工厂和打开后的内部写入器。阶段一返回 `Option<GarbageCollectionState>`；有工作则保留这份状态，并把它传给阶段三。内部 `GarbageCollectionState` 包含私有 generation、私有 `collected_uuids` 集合；其中 generation 是共享的计划及 ETag，集合存确认爬取的 UUID 片段。对外 copy 的 `LogWriterOptions` 与包含低层持久状态的 token 只是形状相近；operator 只保存 token，不能自己造一份临时清单代替已经发布的那份。

### 脏流水自己存的是调度元数据

`MarkDirty::mark_dirty` 在脏日志存在时把 `DirtyMarker::MarkDirty` 序列化成 JSON，再通过 `dirty_log.append` 追加。标记包含 `collection_id`、`log_position`、`num_records`、`reinsert_count` 与 `initial_insertion_epoch_us`；其中 `reinsert_count` 由每次追加前递增的调度状态产生，其余位置和数量随入参写入。此路径没有写集合正文。脏日志可被追加和分页，和它“叫日志”并不证明这里可以直接操作任何集合最新版本。

`MarkDirty` 本身持有集合 ID 与 `Option<Arc<dyn LogWriterTrait>>`。后者是写这份 dirty log 句柄的选择项，而非某个分片文件本身。若为空，会记录“asked to mark dirty with no dirty log”，并返回内部错误；任意成员名在名字列表里不代表每一种 LogService 实例都具有写权限。路径格式 `dirty-{hostname}` 的定义在 `dirty_log_path_from_hostname`，`create_s3_factories` 的前缀参数也由 operator 自己组装，不交给业务层定型。路径的字符串相等性因此是成员和回收目录对得上的条件之一。

### GC 的删除指令与成员响应不是同一种数据

分段删除计划可以包含 `fragments_to_drop_start` 与 `fragments_to_drop_limit`，是存储前缀中序列范围；块 ID 的载体另有 UUID 索引与清理期限。`GarbageCollectionState::from_manifest_and_garbage` 只在此时 manifest 仍列片段的情况下，按 `f.limit <= garbage.first_to_keep` 提取 UUID；其注释与结构有意区分后续可确认撇除的集合和期间扫描到的孤立对象，而不是将任意存储对象列入 `collected_uuids`。下方图三用小整数范围解释拒绝删除的条件；真实 UUID 并不按这些整数连线 ≤ 来连续排列，也不应据此估算实际占用。

Operator 的 `collect_dirty_logs` 为每个当前成员名字创建并发 job；同类型不同成员的文件布局和取消边界并不共享结果变量。`succeeded`、`skipped`、`failed` 是主循环当次的三个独立计数；`total` 来自开始时的名字数。这里没有必要把所有结果转换成布尔成功值：丢掉跳过的原因，就无法从报告推导“服务没加到当前表”与“已有成员没有游标”是不一样的状态。

## 怎么实现的

### `succeeded` 只由最后一次删除调用成功给出

在 `collect_member` 中，阶段一返回 `Some(gc_state)` 后，代码先 `phase2.await?`，然后才把同一个 `gc_state` 交给 `writer.garbage_collect_phase3_delete_garbage`。因此阶段二的 `Collected` 在中文事实下可以表述成“两阶段调用返回成功”：阶段二只发一次本地成员 RPC，阶段三是 GC writer 实际发出删除。阶段二失败时根本不会进入这个 match。第三阶段若收到 `NoSuchCursor`，又被视为这一成员本轮跳过，而非已删或整个批量失败。值得注意的是该操作不持有一个覆盖分页与检查的全局事务锁；其他执行失败的语义还是各阶段自己的结果。

阶段三也不信任前一个返回值本身。`writer.rs` 会用 `gc_state.generation` 检查已安装的计划与 ETag、重读当前垃圾计划，并调用 `garbage_is_applied` 读取持久化清单。判定要求 `manifest.oldest_timestamp()` 至少达到待清理边界，且计划里的待移除快照路径不再出现在当前清单中；由 `garbage_is_applied` 检查而非把“清单更新成功”的返回当成充分凭据。然后序列路径分 100 条为批进行删，UUID 还按该计划的确认集合和 grace 期限进行候选过滤。返回 `Collected` 前还会重置这份 generation 的 GARBAGE；写入错误不是一个自动恢复已完成删除的操作。

这也纠正了一种容易想象但不存在的实现：索引“最后写入偏移”，把尾部截去，再把新数据接上去。代码使用 `garbage_collect_phase1_compute_garbage` 的复制、校验和清单替换步骤，没有给脏日志维护一条裸的 byte truncate 指针。WAL3 自己还有 `writer.garbage_collect` 的串行编排；本 operator 不调用这条快捷入口，因为它必须把 owner 的 phase 2 插进第一和第三阶段之间。

<figure class="wiki-viz" data-viz="chroma-dirty-gc-state-diff" data-kind="state-diff" data-title="同一套三段脏日志：失败、引用更新、残留删除和成功的状态差异"></figure>

## 一次操作里数据怎么变

初始状态是 `GarbageCollector` 周期的末段：先完成普通集合的 GC 和数据库删除统计，再调用 `truncate_dirty_log(ctx)`，派发 `TruncateDirtyLogOperator`。日志组件里有服务引用的 storage 与 logs；不等于这轮准备修改集合元数据。调度端的执行结果 `Handler<TaskResult<TruncateDirtyLogOutput, TruncateDirtyLogError>>` 若出现错误只记日志。周期完成报告是普通 collection job 统计和数据库删除的数量；这个清理在末尾另行派发，没有把它作为增加一个 collection job 来计分。

启动一轮任务时，`run` 先取一份成员名字，再由 `collect_dirty_logs` 用 `stream::iter` 和 `buffer_unordered(DIRTY_LOG_GC_CONCURRENCY)` 限制最多同时 10 个成员；不会因一个成员返回 err 立刻丢掉其他成员尚未完成的返回。每个 worker 执行 `collect_member`，并向 `logs` 发出该成员的 phase 2。每个成员在打开时持有固定的计划令牌，正常推进后持久化 manifest 不再包含该范围的旧根，旧段随后成为候选删除对象，最后 GARBAGE 被相应清理。所以先移除旧引用、再删除脱离引用的对象；不把未提交的旧消息伪装成应重放的用户尾记录。

完成状态是每份 job 落入 Collected、Skipped 或 failed 之一。若有失败，所有独立任务的结果被排干，最后汇总 `PartialFailure { failed, total }`；成功的同轮成员不会因为另一个成员失败被回滚。每个成员沿用的令牌绑定了计算时的计划与版本；它并不是下一轮可以随便拿来的永久删除权。连续重试由下一次 GC 或同一成员老的有效恢复路径决定；本轮没有按 storage 列举把旧成员找回 owner 表。一次返回的成功只表示该成员进入了操作者定义的收集分支，不能代替管理员实际检查对象列表；残留的调度数据另有写入者将其消费或标清的责任。上面的图三仅用一个已计算计划、阈值和目标段展示为何阶段二返回之前与之后，持久化对象和引用关系不能画成同一个开关。

## 关键取舍

选择独立脏日志加当前成员列表，而不是把调度摘要塞回集合正文。写脏标记的成本不至于改变日志有效数据，读取看见的集合数据仍归于普通日志和段的版本；代价是回收要理解独立前缀、所属成员和两条层级不同的日志事务。一个停掉的成员保留了它的名字和对象，却不一定在成员表里，系统接受延迟清理而非猜测谁能替代它。并发上限是每次执行在途任务数，实际成员执行还受各自存储操作约束，不能误述为全局存储连接总量或各个成员的瞬时负载值。各成员使用同一操作者的并发池，失败一个的观测不撤销已开始的其他调用。记录进度与下一次调度的决定分开处理，不在这个清理任务里顺延普通集合的合拢任务。存储连接上限、所有租户共用的一份固定吞吐或最终并发单成员数量。

按位置范围删而非逐条重写，是利用不可变片段边界让读路径和维护角色分开。边界越靠后，能确定可删的完整旧范围越多，但必须保留跨越门槛的快照或片段支撑消费者；边界由游标最小值，而不是“尽量尽快释放”单独决定。并发推进会让旧计划失效，因此 generation 与 ETag 校验会增加协调步骤；它避免只凭一次 RPC 成功便删除仍有引用的资源。两图没有实测吞吐，不据形状推断固定秒级延迟或加速倍数。

## 边界与常见误解

- **没有消费边界时不会删光。** `NoSuchCursor` 让成员跳过；成员表空时延迟处理。已不存在的成员不能靠盘上残留找回 owner。它不处理未提交业务回滚，也不把真实对象作字节区间截断。跳过不是磁盘已经空的证明。
- **`PartialFailure` 记的是失败的成员数。** 不等于失败对象数或错误条数，也不等于 `total - succeeded`，因为另有 `Skipped`。失败不取消别的成员或回滚已成功的清理；删除批中可能有部分路径消失，因此仍有重试或再次回收的需要，不能把 Err 当做什么都没删。
- **`Collected` 只说明操作流程进入成功分支。** 第三阶段先以 generation 和 `garbage_is_applied` 复核清单，再进行批量删除并重置计划。`uuid_grace_period_secs` 保护未确认归入本计划的异常孤儿；确认旧片段与孤儿的删除条件各自独立。这两个状态也不能替代后续维护的责任。清理范围之外的控制对象、实时写入及完整业务恢复不在该算子职责内；跳过也不能证明这些对象已经为空；因此不把延迟调度和清理完成混淆，也不以某次列表为空代替每个存储路径的证明。

## 源码落点

- [truncate_dirty_log.rs](<D:/opensource-repos/vector/chroma/rust/garbage_collector/src/operators/truncate_dirty_log.rs>)：操作者字段和结果分类、名字快照并发封装、`collect_member` 的两阶段调用方与故障处理；末尾测试包含成员缺口的精确枚举、失败仍等待其余任务、阶段二失败不进入阶段的盘上前后比较。
- [grpc_log.rs](<D:/opensource-repos/vector/chroma/rust/log/src/grpc_log.rs>)：`dirty_log_members` 取当前客户端成员身份，第二阶段按成员跑 raw gRPC，`DirtyLog` 字段标出对象。
- [log.rs](<D:/opensource-repos/vector/chroma/rust/log/src/log.rs>)：统一入口按后端分派，内存模式只提供空成员表与本地占位行为，不能外推为分布式回收。
- [lib.rs](<D:/opensource-repos/vector/chroma/rust/log-service/src/lib.rs>)：`MarkDirty` 造成独立的写句柄；服务端 phase 2 验证为本机成员拥有的脏日志才更新 manifest。
- [writer.rs](<D:/opensource-repos/vector/chroma/rust/wal3/src/writer.rs>)：`garbage_collection_cutoff`、阶段一计划与阶段三逐层核验和删除；[gc.rs](<D:/opensource-repos/vector/chroma/rust/wal3/src/gc.rs>) 定义范围模型及状态令牌。`garbage_collector_component.rs` 的 `truncate_dirty_log` 展示调用时机和只记录任务错误的结果处理。

## 参考

- [Chroma 仓库](<https://github.com/chroma-core/chroma/>)：源码仓根；以下定位都指向其 Rust 子系统实现。
- [WAL3 工作日志回收入口](<https://github.com/chroma-core/chroma/blob/main/rust/wal3/src/writer.rs>)：按顺序执行 GC 各阶段；脏日志操作者则插入跨进程更新的控制。
- [GarbageCollector 的任务调度与结果处理](<D:/opensource-repos/vector/chroma/rust/garbage_collector/src/garbage_collector_component.rs>)：调度器派发的周期点与一次运行工序顺序。
- [WAL3 分段计算入口](<D:/opensource-repos/vector/chroma/rust/wal3/src/gc.rs>)：`Garbage::new` 从取阈值到最后平衡和回填的顺序。本页分段曲线是其机制示意，不把展示的小整数当成生产日志。
- [日志回收组件](<D:/opensource-repos/vector/chroma/rust/garbage_collector/src/garbage_collector_component.rs>)：周期任务派发与结果记录。
- [WAL3 GC 状态接口](<D:/opensource-repos/vector/chroma/rust/wal3/src/interfaces/s3/manifest_manager.rs>)：`garbage_is_applied`、计划应用与读盘验证。

## 与主核 / AI 的关系

主核的 WAL 与目录主要围绕本地事务、页缓冲和持久化，本页的跨成员清扫是 Chroma 分布式日志服务调度的一笔后台维护：它决定哪些控制平面旧消息还需存在，并不会因此改变用户向量查询返回的集合对象。数据库主核也可借鉴“先更换可读清单，再清除失去引用的旧材料”的思路，但不应由此推导主核已经实现现行分布式脏标记、成员权限或 WAL3 的 ETag 授权接口。召回质量与模型能力并不是这一功能的评价指标；它保护的是控制记录和恢复状态，留下可控的磁盘回收，而非以截断新写入来换空间。

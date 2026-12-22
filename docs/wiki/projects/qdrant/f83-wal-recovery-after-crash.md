---
project: qdrant
feature: wal-recovery-after-crash
title: WAL 恢复：崩溃后按序重演增量，靠版本守卫挡住重复效果
page_type: feature
schema_version: 2
refs:
  - path: lib/collection/src/shards/local_shard/mod.rs
    symbols: [LocalShard, load, load_from_wal]
  - path: lib/shard/src/wal.rs
    symbols: [SerdeWal, read_raw_record, read_range, ack]
  - path: lib/collection/src/collection_manager/collection_updater.rs
    symbols: [CollectionUpdater, replay, apply, handle_update_result]
  - path: lib/shard/src/update/points/upsert.rs
    symbols: [upsert_points_impl]
  - path: lib/segment/src/segment/segment_ops.rs
    symbols: [handle_point_version, handle_segment_version, bump_segment_version]
  - path: lib/collection/src/update_workers/flush_workers.rs
    symbols: [flush_worker_internal, wal_ack_version, flush_segments]
  - path: lib/collection/src/update_workers/applied_seq.rs
    symbols: [AppliedSeqHandler, op_num_upper_bound]
  - path: lib/collection/src/wal_delta.rs
    symbols: [RecoverableWal, lock_and_write]
---

# WAL 恢复：崩溃后按序重演增量，靠版本守卫挡住重复效果

## 先讲个场景

进程在写入后崩溃，重启后能读到的向量段并不一定包含最后几秒的更新。磁盘上的点目录、payload 和向量存储之间可能已经形成一份一致的旧快照；同一分片的 WAL 里却还保留着更新、删除、重建索引等操作的完整前缀。恢复需要让这些操作依次重新生效，又不能把已经落盘的更新再加一次，也不能把后来删掉的点复活。`LocalShard::load` 在完成段和后台 worker 的装配后调用 `load_from_wal`，解决的就是这段从“部分持久化”到“可服务状态”的间隔。

它不是一个简单的“重放所有记录再清空 WAL”程序。哪些日志还没被持久层反映，通常不靠一张单独的全局完成表，而要由每一条操作经过的段、持有的版本和写入路径来回答。与此同时，日志尾部有损坏、操作遇到缺失点、瞬时刷盘失败时，恢复究竟停下、跳过还是重做，都要看具体错误。要理解为什么同一份日志有时可以做两遍，先把“记录存在”和“效果存在”拆开看。

## 一句话职责

`load_from_wal` 从 `SerdeWal` 读出一段**绝对操作号有序的更新序列**，逐条用 `CollectionUpdater::replay` 推入内存中的段；已有更高版本的结果由守卫拒绝重做，尚未生效的更新被补上。读到无法解码的记录会返回错误。持久化的新段与刷盘确认稍后才使旧 WAL 可以安全回收。

## 机制是什么

恢复的输入来自两个持久化面，而不是“只读 WAL”或“只读段”之一。段目录和 WAL 文件都还在，`LocalShard::load` 先构建对象：读取集合配置、创建或恢复各段、装配更新与刷盘 worker，然后才调用 `load_from_wal`。普通路径在这个调用结束前不把分片公开为可以处理的完整状态；如果 `load_from_wal` 失败，上层拿不到按正常路径构造成功的分片。有些优化器配置允许将已经应用的一截跳过、把后面的队列尾巴交给 worker，这属于特定的恢复路径，后文单独区分。

第一条规则是**只回放现场还存在且需要回放的窗口**。`SerdeWal::new` 会尝试读取 `first-index`，其中记录过的 `ack_index` 与磁盘 WAL 的首尾打交；实时可能存在 ack 了却没有删掉每一个旧字节的段。因此 `first_index()` 是逻辑视图，不是操作系统把某些数据文件彻底清空的意思。`load_from_wal` 用 `from = wal.first_index()` 和 `last_wal_index = from + wal.len(false)` 界定扫描区间，避免每次启动从已经不再保留的历史开头再做。后文还会看到，某些推送给 worker 的条目继续留在日志里，因此“扫描结束”不是“日志可以直接删掉”。

第二条规则是**同一条操作的效果由版本保证幂等**。`CollectionUpdater::update` 与 `replay` 最终都进入 `apply`，区别是传入的 `replay` 标志；后者只影响错误和相关处理，不暗中把操作变成另一个类型。段中的 `handle_segment_version` 与 `handle_point_version` 判断当前版本是否更高。对更高的情况，不执行闭包，也不重复创建索引或增长版本。版本是判断“这次更新会改变服务所见结果吗”的依据之一，不是“这个文件中的字节是否装入过内存”的事实记录。

第三条规则是**版本、点数、提交持久化是三套不同的问题**。同一个逻辑事务的一次 Upsert 批可以返回受影响的点数量；重放可能有部分点因高低版本而被拒绝，因此返回的点数可以更小甚至为零。这不必然表示失败，也不意味着 WAL 丢了一行。只有某个操作改变了真正的段状态，后续段刷盘确认才能向前推进；已经可读但尚未刷盘的数据仍然不能作为删除其 WAL 的充分条件。

第四条规则是**坏数据与乐观重试不能混成“忽略错误”**。`Segment::open` 扫描文件时如果尾部记录不完整或 CRC 不匹配，会把有效索引停在最后一个成功接受项；那条坏尾不会形成 `SerdeWal` 的条目，也不会拿到此处的 `op_num`。若能读到索引里的数据，但 CBOR 解码失败，或层内遇到需要上报的服务错误、内存不足，那么普通恢复不会把它当作“本来就没有做过的操作”继续跑。至于某个已经成功应用的操作后来遇到的 NotFound，`replay` 和 `handle_update_result` 会有特定解释，和日志整体无法读取不同。

## 数据结构长什么样

先看恢复过程中的“绝对号、槽位、位置”三层。WAL 的外部身份是由 `open_segment_start_index` 与 `closed_segments` 连续编排出的 `u64` 序号。`SerdeWal::read_range` 接收一个 `Range<u64>`，迭代返回 `(idx, R)`，这里 `R` 在本地分片是 `OperationWithClockTag`；操作编号就是第一个元素，隐藏的字节长度还有另一自然返回路径。`read_raw_record` 只返回携带 CBOR `Vec<u8>` 的包装，worker 可随后调用 `deserialize()`。`op_num` 不是普通点的内存偏移，后者只在当前段内定位点哈希表里的条目。

`load_from_wal` 内的进度模型有一段容易误读：它算出 `from` 和 `last_wal_index`，`wal_entries_to_replay = to - from`，然后才处理每条 `entry`。`to` 通常就是日志可打开范围末端；当特殊优化的 `op_num_upper_bound` 分支有效或被更新队列缓冲挤到上限以下，这一轮就只同步做到 `to`，其余项编排到 worker 队列。`for` 循环中没有一处把当前成功条目写进一份“已恢复”位图作为唯一凭据。它仍依赖 `SerdeWal` 本地索引之日起持续存在的进度，和每次进入应用时选择的段版本。

`OperationWithClockTag` 是操作本体与可选 `clock_tag` 的包。恢复循环取到后先推进 `newest_clocks`，让之后的重做不会被误认为从未见过这个时钟。它同时维护一个 `valid_vector_names` 集合，初始取自当今配置里可见的命名向量，回放历史 `CreateVectorName` 时再把这个名字加入，后续操作只保留当前集合里的名字。这一筛选是显式历史语义：在 WAL 后面出现过“创建过、使用过、后来删除”的命名向量，重做不能只用最后的配置当作每一个历史时刻的配置。

`CollectionUpdater::apply` 在里层先取得更新操作锁和段更新锁；它会按操作种类转到 `process_point_operation`、向量操作、payload、字段索引或命名向量流程，再在结束后调用 `handle_update_result` 记录瞬态错误。段操作中，`self.version` 是当前实例的整体版本，`id_tracker.internal_version(offset)` 是个别点的版本，不存在依赖一个外部任务进度条。`bump_segment_version` 取 `max(op_num, 当前版本)`，保证短暂重放一个较旧操作不会降低整体水位。点的成功写入可以在 `handle_point_version` 后设置内部版本，将其绑定到具体布局。

另外两张结构决定何时敢删日志：`AppliedSeqHandler` 有内存 `op_num`、定期落盘的文件以及 `APPLIED_SEQ_SAVE_INTERVAL`。它的 `op_num_upper_bound` 会加上保持窗口，让特殊优化路径知道哪一段可以交给队列；它是重演路由的上界，不是已持久确认数。`segments.failed_operation: BTreeSet<SeqNumberType>` 记录有瞬时失败的号。`wal_ack_version` 取 `confirmed_version` 与最小 pin 之前的版本，把持久化进度变成可安全 acknowledge 的版本。恢复本身与这三个量的角色不同：恢复负责造状态，段刷和 pin 负责给出删除许可。

## 怎么实现的

### 第一步：把段和后台路径装配成可更新分片

`LocalShard::load` 从配置和磁盘路径着手，读取 WAL 与段目录，加载持久化的段、载荷索引配置等；若没有可追加段就创建，最后对持有器执行 `build`。`LocalShard::new` 将持有的 WAL 也包装为 `RecoverableWal`，连接时钟状态，初始化 `update_sender`，并通过 `update_handler.run_workers` 启动更新与刷盘 worker。随后 `load_from_wal` 才调用回放。这意味着应用层的路径、后台刷盘和时钟状态已经存在：重放不是脱离服务再手写一份点文件，而是把同一个内存对象推进到正确位置。

### 第二步：选范围，知道哪些日志“在扫描里不一定已保留”

`load_from_wal` 持锁读取 `wal.first_index()` 与可用长度，并使用 `newest_clocks` 共同锁住相关状态，防止它读取时另一内容改变。处理窗口的默认起点、终点由这段逻辑产生。一个陈旧但持久化的 `applied_seq` 可能早于当前 `first_index`，所以代码先取 `max(to, from)`，并用 `min(to, last_wal_index)` 包住终点。这种夹区间是对日志已回收窗口的保护，不是绕过状态确认；如果起点已是此刻可保留的最小号，就不能向已经删掉的地方补写记录。

### 第三步：把普通路径和特殊优化路径分开

当当前有效配置的 `prevent_unoptimized` 为假，不使用 `applied_seq_handler.op_num_upper_bound()`，因此 `to` 会覆盖可读日志，`load_from_wal` 在这里是同步回放。源码解释这个选择的原因：若旧前缀进入队列，分片可能在已经确认过的操作尚未追上时开放读，读者会先看到中途缩放的结果。仅当 `prevent_unoptimized` 生效，它才结合未完成优化、延迟点、完成度和队列容量决定小尾部。`queue.max_capacity()` 与本地计算限制并用，避免发送超过缓冲能承量的条目；此时既要保持范围计算结果 `to <= last_wal_index`，也要知道窗口里留了多少未交给 worker 的操作。

### 第四步：读取、推进时钟并过滤已失效的向量名

无论是正常全量还是留在同步区间的条目，读取都从 `wal.read_range(from..to)` 开始。不可读取的槽位和反序列化失败都由 `SerdeWal::read_range` 变成错误，当前恢复函数 `map_err` 将其作为服务错误返回。通过的条目先推进 `newest_clocks`，检查历史的 `created_vector_name()` 并更新 `valid_vector_names`，再调用 `retain_vector_names` 把已经过时的命名从这次重放中移除，然后才调用 `CollectionUpdater::replay`。同号、同序的这一遍先于调用，意味着有效性和时钟演化是同一次迭代的局部步骤。

### 第五步：进入全段应用锁，处理各种操作

`CollectionUpdater::replay` 在 `apply` 内通过 `block_in_place` 调用段操作。它先取得 `update_operation_lock` 的写锁、更新 tracker、段持有器的更新锁，再拿到只读持有器保护当前段。这个嵌套顺序与实时更新共用，防止优化器在重放操作中途把正在修改的段移出持有器。根据 `CollectionUpdateOperations` 的标签，点操作进入 `process_point_operation`；其空 Upsert 或空原始 Upsert 会通过 `bump_max_segment_version_overwrite` 占一个已处理的版本。向量、载荷、字段索引等走各自分支，而不是在这些分支里一概退出。

### 第六步：高版本挡住重做，实际路径可选不同落点

`handle_segment_version` 判断 `version.unwrap_or(0) > op_num`，成立时不调用传入的写操作闭包；相反则执行，再 `bump_segment_version(op_num)`。`handle_point_version` 先查已有内部偏移的 `internal_version`，如果存在且比此次更大，就直接返回未执行；执行完才更新点版本与段版本。Upsert 在外层按点 ID 分块调用 `apply_points_with_conditional_replace`，找到可作用的位置或生成新的写入；未被原位置覆盖的新点走“可追加段中的未命中集合”。这既允许已经存在于其他段的点被删除或移动，也避免把同一 id 的所有旧副本都当作有效结果。

### 第七步：理解为什么不必记录“每个点恰好执行一次”

一个点可能先插入可追加段，而后随优化或更新被换入新段，读侧再依据版本来隐藏过期副本。旧段的版本挡不住属于另一批点、局部版本更低的新操作，否则恢复会在任何一条高水位操作之后停止更新旧点。因此版本检查必须跟目标结构和具体点联系；不能只拿“持有器里的最大版本”做一次跳过整轮。因为同一 `op_num` 的操作可在多次尝试时遇到不同持久状态，它允许“第一次没生效、第二次生效”或“已有持久结果而跳过”两种情形，而不依赖每个效果自动被去重插件消去。

### 第八步：区分操作失败和日志不可读

对 `CollectionUpdater::replay` 的返回：`CollectionError::ServiceError` 与 `CollectionError::OutOfMemory` 被 `load_from_wal` 作为错误上抛；典型 NotFound 另按恢复路径记录。`handle_update_result` 对可重试的瞬态错误在 `segments.failed_operation` 留下 `op_num`，成功后会移除该号；`replay` 中 `is_missing_point()` 的单种错误按缺失旧点处理。可见“接着试下一个号”是错误归集，不代表整段已经成功；真正能上报的段版本还受失败序号阻挡。

### 第九步：只在需要时把尾部交给后台更新队列

特殊尾部排在同步期间之后。代码先再次遍历 `to..last_wal_index` 的条目，记录成功解出的时钟，把解码错误写日志而不让这一时钟推进的旁路扫一遍就中止；然后以 `operation: None` 构造 `UpdateSignal::Operation`，将每个 `op_num` 送往更新通道。worker 收到后用 `read_raw_record(op_num)` 解码操作，再进入相同应用核心。由于尾部未在 `load_from_wal` 返回前同步做完，而源注释说明这类路径是特定的延迟点优化策略，不能把它描述成所有分片的通用重启完成过程。

### 第十步：恢复后的日志回收由独立持久性决定

全量回放结束，`load_from_wal` 返回，说明有效扫描路径已经应用过，不是将所有循环后内存字段直接变成“可随意删除”的开关。后台 `flush_worker_internal` 先 WAL 刷盘、再刷段，得到当前可用已刷版本；成功返回的值与瞬时错误集合的最小值形成 `confirmed_version`，再受 `WalAckPins` 调节。`SerdeWal::ack` 走 `Wal::prefix_truncate`，持久化 `first-index`。因此坏尾打开时截掉的是什么、坏解码在读取时怎样终止、全量完毕之后能删哪些 WAL，是三个可在源码中分开验证的阶段。

## 一次操作里数据怎么变

确认 `to` 后，恢复从日志读取的起点 `from` 到终点 `to` 做一个半开区间。以版本 4 的持久快照为现场，内存里可能有版本 5 的效果尚未落盘，WAL 保留到 6。第一条再次看到存储已经有 4 或更高版本：版本守卫让这一操作不改变结果，而不是重新写点。第二条不一定被所有段拒绝，因为它可能作用于另一批点或另一段；它若确实已应用就会返回未执行，否则把正文按同一 `op_num` 写入当前可写结构。第三条若为删除，会经过删除自己的定位与规则；若是新增，则不能因为别的段有更高的号而自动放弃。这样重放发生在多个段、多个点之间，最终读取的是归并后的当前版本。

如果执行到第二条时再次掉电，内存中真正尚未刷入的部分会消失，由既有持久化版本确认的前一阶段不会跟着消失。下次启动从当前可读日志很早的起点重做，会见到已经落盘的重复效果并拒绝，也没有捷径通过这一次尝试便让全部旧项失效。恢复器的合法性建立在“同一更新在相同的当前状态下应用语义不变”上，而不是自动将任何可重复调用都当成幂等：比如基于内存的随机数或自增器在没有版本和重试策略时不能冒充可重放。WAL 回放在这里调用的是格式化的操作类型，点、向量和载荷修改都有实际可执行的版本规则，才能安全多次读取同一前缀。

这个操作循环处理的是 WAL 内可读的条目，不是所有磁盘损坏都能靠重来修复。记录的完整帧、段头、连续索引确定哪些操作有进入资格。恢复不能随意把不在索引里的尾部接回，也不应该丢掉先前有效条目并全量重写段来掩盖读错误。遇到错误就区分停止与继续能保证哪些既有前缀有依据，但并不是设计了一个自动修复所有坏盘的修复器。

版本和点级版本使用同一个操作号空间，却各有归属。它们在聚合当前值时有不同职责，不能互相代替。删除后点可能已不在当前表，由历史旧值重做的删除、优化后一条点被换到另一段等活动，都说明必须理解所持点的状态，而不能根据总量做一个永久已应用标记。版本号检查也并非检查当前字段值的相等；相同数值但不同标记、来源或载荷也可有不同意义。如果重复执行已经落到同一段，`internal_version` 和段级版本可让写入掠过；若它落在另一段的可替换布局，点自身版本仍必须跟点走。不能只认点 ID 相同就保证未改变，因为配置、载荷模式、写入目标的大小和优化布局都会改变一个点所在的结构。文件里丢失一条带有效校验的更新，不会由重放自动补成空操作；恢复保留每个有效操作的分派类型，即使同号重试时不产生任何新的效果。

在两个检查之后，应用核心还要完成选择落点、将未命中的点写入可追加段或处理新写入、以及提交版本的过程。某条操作是否产生可回收的持久效果，要查看这些过程的返回和后续刷盘，而非单看它被循环 “访问”多少次。恢复成功不等于已经实现某种严格的线性化点；它只保证顺序重演和读视图、崩溃窗口之间的恢复关系。例如两线程在执行期间观察不同的版本，不能用来质疑日志顺序；恢复路径开始时使用的是按序列号安排的更新，并没有让所有分片同时切换。优化和刷盘可以并行，但最终清理仍回读段确认与 pin 这两个约束。

理解版本、读视图和持久存储三个状态的关系，可避免一个错误的恢复算法：开头先算出日志最大号 `M`，把每个小于 `M` 的条目都称作已完成；或者干脆把所有点与日志里出现的点作并集。这在前者的反例是点 A 已经落到较新版本，而点 B 只有旧版本；后者的反例是旧点被真实删除，和它待执行的更新不能混为一谈。要逐条应用版本语义、读视图归并后再判断日志是否还必要，而不是从一份摘要传回同样大小的整数便给所有对象同时加锁。

落盘并不属于恢复循环里的“成功闭包”。在普通路径里，返回前日志已走完是合理的，但返回不代表所有修改都已经刷到磁盘；这时只能凭内存段版本说哪条结果当前生效。后台 `flush` 成功再让确认向前。因此两种很相似的“重启后没有重新执行某条日志”可能来源不同：一是它已被版本守卫拒绝，因为它已经生效；二是日志窗口真的删了那条，因为段刷已将它确认。分析方法时不要把这两种来源缩成同一个“已执行”状态。

## 关键取舍

**按操作处理，不把一段日志打包成单个事务。** 单个 upsert 批里的点可以按内部版本设置部分结果，而后续不同号操作又依次覆盖它们。按 WAL 顺序进入段的状态后，读侧能把各段可见版本组合起来；代价是任何一步失败都可能导致部分已有修改，服务的重启、回收又依赖版本与刷盘进度，而不是保证全或无的隔离。

**保留多版本业务模型，用少量记录替代一个庞大的操作覆盖表。** 对同一 op 的多次恢复尝试不需要外面再记“已见这个 op”这样的永久历史。段随时间更新的版本本身能挡住重复，但必须保证它写入的是同一个语义版本、同样能识别更新前后移出的副本。没有这些约束，重复日志执行本身不会神奇地使非幂等操作幂等。

**按显式错误类型，而不是所有错误同一种结局。** 无法读、不能验 CBOR、瞬时 IO 错误、按 id 找不到旧点，送到服务层的含义不同。把这些切开可在恢复时保留仍然有效的解释：有些失败应阻止分片可用，有些只阻止后跳确认，有些属于重放历史条件下的正常现象。

**有选择性队列尾部，而不是总让启动被全部重放占满。** 优化器要求延迟点可读的配置，允许部分条目由现有 worker 追平；普通路径宁愿同步等完全部前缀，以免对外宣布 ready 时读到的结果是缩小的中间状态。代价是启动耗时随待重放的有效日志增长；收益是读路径无需假设恢复与请求并发交错。

## 边界与常见误解

- **坏尾不等于可解码的坏记录。** 底层扫描保留已通过校验的连续前缀；如果后缀帧未完整，扫描可停在最后有效项。能拿到槽位却无法 CBOR 解码则走读取错误路径；不能为启动而把未知损坏当作成功结算。
- **日志重演不等于物理回收。** 普通路径在返回前应用可读前缀，某些高版本操作被拒绝也不会回退水位；后台刷盘确认与 pin 共同决定回收，不能从“能查询”直接推导为“WAL 已删除”。
- **宽容 NotFound 不等于忽略故障。** 对已经删除旧点的历史更新可能与服务故障、内存不足和日志解码错误有不同归宿；继续遍历不意味着失败已成功，刷盘返回和失败序号仍约束确认。
- **可读前缀的历史有效性由事件顺序决定。** 后续创建并删除的命名向量不能在重演早先操作时就消失；恢复循环随记录更新可见名字，再过滤本次操作，不能直接套用启动时的最终配置。
- **后台追平只针对特定优化策略。** 只有允许优化器延迟点的分支才把有限尾部交给 worker，普通恢复读取同步区间。比较恢复完成与否，要看适用的配置、已刷水位与保留约束，而不是只看日志行数。

## 源码落点

- [本地分片的加载顺序与启动衔接](D:/opensource-repos/vector/qdrant/lib/collection/src/shards/local_shard/mod.rs#L371-L595)：`LocalShard::load` 之后调用 [WAL 恢复入口](D:/opensource-repos/vector/qdrant/lib/collection/src/shards/local_shard/mod.rs#L778-L1095)。先读范围、尾部特殊分支，再回来看报错。
- [类型化读取与确认](D:/opensource-repos/vector/qdrant/lib/shard/src/wal.rs#L108-L180) 和 [ack、前缀截断](D:/opensource-repos/vector/qdrant/lib/shard/src/wal.rs#L210-L239)：发布给恢复的迭代器和回收路径不是同一函数。
- [共用的更新核心与 error 归集](D:/opensource-repos/vector/qdrant/lib/collection/src/collection_manager/collection_updater.rs#L44-L155)：对照 `update`、`replay` 与 `apply`。
- [段级和点级守卫](D:/opensource-repos/vector/qdrant/lib/segment/src/segment/segment_ops.rs#L590-L699)，[Upsert 的点定位与写回](D:/opensource-repos/vector/qdrant/lib/shard/src/update/points/upsert.rs#L200-L253)。
- [刷 WAL、刷段与确认上限](D:/opensource-repos/vector/qdrant/lib/collection/src/update_workers/flush_workers.rs#L20-L132)；[恢复路由上界](D:/opensource-repos/vector/qdrant/lib/collection/src/update_workers/applied_seq.rs#L54-L77)。

## 参考

- [Qdrant 官方：更新、一致性和持久化配置](https://qdrant.tech/documentation/guides/configuration/) 说明用户可配置的写入持久化。
- [Qdrant 官方：源代码仓库](https://github.com/qdrant/qdrant) 便于比对本仓库的 `load_from_wal` 实现与版本变化。

## 与主核 / AI 的关系

对主核来说，恢复不只是一个重做队列，还需要一套独立的“当前构成是谁”的查询：哪些段包含有效前缀，哪些版本还没有被持久确认，失败是否阻止回收。具有可重复应用语义和可解释的版本约束，重启才能既从旧副本继续，又不把读过日志误当作做过全部工作。设计可观测性时应呈现可用的读视图、已持久版本以及阻碍回收的原因；只有“恢复完成”一个标签，没法诊断处理过的内容为什么仍落后于日志。

对 AI 工程，这提示可以从向量库读取的内容存在明确的时间点：召回值、工具调用实际使用了哪版信息、持久知识库是否已经接受这次写入，是三种状态。若让 agent 以读到的新点作为全部副本的完成证明，它可能在一个消费者还停在旧页面时就删掉原始证据。将恢复、可见性和持久确认分层表达，比把冲突隐藏在一个看似全成功的反馈值里更便于核查。


[打开恢复、版本和前后快照的交互图解](_viz/qdrant-wal-recovery-after-crash.html)。



[打开恢复、版本和前后快照的交互图解](_viz/qdrant-wal-recovery-after-crash.html)。



[打开恢复、版本和前后快照的交互图解](_viz/qdrant-wal-recovery-after-crash.html)。


[打开恢复、版本和前后快照的交互图解](_viz/qdrant-wal-recovery-machine.html)。

<figure class="wiki-viz" data-viz="qdrant-wal-recovery-machine" data-kind="step-machine" data-title="WAL 恢复：同步重演、队列尾巴与回收确认"></figure>
<figure class="wiki-viz" data-viz="qdrant-wal-segment-verdict" data-kind="flow-chart" data-title="逐条应用不够：先判定版本，再选择跳过或重演"></figure>
<figure class="wiki-viz" data-viz="qdrant-wal-recovery-diff" data-kind="state-diff" data-title="恢复前后：哪些点、哪些版本、哪份持久状态真的变了"></figure>
<script>window.pageTabs = [[1, 0], [2, 0], [3, 0]];</script>


[打开恢复、版本、前后快照的交互图解](_viz/qdrant-wal-recovery-after-crash.html)。

---
project: qdrant
feature: wal-segment-rotation-and-retention
title: SegmentCreator 与 WAL 轮换：预建空段、只按边界封段，何时才能回收旧记录
page_type: feature
schema_version: 2
refs:
  - path: lib/wal/src/segment_creator.rs
    symbols: [SegmentCreatorV2, create_segments, refill_pending, next]
  - path: lib/wal/src/lib.rs
    symbols: [Wal, WalOptions, OpenSegment, ClosedSegment, retire_open_segment, append, prefix_truncate, truncate, close_segment]
  - path: lib/wal/src/segment.rs
    symbols: [Segment, create, sufficient_capacity, ensure_capacity, append, flush_async]
  - path: lib/shard/src/wal.rs
    symbols: [SerdeWal, new, ack, first_index, last_index, len, set_extended_retention]
  - path: lib/collection/src/update_workers/flush_workers.rs
    symbols: [flush_worker_internal, flush_segments, wal_ack_version]
  - path: lib/collection/src/wal_ack_pin.rs
    symbols: [WalAckPins, WalAckPinGuard]
---

# SegmentCreator 与 WAL 轮换：先备空段再封段，回收由确认许可决定

## 先讲个场景

一条持续有写入的分片，日志会从几条记录积累到当前文件装不下。观察磁盘上的目录，可能同时看见可写的 `open-` 文件、带起始序号的 `closed-` 文件，以及已经预先分好空间却还没有收到记录的空文件。追加者想的是“下一条在哪儿写”；回收者想的是“最前面哪些文件可以删”。两者是相互制约却不在同一处的责任。拿到空段不代表可以删旧段；准备新文件也不表示旧段已经完成封存和刷盘。一次写入成功只改变某条记录所在的容器，后台刷盘、确认和回收还要分别发生。日志占用曲线短期上升，并不表示有未记录的更新被写入空文件；确认起点移动，也不表示旧字节立刻消失。理解这三个边界，才能把普通操作延迟、后台工作量与磁盘持久性放在同一张图里看，而不是凭现有目录猜它们是否发生。

## 一句话职责

`SegmentCreatorV2` 在后台准备有编号的 `open-` 空段，供 `Wal` 快速取用；`Wal::append` 在记录放不下且当前段非空时调用 `retire_open_segment`，先将旧段改名为 `closed-` 再换入新段。`SerdeWal::ack` 把持久层已允许放弃的前缀转为 `prefix_truncate`，后者按段和保留个数删整份旧文件，而不是逐条回收。

## 机制是什么

**容量是文件初始大小，不是剩余可写的空闲字节数。** `WalOptions` 把 `segment_capacity` 与 `segment_queue_len` 分开，另用 `retain_closed` 控制封段后的文件保留。`Segment::create` 将容量按八字节向下对齐，容量至少容纳文件头，给文件设定大小并映射。`Segment` 中 `mmap` 提供可见存储，`index` 记已接纳项的偏移与长度，`crc` 和 `flush_offset` 各记校验及刷盘边界。未写满的保留字节与预建段不是同一种浪费：前者属于已经分配、正在使用的那份文件，后者属于为了及时交接而提前建好的文件。

**追加阈值检查的是这一条能否放下，而非仅仅“下一条就封段”。** `sufficient_capacity` 接收当前项的长度。若放不下、当前段也非空，先封段；换了段仍放不下时，`ensure_capacity` 再扩大新段到本次记录能容纳的尺寸。所以 `segment_capacity` 是通常的满段触发线，不是任何一笔记录都不能超越的硬上限。`append` 返回序号等于当前写段起始序号加段内返回的槽位号；最后一个追加动作在同一记录上完成，无须复制已分配空间。

**预建解决等待，不建立提交关系。** `create_segments` 从 `start_id` 沿着编号生成队列长度的文件，写到 `path.join("open-{segment_id}")`，每份用 `Segment::create` 初始化为仅有文件头的空段。备份好后由 `refill_pending` 接到 `pending_segments`。`next` 先收取后台已经备好的空段，再从队首交给调用者，随后 `schedule_creation` 触发补充。`segment_queue_len` 传入零仍被抬到至少一；线程忙且还没交完时不重开另一个。空段不是有了就可回收的日志：它还没拥有更新，不会参与确认。

**磁盘上的角色由名字与内容共同决定。** `open-` 后缀是编号 `id`，不是记录序号；`closed-` 后缀用 `start_index`，是该段第一条记录的逻辑号。关闭做的是 `Segment::rename` 到 `closed-{start_index}`，打印关闭事件并调用 `close`。在目录 rename 持久化与事件发生之间可能有崩溃，所以下次打开并不把文件名当作唯一真相。`open_dir_entry` 解析文件种类，扫描中多个非空 `open-` 还会被重新编为关闭段序列，空段留作可复用候选。这与保留在内存中的处理避免把系统崩溃想象为每一步都恰好原子完成。

**回收许可与空间删除是两件事。** `flush_worker_internal` 刷 WAL，再取得 `applied_op_num`，调用 `flush_segments`；后者投入 `flush_all_up_to` 并将段返回版本与失败序号取较小者约束确认。随后还有 `WalAckPins`，`wal_ack_version` 用最低 pin 减一约束确认，最低 pin 若为零就完全不许确认。只有拿到可用确认才调用 `ack`。因此单看 `SegmentCreatorV2::next` 或 WAL 文件满，不能推出“旧段中的记录都已被段吸收”；`ack` 与 `prefix_truncate` 也只在传入确认允许的边界工作。

## 数据结构长什么样

把三种位置尺度分开，就能读目录中相互交错的数字。第一层是记录序号，范围由 `Wal::first_index` 与 `num_entries` 给出。第二层是把记录范围映射到已关闭段以及唯一写段，`ClosedSegment.start_index` 加上它的字节范围长度就是下一逻辑段起始；`open_segment_start_index` 取最后一个关闭段的末尾，没有关闭段则用零。`Wal::entry` 先比较这个起点，写段就直接减起点，旧段则用 `find_closed_segment` 二分寻址。低层日志号由已有段连续累加：恢复重排关闭段时，避免重编号后影响到已经承诺的序号。第三层是打开文件和预建候选各自的编号以及它们现在所处的数据结构。文件名字里的整数不证明该段已经刷完成功，只告诉你它在哪一类容器中，或它按哪个记录边界封存。同一个目录进行加载不能把三个列表按文件名拼起来；一次写入也不能把内存索引中的一个槽位当为盘上已经同步的区间。

`Segment` 的 `index: Vec<(usize, usize)>` 对每项保留偏移、长度，外部用户拿不到直接写位置的接口，只有 `append`、`truncate` 等可改。`Wal` 的 `closed_segments` 是起点排序的旧文件列表，追加已使用过的段数组前后移动通常只涉及文件角色改变；`open_segment` 始终是当前接收写入的一份。`creator` 另有带 `id`、`segment_capacity`、`segment_queue_len`、`pending_segments`、`current_id` 和后台 `thread` 的生产队列。这里的 `current_id` 是 WAL 文件编号分配位，不是点 ID 或每次更新的 `op_num`。预建段的编号用于避免在开放文件重建时互撞，虽然由恢复时的历史最大文件递增，它们并不贡献新的业务记录号。得到它可以修改其内容、等待刷新、再决定交给谁，但编号本身不授予提交状态的资格。

它只参与前缀回收时的文件名范围，不为磁盘总量、吞吐速率或快照的整个时长作承诺；每次由刷盘确认决定能走到哪，能走到哪里之后还要由保留值和物理边界共同裁出可删区。部分预建段等待加入现有目录，并不缩短已经持久化的历史。在保护层，`WalOptions.retain_closed` 类型为 `NonZeroUsize`，默认保留一份已关闭文件。`Wal::set_retention` 会把零抬到一；`SerdeWal::set_extended_retention` 在此前正常保留值上乘十，供增量传输需要更长历史时延长，回到 `set_normal_retention` 再缩短。这个保留以完整关闭段为单位，不承诺按任意字节数保底。`SerdeWal.first_index` 与 `Wal.first_index` 不是同一字段：前者的逻辑起点可以已超过后者的物理起点，恢复范围利用这个差来维持旧前缀不可见。

## 怎么实现的

### 第一步：先把目录读成可以接续的图

`Wal::options` 把容量、队列和保留值传进构造。`with_options` 打开目录，通过文件锁阻止同路径的另一个 `Wal` 同时接管。`open_dir_entry` 识别目录项，临时 `tmp-` 文件走清理而不纳入打开集合；普通不可解析的文件名不强行加入日志。已关闭文件先按 `start_index` 排序，以第一份为起点迭代：与前一份覆盖范围重叠时拒绝，出现空洞时也拒绝，只有连续覆盖才接受。存在但已经不可交给用户的数组和残留文件，由这层严格性决定是输入错误还是可恢复装载。

### 第二步：把已写入的开放文件排进历史

候选开放段按 `id` 排序。遇到非空文件就把它作为最新写段；此前已经被选成写段的非空文件，则通过 `close_segment` 更换名称，获得由累计起点算出的历史位置。随后空的候选才进入 `unused_segments`。如果此前什么都没有，交给预建队列的 `next` 取一份；这次是无需等待系统新建记录文件的常规启动。旧候选文件不因为它们位于目录前列便被假定最早；也不是由文件内容的首条序号单独推断 Former status，而是由结构化的打开顺序重新建立。

### 第三步：提前初始化文件的创建线程

`SegmentCreatorV2::new` 先检查开放写段比所有未用预建段的编号更旧，再给候选排序。初始编号 `current_id` 使用未用段最大 id 或写段 id 加一，两者都无则从一开始。构造后立即 `schedule_creation`。`schedule_creation` 只有在没有任务的线程，且队列长度还不够时才启动；它计算缺额，按同步函数 `create_segments` 的编号跨度和容量造出文件。`Segment::create` 的头部写入采用临时名称再 rename，最后目录同步在非 Windows 的创建函数中执行，Windows 另有文件和目录实现差别，所以文件头写完不能等同于所有平台上的相同的系统调用序列。

### 第四步：`next` 在返回前完成维护

`next` 先调用 `refill_pending`，如果后台线程已经结束或待用队列空了，就 `join` 收取结果；还在忙且当前尚有准备项，则把线程句柄放回去不阻塞交段。若收取失败，线程错误通过 `join` 路径传播，panic 转成创建线程异常，不把失败的空集合当作可用文件。没有可交段就会得到 `no segments available` 错误；否则从队首取段，排队再创建一个任务，返回本次交付的 `OpenSegment`。后台工作的产物可能已经提前落盘，但只有 `next` 才是交给日志管家的行动；因此线程数量不等于实际打开的写段数量。

### 第五步：容量不够时先切换，再决定要不要扩容

`Wal::append` 接受实现 `Deref<Target = [u8]>` 的编码记录。它先用 `sufficient_capacity(entry.len())` 检查当前写段，空间不够且写段不为空就要求封存，否则可直接扩容。扩容以后才调用 `Segment::append`。若写段是空的但连传入的记录也放不下，不需先关闭一份零条文件的壳，直接 `ensure_capacity`；若写段非空再调用 `ensure_capacity`，检查的是换入之后的写段。容量检查和封段之间由持有 `Wal` 可变借用的调用串行保护，写入不会因另一线程改造同一 `open_segment` 而错位。业务入口再借助 `RecoverableWal` 和写入锁安排日志时序，不由 `SegmentCreatorV2` 去识别一次 Upsert。

### 第六步：换出旧写段，旧文件定格成什么

`retire_open_segment` 先取预备段，再 `mem::swap`。此时数组中的写段已换为新文件，待打包的旧段在局部变量里。需要等上轮提交的 `flush` 任务，若之前失败，本次也会把错误交回而不当作无关旧事。把旧段 `flush_async` 交付，这个任务句柄记在 `Wal.flush`。`open_segment_start_index` 在加旧关闭段之前算出它的序列边界。若最后一个旧关闭段却是空的，通过 `pop_if` 弹出并删除；随后 push 由 `close_segment` 产生的文件。因此它是按精确的段边界封存，只有前面那条已纳入文件，才选择别处作为下一条追加位置。

### 第七步：回收器只见段，不见单条确认表

`Wal::prefix_truncate(until)` 先与最早关闭段起点比较，没有超过就返回。否则计算 `retain_closed` 留出的起始下标。若待删目标超过或正好进入写段，不能删写段本体，只删可以回收的前缀关闭段；若目标落在某旧段，则通过 `find_closed_segment` 与保留下标取较小者，删其前文件。`drain` 返回的段调用 `delete`，错误会上抛，因此可能已删一些但不能假设后续都完成。`SerdeWal::ack` 先调用这条路径，再将逻辑 `first_index` 设为原值、确认边界与日志末尾组合后的结果，并在变化后把 `WalState` 原子写入。这说明确认成功和目录物理读完之间，仍有多份密封文件可能被保留。

### 第八步：`len`、截尾、清除和确认各有不同范围

`SerdeWal::len(false)` 用 `wal.num_entries` 减 `truncated_prefix_entries_num`，同号的 `with_acknowledged=true` 不清掉这段差。恢复读取的终点由 `first_index + len(false)` 计算。`Wal::truncate(from)` 是“从某位置打掉后尾”的松绑接口，会改开放段或关闭段，保留前部；它不负责验证外部某个段是否可回收。`clear` 正是 `truncate(self.first_index())`，不是把启动之后持久层确认的整个历史都清除。`entry` 查到对应文件后只按偏移访问，这也说明物理文件和逻辑可见前缀不能用同一个起点替代。

### 第九步：关闭异步刷任务与 cutover 的耐久性边界

`retire_open_segment` 启动旧段刷新异步，却不会因为这个返回值已生成就断言该份文件已经完成刷盘。WAL 的公开方法也分为对进入封段流程的运维观察，rename 改角色、写入新段、任务提交与任务完成是不同时间点。`close_segment` 自身同步持久化目录之后，也不能替所有平台的文件数据耐久做承诺，后续 wait 和 flush 仍负责传播结果。`Wal::entry` 持有对段的借用，读取不能在其仍使用时截断同一段；资源使用通过 Rust 可变借用、文件句柄与异步句柄共同约束，不是对所有方法做成同一种磁盘事务。

### 第十步：为什么出现“已经确认却仍留着的头”

`Wal::first_index` 取物理旧段首起点；`SerdeWal::first_index` 维护已经确认到哪。确认边界在旧段中，`Wal::prefix_truncate` 仍可留下该段，于是读逻辑前缀会排除同一文件的头部若干条。为何不立即删它？源码保持至少一个关闭段，并在保留数量和段边界上共同取舍。遇到 `SerdeWal::ack` 要持久写 `first-index` 文件的错误时，函数可以已经做过日志侧删除；这是不能将函数外认可成功与物理状态压缩成同一语句的原因。调用侧记录失败，下次继续由剩余可用数据与持久值重算，而不是凭某个文件存在与否猜确认进度。

### 第十一步：正常回收不是排队中的 pending 段清理

预建队列所维护的是空文件，关闭迁移所得列表才是历史数据，二者都叫 segment，但磁盘回收针对任何实际可能的旧文件领地不同。创建预建空了，`refill_pending` 仍可能继续备货；`prefix_truncate` 不会进这个循环找回收对象。`drop` 时 `SegmentCreatorV2` 会 join 后台线程，日志线程结束与已删除旧段没有必然同步关系。软件资源的销毁与数据文件的早期回收要区分：空段可复用、关闭段可截旧、尚未确认的日志保底、持久保存的 pin 可以继续把确认拉低。

### 第十二步：跨文件传输为什么要临时扩大保留窗口

`set_extended_retention` 把 `WalOptions.retain_closed` 的值乘十后设置，当前写段后进入列表的已关段要保留更多个；`set_normal_retention` 恢复配置原值。这不表示十五分钟就把旧段全删完，也不表示已经确认段能直接用于恢复全员所需状态：恢复仍只按自身的逻辑起点。增量传输另有 pin 等机制约束确认的时间窗口。读码或算盘时，回收显著由“保留几个”控制，但是否确有历史文件、是否已刷盘、是否被 pin 压住，又分别决定实际最低可删到哪里。

## 一次操作里数据怎么变

以容量能容纳数条短记录的小日志做推演，数字是示意，不代表所有页大小。当前 `open-A` 已有项 10、11，旧 `closed-` 存在，预建队列里面已有 `open-B`；此时确认线还在 7，它低于已关闭范围覆盖的最新部分，因而只能少删或不删早于段边界。模拟一次 append 碰到长度不足：writer 已通过检查，先换入 `open-B`。旧文件刚在内存变成 `ClosedSegment(start_index=10)`，首次关闭提交了异步刷新；正在写的新文件里尚未有本次待追加字节。不能把目录里的空新段算一条操作，也不能说旧段刚进入关闭表就等于表尾已经持久。

成功后，项 12 在新段里出现，返回 12，原旧段保持记录完整，新段只在追加时增长。再次运行回收，确认假设涨到 12，`prefix_truncate` 在写段之前只会清扫允许的前缀历史文件，不删承载正在追加记录的新段；原旧段收到 `retain_closed`、目标落点和最早段起点三方面约束。若它被留下，物理首号可能仍为之前版的 8，而逻辑首号已为 12，空闲空间的欠账就记在这份未删完的旧容器上。增加另一条长记录，若触发 `ensure_capacity`，它只将文件映射扩展，不莫名多存了一条点更新。

再假设刷段只推进到 11，确认已到 12，log ack 可以略深，但 `flush_segments` 因 `failed_operation` 的序号而阻止更高确认。`ack` 不能越过最老 pin；如果 pin 在 9，在需求下最多到 8，而不是把边界从已确认值随意往下跳。随着 pins 被释放与持久线前进，旧段才开始成组离开目录。一次核对至少要分清表项数、读取 iterator 的范围、持久批准数以及实际还在的 `closed-` 文件数。哪份文件还在，是一份容易检查但误导的唯一边界；一旦确认线已跨过文件，保留数目造成历次下降，而不是单次下跌的刻度问题。

## 关键取舍

**预创建以常驻空文件换取热路径少等新建。** 发送记录不必在临界路径上现建刚需的空段；代价是若干固定大小文件与映射在队列中等待，关停还要管理创建线程。获取预建份数增多，不是保证业务吞吐无限，也不是并发多写者可以共用一个 `Wal`。

**按完整段封存换简单边界。** 读者不用理解已关段内任意字节的可截前缀，一个已关闭文件有稳定起始序号，余下逻辑起点可用单独字段表示。代价是空间释放粗糙，最后旧段可能稍大，且需要两个首号分别解释。

**自动补充不等于释放已有文件。** 创建者与删除者分开，一方面不为提交、持久、被保护读取负责任，另一方面这层干净分离也要求外层把三个条件完整连接。若把满段直接接删除，日志会失去追平的凭据；若靠无限保留保证安全，磁盘又一直不回落。

**独立 pin 能让恢复与传输各自要历史。** 持久线的先后不代表所有人已经用完某段旧记录；确认看最前还活着的最低边界让多个读需求可以共存。代价是孤立的读者、延迟的管理动作都能将日志占用留在高位，这种占用必须能否解释、何时释放一起观察。

## 边界与常见误解

- **`SegmentCreatorV2` 不是删除器。** 它生产、收回和分配预建的打开文件，删除旧已关闭段由 `Wal::prefix_truncate` 等路径承担；`retain_closed` 也不是预建数量。
- **“确认到十二”不意味着 0 到 12 都能按记录读。** 好用的写确认受 `WalAckPins`、失败序号和刷段水位约束；读接口的 `first_index` 与物理段首号不同，旧字节可能保留但不可作为逻辑前缀读取。
- **满段不是一个无法容纳的单条上限。** 非空写段被换下后可在新段扩容，小段是通常的容量阈值；腾出空间也不会迁移或清空一个已有在下一条后部的记录。
- **`flush_async`、rename、ack 三者都不应归为一个耐久时刻。** 任务结束与成功是额外条件，确认和物理回收分开，磁盘命名的持久性也要经过打开恢复的实证。
- **确认是上限，不是保证所有用的记录都可读。** 已被回收的旧段无法借 `entry` 读回来，仍被保留的段也可能因逻辑确认线越过其内部项而不能当作恢复起点；审计引用须检查当前窗口和重开后的真实文件状态。
- **保留设置的提高是延迟回收，保留设置的降低也不会马上删写段。** 新确认的段起点必须跨过可删边界；已刷但保留的旧段仍占据空间，预建空文件则由另一队列管理，不能一并按保留份数算作内容。

## 源码落点

- [WAL 结构、容量选项与轮换](D:/opensource-repos/vector/qdrant/lib/wal/src/lib.rs#L23-L95)、[追加和封段入口](D:/opensource-repos/vector/qdrant/lib/wal/src/lib.rs#L265-L308)、[前缀删除与载入校验](D:/opensource-repos/vector/qdrant/lib/wal/src/lib.rs#L123-L263)：同一个文件既有中间索引，也有启动时重建与删除的活性。
- [SegmentCreatorV2 和预建线程](D:/opensource-repos/vector/qdrant/lib/wal/src/segment_creator.rs#L12-L169)、[文件创建与容量调整](D:/opensource-repos/vector/qdrant/lib/wal/src/segment.rs#L104-L202)。
- [SerdeWal 的逻辑首号](D:/opensource-repos/vector/qdrant/lib/shard/src/wal.rs#L177-L205)、[ack 与关闭段保留](D:/opensource-repos/vector/qdrant/lib/wal/src/lib.rs#L404-L446)。
- [刷盘 worker、可确认值、pin 约束](D:/opensource-repos/vector/qdrant/lib/collection/src/update_workers/flush_workers.rs#L20-L131)、[WalAckPins 接口](D:/opensource-repos/vector/qdrant/lib/collection/src/wal_ack_pin.rs#L7-L53)。

## 参考

- [Qdrant 官方：持久化与 WAL 设置](https://qdrant.tech/documentation/guides/configuration/)：恢复、磁盘占用和刷盘间隔应结合具体存储配置阅读。
- [Qdrant 源仓库](https://github.com/qdrant/qdrant)：这里的分段、预建和保留语义以仓库内实际实现为准。

## 与主核 / AI 的关系

主核维护长日志时，应先给出逻辑可见、已确认可回收与仍在占文件空间这三个数量。只报告目录中最大保留文件大小，可能让人误以为数据没落盘；只看逻辑已确认范围，又可能掩盖延迟 pin 与最后保底段占用的空间。预构建与后台回收可以错开高峰，但容量处理之后需要明确错误返回到创建或删除责任者，不把半成品永远混在业务有效历史中。

对 AI 记忆工程，长期对话轨迹的压缩常把“模型不必再看见旧消息”误当成“可以立即删证据”。分段保留类似保留审计材料：索引已吸收语义不意味着过程证据可替换；某些下游仍要用原始修订号追平。把可读、已扎根、仍然占用分别呈现，比用一个不断递增的“记忆完成数”更利于回放争议与后续导出。

<figure class="wiki-viz" data-viz="qdrant-wal-rotation-stages" data-kind="step-machine" data-title="开放写入段如何让位给预建段，留下完整旧段等待确认"></figure>
<figure class="wiki-viz" data-viz="qdrant-wal-retention-space" data-kind="space-scale" data-title="逻辑起点、保留旧段与预建空段如何分别占据磁盘"></figure>
<figure class="wiki-viz" data-viz="qdrant-wal-reclaim-verdicts" data-kind="flow-chart" data-title="没有单一的满段删除规则：刷盘者确认、保留策略与 pin 的收束"></figure>
<script>window.pageTabs = [[1, 0], [2, 0], [3, 0]];</script>

[打开 WAL 轮换与保留的交互图解](_viz/qdrant-wal-rotation-stages.html)。

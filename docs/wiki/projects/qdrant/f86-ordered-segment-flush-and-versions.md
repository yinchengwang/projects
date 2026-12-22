---
project: qdrant
feature: ordered-segment-flush-and-versions
title: 段刷盘的文件顺序：点版本为什么最后保存，失败的部分又由谁补上
page_type: feature
schema_version: 2
refs:
  - path: lib/segment/src/segment/entry.rs
    symbols: [StorageSegmentEntry, version, persistent_version, flusher]
  - path: lib/segment/src/segment/segment_ops.rs
    symbols: [save_state, delete_point_internal, handle_point_version, handle_segment_version]
  - path: lib/segment/src/segment/version_tracker.rs
    symbols: [VersionTracker, set_vector, set_payload, set_payload_index_schema, get_payload_index_schema, bump]
  - path: lib/segment/src/id_tracker/mutable_id_tracker/mod.rs
    symbols: [mapping_flusher, versions_flusher]
  - path: lib/segment/src/id_tracker/disk_id_tracker/versions_file.rs
    symbols: [VersionsFile, set, flusher]
  - path: lib/segment/src/index/struct_payload_index/payload_index.rs
    symbols: [flusher, build_index, apply_index]
  - path: lib/collection/src/update_workers/flush_workers.rs
    symbols: [flush_segments, flush_worker_internal]
  - path: lib/shard/src/segment_holder/flush.rs
    symbols: [flush_all_up_to]
---

# 段刷盘：先搬数据、最后记点版本，删一半不能假装全存好

## 先讲个场景

一次更新把点十改成新向量并补了一些负载，查询已经能搜到。数秒之后后台刷盘，新的数据落到了向量文件，负载索引却报了 I/O 错误，或者同一批的某些点已可见，另一些在另一个段里，而进程这时重启。磁盘上确实不是空白：新数据仍可能在，旧数据也可能仍在，状态文件甚至已经更新过上一次成功操作。问题不是“有没有个统一版本号”，而是**哪份版本的意义由哪些文件支撑，以及程序怎么知道这一份还不能算写完**。若点版本先被持久保存，下次启动看见新版本便不再接受 WAL 的操作；而它依赖的负载或向量恰未落盘，就可能把本已经记账的更新丢掉。因此要看写入、承认和恢复各在什么时候读哪些记录，不只统计已经成功打开了多少文件。

## 一句话职责

`StorageSegmentEntry::flusher` 捕获一份段状态及各部件的刷写函数，由闭包先刷 id 映射，再刷向量、量化、负载索引，最后刷点版本，并在全部成功之后保存段的状态文件、更新内存中的 `persisted_version`。这是**顺序配合的可恢复性**，不是把几份文件同时提交的磁盘事务。`SegmentsHolder::flush_all_up_to` 与 `flush_workers` 再把各段的结果收束成对 WAL 可确认的水位；[WAL 恢复](f83-wal-recovery-after-crash.md)负责用尚可重放的记录补缺少的部分。

## 机制是什么

**版本表示提交资格，不能当文件头里的同步计数器。** `StorageSegmentEntry::flusher` 会保存一份内存修改可用的段状态；版本文件逐点位记录打到哪一操作，用于重演时判断差异和去重。各向量、负载或图文件可能有自己的持久格式和元数据；它们不共享一份在每个文件头都写同一段版本、等待一起翻的协议。因此，`versions` 文件已经保存了某号，只能说明这份点记录在前述部件刷写和保存之后被接纳，不能说明每份文件写下的字节位置、时间戳或文件编号彼此相等。

**段的已持久水位是另一份值。** 当边界同时保留这两种记录，要把某点是哪号与这一整段哪些号可承认放在相邻栏位。一次加载可以接手点版本来说明某个点已达高号，却仍须通过段的状态、可用性及恢复程序取得整段认可，不能只拿一个最大值来代替。`Segment.version` 与 `id_tracker` 的点版本分开存放；`StorageSegmentEntry::persistent_version` 读的是 `self.persisted_version` 中的 `Option<SeqNumberType>`。同一个段可能同时存在更早的两次成功刷新与更新的内存修改，已持久版本一直对应最后一次成功的捕获，不等于最后一条正在运行的 UI 可见或刚完成的更新。版本文件持久了更高点号而段尚无法干净装载时，外层也不能靠把该段中的某个点号当成“整段全干净”来剪去补数据的日志。

把三种时间情况并排，才能辨别一个值来自哪一份记录。查询已看到新点，但后台刚捕获到的批次还是更早的号；用它来刷盘，只是保存一个不新于查询所见的合法子集。若在捕获之后才完成另一批修改，又不会自动追进这份私有状态。反过来，全组刷写可能已写出这个最新点，它却仍要等点版本与段状态确认，才获得段承诺。若 WAL 确认得比这些阶段得更早，即使用户收到快速响应，恢复也没有足够前置记录来补回未完成的部分。因此写入、后台处理的捕获号、已持久值和被所有者承认的日志前缀，不要画成一条只有一个指针的进度线。

**WAL 兜底靠恢复所需的顺序，不靠全文件组回滚。** 点版本最后保存，使已经保存的点版本通常有先前对应部件可依赖。但部件并未原子写，故操作仍可能在中途完成一部分，需要从日志再施加未跨越的修改。其中尤其依赖同一个点的版本守卫：来源中的删除与另一段的新副本不必一起写入；若旧副本还存在于磁盘而最终版尚未落下，不能提前丢掉原始日志，也不能在启动时让较早的删除盖过较晚的写入。删除如何处理可见性、重放是不是无副作用，应由对应的持久规则解释，不能推成“每次恢复从头安全覆盖一切”。

**一次刷盘的许可与它的发起者是不同阶段。** 段的 `flusher` 捕获读取路径上的数据及刷函数，返回一个稍后执行的 `Flusher`；捕获并未把未成功的操作提交。`flush_workers` 先 WAL flush，再读取一次 `applied_op_num`，将这一上界交给 `flush_segments`，接着才考虑版本确认和 pin。`flush_segments` 从 `flush_all_up_to` 取得段结果，再从 `failed_operation` 中找最小失败记录来约束确认。此页谈某段的顺序，但恢复是否足够、WAL 能否截短，还应和失败记录、固定 pin 及实际确认区分。

## 数据结构长什么样

段里至少四种身份值并行：`version: Option<SeqNumberType>` 记录该段最新的可见操作水位，`persisted_version: Arc<Mutex<Option<SeqNumberType>>>` 另设一个历史时间点，`initial_version` 在状态里留待重装检查，id tracker 里面则按内部点槽存独立的点版本。同号可以同时是单点版本和整段的可见版本，但槽号与操作号不同。捕获后新做更新不会改掉私有副本里的 `state.version`，闭包负责保存自己的捕获；迟到保存也不能把段水位退回更小值。

`SegmentState` 保存 `initial_version`、`version` 与配置。`get_state` 从当前配置和两个版本构造它，`load` 在重开时读回。一次操作期间值得同时看捕获的私有副本与仍在组成员中的对象各自可见的版本：副本是此轮愿意落盘的界限，另一读者读到当前版本增长不等于这次保存已得手。`save_state` 把 JSON 原子保存到段目录的状态文件；`atomic_save_json` 是这份文件的替名协议，不是所有数据文件的共同事务管理器。`persisted_version` 原先的值、捕获的值、下一次段状态里的版本和按点存储的版本并未压进同一字段。`persisted_version.lock()` 又在闭包末尾保护比较和更新，捕获的刷写闭包与正在执行的闭包所面对的版本不总是相同。`id_tracker_versions_flusher` 和 `id_tracker_mapping_flusher` 是点名所取的两个函数，不能因为名字相似便混成同一次刷盘。

`VersionTracker` 另有一套用于挑选部分快照的细粒度账，而不是提交日志。它的 `vector_storage` 按向量名存，`payload_storage` 是 `Option`，再加按 schema key 记的 `payload_index_schema` 与 `vector_names_schema`。即使段不可追加，也能动态添加或删除索引和向量名，单凭段创建时的 `initial_version` 无法判断其文件后来有没有变，故给这些 map 里的键写版本。`bump` 遇到不小于已有值的记录，不重复接纳，而使该键降成 `None`；下次出现更高号时可以重新进入。各自读的字段不能当全体文件的版本。

从一次捕获看，结果分成两个方向：向内，先是槽位映射，再是一串向量、量化与负载索引有各自的生命周期，最后给点版本盖章；向外，闭包把段状态和内存水位交给刷盘调度，再用失败序号、固定的确认下界和其他日志工作决定能删多长 WAL。因此看见一个持久编号时，还要问它在哪里、覆盖什么、由谁读。数据库甚至连段内的当前可见版本都未必只增不减：拆除向量名或字段，可能导致读取时用不同的设置；版本号用于比较新旧，但字段缺失和一条更小号的延长记录，可以合法出现。把“已存在的数据”“必要旧版本”“应留着的文件”三者拆开，是此页账本的意义。

## 怎么实现的

### 第一步：空段或已刷版本相等就不多跑

`StorageSegmentEntry::flusher` 先读当前持久版本，只有 `(None, 任意)` 或 `(Some(v), Some(p))` 且有 `v == p` 时，非强制调用可以返回 `None`。这不是通过当前时间判断，也不是统计哪些数据有脏位：只要最新版本相等，普通后台不回刷该段；`force == true` 能压过相等条件；如果 `persisted_version` 曾为 `None`，即使没有成功状态也进入刷盘捕获。`flush_all` 会根据模式和调用别名确定怎样传 `force`，一个段没返回刷函数不表示业务没更新，可能是这个刷盘器省略了它。

### 第二步：先捕获状态及部件，预留未完工边界

闭包在运行时还活着，不必等它执行完才捕获；先逐一收 `vector_data` 的 deep vector storage 刷写器，再收集该向量里现有 `quantized_vectors` 的刷写器，取 `state = get_state()`。拿到 `up_to` 时如果它小于 `state.version`，把可见状态的 `version` 降为 `up_to`，`initial_version` 也相应降低到不超过它。这样在建这个段和创建它的操作尚未全部结束时，重开不会看到一个已经"完工"但后续仍未执行的版本。这个“降上界”不是撤销内存里真实可见的增大，而是约束此刻愿意保存为成功的部分。

### 第三步：捕获部件时也捕获旧对象与责任

`id_tracker` 的映射刷写器、`payload_index` 的刷写器以及版本刷写器在这里分别取。结构负载索引的刷写函数把各字段索引的刷写句柄和负载存储句柄捕获成闭包，到执行时才逐项调用；向量、量化也以句柄集合保留。`persisted_version` 以 `Arc` 克隆，`segment_path` 也保存，里面的映射与字段句柄可能自己带共享引用、异步锁和取消标记。故内核可以读着现有索引继续准备，之后后台按捕获时已有的组分去落；若中间并发删了向量名或索引，句柄能返回取消让当前准备跳过它，由带版本的删除重放来处理。

### 第四步：闭包运行时，先确认段未被回收

闭包开始时通过 `is_alive_flush_lock.handle()` 创建句柄，并 `lock_if_alive()` 得到这次刷新活着的使用权。如果这个段已从卸载路径销毁，返回 `None`，直接返回成功并记录已跳过，不为一个不再拥有的目录伪造保存。这个守卫从执行开始到最终保存和内存水位更新一直握着；这与外层“不并发把该刷盘对象调两次”的约定一起保护状态，不使其他独立操作文件也能无视它并发写入。异步调度的先后仍具有意义，闭包不是获取时即全盘冻结的一份镜像。

### 第五步：把当前仍存在的映射先落下

`flush_components` 的第一个动作是调用 `id_tracker_mapping_flusher`。普通可变 id tracker 的刷写函数会克隆待写映射操作，然后按映射类型追加或应用它；无法写时应返回错误，不提前刷版本。对于删除较多的代表实现，`mapping_flusher` 只刷跟踪器当下处于删除一侧的更改，不是将原本不可变的整份双向映射数组不断覆写；固定映射与后来删除的拆分，使旧盘上的映射有对应持久化动作。负载字段索引、向量等后面的结构需要正确的内部位置和归属，映射抢在主数据之前能减少因为掉队而产生新版本却找不到归属的情况。

### 第六步：向量和量化是遍历的一组，不保证同时结束

映射通过后遍历先前捕获的每个向量存储句柄并调用。许多句柄内部可能异步提交写回，但此处要等待的是返回的 `OperationResult`，不仅是发出一个任务。若返回 `OperationError::Cancelled { .. }`，`skip_if_cancelled` 把它当作对应结构已卸载，继续下一个；这需要删除操作本身留有版本并会被重放，内层注释把它与普通 I/O 错误严格分开。其他错误原样被包装为服务错误并由 `?` 返回，后面的量化、负载、点版本与最终状态保存就不继续。向量数不是写死的四份，命名向量与是否启用量化会改变句柄数量。

### 第七步：负载字段索引先逐项刷，底层负载再刷

负载索引的 `flusher` 记录了每个字段的每个索引刷写函数，以及底层 payload 的刷写函数；闭包先遍历 field indexes，遇到已卸载字段存储的 `Cancelled` 就跳过，再调用负载存储本身。字段索引里也保存着一些不可变文件，后续若索引组元数据改变，另有 schema map 追踪。普通字段索引 `Err` 会停止，后面的 payload 和点版本不会继续。已成功处理的字段得到的是部分磁盘进度，并不是其所有更改已承诺给查询或可替换旧 WAL；新索引取消跳过尤其不能简单视作没有代价，因为事后重放仍会再执行删除索引。

### 第八步：版本最后刷，落盘的是点身份门槛

在负载索引句柄返回以后，才调用 `id_tracker_versions_flusher()`。对内存映射中可变的形式，其刷写器能更改固定宽度点版本的区间；对启用压缩或不可追加跟踪器的读值路径，可能有差异；对磁盘驻留跟踪器，`versions_file` 取了一个最后非删除的点版本表示需要重写紧凑文件。这里重要的是各实现的“点版本已落到可用于重开的介质”，而不是某种不适用于所有跟踪器的假定路径。点版本后于它会保护的数据，撤销或转存版本本身也要留待 WAL 中可重放的变化来反映，而非执着一个从头到尾单调递增的文件计数。

### 第九步：普通错误让段停在哪，取消的跳过怎样保持可补

嵌套 `Result` 的错误处理先检查内部 `Cancelled`，再检查外层取刷写函数时的错误。内层已卸载句柄是“可忽略”，整段卸载则是开头守卫提前返回；普通错误则一路向上，不能进入后面的版本和状态保存。粗看像“只成功一部分就失败”，但版本尾项缺着，恢复仍须从点号与日志判断哪些需要重做。特别是负载侧的取消跳过后不会再补一份同版本版本文件就声称此前的活完成；WAL 记录仍必须支持重做删索引，保证实际可见的查询不会先遇到残留 posting 或未移除条目。

### 第十步：全组成功也不保证先提交，检查水位竞争

`flush_components` 返回 `Ok` 后，闭包取得 `persisted_version` 锁，如果当前已持久值大于这个捕获值，就是另一刷已领先，可返回 `Ok` 而不覆盖。接着 `save_state` 保存降过上界的段状态，成功才把 `persisted_version` 改为 `state.version`。如果保存本身失败，不更新内存水位，也不能把前边各组成功直接算给段确认。当前持久值允许相等时本例仍保存，说明决策不是简单 `>` 判重；最终内存水位仍以保存成功的返回为分界。整个闭包末尾才放开活着守卫。

### 第十一步：追加删除不必每次都清理老结构

`Segment::delete_point_internal` 有 `append_only_mutations` 的分支：追加删除可以只在 id tracker 处理记录的槽号，由读过滤屏蔽被删点，vector、payload 与 postings 不必按这份变化同步擦除。该分支将负载的 `VersionTracker` 条目清除为 `None`，不维护一个说这些索引已完整刷新的值；普通的增量 mark-deleted 或带 payload 清理的改变另有写入路径。不能因看到删除号就认为所有旧文件已完成相应变化，但这些不必修改的老文件本来也可继续保持正确语义。恢复时仍要判断槽位的删除及是否可被较新的版本重建，而不是把删除语义等同于物理清空。

### 第十二步：给增量快照和恢复各看哪一份版本

`VersionTracker` 的 `set_*` 方法不只比大小：已有值若不小于新值就移除，未知键先用 `None` 删除不误插，再出现更高的号才可重新插入。它用于增量快照的“哪些部件上次捕获后可能变过”证据；对常驻区域选用单份字段版本，对命名向量分别记，对不可变索引又可在其 schema 变动时发出单独标记。这套账不能用来代替 `id_tracker` 中的逐点版本来判断可选出的部分点究竟达标；也不能从某个 `payload_index_schema[path]` 已到新号推出其余库已有同一号的负载。`initial_version` 判的是全局构建底图，schema map 是让少数改动显眼。

### 第十三步：无新状态不等于没有可复用的版本文件

`persisted_version` 与单独的版本文件持久结果不是同一变量。压缩型 trackers 的刷写器在捕获时从共享 `dirty` 交换出待写标记，写入成功则清掉捕获的工作；失败重新标脏，以处理本次已写出的版本。只延长映射或更新删除时，有的实现不写入点版本，故意不把这项标脏。但还有段级边界：例如压缩版本文件已成功写入，而随后的状态保存失败，外层持久值仍留在上一号。下一次后台调用可能因版本相等而返回空刷写器；后续真实修改或强制刷新可以使其重新覆盖，但不能保证错误后一次不曾产生新工作的普通快照调用就会自愈。点版本、版本文件脏旗、段状态、WAL 确认分别有自己的记账。

### 第十四步：外层在什么时候送 WAL 的允许删除前缀

`flush_worker_internal` 先等 `wal.flush_async` 的结果，拿到可信水位后再记录 `applied_op_num`，以期避免把紧在上面开始的新业务算作本段本轮证据。随后 `flush_segments` 以 `Some(上界)` 调用 `flush_all_up_to(Background, false, applied_up_to)`，把本批捕获的段水位作为结果，并用 `min(段结果, failed_operation最小值)` 防止失败后面的更新比成功段更早被确认。`wal_ack_version` 再依固定 pin 限制可删前缀；同一 WAL 锁下读取 pin 与确认，避免检查后被补 pin。确认前还要持久化分片 clock maps，失败记录 optimizer error 但不妨碍继续尝试持久化 clocks 与 WAL 确认；点版本或段刷写已过并不能直接免除这些外部条件。这里的多个“水位”有的约束操作，有的约束整段，有的约束整个日志文件，不能只保存一个浮在 UI 的数。

### 第十五步：收下错误，不把重试变成对旧版本的再承诺

`flush_all_up_to` 记录失败给 `failed_operation`，并在下轮或强制刷盘时重新尝试捕获。返回错误与后台离开时不代表成功的 `persisted_version` 增高，也不代表 WAL 会被它推进。捕获函数可能早已安排完异步任务，所以 `flush_segments` 拿到的错误可能来自此前任务；不因此把更老状态当作本轮成功。调用 `flush_all` 的分支也按同步、后台、强制及其等待策略区分，不简单把后台刷盘说成用户每次 upsert 都同步等待全部被刷新。

## 一次操作里数据怎么变

先读一个会成功的例子：点槽 13 从旧向量换到新向量，并加上一行负载，同批给点槽 8 在另一段插新数据。该段在后台捕获时最后可见号为 18，已持久号为 13；先把 id 映射刷到足以解释槽 13 与外部点号的现状，再新向量落盘，没有启用量化，随后负载字段及底层负载落下，再点版本写入 18。以上都返回成功，段状态才以 18 保存，内存的 `persisted_version` 才从 13 升到 18。此刻磁盘上的旧真空闲页、未整理的 HNSW 或不同文件中的旧副本可能还存在，不把它们的存在作为失败，也不要求系统在刷盘时立即改变物理布局，查询的版本选择才是数据正确性的依据。

设下一次同一段是号 19 的修改，捕获到 19，向量写回成功，但负载调用返回服务错误。后续量化、负载、版本和状态都不会在这个闭包里完成，段确认还是 18，外层不能以某文件已含新向量就声称 19 已保存。如果在保存前先异常终止，重启加载的点和版本先保留上一个完整捕获，再靠 WAL 比较内部版本；但当一些部件已经重写过一部分，恢复不是拿旧备份无声退回，同一点的两份版本和来源需由实际存活文件与段状态读回，再由日志演算到未完成尾部。本文例子只是说明允许哪些顺序发生，不承诺实际总是全恢复还是全失败。

再考虑一次正常取消索引的情形。闭包开始时字段索引 A 的 flusher 还在，捕获后该字段索引被删，下一次调用得到可忽略的取消，后面的 payload 与其他索引继续写回，最后版本仍落 19；若操作号 19 同时包含删索引和别的一点新负载，恢复不能仅凭版本 19 跳过整条，必须保留删索引版号与相应状态，才能再次清理旧文件。一次强制刷盘、一次只保存版本号、一次完全擦除旧数据，照上面的三个事实，关系和结果并不一样。审计时应分别询问成功回复、取到状态中的版本，以及确认线究竟可以移到哪里。

## 关键取舍

**并非一次性打包所有文件，而是明确排好依赖。** 每类部件有可用刷写器且会独立失败，映射先定位置、结构先写内容、点版本殿后，使重新打开和重放能用最少的额外判断识别还缺哪张账。若把点版本当起跑令提前保存，维持一致就需要每部件都有可逆的撤销或全组事务；这与已经采用的追加日志合并方式是不同设计。

**尽早捕获和继续运行此后的更新。** 后台捕获句柄后可以持续刷已完成的工作，降低它妨碍前台的时间；代价是捕获与执行之间会删索引、变 schema，必须有取消与版本重放。不能把取消当普通错误或无声丢弃，否则有的文件已呈现新状态，有的仍停在旧布局，点版本却可能已越过它们。

**刷盘复用“已经成功”与强制全刷，而不是总能靠状态文件。** 比较段可见水位和已持久值让后台空闲减少工作；强制刷盘为需要再次覆盖或核对提供了入口。只成功一部分文件自然不会把整体已保存，但内存水位没变也不能代表这些成功文件毫发未动。恢复依赖版本与日志，而 WAL 确认又由实际实现保守限住，无须假装线上存储不是这样的分层。

## 边界与常见误解

- **不是所有段文件在同一版本号翻位。** 点版本最后和段 `persisted_version` 在全组成功后更新是两个操作；通常没有给每个索引都套一份同号头或让全部文件一起提交的规则。文件代码自己的格式和状态文件非常重要。
- **无未刷点不等于持久已成功。** 普通的 `version == persisted_version` 可以省略段刷，强制最后保存状态失败也会保留旧值；压缩版本文件自己的脏旗不是全盘成功凭据。不能以“下次会重试”作为不处理错误的保证。
- **读取一份版本不能推断它与文件的时间一致。** 点版本先写出是防范未刷结构被当作领先；写入有先后但没有使全部已成功部件自动参与同一原子事务，WAL 不保证操作幂等到所有检查都可省，更不是补掉任意人为损坏的容灾备份。
- **旧副本不是立刻被清理。** 删除的追加优化或延迟清理与版本不同层；不可追加 fragment 来源还涉及换段等，本文只解释持久部件和确认的必要顺序，不把文件不存在当成点已清除的唯一证明。

## 源码落点

- [段水位、捕获与刷写顺序](D:/opensource-repos/vector/qdrant/lib/segment/src/segment/entry.rs#L414-L620)、[内外层错误与结尾保存](D:/opensource-repos/vector/qdrant/lib/segment/src/id_tracker/disk_id_tracker/versions_file.rs#L131-L165)。
- [映射和版本两条刷写路径](D:/opensource-repos/vector/qdrant/lib/segment/src/id_tracker/mutable_id_tracker/mod.rs#L401-L486)、[字段索引与负载的刷写](D:/opensource-repos/vector/qdrant/lib/segment/src/index/struct_payload_index/payload_index.rs#L235-L265)、[字段 schema 的独立标志](D:/opensource-repos/vector/qdrant/lib/segment/src/index/struct_payload_index/mod.rs#L85-L101)。
- [点级守卫和状态保存时机](D:/opensource-repos/vector/qdrant/lib/segment/src/segment/segment_ops.rs#L593-L644)、[版本跟踪器的用途和单调录入规则](D:/opensource-repos/vector/qdrant/lib/segment/src/segment/version_tracker.rs#L8-L101)。
- [刷盘的确认收束](D:/opensource-repos/vector/qdrant/lib/collection/src/update_workers/flush_workers.rs#L40-L131)、[应用上界](D:/opensource-repos/vector/qdrant/lib/collection/src/update_workers/applied_seq.rs#L54-L75)。

## 参考

- [Qdrant：持久化与若干存储配置](https://qdrant.tech/documentation/guides/configuration/)：像 WAL 刷写和写前日志的设置解释是服务层选项，不具体承诺多文件原子性。
- [Qdrant：索引](https://qdrant.tech/documentation/concepts/indexing/)：不同类型索引的持久与构建背景，应与载入、重放规则合起来理解。

## 与主核 / AI 的关系

主核对“一次打包并入磁盘”的设计应拆出内容搬运、属主关系、版本、可重试与可清理。如果只有一个大版本数字却不断多份写，出错时最容易把已经落了一半的新文件当完成。只留旧版本却从来不重做，也会在重启后显现缺口。适合的顺序是先用完整持久证据来建立身份和依赖，再让旧的可重放记录覆盖不可信的新的一部分，最后批准不再保留的东西。

对 AI 记忆，这类似一边写新摘要、一边更新证据引用和索引，不能先删旧证据以免暂时没人知道新内容缺了哪一段。对话的某个已完成回复、它引用的原始文件、派生索引、用户可见确认都是独立先后可失败的动作；增加一次“成功保存标记”前应能检查其实质、重做代价与保守保留期限，而不是把任何已产生文本或缓存都当最终证据。

<figure class="wiki-viz" data-viz="qdrant-flush-ordered-roundtrip" data-kind="sequence-diagram" data-title="段刷盘的往返序列：先写映射、再写结构、最后点版本和状态"></figure>
<figure class="wiki-viz" data-viz="qdrant-flush-file-ledger" data-kind="array-segments" data-title="逐部件账本：点版本、组水位与文件状态不能合成同一格"></figure>
<figure class="wiki-viz" data-viz="qdrant-flush-failure-branches" data-kind="flow-chart" data-title="一组成员成功、未完成捕获与保存失败：实际返回在哪里分开"></figure>
<script>window.pageTabs = [[1, 0], [2, 0], [3, 0]];</script>

[打开段刷盘的逐步、账本和失败分支图解](_viz/qdrant-flush-ordered-roundtrip.html)。

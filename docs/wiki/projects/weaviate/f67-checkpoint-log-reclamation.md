---
project: weaviate
feature: checkpoint-log-reclamation
title: 检查点与日志回收：LSMKV 删旧 WAL、HNSW 合并提交日志的持久化门槛
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/lsmkv/memtable_flush.go
    symbols: [Memtable, flush, writeSegmentTo, flushWAL]
  - path: adapters/repos/db/lsmkv/commitlogger.go
    symbols: [commitLogger, close, delete, sync, newCommitLogger]
  - path: adapters/repos/db/lsmkv/bucket_recover_from_wal.go
    symbols: [mayRecoverFromCommitLogs, recoverFromWAL, coverRecovered, walTooShortForRecord]
  - path: adapters/repos/db/lsmkv/segment_group.go
    symbols: [SegmentGroup, removeSegmentsOfSurvivingWALs, removeSegmentsWithID, chunkedSegmentIDs]
  - path: adapters/repos/db/lsmkv/segment_group_compaction.go
    symbols: [isSegmentWALName, discardSegmentFile]
  - path: adapters/repos/db/vector/hnsw/compact/compactor.go
    symbols: [resolveOverlaps, mergeSorted, createSnapshot, removeConvertedSource]
  - path: adapters/repos/db/vector/hnsw/compact/safe_file_writer.go
    symbols: [SafeFileWriter, Commit, Abort, tempFileSuffix]
  - path: adapters/repos/db/vector/hnsw/compact/doc.go
    symbols: [FileType, WALWriter, SnapshotWriter]
  - path: adapters/repos/db/vector/hnsw/commit_logger.go
    symbols: [hnswCommitLogger, startCommitLogsMaintenance, switchCommitLogs, pruneEmptyRawCommitLogs]
  - path: adapters/repos/db/vector/hnsw/compact/loader.go
    symbols: [Loader, truncateToLastValidRecord]
---

# 检查点与日志回收：LSMKV 删旧 WAL、HNSW 合并提交日志的持久化门槛

## 先讲个场景

连续写入数千个对象之后，内存表、段文件和旧日志会同时存在。重写一下今天的热门记录，旧的键值或链接字节往往还在日志里，但重启时并非必须从第一条写操作再重做一遍。这里最容易混为一谈的两件事是：把新状态写到新文件并确认能够重新读取，和把为了防丢而保存的旧记录从目录中拿掉。Weaviate 有两条具体路径。对 LSMKV 桶，`Memtable.flush` 写段成功以后才调用 `commitlog.delete` 删已替代的桶日志；对 HNSW 的紧凑日志目录，`Compactor.RunCycle` 将消息文件转换、排序合并或压成快照，只有新输出提交后，才回收对应输入文件。删除不表示之前没有日志，也不表示目录从此没有日志；它表示**这份旧字节已有合法的持久替代或已经归入受保护的连续格式**。

一个对象被连续改写几次，今天需要的是最新值，重启却还要能读到最后确认的那版。Weaviate 把“能重做历史的日志”和“已经足以重启的新形式”放在不同目录、不同接口里；等后者的同步和可见性确认，才拿回前者占的空间。LSMKV 对应写成一版 `.db` 段，HNSW 对应过渡成排序增量或一张快照。阅读本页时，可以直接追问：这里的新文件到底覆盖了谁的哪些状态，是否已经越过保留旧副本的那一道提交点。用这两个问题看源码，比只记住“删除旧日志”能够解释更多的错误分支和空间变化。

<figure class="wiki-viz" data-viz="weaviate-log-reclaim-space-scale" data-kind="space-scale" data-title="两条日志回收路径的示意空间对比"></figure>

## 一句话职责

LSMKV 的 `commitLogger` 为尚未刷段的 `Memtable` 保存修改；`Memtable.flush` 经 `writeSegmentTo` 产出校验后的段文件，再回收该日志。HNSW 的 `compact.Compactor` 将原始记录、排序记录与 `.snapshot` 检查点组织成可恢复的状态，提交新文件后删除被其取代的源文件；`SafeFileWriter.Commit` 使新输出在删除旧文件前达到落盘门槛。这两处承担日志回收，不是某份异步复制 checkpoint 的删除计划。

## 机制是什么

### 先分清三种「日志」和三种「替代」

LSMKV 在桶目录里的 `segment-<时间戳>.wal` 保存某个内存表的变更，段文件 `.db` 则能通过按策略查询恢复该表的数据视图。HNSW 的紧凑日志目录中，无后缀的数值文件经刷出形成原始消息记录；`.condensed` 是源码仍能迁移读取的旧中间形态，`.sorted` 按节点组织后续消息，`.snapshot` 是某一时刻完整图状态的检查点，之后还有表示增量的文件。`doc.go` 明确读取顺序以快照为底、再叠后续记录。以下讨论 HNSW 的压缩对象时，“旧日志”不总指记录本身已冗余；很多合并只是改变形式以限制文件数，快照则尝试用一帧基准代替若干较旧消息。

### LSMKV：替换成功的标志是写段成功

`writeSegmentTo` 在当前策略分支下写 `segmentFile`，把索引和校验信息一起定义到段中，处理完才写校验和、`f.Sync()`、关闭文件。源码随后将临时路径换成正式路径，重命名 `os.Rename(tmpSegmentPath, segmentPath)`，并对父目录 `diskio.Fsync`。这三项完成返回段路径后，`flush` 才到 `m.commitlog.delete()`。如果输出阶段返回错误，前一个标志不会触发；先前日志仍可提起发生过的写入。这里的“安全点”是这段**可检查的执行顺序**，不是根据文件数量估算的下限。

### LSMKV：关闭 WAL 不等于删掉 WAL

在写新段之前，`flush` 先关闭当前日志。`commitLogger.close` 会先 `writer.Flush`，再 `file.Sync` 并关闭；失败时返回错误，`flush` 就停下来而没有走向删日志。这样写出的日志不会停留在尚未进入内核的缓冲区里。内存表为空时不写段，关闭后走单独的空表分支直接删日志，因为不存在要转写到段里的存活写集合。另一条路径是启动中的 WAL 重放：`recoverFromWAL` 恢复到足够状态，或由 `writeOutReplay` 写出实际段；是否只接管日志为活动内存表、是否产出段、是否写编辑操作侧记录由源码条件决定。对确有写段的恢复路径，段文件持久写与外加的侧记录保护先于 `cl.delete`，代码把去掉 WAL 视为本次重放新段的提交点。

### HNSW：旧格式转换不等于样本数据失效

`convertToSorted` 针对扫出的 `RawFiles` 与 `CondensedFiles` 逐个转换，通过 `readFileIntoMemory` 读取状态，再用 `SortedWriter` 写到新路径。`SafeFileWriter.Commit` 成功后，`convertToSorted` 再调用 `removeConvertedSource` 删除刚转换的源文件。一般转换能读完整文件后保留其状态；异常解析时错误立即返回，不能靠删掉来源来掩盖失读。遇到 `ResetIndex` 的情况则有更早的取代判断：将重置消息交付为排序格式后，清理开始时间早于该消息的分块还先于源文件移除，以免崩溃后重放重置命令与新文件生成一帧可重复的图。

### HNSW：清理重叠、合并、做快照三种动作

`RunCycle` 不是每次都把整个目录变成一份快照。它先扫目录解决的既有包含关系之后处理源格式。`chooseAction` 在没有快照但有排序文件时创建第一个快照；如果排序文件多到超过 `MaxFilesPerMerge`，则先合并以缩小输入集合。有快照时，如果排序文件在其和快照合计总大小中的占比达到或超过阈值，且排序文件数可一次性读取，便创建新快照；占比不够则合并多份排序文件减少数量，只有一份可不再动作。默认阈值是二十分之一、一次最多五份。这里没有一条“先等某一批日志明确已刷盘再按完成水位删”的通用时间线，恢复所需的文件资格与提交门才是共同原则。

### 读出安全不是单个文件就能保证

LSMKV 有一条看似反直觉的规则。目录同时发现一份 WAL 和它可能写入的段，**不能**因为段已出现就把这份 WAL 当成已处理。`removeSegmentsOfSurvivingWALs` 的注释直接说，删除 WAL 是重放新产出各段的唯一提交点，在 WAL 还在时那些段只能算临时候选。`recoverFromWAL` 写出各段后，只有全部落盘且需要的外部保护完成，才删除旧 WAL，让本次产出的段成为已经提交的新状态。至于 HNSW，分块按类编后另一个问题出现：一份 `.sorted` 有对应新输出并原子提交，才轮到被纳入这份新形式里的来源旧文件。因此同样出现“新段已存在”时，要读的是目录的归属规则，而不是只看文件名。

## 数据结构长什么样

### LSMKV：Memtable、commitLogger 和段组

`Memtable` 持有它的策略、内存里的映射或集合、`commitlog`、目标路径和数据备份所需的状态。`flush` 操作的是这一个内存表的日志；`writeSegmentTo` 先选择 Replace、Set、Map、Inverted、RoaringSet 等内容的刷出函数，得到段索引，再写索引和校验值，并经过临时文件、重命名、父目录同步三步。桶自身另有当前内存表、正在刷出的内存表与磁盘 `SegmentGroup`；日志不会占据段查询结构中的一个替换项，它在恢复时提供另一份尚未成为段文件的记录。

`commitLogger` 面向的日志路径由 `newCommitLogger` 处理，打开后可续接。每条记录用 `writeEntry` 编码提交类型、版本、载荷长度与载荷，写入后再追加校验信息；`sync` 同步底层文件，`close` 影响整个缓冲区与文件。`delete` 的代码只是一个 `os.Remove(cl.path)`，容忍已经不存在；它不负责写段、识别归属或回退持久化。`size()` 返回本次日志初始化后写入的字节数，所以同步或删除日志并不是改一个记录水位字段。

`SegmentGroup` 的 `removeSegmentsOfSurvivingWALs` 参数有目录、文件到字节数的 `files` 快照和日志。先按 `isSegmentWALName` 与正字节数筛出日志，再按名字排序。`chunkedSegmentIDs` 从这个 WAL 解析基础段编号，沿相邻编号（第一个缺口就停）列它重放时可能写出的段；名称无编号或不能推导时退到只对已有基础编号检查。删除以更高编号优先，便于中断后留下仍含起始块的连续前缀。

### 两种状态在同一个文件选择中的含义

下表只比较此刻“读谁、删谁”的资格，不把两边说成同一种算法。LSM 的行以恢复时发现的 `.wal` 和同编号段为最小单位，HNSW 的行以压缩器扫描出的一个 `FileInfo` 为单位。表中“可回收”仍需各自的前置结果与成功条件，标记不是删除许可本身，执行结果也不能被当作自动回滚的保证。

| 此刻所见 | LSMKV：看到同次重放留下的旧要素 | HNSW：看到紧凑目录里的输入 |
|---|---|---|
| 新状态尚在同编号临时资源上 | 不把未经提交条件的段当作 WAL 已替代 | `.tmp` 仅供单次写入，不当作完成的新文件 |
| 来源、提交结果和参数集合齐全 | 正常刷出且输出确认，再删桶日志 | 合并或快照提交成功，再删本次对应来源 |
| 名称看似同源，索引却断在中间 | WAL 所属后续块遇到缺首段就停止追溯 | 合并只选此次列出的文件，不按近似时间收全部旧文件 |
| 甚至已删去空格时做的零长度处理 | 常见异常短文件清除分支只针对不具可重放记录的头 | 启动时只移除明确的空数值原始占位，保护有后缀文件 |

### HNSW：CompactorConfig 与输出类型

`Compactor` 主要持有 `config CompactorConfig`、日志和可替换的 `fs`。配置的 `Dir` 指向紧凑日志目录，`MaxFilesPerMerge` 默认 5，`SnapshotThreshold` 默认 `0.20`，`BufferSize` 默认 1MB；对零或负的文件数、比例等缺省值 `NewCompactor` 会复位，而可选的 `NodeIDsAreDocIDs` 回调用来在读取时给出节点编号上限。扫描结果是 `DirectoryState`，里面有活动文件、原始与旧格式、排序文件和可选快照，以及可以处理的包含关系。`DirectoryState` 是扫描到的一帧清单，不是磁盘账本，维护过程中会再次扫描。

`SafeFileWriter` 同时记住 `tmpPath`、`finalPath`、`file`、缓冲 `buffered` 和 `committed`、`closed` 标志。新输出先在正式路径加 `.tmp` 的独占文件里写，独占创建防止复用半成品。它的 `Commit` 顺序是缓冲落出、文件同步、关闭、原子改名、同步父目录；如果没有成功，`committed` 不置为 true。成功后 `Abort` 不误删新的正式输出，失败前则删除临时文件。`FileType` 区分快照、排序、压缩和原始记录。HNSW 的 `hnswCommitLogger` 还提供 `PrepareForBackup` 通过轮转封住一份文件集合，不是一调用就把全部图改成检查点。

## 怎么实现的

### LSMKV 正常刷出的调用链：从内存到段，再清来源

`Bucket.FlushAndSwitch` 一类入口把旧活动内存表置入刷出流程；真正转写走 `Memtable.flush`。它首先要求日志已被安全处理，空表可以只删日志；非空表经 `writeSegmentTo` 写数据。源内存表的数据包含删除和覆盖结果，因此新段是某一版按策略物化的状态，而不是原始追加记录的一份拷贝。段有数据、索引及校验值，临时文件在文件同步关闭之后正式命名，父目录也要在被当作持久输出前完成同步。这条结束信号才解锁 `commitlog.delete`，因此不会把“已经调用过刷出”简单当成日志不能再重放。

万一日志删除本身返回错误，`flush` 的错误处理会将该次记为失败，并把已经写出的段路径一并返回。上层在失败刷出内存表的恢复处理中仍有段和日志状态要追踪；不能仅凭刷出错误就把已经存在的段文件当作来源已经不存在。`commitLogger.delete` 对不存在的情况容忍，是为了重试穿越删除后，不因同一个缺失状态把恢复流程固定阻塞。这里给了删除幂等性，不表示整次刷出或重启上方的元数据能够天然回退到最后成功的那一步。

### LSMKV 的重放链：先能证明新形式已覆盖，再移除旧证据

启动扫描从目录挑 `.wal`，参与重放的日志按固定宽度数值顺序排序。一个 WAL 在有效恢复时可能被解析成不只一个段，尤其需要注意重放写出的 `run.committed` 与后续 `run.mount()` 是两件事。恢复代码在完成段写出、外部覆盖记录（若有）并关闭源日志之后才删掉 WAL。注释解释：在真正 unlink 成为重放提交点之后，之后卸载或挂载读文件失败，不意味着段丢失，重启仍能找到已经提交的段。不能在挂载失败的报错里把所有旧字节“回滚”到目录中。

另有从遗留段启动的清理函数 `removeSegmentsOfSurvivingWALs`。它排序发现的日志，为每个源 WAL 算出可能的段编号，先清较高编号，逐个持久化目录同步，再到基础段，断一处就停止。这是反方向清掉**一次未提交的文件筛选**：若还有正长度 WAL 解释这些同编号新段，段是候选而不是比日志优先的权威。普通清扫不把任意带 `.wal` 后缀的文件都当作自家段日志，`isSegmentWALName` 也会排除只是后缀相同的异类。

### HNSW 启动维护：删除旧的坏尾记录和整理旧形态

`Compactor.RunCycle` 第一步 `cleanup` 清掉上轮中断留下的临时文件，随后用 `FileDiscovery` 扫描。接下来 `resolveOverlaps` 处理 `Overlaps` 中的具体包含关系。这些判断由发现文件时的范围给出，不是发现滚动磁盘目录后把看起来更旧的都删除。因此一次压缩的清理对象和输入之间，有可见的文件元数据可以对照。 撑起读旧文件并写排序文件的过程。读取如为 `ResetIndex`，还有无须继续考虑的旧测起始范围；输出经 `sortedWriter.WriteAll`，暂存输出经 `Commit` 成功，调用者才删原文件。若在转换某一份之前检查到中止，已提交的前几份可已换形；循环立即返回 `ErrCompactionAborted`。因此中止的粒度是文件之间，不是要求整个循环廷所有已提交的文件原样恢复。

### HNSW 合并可用的文件选择需要逐个打开

`mergeSorted` 从排序文件的集合取至多 `MaxFilesPerMerge` 份，少于两份就退出。为每份建 `WALCommitReader` 与迭代器，通过 `NWayMerger` 按节点顺序输出。合并时全局检查点和单节点检查点分别编码，节点涉及增加、删除、链接替换、清空、墓碑等各种报文，有专门的写函数。不是拿 JSON 或外部全文工具拼文件。输出通过 `WALWriter` 写入同一个 `SafeFileWriter`。在循环中处理到中断点也先返回，只有 `sfw.Commit` 成功才逐个 `Remove` 来源；个别删除失败虽记警告，但输出仍然是一个已提交的新消息集合。

### HNSW 创建快照：材料范围和压缩比例分开决定

`createSnapshot` 的材料来自当前已有快照（如果有）和所有被选中的排序文件，不是用最近单个文件顶替全图。它按开始时间排序材料，将快照与普通 WAL 分适配器读取，再合为节点迭代。`SnapshotWriter` 的输出由 `SafeFileWriter` 保证提交顺序；失败期间是临时输出，旧快照与排序输入仍在，便于下次重试。提交成功后对 `allInputFiles` 逐个删除，旧快照也被视为可以取代的输入。输出文件包含一次完整的图检查点；其后到达的新增或修改消息不能在删输入时一起丢弃，旧文件清单和其中包括的新来源必须分开看。

### 阈值和选取的具体后果

`chooseAction` 在没有快照时，只要存在非零排序文件就倾向于建立首张快照。随着图存在，`sortedSize/(snapshotSize+sortedSize)` 与 `0.20` 比较；超过默认可接受写放大时若文件有限、可一次作为输入，就直接做快照，否则先合并不是无限写新快照。快照已多而只有一份排序文件、占比又低时保持安静，不为每份日志重新写全图。空文件也有单独条件：总大小为 0 且多于一个排序文件时进行合并，减少反复强制轮转留下的占位，但仅是单个空文件不反复产出。

### 启动修复与回收：相似的截断操作，不同的安全意义

HNSW `Loader.truncateToLastValidRecord` 把损坏 WAL 尾部截短到上一个完整记录可解释的尾端，以阻止下一次压缩再次撞上同样尾部。它依赖此前内存状态已从有效前缀恢复，满足是保留还是丢弃的边界与“有另一份持久替代，所以删旧文件”不同。LSM 的重放则必须让原始记录在可读或生成段的边界处分清；按运行记录判断能否续跑与只看一个 `Close` 返回并不等价。读 HNSW 目录时，看到缩短文件不能自动归因于正常的压缩回收，旧字节数下降也可能来自损坏修复。

### 和普通段合并、及空白来源的区别

LSMKV 的 `SegmentGroup` 另有自己的段合并，删除的是被替换的段而非日志；而 `.db` 刷出与历史日志回收，跟段合并后的数据去冗余是两套动作。HNSW 的紧凑器虽然自身也叫 compactor，它合并的是日志形态：`.sorted` 和 `.snapshot` 服务于图恢复，不是 LSM 中若干旧段合并为一个大 `.db`。如需推断一个文件能否删，应先问它保存哪个接口的恢复依据，再看自己是否有可验证的新格式取代它。

## 一次操作里数据怎么变

选 LSMKV 一个只写入若干新对象的桶。写端先追加到当前 WAL，让内存表持有同一批还未来得及成为段的数据。当 `Bucket.FlushAndSwitch` 触发刷出，`Memtable.flush` 首先关闭当前日志，其 `close` 先落出缓冲再做文件同步，再关句柄。假设同步失败，步骤停在这里，源 WAL 仍在。若成功且内存表非空，它写临时段、填数据/索引/校验、同步关闭、重命名到正式段名并同步目录；这时一个可读的段已经替代原先只有内存表的形态。

接下来 `commitlog.delete` 删的是这个表已经被写进段的 WAL。删除失败会作为刷出错误上抛；删除成功，桶才可在上层将该段挂入可见段组。对随后一次崩溃，不会拿该 WAL 再重做同一组键；如果删除之前断电，日志和可能尚处于提交边界的段会同时存在，启动时根据这套挂载/覆盖规则决定移掉候选还是重做。若再次恢复时写成了多个段，则只有所有必要段完成持久写与外部保护后，那一次 WAL 才被删，随后才去挂载读这些已提交段；挂载错误不会自动拿来解释成新文件不存在。

再取 HNSW 的例子：若干个原始日志已经各转成了排序文件，在目录中归为一个快照检查点加几个增量。假如压缩器判定全图快照的阈值更高，它打开旧快照与该批排序文件构造合并迭代器，向 `.tmp` 输出快照。`SafeFileWriter.Commit` 成功前，旧快照与排序文件还留着；某步返回失败，后续删除代码不执行。提交完成后，来源开始逐个移除，旧检查点不再是恢复起点，而是新快照接替了它；这份新快照与其它未选进本次的增量才组成新的读取集合。若选择的是合并排序文件，则变化在增量这一层，不把全图的既有底快照删去。

<figure class="wiki-viz" data-viz="weaviate-log-reclaim-gates-flow" data-kind="flow-chart" data-title="提交成功不等于可删所有文件：判定该回收谁"></figure>

## 关键取舍

- **两层各自保存一致性边界**。LSMKV 以成功投入段为删这份 WAL 的依据，重放时以全部相关段持久及带外保护为依据；HNSW 以对应输出提交为依据。它们不是共同读取一个数值水位，但都在保住可恢复的持久副本后才回收。
- **延迟删除换取崩溃可重试**。转换与合并不是修改原文件就完事；多写临时输出增加了瞬时空间与写放大，换来失败后仍能从旧形态恢复。磁盘的业务字节暂时减少不代表写过程中临时副本从未占用它。
- **合并减少文件数，快照减少重放路径**。合并多份小文件降低目录条目与扫描负担，但未必降低逻辑记录数；快照重写全图，便宜只在于以后不用从很久以前的底文件读起。阈值控制的是这些代价。
- **异步维护并非关停也留下半成品**。`SafeFileWriter` 的 `Commit`、`Abort` 和提交后删旧文件使mirroring了能区分临时与正式；调用中止可以留下已提交的上一份输出，这不违背“不删掉没有合法替代的输入”。

## 边界与常见误解

- **没有这些函数通用的检查点水位。** LSMKV 的回收入口是 `Memtable.flush` 与重放，用成功写段及删除 WAL 的先后作保护；HNSW 的 `.snapshot` 是图状态检查点，`Compactor` 由文件状态、数量与比例选动作，而不是检查一个共享的 `flushedSeq` 指针。
- **LSMKV 没有为每个被恢复的段设一个按旧日志编号扫描截断的新入口。** `removeSegmentsOfSurvivingWALs` 是在存在正长度 WAL 时清除可能未提交的同编号临时段；其方向与本页主题中删已过时的日志不同，别混写为“按水位把未被引用旧 WAL 逐行裁掉”。
- **“检查点完成”不能推出“所有旧日志立即消失”。** HNSW 有未合入快照的新增文件，也有因文件数或阈值仅做合并的情形。LSM 的提交后错误也可能让已删日志的复操作走容错分支，而不是靠一份 magic state 自动回滚。
- **回收删文件不是 `Truncate(0)`。** 本文的正常日志回收调用 Go 的删除接口或 `os.Remove`，通过取消目录项回收；`truncateToLastValidRecord` 是修复损坏尾部，不是检查点成功后清空的同一条路径。
- **空表只要关闭空间很大就会删日志吗？** 源码只在内存表实际为空的分支删。这里的“空”是该表的状态，不等于目录看起来没有客户数据；即使对象已删除，策略表里仍可能有必须保留的墓碑或需要分情况转换的编辑元数据。
- **一个文件删除失败，不表示上一次内存与其他文件都变了。** 合并或者恢复的删除点是逐个文件，`commitLogger.delete` 对不存在可容忍。应检视具体返回值和重试所在层，不要把某一个 `Remove` 的局部错误都当作整次压缩已经回退。

<figure class="wiki-viz" data-viz="weaviate-log-reclaim-checkpoint-steps" data-kind="step-machine" data-title="新格式提交后才删旧来源：HNSW 的推进一步"></figure>

## 源码落点

- `adapters/repos/db/lsmkv/memtable_flush.go`：`Memtable.flush` 与 `writeSegmentTo` 的日志关闭、段校验和提交顺序。
- `adapters/repos/db/lsmkv/commitlogger.go`：`commitLogger.close` 同步、`delete` 的容错与日志记录。
- `adapters/repos/db/lsmkv/bucket_recover_from_wal.go`、`segment_group.go`：重放提交点、遗留 WAL 与候选段清理。
- `adapters/repos/db/vector/hnsw/compact/compactor.go`：`RunCycle`、`chooseAction`、快照和合并的来源回收。
- `adapters/repos/db/vector/hnsw/compact/safe_file_writer.go`：新文件同步、重命名与失败清理。

## 参考

- Weaviate 源码 [内存表刷出与日志释放](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/lsmkv/memtable_flush.go)
- Weaviate 源码 [HNSW 紧凑日志压缩器](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/vector/hnsw/compact/compactor.go)
- Weaviate 源码 [原子文件输出](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/vector/hnsw/compact/safe_file_writer.go)

## 与主核 / AI 的关系

给主核设计重启恢复和长期更新存储时，最先要划清一份旧记录服务于谁：若它只让内存尚未持久化的写能在断电后重做，刷出可读段并确认后才删；若它是图或倒排的增量日志，期望合并多份、建立底快照和阈值决定何时深入重写。不要为了空间回收便直接清空目录，也不要把常驻内存、备份、复制和回收的标记混成同一状态。像索引里会反复写入的 embedding 或文档版本，正因此才需要独立的持久格式与一份可验证的提交条件，才能放心消除旧日志。


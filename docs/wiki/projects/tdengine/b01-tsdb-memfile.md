---
project: tdengine
feature: tsdb-memfile
title: TSDB 内存表与文件集
page_type: feature
schema_version: 1
refs:
  - path: source/dnode/vnode/src/tsdb/tsdbMemTable.c
    symbols: [tsdbMemTableCreate, tsdbGetOrCreateTbData, tsdbMemSkipListRandLevel, tsdbInsertTableData]
  - path: source/dnode/vnode/src/inc/tsdb.h
    symbols: [STsdb, SMemTable, STbData, SMemSkipList]
  - path: source/dnode/vnode/src/tsdb/tsdbFS2.c
    symbols: [tsdbOpenFS, tsdbFSEditBegin, tsdbFSEditCommit, tsdbFSCreateRefSnapshot]
  - path: source/dnode/vnode/src/tsdb/tsdbFSet2.c
    symbols: [tsdbTFileSetInit, tsdbTFileSetGetSttLvl, tsdbTFileSetApplyEdit]
  - path: source/dnode/vnode/src/tsdb/tsdbDataFileRW.c
    symbols: [tsdbDataFileReaderOpen, tsdbDataFileReadBlockData, tsdbDataFileWriteHeadFooter]
  - path: source/dnode/vnode/src/tsdb/tsdbSttFileRW.c
    symbols: [tsdbSttFileWriterOpen, tsdbSttFileWriteRow]
---
## 一句话职责

TSDB 是一个 vnode 内的数据组织层：内存表接收刚落地的写入（按表 + 时间有序的跳表），文件集保存已落盘的数据（数据文件 + 多级 STT 文件），两者拼成一个读视图。它不负责 WAL 的顺序号推进（那是 `wal/`），也不负责跨副本一致性（那是 mnode 与复制）。

## 机制是什么

**内存表按「表 → 时间跳表」两级组织。** `SMemTable` 之下是 `STbData`（一张子表的数据），每个 `STbData` 持有一个 `SMemSkipList`（按时间戳有序的跳表）。`tsdbGetOrCreateTbData(suid, uid)` 按超级表 id 与子表 id 取出或新建 `STbData` —— **两级 id 而非一级，是因为超级表的标签索引需要按 suid 聚合**。

**跳表的层数是随机生成的。** `tsdbMemSkipListRandLevel` 用随机函数决定新节点插入到第几层，标准的跳表做法。**它的价值在于「按时间插入」是 O(log n) 且并发友好** —— 时间序列的写入天然按时间递增（大多时候），跳表能利用这一点走快路径。

**文件集有两层：数据文件与 STT 文件。** 数据文件（`.data`）存某个时间范围的完整数据块；STT 文件（Sorted Table File）是合并过程的中间产物，按级别（L0/L1/L2...）组织，`tsdbTFileSetGetSttLvl` 按级别取出。**查询时数据文件与所有 STT 文件一起构成读视图**，合并就是「把小 STT 合成大 STT 或数据文件」。

**文件集的修改变更是「编辑 + 提交」两段式。** `tsdbFSEditBegin` 传入一组文件操作（新增/删除/替换）开始编辑，`tsdbFSEditCommit` 提交生效。**中间的编辑是写进一个临时结构而不是直接改文件系统** —— 这样若中途失败，只需丢弃编辑而不必回滚磁盘。

**`tsdbFSCreateRefSnapshot` 是快照点。** 它把当前的文件集引用复制一份（引用计数 +1），供读操作稳定遍历。**读的时候拿快照、写的时候换快照**，这是「无锁读」的标准做法：读者永远看到一致的文件列表，不需要与写者抢锁。

**文件读写都是「块」粒度。** `tsdbDataFileReadBlockData` 按块读（块内是一批行），`tsdbDataFileWriteHeadFooter` 写文件头与尾（尾里通常存索引）。**块粒度是列式/时序存储的通用做法**：按块压缩、按块读、按块跳过。

## 怎么实现的

**写入路径：`tsdbInsertTableData` → `tsdbGetOrCreateTbData` → 跳表插入。** 入参带 `version`（来自 WAL 的顺序号）与 `SSubmitTbData`（一批行）。它先按 suid/uid 定位 `STbData`，再按时间戳插进跳表。**同一个时间戳重复写入时的覆盖策略由版本号决定** —— 版本号大的胜出，这也是「乱序写入 + 后到覆盖」的实现基础。

**创建内存表是懒的。** `tsdbMemTableCreate` 只建空的表结构，实际的 `STbData` 在第一次写入该表时才创建（`tsdbGetOrCreateTbData` 名字里的 OrCreate 就是这个意思）。**对大库很关键**：一个有十万张子表的库，若启动时全建 `STbData` 会消耗巨量内存，懒创建把成本摊到了真正写入时。

**文件集打开分两步：扫目录 + 建内存结构。** `tsdbOpenFS` 先读 `current.json`（记录当前文件集版本与文件清单），再按清单逐个打开文件句柄建立 `STFileSet` 对象。**`current.json` 是文件集的权威索引** —— 若它与实际目录不一致（比如人工删了文件），以 `current.json` 为准并报错，而不是静默使用剩余文件。

**编辑提交是「先写 current.json 再改内存」。** `tsdbFSEditCommit` 的顺序是：把新的文件清单序列化写进 `current.json`（原子替换），成功后更新内存里的 `STFileSet`。**先落盘后改内存**保证崩溃后以磁盘为准；反过来则会出现「内存认为有某文件、磁盘上还没有」的错位。

**快照用引用计数管理生命周期。** `tsdbFSCreateRefSnapshot` 复制文件集引用并增加每个文件的引用计数；读者用完调 `Unref`。**只有引用计数归零的文件才能被物理删除** —— 这就是「合并产出新文件、删除旧文件」时不会误删正在被读的文件的原因。

**读路径按「文件集 → 文件 → 块」三级下钻。** 给定时间范围，先用 `STFileSet` 里每个文件的时间范围裁剪（跳过不相关的文件），再在文件内用块级索引跳过不相关的块，最后读块内的行。**这三层裁剪是时序查询性能的关键**，缺任何一层都会退化成全扫。

**STT 文件的级别决定合并策略。** L0 是最新产生的小文件，L1/L2 是合并后的大文件。`tsdbTFileSetGetSttLvl` 按级别取出列表，合并时把 L0 的若干文件与同级的其它文件一起归并。**这与 LSM 的 level 结构同构，但只针对「乱序写入产生的小文件」** —— 有序写入直接进数据文件，不需要 STT。

## 关键取舍

**源码事实：** `SMemTable` 之下是 `STbData`（按 suid/uid 两级索引），每个 `STbData` 持有按时间有序的 `SMemSkipList`；`tsdbMemSkipListRandLevel` 随机决定层高；文件集用 `current.json` 作权威索引，`tsdbFSEditBegin` / `tsdbFSEditCommit` 是编辑的两段式；`tsdbFSEditCommit` 先写 `current.json` 再改内存；`tsdbFSCreateRefSnapshot` 用引用计数复制文件集引用；读路径三级下钻（文件集 → 文件 → 块）；STT 文件按级别组织，`tsdbTFileSetGetSttLvl` 取级别列表；`tsdbGetOrCreateTbData` 是懒创建。

**架构推论：**

- **「内存表 + 多级文件」是时序库的标准架构，但 TDengine 的 STT 只服务乱序。** 有序写入直接进数据文件，不产生 STT；只有迟到数据（时间戳落在已落盘范围之外）才需要 STT 暂存再合并。**这个设计的收益是「正常写入零额外开销」，代价是「乱序严重时 STT 层数爆炸」** —— 而乱序程度恰恰是物联网场景的典型痛点。
- **`current.json` 作权威索引意味着单点。** 若 `current.json` 损坏且没有备份，整个 vnode 的数据文件就失去了组织关系（文件还在但不知道哪个属于哪个时间范围）。缓解手段是定期复制 `current.json`（`.json.bak`）与从文件头重建 —— 但后者需要扫全部文件，恢复时间与数据量成正比。
- **引用计数是「删除不误伤」的唯一可靠办法。** 合并产出新文件后要删旧文件，但此时可能有读者正持有旧文件集的快照。引用计数让「物理删除」推迟到最后一个读者释放。**代价是引用计数的维护本身需要原子操作**，高频读场景下会成为竞争点。
- **三级裁剪（文件集/文件/块）决定查询性能的量级。** 只做文件级裁剪时，一个大文件内的小范围查询仍要读整个文件；加上块级索引才能跳过。**这是「时间序列查询只读相关部分」的核心**，也是为什么块大小（`tsdbPageSize`）是需要调的参数。
- **懒创建 `STbData` 是为「多表」场景专门优化的。** 十万子表的库若在启动时全建对象，内存与启动时间都不可接受。代价是「第一次写入某表」会触发一次分配，表现为偶发的写延迟抖动。
- **两段式文件集编辑让「失败可丢弃」成为可能。** 若直接改文件系统，中途失败会留下半成品；编辑先写进内存结构、提交时才落盘，失败时丢弃即可。

**而有一处主核明显更强：** 主核 `engine/db/` 的存储是**页 + B+ 树 + WAL** 的单层模型：数据落在固定大小的页里，B+ 树给出行位置，WAL 保证页变更的原子性 —— **「一条数据在哪个页」由一个索引结构唯一确定**。TDengine 的 TSDB 则把数据分散在内存跳表、数据文件、多级 STT 文件三处，读时要归并全部来源，写时要决定「进内存还是进 STT」。**同一个「这个时间范围的数据在哪」的问题，在主核里查 B+ 树一次，在 TDengine 里要枚举内存表 + 数据文件 + 各级 STT 并做归并。** 这是「写入优化优先」的必然代价：分层让写入永远只碰内存或小文件，但读路径变复杂。主核的 B+ 树在写放大上更差（页分裂），但在读的确定性上更强。

## 源码落点

- `source/dnode/vnode/src/tsdb/tsdbMemTable.c` —— 内存表。`tsdbMemTableCreate`（建空表）、`tsdbGetOrCreateTbData`（按 suid/uid 懒取或建 `STbData`）、`tsdbMemSkipListRandLevel`（随机层高）、`tsdbInsertTableData`（写入入口，带 version）。
- `source/dnode/vnode/src/inc/tsdb.h` —— 核心结构定义。`STsdb`（TSDB 实例）、`SMemTable`、`STbData`、`SMemSkipList`。
- `source/dnode/vnode/src/tsdb/tsdbFS2.c` —— 文件系统层。`tsdbOpenFS`（读 `current.json` 装配）、`tsdbFSEditBegin` / `tsdbFSEditCommit`（两段式编辑）、`tsdbFSCreateRefSnapshot`（引用计数快照）。
- `source/dnode/vnode/src/tsdb/tsdbFSet2.c` —— 文件集。`tsdbTFileSetInit`、`tsdbTFileSetGetSttLvl`（按级别取 STT）、`tsdbTFileSetApplyEdit`（应用编辑）。
- `source/dnode/vnode/src/tsdb/tsdbDataFileRW.c` —— 数据文件读写。`tsdbDataFileReaderOpen`、`tsdbDataFileReadBlockData`（块级读）、`tsdbDataFileWriteHeadFooter`（头尾写入）。
- `source/dnode/vnode/src/tsdb/tsdbSttFileRW.c` —— STT 文件读写。`tsdbSttFileWriterOpen`、`tsdbSttFileWriteRow`。
- 下游合并逻辑：`source/dnode/vnode/src/tsdb/tsdbMerge.c` 的 `tsdbMerge` / `tsdbMergerOpen`（见 e02 篇）、`source/dnode/vnode/src/tsdb/tsdbCommit2.c` 的 `tsdbCommitFileSet`。

## 参考

- [TDengine 官方文档](https://docs.tdengine.com/)
- [TDengine 存储引擎设计](https://docs.tdengine.com/tdinternal/arch/)
- [TDengine GitHub 仓库](https://github.com/taosdata/TDengine)
- [LSM-tree 与跳表在时序存储中的应用](https://en.wikipedia.org/wiki/Log-structured_merge-tree)

## 与主核 / AI 的关系

主核 `engine/db/` 与 TDengine 的 TSDB 代表两种「数据组织」哲学。对照两者，给 agent 五条工程启示：

1. **先问「写路径有几层、读路径要归并几处」。** 主核一层（页 + B+ 树），TDengine 三层（内存 / 数据文件 / STT）。层数越少读越确定、写越容易放大；层数越多写越顺、读越复杂。**这是存储引擎最根本的取舍，没有中间答案**。
2. **权威索引必须有备份或重建路径。** `current.json` 损坏即丢失文件组织关系。主核的 catalog 同样如此（`catversion` + catalog 页），所以有 `pg_resetwal` 这类应急工具。**任何「单点索引文件」都必须在设计时就回答「它坏了怎么办」**。
3. **引用计数是延迟删除的唯一可靠手段。** 合并删旧文件时读者可能还在用。主核的 buffer pool 同样靠引用计数（pin/unpin）保证页不被换出。**任何「有并发读者 + 有删除者」的场景都需要这一层**。
4. **懒创建是多表/多对象场景的必需品。** `tsdbGetOrCreateTbData` 把 `STbData` 的创建推迟到首次写入。主核若有大量小对象（表、索引、序列），同样应避免启动时全量实例化。
5. **先落盘后改内存是崩溃安全的通用顺序。** `tsdbFSEditCommit` 先写 `current.json` 再改内存结构。主核的 WAL 先行、数据页后改是同一原则。**反过来（先改内存后落盘）在崩溃时会出现「内存说有、磁盘没有」的错位**，且无法自动修复。

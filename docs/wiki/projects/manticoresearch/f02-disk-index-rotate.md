---
project: manticoresearch
feature: disk-index-rotate
title: 磁盘索引的不可变与 rotate 原子替换
page_type: feature
schema_version: 2
refs:
  - path: src/indexer.cpp
    symbols: [DoIndex, DoMerge, RenameIndexFiles]
  - path: src/index_rotator.h
    symbols: [RotateFrom_e, CheckIndexRotate_c, StepAction_c, ActionSequence_c]
  - path: src/index_rotator.cpp
    symbols: [RenameIdx_c, RenameFiles_c, RunDefers, UnRunDefers]
  - path: src/searchd.cpp
    symbols: [RotateIndexGreedy, RotateIndexMT, LimitedRotateIndexMT]
  - path: src/indexfiles.h
    symbols: [IndexFiles_c, HasAllFiles, TryRenameSuffix, MakePath]
---

# 磁盘索引的不可变与 rotate 原子替换

## 先讲个场景

一张 plain 表正在对外服务，searchd 已经把它的十几个文件 mmap 进内存，几十个查询线程正各读各的段。这时内容更新了，需要重建整张索引。最朴素的做法是停服、覆盖文件、再启动——但那会让线上查询失败。Manticore 的做法是另一条路：indexer 在另一个进程里把新索引写到一批 `.tmp` 文件，写完改名成 `.new`，searchd 通过目录探测发现 `.new` 齐全后，先把新文件预读进内存，再在一个极短的临界区里把「当前服务索引」的指针换成新对象，旧对象等最后一个读者退出才被回收。查询全程没有停。

这里的关键不是「换文件」这个动作，而是**磁盘索引是不可变的**：indexer 从不原地修改正在服务的那批文件，searchd 也从不写它们。删除文档不是擦掉倒排条目，而是在单独的 `.spm` 位图里立一个标记；真正移除死行要等一次重写。正因为文件一旦写好就不再变，才可能让老的查询线程安全地继续读旧文件、新查询读新文件，两者互不干扰。

这一页把这条链拆开讲：indexer 如何把源数据变成一套完备的临时文件族，rotate 探测如何判断「有新东西可换」，动作序列如何保证「要么全部换、要么全部回滚」，以及 searchd 的指针替换为什么几乎不阻塞查询。

## 一句话职责

磁盘 plain 索引的生命周期被切成两段：**indexer 离线构建一套全新的不可变文件族，searchd 在线原子切换持有的索引对象**；中间只通过文件名后缀（`.tmp` → `.new` → 正式名）和文件头版本号通信，不共享内存、不需要停服，失败时用逆序回滚把现场恢复。

## 机制是什么

### 它解决什么

**第一，把「重建索引」和「服务查询」彻底分开。** `DoIndex` 是 indexer 的构建入口，它只在配置检查、分词器与字典都准备好之后才创建索引对象；如果 searchd 正在运行（命令行带了 `--rotate`），它把索引文件路径改成 `<base>.tmp`，让构建过程完全落在一批独立文件上。构建成功后再改名为 `<base>.new`。`DoIndex` 的注释写得很直白：「if searchd is running, we want to reindex to .tmp files」。这批文件在构建期间对 searchd 不可见，所以不会出现「查到一半的索引」。

<figure class="wiki-viz" data-viz="manticoresearch-disk-index-rotate-steps" data-kind="step-machine" data-title="DoIndex 从源数据经 .tmp、.new 到正式索引的五个步骤"></figure>

**第二，用不可变文件换取无锁读取。** 磁盘索引的十几个同前缀文件写成后只读：词典 `.spi`、文档列表 `.spd`、命中位置 `.spp`、跳表 `.spe`、属性 `.spa`、死行位图 `.spm` 各有用途，`IndexFiles_c` 用一张扩展名表驱动「这个文件族是否齐全」。删除不改写 `.spd`，只在 `.spm` 的位图上置位；查询在命中阶段跳过已死行。这套「不可变主体 + 小位图可变」的分工，是 rotate 能原子切换的前提——如果旧文件会被原地改，慢查询就不可能安全地继续读它。

**第三，让切换点变得极短。** 新索引的加载（打开、mmap、校验头、预读热点页）是慢操作，但它发生在指针替换之前。真正的发布只有 `g_pLocalIndexes->AddOrReplace(pNewServed, sIndex)` 一步；旧对象通过 `SetUnlink` 交给引用计数/hazard 机制，等最后一个读者释放才真正删除文件。慢工作全在发布前做完，临界区里只剩一次指针赋值。

<figure class="wiki-viz" data-viz="manticoresearch-disk-index-rotate-pointer" data-kind="state-diff" data-title="rotate 前后 searchd 持有的索引指针与文件后缀"></figure>

### 它不解决什么

- **不保证跨进程协同的分布式事务。** indexer 与 searchd 没有共享事务日志，只靠文件系统上的后缀约定与 `CheckHeader` 判定状态；如果 indexer 崩溃在 `.tmp` 阶段，searchd 只会当作「没有新索引可换」。
- **不在原索引上做原地更新。** 想改数据必须重建整套文件族；删文档只立位图标记，物理回收要等重写（`DoMerge` 或 `--drop-src`）。
- **不节省磁盘峰值。** rotate 期间老索引、`.new` 索引同时存在，磁盘占用会短暂翻倍；这是用空间换不中断服务的代价。
- **不在任意时刻都能 rotate。** 若表被加读锁（`GetLocks().m_uReads` 非零，即「frozen」），`RotateIndexMT` 与 `RotateIndexGreedy` 都会直接拒绝，避免在读者遍历时换文件。
- **不替新索引自动修数据。** 新文件族必须 `HasAllFiles()` 全部可读、文件头校验通过，否则 rotate 中止并回滚；**校验失败不会让旧索引损坏**。

### 上下游是谁

- **上游**：indexer 的 `DoIndex` 产出 `.tmp`/`.new` 文件族，`DoMerge` 产出合并后的目标文件族；两者最后都走 `RenameIndexFiles` 把临时后缀变成正式后缀。
- **下游**：searchd 的周期性 `CheckRotate()` 调用 `ReloadConfigAndRotateIndexes()`，对每个 plain 表构造 `CheckIndexRotate_c` 判断是否要换，再走 `RotateIndexMT`（多线程路径）或 `RotateIndexGreedy`（老路径）。
- **交接面**：`IndexFiles_c` 是两边共用的文件族视图——`MakePath` 拼后缀、`HasAllFiles` 查完整性、`TryRenameSuffix` 做带回滚的批量改名。两边唯一的「协议」就是文件名与文件头，这也是构建进程能独立部署的原因。

## 数据结构长什么样

### RotateFrom_e：四态探测

`index_rotator.h` 里的 `RotateFrom_e` 只有四个值：`NONE`（没有可换的东西）、`NEW`（只有 `.new` 存在）、`REENABLE`（只有正式名存在，说明上次换了一半要把老的重新启用）、`NEW_AND_OLD`（两边都在，新索引优先）。`index_rotator.cpp` 里的匿名函数 `Check` 用两个布尔量做决定：`IndexFiles_c(sPath).CheckHeader()` 查正式文件头，`IndexFiles_c(sPath).CheckHeader(".new")` 查新文件头，两个布尔拼成 0/1/2/3 正好映射四态。`CheckIndexRotate_c` 把它存进 `m_eRotateFrom`，对外只暴露 `NothingToRotate()`、`RotateFromNew()`、`RotateReenable()` 三个查询。

这套设计的精妙处在于**探测是纯读文件系统的**：不需要任何元数据文件记录「上次换到哪一步」，光看两类文件头是否存在就能推断出系统处于四态中的哪一态，因此崩溃在任意一步都能自愈。

### StepAction_c / ActionSequence_c：可逆动作序列

`StepAction_c` 是一个只有两个虚方法的接口：`Action()` 执行、`Rollback()` 撤销。`ActionSequence_c` 持有一个 `CSphSwapVector<StepActionPtr_c>` 的动作列表和已执行计数 `m_iRun`：`Defer` 追加动作，`RunDefers` 顺序执行、每成功一个就 `++m_iRun`，`UnRunDefers` 从 `m_iRun-1` **倒序**调用 `Rollback()`。倒序是必须的——先把老文件改成 `.old`、再把 `.new` 改成正式名这两步，回滚时必须先撤销后一步，否则会覆盖现场。

`StepActionEx_c` 给动作加了一个 `m_bFatal` 标志：`RenameIdx_c::DoRename` 里 `CSphIndex::RE_FATAL` 表示「改名失败且回滚也失败，源索引已损坏」，此时会带 `bFatal=true` 抛出，`RotateIndexGreedy` 收到后直接 `sphFatal`；普通失败只告警并返回 false，让旧索引继续服务。

### IndexFiles_c：文件族视图

`IndexFiles_c` 继承 `IndexFileBase_c`，关键方法是 `CheckHeader(sType)`（检查某后缀的文件头）、`MakePath(szSuffix)` / 静态 `MakePath(szSuffix, sBase)`（按后缀拼路径）、`HasAllFiles(szType)`（所有必需文件是否可读）、`TryRename(from, to)` 与 `TryRenameSuffix(fromSuffix, toSuffix)`。注释明确写着 `TryRename` 是「move with auto backup and rollback」——它内部就带备份与回滚，所以 `RenameFiles_c` 的任务失败时才有恢复到原状的把握。

`HasAllFiles` 的存在说明「一套索引」不是一个文件而是多个文件的集合：`.sph` 头、`.spi` 词典、`.spd` 文档列表、`.spp` 命中位置、`.spe` 跳表、`.spa` 属性、`.spm` 死行位图必须成套出现且每个都能读。rotate 探测时先用 `CheckHeader` 看头（快、只读几个字节），确认有东西要换之后再用 `HasAllFiles` 做完整校验；缺任何一个文件就中止这一轮 rotate，等下一次目录轮询重试。这种「先快探再全检」的两级结构，让绝大多数没有变更的轮询几乎零成本。

### 死行位图与 kill-list 读取器

删除在磁盘索引里不是改写倒排文件，而是 `DeadRowMap_Disk_c` 持有的一张 mmap 位图。基类 `DeadRowMap_c` 的 `IsSet` 只有一行核心表达式：按 `tRowID >> 5` 找到 32 位字，再用 `1UL << (tRowID & 31)` 取位——所以一次删除的标记成本是常数级的，不会碰 `.spd` 的一个字节。查询侧 `RowIterator_T` / `RowIteratorAlive_c` 在遍历命中时跳过已死行，`m_tDeadRowMap.GetNumDeads()` 则从总行数里扣掉死行数给出对外文档数。

待删文档号集合本身由 `DocidListReader_c` 读取：它只是一对游标（`m_pIterator` / `m_pMaxIterator`）扫过一段有序的 `DocID_t` 数组，`ReadDocID` 每次前进一格。合并时 `KillMulti` 把这份列表与目标索引的 docid lookup 求交，命中的行在目标位图上置位；`DoMerge` 则更进一步，把这份列表转成排除过滤器，让死行在重写时直接不被写出。一个按位标记用于在线查询遮蔽，一个按值过滤用于离线物理回收——这是同一份 kill-list 的两种消费方式。

<figure class="wiki-viz" data-viz="manticoresearch-disk-index-rotate-handoff" data-kind="arch-layers" data-title="indexer 与 searchd 通过文件族后缀通信的分层边界"></figure>

### ServedIndex_c 与 AddOrReplace

searchd 侧每个表是 `ServedIndex_c`，`m_sIndexPath` 记文件路径，`GetLocks().m_uReads` 记录活跃读者数。切换的终点是 `g_pLocalIndexes->AddOrReplace(pNewServed, sIndex)`：用一个新对象替换表注册项，旧对象由 `SetUnlink(oldFilebase)` 标记延迟清理。这个替换发生在主线程（函数签名带 `EXCLUDES(MainThread)` 表示不能在锁住主线程时调用），并且此前已完成 `PreallocNewIndex`、`Preread`、`UpdateMass` 与 kill-list 补齐。

## 怎么实现的

### 第一步：DoIndex 做纯构建，不碰正在服务的文件

`DoIndex` 先检查 `type`，只处理 `plain`；其他类型（`distributed`、`rt`、`template`、`percolate`）按配置决定跳过还是忽略。接着 `CSphIndexSettings::Setup`、`CSphTokenizerSettings::Setup`、`CSphDictSettings::Setup` 把索引设置、分词器、字典逐一装配，必要时挂上 ICU/Jieba 过滤器、词形文件与前缀/中缀过滤器。到这里都还没写任何索引文件。

### 第二步：构建路径与发布路径分离

`DoIndex` 根据 `g_bRotate` 决定索引文件路径：rotate 模式下是 `<base>.tmp`，否则是 `<base>` 本身。然后 `pIndex->Lock()` 独占这批文件，防止同一批文件被两个 indexer 同时写。新对象把 tokenizer、dictionary、field filter、settings 全部注入后调用 `pIndex->Build(dSources, g_iMemLimit, g_iWriteBuffer, tProgress, bRemoveDupes)`——这是一次完整扫描与排序，耗时可能几分钟，但全程只写 `.tmp` 文件。

### 第三步：成功后改名为 .new

`Build` 成功后，若 `g_bRotate && g_bSendHUP`，代码把 `sIndexPath` 改成 `<base>.new` 并调用 `pIndex->Rename(sIndexPath)`。这一步是**整族改名**：一批同前缀文件一次性从 `.tmp` 后缀换到 `.new` 后缀。改名成功后 indexer 的活就结束了——它不会去通知 searchd「我已经写好了」，也不会碰正式文件。

### 第四步：searchd 用文件头推断状态

searchd 的轮询路径里，`CheckIndexRotate_c(sIndexPath)` 构造时调用 `Check()`，看正式名和 `.new` 两套文件头各自是否存在，得到 `RotateFrom_e` 四态之一。若 `NothingToRotate()` 就直接返回；若表被冻结（`m_uReads != 0`）也拒绝。这套探测不需要任何状态文件，所以 rotate 中断在任意一步都能靠「看文件」恢复。

### 第五步：MT 路径先把新文件读进内存

`RotateIndexMT` 先构造新 `ServedIndex_c`，若 `RotateFromNew()` 就把索引对象 filebase 指向 `.new`，然后 `PreallocNewIndex` 预分配并加载新索引、`pNewIndex->Preread()` 提前读入热点页、`UpdateMass()` 修正统计量。这些慢步骤全在发布之前，查询此刻仍然读旧索引。只有 `PreallocNewIndex` 成功后才进入切换阶段。

### 第六步：动作序列原子发布

进入切换时构造 `ActionSequence_c tActions`：若当前已有一个指向同一真实路径的 served 索引，先 `Defer(RenameIdxSuffix(pServed, ".old"))`；再 `Defer(RenameIdx(pNewIndex, sRealPath))`。`RunDefers()` 顺序执行，任一步失败就倒序调用 `UnRunDefers()` 回滚。注意这两步针对的是**索引对象持有的文件名**，而非直接操作磁盘文件——`RenameIdx_c` 通过 `CSphIndex::RenameEx` 完成，`RE_FATAL` 会升级为致命错误。

### 第七步：补齐 kill-list 与 TID 再换指针

改名成功后，新索引继承旧索引的 `m_iTID`，老索引路径交给 `SetUnlink` 延迟删除。随后 `ApplyKilllistsMyAndToMe(pNewIndex, sIndex, sError)` 把「别人指向我」和「我指向别人」的 kill-list 关系重新接到新索引上——否则重建会丢失删除标记。最后 `Binlog::NotifyIndexFlush(...)` 告知 binlog 这个 TID 已落盘，`g_pLocalIndexes->AddOrReplace(pNewServed, sIndex)` 一次性替换服务指针。到这一步，新查询才看到新索引；整个发布点就是这一行。

### 第八步：Greedy 路径用文件族改名

老路径 `RotateIndexGreedy` 不做对象替换，而是直接在文件族上动刀：构造 `IndexFiles_c dServedFiles(sIndexPath, szIndex)` 与指向 `.new` 的 `dFreshFiles`，先 `HasAllFiles()` 确认新文件族齐全；若 `RotateFromNew()`，就把「老文件改 `.old`」和「`.new` 改正式名」两个 `RenameFiles` 动作塞进 `ActionSequence_c`。改名后 `pIdx->Prealloc(...)` 重新加载；若加载失败就 `UnRunDefers()` 把文件改回去，旧索引继续服务。它比 MT 路径更「重」，因为重新加载发生在改名之后，失败窗口更长。

### 第九步：DoMerge 把删除条件顺手物化

`DoMerge` 是定期压缩与回收的主要入口。它先检查源、目标配置的 `path`，`sphFixupIndexSettings` 把两边的设置补齐；非 rotate 模式下先对两张表 `Lock()`。接着 `LoadKillList` 读出源表的 kill-list：若源把目标列为 kill-list target 且带 `USE_KLIST` 标志，就往 `tPurge` 里追加一个 `SPH_FILTER_VALUES` 且 `m_bExclude=true` 的过滤器，文档号集合正是那条 kill-list。这样 `pDst->Merge(pSrc, tPurge, true, tProgress)` 在搬运时**直接跳过已删文档**——空间回收与合并一次完成，不必合并后再扫一遍位图。

### 第十步：--drop-src 与 kill-list 目标改写

若带 `bDropSrc`，`DoMerge` 还会让源表对自己 `Merge` 一次（相当于清空），然后 `WriteKillList(sSrcKlist, nullptr, 0, tTargets, sError)` 写出一份「只保留目标声明、不含实际 kill-list」的文件——源码注释解释这是为了影响 rotation 时的加载顺序，但不再有实际删除条目生效。最后统一 `Dealloc()` / `Unlock()`，再由 `RenameIndexFiles` 把目标（以及可选的源）的 `.tmp` 改成 `.new`。

### 第十一步：回滚的语义分层

`UnRunDefers` 的成功与失败要分开看：普通 `RE_FAIL` 只意味着「操作没做成功」，回滚后旧索引照常服务；`RE_FATAL` 意味着「回滚也失败，表可能损坏」，日志里会写 `TABLE UNUSABLE`。`StepActionEx_c::GetError()` 返回 `{错误文本, 是否致命}`，调用方据此决定是告警还是 `sphFatal`。这处分层是 rotate 安全性的最后一道闸：绝大多数失败都退回到「什么都不变」的稳定态，只有极端情况才升级为致命。

### 第十二步：不可变性的代价

plain 索引的不可变让 rotate 变得简单，但每个变更都要整族重写：`DoIndex` 重建一次、`DoMerge` 合并一次、`--drop-src` 再自合并一次。磁盘峰值占用在 rotate 时最大（老文件 + `.new` 文件），CPU 与 I/O 峰值也集中在构建期。RT 表用「内存段 + 小步合并」避开这个代价（见 f01 与 f04），plain 表则用「构建可以离线、发布极短」换查询稳定性——这是两套完全不同的取舍。

## 一次操作里数据怎么变

走一次完整的 `indexer --rotate` 加 searchd 轮询，看文件名与指针怎么变：

1. **初始**：磁盘上只有 `<base>.spi/.spd/...` 一套正式文件，searchd 的 `ServedIndex_c.m_sIndexPath` 指向它，若干查询线程持有旧索引的引用。
2. **indexer 构建**：`DoIndex` 设置路径为 `<base>.tmp`，`Build` 扫描源数据、排序词表、写出一整套 `.tmp` 文件。磁盘上此刻有两套文件，但 searchd 只认正式名，查询毫无变化。
3. **改名待换**：`Build` 成功后 `pIndex->Rename("<base>.new")` 把整族 `.tmp` 换成 `.new`。此刻磁盘上三套名字的语义是：正式名=当前服务、`.new`=待换、`.old`=不存在。
4. **探测**：searchd 的 `CheckRotate()` 构造 `CheckIndexRotate_c`，`Check()` 看到正式名与 `.new` 头都在，返回 `NEW_AND_OLD`；`RotateFromNew()` 为真，`NothingToRotate()` 为假。
5. **加载新索引**：`RotateIndexMT` 把索引对象 filebase 指向 `.new`，`PreallocNewIndex` 打开并校验，`Preread()` 读热点页。查询仍读旧对象，没有任何服务中断。
6. **原子发布**：`ActionSequence_c` 先把当前 served 索引改名为 `.old`，再把新索引改名为正式路径；`RunDefers` 全部成功后，`AddOrReplace` 换成新对象，`SetUnlink` 把旧文件交给延迟清理。此刻新查询读新索引，手上还抓着旧引用的慢查询继续读旧文件，两者内容一致。
7. **失败分支**：若第 6 步第二个改名前崩溃，磁盘上是「老文件成 `.old`、新文件仍 `.new`」，下次探测得到 `NEW_AND_OLD` 或 `REENABLE`，动作序列重试即可收敛；若新文件预读失败，`UnRunDefers` 倒序把 `.old` 改回正式名，旧索引继续服务。

注意「不可变文件」这个前提贯穿整个流程。第 2 步写 `.tmp` 时，第 5 步探测 `.new` 时，第 6 步慢查询读老文件时，没有任何一方会修改老文件的内容——改名改的只是路径条目，文件内容字节始终不变。正是这一点，让引用计数和 hazard 指针足以保活慢查询：它们读到的文件描述符背后是同一套不会被改写的字节，直到最后一个读者释放、延迟清理才 `unlink`。如果 indexer 采用原地覆盖写，这套机制立刻失效，查询就需要文件锁或版本双缓冲，rotate 也就无法做到「发布点只有一次指针替换」。

再看一个「合并顺手删除」的变体。假设 plain 表 A 的 kill-list 指向目标表 B，A 里有 100 个文档被删。运行 `indexer --merge B A --rotate`：`DoMerge` 读出 A 的 kill-list，发现目标就是 B 且 flags 含 `USE_KLIST`，于是往 `tPurge` 追加一个排除这 100 个文档号的过滤器；`pDst->Merge(pSrc, tPurge, true, ...)` 把 A 的活文档并进 B 时直接不写那 100 条。合并结果先落成 B 的 `.tmp`，再改成 `.new`，最后按上面的流程切换。**删除在合并这一步就被物化为「没写进去」，而不是在 B 的位图上再添 100 个标记**——这正是 f03 要讲的死行映射在空间回收时的闭环。

## 关键取舍

**整族重写 vs 原地更新。** plain 表选择「每次变更重写整套文件」，换来的是发布点极短、慢查询无锁；代价是磁盘峰值翻倍、构建期资源消耗大。主核 `engine/db/` 用页级原地更新与 WAL 回放把写入摊薄，但代价是更复杂的并发控制。两种路线没有优劣，取决于业务能否接受周期性重建。

**后缀约定 vs 元数据状态。** rotate 用文件名后缀加文件头推断四态，不需要额外的状态机文件；代价是「状态隐藏在文件系统里」，排查问题必须先看目录里有哪些后缀。好处是崩溃自愈能力强——任何一步中断都能靠重新探测收敛。

**动作序列 vs 单步替换。** `ActionSequence_c` 把「老→.old」「新→正式」拆成两个可逆动作，任何一步失败都能倒序回滚；代价是切换期间存在一个「老文件已改名、新文件未改名」的短窗口，此时若有新查询进来会看到旧名缺失。searchd 用冻结检查（`m_uReads`）和主线程串行化把这个窗口关在发布前。

**kill-list 位图 vs 合并过滤。** 删除先以位图形式记在 `.spm`，读取时跳过，成本 O(1)；物理回收留给 `DoMerge` 的 `tPurge` 过滤，一次合并同时完成「并数据」与「删死行」。这避免了每次删除都重写整段，但死行比例高时会有大量无用搬运。

## 边界与常见误解

- **以为 `--rotate` 会覆盖正在服务的文件**：不会。`DoIndex` 把构建路径改成 `.tmp`，成功后再改名成 `.new`；正式文件在 `AddOrReplace` 之前完全没被碰过。
- **以为 rotate 是跨进程事务**：不是。indexer 只负责写文件，searchd 只负责探测和换指针，两边唯一的协议是文件名与文件头；没有共享事务、没有两阶段提交。
- **以为删除文档会立刻从磁盘回收空间**：不会。删除只在 `.spm` 的死行位图上置位，查询跳过它；空间回收发生在 `DoMerge` 把 kill-list 转成排除过滤器重新写出目标索引的时候。
- **以为文件改名失败就是灾难**：大多数不是。`StepActionEx_c` 区分 `RE_FAIL` 与 `RE_FATAL`，前者走 `UnRunDefers` 倒序回滚、旧索引继续服务，只有「回滚也失败」才升级为 `TABLE UNUSABLE`。
- **以为 `NEW_AND_OLD` 是异常状态**：它是正常中间态——正式文件和 `.new` 文件头都在，探测据此优先用新文件；`REENABLE`（只有正式名）才表示上次切换可能只完成了一半，需要重新启用。
- **以为合并只是把两个索引拼起来**：`DoMerge` 还会读源表的 kill-list 并转成 `tPurge` 排除过滤；`--drop-src` 时还会重写源表的 kill-list 目标声明，影响后续加载顺序。
- **以为切换期间查询会被阻塞**：慢步骤（预读、校验）都在发布前；真正的发布是 `AddOrReplace` 一次指针替换，旧对象由引用计数/hazard 保活，慢查询可以继续读旧文件直到结束。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/indexer.cpp` | `DoIndex` | 离线构建：配置/分词/字典装配、`.tmp` 路径、`Build`、改名 `.new` |
| `src/indexer.cpp` | `DoMerge` | 合并源表到目标表，kill-list 转 `tPurge` 排除过滤，`--drop-src` 自合并 |
| `src/indexer.cpp` | `RenameIndexFiles` | 合并结果从 `.tmp` 改名为 `.new`（rotate 时） |
| `src/index_rotator.h` | `RotateFrom_e` | 四态探测值 `NONE/NEW/REENABLE/NEW_AND_OLD` |
| `src/index_rotator.h` | `CheckIndexRotate_c` | 查文件头推断当前 rotate 状态 |
| `src/index_rotator.h` | `StepAction_c` / `ActionSequence_c` | 可逆动作与顺序执行/倒序回滚 |
| `src/index_rotator.cpp` | `RenameIdx_c` / `RenameFiles_c` | 具体改名动作，`RE_FATAL` 区分致命失败 |
| `src/index_rotator.cpp` | `RunDefers` / `UnRunDefers` | 顺序执行与逆序回滚 |
| `src/searchd.cpp` | `RotateIndexMT` | 预加载新索引、动作序列发布、`AddOrReplace` 换指针 |
| `src/searchd.cpp` | `RotateIndexGreedy` | 老路径：文件族批量改名 + 重新预加载 |
| `src/indexfiles.h` | `IndexFiles_c` | 文件族视图：`CheckHeader` / `HasAllFiles` / `TryRenameSuffix` |

## 参考

- [Manticore Search 官方仓库](https://github.com/manticoresoftware/manticoresearch)：`src/indexer.cpp` / `src/index_rotator.cpp` / `src/searchd.cpp` 的 rotate 实现，本页所有符号的出处。
- [Manticore 官方文档：从源数据建立索引](https://manual.manticoresearch.com/Creating_a_table/Local_tables/Plain_table)：plain 表构建与 `--rotate` 的使用方式。
- [Manticore 官方文档：kill-list 与合并](https://manual.manticoresearch.com/Advanced_usage/Kill_lists)：删除标记如何与索引合并配合回收空间。
- [Sphinx 搜索引擎历史文档](https://www.sphinxsearch.com/docs/current.html)：`.new` 文件 rotate 机制的原始设计。

## 与主核 / AI 的关系

主核 `engine/db/` 用 WAL + MVCC + 页级缓冲池组织可变存储：事务在提交点一次性发布，读者靠事务快照看到一致版本，更新是原地的。Manticore plain 表用「不可变文件族 + 后缀约定 + 指针替换」组织半静态存储：一次变更重写整套文件，发布点只有一次指针赋值，旧版本由引用计数保活。前者把复杂度放在写入路径，后者把复杂度放在构建与切换路径。

对 agent 工程的启示有三条。其一，**发布点越小越好**：`RotateIndexMT` 把预读、校验、改名都放在 `AddOrReplace` 之前，临界区里只剩一次指针替换；agent 设计多步骤产物发布时，也应把慢工作全部留在发布前。其二，**用可逆动作序列表达多步变更**：`ActionSequence_c` 的 `Defer` + 倒序 `UnRunDefers` 让「部分失败」能精确回滚到执行前状态，比靠 finally 清理可靠。其三，**状态能从外部观测推断就别存状态**：四态 rotate 只看文件头是否存在就自愈了崩溃中断；agent 的长时间任务与其维护一个内部状态机，不如把进度编码在产物的命名/存在性上，重启后重新探测即可继续。

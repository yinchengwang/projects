---
project: opensearch
feature: translog-rollover
title: Translog 的轮转：达到大小或任期变更后换文件，旧文件在提交后删除
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/translog/Translog.java
    symbols: [shouldRollGeneration, rollGeneration, syncBeforeRollGeneration, trimUnreferencedReaders, getMinGenerationForSeqNo, minGenerationForSeqNo, getCommitCheckpointFileName, getMinFileGeneration]
  - path: server/src/main/java/org/opensearch/index/translog/TranslogWriter.java
    symbols: [closeIntoReader, totalOperations, sizeInBytes, sync, getLastSyncedCheckpoint]
  - path: server/src/main/java/org/opensearch/index/translog/InternalTranslogManager.java
    symbols: [rollTranslogGeneration, shouldPeriodicallyFlush, sizeInBytesByMinGen, trimUnreferencedReaders]
  - path: server/src/main/java/org/opensearch/index/translog/DefaultTranslogDeletionPolicy.java
    symbols: [minTranslogGenRequired, getMinTranslogGenRequiredByLocks, getMinTranslogGenByAge, getMinTranslogGenBySize, getMinTranslogGenByTotalFiles]
  - path: server/src/main/java/org/opensearch/index/IndexSettings.java
    symbols: [INDEX_TRANSLOG_GENERATION_THRESHOLD_SIZE_SETTING, getGenerationThresholdSize]
  - path: server/src/main/java/org/opensearch/index/engine/InternalEngine.java
    symbols: [flush, rollTranslogGeneration]
---

# Translog 的轮转：达到大小或任期变更后换文件，旧文件在提交后删除

## 先讲个场景

一个索引持续写入，translog 文件会一直增长。如果永远只写一个文件，删除旧操作就只能靠重写整个文件，恢复也只能从头读到尾。OpenSearch 的做法是分代：任何时刻只有一个当前文件可写，代号递增；写满或主分片任期变了就"轮转"——当前文件被冻结成只读，新建一个更高代号的文件接着写。旧文件不会立即删除，而是等 Lucene 提交点覆盖了它里面的操作之后，才由清理流程回收。

轮转要回答三个问题：什么时候触发、切换的瞬间如何保证不丢写、什么时候能安全删除旧文件。第一个问题由大小阈值与任期变化共同决定；第二个问题靠"先同步再切换、冻结时留下检查点副本"来解决；第三个问题由删除策略与 Lucene 安全提交点共同裁决。这三件事串起来，才让 translog 既能无限增长地服务写入，又不会无限堆积地吃掉磁盘。

这一页沿"触发判定 → 切换动作 → 文件生命周期 → 清理回收"的主线展开。三张图分别看触发分支、多个文件随时间轮转的甘特轴，以及阈值与磁盘上同时存在的文件数量之间的关系。

<figure class="wiki-viz" data-viz="os-tlog-roll-trigger-flow" data-kind="flow-chart" data-title="轮转触条件的判定分支"></figure>

## 一句话职责

在当前 translog 达到大小阈值、主分片任期变化或 flush 时冻结旧文件、新建更高代的可写文件，并在安全提交覆盖后回收旧文件。

## 机制是什么

`Translog.shouldRollGeneration()` 是最直接的判定：拿 `current.sizeInBytes()` 与 `indexSettings.getGenerationThresholdSize().getBytes()` 比较，当前文件超过阈值就返回 true。阈值来自 `INDEX_TRANSLOG_GENERATION_THRESHOLD_SIZE_SETTING`，默认 64MB，可动态修改。设置项没有设很大的下限，源码注释给出理由：一份空 translog 文件约占 55 字节，阈值低于它会让 flush 线程陷入"每次新建文件立刻超限、立刻再轮转"的死循环；但测试场景需要小阈值，所以只保留注释警告而不强制下限。

第二个触发源是主分片任期变化。`Translog` 的类注释写明：当当前文件达到大小阈值，**或者**出现新旧操作的清晰分隔（主分片任期变化）时，当前文件以只读方式重开，新建只写文件。任期变化必须触发轮转，否则同一份日志代会混杂两个任期写出的操作——恢复时无法用文件头里的 primary term 做 fencing。`rollGeneration()` 里有一条短路：`current.totalOperations() == 0 && primaryTermSupplier.getAsLong() == current.getPrimaryTerm()` 就直接返回。空文件且任期没变不值得轮转；但空文件而任期变了，则必须轮转，让新代的文件头带上新任期。

第三个触发源是 flush。`InternalEngine.flush` 在真正 `commitIndexWriter` 之前先调 `translogManager.rollTranslogGeneration()`——提交点要指向一个确定的 translog 代，先把当前代封口，才能让"这个提交点之后的写都在下一代"这句话成立。此外 `InternalTranslogManager.shouldPeriodicallyFlush` 用 `translog.sizeInBytesByMinGen(minReferencedTranslogGeneration)` 与 flush 阈值比较，判断"未被提交覆盖的 translog 体积"是否过大——它与 64MB 的轮转阈值是两件事：前者是"多少未提交数据该触发 flush"，后者是"单个文件多大该换文件"。

`InternalTranslogManager.rollTranslogGeneration()` 是引擎侧的包装：在 `readLock` 下先 `ensureOpen()`，再调 `translog.rollGeneration()`，紧接着 `translog.trimUnreferencedReaders()`。异常分三类处理：`TranslogUploadFailedException` 直接抛出且不触发 listener（它只是远端上传失败，不是引擎故障）；`AlreadyClosedException` 通知 listener 后重抛；其他异常包装成 `TranslogException("failed to roll translog", e)` 并通知 listener。把"轮转 + 立即清理"放在同一个入口，保证每次换文件都顺手尝试回收。

真正动手的是 `Translog.rollGeneration()`。它先 `syncBeforeRollGeneration()`——这个方法只做一件事：`sync()`，但刻意放在 `writeLock` 之外，因为同步会把缓冲数据刷到磁盘、耗时较长，不能让所有写线程干等。同步完成后才进入 `writeLock`：`current.closeIntoReader()` 把可写 writer 变成只读 reader 并加入 `readers` 列表；接着断言 `Checkpoint.read(translog.ckp).generation == current.getGeneration()`，确认活检查点还指着刚封口的这一代；然后 `copyCheckpointTo(getCommitCheckpointFileName(current.getGeneration()))` 把活检查点复制成该代的冻结副本；最后 `current = createWriter(current.getGeneration() + 1)` 新建下一代。任何一步抛异常都设置 tragic 异常并关闭引擎。

<figure class="wiki-viz" data-viz="os-tlog-roll-file-timeline" data-kind="timeline-gantt" data-title="多个 translog 文件随时间轮转的时间轴"></figure>

## 数据结构长什么样

### 三代文件的角色

| 文件 | 角色 | 谁写 | 何时删 |
|---|---|---|---|
| `translog-5.tlog` | 旧代，只读 | 已封口，不再追加 | 安全提交覆盖后立即回收 |
| `translog-5.ckp` | 第 5 代冻结检查点 | 轮转时由 `copyCheckpointTo` 复制 | 与 tlog 一起删 |
| `translog.ckp` | 活检查点，永远指向当前代 | 每次 fsync 覆写 | 不删，持续更新 |

`readers` 列表按代号递增保存所有只读代，`current` 指向唯一可写代。恢复时从活检查点读出当前代号，再往下遍历每个旧代的冻结副本——这是"每代自洽"的物理基础。

### 文件头里的身份

每个 translog 文件开头是 `TranslogHeader`：codec、版本、UUID、primary term 与校验和。新建 writer 时 `createWriter` 用 `primaryTermSupplier.getAsLong()` 把当时的任期写进文件头。正因为任期变化会触发轮转，文件头里的 term 才能作为 fencing 依据——`Translog.add` 检查 `operation.primaryTerm() > current.getPrimaryTerm()` 就拒绝写入，`BaseTranslogReader.read` 检查 `op.primaryTerm() > getPrimaryTerm()` 就抛损坏异常。轮转让"一份日志代只属于一个任期"这条不变量成立。

### closeIntoReader 的锁顺序

`TranslogWriter.closeIntoReader()` 的注释专门解释锁顺序：先 `syncLock`，再 `writeLock`，最后 `synchronized(this)`。其他路径（写入、syncUpTo）的加锁顺序不同，这里按固定顺序 acquire 是为了避免死锁。拿到所有锁后先 `sync()` 把缓冲区排空，断言 `buffer == null`、`totalOffset == lastSyncedCheckpoint.offset`——冻结前所有字节都必须已经落盘并记进检查点。然后关掉 `checkpointChannel`，对远端 translog 追加一个带校验和的 footer（不 fsync，上传才是它的持久化点），返回一个持有 `getLastSyncedCheckpoint()`、channel、path、header 的只读 `TranslogReader`。

### 删除策略的四个维度

`DefaultTranslogDeletionPolicy.minTranslogGenRequired` 综合四个来源：`getMinTranslogGenRequiredByLocks()`（retention lease 与安全提交点带来的硬约束）、`getMinTranslogGenByAge()`（按保留时长）、`getMinTranslogGenBySize()`（按保留体积）、`getMinTranslogGenByTotalFiles()`（按文件数）。最终结果是 `min(max(max(minByAge, minBySize), minByNumFiles), minByLocks)`——年龄、体积、数量三者取最大值（都要满足才能回收），再与 locks 约束取最小值（locks 是最强硬下限）。这个公式说明"能删到哪"由最严格的那个条件决定。

### 序号到代的映射

`getMinGenerationForSeqNo(seqNo)` → `minGenerationForSeqNo(seqNo, current, readers)`：从当前代开始，凡是 `seqNo <= reader.getCheckpoint().maxEffectiveSeqNo()` 的只读代都纳入候选，取最小代号。它回答"某个序号可能落在哪个最早的文件里"——flush 时用它算出 `minReferencedTranslogGeneration`，恢复时用它定位重放起点，删除时用它决定保留下界。

### 轮转阈值与 flush 阈值的关系

`shouldPeriodicallyFlush` 里有一段长注释解释两个阈值的夹角。若 flush 阈值设得比轮转阈值还低，flush 会不断被触发却总指向同一个代（因为还没到 64MB 不会轮转），形成死循环。代码用 `minReferencedTranslogGeneration < translogGenerationOfNewCommit || processedCheckpoint == maxSeqNo` 来兜底：只有当新提交确实指向更靠后的代、或者所有操作都已处理完，才允许周期性 flush 继续。理解这条，才能明白"调小 generation_threshold_size 为什么会影响 flush 行为"。

<figure class="wiki-viz" data-viz="os-tlog-roll-threshold-scale" data-kind="space-scale" data-title="轮转阈值与磁盘上同时存在的 translog 文件数量"></figure>

## 怎么实现的

### 触发判定：从写路径到轮转入口

写入本身不直接触发轮转。`Translog.add` 追加操作后只更新自己的 offset 与序号；是否该换文件由外部检查点决定。引擎在 flush 时调 `rollTranslogGeneration()`，而 flush 可能来自阶梯式的多个条件：`InternalEngine.flush` 里 `hasUncommittedChanges`、`force`、`shouldPeriodicallyFlush()`、或 `getProcessedLocalCheckpoint()` 超过上次提交点记录的 checkpoint。任一成立就进入 flush 分支，先轮转再提交。大小阈值 `shouldRollGeneration()` 与任期变化这两条触发源则体现在 Translog 自身：前者由配置驱动，后者由主分片切换驱动，都会让下一次轮转真正发生。

### 同步阶段：把耗时动作挪出写锁

`rollGeneration()` 的第一行是 `syncBeforeRollGeneration()`，而它只调 `sync()`。注释写明动机：把大部分数据搬到磁盘的动作放在 `writeLock` 之外，减少持锁时间，因为写锁会阻塞所有线程。这里的 `sync()` 最终走到 `TranslogWriter.syncUpTo(Long.MAX_VALUE)`，做 `channel.force(false)` 并写活检查点。同步完成后，writer 的 `totalOffset` 与 `lastSyncedCheckpoint.offset` 对齐，才有资格被冻结。

### 冻结阶段：writer 变 reader

进入 `writeLock` 后，`current.closeIntoReader()` 在 `syncLock` → `writeLock` → `synchronized(this)` 的锁序下再做一次 `sync()`（防御性），断言缓冲已空、偏移已对齐，关掉 `checkpointChannel`，把文件通道转交给新的只读 `TranslogReader`。若这是远端 translog，还会写 footer 把"到目前为止写过的全部内容"的校验和追加到文件尾部——它位于最后同步检查点偏移之后，旧 reader 看不到；崩在 footer 之前只会留下一个没有 footer 的代，仍然合法。

### 复制冻结副本与新建代

冻结 reader 加入列表后，`rollGeneration()` 断言活检查点的 generation 仍是刚封口的代，然后 `copyCheckpointTo(translog-gen.ckp)`。这个复制用的是"临时文件 → fsync → 原子移动 → fsync 目录"的安全序列，避免复制到一半写坏检查点。随后 `createWriter(current.getGeneration() + 1)` 用 `primaryTermSupplier` 的当前值写新文件头，并同步更新 `translog.ckp` 指向新代。此刻磁盘上同时存在：旧 tlog + 旧冻结副本 + 新 tlog + 新活检查点。

### 清理阶段：先更新检查点再删文件

`trimUnreferencedReaders()` 先在 `readLock` 下比较 `getMinReferencedGen()` 与 `getMinFileGeneration()`，相等就直接返回。否则先 `sync()`，再进 `writeLock` 遍历 readers：代号小于 `minReferencedGen` 的从列表移除、关闭、删掉 tlog 与对应 ckp。删除前先把新检查点写出去（把 `minTranslogGeneration` 推到不再引用被删文件的位置）。源码注释专门说明这个顺序：若先删文件再写检查点，崩溃后会留下"检查点还指着不存在的文件"的非法状态；反过来则最多遗留一个已经不被引用但未删的文件——`recoverFromFiles` 末尾的 `deleteFilesIgnoringExceptions(minGenerationToRecoverFrom - 1)` 就是为这种情况准备的补偿。

### 失败路径：tragic 与 listener

`InternalTranslogManager.rollTranslogGeneration()` 捕获三类异常。远端上传失败单独抛出，不触发 `translogEventListener.onFailure`——因为那只是上传问题，引擎本身还健康；`AlreadyClosedException` 通知 listener 后重抛；其他异常包装成 `TranslogException` 并通知 listener，让引擎走 tragic 关闭。`Translog.rollGeneration()` 内部也有一层 try-catch：任何文件操作异常都会 `tragedy.setTragicException(e)` 并 `closeOnTragicEvent(e)`，防止"半个轮转"状态被后续写入继续使用。

### 未提交下一代的清理

`LocalTranslog` 构造时处理一个历史边界：若 `translog-${gen}.ckp` 已存在（说明上次复制过冻结副本）且 `translog-${gen+1}.tlog` 也已创建（说明开始建下一代但没把代号烘进检查点），就删掉那个未提交的下一代并告警。这段逻辑必须在 `recoverFromFiles` 之前——否则恢复会看到一个没有活检查点支撑的孤立文件，既不属于旧代也不是合法的当前代。注释里还链接了一个真实论坛案例，说明这不是假想问题。

### 轮转与恢复的闭环

恢复时 `LocalTranslog` 读到活检查点的 generation=6，从 6 往下遍历到 minTranslogGeneration：第 6 代用活检查点，第 5 代读 `translog-5.ckp`，以此类推。每个只读代都靠轮转时复制的冻结副本还原自己的边界。若清理阶段曾把第 3 代及更早的文件删掉，活检查点的 `minTranslogGeneration` 已经推进到 4，恢复就不会去找不存在的文件。轮转、冻结副本、检查点推进、删除四步共同保证恢复总能找到完整且连续的日志链。

### 尺寸统计的两个口径

`sizeInBytes()` 走 `sizeInBytesByMinGen(-1)`，统计所有代的总字节；`sizeInBytesByMinGen(minGeneration)` 只统计代号 ≥ 给定值的代。`shouldPeriodicallyFlush` 用的是后者，输入是"安全提交覆盖后仍被引用的最小代号"——它衡量的是"还未被 Lucene 提交点覆盖的 translog 体积"，而不是磁盘上所有 translog 文件的总和。这个口径差异解释了为什么删掉旧代之后，即使磁盘文件总量变化不大，周期性 flush 的压力也会下降。

## 一次操作里数据怎么变

假设索引 `index.translog.generation_threshold_size=64MB`，主分片 term=4，当前可写代是第 8 个文件（`translog-8.tlog`），已写 63MB，`translog.ckp` 指向 `generation=8, offset=63MB`。

业务继续写入 1MB。`Translog.add` 把字节追加到 writer 的缓冲，`current.sizeInBytes()` 达到 64MB。下一次检查触发 `shouldRollGeneration()`：`64MB > 64MB` 为假，严格大于才轮转；再写一条后达到 64MB+96 字节，条件成立。若此时没有 flush，大小阈值不会自动触发轮转——需要等到 flush 路径（或任期变化）真正调用 `rollTranslogGeneration()`。这是容易被误解的一点：**阈值是判定条件，flush 是调用入口**。

flush 到来，`InternalEngine.flush` 在 `flushLock` 下先 `flushActiveTranslogBatches()`，看到 `hasUncommittedChanges=true`，调 `translogManager.rollTranslogGeneration()`。包装层在 `readLock` 下 `ensureOpen()` 后进入 `Translog.rollGeneration()`：`syncBeforeRollGeneration()` 把缓冲刷到磁盘，`totalOperations()` 非零，不满足短路条件，继续。拿到 `writeLock`，`current.closeIntoReader()` 同步并关闭 writer，生成只读 reader；断言活检查点 generation=8；`copyCheckpointTo(translog-8.ckp)` 复制冻结副本；`createWriter(9)` 用 term=4 写新文件头，活检查点更新为 `generation=9, offset=headerSize`。随后 `commitIndexWriter` 把 Lucene 提交点写出去，提交点的 userData 里记着 translog UUID 与相关 checkpoint。

回到 `InternalTranslogManager.rollTranslogGeneration()`，轮转后紧接着 `trimUnreferencedReaders()`。它算出 `getMinReferencedGen()`——由删除策略综合 locks/age/size/files 得出，假设是 6。当前 readers 列表是 [3,4,5,6,7,8]（代号 3 到 8），其中 3、4、5 小于 6：先从列表移除并关闭，再删 `translog-3.tlog`/`translog-3.ckp` 等文件。删除前活检查点的 `minTranslogGeneration` 已推进到 6，保证重启恢复从 6 开始。

现在主分片切换到 term=5。新主分片上任后下一次写入前会触发一次轮转：`current.totalOperations()` 可能为 0，但 `primaryTermSupplier.getAsLong()=5` 与 `current.getPrimaryTerm()=4` 不同，短路条件不成立，轮转照常发生。`createWriter(10)` 把 term=5 写进 `translog-10.tlog` 的文件头。旧第 9 代的检查点冻结在 term=4 的边界上——恢复时若读到 term=5 的操作出现在 term=4 的文件里，`BaseTranslogReader.read` 会抛 `TranslogCorruptedException`，这正是"任期变化必须轮转"的意义。

再看崩溃插曲。假设复制冻结副本成功、但 `createWriter(9)` 之前宕机：磁盘上 `translog-8.ckp` 已存在，`translog-9.tlog` 不存在，活检查点仍指向 8——恢复走正常路径。若 `createWriter(9)` 已创建文件但还没来得及把 generation=9 写进活检查点就宕机，`LocalTranslog` 构造时会看到"冻结副本存在 + 下一代文件存在但为空/仅头部"，按那段历史逻辑删掉未提交的 `translog-9.tlog` 并告警，再从第 8 代恢复、重建第 9 代。两个崩溃点都有明确归宿。

最后看磁盘占用的稳态。若每 64MB 轮转一次、删除策略保留最近 N 代或最近 X 分钟，那么同时存在的 tlog 数量约等于"未提交覆盖的代数 + 保留窗口内的代数"。把 generation_threshold_size 调小会缩短单文件、增加文件数，让删除更细粒度但元数据开销更大；调大则相反。这就是 `space-scale` 图要表达的权衡。

## 关键取舍

第一组取舍是"一个无限增长的文件 vs 多代固定大小文件"。分代让删除能以文件为单位整批回收，也让恢复能按冻结副本逐段定位；代价是更多文件、更多检查点副本、以及维护代际连续性的复杂度。轮转协议里那一长串断言与补偿逻辑，都是为保证"代连续、任期单调"。

第二组取舍是"在写锁里同步 vs 锁外同步再切换"。`syncBeforeRollGeneration()` 刻意把耗时的 `channel.force` 放在写锁外，减少阻塞窗口；代价是同步与冻结之间有一个时间窗，期间可能有新写进来。这个窗口由"冻结时再次 sync + 断言 offset 对齐 + 新 writer 从新代开始"来兜底——新写要么进旧代被完整冻结，要么进新代，不会丢。

第三组取舍是"轮转后立刻删 vs 等安全提交再删"。轮转后立即回收最省磁盘，但旧代可能还被未完成的恢复或 retention lease 引用。`trimUnreferencedReaders()` 走删除策略的综合判定，宁可多留几代也不误删——恢复正确性优先于磁盘占用。

## 边界与常见误解

- **以为达到阈值就立刻轮转**：不是。阈值只是 `shouldRollGeneration()` 的判定，真正触发要等 flush 路径或任期变化调用 `rollTranslogGeneration()`；且判定用严格大于，恰好等于阈值不轮转。

- **以为轮转会顺手 flush Lucene**：不是。轮转只换 translog 文件、写冻结副本；`commitIndexWriter` 是 flush 里随后单独做的。轮转让提交点有确定的代可指，但两件事分开执行。

- **以为旧文件轮转后立刻删除**：不是。先冻结成只读 reader，等安全提交覆盖 + 删除策略允许，才由 `trimUnreferencedReaders()` 回收；轮转入口只是"顺手尝试清理"。

- **以为空文件也会轮转**：`rollGeneration()` 有短路：空文件且任期未变直接返回。但空文件而任期变了必须轮转，好让新代文件头带上新任期——这是 fencing 的需要。

- **以为检查点复制就是 `Files.copy`**：不是。`copyCheckpointTo` 走临时文件 + fsync + ATOMIC_MOVE + fsync 目录，任一步失败都不破坏原冻结副本；这是恢复入口的安全要求。

- **以为删除顺序无关紧要**：不是。必须先推进检查点的 `minTranslogGeneration` 再删文件；反过来崩溃会留下"检查点指着不存在文件"的状态。多留一个未引用文件比少一个文件安全得多。

- **以为 `sizeInBytes()` 决定周期性 flush**：不是。`shouldPeriodicallyFlush` 用 `sizeInBytesByMinGen(minReferencedTranslogGeneration)`，只算未被提交覆盖的部分；磁盘上所有 tlog 的总大小不是它的输入。

## 源码落点

- `server/src/main/java/org/opensearch/index/translog/Translog.java`：`shouldRollGeneration`、`rollGeneration`、`syncBeforeRollGeneration`、`trimUnreferencedReaders`、`getMinGenerationForSeqNo`、`getCommitCheckpointFileName`。
- `server/src/main/java/org/opensearch/index/translog/TranslogWriter.java`：`closeIntoReader` 的锁序、冻结前同步、footer 写入与只读 reader 构造。
- `server/src/main/java/org/opensearch/index/translog/InternalTranslogManager.java`：`rollTranslogGeneration` 的异常分派、`shouldPeriodicallyFlush` 的双阈值判定。
- `server/src/main/java/org/opensearch/index/translog/DefaultTranslogDeletionPolicy.java`：`minTranslogGenRequired` 的四维综合公式。
- `server/src/main/java/org/opensearch/index/IndexSettings.java`：`INDEX_TRANSLOG_GENERATION_THRESHOLD_SIZE_SETTING` 默认 64MB 与下限考量。
- `server/src/main/java/org/opensearch/index/engine/InternalEngine.java`：`flush` 中先轮转再 `commitIndexWriter` 的顺序。

## 参考

- [OpenSearch 官方文档：translog 设置](https://opensearch.org/docs/latest/indexing/)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)
- [Apache Lucene 官方文档：IndexWriter commit 与近实时读取](https://lucene.apache.org/core/)

## 与主核 / AI 的关系

轮转不参与向量打分，却决定向量写入能保留多久、恢复要多快。大批量向量导入会产生大量未 flush 的 translog 操作，`index.translog.generation_threshold_size` 决定这些操作被切成多少个文件：调小让每代更小、清理更及时，但目录里同时存在的文件更多；调大减少文件数，却让一次恢复要读更长的代。对"导入后立即重启"的 RAG 场景，恢复要从活检查点指向的代往回遍历每个冻结副本——轮转时复制的 `translog-gen.ckp` 正是让每段恢复边界自洽的关键。理解轮转与清理的分离，才能解释"为什么 bulk 之后磁盘上还留着好几个 translog 文件"——不是清理失效，而是安全提交还没覆盖到它们，删除策略不允许提前回收。

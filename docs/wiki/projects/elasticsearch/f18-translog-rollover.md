---
project: elasticsearch
feature: translog-rollover
title: Translog 的轮转：达阈值换文件，提交后回收旧代
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/translog/Translog.java
    symbols: [Translog, shouldRollGeneration, rollGeneration, syncBeforeRollGeneration, getFilename, getCommitCheckpointFileName, createWriter, trimUnreferencedReaders, minGenerationForSeqNo]
  - path: server/src/main/java/org/elasticsearch/index/IndexSettings.java
    symbols: [INDEX_TRANSLOG_GENERATION_THRESHOLD_SIZE_SETTING, getGenerationThresholdSize, setGenerationThresholdSize]
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, rollTranslogGeneration, shouldRollTranslogGeneration, flushHoldingLock]
  - path: server/src/main/java/org/elasticsearch/index/shard/IndexShard.java
    symbols: [IndexShard, afterWriteOperation, shouldRollTranslogGeneration, flushOrRollRunning]
  - path: server/src/main/java/org/elasticsearch/index/translog/TranslogWriter.java
    symbols: [TranslogWriter, closeIntoReader, sync, getCheckpoint, totalOperations]
---

# Translog 的轮转：达阈值换文件，提交后回收旧代

## 先讲个场景

一个分片持续接收写入，每一条操作都先以追加的方式落进当前 translog 文件。如果这个文件一直写下去，它会长到几十 GB：恢复时要把整个文件扫描一遍，一个损坏的尾部字节就能让整个分片无法加载，删除也无法按代回收。ES 的做法是把日志切成一代一代：当前文件写到一定大小，就封存为只读，然后开一个新的代号继续写。旧文件在安全提交推进、不再被任何快照引用后删除。

轮转看起来只是"换一个文件写"，但它牵动了 durability 路径上几乎每一条不变量：切换前必须先把缓冲刷到磁盘，否则封存的 reader 拿不到完整数据；切换时要给旧代固化一份提交检查点，否则灾难恢复读不到它最后的已同步偏移；切换后老代要能被删除策略安全回收，否则磁盘会被无引用的日志撑爆。此外，轮转的触发并非只有"文件大小"一个条件——主 term 变化也要切，让新旧主分片的操作在物理文件上分离。把这些条件、顺序与善后讲清楚，才算真正理解 translog 为什么能"无限写下去又不失控"。

<figure class="wiki-viz" data-viz="es-roll-trigger-flow" data-kind="flow-chart" data-title="轮转触发条件的判定链"></figure>

## 一句话职责

Translog 轮转是在当前日志达到大小阈值或主 term 变化时，先同步数据、封存旧文件并固化其检查点，再开一代新文件继续写，随后由删除策略回收已提交且无引用的老代。

## 机制是什么

### 两个触发条件：大小阈值与主 term 变化

`Translog` 的类注释写得很明白：当当前文件达到 `INDEX_TRANSLOG_GENERATION_THRESHOLD_SIZE_SETTING`，或者出现"新旧操作的清晰分界"（主 term 变化）时，当前文件被重开为只读，新的只写文件被创建。大小阈值是常规路径：写入越猛，越频繁地切文件。主 term 变化是事件路径：分片换了主分片，新 term 的操作必须落进新文件，这样恢复时能按文件边界区分"哪个 term 写了哪些操作"，不必逐条解析每条记录的 `primaryTerm()`。这两条条件共用同一套轮转动作，但触发源完全不同——一个是持续累积的量，一个是离散的集群事件。

### 触发判定是一次读锁下的大小比较

`shouldRollGeneration()` 的实现很短：取 `indexSettings.getGenerationThresholdSize().getBytes()` 作为阈值，加 `readLock`，比较 `current.sizeInBytes() > threshold`。注意是严格大于，且读锁保护的是 `current` 这个可替换的引用——轮转发生时会加写锁换掉它，读锁保证比较时拿到的是一份稳定的 writer。阈值默认是 64MB（`ByteSizeValue.of(64, ByteSizeUnit.MB)`）。源码注释特意提醒：空 translog 占 55 字节，阈值若低于它，flush 线程会陷入"每次新建文件就已超阈值"的死循环，不断轮转；但为了测试方便，没有设一个很大的下限。这说明阈值是一个可被测试调小的旋钮，而不是一个固定常量。

### 触发在写入之后异步进行

轮转不在写入线程里同步执行。`IndexShard.afterWriteOperation()` 在每次写操作后检查 `shouldPeriodicallyFlush() || shouldRollTranslogGeneration()`，若需要则通过 `AtomicBoolean flushOrRollRunning` 的 CAS 保证同一时刻只有一个轮转/flush 任务，再投递到 `ThreadPool.Names.FLUSH` 线程池异步执行。这里有个重要细节：flush 隐式包含 roll——注释写"flush implicitly executes a translog generation roll"，所以若已决定 flush，就不必再单独判断 roll。这避免了两个任务并发改同一批代。CAS 标志在回调完成后复位并再次调用 `afterWriteOperation()`，把"任务执行期间又攒够了新阈值"的情况接住。

### 轮转本体：同步、封存、固化、新建

`Translog.rollGeneration()` 是核心动作。它先调 `syncBeforeRollGeneration()`（内部就是 `sync()`），把缓冲里的数据搬到磁盘，目的是缩短后面写锁的持有时间——写锁会阻塞所有写线程，磁盘 IO 不该在锁内做。随后有一个短路：若 `current.totalOperations() == 0` 且 `primaryTermSupplier.getAsLong() == current.getPrimaryTerm()`，说明文件是空的且 term 没变，没必要切。真正切换时加 `writeLock`，依次做四件事：`current.closeIntoReader()` 把 writer 转成只读 reader 并加入 `readers`；断言当前检查点的 `generation` 与 writer 一致；`copyCheckpointTo(translog-{gen}.ckp)` 把旧代最后检查点原子固化；`createWriter(current.getGeneration() + 1)` 建新文件。任何一步抛异常都走 `tragedy.setTragicException(e)` 与 `closeOnTragicEvent(e)`，把 translog 标记为悲剧性失败，绝不在半切换状态下继续服务。

### 封存 reader 时先同步再关通道

`TranslogWriter.closeIntoReader()` 的锁序值得单独看：它按 `syncLock → writeLock → synchronized(this)` 的顺序拿锁，注释明确说这是为了和 `syncUpTo()`（先 syncLock 后 synchronized）以及普通写入（先 writeLock 后 synchronized）避免死锁。进入后先调 `sync()`，再用三条断言证明封存前提：`buffer == null`（缓冲已清空）、`checkChannelPositionWhileHandlingException(totalOffset)`（通道位置对齐）、`totalOffset == lastSyncedCheckpoint.offset`（最后偏移与已同步检查点一致）。断言通过后以 CAS 把 `closed` 从 false 翻到 true，关闭检查点通道。这套断言就是"封存的一定是已同步完整数据"的运行时证明。

### 旧代回收：轮转只是切，删除是另一条路径

轮转本身不删文件。`InternalEngine.rollTranslogGeneration()` 把两步串起来：先 `translog.rollGeneration()`，再 `translog.trimUnreferencedReaders()`。后者按安全提交位置与保留锁算出最小需要代，逐个关闭并删除更老的 reader（这条路径在删除策略那篇已详述）。engine 层还负责失败分级：`AlreadyClosedException` 走 `failOnTragicEvent`，其他异常 `failEngine("translog trimming failed", e)` 并包成 `EngineException`。也就是说，轮转 OpenFile 失败与删除失败都会让分片失败，而不是留一个"切了一半"的 translog 继续接写。

### 文件命名与检查点配对

`Translog.getFilename(gen)` 生成 `translog-{gen}.tlog`，`getCommitCheckpointFileName(gen)` 生成 `translog-{gen}.ckp`。代号单调递增，命名即排序——恢复时从当前检查点的 `generation` 往下遍历，靠文件名就能定位每一代，不依赖目录枚举顺序。每个非当前代都有一个配对的提交检查点，是"最后已同步检查点"的 fsync 副本；当前代用 `translog.ckp`。这套"当前 + 每代"的双层结构让轮转后的旧代仍可被恢复读取，而当前代继续高频更新小检查点。

<figure class="wiki-viz" data-viz="es-roll-timeline" data-kind="timeline-gantt" data-title="多代 translog 随时间轮转的时间轴"></figure>

## 数据结构长什么样

### 三份文件构成一代的完整状态

一代活跃的 translog 由三份文件描述：数据文件 `translog-N.tlog`（追加写，封存后只读）、当前检查点 `translog.ckp`（指向当前代号与已同步偏移，每次 fsync 覆盖）、以及封存后固化的 `translog-N.ckp`。新代建立时，`createWriter` 先写 header，用 header 尺寸作初始 offset 建空检查点并落盘——所以一个刚轮转出来的空文件也有合法检查点，指向 header 之后，恢复时读它正好什么都没有。

### writer 到 reader 的角色转换

轮转前，`current` 是 `TranslogWriter`，持有写通道、缓冲、`syncLock` 与 `lastSyncedCheckpoint`。轮转后，它变成 `TranslogReader` 追加到 `readers` 列表末尾，`current` 被新 writer 取代。`readers` 的注释写明"保证按 translog generation 排序"——这个顺序是 `recoverFromFiles` 末尾 `Collections.reverse` 建立的，删除循环的提前 `break` 也依赖它。角色转换是不可逆的：reader 不再接受写入，只提供按偏移随机读与快照。

### 阈值的配置载体

`INDEX_TRANSLOG_GENERATION_THRESHOLD_SIZE_SETTING` 是 `Setting<ByteSizeValue>`，默认 64MB，通过 `scopedSettings.get` 读进 `IndexSettings.generationThresholdSize` 字段。`setGenerationThresholdSize` 注册为 settings update consumer，意味着阈值可以在索引运行时动态改——不需要重启索引就能调轮转频率。这个字段被 `getGenerationThresholdSize()` 暴露给 `shouldRollGeneration()`，是"配置"通到"判定"的唯一桥梁。

### 触发标志是一个 AtomicBoolean

`flushOrRollRunning` 是 `IndexShard` 上的原子布尔，保护"同一时刻只有一个 flush/roll 任务"。它不是锁——注释明确说"we can not protect with a lock since we release on a different thread"：任务投递到线程池后，提交线程已经返回，释放标志发生在另一个线程上，普通锁无法表达这种跨线程生命周期。原子 CAS 是这里唯一合适的原语：抢到标志的线程负责投递，回调线程负责复位。

### 异常状态是一个 TragicExceptionHolder

`Translog.tragedy` 是 `TragicExceptionHolder`，轮转失败时把异常写进去。之后任何操作都会看到这个"悲剧"状态并拒绝服务，直到分片重启。这与"返回错误但继续跑"不同：translog 一旦可能处于半切换状态，继续写入会让恢复起点变得不可信。用显式状态把失败钉死，是 durability 路径的一贯选择。

### 代号与 term 的双重坐标

每条操作记录带 `primaryTerm()`，而每代文件也有自己的 term（写在 header 里）。轮转以 term 变化为分界，等于用文件边界给 term 建了索引：恢复时不必读每条记录再判断 term，只要看文件的 header 就知道这批操作属于哪个 term。`BaseTranslogReader.read` 还会校验"记录的 term 不新于文件 header 的 term"，防止把错代的记录混进来。

<figure class="wiki-viz" data-viz="es-roll-threshold-scale" data-kind="space-scale" data-title="轮转阈值与磁盘上文件数量的关系"></figure>

## 怎么实现的

### 第一步：写后检查触发条件

每次写操作返回前，`IndexShard.afterWriteOperation()` 做一次廉价判断：`shouldPeriodicallyFlush()` 或 `shouldRollTranslogGeneration()`。后者一路转发到 `Translog.shouldRollGeneration()`，在读锁下比较 `current.sizeInBytes()` 与阈值。这个检查刻意做得很轻——它发生在每一条写入的热路径上，只是一次 long 比较与一次锁获取，不做 IO。

### 第二步：用 CAS 抢占调度权

若判定需要轮转，`flushOrRollRunning.compareAndSet(false, true)` 抢标志。抢不到就说明已有任务在跑，直接返回；抢到了还要"再检查一次"——注释解释了竞态：前一轮任务可能在你判断与抢标志之间完成并复位，导致多跑一次。二次判断后若 `shouldPeriodicallyFlush()` 为真就投递 flush（因为 flush 隐式含 roll），否则投递一个 roll 的 `AbstractRunnable` 到 FLUSH 线程池。

### 第三步：锁外先同步

`rollGeneration()` 进入后第一件事是 `syncBeforeRollGeneration()`，也就是 `sync()`。它在拿写锁之前完成，把缓冲数据刷到通道并 fsync。这一步是性能优化而非正确性要求——写锁会阻塞所有写线程，把慢速磁盘 IO 挪到锁外能显著缩短停顿。注释直言"make sure we move most of the data to disk outside of the writeLock"。

### 第四步：空文件与同 term 的短路

同步后检查 `current.totalOperations() == 0 && primaryTermSupplier.getAsLong() == current.getPrimaryTerm()`。空文件不需要封存——没有操作可恢复；term 没变时也没有"分界"需求。这个短路避免每次检查都切一个空文件：刚轮转出的新代可能还没写入就又触发了检查（例如阈值被调得很低），短路让它继续用当前文件。注意短路条件里 term 相等是"与"关系的一部分——term 变了即使文件为空也要切，因为分界本身有意义。

### 第五步：写锁内完成四步切换

拿写锁后，`ensureOpen()` 确认未关闭，然后顺序执行：`closeIntoReader()` 封存旧 writer 并加入 readers；断言当前检查点代号一致，这是"检查点与 writer 配对"的自检；`copyCheckpointTo` 把检查点原子复制到 `translog-{gen}.ckp`（临时文件、数据 fsync、原子 move、目录 fsync 四步，详见检查点那篇）；`createWriter(gen + 1)` 建新文件并写空检查点。任何异常都设置悲剧状态、关闭 translog、重新抛出。写锁保证这四步对外原子——读线程看到的要么全是旧代，要么全是新代。

### 第六步：engine 串联回收并分级失败

回到 engine 层，`InternalEngine.rollTranslogGeneration()` 在 `rollGeneration()` 返回后立刻 `trimUnreferencedReaders()`，把已提交且无引用的老代删掉。删除与切换放在同一个 try 块里，任何异常都经 `failEngine` 处理：关闭指定为 `translog trimming failed`，包成 `EngineException` 抛出。这样"切了新文件但没删老文件"的中间态不会作为可服务状态存在——要么整体成功，要么分片失败等待恢复重建。

## 一次操作里数据怎么变

跟踪一次写入如何把当前代推过阈值，再到新代接手。

| 步 | 输入 | 文件/状态变化 | 关键不变量 |
|---|---|---|---|
| 0 | 当前代 N 已写 63MB | `current` = writer(N)，`translog.ckp` 指向 N | 阈值 64MB 尚未越过 |
| 1 | 追加一条 2MB 操作 | `current.sizeInBytes()` = 65MB | 写后检查发现超阈值 |
| 2 | CAS 抢标志并投递 | `flushOrRollRunning` = true | 同一时刻只有一个任务 |
| 3 | 锁外 `sync()` | 缓冲清空，`lastSyncedCheckpoint.offset` 对齐 | 封存前数据已落盘 |
| 4 | 写锁内封存 N | `readers` 追加 reader(N)，固化 `translog-N.ckp` | 检查点代号 = writer 代号 |
| 5 | 建新代 N+1 | `current` = writer(N+1)，空检查点 | 代号严格单调递增 |
| 6 | `trimUnreferencedReaders()` | 已提交老代从磁盘删除 | 先推进检查点后删文件 |

### 为什么同步要放在写锁外

写锁互斥所有读写线程。若 `sync()`（含 fsync）在锁内做，一次轮转的停顿就是一次磁盘 fsync 的时长——在高吞吐写入场景下可能导致秒级卡顿。把同步挪到锁外后，锁内只剩"转 reader + 复制小检查点 + 建新文件"这些快操作。代价是同步与切换之间有一个窗口：新写入可能在这期间落到旧文件。这是可接受的——`closeIntoReader()` 内部再次 `sync()`，把窗口内的数据也刷掉，并用 `totalOffset == lastSyncedCheckpoint.offset` 断言收口。

### 空文件短路的实际意义

假设阈值被测试调成 100 字节（源码注释说小阈值对测试有用）。一个空 translog 已有 55 字节 header，写入一条小操作就超阈值。若没有短路，轮转会不断切出只含一条操作的文件。短路让空文件继续被复用（只要 term 不变），避免了"每写一条就切一次"的病态行为。这也解释了为什么阈值下限没有设很大——正确性由短路保证，不由阈值下限保证。

### term 变化为什么必须切文件

主 term 是选举产生的单调递增编号，代表"哪一任主分片"。新主分片接手时，旧 term 的残余操作可能还在副本上重放。若新旧 term 的操作混在同一文件，恢复时只能逐条读 `primaryTerm()` 才能区分；切文件后，文件 header 里的 term 就是一批操作的边界。`BaseTranslogReader.read` 还用"记录 term 不新于 header term"做交叉校验——这是靠文件边界换来的廉价不变量。短路条件里 term 相等才允许不切，正是为了保住这条边界。

### 切换失败为什么让分片退出

半切换状态意味着：`current` 可能已是新 writer，但旧代的提交检查点还没固化；或者 reader 已加入列表，但检查点复制失败。此时继续接写会让恢复读到不一致的检查点。ES 选择把异常写进 `tragedy` 并 `closeOnTragicEvent`，让分片不可用，由集群重分配与 peer recovery 重建。这种"宁可停机不可静默错"的取舍在 durability 路径上反复出现——检查点损坏、header 校验失败、删除失败都是同一模式。

### 轮转与删除的分工边界

轮转只负责"切"，删除只负责"删"：`rollGeneration()` 从不删文件，`trimUnreferencedReaders()` 从不建文件。两者通过 `readers` 列表与 `minGenerationForSeqNo` 衔接——后者把安全提交序号翻译成仍需要的最小代。这种分工让两个动作可以独立测试：轮转测试只需构造 writer，删除测试只需构造 reader 列表。代价是 engine 层必须显式串联两者，漏掉一处就会有"切了不删"的泄漏——`InternalEngine.rollTranslogGeneration()` 的 try 块就是这条串联的落点。

## 关键取舍

### 文件大小触发 vs 时间触发

清单里提到"大小或时间阈值"，但源码里真正的内建触发是大小（`sizeInBytes() > threshold`）与 term 变化，时间维度来自 flush 的周期调度而非 translog 自身。好处是判定确定、无定时器误差；代价是低流量分片可能长时间不轮转，文件里的操作数很少但存活很久——不过这没有正确性问题，恢复扫一个小文件很快。

### 异步投递 vs 同步切换

轮转由 `afterWriteOperation()` 异步投递，写入线程不等切换完成。好处是写入延迟不受 fsync 影响；代价是阈值被越过之后仍有一小段窗口继续往旧文件写，直到任务真正执行。这个窗口由 `closeIntoReader()` 的二次 `sync()` 兜住，且 CAS 保证不会堆积多个任务。

### 先同步后切 vs 切完再同步

选择锁外先 `sync()`、锁内 `closeIntoReader()` 再 `sync()`，用两次同步换一次短锁。好处是并发写入几乎不停顿；代价是做了两次同步（第二次通常只刷窗口内少量数据）。在 durability 已经要求 fsync 的前提下，多一次小同步的开销远小于长时间持写锁。

### 空文件短路 vs 一律切

允许空文件与同 term 不切，省掉无意义的元数据操作与小文件碎片；代价是"文件超过阈值"不再是一个精确的即时信号——可能已超阈值但没切（空文件场景），下一次写入才触发。考虑到轮转本就是后台后台任务，这点延迟无关紧要。

## 边界与常见误解

**误解一：以为轮转会删除旧文件。** `rollGeneration()` 只封存与新建；删除由 `trimUnreferencedReaders()` 完成，两者在 engine 层串联。

**误解二：以为触发只看文件大小。** 还有主 term 变化这条事件路径，短路条件里 term 相等才允许不切。

**误解三：以为轮转在写入线程里同步完成。** 它由 `afterWriteOperation()` 投递到 FLUSH 线程池异步执行，用 `flushOrRollRunning` CAS 保证唯一。

**误解四：以为阈值有下限保护。** 源码注释明确不加大的下限，因为空文件 55 字节、小阈值会导致死循环轮转——但空文件短路已经把这个风险挡住。

**误解五：以为封存 reader 不需要再同步。** `closeIntoReader()` 内部仍会 `sync()`，并用 `totalOffset == lastSyncedCheckpoint.offset` 断言证明封存数据完整。

**误解六：以为 `closeIntoReader()` 的锁序无关紧要。** 它严格按 `syncLock → writeLock → synchronized(this)`，与 `syncUpTo()` 和普通写入的锁序配合避免死锁，源码有专门注释。

**误解七：以为检查点只有一个文件。** 当前代用 `translog.ckp`，旧代封存时固化 `translog-N.ckp`，由 `copyCheckpointTo` 原子复制生成。

**误解八：以为轮转失败会重试。** 异常写入 `tragedy` 并 `closeOnTragicEvent`，分片失败退出，由恢复重建——不会在半切换状态下继续服务。

**误解九：以为 flush 与 roll 是两个独立任务。** `afterWriteOperation()` 里 flush 已隐式包含 roll，决定 flush 后不再单独判断 roll，避免并发改同一批代。

**误解十：以为 `readers` 列表顺序无所谓。** 恢复用 `Collections.reverse` 建立升序，删除循环靠这个顺序提前 `break`；顺序错了会把还需要的代删掉。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/translog/Translog.java` | `shouldRollGeneration` / `rollGeneration` / `closeIntoReader` / `createWriter` | 触发判定与四步切换 |
| `server/src/main/java/org/elasticsearch/index/IndexSettings.java` | `INDEX_TRANSLOG_GENERATION_THRESHOLD_SIZE_SETTING` / `getGenerationThresholdSize` / `setGenerationThresholdSize` | 阈值配置与动态更新 |
| `server/src/main/java/org/elasticsearch/index/shard/IndexShard.java` | `afterWriteOperation` / `flushOrRollRunning` | 写后检查与异步调度 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `rollTranslogGeneration` / `trimUnreferencedReaders` | 切换与回收串联、失败分级 |
| `server/src/main/java/org/elasticsearch/index/translog/TranslogWriter.java` | `closeIntoReader` / `sync` / `totalOperations` | 封存前的同步与空文件判定 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`Translog.rollGeneration` 与 `IndexShard.afterWriteOperation` 的源码出处。
- [Elasticsearch translog 文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules-translog.html)：日志保留、轮转与恢复语义的官方说明。
- [Elasticsearch 索引模块设置](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules.html)：`index.translog.generation_threshold_size` 的配置说明。

## 与主核 / AI 的关系

主核 WAL 按段滚动，ES translog 按代轮转，两者都在回答"日志如何无限增长又不失控"。五条可迁移经验：

1. **触发判定要廉价。** `shouldRollGeneration()` 只做一次读锁下的 long 比较，放在每条写入的热路径上也几乎无成本。
2. **慢 IO 移出互斥区。** 先锁外 `sync()` 再锁内切换，用一次额外的小同步换并发写入不停顿。
3. **用原子标志管跨线程生命周期。** `flushOrRollRunning` 的 CAS 而非锁，因为标志在提交线程抢、在回调线程放。
4. **封存前用断言证明完整性。** `buffer == null`、`totalOffset == lastSyncedCheckpoint.offset` 三条断言把"封存的一定已同步"变成运行时可证事实。
5. **失败要钉死而非重试。** 半切换状态写入 `tragedy` 并让分片退出，由恢复重建——比带着可疑检查点继续服务安全得多。

---
project: opensearch
feature: translog-deletion-policy
title: TranslogDeletionPolicy：按提交位置算出可删除的日志代
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/translog/TranslogDeletionPolicy.java
    symbols: [TranslogDeletionPolicy, minTranslogGenRequired, getMinTranslogGenBySize, getMinTranslogGenByAge, getMinTranslogGenByTotalFiles, acquireTranslogGen, getMinTranslogGenRequiredByLocks, setLocalCheckpointOfSafeCommit]
  - path: server/src/main/java/org/opensearch/index/translog/DefaultTranslogDeletionPolicy.java
    symbols: [DefaultTranslogDeletionPolicy, minTranslogGenRequired, retentionSizeInBytes, retentionAgeInMillis, retentionTotalFiles]
  - path: server/src/main/java/org/opensearch/index/translog/Translog.java
    symbols: [trimUnreferencedReaders, getMinReferencedGen, deleteReaderFiles, acquireRetentionLock, getMinGenerationForSeqNo, minGenerationForSeqNo]
  - path: server/src/main/java/org/opensearch/index/IndexSettings.java
    symbols: [INDEX_TRANSLOG_RETENTION_AGE_SETTING, INDEX_TRANSLOG_RETENTION_SIZE_SETTING, INDEX_TRANSLOG_RETENTION_TOTAL_FILES_SETTING]
  - path: server/src/main/java/org/opensearch/index/engine/CombinedDeletionPolicy.java
    symbols: [updateRetentionPolicy, setLocalCheckpointOfSafeCommit]
  - path: server/src/main/java/org/opensearch/index/translog/TruncateTranslogAction.java
    symbols: [minTranslogGenRequired]
---

# TranslogDeletionPolicy：按提交位置算出可删除的日志代

## 先讲个场景

一个持续写入的分片，translog 会随着一次次的 generation roll 不断产生新文件：writer 写满或被 flush 触发后 rollGeneration，把当前的 writer 封成只读的 reader，再开一个更大代号的 writer。只要写入不停，`.tlog` 文件就会一个接一个堆在磁盘上。如果这些文件永不删除，磁盘迟早被撑爆——一个高吞吐集群一天能产生几十 GB 的 translog。但反过来，如果删得太激进，把某个还没纳入 Lucene 提交点、又可能被 peer recovery 或基于操作的恢复用到的代删掉了，节点一旦崩溃就再也无法把未提交的写补回来，数据就真的丢了。

于是这里需要一个明确的裁判：它既知道"集群已经安全提交到哪个位置"（safe commit 的 local checkpoint），又知道"其他组件还占着哪些文件"（快照持有的 retention lock），还知道用户配置的保留上限（大小、时间、文件数）。它会算出一个"最小必须保留的代"，凡是代号比它小的文件都可以安全删除。这个裁判就是 `TranslogDeletionPolicy`。理解这一页的关键是抓住"算"与"删"的分工：策略本身只负责算出一个下界数字，真正执行删除的是 `Translog.trimUnreferencedReaders`；策略把复杂的保留决策收敛成一个 long 型的 generation，执行方拿到数字就照着删。

<figure class="wiki-viz" data-viz="os-tdp-min-gen-steps" data-kind="step-machine" data-title="提交后计算可删除文件范围的步骤"></figure>

## 一句话职责

综合安全提交位置、活跃快照锁与用户保留上限，算出必须保留的最小 translog 代，比它更旧的文件即可安全删除。

## 机制是什么

`TranslogDeletionPolicy` 是一个抽象基类，标注了 `@PublicApi(since = "1.0.0")`，允许插件通过 `EnginePlugin.getCustomTranslogDeletionPolicyFactory()` 覆盖默认行为。它自己不实现任何保留算法，只维护两类状态：一是 `localCheckpointOfSafeCommit`，表示 Lucene 的 safe commit 已经覆盖到的 local checkpoint；二是 `translogRefCounts`，一个 `Map<Long, Counter>`，记录每一个被快照占住的 translog 代上有多少个活跃的 retention lock。`acquireTranslogGen` 给某个代加一把锁，返回一个 `Releasable`，关闭时通过 `releaseTranslogGen` 减回去，减到零就把这个键从 map 里移除。这套锁保证"只要还有人拿着我这条快照，这一代及其之后的 translog 都不会被删"。

真正做决策的是 `DefaultTranslogDeletionPolicy`。它有三个可动态更新的保留参数：`retentionSizeInBytes`、`retentionAgeInMillis`、`retentionTotalFiles`，分别来自索引设置 `INDEX_TRANSLOG_RETENTION_SIZE_SETTING`（默认 512MB）、`INDEX_TRANSLOG_RETENTION_AGE_SETTING`（默认 12 小时）与 `INDEX_TRANSLOG_RETENTION_TOTAL_FILES_SETTING`（默认 100，仅测试用、未注册为可配置）。核心方法 `minTranslogGenRequired(readers, writer)` 把四个维度各自算出的"最小必需代"合并成一个最终下界：小于它的都可以删。

四个维度各有独立算法。`getMinTranslogGenBySize` 从当前 writer 开始，把它的字节数算进去，然后从最新 reader 往最旧方向累加 reader 的字节，直到总大小达到保留上限为止，返回此时那个 reader 的 generation。`getMinTranslogGenByAge` 从最旧 reader 开始扫，遇到第一个"最后修改时间距现在不超过保留时长"的 reader 就返回它的 generation——意思是比它更旧的文件都超龄了，可以删；如果一个都没命中就返回 writer 的 generation。`getMinTranslogGenByTotalFiles` 是文件数兜底：从 writer 算一个文件开始，往旧方向数 reader，数到保留文件数上限就停。`getMinTranslogGenRequiredByLocks` 直接取 `translogRefCounts` 里所有键的最小值，也就是被快照占住的最旧那一代。

合并逻辑很有讲究，写在 `DefaultTranslogDeletionPolicy.minTranslogGenRequired` 里：先算 age 与 size 两条，若两者都返回 `Long.MIN_VALUE`（都表示"禁用该维度"），就把 `minByAgeAndSize` 置成 `Long.MAX_VALUE`，否则取两者较大值——较大意味着更保守、保留更多。接着把 age/size 结果与 totalFiles 结果再取 max（`Math.max(minByAgeAndSize, minByNumFiles)`），同样朝"多留"方向靠。最后一步和锁结果取 `Math.min`：因为锁是硬性约束，任何被占住的代都不能越过，所以最终值必须不大于最旧的锁代。一句话总结：**保留类维度取 max（谁要求多留就听谁的），锁类维度取 min（锁不允许越过就绝不越过）**。

## 数据结构长什么样

| 状态 | 类型 | 作用 |
|---|---|---|
| `localCheckpointOfSafeCommit` | long | safe commit 覆盖到的 checkpoint，初始为 `SequenceNumbers.NO_OPS_PERFORMED`，只能前进不能倒退 |
| `translogRefCounts` | `Map<Long, Counter>` | 每代一个计数器，记录活跃的 retention lock 数 |
| `retentionSizeInBytes` | long | 按总字节数保留，-1 表示禁用 |
| `retentionAgeInMillis` | long | 按文件存在时长保留，-1 表示禁用 |
| `retentionTotalFiles` | int | 按文件个数保留，兜底防止文件太碎太多 |
| `openTranslogRef` | `ConcurrentHashMap` | 仅在断言开启时创建，用于检查 Releasable 是否都被归还 |

`localCheckpointOfSafeCommit` 的推进由 `CombinedDeletionPolicy.updateRetentionPolicy` 驱动：每次 safe commit 变化时，从 safe commit 的 userData 里读出 `LOCAL_CHECKPOINT_KEY`，同时喂给 soft deletes policy 和 translog deletion policy。它有一条硬性不变量——`setLocalCheckpointOfSafeCommit` 发现新值小于旧值就直接抛 `IllegalArgumentException`，消息写明"local checkpoint of the safe commit can't go backwards"。这条不变量之所以重要，是因为它一旦倒退，基于它算出的最小必需代也会倒退，可能导致刚删掉的文件又"变得需要"，恢复就断了链。

执行侧 `Translog.getMinReferencedGen` 还叠加了第二道闸门：它取 `deletionPolicy.minTranslogGenRequired(...)` 与 `minGenerationForSeqNo(deletionPolicy.getLocalCheckpointOfSafeCommit() + 1, current, readers)` 两者的较小值。`minGenerationForSeqNo` 遍历所有 reader，找出 checkpoint 的 `maxEffectiveSeqNo()` 仍覆盖目标序号的最旧 reader。换句话说，即便保留策略算出一个大的最小代，只要某个 reader 里还装着 safe commit 之后的操作（seqNo 大于 local checkpoint），这个 reader 也不能删——这是从序号维度对"算出来的代"再兜一层底。`Checkpoint` 里的 `minTranslogGeneration` 与 `trimmedAboveSeqNo` 字段就是为这类判断服务的，`maxEffectiveSeqNo()` 在 `trimmedAboveSeqNo` 为 `UNASSIGNED_SEQ_NO` 时返回 `maxSeqNo`，否则对两者取 min。

### retention lock 的生命周期

`translogRefCounts` 里每个键对应一个 `Counter.newCounter(false)`，它是 Lucene 的计数器：非原子版本，只在持 `synchronized` 的 `acquireTranslogGen`/`releaseTranslogGen` 里改，因此不需要原子语义。`acquireTranslogGen` 返回一个 lambda 形式的 `Releasable`，里面用 `AtomicBoolean closed` 保证只能归还一次——重复 close 第二次会被 `compareAndSet(false, true)` 挡掉，不会把计数减成负数。断言开启时，`assertAddTranslogRef`/`assertRemoveTranslogRef` 还会把每次借还登记进 `openTranslogRef` 这张 `ConcurrentHashMap`，`assertNoOpenTranslogRefs()` 可以在关闭分片时检查是否所有代都被归还——若没归还，就抛 `AssertionError` 并把每个未归还引用创建时的栈作为 suppressed 异常挂上，方便定位是哪个快照忘了关。

### 三个保留参数的来源与更新

`retentionSizeInBytes` 与 `retentionAgeInMillis` 都有动态更新消费者：`IndexSettings` 在构造时通过 `addSettingsUpdateConsumer` 把设置变更接到 `setTranslogRetentionSize`/`setTranslogRetentionAge`，所以集群设置热更新后，下一次 `minTranslogGenRequired` 就会用新阈值计算。`retentionTotalFiles` 则没有对应的公开设置消费路径，它是 `protected` 的 `setRetentionTotalFiles` 改的，测试里通过构造 `DefaultTranslogDeletionPolicy` 传入不同值来验证文件数兜底逻辑。值得记一笔的是，两个动态设置的默认值都带一个条件：`shouldDisableTranslogRetention(settings)` 为真时退化成 -1（禁用）——这就是 soft deletes 场景下自动关掉 translog 留存的开关。

<figure class="wiki-viz" data-viz="os-tdp-files-diff" data-kind="state-diff" data-title="删除策略执行前后文件集合细节"></figure>

## 怎么实现的

### 从字节数算下界

`getMinTranslogGenBySize` 的核心是一个从新往旧的反向循环。它先把当前 writer 的 `sizeInBytes()` 计入 `totalSize`，把 writer 的 generation 作为初始 `minGen`。只要累计大小还没到 `retentionSizeInBytes`，就依次取 `readers` 列表末尾的元素（列表按代递增排列，末尾是最新的旧代），累加它的字节并把 `minGen` 更新成这一代的号。循环停下时返回的 `minGen` 就是"保留这么多字节所需的最旧代"。这一步的直觉是：越新的文件越该留，size 约束只是决定"再往前还能留多少"。参数小于 0 时直接返回 `Long.MIN_VALUE`，表示这条维度不参与决策。

### 从文件时长算下界

`getMinTranslogGenByAge` 走的是相反方向——从最旧 reader 往前扫。对每个 reader 调 `getLastModifiedTime()`，若"现在减去修改时间"还在 `maxRetentionAgeInMillis` 之内，就返回它的 generation：意思是这个 reader 还年轻，从它往后的都得留；比它更旧的已经超龄。若所有 reader 都超龄，则退化成返回 writer 的 generation——连最旧的都不用留，只剩当前正在写的那一代。这里依赖一个隐含前提：reader 列表按代递增、同时修改时间大致也递增，否则"遇到第一个年轻的就停"的逻辑不成立。

### 从文件个数兜底

`getMinTranslogGenByTotalFiles` 是防止"文件都很小但数量爆炸"的兜底。它把 writer 算作第一个文件（`totalFiles = 1`），然后往旧方向数 reader，边数边把 `minGen` 往更旧推，直到达到 `maxTotalFiles`。这条维度不受动态设置影响——`INDEX_TRANSLOG_RETENTION_TOTAL_FILES_SETTING` 明确注明"intentionally not registered, it is only used in tests"，生产上它固定在默认值附近，主要作用是给算法一个可预测的测试旋钮。

### 从活跃锁算硬下界

`getMinTranslogGenRequiredByLocks` 返回 `translogRefCounts.keySet()` 的最小值，没有锁时返回 `Long.MAX_VALUE`。`acquireTranslogGen` 是包内方法，被 `Translog.newMultiSnapshot`、`Translog.acquireRetentionLock` 等调用：打开一个跨代快照时，先把快照里最旧那一代锁住，锁的生命周期跟快照绑定，快照关闭时（见 `acquireTranslogGenFromDeletionPolicy` 返回的 Closeable）先释放锁，再触发 `trimUnreferencedReaders`，让"锁一松就尽快回收"成为习惯动作。这条硬下界保证恢复、peer recovery、只读快照期间，它们正在读的文件绝不会被并发删掉。

### 四路合并的方向感

`DefaultTranslogDeletionPolicy.minTranslogGenRequired` 的合并顺序是理解整个策略的关键。age 与 size 两个维度都返回 `Long.MIN_VALUE` 时说明用户把两者都关了，此时把 `minByAgeAndSize` 顶到 `Long.MAX_VALUE`，让它们在后续 max 合并里不起约束作用；否则取两者最大值，偏保守。再和 totalFiles 取 max，依然偏保守。最后与锁结果取 min：锁是上限闸门，最终下界不能比最旧的锁代还大。这种"保留维度求大、锁维度求小"的两段式合并，本质是在"尽量多删"与"绝不误删"之间取一个确定性的平衡点。

### 删除执行的两阶段

`Translog.trimUnreferencedReaders` 把"算"和"删"接起来。第一阶段在 readLock 下做快速判断：若 translog 已 closed（可能正在处理 tragic event）就直接返回、什么都不删；若 `getMinReferencedGen()` 已等于 `getMinFileGeneration()`（没有可回收的代）也返回。第二阶段先在锁外调 `sync()` 把数据尽量刷到磁盘，缩短后面持 writeLock 的时间；再拿 writeLock，重新算一次 `minReferencedGen`（防止这期间状态变化），然后遍历 readers，凡是 generation 小于它的就逐个移除、关闭、并从磁盘删除 reader 文件与对应的 checkpoint 文件。

### checkpoint 先同步再删

删除循环里有一个容易被忽略的细节：每删一个 reader 之前，都先调 `current.sync()` 把当前 writer 的 checkpoint 同步一次，然后才 `deleteReaderFiles(reader)`。注释点明了原因——checkpoint 在打开 translog 时决定"从哪些文件恢复"，先同步就保证"磁盘上的 checkpoint 已经不引用即将删除的文件"。同时 `recoverFromFiles` 里预留了对"checkpoint 同步了但进程在删文件前崩溃"这种情况的兼容。整个循环据此保证磁盘上至多存在一个"已不被引用但尚未删除"的代，不会有大片孤儿文件堆积。

<figure class="wiki-viz" data-viz="os-tdp-retention-scale" data-kind="space-scale" data-title="保留范围与总日志量的对比细节"></figure>

## 一次操作里数据怎么变

设想一个分片正在运行：writer 处于第 8 代，磁盘上留着第 3 到第 7 代的 reader 文件。此时发生一次 flush，`CombinedDeletionPolicy.updateRetentionPolicy` 把 safe commit 的 local checkpoint 推进到第 1000 号操作，于是策略的 `localCheckpointOfSafeCommit` 从 900 变成 1000。这一步只改一个 long 字段，不动任何文件。接着一次 `rollGeneration` 把第 8 代 writer 封成 reader、开启第 9 代 writer，reader 列表尾部多了一个元素——文件集合从"3~8"变成"3~9"。

某个快照关闭时触发 `trimUnreferencedReaders`：先算出最小必需代。假设 size 维度要求保留最近 512MB，对应第 6 代；age 维度要求保留最近 12 小时，对应第 7 代；totalFiles 要求保留 100 个文件，远未触及；锁维度此时没有活跃快照，返回 `Long.MAX_VALUE`。合并后 `minByAgeAndSize = max(7, 6) = 7`，再与 totalFiles 取 max 仍是 7，最后与锁取 min 仍是 7，所以 `minReferencedGen = 7`。执行阶段再与 `minGenerationForSeqNo(1001, ...)` 取 min——若第 5 代 reader 的最大有效序号还覆盖 1001 以上，就会把下界拉回 5。假设不覆盖，则第 3、4、5 代的 reader 会被逐个关闭、同步 checkpoint、删除文件与 checkpoint 文件，最终磁盘上只剩第 6~9 代。整个过程里，第 7 代之所以被留下，纯粹是因为 age 维度更保守——这就是"保留维度取 max"在真实数字上的体现。

再看两条会让结果翻转的变体。第一条是锁介入：假如此刻有一个 peer recovery 打开的快照占住第 8 代，`getMinTranslogGenRequiredByLocks` 返回 8，最终 `min(7, 8) = 7` 不受影响；但如果保留算出来是 9 而锁只到 8，最终就会被压到 8——第 9 代之前的都得留，哪怕 size 和 age 都想删。第二条是全部维度禁用：若用户把 size 与 age 都设成 -1，`minByAgeAndSize` 被顶到 `Long.MAX_VALUE`，与 totalFiles（100）取 max 后仍是 `Long.MAX_VALUE`，再与锁取 min 得到锁的下界；场景里若还有快照占着第 8 代，就只保留第 8 代及以后。这两个变体说明：软维度决定"想多留多少"，硬维度决定"至少必须留到哪"，最终取两者交集。

删除执行阶段的数据变化也值得逐帧看：删第 3 代之前，磁盘上第 3 代的 `.tlog` 和 `checkpoint-3` 都还在；`current.sync()` 把当前 writer 的 checkpoint 刷到磁盘，此时 checkpoint 里的 `minTranslogGeneration`（由 `TranslogWriter.getCheckpoint()` 从 `minTranslogGenerationSupplier` 写入）会指向新的最旧保留代；紧接着 `deleteReaderFiles` 把第 3 代的两个文件抹掉。哪怕进程恰好在这一刻崩溃，恢复侧读到的 checkpoint 也不会引用已被删的文件——这正是先同步再删的意义。

## 关键取舍

第一组取舍是"恢复机会 vs 磁盘占用"。保留的 translog 越多，节点重启后走基于操作的恢复、peer recovery 直接补齐的概率越高，不必去远端拉 segment；代价是磁盘占用线性增长。`INDEX_TRANSLOG_RETENTION_SIZE_SETTING` 与 AGE 设置就是用户手上的旋钮。值得注意的是，这两个设置的注释都写明：如果 peer recovery 启用了 soft deletes（7.4 之后是默认），这些 retention 设置会被忽略——因为 soft deletes 已经保留了历史操作，不再依赖 translog 留存来满足恢复，这时多留 translog 纯属浪费。

第二组取舍是"动态参数 vs 硬约束"。size、age、totalFiles 都是软性的、可权衡的保留偏好；锁与 safe commit 位置是硬性的、不可越过的边界。策略用 max 合并软偏好、用 min 合并硬边界，把两类语义分开。这样的好处是：即使用户把 retention.size 调得很小，也不会越过活跃快照或 safe commit 的红线。

第三组取舍体现在删除时机上。策略是"被动计算"而非"主动清理"——它不会起后台线程定时扫描，只在 `trimUnreferencedReaders` 被调用时才真正删。调用点散布在 flush、`InternalTranslogManager` 恢复流程、快照关闭回调等处。这避免了常驻后台任务的开销，但也意味着如果一段时间没有任何触发点，磁盘上的旧文件可能暂时超过配置上限。

## 边界与常见误解

- **以为把 `index.translog.retention.size` 调小就会立刻删文件**：其实这只是改了策略的计算参数，不会触发任何清理。真正删除依赖 `trimUnreferencedReaders` 被调用——flush、恢复结束或快照关闭时才会发生。调完参数后若没有后续写入或 flush，磁盘占用不会马上降下来。

- **以为 `getMinTranslogGenBySize` 返回 `Long.MIN_VALUE` 是算错了**：其实这是"该维度被禁用"的合法哨兵值（参数小于 0 时返回）。两个维度都禁用时，`minTranslogGenRequired` 会把合并初值设成 `Long.MAX_VALUE` 来让它们不参与约束，这是有意设计，不是溢出。

- **以为 safe commit 的 checkpoint 可以随恢复进度回退**：`setLocalCheckpointOfSafeCommit` 明令禁止倒退，新值更小就直接抛异常。这是因为一旦它回退，基于它算出的最小必需代也会回退，可能把已经删除的代重新列为"必需"，恢复链就断了。

- **以为删除文件就是简单 `delete`**：实际顺序是"先 `current.sync()` 同步 checkpoint，再 deleteReaderFiles"。注释专门说明这是为了兼容"checkpoint 已同步但进程在删文件前崩溃"的场景，避免恢复时找不到已被 checkpoint 排除的文件而报错。

- **以为删干净就万事大吉**：`trimUnreferencedReaders` 在 translog 处于 closed 状态时直接返回、一个文件都不删——因为关闭往往意味着正在处理 tragic event，此时做删除是不安全的。

## 源码落点

- `server/src/main/java/org/opensearch/index/translog/TranslogDeletionPolicy.java`：抽象基类，持有 safe commit checkpoint 与 retention lock 计数，声明 `minTranslogGenRequired` 与三个静态计算函数。
- `server/src/main/java/org/opensearch/index/translog/DefaultTranslogDeletionPolicy.java`：默认实现，完成 age/size/files/locks 四路合并。
- `server/src/main/java/org/opensearch/index/translog/Translog.java`：`trimUnreferencedReaders`、`getMinReferencedGen`、`deleteReaderFiles` 完成算与删的对接。
- `server/src/main/java/org/opensearch/index/IndexSettings.java`：三个 retention 设置的定义与默认值。
- `server/src/main/java/org/opensearch/index/engine/CombinedDeletionPolicy.java`：`updateRetentionPolicy` 推进 safe commit 的 local checkpoint。
- `server/src/main/java/org/opensearch/index/translog/TruncateTranslogAction.java`：损坏修复工具用"保留全部"的匿名策略打开 translog 做只读校验，是策略可注入性的例证。

## 参考

- [OpenSearch 官方文档：索引设置](https://opensearch.org/docs/latest/indexing/)
- [Apache Lucene 官方文档](https://lucene.apache.org/core/)
- [OpenSearch 源码仓库](https://github.com/opensearch-project/OpenSearch)

## 与主核 / AI 的关系

translog retention 是本地持久化子系统的边界清理机制，处于写入链路的最末端，不参与查询与打分主核。对 AI 检索场景而言，它的意义在于保障向量写入的持久性：批量向量入库后若未及时 flush，未提交的写只存在于 translog 中，删除策略必须保证这些文件在被 Lucene 提交点覆盖之前不被回收。它不直接服务于向量索引结构，却属于"数据不丢"这条底线的一部分。

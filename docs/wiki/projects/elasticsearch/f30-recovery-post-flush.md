---
project: elasticsearch
feature: recovery-post-flush
title: Recovery 后的 flush：重放固化、代数轮转与失败时的引擎关闭
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, recoverFromTranslog, recoverFromTranslogInternal, pendingTranslogRecovery, skipTranslogRecovery, ensureCanFlush, newTranslogSnapshot, getProcessedLocalCheckpoint, flushHoldingLock, failEngine]
  - path: server/src/main/java/org/elasticsearch/index/translog/Translog.java
    symbols: [Translog, trimUnreferencedReaders, getMinReferencedGen, getMinFileGeneration, deleteReaderFiles, rollGeneration, getLastWriteLocation, currentFileGeneration]
  - path: server/src/main/java/org/elasticsearch/index/shard/IndexShard.java
    symbols: [IndexShard, recoverFromTranslog, openEngineAndRecoverFromTranslog, openEngineAndSkipTranslogRecovery, skipTranslogRecovery, runTranslogRecovery, findSafeIndexCommit, innerOpenEngineAndTranslog]
  - path: server/src/main/java/org/elasticsearch/index/engine/Engine.java
    symbols: [Engine, TranslogRecoveryRunner, FlushResultListener, flush, FlushResult]
  - path: server/src/main/java/org/elasticsearch/index/translog/TranslogDeletionPolicy.java
    symbols: [TranslogDeletionPolicy, getMinTranslogGenRequiredByLocks, getLocalCheckpointOfSafeCommit, acquireTranslogGen, setLocalCheckpointOfSafeCommit]
  - path: server/src/main/java/org/elasticsearch/index/engine/PendingTranslogRecoveryException.java
    symbols: [PendingTranslogRecoveryException]
---

# Recovery 后的 flush：重放固化、代数轮转与失败时的引擎关闭

## 先讲个场景

节点重启，一个分片要从磁盘上的 Lucene 提交点和 translog 重建自己的内存状态。Lucene 的提交点停在崩溃前的某一次 flush，而 translog 里记着提交点之后的所有写操作。恢复过程打开引擎、按序号扫描 translog、把落下的操作重放进内存索引——到这里数据看似齐了，但其实还差最后一步：这些重放出来的文档只活在内存里，还没有变成一个新的 Lucene 提交点。如果不做这一步，下次再崩溃又要从头重放一遍同样的 translog，而且那些已经被新提交覆盖的旧 translog 文件也不能安全删除。Recovery 后的 flush 就是这道收尾：它把重放结果固化成新提交，轮转 translog 代数，再按安全提交点回收不再需要的日志文件。更微妙的是，这一步发生在引擎已经允许提交之后、但恢复流程还没走完之前——所以源码必须精确地把"何时解除禁止提交的屏障"和"何时触发 flush"排好顺序，稍有错位就可能在恢复失败时丢掉未重放的操作。理解这一页，就理解了 ES 如何在"恢复要快"与"恢复要稳"之间落一个具体的工程决断。对本页而言，可观测的证据是 trace 日志里的 "flushing post recovery from translog: ops recovered [...], current translog generation [...]"，以及恢复完成后 `findSafeIndexCommit` 能立刻找到新提交点。

<figure class="wiki-viz" data-viz="es-recflush-steps" data-kind="step-machine" data-title="恢复末段 flush 的状态推进"></figure>

## 一句话职责

Recovery 后的 flush 的职责是：在 translog 重放完成后解禁提交、强制做一次 flush 把重放结果固化进索引，并回收已被新提交覆盖的旧日志，同时保证任何失败都让引擎下线而不是静默丢数据。

## 机制是什么

### 屏障：构造期禁止提交

`InternalEngine` 在构造函数临近末尾处把 `pendingTranslogRecovery` 置为 true，注释写着 "don't allow commits until we are done with recovering"。这是一个 `AtomicBoolean`，它表达的状态是"引擎对象已经建好，但 translog 还没重放完，因此此刻的任何 flush 都不安全"。原因在 `ensureCanFlush` 的注释里说得很直白：translog 恢复发生在引擎完全构造之后，如果此时允许 flush 成功，而随后 translog 恢复失败，那么在 flush 时被"提交"掉的 translog 就会截断尚未重放的操作，文档会真的丢失。屏障把这条危险路径堵在写盘之前——`ensureCanFlush` 一旦发现 `pendingTranslogRecovery.get()` 为真就抛 `PendingTranslogRecoveryException`，消息带着分片名和 "flushes are disabled - pending translog recovery"。

### 两条恢复入口与一条跳过入口

`IndexShard` 侧有三种用法。第一种 `openEngineAndRecoverFromTranslog` 用于本地恢复：它校验当前阶段是 `RecoveryState.Stage.INDEX`、加载全局检查点、打开引擎和 translog，然后以 `Long.MAX_VALUE` 为上限调用 `getEngine().recoverFromTranslog(...)`，意味着把本地 translog 全部重放。第二种是分片级本地恢复的一段链式调用：先起一个临时引擎把 translog 重放到给定的 `globalCheckpoint` 再关闭，重放完成后用 `store.findSafeIndexCommit(globalCheckpoint)` 重新找到安全提交点，把它当作后续恢复的起点——注释明确说"如果重放过任何操作，它就已经为指定检查点创建了新的安全提交"。第三种 `openEngineAndSkipTranslogRecovery` 用于 peer recovery：它打开引擎但调用 `skipTranslogRecovery()` 直接把屏障解禁，不重放任何操作，因为数据会从主分片经网络补齐。三种入口的差异不在 flush 本身，而在"要不要先重放、重放到哪里"。

### 收尾顺序：先解禁再 flush

`recoverFromTranslogInternal` 是核心。它先取已处理本地检查点，若 `localCheckpoint < recoverUpToSeqNo` 就用 `newTranslogSnapshot(localCheckpoint + 1, recoverUpToSeqNo)` 建快照，交给 `TranslogRecoveryRunner.run(this, snapshot)` 重放并统计 `opsRecovered`；否则记 0。随后是决定性的两行：`pendingTranslogRecovery.set(false)`——注释 "we are good - now we can commit"——再 `flush(false, true, flushListener)`。顺序不能反：flush 内部会调 `ensureCanFlush`，如果屏障还立着，这次恢复收尾的 flush 会当场抛异常。解禁在前，flush 才能合法通过屏障。此外源码注释点出即使 `opsRecovered == 0` 也要 flush 的理由：如果还有更老的 translog 引用，说明它们损坏或长度为零，同样需要借这次 flush 清理。

### 强制 flush 与异步续接

这里调用的是 `flush(false, true, flushListener)`——`force=false`、`waitIfOngoing=true`。不强制是因为靠"有未提交变更/新代数/检查点过时"这些条件足以触发；必须等待是因为恢复流程不能在前一次 flush 还在进行时抢锁跳过，它要确认这次提交真的完成。flush 通过 `FlushResultListener` 回调，而回调被 `SubscribableListener` 包装：注释解释 flush 可能做异步工作并在别的线程完成监听，因此需要用 `delegateFailureAndWrap` 把它 fork 回 `engineConfig.getThreadPool().generic()` 线程池，再执行 `translog.trimUnreferencedReaders()` 并 `ll.onResponse(null)`，把恢复流程继续下去。这正是"恢复末段"的含义——重放、解禁、flush、清理、回调，全在一条有序链上。

### 失败路径：回滚屏障并关闭引擎

`recoverFromTranslog` 把内部调用包在 `ActionListener.runWithResource` 里，并对失败做 `delegateResponse`：一旦重放或收尾抛异常，先 `pendingTranslogRecovery.set(true)`（注释 "just play safe and never allow commits on this see #ensureCanFlush"），再 `failEngine("failed to recover from translog", e)`，最后把原始异常透传给调用方。把屏障重新立起来是防御性的——即便引擎对象还在，也不允许任何后续提交混进来。`failEngine` 则让分片下线，把问题暴露成一次显式失败而不是让它带病服务。这条路径与前一段的"解禁"形成对称：成功时解禁并固化，失败时重新立屏障并下线。

### 日志回收的判据

`trimUnreferencedReaders` 并不盲目删除。它先在读锁下检查：若引擎已关闭就直接返回（"tragedy" 期间不删任何东西），若 `getMinReferencedGen() == getMinFileGeneration()` 说明没有可回收的代也返回。然后 `sync()` 把数据刷到磁盘以缩短写锁持有时间，再拿写锁遍历 readers：遇到 `reader.getGeneration() >= minReferencedGen` 就 break，之前的从迭代器移除、关闭、更新 current 的检查点、删文件。`getMinReferencedGen()` 取 `deletionPolicy.getMinTranslogGenRequiredByLocks()` 与 `minGenerationForSeqNo(safeCommitLocalCheckpoint + 1, ...)` 的较小值——前者是保留租约要求的下界，后者由安全提交点推出。这就把"哪些 translog 能删"精确绑定到刚完成的提交。

## 数据结构长什么样

### pendingTranslogRecovery 这个布尔

它是 `InternalEngine` 的 `private final AtomicBoolean`，初值 false，构造末尾置 true，`skipTranslogRecovery` 与恢复成功时置 false，恢复失败时重新置 true。三个写入点各自对应一种语义状态：构造完成=待恢复、恢复成功=可提交、恢复失败=禁止提交。它不是一个计数器，只是一个单向"闸门"，但因为读它的 `ensureCanFlush` 位于所有 flush 提交的必经之路上，这一个布尔就足以守住整条一致性边界。

### TranslogRecoveryRunner 函数接口

`Engine.TranslogRecoveryRunner` 是一个函数式接口，`run(Engine, Translog.Snapshot)` 返回恢复的操作数。分片侧的实现把统计接到 `RecoveryState.getTranslog()` 上：先 `totalOperations(snapshot.totalOperations())` 记总数，再在 `runTranslogRecovery` 里用 `incrementRecoveredOperations` 累加实际重放数，最后用实际数修正 total。它把"引擎的恢复机制"与"分片的状态统计"解耦——引擎只管重放，分片决定怎么计量。

### FlushResultListener 与 SubscribableListener

`FlushResultListener` 继承 `ActionListener<FlushResult>`，多了 `afterFlushWithLock(long)` 钩子；`FlushResult` 是 `(skippedDueToCollision, generation)` 的二元组。恢复收尾用 `SubscribableListener<FlushResult>` 接住 flush 结果，再 `addListener` 续接清理动作。`SubscribableListener` 的价值在于"可能同步也可能异步完成"两种情形都能正确续接——它既避免不必要的线程切换，又保证异步完成时 fork 回通用线程池，不会在 translog 的回调线程上做恢复后续工作。

### translog 的代与检查点

`Translog` 用 `currentFileGeneration()` 表示当前写入代，`getMinFileGeneration()` 表示现存最小代。`trimUnreferencedReaders` 删除的是 `[minFileGeneration, minReferencedGen)` 区间内的 reader 文件及其提交检查点文件（`deleteReaderFiles` 同时删 `reader.path()` 与对应 commit-checkpoint 文件）。一个 translog 代数对应一个物理文件，所以"删代"与"删文件"是同一件事；检查点的存在则允许打开 translog 时跳过已被安全删除的文件，崩溃在同步检查点之后、删文件之前也有兼容处理。

<figure class="wiki-viz" data-viz="es-recflush-translog-diff" data-kind="state-diff" data-title="flush 前后 translog 代范围的变化"></figure>

### 删除策略的两条下界

`TranslogDeletionPolicy` 提供 `getLocalCheckpointOfSafeCommit()`（安全提交的本地检查点）与 `getMinTranslogGenRequiredByLocks()`（保留租约要求的最小代）。`setLocalCheckpointOfSafeCommit` 由提交路径推进，`acquireTranslogGen` 让外部（如拷贝、恢复）临时持有某代不被删。`getMinReferencedGen()` 取两者推导值的较小者，意味着"租约要保留"与"安全提交之前的旧日志可删"两条约束谁更严格就听谁的。这是资源管理用声明下界而非硬编码阈值的典型。

### 安全提交点的再发现

`IndexShard` 在本地恢复后调用 `store.findSafeIndexCommit(globalCheckpoint)`，返回一个 `SequenceNumbers.CommitInfo`，再取 `localCheckpoint() + 1` 作为下一阶段起点。它依赖一个事实：恢复收尾的 flush 会生成带更新本地检查点的新提交，于是"找安全提交"能找到比恢复前更新的位置。这个再发现把恢复的两个阶段（本地重放 → 后续补齐）用提交点串起来，而不是靠内存里传递一个游标。

## 怎么实现的

### 第一步：入口的参数分工

`openEngineAndRecoverFromTranslog` 把 `recoverUpToSeqNo` 设为 `Long.MAX_VALUE`，意为全部重放；分片本地恢复那段则把上限设为已知的 `globalCheckpoint`，意为只补到检查点。两者都构造 `TranslogRecoveryRunner` 把统计接到恢复状态，都先 `innerOpenEngineAndTranslog` 打开引擎。差别只是上限与后续的衔接：前者以 `listener` 结束，后者以 `.map(...)` 续接 `findSafeIndexCommit`。参数分工让同一个引擎方法服务于两种恢复拓扑。

### 第二步：引擎方法的前置校验

`recoverFromTranslog` 用 `ActionListener.runWithResource(listener, this::acquireEnsureOpenRef, ...)` 包住整个流程，`acquireEnsureOpenRef` 保证调用期间引擎未被关闭。回调第一件事是检查 `pendingTranslogRecovery.get()`，若为 false 就抛 "Engine has already been recovered"——一份引擎只能恢复一次，防止重复调用把状态搞乱。这一步把"恢复是一次性动作"编码成显式断言。

### 第三步：按检查点建快照并重放

`recoverFromTranslogInternal` 取 `getProcessedLocalCheckpoint()`，只有当它小于 `recoverUpToSeqNo` 时才 `newTranslogSnapshot(localCheckpoint + 1, recoverUpToSeqNo)` 并交给 runner。快照是从"下一个未处理序号"到上限的半开区间，天然跳过已处理的操作。重放抛异常时统一包成 `EngineException(shardId, "failed to recover from translog", e)`，让上层能统一识别。

### 第四步：解禁屏障

重放结束后先 `assert pendingTranslogRecovery.get()` 断言屏障仍在，再 `pendingTranslogRecovery.set(false)`。这条断言很重要：它确认"走到这里说明确实处于待恢复状态"，避免一次误调用把已经解禁的引擎再次解禁。解禁后 trace 一行 "flushing post recovery from translog"，带上恢复操作数与当前代数，运维据此判断这次收尾实际做了多少工作。

### 第五步：强制等待的 flush

`flush(false, true, flushListener)` 进入 `flushHoldingLock`。里面先拿 engine reset 读锁再拿 flushLock，四个条件（有未提交变更、force、周期性条件、检查点过时）取或——恢复场景里第一条几乎必然成立，因为重放产生了未提交的 Lucene 变更。随后 `rollGeneration()` 轮转代、`preCommitSegmentGeneration` 预告代数、`commitIndexWriter` 写提交点、`refresh("version_table_flush", INTERNAL, true)` 清旧版本值、`trimUnreferencedReaders()` 回收日志。这串动作把"重放在内存里的文档"变成"磁盘上的新提交"。

### 第六步：清理与续接

flush 的监听被 `delegateFailureAndWrap` 续接，在 `engineConfig.getThreadPool().generic()` 上执行 `translog.trimUnreferencedReaders()`，再 `ll.onResponse(null)` 让恢复流程继续。`trimUnreferencedReaders` 先读锁快检、再 `sync()` 把数据落盘、再写锁逐代删除，删除时同步推进 current 的检查点。这一步让新提交覆盖的旧 translog 文件被真正回收，磁盘占用回落。

### 第七步：失败时的对称处理

`recoverFromTranslog` 的 `delegateResponse` 在异常时先 `pendingTranslogRecovery.set(true)` 再 `failEngine("failed to recover from translog", e)`，并把异常（连同可能的 suppressed 异常）透传。这与成功路径的 `set(false)` 对称：成功开闸、失败闭闸并下线。分片侧若走本地恢复链，`.map(...)` 里的 `findSafeIndexCommit` 也可能断言失败（"no safe commit found after local recovery"），那同样是显式失败而非静默继续。

## 一次操作里数据怎么变

跟踪一次本地恢复收尾的交错。

| 步 | 引擎状态 | translog / 提交点 |
|---|---|---|
| 0 | 构造完成，`pendingTranslogRecovery=true` | 提交点停在旧代 G，translog 有 G+1 之后的操作 |
| 1 | 建快照 `[localCheckpoint+1, upTo]`，重放 | 操作进入内存索引，产生未提交变更 |
| 2 | `set(false)` 解禁屏障 | 仍未提交 |
| 3 | `flush(false,true,...)`：rollGeneration、commit | 新提交点代 G+1，重放结果固化 |
| 4 | `trimUnreferencedReaders()` | `[minFile, minReferenced)` 的旧代文件被删 |
| 5 | `findSafeIndexCommit` 找到新提交 | 恢复起点推进到 `localCheckpoint+1` |

### 为什么必须先解禁

flush 内部无条件调用 `ensureCanFlush`，它只认 `pendingTranslogRecovery`。若收尾 flush 在解禁之前发起，会被自己的屏障拒绝，抛 `PendingTranslogRecoveryException`——恢复会因此失败。源码把 `set(false)` 放在 flush 之前，正是为了让这次 flush 能合法通过。

### 零操作也 flush

当 `localCheckpoint >= recoverUpToSeqNo` 时 `opsRecovered=0`，没有重放任何文档，但收尾 flush 照做。注释点出理由：若仍有更老的 translog 引用（损坏或零长度文件），需要借这次 flush 一并清理。所以"有没有重放"不是 flush 的判据，"是否需要固化与回收"才是。

### 强制但等待的组合

`flush(false, true, ...)` 中 `waitIfOngoing=true` 是因为恢复不能接受"撞锁跳过"——它必须确认这次提交完成。这也符合 `FlushRequest.validate()` 的约束语义：凡是必须完成的 flush 都要求等待。恢复场景虽不走 REST 参数，却遵循同一条不变量。

### 代数的单向前进

`rollGeneration()` 把当前代推进到新文件，`commitIndexWriter` 的提交点指向新代；随后 `trimUnreferencedReaders` 只删小于 `minReferencedGen` 的旧代。代数在整个过程中只前进、不回退，这是"删除安全"的根本保证——任何还被租约或安全提交引用的代都不会被删。

### 成功与失败的分叉

成功路径：`set(false)` → flush → 清理 → 回调恢复继续。失败路径：`set(true)` → `failEngine` → 异常透传。两条路径对屏障的写入方向相反，但都保证"屏障状态"与"引擎是否可服务"一致——可服务则开闸，下线则闭闸。

<figure class="wiki-viz" data-viz="es-recflush-failure-flow" data-kind="flow-chart" data-title="恢复收尾的分叉：成功固化 vs 失败下线"></figure>

### 与 peer recovery 的对照

`openEngineAndSkipTranslogRecovery` 完全不重放，直接 `skipTranslogRecovery()` 解禁，因此也不会触发本页的收尾 flush——它的数据经网络从主分片补齐，无需从本地 translog 固化。这反衬出收尾 flush 的存在理由完全来自"本地重放产生内存变更"这一事实。

## 关键取舍

### 解禁时机：早一步 vs 晚一步

屏障解禁越早，恢复越快，但恢复失败时未重放操作被提交截断的风险越大；解禁越晚越安全，却会让收尾 flush 被自己的屏障拒绝。ES 选在"重放完成、flush 发起之前"这一精确点解禁，并在失败时重新立起，兼顾了速度与可恢复性。

### 强制等待 vs 快速跳过

恢复收尾选择 `waitIfOngoing=true`，宁可等待也不接受跳过；普通运维 flush 可以 `waitIfOngoing=false` 快速返回。前者服务于"必须完成"的流程，后者服务于"尽量不阻塞"的吞吐，取舍由调用场景决定。

### 回收力度：租约下界 vs 安全提交下界

`getMinReferencedGen()` 取两条下界的较小值——这是"谁更保守听谁"的取舍。它宁可多留一些旧 translog 文件占用磁盘，也不冒险删除仍被外部流程或安全提交引用的代。

### 失败即下线 vs 带病服务

`failEngine("failed to recover from translog", ...)` 选择让分片下线，而不是标记部分恢复继续服务。代价是一次恢复失败会让分片短暂不可用，收益是绝不向外提供"少了一截数据"的结果——一致性优先于可用性。

## 边界与常见误解

**误解一：以为恢复收尾 flush 是可选的。** 不是。即使 `opsRecovered=0`，只要还有旧 translog 引用，源码仍会 flush 清理。

**误解二：以为屏障在 flush 之后才解禁。** 恰好相反。`pendingTranslogRecovery.set(false)` 必须在 `flush(...)` 之前，否则 `ensureCanFlush` 会拒绝这次 flush。

**误解三：以为恢复失败会保持"已恢复"状态。** 不会。`delegateResponse` 会把 `pendingTranslogRecovery` 重新置 true 并调用 `failEngine`。

**误解四：以为一份引擎可以恢复多次。** 不行。`recoverFromTranslog` 开头若发现 `pendingTranslogRecovery` 为 false 就抛 "Engine has already been recovered"。

**误解五：以为 `trimUnreferencedReaders` 会删所有旧 translog。** 不会。它只删 `[minFileGeneration, minReferencedGen)` 区间，租约与租约外安全提交之外的代才会被回收。

**误解六：以為 `opsRecovered` 决定要不要 flush。** 不决定。flush 由是否有未提交变更等条件触发，与重放操作数无直接关系。

**误解七：以为 peer recovery 也走本地重放收尾。** 不走。`openEngineAndSkipTranslogRecovery` 调用 `skipTranslogRecovery()` 直接解禁，不重放也不触发收尾 flush。

**误解八：以为 flush 回调在 translog 线程上续接恢复。** 不一定。`SubscribableListener` 用 `delegateFailureAndWrap` 把续接 fork 回 `generic()` 线程池，避免占用日志回调线程。

**误解九：以为 `getMinReferencedGen()` 只看安全提交。** 还看 `deletionPolicy.getMinTranslogGenRequiredByLocks()`，两条下界取较小者。

**误解十：以为恢复失败后可以重试同一个引擎实例继续。** 不行。`failEngine` 会让分片下线，屏障被重新立起，必须由分片层重新打开引擎走新的恢复流程——源码用一次性断言 "Engine has already been recovered" 把这条路径挡在入口。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `recoverFromTranslog` / `recoverFromTranslogInternal` | 恢复入口、重放、解禁与收尾 flush |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `pendingTranslogRecovery` / `ensureCanFlush` / `skipTranslogRecovery` | 提交屏障的立、拆与跳过 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `flushHoldingLock` / `failEngine` | 强制等待的 flush 与失败下线 |
| `server/src/main/java/org/elasticsearch/index/translog/Translog.java` | `trimUnreferencedReaders` / `getMinReferencedGen` / `deleteReaderFiles` | 旧代回收区间与物理删除 |
| `server/src/main/java/org/elasticsearch/index/shard/IndexShard.java` | `openEngineAndRecoverFromTranslog` / `openEngineAndSkipTranslogRecovery` / `findSafeIndexCommit` | 三种恢复入口与安全提交再发现 |
| `server/src/main/java/org/elasticsearch/index/engine/Engine.java` | `TranslogRecoveryRunner` / `FlushResultListener` | 重放函数接口与 flush 回调 |
| `server/src/main/java/org/elasticsearch/index/translog/TranslogDeletionPolicy.java` | `getMinTranslogGenRequiredByLocks` / `getLocalCheckpointOfSafeCommit` | 删除下界的两条来源 |
| `server/src/main/java/org/elasticsearch/index/engine/PendingTranslogRecoveryException.java` | `PendingTranslogRecoveryException` | 屏障未解除时的拒绝异常 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`InternalEngine`、`Translog`、`IndexShard` 的源码出处。
- [Elasticsearch 索引模块设置](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules.html)：flush 与 translog 相关配置的官方说明。
- [Recovery API 文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/cat-recovery.html)：分片恢复阶段与 translog 统计的可观测面。

## 与主核 / AI 的关系

恢复收尾这一页给出一条可迁移的工程原则：**一次性动作的完成标志，必须落到持久化产物上，而不是内存状态上。** 五点具体经验：

1. **屏障要与危险操作绑定。** `pendingTranslogRecovery` 只守在 `ensureCanFlush` 一处，却守住了整条一致性边界——把检查点收敛到一个必经入口，比到处撒判空更有效。
2. **解禁与下线要对称。** 成功开闸、失败闭闸并下线，让"状态"与"可服务性"始终一致，避免带病服务。
3. **强制流程不接受跳过。** 恢复收尾用 `waitIfOngoing=true`，把"必须完成"编码进参数，而不是靠调用方自觉。
4. **资源回收用声明下界。** `minReferencedGen` 由租约与安全提交两条下界推导，谁保守听谁的，比硬编码保留数量更稳健。
5. **续接要在正确的线程上。** `SubscribableListener` 把异步回调 fork 回通用线程池，避免在日志回调线程上做重活——这是异步链路里最容易被忽略的边界。

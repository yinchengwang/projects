---
project: opensearch
feature: recovery-post-flush
title: Recovery 后的 flush：把重放的 translog 固化成提交点并回收旧日志
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/opensearch/index/translog/InternalTranslogManager.java
    symbols: [InternalTranslogManager, recoverFromTranslog, recoverFromTranslogInternal, pendingTranslogRecovery, ensureCanFlush, trimUnreferencedTranslogFiles]
  - path: server/src/main/java/org/opensearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, onAfterTranslogRecovery, flush, commitIndexWriter, trimUnreferencedReaders, failOnTragicEvent]
  - path: server/src/main/java/org/opensearch/index/translog/listener/TranslogEventListener.java
    symbols: [TranslogEventListener, onAfterTranslogRecovery, NOOP_TRANSLOG_EVENT_LISTENER]
  - path: server/src/main/java/org/opensearch/index/translog/listener/CompositeTranslogEventListener.java
    symbols: [CompositeTranslogEventListener, onAfterTranslogRecovery, maybeThrowTranslogExceptionAndSuppress]
  - path: server/src/main/java/org/opensearch/index/shard/IndexShard.java
    symbols: [IndexShard, recoverFromTranslog, runTranslogRecovery, innerOpenEngineAndTranslog]
  - path: server/src/main/java/org/opensearch/index/engine/FlushFailedEngineException.java
    symbols: [FlushFailedEngineException]
---

# Recovery 后的 flush：把重放的 translog 固化成提交点并回收旧日志

## 先讲个场景

分片从磁盘重启，或者副本从主分片做一次 peer recovery。Lucene 的提交点停在上次 flush 的位置，之后写进来的操作只在 translog 里。恢复流程打开引擎、创建 translog manager，然后按 local checkpoint 到 global checkpoint 这段区间打开一个快照，把里面的每一条操作重新执行一次——`index` 重新写进内存 buffer，`delete` 重新打删除标记。等快照扫完，内存索引已经追到了恢复目标，但有一个关键问题：**这些重放出来的文档还只存在于内存和未提交的段里，没有新的提交点**。如果此时进程再次崩溃，下次恢复还得从头重放同一段 translog——不仅慢，而且这段日志永远无法被回收。

所以恢复流程的最后一环是一次 flush：把重放结果固化成一个新提交点，然后回收不再被引用的旧 translog 文件。这次 flush 不是可选的优化，而是恢复正确性的组成部分。它藏在 `InternalTranslogManager.recoverFromTranslogInternal` 的一个回调里——`translogEventListener.onAfterTranslogRecovery()`——由 `InternalEngine` 注册的监听器实现为 `flush(false, true)` 加 `trimUnreferencedTranslogFiles()`。这一页就跟着这条回调，看恢复末段 flush 的每一步、flush 前后 translog 保留范围怎么变、以及 flush 失败时恢复路径如何把分片重新推回失败状态。

## 一句话职责

translog 重放结束后把 `pendingTranslogRecovery` 清零并触发 `onAfterTranslogRecovery` 回调，由引擎执行一次 `flush(false, true)` 把重放结果固化成提交点、再回收旧日志；任何失败都会把标志重新置回 true 并通过监听器链把引擎判失败。

## 机制是什么

### 一次 flush 挂在恢复的尾部，而不是由调用方显式发起

`IndexShard` 在 `restoreLocalHistory` 或 peer recovery 的末段调 `recoverFromTranslog`，传入一个 `TranslogRecoveryRunner` 闭包和 `[localCheckpoint + 1, globalCheckpoint]` 区间。`InternalTranslogManager` 拿读锁、确认引擎还开着、确认 `pendingTranslogRecovery` 为 true（否则抛「Engine has already been recovered」），然后进入内部方法。内部方法跑完快照重放后做的第一件事不是返回，而是清标志、触发回调——flush 就嵌在这里。调用方只看到一次 `recoverFromTranslog`，flush 是它的副作用，这保证了「重放完一定提交」不会因为某个调用方忘记而漏掉。

### 为什么必须先清标志再 flush

`pendingTranslogRecovery` 在 translog manager 构造时被置为 true，作用是「恢复完成前禁止提交」——`ensureCanFlush()` 见到 true 就抛 `IllegalStateException`。flush 的第一步恰好是 `translogManager.ensureCanFlush()`。所以 `recoverFromTranslogInternal` 里的顺序是硬约束：`pendingTranslogRecovery.set(false)` 必须在 `onAfterTranslogRecovery()` 之前，否则回调里那次 flush 会被自己这道关卡拒绝。源码在这一行旁边写着「we are good - now we can commit」，说的正是这个因果。这也解释了为什么恢复失败时 catch 块要把标志重新置回 true：一旦 flush 失败，绝不能让后续普通 flush 误以为「恢复已完成」而提交一个不完整的状态。

### 重放零条操作也要 flush

内部方法有个容易忽略的分支：若 `localCheckpoint >= recoverUpToSeqNo`，快照根本不开，`opsRecovered = 0`。但末尾的回调照常触发。这是有意的——注释写明「if opsRecovered == 0 and we have older translogs it means they are corrupted or 0 length」，也就是说即便没重放任何操作，仍要借这次 flush 把可能存在的旧 translog 引用清掉。恢复末段 flush 的价值不只是固化重放结果，还包括**收敛 translog 世代**：让提交点的 generation 追上当前日志文件，之后的删除策略才能回收旧文件。

<figure class="wiki-viz" data-viz="os-recovery-flush-steps" data-kind="step-machine" data-title="恢复末段从快照重放到 flush 的步骤推进"></figure>

## 数据结构长什么样

### pendingTranslogRecovery：一个布尔闸门

它是 `InternalTranslogManager` 里的 `AtomicBoolean`，初值 false，构造末尾置 true。生命周期只有三次写入：构造时置 true；`recoverFromTranslogInternal` 成功后置 false；恢复失败catch 里重新置 true。读取点有两处——`recoverFromTranslog` 入口检查「必须是 true 才能恢复」，以及 `ensureCanFlush()` 检查「必须是 false 才能提交」。一个布尔同时守住了「恢复只能做一次」和「恢复中不能提交」两条约束。

| 时刻 | `pendingTranslogRecovery` | 谁能提交 | 触发者 |
|---|---|---|---|
| manager 构造完 | `true` | 谁都不能 | 构造函数显式置位 |
| 快照重放中 | `true` | 谁都不能 | `ensureCanFlush` 抛异常 |
| 重放成功、清标志后 | `false` | 可以 | `recoverFromTranslogInternal` |
| 回调里的 flush | `false` | 正在提交 | `onAfterTranslogRecovery` |
| 恢复/flush 失败 | `true`（重新置回） | 谁都不能 | catch 块「play safe」 |

### TranslogEventListener：四个默认空方法的钩子

`TranslogEventListener` 是一个接口，四个方法全是 `default` 空实现：`onAfterTranslogSync`、`onAfterTranslogRecovery`、`onBeginTranslogRecovery`、`onFailure`。还有一个 `NOOP_TRANSLOG_EVENT_LISTENER` 常量，就是四个方法都空的匿名实现。`InternalEngine` 在构造时匿名实现一个内部监听器，只重写其中两个：`onAfterTranslogRecovery` 做 flush 与 trim，`onFailure` 按异常类型分派——`AlreadyClosedException` 走 `failOnTragicEvent`，其他走 `failEngine`。恢复末段的 flush 就是这两个重写方法里第一个的那两行代码。

### CompositeTranslogEventListener：多路复用的传播器

引擎会把内部监听器与调用方传入的监听器组装成 `CompositeTranslogEventListener`（构造时 `Arrays.asList(internalTranslogEventListener, translogEventListener)`）。它的 `onAfterTranslogRecovery` 遍历所有 listener，逐个 try-catch：某个监听器抛异常只记一条 warn，把异常收进列表，继续调用后面的监听器；全部跑完后用 `maybeThrowTranslogExceptionAndSuppress` 把异常链成一个 `TranslogException` 抛出。这个设计意味着：即使内部监听器的 flush 失败，调用方传入的监听器仍有机会收到通知；失败不会在第一个监听器处短路。

### 提交点里的 translog 世代

flush 会 `rollTranslogGeneration()` 轮转一代，再 `commitIndexWriter(documentIndexWriter, translogManager.getTranslogUUID())` 把新世代写进提交点的 userData；随后 `trimUnreferencedReaders()` 回收不再被任何提交点引用的旧 translog。恢复末段 flush 完成后，提交点指向新世代，旧文件（包括恢复时读的那些）就可以删除。translog 保留范围因此从「覆盖从最老提交点到现在的所有操作」收缩为「只覆盖新提交点之后的操作」。

### localCheckpoint 与 globalCheckpoint 的分工

`recoverFromTranslog` 的两个边界参数来自不同地方。`localCheckpoint` 取 `getIndexer().getProcessedLocalCheckpoint()`——引擎自己已经处理到哪条 seqno，决定了快照从哪一条开始（`localCheckpoint + 1`）；`globalCheckpoint` 由分片状态传入，代表所有副本都确认的上界，决定了快照扫到哪一条结束。恢复runner 在每条重放时还会更新 `recoveryState.getTranslog().totalLocal()`：先设成快照的总操作数，再用重放返回的条数调整成「实际重放了多少」。这两个 checkpoint 的差值就是这次恢复真正要补的窗口——它越小，flush 前需要固化的重放结果越少，但 flush 本身一次都不能省。

### TranslogRecoveryRunner 是一个闭包而非固定实现

`IndexShard` 传给 `recoverFromTranslog` 的 runner 是一个 lambda：它拿到快照后调 `runTranslogRecovery(getIndexer(), snapshot, Operation.Origin.LOCAL_TRANSLOG_RECOVERY, 计数器)`。`LOCAL_TRANSLOG_RECOVERY` 这个 origin 很关键——它让引擎走「非主分片」的索引规划分支，重放的操作不会被当作新的主写入去分配 seqno，也不会反过来触发复制。换句话说，恢复重放走的是与在线写入不同的策略路径，但共用同一个 `InternalEngine.index` 入口；flush 之所以能把重放结果固化，正是因为这些操作最终落在了同一个 Lucene writer 上。

<figure class="wiki-viz" data-viz="os-recovery-tlog-range" data-kind="state-diff" data-title="恢复末段 flush 前后 translog 保留范围与提交点的变化"></figure>

## 怎么实现的

### 第一步：恢复入口把标志校验放在读锁之内

`recoverFromTranslog` 先调 `translogEventListener.onBeginTranslogRecovery()` 通知所有监听器，然后 `readLock.acquire()`，再 `engineLifeCycleAware.ensureOpen()`。接着检查 `pendingTranslogRecovery.get() == false` 就抛「Engine has already been recovered」——这保证一次引擎生命周期里恢复只跑一次。真正的工作交给 `recoverFromTranslogInternal`，外层用 try-catch 包住：任何异常都把标志重新置 true、调 `onFailure`，并把内部异常作为 suppressed 附上后重抛。

### 第二步：按 checkpoint 区间开快照重放

内部方法判断 `localCheckpoint < recoverUpToSeqNo` 才开快照：`translog.newSnapshot(localCheckpoint + 1, recoverUpToSeqNo)`，交给 `translogRecoveryRunner.run(snapshot)` 逐条重放，返回 recovered 数量。快照打开或重放过程中抛异常会被包成 `TranslogException(shardId, "failed to recover from translog", e)`。若区间为空，`opsRecovered = 0`，但后续步骤一个都不少。

### 第三步：清标志、发通知、触发 flush

重放成功后，`assert pendingTranslogRecovery.get()` 确认标志仍在，然后 `pendingTranslogRecovery.set(false)`——明确注释「we are good - now we can commit」。紧接着 `translogEventListener.onAfterTranslogRecovery()`。对引擎来说，这个回调落到 `InternalEngine` 构造时的匿名实现：`flush(false, true)` 然后 `translogManager.trimUnreferencedTranslogFiles()`。注意 `flush` 用的是 `waitIfOngoing=true`：恢复必须完成提交，不能像 periodic flush 那样遇到在途 flush 就放弃。

### 第四步：flush 本身复用普通路径，不另写一套

回调里调的就是普通的 `InternalEngine.flush(boolean, boolean)`：先参数校验，拿 `readLock`，`flushLock.tryLock()` 失败则因 `waitIfOngoing=true` 阻塞等待；拿到后先 `flushActiveTranslogBatches()` drain 在途批次，再跑四项提交判据——其中「有未提交改动」在重放了文档后必然成立。于是 `ensureCanFlush()`（此时标志已 false，放行）、`rollTranslogGeneration()`、`commitIndexWriter(...)`、`refresh("version_table_flush", INTERNAL, true)`、`trimUnreferencedReaders()` 依次执行。重放结果由此固化成一个新提交点。

### 第五步：回调外的第二次 trim

flush 内部已经有 `trimUnreferencedReaders()`（释放不再引用的 translog reader），回调里又显式调一次 `trimUnreferencedTranslogFiles()`（按删除策略删除 translog 文件）。两者层级不同：前者操作 translog 的 reader 集合，后者触发 `TranslogDeletionPolicy` 的文件级清理。恢复场景要借这次机会把重放读过的旧文件真正从磁盘删掉，所以两次都要做。

### 第六步：监听器链如何传播一次 flush 失败

若回调里的 flush 抛 `FlushFailedEngineException`，`CompositeTranslogEventListener.onAfterTranslogRecovery` 会把它收进异常列表、继续调用后续监听器，最后 `maybeThrowTranslogExceptionAndSuppress` 抛出 `TranslogException(shardId, "Error while executing translog event listener", main)`。这个异常沿调用栈回到 `recoverFromTranslog` 的外层 catch：先把 `pendingTranslogRecovery` 重新置 true（防止后续提交），再调 `translogEventListener.onFailure(...)`——内部监听器的 `onFailure` 会把非 `AlreadyClosedException` 的异常交给 `failEngine(reason, ex)`，把分片推到失败状态。恢复期间的 flush 失败不是「返回个错误」而是「分片不可用」。

### 第七步：悲剧事件走另一条分派

内部监听器的 `onFailure` 对异常类型做了区分：`AlreadyClosedException` 走 `failOnTragicEvent()`，它检查 writer 或 translog 的悲剧异常并据此关引擎；其他异常才走普通的 `failEngine`。flush 内部提交阶段遇到 `AlreadyClosedException` 同样会先 `failOnTragicEvent(e)` 再抛出。这条分派保证「文件句柄层面已坏」与「一次普通 IO 失败」被区别对待——前者是灾难性的，后者只是让这次恢复失败。

### 第八步：调用方看到的恢复末态

`IndexShard` 的本地恢复路径在 `recoverFromTranslog` 返回后记一条 trace「shard locally recovered up to ...」，随后在 finally 里关闭旧引擎引用。此时新引擎的提交点已经是 flush 生成的新世代，translog 只剩新提交点之后的区间。下一次恢复若再次发生，只需从新 checkpoint 开始重放，工作量与上次恢复过的区间无关——这正是恢复末段 flush 的长期价值：它把「一次性重放成本」固化进提交点，避免反复重放。

<figure class="wiki-viz" data-viz="os-recovery-flush-fail-flow" data-kind="flow-chart" data-title="恢复末段 flush 失败时的监听器传播与引擎判失败路径"></figure>

## 一次操作里数据怎么变

看一次本地恢复，重放区间 `[101, 500]`，其中 400 条操作需要重放：

| 步 | 动作 | `pendingTranslogRecovery` | 提交点 generation | 保留的 translog 区间 |
|---|---|---|---|---|
| 0 | manager 构造完 | `true` | 旧代 G7 | G7 及更早文件 |
| 1 | `onBeginTranslogRecovery` + 读锁内开快照 | `true` | G7 | G7 及更早 |
| 2 | 重放 101–500 共 400 条 | `true` | G7 | G7 及更早 |
| 3 | 快照正常结束 | 仍 `true` | G7 | G7 及更早 |
| 4 | `set(false)`，触发 `onAfterTranslogRecovery` | **`false`** | G7 | G7 及更早 |
| 5 | 回调内 `flush(false, true)`：轮转 + 提交 | `false` | **G8（新）** | G8 |
| 6 | `trimUnreferencedTranslogFiles` 删除旧文件 | `false` | G8 | G8 |

第 3、4 步之间的顺序是全流程最需要记住的：重放完成但标志还没清、回调还没触发时，引擎处于「内存已追平、提交点仍是旧的」状态。若在这一瞬有人调普通 `flush`，`ensureCanFlush` 会因为标志为 true 而拒绝——这道闸门防止了提交一个与 translog 不一致的中间态。只有清标志之后，flush 才被允许。

第 5 步的提交得到的新 generation G8 是恢复的「检查点锚」：它让下次恢复的起点从 G7 之前的 checkpoint 前移到 G8 对应的 local checkpoint，那段 400 条操作的重放从此不必再做。第 6 步删掉 G7 及更早文件后，磁盘上的 translog 体积也回落——否则每次恢复都会留下一串永远不被清理的旧日志。

把第 3、4 步的窗口放到并发视角更清楚：重放线程持有 `readLock` 跑完快照、正在 `onAfterTranslogRecovery` 回调里等 flush，此时一个外部 force merge 触发的 `flush(false, true)` 可能已经在 `flushLock` 上排队。因为标志已清成 false，那个 flush 拿锁后会照常提交——它和回调里的 flush 谁先跑都不破坏正确性：两者都会先 drain 在途批次、都用当前 writer 状态建提交点，先提交的一方生成 G8，后到的那方看到「无未提交改动、非强制」就做一次空 flush 返回。真正危险的是标志未清的那个窗口，而 `ensureCanFlush` 正是为它设的闸门。

再想一层「重放到一半崩溃」的情形。若第 2 步重放 400 条时进程挂掉，`pendingTranslogRecovery` 仍为 true，回调从未触发，新提交点也没生成——下次重启会重新打开同一段 `[localCheckpoint+1, globalCheckpoint]` 快照重放一遍。这就是 translog 的存在意义：恢复本身不需要写提交点来「记住进度」，进度由未变的旧提交点加未删的旧日志隐式保存，只有完整跑完才用一次 flush 把这个隐式状态显式化。第 4 步清标志之所以放在重放成功之后，正是为了不让「半途状态」被误当成可以固化的完整状态。

## 关键取舍

**把 flush 藏在回调里，而不是让调用方显式调。** 好处是「恢复必提交」成为流程不变量，任何调用方都不会漏；代价是这段 flush 对读代码的人不显眼——它不在 `recoverFromTranslog` 的主线里，而是挂在监听器的默认空方法上。排障时必须顺着 `onAfterTranslogRecovery` 才能找到。

**`waitIfOngoing=true` 而非 periodic 的 false。** 恢复必须产出提交点，遇到在途 flush 就等到底；周期性 flush 则可以放弃。同一个方法靠一个布尔区分「必须成」与「可放弃」两种语义，代价是恢复路径的延迟可能被在途 flush 拖长，但换来了状态收敛的确定性。

**失败时把标志重新置 true。** 这是保守选择：宁可让分片失败、禁止后续提交，也不让一个半完成的恢复状态被当作「已完成」。代价是一次 flush 失败就把整个恢复判失败，没有「重试 flush 就好」的降级路径。

**监听器链不短路。** `CompositeTranslogEventListener` 逐个调用并聚合异常，让调用方的监听器在内部 flush 失败时仍收到通知。代价是异常被包了一层 `TranslogException`，原始 `FlushFailedEngineException` 退到 cause 链里，日志排查要多剥一层。

## 边界与常见误解

- **以为恢复重放完就直接可用，其实还要一次 flush 固化**：重放只把操作写回内存和未提交段，提交点仍是旧的；`onAfterTranslogRecovery` 里的 `flush(false, true)` 才是把结果写成新提交点、回收旧日志的那一步。
- **以为 flush 失败会让恢复返回错误但分片照常服务，其实分片会被判失败**：异常经监听器链回到 `recoverFromTranslog` 的 catch，标志重新置 true，`onFailure` 调 `failEngine`，分片进入失败状态。
- **以为零条重放就不用 flush，其实照样触发**：`opsRecovered == 0` 时回调仍执行，用来清掉可能存在的旧 translog 引用——这是清理收敛，不只是固化重放。
- **以为清标志和 flush 的顺序无所谓，其实顺序是硬约束**：flush 第一件事 `ensureCanFlush()` 见到标志为 true 就会抛异常，所以必须 `set(false)` 在先、`onAfterTranslogRecovery()` 在后。
- **以为回调里的 flush 与 periodic flush 是两套实现，其实是同一个 `flush(boolean, boolean)`**：差别只在 `waitIfOngoing`——恢复传 true 等到底，`Engine.flush()` 固定传 false 可放弃。
- **以为 flush 里的 trim 与回调里的 trim 重复冗余，其实一个是 reader 级、一个是文件级**：`trimUnreferencedReaders()` 释放 reader 集合，`trimUnreferencedTranslogFiles()` 触发删除策略真正删文件，恢复末段两者都要做。
- **以为 `AlreadyClosedException` 与普通失败走同一条分派，其实前者走 `failOnTragicEvent`**：它检查 writer/translog 的悲剧异常并关引擎；普通异常才走 `failEngine`。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/opensearch/index/translog/InternalTranslogManager.java` | `recoverFromTranslog` / `recoverFromTranslogInternal` | 恢复入口与「重放→清标志→回调」的内部流程 |
| `server/src/main/java/org/opensearch/index/translog/InternalTranslogManager.java` | `pendingTranslogRecovery` | 恢复期间禁止提交的布尔闸门 |
| `server/src/main/java/org/opensearch/index/translog/InternalTranslogManager.java` | `trimUnreferencedTranslogFiles` | 回调后按删除策略回收 translog 文件 |
| `server/src/main/java/org/opensearch/index/engine/InternalEngine.java` | `onAfterTranslogRecovery` | 内部监听器：flush(false, true) + trim |
| `server/src/main/java/org/opensearch/index/engine/InternalEngine.java` | `failOnTragicEvent` | AlreadyClosedException 的悲剧事件分派 |
| `server/src/main/java/org/opensearch/index/translog/listener/TranslogEventListener.java` | `onAfterTranslogRecovery` / `NOOP_TRANSLOG_EVENT_LISTENER` | 四个默认空方法的回调接口 |
| `server/src/main/java/org/opensearch/index/translog/listener/CompositeTranslogEventListener.java` | `maybeThrowTranslogExceptionAndSuppress` | 不短路地聚合多路监听器异常 |
| `server/src/main/java/org/opensearch/index/shard/IndexShard.java` | `recoverFromTranslog` / `runTranslogRecovery` | 分片侧恢复入口与重放 runner |
| `server/src/main/java/org/opensearch/index/engine/FlushFailedEngineException.java` | `FlushFailedEngineException` | flush 失败的包装类型 |

## 参考

- [OpenSearch 官方仓库：InternalTranslogManager](https://github.com/opensearch-project/OpenSearch)：`recoverFromTranslog` 与 `onAfterTranslogRecovery` 回调的原始实现。
- [OpenSearch 文档：Translog](https://opensearch.org/docs/latest/indices/apis/translog/)：translog 的恢复语义与 flush 的关系。
- [Apache Lucene：IndexCommit](https://lucene.apache.org/core/current/core/org/apache/lucene/index/IndexCommit.html)：提交点如何记录 userData 与 generation。
- [OpenSearch 文档：分片恢复](https://opensearch.org/docs/latest/tuning-your-cluster/shard-indexes/)：peer recovery 与本地 translog 重放的背景。

## 与主核 / AI 的关系

主核的恢复路径同样要在「重放完成」与「状态固化」之间划一条明确边界。这一页的工程启示是：把「必须发生的收尾动作」挂在流程回调里，而不是托付给调用方记得调，能让不变量成立；但一个布尔闸门（`pendingTranslogRecovery`）与一条回调链共同承担正确性时，顺序本身就是契约——清标志早一步或晚一步都会破坏它。给 agent 设计恢复类流程时，这类「状态标志 + 回调」的组合应当配显式的顺序注释与失败回滚（失败时把标志置回），否则重构一次就会丢掉隐藏在顺序里的保证。

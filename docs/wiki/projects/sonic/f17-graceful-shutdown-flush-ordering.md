---
project: sonic
feature: graceful-shutdown-flush-ordering
title: "优雅停机：先拒新命令，再强制刷 KV、整图重建 FST，退不回过早"
page_type: feature
schema_version: 2
refs:
  - path: server/src/tasker/shutdown.rs
    symbols: [ShutdownSignal, new, at_exit]
  - path: server/src/main.rs
    symbols: [spawn_tasker, spawn_channel]
  - path: server/src/channel/listen.rs
    symbols: [ChannelListen, teardown, CHANNEL_AVAILABLE]
  - path: core/src/store/kv/pool.rs
    symbols: [KvStorePool, flush, close, store_flush_lock]
  - path: core/src/store/fst/pool.rs
    symbols: [FstStorePool, consolidate, consolidate_item, graph_consolidate, graph_rebuild_lock, graph_access_lock]
---

# 优雅停机：先拒新命令，再强制刷 KV、整图重建 FST，退不回过早

## 先讲个场景

进程在后台任务里攒了两类状态：RocksDB 的待刷写内容和 FST 文件之外的 pending 词集合。系统送来了终止信号。此时新查询还在进来，已收下的命令也可能还拿着挂着的 store 句柄。如果只是让进程退出，内存里的词图改动与尚未落地变更就只留下临时或完全没有持久记录。这个停机流程更像先关住入口，再把两套存储排空；但排空过程中如果存储本身报错，进程仍可能带着部分只做了尝试的文件继续走到结束。

Sonic 把退出集中到一条顺序上：先阻塞连接入口，再对池里的 KV 逐库调用同步刷盘，再要求 FST 用强制合并把 pending 重建成正式文件。这样一次停机就把对后续消息的拒绝放在存储操作之前。第一件是对新命令说“服务正在关闭”，后两件均面对已经打开的存储对象。本页把这条规则和仅供后台定时器的周期性检查分开。

## 一句话职责

`ShutdownSignal::at_exit` 在收到进程信号后执行闭包：`main` 里先 `ChannelListen::teardown()` 置 `CHANNEL_AVAILABLE=false`，随后 `kv_pool.flush(true, |_| true)` 与 `fst_pool.consolidate(true, |_| true)`。`flush` 按池锁表挑选 KV，逐库让 RocksDB 等待刷写；`consolidate` 记录候选、在访问写锁下取图、写临时 `.fst` 再 `rename` 替换正式文件。关闭从未宣称取消已在处理器里的命令，也不自动重新打开任何库。

## 机制是什么

### 关停闸门先于持久化动作

`ChannelListen::teardown` 仅写一个全局布尔。之后 `on_message` 检查这个闸门，对已收到的新行返回 `ERR shutting_down` 之类的拒绝；监听线程和客户端线程没有在此时被通知终止。关停要走后续两个池，因为若先进行存储操作同时仍接受写命令，池会被新的并发写入不断改动。这与通常“发信号后立刻等所有线程 join”的不同之处要单独看。

### force 改变“何时做”，不改变“内容是什么”

定时 tasker 调 `flush(false, filter)` 与 `consolidate(false, filter)`，靠 `flush_after` / `consolidate_after` 过滤；退出时闭包传 `true`。因此，同一个池函数可以跳过未到间隔的对象；退出分支用同一语句但要求每一个通过 filter 的对象。`filter` 闭包在调用点固定为 `|_| true`，本页不把它当成任意路径都同样适用于全部 filter。

<figure class="wiki-viz" data-viz="sonic-f17-shutdown-order" data-kind="flow-chart" data-title="信号到达并非同时刷好全部数据：三步按拒绝新命令、KV 刷写、FST 合并的顺序进行"></figure>

## 数据结构长什么样

### 信号接收与池记录都不代表文件内容

`ShutdownSignal` 在 Windows 上建立容量为零的同步通道，handler 向它发送事件；在 Unix 上把三种终止信号阻塞到当前线程，再在 `wait()` 上取编号。它们交给闭包的是整数信号号，不包含某条连接、某条命令或尚未合并的词；闭包可以继续完成自己的收尾，但这里没有等待存储线程加入的专门点。

### 打开库、清表与时间字段分别被记录

KV 池里每个 `KvStoreId` 关联一个打开的数据库与 `last_flushed` 时间；池读锁与 `store_flush_lock` 服务于选择和执行两层。若对象已经因闲置被 janitor 关闭，它不在这张表中，`flush(true, |_| true)` 也不会为它重新打开数据库：这时强制只作用于仍打开的库。

FST 的强制合并除了待合并桶登记，还依赖已打开图的句柄与临时文件路径。池不把“已登记”与“已发布”混成一个布尔；登记集合清掉后，正在被读取的 store 句柄是否关闭由合并函数决定，而 `graph_pool` 中的条目则会按需移除。此项与定时器并无独立一份线程状态表。

| 状态 | 所在位置与变化 | 停机时不应替代的事实 |
|---|---|---|
| `CHANNEL_AVAILABLE` | 全局 `RwLock<bool>`，由 `teardown` 改 false 后不再恢复 | 它不是每个连接的状态，也不用来证明某条之前的写入已被持久化。 |
| `last_flushed` 与 `flush_after` | 每个打开 KV 的时间字段与配置阈值 | 退出 `force=true` 绕过阈值不等于每个库都会被选出，`open_count` 仍须另有观测。 |
| `graph_consolidate` 集合 | 池中登记的桶 id | 它是候选登记，不等价于把内存词表纳入正式文件。 |
| `.fst` 与 `.fst.tmp` | 同目录不同扩展名，合并结束用 `rename` 替换 | `rename` 成功不证明 FST 的 pending 集合与查询端同一时刻都看见新图。 |

池中已经持有的 `store_flush_lock` 不会关闭对象；它只把两次刷写串成先后。对象自己的句柄和时间状态保留到池被移除或进程结束时，因此不能以池范围的锁获得时长来推断每个库完成刷写的先后。强制合并路径里的 `ConsolidateStats` 只计本次尝试中移动、新增和跳过多少词，并不能成为对外声称全局一致性的凭证。该路径的时间更新、图文件、pending 集合和池句柄同时变化；各分支并不是“所有成功一起完成，所有失败一起不发生”。

## 怎么实现的

### 退出路径：调用两次强制操作，而非调用 tasker

`main` 在验证配置、创建两个池、启动后台 tasker 与通道线程之后才进入信号等待。Wake 时，先关闭通道闸门，再 `flush(true, |_| true)` 与 `consolidate(true, |_| true)`，最后记“已停止”日志。这里不直接 `join` 任何线程，也不调用 `kv_pool.close` 或从 `graph_pool` 中主动移除条目。原有的池在进程终止时被系统释放；文件既经强制刷写和正式图替换，至少已有一份来自这两条分支的同步尝试。

`flush` 首先拿 `store_flush_lock`，在池读锁下逐个过滤，计算 `last_flushed.elapsed()`，遇到反向时钟就按零处理并记录错误，而不是 `unwrap()` 崩溃。它只收集符合 `force` 或达到秒阈值项的 id，列表为空则直接返回。逐个刷时再读池并调用 `store.flush()`，成功增加计数并更新 `last_flushed`，失败只记错误；循环里 `yield_now()` 后继续。这个函数不关闭数据库，也不改变 `open_count`，无结果不等于没有任何磁盘文件已经改变。

### 合并路径：从候选中取出，再用临时文件替换正式图

`consolidate(true, |_| true)` 先取重建互斥锁，检查登记表为空则返回。第一段持访问写锁并读池与候选表，筛出 `force` 或超期的关键词；第二段再次持访问写锁删去这些登记；第三段才逐桶在访问写锁下取 store，`consolidate_item` 打开旧正式图，并以临时路径建立新的 `SetBuilder`。

建造时先把 `pending.push` 的键排序，与旧图的流合并；`pop` 键跳过，新增键按序插入。接着 `finish` 完成写入，只有成功后才 `fs::rename` 临时文件到正式名。`pending.push` 与 `pending.pop` 在完成这一路径后清空，若 `consolidate_item` 需要关闭旧句柄，则把对应 store 从池中移除。提前遇到打开或构造错误时，并不清除 pending，也不把临时文件说成已发布；调用者仍看到布尔型 `should_close` 的默认值。

<figure class="wiki-viz" data-viz="sonic-f17-consolidate-rename" data-kind="state-diff" data-title="旧正式图、内存 pending 与临时文件：前提错误和最终 rename 的成功不是同一状态"></figure>

## 一次操作里数据怎么变

设有一个 KV 库和一个 FST 桶，二者都有从上次定时周期后积累的变更。信号到底前，KV 的 memtable 含未刷写记录；FST 的正式文件仍是旧词集，`pending.push` 中多了“date”。`at_exit` 开始：闸门先置 false，于是之后到来的消息只得到拒绝，不再产生新写入。KV 的 `flush` 逐个库调用 `flush_opt` 并 `set_wait(true)`，日志成功时更新这次库的时间。FST 的合并候选不为空，因 `force` 不再等 `consolidate_after`，旧图与 push/pop 被用来构建临时图，成功时 `rename` 覆盖正式名，随后清空 pending。

如果 KV 刷写失败，该次 `flush` 记错误，不因一个库失败就替所有库的成功打勾；闭包继续调用 FST 合并。若 FST 的旧文件打不开或临时文件建立失败，函数返回假值，调用者记日志并继续，临时文件可能留在原地、pending 也可能未清；正式 `.fst` 仍是上一次的状态，启动后新查询不可见这批词。这个路径不能用“进程退出”来替代观察，也不说明下次启动会自动补合并。如果旧正文仍在旧图中，重启后的首次查询只会按已发布的正式图执行，等待词表的另一端是 KV 的倒排和写入日志。

第二个时刻也有另一类结果：KV 队列的某个库已经不在池中，则该次 `flush` 不把它列入工作，日志中的成功计数可能为较小值。只经历闸门改变而没完成持久化时，实际结果只是拒绝新命令；`kv_pool` 与 `fst_pool` 的打开对象仍在原表中，日志所说的处理并不等于文件层面的稳定状态。KV 中仍在池内的库被逐个尝试等待刷写，失败只表现为该次没有增加成功计数。FST 的每一次尝试都从打开旧图开始，临时文件与正式文件的路径由同一个桶 id 决定，最终替换只发生在 `finish` 成功之后。若某个步骤没走完，pending 和正式图可能仍停留在上一份状态，不能只凭一个日志行判定词集已稳定。


## 关键取舍

- **先拒命令，不在退出时立即断连接。** 断开监听与已有客户端的线程需要更多生命周期管理和错误传播；把入口置关节省路径，也允许某个仍在执行的控制命令走完自己的栈。代价是外部可能在极短窗口内仍看到一条正在监听的 TCP、却只收到关闭拒绝。
- **复用定时器的函数，通过 `force` 单列语义。** 不在退出时另写一套文件写入，因此完成逻辑集中；代价是退出函数并不排斥运行中的定时 tasker。如果两路同一时刻碰到同一个 FST key，`graph_rebuild_lock` 和池锁会仲裁结局，但闭包不等待独立线程的最后一轮。
- **FST 走整图临时替换，不就地插入。** 保持只读图的原子发布与查询可见性边界；代价是每次强制 merge 成本与图大小相关。退出前调用并不是撤回尚未合并词的能力；只是把旧图和新词表做最后一次尝试。

## 边界与常见误解

- **收到 SIGTERM 不等于处理器内的命令已经结束。** 关停只影响之后是否接受新消息；比如正在进行中的查询或尚未完成的写，取决于该命令实际完成的锁和拷贝，不能在全局没有任何记录时声称回执一致。
- **强制刷写与强制合并也不证明每个池条目都被覆盖。** `flush` 只对能在池里找到的对象调用，遍历与刷写之间没有一份单独完成的覆盖表；`consolidate` 先读候选并移走。无登记的桶不会因为在退出时调用过一次就自动出现新的 FST 内容。
- **只关闸门而未完成持久化时，实际上只拒绝了新命令。** 池里仍有打开对象，日志中的“处理过”不等于全部状态已稳定；应把连接拒绝、文件替换和各自的时间字段分开记录。
- **`rename` 与清空 pending 不是一个步骤。** 只有成功才进入替换分支，早期打不开旧图或临时图构建失败时，函数带着默认返回值返回并保留 pending。随后进程结束只说明这次尝试没有完成，不能冒充整图重建，也不保证下次启动的周期一定会补上这批词。

## 源码落点

- [退出信号与闭包入口](/D:/opensource-repos/search/sonic/server/src/tasker/shutdown.rs#L1-L88)：Unix `SigSet` 与 Windows 控制事件通道，`at_exit` 只交整数信号号。
- [装配顺序与强制调用](/D:/opensource-repos/search/sonic/server/src/main.rs#L123-L168)：先启后台线程、再等待信号，日志与 `flush`、`consolidate` 的先后。
- [关停闸门](/D:/opensource-repos/search/sonic/server/src/channel/listen.rs#L94-L97)：只把全局布尔设为 false。
- [KV 强制刷写选择与逐库调用](/D:/opensource-repos/search/sonic/core/src/store/kv/pool.rs#L237-L319)：池锁、时钟回退兜底、成功计数和时间更新。
- [FST 候选、临时图与替换](/D:/opensource-repos/search/sonic/core/src/store/fst/pool.rs#L288-L426) 与 [单桶合并细节](/D:/opensource-repos/search/sonic/core/src/store/fst/pool.rs#L442-L638)：登记清理、pending 空跳过、临时文件与 `rename`。

## 参考

- [Sonic 服务端主入口](https://github.com/valeriansaliou/sonic/blob/master/server/src/main.rs)：退出流程的源码出处；本页未运行服务进程或向其发送真实信号。
- [Sonic FST 池改造](https://github.com/valeriansaliou/sonic/blob/master/core/src/store/fst/pool.rs)：待合并登记与整图重建；不将文档的持久性表述为跨库事务。

## 与主核 / AI 的关系

把搜索服务背后的索引当作模型上下文来源时，停机窗口内的“已写入”回答可能指的是内存可见，不代表重启后的 FST 已含新词。应在部署层保证拒绝期不把新写入当作已持久，且把重启后的检索结果、KV 中的倒排和 FST 中的词表分开核验。本页的关机顺序只属于 Sonic 服务，不能据此推断任意向量库或模型缓存在 SIGTERM 下会如何保存其内部状态。

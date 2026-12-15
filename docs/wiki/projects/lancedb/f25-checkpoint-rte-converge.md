---
project: lancedb
feature: checkpoint-rte-converge
title: checkpoint_rte：把实时写层收敛进基准表
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/checkpoint.rs
    symbols: [checkpoint_rte, drain_to_targets, issue, backoff, status_of, is_retryable, is_lost_claim, CheckpointOutcome, Attempt, POLL_INTERVAL, MAX_REISSUES, MAX_RETRIES]
  - path: rust/lancedb/src/table/rte_stats.rs
    symbols: [RTEStats, TableShardStats, SsTableStats, newest_sstable_generation, outstanding_sstables, compacting]
  - path: rust/lancedb/src/table.rs
    symbols: [checkpoint_rte, flush_rte, compact_rte, get_rte_stats]
---

# checkpoint_rte：把实时写层收敛进基准表

## 先讲个场景

一张打开了实时写路径（RTE）的表，新写入先进内存 memtable，再刷成一层层的 SSTable，旧的分片基准表暂时不动。读的时候两边一起看、按主键去重，所以写很快、读也不丢新数据。但代价是追加层会越堆越厚：层多了读放大上升，旧的 SSTable 迟迟不回收，空间也下不来。运维需要一个动作，把「截至某一刻写进追加层的数据」真正合并回基准表，并确认旧文件已经消失。这就是 `checkpoint_rte`——它不是一次「发起压缩就返回」的短调用，而是一个在客户端里跑完的收敛循环：冻结一次、钉住目标代次、反复触发压缩并轮询统计，直到目标文件全部排空。

这个动作最反直觉的地方在于「完成」怎么判定。`compact_rte` 只是派发一轮压缩就返回，返回值里没有任何「我合并完了」的凭证——并发写入会让「压缩了多少个文件」这种计数立刻失效。真正的凭证放在分片清单的代次号里：它是持久化状态，客户端每次轮询都重新读取，因此即使中途进程崩掉、换一个客户端接着轮询，也能从同一个事实继续。理解 checkpoint 的关键，就是理解「冻结点 + 代次水位 + 客户端轮询」这三件事怎么配合。

<figure class="wiki-viz" data-viz="lancedb-checkpoint-rte-converge-steps" data-kind="step-machine" data-title="从触发压缩到旧代次文件消失的推进"></figure>

## 一句话职责

冻结实时写层、读取各分片最新的 SSTable 代次作为目标水位，然后在客户端触发压缩并轮询分片统计，直到不晚于水位的 SSTable 全部排空；期间可随时放弃、重复执行安全，且不为调用方设定超时。

## 机制是什么

### 收敛的是「某一刻的追加层」而不是整张表

模块头的注释把语义说得很清楚：目标集合在 checkpoint 开始时固定，此后新建的 SSTable 不在目标里。这正是它能在持续写入下终止的原因——压缩期间新写的文件不会让水位不断后退，checkpoint 总会收敛到某个瞬间的新鲜层。反过来说它是「尽力而为」：它把某一时刻之前写入的数据收进基准表，不承诺把调用期间的新写也收进去。把它理解成一个可以定时跑的收敛动作，而不是一次全表合并，才不会用错。

### 完成凭证是代次号，不是压缩返回值

`compact_rte` 派发一轮压缩就返回，不持有 socket；注释明确写「没有东西需要 reconcile，客户端可以在操作中途消失」。完成与否从 `get_rte_stats` 返回的分片统计里读：`TableShardStats` 带 `sstables`，每个 `SsTableStats` 有 `generation` 与 `bytes`；`newest_sstable_generation` 取最大代次作为水位，`outstanding_sstables(target)` 数出代次不高于水位、仍未合并的文件数。压缩按最老优先排空，所以这个计数单调下降，能安全地作为终止条件。

### 循环在客户端，服务端不保存进度

`drain_to_targets` 是客户端侧的循环：每次读统计、算未完成数、必要时触发一轮压缩、睡一个轮询间隔，再读下一轮。没有服务端的会话状态，没有长连接。注释解释了这个选择的两个好处：客户端中途退出不会留下悬挂连接或需要清理的会话；换一个进程用同一张表继续轮询，能从持久化的代次状态接着判断。代价是循环本身没有活性保证——如果两个压缩任务一直排队，checkpoint 也会一直等，这一点被刻意留给调用方用超时来控制。

### 轮询间隔是固定的

`POLL_INTERVAL` 固定为 5 秒，注释解释「一轮轮询大致对应一轮压缩，是答案可能变化的粒度」。它像 `wait_for_index` 一样不做成可配置参数：在已经收敛的表上几乎不花时间（读到空目标就直接返回），在最后一轮压缩落地后最多多等一个间隔。固定值让调用方对最坏尾部延迟有稳定预期，不必为每个场景调参。

### 没有活性边界，超时归调用方

模块注释专门写「No liveness bound — the caller owns the deadline」。压缩线程池是全 pod 共享的半容量池（默认 2），排队中的 checkpoint 与正在合并的 checkpoint 从外面看完全一样——两者都表现为 `compacting=true` 且未完成数不降。客户端无法区分「在等许可」和「在真正合并」，任何基于空闲次数的超时都可能杀掉本来会完成的收敛。所以库里不设超时，需要截止时间的调用方自己包一层。

<figure class="wiki-viz" data-viz="lancedb-checkpoint-rte-converge-gantt" data-kind="timeline-gantt" data-title="客户端轮询与服务端压缩在时间轴上的重叠"></figure>

## 数据结构长什么样

### RTEStats 与 TableShardStats

`get_rte_stats` 返回 `Option<RTEStats>`，里面是 `table_shards` 数组，一张表在每个节点上可能有多个 table shard，注释强调「压成一个总数会掩盖那个真正热的 shard」。`TableShardStats` 带 `shard_id`、`status`（Active 或 Sealed，后者表示删表两阶段提交进行中）、`writer_epoch`、`manifest_version`、`current_generation`、`sstables`、`compacting`、`memtables` 等字段。`None` 表示这张表不是 WAL 支撑的——注释说「零值结构体会被误读成测量值」，所以用 `None` 而不是填满 0 的结构体。

### 两类文件统计的分工

`SsTableStats` 带 `generation`、`bytes` 和可选的 `rows`。`rows` 默认不返回，因为每次行数统计都要打开一个未缓存的 Lance 数据集，而 checkpoint 轮询只需要代次号。`MemtableStats` 带 `generation`、`rows`、`bytes`、`batches` 与 `indexes`，其中 `indexes` 直接回答「为什么这张表的新鲜层搜索在某个列上是暴力扫」。checkpoint 关心 SSTable 代次，memtable 的统计是给可观测性用的，两类数据共用一个快照返回。

### 水位表：HashMap 按 shard_id 定位

`checkpoint_rte` 把每个分片的 `newest_sstable_generation()` 收进一个 `HashMap<String, u64>`，键是 `shard_id`。新分片的代次号对不上旧水位时不会误判——`outstanding_sstables` 只数代次不高于目标的水位内文件，新文件会被忽略。这个按分片存水位的设计让「同一张表不同分片进度不同」成为常态而不是异常：有的分片可能已经排空，有的还有一个长尾，循环按各自水位判断，全部为零才结束。

### 三个故障分类谓词

`status_of` 从错误里取 HTTP 状态码，没有重试故事的（已翻译的 `TableNotFound`、根本没到服务端的连接失败）返回 `None`，一律终止。`is_retryable` 认 429（闩锁占用、池满、pod 重放 WAL）与 503（排空中的节点或代理），`is_lost_claim` 认 421（持有节点失去 claim，只有 `flush` 能重新认领）。测试 `taxonomy_round_trips` 断言两个谓词不重叠，尤其 421 不能被当成可重试——就地重试只会再问同一个已经没有 claim 的节点。

### 两份独立的重试预算

`MAX_RETRIES = 8` 管单个请求内可重试故障，每次成功就重置，配 `RETRY_BACKOFF_BASE = 100ms` 起、倍增至 `RETRY_BACKOFF_MAX = 5s` 的退避，注释估约 16 秒重试量。`MAX_REISSUES = 3` 管 421 之后的「从 flush 重来」，两者刻意不共享：claim 反复丢失是坏节点，需要尽早报错；而争用是常态，值得一份真正的预算。注释记录了一个真实踩坑：共用一个计数器会让只是受争用的表先耗光 421 预算，然后怪到一个从未丢失过的 claim 上。

### 两个结果枚举

`Attempt<T>` 表示一次 LSM 请求的结果：要么 `Ok(T)`，要么 `ReissueFromFlush`（节点丢了 claim，调用方必须从 flush 重来）。`CheckpointOutcome` 表示排空循环的结果：`Done` 或 `ReissueFromFlush`。两层都把「需要重新认领」作为一个显式分支向上抛，而不是藏在错误里让每层各自重试——只有最外层的 `checkpoint_rte` 才有资格决定重新从 flush 开始。

## 怎么实现的

### 入口：Table 上的薄封装

`Table::checkpoint_rte` 是公开入口，内里调用 `checkpoint.rs` 的同名函数；`flush_rte`、`compact_rte`、`get_rte_stats` 也都是 `Table` 上的薄封装，实际动作由后端实现。客户端循环只依赖这四个方法，不直接碰远端协议。把收敛逻辑放在客户端而不是服务端的直接后果是：调用方看到的只是一次普通方法调用，但背后可能横跨多轮 HTTP 请求与多次压缩派发。

### 第一步：冻结，把未落盘的写变成 SSTable

`checkpoint_rte` 的外层是一个 `for reissue in 0..=MAX_REISSUES` 循环。循环体第一件事是 `issue(|| table.flush_rte())`——把内存 memtable 刷成 SSTable。注释特别说明水位必须在 freeze 之后读：freeze 会把这次调用之前写下的所有内容变成 SSTable，早读会漏掉它们。flush 是幂等的：空 memtable 的 freeze 是空操作，重新认领后重复 flush 不会凭空造出空文件。

### issue 的就地重试

`issue` 是一个泛型函数，接收一个每次调用都会重新发请求的闭包。它循环调用：成功就返回 `Attempt::Ok`；遇到 421 就返回 `Attempt::ReissueFromFlush` 交给外层；遇到可重试错误且未超 `MAX_RETRIES` 就退避后重试；其他情况把原错误原样返回。注释解释「原样返回」的价值：「九次 429 后失败」比「checkpoint 失败」信息量大得多，排空中的节点也带着服务端自己的消息——合成错误会丢掉这些线索。每次成功都会重置重试计数，所以一次长 checkpoint 里的零散争用不会累积到上限。

### 第二步：读统计并钉住水位

flush 成功后调用 `issue(|| table.get_rte_stats(false))`，`false` 表示不要行数，只要代次。返回 `None` 直接成功返回——不是 WAL 支撑的表没有追加层可收敛，注释承认这里除了竞态外 flush 本应先报错。`Some(stats)` 时遍历 `stats.table_shards`，用 `newest_sstable_generation()` 取每个分片最新代次，收进 `targets`；如果 `targets` 为空（所有分片追加层都空），也直接成功返回。这两条捷径让在已收敛表上调用 checkpoint 几乎零成本。

### 第三步：派发给排空循环

拿到水位后调用 `drain_to_targets(table, &targets)`。返回值是 `CheckpointOutcome`：`Done` 就成功返回；`ReissueFromFlush` 就退避后继续外层的下一次 `reissue`。外层循环最多跑 `MAX_REISSUES + 1` 次，每次都从 flush 重新开始——因为 421 之后只有 flush 能重新认领节点。全部次数都因丢 claim 失败后，返回一条明确说明「持有节点反复丢失 claim、已从 flush 重来最大次数」的运行时错误。

### 排空循环：每轮先读统计

`drain_to_targets` 的循环体第一步同样是 `issue(|| table.get_rte_stats(false))`，421 直接把 `ReissueFromFlush` 上抛，其他错误照常传播。然后算未完成数：遍历分片，跳过 `targets` 里没有的分片（新一轮可能出现的新 shard），对有Water位的分片调用 `outstanding_sstables(target)`，把计数累加；只有当某分片有未完成文件时才把 `all_compacting` 与该分片的 `compacting` 取与——没有未完成的分片被跳过，不会被当成空闲。

### 排空循环：收敛判定

如果 `outstanding == 0`，说明所有目标代次的文件都排空了，返回 `Done`。这是唯一的成功出口。注意判据是"不晚于水位的 SSTable 没有了"，不是"没有 SSTable 了"——水位之后的新文件不算未完成。这正是 checkpoint 能在持续写入下终止的关键：目标集合冻结在那一刻，后面写多少都不会改变终止条件。

### 排空循环：是否再派发一轮压缩

还有未完成文件时，若 `all_compacting` 为真，说明每个有未完成文件的分片都已有压缩在跑（闩锁从派发时一直持有到压缩结束，包括排队等 pod 级许可的时间），就不再叠加，跳过派发直接睡一个轮询间隔。若不是全在压缩，就调用 `table.compact_rte()` 派发一轮：421 返回 `ReissueFromFlush`；不可重试错误原样返回；可重试错误（实际上意味着一个分片闩锁都没抢到）不就地重试，直接落到下面的睡眠，用 `POLL_INTERVAL` 当退避。注释解释这一支：「它要争的闩锁正是干活的那个，就地重试只会再抢一次」。

### 排空循环：睡眠与再次读取

派发或跳过后睡 `POLL_INTERVAL`（5 秒），然后回到循环开头重新读统计。睡眠是唯一的等待方式，没有忙等也没有条件变量——服务端状态是持久化的，客户端只需按固定节奏重读。整个循环的每一次迭代都是自包含的：读快照、算未完成、决定是否派发、睡。任何一次迭代之间进程退出，都不会留下需要清理的客户端状态，下一次调用从 freshly 读到的水位重新开始。

### 重试分类的测试护栏

`taxonomy_round_trips` 测试遍历 429、503、421 与若干终止状态码，断言每个状态在两个谓词里的归属；`errors_without_a_status_are_terminal` 断言无状态码的错误（连接重置、已翻译的 TableNotFound）都不可重试、不算丢 claim。这两个测试守住的正是上面分拨的正确性：一旦 421 被误判为可重试，丢 claim 时就会原地打转，永远等不到 flush 重新认领。

<figure class="wiki-viz" data-viz="lancedb-checkpoint-rte-converge-fork" data-kind="flow-chart" data-title="压缩期新写入与目标集合之外的判定分叉"></figure>

## 一次操作里数据怎么变

### 冻结前后追加层的变化

调用前表上可能有若干 memtable 与一批历史 SSTable。`flush_rte` 把当前 memtable 刷成新 SSTable，追加层多出一代文件，旧 memtable 清空。水位在这一刻读取：每个分片取最新代次，例如 shard A 水位为 7、shard B 水位为 4。这些数字是之后所有判断的基线——freeze 之前写下的所有行都在水位之内，freeze 之后的新写会得到更大的代次，落在水位之外。

### 一轮压缩后的统计变化

第一轮 `get_rte_stats(false)` 显示 shard A 有代次 3、5、7 三个未合并文件，`outstanding_sstables(7)=3`；派发一轮压缩后，下一轮只剩代次 7，`outstanding=1`。计数从 3 降到 1，不是布尔变化——注释专门解释了为什么用计数：「一次压缩只排空有界的前缀，布尔值会让除最后一轮外的每轮都读成无进展」。压缩按最老优先，所以计数单调下降，客户端可以放心地把它当进度。

### 并发写入时的目标集合

压缩期间有新写入产生，flush 后 shard A 出现代次 8 的 SSTable。`outstanding_sstables(7)` 不把代次 8 算进去，所以新文件既不会阻止收敛，也不计入进度。checkpoint 在代次 7 排空时返回成功，代次 8 留给下一次 checkpoint 或后台压缩。这就是「收敛的是某一刻的追加层」在统计数据上的具体表现。

### 丢 claim 时的重来

某轮 `compact_rte` 返回 421，`drain_to_targets` 立刻返回 `ReissueFromFlush`，外层退避后从 `flush_rte` 重新开始：重新冻结（幂等）、重新读统计（水位可能已经变了，因为期间有新写）、重新派发排空。之前钉住的水位被丢弃，新一轮基于新的事实。重复最多 3 次后放弃，把明确错误交给调用方——不会在一个坏节点上无限重来。

### 429 与 503 的就地重试

某轮 `get_rte_stats` 返回 429（闩锁占用或池满），`issue` 退避 100ms 后重试；仍 429 就 200ms、400ms……一直加倍到 5 秒上限，最多 8 次。每次成功都把计数清零，所以一轮里偶尔的争用不会累积。若 8 次都失败，最后那个 429 原样抛出，调用方看到的是带状态码的真实故障，而不是被包装过的通用错误。

## 关键取舍

### 客户端循环 vs 服务端长任务

把收敛循环放在客户端，换来的是「崩了也没状态要清理」和「换个进程能接着轮询」；代价是调用方以为只发了一次请求，实际背后可能有多轮 HTTP 与压缩派发，而且没有服务端任务 ID 可供查询。注释把这条取舍写得很直白：完成状态从持久化的代次号读，而不是从一次压缩响应里的计数读。

### 冻结水位 vs 追平所有写入

目标集合在开始时固定，让 checkpoint 在持续写入下也能终止；代价是它只是「尽力而为」的收敛，不保证把调用期间的新写也收进去。如果要求严格追平，调用方得在静默期调用或反复运行到水位稳定。这个边界是语义层面的，不是实现缺陷。

### 不设超时 vs 内建活性保护

库里刻意不加活性边界：pod 级压缩池的排队与真正合并从统计上看不可区分，任何空闲超时都可能误杀会完成的收敛。把截止时间交给调用方，让了解业务节奏的人决定等多久。代价是默认调用可能无限等待——调用方必须自己理解这一点并配上外部超时。

### 状态分类的精细预算

429/503 就地重试、421 从 flush 重来、无状态码错误终止，三套语义配两份独立预算。牺牲了一点代码复杂度，换来坏节点能快速报错、常态争用有足够预算。测试把四个状态码的归属钉死，防止「421 被当成可重试」这类会让循环空转的回归。

## 边界与常见误解

- **checkpoint 不是一次压缩调用**：它是客户端里的冻结—派发—轮询循环，`compact_rte` 本身只派发一轮就返回。
- **完成看代次不看压缩返回值**：`outstanding_sstables(target)` 数不高于水位且未合并的 SSTable，单调下降到 0 才算完成。
- **水位冻结在调用开始时**：期间的新写落在水位之外，不会被这次 checkpoint 收敛，也不要用一次调用去追求「全部追平」。
- **表里没有 WAL 支撑时返回成功**：`get_rte_stats` 返回 `None` 表示没有追加层可收敛，不是错误。
- **没有内建超时**：pod 级压缩池排队与真正合并不可区分，调用方必须自己设置截止时间。
- **421 不能就地重试**：它表示节点丢了 claim，只有 `flush` 能重新认领，`is_lost_claim` 与 `is_retryable` 刻意互斥。
- **`compacting=true` 不等于「我的压缩在推进」**：闩锁从派发时持有，包括排队等许可的时间；它只表示「别再叠加」。
- **轮询固定 5 秒且不可配**：对齐 `wait_for_index` 的风格，已收敛表上几乎零成本，最后一轮后最多多等一个间隔。
- **按分片存水位**：一个分片排空不代表整表完成，所有分片的目标计数都为零才返回。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `rust/lancedb/src/table/checkpoint.rs` | `checkpoint_rte` / `drain_to_targets` | 冻结、钉水位、派发与轮询的主循环 |
| `rust/lancedb/src/table/checkpoint.rs` | `issue` / `backoff` / `status_of` / `is_retryable` / `is_lost_claim` | 故障分类、就地重试与重认领分拨 |
| `rust/lancedb/src/table/rte_stats.rs` | `RTEStats` / `TableShardStats` / `outstanding_sstables` | 分片统计形状与未完成文件计数 |
| `rust/lancedb/src/table.rs` | `checkpoint_rte` / `flush_rte` / `compact_rte` / `get_rte_stats` | 公开入口与后端动作封装 |

## 参考

- [LanceDB 官方文档](https://docs.lancedb.com/)
- [LanceDB 源码仓库](https://github.com/lancedb/lancedb)
- [Lance 数据集格式说明](https://github.com/lancedb/lance)

## 与主核 / AI 的关系

checkpoint_rte 把「新鲜层收敛到基准层」做成一个可放弃、可重入、以持久化代次为完成凭证的客户端循环，与主核 `engine/db/` 里 checkpoint 与后台压缩的分工同构：触发和验证分离，进度落在 durable state 上而不是会话里。差别在于这里把轮询与重试策略完全放进客户端，服务端只暴露无状态的统计与派发接口。

对 AI 工程而言有四个要点：把收敛当成定时维护动作而不是一次请求；用水位之外的文件不算进这次收敛来理解它的尽力而为语义；自己给调用包上截止时间；看到 421 要从 flush 重来而不是原地重试。把「冻结点 + 水位 + 轮询凭证 + 故障分类」显式建模，agent 才能安全地编排 RTE 表的收敛而不误判完成或空转。

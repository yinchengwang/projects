---
project: sonic
feature: channel-statistics-snapshot
title: "通道统计是四个全局计数加一次现场采集：延迟只记整毫秒且跳过零值"
page_type: feature
schema_version: 2
refs:
  - path: server/src/channel/statistics.rs
    symbols: [START_TIME, CLIENTS_CONNECTED, COMMANDS_TOTAL, COMMAND_LATENCY_BEST, COMMAND_LATENCY_WORST, ChannelStatistics, ensure_states, gather]
  - path: server/src/channel/message.rs
    symbols: [ChannelMessage, COMMAND_ELAPSED_MILLIS_SLOW_WARN, extract]
  - path: server/src/channel/handle.rs
    symbols: [ChannelHandle, client, AutoDecrement]
  - path: server/src/channel/command.rs
    symbols: [ChannelCommandBase, ChannelCommandSearch, ChannelCommandIngest, ChannelCommandControl, gather]
---

# 通道统计是四个全局计数加一次现场采集：延迟只记整毫秒且跳过零值

## 先讲个场景

想知道「服务跑多久了、现在连着几个客户端、一共处理了多少条命令、最快最慢的命令各花了多久」。前三个可以直接从计数器读，最后一个不能：延迟没有样本序列，只有两个极值槽位在写入时被就地更新。

更要紧的是「谁在什么时候写这些计数」。连接数在建立与断开两端各动一次，命令数在每条消息处理完动一次，延迟极值只在耗时大于零时被比较。若有任何一处漏写或写重，统计出来的数字不会报错，只会缓慢偏离。这一页把四个全局计数、一个就地更新的极值对、以及一次把三者加上存储池计数采集起来的过程讲清楚。

还有一个容易被忽略的细节：这些数字之间并不独立。命令数增加会同时影响极值槽位，`STATS` 命令自己也会被计入命令总数；因此「读一次统计」这件事本身就在改变统计。

## 一句话职责

`statistics` 模块定义四个 `RwLock` 全局量：连接数、命令总数、最快耗时、最慢耗时，外加一个 `LazyLock<Instant>` 的启动时刻。`ChannelStatistics::gather` 在读取时把启动时刻换算成秒级 uptime，把四个计数各取一次，再从 KV 池与 FST 池拿三个池内计数，拼成一份结构。写入侧分散在 `handle.rs`（连接出入）与 `message.rs`（每条命令的耗时与总数）。`ensure_states` 只做一件事：用一次 `deref` 触发 `START_TIME` 初始化，使启动时刻早于第一次真正读取。

## 机制是什么

### 四个计数用 RwLock 而不是原子

四个全局量都是 `RwLock<u32>` 或 `RwLock<u64>`，不是 `AtomicU32` / `AtomicU64`。读路径 `gather` 只取 READ 锁并把值拷出，写路径在各自的临界区里改。源码在 `message.rs` 的统计更新处留了两行注释解释这个选择：用「写锁而不是先读锁再写锁」，并链接到一个修复死锁的 PR——一次命令处理里要比较并可能更新两个极值槽位，若先取读锁再升级，中间会出现「同时持有两个锁」的顺序问题；改用写锁让每次更新只有一个持有者。

代价也直接：每次读统计要与全部写者竞争同一把锁，但这发生在 `STATS` 命令上，不是热路径。

<figure class="wiki-viz" data-viz="sonic-f18-statistics-flow" data-kind="flow-chart" data-title="四个计数的写入点：连接建立/断开、命令结束；以及 gather 的读取点"></figure>

## 数据结构长什么样

### 快照结构与全局结构分开定义

`ChannelStatistics` 的字段全是整数，但起点不同：`uptime` 来自时间差，`command_latency_best`/`worst` 来自两个槽位，`kv_open_count` 来自池的当前数量。这决定了它的每一列都不能用来做「历史趋势」——它们只是某一刻的值，没有样本序列。

| 字段 | 类型 | 更新方式 | 可回答的问题 |
|---|---|---|---|
| `uptime` | `u64` | 采集时算差 | 进程活了多久（秒） |
| `clients_connected` | `u32` | 连接建/断时增减 | 当前会话数 |
| `commands_total` | `u64` | 每条消息 +1 | 处理过多少条命令 |
| `command_latency_best` | `u32` | 仅在耗时 > 0 且更小 | 正耗时命令的最快值 |
| `command_latency_worst` | `u32` | 仅在更大时 | 最慢值 |
| `kv_open_count` | `usize` | 每个刷新周期重算 | 当前打开的 KV store 数 |
| `fst_open_count` / `fst_consolidate_count` | `usize` | 每个刷新周期重算 | 打开的 FST store 数 / 整理次数 |

`ChannelStatistics` 是纯数据，`Default` 派生出的零值副本不是一种「采集结果」而是「尚未初始化」的占位。`gather` 的结果在可用性上区别于一个默认构造的对象：前者有 `uptime` 与池计数，后者恒为零。所有数值都是无符号，因此无需处理负数，但也意味着「无法表达缺失」。

### 极值是「跨命令族」的，不属于哪个命令类型

`best` 与 `worst` 是全局量，不按命令族、不按 collection 分组。四个值槽位在整个进程里只有一个实例，因此当 ingest、search、control 三类命令先后跑过，快照里留下的极值无法归因到某一类命令。

对观测者来说，这意味着「最快的一次」可能是一次 ingest 而不是检索。把 latency 理解为检索专用指标会误判。

<figure class="wiki-viz" data-viz="sonic-f18-statistics-fields" data-kind="matrix-grid" data-title="数据的更新时机：时间差、连接两端的增减、命令级极值、池内刷新"></figure>

| 字段 | 来源 | 本页关注的区别 |
|---|---|---|
| `uptime` | `START_TIME.elapsed().as_secs()` | 秒级整数，不是毫秒；从 `Instant` 零点算起。 |
| `clients_connected` | `CLIENTS_CONNECTED` | 由连接处理的两端维护，靠 RAII 守卫保证递减。 |
| `commands_total` | `COMMANDS_TOTAL` | 每条消息处理完 `+= 1`，与成功失败无关。 |
| `command_latency_best` / `worst` | 两个极值槽位 | 只在「耗时大于零」时更新 best；worst 始终取最大值。 |
| `kv_open_count` | `kv_pool.count()` | 当前打开的 KV store 数。 |
| `fst_open_count` / `fst_consolidate_count` | `fst_pool.count()` 返回的二元组 | 打开的 FST store 数与已整理次数分成两个字段。 |

`ChannelStatistics` 派生 `Default`，所有字段都是整数，因此有一个「全零」的合法实例。`gather` 不用它，但 `Default` 的存在意味着「构造一份空统计」与「采集一份真实统计」在类型上无法区分——两者都能被同一份序列化逻辑处理。

`COMMAND_LATENCY_BEST` 的更新条件比 worst 多一个判断：`command_took_millis > 0 && (*best == 0 || command_took_millis < *best)`。它把「零毫秒命令」排除在最优值之外，注释解释了原因：不做任何工作或 IO 的命令会把统计拉得没有意义。于是 best 的语义是「至少花了一毫秒的命令里最快的那个」，而 worst 不排除零值——零毫秒永远不会大于已记录的最大值，所以无需特判。

两个极值槽位都用 `0` 作为「还没有记录」的初始值，这与「确实测到 0 毫秒」撞在同一个数值上。因此读到的 `best = 0` 有两种解释：要么没有任何命令耗时超过零毫秒，要么还没有命令跑过；代码没有额外字段区分这两者，需要配合 `commands_total` 判断。

## 怎么实现的

### 命令总数在四条命令族的公共出口自增

`command.rs` 里不是一个大分发函数，而是四个命令族结构：`ChannelCommandBase`、`ChannelCommandSearch`、`ChannelCommandIngest`、`ChannelCommandControl`，各自处理一类命令。统计采集 `ChannelStatistics::gather` 在控制族的 `STATS` 分支里被调用，参数是执行器持有的两个池。命令总数的自增强调在消息层：每条消息处理完后 `*COMMANDS_TOTAL.write().unwrap() += 1;`，与它落在哪个命令族无关——这就是为什么该计数不能按族拆分。

四个命令族的划分对统计的含义是：`STATS` 属于控制族，于是「统计」这条命令本身也会增加命令总数，并因为它耗时通常大于零而可能改变 best。也就是说查询统计会轻微扰动被查询的统计。

### 连接数靠 RAII 守卫在退出时递减

`handle.rs` 的 `client` 先给流配置参数、写一行连接横幅；写失败就直接返回，此时还没有自增。写成功后 `*CLIENTS_CONNECTED.write().unwrap() += 1`，紧接着构造一个 `AutoDecrement(&CLIENTS_CONNECTED)` 绑定到 `_slot_guard`。

`AutoDecrement` 是只有一条引用字段的结构，`Drop` 里做 `-= 1`。注释写明它「即使代码 panic 也会工作，只要 `panic = "unwind"`」——这句话是这条设计的边界：若构建成 `panic = "abort"`，栈不会展开，守卫的 `Drop` 不运行，计数就永久偏高。把「计数正确」与「编译器 panic 策略」绑在一起，是这个实现最容易被忽略的前提。

<figure class="wiki-viz" data-viz="sonic-f18-statistics-latency" data-kind="state-diff" data-title="一次命令结束后的三段：日志、worst 比较、best 比较与总数自增"></figure>

### 采集把启动时刻换算成 uptime

`gather` 做的第一件事是 `START_TIME.elapsed().as_secs()`：`START_TIME` 是 `LazyLock<Instant>`，第一次被解引用时才取 `Instant::now()`。若第一次读取发生在启动后很久，uptime 就会偏小。`ensure_states` 存在的意义正是把这次初始化提前：它在启动流程里被调用，用 `let _ = START_TIME.deref();` 强制初始化，返回值被丢弃。

三个池内计数不是全局量，而是每次采集时现问：`kv_pool.count()` 返回一个数，`fst_pool.count()` 返回一个二元组，分别落到 `fst_open_count` 与 `fst_consolidate_count`。于是同一份快照里存在两种新鲜度——四个全局计数是「最近一次写入值」，池内计数是「采集这一刻的值」。

## 一次操作里数据怎么变

设某个客户端连上：横幅写成功后连接数从 0 变 1，守卫就位。它发一条耗时 3 毫秒的 `QUERY`：处理完先算 `command_took`，因为 3 毫秒小于 `COMMAND_ELAPSED_MILLIS_SLOW_WARN`（50 毫秒），走 `trace` 日志分支而不是 `warn`；随后取 worst 写锁比较，`3 > 0` 成立于是 worst 变 3；取 best 写锁，`3 > 0` 且 `best == 0` 成立于是 best 变 3；最后总数 `+= 1`。

再发一条耗时 0 毫秒的 `PING`：日志走 `trace`，worst 比较 `0 > 3` 不成立保持 3，best 比较因 `0 > 0` 为假而跳过，总数 `+= 1` 变成 2。此时 best 仍是 3——统计里「最快的命令耗时 3 毫秒」与「有一条 0 毫秒命令」并不矛盾，前者是刻意排除后的结果。

客户端断开：栈展开或正常返回时守卫 `Drop` 执行，连接数减回 0。此时调用 `STATS` 采集：`uptime` 是启动至今的秒数，连接数 0，命令数 2，best 3，worst 3，再加两个池计数。若进程以 `abort` 方式崩溃，连接数不会被减回，重启前的残留值随进程消失，但同一进程内的后续采集会一直偏高。

再看一个更容易被忽略的顺序：这条 `STATS` 命令在返回统计之后才自增命令总数，因为自增发生在消息处理的末尾。于是调用方拿到的 `commands_total` 不包含它自己这一次；紧接着再发一条 `STATS`，看到的数字会比上一次多一。无论解释成「统计有延迟」还是「统计不精确」，两种说法都不对——这是自增位置的直接后果，且顺序稳定可复现。

若多条连接并发处理，四个计数都各自加锁，因此快照里的数字来自不同瞬间：连接数可能已经反映新连接的建立，而命令数还没包含那条连接刚发来的命令。`gather` 没有做统一的时间点快照，它只是依次读四个槽位再加两个池计数。

还有一条口径差别：命令的耗时取自消息处理开始到结果写回之后的这一段，因此它包含序列化与网络写入，不只是执行器内部的计算时间。把 best 当作「搜索内核的最快耗时」会低估真实开销，因为它少算了这一段之外的排队等待。

## 关键取舍

- **用 RwLock 而不是原子计数。** 每次更新要同时比较并可能写两个极值槽位，写锁让这类多步更新在一个临界区内完成，避免升级锁与锁序问题。代价是读统计也要排队；对 `STATS` 这种低频命令可以接受，对每连接计数则意味着一次额外的锁获取。
- **best 跳过零毫秒。** 零耗时命令多来自不做工作的分支，计入会让「最快」失去意义。代价是 best 不再是「所有命令的最小值」，与 worst 的统计口径不对称，读到数字时不能按对称理解。
- **uptime 靠 `LazyLock` 加一次预热。** 用惰性初始化省掉一个启动参数，再用 `ensure_states` 把「第一次解引用」提前到启动流程。代价是这份正确性依赖调用顺序：若没有预热，第一次采集的时间点决定 uptime 的零点。
- **池内计数现场采集。** KV 与 FST 的打开数不作为全局计数器维护，采集时现问池。避免了两套计数需要同步；代价是快照内部存在两种新鲜度。

## 边界与常见误解

- **`panic = "abort"` 会让连接计数永久偏高。** `AutoDecrement` 依赖栈展开触发 `Drop`，注释已写明这一点；把计数当真值用于容量判断时，这个前提必须核对。
- **best 与 worst 的口径不对称。** best 排除零毫秒命令，worst 不排除；因此「best 与 worst 相同」不代表所有命令耗时相同，而「best 为 0」只意味着还没有任何耗时大于零的命令被记录。
- **`commands_total` 与成功无关。** 它在命令处理末尾自增，无论命令最终返回错误还是正常结果；把它当作成功次数会高估成功率。
- **uptime 未经预热就读取会偏小。** `START_TIME` 是惰性初始化，若第一次读取发生在运行很久之后，`elapsed()` 从那一刻起算。源码为此提供了 `ensure_states`，但没有任何机制保证它一定在采集之前被调用。
- **快照不是同时刻切片。** `gather` 依次读四个锁与两个池计数，没有统一时间点；并发下可能出现「连接数已增、命令数未增」的组合。把它当作一致性快照会得出错误的相关性结论。
- **每条命令都会更新极值，包括失败的命令。** 耗时比较与 `COMMANDS_TOTAL` 自增都在返回结果之前统一执行，与命令是否成功无关；因此 best/worst 反映的是「处理耗时」而不是「成功请求耗时」，用它评估检索质量会混入报错路径的样本。

## 源码落点

- [四个全局量与快照结构](/D:/opensource-repos/search/sonic/server/src/channel/statistics.rs#L14-L53)：`START_TIME`、四个 `RwLock`、`ChannelStatistics` 八字段与 `gather` 的拼装。
- [命令耗时与极值更新](/D:/opensource-repos/search/sonic/server/src/channel/message.rs#L127-L176)：慢命令阈值、worst 比较、best 的零值排除与总数自增。
- [连接计数的 RAII 守卫](/D:/opensource-repos/search/sonic/server/src/channel/handle.rs#L75-L99)：横幅写失败提前返回、自增、`AutoDecrement` 的 `Drop` 与 panic 注释。
- [采集入口](/D:/opensource-repos/search/sonic/server/src/channel/command.rs#L1222-L1222)：`ChannelStatistics::gather(&ctx.executor.kv_pool, &ctx.executor.fst_pool)`。

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：`server/src/channel/statistics.rs` 与 `message.rs`，本页符号出处。
- [Rust 的 LazyLock 文档](https://doc.rust-lang.org/std/sync/struct.LazyLock.html)：惰性初始化的语义；本页只用它解释 `START_TIME` 与 `ensure_states` 的关系，不引用未验证的性能结论。

## 与主核 / AI 的关系

把服务统计当作容量或健康判断依据时，需要知道每个数字的口径：连接数是「当前持有并已写过横幅的会话」，命令数是「已处理完命令」而不是成功数，best 只覆盖耗时大于零的命令，uptime 依赖一次预热调用。对依赖检索服务指标做决策的模型流程而言，这些口径差异会直接影响阈值判断；把四个数字当成同一种计量会得出错误结论。

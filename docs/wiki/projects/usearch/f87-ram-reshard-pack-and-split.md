---
project: usearch
feature: ram-reshard-pack-and-split
title: "RAM 索引重分片：一份计划两种形状——打包按容量重排、拆分按 shard 对齐切分"
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/ram_reshard.hpp
    symbols: [plan_reshard, reshard, ram_reshard_plan, run, finish, running, phase, ordinal, completed, total, next_round, reserve, moved, open_, open_pack_, open_split_, splits_, pending_sources_, moves_of_, move_in_, run_split_, drain_split_]
---

# RAM 索引重分片：一份计划两种形状——打包按容量重排、拆分按 shard 对齐切分

## 先讲个场景

一批 RAM 索引需要换布局：可能是把几份小索引收拢成一份，也可能是把一份大索引摊到多份。两种动作的入口同一个——`plan_reshard(sources, targets, executor, config)`，但内部走两条完全不同的路：**目标是 1 个就打包（pack）**，**目标多于 1 个就拆分（split）**。

分叉的判据只有一行：`targets.size() > 1`。这一行决定了后面所有细节：谁来当"第一个源"、容量参数怎么用、空 shard 怎么搬、成功提交时谁接管文件或索引。

两条路的共同前提是「索引被关」。关闭不是加锁：插入会直接拿到 `contended_k`，而搜索与键查找仍要能跑——注释说它们「在搬运行的窗口周围重试一次」。这套读放行、写拒绝的组合，是整份计划能在运行期改动布局而不破坏查询的前提。

关闭还有第二个作用：它让「数到的行数」成为可信的搬迁配额。打开着的索引随时可能被插入新行，计数与随后的搬运会错位；关掉之后，`moved_entries_` 就是真的会搬走的行数。

## 一句话职责

`ram_reshard_plan` 持有一份重分片计划的全部状态：源列表、目标列表、每个目标 shard 的轮次计划 `shard_plans_`、游标 `cursors_`、已关闭目标计数、配置与两个统计量（`source_shards_`、`moved_entries_`）。`run` 先搬源再跑轮次，`finish` 跑完并重新打开所有被它关闭的索引，析构在未完成时负责恢复。`plan_reshard` 是只建计划的入口，`reshard` 是"建了就跑完"的一次性包装。

## 机制是什么

### 打包：一个目标，容量可覆盖

`open_pack_` 先确认目标有 shard（`shards_count()` 为 0 报 `uninitialized_k`），然后算两件事：是否重排（`repacking = config.shard_capacity != 0`）、用哪个容量（`repacking && config.shard_capacity < target.shard_capacity()` 时取调用方的值，否则沿用目标的）。

接着它**先关目标、再关其余源**，每个各自走 `close_gated_()`。关的意义在注释里写得很直白：目标被关时不能再插入，于是「此刻数到的行数就是会搬走的行数」。

搬运行数不是简单地把所有源加起来：先累加 `packed` 列表里每个索引的 `size()`，再对目标自己的 shard 做一次扣减——`for (shard = 0; shard != resident_shards_; ++shard) if (moves_[shard].into == shard) moved_entries -= target.shard(shard).size()`。也就是说，目标自己那些「原地不动」的 shard 不计数。

排序策略也由 `repacking` 决定：真时用 `rank_first_fit`，假时用 `rank_fewest_entries`。前者是「重排后按容量重新落位」，后者是「尽量往行数最少的 shard 塞」。两个枚举名对应的正是两种意图：重排要紧凑、搬入要均衡。

<figure class="wiki-viz" data-viz="usearch-f87-ram-reshard-shapes" data-kind="flow-chart" data-title="一个入口两条路：目标数决定打包还是拆分"></figure>

### 拆分：第一个源被切开，其余源先被收拢

`open_split_` 的骨架是：取 `sources.front()` 作为**被切开的那个**，`sources.subspan(1)` 是其余要收拢进来的源，目标数就是份数。

它先做两项前置检查：`lists_share(sources, targets)` 命中报 `config_mismatch_k`（同一个索引不能既当源又当目标），`source.shards_` 为空报 `uninitialized_k`。然后**先关第一个源**，记下 `splitting_ = &source`，再检查 `source.shards_.size() != shards_before`——如果在这段窗口里别人开出了新一代 shard，直接报 `contended_k`，因为那些 shard 里会有任何切分都不会搬的行。

其余源逐个关闭后，用 `source.plan_moves_(..., source.shard_capacity(), rank_fewest_entries, moves_)` 把它们收拢到第一个源里。注意这里传的是**第一个源的容量**，不是配置里的容量——拆分的落位基准来自被切开的那个索引。

随后对每个目标做三件事：shard 数必须与第一个源相同（不同报 `config_mismatch_k`）；关闭（`closed_targets_` 加一）；**必须为空**（`into->size()` 非零报 `config_mismatch_k`）。空这一条只在关闭后才可信，注释写的是「关闭后目标无法再接收行，因此它的空态在计划存续期间保持」。

最后逐 shard 建切分计划：把每个目标同一 shard 号的 `index` 收集成 `into_shards`，以 `{config.refine, 0, config.seed + shard}` 与按 shard 累加出的 `rows[shard]` 调 `from->plan_reshard(...)`。种子按 shard 号偏移（`config.seed + shard`），让每个 shard 的随机化互不相同。

## 数据结构长什么样

### 计划里的两组计数不对称

| 字段 | 打包时的含义 | 拆分时的含义 |
|---|---|---|
| `sources_` | 除目标外的源（重排时目标自己排在最前） | `subspan(1)` 之后的收拢源 |
| `targets_` | 恰好 1 个 | 多个，且 shard 数须与首源一致 |
| `resident_shards_` | 目标自有且原地不动的 shard 数 | 不参与 |
| `closed_targets_` | 不参与 | 依次关闭的计数 |
| `splitting_` | 空 | 指向被切开的首源 |
| `shard_plans_` | 每 shard 一份 refine 计划 | 每 shard 一份**切分**计划 |

`moved_sources_` 与 `resident_shards_` 组成 `pending_sources_()` 的判据：`moved_sources_ != lead + sources_.size()`，其中 `lead = resident_shards_ ? 1 : 0`。这条式子的意思是「重排时目标自己的 shard 先搬，搬完才算一个源搬完」。

`ram_reshard_plan` 只允许移动构造（`ram_reshard_plan(ram_reshard_plan&&)` 被实现，拷贝构造与两个赋值运算符都被 `delete`）。移动构造用 `std::exchange` 把 `closed_targets_` 与 `splitting_` 归零/置空，于是**移出后的对象不再持有任何需恢复的索引**——析构不会重复打开。

### 五类状态码对应五种前置条件

模块注释把 `plan_reshard` 可能返回的状态列成五条，每条对应一种前置条件被破坏：

| 状态码 | 触发条件 |
|---|---|
| `invalid_argument_k` | 源或目标为空，或某个列表里有空指针 / 重复指针 |
| `uninitialized_k` | 目标没有 shard，或执行器没有线程 |
| `config_mismatch_k` | 度量或几何不同；拆分里源出现在目标列表；拆分目标有成行的数据或 shard 数与原源不一致 |
| `unsupported_k` | 某个源 shard 超出容量，必须先切一刀 |
| `contended_k` | 目标或源上有调用、批次、计划或加载正在飞行 |

这张表是理解 `open_` 里检查顺序的钥匙：前两条是纯参数问题，第三条是语义冲突，第四条是能力限制，第五条是并发冲突。`open_` 先查空列表与 `listed_refusal`（覆盖前两条与前一部分第三条），再查 `executor.size()`，再逐个比对 `kernel()` 与 `geometry()`，最后才按目标数分派到 `open_pack_` / `open_split_`。

一条容易忽略的细节：几何比对用的是 `targets.front()` 的 `kernel()` 与 `geometry()`，也就是**以第一个目标为基准**去比所有源与所有目标。若两个目标之间就不一致，报错也会落在这一处，而不是等到切分时才暴露。

### 访问器分两类：看状态与推进状态

`phase()`、`ordinal()`、`completed()`、`total()`、`running()` 都是 `const noexcept` 的只读视图，且都按 `splits_()` 分两支：打包直接转发给 `rounds_`，拆分则在 `shard_plans_` 上折叠。`phase()` 的规则是「有未搬完的源就是 `copy_k`，否则取第一个仍在搬或在轮次中的 shard 计划」。

`next_round()` 与 `reserve()` 是唯一两个推进/分配的写接口。`next_round` 在拆分时先检查所有 shard 计划都不在搬或轮次中，全通过才逐个 `next_round()` 并把 `cursors_` 清零——这条「全或无」的检查避免了「部分 shard 进下一轮、部分还停在上一轮」的不一致。

## 怎么实现的

### run 把「搬源」与「跑轮次」串成一步

`run` 按 `splits_()` 分两支。拆分支：先检查 `splitting_` 非空（否则 `uninitialized_k`），再检查 `executor.size() == traversals.size()`，再用 `move_in_(*splitting_, executor)` 把剩余的源搬进首源，最后 `run_split_`。

打分支：`rounds_.owner_` 必须存在，同样检查 traversals 数量，然后 `move_in_(*target, executor)` 与 `rounds_.run(...)`。

`move_in_` 是整个计划里最讲究顺序的一段。它先 `executor.claim()` 拿执行器所有权（失败即返回），算出 `shards` 与 `lead`；若正在重排且还没搬过任何源（`moved_sources_ == 0`），先把目标自己的 shard 用 `to_span(moves_).first(resident_shards_)` 搬一遍，把 `moved_sources_` 置 1——**先腾出位置**，让后面别的源有地方落。

之后循环逐个搬源：每搬完一个立刻 `pending.front()->shards_.reopen()`，注释说明「源一旦被搬空，马上可以重新接受插入」。这解释了模块注释里那句「空出来的 shard 留在位号上作为空闲槽」。

<figure class="wiki-viz" data-viz="usearch-f87-ram-reshard-window" data-kind="sequence-diagram" data-title="拆分时的窗口与提交括号：搬运行的屏障落在源的窗口与目标的提交括号内"></figure>

### 拆分排空把屏障放在两个括号里面

`drain_split_` 的注释是全文件信息密度最高的一句：「搬运行的屏障落在源的窗口与每个目标的提交括号内，于是搜索能看到每个目标 shard 的全部行与键、或者一行都看不到；发布部件的那个屏障在那个窗口内把源清空」。

落到代码上是：只要 `shard_plans_[0].moving()` 为真，就拿 `unique_lock_t {source.gate_, std::try_to_lock}`——拿不到直接报 `contended_k`，不阻塞；拿到后 `source.shards_.begin_window()` 并对每个目标 `begin_commit()`。两个括号在同一窗口内开启，让「源变空」与「目标变满」对读者同时可见。

`finish` 在拆分支里多一层判断：只有 `!pending_sources_()`（源都搬完）才真去 `reserve` + `drain_split_`，否则直接跳过排空、只报告当前 `running()` 与 `count_target_shards_()`。注释写明「源没搬完的计划不跑任何轮次」。

## 一次操作里数据怎么变

设两份 RAM 索引 A（3 个 shard，共 9000 行）与 B（2 个 shard，共 3000 行），目标是一份三 shard 的空索引 T，且没设 `shard_capacity`。

`plan_reshard({A, B}, {T}, executor)`：`targets.size() == 1`，走 `open_pack_`。`repacking` 为假（没有容量），`capacity` 取 `T.shard_capacity()`。`T` 被 `close_gated_()` 关闭，`A`、`B` 依次关闭并放进 `sources_`。`packed` 列表是 `[A, B]`（因为 `resident_shards_` 为 0，没有把 T 放进去）。行数累加 12000，`rank_fewest_entries` 把 A 与 B 的 shard 尽力均衡地塞进 T 的三个 shard，`moves_` 得到五条记录。`source_shards_ = 5`、`moved_entries_ = 12000`。

`run`：`move_in_(*T, executor)` 逐源搬——先搬 A 的 3 个 shard，再搬 B 的 2 个，每搬完一个源就 `reopen()` 它。然后 `rounds_.run(...)` 开始跨 shard 的图修正轮次。`finish` 关掉轮次并重新打开所有被关的索引。

现在把同一组输入改成「重排」：`config.shard_capacity` 设成比 `T.shard_capacity()` 更小的值。`repacking` 变真，`capacity` 取配置值，`rank_first_fit` 替代 `rank_fewest_entries`；`sources_` 不再包含 T 自己（`source == &target` 那一步 `continue` 掉），而 `resident_shards_` 被设成 `T.shards_count()`。于是 `packed` 列表变成 `[T, A, B]`——**目标自己排在最前**，因为重排要先腾空目标再重落。行数扣减也随之生效：T 那些「原地不动」的 shard 不计入 `moved_entries_`。

再看拆分：目标是两份空索引 T1、T2，每份三个 shard；源只有 A（三个 shard，9000 行）。`open_split_`：`lists_share` 通过，`A` 被关、`splitting_ = &A`，`witness` 检查通过；`gathered` 为空，`plan_moves_` 无操作；对 T1、T2 逐个检查 shard 数都是 3（与 A 相同）、关闭、`size()` 为 0，`closed_targets_ = 2`。逐 shard 建计划：shard 0 的计划把 A 的 shard 0 切进 T1.shard0 与 T2.shard0，种子 `seed + 0`；shard 1 用 `seed + 1`，依此类推。

`run` 走 `run_split_`：先 `move_in_(*A, executor)`（此时 `pending_sources_()` 因 `gathered` 为空而立即为假，无实际操作），再 `reserve(traversals)` 让每个 shard 计划按目标几何预留，最后 `drain_split_` 逐 shard 跑切分；进入搬运行时拿 `A` 的门锁并开窗口、对 T1/T2 开提交括号。

若把 T1 也塞进源列表（`sources = {A, T1}`，`targets = {T1, T2}`），`lists_share` 命中，报 `config_mismatch_k`——同一个索引不能既被切进去又被切出来。若把 A 的 shard 数换成 2 而目标仍要三 shard，报错位置会移到 `source.shards_` 与目标 shard 数的比对处，仍报 `config_mismatch_k`。

最后看一个被拒绝的组合：把 T1 作为目标但它的 shard 数是 2，而 A 是 3——`open_split_` 的 `into->shards_.size() != shards` 直接报 `config_mismatch_k`，计划不会建立。

再看进度视图的读取顺序。一次拆分的 `run` 里，`phase()` 在 `pending_sources_()` 为真时返回 `copy_k`，之后才交给 `shard_plans_` 里第一个仍在搬或轮次的计划；`ordinal()` 优先返回「正在轮次中」的那个计划的序号，都不在轮次中时返回 0。于是调用方按 `(phase, ordinal, completed, total)` 四元组轮询，就能区分「还在搬源」「某个 shard 正在第几轮」「整轮结束」这三种状态——这正是注释里「零次在搬运阶段、每个目标 shard 的轮次结束后」那段话的落地方式。

最后看 `finish` 的两种收尾：源全部搬完时它 `reserve` + `drain_split_` 把轮次跑完；源没搬完时它跳过排空，直接报告 `running()` 的当前折叠值与目标 shard 数。同一次调用在两种输入下返回的 `reshard_report_t` 形状相同，但后者显然不是最终结果——这一点只能从 `pending_sources_()` 那条分支判断，报告字段本身不携带「是否完整」的标记。

## 关键取舍

- **一个入口两条路，靠目标数分叉。** 调用方不必区分「合并」与「拆分」；代价是两套语义（容量来源、`resident_shards_`、`splitting_`）都塞进同一份计划，状态字段里有一半在任一支下无意义。
- **关索引而不是加写锁。** 关闭让「数到的行数就是会搬的行数」；代价是关闭期间对这些索引的插入一律回报 `contended_k`，而搜索与键查找仍要能跑（注释说它们会「在搬运行的窗口周围重试一次」）。
- **先搬目标自有 shard 再搬别的源。** 为后来源腾出位置；代价是 `moved_sources_` 与 `lead` 的组合判断，多一层容易读错的偏移。
- **拆分时容量取自首源。** 让落位基准与被切开的索引一致；代价是 `config.shard_capacity` 在拆分路径上不生效。
- **析构总是恢复。** 未完成的计划在离开作用域时重新打开所有索引；代价是失败路径上的恢复行为与成功路径共用 `release_()`，需要靠 `closed_targets_` 与移动构造的 `exchange` 才能区分。

## 边界与常见误解

- **`plan_reshard` 只是建计划，不搬任何行。** 真正的搬运发生在 `run` 或 `reshard`；把建计划成功当成「布局已改」会误判。
- **同一索引不能既在源又在目标。** `lists_share` 命中直接报 `config_mismatch_k`；这条在打包路径由 `source == &target` 的跳过分支处理，在拆分路径由前置检查处理，两条路的行为不同。
- **拆分要求目标 shard 数与首源一致且为空。** 两个条件任一不满足都报 `config_mismatch_k`；空态只有在关闭之后才可信。
- **`pending_sources_()` 在重排时把目标自身算作一个额外源。** `lead` 的取值让「目标自有 shard 已搬」成为一个独立的进度位。
- **`next_round()` 是「全或无」的。** 任一 shard 计划仍在搬或轮次中就不推进；把返回值当无操作处理、强行多次调用同一 shard 会与游标清零冲突。
- **进度视图在两条路上含义不同。** `completed()`/`total()` 在打包时取自单个 `rounds_`，在拆分时取自 `lead_phase_units(shard_plans_)`；比较两次调用之间的差值得到的速率也因此在两条路上不可直接对比。
- **`reshard` 一次性跑完的代表有额外状态。** 除了 `plan_reshard` 的五条，它还可能在搬运行时碰到「行落在计划之外」报 `config_mismatch_k`、在队列容量回绕时报 `overflow_k`；把两个入口的状态码集合当成同一份会漏掉这两条。

## 源码落点

- [入口与一次性包装](/D:/opensource-repos/vector/usearch/include/usearch/dense/ram_reshard.hpp#L56-L81)：`plan_reshard` 与 `reshard` 的签名、五类状态码注释。
- [计划结构与移动语义](/D:/opensource-repos/vector/usearch/include/usearch/dense/ram_reshard.hpp#L90-L149)：字段清单、移动构造里的两处 `std::exchange`、禁掉的拷贝与赋值、`run` 的分叉。
- [finish 与只读视图](/D:/opensource-repos/vector/usearch/include/usearch/dense/ram_reshard.hpp#L151-L264)：拆分支的 `pending_sources_` 门槛、`running`/`phase`/`ordinal`/`completed`/`total` 的折叠方式、`next_round` 的全或无、`moved` 的 `lead` 计算。
- [打包路径](/D:/opensource-repos/vector/usearch/include/usearch/dense/ram_reshard.hpp#L285-L357)：`open_` 的三道通用检查、`repacking` 与容量取小、原地 shard 的行数扣减、两种 `rank` 策略。
- [拆分路径](/D:/opensource-repos/vector/usearch/include/usearch/dense/ram_reshard.hpp#L359-L423)：`lists_share`、shard 代次检查、逐个目标的「shard 数相等 + 关闭 + 为空」、按 `seed + shard` 建切分计划。
- [搬源与排空](/D:/opensource-repos/vector/usearch/include/usearch/dense/ram_reshard.hpp#L425-L509)：`pending_sources_` 与 `moves_of_` 的切片算法、`move_in_` 里「先搬目标自有 shard」、`drain_split_` 的窗口与提交括号。

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`include/usearch/dense/ram_reshard.hpp`，本页所有符号的出处。
- [USearch 的 NVMe 重分片同族实现](https://github.com/unum-cloud/usearch/blob/main/include/usearch/dense/nvme_reshard.hpp)：本页只用来对照「RAM 版靠关闭索引保证行数、NVMe 版靠重缝邻边」这一差别，不引用其内部步骤。

## 与主核 / AI 的关系

重分片是「布局迁移」这一动作在两份不同基础设施上的实现：RAM 版靠关索引把并发写入挡在门外，NVMe 版靠重缝断边把图结构恢复。两者的共同点是**都不把「已完成」当成一个返回值得出**——这里落在 `phase()`/`completed()`/`total()` 这类可轮询的进度视图上，能否算完成要看源是否全部搬空、每个 shard 的轮次是否收尾。把 `run` 返回成功当成布局已稳定，会在分片切分尚未提交的窗口里读到半成品。

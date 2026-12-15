---
project: usearch
feature: reshard-shard-pack-split
title: reshard 重分片：多源打包与单源拆分
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/basic/ram_index.hpp
    symbols: [reshard_plan_t, plan_reshard, reshard, copy_, publish_copied_, partition_, scatter_, publish_parts_, enlist_, expand_, part_capacity_, split_nodes_, copied_into_, bind_target_, settle_target_, release_, moving, rounding, phase, ordinal, health, finish, plan_split_, drain_plan_]
  - path: include/usearch/dense/ram_reshard.hpp
    symbols: [ram_reshard_plan, plan_reshard, reshard, open_pack_, open_split_, move_in_, run_split_, drain_split_, splits_, pending_sources_, release_sources_, resident_shards_, moved_entries_, source_shards_]
  - path: include/usearch/dense/ram_indexes.hpp
    symbols: [plan_moves_, move_in_, begin_commit, end_commit, read_committed, read_retrying_once]
  - path: include/usearch/utilities/ram_shards.hpp
    symbols: [shard_move_t, placement_match_t, rank_first_fit, rank_fewest_entries, pack, begin_window, end_window, open_shard_generation_past_seal_]
  - path: include/usearch/dense/types.hpp
    symbols: [reshard_config_t, reshard_report_t, shard_capacity, seed, source_shards, target_shards, moved_entries, cut_edges]
  - path: c/usearch/dense_index.h
    symbols: [usearch_dense_reshard, usearch_dense_reshard_t]
---

# reshard 重分片：多源打包与单源拆分

## 先讲个场景

一批索引跑了一段时间，你发现分片布局已经不合适了。要么分片太碎——十几个小片每片只有几百行，查询要跨十几个 shard 归并；要么分片太满——一个大片撑到了容量上限，新数据无处可放；要么你扩了机器，想把一片切成四片铺到四个节点上。你不想重新建索引、重新灌数据、重新算距离——数据都在，邻居边也在，你要的只是"把行换个地方放"，并且关键词要跟着行一起走，图里的边要重新接到新的 ID 上。

这就是 `reshard` 干的事。它有两条路线：多个源并进一个目标叫打包（pack），一个源切成多个目标叫拆分（split）。两条路线共用同一套阶段骨架——先把行搬过去（`copy_` / `move_in_`），搬完再对每个目标跑一轮 `refine` 把邻居重接（`rounds_`）。打包时按分片行数从大到小填目标片，拆分时按图局部性把节点长成一片一片，边在片内的重新编号、跨片的直接丢弃，再靠 refine 把跨片连接补回来。整个过程目标保持关闭、源在搬出前保持独占，插入在这些窗口里收到 `contended_k`；查询却能一路跑完，靠的是提交括号（`begin_commit` / `end_commit`）与 destructive window（`begin_window` / `end_window`）这两套读者一致性机制。这一页按"两条路线 → 阶段骨架 → 搬迁与接线 → 读者一致性 → 报告"的顺序讲清楚。

## 一句话职责

`reshard(sources, targets, config, ...)` 把多个源索引打包进一个目标、或把一个源拆进多个目标：规划期算好每个源分片落到哪个目标分片（`shard_move_t`），搬迁阶段用 `copy_` / `scatter_` 逐行搬运并重定位边、键列同步跟随、水印一次发布整批，随后对每个目标跑一轮 `refine` 把跨片断掉的邻居重接，全程目标关闭、源独占、读者靠提交括号与重试窗口看到整批或什么都没有。

## 机制是什么

### 两条路线，一套阶段

打包是"N 个源 → 1 个目标"，拆分是"1 个源 → N 个目标"。看起来是相反的操作，底层却共用同一套阶段：搬运行（`copy_k`）→（拆分才有）分区（`partition_k`）→（拆分才有）散播（`scatter_k`）→ 每个目标一轮 refine。`reshard_plan_t::run` 照当前 `moves_` 阶段分派到 `copy_` / `partition_` / `scatter_`，搬完后 `rounds_.run` 接手精修；`advance()` 是唯一屏障，等齐一个阶段的所有任务再推进。这套复用不是巧合——两条路线的差别只在"行怎么分配"，"行搬过去之后怎么把邻居接回来"完全一样，而后者正是 `refine_plan_t` 的七阶段。

### 打包：按行数从大到小填

`shard_set::pack` 接收所有源的分片列表，做一次装箱。它先挑出还没放的、行数最多的源分片，再在所有"有空位"的目标片里按 `rank` 打分选最佳落点。打分函数有两种：`rank_first_fit` 优先同放置域的目标片、同分再取最早的，效果是"一个片填满才填下一个"；`rank_fewest_entries` 按当前行数排序、同分再取同放置域，效果是把行铺开。重分片（设了 `shard_capacity`）用前者，让片数尽量少；保留目标原有片数的打包用后者，让负载尽量均。装不进任何目标片且源是自己的驻留片时留在原地，否则开一个新的 shard generation。这里的关键是不变性：每个 `shard_move_t` 只记 `from` 与 `into` 两个编号，一行只落一个片，不会在两个片里同时存在。

### 拆分：按图局部性长成一片一片

拆分走的是另一套逻辑。`partition_()` 给每个目标预置一个由种子抽出的根节点（`seeded_bijection(part, split_nodes, seed_)`），然后每个片轮流从自己最早的未展开成员出发，沿源图的边广度扩张，把还没分配的邻居收进自己片里，直到片满（`part_capacity_()` = 源行数除以目标数、向上取整）。还没被任何片收走的行，被依次塞进当前最小的片、再局部扩张一轮。结果是每个片内部边密集、片间边稀少——这正是图局部性。`scatter_()` 随后把每行的值、键、邻居表搬进目标片，邻居编号通过 `part_slots_` 重定位到目标片内的槽位（片内边保留），跨片的边直接丢掉。丢掉的边由随后的 refine 重新补：refine 会重选邻居、做 reach 游走、使用 keep_reach 保连通。注释明确说这种按图生长的拆分"counts none"的 `cut_edges`——不像 NVMe 按 ID 范围切那样会硬切断边，它把重连的活留给 refine。

### 为什么用 `part_slots_` 一张表同时管三件事

`part_slots_` 是每个源行的槽位号，编码为 `part * part_capacity + 该片内序号`。它一表三用：告诉 `scatter_` 这行该进哪个目标片的哪个位置；告诉重定位逻辑某个邻居是否还在同一片（`part_slots_[target] / capacity == part`）；给出片内新编号（`part_slots_[target] % capacity`）。这种编码省掉了一张独立的"行→片"表和一张"行→片内号"表，代价是容量必须向上取整、槽位里会有空洞——`part_members_` 按容量连续排布，末片没填满的部分就是浪费的空间，换来的是定长索引 O(1) 定位。

### 读者的两套一致性机制

重分片同时动多个片、多张表的水印，读者却不能看到半批数据。系统用两套正交机制。`commit_sequence_` 管"跨片提交"：`begin_commit` 把低半字加一，`end_commit` 把高半字加回来（等价于低半字减一、高半字进位），读者 `read_committed` 在序列字低半为零的瞬间读取所有片水印，读完再比一次序列字，变了就重读。另一套 `epoch_` 管"破坏性窗口"：原地重打包要先把旧行清掉、再发布新行，读者 `read_retrying_once` 在偶数 epoch 下读，若期间有 `begin_window` 把 epoch 变奇，就重读一次，两次都被窗口盖过才返回 `contended_k`。两套机制分工明确：commit 保证"每个片看到整批"，window 保证"原地重排时看到旧或新，不会少一行或多一行"。

### 失败为什么可以原地放弃

`reshard_plan_t` 在规划期就把所有可失败的事情做完：覆盖记录列、预留键表、resize 分槽表、给每个邻居表预留到连通度上限、开好所有目标的新 shard generation。一旦进入 `run`，搬运用缓冲区互换（`std::move` 值、键、邻居表），不分配内存，也就不会失败。`finish()` 只在搬完且所有 refine 轮次跑完后才返回成功，中途停止或未搬完返回 `cancelled_k`。plan 的析构 `release_()` 会把所有目标片、源重新 `reopen_()`——一个半途被丢弃的计划不会把索引永久关掉。这就是"只搬不改源、失败可原地放弃"的纪律：源在搬出前保持在位，plan 死了它就恢复可插入。

<figure class="wiki-viz" data-viz="usearch-reshard-pack-split-flow" data-kind="flow-chart" data-title="打包与拆分两条重分片路线的阶段流程"></figure>

## 数据结构长什么样

### `reshard_config_t` 三个旋钮

`reshard_config_t` 只有三个字段：`refine` 是每轮 refine 的配置（缓存字节、游走广度），`shard_capacity` 是单个目标片最多多少行（零或超过 32 位 ID 空间时取 2^32-2），`seed`  picks 拆分时每个片生长的根节点。种子是关键的可复现旋钮：同样的种子对同样的图会得到同样的分片——"equal seeds split equal graphs alike"。打包时 `shard_capacity` 非零会触发"重打包"，目标自己的分片也会被重新装进新片（若目标是源之一），行不会在两个片里各存一份。

### `reshard_plan_t` 的双重身份

`reshard_plan_t` 内嵌一个 `refine_plan_t rounds_`，再外加一组搬运用字段。`rounds_` 负责搬完之后的接线轮次；`sources_` / `targets_` 是规划期复制的源目标列表；`source_holds_` / `target_holds_` 是每源一个独占锁、每目标一个共享锁（关掉目标的发放器）；`part_slots_` / `part_members_` / `part_extents_` 是拆分的分片表；`seed_` / `moves_` / `refined_targets_` / `targets_tally_` 是阶段与账本。`moves_` 是 `phase_t` 里的搬运阶段：`copy_k`、`partition_k`、`scatter_k`、`done_k`；`moving()` 为真表示还在搬运，`rounding()` 为真表示进入 refine 轮次。调用方的进度接口 `phase()` / `ordinal()` / `completed()` / `total()` 把搬运与轮次统一成一个可显示的时间线——搬运阶段 `ordinal()` 返回零。

### 单片版与多片版

源码有两层 reshard。`basic/ram_index.hpp` 里的 `reshard_plan_t` 操作单个 `ram_index`：打包就是"把别的索引的节点搬进我"，拆分就是"把我的节点按图局部切成几份搬到别的索引"。`dense/ram_reshard.hpp` 里的 `ram_reshard_plan` 操作 `ram_indexes`（多片索引）：打包是"把多个源索引的每一片装进目标索引的片里"，拆分是"先把其他源并进第一个源，再把第一个源的每一片按图切成每个目标对应的一片"。多片版实际上是把单片版组合起来：拆分的每一步调用 `from->plan_reshard(单片, 多个目标的同名片, {config.refine, 0, config.seed + shard}, rows[shard])`，即"对每个 shard 单独跑一次单片拆分"。种子按 shard 偏移（`config.seed + shard`），让不同片的拆分互不相关。

### `shard_move_t` 只有两个编号

`shard_move_t` 是 `{from, into}` 两个 `std::size_t`，16 字节（32 位机 8 字节）。它是装箱的产物与搬迁的输入：第 `from` 个源分片整体搬进目标的第 `into` 片。`size_parts` / `record_parts` 用它把每个目标片划成若干"段"（resident 段 + 每个搬进来的源片一段），`move_in_` 里的 `copy_chunk` 按段把源行读进目标片的 load plan。一个源片不拆分——它要么整体进一个目标片，要么（拆分路线）由 `plan_reshard` 按图局部再切。这让"边重定位"变得简单：整体搬运时所有边的 ID 只需加一个 base 偏移；切分时边用 `part_slots_` 重编号。

### 报告 `reshard_report_t`

`reshard_report_t` 记四类数：`source_shards` / `target_shards` 是搬前搬后的片数，`moved_entries` 是换片的行数，`cut_edges` 是因为按 ID 范围切而被硬切断的边数（按图生长的拆分不产生这种边），`graph` 是各目标 refine 轮次的 `refine_report_t` 累加。读报告时要分清"换片"与"换总数"：打包让片数变少、每片更满，拆分让片数变多、每片更小，两者都不改变总行数——`moved_entries` 数的是换了归属的行，不是新增或删除的行。

<figure class="wiki-viz" data-viz="usearch-reshard-timeline" data-kind="timeline-gantt" data-title="重分片各阶段与读者查询的并行时间轴"></figure>

## 怎么实现的

### 第一步：规划期判定路线与拒绝

`plan_reshard(sources, targets, config, ...)` 先判两条路线：`packing = targets.size() == 1 && targets[0] == this`，`splitting = !sources.empty() && sources[0] == this && targets.size() > 1`。既不是打包也不是拆分就返回 `config_mismatch_k`。源或目标列表里有空指针、重复项、度量或几何不一致，也在这里拒绝。多片版 `ram_reshard_plan::open_` 调 `open_` 后按目标数分流：`targets.size() > 1` 走 `open_split_`，否则走 `open_pack_`。所有可失败判定集中在规划期，这是后面"运行零分配"的前提。

### 第二步：打包的装箱

`open_pack_` 先确定容量：重打包时取 `min(config.shard_capacity, target.shard_capacity())`，否则保留目标的片容量。它 `close_gated_()` 关掉目标与每个源的发放器，然后调 `plan_moves_(sources, capacity, rank, moves_)`。后者委托 `shard_set::pack`：按行数从大到小逐片装箱，`rank_first_fit`（重打包）让片尽量少，`rank_fewest_entries`（普通打包）让负载尽量均。若目标是源之一且重打包，目标自己的片先参与装箱，没装进别处的留在原地（`resident_shards_` 记这些片），避免同一批行存在两份。装箱后统计真正要搬的行数 `moved_entries_`，并给每个目标片预留一个 refine plan。

### 第三步：拆分的预搬运

`open_split_` 更绕。它先把其他源 `gathered` 并进第一个源（`plan_moves_(gathered, source.shard_capacity(), rank_fewest_entries, ...)`），这些源的行留在第一源里、不单独成片。然后检查每个目标：片数必须与第一源相同、必须为空、不能是源之一，否则 `config_mismatch_k`。接着为每个源片算它搬完后会装多少行 `rows[shard]`，对每个片调一次单片版 `from->plan_reshard(该源片, 所有目标的同名片, {config.refine, 0, config.seed + shard}, rows[shard])`，把得到的 `shard_plan_t` 存进 `shard_plans_`。注意种子按 shard 偏移：同一批目标在不同源片上各自开一次拆分，种子不同，分片结果互不相关。

### 第四步：单片版的拆分图生长

单片版 `plan_split_` 做真正的图局部切分。它给每个目标片的单片索引预留 `capacity = ceil(entries / parts)` 行，resize `part_slots_`（每源行一个）、`part_members_`（每片一段容量）、`part_extents_`（每片的当前行数与已展开游标）。`partition_()` 给每个片放一个种子根，然后轮流 `expand_()`：从片里最老的未展开成员出发，沿源图的邻居表把还没分配、且片还有空位的节点 `enlist_` 进片。所有片都扩不动后，剩下的节点按"塞进最小的片再扩张"处理。这一步只读源图（源的独占锁已持有），不算距离，只用邻接关系。

### 第五步：散播与边重定位

`scatter_(task)` 把每个源行的值、键、邻居表 `std::move` 进目标片。邻居表逐条检查：目标邻居在 `part_slots_` 里的片号若等于本行片号，就重定位成片内槽位（`part_slots_[target] % capacity`）保留；否则丢弃。`publish_parts_()` 是屏障：给每个目标片填写键列（`publish_keys_`）、把 `next_dispensed_id_` 与 `last_visible_id_` 一次推到该片的新行数，然后清空源（`forget_`）——水印一次发布整批，读者不会看到发布到一半的片。多片版对应的是 `move_in_` 里的 `begin_commit` / `end_commit` 括号：所有目标片的 `plan.finish()` 在同一个括号里，读者跨片看到的要么是搬前、要么是搬后。

### 第六步：原地重打包的特殊处理

如果目标是源之一且重打包，行在"同一个索引内部"换片，`move_in_` 的 `in_place` 分支生效。它先 `begin_window()` 把 epoch 变奇，再做 `begin_commit` / `end_commit` 发新行、`forget_moved_` 清旧行，最后 `end_window()`。这一窗口让读者 `read_retrying_once` 发现"读的过程中有窗口开过"，于是重读一次——它读到的要么是清旧之前的完整旧行，要么是发新之后的完整新行，不会是"旧行已清、新行未发"的空档。非原地的搬运不需要窗口，因为源与目标本就是两张表，提交括号已经够用。

### 第七步：绑定目标并把一轮接线挂上

搬完之后进入 refine 轮次。`bind_target_()` 把 `rounds_.index_` 指向当前目标、`rounds_.health.rebind` 到该目标的新行数、清空 `changed_` 位图与 `tally_`、把 `phase_` 重置到 `health_k`。每个目标跑一轮完整的七阶段精修：开审计量出分片的连通性，heal 把因丢弃跨片边而断开的节点接回，hubs/gather/restitch 在邻域内重选邻居，reach 从孤岛再游走一遍，closing 审计给出 verdict。分片拆分时每个目标片各自一轮——一个源片被切进 N 个目标，就有 N 轮。这正是"搬运用同一批阶段、接线按目标逐个跑"的含义。

### 第八步：轮次的折叠与推进

`advance()` 在搬运阶段推进 `moves_`（copy → partition → scatter → done，或 copy → done），进入轮次后调 `rounds_.advance()`。一个目标的轮次结束后 `settle_target_()` 把它 `fold` 进 `targets_tally_`、`++refined_targets_`，再 `bind_target_()` 下一个目标。`finish()` 最终返回所有目标轮次的累加报告。多片版 `release_sources_()` 在搬完后立即 `shards_.reopen()` 已搬空的源——源一旦空了就能重新接收插入，不必等所有 refine 轮次跑完。这是吞吐上的一个小优化：搬迁阶段是串行的、窗口关得紧，接线阶段源已经放开。

### 第九步：请求者的并行执行

单片版 `reshard(...)` 是同步糖：`plan_reshard` 成功后 `drain_plan_(plan, ...)` 在一个线程上排空所有任务。多片版 `ram_reshard_plan::run` 走执行器：`move_in_` 与 `run_split_` 先 `executor.claim()` 独占执行器，再 `drain_tasks_` 把互不重叠的分片 chunk 并发跑完，每个 target 一个游标。查询侧在这期间靠 `read_retrying_once` 与 `read_committed` 重试，不需要停服。这就是为什么时间轴上"搬迁时读者可能被重试挡一下，接线时读者照常"——接线只改邻居表、在节点锁内整行重写，与 refine 期间的读一致性是同一套。

### 第十步：状态查询与取消

`reshard_plan_t` 暴露 `phase()` / `ordinal()` / `completed()` / `total()` 给调用方显示进度：搬运阶段 `ordinal()` 为零、`completed()` / `total()` 也为零，进入轮次后由 `refine_plan_t` 报告真实七阶段进度。`stop()` 只停当前目标的轮次、不中断搬运——"a plan whose last target's round ended settles nothing more"，取消后 `finish()` 返回 `cancelled_k` 或累加到当时的报告。析构 `release_()` 无论何时都把所有目标与源 `reopen_()`。C 接口 `usearch_dense_reshard` 把这套计划包装成可延迟的调用，通过 `usearch_dense_reshard_t` 传入源、目标、执行器与完成方式。

### 第十一步：键跟着行走

重分片最容易被忽略的是键列。打包的 `copy_` 直接把 `from.key` 搬到 `into.key`，`publish_copied_()` 再 `target.publish_keys_({base, base + copied})` 一次发布整段；拆分的 `scatter_` 同样搬键，`publish_parts_()` 给每个目标片 `publish_keys_({0, nodes})`。多片版 `move_in_` 里每个 chunk 任务在 `copy_chunk` 里顺手把键 file 进 load plan，提交括号之前键对所有读者不可见。这种"值与键一起搬、水印一起推"的纪律，保证了重分片之后 `get(key)` 还能找到同一条向量——如果键没跟着走，行搬过去了也等于丢了。

### 第十二步：边重定位的两种口径

"边重定位"在两条路线里含义不同。打包路线里，一个源片整体搬进目标片，所有节点 ID 加一个 base 偏移（`copy_` 里 `neighbor += base`），边的拓扑完全不变。拆分路线里，节点被重新编号到目标片的槽位，片内边用 `part_slots_` 重定位、片间边被丢弃，靠 refine 补回。NVMe 的按 ID 范围切分还会产生真正的 `cut_edges`——范围切断了一条边的两端，这种边 refine 不一定能补回，所以报告单列这个数。理解这三种口径，才不会把"边数变化"误读成"图坏了"：打包边数不变，拆分边数先降后由 refine 补，按范围切则永久少一批跨段边。

<figure class="wiki-viz" data-viz="usearch-reshard-shard-counts" data-kind="state-diff" data-title="重分片前后分片数与每片行数的对比"></figure>

## 一次操作里数据怎么变

设三个源索引 A、B、C，各有 200、300、500 行，目标 T 为空，`shard_capacity = 0`（保留目标片数，假设目标 2 片）。走打包路线。

| 步 | 阶段 | 源行数 | 目标片 | 读者可见 |
|---|---|---|---|---|
| 0 | 规划 | A=200 B=300 C=500 | T=0+0 | 三源一目标原样 |
| 1 | `plan_moves_` 装箱 | 不变 | 500→片0，300→片1，200→片1 | T 仍关闭，不可见 |
| 2 | `move_in_` 搬 A | A 清空 | 片1=200 | 提交括号：片1 从 0 跳到 200 |
| 3 | `move_in_` 搬 B | B 清空 | 片1=500 | 片1 从 200 跳到 500 |
| 4 | `move_in_` 搬 C | C 清空 | 片0=500 | 片0 从 0 跳到 500 |
| 5 | 每目标 refine | 源空 | T 两片各跑一轮重选 | 查询照常，节点锁内整行重写 |
| 6 | `finish()` | — | T=1000 行/2 片 | 报告 moved=1000，片数 3→2 |

总行数始终是 1000——打包换的是片数（3 个源合成 2 片）和每片填充度（空目标变成两片各 500），不是总行数。`moved_entries = 1000` 数的是换了归属的行。`target_shards = 2`、`source_shards = 3`。`rank_fewest_entries` 让 300 与 200 落到同一片、500 独占一片，负载接近均衡。

### 如果改为拆分

换成 1 个源 1000 行拆成 2 个目标。每个目标片预留 `capacity = ceil(1000/2) = 500`。`partition_()` 用种子抽两个根，沿图边各长一片，每片最多 500 行；剩下没分配的行塞进较小的片。`scatter_()` 重定位片内边、丢片间边，两目标各跑一轮 refine 把跨片连接补回。报告里 `source_shards = 1`、`target_shards = 2`、`moved_entries = 1000`、`cut_edges = 0`（按图生长的拆分不硬切边）。总行数还是 1000，片数从 1 变 2，每片从 1000 降到约 500。

### 若搬家中途有查询

假设查询在第 2 步与第 3 步之间进来。它调 `read_retrying_once`：先记下偶数 epoch，读各片水印，再确认 epoch 没变。若恰好撞上原地重打包的 `begin_window`，epoch 变奇，它重读一次；再撞上就返回 `contended_k`，调用方重试。跨片提交靠 `read_committed`：序列字低半为零才读，读完序列字变了就重读。于是查询看到的要么是"片1=200"的完整状态，要么是"片1=500"的完整状态，绝不会是"片1 发了一半"。这就是"窗口只在特定阶段关"的实际含义——搬迁阶段窗口紧，接线阶段窗口开。

### 若目标也是源之一

再考虑一种常见情形：目标 T 本身就是源之一，想把它的两片重新打包成一片。这时 `resident_shards_` 记下 T 自己留在原地的片，`plan_moves_` 让这些片先参与装箱、没装进别处的保持原位，避免同一批行既算搬出又算搬入。`move_in_` 的 `in_place` 分支生效：先 `begin_window()` 把 epoch 变奇，再在 `begin_commit` / `end_commit` 括号里发布新行、用 `forget_moved_` 清掉旧行，最后 `end_window()`。搬空的目标片留成空槽（idle slot），不删除——因为 shard generation 的编号要稳定，读者手里的路由不能突然对不上号。报告里这几片既是源也是目标，`moved_entries` 只数真正换了片的行，留在原地的行不计入。

## 关键取舍

**按行数装箱 vs 按图局部切分。** 打包按行数填，快、片满、负载均，代价是可能把图上有联系的行分到不同片；拆分按图边长，片内聚、跨片边少，代价是分区更慢、片大小可能不均。两条路线对应两种目标：检索吞吐优先用打包，跨片通信成本优先用拆分。

**丢弃跨片边 + refine 补 vs 保留全部边。** 拆分时跨片边直接丢，再由 refine 重选与 reach 补回，省掉了在搬运时做复杂的跨片指针重定位；代价是刚搬完有一段连通性缺口，必须靠接线轮次填。这个取舍把"边重定位"问题转化成了"已知的连通性修复"问题，复用了 refine 的整套机制。

**规划期全预留 vs 运行中分配。** 所有表、锁、邻居容量、新片 generation 都在规划期备齐，运行期只做缓冲区互换；代价是规划期要预先知道行数上限，装不下的源分片会直接 `unsupported_k`。换来的好处是运行阶段不会因内存不足半途失败——一个跑到一半的重分片会留下最难清理的中间态。

**目标关闭 vs 查询可用。** 目标在 plan 存活期间保持关闭、源在搬出前独占，插入收到 `contended_k`；查询靠两套一致性机制继续跑。这是"写暂停、读不停"的选择：它接受短暂的写入拒绝，换掉了长时间停服。

## 边界与常见误解

**误解一：以为重分片会改变总行数。** 不会。打包与拆分只换行的归属与片数，总行数守恒。`moved_entries` 是换片的行数，不是增删的行数。

**误解二：以为拆分会保留所有边。** 不会。片内边用 `part_slots_` 重定位，片间边直接丢弃，靠 refine 补。NVMe 按 ID 范围切还会产生 `cut_edges`，那种边 refine 不一定补得回。

**误解三：以为源在重分片期间完全冻结。** 不完全。源在搬出前独占、插入被拒，但一旦搬空就 `reopen()` 重新接收插入，不必等所有 refine 轮次结束。

**误解四：以为 `shard_capacity = 0` 是不限容量。** 不是。打包时它表示"保留目标原来的片数与容量"；拆分时单片版会按行数除以目标数推出 `part_capacity_`。`reshard_config_t` 的注释说零或超过 32 位 ID 空间才取 2^32-2。

**误解五：以为种子只影响打包。** 不是。种子主要作用于拆分的图生长根节点：每个片用 `seeded_bijection(part, ..., seed_)` 抽根，多片版还按 shard 加偏移。同种子同图得到同分片，这是可复现性的来源。

**误解六：以为查询在搬迁期间完全不受影响。** 不准确。跨片提交靠 `read_committed` 重读，原地重打包靠 `read_retrying_once` 重试；撞上两次窗口才返回 `contended_k`。查询不会读到半批，但可能多花一次重试。

**误解七：以为 `rank_first_fit` 与 `rank_fewest_entries` 只是排序细节。** 不是。前者让片尽量少（重打包），后者让负载尽量均（普通打包），直接决定重分片后的片数与查询归并成本。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/usearch/basic/ram_index.hpp` | `reshard_plan_t` / `plan_reshard` | 单片搬运用计划与开计划入口 |
| `include/usearch/basic/ram_index.hpp` | `copy_` / `publish_copied_` | 打包的整片搬运与键列水印发布 |
| `include/usearch/basic/ram_index.hpp` | `partition_` / `scatter_` / `part_slots_` | 拆分的图生长、边重定位与槽位编码 |
| `include/usearch/basic/ram_index.hpp` | `bind_target_` / `settle_target_` | 目标轮次的绑定与报告折叠 |
| `include/usearch/dense/ram_reshard.hpp` | `ram_reshard_plan` / `open_pack_` / `open_split_` | 多片索引的打包与拆分入口 |
| `include/usearch/dense/ram_indexes.hpp` | `plan_moves_` / `move_in_` | 分片装箱与提交括号下的搬运 |
| `include/usearch/utilities/ram_shards.hpp` | `pack` / `rank_first_fit` / `rank_fewest_entries` | 装箱算法与两种落点排序 |
| `include/usearch/utilities/ram_shards.hpp` | `read_committed` / `read_retrying_once` | 跨片提交与破坏性窗口的读者一致性 |
| `include/usearch/dense/types.hpp` | `reshard_config_t` / `reshard_report_t` | 配置旋钮与四类报告计数 |
| `c/usearch/dense_index.h` | `usearch_dense_reshard` | C 接口的重分片声明 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`dense/ram_reshard.hpp` 与 `basic/ram_index.hpp` 中重分片的实现，本页所有符号的出处。
- [USearch C API 文档](https://github.com/unum-cloud/usearch/blob/main/c/README.md)：`usearch_dense_reshard` 与 `reshard_report_t` 的公开调用方式。
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：图局部性与跨层连接重建的算法背景。
- [USearch 并发调用说明](https://github.com/unum-cloud/usearch/blob/main/include/usearch/README.md)：重分片期间插入 `contended_k` 与查询重试的官方描述。

## 与主核 / AI 的关系

主核做数据重分布时会把"搬迁"与"重建索引"分开，这一页给出三条可迁移的约束。

**第一，搬行与接线分离。** 重分片先按片搬行、再按目标跑 refine 接线，把"数据移动"与"拓扑修复"解耦。AI 工程里给向量库扩容、迁移分片时也应分两步：先保证数据在位、键跟随，再用一次索引修复阶段恢复连通——混在一起做会让失败态最难清理。

**第二，运行期零分配。** 所有可失败的事都在规划期做完，搬运阶段只互换缓冲区。给 agent 设计长事务时，这个纪律同样成立：把内存申请、参数校验、容量检查前置到事务开始，事务中途只做不会失败的提交动作。

**第三，读者一致性要分层。** 跨片提交用 sequence 字、原地重排用 epoch 窗口，两套机制各管一种不一致。任何"边查边改"的系统都要明确区分"跨对象原子发布"与"单对象原地替换"——用一种机制硬套两种场景，就会在边界上看到半批数据。

---
project: usearch
feature: shard-rotation-merge
title: 多 shard 索引：轮转插入与跨 shard 归并
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/utilities/ram_shards.hpp
    symbols: [shard_set, shard_generation_t, batch_split_t, route, first_entry_of_shard, room, split_batch_into_shards, snapshot, read_committed, read_retrying_once, begin_commit, end_commit, rank_first_fit, rank_fewest_entries]
  - path: include/usearch/dense/ram_indexes.hpp
    symbols: [ram_indexes, insert, plan_insert, search_, search, size, bound_shards, open_shard_generation, build_shard_, merge_search_results, pick_home_shard_]
  - path: include/usearch/utilities/types.hpp
    symbols: [merge_search_results, lower_bound, status_code_t]
  - path: include/usearch/dense/types.hpp
    symbols: [geometry_t, insert_config_t, search_config_t]
---

# 多 shard 索引：轮转插入与跨 shard 归并

## 先讲个场景

你有一批一千万条嵌入，单机内存装得下，但单个索引的眼界有限：`bound_shards` 给每片设了一个行数上限，过了这个上限就得再开一片。你希望调用方完全不知道这件事——插的时候还叫 `insert`，查的时候还叫 `search`，拿回来的还是按距离排好的前 k 条。你不想自己按哈希把向量散到几个索引里，也不想自己把几份结果拼起来。

USearch 给出的答案藏在 `ram_indexes` 里：它是「一组同构分片当作一个索引用」的那一层。每个分片是一张独立的 `ram_index`，几何参数相同、各自管自己的键与邻居表，但被一个 `shard_set` 统一持有。插入方不去挑分片——`route` 用一次原子加法把连续的行号摊到当前开放的那一代分片上；查询方一次都不挑——`search_` 把查询散给每一片，再用 `merge_search_results` 把每片按距离升序的局部结果插回同一个全局榜单。

真正微妙的地方有两处。第一，各分片的 ID 空间是重叠的：分片 A 的节点 0 和分片 B 的节点 0 都合法，所以归并时必须把节点 ID 当场翻译成调用方的键，否则两份榜单没法放一起比较。第二，跨分片写入没有单一的可见性水印，得靠一个 `commit_sequence_` 把多片的发布包在括号里，读者一旦发现括号动过就重读。这一页讲的就是这两个问题怎么被解决，以及「轮转」为什么不用哈希也均匀。

<figure class="wiki-viz" data-viz="usearch-shard-layer-graph" data-kind="layer-graph" data-title="调用方、分片集与驻留塔的层级关系：哪一层在决定路由"></figure>

## 一句话职责

`ram_indexes` 把一组几何相同、各自驻留的 `ram_index` 分片伪装成单个索引：写入经 `batch_split_t` 轮转分摊并在 `fragment finish` 里跨片提交，读取经 `snapshot_` 取统一水印后逐片游走、再按距离归并成一份。分片集 `shard_set` 负责分片代数、轮转计数与读者括号，塔 `ram_indexes` 负责用它建分片、跑游走、解键。

## 机制是什么

### 三层各管什么

最上层是调用方看到的 `ram_indexes`：它持有几何 `geometry_`、距离核类型 `kernel_`、行宽提示 `line_bytes_`，并重新导出每片的配置与结果类型。中间是 `shard_set`：它持有分片表 `shard_chunks_`、发布计数 `shards_count_`、退休计数 `retired_shards_`、轮转计数 `routed_entries_`、每片容量上界 `shard_capacity_`、提交序号 `commit_sequence_` 与破坏窗口纪元 `epoch_`。最下层是每片自己的 `ram_index`：它有自己的水印、发放器、键表和邻居表。

塔决定「几何是什么、距离核是什么、每片放在哪个内存域」，分片集决定「新行落到哪片、读者按哪个水印看」，分片决定「本片内那一行怎么接线、怎么游走」。路由的判断在中间层，塔从不解释节点 ID。下面几节先按「层 → 数据结构 → 过程」的顺序展开，再放一张时序图把查询的散开与归并串起来。

### 分片代数：为什么不是固定几片

第一片通过 `emplace(memory_domain)` 逐片追加，追加时分片集把 `shard_generation_width_` 更新为当前片数。一旦这一代的所有片都到了 `shard_capacity_`，下一次插入需要更多空间时，`open_shard_generation_` 会照同一组内存域再开一代，每域一片，一次全部发布。新一代成为「开放代」，只有它接新插入；旧代封存，仍参与查询，直到不再有读者能引用它时才被 `retire_older_shard_generations_` 退休。退休片留在原地、计数不减、内容不释放，直到分片集析构——这样拿着旧水印的读者不会踩到已回收的内存。

这就是「分片 ID 空间重叠」的由来：每一代、每一片都从自己的节点 0 开始编号。`merge_search_results` 的注释直接点破这个设计——索引本身不存键，ID 到键的翻译在归并时完成，于是多个 ID 空间相撞的子索引能汇到同一份榜单。

### 轮转：一次原子加法决定起点

`route(entries)` 对 `routed_entries_` 做一次 `fetch_add`，返回此前已路由的行数。这个值除以当前代数宽度取模，得到本批的第一片；后续行按 `first_entry_of_shard` 的余数类依次落到后面的片。关键在「累计路由数」而不是「本批序号」：连续很多小批时，起点不会每批都回到第 0 片，负载自然铺开。源码注释说得直白——「a stream of small batches never drifts onto shard zero」。因此不需要对向量内容做哈希，也不需要一张路由表。

一轮 `split_batch_into_shards` 先算出当前开放代还剩多少空间 `room`，把批次切成「开放代能接的部分」与「余下要开新代的部分」。若一批大到要跨好几代，`fresh_shard_generations()` 算出要开几代，`entries_per_fresh_shard_generation = width * shard_capacity_` 则是每一整代的容量。所有可失败的事——开代、申请内存、预留容量——都在切分时做完；一旦切分成功，剩下的放置步骤不会再失败。

### 归并：距离先翻译再插入

每片内部的 `walk_` 把命中留在 `traversal.results` 里，按距离升序。`merge_search_results` 对每条命中做一次 `lower_bound`，找到它在新榜单里的插入点，用 `memmove` 把后面的键与距离整体右移一格，再把 `keys_of_ids[scored.node_id]` 翻译出的键写进去。因为局部结果升序，一旦插入点到了榜单容量上限就可以 `break`——后面的命中只会更差。这个「边归并边截断」的设计意味着每片只需给出自己的前 k 条，不必给出全量结果；也意味着榜单始终是升序的，下一片可以直接用 `lower_bound` 继续插。

### 跨片提交：读侧如何不撕裂

单个分片用 `last_visible_id_` 一个原子字发布整批；跨片做不到一个字同时动几片。`shard_set` 的办法是 `commit_sequence_`：写入方在跨片发布前后各做一次 `store_add`，低半字表示「有提交在飞」，高半字记已完成的提交数；读者用 `read_committed` 先读序号，做快照，再读一次序号，两次不等就重试。因为每片自己的水印发布仍在括号里按片进行，读者只在括号稳定时读，看到的要么是整批跨片可见，要么整批不可见。

破坏性窗口另走 `epoch_`：`begin_window` 让奇数值出现，`end_window` 再 +1 回到偶数。读者以 `read_epoch` 取偶数起点、`still_valid` 复核；`read_retrying_once` 允许重叠一次就重读，第二次还重叠就返回 `contended_k`。这条路径给清空、重分片、退休这类会改变分片内容的动作用，跟「跨片批提交」是两套独立信号。

<figure class="wiki-viz" data-viz="usearch-shard-search-sequence" data-kind="sequence-diagram" data-title="一次跨分片查询的散开、逐片游走与按距离归并时序"></figure>

<figure class="wiki-viz" data-viz="usearch-shard-rotation-flow" data-kind="flow-chart" data-title="轮转指针推进、满片跳过与开新代的分叉"></figure>

## 数据结构长什么样

### `shard_set` 的核心字段

分片集本身的复杂度集中在「哪些片算数、哪些片只是还留着内存、哪些字在协调读者」。下表把十一枚字段按职责归成三组；读代码时先分清哪一枚是给路由用的、哪一枚是给可见性用的，就不会把「开代」与「提交」混成一件事。

| 字段 | 类型 | 作用 |
|---|---|---|
| `shard_chunks_` | `std::array<shard_t*, digits>` | 分片表按 2 的幂分块，块一旦分配就不搬，读者取到的分片地址终身有效 |
| `shards_count_` | `std::size_t` | 已发布片数，高位标开代中、次高位标封闭 |
| `retired_shards_` | `std::size_t` | 已退休片的前缀长度，迭代从它之后开始 |
| `shard_generation_width_` | `std::size_t` | 每代片数，等于第一代按内存域展开时的片数 |
| `routed_entries_` | `std::size_t` | 累计路由行数，是新批的轮转基数 |
| `shard_capacity_` | `std::size_t` | 每片行数上界，由 `bound_shards` 设定，固定后不再改 |
| `commit_sequence_` | `u64_t` | 低半字在飞、高半字已完成，读者按它括号跨片快照 |
| `epoch_` | `u64_t` | 奇数表示破坏窗口在飞，读者按它判定是否重读 |

前四枚描述「有哪几片、哪些还活着」：`size()` 用 `shards_count_` 的低位，迭代起点用 `retired_shards_`，开放代由 `shards_count_ - shard_generation_width_` 推出。第五、六枚描述「往哪放」：路由计数决定批起点、容量上界决定何时开代。最后两枚描述「读者怎么看」：一个管跨批提交、一个管破坏性窗口，互不干扰。分片集自己不读任何一片的 `size()` 来解释形状——塔在 `emplace` 时校验几何、在开代时预留容量，所以分片集只管协调，不懂图。

分片地址稳定是`at_` 用 `bit_width(biased)` 定位块的原因：开新代时只在已有块的空槽里 placement-new，或分配更大的块，旧分片的 `unique_ptr` 地址不变。读者拿着某个分片指针跨过开代仍然安全。若换成一张会被扩容搬迁的数组，这条保证立刻失效，退休机制也就无从谈起。

### `batch_split_t` 怎么描述一批的去向

`open_shard_generation` 记批开始时的开放代（首片下标与宽度）；`batch_entries` 是批大小；`starting_shard = route(entries) % width` 是起点；`entries_in_open_shard_generation` 是开放代能接的条数；`entries_per_fresh_shard_generation = width * shard_capacity_` 是每整代容量。`shard_and_offset_of_entry(entry)` 把批内行号换算成「第几片、片内第几条」，计算里用的就是 `starting_shard + entry_in_shard_generation` 对宽度取模——轮转在这里落到具体的行。

`room` 的算法值得单独看：它遍历开放代的每一片，算出该片离容量上界还剩几格，再用 `first_entry_of_shard` 把「片 Offset 的起点」与「剩余格数 × 宽度」相加，取所有片的最小值。这样得到的条数保证从起点片开始轮转时，任何一片都不会在批中途越界。批大小超过 `room` 的部分才交给新代，而新代一片都还没建，于是 `fresh_shard_generations()` 与 `entries_per_fresh_shard_generation` 决定要开几代、每代装多少。读者可以把这个结构想成一张「批的快递单」：起点、总件数、老代能收多少、新代每箱装多少，全在开拆之前算清。

### `insert_plan_t` 与四张表

`ram_indexes::insert_plan_t` 持有 `claims_`（每片容量声明）、`ranges_`（每片被发放的 ID 区间）、`executor_claim_`（执行器独占）、`batch_split_`、已放置行数 `inserted_entries_` 与遥测 `spent_`。`finish` 里 `await_turn_` 按片顺序等轮、`publish_keys_` 填键表，若批跨多片则先 `begin_commit()` 再逐片 `publish_()`，最后 `end_commit()`。注意 `finish` 里 `touched_shards` 只统计非空区间——批只落单片时不需要提交括号。

## 怎么实现的

### 第一步：构造与放片

`ram_indexes` 构造时只记下几何与距离核，`shards_` 是空的。调用方按内存域逐个 `emplace(memory_domain)`：`build_(memory_domain)` 用 `forkunion_allocator_t{memory_domain}` 建一个空分片，再交给 `shard_set::emplace`。塔复核分片的 `kernel()` 与 `geometry()` 与自己的一致，否则 `config_mismatch_k`。分片可以共享同一个内存域——每片是图的一个切片而不是副本。

### 第二步：绑定每片容量

`bound_shards(rows)` 在有任何存储之前把 `shard_capacity_` 定下来，零表示直接用节点 ID 空间的上限。一旦有分片预留过容量或已有退休片，再调就被忽略。这个上界决定什么时候开新代，也决定重分片时每目标片能装多少。

### 第三步：单条插入的轮转探测

`insert(key, vector, traversal, config)` 先 `route(1)` 拿路由基数，再在开放代里从 `(routing_base + probe) % width` 开始逐片 `claim(1)`：拿到就跳出，遇到 `overflow_k` 就继续试下一片，其他错误立即返回。开放代全满时调 `open_shard_generation_` 开新代，再重新试。整个过程持有 `gate_` 的共享侧；若有 refine、reshard 或加载把分片关上，返回 `contended_k`。

### 第四步：批量插入的切分

`plan_insert` 先检查分片集非空、未封闭，再 `split_batch_into_shards(entries, build_)` 完成切分与开代，然后按 spanned 片数申请每片 `capacity_claim_t`。任何一步失败，`expected` 返回的空计划析构时把已申请的声明按序归还。切分一旦成功，批就无法再失败——这是「发放后不可失败」在多片上的延伸。

### 第五步：逐片发放与放置

`insert_plan_t::insert` 第一次被调用时在 `dispensing_` 互斥量下按片顺序 `dispense_` 各片的 ID 区间；若某片拒绝，前面已发放的区间被断言为空，整个 `ranges_` 清空并返回错误。之后 `drain_in_order_` 用一个原子游标按行号升序把任务分给执行器线程：每行先 `assign_key_` 再 `wire_`。键在游走前写入，保证节点一旦发布就能查到键。

### 第六步：跨片发布

`finish` 按片顺序 `await_turn_`，再并行 `publish_keys_` 把键插进各片的多重映射；若批跨多片，用 `begin_commit()` 与 `end_commit()` 把逐片 `publish_()` 包起来。读者若正好在括号里做快照，`read_committed` 会发现序号变了并重读，因此不会看到「A 片已发布、B 片未发布」的中间态。

### 第七步：读者取统一水印

`snapshot_(traversal)` 调 `shards_.snapshot(watermarks)`，后者在 `read_committed` 括号里逐片读 `size()`，把每片水印填进 `traversal` 的暂存区，并返回总和。这个数组的长度等于当时片数；若之后开了新代，数组对不上，下一次 `snapshot` 返回 `shape_mismatch_k`，调用方重新取一次即可。

### 第八步：逐片游走

`search_(query, traversal, config, keys, distances)` 遍历水印数组的每一片，调该片的 `walk_`，把每片的遥测（访问节点数、计算距离数、重开数、饱和数）累加到合并结果，再把 `traversal.results` 里的局部榜单经 `merge_search_results` 插进全局 `keys` 与 `distances`。分片内部用的是自己的键表做 ID→键翻译，所以节点 0 在两片里同时出现也不会串。

### 第九步：带条件的查询

`search_if` 与 `maxsim` 走同一套散开—归并骨架，只是把 `walk_` 换成 `walk_if_`，并在 `nominate` 里按谓词或晚交互打分挑候选。`maxsim` 在归并前先按键分组：同一键在多片的分只被算一次，最终按查询行的最大相似度之和排序。跨片合并的正确性依赖 `merge_search_results` 只认距离与键，不认节点 ID。

### 第十步：检查点与重分片共用分片集

`save` / `load` 把每片作为 SafeGraphs 的一个 part 存；`reshard` 用 `pack` 把源片按容量塞进目标片，排序函数 `rank_first_fit` 偏好同内存域的片、`rank_fewest_entries` 偏好当前最空的片。两种路线都调用 `open_shard_generation_` 或它的封印版本 `open_shard_generation_past_seal_`，把新片一次性发布。读者在整个搬迁期间由 `epoch_` 括号保护。

### 第十一步：清空与退休

`clear()` 拿 `gate_` 独占侧，先 `close()` 所有片、开破坏窗口、逐片 `forget_`、再关窗口重开。`retire_older_shard_generations_` 只把旧代水印归零、标记退休，内容留在原地到析构——读者若正拿着旧代节点的引用，仍能读完，不会被释放。

### 第十二步：按内存域选主场

`pick_home_shard_(thread, executor)` 找第一个内存域等于该线程域的分片，让批量任务尽量从本地片开始 `drain_tasks_`；找不到就退回 `thread % shards`。这是下一页 NUMA 绑定的伏笔——分片与线程钉在同一域时，调度才知道谁是「主场」。

### 第十三步：close 与 reopen 按片序封印

`close(first)` 从 `max(first, retired_shards())` 起按片序调每片的 `close_()`；某片若还有在飞批次或未发放完的声明就回答 `contended_k`，此时把之前已经关掉的片逐片 `reopen_()` 回滚，一片不留。全部关完后才把 `sealed_k` 位置到 `shards_count_` 上——这个顺序保证批插入看到的是「要么整组片可写、要么一片都不可写」。`reopen()` 反过来从最后一片往前 `reopen_()`，最后才清封印位：先关后开、后关先开，批插入按片序申请时不会撞上一个「后面已开、前面还关着」的中间态。退休片一开始就已关，既不计入也不重开。

### 第十四步：epoch 窗口与两种读重试

`begin_window()` 让 `epoch_` 从偶数变奇数，用一次 release 栅栏把窗口内所有写入挡在后面；`end_window()` 再 +1 回到偶数。读者 `read_epoch()` 只在偶数上返回，奇数就通过 `wait_type_` 等它变偶。`still_valid(epoch)` 加一道 acquire 栅栏再读一次纪元，相等才说明读到的东西没被窗口改过。分片集提供两种读包装：`read_retrying_once` 最多重试一次，第二次还被窗口重叠就返回 `contended_k`；`read_until_settled` 无限重试直到读到一个既没窗口重叠、也没跨片提交穿过的切面，用于 `count`、`contains` 这类必须给出确切答案的调用。两者的取舍很清楚——查询宁可报错也不返回撕裂结果，而精确计数宁可多等一会也要给出确定值。

### 第十五步：跨片读取与已访问位图

`find_each(key, callback)` 逐片调各自的 `find_each`，不带快照、不重试，回调可能听到同一节点多次；注释明说「需要跨片一致视图的调用方请用 snapshot」。带 `visible` 水印的版本则按水印数组逐片查 `keys().find_each`，只回调水印之下的节点。`get_(key, vectors, wanted)` 按片顺序把结果填进调用方缓冲：已填数量 `total` 决定下一片从第几行开始写，片内 `get` 返回真实总数，所以重复键能跨片聚齐。`sample_plan` 更严格，它在 `read_retrying_once` 里先 `snapshot(watermarks)` 拿到水印，再让各片只走水印之下的节点，保证抽样点来自同一个切面。

### 第十六步：pack 的最大片优先装箱

重分片的 `pack` 先把所有源片按行数从大到小排（同 size 时自己的片排前面，于是原地打包能留在原位），每次取还没放置的最大片，扫描目标片找 `rank` 最小且装得下的一格。`placement_match_t` 在这里比较源片与目标片的内存域，同域得低排名。`rank_first_fit` 让同域目标无条件优先、`rank_fewest_entries` 先按现有行数排再同域加分——前者收敛到少片、后者收敛到均匀。目标全满时调 `open()` 开一代新片再试；若源片本身就超过 `bound`，直接 `unsupported_k`，让调用方先切分它。整个过程不改源片，只写 `moves` 数组记录「第 from 片搬到第 into 片」。

### 第十七步：空闲分片与分块地址

`forget_entries()` 把第 1 代之后的分片留成空闲片：片数缩回第一代宽度、路由计数归零、每片在原地 `forget_` 行与键但保留容量，且都关着。下一次 `open_shard_generation_` 发现目标槽位已有构造好的空闲片，就只需 `reopen_()` 再发布计数，不重新分配——这是清空与拆分之后能快速重建的原因。`at_(shard)` 用 `bit_width(shard + 1)` 算出片落在第几个块：`std::array<shard_t*, digits>` 的每一块装 `2^c` 个片，块一旦分配就不搬。于是「开新代」不会让任何读者手里的分片指针失效，退休片的存在才有意义。

## 一次操作里数据怎么变

设两片 A、B，每片容量 5，`routed_entries_` 初始为 0。调用方连续插 7 行：

| 步 | 动作 | routed | A 水印 | B 水印 | 读者可见 |
|---|---|---|---|---|---|
| 0 | 初始 | 0 | 0 | 0 | 无 |
| 1 | 批 1（3 行）`route(3)` 得 0，起点片 A | 3 | 0 | 0 | 无 |
| 2 | 切分：开放代A、B 各接不满，3 行轮转 A/B/A | 3 | 0 | 0 | 无 |
| 3 | A `dispense_` [0,2)、B `dispense_` [0,1) | 3 | 0 | 0 | 无 |
| 4 | `wire_` A0/B0/A1；键先 `assign_key_` | 3 | 0 | 0 | 无 |
| 5 | `finish`：`await_turn_` 两片、`publish_keys_`、提交括号、`publish_` 两片 | 3 | 2 | 1 | 3 行 |
| 6 | 批 2（4 行）`route(4)` 得 3，起点片 B | 7 | 2 | 1 | 3 行 |
| 7 | 切分：B 还能接 4，A 满；4 行全落 B | 7 | 2 | 1 | 3 行 |
| 8 | `finish` 只碰一片，不要提交括号；B 水印 1→5 | 7 | 2 | 5 | 7 行 |

第 8 步是重要细节：批只落 B 一片时，`touched_shards == 1`，`finish` 不调 `begin_commit` / `end_commit`。单片的可见性由 B 自己的水印一次发布保证，跨片括号只在真正跨片时才需要。这里的「批」是可见性单位，不是调度单位：同一个批里的行被多线程 `drain_in_order_` 并行放置，但按行号升序领取 ID，所以相邻行大概率落在相邻分片上，游走时能读到同一批里已经接好的前序行。

再设查询 `search(q, k=3)`。读者先 `snapshot_` 得 `[2,5]`；A 的 `walk_` 返回局部榜单 `[a4(d=0.10), a0(d=0.30)]`（A 只有 2 个可见节点），B 返回 `[b3(0.05), b1(0.20), b2(0.40)]`。归并时先把 B 的结果按 `lower_bound` 插入：`b3` 在 0，`b1` 在 1，`b2` 在 2；再插 A 的 `a4(0.10)`，它落在 `b3` 与 `b1` 之间，榜单变 `[b3, a4, b1]`，`b2` 被挤出；`a0(0.30)` 比当前最差 `b1(0.20)` 还远，`lower_bound` 返回容量上限，直接 `break`。最终返回的键是翻译后的调用方键，不是 `b3`、`a4` 这种片内 ID。

这个例子里有一点容易忽略：B 的结果先被插进榜单，A 的结果后插，但顺序不影响最终结果——`merge_search_results` 每次都按距离找插入点，谁先谁后只是 `memmove` 的次数不同。真正依赖顺序的是「局部结果必须升序」：`lower_bound` 与 `break` 都建立在这个前提上。分片内的 `walk_` 用 best-first 收敛，结果数组正是升序的，所以归并可以简单到一次线性扫描加二分定位。

### 若开代时失败

`open_shard_generation_` 先 CAS 把 `opening_k` 置上，逐片 `build`；任一片构造或预留失败，已构造的片被析构、计数回退，`opening_k` 清掉，返回原错误。读者在高位被设置期间会等待或重试，不会看到半代分片。

### 若读者撞上破坏窗口

读者以 `read_epoch()` 取到偶数 E，做查询时若 refine 或 clear 开了窗口，`still_valid(E)` 为假，`read_retrying_once` 重读一次；第二次还假就返回 `contended_k`。这是明确的「请重试」，而不是返回一份撕裂的结果。

## 关键取舍

**轮转 vs 哈希。** 轮转不需要读向量内容、不需要维护路由表，一次原子加法就能决定起点；代价是路由与数据分布无关，若某一批数据恰好都落在同一片，短暂倾斜要等后续批次抹平。`rank_fewest_entries` 在重分片时提供了补救：按当前最空片优先填，把倾斜收敛掉。

**分片代数 vs 单片无限增长。** 每片容量封顶后开新代，旧代封存、退休、留在原地，换来读者地址稳定与发布简单；代价是退休片的内容要等到索引析构才释放，内存占用不会因清空而立刻下降。

**跨片提交括号 vs 全局锁。** `commit_sequence_` 让写者不加一把大锁就能让读者看到一致的跨片切面；代价是读者可能重读、写者多两次原子加法，且提交序号放在独立缓存行上避免与热路径争用。

**局部 top-k 归并 vs 全量收集。** 每片只返回前 k 条，归并时按距离插入并截断；代价是 k 必须足够大，否则某片第 k+1 名可能才是全局前 k——这与集中式 top-k 的边界条件一样，靠多取一点再裁来缓解。

## 边界与常见误解

**误解一：以为分片按向量哈希分配。** 不是。起点由累计路由行数 `routed_entries_` 的取模决定，连续小批也不会回到第 0 片。哈希不在这一层。

**误解二：以为各片 ID 全局唯一。** 不是。每片从节点 0 开始，`merge_search_results` 在归并时把 ID 翻译成键；直接拿节点 ID 跨片比较是错的。

**误解三：以为 `size()` 把各片水印简单相加就行。** 不是。它走 `shards_.entries()`，在 `read_committed` 括号里读，跨片提交在飞时重读，否则可能把半批算进去。

**误解四：以为退休片会被立即释放。** 不是。`retire_older_shard_generations_` 只把水印归零、内容原地保留到析构，为的是拿着旧引用的读者不会踩空。

**误解五：以为开新代会搬动旧分片。** 不是。分片表按 2 的幂分块，`at_` 用 `bit_width` 定位，旧片地址终身不变；开代只是在空槽里构造新片并一次发布计数。

**误解六：以为 `pick_home_shard_` 是负载均衡器。** 不是。它只按线程内存域挑「主场」分片让 drain 从那里开始，找不到才退回取模；真正的均衡来自路由与切分。

**误解七：以为批只落一片也要开提交括号。** 不需要。`finish` 里 `touched_shards > 1` 才调 `begin_commit` / `end_commit`，单片由自己的水印保证原子。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/usearch/utilities/ram_shards.hpp` | `shard_set` | 分片表、代数、路由、提交括号与破坏窗口的持有者 |
| `include/usearch/utilities/ram_shards.hpp` | `batch_split_t` / `split_batch_into_shards` | 把一批按轮转切到开放代与新代 |
| `include/usearch/dense/ram_indexes.hpp` | `ram_indexes` | 分片塔：构造、放片、插入、查询、检查点 |
| `include/usearch/dense/ram_indexes.hpp` | `insert` / `plan_insert` | 单条与批量的分片探测、发放、发布 |
| `include/usearch/dense/ram_indexes.hpp` | `search_` / `merge_search_results` | 逐片游走与按距离归并成全局榜单 |
| `include/usearch/utilities/types.hpp` | `merge_search_results` / `lower_bound` | ID 翻译、插入排序与截断 |
| `include/usearch/dense/types.hpp` | `geometry_t` / `insert_config_t` / `search_config_t` | 各片共享的几何与每片配置 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`dense/ram_indexes.hpp` 与 `utilities/ram_shards.hpp` 的分片与归并实现。
- [USearch 并发调用说明](https://github.com/unum-cloud/usearch/blob/main/include/usearch/README.md)：跨片可见性与分片提交的官方描述。
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：分片内图游走与近邻选择的背景。
- [ForkUnion 内存域分配](https://github.com/unum-cloud/forkunion)：分片按内存域放置所依赖的分配器。

## 与主核 / AI 的关系

主核做并行索引时会把数据按分区拆开，再在查询端归并；这一页给出的三条工程约束同样成立。

**第一，路由状态要与数据分开。** `routed_entries_` 只是一枚计数器，不读向量、不查表，所以并发插入不会互相阻塞；对应到主核，就是分区选择不能依赖被写入的内容。

**第二，归并时翻译身份。** 各片 ID 重叠，靠 `merge_search_results` 在插入榜单时翻译成键，才不会把「不同片的同号节点」当成同一个；AI 工程里合并多路召回结果时，同样要先统一外部 ID。

**第三，跨片可见性要有单一判据。** `commit_sequence_` 的括号让「一批写入」在读者眼里仍是一件事；对应 agent 工程，就是对多步状态更新做版本括号，读者要么看到整步、要么重读。

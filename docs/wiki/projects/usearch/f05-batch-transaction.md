---
project: usearch
feature: batch-transaction
title: insert 批量事务：发放、接线、等轮、发布
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/ram_index.hpp
    symbols: [insert, dispense_, wire_, await_turn_, publish_, claim, capacity_claim_t, insert_result_t, last_visible_id_, next_dispensed_id_, last_allocated_id_, assign_key_, publish_keys_, settled_]
  - path: include/usearch/utilities/ram_tables.hpp
    symbols: [keyed_nodes, assign, publish, cover, chunked_multimap]
  - path: verification/watermark_turn.pml
    symbols: [await_turn, end_turn, take_turn, watermark_wakes]
---

# insert 批量事务：发放、接线、等轮、发布

## 先讲个场景

一次 `insert` 收到的是一整批向量——比如调用方把 512 条嵌入连同 512 个键一起交进来。最自然的想法是「一条一条插」：给第一条分配 ID、算邻居、连边、让它生效，再处理第二条。但如果第 300 条算到一半时内存不够了，或者另一个线程正在做 `refine` 把发放器关上了，索引里就留下了前 299 条——调用方以为这次插入失败了，却又能在查询里搜到半批数据。这不是「失败」，而是「半提交」，是最难排查的一类脏数据。

图索引把这件事做得更紧：一条新节点不是写完就算数，它的邻居表首槽还兼作「已发布」标记，键表也要在它可见之后才能查到。若一批里前面的节点先可见、后面的还在接线，读者就可能从一个已发布的邻居跳到一条还没写完的边——或者按键查到了一个图里还走不到的节点。这两种「半批」状态比单纯的部分插入更危险，因为它们破坏了「可见即完整」这个读者赖以为生的不变式。

usearch 的做法是把整批当成一个事务：先备齐整批的容量与暂存，再用一次原子操作发放整段连续 ID，每条各自接线但不发布，最后按发放顺序等轮，等到自己这一批的轮次时一次性推进水印把整批发布出去。读者看到的永远是「整批都在」或「整批都不在」两个状态之一，没有中间态。这个设计的精妙之处在于：它并没有真的用一把大锁把整批圈起来，而是把「是否可见」压成一个单调前进的整数——可见性水印。任何线程调 `size()` 拿到的都是这个整数的一次原子加载，天然就是某个已发布批次的边界。

这一页就沿着 `dispense_ → wire_ → await_turn_ → publish_` 这条骨架走一遍，讲清一次发放为什么只花一次原子操作、接线阶段为什么允许失败而不污染调用方输入、等轮阶段为什么不持锁、以及发布为什么是一次 release 存储而不是逐条推进。读完应该能回答：为什么失败批次不会留下半批脏数据，为什么后到的批次会等前面的大批，以及为什么读者不需要加任何锁就能读到一个一致切面。

<figure class="wiki-viz" data-viz="usearch-batch-tx-sequence" data-kind="sequence-diagram" data-title="发放、接线、等轮、发布四步的调用时序"></figure>

## 一句话职责

`insert` 把一批向量变成一段连续的、整批原子可见的节点 ID 区间：`claim` 预留容量、`dispense_` 一次原子发放 ID 范围、对范围内每条调 `wire_` 写入向量并接好邻居、`await_turn_` 按发放顺序等待前序批次发布、`keyed_.publish` 与 `publish_` 一起把键表与可见性水印推过整段范围。发放之前的任何失败都原样退回、不留痕；发放之后到发布之间没有任何可失败点，所以这一批必须滚向前发布完毕。

## 机制是什么

### 它解决什么

**把「批内部分可见」这个状态从索引里彻底删掉。** 可见性由一个字段表达：`last_visible_id_`，语义是「严格小于它的每个 ID 都已发布」。一次批次拿到的范围 `[first, bound)`，只有水印从 `first` 一次跳到 `bound`，才会让这段范围整批进入读者视野。读者只读这一个字段，看不到任何「第 300 条已发布、第 301 条未发布」的中间状态——因为那样的事实根本不存在于可见性字段里。

**让失败只发生在不可观测的阶段。** 批量入口 `insert(keys, vectors, assigned_ids, context, config)` 在发放之前做完了所有会失败的事：参数长度校验、向量维度校验、`reserve_traversal` 预留游走暂存、`claim` 预留容量。这一步之后，代码注释明确写着「this thread must roll forward to publishing every ID it claims」——发放之后到发布之间不允许再有失败分支。接线时游走提前终止不算失败：它只是让节点邻居少一点（`saturated_walks` 加一），节点照样接好、照样发布。这样调用方看到的失败状态一定意味着「这批一条都没进去」。

**让并发批次按序发布而不是各自为政。** 两个线程可能各自发放了一段 ID，后发放的那段要等前一段发布完才能发布。`await_turn_` 在水印不等于本批 `first` 时反复等待，前一批的发布存储会唤醒它重新检查。这样可见前缀永远没有洞：`[0, watermark)` 是一段连续已发布区间，而不是一堆零散的已发布点。这件事把「一批是否可见」变成了一个单调前进的整数，读者不需要理解任何批次的不变式，只要一次加载就能得到一个一致切面。

**让键表与水印保持同一种可见性。** 节点是否可查（`find`、`count`）与节点是否可走图，用的是同一个水印边界：`keyed_nodes::find_each` 带着读者取到的 `visible` 探测，跳过所有大于等于水印的节点；`search` 的快照也只在水印以下采样种子。这意味着「按鍵查得到」与「走图走得到」两件事天然对齐——不存在按鍵已可查但图里还走不到的节点，也不存在图里能走到却查不到键的节点。把两个入口绑在同一枚水印上，省掉了一整套跨结构的同步协议。

### 它不解决什么

它不保证一批里的每条节点都有满度数邻居。游走因为暂存不足提前结束时，节点以更少的邻居发布，这是有意的可降级行为，换来的是「发放后不可失败」的硬约束。它也不决定邻居怎么选——`wire_` 里调的是选择器，多样性与最近优先的策略由那一层负责。它不负责持久化：发布只是让节点对本进程内的读者可见，落盘由检查点那一套负责。它也不处理多分片路由：分片集把一批拆到多个分片，每个分片各自跑这套事务，跨分片的归并由分片层负责。最后，它不提供崩溃恢复：水印是进程内的内存状态，掉电后要靠 SafeGraphs 检查点重建，而不是靠事务日志重放。

### 上下游是谁

- **上游**：调用方给出 `keys`、`new_vectors`、可选的 `assigned_ids`、线程私有的 `context`。`claim` 从 `last_allocated_id_` 预留行；`reserve_traversal` 在发放前把暂存备齐。
- **本层**：`dispense_` 发放范围，`wire_` 逐条接线，`await_turn_` 等轮，`publish_` 发布。
- **下游**：`keyed_.publish` 把节点的键填进 `chunked_multimap`，让 `find` / `count` 能查到；`publish_` 推水印后 `size()`、`search` 的快照采样、`save_plan` 的行数才把它们纳入。
- **旁路**：`verification/watermark_turn.pml` 用 Promela 把「等轮再发布」抽象成 `await_turn`、`end_turn`、`take_turn` 三个内联过程，验证「turn 严格按发放顺序推进」这个协议性质。

## 数据结构长什么样

事务靠几个计数器与一张键表协作，它们在索引对象里的位置刻意分开：

| 成员 | 类型 | 语义 |
|---|---|---|
| `last_allocated_id_` | `node_id_t` | 已分配行数的下界，由 `claim` 推进，可被预留借还 |
| `next_dispensed_id_` | `node_id_t` | 发放器：下一批的首 ID；关闭时是哨兵 `node_id_unknown_k` |
| `last_visible_id_` | `node_id_t` | 可见性水印：严格小于它的 ID 全部已发布 |
| `keyed_` | `keyed_nodes` | 键到节点 ID 的插入专用多重映射 |
| `neighbors_` | 分块的邻居槽列 | 每个节点一行，首槽兼作锁与发布字节 |

三个计数器都带 `alignas(default_alignment_k)`，各自独占一条缓存行。这一点是并发正确性的物理基础：发放器、分配计数、水印会被不同线程高频写，若落在同一条缓存行上，伪共享会让每次发布都把其他计数器所在的缓存行失效。

```cpp
expected<iota_view<node_id_t>> dispense_(capacity_claim_t&& claim) noexcept {
    node_id_t const rows = static_cast<node_id_t>(claim.entries());
    atomic_ref<node_id_t> const dispenser {next_dispensed_id_};
    node_id_t const first =
        dispenser.fetch_add_if_at_most(rows, node_id_unknown_k, std::memory_order_acq_rel);
    if (first == node_id_unknown_k) return {{}, status_code_t::contended_k};
    claim.consume();
    return {{first, static_cast<node_id_t>(first + rows)}, status_code_t::success_k};
}
```

这段代码是整个发放阶段的核心。`fetch_add_if_at_most` 是一次有界加法：只要发放器当前值不超过上限就把 `rows` 加进去，返回原来的值作为本批首 ID；若发放器已被 `close_` 关成哨兵，就返回哨兵，本批以 `contended_k` 退出，`claim` 不被消费、由析构归还行。注释解释了 `acq_rel` 的作用：它把托管分块的增长通过所有 RMW 串到本线程，于是发放成功即意味着本批的行存储空间已经就位。

`capacity_claim_t` 是一次批量的行借用：它在 `claim(count)` 里通过 `last_allocated_id_` 的原子加法拿到 `count` 行，析构时若未被 `consume` 就用 `store_sub` 把计数减回去。这个「借还」结构让预留失败的批次不留下任何分配痕迹。

<figure class="wiki-viz" data-viz="usearch-batch-tx-rollback" data-kind="flow-chart" data-title="整批预留失败与单条接线失败的两条退出路径"></figure>

### `keyed_nodes`：键表为什么能边查边填

`keyed_` 是 `keyed_nodes`，它把键列与一张 `chunked_multimap` 组合起来。`assign(node, key)` 只写键列——此时节点还没发布，读者按水印边界不会查到它。`publish(nodes)` 才把每个节点的键插进多重映射。映射的插入是分块线性探测：槽状态放在控制字节列，键与节点放在槽列，任意数量的写者可以同时往同一个块里填不同节点，靠比较交换认领空槽。读者是无等待的：带着自己取到的水印，只探测水印以下的已发布块，遇到空状态就停，跳过所有大于等于水印的节点。这正是「键在发布前不出现在查询里」的实现基础。

### 为什么水印是一枚原子字而不是一张表

若每个节点各有一个「已发布」位，读者要判断可见性就得逐位读，无法用一次加载拿到全局边界。usearch 把可见性压进一个 `node_id_t`：一次 acquire 加载就得到「从 0 到 watermark-1 全已发布」这个事实。代价是发布必须严格按发放顺序——所以才有等轮。水印与发放器分离也让「已发放但还没发布」的区间可被表达：它等于 `[watermark, next_dispensed)`，检查点规划 `plan_save` 正是拿这两个值比较，发现不相等就返回 `contended_k`，拒绝在不一致状态下快照。

### 邻居首槽：接线的最后一个字节

`wire_` 把邻居写进 slot 1..，这些都是 relaxed 存储，没有读者会在首槽变成非哨兵前到达这个节点。最后一步 `new_neighbors.unlock(first_link_id)` 用 release 存储把首槽从哨兵改成第一个邻居 ID——这一个字节同时完成两件事：标注解锁，以及把之前所有邻居写入对其他线程可见。没有候选时首槽写节点自己的 ID，用自环编码「已发布但零邻居」，与全 1 哨兵区分开。

### 协议模型里的 turn

`watermark_turn.pml` 把这套机制抽象得很干净：`await_turn(t, word, from, watermark)` 循环 acquire 加载水印，等于 `from` 就跳出，否则 `wait_on`；`end_turn(t, word, order, to)` 在原子块里 `store` 到 `to` 并唤醒等待者；`take_turn` 把两者串成一次轮次。文件注释强调「turns go strictly in dispensed order，所以水印以下的 prefix 保持无洞」。这个模型还留了 `watermark_wakes` 开关，用于验证「没有唤醒时等待者是否仍能靠反复加载收敛」。

## 怎么实现的

### 第一步：入口先把所有可失败的事做完

批量入口 `insert(keys, new_vectors, assigned_ids, context, config)` 按顺序做四件校验：键数是否等于行数、`assigned_ids` 长度是否为零或恰好等于行数、向量行宽是否等于冻结的维度、`reserve_traversal` 是否成功。随后它把 `context` 里六项遥测（访问数、距离数、两种精修距离数、重开数、饱和游走数）快照下来，用于返回时算出本次批次的增量。此时一个 ID 都还没发放，任何失败都只是返回一个带当前 `size()` 的错误状态，索引完全没变。

### 第二步：claim 预留整批容量

`claim(count)` 通过 `last_allocated_id_` 的原子加法预留 `count` 行，返回 `capacity_claim_t`。这个对象持有行数与基址，析构时若没被消费就把计数减回去。预留阶段的关键性质是：拒绝发生在发放之前，所以失败批次不会让发放器出现「发了 ID 却没有行」的洞。若这一步返回 `overflow_k`，整批直接退出，调用方的输入向量与键一个都没被动过。

### 第三步：一次原子发放整段 ID

进入内部 `insert(capacity_claim_t&&, ...)` 后，空 claim 直接成功（空批的 first ID 同时也是下一段的起点，不能让它占一个轮次）。非空批调 `dispense_`：一次 `fetch_add_if_at_most(rows, node_id_unknown_k, acq_rel)` 拿到连续范围 `[first, first+rows)`。若发放器被 `close_` 关成哨兵——比如 `refine` 或 `load` 正在持有它——这次加法被拒，返回 `contended_k`，claim 保持完整、由析构归还。发放成功的那一瞬间，这段 ID 已经记账到发放器上，本线程从此负有把它们全部发布的责任。

### 第四步：逐条写键与接线，但不发布

对范围里的每个 `new_node_id`，代码算出它在批内的行号 `row = new_node_id - range.first`，把 ID 回填到 `assigned_ids[row]`（若调用方要），调 `keyed_.assign(new_node_id, keys[row])` 写键列，再调 `wire_`。`wire_` 内部先清空游走暂存，导入向量行、算范数、写入向量与范数列，然后 `search_around` 找候选，再 `select_diverse` 选邻居，把邻居写进 slot 1..，最后 `unlock` 首槽并 `back_link_neighbors` 补反向边。注意这一整步里没有一次水印写入——节点虽然邻居已写好、首槽已解锁，但水印没过，读者按快照边界仍看不到它。

### 第五步：接线时的游走可以降级但不能失败

`wire_` 里的 `search_around` 若返回失败（例如暂存被拒），代码 `++context.saturated_walks; break`，退出等待循环。接下来照常用已有的候选选邻居、写行、解锁、发布。也就是说，接线阶段不存在「放弃这条 ID」的分支：节点以更少的邻居发布，遥测如实记录。这正是「发放后不可失败」的兑现方式——把可能的失败转成可降级的邻居质量，而不是转成错误状态。反向链接 `back_link_neighbors` 也在这一步完成，注释强调「once it publishes, no thread edits a published row on its behalf」，即发布之后不再有线程替这条节点改邻居，快照的安定探测才有依据。

### 第六步：等轮不持锁

`await_turn_(range)` 只做一件事：反复 acquire 加载 `last_visible_id_`，当它不等于 `range.first` 时调 `wait_type_(&last_visible_id_, watermark, 0u, wait_uncapped_t{})` 等待。注释明确「Holds no lock while waiting」，且用无上限等待——每个前序批次的发布存储都会唤醒它重新检查。它等的是「水印已经走到本批首 ID」这个事实，而不是一把锁；因此等待期间它不阻塞任何写者，也不占用任何邻居表的锁。这个设计让大批次不会把锁传给别人。

### 第七步：发布是一次 store 加一次键表填入

轮次到了之后，代码先 `keyed_.publish(range)` 把整段范围的键填进多重映射，再 `publish_(range)` 对 `last_visible_id_` 做一次 `store(range.bound, memory_order_release)`。顺序很讲究：键必须先于水印可见，否则读者按水印找到一个节点却查不到它的键。填键本身没有读改写——本批轮次的持有者是键表唯一的写者，旁边的写者填的是别的节点。发布则是最省的一步：一次 release 存储把水印从 `first` 推到 `bound`，整批同时可见。

### 第八步：返回时按增量报告遥测

入口最后把当前遥测减去快照值，填进 `insert_result_t`：`new_size` 是发布后的 `size()`，`visited_members`、`computed_distances`、`computed_distances_in_refines`、`computed_distances_in_reverse_refines`、`restarts`、`saturated_walks` 都是本次批次的份额。结构注释写着「a batch is atomic，so a failed status leaves no partial count to report」——因为批次要么整批发布要么发放前失败，遥测增量天然也是原子的，不会出现「报了半批的距离数」。

### 第九步：关闭与重开发放器

`close_()` 在一次比较交换里，仅当水印等于发放器当前值时把发放器关成哨兵；它有未发布的 ID 时比较交换失败，返回 `contended_k`。`reopen_()` 反过来，只在发放器是哨兵时把它重开到当前水印，跨过加载期间已发布的那些行。这两个操作让 `refine` 与 `load` 能在「没有在途批次」的窗口里独占索引：关着的发放器拒绝一切新批次，而 `settled_()` 用「发放器是哨兵或等于 size」判断索引是否安静。

### 第十步：加载路径复用同一发布原语

`load_plan_t::finish()` 展示了同一套水印机制的另一面：所有加载任务跑完后，它先确认 `covered == rows`，再把发放器从 `base` 比较交换到 `base + rows`，最后 `last_visible_id_.store(base + rows, release)`。也就是说，加载一批节点与插入一批节点共用「CAS 发放器 + release 推水印」的提交点，只是加载预先知道基址。这让加载后的可见性与插入后的可见性对读者完全一致。

### 第十一步：清空把水印整体归零

`forget_(visible)` 是事务的反面：它把 `last_visible_id_` 存 0、清空键表、把发放器从 `visible` 比较交换回 0、把邻居行整段填回哨兵、把容量还回空闲表。注释强调「No claim may start meanwhile」——清空期间不能有批次在途，正在走的查询或查找读到的是已失效存储，靠调用方的 epoch 丢弃。把水印一次归零而不是逐条删除，保证了清空对读者也是原子的。

### 第十二步：为什么大批会挡住小批

等轮是按发放顺序的：一批拿到 `[first, bound)`，必须等水印走到 `first` 才发布。若前面有一个大批正在接线，后面发放的小批就得在 `await_turn_` 里等它整批完成。这不是死锁，而是「可见前缀无洞」的直接代价——如果允许小批越过大批先发布，水印就会跳到小批的 `bound`，把大批的中间 ID 错误地纳入可见范围。时间线图上能清楚看到：两批的接线阶段可以重叠，但发布阶段严格串行。

<figure class="wiki-viz" data-viz="usearch-batch-tx-turns" data-kind="timeline-gantt" data-title="两个线程各插一批时等轮的时间轴"></figure>

## 一次操作里数据怎么变

以线程 A 插 3 条（键 k1,k2,k3）、线程 B 随后插 2 条（键 k4,k5）为例，假设初始水印与发放器都是 10：

| 步 | 线程 | 动作 | 水印 | 发放器 | 读者能看到 |
|---|---|---|---|---|---|
| 0 | — | 初始 | 10 | 10 | 节点 0–9 |
| 1 | A | `claim(3)`，分配计数 10→13 | 10 | 10 | 节点 0–9 |
| 2 | A | `dispense_` 一次加 3，拿 [10,13) | 10 | 13 | 节点 0–9（13–15 还没发） |
| 3 | B | `claim(2)`，`dispense_` 拿 [13,15) | 10 | 15 | 节点 0–9 |
| 4 | A | `wire_`(10)、`wire_`(11)、`wire_`(12) | 10 | 15 | 节点 0–9（10–12 邻居已写但首槽之外不可见） |
| 5 | A | `await_turn_` 发现水印=10=first，直接过 | 10 | 15 | 节点 0–9 |
| 6 | A | `keyed_.publish([10,13))`，`publish_` 存 13 | 13 | 15 | 节点 0–12 |
| 7 | B | `await_turn_` 发现水印 13≠13？否，等于 first=13，过 | 13 | 15 | 节点 0–12 |
| 8 | B | `keyed_.publish([13,15))`，`publish_` 存 15 | 15 | 15 | 节点 0–14 |

关键在第 4 步：A 已经把节点 10–12 的邻居与首槽写好，但水印还是 10，读者按 `size()` 只认 0–9，绝不会看到半接好的节点。第 6 步一次 store 让三条同时出现。若 A 在第 4 步游走饱和，节点 12 会带更少邻居发布——这是降级，不是失败，`assigned_ids` 依旧回填、键依旧可查。

还要注意第 3 步到第 4 步之间的顺序：B 虽然先发放了 ID，但它没有抢到第一个轮次。轮次严格按发放先后，而不是按接线快慢。B 先接完线也不能先发布，否则水印会一次跳到 15，把 A 还没接好的节点 11、12 错误纳入可见范围。这正是「按序等轮」不可省略的原因——发放顺序就是提交顺序，两者必须一致。

读者在整个过程中只看到两次状态变化：第 6 步从「0–9 可见」变成「0–12 可见」，第 8 步再变成「0–14 可见」。它永远看不到「0–12 可见但节点 13 已发放」这样的中间事实，因为水印这个字段里根本没有表达它的办法。可见性被压缩成一个整数之后，一致切面就免费得到了——读者不需要知道有几批在途、谁先谁后，只要读一次水印就够了。

### 若发放器被关上

假设在第 2 步之前 `refine` 调了 `close_()`，把发放器从 10 关成哨兵。A 的 `dispense_` 比较发现发放器是哨兵，一次就返回 `contended_k`，claim 由析构把分配计数减回 10。A 的键与向量一个字节都没写，调用方收到的错误状态里 `new_size` 还是 10。等 `refine` 结束调 `reopen_()`，发放器从哨兵重开到水印 10，下一批可以正常发放。

### 遥测增量怎么算

A 批返回时，`new_size = 13`；若批内一次游走因为暂存不足提前终止，`saturated_walks` 增 1；`computed_distances_in_refines` 记下选邻居花的距离数。这些数都是「当前 context 值减去入口快照」得到的差值。因为批次原子，这些差值要么完整属于这一批，要么这一批压根没发放、差值全零。

## 关键取舍

**整批原子 vs 单条快。** 等轮让小批可能被前面的大批挡住，换来的是可见前缀无洞、读者永远看到整批。对「写多读少、批次很大」的负载这很划算；对「大量小批并发、延迟敏感」的负载，前一批的接线时间会直接加到后一批的等待上。

**发放后不可失败 vs 邻居质量。** 所有易失败操作被挪到发放前，发放后只保留可降级路径。节点可能因游走饱和而带更少邻居发布，但绝不会出现「发了 ID 却没人发布」的空洞。正确性优先于图质量，图质量可以靠后续 `refine` 补。

**一次 store 发布 vs 逐条可见。** 水印是一枚原子字，发布是一次 release 存储，读者一次 acquire 加载就拿到边界。代价是发布必须严格按发放顺序，不能让后面的批次抢先可见。

**键先于水印填表 vs 水印先动。** 若先推水印再填键，读者会按水印找到节点却查不到键。源码选择先 `keyed_.publish` 再 `publish_`，用顺序换一致性，没有额外加锁。

## 边界与常见误解

**误解一：以为一批发布后每个节点都满邻居。** 不是。游走饱和时节点以更少邻居发布，`saturated_walks` 记录这件事。批次原子性保证的是可见性，不是图质量。

**误解二：以为 `wire_` 写首槽时用了锁所以节点已发布。** 首槽解锁只是让邻居表可被读，可见性由 `last_visible_id_` 决定。首槽非哨兵但水印没过，读者仍看不到这个节点。

**误解三：以为 `await_turn_` 拿了一把全局锁。** 它拿的是水印的当前值，等待期间不持任何锁，靠前序批次的发布存储唤醒。等待的是事实，不是锁。

**误解四：以为发放失败会泄漏已分配的行。** 不会。`dispense_` 失败时 claim 没被消费，由 `capacity_claim_t` 析构用原子减法归还；键与向量都还没写。

**误解五：以为 `assigned_ids` 在失败时也被回填。** 回填发生在发放成功之后的逐条循环里；发放失败时整段没进去，`assigned_ids` 不变。

**误解六：以为 `keyed_.assign` 就是发布。** `assign` 只写键列，`publish` 才把键插进可查的多重映射。两者分处水印前后，顺序不可颠倒。

**误解七：以为空批次也会占一个轮次。** 不会。内部 `insert` 对空 claim 直接返回成功，注释说明空批的 first ID 同时也是下一段的起点，若让它等轮会造成虚假阻塞。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/usearch/dense/ram_index.hpp` | `insert` | 批量入口：校验、预留、发放、接线、发布 |
| `include/usearch/dense/ram_index.hpp` | `claim` / `capacity_claim_t` | 整批容量预留与失败归还 |
| `include/usearch/dense/ram_index.hpp` | `dispense_` | 一次原子发放连续 ID 范围 |
| `include/usearch/dense/ram_index.hpp` | `wire_` | 逐条写向量、选邻居、解锁首槽、反连 |
| `include/usearch/dense/ram_index.hpp` | `await_turn_` / `publish_` | 等轮与一次 release 推水印 |
| `include/usearch/utilities/ram_tables.hpp` | `keyed_nodes` / `publish` | 键在水印前填入可查映射 |
| `verification/watermark_turn.pml` | `take_turn` | 等轮再发布的协议模型 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`dense/ram_index.hpp` 中 `dispense_`、`wire_`、`await_turn_` 与 `publish_` 的原始实现。
- [USearch 并发调用说明](https://github.com/unum-cloud/usearch/blob/main/include/usearch/README.md)：批次原子性与同步契约的官方描述。
- [USearch 验证模型](https://github.com/unum-cloud/usearch/tree/main/verification)：`watermark_turn.pml` 等 Promela 协议模型。
- [HNSW 论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：图索引插入时选邻居与反连的背景。

## 与主核 / AI 的关系

主核的事务也要解决「一批写入对读者不可分割」，但用的是日志与提交记录；对照这一页，五条工程启示：

1. **把可见性收敛到一个字段。** 一枚水印原子字比一张逐条标志表更好验证、更好读取。任何批量系统都该问：能否把「哪些已提交」压成单个边界。
2. **失败点前移。** 所有会失败的操作放在不可观测阶段，发放之后只留可降级路径。这样错误状态与「半提交」不会同时出现。
3. **提交点是一次写。** `publish_` 的单次 release 存储让整批同时可见，比逐条置位更难出错。提交越收敛，越容易证明正确性。
4. **等轮不持锁。** 等待事实而非持有锁，让等待期间不阻塞别人；代价是后来的大批可能被前批挡住，这个取舍要按负载评估。
5. **协议要能用模型验证。** usearch 把水印轮次抽成 Promela 模型单独验证，这种「关键并发协议配可穷举模型」的做法值得借鉴。

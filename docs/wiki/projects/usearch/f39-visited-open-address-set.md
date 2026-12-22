---
project: usearch
feature: visited-open-address-set
title: 已访问集合：每线程开放的哈希集
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/ram_index.hpp
    symbols: [traversal_context, visited_set_t, visited, visits_kit_t, search_around, wire_, search_below_, reserve_queues_, reserve_neighbors]
  - path: include/usearch/utilities/ram_tables.hpp
    symbols: [growing_hash_set, unused_hash_slot_value, serial_visits_hash_set_kit_t, membership_t, slots_for, memory_usage, clear, reserve, contains, insert]
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [u32_skylake_visits_hash_set_kit_t, visits_hash_set_ladder]
  - path: src/dense_kits.hpp
    symbols: [visits_kit_of]
---

# 已访问集合：每线程开放的哈希集

## 先讲个场景

一个查询线程正沿邻居表展开下一跳。路径会从节点 A 进入节点 B，再沿着 B 的邻居绕回 A。节点 A 若没有“已经访问”的记录，它又会被评分、进入候选甚至再次被展开；路径越长，近缘节点重复得越频繁，宝贵的距离计算就花在了重复邻居上。但是沿整个索引构造 NVIDIA 或 ARM 机器通用的一张稠密位图，又必须按节点总数预先占位；并发查询如果共同涂改这样一块布尔数据，不同核心写入同一个字节或相邻格，还可能使彼此无故等待。稠密 RAM 索引因此把记忆放在查询当下所持的 `traversal_context` 里，其中 `visited` 是只为已遇到的几个 ID 开放的 `growing_hash_set`。它有一个严格的预留契约：余量不够就返回失败，不能借本次插入悄悄换表。下文沿着一个查询帧的记忆讲它能记住什么，以及哪些状态绝不能跨查询混用。

<figure class="wiki-viz" data-viz="usearch-f39-visited-table" data-kind="struct-layout" data-title="growing_hash_set：连续槽数组、计数内存和全一结束标记"></figure>

## 一句话职责

`growing_hash_set` 为一次遍历提供成员测试与插入：槽数组以全一的 `unused_hash_slot_value` 表示空位，按容量减一做位置掩码并经线性探测解决冲突。`reserve` 按阈值申请新数组并重新散列；`clear` 将数组填全一并归零计数。`traversal_context` 保存 `visited` 的实例和它所用的分配器，`search_around` 在成员标记之前先预留，并把一批满四路或不足四路的邻接候选写进成员表。这个结构不负责图快照，不负责候选排序，也不承诺多线程共享同一张表时的无锁正确性。

## 机制是什么

### 记忆随查询走，而索引仍可共享

`ram_index` 的可变 `search_around` 接收 `traversal_context_t& context`。它的 `results`、`frontier`、`ahead` 和 `visited` 都来自这个调用上下文的若干成员；邻居资源则仍由索引统一拥有。查询可以在多个线程各带一个上下文，读取同一份发布的向量和边表。`visited` 不是写入一个公开的“此节点已被查询”的状态；它只在当前这次搜索、这个上下文内决定是否还要重新给该 ID 评分。`traversal_context` 拥有的是可复用的工作集，而不是每次查询都要向索引挂一个持久结构。

### 哈希表本身没有内部锁或原子协议

`growing_hash_set` 在 `utilities/ram_tables.hpp`；无需与 `neighbors_ref` 首槽、图的容量分配器或键查找的多块哈希表混在一起。它的成员更新的是一块字节分配器背书的 `element_t* slots_`。查重以 `contains` 或 `insert` 直接获取槽指针、比较、写回。这不是一个多写者竞争的哈希表；每个调用者若没有独占使用权，就需在外面另做串行化，不能把“每线程各开一张表”理解为表内内置了跨线程锁。

### 固定预留换来可终止探查

全一永远不可作为成员。成员检查或插入时，遍历在第一个空槽前必然能停；若表真被填满而查找不存在的 ID，就会持续巡视。`slots_for(capacity)` 以 `ceil2(capacity * 5u / 3u)` 计算槽数，即是在元素数之上乘五再除三，给实际占用留余量。运行时一次 `reserve` 用同样公式设置有效容纳量门槛；其避免的是搜索中碰到过密表或满表，而不是一上来把每个槽填满。成员数只是标称，散列和探测路径还会决定何时撞到空槽。

## 数据结构长什么样

设节点的整数类型和散列函数是模板参数。`growing_hash_set<element_type_, hasher_type_, allocator_type_, hash_set_kit_type_>` 的字段没有被封装成每槽一个节点对象，而是散列位置直接映射到连续槽数组的整数。以下是逻辑形态，不是带偏移的 ABI 契约：

```cpp
element_t* slots_;       // 原始数组的地址，全部位为一的槽是未占用
std::size_t capacity_;   // 数组槽数，非零时为二的幂
std::size_t count_;      // 当前已占用的槽数，没有墓碑计数
hasher_t hasher_;
allocator_t allocator_;  // 字节分配器；回收时需要原槽数
```

令 `U` 为全一值。表中以 `[U, 42, U, 9, U, U, 67, U]` 为例，若某个 key 的哈希把首选槽定在第三位，它被插入后就是 `9`，再次查找只需从第三位继续并比较；无需当节点 ID 是 `9` 时再额外找一条“已访问位图”。若目标本来已存，`insert` 返 `membership_t::present_k`，不增 `count_`；若写入新槽则返 `absent_k` 并加一。增量批量时返回 `u64_t` 掩码，按 `batch_size_` 逐位对应，仅对新加入的批次元素置位；未命中的“已在集合里”是正常答案，不是 `status_t` 错误。

`hash_set_kit_t` 决定 `locate_slot` 如何从 `slots` 寻槽。本文所举的“内部没有锁”指类里的探测和写槽语句确实是直接访问，不是并发接口的许可。每个上下文都有自己的哈希表地址和 `count_`；即便多线程读的是同一份图，它们也不共享这个表对象。`hasher_` 属于表，不能由它返回的同一首选槽推导对不同查询各自一致的时间安排；实际插入轨迹取决于各自走了哪些节点。`allocator_` 也随表保存，若上下文被移走，指向原始槽的局部 stash 并不能据其内容和容量推断为另一张表的所有权，只应在它自己的有效角色内使用。

掩码的原理写在散列位置与容量之间，先看同表如何分布，再看它如何与结果缓冲配合。

<figure class="wiki-viz" data-viz="usearch-f39-reserved-table" data-kind="array-segments" data-title="reserve 前后八槽与十六槽的成员、空槽与迁移示意"></figure>

逐槽存储的是整数形态的节点 ID，不带权重、距离、有效标记或前序位置。`count_` 的修改只保证成员存在与否，不顺便修复或重排候选的优先队列；`results`、`frontier` 与 `ahead` 各有自己的顺序与容量。因此在对上图的示例进行阅读时，不要把槽顺序误认为下一个被展开的顺序，也不要把表中存在的项都当成最终返回的近邻。哈希表只是过滤要进入路图的候选；邻居距离与结果预算仍会决定条目最终在哪些容器中留下。

`slots_for` 只做计算，不因调用就分配：`capacity = 0` 得零，小容量会落到较大的最小二次幂。对 `capacity = 1`，按公式要 2 个槽；`capacity = 2` 时，结果 4；`capacity = 4` 时，结果 8；`capacity = 8` 时，上取幂为 16。若需求只剩一格空槽，也并不存在可删除标记的压缩法则；源码不设 `erase`，只支持整表 `clear`。分配字节数通过 `sizeof(element_t)` 由元素类型算得，不能把原始位数乘以 `sizeof(u64_t)`：这个名称来自位集合概念，实际成员是 ID 数组。数组中槽从零编号，逻辑偏移按 ID 位宽而非字长格子数计算；图里标的 U 只用来表示值域极值。预留时公式与槽数不一定是同一个“剩余空位”数：例如预留 8 个项，数组有 16 槽，阈值上限仍由插入断言校验。`memory_usage` 的无参形式返回 `capacity_ * sizeof(element_t)`，不去掉空槽；按元素数估算的静态版本以 `slots_for` 乘宽度。计数、散列器、分配器都在表对象内，不占数组中的槽；该表不另存 load factor，也没有删除碑。

## 怎么实现的

### 分配器进入上下文，内存容量贯穿整次走图

`traversal_context` 用 `visited_set_t = growing_hash_set<node_id_t, std::hash<node_id_t>, visits_allocator_t, visits_kit_type_>` 构成其 `visited`。模板默认的内存域是字节分配器，可通过上下文的构造参数传入，再转绑给成员字段。图预留队列的 `reserve_queues_` 会把上下文所需缓冲合在一块 `arena_t` 里，哈希槽数组的容量估算也参与其中。因此虽然有散列表，它且不依赖每进一个新节点就 malloc；若上下文或分配器申请不到空间，失败应由上层传播，不能读成“此节点没发现”。表的内存用量用的是容量本身而不是已经占用的项数；只记住少量节点也不自动缩回已经预留的槽数组。

### 一次性算清表宽：为什么不是中途扩容

插入的类注释说：每一次 `insert` 都跟着为同一数量准备的 `reserve`，因此中途不需要 resize，遍历也不至走满一圈。具体流程是先 `reserve(visited.size() + gathered_count)`，成功后才执行插入。`reserve` 把请求量乘五再除三作为计划槽数；若它不大于当前容量，直接成功；否则取二次幂上界，分配、填全一，重新放置旧成员，归还旧数组，再把新指针与容量写回对象。其提交次序在代码中是 `reset` 后赋值，中间不提供对同表并发读的承诺。

若分配没有返回指针，源码返回 `out_of_memory_k`，此时旧数组未被改动。表面上看这种函数名以 `growing` 开头，容易误以为总能扩；这段表实则是“等量预留成功才继续标记”。公开的 `search_around` 看到失败就返回其状态，不在这里继续猜一个空表。例如当前 12 个已记不同节点，当前槽数 32，待标记的一批是 4 个；`(12 + 4) * 5 / 3 = 26`，在 32 槽以内，因此这次无需重散列。若已有 16、再来 8 个，计划到 40，需换成 64 槽。虽然实际已存在节点可能小于 8 个，预留参数用的是 `gathered_count`，不预先计算多少是真正的语法老节点。

### 路径的上游：先攒、再评分，最后标记与入队

`search_around` 进入后清掉工作缓冲，并先准备任务能使用的其他容器容量。它从候选队列取节点、打开其邻接行，随后把未访问且被准入的邻居凑至四路。`visited` 在这段循环里先用于过滤和簇内去重；凑够若干路才发距离计算，并让排序后的候选进入 `results`。满四路时走 `visited.insert(gathered_ids)`，否则对有效前缀逐个插入；若位置 `results.insert` 已装满上限，也只保留能进前沿的前缀，而不是把全过程都塞给候选堆。当前节点已从其他路径反复到达时，`contains` 明确把已记录 ID 挡在评分与再次前沿扩散之外；这样“每个被成功记住的 ID 至多承担一次后续扩展”成为本路径的次数约束。

### 预留失败怎么落地：状态上抛，损失范围按调用而定

`visited.reserve` 返回的状态若失败，`search_around` 直接返回失败，来源是外部可以看见的 `out_of_memory_k`（或所接失败态），并不把它伪装成没有候选。对 `search`，这意味着这次返回可能失败，调用方不要把它当成成功的完整结果。`wire_` 则在已经发完 ID、还要为这个新节点接线的路径上遇到失败的 `search_around`，加 `saturated_walks` 后跳出候选搜索，继续用已取得的较少结果调用选择器，避免领用过的 ID 永远没有发布路。`refine` 等上层也会用其自身的处理边界。因此“预留被拒就不插此批新标记并停止走图”是本循环的核心规则；但不能随意扩写成所有上层 API 都把同一种资源不足包成一个正常空结果。

<figure class="wiki-viz" data-viz="usearch-f39-reserve-fail" data-kind="flow-chart" data-title="标记前预留：接受则批量走自留表，拒绝则不中途扩容"></figure>

### 插入不是“先数再写”，恢复也不是逐项撤销

定位函数在 `slots` 与 `capacity - 1` 上做一次与，将哈希限制到实际使用的低位；随后逐槽比较是否等于待插项或全一空位，空隙时把索引步进 1 再与掩码结合。插入在得到的位上检查是否已有，若有就返回，有空间则写值并 `++count_`。找位与写入不被中间分配打断，也不会把一个半写入的节点压到另一张未完成构建的表里。因为探查在第一个空值即停，不能把任意一处对应值相同当成“已经到达终点”；源码使用统一的 `locate_slot` 路径让放置与搜索一致。连续插入多个节点并发有额外要求；源码没有把该方法当作跨线程自由更新的无锁集合。

<figure class="wiki-viz" data-viz="usearch-f39-visited-access-timeline" data-kind="timeline-gantt" data-title="每个线程自己的开放表，以及错开进入或同时写入的对照"></figure>

### 组扫描：同一张容量表也能换内核查槽

<figure class="wiki-viz" data-viz="usearch-f39-visit-kit-matrix" data-kind="matrix-grid" data-title="默认、受限能力掩码与宽档小表三类调用对应的探查方式"></figure>

稠密模板默认 `visits_kit_type_ = serial_visits_hash_set_kit_t`；`ram_index` 内先将 `visits_kit_t` 定义为该模板参数，再以它实例化 `traversal_context_t`。生产用的多档分发在 [dense_kits.hpp](<D:/opensource-repos/vector/usearch/src/dense_kits.hpp>)：`quads_kit_of`、`tiles_kit_of`、`elementwise_kit_of` 和 `visits_kit_of` 分别从不同阶梯选内核，不会因为距离核是 AVX-512，访问集合就自动获得宽扫描。`visits_hash_set_ladder<numkong_capabilities_of(cpu_class_)>` 用 `highest_kit` 在列表中挑满足能力且已编译的那档，默认串行在首位，具体 Skylake 组扫描只当相应条件成立才可入选。只拥有 AVX2、或其他非 AVX-512 能力位的 CPU 类没有这个档位，仍退回可移植逐槽。

宽档 `locate_slot` 在 `u32_t` 槽中把容量小于十六的情形交给串行实现，避免一整个 512 位加载越出小数组；容量达到十六以上，则首槽从哈希位置掩码后对齐到十六格边界开始。每轮把十六个槽加载进向量，用 `_mm512_cmpeq_epi32_mask` 分别产生相等位与空槽位，有相等则先选相等位，没有则以空位结束；两者都无时步进一个组回绕。这个路径有自己指定的目标域，按 `NUMKONG_TARGET_SKYLAKE` 编译；未编译时同名的备用结构只有能力标记，不会成为可调用 kernel。此宽档的名字明说其扫描面向 `u32_t` 槽，不能把本文通用模板参数直接外推成支持任意位宽的向量比较。

## 一次操作里数据怎么变

以下只考虑表内有足够的预留、其余上下文缓冲区都成功，以及使用串行档，以便把注意力放在槽数组本身。数组的形状、容量的变化与成员数必须一起看：数组是承载 ID 的位置，容量决定探测越过哪一格后需要回绕，计数只报告实际填了几格。每个槽没有自己的锁、年龄计时或版本号，也没有额外的链表头结构。接着把寄存的上下文放回它的调用处，才能知道一次“失败”是走图预留失败，还是仅仅重复看见一枚已访问的节点。

设 `C=8`、槽的更新前内容是 `[U,17,U,U,U,U,5,U]`。新到的 node 42 散列首选槽号是 7：先探七，发现 U，得到放置位置。若散列首选槽号是 4，且四也是 U，就放四；当示例为 `[U,17,U,U,42,U,5,51]`、新到 51 且首选仍四时，四的 42 挡住了它，沿线性探测到五的 U，成为 `[U,17,U,U,42,51,5,U]`，`count_` 再由四到五。可见它遇到空位就停，不跳着找更靠右的空格，也不会从哈希碰撞自动变为树形或开放双散列。

`reserve` 在容量设为十六后，用新数组重新放置所有现有成员，散列规则保持一致。若原表是 `[U,17,U,U,U,U,5,42]`，三枚已存节点分别在新表按相同首格与探测从新槽找位置，它们可能换格，旧位置的指针不能跨这次重分配沿用。`count_` 保持三，容量变为十六；这不是清空重填一遍空表。若本次新内存分配失败，`reserve` 返回失败，旧槽和容量原样保留。`reset` 则在对象析构或成功换绑后处理，会按旧分配器归还旧数组并把指针、容量、项数归零；和保留容量的 `clear` 要分开。

`clear` 仅对 `count_` 非零的表发出 `memset(..., 0xFF, capacity_ * sizeof(element_t))`，再归零计数；无需完成删除协议，因为留存量是这趟查询的已扫节点，重放下一轮路径时不得沿用旧标记。若表已是零项，它不再重填，容量照样保留。再次出发可复用原先的预留范围；`search_below_` 在非空快照上开走前先清掉 `visited`、`frontier` 与 `results`。只有一次成功改变成员时才加计数，重复路由的查重不产生新的计数，因此后续是否预留主要取决于新的一批大小，而不是访问次数。

## 关键取舍

- **每线程的稠密记忆要换成较小的稀疏记忆。** 一张位图处理任意节点 ID 很快，但内存要照全索引的 ID 上限安排；这个哈希集按一次搜索看到了多少节点扩张。小的查询可少写内存，成本是散列、逐槽探测与对节点 ID 的全一排除。图中与游标页的位图已访问并不相同；本结构的按次寿命，和游标跨页保留状态的寿命不是一件事。
- **预留时的浪费是容量的代价。** `5/3` 再上取二次幂会在某些规模留下较大余量；且成功扩表要读旧项、写新槽、再回收。换来的是查重与放置都不必处理扩容重定位带来的瞬态；重复 ID 的到达也能在已预留范围内变成一次命中。负载上限不是只能占满的承诺，使用方需跟着接口契约预留。
- **没有删除和每项 tombstone 是有能力边界的积极取舍。** 因为只增不删，全一既是空槽又是终止标志，读链不必区分“删过但仍要跨过”。若要删单个节点，原本会断开的探测链可能丢掉后面的成员；此时须另建删除算法。整表 `clear` 适合这次路径的重新开始，不适合用来表达“有一个节点被二次访问”。
- **CPU 档改变的是寻槽路径，不是记录的成员语义。** 组宽扫描减少比较指令，和散列表占用大小的状态无关。表布局仍是同一组幂次容量与函数入口；要写硬件相关分支，不能把性能对比写成保证所有型号都某一绝对加速倍数。

## 边界与常见误解

- **“每线程一张”不代表库自动创建线程池或给查询分配线程。** `traversal_context` 是可移动的线程局部缓冲；调用方可以复用，也可以按任务建实例。共享同一对象就不能把它当并发安全的集合。可并行搜索的前提是每张工作表/上下文独立，源图允许这些读者同时访问。
- **最大项数与 `capacity()` 不是同一数。** 若有人把 `capacity_` 读成用户传到 `reserve` 的项数，容易误以为 8 槽的 6 槽预算对应指定 8 个元素后仍有空余。实际上 8 才能容纳 4 个项，16 才能容纳 9 个。源码 `(count+1)*5u/3u <= capacity_` 的断言也说明：填满数组不等于安全点，高占用时，不存在的元素查找仍会打满线性探测。
- **源码说的小表回串行仅适用于特定分档。** 这里的 `u32_skylake_visits_hash_set_kit_t` 在 `NUMKONG_TARGET_SKYLAKE` 打开时提供组扫描，但若 `capacity < 16` 则转交 `serial_visits_hash_set_kit_t`；默认 kit 也是串行逐槽。别把宽档写成对任意元素类型和所有表的通用已访问实现。它是一个具体 AVX-512 扫描 kit，不是把所有 CPU 型号混成一组。
- **原先特定档的组顺序有额外条件。** 组扫描从相应对齐组的成员中依据 key 或空位掩码找；如果出现空值、目标在另一组，它的查找约定和串行简单的“逐槽遇到空就停”不能不加说明地互相替换。`growing_hash_set` 注释明确说放置须沿对应 kit 的规则，`contains`、`insert`、`reserve` 统一走它，因此不应单独改写某一阶段的放置方式。也不能由该注释推出当前文件给所有新档位都做了组顺序改造。
- **全一和“空结果”不相等。** `contains` 对空表可能返回假，极端情况也不能把全一当合法 node ID 放进表；若带进来则没有正常终止。容量零只是尚未 `reserve`，不能直接调用 `insert`；源码前条件有断言。K 个重复 ID 的预留失败，也不能靠插入会去重而把它提前当作已经满足。

## 源码落点

1. [稠密 RAM 索引](<D:/opensource-repos/vector/usearch/include/usearch/dense/ram_index.hpp>)：`traversal_context`、`visited_set_t`、`visited`、`reserve_neighbors`、`reserve_queues_`，以及 `search_around` 的 lookup、预留、成批写入与退出；`wire_` 的异常走向把搜索失败变成未满布线信号。
2. [RAM 集合容器](<D:/opensource-repos/vector/usearch/include/usearch/utilities/ram_tables.hpp>)：`growing_hash_set`、`unused_hash_slot_value`、`membership_t`、串行 `locate_slot`、`slots_for`、`reserve`、`contains`、`insert`、`clear`。注释针对一次遍历稀疏集合，而非持久化索引。
3. [稠密度量内核](<D:/opensource-repos/vector/usearch/include/usearch/dense/ram_metric.hpp>) 的 `u32_skylake_visits_hash_set_kit_t`、`visits_hash_set_ladder` 与 [dense kits](<D:/opensource-repos/vector/usearch/src/dense_kits.hpp>) 的 `visits_kit_of`：能力掩码与扫描 kit 的选择。

## 参考

- [USearch 源码](https://github.com/unum-cloud/usearch)：`utilities/ram_tables.hpp` 的 `growing_hash_set` 契约与行内注释，`dense/ram_index.hpp` 中 `search_around` 的调用是性能路径的第一手依据。
- [HNSW 论文](https://arxiv.org/abs/1603.09320)：关于图遍历及候选集合的论文背景，不把论文中的位图计算方法当作本容器的实现。

## 与主核 / AI 的关系

向量检索中用“已访问”避免重复花掉昂贵的嵌入相似度计算，也避免同一近邻在候选队列里多次扩大。AI 服务可按查询独立缓存，不必给所有访问轨迹造所共享的锁表；但这里真正有价值的不只是把数组改为哈希，而是**先预留、再标记，预留失败时对上层显式留下可解释的后果**。数据库或缓存实现若要每查询热缓冲，值得照抄的也是生命周期和失败契约；不必照抄没有墓碑或并发保护的自由哈希，那些限制要在接进共享执行器时由设计补上。

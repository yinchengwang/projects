---
project: usearch
feature: nvme-index
title: nvme_index：只读图的按块读取
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/nvme_index.hpp
    symbols: [nvme_index, nvme_part_t, view, open_part_, row_offset_, row_length_, walk_shape_, memory_usage]
  - path: include/usearch/utilities/nvme_walks.hpp
    symbols: [nvme_covering_read, nvme_covering_bytes, nvme_begin_call, route_completion_, expand_fetched_row_, advance_walk_, nvme_read_header]
  - path: include/usearch/utilities/nvme_device.hpp
    symbols: [io_request_t, io_completion_t, blocking_files_queue, an_io_queue, file_medium_t]
---

# nvme_index：只读图的按块读取

## 先讲个场景

一千万条向量建成图后，RAM 里约 17 GB 的列（bf16 值列 15.4 GB、u32 邻接 1.3 GB、范数与键）已经装不下第二台机器。把同一份 SafeGraphs 文件直接放在本地 NVMe 上，用 `nvme_index::view` 打开：对象只有几十字节，整个查询的过程中内存在涨的只是少数几个线程的暂存区。每扩展一个节点，读其邻接行的那几块；每评分一个节点，读其值行的那几块并一次算四行。这种“把磁盘当随机访问介质”的读法完全依赖图的特性：邻居在索引中已固定，一次查询是一串强依赖的随机读，吞吐来自多个查询并行，而非单个查询顺序预读整表。这一页从 `dense/nvme_index.hpp` 与 `utilities/nvme_walks.hpp` 出发，解释读哪几行、按什么边界读、为什么内存不是节点数的线性函数。

以 768 维、连接度 32 为例，一行 bf16 向量是 1,536 字节，一行 u32 邻居是 128 字节。内存索引在评分时直接解引用两块数组；磁盘索引却要把指针换成块偏移，把缓存失效换成等待完成。对调用方，两者仍是同一种查询：给一批向量，回各查询的前若干邻居与距离。调用方的批大小、并发度和可接受的尾延迟，必须按后一种成本来安排。

## 一句话职责

`nvme_index` 在一个只读 SafeGraphs part 上执行最佳优先图游走：读图状态只保留列目录与句柄，每次查询按需从块设备取邻接行与值行，每个节点最多读一次邻居、每个被评分节点读一次值行，所有并发由执行器（executor）的线程各自持有的异步队列承担。

## 机制是什么

### 索引是一份冻结的目录

构造函数只存 `kernel_`；`view(path)` 调用 `release()` 后确认内核支持，取一段熵作为 `media_identity_`，再 `open_part_` 打开介质并把头解析进 `nvme_part_t`。对象不存任何列副本、不存节点、不持锁；`memory_usage()` 直接返回 `sizeof(nvme_index)`，注释写明“与节点数无关”。一段介质被打开后，`medium_` 持有文件描述符（或 SPDK 命名空间句柄）以及 `block_bytes`。另外 `nvme_indexes` 目录类型管理多片，本页只讲单片 `nvme_index` 的查询引擎。

### 行是从列偏移算出来的

`nvme_part_t` 里只有 3 个 `u64_t` 列起点与各行的字节数。`row_offset_(part, purpose, flight)` 把节点号直接拼成列内位置：`score_k` 是 `values_begin + node * value_row_bytes`，`expand_k` 是 `neighbors_begin + node * connectivity * sizeof(node_id_t)`，键读是 `keys_begin + node * key_row_bytes`。行没有变长，也不需索引跳跃表：乘以固定 stride 就到了，这就是“固定宽度列”的用途。`row_length_` 给出对应长度，邻居是 `connectivity × 4`，值是 `value_row_bytes`。

### 读取单位是设备块

`nvme_covering_read(begin, bytes, block_bytes, medium, buffer, context)` 返回一个 `io_request_t`：起点是 `begin − begin % block_bytes`，终点是向上取整到块边界。于是即使只要 60 字节的值行，若是从块内偏移 20 开始，也要读覆盖它的两个整块；`nvme_covering_bytes` 给出任何对齐下最坏情况下的取整宽度，用于确定暂存缓冲的大小。所有读请求都经过同一个公式，没有直读小段。

## 数据结构长什么样

`io_request_t` 是 32 字节的平凡可拷贝结构体：`u64_t offset`（介质上的块对齐起点）、`u32_t length`（按块取整的字节数，受 `io_max_length_k` 限制）、`io_medium_id_t medium`（已注册介质下标）、`io_buffer_id_t buffer`（暂存缓冲下标）、`u64_t context`（原样回来的凭据）。它不含指针也不含缓冲区地址，地址由队列把缓冲编号映射出来。`io_completion_t` 是回执：`buffer`、有符号 `i32_t result`（传输字节数或负 errno）与 `u64_t context`。

`nvme_part_t` 同样紧凑：节点数、维度、连接度、键行字节、值行字节五个 `u32_t`，一个 `u8_t` `key_dtype`，三个 `u64_t` 起始位置（keys/values/neighbors，`keys_begin` 等）。它没有范数起点，因为查询从不从盘上取范数；到达一整行值后由 `norms_` 按 `quads_kit_t` 现算（只有非点积核或补偿点积核需要范数，纯点积 `stores_norms_` 返回假、整行不算范数）。

执行侧的 `walk_t` 是每个游走的可变状态：`results`（`sorted_buffer<scored_node_t>` 升序最佳候选）、`admitted`（只有谓词路径用的准入集）、`frontier`（`max_heap_dary<8>` 八叉堆，按距离取最远用于剪枝）、`visited`（`growing_hash_set<node_id_t>` 精确记录已排队的编号）、`staged`（最多 `quad_lanes_k` 条已到达、尚未评分的 flight 编号）、阶段与重启计数。`nvme_flight` 描述一次飞行：归属于哪个游走、节点号、位于某个跳槽、还差几个读、用途 `nvme_purpose_t`（score/expand/key/confirm）。`schedule` 容器如 `nvme_queue_sizes_t` 给三类数组的初始容量：results=expansion、frontier=expansion+connectivity、visited=expansion×connectivity。

暂存缓冲由执行器按 `walk_shape_` 切分。它先对每个 part、每个行种类求 `nvme_covering_bytes(len, block)` 的最大值作为单缓冲字节 `staging_bytes_`。`walk_shape_` 由 `nvme_first_hop`（`max(landmark 数, connectivity+1)`）、`buffers_per_flight`（带键评分时为 2）、查询每线程槽位等算出缓冲总数与每个线程的 scratch。`nvme_begin_call` 让执行器增长到所需队列深度、预留暂存、注册介质，随后才启动游走。可见共享状态留在索引，所有可变状态归调用线程。

把对象按“谁拥有”再摊开看：索引拥有内核种类、介质、熵标识与 `nvme_part_t` 参数；执行器拥有线程池、每线程队列和可反复切出等步长缓冲区的 `io_buffers`；两者都不拥有按节点的表。一次查询的 `nvme_walk_payload` 把游走、节点号与距离绑在一起，供谓词或折叠回填写入准入集。临时容量有界：`sorted_buffer` 的上界是扩展因子；`max_heap_dary` 初始给扩展因子加连接度；`growing_hash_set` 从候选数起按需倍增。其中 `sorted_buffer` 的上界是扩展因子。一次搜索的形状既取决于图（连接度、块大小），又取决于批次（查询数、线程数、队列深度、扩展因子），这正是目录字节保持不变而暂存随调用变化的原因。`io_buffers` 还要求 4096 字节的页对齐，比服务器的 512 字节块更严格，保证单个缓冲不会横跨两个页。

<figure class="wiki-viz" data-viz="usearch-f60-cache-hierarchy" data-kind="cache-hierarchy" data-title="常驻的是偏移目录，行按块从介质进来"></figure>

## 怎么实现的

### view 只读一遍头

`view` 调 `open_part_`，默认构造文件介质（direct I/O 被拒时退回 buffered）；`read_part_` 调用 `nvme_read_header` 做块对齐的阻塞读，以 `safegraphs_persisted_part` 解析列并检查 metric。`part_of_columns_` 只接受值列标量类型恰为模板参数、邻居为 `u32_t`、键单偏移可拓宽到 key 类型，然后记录节点数、维度和三个偏移。没有预热向量，没有建立邻接缓存，不存在 `load` 到堆上的成员。文件之后要保持只读稳定。

### 介质知道自己有多粗

`file_medium_t` 打开时探测 `block_bytes`：`direct_offset_alignment_` 取文件系统上的 direct I/O 偏移对齐，取不到时用块设备队列的 `logical_block_bytes`，还拿不到就用缺省 512。队列与走代码只通过 `block_bytes_of(medium)` 取这个粒度，不把它写死。设备后端（例如和 `linux_uring_nvme_queue` 配合的命名空间）的块大小同样经 `block_bytes_of` 暴露，值可以为 4 KiB 而不是 512。本页所有公式以 `B` 代指该值。

### covering read 两头都要取整

`nvme_covering_read` 的起点向下、终点向上取整，于是 `(offset, length)` 必为整块。设备返回的 `result` 是提交的整块数；`route_completion_` 检查它至少覆盖到行结束：`needed = row_begin % B + row_length`。若不可见的位置在行之前是补读的块内容，不参与评分。邻居行取到后 `fetched_row_` 回到有效起点：缓冲地址加 `begin % B`。一次读永远不超过暂存缓冲宽度，否则构造阶段已经据最宽行拒绝；`io_max_length_k` 限制在完成结果的 i32 计数内。

### 一个请求从一个 flight 到一个完成

细节上，`issue_row_read_`（在一次 expand、score 或 key 读时被调用）用 `row_begin_` 和 `row_length_` 组出覆盖读，记到 `backlog_` 并把 `neighbor_reads`/`value_reads`/`key_reads` 计数加一；`enqueue_backlog_` 把请求推入队列，`overflow_k` 且已有在飞就暂留，之后完成的同一个线程再推。`route_completion_` 定位 flight：缓冲下标对飞行数取模（带键的评分占两个缓冲，另一缓冲给键）；检查结果足够后递减 `reads_left`，到零时分派：评分飞行把位置入 `staged`，满四补尾后 `score_staged_`；扩展飞行直接 `expand_fetched_row_`；键读把存储键拓宽成输出类型后 `resolve_output_key`；种子确认飞行校验键提示。

### 评分在到达之后才发生

一次四行评分走 `score_staged_`，不足四行时补零或重复零通道，只让真实通道参与结果。行值到达后由 `norms_` 重算范数（需要时常量点积核不重算），四路一起经 NumKong 内核评分；之后由查询类型决定是否折叠成距离、做准入或谓词，最后 `rank_` 以扩展因子做插入。`expand_fetched_row_` 在阶段允许展开时把邻居按 `u32_t` 连续读出，逐个跳过越界哨兵与已访问节点，为每个新的邻居 `issue_score_` 并增加同一跳的待完成计数。节点访问计数 `visited_members` 只在弹出供扩展时增长，不包含只被评分未扩展的邻居。

<figure class="wiki-viz" data-viz="usearch-f60-expand-score-flow" data-kind="flow-chart" data-title="扩展读邻居行、评分读值行：各按一块边界取整"></figure>

### 队列深度决定能有多少并行读

`nvme_call_depth` 首先看执行器是否显式固定深度，否则据介质块队列的 `nr_requests`、设备队列数与每线程分配估算可承受的深度，最后退到最宽行决定的 `nvme_first_hop`。`walk_shape_` 里 `queries_per_thread = min(max(1, depth / hop_depth), max(1, ceil(queries/threads)))`，即先尽量让一个线程同时推进多个查询；剩余深度再划分为一条游走能同时飞几个跳。查询多的批次与只查一条的批次形状不同：前者每游走一跳到两跳，后者可以把整个 queue depth 用在一串预取上。

### 单跳内重叠的是兄弟节点，路线上仍是串行

同一节点展开后，邻居的**值行**读互不依赖，可并发。下一个被展开的节点却取决于对当前 arrived 行的评分，必须先拿到值行、算分再弹堆。因此在 `advance_walk_` 中，释放扩展飞行后仅在候选集不满时检查是否重开；从堆顶取节点时若停止候选集已满且堆顶距离不优于其最差者，立即结束。`nvme_first_hop` 取 `max(landmarks, connectivity + 1)` 表示一次展开加它的所有邻居形成第一个 hop。短批次如果某个游走先耗尽，空出的 flight 槽可被其它游走使用，`hop_slots` 与 `walk_flights` 正是为此在形状里算出。

### 预取与重种子是为单个查询服务的

`advance_walk_` 在空闲槽中按候选分数继续发出扩展，直至达到停止半径；`seed_landmarks_` 在特定情况（如初始或提前耗尽）发一次批量标志节点评分读。读出结点后 `rank_` 把这些结点加入 frontier，每颗种子都评分。若某轮 frontier 在结果未填满时清空，游走会重种子（`restarts`）而不是结束，因为图可能不连通或种子走向局部。可选 `hold_keys` 让 目录类使用带键的查询：选择 hint 的种子先用 key 列确认，未确认的丢弃再重种子；一次带键评分要带第二个缓冲取键到 `resolve_output_key`。这条路径不改变读块规则，只是多读一行键。

<figure class="wiki-viz" data-viz="usearch-f60-read-trace" data-kind="trace-path" data-title="一次查询的按块读轨迹：种子评分 → 展开 → 邻居评分 → 停止"></figure>

### 错误与队列回收

任何读请求若 `result < 0` 或不足 `needed`，当前线程立即 `fail(io_k)`。`enqueue_backlog_` 若遇 `overflow_k` 但无请求在飞则降为 `io_k`，避免永远等不到交付的死等。一个线程失败后 `failure` 让其它线程不再 primer，搜索返回前 `nvme_call` 释放认领并把暂存归还；已提交的读必须收完才能让缓冲复用（`io_wait_t::blocking_k` 的约定）。任何 throw 都不必出现在这些路径上，因为所有函数都标 `noexcept`，失败用状态码传。

### 批量与每查询独占的形状

`search` 接 `queries` 批、输出用 `node_ids`、`distances`、`counts` 的 `nk::matrix_span`。每次调用的 `executor` 被独占（`claim` 之类），所以同一执行器不能同时跑两个搜索；多个线程执行器各建一队列、各自从 `queries_count` 原子领取 query，避免锁共享。查询按对应的 `node_search_query` 类型走 `walk_queries_`：`queries_count==0` 直接成功，`parts.empty()` 报 `uninitialized_k`；`expansion_factor==0` 时采用 `2×connectivity` 的默认值。这些门控都在安排形状之前。

## 一次操作里数据怎么变

以一次从主机内存开始的单条查询为例，图上的一行是一个节点。首先，`view` 后对象只有 `part_` 与打开的 `medium_`，查询输入里只有查询向量；`walk_queries_` 计算深度与形状，再由 `nvme_begin_call` 让执行器把队列增大到所需深度，按 `staging_bytes_` 分配暂存，并注册介质身份。随后，初始种子（随机或提示节点）各自发一次值行覆盖读。此阶段不读邻居，只有值行从盘到暂存、由 `norms_` 算范数并评分进堆。接着，从堆中弹出最近的节点，生成覆盖其邻接行的读请求；完成时从缓冲按偏移取 u32 列表，剔除序号大于等于节点数或已经 `visited` 者，每个剩余邻居发一个值行覆盖读。读回的飞行四个一组评分，进入候选集合。收尾时，停止条件（停止候选集满、堆顶比其最差距离更远，或堆空但有重种子尝试）成立后结束，结果数组被写回调用方；`nvme_call` 析构解除执行器占用。之后的查询可复用同一个对象与执行器：索引目录未变，队列已按上一次形状保留，新的 `walk_queries_` 只需重新计算形状和预约暂存，不需要再读头。整个过程中索引目录和介质块大小不变，变化只出现在三处：设备队列里排队的请求、每线程的暂存区、后端真正服务到的磁盘行位置。

若把查询改成一批吞吐导向的请求，过程仍是同样的四段，只是形状不同：`queries_per_thread` 把可用深度先分给多个查询，使每个游走只走一到两跳；不同查询在种子与扩展阶段的读请求轮流填入同一队列，完成时各自回到所属游走的 `staged`。当批次里剩余查询不足线程数的整数倍时，有的线程槽位空闲，预留给它的飞行槽可被其他游走使用（`hop_slots`）；查询不会为了填满深度而多读超出停止半径的节点。

## 关键取舍

它以 CPU 等待换内存和容量：每行要用一次设备读取代替内存解引用，而且是按块价（可能读到无关对齐填充）计费；换来的是在低成本高频读的介质上直接处理比内存大得多的只读图。每个读请求不再分别带地址，只持缓冲号；代价是所有实现必须持有一致的暂存池寿命与完成计数。先在一跳内并行所有未访问邻居的值行、再按半径弹堆，使得单查询在延迟受限于依赖链时依然用满队列；但这也要求候选取舍更保守，防止多读的邻居带来的分数干扰停止条件。

`walk_shape_` 把深度优先分给查询口位，而非无限预取同一查询的所有跳：等待 op 数越大，每查询的读并发越多；对短批与低 alpha 的检索，每个节点都得先到达才能决策，预取超过半径外的节点只会浪费设备带宽。executor 的队列深度与暂存大小因此成为真实可调旋钮，而不是隐藏常量。

## 边界与常见误解

<figure class="wiki-viz" data-viz="usearch-f60-space-scale" data-kind="space-scale" data-title="同一库：RAM 拷入全部列，NVMe 视图只留目录"></figure>

- **“一次扩展到盘上读一条大块，就是只读一行。”** 实际是覆盖该行的一到数个设备块。行不按块对齐时，最坏多读接近 2(B−1) 字节/一个 B 块；这些填充会进入缓冲但不进入评分。块越粗，放大越明显；暂时较小的值列（bf16、小维度）可能整行还不足一个块，于是每行花一整个块的代价。
- **“所有未访问邻居的读都按提交顺序返回。”** 返回顺序由队列决定，`context`/`buffer` 回填到固定飞行槽；只有评分凑够才触发。不要假定一个线程的最小完成数会让所有早前提交的请求都已到齐，状态机在每次 poll 的全部完成上更新。
- **“把磁盘当作索引后内存就完全恒定了。”** 索引目录恒定或近 O(part 数)；执行器的暂存、哈希访问集、每线程的候选与前端都随 `queue_depth`、扩展因子、连接度与访问过的节点数增长，只是不和 N 线性。`hold_keys` 的常驻键表更会随节点数增长。另外，即便 buffered 回退打开，操作系统页缓存也可能占用内存，这部分不受本索引统计。
- **“单片 `nvme_index` 支持所有查询选项。”** 单片 `nvme_index::search` 只做图游走，`scan_k` 被拒绝为 `unsupported_k`；精确扫描由 `nvme_indexes` 负责，单图被它视为一片。带键结果/谓词、扫描和 refine 是目录类的职责，不能从单片名校推。
- **“每行都从文件开头计算偏移，每个 part 的编号全局唯一。”** `nvme_part_t` 的偏移都是 part 自身起点；单 part 里节点号从零到 nodes−1。多 part 由 `nvme_indexes` 维护并行数组并统一排序，单片没有跨 part 编号。

## 源码落点

| 源码路径 | 符号 | 对应职责 |
|---|---|---|
| `include/usearch/dense/nvme_index.hpp` | `nvme_index` / `nvme_part_t` / `row_offset_` / `view` | 只读对象、行偏移、打开单图 |
| `include/usearch/dense/nvme_index.hpp` | `walk_shape_` / `walk_queries_` | 每次查询的形状与执行器预约 |
| `include/usearch/utilities/nvme_walks.hpp` | `nvme_covering_read` / `issue_row_read_` / `route_completion_` | 取整读请求、完成分发 |
| `include/usearch/utilities/nvme_walks.hpp` | `expand_fetched_row_` / `advance_walk_` | 读后扩展、弹堆与停止 |
| `include/usearch/utilities/nvme_device.hpp` | `io_request_t` / `io_completion_t` / `file_medium_t` / `block_bytes_of` | 请求完成结构与介质块粒度 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`include/usearch/dense/nvme_index.hpp`、`utilities/nvme_walks.hpp` 与 `nvme_device.hpp`。
- [SafeGraphs 格式文档](https://github.com/safegraphs/SafeGraphs)：固定宽度列与头声明的背景。
- 关联页：[f59 检查点跨驻留互通](f59-checkpoint-interop.md)讲同一份文件怎么派到各驻留；[f61 io_queue_variant](f61-io-queue-variant.md) 讲读请求在阻塞、io_uring、I/O Ring 与用户态驱动间如何被提交。

## 与主核 / AI 的关系

对 RAG 与持久化向量记忆来说，这类索引适用的是“只读、规模远超单机内存、但是按少数嵌入近邻查询”的场景：历史沉淀的语料图放在便宜的块存储上，热索引留在 RAM 或显存；两者共享一份 SafeGraphs 快照，避免各自构建造成召回漂移。因为每扩展一步都是一次设备延迟，上层批量调度与队列深度比单条问题重要；对单查询延迟敏感的在线应用，“全量 `load` 后查询”才是应有默认，NVMe 视图适合量大、并发多、接受毫秒级尾延迟的归档检索。上层查询编排（过滤、重排、生成）不应假想本层会用半步返回分批结果：它要一次拿全。

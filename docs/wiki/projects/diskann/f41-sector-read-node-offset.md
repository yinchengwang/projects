---
project: diskann
feature: sector-read-node-offset
title: 扇区图读取：一批请求搬运对齐字节，按本地位置切回顶点
page_type: feature
schema_version: 2
refs:
  - path: diskann-disk/src/search/provider/disk_sector_graph.rs
    symbols: [DiskSectorGraph, new, read_graph, get_node_offset, get_sector_buf, node_disk_buf, node_sector_index, reset]
  - path: diskann-disk/src/search/provider/disk_vertex_provider.rs
    symbols: [DiskVertexProvider, fetch_nodes, process_loaded_node, clear_before_next_read]
  - path: diskann-disk/src/search/provider/aligned_file_reader/aligned_read.rs
    symbols: [AlignedRead, new, Alignment]
---

# 扇区图读取：一批请求搬运对齐字节，按本地位置切回顶点

## 先讲个场景

沿着磁盘图走到一个顶点，先要拿到它的完整精度向量，才知道下一步能展开哪些邻居。为每个邻居单独发一次读盘，既可能重复搬回同扇区已经具有的字节，也让一次展开与很多次往返绑定。源码在这中间放了一层：把想展开的顶点交给 `DiskVertexProvider`，后者先组合出批次，`DiskSectorGraph` 从一批已读入的扇区切出节点，再把向量、边和关联数据复制到批次自己的容器里。接下来从某几个顶点追踪页面跳动，会看到读盘产出的是一段内存，而不是直接产出搜索候选。

比如图头声明扇区 4096 字节，节点容量 960 字节，每扇区装四节点。想先看顶点 200，再看 201，两个编号落在同一份字节里。供给器仍会为两个编号各构造一条读取描述，但两次传递的位置实际上相同。下文把这类重复计入样本，把物理读和工作逻辑分开；也会看超过一个扇区的节点如何走另一条定位路径。

<figure class="wiki-viz" data-viz="diskann-f41-transfer" data-kind="cache-hierarchy" data-title="一次对齐读供多节点用，逐节点复制供调度使用"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-f41-transfer.html" title="一次对齐读供多节点用，逐节点复制供调度使用" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`DiskSectorGraph` 管理扇区批读及其对齐内存缓存 `sectors_data`，将图顶点换算成文件位置，再从指定读槽切出节点字节；`DiskVertexProvider` 把切片解析成向量、邻接表与关联数据，在自己的加载批次里提供按顶点编号读取的结果。这里的缓存是一次被显式装载的扇区，不会在每次 `node_disk_buf` 时按需落盘。

## 机制是什么

`DiskVertexProvider::fetch_nodes` 只做三件事：按入参数量检查是否需要扩容，把每个节点号换算成一个 `node_sector_index`，把整个列表交给 `read_graph`。扇区图以 `cur_sector_idx` 定位本次起始写槽，按已到账的扇区数向后填。对一批请求生成 `AlignedRead`，提交给配置的 `AlignedFileReader`，再推进游标。之后 `process_loaded_node` 才解释某一个节点：按该节点在这次读取里的局部下标找到对应读取组，再按编号算组内偏移。

切片函数没有检查缓存里是否已有这张盘的数据。数据已经在 `sectors_data` 是前提；使用者要在上一批次未清理时取节点，需要自己把这个前提安排好。独立搜索可以明确 reset 后读另一组；它不是在数据库事务中自动做陈旧条目复核的缓存。

<figure class="wiki-viz" data-viz="diskann-f41-cursor" data-kind="struct-layout" data-title="对齐缓冲的游标与长度：装载区间如何接到切片"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-f41-cursor.html" title="对齐缓冲的游标与长度：装载区间如何接到切片" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

`DiskSectorGraph` 持有读取器 `sector_reader`、`Poly<[u8], AlignedAllocator>` 形态的 `sectors_data`、`cur_sector_idx`、`num_nodes_per_sector`、`node_len`、`max_n_batch_sector_read`、`num_sectors_per_node` 和 `block_size`。`Poly` 这项持有对齐分配出来的字节区，字段顺序还让读取器先于缓冲析构。这里的构造没有额外的逐扇区缓存表或每节点索引表，查找位置直接由这七个几何参数计算。

设每点组长度为 `步长 = num_sectors_per_node × block_size`。缓冲容量最多是 `max_n_batch_sector_read × 步长`，频道成员都在同一个连续分配上，所以读取器拿到的是每个扇区等长、各自在缓冲里的切片。`cur_sector_idx` 的单位是这个步长，不是某节点的编号；`max_n_batch_sector_read` 限制剩余槽数，而不是操作系统的硬编码批次上限。`num_nodes_per_sector` 大于零时，步长就是一个块，节点在块的 `(vertex_id % num_nodes_per_sector) × node_len` 起始；等于零时每点名下一个步长且组内偏移为零，不再在其第二个扇区固定为零点后另建子切面。

`DiskVertexProvider` 还拥有 `vector_buf`（定长向量的平铺区）、`cached_adjacency_list`、`cached_associated_data` 和 `loaded_nodes`。私有 `Offsets` 包括 `vec_idx`、`idx`：前者是在解析完成时追加容器所用的序号，后者是请求当时取得缓冲的局部下标。我已经按这里要区分两种编号的原因读代码：解析顺序可以让它们不同；`node_disk_buf` 的第二个参数叫 `vertex_id`，不过它只参与组内偏移的计算，块所在位置还是由 `node_index_local` 决定。`Deref` 对扇区图暴露的是整个已分配区，不能据此把未读满的后半段当成同一个批次的节点。如果只有若干节点真正被声明，无论这些节点落在哪个扇区，解析结果仍要与它的原请求序号绑定。`vector_buf` 的索引空间覆盖整个批次，常数增长的证据与可查询集合还要看映射；不是看到分配好行列，就能把这些顶点当作已完成装载的完整索引切片。对齐保证由类型参数中的 `Alignment` 见证，`AlignedAllocator` 为它给出的值负责分配；而 `sectors_data` 怎么分组、分几槽、读取哪一块，由扇区图自己的几何字段负责。理解一个请求时，应先问内存区是否满足访问方式，再查哪个区域包含本次节点，最后才解析向量与邻居；不应把这三类约束混写为一个以顶点号为键的普通切片。

<figure class="wiki-viz" data-viz="diskann-f41-hit" data-kind="flow-chart" data-title="同扇区追加二次访问：哪些分支才减少磁盘请求"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-f41-hit.html" title="同扇区追加二次访问：哪些分支才减少磁盘请求" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 从图头派生步长与对齐区的长宽

`DiskSectorGraph::new` 先读取 `header.block_size()` 和图元信息。旧主次均为零或块长零时使用局部常量 `DEFAULT_DISK_SECTOR_LEN`，即 4096。它不重解图头，也不为每个配置重新解释邻居字段。若每扇区能放多个节点，`num_sectors_per_node = 1`；否则按 `(node_len as usize).div_ceil(block_size)` 向上取整。`Poly::broadcast` 用零初始化整片区域，`AlignedAllocator::new(AlignedReaderType::Alignment::VALUE)` 驱动地址对齐，容量有误用 `IndexError` 包装。固定维度和有效邻接边的组合未必正好满足设备对齐，派生分组正是把这种零碎组合变成可提交的块窗口。

### 扩容只加容量，不替调用方补读

`reconfigure` 在要的槽数比现有多时重建并清零对齐缓冲；相等或较小时不使用新的配额、也不重分配。`DiskVertexProvider::reconfigure` 只有宽度变大时才清空 `loaded_nodes` 及各解析容器、扩容扇区图并增长向量区；缩小请求不主动把旧批次清掉。`read_graph` 用 `max_n_batch_sector_read - cur_sector_idx_usize` 求剩余数，超过就报错。`reset` 只令游标归零，不清零整个 `sectors_data`，新读只覆盖被选中的槽。`DiskVertexProvider` 的 `clear_before_next_read` 才把本地映射及解析容器清掉，寻址与有效结果不是同一个状态。也就是说，普通的新读取由上层在 `clear_before_next_read` 中清理解析状态，再让扇区图从零填；单纯向后追击槽数可保留前面的扇区。

### 提交时把编号变成有界限的读命令

`read_graph` 先校验本次长度和剩余槽数，再准备长度 `步长` 的若干可变切片。对第 `local_sector_idx` 项，源码用 `sectors_to_fetch[local_sector_idx]` 当作文件扇区号，以 `sector_id * block_size as u64` 构造 `AlignedRead::new`，写入该槽的整片字节。`AlignedRead` 在构造时验证偏移、内存地址、字节长度与对齐常量，失败发生在发请求之前；真正的完成行为由具体读取器承担。`read_graph` 默认假设扇区号命名的范围可读，不会额外做文件总长或 `num_pts` 上界检查。一个节点步长跨两块，则它虽然只对应一条读取描述，写槽仍然占两步长长的空间。

### 节点号怎样放弃商，只取余数

`get_node_offset` 针对多节点同扇区分支计算 `(vertex_id as u64 % self.num_nodes_per_sector * self.node_len) as usize`。这里的 `vertex_id` 能单独算出余数，即使去掉商也不影响：文件里该节点所在的扇区仍要先由 `node_sector_index` 决定。比如节点 200 和 201 的余数分别是 0、1，组内起点落在四段中的前两段。注意源码计算名坦言 `get_node_offset` 只给存储块内的偏移，把“节点号可计算位置”与“只需知道节点号就能找盘”区别开。若 `num_nodes_per_sector` 为零，则每节点各自一组扇区，函数返回零。

### 扇区文件号为什么多一

`node_sector_index` 用 `checked_div` 处理：能除时返回商加一；除数为零时返回 `1 + vertex_id × num_sectors_per_node`。加一是文件中的头留位，不能与 `node_disk_buf` 使用的局部读取槽混淆。例如四点每块，节点 200 得到 `1 + 50 = 51`；按该样本 4096 字节块换算，物理起点为 208896。多块节点 3、步长两扇区，从 `1 + 3×2 = 7` 开始。`checked_div` 只在除数为零时回退，不会把编号乘法溢出变成任意地址。

### 本地读槽先选组，扇区内偏移再选节点

`get_sector_buf` 把局部下标乘以步长，取一整个节点组。`node_disk_buf` 先拿这个组，再调用 `get_node_offset(vertex_id)`，截取 `node_offset..node_offset+node_len`。这里没有按节点号再搜一遍扇区列表。多节点共享一个块时，节点 4 的余数重新为 0，组内起点和节点 0 相同，但消费它时用的是物理块 2 转成文件号后的那个槽；如果一并查组内位置，就不能从偏移的不同反推出同一物理块。多块路径返回的是整组从零起算的 `node_len`，可能包含末尾块余量，而单个扇区切片并不逐一导出这些部分。

### 请求结果是扫描后落成可查询对象

`process_loaded_node` 把 `node_disk_buf(idx, *vertex_id)` 的向量前缀经 `ptr::copy_nonoverlapping` 复制到 `vector_buf[idx * dim..(idx * dim) + dim]`。本连接保证前缀长度与 `fp_vector_len` 相符、目的缓冲已按批次容量分配，且二者不重叠。随后由剩余字节解出小端 `num_neighbors`，检查边列表窗口长度，再复制到 `cached_adjacency_list` 的尾部。字节太短会以 `SerdeError` 说明声称的邻居数所需字节超出可用长度。

关联数据在节点剩余空间末端按其字节数切片，用 `bincode::deserialize` 解出，再推入 `cached_associated_data`。向量落位采用调用给出的 `idx`，两个动态容器却按 push 顺序取得新下标；`loaded_nodes.insert` 因此记录不同的 `vec_idx` 和 `idx`。返回某个加载结果时，向量由它的 `idx` 读取，边和关联数据由它的 `vec_idx` 读取。若节点解析中途失败，比把首批的请求顺序直接当作容器下标更不能保证全部状态可以交付。

### “命中”是前提，省 IO 要看批次怎样构造

在盘侧缓存里最容易误认的，是以为 `node_disk_buf` 内藏了判重后从盘补齐的分支。其实它只是切片；它的命中是调用者已经创建并读取了相应缓冲。实际 `fetch_nodes` 对传入的 `nodes_to_fetch` 逐项转换，不对扇区号去重；所以同一批里选择 200 和 201，并没有让两份请求自动缩为一份。省下重复字节的潜在收益需要把目标扇区选得更好、由外层少发起已有窗口的读取，或调整每个扇区的节点容纳数；本页不把候选的追加访问当成已实现的自适应缓存。`loaded_nodes` 同样只记录本次批量装载。

## 一次操作里数据怎么变

首次装载节点 200、201，以四点一个扇区为例，扇区图先在校验后把两个文件偏移 208896 写入当前批次缓冲对应的两个槽。每次读的窗口是完整组，解析只取各自 960 字节。向量、边、关联数据分进三份结构，`loaded_nodes` 中的条目把编号映射到这些切片。此时若再次直接要求节点 200，`get_vector` 仍是查 `loaded_nodes`，并不会再次读盘；若启动新批次，则 `clear_before_next_read` 先清该表及两个动态容器并使扇区游标归零，再发新请求。后面批次成功才重新填回可查询结果。

考虑把已经成功装载的两个目标拆成两次 `read_graph`，复用同一个扇区图且不 reset，首次仅取首槽、推进 `cur_sector_idx` 到一，另一次追加第二槽；它们仍是两次读取描述。若把另一次放在中间失败之后，已经写入槽的字节和推进的游标应按失败边界审慎处理。代码仅在 `sector_reader.read` 成功返回之后推进游标，但一次批量读中底层返回错误前可能已经写过部分缓冲，它不是事务回滚协议。搜索端最好的做法是把每批作为一次局部计算处理，失败后重置并重新装载；调用者不要拿旧的 `Offsets` 去解读容量不同的缓冲。源中的异步标签只说明完成的顺序可能不同，不宣示输入批次内每个编号每次都保序，本页解析实现也明确用 `vec_idx` 吸收这种差异。以这两个小节点的装载为例，首个成功结果成为可查的前缀，第二个成功才接通另一个位置；本地索引在不同用途上并非全局先后编号。对缓存和批次回收，先把尚未完成的解析结果排除出业务查询，再整体换批，比复用一块仍含旧字节的切片更清楚。

## 关键取舍

将磁盘字节留在 `sectors_data`，只在解析已提交的节点时拷贝当前批次结果，避免为所有已扫块重复分配结构。代价是要维护“组号是否装入、解析是否已发生、结果容器在哪个位置”三种对应；这需要把游标、偏移和返回映射分开讲清，不能凭名字相同就混在一起。批次容量也可成长，而不是在第一次读之后永远锁死。

多节点同扇区用一个步长，多扇区式大节点另占步长向左对齐起的若干扇区。这样单组可包容完整记录，但对非整除节点总有尾部浪费；每扇区多个节点的公式也不适用于把大节点强行挤在块内。块大小、实际对齐值和设备物理能力并非本模块替用户完全证明的组合约束。

## 边界与常见误解

- **读取缓冲不是查询级永久缓存。** `reset` 只清游标，重复读取没有自动去重；下个批次的 `clear_before_next_read` 清理本地点位映射。需要跨多个批存活的内容得向上层查静态缓存或别处保留。
- **“读一个扇区”不等于一定能返回一个顶点。** 小节点有同组偏移，大节点组的读取长度是步长乘组数，`node_disk_buf` 可按一个节点窗口读取；`get_sector_buf` 才是固定组。不能把源示意公式中的 `node_sector_index` 当成整个节点的所有读命令，或指望它按单扇区读完整大节点。
- **命中不能从两次调用同一个函数推断。** 切片不判是否已读，`fetch_nodes` 也没有去重；先前提到的分布假设仅是继续减少实际磁盘需求的一种设计方向，不把它写成源码的动态命中率。
- **对齐缓冲清零、游标重置与装入不是一个动作。** `reconfigure` 创建新缓冲也不自动重置其它容量扩张留下的未读状态；`read_graph` 成功才推游标；应按批清理理由判断旧内容在不在结果里。
- **有效宽度的保证来自上游字段。** 局部向量、边与尾部的偏量是字节口径，检查窗口的邻居解包也不替所有磁盘损坏验证完整图。不要据 `num_nodes_per_sector`、块大小和节点的声明值，盲信任意外部文件都能被安全解释。
- 选题清单把“命中已读扇区”放在结构叙述中；代码实际提供的是一次批读的消费窗口，而不是另有一个会跨批保留的扇区命中表。下文缓存策略页与这里的批读不是同一层。

## 源码落点

| 源码位置 | 符号 | 作用 |
|---|---|---|
| `diskann-disk/src/search/provider/disk_sector_graph.rs` | `DiskSectorGraph`、`new`、`reconfigure`、`reset` | 从图头和扇区配置建立对齐区，管理容量与游标 |
| 同上 | `read_graph`、`node_sector_index`、`get_node_offset`、`node_disk_buf` | 提交多槽读请求，之后由物理扇区换算到局部切片 |
| `diskann-disk/src/search/provider/disk_vertex_provider.rs` | `fetch_nodes`、`process_loaded_node`、`clear_before_next_read` | 转换批次、复制和反序列化，映射结果及清理 |
| `diskann-disk/src/search/provider/aligned_file_reader/aligned_read.rs` | `AlignedRead::new`、`Alignment` | 在请求进入平台前检查三类对齐 |

## 参考

- [DiskANN](https://github.com/microsoft/DiskANN)：本页实现取自 Rust `diskann-disk`，依照扇区图模块及顶点供给器为准。
- [Linux `open(2)`：直接 I/O](https://man7.org/linux/man-pages/man2/open.2.html)：理解为什么文件偏移、内存地址、长度必须共同受设备限制。

## 与主核 / AI 的关系

主核处理大向量页时把“传输单位”与“逻辑记录”分开，可以避免业务接口按磁盘页大小入口化，也能让上层自行规划同页对象。AI 检索运行中，对共享缓冲的循环、每批结果寿命和失败重试都要有清晰边界：并发读若共用可写区域就可能相互覆盖，独立搜索更应持有自己的读取对象或用明确的同步。选择存储块大小是布局方面，选择是否重发一张已驻留的盘页是调度方面；二者都可影响访问成本，却不能用一次切片计数的相同去替代真实读请求的度量。


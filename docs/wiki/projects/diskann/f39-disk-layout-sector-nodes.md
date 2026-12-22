---
project: diskann
feature: disk-layout-sector-nodes
title: 磁盘索引布局：第 0 块放头，等长节点按扇区就地寻址
page_type: feature
schema_version: 2
refs:
  - path: diskann-disk/src/storage/disk_index_writer.rs
    symbols: [create_disk_layout, write_header, read_neighbors, save_bytes, DiskIndexWriterState, num_nodes_per_block]
  - path: diskann-disk/src/data_model/graph_metadata.rs
    symbols: [GraphMetadata, num_nodes_per_block, node_len, associated_data_length, disk_index_file_size]
  - path: diskann-disk/src/data_model/graph_header.rs
    symbols: [GraphHeader, block_size, max_degree]
  - path: diskann-disk/src/search/provider/disk_sector_graph.rs
    symbols: [DiskSectorGraph, new, num_nodes_per_sector, num_sectors_per_node, get_node_offset, node_sector_index, node_disk_buf, read_graph, reconfigure]
  - path: diskann-disk/src/search/provider/disk_vertex_provider.rs
    symbols: [node_len]
  - path: diskann-disk/src/build/builder/core.rs
    symbols: [DEFAULT_DISK_SECTOR_LEN]
---

# 磁盘索引布局：第 0 块放头，等长节点按扇区就地寻址

## 先讲个场景

内存里的图可以从一个顶点顺着邻接表走，但固化到文件以后，随机追到第两百号顶点时，读者需要在有限次数运算里知道向量、邻居数和边列表该从哪里取。`create_disk_layout` 先写一块预留头区，再给每个节点分配规则的字节窗口：小节点在扇区中连续并排，大节点独占对齐的整块组。读写两端都据此只读某个窗口，不扫描文件。下面的例子统一用 4096 字节、每维四字节的浮点和目标度数上限，数字是教学输入；不同参数只需重算长度、分块或向上取整，机制不变。特别要防备一种常见误读：认为文件按顶点逐条拼接、能从头顺序扫描，那么跳到一个节点就可直接沿偏移找邻居。实际布局允许两种空余和不同的扇区组，仅知道“每点定长”还不够，必须把读取粒度、顶点起点和盘上文件起点一起算对。

<figure class="wiki-viz" data-viz="diskann-sector-layout" data-kind="struct-layout" data-title="头块与定长节点：扇区边界和节点内的两类填充"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-sector-layout.html" title="头块与定长节点：扇区边界和节点内的两类填充" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

这套布局把图的每个顶点编码为固定长度的记录，把记录按图头声明的扇区大小放进连续块；`DiskSectorGraph` 的地址公式从顶点编号计算扇区、组内扇区和节点窗口，使邻居寻址不依赖前面的顶点内容。

## 机制是什么

这里有三层不同的实际长度。第一层是节点容量 `node_len`，由最坏情况下向量、满度数邻居槽和关联数据合计得到。第二层是节点所占据的扇区组：如果一扇区可以容纳若干节点，`num_nodes_per_sector` 就是向下取整得到的个数；否则它的值为零，每个节点要占 `ceil(node_len / block_size)` 个扇区。第三层是扇区文件，开头一块没有节点，真正数据块从 1 开始。读取时后端要明确当前用的是数据空间还是物理文件扇区号：后者加 1，前者从 0 数起。

节点内部并不只是一个表示向量长度、固定邻居槽和关联数据的简单三元组。实际还包含邻居数量这个 u32，还有一个写到文件头但 Rust 端不用的历史字段，以及因稀疏邻接表填不满而留出的字节。固定长度的意义是把地址算出来，不是大小，更不是要求每个节点都装满邻边。对写者，`state.node_len` 按已配置的度数与数据宽度计算；此后不要把某次运行时真实的邻居数误运用于乘除分块。

<figure class="wiki-viz" data-viz="diskann-sector-scale" data-kind="space-scale" data-title="一个扇区装多少节点：小值向下取整，大值向上取整"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-sector-scale.html" title="一个扇区装多少节点：小值向下取整，大值向上取整" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

`GraphMetadata` 中与这一页直接相关的值是 `node_len`、`num_nodes_per_block`、`num_pts`、磁盘文件大小字段 `disk_index_file_size`、以及按字节计的 `associated_data_length`。`GraphHeader` 还有 `block_size: u64`；头长度是 96 字节，而存储时放到整个块中。文件总大小由写入的块数算作 `(num_blocks + 1) * block_size`，包括块 0。图中把文件的最末块画得有余量：它是实际写出来的扇区，不是读取器有空闲槽就能再取一个不存在的顶点。

实际写节点前还会执行一项与磁盘入口同理的长度校验。`GraphHeader::max_degree` 从 `node_len` 减去向量和关联数据的字节，再除以四，减掉邻居计数占用的一个 u32，得到能放在最大槽位中的边数。它检查算术下溢和布局版本；例如本页 960 字节、64 维浮点和 128 字节关联数据，留给邻居计数与邻居槽的共 320 字节，除四为 80，再减一为 59。该结果是布局容量的约束，不能替代 `debug_assert` 对当前节点实际邻居数量的检查，也不是要读者在遍历里逐个重算记录长度。

还要注意学生图上把不同长度画在同一个宽条里时，长度刻度用于表达组内分区，不表示每块内容都必须等宽排列。一个节点的字段顺序决定内部解释，同组多个节点间的共同步长决定组内位置；向量之后的边列表长短由计数自行说明，剩余空间不用来改变下一个节点起点。若手边只有层上的真实度数和边列表，还无法先验确定节点记录的固定容量，仍需从索引配置或头文件读取布局参数。

节点先读完整精度向量，再写邻居数量与变长邻居列表，接着留作 `filler`，关联数据固定在 `node_len` 的末尾区域。默认零关联数据时其字节长度为 0。当读到的邻居数小于最大容量，未写邻接槽仍是该固定窗口的一部分；最后一块中不足 `num_nodes_per_block` 个节点的其余区域，是另一次块级空闲。这两种剩余字节不能互换使用。源码 `read_neighbors` 使用整节点清零缓冲写入，不能据此把空白邻接槽理解为合法邻居。

后端的 `DiskSectorGraph` 持有 `sectors_data`、`cur_sector_idx`、`num_nodes_per_sector`、`node_len`、`max_n_batch_sector_read`、`num_sectors_per_node` 与 `block_size`。它按一组组扇区准备对齐缓冲；每个顶点在缓冲中按 `node_index_local` 取对应的节点组，再在组内按 `get_node_offset` 取 `node_len` 个字节。批量缓存用本地下标引用，而 **文件扇区号加头块偏移** 是在该批请求构造时发生，不要让缓冲索引与文件索引混用。

<figure class="wiki-viz" data-viz="diskann-sector-address" data-kind="step-machine" data-title="节点号先转成扇区与块内起点，再转成字节偏移"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-sector-address.html" title="节点号先转成扇区与块内起点，再转成字节偏移" loading="lazy" style="width:100%;min-height:680px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 怎么实现的

### 先把节点容量定成一个常量

`create_disk_layout` 从数据文件、关联数据文件、内存图文件打开对应读者，然后计算向量字节量 `vector_size`。若度数为 `max_degree`、数据类型每维占 `t` 字节，关联数据每个元素占 `a` 字节，则 `node_len = (max_degree + 1) × 4 + dims × t + associated_data_length × a`。`max_degree + 1` 是因为邻居数量另需一个 u32，不是在已存的边后面再挤进去；按一项 u32 宽度预留邻居槽，保证存储容量不取决于索引当前实际最大度数。D、维度与元素类型都来自类型及写入配置，不是凭名称猜数据宽度。

### 从扇区大小向下确认每块能有几个完整节点

该函数用 `(block_size as u64) / state.node_len` 得到 `num_nodes_per_block`。只要节点能完整塞入一个块，就取最大整数商。例如本页的 960 字节，得四；2100 字节得 1 而余 1996；刚好 4096 字节得 1。它在等号点也走“小节点”这条分支，每扇区一个，后续按节点乘数一处理。`num_nodes_per_block` 仅是决定的参数，`num_sectors_per_node` 没有同名字段直接写为相应扩大值；读取对象从商是否大于零派生出每点组内扇因数。

### 空商代表每点独享一个整齐扇区组

若容量超过块，商为零，剩不到一块的字节不单独成为可存另一个节点的扇区。`num_block_per_node = node_len.div_ceil(block_size)`。例如 6700 字节要两块，2432 字节却是每节点两块：即使第二块使用量不大，下一节点也不能填充剩余部分。写者的 `multi_block_buf` 长为 `node_len.next_multiple_of(block_size)`，这里的地址严格按组划分；`DiskSectorGraph::new` 用 `div_ceil` 求读取时每点扇区数，对 `node_len` 相对块大小的非整除耗用采用上整处理。

### 按需把节点装进块或跨块写入

小节点路径循环 `num_blocks`，缓冲区先清零，再尽可能读取节点。每个节点起点是扇区内 `sector_node_id * node_len`，节点上一项写完后，当前块没有足够空间就整块写出。若节点数不足整块，后面 `break` 留原始清除区域。大节点路径构造一张多次块长度的缓冲，每次从对应读取器填节点，从偏移零重写一次，由分区长度决定接下来的起点。两种路径都写出有长的字节块，不是变长拼接，也不复用未满尾槽来放下一个顶点。

### 先写数据和尾部对齐，最后回填头块

函数入口先分配 `block_size` 大小的零块，第一次写出预留头区。随后读写进程按规则追加数据块；当写完数据时计算 `num_blocks`，用 `disk_index_file_size = (num_blocks + 1) * block_size` 记账，再 `write_header`。`write_header` 创建 `GraphMetadata` 与 `GraphHeader`，保存 `num_nodes_per_block`、已算的 `node_len` 和文件大小等。它调用带长度的 `save_bytes`，目的块号 1，目标偏移 0，因此头的有效字节虽只有 96，仍落在扇区 0 而不是紧接首节点。最后刷新写入器，防止缓冲里的块未落齐。

### 每个实际节点先写向量，再写有计数的边窗口

`read_neighbors` 先把当前节点缓冲全清零，从数据集顺序读到向量并拷到头部。`get_neighbors_number` 返回 u32 邻居数量，它由基本断言约束：单点图允许零条，一般情况下编译器调试断言数量非零且不超过最大度。把数量用小端写进紧接着向量的位置，从这之后的 `nbrs_buf_start` 开始依次抄邻接 id；实际长度 `neighbor_count × 4` 之外未写槽仍是填充。关联数据存在时，用 `node_len - associated_length * mem::size` 算出尾部起点，读入一段大小已经被乘过的关联数据。不要让 `state.associated_data_length` 的元素数量与写头时算好的字节数混淆。

### 读后端按头确定一个扇区路径还是跨扇区路径

`DiskSectorGraph::new` 接受读取器、`GraphHeader` 和最大批量扇区数。它从头取块大小和每扇区节点数，决定 `num_sectors_per_node`：有多个顶点的块为一，否则是 ceil。缓冲以 `max_n_batch_sector_read * num_sectors_per_node * block_size` 计算，用 `AlignedAllocator::new(AlignedReaderType::Alignment::VALUE)` 对齐。`reconfigure` 只有在所需批量更大时重新分配。这是读取器缓存一定批次的已有分配；它不改变盘上的扇区布局，也不是查询结果缓存。

### 读扇区要给出文件扇区号，而非只报节点号

`read_graph` 检查当前缓冲游标和本批请求是否超限额。若每节点长 `group_len = num_sectors_per_node * block_size` 为零，明确报错，防止退化成长度零的切片。每个局部缓冲切片对应一个要取的扇区号；请求构造时传给 `AlignedRead::new` 的偏移是 `sector_id * block_size`。`DiskSectorGraph::node_sector_index` 返回文件的扇区号：里面先加 1，再对小节点用 `checked_div` 做除法；当除法不申报失败时，`checked_div` 返回 `None`，走大节点的 `vertex_id * num_sectors_per_node`。多个节点共用块之所以可用这个 checked 技巧，是因为 `num_nodes_per_sector` 非零时它必是正常商；零时必走每点独占分支。

### 扇区内余数和节点组内零偏移不可遗漏

`get_node_offset` 单独返回扇区中的节点起点。小节点取 `(vertex_id % n) * node_len`，大节点返回零。每次收集块组后，必须按 `node_index_local` 取到正确的组，再在组内切片起点加节点偏移；读取长度是 `node_len`，而不是截取到邻接表的实际结尾。例如 960 字节、四节点情况下，第一组的四段起点为 0、960、1920、2880，最后一个完整节点之后不足 960 字节不能再取一个五号节点。对于 6700 字节的大节点，一组占两扇区，但收到的可解释节点仍从该组起点读 6700，不应直接按头里的所有扇区作为邻接表。

### 地址公式之后才可进入图遍历

`DiskSectorGraph` 是给搜索后端用的存储读取层，不自己决定下一跳。它能把读取到的固定节点字节按 `node_len` 交出，邻居数、边数组和关联数据的解释依赖 `DiskVertexProvider` 的节点字段偏移及数据类型；块大小、向量元素大小和度数由磁盘头或构建配置共同定义。因此检查盘上布局时先确认公式与数据切片，再看搜索是否调用对相应偏移；不需要在内部每条边都重新读整扇区并做一遍文件式解析。

### 不把优雅的块结构误认为万能索引

头部可以存储属于这份文件的准确布局参数，但仅按索引读取仍有必要验证其合理性：例如块大小为默认值以外的合法值，节点小路径必须与在盘上已经排好的 `num_nodes_per_block` 对齐；若头部损坏或某个值互相矛盾，不能从固定 4096 的常规经验率自造修正。`block_size` 写为默认之外时，本页使用块大小的是查算逻辑而不是扇区固定值。实际磁盘上的分配、系统对齐和最终 IO 调度是另一层，本页只能证明读请求带着哪段偏移来，不能说明延时或原子性。

## 一次操作里数据怎么变

最初内存图里是逐顶点独立的向量、邻接 id 和可选关联值。`create_disk_layout` 先按配置统一选出最大房间长度和扇区分组：读取当前节点时写进临时节点缓冲，填满容量，真实邻居数量在容量中的某个有限位置，后面的未写入槽不被新邻居挤动。小节点进入区块时清空块，逐节点拷贝到正确段，达到一扇区就写盘；大节点单独进入容量足以对齐到整块的缓冲。最后他们成为可被读者按位置取回的相邻等长字节区域。同时，`state` 累积 `num_pts`、数据宽度、节点长度和块大小之间的关系，作为构头参数。

随后回写扇区 0。它从最初纯零块变成有内容头的块，头里说明这个文件有多少扇区；随后读者首次打开，把块和节点信息载入自己的对象。文件大小是构造结果，不是每次查询都重新计算的搜索输出。在读路径中，访问某顶点前，先得到它在这些扇区中的数据块，可能是物理扇区编号加 1，也可能是每点独享的组内编号乘组大小。然后再从读入区域内按偏移截取节点窗口；每条邻边要是继续搜索，所到的目标 id 经过同样地址计算得到下一步。若是一批请求，则缓冲里追加多个组，每条地址仍指向正确的文件扇区。实际 IO 返回的是所请求的扇区字节，不是自动读好一串目标边背后的邻接表。读取端成功后，某个本地块对应的字节已进入其对齐的读取缓冲，继续算上层邻居时使用这个窗口；下一批取数影响的是缓冲里保留哪个组，磁盘上的节点布局本身不被改写。若只检查磁盘文件，头与节点已经完成写入；若只检查内存图，则还没发生这几步容量补齐与块对齐，这两份数据不能当成同时更新的对象。

到这里再换用另一种简单假设便于核对：把一扇区看成一张固定座位表，小节点按座位号排好，空位只有最后的固定尾栏；大节点如同一份使用多个盒子、每个盒子先到起点，不满的尾盒不给下一份文件。节点编号、文件块号、扇区组号、组内偏移是四种坐标。调试寻址时，一旦发现跨了一个没有实际条目的区域，应先检查是否混淆其中两种坐标，而不必推断索引漏边。

## 关键取舍

规则布局愿意放弃紧凑排布，换取不用维护每个顶点的落盘偏移表。文件里经由尾填充、扇区尾闲置和关联分隔，留有一批事实上没用来存图数据的位置。这种空间付出在多数可定位小节点情况下可换来一次除余即可算出本节点位置；代价是尾部填充可能显得浪费，尤其一个节点刚超一个扇区时每点独占另一块。真正申请多少容量按配置决定，邻接表实际边数变少不会使既有节点窗口自动缩短。

扇区顺序优先把同块小节点放在一起，便于一次向相邻磁盘区域取多个；跨块节点按组起点对齐，便于一个可计算组号。图搜索天然先取局部邻接表而不是扫描，两种情况下都能不搜索前文而定位，但不意味着每次逻辑跳转只发生一个扇区读。多节点块可能双读邻接数据，多扇区节点有多次块读取，排程与缓存需要在读取层进一步处理。

## 边界与常见误解

- **不是三个紧拼的变长字段。** 除了向量、邻居槽、关联数据，还预留邻居计数 u32、可选无关的历史字段、未写满的邻居槽及对齐填充。`node_len` 是图结点记录的总容量，读取后还按类型解析各子部分。
- **小节点下每块个数不是向上取整。** 960 字节每块四个，剩 256 字节等不了第五条节点；但若节点跨一个块，取最小适合的扇区数是向上取整。大节点不到整块也占整组，2432 字节和 6700 字节都各用两个块，重用策略不同。
- **文件头扇区不是顶点 0。** 物理文件上一个有效顶点所在扇区要加 1；读后端代码内可能返回相对数据的扇区，不要把源码里的零号和数据文件自身零号混当同一个文件偏移。
- **`node_len` 和磁盘文件大小是不同量。** 一个是每个节点的固定窗口字节尺寸，一个是全部块，包括头与每个已写扇区的总数。图索引首位是头，不重复在写头参数列表中作为一个普通顶点。
- **读取扇区的请求不改搜索拓扑。** 规则化地址仅帮你把顶点编号转成 IO，决定取哪条邻居边仍是搜索图逻辑；读的块数不等于跳数，也不是每跳一个扇区。配方对 `block_size`、类型尺寸、配置的度数敏感，跨数据格式应重新核对。

## 源码落点

| 源码位置 | 符号或段落 | 作用 |
|---|---|---|
| `diskann-disk/src/storage/disk_index_writer.rs` | `create_disk_layout` | 容量计算、逐节点写块、数据大小记账与头块回写 |
| 同上 | `read_neighbors` | 节点零点、vector、num_nbrs、满度槽和尾部关联数据 |
| `diskann-disk/src/data_model/graph_metadata.rs` | `GraphMetadata` | 节点数、边长、每扇区节点量、文件大小等持久化描述 |
| `diskann-disk/src/search/provider/disk_sector_graph.rs` | `DiskSectorGraph::new`、`node_sector_index`、`get_node_offset` | 从头取容量关系，从顶点算组和组内窗口 |
| 同上 | `read_graph`、`node_disk_buf` | 局部扇区批请求、文件偏移和节点切片 |

## 参考

- [DiskANN 官方仓库](https://github.com/microsoft/DiskANN)：Rust 磁盘图索引与扇区图读取实现。
- [DiskANN 项目与论文总览](https://github.com/microsoft/DiskANN/wiki/DiskANN-Project-and-Research-Overview-%282018%E2%80%90present%29)：面向磁盘的邻域读取背景。
- [DiskANN 论文](https://papers.nips.cc/paper/9527-rand-nsg-fast-accurate-billion-point-nearest-neighbor-search-on-a-single-node.pdf)：图遍历对磁盘读取次数敏感，规则对齐布局的设计动机。

## 与主核 / AI 的关系

主核（多模态数据库内核 `engine/db/`）的页与记录槽位也把变量尺寸问题放在物理层之上处理。本页提醒 AI 工程做外部记忆时，可以用简单的长度与对齐把“读取一条记忆”限制在一两段已知位置；但规则化只能缩短定位，不会把未命中节点变得容易找到。让每条存储记录附上版本、节点大小和读取关系的元数据，并验证名实相符，可以避免检索层把留白当成新邻边。存与取两端复用同一个地址算式，比在服务里重新仿猜布局更可靠；如果地址性有误，优先回看数据的真实字节尺度，而不是把搜索跳数或召回下降都归咎于图算法。

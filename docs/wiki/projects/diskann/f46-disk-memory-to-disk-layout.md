---
project: diskann
feature: disk-memory-to-disk-layout
title: 磁盘索引写出：内存图转磁盘布局
page_type: feature
schema_version: 2
refs:
  - path: diskann-disk/src/storage/disk_index_writer.rs
    symbols: [DiskIndexWriter, DiskIndexWriterState, create_disk_layout, read_neighbors, open_vamana_reader, open_dataset_reader, open_associated_data_reader, write_header, node_data_offset]
  - path: diskann-disk/src/build/builder/build.rs
    symbols: [DiskIndexBuilder, build_with, build_inmem_index, generate_compressed_data]
  - path: diskann-disk/src/data_model/graph_header.rs
    symbols: [GraphHeader]
  - path: diskann-disk/src/data_model/graph_metadata.rs
    symbols: [GraphMetadata]
  - path: diskann-disk/src/search/provider/disk_vertex_provider.rs
    symbols: [DiskVertexProvider, process_loaded_node]
  - path: diskann-disk/src/build/builder/inmem_builder.rs
    symbols: [InmemIndexBuilder, write_graph, save_graph]
---

# 磁盘索引写出：内存图转磁盘布局

## 先讲个场景

建好的图在文件里通常是各点一份带度数的邻接列表，某点有十几条边，另一点有三十条边，读下一个点前要先知道当前点用了几字节。磁盘查询更希望只知道点号，就能算出一块远小于全图、却包含完整记录的地址。`DiskIndexWriter::create_disk_layout` 做这种空间变换：顺序读源图与原始向量，用固定长的节点缓冲打包，再按固定大小块写目标文件；最后返回文件起点写头。

这样查询不用先顺着全部前面的记录累加字节数，就能把点号换算成目标位置。下面的示例按单条记录比较；块与文件头、关联数据另在位置关系里解释。注意内存阶段与磁盘阶段见到的都是文件流：建图器的写文件函数把定长头之后的可变长度行写出，转换器再读这些行，不需要另建一张向量号到邻居的文件内全局偏移表。

<figure class="wiki-viz" data-viz="diskann-f46-record" data-kind="state-diff" data-title="内存列表与磁盘定长记录：不压缩边值，但用固定容量、零填充和末端关联值定义位置"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-f46-record.html" title="从变邻居数量到固定节点长度" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 一句话职责

`DiskIndexWriter` 在 `build.rs` 中位于搜索 PQ 生成、内存图构建之后，负责读源数据、建立布局并计算最终图头。建图器决定邻居是谁，写者只重排这些编号及原始记录的位置，不执行图剪枝。`DiskIndexBuilder::build_with` 把内存图与磁盘布局两个阶段分开，写出不等于换图；写者的前置数据与目标是清楚的。

## 机制是什么

写者有四个成员：`dataset_file`、索引路径前缀、可选关联数据文件、`block_size`；`new` 要求块至少能容下 `GraphMetadata`。把配置和读游标装进 `DiskIndexWriterState` 后，入口先打开数据集、关联文件、内存索引，再算 `node_len` 和一块容得下几个节点。

节点长度包含容纳最大度数的边域：`dim` 个向量元素、一个 `u32` 边数、至多 `max_degree` 个 `u32` 编号和固定个数关联数据。这里写者按 `max_degree` 算布局，不按一条记录当前有几条边给它截短。一个含五点、维度四、`f32`、最大度三且无关联数据的例子：向量十六字节，边数四字节，最大边域十二字节，总长三十二字节。一个节点的实际有效边可能为零或两条，但下一节点仍从三十二字节之后开始。输入虽带度数，输出是该度数种子的后续边，不是一条“下个节点由这项决定偏移”的动态表。

当规则块容得下整个节点，每块装若干记录，用零填充未使用的位置；最后一块也可缺尾。当单点比规则块还长，则每点独占自己的整块组空间，末尾对齐下一块。是否跨扇区在代码里化为 `num_nodes_per_block` 是否大于零；实际分支不等于直接分支判断“节点跨越磁盘物理扇区”，对齐单位是写者的 `block_size`。满度决定容量，实际度数被写入但实际边本身不加额外变长偏移。分支按能否容纳判定，实际写多块时也是先将该节点上取整为一块组，再提交这段缓冲；不能把示意称为逐边调用分散写。小点路径按当前块增加节点，大点路径按节点增加整组。关联数据的宽度和类型来自泛型参数，因此以具体输入类型核对规则，而不是在真实文件里把所有原向量或附带字段都固定读成一种类型的数值。

<figure class="wiki-viz" data-viz="diskann-f46-branch" data-kind="flow-chart" data-title="同一条记录两种空间分配：能装多个点就共块，否则一点占满下一整组"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-f46-branch.html" title="节点共块与大点整组占位" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

## 数据结构长什么样

源图的前三万两千、三十二、三十二、六十四位整段是文件头：实际文件长度、最大度数、`medoid`、`vamana_frozen_num`。本页的内存图写者从 `build_inmem_index` 的落盘函数查看其生成路径，头部随后是 `num_pts` 份 [点号 `u32`、度数 `u32`、邻居数组 `u32 × degree`] 记录。`build_inmem_index` 的落盘路径所调用的 `save_graph` 与 `write_graph` 生成这种格式；读取者用头与每点度数解有效前缀。大点分支按节点上取整组写入，位置由组的起点计算，不依赖上一条实际有多少边。写出时只持有这一条源记录的流式读取位置，邻接数据逐点解码、逐点落到磁盘缓冲。

`inmem_builder.rs` 的 `write_graph` 先把长度、最大度、入口与冻结数写为固定宽度头；随后每个点依次写度数、邻居。所有行来源包括空列表；`max_degree` 只记实际看到的最大值，不是磁盘记录预先分配的容量。`save_graph` 从 snapshot 按编号拿每一行。写出阶段源图的头最后也回写；两处回写分别改各自文件的固定头，不把整个图重新寻址两遍。

`DiskIndexWriterState` 中的 `muti_shard_index_reader` 拼写保留自源码，指向打开的源图阅读器；另有 `dataset_reader`、`associated_data_reader` 和 `node_len`、`dims`、`num_pts`、`max_degree`、`medoid`、冻结数量、关联长度等已装值的字段。这里不能因为名字有 shard 就调用一个未显示的分片合并协议；这个转换函数只从返回的流阅读器复制邻居。向量与关联数据文件均有自己的头：数据集头读点数与维度，关联数据头读点数与单点元素数，关联数量与数据集不一致会报错；同一点数检查不是比对图节点关系。

输出记录先放完整向量，随后放小端 `u32` 度数，随后放置实际条数的 `u32` 邻居；固定关联数据数组贴近本节点末端，即使当前点有多余零位，它们也不重分配向量的起点。源图实际取用行格式，不能把磁盘零位误读成一张额外的边表。块头固定放图元数据与布局版本，文件最外层有兼容前置计数。节点数据在块外定位不是靠记录长度扫描；`node_data_offset` 用节点号求块号与块内序号，再加块偏移与文件第零块。同一个函数名仅提供可容节点多于一扇的定位公式，不能对 `nodes_per_block == 0` 直接除零使用；跨块路径由读者另行寻址。

## 怎么实现的

### 建图与布局写出是相邻阶段

`DiskIndexBuilder::build_with` 的顺序是 `generate_compressed_data`、执行传入的 `build_graph`、`create_disk_layout`、`index_build_cleanup`。标准 Vamana 的闭包按配置选合并建图或一次内存建图；PiPNN 特性下的闭包处理自己的图并落到内存图文件。无论上游算法，写出者均按指定图文件与格式搬运；这不是说所有上游都并发运行在一个共享图对象内。`index_build_cleanup` 仅在相应内存图文件存在时删除它，传入关联数据属于单独路径，不靠写出者重新训练 PQ 或改动原始文件。

### 初次打开三个输入，算布局而不扫描全图

`open_dataset_reader` 先读 `num_pts` 与 `dims`，然后保留剩余原始向量流。`open_associated_data_reader` 有条件地从可选关联文件取点数与字段数；没有关联文件时长度为集合零，不能把零与引用不到的文件混为一类。`open_vamana_reader` 先记录实际长度，再开读取器，顺序读元数据中的预期长度、最大度、入口、冻结数；它比较实际与预期元数据长度并记录诊断消息，未在打开处强行改变文件大小。读取器随后停在头后，供各点读取。

`vector_size` 使用元素种子的 `mem::size_of::<Data::VectorDataType>()`。本例以 `f32` 四字节讲解，泛型实现不能总是硬乘四。`state.node_len` 用最大度加一再乘边编号四字节，加向量总宽，再加关联数据个数乘其类型宽度。`num_nodes_per_block` 为块长整除节点长，按大点路径的整数除余决定为零，不是预先限制最大节点数。`num_blocks` 用向上取整计算容量；多节点块的最后一块即使没有填满，也保留其整块写出。

### 读一个节点：填零、装向量、度数、边、关联值

`read_neighbors` 开始就把提供的 `node_buf` 清零，防止上次记录的边或填充残留。数据集流当前的点向量读入临时槽，然后拷到缓冲开头；`get_neighbors_number` 从索引流读 `u32` 度数，`copy_neighbors` 消费恰好 `degree × 4` 字节。`block_buf` 的相应位置从此值向前计算。此函数在度数和容量上有 debug 断言，确认真实度数不越出最大值；正式错误路径与像素/数据不变性不能仅靠 debug 调试验证推断。

当实际边少于容量，留在记录里的零不代表真正有一条边号为零的连接，因为打开记录先读计数，再由计数确定有效编号前缀，读取者只接收这一段。关联数据属于直接指定的尾区，不在填充区任意铺。哪怕源数据集为空且某写者入口有前置逻辑，转换也要以实际输入点数与冻结状态构建记录；上面的五点纯属格式例子。`DiskIndexWriterState::new` 创建数值占位状态，未经打开源图直接调用邻居读取和复制会因无阅读器返回错误。

### 小记录：共块并保留每个点边界

`create_disk_layout` 用 `create_for_write` 建输出，然后先 `write_all` 一块零缓冲，预留第零块。小记录路径为一个 `node_len` 的暂存槽，在同一块缓冲依次取点：从源流填本点，拷到 `sector_node_buf_start`，该位置按 `sector_node_id * node_len` 决定。写到末块时循环检查 `cur_node_id >= state.num_pts`，立即结束该块内取点，因此一个点数不是每块容量的整数倍时，不能把全满块容量当作已写点数。

当前块内放完已填说的节点后 `write_all(&block_buf)`，再进下一块；这是按块序列化为输出，不是先写每个变长边列表，再由一个全景索引修补地址。`BufWriter::with_capacity` 持有流写入缓冲，`create_disk_layout` 结尾的 `flush` 才把缓冲数据交给更下层，但即使此前已嵌入函数缓存，在调用结束前也可能触发底层写；不能把刷盘当成首次开始写的开关。源流的读取和输出批次是两套进度，不可能以“目前内存有多少节点”替代写入位置。

### 长记录：每点一块组，末块前对齐

`num_nodes_per_block == 0` 的分支给每点分配 `node_len.next_multiple_of(block_size)` 的暂存区，实际单点块组数是 `node_len.div_ceil(block_size)`。首块已经预留仍占一扇区，所以实际节点从后续块组开始。`read_neighbors` 将本点填在该暂存槽，后面的余量保持零；一个暂存组以内可读邻接、可填向量，但输出不动各点的语义顺序。每次写整组，不用“已经跨了几块”遍历每条边寻址。

这个长分支形式上每次整组写，并未将它实现成从节点内部某个字段的位置开始另起一次小写。因此盘上数据的连续性靠整组占位得到，区域中包含尾部对齐部分，不能称每进入下个扇区就重新拆开节点内容。某些分支检测条件虽用“跨扇区”标题，源码实际依据是整个节点能否放进一块，逻辑块是否刚好覆盖物理扇区大小侧由配置给定，不应假定总是一致或每次实际跨硬件扇区。

### 回写头部与文件容量

两路径写完数据，写入流执行 `rewind`，`disk_index_file_size` 取 `(num_blocks + 1) * block_size`。这是用于图头的计算大小，余尾已写，单个末记录之外还可能有填充；与已成功的真实磁盘最尾声调用是不同概念。`write_header` 将冻结数、冻结位置、点数、维度、`medoid`、节点长、每块节点数、文件长度和换算成字节的关联宽交给 `GraphMetadata::new`；冻结数为一时位置取入口，否则位置为零。布局版本用 `GraphHeader::CURRENT_LAYOUT_VERSION`，块大小另外传给图头。

`save_bytes` 在进入输出文件时走同一块方式——这里只从零偏移写头缓冲，头字段不会强占满一整块，余位由预留的零块补起来。头的二进制拼接与元数据格式可回 [GraphHeader 编码](f40-graph-header-metadata-serde.md)，不能把头的 `num_nodes_per_block` 取成最后一组块已写点数。给磁盘读端后，它用图头校验每节点尺寸及每扇节点数；写入计算布局和读时动态支持程度是两件事。

## 一次操作里数据怎么变

假设源图有五点、最大度三、每节点三十二字节，从源图头读出最大度，并不是读到第一条邻居才开始决定如何写。图中把操作穿在一条阶段链上：打开后流停在头之后，小记录循环逐点推进向量流及源图流，输出满一块才发，最后寻回头部回写。邻居列表不经过重排步骤；只有位置、边界与保存形式改变。下面仅画出上层真实步骤与中间数据状态，未将每个调用的耗时作比例轴。

小点路径如果记录长三十二字节、块长一百二十八字节，一块最多放四条；底块容量是两条，最后一块仍写一整块，尽管第三与第四条所落区域只是填充。头部先占第零块，节点区块号从 `1` 起。每节点可看成长度固定的个段，实际有效边数组只取前缀。待用的节点缓冲直到当前块摊完才进入输出流，并不把中部的源图数据当作块尾保留数据。最后一次对齐的块补位，既保证已知的块大小，又避免下一块与上一点共用无法独立定位的位置。

<figure class="wiki-viz" data-viz="diskann-f46-write" data-kind="step-machine" data-title="写出推进：先读源头，再逐点拼块、按块输出，最后回写图头"></figure>

<iframe class="wiki-viz-frame" src="_viz/diskann-f46-write.html" title="内存图写为磁盘布局的推进" loading="lazy" style="width:100%;min-height:660px;border:1px solid #d5e3e7;border-radius:8px"></iframe>

若先读点零再读点一，每个点从三个输入流对应行取得向量、图数据与可选关联值，写入一个扩展后的定长记录。输出的第零块最初全都为零，但最后会被图头替换其前缀；这几步发生在同一路径上而不是独立输出另一份小文件。源数据的点零或点一即使邻居数不同，也占据各自相同长段。例中一块两条，待写五点便占三块节点区。最终申请公式按总块容量记文件大小，其中零提示区不与节点长度直接除以扇区混淆。

## 关键取舍

定长扩容带来不回查变长偏移，每个点可以直接在盘上以号定位，读者也能就位读到度数并知道本点真正邻接前缀。代价是按最大度数为短列表预留零位，可能不用填充全部容量；块内若装不下一个节点剩余的块空间也不复用。小点共块时，一个块常带不止一个节点，可读性换取扇区级打包；长点则整块组保留大节点边界。关联字段恒放末端、邻居前部有填充，这两点都应照实际写入函数，而不是把每个数组理解成无缝相邻。

源图头中的最大度数与真实边数的校验条件若被无效输入违背，debug 断言未必在发布构建拦住所有情况。写出逻辑依赖源数据符合图格式的枚举、点数、维度和头关系；它不是任意非法文件的自动修复器。函数层面的大额校验与顶层调用规划应在建图阶段把关，但不要因此宣称此处存在的所有运行情况已有强检查或所有错误均已显式处理。要保持另一方兼容，记录格式、图头编码与块常量得一起检查，而不是仅看扩展名。

## 边界与常见误解

- **不要求全图在 RAM。** 入口通过存储抽象读 `_mem.index`；`DiskIndexWriterState` 把读者分别保存。流式输出不否定原有缓冲区会持有批，但“内存图”在这里指源图形态，不是一次转换对比时先让全部内容在内存与磁盘上双占的最大内存数字。
- **不是压缩边或自动剪枝。** 输入度数被写到固定边界内，最大度只用于布局。真正邻居和顺序在本实现中照搬，`create_disk_layout` 不重新挑近邻，既不利旧算法输出也不计算更少边；写零填充也不构成新增的边。
- **不是变长数据不能随机读。** 磁盘也是先读度数再读有效范围，优势来自固定长度、固定偏移及块结构，不是把记录从变长变成定长从而提出随机读取。固定大小是最大容量而非实际使用字节，必须将两者区分。
- **不是跨块就跨硬件物理扇区。** 代码块大小由写者传入，两类分别是能装若干点或一点占多块。属于跨度分支的判断与实际操作系统发几条底层指令、有没有空 IO 不是同一层证据。
- **不是只说结束像有头就完整。** 块零是在前面先占位，函数在数据写完后重写；数据流与源图读流错开，不能因为构造了头就推断所有点早写完。`flush` 也不是无条件的持久化承诺，函数未将 fsync 语义当作本页已经建立的事实。
- **不是所有有关数据都要序列化。** 搜索 PQ 由更早构建步骤生成；此布局写者读写原始向量、邻接、可选关联以及嵌入的图头，PQ 码矩阵与枢轴是别处管理，不要把它们计数进 `node_len`。

## 源码落点

- [布局写出主体](<D:/opensource-repos/vector/diskann/diskann-disk/src/storage/disk_index_writer.rs>)：`DiskIndexWriter`、`DiskIndexWriterState`、`open_vamana_reader`、`open_dataset_reader`、`open_associated_data_reader`、`read_neighbors`、`write_header`、`create_disk_layout`、`node_data_offset`。
- [构建顺序](<D:/opensource-repos/vector/diskann/diskann-disk/src/build/builder/build.rs>)：`DiskIndexBuilder::build_with`、`generate_compressed_data`。
- [内存图文件记录](<D:/opensource-repos/vector/diskann/diskann-disk/src/build/builder/inmem_builder.rs>)：`write_graph` 的定长头及随后的各点度数、邻居编码；`build_inmem_index` 在构建入口处衔接它。
- [读回为顶点视图](<D:/opensource-repos/vector/diskann/diskann-disk/src/search/provider/disk_vertex_provider.rs>)：`DiskVertexProvider::process_loaded_node` 对长度、向量、关联及边的切片解释。
- [图头与图元数据](<D:/opensource-repos/vector/diskann/diskann-disk/src/data_model/graph_header.rs>)：`GraphHeader`、`GraphMetadata` 和版本身份；其字节布局见本库相关专题。

## 参考

- [GraphHeader 与 GraphMetadata 固定编码](f40-graph-header-metadata-serde.md)：`to_bytes` 与版本、块大小字段的排布。
- [扇区读取与节点位置](f41-sector-read-node-offset.md)：`DiskSectorGraph::get_node_offset` 与 `node_disk_buf` 的解释。
- [DiskANN 上游仓库](https://github.com/microsoft/DiskANN)：本页只据这里的 Rust 实现描述写出；块大小和对齐由调用者决定。
- [Rust：标准输入输出组件](https://doc.rust-lang.org/std/io/index.html)：`Write`、`Seek` 与 `BufWriter`、`flush` 的通用语言接口；具体写文件的缓冲策略仍以源码为据。

## 与主核 / AI 的关系

主核页管理器和向量索引装配都需要将“图语义”和“磁盘表示”拆开：建好关系的正确性不应在流式搬运时改变，但物理布局不宜妨碍后续查询。把最大容量、实际长度和块尾空位分别测试，可帮助主核发现错误复用缓冲、额外写入空填充、头部计数绝对化等风险。AI 检索场景如果保留预计算图或共享向量块，更需将它视为带版本的存储产物；复用前查尺寸和符号，不能只看顶点数或召回表现作结构判据。本页不把别的存储实现的大小、硬件 I/O 或自动压缩增益强加给此写出函数。

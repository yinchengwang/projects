---
project: usearch
feature: checkpoint-residency-consistency
title: 分片检查点在显存与磁盘上的一致性
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/utilities/safegraphs_format.hpp
    symbols: [safegraphs_key_widens, safegraphs_widened_key, safegraphs_catalog]
  - path: include/usearch/dense/shard_checkpoints.hpp
    symbols: [shard_monolith_header, shard_save_plan, shard_load_plan, vetted_part_, stage_keys_, keys_of_, reset_routing]
  - path: include/usearch/dense/vram_index.hpp
    symbols: [vram_shard_core, launch_rebase_links_, upload_keys_, map_nodes_, keys_column_]
  - path: include/usearch/dense/nvme_index.hpp
    symbols: [nvme_part_t, view, open_part_, part_of_columns_, nvme_read_header]
  - path: include/usearch/dense/nvme_indexes.hpp
    symbols: [nvme_indexes, view_, hold_keys]
---

# 分片检查点在显存与磁盘上的一致性

## 先讲个场景

同一份图在训练机的主存里建好，用分片索引写出一个检查点目录。一会儿，机房里的内存索引需要重排其中一批向量；与此同时，另一台机器想借一块显卡读这份快照，只做查询；第三台机器内存紧张，只想知道查询时能不能从磁盘取行。团队最担心的不是名下各自跑起来，而是三处保存了同一键名之后，水印、邻居编号和返回分数悄悄分化。有人拿着一次搜索的两组结果逐条比较，忽略了数字格式和不同驻留的查询参数；也有人把整个目录拷到显卡后就宣称无需再读磁盘。这里的检查点是**可交给不同驻留读入的字节快照**，不是三台主机实时同步的一座共享索引。借助保存时水印、逐片的键列和加载时的提交，三种读法可以重建相同的逻辑视图，但前提是文件本身可读、几何与标量匹配、查询条件一致。下面把这一份文件的 RAM 装载、VRAM 装载与 NVMe 只读视图放在一起看。

## 一句话职责

一致性指同一份可互通的检查点在各驻留中提供一致的键、图边和查询语义；它不保证像素级相同的内存布局、相同的查询耗时，或一份可被原地写入的文件副本。NVMe 提供视图，RAM／VRAM 提供恢复后的写入型副本。

## 机制是什么

### 一致的是内容契约，不是三份副本

`shard_monolith_header` 从索引已经固定的几何生成列声明：键写成 `safegraphs_key_dtype<key_t>()`，值写成 `shard_value_dtype`，邻居的交换类型明确是 `u32_k`，范数仅在该实现确实存范数时写出。保存时所有分片在同一个 `shard_save_plan` 中按可见水印取行，最后才提交头与清单。读取者可各自解释这些列，但目录里的节点编号是各片内的局部编号；跨片搜索再按各自的结果格式归并，不能误把第一片的邻居编号加到第二片。

### 内存、显卡与磁盘各有自己的搬法

RAM 的 `ram_indexes::load` 是向堆里的索引装载，读入后能继续使用插入和查找；它和保存一样要占用主机内存。NVIDIA、AMD、Apple 的 `vram_*_indexes::load` 在各自的设备安排列与内核表；向 GPU 装载图形执行仍要访问主机侧的键映射。这边的主键列在 `keyed_` 中，设备列由 `keys_column_` 持有。NVMe 的 `nvme_indexes::view` 只保留头和列偏移目录。读同一节点的 RAM 值和邻边与 NVMe 看到的是文件里的那些行；前者在各自域内持有，后者按块请求，到达主机暂存后评分。这里的一致不是内存地址一致，也不是所有向量都会同时在主机内存出现。

### 一致性在提交时定下来，不在读入后自证

加载先拒掉带条目的目标。`shard_load_plan::open` 先关闭写入、解析清单、逐片校验列、分配和生成任务，再由 `finish` 使查询可见。`load_plan_t::finish` 在设备侧还要上传键、水印；`shard_load_plan::finish` 在所有分片的计划完成后重置 routing 并 reopen。这个顺序让读者看不到半张图。它不替你校验输入查询是否使用同一标量、距离定义与 `wanted`；键值一致也不意味着所有驻留的召回、浮点舍入、扫描速度和权限都一致。

## 数据结构长什么样

| 对象 | 真正保留的字节／元数据 | 对一致性的意义 |
|---|---|---|
| 检查点 | 前缀、JSON 列、对齐后的键／值／邻居／可选范数；清单列 part 的 `path`、`bytes`、`nodes` | 是共享资产；任何一个 part 的可见长度、列行数和拓扑不同，一致性就无从谈起 |
| `ram_index` / `ram_indexes` | 堆中紧凑列、节点键表、每片可见水印与路由 | 能原地修改；加载后重建映射，必须与行可见边界一同发布 |
| `vram_shard_core` | 设备向量、邻居、范数和键列，主机 `keyed_` 与 pinned `keys_staging_` | 两份键、两个域；设备侧搜索用设备键，按 key 查找由主机处理，需要一致地发布两边 |
| `nvme_part_t` | `nodes`、`dimensions`、`connectivity`、行宽、`key_dtype`、三列偏移 | 既无向量列也无可写键映射；每次用偏移重算行的位置，视图的目录边界不等于 KV 缓存 |

`keyed_t` 用的是实际索引的 `key_t`。检查点可以是较窄的 `u32_k` 或 `u64_k`，而内存中可能装成更宽的键；`stage_keys_` 为所有 part 合计分配键字节，`keys_of_` 按前面的节点数求切片，`shard_load_plan::load` 再经 `safegraphs_widened_key` 转成目标键宽。逻辑键不变，同一个键的字节宽、符号和记录位置确实可以变化。也正因此，仅对比列文件名或内存占用不能证明它们没有改变内容。

节点之间的引用还隐藏着一个局部空间。保存时每一片携带自己的 `nodes`、`value` 和 `neighbors`，加载时每份 part 对应一个 live shard；`shard_load_plan::operator[]` 中，行范围的边界是 `base` 与 part 节点数的交点，而源 part 的 `source_range` 从零起。GPU 把源邻接搬到目标网格时，平移量把源编号转成目的编号；即使行范围是同一段字节，也不能直接复制算术偏移作为目标链接。主机键查表与设备键列负责把局部节点找回调用方键，跨片 merge 才把来自不同片的排名解释成统一的返回结果。图邻接列、搜索结果的可见节点集合、跳路由元数据是不同层次，皆以局部坐标的解释正确为前提，而非都存储一遍全局键。

值列的 `value_dtype` 是存储的标量，`value.shape` 是几何维度；两者应分别校验。邻居外观统一为 `u32`，但在显存中可能因为能力档位用较宽的行；装入较宽行时，先以 `0xFF` 填满新行的尾部，再由设备核 `launch_rebase_links_` 重定位链接。旧编号是文件里的局部编号，新编号是恢复后的编号，所以边对齐不意味着任意映射下节点 ID 逐位相等。范数并非跨三种驻留的必要列：NVMe 不消费该列，显存缺范数或者要统一重算时会在设备侧运行 `launch_derive_norms_`。消费方对齐的是评分所依据的向量和度量，而非读取每列的所有字节。

## 怎么实现的

### 同一份字节进入三种对象前各有边界检查

`shard_load_plan::vetted_part_` 检查保留列是否为规则列、具名 metric 是否与索引一致、键是否可拓宽、值 dtype 是否匹配、邻居是否为 `u32_k`、形状是否与第一片一致，以及节点的数与列尺寸是否相容。`nvme_index::part_of_columns_` 独立检查它实际能访问的值、邻居与可拓宽键，`nvme_indexes::view_` 又核对片上几何和概念。共享的文件格式并不提供一份所有加载器共同使用的提交状态机，读入前要由各消费者执行自己的约束；规范存储的数据能跨层复用，不代表手下每段坏文件都能被每层以相同方式解释。

### 保存时先固定哪一批行

`shard_save_plan` 管外层提交与头部，各小片的 `ram_index::save_plan_t` 或 `vram_shard_core::save_plan_t` 管行搬运。显存保存的计划记录 `visible`，任务按空间节点范围拣出；它使用主机暂存把设备数据搬回，不和查询共用同一通用拷贝。显存计划把节点大于等于保存水印的邻接置为 `node_id_unknown_k`，从而把快照越过可见边界的部分消掉。RAM 的追加事务也有单个可见边界；文件不能把尚未允许同时看到的两批内容混成读者可以看见的半批，但这次保存本身仍是拍下文件和分配目录的动作。

### 从主机文件装载时，键去哪、值去哪

RAM 的装载在读头后分配数组，分块拷列并将键写入可查找结构；设备的目标直接把列装配进显存。显存 `vram_shard_core::load` 的任务从 `columns_view_t` 取向量、邻居和可选范数，设置当前设备，并确定 batch 的目标图层。`vendor_t::copy_2d` 放入向量，`copy` 传范数与邻居；邻接的尾槽、ID 平移和后续可见性各有动作。键在主机循环中用 `keyed_.assign` 入表，不在同一个提交中用该表替换设备键列。任务只累计 `covered` 与 `covered_norms`；未完成的部分最终会让 `finish` 拒绝发布。

### 主机键列先跨域，再把数据分块送入设备

`shard_load_plan::open` 识别 `checkpoint_source_t.device`。对非主机检查点，`stage_keys_` 用源设备拷贝每个 part 的原始键字节到主机 `keys_`，再给 `keys_of_` 提供连续的切片。数据列的任务仍引用设备上的原始列，`vram_shard_core::load` 调 `vendor_t::copy_2d` 或设备内拷贝，不把向量整列再经主机绕一圈。因此主机 RAM 增长可以由检查点所在 GPU 的键以及 pinned 暂存解释；不能解释为另持一整张大模型的 GPU 数据副本。主机文件形态不需要先 stage 键列，因为文件里的键本来就是可读字节。

### 复制邻接不是复制数值箭头

读入的邻接列先对齐到显存网格。在 `vram_shard_core::load_plan_t::load` 中，新网格邻居字节在较宽的尾部被填成哨兵，然后 `launch_rebase_links_` 处理节点引用的平移；模型的调用只排入流，最终由事件及后续同步点收束。设备直接搬另一片时，`load(task, source_shard, source_range)` 同样平移，并从 `source.keyed_` 复制键。多片内参数 `source_range` 是本 part 的节点范围，它与 `task.source_nodes` 偏移并非同一个数；文件读取中它通常从零开始。这个区分能说明为什么一份可用的 part 拿去拼到别的片位置时必须跟新布局重算边，不能简单追加邻接数组。

### 键映射和设备的键列都滞后于行复制

从文件装入的设备 `finish` 先检查 `covered == rows`，随后调用 `upload_keys_`。`map_nodes_` 会为键覆盖与两块 pinned 暂存做分配，`upload_keys_` 用已完成事件的两块交替从 `keyed_` 搬入 `keys_column_`。传入的尺度是索引行区间，而暂存用 `keys_staging_.size() / 2` 控制每块大小。键上传失败记为 `device_k`；显存恢复失败还会令该片保留拒绝状态。文件装入的组装层用 `on_loaded` 发通知，每个分片各自的完成条件要成立。

### 可见性最后向前推

设备向量已经到达、范数正由核计算、设备键尚在流上时，查询可见边界仍不应越过这批行。`load_plan_t::finish` 的 `drain` 等完前面的拷贝，并在 `rows` 非零时发布 `base + rows` 的水印；`shard_load_plan::finish` 再重置路由和重开索引。失败的处理路径要等或释放 claim；显存的 `load` 失败后还会 `clear`。打开结果成功是这三类观察者合法的闸门，而不是“异步提交函数返回 HTTP 成功”那样的瞬间。

### 磁盘只读路径保存的是偏移而不是热数据

`nvme_index::view` 先打开文件并读头，`read_part_` 填每个 part 的行数和列起点。对于主路径走图的查询，邻居行先到暂存，再请求值行到暂存，以到达的数据算距离。该路径不同时建造主机键表；按 key 的取回若需要常驻键，必须显式采用 `hold_keys`。它的暂存大小与设备块大小、游走宽度、队列深度相关，不随“把全部向量拉进主机”增长。同期查询与磁盘发布没有互斥检查，视图消费者需要防止保存者把所指目录下的字节换掉。

### 查询数值不是文件里的静态清单

在同一个文件里，查询对象依法按自己实例的标量、度量、图和查询参数处理向量。显存走 `vram_shard_core` 的设备核，CPU 走相应标量与内核，NVMe 在主机评分后再归并。不同后端输出的 rank 结果允许同构但不同序的小数近似，极端边界也不保证每个搜索参数都能复现所有 neighbor 顺序。可验证的强约束是：**已加载部分包含同一可见行、对外可用同样键，邻接在各自坐标里描述同一张图，双方接受的合法查询以同一度量求同一组值，公开查询权限一致。** 对读结果的精确比较须固定标量、metric、参数和后端；想确认几何或二进制损坏，应另行验头和列的尺寸。

### 在内存或显存里再保存该看什么

跨驻留互通并不等于“把任一种后端的最终行为作为校验器”。从显卡恢复并重新写出，范数可能来自重算，设备编号根据新布局平移旧链接，原文件的 key dtype 也可能恢复后变宽。这些变化仍可以表示相同的键表与图，却不一定写出逐字节相同的文件。若业务需要中间快照可复现字节，宜显式固定 geometry、key width、范数列和节点次序；若只要求查到的邻居内容与键一致，应按语义比较而不按整文件哈希代替验收。

<figure class="wiki-viz" data-viz="usearch-f67-capable-matrix" data-kind="matrix-grid" data-title="驻留类型与保存加载及只读视图能力矩阵"></figure>

## 一次操作里数据怎么变

先做一个小型单文件检查点：三个节点键为 `17`、`42`、`103`，这个例子用来演示同一份已提交文件，V形两条邻接和两个可选范数都由写入片段给出。 `shard_load_plan::open` 看到这个 monolith，建立一个 part，用 `vetted_part_` 通过。RAM 的计划把三个向量、邻居、范数和可用的键列放进堆中对象；在无新并发修改的干净装入情况下，三条键都可查到，可见数为三。RAM 不会把 NVMe 目录的缓存也当作自己的常量。

接着从同一文件构造 VRAM 加载。先在主机解析头并给该片建档；主机键读入 `keyed_`，由 `vram_shard_core::load_plan_t::load` 把列搬到网格，`covered` 逐步到三。若此设备使用较宽邻接槽，ID 的其余槽位先按哨兵处理，再平移。`finish` 核对三行后把设备键分流上传，等待拷贝与水印。发布之前，即使设备内存里的某个值已经是最终字节，查询也不应因此看见它。

NVMe 视图不建立上述组件。打开后新增的只有少量头部和每片偏移；`view` 返回以后，查询一次需要某节点邻接时按磁盘块拉入暂存，对它到达的未访问邻居再拉值并评分。因此第一次查询会延后出现非白热页或 I/O 活动，但已存在文件的哈希不走。这里没把数据“复制到 NVMe”，文件早在作为介质内容保存时已有了固定字节。从查询角度看，只有未访问邻居才需要再次调用取数和评分；重复命中同一邻域仍要遵守视图的读取协议，不能靠“看过一次”假定整份磁盘索引现在都是主机内存。

如果保存者提交另一批行，旧的 NVMe 视图要按原文件契约理解。根据 f65 的替换契约，新的读写者可能看到新目录，而其他副本不会凭同一个路径自动变为新对象；对新文件的期望必须由新加载决定。也就是说，互换的是一份格式的权利，不是隐藏的活同步。

<figure class="wiki-viz" data-viz="usearch-f67-residency-state" data-kind="state-diff" data-title="三处打开同一份文件后的键表与水印对比"></figure>

<figure class="wiki-viz" data-viz="usearch-f67-residency-consistency" data-kind="flow-chart" data-title="设备侧读检查点时只把键与头读到主机"></figure>

## 关键取舍

进入 RAM 或 VRAM 副本要花域内内存与启动时间，换来可写和查询时不必反复磁盘读。NVMe 视图用很少元存储把大索引放到主机之外，但延迟与重复读值要算入每次查询，同时不拥有写入型键表的接口。文件里有 GPU 快照时，把键及头先读回主机让键映射与 GPU 工作解耦；代价是主机必须能容纳键和临时块，设备快照的供给源直到完成也不能被改掉。设备侧恢复又保留一份主机映射，是为了不把按 key 的寻址或分片动态视图都绑到 GPU 线路，代价是发布顺序和一致性责任更复杂。

## 边界与常见误解

- **“同一份检查点三处开，必须有相同的返回向量顺序。”** “同样邻居、同样结果”是逻辑契约，不是同一硬件算法和舍入下的逐元素保证；同标量同参数同实现更易逐位比较，跨设备只应承诺明确的语义。做好统一测量条件，再对有顺序差异的结果生成集合式或容差式断言。
- **“显存加载只拷贝键，向量在设备端自然已经有了。”** `stage_keys_` 仅指检查点驻留在可地址 GPU 内存时的主机键 staging。文件检查点仍要把值、邻接等装进目标；从 GPU 到 GPU 拷贝也不经主机整份搬。
- **“NVMe view 会把需要的数据常驻主机。”** `nvme_indexes` 只读目录，按需 I/O；只有显式启用键常驻或调用线程自己的缓存才增加对应占用。不要把每个邻居的磁盘工作都算成虚拟的零拷贝。
- **“加载入口接受路径就说明它读取的是当前最新副本。”** 字节提交、快照与视图是不同边界。原驻留对象依旧能继续修改它自己的副本；一致性需要明确的快照替代，而非对一个已经返回的句柄再做一次参数替换。

## 源码落点

| 源码路径 | 符号 | 对应职责 |
|---|---|---|
| `include/usearch/dense/shard_checkpoints.hpp` | `shard_load_plan::open`、`vetted_part_`、`stage_keys_`、`keys_of_`、`finish` | 分片输入验证、交叉域搬运键和发布入口 |
| `include/usearch/dense/vram_index.hpp` | `load_plan_t::load`、`finish`、`upload_keys_`、`map_nodes_` | GPU 数据网格的复位、主机键和设备侧水印 |
| `include/usearch/utilities/safegraphs_format.hpp` | `safegraphs_key_widens`、`safegraphs_widened_key`、`safegraphs_catalog` | 检查点字节到键语义的可逆边界 |
| `include/usearch/dense/nvme_index.hpp`、`include/usearch/dense/nvme_indexes.hpp` | `open_part_`、`part_of_columns_`、`view_` | 只读目录与原数据按需读 |

## 参考

- [USearch 的格式说明](https://github.com/unum-cloud/usearch/blob/main/docs/format.md) 与同仓 `include/usearch/dense/shard_checkpoints.hpp`、`include/usearch/dense/vram_index.hpp` 的当前实现。
- [SafeGraphs 格式规范](https://github.com/safegraphs/SafeGraphs) 中列类型与交换格式的背景。

## 与主核 / AI 的关系

向量记忆系统的离线嵌入快照会为低时延在线检索导入 RAM 或 VRAM，同时用更大的 NVMe 快照留给历史批次。键、几何和列格式是一份可复用的内容合同，应用应以版本化快照决定何时切流，不把它看成几种引擎已经软同步；计算设备换行方式只是为了内存局部性，不能改变用户看到的关键字与过滤语义。

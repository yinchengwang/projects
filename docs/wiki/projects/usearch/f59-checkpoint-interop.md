---
project: usearch
feature: checkpoint-interop
title: 检查点跨驻留互通：一份文件三种开法
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/utilities/safegraphs_format.hpp
    symbols: [safegraphs_header_t, safegraphs_index_layout_t, safegraphs_write_header, safegraphs_read_header, safegraphs_read_manifest, safegraphs_persisted_part]
  - path: include/usearch/dense/ram_indexes.hpp
    symbols: [save, load]
  - path: include/usearch/dense/vram_nvidia_indexes.hpp
    symbols: [save, load]
  - path: include/usearch/dense/vram_amd_indexes.hpp
    symbols: [load]
  - path: include/usearch/dense/vram_apple_indexes.hpp
    symbols: [load]
  - path: include/usearch/dense/nvme_index.hpp
    symbols: [nvme_index, view, open_part_, read_part_, part_of_columns_]
  - path: include/usearch/dense/nvme_indexes.hpp
    symbols: [nvme_indexes, view, view_, load_]
---

# 检查点跨驻留互通：一份文件三种开法

## 先讲个场景

离线流水线把一千万条向量建成了图，用内存索引的 `save` 把列按 SafeGraphs 写到共享存储。接下来同一份文件有三种用法：一台内存充裕的机器用 `ram_indexes::load` 把它整个读回堆里做离线评测；一块显卡把列搬进显存，在卡上重排或继续插入；一台内存只够放索引目录的机器用 `nvme_indexes::view` 把它打开，查询时按块去盘上读邻接。三台机器拿到的不是三份导出，而是同一份检查点的字节。用户很容易误以为存在三种“格式”，或者以为显存和磁盘视图是内存索引再导出一次的产物。实际上，格式只有一个：SafeGraphs 的前缀、JSON 列声明和对齐后的定宽列。差别在驻留层：每种索引头部按自己的内存域与用途重新解释这份列声明，RAM 与各 VRAM 负责读到内存并把行铺开，NVMe 只记列偏移、不持有行。要回答“谁能打开谁写出的文件”，必须区分**头文件里实际存在哪些方法**和**文件里实际有哪些列**；两者都不看文件扩展名。下面按源码核对这份互通契约。

## 一句话职责

SafeGraphs 文件是跨驻留共享的唯一载体：写侧只有 RAM 与各 VRAM 的 `save`，读侧分两条路，`load` 把列拷入内存域得到可写的完整索引，`view` 只记列偏移得到只读的磁盘索引。互通发生在格式层，不经过驻留之间的转换。

## 机制是什么

### 格式层只定义字节和列声明

`include/usearch/utilities/safegraphs_format.hpp` 定义前缀 `safegraphs_prefix_t`（16 字节：8 字节 `magic_k` 为 `SAFEGRPH`，后跟 little-endian 头长）、`safegraphs_column_t` 与 `safegraphs_named_column_t`、`safegraphs_header_t` 与写出函数 `safegraphs_write_header`，读取函数 `safegraphs_read_header` 与 `safegraphs_read_manifest`。`safegraphs_index_layout_t` 和 `safegraphs_index_layout(nodes, neighbors, ...)` 把图的形状（节点数、度数、键宽）换算成每个固定列的偏移、行宽与总字节数。这个头文件不包含任何索引类，也不分配索引对象；它只按名字认列（键、值、邻居、范数）并检查行形状与对齐。同一套列布局被 RAM、三种 VRAM 和 NVMe 各自读取。

### 写侧：只有 RAM 与 VRAM 有 save

`dense/ram_indexes.hpp` 有 `save(std::string_view path, ...)` 与 `save(bytes_view, ...)`，内部委托 `shard_save_plan` 写列再写头（见 f57）。`dense/vram_nvidia_indexes.hpp`、`dense/vram_amd_indexes.hpp`、`dense/vram_apple_indexes.hpp` 也有同名的 `save`（路径与缓冲两种重载），把显存里的列经各自的设备读写回主机布局后落盘。`dense/nvme_indexes.hpp` 没有 `save`：它不持有行，也无从写列。把内容写回清单里 part 的操作是 `load(manifest)` 之后调用的 `refine`（文件内称 writer）：它把被选中的行重写进较新的 part 一代并切换清单，不是把只读视图导出成别种格式。NVMe 侧没有“另存为 RAM”的成员；需要完整内存索引时就由 RAM 或 VRAM 自己的 `load` 打开原文件。

### 读内存：load 把列搬到自己的内存域

`ram_indexes::load` 读路径或缓冲后建立 `shard_load_plan`，按 part 填充各分片：键列进路由与键表，值列、邻居列与范数列拷进堆上的紧凑数组。VRAM 的 `load` 同样是读列，只是目的地是显存分配器（NVIDIA 用 CUDA、AMD 用 HIP、Apple 用 Metal 的缓冲）。这些实现都把安全图读成“索引可查询、可继续插入”的状态，所以读后索引仍带写入支持。它们不是把检查点当成 mmap 的零拷贝窗口。

### 只读视图：nvme_index 只记偏移

`dense/nvme_index.hpp` 的 `nvme_part_t` 只有节点数、维度、连接度、键/值行字节、键类型和三个列起始偏移。`read_part_` 把每份 part 的头读进来交给 `safegraphs_persisted_part` 解析，再由 `part_of_columns_` 校验列并填入以上字段，不拷行。之后每次查询只按偏移算出行位置、向上取整到设备块再读，详见 f60。

## 数据结构长什么样

四类对象的字段形状各不相同，但都源于同一份列声明。`safegraphs_header_t` 记录对齐、节点数、列列表与 metric 名；`safegraphs_persisted_part` 把列整理成 keys/values/neighbors/norms 四个 `persisted_column_t`，每个记录 dtype、行宽和字节区间；`safegraphs_index_layout_t` 给出计算好的总字节，供写出侧预留空间。它本身不存索引状态。

字段之间的对应关系值得逐名列清。`safegraphs_column_t` 的 dtype 决定元素的位宽，shape 记录每行的维度（定宽列是 `row_width`），`row_bytes` 是每行在文件里的实际字节数，`data` 是相对于整份图起点的字节区间。对齐列优先，`safegraphs_index_layout` 在计算时先把每种列的偏移依次向上舍入到头部声明的 alignment（下限 64 字节，默认 4096），再把行数乘以行宽。范数列类型 `vector_norms_t` 是每行的平方和（或对应核的精确累计量），NVMe 不读它，所以其存在与否不影响视图打开；RAM 读入后把它保留在 `norms_` 里，插入与删除时随向量一起更新。

`dense/ram_index` 的内部结构与图直接对应：`vectors_`（定宽行向量数组，按标量类型打包维度）、`norms_`、`neighbors_`（每行 connectivity 个 `node_id_t`）、键表与路由水印，还有 `allocated`/`visible` 等计数。可写索引在加载后拥有预留容量（`capacity >= nodes`），所以构造后还能继续插入。它的一大半字节在堆里分配，与文件条目数成正比。

`dense/vram_nvidia_index`、`vram_amd_index`、`vram_apple_index` 保存的是显存或统一内存上的列与内核表（`kernel_table_t`、`kernels_` 等），主机侧只留描述符与分页锁定的暂存环。读入、回写与查询都经由设备表里的拷贝或内核调用。它们同样拥有完整列与可写状态。

`dense/nvme_part_t` 每个 part 只有固定几十字节：5 个 `u32_t` 计数（nodes、dimensions、connectivity、key_row_bytes、value_row_bytes）、一个 `enum class : u8_t` 的 `key_dtype`（对齐后占 4 字节）与 3 个 `u64_t` 起始偏移，按常规布局共 48 字节。`nvme_indexes` 再持有 `media_`（每种介质一个描述符或已打开设备）、`parts_` 与可选的常驻键表 `resident_keys_`（默认不建；调用 `hold_keys` 才建）。它不是列数据的副本。

这四个描述里，键列表的 dtype 单独记录为 `key_dtype`，因为路由读取时要把位宽较窄的键值提升到索引使用的宽键；值列的行宽由 `dimensions` 个标量按 `scalar_t` 的实际字节数相乘得到。邻居行里的每个元素是 `node_id_t`（本内核就是 `u32_t`），连接度由邻居列 `row_width` 给出，遍历时遇到大于等于 `nodes` 的编号就当作哨兵跳过。这三组关系都被 `part_of_columns_` 核过一遍，所以视图里没有“打开后回头再读一次头”的动作。

<figure class="wiki-viz" data-viz="usearch-f59-residency-layers" data-kind="arch-layers" data-title="一份 SafeGraphs，三种读法：格式层只管字节"></figure>

## 怎么实现的

### 打开一个检查点共用两步：格式判断和几何解释

所有路径入口都以同一约定识别内容。`safegraphs_read_header` 先看前缀魔数，再解析 JSON 到 `safegraphs_column_t`（dtype、shape、行数、对齐）。`safegraphs_is_monolith` 检查首字节是不是单图魔数，不是则进入清单读。RAM 的 `load` 调用 `shard_load_plan`，NVMe 的 `view_` 在 `nvme_indexes.hpp` 中直接做同样的嗅探。各路径并不共用同一个 loader 对象；共用的是格式层函数和同一列命名约定。

### RAM 与各 VRAM 怎么认列

`dense/ram_index.hpp` 的 `load_plan_t` 依据头里的列名字把对应列交给 `ram_index::load`，把键列转成路由表；dtype 与标量类型不匹配就拒绝。各 VRAM 的 `load` 读取同样的列，但在每片上既校验型态也验证是否需要把数据解量化或缩放系数上传。它们可以做与 RAM 不同的内部布局，但入口看到的是同一份检查点。

### NVMe 只做一遍头检查和偏移换算

`nvme_index::open_part_` 在路径不是 SPDK 传输 ID 时用 `file_medium_t::open` 打开文件（必要时退回 buffered 读），再调用 `read_part_`。`read_part_` 调 `nvme_read_header` 返回头字节后交给 `safegraphs_persisted_part`，以 `part_of_columns_` 确认值为调用方标量类型、邻居为 `u32`、键类型可拓宽到 `key_dtype`（`unknown_k` 除外），并填 `nvme_part_t`。分布式的 NVIDIA/AMD/Apple 目录类只对自己实例化。默认的 dense 索引以 `bf16_quads_kit_t` 作为评分配置，checkpoint 的标量 dtype 必须是 bf16；换标量类型需另实例化。

### 清单与多分片互通

`nvme_indexes::view` 对清单逐条解析 `filename`、`bytes`、`nodes`，并按目录相对路径逐个打开 part。它检查每片维度、连接度、值行字节是否与第一片一致，并且所有片的 metric 必须彼此一致或为空。RAM 的 `shard_load_plan` 类似：按每个 part 的节点数建立分片，再检查头与配置。清单文件本身不会被当成一个图打开。

### metric 名不是可选的装饰

在 `dense/nvme_index::read_part_` 中，头的 metric 名若为空，沿用调用方指定的 kernel；否则必须解析成调用方实例能支持的 kernel，并在调用方指定了确定的 kernel 时与它相等。`dense/nvme_indexes::view_` 打开多片后还检查各片的 kernel 是否一致。`basic/nvme_indexes` 在其版本里要求调用方给出具名 metric 且与每一份 part 头一致。RAM 与 VRAM 同样校验，只是不做图遍历的 native kernel 查表。写出时 RAM 的 `shard_save_plan` 把调用方配置的 metric 写入各 part 头；因此跨驻留互通首先要求写出与读入对 metric 的认定匹配。

<figure class="wiki-viz" data-viz="usearch-f59-capability-matrix" data-kind="matrix-grid" data-title="各索引类型 × 写 / 读内存 / 只读磁盘 的能力矩阵"></figure>

### 跨驻留还能看见的差异

对于同一份 monolith，RAM 与 VRAM 读出头里的范数列直接复用；NVMe 不读范数列，而是按到达的值行重算。这是读路径差异，不是字节差异。RAM 读入后键表在内存中，`key_dtype` 可以是 widenable 的类型；NVMe 若想要按 key 查询则需要 `hold_keys` 建立键表，否则 `contains`/`get` 等拒绝。NVMe 的 view 不核对所有列的总字节是否落在文件长度内（`part_of_columns_` 检查列字段合理与值 dtype，不逐行读）。它只在读行时接受短读判错。

## 一次操作里数据怎么变

假设 RAM 索引有约一百万个节点的图，用 `save(path, config, executor)` 写到 `checkpoint.usearch`。第一步，`save_plan_t` 按可见节点数算出各列布局，`mapped_file_t` 打开文件并清零头部；第二步，列任务把键、值、范数、邻居写进预对齐偏移；第三步，`frame_part_` 最后写 `SAFEGRPH` 头与 JSON 列声明并同步。单文件产生后，对它的三种读取过程各不相同。

用 RAM 打开：`ram_indexes::load` 进入 `shard_load_plan`，读取头声明，按节点分配堆上的列数组，再逐任务把键、值、邻居、范数拷进这些数组，等全部完成才发布可见水位。返回后对象既查也插。中途失败时该次加载返回错误，文件没有任何字节被改写；即使失败前已有部分列被读入内存，它们也不会作为可查询的索引结果发布。

用 VRAM 打开：`vram_*_indexes::load` 先在各显存上分配各列与评分配置表，再拷贝数据；完成后同样可查可写。主机侧的 RAM 占用是 kernel 表与暂存，不是整份向量。

用 NVMe 打开：`view(path)` 打开文件、读头、校验列形状、填 `nvme_part_t`，不拷贝任何向量列到堆。之后的查询走 f60 的游走：先据偏移把某节点的邻居行读进暂存，再把每个未访问邻居的值行逐块读进来评分。文件的可见内容没有发生过变化，堆上多出来的只是执行线程的暂存区：按队列深度与每段游走的飞行数切出的缓冲，大小由索引形状与执行器决定，不随节点数增加。

同一个写出者如果用了多片布局，序列会多一步：`finish` 先把两份 part 头都写好、同步，再写外置清单。之后的 `ram_indexes::load(path)` 打开的是清单，`nvme_indexes::view(path)` 也先把它当 JSON 解析，再分别打开两个 part；两者选出的节点编号仍然是各片内从零起，跨片合并由各自的搜索层完成（见 f58）。若只用第二片的 part 文件直接去 `view`，得到的只是那一片，它不会去读清单里列的其它文件。

<figure class="wiki-viz" data-viz="usearch-f59-open-branch" data-kind="flow-chart" data-title="打开时只看头 8 字节：单图还是清单"></figure>

## 关键取舍

互通靠一份稳定的格式加多种解释器，写入者不必为每个驻留各导出一份；代价是每种读入都要独立校验，而不是有一处统一转换。RAM/VRAM 的 `load` 付出内存或显存成本换得可写与低延迟访问；NVMe 的 `view` 用零拷贝目录换得大容量只读，代价是每次扩展都等磁盘。把可写索引简单说成“load 一份”，把视图说成“load 的缓存捷径”，都会掩盖这两类操作在写权限和内存归属上的根本区别。

`nvme_indexes` 另有一条写入路径：`load(manifest)` 给清单加锁并保留 writer 用于 `refine`，读者按 epoch 与媒体列表标识重注册。只读入口 `view` 不拿锁、不保留 writer；它假定打开期间磁盘上的文件与清单是稳定的。若上游要在查询期间改写，必须另外保证不原地替换视图所指向的字节。

## 边界与常见误解

- **“同一份文件三种开法都有实现。”** `nvme_indexes` 确实有 `load(manifest)`，但它打开的是可改写的清单、给后续 `refine` 留写者，不是把行拷进内存；单片的 `nvme_index::view` 才是纯只读。反过来 NVMe 没有 `save`。内存和显存是“读入成完整可写索引”，NVMe 是“只读按块读”。
- **“扩展名决定格式。”** NVMe 的 `view_` 只看前 8 字节是否为 `SAFEGRPH`，不看后缀；清单文件与单图靠内容区分，但清单里的相对路径仍按清单所在目录解析。改名不改变嗅探结果，把清单移到新目录而 part 未跟着挪才会因相对路径失效，这不是嗅探错误。
- **“`basic` 与 `dense` 两类 NVMe 索引都支持全部量化类型。”** 本页矩阵以 dense 为准：值为调用方实例化的标量 dtype，缺省是 bf16；头里的 metric 必须能被识成受支持的具名核或留空。basic 系列的 dtype 与列约束另按它的 `view` 注释。
- **“磁盘视图会顺手核对每一行的边界。”** `part_of_columns_` 只检查列是否存在、单偏移列（`offsets` 为空）、行宽非零、值 dtype 与实例一致、邻居为 `u32`、键类型可拓宽以及节点数在 `u32` 范围内；它不逐列核对 `begin + nodes*row_bytes` 是否落在文件长度内。这类越界要到实际读出短行时由 `I/O` 结果拒绝，或由打开前的独立校验工具发现。视图信任写出侧的提交顺序，但不等于替写侧做全量校验。
- **“视图省下的内存就是整个索引的全部内存。”** 每个查询线程的暂存缓冲、候选表、访问集合 `growing_hash_set` 与排队请求仍随并发查询数与图宽度增长；`nvme_indexes` 若选择 `hold_keys` 还会常驻一份键表，它的内存上限由调用方传入。节点数增长带动的只是各 part 的偏移目录，行本身始终留在盘上。
- **“加载后不必再管 metric。”** 写出头时 metric 名会进 JSON；读回时 dense 用 `nk_kernel_unknown_k` 会采用头里的名字，否则必须相等；basic 入口则要求与调用方一致。写与读的核类型不匹配按 `config_mismatch_k` 拒绝。

## 源码落点

| 源码路径 | 符号 | 对应职责 |
|---|---|---|
| `include/usearch/utilities/safegraphs_format.hpp` | `safegraphs_header_t` / `safegraphs_index_layout_t` / `safegraphs_read_manifest` | 列的字节布局与清单解析 |
| `include/usearch/dense/ram_indexes.hpp` | `save` / `load` | RAM 驻留的写与读入 |
| `include/usearch/dense/vram_nvidia_indexes.hpp` | `save` / `load` | 显存驻留示例（AMD/Apple 同形） |
| `include/usearch/dense/nvme_index.hpp` | `nvme_index::view` / `open_part_` / `part_of_columns_` | 只读视图与列偏移推导 |
| `include/usearch/dense/nvme_indexes.hpp` | `view_` / `load_` | 目录嗅探、清单与 part 几何校验 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`include/usearch/utilities/safegraphs_format.hpp` 与 `include/usearch/dense/`。
- [SafeGraphs 格式文档](https://github.com/safegraphs/SafeGraphs)：前缀、JSON 列与对齐的背景。

## 与主核 / AI 的关系

向量记忆库常把同一份嵌入快照分发到在线（GPU 或内存）与近线（磁盘）两类服务。本页机制给出的边界是：快照只有一份，各处在自己的持久化单元里重建自己的查询结构；上游要保证快照写入后不被原地改写（否则 `epoch` 机制之外的读者会看到变化）。对 Agent 的检索系统，冷热分层即“离线批量查询用 `load`、在线高并发的常规召回也放内存或显存、超大且访问稀疏的归档用 `view`”的选择，都应建立在同一份格式上，而不是维护多套导出器。
